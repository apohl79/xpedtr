from __future__ import annotations

import ipaddress
import codecs
import os
import sys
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


async def bridge(endpoint: str, token: str) -> None:
    _validate_endpoint(endpoint)
    if not token or any(char.isspace() for char in token):
        raise ValueError("A valid member token is required")
    async with httpx.AsyncClient(
        headers={"Authorization": f"Bearer {token}"},
        timeout=httpx.Timeout(30, read=None),
        trust_env=False,
    ) as client:
        async with streamable_http_client(endpoint, http_client=client) as remote:
            async with stdio_server(stdin=_Stdin()) as local:
                async with anyio.create_task_group() as tasks:
                    async def forward(source, destination):
                        try:
                            async for message in source:
                                if isinstance(message, Exception):
                                    raise RuntimeError("MCP transport failed")
                                await destination.send(message)
                        finally:
                            tasks.cancel_scope.cancel()

                    tasks.start_soon(forward, local[0], remote[1])
                    tasks.start_soon(forward, remote[0], local[1])


def run(endpoint: str, token: str) -> int:
    try:
        anyio.run(bridge, endpoint, token)
    except Exception:
        print("MCP stdio bridge failed", file=sys.stderr)
        return 1
    return 0
