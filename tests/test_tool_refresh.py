import asyncio
from pathlib import Path

import pytest

from xpedtr import tool_refresh
from xpedtr.service import ServiceError

from test_member_authorization import member, service  # noqa: F401


def test_control_socket_follows_the_adapter_arguments():
    env = {"XKODR_HOME": "/x"}
    default = Path("/x/app-server-control/app-server-control.sock")
    assert tool_refresh.control_socket([], env) == (default, True)
    assert tool_refresh.control_socket(["--socket", str(default)], env) == (default, True)
    assert tool_refresh.control_socket(["--socket=/tmp/other.sock"], env) == (Path("/tmp/other.sock"), False)
    with pytest.raises(ValueError):
        tool_refresh.control_socket(["--url", "ws://127.0.0.1:1"], env)


def test_steer_targets_active_turn_and_returns_false_when_idle(monkeypatch):
    calls = []
    active = True

    async def rpc(_socket, method, params):
        calls.append((method, params))
        if method == "thread/resume":
            turns = [{"id": "turn-old", "status": "completed"}]
            if active:
                turns.append({"id": "turn-active", "status": "inProgress"})
            return {"thread": {"turns": turns}}
        return {}

    monkeypatch.setattr(tool_refresh, "_xkodr_review_rpc", rpc)

    async def scenario():
        nonlocal active
        assert await tool_refresh.steer(Path("/tmp/xkodr.sock"), "thread-1", "pause now")
        active = False
        assert not await tool_refresh.steer(Path("/tmp/xkodr.sock"), "thread-1", "pause now")

    asyncio.run(scenario())
    assert calls[1] == ("turn/steer", {
        "threadId": "thread-1",
        "expectedTurnId": "turn-active",
        "input": [{"type": "text", "text": "pause now"}],
    })
    assert [method for method, _ in calls].count("turn/steer") == 1


def test_restart_approval_is_scoped_to_member_session_and_catalog(service):
    factory = service.execute("factory.create", {"name": "alpha"})["id"]
    row = {"id": member(service, factory, "supervisor", "boss"), "factory_id": factory, "handle": "boss"}
    with service.db.transaction() as con:
        con.execute("UPDATE members SET session_ref='thread-1' WHERE id='boss'")
        item = tool_refresh.request_restart(service, con, row, "thread-1", "digest-1", "/x.sock", "reload refused")
        assert tool_refresh.request_restart(service, con, row, "thread-1", "digest-1", "/x.sock", "again") == item
        assert tool_refresh.approved_restart(con, row, "thread-1", "digest-1") is None
    with pytest.raises(ServiceError, match="approved or rejected"):
        service.execute("inbox.answer", {"id": item, "answer": "yes"}, factory_id=factory)
    service.execute("inbox.approve", {"id": item}, factory_id=factory)
    with service.db.transaction() as con:
        assert tool_refresh.approved_restart(con, row, "thread-1", "digest-1") == (item, "/x.sock")
        assert tool_refresh.approved_restart(con, row, "thread-2", "digest-1") is None
        assert tool_refresh.approved_restart(con, row, "thread-1", "digest-2") is None
        assert tool_refresh.approved_restart(con, {**row, "id": "other"}, "thread-1", "digest-1") is None
        con.execute("UPDATE inbox_items SET details_json=json_set(details_json,'$.used_event',1) WHERE id=?", (item,))
        assert tool_refresh.approved_restart(con, row, "thread-1", "digest-1") is None
        # A spent approval is never reused: the same scope files nothing new and stays unapproved.
        assert tool_refresh.request_restart(service, con, row, "thread-1", "digest-1", "/x.sock", "again") == item


def test_restart_approval_is_refused_after_the_session_changed(service):
    factory = service.execute("factory.create", {"name": "alpha"})["id"]
    row = {"id": member(service, factory, "supervisor", "boss"), "factory_id": factory, "handle": "boss"}
    with service.db.transaction() as con:
        con.execute("UPDATE members SET session_ref='thread-2' WHERE id='boss'")
        item = tool_refresh.request_restart(service, con, row, "thread-1", "digest-1", "/x.sock", "reload refused")
    with pytest.raises(ServiceError, match="member or session changed"):
        service.execute("inbox.approve", {"id": item}, factory_id=factory)
    service.execute("inbox.reject", {"id": item}, factory_id=factory)
