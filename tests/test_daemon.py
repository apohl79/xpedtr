from __future__ import annotations

import json
import asyncio
import hashlib
import os
import subprocess
import sys
import time
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import pytest


@pytest.fixture
def daemon(tmp_path: Path):
    env = {
        key: os.environ[key]
        for key in ("PATH", "HOME", "PYTHONPATH", "LANG", "LC_ALL")
        if key in os.environ
    }
    env["XPEDTR_HOME"] = str(tmp_path / "home")
    processes: list[subprocess.Popen] = []

    def start() -> tuple[subprocess.Popen, dict]:
        process = subprocess.Popen(
            [sys.executable, "-m", "xpedtr.cli", "serve"],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        processes.append(process)
        runtime = Path(env["XPEDTR_HOME"]) / "daemon.json"
        for _ in range(100):
            if runtime.exists():
                info = json.loads(runtime.read_text())
                if info["pid"] == process.pid:
                    return process, info
            if process.poll() is not None:
                raise AssertionError(process.communicate())
            time.sleep(0.05)
        raise AssertionError("daemon failed to start")

    yield env, start
    for process in processes:
        if process.poll() is None:
            process.terminate()
        process.communicate(timeout=10)


def command(env: dict[str, str], *args: str) -> object:
    result = subprocess.run(
        [sys.executable, "-m", "xpedtr.cli", *args, "--json"],
        env=env,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, (result.stdout, result.stderr)
    return json.loads(result.stdout)


def seed_model(env, model_id, harness, provider_model, cost_class, provider=None) -> None:
    """Models normally come from the harness itself; tests seed fixture harness models directly."""
    from xpedtr.db import Database

    with Database(Path(env["XPEDTR_HOME"]) / "factory.db").transaction() as connection:
        connection.execute(
            "INSERT INTO models(id, harness_id, provider_model, provider, cost_class, effort) VALUES (?, ?, ?, ?, ?, NULL)",
            (model_id, harness, provider_model, provider, cost_class),
        )


def test_metered_model_requires_valid_budget_before_spawn(daemon, tmp_path: Path) -> None:
    from xpedtr.db import Database

    env, start = daemon
    start()
    factory = command(env, "factory", "create", "budget-test", "--budget-usd", "0")
    marker = tmp_path / "launched"
    fixture = tmp_path / "fixture.py"
    fixture.write_text(f"from pathlib import Path\nPath({str(marker)!r}).touch()\n")
    database = Database(Path(env["XPEDTR_HOME"]) / "factory.db")
    with database.transaction() as connection:
        connection.execute(
            """INSERT INTO harnesses(id, kind, command, args_json, env_allowlist_json,
               supports_json, authority_json, priority, installed, healthy, created_at, updated_at)
               VALUES ('fixture-budget', 'acp', ?, ?, '[]', ?, '{}', 0, 1, 1, 'now', 'now')""",
            (sys.executable, json.dumps([str(fixture)]), json.dumps({"native_resume_verified": True})),
        )
    seed_model(env, "budget-model", "fixture-budget", "budget-model", "metered")
    for budget in (None, 0, -1, "1", True, float("nan")):
        with database.transaction() as connection:
            row = connection.execute("SELECT policy_json FROM factories WHERE id = ?", (factory["id"],)).fetchone()
            policy = json.loads(row[0])
            policy["budget_usd"] = budget
            connection.execute("UPDATE factories SET policy_json = ? WHERE id = ?", (json.dumps(policy), factory["id"]))
        for args in (
            ("model", "select", "supervisor", "budget-model"),
            ("member", "spawn", "supervisor", "--harness", "fixture-budget", "--model", "budget-model"),
        ):
            result = subprocess.run(
                [sys.executable, "-m", "xpedtr.cli", *args, "--json"],
                env=env, capture_output=True, text=True, timeout=30,
            )
            assert result.returncode != 0, (args, budget, result.stdout)
            assert "metered model requires a positive budget" in result.stdout
        with database.connect() as connection:
            assert connection.execute("SELECT COUNT(*) FROM members WHERE factory_id = ?", (factory["id"],)).fetchone()[0] == 0
            assert connection.execute("SELECT COUNT(*) FROM runs WHERE factory_id = ?", (factory["id"],)).fetchone()[0] == 0
        assert not marker.exists()


def test_usage_observations_through_daemon_restart(daemon, tmp_path: Path) -> None:
    from xpedtr.db import Database

    source = tmp_path / "source"
    source.mkdir()
    subprocess.run(["git", "-C", str(source), "init", "-b", "main"], check=True, capture_output=True)
    (source / "file").write_text("test")
    subprocess.run(["git", "-C", str(source), "add", "file"], check=True)
    subprocess.run(["git", "-C", str(source), "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                    "-c", "commit.gpgsign=false", "commit", "-m", "initial"], check=True, capture_output=True)
    fixture = tmp_path / "usage_acp.py"
    fixture.write_text((Path(__file__).parent / 'fixtures/mock_xkodr_acp.py').read_text().split('def send(')[0] + '''
import json, sys
mode = sys.argv[1]
def send(value):
    print(json.dumps({"jsonrpc": "2.0", **value}), flush=True)
def usage(session, used, **extra):
    send({"method": "session/update", "params": {"sessionId": session, "update":
          {"sessionUpdate": "usage_update", "used": used, "size": 200000, **extra}}})
options = [{"id": "model", "category": "model", "type": "select", "currentValue": "fixture",
            "options": [{"value": "fixture"}]}]
for line in sys.stdin:
    message = json.loads(line)
    method = message.get("method")
    if method == "initialize":
        send({"id": message["id"], "result": {"protocolVersion": 1, "agentCapabilities": {"loadSession": True}}})
    elif method in ("session/new", "session/load"):
        server = message["params"]["mcpServers"][0]
        if mode == "usage":
            usage("other-session", 999)
            usage("fixture-session", 30 if method == "session/load" else 7)
        result = {"configOptions": options}
        if method == "session/new":
            result["sessionId"] = "fixture-session"
        send({"id": message["id"], "result": result})
    elif method == "session/prompt":
        if not check_board(server, message["params"]["prompt"][0]["text"]) and mode == "usage":
            text = message["params"]["prompt"][0]["text"]
            if "no-cost" in text:
                usage("fixture-session", 21)
            elif "bad-cost" in text:
                usage("fixture-session", 22, cost={"amount": True, "currency": "USD"})
            elif "zero-cost" in text:
                usage("fixture-session", 23, cost={"amount": 0, "currency": "USD"})
            else:
                usage("fixture-session", 10)
                usage("other-session", 999)
                usage("fixture-session", 20, cost={"amount": 0.25, "currency": "USD"},
                      _meta={"xkodr/tokenUsage": {"total": {"totalTokens": 123, "inputTokens": 120,
                             "outputTokens": 3, "cachedInputTokens": 0}, "last": {"totalTokens": 17}}})
                usage("fixture-session", -1)
        send({"id": message["id"], "result": {"stopReason": "end_turn"}})
''')
    env, start = daemon
    process, _ = start()
    factory = command(env, "factory", "create", "usage-test", "--budget-usd", "1")
    command(env, "repo", "add", str(source))
    database = Database(Path(env["XPEDTR_HOME"]) / "factory.db")
    with database.transaction() as connection:
        for mode in ("usage", "none"):
            connection.execute(
                """INSERT INTO harnesses(id, kind, command, args_json, env_allowlist_json,
                   supports_json, authority_json, priority, installed, healthy, created_at, updated_at)
                   VALUES (?, 'acp', ?, ?, '[]', ?, '{}', 0, 1, 1, 'now', 'now')""",
                (mode, sys.executable, json.dumps([str(fixture), mode]), json.dumps({"native_resume_verified": True})),
            )
    for mode in ("usage", "none"):
        seed_model(env, mode, mode, "fixture", "metered")
    observed = command(env, "member", "spawn", "supervisor", "--harness", "usage", "--model", "usage")
    unknown = command(env, "member", "spawn", "implementer", "--harness", "none", "--model", "none")

    def wait_for(predicate):
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            result = predicate()
            if result:
                return result
            time.sleep(0.05)
        raise AssertionError("usage observation not received")

    def runs(member_id):
        with database.connect() as connection:
            return [dict(row) for row in connection.execute(
                "SELECT * FROM runs WHERE member_id = ? ORDER BY started_at, id", (member_id,)
            )]

    first = wait_for(lambda: (rows := runs(observed["id"])) and rows[0]["usage_json"]
                     and json.loads(rows[0]["usage_json"]).get("used") == 20 and rows[0])
    snapshot = json.loads(first["usage_json"])
    assert snapshot["scope"] == "session" and snapshot["session_id"] == "fixture-session"
    assert snapshot["cost"] == {"amount": 0.25, "currency": "USD"}
    assert snapshot["xkodr_token_usage"]["total"]["cachedInputTokens"] == 0
    assert snapshot["cost_status"] == "reported"
    prior_cost = snapshot["last_reported_cost"]
    assert prior_cost == {"amount": 0.25, "currency": "USD", "run_id": first["id"], "observed_at": snapshot["observed_at"]}
    for text, used, status in (("no-cost", 21, "not_reported"), ("bad-cost", 22, "invalid")):
        command(env, "message", "send", "--to", observed["id"], "--body", text)
        current = wait_for(lambda: (row := runs(observed["id"])[0]) and row["usage_json"]
                           and json.loads(row["usage_json"]).get("used") == used and json.loads(row["usage_json"]))
        assert current["cost_status"] == status and "cost" not in current
        assert current["last_reported_cost"] == prior_cost
    command(env, "message", "send", "--to", observed["id"], "--body", "zero-cost")
    snapshot = wait_for(lambda: (row := runs(observed["id"])[0]) and row["usage_json"]
                        and json.loads(row["usage_json"]).get("used") == 23 and json.loads(row["usage_json"]))
    assert snapshot["cost_status"] == "reported" and snapshot["cost"]["amount"] == 0
    assert snapshot["last_reported_cost"]["observed_at"] == snapshot["observed_at"]
    assert snapshot["last_reported_cost"]["run_id"] == first["id"]
    wait_for(lambda: command(env, "member", "show", unknown["id"])["session_ref"])
    facts = command(env, "retro", "generate")["facts"]
    assert facts["runs_with_unknown_usage"] == 1
    assert facts["usage_observations"] == [{"run_id": first["id"], "member_id": observed["id"], "usage": snapshot}]
    process.terminate()
    process.communicate(timeout=10)
    start()
    second = wait_for(lambda: (rows := runs(observed["id"])) and len(rows) == 2 and rows[-1]["usage_json"] and rows[-1])
    assert json.loads(second["usage_json"])["used"] == 30
    assert "cost" not in json.loads(second["usage_json"])
    assert json.loads(second["usage_json"])["cost_status"] == "not_reported"
    assert "last_reported_cost" not in json.loads(second["usage_json"])
    assert json.loads(runs(observed["id"])[0]["usage_json"]) == snapshot
    facts = command(env, "retro", "generate")["facts"]
    assert len(facts["usage_observations"]) == 2
    assert facts["runs_with_unknown_usage"] == 2


def test_real_cli_daemon_restart_and_security(daemon) -> None:
    env, start = daemon
    process, runtime = start()
    created = command(env, "factory", "create", "daemon-test")
    assert created["name"] == "daemon-test"
    assert len(command(env, "factory", "list")) == 1

    url = f'http://127.0.0.1:{runtime["port"]}/api/execute'
    body = b'{"operation":"factory.list","params":{}}'
    for headers, status in [
        ({}, 401),
        ({"Authorization": f'Bearer {runtime["token"]}', "Origin": "http://evil.example"}, 403),
        ({"Authorization": f'Bearer {runtime["token"]}', "Host": "evil.example"}, 403),
    ]:
        with pytest.raises(HTTPError) as error:
            urlopen(Request(url, body, headers, method="POST"))
        assert error.value.code == status

    ui = command(env, "ui", "--no-open")["url"]
    assert "#" not in ui and ui.endswith("/")
    origin = ui.rstrip("/")
    session_url = f"{origin}/api/session"
    session_request = Request(
        session_url,
        b"",
        {"Origin": origin, "Content-Type": "application/json"},
        method="POST",
    )
    with urlopen(session_request) as response:
        cookie = response.headers["Set-Cookie"].split(";", 1)[0]
        assert "HttpOnly" in response.headers["Set-Cookie"]
    for headers in ({"Origin": "http://evil.example"}, {"Origin": origin, "Sec-Fetch-Site": "cross-site"}):
        with pytest.raises(HTTPError) as error:
            urlopen(Request(session_url, b"", headers, method="POST"))
        assert error.value.code == 403
    with urlopen(Request(url, body, {"Cookie": cookie, "Origin": origin}, method="POST")) as response:
        assert json.load(response)[0]["id"] == created["id"]
    events_url = f"{origin}/api/factories/{created['id']}/events"
    with pytest.raises(HTTPError) as error:
        urlopen(events_url)
    assert error.value.code == 403
    with urlopen(Request(events_url, headers={"Cookie": cookie}), timeout=5) as response:
        lines = []
        while line := response.readline().decode().strip():
            lines.append(line)
        assert "event: changed" in lines
        assert any('"type":"factory.created"' in line for line in lines)
    with pytest.raises(HTTPError) as error:
        urlopen(Request(url, body, {"Cookie": cookie}, method="POST"))
    assert error.value.code == 401

    process.terminate()
    process.communicate(timeout=10)
    _, restarted = start()
    assert restarted["token"] != runtime["token"]
    assert command(env, "factory", "list")[0]["id"] == created["id"]


def test_daemon_tightens_existing_public_home(tmp_path: Path) -> None:
    # launchd creates the home for the service log with a loose mode before the daemon starts.
    home = tmp_path / "public"
    home.mkdir(mode=0o755)
    home.chmod(0o755)
    process = subprocess.Popen(
        [sys.executable, "-m", "xpedtr.cli", "serve", "--port", "auto"],
        env={**os.environ, "XPEDTR_HOME": str(home)}, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True,
    )
    try:
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline and not (home / "daemon.lock").exists():
            assert process.poll() is None, process.stderr.read()
            time.sleep(0.1)
        assert (home / "daemon.lock").exists()
        assert home.stat().st_mode & 0o777 == 0o700
    finally:
        process.terminate()
        process.wait(10)


def test_daemon_rejects_symlinked_home(tmp_path: Path) -> None:
    target = tmp_path / "real"
    target.mkdir(mode=0o700)
    home = tmp_path / "link"
    home.symlink_to(target)
    result = subprocess.run(
        [sys.executable, "-m", "xpedtr.cli", "serve"],
        env={**os.environ, "XPEDTR_HOME": str(home)}, capture_output=True, text=True, timeout=10,
    )
    assert result.returncode != 0
    assert "private directory" in result.stderr


def test_real_daemon_cli_stdio_mcp(daemon) -> None:
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client
    from xpedtr.db import Database
    from xpedtr.service import Service

    env, start = daemon
    start()
    factory = command(env, "factory", "create", "mcp-test")
    service = Service(Database(Path(env["XPEDTR_HOME"]) / "factory.db"))
    role = service.execute("role.show", {"name": "supervisor"}, factory_id=factory["id"])
    with service.db.transaction() as connection:
        connection.execute(
            """INSERT INTO members(id, factory_id, handle, role_id, status, token_hash, created_at, updated_at)
               VALUES (?, ?, ?, ?, 'idle', ?, 'now', 'now')""",
            ("member-test", factory["id"], "agent", role["id"], hashlib.sha256(b"test-token").hexdigest()),
        )

    async def scenario() -> None:
        params = StdioServerParameters(
            command=sys.executable,
            args=["-m", "xpedtr.cli", "mcp-stdio", "--token", "test-token"],
            env=env,
        )
        async with asyncio.timeout(15):
            async with stdio_client(params) as streams:
                async with ClientSession(*streams) as session:
                    await session.initialize()
                    result = await session.call_tool("factory.context", {})
                    assert not result.isError
                    assert json.loads(result.content[0].text)["factory"]["id"] == factory["id"]

    asyncio.run(scenario())


def test_member_repo_management_through_mcp(daemon, tmp_path: Path) -> None:
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client
    from xpedtr.db import Database
    from xpedtr.service import Service

    env, start = daemon
    start()
    alpha = command(env, "factory", "create", "alpha")["id"]
    beta = command(env, "factory", "create", "beta")["id"]
    command(env, "factory", "select", beta)
    service = Service(Database(Path(env["XPEDTR_HOME"]) / "factory.db"))
    reviewer = service.execute("role.update", {
        "name": "reviewer", "patch": {"permissions": ["repo.*"]},
    }, factory_id=alpha)
    other_path = tmp_path / "other"
    other_path.mkdir()
    other = command(env, "repo", "add", str(other_path))
    own_path = tmp_path / "own"
    own_path.mkdir()

    members = (
        ("alpha-supervisor", alpha, service.execute("role.show", {"name": "supervisor"}, factory_id=alpha)),
        ("alpha-reviewer", alpha, reviewer),
        ("beta-supervisor", beta, service.execute("role.show", {"name": "supervisor"}, factory_id=beta)),
    )
    with service.db.transaction() as connection:
        connection.executemany(
            """INSERT INTO members(id, factory_id, handle, role_id, status, token_hash, created_at, updated_at)
               VALUES (?, ?, ?, ?, 'idle', ?, 'now', 'now')""",
            [(token, fid, token, role["id"], hashlib.sha256(token.encode()).hexdigest())
             for token, fid, role in members],
        )

    async def call(session, name, args, *, error=None):
        result = await session.call_tool(name, args)
        if error is not None:
            assert result.isError and error in result.content[0].text
        else:
            assert not result.isError, result
            return json.loads(result.content[0].text)

    def bridge(token):
        return stdio_client(StdioServerParameters(
            command=sys.executable,
            args=["-m", "xpedtr.cli", "mcp-stdio", "--token", token],
            env=env,
        ))

    async def scenario() -> None:
        async with asyncio.timeout(20):
            async with bridge("alpha-supervisor") as streams, ClientSession(*streams) as session:
                await session.initialize()
                assert {"repo.add", "repo.remove"} <= {tool.name for tool in (await session.list_tools()).tools}
                await call(session, "repo.add", {"path": str(tmp_path / "missing")}, error="does not exist")
                repo = await call(session, "repo.add", {"path": str(own_path), "default_branch": "develop"})
                assert repo == {"id": repo["id"], "path": str(own_path), "default_branch": "develop"}
                assert (await call(session, "factory.context", {}))["factory"]["repos"] == [repo]
                await call(session, "repo.add", {"path": str(own_path)}, error="already exists")
                await call(session, "repo.remove", {"id": other["id"]}, error="not found in this factory")
                await call(session, "repo.remove", {"id": other["id"], "path": repo["path"]}, error="not both")
                assert (await call(session, "factory.context", {}))["factory"]["repos"] == [repo]
                async with bridge("alpha-reviewer") as peer, ClientSession(*peer) as reviewer_session:
                    await reviewer_session.initialize()
                    await call(reviewer_session, "repo.add", {"path": str(other_path)}, error="permission denied")
                    await call(reviewer_session, "repo.remove", {"id": repo["id"]}, error="permission denied")
                async with bridge("beta-supervisor") as peer, ClientSession(*peer) as other_session:
                    await other_session.initialize()
                    await call(other_session, "repo.add", {"path": str(own_path), "factory_id": alpha}, error="factory_id")
                    await call(other_session, "repo.remove", {"id": repo["id"]}, error="not found in this factory")
                assert await call(session, "repo.remove", {"path": repo["path"]}) == {
                    "id": repo["id"], "path": repo["path"],
                }
                assert (await call(session, "factory.context", {}))["factory"]["repos"] == []
                for event_type in ("repo.added", "repo.removed"):
                    [event] = service.execute("events", {"type": event_type}, factory_id=alpha)
                    assert event["actor"] == "alpha-supervisor" and event["data"]["id"] == repo["id"]
                assert [row["id"] for row in command(env, "repo", "list")] == [other["id"]]

    asyncio.run(scenario())


def test_daemon_shutdown_with_open_event_stream(daemon) -> None:
    env, start = daemon
    process, runtime = start()
    factory = command(env, "factory", "create", "stream-test")
    url = f'http://127.0.0.1:{runtime["port"]}/api/factories/{factory["id"]}/events'
    with urlopen(Request(url, headers={"Authorization": f'Bearer {runtime["token"]}'}), timeout=5) as response:
        assert response.readline().startswith(b"id:")
        process.terminate()
        process.communicate(timeout=8)
        assert process.poll() is not None


def test_real_daemon_supervises_mock_member_across_restart(daemon, tmp_path: Path) -> None:
    from xpedtr.db import Database
    from xpedtr.scheduler import SEARCH_SCOPE
    from xpedtr.service import Service

    source = tmp_path / "source"
    source.mkdir()
    subprocess.run(["git", "-C", str(source), "init", "-b", "main"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(source), "config", "user.name", "Xpedtr test"], check=True)
    subprocess.run(["git", "-C", str(source), "config", "user.email", "test@example.invalid"], check=True)
    (source / "file.txt").write_text("test")
    subprocess.run(["git", "-C", str(source), "add", "file.txt"], check=True)
    subprocess.run(["git", "-C", str(source), "-c", "commit.gpgsign=false", "commit", "-m", "initial"], check=True, capture_output=True)
    env, start = daemon
    log = tmp_path / "mock-acp.log"
    prompt_log = tmp_path / "mock-prompts.log"
    env["MOCK_ACP_LOG"] = str(log)
    env["MOCK_ACP_PROMPT_LOG"] = str(prompt_log)
    process, _ = start()
    factory = command(env, "factory", "create", "scheduler-test", "--budget-usd", "1", "--concurrency-cap", "1")
    command(env, "policy", "set", "autonomy", "ask")  # this test covers blocking questions and their replies
    command(env, "repo", "add", str(source))
    service = Service(Database(Path(env["XPEDTR_HOME"]) / "factory.db"))
    source_fixture = Path(__file__).parent / "fixtures" / "mock_xkodr_acp.py"
    fixture = tmp_path / "model_fixture.py"
    original = '{"sessionId": session} if method == "session/new" else {}'
    options = '[{"id": "model", "category": "model", "type": "select", "currentValue": "fixture-model", "options": [{"value": "fixture-model"}]}]'
    source_text = source_fixture.read_text()
    assert original in source_text
    source_text = source_text.replace(
        "import sys\n",
        'import sys\nimport subprocess\nsubprocess.Popen([sys.executable, "-c", '
        '"import os,time; parent=os.getppid(); exec(\'while os.getppid() == parent: time.sleep(0.05)\'); time.sleep(8)"])\n',
        1,
    )
    fixture.write_text(source_text.replace(
        original,
        f'{{"sessionId": session, "configOptions": {options}}} if method == "session/new" else {{"configOptions": {options}}}',
    ))
    with service.db.transaction() as connection:
        connection.execute(
            """INSERT INTO harnesses(id, kind, command, args_json, env_allowlist_json,
               supports_json, authority_json, priority, installed, healthy, created_at, updated_at)
               VALUES ('fixture', 'acp', ?, ?, '["MOCK_ACP_LOG","MOCK_ACP_PROMPT_LOG"]', ?, '{}', 0, 1, 1, 'now', 'now')""",
            (sys.executable, json.dumps([str(fixture.resolve())]), json.dumps({"native_resume_verified": True})),
        )
    seed_model(env, "fixture-model", "fixture", "fixture-model", "metered")
    member = command(env, "member", "spawn", "supervisor", "--harness", "fixture", "--model", "fixture-model")

    def wait_for(predicate):
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            value = predicate()
            if value:
                return value
            time.sleep(0.1)
        raise AssertionError("scheduler did not reach expected state")

    wait_for(lambda: service.member_show({"id": member["id"]}, factory_id=factory["id"])["session_ref"])
    message = command(env, "message", "send", "--to", member["id"], "--body", "deliver once running")
    wait_for(lambda: next(item for item in service.message_list({}, factory_id=factory["id"]) if item["id"] == message["id"])["delivered_at"])
    plain_prompt = next(json.loads(line) for line in prompt_log.read_text().splitlines() if message["id"] in json.loads(line))
    # The fixture harness takes no native role instructions, so each prompt ends with the search scope.
    assert plain_prompt == (f"Message {message['id']}:\ndeliver once running\nAcknowledge this message with message.ack."
                            f"\n\n{SEARCH_SCOPE}")
    announcement = command(env, "message", "send", "--to", "user", "--body", "Import complete")
    question = next(item for item in command(env, "inbox", "list") if item["details"].get("message_id") == announcement["id"])
    reply = command(env, "inbox", "answer", question["id"], "--answer", "thanks for the import")
    assert reply["queued_for"] == member["handle"]
    wait_for(lambda: "thanks for the import" in prompt_log.read_text())
    unrelated = command(env, "task", "create", "--title", "Unrelated")
    private = command(env, "message", "send", "--to", "user", "--body", "Task-only note", "--task", unrelated["id"])
    private_ask = next(item for item in command(env, "inbox", "list") if item["details"].get("message_id") == private["id"])
    private_reply = command(env, "inbox", "answer", private_ask["id"], "--answer", "unrelated-private-answer")
    assert private_reply["queued_for"] is None
    command(env, "task", "block", unrelated["id"], "--on", "user", "--reason", "Unrelated question")
    unrelated_ask = next(item for item in command(env, "inbox", "list") if item["details"].get("task_id") == unrelated["id"])
    command(env, "inbox", "answer", unrelated_ask["id"], "--answer", "unrelated-private-answer")
    orphan = command(env, "task", "create", "--title", "Unassigned question")
    command(env, "task", "block", orphan["id"], "--on", "user", "--reason", "Need input")
    ask = command(env, "user", "ask", "--summary", "Which recording?", "--why", "Need input", "--task", orphan["id"])
    reply = command(env, "inbox", "answer", ask["id"], "--answer", "Use the saved recording")
    assert reply["queued_for"] == member["handle"]
    wait_for(lambda: "Use the saved recording" in prompt_log.read_text())
    prompts = [json.loads(line) for line in prompt_log.read_text().splitlines() if "Use the saved recording" in line]
    assert len(prompts) == 1 and ask["id"] in prompts[0] and orphan["id"] in prompts[0]
    task = command(env, "task", "create", "--title", "Wake task", "--acceptance", "Finish")
    linked = command(env, "message", "send", "--to", member["id"], "--body", "linked instruction", "--task", task["id"])
    wait_for(lambda: next(item for item in service.message_list({}, factory_id=factory["id"]) if item["id"] == linked["id"])["delivered_at"])
    linked_prompt = next(json.loads(line) for line in prompt_log.read_text().splitlines() if linked["id"] in json.loads(line))
    assert linked_prompt == (f"Message {linked['id']}:\nTask: {task['id']}\nlinked instruction\n"
                             f"Acknowledge this message with message.ack.\n\n{SEARCH_SCOPE}")
    command(env, "task", "transition", task["id"], "--to", "ready")
    command(env, "task", "claim", task["id"], "--member", member["id"])
    owned = command(env, "user", "ask", "--summary", "Which source?", "--why", "Confirm", "--task", task["id"])
    reply = command(env, "inbox", "answer", owned["id"], "--answer", "Use the assigned source")
    assert reply["queued_for"] == member["handle"]
    wait_for(lambda: "Use the assigned source" in prompt_log.read_text())
    assert command(env, "task", "show", task["id"])["state"] == "new"
    command(env, "task", "transition", task["id"], "--to", "ready")
    command(env, "task", "claim", task["id"], "--member", member["id"])
    command(env, "task", "block", task["id"], "--on", "user", "--reason", "Which approach?")
    ask = next(item for item in command(env, "inbox", "list") if item["details"].get("task_id") == task["id"])
    note = command(env, "message", "send", "--to", "user", "--body", "Separate note", "--task", task["id"])
    private = next(item for item in command(env, "inbox", "list") if item["details"].get("message_id") == note["id"])
    assert command(env, "inbox", "answer", private["id"], "--answer", "unrelated-private-answer")["queued_for"] is None
    command(env, "inbox", "answer", ask["id"], "--answer", "Defer the small approach", "--defer-task")

    def wake_prompt():
        prompts = [json.loads(line) for line in prompt_log.read_text().splitlines()]
        return next((prompt for prompt in prompts if "Defer the small approach" in prompt), None)

    prompt = wait_for(wake_prompt)
    assert f"Task: {task['id']}" in prompt
    assert "parked in Backlog" in prompt and "Do not execute it or reopen" in prompt
    pending = command(env, "task", "show", task["id"])
    assert pending["state"] == "backlog" and pending["assignee_id"] is None
    assert "unrelated-private-answer" not in "\n".join(json.loads(line) for line in prompt_log.read_text().splitlines())
    process.terminate()
    process.communicate(timeout=6)
    start()
    # The ready task brought in a team lead, which shares the supervisor's slot. Both resume their one session.
    assert sorted(item["role_name"] for item in command(env, "member", "list")) == ["supervisor", "team-lead"]
    wait_for(lambda: log.read_text().splitlines().count("session/load") == 2)
    wait_for(lambda: service.member_show({"id": member["id"]}, factory_id=factory["id"])["status"] == "idle")
    methods = log.read_text().splitlines()
    assert methods.count("session/new") == 2
    with service.db.connect() as connection:
        assert connection.execute("SELECT COUNT(*) FROM runs WHERE member_id = ?", (member["id"],)).fetchone()[0] >= 2
    command(env, "member", "stop", member["id"], "--yes")
    assert service.member_show({"id": member["id"]}, factory_id=factory["id"])["status"] == "stopped"
    command(env, "factory", "pause")
    queued = command(env, "message", "send", "--to", member["id"], "--body", "wake after pause")
    time.sleep(0.5)
    assert service.member_show({"id": member["id"]}, factory_id=factory["id"])["status"] == "stopped"
    command(env, "factory", "resume")
    wait_for(lambda: next(item for item in service.message_list({}, factory_id=factory["id"]) if item["id"] == queued["id"])["delivered_at"])
    assert any("wake after pause" in json.loads(line) for line in prompt_log.read_text().splitlines())
    assert log.read_text().splitlines().count("session/new") == 2
    assert log.read_text().splitlines().count("session/load") == 3
    command(env, "member", "stop", member["id"], "--yes")


def test_default_port_falls_back_and_is_remembered(tmp_path, monkeypatch):
    import socket
    from xpedtr import daemon as daemon_module

    home = tmp_path / "home"
    home.mkdir(mode=0o700)
    blocker = socket.socket()
    blocker.bind(("127.0.0.1", 0))
    blocker.listen()
    monkeypatch.setattr(daemon_module, "DEFAULT_PORT", blocker.getsockname()[1])
    first = daemon_module._bind("127.0.0.1", home, None)
    chosen = first.getsockname()[1]
    first.close()
    assert chosen != blocker.getsockname()[1] and (home / "ui-port").read_text() == str(chosen)
    again = daemon_module._bind("127.0.0.1", home, None)
    assert again.getsockname()[1] == chosen
    again.close()
    blocker.close()
