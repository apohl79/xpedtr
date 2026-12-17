import asyncio
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from xpedtr.db import Database
from xpedtr.harness_probe import probe_initialize
from xpedtr.service import Service, ServiceError


FIXTURE = Path(__file__).parent / "fixtures" / "mock_xkodr_acp.py"


def test_cli_harness_test_only_initializes_and_does_not_assert_native_resume(tmp_path):
    home, log = tmp_path / "home", tmp_path / "acp.log"
    env = {**os.environ, "XPEDTR_HOME": str(home), "MOCK_ACP_LOG": str(log)}
    daemon = subprocess.Popen([sys.executable, "-m", "xpedtr.cli", "serve"], env=env,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        for _ in range(150):
            if (home / "daemon.json").exists():
                break
            if daemon.poll() is not None:
                raise AssertionError(daemon.communicate())
            time.sleep(0.05)
        else:
            raise AssertionError("daemon failed to start")

        def cli(*args):
            result = subprocess.run([sys.executable, "-m", "xpedtr.cli", *args, "--json"],
                                    env=env, capture_output=True, text=True, check=True)
            return json.loads(result.stdout)

        cli("harness", "create", "fixture", "--command", sys.executable,
            "--arg", str(FIXTURE), "--env-allow", "MOCK_ACP_LOG")
        result = cli("harness", "test", "fixture")
        assert result["healthy"] and result["capabilities"]["resume"]
        assert result["capabilities"]["mcp_http"]
        assert not result["native_resumability_verified"]
        assert log.read_text().splitlines() == ["initialize"]
        catalog = cli("harness", "list")
        harness = next(item for item in catalog if item["id"] == "fixture")
        assert harness["healthy"] and not harness["supports"].get("native_resume_verified")
        cli("factory", "create", "alpha")
        spawn = subprocess.run(
            [sys.executable, "-m", "xpedtr.cli", "member", "spawn", "supervisor", "--harness", "fixture", "--json"],
            env=env, capture_output=True, text=True,
        )
        assert spawn.returncode != 0 and "native session continuation" in spawn.stdout + spawn.stderr
    finally:
        daemon.terminate()
        daemon.communicate(timeout=10)


def test_probe_times_out_and_works_inside_running_event_loop():
    async def run():
        capabilities, error = probe_initialize(
            sys.executable, ["-c", "import time; time.sleep(30)"], [], timeout=0.1
        )
        assert capabilities is None and error == "ACP initialize timed out"
    started = time.monotonic()
    asyncio.run(run())
    assert time.monotonic() - started < 5


def test_probe_cleanup_is_bounded_when_descendant_keeps_stdout_open(tmp_path):
    sent = tmp_path / "response_time"
    code = (
        "import json,subprocess,sys,time;"
        "message=json.loads(sys.stdin.readline());"
        "subprocess.Popen([sys.executable,'-c','import time; time.sleep(10)']);"
        "open(sys.argv[1],'w').write(str(time.monotonic()));"
        "print(json.dumps({'jsonrpc':'2.0','id':message['id'],"
        "'result':{'protocolVersion':1,'agentCapabilities':{}}}),flush=True);"
        "time.sleep(30)"
    )
    capabilities, error = probe_initialize(sys.executable, ["-c", code, str(sent)], [], timeout=5)
    assert capabilities is not None and error is None
    assert time.monotonic() - float(sent.read_text()) < 5


@pytest.mark.skipif(os.name == "nt", reason="POSIX process groups")
def test_probe_never_signals_a_reaped_process_group(monkeypatch):
    child = []
    signals = []
    real_popen = subprocess.Popen

    def spawn(*args, **kwargs):
        process = real_popen(*args, **kwargs)
        child.append(process)
        return process

    def intercept(pid, sig):
        assert child[0].wait(timeout=2) == 0
        signals.append((pid, sig))

    monkeypatch.setattr("xpedtr.harness_probe.subprocess.Popen", spawn)
    monkeypatch.setattr("xpedtr.harness_probe.os.killpg", intercept)
    code = (
        "import json,sys;"
        "request=json.loads(sys.stdin.readline());"
        "print(json.dumps({'jsonrpc':'2.0','id':request['id'],"
        "'result':{'protocolVersion':1,'agentCapabilities':{}}}),flush=True)"
    )
    capabilities, error = probe_initialize(sys.executable, ["-c", code], [], timeout=5)
    assert capabilities is not None and error is None
    assert not signals


def test_failed_probe_and_changed_configuration_are_not_marked_healthy(tmp_path, monkeypatch):
    service = Service(Database(tmp_path / "db"))
    service.execute("harness.create", {"id": "bad", "command": sys.executable, "args": ["-c", "pass"]})
    result = service.execute("harness.test", {"id": "bad"})
    assert not result["healthy"] and not result["native_resumability_verified"]

    entered, finish = threading.Event(), threading.Event()
    def paused(*args):
        entered.set()
        assert finish.wait(5)
        return {"resume": True, "mcp_stdio": True, "mcp_http": False}, None
    monkeypatch.setattr("xpedtr.service.probe_initialize", paused)
    errors = []
    def test_harness():
        try:
            service.execute("harness.test", {"id": "bad"})
        except Exception as error:
            errors.append(error)
    worker = threading.Thread(target=test_harness)
    worker.start()
    assert entered.wait(5)
    service.execute("harness.update", {"id": "bad", "patch": {"args": ["-V"]}})
    finish.set()
    worker.join(5)
    assert not worker.is_alive() and len(errors) == 1
    assert isinstance(errors[0], ServiceError) and "changed during test" in str(errors[0])
    assert not next(item for item in service.execute("harness.list") if item["id"] == "bad")["healthy"]
