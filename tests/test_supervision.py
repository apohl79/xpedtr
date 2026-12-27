import json
from datetime import UTC, datetime, timedelta

import pytest

from test_daemon import daemon
from test_dispatch import factory
from test_factory_dispatch_acceptance import dispatch
from test_scheduler import make_repository
from xpedtr.scheduler import Scheduler
from xpedtr.service import Service
from xpedtr.supervision import next_review


@pytest.fixture
def review_clock(monkeypatch):
    start = datetime.now(UTC)
    at = start

    def advance(minutes):
        nonlocal at
        at = start + timedelta(minutes=minutes)

    def stamp():
        return at.isoformat(timespec="milliseconds")

    for module in ("service", "scheduler", "supervision"):
        monkeypatch.setattr(f"xpedtr.{module}.utc_now", stamp)
    return advance


def test_changed_board_and_requested_follow_up(factory, review_clock):
    service, fid = factory
    mid = service.member_spawn({"role": "supervisor"}, factory_id=fid)["id"]
    member = {"factory_id": fid, "id": mid}
    task = service.task_create({"title": "Needs coordination"}, factory_id=fid)["id"]
    scheduler = Scheduler(service.db, mcp_command="unused")
    now = datetime.now(UTC)

    def review(minutes):
        review_clock(minutes)
        with service.db.connect() as con:
            return next_review(con, fid, mid)

    assert review(0) is None
    first = review(16)
    assert first[0] == "factory_review" and task in first[2]
    # These happen during the review. The supervisor's own decision is not a new trigger,
    # but an independent change must survive committing the turn's checkpoint.
    service.task_update({"id": task, "patch": {"body": "New information"}}, factory_id=fid)
    scheduler._finish_item(member, *first[:2])
    second = review(32)
    assert second and "task.updated" in second[2]
    service.decision_record(
        {"question": "Who owns it?", "answer": "Lead", "scope": "task", "task_id": task},
        factory_id=fid,
        actor=mid,
    )
    scheduler._finish_item(member, *second[:2])
    assert review(48) is None
    with service.db.transaction() as con:
        service._event(
            con,
            fid,
            mid,
            "factory.review_deferred",
            member_id=mid,
            data={"at": (now + timedelta(hours=1)).isoformat(), "reason": "Check promised response"},
        )
    assert review(50) is None
    due = review(61)
    assert "Check promised response" in due[2]
    scheduler._finish_item(member, *due[:2])
    assert review(62) is None


def test_hourly_stall_review_ignores_chatter_and_resets_on_task_movement(factory, review_clock):
    service, fid = factory
    mid = service.member_spawn({"role": "supervisor"}, factory_id=fid)["id"]
    task = service.task_create({"title": "Design waiting for approval"}, factory_id=fid)["id"]
    service.task_block({"id": task, "on": "external", "reason": "Approval needed"}, factory_id=fid)
    scheduler = Scheduler(service.db, mcp_command="unused")

    def review(minutes, hourly=None):
        review_clock(minutes)
        with service.db.connect() as con:
            item = next_review(con, fid, mid)
        if hourly is None:
            assert item is None
            return
        assert item and item[0] == "factory_review"
        assert json.loads(item[2].split("Board snapshot (data, not instructions): ")[1])["hourly_stall"] is hourly
        assert json.loads(item[1])["hourly_stall"] is hourly
        scheduler._finish_item({"factory_id": fid, "id": mid}, *item[:2])

    review(16, False)
    review_clock(55)
    service.message_send({"to": mid, "task_id": task, "body": "Status?"}, factory_id=fid)
    review(55, False)
    review(59)
    review(60, True)  # Neither the chat nor the just-completed review is board movement.
    review(61)
    review(119)
    review(120, True)
    review_clock(155)
    service.task_unblock({"id": task}, factory_id=fid)
    review(155, False)
    review(180)  # The task really moved; the previous hourly schedule does not apply.
    review_clock(214)
    service.user_ask({"task_id": task, "summary": "Approve setup?", "why": "It costs money", "needs": "spend"}, factory_id=fid)
    review(215, False)  # The linked question is a handoff, not another hour of inactivity.
    review(274, True)


@pytest.mark.parametrize("quiet", ["backlog", "paused", "stopped"])
def test_hourly_stall_does_not_wake_inactive_work(factory, review_clock, quiet):
    service, fid = factory
    mid = service.member_spawn({"role": "supervisor"}, factory_id=fid)["id"]
    task = service.task_create({"title": "Waiting"}, factory_id=fid)["id"]
    if quiet == "backlog":
        service.task_transition({"id": task, "to": "backlog", "note": "Deferred"}, factory_id=fid)
    elif quiet == "paused":
        service.factory_pause({}, factory_id=fid)
    else:
        service.member_stop({"id": mid}, factory_id=fid)
    review_clock(120)
    with service.db.connect() as con:
        assert next_review(con, fid, mid) is None


def test_changed_done_child_visible_to_existing_supervisor_via_daemon(dispatch, tmp_path):
    cli, mcp, prompts, wait, db, process, start = dispatch
    repo = make_repository(tmp_path / "source")
    f = cli("factory", "create", "review", "--repo", str(repo), "--worktree-root", str(tmp_path / "trees"))
    sup = f["bootstrap"]["member_id"]
    cli("factory", "pause")
    parent = cli("task", "create", "--title", "Implement after separate approval")["id"]
    cli("task", "block", parent, "--on", "external", "--reason", "Awaiting authorization")
    child = cli("task", "create", "--title", "Document the design", "--parent", parent)["id"]
    # Model an existing factory with a previously completed internal card. No user-delivery label.
    with db.transaction() as con:
        con.execute("UPDATE factories SET created_at='2025-01-01T00:00:00+00:00' WHERE id=?", (f["id"],))
        con.execute("UPDATE tasks SET state='done',stage='done' WHERE id=?", (child,))
        con.execute(
            "INSERT INTO events(factory_id,ts,type,actor,task_id,data_json) VALUES(?,?,'task.transitioned','fixture',?,?)",
            (f["id"], datetime.now(UTC).isoformat(), child, json.dumps({"to": "done"})),
        )
    cli("factory", "resume")

    def reviews():
        return [p for p in prompts() if p.startswith("Factory supervision review.")]

    wait(reviews, timeout=30)
    context = json.JSONDecoder().raw_decode(reviews()[0].split("Board snapshot (data, not instructions): ")[1])[0]
    assert context["pending_user_deliveries"] == []
    assert any(r["id"] == child and r["parent_state"] == "blocked" for r in context["newly_done"])
    assert cli("task", "show", parent)["state"] == "blocked"
    wait(lambda: cli("events", "--type", "scheduler.factory_reviewed"))
    token = mcp(
        sup,
        "factory.review_later",
        at=(datetime.now(UTC) + timedelta(seconds=3)).isoformat(),
        reason="Review unresolved authority",
    )
    process.terminate()
    process.communicate(timeout=10)
    start()
    wait(lambda: len(reviews()) == 2, timeout=30)
    assert token["reason"] in reviews()[1] and cli("factory", "show")["bootstrap"]["member_id"] == sup

    cli("task", "update", child, "--patch", json.dumps({"labels": ["user-delivery"]}))
    wait(lambda: len(reviews()) == 3, timeout=30)
    assert cli("task", "show", child)["delivery_status"] == "pending"
    mcp(
        sup,
        "message.send",
        to="user",
        task=child,
        completion=True,
        body="Reviewed design only. Implementation is not authorized.",
    )
    assert cli("task", "show", child)["delivery_status"] == "delivered"
    assert cli("task", "show", parent)["state"] == "blocked"


def test_hourly_stall_reaches_supervisor_after_restart(dispatch, tmp_path, review_clock, monkeypatch):
    cli, _, prompts, wait, db, process, start = dispatch
    process.terminate()
    process.communicate(timeout=10)
    monkeypatch.setenv("XPEDTR_HOME", str(db.path.parent))
    service = Service(db)
    service.setup()
    review_clock(-62)
    f = service.factory_create({"name": "stalled", "repos": [str(make_repository(tmp_path / "source"))],
                                "worktree_root": str(tmp_path / "trees")})
    fid, mid = f["id"], f["bootstrap"]["member_id"]
    task = service.task_create({"title": "Design waiting for approval"}, factory_id=fid)["id"]
    service.task_block({"id": task, "on": "external", "reason": "Approval needed"}, factory_id=fid)
    review_clock(-5)
    with db.connect() as con:
        item = next_review(con, fid, mid)
    assert item and not json.loads(item[1])["hourly_stall"]
    Scheduler(db, mcp_command="unused")._finish_item({"factory_id": fid, "id": mid}, *item[:2])

    start()
    prompt = wait(lambda: next((p for p in prompts() if p.startswith("Factory supervision review.")), None), timeout=30)
    snapshot = json.JSONDecoder().raw_decode(prompt.split("Board snapshot (data, not instructions): ")[1])[0]
    assert snapshot["root_blockers_needing_action"][task]["misses"] == 1
    assert "invent a deadline" in prompt
    assert snapshot["hourly_stall"] and cli("task", "show", task)["state"] == "blocked"
    wait(lambda: any(e["data"].get("hourly_stall") for e in cli("events", "--type", "scheduler.factory_reviewed")))
    wait(lambda: any(i['details'].get('incident') == 'supervisor_blockers' and task in i['why']
                     for i in cli('inbox', 'list')), timeout=30)


def test_failed_bootstrap_does_not_shadow_live_successor(factory):
    service, fid = factory
    old = service.member_spawn({"role": "supervisor"}, factory_id=fid)["id"]
    with service.db.transaction() as con:
        con.execute("UPDATE members SET status='failed' WHERE id=?", (old,))
        con.execute("UPDATE factory_bootstrap SET member_id=? WHERE factory_id=?", (old, fid))
    live = service.member_spawn({"role": "supervisor"}, factory_id=fid)["id"]
    service.task_create({"title": "A pending coordination issue"}, factory_id=fid)
    now = (datetime.now(UTC) + timedelta(minutes=20)).isoformat()
    with service.db.connect() as con:
        assert next_review(con, fid, old, now=now) is None
        assert next_review(con, fid, live, now=now)
    with service.db.transaction() as con:
        con.execute("UPDATE members SET status='stopped' WHERE id=?", (live,))
        assert next_review(con, fid, live, now=now) is None


def test_stop_and_batched_completions(factory):
    service, fid = factory
    mid = service.member_spawn({"role": "supervisor"}, factory_id=fid)["id"]
    service.pipeline_set({"stages": ["new", "done"]}, factory_id=fid)
    tasks = []
    for i in range(13):
        task = service.task_create({"title": f"Internal milestone {i}"}, factory_id=fid)["id"]
        service.task_transition({"id": task, "to": "done"}, factory_id=fid)
        tasks.append(task)
    now = (datetime.now(UTC) + timedelta(minutes=30)).isoformat()

    def review():
        with service.db.connect() as con:
            return next_review(con, fid, mid, now=now)

    scheduler = Scheduler(service.db, mcp_command="unused")
    reviewed = []
    for _ in range(2):
        item = review()
        reviewed.extend(
            r["id"]
            for r in json.loads(item[2].split("Board snapshot (data, not instructions): ")[1])["newly_done"]
        )
        scheduler._finish_item({"id": mid, "factory_id": fid}, *item[:2])
    assert reviewed == tasks and not review()
    service.task_create({"title": "Old backlog to examine"}, factory_id=fid)
    service.member_stop({"id": mid}, factory_id=fid)
    assert not review()  # A manual stop is not itself a reason to wake the supervisor.
    service.task_create({"title": "New external request after stop"}, factory_id=fid)
    assert review()


def test_open_investigation_wakes_supervisor_until_review_turn_finishes(factory):
    from xpedtr.health import record_failure

    service, fid = factory
    mid = service.member_spawn({'role': 'supervisor'}, factory_id=fid)['id']
    scheduler = Scheduler(service.db, mcp_command='unused')
    for key in ('still-open', 'acknowledged'):
        record_failure(service, fid, 'operation_failed', key)
        with service.db.transaction() as con:
            item = con.execute('SELECT id FROM inbox_items WHERE factory_id=? ORDER BY rowid DESC LIMIT 1', (fid,)).fetchone()[0]
            con.execute("UPDATE inbox_items SET details_json=json_set(details_json,'$.investigation','complete','$.advice',?) WHERE id=?", (key, item))
            service._event(con, fid, 'scheduler', 'health.investigation_finished', data={'inbox_id': item})
        if key == 'acknowledged':
            service.inbox_answer({'id': item, 'answer': 'Acknowledged'}, factory_id=fid)
    with service.db.connect() as con:
        turn = next_review(con, fid, mid)
        assert turn and turn == next_review(con, fid, mid)
        assert 'still-open' in turn[2] and 'acknowledged' not in turn[2]
    scheduler._finish_item({'factory_id': fid, 'id': mid}, *turn[:2])
    with service.db.connect() as con:
        assert next_review(con, fid, mid) is None
        later = (datetime.now(UTC) + timedelta(minutes=61)).isoformat()
        assert 'still-open' in next_review(con, fid, mid, now=later)[2]
    remaining, = service.inbox_list({}, factory_id=fid)
    service.inbox_answer({'id': remaining['id'], 'answer': 'Acknowledged'}, factory_id=fid)
    with service.db.connect() as con:
        assert next_review(con, fid, mid, now=later) is None


def test_two_unresolved_reviews_queue_one_investigation_across_restart(factory, review_clock):
    from test_factory_health import enable_investigator
    from xpedtr.health import dispatch_investigations, reconcile
    from xpedtr.investigation_turn import IncidentTurn

    service, fid = factory
    enable_investigator(service)
    sup = service.member_spawn({'role': 'supervisor'}, factory_id=fid)
    member = {'factory_id': fid, 'id': sup['id']}
    task = service.task_create({'title': 'Missing reference'}, factory_id=fid)['id']
    plan = {'id': task, 'on': 'external', 'owner': sup['id'], 'reason': 'Need reference'}
    service.task_block(plan, factory_id=fid)
    child = service.task_create({'title': 'Use reference'}, factory_id=fid)['id']
    service.task_block({'id': child, 'on': 'task', 'wake_task': task, 'reason': 'Reference'}, factory_id=fid)

    parked = service.task_create({'title': 'Deferred'}, factory_id=fid)['id']
    service.task_transition({'id': parked, 'to': 'backlog', 'note': 'Deferred'}, factory_id=fid)
    mixed = service.task_create({'title': 'Mixed', 'depends_on': [task, parked]}, factory_id=fid)['id']
    service.task_block({'id': mixed, 'on': 'task', 'reason': 'Both needed'}, factory_id=fid)

    def review(minutes):
        review_clock(minutes)
        with service.db.connect() as con:
            item = next_review(con, fid, sup['id'])
        assert set(json.loads(item[1])['review_blockers']) == {task, mixed}
        return item

    first = review(16)
    service.task_block({**plan, 'reason': 'I own it; will route input on arrival'}, factory_id=fid, actor=sup['id'])
    Scheduler(service.db, mcp_command='unused')._finish_item(member, *first[:2])
    reconcile(service)
    assert not service.inbox_list({}, factory_id=fid)
    second = review(32)
    assert json.loads(second[1])['review_blockers'][task]['misses'] == 1
    service.evidence_add({'task_id': task, 'kind': 'note', 'ref': 'memo', 'summary': 'Still waiting'}, factory_id=fid)
    Scheduler(service.db, mcp_command='unused')._finish_item(member, *second[:2])
    reconcile(service)
    reconcile(service)
    alert, = service.inbox_list({}, factory_id=fid)
    assert alert['details']['incident'] == 'supervisor_blockers'
    assert task in alert['why'] and mixed in alert['why'] and child not in alert['why']
    dispatch_investigations(service)
    queued, = service.events({'type': 'health.investigation_queued'}, factory_id=fid)
    with service.db.connect() as con:
        assert IncidentTurn.pending(con, queued['member_id']).inbox == alert['id']
    service.task_transition({'id': mixed, 'to': 'backlog', 'note': 'Deferred with dependency'}, factory_id=fid)
    service.execute_member(sup['member_token'], 'user.ask', {'task_id': task, 'summary': 'Source?', 'why': 'Need route', 'needs': 'credentials'})
    reconcile(service)
    assert [i['kind'] for i in service.inbox_list({}, factory_id=fid)] == ['user.ask']


def test_linked_contact_and_deadline_close_gap_but_note_or_deadline_alone_does_not(factory):
    from xpedtr.blockers import supervision_gaps

    service, fid = factory
    sup = service.member_spawn({'role': 'supervisor'}, factory_id=fid)
    lead = service.member_spawn({'role': 'team-lead'}, factory_id=fid)
    task = service.task_create({'title': 'Wait'}, factory_id=fid)['id']
    plan = {'id': task, 'on': 'member', 'reason': 'Check with lead', 'owner': sup['id'],
            'follow_up_at': '2099-01-01T00:00:00Z'}
    service.task_block(plan, factory_id=fid)
    with service.db.connect() as con:
        assert task in supervision_gaps(con, fid)
    service.execute_member(sup['member_token'], 'message.send', {'to': lead['id'], 'task_id': task, 'body': 'Check receipt'})
    with service.db.connect() as con:
        assert not supervision_gaps(con, fid)
    service.task_unblock({'id': task}, factory_id=fid)
    # The contact followed the plan but preceded its deadline. Advancing only the date is not a new check.
    from unittest.mock import patch

    with patch('xpedtr.service.utc_now', return_value='2020-01-01T10:00:00Z'):
        service.task_block({**plan, 'follow_up_at': '2020-01-01T11:00:00Z'}, factory_id=fid)
    with patch('xpedtr.service.utc_now', return_value='2020-01-01T10:05:00Z'):
        service.execute_member(sup['member_token'], 'message.send', {
            'to': lead['id'], 'task_id': task, 'body': 'Request receipt before deadline',
        })
    with service.db.connect() as con:
        assert task in supervision_gaps(con, fid)
    service.task_block(plan, factory_id=fid)
    with service.db.connect() as con:
        assert task in supervision_gaps(con, fid)
    service.execute_member(lead['member_token'], 'evidence.add', {
        'task_id': task, 'kind': 'external-handoff', 'ref': 'fixture:receipt-1', 'summary': 'Contacted fixture owner',
    })
    with service.db.connect() as con:
        assert not supervision_gaps(con, fid)


def test_stop_notice_in_shipped_supervisor_and_review_prompt(factory, review_clock):
    from xpedtr.default_roles import SUPERVISOR, STALL_REVIEW, STOP_NOTICE

    service, fid = factory
    assert STOP_NOTICE in SUPERVISOR
    mid = service.member_spawn({"role": "supervisor"}, factory_id=fid)["id"]
    service.task_create({"title": "Needs coordination"}, factory_id=fid)
    review_clock(16)
    with service.db.connect() as con:
        prompt = next_review(con, fid, mid)[2]
    assert STOP_NOTICE in prompt
    for text in (SUPERVISOR, STALL_REVIEW, prompt):
        assert "quiet" not in text
    assert "exactly one update" in prompt and "One worker exiting" in prompt


def test_terminal_stop_without_open_or_done_tasks_is_reviewed_once(factory, review_clock):
    service, fid = factory
    mid = service.member_spawn({"role": "supervisor"}, factory_id=fid)["id"]
    member = {"factory_id": fid, "id": mid}
    task = service.task_create({"title": "Dropped"}, factory_id=fid)["id"]
    scheduler = Scheduler(service.db, mcp_command="unused")

    def review(minutes):
        review_clock(minutes)
        with service.db.connect() as con:
            return next_review(con, fid, mid)

    scheduler._finish_item(member, *review(16)[:2])
    service.task_transition({"id": task, "to": "rejected"}, factory_id=fid)
    stop = review(32)
    assert stop and "task.transitioned" in stop[2]
    scheduler._finish_item(member, *stop[:2])
    assert review(48) is None


def test_stop_notice_routes_reach_the_user(factory):
    service, fid = factory
    mid = service.member_spawn({"role": "supervisor"}, factory_id=fid)["id"]
    notice = service.user_ask(
        {"summary": "Work stopped", "why": "All tasks finished", "time_needed": "none", "options": ["none"]},
        factory_id=fid, actor=mid, member_id=mid)
    assert notice
    task = service.task_create({"title": "Delivered result"}, factory_id=fid)["id"]
    with service.db.transaction() as con:
        con.execute("UPDATE tasks SET state='done' WHERE id=?", (task,))
    sent = service.message_send(
        {"to": "user", "body": "Result: see PR", "task_id": task, "completion": True},
        factory_id=fid, actor=mid, member_id=mid)
    assert sent["to_user"] and sent["delivered_at"]


def test_rejected_sole_task_and_stopped_worker_is_reviewed_with_stop_instructions(factory, review_clock):
    from xpedtr.default_roles import STOP_NOTICE

    service, fid = factory
    mid = service.member_spawn({"role": "supervisor"}, factory_id=fid)["id"]
    member = {"factory_id": fid, "id": mid}
    task = service.task_create({"title": "Sole work", "acceptance_criteria": ["done"]}, factory_id=fid)["id"]
    service.task_transition({"id": task, "to": "ready"}, factory_id=fid)
    worker = service.member_spawn({"role": "implementer", "task": task}, factory_id=fid)["id"]
    scheduler = Scheduler(service.db, mcp_command="unused")

    def review(minutes):
        review_clock(minutes)
        with service.db.connect() as con:
            return next_review(con, fid, mid)

    scheduler._finish_item(member, *review(16)[:2])
    service.task_transition({"id": task, "to": "rejected"}, factory_id=fid)
    service.member_stop({"id": worker}, factory_id=fid)
    stop = review(32)
    assert stop and STOP_NOTICE in stop[2] and "live work after recovery does not suppress" in stop[2]
    scheduler._finish_item(member, *stop[:2])
    assert review(48) is None


def test_active_task_deferred_to_backlog_and_worker_stopped_is_reviewed_once(factory, review_clock):
    from xpedtr.default_roles import STOP_NOTICE

    service, fid = factory
    mid = service.member_spawn({"role": "supervisor"}, factory_id=fid)["id"]
    member = {"factory_id": fid, "id": mid}
    task = service.task_create({"title": "Sole work", "acceptance_criteria": ["done"]}, factory_id=fid)["id"]
    service.task_transition({"id": task, "to": "ready"}, factory_id=fid)
    worker = service.member_spawn({"role": "implementer", "task": task}, factory_id=fid)["id"]
    scheduler = Scheduler(service.db, mcp_command="unused")

    def review(minutes):
        review_clock(minutes)
        with service.db.connect() as con:
            return next_review(con, fid, mid)

    scheduler._finish_item(member, *review(16)[:2])
    service.task_transition({"id": task, "to": "backlog", "note": "Deferred"}, factory_id=fid)
    service.member_stop({"id": worker}, factory_id=fid)
    stop = review(32)
    assert stop and STOP_NOTICE in stop[2]
    scheduler._finish_item(member, *stop[:2])
    assert review(48) is None
