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
    ask = service.user_ask({'task_id': task, 'summary': 'Which route?', 'why': 'Need owner'}, factory_id=fid)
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
