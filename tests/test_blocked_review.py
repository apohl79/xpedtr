import json
from datetime import UTC, datetime, timedelta

import pytest

from test_daemon import daemon
from test_dispatch import events, factory, ready
from test_factory_dispatch_acceptance import dispatch
from test_scheduler import make_repository
from xpedtr.dispatch import dispatch_ready
from xpedtr.scheduler import Scheduler
from xpedtr.service import ServiceError


def test_blocked_only_factory_gets_one_batched_review_across_restart(dispatch, tmp_path):
    cli, member_call, prompts, wait, _, process, start = dispatch
    source = make_repository(tmp_path / 'source')
    cli('factory', 'create', 'blocked-only', '--no-supervisor', '--repo', str(source),
        '--worktree-root', str(tmp_path / 'trees'))
    cli('factory', 'pause')
    tasks = []
    for title in ('Recorded deferral', 'Waiting on a delivery'):
        task = cli('task', 'create', '--title', title)['id']
        cli('task', 'block', task, '--on', 'external', '--reason', title)
        tasks.append(task)
    assert cli('member', 'list') == []
    cli('factory', 'resume')
    wait(lambda: cli('events', '--type', 'scheduler.blockers_reviewed'))
    lead, = cli('member', 'list')
    assert lead['role_name'] == 'team-lead'
    assert sum(p.startswith('Xpedtr event: scheduler.blocker_review.') for p in prompts()) == 1
    assert {t['id'] for t in member_call(lead['id'], 'task.list', filter={'state': 'blocked'})} == set(tasks)
    cli('factory', 'pause')
    queued = cli('message', 'send', '--to', lead['id'], '--task', tasks[0], '--body', 'Stale request to proceed')
    result = member_call(lead['id'], 'task.transition', id=tasks[0], to='backlog', note='Deferred until requested')
    assert result['state'] == 'backlog'
    cli('factory', 'resume')
    wait(lambda: any(queued['id'] in p and 'parked in Backlog' in p and 'Stale request to proceed' in p for p in prompts()))
    assert cli('task', 'show', tasks[1])['state'] == 'blocked'
    process.terminate()
    process.communicate(timeout=10)
    start()
    wait(lambda: cli('member', 'show', lead['id'])['status'] == 'idle')
    assert len(cli('events', '--type', 'scheduler.blocker_review')) == 1
    assert not cli('events', '--type', 'scheduler.ready_work')


def test_only_changed_conditions_wake_and_escalate_once(factory):
    service, fid = factory
    supervisor = service.member_spawn({'role': 'supervisor'}, factory_id=fid)['id']
    task = service.task_create({'title': 'Blocked'}, factory_id=fid)['id']
    other = service.task_create({'title': 'Other'}, factory_id=fid)['id']
    service.task_block({'id': task, 'on': 'external', 'reason': 'Awaiting delivery'}, factory_id=fid)
    dispatch_ready(service)
    wake, = events(service, 'scheduler.blocker_review')
    lead = {'factory_id': fid, 'id': wake['member_id']}
    service.member_spawn({'role': 'team-lead'}, factory_id=fid)
    dispatch_ready(service)
    assert events(service, 'scheduler.blocker_review') == [wake]
    scheduler = Scheduler(service.db, mcp_command='unused')

    def observe(tid, actor='user'):
        service.decision_record({'task_id': tid, 'scope': 'task', 'question': 'Arrived?', 'answer': 'Not yet'},
                                factory_id=fid, actor=actor)

    observe(task, lead['id'])  # Writing a note cannot hide the lack of an actual commitment.
    scheduler._finish_item(lead, 'blocker_review', str(wake['id']))
    escalation, = events(service, 'scheduler.blocker_escalated')
    msg, = service.message_list({}, factory_id=fid)
    assert task in msg['body'] and msg['to_member_id'] == supervisor
    assert json.loads(escalation['data_json'])['message_id'] == msg['id']
    observe(other)
    for _ in range(10):
        dispatch_ready(service)
    assert events(service, 'scheduler.blocker_review') == [wake]
    observe(task)
    dispatch_ready(service)
    _, again = events(service, 'scheduler.blocker_review')
    member = {**lead, 'id': again['member_id']}
    future = (datetime.now(UTC) + timedelta(days=1)).isoformat()
    plan = {'id': task, 'on': 'external', 'reason': 'Supplier will send manifest', 'follow_up_at': future}
    service.task_block(plan, factory_id=fid, actor=member['id'])
    scheduler._finish_item(member, 'blocker_review', str(again['id']))
    service.task_block(plan, factory_id=fid, actor=member['id'])
    dispatch_ready(service)
    assert len(events(service, 'scheduler.blocker_review')) == 2
    assert events(service, 'scheduler.blocker_escalated') == [escalation]


def test_prerequisite_owner_and_deadline_via_daemon(dispatch, tmp_path):
    cli, mcp, _, wait, _, process, start = dispatch
    source = make_repository(tmp_path / 'source')
    factory = cli('factory', 'create', 'changes', '--repo', str(source), '--worktree-root', str(tmp_path / 'trees'))
    supervisor = factory['bootstrap']['member_id']
    cli('factory', 'pause')
    dep, task = (cli('task', 'create', '--title', name)['id'] for name in ('Prerequisite', 'Await delivery'))
    plan = cli('task', 'block', task, '--on', 'task', '--reason', 'Waiting on prerequisite', '--wake-task', dep,
               '--owner', supervisor)['blocker_plan']
    revision = plan.pop('event_id')
    assert revision > 0
    assert plan == {'wake_task': dep, 'owner': supervisor, 'follow_up_at': None}
    cli('factory', 'resume')
    def review():
        return cli('events', '--type', 'scheduler.blockers_reviewed')

    wait(lambda: len(review()) == 1)
    assert not cli('events', '--type', 'scheduler.blocker_escalated')
    cli('task', 'transition', dep, '--to', 'backlog', '--note', 'No active commitment')
    event, = wait(lambda: cli('events', '--type', 'scheduler.blocker_escalated'))
    assert event['data']['tasks'] == [task] and event['data']['supervisor_id'] == supervisor
    lead = event['member_id']
    due = (datetime.now(UTC) + timedelta(seconds=5)).isoformat(timespec='milliseconds')
    result = mcp(lead, 'task.block', id=task, on='external', reason='Owner will confirm delivery',
                 owner=supervisor, follow_up_at=due)
    assert result['blocker_plan'].pop('event_id') > revision
    assert result['blocker_plan'] == {'owner': supervisor, 'follow_up_at': due, 'wake_task': None}
    wait(lambda: len(review()) == 3)
    assert len(cli('events', '--type', 'scheduler.blocker_escalated')) == 1
    wait(lambda: len(review()) == 4)
    assert len(cli('events', '--type', 'scheduler.blocker_escalated')) == 2
    process.terminate()
    process.communicate(timeout=10)
    start()
    wait(lambda: cli('member', 'show', lead)['status'] == 'idle')
    assert len(review()) == 4
    assert mcp(lead, 'task.get', id=task)['state'] == 'blocked'


def test_block_plan_rejects_foreign_targets_and_local_timestamps(factory):
    service, fid = factory
    task = service.task_create({'title': 'Blocked'}, factory_id=fid)['id']
    for fields in ({'owner': 'other'}, {'wake_task': task}, {'wake_task': 'other'}, {'follow_up_at': '2030-01-01'}):
        with pytest.raises(ServiceError):
            service.task_block({'id': task, 'on': 'task', 'reason': 'Waiting', **fields}, factory_id=fid)
    assert service.task_show({'id': task}, factory_id=fid)['state'] == 'new'


def test_resolved_pending_review_cannot_strand_a_different_blocker(factory):
    service, fid = factory
    dep = service.task_create({'title': 'First'}, factory_id=fid)['id']
    task = service.task_create({'title': 'Second', 'depends_on': [dep]}, factory_id=fid)['id']
    with pytest.raises(ServiceError, match='circular wait'):
        service.task_block({'id': dep, 'on': 'task', 'wake_task': task, 'reason': 'Circular'}, factory_id=fid)
    service.task_block({'id': dep, 'on': 'external', 'reason': 'Await delivery'}, factory_id=fid)
    dispatch_ready(service)
    service.task_transition({'id': dep, 'to': 'backlog', 'note': 'Deferred'}, factory_id=fid)
    service.task_block({'id': task, 'on': 'task', 'wake_task': dep, 'reason': 'Needs delivery'}, factory_id=fid)
    dispatch_ready(service)
    first, second = events(service, 'scheduler.blocker_review')
    assert json.loads(first['data_json'])['tasks'] == [dep]
    assert json.loads(second['data_json'])['tasks'] == [task]


def test_parked_task_does_not_wake_stopped_owner(factory):
    service, fid = factory
    owner = service.member_spawn({'role': 'implementer'}, factory_id=fid)
    member = {**owner, 'repositories': [], 'harness_kind': 'acp', 'command': 'fixture', 'instructions': 'role'}
    scheduler = Scheduler(service.db, mcp_command='unused')
    kind, eid, _ = scheduler._next(member)
    scheduler._finish_item(member, kind, eid)
    with service.db.transaction() as con:
        con.execute("UPDATE members SET session_ref='worker-session' WHERE id=?", (member['id'],))
    service.member_stop({'id': member['id']}, factory_id=fid)
    task = ready(service, fid, 'Parked work')
    service.task_claim({'id': task, 'member_id': member['id']}, factory_id=fid)
    service.task_block({'id': task, 'on': 'external', 'reason': 'Delivery'}, factory_id=fid)
    service.task_unblock({'id': task}, factory_id=fid)
    service.task_transition({'id': task, 'to': 'backlog', 'note': 'No longer prioritized'}, factory_id=fid)
    scheduler._wake_stopped(member['id'])
    assert service.member_show({'id': member['id']}, factory_id=fid)['status'] == 'stopped'
    assert scheduler._next(member) is None
    dispatch_ready(service)
    assert not events(service, 'scheduler.blocker_review') and not events(service, 'scheduler.ready_work')
    service.task_transition({'id': task, 'to': 'new'}, factory_id=fid)
    service.task_transition({'id': task, 'to': 'ready'}, factory_id=fid)
    service.task_claim({'id': task, 'member_id': member['id']}, factory_id=fid)
    kind, eid, prompt = scheduler._next(member)
    assert prompt.startswith('Xpedtr event: task.claimed.')
    scheduler._finish_item(member, kind, eid)
    assert scheduler._next(member) is None


def test_partial_deferral_reaches_supervisor_for_scoped_triage(factory):
    service, fid = factory
    supervisor = service.member_spawn({'role': 'supervisor'}, factory_id=fid)
    member = {**supervisor, 'repositories': [], 'harness_kind': 'acp', 'command': 'fixture', 'instructions': 'role'}
    scheduler = Scheduler(service.db, mcp_command='unused')
    kind, eid, _ = scheduler._next(member)
    scheduler._finish_item(member, kind, eid)
    task = service.task_create({'title': 'Validate fixture and hardware'}, factory_id=fid)['id']
    ask = service.user_ask({'task_id': task, 'summary': 'Which validation?', 'why': 'Choose scope'},
                           factory_id=fid, member_id=member['id'])
    answer = 'Run the fixture; defer only hardware validation.'
    service.inbox_answer({'id': ask['id'], 'answer': answer}, factory_id=fid)
    kind, _, prompt = scheduler._next(member)
    assert kind == 'message' and answer in prompt and 'If only part was deferred' in prompt
    assert 'parked in Backlog' not in prompt
    assert service.task_show({'id': task}, factory_id=fid)['state'] == 'new'


def test_linked_open_question_does_not_consume_a_lead_turn(factory):
    service, fid = factory
    task = service.task_create({'title': 'Human choice'}, factory_id=fid)['id']
    service.task_block({'id': task, 'on': 'user', 'reason': 'Choose direction'}, factory_id=fid)
    dispatch_ready(service)
    assert service.member_list({}, factory_id=fid) == []
    service.member_spawn({'role': 'team-lead'}, factory_id=fid)
    dispatch_ready(service)
    assert not events(service, 'scheduler.blocker_review')


def test_targeted_resume_precedes_new_background_lead_at_capacity(dispatch, tmp_path):
    cli, _, prompts, wait, _, _, _ = dispatch
    source = make_repository(tmp_path / 'source')
    factory = cli('factory', 'create', 'targeted-first', '--repo', str(source),
                  '--worktree-root', str(tmp_path / 'trees'), '--concurrency-cap', '1')
    member = factory['bootstrap']['member_id']
    wait(lambda: cli('member', 'show', member)['status'] == 'idle')
    cli('factory', 'pause')
    cli('member', 'stop', member, '--yes')
    task = cli('task', 'create', '--title', 'External wait')['id']
    cli('task', 'block', task, '--on', 'external', '--reason', 'Pending delivery')
    msg = cli('message', 'send', '--to', member, '--body', 'Direct work first')
    cli('factory', 'resume')
    wait(lambda: any(msg['id'] in p and 'Direct work first' in p for p in prompts()))
    assert [m['id'] for m in cli('member', 'list')] == [member]
    assert not cli('events', '--type', 'scheduler.blocker_review')
