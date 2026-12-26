import json
import sqlite3
from pathlib import Path

import pytest

from xpedtr.db import Database
from xpedtr.service import Service, ServiceError


@pytest.fixture
def service(tmp_path: Path) -> Service:
    return Service(Database(tmp_path / "factory.db"))


def test_routine_operations_bootstrap_without_scanning_database(service, monkeypatch):
    checks = []
    health = service.db.health

    def checked_health():
        checks.append(health())
        return checks[-1]

    monkeypatch.setattr(service.db, "health", checked_health)
    assert service.execute("installation.show")["permission_mode"] == "yolo"
    assert service.execute("factory.list") == []
    assert not checks
    assert service.execute("status")["integrity"] == "ok"
    assert service.setup()["integrity"] == "ok"
    assert len(checks) == 2


def add_harness(
    service: Service,
    harness_id: str,
    *,
    healthy: bool = True,
    native_resume_verified: bool = False,
) -> None:
    supports = {
        "mcp_stdio": True,
        "resume": True,
        "native_resume": True,
        "native_resume_verified": native_resume_verified,
    }
    with service.db.transaction() as connection:
        connection.execute(
            """
            INSERT INTO harnesses(
                id, kind, command, args_json, env_allowlist_json, supports_json,
                authority_json, priority, installed, healthy, native_resume_template,
                created_at, updated_at
            ) VALUES (?, 'acp', '/usr/bin/test-adapter', '[]', '[]', ?, '{}',
                0, 1, ?, 'test-agent --resume {session_id}', 'now', 'now')
            """,
            (
                harness_id,
                json.dumps(supports),
                int(healthy),
            ),
        )


def test_factories_keep_tasks_and_roles_isolated(service: Service) -> None:
    first = service.execute("factory.create", {"name": "alpha"})
    first_task = service.execute("task.create", {"title": "alpha task"})
    second = service.execute("factory.create", {"name": "beta"})
    second_task = service.execute(
        "task.create",
        {"title": "beta task"},
        factory_id=second["id"],
    )

    assert first["id"] != second["id"]
    assert service.execute("task.list", {}, factory_id=first["id"])[0]["id"] == first_task["id"]
    assert service.execute("task.list", {}, factory_id=second["id"])[0]["id"] == second_task["id"]
    with pytest.raises(ServiceError, match="task not found"):
        service.execute("task.show", {"id": second_task["id"]}, factory_id=first["id"])
    assert {
        role["name"] for role in service.execute("role.list", {}, factory_id=first["id"])
    } == {
        role["name"] for role in service.execute("role.list", {}, factory_id=second["id"])
    }


def test_factory_delete_only_removes_target_records(service: Service, tmp_path: Path) -> None:
    keep = service.execute("factory.create", {"name": "keep"})
    root = tmp_path / "worktrees"
    root.mkdir()
    uncommitted = root / "uncommitted.txt"
    uncommitted.write_text("keep this")
    target = service.execute("factory.create", {"name": "target", "worktree_root": str(root)})
    service.execute("task.create", {"title": "discard"}, factory_id=target["id"])
    with pytest.raises(ServiceError, match="explicit factory ID"):
        service.execute("factory.delete", {}, factory_id=target["id"])
    service.execute("factory.delete", {"id": target["id"]})
    assert service.execute("status")["selected_factory"]["id"] is None
    assert [row["id"] for row in service.execute("factory.list")] == [keep["id"]]
    assert service.execute("events", factory_id=keep["id"])
    with service.db.connect() as connection:
        for table in ("events", "tasks", "roles", "factory_bootstrap"):
            assert not connection.execute(f"SELECT 1 FROM {table} WHERE factory_id = ?", (target["id"],)).fetchone()
        assert not connection.execute("PRAGMA foreign_key_check").fetchall()
    assert uncommitted.read_text() == "keep this"


def test_factory_uses_installation_permission_default(service: Service) -> None:
    service.setup("guarded")

    factory = service.execute("factory.create", {"name": "guarded"})

    assert factory["policy"]["permission_mode"] == "guarded"


def test_repository_path_must_be_provided(service: Service) -> None:
    factory = service.execute("factory.create", {"name": "alpha"})

    with pytest.raises(ServiceError, match="repository path is required"):
        service.execute("repo.add", {}, factory_id=factory["id"])


def test_done_requires_integrate_stage(service: Service) -> None:
    factory = service.execute("factory.create", {"name": "alpha"})
    task = service.execute(
        "task.create",
        {"title": "must pass gates", "acceptance_criteria": ["passes all gates"]},
        factory_id=factory["id"],
    )

    with pytest.raises(ServiceError, match="integrate"):
        service.execute(
            "task.transition",
            {"id": task["id"], "to": "done"},
            factory_id=factory["id"],
        )


def test_returning_to_implement_requires_a_finding(service: Service) -> None:
    factory = service.execute("factory.create", {"name": "alpha"})
    task = service.execute(
        "task.create",
        {"title": "reviewed work", "acceptance_criteria": ["reviewed"]},
        factory_id=factory["id"],
    )
    with service.db.transaction() as connection:
        connection.executemany(
            """
            INSERT INTO members(id, factory_id, handle, status, created_at, updated_at)
            VALUES (?, ?, ?, 'idle', 'now', 'now')
            """,
            [
                ("implementer", factory["id"], "implementer"),
                ("reviewer", factory["id"], "reviewer"),
            ],
        )
        connection.execute(
            """
            UPDATE tasks SET stage = 'review', state = 'in_progress', implementer_id = ?
            WHERE id = ?
            """,
            ("implementer", task["id"]),
        )

    with pytest.raises(ServiceError, match="finding"):
        service.execute(
            "task.transition",
            {"id": task["id"], "to": "implement"},
            factory_id=factory["id"],
            member_id="reviewer",
        )


def test_factory_pipeline_requires_independent_review_and_verify(service: Service) -> None:
    factory = service.execute("factory.create", {"name": "alpha"})
    task = service.execute(
        "task.create",
        {"title": "gated work", "acceptance_criteria": ["passes all gates"]},
        factory_id=factory["id"],
    )
    with service.db.transaction() as connection:
        connection.executemany(
            """
            INSERT INTO members(id, factory_id, handle, role_id, status, created_at, updated_at)
            SELECT name, factory_id, name, id, 'idle', 'now', 'now' FROM roles
            WHERE name=? AND factory_id=? AND active=1
            """,
            [
                ("implementer", factory["id"]),
                ("reviewer", factory["id"]),
                ("verifier", factory["id"]),
            ],
        )

    for stage in ("ready", "plan", "implement"):
        service.execute(
            "task.transition",
            {"id": task["id"], "to": stage},
            factory_id=factory["id"],
        )
    service.execute(
        "task.claim",
        {"id": task["id"], "member_id": "implementer"},
        factory_id=factory["id"],
    )
    service.execute(
        "task.transition",
        {"id": task["id"], "to": "review"},
        factory_id=factory["id"],
        member_id="implementer",
    )

    with pytest.raises(ServiceError, match="other than the implementer"):
        service.execute(
            "task.transition",
            {"id": task["id"], "to": "verify"},
            factory_id=factory["id"],
            member_id="implementer",
        )

    service.execute(
        "task.transition",
        {"id": task["id"], "to": "verify"},
        factory_id=factory["id"],
        member_id="reviewer",
    )
    with pytest.raises(ServiceError, match="different members"):
        service.execute("task.claim", {"id": task["id"], "member_id": "reviewer"}, factory_id=factory["id"])
    with pytest.raises(ServiceError, match="different members"):
        service.execute("task.transition", {"id": task["id"], "to": "integrate"},
                        factory_id=factory["id"], member_id="reviewer")
    service.execute(
        "task.transition",
        {"id": task["id"], "to": "integrate"},
        factory_id=factory["id"],
        member_id="verifier",
    )
    completed = service.execute(
        "task.transition",
        {"id": task["id"], "to": "done"},
        factory_id=factory["id"],
    )

    assert completed["stage"] == "done"
    assert completed["state"] == "done"


def test_model_selection_does_not_mutate_role_version(service: Service) -> None:
    factory = service.execute("factory.create", {"name": "alpha"})
    with service.db.transaction() as connection:
        connection.execute(
            """
            INSERT INTO harnesses(
                id, kind, command, args_json, env_allowlist_json, supports_json,
                authority_json, priority, installed, healthy, created_at, updated_at
            ) VALUES ('local', 'acp', '/bin/true', '[]', '[]', '{}', '{}', 0, 1, 1, 'now', 'now')
            """
        )
        connection.execute(
            """
            INSERT INTO models(id, harness_id, provider_model, cost_class)
            VALUES ('local-model', 'local', 'test-model', 'free-local')
            """
        )
    role_before = service.execute("role.show", {"name": "supervisor"}, factory_id=factory["id"])

    service.execute(
        "model.select",
        {"role": "supervisor", "model": "local-model"},
        factory_id=factory["id"],
    )
    role_after = service.execute("role.show", {"name": "supervisor"}, factory_id=factory["id"])

    assert role_after["id"] == role_before["id"]
    assert role_after["version"] == role_before["version"]
    with service.db.connect() as connection:
        selection = connection.execute(
            "SELECT model_id FROM factory_models WHERE factory_id = ? AND role_name = 'supervisor'",
            (factory["id"],),
        ).fetchone()
    assert selection["model_id"] == "local-model"


def test_member_spawn_uses_factory_model_and_requires_native_resume(
    service: Service,
) -> None:
    factory = service.execute("factory.create", {"name": "alpha"})
    add_harness(service, "claude-test", native_resume_verified=False)
    add_harness(service, "approved-test", native_resume_verified=True)
    with service.db.transaction() as connection:
        connection.executemany(
            """
            INSERT INTO models(id, harness_id, provider_model, cost_class)
            VALUES (?, ?, ?, 'subscription')
            """,
            [
            ("claude-model", "claude-test", "claude-sonnet"),
            ("approved-model", "approved-test", "local-model"),
            ],
        )

    service.execute(
        "model.select",
        {"role": "supervisor", "model": "claude-model"},
        factory_id=factory["id"],
    )
    with pytest.raises(ServiceError, match="verified native session continuation"):
        service.execute("member.spawn", {"role": "supervisor"}, factory_id=factory["id"])

    service.execute(
        "model.select",
        {"role": "supervisor", "model": "approved-model"},
        factory_id=factory["id"],
    )
    member = service.execute(
        "member.spawn",
        {"role": "supervisor"},
        factory_id=factory["id"],
    )

    assert member["harness_id"] == "approved-test"
    assert member["model_id"] == "approved-model"


def test_harness_detection_registers_cli_harness_unverified(
    service: Service, monkeypatch: pytest.MonkeyPatch
) -> None:
    from xpedtr import service as service_module

    monkeypatch.setattr(service_module, "CODEX_APP_BINARIES", ())
    monkeypatch.setattr(
        service_module.shutil, "which", lambda command: "/usr/bin/claude" if command == "claude" else None
    )

    detected = service.execute("harness.detect")
    claude = service.execute("harness.list")[0]

    assert [harness["id"] for harness in detected] == ["claude"]
    assert claude["kind"] == "cli-claude"
    assert claude["supports"]["native_resume"] is True
    assert claude["supports"]["native_resume_verified"] is False
    assert claude["native_resume_template"] == "/usr/bin/claude --resume {session_id}"


def test_user_ask_creates_inbox_item_and_rejects_cross_factory_task(
    service: Service,
) -> None:
    first = service.execute("factory.create", {"name": "alpha"})
    service.execute("policy.set", {"key": "autonomy", "value": "ask"})
    task = service.execute("task.create", {"title": "choose a direction"})
    second = service.execute("factory.create", {"name": "beta"})

    with pytest.raises(ServiceError, match="task not found"):
        service.execute(
            "user.ask",
            {
                "summary": "Choose a direction",
                "why": "The implementation depends on this choice.",
                "options": ["A", "B"],
                "task_id": task["id"],
            },
            factory_id=second["id"],
        )

    ask = service.execute(
        "user.ask",
        {
            "summary": "Choose a direction",
            "why": "The implementation depends on this choice.",
            "time_needed": "2 minutes",
            "options": ["A", "B"],
            "task_id": task["id"],
        },
        factory_id=first["id"],
    )

    assert ask["kind"] == "user.ask"
    assert ask["options"] == ["A", "B"]
    assert ask["details"] == {"task_id": task["id"]}
    assert service.execute("inbox.list", {}, factory_id=first["id"]) == [ask]
    assert service.execute("inbox.list", {}, factory_id=second["id"]) == []


def test_factory_attach_requires_verified_native_resume_and_returns_one_time_token(
    service: Service,
) -> None:
    factory = service.execute("factory.create", {"name": "alpha"})
    with service.db.transaction() as connection:
        connection.execute(
            """
            INSERT INTO harnesses(
                id, kind, command, args_json, env_allowlist_json, supports_json,
                authority_json, priority, installed, healthy, native_resume_template,
                created_at, updated_at
            ) VALUES (
                'claude-test', 'acp', '/usr/bin/claude-test', '[]', '[]',
                '{"native_resume":true,"native_resume_verified":false}', '{}',
                0, 1, 1, 'claude --resume {session_id}', 'now', 'now'
            )
            """
        )

    with pytest.raises(ServiceError, match="verified native session continuation"):
        service.execute(
            "factory.attach",
            {"harness": "claude-test", "session_id": "session-1"},
            factory_id=factory["id"],
        )

    with service.db.transaction() as connection:
        connection.execute(
            """
            UPDATE harnesses SET supports_json =
                '{"native_resume":true,"native_resume_verified":true}'
            WHERE id = 'claude-test'
            """
        )

    member = service.execute(
        "factory.attach",
        {"harness": "claude-test", "session_id": "session-1"},
        factory_id=factory["id"],
    )

    assert member["role_name"] == "supervisor"
    assert member["status"] == "busy"
    assert member["native_session_ref"] == "session-1"
    assert member["member_token"]
    assert service.execute(
        "member.open",
        {"id": member["id"]},
        factory_id=factory["id"],
    ) == {
        "member_id": member["id"],
        "harness": "claude-test",
        "command": "claude --resume session-1",
        "kind": "acp",
        "session_id": "session-1",
        "cwd": None,
        "factory_id": factory["id"],
    }

    with service.db.connect() as connection:
        token_hash = connection.execute(
            "SELECT token_hash FROM members WHERE id = ?", (member["id"],)
        ).fetchone()["token_hash"]
    assert token_hash != member["member_token"]
    assert len(token_hash) == 64


def test_member_open_shell_quotes_native_session_id(service: Service) -> None:
    factory = service.execute("factory.create", {"name": "alpha"})
    with service.db.transaction() as connection:
        connection.execute(
            """
            INSERT INTO harnesses(
                id, kind, command, args_json, env_allowlist_json, supports_json,
                authority_json, priority, installed, healthy, native_resume_template,
                created_at, updated_at
            ) VALUES (
                'claude-test', 'acp', '/usr/bin/claude-test', '[]', '[]',
                '{"native_resume":true,"native_resume_verified":true}', '{}',
                0, 1, 1, 'claude --resume {session_id}', 'now', 'now'
            )
            """
        )
    member = service.execute(
        "factory.attach",
        {
            "harness": "claude-test",
            "session_id": "session-1; touch unsafe",
        },
        factory_id=factory["id"],
    )

    assert service.execute(
        "member.open",
        {"id": member["id"]},
        factory_id=factory["id"],
    )["command"] == "claude --resume 'session-1; touch unsafe'"


def test_factory_attach_rejects_duplicate_session(service: Service) -> None:
    factory = service.execute("factory.create", {"name": "alpha"})
    with service.db.transaction() as connection:
        connection.execute(
            """
            INSERT INTO harnesses(
                id, kind, command, args_json, env_allowlist_json, supports_json,
                authority_json, priority, installed, healthy, native_resume_template,
                created_at, updated_at
            ) VALUES (
                'claude-test', 'acp', '/usr/bin/claude-test', '[]', '[]',
                '{"native_resume":true,"native_resume_verified":true}', '{}',
                0, 1, 1, 'claude --resume {session_id}', 'now', 'now'
            )
            """
        )
    service.execute(
        "factory.attach",
        {"harness": "claude-test", "session_id": "session-1"},
        factory_id=factory["id"],
    )

    with pytest.raises(ServiceError, match="already attached"):
        service.execute(
            "factory.attach",
            {"harness": "claude-test", "session_id": "session-1", "handle": "another"},
            factory_id=factory["id"],
        )


def test_message_to_idle_member_is_not_marked_delivered_before_prompt_acceptance(
    service: Service,
) -> None:
    factory = service.execute("factory.create", {"name": "alpha"})
    with service.db.transaction() as connection:
        connection.execute(
            """
            INSERT INTO members(id, factory_id, handle, status, created_at, updated_at)
            VALUES ('member-1', ?, 'member-1', 'idle', 'now', 'now')
            """,
            (factory["id"],),
        )

    message = service.execute(
        "message.send",
        {"to": "member-1", "body": "start the task"},
        factory_id=factory["id"],
    )

    assert message["delivered_at"] is None


def test_retrospective_reports_stage_cycle_durations(service: Service) -> None:
    factory = service.execute("factory.create", {"name": "alpha"})
    task = service.execute("task.create", {"title": "cycle time"})
    history = [
        ("2025-01-01T10:00:00+00:00", "new", "ready"),
        ("2025-01-01T10:00:30+00:00", "ready", "plan"),
        ("2025-01-01T11:00:00+00:00", "plan", "implement"),
    ]
    with service.db.transaction() as connection:
        connection.execute(
            "UPDATE tasks SET created_at = ? WHERE id = ?",
            ("2025-01-01T09:00:00+00:00", task["id"]),
        )
        for timestamp, from_stage, to_stage in history:
            connection.execute(
                """
                INSERT INTO events(factory_id, ts, actor, type, task_id, data_json)
                VALUES (?, ?, 'test', 'task.transitioned', ?, ?)
                """,
                (
                    factory["id"],
                    timestamp,
                    task["id"],
                    json.dumps({"from": from_stage, "to": to_stage}),
                ),
            )

    report = service.execute(
        "retro.generate",
        {"since": "2025-01-01"},
        factory_id=factory["id"],
    )

    assert report["facts"]["stage_transitions"] == {
        "implement": 1,
        "plan": 1,
        "ready": 1,
    }
    assert report["facts"]["stage_cycle_times_seconds"] == {
        "new": {
            "count": 1,
            "average_seconds": 3600.0,
            "min_seconds": 3600.0,
            "max_seconds": 3600.0,
        },
        "plan": {
            "count": 1,
            "average_seconds": 3570.0,
            "min_seconds": 3570.0,
            "max_seconds": 3570.0,
        },
        "ready": {
            "count": 1,
            "average_seconds": 30.0,
            "min_seconds": 30.0,
            "max_seconds": 30.0,
        },
    }


def test_events_are_append_only(service: Service) -> None:
    factory = service.execute("factory.create", {"name": "alpha"})

    with service.db.transaction() as connection:
        event_id = connection.execute(
            "SELECT id FROM events WHERE factory_id = ?", (factory["id"],)
        ).fetchone()["id"]

    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        with service.db.transaction() as connection:
            connection.execute("DELETE FROM events WHERE id = ?", (event_id,))


def test_models_come_from_harnesses_and_roles_can_override(service: Service) -> None:
    add_harness(service, "approved-test", native_resume_verified=True)
    add_harness(service, "other", native_resume_verified=True)
    for operation in ("model.create", "model.update", "model.remove"):
        with pytest.raises(ServiceError):
            service.execute(operation, {"id": "m"})
    service.model_register({"harness_id": "approved-test", "provider_model": "m", "cost_class": "subscription"})
    service.model_register({"harness_id": "other", "provider_model": "o", "cost_class": "subscription"})
    created = service.execute("factory.create", {"name": "ok", "budget_usd": 1})
    fid = created["id"]
    assert service.execute("role.show", {"name": "supervisor"}, factory_id=fid)["selected_harness"] is None
    assert service.execute("harness.default", {"id": "other"}) == {"default_harness": "other"}
    configured = service.execute("role.configure", {"name": "supervisor", "model": "approved-test:m"}, factory_id=fid)
    assert configured["selected_harness"] == "approved-test" and configured["selected_model"] == "approved-test:m"
    with pytest.raises(ServiceError, match="belongs to harness"):
        service.execute("role.configure", {"name": "supervisor", "harness": "other", "model": "approved-test:m"}, factory_id=fid)
    cleared = service.execute("role.configure", {"name": "supervisor", "harness": "default", "model": "default"}, factory_id=fid)
    assert cleared["selected_harness"] is None and cleared["selected_model"] is None
    assert service.execute("harness.default", {"id": "auto"}) == {"default_harness": None}


def test_role_effort_comes_from_harness_and_is_validated(service: Service) -> None:
    add_harness(service, "approved-test", native_resume_verified=True)
    service.model_register({"harness_id": "approved-test", "provider_model": "m", "cost_class": "subscription"})
    with service.db.transaction() as connection:
        connection.execute("UPDATE harnesses SET supports_json = ? WHERE id = 'approved-test'",
                           (json.dumps({"native_resume_verified": True, "native_resume": True, "efforts": {"m": ["low", "high"]}}),))
    fid = service.execute("factory.create", {"name": "e", "budget_usd": 1})["id"]
    service.execute("role.configure", {"name": "supervisor", "model": "approved-test:m"}, factory_id=fid)
    assert service.execute("model.list")[0]["efforts"] == ["low", "high"]
    assert service.execute("role.configure", {"name": "supervisor", "effort": "high"}, factory_id=fid)["selected_effort"] == "high"
    with pytest.raises(ServiceError, match="not offered"):
        service.execute("role.configure", {"name": "supervisor", "effort": "ludicrous"}, factory_id=fid)
    assert service.execute("role.configure", {"name": "supervisor", "model": "default"}, factory_id=fid)["selected_effort"] is None


def test_changing_supervisor_settings_restarts_the_supervisor(service: Service) -> None:
    add_harness(service, "approved-test", native_resume_verified=True)
    service.model_register({"harness_id": "approved-test", "provider_model": "m", "cost_class": "subscription"})
    created = service.execute("factory.create", {"name": "r", "budget_usd": 1})
    fid, first = created["id"], created["bootstrap"]["member_id"]
    assert first
    service.execute("role.configure", {"name": "supervisor", "harness": "approved-test"}, factory_id=fid)
    members = {m["id"]: m for m in service.execute("member.list", factory_id=fid)}
    assert members[first]["status"] == "stopped"
    second = service.execute("factory.show", {"id": fid})["bootstrap"]["member_id"]
    assert second != first and members[second]["harness_id"] == "approved-test"
    service.execute("role.configure", {"name": "supervisor", "harness": "approved-test"}, factory_id=fid)
    assert service.execute("factory.show", {"id": fid})["bootstrap"]["member_id"] == second


def test_failed_supervisor_restart_keeps_the_running_one(service: Service) -> None:
    add_harness(service, "approved-test", native_resume_verified=True)
    add_harness(service, "unverified", native_resume_verified=False)
    created = service.execute("factory.create", {"name": "k", "budget_usd": 1})
    fid, first = created["id"], created["bootstrap"]["member_id"]
    with pytest.raises(ServiceError, match="keeps running"):
        service.execute("role.configure", {"name": "supervisor", "harness": "unverified"}, factory_id=fid)
    members = {m["id"]: m for m in service.execute("member.list", factory_id=fid)}
    assert len(members) == 1 and members[first]["status"] != "stopped"
    assert service.execute("factory.show", {"id": fid})["bootstrap"]["member_id"] == first
    assert service.execute("role.show", {"name": "supervisor"}, factory_id=fid)["selected_harness"] == "unverified"


def test_model_registered_without_provider_gets_the_reported_provider(service: Service) -> None:
    add_harness(service, "approved-test", native_resume_verified=True)
    first = service.model_register({"harness_id": "approved-test", "provider_model": "m", "cost_class": "subscription"})
    again = service.model_register({"harness_id": "approved-test", "provider_model": "m", "provider": "openai", "cost_class": "subscription"})
    assert again["id"] == first["id"] and again["provider"] == "openai"
    assert len(service.execute("model.list")) == 1


def assignment_factory(service):
    service.setup()
    add_harness(service, 'fixture', native_resume_verified=True)
    return service.factory_create({'name': 'assignments', 'bootstrap_supervisor': False})['id']


def assignment_task(service, fid, title):
    task = service.task_create({'title': title, 'acceptance_criteria': ['observable']}, factory_id=fid)['id']
    service.task_transition({'id': task, 'to': 'ready'}, factory_id=fid)
    return task


def test_assignment_lifetime_capacity_and_handoff(service):
    fid = assignment_factory(service)
    first, second = [assignment_task(service, fid, title) for title in ('one', 'two')]
    lead = service.member_spawn({'role': 'team-lead'}, factory_id=fid)
    reserve = service.member_spawn({'role': 'implementer'}, factory_id=fid)
    service.factory_update({'patch': {'concurrency_cap': 1}}, factory_id=fid)
    token = lead['member_token']
    service.execute_member(token, 'task.claim', {'id': first})
    worker = service.execute_member(token, 'member.spawn', {'role': 'implementer', 'task': first})['id']
    assert not service.member_show({'id': lead['id']}, factory_id=fid)['current_task_id']
    assert service.task_show({'id': first}, factory_id=fid)['assignee_id'] == worker
    with pytest.raises(ServiceError, match='another task'):
        service.execute_member(token, 'task.claim', {'id': second, 'assignee': worker})
    with pytest.raises(ServiceError, match='concurrency cap'):
        service.execute_member(token, 'task.claim', {'id': second, 'assignee': reserve['id']})
    with pytest.raises(ServiceError, match='concurrency cap'):
        service.member_spawn({'role': 'implementer', 'task': second}, factory_id=fid)
    assert not service.task_show({'id': second}, factory_id=fid)['assignee_id']
    assert len(service.member_list({}, factory_id=fid)) == 3
    claimed = service.events({'type': 'task.claimed'}, factory_id=fid)
    assert next(event['data'] for event in claimed if event['member_id'] == worker)['assignment_capacity_full']
    for stage in ('plan', 'implement'):
        service.task_transition({'id': first, 'to': stage}, factory_id=fid)
    service.task_transition({'id': first, 'to': 'review'}, member_id=worker, factory_id=fid)
    row = service.member_show({'id': worker}, factory_id=fid)
    assert (row['current_task_id'], row['assignment_task_id'], row['assignment_title']) == (None, first, 'one')
    service.member_stop({'id': worker}, factory_id=fid)
    another = service.execute('member.spawn', {'role': 'implementer', 'task': second}, factory_id=fid)
    assert worker != another['id'] == service.task_show({'id': second}, factory_id=fid)['assignee_id']


def test_stopped_assignment_resumes_with_pinned_member_and_session(service):
    fid = assignment_factory(service)
    task = assignment_task(service, fid, 'fix')
    worker = service.member_spawn({'role': 'implementer', 'task': task}, factory_id=fid)
    for stage in ('plan', 'implement', 'review'):
        service.task_transition({'id': task, 'to': stage}, factory_id=fid,
                                member_id=worker['id'] if stage == 'review' else None)
    with service.db.transaction() as con:
        con.execute("UPDATE members SET session_ref='native-1' WHERE id=?", (worker['id'],))
    service.member_stop({'id': worker['id']}, factory_id=fid)
    reviewer = service.member_spawn({'role': 'reviewer', 'task': task}, factory_id=fid)['id']
    service.finding_add({'task_id': task, 'severity': 'major', 'body': 'fix this'}, factory_id=fid, member_id=reviewer)
    service.task_transition({'id': task, 'to': 'implement'}, factory_id=fid, member_id=reviewer)
    resumed = service.member_spawn({'role': 'implementer', 'task': task}, factory_id=fid)
    assert (resumed['id'], resumed['session_ref'], resumed['status']) == (worker['id'], 'native-1', 'stopped')
    assert 'member_token' not in resumed
    claimed = service.events({'type': 'task.claimed'}, factory_id=fid)
    assert not next(event['data'] for event in claimed if event['member_id'] == worker['id']).get('spawn_assignment')


def test_legacy_multi_task_worker_keeps_bindings_but_cannot_claim_new_work(service):
    fid = assignment_factory(service)
    tasks = [assignment_task(service, fid, title) for title in ('one', 'two', 'three')]
    worker = service.member_spawn({'role': 'implementer', 'task': tasks[0]}, factory_id=fid)['id']
    with service.db.transaction() as con:
        con.execute('DROP TABLE member_assignments')
        con.execute('DELETE FROM schema_migrations WHERE version>=10')
        con.execute("INSERT INTO schema_migrations VALUES(9,'old')")
        service._event(con, fid, 'user', 'task.claimed', task_id=tasks[1], member_id=worker)
    service = Service(Database(service.db.path))
    for task in tasks[:2]:
        assert service.task_claim({'id': task, 'member_id': worker}, factory_id=fid)['assignee_id'] == worker
    with pytest.raises(ServiceError, match='another task'):
        service.task_claim({'id': tasks[2], 'member_id': worker}, factory_id=fid)


def test_failed_assignment_retries_only_with_safe_session(service):
    fid = assignment_factory(service)
    task = assignment_task(service, fid, 'retry')
    request = {'role': 'implementer', 'task': task}
    worker = service.member_spawn(request, factory_id=fid)['id']
    with service.db.transaction() as con:
        service._event(con, fid, 'scheduler', 'member.launch_attempted', member_id=worker)
        con.execute("UPDATE members SET status='failed' WHERE id=?", (worker,))
    with pytest.raises(ServiceError, match='ambiguous'):
        service.member_spawn(request, factory_id=fid)
    with service.db.transaction() as con:
        con.execute("UPDATE members SET session_ref='native-1' WHERE id=?", (worker,))
        con.execute("UPDATE harnesses SET healthy=0 WHERE id='fixture'")
    with pytest.raises(ServiceError, match='unavailable'):
        service.member_spawn(request, factory_id=fid)
    with service.db.transaction() as con:
        con.execute("UPDATE harnesses SET healthy=1 WHERE id='fixture'")
    pending = service.member_spawn(request, factory_id=fid)
    assert (pending['id'], pending['status'], pending['session_ref']) == (worker, 'stopped', 'native-1')


def test_supervisor_releases_only_failed_assignment_and_preserves_task_history(service, tmp_path):
    fid = assignment_factory(service)
    worktree_root = tmp_path / 'factory-worktrees'
    service.factory_update({'patch': {'worktree_root': str(worktree_root)}}, factory_id=fid)
    task = assignment_task(service, fid, 'recover same card')
    supervisor = service.member_spawn({'role': 'supervisor'}, factory_id=fid)
    lead = service.member_spawn({'role': 'team-lead'}, factory_id=fid)
    worker = service.member_spawn({'role': 'implementer', 'task': task}, factory_id=fid)
    reviewer = service.member_spawn({'role': 'reviewer'}, factory_id=fid)
    member_worktree = worktree_root / worker['id']
    member_worktree.mkdir(parents=True)
    (member_worktree / 'partial.txt').write_text('preserve')
    service.task_transition({'id': task, 'to': 'plan'}, factory_id=fid)
    service.task_transition({'id': task, 'to': 'implement'}, factory_id=fid)
    service.evidence_add(
        {'task_id': task, 'kind': 'note', 'ref': 'partial-work', 'summary': 'Preserve this evidence'},
        factory_id=fid,
    )
    with service.db.transaction() as con:
        con.execute("UPDATE members SET session_ref='worker-session' WHERE id=?", (worker['id'],))
        con.execute("UPDATE tasks SET reviewer_id=? WHERE id=?", (reviewer['id'], task))
        service._event(
            con, fid, 'reviewer', 'task.transitioned', task_id=task,
            member_id=reviewer['id'], data={'from': 'review', 'to': 'implement'},
        )
    service.task_block(
        {'id': task, 'on': 'member', 'owner': worker['id'], 'reason': 'worker failed'},
        factory_id=fid,
    )

    with pytest.raises(ServiceError, match='permission denied'):
        service.execute_member(
            reviewer['member_token'], 'task.assignment.release',
            {'id': task, 'expected_member': worker['id']},
        )
    beta = service.factory_create({'name': 'other factory', 'bootstrap_supervisor': False})['id']
    other_task = service.task_create({'title': 'isolated'}, factory_id=beta)['id']
    with pytest.raises(ServiceError, match='not found'):
        service.execute_member(
            supervisor['member_token'], 'task.assignment.release',
            {'id': other_task, 'expected_member': worker['id']},
        )
    live_task = assignment_task(service, fid, 'live member guard')
    live = service.member_spawn({'role': 'implementer', 'task': live_task}, factory_id=fid)
    with pytest.raises(ServiceError, match='only failed or stopped'):
        service.execute_member(
            supervisor['member_token'], 'task.assignment.release',
            {'id': live_task, 'expected_member': live['id']},
        )

    with service.db.transaction() as con:
        con.execute("UPDATE members SET status='failed' WHERE id=?", (worker['id'],))
    with pytest.raises(ServiceError, match='no longer assigned'):
        service.execute_member(
            supervisor['member_token'], 'task.assignment.release',
            {'id': task, 'expected_member': 'wrong-member'},
        )
    released = service.execute_member(
        supervisor['member_token'], 'task.assignment.release',
        {'id': task, 'expected_member': worker['id'], 'clear_member_wait': service.task_show({'id': task}, factory_id=fid)['blocker_plan']['event_id']},
    )
    assert (released['state'], released['stage'], released['assignee_id']) == (
        'in_progress', 'implement', None,
    )
    with service.db.connect() as con:
        old_member = con.execute(
            "SELECT status, session_ref, current_task_id FROM members WHERE id=?", (worker['id'],)
        ).fetchone()
        assert tuple(old_member) == ('failed', 'worker-session', None)
        assert con.execute(
            "SELECT 1 FROM member_assignments WHERE member_id=? AND task_id=?", (worker['id'], task)
        ).fetchone() is not None
        assert con.execute(
            "SELECT 1 FROM evidence WHERE task_id=? AND ref='partial-work'", (task,)
        ).fetchone()
    assert (member_worktree / 'partial.txt').read_text() == 'preserve'
    with pytest.raises(ServiceError, match='no longer assigned'):
        service.execute_member(
            supervisor['member_token'], 'task.assignment.release',
            {'id': task, 'expected_member': worker['id']},
        )
    with pytest.raises(ServiceError, match='independent reviewer'):
        service.task_claim({'id': task, 'member_id': reviewer['id']}, factory_id=fid)
    assert service.task_show({'id': task}, factory_id=fid)['reviewer_id'] == reviewer['id']
    replacement = service.execute_member(
        lead['member_token'], 'member.spawn',
        {'role': 'implementer', 'task': task},
    )
    assert replacement['id'] != worker['id']
    assert service.task_show({'id': task}, factory_id=fid)['assignee_id'] == replacement['id']
    released_event = service.events({'type': 'task.assignment_released'}, factory_id=fid)
    assert len(released_event) == 1
    assert released_event[0]['task_id'] == task
    assert released_event[0]['data'] == {'expected_member': worker['id'], 'unblocked': True}


def test_assignment_release_preserves_non_member_blockers_and_requires_exact_owner(service):
    fid = assignment_factory(service)
    task = assignment_task(service, fid, 'preserve other blocker')
    supervisor = service.member_spawn({'role': 'supervisor'}, factory_id=fid)
    worker = service.member_spawn({'role': 'implementer', 'task': task}, factory_id=fid)
    other_owner = service.member_spawn({'role': 'implementer'}, factory_id=fid)
    service.task_transition({'id': task, 'to': 'plan'}, factory_id=fid)
    service.task_transition({'id': task, 'to': 'implement'}, factory_id=fid)
    service.task_block(
        {'id': task, 'on': 'member', 'owner': other_owner['id'], 'reason': 'other member follow-up'},
        factory_id=fid,
    )
    with service.db.transaction() as con:
        con.execute("UPDATE members SET status='failed' WHERE id=?", (worker['id'],))
    stale_wait = service.task_show({'id': task}, factory_id=fid)['blocker_plan']['event_id']
    service.task_block({'id': task, 'on': 'member', 'owner': supervisor['id'], 'reason': 'other member follow-up'}, factory_id=fid)
    with pytest.raises(ServiceError, match='expected member wait'):
        service.execute_member(supervisor['member_token'], 'task.assignment.release',
                               {'id': task, 'expected_member': worker['id'], 'clear_member_wait': stale_wait})
    released = service.execute_member(
        supervisor['member_token'], 'task.assignment.release',
        {'id': task, 'expected_member': worker['id']},
    )
    assert (released['state'], released['blocked_on'], released['blocked_reason']) == (
        'blocked', 'member', 'other member follow-up',
    )
    assert released['assignee_id'] is None
    blocker = service.events({'type': 'task.blocked'}, factory_id=fid)[0]
    assert blocker['data']['owner'] == supervisor['id']


def test_coordinators_and_worker_slots_are_separate(service):
    fid = assignment_factory(service)
    service.factory_update({'patch': {'concurrency_cap': 1}}, factory_id=fid)
    task = assignment_task(service, fid, 'bounded')
    supervisor = service.member_spawn({'role': 'supervisor'}, factory_id=fid)
    lead = service.member_spawn({'role': 'team-lead'}, factory_id=fid)
    worker = service.execute_member(lead['member_token'], 'member.spawn', {'role': 'implementer', 'task': task})
    assert {row['id'] for row in service.member_list({}, factory_id=fid)} == {supervisor['id'], lead['id'], worker['id']}
    for role in ('team-lead', 'supervisor'):
        with pytest.raises(ServiceError, match='concurrency cap'):
            service.member_spawn({'role': role}, factory_id=fid)


def test_direct_gate_work_consuming_last_slot_marks_capacity(service):
    fid = assignment_factory(service)
    service.pipeline_set({'stages': ['new', 'review', 'verify', 'done']}, factory_id=fid)
    task = service.task_create({'title': 'gate'}, factory_id=fid)['id']
    service.task_transition({'id': task, 'to': 'review'}, factory_id=fid)
    service.factory_update({'patch': {'concurrency_cap': 1}}, factory_id=fid)
    worker = service.member_spawn({'role': 'reviewer'}, factory_id=fid)
    service.execute_member(worker['member_token'], 'task.transition', {'id': task, 'to': 'verify'})
    event, = service.events({'type': 'member.assignment_bound'}, factory_id=fid)
    assert (event['member_id'], event['task_id'], event['data']) == (worker['id'], task, {'assignment_capacity_full': True})


def test_coordinator_links_done_child_and_reconciles_exact_gate_evidence_without_moving_parent(service):
    fid = assignment_factory(service)
    service.factory_update({'patch': {'concurrency_cap': 32}}, factory_id=fid)
    spawn = lambda role, task=None: service.member_spawn({'role': role, **({'task': task} if task else {})}, factory_id=fid)
    supervisor, lead = spawn('supervisor'), spawn('team-lead')
    sup, boss, call = supervisor['member_token'], lead['member_token'], service.execute_member
    sha, old_sha = 'cfc7c4e00a5408f7f632944d1ce241c7f04421f38e565d89d45a37b2235955c2', 'a' * 64

    def implementing(title):
        task = service.task_create({'title': title, 'acceptance_criteria': ['ok']}, factory_id=fid)['id']
        for stage in ('ready', 'plan', 'implement'):
            call(boss, 'task.transition', {'id': task, 'to': stage})
        return task

    def evidence(task, member, text):
        return service.evidence_add({'task_id': task, 'kind': 'gate', 'ref': 'artifact', 'summary': text},
                                    factory_id=fid, actor=member['id'], member_id=member['id'])['id']

    parent = implementing('design parent')
    obsolete = {}
    for role, following in [('implementer', 'review'), ('reviewer', 'verify'), ('verifier', 'integrate')]:
        obsolete[role] = spawn(role, parent)
        call(obsolete[role]['member_token'], 'task.transition', {'id': parent, 'to': following})
    integrator = spawn('integrator', parent)
    service.member_stop({'id': integrator['id']}, factory_id=fid)
    call(sup, 'task.assignment.release', {'id': parent, 'expected_member': integrator['id']})

    child = implementing('single repository child')
    worker = spawn('implementer', child)
    call(worker['member_token'], 'task.transition', {'id': child, 'to': 'review'})
    reviewer = spawn('reviewer', child)
    failed_review = evidence(child, reviewer, f'revision 11 sha256 {old_sha} fails')
    premature = evidence(child, reviewer, f'revision 13 sha256 {sha} preview')
    call(reviewer['member_token'], 'finding.add', {'task_id': child, 'severity': 'major', 'body': 'revision 11 fails'})
    call(reviewer['member_token'], 'task.transition', {'id': child, 'to': 'implement'})
    call(worker['member_token'], 'task.transition', {'id': child, 'to': 'review'})
    review = evidence(child, reviewer, f'revision 13 SHA256 {sha} passes independent review')
    by_lead = evidence(child, lead, f'revision 13 sha256 {sha} relayed')
    unnamed = evidence(child, reviewer, 'revision 13 passes')
    early_decision = service.decision_record({'question': 'Accept?', 'answer': 'yes', 'scope': 'task', 'task_id': child},
                                             factory_id=fid)['id']
    call(reviewer['member_token'], 'task.transition', {'id': child, 'to': 'verify'})
    verifier = spawn('verifier', child)
    verify = evidence(child, verifier, f'fresh verify of revision 13 sha256 {sha}')
    args = lambda **change: {'task_id': parent, 'child': child, 'sha256': sha, 'review': review, 'verify': verify,
                             'decision': approval, 'revision': '13', **change}
    approval = early_decision
    call(boss, 'task.link', {'id': child, 'parent_id': parent})
    with pytest.raises(ServiceError, match='must be done'):
        call(boss, 'evidence.reconcile', args())
    call(boss, 'task.link', {'id': child, 'expected_parent_id': parent})
    assert service.task_show({'id': child}, factory_id=fid)['parent_id'] is None
    call(verifier['member_token'], 'task.transition', {'id': child, 'to': 'integrate'})
    call(spawn('integrator', child)['member_token'], 'task.transition', {'id': child, 'to': 'done'})
    late = evidence(child, reviewer, f'revision 14 sha256 {sha} added after the gates')
    by_member = call(boss, 'decision.record', {'question': 'Accept?', 'answer': 'yes', 'scope': 'task', 'task_id': child})['id']
    approval = service.decision_record({'question': 'Accept revision 13?', 'answer': 'approved', 'scope': 'task',
                                        'task_id': child}, factory_id=fid)['id']
    elsewhere = service.decision_record({'question': 'Other?', 'answer': 'yes', 'scope': 'task',
                                         'task_id': implementing('unrelated')}, factory_id=fid)['id']
    before = service.task_show({'id': parent}, factory_id=fid)

    with pytest.raises(ServiceError, match='child task not found'):
        call(sup, 'evidence.reconcile', args())
    for token in (worker['member_token'], obsolete['reviewer']['member_token']):
        with pytest.raises(ServiceError, match='permission denied'):
            call(token, 'task.link', {'id': child, 'parent_id': parent})
        with pytest.raises(ServiceError, match='permission denied'):
            call(token, 'evidence.reconcile', args())
    with pytest.raises(ServiceError, match='expected parent does not match'):
        call(boss, 'task.link', {'id': child, 'parent_id': parent, 'expected_parent_id': 'task_stale'})
    other = service.factory_create({'name': 'other factory', 'bootstrap_supervisor': False})['id']
    foreign = service.task_create({'title': 'foreign'}, factory_id=other)['id']
    with pytest.raises(ServiceError, match='parent task not found'):
        call(boss, 'task.link', {'id': child, 'parent_id': foreign})
    with pytest.raises(ServiceError, match='task not found'):
        call(service.member_spawn({'role': 'supervisor'}, factory_id=other)['member_token'], 'task.link',
             {'id': child, 'parent_id': parent})
    with pytest.raises(ServiceError, match='own parent or ancestor'):
        call(boss, 'task.link', {'id': child, 'parent_id': child})
    linked = call(sup, 'task.link', {'id': child, 'parent_id': parent})
    assert (linked['parent_id'], linked['state']) == (parent, 'done')
    with pytest.raises(ServiceError, match='own parent or ancestor'):
        call(boss, 'task.link', {'id': parent, 'parent_id': child})
    with pytest.raises(ServiceError, match='expected parent does not match'):
        call(boss, 'task.link', {'id': child, 'parent_id': parent})
    event = service.events({'type': 'task.linked'}, factory_id=fid)[0]
    assert (event['actor'], event['task_id'], event['data']) == (
        supervisor['id'], child, {'parent_id': parent, 'previous_parent_id': None})
    assert service.task_show({'id': parent}, factory_id=fid) == before

    for change, refusal in [
        ({'review': failed_review}, 'review evidence does not name sha256'),
        ({'review': unnamed}, 'review evidence does not name sha256'),
        ({'review': premature}, 'review evidence is stale'),
        ({'review': late}, 'recorded after the child task left its last review stage'),
        ({'review': by_lead}, "not recorded by the child task's review gate owner"),
        ({'review': verify}, "not recorded by the child task's review gate owner"),
        ({'verify': review}, "not recorded by the child task's verify gate owner"),
        ({'review': 'evid_missing'}, 'review evidence not found on the child task'),
        ({'sha256': sha.upper()}, 'sha256 must be'),
        ({'sha256': old_sha}, 'does not name sha256'),
        ({'decision': by_member}, 'not recorded by the operator'),
        ({'decision': early_decision}, 'decision is stale'),
        ({'decision': elsewhere}, 'task decision not found'),
        ({'child': parent}, 'child task not found'),
        ({'revision': 'thirteen please'}, 'revision must be'),
    ]:
        with pytest.raises(ServiceError, match=refusal):
            call(sup, 'evidence.reconcile', args(**change))
    with pytest.raises(ServiceError, match='gate owner of the child cannot reconcile'):
        service.evidence_reconcile(args(), factory_id=fid, member_id=reviewer['id'])
    assert not [item for item in service.events({'type': 'evidence.added'}, factory_id=fid) if item['task_id'] == parent]

    record = call(boss, 'evidence.reconcile', args())
    assert (record['task_id'], record['kind'], record['ref'], record['member_id']) == (
        parent, 'reconciled', f'{child}@sha256:{sha}', lead['id'])
    assert all(item in record['summary'] for item in (review, verify, approval, 'revision 13', 'own gates still apply'))
    event = service.events({'type': 'evidence.added'}, factory_id=fid)[0]
    assert event['data'] == {'evidence_id': record['id'], 'reconciled': {
        'child': child, 'sha256': sha, 'revision': '13', 'review': review, 'verify': verify, 'decision': approval}}
    with pytest.raises(ServiceError, match='already reconciled'):
        call(sup, 'evidence.reconcile', args())
    after = service.task_show({'id': parent}, factory_id=fid)
    assert {key: after[key] for key in before if key != 'evidence'} == {key: before[key] for key in before if key != 'evidence'}
    assert (after['stage'], after['state'], after['assignee_id'], after['reviewer_id'], after['verifier_id']) == (
        'integrate', 'in_progress', None, obsolete['reviewer']['id'], obsolete['verifier']['id'])
    with pytest.raises(ServiceError, match='permission denied'):
        call(boss, 'task.transition', {'id': parent, 'to': 'done'})
    with pytest.raises(ServiceError, match='permission denied'):
        call(sup, 'task.transition', {'id': parent, 'to': 'done'})
    finisher = spawn('integrator', parent)
    assert call(finisher['member_token'], 'task.transition', {'id': parent, 'to': 'done'})['state'] == 'done'
    with pytest.raises(ServiceError, match='unfinished task'):
        call(sup, 'evidence.reconcile', args(sha256=old_sha))


def test_supervisor_completes_released_parent_implementation_only_with_operator_approval_for_that_card(service):
    fid = assignment_factory(service)
    service.policy_set({'key': 'autonomy', 'value': 'ask'}, factory_id=fid)
    service.factory_update({'patch': {'concurrency_cap': 32}}, factory_id=fid)
    spawn = lambda role, task=None: service.member_spawn({'role': role, **({'task': task} if task else {})}, factory_id=fid)
    supervisor, lead = spawn('supervisor'), spawn('team-lead')
    sup, call = supervisor['member_token'], service.execute_member

    def planned(title, parent=None):
        task = service.task_create({'title': title, 'acceptance_criteria': ['ok'], 'parent_id': parent}, factory_id=fid)['id']
        for stage in ('ready', 'plan'):
            call(lead['member_token'], 'task.transition', {'id': task, 'to': stage})
        return task

    def implementing(task):
        call(lead['member_token'], 'task.transition', {'id': task, 'to': 'implement'})
        return task

    def finish(task):
        owners = {}
        for role, following in [('implementer', 'review'), ('reviewer', 'verify'),
                                ('verifier', 'integrate'), ('integrator', 'done')]:
            owners[role] = spawn(role, task)
            call(owners[role]['member_token'], 'task.transition', {'id': task, 'to': following})
        return owners

    parent = planned('assess several repositories')
    early_task = implementing(planned('finished before the parent was implemented', parent))
    finish(early_task)
    implementing(parent)
    old = spawn('implementer', parent)
    call(old['member_token'], 'task.block', {'id': parent, 'on': 'task', 'reason': 'await the child assessment'})
    service.member_stop({'id': old['id']}, factory_id=fid)
    args = lambda **change: {'id': parent, 'child': child, 'expected_member': old['id'], 'reason': 'no implementer may relaunch', **change}
    child = implementing(planned('assess one repository', parent))
    with pytest.raises(ServiceError, match='must be unblocked'):
        call(sup, 'task.implementation.complete', args())
    call(lead['member_token'], 'task.unblock', {'id': parent})
    with pytest.raises(ServiceError, match='has an owner'):
        call(sup, 'task.implementation.complete', args())
    call(lead['member_token'], 'task.block', {'id': parent, 'on': 'task', 'reason': 'hold'})
    call(sup, 'task.assignment.release', {'id': parent, 'expected_member': old['id']})
    assert service.task_show({'id': parent}, factory_id=fid)['state'] == 'blocked'
    with pytest.raises(ServiceError, match='must be unblocked'):
        call(sup, 'task.implementation.complete', args())
    call(lead['member_token'], 'task.unblock', {'id': parent})
    with pytest.raises(ServiceError, match='distinct implementer, reviewer and verifier'):
        call(sup, 'task.implementation.complete', args())
    owners = finish(child)

    stale = planned('released before implementing')
    early_worker = spawn('implementer', stale)
    service.member_stop({'id': early_worker['id']}, factory_id=fid)
    call(sup, 'task.assignment.release', {'id': stale, 'expected_member': early_worker['id']})
    implementing(stale)
    stale_child = implementing(planned('child of the stale release', stale))
    finish(stale_child)
    with pytest.raises(ServiceError, match='not the last released implementer'):
        call(sup, 'task.implementation.complete', args(id=stale, child=stale_child, expected_member=early_worker['id']))

    for token in (owners['reviewer']['member_token'], owners['implementer']['member_token']):
        with pytest.raises(ServiceError, match='permission denied'):
            call(token, 'task.implementation.complete', args())
    with pytest.raises(ServiceError, match='permission denied'):
        service.execute('task.implementation.complete', args(), factory_id=fid)
    with pytest.raises(ServiceError, match='not the last released implementer'):
        call(sup, 'task.implementation.complete', args(expected_member=owners['implementer']['id']))
    unrelated_task = implementing(planned('not a child'))
    finish(unrelated_task)
    with pytest.raises(ServiceError, match='child task not found'):
        call(sup, 'task.implementation.complete', args(child=unrelated_task))
    with pytest.raises(ServiceError, match='finished before'):
        call(sup, 'task.implementation.complete', args(child=early_task))
    with pytest.raises(ServiceError, match='required'):
        call(sup, 'task.implementation.complete', args(reason=' '))
    other = service.factory_create({'name': 'other factory', 'bootstrap_supervisor': False})['id']
    foreign = service.member_spawn({'role': 'supervisor'}, factory_id=other)
    with pytest.raises(ServiceError, match='task not found'):
        call(foreign['member_token'], 'task.implementation.complete', args())
    with pytest.raises(ServiceError, match='bound to another task'):
        service.task_claim({'id': parent, 'member_id': owners['implementer']['id']}, factory_id=fid)

    assert not [entry for entry in service.inbox_list({'all': True}, factory_id=fid) if entry['kind'] == 'approval']
    op, before = 'task.implementation.complete', service.task_show({'id': parent}, factory_id=fid)
    request = call(sup, op, args())
    assert request['status'] == 'approval_required' and call(sup, op, args()) == request
    assert service.task_show({'id': parent}, factory_id=fid) == before
    item = [entry for entry in service.inbox_list({}, factory_id=fid) if entry['id'] == request['approval']][0]
    assert (item['kind'], item['status'], item['details']['card'], item['details']['child']) == ('approval', 'open', parent, child)
    with pytest.raises(ServiceError, match='has not approved'):
        call(sup, op, args(approval=request['approval']))
    with pytest.raises(ServiceError, match='approval not found'):
        call(sup, op, args(approval='approval_missing'))
    for token in (sup, lead['member_token']):
        with pytest.raises(ServiceError, match='not available to members'):
            call(token, 'inbox.approve', {'id': request['approval']})
    with pytest.raises(ServiceError, match='approved or rejected'):
        service.inbox_answer({'id': request['approval'], 'answer': 'yes'}, factory_id=fid)

    # An approval for another card, or for an earlier release of this card, does not carry over.
    sibling = implementing(planned('second released card'))
    sibling_worker = spawn('implementer', sibling)
    service.member_stop({'id': sibling_worker['id']}, factory_id=fid)
    call(sup, 'task.assignment.release', {'id': sibling, 'expected_member': sibling_worker['id']})
    sibling_child = implementing(planned('child of the second card', sibling))
    finish(sibling_child)
    sibling_args = {'id': sibling, 'child': sibling_child, 'expected_member': sibling_worker['id'], 'reason': 'second card'}
    other_card = call(sup, op, sibling_args)['approval']
    service.inbox_approve({'id': other_card}, factory_id=fid)
    with pytest.raises(ServiceError, match='different card'):
        call(sup, op, args(approval=other_card))
    rejected = service.inbox_reject({'id': request['approval']}, factory_id=fid)['id']
    with pytest.raises(ServiceError, match='has not approved'):
        call(sup, op, args(approval=rejected))
    stale = call(sup, op, args())['approval']
    assert stale != rejected
    replacement = spawn('implementer', parent)
    with pytest.raises(ServiceError, match='card changed since this request'):
        service.inbox_approve({'id': stale}, factory_id=fid)
    service.member_stop({'id': replacement['id']}, factory_id=fid)
    call(sup, 'task.assignment.release', {'id': parent, 'expected_member': replacement['id']})
    with pytest.raises(ServiceError, match='card changed since this request'):
        service.inbox_approve({'id': stale}, factory_id=fid)
    args = lambda **change: {'id': parent, 'child': child, 'expected_member': replacement['id'],
                             'reason': 'no implementer may relaunch', **change}
    with pytest.raises(ServiceError, match='approval is stale'):
        call(sup, op, args(approval=stale))
    approval = call(sup, op, args())['approval']
    assert approval not in (stale, rejected)
    assert service.inbox_approve({'id': approval}, factory_id=fid)['status'] == 'approved'
    assert service.task_show({'id': parent}, factory_id=fid)['stage'] == 'implement'
    with pytest.raises(ServiceError, match='permission denied'):
        call(owners['reviewer']['member_token'], op, args(approval=approval))
    with pytest.raises(ServiceError, match='not the last released implementer'):
        call(sup, op, args(approval=approval, expected_member=old['id']))

    moved = call(sup, op, args(approval=approval))
    assert (moved['stage'], moved['state'], moved['assignee_id'], moved['implementer_id'], moved['reviewer_id'],
            moved['verifier_id']) == ('review', 'in_progress', None, None, None, None)
    assert (moved['title'], moved['acceptance_criteria']) == (before['title'], before['acceptance_criteria'])
    event = service.events({'type': 'task.transitioned'}, factory_id=fid)[0]
    assert (event['actor'], event['task_id'], event['member_id']) == (supervisor['id'], parent, None)
    assert event['data'] == {'from': 'implement', 'to': 'review', 'note': 'no implementer may relaunch',
                             'implementation_from_child': child, 'released_member': replacement['id'], 'approval': approval}
    assert [item['member_id'] for item in service.events({'type': 'task.assignment_released'}, factory_id=fid)
            if item['task_id'] == parent] == [replacement['id'], old['id']]
    with pytest.raises(ServiceError, match='already used'):
        call(sup, op, args(approval=approval))
    with pytest.raises(ServiceError, match='implement stage'):
        call(sup, op, args())
    used = [entry for entry in service.inbox_list({'all': True}, factory_id=fid) if entry['id'] == approval][0]
    assert (used['status'], used['details']['used_event']) == ('approved', event['id'])
    assert service.task_show({'id': sibling}, factory_id=fid)['stage'] == 'implement'
    service.pipeline_set({'stages': ['new', 'ready', 'plan', 'implement', 'verify', 'review', 'integrate', 'done']},
                         factory_id=fid)
    with pytest.raises(ServiceError, match='review stage does not directly follow implement'):
        call(sup, op, {**sibling_args, 'approval': other_card})
    with pytest.raises(ServiceError, match='review stage does not directly follow implement'):
        call(sup, op, sibling_args)
    assert service.task_show({'id': sibling}, factory_id=fid)['stage'] == 'implement'
    service.pipeline_set({'stages': ['new', 'ready', 'plan', 'implement', 'review', 'verify', 'integrate', 'done']},
                         factory_id=fid)

    for role, refusal in (('implementer', 'may not own stage'), ('reviewer', 'bound to another task')):
        with pytest.raises(ServiceError, match=refusal):
            service.task_claim({'id': parent, 'member_id': owners[role]['id']}, factory_id=fid)
    with pytest.raises(ServiceError, match='independent reviewer member is required'):
        service.task_transition({'id': parent, 'to': 'verify'}, factory_id=fid)
    reviewer = spawn('reviewer', parent)
    call(reviewer['member_token'], 'task.transition', {'id': parent, 'to': 'verify'})
    with pytest.raises(ServiceError, match='different members'):
        service.task_transition({'id': parent, 'to': 'integrate', 'actor_member_id': reviewer['id']}, factory_id=fid)
    verifier = spawn('verifier', parent)
    done = call(verifier['member_token'], 'task.transition', {'id': parent, 'to': 'integrate'})
    assert (done['stage'], done['reviewer_id'], done['verifier_id']) == ('integrate', reviewer['id'], verifier['id'])


def test_assignee_reads_only_operator_approved_original_messages_bound_to_its_task_or_children(service):
    fid = assignment_factory(service)
    service.policy_set({'key': 'autonomy', 'value': 'ask'}, factory_id=fid)
    service.factory_update({'patch': {'concurrency_cap': 32}}, factory_id=fid)
    spawn = lambda role, task=None, factory=fid: service.member_spawn({'role': role, **({'task': task} if task else {})}, factory_id=factory)
    call = service.execute_member
    lead = spawn('team-lead')
    parent, other = assignment_task(service, fid, 'integrate the revision'), assignment_task(service, fid, 'unrelated card')
    child = service.task_create({'title': 'review the revision', 'acceptance_criteria': ['ok'], 'parent_id': parent}, factory_id=fid)['id']
    grandchild = service.task_create({'title': 'nested', 'acceptance_criteria': ['ok'], 'parent_id': child}, factory_id=fid)['id']
    owner, reviewer, outsider = spawn('integrator', parent), spawn('reviewer'), spawn('integrator', other)
    token, send = owner['member_token'], lambda sender, to, body, task=None: call(
        sender['member_token'], 'message.send', {'to': to, 'body': body, **({'task_id': task} if task else {})})
    review = send(reviewer, lead['id'], '  Review of revision 13:\n\n  approved, exact text.  ', child)
    handoff = send(lead, owner['id'], 'Accessibility handoff', parent)
    unlinked, foreign = send(reviewer, lead['id'], 'no task'), send(reviewer, lead['id'], 'other card', other)
    nested = send(reviewer, lead['id'], 'too deep', grandchild)
    to_user = service.message_send({'to': 'user', 'body': 'for the operator', 'task_id': parent}, factory_id=fid, member_id=lead['id'], actor=lead['id'])
    chat = service.message_send({'to': owner['id'], 'body': 'operator chat', 'task_id': parent}, factory_id=fid)
    pairs = [{'task': child, 'id': review['id']}, {'task': parent, 'id': handoff['id']}]
    args = lambda **change: {'task_id': parent, 'messages': pairs, **change}
    snapshot = lambda: [service.message_list({}, factory_id=fid), service.execute('events', {}, factory_id=fid),
                        service.inbox_list({'all': True}, factory_id=fid)]

    before = snapshot()
    for message, source in [(unlinked, parent), (foreign, other), (foreign, parent), (nested, grandchild), (to_user, parent),
                            (chat, parent), (review, parent), (handoff, child), ({'id': 'msg_missing'}, parent)]:
        with pytest.raises(ServiceError, match=f"receipt not available: {message['id']}"):
            call(token, 'message.receipt', args(messages=[{'task': source, 'id': message['id']}]))
    for bad in ([], [{'id': review['id']}], [{'task': child, 'id': review['id'], 'body': 'x'}], pairs + pairs[:1], 'all',
                [{'task': child, 'id': review['id']}] * 21):
        with pytest.raises(ServiceError, match='required|named once'):
            call(token, 'message.receipt', args(messages=bad))
    with pytest.raises(ServiceError, match='invalid member operation fields'):
        call(token, 'message.receipt', args(member='x'))
    for stranger in (lead, reviewer, outsider):
        with pytest.raises(ServiceError, match='permission denied'):
            call(stranger['member_token'], 'message.receipt', args())
    with pytest.raises(ServiceError, match='permission denied'):
        call(token, 'message.receipt', args(task_id=child))
    with pytest.raises(ServiceError, match='permission denied'):
        service.execute('message.receipt', args(), factory_id=fid)
    assert snapshot() == before

    request = call(token, 'message.receipt', args())
    assert request['status'] == 'approval_required' and call(token, 'message.receipt', args(messages=pairs[::-1])) == request
    [item] = [entry for entry in service.inbox_list({'all': True}, factory_id=fid) if entry['kind'] == 'approval']
    assert item['id'] == request['approval'] and review['id'] in item['why'] and owner['id'] in item['why']
    assert service.message_list({}, factory_id=fid) == before[0]
    approved = args(approval=request['approval'])
    with pytest.raises(ServiceError, match='has not approved'):
        call(token, 'message.receipt', approved)
    with pytest.raises(ServiceError, match='approved or rejected'):
        service.inbox_answer({'id': request['approval'], 'answer': 'yes'}, factory_id=fid)
    with pytest.raises(ServiceError, match='does not match'):
        call(token, 'message.receipt', args(messages=pairs[:1], approval=request['approval']))
    with pytest.raises(ServiceError, match='approval not found'):
        call(token, 'message.receipt', args(approval='approval_missing'))
    service.inbox_approve({'id': request['approval']}, factory_id=fid)
    assert call(token, 'message.receipt', args()) == {'status': 'approved', 'approval': request['approval']}

    before = snapshot()
    result = call(token, 'message.receipt', approved)
    assert snapshot() == before
    sent = {event['data']['message_id']: event for event in service.execute('events', {'type': 'message.sent'}, factory_id=fid)}
    stored = {row['id']: row for row in before[0]}
    assert result['task'] == parent and result['approval'] == request['approval']
    assert {entry['id']: entry for entry in result['receipts']} == {
        message['id']: {
            'id': message['id'], 'task_id': task, 'body': stored[message['id']]['body'],
            'from': {'member_id': sender['id'], 'handle': sender['handle'], 'role': sender_role},
            'to': {'member_id': recipient['id'], 'handle': recipient['handle'], 'role': recipient_role},
            'created_at': message['created_at'], 'delivered_at': stored[message['id']]['delivered_at'], 'acknowledged_at': None,
            'provenance': {'event_id': sent[message['id']]['id'], 'type': 'message.sent',
                           'ts': sent[message['id']]['ts'], 'actor': sender['id']},
        } for message, task, sender, sender_role, recipient, recipient_role in [
            (review, child, reviewer, 'reviewer', lead, 'team-lead'), (handoff, parent, lead, 'team-lead', owner, 'integrator')]
    }
    assert stored[review['id']]['body'] == 'Review of revision 13:\n\n  approved, exact text.'

    for message, source in [(foreign, other), (unlinked, parent)]:
        with pytest.raises(ServiceError, match='receipt not available'):
            call(token, 'message.receipt', args(messages=pairs + [{'task': source, 'id': message['id']}], approval=request['approval']))
    with pytest.raises(ServiceError, match='does not match'):
        call(token, 'message.receipt', args(messages=pairs[1:], approval=request['approval']))
    for stranger in (lead, outsider):
        with pytest.raises(ServiceError, match='permission denied'):
            call(stranger['member_token'], 'message.receipt', approved)
    beta = service.factory_create({'name': 'elsewhere', 'bootstrap_supervisor': False})['id']
    beta_task = assignment_task(service, beta, 'same shape elsewhere')
    with pytest.raises(ServiceError, match='permission denied'):
        call(spawn('integrator', beta_task, beta)['member_token'], 'message.receipt', approved)

    # A row whose task no longer matches its append-only send event is refused.
    with service.db.transaction() as connection:
        connection.execute('UPDATE messages SET task_id=? WHERE id=?', (parent, foreign['id']))
    with pytest.raises(ServiceError, match='receipt not available'):
        call(token, 'message.receipt', args(messages=[{'task': parent, 'id': foreign['id']}]))

    # The grant follows the assignment: a replaced assignee keeps nothing and the next one starts over.
    supervisor = spawn('supervisor')['member_token']

    def replace(member):
        service.member_stop({'id': member['id']}, factory_id=fid)
        call(supervisor, 'task.assignment.release', {'id': parent, 'expected_member': member['id']})
        return spawn('integrator', parent)

    successor = replace(owner)
    with pytest.raises(ServiceError, match='revoked'):
        call(token, 'message.receipt', approved)
    with pytest.raises(ServiceError, match='does not match'):
        call(successor['member_token'], 'message.receipt', approved)
    stale = call(successor['member_token'], 'message.receipt', args())['approval']
    assert stale != request['approval']
    successor = replace(successor)
    with pytest.raises(ServiceError, match='assignment changed'):
        service.inbox_approve({'id': stale}, factory_id=fid)
    with service.db.transaction() as connection:
        connection.execute("UPDATE tasks SET state='done' WHERE id=?", (parent,))
    with pytest.raises(ServiceError, match='permission denied'):
        call(successor['member_token'], 'message.receipt', args())
