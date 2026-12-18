import asyncio
import json

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from xpedtr.db import Database
from xpedtr.delivery import pending_deliveries
from xpedtr.mcp_server import create_mcp
from xpedtr.service import Service
from test_dynamic_pipeline import add_member


def test_selective_handoffs_through_mcp_and_operator_chat(tmp_path):
    path = tmp_path / "delivery.db"
    service = Service(Database(path))
    factory = service.execute("factory.create", {"name": "delivery"})["id"]
    def op(operation, **args):
        return service.execute(operation, args, factory_id=factory)
    op("pipeline.set", stages=["new", "done"])
    add_member(service, factory, "supervisor", "supervisor-test")
    # Even granting another role permission to contact the user must not let it sign a handoff.
    op("role.update", name="implementer", patch={"permissions": ["user.ask", "message.send"]})
    add_member(service, factory, "implementer", "impl-test")

    async def run():
        manager, endpoint = create_mcp(service)
        async with manager.run():
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=endpoint),
                                         headers={"Authorization": "Bearer supervisor-test"}) as client:
                async with streamable_http_client("http://localhost/mcp", http_client=client) as streams:
                    async with ClientSession(*streams[:2]) as session:
                        await session.initialize()
                        async def call(name, expect_error=False, **args):
                            result = await session.call_tool(name, args)
                            assert bool(result.isError) == expect_error, result
                            return result.content[0].text if expect_error else json.loads(result.content[0].text)
                        task = (await call("task.create", title="Commissioned report", labels=["user-delivery"]))["id"]
                        other = (await call("task.create", title="Internal milestone"))["id"]
                        args = {"to": "user", "task": task, "completion": True, "body": "Reviewed report: 12 tests passed."}
                        assert "Done task" in await call("message.send", expect_error=True, **args)
                        op("task.transition", id=other, to="done")
                        op("task.transition", id=task, to="done")
                        with Database(path).connect() as con:
                            pending = pending_deliveries(con, factory)
                            assert [(p["id"], p["title"]) for p in pending] == [(task, "Commissioned report")]
                        assert (await call("task.get", id=task))["delivery_status"] == "pending"
                        await call("message.send", to="user", task=task, body="Do you also need an appendix?")
                        op("task.update", id=task, patch={"labels": []})
                        with service.db.connect() as con:
                            assert pending_deliveries(con, factory) == pending
                        client.headers["Authorization"] = "Bearer impl-test"
                        assert "only the supervisor" in await call("message.send", expect_error=True, **args)
                        client.headers["Authorization"] = "Bearer supervisor-test"
                        sent = await call("message.send", **args)
                        assert sent == await call("message.send", **args)
                        delivered = await call("task.get", id=task)
                        assert delivered["completion_message"]["id"] == sent["id"] and delivered["delivery_status"] == "delivered"
                        entries = op("conversation.list", thread_id="pair:supervisor:you")["entries"]
                        assert [(e["kind"], e["body"]) for e in entries if e["id"] == "m:" + sent["id"]] == [("message", args["body"])]
                        assert len(op("inbox.list")) == 1  # only the actual question
                        with Database(path).connect() as con:
                            assert pending_deliveries(con, factory) == []
                        # Periodic review can recover an unmarked result without routing all Done cards.
                        await call("message.send", to="user", task=other, completion=True, body="Recovered result.")
                        for _ in range(2):
                            op("task.update", id=other, patch={"labels": ["user-delivery"]})
                        with service.db.connect() as con:
                            assert pending_deliveries(con, factory) == []
                        late = op("task.create", title="Flagged retrospectively")["id"]
                        op("task.transition", id=late, to="done")
                        for _ in range(2):
                            op("task.update", id=late, patch={"labels": ["user-delivery"]})
                        with service.db.connect() as con:
                            assert [p["id"] for p in pending_deliveries(con, factory)] == [late]
    asyncio.run(run())
