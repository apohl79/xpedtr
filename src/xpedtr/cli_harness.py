"""Drive Claude Code and Codex through their native CLIs.

Each turn is one non-interactive CLI process. The conversation lives in the
harness's own store, so every session can be reopened in the harness UI.
"""
from __future__ import annotations

import asyncio
import getpass
import json
import os
import signal
import subprocess
import uuid
from collections.abc import Awaitable, Callable, Sequence
from pathlib import Path
from typing import Any


CLI_KINDS = ("cli-claude", "cli-codex")
RESUME_TEMPLATES = {"cli-claude": "{command} --resume {{session_id}}", "cli-codex": "{command} resume {{session_id}}"}
_SECRET_PARTS = ("TOKEN", "SECRET", "PASSWORD", "API_KEY")
_CLAUDE_MODES = {"yolo": "bypassPermissions", "guarded": "acceptEdits", "ask": "default"}
_CODEX_SANDBOX = {"guarded": "workspace-write", "ask": "read-only"}


MAX_PROMPT_CHARS = 100_000


class CLIHarnessError(RuntimeError):
    pass


class CLIConnectFailed(CLIHarnessError):
    """The provider refused the connection before the CLI reported any work."""


UpdateHandler = Callable[[dict[str, Any]], Awaitable[None]]


def resume_template(kind: str, command: str) -> str:
    return RESUME_TEMPLATES[kind].format(command=command)


def _env(allowlist: Sequence[str]) -> dict[str, str]:
    env = {name: os.environ[name] for name in allowlist
           if name in os.environ and not any(part in name.upper() for part in _SECRET_PARTS)}
    # The macOS keychain lookup behind the harness login needs the account name.
    user = env.get("USER") or env.get("LOGNAME") or getpass.getuser()
    env.setdefault("USER", user)
    env.setdefault("LOGNAME", user)
    return env


class CLIHarness:
    """Same surface the scheduler uses for ACPClient, backed by per-turn CLI runs."""

    def __init__(
        self,
        kind: str,
        command: str,
        args: Sequence[str],
        *,
        cwd: str,
        env_allowlist: Sequence[str],
        permission_mode: str = "ask",
        mcp_env: dict[str, str] | None = None,
        update: UpdateHandler | None = None,
        turn_timeout: float = 3600,
        instructions: str | None = None,
        session_name: str | None = None,
    ) -> None:
        if kind not in CLI_KINDS:
            raise CLIHarnessError(f"unsupported CLI harness kind: {kind}")
        if permission_mode not in ("yolo", "guarded", "ask"):
            raise CLIHarnessError("invalid permission mode")
        self.kind = kind
        self.command = command
        self.args = list(args)
        self.cwd = str(Path(cwd).resolve())
        self.env = _env(env_allowlist)
        self.permission_mode = permission_mode
        self.mcp_env = dict(mcp_env or {})
        self.instructions = instructions
        self.session_name = session_name
        self.update = update
        self.turn_timeout = turn_timeout
        self.process: asyncio.subprocess.Process | None = None
        self.session_id: str | None = None
        self.model: str | None = None
        self.effort: str | None = None
        self.mcp: tuple[str | None, list[str]] | None = None
        self.turn_started = False
        self.prompt_lock = asyncio.Lock()
        self.closed = False

    async def start(self) -> dict[str, Any]:
        if self.kind == "cli-claude" and self.session_name:
            # Older Claude CLIs must still be able to run unnamed sessions.
            try:
                help_text = await asyncio.to_thread(
                    subprocess.check_output, [self.command, *self.args, "--help"], env=self.env,
                    cwd=self.cwd, stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5,
                )
            except (OSError, subprocess.SubprocessError):
                help_text = b""
            if b"--name <name>" not in help_text:
                self.session_name = None
        return {}

    async def open_session(
        self,
        *,
        mcp_stdio_command: str | None,
        mcp_stdio_args: Sequence[str] = (),
        mcp_http_url: str | None = None,
        mcp_http_headers: dict[str, str] | None = None,
        session_id: str | None = None,
        model: str | None = None,
        provider: str | None = None,
        effort: str | None = None,
    ) -> str:
        self.model = model
        self.effort = effort
        self.mcp = (mcp_stdio_command, list(mcp_stdio_args))
        if session_id is not None:
            self.session_id = session_id
            self.turn_started = True
            return session_id
        self.session_id = str(uuid.uuid4()) if self.kind == "cli-claude" else None
        await self.prompt("Xpedtr session start. Reply with the single word READY.")
        assert self.session_id is not None
        return self.session_id

    def _argv(self, text: str) -> list[str]:
        text = text.replace("\x00", "")
        if len(text) > MAX_PROMPT_CHARS:
            text = text[:MAX_PROMPT_CHARS] + "\n[truncated by Xpedtr]"
        assert self.mcp is not None
        mcp_command, mcp_args = self.mcp
        if self.kind == "cli-claude":
            servers = {"xpedtr": {"command": mcp_command, "args": mcp_args, "env": self.mcp_env}} if mcp_command else {}
            config = json.dumps({"mcpServers": servers})
            argv = [self.command, *self.args, "-p", "--output-format", "stream-json", "--verbose",
                    *(["--name", self.session_name] if self.session_name else []),
                    *(["--model", self.model] if self.model else []),
                    *(["--effort", self.effort] if self.effort else []), "--mcp-config", config, "--strict-mcp-config",
                    "--permission-mode", _CLAUDE_MODES[self.permission_mode], "--allowedTools", "mcp__xpedtr",
                    *(["--append-system-prompt", self.instructions] if self.instructions else [])]
            argv += ["--resume", self.session_id] if self.turn_started else ["--session-id", self.session_id]
            return [*argv, "--", text]
        sandbox = ["--dangerously-bypass-approvals-and-sandbox"] if self.permission_mode == "yolo" else [
            "-c", f'sandbox_mode="{_CODEX_SANDBOX[self.permission_mode]}"', "-c", 'approval_policy="never"']
        argv = [self.command, *self.args, "exec"]
        if self.turn_started:
            argv += ["resume"]
        argv += ["--json", "--skip-git-repo-check", *(["-m", self.model] if self.model else []),
                 *(["-c", f"model_reasoning_effort={json.dumps(self.effort)}"] if self.effort else []),
                 *(["-c", f"developer_instructions={json.dumps(self.instructions)}"] if self.instructions else []), *sandbox]
        if mcp_command:
            argv += ["-c", f"mcp_servers.xpedtr.command={json.dumps(mcp_command)}",
                     "-c", f"mcp_servers.xpedtr.args={json.dumps(mcp_args)}",
                     "-c", 'mcp_servers.xpedtr.default_tools_approval_mode="approve"']
            if self.mcp_env:
                table = ", ".join(f"{json.dumps(key)} = {json.dumps(value)}" for key, value in self.mcp_env.items())
                argv += ["-c", f"mcp_servers.xpedtr.env={{{table}}}"]
        if self.turn_started:
            argv += [self.session_id]
        return [*argv, "--", text]

    async def prompt(self, text: str) -> dict[str, Any]:
        async with self.prompt_lock:
            if self.closed or self.mcp is None:
                raise CLIHarnessError("session is not open")
            process = await asyncio.create_subprocess_exec(
                *self._argv(text), cwd=self.cwd, env=self.env, stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                start_new_session=True, limit=16 * 1024 * 1024,
            )
            self.process = process
            stderr = asyncio.create_task(_stderr_connection_error(process.stderr))
            try:
                observed, failure, progress = await asyncio.wait_for(self._read(process), self.turn_timeout)
                await asyncio.wait_for(process.wait(), 30)
                stderr_reason = await asyncio.wait_for(stderr, 5)
            except BaseException:
                self._kill(process)
                await process.wait()
                raise
            finally:
                stderr.cancel()
                await asyncio.gather(stderr, return_exceptions=True)
                self.process = None
            if observed and self.session_id and self.session_id != observed:
                raise CLIHarnessError("harness reported a different session id")
            if failure is not None or process.returncode != 0 or observed is None:
                if failure and not progress and any(marker in failure.lower() for marker in (
                    "connection refused", "econnrefused", "could not resolve host", "enotfound", "enetunreach",
                )):
                    if observed and self.session_id in (None, observed):
                        self.session_id = observed
                    raise CLIConnectFailed(failure)
                if stderr_reason and failure in (None, "harness ended without completing the turn"):
                    raise CLIHarnessError(f"CLI transport error: {stderr_reason}; turn outcome unknown")
                raise CLIHarnessError(failure or "harness turn failed")
            if self.session_id is None:
                self.session_id = observed
            self.turn_started = True
            return {"stopReason": "end_turn"}

    async def _read(self, process: asyncio.subprocess.Process) -> tuple[str | None, str | None, bool]:
        assert process.stdout is not None
        session: str | None = None
        failure: str | None = None
        completed = False
        progress = False
        async for line in process.stdout:
            try:
                event = json.loads(line)
            except ValueError:
                progress = True
                continue
            if not isinstance(event, dict):
                progress = True
                continue
            kind = event.get("type")
            if self.kind == "cli-claude":
                if kind == "system" and event.get("subtype") == "init" and isinstance(event.get("session_id"), str):
                    session = event["session_id"]
                elif kind == "result":
                    completed = True
                    if event.get("is_error"):
                        failure = _reason(event.get("result"))
                else:
                    progress = True
            else:
                if kind == "thread.started" and isinstance(event.get("thread_id"), str):
                    session = event["thread_id"]
                elif kind == "turn.completed":
                    completed = True
                elif kind == "turn.failed":
                    failure = _reason((event.get("error") or {}).get("message"))
                elif kind != "turn.started":
                    progress = True
            if self.update is not None:
                await self.update(event)
        if not completed and failure is None:
            failure = "harness ended without completing the turn"
        return session, failure, progress

    @staticmethod
    def _kill(process: asyncio.subprocess.Process) -> None:
        if process.returncode is None:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass

    async def close(self) -> None:
        self.closed = True
        if self.process is not None:
            self._kill(self.process)


async def _stderr_connection_error(stream: asyncio.StreamReader) -> str | None:
    # CLI logs may contain credentials or task content. Retain only a known error category.
    markers = (b"connection refused", b"connection reset", b"connection timed out", b"connection closed",
               b"stream disconnected", b"error sending request for url", b"econnreset", b"econnrefused",
               b"etimedout", b"network is unreachable", b"could not resolve host", b"enotfound")
    previous = b""
    reason = None
    while chunk := await stream.read(8192):
        data = previous + chunk.lower()
        reason = next((marker.decode() for marker in markers if marker in data), reason)
        previous = data[-32:]
    return reason


def _reason(message: Any) -> str:
    """The harness's own error text, so callers see why a turn failed."""
    text = message if isinstance(message, str) else ""
    try:
        nested = json.loads(text)
        text = (nested.get("error") or {}).get("message") or text
    except (ValueError, AttributeError):
        pass
    text = " ".join(text.split())
    return f"harness reported an error: {text[:400]}" if text else "harness reported an error"


def event_text(event: dict[str, Any]) -> str:
    """Assistant text carried by one stream event, or an empty string."""
    kind = event.get("type")
    if kind == "assistant":
        content = (event.get("message") or {}).get("content")
        if isinstance(content, list):
            return "".join(part.get("text", "") for part in content if isinstance(part, dict) and part.get("type") == "text")
    item = event.get("item")
    if kind == "item.completed" and isinstance(item, dict) and item.get("type") == "agent_message":
        return item.get("text") if isinstance(item.get("text"), str) else ""
    return ""


def verify_native_continuation(
    kind: str, command: str, args: Sequence[str], env_allowlist: Sequence[str], model: str | None,
    *, workdir: str, timeout: float = 300,
) -> str | None:
    """Prove the stored id reopens the same conversation. Returns an error or None."""
    word = "XPEDTR" + uuid.uuid4().hex[:10].upper()
    answers: list[str] = []

    async def collect(event: dict[str, Any]) -> None:
        answers.append(event_text(event))

    async def run() -> str | None:
        first = CLIHarness(kind, command, args, cwd=workdir, env_allowlist=env_allowlist,
                           permission_mode="ask", turn_timeout=timeout)
        session = await first.open_session(mcp_stdio_command=None, model=model)
        first.update = collect
        await first.prompt(f"Remember the code word {word}. Reply with OK only.")
        second = CLIHarness(kind, command, args, cwd=workdir, env_allowlist=env_allowlist,
                            permission_mode="ask", update=collect, turn_timeout=timeout)
        await second.open_session(mcp_stdio_command=None, model=model, session_id=session)
        answers.clear()
        await second.prompt("What was the code word? Reply with the word only.")
        return None if word in "".join(answers) else "resumed session did not recall earlier context"

    try:
        return asyncio.run(run())
    except (CLIHarnessError, OSError, asyncio.TimeoutError) as error:
        return f"{type(error).__name__}: {error}"


def verify_acp_native_continuation(
    command: str, args: Sequence[str], env_allowlist: Sequence[str], model: str | None, provider: str | None,
    resume_command: str, *, workdir: str, timeout: float = 120,
) -> str | None:
    """Create an ACP session with a sentinel, then prove the harness's own UI reopens it with that context."""
    import fcntl, pty, select, shlex, struct, termios, time
    from .acp import ACPClient, ACPError

    word = "XPEDTR" + uuid.uuid4().hex[:10].upper()

    async def create() -> str:
        async def update(_: dict[str, Any]) -> None:
            return None

        async def permission(_: dict[str, Any]) -> None:
            return None

        client = ACPClient(command, args, cwd=workdir, env_allowlist=env_allowlist, permission=permission, update=update)
        try:
            await asyncio.wait_for(client.start(), 30)
            session = await asyncio.wait_for(client.open_session(
                mcp_stdio_command=None, mcp_stdio_args=[], model=model, provider=provider), 60)
            await asyncio.wait_for(client.prompt(f"Remember the code word {word}. Reply with OK only."), timeout)
            return session
        finally:
            await client.close()

    try:
        session = asyncio.run(create())
    except (ACPError, OSError, asyncio.TimeoutError) as error:
        return f"{type(error).__name__}: {error}"
    argv = shlex.split(resume_command.replace("{session_id}", shlex.quote(session)))
    # No fork(): this runs in a thread of the multithreaded daemon, where a forked child can hang before exec.
    fd, slave = pty.openpty()
    try:
        child = subprocess.Popen(
            argv, cwd=workdir, env={**_env(env_allowlist), "TERM": "xterm-256color"},
            stdin=slave, stdout=slave, stderr=slave, start_new_session=True,
        )
    finally:
        os.close(slave)
    fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", 50, 160, 0, 0))
    seen, deadline = b"", time.monotonic() + 30
    try:
        while time.monotonic() < deadline and word.encode() not in seen:
            ready, _, _ = select.select([fd], [], [], 0.5)
            if ready:
                try:
                    chunk = os.read(fd, 65536)
                except OSError:
                    break
                if not chunk:
                    break
                seen += chunk
    finally:
        try:
            os.killpg(child.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            child.kill()
        child.wait()
        os.close(fd)
    return None if word.encode() in seen else "the harness's own UI did not show the earlier conversation"


def _which(name: str) -> str:
    import shutil
    found = shutil.which(name)
    if found is None:
        raise OSError(f"{name} not found")
    return found
