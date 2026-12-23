"""Wake team leads for actionable work and changed blocker conditions."""

import sqlite3
from collections.abc import Collection

from .assignments import assignment_slot_available
from .blockers import pending_review
from .service import Service, ServiceError


def actionable_review(event: str) -> str:
    return f"""EXISTS (SELECT 1 FROM tasks b WHERE b.factory_id={event}.factory_id
        AND b.state IN ('blocked','waiting_user') AND (json_type({event}.data_json,'$.tasks') IS NULL
            OR b.id IN (SELECT value FROM json_each({event}.data_json,'$.tasks')))
        AND NOT EXISTS (SELECT 1 FROM inbox_items q WHERE q.factory_id=b.factory_id AND q.status='open'
            AND q.kind='user.ask' AND json_extract(q.details_json,'$.task_id')=b.id))"""


# The member's last failure left a turn with an unknown outcome and its run has ended: the monitor never resumes it.
LOST_TURN = """(EXISTS (SELECT 1 FROM events lost WHERE lost.id=(SELECT MAX(id) FROM events
        WHERE member_id={member} AND type='member.failed')
      AND NOT COALESCE(json_extract(lost.data_json,'$.safe_resume'),
                       json_extract(lost.data_json,'$.reason')='ACPError: MCP readiness check failed'))
    AND NOT EXISTS (SELECT 1 FROM runs open WHERE open.member_id={member} AND open.ended_at IS NULL))"""

UNOWNED_WORK = """t.state IN ('ready','in_progress') AND t.stage NOT IN ('new','done')
    AND t.assignee_id IS NULL AND t.blocked_on IS NULL
    AND NOT EXISTS (
        SELECT 1 FROM inbox_items item WHERE item.factory_id=t.factory_id AND item.status='open'
          AND json_extract(item.details_json,'$.task_id')=t.id
    )
    AND NOT EXISTS (
        SELECT 1 FROM task_dependencies d JOIN tasks dependency ON dependency.id = d.depends_on_id
        WHERE d.task_id = t.id AND dependency.state <> 'done'
    )"""


def _pending(connection: sqlite3.Connection, factory_id: str) -> tuple[str | None, list[dict]]:
    runnable = """SELECT m.id FROM members m JOIN roles r ON r.id=m.role_id
                  WHERE m.factory_id=:factory AND r.name='team-lead' AND m.status IN ('starting','idle','busy')
                    AND NOT EXISTS (SELECT 1 FROM events e WHERE e.member_id=m.id AND e.type='member.attached')
                  ORDER BY m.rowid DESC"""
    lead = connection.execute(f"{runnable} LIMIT 1", {"factory": factory_id}).fetchone()
    lead_id = lead['id'] if lead else None
    conditions, changed = pending_review(connection, factory_id)
    slot = assignment_slot_available(connection, factory_id)
    # A worker may take the last slot and release it between dispatch ticks.
    last_full = connection.execute(
        """SELECT COALESCE(MAX(id),0) FROM events WHERE factory_id=? AND type IN ('task.claimed','factory.updated','member.assignment_resumed','member.assignment_bound')
           AND json_extract(data_json,'$.assignment_capacity_full') IS 1""", (factory_id,),
    ).fetchone()[0] if slot else 0
    tasks = connection.execute(
        f"""WITH runnable AS ({runnable}), candidates AS (
                SELECT t.id, t.stage, t.created_at,
                    CASE WHEN NOT :slot AND t.stage IN ('implement','review','verify','integrate')
                         THEN 'scheduler.assignment_queued' ELSE 'scheduler.ready_work' END AS kind FROM tasks t
                WHERE t.factory_id=:factory AND {UNOWNED_WORK}
                UNION ALL
                SELECT NULL, NULL, NULL, 'scheduler.blocker_review' WHERE :changed
            ) SELECT t.* FROM candidates t JOIN factories f ON f.id=:factory AND f.status='active'
            WHERE NOT EXISTS (
                  SELECT 1 FROM events wake LEFT JOIN members recipient ON recipient.id=wake.member_id
                  WHERE wake.factory_id=f.id AND wake.task_id IS t.id AND wake.type=t.kind
                    AND (wake.type<>'scheduler.blocker_review' OR {actionable_review('wake')})
                    AND (wake.type<>'scheduler.ready_work' OR NOT :slot OR (wake.id>:last_full
                         AND json_extract(wake.data_json,'$.assignment_capacity_full') IS NOT 1))
                    AND (wake.type='scheduler.assignment_queued' OR wake.member_id IN (SELECT id FROM runnable)
                         OR (:lead IS NULL AND recipient.status IN ('failed','stopped')
                             AND NOT (recipient.status='failed' AND recipient.session_ref IS NOT NULL
                                 AND ((json_extract(wake.data_json,'$.resume') IS 1
                                       AND NOT EXISTS (SELECT 1 FROM events started WHERE started.member_id=recipient.id
                                           AND started.type='member.started' AND started.id>wake.id))
                                      OR {LOST_TURN.format(member='recipient.id')}))))
                    AND NOT EXISTS (
                        SELECT 1 FROM events change WHERE change.factory_id=f.id AND change.id>wake.id
                          AND ((change.task_id=t.id AND change.type IN ('task.transitioned','task.unblocked','task.assignment_released','scheduler.ready_work','scheduler.assignment_queued'))
                            OR (t.kind='scheduler.blocker_review' AND change.type IN ('scheduler.blocker_review','scheduler.blockers_reviewed'))
                            OR (:lead IS NULL AND t.kind<>'scheduler.assignment_queued' AND change.type IN ('role.configured','model.selected')
                                AND json_extract(change.data_json,'$.role')='team-lead'))
                    )
              ) ORDER BY t.created_at, t.id""",
        {"factory": factory_id, "lead": lead_id, "changed": bool(changed), "slot": slot, "last_full": last_full},
    ).fetchall()
    review = {"conditions": conditions, "tasks": changed}
    return lead_id, [
        {**dict(row), "data": (review if row["kind"] == "scheduler.blocker_review" else
                               {"assignment_capacity_full": True} if not slot else {})} for row in tasks
    ]


def _previous_lead(connection: sqlite3.Connection, factory_id: str) -> sqlite3.Row | None:
    return connection.execute(
        """SELECT m.id, m.status, m.session_ref, (SELECT e.type FROM events e WHERE e.member_id=m.id AND e.type IN
                      ('scheduler.lead_resuming','member.started') ORDER BY e.id DESC LIMIT 1) AS last_resume
           FROM members m JOIN roles r ON r.id=m.role_id
           WHERE m.factory_id=? AND r.name='team-lead'
             AND NOT EXISTS (SELECT 1 FROM events e WHERE e.member_id=m.id AND e.type='member.attached')
           ORDER BY m.rowid DESC LIMIT 1""", (factory_id,),
    ).fetchone()


def _lost_turn(connection: sqlite3.Connection, factory_id: str, lead_id: str) -> bool:
    """Whether to start a lead in place of one that will never be resumed, at most once per monitor retry interval.

    A replacement that failed before finishing any prompt is not replaced again: the fault is not that one session."""
    return connection.execute(
        f"""SELECT {LOST_TURN.format(member=':lead')} AND NOT EXISTS (
                SELECT 1 FROM events p WHERE p.factory_id=:factory AND p.type='scheduler.lead_replaced'
                  AND (julianday(p.ts)>julianday('now','-15 minutes') OR (p.member_id=:lead AND NOT EXISTS (
                      SELECT 1 FROM events done WHERE done.member_id=:lead AND done.type='scheduler.prompt_completed'))))""",
        {"factory": factory_id, "lead": lead_id},
    ).fetchone()[0] == 1


def dispatch_ready(service: Service, running: Collection[str] = ()) -> None:
    with service.db.connect() as connection:
        factories = connection.execute(
            f"""SELECT DISTINCT f.id FROM factories f JOIN tasks t ON t.factory_id=f.id
                WHERE f.status='active' AND (({UNOWNED_WORK}) OR t.state IN ('blocked','waiting_user'))"""
        ).fetchall()
    for factory in factories:
        factory_id = factory['id']
        with service.db.connect() as connection:
            if not _pending(connection, factory_id)[1]:
                continue
        with service.db.transaction() as connection:
            lead, tasks = _pending(connection, factory_id)
            for task in tasks:
                if task['kind'] == 'scheduler.assignment_queued':
                    service._event(connection, factory_id, 'scheduler', task['kind'], task_id=task['id'],
                                   data={'stage': task['stage'], 'reason': 'Waiting for an assignment slot'})
            tasks = [task for task in tasks if task['kind'] != 'scheduler.assignment_queued']
            if not tasks:
                continue
            resuming, replaced = False, None
            if lead is None:
                previous_lead = _previous_lead(connection, factory_id)
                if previous_lead and previous_lead['status'] in ('stopped', 'failed') and previous_lead['id'] in running:
                    continue  # Let the old scheduler worker release its client before reusing the member.
                try:
                    candidate = (previous_lead['id'] if previous_lead and previous_lead['session_ref']
                                 and previous_lead['last_resume'] != 'scheduler.lead_resuming' else None)
                    if candidate and previous_lead['status'] == 'failed':
                        if not _lost_turn(connection, factory_id, candidate):
                            # Only the monitor checks the failure boundary and retry deadline.
                            continue
                        # Never resume a session whose last turn may have run: start a lead with no history.
                        replaced, candidate = candidate, None
                    lead = service.member_spawn(
                        {'role': 'team-lead'}, factory_id=factory_id, actor='scheduler', automatic=True,
                        resume_member=candidate,
                    )['id']
                    resuming = lead == candidate
                    if replaced:
                        service._event(connection, factory_id, 'scheduler', 'scheduler.lead_replaced', member_id=lead,
                                       data={'replaces': replaced})
                except ServiceError as error:
                    previous = connection.execute(
                        """SELECT type, json_extract(data_json,'$.reason') AS reason FROM events
                           WHERE factory_id=? AND type IN ('scheduler.dispatch_deferred','scheduler.ready_work','scheduler.blocker_review')
                           ORDER BY id DESC LIMIT 1""", (factory_id,),
                    ).fetchone()
                    if not previous or previous['type'] != 'scheduler.dispatch_deferred' or previous['reason'] != str(error):
                        service._event(connection, factory_id, 'scheduler', 'scheduler.dispatch_deferred',
                                       task_id=tasks[0]['id'], data={'reason': str(error), 'role': 'team-lead'})
                    continue
            for task in tasks:
                service._event(connection, factory_id, 'scheduler', task['kind'], member_id=lead, task_id=task['id'],
                               data={**task['data'], **({'stage': task['stage']} if task['stage'] else {}), **({'resume': True} if resuming else {}),
                                     **({'replaces': replaced} if replaced else {})})
