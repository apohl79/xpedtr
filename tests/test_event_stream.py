from __future__ import annotations

import asyncio
from pathlib import Path

from xpedtr.db import Database
from xpedtr.event_stream import create_event_stream_route
from xpedtr.service import Service


def _read_first_event(app, path: str, headers: dict[str, str]) -> tuple[int, list[str]]:
    async def request() -> tuple[int, list[str]]:
        disconnected = asyncio.Event()
        request_sent = False
        response_status = 0
        chunks: list[bytes] = []

        async def receive():
            nonlocal request_sent
            if not request_sent:
                request_sent = True
                return {"type": "http.request", "body": b"", "more_body": False}
            await disconnected.wait()
            return {"type": "http.disconnect"}

        async def send(message):
            nonlocal response_status
            if message["type"] == "http.response.start":
                response_status = message["status"]
            elif message["type"] == "http.response.body":
                chunks.append(message.get("body", b""))
                if b"\n\n" in message.get("body", b""):
                    disconnected.set()

        raw_path = path.encode()
        await app(
            {
                "type": "http",
                "asgi": {"version": "3.0", "spec_version": "2.3"},
                "http_version": "1.1",
                "method": "GET",
                "scheme": "http",
                "path": path,
                "raw_path": raw_path,
                "query_string": b"",
                "root_path": "",
                "headers": [(name.lower().encode(), value.encode()) for name, value in headers.items()],
                "client": ("testclient", 123),
                "server": ("testserver", 80),
            },
            receive,
            send,
        )
        body = b"".join(chunks).decode()
        lines = [line for line in body.splitlines() if line]
        return response_status, lines

    return asyncio.run(request())


def _event_id(lines: list[str]) -> int:
    return int(next(line.removeprefix("id: ") for line in lines if line.startswith("id: ")))


def _app(service: Service, tokens: dict[str, str]):
    def authorize(request, factory_id: str) -> bool:
        return request.headers.get("authorization") == f"Bearer {tokens.get(factory_id)}"

    from starlette.applications import Starlette

    return Starlette(
        routes=[
            create_event_stream_route(
                service,
                authorize,
                poll_interval=0.01,
                heartbeat_interval=0.1,
            )
        ]
    )


def test_stream_replays_factory_events_then_reconnects_after_last_id(tmp_path: Path) -> None:
    service = Service(Database(tmp_path / "events.db"))
    alpha = service.execute("factory.create", {"name": "alpha"})
    beta = service.execute("factory.create", {"name": "beta"})
    app = _app(service, {alpha["id"]: "alpha-token", beta["id"]: "beta-token"})
    headers = {"authorization": "Bearer alpha-token"}

    first_status, first = _read_first_event(app, f"/api/factories/{alpha['id']}/events", headers)
    assert first_status == 200
    assert next(line for line in first if line.startswith("event: ")) == "event: changed"
    assert '"type":"factory.created"' in "\n".join(first)
    first_id = _event_id(first)

    service.execute("factory.pause", {}, factory_id=alpha["id"])
    resumed_status, resumed = _read_first_event(
        app,
        f"/api/factories/{alpha['id']}/events",
        {**headers, "last-event-id": str(first_id)},
    )

    assert resumed_status == 200
    assert next(line for line in resumed if line.startswith("event: ")) == "event: changed"
    assert '"type":"factory.paused"' in "\n".join(resumed)
    assert _event_id(resumed) > first_id
    assert all(beta["id"] not in line for line in first + resumed)


def test_stream_rejects_unauthorized_factory_and_invalid_cursor(tmp_path: Path) -> None:
    service = Service(Database(tmp_path / "events.db"))
    alpha = service.execute("factory.create", {"name": "alpha"})
    beta = service.execute("factory.create", {"name": "beta"})
    app = _app(service, {alpha["id"]: "alpha-token", beta["id"]: "beta-token"})
    from starlette.testclient import TestClient

    client = TestClient(app)
    denied = client.get(
        f"/api/factories/{beta['id']}/events",
        headers={"authorization": "Bearer alpha-token"},
    )
    invalid = client.get(
        f"/api/factories/{alpha['id']}/events?after=not-an-id",
        headers={"authorization": "Bearer alpha-token"},
    )

    assert denied.status_code == 403
    assert denied.json() == {"error": "forbidden"}
    assert invalid.status_code == 400
    assert invalid.json() == {"error": "after must be a non-negative event ID"}
