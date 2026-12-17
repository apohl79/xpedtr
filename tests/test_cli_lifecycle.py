from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path


def test_factory_lifecycle_through_cli(tmp_path: Path) -> None:
    env = {**os.environ, "XPEDTR_HOME": str(tmp_path / "home")}
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    runtime = Path(env["XPEDTR_HOME"]) / "daemon.json"
    processes: list[subprocess.Popen] = []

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

    def run(*args: str, expected: int = 0):
        result = subprocess.run(
            [sys.executable, "-m", "xpedtr.cli", *args, "--json"],
            env=env, capture_output=True, text=True, timeout=30,
        )
        assert result.returncode == expected, (args, result.stdout, result.stderr)
        return json.loads(result.stdout)

    try:
        daemon = start()
        assert run("setup", "--permission-mode", "guarded")["ready"]
        defaults = {role["name"]: role for role in run("role", "defaults")}
        factory = run("factory", "create", "lifecycle", "--from-defaults")
        factory_id = factory["id"]
        assert run("factory", "select", factory_id)["id"] == factory_id
        assert run("role", "show", "supervisor")["instructions"] == defaults["supervisor"]["instructions"]
        assert Path(run("repo", "add", str(repo))["path"]) == repo.resolve()
        assert run("role", "create", "analyst", "--instructions", "Analyze")["name"] == "analyst"
        assert run("role", "update", "analyst", "--patch", '{"instructions":"Review"}')["version"] == 2
        task = run("task", "create", "--title", "Lifecycle", "--acceptance", "Observed")
        task_id = task["id"]
        for stage in ("ready", "plan", "implement"):
            assert run("task", "transition", task_id, "--to", stage)["stage"] == stage
        assert "error" in run("task", "transition", task_id, "--to", "review", expected=1)
        assert run("factory", "pause")["status"] == "paused"
        assert run("factory", "resume")["status"] == "active"
        assert any(event["type"] == "task.transitioned" for event in run("events"))

        daemon.terminate()
        daemon.communicate(timeout=10)
        start()
        assert run("factory", "show")["id"] == factory_id
        assert run("task", "show", task_id)["stage"] == "implement"
        assert run("role", "show", "analyst")["instructions"] == "Review"
        assert len(run("repo", "list")) == 1
        assert run("factory", "archive", "--yes")["status"] == "archived"
        assert "confirmation" in run("factory", "delete", factory_id, expected=1)["error"]
        assert run("factory", "delete", factory_id, "--yes") == {"id": factory_id, "deleted": True}
        assert run("factory", "list") == []
        assert (repo / ".git").is_dir()
    finally:
        for process in processes:
            if process.poll() is None:
                process.terminate()
            process.communicate(timeout=10)
