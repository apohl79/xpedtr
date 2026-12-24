import json
from unittest.mock import patch
from datetime import UTC, datetime, timedelta

import pytest

from test_dispatch import factory, events, ready
from test_factory_health import enable_investigator
from xpedtr import health, mcp_readiness
from xpedtr.blockers import pending_review
from xpedtr.db import Database
from xpedtr.dispatch import dispatch_ready
from xpedtr.investigation_turn import IncidentTurn
from xpedtr.scheduler import Scheduler
from xpedtr.service import Service
from xpedtr.supervision import next_review


def fail(service, fid, mid, reason='ACPError: MCP readiness check failed', session='saved'):
    incident = mcp_readiness.report(service, mid, 'Readiness failed: ACPRequestError')
    old = (datetime.now(UTC) - timedelta(days=2)).isoformat()
    with service.db.transaction() as con, patch('xpedtr.scheduler.utc_now', return_value=old):
        con.execute("UPDATE members SET status='failed', session_ref=? WHERE id=?", (session, mid))
        Scheduler(service.db, mcp_command='unused')._event(con, {'id': mid, 'factory_id': fid}, 'member.failed',
                                                         {'reason': reason, 'connection_incident': incident})

    return incident


@pytest.mark.parametrize('role', ['team-lead', 'supervisor'])
def test_failed_coordinator_revisited_after_restart(factory, role):
    service, fid = factory
    mid = service.member_spawn({'role': role}, factory_id=fid)['id']
    with service.db.transaction() as con:
        if role == 'supervisor':
            con.execute('UPDATE factory_bootstrap SET member_id=? WHERE factory_id=?', (mid, fid))
    Scheduler(service.db, mcp_command='unused')._finish_item({'id': mid, 'factory_id': fid}, 'event', str(events(service, 'member.spawn_requested')[0]['id']))
    fail(service, fid, mid)
    msg = service.message_send({'to': mid, 'body': 'fresh handoff'}, factory_id=fid)
    service.factory_pause({}, factory_id=fid)
    health.reconcile(service)
    assert service.member_show({'id': mid}, factory_id=fid)['status'] == 'failed'
    service.factory_resume({}, factory_id=fid)
    for _ in range(2):
        health.reconcile(Service(Database(service.db.path)))
    member, = service.member_list({}, factory_id=fid)
    assert (member['id'], member['session_ref'], member['status']) == (mid, 'saved', 'starting')
    assert Scheduler(service.db, mcp_command='unused')._next(member)[:2] == ('message', msg['id'])
    assert len(service.inbox_list({}, factory_id=fid)) == 1
    with service.db.transaction() as con:
        service._event(con, fid, 'scheduler', 'mcp.verified', member_id=mid)
    health.reconcile(service)
    assert not service.inbox_list({}, factory_id=fid)
    assert service.inbox_list({'all': True}, factory_id=fid)[0]['details']['investigation'] == 'pending'
    incident = fail(service, fid, mid, 'prior turn outcome unknown')
    with service.db.transaction() as con:
        con.execute("UPDATE inbox_items SET details_json=json_set(details_json,'$.release.status','deployed') WHERE id=?", (incident,))
        service._event(con, fid, 'scheduler', 'member.started', member_id=mid)
    if role == 'team-lead':
        ready(service, fid, 'new work')
        dispatch_ready(service)
    health.reconcile(service)
    assert service.member_show({'id': mid}, factory_id=fid)['status'] == 'failed'


def test_investigations_rotate_and_retry_after_interruption(factory):
    service, fid = factory
    enable_investigator(service)
    for reason in ('first', 'second'):
        health.record_failure(service, fid, 'operation_failed', reason)
    for attempt in range(3):
        health.dispatch_investigations(service, now=(datetime.now(UTC) + timedelta(hours=attempt)).isoformat())
        with service.db.transaction() as con:
            mid = con.execute("SELECT member_id FROM events WHERE type='health.investigation_queued' ORDER BY id DESC LIMIT 1").fetchone()[0]
            turn = IncidentTurn.pending(con, mid)
            assert turn and turn.details['signature'] == ('second' if attempt == 1 else 'first')
            assert turn.start(service)
            turn.finish(service, 'interrupted' if attempt == 0 else 'unavailable', 'connection lost')
            con.execute("UPDATE members SET status='failed',session_ref=? WHERE id=?", ("saved", mid))
        service = Service(Database(service.db.path))


def test_release_reopens_review_without_deciding_a_question(factory):
    service, fid = factory
    sup = service.member_spawn({'role': 'supervisor'}, factory_id=fid)
    task = ready(service, fid, 'handoff')
    worker = service.member_spawn({'role': 'implementer', 'task': task}, factory_id=fid)['id']
    service.task_block({'id': task, 'on': 'member', 'reason': 'await worker', 'owner': sup['id']}, factory_id=fid)
    with service.db.transaction() as con:
        service._event(con, fid, 'scheduler', 'scheduler.blockers_reviewed', data={'conditions': pending_review(con, fid)[0]})
    service.member_stop({'id': worker}, factory_id=fid)
    service.execute_member(sup['member_token'], 'task.assignment.release', {'id': task, 'expected_member': worker})
    dispatch_ready(service)
    assert events(service, 'scheduler.blocker_review')
    ask = service.user_ask({'task_id': task, 'summary': 'Which route?', 'why': 'Need owner', 'needs': 'credentials'}, factory_id=fid)
    with service.db.connect() as con:
        assert ask['id'] in next_review(con, fid, sup['id'])[2]
        assert not pending_review(con, fid)[1]
    assert service.task_show({'id': task}, factory_id=fid)['state'] == 'blocked'


def test_changed_model_allows_replacement_without_replaying_old_handoff(factory):
    service, fid = factory
    mid = service.member_spawn({'role': 'team-lead'}, factory_id=fid)['id']
    with service.db.transaction() as con:
        service._event(con, fid, 'scheduler', 'member.started', member_id=mid)
        con.execute("INSERT INTO models(id,harness_id,provider_model,cost_class) VALUES ('new','fixture','new','subscription')")
    fail(service, fid, mid)
    msg = service.message_send({'to': mid, 'body': 'old handoff'}, factory_id=fid)
    service.role_configure({'name': 'team-lead', 'model': 'new'}, factory_id=fid)
    ready(service, fid, 'fresh')
    for _ in range(2):
        health.reconcile(service)
        dispatch_ready(service)
    new, = [m for m in service.member_list({}, factory_id=fid) if m['id'] != mid]
    assert new['model_id'] == 'new' and events(service, 'scheduler.ready_work')[-1]['member_id'] == new['id']
    with service.db.connect() as con:
        assert tuple(con.execute('SELECT to_member_id,delivered_at FROM messages WHERE id=?', (msg['id'],)).fetchone()) == (mid, None)


def test_overdue_recovery_gets_a_turn_despite_continuous_messages(factory):
    service, fid = factory
    mid = service.member_spawn({'role': 'supervisor'}, factory_id=fid)['id']
    member = service.member_show({'id': mid}, factory_id=fid)
    scheduler = Scheduler(service.db, mcp_command='unused')
    scheduler._finish_item(member, 'event', str(events(service, 'member.spawn_requested')[0]['id']))
    with patch('xpedtr.service.utc_now', return_value=(datetime.now(UTC) - timedelta(hours=2)).isoformat()):
        health.record_failure(service, fid, 'operation_failed', 'still waiting')
    for _ in range(3):
        service.message_send({'to': mid, 'body': 'chatter'}, factory_id=fid)
        turn = scheduler._next(member)
        scheduler._finish_item(member, *turn[:2])
    assert len(events(service, 'scheduler.factory_reviewed')) == 1
    assert len(events(service, 'message.delivered')) == 2


def lost_turn_factory(factory, *, hold=True):
    """Four assigned Ready cards on hold, a supervisor, and a lead that failed in a turn with unknown outcome."""
    service, fid = factory
    service.factory_update({'patch': {'concurrency_cap': 32}}, factory_id=fid)
    sup = service.member_spawn({'role': 'supervisor'}, factory_id=fid)
    lead = service.member_spawn({'role': 'team-lead'}, factory_id=fid)
    cards = [ready(service, fid, f'card {index}') for index in range(4)]
    for card in cards:
        worker = service.member_spawn({'role': 'implementer', 'task': card}, factory_id=fid)
        if hold:
            service.execute_member(worker['member_token'], 'task.block', {
                'id': card, 'on': 'member', 'reason': 'lead must advance this card', 'owner': lead['id']})
    old_mail = service.message_send({'to': lead['id'], 'body': 'handoff for the old lead'}, factory_id=fid)
    lose_turn(service, fid, lead['id'])
    return service, fid, sup, lead['id'], cards, old_mail


def lose_turn(service, fid, mid, *, ended=True, **data):
    with service.db.transaction() as con:
        service._event(con, fid, 'scheduler', 'member.started', member_id=mid)
        con.execute("UPDATE members SET status='failed', token_hash=NULL, session_ref='saved' WHERE id=?", (mid,))
        if ended:
            con.execute("UPDATE runs SET ended_at='now', exit_reason='ACPError: connection lost' WHERE member_id=?", (mid,))
        Scheduler(service.db, mcp_command='unused')._event(con, {'id': mid, 'factory_id': fid}, 'member.failed',
                                                         {'reason': 'ACPError: connection lost', 'safe_resume': False, **data})


def leads(service, fid):
    return [m for m in service.member_list({}, factory_id=fid) if m['role_name'] == 'team-lead']


def test_lead_lost_in_an_unconfirmed_turn_is_replaced_once_by_a_fresh_lead_that_only_gets_the_board(factory):
    from concurrent.futures import ThreadPoolExecutor

    service, fid, sup, old, cards, old_mail = lost_turn_factory(factory)
    board = lambda: [service.task_show({'id': card}, factory_id=fid) for card in cards]
    before = board()
    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(dispatch_ready, [service, Service(Database(service.db.path))]))
    for _ in range(3):
        health.reconcile(service)
        dispatch_ready(Service(Database(service.db.path)))
    former, new = sorted(leads(service, fid), key=lambda member: member['id'] != old)
    assert (former['id'], former['status'], former['session_ref']) == (old, 'failed', 'saved')
    assert new['status'] == 'starting' and not new['session_ref'] and new['spawned_by'] is None
    replaced, = events(service, 'scheduler.lead_replaced')
    assert (replaced['member_id'], replaced['actor']) == (new['id'], 'scheduler') and old in replaced['data_json']
    assert not events(service, 'scheduler.lead_resuming')
    wake, = events(service, 'scheduler.blocker_review')
    assert wake['member_id'] == new['id'] and old in wake['data_json']
    assert board() == before
    with service.db.connect() as con:
        assert tuple(con.execute('SELECT to_member_id, delivered_at FROM messages WHERE id=?', (old_mail['id'],)).fetchone()) == (old, None)
        assert not con.execute('SELECT 1 FROM messages WHERE to_member_id=?', (new['id'],)).fetchone()
    scheduler = Scheduler(service.db, mcp_command='unused')
    spawn, = [e for e in events(service, 'member.spawn_requested') if e['member_id'] == new['id']]
    scheduler._finish_item(new, 'event', str(spawn['id']))
    kind, _, prompt = scheduler._next(new)[:3]
    assert kind == 'blocker_review' and f'replacing {old}' in prompt and 'supervisor only' in prompt
    assert all(card in prompt for card in cards)

    # A replacement that is lost the same way is not replaced again inside the retry interval.
    lose_turn(service, fid, new['id'])
    for _ in range(2):
        health.reconcile(service)
        dispatch_ready(service)
    assert len(leads(service, fid)) == 2 and len(events(service, 'scheduler.lead_replaced')) == 1


def test_a_lost_replacement_is_replaced_again_only_after_the_retry_interval(factory):
    service, fid, _, old, _, _ = lost_turn_factory(factory)
    earlier = (datetime.now(UTC) - timedelta(minutes=16)).isoformat()
    with patch('xpedtr.service.utc_now', return_value=earlier):
        dispatch_ready(service)
    second = events(service, 'scheduler.lead_replaced')[0]['member_id']
    lose_turn(service, fid, second)
    dispatch_ready(service)
    assert len(events(service, 'scheduler.lead_replaced')) == 1  # it never finished a prompt: the fault is not one session
    with service.db.transaction() as con:
        service._event(con, fid, 'scheduler', 'scheduler.prompt_completed', member_id=second)
    lose_turn(service, fid, second)
    dispatch_ready(service)
    replacements = events(service, 'scheduler.lead_replaced')
    assert [json.loads(e['data_json'])['replaces'] for e in replacements] == [old, second]
    assert {m['id']: m['status'] for m in leads(service, fid)} == {
        old: 'failed', second: 'failed', replacements[1]['member_id']: 'starting'}


@pytest.mark.parametrize('case', ['safe', 'no_reason', 'running', 'open_run', 'paused', 'at_capacity', 'nothing_to_coordinate'])
def test_lead_is_not_replaced_when_it_may_resume_or_may_still_be_running(factory, case):
    service, fid = factory
    if case == 'nothing_to_coordinate':
        service.factory_update({'patch': {'concurrency_cap': 32}}, factory_id=fid)
        old = service.member_spawn({'role': 'team-lead'}, factory_id=fid)['id']
        service.member_spawn({'role': 'implementer', 'task': ready(service, fid, 'assigned, no hold')}, factory_id=fid)
        lose_turn(service, fid, old)
    else:
        service, fid, _, old, _, _ = lost_turn_factory(factory)
    with service.db.transaction() as con:
        if case in ('safe', 'no_reason'):
            service._event(con, fid, 'scheduler', 'member.failed', member_id=old,
                           data={'reason': 'ACPError: launch failed', 'safe_resume': True} if case == 'safe' else {})
        if case == 'open_run':
            con.execute("UPDATE runs SET ended_at=NULL WHERE member_id=?", (old,))
    if case == 'paused':
        service.factory_pause({}, factory_id=fid)
    if case == 'at_capacity':
        service.member_spawn({'role': 'reviewer'}, factory_id=fid)
        service.factory_update({'patch': {'concurrency_cap': 1}}, factory_id=fid)
    for _ in range(3):
        dispatch_ready(service, (old,) if case == 'running' else ())
    assert [m['id'] for m in leads(service, fid)] == [old] and not events(service, 'scheduler.lead_replaced')
    assert not events(service, 'scheduler.blocker_review')
    assert len(events(service, 'scheduler.dispatch_deferred')) == (case == 'at_capacity')
