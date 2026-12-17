from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path


def test_catalog_cli_against_daemon(tmp_path: Path) -> None:
    env = {**os.environ, "XPEDTR_HOME": str(tmp_path / "home")}
    daemon = subprocess.Popen(
        [sys.executable, "-m", "xpedtr.cli", "serve"],
        env=env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
    )

    def run(*args: str, expected: int = 0):
        result = subprocess.run(
            [sys.executable, "-m", "xpedtr.cli", *args, "--json"],
            env=env, capture_output=True, text=True, timeout=30,
        )
        assert result.returncode == expected, (result.stdout, result.stderr)
        return json.loads(result.stdout)

    try:
        for _ in range(200):
            if (Path(env["XPEDTR_HOME"]) / "daemon.json").exists():
                break
            assert daemon.poll() is None
            time.sleep(0.05)
        else:
            raise AssertionError("daemon did not start")

        assert run("harness", "create", "local-test", "--command", "/usr/bin/true")["id"] == "local-test"
        assert run("harness", "update", "local-test", "--patch", '{"priority":4}')["priority"] == 4
        assert any(item["id"] == "local-test" for item in run("harness", "list"))
        assert run("model", "list") == []
        assert run("harness", "default")["default_harness"] is None
        run("harness", "remove", "local-test", "--yes")
        assert not any(item["id"] == "local-test" for item in run("harness", "list"))
        run("factory", "create", "roles")
        assert "threads" in run("conversation", "list")
        assert run(
            "role", "create", "guard", "--instructions", "Review", "--permission-mode", "guarded"
        )["permission_mode"] == "guarded"
        assert run("role", "update", "guard", "--patch", '{"permission_mode":null}')["permission_mode"] is None
    finally:
        if daemon.poll() is None:
            daemon.terminate()
        daemon.communicate(timeout=10)
