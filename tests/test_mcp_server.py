import asyncio
import hashlib
import json

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from xpedtr.mcp_server import create_mcp
from xpedtr.db import Database
from xpedtr.service import Service


class RecordingService:
    def __init__(self):
        self.calls = []

    def execute_member(self, token, operation, payload):
        self.calls.append((token, operation, payload))
        return {"operation": operation, "member_token": "must-not-escape"}


def test_real_sdk_transport_and_fail_closed():
    async def run():
        service = RecordingService()
        manager, endpoint = create_mcp(service)
        async with manager.run():
            transport = httpx.ASGITransport(app=endpoint)
            async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as client:
                response = await client.post("/mcp")
                assert response.status_code == 401
            async with httpx.AsyncClient(
                transport=transport,
                headers={"Authorization": "Bearer member-secret"},
            ) as client:
                async with streamable_http_client("http://localhost/mcp", http_client=client) as streams:
                    async with ClientSession(streams[0], streams[1]) as session:
                        await session.initialize()
                        tools = await session.list_tools()
                        assert {"factory.context", "task.get", "member.spawn", "role.update", "retro.facts"} <= {
                            tool.name for tool in tools.tools
                        }
                        assert "status.report" not in {tool.name for tool in tools.tools}
                        result = await session.call_tool("finding.add", {"task": "task-1", "severity": "major", "body": "problem"})
                        assert not result.isError
                        assert service.calls[-1] == ("member-secret", "finding.add", {"task_id": "task-1", "severity": "major", "body": "problem"})
                        result = await session.call_tool("member.spawn", {"role": "reviewer"})
                        assert "member_token" not in json.loads(result.content[0].text)
                        result = await session.call_tool("task.claim", {"id": "task-1", "member_id": "other"})
                        assert result.isError
                        assert len(service.calls) == 2

        manager, endpoint = create_mcp(object())
        async with manager.run():
            transport = httpx.ASGITransport(app=endpoint)
            async with httpx.AsyncClient(transport=transport, headers={"Authorization": "Bearer token"}) as client:
                async with streamable_http_client("http://localhost/mcp", http_client=client) as streams:
                    async with ClientSession(streams[0], streams[1]) as session:
                        await session.initialize()
                        result = await session.call_tool("member.list", {})
                        assert result.isError
                        assert "authorization is unavailable" in result.content[0].text

    asyncio.run(run())


def test_sdk_service_factory_isolation_and_payloads(tmp_path):
    service = Service(Database(tmp_path / "factory.db"))
    alpha = service.execute("factory.create", {"name": "alpha"})
    service.execute("policy.set", {"key": "autonomy", "value": "ask"}, factory_id=alpha["id"])
    beta = service.execute("factory.create", {"name": "beta"})
    other_task = service.execute("task.create", {"title": "other"}, factory_id=beta["id"])
    role = service.execute("role.update", {
        "name": "supervisor",
        "patch": {"permissions": ["task.*", "member.*", "message.send", "finding.add",
                                  "evidence.add", "decision.*", "user.ask", "role.*"]},
    }, factory_id=alpha["id"])
    beta_role = service.execute("role.show", {"name": "reviewer"}, factory_id=beta["id"])
    with service.db.transaction() as connection:
        connection.execute(
            """INSERT INTO harnesses(id, kind, command, args_json, env_allowlist_json,
               supports_json, authority_json, priority, installed, healthy, created_at, updated_at)
               VALUES ('test-harness', 'acp', '/bin/true', '[]', '[]',
               '{"native_resume_verified":true}', '{}', 0, 1, 1, 'now', 'now')"""
        )
        connection.execute(
            """INSERT INTO models(id, harness_id, provider_model, cost_class)
               VALUES ('test-model', 'test-harness', 'model', 'free-local')"""
        )
        connection.execute(
            """INSERT INTO members(id, factory_id, handle, role_id, status, token_hash, created_at, updated_at)
               VALUES (?, ?, ?, ?, 'idle', ?, 'now', 'now')""",
            ("member-a", alpha["id"], "agent", role["id"], hashlib.sha256(b"valid-token").hexdigest()),
        )
        connection.execute(
            """INSERT INTO members(id, factory_id, handle, role_id, status, token_hash, created_at, updated_at)
               VALUES (?, ?, ?, ?, 'idle', ?, 'now', 'now')""",
            ("member-b", beta["id"], "reviewer", beta_role["id"], hashlib.sha256(b"beta-token").hexdigest()),
        )
    recovery_task = service.task_create(
        {"title": "same-card release", "acceptance_criteria": ["replacement pickup"]},
        factory_id=alpha["id"],
    )["id"]
    service.task_transition({"id": recovery_task, "to": "ready"}, factory_id=alpha["id"])
    recovery_worker = service.member_spawn(
        {"role": "implementer", "task": recovery_task}, factory_id=alpha["id"],
    )
    service.task_transition({"id": recovery_task, "to": "plan"}, factory_id=alpha["id"])
    service.task_transition({"id": recovery_task, "to": "implement"}, factory_id=alpha["id"])
    service.task_block(
        {"id": recovery_task, "on": "member", "reason": "worker failed"},
        factory_id=alpha["id"],
    )
    with service.db.transaction() as connection:
        connection.execute("UPDATE members SET status='failed' WHERE id=?", (recovery_worker["id"],))

    async def run():
        manager, endpoint = create_mcp(service)
        async with manager.run():
            transport = httpx.ASGITransport(app=endpoint)
            async with httpx.AsyncClient(transport=transport, headers={"Authorization": "Bearer valid-token"}) as client:
                async with streamable_http_client("http://localhost/mcp", http_client=client) as streams:
                    async with ClientSession(streams[0], streams[1]) as session:
                        await session.initialize()
                        tool_names = {tool.name for tool in (await session.list_tools()).tools}
                        assert "task.assignment.release" in tool_names

                        async def call(name, args, *, error=False):
                            result = await session.call_tool(name, args)
                            assert bool(result.isError) == error, (name, result)
                            return result.content[0].text if error else json.loads(result.content[0].text)

                        context = await call("factory.context", {})
                        assert context["factory"]["id"] == alpha["id"]
                        released = await call("task.assignment.release", {
                            "id": recovery_task, "expected_member": recovery_worker["id"], "clear_member_wait": (await call("task.get", {"id": recovery_task}))["blocker_plan"]["event_id"],
                        })
                        assert (released["state"], released["stage"], released["assignee_id"]) == (
                            "in_progress", "implement", None,
                        )
                        assert {"task.link", "evidence.reconcile", "task.implementation.complete"} <= tool_names
                        assert "child task not found" in await call("task.implementation.complete", {
                            "id": recovery_task, "child": "task_missing", "expected_member": recovery_worker["id"],
                            "reason": "no implementer can return",
                        }, error=True)
                        assert "expected parent does not match" in await call("task.link", {
                            "id": recovery_task, "parent_id": recovery_task, "expected_parent_id": "task_stale",
                        }, error=True)
                        assert "child task not found" in await call("evidence.reconcile", {
                            "task": recovery_task, "child": "task_missing", "sha256": "0" * 64,
                            "review": "evid_a", "verify": "evid_b", "decision": "dec_c",
                        }, error=True)
                        review = {"at": "2099-01-03T10:00:00+02:00", "reason": "Check the dependency"}
                        deferred = await call("factory.review_later", review)
                        assert deferred == {**review, "at": "2099-01-03T08:00:00.000+00:00"}
                        for at in ("invalid", "2099-01-03T10:00:00", "2000-01-01T10:00:00Z"):
                            await call("factory.review_later", {**review, "at": at}, error=True)
                        await call("factory.review_later", {**review, "reason": "   "}, error=True)
                        await call("factory.review_later", {**review, "factory_id": beta["id"]}, error=True)
                        event_filter = {"type": "factory.review_deferred"}
                        [event] = service.execute("events", event_filter, factory_id=alpha["id"])
                        assert event["data"] == deferred and event["member_id"] == "member-a"
                        task = await call("task.create", {"title": "original", "body": "body", "acceptance_criteria": ["done"]})
                        task_id = task["id"]
                        assert (await call("task.get", {"id": task_id}))["title"] == "original"
                        assert "not found" in await call("task.get", {"id": other_task["id"]}, error=True)
                        assert (await call("task.list", {"filter": {"stage": "new"}}))[0]["id"] == task_id
                        assert (await call("task.update", {"id": task_id, "patch": {"title": "changed"}}))["title"] == "changed"
                        await call("task.transition", {"id": task_id, "to": "ready", "note": "ready"})
                        await call("task.claim", {"id": task_id})
                        await call("task.block", {"id": task_id, "on": "external", "reason": "waiting"})
                        await call("task.unblock", {"id": task_id})
                        assert (await call("finding.add", {"task": task_id, "severity": "major", "body": "bug"}))["task_id"] == task_id
                        assert (await call("evidence.add", {"task": task_id, "kind": "test", "ref": "test-ref", "summary": "passed"}))["task_id"] == task_id
                        assert "member-a" in {member["id"] for member in await call("member.list", {})}
                        msg = await call("message.send", {"to": "agent", "body": "hello", "task": task_id})
                        assert msg["task_id"] == task_id
                        assert (await call("message.ack", {"id": msg["id"]}))["acknowledged_at"]
                        decision = await call("decision.record", {"question": "why", "answer": "because", "scope": "task", "task": task_id})
                        assert decision["task_id"] == task_id
                        assert (await call("decision.search", {"query": "because"}))[0]["id"] == decision["id"]
                        ask = await call("user.ask", {"summary": "question", "why": "needed", "time_needed": "1 min", "options": ["yes"], "task": task_id})
                        assert ask["details"]["task_id"] == task_id
                        await call("role.update", {"name": "new-role", "patch": {"instructions": "review", "permissions": []}, "scope": "factory"})
                        assert (await call("role.get", {"name": "new-role"}))["instructions"] == "review"
                        await call("retro.facts", {"since": "2020-01-01T00:00:00+00:00"})
                        await call("member.spawn", {"role": "new-role", "task": task_id}, error=True)
                        worker_task = await call("task.create", {"title": "worker task", "acceptance_criteria": ["done"]})
                        await call("task.transition", {"id": worker_task["id"], "to": "ready"})
                        spawned = await call("member.spawn", {"role": "new-role", "task": worker_task["id"], "model": "test-model", "harness": "test-harness", "handle": "worker"})
                        assert spawned["current_task_id"] == worker_task["id"]
                        assert (await call("task.get", {"id": worker_task["id"]}))["assignee_id"] == spawned["id"]
                        assert spawned["model_id"] == "test-model"
                        assert spawned["handle"] == "worker"
                        assert "member_token" not in spawned
                        await call("member.stop", {"id": spawned["id"]})
                        await call("member.stop", {"id": "member-a"})
                        assert "revoked" in await call("factory.context", {}, error=True)
            async with httpx.AsyncClient(transport=transport, headers={"Authorization": "Bearer beta-token"}) as client:
                async with streamable_http_client("http://localhost/mcp", http_client=client) as streams:
                    async with ClientSession(streams[0], streams[1]) as session:
                        await session.initialize()
                        result = await session.call_tool("factory.context", {})
                        assert json.loads(result.content[0].text)["factory"]["id"] == beta["id"]
                        result = await session.call_tool("task.get", {"id": task_id})
                        assert result.isError and "not found" in result.content[0].text
                        result = await session.call_tool("factory.review_later", review)
                        assert result.isError and "permission denied" in result.content[0].text
                        from xpedtr.mcp_readiness import tool_failure
                        output = result.model_dump(by_alias=True, exclude={'isError'})
                        update = {'sessionUpdate': 'tool_call_update', 'title': 'xpedtr: factory.review_later',
                                  'status': 'failed', 'rawOutput': output}
                        assert not tool_failure(update)
                        output['_meta'] = None
                        assert tool_failure(update)
                        assert service.execute("events", event_filter, factory_id=beta["id"]) == []
                        thread = "pair:member-b:you"
                        direct = service.execute("conversation.send", {"thread_id": thread, "body": "Status?"}, factory_id=beta["id"])
                        reply = {"to": "user", "in_reply_to": direct["id"], "body": "Ready"}
                        result = await session.call_tool("message.send", reply)
                        assert not result.isError and json.loads(result.content[0].text)["from_member_id"] == "member-b"
                        history = service.execute("conversation.list", {"thread_id": thread}, factory_id=beta["id"])
                        assert [row["body"] for row in history["entries"]] == ["Status?", "Ready"]
                        assert service.execute("inbox.list", {}, factory_id=beta["id"]) == []
                        result = await session.call_tool("message.send", reply)
                        assert result.isError and "no pending operator chat" in result.content[0].text
                        result = await session.call_tool("task.create", {"title": "not permitted"})
                        assert result.isError and "permission denied" in result.content[0].text

    asyncio.run(run())


def test_assignee_reads_approved_original_messages_over_mcp_without_changing_them(tmp_path):
    service = Service(Database(tmp_path / "factory.db"))
    service.setup()
    with service.db.transaction() as connection:
        connection.execute(
            """INSERT INTO harnesses(id, kind, command, args_json, env_allowlist_json,
               supports_json, authority_json, priority, installed, healthy, created_at, updated_at)
               VALUES ('test-harness', 'acp', '/bin/true', '[]', '[]',
               '{"native_resume_verified":true}', '{}', 0, 1, 1, 'now', 'now')"""
        )
    fid = service.factory_create({"name": "receipts", "bootstrap_supervisor": False})["id"]
    service.policy_set({"key": "autonomy", "value": "ask"}, factory_id=fid)
    parent = service.task_create({"title": "integrate", "acceptance_criteria": ["ok"]}, factory_id=fid)["id"]
    service.task_transition({"id": parent, "to": "ready"}, factory_id=fid)
    child = service.task_create({"title": "review", "acceptance_criteria": ["ok"], "parent_id": parent}, factory_id=fid)["id"]
    owner = service.member_spawn({"role": "integrator", "task": parent}, factory_id=fid)
    reviewer, lead = (service.member_spawn({"role": role}, factory_id=fid) for role in ("reviewer", "team-lead"))
    body = "Review of revision 13\n\n- exact *original* text"
    sent = service.execute_member(reviewer["member_token"], "message.send", {"to": lead["id"], "body": body, "task_id": child})
    private = service.execute_member(reviewer["member_token"], "message.send", {"to": lead["id"], "body": "unrelated"})
    messages = [{"task": child, "id": sent["id"]}]

    async def session_for(token, use):
        manager, endpoint = create_mcp(service)
        async with manager.run():
            transport = httpx.ASGITransport(app=endpoint)
            async with httpx.AsyncClient(transport=transport, headers={"Authorization": f"Bearer {token}"}) as client:
                async with streamable_http_client("http://localhost/mcp", http_client=client) as streams:
                    async with ClientSession(streams[0], streams[1]) as session:
                        await session.initialize()

                        async def call(args, *, error=False):
                            result = await session.call_tool("message.receipt", args)
                            assert bool(result.isError) == error, result
                            return result.content[0].text if error else json.loads(result.content[0].text)

                        await use(session, call)

    async def owner_flow(session, call):
        assert "message.receipt" in {tool.name for tool in (await session.list_tools()).tools}
        assert "receipt not available" in await call({"task": parent, "messages": [{"task": parent, "id": private["id"]}]}, error=True)
        await call({"task": parent, "messages": messages, "member": owner["id"]}, error=True)
        request = await call({"task": parent, "messages": messages})
        assert request["status"] == "approval_required"
        assert "has not approved" in await call({"task": parent, "messages": messages, "approval": request["approval"]}, error=True)
        service.inbox_approve({"id": request["approval"]}, factory_id=fid)
        before = service.message_list({}, factory_id=fid), service.execute("events", {}, factory_id=fid)
        [receipt] = (await call({"task": parent, "messages": messages, "approval": request["approval"]}))["receipts"]
        assert (receipt["id"], receipt["task_id"], receipt["body"]) == (sent["id"], child, body)
        assert (receipt["from"]["member_id"], receipt["to"]["member_id"]) == (reviewer["id"], lead["id"])
        assert receipt["created_at"] == sent["created_at"] and receipt["acknowledged_at"] is None
        assert receipt["provenance"]["type"] == "message.sent" and receipt["provenance"]["actor"] == reviewer["id"]
        assert before == (service.message_list({}, factory_id=fid), service.execute("events", {}, factory_id=fid))
        return_approval.append(request["approval"])

    async def stranger_flow(session, call):
        assert "permission denied" in await call(
            {"task": parent, "messages": messages, "approval": return_approval[0]}, error=True)

    return_approval = []
    asyncio.run(session_for(owner["member_token"], owner_flow))
    asyncio.run(session_for(lead["member_token"], stranger_flow))
