# Xpedtr

Local-first control plane for AI agent teams. Xpedtr coordinates work across
multiple agent harnesses and repositories, with a web UI for monitoring and
configuration.

Xpedtr is under development; see the specification for the current scope.

## Install

Install [uv](https://docs.astral.sh/uv/) and Git first, then run:

```sh
curl -fsSL https://raw.githubusercontent.com/apohl79/xpedtr/main/scripts/install/install.sh | sh
```

The installer installs Xpedtr from the repository's `main` branch as an
isolated `uv` tool. Run it again to upgrade. Ensure the `uv` tool executable
directory is on your `PATH` (`uv tool update-shell` can configure it).

To install from a local checkout instead:

```sh
uv tool install --upgrade .
```

The installer does not start the daemon or configure a factory.

## Use

```sh
xpedtr service install      # run the daemon at login
xpedtr harness detect       # finds Xkodr, Codex, Claude, ...; reads each harness's own model list
xpedtr harness default claude
xpedtr factory create demo --repo ~/code/app
xpedtr role configure team-lead --harness codex --model default
xpedtr ui                   # opens the web UI in your browser
```

Factory role models come from the harnesses.
Roles without their own harness use the default harness, and the harness picks
its model. The CLI shows summaries, tables, and labeled details by default.
For example, `xpedtr factory list` shows names, statuses, and IDs. Agents and
scripts can use `xpedtr factory list --json` for the complete, stable JSON result.

Xkodr factory agents require the matching `xkodr-acp` adapter and app-server
from Xkodr 2.11.0 or later. Xpedtr sends the member’s pinned role as session
metadata on every new or resumed session (maximum 10,000 UTF-8 bytes), not as
a process config override. This does not rewrite existing thread history.

### Incident investigator

Automatic investigation is off by default. In **Installation → Incident investigator**,
choose a supported harness, an explicit model ID, an effort level, and the absolute
path to an Xpedtr Git checkout on the daemon host. Enabling this allows the model to
receive selected Xpedtr source and incident information. No factory repository is
required. If the checkout is missing, leave the investigator off: health checks and
operator alerts still run.

Use `xpedtr installation show --investigator-options` to see the available settings.
The CLI accepts partial updates; for example, to turn the investigator off without
losing its configuration:

```sh
xpedtr installation update --patch '{"investigator":{"enabled":false}}'
```

The daemon checks factory health every ten seconds. A blocked card wakes the lead
when its owner, deadline, prerequisite, or evidence changes. If a review leaves
no next step, the lead’s escalation goes to the supervisor. If the supervisor
is unavailable or the escalation is still unresolved after 15 minutes, check
**Inbox → Factory health**. Acknowledging an alert does not grant permission,
unblock a card, or replay a message.

Xpedtr can repair a missing delivery receipt backed by the recipient’s own
acknowledgment, and restart a failed scheduler polling loop once. The optional
investigator can suggest a source fix but cannot apply a patch, replay an
ambiguous turn, or change an external harness. Investigations are limited to
one start per installation per hour; disabling them does not disable recovery.
The Xkodr launcher supports `gpt-6-luna` on verified Xkodr 2.10.2 with a native
subscription login. It refuses unverified versions, API-key fallback, and factories
with a hard spend cap.

## Project status

See [the product and implementation spec](docs/spec.md).

### Supervisor reviews and delivery

The existing supervisor reviews active work about every 15 minutes **if the board
has changed since its last review**. A supervisor may also set one follow-up with
`factory.review_later(at, reason)`; a newer request replaces the previous one.
An active factory with unfinished, non-backlog work also gets an hourly supervisor
review when no task has moved, even without new events. The supervisor works
through root blockers and asks once for any missing human decision; if every
action is already taken, it stays quiet. Backlog-only and finished factories
do not get hourly reviews. The review
checks ownership, recent completions, downstream blockers, and missing handoffs.
A completed child task is not permission to unblock or execute its parent.

Most completions are internal. Use the `user-delivery` label only for a result
owed to the user. On Done, this requests a supervisor handoff. The handoff stays
pending until the supervisor sends the result to the user with a task-linked
`message.send` and `completion=true`. Receiving a result doesn't require a reply.

Done tasks leave the board seven days after completion, unless a user delivery
is still pending. Open **Board → View archive** to search them by title or task
ID and open their details. Archiving does not delete tasks or change their state.
