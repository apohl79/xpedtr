import asyncio
import json
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from xpedtr.db import Database
from xpedtr.service import Service, ServiceError
from xpedtr.scheduler import Scheduler
from xpedtr.worktrees import legacy_worktree_cwd
import xpedtr.scheduler as scheduler_module


FIXTURE = Path(__file__).parent / "fixtures" / "mock_xkodr_acp.py"


async def eventually(predicate):
    async with asyncio.timeout(15):
        while not predicate():
            await asyncio.sleep(0.01)


def make_repository(path):
    path.mkdir()
    def git(*args):
        subprocess.run(["git", "-C", str(path), *args], check=True, capture_output=True)
    git("init", "-b", "main")
    git("config", "user.name", "Xpedtr test")
    git("config", "user.email", "test@example.invalid")
    (path / "file.txt").write_text("original")
    git("add", "file.txt")
    git("-c", "commit.gpgsign=false", "commit", "-m", "initial")
    return path


def test_legacy_workspace_lookup_does_not_read_nonregular_manifest(tmp_path, monkeypatch):
    (tmp_path / ".xpedtr-worktrees.json").mkdir()

    def unexpected_read(*args, **kwargs):
        pytest.fail("tried to read a nonregular manifest")

    monkeypatch.setattr(Path, "read_text", unexpected_read)
    assert legacy_worktree_cwd(tmp_path) is None


@pytest.mark.parametrize("legacy_supervisor", [False, True])
def test_token_files_isolate_workers_and_follow_only_the_same_supervisor_session(tmp_path, legacy_supervisor):
    repo = make_repository(tmp_path / "source")
    log = tmp_path / "session-configs"
    fixture = tmp_path / "fixture.py"
    fixture.write_text(FIXTURE.read_text().replace(
        'params = message["params"]',
        'params = message["params"]\n'
        '        session = params.get("sessionId") or os.path.basename(os.getcwd()) + str(os.getpid())\n'
        f'        with open({str(log)!r}, "a") as out:\n'
        '            print(json.dumps([session, params["mcpServers"][0]["args"], os.getcwd()]), file=out)',
    ))

    async def scenario():
        service = Service(Database(tmp_path / "factory.db"))
        service.setup()
        with service.db.transaction() as con:
            con.execute(
                """INSERT INTO harnesses(id, kind, command, args_json, env_allowlist_json,
                    supports_json, authority_json, priority, installed, healthy, created_at, updated_at)
                    VALUES ('fixture', 'acp', ?, ?, '[]', '{"native_resume_verified":true}', '{}', 0, 1, 1, 'now', 'now')""",
                (sys.executable, json.dumps([str(fixture)])),
            )
        factory = service.factory_create({"name": "alpha", "worktree_root": str(tmp_path / "trees"), "repos": [str(repo)]})
        fid, supervisor = factory["id"], factory["bootstrap"]["member_id"]
        root = Path(factory["worktree_root"])
        expected_cwd = root
        if legacy_supervisor:
            expected_cwd = scheduler_module.provision_worktrees(root, supervisor, factory["repos"]).cwd
            (root / supervisor / "notes").mkdir()
            with service.db.transaction() as con:
                con.execute("UPDATE members SET session_ref='legacy' WHERE id=?", (supervisor,))
        workers = [service.member_spawn({"role": "implementer"}, factory_id=fid)["id"] for _ in range(2)]

        def launches():
            return {sid: (Path(args[-1]), Path(cwd)) for sid, args, cwd in map(json.loads, log.read_text().splitlines())
                    if args[-2] == "--member-token-file"}

        def session(member_id):
            return service.member_show({"id": member_id}, factory_id=fid)["session_ref"]

        scheduler = Scheduler(service.db, mcp_command="xpedtr", poll_interval=0.01)
        await scheduler.start()
        try:
            await eventually(lambda: all(service.member_show({"id": mid}, factory_id=fid)["status"] == "idle"
                                         for mid in [supervisor, *workers]))
            original = launches()
            assert len({path for path, _ in original.values()}) == 3
            for mid in [supervisor, *workers]:
                path, cwd = original[session(mid)]
                assert cwd == (expected_cwd if mid == supervisor else root / mid / factory["repos"][0]["id"])
                assert path.stat().st_mode & 0o777 == 0o600
                assert service.execute_member(path.read_text(), "factory.context")["member_id"] == mid
            assert (root / supervisor).exists() == legacy_supervisor
            path, _ = original[session(supervisor)]
            service.execute_member(path.read_text(), "message.send", {"to": "user", "body": "Proceed?"})
            ask = service.inbox_list({}, factory_id=fid)[0]["id"]
            with path.open() as old_file:
                replaced = service.factory_supervisor_restart({}, factory_id=fid)["bootstrap"]["member_id"]
                await eventually(lambda: service.member_show({"id": replaced}, factory_id=fid)["status"] == "idle")
                assert replaced != supervisor and session(replaced) == session(supervisor)
                assert launches()[session(replaced)] == (path, expected_cwd)
                assert not (root / replaced).exists()
                assert service.execute_member(path.read_text(), "factory.context")["member_id"] == replaced
                with pytest.raises(ServiceError, match="revoked"):
                    service.execute_member(old_file.read(), "factory.context")
            service.message_send({"to": supervisor, "body": "late message"}, factory_id=fid)
            scheduler._wake_stopped(supervisor)
            assert service.member_show({"id": supervisor}, factory_id=fid)["status"] == "stopped"
            service.member_stop({"id": replaced}, factory_id=fid)
            receipt = service.inbox_answer({"id": ask, "answer": "Proceed"}, factory_id=fid)
            assert receipt["queued_for"] == service.member_show({"id": supervisor}, factory_id=fid)["handle"]
            reply = json.loads(receipt["details_json"])["reply_message_id"]
            await eventually(lambda: next(item["delivered_at"] for item in service.message_list({}, factory_id=fid)
                                           if item["id"] == reply))
            assert service.execute_member(path.read_text(), "factory.context")["member_id"] == supervisor
            service.member_stop({"id": supervisor}, factory_id=fid)
            fresh = service.member_spawn({"role": "supervisor"}, factory_id=fid)["id"]
            await eventually(lambda: session(fresh))
            assert launches()[session(fresh)][0] != path
            with pytest.raises(ServiceError, match="revoked"):
                service.execute_member(path.read_text(), "factory.context")
        finally:
            await scheduler.close()

    asyncio.run(scenario())


@pytest.mark.parametrize(("role", "legacy"), [("team-lead", False), ("implementer", False), ("reviewer", False),
                                              ("verifier", False), ("team-lead", True)])
def test_multi_repo_member_launch_and_resume_directory(tmp_path, role, legacy):
    repos = [make_repository(tmp_path / name) for name in ("source-a", "source-b")]
    root = tmp_path / "trees"
    log = tmp_path / "launches"
    fixture = tmp_path / "fixture.py"
    fixture.write_text(FIXTURE.read_text().replace(
        'params = message["params"]',
        'params = message["params"]\n'
        f'        with open({str(log)!r}, "a") as out:\n'
        '            print(json.dumps([method, params["cwd"], os.getcwd()]), file=out)',
    ))

    async def scenario():
        service = Service(Database(tmp_path / "factory.db"))
        with service.db.transaction() as con:
            con.execute(
                """INSERT INTO harnesses(id, kind, command, args_json, env_allowlist_json,
                    supports_json, authority_json, priority, installed, healthy, created_at, updated_at,
                    native_resume_template)
                    VALUES ('fixture', 'acp', ?, ?, '[]', '{"native_resume_verified":true}',
                            '{}', 0, 1, 1, 'now', 'now', 'fixture resume {session_id}')""",
                (sys.executable, json.dumps([str(fixture)])),
            )
        factory = service.execute("factory.create", {
            "name": "alpha", "worktree_root": str(root), "repos": list(map(str, repos)),
            "bootstrap_supervisor": False,
        })
        fid = factory["id"]
        mid = service.execute("member.spawn", {"role": role, "harness": "fixture"}, factory_id=fid)["id"]
        expected = root / mid if legacy or role != "team-lead" else root
        if legacy:
            scheduler_module.provision_worktrees(root, mid, factory["repos"])
            with service.db.transaction() as con:
                con.execute("UPDATE members SET session_ref='mock-session' WHERE id=?", (mid,))

        async def open_member(method):
            starts = len(service.events({"type": "member.started"}, factory_id=fid))
            scheduler = Scheduler(service.db, mcp_command="xpedtr", poll_interval=0.01)
            await scheduler.start()
            try:
                await eventually(lambda: len(service.events({"type": "member.started"}, factory_id=fid)) > starts)
                await eventually(lambda: service.member_show({"id": mid}, factory_id=fid)["status"] == "idle")
                assert json.loads(log.read_text().splitlines()[-1]) == [method, str(expected), str(expected)]
                assert service.member_open({"id": mid}, factory_id=fid)["cwd"] == str(expected)
            finally:
                await scheduler.close()

        await open_member("session/load" if legacy else "session/new")
        for repo in factory["repos"]:
            assert (root / mid / repo["id"] / "file.txt").read_text() == "original"
        if not legacy:
            new_root = tmp_path / "new-root"
            service.factory_update({"patch": {"worktree_root": str(new_root)}}, factory_id=fid)
            await open_member("session/load")
            assert not new_root.exists()

    asyncio.run(scenario())


@pytest.mark.parametrize("placed", [True, False])
def test_worker_with_single_repo_task_launches_inside_its_own_worktree_of_that_repo(tmp_path, monkeypatch, placed):
    repos = [make_repository(tmp_path / name) for name in ("source-a", "source-b")]
    root = tmp_path / "trees"
    log = tmp_path / "launches"
    fixture = tmp_path / "fixture.py"
    fixture.write_text(FIXTURE.read_text().replace(
        'params = message["params"]',
        'params = message["params"]\n'
        f'        with open({str(log)!r}, "a") as out:\n'
        '            print(json.dumps([method, params["cwd"], os.getcwd()]), file=out)',
    ))
    if not placed:
        provision = scheduler_module.provision_worktrees
        monkeypatch.setattr(scheduler_module, "provision_worktrees", lambda *args: scheduler_module.Workspace(
            cwd=provision(*args).cwd, repositories={"other": root, "another": root}))

    async def scenario():
        service = Service(Database(tmp_path / "factory.db"))
        with service.db.transaction() as con:
            con.execute(
                """INSERT INTO harnesses(id, kind, command, args_json, env_allowlist_json,
                    supports_json, authority_json, priority, installed, healthy, created_at, updated_at,
                    native_resume_template)
                    VALUES ('fixture', 'acp', ?, ?, '[]', '{"native_resume_verified":true}',
                            '{}', 0, 1, 1, 'now', 'now', 'fixture resume {session_id}')""",
                (sys.executable, json.dumps([str(fixture)])),
            )
        factory = service.execute("factory.create", {
            "name": "alpha", "worktree_root": str(root), "repos": list(map(str, repos)),
            "bootstrap_supervisor": False,
        })
        fid = factory["id"]
        repo = factory["repos"][1]["id"]
        task = service.execute("task.create", {"title": "One repository", "repo_ids": [repo], "acceptance_criteria": ["done"]}, factory_id=fid)["id"]
        service.task_transition({"id": task, "to": "ready"}, factory_id=fid)
        mid = service.execute("member.spawn", {"role": "implementer", "harness": "fixture", "task": task}, factory_id=fid)["id"]
        expected = str(root / mid / repo)

        async def open_member(method, event="member.started"):
            seen = len(service.events({"type": event}, factory_id=fid))
            scheduler = Scheduler(service.db, mcp_command="xpedtr", poll_interval=0.01)
            await scheduler.start()
            try:
                await eventually(lambda: len(service.events({"type": event}, factory_id=fid)) > seen)
                if event == "member.started":
                    await eventually(lambda: service.member_show({"id": mid}, factory_id=fid)["status"] == "idle")
            finally:
                await scheduler.close()
            if event == "member.failed":
                return
            assert json.loads(log.read_text().splitlines()[-1]) == [method, expected, expected], log.read_text()
            assert service.member_open({"id": mid}, factory_id=fid)["cwd"] == expected

        if not placed:
            await open_member("session/new", "member.failed")
            assert not log.exists()
            assert "isolated worktree" in service.events({"type": "member.failed"}, factory_id=fid)[-1]["data"]["reason"]
            return
        await open_member("session/new")
        assert subprocess.run(["git", "-C", expected, "rev-parse", "--show-toplevel"], check=True,
                              capture_output=True, text=True).stdout.strip() == expected
        new_root = tmp_path / "new-root"
        service.factory_update({"patch": {"worktree_root": str(new_root)}}, factory_id=fid)
        await open_member("session/load")
        assert not new_root.exists() and not (Path(expected) / mid).exists()

    asyncio.run(scenario())


@pytest.mark.parametrize("named", [True, False])
def test_workers_on_a_multi_repo_card_each_launch_in_their_own_directory_never_the_factory_root(tmp_path, monkeypatch, named):
    repos = [make_repository(tmp_path / name) for name in ("source-a", "source-b")]
    root = tmp_path / "trees"
    log = tmp_path / "launches"
    fixture = tmp_path / "fixture.py"
    fixture.write_text(FIXTURE.read_text().replace(
        'params = message["params"]',
        'params = message["params"]\n'
        f'        with open({str(log)!r}, "a") as out:\n'
        '            print(json.dumps([method, params["cwd"], os.getcwd()]), file=out)',
    ))

    async def scenario():
        service = Service(Database(tmp_path / "factory.db"))
        with service.db.transaction() as con:
            con.execute(
                """INSERT INTO harnesses(id, kind, command, args_json, env_allowlist_json,
                    supports_json, authority_json, priority, installed, healthy, created_at, updated_at,
                    native_resume_template)
                    VALUES ('fixture', 'acp', ?, ?, '[]', '{"native_resume_verified":true}',
                            '{}', 0, 1, 1, 'now', 'now', 'fixture resume {session_id}')""",
                (sys.executable, json.dumps([str(fixture)])),
            )
        factory = service.execute("factory.create", {
            "name": "alpha", "worktree_root": str(root), "repos": list(map(str, repos)),
            "bootstrap_supervisor": False,
        })
        fid = factory["id"]
        repo_ids = [repo["id"] for repo in factory["repos"]]
        task = service.execute("task.create", {"title": "Assess both repositories", "repo_ids": repo_ids if named else [],
                                               "labels": ["design"], "acceptance_criteria": ["done"]}, factory_id=fid)["id"]
        for stage in ("ready", "plan", "implement"):
            service.task_transition({"id": task, "to": stage}, factory_id=fid)
        placed = {}

        async def open_member(mid, method):
            scheduler = Scheduler(service.db, mcp_command="xpedtr", poll_interval=0.01)
            seen = len(log.read_text().splitlines()) if log.exists() else 0
            await scheduler.start()
            try:
                await eventually(lambda: log.exists() and len(log.read_text().splitlines()) > seen)
                await eventually(lambda: service.member_show({"id": mid}, factory_id=fid)["status"] == "idle")
            finally:
                await scheduler.close()
            own = root / mid
            assert list(map(json.loads, log.read_text().splitlines()[seen:])) == [[method, str(own), str(own)]]
            assert service.member_open({"id": mid}, factory_id=fid)["cwd"] == str(own)
            for repo in repo_ids:
                assert subprocess.run(["git", "-C", str(own / repo), "rev-parse", "--show-toplevel"], check=True,
                                      capture_output=True, text=True).stdout.strip() == str(own / repo)
            return own

        moved_root = tmp_path / "moved-root"
        for role, following in (("implementer", "review"), ("reviewer", "verify"), ("verifier", "integrate")):
            mid = service.execute("member.spawn", {"role": role, "harness": "fixture", "task": task}, factory_id=fid)["id"]
            placed[role] = await open_member(mid, "session/new")
            # Resume stays in the launch directory even after the factory's worktree root changes.
            service.factory_update({"patch": {"worktree_root": str(moved_root)}}, factory_id=fid)
            assert await open_member(mid, "session/load") == placed[role]
            assert not moved_root.exists() and not (placed[role] / mid).exists()
            service.factory_update({"patch": {"worktree_root": str(root)}}, factory_id=fid)
            service.task_transition({"id": task, "to": following, "actor_member_id": mid}, factory_id=fid)
            service.member_stop({"id": mid}, factory_id=fid)
        launched = [json.loads(line)[1:] for line in log.read_text().splitlines()]
        assert len(set(placed.values())) == 3 and all([str(root)] * 2 != entry for entry in launched)
        assert all(not path.is_relative_to(other) for path in placed.values() for other in placed.values() if path != other)
        done = service.task_show({"id": task}, factory_id=fid)
        assert done["stage"] == "integrate" and len({done["implementer_id"], done["reviewer_id"], done["verifier_id"]}) == 3

        blocked = service.execute("member.spawn", {"role": "integrator", "harness": "fixture", "task": task}, factory_id=fid)["id"]
        provision = scheduler_module.provision_worktrees
        monkeypatch.setattr(scheduler_module, "provision_worktrees", lambda *args: scheduler_module.Workspace(
            cwd=root, repositories=provision(*args).repositories))
        failures = len(service.events({"type": "member.failed"}, factory_id=fid))
        scheduler = Scheduler(service.db, mcp_command="xpedtr", poll_interval=0.01)
        await scheduler.start()
        try:
            await eventually(lambda: len(service.events({"type": "member.failed"}, factory_id=fid)) > failures)
        finally:
            await scheduler.close()
        failed = service.events({"type": "member.failed"}, factory_id=fid)[0]
        assert (failed["member_id"], failed["data"]["reason"]) == (blocked, "worker has no isolated directory")
        assert len(log.read_text().splitlines()) == len(launched)

    asyncio.run(scenario())


def test_host_cap_limits_turns_across_factories_without_blocking_supervisor_restart(tmp_path, monkeypatch):
    repo = make_repository(tmp_path / "source")
    log = tmp_path / "acp.log"
    monkeypatch.setenv("MOCK_ACP_LOG", str(log))

    async def scenario():
        service = Service(Database(tmp_path / "factory.db"))
        service.setup()
        service.installation_update({"patch": {"host_concurrency_cap": 1}})
        with service.db.transaction() as con:
            con.execute(
                """INSERT INTO harnesses(id, kind, command, args_json, env_allowlist_json,
                    supports_json, authority_json, priority, installed, healthy, created_at, updated_at)
                    VALUES ('fixture', 'acp', ?, ?, '["MOCK_ACP_LOG"]', '{"native_resume_verified":true}',
                            '{}', 0, 1, 1, 'now', 'now')""",
                (sys.executable, json.dumps([str(FIXTURE)])),
            )
        factories = [service.factory_create({
            "name": name, "repos": [str(repo)], "worktree_root": str(tmp_path / name),
            "bootstrap_supervisor": name == "alpha",
        }) for name in ("alpha", "beta")]
        alpha, beta = (f["id"] for f in factories)
        supervisor = factories[0]["bootstrap"]["member_id"]
        first, second = (service.member_spawn({"role": "implementer"}, factory_id=f)["id"] for f in (alpha, beta))
        hold, entered, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
        overlap = []

        async def permission(member_id, request):
            if hold.is_set() and member_id == first:
                entered.set()
                await release.wait()
            elif entered.is_set() and not release.is_set():
                overlap.append(member_id)
            return "yes"

        def bootstrapped():
            with service.db.connect() as con:
                return con.execute(
                    "SELECT COUNT(DISTINCT member_id) FROM events WHERE type='scheduler.prompt_completed'"
                ).fetchone()[0] == 3

        scheduler = Scheduler(service.db, mcp_command="xpedtr", permission=permission, poll_interval=0.01)
        await scheduler.start()
        try:
            await eventually(bootstrapped)
            original = service.member_show({"id": supervisor}, factory_id=alpha)["session_ref"]
            hold.set()
            service.message_send({"to": first, "body": "Hold the only turn"}, factory_id=alpha)
            await asyncio.wait_for(entered.wait(), 4)
            queued = service.message_send({"to": second, "body": "Wait for capacity"}, factory_id=beta)
            replaced = service.factory_supervisor_restart({}, factory_id=alpha)["bootstrap"]["member_id"]
            await eventually(lambda: service.member_show({"id": replaced}, factory_id=alpha)["status"] == "idle")
            assert service.member_show({"id": replaced}, factory_id=alpha)["session_ref"] == original
            assert "session/load" in log.read_text().splitlines()

            def delivered():
                return next(m["delivered_at"] for m in service.message_list({}, factory_id=beta) if m["id"] == queued["id"])

            assert not delivered()
            release.set()
            await eventually(delivered)
            assert not overlap
        finally:
            release.set()
            await scheduler.close()

    asyncio.run(scenario())


def test_host_cap_serializes_fresh_cli_ready_turns(tmp_path):
    repo = make_repository(tmp_path / "source")
    script = tmp_path / "codex_fixture.py"
    script.write_text(
        "import json, os, sys, time\n"
        "from pathlib import Path\n"
        "home = Path(__file__).parent\n"
        "if 'resume' in sys.argv:\n"
        "    session = sys.argv[-3]\n"
        "else:\n"
        "    assert sys.argv[-1].endswith('single word READY.')\n"
        "    session = str(os.getpid())\n"
        "    with (home / 'opening').open('x'):\n"
        "        (home / ('ready-' + session)).touch()\n"
        "        while not (home / 'release').exists(): time.sleep(0.01)\n"
        "    (home / 'opening').unlink()\n"
        "print(json.dumps({'type': 'thread.started', 'thread_id': session}))\n"
        "print(json.dumps({'type': 'turn.completed'}))\n"
    )

    async def scenario():
        service = Service(Database(tmp_path / "factory.db"))
        service.setup()
        service.installation_update({"patch": {"host_concurrency_cap": 1}})
        factory = service.factory_create({"name": "cli", "repos": [str(repo)], "bootstrap_supervisor": False,
                                          "worktree_root": str(tmp_path / "trees")})
        with service.db.transaction() as con:
            con.execute(
                """INSERT INTO harnesses(id, kind, command, args_json, env_allowlist_json,
                    supports_json, authority_json, priority, installed, healthy, created_at, updated_at)
                    VALUES ('fixture', 'cli-codex', ?, ?, '[]', '{"native_resume_verified":true}',
                            '{}', 0, 1, 1, 'now', 'now')""",
                (sys.executable, json.dumps([str(script)])),
            )
            con.execute("""UPDATE harnesses SET native_resume_template='fixture resume {session}',
                           supports_json=json_set(supports_json,'$.native_resume',1) WHERE id='fixture'""")
        members = [service.member_spawn({"role": "implementer", "harness": "fixture"}, factory_id=factory["id"])["id"]
                   for _ in range(2)]

        def rows():
            return [service.member_show({"id": member}, factory_id=factory["id"]) for member in members]

        scheduler = Scheduler(service.db, mcp_command="xpedtr", poll_interval=0.01)
        await scheduler.start()
        try:
            await eventually(lambda: any(tmp_path.glob("ready-*")))
            assert sorted(row["status"] for row in rows()) == ["busy", "starting"]
            service.factory_attach({"harness": "fixture", "session_id": "external"}, factory_id=factory["id"])
            (tmp_path / "release").touch()
            await eventually(lambda: all(row["native_session_ref"] for row in rows()))
            assert {row["native_session_ref"] for row in rows()} == {p.name[6:] for p in tmp_path.glob("ready-*")}
            assert len(list(tmp_path.glob("ready-*"))) == 2
        finally:
            await scheduler.close()

    asyncio.run(scenario())


def test_durable_queue_pause_restart_and_stop(tmp_path, monkeypatch):
    log = tmp_path / "acp.log"
    prompt_log = tmp_path / "prompts.log"
    monkeypatch.setenv("MOCK_ACP_LOG", str(log))
    monkeypatch.setenv("MOCK_ACP_PROMPT_LOG", str(prompt_log))
    sources = [make_repository(tmp_path / "source-a"), make_repository(tmp_path / "source-b")]
    model_fixture = tmp_path / "model_fixture.py"
    session_result = '{"sessionId": session} if method == "session/new" else {}'
    options = '[{"id": "model", "category": "model", "type": "select", "currentValue": "fixture-model", "options": [{"value": "fixture-model"}]}]'
    model_fixture.write_text(FIXTURE.read_text().replace(
        session_result,
        f'{{"sessionId": session, "configOptions": {options}}} if method == "session/new" else {{"configOptions": {options}}}',
    ))

    async def scenario():
        service = Service(Database(tmp_path / "factory.db"))
        service.setup()
        root = tmp_path / "worktrees"
        factory = service.factory_create({"name": "alpha", "worktree_root": str(root), "repos": [str(path) for path in sources], "budget_usd": 1})
        with service.db.transaction() as connection:
            connection.execute(
                """
                INSERT INTO harnesses(id, kind, command, args_json, env_allowlist_json,
                    supports_json, authority_json, priority, installed, healthy, created_at, updated_at)
                    VALUES ('fixture', 'acp', ?, ?, '["MOCK_ACP_LOG","MOCK_ACP_PROMPT_LOG"]', ?, '{}', 0, 1, 1, 'now', 'now')
                """,
                (sys.executable, json.dumps([str(model_fixture)]), json.dumps({"native_resume_verified": True})),
            )
            connection.execute(
                "INSERT INTO models(id, harness_id, provider_model, cost_class) VALUES ('fixture-model', 'fixture', 'fixture-model', 'metered')"
            )
        member = service.member_spawn({"role": "implementer", "harness": "fixture", "model": "fixture-model"}, factory_id=factory["id"])
        member_id = member["id"]
        permission_count = 0
        entered = asyncio.Event()
        release = asyncio.Event()
        stop_entered = asyncio.Event()

        async def permission(member, request):
            nonlocal permission_count
            permission_count += 1
            if permission_count == 2:
                entered.set()
                await release.wait()
            if permission_count == 6:
                stop_entered.set()
                await asyncio.Event().wait()
            return "yes"

        scheduler = Scheduler(
            service.db, mcp_command="xpedtr", permission=permission, poll_interval=0.01,
        )
        scans = []
        lookup = scheduler._next

        def track_lookup(member):
            result = lookup(member)
            if result is None:
                scans.append(member["id"])
            return result

        monkeypatch.setattr(scheduler, "_next", track_lookup)
        await scheduler.start()
        await eventually(lambda: service.member_show({"id": member_id}, factory_id=factory["id"])["status"] == "idle")
        with service.db.connect() as connection:
            original_hash = connection.execute("SELECT token_hash FROM members WHERE id = ?", (member_id,)).fetchone()[0]
            assert original_hash and connection.execute(
                "SELECT COUNT(*) FROM events WHERE type = 'scheduler.prompt_completed' AND member_id = ?", (member_id,)
            ).fetchone()[0] == 1
        initial_prompt = json.loads(prompt_log.read_text().splitlines()[0])
        assert "Repository worktrees" in initial_prompt
        for repo in factory["repos"]:
            worktree = root / member_id / repo["id"]
            assert str(worktree) in initial_prompt
            assert (worktree / "file.txt").read_text() == "original"
        changed = root / member_id / factory["repos"][0]["id"] / "file.txt"
        changed.write_text("uncommitted")
        assert (sources[0] / "file.txt").read_text() == "original"

        await eventually(lambda: bool(scans))
        before = len(scans)
        await asyncio.sleep(0.1)
        assert len(scans) == before
        first = service.message_send({"to": member_id, "body": "first"}, factory_id=factory["id"])
        await asyncio.wait_for(entered.wait(), 1)
        second = service.message_send({"to": member_id, "body": "second"}, factory_id=factory["id"])
        service.factory_pause({}, factory_id=factory["id"])
        release.set()
        await eventually(lambda: service.message_list({}, factory_id=factory["id"])[1]["delivered_at"] is not None)
        assert service.message_list({}, factory_id=factory["id"])[0]["delivered_at"] is None
        service.factory_resume({}, factory_id=factory["id"])
        await eventually(lambda: service.message_list({}, factory_id=factory["id"])[0]["delivered_at"] is not None)
        service.message_ack({"id": first["id"]}, factory_id=factory["id"], member_id=member_id)
        messages = {message["id"]: message for message in service.message_list({}, factory_id=factory["id"])}
        assert messages[first["id"]]["acknowledged_at"]
        assert messages[second["id"]]["delivered_at"]

        await scheduler.close()
        with service.db.connect() as connection:
            row = connection.execute("SELECT status, token_hash, session_ref FROM members WHERE id = ?", (member_id,)).fetchone()
            assert tuple(row) == ("starting", None, "mock-session")
        service.role_update({"name": "implementer", "patch": {"instructions": "Updated brief."}, "scope": "factory"},
                            factory_id=factory["id"])
        scheduler = Scheduler(service.db, mcp_command="xpedtr", permission=permission, poll_interval=0.01)
        await scheduler.start()
        await eventually(lambda: service.member_show({"id": member_id}, factory_id=factory["id"])["status"] == "idle")
        with service.db.connect() as connection:
            new_hash = connection.execute("SELECT token_hash FROM members WHERE id = ?", (member_id,)).fetchone()[0]
            assert new_hash and original_hash != new_hash
            # The next session adopts the updated role instead of the version the member was created with.
            assert [row[0] for row in connection.execute(
                "SELECT role_version FROM runs WHERE member_id = ? ORDER BY started_at", (member_id,))
            ] == ["implementer@1", "implementer@2"]
            assert connection.execute("SELECT COUNT(*) FROM runs WHERE member_id = ?", (member_id,)).fetchone()[0] == 2
        assert log.read_text().splitlines().count("session/new") == 1
        assert log.read_text().splitlines().count("session/load") == 1
        assert changed.read_text() == "uncommitted"
        assert permission_count == 5
        pending = service.message_send({"to": member_id, "body": "pending"}, factory_id=factory["id"])
        await asyncio.wait_for(stop_entered.wait(), 4)
        service.member_stop({"id": member_id}, factory_id=factory["id"])
        await eventually(lambda: member_id not in scheduler.clients)
        with service.db.connect() as connection:
            assert connection.execute("SELECT token_hash FROM members WHERE id = ?", (member_id,)).fetchone()[0] is None
            assert connection.execute("SELECT delivered_at FROM messages WHERE id = ?", (pending["id"],)).fetchone()[0] is None
        await scheduler.close()

    asyncio.run(scenario())


def test_factory_pause_steers_active_xkodr_turn_and_resumes_without_dispatching_work(tmp_path, monkeypatch):
    log = tmp_path / "acp.log"
    prompt_log = tmp_path / "prompts.log"
    monkeypatch.setenv("MOCK_ACP_LOG", str(log))
    monkeypatch.setenv("MOCK_ACP_PROMPT_LOG", str(prompt_log))
    source = make_repository(tmp_path / "source")

    async def scenario():
        service = Service(Database(tmp_path / "factory.db"))
        service.setup()
        with service.db.transaction() as connection:
            connection.execute(
                """INSERT INTO harnesses(id, kind, command, args_json, env_allowlist_json,
                    supports_json, authority_json, priority, installed, healthy, created_at, updated_at)
                    VALUES ('fixture', 'acp', ?, ?, '["MOCK_ACP_LOG","MOCK_ACP_PROMPT_LOG"]',
                            '{"native_resume_verified":true}', '{}', 0, 1, 1, 'now', 'now')""",
                (sys.executable, json.dumps([str(FIXTURE)])),
            )
        factory = service.factory_create({
            "name": "alpha", "worktree_root": str(tmp_path / "trees"), "repos": [str(source)],
        })
        member_id = factory["bootstrap"]["member_id"]

        permission_count = 0
        entered = asyncio.Event()
        release = asyncio.Event()
        resume_entered = asyncio.Event()
        resume_release = asyncio.Event()
        gates = [(entered, release)]
        gate_next = False
        steered = asyncio.Event()
        steering_messages = []

        async def steer(_socket, _session, text):
            steering_messages.append(text)
            steered.set()
            return True

        monkeypatch.setattr(scheduler_module.tool_refresh, "is_xkodr", lambda _member: True)
        monkeypatch.setattr(scheduler_module.tool_refresh, "steer", steer)

        async def permission(*_):
            nonlocal permission_count, gate_next
            permission_count += 1
            if permission_count == 2 or gate_next:
                gate_next = False
                gate_entered, gate_release = gates.pop(0)
                gate_entered.set()
                await gate_release.wait()
            return "yes"

        scheduler = Scheduler(service.db, mcp_command="xpedtr", permission=permission, poll_interval=0.01)
        await scheduler.start()
        try:
            await eventually(lambda: service.member_show({"id": member_id}, factory_id=factory["id"])["status"] == "idle")
            inflight = service.message_send({"to": member_id, "body": "finish the current step"},
                                            factory_id=factory["id"])
            await asyncio.wait_for(entered.wait(), 4)
            service.factory_pause({}, factory_id=factory["id"])
            await asyncio.wait_for(steered.wait(), 4)
            assert steering_messages == [scheduler_module._FACTORY_PAUSE_PROMPT]
            release.set()
            await eventually(lambda: next(
                item for item in service.message_list({}, factory_id=factory["id"]) if item["id"] == inflight["id"]
            )["delivered_at"] is not None)
            queued = service.message_send({"to": member_id, "body": "must wait until resume"},
                                          factory_id=factory["id"])
            await asyncio.sleep(0.1)
            message = next(item for item in service.message_list({}, factory_id=factory["id"]) if item["id"] == queued["id"])
            assert message["delivered_at"] is None

            gates.append((resume_entered, resume_release))
            gate_next = True
            service.factory_resume({}, factory_id=factory["id"])
            await asyncio.wait_for(resume_entered.wait(), 4)
            service.factory_pause({}, factory_id=factory["id"])
            async with asyncio.timeout(4):
                while len(steering_messages) < 2:
                    await asyncio.sleep(0.01)
            assert steering_messages == [scheduler_module._FACTORY_PAUSE_PROMPT] * 2
            resume_release.set()
            await eventually(lambda: service.member_show({"id": member_id}, factory_id=factory["id"])["status"] == "idle")
            assert next(
                item for item in service.message_list({}, factory_id=factory["id"]) if item["id"] == queued["id"]
            )["delivered_at"] is None

            service.factory_resume({}, factory_id=factory["id"])
            await eventually(lambda: any(
                "Xpedtr event: factory resumed." in prompt
                for prompt in map(json.loads, prompt_log.read_text().splitlines())
            ))
            await eventually(lambda: next(
                item for item in service.message_list({}, factory_id=factory["id"]) if item["id"] == queued["id"]
            )["delivered_at"] is not None)
            prompts = list(map(json.loads, prompt_log.read_text().splitlines()))
            resume_index = next(i for i, prompt in enumerate(prompts) if "Xpedtr event: factory resumed." in prompt)
            message_index = next(i for i, prompt in enumerate(prompts) if "must wait until resume" in prompt)
            assert not any("Xpedtr event: factory paused." in prompt for prompt in prompts)
            assert resume_index < message_index
            with service.db.connect() as connection:
                assert connection.execute(
                    "SELECT 1 FROM events WHERE member_id=? AND type='scheduler.prompt_steered'",
                    (member_id,),
                ).fetchone()
            await eventually(lambda: service.member_show({"id": member_id}, factory_id=factory["id"])["status"] == "idle")
            service.factory_pause({}, factory_id=factory["id"])
            await eventually(lambda: sum(
                "Xpedtr event: factory paused." in prompt
                for prompt in map(json.loads, prompt_log.read_text().splitlines())
            ) == 1)
            assert len(steering_messages) == 2
            with service.db.connect() as connection:
                assert connection.execute(
                    "SELECT COUNT(*) FROM events WHERE member_id=? AND type='scheduler.prompt_steered'",
                    (member_id,),
                ).fetchone()[0] == 2
        finally:
            await scheduler.close()

    asyncio.run(scenario())


def test_missing_repositories_fail_closed_and_end_run(tmp_path):
    async def scenario():
        service = Service(Database(tmp_path / "factory.db"))
        service.setup()
        factory = service.factory_create({"name": "alpha", "worktree_root": str(tmp_path / "missing")})
        with service.db.transaction() as connection:
            connection.execute(
                """
                INSERT INTO harnesses(id, kind, command, args_json, env_allowlist_json,
                    supports_json, authority_json, priority, installed, healthy, created_at, updated_at)
                VALUES ('fixture', 'acp', ?, ?, '[]', ?, '{}', 0, 1, 1, 'now', 'now')
                """,
                (sys.executable, json.dumps([str(FIXTURE)]), json.dumps({"native_resume_verified": True})),
            )
        member = service.member_spawn({"role": "implementer", "harness": "fixture"}, factory_id=factory["id"])
        scheduler = Scheduler(service.db, mcp_command="xpedtr", poll_interval=0.01)
        await scheduler.start()
        await eventually(lambda: service.member_show({"id": member["id"]}, factory_id=factory["id"])["status"] == "failed")
        with service.db.connect() as connection:
            assert connection.execute("SELECT token_hash FROM members WHERE id = ?", (member["id"],)).fetchone()[0] is None
            assert connection.execute("SELECT ended_at FROM runs WHERE member_id = ?", (member["id"],)).fetchone()[0]
            row = connection.execute(
                "SELECT data_json FROM events WHERE member_id = ? AND type = 'member.failed'", (member["id"],)
            ).fetchone()
            assert json.loads(row[0])["reason"] == "factory has no repositories"
        await scheduler.close()

    asyncio.run(scenario())


def test_configuration_change_during_provisioning_fails_before_launch(tmp_path, monkeypatch):
    source = make_repository(tmp_path / "source")
    entered = threading.Event()
    release = threading.Event()
    provision = scheduler_module.provision_worktrees

    def delayed_provision(*args):
        entered.set()
        if not release.wait(10):
            raise RuntimeError("test timed out waiting to release provisioning")
        return provision(*args)

    monkeypatch.setattr(scheduler_module, "provision_worktrees", delayed_provision)

    async def scenario():
        service = Service(Database(tmp_path / "factory.db"))
        service.setup()
        factory = service.factory_create({
            "name": "alpha", "worktree_root": str(tmp_path / "worktrees"), "repos": [str(source)]
        })
        with service.db.transaction() as connection:
            connection.execute(
                """
                INSERT INTO harnesses(id, kind, command, args_json, env_allowlist_json,
                    supports_json, authority_json, priority, installed, healthy, created_at, updated_at)
                VALUES ('fixture', 'acp', ?, ?, '[]', ?, '{}', 0, 1, 1, 'now', 'now')
                """,
                (sys.executable, json.dumps([str(FIXTURE)]), json.dumps({"native_resume_verified": True})),
            )
        member = service.member_spawn({"role": "implementer", "harness": "fixture"}, factory_id=factory["id"])
        scheduler = Scheduler(service.db, mcp_command="xpedtr", poll_interval=0.01)
        await scheduler.start()
        assert await asyncio.to_thread(entered.wait, 10)
        service.factory_update({"patch": {"worktree_root": str(tmp_path / "changed")}}, factory_id=factory["id"])
        release.set()
        await eventually(lambda: service.member_show({"id": member["id"]}, factory_id=factory["id"])["status"] == "failed")
        with service.db.connect() as connection:
            row = connection.execute(
                "SELECT data_json FROM events WHERE member_id = ? AND type = 'member.failed'", (member["id"],)
            ).fetchone()
            assert json.loads(row[0])["reason"] == "factory worktree configuration changed during provisioning"
            assert connection.execute("SELECT session_ref, token_hash FROM members WHERE id = ?", (member["id"],)).fetchone()[:] == (None, None)
        assert member["id"] not in scheduler.clients
        await scheduler.close()

    asyncio.run(scenario())


def test_unconfirmed_selection_fails_before_prompt(tmp_path, monkeypatch):
    log = tmp_path / "safety.log"
    monkeypatch.setenv("MOCK_ACP_LOG", str(log))
    source = make_repository(tmp_path / "source")

    async def scenario():
        service = Service(Database(tmp_path / "factory.db"))
        service.setup()
        with service.db.transaction() as connection:
            connection.execute(
                """
                INSERT INTO harnesses(id, kind, command, args_json, env_allowlist_json,
                    supports_json, authority_json, priority, installed, healthy, created_at, updated_at)
                VALUES ('fixture', 'acp', ?, ?, '["MOCK_ACP_LOG"]', ?, '{}', 0, 1, 1, 'now', 'now')
                """,
                (sys.executable, json.dumps([str(FIXTURE)]), json.dumps({"native_resume_verified": True})),
            )
            connection.executemany(
                "INSERT INTO models(id, harness_id, provider_model, cost_class) VALUES (?, 'fixture', ?, ?)",
                [("subscription", "subscription", "subscription"), ("metered", "metered", "metered")],
            )
        cases = [
            ("unconfirmed", "metered", 1, "ACPError"),
        ]
        for name, model, budget, reason in cases:
            factory = service.factory_create({
                "name": name, "worktree_root": str(tmp_path / f"worktrees-{name}"),
                "repos": [str(source)], "budget_usd": budget, "bootstrap_supervisor": False,
            })
            member = service.member_spawn({"role": "supervisor", "harness": "fixture", "model": model}, factory_id=factory["id"])
            scheduler = Scheduler(service.db, mcp_command="xpedtr", poll_interval=0.01)
            await scheduler.start()
            await eventually(lambda: service.member_show({"id": member["id"]}, factory_id=factory["id"])["status"] == "failed")
            with service.db.connect() as connection:
                event = connection.execute(
                    "SELECT data_json FROM events WHERE member_id = ? AND type = 'member.failed'",
                    (member["id"],),
                ).fetchone()
                assert json.loads(event[0])["reason"].startswith(reason)
            await scheduler.close()
        assert log.read_text().splitlines() == ["initialize", "session/new"]

    asyncio.run(scenario())


def test_stopped_wake_requires_new_targeted_work_capacity_and_session(tmp_path):
    service = Service(Database(tmp_path / "factory.db"))
    service.setup()
    factory = service.factory_create({"name": "wake", "concurrency_cap": 1, "budget_usd": 1})
    factory_id = factory["id"]
    with service.db.transaction() as connection:
        connection.execute(
            """INSERT INTO harnesses(id, kind, command, args_json, env_allowlist_json,
               supports_json, authority_json, priority, installed, healthy, created_at, updated_at)
               VALUES ('fixture', 'acp', ?, '[]', '[]', ?, '{}', 0, 1, 1, 'now', 'now')""",
            (sys.executable, json.dumps({"native_resume_verified": True})),
        )
        connection.execute(
            "INSERT INTO models(id, harness_id, provider_model, cost_class) VALUES ('fixture-model', 'fixture', 'model', 'metered')"
        )
    member = service.member_spawn({"role": "supervisor", "harness": "fixture", "model": "fixture-model"}, factory_id=factory_id)
    member_id = member["id"]
    service.message_send({"to": member_id, "body": "before stop"}, factory_id=factory_id)
    service.member_stop({"id": member_id}, factory_id=factory_id)
    scheduler = Scheduler(service.db, mcp_command="xpedtr")

    def status():
        return service.member_show({"id": member_id}, factory_id=factory_id)["status"]

    scheduler._wake_stopped(member_id)
    assert status() == "stopped"
    service.message_send({"to": member_id, "body": "after stop"}, factory_id=factory_id)
    scheduler._wake_stopped(member_id)
    assert status() == "stopped"  # No persisted session to load.
    with service.db.transaction() as connection:
        connection.execute("UPDATE members SET session_ref = 'saved' WHERE id = ?", (member_id,))
    other = service.member_spawn({"role": "supervisor", "harness": "fixture", "model": "fixture-model"}, factory_id=factory_id)
    scheduler._wake_stopped(member_id)
    assert status() == "stopped"
    with service.db.transaction() as connection:
        connection.execute("UPDATE factories SET concurrency_cap = 2 WHERE id = ?", (factory_id,))
        connection.execute("UPDATE installation_settings SET value_json = '1' WHERE key = 'host_concurrency_cap'")
    scheduler._wake_stopped(member_id)
    assert status() == "starting"
    service.member_stop({"id": member_id}, factory_id=factory_id)
    service.message_send({"to": member_id, "body": "resume again"}, factory_id=factory_id)
    service.member_stop({"id": other["id"]}, factory_id=factory_id)
    with service.db.transaction() as connection:
        connection.execute("UPDATE harnesses SET healthy = 0 WHERE id = 'fixture'")
    scheduler._wake_stopped(member_id)
    assert status() == "stopped"
    with service.db.transaction() as connection:
        connection.execute("UPDATE harnesses SET healthy = 1 WHERE id = 'fixture'")
    scheduler._wake_stopped(member_id)
    assert status() == "starting"

    service.member_stop({"id": member_id}, factory_id=factory_id)
    scheduler._wake_stopped(member_id)
    assert status() == "stopped"
    task = service.task_create({"title": "assigned", "acceptance_criteria": ["done"]}, factory_id=factory_id)
    service.task_transition({"id": task["id"], "to": "ready"}, factory_id=factory_id)
    service.task_claim({"id": task["id"], "member_id": member_id}, factory_id=factory_id)
    scheduler._wake_stopped(member_id)
    assert status() == "starting"
    service.member_stop({"id": member_id}, factory_id=factory_id)
    service.task_block({"id": task["id"], "on": "external", "reason": "waiting"}, factory_id=factory_id)
    service.task_unblock({"id": task["id"]}, factory_id=factory_id)
    scheduler._wake_stopped(member_id)
    assert status() == "starting"


@pytest.mark.parametrize('method,fault,expected', [
    ('session/prompt', 'cannot resume model route openai/example: app-server connection is closed', (2, 1, 1, 2, True)),
    ('session/load', 'app-server connection is closed', (2, 0, 2, 1, True)),
    ('session/new', 'connection reset by peer', (2, 1, 0, 0, False)),
    ('initialize', 'connection refused', (2, 1, 0, 1, True)),
    ('pre-write', 'ACP process exited', (2, 1, 1, 1, True)),
    ('pre-config', 'ACP process exited', (2, 1, 1, 1, True)),
    ('session/prompt', 'stream disconnected before completion', (2, 1, 1, 1, False)),
])
def test_scheduler_reconnects_without_duplicating_ambiguous_prompt(tmp_path, monkeypatch, method, fault, expected):
    repo = make_repository(tmp_path / 'repo')
    log = tmp_path / 'acp.log'
    monkeypatch.setenv('MOCK_ACP_LOG', str(log))
    monkeypatch.setattr(scheduler_module, '_RECONNECT_DELAYS', (0.01, 0.02))
    fixture = tmp_path / 'adapter.py'
    marker = tmp_path / 'interrupted'
    fixture.write_text(FIXTURE.read_text().replace('    if method == "initialize":', f'''
    if method == {method!r} and not os.path.exists({str(marker)!r}):
        open({str(marker)!r}, 'w').close()
        send({{"id": message['id'], "error": {{"code": -32000, "message": {fault!r}}}}})
        continue
    if method == "initialize":'''))

    async def scenario():
        service = Service(Database(tmp_path / 'factory.db'))
        service.setup()
        with service.db.transaction() as con:
            con.execute("""INSERT INTO harnesses(id,kind,command,args_json,env_allowlist_json,supports_json,
                authority_json,priority,installed,healthy,created_at,updated_at) VALUES
                ('fixture','acp',?,?,'["MOCK_ACP_LOG"]','{"native_resume_verified":true}','{}',0,1,1,'now','now')""",
                (sys.executable, json.dumps([str(fixture)])))
        factory = service.factory_create({'name': 'retry', 'repos': [str(repo)], 'worktree_root': str(tmp_path / 'trees')})
        mid = factory['bootstrap']['member_id']
        if method == 'pre-config':
            original_open = scheduler_module.ACPClient.open_session

            async def fail_config(client, **kwargs):
                session = await original_open(client, **kwargs)
                if not kwargs['session_id']:
                    client.process.kill()
                    await client.process.wait()
                    await client.reader
                    await client.request('session/set_config_option', {'sessionId': session})
                return session

            monkeypatch.setattr(scheduler_module.ACPClient, 'open_session', fail_config)
        if method == 'pre-write':
            original = scheduler_module.ACPClient.prompt

            async def close_before_write(client, text):
                if not marker.exists():
                    marker.touch()
                    client.process.kill()
                    await client.process.wait()
                    await client.reader
                return await original(client, text)

            monkeypatch.setattr(scheduler_module.ACPClient, 'prompt', close_before_write)
        if method == 'session/load':
            scheduler_module.provision_worktrees(factory['worktree_root'], mid, factory['repos'])
            with service.db.transaction() as con:
                con.execute("UPDATE members SET session_ref='mock-session' WHERE id=?", (mid,))
        scheduler = Scheduler(service.db, mcp_command='xpedtr', poll_interval=0.01)
        await scheduler.start()
        try:
            def finished():
                with service.db.connect() as con:
                    return con.execute('SELECT 1 FROM events WHERE member_id=? AND type=?',
                                       (mid, 'scheduler.prompt_completed' if expected[-1] else 'member.failed')).fetchone()
            await eventually(finished)
            methods = log.read_text().splitlines()
            assert tuple(methods.count(name) for name in ('initialize', 'session/new', 'session/load', 'session/prompt')) == expected[:4]
            with service.db.connect() as con:
                assert con.execute("SELECT 1 FROM inbox_items WHERE json_extract(details_json,'$.failure_reason') LIKE ?",
                                   ('%' + fault + '%',)).fetchone()
        finally:
            await scheduler.close()

    asyncio.run(scenario())


@pytest.mark.parametrize('kind', ['cli-claude', 'cli-codex'])
def test_scheduler_retries_cli_provider_refusal_on_native_session(tmp_path, monkeypatch, kind):
    root = make_repository(tmp_path / 'repo')
    adapter, calls = tmp_path / 'cli', tmp_path / 'calls'
    adapter.write_text(f'''#!{sys.executable}
import json, sys
from pathlib import Path
if '--help' in sys.argv:
    raise SystemExit
log = Path({str(calls)!r})
first = not log.exists()
with log.open('a') as f: print(json.dumps(sys.argv[1:]), file=f)
def emit(**event): print(json.dumps(event))
if {kind!r} == 'cli-claude':
    emit(type='system', subtype='init', session_id='saved')
    emit(type='result', is_error=first, result='ECONNREFUSED' if first else 'OK')
else:
    emit(type='thread.started', thread_id='saved')
    if first: emit(type='turn.failed', error={{'message':'ECONNREFUSED'}})
    else: emit(type='turn.completed')
''')
    adapter.chmod(0o700)
    monkeypatch.setattr(scheduler_module, '_RECONNECT_DELAYS', (0.01,))

    async def scenario():
        service = Service(Database(tmp_path / 'factory.db'))
        service.setup()
        with service.db.transaction() as con:
            con.execute("""INSERT INTO harnesses(id,kind,command,args_json,env_allowlist_json,supports_json,
                authority_json,priority,installed,healthy,created_at,updated_at) VALUES
                ('fixture',?,?,'[]','[]','{"native_resume_verified":true}','{}',0,1,1,'now','now')""", (kind, str(adapter)))
        factory = service.factory_create({'name': 'retry', 'repos': [str(root)], 'worktree_root': str(tmp_path / 'wt')})
        mid = factory['bootstrap']['member_id']
        scheduler_module.provision_worktrees(factory['worktree_root'], mid, factory['repos'])
        with service.db.transaction() as con:
            con.execute("UPDATE members SET session_ref='saved' WHERE id=?", (mid,))
        scheduler = Scheduler(service.db, mcp_command='xpedtr', poll_interval=.02)
        await scheduler.start()
        try:
            await eventually(lambda: service.events({'type': 'scheduler.prompt_completed'}, factory_id=factory['id']))
            argv = list(map(json.loads, calls.read_text().splitlines()))
            assert len(argv) == 2 and argv[0][-1] == argv[1][-1]
            assert all('saved' in args and ('--resume' if kind == 'cli-claude' else 'resume') in args for args in argv)
        finally:
            await scheduler.close()

    asyncio.run(scenario())


def test_search_scope_preserves_full_size_xkodr_role():
    text = 'é' * 5000
    member = {'instructions': text, 'harness_kind': 'acp', 'command': 'xkodr-acp'}
    scheduler_module._scope_searches(member)
    assert member['instructions'] == text
    assert 'Downloads' in member['search_scope_prompt']


def test_poll_does_not_rescan_completion_history_for_every_event(tmp_path):
    service = Service(Database(tmp_path / 'factory.db'))
    service.setup()
    factory = service.factory_create({'name': 'history'})['id']
    scheduler = Scheduler(service.db, mcp_command='xpedtr')
    member = {'factory_id': factory, 'id': 'worker', 'role_name': 'implementer', 'harness_kind': 'cli-codex', 'repositories': []}
    with service.db.transaction() as con:
        for _ in range(500):
            service._event(con, factory, 'user', 'member.spawn_requested', member_id='worker')
            event = con.execute('SELECT last_insert_rowid()').fetchone()[0]
            service._event(con, factory, 'scheduler', 'scheduler.prompt_completed',
                           member_id='worker', data={'event_id': event})
        service._event(con, factory, 'scheduler', 'scheduler.prompt_completed', member_id='worker')
        service._event(con, factory, 'user', 'member.spawn_requested', member_id='worker')
        pending = con.execute('SELECT last_insert_rowid()').fetchone()[0]
        # Bound VM work rather than elapsed time: a quadratic scan takes millions of steps.
        con.set_progress_handler(lambda: 1, 500_000)
        try:
            assert scheduler._next(member)[:2] == ('event', str(pending))
        finally:
            con.set_progress_handler(None, 0)


def test_idle_loop_skips_scans_until_the_database_changes(tmp_path, monkeypatch):
    async def scenario():
        service = Service(Database(tmp_path / "factory.db"))
        service.setup()
        scans = []
        monkeypatch.setattr(scheduler_module, "dispatch_ready", lambda *args: scans.append(1))
        scheduler = Scheduler(service.db, mcp_command="xpedtr", poll_interval=0.01)
        await scheduler.start()
        try:
            await eventually(lambda: bool(scans))
            before = len(scans)
            await asyncio.sleep(0.2)
            assert len(scans) == before
            service.factory_create({"name": "alpha"})
            async with asyncio.timeout(1):  # well inside the 2 s timed rescan
                await eventually(lambda: len(scans) > before)
        finally:
            await scheduler.close()

    asyncio.run(scenario())
