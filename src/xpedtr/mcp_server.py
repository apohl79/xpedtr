from __future__ import annotations

import hashlib
import json
import secrets
import time
from typing import Any

from .mcp_readiness import digest, report
from .service import ServiceError

from mcp import types
from mcp.server.lowlevel import Server
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from starlette.requests import Request
from starlette.responses import JSONResponse


_STRING = {"type": "string"}
_OBJECT = {"type": "object"}
_LIST = {"type": "array", "items": _STRING}
_NEEDS = {"type": "string", "enum": ["spend", "credentials", "irreversible"], "description": (
    "Set only when work must stop for the user: spend (a paid service or purchase policy does not cover), credentials "
    "(a secret or access only the user can provide) or irreversible (cannot be undone: deleting data, changing "
    "production). Omit otherwise: the call then records a notice, blocks nothing and you proceed with your first option. "
    "Pushes, pull requests, merges, network use and tool installs follow factory policy and are never a reason")}

# MCP names are stable even where the service uses a different operation name.
_TOOLS = {
    "factory.context": ("factory.context", {"challenge": {**_STRING, "description": "Only for a scheduled connection check"}}, []),
    "factory.review_later": ("factory.review_later", {
        "at": {"type": "string", "description": "Future review time as an ISO timestamp with timezone"},
        "reason": {"type": "string", "description": "Why the supervisor should review the factory then"},
    }, ["at", "reason"]),
    "repo.add": ("repo.add", {
        "path": {**_STRING, "description": "Repository directory on the daemon host; supervisor only"},
        "default_branch": {**_STRING, "description": "Default branch, main if omitted"},
    }, ["path"]),
    "repo.remove": ("repo.remove", {
        "id": {**_STRING, "description": "Repository ID from factory.context; supervisor only"},
        "path": {**_STRING, "description": "Registered path from factory.context; use if no ID is supplied"},
    }, []),
    "task.list": ("task.list", {"filter": _OBJECT}, []),
    "task.get": ("task.show", {"id": _STRING}, ["id"]),
    "task.create": ("task.create", {"title": _STRING, "body": _STRING, "repo_ids": _LIST, "labels": {**_LIST, "description": "Use user-delivery only for a result commissioned for the user and design only for a document-only task that may span repositories; omit otherwise"}, "acceptance_criteria": _LIST, "parent_id": _STRING, "depends_on": _LIST}, ["title"]),
    "task.update": ("task.update", {"id": _STRING, "patch": _OBJECT}, ["id", "patch"]),
    "task.claim": ("task.claim", {"id": _STRING, "assignee": {"type": "string", "description": "Assign to this factory member id (requires task.assign); omit to claim for yourself"}}, ["id"]),
    "task.transition": ("task.transition", {"id": _STRING, "to": {"type": "string", "description": "Pipeline stage, or backlog to defer with a reason in note. From backlog, use new to return to intake."}, "note": _STRING}, ["id", "to"]),
    "task.block": ("task.block", {"id": _STRING, "on": {**_STRING, "description": "task, member, external or user. user needs the user.ask permission and stops work only with needs"},
                                "reason": _STRING, "options": {**_LIST, "description": "For on=user: put the choice you will act on first"}, "needs": _NEEDS,
                                "owner": {"type": "string", "description": "Factory member id responsible for following up; defaults to the assignee or team lead"},
                                "wake_task": {"type": "string", "description": "Prerequisite task id for a task blocker"},
                                "follow_up_at": {"type": "string", "description": "Agreed follow-up deadline as an ISO timestamp including timezone"}}, ["id", "on", "reason"]),
    "task.unblock": ("task.unblock", {"id": _STRING}, ["id"]),
    "finding.add": ("finding.add", {"task": _STRING, "severity": _STRING, "body": _STRING}, ["task", "severity", "body"]),
    "evidence.add": ("evidence.add", {"task": _STRING, "kind": _STRING, "ref": _STRING, "summary": _STRING}, ["task", "kind", "ref", "summary"]),
    "member.spawn": ("member.spawn", {"role": _STRING, "model": _STRING, "harness": _STRING, "task": _STRING, "handle": _STRING}, ["role"]),
    "member.stop": ("member.stop", {"id": _STRING}, ["id"]),
    "task.assignment.release": ("task.assignment.release", {
        "id": _STRING,
        "clear_member_wait": {"type": "integer", "description": "Optional blocker_plan.event_id from task.get; supply only after verifying that releasing this worker resolves the whole member wait. Omit to keep the blocker."},
        "expected_member": {**_STRING, "description": "Failed or stopped worker member id currently assigned to this task"},
    }, ["id", "expected_member"]),
    "task.implementation.complete": ("task.implementation.complete", {
        "id": {**_STRING, "description": "Unblocked task in Implement whose implementer was released and that has no owner; team lead or supervisor"},
        "child": {**_STRING, "description": "Done child of this task, with distinct implementer, reviewer and verifier, that delivered the implementation"},
        "expected_member": {**_STRING, "description": "Member id of the last implementer released from this task"},
        "reason": {**_STRING, "description": "Why no implementer can complete this stage; shown to the operator and recorded"},
        "approval": {**_STRING, "description": "Only when the first call returned approval_required: that approval id, once the operator approved it in the Inbox"},
    }, ["id", "child", "expected_member", "reason"]),
    "task.link": ("task.link", {
        "id": {**_STRING, "description": "Task to link; coordinators only. A link is a record and never moves either task"},
        "parent_id": {**_STRING, "description": "New parent task in this factory; omit to remove the parent"},
        "expected_parent_id": {**_STRING, "description": "The task's current parent from task.get; omit if it has none"},
    }, ["id"]),
    "task.dependencies.remove": ("task.dependencies.remove", {
        "id": {**_STRING, "description": "Unassigned Ready task that loses the dependencies; coordinators only. Its stage, owner, parent and gates do not change"},
        "remove": {**_LIST, "description": "Dependencies to drop: task ids from this task's depends_on in task.get"},
        "expected": {**_LIST, "description": "The task's complete current depends_on from task.get; the call is refused if it changed"},
    }, ["id", "remove", "expected"]),
    "evidence.reconcile": ("evidence.reconcile", {
        "task": {**_STRING, "description": "Unfinished parent task that receives the record; its stage and gates do not change"},
        "child": {**_STRING, "description": "Done child of that task with distinct implementer, reviewer and verifier"},
        "sha256": {**_STRING, "description": "SHA-256 of the accepted artifact; both cited evidence records must name it"},
        "review": {**_STRING, "description": "Evidence id recorded by the child's reviewer during its last review stage"},
        "verify": {**_STRING, "description": "Evidence id recorded by the child's verifier during its last verify stage"},
        "decision": {**_STRING, "description": "Task decision recorded by the operator for the parent or child after that evidence"},
        "revision": {**_STRING, "description": "Optional revision label, for example 13"},
    }, ["task", "child", "sha256", "review", "verify", "decision"]),
    "member.list": ("member.list", {}, []),
    "message.send": ("message.send", {"to": {**_STRING, "description": "Actual factory member ID or handle. Use user only for the human recipient, never to relay an agent handoff."}, "body": _STRING, "task": _STRING,
                                     "completion": {"type": "boolean", "description": "Team lead or supervisor: deliver a Done task result to user in chat, once per task. Requires task. No user reply needed."},
                                     "in_reply_to": {"type": "string", "description": "Operator direct message ID for a solicited chat reply to user"}}, ["to", "body"]),
    "message.ack": ("message.ack", {"id": _STRING}, ["id"]),
    "message.receipt": ("message.receipt", {
        "task": {**_STRING, "description": "Unfinished task you are currently assigned to"},
        "messages": {"type": "array", "minItems": 1, "maxItems": 20, "description": "Agent-to-agent messages to read, each bound to that task or one of its direct children",
                     "items": {"type": "object", "properties": {"task": {**_STRING, "description": "Task the message is linked to"}, "id": {**_STRING, "description": "Message id"}},
                               "required": ["task", "id"], "additionalProperties": False}},
        "approval": {**_STRING, "description": "Only when the first call returned approval_required: that approval id, once the operator approved it in the Inbox. Reading never acknowledges or changes a message"},
    }, ["task", "messages"]),
    "decision.record": ("decision.record", {"question": _STRING, "answer": _STRING, "scope": _STRING, "task": _STRING, "links": _LIST}, ["question", "answer", "scope"]),
    "decision.search": ("decision.search", {"query": _STRING}, ["query"]),
    "user.ask": ("user.ask", {"summary": {**_STRING, "description": "What you decided and will do, or with needs the one question"}, "why": _STRING, "time_needed": _STRING,
                              "options": {**_LIST, "description": "Put the choice you will act on first"}, "task": _STRING, "needs": _NEEDS},
                 ["summary", "why", "time_needed", "options"]),
    "role.get": ("role.show", {"name": _STRING}, ["name"]),
    "role.update": ("role.update", {"name": _STRING, "patch": _OBJECT, "scope": _STRING}, ["name", "patch", "scope"]),
    "retro.facts": ("retro.facts", {"since": _STRING}, ["since"]),
}


def catalog_digest() -> str:
    return hashlib.sha256(json.dumps(_TOOLS, sort_keys=True).encode()).hexdigest()[:16]


def create_mcp(service: Any, probes=None, listings=None) -> tuple[StreamableHTTPSessionManager, Any]:
    """Return a session manager and mountable ASGI endpoint.

    The host must run ``manager.run()`` for its lifespan. Member operations
    require the service's atomic ``execute_member`` authorization boundary.
    ``listings`` records when each member token last listed the tools.
    """
    server = Server("Xpedtr")

    @server.list_tools()
    async def list_tools() -> list[types.Tool]:
        return [
            types.Tool(
                name=name,
                description=f"Xpedtr {name}",
                inputSchema={
                    "type": "object",
                    "properties": properties,
                    "required": required,
                    "additionalProperties": False,
                },
            )
            for name, (_, properties, required) in _TOOLS.items()
        ]

    listing = server.request_handlers[types.ListToolsRequest]

    async def record_listing(request):
        # The SDK also runs this handler without a request to validate a tool call; only a client request counts.
        http = server.request_context.request if request is not None and listings is not None else None
        token = http.headers.get("authorization", "").partition(" ")[2] if http else ""
        if token:
            listings[digest(token)] = time.monotonic()
        return await listing(request)

    server.request_handlers[types.ListToolsRequest] = record_listing

    @server.call_tool()
    async def call_tool(name: str, arguments: dict[str, Any]) -> list[types.TextContent] | types.CallToolResult:
        request = server.request_context.request
        header = request.headers.get("authorization", "") if request else ""
        scheme, separator, token = header.partition(" ")
        if not separator or scheme.lower() != "bearer" or not token or " " in token:
            raise ValueError("A member bearer token is required")
        execute = getattr(service, "execute_member", None)
        if not callable(execute):
            raise ValueError("Member authorization is unavailable")
        operation = _TOOLS[name][0]
        payload = dict(arguments)
        if name == "task.list":
            payload = payload.get("filter", {})
        if "task" in payload and name != "member.spawn":
            payload["task_id"] = payload.pop("task")
        probe = probes.get(digest(token)) if probes is not None else None
        challenge = payload.pop("challenge", None) if name == "factory.context" else None
        if probe and (name != "factory.context" or challenge not in (None, probe.challenge)):
            raise ValueError("MCP readiness check pending")
        try:
            result = execute(token, operation, payload)
        except Exception as error:
            if isinstance(error, ServiceError) and "revoked member token" not in str(error):
                # ACP may discard isError while preserving the server's result metadata.
                return types.CallToolResult(isError=True, _meta={"xpedtr/boardRejected": True},
                                            content=[types.TextContent(type="text", text=str(error))])
            if probes is not None:
                with service.db.connect() as con:
                    owner = con.execute("""SELECT id FROM members WHERE token_hash=? UNION ALL
                        SELECT member_id FROM member_session_tokens WHERE token_hash=? LIMIT 1""",
                        (digest(token), digest(token))).fetchone()
                if owner:
                    report(service, owner[0], f"{operation} failed: {type(error).__name__}")
            raise
        if probe:
            if result["member_id"] != probe.member_id:
                raise ValueError("Wrong MCP member")
            if challenge is None:
                # Older loaded harnesses may still advertise the no-argument schema.
                probe.receipt = probe.receipt or secrets.token_hex(12)
                result = {"receipt": probe.receipt}
            else:
                probe.confirmed = True
                result = {"member_id": probe.member_id, "ready": True}
        if name == "member.spawn" and isinstance(result, dict):
            result = {key: value for key, value in result.items() if key != "member_token"}
        return [types.TextContent(type="text", text=json.dumps(result))]

    manager = StreamableHTTPSessionManager(app=server, stateless=True, json_response=True)

    async def endpoint(scope: dict[str, Any], receive: Any, send: Any) -> None:
        request = Request(scope, receive=receive)
        header = request.headers.get("authorization", "")
        scheme, separator, token = header.partition(" ")
        if not separator or scheme.lower() != "bearer" or not token or " " in token:
            await JSONResponse({"error": "A member bearer token is required"}, status_code=401)(scope, receive, send)
            return
        await manager.handle_request(scope, receive, send)

    return manager, endpoint
