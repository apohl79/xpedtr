"""Wake team leads for unowned, actionable work without claiming it for them."""

import sqlite3

from .service import Service, ServiceError


READY_WORK = """t.state = 'ready' AND t.assignee_id IS NULL AND t.blocked_on IS NULL
    AND NOT EXISTS (
        SELECT 1 FROM inbox_items item WHERE item.factory_id=t.factory_id AND item.status='open'
          AND json_extract(item.details_json,'$.task_id')=t.id
    )
    AND NOT EXISTS (
        SELECT 1 FROM task_dependencies d JOIN tasks dependency ON dependency.id = d.depends_on_id
        WHERE d.task_id = t.id AND dependency.state <> 'done'
    )"""


def _pending(connection: sqlite3.Connection, factory_id: str) -> tuple[str | None, list[sqlite3.Row]]:
    runnable = """SELECT m.id FROM members m JOIN roles r ON r.id=m.role_id
                  WHERE m.factory_id=? AND r.name='team-lead' AND m.status IN ('starting','idle','busy')
                    AND NOT EXISTS (SELECT 1 FROM events e WHERE e.member_id=m.id AND e.type='member.attached')
                  ORDER BY m.rowid"""
    lead = connection.execute(f"{runnable} LIMIT 1", (factory_id,)).fetchone()
    lead_id = lead['id'] if lead else None
    tasks = connection.execute(
        f"""WITH runnable AS ({runnable})
            SELECT t.id FROM tasks t JOIN factories f ON t.factory_id=f.id
            WHERE f.id=? AND f.status='active' AND {READY_WORK}
              AND NOT EXISTS (
                  SELECT 1 FROM events wake JOIN members recipient ON recipient.id=wake.member_id
                  WHERE wake.factory_id=f.id AND wake.task_id=t.id AND wake.type='scheduler.ready_work'
                    AND (wake.member_id IN (SELECT id FROM runnable)
                         OR (? IS NULL AND recipient.status IN ('failed','stopped')))
                    AND NOT EXISTS (
                        SELECT 1 FROM events change WHERE change.factory_id=f.id AND change.id>wake.id
                          AND ((change.task_id=t.id AND change.type IN ('task.transitioned','task.unblocked','scheduler.ready_work'))
                            OR (? IS NULL AND change.type IN ('role.configured','model.selected')
                                AND json_extract(change.data_json,'$.role')='team-lead'))
                    )
              ) ORDER BY t.created_at, t.id""",
        (factory_id, factory_id, lead_id, lead_id),
    ).fetchall()
    return lead_id, tasks


def dispatch_ready(service: Service) -> None:
    with service.db.connect() as connection:
        factories = connection.execute(
            f"""SELECT DISTINCT f.id FROM factories f JOIN tasks t ON t.factory_id=f.id
                WHERE f.status='active' AND {READY_WORK}"""
        ).fetchall()
    for factory in factories:
        factory_id = factory['id']
        with service.db.connect() as connection:
            if not _pending(connection, factory_id)[1]:
                continue
        with service.db.transaction() as connection:
            lead, tasks = _pending(connection, factory_id)
            if not tasks:
                continue
            if lead is None:
                try:
                    lead = service.member_spawn(
                        {'role': 'team-lead'}, factory_id=factory_id, actor='scheduler', automatic=True,
                    )['id']
                except ServiceError as error:
                    previous = connection.execute(
                        """SELECT type, json_extract(data_json,'$.reason') AS reason FROM events
                           WHERE factory_id=? AND type IN ('scheduler.dispatch_deferred','scheduler.ready_work')
                           ORDER BY id DESC LIMIT 1""", (factory_id,),
                    ).fetchone()
                    if not previous or previous['type'] != 'scheduler.dispatch_deferred' or previous['reason'] != str(error):
                        service._event(connection, factory_id, 'scheduler', 'scheduler.dispatch_deferred',
                                       task_id=tasks[0]['id'], data={'reason': str(error), 'role': 'team-lead'})
                    continue
            for task in tasks:
                service._event(connection, factory_id, 'scheduler', 'scheduler.ready_work',
                               member_id=lead, task_id=task['id'])
