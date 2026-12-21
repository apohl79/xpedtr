"""Compare Scheduler.tla's durable state with real SQLite dispatch traces."""
from collections import Counter
from pathlib import Path
from tempfile import TemporaryDirectory

from hypothesis import example, given, settings, strategies as st

from test_assignment_queue import concurrent_ticks, implement
from test_dispatch import events, make_dispatch_factory
from xpedtr.db import Database
from xpedtr.service import Service


@settings(max_examples=30, deadline=None)
@example(['tick', 'assign', 'tick', 'reopen', 'tick', 'release', 'tick'])
@example(['assign', 'resize', 'assign', 'tick', 'release', 'tick', 'resize', 'tick'])
@given(st.lists(st.sampled_from(['tick', 'assign', 'release', 'resize', 'reopen']), max_size=12))
def test_dispatch_trace(steps):
    with TemporaryDirectory() as root:
        service, fid = make_dispatch_factory(Path(root))
        supervisor = service.member_spawn({'role': 'supervisor'}, factory_id=fid)
        tasks = [implement(service, fid, str(i)) for i in range(3)]
        cap = 1
        service.factory_update({'patch': {'concurrency_cap': cap}}, factory_id=fid)
        jobs = {}
        awake, queued = set(), set()
        wakes, queues = Counter(), Counter()
        for step in [*steps, 'tick', 'tick']:
            if step == 'assign' and len(jobs) < cap:
                task = next(t for t in tasks if t not in jobs)
                jobs[task] = service.member_spawn({'role': 'implementer', 'task': task}, factory_id=fid)['id']
                awake.discard(task)
                queued.discard(task)
            elif step == 'release' and jobs:
                task, worker = jobs.popitem()
                service.member_stop({'id': worker}, factory_id=fid)
                service.execute_member(supervisor['member_token'], 'task.assignment.release',
                                       {'id': task, 'expected_member': worker})
            elif step == 'resize' and len(jobs) <= 3 - cap:
                cap = 3 - cap
                service.factory_update({'patch': {'concurrency_cap': cap}}, factory_id=fid)
            elif step == 'reopen':
                service = Service(Database(service.db.path))
            elif step == 'tick':
                concurrent_ticks(service)
                waiting = set(tasks) - jobs.keys()
                if len(jobs) == cap:
                    queues.update(waiting - queued)
                    queued.update(waiting)
                else:
                    wakes.update(waiting - awake)
                    awake.update(waiting)
                    queued.clear()
            if len(jobs) == cap:
                awake.clear()
            assert Counter(e['task_id'] for e in events(service, 'scheduler.ready_work')) == wakes
            assert Counter(e['task_id'] for e in events(service, 'scheduler.assignment_queued')) == queues
            actual = {t['id']: t['assignee_id'] for t in service.task_list({}, factory_id=fid)}
            assert actual == {t: jobs.get(t) for t in tasks}


@settings(max_examples=12, deadline=None)
@given(st.lists(st.sampled_from(['tick', 'restart', 'pause', 'resume', 'verify']), max_size=10))
def test_coordinator_recovery_trace(steps):
    from test_recovery import fail
    from xpedtr.health import reconcile

    with TemporaryDirectory() as root:
        service, fid = make_dispatch_factory(Path(root))
        lead = service.member_spawn({'role': 'team-lead'}, factory_id=fid)['id']
        fail(service, fid, lead)
        active, resumed, verified, cleared = True, False, False, False
        for step in [*steps, 'resume', 'tick', 'verify', 'tick']:
            if step == 'restart':
                service = Service(Database(service.db.path))
            elif step in ('pause', 'resume'):
                service.execute('factory.' + step, {}, factory_id=fid)
                active = step == 'resume'
            elif step == 'tick':
                reconcile(service)
                if active:
                    resumed, cleared = True, verified
            elif active and resumed and not verified:
                with service.db.transaction() as con:
                    service._event(con, fid, 'scheduler', 'mcp.verified', member_id=lead)
                verified = True
            assert len(events(service, 'scheduler.lead_resuming')) == int(resumed)
            assert bool(service.inbox_list({}, factory_id=fid)) != cleared
