import asyncio
import os
import signal
import sys
from pathlib import Path

import pytest

from xpedtr.acp import ACPClient, ACPError


FIXTURE = Path(__file__).parent / "fixtures" / "mock_xkodr_acp.py"


def test_usage_callback_is_ordered_without_blocking_reader(tmp_path):
    fixture = tmp_path / "usage_agent.py"
    fixture.write_text('''
import json, sys
def send(value): print(json.dumps({"jsonrpc": "2.0", **value}), flush=True)
for line in sys.stdin:
    request = json.loads(line)
    if request["method"] == "initialize":
        send({"id": request["id"], "result": {"protocolVersion": 1, "agentCapabilities": {}}})
    elif request["method"] == "session/new":
        for used in (1, 2):
            send({"method": "session/update", "params": {"sessionId": "s", "update":
                  {"sessionUpdate": "usage_update", "used": used, "size": 20}}})
        send({"id": request["id"], "result": {"sessionId": "s"}})
''')

    async def scenario():
        entered, release = asyncio.Event(), asyncio.Event()
        observed = []

        async def update(params):
            observed.append(params["update"]["used"])
            if len(observed) == 1:
                entered.set()
                await release.wait()

        async def permission(_):
            return None

        agent = ACPClient(sys.executable, [str(fixture)], cwd=str(tmp_path), env_allowlist=[],
                          permission=permission, update=update)
        await agent.start()
        assert await asyncio.wait_for(agent.open_session(mcp_stdio_command="xpedtr", mcp_stdio_args=[]), 2) == "s"
        await asyncio.wait_for(entered.wait(), 2)
        assert observed == [1]
        release.set()
        await asyncio.wait_for(agent.usage_updates.join(), 2)
        assert observed == [1, 2]
        await agent.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("ignore_sigterm", [False, True])
def test_usage_queue_overflow_terminates_agent(tmp_path, ignore_sigterm):
    if ignore_sigterm and os.name == "nt":
        pytest.skip("SIGTERM ignore requires POSIX")
    fixture = tmp_path / "flood_agent.py"
    fixture.write_text('''
import json, signal, sys, time
if sys.argv[1] == "True":
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
def send(value): print(json.dumps({"jsonrpc": "2.0", **value}), flush=True)
request = json.loads(sys.stdin.readline())
send({"id": request["id"], "result": {"protocolVersion": 1, "agentCapabilities": {}}})
for used in range(500):
    send({"method": "session/update", "params": {"sessionId": "s", "update":
          {"sessionUpdate": "usage_update", "used": used, "size": 500}}})
time.sleep(30)
''')

    async def scenario():
        entered = asyncio.Event()

        async def update(_):
            entered.set()
            await asyncio.Event().wait()

        async def permission(_):
            return None

        agent = ACPClient(sys.executable, [str(fixture), str(ignore_sigterm)], cwd=str(tmp_path), env_allowlist=[],
                          permission=permission, update=update)
        try:
            await agent.start()
            await asyncio.wait_for(entered.wait(), 2)
            await asyncio.wait_for(agent.process.wait(), 3)
            assert agent.process.returncode is not None
        finally:
            await agent.close()

    asyncio.run(scenario())


def test_real_subprocess_queue_permissions_mcp_and_session_reload(tmp_path, monkeypatch):
    monkeypatch.setenv("XPEDTR_TEST_SECRET", "must-not-be-inherited")

    async def scenario():
        updates = []
        first_permission = asyncio.Event()
        release = asyncio.Event()
        calls = 0

        async def permission(params):
            nonlocal calls
            calls += 1
            if calls == 1:
                first_permission.set()
                await release.wait()
                return "yes"
            return "invalid-option"

        async def update(params):
            updates.append(params["update"])

        def client():
            return ACPClient(
                sys.executable, [str(FIXTURE)], cwd=str(tmp_path), env_allowlist=[],
                permission=permission, update=update,
            )

        agent = client()
        await agent.start()
        assert await agent.open_session(mcp_stdio_command="xpedtr", mcp_stdio_args=["mcp-stdio", "--token", "test-token"]) == "mock-session"
        first = asyncio.create_task(agent.prompt("first"))
        await asyncio.wait_for(first_permission.wait(), 2)
        second = asyncio.create_task(agent.prompt("second"))
        await asyncio.sleep(0.05)
        assert calls == 1 and not second.done()
        release.set()
        assert (await asyncio.wait_for(first, 2))["stopReason"] == "end_turn"
        assert (await asyncio.wait_for(second, 2))["stopReason"] == "end_turn"
        await agent.close()

        setup = updates[0]
        assert "_meta" not in setup["setup"]
        assert setup["setup"]["cwd"] == str(tmp_path)
        assert setup["setup"]["mcpServers"] == [{
            "name": "xpedtr", "command": "xpedtr",
            "args": ["mcp-stdio", "--token", "test-token"], "env": [],
        }]
        assert not setup["secret_present"]
        assert [(item["prompt"], item["permission"]) for item in updates[1:]] == [
            ("first", {"outcome": "selected", "optionId": "yes"}),
            ("second", {"outcome": "cancelled"}),
        ]

        resumed = client()
        await resumed.start()
        assert await resumed.open_session(
            mcp_stdio_command="xpedtr", mcp_stdio_args=[],
            mcp_http_url="http://127.0.0.1:1234/mcp",
            mcp_http_headers={"Authorization": "Bearer test-token"},
            session_id="mock-session",
        ) == "mock-session"
        await resumed.close()
        assert updates[-1]["setup"]["sessionId"] == "mock-session"
        assert updates[-1]["setup"]["mcpServers"] == [{
            "type": "http", "name": "xpedtr", "url": "http://127.0.0.1:1234/mcp",
            "headers": [{"name": "Authorization", "value": "Bearer test-token"}],
        }]

    asyncio.run(scenario())


def test_xkodr_role_metadata_on_new_and_load(tmp_path):
    async def unused(_):
        pass

    async def scenario():
        for version, role, sid in [("2.10.2", "required", None), ("2.11.0", "é" * 5000, None),
                                   ("2.12.0", 'Quoted "role"\nNext line', "mock-session"), ("3.0.0", "", "mock-session")]:
            fixture = tmp_path / "agent.py"
            fixture.write_text(FIXTURE.read_text().replace('"loadSession": True,',
                f'"_meta": {{"xkodr/sessionIdentity": {{"appServer": {{"userAgent": "xkodr/{version}"}}}}}}, "loadSession": True,'))
            seen = []
            async def update(params):
                seen.append(params["update"]["setup"])
            client = ACPClient(sys.executable, [str(fixture)], cwd=str(tmp_path), env_allowlist=[],
                               permission=unused, update=update, xkodr_role=role, xkodr_session_name="@team-lead-1288")
            try:
                if version == "2.10.2":
                    with pytest.raises(ACPError, match="2.11.0"):
                        await client.start()
                    continue
                await client.start()
                await client.open_session(mcp_stdio_command=None, session_id=sid)
                await client.usage_updates.join()
                assert seen[0]["_meta"] == {"xkodr/roleInstructions": role, "xkodr/sessionName": "@team-lead-1288"}
            finally:
                await client.close()

    with pytest.raises(ACPError, match="10,000 UTF-8 bytes"):
        ACPClient(sys.executable, [], cwd=str(tmp_path), env_allowlist=[], permission=unused, update=unused,
                  xkodr_role="é" * 5000 + "a")
    asyncio.run(scenario())


def test_load_without_agent_support_fails_closed(tmp_path):
    async def unused(_):
        return None

    async def scenario():
        agent = ACPClient(sys.executable, [], cwd=str(tmp_path), env_allowlist=[], permission=unused, update=unused)
        with pytest.raises(ACPError, match="does not support"):
            await agent.open_session(mcp_stdio_command="xpedtr", mcp_stdio_args=[], session_id="existing")

    asyncio.run(scenario())


def test_cancelled_turn_terminates_process_before_another_prompt(tmp_path):
    async def scenario():
        waiting = asyncio.Event()

        async def permission(_):
            waiting.set()
            await asyncio.Event().wait()

        async def update(_):
            pass

        agent = ACPClient(
            sys.executable, [str(FIXTURE)], cwd=str(tmp_path), env_allowlist=[],
            permission=permission, update=update,
        )
        await agent.start()
        await agent.open_session(mcp_stdio_command="xpedtr", mcp_stdio_args=[])
        first = asyncio.create_task(agent.prompt("first"))
        await asyncio.wait_for(waiting.wait(), 2)
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        assert agent.process.returncode is not None
        with pytest.raises(ACPError, match="not running"):
            await agent.prompt("second")

    asyncio.run(scenario())


@pytest.mark.parametrize("escape", [False, True])
def test_close_with_descendant_holding_stdout(tmp_path, escape, monkeypatch):
    child_pid = tmp_path / "child.pid"
    fixture = tmp_path / "agent.py"
    fixture.write_text(
        """
import json, subprocess, sys
child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"],
                         start_new_session=sys.argv[2] == "True")
open(sys.argv[1], "w").write(str(child.pid))
for line in sys.stdin:
    request = json.loads(line)
    print(json.dumps({"jsonrpc": "2.0", "id": request["id"],
          "result": {"protocolVersion": 1, "agentCapabilities": {}}}), flush=True)
"""
    )

    async def unused(_):
        return None

    async def scenario():
        group_signals = []
        if os.name != "nt":
            monkeypatch.setattr(os, "killpg", lambda pid, sig: group_signals.append((pid, sig)))
        agent = ACPClient(
            sys.executable, [str(fixture), str(child_pid), str(escape and os.name != "nt")], cwd=str(tmp_path),
            env_allowlist=[], permission=unused, update=unused,
        )
        try:
            await agent.start()
            await asyncio.wait_for(agent.close(), 5)
            assert not group_signals
        finally:
            if child_pid.exists():
                try:
                    os.kill(int(child_pid.read_text()), getattr(signal, "SIGKILL", signal.SIGTERM))
                except ProcessLookupError:
                    pass

    asyncio.run(scenario())


@pytest.mark.skipif(os.name == "nt", reason="POSIX process groups")
def test_close_does_not_signal_group_after_agent_exit(tmp_path, monkeypatch):
    fixture = tmp_path / "exiting_agent.py"
    fixture.write_text(
        """
import json, sys
request = json.loads(sys.stdin.readline())
print(json.dumps({"jsonrpc": "2.0", "id": request["id"],
                  "result": {"protocolVersion": 1, "agentCapabilities": {}}}), flush=True)
"""
    )
    signals = []

    async def unused(_):
        return None

    async def scenario():
        agent = ACPClient(
            sys.executable, [str(fixture)], cwd=str(tmp_path),
            env_allowlist=[], permission=unused, update=unused,
        )
        await agent.start()
        await asyncio.wait_for(agent.process.wait(), 2)
        monkeypatch.setattr(os, "killpg", lambda pid, sig: signals.append((pid, sig)))
        await agent.close()
        assert not signals

    asyncio.run(scenario())


def test_model_selection_confirmation_and_drift(tmp_path):
    fixture = tmp_path / "model_agent.py"
    fixture.write_text(
        """
import json, sys
mode, log = sys.argv[1:]
model = "initial"
def options(current):
    return [{"id": "model-choice", "category": "model", "type": "select",
             "currentValue": current, "options": [{"value": "initial"},
             {"group": "other", "options": [{"value": "selected"}]}]}]
for line in sys.stdin:
    request = json.loads(line)
    method = request.get("method")
    with open(log, "a") as out: out.write(method + "\\n")
    if method == "initialize":
        result = {"protocolVersion": 1, "agentCapabilities": {"loadSession": True}}
    elif method in ("session/new", "session/load"):
        result = {"sessionId": "session"} if method == "session/new" else {}
        if mode != "missing": result["configOptions"] = options(model)
    elif method == "session/set_config_option":
        model = request["params"]["value"] if mode != "mismatch" else "initial"
        result = {"configOptions": options(model)}
        if mode == "cross-session":
            response = {"jsonrpc": "2.0", "id": request["id"], "result": result}
            update = lambda session: {"jsonrpc": "2.0", "method": "session/update",
                "params": {"sessionId": session, "update": {
                    "sessionUpdate": "config_option_update", "configOptions": options("other")}}}
            sys.stdout.write("\\n".join(json.dumps(item) for item in
                [response, update("session"), update("unrelated")]) + "\\n")
            sys.stdout.flush()
            continue
    elif method == "session/prompt":
        if mode == "drift":
            print(json.dumps({"jsonrpc": "2.0", "method": "session/update",
                "params": {"sessionId": "session", "update": {
                    "sessionUpdate": "config_option_update", "configOptions": options("other")}}}), flush=True)
        result = {"stopReason": "end_turn"}
    else:
        result = {}
    print(json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": result}), flush=True)
"""
    )

    async def unused(_):
        return None

    async def scenario(mode):
        log = tmp_path / f"{mode}.log"
        agent = ACPClient(sys.executable, [str(fixture), mode, str(log)],
                          cwd=str(tmp_path), env_allowlist=[], permission=unused, update=unused)
        try:
            await agent.start()
            if mode in {"missing", "mismatch", "cross-session"}:
                with pytest.raises(ACPError, match="model"):
                    await agent.open_session(mcp_stdio_command="xpedtr", mcp_stdio_args=[], model="selected")
                assert "session/prompt" not in log.read_text()
            else:
                await agent.open_session(mcp_stdio_command="xpedtr", mcp_stdio_args=[], model="selected")
                if mode == "drift":
                    with pytest.raises(ACPError, match="selected model"):
                        await agent.prompt("must stop")
                else:
                    assert (await agent.prompt("ok"))["stopReason"] == "end_turn"
                    assert "session/set_config_option" in log.read_text()
        finally:
            await agent.close()

    for mode in ("normal", "missing", "mismatch", "cross-session", "drift"):
        asyncio.run(scenario(mode))


def test_provider_selection_and_drift_fail_closed(tmp_path):
    fixture = tmp_path / "provider_agent.py"
    fixture.write_text("""
import json, sys
mode, log = sys.argv[1:]
model, provider = "initial-model", "initial-provider"
def options():
    result = [{"id": "model", "category": "model", "type": "select",
               "currentValue": model, "options": [{"value": "initial-model"}, {"value": "wanted-model"}]}]
    if mode != "missing-provider":
        result.append({"id": "provider", "category": "model_config", "type": "select",
                       "currentValue": provider, "options": [{"value": "initial-provider"}, {"value": "wanted-provider"}]})
    return result
for line in sys.stdin:
    request = json.loads(line)
    method = request["method"]
    with open(log, "a") as out: out.write(method + "\\n")
    if method == "initialize":
        result = {"protocolVersion": 1, "agentCapabilities": {"loadSession": True}}
    elif method in ("session/new", "session/load"):
        result = {"configOptions": options()}
        if method == "session/new": result["sessionId"] = "session"
    elif method == "session/set_config_option":
        if request["params"]["configId"] == "provider":
            if mode != "mismatch": provider = request["params"]["value"]
        else:
            model = request["params"]["value"]
        result = {"configOptions": options()}
    elif method == "session/prompt":
        if mode == "drift":
            provider = "initial-provider"
            print(json.dumps({"jsonrpc": "2.0", "method": "session/update",
                "params": {"sessionId": "session", "update": {
                    "sessionUpdate": "config_option_update", "configOptions": options()}}}), flush=True)
        result = {"stopReason": "end_turn"}
    print(json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": result}), flush=True)
""")

    async def unused(_):
        return None

    async def scenario(mode, provider):
        log = tmp_path / f"{mode}-{provider}.log"
        agent = ACPClient(sys.executable, [str(fixture), mode, str(log)],
                          cwd=str(tmp_path), env_allowlist=[], permission=unused, update=unused)
        try:
            await agent.start()
            if mode in {"mismatch", "missing-provider"} or provider is None:
                with pytest.raises(ACPError, match="provider"):
                    await agent.open_session(mcp_stdio_command="xpedtr", mcp_stdio_args=[],
                                             model="wanted-model", provider=provider)
                assert "session/prompt" not in log.read_text()
            else:
                await agent.open_session(mcp_stdio_command="xpedtr", mcp_stdio_args=[],
                                         model="wanted-model", provider=provider)
                if mode == "drift":
                    with pytest.raises(ACPError, match="provider"):
                        await agent.prompt("must stop")
                else:
                    assert (await agent.prompt("ok"))["stopReason"] == "end_turn"
        finally:
            await agent.close()

    for mode, provider in (("normal", "wanted-provider"), ("normal", None),
                           ("missing-provider", "wanted-provider"), ("mismatch", "wanted-provider"),
                           ("drift", "wanted-provider")):
        asyncio.run(scenario(mode, provider))


def test_large_acp_frame_does_not_interrupt_prompt(tmp_path):
    fixture = tmp_path / 'large.py'
    fixture.write_text(FIXTURE.read_text().replace('"sessionUpdate": "fixture",', '"sessionUpdate": "fixture", "large": "A" * 262144,'))

    async def scenario():
        frames = []
        async def update(_):
            pass
        async def permission(_):
            return None
        agent = ACPClient(sys.executable, [str(fixture)], cwd=str(tmp_path), env_allowlist=[],
                          permission=permission, update=update, observe=lambda p: frames.append(p['update']))
        try:
            await agent.start()
            await agent.open_session(mcp_stdio_command=None)
            assert (await asyncio.wait_for(agent.prompt('report'), 5))['stopReason'] == 'end_turn'
            assert any(len(frame.get('large', '')) == 262144 for frame in frames)
        finally:
            await agent.close()

    asyncio.run(scenario())
