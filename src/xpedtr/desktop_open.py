"""Open native desktop applications on the daemon host."""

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
    """Return the app name if macOS accepted the session link, else use the terminal."""
    session = quote(session_id, safe="")
    if kind == "cli-claude" and (app := _app("Claude")):
        return app if _open([f"claude://resume?session={session}"]) else None
    if kind == "cli-codex" and (app := _app("Codex", "ChatGPT")):
        return app if _open([f"codex://threads/{session}"]) else None
    if kind == "acp" and harness == "xkodr" and (app := _app("Xkodr")):
        return app if _open([f"xkodr://session/{session}"]) else None
    return None


def reveal_in_finder(path: Path) -> None:
    if sys.platform != "darwin":
        raise ValueError("Reveal in Finder is available only on macOS")
    if not _open(["-R", str(path)]):
        raise ValueError("Finder could not reveal the file")
