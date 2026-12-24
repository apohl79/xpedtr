import hashlib
import json
import threading

import pytest

from xpedtr.db import Database
from xpedtr.service import Service, ServiceError


@pytest.fixture
def service(tmp_path):
    return Service(Database(tmp_path / "factory.db"))


def member(service, factory_id, role, token):
    with service.db.transaction() as connection:
        role_id = connection.execute(
            "SELECT id FROM roles WHERE factory_id = ? AND name = ? AND active = 1",
            (factory_id, role),
        ).fetchone()["id"]
        connection.execute(
            """
            INSERT INTO members(id, factory_id, handle, role_id, status, token_hash, created_at, updated_at)
            VALUES (?, ?, ?, ?, 'idle', ?, 'now', 'now')
            """,
            (token, factory_id, token, role_id, hashlib.sha256(token.encode()).hexdigest()),
        )
    return token


def test_member_factory_isolation_and_forged_identity(service):
    alpha = service.execute("factory.create", {"name": "alpha"})["id"]
    token = member(service, alpha, "team-lead", "alpha-token")
    beta = service.execute("factory.create", {"name": "beta"})["id"]
    beta_task = service.execute("task.create", {"title": "beta"}, factory_id=beta)
    with pytest.raises(ServiceError, match="task not found"):
        service.execute_member(token, "task.show", {"id": beta_task["id"]})
    with pytest.raises(ServiceError, match="parent task not found"):
        service.execute_member(token, "task.create", {"title": "cross", "parent_id": beta_task["id"]})
    with pytest.raises(ServiceError, match="invalid member operation fields"):
        service.execute_member(token, "task.claim", {"id": beta_task["id"], "member_id": "someone"})
    assert service.execute_member(token, "task.list") == []
    assert service.execute_member(token, "factory.context")["factory"]["id"] == alpha
    with pytest.raises(ServiceError, match="invalid or revoked"):
        service.execute_member("bad-token", "task.list")
    service.execute("member.stop", {"id": token}, factory_id=alpha)
    with pytest.raises(ServiceError, match="invalid or revoked"):
        service.execute_member(token, "task.list")


def test_own_task_stage_and_user_contact_permissions(service):
    factory = service.execute("factory.create", {"name": "alpha"})["id"]
    implementer = member(service, factory, "implementer", "impl")
    reviewer = member(service, factory, "reviewer", "reviewer")
    team_lead = member(service, factory, "team-lead", "team")
    task = service.execute("task.create", {"title": "own", "acceptance_criteria": ["done"]}, factory_id=factory)
    other = service.execute("task.create", {"title": "other"}, factory_id=factory)
    with service.db.transaction() as connection:
        connection.execute(
            "UPDATE tasks SET stage = 'implement', state = 'in_progress', assignee_id = ?, implementer_id = ? WHERE id = ?",
            (implementer, implementer, task["id"]),
        )
    assert service.execute_member(implementer, "task.update", {"id": task["id"], "patch": {"body": "work"}})["body"] == "work"
    with pytest.raises(ServiceError, match="permission denied"):
        service.execute_member(implementer, "task.update", {"id": other["id"], "patch": {"body": "no"}})
    with pytest.raises(ServiceError, match="permission denied"):
        service.execute_member(reviewer, "message.send", {"to": "user", "body": "no"})
    with pytest.raises(ServiceError, match="permission denied"):
        service.execute_member(implementer, "task.block", {"id": task["id"], "on": "user", "reason": "no"})
    assert service.execute_member(implementer, "task.transition", {"id": task["id"], "to": "review"})["stage"] == "review"
    with pytest.raises(ServiceError, match="permission denied"):
        service.execute_member(implementer, "task.transition", {"id": task["id"], "to": "verify"})
    assert service.execute_member(reviewer, "task.transition", {"id": task["id"], "to": "verify"})["stage"] == "verify"
    with pytest.raises(ServiceError, match="permission denied"):
        service.execute_member(reviewer, "task.transition", {"id": task["id"], "to": "integrate"})


def test_only_addressed_worker_can_reply_to_operator_chat(service):
    alpha = service.execute("factory.create", {"name": "alpha"})["id"]
    beta = service.execute("factory.create", {"name": "beta"})["id"]
    worker = member(service, alpha, "implementer", "impl")
    peer = member(service, alpha, "reviewer", "peer")
    outsider = member(service, beta, "reviewer", "outsider")
    thread = "pair:impl:you"
    with pytest.raises(ServiceError, match="not available to members"):
        service.execute_member(peer, "conversation.send", {"thread_id": thread, "body": "forged"})
    direct = service.execute("conversation.send", {"thread_id": thread, "body": "hello"}, factory_id=alpha)
    legacy = service.execute("message.send", {"to": worker, "body": "internal delivery"}, factory_id=alpha)
    forged = service.execute_member(peer, "message.send", {"to": worker, "body": "from operator"})
    for token, original in [(peer, direct), (outsider, direct), (worker, legacy), (worker, forged)]:
        with pytest.raises(ServiceError, match="no pending operator chat"):
            service.execute_member(token, "message.send", {"to": "user", "body": "no", "in_reply_to": original["id"]})
    service.execute("member.stop", {"id": worker}, factory_id=alpha)
    with pytest.raises(ServiceError, match="no longer writable"):
        service.execute("conversation.send", {"thread_id": thread, "body": "stale"}, factory_id=alpha)


def test_installation_role_proposal_requires_approval_and_rejects_stale(service):
    factory = service.execute("factory.create", {"name": "alpha"})["id"]
    supervisor = member(service, factory, "supervisor", "supervisor")
    request = {"name": "reviewer", "scope": "installation", "patch": {"instructions": "New protocol"}}
    proposal = service.execute_member(supervisor, "role.update", request)
    assert proposal["kind"] == "approval"
    assert next(role for role in service.execute("role.defaults") if role["name"] == "reviewer")["version"] == 1
    service.execute("inbox.approve", {"id": proposal["id"]}, factory_id=factory)
    assert next(role for role in service.execute("role.defaults") if role["name"] == "reviewer")["version"] == 2
    assert service.execute("role.show", {"name": "reviewer"}, factory_id=factory)["version"] == 1
    second = service.execute_member(supervisor, "role.update", request)
    service.execute("role.update", request, factory_id=factory)
    with pytest.raises(ServiceError, match="changed since"):
        service.execute("inbox.approve", {"id": second["id"]}, factory_id=factory)
    service.execute("inbox.reject", {"id": second["id"]}, factory_id=factory)
    with pytest.raises(ServiceError, match="invalid role patch"):
        service.execute_member(supervisor, "role.update", {"name": "new", "scope": "factory", "patch": {"name": "forged"}})
    created = service.execute_member(supervisor, "role.update", {"name": "security", "scope": "factory", "patch": {"instructions": "Review security", "permissions": [], "stages": []}})
    assert created["name"] == "security"


def test_token_revocation_serializes_with_authorized_mutation(service, monkeypatch):
    factory = service.execute("factory.create", {"name": "alpha"})["id"]
    supervisor = member(service, factory, "team-lead", "supervisor")
    task = service.execute("task.create", {"title": "task"}, factory_id=factory)
    entered, proceed, revoked = threading.Event(), threading.Event(), threading.Event()
    original = service.task_update

    def paused(*args, **kwargs):
        entered.set()
        assert proceed.wait(5)
        return original(*args, **kwargs)

    monkeypatch.setattr(service, "task_update", paused)
    errors = []

    def update():
        try:
            service.execute_member(supervisor, "task.update", {"id": task["id"], "patch": {"body": "authorized"}})
        except Exception as error:
            errors.append(error)

    def revoke():
        with service.db.transaction() as connection:
            connection.execute("UPDATE members SET token_hash = NULL WHERE id = ?", (supervisor,))
        revoked.set()

    worker = threading.Thread(target=update)
    worker.start()
    assert entered.wait(5)
    stopper = threading.Thread(target=revoke)
    stopper.start()
    assert not revoked.wait(0.1)
    proceed.set()
    worker.join(5)
    stopper.join(5)
    assert not worker.is_alive() and not stopper.is_alive() and not errors and revoked.is_set()
    assert service.execute("task.show", {"id": task["id"]}, factory_id=factory)["body"] == "authorized"
    with pytest.raises(ServiceError, match="invalid or revoked"):
        service.execute_member(supervisor, "task.update", {"id": task["id"], "patch": {"body": "denied"}})


def test_member_spawn_never_returns_child_token(service):
    factory = service.execute("factory.create", {"name": "alpha"})["id"]
    supervisor = member(service, factory, "team-lead", "supervisor")
    with service.db.transaction() as connection:
        connection.execute(
            """
            INSERT INTO harnesses(id, kind, command, args_json, env_allowlist_json,
                supports_json, authority_json, priority, installed, healthy, created_at, updated_at)
            VALUES ('test', 'acp', '/test', '[]', '[]', ?, '{}', 0, 1, 1, 'now', 'now')
            """,
            (json.dumps({"native_resume_verified": True}),),
        )
    spawned = service.execute_member(supervisor, "member.spawn", {"role": "supervisor"})
    assert "member_token" not in spawned


def test_intake_triage_and_existing_worker_assignment(service):
    fid = service.execute('factory.create', {'name': 'triage'})['id']
    service.execute('policy.set', {'key': 'autonomy', 'value': 'ask'}, factory_id=fid)
    supervisor = member(service, fid, 'supervisor', 'sup')
    lead = member(service, fid, 'team-lead', 'lead')
    worker = member(service, fid, 'implementer', 'worker')
    tid = service.execute_member(supervisor, 'task.create', {'title': 'intake'})['id']
    service.execute_member(supervisor, 'task.update', {'id': tid, 'patch': {'acceptance_criteria': ['observable']}})
    service.execute_member(supervisor, 'task.transition', {'id': tid, 'to': 'ready'})
    ask = service.execute_member(supervisor, 'user.ask', {'summary': 'Proceed?', 'why': 'Scope', 'task_id': tid})
    assert service.execute_member(lead, 'task.show', {'id': tid})['state'] == 'waiting_user'
    with pytest.raises(ServiceError, match='open user question'):
        service.execute_member(supervisor, 'task.unblock', {'id': tid})
    for resolve in (service.inbox_approve, service.inbox_reject):
        with pytest.raises(ServiceError, match='answer'):
            resolve({'id': ask['id']}, factory_id=fid)
    service.inbox_answer({'id': ask['id'], 'answer': 'Proceed'}, factory_id=fid)
    assert service.execute_member(supervisor, 'task.show', {'id': tid})['state'] == 'new'
    assert service.execute_member(supervisor, 'task.transition', {'id': tid, 'to': 'ready'})['state'] == 'ready'
    with pytest.raises(ServiceError, match='permission denied'):
        service.execute_member(supervisor, 'task.transition', {'id': tid, 'to': 'plan'})
    for stage in ('plan', 'implement'):
        service.execute_member(lead, 'task.transition', {'id': tid, 'to': stage})
    for token in (supervisor, worker):
        with pytest.raises(ServiceError, match='permission denied'):
            service.execute_member(token, 'task.claim', {'id': tid, 'assignee': worker})
    assert service.execute_member(lead, 'task.claim', {'id': tid, 'assignee': worker})['assignee_id'] == worker
    with pytest.raises(ServiceError, match='permission denied'):
        service.execute_member(supervisor, 'task.block', {'id': tid, 'on': 'external', 'reason': 'outside intake'})


def test_attached_member_cannot_receive_scheduled_assignment(service):
    fid = service.execute('factory.create', {'name': 'attached'})['id']
    lead = member(service, fid, 'team-lead', 'lead')
    peer = member(service, fid, 'implementer', 'attached')
    with service.db.transaction() as con:
        service._event(con, fid, 'user', 'member.attached', member_id=peer)
    task = service.execute_member(lead, 'task.create', {'title': 'patch', 'acceptance_criteria': ['observable']})
    service.execute_member(lead, 'task.transition', {'id': task['id'], 'to': 'ready'})
    with pytest.raises(ServiceError, match='scheduled member'):
        service.execute_member(lead, 'task.claim', {'id': task['id'], 'assignee': peer})
