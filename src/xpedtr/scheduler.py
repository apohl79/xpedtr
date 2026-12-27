from __future__ import annotations

import asyncio
import errno
import hashlib
import json
import os
from pathlib import Path
import secrets
import socket
import tempfile
import time
import uuid
from contextlib import ExitStack
from collections.abc import Awaitable, Callable, Sequence
from math import isfinite
from typing import Any

from .release_admission import turn_admission
from .acp import ACPClient, ACPError, ACPNotSent, ACPRequestError
from .blockers import finish_review, supervision_gaps
from .assignments import WORKER_ROLES, assignment_slot_available, member_slot_available
from .cli_harness import CLI_KINDS, CLIConnectFailed, CLIHarness, CLIHarnessError, event_text
from .db import Database, utc_now
from .default_roles import HANDOFF_ROUTING
from .dispatch import UNOWNED_WORK, actionable_review, dispatch_ready
from .investigation_turn import IncidentTurn
from . import health, investigator, mcp_readiness, stage_accountability, tool_refresh
from .mcp_server import catalog_digest
from .service import Service, can_reply_to_chat
from .supervision import next_review
from .transcript import Transcript
from .policy import evaluate_model
from .worktrees import Workspace, WorktreeError, commit_metadata_roots, provision_worktrees, resolve_worktree_root


PermissionHandler = Callable[[str, dict[str, Any]], Awaitable[str | None]]


def _native_instructions(member: dict[str, Any]) -> bool:
    """Whether the harness takes the role instructions as developer/system instructions instead of a prompt."""
    return member["harness_kind"] in CLI_KINDS or Path(member["command"]).name == "xkodr-acp"


SEARCH_SCOPE = (
    "Read freely in the factory's registered repository checkouts, your worktrees and the context or documentation "
    "paths those repositories reference; that needs no permission. "
    "Never scan the filesystem root (find /), home directory, /Users or /Volumes, and stay out of Downloads, Desktop, "
    "Documents, personal app data and network shares. If an artifact is missing, check task evidence, then ask its "
    "owner for the path while you continue with what you have. Pass these limits to delegated agents."
)


def _scope_searches(member):
    instructions = member["instructions"] + "\n\n" + SEARCH_SCOPE
    if _native_instructions(member) and (member["harness_kind"] in CLI_KINDS or len(instructions.encode()) <= 10_000):
        member["instructions"] = instructions
    else:
        member["search_scope_prompt"] = SEARCH_SCOPE


class ModelPolicyError(RuntimeError):
    pass


class MCPUnavailable(ACPError):
    pass


_RECONNECT_DELAYS = (1, 5, 15)
_MCP_RECHECK_DELAYS = (1, 5, 15, 30, 60)
_ACTIVE_TURN_DELAYS = (1, 5, 15, 30, 60, 120, 240)
_ACTIVE_TURN_REFUSALS = {
    "the Xkodr thread has an active turn; wait for it to finish before prompting",
    "the Xkodr thread has an active turn started elsewhere; wait for it to finish before prompting",
}
_INVESTIGATION_TIMEOUT = 3600
_FACTORY_PAUSE_PROMPT = (
    "Xpedtr event: factory paused. Stop work at a safe checkpoint, make no further changes, "
    "and wait for the factory to resume. Briefly report what is complete and what remains."
)


def _connection_error(error: Exception) -> bool:
    if isinstance(error, (CLIConnectFailed, ConnectionError, TimeoutError, socket.gaierror)):
        return True
    if isinstance(error, OSError):
        return error.errno in {errno.ENETDOWN, errno.ENETUNREACH, errno.EHOSTUNREACH, errno.ENOTCONN}
    if not isinstance(error, (ACPError, CLIHarnessError)):
        return False
    text = str(error).lower()
    return any(marker in text for marker in (
        "connection is closed", "connection closed", "connection refused", "connection reset",
        "connection lost", "connection timed out", "connection aborted", "broken pipe",
        "stream disconnected", "error sending request for url", "network is unreachable",
        "failed to connect", "socket hang up", "network connection was lost", "connection was closed",
        "dns error", "could not resolve host", "enotfound", "enetunreach", "transport closed", "acp process exited", "acp process is not running",
        "acp process closed its input", "econnreset", "econnrefused", "etimedout",
    ))


async def _deny_permission(member_id: str, request: dict[str, Any]) -> None:
    return None


def _usage_snapshot(params: dict[str, Any]) -> tuple[str, dict[str, Any]] | None:
    if not isinstance(params, dict):
        return None
    session = params.get("sessionId")
    update = params.get("update")
    if (not isinstance(session, str) or not session or not isinstance(update, dict)
            or update.get("sessionUpdate") != "usage_update"):
        return None
    used, size = update.get("used"), update.get("size")
    if any(isinstance(value, bool) or not isinstance(value, int) or not 0 <= value < 2**64
           for value in (used, size)):
        return None
    snapshot: dict[str, Any] = {
        "scope": "session", "source": "acp.usage_update", "session_id": session,
        "used": used, "size": size, "observed_at": utc_now(), "cost_status": "not_reported",
    }
    cost = update.get("cost")
    if cost is not None:
        snapshot["cost_status"] = "invalid"
    if isinstance(cost, dict):
        amount, currency = cost.get("amount"), cost.get("currency")
        if (not isinstance(amount, bool) and isinstance(amount, (int, float))
                and 0 <= amount <= 1e100 and isfinite(amount) and isinstance(currency, str) and currency):
            snapshot["cost"] = {"amount": amount, "currency": currency}
            snapshot["cost_status"] = "reported"
    meta = update.get("_meta")
    token_usage = meta.get("xkodr/tokenUsage") if isinstance(meta, dict) else None
    if isinstance(token_usage, dict):
        fields = ("totalTokens", "inputTokens", "cachedInputTokens", "cacheWriteInputTokens",
                  "outputTokens", "reasoningOutputTokens")
        selected = {}
        for kind in ("total", "last"):
            part = token_usage.get(kind)
            if isinstance(part, dict):
                counters = {
                    key: part[key] for key in fields
                    if key in part and isinstance(part[key], int)
                    and not isinstance(part[key], bool) and 0 <= part[key] < 2**64
                }
                if counters:
                    selected[kind] = counters
        if selected:
            snapshot["xkodr_token_usage"] = selected
    return session, snapshot


def _merge_usage(snapshot: dict[str, Any], previous: dict[str, Any] | None, run_id: str) -> dict[str, Any]:
    merged = dict(snapshot)
    if "cost" in snapshot:
        merged["last_reported_cost"] = {
            **snapshot["cost"], "observed_at": snapshot["observed_at"], "run_id": run_id,
        }
    elif previous and "last_reported_cost" in previous:
        merged["last_reported_cost"] = previous["last_reported_cost"]
    return merged


class Scheduler:
    """Run one ACP process per member and consume persisted wake-up records."""

    def __init__(
        self,
        db: Database,
        *,
        mcp_command: str,
        service: Service | None = None,
        probes: dict[str, mcp_readiness.Probe] | None = None,
        tool_listings: dict[str, float] | None = None,
        mcp_args: Sequence[str] = ("mcp-stdio",),
        permission: PermissionHandler = _deny_permission,
        mcp_http_url: str | None = None,
        mcp_env: dict[str, str] | None = None,
        poll_interval: float = 0.2,
        startup_timeout: float = 30,
    ) -> None:
        self.db = db
        self.service = service or Service(db)
        self.probes = probes
        self.tool_listings = tool_listings
        self.tool_reloads: dict[str, tuple[float, asyncio.Future[None]]] = {}
        self.mcp_command = mcp_command
        self.mcp_args = list(mcp_args)
        self.permission = permission
        self.mcp_http_url = mcp_http_url
        self.mcp_env = dict(mcp_env or {})
        self.poll_interval = poll_interval
        self.startup_timeout = startup_timeout
        self.loop_task: asyncio.Task[None] | None = None
        self.workers: dict[str, asyncio.Task[None]] = {}
        self.review_checks: dict[str, float] = {}
        self.clients: dict[str, ACPClient | CLIHarness] = {}

    async def start(self) -> None:
        if self.loop_task is not None:
            raise RuntimeError("scheduler already started")
        self.loop_task = asyncio.create_task(self._loop())

    async def close(self) -> None:
        if self.loop_task is None:
            return
        self.loop_task.cancel()
        await asyncio.gather(self.loop_task, return_exceptions=True)
        self.loop_task = None
        workers = tuple(self.workers.values())
        for worker in workers:
            worker.cancel()
        await asyncio.gather(*workers, return_exceptions=True)
        self.workers.clear()

    async def _loop(self) -> None:
        # data_version is comparable only on the same connection. Keep it in
        # autocommit so the sleeping loop never pins a WAL read transaction.
        with self.db.connect() as observer:
            idle_version = None
            rescan_at = 0.0
            while True:
                reaped = False
                for member_id, worker in tuple(self.workers.items()):
                    if worker.done():
                        self.workers.pop(member_id)
                        await asyncio.gather(worker, return_exceptions=True)
                        reaped = True
                # Sample before scanning so a concurrent commit wakes the next poll.
                version = observer.execute("PRAGMA data_version").fetchone()[0]
                if not reaped and version == idle_version and time.monotonic() < rescan_at:
                    await asyncio.sleep(self.poll_interval)
                    continue
                with self.db.connect() as connection:
                    members = connection.execute(
                        """
                        SELECT m.id FROM members m JOIN factories f ON f.id = m.factory_id
                        WHERE f.status = 'active' AND m.status IN ('starting', 'idle', 'busy', 'blocked')
                          AND NOT EXISTS (
                              SELECT 1 FROM events e WHERE e.member_id = m.id AND e.type = 'member.attached'
                          )
                        """
                    ).fetchall()
                    stopped = connection.execute(
                        """
                        SELECT m.id FROM members m JOIN factories f ON f.id = m.factory_id
                        WHERE f.status = 'active' AND m.status = 'stopped'
                          AND (NOT EXISTS (SELECT 1 FROM member_assignments a WHERE a.member_id=m.id)
                               OR EXISTS (SELECT 1 FROM tasks t WHERE t.assignee_id=m.id AND t.state IN ('ready','in_progress'))
                               OR EXISTS (SELECT 1 FROM messages msg WHERE msg.to_member_id=m.id AND msg.delivered_at IS NULL))
                          AND NOT EXISTS (
                              SELECT 1 FROM events e WHERE e.member_id = m.id AND e.type = 'member.attached'
                          )
                        """
                    ).fetchall()
                for row in stopped:
                    if row["id"] not in self.workers:
                        self._wake_stopped(row["id"])
                dispatch_ready(self.service, self.workers)
                stage_accountability.reconcile(self.service)
                for row in members:
                    member_id = row["id"]
                    if member_id not in self.workers:
                        self.workers[member_id] = asyncio.create_task(self._member(member_id))
                idle_version = version
                rescan_at = time.monotonic() + 2
                await asyncio.sleep(self.poll_interval)

    def _review(self, connection, factory, member):
        now = time.monotonic()
        if now < self.review_checks.get(member, 0):
            return None
        self.review_checks[member] = now + 10
        return next_review(connection, factory, member)

    def _wake_stopped(self, member_id: str) -> None:
        with self.db.transaction() as connection:
            member = connection.execute(
                """
                SELECT m.id, m.factory_id, r.name AS role_name, h.installed AND h.healthy
                       AND json_extract(h.supports_json, '$.native_resume_verified')=1 AS resumable,
                       EXISTS (SELECT 1 FROM member_assignments a WHERE a.member_id=m.id) AS bound
                FROM members m JOIN factories f ON f.id = m.factory_id
                JOIN harnesses h ON h.id = m.harness_id JOIN roles r ON r.id=m.role_id
                WHERE m.id = ? AND m.status = 'stopped' AND f.status = 'active'
                  AND (COALESCE(m.session_ref, '') <> '' OR (EXISTS (SELECT 1 FROM member_assignments a WHERE a.member_id=m.id)
                       AND NOT EXISTS (SELECT 1 FROM events e WHERE e.member_id=m.id AND e.type='member.launch_attempted')))
                  AND NOT EXISTS (
                      SELECT 1 FROM members live JOIN roles r ON r.id = live.role_id
                      WHERE r.name = 'supervisor' AND live.factory_id = m.factory_id
                        AND live.harness_id = m.harness_id AND live.session_ref = m.session_ref
                        AND live.status NOT IN ('failed', 'stopped')
                        AND m.role_id IN (SELECT id FROM roles WHERE name = 'supervisor')
                        AND NOT EXISTS (SELECT 1 FROM events WHERE member_id = live.id AND type = 'member.attached')
                  )
                """, (member_id,)
            ).fetchone()
            if member is None or member['role_name'] == 'investigator':
                return
            pending = connection.execute(
                """
                SELECT 1 FROM events e
                WHERE e.factory_id = ? AND e.id > COALESCE((
                    SELECT MAX(id) FROM events
                    WHERE factory_id = ? AND member_id = ? AND type = 'member.stopped'
                ), 0) AND (
                    (e.type = 'message.sent' AND EXISTS (
                        SELECT 1 FROM messages m
                        WHERE m.factory_id = e.factory_id AND m.id = json_extract(e.data_json, '$.message_id')
                          AND m.to_member_id = ? AND m.delivered_at IS NULL
                    )) OR
                    (e.type IN ('task.claimed', 'task.unblocked') AND e.member_id = ?
                     AND EXISTS (SELECT 1 FROM tasks t WHERE t.id=e.task_id AND t.assignee_id=e.member_id
                                 AND t.state IN ('ready','in_progress'))
                     AND NOT EXISTS (
                         SELECT 1 FROM events done
                         WHERE done.factory_id = e.factory_id AND done.member_id = ?
                           AND done.type IN ('scheduler.prompt_completed', 'supervisor.prompt_completed')
                           AND json_extract(done.data_json, '$.event_id') = e.id
                     ))
                ) LIMIT 1
                """,
                (member["factory_id"], member["factory_id"], member_id, member_id, member_id, member_id),
            ).fetchone()
            if pending is None and (member["role_name"] != "supervisor" or not self._review(connection, member["factory_id"], member_id)):
                return
            if not member["resumable"]:
                if member["bound"]:
                    connection.execute("UPDATE members SET status='failed', updated_at=? WHERE id=?", (utc_now(), member_id))
                    self._event(connection, member, "member.failed", {"reason": "Pinned harness unavailable for assignment resume"})
                return
            if member["bound"]:
                if not assignment_slot_available(connection, member["factory_id"]):
                    return
            elif not member_slot_available(connection, member["factory_id"], member["role_name"]):
                return
            connection.execute(
                "UPDATE members SET status = 'starting', updated_at = ? WHERE id = ? AND status = 'stopped'",
                (utc_now(), member_id),
            )

            if member["bound"] and not assignment_slot_available(connection, member["factory_id"]):
                self._event(connection, {"factory_id": member["factory_id"], "id": member_id},
                            "member.assignment_resumed", {"assignment_capacity_full": True})

    def _retire_assignment(self, member: dict[str, Any]) -> bool:
        if member["role_name"] not in WORKER_ROLES:
            return False
        with self.db.transaction() as connection:
            now = utc_now()
            changed = connection.execute(
                """UPDATE members SET status='stopped', token_hash=NULL, updated_at=? WHERE id=? AND status='idle'
                   AND EXISTS (SELECT 1 FROM member_assignments a WHERE a.member_id=members.id)
                   AND NOT EXISTS (SELECT 1 FROM tasks t WHERE t.assignee_id=members.id AND t.state IN ('ready','in_progress'))
                   AND NOT EXISTS (SELECT 1 FROM messages m WHERE m.to_member_id=members.id AND m.delivered_at IS NULL)""",
                (now, member["id"]),
            ).rowcount
            if changed:
                connection.execute("UPDATE runs SET ended_at=?, exit_reason='assignment_inactive' WHERE member_id=? AND ended_at IS NULL",
                                   (now, member["id"]))
                self._event(connection, member, "member.stopped", {"reason": "assignment_inactive"})
            return bool(changed)

    def _workspace_config(self, member_id: str, incident: IncidentTurn | None = None) -> tuple[str, str, list[dict[str, str]]] | None:
        with self.db.connect() as connection:
            row = connection.execute(
                """
                SELECT m.factory_id, m.session_ref, f.worktree_root, h.supports_json, h.installed, h.healthy FROM members m
                JOIN factories f ON f.id = m.factory_id JOIN harnesses h ON h.id = m.harness_id
                WHERE m.id = ? AND m.status IN ('starting', 'idle', 'busy', 'blocked')
                  AND f.status = 'active'
                """, (member_id,)
            ).fetchone()
            if row is None:
                return None
            if not row["session_ref"] and connection.execute(
                "SELECT 1 FROM events WHERE member_id = ? AND type = 'member.launch_attempted' LIMIT 1",
                (member_id,),
            ).fetchone():
                raise WorktreeError("member launch outcome is ambiguous; session reference was not persisted")
            if not row["installed"] or not row["healthy"]:
                raise RuntimeError("harness is not installed and healthy")
            if not json.loads(row["supports_json"]).get("native_resume_verified"):
                raise RuntimeError("harness native continuation has not been verified")
            if incident:
                if not incident.valid(connection, 'queued'):
                    return None
                return (row['factory_id'], str(self.db.path.resolve().parent / 'investigator-worktrees'),
                        [{'id': 'xpedtr', 'path': incident.config['source_dir'], 'default_branch': 'HEAD'}])
            repos = [
                dict(repo) for repo in connection.execute(
                    "SELECT id, path, default_branch FROM factory_repos WHERE factory_id = ? ORDER BY id",
                    (row["factory_id"],),
                )
            ]
            return row["factory_id"], row["worktree_root"], repos

    def _begin(
        self, member_id: str, config: tuple[str, str, list[dict[str, str]]], workspace: Workspace,
        incident: IncidentTurn | None = None,
    ) -> tuple[dict[str, Any], str] | None:
        token = secrets.token_urlsafe(32)
        now = utc_now()
        with self.db.transaction() as connection:
            # A member adopts its role's current version when a session begins, never during a turn.
            connection.execute(
                """UPDATE members SET role_id=COALESCE((SELECT n.id FROM roles o JOIN roles n
                       ON n.factory_id=o.factory_id AND n.name=o.name AND n.active=1
                       WHERE o.id=members.role_id ORDER BY n.version DESC LIMIT 1), role_id) WHERE id=?""",
                (member_id,),
            )
            row = connection.execute(
                """
                SELECT m.*, f.status AS factory_status, f.worktree_root, f.policy_json,
                       h.kind AS harness_kind, h.native_resume_template, h.command, h.args_json, h.env_allowlist_json, h.supports_json, h.installed, h.healthy,
                       r.permission_mode AS role_mode, r.name AS role_name, r.version AS role_version, r.instructions, r.permissions_json,
                       model.cost_class, model.provider_model, model.provider, model.harness_id AS model_harness_id,
                       (SELECT e.effort FROM factory_role_effort e WHERE e.factory_id = m.factory_id AND e.role_name = r.name) AS effort
                FROM members m JOIN factories f ON f.id = m.factory_id
                JOIN harnesses h ON h.id = m.harness_id
                JOIN roles r ON r.id = m.role_id
                LEFT JOIN models model ON model.id = m.model_id
                WHERE m.id = ?
                """,
                (member_id,),
            ).fetchone()
            if row is None or row["factory_status"] != "active" or row["status"] not in {"starting", "idle", "busy", "blocked"}:
                return None
            member = dict(row)
            current_repos = [
                dict(repo) for repo in connection.execute(
                    "SELECT id, path, default_branch FROM factory_repos WHERE factory_id = ? ORDER BY id",
                    (member["factory_id"],),
                )
            ]
            if incident:
                if not incident.valid(connection, 'queued'):
                    return None
                member['effort'] = incident.config['effort']
                member['instructions'] = investigator.ROLE_INSTRUCTIONS
            elif (member["factory_id"], member["worktree_root"], current_repos) != config:
                raise WorktreeError("factory worktree configuration changed during provisioning")
            _scope_searches(member)
            supports = json.loads(member["supports_json"])
            if not member["installed"] or not member["healthy"]:
                raise RuntimeError("harness is not installed and healthy")
            if not supports.get("native_resume_verified"):
                raise RuntimeError("harness native continuation has not been verified")
            if member["model_id"]:
                if not member["provider_model"] or member["model_harness_id"] != member["harness_id"]:
                    raise ModelPolicyError("the selected model does not belong to this harness")
                policy = json.loads(member["policy_json"])
                decision = evaluate_model(policy, member["model_id"], member["cost_class"])
                if decision.outcome != "allow":
                    raise ModelPolicyError(decision.reason)
            member["cwd"] = str(workspace.cwd)
            member["repositories"] = {key: str(path) for key, path in workspace.repositories.items()}
            if member["role_name"] == "supervisor" or (not member["session_ref"] and len(workspace.repositories) > 1):
                connection.execute("UPDATE members SET session_cwd=? WHERE id=?", (member["cwd"], member_id))
            open_run = connection.execute(
                "SELECT id FROM runs WHERE member_id = ? AND ended_at IS NULL ORDER BY started_at DESC LIMIT 1",
                (member_id,),
            ).fetchone()
            if member["status"] != "starting" or open_run is None:
                run_id = f"run_{uuid.uuid4().hex[:12]}"
                connection.execute(
                    "UPDATE runs SET ended_at = ?, exit_reason = 'daemon_restart' WHERE member_id = ? AND ended_at IS NULL",
                    (now, member_id),
                )
                connection.execute(
                    """
                    INSERT INTO runs(id, factory_id, member_id, harness_id, model_id, role_version, task_id, started_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (run_id, member["factory_id"], member_id,
                     member["harness_id"], member["model_id"], f"{member['role_name']}@{member['role_version']}",
                     member["current_task_id"], now),
                )
            else:
                run_id = open_run["id"]
            member["run_id"] = run_id
            connection.execute(
                "UPDATE members SET status = 'starting', token_hash = ?, updated_at = ? WHERE id = ?",
                (hashlib.sha256(token.encode()).hexdigest(), now, member_id),
            )
            binding = member_id
            if member["role_name"] == "supervisor" and member["session_ref"]:
                binding = mcp_readiness.supervisor_binding(connection, member)
            member["token_file"] = self._token_file(binding, token)
            return member, token

    def _token_file(self, binding: str, token: str) -> str:
        directory = self.db.path.resolve().parent / "mcp-tokens" / "members"
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        path = directory / binding
        fd, temporary = tempfile.mkstemp(dir=directory)
        try:
            with os.fdopen(fd, "w") as handle:
                handle.write(token)
            os.replace(temporary, path)
        finally:
            Path(temporary).unlink(missing_ok=True)
        return str(path)

    def _event(self, connection: Any, member: dict[str, Any], event_type: str, data: dict[str, Any]) -> int:
        event = connection.execute(
            """
            INSERT INTO events(factory_id, ts, actor, type, member_id, data_json)
            VALUES (?, ?, 'scheduler', ?, ?, ?)
            """,
            (member["factory_id"], utc_now(), event_type, member["id"], json.dumps(data)),
        )

        if event_type == "member.failed":
            health.queue_member_failure(self.service, connection, member["factory_id"], member["id"], event.lastrowid, data["reason"],
                                        connection_incident=data.get("connection_incident"))
        return event.lastrowid

    def _assignment_exception(self, connection: Any, member: dict[str, Any]) -> tuple[str, str, str] | None:
        row = connection.execute(
            """WITH assignments AS (
                   SELECT t.id AS task, t.title, t.assignee_id AS owner, owner.status, claim.id AS claim,
                          COALESCE(json_extract(claim.data_json,'$.assigned_by'),claim.actor) AS lead FROM tasks t JOIN members owner ON owner.id=t.assignee_id
                   JOIN events claim ON claim.id=(SELECT MAX(c.id) FROM events c WHERE c.factory_id=t.factory_id
                       AND c.task_id=t.id AND c.type='task.claimed')
                   WHERE t.factory_id=:factory AND t.state IN ('ready','in_progress')
                     AND owner.status IN ('failed','idle','stopped','blocked') AND owner.id<>:lead
                     AND claim.member_id=owner.id AND COALESCE(json_extract(claim.data_json,'$.assigned_by'),claim.actor)=:lead
               ), signals AS (
                   SELECT a.*, CASE WHEN status='failed' THEN (SELECT MAX(f.id) FROM events f
                       WHERE f.factory_id=:factory AND f.member_id=a.owner AND f.type='member.failed')
                   ELSE (SELECT MIN(sent.id) FROM events sent JOIN messages m
                       ON m.id=json_extract(sent.data_json,'$.message_id')
                       WHERE sent.factory_id=:factory AND sent.type='message.sent' AND sent.task_id=a.task
                         AND sent.id>a.claim AND m.from_member_id=a.lead AND m.to_member_id=a.owner
                         AND NOT EXISTS (SELECT 1 FROM messages reply WHERE reply.factory_id=:factory
                             AND reply.task_id=a.task AND reply.from_member_id=a.owner
                             AND reply.to_member_id=a.lead AND reply.rowid>m.rowid)) END AS trigger_id
                   FROM assignments a
               ) SELECT s.* FROM signals s JOIN events trigger ON trigger.id=s.trigger_id
               LEFT JOIN messages followup ON followup.id=json_extract(trigger.data_json,'$.message_id')
               WHERE (s.status='failed' OR julianday(followup.created_at)<=julianday('now','-15 minutes'))
                 AND NOT EXISTS (SELECT 1 FROM events checked WHERE checked.factory_id=:factory
                     AND checked.type='scheduler.assignment_checked' AND json_extract(checked.data_json,'$.claim_id')=s.claim
                     AND json_extract(checked.data_json,'$.trigger_id')=s.trigger_id)
               ORDER BY s.trigger_id, s.claim LIMIT 1""", {"factory": member["factory_id"], "lead": member["id"]},
        ).fetchone()
        if row is None:
            return None
        issue = "assignment owner failed" if row["status"] == "failed" else "overdue owner reply"
        return ("assignment", f"{row['claim']}:{row['trigger_id']}",
                f"Xpedtr event: {issue}. Task {row['task']}: {row['title']}. Owner: {row['owner']}. "
                "Check the board, preserve existing work, and resolve or record the blocker. "
                "Do not repeat an unanswered ping, restart implementation, or infer completion.")

    def _next(self, member: dict[str, Any]) -> tuple[str, str, str] | None:
        with self.db.connect() as connection:
            factory_status = connection.execute(
                "SELECT status FROM factories WHERE id = ?", (member["factory_id"],)
            ).fetchone()
            if factory_status is None:
                return None
            control = connection.execute(
                """SELECT id, type FROM events e
                   WHERE e.factory_id = ? AND e.member_id = ?
                     AND e.type IN ('factory.agent_pause', 'factory.agent_resume')
                     AND e.id NOT IN (
                         SELECT json_extract(data_json, '$.event_id') FROM events
                         WHERE factory_id = ? AND member_id = ?
                           AND type IN ('scheduler.prompt_completed', 'supervisor.prompt_completed',
                                        'scheduler.prompt_steered')
                           AND json_extract(data_json, '$.event_id') IS NOT NULL
                     )
                   ORDER BY e.id LIMIT 1""",
                (member["factory_id"], member["id"], member["factory_id"], member["id"]),
            ).fetchone()
            if control:
                if control["type"] == "factory.agent_pause":
                    prompt = _FACTORY_PAUSE_PROMPT
                elif control["type"] == "factory.agent_resume" and factory_status["status"] == "active":
                    prompt = (
                        "Xpedtr event: factory resumed. Continue your assigned work from the current state. "
                        "Check the board and any queued instructions before acting."
                    )
                else:
                    prompt = None
                if prompt:
                    return ("factory_control", str(control["id"]), prompt)
            if factory_status["status"] == "paused":
                return None
            # Alternate overdue reviews with regular work under continuous traffic.
            if member["role_name"] == "supervisor" and member.get("review_next"):
                if review := self._review(connection, member["factory_id"], member["id"]):
                    return review
            if member["role_name"] in {"team-lead", "supervisor"}:
                if intervention := stage_accountability.next_intervention(connection, member):
                    return intervention
            message = connection.execute(
                """
                SELECT m.id, m.body, m.task_id, m.created_at, t.state FROM messages m
                LEFT JOIN tasks t ON t.id=m.task_id AND t.factory_id=m.factory_id
                WHERE m.factory_id = ? AND m.to_member_id = ? AND m.delivered_at IS NULL
                ORDER BY m.created_at, m.rowid LIMIT 1
                """,
                (member["factory_id"], member["id"]),
            ).fetchone()
            newer_claim = """EXISTS (SELECT 1 FROM events c WHERE c.task_id=e.task_id
                             AND c.type='task.claimed' AND c.id>e.id)"""
            event = connection.execute(
                f"""
                SELECT e.id, e.type, CASE WHEN e.type='member.spawn_requested' AND ({newer_claim}
                    OR t.state IN ('backlog','blocked','waiting_user','done','rejected')
                    OR (t.assignee_id IS NOT NULL AND t.assignee_id!=e.member_id)
                    OR (t.assignee_id IS NULL AND EXISTS (SELECT 1 FROM events c WHERE c.task_id=e.task_id
                        AND c.type='task.claimed' AND c.member_id=e.member_id AND c.id<e.id)))
                    THEN NULL ELSE e.task_id END AS task_id, e.ts, e.data_json FROM events e
                LEFT JOIN tasks t ON t.id = e.task_id AND t.factory_id = e.factory_id
                WHERE e.factory_id = ?
                  AND ((e.type IN ('member.spawn_requested', 'task.claimed') AND e.member_id = ?
                        AND (e.type='member.spawn_requested' OR (t.assignee_id=e.member_id AND t.state IN ('ready','in_progress') AND NOT {newer_claim}))
                        AND json_extract(e.data_json, '$.spawn_assignment') IS NOT 1)
                    OR (e.type = 'scheduler.ready_work' AND e.member_id = ? AND {UNOWNED_WORK}
                        AND NOT EXISTS (SELECT 1 FROM events change WHERE change.task_id = t.id
                            AND change.id > e.id AND change.type IN ('task.transitioned','task.blocked','task.unblocked','scheduler.ready_work','scheduler.assignment_queued')))
                    OR (e.type='task.blocked' AND ?='team-lead' AND t.state='blocked' AND t.blocked_on='member'
                        AND json_extract(e.data_json,'$.on')='member'
                        AND NOT EXISTS (SELECT 1 FROM events newer WHERE newer.task_id=t.id AND newer.id>e.id
                            AND newer.type IN ('task.blocked','task.unblocked','task.transitioned'))
                        AND ?=(SELECT COALESCE(json_extract(c.data_json,'$.assigned_by'),c.actor) FROM events c
                            WHERE c.task_id=t.id AND c.type='task.claimed' AND c.member_id=t.assignee_id
                            ORDER BY c.id DESC LIMIT 1))
                    OR (e.type='scheduler.blocker_review' AND e.member_id=?
                        AND {actionable_review('e')}
                        AND NOT EXISTS (SELECT 1 FROM events n WHERE n.factory_id=e.factory_id AND n.id>e.id
                            AND n.type IN ('scheduler.blocker_review','scheduler.blockers_reviewed')))
                    OR (e.type = 'task.unblocked' AND t.state IN ('ready','in_progress') AND t.assignee_id=?
                        AND NOT {newer_claim}
                        AND (e.member_id = t.assignee_id OR (e.member_id IS NULL
                         AND json_extract(e.data_json, '$.inbox_id') IS NULL))))
                  AND e.id NOT IN (
                      SELECT json_extract(data_json, '$.event_id') FROM events
                      WHERE factory_id = ? AND member_id = ?
                        AND type IN ('scheduler.prompt_completed', 'supervisor.prompt_completed')
                        AND json_extract(data_json, '$.event_id') IS NOT NULL
                  )
                ORDER BY e.id LIMIT 1
                """,
                (member["factory_id"], member["id"], member["id"], member["role_name"], member["id"], member["id"], member["id"],
                 member["factory_id"], member["id"]),
            ).fetchone()
            if message and (event is None or message["created_at"] < event["ts"]):
                prompt = f"Message {message['id']}:\n"
                if message["task_id"]:
                    prompt += f"Task: {message['task_id']}\n"
                if message["state"] == "backlog":
                    prompt += ("This task is parked in Backlog. This message is context, not an assignment or "
                               "authorization to resume work. Do not execute it or reopen the task.\n")
                    if member["role_name"] == "supervisor":
                        prompt += "Record any scoped user decision without changing the parked status.\n"
                if can_reply_to_chat(connection, member["factory_id"], member["id"], message["id"]):
                    prompt += ("The operator started this chat; answering is not initiating user contact. Reply once with the "
                               f"Xpedtr MCP tool message.send(to=\"user\", in_reply_to=\"{message['id']}\", body=...). "
                               "Do not open an Inbox question for this reply.\n")
                if member["role_name"] == "supervisor" and message["state"] != "backlog" and connection.execute(
                    """SELECT 1 FROM inbox_items WHERE factory_id = ? AND kind = 'user.ask'
                       AND json_extract(details_json, '$.reply_message_id') = ? LIMIT 1""",
                    (member["factory_id"], message["id"]),
                ).fetchone():
                    prompt += ("Triage this reply. Record the user's decision if one was made and act on everything it allows. "
                               "Park the whole task only if the whole task was deferred. If only part was deferred, record "
                               "that separately and keep the remaining scope moving. Send the decision to the lead, unblock "
                               f"what it resolves and move eligible work to ready. {HANDOFF_ROUTING}\n")
                prompt += f"{message['body']}\nAcknowledge this message with message.ack."
                return ("message", message["id"], prompt)
            if event:
                task = None
                if event["task_id"]:
                    task = connection.execute(
                        """SELECT t.title, t.body, t.acceptance_json, t.stage, p.gates_json FROM tasks t
                           JOIN pipeline_stages p ON p.factory_id=t.factory_id AND p.name=t.stage
                           WHERE t.id = ? AND t.factory_id = ?""",
                        (event["task_id"], member["factory_id"]),
                    ).fetchone()
                prompt = f"Xpedtr event: {event['type']}."
                if replaced := json.loads(event["data_json"] or "{}").get("replaces"):
                    prompt += (f" You are a new lead replacing {replaced}, which failed in a turn whose outcome is unknown. "
                               "Nothing from its session or mailbox was passed to you; do not repeat its messages or "
                               "actions. Reconcile from the current board (task.list, task.get, member.list), keep "
                               "existing owners and holds unless the board shows they are resolved, and take open "
                               "questions about its intent to the supervisor only.")
                if event["type"] == "scheduler.blocker_review":
                    return ("blocker_review", str(event["id"]), prompt +
                            f" Changed or overdue blockers: {', '.join(json.loads(event['data_json']).get('tasks', []))}. "
                            "Read these tasks with task.get and clear every block you can now. A wait for an approval, "
                            "acceptance, confirmation or input that the factory can decide or produce itself is not a "
                            "blocker: decide it, record the decision, task.unblock and tell the owner to continue. "
                            "Keep a block only for a concrete outstanding condition, with the responsible member (owner), "
                            "the condition (reason) and a prerequisite id (wake_task) or a real follow_up_at via task.block. "
                            "Move work the user deferred to backlog with task.transition(id, to='backlog', note=reason) "
                            "and do not start it. Only spend, credentials or an irreversible step wait for the user. "
                            "Do not duplicate questions or repeat pings when nothing has changed.")
                if event["type"] == "member.spawn_requested":
                    prompt += f"\nRole: {member['role_name']}"
                    if not _native_instructions(member):
                        prompt += f"\n{member['instructions']}"
                if event["type"] == "scheduler.ready_work":
                    stage = task["stage"]
                    direction = {
                        "ready": "Plan the work and advance it through the configured pipeline.",
                        "plan": "Complete the plan and arrange the implementation handoff.",
                        "implement": "Assign the implementation to a suitable implementer.",
                        "review": "Assign an independent reviewer for the existing artifact and evidence.",
                        "verify": "Assign an independent verifier for the reviewed artifact.",
                        "integrate": "Assign an integrator; factory policy says whether it pushes and merges.",
                    }.get(stage, "Select a member with the permissions required for this configured stage.")
                    prompt += (f"\nCoordinate the unowned {stage} stage. {direction} Stage gates: {task['gates_json']}. "
                               "Use member.spawn(role, task) for a task-specific worker; rework resumes the original role session. "
                               "At capacity, leave the handoff pending, not blocked; you remain accountable until pickup. Do not repeat finished stages or pass an independent gate yourself. If assignment otherwise cannot "
                               "proceed, resolve the cause yourself and record what you did.")
                if len(member["repositories"]) > 1:
                    prompt += "\nRepository worktrees (repository id to path): " + json.dumps(member["repositories"])
                if task:
                    prompt += (f"\nTask {event['task_id']} ({task['stage']}): {task['title']}\n{task['body']}"
                               f"\nAcceptance: {task['acceptance_json']}\nRead the current findings and evidence with task.get.")
                if task and task["stage"] == "integrate" and member["role_name"] == "integrator":
                    prompt += ("\nIf the agreed deliverable is a design-only handoff, check the recorded decision, "
                               "acceptance criteria, independent review and verification of the exact design. When "
                               "they agree, use task.transition to advance only this card to its configured next stage, "
                               "citing the artifact and decision in note. No merge or push is needed. This is not "
                               "permission to implement, execute, or unblock other tasks. If a repository change is "
                               "required or scope is unclear, do not use a design handoff instead.")
                if task and member["role_name"] in {"reviewer", "verifier"} and event["type"] in {
                    "member.spawn_requested", "task.claimed", "task.unblocked"
                }:
                    prompt += ("\nFor required corrections, record the finding and return the active task to implement "
                               "with task.transition if that stage exists. Blocking on the implementer is not a rework "
                               "handoff. For a genuine blocker, notify the coordinating lead with a task-linked message.")
                data = json.loads(event["data_json"])
                if event["type"] == "task.blocked":
                    prompt += (f"\nCoordinate this member blocker: {data['reason']}\nInspect task.get and existing handoffs. "
                               "If the member waits for your acceptance, confirmation or an input you can decide or find, "
                               "decide it now, task.unblock and tell the member to continue via task-linked message.send. "
                               "If findings call for rework, task.unblock, then tell the assigned reviewer or verifier "
                               "to return it to implement with task.transition. Do not pass their gate. For a real missing "
                               "prerequisite, keep the block and contact the responsible member. Only spend, credentials "
                               "or an irreversible step go to the user (user.ask with needs). A board note alone does "
                               "not notify anyone.")
                if event["type"] == "task.unblocked" and "answer" in data:
                    prompt += "\nUser answer: " + json.dumps(data["answer"], ensure_ascii=False)
                return ("event", str(event["id"]), prompt)
            if member["role_name"] == "team-lead" and time.monotonic() >= member.get("next_handoff_check", 0):
                member["next_handoff_check"] = time.monotonic() + 30
                if issue := self._assignment_exception(connection, member):
                    return issue
            scheduled = "NOT EXISTS (SELECT 1 FROM events a WHERE a.member_id=m.id AND a.type='member.attached')"
            lead = connection.execute(
                f"""SELECT m.id FROM members m JOIN roles r ON r.id=m.role_id
                    WHERE m.factory_id=? AND r.name='team-lead' AND m.status IN ('starting','idle','busy') AND {scheduled}
                      AND EXISTS (SELECT 1 FROM json_each(r.permissions_json) WHERE value IN ('task.triage','task.*'))
                    ORDER BY m.rowid DESC LIMIT 1""",
                (member["factory_id"],),
            ).fetchone()
            owns_intake = member["id"] == lead["id"] if lead else member["role_name"] == "supervisor" and any(
                scope in ("task.triage", "task.*") for scope in json.loads(member["permissions_json"])
            )
            # A batch stays unreviewed until its turn ends, so wait out a turn the previous owner may still be running.
            if owns_intake and not connection.execute(
                f"""SELECT 1 FROM members m JOIN roles r ON r.id=m.role_id WHERE m.factory_id=? AND m.id<>?
                    AND r.name IN ('supervisor','team-lead') AND m.status='busy' AND {scheduled}""",
                (member["factory_id"], member["id"]),
            ).fetchone():
                intake = connection.execute(
                    """SELECT MAX(e.id) FROM events e JOIN tasks t ON t.id = e.task_id
                       WHERE e.factory_id = ? AND (e.type IN ('task.created','task.unblocked') OR
                           (e.type='task.transitioned' AND json_extract(e.data_json,'$.to')='new'))
                         AND t.stage = 'new' AND t.state IN ('new','in_progress') AND t.assignee_id IS NULL
                         AND e.id > COALESCE((SELECT MAX(json_extract(data_json,'$.through_event_id'))
                             FROM events WHERE factory_id = e.factory_id AND type = 'scheduler.intake_reviewed'), 0)""",
                    (member["factory_id"],),
                ).fetchone()[0]
                if intake:
                    successor = connection.execute(
                        "SELECT name FROM pipeline_stages WHERE factory_id=? AND position=1", (member["factory_id"],)
                    ).fetchone()[0]
                    if lead:
                        return ("intake", str(intake), "Triage the intake backlog using Xpedtr MCP. Review the unassigned "
                                "new-stage tasks, not parked backlog cards. Read each card with task.get. Move every unfinished "
                                "card that serves an objective to the configured next stage "
                                f"({successor}) using task.transition; write missing acceptance criteria yourself with "
                                "task.update. Do not rerun completed work or close intake as completed. Move explicit "
                                "deferrals to backlog with task.transition and a reason. Keep only concrete outstanding "
                                "waits blocked.")
                    return ("intake", str(intake), "Triage the intake backlog using Xpedtr MCP. Review the unassigned "
                            "new-stage tasks, not parked backlog cards. Move every unfinished card that serves the user's goal "
                            f"to the configured next stage ({successor}) using task.transition; write missing acceptance "
                            "criteria yourself with task.update. Do not close intake as completed. Move deferred work to "
                            "backlog with task.transition and a reason. Keep only concrete outstanding waits blocked.")
            if member["role_name"] == "supervisor":
                return self._review(connection, member["factory_id"], member["id"])
            return None

    def _set_status(self, member_id: str, status: str, allowed: tuple[str, ...], *, allow_paused: bool = False) -> bool:
        with self.db.transaction() as connection:
            if status == "busy" and connection.execute(
                """SELECT COUNT(*) >= COALESCE((SELECT CAST(value_json AS INTEGER)
                   FROM installation_settings WHERE key='host_concurrency_cap'), 8)
                   FROM members m WHERE m.status='busy' AND NOT EXISTS (
                       SELECT 1 FROM events e WHERE e.factory_id=m.factory_id
                         AND e.type='member.attached' AND e.member_id=m.id)"""
            ).fetchone()[0]:
                return False
            result = connection.execute(
                f"""
                UPDATE members SET status = ?, updated_at = ?
                WHERE id = ? AND status IN ({','.join('?' for _ in allowed)})
                AND (? <> 'busy' OR EXISTS (
                    SELECT 1 FROM factories f WHERE f.id = members.factory_id
                    AND (f.status = 'active' OR (? = 1 AND f.status = 'paused'))
                ))
                """,
                (status, utc_now(), member_id, *allowed, status, int(allow_paused)),
            )
            return result.rowcount == 1

    async def _watch_stop(self, member_id: str, incident: IncidentTurn | None = None) -> None:
        while True:
            with self.db.connect() as connection:
                if incident and not incident.valid(connection, 'running'):
                    return
                row = connection.execute(
                    """
                    SELECT m.status, f.status AS factory_status FROM members m
                    JOIN factories f ON f.id = m.factory_id WHERE m.id = ?
                    """, (member_id,)
                ).fetchone()
            if row is None or row["status"] in {"stopped", "failed"} or row["factory_status"] == "archived":
                return
            await asyncio.sleep(self.poll_interval)

    async def _send_turn(self, client, text, intervention=None):
        if intervention:
            member, selected = intervention
            with self.db.connect() as con:
                if stage_accountability.next_intervention(con, member) != selected:
                    return None
        return await client.prompt(text)

    async def _prompt(self, client: ACPClient | CLIHarness, member_id: str, text: str, incident: IncidentTurn | None = None,
                      intervention=None) -> bool | None:
        turn = asyncio.create_task(self._send_turn(client, text, intervention))
        stop = asyncio.create_task(self._watch_stop(member_id, incident))
        try:
            done, _ = await asyncio.wait((turn, stop), return_when=asyncio.FIRST_COMPLETED)
            if stop in done:
                turn.cancel()
                await asyncio.gather(turn, return_exceptions=True)
                return False
            result = await turn
            if result is None:
                return None
            if incident and result.get('stopReason') != 'end_turn':
                raise ACPError(f"Investigation did not finish: {result.get('stopReason')}")
            return True
        finally:
            stop.cancel()
            if not turn.done():
                turn.cancel()
            await asyncio.gather(turn, stop, return_exceptions=True)

    def _finish_item(self, member: dict[str, Any], kind: str, item_id: str, *, reconcile_mcp=False) -> None:
        with self.db.transaction() as connection:
            if kind == "message":
                result = connection.execute(
                    "UPDATE messages SET delivered_at = ? WHERE id = ? AND factory_id = ? AND to_member_id = ? AND delivered_at IS NULL",
                    (utc_now(), item_id, member["factory_id"], member["id"]),
                )
                if result.rowcount:
                    self._event(connection, member, "message.delivered", {"message_id": item_id})
            elif kind == "factory_review":
                ticket = json.loads(item_id)
                requested = ticket.pop("review_blockers", {})
                current = supervision_gaps(connection, member["factory_id"])
                unresolved = {}
                reviewed_at = utc_now()
                for task, gap in requested.items():
                    if current.get(task, {}).get("episode") == gap["episode"]:
                        unresolved[task] = {**current[task], "misses": gap.get("misses", 0) + 1,
                                            "first_review": gap.get("first_review", reviewed_at)}
                ticket["unresolved_blockers"] = unresolved
                self._event(connection, member, "scheduler.factory_reviewed", ticket)
            elif kind == "blocker_review":
                finish_review(self.service, connection, member["factory_id"], member["id"], int(item_id))
            elif kind == "assignment":
                claim, trigger = map(int, item_id.split(":"))
                self._event(connection, member, "scheduler.assignment_checked", {"claim_id": claim, "trigger_id": trigger})
            elif kind == "handoff":
                self._event(connection, member, "scheduler.handoff_checked", {"claim_id": int(item_id)})
            elif kind == "intake":
                self._event(connection, member, "scheduler.intake_reviewed", {"through_event_id": int(item_id)})
            else:
                self._event(connection, member, "scheduler.prompt_completed", {"event_id": int(item_id)})
            if reconcile_mcp and mcp_readiness.needs_check(connection, member["id"]):
                self._event(connection, member, "mcp.reconciliation_pending", {})

        member["review_next"] = kind != "factory_review"

    async def _member(self, member_id: str) -> None:
        member: dict[str, Any] | None = None
        client: ACPClient | CLIHarness | None = None
        failure: str | None = None
        transcript: Transcript | None = None
        episode = None
        managed = False
        work_in_flight = False
        incident = None
        resources = ExitStack()
        try:
            if not resources.enter_context(turn_admission(self.db.path.parent)):
                return
            with self.db.connect() as connection:
                role = connection.execute("""SELECT r.name,r.source,m.session_ref,m.session_cwd, EXISTS (SELECT 1 FROM events e WHERE
                    e.factory_id=m.factory_id AND e.member_id=m.id AND e.actor='monitor' AND e.type='member.spawn_requested') AS scheduled
                    FROM members m JOIN roles r ON r.id=m.role_id WHERE m.id=?""", (member_id,)).fetchone()
                if role and role['name'] == 'investigator' and role['source'] == 'monitor':
                    managed = True
                    if not role['scheduled']:
                        raise WorktreeError('Investigator has no monitor authorization.')
                    incident = IncidentTurn.pending(connection, member_id)
                    if not incident or not incident.valid(connection, 'queued'):
                        return  # Do not replay a possibly side-effecting interrupted turn.
                elif connection.execute("""SELECT 1 FROM members m JOIN runs r ON r.member_id=m.id
                        WHERE m.id=? AND m.status='busy' AND r.ended_at IS NULL AND r.transcript_ref IS NOT NULL""",
                                        (member_id,)).fetchone():
                    work_in_flight = True
                    raise WorktreeError('Daemon restarted during work; inspect the session before replay.')
            config = self._workspace_config(member_id, incident)
            if config is None:
                return
            if role and role["name"] == "supervisor":
                if role["session_ref"]:
                    saved_cwd = self.service._member_cwd(
                        {"id": member_id, "factory_id": config[0], "role_name": "supervisor"}
                    )
                    if not saved_cwd or not Path(saved_cwd).is_dir():
                        raise WorktreeError("cannot recover the supervisor session's original directory")
                    cwd = Path(saved_cwd)
                else:
                    cwd = resolve_worktree_root(config[1])
                    try:
                        cwd.mkdir(parents=True, exist_ok=True)
                    except OSError as error:
                        raise WorktreeError(f"cannot create factory worktree root: {cwd}") from error
                workspace = Workspace(cwd=cwd, repositories={})
            else:
                resuming = role and role["session_ref"]
                saved_root = role["session_cwd"] if resuming and not incident else None
                if saved_root and not Path(saved_root).is_dir():
                    raise WorktreeError("cannot recover the member session's original directory")
                # A worker session launched in its own directory (<root>/<member>) or repo worktree
                # (<root>/<member>/<repo>) resumes there.
                saved = Path(saved_root) if saved_root else None
                base = saved and (saved.parent if saved.name == member_id
                                  else saved.parents[1] if saved.parent.name == member_id else saved)
                provisioning = asyncio.create_task(
                    asyncio.to_thread(provision_worktrees, base or config[1], member_id, config[2])
                )
                try:
                    workspace = await asyncio.shield(provisioning)
                except asyncio.CancelledError:
                    await asyncio.gather(provisioning, return_exceptions=True)
                    raise
                if saved_root:
                    workspace = Workspace(cwd=Path(saved_root), repositories=workspace.repositories)
                elif not resuming and len(workspace.repositories) > 1:
                    cwd = resolve_worktree_root(config[1])
                    if role and role["name"] in WORKER_ROLES:
                        # Workers never share the factory root: without one assigned repository they start
                        # in their own directory, which holds only their worktrees.
                        cwd = workspace.cwd
                        with self.db.connect() as connection:
                            assigned = [row["repo_id"] for row in connection.execute(
                                """SELECT tr.repo_id FROM members m JOIN task_repos tr ON tr.task_id=m.current_task_id
                                   WHERE m.id=?""", (member_id,))]
                        if len(assigned) == 1:
                            cwd = workspace.repositories.get(assigned[0])
                        if cwd is None or cwd.is_symlink() or not cwd.is_dir() or cwd == resolve_worktree_root(config[1]):
                            raise WorktreeError("assigned repository has no isolated worktree for this member"
                                                if len(assigned) == 1 else "worker has no isolated directory")
                    workspace = Workspace(cwd=cwd, repositories=workspace.repositories)
            if incident and not investigator.is_source_available(str(workspace.cwd)):
                raise WorktreeError('Committed investigator workspace is not an Xpedtr checkout.')
            started = self._begin(member_id, config, workspace, incident)
            if started is None:
                return
            member, token = started
            verify = self.probes is not None and not managed
            key = mcp_readiness.digest(token)
            active_session: str | None = None
            pending_usage: dict[str, dict[str, Any]] = {}

            def save_usage(session_id: str, snapshot: dict[str, Any]) -> None:
                with self.db.transaction() as connection:
                    row = connection.execute(
                        """SELECT usage_json FROM runs
                           WHERE id = ? AND member_id = ? AND factory_id = ?
                             AND transcript_ref = ? AND ended_at IS NULL
                             AND EXISTS (SELECT 1 FROM members
                                         WHERE id = ? AND token_hash = ?)""",
                        (member["run_id"], member_id, member["factory_id"], session_id,
                         member_id, hashlib.sha256(token.encode()).hexdigest()),
                    ).fetchone()
                    if row is None:
                        return
                    previous = json.loads(row["usage_json"]) if row["usage_json"] else None
                    merged = _merge_usage(snapshot, previous, member["run_id"])
                    connection.execute(
                        """UPDATE runs SET usage_json = ?
                           WHERE id = ? AND member_id = ? AND factory_id = ?
                             AND transcript_ref = ? AND ended_at IS NULL
                             AND EXISTS (SELECT 1 FROM members
                                         WHERE id = ? AND token_hash = ?)""",
                        (json.dumps(merged), member["run_id"], member_id, member["factory_id"],
                         session_id, member_id, hashlib.sha256(token.encode()).hexdigest()),
                    )

            async def permission(params: dict[str, Any]) -> str | None:
                return await self.permission(member_id, params)

            async def update(params: dict[str, Any]) -> None:
                observation = _usage_snapshot(params)
                if observation is None:
                    return
                session_id, snapshot = observation
                if active_session is None:
                    if session_id in pending_usage or len(pending_usage) < 32:
                        pending_usage[session_id] = _merge_usage(snapshot, pending_usage.get(session_id), member["run_id"])
                elif session_id == active_session:
                    save_usage(session_id, snapshot)

            session_ref = member['session_ref']
            effort = member['effort']

            async def cli_update(event):
                if verify and (probe := self.probes.get(key)):
                    probe.observe(event_text(event))
                if verify and (reason := mcp_readiness.tool_failure(event)):
                    mcp_readiness.report(self.service, member_id, reason)

            async def make_client():
                nonlocal transcript, effort
                session_name = "@" + member["handle"].lstrip("@")
                if member["harness_kind"] in CLI_KINDS:
                    mode = member["role_mode"] or json.loads(member["policy_json"]).get("permission_mode", "ask")
                    return CLIHarness(
                        member["harness_kind"], member["command"], json.loads(member["args_json"]),
                        cwd=member["cwd"], env_allowlist=json.loads(member["env_allowlist_json"]),
                        permission_mode=mode, mcp_env=self.mcp_env, instructions=member["instructions"],
                        session_name=session_name, update=incident.observe_cli if incident else cli_update,
                    )
                else:
                    launch_args = json.loads(member["args_json"])
                    is_xkodr = Path(member["command"]).name == "xkodr-acp"
                    if is_xkodr and not any(arg.split("=", 1)[0] in {"--role-instructions", "--role-instructions-file"} for arg in launch_args):
                        # Old adapters silently ignore the session metadata. Require the matching CLI option,
                        # but leave the process default empty: the role itself travels only on new/load.
                        launch_args.append("--role-instructions=")
                    if member["effort"] and is_xkodr:
                        # xkodr-acp has no effort option; it takes thread config overrides, but the app-server rejects them for a thread it already loaded, so only a new session gets one.
                        if not session_ref and member["effort"]:
                            launch_args += ["-c", f"model_reasoning_effort={json.dumps(member['effort'])}"]
                        effort = None
                    if incident and is_xkodr and not session_ref:
                        roots = await asyncio.to_thread(commit_metadata_roots, workspace.cwd)
                        launch_args += ['--sandbox', 'workspace-write', '-c', f'sandbox_workspace_write.writable_roots={json.dumps(roots)}']
                    transcript = Transcript(
                        self.db, member["factory_id"], member_id, member["run_id"],
                        hashlib.sha256(token.encode()).hexdigest(), session_ref,
                    )
                    def observe(params):
                        if verify and params.get('sessionId') == session_ref and (probe := self.probes.get(key)):
                            change = params.get('update') or {}
                            if change.get('sessionUpdate') == 'agent_message_chunk':
                                probe.observe((change.get('content') or {}).get('text'))
                        if (verify and params.get('sessionId') == active_session and transcript.active
                                and isinstance(params.get('update'), dict)
                                and (reason := mcp_readiness.tool_failure(params['update']))):
                            mcp_readiness.report(self.service, member_id, reason)
                        transcript.observe(params)
                        if incident:
                            incident.observe_acp(params, active_session)

                    return ACPClient(
                        member["command"], launch_args, cwd=member["cwd"],
                        env_allowlist=json.loads(member["env_allowlist_json"]),
                        permission=permission, update=update, observe=observe,
                        check_role_version=not managed,
                        xkodr_role=member["instructions"] if is_xkodr else None,
                        xkodr_session_name=session_name if is_xkodr else None,
                    )
            client = await make_client()
            async def reserve_turn():
                while not self._set_status(member_id, "busy", ("starting",)):
                    with self.db.connect() as con:
                        if not con.execute("SELECT 1 FROM members WHERE id=? AND status='starting' AND token_hash=?",
                                           (member_id, key)).fetchone():
                            raise asyncio.CancelledError
                    await asyncio.sleep(self.poll_interval)

            async def check_board():
                with self.db.connect() as con:
                    before = con.execute('SELECT COALESCE(MAX(id),0) FROM events').fetchone()[0]
                probe = mcp_readiness.Probe(member_id)
                self.probes[key] = probe
                try:
                    if not await asyncio.wait_for(self._prompt(client, member_id, probe.prompt), 120):
                        raise asyncio.CancelledError
                    if not probe.confirmed:
                        raise ACPError("MCP readiness: no authenticated factory.context call")
                    with self.db.transaction() as con:
                        if con.execute("SELECT 1 FROM events WHERE member_id=? AND type='mcp.failed' AND id>?",
                                       (member_id, before)).fetchone():
                            raise ACPError("MCP failure during verification")
                        self._event(con, member, "mcp.verified", {"run_id": member["run_id"]})
                finally:
                    self.probes.pop(key, None)

            digest = catalog_digest()

            recovery_reload_sent = False

            async def reload_tools(*, recovery=False):
                socket = request = None
                try:
                    socket = str(tool_refresh.control_socket(client.args, client.env)[0])
                    sent, request = self.tool_reloads.get(socket, (0.0, None))
                    if request is None or time.monotonic() - sent > 30 or (recovery and request.done()):
                        # One request covers every loaded thread, so members resuming together share it.
                        request = asyncio.ensure_future(tool_refresh.reload(socket))
                        self.tool_reloads[socket] = time.monotonic(), request
                    await asyncio.shield(request)
                except Exception as error:
                    if request is not None and self.tool_reloads.get(socket, (0, None))[1] is request:
                        del self.tool_reloads[socket]  # A later resume asks again.
                    return str(error)
                return ''

            async def confirm_tools(session, error, since):
                """Record the catalog only after this member's bridge listed it for the opened session."""
                deadline = time.monotonic() + 10
                while error is not None and self.tool_listings.get(key, 0) < since and time.monotonic() < deadline:
                    await asyncio.sleep(0.2)
                with self.db.transaction() as con:
                    if not tool_refresh.stale(con, member_id, session, digest):
                        return
                    if error is None or self.tool_listings.get(key, 0) >= since:
                        self._event(con, member, "mcp.tools_current", {"digest": digest, "session_ref": session})
                        if error is not None:
                            self._event(con, member, "mcp.reconciliation_pending", {"reason": "tools_refreshed"})
                        return
                    reason = error or "the thread did not list the board tools again"
                    data = {"digest": digest, "session_ref": session, "reason": reason}
                    try:
                        socket, managed_socket = tool_refresh.control_socket(client.args, client.env)
                    except ValueError:
                        managed_socket = False
                    if managed_socket and tool_refresh.manager(member["command"]).is_file():
                        data["inbox_id"] = tool_refresh.request_restart(
                            self.service, con, member, session, digest, socket, reason)
                    self._event(con, member, "mcp.tools_refresh_failed", data)

            async def restart_harness(approval, socket):
                """Restart once for a spent approval. False: not now, so this member keeps working."""
                with turn_admission(self.db.path.parent, exclusive=True) as quiet:
                    with self.db.connect() as con:
                        if not quiet or con.execute("SELECT 1 FROM members WHERE status='busy' AND id<>?",
                                                    (member_id,)).fetchone():
                            return False  # Every other member finishes its turn first.
                    if not tool_refresh.manager(member["command"]).is_file():
                        return False
                    if not self._set_status(member_id, "busy", ("idle",)):
                        return False
                    with self.db.transaction() as con:
                        # The approval is spent before the restart, so a crash can never repeat it.
                        granted = con.execute("""SELECT 1 FROM inbox_items WHERE id=? AND status='approved'
                            AND json_extract(details_json,'$.used_event') IS NULL""", (approval,)).fetchone()
                        if granted:
                            event = self._event(con, member, "harness.restart_started",
                                                {"inbox_id": approval, "session_ref": session_ref, "digest": digest})
                            con.execute("UPDATE inbox_items SET details_json=json_set(details_json,'$.used_event',?) WHERE id=?",
                                        (event, approval))
                    if not granted:
                        self._set_status(member_id, "idle", ("busy",))
                        return False
                    self.tool_reloads.pop(socket, None)
                    try:
                        await asyncio.to_thread(tool_refresh.restart, member["command"], client.env, socket)
                        outcome = "harness.restart_finished", {"inbox_id": approval}
                    except Exception as error:
                        outcome = "harness.restart_failed", {"inbox_id": approval, "reason": str(error)[:300]}
                    with self.db.transaction() as con:
                        self._event(con, member, *outcome)
                    # Naming MCP keeps the expected disconnect from opening a connection alert.
                    await reconnect(ACPError("Harness restarted to refresh MCP tools"), 0)
                    self._set_status(member_id, "idle", ("busy",))
                    return True

            async def connect(*, recovering_board=False):
                nonlocal session_ref, episode, recovery_reload_sent
                transport_only = False
                for attempt in range(len(_RECONNECT_DELAYS) + 1):
                    attempted_open = False
                    self.clients[member_id] = client
                    try:
                        await asyncio.wait_for(client.start(), self.startup_timeout)
                        if transport_only:
                            return None
                        with self.db.transaction() as connection:
                            self._event(connection, member, "member.launch_attempted", {})
                        attempted_open = True
                        resumed, since = session_ref, time.monotonic()
                        refresh = None
                        if refreshable and resumed and not recovery_reload_sent:
                            # A loaded thread can lose its servers even when its catalog hasn't changed.
                            with self.db.connect() as con:
                                degraded = mcp_readiness.needs_check(con, member_id)
                            if degraded:
                                refresh = await reload_tools(recovery=True)
                                recovery_reload_sent = refresh == ''
                        load_timeout = self.startup_timeout
                        if isinstance(client, CLIHarness):
                            load_timeout = max(load_timeout, 240)
                        elif recovering_board and resumed:
                            # A long history can outlast startup on every retry of the same session.
                            load_timeout = max(load_timeout, 120)
                        opened = await asyncio.wait_for(client.open_session(
                            mcp_stdio_command=self.mcp_command,
                            mcp_stdio_args=[*self.mcp_args, "--member-token-file", member["token_file"]],
                            mcp_http_url=None, session_id=session_ref, model=member["provider_model"],
                            provider=member["provider"], effort=effort,
                        ), load_timeout)
                        if verify:
                            session_ref = opened
                            with self.db.transaction() as con:
                                con.execute("UPDATE members SET session_ref=? WHERE id=? AND token_hash=?",
                                            (opened, member_id, key))
                            if refreshable and resumed:
                                with self.db.connect() as con:
                                    stale = tool_refresh.stale(con, member_id, opened, digest)
                                if not stale:
                                    refresh = None
                                elif refresh is None:
                                    refresh = await reload_tools()
                            try:
                                await check_board()
                                recovery_reload_sent = False
                            except Exception as error:
                                episode = mcp_readiness.report(self.service, member_id, f"Readiness failed: {type(error).__name__}")
                                if recovering_board:
                                    raise MCPUnavailable("MCP readiness check failed") from error
                                raise ACPError("MCP readiness check failed") from error
                            if refreshable:
                                await confirm_tools(opened, refresh, since)
                        return opened
                    except Exception as error:
                        if recovering_board and isinstance(error, MCPUnavailable):
                            raise
                        if recovering_board and (
                            _connection_error(error)
                            or isinstance(error, ACPRequestError) and error.code == -32000
                            and Path(member["command"]).name == "xkodr-acp"
                            and error.message == "the thread did not start the requested MCP servers"
                        ):
                            episode = mcp_readiness.report(self.service, member_id, "MCP reconnect unavailable")
                            raise MCPUnavailable("MCP reconnect unavailable") from error
                        mcp_error = "mcp" in str(error).lower()
                        if mcp_error and verify and not str(error).startswith("MCP readiness"):
                            episode = mcp_readiness.report(self.service, member_id, "Harness failed to start MCP")
                        if not _connection_error(error) and not (mcp_error and session_ref):
                            raise
                        if attempted_open and not session_ref:
                            session_ref = client.session_id
                            if session_ref and isinstance(client, ACPClient):
                                # session/new succeeded; only subsequent configuration failed.
                                with self.db.transaction() as connection:
                                    connection.execute("""UPDATE members SET session_ref=? WHERE id=?
                                        AND session_ref IS NULL AND token_hash=?""",
                                        (session_ref, member_id, hashlib.sha256(token.encode()).hexdigest()))
                            elif not session_ref and not isinstance(error, ACPNotSent):
                                # session/new may have succeeded before its response was lost.
                                transport_only = True
                        if attempt == len(_RECONNECT_DELAYS):
                            raise
                        await replace_connection(error, _RECONNECT_DELAYS[attempt])
                raise AssertionError("unreachable")

            async def replace_connection(error, delay):
                nonlocal client, episode
                with self.db.transaction() as connection:
                    event_id = self._event(connection, member, 'member.connection_retry', {'reason': str(error)[:300], 'delay': delay})
                    if not managed and episode is None and "mcp" not in str(error).lower():
                        episode = health._alert(self.service, connection, member['factory_id'], 'connection_error',
                                      [member_id, event_id], 'Harness connection interrupted',
                                      'Xpedtr is retrying the connection.', member_id=member_id, failure_reason=str(error)[:300])
                await client.close()
                if transcript and transcript.active:
                    transcript.flush()
                await asyncio.sleep(delay)
                with self.db.connect() as connection:
                    if not connection.execute("""SELECT 1 FROM members m JOIN factories f ON f.id=m.factory_id
                            WHERE m.id=? AND m.token_hash=? AND f.status='active' AND m.status NOT IN ('failed','stopped')""",
                            (member_id, hashlib.sha256(token.encode()).hexdigest())).fetchone():
                        raise asyncio.CancelledError
                client = await make_client()

            refreshable = (verify and self.tool_listings is not None and member["harness_kind"] not in CLI_KINDS
                           and tool_refresh.is_xkodr(member))
            opening_status = "starting"
            if verify or (isinstance(client, CLIHarness) and not member["session_ref"]):
                await reserve_turn()
                opening_status = "busy"
            with self.db.connect() as con:
                resume_degraded = verify and session_ref and mcp_readiness.needs_check(con, member_id) and con.execute(
                    "SELECT 1 FROM events WHERE member_id=? AND type='mcp.verified'", (member_id,),
                ).fetchone()
            connected = True
            try:
                session = await connect(recovering_board=bool(resume_degraded))
            except MCPUnavailable:
                session = session_ref
                connected = False
            if session is None:
                raise ACPError('Reconnected, but session creation was not confirmed. Inspect the harness before retrying.')
            session_ref = session
            episode = None
            with self.db.transaction() as connection:
                result = connection.execute(
                    """
                    UPDATE members SET session_ref = ?, status = 'idle', updated_at = ?
                    WHERE id = ? AND status = ? AND token_hash = ?
                    """,
                    (session, utc_now(), member_id, opening_status, hashlib.sha256(token.encode()).hexdigest()),
                )
                if result.rowcount != 1:
                    return
                if member["harness_kind"] in CLI_KINDS or member["native_resume_template"]:
                    connection.execute(
                        "UPDATE members SET native_session_ref = ? WHERE id = ?", (session, member_id)
                    )
                connection.execute(
                    "UPDATE runs SET transcript_ref = ? WHERE id = ? AND member_id = ? AND ended_at IS NULL",
                    (session, member["run_id"], member_id),
                )
                if connected:
                    self._event(connection, member, "member.started", {"session_ref": session})
            active_session = session
            if transcript is not None:
                transcript.activate(session)
            if session in pending_usage:
                save_usage(session, pending_usage[session])
            pending_usage.clear()
            async def reconnect(error, delay, *, recovering_board=False):
                if incident:
                    incident.capturing = False
                idle = verify and self._set_status(member_id, 'starting', ('idle',))
                await replace_connection(error, delay)
                if idle:
                    await reserve_turn()
                await connect(recovering_board=recovering_board)
                if idle:
                    self._set_status(member_id, 'idle', ('busy',))
                if transcript is not None:
                    transcript.activate(session)

            active_turn_refusals = _ACTIVE_TURN_REFUSALS.copy()
            if member["provider"] and member["provider_model"]:
                active_turn_refusals.add(
                    f"model route {member['provider']}/{member['provider_model']} refused the turn: "
                    "cannot change the required model/provider while the thread has an active turn"
                )
            busy_rejections = 0
            retry_at = 0.0

            async def send_prompt(text, investigation=None, intervention=None, *, queued_work=False,
                                  steer_pending_pause=True):
                nonlocal episode, busy_rejections, retry_at
                if scope := member.get("search_scope_prompt"):
                    text += "\n\n" + scope
                for attempt in range(len(_RECONNECT_DELAYS) + 1):
                    if investigation:
                        with self.db.connect() as connection:
                            if not investigation.valid(connection, 'running'):
                                return False
                        investigation.capturing = True
                    try:
                        turn = asyncio.create_task(self._prompt(client, member_id, text, investigation, intervention))
                        steering = None
                        if tool_refresh.is_xkodr(member) and session_ref and steer_pending_pause:
                            steering = asyncio.create_task(steer_pause_during_turn(turn))
                        try:
                            result = await turn
                        finally:
                            if steering is not None:
                                steering.cancel()
                                await asyncio.gather(steering, return_exceptions=True)
                        episode = None
                        return result
                    except Exception as error:
                        # Only a direct prompt refusal proves the turn did not start, never a later reload error.
                        if (queued_work and isinstance(error, ACPRequestError) and error.code == -32000
                                and Path(member["command"]).name == "xkodr-acp"
                                and isinstance(error.message, str) and error.message in active_turn_refusals):
                            retry_at = time.monotonic() + _ACTIVE_TURN_DELAYS[busy_rejections]
                            busy_rejections = min(busy_rejections + 1, len(_ACTIVE_TURN_DELAYS) - 1)
                            return None
                        if verify and 'mcp' in str(error).lower():
                            episode = mcp_readiness.report(self.service, member_id, 'Harness reported MCP failure during a turn')
                        if not _connection_error(error) or attempt == len(_RECONNECT_DELAYS):
                            raise
                        await reconnect(error, _RECONNECT_DELAYS[attempt])
                        if not isinstance(error, (ACPNotSent, CLIConnectFailed)) and not (isinstance(error, ACPRequestError) and isinstance(error.message, str)
                                and error.message.startswith("cannot resume model route ")
                                and error.message.endswith(": app-server connection is closed")):
                            detail = ('CLI session prepared for resume; provider reachability is unconfirmed'
                                      if isinstance(client, CLIHarness) else 'Connection restored')
                            raise ACPError(f'{detail}; prior turn outcome unknown. Inspect the session before replay.') from error
                        if investigation:
                            investigation.last_message = None
                            investigation.report = ''

            async def steer_pause_during_turn(turn):
                try:
                    socket, _ = tool_refresh.control_socket(client.args, client.env)
                    while not turn.done():
                        with self.db.connect() as connection:
                            event = connection.execute(
                                """SELECT e.id FROM events e JOIN factories f ON f.id=e.factory_id
                                   WHERE e.factory_id=? AND e.member_id=? AND e.type='factory.agent_pause'
                                     AND f.status='paused'
                                     AND NOT EXISTS (
                                         SELECT 1 FROM events done WHERE done.factory_id=e.factory_id
                                           AND done.member_id=e.member_id
                                           AND done.type IN ('scheduler.prompt_completed',
                                                             'supervisor.prompt_completed',
                                                             'scheduler.prompt_steered')
                                           AND json_extract(done.data_json, '$.event_id')=e.id
                                     )
                                   ORDER BY e.id LIMIT 1""",
                                (member["factory_id"], member_id),
                            ).fetchone()
                        if event:
                            try:
                                accepted = await tool_refresh.steer(socket, session_ref, _FACTORY_PAUSE_PROMPT)
                            except Exception:
                                return
                            if accepted:
                                with self.db.transaction() as connection:
                                    self._event(connection, member, "scheduler.prompt_steered",
                                                {"event_id": event["id"]})
                                return
                        await asyncio.sleep(self.poll_interval)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    return

            if incident:
                while True:
                    with self.db.connect() as connection:
                        if not incident.valid(connection, 'queued'):
                            return
                    if self._set_status(member_id, 'busy', ('idle',)):
                        break
                    await asyncio.sleep(self.poll_interval)
                if not incident.start(self.service):
                    return
                incident.capturing = True
                prompt = investigator.incident_prompt(incident.details['incident'], {**incident.details, 'inbox_id': incident.inbox})
                if not _native_instructions(member):
                    prompt = f"{member['instructions']}\n\n{prompt}"
                try:
                    async with asyncio.timeout(_INVESTIGATION_TIMEOUT):
                        if not await send_prompt(prompt, incident):
                            return
                except TimeoutError as error:
                    raise ACPError('Investigation timed out; inspect prior actions before continuing.') from error
                incident.capturing = False
                status, advice = await incident.outcome(self.service, member['cwd'], {**member, "session_ref": session})
                incident.finish(self.service, status, advice)
                return
            resources.close()
            # data_version is comparable only on the same connection. Keep it in
            # autocommit so sleeping workers never pin a WAL read transaction.
            observer = resources.enter_context(self.db.connect())
            idle_version = None
            rescan_at = 0.0
            idle_disconnects = 0
            healthy_since = time.monotonic()
            board_retry_at = 0.0
            board_rejections = 0
            while True:
                board_degraded = verify and mcp_readiness.needs_check(observer, member_id)
                reconcile_board = verify and mcp_readiness.needs_reconciliation(observer, member_id)
                restart = refreshable and tool_refresh.approved_restart(observer, member, session_ref, digest)
                if not board_degraded and isinstance(client, ACPClient) and (client.read_error or client.process and client.process.returncode is not None):
                    error = ACPError(client.model_error or client.read_error or "ACP process exited")
                    if not _connection_error(error):
                        raise error
                    if idle_disconnects == len(_RECONNECT_DELAYS):
                        raise error
                    await reconnect(error, _RECONNECT_DELAYS[idle_disconnects])
                    idle_disconnects += 1
                    healthy_since = time.monotonic()
                elif idle_disconnects and time.monotonic() - healthy_since > 30:
                    idle_disconnects = 0
                    episode = None
                with self.db.connect() as connection:
                    row = connection.execute(
                        """
                        SELECT m.status, f.status AS factory_status FROM members m
                        JOIN factories f ON f.id = m.factory_id WHERE m.id = ?
                        """, (member_id,)
                    ).fetchone()
                if row is None or row["status"] in {"stopped", "failed"} or row["factory_status"] == "archived":
                    return
                if row["factory_status"] in {"active", "paused"} and row["status"] == "idle" and time.monotonic() >= retry_at:
                    if row["factory_status"] == "active" and board_degraded:
                        if time.monotonic() >= board_retry_at:
                            with turn_admission(self.db.path.parent) as admitted:
                                if admitted and self._set_status(member_id, "busy", ("idle",)):
                                    try:
                                        await reconnect(ACPError('MCP verification lost'), 0, recovering_board=True)
                                    except MCPUnavailable:
                                        board_retry_at = time.monotonic() + _MCP_RECHECK_DELAYS[board_rejections]
                                        board_rejections = min(board_rejections + 1, len(_MCP_RECHECK_DELAYS) - 1)
                                    else:
                                        board_rejections = 0
                                    self._set_status(member_id, 'idle', ('busy',))
                        await asyncio.sleep(self.poll_interval)
                        continue
                    if row["factory_status"] == "active" and restart and await restart_harness(*restart):
                        await asyncio.sleep(self.poll_interval)
                        continue
                    if row["factory_status"] == "active" and reconcile_board:
                        with turn_admission(self.db.path.parent) as admitted:
                            if admitted and self._set_status(member_id, "busy", ("idle",)):
                                with self.db.transaction() as con:
                                    self._event(con, member, "mcp.reconciliation_started", {})
                                work_in_flight = True
                                refreshed = reconcile_board == "tools_refreshed"
                                reconciled = await send_prompt(
                                    tool_refresh.CONTINUE if refreshed else
                                    'Xpedtr event: MCP restored. Check the preceding work turn against current '
                                    'board state and reconcile anything still outstanding within your role. '
                                    'Do not replay completed or uncertain actions. Record any remaining blocker.',
                                    queued_work=True,
                                )
                                if reconciled is None:
                                    with self.db.transaction() as con:
                                        self._event(con, member, "mcp.reconciliation_pending",
                                                    {"reason": reconcile_board} if refreshed else {})
                                elif not reconciled:
                                    return
                                else:
                                    busy_rejections = 0
                                work_in_flight = False
                                self._set_status(member_id, 'idle', ('busy',))
                        await asyncio.sleep(self.poll_interval)
                        continue
                    # Sample before scanning so a concurrent commit wakes the next poll.
                    version = observer.execute("PRAGMA data_version").fetchone()[0]
                    if version == idle_version and time.monotonic() < rescan_at:
                        await asyncio.sleep(self.poll_interval)
                        continue
                    item = self._next(member)
                    idle_version = None
                    if item is None:
                        idle_version = version
                        rescan_at = time.monotonic() + 2
                    if row["factory_status"] == "paused" and item and item[0] != "factory_control":
                        item = None
                    if item:
                        with turn_admission(self.db.path.parent) as admitted:
                            if admitted and self._set_status(
                                member_id, "busy", ("idle",), allow_paused=item[0] == "factory_control"
                            ):
                                if transcript is not None:
                                    transcript.boundary()
                                guard = (member, item) if item[0] in ('stage', 'handoff') else None
                                work_in_flight = True
                                sent = await send_prompt(
                                    item[2], intervention=guard, queued_work=True,
                                    steer_pending_pause=item[2] != _FACTORY_PAUSE_PROMPT,
                                )
                                if sent is None:
                                    work_in_flight = False
                                    self._set_status(member_id, 'idle', ('busy',))
                                    continue
                                if not sent:
                                    return
                                if transcript is not None:
                                    transcript.boundary()
                                    transcript.flush()
                                busy_rejections = 0
                                self._finish_item(member, item[0], item[1], reconcile_mcp=verify)
                                work_in_flight = False
                                self._set_status(member_id, "idle", ("busy",))
                                continue
                    if item is None:
                        busy_rejections = 0
                        if self._retire_assignment(member):
                            return
                await asyncio.sleep(self.poll_interval)
        except asyncio.CancelledError:
            if work_in_flight:
                failure = 'Scheduler interrupted during work; inspect the session before replay.'
            raise
        except WorktreeError as error:
            failure = str(error)
        except ModelPolicyError as error:
            failure = str(error)
        except (ACPError, CLIHarnessError) as error:
            failure = f"{type(error).__name__}: {' '.join(str(error).split())[:300]}"
        except Exception as error:
            failure = type(error).__name__
        finally:
            resources.close()
            if client is not None:
                await client.close()
            if transcript is not None and transcript.active:
                transcript.flush()
            self.clients.pop(member_id, None)
            if managed:
                if incident:
                    incident.finish(self.service, 'unavailable' if failure else 'interrupted', failure or
                                    'Investigation interrupted before completion. No action was replayed.')
                if not failure:
                    with self.db.transaction() as connection:
                        changed = connection.execute("""UPDATE members SET status='stopped',token_hash=NULL,updated_at=?
                            WHERE id=? AND status NOT IN ('failed','stopped')""", (utc_now(), member_id)).rowcount
                        if changed:
                            connection.execute("UPDATE runs SET ended_at=?,exit_reason='investigator_parked' WHERE member_id=? AND ended_at IS NULL",
                                               (utc_now(), member_id))
                            factory = connection.execute('SELECT factory_id FROM members WHERE id=?', (member_id,)).fetchone()[0]
                            self._event(connection, {'id': member_id, 'factory_id': factory}, 'member.stopped', {'reason': 'investigator_parked'})
            if member is not None:
                with self.db.transaction() as connection:
                    row = connection.execute("SELECT status FROM members WHERE id = ?", (member_id,)).fetchone()
                    if row is not None and row["status"] not in {"stopped", "failed"}:
                        status = "failed" if failure else "starting"
                        connection.execute(
                            "UPDATE members SET status = ?, token_hash = NULL, updated_at = ? WHERE id = ?",
                            (status, utc_now(), member_id),
                        )
                        connection.execute(
                            "UPDATE runs SET ended_at = ?, exit_reason = ? WHERE member_id = ? AND ended_at IS NULL",
                            (utc_now(), failure or "scheduler_shutdown", member_id),
                        )
                        data = {"reason": failure or "scheduler_shutdown"}
                        if failure:
                            data["safe_resume"] = not work_in_flight
                        if failure and episode:
                            data["connection_incident"] = episode
                        self._event(connection, member, "member.failed" if failure else "member.suspended", data)
            elif failure:
                with self.db.transaction() as connection:
                    result = connection.execute(
                        """
                        UPDATE members SET status = 'failed', token_hash = NULL, updated_at = ?
                        WHERE id = ? AND status IN ('starting', 'idle', 'busy', 'blocked')
                        """, (utc_now(), member_id)
                    )
                    if result.rowcount:
                        connection.execute(
                            "UPDATE runs SET ended_at = ?, exit_reason = ? WHERE member_id = ? AND ended_at IS NULL",
                            (utc_now(), failure, member_id),
                        )
                        row = connection.execute("SELECT factory_id FROM members WHERE id = ?", (member_id,)).fetchone()
                        self._event(connection, {"id": member_id, "factory_id": row["factory_id"]}, "member.failed", {"reason": failure, "safe_resume": not work_in_flight})
