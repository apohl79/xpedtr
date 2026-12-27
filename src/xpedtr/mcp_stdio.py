from __future__ import annotations

import ipaddress
import codecs
import json
import os
import sys
from pathlib import Path
from urllib.parse import urlsplit

import anyio
import httpx
from mcp.client.streamable_http import streamable_http_client
from mcp.server.stdio import stdio_server


class _Stdin:
    def __aiter__(self):
        return self._lines()

    async def _lines(self):
        decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        pending = ""
        while True:
            await anyio.wait_readable(sys.stdin.fileno())
            chunk = os.read(sys.stdin.fileno(), 65536)
            pending += decoder.decode(chunk, final=not chunk)
            while "\n" in pending:
                line, pending = pending.split("\n", 1)
                yield line + "\n"
            if not chunk:
                if pending:
                    yield pending
                return


def _validate_endpoint(url: str) -> None:
    parts = urlsplit(url)
    try:
        loopback = ipaddress.ip_address(parts.hostname or "").is_loopback
        port = parts.port
    except ValueError:
        loopback, port = False, None
    if (
        parts.scheme != "http"
        or not loopback
        or port is None
        or parts.username is not None
        or parts.password is not None
        or parts.query
        or parts.fragment
    ):
        raise ValueError("MCP endpoint must be a numeric loopback HTTP URL with a port")


def member_home(token_file: Path) -> Path:
    if not token_file.is_absolute() or token_file.parts[-3:-1] != ("mcp-tokens", "members") or ".." in token_file.parts:
        raise ValueError("Invalid member credential path")
    return token_file.parents[2]


def daemon_endpoint(home: Path) -> str:
    runtime = json.loads((home / "daemon.json").read_text())
    port = runtime.get("port") if isinstance(runtime, dict) else None
    if type(port) is not int or not 1 <= port <= 65535:
        raise ValueError("invalid daemon runtime file")
    return f"http://127.0.0.1:{port}/mcp/"


def _bearer(token: str | None) -> str:
    if not token or not token.isascii() or not token.isprintable() or " " in token:
        raise ValueError("A valid member token is required")
    return f"Bearer {token}"


def _bridge_fault(path: Path | None, reason: str) -> None:
    if path is None:
        return
    try:
        from .db import Database
        from .mcp_readiness import digest, report, supervisor_binding
        from .service import Service

        db = Database(member_home(path) / 'factory.db')
        if not db.path.is_file():
            return
        # A restarted supervisor may share a token path with its predecessor.
        try:
            key = digest(path.read_text(encoding='ascii').strip())
        except (OSError, ValueError):
            key = None
        with db.connect() as con:
            row = con.execute("SELECT id FROM members WHERE token_hash=?", (key,)).fetchone()
            if not row:
                # After revocation, only redirect faults for the actual shared supervisor path.
                row = con.execute("SELECT id FROM members WHERE id=?", (path.name,)).fetchone()
                successor = con.execute("""SELECT m.id, m.factory_id, m.harness_id, m.session_ref
                    FROM members original JOIN factory_bootstrap b ON b.factory_id=original.factory_id
                    JOIN members m ON m.id=b.member_id AND m.factory_id=b.factory_id
                    JOIN roles r ON r.id=m.role_id AND r.name='supervisor'
                    WHERE original.id=? AND original.status='stopped' AND m.status='failed'
                      AND EXISTS (SELECT 1 FROM events e WHERE e.member_id=m.id AND e.type='member.started'
                          AND e.actor='scheduler' AND json_extract(e.data_json,'$.session_ref')=m.session_ref)
                    """, (path.name,)).fetchone()
                if successor and supervisor_binding(con, successor) == path.name:
                    row = successor
        if row:
            report(Service(db), row[0], reason)
    except Exception:
        print('Could not record MCP bridge fault', file=sys.stderr)


async def bridge(endpoint: str, token: str | None, member_token_file: Path | None = None) -> None:
    _validate_endpoint(endpoint)

    async def authorize(request: httpx.Request) -> None:
        try:
            value = (await anyio.Path(member_token_file).read_text(encoding="ascii")).strip()
            url = await anyio.to_thread.run_sync(daemon_endpoint, member_home(member_token_file))
        except (OSError, ValueError):
            raise ValueError("Member credential unavailable") from None
        request.url = httpx.URL(url)
        request.headers["Host"] = urlsplit(url).netloc
        request.headers["Authorization"] = _bearer(value)

    async with httpx.AsyncClient(
        headers={"Authorization": _bearer(token)} if member_token_file is None else {},
        event_hooks={"request": [authorize]} if member_token_file is not None else {},
        timeout=httpx.Timeout(30, read=None),
        trust_env=False,
    ) as client:
        async with streamable_http_client(endpoint, http_client=client) as remote:
            # stdio_server waits for its reader and writer, which end only at stdin EOF and
            # when the send stream closes. Cancel them once either side of the bridge is done.
            with anyio.CancelScope() as stdio:
                async with stdio_server(stdin=_Stdin()) as local:
                    async with anyio.create_task_group() as tasks:
                        async def forward(source, destination):
                            try:
                                async for message in source:
                                    if isinstance(message, Exception):
                                        raise RuntimeError("MCP transport failed")
                                    if source is remote[0] and member_token_file is not None:
                                        response = message.message
                                        result = getattr(response.root, 'result', None)
                                        if isinstance(result, dict) and result.get('isError') and 'invalid or revoked member token' in str(result.get('content')):
                                            await anyio.to_thread.run_sync(_bridge_fault, member_token_file, 'MCP credential rejected')
                                    await destination.send(message)
                            finally:
                                tasks.cancel_scope.cancel()

                        tasks.start_soon(forward, local[0], remote[1])
                        tasks.start_soon(forward, remote[0], local[1])
                    stdio.cancel()

def run(endpoint: str | None, token: str | None, member_token_file: Path | None = None) -> int:
    try:
        if member_token_file is not None:
            endpoint = daemon_endpoint(member_home(member_token_file))
        anyio.run(bridge, endpoint, token, member_token_file)
    except Exception:
        _bridge_fault(member_token_file, "MCP stdio bridge failed")
        print("MCP stdio bridge failed", file=sys.stderr)
        return 1
    return 0
