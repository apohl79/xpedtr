"""One advisory model turn. Its output is operator-facing text, never an action."""

import ast
import asyncio
import json
import os
import re
import shutil
import signal
import subprocess
import tempfile
import tomllib
from contextlib import suppress
from pathlib import Path


HARNESSES = {"xkodr": "xkodr", "cli-claude": "claude"}
EFFORTS = ("low", "medium", "high")
MAX_BUDGET_USD = 0.05
_TIMEOUT = 45
_INCIDENTS = {
    "supervisor_unavailable": "The supervisor is unavailable while an escalation awaits delivery.",
    "member_failed": "A factory member failed.",
    "dispatch_deferred": "Dispatch deferred an assignment.",
    "scheduler_stopped": "The scheduler loop stopped unexpectedly.",
    "escalation_unanswered": "A lead escalation has not received a timely acknowledgment.",
    "operation_failed": "An internal factory operation failed.",
}
_SYSTEM = (
    "You diagnose Xpedtr control-plane incidents. You have no tools or access to live state. "
    "Evidence is limited to the incident category, optional counts and source excerpt; do not claim a root cause or actions taken. "
    "Give an operator one likely cause to check, one safe next action and how to verify recovery. "
    "Do not recommend bypassing permission, model or cost policy, duplicating deliveries or replacing sessions. "
    "Only if the supplied source proves a defect, you may append a small unified diff for human review. "
    "Keep your report under 250 words."
)


class InvestigationUnavailable(RuntimeError):
    pass


def is_model_supported(harness: str, model: str) -> bool:
    if harness == "xkodr":
        return model in ("gpt-6-luna", "xkodr:gpt-6-luna")
    return (harness == "cli-claude" and isinstance(model, str)
            and re.fullmatch(r"claude-(haiku|sonnet|opus)-[a-z0-9][a-z0-9.-]{0,80}", model) is not None)


def _xpedtr_manifest(raw: bytes) -> bool:
    project = tomllib.loads(raw.decode()).get("project", {})
    return (isinstance(project, dict) and project.get("name") == "xpedtr"
            and project.get("scripts", {}).get("xpedtr") == "xpedtr.cli:main")


def is_source_available(source_dir: str) -> bool:
    if not isinstance(source_dir, str) or not Path(source_dir).is_absolute():
        return False
    try:
        root = Path(source_dir).resolve(strict=True)
        manifest = root / "pyproject.toml"
        return ((root / ".git").exists() and manifest.resolve(strict=True) == manifest
                and manifest.is_file() and manifest.stat().st_size <= 16_384
                and _xpedtr_manifest(manifest.read_bytes()) and (root / "src/xpedtr/scheduler.py").is_file())
    except (OSError, RuntimeError, UnicodeError, ValueError, AttributeError):
        return False


def _prompt(kind: str, source_dir: str, facts: dict | None = None) -> str:
    if not is_source_available(source_dir):
        raise InvestigationUnavailable("The configured Xpedtr source checkout is unavailable.")
    root = Path(source_dir).resolve()
    env = {"PATH": os.defpath, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
           "GIT_NO_LAZY_FETCH": "1", "GIT_ALLOW_PROTOCOL": "", "GIT_TERMINAL_PROMPT": "0",
           "GIT_OPTIONAL_LOCKS": "0", "GIT_NO_REPLACE_OBJECTS": "1"}

    def git(*args: str) -> bytes:
        return subprocess.check_output(["git", "-C", str(root), *args], env=env, stdin=subprocess.DEVNULL,
                                       stderr=subprocess.DEVNULL, timeout=3)

    def committed_blob(name: str, limit: int) -> bytes:
        spec = f"{revision}:{name}"
        if int(git("cat-file", "-s", spec)) > limit:
            raise InvestigationUnavailable("Xpedtr source exceeds the diagnostic size limit.")
        return git("cat-file", "blob", spec)

    targets = {
        "supervisor_unavailable": ("scheduler", "Scheduler", "_wake_stopped"),
        "member_failed": ("scheduler", "Scheduler", "_watch_stop"),
        "dispatch_deferred": ("dispatch", None, "dispatch_ready"),
        "scheduler_stopped": ("scheduler", "Scheduler", "_loop"),
        "escalation_unanswered": ("service", "Service", "message_ack"),
        "operation_failed": ("service", "Service", "execute"),
    }
    module, cls, name = targets[kind]
    path = f"src/xpedtr/{module}.py"
    try:
        if Path(os.fsdecode(git("rev-parse", "--show-toplevel").rstrip(b"\n"))).resolve() != root:
            raise InvestigationUnavailable("The selected directory is not the root of the source checkout.")
        revision = git("rev-parse", "--verify", "HEAD^{commit}").strip().decode("ascii")
        if not _xpedtr_manifest(committed_blob("pyproject.toml", 16_384)):
            raise InvestigationUnavailable("The committed source is not an Xpedtr project.")
        text = committed_blob(path, 1_000_000).decode()
        body = ast.parse(text).body
        if cls:
            body = next(node.body for node in body if isinstance(node, ast.ClassDef) and node.name == cls)
        node = next(node for node in body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name)
        source = "".join(text.splitlines(keepends=True)[node.lineno - 1:node.end_lineno])
    except (OSError, subprocess.SubprocessError, ValueError, SyntaxError, StopIteration, AttributeError):
        raise InvestigationUnavailable("Cannot read the committed diagnostic source from the selected checkout.") from None
    if len(source) > 4000:
        source = source[:4000] + "\n[excerpt truncated]"
    counts = {key: facts[key] for key in ("blocked_tasks", "pending_messages", "failed_members", "open_questions")
              if isinstance(facts, dict) and type(facts.get(key)) is int and 0 <= facts[key] <= 1_000_000}
    return f"Observation: {_INCIDENTS[kind]} Counts: {json.dumps(counts)}.\nCommitted Xpedtr source ({path}, {revision[:12]}):\n{source}"


async def investigate(kind: str, *, harness: str, model: str, effort: str, source_dir: str, facts: dict | None = None) -> str:
    if kind not in _INCIDENTS:
        raise InvestigationUnavailable("No safe diagnostic is defined for this incident category.")
    if not is_model_supported(harness, model) or effort not in EFFORTS:
        raise InvestigationUnavailable("The configured investigator harness, model or effort is not supported.")
    command = shutil.which(HARNESSES[harness])
    if not command:
        raise InvestigationUnavailable("The configured diagnostic harness is not installed.")
    prompt = await asyncio.to_thread(_prompt, kind, source_dir, facts)
    if harness == "xkodr":
        from .investigator_xkodr import run
        return await run(command, model.removeprefix("xkodr:"), effort, _SYSTEM, prompt, _TIMEOUT)
    env = {key: os.environ[key] for key in ("HOME", "USER", "LOGNAME") if key in os.environ}
    env.update(PATH=os.defpath, CLAUDE_CODE_MAX_OUTPUT_TOKENS="2048", MAX_THINKING_TOKENS="0",
               CLAUDE_CODE_DISABLE_ADAPTIVE_THINKING="1", DISABLE_TELEMETRY="1")
    try:
        with tempfile.TemporaryDirectory(prefix="xpedtr-diagnostic-") as cwd:
            proc = await asyncio.create_subprocess_exec(
                command, "-p", "--safe-mode", "--restricted", "--tools", "", "--strict-mcp-config",
                "--disable-slash-commands", "--no-session-persistence", "--setting-sources", "",
                "--permission-mode", "dontAsk", "--model", model, "--effort", effort, "--max-turns", "1",
                "--max-budget-usd", str(MAX_BUDGET_USD), "--output-format", "json",
                "--system-prompt", _SYSTEM, prompt, cwd=cwd, env=env,
                stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL, start_new_session=True,
            )
            try:
                async with asyncio.timeout(_TIMEOUT):
                    try:
                        await proc.stdout.readexactly(65537)
                    except asyncio.IncompleteReadError as eof:
                        output = eof.partial
                    else:
                        raise InvestigationUnavailable("Diagnostic output exceeded its limit.")
                    if await proc.wait():
                        raise InvestigationUnavailable("The diagnostic harness failed; check its availability and login.")
            finally:
                if proc.returncode is None:
                    with suppress(ProcessLookupError):
                        os.killpg(proc.pid, signal.SIGKILL)
                    await proc.communicate()
        report = json.loads(output)
        if (not isinstance(report, dict) or report.get("subtype") != "success" or report.get("num_turns") != 1
                or not isinstance(report.get("result"), str) or not report["result"].strip()):
            raise InvestigationUnavailable("The diagnostic harness returned no usable report.")
        return report["result"].strip()[:6000]
    except TimeoutError:
        raise InvestigationUnavailable("The diagnostic harness exceeded its time limit.") from None
    except (OSError, UnicodeError, ValueError):
        raise InvestigationUnavailable("The bounded diagnostic could not be completed.") from None
