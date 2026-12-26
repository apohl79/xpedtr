from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import shlex
import shutil
import sqlite3
import subprocess
import tempfile
import uuid
from datetime import UTC, datetime, timedelta
from math import isfinite
from pathlib import Path
from typing import Any

from .assignments import CAN_RESUME, WORKER_ROLES, assignment_slot_available, member_slot_available
from .conversations import conversations, direct_recipients
from .db import Database, utc_now
from .cli_harness import CLI_KINDS, resume_template, verify_acp_native_continuation, verify_native_continuation
from .harness_probe import probe_initialize
from . import delivery, investigator
from .desktop_open import open_in_desktop_app, reveal_in_finder
from .model_discovery import discover
from .policy import evaluate_model
from .question_markdown import local_file_path, render_question
from .worktrees import legacy_worktree_cwd

from .default_roles import INTEGRATOR, IMPLEMENTER, REVIEWER, SUPERVISOR, TEAM_LEAD, VERIFIER, with_shared

DEFAULT_INVESTIGATOR = {"enabled": False, "harness": "cli-claude", "model": "", "effort": "medium", "source_dir": ""}

DEFAULT_STAGES = (
    ("new", {}),
    ("ready", {"requires_acceptance": True}),
    ("plan", {}),
    ("implement", {}),
    ("review", {"independent_member": True}),
    ("verify", {"independent_member": True}),
    ("integrate", {"requires_permission": "integrate"}),
    ("done", {}),
)

DEFAULT_ROLES = (
    {
        "name": "supervisor",
        "instructions": with_shared(SUPERVISOR),
        "permissions": ["user.ask", "decision.*", "role.*", "factory.policy.propose", "task.create", "task.triage", "message.send"],
        "stages": ["intake"],
    },
    {
        "name": "team-lead",
        "instructions": with_shared(TEAM_LEAD),
        "permissions": ["user.ask", "member.spawn", "member.stop", "task.*", "decision.*", "evidence.add", "finding.add", "message.send"],
        "stages": ["new", "ready", "plan"],
    },
    {
        "name": "implementer",
        "instructions": with_shared(IMPLEMENTER),
        "permissions": ["task.update.own", "task.block", "decision.*", "message.send", "evidence.add"],
        "stages": ["implement"],
    },
    {
        "name": "reviewer",
        "instructions": with_shared(REVIEWER),
        "permissions": ["task.transition.review", "task.update.own", "task.block", "decision.*", "evidence.add", "finding.add", "message.send"],
        "stages": ["review"],
    },
    {
        "name": "verifier",
        "instructions": with_shared(VERIFIER),
        "permissions": ["task.transition.verify", "task.update.own", "task.block", "decision.*", "evidence.add", "finding.add", "message.send"],
        "stages": ["verify"],
    },
    {
        "name": "integrator",
        "instructions": with_shared(INTEGRATOR),
        "permissions": ["task.transition.integrate", "task.update.own", "task.block", "decision.*", "evidence.add", "message.send"],
        "stages": ["integrate"],
    },
)

MEMBER_INPUTS = {
    "factory.context": set(),
    "factory.review_later": {"at", "reason"},
    "repo.add": {"path", "default_branch"},
    "repo.remove": {"id", "path"},
    "task.list": {"stage", "state", "assignee_id"},
    "task.show": {"id"},
    "task.create": {"title", "body", "repo_ids", "labels", "acceptance_criteria", "parent_id", "depends_on"},
    "task.update": {"id", "patch"},
    "task.claim": {"id", "assignee"},
    "task.transition": {"id", "to", "note"},
    "task.block": {"id", "on", "reason", "options", "owner", "wake_task", "follow_up_at", "needs"},
    "task.unblock": {"id"},
    "finding.add": {"task_id", "severity", "body"},
    "evidence.add": {"task_id", "kind", "ref", "summary"},
    "member.spawn": {"role", "model", "harness", "task", "handle"},
    "member.stop": {"id"},
    "task.assignment.release": {"id", "expected_member", "clear_member_wait"},
    "task.link": {"id", "parent_id", "expected_parent_id"},
    "task.dependencies.remove": {"id", "remove", "expected"},
    "task.implementation.complete": {"id", "child", "expected_member", "reason", "approval"},
    "evidence.reconcile": {"task_id", "child", "sha256", "review", "verify", "decision", "revision"},
    "member.list": set(),
    "message.send": {"to", "body", "task_id", "in_reply_to", "completion"},
    "message.ack": {"id"},
    "message.receipt": {"task_id", "messages", "approval"},
    "decision.record": {"question", "answer", "scope", "task_id", "links"},
    "decision.search": {"query"},
    "user.ask": {"summary", "why", "time_needed", "options", "task_id", "needs"},
    "role.show": {"name"},
    "role.update": {"name", "patch", "scope"},
    "retro.facts": {"since"},
}


FACTORY_COLORS = ("#56d2ca", "#bd82f5", "#edbd83", "#f17f90", "#8ebac3", "#5cd6b6")
CODEX_APP_BINARIES = (
    "/Applications/ChatGPT.app/Contents/Resources/codex-cli/bin/codex",
    "/Applications/Codex.app/Contents/Resources/codex",
)


def _codex_version(path: str) -> tuple[int, ...]:
    try:
        out = subprocess.run([path, "--version"], capture_output=True, text=True, timeout=15).stdout
    except (OSError, subprocess.SubprocessError):
        return (0,)
    match = re.search(r"(\d+)\.(\d+)\.(\d+)", out)
    return tuple(int(part) for part in match.groups()) if match else (0,)


def _best_codex(current: str | None = None) -> str | None:
    """Newest installed Codex CLI. An old bundled copy can fail on a catalog the current service returns."""
    found = [path for path in dict.fromkeys([shutil.which("codex"), *CODEX_APP_BINARIES, current])
             if path and os.access(path, os.X_OK)]
    return max(found, key=_codex_version, default=None)
CLI_ENV_ALLOWLIST = ("HOME", "USER", "LOGNAME", "PATH", "SHELL", "TMPDIR", "LANG", "LC_ALL", "TERM",
                     "XDG_CONFIG_HOME", "XDG_DATA_HOME", "CLAUDE_CONFIG_DIR", "CODEX_HOME")


def _xkodr_resume_template(acp_executable: str) -> str:
    """Resume through the shared app-server the ACP adapter is attached to."""
    home = Path(os.environ.get("XKODR_HOME") or Path.home() / ".xkodr")
    binary = Path(acp_executable).with_name("xkodr")
    socket_path = home / "app-server-control" / "app-server-control.sock"
    return f"{shlex.quote(str(binary))} resume --remote {shlex.quote('unix://' + str(socket_path))} {{session_id}}"


def can_reply_to_chat(connection: sqlite3.Connection, factory: str, member: str, message: str) -> bool:
    return connection.execute(
        """SELECT 1 FROM messages m JOIN events e ON e.factory_id=m.factory_id
           AND e.type='message.sent' AND e.actor='user' AND e.member_id=m.to_member_id
           AND json_extract(e.data_json,'$.message_id')=m.id AND json_extract(e.data_json,'$.direct_chat')=1
           WHERE m.factory_id=? AND m.id=? AND m.to_member_id=? AND m.from_member_id IS NULL
           AND NOT EXISTS (SELECT 1 FROM events r WHERE r.factory_id=m.factory_id AND r.type='message.sent'
               AND r.member_id=m.to_member_id AND json_extract(r.data_json,'$.in_reply_to')=m.id)""",
        (factory, message, member),
    ).fetchone() is not None


class ServiceError(ValueError):
    pass


def _id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:12]}"


def _reply_options(data: dict[str, Any]) -> list[str]:
    options = data.get("options", [])
    if not isinstance(options, list) or any(not isinstance(option, str) or not option.strip() for option in options):
        raise ServiceError("reply options must be a list of non-empty strings")
    return options


# The only reasons a question may stop work when the factory policy is autonomy=proceed.
HARD_STOPS = {
    "spend": "a paid service or purchase the factory policy does not already cover",
    "credentials": "a secret or access only the user can provide",
    "irreversible": "an action that cannot be undone, such as deleting data or changing production",
}
ACKNOWLEDGED = "Acknowledged"
PROCEED = ("Recorded as a notice; nothing is blocked. Proceed now{default}. Do not wait for a reply or end your turn "
           "for it: the user may override later and you adapt then.")


def _hard_stop(data: dict[str, Any]) -> str | None:
    needs = data.get("needs")
    if needs is not None and needs not in HARD_STOPS:
        raise ServiceError(f"needs must be one of: {', '.join(HARD_STOPS)}")
    return needs


def _proceeds(factory: sqlite3.Row) -> bool:
    """Autonomy policy: members decide and proceed unless the factory was set to ask."""
    return _load(factory["policy_json"], {}).get("autonomy", "proceed") != "ask"


def _dump(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _load(value: str | None, default: Any = None) -> Any:
    if value is None:
        return default
    return json.loads(value)


def _can_own_stage(role: sqlite3.Row, stage: str) -> bool:
    return stage in _load(role["stages_json"], []) or f"task.transition.{stage}" in _load(role["permissions_json"], [])


def _dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
    return dict(row) if row is not None else None


def _slug(value: str) -> str:
    normalized = re.sub(r"[^a-z0-9]+", "-", value.casefold()).strip("-")
    return normalized or "factory"


def _parse_timestamp(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


class Service:
    def __init__(self, database: Database | None = None):
        self.db = database or Database()
        self.db.initialize()

    def setup(self, permission_mode: str = "yolo") -> dict[str, Any]:
        self._ensure_defaults(permission_mode)
        return {"ready": True, "permission_mode": permission_mode, **self.db.health()}

    def _ensure_defaults(self, permission_mode: str = "yolo") -> None:
        if permission_mode not in {"yolo", "guarded", "ask"}:
            raise ServiceError("permission mode must be yolo, guarded, or ask")
        now = utc_now()
        defaults = {
            "permission_mode": permission_mode,
            "host_concurrency_cap": 8,
            "investigator": DEFAULT_INVESTIGATOR,
            "default_stages": DEFAULT_STAGES,
            "harness_priority": ["xkodr", "codex", "claude", "cursor", "gemini", "other"],
            "ui_theme": "system",
        }
        with self.db.transaction() as connection:
            for key, value in defaults.items():
                connection.execute(
                    """
                    INSERT INTO installation_settings(key, value_json, updated_at)
                    VALUES (?, ?, ?)
                    ON CONFLICT(key) DO NOTHING
                    """,
                    (key, _dump(value), now),
                )
            for role in DEFAULT_ROLES:
                exists = connection.execute(
                    "SELECT 1 FROM roles WHERE factory_id IS NULL AND name = ? AND active = 1",
                    (role["name"],),
                ).fetchone()
                if exists is None:
                    connection.execute(
                        """
                        INSERT INTO roles(
                            id, factory_id, name, version, instructions,
                            permissions_json, default_model, stages_json, source,
                            active, created_at
                        ) VALUES (?, NULL, ?, 1, ?, ?, NULL, ?, 'installation-default@v1', 1, ?)
                        """,
                        (
                            _id("role"),
                            role["name"],
                            role["instructions"],
                            _dump(role["permissions"]),
                            _dump(role["stages"]),
                            now,
                        ),
                    )

    def execute(
        self,
        operation: str,
        payload: dict[str, Any] | None = None,
        *,
        factory_id: str | None = None,
        actor: str = "user",
        member_id: str | None = None,
    ) -> Any:
        data = payload or {}
        self._ensure_defaults()
        handlers = {
            "status": self.status,
            "factory.list": self.factory_list,
            "factory.create": self.factory_create,
            "factory.bootstrap.retry": self.factory_bootstrap_retry,
            "factory.show": self.factory_show,
            "factory.update": self.factory_update,
            "factory.select": self.factory_select,
            "factory.pause": self.factory_pause,
            "factory.resume": self.factory_resume,
            "factory.archive": self.factory_archive,
            "factory.delete": self.factory_delete,
            "factory.attach": self.factory_attach,
            "fs.browse": self.fs_browse,
            "repo.list": self.repo_list,
            "repo.add": self.repo_add,
            "repo.remove": self.repo_remove,
            "role.list": self.role_list,
            "role.show": self.role_show,
            "role.history": self.role_history,
            "role.diff": self.role_diff,
            "role.create": self.role_create,
            "role.update": self.role_update,
            "role.retire": self.role_retire,
            "role.defaults": self.role_defaults,
            "pipeline.show": self.pipeline_show,
            "pipeline.set": self.pipeline_set,
            "installation.show": self.installation_show,
            "installation.update": self.installation_update,
            "harness.list": self.harness_list,
            "harness.create": self.harness_create,
            "harness.update": self.harness_update,
            "harness.remove": self.harness_remove,
            "harness.detect": self.harness_detect,
            "harness.priority": self.harness_priority,
            "harness.test": self.harness_test,
            "model.list": self.model_list,
            "harness.refresh_models": self.harness_refresh_models,
            "harness.default": self.harness_default,
            "role.configure": self.role_configure,
            "model.select": self.model_select,
            "factory.supervisor.restart": self.factory_supervisor_restart,
            "member.launch": self.member_launch,
            "task.list": self.task_list,
            "task.show": self.task_show,
            "task.create": self.task_create,
            "task.claim": self.task_claim,
            "task.update": self.task_update,
            "task.transition": self.task_transition,
            "task.block": self.task_block,
            "task.unblock": self.task_unblock,
            "member.list": self.member_list,
            "member.show": self.member_show,
            "member.spawn": self.member_spawn,
            "member.stop": self.member_stop,
            "task.assignment.release": self.task_assignment_release,
            "task.implementation.complete": self.task_implementation_complete,
            "member.open": self.member_open,
            "conversation.list": self.conversation_list,
            "conversation.send": self.conversation_send,
            "message.list": self.message_list,
            "message.send": self.message_send,
            "message.ack": self.message_ack,
            "message.receipt": self.message_receipt,
            "user.ask": self.user_ask,
            "decision.list": self.decision_list,
            "decision.show": self.decision_show,
            "decision.record": self.decision_record,
            "decision.search": self.decision_search,
            "inbox.list": self.inbox_list,
            "inbox.answer": self.inbox_answer,
            "inbox.reveal": self.inbox_reveal,
            "inbox.approve": self.inbox_approve,
            "inbox.reject": self.inbox_reject,
            "policy.show": self.policy_show,
            "policy.set": self.policy_set,
            "events": self.events,
            "retro.generate": self.retro_generate,
            "retro.show": self.retro_show,
            "finding.add": self.finding_add,
            "evidence.add": self.evidence_add,
            "evidence.reconcile": self.evidence_reconcile,
            "task.link": self.task_link,
            "task.dependencies.remove": self.task_dependencies_remove,
        }
        handler = handlers.get(operation)
        if handler is None:
            raise ServiceError(f"unknown operation: {operation}")
        return handler(
            data,
            factory_id=factory_id,
            actor=actor,
            member_id=member_id,
        )

    def execute_member(
        self, token: str, operation: str, payload: dict[str, Any] | None = None
    ) -> Any:
        if not isinstance(token, str) or not token:
            raise ServiceError("invalid or revoked member token")
        if operation not in MEMBER_INPUTS:
            raise ServiceError("operation is not available to members")
        if payload is None:
            payload = {}
        if not isinstance(payload, dict) or set(payload) - MEMBER_INPUTS[operation]:
            raise ServiceError("invalid member operation fields")
        self._ensure_defaults()
        with self.db.transaction() as connection:
            member = connection.execute(
                """
                SELECT m.id, m.factory_id, m.handle, m.status, r.permissions_json,
                       r.instructions, r.stages_json, r.name AS role_name, r.version AS role_version
                FROM members m JOIN roles r ON r.id = m.role_id AND r.factory_id = m.factory_id
                WHERE (m.token_hash = ? OR m.id = (SELECT member_id FROM member_session_tokens WHERE token_hash = ?))
                  AND m.status IN ('starting', 'idle', 'busy', 'blocked')
                """,
                (hashlib.sha256(token.encode()).hexdigest(),) * 2,
            ).fetchone()
            if member is None:
                raise ServiceError("invalid or revoked member token")
            factory = self._factory(connection, member["factory_id"])
            permissions = _load(member["permissions_json"], [])

            def permitted(scope: str) -> bool:
                return any(
                    isinstance(item, str)
                    and (item == scope or (item.endswith(".*") and scope.startswith(item[:-1])))
                    for item in permissions
                )

            reads = {"factory.context", "task.list", "task.show", "member.list", "role.show", "retro.facts"}
            allowed = operation in reads or permitted(operation)
            if operation == "task.claim" and "assignee" in payload:
                allowed = permitted("task.assign")
                assignee = payload["assignee"]
                if not isinstance(assignee, str) or not assignee:
                    raise ServiceError("assignee must be a member id")
                if allowed and not connection.execute(
                    """SELECT 1 FROM members m WHERE factory_id = ? AND id = ? AND status IN ('starting','idle','busy')
                       AND NOT EXISTS (SELECT 1 FROM events e WHERE e.member_id=m.id AND e.type='member.attached')""",
                    (factory["id"], assignee),
                ).fetchone():
                    raise ServiceError("assignment requires a live scheduled member of this factory")
                payload = {"id": payload.get("id"), "member_id": assignee}
            if permitted("task.triage") and operation in {"task.transition", "task.update", "task.block", "task.unblock"}:
                intake = connection.execute(
                    """SELECT stage, acceptance_json FROM tasks WHERE id = ? AND factory_id = ? AND assignee_id IS NULL
                       AND stage IN ('new','ready') AND state NOT IN ('done','rejected')""",
                    (payload.get("id"), factory["id"]),
                ).fetchone()
                if intake:
                    if operation in {"task.block", "task.unblock"} or (operation == "task.update" and intake["stage"] == "new"):
                        allowed = True
                    elif not allowed and operation == "task.transition" and intake["stage"] == "new":
                        successor = connection.execute(
                            "SELECT name FROM pipeline_stages WHERE factory_id=? AND position=1", (factory["id"],),
                        ).fetchone()
                        if successor and successor["name"] == payload.get("to") and successor["name"] != "done":
                            if not _load(intake["acceptance_json"], []):
                                raise ServiceError("triage requires at least one acceptance criterion")
                            allowed = True
            if operation == "factory.review_later":
                allowed = member["role_name"] == "supervisor"
            if operation in {"task.assignment.release", "task.implementation.complete", "repo.add", "repo.remove"}:
                allowed = member["role_name"] in {"supervisor", "team-lead"}
            if operation in {"task.link", "evidence.reconcile", "task.dependencies.remove"}:
                allowed = member["role_name"] == "supervisor" or permitted("task.link")
            if operation in {"message.ack", "message.receipt"}:
                allowed = True
            if operation == "task.update" and not allowed and permitted("task.update.own"):
                task = connection.execute(
                    "SELECT assignee_id FROM tasks WHERE id = ? AND factory_id = ?",
                    (payload.get("id"), factory["id"]),
                ).fetchone()
                allowed = task is not None and task["assignee_id"] == member["id"]
            if operation == "task.transition":
                task = connection.execute(
                    "SELECT stage, state, assignee_id FROM tasks WHERE id = ? AND factory_id = ?",
                    (payload.get("id"), factory["id"]),
                ).fetchone()
                if task is not None and (payload.get("to") == "backlog" or task["state"] == "backlog"):
                    allowed = permitted("task.assign") or (
                        permitted("task.triage") and task["assignee_id"] is None and task["stage"] in {"new", "ready"}
                    )
                elif task is not None:
                    scoped = permitted(f"task.transition.{task['stage']}")
                    own_implementation = (
                        permitted("task.update.own")
                        and task["stage"] == "implement"
                        and task["assignee_id"] == member["id"]
                        and connection.execute(
                            """
                            SELECT 1 FROM pipeline_stages current_stage
                            JOIN pipeline_stages next_stage
                              ON next_stage.factory_id = current_stage.factory_id
                              AND next_stage.position = current_stage.position + 1
                            WHERE current_stage.factory_id = ? AND current_stage.name = ?
                              AND next_stage.name = ?
                            """,
                            (factory["id"], task["stage"], payload.get("to")),
                        ).fetchone() is not None
                    )
                    allowed = allowed or scoped or own_implementation
                    stage_row = connection.execute(
                        "SELECT gates_json FROM pipeline_stages WHERE factory_id = ? AND name = ?",
                        (factory["id"], task["stage"]),
                    ).fetchone()
                    gates = _load(stage_row["gates_json"], {}) if stage_row else {}
                    if (task["stage"] in {"review", "verify"} or gates.get("independent_member")) and payload.get("to") not in {
                        "blocked", "waiting_user", "rejected",
                    }:
                        allowed = allowed and _can_own_stage(member, task["stage"]) and task["assignee_id"] in (None, member["id"])
                    required_permissions = {gates["requires_permission"]} if gates.get("requires_permission") else set()
                    if task["stage"] == "integrate":
                        required_permissions.add("integrate")
                    for required_permission in required_permissions:
                        allowed = allowed and (
                            f"task.transition.{required_permission}" in permissions
                            or required_permission in permissions
                        )
            if (operation == "message.send" and payload.get("to") == "user" and not payload.get("in_reply_to")) or (
                operation == "task.block" and payload.get("on") == "user"
            ) or (operation == "task.transition" and payload.get("to") == "waiting_user"):
                allowed = allowed and permitted("user.ask")
            if not allowed:
                raise ServiceError(f"permission denied: {operation}")
            if operation == "repo.remove" and {"id", "path"} <= payload.keys():
                raise ServiceError("supply either repository id or path, not both")
            if operation == "member.spawn" and payload.get("task") and not permitted("task.assign"):
                raise ServiceError("permission denied: task.assign")
            if operation == "factory.review_later":
                try:
                    at = datetime.fromisoformat(payload.get("at"))
                    if at.utcoffset() is None:
                        raise ValueError
                    at = at.astimezone(UTC)
                except (TypeError, ValueError, OverflowError) as error:
                    raise ServiceError("at must be an ISO 8601 timestamp with timezone") from error
                if at <= datetime.now(UTC):
                    raise ServiceError("at must be in the future")
                reason = payload.get("reason")
                if not isinstance(reason, str) or not reason.strip():
                    raise ServiceError("review reason is required")
                details = {"at": at.isoformat(timespec="milliseconds"), "reason": reason.strip()}
                self._event(connection, factory["id"], member["id"], "factory.review_deferred",
                            member_id=member["id"], data=details)
                return details
            if operation == "factory.context":
                return {
                    "factory": self._factory_view(connection, factory),
                    "role": {"name": member["role_name"], "version": member["role_version"],
                             "instructions": member["instructions"], "permissions": permissions},
                    "member_id": member["id"],
                    "decisions": self.decision_list({}, factory_id=factory["id"]),
                }
            if operation == "retro.facts":
                return self.retro_generate(payload, factory_id=factory["id"], actor=member["id"])["facts"]
            if operation == "role.update" and payload.get("scope", "factory") == "installation":
                return self._propose_default_role(connection, factory["id"], member["id"], payload)
            if operation == "role.update" and payload.get("scope", "factory") == "factory":
                self._validate_role_patch(payload.get("patch"))
                existing = connection.execute(
                    "SELECT 1 FROM roles WHERE factory_id = ? AND name = ? AND active = 1",
                    (factory["id"], payload.get("name")),
                ).fetchone()
                if existing is None:
                    patch = payload.get("patch")
                    if not isinstance(patch, dict):
                        raise ServiceError("role patch must be an object")
                    return self.role_create(
                        {**patch, "name": payload.get("name")},
                        factory_id=factory["id"], actor=member["id"],
                    )
            result = self.execute(
                operation, payload, factory_id=factory["id"],
                actor=member["id"], member_id=member["id"],
            )
            if operation == "member.spawn":
                result.pop("member_token", None)
            return result

    def _validate_role_patch(self, patch: Any) -> None:
        if not isinstance(patch, dict) or set(patch) - {
            "instructions", "permissions", "stages", "default_model", "permission_mode"
        }:
            raise ServiceError("invalid role patch fields")
        if "instructions" in patch and (
            not isinstance(patch["instructions"], str) or not patch["instructions"].strip()
        ):
            raise ServiceError("role instructions are required")
        for key in ("permissions", "stages"):
            if key in patch and (
                not isinstance(patch[key], list)
                or any(not isinstance(value, str) or not value.strip() for value in patch[key])
            ):
                raise ServiceError(f"role {key} must be a list of non-empty strings")
        if "default_model" in patch and patch["default_model"] is not None and not isinstance(patch["default_model"], str):
            raise ServiceError("role default model must be a string or null")
        if "permission_mode" in patch and patch["permission_mode"] not in (None, "yolo", "guarded", "ask"):
            raise ServiceError("role permission mode must be yolo, guarded, ask, or null")

    def _propose_default_role(
        self, connection: sqlite3.Connection, factory_id: str, member_id: str, data: dict[str, Any]
    ) -> dict[str, Any]:
        name, patch = data.get("name"), data.get("patch")
        if not isinstance(name, str) or not name.strip():
            raise ServiceError("role name is required")
        self._validate_role_patch(patch)
        current = connection.execute(
            "SELECT id, version FROM roles WHERE factory_id IS NULL AND name = ? AND active = 1 ORDER BY version DESC LIMIT 1",
            (name,),
        ).fetchone()
        if current is None:
            raise ServiceError(f"role not found: {name}")
        item_id = _id("approval")
        details = {"type": "role.default_update", "name": name, "patch": patch, "base_role_id": current["id"]}
        connection.execute(
            """
            INSERT INTO inbox_items(id, factory_id, kind, summary, why, details_json, created_at)
            VALUES (?, ?, 'approval', ?, ?, ?, ?)
            """,
            (item_id, factory_id, f"Update installation role {name}",
             "An agent proposed a change to installation defaults.", _dump(details), utc_now()),
        )
        self._event(connection, factory_id, member_id, "role.default_update_proposed", data={"inbox_id": item_id, "name": name})
        return {"id": item_id, "factory_id": factory_id, "kind": "approval", "status": "open", "details": details}

    def status(self, data: dict[str, Any], **_: Any) -> dict[str, Any]:
        self._ensure_defaults()
        with self.db.connect() as connection:
            factories = connection.execute(
                "SELECT COUNT(*) FROM factories WHERE status <> 'archived'"
            ).fetchone()[0]
            members = connection.execute(
                "SELECT COUNT(*) FROM members WHERE status IN ('starting', 'idle', 'busy', 'blocked')"
            ).fetchone()[0]
            selected = connection.execute(
                """
                SELECT f.id, f.name, f.status FROM selected_factory s
                LEFT JOIN factories f ON f.id = s.factory_id WHERE s.singleton = 1
                """
            ).fetchone()
            settings = {
                row["key"]: _load(row["value_json"])
                for row in connection.execute("SELECT key, value_json FROM installation_settings")
            }
        return {
            **self.db.health(),
            "factories": factories,
            "members": members,
            "selected_factory": _dict(selected),
            "installation": settings,
        }

    def installation_show(self, data: dict[str, Any], **_: Any) -> dict[str, Any]:
        with self.db.connect() as connection:
            settings = {
                row["key"]: _load(row["value_json"])
                for row in connection.execute("SELECT key, value_json FROM installation_settings")
            }
            settings.setdefault("investigator", DEFAULT_INVESTIGATOR.copy())
            if data.get("investigator_options"):
                harnesses = {}
                efforts = set(investigator.EFFORTS)
                for h in connection.execute("SELECT id,installed,healthy,supports_json FROM harnesses ORDER BY priority,id"):
                    supports = _load(h["supports_json"], {})
                    harnesses[h["id"]] = {
                        "installed": bool(h["installed"] and h["healthy"] and supports.get("native_resume_verified")),
                        "models": [r[0] for r in connection.execute(
                            "SELECT id FROM models WHERE harness_id=? AND cost_class!='metered' ORDER BY id", (h["id"],))],
                    }
                    efforts.update(self._effort_levels(connection, h["id"], None))
                settings["investigator_options"] = {
                    "harnesses": harnesses,
                    "efforts": sorted(efforts),
                    "source_available": investigator.is_source_available(settings["investigator"]["source_dir"]),
                }
            return settings

    def _investigator_settings(self, connection: sqlite3.Connection, patch: Any) -> dict[str, Any]:
        if not isinstance(patch, dict) or not patch or set(patch) - DEFAULT_INVESTIGATOR.keys():
            raise ServiceError("invalid investigator settings")
        row = connection.execute("SELECT value_json FROM installation_settings WHERE key = 'investigator'").fetchone()
        settings = {**DEFAULT_INVESTIGATOR, **(_load(row[0]) if row else {}), **patch}
        if patch.get("enabled") is False and len(patch) == 1:
            return settings
        if type(settings["enabled"]) is not bool:
            raise ServiceError("investigator enabled must be a boolean")
        for field in ("harness", "model", "effort", "source_dir"):
            if not isinstance(settings[field], str) or "\0" in settings[field]:
                raise ServiceError(f"invalid investigator {field}")
        harness, model, path = settings["harness"], settings["model"], settings["source_dir"]
        row = connection.execute("SELECT installed,healthy,supports_json FROM harnesses WHERE id=?", (harness,)).fetchone()
        if row is None:
            raise ServiceError("select a registered investigator harness")
        if model or settings["enabled"]:
            # Older settings stored provider_model. Only resolve it when unambiguous in this harness.
            models = connection.execute(
                "SELECT id,provider_model,cost_class FROM models WHERE harness_id=? AND (id=? OR provider_model=?)",
                (harness, model, model),
            ).fetchall()
            selected = next((m for m in models if m["id"] == model), models[0] if len(models) == 1 else None)
            if selected is None or selected["cost_class"] == "metered":
                raise ServiceError("choose an explicit non-metered model ID from this harness")
            settings["model"] = selected["id"]
        levels = self._effort_levels(connection, harness, selected["provider_model"] if model else None) or investigator.EFFORTS
        if settings["effort"] not in levels:
            raise ServiceError("unsupported investigator effort for this model")
        if path and not Path(path).is_absolute():
            raise ServiceError("investigator source folder must be an absolute path")
        if settings["enabled"]:
            if not investigator.is_source_available(path):
                raise ServiceError("choose an available Xpedtr Git source checkout, or disable the investigator")
            if not row["installed"] or not row["healthy"] or not _load(row["supports_json"], {}).get("native_resume_verified"):
                raise ServiceError("investigator harness must be installed, healthy, and verified for native resume")
        return settings

    def _pipeline_items(self, stages: Any) -> list[dict[str, Any]]:
        if not isinstance(stages, (list, tuple)) or not stages:
            raise ServiceError("pipeline stages must be a non-empty list")
        items = []
        for stage in stages:
            if isinstance(stage, str):
                item = {"name": stage, "gates": {}}
            elif isinstance(stage, dict) and set(stage) <= {"name", "gates"}:
                item = {"name": stage.get("name"), "gates": stage.get("gates", {})}
            elif isinstance(stage, (tuple, list)) and len(stage) == 2:
                item = {"name": stage[0], "gates": stage[1]}
            else:
                raise ServiceError("pipeline stages must have a name and gates")
            if not isinstance(item["name"], str) or not item["name"].strip() or not isinstance(item["gates"], dict):
                raise ServiceError("pipeline stages must have a non-empty name and object gates")
            items.append(item)
        names = [item["name"] for item in items]
        if len(set(names)) != len(names):
            raise ServiceError("pipeline stage names must be unique")
        if len(names) < 2 or names[0] != "new" or names[-1] != "done":
            raise ServiceError("pipeline must start with new and end with done")
        if set(names) & {"backlog", "blocked", "waiting_user", "rejected"}:
            raise ServiceError("backlog, blocked, waiting_user, and rejected are states, not pipeline stages")
        for item in items:
            gates = item["gates"]
            if set(gates) - {"requires_acceptance", "independent_member", "requires_permission"}:
                raise ServiceError("unknown pipeline gate")
            for key in ("requires_acceptance", "independent_member"):
                if key in gates and type(gates[key]) is not bool:
                    raise ServiceError(f"pipeline gate {key} must be boolean")
            if "requires_permission" in gates and (
                not isinstance(gates["requires_permission"], str) or not gates["requires_permission"].strip()
            ):
                raise ServiceError("pipeline gate requires_permission must be a non-empty string")
            if item["name"] == "done" and (
                gates.get("independent_member") or gates.get("requires_permission")
            ):
                raise ServiceError("done cannot have gates requiring a later transition")
        return items

    def installation_update(self, data: dict[str, Any], **_: Any) -> dict[str, Any]:
        patch = data.get("patch")
        if not isinstance(patch, dict) or not patch or set(patch) - {
            "permission_mode", "host_concurrency_cap", "ui_theme", "default_stages", "investigator"
        }:
            raise ServiceError("invalid installation settings patch")
        values = dict(patch)
        if "permission_mode" in values and values["permission_mode"] not in ("yolo", "guarded", "ask"):
            raise ServiceError("permission mode must be yolo, guarded, or ask")
        if "host_concurrency_cap" in values and (
            type(values["host_concurrency_cap"]) is not int or values["host_concurrency_cap"] < 1
        ):
            raise ServiceError("host concurrency cap must be a positive integer")
        if "ui_theme" in values and values["ui_theme"] not in ("system", "dark", "light"):
            raise ServiceError("UI theme must be system, dark, or light")
        if "default_stages" in values:
            values["default_stages"] = self._pipeline_items(values["default_stages"])
        with self.db.transaction() as connection:
            if "investigator" in values:
                values["investigator"] = self._investigator_settings(connection, values["investigator"])
            for key, value in values.items():
                connection.execute(
                    """
                    INSERT INTO installation_settings(key, value_json, updated_at) VALUES (?, ?, ?)
                    ON CONFLICT(key) DO UPDATE SET value_json = excluded.value_json, updated_at = excluded.updated_at
                    """,
                    (key, _dump(value), utc_now()),
                )
            return self.installation_show({})

    def _factory(
        self,
        connection: sqlite3.Connection,
        requested: str | None,
        *,
        allow_archived: bool = False,
    ) -> sqlite3.Row:
        target = requested
        if target is None:
            row = connection.execute(
                """
                SELECT f.* FROM selected_factory s
                JOIN factories f ON f.id = s.factory_id
                WHERE s.singleton = 1
                """
            ).fetchone()
            if row is None:
                raise ServiceError("no factory selected; use `xpedtr factory select <id>`")
        else:
            row = connection.execute(
                "SELECT * FROM factories WHERE id = ? OR name = ? COLLATE NOCASE",
                (target, target),
            ).fetchone()
            if row is None:
                raise ServiceError(f"factory not found: {target}")
        if row["status"] == "archived" and not allow_archived:
            raise ServiceError(f"factory is archived: {row['name']}")
        return row

    def _factory_view(self, connection: sqlite3.Connection, row: sqlite3.Row) -> dict[str, Any]:
        result = dict(row)
        result["tracker"] = _load(result.pop("tracker_json"))
        result["policy"] = _load(result.pop("policy_json"))
        result["repos"] = [
            dict(repo)
            for repo in connection.execute(
                "SELECT id, path, default_branch FROM factory_repos WHERE factory_id = ? ORDER BY path",
                (row["id"],),
            )
        ]
        bootstrap = connection.execute(
            """
            SELECT b.member_id, b.reason, m.status, m.session_ref FROM factory_bootstrap b
            LEFT JOIN members m ON m.id = b.member_id WHERE b.factory_id = ?
            """,
            (row["id"],),
        ).fetchone()
        if bootstrap is not None:
            status = bootstrap["status"]
            reason = bootstrap["reason"]
            member_ref = bootstrap["member_id"]
            if status == "failed":
                # A supervisor spawned later (member spawn) supersedes the failed bootstrap one.
                successor = connection.execute(
                    """SELECT m.id, m.status FROM members m JOIN roles r ON r.id = m.role_id
                       WHERE m.factory_id = ? AND r.name = 'supervisor' AND m.status NOT IN ('failed', 'stopped')
                       ORDER BY m.created_at DESC LIMIT 1""",
                    (row["id"],),
                ).fetchone()
                if successor is not None:
                    status, reason, member_ref = successor["status"], None, successor["id"]
            if status == "failed":
                failure = connection.execute(
                    """SELECT data_json FROM events WHERE member_id = ? AND type = 'member.failed'
                       ORDER BY id DESC LIMIT 1""",
                    (bootstrap["member_id"],),
                ).fetchone()
                reason = reason or (_load(failure["data_json"], {}).get("reason") if failure else "supervisor failed")
                attempted = connection.execute(
                    "SELECT 1 FROM events WHERE member_id = ? AND type = 'member.launch_attempted' LIMIT 1",
                    (bootstrap["member_id"],),
                ).fetchone()
                status = "failed_resumable" if bootstrap["session_ref"] else ("failed_ambiguous" if attempted else "failed_prelaunch")
            result["bootstrap"] = {
                "status": status or "pending",
                "reason": reason,
                "member_id": member_ref,
            }
        return result

    def _event(
        self,
        connection: sqlite3.Connection,
        factory_id: str,
        actor: str,
        event_type: str,
        *,
        task_id: str | None = None,
        member_id: str | None = None,
        data: dict[str, Any] | None = None,
    ) -> None:
        connection.execute(
            """
            INSERT INTO events(factory_id, ts, actor, type, task_id, member_id, data_json)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (factory_id, utc_now(), actor, event_type, task_id, member_id, _dump(data or {})),
        )

    def factory_list(self, data: dict[str, Any], **_: Any) -> list[dict[str, Any]]:
        with self.db.connect() as connection:
            rows = connection.execute(
                "SELECT * FROM factories ORDER BY name COLLATE NOCASE"
            ).fetchall()
            return [self._factory_view(connection, row) for row in rows]

    def factory_create(
        self,
        data: dict[str, Any],
        *,
        actor: str = "user",
        **_: Any,
    ) -> dict[str, Any]:
        name = str(data.get("name", "")).strip()
        if not name:
            raise ServiceError("factory name is required")
        supervisor_model = data.get("supervisor_model")
        factory_id = _id("fac")
        now = utc_now()
        home = Path(os.environ.get("XPEDTR_HOME", Path.home() / ".xpedtr"))
        worktree_root = Path(data.get("worktree_root") or home / "worktrees" / _slug(name)).expanduser()
        policy = {
            "permission_mode": data.get("permission_mode"),
            "budget_usd": data.get("budget_usd"),
            "model_allowlist": data.get("model_allowlist", []),
            "integration": {"allow_push": False, "allow_merge": False},
            "network": "ask",
            "credential_paths": [],
            "autonomy": "proceed",
        }
        repos = data.get("repos", [])
        if not isinstance(repos, list):
            raise ServiceError("repos must be a list of paths or repository objects")
        with self.db.transaction() as connection:
            if policy["permission_mode"] is None:
                configured_mode = connection.execute(
                    "SELECT value_json FROM installation_settings WHERE key = 'permission_mode'"
                ).fetchone()
                policy["permission_mode"] = (
                    _load(configured_mode["value_json"]) if configured_mode else "yolo"
                )
            if policy["permission_mode"] not in {"yolo", "guarded", "ask"}:
                raise ServiceError("permission mode must be yolo, guarded, or ask")
            used = {row["color"] for row in connection.execute("SELECT color FROM factories")}
            default_color = next((c for c in FACTORY_COLORS if c not in used), FACTORY_COLORS[len(used) % len(FACTORY_COLORS)])
            try:
                connection.execute(
                    """
                    INSERT INTO factories(
                        id, name, color, worktree_root, tracker_json, policy_json,
                        concurrency_cap, status, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, 'active', ?, ?)
                    """,
                    (
                        factory_id,
                        name,
                        data.get("color", default_color),
                        str(worktree_root),
                        _dump(data.get("tracker", {"kind": "internal"})),
                        _dump(policy),
                        int(data.get("concurrency_cap", 4)),
                        now,
                        now,
                    ),
                )
            except sqlite3.IntegrityError as error:
                raise ServiceError(f"factory already exists or is invalid: {name}") from error
            default_stages = connection.execute(
                "SELECT value_json FROM installation_settings WHERE key = 'default_stages'"
            ).fetchone()
            stages = self._pipeline_items(_load(default_stages["value_json"]) if default_stages else DEFAULT_STAGES)
            for position, stage in enumerate(stages):
                connection.execute(
                    "INSERT INTO pipeline_stages(id, factory_id, name, position, gates_json) VALUES (?, ?, ?, ?, ?)",
                    (_id("stage"), factory_id, stage["name"], position, _dump(stage["gates"])),
                )
            roles = connection.execute(
                "SELECT * FROM roles WHERE factory_id IS NULL AND active = 1 ORDER BY name"
            ).fetchall()
            for role in roles:
                connection.execute(
                    """
                    INSERT INTO roles(
                        id, factory_id, name, version, instructions, permissions_json,
                        default_model, permission_mode, stages_json, source, active, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'factory', 1, ?)
                    """,
                    (
                        _id("role"),
                        factory_id,
                        role["name"],
                        role["version"],
                        role["instructions"],
                        role["permissions_json"],
                        role["default_model"],
                        role["permission_mode"],
                        role["stages_json"],
                        now,
                    ),
                )
            connection.execute(
                "UPDATE selected_factory SET factory_id = ? WHERE singleton = 1",
                (factory_id,),
            )
            for repo in repos:
                repo_data = {"path": repo} if isinstance(repo, str) else repo
                self._repo_add(connection, factory_id, repo_data)
            self._event(connection, factory_id, actor, "factory.created", data={"name": name})
            connection.execute(
                "INSERT INTO factory_bootstrap(factory_id) VALUES (?)", (factory_id,)
            )
            if any(data.get(key) is not None for key in ("supervisor_model", "supervisor_harness", "supervisor_effort")):
                configuration = {"name": "supervisor", "harness": data.get("supervisor_harness")}
                if supervisor_model is not None:
                    configuration["model"] = supervisor_model
                if data.get("supervisor_effort") is not None:
                    configuration["effort"] = data["supervisor_effort"]
                self.role_configure(configuration, factory_id=factory_id, actor=actor, restart=False)
            if data.get("bootstrap_supervisor", True):
                self._bootstrap_supervisor(connection, factory_id, actor)
            row = connection.execute("SELECT * FROM factories WHERE id = ?", (factory_id,)).fetchone()
            return self._factory_view(connection, row)

    def _bootstrap_supervisor(self, connection: sqlite3.Connection, factory_id: str, actor: str) -> None:
        connection.execute("SAVEPOINT bootstrap_supervisor")
        try:
            member = self.member_spawn({"role": "supervisor"}, factory_id=factory_id, actor=actor)
            row = connection.execute(
                """SELECT m.model_id, model.cost_class, model.provider_model, f.policy_json
                   FROM members m JOIN factories f ON f.id = m.factory_id
                   LEFT JOIN models model ON model.id = m.model_id WHERE m.id = ?""",
                (member["id"],),
            ).fetchone()
            if row["model_id"]:
                if row["cost_class"] == "metered":
                    raise ServiceError("automatic supervisor bootstrap does not launch metered models")
                decision = evaluate_model(_load(row["policy_json"], {}), row["model_id"], row["cost_class"])
                if decision.outcome != "allow":
                    raise ServiceError(decision.reason)
            connection.execute(
                "UPDATE factory_bootstrap SET member_id = ?, reason = NULL WHERE factory_id = ?",
                (member["id"], factory_id),
            )
        except ServiceError as error:
            connection.execute("ROLLBACK TO bootstrap_supervisor")
            connection.execute(
                "UPDATE factory_bootstrap SET reason = ? WHERE factory_id = ?",
                (str(error), factory_id),
            )
            self._event(connection, factory_id, actor, "factory.bootstrap_pending", data={"reason": str(error)})
        finally:
            connection.execute("RELEASE bootstrap_supervisor")

    def factory_bootstrap_retry(
        self, data: dict[str, Any], *, factory_id: str | None = None, actor: str = "user", **_: Any
    ) -> dict[str, Any]:
        with self.db.transaction() as connection:
            factory = self._factory(connection, data.get("id") or factory_id)
            if factory["status"] != "active":
                raise ServiceError("factory must be active before retrying supervisor bootstrap")
            bootstrap = connection.execute(
                "SELECT member_id FROM factory_bootstrap WHERE factory_id = ?", (factory["id"],)
            ).fetchone()
            if bootstrap is None:
                raise ServiceError("factory has no bootstrap request")
            if bootstrap["member_id"]:
                existing = connection.execute(
                    "SELECT status, session_ref, harness_id FROM members WHERE id = ?", (bootstrap["member_id"],)
                ).fetchone()
                if (existing is None or existing["status"] != "failed"
                        or self._factory_view(connection, factory)["bootstrap"]["member_id"] != bootstrap["member_id"]):
                    raise ServiceError("supervisor bootstrap already has a member; inspect its status before retrying")
                if not existing["session_ref"] and connection.execute(
                    "SELECT 1 FROM events WHERE member_id = ? AND type = 'member.launch_attempted' LIMIT 1",
                    (bootstrap["member_id"],),
                ).fetchone():
                    raise ServiceError("supervisor launch outcome is ambiguous; automatic retry could create a duplicate session")
                connection.execute("SAVEPOINT bootstrap_retry_validation")
                self._bootstrap_supervisor(connection, factory["id"], actor)
                candidate = connection.execute(
                    """SELECT b.reason, m.model_id, m.harness_id, m.role_id
                       FROM factory_bootstrap b LEFT JOIN members m ON m.id = b.member_id
                       WHERE b.factory_id = ?""",
                    (factory["id"],),
                ).fetchone()
                reason = candidate["reason"]
                values = (candidate["model_id"], candidate["harness_id"], candidate["role_id"])
                connection.execute("ROLLBACK TO bootstrap_retry_validation")
                connection.execute("RELEASE bootstrap_retry_validation")
                if not reason and existing["session_ref"] and candidate["harness_id"] != existing["harness_id"]:
                    raise ServiceError("cannot resume a saved supervisor session with another harness")
                if reason:
                    connection.execute(
                        "UPDATE factory_bootstrap SET reason = ? WHERE factory_id = ?", (reason, factory["id"])
                    )
                else:
                    connection.execute(
                        """UPDATE members SET model_id = ?, harness_id = ?, role_id = ?, status = 'starting',
                           token_hash = NULL, updated_at = ? WHERE id = ?""",
                        (*values, utc_now(), bootstrap["member_id"]),
                    )
                    connection.execute(
                        "UPDATE factory_bootstrap SET reason = NULL WHERE factory_id = ?", (factory["id"],)
                    )
                    self._event(connection, factory["id"], actor, "factory.bootstrap_retried",
                                member_id=bootstrap["member_id"])
            else:
                self._bootstrap_supervisor(connection, factory["id"], actor)
            return self._factory_view(connection, factory)

    def factory_show(
        self,
        data: dict[str, Any],
        *,
        factory_id: str | None = None,
        **_: Any,
    ) -> dict[str, Any]:
        target = data.get("id") or factory_id
        with self.db.connect() as connection:
            return self._factory_view(connection, self._factory(connection, target, allow_archived=True))

    def factory_update(
        self, data: dict[str, Any], *, factory_id: str | None = None, actor: str = "user", **_: Any
    ) -> dict[str, Any]:
        patch = data.get("patch")
        allowed = {"name", "color", "worktree_root", "concurrency_cap", "tracker"}
        if not isinstance(patch, dict) or not patch or set(patch) - allowed:
            raise ServiceError("invalid factory settings patch")
        values = dict(patch)
        for key in ("name", "color", "worktree_root"):
            if key in values and (not isinstance(values[key], str) or not values[key].strip()):
                raise ServiceError(f"factory {key} must be a non-empty string")
        if "concurrency_cap" in values and (type(values["concurrency_cap"]) is not int or values["concurrency_cap"] < 1):
            raise ServiceError("factory concurrency cap must be a positive integer")
        if "tracker" in values and not isinstance(values["tracker"], dict):
            raise ServiceError("factory tracker must be an object")
        if "worktree_root" in values:
            values["worktree_root"] = str(Path(values["worktree_root"]).expanduser())
        if "tracker" in values:
            values["tracker_json"] = _dump(values.pop("tracker"))
        with self.db.transaction() as connection:
            factory = self._factory(connection, factory_id)
            was_available = "concurrency_cap" in values and assignment_slot_available(connection, factory["id"])
            assignments = ", ".join(f"{key} = ?" for key in values)
            try:
                connection.execute(
                    f"UPDATE factories SET {assignments}, updated_at = ? WHERE id = ?",
                    (*values.values(), utc_now(), factory["id"]),
                )
            except sqlite3.IntegrityError as error:
                raise ServiceError("factory settings conflict with an existing factory") from error
            if was_available and not assignment_slot_available(connection, factory["id"]):
                patch = {**patch, "assignment_capacity_full": True}
            self._event(connection, factory["id"], actor, "factory.updated", data=patch)
            return self._factory_view(connection, connection.execute(
                "SELECT * FROM factories WHERE id = ?", (factory["id"],)
            ).fetchone())

    def factory_select(
        self,
        data: dict[str, Any],
        *,
        factory_id: str | None = None,
        actor: str = "user",
        **_: Any,
    ) -> dict[str, Any]:
        target = data.get("id") or factory_id
        with self.db.transaction() as connection:
            factory = self._factory(connection, target)
            connection.execute(
                "UPDATE selected_factory SET factory_id = ? WHERE singleton = 1",
                (factory["id"],),
            )
            self._event(connection, factory["id"], actor, "factory.selected")
            return self._factory_view(connection, factory)

    def _factory_status(
        self,
        status: str,
        data: dict[str, Any],
        *,
        factory_id: str | None,
        actor: str,
    ) -> dict[str, Any]:
        target = data.get("id") or factory_id
        with self.db.transaction() as connection:
            factory = self._factory(connection, target, allow_archived=status == "archived")
            previous_status = factory["status"]
            resume_targets = []
            if status == "active" and previous_status == "paused":
                last_resume = connection.execute(
                    "SELECT COALESCE(MAX(id), 0) FROM events WHERE factory_id = ? AND type = 'factory.resumed'",
                    (factory["id"],),
                ).fetchone()[0]
                resume_targets = [
                    row["member_id"] for row in connection.execute(
                        """SELECT DISTINCT e.member_id FROM events e
                           JOIN members m ON m.id = e.member_id
                           WHERE e.factory_id = ? AND e.type = 'factory.agent_pause' AND e.id > ?
                             AND m.status IN ('starting', 'idle', 'busy', 'blocked')
                             AND NOT EXISTS (SELECT 1 FROM events a WHERE a.member_id = m.id
                                             AND a.type = 'member.attached')""",
                        (factory["id"], last_resume),
                    )
                ]
            connection.execute(
                "UPDATE factories SET status = ?, updated_at = ? WHERE id = ?",
                (status, utc_now(), factory["id"]),
            )
            self._event(connection, factory["id"], actor, f"factory.{status}")
            if status == "paused" and previous_status != "paused":
                members = connection.execute(
                    """SELECT m.id FROM members m WHERE m.factory_id = ?
                       AND m.status IN ('starting', 'idle', 'busy', 'blocked')
                       AND NOT EXISTS (SELECT 1 FROM events a WHERE a.member_id = m.id
                                       AND a.type = 'member.attached')""",
                    (factory["id"],),
                ).fetchall()
                for member in members:
                    self._event(connection, factory["id"], actor, "factory.agent_pause", member_id=member["id"])
            elif status == "active":
                for member_id in resume_targets:
                    self._event(connection, factory["id"], actor, "factory.agent_resume", member_id=member_id)
            if status == "archived":
                connection.execute(
                    "UPDATE selected_factory SET factory_id = NULL WHERE singleton = 1 AND factory_id = ?",
                    (factory["id"],),
                )
            updated = connection.execute(
                "SELECT * FROM factories WHERE id = ?", (factory["id"],)
            ).fetchone()
            return self._factory_view(connection, updated)

    def factory_pause(self, data: dict[str, Any], *, factory_id: str | None = None, actor: str = "user", **_: Any) -> dict[str, Any]:
        return self._factory_status("paused", data, factory_id=factory_id, actor=actor)

    def factory_resume(self, data: dict[str, Any], *, factory_id: str | None = None, actor: str = "user", **_: Any) -> dict[str, Any]:
        return self._factory_status("active", data, factory_id=factory_id, actor=actor)

    def factory_archive(self, data: dict[str, Any], *, factory_id: str | None = None, actor: str = "user", **_: Any) -> dict[str, Any]:
        return self._factory_status("archived", data, factory_id=factory_id, actor=actor)

    def factory_delete(self, data: dict[str, Any], **_: Any) -> dict[str, Any]:
        target = data.get("id")
        if not isinstance(target, str) or not target:
            raise ServiceError("an explicit factory ID is required")
        with self.db.transaction() as connection:
            if not connection.execute("DELETE FROM factories WHERE id = ?", (target,)).rowcount:
                raise ServiceError(f"factory not found: {target}")
        return {"id": target, "deleted": True}

    def _repo_add(
        self,
        connection: sqlite3.Connection,
        factory_id: str,
        data: dict[str, Any],
    ) -> dict[str, Any]:
        raw_path = str(data.get("path", "")).strip()
        if not raw_path:
            raise ServiceError("repository path is required")
        path = Path(raw_path).expanduser()
        try:
            resolved = path.resolve(strict=True)
        except FileNotFoundError as error:
            raise ServiceError(f"repository path does not exist: {path}") from error
        if not resolved.is_dir():
            raise ServiceError(f"repository path is not a directory: {resolved}")
        repo_id = _id("repo")
        branch = str(data.get("default_branch", "main"))
        try:
            connection.execute(
                """
                INSERT INTO factory_repos(id, factory_id, path, default_branch, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (repo_id, factory_id, str(resolved), branch, utc_now()),
            )
        except sqlite3.IntegrityError as error:
            raise ServiceError(f"repository already exists in this factory: {resolved}") from error
        return {"id": repo_id, "path": str(resolved), "default_branch": branch}

    def repo_add(
        self,
        data: dict[str, Any],
        *,
        factory_id: str | None = None,
        actor: str = "user",
        **_: Any,
    ) -> dict[str, Any]:
        with self.db.transaction() as connection:
            factory = self._factory(connection, factory_id)
            repo = self._repo_add(connection, factory["id"], data)
            self._event(connection, factory["id"], actor, "repo.added", data=repo)
            return repo

    def fs_browse(self, data: dict[str, Any], **_: Any) -> dict[str, Any]:
        """List the sub-directories of a directory so the UI can offer a folder chooser."""
        path = Path(data.get("path") or Path.home()).expanduser().resolve()
        if not path.is_dir():
            raise ServiceError(f"not a directory: {path}")
        dirs = []
        try:
            for entry in sorted(path.iterdir(), key=lambda item: item.name.lower()):
                if entry.name.startswith(".") or not entry.is_dir():
                    continue
                dirs.append({"name": entry.name, "path": str(entry), "git": (entry / ".git").exists()})
        except PermissionError:
            raise ServiceError(f"cannot read {path}") from None
        result: dict[str, Any] = {
            "path": str(path), "parent": str(path.parent) if path.parent != path else None,
            "home": str(Path.home()), "git": (path / ".git").exists(), "dirs": dirs[:500],
            "branches": [], "branch": None,
        }
        if result["git"]:
            def git(*args: str) -> str:
                done = subprocess.run(["git", "-C", str(path), *args], capture_output=True, text=True, timeout=10)
                return done.stdout.strip() if done.returncode == 0 else ""
            result["branches"] = [name for name in git("branch", "--format=%(refname:short)").splitlines() if name]
            result["branch"] = git("symbolic-ref", "--short", "HEAD") or None
        return result

    def repo_list(self, data: dict[str, Any], *, factory_id: str | None = None, **_: Any) -> list[dict[str, Any]]:
        with self.db.connect() as connection:
            factory = self._factory(connection, factory_id)
            return [
                dict(row)
                for row in connection.execute(
                    "SELECT id, path, default_branch, created_at FROM factory_repos WHERE factory_id = ? ORDER BY path",
                    (factory["id"],),
                )
            ]

    def repo_remove(
        self,
        data: dict[str, Any],
        *,
        factory_id: str | None = None,
        actor: str = "user",
        **_: Any,
    ) -> dict[str, Any]:
        repo_id = data.get("id")
        path = data.get("path")
        if not repo_id and not path:
            raise ServiceError("repository id or path is required")
        with self.db.transaction() as connection:
            factory = self._factory(connection, factory_id)
            row = connection.execute(
                "SELECT id, path FROM factory_repos WHERE factory_id = ? AND (id = ? OR path = ?)",
                (factory["id"], repo_id, path),
            ).fetchone()
            if row is None:
                raise ServiceError("repository not found in this factory")
            connection.execute("DELETE FROM factory_repos WHERE id = ?", (row["id"],))
            self._event(connection, factory["id"], actor, "repo.removed", data=dict(row))
            return dict(row)

    def role_defaults(self, data: dict[str, Any], **_: Any) -> list[dict[str, Any]]:
        with self.db.connect() as connection:
            return [
                self._role_view(row)
                for row in connection.execute(
                    "SELECT * FROM roles WHERE factory_id IS NULL AND active = 1 ORDER BY name"
                )
            ]

    def _role_view(self, row: sqlite3.Row) -> dict[str, Any]:
        result = dict(row)
        result["permissions"] = _load(result.pop("permissions_json"))
        result["stages"] = _load(result.pop("stages_json"))
        if result.get("factory_id"):
            with self.db.connect() as connection:
                selected = connection.execute(
                    "SELECT model_id FROM factory_models WHERE factory_id = ? AND role_name = ?",
                    (result["factory_id"], result["name"]),
                ).fetchone()
            result["selected_model"] = selected["model_id"] if selected else None
            with self.db.connect() as connection:
                chosen = connection.execute(
                    "SELECT harness_id FROM factory_role_harness WHERE factory_id = ? AND role_name = ?",
                    (result["factory_id"], result["name"]),
                ).fetchone()
            result["selected_harness"] = chosen["harness_id"] if chosen else None
            with self.db.connect() as connection:
                effort = connection.execute(
                    "SELECT effort FROM factory_role_effort WHERE factory_id = ? AND role_name = ?",
                    (result["factory_id"], result["name"]),
                ).fetchone()
            result["selected_effort"] = effort["effort"] if effort else None
        return result

    def role_list(self, data: dict[str, Any], *, factory_id: str | None = None, **_: Any) -> list[dict[str, Any]]:
        with self.db.connect() as connection:
            factory = self._factory(connection, factory_id)
            rows = connection.execute(
                "SELECT * FROM roles WHERE factory_id = ? AND active = 1 ORDER BY name, version DESC",
                (factory["id"],),
            )
            return [self._role_view(row) for row in rows]

    def role_show(self, data: dict[str, Any], *, factory_id: str | None = None, **_: Any) -> dict[str, Any]:
        name = data.get("name")
        if not name:
            raise ServiceError("role name is required")
        with self.db.connect() as connection:
            factory = self._factory(connection, factory_id)
            row = connection.execute(
                "SELECT * FROM roles WHERE factory_id = ? AND name = ? AND active = 1 ORDER BY version DESC LIMIT 1",
                (factory["id"], name),
            ).fetchone()
            if row is None:
                raise ServiceError(f"role not found: {name}")
            return self._role_view(row)

    def role_history(self, data: dict[str, Any], *, factory_id: str | None = None, **_: Any) -> list[dict[str, Any]]:
        name, scope = data.get("name"), data.get("scope", "factory")
        if not isinstance(name, str) or not name.strip():
            raise ServiceError("role name is required")
        if scope not in ("factory", "installation"):
            raise ServiceError("role scope must be factory or installation")
        with self.db.connect() as connection:
            target = self._factory(connection, factory_id, allow_archived=True)["id"] if scope == "factory" else None
            rows = connection.execute(
                "SELECT * FROM roles WHERE factory_id IS ? AND name = ? ORDER BY version",
                (target, name),
            ).fetchall()
            if not rows:
                raise ServiceError(f"role not found: {name}")
            return [self._role_view(row) for row in rows]

    def role_diff(self, data: dict[str, Any], *, factory_id: str | None = None, **_: Any) -> dict[str, Any]:
        from_version, to_version = data.get("from_version"), data.get("to_version")
        if type(from_version) is not int or type(to_version) is not int or from_version < 1 or to_version < 1:
            raise ServiceError("role versions must be positive integers")
        history = self.role_history(data, factory_id=factory_id)
        versions = {role["version"]: role for role in history}
        if from_version not in versions or to_version not in versions:
            raise ServiceError("role version not found")
        before, after = versions[from_version], versions[to_version]
        fields = ("instructions", "permissions", "stages", "default_model", "permission_mode")
        return {
            "name": data["name"], "scope": data.get("scope", "factory"),
            "from_version": from_version, "to_version": to_version,
            "changes": {field: {"from": before[field], "to": after[field]}
                        for field in fields if before[field] != after[field]},
        }

    def role_create(
        self,
        data: dict[str, Any],
        *,
        factory_id: str | None = None,
        actor: str = "user",
        **_: Any,
    ) -> dict[str, Any]:
        name = str(data.get("name", "")).strip()
        if name == "investigator":
            raise ServiceError("the investigator is managed by installation settings")
        if not name:
            raise ServiceError("role name is required")
        instructions = str(data.get("instructions", "")).strip()
        if not instructions:
            raise ServiceError("role instructions are required")
        permissions = data.get("permissions", [])
        stages = data.get("stages", [])
        self._validate_role_patch({key: data[key] for key in ("permissions", "stages", "default_model", "permission_mode") if key in data})
        if not isinstance(permissions, list) or not isinstance(stages, list):
            raise ServiceError("role permissions and stages must be lists")
        now = utc_now()
        with self.db.transaction() as connection:
            factory = self._factory(connection, factory_id)
            existing = connection.execute(
                "SELECT MAX(version) FROM roles WHERE factory_id = ? AND name = ?",
                (factory["id"], name),
            ).fetchone()[0]
            version = int(existing or 0) + 1
            role_id = _id("role")
            connection.execute(
                """
                INSERT INTO roles(
                    id, factory_id, name, version, instructions, permissions_json,
                    default_model, permission_mode, stages_json, source, active, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'factory', 1, ?)
                """,
                (
                    role_id,
                    factory["id"],
                    name,
                    version,
                    instructions,
                    _dump(permissions),
                    data.get("default_model"),
                    data.get("permission_mode"),
                    _dump(stages),
                    now,
                ),
            )
            self._event(connection, factory["id"], actor, "role.created", data={"name": name, "version": version})
            row = connection.execute("SELECT * FROM roles WHERE id = ?", (role_id,)).fetchone()
            return self._role_view(row)

    def role_update(
        self,
        data: dict[str, Any],
        *,
        factory_id: str | None = None,
        actor: str = "user",
        **_: Any,
    ) -> dict[str, Any]:
        name = data.get("name")
        patch = data.get("patch", {})
        scope = data.get("scope", "factory")
        if name == "investigator":
            raise ServiceError("the investigator is managed by installation settings")
        if not name or not isinstance(patch, dict):
            raise ServiceError("role name and an update object are required")
        if scope not in {"factory", "installation"}:
            raise ServiceError("role scope must be factory or installation")
        self._validate_role_patch(patch)
        with self.db.transaction() as connection:
            if scope == "factory":
                factory = self._factory(connection, factory_id)
                target_factory = factory["id"]
            else:
                target_factory = None
                selected = connection.execute(
                    "SELECT factory_id FROM selected_factory WHERE singleton = 1"
                ).fetchone()
                selected_id = factory_id or (selected["factory_id"] if selected else None)
                factory = self._factory(connection, selected_id) if selected_id else None
            current = connection.execute(
                "SELECT * FROM roles WHERE factory_id IS ? AND name = ? AND active = 1 ORDER BY version DESC LIMIT 1",
                (target_factory, name),
            ).fetchone()
            if current is None:
                raise ServiceError(f"role not found: {name}")
            instructions = patch.get("instructions", current["instructions"])
            permissions = patch.get("permissions", _load(current["permissions_json"]))
            stages = patch.get("stages", _load(current["stages_json"]))
            model = patch.get("default_model", current["default_model"])
            permission_mode = patch.get("permission_mode", current["permission_mode"])
            version = current["version"] + 1
            connection.execute("UPDATE roles SET active = 0 WHERE id = ?", (current["id"],))
            role_id = _id("role")
            source = f"installation-default@v{version}" if scope == "installation" else "factory"
            connection.execute(
                """
                INSERT INTO roles(
                    id, factory_id, name, version, instructions, permissions_json,
                    default_model, permission_mode, stages_json, source, active, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?)
                """,
                (
                    role_id,
                    target_factory,
                    name,
                    version,
                    instructions,
                    _dump(permissions),
                    model,
                    permission_mode,
                    _dump(stages),
                    source,
                    utc_now(),
                ),
            )
            if scope == "installation" and factory is not None:
                self._event(
                    connection,
                    factory["id"],
                    actor,
                    "role.default_updated",
                    data={"name": name, "version": version},
                )
            elif scope == "factory":
                self._event(
                    connection,
                    factory["id"],
                    actor,
                    "role.updated",
                    data={"name": name, "version": version},
                )
            row = connection.execute("SELECT * FROM roles WHERE id = ?", (role_id,)).fetchone()
            return self._role_view(row)

    def role_retire(
        self,
        data: dict[str, Any],
        *,
        factory_id: str | None = None,
        actor: str = "user",
        **_: Any,
    ) -> dict[str, Any]:
        name = data.get("name")
        if name == "investigator":
            raise ServiceError("the investigator is managed by installation settings")
        if not name:
            raise ServiceError("role name is required")
        with self.db.transaction() as connection:
            factory = self._factory(connection, factory_id)
            row = connection.execute(
                "SELECT * FROM roles WHERE factory_id = ? AND name = ? AND active = 1 ORDER BY version DESC LIMIT 1",
                (factory["id"], name),
            ).fetchone()
            if row is None:
                raise ServiceError(f"role not found: {name}")
            connection.execute("UPDATE roles SET active = 0 WHERE id = ?", (row["id"],))
            self._event(connection, factory["id"], actor, "role.retired", data={"name": name})
            return self._role_view(connection.execute("SELECT * FROM roles WHERE id = ?", (row["id"],)).fetchone())

    def pipeline_show(self, data: dict[str, Any], *, factory_id: str | None = None, **_: Any) -> list[dict[str, Any]]:
        with self.db.connect() as connection:
            factory = self._factory(connection, factory_id)
            return [
                {**dict(row), "gates": _load(row["gates_json"])}
                for row in connection.execute(
                    "SELECT * FROM pipeline_stages WHERE factory_id = ? ORDER BY position",
                    (factory["id"],),
                )
            ]

    def pipeline_set(
        self,
        data: dict[str, Any],
        *,
        factory_id: str | None = None,
        actor: str = "user",
        **_: Any,
    ) -> list[dict[str, Any]]:
        stages = self._pipeline_items(data.get("stages"))
        names = [item["name"] for item in stages]
        with self.db.transaction() as connection:
            factory = self._factory(connection, factory_id)
            occupied = {
                row["stage"] for row in connection.execute(
                    "SELECT DISTINCT stage FROM tasks WHERE factory_id = ?", (factory["id"],)
                )
            }
            if occupied - set(names):
                raise ServiceError(
                    f"cannot remove stages containing tasks: {', '.join(sorted(occupied - set(names)))}"
                )
            connection.execute("DELETE FROM pipeline_stages WHERE factory_id = ?", (factory["id"],))
            for position, item in enumerate(stages):
                connection.execute(
                    "INSERT INTO pipeline_stages(id, factory_id, name, position, gates_json) VALUES (?, ?, ?, ?, ?)",
                    (_id("stage"), factory["id"], names[position], position, _dump(item.get("gates", {}))),
                )
            self._event(connection, factory["id"], actor, "pipeline.updated", data={"stages": names})
            return [
                {**dict(row), "gates": _load(row["gates_json"])}
                for row in connection.execute(
                    "SELECT * FROM pipeline_stages WHERE factory_id = ? ORDER BY position",
                    (factory["id"],),
                )
            ]

    def harness_list(self, data: dict[str, Any], **_: Any) -> list[dict[str, Any]]:
        with self.db.connect() as connection:
            return [
                {
                    **dict(row),
                    "args": _load(row["args_json"]),
                    "env_allowlist": _load(row["env_allowlist_json"]),
                    "supports": _load(row["supports_json"]),
                    "authority": _load(row["authority_json"]),
                    "installed": bool(row["installed"]),
                    "healthy": bool(row["healthy"]),
                }
                for row in connection.execute(
                    "SELECT * FROM harnesses ORDER BY priority, id"
                )
            ]

    def _harness_fields(self, data: dict[str, Any], *, creating: bool) -> dict[str, Any]:
        fields = {"kind", "command", "args", "env_allowlist", "authority", "priority", "native_resume_template"}
        if not isinstance(data, dict) or set(data) - fields or (not data and not creating):
            raise ServiceError("invalid harness fields")
        values = dict(data)
        if creating:
            values = {
                "kind": "acp", "args": [], "env_allowlist": [], "authority": {},
                "priority": 100, "native_resume_template": None, **values,
            }
        if "kind" in values and values["kind"] not in ("acp", "cli-claude", "cli-codex", "xkodr-app-server"):
            raise ServiceError("harness kind must be acp, cli-claude, cli-codex, or xkodr-app-server")
        if "command" in values and (not isinstance(values["command"], str) or not values["command"].strip()):
            raise ServiceError("harness command is required")
        if creating and "command" not in values:
            raise ServiceError("harness command is required")
        for key in ("args", "env_allowlist"):
            if key in values and (
                not isinstance(values[key], list)
                or any(not isinstance(item, str) or not item for item in values[key])
            ):
                raise ServiceError(f"harness {key} must be a list of non-empty strings")
        if "authority" in values and not isinstance(values["authority"], dict):
            raise ServiceError("harness authority must be an object")
        if "priority" in values and (type(values["priority"]) is not int or values["priority"] < 0):
            raise ServiceError("harness priority must be a non-negative integer")
        if "native_resume_template" in values and values["native_resume_template"] is not None and (
            not isinstance(values["native_resume_template"], str) or "{session_id}" not in values["native_resume_template"]
        ):
            raise ServiceError("native resume template must include {session_id}, or be null")
        return values

    def harness_create(self, data: dict[str, Any], **_: Any) -> dict[str, Any]:
        harness_id = data.get("id")
        if not isinstance(harness_id, str) or not harness_id.strip():
            raise ServiceError("harness id is required")
        values = self._harness_fields({key: value for key, value in data.items() if key != "id"}, creating=True)
        now = utc_now()
        with self.db.transaction() as connection:
            try:
                connection.execute(
                    """
                    INSERT INTO harnesses(id, kind, command, args_json, env_allowlist_json,
                        supports_json, authority_json, priority, installed, healthy,
                        native_resume_template, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, '{}', ?, ?, ?, 0, ?, ?, ?)
                    """,
                    (harness_id, values["kind"], values["command"], _dump(values["args"]),
                     _dump(values["env_allowlist"]), _dump(values["authority"]), values["priority"],
                     int(shutil.which(values["command"]) is not None), values["native_resume_template"], now, now),
                )
            except sqlite3.IntegrityError as error:
                raise ServiceError(f"harness already exists: {harness_id}") from error
            return next(item for item in self.harness_list({}) if item["id"] == harness_id)

    def harness_update(self, data: dict[str, Any], **_: Any) -> dict[str, Any]:
        harness_id = data.get("id")
        if not isinstance(harness_id, str) or not harness_id:
            raise ServiceError("harness id is required")
        values = self._harness_fields(data.get("patch"), creating=False)
        with self.db.transaction() as connection:
            current = connection.execute("SELECT * FROM harnesses WHERE id = ?", (harness_id,)).fetchone()
            if current is None:
                raise ServiceError(f"harness not found: {harness_id}")
            mapping = {"args": "args_json", "env_allowlist": "env_allowlist_json", "authority": "authority_json"}
            updates = {mapping.get(key, key): _dump(value) if key in mapping else value for key, value in values.items()}
            launch_fields = {"kind", "command", "args_json", "env_allowlist_json", "authority_json", "native_resume_template"}
            changed = any(key in launch_fields and current[key] != value for key, value in updates.items())
            if changed:
                updates["supports_json"] = "{}"
                updates["healthy"] = 0
                updates["installed"] = int(shutil.which(values.get("command", current["command"])) is not None)
            assignments = ", ".join(f"{key} = ?" for key in updates)
            connection.execute(
                f"UPDATE harnesses SET {assignments}, updated_at = ? WHERE id = ?",
                (*updates.values(), utc_now(), harness_id),
            )
            return next(item for item in self.harness_list({}) if item["id"] == harness_id)

    def harness_remove(self, data: dict[str, Any], **_: Any) -> dict[str, Any]:
        harness_id = data.get("id")
        if not isinstance(harness_id, str) or not harness_id:
            raise ServiceError("harness id is required")
        with self.db.transaction() as connection:
            row = next((item for item in self.harness_list({}) if item["id"] == harness_id), None)
            if row is None:
                raise ServiceError(f"harness not found: {harness_id}")
            if any(connection.execute(query, (harness_id,)).fetchone() for query in (
                "SELECT 1 FROM models WHERE harness_id = ?",
                "SELECT 1 FROM members WHERE harness_id = ?",
                "SELECT 1 FROM runs WHERE harness_id = ?",
            )):
                raise ServiceError("harness is referenced by models, members, or runs")
            connection.execute("DELETE FROM harnesses WHERE id = ?", (harness_id,))
            return row

    def harness_detect(self, data: dict[str, Any], **_: Any) -> list[dict[str, Any]]:
        # Discovery is intentionally limited to documented ACP entry points.
        # It never probes Xkodr's test-only mock or reads any harness credentials.
        candidates = (
            ("xkodr", "acp", "xkodr-acp", [], 0),
            ("codex", "cli-codex", "codex", [], 1),
            ("claude", "cli-claude", "claude", [], 2),
            ("cursor", "acp", "cursor-agent", ["acp"], 3),
            ("gemini", "acp", "gemini", ["--acp"], 4),
        )
        detected: list[dict[str, Any]] = []
        with self.db.transaction() as connection:
            for harness_id, kind, command, args, priority in candidates:
                existing = connection.execute(
                    "SELECT * FROM harnesses WHERE id = ?", (harness_id,)
                ).fetchone()
                if existing is not None:
                    executable = shutil.which(existing["command"])
                    if kind == "cli-codex" and (best := _best_codex(executable)) and best != existing["command"]:
                        # Only repoint auto-detected paths, and make the harness prove itself again.
                        if existing["command"] in (shutil.which("codex"), *CODEX_APP_BINARIES):
                            supports = _load(existing["supports_json"], {})
                            supports["native_resume_verified"] = False
                            connection.execute(
                                """UPDATE harnesses SET command = ?, native_resume_template = ?, healthy = 0,
                                   supports_json = ?, updated_at = ? WHERE id = ?""",
                                (best, resume_template(kind, shlex.quote(best)), _dump(supports), utc_now(), harness_id),
                            )
                            existing = connection.execute("SELECT * FROM harnesses WHERE id = ?", (harness_id,)).fetchone()
                            executable = best
                    if executable is None:
                        connection.execute(
                            "UPDATE harnesses SET installed = 0, healthy = 0, supports_json = '{}', updated_at = ? WHERE id = ?",
                            (utc_now(), harness_id),
                        )
                        continue
                    connection.execute(
                        "UPDATE harnesses SET installed = 1, updated_at = ? WHERE id = ?",
                        (utc_now(), harness_id),
                    )
                    detected.append({
                        "id": harness_id, "command": existing["command"],
                        "args": _load(existing["args_json"]), "installed": True,
                        "healthy": bool(existing["healthy"]),
                        "native_resume": _load(existing["supports_json"], {}).get("native_resume", False),
                    })
                    continue
                executable = _best_codex() if kind == "cli-codex" else shutil.which(command)
                if executable is None:
                    continue
                cli = kind in CLI_KINDS
                xkodr = harness_id == "xkodr"
                supports = {
                    "mcp_stdio": True,
                    "resume": cli or xkodr,
                    "native_resume": cli or xkodr,
                    "native_resume_verified": False,
                }
                now = utc_now()
                connection.execute(
                    """
                    INSERT INTO harnesses(
                        id, kind, command, args_json, env_allowlist_json, supports_json,
                        authority_json, priority, installed, healthy, native_resume_template,
                        created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, '{}', ?, 1, 0, ?, ?, ?)
                    """,
                    (
                        harness_id,
                        kind,
                        executable,
                        _dump(args),
                        _dump([*CLI_ENV_ALLOWLIST, "XKODR_HOME"] if cli or xkodr else []),
                        _dump(supports),
                        priority,
                        resume_template(kind, shlex.quote(executable)) if cli else (
                            _xkodr_resume_template(executable) if xkodr else None),
                        now,
                        now,
                    ),
                )
                detected.append(
                    {
                        "id": harness_id,
                        "command": executable,
                        "args": args,
                        "installed": True,
                        "healthy": False,
                        "native_resume": supports["native_resume"],
                    }
                )
        for item in detected:
            try:
                self.harness_refresh_models({"id": item["id"]})
            except ServiceError:
                pass
        return detected

    def harness_priority(
        self,
        data: dict[str, Any],
        *,
        actor: str = "user",
        **_: Any,
    ) -> list[dict[str, Any]]:
        order = data.get("order")
        if not isinstance(order, list) or not order:
            raise ServiceError("harness priority order must be a list of harness ids")
        with self.db.transaction() as connection:
            for priority, harness_id in enumerate(order):
                connection.execute(
                    "UPDATE harnesses SET priority = ?, updated_at = ? WHERE id = ?",
                    (priority, utc_now(), harness_id),
                )
            connection.execute(
                """
                INSERT INTO installation_settings(key, value_json, updated_at)
                VALUES ('harness_priority', ?, ?)
                ON CONFLICT(key) DO UPDATE SET value_json = excluded.value_json, updated_at = excluded.updated_at
                """,
                (_dump(order), utc_now()),
            )
            for row in connection.execute("SELECT factory_id FROM factories WHERE status <> 'archived'"):
                self._event(connection, row["factory_id"], actor, "harness.priority_updated", data={"order": order})
        return self.harness_list({})

    def harness_refresh_models(self, data: dict[str, Any], **_: Any) -> dict[str, Any]:
        """Read each harness's own model list. This is the only way models enter the catalog."""
        wanted = data.get("id")
        harnesses = [item for item in self.harness_list({}) if item["installed"] and (not wanted or item["id"] == wanted)]
        if wanted and not harnesses:
            raise ServiceError(f"harness is not installed: {wanted}")
        report: dict[str, Any] = {}
        for harness in harnesses:
            try:
                found = discover(harness["kind"], harness["command"], harness["args"], harness["env_allowlist"])
                ids = [
                    self.model_register({
                        "harness_id": harness["id"], "provider_model": item["provider_model"],
                        "provider": item["provider"], "cost_class": "subscription",
                    })["id"]
                    for item in found
                ]
                efforts = {item["provider_model"]: item.get("efforts", []) for item in found}
            except Exception as error:  # discovery runs third-party CLIs; one harness must not break the rest
                report[harness["id"]] = {"error": f"{type(error).__name__}: {error}"}
                continue
            with self.db.transaction() as connection:
                row = connection.execute("SELECT supports_json FROM harnesses WHERE id = ?", (harness["id"],)).fetchone()
                supports = _load(row["supports_json"], {})
                supports["efforts"] = efforts
                connection.execute("UPDATE harnesses SET supports_json = ? WHERE id = ?", (_dump(supports), harness["id"]))
            with self.db.transaction() as connection:
                for row in connection.execute("SELECT id FROM models WHERE harness_id = ?", (harness["id"],)).fetchall():
                    if row["id"] in ids:
                        continue
                    if not any(connection.execute(query, (row["id"],)).fetchone() for query in (
                        "SELECT 1 FROM factory_models WHERE model_id = ?", "SELECT 1 FROM members WHERE model_id = ?",
                        "SELECT 1 FROM runs WHERE model_id = ?", "SELECT 1 FROM roles WHERE default_model = ?",
                    )):
                        connection.execute("DELETE FROM models WHERE id = ?", (row["id"],))
            report[harness["id"]] = {"models": ids}
        return report

    def harness_default(self, data: dict[str, Any], **_: Any) -> dict[str, Any]:
        """Installation default harness; null means highest-priority verified harness."""
        with self.db.transaction() as connection:
            if "id" in data:
                value = data["id"]
                if value in (None, "", "auto"):
                    connection.execute("DELETE FROM installation_settings WHERE key = 'default_harness'")
                else:
                    if connection.execute("SELECT 1 FROM harnesses WHERE id = ?", (value,)).fetchone() is None:
                        raise ServiceError(f"harness not found: {value}")
                    connection.execute(
                        """INSERT INTO installation_settings(key, value_json, updated_at) VALUES ('default_harness', ?, ?)
                           ON CONFLICT(key) DO UPDATE SET value_json = excluded.value_json, updated_at = excluded.updated_at""",
                        (_dump(value), utc_now()),
                    )
            row = connection.execute("SELECT value_json FROM installation_settings WHERE key = 'default_harness'").fetchone()
            return {"default_harness": _load(row["value_json"]) if row else None}

    def _restart_supervisor(self, factory_id: str, actor: str) -> None:
        """Stop the factory's running (non-attached) supervisor and start it again with the new settings, resuming its session unless the harness changed.

        The stopped member keeps its native session, so it can still be resumed from its harness.
        """
        with self.db.connect() as connection:
            factory = connection.execute("SELECT status FROM factories WHERE id = ?", (factory_id,)).fetchone()
            managed = connection.execute("SELECT 1 FROM factory_bootstrap WHERE factory_id = ?", (factory_id,)).fetchone()
            running = [row["id"] for row in connection.execute(
                """SELECT m.id FROM members m JOIN roles r ON r.id = m.role_id
                   WHERE m.factory_id = ? AND r.name = 'supervisor' AND m.status NOT IN ('failed', 'stopped')
                     AND NOT EXISTS (SELECT 1 FROM events e WHERE e.member_id = m.id AND e.type = 'member.attached')""",
                (factory_id,))]
        if factory is None or factory["status"] != "active" or managed is None:
            return
        with self.db.transaction() as connection:
            connection.execute("SAVEPOINT restart_supervisor")
            for member_id in running:
                self.member_stop({"id": member_id}, factory_id=factory_id, actor=actor)
            previous = connection.execute(
                """SELECT m.id, m.factory_id, r.name AS role_name, m.harness_id, m.session_ref, m.native_session_ref
                   FROM members m JOIN roles r ON r.id = m.role_id
                   WHERE m.factory_id = ? AND r.name = 'supervisor' AND m.session_ref IS NOT NULL
                     AND NOT EXISTS (SELECT 1 FROM events e WHERE e.member_id = m.id AND e.type = 'member.attached')
                   ORDER BY m.created_at DESC, m.rowid DESC LIMIT 1""",
                (factory_id,)).fetchone()
            connection.execute("UPDATE factory_bootstrap SET member_id = NULL, reason = NULL WHERE factory_id = ?", (factory_id,))
            self._bootstrap_supervisor(connection, factory_id, actor)
            fresh = connection.execute("SELECT member_id, reason FROM factory_bootstrap WHERE factory_id = ?", (factory_id,)).fetchone()
            reason = fresh["reason"]
            if previous and not reason and fresh["member_id"]:
                # Only a different harness needs a new session; otherwise the supervisor resumes its own.
                connection.execute(
                    """UPDATE members SET session_ref = ?, native_session_ref = ?, session_cwd = ?
                       WHERE id = ? AND harness_id = ?""",
                    (previous["session_ref"], previous["native_session_ref"], self._member_cwd(dict(previous)),
                     fresh["member_id"], previous["harness_id"]),
                )
            if reason:
                # The new supervisor cannot start: keep the old one running rather than leave the factory without.
                connection.execute("ROLLBACK TO restart_supervisor")
                connection.execute("RELEASE restart_supervisor")
                raise ServiceError(f"supervisor not restarted, the current one keeps running: {reason}")
            connection.execute("RELEASE restart_supervisor")

    def factory_supervisor_restart(
        self, data: dict[str, Any], *, factory_id: str | None = None, actor: str = "user", **_: Any
    ) -> dict[str, Any]:
        with self.db.connect() as connection:
            factory = self._factory(connection, data.get("id") or factory_id)
        self._restart_supervisor(factory["id"], actor)
        return self.factory_show({"id": factory["id"]})

    def role_configure(
        self, data: dict[str, Any], *, factory_id: str | None = None, actor: str = "user", restart: bool = True, **_: Any
    ) -> dict[str, Any]:
        """Set a role's harness and model for this factory. "default" or null clears the override."""
        name = data.get("name") or data.get("role")
        if name == "investigator":
            raise ServiceError("the investigator is managed by installation settings")
        if not name:
            raise ServiceError("role name is required")
        clear = (None, "", "default")
        def settings() -> tuple[Any, ...]:
            view = self.role_show({"name": name}, factory_id=factory_id)
            return view.get("selected_harness"), view.get("selected_model"), view.get("selected_effort")

        before = settings() if restart and name == "supervisor" else None
        with self.db.transaction() as connection:
            factory = self._factory(connection, factory_id)
            if connection.execute(
                "SELECT 1 FROM roles WHERE factory_id = ? AND name = ? AND active = 1", (factory["id"], name)
            ).fetchone() is None:
                raise ServiceError(f"role not found: {name}")
            harness = data["harness"] if "harness" in data else None
            model = data["model"] if "model" in data else None
            if "harness" in data and harness not in clear:
                if connection.execute("SELECT 1 FROM harnesses WHERE id = ?", (harness,)).fetchone() is None:
                    raise ServiceError(f"harness not found: {harness}")
            if "model" in data and model not in clear:
                row = connection.execute("SELECT harness_id FROM models WHERE id = ?", (model,)).fetchone()
                if row is None:
                    raise ServiceError(f"model not found: {model}; models come from `xpedtr harness refresh-models`")
                current = harness if "harness" in data else (
                    connection.execute("SELECT harness_id FROM factory_role_harness WHERE factory_id = ? AND role_name = ?",
                                       (factory["id"], name)).fetchone() or {"harness_id": None})["harness_id"]
                if harness in clear and "harness" in data:
                    raise ServiceError("a model requires a harness; set both or neither")
                if current and current != row["harness_id"]:
                    raise ServiceError(f"model {model} belongs to harness {row['harness_id']}, not {current}")
                if not current:
                    harness, data = row["harness_id"], {**data, "harness": row["harness_id"]}
            if "harness" in data:
                if harness in clear:
                    connection.execute("DELETE FROM factory_role_harness WHERE factory_id = ? AND role_name = ?", (factory["id"], name))
                    if "model" not in data:
                        connection.execute("DELETE FROM factory_models WHERE factory_id = ? AND role_name = ?", (factory["id"], name))
                else:
                    connection.execute(
                        """INSERT INTO factory_role_harness(factory_id, role_name, harness_id) VALUES (?, ?, ?)
                           ON CONFLICT(factory_id, role_name) DO UPDATE SET harness_id = excluded.harness_id""",
                        (factory["id"], name, harness),
                    )
                    kept = connection.execute(
                        "SELECT m.harness_id FROM factory_models f JOIN models m ON m.id = f.model_id WHERE f.factory_id = ? AND f.role_name = ?",
                        (factory["id"], name),
                    ).fetchone()
                    if kept and kept["harness_id"] != harness and "model" not in data:
                        connection.execute("DELETE FROM factory_models WHERE factory_id = ? AND role_name = ?", (factory["id"], name))
            if "model" in data:
                if model in clear:
                    connection.execute("DELETE FROM factory_models WHERE factory_id = ? AND role_name = ?", (factory["id"], name))
                else:
                    connection.execute(
                        """INSERT INTO factory_models(factory_id, role_name, model_id) VALUES (?, ?, ?)
                           ON CONFLICT(factory_id, role_name) DO UPDATE SET model_id = excluded.model_id""",
                        (factory["id"], name, model),
                    )
            if "effort" not in data and ("harness" in data or "model" in data):
                connection.execute("DELETE FROM factory_role_effort WHERE factory_id = ? AND role_name = ?", (factory["id"], name))
            if "effort" in data:
                if data["effort"] in clear:
                    connection.execute("DELETE FROM factory_role_effort WHERE factory_id = ? AND role_name = ?", (factory["id"], name))
                else:
                    chosen_model = connection.execute(
                        "SELECT m.provider_model, m.harness_id FROM factory_models f JOIN models m ON m.id = f.model_id WHERE f.factory_id = ? AND f.role_name = ?",
                        (factory["id"], name)).fetchone()
                    chosen_harness = connection.execute(
                        "SELECT harness_id FROM factory_role_harness WHERE factory_id = ? AND role_name = ?", (factory["id"], name)).fetchone()
                    allowed = self._effort_levels(
                        connection, chosen_model["harness_id"] if chosen_model else (chosen_harness["harness_id"] if chosen_harness else None),
                        chosen_model["provider_model"] if chosen_model else None)
                    if data["effort"] not in allowed:
                        raise ServiceError(
                            f"effort {data['effort']!r} is not offered here; offered: {', '.join(allowed) or 'none'} "
                            "(read from the harness: `xpedtr harness refresh-models`)")
                    connection.execute(
                        """INSERT INTO factory_role_effort(factory_id, role_name, effort) VALUES (?, ?, ?)
                           ON CONFLICT(factory_id, role_name) DO UPDATE SET effort = excluded.effort""",
                        (factory["id"], name, data["effort"]))
            self._event(connection, factory["id"], actor, "role.configured", data={
                "role": name, **({"harness": harness} if "harness" in data else {}), **({"model": model} if "model" in data else {}),
                **({"effort": data["effort"]} if "effort" in data else {}),
            })
        if before is not None and settings() != before:
            self._restart_supervisor(factory["id"], actor)
        return self.role_show({"name": name}, factory_id=factory["id"])

    @staticmethod
    def _effort_levels(connection: sqlite3.Connection, harness_id: str | None, provider_model: str | None) -> list[str]:
        """Effort levels the harness reported: for one model, else the union over the harness (or all harnesses)."""
        rows = connection.execute(
            "SELECT supports_json FROM harnesses" + (" WHERE id = ?" if harness_id else ""), (harness_id,) if harness_id else ()
        ).fetchall()
        levels: list[str] = []
        for row in rows:
            efforts = _load(row["supports_json"], {}).get("efforts", {})
            for model, values in efforts.items():
                if provider_model is None or model == provider_model:
                    levels.extend(value for value in values if value not in levels)
        return levels

    def harness_test(self, data: dict[str, Any], **_: Any) -> dict[str, Any]:
        harness_id = data.get("id")
        if not harness_id:
            raise ServiceError("harness id is required")
        with self.db.connect() as connection:
            row = connection.execute("SELECT * FROM harnesses WHERE id = ?", (harness_id,)).fetchone()
        if row is None or not row["installed"]:
            raise ServiceError(f"harness is not installed: {harness_id}")
        snapshot = dict(row)
        verified: bool | None = None
        if snapshot["kind"] in CLI_KINDS:
            model = data.get("model") or None
            if model is not None and not isinstance(model, str):
                raise ServiceError("invalid model")
            with tempfile.TemporaryDirectory(prefix="xpedtr-harness-test-") as workdir:
                error = verify_native_continuation(
                    snapshot["kind"], snapshot["command"], _load(snapshot["args_json"]),
                    _load(snapshot["env_allowlist_json"]), model, workdir=workdir,
                )
            capabilities, verified = {"mcp_stdio": True, "resume": True, "native_resume": True}, error is None
        else:
            fallback_model = None
            capabilities, error = probe_initialize(
                snapshot["command"], _load(snapshot["args_json"]), _load(snapshot["env_allowlist_json"])
            )
            model = data.get("model") or None
            if error is None and snapshot["native_resume_template"]:
                provider = data.get("provider")
                if (model is not None and not isinstance(model, str)) or (provider is not None and not isinstance(provider, str)):
                    raise ServiceError("invalid model or provider")
                def attempt(model: str | None, provider: str | None) -> str | None:
                    with tempfile.TemporaryDirectory(prefix="xpedtr-harness-test-") as workdir:
                        return verify_acp_native_continuation(
                            snapshot["command"], _load(snapshot["args_json"]), _load(snapshot["env_allowlist_json"]),
                            model, provider, snapshot["native_resume_template"], workdir=workdir,
                        )
                error = attempt(model, provider)
                if error and model is None:
                    # The harness's own default model may be unusable on this account; look for one that works.
                    with self.db.connect() as connection:
                        candidates = [dict(item) for item in connection.execute(
                            "SELECT id, provider_model, provider FROM models WHERE harness_id = ? ORDER BY id", (harness_id,))]
                    for candidate in candidates[:6]:
                        if attempt(candidate["provider_model"], candidate["provider"]) is None:
                            error, fallback_model = None, candidate["id"]
                            break
                verified = error is None
        with self.db.transaction() as connection:
            current = connection.execute("SELECT * FROM harnesses WHERE id = ?", (harness_id,)).fetchone()
            compared = (
                "kind", "command", "args_json", "env_allowlist_json", "authority_json",
                "native_resume_template", "supports_json", "installed", "healthy", "updated_at",
            )
            if current is None or any(current[key] != snapshot[key] for key in compared):
                raise ServiceError("harness changed during test; run it again")
            supports = _load(current["supports_json"], {})
            if capabilities is not None:
                supports.update(capabilities)
                if not capabilities["resume"]:
                    supports["native_resume_verified"] = False
            if verified is not None:
                supports["native_resume_verified"] = verified
            if snapshot["kind"] not in CLI_KINDS and model is None:
                supports["fallback_model"] = fallback_model
            supports["last_test"] = {
                "at": utc_now(), "ok": error is None and bool(supports.get("native_resume_verified")),
                "error": error or (None if supports.get("native_resume_verified") else "native session continuity has not been verified"),
                "model": model if isinstance(model, str) else None,
            }
            connection.execute(
                "UPDATE harnesses SET healthy = ?, supports_json = ?, updated_at = ? WHERE id = ?",
                (int(error is None), _dump(supports), utc_now(), harness_id),
            )
            return {
                "id": harness_id,
                "installed": True,
                "healthy": error is None,
                "capabilities": supports,
                "native_resumability_verified": bool(supports.get("native_resume_verified")),
                "error": error if error else (
                    None if supports.get("native_resume_verified") else "native session continuity has not been verified"
                ),
            }

    def model_list(self, data: dict[str, Any], **_: Any) -> list[dict[str, Any]]:
        with self.db.connect() as connection:
            supported = {row["id"]: _load(row["supports_json"], {}).get("efforts", {})
                         for row in connection.execute("SELECT id, supports_json FROM harnesses")}
            return [
                {**dict(row), "efforts": supported.get(row["harness_id"], {}).get(row["provider_model"], [])}
                for row in connection.execute(
                    """
                    SELECT m.*, h.id AS harness_name FROM models m
                    JOIN harnesses h ON h.id = m.harness_id
                    ORDER BY h.priority, m.id
                    """
                )
            ]

    def _model_fields(self, data: Any, *, creating: bool) -> dict[str, Any]:
        fields = {"harness_id", "provider_model", "provider", "cost_class", "effort"}
        if not isinstance(data, dict) or set(data) - fields or (not data and not creating):
            raise ServiceError("invalid model fields")
        values = dict(data)
        if creating:
            values.setdefault("effort", None)
            if not {"harness_id", "provider_model", "cost_class"} <= values.keys():
                raise ServiceError("model harness_id, provider_model, and cost_class are required")
        for key in ("harness_id", "provider_model"):
            if key in values and (not isinstance(values[key], str) or not values[key].strip()):
                raise ServiceError(f"model {key} must be a non-empty string")
        if "provider" in values and values["provider"] is not None and (
            not isinstance(values["provider"], str) or not values["provider"].strip()
        ):
            raise ServiceError("model provider must be a non-empty string or null")
        if "cost_class" in values and values["cost_class"] not in ("free-local", "subscription", "metered"):
            raise ServiceError("model cost class must be free-local, subscription, or metered")
        if "effort" in values and values["effort"] is not None and (
            not isinstance(values["effort"], str) or not values["effort"].strip()
        ):
            raise ServiceError("model effort must be a non-empty string or null")
        return values

    def model_register(self, data: dict[str, Any], **_: Any) -> dict[str, Any]:
        """Internal: record a model that a harness reported. Not exposed to users."""
        harness_id = data["harness_id"]
        model_id = data.get("id") or f"{harness_id}:{data['provider_model']}"
        values = self._model_fields(
            {key: data[key] for key in ("harness_id", "provider_model", "provider", "cost_class", "effort") if key in data},
            creating=True,
        )
        with self.db.transaction() as connection:
            if connection.execute("SELECT 1 FROM harnesses WHERE id = ?", (harness_id,)).fetchone() is None:
                raise ServiceError(f"harness not found: {harness_id}")
            existing = connection.execute(
                "SELECT id FROM models WHERE harness_id = ? AND COALESCE(provider, '') = COALESCE(?, '') AND provider_model = ?",
                (harness_id, values.get("provider"), values["provider_model"]),
            ).fetchone()
            if existing is None and values.get("provider"):
                # A model first registered without a provider gets the one the harness now reports.
                legacy = connection.execute(
                    "SELECT id FROM models WHERE harness_id = ? AND provider IS NULL AND provider_model = ?",
                    (harness_id, values["provider_model"]),
                ).fetchone()
                if legacy is not None:
                    connection.execute("UPDATE models SET provider = ? WHERE id = ?", (values["provider"], legacy["id"]))
                    existing = legacy
            if existing is None:
                connection.execute(
                    "INSERT INTO models(id, harness_id, provider_model, provider, cost_class, effort) VALUES (?, ?, ?, ?, ?, ?)",
                    (model_id, harness_id, values["provider_model"], values.get("provider"), values["cost_class"], values["effort"]),
                )
            else:
                model_id = existing["id"]
            return next(item for item in self.model_list({}) if item["id"] == model_id)

    def model_select(
        self,
        data: dict[str, Any],
        *,
        factory_id: str | None = None,
        actor: str = "user",
        **_: Any,
    ) -> dict[str, Any]:
        role_name = data.get("role")
        model_id = data.get("model")
        if role_name == "investigator":
            raise ServiceError("the investigator is managed by installation settings")
        if not role_name or not model_id:
            raise ServiceError("role and model are required")
        with self.db.transaction() as connection:
            factory = self._factory(connection, factory_id)
            model = connection.execute("SELECT * FROM models WHERE id = ?", (model_id,)).fetchone()
            if model is None:
                raise ServiceError(f"model not found: {model_id}")
            decision = evaluate_model(_load(factory["policy_json"], {}), model_id, model["cost_class"])
            if decision.outcome != "allow":
                raise ServiceError(decision.reason)
            role = connection.execute(
                "SELECT * FROM roles WHERE factory_id = ? AND name = ? AND active = 1 ORDER BY version DESC LIMIT 1",
                (factory["id"], role_name),
            ).fetchone()
            if role is None:
                raise ServiceError(f"role not found: {role_name}")
            connection.execute(
                """
                INSERT INTO factory_models(factory_id, role_name, model_id) VALUES (?, ?, ?)
                ON CONFLICT(factory_id, role_name) DO UPDATE SET model_id = excluded.model_id
                """,
                (factory["id"], role_name, model_id),
            )
            self._event(connection, factory["id"], actor, "model.selected", data={"role": role_name, "model": model_id})
            return {"factory_id": factory["id"], "role": role_name, "model": model_id}

    def task_list(
        self,
        data: dict[str, Any],
        *,
        factory_id: str | None = None,
        **_: Any,
    ) -> list[dict[str, Any]]:
        with self.db.connect() as connection:
            factory = self._factory(connection, factory_id)
            clauses = ["factory_id = ?"]
            values: list[Any] = [factory["id"]]
            for key in ("stage", "state", "assignee_id"):
                if data.get(key):
                    clauses.append(f"{key} = ?")
                    values.append(data[key])
            view = data.get("view")
            if view is not None:
                if view not in ("board", "archive"):
                    raise ServiceError("task list view must be board or archive")
                archived = """(state = 'done' AND COALESCE((
                    SELECT julianday(e.ts) <= julianday(?, '-7 days') FROM events e
                    WHERE e.factory_id=tasks.factory_id AND e.task_id=tasks.id
                      AND e.type='task.transitioned' AND json_extract(e.data_json,'$.to')='done'
                    ORDER BY e.id DESC LIMIT 1
                ), 0) AND NOT EXISTS (
                    SELECT 1 FROM events r WHERE r.factory_id=tasks.factory_id AND r.task_id=tasks.id
                      AND r.type='task.delivery_requested' AND NOT EXISTS (
                        SELECT 1 FROM events d WHERE d.factory_id=r.factory_id AND d.task_id=r.task_id
                          AND d.type='task.delivered'
                      )
                ))"""
                clauses.append(archived if view == "archive" else f"NOT {archived}")
                values.append(utc_now())
            rows = connection.execute(
                f"SELECT * FROM tasks WHERE {' AND '.join(clauses)} ORDER BY created_at, id",
                values,
            ).fetchall()
            return [self._task_view(connection, row) for row in rows]

    def _task_view(self, connection: sqlite3.Connection, row: sqlite3.Row) -> dict[str, Any]:
        result = dict(row)
        result["labels"] = _load(result.pop("labels_json"))
        result["acceptance_criteria"] = _load(result.pop("acceptance_json"))
        result["repo_ids"] = [
            item[0]
            for item in connection.execute("SELECT repo_id FROM task_repos WHERE task_id = ? ORDER BY repo_id", (row["id"],))
        ]
        if row["state"] == "blocked":
            event = connection.execute(
                "SELECT data_json,id FROM events WHERE factory_id=? AND task_id=? AND type='task.blocked' ORDER BY id DESC LIMIT 1",
                (row["factory_id"], row["id"]),
            ).fetchone()
            plan = json.loads(event[0]) if event else {}
            result["blocker_plan"] = {"event_id": event["id"] if event else None,
                                      "owner": plan.get("owner") or row["assignee_id"] or "team-lead",
                                      "wake_task": plan.get("wake_task"), "follow_up_at": plan.get("follow_up_at")}
        result["depends_on"] = [
            item[0]
            for item in connection.execute("SELECT depends_on_id FROM task_dependencies WHERE task_id = ? ORDER BY depends_on_id", (row["id"],))
        ]
        return result

    def task_show(
        self,
        data: dict[str, Any],
        *,
        factory_id: str | None = None,
        **_: Any,
    ) -> dict[str, Any]:
        task_id = data.get("id")
        if not task_id:
            raise ServiceError("task id is required")
        with self.db.connect() as connection:
            factory = self._factory(connection, factory_id)
            row = connection.execute(
                "SELECT * FROM tasks WHERE factory_id = ? AND id = ?", (factory["id"], task_id)
            ).fetchone()
            if row is None:
                raise ServiceError(f"task not found: {task_id}")
            result = self._task_view(connection, row)
            if row["state"] == "done":
                message = delivery.receipt(connection, factory["id"], task_id)
                if message:
                    result["delivery_status"] = "delivered"
                    result["completion_message"] = dict(message)
                elif connection.execute(
                    "SELECT 1 FROM events WHERE factory_id=? AND task_id=? AND type='task.delivery_requested' LIMIT 1",
                    (factory["id"], task_id),
                ).fetchone():
                    result["delivery_status"] = "pending"
            for table in ("findings", "evidence"):
                result[table] = [dict(record) for record in connection.execute(
                    f"SELECT * FROM {table} WHERE factory_id=? AND task_id=? ORDER BY rowid", (factory["id"], task_id),
                )]
            return result

    def task_create(
        self,
        data: dict[str, Any],
        *,
        factory_id: str | None = None,
        actor: str = "user",
        **_: Any,
    ) -> dict[str, Any]:
        title = str(data.get("title", "")).strip()
        if not title:
            raise ServiceError("task title is required")
        acceptance = data.get("acceptance_criteria", [])
        labels = data.get("labels", [])
        repos = data.get("repo_ids", [])
        depends = data.get("depends_on", [])
        if not isinstance(acceptance, list) or not isinstance(labels, list):
            raise ServiceError("acceptance criteria and labels must be lists")
        if not all(isinstance(item, str) and item.strip() for item in acceptance):
            raise ServiceError("acceptance criteria must be non-empty strings")
        task_id = _id("task")
        now = utc_now()
        with self.db.transaction() as connection:
            factory = self._factory(connection, factory_id)
            initial_stage = connection.execute(
                "SELECT gates_json FROM pipeline_stages WHERE factory_id = ? AND name = 'new'",
                (factory["id"],),
            ).fetchone()
            if initial_stage and _load(initial_stage["gates_json"], {}).get("requires_acceptance") and not acceptance:
                raise ServiceError("new requires at least one acceptance criterion")
            parent_id = data.get("parent_id")
            if parent_id and connection.execute(
                "SELECT 1 FROM tasks WHERE factory_id = ? AND id = ?",
                (factory["id"], parent_id),
            ).fetchone() is None:
                raise ServiceError(f"parent task not found in factory: {parent_id}")
            connection.execute(
                """
                INSERT INTO tasks(
                    id, factory_id, title, body, labels_json, acceptance_json,
                    stage, state, parent_id, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, 'new', 'new', ?, ?, ?)
                """,
                (
                    task_id,
                    factory["id"],
                    title,
                    str(data.get("body", "")),
                    _dump(labels),
                    _dump(acceptance),
                    data.get("parent_id"),
                    now,
                    now,
                ),
            )
            for repo_id in repos:
                self._assert_factory_repo(connection, factory["id"], str(repo_id))
                connection.execute("INSERT INTO task_repos(task_id, repo_id) VALUES (?, ?)", (task_id, repo_id))
            for dependency in depends:
                parent = connection.execute(
                    "SELECT id FROM tasks WHERE factory_id = ? AND id = ?",
                    (factory["id"], dependency),
                ).fetchone()
                if parent is None:
                    raise ServiceError(f"dependency not found in factory: {dependency}")
                connection.execute(
                    "INSERT INTO task_dependencies(task_id, depends_on_id) VALUES (?, ?)",
                    (task_id, dependency),
                )
            self._event(connection, factory["id"], actor, "task.created", task_id=task_id, data={"title": title})
            row = connection.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
            return self._task_view(connection, row)

    def _assert_factory_repo(self, connection: sqlite3.Connection, factory_id: str, repo_id: str) -> None:
        if connection.execute(
            "SELECT 1 FROM factory_repos WHERE id = ? AND factory_id = ?", (repo_id, factory_id)
        ).fetchone() is None:
            raise ServiceError(f"repository does not belong to this factory: {repo_id}")

    def _bind_worker(self, connection: sqlite3.Connection, factory: str, member: str, role: str | None, task: str) -> bool:
        """Record a worker's task and report whether it consumed the final assignment slot."""
        if role not in WORKER_ROLES:
            return False
        if connection.execute(
            "SELECT 1 FROM events WHERE factory_id=? AND member_id=? AND type='task.assignment_released' LIMIT 1",
            (factory, member),
        ).fetchone():
            raise ServiceError("assignment was released; use a replacement worker")
        if connection.execute(
            "SELECT 1 FROM member_assignments WHERE member_id=? AND task_id=?", (member, task)
        ).fetchone():
            return False
        if connection.execute("SELECT 1 FROM member_assignments WHERE member_id=?", (member,)).fetchone():
            raise ServiceError("this worker is bound to another task; spawn a worker for this task")
        live_managed = connection.execute(
            """SELECT 1 FROM members m WHERE m.id=? AND m.status NOT IN ('failed','stopped')
               AND NOT EXISTS (SELECT 1 FROM events WHERE factory_id=m.factory_id AND member_id=m.id AND type='member.attached')""",
            (member,),
        ).fetchone()
        if live_managed and not assignment_slot_available(connection, factory):
            raise ServiceError("factory concurrency cap reached")
        connection.execute("INSERT INTO member_assignments(member_id,task_id) VALUES (?,?)", (member, task))
        return bool(live_managed) and not assignment_slot_available(connection, factory)

    def _check_gate_separation(self, connection: sqlite3.Connection, task: sqlite3.Row, member: str) -> None:
        other = {"review": "verify", "verify": "review"}.get(task["stage"])
        if other and (member == task["reviewer_id" if other == "review" else "verifier_id"] or connection.execute(
            """SELECT 1 FROM events WHERE factory_id=? AND task_id=? AND member_id=? AND type='task.transitioned'
               AND json_extract(data_json,'$.from')=? LIMIT 1""", (task["factory_id"], task["id"], member, other),
        ).fetchone()):
            raise ServiceError("review and verification must be performed by different members")

    def task_claim(
        self,
        data: dict[str, Any],
        *,
        factory_id: str | None = None,
        member_id: str | None = None,
        actor: str = "user",
        spawn_assignment: bool = False,
        assigned_by: str | None = None,
        reuse_assignment: bool = False,
        **_: Any,
    ) -> dict[str, Any]:
        task_id = data.get("id")
        target_member = data.get("member_id") or member_id
        if not task_id or not target_member:
            raise ServiceError("task id and member id are required")
        if member_id and member_id != target_member:
            assigned_by = member_id
        with self.db.transaction() as connection:
            factory = self._factory(connection, factory_id)
            member = connection.execute(
                """SELECT r.name AS role_name,r.stages_json,r.permissions_json,m.status,m.current_task_id FROM members m LEFT JOIN roles r ON r.id=m.role_id
                   WHERE m.id = ? AND m.factory_id = ?""",
                (target_member, factory["id"]),
            ).fetchone()
            if member is None:
                raise ServiceError(f"member not found in this factory: {target_member}")
            if member["role_name"] == "investigator":
                raise ServiceError("the investigator accepts health incidents, not board assignments")
            task = connection.execute(
                "SELECT * FROM tasks WHERE id = ? AND factory_id = ?",
                (task_id, factory["id"]),
            ).fetchone()
            if task is None:
                raise ServiceError(f"task not found: {task_id}")
            if self._open_task_question(connection, factory["id"], task_id):
                raise ServiceError("task has an open user question")
            if task["state"] not in {"ready", "in_progress"}:
                raise ServiceError("task must be ready or in progress before it can be claimed")
            if task["assignee_id"] and task["assignee_id"] != target_member:
                if not assigned_by or task["assignee_id"] != assigned_by or not connection.execute(
                    "SELECT 1 FROM members m JOIN roles r ON r.id=m.role_id WHERE m.id=? AND r.name='team-lead'",
                    (assigned_by,),
                ).fetchone():
                    raise ServiceError("task is already assigned to another member")
                connection.execute("UPDATE members SET current_task_id=NULL WHERE id=? AND current_task_id=?",
                                   (assigned_by, task_id))
            if task["stage"] == "implement" and task["implementer_id"] and task["implementer_id"] != target_member:
                raise ServiceError("task already has a different implementer")
            if task["stage"] == "implement":
                independent_stages = {
                    row["name"] for row in connection.execute(
                        "SELECT name, gates_json FROM pipeline_stages WHERE factory_id = ?", (factory["id"],)
                    )
                    if row["name"] in {"review", "verify"} or _load(row["gates_json"], {}).get("independent_member")
                }
                previous = connection.execute(
                    "SELECT data_json FROM events WHERE factory_id = ? AND task_id = ? AND member_id = ? AND type = 'task.transitioned'",
                    (factory["id"], task_id, target_member),
                )
                if target_member in (task["reviewer_id"], task["verifier_id"]) or any(
                    _load(row["data_json"], {}).get("from") in independent_stages for row in previous
                ):
                    raise ServiceError("implementer must be a different member from an independent reviewer")
            stage_gates = connection.execute(
                "SELECT gates_json FROM pipeline_stages WHERE factory_id=? AND name=?", (factory["id"], task["stage"]),
            ).fetchone()
            independent = task["stage"] in {"review", "verify"} or _load(stage_gates["gates_json"], {}).get("independent_member")
            if independent and target_member == task["implementer_id"]:
                raise ServiceError("review or verification must be performed by a member other than the implementer")
            self._check_gate_separation(connection, task, target_member)
            reworking = task["stage"] == "implement" and task["implementer_id"] == target_member
            if (member["role_name"] == "implementer" and not reworking
                    and "design" not in _load(task["labels_json"], []) and connection.execute(
                        "SELECT COUNT(*) FROM task_repos WHERE task_id=?", (task_id,)).fetchone()[0] > 1):
                raise ServiceError(
                    "an implementation task must name one repository; split it into one child task per "
                    "repository, or label a document-only task design"
                )
            if task["stage"] not in {"ready", "plan"} and not reworking and not _can_own_stage(member, task["stage"]):
                raise ServiceError(f"assignee role may not own stage: {task['stage']}")
            unfinished_dependency = connection.execute(
                """
                SELECT d.depends_on_id FROM task_dependencies d
                JOIN tasks dependency ON dependency.id = d.depends_on_id
                WHERE d.task_id = ? AND dependency.state <> 'done' LIMIT 1
                """,
                (task_id,),
            ).fetchone()
            if unfinished_dependency is not None:
                raise ServiceError(
                    f"task dependency is not done: {unfinished_dependency['depends_on_id']}"
                )
            filled_slot = self._bind_worker(connection, factory["id"], target_member, member["role_name"], task_id)
            if reuse_assignment and task["assignee_id"] == target_member and member["current_task_id"] == task_id:
                if member["status"] not in {"stopped", "failed"}:
                    return self._task_view(connection, task)
            connection.execute(
                """
                UPDATE tasks SET assignee_id = ?,
                    implementer_id = CASE WHEN stage = 'implement' THEN ? ELSE implementer_id END,
                    updated_at = ? WHERE id = ?
                """,
                (target_member, target_member, utc_now(), task_id),
            )
            connection.execute("UPDATE members SET current_task_id=? WHERE id=?", (task_id, target_member))
            claim_data = {"spawn_assignment": True} if spawn_assignment else {"assigned_by": assigned_by} if assigned_by else {}
            if filled_slot:
                claim_data["assignment_capacity_full"] = True
            self._event(
                connection,
                factory["id"],
                actor,
                "task.claimed",
                task_id=task_id,
                member_id=target_member,
                data=claim_data,
            )
            return self._task_view(connection, connection.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone())

    def task_update(
        self,
        data: dict[str, Any],
        *,
        factory_id: str | None = None,
        actor: str = "user",
        **_: Any,
    ) -> dict[str, Any]:
        task_id = data.get("id")
        patch = data.get("patch", {})
        if not task_id or not isinstance(patch, dict):
            raise ServiceError("task id and update object are required")
        fields = {
            "title": "title",
            "body": "body",
            "labels": "labels_json",
            "acceptance_criteria": "acceptance_json",
        }
        if not patch or any(key not in fields for key in patch):
            raise ServiceError(f"task update fields must be among: {', '.join(fields)}")
        values: list[Any] = []
        assignments: list[str] = []
        for key, value in patch.items():
            if key in {"labels", "acceptance_criteria"}:
                if not isinstance(value, list):
                    raise ServiceError(f"{key} must be a list")
                value = _dump(value)
            assignments.append(f"{fields[key]} = ?")
            values.append(value)
        assignments.append("updated_at = ?")
        values.append(utc_now())
        with self.db.transaction() as connection:
            factory = self._factory(connection, factory_id)
            row = connection.execute(
                "SELECT state FROM tasks WHERE id = ? AND factory_id = ?", (task_id, factory["id"])
            ).fetchone()
            if row is None:
                raise ServiceError(f"task not found: {task_id}")
            values.append(task_id)
            connection.execute(f"UPDATE tasks SET {', '.join(assignments)} WHERE id = ?", values)
            self._event(connection, factory["id"], actor, "task.updated", task_id=task_id, data=patch)
            if row["state"] == "done" and delivery.LABEL in patch.get("labels", []):
                self._request_delivery(connection, factory["id"], task_id, actor)
            return self._task_view(connection, connection.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone())

    def _request_delivery(self, connection: sqlite3.Connection, factory: str, task: str, actor: str) -> None:
        if not connection.execute(
            """SELECT 1 FROM events WHERE factory_id=? AND task_id=?
               AND type IN ('task.delivery_requested','task.delivered') LIMIT 1""", (factory, task),
        ).fetchone():
            self._event(connection, factory, actor, "task.delivery_requested", task_id=task)

    def _return_to_intake(
        self, connection: sqlite3.Connection, task: sqlite3.Row, state: str, actor: str,
        member_id: str | None, note: str,
    ) -> dict[str, Any]:
        task_id = task["id"]
        connection.execute(
            """UPDATE tasks SET stage='new', state=?, blocked_on=NULL, blocked_reason=NULL,
               assignee_id=NULL, updated_at=? WHERE id=?""", (state, utc_now(), task_id),
        )
        connection.execute("UPDATE members SET current_task_id=NULL WHERE current_task_id=?", (task_id,))
        self._event(connection, task["factory_id"], actor, "task.transitioned", task_id=task_id, member_id=member_id,
                    data={"from": task["stage"], "from_state": task["state"], "to": state, "note": note})
        return self._task_view(connection, connection.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone())

    def task_transition(
        self,
        data: dict[str, Any],
        *,
        factory_id: str | None = None,
        actor: str = "user",
        member_id: str | None = None,
        **_: Any,
    ) -> dict[str, Any]:
        task_id = data.get("id")
        target = data.get("to")
        actor_member = data.get("actor_member_id") or member_id
        if not task_id or not target:
            raise ServiceError("task id and target stage/state are required")
        with self.db.transaction() as connection:
            factory = self._factory(connection, factory_id)
            task = connection.execute(
                "SELECT * FROM tasks WHERE id = ? AND factory_id = ?", (task_id, factory["id"])
            ).fetchone()
            if task is None:
                raise ServiceError(f"task not found: {task_id}")
            if actor_member:
                actor_row = connection.execute(
                    "SELECT r.name FROM members m LEFT JOIN roles r ON r.id=m.role_id WHERE m.id=? AND m.factory_id=?",
                    (actor_member, factory["id"]),
                ).fetchone()
                if actor_row is None:
                    raise ServiceError("transition actor must be a member of this factory")
                if self._bind_worker(connection, factory["id"], actor_member, actor_row["name"], task_id):
                    self._event(connection, factory["id"], actor, "member.assignment_bound", task_id=task_id,
                                member_id=actor_member, data={"assignment_capacity_full": True})
            if target in {"blocked", "waiting_user"}:
                raise ServiceError("use task.block with the condition and reason for waiting")
            if target == "backlog" or task["state"] == "backlog":
                if task["state"] == "backlog" and target != "new":
                    raise ServiceError("backlog tasks can only return to new for intake")
                if task["state"] in {"done", "rejected"}:
                    raise ServiceError("only unfinished tasks may be deferred")
                note = data.get("note", "")
                if not isinstance(note, str) or (target == "backlog" and not note.strip()):
                    raise ServiceError("provide a note explaining why the work is deferred")
                if self._open_task_question(connection, factory["id"], task_id):
                    raise ServiceError("answer the remaining open user questions before deferring the task")
                return self._return_to_intake(connection, task, target, actor, actor_member, note.strip())
            pipeline = connection.execute(
                "SELECT name, position, gates_json FROM pipeline_stages WHERE factory_id = ? ORDER BY position",
                (factory["id"],),
            ).fetchall()
            positions = {row["name"]: row["position"] for row in pipeline}
            gates_by_stage = {row["name"]: _load(row["gates_json"], {}) for row in pipeline}
            note = str(data.get("note", ""))
            if target == "rejected":
                if self._open_task_question(connection, factory["id"], task_id):
                    raise ServiceError("task has an open user question")
                state = target
                stage = task["stage"]
            else:
                if target not in positions:
                    raise ServiceError(f"unknown pipeline stage: {target}")
                if task["state"] in {"blocked", "waiting_user", "done", "rejected"}:
                    raise ServiceError("task must be unblocked and active before transitioning")
                if self._open_task_question(connection, factory["id"], task_id):
                    raise ServiceError("task has an open user question")
                stage = target
                state = ("done" if target == "done" else "ready" if target == "ready"
                         else "new" if target == "new" else "in_progress")
                current_position = positions.get(task["stage"])
                target_position = positions[target]
                if current_position is None:
                    raise ServiceError(f"task stage is not in this factory's pipeline: {task['stage']}")
                returning = target_position < current_position
                current_gates = gates_by_stage[task["stage"]]
                independent = task["stage"] in {"review", "verify"} or current_gates.get("independent_member", False)
                if target_position > current_position + 1 or target_position == current_position:
                    skipped = [row["name"] for row in pipeline[current_position + 1:target_position]]
                    detail = f"; skipped stages: {', '.join(skipped)}" if skipped else ""
                    raise ServiceError(f"invalid transition: {task['stage']} -> {target}{detail}")
                if returning and not independent:
                    raise ServiceError(f"returning to {target} is only allowed from an independent review stage")
                if (target == "ready" or gates_by_stage[target].get("requires_acceptance")) and not _load(task["acceptance_json"], []):
                    raise ServiceError("ready requires at least one acceptance criterion")
                if task["stage"] == "implement" and not returning:
                    if not actor_member:
                        raise ServiceError("an implementing member must complete the implementation stage")
                    if actor_member != task["implementer_id"]:
                        raise ServiceError("only the implementer may complete the implementation stage")
                if independent:
                    if not actor_member:
                        raise ServiceError("an independent reviewer member is required to pass the gate")
                    if actor_member == task["implementer_id"]:
                        raise ServiceError("review or verification must be performed by a member other than the implementer")
                    self._check_gate_separation(connection, task, actor_member)
                    if returning and connection.execute(
                        "SELECT 1 FROM findings WHERE task_id = ? AND member_id = ? LIMIT 1",
                        (task_id, actor_member),
                    ).fetchone() is None:
                        raise ServiceError("returning a task requires a finding from the reviewer")
                policy = _load(factory["policy_json"], {})
                if data.get("requires_push") and not policy.get("integration", {}).get("allow_push", False):
                    raise ServiceError("factory policy does not allow push")
            reopen = target != "rejected" and positions[stage] < positions[task["stage"]]
            updates = {
                "stage": stage,
                "state": state,
                "updated_at": utc_now(),
                "reopen_count": task["reopen_count"] + (1 if reopen else 0),
            }
            if task["stage"] == "review" and not reopen and target != "rejected":
                updates["reviewer_id"] = actor_member
            if task["stage"] == "verify" and not reopen and target != "rejected":
                updates["verifier_id"] = actor_member
            owner = None
            if reopen and stage == "implement":
                owner = task["implementer_id"]
            elif not reopen and state != "rejected" and task["stage"] in {"ready", "plan"} and stage in {"plan", "implement"}:
                role = connection.execute(
                    "SELECT r.stages_json,r.permissions_json FROM members m JOIN roles r ON r.id=m.role_id WHERE m.id=?",
                    (task["assignee_id"],),
                ).fetchone()
                if role and _can_own_stage(role, "implement"):
                    owner = task["assignee_id"]
            updates["assignee_id"] = owner
            if task["assignee_id"] and task["assignee_id"] != owner:
                connection.execute("UPDATE members SET current_task_id=NULL WHERE id=? AND current_task_id=?",
                                   (task["assignee_id"], task_id))
            assignments = ", ".join(f"{key} = ?" for key in updates)
            connection.execute(
                f"UPDATE tasks SET {assignments} WHERE id = ?",
                (*updates.values(), task_id),
            )
            self._event(
                connection,
                factory["id"],
                actor,
                "task.transitioned",
                task_id=task_id,
                member_id=actor_member,
                data={"from": task["stage"], "to": stage if state == "in_progress" else state, "note": note},
            )
            if state == "done" and delivery.LABEL in _load(task["labels_json"], []):
                self._request_delivery(connection, factory["id"], task_id, actor)
            if stage == "implement" and state == "in_progress" and (owner := updates.get("assignee_id")):
                assigned = connection.execute(
                    """SELECT COALESCE(json_extract(data_json,'$.assigned_by'),actor) AS coordinator FROM events
                       WHERE task_id=? AND member_id=? AND type='task.claimed' ORDER BY id DESC LIMIT 1""",
                    (task_id, owner),
                ).fetchone()
                return self.task_claim({"id": task_id, "member_id": owner}, factory_id=factory["id"], actor=actor,
                                       assigned_by=assigned["coordinator"] if assigned else None)
            return self._task_view(connection, connection.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone())

    def task_block(
        self,
        data: dict[str, Any],
        *,
        factory_id: str | None = None,
        actor: str = "user",
        member_id: str | None = None,
        **_: Any,
    ) -> dict[str, Any]:
        task_id, blocked_on, reason = data.get("id"), data.get("on"), data.get("reason")
        if not task_id or blocked_on not in {"user", "task", "member", "external"} or not isinstance(reason, str) or not reason.strip():
            raise ServiceError("task id, block condition (user|task|member|external), and reason are required")
        options = _reply_options(data)
        if options and blocked_on != "user":
            raise ServiceError("reply options require a user blocker")
        needs = _hard_stop(data)
        if needs and blocked_on != "user":
            raise ServiceError("needs applies to a user blocker")
        with self.db.transaction() as connection:
            factory = self._factory(connection, factory_id)
            task = connection.execute(
                "SELECT * FROM tasks WHERE id = ? AND factory_id = ?", (task_id, factory["id"])
            ).fetchone()
            if task is None:
                raise ServiceError(f"task not found: {task_id}")
            if task["state"] in {"backlog", "done", "rejected"}:
                raise ServiceError("only active tasks may be blocked")
            if blocked_on == "user" and not needs and _proceeds(factory):
                notice = self._notice(connection, factory["id"], actor, member_id, task_id,
                                      data.get("summary", reason.strip()), reason.strip(), "", options)
                return {**self._task_view(connection, task), "notice": notice["id"], "proceed": notice["proceed"]}
            if task["state"] == "blocked" and blocked_on == "user":
                raise ServiceError("resolve the existing blocker before replacing it with a user hold")
            if blocked_on != "user" and self._open_task_question(connection, factory["id"], task_id):
                raise ServiceError("task has an open user question")
            plan = {}
            if data.get("owner") is not None:
                owner = data["owner"]
                if not isinstance(owner, str) or not connection.execute(
                    "SELECT 1 FROM members WHERE factory_id=? AND id=?", (factory["id"], owner),
                ).fetchone():
                    raise ServiceError("blocker owner must be a member id in this factory")
                plan["owner"] = owner
            if data.get("wake_task") is not None:
                dependency = data["wake_task"]
                if (blocked_on != "task" or not isinstance(dependency, str) or dependency == task_id or not connection.execute(
                    "SELECT 1 FROM tasks WHERE factory_id=? AND id=?", (factory["id"], dependency),
                ).fetchone()):
                    raise ServiceError("wake_task requires a task blocker and another task id in this factory")
                if connection.execute(
                    """WITH RECURSIVE needed(id) AS (VALUES (?) UNION
                       SELECT d.depends_on_id FROM needed n JOIN task_dependencies d ON d.task_id=n.id UNION
                       SELECT json_extract(b.data_json,'$.wake_task') FROM needed n JOIN tasks t ON t.id=n.id
                       JOIN events b ON b.id=(SELECT MAX(e.id) FROM events e WHERE e.factory_id=t.factory_id
                           AND e.task_id=t.id AND e.type='task.blocked')
                       WHERE t.state='blocked' AND t.blocked_on='task') SELECT 1 FROM needed WHERE id=? LIMIT 1""",
                    (dependency, task_id),
                ).fetchone():
                    raise ServiceError("wake_task would create a circular wait")
                plan["wake_task"] = dependency
            if data.get("follow_up_at") is not None:
                try:
                    due = datetime.fromisoformat(data["follow_up_at"])
                    if due.utcoffset() is None:
                        raise ValueError
                    plan["follow_up_at"] = due.astimezone(UTC).isoformat(timespec="milliseconds")
                except (TypeError, ValueError, OverflowError) as error:
                    raise ServiceError("follow_up_at must be an ISO 8601 timestamp with timezone") from error
            reason = reason.strip()
            details = {"on": blocked_on, "reason": reason, **plan}
            if task["state"] == "blocked" and task["blocked_on"] == blocked_on:
                latest = connection.execute(
                    "SELECT data_json FROM events WHERE factory_id=? AND task_id=? AND type='task.blocked' ORDER BY id DESC LIMIT 1",
                    (factory["id"], task_id),
                ).fetchone()
                if latest and json.loads(latest[0]) == details:
                    return self._task_view(connection, task)
            state = "waiting_user" if blocked_on == "user" else "blocked"
            connection.execute(
                "UPDATE tasks SET state = ?, blocked_on = ?, blocked_reason = ?, updated_at = ? WHERE id = ?",
                (state, blocked_on, reason, utc_now(), task_id),
            )
            if blocked_on == "user":
                inbox_id, msg_id = _id("ask"), _id("msg")
                connection.execute(
                    """
                    INSERT INTO inbox_items(id, factory_id, kind, summary, why, options_json, details_json, created_at)
                    VALUES (?, ?, 'user.ask', ?, ?, ?, ?, ?)
                    """,
                    (inbox_id, factory["id"], data.get("summary", reason), reason, _dump(options),
                     _dump({"task_id": task_id, "message_id": msg_id, **({"needs": needs} if needs else {})}), utc_now()),
                )
                connection.execute(
                    """
                    INSERT INTO messages(id, factory_id, from_member_id, to_user, task_id, body, created_at)
                    VALUES (?, ?, ?, 1, ?, ?, ?)
                    """,
                    (msg_id, factory["id"], member_id, task_id, reason, utc_now()),
                )
            self._event(
                connection,
                factory["id"],
                actor,
                "task.blocked",
                task_id=task_id,
                member_id=member_id,
                data=details,
            )
            return self._task_view(connection, connection.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone())

    def _policy_approves(self, connection: sqlite3.Connection, factory: sqlite3.Row, item_id: str) -> bool:
        """Under autonomy=proceed the factory grants its own routine request; the item stays as the record."""
        if not _proceeds(factory):
            return False
        if connection.execute(
            "UPDATE inbox_items SET status='approved', answer_json=?, resolved_at=? WHERE id=? AND status='open'",
            (_dump("Approved by the factory autonomy policy"), utc_now(), item_id),
        ).rowcount:
            self._event(connection, factory["id"], "policy", "inbox.approved",
                        data={"inbox_id": item_id, "autonomy": "proceed"})
        return connection.execute("SELECT status FROM inbox_items WHERE id=?", (item_id,)).fetchone()[0] == "approved"

    def _notice(
        self, connection: sqlite3.Connection, factory_id: str, actor: str, member_id: str | None,
        task_id: str | None, summary: str, why: str, time_needed: str, options: list[str],
    ) -> dict[str, Any]:
        """Tell the user what the member decided. Nothing waits: a notice is no question and holds no task."""
        item_id, default = _id("ask"), options[0] if options else None
        details = {"notice": True, **({"about": task_id} if task_id else {}), **({"default": default} if default else {})}
        connection.execute(
            """INSERT INTO inbox_items(id, factory_id, kind, summary, why, time_needed, options_json, details_json, created_at)
               VALUES (?, ?, 'user.ask', ?, ?, ?, ?, ?, ?)""",
            (item_id, factory_id, summary, why, time_needed, _dump(options), _dump(details), utc_now()),
        )
        self._event(connection, factory_id, actor, "user.ask.created", task_id=task_id, member_id=member_id,
                    data={"inbox_id": item_id, "notice": True})
        row = connection.execute("SELECT * FROM inbox_items WHERE id = ?", (item_id,)).fetchone()
        return {**dict(row), "options": options, "details": details, "answer": None, "notice": True,
                "proceed": PROCEED.format(default=f" with: {default}" if default else " on your own recommendation")}

    @staticmethod
    def _open_task_question(connection: sqlite3.Connection, factory_id: str, task_id: str) -> bool:
        return connection.execute(
            """SELECT 1 FROM inbox_items WHERE factory_id = ? AND kind = 'user.ask' AND status = 'open'
               AND json_extract(details_json, '$.task_id') = ? LIMIT 1""", (factory_id, task_id),
        ).fetchone() is not None

    def task_unblock(
        self,
        data: dict[str, Any],
        *,
        factory_id: str | None = None,
        actor: str = "user",
        **_: Any,
    ) -> dict[str, Any]:
        task_id = data.get("id")
        if not task_id:
            raise ServiceError("task id is required")
        with self.db.transaction() as connection:
            factory = self._factory(connection, factory_id)
            task = connection.execute(
                "SELECT * FROM tasks WHERE id = ? AND factory_id = ?", (task_id, factory["id"])
            ).fetchone()
            if task is None:
                raise ServiceError(f"task not found: {task_id}")
            if task["state"] not in {"blocked", "waiting_user"}:
                raise ServiceError("task is not blocked")
            if self._open_task_question(connection, factory["id"], task_id):
                raise ServiceError("task has an open user question")
            connection.execute(
                """
                UPDATE tasks SET state = CASE WHEN stage IN ('new','ready') THEN stage ELSE 'in_progress' END, blocked_on = NULL,
                    blocked_reason = NULL, updated_at = ? WHERE id = ?
                """,
                (utc_now(), task_id),
            )
            self._event(
                connection, factory["id"], actor, "task.unblocked",
                task_id=task_id, member_id=task["assignee_id"],
            )
            return self._task_view(connection, connection.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone())

    def member_list(
        self,
        data: dict[str, Any],
        *,
        factory_id: str | None = None,
        **_: Any,
    ) -> list[dict[str, Any]]:
        with self.db.connect() as connection:
            factory = self._factory(connection, factory_id)
            rows = connection.execute(
                """
                SELECT m.id, m.factory_id, m.handle, m.role_id, r.name AS role_name,
                    r.version AS role_version, m.model_id, m.harness_id, h.id AS harness_name,
                    m.session_ref, m.native_session_ref, m.status, m.current_task_id,
                    t.id AS assignment_task_id, t.title AS assignment_title,
                    m.spawned_by, m.created_at, m.updated_at
                FROM members m
                LEFT JOIN tasks t ON t.id=COALESCE(
                    (SELECT a.task_id FROM member_assignments a WHERE a.member_id=m.id AND a.task_id=m.current_task_id),
                    (SELECT a.task_id FROM member_assignments a WHERE a.member_id=m.id ORDER BY a.rowid DESC LIMIT 1))
                LEFT JOIN roles r ON r.id = m.role_id
                LEFT JOIN harnesses h ON h.id = m.harness_id
                WHERE m.factory_id = ? ORDER BY m.created_at, m.handle
                """,
                (factory["id"],),
            )
            return [dict(row) for row in rows]

    def member_show(self, data: dict[str, Any], *, factory_id: str | None = None, **_: Any) -> dict[str, Any]:
        member_id = data.get("id")
        if not member_id:
            raise ServiceError("member id is required")
        members = self.member_list({}, factory_id=factory_id)
        for member in members:
            if member["id"] == member_id or member["handle"] == member_id:
                return member
        raise ServiceError(f"member not found: {member_id}")

    def member_spawn(
        self,
        data: dict[str, Any],
        *,
        factory_id: str | None = None,
        actor: str = "user",
        member_id: str | None = None,
        automatic: bool = False,
        resume_member: str | None = None,
        **_: Any,
    ) -> dict[str, Any]:
        role_name = data.get("role")
        if role_name == "investigator" and not (automatic and actor == "monitor" and member_id is None):
            raise ServiceError("the investigator is scheduled by the health monitor")
        if not role_name:
            raise ServiceError("role name is required")
        with self.db.transaction() as connection:
            factory = self._factory(connection, factory_id)
            role = connection.execute(
                "SELECT * FROM roles WHERE factory_id = ? AND name = ? AND active = 1 ORDER BY version DESC LIMIT 1",
                (factory["id"], role_name),
            ).fetchone()
            if role is None:
                raise ServiceError(f"role not found: {role_name}")
            if role_name == "investigator" and role["source"] != "monitor":
                raise ServiceError("investigator role is not monitor-managed")
            if factory["status"] != "active":
                raise ServiceError(f"factory is {factory['status']}; resume it before spawning members")
            task_id = data.get("task")
            if task_id and not connection.execute(
                "SELECT 1 FROM tasks WHERE id=? AND factory_id=?", (task_id, factory["id"])
            ).fetchone():
                raise ServiceError(f"task not found: {task_id}")
            if task_id and role_name in WORKER_ROLES:
                existing = connection.execute(
                    """SELECT m.* FROM member_assignments a JOIN members m ON m.id=a.member_id
                       JOIN roles r ON r.id=m.role_id JOIN tasks t ON t.id=a.task_id
                       WHERE m.factory_id=? AND r.name=? AND a.task_id=? AND NOT EXISTS (
                           SELECT 1 FROM events e WHERE e.factory_id=m.factory_id AND e.member_id=m.id AND e.type='member.attached')
                       AND NOT EXISTS (SELECT 1 FROM events e WHERE e.factory_id=m.factory_id AND e.member_id=m.id
                           AND e.task_id=t.id AND e.type='task.assignment_released')
                       ORDER BY m.id IS t.assignee_id DESC, m.id IS t.implementer_id DESC,
                                m.id IS t.reviewer_id DESC, m.id IS t.verifier_id DESC, m.rowid LIMIT 1""",
                    (factory["id"], role_name, task_id),
                ).fetchone()
                if existing:
                    for key, column in (("harness", "harness_id"), ("model", "model_id"), ("handle", "handle")):
                        if data.get(key) and data[key] != existing[column]:
                            raise ServiceError(f"existing assignment has a different {key}")
                    if existing["status"] in {"stopped", "failed"}:
                        if not assignment_slot_available(connection, factory["id"]):
                            raise ServiceError("factory concurrency cap reached")
                        if not connection.execute(
                            """SELECT 1 FROM harnesses WHERE id=? AND installed=1 AND healthy=1
                               AND json_extract(supports_json,'$.native_resume_verified')=1""", (existing["harness_id"],),
                        ).fetchone():
                            raise ServiceError("assignment harness is unavailable or lacks verified native continuation")
                        if existing["model_id"]:
                            model = connection.execute("SELECT * FROM models WHERE id=?", (existing["model_id"],)).fetchone()
                            if model is None or model["harness_id"] != existing["harness_id"]:
                                raise ServiceError("the selected model does not belong to this harness")
                            decision = evaluate_model(_load(factory["policy_json"], {}), model["id"], model["cost_class"])
                            if decision.outcome != "allow":
                                raise ServiceError(decision.reason)
                            if automatic and model["cost_class"] == "metered":
                                raise ServiceError("automatic dispatch does not launch metered models")
                        if not existing["session_ref"] and connection.execute(
                            "SELECT 1 FROM events WHERE member_id=? AND type='member.launch_attempted' LIMIT 1",
                            (existing["id"],),
                        ).fetchone():
                            raise ServiceError("member launch outcome is ambiguous; session reference was not persisted")
                        if existing["status"] == "failed":
                            connection.execute("UPDATE members SET status='stopped',updated_at=? WHERE id=?",
                                               (utc_now(), existing["id"]))
                    self.task_claim({"id": task_id, "member_id": existing["id"]}, factory_id=factory["id"],
                                    actor=actor, assigned_by=member_id, reuse_assignment=True)
                    return self.member_show({"id": existing["id"]}, factory_id=factory["id"])
                capacity = assignment_slot_available(connection, factory["id"])
            else:
                capacity = member_slot_available(connection, factory["id"], role_name)
            if not capacity:
                raise ServiceError("factory concurrency cap reached")
            selected_model = connection.execute(
                "SELECT model_id FROM factory_models WHERE factory_id = ? AND role_name = ?",
                (factory["id"], role_name),
            ).fetchone()
            model_id = (
                data.get("model")
                or (selected_model["model_id"] if selected_model else None)
                or role["default_model"]
            )
            model = None
            if model_id:
                model = connection.execute(
                    "SELECT * FROM models WHERE id = ?", (model_id,)
                ).fetchone()
                if model is None:
                    raise ServiceError(f"model not found: {model_id}")
                policy = _load(factory["policy_json"], {})
                decision = evaluate_model(policy, model_id, model["cost_class"])
                if decision.outcome != "allow":
                    raise ServiceError(decision.reason)

            role_harness = connection.execute(
                "SELECT harness_id FROM factory_role_harness WHERE factory_id = ? AND role_name = ?",
                (factory["id"], role_name),
            ).fetchone()
            default_setting = connection.execute(
                "SELECT value_json FROM installation_settings WHERE key = 'default_harness'"
            ).fetchone()
            requested_harness = data.get("harness")
            harness_id = (
                requested_harness
                or (model["harness_id"] if model else None)
                or (role_harness["harness_id"] if role_harness else None)
                or (_load(default_setting["value_json"]) if default_setting else None)
            )
            if harness_id:
                harness = connection.execute(
                    """
                    SELECT * FROM harnesses
                    WHERE id = ? AND installed = 1 AND healthy = 1
                    """,
                    (harness_id,),
                ).fetchone()
                if harness is None:
                    raise ServiceError(f"harness is not installed and healthy: {harness_id}")
            else:
                harness = None
                for candidate in connection.execute(
                    """
                    SELECT * FROM harnesses
                    WHERE installed = 1 AND healthy = 1
                    ORDER BY priority, id
                    """
                ):
                    if _load(candidate["supports_json"], {}).get("native_resume_verified"):
                        harness = candidate
                        break
                if harness is None:
                    raise ServiceError(
                        "no installed healthy harness with verified native continuation; "
                        "run `xpedtr harness detect` and complete `xpedtr harness test`"
                    )
                harness_id = harness["id"]
            if not _load(harness["supports_json"], {}).get("native_resume_verified"):
                raise ServiceError(
                    f"harness does not have verified native session continuation: {harness_id}"
                )
            fallback = _load(harness["supports_json"], {}).get("fallback_model")
            if model is None and fallback:
                # Only this model passed the harness test; the harness's own default does not work here.
                model = connection.execute("SELECT * FROM models WHERE id = ?", (fallback,)).fetchone()
                model_id = fallback if model else None
                if model:
                    decision = evaluate_model(_load(factory["policy_json"], {}), model_id, model["cost_class"])
                    if decision.outcome != "allow":
                        raise ServiceError(decision.reason)
            if automatic and model and model["cost_class"] == "metered":
                raise ServiceError("automatic dispatch does not launch metered models")
            if model and model["harness_id"] != harness_id:
                raise ServiceError(
                    f"model {model_id} belongs to harness {model['harness_id']}, not {harness_id}"
                )
            if automatic and resume_member and role_name in {"team-lead", "investigator"}:
                resumed = connection.execute(
                    """UPDATE members SET status='starting', updated_at=? WHERE id=? AND factory_id=?
                       AND role_id=? AND harness_id=? AND model_id IS ? AND status IN ('failed','stopped')
                       AND session_ref <> '' RETURNING id""",
                    (utc_now(), resume_member, factory["id"], role["id"], harness_id, model_id),
                ).fetchone()
                if resumed:
                    self._event(connection, factory["id"], actor, "scheduler.lead_resuming" if role_name == "team-lead" else "health.investigator_resuming", member_id=resume_member)
                    return {"id": resume_member}
            handle = data.get("handle")
            if not handle:
                taken = {row["handle"] for row in connection.execute(
                    "SELECT handle FROM members WHERE factory_id = ?", (factory["id"],))}
                handle = next(candidate for candidate in (f"{role_name}-{secrets.randbelow(9000) + 1000}" for _ in range(1000))
                              if candidate not in taken)
            new_member_id = _id("mem")
            raw_token = secrets.token_urlsafe(32)
            token_hash = hashlib.sha256(raw_token.encode()).hexdigest()
            connection.execute(
                """
                INSERT INTO members(
                    id, factory_id, handle, role_id, model_id, harness_id, status,
                    current_task_id, spawned_by, token_hash, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, 'starting', ?, ?, ?, ?, ?)
                """,
                (
                    new_member_id,
                    factory["id"],
                    handle,
                    role["id"],
                    model_id,
                    harness_id,
                    task_id,
                    member_id,
                    token_hash,
                    utc_now(),
                    utc_now(),
                ),
            )
            connection.execute(
                """
                INSERT INTO runs(
                    id, factory_id, member_id, harness_id, model_id, role_version,
                    task_id, started_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (_id("run"), factory["id"], new_member_id, harness_id, model_id, f"{role_name}@{role['version']}", task_id, utc_now()),
            )
            if task_id:
                self.task_claim({"id": task_id, "member_id": new_member_id}, factory_id=factory["id"],
                                actor=actor, assigned_by=member_id, spawn_assignment=True)
            self._event(
                connection,
                factory["id"],
                actor,
                "member.spawn_requested",
                member_id=new_member_id,
                task_id=task_id,
                data={"handle": handle, "role": role_name, "harness": harness_id, "model": model_id},
            )
            result = self.member_show({"id": new_member_id}, factory_id=factory["id"])
            result["member_token"] = raw_token
            return result

    def factory_attach(
        self,
        data: dict[str, Any],
        *,
        factory_id: str | None = None,
        actor: str = "user",
        **_: Any,
    ) -> dict[str, Any]:
        role_name = str(data.get("role") or "supervisor").strip()
        if role_name == "investigator":
            raise ServiceError("the investigator is managed by installation settings")
        harness_id = data.get("harness")
        session_id = str(data.get("session_id") or "").strip()
        if not role_name or not session_id:
            raise ServiceError("role and native session id are required")
        if not harness_id:
            raise ServiceError("harness is required")
        handle = str(data.get("handle") or f"{role_name}-attached").strip()
        if not handle:
            raise ServiceError("member handle cannot be empty")

        with self.db.transaction() as connection:
            factory = self._factory(connection, factory_id)
            role = connection.execute(
                """
                SELECT * FROM roles
                WHERE factory_id = ? AND name = ? AND active = 1
                ORDER BY version DESC LIMIT 1
                """,
                (factory["id"], role_name),
            ).fetchone()
            if role is None:
                raise ServiceError(f"role not found: {role_name}")
            harness = connection.execute(
                """
                SELECT * FROM harnesses
                WHERE id = ? AND installed = 1 AND healthy = 1
                """,
                (harness_id,),
            ).fetchone()
            if harness is None:
                raise ServiceError(f"harness is not installed and healthy: {harness_id}")
            capabilities = _load(harness["supports_json"], {})
            if (
                not capabilities.get("native_resume")
                or not capabilities.get("native_resume_verified")
                or not harness["native_resume_template"]
            ):
                raise ServiceError(
                    f"harness does not have verified native session continuation: {harness_id}"
                )
            duplicate = connection.execute(
                """
                SELECT id FROM members
                WHERE harness_id = ? AND native_session_ref = ?
                """,
                (harness_id, session_id),
            ).fetchone()
            if duplicate is not None:
                raise ServiceError("native session is already attached to an Xpedtr member")

            member_id = _id("mem")
            raw_token = secrets.token_urlsafe(32)
            token_hash = hashlib.sha256(raw_token.encode()).hexdigest()
            now = utc_now()
            try:
                connection.execute(
                    """
                    INSERT INTO members(
                        id, factory_id, handle, role_id, harness_id, session_ref,
                        native_session_ref, status, token_hash, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, 'busy', ?, ?, ?)
                    """,
                    (
                        member_id,
                        factory["id"],
                        handle,
                        role["id"],
                        harness_id,
                        session_id,
                        session_id,
                        token_hash,
                        now,
                        now,
                    ),
                )
            except sqlite3.IntegrityError as error:
                raise ServiceError(f"member handle already exists: {handle}") from error
            connection.execute(
                """
                INSERT INTO runs(
                    id, factory_id, member_id, harness_id, role_version,
                    started_at, transcript_ref
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    _id("run"),
                    factory["id"],
                    member_id,
                    harness_id,
                    f"{role_name}@{role['version']}",
                    now,
                    session_id,
                ),
            )
            self._event(
                connection,
                factory["id"],
                actor,
                "member.attached",
                member_id=member_id,
                data={"handle": handle, "role": role_name, "harness": harness_id,
                      **({"cwd": str(data["cwd"])} if data.get("cwd") else {})},
            )
            row = connection.execute(
                """
                SELECT m.id, m.factory_id, m.handle, r.name AS role_name,
                    r.version AS role_version, m.harness_id, m.status,
                    m.session_ref, m.native_session_ref, m.created_at, m.updated_at
                FROM members m JOIN roles r ON r.id = m.role_id
                WHERE m.id = ?
                """,
                (member_id,),
            ).fetchone()
            result = dict(row)
            result["member_token"] = raw_token
            return result

    def member_stop(
        self,
        data: dict[str, Any],
        *,
        factory_id: str | None = None,
        actor: str = "user",
        **_: Any,
    ) -> dict[str, Any]:
        target = data.get("id")
        if not target:
            raise ServiceError("member id or handle is required")
        with self.db.transaction() as connection:
            factory = self._factory(connection, factory_id)
            member = connection.execute(
                "SELECT * FROM members WHERE factory_id = ? AND (id = ? OR handle = ?)",
                (factory["id"], target, target),
            ).fetchone()
            if member is None:
                raise ServiceError(f"member not found: {target}")
            connection.execute(
                "UPDATE members SET status = 'stopped', token_hash = NULL, updated_at = ? WHERE id = ?",
                (utc_now(), member["id"]),
            )
            connection.execute(
                "UPDATE runs SET ended_at = ?, exit_reason = 'stopped' WHERE member_id = ? AND ended_at IS NULL",
                (utc_now(), member["id"]),
            )
            self._event(connection, factory["id"], actor, "member.stopped", member_id=member["id"])
            return self.member_show({"id": member["id"]}, factory_id=factory["id"])

    def task_assignment_release(
        self,
        data: dict[str, Any],
        *,
        factory_id: str | None = None,
        actor: str = "user",
        member_id: str | None = None,
        **_: Any,
    ) -> dict[str, Any]:
        task_id = data.get("id")
        expected_member = data.get("expected_member")
        if not task_id or not expected_member:
            raise ServiceError("task id and expected member id are required")
        if not member_id:
            raise ServiceError("permission denied: task.assignment.release")

        with self.db.transaction() as connection:
            factory = self._factory(connection, factory_id)
            supervisor = connection.execute(
                """SELECT r.name AS role_name FROM members m JOIN roles r ON r.id=m.role_id
                   WHERE m.id=? AND m.factory_id=?""",
                (member_id, factory["id"]),
            ).fetchone()
            if supervisor is None or supervisor["role_name"] not in {"supervisor", "team-lead"}:
                raise ServiceError("permission denied: task.assignment.release")
            task = connection.execute(
                "SELECT * FROM tasks WHERE id=? AND factory_id=?",
                (task_id, factory["id"]),
            ).fetchone()
            if task is None:
                raise ServiceError(f"task not found: {task_id}")
            if task["state"] in {"backlog", "done", "rejected"}:
                raise ServiceError("assignment cannot be released for an inactive task")
            if task["assignee_id"] != expected_member:
                raise ServiceError("task assignment changed; expected member is no longer assigned")
            assigned = connection.execute(
                "SELECT 1 FROM member_assignments WHERE member_id=? AND task_id=?",
                (expected_member, task_id),
            ).fetchone()
            if assigned is None:
                raise ServiceError("expected member is not bound to this task")
            stale_member = connection.execute(
                """SELECT m.status,r.name AS role_name FROM members m JOIN roles r ON r.id=m.role_id
                   WHERE m.id=? AND m.factory_id=?""",
                (expected_member, factory["id"]),
            ).fetchone()
            if stale_member is None or stale_member["role_name"] not in WORKER_ROLES:
                raise ServiceError("expected member is not a worker in this factory")
            if stale_member["status"] not in {"failed", "stopped"}:
                raise ServiceError("only failed or stopped assignments can be released")

            stage_field = {
                "implement": "implementer_id",
                "review": "reviewer_id",
                "verify": "verifier_id",
            }.get(task["stage"])
            if stage_field and task[stage_field] not in {None, expected_member}:
                raise ServiceError("task stage owner changed; expected member is no longer assigned")

            has_dependency = connection.execute(
                """SELECT 1 FROM task_dependencies d JOIN tasks dependency ON dependency.id=d.depends_on_id
                   WHERE d.task_id=? AND dependency.state<>'done' LIMIT 1""",
                (task_id,),
            ).fetchone() is not None
            wait = data.get("clear_member_wait")
            unblock = wait is not None
            if unblock and not (
                type(wait) is int and task["state"] == "blocked" and task["blocked_on"] == "member"
                and connection.execute(
                    "SELECT MAX(id) FROM events WHERE factory_id=? AND task_id=? AND type='task.blocked'",
                    (factory["id"], task_id),
                ).fetchone()[0] == wait
                and not has_dependency and not self._open_task_question(connection, factory["id"], task_id)
            ):
                raise ServiceError("the expected member wait cannot be cleared")
            changes = ["assignee_id=NULL", "updated_at=?"]
            values: list[Any] = [utc_now()]
            if stage_field and task[stage_field] == expected_member:
                changes.append(f"{stage_field}=NULL")
            if unblock:
                changes.extend(
                    [
                        "state=CASE WHEN stage IN ('new','ready') THEN stage ELSE 'in_progress' END",
                        "blocked_on=NULL",
                        "blocked_reason=NULL",
                    ]
                )
            connection.execute(
                f"UPDATE tasks SET {', '.join(changes)} WHERE id=? AND factory_id=? AND assignee_id=?",
                (*values, task_id, factory["id"], expected_member),
            )
            connection.execute(
                "UPDATE members SET current_task_id=NULL WHERE id=? AND current_task_id=?",
                (expected_member, task_id),
            )
            if unblock:
                self._event(
                    connection,
                    factory["id"],
                    actor,
                    "task.unblocked",
                    task_id=task_id,
                    member_id=expected_member,
                    data={"assignment_released": expected_member},
                )
            self._event(
                connection,
                factory["id"],
                actor,
                "task.assignment_released",
                task_id=task_id,
                member_id=expected_member,
                data={"expected_member": expected_member, "unblocked": unblock},
            )
            released = connection.execute(
                "SELECT * FROM tasks WHERE id=? AND factory_id=?",
                (task_id, factory["id"]),
            ).fetchone()
            return self._task_view(connection, released)

    def _released_implementation(
        self, connection: sqlite3.Connection, factory_id: str, task_id: Any, child_id: Any, expected_member: Any,
    ) -> int:
        """Check that a finished child can stand in for a released implementer; return the release event."""
        task = connection.execute(
            "SELECT * FROM tasks WHERE id=? AND factory_id=?", (task_id, factory_id)
        ).fetchone()
        if task is None:
            raise ServiceError(f"task not found: {task_id}")
        if task["stage"] != "implement" or task["state"] != "in_progress":
            raise ServiceError("task must be unblocked and in progress in the implement stage")
        if self._open_task_question(connection, factory_id, task_id):
            raise ServiceError("task has an open user question")
        if task["assignee_id"] or task["implementer_id"]:
            raise ServiceError("task has an owner; only a released implementation can be completed from a child")
        entered = connection.execute(
            """SELECT COALESCE(MAX(id), 0) FROM events WHERE factory_id=? AND task_id=? AND type='task.transitioned'
               AND json_extract(data_json,'$.to')='implement'""", (factory_id, task_id),
        ).fetchone()[0]
        released = connection.execute(
            """SELECT id, member_id FROM events WHERE factory_id=? AND task_id=? AND type='task.assignment_released'
               AND id > ? AND id > COALESCE((SELECT MAX(id) FROM events WHERE factory_id=? AND task_id=?
                                             AND type='task.claimed'), 0)
               ORDER BY id DESC LIMIT 1""",
            (factory_id, task_id, entered, factory_id, task_id),
        ).fetchone()
        if released is None or released["member_id"] != expected_member:
            raise ServiceError("task assignment changed; expected member is not the last released implementer")
        child = connection.execute(
            "SELECT * FROM tasks WHERE id=? AND factory_id=? AND parent_id=?", (child_id, factory_id, task_id)
        ).fetchone()
        if child is None:
            raise ServiceError(f"child task not found for this task: {child_id}")
        owners = (child["implementer_id"], child["reviewer_id"], child["verifier_id"])
        if not connection.execute(
            "SELECT 1 FROM pipeline_stages WHERE factory_id=? AND name='verify'", (factory_id,)
        ).fetchone():
            owners = owners[:2]  # a pipeline with one independent check has no verifier
        if child["state"] != "done" or None in owners or len(set(owners)) != len(owners):
            raise ServiceError("child task must be done with distinct implementer, reviewer and verifier")
        finished = connection.execute(
            """SELECT COALESCE(MAX(id), 0) FROM events WHERE factory_id=? AND task_id=? AND type='task.transitioned'
               AND json_extract(data_json,'$.to')='done'""", (factory_id, child_id),
        ).fetchone()[0]
        if finished <= entered:
            raise ServiceError("child task was finished before this task last entered the implement stage")
        if connection.execute(
            """SELECT 1 FROM task_dependencies d JOIN tasks dependency ON dependency.id=d.depends_on_id
               WHERE d.task_id=? AND dependency.state<>'done' LIMIT 1""", (task_id,),
        ).fetchone():
            raise ServiceError("task dependency is not done")
        following = connection.execute(
            """SELECT next_stage.name FROM pipeline_stages current_stage JOIN pipeline_stages next_stage
                 ON next_stage.factory_id=current_stage.factory_id AND next_stage.position=current_stage.position+1
               WHERE current_stage.factory_id=? AND current_stage.name='implement'""", (factory_id,),
        ).fetchone()
        if following is None or following["name"] != "review":
            raise ServiceError("the review stage does not directly follow implement in this pipeline")
        return released["id"]

    def task_implementation_complete(
        self,
        data: dict[str, Any],
        *,
        factory_id: str | None = None,
        actor: str = "user",
        member_id: str | None = None,
        **_: Any,
    ) -> dict[str, Any]:
        """Hand a released task's implementation, delivered by a finished child, to the task's own next stage.

        Without an approval this only files a request in the operator's Inbox. The task moves only when the
        operator has approved that request for this task, child and release.
        """
        task_id, child_id, expected_member, reason = (data.get(key) for key in ("id", "child", "expected_member", "reason"))
        approval = data.get("approval")
        if not task_id or not child_id or not expected_member or not isinstance(reason, str) or not reason.strip():
            raise ServiceError("task id, child task id, expected released member id and reason are required")
        if not member_id:
            raise ServiceError("permission denied: task.implementation.complete")
        with self.db.transaction() as connection:
            factory = self._factory(connection, factory_id)
            supervisor = connection.execute(
                """SELECT r.name AS role_name FROM members m JOIN roles r ON r.id=m.role_id
                   WHERE m.id=? AND m.factory_id=?""",
                (member_id, factory["id"]),
            ).fetchone()
            if supervisor is None or supervisor["role_name"] not in {"supervisor", "team-lead"}:
                raise ServiceError("permission denied: task.implementation.complete")
            item, following = None, "review"
            if approval is not None:
                item = connection.execute(
                    "SELECT status, details_json FROM inbox_items WHERE id=? AND factory_id=? AND kind='approval'",
                    (approval, factory["id"]),
                ).fetchone() if isinstance(approval, str) else None
                if item is None or _load(item["details_json"], {}).get("type") != "task.implementation_complete":
                    raise ServiceError(f"approval not found: {approval}")
                if _load(item["details_json"], {}).get("used_event"):
                    raise ServiceError("approval was already used")
            release = self._released_implementation(connection, factory["id"], task_id, child_id, expected_member)
            request = {"type": "task.implementation_complete", "card": task_id, "child": child_id,
                       "released_member": expected_member, "release_event": release}
            if approval is None:
                for row in connection.execute(
                    "SELECT id, details_json FROM inbox_items WHERE factory_id=? AND kind='approval' AND status='open'",
                    (factory["id"],),
                ):
                    details = _load(row["details_json"], {})
                    if all(details.get(key) == value for key, value in request.items()):
                        approval = row["id"]
                        break
            if approval is not None and item is None:
                if not self._policy_approves(connection, factory, approval):
                    return {"status": "approval_required", "approval": approval}
                item = connection.execute("SELECT status, details_json FROM inbox_items WHERE id=?", (approval,)).fetchone()
            if approval is None:
                item_id = _id("approval")
                connection.execute(
                    """INSERT INTO inbox_items(id, factory_id, kind, summary, why, details_json, created_at)
                       VALUES (?, ?, 'approval', ?, ?, ?, ?)""",
                    (item_id, factory["id"], f"Advance released card {task_id} from implement to {following}",
                     f"No implementer owns this card after {expected_member} was released. The supervisor asks to hand it to "
                     f"{following} on the strength of finished child {child_id}. The card's own {following} and later gates "
                     f"still apply. Reason: {reason.strip()}",
                     _dump({**request, "requested_by": member_id}), utc_now()),
                )
                self._event(connection, factory["id"], actor, "task.implementation_completion_requested",
                            task_id=task_id, data={"inbox_id": item_id, "child": child_id, "released_member": expected_member})
                if not self._policy_approves(connection, factory, item_id):
                    return {"status": "approval_required", "approval": item_id}
                approval = item_id
                item = connection.execute("SELECT status, details_json FROM inbox_items WHERE id=?", (approval,)).fetchone()
            details = _load(item["details_json"], {})
            if details.get("card") != task_id:
                raise ServiceError("approval is for a different card")
            if any(details.get(key) != value for key, value in request.items()):
                raise ServiceError("approval is stale; it does not match this child and release")
            if item["status"] != "approved" and not (
                item["status"] == "open" and self._policy_approves(connection, factory, approval)
            ):
                raise ServiceError("the operator has not approved this request")
            connection.execute(
                """UPDATE tasks SET stage=?, updated_at=? WHERE id=? AND stage='implement' AND state='in_progress'
                   AND assignee_id IS NULL AND implementer_id IS NULL""",
                (following, utc_now(), task_id),
            )
            self._event(
                connection, factory["id"], actor, "task.transitioned", task_id=task_id,
                data={"from": "implement", "to": following, "note": reason.strip(),
                      "implementation_from_child": child_id, "released_member": expected_member, "approval": approval},
            )
            connection.execute(
                """UPDATE inbox_items SET details_json=json_set(details_json,'$.used_event',
                       (SELECT MAX(id) FROM events WHERE factory_id=? AND task_id=? AND type='task.transitioned')) WHERE id=?""",
                (factory["id"], task_id, approval),
            )
            return self._task_view(connection, connection.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone())

    def _member_cwd(self, member: dict[str, Any]) -> str | None:
        """Directory the native session was started in; native resume only finds it from there."""
        if member.get("role_name") == "investigator":
            return str(self.db.path.parent / "investigator-worktrees" / member["id"] / "xpedtr")
        with self.db.connect() as connection:
            root = connection.execute(
                """SELECT f.worktree_root, m.session_cwd FROM factories f
                   JOIN members m ON m.factory_id=f.id WHERE m.id=?""", (member["id"],)
            ).fetchone()
            attached = connection.execute(
                "SELECT data_json FROM events WHERE member_id = ? AND type = 'member.attached' ORDER BY id DESC LIMIT 1",
                (member["id"],),
            ).fetchone()
        if attached and _load(attached["data_json"], {}).get("cwd"):
            return _load(attached["data_json"])["cwd"]
        if root and root["session_cwd"]:
            return root["session_cwd"]
        base = Path(root["worktree_root"]).expanduser() / member["id"] if root else None
        if base is not None and member.get("role_name") == "supervisor":
            cwd = legacy_worktree_cwd(base)
            return str(cwd) if cwd is not None else None
        if base is not None and base.is_dir():
            children = [child for child in base.iterdir() if child.is_dir() and not child.name.startswith(".")]
            return str(children[0] if len(children) == 1 else base)
        return None

    def member_open(self, data: dict[str, Any], *, factory_id: str | None = None, **_: Any) -> dict[str, Any]:
        member = self.member_show(data, factory_id=factory_id)
        if not member["native_session_ref"]:
            raise ServiceError("native harness session has not been verified for this member")
        with self.db.connect() as connection:
            harness = connection.execute("SELECT * FROM harnesses WHERE id = ?", (member["harness_id"],)).fetchone()
        if harness is None or not harness["native_resume_template"]:
            raise ServiceError("harness has no native resume command configured")
        capabilities = _load(harness["supports_json"], {})
        if not capabilities.get("native_resume_verified"):
            raise ServiceError("native harness continuation has not been verified")
        command = harness["native_resume_template"].replace(
            "{session_id}", shlex.quote(member["native_session_ref"])
        )
        return {
            "member_id": member["id"], "harness": member["harness_id"], "command": command,
            "kind": harness["kind"], "session_id": member["native_session_ref"], "cwd": self._member_cwd(member),
            "factory_id": member["factory_id"],
        }

    def issue_terminal_token(self, member_id: str, token: str) -> bool:
        """A second credential for a user-driven terminal session of a live member. Replaces earlier ones."""
        with self.db.transaction() as connection:
            member = connection.execute("SELECT status FROM members WHERE id = ?", (member_id,)).fetchone()
            if member is None or member["status"] not in ("starting", "idle", "busy", "blocked"):
                return False
            connection.execute("DELETE FROM member_session_tokens WHERE member_id = ?", (member_id,))
            connection.execute(
                "INSERT INTO member_session_tokens(token_hash, member_id, created_at) VALUES (?, ?, ?)",
                (hashlib.sha256(token.encode()).hexdigest(), member_id, utc_now()),
            )
            return True

    def member_launch(self, data: dict[str, Any], *, factory_id: str | None = None, **_: Any) -> dict[str, Any]:
        """Open the member's native session in the harness's desktop app if there is one, else say to use the terminal."""
        target = self.member_open(data, factory_id=factory_id)
        mode = data.get("mode", "auto")
        if mode not in ("auto", "desktop", "terminal"):
            raise ServiceError("mode must be auto, desktop or terminal")
        result = {**target, "mode": "terminal", "app": None}
        if mode != "terminal":
            opened = open_in_desktop_app(target["kind"], target["session_id"], target["harness"])
            if opened:
                result.update(mode="desktop", app=opened)
            elif mode == "desktop":
                raise ServiceError("no desktop app is available for this harness; use the terminal")
        return result

    def conversation_list(self, data: dict[str, Any], *, factory_id: str | None = None, **_: Any) -> dict[str, Any]:
        with self.db.connect() as connection:
            return conversations(connection, self._factory(connection, factory_id)["id"], data)

    def conversation_send(self, data: dict[str, Any], *, factory_id: str | None = None, **_: Any) -> dict[str, Any]:
        thread = data.get("thread_id")
        body = data.get("body")
        if not isinstance(thread, str) or not isinstance(body, str) or not body.strip():
            raise ServiceError("conversation and message body are required")
        with self.db.transaction() as connection:
            factory = self._factory(connection, factory_id)
            target = direct_recipients(connection, factory["id"]).get(thread)
            if not target:
                raise ServiceError("conversation is no longer writable")
            return self.message_send({"to": target, "body": body}, factory_id=factory["id"], direct_chat=True)

    def message_list(
        self,
        data: dict[str, Any],
        *,
        factory_id: str | None = None,
        **_: Any,
    ) -> list[dict[str, Any]]:
        with self.db.connect() as connection:
            factory = self._factory(connection, factory_id)
            rows = connection.execute(
                """
                SELECT m.*, sender.handle AS from_handle, recipient.handle AS to_handle
                FROM messages m
                LEFT JOIN members sender ON sender.id = m.from_member_id
                LEFT JOIN members recipient ON recipient.id = m.to_member_id
                WHERE m.factory_id = ? ORDER BY m.created_at DESC LIMIT ?
                """,
                (factory["id"], int(data.get("limit", 100))),
            )
            return [{**dict(row), "to_user": bool(row["to_user"])} for row in rows]

    def message_send(
        self,
        data: dict[str, Any],
        *,
        factory_id: str | None = None,
        actor: str = "user",
        member_id: str | None = None,
        direct_chat: bool = False,
        **_: Any,
    ) -> dict[str, Any]:
        recipient = data.get("to")
        body = str(data.get("body", "")).strip()
        if not recipient or not body:
            raise ServiceError("message recipient and body are required")
        with self.db.transaction() as connection:
            factory = self._factory(connection, factory_id)
            to_member = None
            to_user = recipient == "user"
            reply = data.get("in_reply_to")
            if reply is not None and not (
                isinstance(reply, str) and member_id and to_user
                and can_reply_to_chat(connection, factory["id"], member_id, reply)
            ):
                raise ServiceError("no pending operator chat message to reply to")
            completion = data.get("completion", False)
            if not isinstance(completion, bool):
                raise ServiceError("completion must be a boolean")
            if completion:
                if not to_user or reply is not None or not data.get("task_id"):
                    raise ServiceError("completion requires a task-linked message to user, not a chat reply")
                if not connection.execute(
                    """SELECT 1 FROM members m JOIN roles r ON r.id=m.role_id, json_each(r.permissions_json) p
                       WHERE m.factory_id=? AND m.id=? AND p.value IN ('user.ask','user.*')""", (factory["id"], member_id),
                ).fetchone():
                    raise ServiceError("only a member that may contact the user may deliver a completed result")
            if not to_user:
                to_member = connection.execute(
                    """SELECT m.id,m.status,r.name AS role_name,r.source AS role_source FROM members m LEFT JOIN roles r ON r.id=m.role_id
                       WHERE m.factory_id=? AND (m.id=? OR m.handle=?)""",
                    (factory["id"], recipient, recipient),
                ).fetchone()
                if to_member is None:
                    raise ServiceError(f"member not found: {recipient}")
                if to_member["role_name"] == "investigator" and to_member["role_source"] == "monitor":
                    raise ServiceError("the investigator accepts health incidents, not direct messages")
            task_id = data.get("task_id")
            if task_id:
                task = connection.execute(
                    "SELECT state FROM tasks WHERE id = ? AND factory_id = ?", (task_id, factory["id"])
                ).fetchone()
                if task is None:
                    raise ServiceError(f"task not found: {task_id}")
                if completion:
                    if task["state"] != "done":
                        raise ServiceError("result delivery requires a Done task")
                    previous = delivery.receipt(connection, factory["id"], task_id)
                    if previous is not None:
                        return dict(previous)
                if to_user and reply is None and task["state"] == "backlog":
                    raise ServiceError("only active tasks may have a user question")
            msg_id = _id("msg")
            now = utc_now()
            delivered = now if to_user else None
            connection.execute(
                """
                INSERT INTO messages(
                    id, factory_id, from_member_id, to_member_id, to_user,
                    task_id, body, created_at, delivered_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (msg_id, factory["id"], member_id, to_member["id"] if to_member else None, int(to_user), task_id, body, now, delivered),
            )
            if completion:
                self._event(connection, factory["id"], actor, "task.delivered", task_id=task_id,
                            member_id=member_id, data={"message_id": msg_id})
            elif to_user and reply is None:
                connection.execute(
                    """
                    INSERT INTO inbox_items(id, factory_id, kind, summary, details_json, created_at)
                    VALUES (?, ?, 'user.ask', ?, ?, ?)
                    """,
                    (_id("ask"), factory["id"], data.get("summary", body[:120]),
                     _dump({"message_id": msg_id, **({"notice": True} if _proceeds(factory) else {})}), now),
                )
            self._event(
                connection,
                factory["id"],
                actor,
                "message.sent",
                task_id=task_id,
                member_id=member_id or (to_member["id"] if to_member else None),
                data={"message_id": msg_id, "to": recipient, "delivered": delivered is not None,
                      **({"direct_chat": True} if direct_chat else {}), **({"in_reply_to": reply} if reply else {})},
            )
            return _dict(connection.execute("SELECT * FROM messages WHERE id = ?", (msg_id,)).fetchone())

    def message_ack(
        self,
        data: dict[str, Any],
        *,
        factory_id: str | None = None,
        actor: str = "user",
        member_id: str | None = None,
        **_: Any,
    ) -> dict[str, Any]:
        message_id = data.get("id")
        if not message_id:
            raise ServiceError("message id is required")
        with self.db.transaction() as connection:
            factory = self._factory(connection, factory_id)
            row = connection.execute(
                "SELECT * FROM messages WHERE id = ? AND factory_id = ?", (message_id, factory["id"])
            ).fetchone()
            if row is None:
                raise ServiceError(f"message not found: {message_id}")
            if member_id and row["to_member_id"] != member_id:
                raise ServiceError("member can only acknowledge messages addressed to them")
            connection.execute(
                "UPDATE messages SET acknowledged_at = COALESCE(acknowledged_at, ?) WHERE id = ?",
                (utc_now(), message_id),
            )
            if member_id and connection.execute(
                "UPDATE messages SET delivered_at=acknowledged_at WHERE id=? AND delivered_at IS NULL", (message_id,)
            ).rowcount:
                self._event(connection, factory["id"], actor, "message.delivered", member_id=member_id,
                            data={"message_id": message_id, "confirmed_by": "recipient"})
            self._event(connection, factory["id"], actor, "message.acknowledged", member_id=member_id, data={"message_id": message_id})
            return _dict(connection.execute("SELECT * FROM messages WHERE id = ?", (message_id,)).fetchone())

    def message_receipt(
        self,
        data: dict[str, Any],
        *,
        factory_id: str | None = None,
        actor: str = "user",
        member_id: str | None = None,
        **_: Any,
    ) -> dict[str, Any]:
        """Original messages bound to a task or its children, for that task's current assignee.

        Without an approval this only files a request in the operator's Inbox. Receipts are returned
        only once the operator approved this exact assignee, task and message list. A read changes nothing.
        """
        denied = ServiceError("permission denied: message.receipt")
        task_id, sources, approval = data.get("task_id"), data.get("messages"), data.get("approval")
        if not member_id:
            raise denied
        if (
            not isinstance(task_id, str) or not task_id or not isinstance(sources, list) or not 0 < len(sources) <= 20
            or any(not isinstance(item, dict) or set(item) != {"task", "id"}
                   or not all(isinstance(value, str) and value for value in item.values()) for item in sources)
        ):
            raise ServiceError("task and one to twenty messages, each with its source task and id, are required")
        pairs = sorted({(item["task"], item["id"]) for item in sources})
        if len(pairs) != len(sources):
            raise ServiceError("each message may be named once")
        with self.db.transaction() as connection:
            factory = self._factory(connection, factory_id)
            if connection.execute(
                """SELECT 1 FROM tasks t JOIN members m ON m.id=t.assignee_id AND m.factory_id=t.factory_id
                   WHERE t.id=? AND t.factory_id=? AND t.assignee_id=? AND t.state NOT IN ('done','rejected')
                     AND m.status IN ('starting','idle','busy','blocked')""",
                (task_id, factory["id"], member_id),
            ).fetchone() is None:
                raise denied
            receipts = []
            for source, message_id in pairs:
                # The append-only send event must confirm the sender and the task the row names.
                rows = connection.execute(
                    """SELECT m.id, m.task_id, m.body, m.created_at, m.delivered_at, m.acknowledged_at,
                              s.id AS from_id, s.handle AS from_handle, sr.name AS from_role,
                              r.id AS to_id, r.handle AS to_handle, rr.name AS to_role,
                              e.id AS event_id, e.ts AS event_ts
                       FROM messages m
                       JOIN tasks t ON t.id=m.task_id AND t.factory_id=m.factory_id
                       JOIN members s ON s.id=m.from_member_id AND s.factory_id=m.factory_id
                       JOIN members r ON r.id=m.to_member_id AND r.factory_id=m.factory_id
                       LEFT JOIN roles sr ON sr.id=s.role_id
                       LEFT JOIN roles rr ON rr.id=r.role_id
                       JOIN events e ON e.factory_id=m.factory_id AND e.type='message.sent' AND e.task_id=m.task_id
                            AND e.actor=m.from_member_id AND json_extract(e.data_json,'$.message_id')=m.id
                       WHERE m.id=? AND m.factory_id=? AND m.task_id=? AND m.to_user=0 AND (t.id=? OR t.parent_id=?)""",
                    (message_id, factory["id"], source, task_id, task_id),
                ).fetchall()
                if len(rows) != 1:
                    raise ServiceError(f"receipt not available: {message_id}")
                row = rows[0]
                receipts.append({
                    "id": row["id"], "task_id": row["task_id"], "body": row["body"],
                    "from": {"member_id": row["from_id"], "handle": row["from_handle"], "role": row["from_role"]},
                    "to": {"member_id": row["to_id"], "handle": row["to_handle"], "role": row["to_role"]},
                    "created_at": row["created_at"], "delivered_at": row["delivered_at"],
                    "acknowledged_at": row["acknowledged_at"],
                    "provenance": {"event_id": row["event_id"], "type": "message.sent", "ts": row["event_ts"],
                                   "actor": row["from_id"]},
                })
            request = {"type": "message.receipt", "task": task_id, "member": member_id,
                       "messages": [list(pair) for pair in pairs]}
            if approval is None:
                for item in connection.execute(
                    """SELECT id, status, details_json FROM inbox_items
                       WHERE factory_id=? AND kind='approval' AND status IN ('open','approved')""",
                    (factory["id"],),
                ):
                    if _load(item["details_json"], {}) == request:
                        if self._policy_approves(connection, factory, item["id"]):
                            return {"task": task_id, "approval": item["id"], "receipts": receipts}
                        return {"status": "approved" if item["status"] == "approved" else "approval_required",
                                "approval": item["id"]}
                item_id = _id("approval")
                listed = ", ".join(f"{message_id} on {source}" for source, message_id in pairs)
                connection.execute(
                    """INSERT INTO inbox_items(id, factory_id, kind, summary, why, details_json, created_at)
                       VALUES (?, ?, 'approval', ?, ?, ?, ?)""",
                    (item_id, factory["id"], f"Let the assignee of {task_id} read {len(pairs)} original message(s)",
                     f"Member {member_id}, the current assignee of {task_id}, asks to read these original messages "
                     f"bound to that card or its children: {listed}. Approval lets only this member read only these "
                     "messages while it remains the assignee of the unfinished card. Nothing is acknowledged or changed.",
                     _dump(request), utc_now()),
                )
                self._event(connection, factory["id"], actor, "message.receipt_requested", task_id=task_id,
                            member_id=member_id, data={"inbox_id": item_id, "messages": request["messages"]})
                if self._policy_approves(connection, factory, item_id):
                    return {"task": task_id, "approval": item_id, "receipts": receipts}
                return {"status": "approval_required", "approval": item_id}
            item = connection.execute(
                "SELECT status, details_json FROM inbox_items WHERE id=? AND factory_id=? AND kind='approval'",
                (approval, factory["id"]),
            ).fetchone() if isinstance(approval, str) else None
            if item is None or _load(item["details_json"], {}).get("type") != "message.receipt":
                raise ServiceError(f"approval not found: {approval}")
            if _load(item["details_json"], {}) != request:
                raise ServiceError("approval does not match this assignee, task and message list")
            if item["status"] != "approved" and not (
                item["status"] == "open" and self._policy_approves(connection, factory, approval)
            ):
                raise ServiceError("the operator has not approved this request")
            return {"task": task_id, "approval": approval, "receipts": receipts}

    def user_ask(
        self,
        data: dict[str, Any],
        *,
        factory_id: str | None = None,
        actor: str = "user",
        member_id: str | None = None,
        **_: Any,
    ) -> dict[str, Any]:
        summary = str(data.get("summary") or "").strip()
        why = str(data.get("why") or "").strip()
        time_needed = str(data.get("time_needed") or "").strip()
        options = _reply_options(data)
        task_id = data.get("task_id")
        needs = _hard_stop(data)
        if not summary or not why:
            raise ServiceError("user ask summary and why are required")

        with self.db.transaction() as connection:
            factory = self._factory(connection, factory_id)
            if member_id and connection.execute(
                "SELECT 1 FROM members WHERE id = ? AND factory_id = ?",
                (member_id, factory["id"]),
            ).fetchone() is None:
                raise ServiceError("user ask caller must be a member of this factory")
            if task_id:
                task = connection.execute("SELECT state FROM tasks WHERE id=? AND factory_id=?",
                                          (task_id, factory["id"])).fetchone()
                if task is None:
                    raise ServiceError(f"task not found: {task_id}")
                if task["state"] in {"backlog", "done", "rejected"}:
                    raise ServiceError("only active tasks may have a user question")
            if not needs and _proceeds(factory):
                return self._notice(connection, factory["id"], actor, member_id, task_id, summary, why, time_needed, options)
            item_id = _id("ask")
            now = utc_now()
            details = {**({"task_id": task_id} if task_id else {}), **({"needs": needs} if needs else {})}
            connection.execute(
                """
                INSERT INTO inbox_items(
                    id, factory_id, kind, summary, why, time_needed,
                    options_json, details_json, created_at
                ) VALUES (?, ?, 'user.ask', ?, ?, ?, ?, ?, ?)
                """,
                (
                    item_id,
                    factory["id"],
                    summary,
                    why,
                    time_needed,
                    _dump(options),
                    _dump(details),
                    now,
                ),
            )
            if task_id:
                connection.execute(
                    """UPDATE tasks SET state = 'waiting_user', blocked_on = 'user', blocked_reason = ?, updated_at = ?
                       WHERE id = ? AND factory_id = ? AND state IN ('new','ready','in_progress')""",
                    (summary, now, task_id, factory["id"]),
                )
            self._event(
                connection,
                factory["id"],
                actor,
                "user.ask.created",
                task_id=task_id,
                member_id=member_id,
                data={"inbox_id": item_id},
            )
            row = connection.execute(
                "SELECT * FROM inbox_items WHERE id = ?", (item_id,)
            ).fetchone()
            return {
                **dict(row),
                "options": _load(row["options_json"]),
                "details": _load(row["details_json"]),
                "answer": None,
            }

    def decision_list(
        self,
        data: dict[str, Any],
        *,
        factory_id: str | None = None,
        **_: Any,
    ) -> list[dict[str, Any]]:
        with self.db.connect() as connection:
            factory = self._factory(connection, factory_id)
            return [
                dict(row)
                for row in connection.execute(
                    "SELECT * FROM decisions WHERE factory_id = ? ORDER BY created_at DESC LIMIT ?",
                    (factory["id"], int(data.get("limit", 100))),
                )
            ]

    def decision_show(self, data: dict[str, Any], *, factory_id: str | None = None, **_: Any) -> dict[str, Any]:
        decision_id = data.get("id")
        if not decision_id:
            raise ServiceError("decision id is required")
        with self.db.connect() as connection:
            factory = self._factory(connection, factory_id)
            row = connection.execute(
                "SELECT * FROM decisions WHERE factory_id = ? AND id = ?", (factory["id"], decision_id)
            ).fetchone()
            if row is None:
                raise ServiceError(f"decision not found: {decision_id}")
            result = dict(row)
            result["links"] = _load(result.pop("links_json"))
            return result

    def decision_record(
        self,
        data: dict[str, Any],
        *,
        factory_id: str | None = None,
        actor: str = "user",
        **_: Any,
    ) -> dict[str, Any]:
        question, answer = str(data.get("question", "")).strip(), str(data.get("answer", "")).strip()
        scope = data.get("scope", "factory")
        if not question or not answer or scope not in {"task", "factory"}:
            raise ServiceError("decision question, answer, and task|factory scope are required")
        with self.db.transaction() as connection:
            factory = self._factory(connection, factory_id)
            task_id = data.get("task_id")
            if scope == "task" and not task_id:
                raise ServiceError("task-scoped decisions require task_id")
            if task_id and connection.execute(
                "SELECT 1 FROM tasks WHERE id = ? AND factory_id = ?", (task_id, factory["id"])
            ).fetchone() is None:
                raise ServiceError(f"task not found: {task_id}")
            decision_id = _id("dec")
            connection.execute(
                """
                INSERT INTO decisions(
                    id, factory_id, question, answer, decided_by, scope, task_id, links_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    decision_id,
                    factory["id"],
                    question,
                    answer,
                    actor,
                    scope,
                    task_id,
                    _dump(data.get("links", [])),
                    utc_now(),
                ),
            )
            self._event(connection, factory["id"], actor, "decision.recorded", task_id=task_id, data={"decision_id": decision_id})
            row = connection.execute("SELECT * FROM decisions WHERE id = ?", (decision_id,)).fetchone()
            result = dict(row)
            result["links"] = _load(result.pop("links_json"))
            return result

    def decision_search(self, data: dict[str, Any], *, factory_id: str | None = None, **_: Any) -> list[dict[str, Any]]:
        query = str(data.get("query", "")).strip()
        if not query:
            raise ServiceError("search query is required")
        with self.db.connect() as connection:
            factory = self._factory(connection, factory_id)
            pattern = f"%{query}%"
            rows = connection.execute(
                """
                SELECT * FROM decisions WHERE factory_id = ?
                    AND (question LIKE ? OR answer LIKE ?) ORDER BY created_at DESC
                """,
                (factory["id"], pattern, pattern),
            )
            return [{**dict(row), "links": _load(row["links_json"])} for row in rows]

    _INBOX_MESSAGES = """SELECT i.*, m.body AS message_body FROM inbox_items i
        LEFT JOIN messages m ON m.factory_id=i.factory_id AND m.to_user=1 AND i.kind='user.ask'
        AND m.id=json_extract(i.details_json,'$.message_id') AND json_extract(i.details_json,'$.task_id') IS NULL"""

    @staticmethod
    def _inbox_text(row):
        item = dict(row)
        body = item.pop("message_body")
        if body is not None:
            item["is_message"] = True
            if item["summary"] == body[:120]:
                item["summary"] = body
            elif body != item["summary"]:
                item["why"] = body
        return item

    def inbox_list(self, data: dict[str, Any], *, factory_id: str | None = None, **_: Any) -> list[dict[str, Any]]:
        with self.db.connect() as connection:
            factory = self._factory(connection, factory_id)
            clauses = ["i.factory_id = ?"]
            values: list[Any] = [factory["id"]]
            if not data.get("all", False):
                clauses.append("i.status = 'open'")
            rows = connection.execute(
                f"{self._INBOX_MESSAGES} WHERE {' AND '.join(clauses)} ORDER BY i.created_at",
                values,
            )
            return [
                {
                    **self._inbox_text(row),
                    "options": _load(row["options_json"]),
                    "details": _load(row["details_json"]),
                    "answer": _load(row["answer_json"]),
                }
                for row in rows
            ]

    def inbox_reveal(self, data: dict[str, Any], *, factory_id: str | None = None, **_: Any) -> dict[str, bool]:
        item_id, url = data.get("id"), data.get("url")
        if not factory_id or not isinstance(item_id, str) or not isinstance(url, str) or not url:
            raise ServiceError("factory_id, inbox item id and file URL are required")
        with self.db.connect() as connection:
            factory = self._factory(connection, factory_id)
            item = connection.execute(
                f"{self._INBOX_MESSAGES} WHERE i.factory_id=? AND i.id=? AND i.kind='user.ask'",
                (factory["id"], item_id),
            ).fetchone()
            if item is None:
                raise ServiceError("question not found in this factory")
            file_urls: set[str] = set()
            render_question(self._inbox_text(item), file_urls=file_urls)
            if url not in file_urls:
                raise ServiceError("file link not found in this question")
            roots = [Path(row[0]) for row in connection.execute(
                "SELECT path FROM factory_repos WHERE factory_id=?", (factory["id"],)
            )]
        path = local_file_path(url)
        if path is None:
            raise ServiceError("a local file URL is required")
        try:
            target = path.resolve(strict=True)
            allowed = any(target.is_relative_to(root) for root in roots) and target.is_file()
        except (OSError, RuntimeError):
            allowed = False
        if not allowed:
            raise ServiceError("file must exist inside a repository registered to this factory")
        reveal_in_finder(target)
        return {"revealed": True}

    def _queue_inbox_reply(
        self, connection: sqlite3.Connection, row: sqlite3.Row, details: dict[str, Any],
        answer: Any, actor: str,
    ) -> str | None:
        factory_id = row["factory_id"]
        notice = bool(details.get("notice"))
        task_id = details.get("task_id") or details.get("about")
        if details.get("message_id"):
            source = connection.execute(
                "SELECT from_member_id, task_id FROM messages WHERE factory_id = ? AND id = ?",
                (factory_id, details["message_id"]),
            ).fetchone()
            if source:
                task_id = source["task_id"] or task_id
        else:
            source = connection.execute(
                """SELECT member_id FROM events WHERE factory_id = ? AND type = 'user.ask.created'
                   AND json_extract(data_json, '$.inbox_id') = ? LIMIT 1""",
                (factory_id, row["id"]),
            ).fetchone()
        sender = source[0] if source else None
        factory_ask = not details.get("message_id") and source is not None and sender is None
        owner = None
        if task_id and (notice or details.get("task_id")):
            task = connection.execute(
                "SELECT assignee_id FROM tasks WHERE factory_id = ? AND id = ? AND (state = 'waiting_user' OR ?)",
                (factory_id, task_id, factory_ask or notice),
            ).fetchone()
            owner = task[0] if task else None
        recipient = connection.execute(
            """SELECT m.id, m.handle FROM members m JOIN roles r ON r.id = m.role_id
               LEFT JOIN harnesses h ON h.id = m.harness_id
               WHERE m.factory_id = :factory AND m.status != 'failed'
                 AND NOT EXISTS (SELECT 1 FROM events e WHERE e.member_id = m.id AND e.type = 'member.attached')
                 AND (m.status != 'stopped' OR (m.id IN (:sender, :owner) AND m.session_ref != ''
                      AND h.installed = 1 AND h.healthy = 1 AND json_extract(h.supports_json, '$.native_resume_verified') = 1
                      AND NOT EXISTS (SELECT 1 FROM members live WHERE live.factory_id = m.factory_id
                          AND live.session_ref = m.session_ref AND live.harness_id = m.harness_id
                          AND live.status NOT IN ('failed', 'stopped'))))
                 AND (m.id IN (:sender, :owner) OR (:allow_supervisor AND r.name = 'supervisor')
                      OR (:notice AND r.name IN ('supervisor', 'team-lead')))
               ORDER BY CASE WHEN m.id = :sender THEN 0 WHEN m.id = :owner THEN 1 ELSE 2 END,
                        m.created_at DESC, m.id LIMIT 1""",
            {"factory": factory_id, "sender": sender, "owner": owner, "allow_supervisor": not task_id or factory_ask,
             "notice": notice},
        ).fetchone()
        if not recipient:
            return None
        sent = self.message_send(
            {"to": recipient["id"], "task_id": task_id,
             "body": f"User reply to {row['id']} ({row['summary']}):\n{answer}"},
            factory_id=factory_id, actor=actor,
        )
        connection.execute(
            "UPDATE inbox_items SET details_json = json_set(details_json, '$.reply_message_id', ?) WHERE id = ?",
            (sent["id"], row["id"]),
        )
        return recipient["handle"]

    def _resolve_inbox(
        self,
        data: dict[str, Any],
        *,
        status: str,
        factory_id: str | None,
        actor: str,
    ) -> dict[str, Any]:
        item_id = data.get("id")
        if not item_id:
            raise ServiceError("inbox item id is required")
        with self.db.transaction() as connection:
            factory = self._factory(connection, factory_id)
            row = connection.execute(
                "SELECT * FROM inbox_items WHERE id = ? AND factory_id = ?", (item_id, factory["id"])
            ).fetchone()
            if row is None:
                raise ServiceError(f"inbox item not found: {item_id}")
            if row["status"] != "open":
                raise ServiceError("inbox item is already resolved")
            if row["kind"] == "operator.alert" and status != "answered":
                raise ServiceError("acknowledge the operator alert; it does not grant permission")
            if row["kind"] == "user.ask" and status != "answered":
                raise ServiceError("use inbox.answer to reply to a user question")
            details = _load(row["details_json"], {})
            defer = data.get("defer_task", False)
            if not isinstance(defer, bool):
                raise ServiceError("defer_task must be a boolean")
            if defer and not (row["kind"] == "user.ask" and status == "answered" and details.get("task_id")):
                raise ServiceError("only a linked task question can defer work")
            if row["kind"] == "approval" and details.get("type") == "role.default_update":
                if status == "answered":
                    raise ServiceError("role proposals must be approved or rejected")
                if status == "approved":
                    current = connection.execute(
                        "SELECT id FROM roles WHERE factory_id IS NULL AND name = ? AND active = 1 ORDER BY version DESC LIMIT 1",
                        (details["name"],),
                    ).fetchone()
                    if current is None or current["id"] != details["base_role_id"]:
                        raise ServiceError("installation role changed since this proposal; submit a new proposal")
                    self.role_update(
                        {"name": details["name"], "patch": details["patch"], "scope": "installation"},
                        factory_id=factory["id"], actor=actor,
                    )
            if row["kind"] == "approval" and details.get("type") in {"task.implementation_complete", "message.receipt"}:
                if status == "answered":
                    raise ServiceError("this request must be approved or rejected")
                if status == "approved" and details["type"] == "message.receipt":
                    if not connection.execute(
                        "SELECT 1 FROM tasks WHERE id=? AND factory_id=? AND assignee_id=? AND state NOT IN ('done','rejected')",
                        (details.get("task"), factory["id"], details.get("member")),
                    ).fetchone():
                        raise ServiceError("assignment changed since this request; reject it")
                elif status == "approved":
                    try:
                        release = self._released_implementation(
                            connection, factory["id"], details.get("card"), details.get("child"), details.get("released_member"))
                    except ServiceError as error:
                        raise ServiceError(f"card changed since this request; reject it and ask again ({error})") from error
                    if release != details.get("release_event"):
                        raise ServiceError("card changed since this request; reject it and ask again")
            if row["kind"] == "approval" and details.get("type") == "harness.restart":
                if status == "answered":
                    raise ServiceError("this request must be approved or rejected")
                if status == "approved" and not connection.execute(
                    """SELECT 1 FROM members WHERE id=? AND factory_id=? AND session_ref=?
                       AND status NOT IN ('stopped','failed')""",
                    (details.get("member_id"), factory["id"], details.get("session_ref")),
                ).fetchone():
                    raise ServiceError("member or session changed since this request; reject it")
            answer = data.get("answer", data.get("choice"))
            connection.execute(
                "UPDATE inbox_items SET status = ?, answer_json = ?, resolved_at = ? WHERE id = ?",
                (status, _dump(answer), utc_now(), item_id),
            )
            task_id = details.get("task_id")
            # Acknowledging a notice changes nothing, so it wakes nobody; any other reply overrides the default.
            user_reply = (row["kind"] == "user.ask" and status == "answered"
                          and not (details.get("notice") and answer == ACKNOWLEDGED))
            if task_id and not user_reply:
                task = connection.execute("SELECT * FROM tasks WHERE id = ? AND factory_id = ?", (task_id, factory["id"])).fetchone()
                if task and task["state"] == "waiting_user" and not self._open_task_question(connection, factory["id"], task_id):
                    connection.execute(
                        """
                        UPDATE tasks SET state = CASE WHEN stage IN ('new','ready') THEN stage ELSE 'in_progress' END, blocked_on = NULL,
                            blocked_reason = NULL, updated_at = ? WHERE id = ?
                        """,
                        (utc_now(), task_id),
                    )
                    self._event(
                        connection, factory["id"], actor, "task.unblocked",
                        task_id=task_id, member_id=task["assignee_id"],
                        data={"inbox_id": item_id, "answer": answer} if status == "answered" else {"inbox_id": item_id},
                    )
            receipt = {}
            if user_reply:
                receipt["queued_for"] = self._queue_inbox_reply(connection, row, details, answer, actor)
                if defer:
                    withdrawn = connection.execute(
                        """UPDATE inbox_items SET status='withdrawn', resolved_at=? WHERE factory_id=?
                           AND kind='user.ask' AND status='open' AND json_extract(details_json,'$.task_id')=?
                           RETURNING id""", (utc_now(), factory["id"], task_id),
                    ).fetchall()
                    for item in withdrawn:
                        self._event(connection, factory["id"], actor, "inbox.withdrawn", task_id=task_id,
                                    data={"inbox_id": item["id"], "deferred_by": item_id})
                    self.task_transition({"id": task_id, "to": "backlog", "note": f"Deferred with reply to {item_id}"},
                                         factory_id=factory["id"], actor=actor)
                elif task_id:
                    task = connection.execute("SELECT * FROM tasks WHERE factory_id=? AND id=?",
                                              (factory["id"], task_id)).fetchone()
                    if task and task["state"] == "waiting_user" and task["blocked_on"] == "user":
                        remaining = connection.execute(
                            """SELECT summary FROM inbox_items WHERE factory_id=? AND kind='user.ask' AND status='open'
                               AND json_extract(details_json,'$.task_id')=? ORDER BY created_at,id LIMIT 1""",
                            (factory["id"], task_id),
                        ).fetchone()
                        if remaining:
                            connection.execute("UPDATE tasks SET blocked_reason=?, updated_at=? WHERE id=?",
                                               (remaining["summary"], utc_now(), task_id))
                        else:
                            self._return_to_intake(connection, task, "new", actor, None, f"Triage reply to {item_id}")
            if row["kind"] == "approval" and details.get("type") == "message.receipt":
                # The hold stays. Tell the requester, if it still owns the card, that the wait on the operator ended.
                task_id = details.get("task")
                requester = connection.execute(
                    """SELECT a.id FROM tasks t JOIN members a ON a.id=t.assignee_id AND a.factory_id=t.factory_id
                       WHERE t.id=? AND t.factory_id=? AND a.id=? AND """ + CAN_RESUME,
                    (task_id, factory["id"], details.get("member")),
                ).fetchone()
                if requester:
                    self.message_send(
                        {"to": requester["id"], "task_id": task_id,
                         "body": f"The operator {status} receipt request {item_id} for {task_id}. " + (
                             "Repeat message.receipt with this approval and the same message list to read them."
                             if status == "approved" else "No message can be read with it.")},
                        factory_id=factory["id"], actor=actor,
                    )
            self._event(connection, factory["id"], actor, f"inbox.{status}", task_id=task_id, data={"inbox_id": item_id})
            return {
                **dict(connection.execute("SELECT * FROM inbox_items WHERE id = ?", (item_id,)).fetchone()),
                "answer": answer, **receipt,
            }

    def inbox_answer(
        self,
        data: dict[str, Any],
        *,
        factory_id: str | None = None,
        actor: str = "user",
        **_: Any,
    ) -> dict[str, Any]:
        if "answer" not in data and "choice" not in data:
            raise ServiceError("answer or choice is required")
        return self._resolve_inbox(data, status="answered", factory_id=factory_id, actor=actor)

    def inbox_approve(self, data: dict[str, Any], *, factory_id: str | None = None, actor: str = "user", **_: Any) -> dict[str, Any]:
        return self._resolve_inbox(data, status="approved", factory_id=factory_id, actor=actor)

    def inbox_reject(self, data: dict[str, Any], *, factory_id: str | None = None, actor: str = "user", **_: Any) -> dict[str, Any]:
        return self._resolve_inbox(data, status="rejected", factory_id=factory_id, actor=actor)

    def policy_show(self, data: dict[str, Any], *, factory_id: str | None = None, **_: Any) -> dict[str, Any]:
        with self.db.connect() as connection:
            factory = self._factory(connection, factory_id)
            return _load(factory["policy_json"], {})

    def policy_set(
        self,
        data: dict[str, Any],
        *,
        factory_id: str | None = None,
        actor: str = "user",
        **_: Any,
    ) -> dict[str, Any]:
        key, value = data.get("key"), data.get("value")
        if not key:
            raise ServiceError("policy key is required")
        allowed = {"permission_mode", "budget_usd", "model_allowlist", "integration.allow_push", "integration.allow_merge", "network", "autonomy"}
        if key not in allowed:
            raise ServiceError(f"policy key must be one of: {', '.join(sorted(allowed))}")
        if key == "permission_mode" and value not in {"yolo", "guarded", "ask"}:
            raise ServiceError("permission mode must be yolo, guarded, or ask")
        if key == "autonomy" and value not in {"proceed", "ask"}:
            raise ServiceError("autonomy must be proceed or ask")
        if key == "budget_usd" and value is not None and float(value) < 0:
            raise ServiceError("budget must be non-negative")
        if key == "model_allowlist" and not isinstance(value, list):
            raise ServiceError("model_allowlist must be a list")
        with self.db.transaction() as connection:
            factory = self._factory(connection, factory_id)
            policy = _load(factory["policy_json"], {})
            keys = key.split(".")
            target = policy
            for part in keys[:-1]:
                target = target.setdefault(part, {})
            target[keys[-1]] = value
            connection.execute(
                "UPDATE factories SET policy_json = ?, updated_at = ? WHERE id = ?",
                (_dump(policy), utc_now(), factory["id"]),
            )
            self._event(connection, factory["id"], actor, "policy.updated", data={"key": key, "value": value})
            return policy

    def events(
        self,
        data: dict[str, Any],
        *,
        factory_id: str | None = None,
        **_: Any,
    ) -> list[dict[str, Any]]:
        with self.db.connect() as connection:
            factory = self._factory(connection, factory_id, allow_archived=True)
            clauses = ["factory_id = ?"]
            values: list[Any] = [factory["id"]]
            if data.get("type"):
                clauses.append("type = ?")
                values.append(data["type"])
            if data.get("since"):
                clauses.append("ts >= ?")
                values.append(data["since"])
            values.append(int(data.get("limit", 200)))
            rows = connection.execute(
                f"SELECT * FROM events WHERE {' AND '.join(clauses)} ORDER BY id DESC LIMIT ?",
                values,
            )
            return [{**dict(row), "data": _load(row["data_json"])} for row in rows]

    def retro_generate(
        self,
        data: dict[str, Any],
        *,
        factory_id: str | None = None,
        actor: str = "user",
        **_: Any,
    ) -> dict[str, Any]:
        since = str(data.get("since") or (datetime.now(UTC) - timedelta(days=30)).isoformat())
        try:
            since_at = _parse_timestamp(since)
        except ValueError as error:
            raise ServiceError("since must be an ISO 8601 timestamp") from error
        with self.db.transaction() as connection:
            factory = self._factory(connection, factory_id, allow_archived=True)
            stages = {
                row["name"]
                for row in connection.execute(
                    "SELECT name FROM pipeline_stages WHERE factory_id = ?",
                    (factory["id"],),
                )
            }
            transitions = connection.execute(
                """
                SELECT data_json, ts, task_id
                FROM events
                WHERE factory_id = ? AND type = 'task.transitioned' AND task_id IS NOT NULL
                ORDER BY ts, id
                """,
                (factory["id"],),
            ).fetchall()
            transitions_by_task: dict[str, list[sqlite3.Row]] = {}
            transition_counts: dict[str, int] = {}
            for row in transitions:
                transitions_by_task.setdefault(row["task_id"], []).append(row)
                transition = _load(row["data_json"], {})
                to_stage = transition.get("to")
                if row["ts"] >= since and to_stage in stages:
                    transition_counts[to_stage] = transition_counts.get(to_stage, 0) + 1

            stage_durations: dict[str, list[float]] = {}
            tasks = connection.execute(
                "SELECT id, created_at FROM tasks WHERE factory_id = ?",
                (factory["id"],),
            ).fetchall()
            for task in tasks:
                try:
                    entered_at = _parse_timestamp(task["created_at"])
                except ValueError:
                    continue
                current_stage = "new"
                for row in transitions_by_task.get(task["id"], []):
                    transition = _load(row["data_json"], {})
                    from_stage = transition.get("from")
                    to_stage = transition.get("to")
                    if from_stage not in stages or to_stage not in stages or from_stage == to_stage:
                        continue
                    try:
                        exited_at = _parse_timestamp(row["ts"])
                    except ValueError:
                        continue
                    if current_stage == from_stage:
                        duration = (exited_at - entered_at).total_seconds()
                        if exited_at >= since_at and duration >= 0:
                            stage_durations.setdefault(from_stage, []).append(duration)
                    current_stage = to_stage
                    entered_at = exited_at
            reopens = connection.execute(
                "SELECT COALESCE(SUM(reopen_count), 0) FROM tasks WHERE factory_id = ?",
                (factory["id"],),
            ).fetchone()[0]
            asks = connection.execute(
"""SELECT COUNT(*) FROM inbox_items WHERE factory_id = ? AND kind = 'user.ask' AND created_at >= ?
                   AND json_extract(details_json,'$.notice') IS NULL""",
                (factory["id"], since),
            ).fetchone()[0]
            waits = connection.execute(
                """
                SELECT AVG((julianday(resolved_at) - julianday(created_at)) * 86400.0)
                FROM inbox_items WHERE factory_id = ? AND kind = 'user.ask'
                    AND json_extract(details_json,'$.notice') IS NULL
                    AND resolved_at IS NOT NULL AND created_at >= ?
                """,
                (factory["id"], since),
            ).fetchone()[0]
            message_latency = connection.execute(
                """
                SELECT AVG((julianday(delivered_at) - julianday(created_at)) * 86400.0)
                FROM messages WHERE factory_id = ? AND delivered_at IS NOT NULL AND created_at >= ?
                """,
                (factory["id"], since),
            ).fetchone()[0]
            undelivered = connection.execute(
                "SELECT COUNT(*) FROM messages WHERE factory_id = ? AND delivered_at IS NULL",
                (factory["id"],),
            ).fetchone()[0]
            unknown_usage = connection.execute(
                "SELECT COUNT(*) FROM runs WHERE factory_id = ? AND started_at >= ? AND usage_json IS NULL",
                (factory["id"], since),
            ).fetchone()[0]
            usage_observations = [
                {"run_id": row["id"], "member_id": row["member_id"], "usage": _load(row["usage_json"])}
                for row in connection.execute(
                    """SELECT id, member_id, usage_json FROM runs
                       WHERE factory_id = ? AND started_at >= ? AND usage_json IS NOT NULL
                       ORDER BY started_at, id""",
                    (factory["id"], since),
                )
            ]
            stage_counts = dict(sorted(transition_counts.items()))
            cycle_times = {
                stage: {
                    "count": len(values),
                    "average_seconds": round(sum(values) / len(values), 3),
                    "min_seconds": round(min(values), 3),
                    "max_seconds": round(max(values), 3),
                }
                for stage, values in sorted(stage_durations.items())
            }
            facts = {
                "since": since,
                "stage_transitions": stage_counts,
                "stage_cycle_times_seconds": cycle_times,
                "reopen_count": reopens,
                "user_asks": asks,
                "user_wait_seconds_avg": waits,
                "message_delivery_seconds_avg": message_latency,
                "undelivered_messages": undelivered,
                "runs_with_unknown_usage": unknown_usage,
                "usage_observations": usage_observations,
            }
            report_id = _id("retro")
            connection.execute(
                "INSERT INTO retro_reports(id, factory_id, since, generated_at, facts_json) VALUES (?, ?, ?, ?, ?)",
                (report_id, factory["id"], since, utc_now(), _dump(facts)),
            )
            self._event(connection, factory["id"], actor, "retro.generated", data={"report_id": report_id})
            return {"id": report_id, "factory_id": factory["id"], "generated_at": utc_now(), "facts": facts}

    def retro_show(self, data: dict[str, Any], *, factory_id: str | None = None, **_: Any) -> dict[str, Any]:
        report_id = data.get("id")
        with self.db.connect() as connection:
            factory = self._factory(connection, factory_id, allow_archived=True)
            if report_id:
                row = connection.execute(
                    "SELECT * FROM retro_reports WHERE id = ? AND factory_id = ?",
                    (report_id, factory["id"]),
                ).fetchone()
            else:
                row = connection.execute(
                    "SELECT * FROM retro_reports WHERE factory_id = ? ORDER BY generated_at DESC LIMIT 1",
                    (factory["id"],),
                ).fetchone()
            if row is None:
                raise ServiceError("no retrospective report found")
            result = dict(row)
            result["facts"] = _load(result.pop("facts_json"))
            return result

    def task_link(
        self,
        data: dict[str, Any],
        *,
        factory_id: str | None = None,
        actor: str = "user",
        member_id: str | None = None,
        **_: Any,
    ) -> dict[str, Any]:
        """Set or clear a task's parent. A link is a record only; it never moves either task."""
        task_id, parent_id, expected = data.get("id"), data.get("parent_id"), data.get("expected_parent_id")
        if not isinstance(task_id, str) or not task_id or any(
            value is not None and (not isinstance(value, str) or not value) for value in (parent_id, expected)
        ):
            raise ServiceError("task id is required; parent ids must be task ids or omitted")
        with self.db.transaction() as connection:
            factory = self._factory(connection, factory_id)
            task = connection.execute(
                "SELECT * FROM tasks WHERE id=? AND factory_id=?", (task_id, factory["id"])
            ).fetchone()
            if task is None:
                raise ServiceError(f"task not found: {task_id}")
            if task["parent_id"] != expected:
                raise ServiceError("task parent changed; expected parent does not match")
            if parent_id == expected:
                raise ServiceError("task already has this parent")
            ancestor = parent_id
            while ancestor:
                if ancestor == task_id:
                    raise ServiceError("a task cannot be its own parent or ancestor")
                row = connection.execute(
                    "SELECT parent_id FROM tasks WHERE id=? AND factory_id=?", (ancestor, factory["id"])
                ).fetchone()
                if row is None:
                    raise ServiceError(f"parent task not found in factory: {parent_id}")
                ancestor = row["parent_id"]
            connection.execute("UPDATE tasks SET parent_id=?, updated_at=? WHERE id=?", (parent_id, utc_now(), task_id))
            self._event(connection, factory["id"], actor, "task.linked", task_id=task_id, member_id=member_id,
                        data={"parent_id": parent_id, "previous_parent_id": expected})
            return self._task_view(connection, connection.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone())

    def task_dependencies_remove(
        self,
        data: dict[str, Any],
        *,
        factory_id: str | None = None,
        actor: str = "user",
        member_id: str | None = None,
        **_: Any,
    ) -> dict[str, Any]:
        """Drop scheduling dependencies of an unassigned Ready task. Nothing else about any task changes."""
        task_id, remove, expected = data.get("id"), data.get("remove"), data.get("expected")
        if not isinstance(task_id, str) or not task_id or any(
            not isinstance(ids, list) or not ids or len(set(ids)) != len(ids)
            or any(not isinstance(item, str) or not item for item in ids) for ids in (remove, expected)
        ):
            raise ServiceError("task id, the dependencies to remove and the task's expected dependencies are required")
        with self.db.transaction() as connection:
            factory = self._factory(connection, factory_id)
            task = connection.execute(
                "SELECT state, stage, assignee_id FROM tasks WHERE id=? AND factory_id=?", (task_id, factory["id"])
            ).fetchone()
            if task is None:
                raise ServiceError(f"task not found: {task_id}")
            if task["state"] != "ready" or task["stage"] != "ready" or task["assignee_id"] is not None:
                raise ServiceError("dependencies can only be removed from an unassigned Ready task")
            current = [row[0] for row in connection.execute(
                "SELECT depends_on_id FROM task_dependencies WHERE task_id=? ORDER BY depends_on_id", (task_id,))]
            if sorted(expected) != current:
                raise ServiceError("task dependencies changed; expected dependencies do not match")
            if not set(remove) <= set(current):
                raise ServiceError("only an existing dependency of this task can be removed")
            connection.executemany(
                "DELETE FROM task_dependencies WHERE task_id=? AND depends_on_id=?", [(task_id, item) for item in remove])
            self._event(connection, factory["id"], actor, "task.dependencies_removed", task_id=task_id, member_id=member_id,
                        data={"removed": sorted(remove), "previous": current,
                              "remaining": sorted(set(current) - set(remove))})
            return self._task_view(connection, connection.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone())

    def evidence_reconcile(
        self,
        data: dict[str, Any],
        *,
        factory_id: str | None = None,
        actor: str = "user",
        member_id: str | None = None,
        **_: Any,
    ) -> dict[str, Any]:
        """Record on a parent which exact, current gate evidence of a finished child covers one artifact.

        This adds evidence only. The parent's stage, owners and gates are untouched.
        """
        task_id, child_id, digest = data.get("task_id"), data.get("child"), data.get("sha256")
        cited = {key: data.get(key) for key in ("review", "verify", "decision")}
        revision = data.get("revision")
        if not all(isinstance(value, str) and value for value in (task_id, child_id, *cited.values())):
            raise ServiceError("task, child, review evidence, verify evidence and decision ids are required")
        if not isinstance(digest, str) or not re.fullmatch("[a-f0-9]{64}", digest):
            raise ServiceError("sha256 must be 64 lowercase hexadecimal characters")
        if revision is not None and (not isinstance(revision, str) or not re.fullmatch(r"[\w.:-]{1,64}", revision)):
            raise ServiceError("revision must be a short label")
        with self.db.transaction() as connection:
            factory = self._factory(connection, factory_id)
            task = connection.execute(
                "SELECT * FROM tasks WHERE id=? AND factory_id=?", (task_id, factory["id"])
            ).fetchone()
            if task is None:
                raise ServiceError(f"task not found: {task_id}")
            if task["state"] in {"done", "rejected"}:
                raise ServiceError("evidence can only be reconciled onto an unfinished task")
            child = connection.execute(
                "SELECT * FROM tasks WHERE id=? AND factory_id=? AND parent_id=?", (child_id, factory["id"], task_id)
            ).fetchone()
            if child is None:
                raise ServiceError(f"child task not found for this task: {child_id}")
            owners = {"implement": child["implementer_id"], "review": child["reviewer_id"], "verify": child["verifier_id"]}
            if child["state"] != "done" or None in owners.values() or len(set(owners.values())) != 3:
                raise ServiceError("child task must be done with distinct implementer, reviewer and verifier")
            if member_id in owners.values():
                raise ServiceError("a gate owner of the child cannot reconcile its own evidence")

            def recorded(kind: str, key: str, value: str) -> int:
                return connection.execute(
                    f"""SELECT COALESCE(MAX(id), 0) FROM events WHERE factory_id=? AND type=?
                        AND json_extract(data_json,'$.{key}')=?""", (factory["id"], kind, value),
                ).fetchone()[0]

            marks = {}
            for stage in ("review", "verify"):
                evidence = connection.execute(
                    "SELECT * FROM evidence WHERE id=? AND factory_id=? AND task_id=?",
                    (cited[stage], factory["id"], child_id),
                ).fetchone()
                if evidence is None:
                    raise ServiceError(f"{stage} evidence not found on the child task: {cited[stage]}")
                if evidence["member_id"] != owners[stage]:
                    raise ServiceError(f"{stage} evidence was not recorded by the child task's {stage} gate owner")
                if digest not in f"{evidence['ref']} {evidence['summary']}".lower():
                    raise ServiceError(f"{stage} evidence does not name sha256 {digest}")
                entered = connection.execute(
                    """SELECT COALESCE(MAX(id), 0) FROM events WHERE factory_id=? AND task_id=? AND type='task.transitioned'
                       AND json_extract(data_json,'$.to')=?""", (factory["id"], child_id, stage),
                ).fetchone()[0]
                marks[stage] = recorded("evidence.added", "evidence_id", cited[stage])
                if marks[stage] <= entered:
                    raise ServiceError(f"{stage} evidence is stale; it predates the child task's last {stage} stage")
                left = connection.execute(
                    """SELECT MIN(id) FROM events WHERE factory_id=? AND task_id=? AND type='task.transitioned'
                       AND id > ? AND json_extract(data_json,'$.from')=?""", (factory["id"], child_id, entered, stage),
                ).fetchone()[0]
                if left is None or marks[stage] > left:
                    raise ServiceError(f"{stage} evidence was recorded after the child task left its last {stage} stage")
            decision = connection.execute(
                "SELECT * FROM decisions WHERE id=? AND factory_id=? AND scope='task' AND task_id IN (?, ?)",
                (cited["decision"], factory["id"], child_id, task_id),
            ).fetchone()
            if decision is None:
                raise ServiceError(f"task decision not found for this task or its child: {cited['decision']}")
            if decision["decided_by"] != "user":
                raise ServiceError("the decision was not recorded by the operator")
            if recorded("decision.recorded", "decision_id", cited["decision"]) <= max(marks.values()):
                raise ServiceError("the decision is stale; it predates the cited evidence")
            ref = f"{child_id}@sha256:{digest}"
            if connection.execute(
                "SELECT 1 FROM evidence WHERE factory_id=? AND task_id=? AND kind='reconciled' AND ref=?",
                (factory["id"], task_id, ref),
            ).fetchone():
                raise ServiceError("this child artifact is already reconciled onto the task")
            evidence_id = _id("evid")
            summary = (f"Child {child_id}{f' revision {revision}' if revision else ''}: review {cited['review']} by "
                       f"{owners['review']}, verify {cited['verify']} by {owners['verify']}, operator decision "
                       f"{cited['decision']}. Record only; this task's own gates still apply.")
            connection.execute(
                """INSERT INTO evidence(id, factory_id, task_id, member_id, kind, ref, summary, created_at)
                   VALUES (?, ?, ?, ?, 'reconciled', ?, ?, ?)""",
                (evidence_id, factory["id"], task_id, member_id, ref, summary, utc_now()),
            )
            self._event(connection, factory["id"], actor, "evidence.added", task_id=task_id, member_id=member_id,
                        data={"evidence_id": evidence_id, "reconciled": {"child": child_id, "sha256": digest,
                              "revision": revision, **cited}})
            return _dict(connection.execute("SELECT * FROM evidence WHERE id = ?", (evidence_id,)).fetchone())

    def finding_add(
        self,
        data: dict[str, Any],
        *,
        factory_id: str | None = None,
        actor: str = "user",
        member_id: str | None = None,
        **_: Any,
    ) -> dict[str, Any]:
        task_id = data.get("task_id")
        severity = data.get("severity")
        body = str(data.get("body", "")).strip()
        if not task_id or severity not in {"critical", "major", "minor", "nit"} or not body:
            raise ServiceError("task id, severity (critical|major|minor|nit), and finding body are required")
        with self.db.transaction() as connection:
            factory = self._factory(connection, factory_id)
            if connection.execute(
                "SELECT 1 FROM tasks WHERE id = ? AND factory_id = ?", (task_id, factory["id"])
            ).fetchone() is None:
                raise ServiceError(f"task not found: {task_id}")
            finding_id = _id("find")
            connection.execute(
                "INSERT INTO findings(id, factory_id, task_id, member_id, severity, body, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (finding_id, factory["id"], task_id, member_id, severity, body, utc_now()),
            )
            self._event(connection, factory["id"], actor, "finding.added", task_id=task_id, member_id=member_id, data={"finding_id": finding_id})
            return _dict(connection.execute("SELECT * FROM findings WHERE id = ?", (finding_id,)).fetchone())

    def evidence_add(
        self,
        data: dict[str, Any],
        *,
        factory_id: str | None = None,
        actor: str = "user",
        member_id: str | None = None,
        **_: Any,
    ) -> dict[str, Any]:
        task_id, kind = data.get("task_id"), data.get("kind")
        ref, summary = data.get("ref"), data.get("summary")
        if not task_id or not kind or not ref or not summary:
            raise ServiceError("task id, kind, reference, and summary are required")
        with self.db.transaction() as connection:
            factory = self._factory(connection, factory_id)
            if connection.execute(
                "SELECT 1 FROM tasks WHERE id = ? AND factory_id = ?", (task_id, factory["id"])
            ).fetchone() is None:
                raise ServiceError(f"task not found: {task_id}")
            evidence_id = _id("evid")
            connection.execute(
                """
                INSERT INTO evidence(id, factory_id, task_id, member_id, kind, ref, summary, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (evidence_id, factory["id"], task_id, member_id, kind, ref, summary, utc_now()),
            )
            self._event(connection, factory["id"], actor, "evidence.added", task_id=task_id, member_id=member_id, data={"evidence_id": evidence_id})
            return _dict(connection.execute("SELECT * FROM evidence WHERE id = ?", (evidence_id,)).fetchone())
