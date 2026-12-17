"""Open a native harness session in the harness's own desktop app, when it has one."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from urllib.parse import quote

APPLICATIONS = (Path("/Applications"), Path.home() / "Applications")


def _app(*names: str) -> str | None:
    if sys.platform != "darwin":
        return None
    return next((name for name in names for root in APPLICATIONS if (root / f"{name}.app").is_dir()), None)


def _open(args: list[str]) -> bool:
    try:
        return subprocess.run(["open", *args], capture_output=True, timeout=10).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def open_in_desktop_app(kind: str, session_id: str, harness: str) -> str | None:
    """Return the app name that opened the session, or None when the caller should fall back to a terminal.

    Claude and Codex register deep links. Xkodr's desktop app (org.e47.xedoc.desktop) registers no URL
    scheme and takes no thread argument, so it can only be brought to the front; the session is then
    selected inside the app. Callers show that to the user instead of claiming it was opened.
    """
    session = quote(session_id, safe="")
    if kind == "cli-claude" and (app := _app("Claude")):
        return app if _open([f"claude://resume?session={session}"]) else None
    if kind == "cli-codex" and (app := _app("Codex", "ChatGPT")):
        return app if _open([f"codex://threads/{session}"]) else None
    if kind == "acp" and harness == "xkodr" and (app := _app("Xkodr")):
        return app if _open(["-a", app]) else None
    return None
