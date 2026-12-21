import asyncio
from datetime import datetime, UTC, timedelta
from pathlib import Path
from unittest.mock import patch

import pytest

from test_daemon import command, daemon
from test_dispatch import factory
from test_scheduler import make_repository
from xpedtr.db import Database
from xpedtr.dispatch import dispatch_ready
from xpedtr.health import (
    dispatch_investigations,
    reconcile,
    record_failure,
)
from xpedtr.service import Service, ServiceError
from xpedtr.scheduler import Scheduler


def test_dead_end_alert_survives_ten_passes_and_daemon_restart(daemon, tmp_path):
    env, start = daemon
    service = Service(Database(Path(env["XPEDTR_HOME"]) / "factory.db"))
    service.setup()
    fid = service.factory_create(
        {
            "name": "demo",
            "repos": [str(make_repository(tmp_path / "repo"))],
            "bootstrap_supervisor": False,
        }
    )["id"]
    for i in range(12):
        task = service.task_create({"title": f"Wait {i}"}, factory_id=fid)
        service.task_block(
            {"id": task["id"], "on": "external", "reason": "Needs evidence"},
            factory_id=fid,
        )
    with service.db.transaction() as con:
        for role, mid, status in [
            ("supervisor", "sup", "failed"),
            ("team-lead", "lead", "stopped"),
        ]:
            con.execute(
                """INSERT INTO members(id, factory_id, handle, role_id, status, created_at, updated_at)
                SELECT ?,factory_id,?,id,?,'now','now' FROM roles WHERE factory_id=? AND name=? AND active=1""",
                (mid, mid, status, fid, role),
            )
        con.execute(
            "UPDATE factory_bootstrap SET member_id='sup' WHERE factory_id=?", (fid,)
        )
        service._event(
            con,
            fid,
            "scheduler",
            "member.failed",
            member_id="sup",
            data={"reason": "fixture"},
        )
    msg = service.message_send(
        {"to": "sup", "body": "The factory needs a decision."},
        factory_id=fid,
        member_id="lead",
    )
    assert service.inbox_list({}, factory_id=fid) == []
    process, _ = start()
    items = command(env, "inbox", "list")
    assert (
        len(items) == 1 and items[0]["details"]["incident"] == "supervisor_unavailable"
    )
    assert items[0]["details"]["failure_reason"] == "fixture"
    for _ in range(10):
        reconcile(service)
    process.terminate()
    process.communicate(timeout=10)
    start()
    assert [i["id"] for i in command(env, "inbox", "list")] == [items[0]["id"]]
    with service.db.connect() as con:
        assert con.execute(
            "SELECT delivered_at,acknowledged_at FROM messages WHERE id=?", (msg["id"],)
        ).fetchone()[:] == (None, None)
        assert (
            con.execute(
                "SELECT count(*) FROM events WHERE type='health.opened'"
            ).fetchone()[0]
            == 1
        )
        assert (
            con.execute(
                "SELECT count(*) FROM events WHERE type='health.investigation_started'"
            ).fetchone()[0]
            == 0
        )


def test_only_confirmed_ack_is_repaired_and_not_replayed(factory):
    service, fid = factory
    member = service.member_spawn({"role": "supervisor"}, factory_id=fid)["id"]
    sent = [
        service.message_send({"to": member, "body": "waiting"}, factory_id=fid)["id"]
        for _ in range(3)
    ]
    service.message_ack({"id": sent[0]}, factory_id=fid, member_id=member)
    service.message_ack({"id": sent[1]}, factory_id=fid)
    with (
        service.db.transaction() as con
    ):  # Existing database from before atomic recipient receipts.
        con.execute("UPDATE messages SET delivered_at=NULL WHERE id=?", (sent[0],))
    reconcile(service)
    reconcile(service)
    with service.db.connect() as con:
        assert [
            bool(
                con.execute(
                    "SELECT delivered_at FROM messages WHERE id=?", (i,)
                ).fetchone()[0]
            )
            for i in sent
        ] == [True, False, False]
        assert (
            con.execute(
                "SELECT count(*) FROM events WHERE actor='monitor' AND type='message.delivered'"
            ).fetchone()[0]
            == 1
        )


def test_ack_without_effect_is_not_a_completed_escalation(factory):
    service, fid = factory
    sup = service.member_spawn({"role": "supervisor"}, factory_id=fid)["id"]
    task = service.task_create({"title": "A real wait"}, factory_id=fid)["id"]
    service.task_block(
        {"id": task, "on": "external", "reason": "Need an authorized fixture"},
        factory_id=fid,
    )
    dispatch_ready(service)
    with service.db.transaction() as con:
        wake = con.execute(
            "SELECT id,member_id FROM events WHERE type='scheduler.blocker_review'"
        ).fetchone()
        scheduler = Scheduler(service.db, mcp_command="unused")
        old = (datetime.now(UTC) - timedelta(minutes=20)).isoformat()
        from unittest.mock import patch

        with patch("xpedtr.service.utc_now", return_value=old):
            scheduler._finish_item(
                {"id": wake["member_id"], "factory_id": fid},
                "blocker_review",
                str(wake["id"]),
            )
        msg = con.execute(
            "SELECT id FROM messages WHERE to_member_id=?", (sup,)
        ).fetchone()[0]
    service.message_ack({"id": msg}, factory_id=fid, member_id=sup)
    with service.db.transaction() as con:
        con.execute("UPDATE members SET status='failed' WHERE id=?", (sup,))
    reconcile(service)
    reconcile(service)
    alerts = service.inbox_list({}, factory_id=fid)
    assert [i["details"]["incident"] for i in alerts] == ["escalation_unanswered"]
    service.task_transition(
        {"id": task, "to": "backlog", "note": "No active commitment"}, factory_id=fid
    )
    reconcile(service)
    assert not service.inbox_list({}, factory_id=fid)


def enable_investigator(service):
    service.model_register(
        {
            "harness_id": "fixture",
            "provider_model": "diagnostic",
            "cost_class": "subscription",
        }
    )
    return service.installation_update(
        {
            "patch": {
                "investigator": {
                    "enabled": True,
                    "harness": "fixture",
                    "model": "diagnostic",
                    "effort": "low",
                    "source_dir": str(Path.cwd()),
                }
            }
        }
    )["investigator"]


def test_monitor_resumes_its_member_retries_version_pin_once_and_respects_disable(
    factory,
):
    service, fid = factory
    record_failure(service, fid, "operation_failed", "fixture")
    dispatch_investigations(service)
    assert service.member_list({}, factory_id=fid) == []
    config = enable_investigator(service)
    with service.db.transaction() as con:
        con.execute(
            """UPDATE inbox_items SET details_json=json_set(details_json,'$.investigation','unavailable','$.advice',?)""",
            (
                "Isolated diagnostics require verified Xkodr 2.10.2. Check for an Xpedtr compatibility update.",
            ),
        )
    old = (datetime.now(UTC) - timedelta(hours=2)).isoformat()
    with patch("xpedtr.service.utc_now", return_value=old):
        dispatch_investigations(service)
    (member,) = service.member_list({}, factory_id=fid)
    (first,) = service.inbox_list({}, factory_id=fid)
    assert (
        first["details"]["investigation"] == "queued"
        and "advice" not in first["details"]
    )
    assert first["details"]["investigator_member_id"] == member["id"]
    assert first["details"]["investigator_config"] == {
        k: v for k, v in config.items() if k != "enabled"
    }
    record_failure(service, fid, "operation_failed", "second")
    dispatch_investigations(service)
    assert (
        len(service.events({"type": "health.investigation_queued"}, factory_id=fid))
        == 1
    )
    with service.db.transaction() as con:
        con.execute(
            "UPDATE inbox_items SET details_json=json_set(details_json,'$.investigation','complete') WHERE id=?",
            (first["id"],),
        )
    dispatch_investigations(service, {member["id"]})
    assert (
        len(service.events({"type": "health.investigation_queued"}, factory_id=fid))
        == 1
    )
    with service.db.transaction() as con:
        con.execute(
            "UPDATE members SET status='stopped',session_ref='saved' WHERE id=?",
            (member["id"],),
        )
    queued = datetime.fromisoformat(old)
    reopened = Service(Database(service.db.path))
    dispatch_investigations(reopened, now=(queued + timedelta(minutes=14, seconds=59)).isoformat())
    assert len(service.events({"type": "health.investigation_queued"}, factory_id=fid)) == 1
    dispatch_investigations(reopened, now=(queued + timedelta(minutes=15)).isoformat())
    (resumed,) = service.member_list({}, factory_id=fid)
    assert (resumed["id"], resumed["session_ref"], resumed["status"]) == (
        member["id"],
        "saved",
        "starting",
    )
    assert (
        len(service.events({"type": "health.investigation_queued"}, factory_id=fid))
        == 2
    )
    service.installation_update({"patch": {"investigator": {"enabled": False}}})
    dispatch_investigations(service)
    assert {
        item["details"]["investigation"]
        for item in service.inbox_list({}, factory_id=fid)
    } == {"complete", "deferred"}


def test_admission_failure_stays_pending_across_ack_and_harness_recovery(factory):
    service, fid = factory
    enable_investigator(service)
    record_failure(service, fid, "operation_failed", "durable")
    (alert,) = service.inbox_list({}, factory_id=fid)
    with service.db.transaction() as con:
        con.execute("UPDATE harnesses SET healthy=0 WHERE id='fixture'")
    dispatch_investigations(service, now="2020-01-01T00:00:00Z")
    service.inbox_answer({"id": alert["id"], "answer": "Acknowledged"}, factory_id=fid)
    (deferred,) = service.inbox_list({"all": True}, factory_id=fid)
    assert deferred["details"]["investigation"] == "deferred"
    with service.db.transaction() as con:
        con.execute("UPDATE harnesses SET healthy=1 WHERE id='fixture'")
    dispatch_investigations(service, now="2020-01-01T00:14:59Z")
    assert not service.member_list({}, factory_id=fid)
    dispatch_investigations(service, now="2020-01-01T00:15:00Z")
    (queued,) = service.inbox_list({"all": True}, factory_id=fid)
    assert queued["status"] == "answered" and queued["details"]["investigation"] == "queued"


def test_investigator_is_not_a_factory_assignment_or_chat_target(factory):
    service, fid = factory
    enable_investigator(service)
    record_failure(service, fid, "operation_failed", "fixture")
    service.factory_update({"patch": {"concurrency_cap": 1}}, factory_id=fid)
    lead = service.member_spawn({"role": "team-lead"}, factory_id=fid)
    dispatch_investigations(service)
    investigator = next(
        m
        for m in service.member_list({}, factory_id=fid)
        if m["role_name"] == "investigator"
    )
    task = service.task_create({"title": "A factory task"}, factory_id=fid)
    for op, data in [
        ("member.spawn", {"role": "investigator"}),
        ("message.send", {"to": investigator["id"], "body": "not evidence"}),
        ("task.claim", {"id": task["id"], "assignee": investigator["id"]}),
    ]:
        with pytest.raises(ServiceError, match="investigator"):
            service.execute_member(lead["member_token"], op, data)
    with pytest.raises(ServiceError, match="investigator"):
        service.role_update(
            {"name": "investigator", "patch": {"instructions": "not trusted"}},
            factory_id=fid,
        )
    with pytest.raises(ServiceError, match="investigator"):
        service.factory_attach(
            {"role": "investigator", "session_id": "untrusted", "harness": "fixture"},
            factory_id=fid,
        )


def test_scheduler_restart_does_not_repeat_an_acknowledged_outage(factory, monkeypatch):
    import xpedtr.health as health

    service, fid = factory

    async def scenario():
        loop = asyncio.get_running_loop()

        class BrokenScheduler:
            attempts = 0
            loop_task = loop.create_future()

            async def start(self):
                self.attempts += 1
                self.loop_task = loop.create_future()
                self.loop_task.set_exception(RuntimeError("second outage"))

        scheduler = BrokenScheduler()
        scheduler.loop_task.set_exception(RuntimeError("first outage"))
        ticks = 0

        async def next_tick(_seconds):
            nonlocal ticks
            ticks += 1
            if ticks == 2:
                (item,) = service.inbox_list({}, factory_id=fid)
                service.inbox_answer(
                    {"id": item["id"], "answer": "Acknowledged"}, factory_id=fid
                )
            if ticks == 3:
                raise asyncio.CancelledError()

        monkeypatch.setattr(health.asyncio, "sleep", next_tick)
        try:
            await health.monitor(service, scheduler)
        except asyncio.CancelledError:
            pass
        assert scheduler.attempts == 1
        assert not service.inbox_list({}, factory_id=fid)

    asyncio.run(scenario())


def test_healthy_polling_after_restart_clears_previous_outage(factory, monkeypatch):
    import xpedtr.health as health
    from types import SimpleNamespace

    service, fid = factory
    record_failure(service, fid, "scheduler_stopped", "scheduler loop")

    async def scenario():
        async def end_tick(_seconds):
            raise asyncio.CancelledError()

        monkeypatch.setattr(health.asyncio, "sleep", end_tick)
        try:
            await health.monitor(
                service,
                SimpleNamespace(loop_task=asyncio.get_running_loop().create_future()),
            )
        except asyncio.CancelledError:
            pass
        assert not service.inbox_list({}, factory_id=fid)

    asyncio.run(scenario())


def test_monitor_dispatches_its_own_health_check_error(factory, monkeypatch):
    import xpedtr.health as health
    from types import SimpleNamespace

    service, fid = factory
    enable_investigator(service)

    def fail(_service, running):
        raise RuntimeError("reconcile failed")

    async def end_tick(_seconds):
        raise asyncio.CancelledError()

    monkeypatch.setattr(health, "reconcile", fail)
    monkeypatch.setattr(health.asyncio, "sleep", end_tick)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(health.monitor(service, SimpleNamespace(loop_task=None)))
    (item,) = service.inbox_list({}, factory_id=fid)
    assert item["details"]["signature"] == "health.reconcile: RuntimeError"
    assert item["details"]["investigation"] == "queued"


def test_failed_supervisor_alert_changes_guidance_after_replacement(factory):
    from xpedtr.health import queue_member_failure

    service, fid = factory
    sup = service.member_spawn({"role": "supervisor"}, factory_id=fid)["id"]
    service.message_send({"to": sup, "body": "pending work"}, factory_id=fid)
    with service.db.transaction() as con:
        con.execute("UPDATE members SET status='failed' WHERE id=?", (sup,))
        con.execute("UPDATE factory_bootstrap SET member_id=? WHERE factory_id=?", (sup, fid))
        service._event(con, fid, "scheduler", "member.failed", member_id=sup, data={"reason": "original"})
        event = con.execute("SELECT last_insert_rowid()").fetchone()[0]
        item = queue_member_failure(service, con, fid, sup, event, "original")
    assert service.inbox_list({}, factory_id=fid)[0]["details"]["incident"] == "supervisor_unavailable"
    service.member_spawn({"role": "supervisor"}, factory_id=fid)
    reconcile(service)
    (updated,) = service.inbox_list({"all": True}, factory_id=fid)
    assert updated["id"] == item and updated["details"]["incident"] == "member_failed"
    assert "Resume supervisor" not in updated["why"]


def test_terminal_member_failure_retains_one_connection_incident(factory):
    from xpedtr.health import _alert, queue_member_failure

    service, fid = factory
    mid = service.member_spawn({"role": "team-lead"}, factory_id=fid)["id"]
    with service.db.transaction() as con:
        item = _alert(service, con, fid, "connection_error", [mid, 1], "Disconnected", "Retrying",
                      member_id=mid, failure_reason="socket closed")
    reconcile(service)
    assert not service.inbox_list({}, factory_id=fid)
    with service.db.transaction() as con:
        con.execute("UPDATE members SET status='failed' WHERE id=?", (mid,))
        service._event(con, fid, "scheduler", "member.failed", member_id=mid,
                       data={"reason": "resume attempts exhausted", "connection_incident": item})
        last = con.execute("SELECT last_insert_rowid()").fetchone()[0]
        assert queue_member_failure(service, con, fid, mid, last, "resume attempts exhausted", item) == item
    reconcile(service)
    (incident,) = service.inbox_list({}, factory_id=fid)
    assert incident["details"]["terminal_failure"] == "resume attempts exhausted"
    assert incident["details"]["failure_reason"] == "socket closed"
    service.inbox_answer({"id": item, "answer": "Acknowledged"}, factory_id=fid)
    reconcile(service)
    (incident,) = service.inbox_list({"all": True}, factory_id=fid)
    assert incident["id"] == item and incident["status"] == "answered"


def test_requested_reruns_run_serially_during_cooldown(factory):
    service, fid = factory
    enable_investigator(service)
    for key in ('first', 'second'):
        record_failure(service, fid, 'operation_failed', key)
    with service.db.transaction() as con:
        con.execute("UPDATE inbox_items SET details_json=json_set(details_json,'$.investigation','retry_requested')")
    dispatch_investigations(service)
    dispatch_investigations(service)
    queued = service.events({'type': 'health.investigation_queued'}, factory_id=fid)
    assert len(queued) == 1
    with service.db.transaction() as con:
        assert con.execute("SELECT json_extract(details_json,'$.signature') FROM inbox_items WHERE json_extract(details_json,'$.investigation')='queued'").fetchone()[0] == 'first'
        con.execute("UPDATE inbox_items SET details_json=json_set(details_json,'$.investigation','complete') WHERE json_extract(details_json,'$.signature')='first'")
    dispatch_investigations(service)
    assert len(service.events({'type': 'health.investigation_queued'}, factory_id=fid)) == 2
