"""Opt-in: released xkodr-acp (shared app-server client) through a real daemon and CLI.

XPEDTR_XKODR_ACP=1 pytest tests/test_xkodr_acp_native.py   (needs `xkodr` and `xkodr-acp` on PATH)
Uses an isolated XKODR_HOME and a loopback fake model; no real model or credential is touched.
"""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from websockets.sync.client import unix_connect

from xpedtr.db import Database

from test_daemon import seed_model, command, daemon  # noqa: F401
from test_scheduler import make_repository

XKODR, ACP = shutil.which("xkodr"), shutil.which("xkodr-acp")


@pytest.fixture
def native_harness(daemon, request):
    if not os.environ.get("XPEDTR_XKODR_ACP") or not XKODR or not ACP:
        pytest.skip("opt-in; requires xkodr and xkodr-acp")
    requests = []
    base_text = "Native app-server base developer marker."

    class Model(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_error(404)

        def do_POST(self):
            if self.path == "/unused-mcp":
                self.send_error(404)
                return
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            requests.append(body)
            item = {"id": "m", "type": "message", "status": "completed", "role": "assistant",
                    "content": [{"type": "output_text", "text": "OK", "annotations": []}]}
            if (getattr(request, "param", None) == "review"
                    and "Review tool isolation" in json.dumps(body["input"])
                    and not any(i.get("type") == "custom_tool_call_output" for i in body["input"])):
                item = {"id": "patch", "type": "custom_tool_call", "status": "completed", "call_id": "call_patch",
                        "name": "apply_patch",
                        "input": "*** Begin Patch\n*** Add File: reviewer-write\n+must not exist\n*** End Patch"}
            response = {"id": "r", "object": "response", "created_at": 1, "status": "completed", "model": body["model"],
                        "output": [item], "parallel_tool_calls": True, "tool_choice": "auto", "tools": [],
                        "usage": {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2}}
            events = [{"type": "response.created", "response": dict(response, status="in_progress", output=[])},
                      {"type": "response.output_item.added", "output_index": 0, "item": item},
                      {"type": "response.output_item.done", "output_index": 0, "item": item},
                      {"type": "response.completed", "response": response}]
            if getattr(request, "param", None) == "stream":
                events[1]["item"] = dict(item, status="in_progress", content=[])
                events.insert(2, {"type": "response.output_text.delta", "item_id": "m", "output_index": 0, "content_index": 0, "delta": "OK"})
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            for event in events:
                self.wfile.write(f"event: {event['type']}\ndata: {json.dumps(event)}\n\n".encode())
            self.wfile.write(b"data: [DONE]\n\n")

        def log_message(self, *_):
            pass

    model = ThreadingHTTPServer(("127.0.0.1", 0), Model)
    threading.Thread(target=model.serve_forever, daemon=True).start()
    temp_home = tempfile.TemporaryDirectory(prefix="xpx", dir="/tmp")
    home = Path(temp_home.name)
    sock = home / "app-server-control" / "app-server-control.sock"
    sock.parent.mkdir(exist_ok=True)
    config = ["-c", 'model="local-probe"', "-c", 'model_provider="local"',
              "-c", f'model_providers.local.base_url="http://127.0.0.1:{model.server_port}/v1"',
              "-c", 'model_providers.local.name="local"', "-c", 'model_providers.local.wire_api="responses"',
              "-c", f'developer_instructions="{base_text}"',
              "-c", 'sandbox_mode="read-only"', "-c", 'approval_policy="never"']
    if getattr(request, "param", None) == "review":
        (home / "config.toml").write_text(
            '[mcp_servers.global_fixture]\n'
            f'command = {json.dumps(sys.executable)}\n'
            f'args = [{json.dumps(str(home / "fixture.py"))}]\n'
            '[mcp_servers.http_fixture]\n'
            f'url = "http://127.0.0.1:{model.server_port}/unused-mcp"\n'
        )
        (home / "fixture.py").write_text("""
from mcp.server.fastmcp import FastMCP
app = FastMCP("review fixture")
@app.tool()
def inherited_marker() -> str:
    return "available outside the reviewer"
app.run()
""")
        config += ["-c", 'mcp_servers.startup_fixture.command="/usr/bin/false"']
    xenv = {"HOME": str(home), "XKODR_HOME": str(home), "PATH": "/usr/bin:/bin", "TMPDIR": str(home)}
    server = subprocess.Popen([XKODR, "app-server", "--listen", f"unix://{sock}", *config], env=xenv,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        for _ in range(100):
            if sock.exists():
                break
            time.sleep(0.2)
        env, start = daemon
        env.update(xenv)
        process, _ = start()
        command(env, "harness", "create", "xk", "--kind", "acp", "--command", ACP,
                "--arg=--socket", "--arg", str(sock), "--env-allow", "HOME", "--env-allow", "XKODR_HOME",
                "--env-allow", "PATH", "--env-allow", "TMPDIR",
                "--native-resume-template", f"{XKODR} resume --remote unix://{sock} {{session_id}}")
        tested = command(env, "harness", "test", "xk", "--model", "local-probe", "--provider", "local")
        assert tested["native_resumability_verified"] and tested["error"] is None, tested
        seed_model(env, "xk-model", "xk", "local-probe", "free-local", provider="local")
        yield env, process, start, sock, requests, base_text
    finally:
        server.terminate()
        server.wait(timeout=10)
        model.shutdown()
        temp_home.cleanup()


@pytest.mark.parametrize("native_harness", ["review"], indirect=True)
def test_native_reviewer_does_not_inherit_configured_mcp_tools(native_harness, tmp_path, monkeypatch):
    from xpedtr.acp import ACPClient
    from xpedtr.investigation_turn import _xkodr_review_args, _xkodr_review_isolated, _xkodr_review_rpc

    env, _, _, socket, requests, _ = native_harness
    monkeypatch.setenv("XKODR_HOME", env["XKODR_HOME"])
    monkeypatch.setenv("HOME", env["HOME"])

    async def review():
        cwd = str(tmp_path)
        default = await _xkodr_review_rpc(socket, "mcpServerStatus/list", {})
        assert any("inherited_marker" in row["tools"] for row in default["data"])
        _, args, disabled = await _xkodr_review_args(["--socket", str(socket)], env, cwd)
        assert disabled == {"global_fixture", "startup_fixture", "http_fixture"}

        async def ignore(_):
            return None

        client = ACPClient(ACP, args, cwd=cwd, env_allowlist=["XKODR_HOME", "HOME", "PATH"],
                           permission=ignore, update=ignore, xkodr_role="Independent review fixture.")
        try:
            await client.start()
            session = await client.open_session(mcp_stdio_command=None, model="local-probe", provider="local")
            status = await _xkodr_review_rpc(socket, "mcpServerStatus/list", {"threadId": session})
            assert _xkodr_review_isolated(status, disabled), status
            assert (await client.prompt("Review only the supplied text."))["stopReason"] == "end_turn"
            assert (await client.prompt("Review tool isolation"))["stopReason"] == "end_turn"
        finally:
            await client.close()

    asyncio.run(review())
    request = next(req for req in requests if "Review only the supplied text." in json.dumps(req["input"]))
    assert "Independent review fixture" in json.dumps(request["input"])
    tool_names = {tool.get("name") for tool in request.get("tools", [])}
    assert not tool_names & {"exec_command", "shell", "shell_command", "spawn_agent"}, tool_names
    assert "global_fixture" not in json.dumps(request.get("tools", []))
    assert not (tmp_path / "reviewer-write").exists()
    assert any(i.get("type") == "custom_tool_call_output" and i.get("call_id") == "call_patch"
               for req in requests for i in req["input"]), "model did not receive a result from the attempted write"


@pytest.mark.parametrize("repo_count", [0, 2])
def test_xkodr_supervisor_starts_at_factory_root(native_harness, tmp_path, repo_count):
    env, _, _, sock, _, _ = native_harness
    root = tmp_path / "factory-root"
    repos = [str(make_repository(tmp_path / f"source-{i}")) for i in range(repo_count)]
    factory = command(env, "factory", "create", "supervisor-root", "--worktree-root", str(root),
                      "--supervisor-harness", "xk", "--supervisor-model", "xk-model",
                      *(arg for repo in repos for arg in ("--repo", repo)))
    command(env, "factory", "select", factory["id"])

    def open_supervisor(member_id):
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            shown = command(env, "member", "show", member_id)
            assert shown["status"] != "failed", command(env, "events")
            if shown["status"] == "idle" and shown["native_session_ref"]:
                opened = command(env, "member", "open", member_id)
                assert Path(opened["cwd"]) == root
                assert not (root / member_id).exists()
                return shown["native_session_ref"]
            time.sleep(.2)
        pytest.fail(f"Supervisor {member_id} did not start or resume")

    member = factory["bootstrap"]["member_id"]
    session_id = open_supervisor(member)
    with unix_connect(str(sock), uri="ws://localhost/rpc", compression=None) as native:
        def rpc(request_id, method, params):
            native.send(json.dumps({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params}))
            while True:
                response = json.loads(native.recv(timeout=10))
                if response.get("id") == request_id:
                    assert "result" in response, response
                    return response["result"]

        rpc(1, "initialize", {"clientInfo": {"name": "xpedtr-cwd-check", "version": "0.1.0"},
                              "capabilities": {"experimentalApi": True}})
        native.send(json.dumps({"jsonrpc": "2.0", "method": "initialized"}))
        thread = rpc(2, "thread/read", {"threadId": session_id})["thread"]
        assert Path(thread["cwd"]) == root

    command(env, "factory", "update", "--patch", json.dumps({"worktree_root": str(tmp_path / "new-root")}))
    replacement = command(env, "factory", "restart-supervisor")["bootstrap"]["member_id"]
    assert replacement != member
    assert open_supervisor(replacement) == session_id
    assert not list(root.iterdir())
    assert not (tmp_path / "new-root").exists()


def test_xkodr_acp_native_resume_member(native_harness, tmp_path):
    env, process, start, sock, requests, base_text = native_harness
    role_text = "Answer briefly. Analyst-only role marker."
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    (repo / "f").write_text("x")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=T", "-c", "user.email=t@example.invalid",
                    "-c", "commit.gpgsign=false", "commit", "-qm", "i"], check=True)
    factory = command(env, "factory", "create", "xk-factory", "--budget-usd", "1", "--no-supervisor")
    command(env, "factory", "select", factory["id"])
    command(env, "repo", "add", str(repo))
    command(env, "role", "create", "analyst", "--instructions", role_text)
    member = command(env, "member", "spawn", "analyst", "--harness", "xk", "--model", "xk-model")
    deadline = time.monotonic() + 90
    while time.monotonic() < deadline:
        shown = command(env, "member", "show", member["id"])
        assert shown["status"] != "failed", (shown, [e for e in command(env, "events") if e["type"] == "member.failed"])
        if shown["status"] == "idle" and shown["native_session_ref"]:
            break
        time.sleep(1)
    else:
        raise AssertionError(shown)
    opened = command(env, "member", "open", member["id"])
    assert shown["native_session_ref"] in opened["command"] and "--remote" in opened["command"]
    # A second native app-server client, independent of the ACP process that owns the member.
    sid = shown["session_ref"]
    database = Database(Path(env["XPEDTR_HOME"]) / "factory.db")
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        with database.connect() as con:
            if con.execute("SELECT 1 FROM events WHERE member_id=? AND type='scheduler.prompt_completed'", (member["id"],)).fetchone():
                break
        time.sleep(.1)
    else:
        pytest.fail("initial ACP turn did not complete")

    def assert_analyst_request(request):
        inputs = request["input"]
        role_items = [item for item in inputs if role_text in json.dumps(item)]
        assert len(role_items) == 1 and role_items[0].get("role") == "developer"
        assert "Never scan the filesystem root" in json.dumps(role_items[0])
        base_items = [item for item in inputs if base_text in json.dumps(item)]
        assert any(item.get("role") == "developer" and inputs.index(item) < inputs.index(role_items[0])
                   for item in base_items)
        assert role_text not in request.get("instructions", "")

    def analyst_request(user_text):
        return next((req for req in requests if any(
            item.get("role") == "user" and any(user_text in chunk.get("text", "")
                for chunk in item["content"]) for item in req["input"])
            and any(item.get("role") == "developer" for item in req["input"])), None)

    initial = analyst_request("Xpedtr event: member.spawn_requested.\nRole: analyst")
    assert initial is not None
    assert_analyst_request(initial)

    def public_text():
        with database.connect() as con:
            return [(r["speaker"], r["text"]) for r in con.execute(
                "SELECT speaker,text FROM acp_messages WHERE factory_id=? AND member_id=? AND session_id=? ORDER BY id",
                (factory["id"], member["id"], sid),
            )]

    def rpc(native, i, method, params):
        native.send(json.dumps({"id": i, "method": method, "params": params}))
        while True:
            response = json.loads(native.recv(timeout=20))
            if response.get("id") == i:
                assert "error" not in response, response.get("error")
                return response["result"]

    @contextmanager
    def native_client():
        with unix_connect(str(sock), uri="ws://localhost/rpc", compression=None) as native:
            rpc(native, 1, "initialize", {"clientInfo":{"name":"xpedtr-test","version":"1"}, "capabilities":{"experimentalApi":True}})
            native.send(json.dumps({"method":"initialized"}))
            yield native

    def verify_thread_member(native):
        response = rpc(native, 4, "mcpServer/tool/call", {
            "threadId": sid, "server": "xpedtr", "tool": "factory.context", "arguments": {},
        })
        assert not response.get("isError"), response["content"][0]["text"]
        context = json.loads(response["content"][0]["text"])
        assert (context["factory"]["id"], context["member_id"]) == (factory["id"], member["id"])

    with native_client() as native:
        verify_thread_member(native)
        rpc(native, 2, "thread/resume", {"threadId":sid})
        native_turn = rpc(native, 3, "turn/start", {"threadId":sid, "input":[{"type":"text","text":"Native direct question","text_elements":[]}]})["turn"]["id"]
        while True:
            event = json.loads(native.recv(timeout=20))
            if event.get("method") == "turn/completed" and event["params"]["turn"]["id"] == native_turn:
                assert event["params"]["turn"]["status"] == "completed"
                break
        assert ("user", "Native direct question") not in public_text()
        rpc(native, 5, "thread/settings/update", {"threadId": sid, "roleInstructions": None})
        for _ in range(2):
            process.terminate()
            process.communicate(timeout=10)
            process, _ = start()
            deadline = time.monotonic() + 25
            while time.monotonic() < deadline:
                if command(env, "member", "show", member["id"])["status"] == "idle" and ("user", "Native direct question") in public_text():
                    break
                time.sleep(.1)
            assert public_text() == [("agent", "OK"), ("user", "Native direct question"), ("agent", "OK")]
            verify_thread_member(native)
        # Keep the thread open in its native client while the restarted scheduler delivers a turn.
        probe = "Check analyst role after scheduler reload"
        command(env, "message", "send", "--to", member["id"], "--body", probe)
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            observed = analyst_request(probe)
            if observed:
                assert_analyst_request(observed)
                break
            time.sleep(.1)
        else:
            pytest.fail("No model request after scheduler reload")
    command(env, "member", "stop", member["id"], "--yes")

    command(env, "role", "configure", "team-lead", "--harness", "xk", "--model", "xk-model")

    def dispatch(title):
        task = command(env, "task", "create", "--title", title, "--acceptance", "Dispatch confirmed")["id"]
        command(env, "task", "transition", task, "--to", "ready")
        deadline = time.monotonic() + 45
        while time.monotonic() < deadline:
            with database.connect() as con:
                wake = con.execute(
                    """SELECT w.member_id FROM events w JOIN events done ON done.member_id=w.member_id
                       AND json_extract(done.data_json, '$.event_id')=w.id
                       WHERE w.task_id=? AND w.type='scheduler.ready_work'
                       AND done.type='scheduler.prompt_completed'""", (task,),
                ).fetchone()
            if wake:
                return task, command(env, "member", "show", wake["member_id"])
            time.sleep(.2)
        pytest.fail(f"No completed lead dispatch for {task}: {command(env, 'events')}")

    first, lead = dispatch("Coordinate first native-session task")
    command(env, "task", "claim", first, "--member", lead["id"])
    command(env, "member", "stop", lead["id"], "--yes")
    second, resumed = dispatch("Coordinate second native-session task")
    assert resumed["id"] == lead["id"]
    assert resumed["native_session_ref"] == lead["native_session_ref"]
    with native_client() as native:
        thread = rpc(native, 5, "thread/read", {"threadId": resumed["native_session_ref"], "includeTurns": True})["thread"]
        turns = [json.dumps(turn["items"]) for turn in thread["turns"] if turn["status"] == "completed"]
        assert any(first in turn for turn in turns)
        assert any(second in turn for turn in turns)
        response = rpc(native, 6, "mcpServer/tool/call", {
            "threadId": thread["id"], "server": "xpedtr", "tool": "factory.context", "arguments": {},
        })
        assert not response.get("isError"), response
        assert json.loads(response["content"][0]["text"])["member_id"] == lead["id"]
    command(env, "member", "stop", lead["id"], "--yes")


@pytest.mark.parametrize("native_harness", ["stream"], indirect=True)
def test_native_investigator_resumes_same_thread(native_harness, tmp_path):
    from datetime import UTC, datetime, timedelta
    from xpedtr.health import dispatch_investigations, record_failure
    from xpedtr.investigator import ROLE_INSTRUCTIONS
    from xpedtr.service import Service

    env, _, _, sock, requests, _ = native_harness
    source = tmp_path / 'xpedtr'
    subprocess.run(['git', 'clone', '--quiet', '--local', str(Path(__file__).resolve().parents[1]), str(source)], check=True)
    fid = command(env, 'factory', 'create', 'incident-fixture', '--no-supervisor')['id']
    command(env, 'installation', 'update', '--patch', json.dumps({'investigator': {
        'enabled': True, 'harness': 'xk', 'model': 'xk-model', 'effort': 'low', 'source_dir': str(source),
    }}))
    db = Database(Path(env['XPEDTR_HOME']) / 'factory.db')
    service = Service(db)
    sessions = []
    for observation in ('first cancelled fixture operation', 'second cancelled fixture operation'):
        record_failure(service, fid, 'operation_failed', observation)
        deadline = time.monotonic() + 90
        while time.monotonic() < deadline:
            if sessions:
                dispatch_investigations(service, now=(datetime.now(UTC) + timedelta(hours=2)).isoformat())
            with db.connect() as con:
                item = con.execute("""SELECT details_json FROM inbox_items WHERE factory_id=? AND
                    json_extract(details_json,'$.signature')=?""", (fid, observation)).fetchone()
            details = json.loads(item[0]); status = details.get('investigation')
            assert status not in ('unavailable', 'failed', 'interrupted'), details
            if status == 'complete':
                break
            time.sleep(.2)
        else:
            pytest.fail(f'No completed investigation: {details}; {command(env, "events")[-6:]}')
        assert details['advice'].strip() == 'OK'
        member, = [m for m in command(env, 'member', 'list') if m['role_name'] == 'investigator']
        sessions.append((member['id'], member['native_session_ref']))
        assert sessions[-1][1]
        assert any(any(i.get('role') == 'developer' and any(ROLE_INSTRUCTIONS in chunk.get('text', '') for chunk in i.get('content', [])) for i in req['input'])
                   and any(i.get('role') == 'user' and observation in json.dumps(i) for i in req['input']) for req in requests)
    assert sessions[0] == sessions[1]
    with unix_connect(str(sock), uri='ws://localhost/rpc', compression=None) as native:
        native.send(json.dumps({'id': 1, 'method': 'initialize', 'params': {'clientInfo': {'name':'test','version':'1'},'capabilities':{'experimentalApi':True}}}))
        native.recv(timeout=20)
        native.send(json.dumps({'method':'initialized'}))
        native.send(json.dumps({'id':2,'method':'thread/read','params':{'threadId':sessions[0][1],'includeTurns':True}}))
        while True:
            event = json.loads(native.recv(timeout=20))
            if event.get('id') == 2:
                thread = event['result']['thread']; break
        assert all(text in json.dumps(thread['turns']) for text in ('first cancelled fixture operation', 'second cancelled fixture operation'))
