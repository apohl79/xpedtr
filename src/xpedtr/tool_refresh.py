"""Refresh the board tools of a loaded Xkodr thread; restart its app-server only on approval."""

import asyncio
import json
import subprocess
from pathlib import Path

from .db import utc_now
from .investigation_turn import _xkodr_review_rpc
from .service import _id

RESTART = "harness.restart"
CONTINUE = ("Xpedtr event: board tools refreshed. Discover the current Xpedtr tools again before relying on an "
            "earlier tool list. Check the preceding work turn against current board state and continue anything "
            "still outstanding within your role, including work that waited on a missing tool. "
            "Do not replay completed or uncertain actions. Record any remaining blocker.")


def is_xkodr(member):
    return Path(member["command"]).name == "xkodr-acp"


def _default_socket(env):
    home = env.get("XKODR_HOME") or str(Path(env.get("HOME") or Path.home()) / ".xkodr")
    return Path(home) / "app-server-control" / "app-server-control.sock"


def control_socket(args, env):
    """The app-server socket the member's adapter uses, and whether Xkodr's daemon manager owns it."""
    socket = None
    for index, arg in enumerate(args):
        if arg == "--url" or arg.startswith("--url="):
            raise ValueError("a ws:// app-server endpoint is not supported")
        if arg == "--socket" and index + 1 < len(args):
            socket = Path(args[index + 1])
        elif arg.startswith("--socket="):
            socket = Path(arg.split("=", 1)[1])
    default = _default_socket(env)
    return socket or default, socket is None or socket == default


async def reload(socket):
    """Queue an MCP restart for every loaded thread; each applies it when its next turn starts."""
    try:
        await asyncio.wait_for(_xkodr_review_rpc(socket, "config/mcpServer/reload", None), 15)
    except Exception as error:
        raise RuntimeError(f"Xkodr did not accept the MCP reload ({type(error).__name__})") from None


async def steer(socket, session, text):
    """Queue text on the active turn for a loaded Xkodr session."""
    thread = await _xkodr_review_rpc(socket, "thread/resume", {"threadId": session})
    turns = thread.get("thread", {}).get("turns", []) if isinstance(thread.get("thread"), dict) else []
    active = next((turn for turn in reversed(turns)
                   if isinstance(turn, dict) and turn.get("status") == "inProgress"), None)
    if not isinstance(active, dict) or not isinstance(active.get("id"), str):
        return False
    await _xkodr_review_rpc(socket, "turn/steer", {
        "threadId": session,
        "expectedTurnId": active["id"],
        "input": [{"type": "text", "text": text}],
    })
    return True


def stale(con, member_id, session, digest):
    row = con.execute("""SELECT json_extract(data_json,'$.digest'), json_extract(data_json,'$.session_ref')
        FROM events WHERE member_id=? AND type='mcp.tools_current' ORDER BY id DESC LIMIT 1""", (member_id,)).fetchone()
    return not row or tuple(row) != (digest, session)


def request_restart(service, con, member, session, digest, socket, reason):
    """File one operator request per member, session and tool catalog. Nothing restarts without it."""
    scope = {"type": RESTART, "member_id": member["id"], "session_ref": session, "digest": digest,
             "socket": str(socket)}
    for row in con.execute("SELECT id, details_json FROM inbox_items WHERE factory_id=? AND kind='approval'",
                           (member["factory_id"],)):
        details = json.loads(row["details_json"])
        if all(details.get(key) == value for key, value in scope.items()):
            return row["id"]
    item = _id("approval")
    con.execute(
        """INSERT INTO inbox_items(id, factory_id, kind, summary, why, details_json, created_at)
           VALUES (?, ?, 'approval', ?, ?, ?, ?)""",
        (item, member["factory_id"], f"Restart the shared Xkodr app-server to refresh board tools for @{member['handle'].lstrip('@')}",
         f"Targeted refresh failed: {reason}. The restart interrupts every session on this app-server, including "
         "sessions outside Xpedtr. Xpedtr waits until its own members are idle, restarts once, reloads the same "
         "session and sends one continuation prompt. This approval is single-use and covers only this member, "
         "session and tool catalog.", json.dumps(scope), utc_now()),
    )
    service._event(con, member["factory_id"], "scheduler", "harness.restart_requested", member_id=member["id"],
                   data={"inbox_id": item, "reason": reason})
    return item


def approved_restart(con, member, session, digest):
    """The unspent approval for exactly this member, session and tool catalog, with its socket."""
    row = con.execute(
        """SELECT id, json_extract(details_json,'$.socket') FROM inbox_items
           WHERE factory_id=? AND kind='approval' AND status='approved'
             AND json_extract(details_json,'$.type')=? AND json_extract(details_json,'$.member_id')=?
             AND json_extract(details_json,'$.session_ref')=? AND json_extract(details_json,'$.digest')=?
             AND json_extract(details_json,'$.used_event') IS NULL""",
        (member["factory_id"], RESTART, member["id"], session, digest)).fetchone()
    return tuple(row) if row else None


def manager(command):
    """The Xkodr CLI installed beside the adapter; only it may restart the app-server."""
    return Path(command).parent / "xkodr"


def restart(command, env, socket):
    """Restart the app-server through Xkodr's own daemon manager and confirm it serves the same socket."""
    result = subprocess.run([str(manager(command)), "app-server", "daemon", "restart"],
                            env=env, capture_output=True, text=True, timeout=180)
    try:
        report = json.loads(result.stdout.strip().splitlines()[-1])
    except (IndexError, ValueError):
        report = {}
    if result.returncode or report.get("status") != "restarted" or report.get("socketPath") != str(socket):
        raise RuntimeError("Xkodr did not confirm the app-server restart")
