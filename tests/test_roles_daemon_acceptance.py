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


def test_role_versions_proposals_and_runtime_creation(tmp_path):
    prompt_log = tmp_path / "prompts.jsonl"
    env = {**os.environ, "XPEDTR_HOME": str(tmp_path / "home"), "MOCK_ACP_PROMPT_LOG": str(prompt_log)}
    source = tmp_path / "source"
    source.mkdir()
    subprocess.run(["git", "-C", str(source), "init", "-b", "main"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(source), "config", "user.name", "Xpedtr test"], check=True)
    subprocess.run(["git", "-C", str(source), "config", "user.email", "test@example.invalid"], check=True)
    (source / "file.txt").write_text("test")
    subprocess.run(["git", "-C", str(source), "add", "file.txt"], check=True)
    subprocess.run(
        ["git", "-C", str(source), "-c", "commit.gpgsign=false", "commit", "-m", "initial"],
        check=True, capture_output=True,
    )
    # This fixture is a local protocol stub, not an installed or billable harness.
    fixture_source = (Path(__file__).parent / "fixtures" / "mock_xkodr_acp.py").read_text()
    original = '{"sessionId": session} if method == "session/new" else {}'
    assert original in fixture_source
    options = '[{"id":"model","category":"model","type":"select","currentValue":"fixture-model","options":[{"value":"fixture-model"}]}]'
    fixture = tmp_path / "mock_acp.py"
    fixture.write_text(fixture_source.replace(
        original,
        f'{{"sessionId": session, "configOptions": {options}}} if method == "session/new" else {{"configOptions": {options}}}',
    ))
    runtime = Path(env["XPEDTR_HOME"]) / "daemon.json"
    daemon = subprocess.Popen(
        [sys.executable, "-m", "xpedtr.cli", "serve"],
        env=env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
    )

    def cli(*args):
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
        factory = cli("factory", "create", "role-acceptance", "--budget-usd", "1", "--no-supervisor")
        cli("repo", "add", str(source))
        cli("role", "update", "supervisor", "--patch", json.dumps({
            "permissions": ["role.*", "member.spawn"],
        }))
        initial = cli("role", "show", "reviewer")
        with Database(Path(env["XPEDTR_HOME"]) / "factory.db").transaction() as connection:
            supervisor = connection.execute(
                "SELECT id FROM roles WHERE factory_id = ? AND name = 'supervisor' AND active = 1",
                (factory["id"],),
            ).fetchone()[0]
            connection.execute(
                """INSERT INTO members(id, factory_id, handle, role_id, status, token_hash, created_at, updated_at)
                   VALUES ('supervisor-test', ?, 'supervisor-test', ?, 'idle', ?, 'now', 'now')""",
                (factory["id"], supervisor, hashlib.sha256(b"supervisor-token").hexdigest()),
            )
            connection.execute(
                """INSERT INTO harnesses(id, kind, command, args_json, env_allowlist_json,
                   supports_json, authority_json, priority, installed, healthy, created_at, updated_at)
                   VALUES ('role-test', 'acp', ?, ?, '["MOCK_ACP_PROMPT_LOG"]',
                   '{"native_resume_verified":true}', '{}', 0, 1, 1, 'now', 'now')""",
                (sys.executable, json.dumps([str(fixture)])),
            )
            connection.execute(
                """INSERT INTO models(id, harness_id, provider_model, cost_class)
                   VALUES ('role-test-model', 'role-test', 'fixture-model', 'free-local')"""
            )

        async def scenario():
            async with asyncio.timeout(30):
                async with httpx.AsyncClient(headers={"Authorization": "Bearer supervisor-token"}) as client:
                    async with streamable_http_client(
                        f'http://127.0.0.1:{info["port"]}/mcp/', http_client=client,
                    ) as streams:
                        async with ClientSession(streams[0], streams[1]) as session:
                            await session.initialize()

                            async def call(name, args):
                                result = await session.call_tool(name, args)
                                assert not result.isError, (name, result)
                                return json.loads(result.content[0].text)

                            updated = await call("role.update", {
                                "name": "reviewer", "scope": "factory",
                                "patch": {"instructions": "Factory reviewer v2"},
                            })
                            assert updated["version"] == 2
                            spawned = await call("member.spawn", {
                                "role": "reviewer", "harness": "role-test", "model": "role-test-model",
                            })
                            assert spawned["role_version"] == 2
                            proposal = await call("role.update", {
                                "name": "reviewer", "scope": "installation",
                                "patch": {"instructions": "New installation default"},
                            })
                            assert proposal["kind"] == "approval" and proposal["status"] == "open"
                            before = cli("factory", "create", "before-approval", "--no-supervisor")
                            assert cli("role", "show", "reviewer")["instructions"] == initial["instructions"]
                            cli("factory", "select", factory["id"])
                            cli("inbox", "approve", proposal["id"])
                            assert cli("role", "show", "reviewer")["instructions"] == "Factory reviewer v2"
                            after = cli("factory", "create", "after-approval", "--no-supervisor")
                            assert cli("role", "show", "reviewer")["instructions"] == "New installation default"
                            cli("factory", "select", before["id"])
                            assert cli("role", "show", "reviewer")["instructions"] == initial["instructions"]
                            cli("factory", "select", factory["id"])
                            role = await call("role.update", {
                                "name": "security-reviewer", "scope": "factory",
                                "patch": {"instructions": "Review security", "permissions": []},
                            })
                            assert role["version"] == 1
                            security = await call("member.spawn", {
                                "role": "security-reviewer", "harness": "role-test", "model": "role-test-model",
                            })
                            assert security["role_name"] == "security-reviewer"
                            for _ in range(150):
                                with Database(Path(env["XPEDTR_HOME"]) / "factory.db").connect() as connection:
                                    member = connection.execute(
                                        "SELECT status, session_ref FROM members WHERE id = ?", (security["id"],),
                                    ).fetchone()
                                prompts = prompt_log.read_text().splitlines() if prompt_log.exists() else []
                                if member["session_ref"] and any(
                                    "Role: security-reviewer\nReview security" in json.loads(line)
                                    for line in prompts
                                ):
                                    break
                                await asyncio.sleep(0.1)
                            else:
                                raise AssertionError(f"security reviewer did not start and receive role prompt: {dict(member)}")
                            assert after["id"] != before["id"]

        asyncio.run(scenario())
    finally:
        if daemon.poll() is None:
            daemon.terminate()
        daemon.communicate(timeout=10)
