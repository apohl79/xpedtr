"""Factory liveness checks. Agent advice is never executable input."""

import asyncio
import hashlib
import json
import logging

from .dispatch import _pending
from .blockers import conditions
from .investigator import is_source_available

from .db import utc_now


LOG = logging.getLogger(__name__)


def _alert(service, con, factory, kind, episode, title, action, **facts):
    key = hashlib.sha256(json.dumps([factory, kind, episode]).encode()).hexdigest()[:32]
    item = "health_" + key
    details = {"incident": kind, "episode": str(episode), **facts}
    created = con.execute(
        """INSERT INTO inbox_items(id,factory_id,kind,summary,why,details_json,created_at)
        VALUES(?,?,'operator.alert',?,?,?,?) ON CONFLICT(id) DO NOTHING""",
        (item, factory, title, action, json.dumps(details), utc_now()),
    ).rowcount
    if created:
        service._event(
            con,
            factory,
            "monitor",
            "health.opened",
            data={"inbox_id": item, "kind": kind},
        )
    return item


def record_failure(service, factory, kind, signature):
    with service.db.transaction() as con:
        if not factory:
            factory = con.execute(
                "SELECT factory_id FROM selected_factory WHERE singleton=1"
            ).fetchone()
            factory = factory[0] if factory else None
        if not con.execute(
            "SELECT 1 FROM factories WHERE id=? AND status='active'", (factory,)
        ).fetchone():
            return
        # Group repeated exceptions while open; a new occurrence after acknowledgment is a new incident.
        last = con.execute(
            """SELECT id,status FROM inbox_items WHERE factory_id=? AND kind='operator.alert'
            AND json_extract(details_json,'$.signature')=? ORDER BY rowid DESC LIMIT 1""",
            (factory, signature),
        ).fetchone()
        if last and last["status"] == "open":
            return
        _alert(
            service,
            con,
            factory,
            kind,
            [signature, last["id"] if last else None],
            "Scheduler stopped"
            if kind == "scheduler_stopped"
            else "Xpedtr operation failed",
            f"Inspect the daemon log for {signature}. No failed operation has been replayed.",
            signature=signature,
        )


def reconcile(service):
    with service.db.transaction() as con:
        for (factory,) in con.execute(
            "SELECT id FROM factories WHERE status='active'"
        ).fetchall():
            # A member-scoped acknowledgment is stronger evidence than the missing transport receipt.
            repairs = con.execute(
                """UPDATE messages SET delivered_at=acknowledged_at
                WHERE factory_id=? AND delivered_at IS NULL AND acknowledged_at IS NOT NULL AND EXISTS (
                    SELECT 1 FROM events e WHERE e.factory_id=messages.factory_id AND e.type='message.acknowledged'
                      AND e.member_id=messages.to_member_id AND json_extract(e.data_json,'$.message_id')=messages.id)
                  AND EXISTS (SELECT 1 FROM members m WHERE m.id=messages.to_member_id AND m.status!='busy')
                RETURNING id,to_member_id""",
                (factory,),
            ).fetchall()
            for message, recipient in repairs:
                service._event(
                    con,
                    factory,
                    "monitor",
                    "message.delivered",
                    member_id=recipient,
                    data={"message_id": message, "repair": "confirmed_member_ack"},
                )
            live = set()
            unavailable = set()
            for member in con.execute(
                """SELECT m.id,m.handle,r.name AS role,b.member_id AS managed,
                    (SELECT max(e.id) FROM events e WHERE e.factory_id=m.factory_id AND e.member_id=m.id AND e.type='member.failed') AS failure,
                    (SELECT count(*) FROM messages msg WHERE msg.factory_id=m.factory_id AND msg.to_member_id=m.id
                       AND msg.acknowledged_at IS NULL AND (msg.delivered_at IS NULL OR EXISTS (SELECT 1 FROM events escalation
                           WHERE escalation.factory_id=m.factory_id AND escalation.type='scheduler.blocker_escalated'
                               AND json_extract(escalation.data_json,'$.message_id')=msg.id))) AS pending,
                    EXISTS(SELECT 1 FROM tasks t WHERE t.factory_id=m.factory_id AND t.assignee_id=m.id
                        AND t.state NOT IN ('backlog','rejected','done')) AS assigned
                FROM members m JOIN roles r ON r.id=m.role_id LEFT JOIN factory_bootstrap b ON b.factory_id=m.factory_id
                WHERE m.factory_id=? AND m.status='failed'""",
                (factory,),
            ):
                managed = (
                    member["id"] == member["managed"]
                    and not con.execute(
                        """SELECT 1 FROM members s JOIN roles r ON r.id=s.role_id
                    WHERE s.factory_id=? AND r.name='supervisor' AND s.status NOT IN ('failed','stopped')""",
                        (factory,),
                    ).fetchone()
                )
                if not (
                    managed
                    or member["pending"]
                    or member["assigned"]
                    or member["role"] == "team-lead"
                    and not con.execute(
                        "SELECT 1 FROM members m JOIN roles r ON r.id=m.role_id WHERE m.factory_id=? AND r.name='team-lead' AND m.status NOT IN ('failed','stopped')",
                        (factory,),
                    ).fetchone()
                ):
                    continue
                unavailable.add(member["id"])
                title = (
                    "Supervisor unavailable"
                    if managed
                    else f"{member['handle']} is unavailable"
                )
                action = (
                    "Check the harness, then use Resume supervisor if a saved session is available. "
                    "A failed prompt may already have run."
                    if managed
                    else "Inspect the failed member and arrange recovery or reassignment."
                )
                live.add(
                    _alert(
                        service,
                        con,
                        factory,
                        "supervisor_unavailable" if managed else "member_failed",
                        [member["id"], member["failure"]],
                        title,
                        f"{member['pending']} pending messages. {action}",
                        member_id=member["id"],
                    )
                )
            deferred = con.execute(
                """SELECT id,type,ts FROM events WHERE factory_id=? AND type IN
                ('scheduler.dispatch_deferred','scheduler.ready_work','scheduler.blocker_review') ORDER BY id DESC LIMIT 1""",
                (factory,),
            ).fetchone()
            if (
                deferred
                and deferred["type"] == "scheduler.dispatch_deferred"
                and con.execute(
                    "SELECT julianday(?)<=julianday('now','-5 minutes')",
                    (deferred["ts"],),
                ).fetchone()[0]
                and _pending(con, factory)[1]
            ):
                live.add(
                    _alert(
                        service,
                        con,
                        factory,
                        "dispatch_deferred",
                        deferred["id"],
                        "Lead dispatch is stalled",
                        f"Inspect Activity event {deferred['id']} for the capacity, policy, or harness constraint. No limits were changed.",
                    )
                )
            current = None
            escalations = con.execute(
                """SELECT e.id,e.data_json,m.to_member_id,review.data_json AS review
                FROM events e LEFT JOIN messages m ON m.factory_id=e.factory_id AND m.id=json_extract(e.data_json,'$.message_id')
                JOIN events review ON review.factory_id=e.factory_id AND review.type='scheduler.blockers_reviewed'
                    AND json_extract(review.data_json,'$.event_id')=json_extract(e.data_json,'$.event_id')
                WHERE e.factory_id=? AND e.type='scheduler.blocker_escalated'
                  AND (m.id IS NULL OR julianday(e.ts)<julianday('now','-15 minutes'))
                ORDER BY e.id DESC""",
                (factory,),
            )
            reported = set()
            for escalation in escalations:
                if escalation["to_member_id"] in unavailable:
                    continue
                if current is None:
                    current = conditions(con, factory)
                data = json.loads(escalation["data_json"])
                seen = json.loads(escalation["review"]).get("conditions", {})
                stalled = {
                    task
                    for task in data["tasks"]
                    if task in current and current[task] == seen.get(task)
                } - reported
                if not stalled:
                    continue
                reported.update(stalled)
                live.add(
                    _alert(
                        service,
                        con,
                        factory,
                        "escalation_unanswered",
                        data.get("message_id") or escalation["id"],
                        "Blocker escalation needs an operator",
                        f"Inspect Activity event {escalation['id']}. No effective response for: {', '.join(sorted(stalled))}.",
                    )
                )
            for row in con.execute(
                """SELECT id FROM inbox_items WHERE factory_id=? AND kind='operator.alert' AND status='open'
                AND json_extract(details_json,'$.incident') NOT IN ('scheduler_stopped','operation_failed')""",
                (factory,),
            ).fetchall():
                if row["id"] not in live:
                    con.execute(
                        "UPDATE inbox_items SET status='withdrawn', resolved_at=? WHERE id=?",
                        (utc_now(), row["id"]),
                    )
                    service._event(
                        con,
                        factory,
                        "monitor",
                        "health.cleared",
                        data={"inbox_id": row["id"]},
                    )


def claim_investigation(service):
    with service.db.transaction() as con:
        value = con.execute(
            "SELECT value_json FROM installation_settings WHERE key='investigator'"
        ).fetchone()
        config = json.loads(value[0]) if value else {}
        if (
            not config.get("enabled")
            or not is_source_available(config.get("source_dir"))
            or con.execute("""SELECT 1 FROM events WHERE type='health.investigation_started'
                AND julianday(ts)>julianday('now','-1 hour') LIMIT 1""").fetchone()
        ):
            return None
        for row in con.execute("""SELECT i.id,i.factory_id,json_extract(i.details_json,'$.incident') AS incident,f.policy_json
                FROM inbox_items i JOIN factories f ON f.id=i.factory_id WHERE kind='operator.alert' AND i.status='open' AND f.status='active'
                AND json_extract(i.details_json,'$.investigation') IS NULL ORDER BY i.created_at""").fetchall():
            policy = json.loads(row["policy_json"])
            allowlist = policy.get("model_allowlist", [])
            provider_model = config["model"].removeprefix("xkodr:") if config["harness"] == "xkodr" else config["model"]
            if (
                policy.get("network") == "deny"
                or policy.get("budget_usd") is not None
                or con.execute(
                    """SELECT 1 FROM models m JOIN harnesses h ON h.id=m.harness_id
                    WHERE m.provider_model=? AND (h.id=? OR h.kind=?) AND m.cost_class='metered' LIMIT 1""",
                    (provider_model, config["harness"], config["harness"]),
                ).fetchone()
                or allowlist
                and not any(
                    con.execute(
                        """SELECT 1 FROM models m JOIN harnesses h ON h.id=m.harness_id
                   WHERE m.id=? AND m.provider_model=? AND (h.id=? OR h.kind=?)""",
                        (model, provider_model, config["harness"], config["harness"]),
                    ).fetchone()
                    for model in allowlist
                )
            ):
                continue
            con.execute(
                "UPDATE inbox_items SET details_json=json_set(details_json,'$.investigation','running') WHERE id=?",
                (row["id"],),
            )
            service._event(
                con,
                row["factory_id"],
                "monitor",
                "health.investigation_started",
                data={"inbox_id": row["id"]},
            )
            facts = con.execute(
                """SELECT
                (SELECT COUNT(*) FROM tasks WHERE factory_id=:f AND state IN ('blocked','waiting_user')) AS blocked_tasks,
                (SELECT COUNT(*) FROM members WHERE factory_id=:f AND status='failed') AS failed_members,
                (SELECT COUNT(*) FROM messages WHERE factory_id=:f AND delivered_at IS NULL) AS pending_messages,
                (SELECT COUNT(*) FROM inbox_items WHERE factory_id=:f AND kind='user.ask' AND status='open') AS open_questions""",
                {"f": row["factory_id"]},
            ).fetchone()
            return (
                row["id"],
                row["factory_id"],
                row["incident"],
                {
                    **{
                        k: config[k]
                        for k in ("harness", "model", "effort", "source_dir")
                    },
                    "facts": dict(facts),
                },
            )


async def investigate_one(service, claim):
    from .investigator import InvestigationUnavailable, investigate

    item, factory, kind, config = claim
    try:
        advice = await investigate(kind, **config)
        status = "complete"
    except asyncio.CancelledError:
        advice, status = "Investigation stopped before completion.", "interrupted"
    except InvestigationUnavailable as exc:
        advice, status = str(exc), "unavailable"
    except Exception:
        LOG.exception("Factory investigation failed")
        advice, status = (
            "Investigation failed; operator review required.",
            "unavailable",
        )
    with service.db.transaction() as con:
        changed = con.execute(
            """UPDATE inbox_items SET details_json=json_set(details_json,'$.investigation',?,'$.advice',?)
            WHERE id=? AND factory_id=?""",
            (status, advice[:16000], item, factory),
        ).rowcount
        if changed:
            service._event(
                con,
                factory,
                "monitor",
                "health.investigation_finished",
                data={"inbox_id": item, "status": status},
            )


def _scheduler_incident(service, *, recovered=False):
    with service.db.transaction() as con:
        for (factory,) in con.execute(
            "SELECT id FROM factories WHERE status='active'"
        ).fetchall():
            if recovered:
                rows = con.execute(
                    """UPDATE inbox_items SET status='withdrawn',resolved_at=? WHERE factory_id=?
                    AND kind='operator.alert' AND status='open' AND json_extract(details_json,'$.incident')='scheduler_stopped'
                    RETURNING id""",
                    (utc_now(), factory),
                ).fetchall()
                for (item,) in rows:
                    service._event(
                        con,
                        factory,
                        "monitor",
                        "health.repaired",
                        data={"inbox_id": item, "repair": "polling_restarted"},
                    )
            else:
                record_failure(service, factory, "scheduler_stopped", "scheduler loop")


async def monitor(service, scheduler):
    investigation = None
    repaired = False
    failed_loop = None
    confirming = True
    try:
        initialized = False
        while True:
            try:
                if not initialized:
                    with service.db.transaction() as con:
                        con.execute("""UPDATE inbox_items SET details_json=json_set(details_json,'$.investigation','interrupted')
                            WHERE kind='operator.alert' AND json_extract(details_json,'$.investigation')='running'""")
                    initialized = True
                if investigation and not investigation.done():
                    item, _, _, config = claim
                    with service.db.connect() as con:
                        active = con.execute(
                            """SELECT s.value_json FROM installation_settings s, inbox_items i
                            JOIN factories f ON f.id=i.factory_id WHERE s.key='investigator' AND i.id=?
                            AND i.status='open' AND f.status='active'""",
                            (item,),
                        ).fetchone()
                    current = json.loads(active[0]) if active else {}
                    if (
                        not current.get("enabled")
                        or not is_source_available(current.get("source_dir"))
                        or any(
                            current.get(k) != config[k]
                            for k in ("harness", "model", "effort", "source_dir")
                        )
                    ):
                        investigation.cancel()
                if (
                    scheduler.loop_task is not None
                    and scheduler.loop_task.done()
                    and scheduler.loop_task is not failed_loop
                ):
                    if not scheduler.loop_task.cancelled():
                        scheduler.loop_task.exception()
                    _scheduler_incident(service)
                    failed_loop = scheduler.loop_task
                    confirming = False
                    if not repaired:
                        # Workers remain tracked; restart only the polling loop, never an ambiguous agent turn.
                        scheduler.loop_task = None
                        await scheduler.start()
                        repaired = confirming = True
                elif (
                    confirming
                    and scheduler.loop_task is not None
                    and not scheduler.loop_task.done()
                ):
                    _scheduler_incident(service, recovered=True)
                    confirming = False
                reconcile(service)
                if investigation is None or investigation.done():
                    if investigation:
                        completed, investigation = investigation, None
                        completed.result()
                    claim = claim_investigation(service)
                    if claim:
                        investigation = asyncio.create_task(
                            investigate_one(service, claim)
                        )
            except Exception:
                LOG.exception("Factory health check failed")
            await asyncio.sleep(10)
    finally:
        if investigation:
            investigation.cancel()
            await asyncio.gather(investigation, return_exceptions=True)
