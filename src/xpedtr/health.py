"""Factory liveness checks. Agent advice is never executable input."""

import asyncio
import hashlib
import json
import logging

from .dispatch import _pending, _previous_lead
from .blockers import conditions, supervision_gaps
from .investigation_turn import IncidentTurn
from .investigator import ROLE_INSTRUCTIONS, is_source_available
from .policy import evaluate_model
from .service import ServiceError, _id

from .db import utc_now


LOG = logging.getLogger(__name__)


def _alert_id(factory, kind, episode):
    return "health_" + hashlib.sha256(json.dumps([factory, kind, episode]).encode()).hexdigest()[:32]


def _alert(service, con, factory, kind, episode, title, action, **facts):
    item = _alert_id(factory, kind, episode)
    details = {"incident": kind, "episode": str(episode), "investigation": "pending", **facts}
    created = con.execute(
        """INSERT INTO inbox_items(id,factory_id,kind,summary,why,details_json,created_at)
        VALUES(?,?,'operator.alert',?,?,?,?) ON CONFLICT(id) DO NOTHING""",
        (item, factory, title, action, json.dumps(details), utc_now()),
    ).rowcount
    if not created and facts.get("failure_reason"):
        con.execute(
            """UPDATE inbox_items SET details_json=json_set(details_json,'$.failure_reason',?)
            WHERE id=? AND json_extract(details_json,'$.failure_reason') IS NULL""",
            (facts["failure_reason"], item),
        )
    if created:
        service._event(
            con,
            factory,
            "monitor",
            "health.opened",
            data={"inbox_id": item, "kind": kind},
        )
    return item


def _without_supervisor(con, factory):
    return not con.execute(
        """SELECT 1 FROM members m JOIN roles r ON r.id=m.role_id WHERE m.factory_id=?
        AND r.name='supervisor' AND m.status NOT IN ('failed','stopped')""", (factory,),
    ).fetchone()


def queue_member_failure(service, con, factory, member_id, failure_event_id, reason,
                         connection_incident=None, *, managed=None):
    """Record the failure before a resume or reassignment can hide it from polling."""
    member = con.execute(
        """SELECT m.handle, b.member_id AS supervisor FROM members m JOIN roles r ON r.id=m.role_id
        LEFT JOIN factory_bootstrap b ON b.factory_id=m.factory_id WHERE m.factory_id=? AND m.id=?
        AND NOT (r.name='investigator' AND r.source='monitor')""",
        (factory, member_id),
    ).fetchone()
    if not member:
        return None
    if managed is None:
        managed = member_id == member["supervisor"] and _without_supervisor(con, factory)
    title = "Supervisor unavailable" if managed else f"{member['handle']} is unavailable"
    action = (
        "Check the harness, then use Resume supervisor if a saved session is available. A failed prompt may already have run."
        if managed else "Inspect the failed member and arrange recovery or reassignment."
    )
    if connection_incident and (old := con.execute(
        """SELECT json_extract(details_json,'$.terminal_event') FROM inbox_items WHERE id=? AND factory_id=?
        AND kind='operator.alert' AND json_extract(details_json,'$.incident') IN ('connection_error','mcp_failure')
        AND json_extract(details_json,'$.member_id')=?""", (connection_incident, factory, member_id),
    ).fetchone()):
        if old[0] != failure_event_id:
            con.execute(
                """UPDATE inbox_items SET status=CASE WHEN status='withdrawn' THEN 'open' ELSE status END,
                resolved_at=CASE WHEN status='withdrawn' THEN NULL ELSE resolved_at END,summary=?,why=?,
                details_json=json_set(details_json,'$.terminal_event',?,'$.terminal_failure',?) WHERE id=?""",
                (title, action, failure_event_id, str(reason)[:2048], connection_incident),
            )
        return connection_incident
    episode = [member_id, failure_event_id]
    kind = "supervisor_unavailable" if managed else "member_failed"
    alternate = "member_failed" if managed else "supervisor_unavailable"
    other = _alert_id(factory, alternate, episode)
    item = other if con.execute("SELECT 1 FROM inbox_items WHERE id=?", (other,)).fetchone() else _alert(
        service, con, factory, kind, episode, title, action,
        member_id=member_id, failure_reason=str(reason)[:2048] if reason else None,
    )
    con.execute(
        """UPDATE inbox_items SET summary=?, why=?, details_json=json_set(details_json,'$.incident',?)
        WHERE id=? AND status='open' AND json_extract(details_json,'$.incident')!=?""",
        (title, action, kind, item, kind),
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


def _recover_coordinator(service, con, factory, incident, member, managed, running):
    mid = member['id']
    if mid in running or not member['session_ref'] or not member['failure']:
        return
    if not managed:
        lead = _previous_lead(con, factory)
        if not lead or lead['id'] != mid or con.execute(
            """SELECT 1 FROM members m JOIN roles r ON r.id=m.role_id WHERE m.factory_id=?
               AND r.name='team-lead' AND m.status NOT IN ('failed','stopped')""", (factory,),
        ).fetchone():
            return
    # A failed readiness probe is not a work turn. Never infer that a lost work prompt was unsent.
    due = con.execute(
        """SELECT json_extract(i.details_json,'$.release.status')='deployed'
                   AND json_extract(i.details_json,'$.resume_attempted') IS NULL
                   AND COALESCE(json_extract(e.data_json,'$.safe_resume'),
                           json_extract(e.data_json,'$.reason')='ACPError: MCP readiness check failed') AS repaired,
                  COALESCE(json_extract(e.data_json,'$.safe_resume'),
                           json_extract(e.data_json,'$.reason')='ACPError: MCP readiness check failed')
                   AND julianday(e.ts)<=julianday('now','-15 minutes')
                   AND COALESCE(julianday(json_extract(i.details_json,'$.last_resume')),0)
                       <=julianday('now','-15 minutes') AS retry
           FROM inbox_items i JOIN events e ON e.id=? WHERE i.id=? AND i.factory_id=?
           AND NOT EXISTS (SELECT 1 FROM events a WHERE a.member_id=e.member_id AND a.type='member.attached')""",
        (member['failure'], incident, factory),
    ).fetchone()
    if not due or not (due['repaired'] or due['retry']):
        return
    con.execute("""UPDATE inbox_items SET details_json=json_set(details_json,'$.last_resume',?,
                '$.resume_attempted',CASE WHEN ? THEN 1 ELSE json_extract(details_json,'$.resume_attempted') END)
                WHERE id=?""", (utc_now(), due['repaired'], incident))
    try:
        if not managed:
            service.member_spawn({'role': 'team-lead'}, factory_id=factory, actor='monitor',
                                 automatic=True, resume_member=mid)
            return
        bootstrap = service.factory_bootstrap_retry({}, factory_id=factory, actor='monitor')['bootstrap']
        if bootstrap['status'] == 'starting':
            return
        reason = bootstrap['reason']
    except ServiceError as error:
        reason = str(error)
    service._event(con, factory, 'monitor', 'health.resume_rejected', member_id=mid,
                   data={'inbox_id': incident, 'reason': reason})


def reconcile(service, running=()):
    from .stage_accountability import live_alerts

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
            live = live_alerts(con, factory)
            unavailable = set()
            for member in con.execute(
                """SELECT m.id,m.handle,m.session_ref,r.name AS role,b.member_id AS managed,
                    (SELECT max(e.id) FROM events e WHERE e.factory_id=m.factory_id AND e.member_id=m.id AND e.type='member.failed') AS failure,
                    (SELECT count(*) FROM messages msg WHERE msg.factory_id=m.factory_id AND msg.to_member_id=m.id
                       AND msg.acknowledged_at IS NULL AND (msg.delivered_at IS NULL OR EXISTS (SELECT 1 FROM events escalation
                           WHERE escalation.factory_id=m.factory_id AND escalation.type='scheduler.blocker_escalated'
                               AND json_extract(escalation.data_json,'$.message_id')=msg.id))) AS pending,
                    EXISTS(SELECT 1 FROM tasks t WHERE t.factory_id=m.factory_id AND t.assignee_id=m.id
                        AND t.state NOT IN ('backlog','rejected','done')) AS assigned
                FROM members m JOIN roles r ON r.id=m.role_id LEFT JOIN factory_bootstrap b ON b.factory_id=m.factory_id
                WHERE m.factory_id=? AND m.status='failed' AND NOT (r.name='investigator' AND r.source='monitor')""",
                (factory,),
            ):
                managed = member["id"] == member["managed"] and _without_supervisor(con, factory)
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
                reason = con.execute(
                    "SELECT json_extract(data_json,'$.reason'),json_extract(data_json,'$.connection_incident') FROM events WHERE id=?",
                    (member["failure"],),
                ).fetchone()
                incident = queue_member_failure(
                    service, con, factory, member["id"], member["failure"], reason[0] if reason else None,
                    reason[1] if reason else None, managed=managed,
                )
                live.add(incident)
                if managed or member['role'] == 'team-lead':
                    _recover_coordinator(service, con, factory, incident, member, managed, running)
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
            review = con.execute(
                """SELECT data_json FROM events WHERE factory_id=? AND type='scheduler.factory_reviewed'
                   ORDER BY id DESC LIMIT 1""", (factory,),
            ).fetchone()
            missed = json.loads(review[0]).get("unresolved_blockers", {}) if review else {}
            batches = {}
            gaps = supervision_gaps(con, factory) if missed else None
            if gaps:
                for task, gap in gaps.items():
                    prior = missed.get(task, {})
                    if prior.get("episode") == gap["episode"] and prior["misses"] >= 2:
                        batches.setdefault(prior["first_review"], []).append(f"{task}: {gap['missing']}")
            for first, tasks in batches.items():
                evidence = "Two supervisor reviews without a verified next action. " + "; ".join(tasks)
                live.add(_alert(service, con, factory, "supervisor_blockers", first,
                                "Supervisor review left blockers unresolved", evidence, failure_reason=evidence))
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
                    if gaps is None:
                        gaps = supervision_gaps(con, factory)
                data = json.loads(escalation["data_json"])
                seen = json.loads(escalation["review"]).get("conditions", {})
                stalled = {
                    task
                    for task in data["tasks"]
                    if task in gaps and task in current and current[task] == seen.get(task)
                    and (task not in missed or _without_supervisor(con, factory))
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
                AND json_extract(details_json,'$.incident') NOT IN ('scheduler_stopped','operation_failed')
                AND (json_extract(details_json,'$.incident')!='mcp_failure' OR EXISTS (
                    SELECT 1 FROM events verified WHERE verified.factory_id=inbox_items.factory_id
                    AND verified.member_id=json_extract(inbox_items.details_json,'$.member_id')
                    AND verified.type='mcp.verified' AND verified.actor='scheduler'
                    AND verified.id>COALESCE(json_extract(inbox_items.details_json,'$.terminal_event'),
                        (SELECT max(opened.id) FROM events opened WHERE opened.type='health.opened'
                         AND json_extract(opened.data_json,'$.inbox_id')=inbox_items.id))
                    AND NOT EXISTS (SELECT 1 FROM events fault WHERE fault.member_id=verified.member_id
                        AND fault.type='mcp.failed' AND fault.id>verified.id)))""",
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


_CONFIG_KEYS = ("harness", "model", "effort", "source_dir")


def _schedule_member(service, con, factory, config, running):
    previous_role = con.execute(
        "SELECT * FROM roles WHERE factory_id=? AND name='investigator' ORDER BY version DESC LIMIT 1",
        (factory,),
    ).fetchone()
    if (
        previous_role
        and previous_role["active"]
        and previous_role["source"] != "monitor"
    ):
        raise ServiceError("the investigator name is already in use by a custom role")
    if not previous_role or not previous_role["active"]:
        con.execute(
            """INSERT INTO roles(id,factory_id,name,version,instructions,permissions_json,stages_json,source,created_at)
            VALUES(?,?,'investigator',?,?,'[]','[]','monitor',?)""",
            (
                _id("role"),
                factory,
                previous_role["version"] + 1 if previous_role else 1,
                ROLE_INSTRUCTIONS,
                utc_now(),
            ),
        )
    # Only reuse a member previously scheduled by this monitor under this exact installation configuration.
    candidates = con.execute(
        """SELECT m.id,m.status,m.session_ref,i.details_json FROM inbox_items i
        JOIN members m ON m.factory_id=i.factory_id AND m.id=json_extract(i.details_json,'$.investigator_member_id')
        JOIN roles r ON r.id=m.role_id AND r.source='monitor' AND r.name='investigator'
        WHERE i.factory_id=? AND i.kind='operator.alert' AND m.harness_id=? AND m.model_id=?
          AND EXISTS (SELECT 1 FROM events e WHERE e.factory_id=m.factory_id AND e.member_id=m.id AND e.actor='monitor'
            AND e.type='member.spawn_requested') ORDER BY i.rowid DESC""",
        (factory, config["harness"], config["model"]),
    )
    previous = next(
        (
            row
            for row in candidates
            if json.loads(row["details_json"]).get("investigator_config") == config
        ),
        None,
    )
    if previous and previous["id"] in running:
        return (
            None  # The previous turn still owns its client and will park this member.
        )
    if previous and previous["status"] in {"idle", "starting", "busy"}:
        return previous["id"]
    return service.member_spawn(
        {
            "role": "investigator",
            "harness": config["harness"],
            "model": config["model"],
        },
        factory_id=factory,
        actor="monitor",
        automatic=True,
        resume_member=previous["id"] if previous and previous["session_ref"] else None,
    )["id"]


def dispatch_investigations(service, running=(), *, now=None):
    """Queue at most one incident. The scheduler owns turns and writes their outcome."""
    with service.db.transaction() as con:
        row = con.execute(
            "SELECT value_json FROM installation_settings WHERE key='investigator'"
        ).fetchone()
        settings = json.loads(row[0]) if row else {}
        enabled = settings.get("enabled") and is_source_available(
            settings.get("source_dir")
        )
        config = {k: settings.get(k) for k in _CONFIG_KEYS}
        active = False
        for work in con.execute("""SELECT i.*,f.status AS factory_status,m.status AS member_status
                FROM inbox_items i JOIN factories f ON f.id=i.factory_id LEFT JOIN members m
                ON m.id=json_extract(i.details_json,'$.investigator_member_id') WHERE i.kind='operator.alert'
                AND json_extract(i.details_json,'$.investigation') IN ('queued','running')""").fetchall():
            info = json.loads(work["details_json"])
            reason = None
            if not enabled or config != info.get("investigator_config"):
                reason = "Investigator disabled, source unavailable, or installation settings changed."
            elif work["factory_status"] != "active":
                reason = "The factory is not active."
            elif work["member_status"] in (None, "stopped", "failed"):
                reason = "The investigator stopped before reporting. Inspect its last activity before retrying."
            if reason:
                IncidentTurn(work["id"], work["factory_id"], info.get("investigator_member_id"), info).finish(
                    service, "interrupted", reason,
                )
            else:
                active = True
        if not enabled or active:
            return
        cooling_down = con.execute("""SELECT 1 FROM events WHERE type IN ('health.investigation_started','health.investigation_queued')
            AND julianday(ts)>julianday(COALESCE(?, 'now'),'-15 minutes') LIMIT 1""", (now,)).fetchone() is not None
        for row in con.execute(
            """SELECT i.*,f.policy_json FROM inbox_items i JOIN factories f ON f.id=i.factory_id
                WHERE i.kind='operator.alert' AND f.status='active' AND
                (json_extract(i.details_json,'$.investigation')='retry_requested' OR
                 (NOT ? AND (COALESCE(json_extract(i.details_json,'$.investigation'),'pending')='pending' OR
                 (json_extract(i.details_json,'$.investigation') IN ('deferred','interrupted','unavailable')
                  AND json_extract(i.details_json,'$.release') IS NULL
                  AND COALESCE(julianday(json_extract(i.details_json,'$.deferred_at')),0)
                       <=julianday(COALESCE(?, 'now'),'-15 minutes')))))
                ORDER BY CASE WHEN json_extract(i.details_json,'$.investigation')='retry_requested' THEN 0 ELSE 1 END,
                         julianday(COALESCE(json_extract(i.details_json,'$.deferred_at'),i.created_at)),
                         json_extract(i.details_json,'$.deferred_at') IS NOT NULL,i.rowid""",
            (cooling_down, now),
        ).fetchall():
            if json.loads(row['details_json']).get('incident') == 'stage_stalled':
                from .stage_accountability import live_alerts
                if row['id'] not in live_alerts(con, row['factory_id']):
                    continue
            policy = json.loads(row["policy_json"])
            model = con.execute(
                "SELECT cost_class FROM models WHERE id=? AND harness_id=?",
                (config["model"], config["harness"]),
            ).fetchone()
            if (
                policy.get("network") == "deny"
                or policy.get("budget_usd") is not None
                or (
                    model
                    and (
                        model["cost_class"] == "metered"
                        or evaluate_model(
                            policy, config["model"], model["cost_class"]
                        ).outcome
                        != "allow"
                    )
                )
            ):
                continue
            item, factory = row["id"], row["factory_id"]
            try:
                member = _schedule_member(service, con, factory, config, running)
                if member is None:
                    continue
            except ServiceError as exc:
                con.execute(
                    "UPDATE inbox_items SET details_json=json_set(details_json,'$.investigation','deferred','$.deferred_at',?,'$.advice',?) WHERE id=?",
                    (now or utc_now(), str(exc), item),
                )
                service._event(
                    con,
                    factory,
                    "monitor",
                    "health.investigation_deferred",
                    data={"inbox_id": item, "reason": str(exc)},
                )
                continue
            con.execute(
                """UPDATE inbox_items SET details_json=json_set(json_remove(details_json,'$.advice','$.deferred_at'),
                '$.investigation','queued','$.investigator_member_id',?,'$.investigator_config',json(?),
                '$.prior_investigation',substr(json_extract(details_json,'$.advice'),1,2048)) WHERE id=?""",
                (member, json.dumps(config), item),
            )
            service._event(
                con,
                factory,
                "monitor",
                "health.investigation_queued",
                member_id=member,
                data={"inbox_id": item},
            )
            return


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


def _monitor_failure(service, stage, error):
    LOG.exception("Factory health %s failed", stage)
    try:
        with service.db.transaction() as con:
            for (factory,) in con.execute("SELECT id FROM factories WHERE status='active'").fetchall():
                record_failure(service, factory, "operation_failed", f"health.{stage}: {type(error).__name__}")
    except Exception:
        LOG.exception("Could not persist factory health incident")


async def monitor(service, scheduler):
    repaired = False
    failed_loop = None
    confirming = True
    while True:
        try:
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
            reconcile(service, getattr(scheduler, "workers", ()))
        except Exception as error:
            _monitor_failure(service, "reconcile", error)
        try:
            dispatch_investigations(service, getattr(scheduler, "workers", ()))
        except Exception as error:
            _monitor_failure(service, "dispatch", error)
        await asyncio.sleep(10)
