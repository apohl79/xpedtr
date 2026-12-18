import asyncio
import json
import subprocess
import sys
from pathlib import Path

import pytest

from xpedtr import investigator


OPTIONS = {"harness": "cli-claude", "model": "claude-haiku-5-5", "effort": "low",
           "source_dir": str(Path(__file__).resolve().parents[1])}


def run(kind, **kwargs):
    return asyncio.run(investigator.investigate(kind, **(OPTIONS | kwargs)))


def fake(monkeypatch, tmp_path, body):
    executable = tmp_path / "claude"
    executable.write_text(f"#!{sys.executable}\n" + body)
    executable.chmod(0o700)
    monkeypatch.setenv("PATH", str(tmp_path))


def test_isolated_advisory_only(tmp_path, monkeypatch):
    record = tmp_path / "invocation"
    fake(monkeypatch, tmp_path, 'import sys, os, json\n'
         f'open({str(record)!r}, "w").write(json.dumps([sys.argv, os.getcwd(), list(os.environ)]))\n'
         'print(json.dumps({"subtype":"success","num_turns":1,"result":"Review this report."}))')
    monkeypatch.setenv("XPEDTR_MEMBER_TOKEN", "must-not-be-passed")
    assert run("supervisor_unavailable") == "Review this report."
    argv, cwd, env = json.loads(record.read_text())
    assert not Path(cwd).exists() and Path(cwd) != tmp_path
    assert argv[argv.index("--tools") + 1] == ""
    assert {"--safe-mode", "--restricted", "--strict-mcp-config", "--no-session-persistence"} <= set(argv)
    assert argv[argv.index("--max-turns") + 1] == "1"
    assert "XPEDTR_MEMBER_TOKEN" not in env and "must-not-be-passed" not in " ".join(argv)


def test_rejects_noncanonical_incident_and_missing_harness(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", str(tmp_path))
    with pytest.raises(investigator.InvestigationUnavailable, match="category"):
        run("content from an event")
    with pytest.raises(investigator.InvestigationUnavailable, match="not installed"):
        run("member_failed")


@pytest.mark.parametrize(("body", "error"), [
    ('import time; time.sleep(60)', 'time limit'),
    ('print("x" * 1000000)', 'output exceeded'),
    ('print("not a report")', 'could not be completed'),
])
def test_bounded_failure(tmp_path, monkeypatch, body, error):
    fake(monkeypatch, tmp_path, body)
    monkeypatch.setattr(investigator, "_TIMEOUT", 1)
    with pytest.raises(investigator.InvestigationUnavailable, match=error):
        run("scheduler_stopped")


def test_source_is_committed_only_and_checkout_not_executed(tmp_path):
    src = tmp_path / "src/xpedtr"
    src.mkdir(parents=True)
    (tmp_path / "pyproject.toml").write_text('[project]\nname="xpedtr"\n[project.scripts]\nxpedtr="xpedtr.cli:main"')
    scheduler = src / "scheduler.py"
    scheduler.write_text("raise RuntimeError('must never import checkout code')\n"
                         "class Scheduler:\n    def _loop(self):\n        return 'committed excerpt'\n")
    def git(*args):
        subprocess.run(["git", "-C", str(tmp_path), *args], check=True, capture_output=True)
    git("init", "-q")
    git("add", ".")
    git("-c", "user.name=Test", "-c", "user.email=test@example.invalid", "-c", "commit.gpgsign=false", "commit", "-qm", "fixture")
    scheduler.write_text("private uncommitted material")
    prompt = investigator._prompt("scheduler_stopped", str(tmp_path))
    assert "committed excerpt" in prompt and "private uncommitted material" not in prompt
    assert "must never import" not in prompt
    with pytest.raises(investigator.InvestigationUnavailable, match="checkout"):
        investigator._prompt("scheduler_stopped", str(src))


def test_unsupported_options_do_not_start_harness(tmp_path, monkeypatch):
    fake(monkeypatch, tmp_path, 'raise AssertionError()')
    for options in ({"model": "--custom"}, {"harness": "shell"}, {"effort": "invalid"}):
        with pytest.raises(investigator.InvestigationUnavailable, match="not supported"):
            run("member_failed", **options)


def test_facts_are_typed_and_bounded():
    p = investigator._prompt("dispatch_deferred", OPTIONS["source_dir"],
                            {"blocked_tasks": 12, "failed_members": True, "open_questions": 10**10,
                             "pending_messages": "private context", "unknown": "must-not-leak"})
    assert 'Counts: {"blocked_tasks": 12}' in p and "private context" not in p and "must-not-leak" not in p


@pytest.mark.parametrize(("alter", "reason"), [
    ("wrong-version", "verified Xkodr"), ("roots", "confirm"), ("mcp", "integrations"),
    ("tool", "non-text action"), ("input", "interaction"), ("pass", None),
])
def test_xkodr_native_boundary(tmp_path, monkeypatch, alter, reason):
    real_home = tmp_path / "existing"
    real_home.mkdir()
    login = {"auth_mode": "chatgpt", "tokens": {"access_token": "access", "id_token": "id",
                                                 "refresh_token": "do not delegate", "account_id": "account"}}
    auth = real_home / "auth.json"
    auth.write_text(json.dumps(login))
    auth.chmod(0o600)
    monkeypatch.setenv("XKODR_HOME", str(real_home))
    monkeypatch.setenv("OPENAI_API_KEY", "paid credentials")
    script = tmp_path / "xkodr"
    script.write_text(f'''#!{sys.executable}
import json, os, sys
from pathlib import Path
alter={alter!r}
source=Path(os.environ['XKODR_HOME'])/'auth.json'
assert source.is_symlink() and source.resolve(strict=False) != Path({str(auth)!r})
assert 'OPENAI_API_KEY' not in os.environ and json.loads(source.read_text())['tokens']['refresh_token'] == ''
assert '--stdio' in sys.argv and 'multi_agent' in sys.argv and 'shell_tool' in sys.argv and 'hooks' in sys.argv
for raw in sys.stdin:
    q=json.loads(raw); n=q.get('id'); m=q['method']; p=q.get('params', {{}})
    if n is None: continue
    if m=='initialize':
        value={{'userAgent': 'other/2.0' if alter=='wrong-version' else 'xpedtrdiag/2.10.2 (Test)'}}
    elif m=='thread/start':
        assert p['ephemeral'] and p['environments']==[] and p['dynamicTools']==[] and p['allowProviderModelFallback'] is False
        value={{'thread':{{'id':'t'}}, 'instructionSources': [], 'runtimeWorkspaceRoots': ['/'] if alter=='roots' else [],
               'sandbox': {{'type':'readOnly', 'networkAccess':False}}, 'model':'gpt-6-luna', 'modelProvider':'openai',
               'approvalPolicy':'never', 'reasoningEffort':'high'}}
    elif m=='mcpServerStatus/list':
        value={{'data': ['unexpected'] if alter=='mcp' else []}}
    elif m=='turn/start':
        assert p['environments']==[] and p['requireModelProvider'] and p['effort']=='high' and not source.is_symlink()
        value={{}}
    else: raise AssertionError(m)
    print(json.dumps({{'id':n,'result':value}}),flush=True)
    if m=='turn/start':
        if alter=='input': print(json.dumps({{'method':'some/approval','id':8}}),flush=True)
        print(json.dumps({{'method':'item/completed','params':{{'item':{{'type':'commandExecution' if alter=='tool' else 'agentMessage','text':'Diagnosis'}}}}}}),flush=True)
        print(json.dumps({{'method':'turn/completed','params':{{'turn':{{'status':'completed'}}}}}}),flush=True)
''')
    script.chmod(0o700)
    monkeypatch.setenv("PATH", str(tmp_path))
    options = dict(harness="xkodr", model="xkodr:gpt-6-luna", effort="high")
    if reason:
        with pytest.raises(investigator.InvestigationUnavailable, match=reason):
            run("supervisor_unavailable", **options)
    else:
        assert run("supervisor_unavailable", **options) == "Diagnosis"
    assert json.loads(auth.read_text()) == login
