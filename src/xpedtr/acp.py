from __future__ import annotations

import asyncio
import json
import os
import re
from collections.abc import Awaitable, Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from . import __version__


class ACPError(RuntimeError):
    pass


class ACPNotSent(ACPError):
    """The request did not reach the output stream."""


class ACPRequestError(ACPError):
    def __init__(self, error: Any):
        super().__init__(f"ACP request failed: {error}")
        self.code = error.get("code") if isinstance(error, dict) else None
        self.message = error.get("message") if isinstance(error, dict) else None


PermissionHandler = Callable[[dict[str, Any]], Awaitable[str | None]]
UpdateHandler = Callable[[dict[str, Any]], Awaitable[None]]


def split_model_value(value: Any) -> tuple[str | None, str | None]:
    """A model option value is either a model slug or a JSON [provider, model] pair."""
    if isinstance(value, str) and value.startswith("["):
        try:
            pair = json.loads(value)
        except ValueError:
            return None, value
        if isinstance(pair, list) and len(pair) == 2 and all(isinstance(item, str) and item for item in pair):
            return pair[0], pair[1]
    return None, value if isinstance(value, str) else None


class ACPClient:
    """One ACP stdio connection. The caller owns authorization and persistence."""

    def __init__(
        self,
        command: str,
        args: Sequence[str],
        *,
        cwd: str,
        env_allowlist: Sequence[str],
        permission: PermissionHandler,
        update: UpdateHandler,
        observe: Callable[[dict[str, Any]], None] | None = None,
        xkodr_role: str | None = None,
        xkodr_session_name: str | None = None,
        check_role_version: bool = True,
    ) -> None:
        if xkodr_role is not None and (not isinstance(xkodr_role, str) or len(xkodr_role.encode("utf-8")) > 10_000):
            raise ACPError("Xkodr role instructions must be text of at most 10,000 UTF-8 bytes")
        self.check_role_version = check_role_version
        self.xkodr_session_name = xkodr_session_name
        self.xkodr_role = xkodr_role
        self.command = command
        self.args = list(args)
        self.cwd = str(Path(cwd).resolve())
        self.env = {name: os.environ[name] for name in env_allowlist if name in os.environ}
        self.permission = permission
        self.update = update
        self.observe = observe
        self.process: asyncio.subprocess.Process | None = None
        self.reader: asyncio.Task[None] | None = None
        self.usage_worker: asyncio.Task[None] | None = None
        self.usage_updates: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=128)
        self.handlers: set[asyncio.Task[None]] = set()
        self.pending: dict[int, asyncio.Future[Any]] = {}
        self.write_lock = asyncio.Lock()
        self.close_lock = asyncio.Lock()
        self.closed = False
        self.next_id = 0
        self.capabilities: dict[str, Any] = {}
        self.session_id: str | None = None
        self.prompt_lock = asyncio.Lock()
        self.expected_model: str | None = None
        self.expected_provider: str | None = None
        self.read_error: str | None = None
        self.model_error: str | None = None
        self.prompt_request_id: int | None = None
        self.pending_config_update: tuple[str, dict[str, Any]] | None = None
        self.pending_config_ambiguous = False

    async def start(self) -> dict[str, Any]:
        if self.process is not None:
            raise ACPError("ACP process already started")
        self.process = await asyncio.create_subprocess_exec(
            self.command,
            *self.args,
            cwd=self.cwd,
            env=self.env,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            limit=16 * 1024 * 1024,
        )
        self.reader = asyncio.create_task(self._read())
        self.usage_worker = asyncio.create_task(self._process_usage())
        try:
            result = await self.request(
                "initialize",
                {
                    "protocolVersion": 1,
                    "clientCapabilities": {},
                    "clientInfo": {"name": "xpedtr", "version": __version__},
                },
            )
            if not isinstance(result, dict) or result.get("protocolVersion") != 1:
                raise ACPError("unsupported ACP protocol version")
            capabilities = result.get("agentCapabilities", {})
            if not isinstance(capabilities, dict):
                raise ACPError("invalid ACP agent capabilities")
            if self.xkodr_role is not None and self.check_role_version:
                identity = capabilities.get("_meta", {}).get("xkodr/sessionIdentity", {})
                agent = identity.get("appServer", {}).get("userAgent", "")
                version = re.match(r"^[^/\s]+/(\d+)\.(\d+)\.(\d+)(?:\s|$)", agent)
                if not version or tuple(map(int, version.groups())) < (2, 11, 0):
                    raise ACPError("Xkodr role instructions require an app-server running Xkodr 2.11.0 or later")
            self.capabilities = capabilities
            return result
        except BaseException:
            await self.close()
            raise

    async def open_session(
        self,
        *,
        mcp_stdio_command: str | None,
        mcp_stdio_args: Sequence[str] = (),
        mcp_http_url: str | None = None,
        mcp_http_headers: Mapping[str, str] | None = None,
        session_id: str | None = None,
        model: str | None = None,
        provider: str | None = None,
        effort: str | None = None,
    ) -> str:
        if mcp_http_url and self.capabilities.get("mcpCapabilities", {}).get("http"):
            server: dict[str, Any] | None = {
                "type": "http",
                "name": "xpedtr",
                "url": mcp_http_url,
                "headers": [
                    {"name": name, "value": value}
                    for name, value in (mcp_http_headers or {}).items()
                ],
            }
        elif mcp_stdio_command is None:
            server = None
        else:
            server = {
                "name": "xpedtr",
                "command": mcp_stdio_command,
                "args": list(mcp_stdio_args),
                "env": [],
            }
        params: dict[str, Any] = {"cwd": self.cwd, "mcpServers": [server] if server else []}
        if self.xkodr_role is not None:
            params["_meta"] = {"xkodr/roleInstructions": self.xkodr_role}
        if self.xkodr_session_name is not None:
            params.setdefault("_meta", {})["xkodr/sessionName"] = self.xkodr_session_name
        if session_id is not None:
            if not self.capabilities.get("loadSession"):
                raise ACPError("agent does not support session/load")
            params["sessionId"] = session_id
            result = await self.request("session/load", params)
            self.session_id = session_id
        else:
            result = await self.request("session/new", params)
            if not isinstance(result, dict) or not isinstance(result.get("sessionId"), str) or not result["sessionId"]:
                raise ACPError("agent returned an invalid session id")
            self.session_id = result["sessionId"]
        if model is not None:
            await self._select_model(result, model, provider)
        if effort is not None:
            await self._select_effort(result, effort)
        return self.session_id

    async def _select_effort(self, result: Any, effort: str) -> None:
        options = result.get("configOptions") if isinstance(result, dict) else None
        option = next((o for o in options or [] if isinstance(o, dict) and o.get("category") in ("thought_level", "effort", "reasoning")), None)
        if option is None:
            raise ACPError("agent does not report an effort setting")
        values = [c.get("value") for c in option.get("options", []) if isinstance(c, dict)]
        if effort not in values:
            raise ACPError("selected effort is unavailable")
        if option.get("currentValue") != effort:
            await self.request("session/set_config_option", {"sessionId": self.session_id, "configId": option["id"], "value": effort})

    @staticmethod
    def _choice_values(option: dict[str, Any]) -> list[Any]:
        values: list[Any] = []
        for choice in option.get("options", []) or []:
            if isinstance(choice, dict):
                values.append(choice.get("value"))
                if isinstance(choice.get("options"), list):
                    values.extend(item.get("value") for item in choice["options"] if isinstance(item, dict))
        return values

    def _model_option(self, result: Any) -> dict[str, Any]:
        options = result.get("configOptions") if isinstance(result, dict) else None
        if not isinstance(options, list):
            raise ACPError("agent did not report model configuration")
        for option in options:
            if isinstance(option, dict) and option.get("category") == "model":
                if option.get("type") != "select" or not isinstance(option.get("id"), str):
                    raise ACPError("invalid agent model configuration")
                return option
        raise ACPError("agent did not report model configuration")

    def _provider_option(self, result: Any) -> dict[str, Any] | None:
        options = result.get("configOptions") if isinstance(result, dict) else None
        if not isinstance(options, list):
            raise ACPError("agent did not report model configuration")
        providers = [
            option for option in options
            if isinstance(option, dict) and option.get("id") == "provider"
            and option.get("category") in ("model_config", "_provider")
        ]
        if len(providers) > 1 or (providers and providers[0].get("type") != "select"):
            raise ACPError("invalid agent provider configuration")
        return providers[0] if providers else None

    def _check_pair(self, result: Any, model: str, provider: str | None) -> None:
        option = self._model_option(result)
        pair_provider, current_model = split_model_value(option.get("currentValue"))
        if current_model != model:
            raise ACPError("agent did not confirm selected model")
        if pair_provider is not None:
            # The agent pairs each model with its provider in one value; that pairing is the provider confirmation.
            if provider is not None and pair_provider != provider:
                raise ACPError("agent did not confirm selected provider")
            return
        option = self._provider_option(result)
        if option is None and provider is not None:
            raise ACPError("agent did not report provider configuration")
        if option is not None and (provider is None or option.get("currentValue") != provider):
            raise ACPError("agent did not confirm selected provider")

    async def _select_model(self, result: Any, model: str, provider: str | None) -> None:
        if not isinstance(model, str) or not model:
            raise ACPError("selected model is required")
        if provider is not None and (not isinstance(provider, str) or not provider):
            raise ACPError("selected provider is invalid")
        provider_option = self._provider_option(result)
        paired = any(split_model_value(v)[0] for v in self._choice_values(self._model_option(result)))
        if paired:
            provider_option = None
            if provider is None:
                known = {split_model_value(v)[0] for v in self._choice_values(self._model_option(result)) if split_model_value(v)[1] == model}
                if len(known) != 1:
                    raise ACPError("selected provider is required")
                provider = known.pop()
        if provider_option is not None and provider is None:
            raise ACPError("selected provider is required")
        if provider_option is None and provider is not None and not paired:
            raise ACPError("agent did not report provider configuration")
        for key, value in (("provider", None if paired else provider), ("model", json.dumps([provider, model], separators=(",", ":")) if paired else model)):
            if value is None:
                continue
            option = self._provider_option(result) if key == "provider" else self._model_option(result)
            if option is None:
                raise ACPError(f"agent did not report {key} configuration")
            if option.get("currentValue") == value:
                continue
            choices = option.get("options")
            if not isinstance(choices, list):
                raise ACPError(f"agent did not report {key} choices")
            values = []
            for choice in choices:
                if isinstance(choice, dict):
                    values.append(choice.get("value"))
                    if isinstance(choice.get("options"), list):
                        values.extend(item.get("value") for item in choice["options"] if isinstance(item, dict))
            if value not in values:
                raise ACPError(f"selected {key} is unavailable" + (f" ({model} is not offered for provider {provider})" if paired else ""))
            self.pending_config_update = None
            self.pending_config_ambiguous = False
            result = await self.request("session/set_config_option", {
                "sessionId": self.session_id, "configId": option["id"], "value": value,
            })
        self._check_pair(result, model, provider)
        if self.pending_config_ambiguous:
            raise ACPError("agent sent ambiguous model updates during setup")
        if self.pending_config_update and self.pending_config_update[0] == self.session_id:
            self._check_pair(self.pending_config_update[1], model, provider)
        self.expected_model = model
        self.expected_provider = provider

    async def prompt(self, text: str) -> dict[str, Any]:
        async with self.prompt_lock:
            if self.session_id is None:
                raise ACPError("ACP session is not open")
            if self.model_error is not None:
                raise ACPError(self.model_error)
            try:
                result = await self.request(
                    "session/prompt",
                    {
                        "sessionId": self.session_id,
                        "prompt": [{"type": "text", "text": text}],
                    },
                )
            except asyncio.CancelledError:
                await self.close()
                raise
            if not isinstance(result, dict) or not isinstance(result.get("stopReason"), str):
                raise ACPError("agent returned an invalid prompt result")
            return result

    async def request(self, method: str, params: dict[str, Any]) -> Any:
        if self.closed:
            raise ACPNotSent("ACP process is not running")
        if self.read_error:
            raise ACPNotSent(self.read_error)
        self.next_id += 1
        request_id = self.next_id
        future = asyncio.get_running_loop().create_future()
        self.pending[request_id] = future
        if method == "session/prompt":
            self.prompt_request_id = request_id
        try:
            await self._write(
                {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params}
            )
            return await future
        finally:
            if self.prompt_request_id == request_id:
                self.prompt_request_id = None
            self.pending.pop(request_id, None)

    async def _write(self, message: dict[str, Any]) -> None:
        async with self.write_lock:
            if self.process is None or self.process.stdin is None or self.process.returncode is not None:
                raise ACPNotSent("ACP process is not running")
            self.process.stdin.write((json.dumps(message, separators=(",", ":")) + "\n").encode())
            try:
                await self.process.stdin.drain()
            except (BrokenPipeError, ConnectionResetError) as error:
                raise ACPError("ACP process closed its input") from error

    async def _read(self) -> None:
        assert self.process is not None and self.process.stdout is not None
        error = "ACP process exited"
        try:
            while line := await self.process.stdout.readline():
                message = json.loads(line)
                if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
                    raise ValueError("invalid JSON-RPC message")
                if "method" in message:
                    if (
                        message["method"] == "session/update"
                        and isinstance(message.get("params"), dict)
                        and isinstance(message["params"].get("sessionId"), str)
                        and isinstance(message["params"].get("update"), dict)
                        and message["params"]["update"].get("sessionUpdate") == "config_option_update"
                    ):
                        session = message["params"]["sessionId"]
                        update = message["params"]["update"]
                        if self.session_id is None:
                            if self.pending_config_update and self.pending_config_update[0] != session:
                                self.pending_config_ambiguous = True
                            else:
                                self.pending_config_update = (session, update)
                        elif session == self.session_id:
                            self.pending_config_update = (session, update)
                        if session == self.session_id and self.expected_model is not None:
                            try:
                                self._check_pair(update, self.expected_model, self.expected_provider)
                            except ACPError:
                                self.model_error = "agent changed or stopped reporting the selected model or provider"
                                pending = self.pending.get(self.prompt_request_id)
                                if pending is not None and not pending.done():
                                    pending.set_exception(ACPError(self.model_error))
                                if self.process is not None and self.process.returncode is None:
                                    self.process.terminate()
                    params = message.get("params")
                    if (self.observe is not None and message["method"] == "session/update"
                            and "id" not in message and isinstance(params, dict)):
                        self.observe(params)
                    if (
                        message["method"] == "session/update"
                        and "id" not in message
                        and isinstance(params, dict)
                        and isinstance(params.get("update"), dict)
                        and params["update"].get("sessionUpdate") == "usage_update"
                    ):
                        try:
                            self.usage_updates.put_nowait(params)
                        except asyncio.QueueFull:
                            raise ValueError("ACP usage update queue exceeded its limit")
                    else:
                        handler = asyncio.create_task(self._handle(message))
                        self.handlers.add(handler)
                        handler.add_done_callback(self.handlers.discard)
                elif "id" in message:
                    future = self.pending.get(message["id"])
                    if future is not None and not future.done():
                        if "error" in message:
                            future.set_exception(ACPRequestError(message["error"]))
                        elif "result" in message:
                            future.set_result(message["result"])
                        else:
                            future.set_exception(ACPError("invalid ACP response"))
        except (ValueError, UnicodeDecodeError, asyncio.LimitOverrunError) as exc:
            error = f"invalid ACP output: {exc}"
            if self.process.returncode is None:
                try:
                    self.process.kill()
                except ProcessLookupError:
                    pass
        finally:
            self.read_error = error
            for future in tuple(self.pending.values()):
                if not future.done():
                    future.set_exception(ACPError(error))

    async def _process_usage(self) -> None:
        while True:
            params = await self.usage_updates.get()
            try:
                await self.update(params)
            except Exception:
                for future in tuple(self.pending.values()):
                    if not future.done():
                        future.set_exception(ACPError("ACP usage update handler failed"))
                if self.process is not None and self.process.returncode is None:
                    try:
                        self.process.kill()
                    except ProcessLookupError:
                        pass
                return
            finally:
                self.usage_updates.task_done()

    async def _handle(self, message: dict[str, Any]) -> None:
        method, params = message.get("method"), message.get("params", {})
        request_id = message.get("id")
        if method == "session/update" and request_id is None:
            await self.update(params)
            return
        if request_id is None:
            return
        if method != "session/request_permission":
            await self._write(
                {"jsonrpc": "2.0", "id": request_id, "error": {"code": -32601, "message": "Method not found"}}
            )
            return
        try:
            if not isinstance(params, dict) or params.get("sessionId") != self.session_id:
                raise ValueError("permission request for an unknown session")
            choice = await self.permission(params)
            valid = {
                option.get("optionId")
                for option in params.get("options", [])
                if isinstance(option, dict) and isinstance(option.get("optionId"), str)
            }
            outcome = (
                {"outcome": "selected", "optionId": choice}
                if choice in valid
                else {"outcome": "cancelled"}
            )
        except Exception:
            outcome = {"outcome": "cancelled"}
        await self._write({"jsonrpc": "2.0", "id": request_id, "result": {"outcome": outcome}})

    async def close(self) -> None:
        async with self.close_lock:
            process = self.process
            if process is None or self.closed:
                return
            self.closed = True
            if self.session_id is not None and self.prompt_lock.locked() and process.stdin is not None:
                # Without this the shared app-server keeps the turn running and refuses the next resume of the thread.
                try:
                    await self._write({"jsonrpc": "2.0", "method": "session/cancel", "params": {"sessionId": self.session_id}})
                    await asyncio.sleep(0.5)
                except Exception:
                    pass
            if process.stdin is not None:
                process.stdin.close()
            if process.returncode is None:
                try:
                    process.terminate()
                except ProcessLookupError:
                    pass
            if self.reader is not None:
                self.reader.cancel()
                await asyncio.gather(self.reader, return_exceptions=True)
            if self.usage_worker is not None:
                try:
                    await asyncio.wait_for(self.usage_updates.join(), 1)
                except TimeoutError:
                    pass
                self.usage_worker.cancel()
                await asyncio.gather(self.usage_worker, return_exceptions=True)
            # asyncio exposes no public StreamReader.close(); closing the pipe also
            # unblocks wait() when an unrelated descendant retains its write end.
            pipe = process._transport.get_pipe_transport(1)
            if pipe is not None:
                pipe.close()
            try:
                await asyncio.wait_for(process.wait(), 2)
            except TimeoutError:
                if process.returncode is None:
                    try:
                        process.kill()
                    except ProcessLookupError:
                        pass
            if process.returncode is None:
                try:
                    await asyncio.wait_for(process.wait(), 2)
                except TimeoutError:
                    pass
            handlers = tuple(self.handlers)
            for handler in handlers:
                handler.cancel()
            if handlers:
                await asyncio.wait(handlers, timeout=1)
            self.handlers.clear()
