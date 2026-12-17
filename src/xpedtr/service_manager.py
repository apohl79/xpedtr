from __future__ import annotations

import os
import platform
import plistlib
import shlex
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from .daemon import home_path


LABEL = "com.xpedtr.daemon"
UNIT = "xpedtr.service"


def _platform() -> str:
    system = platform.system()
    if system not in {"Darwin", "Linux"}:
        raise RuntimeError("user services are supported only on macOS and Linux")
    return system


def _path() -> Path:
    if _platform() == "Darwin":
        return Path.home() / "Library" / "LaunchAgents" / f"{LABEL}.plist"
    return Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "systemd" / "user" / UNIT


def _run(*args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(args, text=True, capture_output=True)
    if check and result.returncode:
        raise RuntimeError(result.stderr.strip() or result.stdout.strip() or f"{args[0]} failed")
    return result


def _search_path() -> str:
    """Harness CLIs live in user directories that launchd's minimal PATH omits."""
    user = Path.home()
    parts = [str(user / ".local" / "bin"), "/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", "/bin", "/usr/sbin", "/sbin"]
    parts += [item for item in os.environ.get("PATH", "").split(":") if item and item not in parts]
    return ":".join(parts)


def install() -> dict[str, Any]:
    path = _path()
    home = home_path().resolve()
    home.mkdir(mode=0o700, parents=True, exist_ok=True)
    path.parent.mkdir(parents=True, exist_ok=True)
    if _platform() == "Darwin":
        content = plistlib.dumps({
            "Label": LABEL,
            "ProgramArguments": [sys.executable, "-m", "xpedtr.cli", "serve"],
            "EnvironmentVariables": {"XPEDTR_HOME": str(home), "PATH": _search_path()},
            "RunAtLoad": True,
            "KeepAlive": True,
            "StandardOutPath": str(home / "daemon.log"),
            "StandardErrorPath": str(home / "daemon.log"),
        })
    else:
        command = " ".join(shlex.quote(value) for value in (sys.executable, "-m", "xpedtr.cli", "serve"))
        escaped_home = str(home).replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%")
        content = (
            "[Unit]\nDescription=Xpedtr daemon\n"
            "[Service]\n"
            f'Environment="XPEDTR_HOME={escaped_home}"\n'
            f"ExecStart={command}\nRestart=on-failure\n"
            "[Install]\nWantedBy=default.target\n"
        ).encode()
    try:
        with path.open("xb") as stream:
            stream.write(content)
    except FileExistsError as error:
        raise RuntimeError(f"service file already exists: {path}") from error
    try:
        if _platform() == "Darwin":
            _run("launchctl", "bootstrap", f"gui/{os.getuid()}", str(path))
        else:
            _run("systemctl", "--user", "daemon-reload")
            _run("systemctl", "--user", "enable", "--now", UNIT)
    except Exception:
        try:
            if _platform() == "Linux":
                _run("systemctl", "--user", "disable", "--now", UNIT, check=False)
        finally:
            path.unlink()
        raise
    return {"installed": True, "path": str(path)}


def uninstall() -> dict[str, Any]:
    path = _path()
    if not path.is_file():
        raise RuntimeError(f"service is not installed: {path}")
    if _platform() == "Darwin":
        if status()["running"]:
            stop()
    else:
        _run("systemctl", "--user", "disable", "--now", UNIT)
    path.unlink()
    if _platform() == "Linux":
        _run("systemctl", "--user", "daemon-reload")
    return {"installed": False}


def start() -> dict[str, Any]:
    path = _path()
    if not path.is_file():
        raise RuntimeError(f"service is not installed: {path}")
    if _platform() == "Darwin":
        for attempt in range(20):
            try:
                _run("launchctl", "bootstrap", f"gui/{os.getuid()}", str(path))
                break
            except RuntimeError as error:
                if "Bootstrap failed: 5" not in str(error) or attempt == 19:
                    raise
                time.sleep(0.1)
    else:
        _run("systemctl", "--user", "start", UNIT)
    return {"started": True}


def stop() -> dict[str, Any]:
    if _platform() == "Darwin":
        _run("launchctl", "bootout", f"gui/{os.getuid()}/{LABEL}")
        for attempt in range(20):
            result = _run("launchctl", "print", f"gui/{os.getuid()}/{LABEL}", check=False)
            if result.returncode:
                break
            if attempt == 19:
                raise RuntimeError("launchd did not stop the Xpedtr service")
            time.sleep(0.1)
    else:
        _run("systemctl", "--user", "stop", UNIT)
    return {"started": False}


def restart() -> dict[str, Any]:
    if _platform() == "Darwin":
        if not status()["running"]:
            return start()
        _run("launchctl", "kickstart", "-k", f"gui/{os.getuid()}/{LABEL}")
        return {"started": True}
    _run("systemctl", "--user", "restart", UNIT)
    return {"started": True}


def status() -> dict[str, Any]:
    path = _path()
    if _platform() == "Darwin":
        result = _run("launchctl", "print", f"gui/{os.getuid()}/{LABEL}", check=False)
    else:
        result = _run("systemctl", "--user", "is-active", UNIT, check=False)
    return {"installed": path.is_file(), "running": result.returncode == 0}


def logs(*, limit: int = 100) -> dict[str, Any]:
    if limit < 1:
        raise ValueError("limit must be positive")
    if _platform() == "Linux":
        result = _run("journalctl", "--user", "-u", UNIT, "-n", str(limit), "--no-pager")
        lines = result.stdout.splitlines()
    else:
        path = home_path() / "daemon.log"
        lines = path.read_text(errors="replace").splitlines()[-limit:] if path.exists() else []
    return {"lines": lines}
