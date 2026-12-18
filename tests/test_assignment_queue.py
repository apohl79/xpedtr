from concurrent.futures import ThreadPoolExecutor

import pytest

from test_daemon import daemon
from test_dispatch import events, factory, ready
from test_factory_dispatch_acceptance import dispatch
from test_scheduler import make_repository
from xpedtr.db import Database
from xpedtr.dispatch import dispatch_ready
from xpedtr.service import Service


def implement(service, fid, title):
    task = ready(service, fid, title)
    for stage in ('plan', 'implement'):
        service.task_transition({'id': task, 'to': stage}, factory_id=fid)
    return task


def concurrent_ticks(service):
    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(dispatch_ready, [Service(Database(service.db.path)) for _ in range(2)]))


@pytest.mark.parametrize('open_slot', ['stop', 'increase'])
def test_full_worker_stage_queues_then_wakes_once(factory, open_slot):
    service, fid = factory
    service.factory_update({'patch': {'concurrency_cap': 1}}, factory_id=fid)
    occupied = implement(service, fid, 'occupy slot')
    worker = service.member_spawn({'role': 'implementer', 'task': occupied}, factory_id=fid)
    waiting = implement(service, fid, 'wait for slot')
    concurrent_ticks(service)
    assert [row['task_id'] for row in events(service, 'scheduler.assignment_queued')] == [waiting]
    assert not events(service, 'scheduler.ready_work')
    task = service.task_show({'id': waiting}, factory_id=fid)
    assert task['state'] == 'in_progress' and not task['assignee_id'] and not task['blocked_on']
    if open_slot == 'stop':
        service.member_stop({'id': worker['id']}, factory_id=fid)
    else:
        service.factory_update({'patch': {'concurrency_cap': 2}}, factory_id=fid)
    concurrent_ticks(service)
    assert [row['task_id'] for row in events(service, 'scheduler.ready_work')] == [waiting]


def test_reopen_between_ticks_retries_prior_lead_wake_only_after_exhaustion(factory):
    service, fid = factory
    waiting = ready(service, fid, 'lead planning')
    dispatch_ready(service)
    occupied = implement(service, fid, 'occupy slot')
    worker = service.member_spawn({'role': 'implementer', 'task': occupied}, factory_id=fid)
    service.member_stop({'id': worker['id']}, factory_id=fid)
    dispatch_ready(service)
    assert [row['task_id'] for row in events(service, 'scheduler.ready_work')] == [waiting]
    service.factory_update({'patch': {'concurrency_cap': 1}}, factory_id=fid)
    worker = service.member_spawn({'role': 'implementer', 'task': implement(service, fid, 'last slot')}, factory_id=fid)
    # No dispatch tick observes the factory full.
    service.member_stop({'id': worker['id']}, factory_id=fid)
    concurrent_ticks(service)
    assert [row['task_id'] for row in events(service, 'scheduler.ready_work')] == [waiting, waiting]


def test_queued_worker_stage_reaches_lead_after_release(dispatch, tmp_path):
    cli, member_call, prompts, wait, _, _, _ = dispatch
    source = make_repository(tmp_path / 'source')
    cli('factory', 'create', 'queue', '--no-supervisor', '--repo', str(source),
        '--worktree-root', str(tmp_path / 'trees'), '--concurrency-cap', '1')

    def task(title, owner=None):
        tid = cli('task', 'create', '--title', title, '--acceptance', 'A written design')['id']
        cli('task', 'transition', tid, '--to', 'ready')
        if owner:
            assert member_call(owner, 'task.claim', id=tid)['assignee_id'] == owner
        for stage in ('plan', 'implement'):
            cli('task', 'transition', tid, '--to', stage)
        return tid

    occupied = task('First design')
    lead = wait(lambda: next((m['id'] for m in cli('member', 'list') if m['role_name'] == 'team-lead'
                              and m['status'] == 'idle'), None))
    worker = member_call(lead, 'member.spawn', role='implementer', task=occupied)['id']
    waiting = task('Second design', owner=lead)
    wait(lambda: any(e['type'] == 'scheduler.assignment_queued' and e['task_id'] == waiting for e in cli('events')))
    assert not cli('task', 'show', waiting)['blocked_on']

    def wakes():
        return [p for p in prompts() if 'unowned implement stage' in p and waiting in p]

    assert not wakes()
    cli('member', 'stop', worker, '--yes')
    wait(wakes)
    assert len(wakes()) == 1
    replacement = member_call(lead, 'member.spawn', role='implementer', task=waiting)['id']
    assert replacement != worker and cli('task', 'show', waiting)['assignee_id'] == replacement
