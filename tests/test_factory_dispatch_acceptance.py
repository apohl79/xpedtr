import json
import sys
import time
from pathlib import Path
from urllib.request import Request, urlopen

from test_daemon import command, daemon
from test_scheduler import FIXTURE, make_repository
from xpedtr.db import Database


def test_intake_to_worker_through_member_mcp(daemon, tmp_path):
    env, start = daemon
    log = tmp_path / 'prompts.jsonl'
    env['MOCK_ACP_PROMPT_LOG'] = str(log)
    process, runtime = start()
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
    process, runtime = start()
    wait(lambda: credential.read_bytes() != previous_token)
    for stage in ['plan', 'implement']:
        assert member_call(lead['id'], 'task.transition', id=tid, to=stage)['stage'] == stage
    worker = member_call(lead['id'], 'member.spawn', role='implementer', task=tid)
    wait(lambda: any('Role: implementer' in p and tid in p and 'The fixture passes' in p for p in prompts()))
    assert cli('task', 'show', tid)['assignee_id'] == worker['id']
    assert [m['id'] for m in cli('member', 'list') if m['role_name'] == 'team-lead'] == [lead['id']]
    wakes = [e for e in cli('events') if e['type'] == 'scheduler.ready_work']
    assert [(e['task_id'], e['member_id']) for e in wakes] == [(tid, lead['id'])]
    assert sum('scheduler.ready_work' in p and tid in p for p in prompts()) == 1
    wait(lambda: any('missing assignment handoff' in p and tid in p and worker['id'] in p for p in prompts()), timeout=45)
    wait(lambda: any(e['type'] == 'scheduler.handoff_checked' for e in cli('events')))
    process.terminate()
    process.communicate(timeout=10)
    start()
    wait(lambda: cli('member', 'show', lead['id'])['status'] == 'idle')
    assert sum('missing assignment handoff' in p for p in prompts()) == 1
    assert cli('task', 'show', tid)['stage'] == 'implement'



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
