import hashlib
import json
import os
import subprocess
import sys
import time

import pytest

from xpedtr.db import Database
from xpedtr.service import Service, ServiceError


def add_member(service, factory, role, member_id):
    with service.db.transaction() as connection:
        role_id = connection.execute(
            "SELECT id FROM roles WHERE factory_id = ? AND name = ? AND active = 1",
            (factory, role),
        ).fetchone()["id"]
        connection.execute(
            """
            INSERT INTO members(id, factory_id, handle, role_id, status, token_hash, created_at, updated_at)
            VALUES (?, ?, ?, ?, 'idle', ?, 'now', 'now')
            """,
            (member_id, factory, member_id, role_id, hashlib.sha256(member_id.encode()).hexdigest()),
        )


def test_custom_stage_gates_returns_and_permissions(tmp_path):
    service = Service(Database(tmp_path / "factory.db"))
    factory = service.execute("factory.create", {"name": "alpha"})["id"]
    stages = [
        "new", "ready", "implement",
        {"name": "security", "gates": {"independent_member": True}},
        "review", "verify", "integrate",
        {"name": "release", "gates": {"requires_permission": "release"}},
        "done",
    ]
    service.execute("pipeline.set", {"stages": stages}, factory_id=factory)
    service.execute("role.create", {
        "name": "security", "instructions": "Check security",
        "permissions": ["task.transition.security"], "stages": ["security"],
    }, factory_id=factory)
    service.execute("role.create", {
        "name": "release", "instructions": "Approve release",
        "permissions": ["task.transition.release", "release"], "stages": ["release"],
    }, factory_id=factory)
    for role, name in (("implementer", "impl"), ("reviewer", "reviewer"),
                       ("verifier", "verifier"), ("integrator", "integrator"),
                       ("team-lead", "team"), ("security", "security"), ("release", "release")):
        add_member(service, factory, role, name)
    task = service.execute("task.create", {"title": "test", "acceptance_criteria": ["passes"]}, factory_id=factory)["id"]
    def move(to, token=None):
        if token:
            return service.execute_member(token, "task.transition", {"id": task, "to": to})
        return service.execute("task.transition", {"id": task, "to": to}, factory_id=factory)

    move("ready")
    move("implement")
    service.execute("task.claim", {"id": task, "member_id": "impl"}, factory_id=factory)
    assert move("security", "impl")["assignee_id"] is None
    with pytest.raises(ServiceError, match="permission denied"):
        move("review", "impl")
    with pytest.raises(ServiceError, match="other than the implementer"):
        service.execute("task.transition", {"id": task, "to": "review"}, factory_id=factory, member_id="impl")
    move("review", "security")
    with pytest.raises(ServiceError, match="finding"):
        move("implement", "reviewer")
    service.execute_member("reviewer", "finding.add", {"task_id": task, "severity": "major", "body": "fix"})
    assert move("implement", "reviewer")["reopen_count"] == 1
    move("security", "impl")
    move("review", "security")
    move("verify", "reviewer")
    move("integrate", "verifier")
    with pytest.raises(ServiceError, match="permission denied"):
        move("release", "team")
    move("release", "integrator")
    with pytest.raises(ServiceError, match="permission denied"):
        move("done", "team")
    assert move("done", "release")["state"] == "done"


def test_reordered_review_cannot_be_implemented_by_same_member(tmp_path):
    service = Service(Database(tmp_path / "factory.db"))
    factory = service.execute("factory.create", {"name": "alpha"})["id"]
    service.execute("pipeline.set", {"stages": ["new", "review", "implement", "done"]}, factory_id=factory)
    add_member(service, factory, "reviewer", "reviewer")
    task = service.execute("task.create", {"title": "reordered"}, factory_id=factory)["id"]
    service.execute("task.transition", {"id": task, "to": "review"}, factory_id=factory)
    service.execute_member("reviewer", "task.transition", {"id": task, "to": "implement"})
    with pytest.raises(ServiceError, match="different member"):
        service.execute("task.claim", {"id": task, "member_id": "reviewer"}, factory_id=factory)
    with pytest.raises(ServiceError, match="containing tasks"):
        service.execute("pipeline.set", {"stages": ["new", "done"]}, factory_id=factory)


def test_explicit_gates_on_endpoints_and_integrate_are_not_ignored(tmp_path):
    service = Service(Database(tmp_path / "factory.db"))
    factory = service.execute("factory.create", {"name": "alpha"})["id"]
    service.execute("pipeline.set", {"stages": [
        {"name": "new", "gates": {"requires_acceptance": True}},
        {"name": "integrate", "gates": {"requires_permission": "release"}},
        "done",
    ]}, factory_id=factory)
    with pytest.raises(ServiceError, match="acceptance"):
        service.execute("task.create", {"title": "missing"}, factory_id=factory)
    task = service.execute("task.create", {"title": "ok", "acceptance_criteria": ["done"]}, factory_id=factory)["id"]
    service.execute("task.transition", {"id": task, "to": "integrate"}, factory_id=factory)
    add_member(service, factory, "integrator", "integrator")
    with pytest.raises(ServiceError, match="permission denied"):
        service.execute_member("integrator", "task.transition", {"id": task, "to": "done"})
    with pytest.raises(ServiceError, match="later transition"):
        service.execute("pipeline.set", {"stages": ["new", "integrate",
            {"name": "done", "gates": {"independent_member": True}}]}, factory_id=factory)


def test_removed_stages_and_custom_stage_through_cli(tmp_path):
    home = tmp_path / "home"
    env = {**os.environ, "XPEDTR_HOME": str(home)}
    daemon = subprocess.Popen([sys.executable, "-m", "xpedtr.cli", "serve"], env=env,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        for _ in range(150):
            if (home / "daemon.json").exists():
                break
            if daemon.poll() is not None:
                raise AssertionError(daemon.communicate())
            time.sleep(0.05)
        else:
            raise AssertionError("daemon failed to start")

        def cli(*args, success=True):
            result = subprocess.run([sys.executable, "-m", "xpedtr.cli", *args, "--json"],
                                    env=env, capture_output=True, text=True)
            assert (result.returncode == 0) == success, result.stderr
            return json.loads(result.stdout) if success else result.stdout + result.stderr

        cli("factory", "create", "short")
        cli("pipeline", "set", "--stages", json.dumps(["new", "ready", "security", "done"]))
        task = cli("task", "create", "--title", "short", "--acceptance", "ok")["id"]
        cli("task", "transition", task, "--to", "ready")
        assert "invalid transition" in cli("task", "transition", task, "--to", "done", success=False)
        cli("task", "transition", task, "--to", "security")
        assert cli("task", "transition", task, "--to", "done")["state"] == "done"
    finally:
        daemon.terminate()
        daemon.communicate(timeout=10)


def test_early_assignment_stage_handoff_and_rework(tmp_path):
    service = Service(Database(tmp_path / "factory.db"))
    factory = service.execute("factory.create", {"name": "alpha"})["id"]
    for role, name in (("team-lead", "lead"), ("implementer", "impl"), ("reviewer", "reviewer")):
        add_member(service, factory, role, name)
    task = service.execute_member("lead", "task.create", {"title": "work", "acceptance_criteria": ["passes"]})["id"]

    def move(to, token="lead"):
        return service.execute_member(token, "task.transition", {"id": task, "to": to})

    def assign(owner):
        return service.execute_member("lead", "task.claim", {"id": task, "assignee": owner})

    move("ready")
    assign("impl")
    assert move("plan")["assignee_id"] == "impl"
    assert move("implement")["implementer_id"] == "impl"
    assert move("review", "impl")["assignee_id"] is None
    assert service.member_show({"id": "impl"}, factory_id=factory)["current_task_id"] is None
    with pytest.raises(ServiceError, match="other than the implementer"):
        assign("impl")
    with pytest.raises(ServiceError, match="may not own stage"):
        assign("lead")
    with pytest.raises(ServiceError, match="permission denied"):
        move("verify", "lead")
    assign("reviewer")
    service.execute_member("reviewer", "finding.add", {"task_id": task, "body": "repair", "severity": "major"})
    assert move("implement", "reviewer")["assignee_id"] == "impl"
    with service.db.connect() as con:
        wake = con.execute("SELECT * FROM events WHERE task_id=? ORDER BY id DESC LIMIT 1", (task,)).fetchone()
        assert (wake['type'], wake['actor'], wake['member_id'], json.loads(wake['data_json'])) == (
            'task.claimed', 'reviewer', 'impl', {'assigned_by': 'lead'})
    assert service.execute_member('impl', 'task.show', {'id': task})['findings'][0]['body'] == 'repair'
    assert service.member_show({'id': 'reviewer'}, factory_id=factory)['current_task_id'] is None


def test_supervisor_triages_unblocked_intake_without_ready(tmp_path):
    service = Service(Database(tmp_path / 'factory.db'))
    factory = service.execute('factory.create', {'name': 'custom'})['id']
    service.execute('pipeline.set', {'stages': ['new', 'plan', 'implement', 'done']}, factory_id=factory)
    add_member(service, factory, 'supervisor', 'sup')
    task = service.execute_member('sup', 'task.create', {'title': 'custom'})['id']
    service.execute_member('sup', 'task.block', {'id': task, 'on': 'external', 'reason': 'waiting'})
    assert service.execute_member('sup', 'task.unblock', {'id': task})['state'] == 'new'
    with pytest.raises(ServiceError, match='acceptance'):
        service.execute_member('sup', 'task.transition', {'id': task, 'to': 'plan'})
    service.execute_member('sup', 'task.update', {'id': task, 'patch': {'acceptance_criteria': ['observable']}})
    with pytest.raises(ServiceError, match='permission denied'):
        service.execute_member('sup', 'task.transition', {'id': task, 'to': 'implement'})
    assert service.execute_member('sup', 'task.transition', {'id': task, 'to': 'plan'})['state'] == 'in_progress'
