"""An ephemeral, environment-less Xkodr turn, separate from the desktop app-server."""

import asyncio
import json
import os
import signal
import stat
import tempfile
from contextlib import suppress
from pathlib import Path

from .investigator import InvestigationUnavailable


# Xkodr registers browser_panel even with browsers disabled. It cannot reach a GUI
# without host-gui/local.json in its own XKODR_HOME. Validate new versions before
# trusting this boundary: environments=[] must also omit shell, patch and file tools.
_VERIFIED_AGENTS = {"xpedtrdiag/2.10.2"}
_DISABLED = (
    "browser_use browser_use_external browser_use_full_cdp_access computer_use goals hooks image_generation "
    "in_app_browser model_router multi_agent multi_agent_v2 plugins shell_snapshot shell_tool "
    "skill_mcp_dependency_install skill_search standalone_web_search token_budget unified_exec workspace_dependencies"
).split()


def _short_lived_login(home: Path, credential) -> Path:
    source = Path(os.environ.get("XKODR_HOME") or Path.home() / ".xkodr") / "auth.json"
    with os.fdopen(os.open(source, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_size > 65536
                or info.st_mode & 0o077):
            raise InvestigationUnavailable("Xkodr needs a private native subscription login.")
        login = json.loads(stream.read(65537))
    if not isinstance(login, dict) or login.get("auth_mode") != "chatgpt" or login.get("OPENAI_API_KEY"):
        raise InvestigationUnavailable("The investigator requires Xkodr's ChatGPT login; API key fallback is disabled.")
    tokens = login.get("tokens")
    keys = ("id_token", "access_token", "account_id")
    if not isinstance(tokens, dict) or not all(isinstance(tokens.get(k), str) and tokens[k] for k in keys):
        raise InvestigationUnavailable("The Xkodr subscription login is unavailable.")
    output = home / "auth.json"
    json.dump({"auth_mode": "chatgpt", "tokens": {k: tokens[k] for k in keys} | {"refresh_token": ""},
               "last_refresh": login.get("last_refresh")}, credential)
    credential.seek(0)
    output.symlink_to(f"/dev/fd/{credential.fileno()}")
    return output


async def run(command: str, model: str, effort: str, system: str, prompt: str, timeout: int) -> str:
    with tempfile.TemporaryDirectory(prefix="xpedtr-xkodr-diagnostic-") as temporary:
        root = Path(temporary).resolve()
        home, cwd = root / ".xkodr", root / "work"
        home.mkdir()
        cwd.mkdir()
        config = ['web_search="disabled"', 'project_doc_max_bytes=0', 'history.persistence="none"',
                  'cli_auth_credentials_store="file"', 'forced_login_method="chatgpt"',
                  f'model_reasoning_effort="{effort}"']
        argv = [arg for feature in _DISABLED for arg in ("--disable", feature)]
        argv.extend(arg for item in config for arg in ("-c", item))
        try:
            with tempfile.TemporaryFile("w+") as credential:
                auth = _short_lived_login(home, credential)
                process = await asyncio.create_subprocess_exec(
                    command, "app-server", "--stdio", *argv, cwd=cwd,
                    env={"HOME": str(root), "XKODR_HOME": str(home), "PATH": os.defpath},
                    stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.DEVNULL, start_new_session=True, limit=65536,
                    pass_fds=(credential.fileno(),),
                )
            try:
                async with asyncio.timeout(timeout):
                    return await _turn(process, auth, cwd, model, effort, system, prompt)
            finally:
                if process.returncode is None:
                    with suppress(ProcessLookupError):
                        os.killpg(process.pid, signal.SIGKILL)
                    await process.communicate()
        except TimeoutError:
            raise InvestigationUnavailable("The Xkodr diagnostic exceeded its time limit.") from None
        except (OSError, ValueError, UnicodeError, KeyError, TypeError):
            raise InvestigationUnavailable("The private Xkodr diagnostic could not start or complete.") from None


async def _turn(process, auth, cwd, model, effort, system, prompt):
    async def send(value):
        process.stdin.write(json.dumps(value).encode() + b"\n")
        await process.stdin.drain()

    remaining = 1_000_000

    async def receive():
        nonlocal remaining
        line = await process.stdout.readline()
        remaining -= len(line)
        if not line or remaining < 0:
            raise InvestigationUnavailable("The Xkodr diagnostic exceeded its output limit or ended early.")
        message = json.loads(line)
        if not isinstance(message, dict) or "error" in message or message.get("method") == "error":
            raise InvestigationUnavailable("The native Xkodr diagnostic failed; inspect harness availability and login.")
        if "id" in message and "method" in message:
            raise InvestigationUnavailable("The diagnostic requested interaction; operator review is required.")
        return message

    async def request(number, method, params):
        await send({"id": number, "method": method, "params": params})
        while True:
            message = await receive()
            if message.get("id") == number:
                return message["result"]

    info = await request(1, "initialize", {"clientInfo": {"name": "xpedtrdiag", "version": "1"},
                                           "capabilities": {"experimentalApi": True}})
    if str(info.get("userAgent", "")).partition(" ")[0] not in _VERIFIED_AGENTS:
        raise InvestigationUnavailable("Isolated diagnostics require verified Xkodr 2.10.2. Check for an Xpedtr compatibility update.")
    await send({"method": "initialized"})
    bounds = {"model": model, "modelProvider": "openai", "requireModelProvider": True,
              "environments": [], "runtimeWorkspaceRoots": [], "approvalPolicy": "never"}
    thread = await request(2, "thread/start", bounds | {
        "cwd": str(cwd), "ephemeral": True, "sandbox": "read-only", "baseInstructions": system,
        "allowProviderModelFallback": False, "dynamicTools": [], "selectedCapabilityRoots": [],
    })
    auth.unlink()
    if (thread.get("model") != model or thread.get("modelProvider") != "openai"
            or thread.get("reasoningEffort") != effort or thread.get("approvalPolicy") != "never"
            or thread.get("sandbox") != {"type": "readOnly", "networkAccess": False}
            or thread.get("runtimeWorkspaceRoots") != [] or thread.get("instructionSources") != []):
        raise InvestigationUnavailable("Xkodr did not confirm the requested diagnostic isolation.")
    thread_id = thread["thread"]["id"]
    servers = await request(3, "mcpServerStatus/list", {"threadId": thread_id})
    if servers.get("data") != [] or servers.get("nextCursor"):
        raise InvestigationUnavailable("Xkodr offered unexpected integrations; diagnostic refused.")
    await request(4, "turn/start", bounds | {"threadId": thread_id, "effort": effort,
                                            "input": [{"type": "text", "text": prompt}]})
    report = ""
    while True:
        message = await receive()
        method = message.get("method")
        params = message.get("params", {})
        if method in {"item/started", "item/completed"}:
            item = params["item"]
            if item.get("type") not in {"userMessage", "reasoning", "agentMessage"}:
                raise InvestigationUnavailable("Xkodr attempted a non-text action. The diagnostic was stopped.")
            if method == "item/completed" and item["type"] == "agentMessage":
                report = str(item.get("text") or "").strip()[:6000]
        if method == "turn/completed":
            if params["turn"].get("status") == "completed" and report:
                return report
            raise InvestigationUnavailable("Xkodr returned no usable diagnostic report.")
