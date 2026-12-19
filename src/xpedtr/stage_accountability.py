"""Escalate idle assignments until the board records a disposition."""

from . import health


# A transition can retain the same owner. Key interventions to the last change,
# not to a member, a handoff, or an acknowledgement.
_ACTIVE = """SELECT t.factory_id, t.id AS task, t.title, t.stage, t.assignee_id AS owner,
    r.name AS role, (SELECT MAX(e.id) FROM events e WHERE e.factory_id=t.factory_id AND e.task_id=t.id
     AND e.type IN ('task.claimed','task.transitioned','task.unblocked')) AS episode,
    (SELECT MAX(e.id) FROM events e WHERE e.factory_id=t.factory_id AND e.task_id=t.id
     AND e.type IN ('task.claimed','task.unblocked')) AS wake_start
    FROM tasks t JOIN factories f ON f.id=t.factory_id JOIN members m ON m.id=t.assignee_id
    JOIN roles r ON r.id=m.role_id
    WHERE f.status='active' AND t.state IN ('ready','in_progress')
    AND NOT EXISTS (SELECT 1 FROM inbox_items q WHERE q.factory_id=t.factory_id AND q.status='open'
        AND q.kind='user.ask' AND json_extract(q.details_json,'$.task_id')=t.id)"""


_IDLE = _ACTIVE + " AND m.status='idle'"


def live_alerts(con, factory):
    return {row[0] for row in con.execute(f"""WITH active AS ({_ACTIVE})
        SELECT i.id FROM inbox_items i JOIN active a ON a.factory_id=i.factory_id
        AND json_extract(i.details_json,'$.episode')=CAST(a.episode AS TEXT)
        WHERE i.factory_id=? AND i.kind='operator.alert' AND i.status='open'
        AND json_extract(i.details_json,'$.incident')='stage_stalled'""", (factory,))}


def _due(con, now):
    return con.execute(f"""WITH active AS ({_IDLE})
        SELECT a.*, json_extract(last.data_json,'$.level') AS level
        FROM active a LEFT JOIN events last ON last.id=(
            SELECT MAX(e.id) FROM events e WHERE e.factory_id=a.factory_id AND e.task_id=a.task
            AND e.type='scheduler.stage_intervention' AND e.id>a.episode)
        WHERE (last.id IS NULL AND (
            EXISTS (SELECT 1 FROM events wake JOIN events done ON done.factory_id=wake.factory_id
                AND done.member_id=a.owner AND done.type='scheduler.prompt_completed'
                AND json_extract(done.data_json,'$.event_id')=wake.id
                WHERE wake.factory_id=a.factory_id AND wake.task_id=a.task AND wake.id>=a.wake_start
                AND wake.type IN ('task.claimed','member.spawn_requested','task.unblocked'))
            OR EXISTS (SELECT 1 FROM events sent JOIN messages msg ON msg.id=json_extract(sent.data_json,'$.message_id')
                WHERE sent.factory_id=a.factory_id AND sent.task_id=a.task AND sent.id>a.wake_start
                AND sent.type='message.sent' AND msg.to_member_id=a.owner AND msg.delivered_at IS NOT NULL)))
        OR (json_extract(last.data_json,'$.level')!='investigator'
            AND julianday(last.ts)<=julianday(COALESCE(?, 'now'),'-5 minutes'))""", (now,)).fetchall()


def reconcile(service, *, now=None):
    with service.db.connect() as con:
        if not _due(con, now):
            return
    with service.db.transaction() as con:
        for row in _due(con, now):
            factory, task, owner = row['factory_id'], row['task'], row['owner']
            recipient = con.execute("""SELECT m.id, r.name FROM members m JOIN roles r ON r.id=m.role_id
                WHERE m.factory_id=? AND m.id<>? AND m.status IN ('starting','idle','busy')
                AND ((r.name='team-lead' AND ? IS NULL AND ?!='team-lead') OR r.name='supervisor')
                AND NOT EXISTS (SELECT 1 FROM events e WHERE e.factory_id=m.factory_id
                    AND e.member_id=m.id AND e.type='member.attached')
                ORDER BY r.name='team-lead' DESC, m.id=(SELECT COALESCE(json_extract(c.data_json,'$.assigned_by'),c.actor)
                    FROM events c WHERE c.factory_id=m.factory_id AND c.task_id=? AND c.type='task.claimed'
                    ORDER BY c.id DESC LIMIT 1) DESC, m.rowid DESC LIMIT 1""",
                (factory, owner, row['level'], row['role'], task)).fetchone() if row['level'] != 'supervisor' else None
            member, level = recipient or (None, 'investigator')
            if not recipient:
                reason = f"Task {task} remains at {row['stage']} after {owner} finished a turn. Check handoffs and restore coordination."
                health._alert(service, con, factory, 'stage_stalled', row['episode'],
                              'Stage needs recovery', reason, task_id=task, member_id=owner, failure_reason=reason)
            service._event(con, factory, 'scheduler', 'scheduler.stage_intervention', task_id=task,
                           member_id=member, data={'episode': row['episode'], 'owner': owner,
                                                   'stage': row['stage'], 'level': level})


def next_intervention(con, member):
    row = con.execute(f"""WITH active AS ({_IDLE})
        SELECT a.*, e.id, EXISTS (SELECT 1 FROM events sent JOIN messages msg
            ON msg.id=json_extract(sent.data_json,'$.message_id') WHERE sent.factory_id=a.factory_id
            AND sent.task_id=a.task AND sent.type='message.sent' AND sent.id>a.wake_start
            AND msg.from_member_id=a.owner AND msg.to_member_id=e.member_id) AS handoff
        FROM events e JOIN active a ON a.task=e.task_id AND a.factory_id=e.factory_id
        WHERE e.factory_id=? AND e.member_id=? AND e.type='scheduler.stage_intervention'
        AND json_extract(e.data_json,'$.episode')=a.episode AND json_extract(e.data_json,'$.owner')=a.owner
        AND NOT EXISTS (SELECT 1 FROM messages pending WHERE pending.factory_id=e.factory_id
            AND pending.task_id=e.task_id AND pending.to_member_id=e.member_id AND pending.delivered_at IS NULL)
        AND NOT EXISTS (SELECT 1 FROM events newer WHERE newer.factory_id=e.factory_id
            AND newer.task_id=e.task_id AND newer.type=e.type AND newer.id>e.id)
        AND NOT EXISTS (SELECT 1 FROM events done WHERE done.factory_id=e.factory_id AND done.member_id=e.member_id
            AND ((done.type='scheduler.prompt_completed' AND json_extract(done.data_json,'$.event_id')=e.id)
                OR (done.type='scheduler.handoff_checked' AND json_extract(done.data_json,'$.claim_id')=a.episode)))
        ORDER BY e.id LIMIT 1""", (member['factory_id'], member['id'])).fetchone()
    if not row:
        return None
    missing = member['role_name'] == 'team-lead' and not row['handoff']
    issue = 'missing assignment handoff' if missing else 'unresolved stage'
    prompt = (f"Xpedtr event: {issue}. Task {row['task']}: {row['title']}. Owner {row['owner']} finished a turn "
              f"but the task remains at {row['stage']}. Check current evidence and messages before acting. "
              "Advance authorized work, secure the next owner or record a specific blocker. Request missing evidence "
              "from the owner if needed. Do not repeat work, bypass gates or treat a handoff as success.")
    if missing:
        return 'handoff', str(row['episode']), prompt
    return 'stage', str(row['id']), prompt
