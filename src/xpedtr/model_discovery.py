"""Discover the models a harness offers. The catalog is never edited by hand."""
from __future__ import annotations

import asyncio
import json
import re
import subprocess
import tempfile
from pathlib import Path
from collections.abc import Sequence
from typing import Any

from .acp import ACPClient, ACPError, split_model_value
from .cli_harness import _env


class DiscoveryError(RuntimeError):
    pass


def _run(command: Sequence[str], env: dict[str, str], timeout: float = 60) -> str:
    try:
        result = subprocess.run(list(command), env=env, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise DiscoveryError(f"{type(error).__name__}: {error}") from error
    if result.returncode != 0:
        raise DiscoveryError(f"{command[0]} exited with {result.returncode}")
    return result.stdout


def claude_models(command: str, args: Sequence[str], env: dict[str, str]) -> list[dict[str, Any]]:
    """Claude Code documents its model aliases in `--help`; read them from there."""
    text = " ".join(_run([command, *args, "--help"], env).split())
    match = re.search(r"--model <model>.*?alias for the latest model \(e\.g\. (.*?)\)", text)
    aliases = re.findall(r"'([a-z0-9][a-z0-9.\-]*)'", match.group(1)) if match else []
    if not aliases:
        raise DiscoveryError("could not read model aliases from `claude --help`")
    levels = re.search(r"--effort <level>.*?\(([a-z, ]+)\)", text)
    efforts = [item.strip() for item in levels.group(1).split(",")] if levels else []
    return [{"provider_model": alias, "provider": None, "efforts": efforts} for alias in aliases]


def codex_models(command: str, args: Sequence[str], env: dict[str, str]) -> list[dict[str, Any]]:
    try:
        catalog = json.loads(_run([command, *args, "debug", "models"], env))
    except ValueError as error:
        raise DiscoveryError("`codex debug models` did not return JSON") from error
    models = catalog.get("models", []) if isinstance(catalog, dict) else catalog
    found = [{"provider_model": item["slug"], "provider": None,
              "efforts": [level["effort"] for level in item.get("supported_reasoning_levels", []) if isinstance(level, dict) and level.get("effort")]}
             for item in models
             if isinstance(item, dict) and isinstance(item.get("slug"), str) and item.get("visibility", "list") == "list"]
    if not found:
        raise DiscoveryError("codex reported no selectable models")
    return found


def acp_models(command: str, args: Sequence[str], env_allowlist: Sequence[str]) -> list[dict[str, Any]]:
    """Open a throwaway ACP session and read the model and provider options the agent reports."""

    async def run() -> list[dict[str, Any]]:
        async def update(_: dict[str, Any]) -> None:
            return None

        async def permission(_: dict[str, Any]) -> None:
            return None

        with tempfile.TemporaryDirectory(prefix="xpedtr-models-") as cwd:
            client = ACPClient(command, args, cwd=cwd, env_allowlist=env_allowlist, permission=permission, update=update)
            try:
                await asyncio.wait_for(client.start(), 30)
                result = await asyncio.wait_for(client.request("session/new", {"cwd": cwd, "mcpServers": []}), 60)
            finally:
                await client.close()
        options = result.get("configOptions") if isinstance(result, dict) else None
        model = next((o for o in options or [] if isinstance(o, dict) and o.get("category") == "model"), None)
        if model is None:
            raise DiscoveryError("agent did not report a model option")
        values: list[str] = []
        for choice in model.get("options", []):
            if isinstance(choice, dict):
                if isinstance(choice.get("value"), str):
                    values.append(choice["value"])
                values.extend(item["value"] for item in choice.get("options", [])
                              if isinstance(item, dict) and isinstance(item.get("value"), str))
        effort = next((o for o in options or [] if isinstance(o, dict) and o.get("category") in ("thought_level", "effort", "reasoning")), None)
        efforts = [c["value"] for c in (effort or {}).get("options", []) if isinstance(c, dict) and isinstance(c.get("value"), str)]
        providers = next((o for o in options or [] if isinstance(o, dict) and o.get("id") == "provider"), None)
        known = {c["value"] for c in (providers or {}).get("options", []) if isinstance(c, dict) and isinstance(c.get("value"), str)}
        # Older adapters report no provider per model: fall back to the vendor prefix of the slug.
        vendor = {"claude": "anthropic", "gpt": "openai"}
        found = []
        for value in dict.fromkeys(values):
            pair_provider, slug = split_model_value(value)
            provider = pair_provider or next((p for prefix, p in vendor.items() if slug.startswith(prefix) and p in known), None)
            found.append({"provider_model": slug, "provider": provider, "efforts": efforts})
        return found

    try:
        return asyncio.run(run())
    except (ACPError, OSError, asyncio.TimeoutError) as error:
        raise DiscoveryError(f"{type(error).__name__}: {error}") from error


def discover(kind: str, command: str, args: Sequence[str], env_allowlist: Sequence[str]) -> list[dict[str, Any]]:
    env = _env(env_allowlist)
    if kind == "cli-claude":
        return claude_models(command, args, env)
    if kind == "cli-codex":
        return codex_models(command, args, env)
    if kind == "acp":
        found = acp_models(command, args, env_allowlist)
        if Path(command).name == "xkodr-acp":
            # The ACP adapter reports no effort option; Xkodr's own model catalog does.
            try:
                catalog = json.loads(_run([str(Path(command).with_name("xkodr")), "debug", "models"], env))
            except (ValueError, DiscoveryError):
                return found
            levels = {item["slug"]: [x["effort"] for x in item.get("supported_reasoning_levels", []) if isinstance(x, dict) and x.get("effort")]
                      for item in catalog.get("models", []) if isinstance(item, dict) and isinstance(item.get("slug"), str)}
            for item in found:
                item["efforts"] = levels.get(item["provider_model"], item["efforts"])
        return found
    raise DiscoveryError(f"model discovery is not supported for harness kind {kind}")
