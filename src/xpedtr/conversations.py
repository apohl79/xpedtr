"""Factory-scoped operator views of messages, inbox exchanges, and public ACP text."""

from __future__ import annotations

import json
import sqlite3
from typing import Any


_PAGE = 60
# An Inbox entry created from a message is the same exchange, not a second message.
_FACTORY_ENTRIES = """
WITH origins AS (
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
    WHERE i.factory_id = :factory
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
            AND msg.id=json_extract(i.details_json,'$.reply_message_id') AND msg.to_member_id=i.sender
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
), entries AS (
    SELECT *, 'pair:' || min(src,dst) || ':' || max(src,dst) AS thread FROM exchanges
)
"""


def conversations(
    connection: sqlite3.Connection, factory: str, data: dict[str, Any]
) -> dict[str, Any]:
    thread = data.get("thread_id")
    members = {
        row["id"]: row
        for row in connection.execute(
            """SELECT m.id,m.handle,m.session_ref,m.native_session_ref,m.status,r.name AS role,
                  b.member_id = m.id AS managed,
                  EXISTS (SELECT 1 FROM events e WHERE e.member_id=m.id AND e.type='member.attached') AS attached
           FROM members m JOIN roles r ON r.id=m.role_id
           LEFT JOIN factory_bootstrap b ON b.factory_id=m.factory_id WHERE m.factory_id=?
           ORDER BY managed DESC,m.created_at DESC,m.id""",
            (factory,),
        )
    }

    def label(key: str) -> str:
        if key in members:
            return f"@{members[key]['handle']} ({members[key]['role']})"
        return {"you": "You", "factory": "Factory"}.get(key, "Former member")

    params = {"factory": factory, "thread": thread}
    if thread is None:
        supervisor = next(
            (
                r["id"]
                for r in members.values()
                if r["role"] == "supervisor"
                and not r["attached"]
                and r["status"] in ("starting", "idle", "busy", "blocked")
            ),
            None,
        )
        target = f"pair:{supervisor}:you" if supervisor else None
        rows = [
            dict(r)
            for r in connection.execute(
                _FACTORY_ENTRIES
                + """
            SELECT thread AS id,min(src,dst) AS a,max(src,dst) AS b,count(*) AS count,max(ts) AS latest
            FROM entries GROUP BY thread""",
                params,
            )
        ]
        if target and not any(r["id"] == target for r in rows):
            rows.append(
                {"id": target, "a": supervisor, "b": "you", "count": 0, "latest": ""}
            )
        for row in rows:
            a, b = row.pop("a"), row.pop("b")
            row.update(
                kind="factory",
                title=f"{label(a)} ↔ {label(b)}",
                can_compose=row["id"] == target,
                member_id=supervisor if row["id"] == target else None,
            )
        transcripts = {
            (r["member_id"], r["session_id"]): (r["count"], r["latest"])
            for r in connection.execute(
                "SELECT member_id,session_id,count(*) AS count,max(created_at) AS latest FROM acp_messages WHERE factory_id=? GROUP BY member_id,session_id",
                (factory,),
            )
        }
        for m in members.values():
            if m["native_session_ref"]:
                transcripts.setdefault(
                    (m["id"], m["session_ref"] or m["native_session_ref"]), (0, "")
                )
        for (mid, sid), (count, latest) in transcripts.items():
            rows.append(
                {
                    "id": f"harness:{mid}:{sid}",
                    "kind": "harness",
                    "title": label(mid),
                    "member_id": mid,
                    "session_id": sid,
                    "count": count,
                    "latest": latest,
                    "can_compose": False,
                }
            )
        return {
            "threads": sorted(
                rows,
                key=lambda r: (r["id"] == target, r["latest"], r["id"]),
                reverse=True,
            )
        }

    if not isinstance(thread, str):
        raise ValueError("invalid conversation")
    if thread.startswith("harness:") and len(parts := thread.split(":", 2)) == 3:
        _, mid, sid = parts
        params.update(mid=mid, sid=sid)
        query = """WITH entries AS (
            SELECT printf('t:%020d',id) AS id,'transcript' AS kind,created_at AS ts,
                   CASE speaker WHEN 'user' THEN 'input' ELSE member_id END AS src,text AS body,
                   NULL AS task_id,NULL AS inbox_id,NULL AS status,NULL AS reply_to,:thread AS thread
            FROM acp_messages WHERE factory_id=:factory AND member_id=:mid AND session_id=:sid
        )"""
    else:
        query = _FACTORY_ENTRIES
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
            query
            + f"""
        SELECT id,kind,ts,src,body,task_id,inbox_id,status,reply_to FROM entries WHERE thread=:thread {window}
        ORDER BY ts DESC,id DESC LIMIT {_PAGE + 1}""",
            params,
        )
    ]
    older = len(rows) > _PAGE
    rows = rows[:_PAGE]
    for row in rows:
        src = row.pop("src")
        row.update(
            speaker="Session input" if src == "input" else label(src),
            member_id=src if src in members else None,
        )
    cursor = json.dumps([rows[-1]["ts"], rows[-1]["id"]]) if older else None
    return {"entries": rows[::-1], "next_before": cursor}
