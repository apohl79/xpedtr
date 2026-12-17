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


def test_pipeline_independence_reopen_and_retro_through_daemon(tmp_path: Path) -> None:
    env = {**os.environ, "XPEDTR_HOME": str(tmp_path / "home")}
    runtime = Path(env["XPEDTR_HOME"]) / "daemon.json"
    daemon = subprocess.Popen(
        [sys.executable, "-m", "xpedtr.cli", "serve"],
        env=env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
    )

    def cli(*args: str):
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
        factory = cli("factory", "create", "pipeline-acceptance")
        # Give the synthetic implementer review permission so the independence
        # gate, rather than a role permission check, rejects self-review.
        cli("role", "update", "implementer", "--patch", json.dumps({
            "permissions": ["task.transition.implement", "task.transition.review"],
        }))
        with Database(Path(env["XPEDTR_HOME"]) / "factory.db").transaction() as connection:
            for role, member in (("implementer", "impl"), ("reviewer", "reviewer"),
                                 ("verifier", "verifier")):
                role_id = connection.execute(
                    "SELECT id FROM roles WHERE factory_id = ? AND name = ? AND active = 1",
                    (factory["id"], role),
                ).fetchone()[0]
                connection.execute(
                    """INSERT INTO members(id, factory_id, handle, role_id, status, token_hash, created_at, updated_at)
                       VALUES (?, ?, ?, ?, 'idle', ?, 'now', 'now')""",
                    (member, factory["id"], member, role_id, hashlib.sha256(member.encode()).hexdigest()),
                )

        task = cli("task", "create", "--title", "Independent review", "--acceptance", "Reviewed")
        task_id = task["id"]
        for stage in ("ready", "plan", "implement"):
            cli("task", "transition", task_id, "--to", stage)
        cli("task", "claim", task_id, "--member", "impl")

        async def scenario() -> None:
            async def call(member: str, name: str, args: dict, *, error: bool = False):
                async with httpx.AsyncClient(headers={"Authorization": f"Bearer {member}"}) as client:
                    async with streamable_http_client(
                        f'http://127.0.0.1:{info["port"]}/mcp/', http_client=client,
                    ) as streams:
                        async with ClientSession(streams[0], streams[1]) as session:
                            await session.initialize()
                            result = await session.call_tool(name, args)
                            assert bool(result.isError) == error, (name, result)
                            text = result.content[0].text
                            return text if error else json.loads(text)

            async with asyncio.timeout(30):
                assert (await call("impl", "task.transition", {"id": task_id, "to": "review"}))["stage"] == "review"
                rejected = await call("impl", "task.transition", {"id": task_id, "to": "verify"}, error=True)
                assert "other than the implementer" in rejected
                assert (await call("reviewer", "finding.add", {
                    "task": task_id, "severity": "major", "body": "Return for correction",
                }))["task_id"] == task_id
                returned = await call("reviewer", "task.transition", {"id": task_id, "to": "implement"})
                assert returned["reopen_count"] == 1
                await call("impl", "task.transition", {"id": task_id, "to": "review"})
                await call("reviewer", "task.transition", {"id": task_id, "to": "verify"})
                await call("verifier", "task.transition", {"id": task_id, "to": "integrate"})

        asyncio.run(scenario())
        assert cli("task", "transition", task_id, "--to", "done")["state"] == "done"
        assert cli("task", "show", task_id)["reopen_count"] == 1
        report = cli("retro", "generate", "--since", "2020-01-01T00:00:00+00:00")
        assert report["facts"]["reopen_count"] == 1
        assert report["facts"]["stage_transitions"]["review"] >= 2
        assert cli("retro", "show", report["id"])["facts"]["reopen_count"] == 1
    finally:
        if daemon.poll() is None:
            daemon.terminate()
        daemon.communicate(timeout=10)
