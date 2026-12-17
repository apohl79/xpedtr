import json
import os
import subprocess
import sys
import time

import pytest

from xpedtr.client import Client


@pytest.fixture
def daemon(tmp_path, monkeypatch):
    home = tmp_path / "home"
    monkeypatch.setenv("XPEDTR_HOME", str(home))
    processes = []

    def start():
        process = subprocess.Popen(
            [sys.executable, "-m", "xpedtr.cli", "serve"],
            env=os.environ.copy(), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        processes.append(process)
        runtime = home / "daemon.json"
        for _ in range(150):
            if runtime.exists() and json.loads(runtime.read_text())["pid"] == process.pid:
                return process
            if process.poll() is not None:
                raise AssertionError(process.communicate())
            time.sleep(0.05)
        raise AssertionError("daemon failed to start")

    yield start
    for process in processes:
        if process.poll() is None:
            process.terminate()
        process.communicate(timeout=10)


def test_settings_history_and_factory_configuration_via_daemon(daemon):
    process = daemon()
    client = Client()
    defaults = client.execute("installation.show", {})
    assert defaults["permission_mode"] == "yolo"
    before = client.execute("factory.create", {"name": "before"})
    settings = client.execute("installation.update", {"patch": {
        "permission_mode": "guarded", "host_concurrency_cap": 3, "ui_theme": "dark",
        "default_stages": ["new", "ready", "implement", "security", "review", "verify", "integrate", "done"],
    }})
    assert settings["host_concurrency_cap"] == 3
    after = client.execute("factory.create", {"name": "after"})
    assert after["policy"]["permission_mode"] == "guarded"
    assert before["policy"]["permission_mode"] == "yolo"
    assert "security" in [stage["name"] for stage in client.execute("pipeline.show", {}, factory_id=after["id"])]
    assert "security" not in [stage["name"] for stage in client.execute("pipeline.show", {}, factory_id=before["id"])]

    changed = client.execute("factory.update", {"patch": {
        "name": "renamed", "color": "#abcdef", "worktree_root": "/tmp/xpedtr-work",
        "concurrency_cap": 2, "tracker": {"kind": "internal"},
    }}, factory_id=after["id"])
    assert changed["name"] == "renamed" and changed["concurrency_cap"] == 2
    role = client.execute("role.update", {"name": "reviewer", "scope": "factory",
        "patch": {"instructions": "Check the change", "stages": ["review", "security"]}}, factory_id=after["id"])
    assert role["version"] == 2
    history = client.execute("role.history", {"name": "reviewer"}, factory_id=after["id"])
    assert [item["version"] for item in history] == [1, 2]
    diff = client.execute("role.diff", {"name": "reviewer", "from_version": 1, "to_version": 2}, factory_id=after["id"])
    assert diff["changes"]["instructions"]["to"] == "Check the change"
    assert diff["changes"]["stages"]["to"] == ["review", "security"]
    assert len(client.execute("role.history", {"name": "reviewer"}, factory_id=before["id"])) == 1
    with pytest.raises(RuntimeError, match="positive integer"):
        client.execute("installation.update", {"patch": {"host_concurrency_cap": 0}})
    with pytest.raises(RuntimeError, match="role version not found"):
        client.execute("role.diff", {"name": "reviewer", "from_version": 1, "to_version": 9}, factory_id=after["id"])
    invalid = ["new", {"name": "review", "gates": {"unknown": True}}, "done"]
    with pytest.raises(RuntimeError, match="unknown pipeline gate"):
        client.execute("installation.update", {"patch": {"default_stages": invalid}})
    with pytest.raises(RuntimeError, match="unknown pipeline gate"):
        client.execute("pipeline.set", {"stages": invalid}, factory_id=after["id"])

    process.terminate()
    process.communicate(timeout=10)
    daemon()
    assert client.execute("installation.show", {})["host_concurrency_cap"] == 3
    assert client.execute("factory.show", {}, factory_id=after["id"])["name"] == "renamed"
    assert client.execute("role.diff", {"name": "reviewer", "from_version": 1, "to_version": 2}, factory_id=after["id"]) == diff


def test_installation_role_update_without_selected_factory(daemon):
    daemon()
    client = Client()
    role = client.execute("role.update", {"name": "reviewer", "scope": "installation",
        "patch": {"instructions": "Updated before any factory"}})
    assert role["version"] == 2
    history = client.execute("role.history", {"name": "reviewer", "scope": "installation"})
    assert [item["version"] for item in history] == [1, 2]
    factory = client.execute("factory.create", {"name": "first"})
    assert client.execute("role.show", {"name": "reviewer"}, factory_id=factory["id"])["instructions"] == "Updated before any factory"
