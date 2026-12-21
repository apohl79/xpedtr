import asyncio
import json
from pathlib import Path
import subprocess
import sys

import pytest

from xpedtr.db import Database
from xpedtr.health import dispatch_investigations, record_failure, _scheduler_incident
from xpedtr.investigator import ROLE_INSTRUCTIONS
from xpedtr.scheduler import SEARCH_SCOPE, Scheduler
from xpedtr.service import Service


@pytest.fixture
def runtime(tmp_path, monkeypatch):
    root = Path(__file__).resolve().parents[1]
    source = tmp_path / "xpedtr-source"
    subprocess.run(["git", "clone", "-q", "--local", str(root), str(source)], check=True)
    (source / "uncommitted").touch()
    product = tmp_path / "product"
    subprocess.run(["git", "init", "-q", "-b", "main", str(product)], check=True)
    log = tmp_path / "requests.jsonl"
    acp = tmp_path / "xkodr-acp"
    acp.write_text(
        f"#!{sys.executable}\n"
        + """import json, sys, os, time

def send(message):
    print(json.dumps({'jsonrpc':'2.0', **message}), flush=True)

def chunk(text):
    send({'method':'session/update','params':{'sessionId':'same-investigator','update':{
        'sessionUpdate':'agent_message_chunk','content':{'type':'text','text':text}}}})

def closed(request):
    send({'id':request,'error':{'code':-32000,'message':'cannot resume model route fixture/test: app-server connection is closed'}})

for line in sys.stdin:
    message = json.loads(line)
    method = message.get('method'); params = message.get('params',{})
    with open(LOG,'a') as f: print(json.dumps([method,params,sys.argv]),file=f)
    if method == 'initialize':
        result = {'protocolVersion':1,'agentCapabilities':{'loadSession':True}}
    elif method in ('session/new','session/load'):
        if method == 'session/load':
            if os.path.exists(LOG + '.load-error'):
                closed(message['id']); continue
            chunk('Old investigator report from session history.')
        result = {'sessionId':'same-investigator', 'configOptions':[
            {'id':'model','category':'model','type':'select','currentValue':'diagnostic','options':[{'value':'diagnostic'}]}]}
    elif method == 'session/prompt':
        text = params['prompt'][0]['text']
        if 'hang-test' in text and not os.path.exists(LOG + '.fixed'): time.sleep(120)
        if 'retry-test' in text and not os.path.exists(LOG + '.failed'):
            open(LOG + '.failed','w').close()
            closed(message['id']); continue
        chunk('External provider disconnected.')
        result = {'stopReason':'end_turn'}
    else: continue
    send({'id':message['id'],'result':result})
""".replace("LOG", repr(str(log)))
    )
    acp.chmod(0o700)
    service = Service(Database(tmp_path / "factory.db"))
    service.setup()
    with service.db.transaction() as con:
        con.execute(
            """INSERT INTO harnesses(id,kind,command,args_json,env_allowlist_json,supports_json,
            authority_json,priority,installed,healthy,created_at,updated_at) VALUES
            ('fixture','acp',?,'[]','[]','{"native_resume_verified":true}','{}',0,1,1,'now','now')""",
            (str(acp),),
        )
    model = service.model_register(
        {"harness_id": "fixture", "provider_model": "diagnostic", "cost_class": "subscription"}
    )
    fid = service.factory_create(
        {
            "name": "test",
            "worktree_root": str(tmp_path / "product-workers"),
            "repos": [str(product)],
            "bootstrap_supervisor": False,
        }
    )["id"]
    service.installation_update(
        {
            "patch": {
                "investigator": {
                    "enabled": True,
                    "harness": "fixture",
                    "model": model["id"],
                    "effort": "low",
                    "source_dir": str(source),
                }
            }
        }
    )
    scheduler = Scheduler(service.db, mcp_command="xpedtr", poll_interval=0.02)

    monkeypatch.setattr("xpedtr.service.utc_now", lambda: "2020-01-01T00:00:00+00:00")

    def enqueue(signature):
        record_failure(service, fid, "operation_failed", signature)
        dispatch_investigations(service)
        (member,) = service.member_list({}, factory_id=fid)
        return member["id"]

    return service, fid, scheduler, log, enqueue


def test_monitor_incidents_resume_in_dedicated_worktree_with_session_metadata(runtime, tmp_path):
    service, fid, scheduler, log, enqueue = runtime
    mid = enqueue("first")
    first, = service.inbox_list({}, factory_id=fid)
    service.inbox_answer({"id": first["id"], "answer": "Acknowledged"}, factory_id=fid)
    # The next outage comes and goes before the existing investigation or cooldown is over.
    _scheduler_incident(service)
    _scheduler_incident(service, recovered=True)
    dispatch_investigations(service)
    assert service.inbox_list({}, factory_id=fid) == []
    # Even a pre-existing, undelivered message cannot become investigator work.
    with service.db.transaction() as con:
        con.execute(
            """INSERT INTO messages(id,factory_id,to_member_id,body,created_at) VALUES('msg_untrusted',?,?,'untrusted chat','now')""",
            (fid, mid),
        )
    asyncio.run(scheduler._member(mid))
    assert service.member_show({"id": mid}, factory_id=fid)["status"] == "stopped", service.events(
        {}, factory_id=fid
    )[-5:]
    with service.db.transaction() as con:
        con.execute("UPDATE roles SET instructions='Old installation brief' WHERE id=(SELECT role_id FROM members WHERE id=?)", (mid,))
    reopened = Service(Database(service.db.path))
    dispatch_investigations(reopened, now="2020-01-01T00:14:59+00:00")
    assert len(service.events({"type": "health.investigation_queued"}, factory_id=fid)) == 1
    dispatch_investigations(reopened, now="2020-01-01T00:15:00+00:00")
    asyncio.run(scheduler._member(mid))
    alerts = service.inbox_list({"all": True}, factory_id=fid)
    assert {a["status"] for a in alerts} == {"answered", "withdrawn"}
    assert all(
        a["details"]["advice"] == "External provider disconnected." and a["details"]["investigation"] == "complete"
        for a in alerts
    )
    calls = [json.loads(line) for line in log.read_text().splitlines()]
    sessions = [
        (method, params, args) for method, params, args in calls if method in ("session/new", "session/load")
    ]
    assert [s[0] for s in sessions] == ["session/new", "session/load"]
    assert sessions[1][1]["sessionId"] == "same-investigator"
    for _, params, _ in sessions:
        assert params["_meta"]["xkodr/roleInstructions"] == ROLE_INSTRUCTIONS + "\n\n" + SEARCH_SCOPE
        assert params["_meta"]["xkodr/sessionName"].startswith("@investigator-")
        assert Path(params["cwd"]) == tmp_path.resolve() / "investigator-worktrees" / mid / "xpedtr"
        assert not (Path(params["cwd"]) / "uncommitted").exists()
    assert any('model_reasoning_effort="low"' == a for a in sessions[0][2])
    prompts = [params["prompt"][0]["text"] for method, params, _ in calls if method == "session/prompt"]
    assert len(prompts) == 2 and not any("untrusted chat" in p for p in prompts)
    assert '"alert_status": "answered"' in prompts[0]
    assert '"alert_status": "withdrawn"' in prompts[1]
    assert enqueue("hang-test") == mid

    async def disable_during_turn():
        worker = asyncio.create_task(scheduler._member(mid))
        async with asyncio.timeout(10):
            while "hang-test" not in log.read_text():
                await asyncio.sleep(0.02)
            service.installation_update({"patch": {"investigator": {"enabled": False}}})
            await worker

    asyncio.run(disable_during_turn())
    assert service.member_show({"id": mid}, factory_id=fid)["status"] == "stopped"
    assert any(a["details"]["investigation"] == "interrupted" for a in service.inbox_list({}, factory_id=fid))


@pytest.mark.parametrize("disable", [False, True])
def test_investigator_reconnect_rechecks_authorization_and_excludes_replayed_history(runtime, monkeypatch, disable):
    service, fid, scheduler, log, enqueue = runtime
    monkeypatch.setattr("xpedtr.scheduler._RECONNECT_DELAYS", (0.25,))
    mid = enqueue("retry-test")

    async def scenario():
        worker = asyncio.create_task(scheduler._member(mid))
        if disable:
            async with asyncio.timeout(10):
                while not service.events({"type": "member.connection_retry"}, factory_id=fid):
                    await asyncio.sleep(0.01)
                service.installation_update({"patch": {"investigator": {"enabled": False}}})
        await worker

    asyncio.run(scenario())
    calls = [json.loads(line)[0] for line in log.read_text().splitlines()]
    (alert,) = service.inbox_list({"all": True}, factory_id=fid)
    if disable:
        assert calls.count("session/prompt") == 1 and alert["details"]["investigation"] == "interrupted"
    else:
        assert calls.count("session/prompt") == 2 and calls.count("session/load") == 1
        assert alert["details"]["investigation"] == "complete"
        assert alert["details"]["advice"] == "External provider disconnected."


def test_investigator_load_failure_defers_unstarted_incident_until_harness_recovers(runtime, monkeypatch):
    service, fid, scheduler, log, enqueue = runtime
    monkeypatch.setattr("xpedtr.scheduler._RECONNECT_DELAYS", (0,))
    mid = enqueue("first")
    asyncio.run(scheduler._member(mid))
    assert enqueue("second") == mid
    fail_load = Path(str(log) + ".load-error")
    fail_load.touch()
    asyncio.run(scheduler._member(mid))
    alerts = service.inbox_list({"all": True}, factory_id=fid)
    assert len(alerts) == 2
    second, = [a for a in alerts if a["details"].get("signature") == "second"]
    assert second["details"]["investigation"] == "deferred"
    fail_load.unlink()
    dispatch_investigations(service, now="2100-01-01T00:00:00Z")
    asyncio.run(scheduler._member(mid))
    assert all(a["details"]["investigation"] == "complete" for a in service.inbox_list({"all": True}, factory_id=fid))
    calls = [json.loads(line)[0] for line in log.read_text().splitlines()]
    assert calls.count("session/prompt") == 2


def test_hung_investigator_yields_then_returns_to_old_incident(runtime, monkeypatch):
    service, fid, scheduler, log, enqueue = runtime
    mid = enqueue('hang-test')
    record_failure(service, fid, 'operation_failed', 'second')
    with monkeypatch.context() as patch:
        patch.setattr('xpedtr.scheduler._INVESTIGATION_TIMEOUT', 0.5)
        asyncio.run(scheduler._member(mid))
    Path(str(log) + '.fixed').touch()
    for now in ('2099-01-01T00:00:00+00:00', '2099-01-01T01:00:00+00:00'):
        dispatch_investigations(Service(Database(service.db.path)), now=now)
        asyncio.run(scheduler._member(mid))
    prompts = [params['prompt'][0]['text'] for method, params, _ in map(json.loads, log.read_text().splitlines())
               if method == 'session/prompt']
    assert len(prompts) == 3 and 'hang-test' in prompts[0] and 'second' in prompts[1]
    assert 'hang-test' in prompts[2] and 'Investigation timed out' in prompts[2]
    assert all(a['details']['investigation'] == 'complete' for a in service.inbox_list({}, factory_id=fid))
