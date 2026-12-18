import pytest

from test_dynamic_pipeline import add_member
from xpedtr.db import Database
from xpedtr.service import Service, ServiceError


def test_seven_day_archive_and_pending_delivery(tmp_path, monkeypatch):
    service = Service(Database(tmp_path / "factory.db"))
    factory = service.execute("factory.create", {"name": "archive"})["id"]

    def op(name, **args):
        return service.execute(name, args, factory_id=factory)

    def listed(**args):
        return {task["id"] for task in op("task.list", **args)}

    now = "2026-01-01T10:00:00.000+00:00"
    monkeypatch.setattr("xpedtr.service.utc_now", lambda: now)
    op("pipeline.set", stages=["new", "done"])
    old = op("task.create", title="Completed")["id"]
    pending = op("task.create", title="Report", labels=["user-delivery"])["id"]
    later = op("task.create", title="Finish later")["id"]
    active = op("task.create", title="Unfinished", depends_on=[old])["id"]
    op("task.transition", id=old, to="done")
    op("task.transition", id=pending, to="done")

    now = "2026-01-08T09:59:59.999+00:00"
    assert listed(view="archive") == set()
    op("task.update", id=old, patch={"title": "Updated after completion"})
    op("task.update", id=pending, patch={"labels": []})
    op("task.transition", id=later, to="done")

    now = "2026-01-08T10:00:00.000+00:00"
    assert listed(view="archive") == {old}
    assert listed(view="board") == {active, later, pending}
    assert listed(view="board", state="done") == {pending, later}
    assert listed() == {old, pending, later, active}
    assert op("task.show", id=old)["state"] == "done"
    assert op("task.show", id=active)["depends_on"] == [old]
    add_member(service, factory, "supervisor", "super")
    service.execute_member("super", "message.send", {
        "to": "user", "body": "Completed report.", "task_id": pending, "completion": True,
    })
    assert listed(view="archive") == {old, pending}
    with pytest.raises(ServiceError, match="board or archive"):
        listed(view="invalid")
