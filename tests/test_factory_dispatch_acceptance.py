import json
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.request import Request, urlopen

import pytest

from test_daemon import command, daemon
from test_scheduler import FIXTURE, make_repository
from xpedtr.db import Database
from xpedtr.scheduler import Scheduler


@pytest.fixture
def dispatch(daemon, tmp_path):
    env, start = daemon
    log = tmp_path / 'prompts.jsonl'
    env['MOCK_ACP_PROMPT_LOG'] = str(log)
    process, _ = start()
    home = Path(env['XPEDTR_HOME'])
    db = Database(home / 'factory.db')
    with db.transaction() as con:
        con.execute("""INSERT INTO harnesses(id, kind, command, args_json, env_allowlist_json,
            supports_json, authority_json, priority, installed, healthy, created_at, updated_at)
            VALUES ('fixture','acp',?,?,'["MOCK_ACP_PROMPT_LOG"]','{"native_resume_verified":true}',
                    '{}',0,1,1,'now','now')""", (sys.executable, json.dumps([str(FIXTURE.resolve())])))

    def cli(*args):
        return command(env, *args)

    def member_call(mid, name, **args):
        token = (home / 'mcp-tokens' / 'members' / mid).read_text()
        runtime = json.loads((home / 'daemon.json').read_text())
        req = Request(f"http://127.0.0.1:{runtime['port']}/mcp/", data=json.dumps({
            'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call', 'params': {'name': name, 'arguments': args},
        }).encode(), headers={'Content-Type': 'application/json', 'Accept': 'application/json, text/event-stream',
                              'Authorization': f'Bearer {token}'})
        with urlopen(req, timeout=5) as response:
            result = json.load(response)['result']
        assert not result.get('isError'), result
        return json.loads(result['content'][0]['text'])

    def prompts():
        return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []

    def wait(predicate, timeout=15):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if value := predicate():
                return value
            time.sleep(0.05)
        raise AssertionError(f'No expected dispatch; events: {cli("events")}')

    return cli, member_call, prompts, wait, db, process, start


def test_intake_to_worker_through_member_mcp(dispatch, tmp_path):
    cli, member_call, prompts, wait, db, process, start = dispatch
    home = db.path.parent
    source = make_repository(tmp_path / 'source')
    factory = cli('factory', 'create', 'intake', '--repo', str(source), '--worktree-root', str(tmp_path / 'trees'))
    supervisor = factory['bootstrap']['member_id']
    tid = cli('task', 'create', '--title', 'Bounded patch', '--acceptance', 'The fixture passes')['id']
    wait(lambda: any(prompt.startswith('Triage the intake backlog') for prompt in prompts()))
    assert [m['role_name'] for m in cli('member', 'list')] == ['supervisor']
    assert member_call(supervisor, 'task.transition', id=tid, to='ready')['state'] == 'ready'
    wait(lambda: any('scheduler.ready_work' in prompt and tid in prompt for prompt in prompts()))
    lead, = [m for m in cli('member', 'list') if m['role_name'] == 'team-lead']
    wait(lambda: cli('member', 'show', lead['id'])['status'] == 'idle')
    credential = home / 'mcp-tokens' / 'members' / lead['id']
    previous_token = credential.read_bytes()
    process.terminate()
    process.communicate(timeout=10)
    process, _ = start()
    wait(lambda: credential.read_bytes() != previous_token and cli('member', 'show', lead['id'])['status'] == 'idle')
    for stage in ['plan', 'implement']:
        assert member_call(lead['id'], 'task.transition', id=tid, to=stage)['stage'] == stage
    worker = member_call(lead['id'], 'member.spawn', role='implementer', task=tid)
    wait(lambda: any('Role: implementer' in p and tid in p and 'The fixture passes' in p for p in prompts()))
    assert cli('task', 'show', tid)['assignee_id'] == worker['id']
    assert [m['id'] for m in cli('member', 'list') if m['role_name'] == 'team-lead'] == [lead['id']]
    wakes = [e for e in cli('events') if e['type'] == 'scheduler.ready_work']
    assert all((e['task_id'], e['member_id']) == (tid, lead['id']) for e in wakes)
    stages = [e['data']['stage'] for e in wakes]
    assert stages.count('ready') == 1 and len(stages) == len(set(stages))
    assert sum('unowned ready stage' in p and tid in p for p in prompts()) == 1
    wait(lambda: any('missing assignment handoff' in p and tid in p and worker['id'] in p for p in prompts()), timeout=45)
    wait(lambda: any(e['type'] == 'scheduler.handoff_checked' for e in cli('events')))
    process.terminate()
    process.communicate(timeout=10)
    start()
    wait(lambda: cli('member', 'show', lead['id'])['status'] == 'idle')
    assert sum('missing assignment handoff' in p for p in prompts()) == 1
    assert cli('task', 'show', tid)['stage'] == 'implement'


def test_factory_pause_and_resume_reach_active_agents_through_cli(dispatch, tmp_path):
    cli, _, prompts, wait, _, process, _ = dispatch
    source = make_repository(tmp_path / 'source')
    factory = cli('factory', 'create', 'pause-resume', '--repo', str(source),
                  '--worktree-root', str(tmp_path / 'trees'))
    member = factory['bootstrap']['member_id']
    wait(lambda: cli('member', 'show', member)['status'] == 'idle')

    cli('factory', 'pause')
    wait(lambda: any('Xpedtr event: factory paused.' in prompt for prompt in prompts()))
    queued = cli('message', 'send', '--to', member, '--body', 'Hold until resume')
    time.sleep(0.2)
    assert next(item for item in cli('message', 'list') if item['id'] == queued['id'])['delivered_at'] is None

    cli('factory', 'resume')
    wait(lambda: any('Xpedtr event: factory resumed.' in prompt for prompt in prompts()))
    wait(lambda: next(item for item in cli('message', 'list') if item['id'] == queued['id'])['delivered_at'])
    ordered = prompts()
    pause_index = next(i for i, prompt in enumerate(ordered) if 'Xpedtr event: factory paused.' in prompt)
    resume_index = next(i for i, prompt in enumerate(ordered) if 'Xpedtr event: factory resumed.' in prompt)
    queued_index = next(i for i, prompt in enumerate(ordered) if 'Hold until resume' in prompt)
    assert pause_index < resume_index < queued_index
    process.terminate()
    process.communicate(timeout=10)


def test_unowned_stage_handoffs_through_member_mcp(dispatch, tmp_path):
    cli, member_call, prompts, wait, _, process, start = dispatch
    source = make_repository(tmp_path / 'source')
    cli('factory', 'create', 'stage-handoffs', '--no-supervisor', '--repo', str(source),
        '--worktree-root', str(tmp_path / 'trees'), '--concurrency-cap', '5')
    task = cli('task', 'create', '--title', 'Write a fixture design', '--acceptance', 'A written design only; no implementation or merge')['id']
    cli('task', 'transition', task, '--to', 'ready')
    lead = wait(lambda: next((m['id'] for m in cli('member', 'list') if m['role_name'] == 'team-lead'
                              and m['status'] == 'idle'), None))

    def transition(member, stage):
        return member_call(member, 'task.transition', id=task, to=stage)

    def spawn(role):
        worker = member_call(lead, 'member.spawn', role=role, task=task)['id']
        wait(lambda: any(f'Role: {role}\n' in p and task in p and 'task.get' in p for p in prompts()))
        assert cli('task', 'show', task)['assignee_id'] == worker
        return worker

    def wakes(stage):
        return [p for p in prompts() if p.startswith('Xpedtr event: scheduler.ready_work.')
                and f'unowned {stage} stage' in p and task in p]

    for stage in ('plan', 'implement'):
        transition(lead, stage)
    implementer = spawn('implementer')
    evidence = member_call(implementer, 'evidence.add', task=task, kind='design', ref='fixture/design-v1',
                           summary='Design-only fixture handoff')
    cli('factory', 'pause')
    assert transition(implementer, 'review')['assignee_id'] is None
    blocked = cli('task', 'create', '--title', 'Implement the design', '--acceptance', 'Reviewed',
                  '--depends-on', task)['id']
    for stage in ('ready', 'plan'):
        cli('task', 'transition', blocked, '--to', stage)
    cli('task', 'block', blocked, '--on', 'external', '--reason', 'Waiting for hardware')
    process.terminate()
    process.communicate(timeout=10)
    start()
    assert not wakes('review')
    cli('factory', 'resume')
    wait(lambda: wakes('review'))
    reviewer = spawn('reviewer')
    assert member_call(reviewer, 'task.get', id=task)['evidence'] == [evidence]
    finding = member_call(reviewer, 'finding.add', task=task, severity='major', body='Correct the fixture patch')
    member_call(reviewer, 'task.block', id=task, on='member', reason='Waiting for the corrected fixture patch')
    wait(lambda: any('Coordinate this member blocker:' in p and task in p for p in prompts()))
    assert cli('task', 'show', task)['state'] == 'blocked'
    member_call(lead, 'task.unblock', id=task)
    wait(lambda: any('task.unblocked' in p and task in p and 'not a rework handoff' in p for p in prompts()))
    assert transition(reviewer, 'implement')['assignee_id'] == implementer
    wait(lambda: any(p.startswith('Xpedtr event: task.claimed.') and task in p for p in prompts()))
    assert member_call(implementer, 'task.get', id=task)['findings'] == [finding]
    transition(implementer, 'review')
    wait(lambda: len(wakes('review')) == 2)
    assert member_call(lead, 'member.spawn', role='reviewer', task=task)['id'] == reviewer
    wait(lambda: cli('member', 'show', reviewer)['status'] == 'idle')
    assert transition(reviewer, 'verify')['assignee_id'] is None
    wait(lambda: wakes('verify'))
    verifier = spawn('verifier')
    assert transition(verifier, 'integrate')['assignee_id'] is None
    wait(lambda: wakes('integrate'))
    integrator = spawn('integrator')
    assert any('Role: integrator' in p and 'decision in note' in p and task in p for p in prompts())
    decision = member_call(lead, 'decision.record', scope='task', task=task,
                           question='What is accepted?', answer='The verified fixture design only; no execution')
    assert cli('policy', 'show')['integration'] == {'allow_merge': False, 'allow_push': False}
    completed = member_call(integrator, 'task.transition', id=task, to='done',
                            note=f"Accepted design only: {evidence['id']}, {decision['id']}")
    assert cli('task', 'show', blocked)['state'] == 'blocked'
    assert completed['state'] == 'done'
    assert (completed['reviewer_id'], completed['verifier_id']) == (reviewer, verifier)
    assert len({implementer, reviewer, verifier, integrator}) == 4
    assert [len(wakes(stage)) for stage in ('review', 'verify', 'integrate', 'done')] == [2, 1, 1, 0]
    assert not any(e['task_id'] == blocked for e in cli('events', '--type', 'scheduler.ready_work'))


def test_stale_assignment_notifies_lead_once_per_condition(dispatch, tmp_path):
    cli, member_call, prompts, wait, db, process, start = dispatch
    source = make_repository(tmp_path / 'source')
    factory = cli('factory', 'create', 'stalled', '--no-supervisor', '--repo', str(source),
                  '--worktree-root', str(tmp_path / 'trees'))['id']
    task = cli('task', 'create', '--title', 'Bounded patch', '--acceptance', 'The fixture passes')['id']
    cli('task', 'transition', task, '--to', 'ready')
    lead = wait(lambda: next((m for m in cli('member', 'list') if m['role_name'] == 'team-lead'
                              and m['status'] == 'idle'), None))['id']
    for stage in ['plan', 'implement']:
        member_call(lead, 'task.transition', id=task, to=stage)
    worker = member_call(lead, 'member.spawn', role='implementer', task=task)['id']
    wait(lambda: cli('member', 'show', worker)['status'] == 'idle')

    def send(sender, recipient, body):
        sent = member_call(sender, 'message.send', to=recipient, body=body, task=task)
        wait(lambda: any(sent['id'] in p and body in p for p in prompts()))
        wait(lambda: cli('member', 'show', recipient)['status'] == 'idle')
        return sent['id']

    def age(message, minutes):
        stamp = (datetime.now(UTC) - timedelta(minutes=minutes)).isoformat(timespec='milliseconds')
        with db.transaction() as con:
            con.execute('UPDATE messages SET created_at=? WHERE id=?', (stamp, message))

    def checkpoint_count():
        return sum(e['type'] == 'scheduler.assignment_checked' and e['member_id'] == lead for e in cli('events'))

    def next_alert():
        item = Scheduler(db, mcp_command='unused')._next({'factory_id': factory, 'role_name': 'team-lead', 'id': lead})
        return item and item[2].startswith(('Xpedtr event: overdue owner reply', 'Xpedtr event: assignment owner failed'))

    first = send(lead, worker, 'What is the status?')
    age(first, 14)
    assert not next_alert()
    with db.transaction() as con:
        con.execute("UPDATE members SET status='busy' WHERE id=?", (worker,))
    age(first, 16)
    assert not next_alert()
    with db.transaction() as con:
        con.execute("UPDATE members SET status='idle' WHERE id=?", (worker,))

    overdue = 'Xpedtr event: overdue owner reply'
    failed = 'Xpedtr event: assignment owner failed'
    wait(lambda: any(p.startswith(overdue) and task in p and worker in p for p in prompts()), timeout=65)
    wait(lambda: checkpoint_count() == 1)
    reminder = send(lead, worker, 'Following up on the same question')
    age(reminder, 16)
    process.terminate()
    process.communicate(timeout=10)
    start()
    wait(lambda: cli('member', 'show', lead)['status'] == cli('member', 'show', worker)['status'] == 'idle')
    assert not next_alert()
    send(worker, lead, 'Patch is ready')
    question = send(lead, worker, 'Where is the patch?')
    cli('factory', 'pause')
    age(question, 16)
    assert next_alert()  # A new question after the owner's reply is a new episode.
    age(question, 0)
    cli('factory', 'resume')
    send(worker, lead, 'See the worktree')
    age(question, 16)
    assert not next_alert()
    assert sum(p.startswith(overdue) for p in prompts()) == 1

    with db.transaction() as con:
        con.execute("UPDATE members SET status='failed' WHERE id=?", (worker,))
        con.execute("""INSERT INTO events(factory_id, ts, actor, type, member_id, data_json)
                       VALUES (?, ?, 'scheduler', 'member.failed', ?, '{}')""",
                    (factory, datetime.now(UTC).isoformat(), worker))
    wait(lambda: any(p.startswith(failed) and task in p and worker in p for p in prompts()), timeout=45)
    wait(lambda: checkpoint_count() == 2)
    assert not next_alert()
    assert sum(p.startswith(failed) for p in prompts()) == 1
    assert cli('task', 'show', task)['assignee_id'] == worker


def test_failed_native_resume_replaces_lead_once(daemon, tmp_path):
    env, start = daemon
    start()
    db = Database(Path(env['XPEDTR_HOME']) / 'factory.db')
    fixture = tmp_path / 'reject_load.py'
    fixture.write_text(FIXTURE.read_text().replace('    elif method in ("session/new", "session/load"):', '''    elif method == "session/load":
        send({"id": message["id"], "error": {"code": -32000, "message": "session unavailable"}})
    elif method == "session/new":''').replace('session = "mock-session"', 'session = str(os.getpid())'))
    with db.transaction() as con:
        con.execute("""INSERT INTO harnesses(id, kind, command, args_json, env_allowlist_json,
            supports_json, authority_json, priority, installed, healthy, created_at, updated_at)
            VALUES ('fixture','acp',?,?,'[]','{"native_resume_verified":true}','{}',0,1,1,'now','now')""",
                    (sys.executable, json.dumps([str(fixture)])))
    source = make_repository(tmp_path / 'source')
    command(env, 'factory', 'create', 'replacement', '--no-supervisor', '--repo', str(source),
            '--worktree-root', str(tmp_path / 'trees'))

    def dispatch(title):
        task = command(env, 'task', 'create', '--title', title, '--acceptance', 'Verify the task')['id']
        command(env, 'task', 'transition', task, '--to', 'ready')
        until = time.monotonic() + 15
        while time.monotonic() < until:
            with db.connect() as con:
                done = con.execute("""SELECT wake.member_id FROM events wake JOIN events done
                    ON json_extract(done.data_json,'$.event_id')=wake.id AND done.member_id=wake.member_id
                    WHERE wake.type='scheduler.ready_work' AND wake.task_id=? AND done.type='scheduler.prompt_completed'""",
                                   (task,)).fetchone()
            if done:
                return task, done[0]
            time.sleep(.05)
        raise AssertionError('No completed ready-work wake')

    first, original = dispatch('First batch')
    command(env, 'task', 'claim', first, '--member', original)
    command(env, 'member', 'stop', original, '--yes')
    _, replacement = dispatch('Second batch')
    members = {m['id']: m for m in command(env, 'member', 'list')}
    assert len(members) == 2 and replacement != original
    assert members[original]['status'] == 'failed'
    assert members[replacement]['session_ref'] != members[original]['session_ref']
    assert [e['member_id'] for e in command(env, 'events') if e['type'] == 'scheduler.lead_resuming'] == [original]


def test_parked_worker_releases_slot_and_resumes_original_session(dispatch, tmp_path):
    cli, member_call, prompts, wait, db, _, _ = dispatch
    source = make_repository(tmp_path / 'source')
    cli('factory', 'create', 'park-and-resume', '--repo', str(source),
        '--worktree-root', str(tmp_path / 'trees'), '--concurrency-cap', '1')
    task = cli('task', 'create', '--title', 'Park and resume', '--acceptance', 'Deliver a patch')['id']
    for stage in ['ready', 'plan', 'implement']:
        cli('task', 'transition', task, '--to', stage)
    lead = wait(lambda: next((m['id'] for m in cli('member', 'list') if m['role_name'] == 'team-lead'
                              and m['status'] == 'idle'), None))
    worker = member_call(lead, 'member.spawn', role='implementer', task=task)['id']
    show = lambda: cli('member', 'show', worker)
    wait(lambda: show()['status'] == 'idle')
    session = show()['session_ref']
    assert session
    member_call(worker, 'task.block', id=task, on='external', reason='Await fixture')
    wait(lambda: show()['status'] == 'stopped')
    assert cli('task', 'show', task)['assignee_id'] == worker
    cli('task', 'unblock', task)
    wait(lambda: any('task.unblocked' in prompt and task in prompt for prompt in prompts()))
    assert show()['session_ref'] == session
    assert [m['id'] for m in cli('member', 'list') if m['role_name'] == 'implementer'] == [worker]
    member_call(worker, 'task.block', id=task, on='external', reason='Await second fixture')
    wait(lambda: show()['status'] == 'stopped')
    with db.transaction() as con:
        con.execute("UPDATE harnesses SET healthy=0 WHERE id='fixture'")
    cli('task', 'unblock', task)
    wait(lambda: show()['status'] == 'failed')
    assert any(e['member_id'] == worker and 'resume' in e['data']['reason'] for e in cli('events', '--type', 'member.failed'))


@pytest.mark.parametrize("prolonged, restart, busy_recovery, slow_load", [
    (False, False, False, False), (True, False, False, False), (True, True, False, False),
    (False, False, True, False), pytest.param(False, False, False, True, id="slow-load"),
])
def test_failed_board_call_rechecks_session_without_replaying_work(dispatch, tmp_path, prolonged, restart, busy_recovery, slow_load):
    cli, _, prompts, wait, db, process, start = dispatch
    outage = tmp_path / 'mcp-outage'
    fixture = tmp_path / 'lost_board.py'
    source_code = FIXTURE.read_text().replace(
        '            check_board(servers[0], message["params"]["prompt"][0]["text"])',
        f'            if not Path({str(outage)!r}).exists():\n'
        '                check_board(servers[0], message["params"]["prompt"][0]["text"])',
    ).replace('        pending = message', '''        pending = message
        if pending['params']['prompt'][0]['text'].startswith('Triage the intake backlog'):
            send({'method': 'session/update', 'params': {'sessionId': session, 'update': {
                'sessionUpdate': 'tool_call_update', 'title': 'xpedtr: task.list',
            'status': 'failed', 'rawOutput': {'message': 'connection lost'}}}})''')
    if slow_load:
        assert '        params = message["params"]' in source_code
        source_code = source_code.replace('        params = message["params"]', '''        if method == "session/load":
            import time
            time.sleep(31)
        params = message["params"]''')
    if busy_recovery:
        fixture = tmp_path / 'xkodr-acp'
        refusal = tmp_path / 'busy-recovery'
        refusal.touch()
        source_code = f'#!{sys.executable}\n' + source_code.replace(
            '"agentCapabilities": {',
            '"agentCapabilities": {"_meta":{"xkodr/sessionIdentity":{"appServer":{"userAgent":"fixture/2.11.0"}}},',
        ).replace('    elif method == "session/prompt":', f'''    elif method == "session/prompt":
        if message["params"]["prompt"][0]["text"].startswith("Xpedtr event: MCP restored.") and Path({str(refusal)!r}).exists():
            Path({str(refusal)!r}).unlink()
            send({{"id": message["id"], "error": {{"code": -32000, "message":
                "the Xkodr thread has an active turn started elsewhere; wait for it to finish before prompting"}}}})
            continue''')
    fixture.write_text(source_code)
    if busy_recovery:
        fixture.chmod(0o755)
    with db.transaction() as con:
        con.execute("UPDATE harnesses SET command=?,args_json=? WHERE id='fixture'",
                    (str(fixture), json.dumps(['--socket', str(tmp_path / 'fixture.sock')])) if busy_recovery else (sys.executable, json.dumps([str(fixture)])))
    source = make_repository(tmp_path / 'source')
    factory = cli('factory', 'create', 'lost-board', '--repo', str(source), '--worktree-root', str(tmp_path / 'trees'))
    mid = factory['bootstrap']['member_id']
    wait(lambda: cli('member', 'show', mid)['status'] == 'idle')
    credential = db.path.parent / 'mcp-tokens' / 'members' / mid
    token = credential.read_bytes()
    if prolonged:
        outage.touch()
    cli('task', 'create', '--title', 'Check recovery', '--acceptance', 'No replay')
    if prolonged:
        wait(lambda: len(cli('events', '--type', 'mcp.failed')) >= 5, timeout=33)
        wait(lambda: cli('member', 'show', mid)['status'] == 'idle' or cli('member', 'show', mid)['status'] == 'failed')
        assert cli('member', 'show', mid)['status'] == 'idle'
        assert credential.read_bytes() == token
        queued = cli('message', 'send', '--to', mid, '--body', 'Hold until MCP is verified')
        with db.connect() as con:
            assert con.execute('SELECT delivered_at FROM messages WHERE id=?', (queued['id'],)).fetchone()[0] is None
        if restart:
            process.terminate()
            process.communicate(timeout=10)
            start()
            wait(lambda: len(cli('events', '--type', 'mcp.failed')) >= 6)
            assert not any('Hold until MCP is verified' in p for p in prompts())
            token = credential.read_bytes()
        outage.unlink()
    wait(lambda: any(p.startswith('Xpedtr event: MCP restored.') for p in prompts()), timeout=45)
    if prolonged:
        wait(lambda: any('Hold until MCP is verified' in p for p in prompts()))
    assert credential.read_bytes() == token
    assert sum(p.startswith('Triage the intake backlog') for p in prompts()) == 1
    assert sum(p.startswith('Xpedtr event: MCP restored.') for p in prompts()) == 1
    with db.connect() as con:
        events = [r[0] for r in con.execute("""SELECT type FROM events WHERE member_id=?
            AND type IN ('mcp.verified','mcp.failed') ORDER BY id""", (mid,))]
        assert events[0] == events[-1] == 'mcp.verified'
        assert set(events[1:-1]) == {'mcp.failed'}
        assert len(events[1:-1]) >= (6 if restart else 5 if prolonged else 1)
        assert con.execute("SELECT count(*) FROM events WHERE member_id=? AND type='mcp.reconciliation_started'", (mid,)).fetchone()[0] == (2 if busy_recovery else 1)
        assert con.execute("""SELECT count(*) FROM inbox_items WHERE json_extract(details_json,'$.incident')='mcp_failure'
                              AND json_extract(details_json,'$.member_id')=?""", (mid,)).fetchone()[0] == 1


def test_monitor_recovers_saved_lead_and_delivers_pending_handoff(dispatch, tmp_path):
    from test_recovery import fail
    from xpedtr.service import Service

    cli, _, prompts, wait, db, process, start = dispatch
    factory = cli('factory', 'create', 'recover', '--no-supervisor', '--repo', str(make_repository(tmp_path / 'repo')),
                  '--worktree-root', str(tmp_path / 'trees'))
    task = cli('task', 'create', '--title', 'First batch', '--acceptance', 'Verify the task')['id']
    cli('task', 'transition', task, '--to', 'ready')
    wait(lambda: any('scheduler.ready_work' in p for p in prompts()))
    lead, = cli('member', 'list')
    mid = lead['id']
    wait(lambda: cli('member', 'show', mid)['status'] == 'idle')
    process.terminate()
    process.communicate(timeout=10)
    service = Service(db)
    incident = fail(service, factory['id'], mid, session=lead['session_ref'])
    msg = service.message_send({'to': mid, 'body': 'fresh handoff'}, factory_id=factory['id'])
    start()

    def recovered():
        with db.connect() as con:
            return con.execute("""SELECT 1 FROM messages msg JOIN inbox_items i ON i.id=?
                JOIN members m ON m.id=msg.to_member_id WHERE msg.id=? AND msg.delivered_at IS NOT NULL
                AND i.status='withdrawn' AND m.session_ref=? AND m.id=? AND EXISTS (
                SELECT 1 FROM events WHERE member_id=m.id AND type='mcp.verified' AND id>
                (SELECT max(id) FROM events WHERE member_id=m.id AND type='member.failed'))""",
                               (incident, msg['id'], lead['session_ref'], mid)).fetchone()

    wait(recovered, timeout=35)
    assert sum('fresh handoff' in p for p in prompts()) == 1
    assert [m['id'] for m in cli('member', 'list')] == [mid]


@pytest.mark.parametrize('abrupt', [False, True])
def test_restart_does_not_repeat_unconfirmed_work(dispatch, tmp_path, abrupt):
    cli, _, prompts, wait, db, process, start = dispatch
    fixture = tmp_path / 'hang.py'
    fixture.write_text(FIXTURE.read_text().replace('        pending = message', '''        if 'unknown outcome' in message['params']['prompt'][0]['text']:
            continue
        pending = message'''))
    with db.transaction() as con:
        con.execute("UPDATE harnesses SET args_json=? WHERE id='fixture'", (json.dumps([str(fixture)]),))
    cli('factory', 'create', 'interrupt', '--no-supervisor', '--repo', str(make_repository(tmp_path / 'repo')),
        '--worktree-root', str(tmp_path / 'trees'))
    mid = cli('member', 'spawn', 'team-lead')['id']
    wait(lambda: cli('member', 'show', mid)['status'] == 'idle')
    cli('message', 'send', '--to', mid, '--body', 'unknown outcome')
    wait(lambda: any('unknown outcome' in p for p in prompts()))
    (process.kill if abrupt else process.terminate)()
    process.communicate(timeout=10)
    start()
    wait(lambda: cli('member', 'show', mid)['status'] == 'failed' or sum('unknown outcome' in p for p in prompts()) > 1)
    assert sum('unknown outcome' in p for p in prompts()) == 1
    with db.connect() as con:
        assert con.execute("SELECT json_extract(data_json,'$.safe_resume') FROM events WHERE member_id=? AND type='member.failed'", (mid,)).fetchone()[0] == 0
