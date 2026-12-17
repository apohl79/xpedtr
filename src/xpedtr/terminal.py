"""Browser terminal for resuming a member's native harness session in a PTY.

The command is never taken from the client: the daemon derives it from the member's verified
`native_resume_template`, so the socket can only start a native resume for an existing member.
"""

from __future__ import annotations

import asyncio
import contextlib
import fcntl
import json
import os
import pty
import shlex
import secrets
import signal
import sys
import struct
import termios
from pathlib import Path
from typing import Any, Callable

from starlette.websockets import WebSocket, WebSocketDisconnect

from .service import Service, ServiceError

BASE_ENV = ("PATH", "HOME", "USER", "LOGNAME", "SHELL", "LANG", "LC_ALL", "TMPDIR", "XKODR_HOME", "CODEX_HOME", "CLAUDE_CONFIG_DIR")


def _resize(fd: int, rows: int, cols: int) -> None:
    fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", max(1, min(rows, 500)), max(1, min(cols, 500)), 0, 0))


def _with_xpedtr_tools(service: Service, target: dict[str, Any], argv: list[str], mcp_env: dict[str, str]) -> list[str]:
    """Give a resumed Claude/Codex session the factory's team tools, as the scheduled runs have."""
    if target["kind"] not in ("cli-claude", "cli-codex"):
        return argv
    token = secrets.token_urlsafe(32)
    if not service.issue_terminal_token(target["member_id"], token):
        return argv
    command, args = sys.executable, ["-m", "xpedtr.cli", "mcp-stdio", "--token", token]
    if target["kind"] == "cli-claude":
        config = {"mcpServers": {"xpedtr": {"command": command, "args": args, "env": mcp_env}}}
        return [*argv, "--mcp-config", json.dumps(config)]
    table = ", ".join(f"{json.dumps(key)} = {json.dumps(value)}" for key, value in mcp_env.items())
    return [argv[0], "-c", f"mcp_servers.xpedtr.command={json.dumps(command)}", "-c", f"mcp_servers.xpedtr.args={json.dumps(args)}",
            "-c", 'mcp_servers.xpedtr.default_tools_approval_mode="approve"', "-c", f"mcp_servers.xpedtr.env={{{table}}}", *argv[1:]]


def _with_instructions(target: dict[str, Any], argv: list[str], instructions: str | None) -> list[str]:
    """Give a resumed Claude/Codex session the role instructions as developer/system instructions, as scheduled runs have."""
    if not instructions:
        return argv
    if target["kind"] == "cli-claude":
        return [*argv, "--append-system-prompt", instructions]
    if target["kind"] == "cli-codex":
        return [argv[0], "-c", f"developer_instructions={json.dumps(instructions)}", *argv[1:]]
    return argv


def terminal_endpoint(
    service: Service, host: str, authorized: Callable[[WebSocket], bool], mcp_env: dict[str, str] | None = None
) -> Callable[[WebSocket], Any]:
    async def endpoint(websocket: WebSocket) -> None:
        if websocket.headers.get("host") != host or websocket.headers.get("origin") != f"http://{host}" or not authorized(websocket):
            await websocket.close(code=4403)
            return
        try:
            target = service.member_open(
                {"id": websocket.path_params["member"]}, factory_id=websocket.path_params["factory"]
            )
            with service.db.connect() as connection:
                allowlist = json.loads(connection.execute(
                    "SELECT env_allowlist_json FROM harnesses WHERE id = ?", (target["harness"],)
                ).fetchone()[0])
                role = connection.execute(
                    "SELECT r.instructions FROM members m JOIN roles r ON r.id = m.role_id WHERE m.id = ?",
                    (target["member_id"],),
                ).fetchone()
        except (ServiceError, TypeError, ValueError) as error:
            await websocket.accept()
            await websocket.send_text(f"\r\n{error}\r\n")
            await websocket.close(code=4400)
            return
        cwd = target["cwd"] if target["cwd"] and Path(target["cwd"]).is_dir() else str(Path.home())
        env = {key: os.environ[key] for key in (*BASE_ENV, *allowlist) if key in os.environ}
        env["TERM"] = "xterm-256color"
        argv = _with_xpedtr_tools(service, target, shlex.split(target["command"]), mcp_env or {})
        argv = _with_instructions(target, argv, role["instructions"] if role else None)
        await websocket.accept()
        # Everything the child needs is computed before the fork: the daemon is multithreaded.
        pid, fd = pty.fork()
        if pid == 0:
            try:
                os.chdir(cwd)
                os.execvpe(argv[0], argv, env)
            finally:
                os._exit(127)
        loop = asyncio.get_running_loop()
        queue: asyncio.Queue[bytes | None] = asyncio.Queue()

        def readable() -> None:
            try:
                data = os.read(fd, 65536)
            except OSError:
                data = b""
            if data:
                queue.put_nowait(data)
            else:
                loop.remove_reader(fd)
                queue.put_nowait(None)

        loop.add_reader(fd, readable)

        async def pump() -> None:
            while (chunk := await queue.get()) is not None:
                await websocket.send_bytes(chunk)

        async def receive() -> None:
            while True:
                message = json.loads(await websocket.receive_text())
                if message.get("type") == "input":
                    os.write(fd, str(message.get("data", "")).encode())
                elif message.get("type") == "resize":
                    _resize(fd, int(message["rows"]), int(message["cols"]))

        tasks = [asyncio.create_task(pump()), asyncio.create_task(receive())]
        try:
            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        except WebSocketDisconnect:
            pass
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            with contextlib.suppress(Exception):
                loop.remove_reader(fd)
            with contextlib.suppress(ProcessLookupError):
                os.kill(pid, signal.SIGHUP)
            with contextlib.suppress(OSError):
                os.close(fd)
            await asyncio.to_thread(_reap, pid)
            with contextlib.suppress(Exception):
                await websocket.close()

    return endpoint


def _reap(pid: int) -> None:
    for _ in range(50):
        with contextlib.suppress(ChildProcessError):
            done, _status = os.waitpid(pid, os.WNOHANG)
            if done:
                return
        if _ == 20:
            with contextlib.suppress(ProcessLookupError):
                os.kill(pid, signal.SIGKILL)
        import time
        time.sleep(0.1)
