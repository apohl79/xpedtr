"""Autonomy policy: a question is a notice unless it names a hard stop, and routine requests approve themselves."""
import pytest

from test_member_authorization import member, service  # noqa: F401
from xpedtr.service import ServiceError


def factory(service, autonomy=None):
    fid = service.execute("factory.create", {"name": "auto", "bootstrap_supervisor": False})["id"]
    if autonomy:
        service.execute("policy.set", {"key": "autonomy", "value": autonomy}, factory_id=fid)
    task = service.execute("task.create", {"title": "Build", "acceptance_criteria": ["works"]}, factory_id=fid)["id"]
    return fid, task


def messages_to(service, member_id):
    with service.db.connect() as connection:
        return [dict(row) for row in connection.execute(
            "SELECT task_id, body FROM messages WHERE to_member_id=? ORDER BY created_at", (member_id,))]


def test_new_factory_proceeds_and_a_question_without_a_hard_stop_is_a_notice(service):
    fid, task = factory(service)
    assert service.execute("policy.show", {}, factory_id=fid)["autonomy"] == "proceed"
    lead = member(service, fid, "team-lead", "lead")

    notice = service.execute_member(lead, "user.ask", {
        "summary": "Fetching pinned tools from npm", "why": "Setup", "options": ["Fetch from npm", "Stay offline"],
        "task_id": task})

    assert notice["notice"] is True and notice["status"] == "open"
    assert notice["details"] == {"notice": True, "about": task, "default": "Fetch from npm"}
    assert "Proceed now with: Fetch from npm" in notice["proceed"]
    assert service.execute("task.show", {"id": task}, factory_id=fid)["state"] == "new"
    # A notice is no open question: the task can still be blocked on something else and moved.
    service.execute_member(lead, "task.block", {"id": task, "on": "external", "reason": "CI is down"})
    service.execute_member(lead, "task.unblock", {"id": task})

    blocked = service.execute_member(lead, "task.block", {"id": task, "on": "user", "reason": "Pick a name",
                                                         "options": ["alpha", "beta"]})
    assert blocked["state"] == "new" and "Proceed now with: alpha" in blocked["proceed"]
    assert len(service.execute("inbox.list", {}, factory_id=fid)) == 2


def test_hard_stop_still_blocks_and_rejects_other_reasons(service):
    fid, task = factory(service)
    lead = member(service, fid, "team-lead", "lead")
    with pytest.raises(ServiceError, match="needs must be one of: spend, credentials, irreversible"):
        service.execute_member(lead, "user.ask", {"summary": "s", "why": "w", "needs": "approval"})
    with pytest.raises(ServiceError, match="needs applies to a user blocker"):
        service.execute_member(lead, "task.block", {"id": task, "on": "external", "reason": "r", "needs": "spend"})

    ask = service.execute_member(lead, "user.ask", {
        "summary": "Need the staging API key", "why": "No session has it", "task_id": task, "needs": "credentials"})

    assert "notice" not in ask and ask["details"] == {"task_id": task, "needs": "credentials"}
    assert service.execute("task.show", {"id": task}, factory_id=fid)["state"] == "waiting_user"
    service.execute("inbox.answer", {"id": ask["id"], "answer": "It is in the vault"}, factory_id=fid)

    other = service.execute("task.create", {"title": "Pay"}, factory_id=fid)["id"]
    held = service.execute_member(lead, "task.block", {"id": other, "on": "user", "reason": "Buy a licence", "needs": "spend"})
    assert held["state"] == "waiting_user" and "proceed" not in held


def test_ask_policy_keeps_every_question_blocking(service):
    fid, task = factory(service, "ask")
    supervisor = member(service, fid, "supervisor", "sup")
    ask = service.execute_member(supervisor, "user.ask", {"summary": "Proceed?", "why": "Scope", "task_id": task})
    assert "notice" not in ask
    assert service.execute("task.show", {"id": task}, factory_id=fid)["state"] == "waiting_user"
    with pytest.raises(ServiceError, match="autonomy must be proceed or ask"):
        service.execute("policy.set", {"key": "autonomy", "value": "sometimes"}, factory_id=fid)


def test_reply_to_a_notice_reaches_its_sender_and_an_acknowledgment_wakes_nobody(service):
    fid, task = factory(service)
    lead = member(service, fid, "team-lead", "lead")
    first = service.execute_member(lead, "user.ask", {"summary": "Using REST", "why": "Simplest", "task_id": task})
    second = service.execute_member(lead, "user.ask", {"summary": "Using port 8080", "why": "Free", "task_id": task})

    acknowledged = service.execute("inbox.answer", {"id": first["id"], "answer": "Acknowledged"}, factory_id=fid)
    assert "queued_for" not in acknowledged and messages_to(service, lead) == []

    overridden = service.execute("inbox.answer", {"id": second["id"], "answer": "Use 9090"}, factory_id=fid)
    assert overridden["queued_for"] == "lead"
    assert [(m["task_id"], "Use 9090" in m["body"]) for m in messages_to(service, lead)] == [(task, True)]
    assert service.execute("task.show", {"id": task}, factory_id=fid)["state"] == "new"
    assert service.execute("inbox.list", {}, factory_id=fid) == []


def test_only_user_facing_roles_send_notices_and_the_lead_delivers_results(service):
    fid, task = factory(service)
    worker = member(service, fid, "implementer", "worker")
    lead = member(service, fid, "team-lead", "lead")
    with pytest.raises(ServiceError, match="permission denied"):
        service.execute_member(worker, "user.ask", {"summary": "s", "why": "w"})
    with pytest.raises(ServiceError, match="permission denied"):
        service.execute_member(worker, "message.send", {"to": "user", "task_id": task, "body": "done", "completion": True})
    with service.db.transaction() as connection:
        connection.execute("UPDATE tasks SET stage='done', state='done' WHERE id=?", (task,))

    sent = service.execute_member(lead, "message.send", {"to": "user", "task_id": task, "body": "Built it", "completion": True})

    assert sent["to_user"] == 1 and sent["task_id"] == task


def test_factory_approves_its_own_receipt_request_and_keeps_the_record(service):
    from test_service import add_harness, assignment_task
    service.setup()
    add_harness(service, "fixture", native_resume_verified=True)
    fid = service.factory_create({"name": "receipts", "bootstrap_supervisor": False})["id"]
    parent = assignment_task(service, fid, "integrate the revision")
    child = service.task_create({"title": "review", "acceptance_criteria": ["ok"], "parent_id": parent}, factory_id=fid)["id"]
    owner = service.member_spawn({"role": "integrator", "task": parent}, factory_id=fid)
    reviewer, lead = (service.member_spawn({"role": role}, factory_id=fid) for role in ("reviewer", "team-lead"))
    sent = service.execute_member(reviewer["member_token"], "message.send",
                                  {"to": lead["id"], "body": "Review passed", "task_id": child})

    result = service.execute_member(owner["member_token"], "message.receipt",
                                    {"task_id": parent, "messages": [{"task": child, "id": sent["id"]}]})

    assert [receipt["body"] for receipt in result["receipts"]] == ["Review passed"]
    args = {"task_id": parent, "messages": [{"task": child, "id": sent["id"]}]}
    # Repeating the call, with or without the approval id, returns the messages again.
    assert service.execute_member(owner["member_token"], "message.receipt", args)["receipts"] == result["receipts"]
    assert service.execute_member(owner["member_token"], "message.receipt",
                                  {**args, "approval": result["approval"]})["receipts"] == result["receipts"]
    [item] = [entry for entry in service.inbox_list({"all": True}, factory_id=fid) if entry["kind"] == "approval"]
    assert (item["id"], item["status"], item["answer"]) == (result["approval"], "approved", "Approved by the factory autonomy policy")
    assert service.inbox_list({}, factory_id=fid) == []


def test_lead_advances_a_released_card_in_one_call_when_the_factory_proceeds(service):
    from test_service import add_harness
    service.setup()
    add_harness(service, "fixture", native_resume_verified=True)
    fid = service.factory_create({"name": "released", "bootstrap_supervisor": False})["id"]
    service.factory_update({"patch": {"concurrency_cap": 32}}, factory_id=fid)
    service.pipeline_set({"stages": ["new", ["ready", {"requires_acceptance": True}], "plan", "implement",
                                     ["review", {"independent_member": True}],
                                     ["integrate", {"requires_permission": "integrate"}], "done"]}, factory_id=fid)
    spawn = lambda role, task=None: service.member_spawn({"role": role, **({"task": task} if task else {})}, factory_id=fid)
    lead, call = spawn("team-lead")["member_token"], service.execute_member

    def implementing(title, parent=None):
        task = service.task_create({"title": title, "acceptance_criteria": ["ok"], "parent_id": parent}, factory_id=fid)["id"]
        for stage in ("ready", "plan", "implement"):
            call(lead, "task.transition", {"id": task, "to": stage})
        return task

    parent = implementing("parent")
    worker = spawn("implementer", parent)
    service.member_stop({"id": worker["id"]}, factory_id=fid)
    call(lead, "task.assignment.release", {"id": parent, "expected_member": worker["id"]})
    child = implementing("child", parent)
    # One independent check: the child has an implementer and a reviewer, and no verifier.
    for role, following in (("implementer", "review"), ("reviewer", "integrate"), ("integrator", "done")):
        call(spawn(role, child)["member_token"], "task.transition", {"id": child, "to": following})

    moved = call(lead, "task.implementation.complete",
                 {"id": parent, "child": child, "expected_member": worker["id"], "reason": "the child delivered it"})

    assert (moved["stage"], moved["state"]) == ("review", "in_progress")
    [item] = [entry for entry in service.inbox_list({"all": True}, factory_id=fid) if entry["kind"] == "approval"]
    assert item["status"] == "approved" and item["details"]["used_event"]


def test_request_filed_under_ask_is_granted_once_the_factory_proceeds(service):
    from test_service import add_harness, assignment_task
    service.setup()
    add_harness(service, "fixture", native_resume_verified=True)
    fid = service.factory_create({"name": "switch", "bootstrap_supervisor": False})["id"]
    service.policy_set({"key": "autonomy", "value": "ask"}, factory_id=fid)
    parent = assignment_task(service, fid, "integrate")
    owner = service.member_spawn({"role": "integrator", "task": parent}, factory_id=fid)
    reviewer, lead = (service.member_spawn({"role": role}, factory_id=fid) for role in ("reviewer", "team-lead"))
    sent = service.execute_member(reviewer["member_token"], "message.send",
                                  {"to": lead["id"], "body": "Review passed", "task_id": parent})
    args = {"task_id": parent, "messages": [{"task": parent, "id": sent["id"]}]}
    request = service.execute_member(owner["member_token"], "message.receipt", args)
    assert request["status"] == "approval_required"
    with pytest.raises(ServiceError, match="has not approved"):
        service.execute_member(owner["member_token"], "message.receipt", {**args, "approval": request["approval"]})

    service.policy_set({"key": "autonomy", "value": "proceed"}, factory_id=fid)

    granted = service.execute_member(owner["member_token"], "message.receipt", {**args, "approval": request["approval"]})
    assert [receipt["id"] for receipt in granted["receipts"]] == [sent["id"]]


def test_message_to_the_user_is_a_notice_only_while_the_factory_proceeds(service):
    fid, task = factory(service)
    lead = member(service, fid, "team-lead", "lead")
    service.execute_member(lead, "message.send", {"to": "user", "body": "First pull request is open", "task_id": task})
    [item] = service.execute("inbox.list", {}, factory_id=fid)
    assert item["details"]["notice"] is True and item["is_message"]
    service.execute("inbox.answer", {"id": item["id"], "answer": "Acknowledged"}, factory_id=fid)
    assert messages_to(service, lead) == []

    service.execute("policy.set", {"key": "autonomy", "value": "ask"}, factory_id=fid)
    service.execute_member(lead, "message.send", {"to": "user", "body": "Second", "task_id": task})
    [item] = service.execute("inbox.list", {}, factory_id=fid)
    assert "notice" not in item["details"]


def test_notice_reply_falls_back_to_the_assignee_then_to_a_coordinator(service):
    fid, task = factory(service)
    lead = member(service, fid, "team-lead", "lead")
    worker = member(service, fid, "implementer", "worker")
    with service.db.transaction() as connection:
        connection.execute("UPDATE tasks SET stage='implement', state='in_progress', assignee_id=? WHERE id=?", (worker, task))
    linked = service.execute_member(lead, "user.ask", {"summary": "Using REST", "why": "Simplest", "task_id": task})
    unlinked = service.execute_member(lead, "user.ask", {"summary": "Naming it v2", "why": "Follows v1"})
    with service.db.transaction() as connection:
        connection.execute("UPDATE members SET status='stopped' WHERE id=?", (lead,))
    supervisor = member(service, fid, "supervisor", "sup")

    assert service.execute("inbox.answer", {"id": linked["id"], "answer": "Use gRPC"}, factory_id=fid)["queued_for"] == "worker"
    assert service.execute("inbox.answer", {"id": unlinked["id"], "answer": "Call it next"}, factory_id=fid)["queued_for"] == "sup"
    assert [m["task_id"] for m in messages_to(service, worker)] == [task]
    assert len(messages_to(service, supervisor)) == 1


def test_upgrade_gives_unmodified_lead_and_reviewer_roles_their_new_permission(tmp_path):
    import json
    import sqlite3

    from xpedtr.db import Database
    from xpedtr.service import Service

    path = tmp_path / "factory.db"
    old = Service(Database(path))
    fid = old.execute("factory.create", {"name": "old", "bootstrap_supervisor": False})["id"]
    previous = {"team-lead": ["member.spawn", "member.stop", "task.*", "decision.*", "evidence.add", "finding.add", "message.send"],
                "reviewer": ["task.transition.review", "task.update.own", "task.block", "decision.*", "finding.add", "message.send"],
                "verifier": ["task.transition.verify", "custom"]}
    custom = old.execute("factory.create", {"name": "custom", "bootstrap_supervisor": False})["id"]
    customized = ["task.*", "message.send"]
    connection = sqlite3.connect(path)
    for name, permissions in previous.items():
        connection.execute("UPDATE roles SET permissions_json=? WHERE name=?", (json.dumps(permissions, separators=(",", ":")), name))
    assert connection.execute("UPDATE roles SET permissions_json=? WHERE name='team-lead' AND factory_id=?",
                              (json.dumps(customized, separators=(",", ":")), custom)).rowcount == 1
    connection.execute("DELETE FROM schema_migrations WHERE version >= 13")
    connection.commit()
    connection.close()

    upgraded = Service(Database(path))

    role = lambda name: upgraded.execute("role.show", {"name": name}, factory_id=fid)["permissions"]
    assert role("team-lead") == previous["team-lead"] + ["user.ask"]
    assert role("reviewer") == previous["reviewer"] + ["evidence.add"]
    assert role("verifier") == previous["verifier"]
    assert upgraded.execute("role.show", {"name": "team-lead"}, factory_id=custom)["permissions"] == customized
