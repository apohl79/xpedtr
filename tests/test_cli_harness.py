import asyncio
import json
import stat
import sys

import pytest

from xpedtr.cli_harness import CLIHarness, CLIHarnessError, event_text


def make(kind, mode="guarded", **kwargs):
    harness = CLIHarness(kind, "/bin/tool", [], cwd="/tmp", env_allowlist=["PATH"], permission_mode=mode,
                         mcp_env={"XPEDTR_HOME": "/h"}, **kwargs)
    harness.model = "m"
    harness.session_id = "sid"
    harness.mcp = ("python", ["-m", "xpedtr.cli", "mcp-stdio", "--token", "t"])
    return harness


def test_claude_argv_creates_then_resumes_with_scoped_mcp():
    harness = make("cli-claude")
    argv = harness._argv("hi")
    assert argv[argv.index("--session-id") + 1] == "sid" and "--resume" not in argv
    assert argv[argv.index("--permission-mode") + 1] == "acceptEdits"
    assert argv[argv.index("--allowedTools") + 1] == "mcp__xpedtr" and "--strict-mcp-config" in argv
    config = json.loads(argv[argv.index("--mcp-config") + 1])
    assert config["mcpServers"]["xpedtr"]["env"] == {"XPEDTR_HOME": "/h"}
    harness.turn_started = True
    assert "--resume" in harness._argv("hi") and "--session-id" not in harness._argv("hi")


@pytest.mark.parametrize("help_text,supported", [(b"-n, --name <name>", True), (b"--model <model>", False)])
def test_claude_session_name_on_new_and_resume(monkeypatch, help_text, supported):
    monkeypatch.setattr("subprocess.check_output", lambda *a, **kw: help_text)
    harness = make("cli-claude", session_name="@team-lead-1288")
    asyncio.run(harness.start())
    for harness.turn_started in (False, True):
        argv = harness._argv("hi")
        assert ("--name" in argv) == supported
        if supported:
            assert argv[argv.index("--name") + 1] == "@team-lead-1288"


def test_codex_argv_maps_mode_and_resumes_by_native_thread():
    harness = make("cli-codex", "ask", session_name="@team-lead-1288")
    harness.turn_started = True
    argv = harness._argv("hi")
    assert "--name" not in argv
    assert argv[1:3] == ["exec", "resume"] and argv.index("sid") < argv.index("--")
    assert 'sandbox_mode="read-only"' in argv
    assert 'mcp_servers.xpedtr.default_tools_approval_mode="approve"' in argv
    assert 'mcp_servers.xpedtr.env={"XPEDTR_HOME" = "/h"}' in argv
    assert "--dangerously-bypass-approvals-and-sandbox" in make("cli-codex", "yolo")._argv("x")


def test_session_id_mismatch_is_rejected(tmp_path):
    script = tmp_path / "fake"
    script.write_text(
        f"#!{sys.executable}\nimport json\n"
        "print(json.dumps({'type':'thread.started','thread_id':'other'}))\n"
        "print(json.dumps({'type':'turn.completed'}))\n"
    )
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    harness = CLIHarness("cli-codex", str(script), [], cwd=str(tmp_path), env_allowlist=[])
    harness.model, harness.mcp, harness.session_id, harness.turn_started = "m", ("x", []), "sid", True
    with pytest.raises(CLIHarnessError, match="different session"):
        asyncio.run(harness.prompt("hi"))


def test_new_codex_session_takes_native_thread_id(tmp_path):
    script = tmp_path / "fake"
    script.write_text(
        f"#!{sys.executable}\nimport json\n"
        "print(json.dumps({'type':'thread.started','thread_id':'native-1'}))\n"
        "print(json.dumps({'type':'item.completed','item':{'type':'agent_message','text':'READY'}}))\n"
        "print(json.dumps({'type':'turn.completed'}))\n"
    )
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    harness = CLIHarness("cli-codex", str(script), [], cwd=str(tmp_path), env_allowlist=[])
    assert asyncio.run(harness.open_session(mcp_stdio_command=None, model="m")) == "native-1"
    assert event_text({"type": "item.completed", "item": {"type": "agent_message", "text": "READY"}}) == "READY"


def test_prompt_is_sanitized_before_spawn():
    argv = make("cli-claude")._argv("a\x00b" + "x" * 200_000)
    assert "\x00" not in argv[-1] and len(argv[-1]) < 100_100


def test_failure_reason_carries_the_harness_error_text():
    from xpedtr.cli_harness import _reason

    nested = '{"type":"error","status":400,"error":{"message":"The \'m\' model is not supported."}}'
    assert _reason(nested) == "harness reported an error: The 'm' model is not supported."
    assert _reason("plain failure") == "harness reported an error: plain failure"
    assert _reason(None) == "harness reported an error"


@pytest.mark.parametrize('kind', ['cli-claude', 'cli-codex'])
@pytest.mark.parametrize('started_work', [False, True])
def test_provider_refusal_is_replayable_only_before_work(tmp_path, kind, started_work):
    from xpedtr.cli_harness import CLIConnectFailed

    if kind == 'cli-claude':
        events = [{'type': 'system', 'subtype': 'init', 'session_id': 'sid'}]
        if started_work:
            events.append({'type': 'assistant', 'message': {'content': [{'type': 'tool_use'}]}})
        events.append({'type': 'result', 'is_error': True, 'result': 'ECONNREFUSED'})
    else:
        events = [{'type': 'thread.started', 'thread_id': 'sid'}, {'type': 'turn.started'}]
        if started_work:
            events.append({'type': 'item.started', 'item': {'type': 'command_execution'}})
        events.append({'type': 'turn.failed', 'error': {'message': 'ECONNREFUSED'}})
    script = tmp_path / 'fixture'
    script.write_text(f'#!{sys.executable}\nprint({chr(10).join(map(json.dumps, events))!r})\n')
    script.chmod(0o700)
    harness = CLIHarness(kind, str(script), [], cwd=str(tmp_path), env_allowlist=[])
    harness.mcp, harness.session_id, harness.turn_started = ('x', []), 'sid', True
    with pytest.raises(CLIHarnessError) as failure:
        asyncio.run(harness.prompt('work'))
    assert isinstance(failure.value, CLIConnectFailed) is (not started_work)


def test_stderr_only_connection_error_is_classified_without_disclosing_log(tmp_path):
    script = tmp_path / 'fixture'
    script.write_text(f'#!{sys.executable}\nimport sys\nprint("secret: ECONNRESET", file=sys.stderr)\nsys.exit(1)\n')
    script.chmod(0o700)
    harness = CLIHarness('cli-codex', str(script), [], cwd=str(tmp_path), env_allowlist=[])
    harness.mcp, harness.session_id, harness.turn_started = ('x', []), 'sid', True
    with pytest.raises(CLIHarnessError, match='econnreset; turn outcome unknown') as failure:
        asyncio.run(harness.prompt('work'))
    assert 'secret' not in str(failure.value)
