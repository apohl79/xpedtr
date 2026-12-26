import asyncio
import json
import sys

import httpx
import pytest

from test_dispatch import events, factory
from test_factory_health import enable_investigator
from test_scheduler import FIXTURE, eventually, make_repository
from xpedtr import health, mcp_readiness
from xpedtr.mcp_server import create_mcp
from xpedtr.scheduler import Scheduler


def test_probe_requires_live_member_and_current_challenge(factory):
    service, fid = factory
    first, other = (service.member_spawn({'role': role}, factory_id=fid) for role in ('team-lead', 'implementer'))
    token = first['member_token']
    probe = mcp_readiness.Probe(first['id'])
    manager, endpoint = create_mcp(service, {mcp_readiness.digest(token): probe})

    async def scenario():
        async with manager.run(), httpx.AsyncClient(transport=httpx.ASGITransport(app=endpoint)) as client:
            async def call(bearer, challenge, name='factory.context'):
                response = await client.post('http://localhost/mcp/', headers={
                    'authorization': 'Bearer ' + bearer, 'accept': 'application/json, text/event-stream'},
                    json={'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call', 'params': {
                        'name': name, 'arguments': {'challenge': challenge} if challenge else {}}})
                return response.json()['result']
            await call(other['member_token'], probe.challenge)
            assert (await call(token, 'previous'))['isError']
            assert (await call(token, None, 'member.list'))['isError']
            assert not probe.confirmed
            legacy = await call(token, None)
            receipt = json.loads(legacy['content'][0]['text'])['receipt']
            assert receipt not in probe.prompt and 'tool_search with query "xpedtr factory.context"' in probe.prompt
            probe.observe('READY')
            probe.observe(receipt[:8])
            assert not probe.confirmed
            probe.observe(receipt[8:])
            assert probe.confirmed
            probe.confirmed = False
            result = await call(token, probe.challenge)
            assert probe.confirmed and json.loads(result['content'][0]['text']) == {'member_id': first['id'], 'ready': True}
            service.member_stop({'id': first['id']}, factory_id=fid)
            probe.confirmed = False
            assert (await call(token, probe.challenge))['isError'] and not probe.confirmed
    asyncio.run(scenario())


@pytest.mark.parametrize('inject_failure', [False, True])
def test_unverified_harness_never_gets_work_and_investigation_is_durable(factory, tmp_path, monkeypatch, inject_failure):
    service, fid = factory
    enable_investigator(service)
    source = make_repository(tmp_path / 'repo')
    service.repo_add({'path': str(source)}, factory_id=fid)
    fake = tmp_path / 'unavailable.py'
    fake.write_text(FIXTURE.read_text().replace('check_board(servers[0], message["params"]["prompt"][0]["text"])', 'pass'))
    with service.db.transaction() as con:
        con.execute('UPDATE harnesses SET command=?,args_json=? WHERE id=\'fixture\'', (sys.executable, json.dumps([str(fake)])))
        con.execute('UPDATE factories SET worktree_root=? WHERE id=?', (str(tmp_path / 'trees'), fid))
    member = service.member_spawn({'role': 'team-lead'}, factory_id=fid)
    monkeypatch.setattr('xpedtr.scheduler._RECONNECT_DELAYS', (0,))

    async def scenario():
        scheduler = Scheduler(service.db, service=service, mcp_command=sys.executable, probes={}, poll_interval=.02)
        async def probe_turn(*args):
            if inject_failure:
                probe, = scheduler.probes.values()
                probe.confirmed = True
                mcp_readiness.report(service, member['id'], 'Lost bridge after confirmation')
            return True
        if inject_failure:
            monkeypatch.setattr(scheduler, '_prompt', probe_turn)
        await scheduler.start()
        try:
            await eventually(lambda: events(service, 'member.failed'))
        finally:
            await scheduler.close()
    asyncio.run(scenario())
    assert len(events(service, 'mcp.failed')) == (4 if inject_failure else 2)
    assert not events(service, 'mcp.verified')
    assert not events(service, 'member.started') and not events(service, 'scheduler.prompt_completed')
    assert service.member_show({'id': member['id']}, factory_id=fid)['session_ref'] == 'mock-session'
    health.reconcile(service)
    health.dispatch_investigations(service)
    alerts = [i['details'] for i in service.inbox_list({}, factory_id=fid)]
    assert len(alerts) == 1 and alerts[0]['investigation'] == 'queued'
    assert alerts[0]['incident'] == 'mcp_failure' and alerts[0]['terminal_event']


def test_runtime_failure_survives_recovery_and_next_failure_queues_again(factory):
    service, fid = factory
    mid = service.member_spawn({'role': 'implementer'}, factory_id=fid)['id']
    enable_investigator(service)
    failure = {'sessionUpdate': 'tool_call_update', 'title': 'xpedtr: message.ack', 'status': 'failed',
               'rawOutput': {'isError': True, 'content': [{'text': 'invalid or revoked member token'}]}}
    reason = mcp_readiness.tool_failure(failure)
    assert reason and not mcp_readiness.tool_failure({**failure, 'rawOutput': {'isError': True, 'content': []}})
    first = mcp_readiness.report(service, mid, reason)
    with service.db.transaction() as con:
        assert mcp_readiness.needs_check(con, mid)
        service._event(con, fid, 'scheduler', 'mcp.verified', member_id=mid)
        assert not mcp_readiness.needs_check(con, mid)
    health.reconcile(service)
    health.dispatch_investigations(service)
    assert len(events(service, 'health.investigation_queued')) == 1
    with service.db.transaction() as con:
        con.execute("UPDATE inbox_items SET details_json=json_set(details_json,'$.investigation','running') WHERE id=?", (first,))
    second = mcp_readiness.report(service, mid, reason)
    assert second != first
    for state in ('running', 'complete'):
        with service.db.transaction() as con:
            con.execute("UPDATE inbox_items SET details_json=json_set(details_json,'$.investigation',?) WHERE id=?", (state, second))
        assert mcp_readiness.report(service, mid, reason) == second
    with service.db.transaction() as con:
        service._event(con, fid, 'scheduler', 'mcp.verified', member_id=mid)
    assert mcp_readiness.report(service, mid, reason) not in (first, second)


def test_bridge_failure_before_daemon_is_reachable(factory, tmp_path):
    from xpedtr.mcp_stdio import run

    service, fid = factory
    member = service.member_spawn({'role': 'implementer'}, factory_id=fid)
    path = tmp_path / 'mcp-tokens' / 'members' / member['id']
    path.parent.mkdir(parents=True)
    path.write_text(member['member_token'])
    assert run(None, None, path) == 1
    fault, = events(service, 'mcp.failed')
    assert fault['member_id'] == member['id'] and member['member_token'] not in str(fault)
    assert service.inbox_list({}, factory_id=fid)[0]['details']['incident'] == 'mcp_failure'


def test_saved_xkodr_thread_reloads_current_catalog_once_after_failed_probe(factory, tmp_path, monkeypatch):
    from xpedtr import tool_refresh
    from xpedtr.mcp_server import catalog_digest

    service, fid = factory
    service.repo_add({'path': str(make_repository(tmp_path / 'repo'))}, factory_id=fid)
    with service.db.transaction() as con:
        con.execute("UPDATE harnesses SET command=?,args_json=? WHERE id='fixture'",
                    (sys.executable, json.dumps([str(FIXTURE)])))
        con.execute('UPDATE factories SET worktree_root=? WHERE id=?', (str(tmp_path / 'trees'), fid))
    mid = service.member_spawn({'role': 'team-lead'}, factory_id=fid)['id']
    with service.db.transaction() as con:
        con.execute("UPDATE members SET session_ref='mock-session' WHERE id=?", (mid,))
        service._event(con, fid, 'scheduler', 'mcp.tools_current', member_id=mid,
                       data={'session_ref': 'mock-session', 'digest': catalog_digest()})
    calls = []

    async def reload(socket):
        calls.append('reload')

    monkeypatch.setattr(tool_refresh, 'is_xkodr', lambda member: True)
    monkeypatch.setattr(tool_refresh, 'reload', reload)
    monkeypatch.setattr(tool_refresh, 'control_socket', lambda args, env: ('fixture.sock', False))
    monkeypatch.setattr('xpedtr.scheduler._RECONNECT_DELAYS', (0, 0))

    async def scenario():
        scheduler = Scheduler(service.db, service=service, mcp_command=sys.executable,
                              probes={}, tool_listings={}, poll_interval=.02)

        previous = asyncio.get_running_loop().create_future()
        previous.set_result(None)
        scheduler.tool_reloads['fixture.sock'] = (asyncio.get_running_loop().time(), previous)

        async def prompt(*args, **kwargs):
            if scheduler.probes:
                calls.append('probe')
                if calls.count('probe') == 3:
                    next(iter(scheduler.probes.values())).confirmed = True
            return True

        monkeypatch.setattr(scheduler, '_prompt', prompt)
        await scheduler.start()
        try:
            await eventually(lambda: events(service, 'member.started') or events(service, 'member.failed'))
        finally:
            await scheduler.close()

    asyncio.run(scenario())
    assert calls == ['probe', 'reload', 'probe', 'probe']
    assert len(events(service, 'mcp.verified')) == 1
    assert not events(service, 'mcp.reconciliation_pending')
