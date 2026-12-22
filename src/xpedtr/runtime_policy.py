"""ACP permission decisions for the operations we can classify.

An ACP agent may execute tools without requesting permission. This callback is
not a sandbox and cannot enforce policy against those executions. It denies
unclassified operations, including shell commands, even in ``yolo`` mode.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from .db import Database, utc_now
from .policy import Decision, evaluate_permission


_CREDENTIAL_NAMES = {
    ".aws", ".config/gcloud", ".config/gh", ".docker/config.json", ".gnupg",
    ".kube", ".netrc", ".npmrc", ".pypirc", ".ssh",
}
_FILE_TOOLS = {"Read", "Write", "Edit", "MultiEdit"}
_ACTIVE_MEMBERS = {"starting", "idle", "busy", "blocked"}
_ALLOW = "Allow once"
_REJECT = "Deny"


def _options(request: dict[str, Any]) -> tuple[str | None, str | None] | None:
    options = request.get("options")
    if not isinstance(options, list):
        return None
    ids: set[str] = set()
    allow = reject = None
    for option in options:
        if not isinstance(option, dict):
            return None
        option_id, kind = option.get("optionId"), option.get("kind")
        if not isinstance(option_id, str) or not option_id or option_id in ids:
            return None
        ids.add(option_id)
        if kind == "allow_once" and allow is None:
            allow = option_id
        elif kind == "reject_once" and reject is None:
            reject = option_id
    return allow, reject


def _contained(path: Path, parent: Path) -> bool:
    return path == parent or parent in path.parents


def _credential_path(path: str, root: Path, configured: list[str]) -> bool:
    def paths(value: str) -> tuple[Path, Path]:
        expanded = Path(value).expanduser()
        absolute = expanded if expanded.is_absolute() else root / expanded
        lexical = Path(os.path.abspath(absolute))
        return lexical, lexical.resolve(strict=False)

    candidates = paths(path)
    home = Path.home()
    protected = [*configured, *(str(home / name) for name in _CREDENTIAL_NAMES)]
    for value in protected:
        roots = paths(value)
        if any(_contained(candidate, parent) for candidate in candidates for parent in roots):
            return True
    return any(part == ".env" or part.startswith(".env.") for path in candidates for part in path.parts)


def _classify(
    request: dict[str, Any], policy: dict[str, Any], harness_id: str | None, root: Path
) -> tuple[set[str], str]:
    tool = request.get("toolCall")
    # Xkodr identifies the server (not the operation) in structured approval
    # metadata. The member-scoped MCP endpoint authorizes each board operation.
    if (harness_id == "xkodr" and isinstance(tool, dict) and tool.get("kind") == "other"
            and tool.get("rawInput") == {"server": "xpedtr"}
            and re.fullmatch(r"mcp-approval-[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}-xpedtr",
                             str(tool.get("toolCallId")))):
        return {"ordinary"}, "Access the Xpedtr board with this member's permissions."
    if not isinstance(tool, dict) or harness_id != "claude":
        return {"unknown"}, "Unrecognized harness tool."
    meta = tool.get("_meta")
    claude = meta.get("claudeCode") if isinstance(meta, dict) else None
    name = claude.get("toolName") if isinstance(claude, dict) else None
    if not isinstance(name, str) or ("name" in tool and tool["name"] != name):
        return {"unknown"}, "Unrecognized harness tool."
    raw = tool.get("rawInput")
    if not isinstance(raw, dict):
        return {"unknown"}, "Tool input is unavailable."
    if name == "WebSearch" and isinstance(raw.get("query"), str) and raw["query"].strip():
        return {"network"}, "The member requested a web search."
    if name == "WebFetch" and isinstance(raw.get("url"), str):
        try:
            parsed = urlsplit(raw["url"])
            host = parsed.hostname
            port = parsed.port
        except ValueError:
            return {"unknown"}, "The requested URL is invalid."
        if parsed.scheme not in {"http", "https"} or not host:
            return {"unknown"}, "The requested URL is invalid."
        if parsed.username is not None or parsed.password is not None:
            return {"network", "credential"}, "The requested URL contains credentials."
        host_and_port = f"{host}:{port}" if port is not None else host
        return {"network"}, f"The member requested network access to {host_and_port}."
    if name in _FILE_TOOLS and isinstance(raw.get("file_path"), str) and raw["file_path"]:
        configured = policy.get("credential_paths", [])
        if not isinstance(configured, list) or not all(isinstance(item, str) and item for item in configured):
            return {"unknown"}, "The credential path policy is invalid."
        try:
            if _credential_path(raw["file_path"], root, configured):
                return {"credential"}, "The member requested access to a credential path."
        except (OSError, RuntimeError, ValueError):
            return {"unknown"}, "The requested path could not be classified."
    return {"unknown"}, "The operation's effects cannot be determined."


def _fingerprint(value: Any) -> str:
    encoded = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)
    return hashlib.sha256(encoded.encode()).hexdigest()


async def _database_call(function: Any, *args: Any) -> Any:
    task = asyncio.create_task(asyncio.to_thread(function, *args))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        await task
        raise


class RuntimePolicy:
    """A scheduler permission handler; its results apply only to ACP requests."""

    def __init__(self, db: Database, *, poll_interval: float = 0.2) -> None:
        if poll_interval <= 0:
            raise ValueError("poll_interval must be positive")
        self.db = db
        self.poll_interval = poll_interval
        self._active: set[str] = set()

    def _member(self, connection: Any, member_id: str) -> dict[str, Any] | None:
        row = connection.execute(
            """
            SELECT m.id, m.handle, m.status, m.session_ref, m.session_cwd, m.harness_id, m.role_id,
                   role.id AS resolved_role_id, role.permission_mode AS role_mode,
                   f.id AS factory_id, f.status AS factory_status, f.policy_json, f.worktree_root,
                   (SELECT r.id FROM runs r WHERE r.member_id = m.id AND r.ended_at IS NULL
                    ORDER BY r.started_at DESC, r.rowid DESC LIMIT 1) AS run_id
            FROM members m JOIN factories f ON f.id = m.factory_id
            LEFT JOIN roles role ON role.id = m.role_id AND role.factory_id = m.factory_id
            WHERE m.id = ?
            """,
            (member_id,),
        ).fetchone()
        return dict(row) if row is not None else None

    def _snapshot(self, member_id: str) -> dict[str, Any] | None:
        with self.db.connect() as connection:
            return self._member(connection, member_id)

    def _decision(
        self, member: dict[str, Any] | None, request: dict[str, Any], run_id: str
    ) -> tuple[Decision, str]:
        if (
            member is None
            or member["status"] not in _ACTIVE_MEMBERS
            or member["factory_status"] not in {"active", "paused"}
            or member["run_id"] != run_id
            or member["session_ref"] != request.get("sessionId")
            or (member["role_id"] is not None and member["resolved_role_id"] is None)
        ):
            return Decision("deny", "member or session is no longer active"), ""
        try:
            policy = json.loads(member["policy_json"])
        except (TypeError, ValueError):
            return Decision("deny", "invalid factory policy"), ""
        if not isinstance(policy, dict):
            return Decision("deny", "invalid factory policy"), ""
        root = Path(member["session_cwd"]) if member["session_cwd"] else Path(member["worktree_root"]) / member["id"]
        effects, description = _classify(request, policy, member["harness_id"], root)
        if "unknown" in effects:
            return Decision("deny", "operation effects are unknown"), description
        return evaluate_permission(policy, effects, role_mode=member["role_mode"]), description

    def _event(self, connection: Any, member: dict[str, Any], event: str, data: dict[str, Any]) -> None:
        connection.execute(
            """
            INSERT INTO events(factory_id, ts, actor, type, member_id, data_json)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (member["factory_id"], utc_now(), member["id"], event, member["id"],
             json.dumps(data, separators=(",", ":"))),
        )

    def _prepare(
        self, member_id: str, run_id: str, request: dict[str, Any],
        item_id: str, digest: str,
    ) -> tuple[str, str | None]:
        with self.db.transaction() as connection:
            member = self._member(connection, member_id)
            decision, description = self._decision(member, request, run_id)
            if decision.outcome != "ask":
                if member is not None:
                    self._event(connection, member, f"permission.{decision.outcome}", {"reason": decision.reason})
                return decision.outcome, None
            assert member is not None
            existing = connection.execute(
                "SELECT factory_id, details_json FROM inbox_items WHERE id = ?", (item_id,)
            ).fetchone()
            if existing is not None:
                try:
                    details = json.loads(existing["details_json"])
                except (TypeError, ValueError):
                    return "deny", None
                if (
                    existing["factory_id"] != member["factory_id"]
                    or not isinstance(details, dict)
                    or details.get("request_digest") != digest
                ):
                    return "deny", None
                return "ask", item_id
            details = {
                "member_id": member_id,
                "run_id": run_id,
                "request_digest": digest,
                "consumed": False,
            }
            connection.execute(
                """
                INSERT INTO inbox_items(
                    id, factory_id, kind, summary, why, options_json, details_json, created_at
                ) VALUES (?, ?, 'permission', ?, ?, ?, ?, ?)
                """,
                (item_id, member["factory_id"], f"{member['handle']} requests permission",
                 f"{description} {decision.reason}", json.dumps([_ALLOW, _REJECT]),
                 json.dumps(details, separators=(",", ":")), utc_now()),
            )
            self._event(connection, member, "permission.requested", {"inbox_id": item_id})
            return "ask", item_id

    def _answer(
        self, member_id: str, run_id: str, request: dict[str, Any], item_id: str, digest: str
    ) -> str | None:
        with self.db.transaction() as connection:
            member = self._member(connection, member_id)
            decision, _ = self._decision(member, request, run_id)
            row = connection.execute("SELECT * FROM inbox_items WHERE id = ?", (item_id,)).fetchone()
            if row is None:
                return "deny"
            try:
                details = json.loads(row["details_json"])
                answer = json.loads(row["answer_json"]) if row["answer_json"] is not None else None
            except (TypeError, ValueError):
                return "deny"
            if (
                not isinstance(details, dict)
                or details.get("request_digest") != digest
                or details.get("consumed") is not False
            ):
                return "deny"
            if member is None or row["factory_id"] != member["factory_id"]:
                if row["status"] == "open":
                    connection.execute(
                        "UPDATE inbox_items SET status = 'rejected', resolved_at = ? WHERE id = ? AND status = 'open'",
                        (utc_now(), item_id),
                    )
                details["consumed"] = True
                connection.execute(
                    "UPDATE inbox_items SET details_json = ? WHERE id = ?",
                    (json.dumps(details, separators=(",", ":")), item_id),
                )
                return "deny"
            if decision.outcome == "deny":
                if row["status"] == "open":
                    connection.execute(
                        "UPDATE inbox_items SET status = 'rejected', resolved_at = ? WHERE id = ? AND status = 'open'",
                        (utc_now(), item_id),
                    )
                details["consumed"] = True
                connection.execute(
                    "UPDATE inbox_items SET details_json = ? WHERE id = ?",
                    (json.dumps(details, separators=(",", ":")), item_id),
                )
                self._event(connection, member, "permission.denied", {"inbox_id": item_id, "reason": decision.reason})
                return "deny"
            if row["status"] == "open":
                if decision.outcome != "allow":
                    return None
                details["consumed"] = True
                connection.execute(
                    """
                    UPDATE inbox_items SET status = 'approved', resolved_at = ?, details_json = ?
                    WHERE id = ? AND status = 'open'
                    """,
                    (utc_now(), json.dumps(details, separators=(",", ":")), item_id),
                )
                self._event(
                    connection, member, "permission.allow",
                    {"inbox_id": item_id, "reason": "policy now allows the operation"},
                )
                return "allow"
            details["consumed"] = True
            connection.execute(
                "UPDATE inbox_items SET details_json = ? WHERE id = ?",
                (json.dumps(details, separators=(",", ":")), item_id),
            )
            accepted = row["status"] == "approved" or (row["status"] == "answered" and answer == _ALLOW)
            outcome = "allow" if accepted else "deny"
            self._event(connection, member, f"permission.{outcome}", {"inbox_id": item_id})
            return outcome

    def _cancel(self, item_id: str, digest: str) -> None:
        with self.db.transaction() as connection:
            row = connection.execute(
                "SELECT status, details_json FROM inbox_items WHERE id = ?", (item_id,)
            ).fetchone()
            if row is None:
                return
            try:
                details = json.loads(row["details_json"])
            except (TypeError, ValueError):
                return
            if not isinstance(details, dict) or details.get("request_digest") != digest:
                return
            details["consumed"] = True
            connection.execute(
                """
                UPDATE inbox_items SET details_json = ?,
                    status = CASE WHEN status = 'open' THEN 'rejected' ELSE status END,
                    resolved_at = CASE WHEN status = 'open' THEN ? ELSE resolved_at END
                WHERE id = ?
                """,
                (json.dumps(details, separators=(",", ":")), utc_now(), item_id),
            )

    async def __call__(self, member_id: str, request: dict[str, Any]) -> str | None:
        if not isinstance(request, dict):
            return None
        options = _options(request)
        if options is None:
            return None
        allow, reject = options
        if allow is None:
            return reject
        tool = request.get("toolCall")
        session_id = request.get("sessionId")
        tool_id = tool.get("toolCallId") if isinstance(tool, dict) else None
        if not all(isinstance(value, str) and value for value in (session_id, tool_id)):
            return reject
        try:
            digest = _fingerprint(request)
        except (TypeError, ValueError, RecursionError):
            return reject
        member = await _database_call(self._snapshot, member_id)
        if member is None or not member["run_id"]:
            return reject
        run_id = member["run_id"]
        item_id = "perm_" + _fingerprint([member_id, run_id, session_id, tool_id])
        if item_id in self._active:
            return reject
        self._active.add(item_id)
        try:
            outcome, pending = await _database_call(self._prepare, member_id, run_id, request, item_id, digest)
            if outcome == "allow":
                return allow or reject
            if outcome == "deny" or pending is None:
                if pending is not None:
                    await _database_call(self._cancel, item_id, digest)
                return reject
            while True:
                outcome = await _database_call(self._answer, member_id, run_id, request, item_id, digest)
                if outcome is not None:
                    return allow if outcome == "allow" else reject
                await asyncio.sleep(self.poll_interval)
        except asyncio.CancelledError:
            await _database_call(self._cancel, item_id, digest)
            raise
        finally:
            self._active.discard(item_id)
