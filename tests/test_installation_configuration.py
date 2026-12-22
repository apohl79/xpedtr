import json
import os
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest

from xpedtr.client import Client
from xpedtr.db import Database
from xpedtr.service import Service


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


def test_investigator_settings_via_cli(daemon, tmp_path, monkeypatch):
    source = tmp_path / "checkout"
    source.symlink_to(Path(__file__).resolve().parents[1], target_is_directory=True)
    process = daemon()

    def cli(*args, succeeds=True):
        run = subprocess.run([sys.executable, "-m", "xpedtr.cli", "installation", *args, "--json"],
                             capture_output=True, text=True, timeout=10)
        assert (run.returncode == 0) == succeeds, run.stderr or run.stdout
        return json.loads(run.stdout) if succeeds else run.stderr + run.stdout

    def update(succeeds=True, **patch):
        return cli("update", "--patch", json.dumps({"investigator": patch}), succeeds=succeeds)

    service = Service()
    for hid, kind, model in (("xkodr", "acp", "gpt-6-luna"), ("cli-claude", "cli-claude", "claude-haiku-5-5")):
        Client().execute("harness.create", {"id": hid, "kind": kind, "command": sys.executable})
        service.model_register({"harness_id": hid, "provider_model": model, "cost_class": "subscription"})
        with service.db.transaction() as con:
            con.execute("""UPDATE harnesses SET installed=1, healthy=1, supports_json='{"native_resume_verified":true}' WHERE id=?""",(hid,))
    initial = cli("show", "--investigator-options")
    assert initial["investigator"] == {"enabled": False, "harness": "cli-claude", "model": "", "effort": "medium", "source_dir": ""}
    assert not initial["investigator_options"]["source_available"]
    harnesses = initial["investigator_options"]["harnesses"]
    assert harnesses["cli-claude"] == {"installed": True, "models": ["cli-claude:claude-haiku-5-5"]}
    assert harnesses["xkodr"]["installed"] and "xkodr:gpt-6-luna" in harnesses["xkodr"]["models"]
    for patch, error in (({"enabled": "true"}, "boolean"), ({"harness": "/bin/bash"}, "harness"),
                         ({"model": "--custom"}, "model ID"), ({"effort": "unbounded"}, "effort"),
                         ({"source_dir": "relative"}, "absolute"), ({"command": "custom"}, "invalid")):
        assert error in update(succeeds=False, **patch)
    assert "checkout" in update(succeeds=False, enabled=True, model="claude-haiku-5-5", source_dir=str(tmp_path))
    saved = update(enabled=True, model="claude-haiku-5-5", effort="low", source_dir=str(source))["investigator"]
    assert saved["enabled"] and saved["source_dir"] == str(source) and saved["effort"] == "low"
    saved = update(harness="xkodr", model="gpt-6-luna", effort="high")["investigator"]
    assert saved["enabled"] and saved["harness"] == "xkodr" and saved["effort"] == "high"
    process.terminate()
    process.communicate(timeout=10)
    daemon()
    assert cli("show")["investigator"] == saved
    with service.db.transaction() as con:
        con.execute("UPDATE harnesses SET healthy=0 WHERE id='xkodr'")
    assert "verified" in update(succeeds=False, enabled=True)
    source.unlink()
    assert not cli("show", "--investigator-options")["investigator_options"]["source_available"]
    assert update(enabled=False)["investigator"] == {**saved, "enabled": False}


def test_upgrade_without_setup_can_read_and_disable_investigator(tmp_path):
    path = tmp_path / "v8.db"
    with sqlite3.connect(path) as con:
        con.executescript(Path("src/xpedtr/schema.sql").read_text().replace(", 'operator.alert'", ""))
        con.execute("INSERT INTO schema_migrations VALUES(8, 'now')")
        con.execute("INSERT INTO installation_settings VALUES('permission_mode', ?, 'now')", (json.dumps("ask"),))
    service = Service(Database(path))
    assert service.db.health()["schema_version"] >= 9
    for data in ({}, {"investigator_options": True}):
        settings = service.installation_show(data)
        assert not settings["investigator"]["enabled"] and not settings["investigator"]["source_dir"]
        assert settings["permission_mode"] == "ask"
    retired = {"enabled": True, "harness": "retired", "model": "old", "effort": "low", "source_dir": "/absent"}
    with service.db.transaction() as con:
        con.execute("INSERT INTO installation_settings VALUES('investigator', ?, 'now')", (json.dumps(retired),))
    settings = service.installation_update({"patch": {"investigator": {"enabled": False}}})
    assert settings["investigator"] == {**retired, "enabled": False}


def test_advice_only_consent_does_not_authorize_repair_on_upgrade(tmp_path):
    db = Database(tmp_path / "factory.db")
    service = Service(db)
    service.setup()
    with db.transaction() as con:
        con.execute("DELETE FROM schema_migrations WHERE version>=11")
        con.execute("INSERT INTO schema_migrations VALUES(10,'old')")
        con.execute("""UPDATE installation_settings SET value_json=json_set(value_json,'$.enabled',json('true'),'$.model','saved')
            WHERE key='investigator'""")
    migrated = Service(db).installation_show({})['investigator']
    assert migrated['enabled'] is False and migrated['model'] == 'saved'
