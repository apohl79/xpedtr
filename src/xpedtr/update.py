from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import time
from importlib import import_module
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from . import __version__
from .client import Client


REPOSITORY = "apohl79/xpedtr"
REPOSITORY_URL = f"https://github.com/{REPOSITORY}.git"
RELEASES_API = f"https://api.github.com/repos/{REPOSITORY}/releases/latest"
_SEMVER = re.compile(r"^v?(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)$")


def _version(value: str) -> tuple[int, int, int]:
    match = _SEMVER.fullmatch(value)
    if not match:
        raise RuntimeError(f"unsupported release version: {value}")
    return tuple(map(int, match.groups()))


def latest_release() -> dict[str, str] | None:
    request = Request(
        RELEASES_API,
        headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": f"xpedtr/{__version__}",
            "X-GitHub-Api-Version": "2022-11-28",
        },
    )
    try:
        with urlopen(request, timeout=15) as response:
            data = json.load(response)
    except HTTPError as error:
        if error.code == 404:
            return None
        raise RuntimeError(f"cannot check GitHub releases: {error}") from error
    except (URLError, TimeoutError, json.JSONDecodeError) as error:
        raise RuntimeError(f"cannot check GitHub releases: {error}") from error
    tag = data.get("tag_name") if isinstance(data, dict) else None
    url = data.get("html_url") if isinstance(data, dict) else None
    if not isinstance(tag, str) or not isinstance(url, str):
        raise RuntimeError("GitHub returned an invalid latest release")
    _version(tag)
    return {"tag": tag if tag.startswith("v") else f"v{tag}", "url": url}


def check() -> dict[str, Any]:
    release = latest_release()
    if release is None:
        return {
            "current_version": __version__,
            "latest_version": None,
            "update_available": False,
            "release_url": None,
            "reason": "no release published yet",
        }
    current = _version(__version__)
    latest = _version(release["tag"])
    return {
        "current_version": __version__,
        "latest_version": release["tag"].removeprefix("v"),
        "update_available": latest > current,
        "release_url": release["url"],
    }


def _installed_version() -> str:
    result = subprocess.run(
        [sys.executable, "-c", "from xpedtr import __version__; print(__version__)"],
        text=True,
        capture_output=True,
        timeout=15,
    )
    if result.returncode:
        raise RuntimeError("cannot read the installed Xpedtr version")
    return result.stdout.strip()


def _install(tag: str) -> None:
    uv = shutil.which("uv")
    if not uv:
        raise RuntimeError("uv is required to deploy Xpedtr updates")
    subprocess.run(
        [uv, "tool", "install", "--force", "--from", f"git+{REPOSITORY_URL}@{tag}", "xpedtr"],
        check=True,
        timeout=600,
    )


def schedule_deploy() -> dict[str, bool]:
    manager = import_module("xpedtr.service_manager")
    command = [sys.executable, "-m", "xpedtr.cli", "update", "deploy", "--yes"]
    home = str(import_module("xpedtr.daemon").home_path())
    path = os.environ.get("PATH", "")
    if manager._platform() == "Darwin":
        args = [
            "launchctl", "submit", "-l", "com.xpedtr.update", "--",
            "/usr/bin/env", f"XPEDTR_HOME={home}", f"PATH={path}", *command,
        ]
    else:
        args = [
            "systemd-run", "--user", "--unit=xpedtr-update", "--collect",
            f"--setenv=XPEDTR_HOME={home}", f"--setenv=PATH={path}", *command,
        ]
    subprocess.run(args, check=True, capture_output=True, text=True, timeout=15)
    return {"scheduled": True}


def _wait_healthy(expected_version: str) -> None:
    manager = import_module("xpedtr.service_manager")
    deadline = time.monotonic() + 30
    last_error: Exception | None = None
    while time.monotonic() < deadline:
        try:
            if not manager.status()["running"]:
                raise RuntimeError("Xpedtr daemon is not running")
            Client().execute("status", {})
            installed = _installed_version()
            if installed != expected_version:
                raise RuntimeError(f"expected Xpedtr {expected_version}, found {installed}")
            return
        except Exception as error:
            last_error = error
            time.sleep(0.25)
    raise RuntimeError(f"Xpedtr did not become healthy after update: {last_error}")


def deploy() -> dict[str, Any]:
    release = latest_release()
    current = __version__
    if release is None:
        return {
            "updated": False,
            "current_version": current,
            "latest_version": None,
            "reason": "no release published yet",
        }
    target = release["tag"].removeprefix("v")
    if _version(target) <= _version(current):
        return {
            "updated": False,
            "current_version": current,
            "latest_version": target,
            "reason": "already up to date",
        }

    manager = import_module("xpedtr.service_manager")
    service_status = manager.status()
    if not service_status["installed"] or not service_status["running"]:
        raise RuntimeError("deploy requires an installed, running Xpedtr service")

    client = Client()
    factories = client.execute("factory.list", {})
    active = [factory["id"] for factory in factories if factory["status"] == "active"]
    paused: list[str] = []
    try:
        for factory_id in active:
            result = client.execute("factory.pause", {}, factory_id=factory_id)
            if result.get("status") != "paused":
                raise RuntimeError(f"factory {factory_id} did not pause")
            paused.append(factory_id)
    except Exception:
        for factory_id in paused:
            client.execute("factory.resume", {}, factory_id=factory_id)
        raise

    try:
        manager.stop()
        _install(release["tag"])
        manager.start()
        _wait_healthy(target)
    except Exception as error:
        try:
            if manager.status()["running"]:
                manager.stop()
            _install(f"v{current}")
            manager.start()
            _wait_healthy(current)
        except Exception as rollback_error:
            raise RuntimeError(
                f"update to {release['tag']} failed and rollback to v{current} failed: {rollback_error}"
            ) from error
        raise RuntimeError(f"update to {release['tag']} failed; rolled back to v{current}") from error

    resumed: list[str] = []
    for factory_id in paused:
        result = Client().execute("factory.resume", {}, factory_id=factory_id)
        if result.get("status") != "active":
            raise RuntimeError(f"factory {factory_id} did not resume after update")
        resumed.append(factory_id)
    return {
        "updated": True,
        "previous_version": current,
        "version": target,
        "factories_resumed": resumed,
        "release_url": release["url"],
    }
