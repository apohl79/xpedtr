# Xpedtr control plane: spec (draft v0.1)

Status: draft for review. It supersedes `.local/xkodr-factory-spec.md` and `.local/xkodr-factory-handoff.md`, which assumed an Xkodr-integrated design.
Product name: **Xpedtr** (pronounced “expediter”). The standalone project lives in `~/workspace/code/xpedtr`.

## 1. Purpose

Xpedtr is a standalone, local-first control plane. It runs agent teams across one or more repositories and can run several factories on one host.

- Use a **web control plane** to define harnesses, models, roles, and factories, and to watch and steer work.
- Agents run in their own harness CLI: Xkodr, Codex, Claude Code, Cursor, and others. Xpedtr starts and drives those agents.
- **All team management goes through MCP tools** that Xpedtr exposes to its agents. This includes spawning teammates, moving tasks, messaging, asking the user, and editing roles.
- **Xpedtr is the source of truth** for tasks, decisions, and events. Transcripts and repository ledgers are not.
- **Xpedtr does not replicate harness UIs.** The user refines new work by talking to the lead in the lead's own harness (for example the Xkodr app). The web UI only links into that session.
- **Xpedtr runs unattended forever.** Members are woken by events; there is no schedule. Pausing is a manual action.

### Design stance

Model the factory as a **pipeline with gates, not a simulated office**. Roles are stage responsibilities and protocols, not personalities. Use a human-like role only where it is the clearest owner for a gate, such as the user-facing lead.

### Non-goals (v1)

- Diff review UI, PR authoring UI, embedded browser, terminal, or dev-server preview. Harnesses and Git hosting already cover these.
- Chat UI. Conversations with agents happen in the harness.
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
| Only the lead should contact the user | `user.ask` is a permission. By default, only the lead role has it. Questions appear in the UI inbox and trigger a notification. |
| An accidental paid-provider call happened | Each factory has a spend and authority policy that Xpedtr enforces at launch and permission time, not in role text. The permission mode is configurable; see section 7. |
| Self-review missed bugs | Gate rule: the reviewer or verifier of a task must be a different member from the implementer. Xpedtr enforces this. |

## 3. Concepts and data model

One host daemon uses one SQLite database at `~/.factory/factory.db`. Every row except installation defaults is scoped by `factory_id`.

- **Installation:** host-wide defaults. Includes default roles, the default pipeline, harness definitions, model catalog, concurrency cap, permission mode, and UI preferences. The runtime ships a **baseline** (default roles and pipeline) that seeds an empty installation. After that, all of it is data that users and agents edit.
- **Harness:** a way to start an agent. On first start, and on demand, Xpedtr **detects installed harnesses** (command on `PATH`, ACP adapter present, `initialize` succeeds) and registers them. Fields:
  - `id` and `kind` (`acp` or `xkodr-app-server`)
  - `command` and `args`
  - `env_allowlist`
  - `supports`, for example `mcp_http`, `mcp_stdio`, `usage_reporting`, `resume`
  - authority flags mapped to CLI flags, such as sandbox, approval, and network
  - `priority`. Default order: Xkodr → Codex → Claude Code → Cursor → Gemini → others.

  A role's `default_harness` is `auto` unless set. `auto` resolves to the highest-priority installed harness that is healthy and has a model allowed by policy. The reviewer/verifier independence gate is about members, not harnesses; a different harness is only a preference when more than one is installed.
- **Model:** `id`, `harness_id`, provider model string, `cost_class` (`free-local`, `subscription`, `metered`), and optional effort.
- **Factory:** `id`, `name`, `color`, `repos[]` (path and default branch), worktree root, tracker config, policy, concurrency cap, and status (`active`, `paused`, `archived`). A factory may use one repository, a monorepo, or several repositories.
- **Role:** a versioned record per factory. Roles can be created, edited, and retired at any time in a running factory, through the UI or MCP; no restart or new factory is needed. Fields:
  - `id`, `name`, `version`
  - `instructions`, a short protocol in Markdown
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
- **Decision:** `question`, `answer`, `decided_by` (`user`, `lead`, or a member), scope (`task` or `factory`), and links.
- **Event:** an append-only, harness-neutral log. Fields: `ts`, `factory`, `actor`, `type`, `task`, `member`, and `data` JSON. This is the source for the UI, retrospectives, and audit.
- **Run:** one harness session lifetime for a member. Fields:
  - harness, model, `role@version`, and task
  - `started` and `ended` timestamps
  - `exit_reason`
  - `transcript_ref`, a path or session ID
  - `usage` (tokens and cost) when the harness reports it structurally; otherwise `null`, meaning unknown

## 4. Pipeline (default)

```
new → ready → plan → implement → review → verify → integrate → done
                 ↘ blocked / waiting-user (any stage) ↗        ↘ rejected
```

Board columns are grouped as **New**, **Ready**, **WIP** (`plan`, `implement`, `review`, `verify`, `integrate`), **Blocked/Waiting**, and **Done**. Repository, label, member, and stage are filters on the factory board. They are never separate boards.

### Gates (enforced by Xpedtr)

- `ready` requires acceptance criteria.
- `review` and `verify` must be done by a member other than the task's implementer.
- `review` and `verify` may pass the task forward or return it with findings. A return increments `reopen_count`.
- `integrate` requires the factory's integrate permission. Push or merge stays off unless the factory policy enables it.
- A factory can remove a stage, for example `plan` for small tasks, or add one, such as `security-review`. The default pipeline is copied from installation defaults.

### Default roles (installation defaults, copied into each new factory)

These roles reuse the default texts from the Bandloom/Xkodr discussion. Their wording focuses on responsibility and protocol, not personality.

| Role | Owns stages | Key permissions | Default model class |
|---|---|---|---|
| `lead` | intake and refinement with the user, decisions, user contact | `user.ask`, `decision.*`, `role.*`, `factory.policy.propose` | strongest |
| `team-lead` | `ready`, `plan`, assignment, unblocking | `member.spawn`/`stop`, `task.*`, `message.send` | strong |
| `implementer` | `implement` | `task.update` (own task), `message.send` | strong/fast |
| `reviewer` | `review` | `task.transition` (review), `finding.add` | different model or harness from the implementer when available |
| `verifier` | `verify` | `task.transition` (verify), `evidence.add` | fast |
| `integrator` | `integrate` | `task.transition` (integrate); push only if policy allows | fast |

A small factory can bind several stages to one role, such as `lead+team-lead`. The independence gate still applies.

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
   │ REST + SSE│ MCP server │ Supervisor │ Policy engine│
   │ (UI/CLI)  │ (agents)   │ (runs)     │ (authority)  │
   └─────┬─────┴─────┬──────┴─────┬──────┴──────┬───────┘
         └──────── SQLite (tasks, events, roles, …) ┘
                                  │ ACP / app-server JSON-RPC over stdio
                    ┌─────────────┼──────────────┐
                 codex-acp   claude-agent-acp   xkodr app-server  (cursor, gemini, … via ACP)
```

### Runtime adapters

Use **ACP first**, with Xkodr as the exception.

- Xpedtr acts as an **ACP client**. The supervisor starts the harness's ACP command once per member (for example `codex-acp`, `claude-agent-acp`, `gemini --acp`) and runs `initialize` and `session/new` with `cwd` set to the member's worktree. It then sends work through `session/prompt` and receives `session/update` streams. There is no per-turn CLI invocation and no output scraping.
- **No per-harness MCP setup.** `session/new` carries `mcpServers`. ACP requires every agent to support stdio MCP servers; HTTP is an optional capability advertised at `initialize`. Xpedtr therefore passes `xpedtr mcp-stdio --token <member-token>`, a tiny stdio bridge to the daemon, and uses the HTTP endpoint directly when `mcpCapabilities.http` is true. Nothing is written into harness config files.
- Remaining per-harness work is limited to: installing the ACP adapter, the harness's own login, and mapping the permission mode to launch flags.
- ACP `session/request_permission` goes to the **policy engine**, which returns allow, deny, or ask. **Ask** creates an inbox item. Authority is therefore enforced outside role text.
- **Xkodr** has no ACP support today (checked in `apohl79/xkodr`). Native ACP agent support is being added in Xkodr itself (`xkodr acp`) so all harnesses go through one path. Xpedtr has no Xkodr-specific adapter; until Xkodr ACP lands, Xkodr is simply not detected as an installed harness.
- MCP tools are available **only inside factory sessions** because Xpedtr injects them per session. They are not installed globally in any harness.

### Refining work with the lead (in the harness)

The lead is an ordinary harness session that the user can open in that harness's own UI.

- **Harness-owned session:** Xpedtr starts the lead through ACP. When the harness persists ACP sessions in its own store (Xkodr threads, Claude sessions), the UI shows an **"Open in <harness>"** link or the resume command, for example `xkodr resume <session-id>`. The user talks to the lead there; Xpedtr keeps driving the same session via `session/load` when the user is not active.
- **User-started lead:** the user can start a session in their harness and run `factory attach <factory> --role lead`. This registers the stdio MCP bridge with a lead token for that one session. This is the only case that touches harness MCP config.
- Concurrent turns are avoided: while a user turn is running in the lead session, Factory queues its prompts to the lead.

### Message delivery and wake-up

The supervisor owns one prompt queue per member.

- If the member is idle, a new message, assignment, or cleared block is sent as the next prompt immediately.
- If the member is busy, the item waits in the queue.
- If the member is stopped, Xpedtr starts a new run that resumes the session when the harness supports `resume`. Otherwise, it starts a fresh session with a task brief.
- Delivery is recorded when the prompt is accepted. Acknowledgement is recorded when the member calls `message.ack` or acts on the task.

### Multi-factory

- Each factory has its own worktree root, concurrency cap, policy, roles, and pipeline.
- A host-wide cap limits total running members.
- Factories cannot read each other's data through MCP because tokens are scoped by factory and member.
- `paused` stops prompting but keeps state. `archived` makes the factory read-only.
- The daemon runs as a user login service (launchd on macOS, systemd user unit on Linux), restarts on failure, and resumes members after reboot.

### Bootstrap from a running agent

Use `xpedtr factory create <name> --repo <path>... [--from-defaults]` or `POST /api/factories`. An existing agent session can bootstrap a factory by running the CLI. Xpedtr starts that factory's lead member, and the lead runs everything after that.

## 6. MCP tool surface (agents)

Calls are authenticated by a member token. Xpedtr derives the caller's factory and role and checks the role's `permissions` before each call. Xpedtr provides context; harnesses provide tools.

- `factory.context()`: factory, repositories, policy summary, caller role text, and active decisions
- `task.list(filter)`, `task.get(id)`, `task.create(...)`, `task.update(id, fields)`
- `task.claim(id)`, `task.transition(id, to, note)`, `task.block(id, on, reason)`, `task.unblock(id)`
- `finding.add(task, severity, body)` and `evidence.add(task, kind, ref, summary)`
- `member.spawn(role, model?, harness?, task?, handle?)`, `member.stop(id)`, `member.list()`
- `message.send(to, body, task?)` and `message.ack(id)`
- `decision.record(question, answer, scope)` and `decision.search(query)`
- `user.ask(summary, why, time_needed, options[])`. The UI shows these questions in the inbox. They should be short.
- `role.get(name)` and `role.update(name, patch, scope)`. An installation-scope update proposed by an agent creates an approval item.
- `retro.facts(since)`

Do not add a `status.report` tool.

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
4. A retrospective runs after a milestone or on demand. Xpedtr generates the facts page. The lead or team lead records **one** process change with an owner as a decision or role update, and the next retrospective checks it.

## 9. Web UI

The UI should be simple, colorful, and fast.

### Layout

- **Left sidebar:** a factory switcher where each factory has its color dot and status, a "new factory" action, and installation settings.
- **Factory view (default):** (one view per factory instance)
  - **Board:** grouped columns from section 4. Cards show stage chip, repository chips, assignee handle, blocked reason, and reopen count. Filters cover repository, label, member, and stage.
  - **Inbox:** "Waiting for you" items, including `user.ask`, approvals, and permission prompts. Each item shows the summary, why it matters, time needed, option buttons, and an "Open lead in <harness>" link for longer discussion. The inbox has a count badge.
  - **Notifications:** browser notification plus a **desktop notification** from the daemon (macOS Notification Center, Linux `notify-send`). Optional phone push through a pluggable notifier (for example ntfy) in M2.
  - **Team:** members, role@version, model and harness, status, current task, the last event, an "Open in <harness>" link, and stop/restart actions.
  - **Activity:** a live event stream over SSE with filters.
  - **Roles and pipeline:** an editor with version history and diffs. Saving asks for the scope, `factory` or `installation`.
  - **Policy**
  - **Retro**
- **Installation settings:** detected harnesses with priority order, "re-detect", and "test launch"; the model catalog; permission mode; default roles and pipeline; and host caps.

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
- **CLI:** `factory serve | create | list | open`.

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
  - Start `claude-agent-acp`, inject the stdio MCP bridge through `session/new`, and route one permission request.
  - Same against `xkodr acp` once available (parallel work in the Xkodr repo).
  - Exit criterion: each harness calls an Xpedtr MCP tool from a real session, and the session opens in the harness's own UI.
- **M1 MVP:**
  - daemon, SQLite, and multiple factories
  - internal tracker and default pipeline and roles
  - MCP tools from section 6
  - supervisor with queue and wake-up
  - policy engine with launch flags and permission rules
  - web UI with switcher, board, inbox, team, activity, roles editor, and dark/light mode
- **M2:**
  - retrospective page and extractors (Xkodr first)
  - harness "test launch"
  - role diff view and installation-default approvals
- **M3:** Jira tracker adapter and remote hosts, if needed.

## 13. Acceptance scenarios (M1)

Each scenario runs on this host against the real daemon, UI, and two real harnesses: **Xkodr and Claude Code**. Xpedtr must not use any metered model.

1. **Two factories:** create `alpha` with one repository and `beta` with two repositories. Switch between them in the UI. Boards, members, and roles are isolated. An `alpha` token calling `beta` data receives 403.
2. **Bootstrap:**
   - Run `factory create` from inside an Xkodr session.
   - The lead member starts on the highest-priority detected harness (Xkodr).
   - The user opens the lead session in the Xkodr app, refines a request, and the lead turns it into a task.
   - The lead calls `factory.context` and creates a task.
   - The task appears live on the board within 1 second.
3. **Pipeline with independence:**
   - The team lead spawns an implementer on Claude and a reviewer on Xkodr.
   - The implementer moves the task to review.
   - An attempt by the implementer to pass review itself is rejected.
   - The reviewer returns the task with a finding, so `reopen_count` becomes 1.
   - The task then reaches done.
4. **Delivery and wake-up:**
   - Send a message to a busy member. It is queued and delivered when the member becomes idle.
   - Block a task on the user, then answer in the inbox.
   - The blocked member is prompted automatically.
   - `delivered` and `acknowledged` are recorded.
5. **Authority:**
   - In `yolo` mode, no permission prompt reaches the inbox.
   - Then switch the factory to `guarded`:
   - A member tries `git push` without permission.
   - The ACP permission request is denied by policy, or creates an inbox ask if the rule is `ask`.
   - A `metered` model cannot be spawned without a budget.
6. **Roles:**
   - The lead updates `reviewer` at factory scope. It creates version 2, and the next spawn uses it.
   - Installation-scope updates by the lead create an approval item.
   - After approval, a new factory gets the new default, while existing factories are unchanged.
7. **Retro:** after scenarios 3 and 4, the retrospective page shows:
   - stage cycle times
   - reopen rate
   - user wait time
   - delivery latency
   - usage marked unknown where the harness did not report it
8. **UI:** dark and light mode match the token table. Light-mode text and controls pass WCAG AA. The board and inbox are usable at 390 px width. A `user.ask` produces a desktop notification.
9. **Detection:** with Codex absent and Xkodr and Claude installed, `auto` resolves to Xkodr; disabling Xkodr in settings makes new spawns use Claude.
10. **Roles at runtime:** the lead creates a new `security-reviewer` role via MCP in a running factory and spawns it without a restart.

## 14. Decisions and open questions

Decided (user): product/repository name `Xpedtr` (pronounced “expediter”); repository location `~/workspace/code/xpedtr`; runs unattended forever; desktop notifications yes; harness by detection and priority Xkodr → Codex → Claude → Cursor → Gemini → others; `yolo` default but configurable; "team lead" instead of "coordinator"; acceptance on Xkodr + Claude on this host; Xkodr gets native ACP.
