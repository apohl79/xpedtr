from __future__ import annotations

import json
import os
import sqlite3
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime
from importlib.resources import files
from pathlib import Path
from typing import Iterator


SCHEMA_VERSION = 13


def utc_now() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds")


class Database:
    def __init__(self, path: str | Path | None = None):
        if path is None:
            home = Path(os.environ.get("XPEDTR_HOME", Path.home() / ".xpedtr"))
            path = home / "factory.db"
        self.path = Path(path).expanduser()
        self._active_connection: ContextVar[sqlite3.Connection | None] = ContextVar(
            f"xpedtr_connection_{id(self)}", default=None
        )

    def initialize(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as connection:
            connection.execute("PRAGMA journal_mode = WAL")
            connection.executescript(files("xpedtr").joinpath("schema.sql").read_text())
            connection.execute("PRAGMA foreign_keys = OFF")
            connection.execute("BEGIN IMMEDIATE")
            version = connection.execute(
                "SELECT COALESCE(MAX(version), 0) FROM schema_migrations"
            ).fetchone()[0]
            if version > SCHEMA_VERSION:
                raise RuntimeError(
                    f"Database schema {version} is newer than supported schema {SCHEMA_VERSION}"
                )
            columns = {row["name"] for row in connection.execute("PRAGMA table_info(roles)")}
            if "permission_mode" not in columns:
                connection.execute(
                    "ALTER TABLE roles ADD COLUMN permission_mode TEXT "
                    "CHECK (permission_mode IS NULL OR permission_mode IN ('yolo', 'guarded', 'ask'))"
                )
            harness_sql = connection.execute(
                "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'harnesses'"
            ).fetchone()["sql"]
            if "cli-claude" not in harness_sql:
                connection.execute(
                    """CREATE TABLE harnesses_v4 (
                        id TEXT PRIMARY KEY,
                        kind TEXT NOT NULL CHECK (kind IN ('acp', 'cli-claude', 'cli-codex', 'xkodr-app-server')),
                        command TEXT NOT NULL,
                        args_json TEXT NOT NULL,
                        env_allowlist_json TEXT NOT NULL,
                        supports_json TEXT NOT NULL,
                        authority_json TEXT NOT NULL,
                        priority INTEGER NOT NULL,
                        installed INTEGER NOT NULL DEFAULT 0,
                        healthy INTEGER NOT NULL DEFAULT 0,
                        native_resume_template TEXT,
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL
                    )"""
                )
                connection.execute(
                    """INSERT INTO harnesses_v4(id, kind, command, args_json, env_allowlist_json, supports_json,
                           authority_json, priority, installed, healthy, native_resume_template, created_at, updated_at)
                       SELECT id, kind, command, args_json, env_allowlist_json, supports_json,
                           authority_json, priority, installed, healthy, native_resume_template, created_at, updated_at
                       FROM harnesses"""
                )
                connection.execute("DROP TABLE harnesses")
                connection.execute("ALTER TABLE harnesses_v4 RENAME TO harnesses")
            columns = {row["name"] for row in connection.execute("PRAGMA table_info(models)")}
            if "provider" not in columns:
                connection.execute("ALTER TABLE models ADD COLUMN provider TEXT")
            indexes = connection.execute("PRAGMA index_list(models)").fetchall()
            legacy_unique = any(
                row["unique"] and [
                    item["name"] for item in connection.execute(
                        "SELECT name FROM pragma_index_info(?) ORDER BY seqno", (row["name"],)
                    )
                ] == ["harness_id", "provider_model"]
                for row in indexes
            )
            if legacy_unique:
                connection.execute(
                    """CREATE TABLE models_v3 (
                        id TEXT PRIMARY KEY,
                        harness_id TEXT NOT NULL REFERENCES harnesses(id) ON DELETE CASCADE,
                        provider_model TEXT NOT NULL,
                        provider TEXT,
                        cost_class TEXT NOT NULL CHECK (cost_class IN ('free-local', 'subscription', 'metered')),
                        effort TEXT
                    )"""
                )
                connection.execute(
                    """INSERT INTO models_v3(id, harness_id, provider_model, provider, cost_class, effort)
                       SELECT id, harness_id, provider_model, provider, cost_class, effort FROM models"""
                )
                connection.execute("DROP TABLE models")
                connection.execute("ALTER TABLE models_v3 RENAME TO models")
            connection.execute(
                """CREATE UNIQUE INDEX IF NOT EXISTS models_harness_provider_model
                   ON models(harness_id, COALESCE(provider, ''), provider_model)"""
            )
            if version < 8:
                defaults = connection.execute(
                    "SELECT value_json FROM installation_settings WHERE key='default_stages'"
                ).fetchone()
                names = [
                    stage if isinstance(stage, str) else stage["name"] if isinstance(stage, dict) else stage[0]
                    for stage in (json.loads(defaults[0]) if defaults else [])
                ]
                if "backlog" in names or connection.execute(
                    "SELECT 1 FROM pipeline_stages WHERE name='backlog' LIMIT 1"
                ).fetchone():
                    raise RuntimeError("schema 8 reserves backlog as a task state: use the previous Xpedtr version "
                                       "to move cards out of the custom backlog stage and remove or rename it "
                                       "in factory pipelines and installation defaults before upgrading")
            if version < 9:
                for table, anchor, addition in (("tasks", "rejected", "backlog"),
                                                ("inbox_items", "rejected", "withdrawn"),
                                                ("inbox_items", "permission", "operator.alert")):
                    sql = connection.execute(
                        "SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (table,)
                    ).fetchone()[0]
                    if f"'{addition}'" in sql:
                        continue
                    indexes = connection.execute(
                        "SELECT sql FROM sqlite_master WHERE tbl_name=? AND type='index' AND sql IS NOT NULL", (table,)
                    ).fetchall()
                    definition = sql[sql.index("("):].replace(f"'{anchor}'", f"'{anchor}', '{addition}'", 1)
                    connection.execute(f"CREATE TABLE {table}_upgrade {definition}")
                    connection.execute(f"INSERT INTO {table}_upgrade SELECT * FROM {table}")
                    connection.execute(f"DROP TABLE {table}")
                    connection.execute(f"ALTER TABLE {table}_upgrade RENAME TO {table}")
                    for index in indexes:
                        connection.execute(index[0])
            if version < 10:
                connection.execute(
                    """WITH previous(member_id, task_id) AS (
                           SELECT member_id, task_id FROM events
                           WHERE type IN ('task.claimed','member.spawn_requested','task.transitioned')
                           UNION ALL SELECT id, current_task_id FROM members
                           UNION ALL SELECT assignee_id, id FROM tasks
                           UNION ALL SELECT implementer_id, id FROM tasks
                           UNION ALL SELECT reviewer_id, id FROM tasks
                           UNION ALL SELECT verifier_id, id FROM tasks
                       ) INSERT OR IGNORE INTO member_assignments(member_id,task_id)
                       SELECT m.id,t.id FROM previous p JOIN members m ON m.id=p.member_id
                       JOIN tasks t ON t.id=p.task_id AND t.factory_id=m.factory_id
                       JOIN roles r ON r.id=m.role_id
                       WHERE r.name IN ('implementer','reviewer','verifier','integrator')"""
                )
            if version < 11:
                # Advice-only consent is not permission for an autonomous repair member.
                connection.execute("""UPDATE installation_settings SET value_json=json_set(value_json,'$.enabled',json('false'))
                    WHERE key='investigator' AND json_extract(value_json,'$.enabled')=1""")
                connection.execute("""UPDATE inbox_items SET details_json=json_set(details_json,'$.investigation','interrupted')
                    WHERE kind='operator.alert' AND json_extract(details_json,'$.investigation')='running'""")
            if version < 12:
                columns = {row["name"] for row in connection.execute("PRAGMA table_info(members)")}
                if "session_cwd" not in columns:
                    connection.execute("ALTER TABLE members ADD COLUMN session_cwd TEXT")
            if connection.execute("PRAGMA foreign_key_check").fetchone() is not None:
                raise RuntimeError("foreign key violations prevent database migration")
            if version < 5:
                # Naming: the user-facing role "lead" became "supervisor", and the daemon
                # component "supervisor" became "scheduler". Append-only event history keeps its old names.
                connection.execute("UPDATE runs SET exit_reason = 'scheduler_shutdown' WHERE exit_reason = 'supervisor_shutdown'")
                connection.execute("UPDATE roles SET name = 'supervisor' WHERE name = 'lead'")
                connection.execute("UPDATE factory_models SET role_name = 'supervisor' WHERE role_name = 'lead'")
                connection.execute("UPDATE runs SET role_version = 'supervisor@' || substr(role_version, 6) WHERE role_version LIKE 'lead@%'")
            if version < 7:
                # Include pinned supervisor versions, but leave customized permission sets untouched.
                connection.execute(
                    """UPDATE roles SET permissions_json = json_insert(permissions_json, '$[#]', 'task.triage')
                       WHERE name = 'supervisor' AND json(permissions_json) = ?""",
                    ('["user.ask","decision.*","role.*","factory.policy.propose","task.create","message.send"]',),
                )
            if version < 13:
                # The lead drives objectives and the reviewer records acceptance evidence. Customized sets stay untouched.
                for name, added, previous in (
                    ("team-lead", "user.ask",
                     '["member.spawn","member.stop","task.*","decision.*","evidence.add","finding.add","message.send"]'),
                    ("reviewer", "evidence.add",
                     '["task.transition.review","task.update.own","task.block","decision.*","finding.add","message.send"]'),
                ):
                    connection.execute(
                        """UPDATE roles SET permissions_json = json_insert(permissions_json, '$[#]', ?)
                           WHERE name = ? AND json(permissions_json) = ?""", (added, name, previous))
            connection.execute("DROP TRIGGER IF EXISTS events_no_delete")
            if version < SCHEMA_VERSION:
                connection.execute(
                    "INSERT INTO schema_migrations(version, applied_at) VALUES (?, ?)",
                    (SCHEMA_VERSION, utc_now()),
                )
            connection.commit()

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        active = self._active_connection.get()
        if active is not None:
            yield active
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(
            self.path,
            timeout=10,
            isolation_level=None,
        )
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA busy_timeout = 10000")
        try:
            yield connection
        finally:
            connection.close()

    @contextmanager
    def transaction(self, *, immediate: bool = True) -> Iterator[sqlite3.Connection]:
        active = self._active_connection.get()
        if active is not None:
            yield active
            return
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE" if immediate else "BEGIN")
            token = self._active_connection.set(connection)
            try:
                yield connection
            except BaseException:
                connection.rollback()
                raise
            else:
                connection.commit()
            finally:
                self._active_connection.reset(token)

    def health(self) -> dict[str, object]:
        with self.connect() as connection:
            result = connection.execute("PRAGMA quick_check").fetchone()[0]
            version = connection.execute(
                "SELECT COALESCE(MAX(version), 0) FROM schema_migrations"
            ).fetchone()[0]
        return {"database": str(self.path), "integrity": result, "schema_version": version}
