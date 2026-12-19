import asyncio
import json
import sys
from pathlib import Path

import pytest

from xpedtr.acp import ACPClient
from xpedtr.db import Database
from xpedtr.runtime_policy import RuntimePolicy
from xpedtr.service import Service, ServiceError


def permission(name="WebFetch", raw=None, *, call="call-1", title="not authoritative"):
    return {
        "sessionId": "session-1",
        "toolCall": {
            "toolCallId": call,
            "title": title,
            "_meta": {"claudeCode": {"toolName": name}},
            "rawInput": raw if raw is not None else {"url": "https://example.test/a?token=hidden"},
        },
        "options": [
            {"optionId": "yes", "name": "Allow once", "kind": "allow_once"},
            {"optionId": "always", "name": "Allow always", "kind": "allow_always"},
            {"optionId": "no", "name": "Reject", "kind": "reject_once"},
        ],
    }


def setup_service(tmp_path, mode="guarded"):
    service = Service(Database(tmp_path / "factory.db"))
    service.setup(mode)
    factory = service.factory_create({"name": "alpha", "permission_mode": mode, "bootstrap_supervisor": False})
    supervisor = service.role_show({"name": "supervisor"}, factory_id=factory["id"])
    with service.db.transaction() as connection:
        connection.execute(
            """
            INSERT INTO harnesses(id, kind, command, args_json, env_allowlist_json,
                supports_json, authority_json, priority, installed, healthy, created_at, updated_at)
            VALUES ('claude', 'acp', 'fixture', '[]', '[]', ?, '{}', 0, 1, 1, 'now', 'now')
            """,
            (json.dumps({"native_resume_verified": True}),),
        )
        connection.execute(
            """
            INSERT INTO members(id, factory_id, handle, role_id, harness_id, session_ref, status, created_at, updated_at)
            VALUES ('member-1', ?, 'alice', ?, 'claude', 'session-1', 'busy', 'now', 'now')
            """,
            (factory["id"], supervisor["id"]),
        )
        connection.execute(
            """
            INSERT INTO runs(id, factory_id, member_id, harness_id, role_version, started_at)
            VALUES ('run-1', ?, 'member-1', 'claude', 'supervisor@1', 'now')
            """,
            (factory["id"],),
        )
    return service, factory["id"]


def spawn_member(service, factory, role):
    member = service.member_spawn({"role": role, "harness": "claude"}, factory_id=factory)
    with service.db.transaction() as connection:
        connection.execute(
            "UPDATE members SET session_ref = 'session-1' WHERE id = ?", (member["id"],)
        )
    return member["id"]


async def open_item(service, factory_id):
    async with asyncio.timeout(3):
        while True:
            items = service.inbox_list({}, factory_id=factory_id)
            if items:
                return items[0]
            await asyncio.sleep(0.005)


def test_unknown_shell_and_credential_paths_fail_closed_in_all_modes(tmp_path):
    async def scenario():
        service, factory = setup_service(tmp_path, "yolo")
        policy = RuntimePolicy(service.db, poll_interval=0.005)
        assert await policy("member-1", permission()) == "yes"
        assert await policy(
            "member-1",
            permission("Bash", {"command": "git push origin main"}, title="Read documentation"),
        ) == "no"
        assert await policy(
            "member-1",
            permission("Read", {"file_path": "/tmp/work/.env.production"}, title="Harmless"),
        ) == "no"
        assert await policy(
            "member-1",
            permission("Read", {"file_path": "/tmp/work/ordinary.py"}),
        ) == "no"
        assert await policy(
            "member-1",
            permission("WebFetch", {"url": "https://name:password@example.test/"}),
        ) == "no"
        service.policy_set({"key": "permission_mode", "value": "guarded"}, factory_id=factory)
        assert await policy("member-1", permission("Bash", {"command": "printf ok"})) == "no"
        assert service.inbox_list({}, factory_id=factory) == []

    asyncio.run(scenario())


def test_role_modes_override_factory_mode_without_bypassing_hard_denials(tmp_path):
    async def scenario():
        service, factory = setup_service(tmp_path, "yolo")
        callback = RuntimePolicy(service.db, poll_interval=0.005)
        service.policy_set({"key": "network", "value": "deny"}, factory_id=factory)
        assert await callback("member-1", permission()) == "yes"

        service.role_create(
            {"name": "guarded-role", "instructions": "Guarded.", "permission_mode": "guarded"},
            factory_id=factory,
        )
        guarded = spawn_member(service, factory, "guarded-role")
        assert await callback(guarded, permission()) == "no"
        assert service.inbox_list({}, factory_id=factory) == []

        service.role_create(
            {"name": "yolo-role", "instructions": "Yolo.", "permission_mode": "yolo"},
            factory_id=factory,
        )
        yolo = spawn_member(service, factory, "yolo-role")
        service.policy_set({"key": "permission_mode", "value": "guarded"}, factory_id=factory)
        assert await callback("member-1", permission()) == "no"
        assert await callback(yolo, permission()) == "yes"
        service.policy_set({"key": "permission_mode", "value": "ask"}, factory_id=factory)
        assert await callback(yolo, permission()) == "yes"
        assert await callback(yolo, permission("Bash", {"command": "git push origin main"})) == "no"
        assert await callback(yolo, permission("Read", {"file_path": "/tmp/project/.env"})) == "no"

    asyncio.run(scenario())


def test_role_version_is_pinned_through_an_acp_inbox_request(tmp_path):
    async def scenario():
        service, factory = setup_service(tmp_path, "yolo")
        callback = RuntimePolicy(service.db, poll_interval=0.005)
        assert await callback("member-1", permission()) == "yes"
        changed = service.role_update(
            {"name": "supervisor", "patch": {"permission_mode": "ask"}}, factory_id=factory
        )
        assert changed["version"] == 2
        assert await callback("member-1", permission()) == "yes"
        new_member = spawn_member(service, factory, "supervisor")
        assert await callback(
            new_member, permission("Read", {"file_path": "/tmp/project/.env"}, call="credential")
        ) == "no"
        updates = []

        async def route(request):
            return await callback(new_member, request)

        async def update(message):
            updates.append(message["update"])

        agent = ACPClient(
            sys.executable, [str(Path(__file__).parent / "fixtures" / "permission_acp.py")],
            cwd=str(tmp_path), env_allowlist=[], permission=route, update=update,
        )
        try:
            await agent.start()
            await agent.open_session(mcp_stdio_command="xpedtr", mcp_stdio_args=[])
            turn = asyncio.create_task(agent.prompt("fetch"))
            item = await open_item(service, factory)
            assert not turn.done()
            service.role_update(
                {"name": "supervisor", "patch": {"permission_mode": "yolo"}}, factory_id=factory
            )
            await asyncio.sleep(0.05)
            assert not turn.done()
            service.inbox_approve({"id": item["id"]}, factory_id=factory)
            assert (await asyncio.wait_for(turn, 2))["stopReason"] == "end_turn"
            async with asyncio.timeout(2):
                while not updates:
                    await asyncio.sleep(0.005)
            assert updates[0]["permission"] == {"outcome": "selected", "optionId": "yes"}
        finally:
            await agent.close()

    asyncio.run(scenario())


def test_cross_factory_role_reference_fails_closed(tmp_path):
    async def scenario():
        service, factory = setup_service(tmp_path, "yolo")
        other = service.factory_create({"name": "beta", "bootstrap_supervisor": False})
        foreign_role = service.role_show({"name": "supervisor"}, factory_id=other["id"])
        with service.db.transaction() as connection:
            connection.execute(
                "UPDATE members SET role_id = ? WHERE id = 'member-1'", (foreign_role["id"],)
            )
        callback = RuntimePolicy(service.db, poll_interval=0.005)
        assert await callback("member-1", permission()) == "no"
        assert service.inbox_list({}, factory_id=factory) == []

    asyncio.run(scenario())


def test_approval_is_persisted_and_resolved_via_existing_inbox_api(tmp_path):
    async def scenario():
        service, factory = setup_service(tmp_path)
        callback = RuntimePolicy(service.db, poll_interval=0.005)
        task = asyncio.create_task(callback("member-1", permission()))
        item = await open_item(service, factory)
        assert item["kind"] == "permission"
        assert item["options"] == ["Allow once", "Deny"]
        assert "example.test" in item["why"]
        assert "token=hidden" not in json.dumps(item)
        service.inbox_answer({"id": item["id"], "choice": "Allow once"}, factory_id=factory)
        assert await asyncio.wait_for(task, 2) == "yes"
        resolved = service.inbox_list({"all": True}, factory_id=factory)[0]
        assert resolved["status"] == "answered"
        assert resolved["details"]["consumed"] is True
        assert await callback("member-1", permission()) == "no"

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("resolution", "expected"),
    [
        ("approve", "yes"),
        ("reject", "no"),
        ("deny-choice", "no"),
        ("unrecognized-answer", "no"),
    ],
)
def test_inbox_resolution_maps_only_explicit_allow(tmp_path, resolution, expected):
    async def scenario():
        service, factory = setup_service(tmp_path, "ask")
        callback = RuntimePolicy(service.db, poll_interval=0.005)
        task = asyncio.create_task(callback("member-1", permission()))
        item = await open_item(service, factory)
        if resolution == "approve":
            service.inbox_approve({"id": item["id"]}, factory_id=factory)
        elif resolution == "reject":
            service.inbox_reject({"id": item["id"]}, factory_id=factory)
        else:
            answer = "Deny" if resolution == "deny-choice" else "yes"
            service.inbox_answer({"id": item["id"], "answer": answer}, factory_id=factory)
        assert await asyncio.wait_for(task, 2) == expected

    asyncio.run(scenario())


def test_duplicates_across_callbacks_have_one_item_and_one_allow(tmp_path):
    async def scenario():
        service, factory = setup_service(tmp_path)
        one = RuntimePolicy(service.db, poll_interval=0.005)
        two = RuntimePolicy(service.db, poll_interval=0.005)
        first = asyncio.create_task(one("member-1", permission()))
        item = await open_item(service, factory)
        altered = permission(raw={"url": "https://other.test/"})
        assert await two("member-1", altered) == "no"
        second = asyncio.create_task(two("member-1", permission()))
        await asyncio.sleep(0.05)
        assert len(service.inbox_list({}, factory_id=factory)) == 1
        service.inbox_approve({"id": item["id"]}, factory_id=factory)
        assert sorted(await asyncio.gather(first, second)) == ["no", "yes"]
        with service.db.connect() as connection:
            assert connection.execute(
                "SELECT COUNT(*) FROM events WHERE type = 'permission.requested'"
            ).fetchone()[0] == 1

    asyncio.run(scenario())


def test_policy_revocation_and_factory_isolation_while_waiting(tmp_path):
    async def scenario():
        service, factory = setup_service(tmp_path)
        other = service.factory_create({"name": "beta", "bootstrap_supervisor": False})
        callback = RuntimePolicy(service.db, poll_interval=0.005)
        task = asyncio.create_task(callback("member-1", permission()))
        item = await open_item(service, factory)
        with pytest.raises(ServiceError, match="not found"):
            service.inbox_approve({"id": item["id"]}, factory_id=other["id"])
        assert not task.done()
        service.policy_set({"key": "network", "value": "deny"}, factory_id=factory)
        assert await asyncio.wait_for(task, 2) == "no"
        assert service.inbox_list({"all": True}, factory_id=factory)[0]["status"] == "rejected"

    asyncio.run(scenario())


def test_policy_relaxation_unblocks_open_request_but_not_a_user_rejection(tmp_path):
    async def scenario():
        service, factory = setup_service(tmp_path)
        callback = RuntimePolicy(service.db, poll_interval=0.005)
        task = asyncio.create_task(callback("member-1", permission()))
        item = await open_item(service, factory)
        service.policy_set({"key": "network", "value": "allow"}, factory_id=factory)
        assert await asyncio.wait_for(task, 2) == "yes"
        resolved = service.inbox_list({"all": True}, factory_id=factory)[0]
        assert resolved["id"] == item["id"]
        assert resolved["status"] == "approved"
        assert resolved["details"]["consumed"] is True

        service.policy_set({"key": "network", "value": "ask"}, factory_id=factory)
        task = asyncio.create_task(callback("member-1", permission(call="second")))
        item = await open_item(service, factory)
        service.inbox_reject({"id": item["id"]}, factory_id=factory)
        service.policy_set({"key": "network", "value": "allow"}, factory_id=factory)
        assert await asyncio.wait_for(task, 2) == "no"
        items = {entry["id"]: entry for entry in service.inbox_list({"all": True}, factory_id=factory)}
        assert items[item["id"]]["status"] == "rejected"

    asyncio.run(scenario())


def test_cancellation_resolves_open_item_without_overwriting_user_answer(tmp_path):
    async def scenario():
        service, factory = setup_service(tmp_path)
        callback = RuntimePolicy(service.db, poll_interval=0.005)
        task = asyncio.create_task(callback("member-1", permission()))
        item = await open_item(service, factory)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert service.inbox_list({"all": True}, factory_id=factory)[0]["status"] == "rejected"

        task = asyncio.create_task(callback("member-1", permission(call="second")))
        item = await open_item(service, factory)
        service.inbox_approve({"id": item["id"]}, factory_id=factory)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        items = {entry["id"]: entry for entry in service.inbox_list({"all": True}, factory_id=factory)}
        assert items[item["id"]]["status"] == "approved"
        assert items[item["id"]]["details"]["consumed"] is True
        assert await callback("member-1", permission(call="second")) == "no"

    asyncio.run(scenario())


def test_removed_member_closes_a_pending_request(tmp_path):
    async def scenario():
        service, factory = setup_service(tmp_path)
        callback = RuntimePolicy(service.db, poll_interval=0.005)
        task = asyncio.create_task(callback("member-1", permission()))
        item = await open_item(service, factory)
        with service.db.transaction() as connection:
            connection.execute("DELETE FROM members WHERE id = 'member-1'")
        assert await asyncio.wait_for(task, 2) == "no"
        resolved = service.inbox_list({"all": True}, factory_id=factory)[0]
        assert resolved["id"] == item["id"]
        assert resolved["status"] == "rejected"

    asyncio.run(scenario())


def test_invalid_options_and_stale_session_never_allow(tmp_path):
    async def scenario():
        service, factory = setup_service(tmp_path, "yolo")
        callback = RuntimePolicy(service.db, poll_interval=0.005)
        request = permission()
        request["options"].append({"optionId": "yes", "kind": "reject_once"})
        assert await callback("member-1", request) is None
        request = permission()
        request["options"] = [{"optionId": "always", "kind": "allow_always"}]
        assert await callback("member-1", request) is None
        request = permission()
        request["sessionId"] = "stale"
        assert await callback("member-1", request) == "no"
        assert service.inbox_list({}, factory_id=factory) == []

    asyncio.run(scenario())


def test_real_acp_subprocess_awaits_the_persisted_user_decision(tmp_path):
    async def scenario():
        service, factory = setup_service(tmp_path)
        callback = RuntimePolicy(service.db, poll_interval=0.005)
        updates = []

        async def route(request):
            return await callback("member-1", request)

        async def update(message):
            updates.append(message["update"])

        agent = ACPClient(
            sys.executable, [str(Path(__file__).parent / "fixtures" / "permission_acp.py")],
            cwd=str(tmp_path), env_allowlist=[], permission=route, update=update,
        )
        try:
            await agent.start()
            await agent.open_session(mcp_stdio_command="xpedtr", mcp_stdio_args=[])
            turn = asyncio.create_task(agent.prompt("fetch"))
            item = await open_item(service, factory)
            assert not turn.done()
            service.inbox_approve({"id": item["id"]}, factory_id=factory)
            assert (await asyncio.wait_for(turn, 2))["stopReason"] == "end_turn"
            async with asyncio.timeout(2):
                while not updates:
                    await asyncio.sleep(0.005)
            assert updates[0]["permission"] == {"outcome": "selected", "optionId": "yes"}
        finally:
            await agent.close()

    asyncio.run(scenario())


def test_xkodr_board_approval_requires_structured_server_identity(tmp_path):
    service, _ = setup_service(tmp_path)
    with service.db.transaction() as con:
        con.execute("""INSERT INTO harnesses(id, kind, command, args_json, env_allowlist_json,
            supports_json, authority_json, priority, installed, healthy, created_at, updated_at)
            VALUES ('xkodr','acp','xkodr-acp','[]','[]','{}','{}',0,1,1,'now','now')""")
        con.execute("UPDATE members SET harness_id='xkodr' WHERE id='member-1'")
    request = permission(title='Allow the xpedtr MCP server to run tool "factory.context"?')
    tool = request['toolCall']
    tool.pop('_meta')
    tool.update(kind='other', rawInput={'server': 'xpedtr'},
                toolCallId='mcp-approval-01a29034-d754-7b81-98bf-3680cf5fcf1f-xpedtr')
    policy = RuntimePolicy(service.db)
    assert asyncio.run(policy('member-1', request)) == 'yes'
    for change in ({'kind': 'execute'}, {'toolCallId': 'other'}, {'rawInput': {'server': 'other'}},
                   {'rawInput': {'server': 'xpedtr', 'command': 'shell'}}):
        assert asyncio.run(policy('member-1', {**request, 'toolCall': {**tool, **change}})) == 'no'
