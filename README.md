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

## Version and updates

`xpedtr --version` prints the installed version. `xpedtr update check`
compares it with the latest GitHub release. To deploy that release, run
`xpedtr update deploy --yes` from an installed, running service.

Deploy pauses factories that are active, installs the tagged release, checks
the version and daemon health, then resumes only the factories it paused.
Factories already paused stay paused. If installation or health checks fail,
Xpedtr attempts to restore the previous tagged version and leaves factories
paused. This command restarts the local service.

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

### Autonomy

A factory finishes its objective without asking for routine approvals. The
policy key `autonomy` is `proceed` by default:

- `user.ask` and `task.block --on user` record a **notice**. Nothing waits; the
  member continues with its first option. The Inbox lists notices under
  **Notices**: acknowledge one, or reply to override the decision.
- A question stops work only when it names a hard stop with `needs`: `spend`
  (a paid service or purchase), `credentials` (a secret or access only you
  have) or `irreversible` (deleting data, changing production).
- The factory approves its own requests to advance a released card and to read
  original task messages. Restarting the shared Xkodr app-server still needs
  your approval, because it interrupts sessions outside Xpedtr.
- Pushes and merges follow `integration.allow_push` and
  `integration.allow_merge`. Where merge is off, an open, checked pull request
  is the finished state of a task.

The team lead drives an objective from intake to the delivered result and may
contact you directly. The supervisor turns your messages into objective cards
and clears stalls. `xpedtr policy set autonomy ask` restores a blocking
question for every `user.ask`.

An upgrade adds `user.ask` to an unmodified team-lead role and `evidence.add`
to an unmodified reviewer role. Stored role instructions are never rewritten:
existing factories keep their text until you apply the new defaults with
`xpedtr role update NAME --patch '{"instructions": ...}'`.

### Incident investigator

Automatic investigation is off by default. In **Installation → Incident investigator**,
choose a supported harness, an explicit model ID, an effort level, and the absolute
path to an Xpedtr Git checkout on the daemon host. Enabling this authorizes automatic repair, push to Xpedtr `main`, and deployment
on this host. An installation upgrading from the old advisory investigator must
explicitly enable this authority. No factory repository is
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
unblock a card, or replay a message. Health incidents remain in the investigator’s
queue even after recovery or acknowledgment; the 15-minute cooldown delays
investigation rather than dropping the incident. Resolved alerts are available with
`xpedtr inbox list --all`. A new authenticated probe by the same member clears
an earlier MCP alert, not the underlying assignment or a pending investigation.
Investigator prompts time out after one hour. Interrupted or unavailable investigations rotate behind older waiting incidents
for a fresh diagnostic turn after cooldown, never a repeated release.

Every 15 minutes the monitor can retry a saved managed supervisor or current
lead after a confirmed setup failure. If the configured lead no longer matches,
a new lead starts without inheriting the old mailbox. Restart during unconfirmed
work queues an investigation instead of automatically repeating that prompt. If
that lead's run has ended and unowned or blocked cards wait for a lead, the
scheduler starts one new lead with no session history or mailbox, at most once
every 15 minutes, and not again for a replacement that failed before finishing
a prompt. Its first prompt names the lead it replaces and tells it to
reconcile from the board and take open questions to the supervisor; no card,
owner or hold is changed for it. The
supervisor revisits released, unassigned cards, undelivered handoffs to unavailable
members and open incidents in batches of four, hourly while unresolved. Human
gates still require a human answer.

When a harness connection breaks, Xpedtr retries with backoff and loads the
saved session when it has an ID. If Xkodr says it could not resume the model
route, Xpedtr retries the turn. Claude Code and Codex CLI turns also retry
a reported provider connection refusal if no work was observed. If the connection dropped after a turn or a
new session might already have started, Xpedtr retries the connection but does
not repeat that operation without confirmation.

An Xkodr thread that stays loaded in the shared app-server, for example while it
is open in the desktop app, keeps the board tools it listed when it was loaded.
After an Xpedtr update changes the tools, the daemon asks the app-server to reload
its MCP servers when it resumes such a session. The reload applies to every loaded
thread, including sessions outside Xpedtr, at the start of that thread's next turn;
it does not interrupt a running turn. Once the member's bridge has listed the tools
again, the member gets one prompt to continue from current board state without
repeating earlier actions. If the tools are not listed again, nothing is restarted:
**Inbox** shows a request to restart the app-server. A restart ends every session on
that app-server, so approve it only when those sessions can stop. The approval is
single-use and covers one member, session and tool set. Xpedtr waits until none of
its members is in a turn, restarts once through `xkodr app-server daemon restart`,
reloads the same session and sends the same single prompt. A rejected or spent
request is not filed again. Requests are only filed for the default app-server socket.

The monitor can repair a missing delivery receipt and restart a failed scheduler
polling loop without a model. For other incidents it schedules a factory member
with the investigator role and prefers its saved session for the next incident.
Xkodr receives the role and `@` session title on ACP new/load without an
investigator version allowlist. The investigator uses a worktree of the configured
Xpedtr checkout, not a factory product repository. Find the session in **Team**
and its findings on the **Inbox** health alert. If the alert is still open when the
investigation finishes, the current supervisor gets a recovery review on its next
available turn. The supervisor coordinates safe pickup with the lead, schedules a
follow-up if needed, or asks for a decision. If the alert is still open an hour
later, the supervisor reviews it again. A report alone does not clear a blocker.

For an external failure, expect a diagnosis rather than a speculative patch or
a replay of an ambiguous turn. For an Xpedtr defect, the investigator
can commit a tested repair and request release. Xpedtr starts a fresh
independent reviewer with the exact commit diff and without factory MCP tools
or the investigator's session. Supported review harnesses are Xkodr ACP over
a local socket, Codex CLI, and Claude Code CLI. Custom ACP harnesses can
diagnose issues but cannot authorize automatic releases. Review uses the
harness's native controls and trusts host-admin policy, including any managed
Claude Code hooks. A reported reviewer tool call invalidates the verdict.
Only an approval for the exact commit can schedule the release. The release worker still
checks the commit, runs isolated validation, waits for idle agents, and rolls
back the local installation if restart fails. Repairs may touch any part of
Xpedtr, including packaging, database migrations and formal models. Changes to the
review and release gate itself still require operator review, as do dependency
changes, file deletions, executable or binary files, and diffs above 60 KB. If
a failed release migrated the database, the rollback restores its prior state.
A missing or rejected review stops release.
After a successful deployment for the current supervisor failure, the monitor
requests one resume of the saved session. A report, pending release, or failed
release does not trigger a resume. Normal bootstrap and MCP checks still apply.

## Project status

See [the product and implementation spec](docs/spec.md).

### Supervisor reviews and delivery

The existing supervisor reviews active work about every 15 minutes **if the board
has changed since its last review**. A supervisor may also set one follow-up with
`factory.review_later(at, reason)`; a newer request replaces the previous one.
An active factory with unfinished, non-backlog work also gets an hourly supervisor
review when no task has moved, even without new events. The supervisor works
through root blockers, decides what the factory can decide itself and asks only
for a hard stop; if every action is already taken, it stays quiet. Backlog-only and finished factories
do not get hourly reviews. The review
checks ownership, recent completions, downstream blockers, and missing handoffs.
A completed child task is not permission to unblock or execute its parent.

Most completions are internal. Use the `user-delivery` label only for a result
owed to the user. On Done, this requests a handoff. The handoff stays
pending until the team lead or the supervisor sends the result to the user with
a task-linked `message.send` and `completion=true`. Receiving a result doesn't require a reply.

Done tasks leave the board seven days after completion, unless a user delivery
is still pending. Open **Board → View archive** to search them by title or task
ID and open their details. Archiving does not delete tasks or change their state.

## Verify dispatch

Run `sh formal/check.sh` with Java 21+, Python 3.12+, `uv`, `curl` and `shasum`
on PATH. CI runs the same command. It downloads checksum-pinned TLC, checks
[dispatch](formal/scheduler/Scheduler.tla), [stage accountability](formal/scheduler/Accountability.tla),
[coordinator recovery](formal/scheduler/Recovery.tla), and the
[all-member recovery target](formal/scheduler/MemberRecovery.tla), then runs
Hypothesis traces against the Python service and the dispatch regression tests.
No live factory or model credentials are needed.

The dispatch model covers one active factory, three implementation tasks, two worker
slots, two concurrent dispatchers and a cap of one or two. `Read` is the
unlocked preflight in `dispatch_ready`; `Commit` repeats the query inside
`BEGIN IMMEDIATE`. A full factory queues work. Reaching capacity invalidates
prior wakes even when no tick sees the factory full. A wake notifies the lead;
it does not assign a worker.

- TLC checks capacity, unique assignment, and valid, nonduplicate notifications.
  With fair ticks, eventual uptime, a runnable lead and continuously available
  capacity, a continuously waiting task eventually gets a wake.
- Restart drops uncommitted reads but preserves jobs and notification history.
  The Python check reopens SQLite between operations, not mid-transaction.
  Release combines worker stop and supervisor release. The model excludes
  lowering the cap below occupancy, lead replacement, blocked work and delivery
  to a harness. It does not prove the Python implementation or human ownership.
- To test the checker, in a disposable copy replace `LET emit == Pending` with
  `LET emit == reads[i]` and run the command. Expect `ValidNotifications` to
  fail. Replay unexpected traces against the service before treating them as bugs.

The accountability model follows one assigned Ready or WIP card through two
revisions (claim, stage transition or unblock). It explores each worker role
and a lead-owned card. A finished task turn leaves the owner responsible;
acknowledging a handoff does not advance the card or reset a deadline.
A same-owner stage change invalidates the old wake but retains evidence of a
finished turn. A new claim or unblock starts a fresh evidence window.

- A continuously idle, unresolved owner triggers a lead wake, then supervisor
  escalation after five minutes, then a durable investigation incident after
  another five minutes. Unavailable recipients and self-notification of the
  lead are skipped. Busy owners pause interventions, not the clock. A scheduler
  snapshot must still match the revision and escalation level at delivery.
  A completed intervention cannot be delivered again at that revision and
  level, even after restart. An interrupted prompt is not a completion.
- TLC assumes eventual uptime, a stable eligible revision, weakly fair scans
  and timer expiry. `FiveMinutes` models a deadline crossing, not wall-clock
  latency. Restart between turns preserves obligations and deadlines, but a
  scheduled board member must pass an authenticated MCP probe before work.
  A detected failure closes that gate and queues an investigation. Failures for
  that member coalesce until a run starts; a later failure queues again.
- The model abstracts the probe result and stage events. It does not prove
  harness delivery, detection of unreported errors, investigator execution,
  or successful resolution. The investigator is not gated on board MCP.
  To reproduce a silent stall in a disposable copy, add `/\ ~ack` to
  `Escalate` and run the checker. Expect a temporal counterexample after `Ack`.

Recovery models one saved coordinator, one released card with an optional human
question, one pending handoff and two competing investigations. With eventual
uptime, eligible configuration, fair scans, advancing deadlines and returning
turns, TLC checks repeated retry and review, queue rotation and handoff pickup
if verification stays healthy. Review assumes an available supervisor; ordinary traffic cannot take two consecutive turns once review has priority. The model
does not assume consent, successful probes, reassignment or eventual repair.

`MemberRecovery` checks the **target protocol**, not current service conformance.
Two slots represent members of any role, with independent failures and recovery
dependencies. A failure queues recovery. A restart preserves the queue and puts
interrupted attempts back in it. Recovery resumes a saved session or replaces a
lost one, then requires a successful readiness probe before the slot can take
work. An uncertain handoff stays quarantined without blocking member recovery.
The model does not require an investigator, a patch, or an operator action.

- `NoPermanentFailure`: once the factory stays up and a member's dependencies
  stay usable, every failure of that member eventually leads back to `ready`,
  even if the other member stays down. TLC assumes fair launch and probe steps
  per member. Availability abstracts the ability to launch and pass an
  authenticated probe, including capacity and valid credentials. The model
  does not guarantee recovery during a permanent outage or intentional stop.
- To check that the property catches a stuck member, in a disposable copy
  add `/\ m # "b"` to `Launch`. TLC should find a `NoPermanentFailure`
  counterexample where dependencies recover but member `b` stays queued.
- The Python trace still covers only existing coordinator behavior. The service
  does not yet implement this protocol for failed workers, lost sessions, or
  handoffs with an unknown outcome. A green TLC run is not proof that the
  running service recovers those members.

For incident review, include the failing trace, the matching service behavior
and any proposed model or assumption change. The investigator may publish a
change under `formal/` through its automatic repair path once the independent
reviewer approves the exact commit. The release sandbox does not run TLC, so
the investigator runs `sh formal/check.sh` and reports the results for review.
