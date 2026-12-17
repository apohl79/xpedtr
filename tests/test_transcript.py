import asyncio
import json
import sys

from test_scheduler import eventually, make_repository
from xpedtr.db import Database
from xpedtr.scheduler import Scheduler
from xpedtr.service import Service


def test_scoped_live_and_loaded_public_transcript(tmp_path):
    agent = tmp_path / 'speaker.py'
    agent.write_text('''
import json, sys, time
def send(r): print(json.dumps({"jsonrpc": "2.0", **r}), flush=True)
def chunk(kind, text, key=None, session="same", **extra):
    update = {"sessionUpdate":kind, "content":{"type":"text","text":text, **extra}}
    if key: update["messageId"] = key
    send({"method":"session/update", "params":{"sessionId":session, "update":update}})
options = [{"id":"m", "category":"model", "type":"select", "currentValue":"m", "options":[{"value":"m"}]}]
for line in sys.stdin:
    r=json.loads(line); method=r.get("method")
    if method=="initialize":
        send({"id":r["id"],"result":{"protocolVersion":1,"agentCapabilities":{"loadSession":True}}})
    elif method in ("session/new","session/load"):
        if method=="session/load":
            chunk("user_message_chunk","Native question","q")
            chunk("user_message_chunk","No stable replay key")
            chunk("user_message_chunk","Xpedtr event: member.spawn_requested.\\nDeveloper instructions", "system")
            chunk("agent_message_chunk","Live reply", "a")
        send({"id":r["id"], "result":{"configOptions":options,"sessionId":"same"}})
    elif method=="session/prompt":
        chunk("user_message_chunk", "Xp", "echo")
        time.sleep(0.35)
        chunk("user_message_chunk", r["params"]["prompt"][0]["text"][2:], "echo")
        chunk("agent_message_chunk", "Live ", "a")
        chunk("agent_thought_chunk", "PRIVATE", "thought")
        chunk("agent_message_chunk", "PRIVATE", "internal", annotations={"audience":["assistant"]})
        chunk("agent_message_chunk", "WRONG", "x", session="other")
        chunk("agent_message_chunk", "reply", "a")
        chunk("agent_message_chunk", "No stable live key")
        send({"id":r["id"],"result":{"stopReason":"end_turn"}})
        time.sleep(0.08)
        chunk("user_message_chunk", "Outside the prompt", "side")
''')
    db = Database(tmp_path / 'x.db')
    service = Service(db)
    service.setup()
    repo = make_repository(tmp_path / 'repo')
    factory = service.factory_create({'name':'test', 'repos':[str(repo)], 'worktree_root':str(tmp_path / 'wt'), 'budget_usd':1})['id']
    with db.transaction() as con:
        con.execute("""INSERT INTO harnesses(id, kind, command, args_json, env_allowlist_json,
            supports_json, authority_json, priority, installed, healthy, created_at, updated_at)
            VALUES ('f', 'acp', ?, ?, '[]', '{"native_resume_verified":true}', '{}', 0,1,1,'t','t')""",
            (sys.executable, json.dumps([str(agent)])))
        con.execute("INSERT INTO models(id,harness_id,provider_model,cost_class) VALUES ('m','f','m','metered')")
    mid = service.member_spawn({'role':'implementer', 'harness':'f', 'model':'m'}, factory_id=factory)['id']

    def texts():
        with db.connect() as con:
            rows = con.execute('SELECT * FROM acp_messages ORDER BY id').fetchall()
        assert all((r['factory_id'], r['member_id'], r['session_id']) == (factory, mid, 'same') for r in rows)
        return [(r['speaker'], r['text']) for r in rows]

    async def scenario():
        live = [('agent', 'Live reply'), ('agent', 'No stable live key'), ('user', 'Outside the prompt')]
        for i in range(3):
            scheduler = Scheduler(db, mcp_command='xpedtr', poll_interval=.02)
            await scheduler.start()
            try:
                expected = live + ([('user', 'Native question')] if i else [])
                await eventually(lambda: service.member_show({'id':mid}, factory_id=factory)['status']=='idle' and texts()==expected)
            finally:
                await scheduler.close()
        assert texts() == expected

    asyncio.run(scenario())
