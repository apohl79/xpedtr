import json
from concurrent.futures import ThreadPoolExecutor

import pytest

from xpedtr.db import Database
from xpedtr.dispatch import dispatch_ready
from xpedtr.service import Service, ServiceError


@pytest.fixture
def factory(tmp_path):
    return make_dispatch_factory(tmp_path)


def make_dispatch_factory(tmp_path):
    service = Service(Database(tmp_path / 'factory.db'))
    service.setup()
    with service.db.transaction() as con:
        con.execute("""INSERT INTO harnesses(id, kind, command, args_json, env_allowlist_json,
            supports_json, authority_json, priority, installed, healthy, created_at, updated_at)
            VALUES ('fixture','acp','fixture','[]','[]','{"native_resume_verified":true}','{}',0,1,1,'now','now')""")
    fid = service.factory_create({'name': 'alpha', 'bootstrap_supervisor': False})['id']
    return service, fid


def ready(service, fid, title, depends_on=()):
    task = service.task_create({'title': title, 'depends_on': list(depends_on),
                                'acceptance_criteria': ['observable']}, factory_id=fid)
    service.task_transition({'id': task['id'], 'to': 'ready'}, factory_id=fid)
    return task['id']


def events(service, kind):
    with service.db.connect() as con:
        return [dict(row) for row in con.execute('SELECT * FROM events WHERE type=? ORDER BY id', (kind,))]


def test_concurrent_ticks_dispatch_once_and_do_not_claim(factory):
    service, fid = factory
    first, second = [ready(service, fid, name) for name in ('one', 'two')]
    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(dispatch_ready, [service, service]))
    dispatch_ready(Service(Database(service.db.path)))
    lead, = service.member_list({}, factory_id=fid)
    assert lead['role_name'] == 'team-lead' and not lead['spawned_by']
    assert [(e['actor'], e['member_id']) for e in events(service, 'member.spawn_requested')] == [('scheduler', lead['id'])]
    wakes = events(service, 'scheduler.ready_work')
    assert sorted(e['task_id'] for e in wakes) == sorted([first, second])
    assert all(e['actor'] == 'scheduler' and e['member_id'] == lead['id'] for e in wakes)
    assert all(not t['assignee_id'] for t in service.task_list({}, factory_id=fid))


def test_released_assignment_wakes_existing_lead_once(factory):
    service, fid = factory
    supervisor = service.member_spawn({'role': 'supervisor'}, factory_id=fid)
    task = ready(service, fid, 'released work')
    dispatch_ready(service)
    original, = events(service, 'scheduler.ready_work')
    worker = service.member_spawn({'role': 'implementer', 'task': task}, factory_id=fid)
    with service.db.transaction() as con:
        con.execute("UPDATE members SET status='failed' WHERE id=?", (worker['id'],))
    service.execute_member(supervisor['member_token'], 'task.assignment.release',
                           {'id': task, 'expected_member': worker['id']})
    dispatch_ready(service)
    dispatch_ready(service)
    assert [(e['task_id'], e['member_id']) for e in events(service, 'scheduler.ready_work')] == [
        (task, original['member_id']), (task, original['member_id']),
    ]


def test_no_dispatch_for_ineligible_work_or_inactive_factory(factory):
    service, fid = factory
    dependency = service.task_create({'title': 'dependency'}, factory_id=fid)['id']
    ready(service, fid, 'dependent', [dependency])
    waiting = ready(service, fid, 'blocked')
    service.task_block({'id': waiting, 'on': 'external', 'reason': 'waiting'}, factory_id=fid)
    asked = ready(service, fid, 'open question')
    service.user_ask({'task_id': asked, 'summary': 'Needed?', 'why': 'Need scope', 'needs': 'credentials'}, factory_id=fid)
    worker = service.member_spawn({'role': 'implementer'}, factory_id=fid)['id']
    claimed = ready(service, fid, 'claimed')
    service.task_claim({'id': claimed, 'member_id': worker}, factory_id=fid)
    dispatch_ready(service)
    assert not events(service, 'scheduler.ready_work')
    unowned = ready(service, fid, 'unowned')
    service.factory_pause({}, factory_id=fid)
    dispatch_ready(service)
    assert not events(service, 'scheduler.ready_work')
    service.factory_resume({}, factory_id=fid)
    lead = service.member_spawn({'role': 'team-lead'}, factory_id=fid)['id']
    dispatch_ready(service)
    assert [(w['task_id'], w['member_id']) for w in events(service, 'scheduler.ready_work')] == [(unowned, lead)]


def test_capacity_deferral_recovers_without_duplicate_failures(factory):
    service, fid = factory
    service.factory_update({'patch': {'concurrency_cap': 1}}, factory_id=fid)
    existing = service.member_spawn({'role': 'implementer'}, factory_id=fid)['id']
    ready(service, fid, 'waiting for capacity')
    dispatch_ready(service)
    dispatch_ready(service)
    assert len(events(service, 'scheduler.dispatch_deferred')) == 1
    assert not events(service, 'scheduler.ready_work')
    service.member_stop({'id': existing}, factory_id=fid)
    dispatch_ready(service)
    assert len(events(service, 'scheduler.ready_work')) == 1


def test_failed_launch_not_repeated_until_role_reconfigured(factory):
    service, fid = factory
    ready(service, fid, 'one')
    dispatch_ready(service)
    with service.db.transaction() as con:
        con.execute("UPDATE members SET status='failed' WHERE factory_id=?", (fid,))
    dispatch_ready(Service(Database(service.db.path)))
    assert len(service.member_list({}, factory_id=fid)) == 1
    service.role_configure({'name': 'team-lead', 'harness': 'fixture'}, factory_id=fid)
    dispatch_ready(service)
    assert len(service.member_list({}, factory_id=fid)) == 2


def test_member_spawn_with_task_enforces_assignment_attribution_and_atomicity(factory):
    service, fid = factory
    lead = service.member_spawn({'role': 'team-lead'}, factory_id=fid)
    task = ready(service, fid, 'worker task')
    request = {'role': 'implementer', 'task': task}
    worker = service.execute_member(lead['member_token'], 'member.spawn', request)
    assert worker['current_task_id'] == task
    assert service.task_show({'id': task}, factory_id=fid)['assignee_id'] == worker['id']
    assert [(e['actor'], e['member_id']) for e in events(service, 'task.claimed')] == [(lead['id'], worker['id'])]
    assert service.execute_member(lead['member_token'], 'member.spawn', request)['id'] == worker['id']
    assert len(events(service, 'task.claimed')) == 1
    assert len(service.member_list({}, factory_id=fid)) == 2
    service.role_create({'name': 'requester', 'instructions': 'Request members',
                         'permissions': ['member.spawn']}, factory_id=fid)
    limited = service.member_spawn({'role': 'requester'}, factory_id=fid)
    with pytest.raises(ServiceError, match='permission denied: task.assign'):
        service.execute_member(limited['member_token'], 'member.spawn', request)


def test_automatic_dispatch_does_not_launch_metered_models(factory):
    service, fid = factory
    with service.db.transaction() as con:
        con.execute("""INSERT INTO models(id,harness_id,provider_model,cost_class)
                       VALUES ('paid','fixture','paid','metered')""")
    service.policy_set({'key': 'budget_usd', 'value': 20}, factory_id=fid)
    service.role_configure({'name': 'team-lead', 'harness': 'fixture', 'model': 'paid'}, factory_id=fid)
    ready(service, fid, 'bounded')
    dispatch_ready(service)
    assert not service.member_list({}, factory_id=fid)
    assert 'metered' in events(service, 'scheduler.dispatch_deferred')[0]['data_json']
    service.role_configure({'name': 'team-lead', 'model': 'default'}, factory_id=fid)
    dispatch_ready(service)
    assert len(service.member_list({}, factory_id=fid)) == 1


@pytest.mark.parametrize('availability', ['blocked', 'attached'])
def test_unschedulable_lead_does_not_strand_ready_task(factory, availability):
    service, fid = factory
    task = ready(service, fid, 'bounded')
    if availability == 'blocked':
        dispatch_ready(service)
        unavailable = events(service, 'scheduler.ready_work')[0]['member_id']
        with service.db.transaction() as con:
            con.execute("UPDATE members SET status='blocked' WHERE id=?", (unavailable,))
    else:
        with service.db.transaction() as con:
            con.execute("""UPDATE harnesses SET supports_json=json_set(supports_json,'$.native_resume',1),
                           native_resume_template='fixture resume {session}' WHERE id='fixture'""")
        unavailable = service.factory_attach({'role': 'team-lead', 'harness': 'fixture',
                                              'session_id': 'external'}, factory_id=fid)['id']
    service.factory_update({'patch': {'concurrency_cap': 1}}, factory_id=fid)
    dispatch_ready(service)
    dispatch_ready(service)
    deferred, = events(service, 'scheduler.dispatch_deferred')
    assert 'concurrency cap' in deferred['data_json']
    service.factory_update({'patch': {'concurrency_cap': 2}}, factory_id=fid)
    dispatch_ready(service)
    replacement = events(service, 'scheduler.ready_work')[-1]
    assert replacement['task_id'] == task and replacement['member_id'] != unavailable
    if availability == 'blocked':
        with service.db.transaction() as con:
            con.execute("UPDATE members SET status='idle' WHERE id=?", (unavailable,))
    dispatch_ready(Service(Database(service.db.path)))
    assert events(service, 'scheduler.ready_work')[-1] == replacement
    assert len(service.member_list({}, factory_id=fid)) == 2


@pytest.mark.parametrize('change', ['retired', 'updated', 'targeted'])
def test_saved_lead_obeys_current_launch_policy_and_targeted_wakes(factory, change):
    from xpedtr.scheduler import Scheduler

    service, fid = factory
    old = service.member_spawn({'role': 'team-lead'}, factory_id=fid)['id']
    with service.db.transaction() as con:
        con.execute("UPDATE members SET session_ref='old-session' WHERE id=?", (old,))
    service.member_stop({'id': old}, factory_id=fid)
    if change == 'targeted':
        replacement = service.member_spawn({'role': 'team-lead'}, factory_id=fid)['id']
        service.message_send({'to': old, 'body': 'Follow up on your work'}, factory_id=fid)
        Scheduler(service.db, mcp_command='xpedtr')._wake_stopped(old)
        assert service.member_show({'id': old}, factory_id=fid)['status'] == 'starting'
    elif change == 'retired':
        service.role_retire({'name': 'team-lead'}, factory_id=fid)
    else:
        service.role_update({'name': 'team-lead', 'patch': {'permissions': []}}, factory_id=fid)
    ready(service, fid, 'New work')
    dispatch_ready(service)
    wakes = events(service, 'scheduler.ready_work')
    if change == 'targeted':
        assert [wake['member_id'] for wake in wakes] == [replacement]
    else:
        assert service.member_show({'id': old}, factory_id=fid)['status'] == 'stopped'
        if change == 'retired':
            assert not wakes and events(service, 'scheduler.dispatch_deferred')
        else:
            assert len(wakes) == 1 and wakes[0]['member_id'] != old


def test_custom_gate_dispatch_and_return_to_intake(factory):
    from xpedtr.scheduler import Scheduler

    service, fid = factory
    service.pipeline_set({'stages': ['new', 'ready', {'name': 'audit', 'gates': {'independent_member': True}},
                                     'done']}, factory_id=fid)
    task = ready(service, fid, 'Audit patch')
    service.task_transition({'id': task, 'to': 'audit'}, factory_id=fid)
    dispatch_ready(service)
    lead = events(service, 'scheduler.ready_work')[0]['member_id']
    reviewer = service.member_spawn({'role': 'reviewer'}, factory_id=fid)['id']
    supervisor = service.member_spawn({'role': 'supervisor'}, factory_id=fid)['id']
    scheduler = Scheduler(service.db, mcp_command='unused')
    def member(mid, role):
        return {'id': mid, 'role_name': role, 'factory_id': fid, 'repositories': [], 'harness_kind': 'acp',
                'command': 'fixture', 'instructions': '', 'permissions_json': '["task.triage"]'}
    coordinator = member(lead, 'team-lead')
    intake = member(supervisor, 'supervisor')
    for agent in (coordinator, intake):
        kind, eid, _ = scheduler._next(agent)  # Consume initial role instructions.
        scheduler._finish_item(agent, kind, eid)
    _, _, prompt = scheduler._next(coordinator)
    assert 'unowned audit stage' in prompt and 'independent_member' in prompt
    with service.db.transaction() as con:
        through = con.execute('SELECT MAX(id) FROM events').fetchone()[0]
    scheduler._finish_item(intake, 'intake', str(through))
    service.finding_add({'task_id': task, 'severity': 'major', 'body': 'Needs scope'}, factory_id=fid, member_id=reviewer)
    service.task_transition({'id': task, 'to': 'new'}, factory_id=fid, member_id=reviewer)
    def kind(agent):
        item = scheduler._next(agent)
        return item and item[0]

    def status(mid, value):
        with service.db.transaction() as con:
            con.execute('UPDATE members SET status=? WHERE id=?', (value, mid))

    # The old gate wake is no longer actionable. The runnable lead owns the returned card, not the supervisor.
    assert kind(coordinator) == 'intake' and 'Read each card with task.get' in scheduler._next(coordinator)[2]
    assert kind(intake) != 'intake'
    status(supervisor, 'busy')  # The supervisor may still be triaging this batch.
    assert kind(coordinator) is None
    status(supervisor, 'idle')
    status(lead, 'stopped')
    assert kind(intake) == 'intake' and "the user's goal" in scheduler._next(intake)[2]
    status(lead, 'busy')  # A busy lead keeps ownership and delays the batch.
    assert kind(intake) != 'intake'
    status(lead, 'idle')
    scheduler._finish_item(coordinator, 'intake', scheduler._next(coordinator)[1])
    assert kind(coordinator) is None and kind(intake) != 'intake'


@pytest.mark.parametrize('spawn_assigned', [True, False])
def test_early_assignment_only_delivers_current_work_once(factory, spawn_assigned):
    from xpedtr.scheduler import Scheduler

    service, fid = factory
    lead = service.member_spawn({'role': 'team-lead'}, factory_id=fid)
    task = ready(service, fid, 'Early assignment')
    if spawn_assigned:
        worker = service.execute_member(lead['member_token'], 'member.spawn', {'role': 'implementer', 'task': task})
    else:
        worker = service.member_spawn({'role': 'implementer'}, factory_id=fid)
        service.execute_member(lead['member_token'], 'task.claim', {'id': task, 'assignee': worker['id']})
    for stage in ('plan', 'implement'):
        service.task_transition({'id': task, 'to': stage}, factory_id=fid)
    scheduler = Scheduler(service.db, mcp_command='unused')
    member = {**worker, 'repositories': [], 'harness_kind': 'acp', 'command': 'fixture', 'instructions': 'role'}
    kind, eid, prompt = scheduler._next(member)
    assert 'Role: implementer' in prompt and task not in prompt
    scheduler._finish_item(member, kind, eid)
    kind, eid, prompt = scheduler._next(member)
    assert f'Task {task} (implement)' in prompt
    scheduler._finish_item(member, kind, eid)
    assert scheduler._next(member) is None


def test_delayed_spawn_after_stage_releases_assignee_only_gets_role(factory):
    from xpedtr.scheduler import Scheduler

    service, fid = factory
    lead = service.member_spawn({'role': 'team-lead'}, factory_id=fid)
    task = ready(service, fid, 'Early reviewer')
    worker = service.execute_member(lead['member_token'], 'member.spawn', {'role': 'reviewer', 'task': task})
    service.task_transition({'id': task, 'to': 'plan'}, factory_id=fid)
    member = {**worker, 'repositories': [], 'harness_kind': 'acp', 'command': 'fixture', 'instructions': 'role'}
    scheduler = Scheduler(service.db, mcp_command='unused')
    kind, eid, prompt = scheduler._next(member)
    assert 'Role: reviewer' in prompt and task not in prompt
    scheduler._finish_item(member, kind, eid)
    assert scheduler._next(member) is None


def test_coordinator_removes_only_named_dependencies_of_an_unassigned_ready_task(factory):
    service, fid = factory
    service.factory_update({'patch': {'concurrency_cap': 32}}, factory_id=fid)
    call, op = service.execute_member, 'task.dependencies.remove'
    lead, supervisor, worker = (service.member_spawn({'role': role}, factory_id=fid)
                                for role in ('team-lead', 'supervisor', 'implementer'))
    gate = ready(service, fid, 'real prerequisite')
    upstream = ready(service, fid, 'parent prerequisite')
    parent = ready(service, fid, 'parent', [upstream])
    chain = []
    for index in range(5):
        chain.append(service.task_create({
            'title': f'child {index}', 'parent_id': parent, 'acceptance_criteria': ['observable'],
            'depends_on': chain[-1:] + ([gate] if index == 4 else []),
        }, factory_id=fid)['id'])
        service.task_transition({'id': chain[-1], 'to': 'ready'}, factory_id=fid)
    show = lambda task: service.task_show({'id': task}, factory_id=fid)
    woken = lambda: {e['task_id'] for e in events(service, 'scheduler.ready_work')}
    edge = lambda index, **change: {'id': chain[index], 'remove': [chain[index - 1]],
                                    'expected': sorted(chain[index - 1:index] + ([gate] if index == 4 else [])), **change}
    snapshot = lambda: ([show(task) for task in (gate, upstream, parent, *chain)], len(events(service, 'task.dependencies_removed')))

    dispatch_ready(service)
    assert woken() == {gate, upstream, chain[0]}
    with pytest.raises(ServiceError, match='task dependency is not done'):
        call(lead['member_token'], 'member.spawn', {'role': 'implementer', 'task': chain[1]})

    before = snapshot()
    with pytest.raises(ServiceError, match='permission denied'):
        call(worker['member_token'], op, edge(1))
    elsewhere = service.factory_create({'name': 'elsewhere', 'bootstrap_supervisor': False})['id']
    with pytest.raises(ServiceError, match='task not found'):
        call(service.member_spawn({'role': 'team-lead'}, factory_id=elsewhere)['member_token'], op, edge(1))
    for change, error in [
        ({'expected': [chain[1]]}, 'expected dependencies do not match'),
        ({'expected': [chain[3]]}, 'expected dependencies do not match'),
        ({'expected': [chain[3], gate, upstream]}, 'expected dependencies do not match'),
        ({'remove': [upstream]}, 'only an existing dependency'),
        ({'remove': []}, 'are required'), ({'remove': [chain[3], chain[3]]}, 'are required'),
        ({'remove': 'all'}, 'are required'), ({'id': 'task_missing'}, 'task not found'),
    ]:
        with pytest.raises(ServiceError, match=error):
            call(lead['member_token'], op, edge(4, **change))
    with pytest.raises(ServiceError, match='invalid member operation fields'):
        call(lead['member_token'], op, edge(4, add=[gate]))
    intake = service.task_create({'title': 'not ready', 'depends_on': [upstream]}, factory_id=fid)['id']
    with pytest.raises(ServiceError, match='unassigned Ready task'):
        call(lead['member_token'], op, {'id': intake, 'remove': [upstream], 'expected': [upstream]})
    assert snapshot() == before and before[1] == 0 and show(intake)['depends_on'] == [upstream]

    for index in (1, 2, 3):
        result = call(lead['member_token'], op, edge(index))
        assert result['depends_on'] == [] and (result['state'], result['stage'], result['assignee_id'], result['parent_id']) == (
            'ready', 'ready', None, parent)
    with pytest.raises(ServiceError, match='expected dependencies do not match'):
        call(lead['member_token'], op, edge(1))
    assert call(supervisor['member_token'], op, edge(4))['depends_on'] == [gate]
    after = snapshot()
    strip = lambda views: [{k: v for k, v in view.items() if k != 'depends_on'} for view in views]
    assert strip(after[0]) == strip(before[0]) and show(parent)['depends_on'] == [upstream]
    audit = events(service, 'task.dependencies_removed')
    assert [(e['task_id'], e['member_id'], e['actor']) for e in audit] == [
        *[(chain[i], lead['id'], lead['id']) for i in (1, 2, 3)], (chain[4], supervisor['id'], supervisor['id'])]
    assert json.loads(audit[-1]['data_json']) == {
        'removed': [chain[3]], 'previous': sorted([chain[3], gate]), 'remaining': [gate]}

    dispatch_ready(service)
    assert woken() == {gate, upstream, *chain[:4]}
    owners = [call(lead['member_token'], 'member.spawn', {'role': 'implementer', 'task': task})['id'] for task in chain[:4]]
    assert len(set(owners)) == 4 and [show(task)['assignee_id'] for task in chain[:4]] == owners
    with pytest.raises(ServiceError, match=f'task dependency is not done: {gate}'):
        call(lead['member_token'], 'member.spawn', {'role': 'implementer', 'task': chain[4]})
    with pytest.raises(ServiceError, match=f'task dependency is not done: {upstream}'):
        call(lead['member_token'], 'member.spawn', {'role': 'implementer', 'task': parent})
    with pytest.raises(ServiceError, match='unassigned Ready task'):
        call(lead['member_token'], op, {'id': chain[1], 'remove': [chain[0]], 'expected': [chain[0]]})
