"""Opt-in: stale board tools on a loaded Xkodr thread, through a real daemon, adapter and app-server.

XPEDTR_XKODR_ACP=1 pytest tests/test_tool_refresh_native.py   (Linux; needs `xkodr` and `xkodr-acp` on PATH)
Uses an isolated XKODR_HOME with its own managed app-server and a loopback fake model.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from websockets.sync.client import unix_connect

from xpedtr.db import Database
from xpedtr.tool_refresh import CONTINUE

from test_daemon import seed_model, command, daemon  # noqa: F401

XKODR, ACP = shutil.which("xkodr"), shutil.which("xkodr-acp")
HOOK = """
import os
if os.environ.get("XPEDTR_TEST_EXTRA_TOOL"):
    import xpedtr.mcp_server as server
    server._TOOLS["test.extra"] = ("factory.context", {}, [])
if os.environ.get("XPEDTR_TEST_RELOAD_FAILS"):
    import xpedtr.scheduler
    import xpedtr.tool_refresh as refresh
    async def refused(socket):
        raise RuntimeError("test reload refused")
    refresh.reload = refused
"""


def board_tools(request):
    return [tool["name"] for space in request.get("tools", []) if space.get("name") == "xpedtr"
            for tool in space.get("tools", [])]


def user_text(request):
    return [chunk.get("text", "") for item in request["input"] if item.get("role") == "user"
            for chunk in item["content"]]


@pytest.fixture
def stale(daemon, tmp_path):
    if not os.environ.get("XPEDTR_XKODR_ACP") or not XKODR or not ACP or not Path("/proc").is_dir():
        pytest.skip("opt-in; requires Linux, xkodr and xkodr-acp")
    requests = []

    class Model(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_error(404)

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            requests.append(body)
            last = body["input"][-1]
            item = {"id": "m", "type": "message", "status": "completed", "role": "assistant",
                    "content": [{"type": "output_text", "text": "READY", "annotations": []}]}
            challenge = re.search(r'"challenge":"([0-9a-f]+)"', json.dumps(last).replace("\\", ""))
            if last.get("role") == "user" and "Xpedtr connection check only" in json.dumps(last) and challenge:
                name = next(tool for tool in board_tools(body) if tool.replace("_", ".") == "factory.context")
                item = {"id": "f", "type": "function_call", "status": "completed", "call_id": f"call_{len(requests)}",
                        "namespace": "xpedtr", "name": name,
                        "arguments": json.dumps({"challenge": challenge.group(1)})}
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
    temp_home = tempfile.TemporaryDirectory(prefix="xpr", dir="/tmp")
    home = Path(temp_home.name)
    # Xkodr's daemon manager only runs an app-server from its managed install path.
    (home / "packages/standalone").mkdir(parents=True)
    (home / "packages/standalone/current").symlink_to(Path(XKODR).resolve().parents[1])
    (home / "config.toml").write_text(
        'model = "local-probe"\nmodel_provider = "local"\nsandbox_mode = "read-only"\napproval_policy = "never"\n'
        f'[model_providers.local]\nname = "local"\nbase_url = "http://127.0.0.1:{model.server_port}/v1"\n'
        'wire_api = "responses"\n')
    hook = tmp_path / "hook"
    hook.mkdir()
    (hook / "sitecustomize.py").write_text(HOOK)
    xenv = {"HOME": str(home), "XKODR_HOME": str(home), "TMPDIR": str(home)}
    env, start = daemon
    env.update(xenv)
    env["PYTHONPATH"] = os.pathsep.join(filter(None, [str(hook), env.get("PYTHONPATH")]))

    def manage(action):
        result = subprocess.run([XKODR, "app-server", "daemon", action], env={**os.environ, **xenv},
                                capture_output=True, text=True, timeout=120)
        assert result.returncode == 0, result.stderr
        return json.loads(result.stdout.strip().splitlines()[-1])

    def app_server():
        found = []
        for entry in Path("/proc").iterdir():
            try:
                if (entry.name.isdigit() and b"app-server\0--listen" in (entry / "cmdline").read_bytes()
                        and f"XKODR_HOME={home}".encode() in (entry / "environ").read_bytes().split(b"\0")):
                    found.append(int(entry.name))
            except OSError:
                pass
        assert len(found) == 1, found
        return found[0]

    assert manage("start")["socketPath"] == str(home / "app-server-control/app-server-control.sock")
    try:
        process, _ = start()
        command(env, "harness", "create", "xkodr", "--kind", "acp", "--command", ACP,
                "--env-allow", "HOME", "--env-allow", "XKODR_HOME", "--env-allow", "PATH", "--env-allow", "TMPDIR", "--native-resume-template",
                f"{XKODR} resume --remote unix://{home}/app-server-control/app-server-control.sock {{session_id}}")
        tested = command(env, "harness", "test", "xkodr", "--model", "local-probe", "--provider", "local")
        assert tested["error"] is None, tested
        seed_model(env, "xk-model", "xkodr", "local-probe", "free-local", provider="local")
        factory = command(env, "factory", "create", "stale-tools", "--worktree-root", str(tmp_path / "root"),
                          "--supervisor-harness", "xkodr", "--supervisor-model", "xk-model")
        command(env, "factory", "select", factory["id"])
        member = factory["bootstrap"]["member_id"]
        assert member, factory
        database = Database(Path(env["XPEDTR_HOME"]) / "factory.db")

        def events(kind):
            with database.connect() as con:
                return [json.loads(row[0]) for row in con.execute(
                    "SELECT data_json FROM events WHERE member_id=? AND type=? ORDER BY id", (member, kind))]

        def settle(done, what):
            deadline = time.monotonic() + 90
            while time.monotonic() < deadline:
                shown = command(env, "member", "show", member)
                assert shown["status"] != "failed", [e for e in command(env, "events") if e["type"] == "member.failed"]
                if shown["status"] == "idle" and done():
                    return shown
                time.sleep(.2)
            pytest.fail(f"{what}: {[(e['type'], e['data']) for e in command(env, 'events')[:8]]}")

        def restart_daemon(**flags):
            nonlocal process
            process.terminate()
            process.communicate(timeout=20)
            env.update(flags)
            process, _ = start()

        session = settle(lambda: events("mcp.tools_current") and events("scheduler.prompt_completed"),
                         "first start")["session_ref"]
        assert all("test_extra" not in board_tools(request) for request in requests)
        # Like an operator's open session, a second subscriber keeps the thread loaded across daemon restarts.
        with unix_connect(str(home / "app-server-control/app-server-control.sock"), uri="ws://localhost/rpc",
                          compression=None, ping_interval=None) as native:
            for request_id, (method, params) in enumerate([
                ("initialize", {"clientInfo": {"name": "xpedtr-test", "version": "1"},
                                "capabilities": {"experimentalApi": True}}),
                ("thread/resume", {"threadId": session}),
            ]):
                native.send(json.dumps({"id": request_id, "method": method, "params": params}))
                while (response := json.loads(native.recv(timeout=20))).get("id") != request_id:
                    pass
                assert "error" not in response, response
                if not request_id:
                    native.send(json.dumps({"method": "initialized"}))
            yield env, member, session, requests, events, settle, restart_daemon, app_server
    finally:
        manage("stop")
        model.shutdown()
        temp_home.cleanup()


def continuations(requests):
    """Model requests that start a continuation turn."""
    return [request for request in requests
            if request["input"][-1].get("role") == "user" and CONTINUE in user_text(request)[-1]]


def test_resumed_thread_lists_new_tools_and_continues_once(stale):
    env, member, session, requests, events, settle, restart_daemon, app_server = stale
    server = app_server()

    restart_daemon(XPEDTR_TEST_EXTRA_TOOL="1")
    shown = settle(lambda: events("mcp.reconciliation_started"), "refresh")
    assert shown["session_ref"] == session and app_server() == server
    current = events("mcp.tools_current")
    assert len(current) == 2 and current[0]["digest"] != current[1]["digest"] and current[1]["session_ref"] == session
    assert len(continuations(requests)) == 1 and "test_extra" in board_tools(continuations(requests)[0])
    assert not [item for item in command(env, "inbox", "list", "--all") if item["kind"] == "approval"]

    # Replay: the same catalog on the same session neither reloads nor continues again.
    restart_daemon()
    settle(lambda: len(events("mcp.verified")) == 3, "replay")
    time.sleep(2)
    assert len(events("mcp.tools_current")) == 2 and len(continuations(requests)) == 1


def test_failed_refresh_restarts_only_on_one_approval(stale):
    env, member, session, requests, events, settle, restart_daemon, app_server = stale
    server = app_server()

    restart_daemon(XPEDTR_TEST_EXTRA_TOOL="1", XPEDTR_TEST_RELOAD_FAILS="1")
    settle(lambda: events("mcp.tools_refresh_failed"), "failed refresh")
    failed = events("mcp.tools_refresh_failed")[0]
    assert failed["reason"] == "test reload refused"
    approval = next(item for item in command(env, "inbox", "list") if item["id"] == failed["inbox_id"])
    assert (approval["kind"], approval["details"]["member_id"], approval["details"]["session_ref"]) == (
        "approval", member, session)
    time.sleep(2)
    assert app_server() == server and not events("harness.restart_started") and not continuations(requests)

    # A daemon restart without an answer neither restarts the app-server nor files a second request.
    restart_daemon()
    settle(lambda: len(events("mcp.tools_refresh_failed")) == 2, "second failed refresh")
    assert events("mcp.tools_refresh_failed")[1]["inbox_id"] == approval["id"] and app_server() == server

    command(env, "inbox", "approve", approval["id"])
    shown = settle(lambda: events("mcp.reconciliation_started"), "approved restart")
    assert shown["session_ref"] == session and app_server() != server
    restarted = app_server()
    assert [e["inbox_id"] for e in events("harness.restart_started")] == [approval["id"]]
    assert len(events("harness.restart_finished")) == 1 and not events("harness.restart_failed")
    assert len(continuations(requests)) == 1 and "test_extra" in board_tools(continuations(requests)[0])

    # Replay: the spent approval never restarts again and the continuation is not repeated.
    restart_daemon()
    settle(lambda: len(events("mcp.verified")) >= 4, "replay")
    time.sleep(2)
    assert app_server() == restarted and len(events("harness.restart_started")) == 1
    assert len(continuations(requests)) == 1
