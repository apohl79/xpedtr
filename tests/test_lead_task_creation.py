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


def test_implementer_takes_one_repository_per_task(tmp_path):
    service = Service(Database(tmp_path / "factory.db"))
    factory_id = service.execute("factory.create", {"name": "alpha"})["id"]
    repos = []
    for name in ("one", "two"):
        (tmp_path / name).mkdir()
        repos.append(service.execute("repo.add", {"path": str(tmp_path / name)}, factory_id=factory_id)["id"])
    with service.db.transaction() as connection:
        role_id = connection.execute(
            "SELECT id FROM roles WHERE factory_id = ? AND name = 'implementer' AND active = 1", (factory_id,),
        ).fetchone()["id"]
        for worker in ("split", "design", "single"):
            connection.execute(
                "INSERT INTO members(id, factory_id, handle, role_id, status, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, 'idle', 'now', 'now')", (worker, factory_id, worker, role_id),
            )

    def claim(worker, repo_ids, labels=()):
        task = service.execute("task.create", {"title": "Change", "repo_ids": repo_ids, "labels": list(labels)},
                               factory_id=factory_id)["id"]
        with service.db.transaction() as connection:
            connection.execute("UPDATE tasks SET stage='implement', state='ready' WHERE id=?", (task,))
        return service.execute("task.claim", {"id": task, "member_id": worker}, factory_id=factory_id)

    with pytest.raises(ServiceError, match="one repository"):
        claim("split", repos)
    assert claim("design", repos, labels=["design"])["assignee_id"] == "design"
    assert claim("single", repos[:1])["assignee_id"] == "single"
