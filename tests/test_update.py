from __future__ import annotations

from types import SimpleNamespace

import pytest

from xpedtr import update


class FakeClient:
    def __init__(self) -> None:
        self.factories = [
            {"id": "active", "status": "active"},
            {"id": "paused", "status": "paused"},
        ]
        self.calls: list[tuple[str, str | None]] = []

    def execute(self, operation: str, payload: dict, *, factory_id: str | None = None):
        self.calls.append((operation, factory_id))
        if operation == "factory.list":
            return self.factories
        if operation == "factory.pause":
            return {"status": "paused"}
        if operation == "factory.resume":
            return {"status": "active"}
        return {}


def patch_running_service(monkeypatch: pytest.MonkeyPatch):
    actions: list[str] = []
    monkeypatch.setattr(
        update,
        "import_module",
        lambda _: SimpleNamespace(
            status=lambda: {"installed": True, "running": True},
            stop=lambda: actions.append("stop"),
            start=lambda: actions.append("start"),
        ),
    )
    client = FakeClient()
    monkeypatch.setattr(update, "Client", lambda: client)
    monkeypatch.setattr(update, "_wait_healthy", lambda _: None)
    return client, actions


def test_check_compares_semver(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(update, "latest_release", lambda: {"tag": "v0.2.0", "url": "https://example/release"})
    assert update.check() == {
        "current_version": update.__version__,
        "latest_version": "0.2.0",
        "update_available": True,
        "release_url": "https://example/release",
    }


def test_check_reports_missing_release(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(update, "latest_release", lambda: None)
    result = update.check()
    assert result["latest_version"] is None
    assert result["update_available"] is False
    assert result["reason"] == "no release published yet"


def test_deploy_pauses_installs_and_resumes_only_active_factories(monkeypatch: pytest.MonkeyPatch) -> None:
    client, actions = patch_running_service(monkeypatch)
    installed: list[str] = []
    monkeypatch.setattr(update, "latest_release", lambda: {"tag": "v0.2.0", "url": "https://example/release"})
    monkeypatch.setattr(update, "_install", installed.append)

    result = update.deploy()

    assert result["updated"] is True
    assert result["version"] == "0.2.0"
    assert result["factories_resumed"] == ["active"]
    assert installed == ["v0.2.0"]
    assert actions == ["stop", "start"]
    assert client.calls == [
        ("factory.list", None),
        ("factory.pause", "active"),
        ("factory.resume", "active"),
    ]


def test_deploy_rolls_back_and_keeps_factories_paused_on_health_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, actions = patch_running_service(monkeypatch)
    installed: list[str] = []
    health_checks = 0

    def wait_healthy(version: str) -> None:
        nonlocal health_checks
        health_checks += 1
        if health_checks == 1:
            raise RuntimeError("not healthy")

    monkeypatch.setattr(update, "latest_release", lambda: {"tag": "v0.2.0", "url": "https://example/release"})
    monkeypatch.setattr(update, "_install", installed.append)
    monkeypatch.setattr(update, "_wait_healthy", wait_healthy)

    with pytest.raises(RuntimeError, match="rolled back"):
        update.deploy()

    assert installed == ["v0.2.0", f"v{update.__version__}"]
    assert actions == ["stop", "start", "stop", "start"]
    assert not any(operation == "factory.resume" for operation, _ in client.calls)


@pytest.mark.parametrize("platform", ["Darwin", "Linux"])
def test_schedule_deploy_uses_a_separate_service_job(
    monkeypatch: pytest.MonkeyPatch, platform: str, tmp_path
) -> None:
    commands: list[list[str]] = []
    monkeypatch.setattr(
        update,
        "import_module",
        lambda name: (
            SimpleNamespace(_platform=lambda: platform)
            if name == "xpedtr.service_manager"
            else SimpleNamespace(home_path=lambda: tmp_path / "home")
        ),
    )
    monkeypatch.setattr(update.subprocess, "run", lambda command, **_: commands.append(command))

    assert update.schedule_deploy() == {"scheduled": True}
    assert len(commands) == 1
    assert "xpedtr.cli" in commands[0]
    assert "deploy" in commands[0]
    assert "--yes" in commands[0]
    assert ("launchctl" if platform == "Darwin" else "systemd-run") == commands[0][0]


def test_cli_exposes_version(capsys) -> None:
    from xpedtr import cli

    with pytest.raises(SystemExit) as exit_info:
        cli.main(["--version"])
    assert exit_info.value.code == 0
    assert capsys.readouterr().out.strip() == f"xpedtr {update.__version__}"


def test_cli_update_check_uses_updater(monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    from xpedtr import cli

    monkeypatch.setattr(
        update,
        "check",
        lambda: {
            "current_version": "0.1.0",
            "latest_version": "0.2.0",
            "update_available": True,
            "release_url": "https://example/release",
        },
    )
    assert cli.main(["update", "check", "--json"]) == 0
    assert '"update_available": true' in capsys.readouterr().out


def test_cli_update_deploy_requires_yes(monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    from xpedtr import cli

    monkeypatch.setattr(update, "deploy", lambda: {"updated": False, "current_version": "0.1.0"})
    assert cli.main(["update", "deploy", "--json"]) == 1
    assert "requires confirmation" in capsys.readouterr().out
    assert cli.main(["update", "deploy", "--yes", "--json"]) == 0
    assert '"updated": false' in capsys.readouterr().out
