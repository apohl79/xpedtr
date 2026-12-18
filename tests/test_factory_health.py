import asyncio
import json
from datetime import datetime, UTC, timedelta
from pathlib import Path

from test_daemon import command, daemon
from test_dispatch import factory
from test_scheduler import make_repository
from xpedtr.db import Database
from xpedtr.dispatch import dispatch_ready
from xpedtr.health import (
    claim_investigation,
    investigate_one,
    reconcile,
    record_failure,
)
from xpedtr.service import Service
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


def test_investigator_claim_and_report_are_bounded(factory, monkeypatch):
    service, fid = factory
    record_failure(service, fid, "operation_failed", "fixture")
    assert claim_investigation(service) is None
    assert not service.conversation_list({}, factory_id=fid)["threads"]
    config = {
        "enabled": True,
        "harness": "cli-claude",
        "model": "claude-haiku-5-5",
        "effort": "low",
        "source_dir": str(Path.cwd()),
    }
    with service.db.transaction() as con:
        con.execute(
            "INSERT OR REPLACE INTO installation_settings VALUES('investigator',?,'now')",
            (json.dumps(config),),
        )
    claim = claim_investigation(service)
    assert claim and claim[3]["facts"]["open_questions"] == 0
    record_failure(service, fid, "operation_failed", "another-error")
    assert claim_investigation(service) is None

    async def advisory(kind, **settings):
        return "Operator verification required."

    monkeypatch.setattr("xpedtr.investigator.investigate", advisory)
    asyncio.run(investigate_one(service, claim))
    assert (
        service.inbox_list({}, factory_id=fid)[0]["details"]["advice"]
        == "Operator verification required."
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
