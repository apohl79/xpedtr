# Xpedtr control plane: spec (draft v0.1)

Status: draft for review. It supersedes `.local/xkodr-factory-spec.md` and `.local/xkodr-factory-handoff.md`, which assumed an Xkodr-integrated design.
Product name: **Xpedtr** (pronounced “expediter”). The standalone project lives in `~/workspace/code/xpedtr`.

## 1. Purpose

Xpedtr is a standalone, local-first control plane. It runs agent teams across one or more repositories and can run several factories on one host.

- Use a **web control plane** to define harnesses, models, roles, and factories, and to watch and steer work.
- Agents run in their own harness CLI: Xkodr, Codex, Claude Code, Cursor, and others. Xpedtr starts and drives those agents.
- **All team management goes through MCP tools** that Xpedtr exposes to its agents. This includes spawning teammates, moving tasks, messaging, asking the user, and editing roles.
- **Xpedtr is the source of truth** for tasks, decisions, and events. Transcripts and repository ledgers are not.
- **Xpedtr does not replicate harness UIs.** The user refines new work by talking to the supervisor in the supervisor's own harness (for example the Xkodr app). The web UI shows factory exchanges and public text reported by ACP, and links into the native session for full harness interaction.
- **Xpedtr runs unattended forever.** Members are woken by events; there is no schedule. Pausing is a manual action.

### Design stance

Model the factory as a **pipeline with gates, not a simulated office**. Roles are stage responsibilities and protocols, not personalities. Use a human-like role only where it is the clearest owner for a gate, such as the user-facing supervisor.

### Non-goals (v1)

- Diff review UI, PR authoring UI, embedded browser, terminal, or dev-server preview. Harnesses and Git hosting already cover these.
- A general-purpose harness chat client. In the factory Conversations tab, the operator can message active agents and answer Inbox questions, but cannot speak as another member.
- Multiple users, accounts, cloud hosting, or remote hosts. Xpedtr binds only to localhost.
- Two-way Jira sync. Each factory has one source of truth.
- Storing provider credentials. Each harness keeps its own authentication.
- Personas, avatars, or "team chat" theatre.

## 2. Lessons carried over from Bandloom

Each lesson becomes a mechanism, not a prompt instruction.

| Problem seen | Mechanism |
|---|---|
| Decisions sent but not received, and steer/message calls failed | Messages are durable records. Xpedtr delivers them as a prompt to an idle session or queues them while busy. It records delivery and acknowledgement and shows undelivered messages in the UI. |
| A blocked agent stopped and waited forever | A blocked task has an owner and an unblock condition. When the condition clears, Xpedtr wakes the assigned member automatically. |
| Status chatter cost tokens | No status-report tool exists. State changes are events, and the board is the status. |
| Settled questions were asked again | `decision` records can be searched and are injected into a task's context when it is assigned. |
| Only the supervisor should initiate contact with the user | `user.ask` is a permission. By default, the supervisor and the team lead have it. Questions appear in the UI inbox and trigger a notification. |
| Agents stopped to ask for approval of routine steps | Factory policy `autonomy` is `proceed` by default: a question is a notice that blocks nothing, and the member continues with its first option. Only a question that names a hard stop (`needs`: `spend`, `credentials` or `irreversible`) waits for the user. |
| An accidental paid-provider call happened | Each factory has a spend and authority policy that Xpedtr enforces at launch and permission time, not in role text. The permission mode is configurable; see section 7. |
| Self-review missed bugs | Gate rule: the reviewer or verifier of a task must be a different member from the implementer. Xpedtr enforces this. |

## 3. Concepts and data model

One host daemon uses one SQLite database at `~/.xpedtr/factory.db`. Every row except installation defaults is scoped by `factory_id`.

- **Installation:** host-wide defaults. Includes default roles, the default pipeline, harness definitions, model catalog, concurrency cap, permission mode, and UI preferences. The runtime ships a **baseline** (default roles and pipeline) that seeds an empty installation. After that, all of it is data that users and agents edit.
- **Harness:** a way to start an agent. On first start, and on demand, Xpedtr **detects installed harnesses** (command on `PATH` or a known app location; for ACP kinds `initialize` succeeds; for CLI kinds a live continuation test passes) and registers them. Fields:
  - `id` and `kind` (`acp`, `cli-claude`, `cli-codex`, or `xkodr-app-server`)
  - `command` and `args`
  - `env_allowlist`
  - `supports`, for example `mcp_http`, `mcp_stdio`, `usage_reporting`, `resume`
  - authority flags mapped to CLI flags, such as sandbox, approval, and network
  - `priority`. Default order: Xkodr → Codex → Claude Code → Cursor → Gemini → others.

  A role's `default_harness` is `auto` unless set. `auto` resolves to the highest-priority installed harness that is healthy and has a model allowed by policy. The reviewer/verifier independence gate is about members, not harnesses; a different harness is only a preference when more than one is installed.
- **Model:** `id`, `harness_id`, provider model string, `cost_class`, and optional effort. **Models are read from the harness itself** (`harness detect` and `harness refresh-models`: Claude from its `--help` aliases, Codex from `codex debug models`, ACP harnesses from the model option of a throwaway `session/new`). There is no manual model create, edit or remove, in the CLI or the UI.
- **Default harness:** an installation setting (`xpedtr harness default <id|auto>`). Each role can override harness and model per factory (`xpedtr role configure <role> --harness H --model M`; `default` clears). Resolution for a spawn: explicit harness, then the explicit model's harness, then the role's harness, then the installation default harness, then the highest-priority verified harness. With no model set, the harness chooses its own (for example Xkodr's router).
- **Factory:** `id`, `name`, `color`, `repos[]` (path and default branch), worktree root, tracker config, policy, concurrency cap, and status (`active`, `paused`, `archived`). A factory may use one repository, a monorepo, or several repositories.
- **Role:** a versioned record per factory. Roles can be created, edited, and retired at any time in a running factory, through the UI or MCP; no restart or new factory is needed. Fields:
  - `id`, `name`, `version`
  - `instructions`, a short protocol in Markdown
    - Role instructions are delivered as developer/system instructions, not as a prompt, so they stay at the head of the context, are never compacted away, and form a stable cache prefix. Claude gets `--append-system-prompt` on every launch and resume; Codex gets `-c developer_instructions=...` on every turn; `xkodr-acp` gets `-c developer_instructions=...` when the thread is created, and the thread keeps them across resume. Other ACP harnesses fall back to sending them in the first prompt.
  - `permissions`, a list of MCP tool scopes
  - `default_model`
  - `stages[]`, the pipeline stages the role may own
  - `source`, either `installation-default@vN` or `factory`
- **Pipeline:** per factory, an ordered list of stages with gates. Section 4 defines the default.
- **Member:** a running or idle agent instance. Fields: `id`, a readable `handle` such as `impl-2`, `role@version`, `model`, `harness`, session reference, status (`starting`, `idle`, `busy`, `blocked`, `stopped`, `failed`), current task, and `spawned_by`.
- **Task:**
  - `id`, `title`, `body`, `repo_ids[]`, `labels`
  - `stage`, `state`, `assignee`, `parent`, `depends_on[]`
  - acceptance criteria
  - `blocked_on`, one of `user`, `task`, `member`, or `external`, plus a reason
- **Message:** `from`, `to` (a member or `user`), `task`, body, and the timestamps `created`, `delivered`, and `acknowledged`.
- **Decision:** `question`, `answer`, `decided_by` (`user`, `supervisor`, or a member), scope (`task` or `factory`), and links.
- **Event:** an append-only, harness-neutral log. Fields: `ts`, `factory`, `actor`, `type`, `task`, `member`, and `data` JSON. This is the source for the UI, retrospectives, and audit.
- **Run:** one harness session lifetime for a member. Fields:
  - harness, model, `role@version`, and task
  - `started` and `ended` timestamps
  - `exit_reason`
  - `transcript_ref`, a path or session ID
  - `usage` (tokens and cost) when the harness reports it structurally; otherwise `null`, meaning unknown

## 4. Pipeline (default)

```mermaid
flowchart LR
    New --> Ready --> Plan --> Implement --> Review --> Verify --> Integrate --> Done
    Review -- findings --> Implement
    Verify -- findings --> Implement
    Active[Unfinished work] -- concrete wait --> Blocked
    Active -- defer --> Backlog
    Blocked -- defer --> Backlog
    Backlog -- reconsider --> New
```

Board columns are grouped as **Backlog**, **New**, **Ready**, **WIP** (`plan`, `implement`, `review`, `verify`, `integrate`), **Blocked/Waiting**, and **Done**. Repository, label, member, and stage are filters on the factory board. They are never separate boards.

**Backlog** is a deliberate decision to do work later. It has no active owner and is not dispatched. Use `task.transition(to="backlog", note=...)` to park a card; release it to `new` for fresh intake, not straight back to delivery. The same card retains its evidence, findings, and dependencies. A linked Inbox reply can explicitly defer the task (`inbox answer ID --answer "Later" --defer-task`). Notes alone are not authorization. **Blocked** means there is a concrete outstanding condition, such as a dependency, a missing resource, or an open human question. The lead reviews changed blockers together: prerequisite state, evidence, recorded decisions, owner failure or reply, and an agreed follow-up deadline. `task.block` accepts `owner` (member id; defaults to assignee or lead), `wake_task` (prerequisite id for a task blocker), and `follow_up_at` (ISO timestamp with timezone). A review that leaves no actionable commitment escalates to the supervisor once for that condition. An open user question waits for its answer without starting a review. Parked cards do not trigger this review. A deferring reply withdraws any other open questions on that card without answering them.

### Gates (enforced by Xpedtr)

- `ready` requires acceptance criteria.
- `review` and `verify` must be done by a member other than the task's implementer.
- Only the task's implementer completes `implement`. One exception recovers a card whose implementer was released and cannot be replaced. The supervisor calls `task.implementation.complete(id, child, expected_member, reason)`; this only files an approval request in the operator's Inbox. After the operator approves that request, the supervisor repeats the call with `approval` and the unblocked, unowned card moves from `implement` to `review`; a pipeline where `review` does not directly follow `implement` is refused. It requires a child of that card that reached `done`, after the card last entered `implement`, with distinct implementer, reviewer and verifier. An approval covers one card, child and release and works once; a used, rejected, changed or other card's approval is refused. The card records no implementer, the transition event names the supervisor, child, released member and approval, and the card's own later gates still apply; the child's gates do not count for it.
- Links and reconciled evidence are records, not gates. A coordinator (supervisor, or a role with `task.link`, by default the team lead) may set or clear a task's parent with `task.link(id, parent_id, expected_parent_id)`; the expected parent must match and cycles are refused. `evidence.reconcile(task, child, sha256, review, verify, decision)` records on an unfinished parent that a done child's artifact is covered. It requires evidence written by the child's own reviewer and verifier during their latest stage, each naming that SHA-256, and a later task decision recorded by the operator. Neither call moves a task, changes its owners or passes any gate. A coordinator may also drop obsolete scheduling dependencies with `task.dependencies.remove(id, remove, expected)`. The task must be unassigned and in `ready`; `expected` must equal its complete current `depends_on` and `remove` must be part of it, so a call based on an older view is refused. Only the named edges of that task are deleted and a `task.dependencies_removed` event records the previous, removed and remaining ids. The task's stage, state, owner and parent, its other dependencies, every other task and all stage gates are unchanged; the task becomes eligible for pickup once its remaining dependencies are done. Dependencies cannot be added after creation.
- `review` and `verify` may pass the task forward or return it with findings. A return increments `reopen_count`.
- `integrate` requires the factory's integrate permission. Push or merge stays off unless the factory policy enables it.
- A factory can remove a stage, for example `plan` for small tasks, or add one, such as `security-review`. The default pipeline is copied from installation defaults.

### Default roles (installation defaults, copied into each new factory)

Naming: the **supervisor** is the role the user talks to (in its own harness session). The **team lead** is scheduled by Xpedtr to run delivery. The **scheduler** is the daemon component that starts members and delivers queued prompts.

New, unassigned work produces one batched intake prompt, including existing untriaged intake at upgrade. It goes to the runnable team lead that dispatch would wake, or to the supervisor when no lead is running. A batch counts as reviewed when its turn ends, so the prompt waits while another scheduled supervisor or lead is busy. An Inbox answer is a decision to triage, not an instruction to start. For unowned ready work with finished dependencies and no open question, the scheduler notifies an existing team lead or requests one under the normal factory and host limits. For later batches, dispatch resumes the last managed lead in its original native thread and worktree when available. If recovery fails, dispatch starts a replacement under the same limits rather than retrying the broken session indefinitely. It does not automatically start a metered lead. The lead plans the work and assigns an existing worker or requests one with `member.spawn(role, task)`. An agent-requested spawn with a task assigns the task atomically and requires assignment permission.

Unowned work at any active delivery stage wakes the lead, not just `ready` work. The wake names the current stage and its gates so the lead can assign a reviewer, verifier, integrator, or custom-stage owner without restarting implementation. The scheduler checks existing cards after restart and suppresses superseded wakes. New intake and returns to `new` go to the intake owner described above; backlog, blocked, waiting, rejected, and done cards are not delivery work.

While the assigning lead is idle, the factory checks its assignments at most once every 30 seconds. It notifies the lead when an owner fails, or when a task-linked message to the owner has gone unanswered on that task for 15 minutes and the owner is not busy or starting. More reminders do not reset the deadline or produce new alerts; an owner reply ends that episode. The factory does not reassign the card or interrupt the worker. A finished assignment turn with no handoff on a WIP card also prompts the lead to check in.

These roles reuse the default texts from the Bandloom/Xkodr discussion. Their wording focuses on responsibility and protocol, not personality.

| Role | Owns stages | Key permissions | Default model class |
|---|---|---|---|
| `supervisor` | front desk and watchdog: turns user messages into objective cards, clears stalls, delivers undelivered results | `user.ask`, `decision.*`, `role.*`, `factory.policy.propose` | strongest |
| `team-lead` | the driver: intake from `new`, `ready`, `plan`, assignment, unblocking, notices and result delivery to the user | `user.ask`, `member.spawn`/`stop`, `task.*`, `message.send` | strong |
| `implementer` | `implement` | `task.update` (own task), `message.send` | strong/fast |
| `reviewer` | `review`; also runs the acceptance scenario when the pipeline has no `verify` stage | `task.transition` (review), `finding.add`, `evidence.add` | different model or harness from the implementer when available |
| `verifier` | `verify` | `task.transition` (verify), `evidence.add` | fast |
| `integrator` | `integrate` | `task.transition` (integrate); push only if policy allows | fast |

A small factory can bind several stages to one role, such as `supervisor+team-lead`. The independence gate still applies.

### Role editing

Any member with `role.*` can create or change a role through MCP. The user can also do so in the UI. New roles become available to `member.spawn` immediately. Every change chooses a scope:

- `factory`: a new role version in this factory. New spawns and the next run of existing members use it.
- `installation`: the installation default changes, and only new factories receive it. A role edit proposed by an agent needs user approval in the UI or through `user.ask`. User edits made in the UI apply directly.

## 5. Architecture

```
 Browser UI ──HTTP/SSE──┐
                        ▼
              factoryd (one per host, 127.0.0.1)
   ┌───────────┬────────────┬────────────┬──────────────┐
   │ REST + SSE│ MCP server │ Scheduler │ Policy engine│
   │ (UI/CLI)  │ (agents)   │ (runs)     │ (authority)  │
   └─────┬─────┴─────┬──────┴─────┬──────┴──────┬───────┘
         └──────── SQLite (tasks, events, roles, …) ┘
                                  │ ACP / app-server JSON-RPC over stdio
                    ┌─────────────┼──────────────┐
                 codex-acp   claude-agent-acp   xkodr app-server  (cursor, gemini, … via ACP)
```

### Runtime adapters

Transport is chosen **per harness**, by whichever integration gives native session resumability with the least adapter code. Decided by the user: Claude Code and Codex are driven through their own CLIs (`cli-claude`, `cli-codex`); Xkodr and Gemini use ACP; others use ACP when it works.

- **CLI harnesses** (`src/xpedtr/cli_harness.py`). One non-interactive CLI process per turn, resumed by the harness's own session id, so every session is the harness's own persisted conversation:
  - Claude: `claude -p --output-format stream-json --verbose --session-id <uuid>` on the first turn, then `--resume <uuid>`. MCP comes from `--mcp-config <json> --strict-mcp-config` (nothing is written to Claude config); `--allowedTools mcp__xpedtr` lets the member use the team tools.
  - Codex: `codex exec --json` on the first turn; the native thread id comes from the `thread.started` event, then `codex exec resume <thread-id>`. MCP comes from per-run `-c mcp_servers.xpedtr.*` overrides, with `default_tools_approval_mode="approve"` for the team tools.
  - Session creation runs one handshake turn so the id exists in the harness store before Xpedtr records it. The recorded `native_session_ref` is the id the harness itself reported.
  - `harness test <id> --model <m>` runs a live check: create a session, tell it a random word, reopen it by the stored id with a fresh process, and require that it recalls the word. Only a pass sets `native_resume_verified`.
  - The permission mode maps to launch flags: Claude `bypassPermissions`/`acceptEdits`/`default`; Codex full bypass/`workspace-write`/`read-only`. Subscription login stays inside the harness; Xpedtr never reads credentials, and secret-looking environment variables are never forwarded.
- **Xkodr** is an ACP harness through `xkodr-acp`, an app-server client (not part of Xkodr core). It attaches to the shared Xkodr app-server (`xkodr app-server daemon start`). ACP session id equals the native thread id, and the native resume command is `xkodr resume --remote unix://<XKODR_HOME>/app-server-control/app-server-control.sock <id>`; `harness test <id> --model <m> --provider <p>` proves it by creating a session with a sentinel and requiring that the native TUI, attached through that command, shows it. A standalone `xkodr exec resume` is refused while the app-server holds the thread.
- **ACP harnesses** use the client described next.

- New supervisors start at the factory worktree root without private Git worktrees. Team leads in a factory with multiple repositories also start at the factory root and keep their own per-repo worktrees. Single-repo members start inside their repo worktree. Workers (implementer, reviewer, verifier, integrator) never start at the factory root: a worker spawned for a task that names exactly one repository starts inside its own worktree of that repository, and any other worker in a multi-repository factory starts in its own member directory, which holds only its worktrees. If that directory cannot be resolved the launch fails instead of falling back. Root-based sessions record their launch directory for resume and `member open`; upgrading does not move existing sessions.
- A harness that grants writes under its working directory, such as guarded Codex CLI, can write below the factory root, including other members' worktrees. Separate worktrees keep working copies distinct but are not a write boundary in that mode.
- For ACP harnesses Xpedtr acts as an **ACP client**. The scheduler starts the harness's ACP command once per member (for example `codex-acp`, `claude-agent-acp`, `gemini --acp`). It sends work through `session/prompt` and receives `session/update` streams. There is no per-turn CLI invocation and no output scraping.
- **No per-harness MCP setup.** The scheduler supplies a per-session `xpedtr mcp-stdio --member-token-file <path>` server at launch and resume. The bridge reads the current member token on each request; a restart revokes the old token without breaking the live native thread. Same-role workers never share credentials. When a supervisor is replaced in the same native session, the bridge follows that session to its current managed member. No global harness configuration is changed.
- **Upgrade from role-wide token files:** old `--token-file` bridges remain fixed at startup; they cannot adopt a new member's credentials. Before deploying to a still-loaded legacy Xkodr thread, let its turn finish and unload that thread while the Xpedtr service is stopped. If a native client is keeping it loaded, a targeted archive followed immediately by unarchive preserves its ID and history. Restart Xpedtr and verify the thread's `factory.context` returns the intended member.
- Remaining per-harness work is limited to: installing the ACP adapter, the harness's own login, and mapping the permission mode to launch flags.
- ACP `session/request_permission` goes to the **policy engine**, which returns allow, deny, or ask. **Ask** creates an inbox item. Authority is therefore enforced outside role text.
- **Xkodr** has no ACP support today (checked in `apohl79/xkodr`). Native ACP agent support is being added in Xkodr itself (`xkodr acp`) so all harnesses go through one path. Xpedtr has no Xkodr-specific adapter; until Xkodr ACP lands, Xkodr is simply not detected as an installed harness.
- MCP tools are available **only inside factory sessions** because Xpedtr injects them per session. They are not installed globally in any harness.

### Refining work with the supervisor (in the harness)

The supervisor is an ordinary harness session that the user can open in that harness's own UI.

- **Harness-owned session:** Xpedtr starts the supervisor through ACP. When the harness persists ACP sessions in its own store (Xkodr threads, Claude sessions), the UI shows an **"Open in <harness>"** link or the resume command, for example `xkodr resume <session-id>`. The user talks to the supervisor there; Xpedtr keeps driving the same session via `session/load` when the user is not active.
- **Native resumability is required for every real harness integration.** An ACP `session/load` or `session/resume` implementation alone is not sufficient. Xpedtr must expose the harness-native link or resume command and verify that it opens the same persisted conversation, with its prior context, in the harness's supported UI or CLI.
- **User-started supervisor:** the user can start a session in their harness and run `factory attach <factory> --role supervisor`. This registers the stdio MCP bridge with a supervisor token for that one session. This is the only case that touches harness MCP config.
- Concurrent turns are avoided: Xpedtr never starts turns in an attached supervisor session. **Known limitation (MVP):** messages to an attached supervisor are therefore not auto-delivered; the supervisor reads them with the MCP tools (`factory.context`, `message.*`) during its own turns.

### Message delivery and wake-up

The scheduler owns one prompt queue per member.

- If the member is idle, a new message, assignment, or cleared block is sent as the next prompt immediately.
- If the member is busy, the item waits in the queue.
- If the member is stopped, Xpedtr starts a new run that resumes the session when the harness supports `resume`. Otherwise, it starts a fresh session with a task brief.
- Delivery is recorded when the prompt is accepted. Acknowledgement is recorded when the member calls `message.ack` or acts on the task.

### Multi-factory

- Each factory has its own worktree root, concurrency cap, policy, roles, and pipeline.
- A host-wide cap limits simultaneous scheduler-managed turns across factories. Externally driven, attached sessions are outside this limit. Idle sessions do not use slots. A supervisor can reconnect while all slots are occupied; its next turn waits for capacity.
- Factories cannot read each other's data through MCP because tokens are scoped by factory and member.
- `paused` stops normal prompting but keeps state. Xpedtr lets an in-flight turn finish, then asks each active managed agent to pause; agents wait for resume. On resume, Xpedtr asks those agents to continue before delivering queued messages or normal work. `archived` makes the factory read-only. Deleting a factory permanently removes its database records, including event history. Source repositories, worktrees, and native session files are not deleted.
- The daemon runs as a user login service (launchd on macOS, systemd user unit on Linux), restarts on failure, and resumes members after reboot.

### Bootstrap from a running agent

Use `xpedtr factory create <name> --repo <path>... [--from-defaults]` or `POST /api/factories`. An existing agent session can bootstrap a factory by running the CLI. Xpedtr starts that factory's supervisor member, and the supervisor runs everything after that. Creation fails, and creates nothing, when the supervisor role has no model; pass `--supervisor-model <catalog model id>` (or set an installation default for the `supervisor` role). `--no-supervisor` creates a factory without a supervisor. If the model is set but the harness is not yet verified, the factory is created with the supervisor pending and `factory bootstrap-retry` starts it.

## 6. MCP tool surface (agents)

Calls are authenticated by a member token. Xpedtr derives the caller's factory and role and enforces the operation's permissions or role restriction. Xpedtr provides context; harnesses provide tools.

- `factory.context()`: factory, repositories, policy summary, caller role text, and active decisions
- `repo.add(path, default_branch?)`: supervisor only. Register an existing directory on the daemon host in the caller's factory. The branch defaults to `main`.
- `repo.remove(id?, path?)`: supervisor only. Give either the repository ID or the registered path from `factory.context`, not both, to unregister it from the caller's factory. Does not delete files.
- `task.list(filter)`, `task.get(id)`, `task.create(...)`, `task.update(id, fields)`
- `task.claim(id, assignee?)` (assigning another member requires `task.assign`), `task.transition(id, to, note)`, `task.block(id, on, reason)`, `task.unblock(id)`
- `finding.add(task, severity, body)` and `evidence.add(task, kind, ref, summary)`
- `member.spawn(role, model?, harness?, task?, handle?)`, `member.stop(id)`, `member.list()`
- `message.send(to, body, task?, in_reply_to?)` and `message.ack(id)`. An agent with `message.send` may answer an operator direct message addressed to it once, using `to="user"` and the original message ID in `in_reply_to`. This does not grant `user.ask` or create an Inbox item.
- `message.receipt(task, messages, approval?)` returns original agent-to-agent messages to the current assignee of an unfinished task: sender and recipient, timestamps, the exact body and the `message.sent` event that recorded it. Each entry of `messages` names a message `id` and the `task` it is linked to, which must be that task or one of its direct children; the message row and its append-only send event must both confirm that link and the sender. Under `autonomy: proceed` the factory approves the request itself and the first call returns the messages; the Inbox item stays as the record. Under `autonomy: ask` the first call only files an approval request in the operator's Inbox. After the operator approves it, the same assignee repeats the call with `approval` and the same list. An approval covers one assignee, task and exact message list; it stops working when the task is reassigned or finished. Messages to or from the user, unlinked messages and messages of other tasks or factories are refused. A read never acknowledges, delivers or changes anything. While such a request is open, an `external` block placed on that task after the request, with the requester still its assignee and either live or parked by the scheduler for that hold, counts as a wait on the operator like an open task question: it needs no follow-up time and is not sent to blocker review or escalated. A block that predates the request, or a request that is resolved or belongs to a replaced, failed or deliberately stopped assignee, gives no such cover. When the operator approves or rejects the request, that requester, under the same conditions, gets a task-linked message, which resumes a parked member; the block stays until someone clears it and nothing is read automatically.
- `decision.record(question, answer, scope)` and `decision.search(query)`
- `user.ask(summary, why, time_needed, options[], needs?)`. For a user blocker, `task.block` also accepts `options[]` (CLI: repeated `--option`) and `needs`. Under `autonomy: proceed`, a call without `needs` records a **notice**: the Inbox shows it under Notices, no task changes state, and the result tells the member to proceed with its first option. The user may acknowledge a notice (nobody is woken) or reply to override it (the reply reaches the sender, else the task's assignee, else a lead or supervisor). With `needs` (`spend`, `credentials` or `irreversible`) the call is a blocking question as before. Under `autonomy: ask` every call blocks.
- `role.get(name)` and `role.update(name, patch, scope)`. An installation-scope update proposed by an agent creates an approval item.
- `retro.facts(since)`

Do not add a `status.report` tool.

### CLI contract (complete management surface)

The CLI is a first-class control surface, not a setup-only wrapper. Every core
operation exposed by the UI or MCP has a CLI equivalent; no browser is needed
to administer a factory or operate its team. The CLI talks to the same local
daemon and SQLite-backed service as the UI and MCP server. Commands support
human-readable output and stable `--json` output for scripts.

```text
xpedtr serve [--host 127.0.0.1] [--port auto]
xpedtr setup [--permission-mode yolo|guarded|ask]
xpedtr status [--json]
xpedtr factory list|create|show|select|pause|resume|archive|delete
xpedtr conversation list [--thread THREAD] [--before CURSOR]
xpedtr conversation send THREAD --body TEXT
xpedtr repo list|add|remove
xpedtr role list|show|create|update|retire|defaults
xpedtr harness detect|list|priority|test|refresh-models|default
xpedtr model list|select      # read-only catalog; use `role configure` to choose
xpedtr role configure <role> --harness H --model M
xpedtr ui [--no-open]         # opens the browser
xpedtr member open|launch <id> # resume command / open in the harness desktop app
xpedtr task list|show|create|claim|update|transition|block|unblock
xpedtr member list|show|spawn|stop
xpedtr message list|send|ack
xpedtr decision list|show|record|search
xpedtr policy show|set
xpedtr events [--since ...] [--type ...]
xpedtr retro generate|show
xpedtr service install|uninstall|start|stop|restart|status|logs
```

Factory and task operations accept explicit IDs or use the selected factory.
`--factory <id>` overrides selection. Commands fail with a concise error when
no factory is selected rather than silently targeting the wrong one.
Destructive actions require an explicit confirmation flag in non-interactive
use. Shell completion and a full-screen terminal UI are optional and do not
replace this command surface.

## 7. Authority and spend policy (per factory)

**Permission mode** is an installation default, overridable per factory and per role:

- `yolo`: harnesses launch with approvals bypassed and full access, and ACP permission requests are auto-allowed. Spend and credential rules still apply. **This is the shipped default**, because the primary goal is that the factory and the user are never blocked on approvals.
- `guarded`: the rules below decide allow, deny, or ask.
- `ask`: every permission request becomes an inbox item.

The setup wizard shows the mode and lets the user change it before the first factory starts.

- **Model allowlist and cost class:** `metered` models are denied unless a budget is set. Xpedtr tracks the budget only where usage is reported. Unknown usage counts as unknown, not zero.
- **Harness flags:** Xpedtr sets sandbox, approval, and network flags from the permission mode at launch. In `guarded` mode, ACP permission requests are matched by rules such as `push`, `network`, `credential path`, and `device` to choose allow, deny, or ask.
- **Environment:** Xpedtr passes only allowlisted environment variables. Provider API keys are absent unless policy grants them.
- **Integration:** push or merge is off by default. If enabled, it is restricted to the configured branches.
- **Web security:** the daemon listens only on `127.0.0.1`. It checks Host and Origin against DNS rebinding and requires a UI session token. MCP tokens are per member and revoked when the run ends.

## 8. Retrospectives (harness-neutral)

1. **Primary source:** the events and runs tables. Xpedtr computes:
   - cycle time per stage
   - reopen/return rate by stage and role
   - wait time on the user and number of asks
   - message delivery latency and undelivered count
   - spawns per task
   - idle-while-assigned time
   - usage where known
2. **Optional per-harness extractors** add tool-call counts, failures, and compactions to a run. They are only enrichment.
3. **Raw transcripts** are opened only from a flagged item through `transcript_ref`.
4. A retrospective runs after a milestone or on demand. Xpedtr generates the facts page. The supervisor or team lead records **one** process change with an owner as a decision or role update, and the next retrospective checks it.

## 9. Web UI

The UI should be simple, colorful, and fast.

### Layout

- **Left sidebar:** a factory switcher where each factory has its color dot and status, a "new factory" action, and installation settings.
- **Factory view (default):** (one view per factory instance)
  - **Board:** grouped columns from section 4. Cards show stage chip, repository chips, assignee handle, blocked reason, and reopen count. Filters cover repository, label, member, and stage.
  - **Conversations:** Factory messages are grouped by participant pair, including supervisor–team-lead and agent–agent exchanges. Inbox requests and decisions appear with the corresponding exchange. The Supervisor has one direct conversation across restarts. Direct timelines include public ACP text labeled as session history, not a factory message or a decision. Operators can contact any active managed agent. Agent-to-agent conversations are read-only to the operator. A native window may not broadcast its turns to the connected ACP client; supported agents can replay them on session load. CLI-only harnesses do not supply this ACP stream. History is local to the factory and available only through the operator interface.
  - **Inbox:** "Waiting for you" items, including `user.ask`, approvals, and permission prompts. Each item shows the summary, why it matters, time needed, a reply dialog with a single selection (free text only for open-ended questions), and an "Open supervisor in <harness>" link for longer discussion. The inbox has a count badge.
  - **Notifications:** browser Notification API only (the inbox also updates live over SSE). The daemon sends no OS-level notifications. Optional phone push through a pluggable notifier (for example ntfy) in M2.
  - **Team:** members, role@version, model and harness, status, current task, the last event, an "Open session" action, and stop/restart actions.
  - **Activity:** a live event stream over SSE with filters.
  - **Roles and pipeline:** an editor with version history and diffs. Saving asks for the scope, `factory` or `installation`.
  - **Policy**
  - **Retro**
- **Installation settings:** detected harnesses with priority order, "re-detect", and "test launch"; the default harness; the read-only model catalog per harness with "refresh models"; permission mode; default roles and pipeline; and host caps.

### Theme

Xpedtr uses CSS custom properties and switches mode with `prefers-color-scheme` plus a manual toggle. The dark theme is taken from Xkodr: `remote-agent/xkodr_remote_agent/host_assets/host.css` and the City Lights TUI palette `xkodr-rs/tui-render/src/city_lights.rs`.

| Token | Dark (Xkodr) | Light (derived) |
|---|---|---|
| `--canvas` | `#1a2128` | `#f4f6f8` |
| `--sidebar` | `#12171c` | `#e8edf1` |
| `--surface` | `#222b33` | `#ffffff` |
| `--raised` | `#2d3946` | `#eef2f5` |
| `--border` | `#050607` | `#d3dbe2` |
| `--text` | `#a0b3c5` | `#1d252c` |
| `--muted` | `#718ca1` | `#5a646e` |
| `--accent` (teal) | `#56d2ca` | `#008b94` |
| `--brand` (purple) | `#bd82f5` | `#7b3fd0` |
| `--success` | `#5cd6b6` | `#1d8a70` |
| `--warning` | `#edbd83` | `#a4601a` |
| `--danger` | `#d95468` | `#c0384e` |
| `--info` | `#588792` | `#3f6b76` |

- **Stage colors:**
  - `plan`: info
  - `implement`: accent
  - `review`: brand
  - `verify`: success
  - `integrate`: teal `#008b94`
  - `blocked`: warning
  - `rejected`/`failed`: danger
- **Factory-instance colors:** chosen from the same palette.
- **Typography:** Iosevka Aile with a system-ui fallback, and a monospace font for IDs and handles.
- **Light-mode contrast:** the light values must pass WCAG AA in the acceptance check.

## 10. Stack (minimal)

- **Python 3.12 and `uv`, one package, one process.**
- **MCP:** the official `mcp` Python SDK with Streamable HTTP. It already brings `starlette`, `uvicorn`, and `pydantic`, so REST, SSE, and static file serving use the same stack and need no extra web framework.
- **ACP:** start with the official Python ACP library. If it is heavier than a few hundred lines of stdio JSON-RPC, write the client directly. Decide after the spike in M0.
- **Storage:** stdlib `sqlite3` in WAL mode, with plain SQL migrations.
- **UI:** no build step. Use plain HTML, ES modules, CSS custom properties, `EventSource` for live updates, and no framework. Add a small dependency only when a feature needs it.
- **CLI:** `xpedtr` implements the complete command surface in section 6,
  backed by the same service as the UI and MCP. Use the standard library
  `argparse` unless the ACP/server dependency stack already supplies a suitable
  parser.

## 11. Starting points evaluated

| Candidate | What it is | Decision |
|---|---|---|
| [Vibe Kanban](https://github.com/BloopAI/vibe-kanban) (Apache-2.0, Rust + pnpm/TS, ~29k stars) | Kanban board that runs 10+ coding agents in worktrees, with diffs, PRs, and preview | **Reference only.** It is announced as **sunsetting**, and its large Rust and Node stack includes diff, PR, and browser features that are non-goals here. Borrow ideas: worktree per task, Host/Origin hardening (`VK_ALLOWED_HOSTS`), and MCP exposure of the board. |
| [Agent Client Protocol](https://agentclientprotocol.com/get-started/agents) | Standard JSON-RPC over stdio for client↔agent sessions. It covers Codex (`codex-acp`), Claude (`claude-agent-acp`), Cursor CLI, Gemini (`--acp`), Copilot, OpenCode, Goose, and others. | **Adopt** as the harness layer. One adapter covers most CLIs and includes permission requests and per-session MCP injection. |
| Xkodr `app-server` ([apohl79/xkodr](https://github.com/apohl79/xkodr) `xkodr-rs/app-server*`) | Native JSON-RPC thread/turn API | **Not used by Xpedtr.** Xkodr adds native ACP instead, built on its app-server internals. |
| [MCP Python SDK](https://github.com/modelcontextprotocol/python-sdk) | Official MCP server library | **Adopt.** Its dependencies also provide the web stack. |
| [Beads](https://github.com/steveyegge/beads) (MIT, Go + Dolt) | Dependency-graph issue tracker for agents with `bd ready` and claim | **Reference only.** It brings the Dolt backend, Go, and its own sync model. Borrow the "ready = unblocked by dependencies" query and atomic claim semantics for the internal tracker. |
| Jira through MCP | External tracker | **Deferred to v2** behind a tracker interface, with one source of truth per factory and no two-way sync. |

## 12. Milestones

- **M0 spike, 1–2 days:**
  - Start Claude Code and Codex through their CLI drivers, inject the stdio MCP bridge per run, and verify native session resume. (The ACP client is exercised with the Xkodr mock.)
  - Use a test ACP client/fixture to mock Xkodr until its ACP implementation is available; keep this mock out of production harness detection.
  - Exit criterion: Claude calls an Xpedtr MCP tool from a real session, and a mock Xkodr agent exercises the same scheduler contract.
- **M1 MVP:**
  - daemon, SQLite, and multiple factories
  - complete `xpedtr` CLI from section 6, including service management and JSON output
  - internal tracker and default pipeline and roles
  - MCP tools from section 6
  - scheduler with queue and wake-up
  - policy engine with launch flags and permission rules
  - web UI with switcher, board, inbox, team, activity, roles editor, and dark/light mode
- **M2:**
  - retrospective page and extractors (Xkodr first)
  - harness "test launch"
  - role diff view and installation-default approvals
- **M3:** Jira tracker adapter and remote hosts, if needed.

## 13. Acceptance scenarios (M1)

Each scenario runs on this host against the real daemon and UI. Use **Claude
Code and Codex through their CLIs** as the real harnesses and a **mock Xkodr ACP agent** until
Xkodr's native ACP support is available. The mock is test-only and cannot be
selected as an installed production harness. Do not use any metered model.

1. **CLI-only factory lifecycle:** without opening the web UI, use `xpedtr`
   commands to initialize defaults, create/select a factory, add two
   repositories, create a task, set a role, detect/list harnesses, spawn and
   stop a member, block/unblock the task, record a decision, inspect events,
   generate a retrospective, pause/resume, and output JSON. Verify persisted
   state after restarting the CLI process.
2. **Two factories:** create `alpha` with one repository and `beta` with two repositories using the CLI. Switch between them in the CLI and UI. Boards, members, and roles are isolated. An `alpha` token calling `beta` data is refused: MCP tool calls return an `isError` result indistinguishable from "not found" (no existence leak), and an invalid or unknown token gets HTTP 401.
3. **Bootstrap:** run `xpedtr factory create` from inside the real Claude Code supervisor session. The user can open the same supervisor conversation in Claude's supported UI/session surface, refine a request there, and the supervisor turns it into a task. The supervisor calls `factory.context`; the task appears live on the board within 1 second.
4. **Pipeline with independence:**
   - The team lead spawns an implementer on Claude and a reviewer on the mocked Xkodr ACP agent.
   - The implementer moves the task to review.
   - An attempt by the implementer to pass review itself is rejected.
   - The reviewer returns the task with a finding, so `reopen_count` becomes 1.
   - The task then reaches done.
5. **Delivery and wake-up:**
   - Send a message to a busy member. It is queued and delivered when the member becomes idle.
   - Block a task on the user, then answer in the inbox.
   - The blocked member is prompted automatically.
   - `delivered` and `acknowledged` are recorded.
6. **Authority:**
   - In `yolo` mode, no permission prompt reaches the inbox.
   - Then switch the factory to `guarded`:
   - A member tries `git push` without permission.
   - The ACP permission request is denied by policy, or creates an inbox ask if the rule is `ask`.
   - A `metered` model cannot be spawned without a budget.
7. **Roles:**
   - The supervisor updates `reviewer` at factory scope. It creates version 2, and the next spawn uses it.
   - Installation-scope updates by the supervisor create an approval item.
   - After approval, a new factory gets the new default, while existing factories are unchanged.
8. **Retro:** after scenarios 4 and 5, the retrospective page shows:
   - stage cycle times
   - reopen rate
   - user wait time
   - delivery latency
   - usage marked unknown where the harness did not report it
9. **UI:** dark and light mode match the token table. Light-mode text and controls pass WCAG AA. The board and inbox are usable at 390 px width. A `user.ask` produces a browser notification once permission is granted.
10. **Detection:** with Claude installed and the Xkodr test mock available, production harness detection lists Claude but never offers the mock as a real harness. `auto` selects Claude.
11. **Roles at runtime:** the supervisor creates a new `security-reviewer` role via MCP in a running factory and spawns it without a restart.
12. **Native harness continuation:** for every real harness integration, start a supervisor through Xpedtr, open the native resume link or run the supplied native resume command, and verify that the same conversation and prior context continue in the harness. ACP-only resume does not pass.

## 14. Decisions and open questions

Decided (user): product/repository name `Xpedtr` (pronounced “expediter”); repository location `~/workspace/code/xpedtr`; runs unattended forever; browser notifications only (no daemon desktop notifications); harness by detection and priority Xkodr → Codex → Claude → Cursor → Gemini → others; `yolo` default but configurable; "team lead" instead of "coordinator"; complete CLI administration; use Claude over ACP and mock Xkodr at the ACP boundary for now; Xkodr native ACP is a later integration, not an MVP blocker.

### Opening a member's session from the UI (and CLI)

`member.launch` (`xpedtr member launch <id>`, the Team tab's "Open session") resumes the member's native session where the user already works:

- **Claude:** deep link `claude://resume?session=<id>` into Claude.app.
- **Codex:** deep link `codex://threads/<id>` into Codex.app or ChatGPT.app.
- **Xkodr:** deep link `xkodr://session/<id>` using the persisted native thread ID. Activating Xkodr alone does not select a session.
- **Fallback:** an embedded terminal (xterm.js, vendored under `web/vendor/`) over a loopback websocket `/api/terminal/<factory>/<member>`. The command is derived by the daemon from the member's verified `native_resume_template`, never from the client; the socket needs the UI session cookie and a same-origin `Origin`. The command runs in the session's workspace, or for an attached session in the `--cwd` recorded at attach (Claude can only resume from the directory the session was started in).

### UI address and session

The UI is always at `http://127.0.0.1:50505/` with no token in the URL. If 50505 is taken, the daemon picks a free port, stores it in `~/.xpedtr/ui-port`, and uses that port from then on (it retries the stored port briefly on restart before moving). `xpedtr ui` prints the URL and opens it. The browser gets an HttpOnly, SameSite=Strict session cookie from `POST /api/session`, which requires `Origin` equal to the daemon's own origin and rejects cross-site `Sec-Fetch-Site`; the `Host` check blocks DNS rebinding. Any local process can still forge those headers, so this protects against web pages, not against other programs of the same user (who can read `daemon.json` anyway).
