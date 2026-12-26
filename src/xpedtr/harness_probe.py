from __future__ import annotations

import json
import os
import selectors
import subprocess
import tempfile
import time
from typing import Any

from . import __version__


def probe_initialize(
    command: str, args: list[str], env_allowlist: list[str], *, timeout: float = 8.0
) -> tuple[dict[str, Any] | None, str | None]:
    env = {
        name: os.environ[name] for name in env_allowlist
        if name in os.environ
        and not any(part in name.upper() for part in ("TOKEN", "SECRET", "PASSWORD", "API_KEY"))
    }
    request = {
        "jsonrpc": "2.0", "id": 1, "method": "initialize",
        "params": {
            "protocolVersion": 1, "clientCapabilities": {},
            "clientInfo": {"name": "xpedtr", "version": __version__},
        },
    }
    deadline = time.monotonic() + timeout
    process: subprocess.Popen[bytes] | None = None
    try:
        with tempfile.TemporaryDirectory(prefix="xpedtr-harness-test-") as cwd:
            process = subprocess.Popen(
                [command, *args], cwd=cwd, env=env, stdin=subprocess.PIPE,
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            )
            assert process.stdin is not None and process.stdout is not None
            process.stdin.write((json.dumps(request) + "\n").encode())
            process.stdin.flush()
            buffer = b""
            with selectors.DefaultSelector() as selector:
                selector.register(process.stdout, selectors.EVENT_READ)
                while True:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0 or not selector.select(remaining):
                        raise TimeoutError
                    chunk = os.read(process.stdout.fileno(), 65536)
                    if not chunk:
                        raise ValueError("ACP process exited")
                    buffer += chunk
                    if len(buffer) > 1024 * 1024:
                        raise ValueError("ACP output too large")
                    while b"\n" in buffer:
                        line, buffer = buffer.split(b"\n", 1)
                        message = json.loads(line)
                        if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
                            raise ValueError("invalid ACP output")
                        if message.get("id") != 1 or "method" in message:
                            continue
                        result = message.get("result")
                        if not isinstance(result, dict) or result.get("protocolVersion") != 1:
                            raise ValueError("invalid ACP initialization")
                        capabilities = result.get("agentCapabilities", {})
                        if not isinstance(capabilities, dict):
                            raise ValueError("invalid ACP capabilities")
                        mcp = capabilities.get("mcpCapabilities")
                        return {
                            "mcp_stdio": True,
                            "mcp_http": isinstance(mcp, dict) and mcp.get("http") is True,
                            "resume": capabilities.get("loadSession") is True,
                        }, None
    except TimeoutError:
        return None, "ACP initialize timed out"
    except (OSError, ValueError, UnicodeDecodeError):
        return None, "ACP initialize failed"
    finally:
        if process is not None:
            if process.poll() is None:
                try:
                    process.kill()
                except ProcessLookupError:
                    pass
            if process.stdin is not None:
                process.stdin.close()
            if process.stdout is not None:
                process.stdout.close()
            try:
                process.wait(timeout=1)
            except subprocess.TimeoutExpired:
                try:
                    process.kill()
                except ProcessLookupError:
                    pass
                try:
                    process.wait(timeout=1)
                except subprocess.TimeoutExpired:
                    pass
