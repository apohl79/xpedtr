"""Factory-scoped operator views of messages, inbox exchanges, and public ACP text."""

from __future__ import annotations

import json
import sqlite3
from typing import Any


_PAGE = 60
# An Inbox entry created from a message is the same exchange, not a second message.
_FACTORY_ENTRIES = """
WITH people AS (
    SELECT m.id, m.harness_id, CASE WHEN r.name='supervisor' THEN 'supervisor' ELSE m.id END AS person
    FROM members m JOIN roles r ON r.id=m.role_id WHERE m.factory_id=:factory
), origins AS (
    SELECT json_extract(data_json, '$.inbox_id') AS ask, COALESCE(member_id, actor) AS sender
    FROM events WHERE factory_id = :factory
    AND type IN ('user.ask.created','role.default_update_proposed','permission.requested')
), items AS (
    SELECT i.*, m.body AS message_body,
           COALESCE(m.from_member_id, json_extract(i.details_json,'$.member_id'),
                    CASE WHEN origins.sender LIKE 'mem_%' THEN origins.sender END, 'factory') AS sender,
           COALESCE(m.task_id,json_extract(i.details_json,'$.task_id')) AS task_id
    FROM inbox_items i
    LEFT JOIN messages m ON m.factory_id = i.factory_id AND m.id = json_extract(i.details_json,'$.message_id')
    LEFT JOIN origins ON origins.ask = i.id
    WHERE i.factory_id = :factory AND i.kind != 'operator.alert'
), exchanges(id,kind,ts,src,dst,body,task_id,inbox_id,status,reply_to) AS (
    SELECT 'm:' || m.id,'message',m.created_at,
           COALESCE(m.from_member_id,CASE WHEN m.to_user THEN 'factory' ELSE 'you' END),
           COALESCE(m.to_member_id,CASE WHEN m.to_user THEN 'you' ELSE 'factory' END),
           m.body,m.task_id,NULL,
           CASE WHEN m.acknowledged_at IS NOT NULL THEN 'acknowledged' WHEN m.delivered_at IS NOT NULL THEN 'delivered' ELSE 'queued' END,NULL
    FROM messages m WHERE m.factory_id = :factory AND m.id NOT IN (
        SELECT json_extract(details_json,'$.message_id') FROM items WHERE json_extract(details_json,'$.message_id') IS NOT NULL
        UNION ALL
        SELECT msg.id FROM items i JOIN messages msg ON msg.factory_id=:factory
            AND msg.id=json_extract(i.details_json,'$.reply_message_id')
            JOIN people target ON target.id=msg.to_member_id
            JOIN people origin ON origin.id=i.sender AND origin.person=target.person
    )
    UNION ALL
    SELECT 'q:' || id,'question',created_at,sender,'you',
           summary || CASE WHEN message_body IS NOT NULL AND message_body != summary THEN char(10)||char(10)||message_body ELSE '' END
               || CASE WHEN why != '' AND why != summary AND why != COALESCE(message_body,'') THEN char(10)||char(10)||why ELSE '' END,
           task_id,id,status,NULL FROM items
    UNION ALL
    SELECT 'r:' || id,'answer',resolved_at,'you',sender,
           COALESCE(json_extract(answer_json,'$'),status),task_id,id,status,summary
    FROM items i WHERE resolved_at IS NOT NULL AND EXISTS (
        SELECT 1 FROM events e WHERE e.factory_id=:factory
        AND e.type IN ('inbox.answered','inbox.approved','inbox.rejected')
        AND e.actor='user' AND json_extract(e.data_json,'$.inbox_id')=i.id
    )
), participants AS (
    SELECT x.*,coalesce(s.person,x.src) AS sender,coalesce(d.person,x.dst) AS recipient
    FROM exchanges x LEFT JOIN people s ON s.id=x.src LEFT JOIN people d ON d.id=x.dst
), replay AS (
    SELECT a.id,p.person,a.speaker,
           first_value(a.id) OVER history AS first_id,first_value(a.created_at) OVER history AS first_ts,
           row_number() OVER (PARTITION BY p.person,p.harness_id,a.session_id,a.speaker,a.message_key ORDER BY a.id DESC) AS newest
    FROM acp_messages a JOIN people p ON p.id=a.member_id WHERE a.factory_id=:factory
    WINDOW history AS (PARTITION BY p.person,p.harness_id,a.session_id,a.speaker,a.message_key ORDER BY a.id)
), entries AS (
    SELECT id,kind,ts,sender AS src,body,task_id,inbox_id,status,reply_to,
           min(sender,recipient) AS a,max(sender,recipient) AS b FROM participants
    UNION ALL
    SELECT printf('t:%020d',r.first_id),'transcript',r.first_ts,
           CASE r.speaker WHEN 'user' THEN 'input' ELSE r.person END,m.text,NULL,NULL,NULL,NULL,r.person,'you'
    FROM replay r JOIN acp_messages m ON m.id=r.id WHERE r.newest=1
)
"""


def direct_recipients(connection: sqlite3.Connection, factory: str) -> dict[str, str]:
    targets = {}
    for r in connection.execute(
        """SELECT m.id,r.name FROM members m JOIN roles r ON r.id=m.role_id
           JOIN factories f ON f.id=m.factory_id LEFT JOIN factory_bootstrap b ON b.factory_id=m.factory_id
           WHERE f.id=? AND f.status='active' AND m.status IN ('starting','idle','busy','blocked')
             AND NOT EXISTS (SELECT 1 FROM events e WHERE e.member_id=m.id AND e.type='member.attached')
           ORDER BY (b.member_id=m.id) DESC,m.created_at DESC,m.id""",
        (factory,),
    ):
        person = "supervisor" if r["name"] == "supervisor" else r["id"]
        targets.setdefault(f"pair:{person}:you", r["id"])
    return targets


def conversations(
    connection: sqlite3.Connection, factory: str, data: dict[str, Any]
) -> dict[str, Any]:
    thread = data.get("thread_id")
    members = {
        r["id"]: r
        for r in connection.execute(
            """SELECT m.id,m.handle,r.name AS role,m.native_session_ref FROM members m JOIN roles r ON r.id=m.role_id
           WHERE m.factory_id=? ORDER BY m.created_at DESC,m.id""",
            (factory,),
        )
    }

    def label(key: str) -> str:
        if key in members:
            return f"@{members[key]['handle']} ({members[key]['role']})"
        return {
            "you": "You",
            "factory": "Factory",
            "supervisor": "Supervisor",
            "input": "Session input",
        }.get(key, "Former member")

    params = {"factory": factory}
    if thread is None:
        targets = direct_recipients(connection, factory)
        summaries = {
            (r["a"], r["b"]): (r["count"], r["latest"])
            for r in connection.execute(
                _FACTORY_ENTRIES
                + "SELECT a,b,count(*) AS count,max(ts) AS latest FROM entries GROUP BY a,b",
                params,
            )
        }
        native = {}
        for m in members.values():
            person = "supervisor" if m["role"] == "supervisor" else m["id"]
            key = f"pair:{person}:you"
            if key in targets or m["native_session_ref"]:
                summaries.setdefault((person, "you"), (0, ""))
            if m["native_session_ref"] and (
                key not in targets or m["id"] == targets[key]
            ):
                native.setdefault(key, m["id"])
        rows = []
        for (a, b), (count, latest) in summaries.items():
            key = f"pair:{a}:{b}"
            rows.append(
                dict(
                    id=key,
                    kind="direct" if b == "you" else "peer",
                    title=label(a) if b == "you" else f"{label(a)} ↔ {label(b)}",
                    member_id=targets.get(key),
                    can_compose=key in targets,
                    native_member_id=native.get(key),
                    count=count,
                    latest=latest,
                )
            )
        return {
            "threads": sorted(
                rows,
                key=lambda r: (r["id"] == "pair:supervisor:you", r["latest"], r["id"]),
                reverse=True,
            )
        }

    if not isinstance(thread, str):
        raise ValueError("invalid conversation")
    parts = thread.split(":")
    if len(parts) != 3 or parts[0] != "pair":
        raise ValueError("invalid conversation")
    params.update(a=parts[1], b=parts[2])
    before = data.get("before")
    window = ""
    if before is not None:
        cursor = json.loads(before) if isinstance(before, str) else None
        if (
            not isinstance(cursor, list)
            or len(cursor) != 2
            or not all(isinstance(s, str) for s in cursor)
        ):
            raise ValueError("invalid conversation cursor")
        params.update(stamp=cursor[0], entry=cursor[1])
        window = "AND (ts,id) < (:stamp,:entry)"
    rows = [
        dict(row)
        for row in connection.execute(
            _FACTORY_ENTRIES
            + f"""
        SELECT id,kind,ts,src,body,task_id,inbox_id,status,reply_to FROM entries WHERE a=:a AND b=:b {window}
        ORDER BY ts DESC,id DESC LIMIT {_PAGE + 1}""",
            params,
        )
    ]
    older = len(rows) > _PAGE
    rows = rows[:_PAGE]
    for row in rows:
        src = row.pop("src")
        row.update(
            speaker=label(src),
            right=src in (params["b"], "input"),
            member_id=src if src in members else None,
        )
    cursor = json.dumps([rows[-1]["ts"], rows[-1]["id"]]) if older else None
    return {"entries": rows[::-1], "next_before": cursor}
