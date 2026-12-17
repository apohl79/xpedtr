"""The browser terminal resumes a member's native session through a real daemon."""
import asyncio
import json
from urllib.request import Request, urlopen

import pytest
import websockets
from websockets.exceptions import InvalidStatus

from test_daemon import command, daemon  # noqa: F401
from xpedtr.db import Database
from pathlib import Path


def _session(env):
    ui = command(env, "ui", "--no-open")["url"]
    origin = ui.rstrip("/")
    request = Request(f"{origin}/api/session", b"",
                      {"Origin": origin, "Content-Type": "application/json"}, method="POST")
    with urlopen(request) as response:
        return origin, response.headers["Set-Cookie"].split(";", 1)[0]


def test_terminal_resumes_native_session_and_rejects_unauthenticated(daemon, tmp_path):
    env, start = daemon
    start()
    factory = command(env, "factory", "create", "term", "--no-supervisor")
    with Database(Path(env["XPEDTR_HOME"]) / "factory.db").transaction() as connection:
        connection.execute(
            """INSERT INTO harnesses(id, kind, command, args_json, env_allowlist_json, supports_json, authority_json,
               priority, installed, healthy, native_resume_template, created_at, updated_at)
               VALUES ('fx', 'acp', '/bin/true', '[]', '[]', ?, '{}', 0, 1, 1, ?, 'now', 'now')""",
            (json.dumps({"native_resume": True, "native_resume_verified": True}),
             "/bin/sh -c 'echo resumed:$1; pwd; read line; echo got:$line' sh {session_id}"),
        )
    attached = command(env, "factory", "attach", factory["id"], "--harness", "fx", "--session-id", "sess-42", "--cwd", str(tmp_path))
    launch = command(env, "--factory", factory["id"], "member", "launch", attached["id"], "--mode", "terminal")
    assert launch["mode"] == "terminal" and launch["cwd"] == str(tmp_path)
    origin, cookie = _session(env)
    host = origin.removeprefix("http://")
    url = f"ws://{host}/api/terminal/{factory['id']}/{attached['id']}"

    async def converse():
        async with websockets.connect(url, origin=origin, additional_headers={"Cookie": cookie}) as socket:
            await socket.send(json.dumps({"type": "input", "data": "hello\n"}))
            seen = b""
            async with asyncio.timeout(10):
                while b"got:hello" not in seen:
                    seen += await socket.recv()
            return seen.decode()

    output = asyncio.run(converse())
    assert "resumed:sess-42" in output and str(tmp_path.resolve()) in output.replace("\r", "")

    async def refused(**kwargs):
        with pytest.raises((InvalidStatus, websockets.exceptions.ConnectionClosed)):
            async with websockets.connect(url, **kwargs) as socket:
                await socket.recv()

    asyncio.run(refused(origin=origin))
    asyncio.run(refused(origin="http://evil.example", additional_headers={"Cookie": cookie}))


def test_resumed_claude_terminal_gets_team_tools(daemon, tmp_path):
    from xpedtr.service import Service

    env, start = daemon
    start()
    factory = command(env, "factory", "create", "tools", "--no-supervisor")
    db = Path(env["XPEDTR_HOME"]) / "factory.db"
    with Database(db).transaction() as connection:
        connection.execute(
            """INSERT INTO harnesses(id, kind, command, args_json, env_allowlist_json, supports_json, authority_json,
               priority, installed, healthy, native_resume_template, created_at, updated_at)
               VALUES ('fc', 'cli-claude', '/bin/sh', '[]', '[]', ?, '{}', 0, 1, 1, ?, 'now', 'now')""",
            (json.dumps({"native_resume": True, "native_resume_verified": True}),
             "/bin/sh -c 'printf \"%s\\n\" \"$@\"; sleep 1' sh --resume {session_id}"),
        )
    member = command(env, "factory", "attach", factory["id"], "--harness", "fc", "--session-id", "s-9", "--cwd", str(tmp_path))
    origin, cookie = _session(env)
    url = f"ws://{origin.removeprefix('http://')}/api/terminal/{factory['id']}/{member['id']}"

    async def read():
        async with websockets.connect(url, origin=origin, additional_headers={"Cookie": cookie}) as socket:
            seen = b""
            try:
                async with asyncio.timeout(8):
                    while True:
                        seen += await socket.recv()
            except Exception:
                pass
            return seen.decode()

    output = asyncio.run(read()).replace("\r", "")
    assert "--mcp-config" in output
    config = json.loads(next(line for line in output.splitlines() if line.startswith("{")))
    token = config["mcpServers"]["xpedtr"]["args"][-1]
    assert Service(Database(db)).execute_member(token, "factory.context")
