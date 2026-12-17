from __future__ import annotations

import asyncio
import inspect
import json
import time
from collections.abc import Awaitable, Callable
from typing import Any

from starlette.requests import Request
from starlette.responses import JSONResponse, StreamingResponse
from starlette.routing import Route

from .service import Service

EventAuthorizer = Callable[[Request, str], bool | Awaitable[bool]]


def _read_events(service: Service, factory_id: str, after_id: int) -> list[dict[str, Any]]:
    with service.db.connect() as connection:
        rows = connection.execute(
            """
            SELECT id, ts, actor, type, task_id, member_id, data_json
            FROM events
            WHERE factory_id = ? AND id > ?
            ORDER BY id ASC
            LIMIT 100
            """,
            (factory_id, after_id),
        ).fetchall()
    return [
        {
            "id": row["id"],
            "ts": row["ts"],
            "actor": row["actor"],
            "type": row["type"],
            "task_id": row["task_id"],
            "member_id": row["member_id"],
            "data": json.loads(row["data_json"]),
        }
        for row in rows
    ]


def create_event_stream_route(
    service: Service,
    authorize: EventAuthorizer,
    *,
    poll_interval: float = 0.25,
    heartbeat_interval: float = 15,
) -> Route:
    """Create an SSE route whose authorizer verifies access to the requested factory."""
    if poll_interval <= 0 or heartbeat_interval <= 0:
        raise ValueError("event stream intervals must be positive")

    async def authorized(request: Request, factory_id: str) -> bool:
        result = authorize(request, factory_id)
        if inspect.isawaitable(result):
            result = await result
        return result is True

    async def stream(request: Request) -> StreamingResponse | JSONResponse:
        factory_id = request.path_params["factory_id"]
        if not await authorized(request, factory_id):
            return JSONResponse({"error": "forbidden"}, status_code=403)

        raw_after = request.headers.get("last-event-id")
        if raw_after is None:
            raw_after = request.query_params.get("after", "0")
        try:
            cursor = int(raw_after)
        except (TypeError, ValueError):
            return JSONResponse({"error": "after must be a non-negative event ID"}, status_code=400)
        if cursor < 0:
            return JSONResponse({"error": "after must be a non-negative event ID"}, status_code=400)

        async def events():
            nonlocal cursor
            heartbeat_at = time.monotonic() + heartbeat_interval
            while not await request.is_disconnected():
                if not await authorized(request, factory_id):
                    return
                batch = await asyncio.to_thread(_read_events, service, factory_id, cursor)
                if batch:
                    for event in batch:
                        event_id = event.pop("id")
                        payload = json.dumps(event, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
                        yield f"id: {event_id}\nevent: changed\ndata: {payload}\n\n"
                        cursor = event_id
                    heartbeat_at = time.monotonic() + heartbeat_interval
                elif time.monotonic() >= heartbeat_at:
                    yield ": keep-alive\n\n"
                    heartbeat_at = time.monotonic() + heartbeat_interval
                await asyncio.sleep(poll_interval)

        return StreamingResponse(
            events(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    return Route("/api/factories/{factory_id}/events", stream, methods=["GET"])
