import asyncio
import json
import os
import socket
import subprocess
import sys

import httpx
import pytest
import uvicorn
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.shared.exceptions import McpError

from xpedtr.mcp_server import create_mcp
from xpedtr.mcp_stdio import _validate_endpoint


class Service:
    def __init__(self):
        self.token = "test-secret"
        self.calls = []

    def execute_member(self, token, operation, payload):
        self.calls.append(operation)
        if token != self.token:
            raise ValueError("invalid token")
        return {"operation": operation, "payload": payload}


@pytest.mark.parametrize("endpoint", [
    "http://example.com:123/mcp",
    "http://localhost:123/mcp",
    "https://127.0.0.1:123/mcp",
    "http://user:pass@127.0.0.1:123/mcp",
    "http://127.0.0.1:123/mcp?token=secret",
    "http://127.0.0.1/mcp",
])
def test_rejects_non_loopback_endpoint(endpoint):
    with pytest.raises(ValueError):
        _validate_endpoint(endpoint)


@pytest.mark.parametrize(("token_flag", "failure"), [
    ("--token-file", None),
    ("--member-token-file", "missing-token"),
    ("--member-token-file", "invalid-port"),
])
def test_subprocess_stdio_to_http_and_shutdown(tmp_path, token_flag, failure):
    async def scenario():
        service = Service()
        manager, endpoint = create_mcp(service)
        listener = socket.socket()
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        port = listener.getsockname()[1]
        next_listener = socket.socket()
        next_listener.bind(("127.0.0.1", 0))
        next_listener.listen()
        next_port = next_listener.getsockname()[1]
        observed = []

        async def watch(scope, receive, send):
            headers = dict(scope["headers"])
            if headers.get(b"authorization") == b"Bearer rotated-secret":
                observed.append((scope["server"][1], headers[b"host"]))
            await endpoint(scope, receive, send)

        server = uvicorn.Server(uvicorn.Config(watch, log_level="critical", lifespan="off"))
        async with manager.run():
            task = asyncio.create_task(server.serve(sockets=[listener, next_listener]))
            try:
                while not server.started:
                    if task.done():
                        await task
                        raise AssertionError("HTTP server did not start")
                    await asyncio.sleep(0.01)
                url = f"http://127.0.0.1:{port}/mcp"
                (tmp_path / "daemon.json").write_text(json.dumps({"port": port}))
                member_mode = token_flag == "--member-token-file"
                home = tmp_path / "other-installation" if member_mode else tmp_path
                token_file = tmp_path / "mcp-tokens" / "members" / "member-id"
                token_file.parent.mkdir(parents=True)
                token_file.write_text("test-secret")
                params = StdioServerParameters(
                    command=sys.executable,
                    args=["-m", "xpedtr.cli", "mcp-stdio", token_flag, str(token_file)],
                    env={**os.environ, "PYTHONPATH": os.path.abspath("src"), "XPEDTR_HOME": str(home)},
                )
                async with asyncio.timeout(15):
                    async with stdio_client(params) as streams:
                        async with ClientSession(*streams) as session:
                            await session.initialize()
                            assert "task.get" in {tool.name for tool in (await session.list_tools()).tools}
                            result = await session.call_tool("task.get", {"id": "one"})
                            assert not result.isError
                            assert json.loads(result.content[0].text) == {
                                "operation": "task.show", "payload": {"id": "one"}
                            }
                            service.token = "rotated-secret"
                            replacement = token_file.with_suffix(".new")
                            replacement.write_text(service.token)
                            replacement.replace(token_file)
                            (tmp_path / "daemon.json").write_text(json.dumps({"port": next_port}))
                            result = await session.call_tool("message.ack", {"id": "two"})
                            assert result.isError == (token_flag == "--token-file")
                            assert service.token not in result.content[0].text
                            if member_mode:
                                assert observed == [(next_port, f"127.0.0.1:{next_port}".encode())]
                                if failure == "missing-token":
                                    token_file.unlink()
                                else:
                                    (tmp_path / "daemon.json").write_text(json.dumps({"port": True}))
                                with pytest.raises(McpError, match="Connection closed"):
                                    await session.call_tool("message.ack", {"id": "three"})
                            assert service.calls == ["task.show", "message.ack"]
                    (tmp_path / "daemon.json").write_text(json.dumps({"port": next_port}))
                    token_file.write_text("invalid-secret")
                    async with stdio_client(params) as streams:
                        async with ClientSession(*streams) as session:
                            await session.initialize()
                            result = await session.call_tool("task.get", {"id": "one"})
                            assert result.isError
                            assert "invalid-secret" not in result.content[0].text
                async with httpx.AsyncClient() as client:
                    assert (await client.post(url)).status_code == 401
            finally:
                server.should_exit = True
                await task

    asyncio.run(scenario())


def test_unreachable_daemon_exits_without_disclosing_token():
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    port = listener.getsockname()[1]
    listener.close()
    token = "secret-must-not-be-logged"
    process = subprocess.Popen(
        [sys.executable, "-c", "import sys; from xpedtr.mcp_stdio import run; sys.exit(run(sys.argv[1], sys.argv[2]))", f"http://127.0.0.1:{port}/mcp", token],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        env={**os.environ, "PYTHONPATH": os.path.abspath("src")},
    )
    request = {
        "jsonrpc": "2.0", "id": 1, "method": "initialize",
        "params": {"protocolVersion": "2025-03-26", "capabilities": {},
                   "clientInfo": {"name": "test", "version": "1"}},
    }
    process.stdin.write((json.dumps(request) + "\n").encode())
    process.stdin.flush()
    try:
        process.wait(timeout=10)
        stderr = process.stderr.read().decode()
        assert process.returncode != 0
        assert token not in stderr
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()


@pytest.mark.parametrize('shared_thread, intermediate_path', [(True, False), (False, False), (True, True)])
def test_revoked_supervisor_bridge_reports_failed_session_owner(tmp_path, shared_thread, intermediate_path):
    from test_dispatch import make_dispatch_factory
    from test_factory_health import enable_investigator
    from xpedtr.health import dispatch_investigations

    service, _ = make_dispatch_factory(tmp_path)
    enable_investigator(service)
    factory = service.factory_create({'name': 'restart', 'worktree_root': str(tmp_path / 'trees')})
    fid, original = factory['id'], factory['bootstrap']['member_id']
    with service.db.transaction() as con:
        con.execute("UPDATE members SET session_ref='thread', status='idle' WHERE id=?", (original,))
    intermediate = service.factory_supervisor_restart({}, factory_id=fid)['bootstrap']['member_id']
    successor = service.factory_supervisor_restart({}, factory_id=fid)['bootstrap']['member_id']
    with service.db.transaction() as con:
        con.execute("UPDATE members SET status='failed', token_hash=NULL, session_ref=? WHERE id=?",
                    ('thread' if shared_thread else 'other', successor))
        service._event(con, fid, 'scheduler', 'member.started', member_id=successor,
                       data={'session_ref': 'thread' if shared_thread else 'other'})
    binding = intermediate if intermediate_path else original
    path = tmp_path / 'mcp-tokens' / 'members' / binding
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('revoked-fixture-token')

    async def scenario():
        manager, endpoint = create_mcp(service, {})
        listener = socket.socket()
        listener.bind(('127.0.0.1', 0))
        listener.listen()
        (tmp_path / 'daemon.json').write_text(json.dumps({'port': listener.getsockname()[1]}))
        server = uvicorn.Server(uvicorn.Config(endpoint, log_level='critical', lifespan='off'))
        async with manager.run():
            task = asyncio.create_task(server.serve(sockets=[listener]))
            try:
                async with asyncio.timeout(15):
                    while not server.started:
                        await asyncio.sleep(.01)
                    params = StdioServerParameters(
                        command=sys.executable,
                        args=['-m', 'xpedtr.cli', 'mcp-stdio', '--member-token-file', str(path)],
                        env={**os.environ, 'PYTHONPATH': os.path.abspath('src'), 'XPEDTR_HOME': str(tmp_path)},
                    )
                    async with stdio_client(params) as streams, ClientSession(*streams) as session:
                        await session.initialize()
                        for tool, arguments in [
                            ('decision.record', {'question': 'Choice?', 'answer': 'One', 'scope': 'factory'}),
                            ('message.send', {'to': 'user', 'body': 'Must not be delivered'}),
                        ]:
                            result = await session.call_tool(tool, arguments)
                            assert result.isError and 'invalid or revoked member token' in result.content[0].text
            finally:
                server.should_exit = True
                await task

    asyncio.run(scenario())
    owner = successor if shared_thread and not intermediate_path else binding
    dispatch_investigations(service)
    with service.db.connect() as con:
        faults = con.execute("SELECT member_id FROM events WHERE type='mcp.failed' AND factory_id=?", (fid,)).fetchall()
        assert [row[0] for row in faults] == [owner, owner]
        assert con.execute("SELECT count(*) FROM decisions WHERE factory_id=?", (fid,)).fetchone()[0] == 0
        assert con.execute("SELECT count(*) FROM messages WHERE factory_id=?", (fid,)).fetchone()[0] == 0
    alert, = service.inbox_list({}, factory_id=fid)
    assert alert['details']['member_id'] == owner
    assert alert['details']['investigation'] == 'queued'


def test_bridge_exits_when_the_client_closes_stdin():
    async def scenario():
        service = Service()
        manager, endpoint = create_mcp(service)
        listener = socket.socket()
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        server = uvicorn.Server(uvicorn.Config(endpoint, log_level="critical", lifespan="off"))
        async with manager.run():
            task = asyncio.create_task(server.serve(sockets=[listener]))
            process = None
            try:
                while not server.started:
                    await asyncio.sleep(0.01)
                process = await asyncio.create_subprocess_exec(
                    sys.executable, "-c",
                    "import sys; from xpedtr.mcp_stdio import run; sys.exit(run(sys.argv[1], sys.argv[2]))",
                    f"http://127.0.0.1:{listener.getsockname()[1]}/mcp", service.token,
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                    env={**os.environ, "PYTHONPATH": os.path.abspath("src")},
                )
                request = {
                    "jsonrpc": "2.0", "id": 1, "method": "initialize",
                    "params": {"protocolVersion": "2025-03-26", "capabilities": {},
                               "clientInfo": {"name": "test", "version": "1"}},
                }
                process.stdin.write((json.dumps(request) + "\n").encode())
                async with asyncio.timeout(15):
                    assert json.loads(await process.stdout.readline())["id"] == 1
                # No terminate: an agent harness that dies only closes the pipe.
                process.stdin.close()
                assert await asyncio.wait_for(process.wait(), 10) == 0
            finally:
                if process is not None and process.returncode is None:
                    process.kill()
                    await process.wait()
                server.should_exit = True
                await task

    asyncio.run(scenario())
