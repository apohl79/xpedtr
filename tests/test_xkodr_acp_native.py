"""Opt-in: released xkodr-acp (shared app-server client) through a real daemon and CLI.

XPEDTR_XKODR_ACP=1 pytest tests/test_xkodr_acp_native.py   (needs `xkodr` and `xkodr-acp` on PATH)
Uses an isolated XKODR_HOME and a loopback fake model; no real model or credential is touched.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import threading
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from websockets.sync.client import unix_connect

from xpedtr.db import Database

from test_daemon import seed_model, command, daemon  # noqa: F401

XKODR, ACP = shutil.which("xkodr"), shutil.which("xkodr-acp")


@pytest.mark.skipif(not os.environ.get("XPEDTR_XKODR_ACP") or not XKODR or not ACP, reason="opt-in; requires xkodr and xkodr-acp")
def test_xkodr_acp_native_resume_member(daemon, tmp_path):  # noqa: F811
    requests = []
    base_text = "Native app-server base developer marker."
    role_text = "Answer briefly. Analyst-only role marker."

    class Model(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_error(404)

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            requests.append(body)
            item = {"id": "m", "type": "message", "status": "completed", "role": "assistant",
                    "content": [{"type": "output_text", "text": "OK", "annotations": []}]}
            response = {"id": "r", "object": "response", "created_at": 1, "status": "completed", "model": body["model"],
                        "output": [item], "parallel_tool_calls": True, "tool_choice": "auto", "tools": [],
                        "usage": {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2}}
            events = [{"type": "response.created", "response": dict(response, status="in_progress", output=[])},
                      {"type": "response.output_item.added", "output_index": 0, "item": item},
                      {"type": "response.output_item.done", "output_index": 0, "item": item},
                      {"type": "response.completed", "response": response}]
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
    home = Path("/tmp") / f"xpx{os.getpid()}"
    home.mkdir(exist_ok=True)
    sock = home / "app-server-control" / "app-server-control.sock"
    sock.parent.mkdir(exist_ok=True)
    config = ["-c", 'model="local-probe"', "-c", 'model_provider="local"',
              "-c", f'model_providers.local.base_url="http://127.0.0.1:{model.server_port}/v1"',
              "-c", 'model_providers.local.name="local"', "-c", 'model_providers.local.wire_api="responses"',
              "-c", f'developer_instructions="{base_text}"',
              "-c", 'sandbox_mode="read-only"', "-c", 'approval_policy="never"']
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
    finally:
        server.terminate()
        model.shutdown()
