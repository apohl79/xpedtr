import hashlib

import pytest

from xpedtr.db import Database
from xpedtr.service import Service, ServiceError


def test_fresh_lead_can_create_task_without_granting_implementer(tmp_path):
    service = Service(Database(tmp_path / "factory.db"))
    factory_id = service.execute("factory.create", {"name": "alpha"})["id"]
    with service.db.transaction() as connection:
        for role in ("supervisor", "implementer"):
            role_id = connection.execute(
                "SELECT id FROM roles WHERE factory_id = ? AND name = ? AND active = 1",
                (factory_id, role),
            ).fetchone()["id"]
            connection.execute(
                """
                INSERT INTO members(id, factory_id, handle, role_id, status, token_hash, created_at, updated_at)
                VALUES (?, ?, ?, ?, 'idle', ?, 'now', 'now')
                """,
                (role, factory_id, role, role_id, hashlib.sha256(role.encode()).hexdigest()),
            )

    task = service.execute_member("supervisor", "task.create", {"title": "Refined request"})
    assert service.execute("task.show", {"id": task["id"]}, factory_id=factory_id)["title"] == "Refined request"
    with pytest.raises(ServiceError, match="permission denied: task.create"):
        service.execute_member("implementer", "task.create", {"title": "Not authorized"})
