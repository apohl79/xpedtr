from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

from test_daemon import seed_model
from xpedtr.db import Database


def test_cli_lifecycle_with_mock_acp(tmp_path: Path) -> None:
    env = {key: os.environ[key] for key in ("PATH", "HOME", "PYTHONPATH", "LANG") if key in os.environ}
    env["XPEDTR_HOME"] = str(tmp_path / "home")
    processes: list[subprocess.Popen] = []
    runtime = Path(env["XPEDTR_HOME"]) / "daemon.json"

    def start() -> subprocess.Popen:
        process = subprocess.Popen(
            [sys.executable, "-m", "xpedtr.cli", "serve"],
            env=env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
        )
        processes.append(process)
        for _ in range(200):
            if runtime.exists() and json.loads(runtime.read_text())["pid"] == process.pid:
                return process
            assert process.poll() is None
            time.sleep(0.05)
        raise AssertionError("daemon did not start")

    def run(*args: str):
        result = subprocess.run(
            [sys.executable, "-m", "xpedtr.cli", *args, "--json"],
            env=env, capture_output=True, text=True, timeout=30,
        )
        assert result.returncode == 0, (args, result.stdout, result.stderr)
        return json.loads(result.stdout)

    try:
        daemon = start()
        assert run("setup")["ready"]
        factory = run("factory", "create", "acceptance", "--budget-usd", "1")
        assert run("factory", "select", factory["id"])["id"] == factory["id"]
        repos = []
        for name in ("first", "second"):
            repo = tmp_path / name
            repo.mkdir()
            subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
            (repo / "file.txt").write_text("test")
            subprocess.run(["git", "-C", str(repo), "add", "file.txt"], check=True)
            subprocess.run(
                ["git", "-C", str(repo), "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                 "-c", "commit.gpgsign=false", "commit", "-qm", "initial"],
                check=True,
            )
            repos.append(run("repo", "add", str(repo))["id"])
        assert len(run("repo", "list")) == 2
        run("role", "create", "analyst", "--instructions", "Analyze")
        task = run("task", "create", "--title", "Acceptance", "--acceptance", "Observed")
        assert run("task", "block", task["id"], "--on", "external", "--reason", "Waiting")["state"] == "blocked"
        assert run("task", "unblock", task["id"])["state"] == "in_progress"
        decision = run("decision", "record", "--question", "Which approach?", "--answer", "Smallest")
        run("harness", "detect")
        assert isinstance(run("harness", "list"), list)

        fixture = tmp_path / "mock_acp.py"
        source = (Path(__file__).parent / "fixtures" / "mock_xkodr_acp.py").read_text()
        original = '{"sessionId": session} if method == "session/new" else {}'
        options = '[{"id": "model", "category": "model", "type": "select", "currentValue": "fixture-model", "options": [{"value": "fixture-model"}]}]'
        assert original in source
        fixture.write_text(source.replace(
            original,
            f'{{"sessionId": session, "configOptions": {options}}} if method == "session/new" else {{"configOptions": {options}}}',
        ))
        # This isolated test fixture bypasses native-resume verification; it is not evidence for a real harness.
        with Database(Path(env["XPEDTR_HOME"]) / "factory.db").transaction() as connection:
            connection.execute(
                """INSERT INTO harnesses(id, kind, command, args_json, env_allowlist_json,
                   supports_json, authority_json, priority, installed, healthy, created_at, updated_at)
                   VALUES ('fixture', 'acp', ?, ?, '[]', ?, '{}', 0, 1, 1, 'now', 'now')""",
                (sys.executable, json.dumps([str(fixture)]), json.dumps({"native_resume_verified": True})),
            )
        seed_model(env, "fixture-model", "fixture", "fixture-model", "metered")
        member = run("member", "spawn", "analyst", "--harness", "fixture", "--model", "fixture-model")
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            if run("member", "show", member["id"])["session_ref"]:
                break
            time.sleep(0.1)
        else:
            raise AssertionError("mock member did not start")
        assert run("member", "stop", member["id"], "--yes")["status"] == "stopped"
        types = {event["type"] for event in run("events")}
        assert {"task.blocked", "task.unblocked", "decision.recorded"} <= types
        retro = run("retro", "generate")
        assert run("retro", "show", retro["id"])["id"] == retro["id"]
        assert run("factory", "pause")["status"] == "paused"
        assert run("factory", "resume")["status"] == "active"
        daemon.terminate()
        daemon.communicate(timeout=10)
        start()
        assert {repo["id"] for repo in run("repo", "list")} == set(repos)
        assert run("task", "show", task["id"])["state"] == "in_progress"
        assert run("decision", "show", decision["id"])["answer"] == "Smallest"
        assert run("member", "show", member["id"])["status"] == "stopped"
    finally:
        for process in processes:
            if process.poll() is None:
                process.terminate()
            process.communicate(timeout=10)
