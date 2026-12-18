"""Durable, opt-in supervisor handoffs. A task reaches Done only once."""

import sqlite3


LABEL = "user-delivery"


def pending_deliveries(connection: sqlite3.Connection, factory_id: str) -> list[dict]:
    return [dict(row) for row in connection.execute(
        """SELECT t.id,t.title,e.id AS revision FROM events e
           JOIN tasks t ON t.id=e.task_id AND t.factory_id=e.factory_id
           WHERE e.factory_id=? AND e.type='task.delivery_requested' AND t.state='done'
             AND NOT EXISTS (SELECT 1 FROM events d WHERE d.factory_id=e.factory_id
                             AND d.task_id=e.task_id AND d.type='task.delivered') ORDER BY e.id""",
        (factory_id,),
    )]


def receipt(connection: sqlite3.Connection, factory_id: str, task_id: str) -> sqlite3.Row | None:
    return connection.execute(
        """SELECT m.* FROM events e JOIN messages m ON m.factory_id=e.factory_id
           AND m.id=json_extract(e.data_json,'$.message_id')
           WHERE e.factory_id=? AND e.task_id=? AND e.type='task.delivered' LIMIT 1""",
        (factory_id, task_id),
    ).fetchone()
