"""Persist the conditions a lead reviewed, not a periodic agent heartbeat."""

import json
import sqlite3

from .assignments import CAN_RESUME
from .service import Service


def conditions(connection: sqlite3.Connection, factory: str) -> dict[str, dict]:
    rows = connection.execute(
        """SELECT t.id, t.blocked_on, b.id AS revision, b.actor, b.data_json, owner.id AS owner,
                  (SELECT MAX(e.id) FROM events e WHERE e.factory_id=t.factory_id AND e.task_id=t.id
                   AND e.type IN ('evidence.added','finding.added','decision.recorded','task.assignment_released','inbox.answered')) AS evidence,
                  julianday(json_extract(b.data_json,'$.follow_up_at')) <= julianday('now') AS due,
                  owner.status IN ('failed','stopped') AS owner_unavailable,
                  (SELECT MAX(m.rowid) FROM messages m WHERE m.factory_id=t.factory_id AND m.task_id=t.id
                   AND m.from_member_id=owner.id) AS owner_message
           FROM tasks t LEFT JOIN events b ON b.id=(SELECT MAX(e.id) FROM events e WHERE e.factory_id=t.factory_id
               AND e.task_id=t.id AND e.type='task.blocked')
           LEFT JOIN members owner ON owner.id=coalesce(json_extract(b.data_json,'$.owner'),t.assignee_id)
           WHERE t.factory_id=? AND t.state IN ('blocked','waiting_user') AND NOT EXISTS (
               SELECT 1 FROM inbox_items q WHERE q.factory_id=t.factory_id AND q.status='open' AND q.kind='user.ask'
               AND json_extract(q.details_json,'$.task_id')=t.id) AND NOT EXISTS (
               -- An external hold placed after the assignee's own open receipt request waits on the operator.
               SELECT 1 FROM inbox_items q JOIN events r ON r.factory_id=q.factory_id
                   AND r.type='message.receipt_requested' AND json_extract(r.data_json,'$.inbox_id')=q.id
               JOIN members a ON a.id=t.assignee_id AND """ + CAN_RESUME + """
               WHERE q.factory_id=t.factory_id AND q.status='open' AND q.kind='approval'
               AND json_extract(q.details_json,'$.type')='message.receipt'
               AND json_extract(q.details_json,'$.task')=t.id AND json_extract(q.details_json,'$.member')=a.id
               AND r.task_id=t.id AND r.member_id=a.id AND r.id<b.id
               AND t.state='blocked' AND t.blocked_on='external')""", (factory,),
    )
    result = {}
    for row in rows:
        plan = json.loads(row['data_json'] or '{}')
        prerequisites = dict(connection.execute(
            """SELECT id, state FROM tasks WHERE factory_id=? AND (id=? OR id IN
               (SELECT depends_on_id FROM task_dependencies WHERE task_id=?))""",
            (factory, plan.get('wake_task'), row['id']),
        )) if row['blocked_on'] == 'task' else {}
        result[row['id']] = {
            'revision': row['revision'], 'actor': row['actor'], 'evidence': row['evidence'],
            'due': row['due'], 'owner': row['owner'], 'owner_unavailable': row['owner_unavailable'], 'owner_message': row['owner_message'],
            'dependencies': prerequisites,
        }
    return result


def pending_review(connection: sqlite3.Connection, factory: str) -> tuple[dict, list[str]]:
    current = conditions(connection, factory)
    if not current:
        return {}, []
    last = connection.execute(
        "SELECT data_json FROM events WHERE factory_id=? AND type='scheduler.blockers_reviewed' ORDER BY id DESC LIMIT 1",
        (factory,),
    ).fetchone()
    seen = json.loads(last[0]).get('conditions', {}) if last else {}
    return current, [task for task in current if current[task] != seen.get(task)]


def finish_review(service: Service, connection: sqlite3.Connection, factory: str, lead: str, wake_id: int) -> None:
    wake = connection.execute(
        "SELECT data_json FROM events WHERE factory_id=? AND id=? AND member_id=? AND type='scheduler.blocker_review'",
        (factory, wake_id, lead),
    ).fetchone()
    if not wake:
        return
    request = json.loads(wake[0])
    seen = request.get('conditions', {})
    current = conditions(connection, factory)
    stalled = []
    for task in request.get('tasks', []):
        state = current.get(task)
        if state is None:
            continue  # Unblocked, parked, finished, or now waiting on an open question.
        original = seen[task]
        reviewed = original.copy()
        if state['revision'] != original['revision'] and state['actor'] == lead:
            # The lead changed the plan during the turn, not before seeing the prompt.
            for key in ('revision', 'actor', 'due', 'owner', 'owner_unavailable', 'dependencies'):
                reviewed[key] = state[key]
        if state['evidence'] != original['evidence'] and not connection.execute(
            """SELECT 1 FROM events WHERE factory_id=? AND task_id=? AND id>? AND actor!=?
               AND type IN ('decision.recorded','evidence.added','finding.added','task.assignment_released','inbox.answered') LIMIT 1""",
            (factory, task, original['evidence'] or 0, lead),
        ).fetchone():
            reviewed['evidence'] = state['evidence']
        if state['owner'] == lead:
            reviewed['owner_message'] = state['owner_message']
        seen[task] = reviewed
        if reviewed != state:
            continue  # Evidence, deadline, prerequisite or owner changed independently during this turn.
        deps = state['dependencies'].values()
        active_prerequisite = any(s != 'done' for s in deps) and not any(s in ('backlog', 'rejected') for s in deps)
        if not state['owner_unavailable'] and not state['due'] and (state['due'] == 0 or active_prerequisite):
            continue
        stalled.append(task)
    service._event(connection, factory, 'scheduler', 'scheduler.blockers_reviewed', member_id=lead,
                   data={'event_id': wake_id, 'conditions': seen, 'unresolved': stalled})
    if not stalled:
        return
    recipient = connection.execute(
        """SELECT m.id FROM members m JOIN roles r ON r.id=m.role_id WHERE m.factory_id=? AND r.name='supervisor'
           AND NOT EXISTS (SELECT 1 FROM events e WHERE e.member_id=m.id AND e.type='member.attached')
           ORDER BY m.status NOT IN ('failed','stopped') DESC, m.rowid DESC LIMIT 1""", (factory,),
    ).fetchone()
    supervisor = recipient['id'] if recipient else None
    message = None
    if supervisor:
        # Reuse a handoff for this review; unrelated supervisor mail cannot stand in for it.
        pending = connection.execute(
            """SELECT m.id FROM messages m WHERE m.factory_id=? AND m.from_member_id=? AND m.to_member_id=?
               AND m.acknowledged_at IS NULL AND NOT EXISTS (SELECT 1 FROM json_each(?) task
                   WHERE m.task_id IS NOT task.value AND instr(m.body,task.value)=0)
               ORDER BY m.rowid DESC LIMIT 1""",
            (factory, lead, supervisor, json.dumps(stalled)),
        ).fetchone()
        if pending:
            message = pending['id']
        else:
            message = service.message_send(
                {'to': supervisor, 'body': 'Blocker review needs a decision for: ' + ', '.join(stalled) +
                 '. Inspect these cards with task.get. Resolve the wait, record a concrete owner and wake condition, '
                 'or park deferred work. Ask the operator only for decisions outside your authority.'},
                factory_id=factory, actor='scheduler', member_id=lead,
            )['id']
    service._event(connection, factory, 'scheduler', 'scheduler.blocker_escalated', member_id=lead,
                   data={'event_id': wake_id, 'tasks': stalled, 'supervisor_id': supervisor, 'message_id': message})


def supervision_gaps(con, factory):
    """Return missing actions by wait episode, not by the latest wording of a block."""
    gaps = {}
    for task, state in conditions(con, factory).items():
        deps = state['dependencies'].values()
        parked = any(s in ('rejected', 'backlog') for s in deps)
        if not parked and not state['due'] and not state['owner_unavailable'] and any(s != 'done' for s in deps):
            continue
        # Rewording a wait, posting a note or changing its owner is not a new episode.
        boundary = con.execute(
            """SELECT coalesce(max(id),0) FROM events WHERE factory_id=? AND task_id=?
               AND type IN ('task.created','task.transitioned','task.unblocked','inbox.answered')""",
            (factory, task),
        ).fetchone()[0]
        if not state['owner'] or state['owner_unavailable']:
            missing = 'available follow-up owner'
        elif parked:
            missing = 'prerequisite is deferred or rejected'
        elif state['due'] is None:
            missing = 'active prerequisite or documented contact with a next check'
        elif state['due']:
            missing = 'follow-up is overdue'
        else:
            # A newly extended deadline needs fresh contact after the previous check expired.
            expired = con.execute(
                """WITH plans AS (
                       SELECT julianday(json_extract(data_json,'$.follow_up_at')) AS due,
                              lead(julianday(ts)) OVER (ORDER BY id) AS replaced
                       FROM events WHERE factory_id=? AND task_id=? AND id>? AND type='task.blocked'
                   ) SELECT coalesce(max(due),0) FROM plans WHERE due<=replaced""",
                (factory, task, boundary),
            ).fetchone()[0]
            contact = con.execute(
                """SELECT 1 FROM events e JOIN messages m ON m.id=json_extract(e.data_json,'$.message_id')
                   JOIN members recipient ON recipient.id=m.to_member_id
                   WHERE e.factory_id=? AND e.task_id=? AND e.id>? AND julianday(e.ts)>? AND e.type='message.sent'
                   AND m.from_member_id=? AND recipient.id<>m.from_member_id
                   AND recipient.status NOT IN ('failed','stopped')
                   UNION ALL
                   SELECT 1 FROM events e JOIN evidence v ON v.id=json_extract(e.data_json,'$.evidence_id')
                   JOIN members m ON m.id=v.member_id JOIN roles r ON r.id=m.role_id
                   WHERE e.factory_id=? AND e.task_id=? AND e.id>? AND julianday(e.ts)>? AND e.type='evidence.added'
                   AND r.name='team-lead' AND v.kind='external-handoff' AND trim(v.ref)<>'' LIMIT 1""",
                (factory, task, boundary, expired, state['owner'], factory, task, boundary, expired),
            ).fetchone()
            if contact:
                continue
            missing = 'task-linked contact or external handoff receipt'
        gaps[task] = {'episode': boundary, 'missing': missing}
    return gaps
