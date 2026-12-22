import json
import subprocess
import sys
import time
from pathlib import Path

import pytest

from test_daemon import seed_model, command, daemon
from xpedtr.db import Database
from xpedtr.service import Service, ServiceError


def wait_for(predicate):
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(0.1)
    raise AssertionError("bootstrap did not reach expected state")


@pytest.mark.parametrize("repair, refusal", [
    (False, "the Xkodr thread has an active turn; wait for it to finish before prompting"),
    (False, "the Xkodr thread has an active turn started elsewhere; wait for it to finish before prompting"),
    pytest.param(False, "model route openai/fixture-model refused the turn: "
                       "cannot change the required model/provider while the thread has an active turn",
                 id="active-model-route"),
    (True, "the Xkodr thread has an active turn; wait for it to finish before prompting"),
])
def test_daemon_bootstrap_pending_repair_restart_and_prelaunch_failure(daemon, tmp_path, monkeypatch, repair, refusal):
    env, start = daemon
    process, _ = start()
    root = tmp_path / "worktrees"
    root.touch()
    factory = command(env, "factory", "create", "bootstrap", "--budget-usd", "1", "--worktree-root", str(root))
    assert factory["bootstrap"]["status"] == "pending"
    assert "verified native continuation" in factory["bootstrap"]["reason"]
    command(env, "factory", "pause")
    result = subprocess.run(
        [sys.executable, "-m", "xpedtr.cli", "factory", "bootstrap-retry", "--json"],
        env=env, capture_output=True, text=True,
    )
    assert result.returncode != 0
    assert "active" in result.stderr or "active" in result.stdout
    command(env, "factory", "resume")

    fixture = tmp_path / "xkodr-acp"
    source = (Path(__file__).parent / "fixtures" / "mock_xkodr_acp.py").read_text()
    original = '{"sessionId": session} if method == "session/new" else {}'
    options = '[{"id":"model","category":"model","type":"select","currentValue":"fixture-model","options":[{"value":"fixture-model"}]}]'
    source = source.replace('        params = message["params"]', '        params = message["params"]\n        session = os.urandom(8).hex() if method == "session/new" else params["sessionId"]')
    source = f"#!{sys.executable}\n" + source.replace('"agentCapabilities": {',
        '"agentCapabilities": {"_meta":{"xkodr/sessionIdentity":{"appServer":{"userAgent":"fixture/2.11.0"}}},')
    busy = tmp_path / "active-turn"
    lost = tmp_path / "lose-response"
    provider = "openai" if refusal.startswith("model route ") else None
    if provider:
        options = json.dumps([*json.loads(options), {
            "id": "provider", "category": "model_config", "type": "select",
            "currentValue": provider, "options": [{"value": provider}],
        }])
    source = source.replace('    if method == "initialize":', f'''    if os.path.exists({str(lost)!r}):
        if method == "session/prompt":
            sys.exit(1)
        if method == "session/load":
            send({{"id": message["id"], "error": {{"code": -32000, "message": {refusal!r}}}}})
            continue
    if method == "initialize":''')
    marker = tmp_path / "interrupt-next-prompt"
    source = source.replace('        pending = message', f'''        if os.path.exists({str(busy)!r}):
            os.unlink({str(busy)!r})
            send({{"id": message["id"], "error": {{"code": -32000, "message": {refusal!r}}}}})
            continue
        if os.path.exists({str(marker)!r}):
            os.unlink({str(marker)!r})
            send({{"id": message["id"], "error": {{"code": -32000, "message": "requested MCP servers unavailable"}}}})
            continue
        pending = message''')
    fixture.write_text(source.replace(
        original,
        f'{{"sessionId": session, "configOptions": {options}}} if method == "session/new" else {{"configOptions": {options}}}',
    ))
    fixture.chmod(0o755)
    database = Database(Path(env["XPEDTR_HOME"]) / "factory.db")
    Service(database).execute("role.update", {
        "name": "supervisor", "patch": {"instructions": "Acknowledge fixture messages."},
    }, factory_id=factory["id"])
    with database.transaction() as connection:
        connection.execute(
            """INSERT INTO harnesses(id, kind, command, args_json, env_allowlist_json,
               supports_json, authority_json, priority, installed, healthy, created_at, updated_at)
               VALUES ('fixture', 'acp', ?, ?, '[]', ?, '{}', 0, 1, 1, 'now', 'now')""",
            (str(fixture), "[]", json.dumps({"native_resume_verified": True})),
        )
    seed_model(env, "fixture-model", "fixture", "fixture-model", "free-local", provider=provider)
    command(env, "model", "select", "supervisor", "fixture-model")
    queued = command(env, "factory", "bootstrap-retry")["bootstrap"]
    assert queued["status"] == "starting"
    member_id = queued["member_id"]
    failed = wait_for(lambda: (b := command(env, "factory", "show")["bootstrap"])["status"]
                      == "failed_prelaunch" and b)
    assert "cannot create factory worktree root" in failed["reason"]

    root.unlink()
    retried = command(env, "factory", "bootstrap-retry")["bootstrap"]
    assert retried["member_id"] == member_id
    session = wait_for(lambda: command(env, "member", "show", member_id)["session_ref"])
    process.terminate()
    process.communicate(timeout=10)
    if repair:
        working = fixture.read_text()
        fixture.write_text(working.replace('    elif method in ("session/new", "session/load"):', '''    elif method == "session/load":
        send({"id": message["id"], "error": {"code": -32000, "message": "session unavailable"}})
    elif method == "session/new":'''))
    start()
    if repair:
        wait_for(lambda: command(env, "factory", "show")["bootstrap"]["status"] == "failed_resumable")
        fixture.write_text(working)
    else:
        wait_for(lambda: command(env, "member", "show", member_id)["status"] == "idle")
        with database.connect() as con:
            token_hash = con.execute("SELECT token_hash FROM members WHERE id=?", (member_id,)).fetchone()[0]
            assert token_hash
        busy.touch()
        pending = command(env, "message", "send", "--to", member_id, "--body", "wait for native turn")
        def accepted():
            with database.connect() as con:
                return con.execute("SELECT delivered_at FROM messages WHERE id=?", (pending["id"],)).fetchone()[0]
        wait_for(accepted)
        assert not busy.exists()
        assert command(env, "member", "show", member_id)["session_ref"] == session
        with database.connect() as con:
            assert con.execute("SELECT token_hash FROM members WHERE id=?", (member_id,)).fetchone()[0] == token_hash
            assert con.execute("""SELECT count(*) FROM events WHERE type='message.delivered'
                AND json_extract(data_json,'$.message_id')=?""", (pending["id"],)).fetchone()[0] == 1
        marker.touch()
    assert [member["id"] for member in command(env, "member", "list")] == [member_id]
    message = command(env, "message", "send", "--to", member_id, "--body", "acknowledge this update")
    wait_for(lambda: command(env, "factory", "show")["bootstrap"]["status"] == "failed_resumable")
    if repair:
        from xpedtr.health import reconcile
        from xpedtr.investigator_release import _record

        monkeypatch.setenv("XPEDTR_HOME", env["XPEDTR_HOME"])
        service = Service(database)
        reconcile(service)
        receipt = {"status": "scheduled", "commit": "a" * 40, "result": str(tmp_path / "result.json")}
        with database.transaction() as con:
            incident = con.execute("""SELECT id FROM inbox_items WHERE kind='operator.alert'
                AND json_extract(details_json,'$.member_id')=? ORDER BY rowid DESC LIMIT 1""", (member_id,)).fetchone()[0]
            con.execute("UPDATE inbox_items SET details_json=json_set(details_json,'$.release',json(?)) WHERE id=?",
                        (json.dumps(receipt), incident))
        reconcile(service)
        assert command(env, "factory", "show")["bootstrap"]["status"] == "failed_resumable"
        _record(tmp_path, {**receipt, "status": "deployed"}, incident)
        reconcile(service)
        reconcile(service)
        with database.connect() as con:
            assert con.execute("""SELECT count(*) FROM events WHERE type='factory.bootstrap_retried'
                AND actor='monitor' AND member_id=?""", (member_id,)).fetchone()[0] == 1
    else:
        assert command(env, "factory", "bootstrap-retry")["bootstrap"]["member_id"] == member_id
    def delivered():
        with database.connect() as connection:
            return connection.execute("SELECT delivered_at FROM messages WHERE id=? AND to_member_id=?",
                                      (message["id"], member_id)).fetchone()[0]
    wait_for(delivered)
    assert command(env, "member", "show", member_id)["session_ref"] == session

    if not repair:
        lost.touch()
        message = command(env, "message", "send", "--to", member_id, "--body", "unknown turn outcome")
        failed = wait_for(lambda: (b := command(env, "factory", "show")["bootstrap"])["status"]
                          == "failed_resumable" and b)
        assert refusal in failed["reason"]
        assert not delivered()


def test_existing_factory_unchanged_and_ambiguous_retry_fails_closed(tmp_path):
    service = Service(Database(tmp_path / "factory.db"))
    factory = service.execute("factory.create", {"name": "alpha"})
    assert factory["bootstrap"]["status"] == "pending"
    with service.db.transaction() as connection:
        connection.execute("DELETE FROM factory_bootstrap WHERE factory_id = ?", (factory["id"],))
    assert "bootstrap" not in service.execute("factory.show", {"id": factory["id"]})
    with pytest.raises(ServiceError, match="no bootstrap request"):
        service.execute("factory.bootstrap.retry", {}, factory_id=factory["id"])

    pending = service.execute("factory.create", {"name": "beta"})
    with service.db.transaction() as connection:
        role = connection.execute(
            "SELECT id FROM roles WHERE factory_id = ? AND name = 'supervisor' AND active = 1",
            (pending["id"],),
        ).fetchone()["id"]
        connection.execute(
            """INSERT INTO members(id, factory_id, handle, role_id, status, created_at, updated_at)
               VALUES ('failed-supervisor', ?, 'supervisor', ?, 'failed', 'now', 'now')""",
            (pending["id"], role),
        )
        connection.execute(
            "UPDATE factory_bootstrap SET member_id = 'failed-supervisor', reason = NULL WHERE factory_id = ?",
            (pending["id"],),
        )
        service._event(connection, pending["id"], "scheduler", "member.launch_attempted", member_id="failed-supervisor")
        service._event(connection, pending["id"], "scheduler", "member.failed", member_id="failed-supervisor",
                       data={"reason": "ACPError"})
    assert service.execute("factory.show", {"id": pending["id"]})["bootstrap"]["status"] == "failed_ambiguous"
    with pytest.raises(ServiceError, match="ambiguous"):
        service.execute("factory.bootstrap.retry", {}, factory_id=pending["id"])


def test_factory_create_queues_one_lead_when_gates_pass(tmp_path):
    service = Service(Database(tmp_path / "factory.db"))
    service.setup()
    with service.db.transaction() as connection:
        connection.execute(
            """INSERT INTO harnesses(id, kind, command, args_json, env_allowlist_json,
               supports_json, authority_json, priority, installed, healthy, created_at, updated_at)
               VALUES ('fixture', 'acp', ?, '[]', '[]', ?, '{}', 0, 1, 1, 'now', 'now')""",
            (sys.executable, json.dumps({"native_resume_verified": True})),
        )
        connection.execute(
            """INSERT INTO models(id, harness_id, provider_model, cost_class)
               VALUES ('fixture-model', 'fixture', 'fixture-model', 'free-local')"""
        )
        connection.execute(
            "UPDATE roles SET default_model = 'fixture-model' WHERE factory_id IS NULL AND name = 'supervisor'"
        )
    factory = service.execute("factory.create", {"name": "ready", "budget_usd": 1})
    assert factory["bootstrap"]["status"] == "starting"
    members = service.execute("member.list", {}, factory_id=factory["id"])
    assert len(members) == 1
    assert members[0]["id"] == factory["bootstrap"]["member_id"]
    with pytest.raises(ServiceError, match="already has a member"):
        service.execute("factory.bootstrap.retry", {}, factory_id=factory["id"])


def test_restart_does_not_relaunch_an_unrecorded_session(daemon, tmp_path):
    env, start = daemon
    process, _ = start()
    source_repo = tmp_path / "source"
    source_repo.mkdir()
    subprocess.run(["git", "-C", str(source_repo), "init", "-b", "main"], check=True, capture_output=True)
    (source_repo / "file").write_text("fixture")
    subprocess.run(["git", "-C", str(source_repo), "add", "file"], check=True)
    subprocess.run(["git", "-C", str(source_repo), "-c", "user.name=Test",
                    "-c", "user.email=test@example.invalid", "-c", "commit.gpgsign=false",
                    "commit", "-m", "fixture"], check=True, capture_output=True)
    factory = command(env, "factory", "create", "uncertain", "--budget-usd", "1",
                      "--repo", str(source_repo))
    process.terminate()
    process.communicate(timeout=10)
    service = Service(Database(Path(env["XPEDTR_HOME"]) / "factory.db"))
    marker = tmp_path / "launched"
    fixture = tmp_path / "must_not_launch.py"
    fixture.write_text(f"from pathlib import Path\nPath({str(marker)!r}).touch()\n")
    with service.db.transaction() as connection:
        connection.execute(
            """INSERT INTO harnesses(id, kind, command, args_json, env_allowlist_json,
               supports_json, authority_json, priority, installed, healthy, created_at, updated_at)
               VALUES ('fixture', 'acp', ?, ?, '[]', ?, '{}', 0, 1, 1, 'now', 'now')""",
            (sys.executable, json.dumps([str(fixture)]), json.dumps({"native_resume_verified": True})),
        )
        role = connection.execute(
            "SELECT id FROM roles WHERE factory_id = ? AND name = 'supervisor' AND active = 1",
            (factory["id"],),
        ).fetchone()["id"]
        connection.execute(
            """INSERT INTO models(id, harness_id, provider_model, cost_class)
               VALUES ('fixture-model', 'fixture', 'fixture-model', 'free-local')"""
        )
        connection.execute(
            """INSERT INTO members(id, factory_id, handle, role_id, harness_id, status, created_at, updated_at)
               VALUES ('uncertain-supervisor', ?, 'supervisor', ?, 'fixture', 'starting', 'now', 'now')""",
            (factory["id"], role),
        )
        connection.execute("UPDATE members SET model_id = 'fixture-model' WHERE id = 'uncertain-supervisor'")
        connection.execute(
            "UPDATE factory_bootstrap SET member_id = 'uncertain-supervisor', reason = NULL WHERE factory_id = ?",
            (factory["id"],),
        )
        service._event(connection, factory["id"], "scheduler", "member.launch_attempted", member_id="uncertain-supervisor")
    start()
    failed = wait_for(lambda: (b := command(env, "factory", "show")["bootstrap"])["status"]
                      == "failed_ambiguous" and b)
    assert "ambiguous" in failed["reason"]
    assert not marker.exists()
