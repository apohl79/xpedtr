from __future__ import annotations

import subprocess

import pytest

from xpedtr import service_manager


def test_failed_activation_removes_service_file(tmp_path, monkeypatch) -> None:
    path = tmp_path / "launch" / "com.xpedtr.daemon.plist"
    monkeypatch.setattr(service_manager, "_path", lambda: path)
    monkeypatch.setattr(service_manager, "_platform", lambda: "Darwin")
    monkeypatch.setattr(service_manager, "home_path", lambda: tmp_path / "home")

    def fail(*args, **kwargs):
        raise RuntimeError("bootstrap failed")

    monkeypatch.setattr(service_manager, "_run", fail)
    with pytest.raises(RuntimeError, match="bootstrap failed"):
        service_manager.install()
    assert not path.exists()

    monkeypatch.setattr(
        service_manager, "_run",
        lambda *args, **kwargs: subprocess.CompletedProcess(args, 0, "", ""),
    )
    assert service_manager.install()["installed"] is True


def test_macos_start_retries_launchd_teardown(tmp_path, monkeypatch) -> None:
    path = tmp_path / "service.plist"
    path.touch()
    monkeypatch.setattr(service_manager, "_path", lambda: path)
    monkeypatch.setattr(service_manager, "_platform", lambda: "Darwin")
    monkeypatch.setattr(service_manager.time, "sleep", lambda _: None)
    calls = []

    def run(*args, **kwargs):
        calls.append(args)
        if len(calls) == 1:
            raise RuntimeError("Bootstrap failed: 5: Input/output error")
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(service_manager, "_run", run)
    assert service_manager.start() == {"started": True}
    assert len(calls) == 2


def test_macos_restart_uses_kickstart(monkeypatch) -> None:
    monkeypatch.setattr(service_manager, "_platform", lambda: "Darwin")
    monkeypatch.setattr(service_manager, "status", lambda: {"running": True})
    calls = []
    monkeypatch.setattr(service_manager, "_run", lambda *args: calls.append(args))
    assert service_manager.restart() == {"started": True}
    assert calls[0][:3] == ("launchctl", "kickstart", "-k")


def test_macos_restart_starts_unloaded_service(monkeypatch) -> None:
    monkeypatch.setattr(service_manager, "_platform", lambda: "Darwin")
    monkeypatch.setattr(service_manager, "status", lambda: {"running": False})
    monkeypatch.setattr(service_manager, "start", lambda: {"started": True})
    assert service_manager.restart() == {"started": True}


def test_macos_stop_waits_for_launchd_removal(monkeypatch) -> None:
    monkeypatch.setattr(service_manager, "_platform", lambda: "Darwin")
    monkeypatch.setattr(service_manager.time, "sleep", lambda _: None)
    calls = []

    def run(*args, **kwargs):
        calls.append(args)
        return subprocess.CompletedProcess(args, 1 if len(calls) == 3 else 0, "", "")

    monkeypatch.setattr(service_manager, "_run", run)
    assert service_manager.stop() == {"started": False}
    assert [call[1] for call in calls] == ["bootout", "print", "print"]


def test_macos_uninstall_after_stop(tmp_path, monkeypatch) -> None:
    path = tmp_path / "service.plist"
    path.touch()
    monkeypatch.setattr(service_manager, "_path", lambda: path)
    monkeypatch.setattr(service_manager, "_platform", lambda: "Darwin")
    monkeypatch.setattr(service_manager, "status", lambda: {"running": False})
    monkeypatch.setattr(service_manager, "stop", lambda: pytest.fail("already stopped"))
    assert service_manager.uninstall() == {"installed": False}
    assert not path.exists()
