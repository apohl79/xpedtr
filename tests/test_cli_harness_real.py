"""Opt-in acceptance against a real, subscription-authenticated Claude Code or Codex CLI.

XPEDTR_REAL_CLI_HARNESS=claude|codex XPEDTR_REAL_CLI_MODEL=<provider model> pytest tests/test_cli_harness_real.py
Everything is driven through a real daemon and the `xpedtr` CLI.
"""
from __future__ import annotations

import glob
import json
import os
import subprocess
import time
from pathlib import Path

import pytest

from test_daemon import seed_model, command, daemon  # noqa: F401

HARNESS = os.environ.get("XPEDTR_REAL_CLI_HARNESS")
MODEL = os.environ.get("XPEDTR_REAL_CLI_MODEL")


def store_files(harness: str, session: str) -> list[str]:
    home = Path.home()
    if harness == "claude":
        return glob.glob(str(home / ".claude" / "projects" / "*" / f"{session}.jsonl"))
    return glob.glob(str(home / ".codex" / "sessions" / "**" / f"*{session}.jsonl"), recursive=True)


@pytest.mark.skipif(HARNESS not in ("claude", "codex") or not MODEL, reason="requires XPEDTR_REAL_CLI_HARNESS and XPEDTR_REAL_CLI_MODEL")
def test_real_cli_harness_member_lifecycle(daemon, tmp_path):  # noqa: F811
    env, start = daemon
    start()
    detected = command(env, "harness", "detect")
    assert HARNESS in {item["id"] for item in detected}
    seed_model(env, "real-model", HARNESS, MODEL, "subscription")
    tested = command(env, "harness", "test", HARNESS, "--model", MODEL)
    assert tested["native_resumability_verified"] and tested["error"] is None, tested

    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    (repo / "README.md").write_text("hello")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=T", "-c", "user.email=t@example.invalid",
                    "-c", "commit.gpgsign=false", "commit", "-qm", "init"], check=True)
    factory = command(env, "factory", "create", "real-cli", "--budget-usd", "5", "--permission-mode", "guarded", "--no-supervisor")
    command(env, "factory", "select", factory["id"])
    command(env, "repo", "add", str(repo))
    command(env, "role", "create", "analyst", "--instructions", "Answer briefly.")
    member = command(env, "member", "spawn", "analyst", "--harness", HARNESS, "--model", "real-model")

    deadline = time.monotonic() + 300
    while time.monotonic() < deadline:
        shown = command(env, "member", "show", member["id"])
        if shown["session_ref"] and shown["status"] == "idle":
            break
        assert shown["status"] != "failed", shown
        time.sleep(1)
    else:
        raise AssertionError("member did not become idle")
    assert shown["native_session_ref"] == shown["session_ref"]
    assert store_files(HARNESS, shown["native_session_ref"]), "session is not in the harness's own store"

    sent = command(env, "message", "send", "--to", member["id"],
                   "--body", "Call the xpedtr MCP factory context tool once, then acknowledge this message with the message ack tool.")
    deadline = time.monotonic() + 300
    while time.monotonic() < deadline:
        if any(e["type"] == "message.acknowledged" for e in command(env, "events")):
            break
        time.sleep(2)
    else:
        raise AssertionError(command(env, "events"))
    opened = command(env, "member", "open", member["id"])
    assert shown["native_session_ref"] in opened["command"]
    command(env, "member", "stop", member["id"], "--yes")
