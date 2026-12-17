from __future__ import annotations

import asyncio
import hashlib
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from xpedtr.db import Database


def test_cli_factories_and_real_mcp_token_isolation(tmp_path: Path) -> None:
    env = {key: os.environ[key] for key in ("PATH", "HOME", "PYTHONPATH", "LANG") if key in os.environ}
    env["XPEDTR_HOME"] = str(tmp_path / "home")
    runtime = Path(env["XPEDTR_HOME"]) / "daemon.json"
    daemon = subprocess.Popen(
        [sys.executable, "-m", "xpedtr.cli", "serve"],
        env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )

    def run(*args: str):
        result = subprocess.run(
            [sys.executable, "-m", "xpedtr.cli", *args, "--json"],
            env=env, capture_output=True, text=True, timeout=30,
        )
        assert result.returncode == 0, (args, result.stdout, result.stderr)
        return json.loads(result.stdout)

    try:
        for _ in range(200):
            if runtime.exists() and json.loads(runtime.read_text())["pid"] == daemon.pid:
                break
            assert daemon.poll() is None
            time.sleep(0.05)
        else:
            raise AssertionError("daemon did not start")
        info = json.loads(runtime.read_text())
        alpha = run("factory", "create", "alpha")
        beta = run("factory", "create", "beta")

        tasks = {}
        for factory in (alpha, beta):
            run("factory", "select", factory["id"])
            name = factory["name"]
            run("role", "create", f"{name}-role", "--instructions", name)
            tasks[name] = run("task", "create", "--title", f"{name}-task")
        for factory in (alpha, beta):
            run("factory", "select", factory["id"])
            name = factory["name"]
            assert [task["id"] for task in run("task", "list")] == [tasks[name]["id"]]
            role_names = {role["name"] for role in run("role", "list")}
            assert f"{name}-role" in role_names
            assert f'{"beta" if name == "alpha" else "alpha"}-role' not in role_names

        # A synthetic member token isolates authorization without launching a real model.
        with Database(Path(env["XPEDTR_HOME"]) / "factory.db").transaction() as connection:
            role_id = connection.execute(
                "SELECT id FROM roles WHERE factory_id = ? AND name = 'supervisor' AND active = 1",
                (alpha["id"],),
            ).fetchone()[0]
            connection.execute(
                """INSERT INTO members(id, factory_id, handle, role_id, status, token_hash, created_at, updated_at)
                   VALUES ('member-alpha', ?, 'agent', ?, 'idle', ?, 'now', 'now')""",
                (alpha["id"], role_id, hashlib.sha256(b"alpha-token").hexdigest()),
            )

        async def scenario() -> None:
            async with asyncio.timeout(20):
                async with httpx.AsyncClient(headers={"Authorization": "Bearer alpha-token"}) as client:
                    response = await client.post(
                        f'http://127.0.0.1:{info["port"]}/api/execute',
                        json={"operation": "task.show", "factory_id": beta["id"], "params": {"id": tasks["beta"]["id"]}},
                    )
                    assert response.status_code == 401
                    async with streamable_http_client(
                        f'http://127.0.0.1:{info["port"]}/mcp/', http_client=client
                    ) as streams:
                        async with ClientSession(streams[0], streams[1]) as session:
                            await session.initialize()
                            context = await session.call_tool("factory.context", {})
                            assert not context.isError
                            assert json.loads(context.content[0].text)["factory"]["id"] == alpha["id"]
                            own = await session.call_tool("task.get", {"id": tasks["alpha"]["id"]})
                            assert not own.isError
                            assert json.loads(own.content[0].text)["id"] == tasks["alpha"]["id"]
                            other = await session.call_tool("task.get", {"id": tasks["beta"]["id"]})
                            assert other.isError
                            assert "not found" in other.content[0].text
                            visible = await session.call_tool("task.list", {})
                            assert not visible.isError
                            assert [task["id"] for task in json.loads(visible.content[0].text)] == [tasks["alpha"]["id"]]

        asyncio.run(scenario())
    finally:
        if daemon.poll() is None:
            daemon.terminate()
        daemon.communicate(timeout=10)
