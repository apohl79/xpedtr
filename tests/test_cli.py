from __future__ import annotations

import json
import os
import io
import subprocess
import sys

import pytest

from xpedtr import cli


class RecordingService:
    calls: list[tuple[str, dict[str, object], str | None]]
    result: object = {"id": "result", "ready": True}

    def __init__(self) -> None:
        self.calls = []

    def execute(
        self,
        operation: str,
        payload: dict[str, object],
        *,
        factory_id: str | None = None,
    ) -> object:
        self.calls.append((operation, payload, factory_id))
        return self.result


@pytest.fixture
def service(monkeypatch: pytest.MonkeyPatch, tmp_path):
    instance = RecordingService()
    monkeypatch.setattr(cli, "Client", lambda: instance)
    monkeypatch.setenv("XPEDTR_HOME", str(tmp_path / "xpedtr-home"))
    return instance


@pytest.mark.parametrize(
    ("argv", "factory_id"),
    [
        (["factory", "attach", "factory-123", "--harness", "claude"], "factory-123"),
        (["factory-attach", "factory-123", "--harness", "claude"], "factory-123"),
    ],
)
def test_factory_attach_spellings_dispatch_same_operation(
    argv: list[str], factory_id: str, service: RecordingService, capsys
) -> None:
    assert cli.main([*argv, "--json"]) == 0

    output = capsys.readouterr()
    assert json.loads(output.out) == {"id": "result", "ready": True}
    assert output.err == ""
    assert service.calls == [
        (
            "factory.attach",
            {"role": "supervisor", "harness": "claude", "cwd": os.getcwd()},
            factory_id,
        )
    ]


@pytest.mark.parametrize("argv", [["user", "ask"], ["user.ask"]])
def test_user_ask_spellings_dispatch_same_operation(
    argv: list[str], service: RecordingService, capsys
) -> None:
    assert cli.main(
        [
            *argv,
            "--summary",
            "Need input",
            "--why",
            "This changes the plan",
            "--option",
            "Proceed",
            "--task",
            "task-123",
            "--factory",
            "factory-123",
            "--json",
        ]
    ) == 0

    output = capsys.readouterr()
    assert json.loads(output.out) == {"id": "result", "ready": True}
    assert output.err == ""
    assert service.calls == [
        (
            "user.ask",
            {
                "summary": "Need input",
                "why": "This changes the plan",
                "options": ["Proceed"],
                "task_id": "task-123",
            },
            "factory-123",
        )
    ]


def test_json_output_is_stable_and_accepts_option_before_command(
    service: RecordingService, capsys
) -> None:
    service.result = {"z": 1, "a": {"y": 2, "b": 3}}

    assert cli.main(["--json", "factory", "list"]) == 0

    output = capsys.readouterr()
    assert output.out == '{"a": {"b": 3, "y": 2}, "z": 1}\n'
    assert output.err == ""


def test_json_error_is_machine_readable_and_does_not_execute_destructive_action(
    service: RecordingService, capsys, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cli.sys, "stdin", io.StringIO())

    assert cli.main(["factory", "archive", "factory-123", "--json"]) == 1

    output = capsys.readouterr()
    assert output.out == '{"error": "archive this factory requires confirmation; rerun with --yes"}\n'
    assert output.err == ""
    assert service.calls == []


@pytest.mark.parametrize(
    "argv",
    [
        ["--json", "task", "create"],
        ["task", "--json", "create"],
        ["task", "create", "--json"],
        ["task", "create", "--title", "example", "--json", "--unknown"],
    ],
)
def test_subprocess_parse_errors_are_json(argv: list[str]) -> None:
    result = subprocess.run(
        [sys.executable, "-m", "xpedtr.cli", *argv],
        capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 2
    assert isinstance(json.loads(result.stdout)["error"], str)
    assert result.stderr == ""


def test_subprocess_text_parse_error_and_help_remain_unchanged() -> None:
    error = subprocess.run(
        [sys.executable, "-m", "xpedtr.cli", "task", "create"],
        capture_output=True, text=True, timeout=30,
    )
    assert error.returncode == 2
    assert error.stdout == ""
    assert "usage: xpedtr task create" in error.stderr
    assert "the following arguments are required: --title" in error.stderr
    help_result = subprocess.run(
        [sys.executable, "-m", "xpedtr.cli", "task", "create", "--help"],
        capture_output=True, text=True, timeout=30,
    )
    assert help_result.returncode == 0
    assert "usage: xpedtr task create" in help_result.stdout
    assert help_result.stderr == ""


def test_factory_list_has_readable_columns_and_complete_json(service, capsys, monkeypatch):
    service.result = [{"name": "Release", "id": "fac_example", "status": "active", "policy": {"network": "ask"}}]
    monkeypatch.setenv("COLUMNS", "80")
    assert cli.main(["factory", "list"]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[0].split() == ["Name", "Status", "ID"]
    assert lines[1].split() == ["Release", "active", "fac_example"]
    monkeypatch.setenv("COLUMNS", "15")
    assert cli.main(["factory", "list"]) == 0
    assert "ID: fac_example" in capsys.readouterr().out
    assert cli.main(["factory", "list", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == service.result


def test_nested_output_uses_sections(service, capsys):
    service.result = {"integration": {"allow_push": False}, "model_allowlist": ["mock-a", "mock-b"]}
    assert cli.main(["policy", "show"]) == 0
    assert capsys.readouterr().out == "Integration:\n  Allow push: No\nModel allowlist:\n  - mock-a\n  - mock-b\n"


def test_event_data_is_rendered_once_and_terminal_controls_are_escaped(service, capsys):
    data = {"title": "\x1b[2Jexample"}
    service.result = [{"data": data, "data_json": json.dumps(data)}]
    assert cli.main(["events"]) == 0
    assert capsys.readouterr().out == "- Data:\n    Title: \\x1b[2Jexample\n"
    assert cli.main(["events", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == service.result
