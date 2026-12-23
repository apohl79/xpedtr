"""Proof of board access for one scheduled harness connection."""

import hashlib
import json
import secrets
from dataclasses import dataclass, field

from . import health


@dataclass
class Probe:
    member_id: str
    challenge: str = field(default_factory=lambda: secrets.token_hex(12))
    confirmed: bool = False
    receipt: str | None = None
    reply: str = ''

    def observe(self, text):
        if self.receipt and isinstance(text, str):
            self.reply = (self.reply + text)[-256:]
            if self.receipt in self.reply:
                self.confirmed = True

    @property
    def prompt(self):
        return ('Xpedtr connection check only. Discover the native Xpedtr MCP tool factory.context '
                'using tool_search with query "xpedtr factory.context" if available, even if an earlier '
                'turn failed. If missing, search once more for "xpedtr". Use only a discovered tool. '
                f'Call it with {{"challenge":"{self.challenge}"}} if its schema accepts challenge, otherwise '
                'call it without arguments. If the call returns a receipt, reply with that exact receipt. '
                'Otherwise reply READY on success or UNAVAILABLE and a short error on failure. '
                'No shell, CLI, direct API, other board tools, or work on previous messages.')



def supervisor_binding(con, member):
    # Restart creates a new member row, but the native thread keeps the first supervisor's path.
    return con.execute(
        """SELECT m.id FROM members m JOIN roles r ON r.id = m.role_id
           WHERE m.factory_id = ? AND m.harness_id = ? AND m.session_ref = ?
             AND r.name = 'supervisor'
             AND NOT EXISTS (SELECT 1 FROM events WHERE member_id = m.id AND type = 'member.attached')
           ORDER BY m.rowid LIMIT 1""",
        (member["factory_id"], member["harness_id"], member["session_ref"]),
    ).fetchone()["id"]


def digest(token):
    return hashlib.sha256(token.encode()).hexdigest()


def report(service, member_id, reason):
    """Keep every observed fault, with one diagnosis per unverified connection episode."""
    with service.db.transaction() as con:
        row = con.execute('''SELECT m.factory_id, r.name, r.source FROM members m JOIN roles r ON r.id=m.role_id
                             WHERE m.id=?''', (member_id,)).fetchone()
        if not row:
            return
        factory = row['factory_id']
        service._event(con, factory, 'mcp', 'mcp.failed', member_id=member_id, data={'reason': reason})
        if row['name'] == 'investigator' and row['source'] == 'monitor':
            return
        event = con.execute('SELECT last_insert_rowid()').fetchone()[0]
        pending = con.execute('''SELECT i.id FROM inbox_items i WHERE i.factory_id=? AND kind='operator.alert'
            AND json_extract(details_json,'$.incident')='mcp_failure' AND json_extract(details_json,'$.member_id')=?
            AND status='open' AND json_extract(details_json,'$.terminal_event') IS NULL
            AND EXISTS (SELECT 1 FROM events opened WHERE opened.factory_id=i.factory_id AND opened.type='health.opened'
                AND json_extract(opened.data_json,'$.inbox_id')=i.id AND opened.id > COALESCE(
                    (SELECT max(verified.id) FROM events verified WHERE verified.member_id=?
                     AND verified.type='mcp.verified'), 0))
            ORDER BY i.rowid DESC LIMIT 1''', (factory, member_id, member_id)).fetchone()
        if pending:
            con.execute("""UPDATE inbox_items SET details_json=json_set(details_json,'$.failure_reason',?) WHERE id=?""",
                        (f'{reason}. Inspect mcp.failed events through {event}.', pending[0]))
            return pending[0]
        return health._alert(service, con, factory, 'mcp_failure', [member_id, event], 'MCP connection failed',
                             'Check session discovery, authentication and the board bridge. Do not replay ambiguous work.',
                             member_id=member_id, failure_reason=reason)


def needs_check(con, member_id):
    row = con.execute("""SELECT type FROM events WHERE member_id=?
        AND type IN ('mcp.verified','mcp.failed') ORDER BY id DESC LIMIT 1""", (member_id,)).fetchone()
    return row and row[0] == 'mcp.failed'


def needs_reconciliation(con, member_id):
    """Return the pending reconciliation's reason, or None once a turn was started for it."""
    row = con.execute("""SELECT type, data_json FROM events WHERE member_id=?
        AND type IN ('mcp.reconciliation_pending','mcp.reconciliation_started') ORDER BY id DESC LIMIT 1""",
        (member_id,)).fetchone()
    if row and row[0] == 'mcp.reconciliation_pending':
        return json.loads(row[1]).get('reason') or 'mcp_restored'


def tool_failure(update):
    """Classify structured harness errors without retaining tool input or output."""
    if update.get('sessionUpdate') == 'tool_call_update' and update.get('status') == 'failed':
        if str(update.get('title', '')).lower().startswith('xpedtr:'):
            output = update.get('rawOutput') or {}
            meta = output.get('_meta') if isinstance(output, dict) else None
            if isinstance(meta, dict) and meta.get('xpedtr/boardRejected') is True:
                return None
            if not isinstance(output, dict) or not output.get('isError') or 'invalid or revoked member token' in str(output):
                return 'ACP Xpedtr tool call failed'
    item = update.get('item')
    if (update.get('type') == 'item.completed' and isinstance(item, dict)
            and item.get('type') == 'mcp_tool_call' and item.get('server') == 'xpedtr' and item.get('error')):
        return 'Codex Xpedtr tool call failed'
    if update.get('type') == 'system' and update.get('subtype') == 'init':
        for server in update.get('mcp_servers') or []:
            if isinstance(server, dict) and server.get('name') == 'xpedtr' and server.get('status') == 'failed':
                return 'Claude Xpedtr server failed'
    return None
