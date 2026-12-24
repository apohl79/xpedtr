import json
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta

import pytest

from test_dispatch import events, make_dispatch_factory, ready
from xpedtr import stage_accountability as stages
from xpedtr.db import Database
from xpedtr.scheduler import Scheduler
from xpedtr.service import Service


def setup_stage(tmp_path, target='integrate'):
    service, factory = make_dispatch_factory(tmp_path)
    service.factory_update({"patch": {"concurrency_cap": 8}}, factory_id=factory)
    task = ready(service, factory, 'Design only')
    scheduler = Scheduler(service.db, mcp_command='fixture')

    def spawn(role):
        member = service.member_spawn({'role': role}, factory_id=factory)
        member.update(harness_kind='acp', command='xkodr-acp', repositories=[])
        scheduler._set_status(member['id'], 'idle', ('starting',))
        scheduler._finish_item(member, 'event', events(service, 'member.spawn_requested')[-1]['id'])
        return member

    lead, supervisor = spawn('team-lead'), spawn('supervisor')
    if target != 'ready':
        for stage in ['plan', 'implement']:
            service.task_transition({'id': task, 'to': stage}, factory_id=factory)
    for stage, role, following in [('ready' if target == 'ready' else 'implement', 'implementer', 'review'),
                                    ('review', 'reviewer', 'verify'), ('verify', 'verifier', 'integrate'),
                                    ('integrate', 'integrator', None)]:
        worker = spawn(role)
        service.task_claim({'id': task, 'member_id': worker['id']}, factory_id=factory, actor=lead['id'])
        if stage == target:
            return service, task, lead, supervisor, worker, scheduler
        service.execute_member(worker['member_token'], 'task.transition', {'id': task, 'to': following})


def levels(service):
    return [json.loads(e['data_json'])['level'] for e in events(service, 'scheduler.stage_intervention')]


def after(service, seconds):
    ts = events(service, 'scheduler.stage_intervention')[-1]['ts']
    return (datetime.fromisoformat(ts) + timedelta(seconds=seconds)).isoformat()


@pytest.mark.parametrize('stage', ['implement', 'review', 'verify', 'integrate'])
def test_acked_handoff_is_not_a_disposition(tmp_path, stage):
    service, task, lead, supervisor, worker, scheduler = setup_stage(tmp_path, stage)
    stages.reconcile(service)
    assert not levels(service)
    claim = scheduler._next(worker)
    msg = service.execute_member(worker['member_token'], 'message.send',
                                 {'task_id': task, 'to': lead['id'], 'body': 'Evidence ready'})
    service.execute_member(lead['member_token'], 'message.ack', {'id': msg['id']})
    scheduler._finish_item(worker, *claim[:2])
    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(stages.reconcile, [service, service]))
    assert levels(service) == ['team-lead']
    item = scheduler._next(lead)
    assert 'unresolved stage' in item[2] and task in item[2] and stage in item[2]
    scheduler._finish_item(lead, *item[:2])
    assert scheduler._next(lead) is None
    service = Service(Database(service.db.path))
    stages.reconcile(service, now=after(service, 299))
    assert levels(service) == ['team-lead']
    stages.reconcile(service, now=after(service, 300))
    assert levels(service) == ['team-lead', 'supervisor']
    item = scheduler._next(supervisor)
    assert 'unresolved stage' in item[2] and task in item[2]
    scheduler._finish_item(supervisor, *item[:2])
    for _ in range(2):
        stages.reconcile(service, now=after(service, 301))
    assert levels(service) == ['team-lead', 'supervisor', 'investigator']
    with service.db.connect() as con:
        assert len(stages.live_alerts(con, lead['factory_id'])) == 1
    from test_factory_health import enable_investigator
    from xpedtr import health
    from xpedtr.investigation_turn import IncidentTurn
    enable_investigator(service)
    if stage == 'integrate':
        health.dispatch_investigations(service)
        with service.db.connect() as con:
            turn = IncidentTurn.pending(con, events(service, 'health.investigation_queued')[0]['member_id'])
            assert turn.valid(con, 'queued')
    service.task_block({'id': task, 'on': 'external', 'reason': 'awaiting hardware'}, factory_id=lead['factory_id'])
    with service.db.connect() as con:
        assert not stages.live_alerts(con, lead['factory_id'])
    if stage == 'integrate':
        assert not turn.start(service)
    else:
        health.dispatch_investigations(service)
        assert not events(service, 'health.investigation_queued')


def test_busy_and_changed_owner_do_not_get_stale_interventions(tmp_path):
    service, task, lead, supervisor, worker, scheduler = setup_stage(tmp_path, 'ready')
    factory = lead['factory_id']
    scheduler._finish_item(worker, *scheduler._next(worker)[:2])
    scheduler._set_status(worker['id'], 'busy', ('idle',))
    stages.reconcile(service)
    assert not levels(service)
    scheduler._set_status(worker['id'], 'idle', ('busy',))
    stages.reconcile(service)
    assert scheduler._next(lead)[0] == 'handoff'
    scheduler._set_status(worker['id'], 'busy', ('idle',))
    assert scheduler._next(lead) is None
    stages.reconcile(service, now=after(service, 305))
    assert levels(service) == ['team-lead']
    scheduler._set_status(worker['id'], 'idle', ('busy',))
    service.task_transition({'id': task, 'to': 'plan'}, factory_id=factory)
    assert scheduler._next(lead) is None
    stages.reconcile(service)
    assert 'plan' in scheduler._next(lead)[2]
    service.member_stop({'id': worker['id']}, factory_id=factory)
    service.execute_member(supervisor['member_token'], 'task.assignment.release',
                           {'id': task, 'expected_member': worker['id']})
    service.member_spawn({'role': 'implementer', 'task': task}, factory_id=factory)
    assert scheduler._next(lead) is None
    stages.reconcile(service, now=after(service, 600))
    assert levels(service) == ['team-lead', 'team-lead']


def test_message_turn_starts_deadline_even_if_lead_never_acts(tmp_path):
    service, task, lead, supervisor, worker, scheduler = setup_stage(tmp_path, 'implement')
    message = service.execute_member(lead['member_token'], 'message.send',
                                     {'task_id': task, 'to': worker['id'], 'body': 'Check evidence'})
    service.execute_member(worker['member_token'], 'message.ack', {'id': message['id']})
    reply = service.execute_member(worker['member_token'], 'message.send',
                                   {'task_id': task, 'to': lead['id'], 'body': 'Ready for review'})
    stages.reconcile(service)
    assert levels(service) == ['team-lead']
    assert scheduler._next(lead)[:2] == ('message', reply['id'])
    stages.reconcile(service, now=after(service, 301))
    assert levels(service) == ['team-lead', 'supervisor']
    service.execute_member(lead['member_token'], 'message.ack', {'id': reply['id']})
    assert scheduler._next(lead) is None
    assert 'unresolved stage' in scheduler._next(supervisor)[2]
    service.user_ask({'task_id': task, 'summary': 'Which key?', 'why': 'No session has it', 'needs': 'credentials'},
                     factory_id=lead['factory_id'])
    with service.db.connect() as con:
        assert stages.next_intervention(con, supervisor) is None
    stages.reconcile(service, now=after(service, 305))
    assert levels(service) == ['team-lead', 'supervisor']


def test_send_rechecks_selected_stage_after_admission_or_reconnect(tmp_path):
    import asyncio
    from unittest.mock import AsyncMock

    service, task, lead, _, worker, scheduler = setup_stage(tmp_path, 'ready')
    scheduler._finish_item(worker, *scheduler._next(worker)[:2])
    stages.reconcile(service)
    selected = scheduler._next(lead)
    service.task_transition({'id': task, 'to': 'plan'}, factory_id=lead['factory_id'])
    stages.reconcile(service)
    client = AsyncMock()
    assert asyncio.run(scheduler._send_turn(client, selected[2], (lead, selected))) is None
    client.prompt.assert_not_called()
    current = scheduler._next(lead)
    asyncio.run(scheduler._send_turn(client, current[2], (lead, current)))
    client.prompt.assert_awaited_once_with(current[2])
