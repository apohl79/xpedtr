from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
from collections.abc import Callable, Sequence
from importlib import import_module
from pathlib import Path
from textwrap import indent
from typing import Any

from . import __version__
from .client import Client
from .service import ServiceError


class CLIError(ValueError):
    pass


class CLIParseError(Exception):
    def __init__(self, parser: argparse.ArgumentParser, message: str) -> None:
        self.parser = parser
        self.message = message


class ArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        raise CLIParseError(self, message)


def _json_argument(value: str) -> Any:
    try:
        return json.loads(value)
    except json.JSONDecodeError as error:
        raise argparse.ArgumentTypeError(f"invalid JSON: {error.msg}") from error


def _json_or_string(value: str) -> Any:
    try:
        return json.loads(value)
    except json.JSONDecodeError:
        return value


def _port(value: str) -> int:
    if value == "auto":
        return 0
    try:
        port = int(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError("port must be a number or 'auto'") from error
    if not 0 <= port <= 65535:
        raise argparse.ArgumentTypeError("port must be between 0 and 65535")
    return port


def _take_global_options(argv: Sequence[str]) -> tuple[list[str], dict[str, Any]]:
    remaining: list[str] = []
    options: dict[str, Any] = {"json": False, "factory": None, "yes": False}
    index = 0
    while index < len(argv):
        value = argv[index]
        if value == "--json":
            options["json"] = True
        elif value == "--yes":
            options["yes"] = True
        elif value == "--factory":
            index += 1
            if index >= len(argv) or argv[index].startswith("--"):
                raise CLIError("--factory requires a factory ID")
            options["factory"] = argv[index]
        elif value.startswith("--factory="):
            options["factory"] = value.partition("=")[2]
            if not options["factory"]:
                raise CLIError("--factory requires a factory ID")
        else:
            remaining.append(value)
        index += 1
    return remaining, options


def _add_operation(
    commands: argparse._SubParsersAction[argparse.ArgumentParser],
    name: str,
    operation: str,
    fields: Sequence[str] = (),
    *,
    factory_scoped: bool = True,
    confirmation: str | None = None,
    help: str | None = None,
) -> argparse.ArgumentParser:
    parser = commands.add_parser(name, help=help)
    parser.set_defaults(
        _operation=operation,
        _fields=tuple(fields),
        _factory_scoped=factory_scoped,
        _confirmation=confirmation,
    )
    return parser


def _family(
    commands: argparse._SubParsersAction[argparse.ArgumentParser],
    name: str,
) -> argparse._SubParsersAction[argparse.ArgumentParser]:
    parser = commands.add_parser(name)
    return parser.add_subparsers(dest=f"{name}_command", required=True)


def create_parser() -> argparse.ArgumentParser:
    parser = ArgumentParser(
        prog="xpedtr",
        description="Manage local Xpedtr factories and agent teams.",
        allow_abbrev=False,
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument("--factory", help="use this factory instead of the selected factory")
    parser.add_argument("--json", action="store_true", help="write stable JSON output")
    parser.add_argument("--yes", action="store_true", help="confirm a destructive action")
    commands = parser.add_subparsers(dest="command", required=True)

    serve = commands.add_parser("serve", help="run the local control-plane daemon")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=_port, default=None, metavar="PORT|auto",
                       help="default: the remembered port, else 50505, else a free port that is then remembered")
    serve.set_defaults(_runner="serve")
    bridge = commands.add_parser("mcp-stdio", help="bridge a member MCP session to the daemon")
    credential = bridge.add_mutually_exclusive_group(required=True)
    credential.add_argument("--token")
    credential.add_argument("--token-file", type=Path, help="read a fixed token at startup")
    credential.add_argument("--member-token-file", type=Path, help="read a member-specific token for each request")
    bridge.set_defaults(_runner="mcp_stdio")

    setup = commands.add_parser("setup", help="initialize the installation defaults")
    setup.add_argument("--permission-mode", choices=("yolo", "guarded", "ask"), default="yolo")
    setup.set_defaults(_runner="setup")

    status = commands.add_parser("status", help="show installation and factory status")
    status.set_defaults(_operation="status", _fields=(), _factory_scoped=False)

    ui = commands.add_parser("ui", help="open the local web UI in the browser (prints a one-time URL)")
    ui.add_argument("--no-open", action="store_true", help="only print the URL")
    ui.set_defaults(_operation="__ui_token", _fields=(), _factory_scoped=False)

    factory = _family(commands, "factory")
    _add_operation(factory, "list", "factory.list", factory_scoped=False)
    retry = _add_operation(factory, "bootstrap-retry", "factory.bootstrap.retry", ("id",))
    retry.add_argument("id", nargs="?")
    restart = _add_operation(
        factory, "restart-supervisor", "factory.supervisor.restart", ("id",),
        help="stop the supervisor and start a new one with the role's current harness, model and effort",
    )
    restart.add_argument("id", nargs="?")
    create = _add_operation(
        factory,
        "create",
        "factory.create",
        ("name", "repos", "worktree_root", "color", "concurrency_cap", "permission_mode", "budget_usd", "supervisor_model", "supervisor_harness", "supervisor_effort", "bootstrap_supervisor"),
        factory_scoped=False,
    )
    create.add_argument("name")
    create.add_argument("--repo", dest="repos", action="append", default=[])
    create.add_argument("--worktree-root")
    create.add_argument("--color")
    create.add_argument("--concurrency-cap", type=int)
    create.add_argument("--permission-mode", choices=("yolo", "guarded", "ask"))
    create.add_argument("--budget-usd", type=float)
    create.add_argument("--supervisor-model", help="catalog model id for the supervisor role")
    create.add_argument("--supervisor-harness", help="harness for the supervisor role (default: the default harness)")
    create.add_argument("--supervisor-effort", help="reasoning effort offered by the harness")
    create.add_argument("--no-supervisor", dest="bootstrap_supervisor", action="store_false", default=True,
                        help="create the factory without starting a supervisor")
    create.add_argument("--from-defaults", action="store_true", help="copy installation defaults")
    show = _add_operation(factory, "show", "factory.show", ("id",))
    show.add_argument("id", nargs="?")
    update_factory = _add_operation(factory, "update", "factory.update", ("patch",))
    update_factory.add_argument("--patch", type=_json_argument, required=True, metavar="JSON_OBJECT")
    select = _add_operation(factory, "select", "factory.select", ("id",), factory_scoped=False)
    select.add_argument("id")
    for action, operation in (("pause", "factory.pause"), ("resume", "factory.resume")):
        subparser = _add_operation(factory, action, operation, ("id",))
        subparser.add_argument("id", nargs="?")
    archive = _add_operation(
        factory,
        "archive",
        "factory.archive",
        ("id",),
        confirmation="archive this factory",
    )
    archive.add_argument("id", nargs="?")
    delete = _add_operation(
        factory, "delete", "factory.delete", ("id",), factory_scoped=False,
        confirmation="permanently delete this factory and its history (keep repositories and worktrees)",
    )
    delete.add_argument("id", help="exact factory ID")

    attach = _add_operation(
        factory,
        "attach",
        "factory.attach",
        ("role", "harness", "session_id", "handle", "cwd"),
        factory_scoped=False,
    )
    attach.add_argument("factory_id")
    attach.add_argument("--role", default="supervisor")
    attach.add_argument("--harness")
    attach.add_argument("--session-id")
    attach.add_argument("--cwd", default=os.getcwd(), help="directory the session was started in (default: current)")
    attach.add_argument("--handle")
    attach.set_defaults(_factory_id_field="factory_id")

    repo = _family(commands, "repo")
    _add_operation(repo, "list", "repo.list")
    add = _add_operation(repo, "add", "repo.add", ("path", "default_branch"))
    add.add_argument("path")
    add.add_argument("--default-branch", default="main")
    remove = _add_operation(
        repo,
        "remove",
        "repo.remove",
        ("id", "path"),
        confirmation="remove this repository",
    )
    remove.add_argument("id_or_path")
    remove.set_defaults(_fields=("id_or_path",))
    remove.set_defaults(_prepare=lambda args: {"id": args.id_or_path, "path": args.id_or_path})

    role = _family(commands, "role")
    _add_operation(role, "list", "role.list")
    defaults = _add_operation(role, "defaults", "role.defaults", factory_scoped=False)
    show = _add_operation(role, "show", "role.show", ("name",))
    show.add_argument("name")
    history = _add_operation(role, "history", "role.history", ("name", "scope"))
    history.add_argument("name")
    history.add_argument("--scope", choices=("factory", "installation"), default="factory")
    diff = _add_operation(role, "diff", "role.diff", ("name", "scope", "from_version", "to_version"))
    diff.add_argument("name")
    diff.add_argument("--scope", choices=("factory", "installation"), default="factory")
    diff.add_argument("--from-version", type=int, required=True)
    diff.add_argument("--to-version", type=int, required=True)
    create = _add_operation(
        role,
        "create",
        "role.create",
        ("name", "instructions", "permissions", "stages", "default_model", "permission_mode"),
    )
    create.add_argument("name")
    create.add_argument("--instructions", required=True)
    create.add_argument("--permission", dest="permissions", action="append", default=[])
    create.add_argument("--stage", dest="stages", action="append", default=[])
    create.add_argument("--default-model")
    create.add_argument("--permission-mode", choices=("yolo", "guarded", "ask"))
    configure = _add_operation(
        role, "configure", "role.configure", ("name", "harness", "model", "effort"),
        help="set the role's harness and/or model for this factory ('default' clears)",
    )
    configure.add_argument("name")
    configure.add_argument("--harness")
    configure.add_argument("--model", help="a catalog model id from `xpedtr model list`")
    configure.add_argument("--effort", help="reasoning effort the harness offers (see `xpedtr model list`); 'default' clears")
    update = _add_operation(role, "update", "role.update", ("name", "patch", "scope"))
    update.add_argument("name")
    update.add_argument("--patch", type=_json_argument, required=True, metavar="JSON_OBJECT")
    update.add_argument("--scope", choices=("factory", "installation"), default="factory")
    retire = _add_operation(
        role,
        "retire",
        "role.retire",
        ("name",),
        confirmation="retire this role",
    )
    retire.add_argument("name")

    pipeline = _family(commands, "pipeline")
    _add_operation(pipeline, "show", "pipeline.show")
    set_pipeline = _add_operation(pipeline, "set", "pipeline.set", ("stages",))
    set_pipeline.add_argument("--stages", type=_json_argument, required=True, metavar="JSON_ARRAY")

    harness = _family(commands, "harness")
    _add_operation(harness, "list", "harness.list", factory_scoped=False)
    _add_operation(harness, "detect", "harness.detect", factory_scoped=False)
    create_harness = _add_operation(
        harness, "create", "harness.create",
        ("id", "kind", "command", "args", "env_allowlist", "authority", "priority", "native_resume_template"),
        factory_scoped=False,
    )
    create_harness.add_argument("id")
    create_harness.add_argument("--kind", choices=("acp", "cli-claude", "cli-codex", "xkodr-app-server"))
    create_harness.add_argument("--command", required=True)
    create_harness.add_argument("--arg", dest="args", action="append")
    create_harness.add_argument("--env-allow", dest="env_allowlist", action="append")
    create_harness.add_argument("--authority", type=_json_argument, metavar="JSON_OBJECT")
    create_harness.add_argument("--priority", type=int)
    create_harness.add_argument("--native-resume-template")
    update_harness = _add_operation(harness, "update", "harness.update", ("id", "patch"), factory_scoped=False)
    update_harness.add_argument("id")
    update_harness.add_argument("--patch", type=_json_argument, required=True, metavar="JSON_OBJECT")
    remove_harness = _add_operation(
        harness, "remove", "harness.remove", ("id",), factory_scoped=False,
        confirmation="remove this harness",
    )
    remove_harness.add_argument("id")
    priority = _add_operation(
        harness,
        "priority",
        "harness.priority",
        ("order",),
        factory_scoped=False,
    )
    priority.add_argument("order", nargs="+", metavar="HARNESS_ID")
    test = _add_operation(harness, "test", "harness.test", ("id", "model", "provider"), factory_scoped=False)
    test.add_argument("id")
    test.add_argument("--provider", help="model provider for the live continuation test (ACP harnesses)")
    test.add_argument("--model", help="provider model id used for the live continuation test (CLI harnesses)")

    refresh = _add_operation(
        harness, "refresh-models", "harness.refresh_models", ("id",), factory_scoped=False,
        help="re-read the model list from the harness itself",
    )
    refresh.add_argument("id", nargs="?")
    default_harness = _add_operation(
        harness, "default", "harness.default", ("id",), factory_scoped=False,
        help="set the default harness for roles without an override ('auto' clears it)",
    )
    default_harness.add_argument("id", nargs="?")

    model = _family(commands, "model")
    _add_operation(model, "list", "model.list", factory_scoped=False)
    select_model = _add_operation(model, "select", "model.select", ("role", "model"))
    select_model.add_argument("role")
    select_model.add_argument("model")

    task = _family(commands, "task")
    task_list = _add_operation(task, "list", "task.list", ("stage", "state", "assignee_id"))
    task_list.add_argument("--stage")
    task_list.add_argument("--state")
    task_list.add_argument("--assignee", dest="assignee_id")
    task_show = _add_operation(task, "show", "task.show", ("id",))
    task_show.add_argument("id")
    task_create = _add_operation(
        task,
        "create",
        "task.create",
        ("title", "body", "acceptance_criteria", "labels", "repo_ids", "depends_on", "parent_id"),
    )
    task_create.add_argument("--title", required=True)
    task_create.add_argument("--body", default="")
    task_create.add_argument("--acceptance", dest="acceptance_criteria", action="append", default=[])
    task_create.add_argument("--label", dest="labels", action="append", default=[],
                             help="task label (user-delivery requests a supervisor handoff on completion)")
    task_create.add_argument("--repo-id", dest="repo_ids", action="append", default=[])
    task_create.add_argument("--depends-on", action="append", default=[])
    task_create.add_argument("--parent", dest="parent_id")
    claim = _add_operation(task, "claim", "task.claim", ("id", "member_id"))
    claim.add_argument("id")
    claim.add_argument("--member", dest="member_id", required=True)
    update_task = _add_operation(task, "update", "task.update", ("id", "patch"))
    update_task.add_argument("id")
    update_task.add_argument("--patch", type=_json_argument, required=True, metavar="JSON_OBJECT")
    transition = _add_operation(task, "transition", "task.transition", ("id", "to", "note"))
    transition.add_argument("id")
    transition.add_argument("--to", required=True)
    transition.add_argument("--note", default="")
    block = _add_operation(task, "block", "task.block", ("id", "on", "reason", "summary", "options", "owner", "wake_task", "follow_up_at", "needs"))
    block.add_argument("id")
    block.add_argument("--on", choices=("user", "task", "member", "external"), required=True)
    block.add_argument("--reason", required=True)
    block.add_argument("--summary")
    block.add_argument("--owner", help="member id responsible for following up")
    block.add_argument("--wake-task", help="prerequisite task id for a task blocker")
    block.add_argument("--needs", choices=("spend", "credentials", "irreversible"),
                       help="for --on user: stop work for the user; without it the block is a notice under autonomy=proceed")
    block.add_argument("--follow-up-at", help="follow-up deadline as an ISO timestamp with timezone")
    block.add_argument("--option", dest="options", action="append", help="reply choice for a user blocker (repeatable)")
    unblock = _add_operation(task, "unblock", "task.unblock", ("id",))
    unblock.add_argument("id")

    member = _family(commands, "member")
    _add_operation(member, "list", "member.list")
    member_show = _add_operation(member, "show", "member.show", ("id",))
    member_show.add_argument("id")
    member_spawn = _add_operation(
        member,
        "spawn",
        "member.spawn",
        ("role", "model", "harness", "task", "handle"),
    )
    member_spawn.add_argument("role")
    member_spawn.add_argument("--model")
    member_spawn.add_argument("--harness")
    member_spawn.add_argument("--task")
    member_spawn.add_argument("--handle")
    member_stop = _add_operation(
        member,
        "stop",
        "member.stop",
        ("id",),
        confirmation="stop this member",
    )
    member_stop.add_argument("id")
    member_open = _add_operation(member, "open", "member.open", ("id",))
    member_open.add_argument("id")
    member_launch = _add_operation(
        member, "launch", "member.launch", ("id", "mode"),
        help="open the member's native session in the harness's desktop app (falls back to printing the resume command)",
    )
    member_launch.add_argument("id")
    member_launch.add_argument("--mode", choices=("auto", "desktop", "terminal"), default="auto")

    conversation = _family(commands, "conversation")
    history = _add_operation(conversation, "list", "conversation.list", ("thread_id", "before"))
    history.add_argument("--thread", dest="thread_id", help="show messages in this thread")
    history.add_argument("--before", help="load the page before this cursor")

    send = _add_operation(conversation, "send", "conversation.send", ("thread_id", "body"))
    send.add_argument("thread_id", metavar="THREAD")
    send.add_argument("--body", required=True)

    message = _family(commands, "message")
    message_list = _add_operation(message, "list", "message.list", ("limit",))
    message_list.add_argument("--limit", type=int, default=100)
    message_send = _add_operation(
        message,
        "send",
        "message.send",
        ("to", "body", "task_id", "summary"),
    )
    message_send.add_argument("--to", required=True, help="member ID/handle, or 'user'")
    message_send.add_argument("--body", required=True)
    message_send.add_argument("--task", dest="task_id")
    message_send.add_argument("--summary")
    ack = _add_operation(message, "ack", "message.ack", ("id",))
    ack.add_argument("id")

    user = _family(commands, "user")

    def add_user_ask(parser: argparse.ArgumentParser) -> None:
        parser.set_defaults(
            _operation="user.ask",
            _fields=("summary", "why", "time_needed", "options", "task_id", "needs"),
            _factory_scoped=True,
        )
        parser.add_argument("--summary", required=True)
        parser.add_argument("--why", required=True)
        parser.add_argument("--time-needed")
        parser.add_argument("--option", dest="options", action="append", default=[])
        parser.add_argument("--task", dest="task_id")
        parser.add_argument("--needs", choices=("spend", "credentials", "irreversible"),
                            help="stop work for the user; without it the question is a notice under autonomy=proceed")

    add_user_ask(user.add_parser("ask", help="create a question for the user inbox"))
    add_user_ask(commands.add_parser("user.ask", help="create a question for the user inbox"))

    attach = commands.add_parser("factory-attach", help="attach an existing harness supervisor session")
    attach.add_argument("factory_id")
    attach.add_argument("--role", default="supervisor")
    attach.add_argument("--harness")
    attach.add_argument("--session-id")
    attach.add_argument("--handle")
    attach.add_argument("--cwd", default=os.getcwd(), help="directory the session was started in (default: current)")
    attach.set_defaults(
        _operation="factory.attach",
        _fields=("role", "harness", "session_id", "handle", "cwd"),
        _factory_scoped=False,
        _factory_id_field="factory_id",
    )

    inbox = _family(commands, "inbox")
    inbox_list = _add_operation(inbox, "list", "inbox.list", ("all",))
    inbox_list.add_argument("--all", action="store_true")
    answer = _add_operation(inbox, "answer", "inbox.answer", ("id", "answer", "defer_task"))
    answer.add_argument("id")
    answer.add_argument("--answer", type=_json_or_string, required=True)
    answer.add_argument("--defer-task", action="store_true", default=None, help="Move the linked task to Backlog with this reply")
    for action in ("approve", "reject"):
        inbox_action = _add_operation(inbox, action, f"inbox.{action}", ("id",))
        inbox_action.add_argument("id")

    decision = _family(commands, "decision")
    decision_list = _add_operation(decision, "list", "decision.list", ("limit",))
    decision_list.add_argument("--limit", type=int, default=100)
    decision_show = _add_operation(decision, "show", "decision.show", ("id",))
    decision_show.add_argument("id")
    record = _add_operation(
        decision,
        "record",
        "decision.record",
        ("question", "answer", "scope", "task_id", "links"),
    )
    record.add_argument("--question", required=True)
    record.add_argument("--answer", required=True)
    record.add_argument("--scope", choices=("task", "factory"), default="factory")
    record.add_argument("--task", dest="task_id")
    record.add_argument("--link", dest="links", action="append", default=[])
    search = _add_operation(decision, "search", "decision.search", ("query",))
    search.add_argument("query")

    policy = _family(commands, "policy")
    _add_operation(policy, "show", "policy.show")
    set_policy = _add_operation(policy, "set", "policy.set", ("key", "value"))
    set_policy.add_argument("key")
    set_policy.add_argument("value", type=_json_or_string)

    installation = _family(commands, "installation")
    show_settings = _add_operation(installation, "show", "installation.show", ("investigator_options",), factory_scoped=False)
    show_settings.add_argument("--investigator-options", action="store_true", help="include supported investigator models, efforts and availability")
    installation_update = _add_operation(
        installation, "update", "installation.update", ("patch",), factory_scoped=False
    )
    installation_update.add_argument("--patch", type=_json_argument, required=True, metavar="JSON_OBJECT")

    events = _add_operation(
        commands,
        "events",
        "events",
        ("since", "type", "limit"),
    )
    events.add_argument("--since")
    events.add_argument("--type")
    events.add_argument("--limit", type=int, default=200)

    retro = _family(commands, "retro")
    generate = _add_operation(retro, "generate", "retro.generate", ("since",))
    generate.add_argument("--since")
    retro_show = _add_operation(retro, "show", "retro.show", ("id",))
    retro_show.add_argument("id", nargs="?")

    finding = _family(commands, "finding")
    add_finding = _add_operation(finding, "add", "finding.add", ("task_id", "severity", "body"))
    add_finding.add_argument("--task", dest="task_id", required=True)
    add_finding.add_argument("--severity", choices=("critical", "major", "minor", "nit"), required=True)
    add_finding.add_argument("--body", required=True)

    evidence = _family(commands, "evidence")
    add_evidence = _add_operation(
        evidence,
        "add",
        "evidence.add",
        ("task_id", "kind", "ref", "summary"),
    )
    add_evidence.add_argument("--task", dest="task_id", required=True)
    add_evidence.add_argument("--kind", required=True)
    add_evidence.add_argument("--ref", required=True)
    add_evidence.add_argument("--summary", required=True)

    service = _family(commands, "service")
    for action in ("install", "uninstall", "start", "stop", "restart", "status", "logs"):
        manager = service.add_parser(action)
        manager.set_defaults(_runner="service", _service_action=action)
        if action == "logs":
            manager.add_argument("--limit", type=int, default=100)
        if action in {"uninstall", "stop", "restart"}:
            manager.set_defaults(_confirmation=f"{action} the Xpedtr service")

    update = _family(commands, "update")
    check_update = update.add_parser("check", help="check the latest GitHub release")
    check_update.set_defaults(_runner="update", _update_action="check")
    deploy_update = update.add_parser("deploy", help="pause factories and install the latest release")
    deploy_update.set_defaults(
        _runner="update",
        _update_action="deploy",
        _confirmation="deploy the Xpedtr update",
    )

    return parser


def _build_payload(args: argparse.Namespace) -> dict[str, Any]:
    prepare = getattr(args, "_prepare", None)
    if prepare is not None:
        return prepare(args)
    return {
        field: getattr(args, field)
        for field in getattr(args, "_fields", ())
        if hasattr(args, field) and getattr(args, field) is not None
    }


def _confirm(args: argparse.Namespace) -> None:
    action = getattr(args, "_confirmation", None)
    if not action or args.yes:
        return
    if not sys.stdin.isatty():
        raise CLIError(f"{action} requires confirmation; rerun with --yes")
    try:
        print(f"{action.capitalize()}? [y/N] ", end="", file=sys.stderr, flush=True)
        answer = input()
    except EOFError as error:
        raise CLIError(f"{action} cancelled") from error
    if answer.casefold() not in {"y", "yes"}:
        raise CLIError(f"{action} cancelled")


def _execute(args: argparse.Namespace) -> Any:
    _confirm(args)
    runner = getattr(args, "_runner", None)
    if runner == "setup":
        return Client().execute("setup", {"permission_mode": args.permission_mode})
    if runner == "serve":
        daemon = import_module("xpedtr.daemon")
        return daemon.run_server(host=args.host, port=args.port)
    if runner == "service":
        service_manager = import_module("xpedtr.service_manager")
        action = args._service_action
        function: Callable[..., Any] = getattr(service_manager, action)
        if action == "logs":
            return function(limit=args.limit)
        return function()
    if runner == "update":
        updater = import_module("xpedtr.update")
        return getattr(updater, args._update_action)()

    service = Client()
    factory_id = getattr(args, "factory", None) if getattr(args, "_factory_scoped", True) else None
    factory_id_field = getattr(args, "_factory_id_field", None)
    if factory_id_field:
        factory_id = getattr(args, factory_id_field)
    return service.execute(
        args._operation,
        _build_payload(args),
        factory_id=factory_id,
    )


_TERMINAL_ESCAPES = {code: f"\\x{code:02x}" for code in (*range(32), *range(127, 160)) if code != 10}


_LIST_COLUMNS = {
    "factory.list": ("name", "status", "id"),
    "task.list": ("title", "state", "stage", "id"),
    "member.list": ("handle", "role_name", "status", "id"),
    "repo.list": ("path", "default_branch", "id"),
    "role.list": ("name", "version", "selected_harness", "selected_model"),
    "role.defaults": ("name", "version"),
    "model.list": ("provider_model", "harness_id", "cost_class", "id"),
    "harness.list": ("id", "kind", "installed", "healthy"),
    "decision.list": ("question", "answer", "id"),
}


def _label(key: str) -> str:
    if not key.islower() or not key.isidentifier():
        return key
    words = key.replace("_", " ").split(" ")
    return " ".join(w.upper() if w in {"id", "url", "usd"} else w.capitalize() if i == 0 else w
                    for i, w in enumerate(words))


def _readable(value: Any) -> str:
    if value is None or value == "":
        return "—"
    if isinstance(value, bool):
        return "Yes" if value else "No"
    if isinstance(value, dict):
        lines = []
        for key, item in value.items():
            if key.endswith("_json") and key[:-5] in value and isinstance(item, str):
                try:
                    if json.loads(item) == value[key[:-5]]:
                        continue
                except ValueError:
                    pass
            text = _readable(item)
            if "\n" in text or (item and isinstance(item, (list, dict))):
                lines.append(f"{_label(key)}:\n{indent(text, '  ')}")
            else:
                lines.append(f"{_label(key)}: {text}")
        return "\n".join(lines) or "None"
    if isinstance(value, list):
        return "\n".join("- " + indent(_readable(item), "  ").lstrip(" ") for item in value) or "None"
    return str(value)


def _human_text(operation: str, value: Any) -> str:
    if value is None:
        return "Done."
    if operation == "status":
        selected = value.get("selected_factory") or {}
        return _readable({
            "selected_factory": f"{selected['name']} ({selected['status']})" if selected.get("id") else "None",
            "factories": value["factories"], "active_members": value["members"],
            "database": value["database"], "integrity": value["integrity"],
        })
    if operation == "update.check":
        if value.get("reason") == "no release published yet":
            return "No Xpedtr GitHub release has been published yet."
        if value["update_available"]:
            return f"Update available: Xpedtr {value['latest_version']} ({value['release_url']}). Current: {value['current_version']}."
        return f"Xpedtr {value['current_version']} is up to date."
    if operation == "update.deploy":
        if value.get("reason") == "no release published yet":
            return "No Xpedtr GitHub release has been published yet."
        if not value["updated"]:
            return f"Xpedtr {value['current_version']} is up to date."
        return f"Updated Xpedtr to {value['version']}; resumed {len(value['factories_resumed'])} active factories."
    verbs = {"factory.create": "Created", "factory.select": "Selected", "factory.archive": "Archived",
             "factory.pause": "Paused", "factory.resume": "Resumed"}
    if operation in verbs:
        text = f"{verbs[operation]} factory {value['name']} ({value['id']})."
        if operation == "factory.create" and value.get("bootstrap"):
            bootstrap = value["bootstrap"]
            text += f"\nSupervisor: {bootstrap['status']}"
            if bootstrap.get("reason"):
                text += f" — {bootstrap['reason']}"
        return text
    if operation == "factory.delete":
        return f"Deleted factory {value['id']}. Repositories and worktrees were kept."
    if operation == "task.create":
        return f"Created task {value['id']}: {value['title']}"
    if operation == "service.logs":
        return "\n".join(value["lines"]) or "No log entries."
    if isinstance(value, list) and not value:
        return "No results."
    columns = _LIST_COLUMNS.get(operation)
    if columns and isinstance(value, list):
        headers = [_label(key) for key in columns]
        rows = [[" ".join(_readable(item.get(key)).splitlines()) for key in columns] for item in value]
        widths = [max(map(len, cells)) for cells in zip(headers, *rows)]
        if sum(widths) + 2 * (len(columns) - 1) > shutil.get_terminal_size().columns:
            return "\n\n".join("\n".join(f"{label}: {cell}" for label, cell in zip(headers, row)) for row in rows)
        return "\n".join("  ".join(cell.ljust(width) for cell, width in zip(row, widths)).rstrip()
                         for row in [headers, *rows])
    return _readable(value)


def main(argv: Sequence[str] | None = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    try:
        parsed_argv, common = _take_global_options(raw_argv)
        args = create_parser().parse_args(parsed_argv)
        args.json = common["json"]
        args.factory = common["factory"]
        args.yes = common["yes"]
        if getattr(args, "_runner", None) == "mcp_stdio":
            mcp_stdio = import_module("xpedtr.mcp_stdio")
            endpoint = None if args.member_token_file is not None else mcp_stdio.daemon_endpoint(import_module("xpedtr.daemon").home_path())
            token = args.token_file.read_text().strip() if args.token_file is not None else args.token
            return mcp_stdio.run(endpoint, token, args.member_token_file)
        result = _execute(args)
        if getattr(args, "_operation", None) == "__ui_token" and not args.no_open:
            import webbrowser

            result = {**result, "opened": bool(webbrowser.open(result["url"]))}
        if args.json:
            print(json.dumps(result, ensure_ascii=False, sort_keys=True))
        else:
            operation = getattr(args, "_operation", "")
            if getattr(args, "_runner", None) == "service":
                operation = f"service.{args._service_action}"
            elif getattr(args, "_runner", None) == "update":
                operation = f"update.{args._update_action}"
            print(_human_text(operation, result).translate(_TERMINAL_ESCAPES))
        return 0
    except CLIParseError as error:
        if "--json" in raw_argv:
            print(json.dumps({"error": error.message}, ensure_ascii=False, sort_keys=True))
            return 2
        error.parser.print_usage(sys.stderr)
        error.parser.exit(2, f"{error.parser.prog}: error: {error.message}\n")
    except (CLIError, ServiceError, OSError, RuntimeError, ValueError, ImportError) as error:
        if "--json" in raw_argv:
            print(json.dumps({"error": str(error)}, ensure_ascii=False, sort_keys=True))
        else:
            print(f"xpedtr: {error}".translate(_TERMINAL_ESCAPES), file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
