import json
import os
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest

from xpedtr.client import Client
from xpedtr.db import SCHEMA_VERSION, Database
from xpedtr.service import Service, ServiceError


@pytest.fixture
def daemon(tmp_path, monkeypatch):
    home = tmp_path / "home"
    monkeypatch.setenv("XPEDTR_HOME", str(home))
    processes = []

    def start():
        process = subprocess.Popen([sys.executable, "-m", "xpedtr.cli", "serve"],
                                   env=os.environ.copy(), stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        processes.append(process)
        for _ in range(150):
            runtime = home / "daemon.json"
            if runtime.exists() and json.loads(runtime.read_text())["pid"] == process.pid:
                return process
            if process.poll() is not None:
                raise AssertionError(process.communicate())
            time.sleep(0.05)
        raise AssertionError("daemon failed to start")

    yield home, start
    for process in processes:
        if process.poll() is None:
            process.terminate()
        process.communicate(timeout=10)


def test_catalog_and_role_mode_via_real_daemon(daemon):
    home, start = daemon
    process = start()
    client = Client()
    harness = client.execute("harness.create", {
        "id": "example", "command": sys.executable, "args": ["-V"],
        "env_allowlist": ["PATH"], "authority": {}, "priority": 10,
        "native_resume_template": "example --resume {session_id}",
    })
    assert harness["installed"] and not harness["healthy"]
    assert not harness["supports"].get("native_resume_verified")
    with pytest.raises(RuntimeError, match="invalid harness fields"):
        client.execute("harness.update", {"id": "example", "patch": {"healthy": True}})
    with pytest.raises(RuntimeError, match="unknown operation|not found"):
        client.execute("model.create", {"id": "bad", "harness_id": "example", "provider_model": "x", "cost_class": "free-local"})
    factory = client.execute("factory.create", {"name": "alpha"})
    updated = client.execute("role.update", {"name": "reviewer", "scope": "factory",
        "patch": {"permission_mode": "ask"}}, factory_id=factory["id"])
    assert updated["permission_mode"] == "ask"
    history = client.execute("role.history", {"name": "reviewer"}, factory_id=factory["id"])
    assert [role["permission_mode"] for role in history] == [None, "ask"]
    diff = client.execute("role.diff", {"name": "reviewer", "from_version": 1, "to_version": 2}, factory_id=factory["id"])
    assert diff["changes"]["permission_mode"] == {"from": None, "to": "ask"}
    client.execute("role.update", {"name": "reviewer", "scope": "installation",
        "patch": {"permission_mode": "guarded"}}, factory_id=factory["id"])
    other = client.execute("factory.create", {"name": "beta"})
    assert client.execute("role.show", {"name": "reviewer"}, factory_id=other["id"])["permission_mode"] == "guarded"
    assert client.execute("role.show", {"name": "reviewer"}, factory_id=factory["id"])["permission_mode"] == "ask"
    with pytest.raises(RuntimeError, match="role permission mode"):
        client.execute("role.update", {"name": "reviewer", "patch": {"permission_mode": "bad"}}, factory_id=factory["id"])
    client.execute("harness.remove", {"id": "example"})
    process.terminate()
    process.communicate(timeout=10)
    start()
    assert all(item["id"] != "example" for item in client.execute("harness.list", {}))
    assert client.execute("role.show", {"name": "reviewer"}, factory_id=other["id"])["permission_mode"] == "guarded"


def test_harness_changes_invalidate_verified_state(tmp_path):
    service = Service(Database(tmp_path / "db"))
    service.execute("harness.create", {"id": "claude", "command": sys.executable, "args": ["-V"]})
    with service.db.transaction() as connection:
        connection.execute(
            "UPDATE harnesses SET healthy = 1, supports_json = ? WHERE id = 'claude'",
            (json.dumps({"native_resume": True, "native_resume_verified": True}),),
        )
    assert service.execute("harness.update", {"id": "claude", "patch": {"priority": 7}})["healthy"]
    service.execute("harness.detect")
    existing = next(row for row in service.execute("harness.list") if row["id"] == "claude")
    assert existing["healthy"] and existing["priority"] == 7 and existing["supports"]["native_resume_verified"]
    changed = service.execute("harness.update", {"id": "claude", "patch": {"args": ["--version"]}})
    assert not changed["healthy"] and not changed["supports"].get("native_resume_verified")
    factory = service.execute("factory.create", {"name": "alpha"})["id"]
    with pytest.raises(ServiceError, match="healthy"):
        service.execute("member.spawn", {"role": "supervisor", "harness": "claude"}, factory_id=factory)


def test_schema_v1_migrates_existing_roles(tmp_path):
    path = tmp_path / "old.db"
    schema = Path("src/xpedtr/schema.sql").read_text().replace(
        "    permission_mode TEXT CHECK (permission_mode IS NULL OR permission_mode IN ('yolo', 'guarded', 'ask')),\n", ""
    )
    with sqlite3.connect(path) as connection:
        connection.executescript(schema)
        connection.execute("INSERT INTO schema_migrations(version, applied_at) VALUES (1, 'old')")
        connection.execute(
            """INSERT INTO roles(id, factory_id, name, version, instructions, permissions_json,
               default_model, stages_json, source, active, created_at)
               VALUES ('old', NULL, 'legacy', 1, 'legacy instructions', '[]', NULL, '[]', 'old', 1, 'old')"""
        )
    service = Service(Database(path))
    assert service.db.health()["schema_version"] == SCHEMA_VERSION
    role = next(role for role in service.execute("role.defaults") if role["name"] == "legacy")
    assert role["instructions"] == "legacy instructions" and role["permission_mode"] is None


def test_distinct_providers_can_offer_same_model_after_v2_migration(tmp_path):
    path = tmp_path / "legacy.db"
    schema = (
        Path("src/xpedtr/schema.sql").read_text()
        .replace("    provider TEXT,\n", "")
        .replace("    effort TEXT\n", "    effort TEXT,\n    UNIQUE (harness_id, provider_model)\n")
    )
    with sqlite3.connect(path) as connection:
        connection.executescript(schema)
        connection.execute("INSERT INTO schema_migrations(version, applied_at) VALUES (2, 'old')")
        connection.execute(
            """INSERT INTO harnesses(id, kind, command, args_json, env_allowlist_json,
               supports_json, authority_json, priority, installed, healthy, created_at, updated_at)
               VALUES ('test', 'acp', ?, '[]', '[]', '{}', '{}', 0, 1, 1, 'now', 'now')""",
            (sys.executable,),
        )
        connection.execute(
            "INSERT INTO models(id, harness_id, provider_model, cost_class) VALUES ('old', 'test', 'shared', 'metered')"
        )
        connection.execute(
            """INSERT INTO factories(id, name, color, worktree_root, tracker_json, policy_json,
               concurrency_cap, status, created_at, updated_at)
               VALUES ('factory', 'legacy', 'blue', '/tmp', '{}', '{}', 1, 'active', 'now', 'now')"""
        )
        connection.execute(
            """INSERT INTO members(id, factory_id, handle, model_id, status, created_at, updated_at)
               VALUES ('member', 'factory', 'member', 'old', 'stopped', 'now', 'now')"""
        )
    service = Service(Database(path))
    for provider in ("first", "second"):
        service.model_register({
            "id": provider, "harness_id": "test", "provider_model": "shared",
            "provider": provider, "cost_class": "metered",
        })
    # The row registered before providers existed takes the first provider the harness reports for it.
    assert {item["id"]: item["provider"] for item in service.execute("model.list")} == {"old": "first", "second": "second"}
    with service.db.connect() as connection:
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []
        assert connection.execute("SELECT model_id FROM members WHERE id = 'member'").fetchone()[0] == "old"
    again = service.model_register({
        "id": "duplicate", "harness_id": "test", "provider_model": "shared",
        "provider": "first", "cost_class": "metered",
    })
    assert again["id"] == "old"
