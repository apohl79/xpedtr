from __future__ import annotations

from starlette.testclient import TestClient

from xpedtr import update
from xpedtr.daemon import create_app
from xpedtr.db import Database
from xpedtr.service import Service


def test_update_operations_are_available_to_authenticated_ui_session(
    tmp_path, monkeypatch
) -> None:
    monkeypatch.setattr(
        update,
        "check",
        lambda: {
            "current_version": "0.1.0",
            "latest_version": "0.2.0",
            "update_available": True,
            "release_url": "https://example.test/release",
        },
    )
    scheduled: list[bool] = []
    monkeypatch.setattr(update, "schedule_deploy", lambda: scheduled.append(True) or {"scheduled": True})
    service = Service(Database(tmp_path / "factory.db"))
    origin = "http://127.0.0.1:8000"
    client = TestClient(create_app(service, "admin", 8000), base_url=origin)

    assert client.post("/api/session", headers={"origin": origin}).status_code == 200
    checked = client.post(
        "/api/execute",
        headers={"origin": origin},
        json={"operation": "update.check", "params": {}},
    )
    deployed = client.post(
        "/api/execute",
        headers={"origin": origin},
        json={"operation": "update.deploy", "params": {}},
    )

    assert checked.status_code == 200
    assert checked.json()["update_available"] is True
    assert deployed.status_code == 200
    assert deployed.json() == {"scheduled": True}
    assert scheduled == [True]
