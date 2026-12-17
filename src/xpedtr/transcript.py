from __future__ import annotations

import asyncio
import uuid
from typing import Any

from .db import Database, utc_now


# Xpedtr scheduler envelopes are machine input, even if a harness replays them as user text.
_PRIVATE_PREFIXES = ("Xpedtr event:", "Message msg_", "<environment_context>",
                     "<xkodr_internal_context", "# AGENTS.md instructions")
_SPEAKERS = {"agent_message_chunk": "agent", "user_message_chunk": "user"}


class Transcript:
    def __init__(self, db: Database, factory: str, member: str, run: str, token_hash: str, session: str | None):
        self.db = db
        self.factory, self.member, self.run, self.token_hash = factory, member, run, token_hash
        self.session = session
        self.active = False
        self.pending: dict[tuple[str, str], list[str]] = {}
        self.hidden: set[tuple[str, str]] = set()
        self.checked: set[tuple[str, str]] = set()
        self.unkeyed: tuple[str, str] | None = None
        self.timer: asyncio.TimerHandle | None = None

    def boundary(self) -> None:
        self.unkeyed = None

    def observe(self, params: dict[str, Any]) -> None:
        if not self.session or params.get("sessionId") != self.session:
            return
        update = params.get("update")
        if not isinstance(update, dict):
            return
        speaker = _SPEAKERS.get(update.get("sessionUpdate")) if isinstance(update.get("sessionUpdate"), str) else None
        content = update.get("content")
        if not speaker or not isinstance(content, dict) or content.get("type") != "text":
            return
        annotations = content.get("annotations")
        if annotations is not None and (not isinstance(annotations, dict) or (
            "audience" in annotations and not (isinstance(annotations["audience"], list) and "user" in annotations["audience"])
        )):
            return
        text = content.get("text")
        if not isinstance(text, str) or not text:
            return
        message_id = update.get("messageId")
        if isinstance(message_id, str) and message_id:
            key = (speaker, "id:" + message_id)
            self.boundary()
        elif self.active and message_id is None:
            # Without an ID there is no safe way to reconcile a history replay.
            if self.unkeyed is None or self.unkeyed[0] != speaker:
                self.unkeyed = (speaker, "live:" + uuid.uuid4().hex)
            key = self.unkeyed
        else:
            return
        if key in self.hidden:
            return
        self.pending.setdefault(key, []).append(text)
        if self.active and self.timer is None:
            self.timer = asyncio.get_running_loop().call_later(0.25, self.flush)

    def activate(self, session: str) -> None:
        if self.session != session:
            self.pending.clear()
        self.session = session
        self.flush()  # Successful session/load: replace keyed text, never append a replay.
        self.active = True

    def flush(self) -> None:
        if self.timer is not None:
            self.timer.cancel()
            self.timer = None
        if not self.pending:
            return
        with self.db.transaction() as con:
            if con.execute(
                """SELECT 1 FROM runs r JOIN members m ON m.factory_id = r.factory_id AND m.id = r.member_id
                   WHERE r.factory_id = ? AND r.member_id = ? AND r.id = ? AND r.ended_at IS NULL
                     AND r.transcript_ref = ? AND m.session_ref = r.transcript_ref AND m.token_hash = ?
                     AND m.status NOT IN ('failed', 'stopped')""",
                (self.factory, self.member, self.run, self.session, self.token_hash),
            ).fetchone() is None:
                self.pending.clear()
                return
            for key, parts in list(self.pending.items()):
                speaker, message_key = key
                text = "".join(parts)
                if speaker == "user" and key not in self.checked:
                    start = text.lstrip()
                    if start.startswith(_PRIVATE_PREFIXES):
                        self.hidden.add(key)
                        del self.pending[key]
                        continue
                    if any(p.startswith(start) for p in _PRIVATE_PREFIXES):
                        continue  # The first chunk alone may not identify a scheduler envelope.
                    self.checked.add(key)
                con.execute(
                    """INSERT INTO acp_messages(factory_id, member_id, session_id, speaker, message_key, text, created_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT(factory_id, member_id, session_id, speaker, message_key)
                       DO UPDATE SET text = CASE WHEN ? THEN acp_messages.text || excluded.text ELSE excluded.text END""",
                    (self.factory, self.member, self.session, speaker, message_key, text, utc_now(), self.active),
                )
                del self.pending[key]
