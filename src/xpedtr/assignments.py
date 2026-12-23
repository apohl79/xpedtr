import sqlite3


WORKER_ROLES = ('implementer', 'reviewer', 'verifier', 'integrator')
# Member ``a`` can still act on its card: live, or parked by the scheduler while the card is held.
CAN_RESUME = """(a.status IN ('starting','idle','busy','blocked') OR (a.status='stopped' AND 'assignment_inactive'=(
    SELECT json_extract(s.data_json,'$.reason') FROM events s
    WHERE s.member_id=a.id AND s.type='member.stopped' ORDER BY s.id DESC LIMIT 1)))"""


def assignment_slot_available(connection: sqlite3.Connection, factory_id: str) -> bool:
    return bool(connection.execute(
        """SELECT (SELECT COUNT(*) FROM members m JOIN roles r ON r.id=m.role_id
                   WHERE m.factory_id=f.id AND r.name IN (?,?,?,?)
                     AND EXISTS (SELECT 1 FROM member_assignments a WHERE a.member_id=m.id)
                     AND m.status IN ('starting','idle','busy','blocked')
                     AND NOT EXISTS (SELECT 1 FROM events e WHERE e.factory_id=f.id AND e.member_id=m.id
                                     AND e.type='member.attached')) < f.concurrency_cap
           FROM factories f WHERE f.id=?""", (*WORKER_ROLES, factory_id),
    ).fetchone()[0])


def member_slot_available(connection: sqlite3.Connection, factory_id: str, role_name: str) -> bool:
    """Admission for a coordinator or a member spawned without a bounded assignment."""
    if role_name == 'investigator':
        return True  # Health work uses a host turn slot, not a factory task assignment.
    sibling = {'team-lead': 'supervisor', 'supervisor': 'team-lead'}.get(role_name)
    return bool(connection.execute(
        """SELECT (SELECT COUNT(*) FROM members m LEFT JOIN roles r ON r.id=m.role_id
                   WHERE m.factory_id=f.id AND m.status IN ('starting','idle','busy','blocked')
                     AND (r.name IS NOT 'investigator' OR r.source IS NOT 'monitor')
                     AND (? IS NULL OR (r.name IS NOT ? AND NOT EXISTS (
                         SELECT 1 FROM member_assignments a WHERE a.member_id=m.id)))) < f.concurrency_cap
           FROM factories f WHERE f.id=?""", (sibling, sibling, factory_id),
    ).fetchone()[0])
