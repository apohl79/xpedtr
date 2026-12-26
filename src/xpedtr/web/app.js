"use strict";

const state = { factories: [], factory: null, tab: "Board", inbox: [], inboxFolder: "questions", tasks: [], members: [], repos: [], events: [], filters: {}, initialized: false, refreshing: false };
const tabs = ["Board", "Inbox", "Conversations", "Team", "Activity", "Roles & pipeline", "Policy", "Retro", "Configuration", "Archive"];
const $ = selector => document.querySelector(selector);
const esc = value => String(value ?? "").replace(/[&<>"']/g, char => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[char]);
const list = value => Array.isArray(value) ? value : [];
const comma = value => value.split(",").map(item => item.trim()).filter(Boolean);
let eventStream = null;
let streamFactory = null;
let streamDirty = false;

function connectEvents(factoryId) {
  if (streamFactory === factoryId) return;
  if (eventStream) eventStream.close();
  eventStream = null;
  streamFactory = factoryId;
  if (!factoryId) return;
  eventStream = new EventSource(`/api/factories/${encodeURIComponent(factoryId)}/events`);
  eventStream.addEventListener("changed", () => { streamDirty = true; poll(); });
}

async function startSession() {
  const response = await fetch("/api/session", { method: "POST" });
  if (!response.ok) throw new Error((await response.json()).error || "Could not start UI session");
}

async function api(operation, params = {}, factory = state.factory, retried = false) {
  let response;
  try {
    response = await fetch("/api/execute", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ operation, params, factory_id: factory?.id || null })
    });
  } catch {
    throw new Error("Cannot reach the Xpedtr daemon (it may be restarting). Retrying automatically.");
  }
  if (response.status === 401 && !retried) {
    // The daemon restarted and forgot this browser session; start a new one and retry once.
    await startSession();
    streamFactory = null;
    return api(operation, params, factory, true);
  }
  const result = await response.json();
  if (!response.ok) throw new Error(result.error || `Request failed (${response.status})`);
  return result;
}

function notice(error, kind = "error") {
  const element = $("#notice");
  element.textContent = error instanceof Error ? error.message : error;
  element.dataset.kind = kind;
}
const info = message => notice(message, "info");
function button(label, action, attrs = "") { return `<button type="button" class="secondary" data-action="${esc(action)}" ${attrs}>${esc(label)}</button>`; }
function select(label, key, values) {
  return `<label>${esc(label)}<select data-filter="${key}"><option value="">All</option>${values.map(value => `<option value="${esc(value)}" ${state.filters[key] === value ? "selected" : ""}>${esc(value)}</option>`).join("")}</select></label>`;
}
function openDialog(title, fields, submit, label = "Save", onSaved) {
  $("#dialog-content").innerHTML = `<h2>${esc(title)}</h2><p id="dialog-error" role="alert"></p>${fields}`;
  $("#dialog-submit").textContent = label;
  const dialog = $("#dialog");
  $("#dialog-form").onsubmit = async event => {
    if (event.submitter?.value === "cancel") return;
    event.preventDefault();
    try { const result = await submit(new FormData(event.currentTarget)); dialog.close(); await refresh(); onSaved?.(result); }
    catch (error) { $("#dialog-error").textContent = error instanceof Error ? error.message : String(error); }
  };
  dialog.showModal();
}
const field = (label, name, value = "", type = "text", required = false) => `<label>${esc(label)}<input name="${esc(name)}" type="${type}" value="${esc(value)}" ${required ? "required" : ""}></label>`;
function checks(legend, name, options, selected) {
  const known = new Set(options.map(([value]) => value));
  const all = [...options, ...selected.filter(value => !known.has(value)).map(value => [value, value])];
  return `<fieldset class="checks"><legend>${esc(legend)}</legend>${all.map(([value, label]) => `<label class="check"><input type="checkbox" name="${esc(name)}" value="${esc(value)}" ${selected.includes(value) ? "checked" : ""}>${esc(label)}</label>`).join("")}</fieldset>`;
}
function stageRow(stage = { name: "", gates: {} }) {
  const gates = stage.gates || {};
  const gate = (key, label) => `<label class="check"><input type="checkbox" data-gate="${key}" ${gates[key] ? "checked" : ""}>${label}</label>`;
  return `<div class="stage-row"><input class="stage-name" placeholder="Stage name" value="${esc(stage.name)}" required>${gate("requires_acceptance", "Needs acceptance criteria")}${gate("independent_member", "Different member than implementer")}<select data-gate="requires_permission"><option value="">Anyone may move it in</option><option value="integrate" ${gates.requires_permission === "integrate" ? "selected" : ""}>Needs integrate permission</option></select><span class="actions">${button("↑", "stage-up")}${button("↓", "stage-down")}${button("Remove", "stage-remove")}</span></div>`;
}
const stageEditor = stages => `<div id="stage-rows">${stages.map(stageRow).join("")}</div>${button("Add stage", "stage-add")}`;
function readStages() {
  return [...document.querySelectorAll("#stage-rows .stage-row")].map(row => {
    const gates = {};
    row.querySelectorAll("input[data-gate]").forEach(box => { if (box.checked) gates[box.dataset.gate] = true; });
    const permission = row.querySelector("select[data-gate]").value;
    if (permission) gates.requires_permission = permission;
    return { name: row.querySelector(".stage-name").value.trim(), gates };
  });
}
const folderField = (label, name, value = "", required = false) => `<div class="field"><span>${esc(label)}</span><div class="folder"><input name="${esc(name)}" value="${esc(value)}" readonly ${required ? "required" : ""} placeholder="No folder chosen">${button("Choose folder…", "browse-folder", `data-name="${esc(name)}"`)}${required ? "" : button("Clear", "folder-clear", `data-name="${esc(name)}"`)}</div><div class="folder-browser" data-for="${esc(name)}" hidden></div></div>`;
const numberSelect = (label, name, value, max) => `<label>${esc(label)}<select name="${esc(name)}">${Array.from({ length: max }, (_, index) => index + 1).map(n => `<option ${Number(value) === n ? "selected" : ""}>${n}</option>`).join("")}</select></label>`;
async function showFolders(name, path) {
  const box = document.querySelector(`.folder-browser[data-for="${name}"]`);
  const result = await api("fs.browse", { path }, null);
  state.browse = { name, result };
  box.hidden = false;
  box.innerHTML = `<div class="folder-path mono">${esc(result.path)}</div><div class="actions">${result.parent ? button("↑ Up", "folder-go", `data-path="${esc(result.parent)}" data-name="${esc(name)}"`) : ""}${button("Home", "folder-go", `data-path="${esc(result.home)}" data-name="${esc(name)}"`)}${button(result.git ? "Use this repository" : "Use this folder", "folder-use", `data-name="${esc(name)}"`)}</div><div class="folder-list">${result.dirs.map(dir => `<button type="button" class="folder-item" data-action="folder-go" data-path="${esc(dir.path)}" data-name="${esc(name)}"><span>📁 ${esc(dir.name)}</span>${dir.git ? `<span class="chip ok">git</span>` : ""}</button>`).join("") || `<p class="muted">No sub-folders.</p>`}</div>`;
}
const textField = (label, name, value = "") => `<label>${esc(label)}<textarea name="${esc(name)}">${esc(value)}</textarea></label>`;

async function refresh(keepInfo = false) {
  if (!keepInfo || $("#notice").dataset.kind !== "info") notice("");
  const selected = state.factory?.id || (!state.initialized ? (await api("status", {}, null)).selected_factory?.id : null);
  state.factories = await api("factory.list", {}, null);
  state.factory = state.factories.find(factory => factory.id === selected) || state.factories.find(factory => factory.status !== "archived") || state.factories[0] || null;
  const live = state.factory && state.factory.status !== "archived";
  connectEvents(live ? state.factory.id : null);
  if (live) {
    const previous = new Set(state.inbox.map(item => item.id));
    [state.tasks, state.inbox, state.members, state.repos, state.events] = await Promise.all(
      ["task.list", "inbox.list", "member.list", "repo.list", "events"].map(operation => api(operation, operation === "task.list" ? { view: "board" } : {}))
    );
    if (state.initialized && "Notification" in window && Notification.permission === "granted") {
      for (const item of state.inbox.filter(item => !previous.has(item.id) && !isNotice(item))) new Notification(item.summary, { body: item.why });
    }
  } else {
    Object.assign(state, { tasks: [], inbox: [], members: [], repos: [], events: [] });
  }
  renderShell();
  await renderView();
  state.initialized = true;
}

async function poll() {
  if (state.refreshing || document.querySelector("dialog[open]") || (!["conversation-picker", "conversation-body"].includes(document.activeElement.id) && ["INPUT", "SELECT", "TEXTAREA"].includes(document.activeElement.tagName))) return;
  state.refreshing = true;
  try {
    const old = JSON.stringify([state.factories, state.tasks, state.inbox, state.members, state.repos, state.events]);
    const factories = await api("factory.list", {}, null);
    const factory = factories.find(item => item.id === state.factory?.id);
    if (!factory || factory.status === "archived") { if (JSON.stringify(factories) !== JSON.stringify(state.factories)) await refresh(); return; }
    const [tasks, inbox, members, repos, events] = await Promise.all(
      ["task.list", "inbox.list", "member.list", "repo.list", "events"].map(operation => api(operation, operation === "task.list" ? { view: "board" } : {}, factory))
    );
    if (streamDirty || JSON.stringify([factories, tasks, inbox, members, repos, events]) !== old) {
      streamDirty = false;
      await refresh(true);
    } else if (state.tab === "Conversations") {
      await renderConversations();
    }
  } catch (error) { notice(error); }
  finally { state.refreshing = false; }
}

function renderShell() {
  $("#factories").innerHTML = state.factories.map(factory => `<button class="factory ${factory.id === state.factory?.id && state.tab !== "Installation" ? "active" : ""}" data-factory="${esc(factory.id)}"><span class="dot" style="background:${esc(factory.color)}"></span><span>${esc(factory.name)}</span><small>${esc(factory.status)}</small></button>`).join("");
  $("#factory-name").textContent = state.tab === "Installation" ? "Installation" : state.factory?.name || "Your factories";
  $(".eyebrow").textContent = state.tab === "Installation" || !state.factory ? "WORKSPACE" : "FACTORIES / WORKSPACE";
  $("#installation").classList.toggle("active", state.tab === "Installation");
  const bootstrap = state.factory?.bootstrap;
  $("#factory-actions").innerHTML = state.factory && state.factory.status !== "archived" && state.tab !== "Installation" ? (bootstrap && ["pending", "failed_prelaunch", "failed_ambiguous", "failed_resumable"].includes(bootstrap.status) ? `<span class="muted">Supervisor ${bootstrap.status === "failed_resumable" ? "session interrupted" : esc(bootstrap.status)}: ${esc(bootstrap.reason)}</span>${state.factory.status === "active" && bootstrap.status !== "failed_ambiguous" ? button(bootstrap.status === "failed_resumable" ? "Resume supervisor" : "Retry supervisor", "retry-bootstrap") : ""}` : "") + (state.factory.bootstrap ? button("Restart supervisor", "restart-supervisor") : "") + button(state.factory.status === "paused" ? "Resume" : "Pause", "pause") : "";
  const tabMarkup = state.tab === "Installation" || !state.factory || state.factory.status === "archived" ? "" : tabs.map(tab => `<button class="${state.tab === tab ? "active" : ""}" aria-current="${state.tab === tab ? "page" : "false"}" data-tab="${esc(tab)}">${esc(tab)}${tab === "Inbox" && state.inbox.some(item => !isNotice(item)) ? `<span class="badge">${state.inbox.filter(item => !isNotice(item)).length}</span>` : ""}</button>`).join("");
  if ($("#tabs").innerHTML !== tabMarkup) $("#tabs").innerHTML = tabMarkup;
}

const columnIcons = { "Backlog": "≡", "New": "✦", "Ready": "◎", "WIP": "◐", "Blocked": "⏸", "Done": "✔" };
function taskColumn(task) {
  if (task.state === "backlog") return "Backlog";
  if (["blocked", "waiting_user"].includes(task.state)) return "Blocked";
  if (task.state === "done") return "Done";
  if (task.state === "new") return "New";
  if (task.state === "ready") return "Ready";
  return "WIP";
}
function board() {
  const repos = Object.fromEntries(state.repos.map(repo => [repo.id, repo.path.split("/").filter(Boolean).pop() || repo.path]));
  const members = Object.fromEntries(state.members.map(member => [member.id, member.handle]));
  const labels = [...new Set(state.tasks.flatMap(task => list(task.labels)))].sort();
  const stages = [...new Set(state.tasks.map(task => task.stage))].sort();
  const filtered = state.tasks.filter(task =>
    (!state.filters.repo || task.repo_ids.includes(state.filters.repo)) &&
    (!state.filters.label || task.labels.includes(state.filters.label)) &&
    (!state.filters.member || task.assignee_id === state.filters.member) &&
    (!state.filters.stage || task.stage === state.filters.stage));
  const repoOptions = state.repos.map(repo => `<option value="${esc(repo.id)}" ${state.filters.repo === repo.id ? "selected" : ""}>${esc(repos[repo.id])}</option>`).join("");
  const memberOptions = state.members.map(member => `<option value="${esc(member.id)}" ${state.filters.member === member.id ? "selected" : ""}>${esc(member.handle)}</option>`).join("");
  const filters = `<label>Repository<select data-filter="repo"><option value="">All</option>${repoOptions}</select></label>${select("Label", "label", labels)}<label>Member<select data-filter="member"><option value="">All</option>${memberOptions}</select></label>${select("Stage", "stage", stages)}`;
  const activityOutline = '<svg class="activity-outline" aria-hidden="true" focusable="false"><rect width="100%" height="100%" rx="7" /></svg>';
  const columns = Object.keys(columnIcons).map(column => {
    const tasks = filtered.filter(task => taskColumn(task) === column);
    return `<section class="column" data-col="${esc(column)}"><div class="column-head" data-icon="${columnIcons[column]}">${esc(column)} <span>${tasks.length}</span></div>${tasks.map(task => `<article class="card task-tile">${task.state === "in_progress" ? activityOutline : ""}<h3><button type="button" class="task-open" aria-haspopup="dialog" data-action="task-detail" data-id="${esc(task.id)}">${esc(task.title)}</button></h3><div class="mono muted">${esc(task.id)}</div><div class="chips"><span class="chip stage">${esc(task.stage)}</span>${task.repo_ids.map(id => `<span class="chip">${esc(repos[id] || id)}</span>`).join("")}${task.assignee_id ? `<span class="chip">@${esc(members[task.assignee_id] || task.assignee_id)}</span>` : ""}${task.reopen_count ? `<span class="chip">Reopened ${task.reopen_count}</span>` : ""}</div>${task.blocked_reason ? `<p class="note bad"><span>${esc(task.blocked_reason)}</span></p>` : ""}</article>`).join("")}</section>`;
  }).join("");
  return `<div class="row board-heading"><h2>Task board <small>${filtered.length === state.tasks.length ? state.tasks.length : `${filtered.length} of ${state.tasks.length}`} ${state.tasks.length === 1 ? "task" : "tasks"}</small></h2><div class="actions"><button class="secondary" data-tab="Archive">View archive</button><button data-action="new-task">＋ New task</button></div></div><div class="toolbar">${filters}</div><div class="board">${columns}</div>`;
}
async function taskArchive() {
  const tasks = await api("task.list", { view: "archive" });
  const header = `<div class="row board-heading"><h2>Archived tasks <small>${tasks.length}</small></h2><button class="secondary" data-tab="Board">Back to board</button></div>`;
  if (!tasks.length) return header + `<p class="empty">No archived tasks yet.</p>`;
  return header + `<div class="toolbar"><label>Search archived tasks<input id="archive-search" type="search" placeholder="Title or task ID" value="${esc(state.archiveSearch)}"></label></div><div id="archive-list">${tasks.map(task => `<button class="archive-entry" data-action="task-detail" data-id="${esc(task.id)}" aria-haspopup="dialog"><strong>${esc(task.title)}</strong><small class="mono muted">${esc(task.id)}</small></button>`).join("")}</div><p id="archive-empty" class="empty" hidden>No matching tasks.</p>`;
}
function filterArchive() {
  const entries = document.querySelectorAll(".archive-entry");
  const query = (state.archiveSearch || "").trim().toLowerCase();
  let matches = 0;
  for (const entry of entries) {
    entry.hidden = !entry.textContent.toLowerCase().includes(query);
    if (!entry.hidden) matches++;
  }
  if ($("#archive-empty")) $("#archive-empty").hidden = matches > 0;
}
async function openTask(id) {
  const dialog = $("#task-detail");
  const content = $("#task-detail-body");
  const request = ++openTaskRequest;
  content.textContent = "Loading task…";
  dialog.showModal();
  try {
    const task = await api("task.show", { id });
    if (!dialog.open || request !== openTaskRequest) return;
    const section = (title, html) => html ? `<section><h3>${esc(title)}</h3>${html}</section>` : "";
    const items = values => values.length ? `<ul>${values.map(v => `<li>${esc(v)}</li>`).join("")}</ul>` : "";
    const owner = state.members.find(m => m.id === task.assignee_id)?.handle || task.assignee_id;
    const repos = task.repo_ids.map(id => state.repos.find(r => r.id === id)?.path || id);
    content.innerHTML = `<div class="mono muted">${esc(task.id)}</div><h2>${esc(task.title)}</h2>
      <div class="chips">${[task.stage, task.state.replaceAll("_", " "), owner ? "@" + owner : "Unassigned", ...(task.reopen_count ? [`Reopened ${task.reopen_count}`] : []), ...task.labels].map(v => `<span class="chip">${esc(v)}</span>`).join("")}</div>`
      + (["done", "rejected"].includes(task.state) ? "" : `<div class="task-disposition">${button(task.state === "backlog" ? "Return to intake…" : "Defer to backlog…", task.state === "backlog" ? "task-resume" : "task-defer", `data-id="${esc(id)}"`)}</div>`)
      + section("Blocked on " + task.blocked_on, task.blocked_reason && `<p class="note bad">${esc(task.blocked_reason)}</p>`)
      + (task.blocker_plan ? section("Follow-up", items([
          task.blocker_plan.owner && `Owner: ${state.members.find(m => m.id === task.blocker_plan.owner)?.handle || task.blocker_plan.owner}`,
          task.blocker_plan.wake_task && `Waiting for task: ${task.blocker_plan.wake_task}`,
          task.blocker_plan.follow_up_at && `Check again: ${new Date(task.blocker_plan.follow_up_at).toLocaleString()}`
        ].filter(Boolean))) : "")
      + (task.delivery_status === "pending" ? section("Delivery", "Waiting for the supervisor to send you the result.") : "")
      + section("Delivered to you", task.completion_message && `<p>${esc(task.completion_message.body)}</p>`)
      + section("Description", task.body && `<p>${esc(task.body)}</p>`)
      + section("Acceptance criteria", items(task.acceptance_criteria))
      + section("Repositories", items(repos)) + section("Parent task", task.parent_id && esc(task.parent_id))
      + section("Depends on", items(task.depends_on))
      + section("Findings", items(task.findings.map(f => `${f.severity} · ${f.id}\n${f.body}`)))
      + section("Evidence", items(task.evidence.map(e => [e.id, e.summary, e.ref].filter(Boolean).join("\n"))));
  } catch (error) {
    if (request === openTaskRequest) content.textContent = error.message;
  }
}
let openTaskRequest = 0;
const viewMarks = {
  conversations: "M3 4h16v11H8l-5 4z M11 18h6l4 3V9",
  inbox: "M3 13l3-8h12l3 8v6H3z M3 13h5l2 3h4l2-3h5",
  team: "M4 20v-2a5 5 0 0 1 10 0v2 M13 5a4 4 0 0 1 0 8 M17 15a4 4 0 0 1 4 4 M12 8a3 3 0 1 1-6 0 3 3 0 0 1 6 0",
  activity: "M2 12h5l3-8 4 16 3-8h5", roles: "M4 4h6v6H4z M14 14h6v6h-6z M7 10v7h7",
  settings: "M3 7h6m4 0h8M3 17h10m4 0h4 M9 4v6m4 4v6", retro: "M4 3v17h17 M8 16v-5m5 5V6m5 10v-8",
  repo: "M3 6h7l2 2h9v11H3z", harness: "M4 4h16v16H4z M7 9l3 3-3 3m6 0h4"
};
function mark(name) {
  return `<span class="view-mark" aria-hidden="true"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"><path d="${viewMarks[name]}"></path></svg></span>`;
}
function heading(icon, title, action = "", count = null) {
  return `<header class="view-head"><div>${mark(icon)}<h2>${esc(title)}</h2>${count === null ? "" : `<small class="badge">${count}</small>`}</div>${action}</header>`;
}
function facts(entries) {
  return `<dl class="facts">${entries.map(([key, value]) => `<div><dt>${esc(key)}</dt><dd>${esc(value ?? "Not set")}</dd></div>`).join("")}</dl>`;
}
function rawDetails(label, value, key = label) {
  return `<details class="payload" data-detail="${esc(key)}"><summary>${esc(label)}</summary><pre>${esc(JSON.stringify(value, null, 2))}</pre></details>`;
}
function pipelineStrip(names) {
  return `<ol class="pipeline-strip">${names.map((name, i) => `<li><small>${String(i + 1).padStart(2, "0")}</small>${esc(name)}</li>`).join("")}</ol>`;
}
function questionText(item, field) {
  return item.markdown?.[field] ?? esc(item[field]);
}
// A notice reports a decision the factory already acts on. It waits for nobody; a reply overrides it.
function isNotice(item) {
  return item.kind === "user.ask" && !!item.details?.notice;
}
function inbox() {
  const kinds = { "user.ask": "Question", approval: "Approval request", permission: "Permission request" };
  const questions = state.inbox.filter(item => item.kind !== "operator.alert" && !isNotice(item));
  const notices = state.inbox.filter(isNotice);
  const acknowledgments = state.inbox.filter(item => item.kind === "operator.alert");
  const items = state.inboxFolder === "acknowledgments" ? acknowledgments : state.inboxFolder === "notices" ? notices : questions;
  const folders = `<nav class="inbox-folders" aria-label="Inbox folders">
    <button type="button" class="${state.inboxFolder === "questions" ? "active" : ""}" aria-current="${state.inboxFolder === "questions" ? "page" : "false"}" data-inbox-folder="questions">Questions<span class="badge">${questions.length}</span></button>
    <button type="button" class="${state.inboxFolder === "notices" ? "active" : ""}" aria-current="${state.inboxFolder === "notices" ? "page" : "false"}" data-inbox-folder="notices">Notices<span class="badge">${notices.length}</span></button>
    <button type="button" class="${state.inboxFolder === "acknowledgments" ? "active" : ""}" aria-current="${state.inboxFolder === "acknowledgments" ? "page" : "false"}" data-inbox-folder="acknowledgments">Acknowledgments<span class="badge">${acknowledgments.length}</span></button>
  </nav>`;
  const rows = items.map(item => {
    const why = (item.why || "").trim();
    const alert = item.kind === "operator.alert";
    return `<article class="card inbox-item">
      <div class="inbox-message"><small>${esc(alert ? "Factory health" : isNotice(item) ? (item.details.default ? `Notice · proceeding with: ${item.details.default}` : "Notice · work continues") : item.is_message ? "Message" : item.details?.needs ? `Question · work waits (${item.details.needs})` : kinds[item.kind] || item.kind)}</small><h3 class="question-text">${questionText(item, "summary")}</h3>
        ${why && why !== item.summary.trim() ? `<div class="question-text">${questionText(item, "why")}</div>` : ""}
        ${alert && item.details?.investigation ? (item.details.advice ? `<details data-detail="investigation:${esc(item.id)}"><summary>Investigation · ${esc(item.details.investigation)}</summary><div class="question-text investigation-report">${item.markdown?.advice ?? esc(item.details.advice)}</div></details>` : `<p class="muted">Investigation · ${esc(item.details.investigation)}</p>`) : ""}
        ${alert && item.details?.release ? `<p>Release · ${esc(item.details.release.status)}${item.details.release.reason ? `: ${esc(item.details.release.reason)}` : ""}</p>` : ""}
        ${item.time_needed ? `<p class="muted">Time needed: ${esc(item.time_needed)}</p>` : ""}
      </div>
      <div class="actions">${isNotice(item) ? button("Acknowledge", "ack-health", `data-id="${esc(item.id)}"`) + button("Override…", "reply", `data-id="${esc(item.id)}"`) : button(alert ? "Acknowledge" : "Reply…", alert ? "ack-health" : "reply", `data-id="${esc(item.id)}"`)}</div>
    </article>`;
  });
  return `${heading("inbox", state.inboxFolder === "acknowledgments" ? "Acknowledgments" : state.inboxFolder === "notices" ? "Decided without you" : "Waiting for you", "Notification" in window && Notification.permission === "default" ? button("Enable notifications", "notifications") : "", items.length)}${folders}<div class="queue">${rows.join("") || `<p class="empty">${state.inboxFolder === "acknowledgments" ? "No acknowledgments waiting." : state.inboxFolder === "notices" ? "No notices." : "Your inbox is clear."}</p>`}</div>`;
}
const conversation = { factory: null, id: null, threads: [], pages: [], next: null, request: 0, drafts: new Map(), sending: new Set() };
async function selectConversation(id) {
  conversation.id = id;
  conversation.pages = [];
  await renderConversations();
}
function conversationEntry(entry, previous) {
  const kind = { question: entry.status === "withdrawn" ? "Question withdrawn" : "Question", answer: "Reply", transcript: "Session transcript" }[entry.kind];
  const context = entry.kind === "answer" ? `<blockquote><small>In reply to</small>${esc(entry.reply_to || entry.inbox_id)}</blockquote>` : "";
  const open = entry.inbox_id && state.inbox.some(item => item.id === entry.inbox_id);
  const date = new Date(entry.ts);
  const valid = Number.isFinite(date.valueOf());
  const day = valid && (!previous || new Date(previous.ts).toDateString() !== date.toDateString()) ? `<li class="conversation-day">${esc(date.toLocaleDateString(undefined, { dateStyle: "medium" }))}</li>` : "";
  const timeTitle = entry.kind === "transcript" ? `Captured ${entry.ts}. Native messages may arrive on session replay.` : entry.ts;
  const stamp = valid ? date.toLocaleTimeString(undefined, { hour: "numeric", minute: "2-digit" }) : entry.ts;
  return `${day}<li class="conversation-entry${entry.right ? " conversation-right" : ""}"><header><strong>${esc(entry.speaker)}</strong>${kind ? `<small class="conversation-kind">${kind}</small>` : ""}</header>${context}<p>${esc(entry.body)}</p><footer>${open && entry.kind !== "answer" ? button("Reply…", "reply", `data-id="${esc(entry.inbox_id)}"`) : ""}<time datetime="${esc(entry.ts)}" title="${esc(timeTitle)}">${esc(stamp)}</time></footer></li>`;
}
async function renderConversations() {
  const factory = state.factory;
  const request = ++conversation.request;
  const current = () => request === conversation.request && state.tab === "Conversations" && state.factory?.id === factory.id && state.factory.status !== "archived";
  const view = `${factory.id}/Conversations`;
  const content = $("#content");
  if (conversation.factory !== factory.id) Object.assign(conversation, { factory: factory.id, id: null, pages: [] });
  if (content.dataset.view !== view) {
    content.dataset.view = view;
    content.innerHTML = `${heading("conversations", "Conversations")}<p class="muted">Loading conversations…</p>`;
    delete content.dataset.page;
  }
  const { threads } = await api("conversation.list", {}, factory);
  if (!current()) return;
  const selected = threads.find(thread => thread.id === conversation.id) || threads.find(thread => thread.can_compose) || threads[0];
  if (selected?.id !== conversation.id) conversation.pages = [];
  const before = conversation.pages.at(-1);
  const page = selected ? await api("conversation.list", { thread_id: selected.id, before }, factory) : { entries: [], next_before: null };
  if (!current()) return;
  Object.assign(conversation, { id: selected?.id, threads, next: page.next_before });
  const groups = [["direct", "Direct messages"], ["peer", "Agent chats"]].map(([key, title]) => [title, threads.filter(thread => thread.kind === key)]).filter(([, items]) => items.length);
  const picker = `<label class="conversation-picker">Conversation<select id="conversation-picker">${groups.map(([title, items]) => `<optgroup label="${title}">${items.map(t => `<option value="${esc(t.id)}" ${t.id === selected.id ? "selected" : ""}>${esc(t.title)} (${esc(t.count)})</option>`).join("")}</optgroup>`).join("")}</select></label>`;
  const sidebar = `<aside class="conversation-directory" aria-label="Conversation directory">${groups.map(([title, items]) => `<h3>${title}</h3>${items.map(t => `<button type="button" data-action="conversation-thread" data-id="${esc(t.id)}" aria-current="${t.id === selected.id}"><span>${esc(t.title)}</span><small>${esc(t.count)}</small></button>`).join("")}`).join("")}</aside>`;
  const peer = selected?.kind === "peer";
  const actions = selected?.native_member_id ? button("Open session", "launch-member", `data-id="${esc(selected.native_member_id)}"`) : "";
  const draftKey = JSON.stringify([factory.id, selected?.id]);
  const sending = conversation.sending.has(draftKey);
  const placeholder = `Message ${selected?.title}…`;
  const composer = selected?.kind === "direct" && selected.can_compose ? `<form class="conversation-composer" data-factory-id="${esc(factory.id)}" data-thread-id="${esc(selected.id)}" data-key="${esc(draftKey)}"><textarea id="conversation-body" aria-label="${esc(placeholder)}" placeholder="${esc(placeholder)}" rows="1" required ${sending ? "readonly" : ""}></textarea><button type="submit" ${sending ? "disabled" : ""}>${sending ? "Sending…" : "Send"}</button></form>` : "";
  const paging = page.next_before || before ? `<div class="conversation-pages">${page.next_before ? button("← Older", "conversation-older") : ""}${before ? button("Newer →", "conversation-newer") : ""}</div>` : "";
  const panel = selected ? `${picker}<div class="conversation-layout">${sidebar}<section class="conversation-thread" aria-label="Selected conversation"><header class="conversation-header"><div><small>${peer ? "Agent chat" : "Direct message"}</small><h3>${esc(selected.title)}</h3></div>${actions}</header>${paging}<div class="conversation-scroll" tabindex="0" aria-label="Message history">${page.entries.length ? `<ol>${page.entries.map((entry, i) => conversationEntry(entry, page.entries[i - 1])).join("")}</ol>` : `<p class="empty">No messages yet.</p>`}</div>${composer}</section></div>` : `<p class="empty">No conversations yet.</p>`;
  const html = heading("conversations", "Conversations") + panel;
  if (conversation.html === html && content.querySelector(".conversation-layout, .empty")) return;
  const history = content.querySelector(".conversation-scroll");
  const scroll = history?.scrollTop || 0;
  const bottom = !history || history.scrollHeight - scroll - history.clientHeight < 4;
  const pageKey = JSON.stringify([selected?.id, before]);
  const samePage = content.dataset.page === pageKey;
  const focus = content.contains(document.activeElement) ? document.activeElement : null;
  const oldForm = content.querySelector(".conversation-composer");
  const template = document.createElement("template");
  template.innerHTML = html;
  const newForm = template.content.querySelector(".conversation-composer");
  // Keep the live composer node so a refresh never resets its focus, size or caret.
  const kept = oldForm && newForm && oldForm.dataset.key === draftKey && !sending && !oldForm.querySelector("textarea").readOnly;
  if (kept) {
    for (let o = oldForm, n = newForm; o !== content; o = o.parentNode, n = n.parentNode) {
      const siblings = [...n.parentNode.childNodes], at = siblings.indexOf(n);
      while (o.previousSibling) o.previousSibling.remove();
      while (o.nextSibling) o.nextSibling.remove();
      o.before(...siblings.slice(0, at));
      o.after(...siblings.slice(at + 1));
    }
  } else content.innerHTML = html;
  content.dataset.page = pageKey;
  conversation.html = html;
  const input = $("#conversation-body");
  if (input && !kept) input.value = conversation.drafts.get(draftKey) || "";
  const lost = focus && !focus.isConnected;
  if (lost && focus.id) {
    document.getElementById(focus.id)?.focus({ preventScroll: true });
    if (samePage && input && focus.id === input.id) input.setSelectionRange(focus.selectionStart, focus.selectionEnd);
  }
  else if (lost && focus.dataset.action) [...content.querySelectorAll("button")].find(el => el.dataset.action === focus.dataset.action && el.dataset.id === focus.dataset.id)?.focus({ preventScroll: true });
  const updated = content.querySelector(".conversation-scroll");
  if (updated) updated.scrollTop = samePage && !bottom ? scroll : updated.scrollHeight;
}
function team() {
  const coordinators = [], workers = [], investigators = [], history = [];
  const tasks = new Map(state.tasks.map(task => [task.id, task]));
  for (const member of state.members) {
    const past = ["stopped", "failed"].includes(member.status);
    const coordinator = ["supervisor", "team-lead"].includes(member.role_name);
    const taskId = member.current_task_id || member.assignment_task_id;
    const task = tasks.get(taskId);
    const title = task?.title || (taskId === member.assignment_task_id && member.assignment_title) || taskId;
    const waiting = task?.assignee_id === member.id && ["blocked", "waiting_user"].includes(task.state);
    const status = { idle: "Idle", busy: "Busy", starting: "Starting", blocked: "Waiting", stopped: "Stopped", failed: "Failed" }[member.status] || member.status;
    const role = member.role_name ? [member.role_name, member.role_version].filter(Boolean).join("@") : "Unknown role";
    const target = `data-id="${esc(member.id)}"`;
    const controls = member.native_session_ref ? button("Open session", "launch-member", target) + button("Terminal", "terminal-member", target) + button("Resume command", "open-member", target) : "";
    const last = state.events.find(event => event.member_id === member.id);
    const card = `<article class="card"><div class="row"><h3>@${esc(member.handle)}</h3><span class="chip status ${esc(member.status)}">${esc(status)}</span></div>
      ${taskId ? `<div class="roster-task"><small>Session task${waiting ? (task.state === "waiting_user" ? " · Waiting for user" : " · Blocked") : ""}</small><button type="button" class="roster-task-link" aria-haspopup="dialog" data-action="task-detail" data-id="${esc(taskId)}">${esc(title)}</button></div>` : (!coordinator && member.role_name !== "investigator" ? `<p class="muted">No assigned task</p>` : "")}
      ${facts([["Role", role], ["Harness", member.harness_id || "Not assigned"], ["Model", member.model_id || "Harness default"], ["Last event", last?.type || "None"]])}
      ${controls || !past ? `<div class="actions">${controls}${past ? "" : button("Stop", "stop-member", target)}</div>` : ""}</article>`;
    (past ? history : coordinator ? coordinators : member.role_name === "investigator" ? investigators : workers).push(card);
  }
  const grid = (cards, empty) => `<div class="catalog roster">${cards.join("") || `<p class="empty">${empty}</p>`}</div>`;
  return heading("team", "Coordinators", "", coordinators.length) + grid(coordinators, "No active coordinators.")
    + heading("roles", "Task workers", "", workers.length) + grid(workers, "No active task workers.")
    + (investigators.length ? heading("team", "Incident investigator", "", investigators.length) + grid(investigators, "") : "")
    + (history.length ? `<details class="roster-history" data-detail="session-history"><summary>Past sessions <small class="badge">${history.length}</small></summary>${grid(history, "")}</details>` : "");
}
function activity() {
  const types = [...new Set(state.events.map(event => event.type))].sort();
  return `${heading("activity", "Activity log", select("Event type", "event", types))}<div class="timeline">${state.events.filter(event => !state.filters.event || state.filters.event === event.type).map(event => `<article class="card"><div class="row"><strong>${esc(event.type)}</strong><small>${esc(event.ts)}</small></div><p class="muted">${esc(event.actor)}${event.task_id ? ` · ${esc(event.task_id)}` : ""}${event.member_id ? ` · ${esc(event.member_id)}` : ""}</p>${rawDetails("Event data", event.data, event.id)}</article>`).join("") || `<p class="empty">No activity yet.</p>`}</div>`;
}
function harnessModelPickers(role, harnesses, models, prefix = "") {
  const harness = role.selected_harness || "";
  const harnessOptions = `<option value="">default${state.defaultHarness ? ` (${esc(state.defaultHarness)})` : " (auto)"}</option>` + harnesses.filter(item => item.installed).map(item => `<option value="${esc(item.id)}" ${harness === item.id ? "selected" : ""}>${esc(item.id)}</option>`).join("");
  const modelOptions = `<option value="">harness default model</option>` + harnesses.filter(item => item.installed && (!harness || item.id === harness)).map(item => {
    const own = models.filter(model => model.harness_id === item.id);
    return own.length ? `<optgroup label="${esc(item.id)}">${own.map(model => `<option value="${esc(model.id)}" ${role.selected_model === model.id ? "selected" : ""}>${esc(model.provider ? `${model.provider}/${model.provider_model}` : model.provider_model)}</option>`).join("")}</optgroup>` : "";
  }).join("");
  const selected = models.find(model => model.id === role.selected_model);
  const levels = selected ? selected.efforts : [...new Set(models.filter(model => !harness || model.harness_id === harness).flatMap(model => model.efforts))];
  const effortOptions = `<option value="">harness default effort</option>` + levels.map(level => `<option value="${esc(level)}" ${role.selected_effort === level ? "selected" : ""}>${esc(level)}</option>`).join("");
  return `<label class="picker">Harness<select name="${prefix}harness" data-role-harness>${harnessOptions}</select></label><label class="picker">Model<select name="${prefix}model">${modelOptions}</select></label><label class="picker">Effort<select name="${prefix}effort" ${levels.length ? "" : "disabled"}>${effortOptions}</select></label>`;
}
async function roles() {
  const [roles, pipeline, harnesses, models, defaultHarness, settings] = await Promise.all([api("role.list"), api("pipeline.show"), api("harness.list", {}, null), api("model.list", {}, null), api("harness.default", {}, null), api("installation.show", {}, null)]);
  state.defaultHarness = defaultHarness.default_harness;
  const investigator = settings.investigator;
  const rows = roles.map(role => {
    const name = esc(role.name);
    const model = models.find(item => item.id === role.selected_model);
    // The investigator serves every factory: its harness, model and effort are installation settings, not role choices.
    const installed = role.name === "investigator";
    const configuration = installed
      ? (investigator.enabled ? [investigator.harness, investigator.model || "No model selected", investigator.effort].join(" · ") : "Off")
      : [role.selected_harness || defaultHarness.default_harness || "Auto", model?.provider_model || role.selected_model || "Harness default", role.selected_effort].filter(Boolean).join(" · ");
    const description = role.instructions.split("\n").filter(line => line.startsWith("You are")).pop() || role.instructions.split("\n")[0];
    return `<details class="role-entry" data-detail="role:${name}">
      <summary><span class="role-name"><strong>${name}</strong><small>v${esc(role.version)}</small></span><span class="role-config">${esc(configuration)}</span></summary>
      <div class="role-body"><p>${esc(description)}</p>
        <details class="instructions" data-detail="instructions:${name}"><summary>Full instructions</summary><div>${esc(role.instructions)}</div></details>
        ${installed ? `<p class="muted">The investigator serves every factory. Its harness, model and effort are installation settings.</p>${facts([["Harness", investigator.harness], ["Model and effort", investigator.model ? `${investigator.model} · ${investigator.effort}` : "No model selected"]])}` : `<form class="role-pickers" data-role-form="${name}">${harnessModelPickers(role, harnesses, models)}</form>`}
        <div class="actions">${button("History", "role-history", `data-name="${name}" data-scope="factory"`)}${installed ? button("Configure investigator", "edit-investigator") : button("Edit", "edit-role", `data-name="${name}"`)}</div>
      </div></details>`;
  });
  return `${heading("roles", "Pipeline", button("Edit pipeline", "edit-pipeline"))}${pipelineStrip(pipeline.map(stage => stage.name))}${heading("team", "Role library", button("New role", "new-role"), roles.length)}<div class="role-library">${rows.join("")}</div>`;
}
async function policy() {
  const policy = await api("policy.show");
  const fields = [
    ["Permission mode", "permission_mode", policy.permission_mode],
    ["Budget (USD)", "budget_usd", policy.budget_usd],
    ["Model allowlist", "model_allowlist", list(policy.model_allowlist).join(", ") || "All models"],
    ["Allow push", "integration.allow_push", policy.integration?.allow_push],
    ["Allow merge", "integration.allow_merge", policy.integration?.allow_merge],
    ["Network", "network", policy.network]
  ];
  return `${heading("settings", "Factory policy")}<div class="setting-list">${fields.map(([label, key, value]) => `<div class="setting-row"><strong>${esc(label)}</strong><span>${esc(typeof value === "boolean" ? (value ? "Allowed" : "Not allowed") : value ?? "Not set")}</span>${button("Edit", "edit-policy", `data-key="${esc(key)}" aria-label="Edit ${esc(label)}"`)}</div>`).join("")}</div>`;
}
const deleteFactoryButton = `<button type="button" class="danger" data-action="delete-factory">Delete factory…</button>`;
async function configuration() {
  return `${heading("repo", "Repositories", button("Add repository", "add-repo"), state.repos.length)}<div class="queue">${state.repos.map(repo => `<article class="card"><div class="row"><div><strong>${esc(repo.path)}</strong><p class="muted">${esc(repo.default_branch)}</p></div>${button("Remove", "remove-repo", `data-id="${esc(repo.id)}"`)}</div></article>`).join("") || `<p class="empty">No repositories configured.</p>`}</div>${heading("settings", "Factory settings", button("Edit factory", "edit-factory"))}${facts([["Worktree root", state.factory.worktree_root], ["Concurrency cap", state.factory.concurrency_cap]])}<div class="actions">${deleteFactoryButton}</div>`;
}
async function installation() {
  const [settings, harnesses, models, defaults, update] = await Promise.all([api("installation.show", { investigator_options: true }, null), api("harness.list", {}, null), api("model.list", {}, null), api("role.defaults", {}, null), api("update.check", {}, null)]);
  const investigator = settings.investigator, options = settings.investigator_options;
  const investigatorStatus = !investigator.enabled ? "Off" : !options.source_available ? "Unavailable · source checkout missing" : !options.harnesses[investigator.harness]?.installed ? "Unavailable · harness not installed" : "On";
  const investigatorSection = heading("settings", "Incident investigator", button("Configure investigator", "edit-investigator")) + facts([
    ["Automatic investigation", investigatorStatus], ["Harness", investigator.harness], ["Model and effort", investigator.model ? `${investigator.model} · ${investigator.effort}` : "No model selected"], ["Xpedtr source checkout", investigator.source_dir || "Not configured"]
  ]);
  const defaultHarness = (await api("harness.default", {}, null)).default_harness;
  state.defaultHarness = defaultHarness;
  const defaultPicker = `<div class="default-picker"><label class="picker">Default harness<select data-default-harness><option value="">auto: highest-priority verified harness</option>${harnesses.filter(h => h.installed).map(h => `<option value="${esc(h.id)}" ${defaultHarness === h.id ? "selected" : ""}>${esc(h.id)}</option>`).join("")}</select></label></div>`;
  const updateState = update.reason === "no release published yet"
    ? "No GitHub release has been published yet."
    : update.update_available
      ? `Version ${update.latest_version} is available.`
      : `Version ${update.current_version} is up to date.`;
  const updateActions = `${button("Check for updates", "check-update")}${update.update_available ? button("Deploy update…", "deploy-update") : ""}`;
  const updateSection = `${heading("settings", "Xpedtr update", updateActions)}${facts([["Installed version", update.current_version], ["Status", updateState]])}${update.release_url ? `<p><a href="${esc(update.release_url)}" target="_blank" rel="noopener noreferrer">View GitHub release</a></p>` : ""}`;
  return `${updateSection}${heading("harness", "Harness catalog", button("Re-detect", "detect"), harnesses.length)}${defaultPicker}<div class="catalog">${harnesses.map((harness, index) => `<article class="card"><div class="row"><strong>${esc(harness.id)}</strong><span class="chip ${harness.installed ? "ok" : "warn"}">${harness.installed ? "Installed" : "Not found"}</span></div><p class="mono">${esc(harness.command)}</p><p class="muted">Priority ${harness.priority} · ${harness.healthy ? "Healthy" : "Not verified (run Test launch)"}</p>${harness.supports.last_test ? `<p class="note ${harness.supports.last_test.ok ? "ok" : "bad"}">Last test ${esc(harness.supports.last_test.at.slice(0, 16).replace("T", " "))}: ${harness.supports.last_test.ok ? "passed" : esc(harness.supports.last_test.error)}</p>` : ""}<div class="actions">${button("Test launch", "test-harness", `data-id="${esc(harness.id)}"`)}${index > 0 ? button("Move up", "priority-up", `data-id="${esc(harness.id)}"`) : ""}${index < harnesses.length - 1 ? button("Move down", "priority-down", `data-id="${esc(harness.id)}"`) : ""}</div></article>`).join("") || `<p class="empty">No harnesses detected.</p>`}</div>${heading("harness", "Models")}<div class="catalog">${harnesses.filter(h => h.installed).map(h => `<article class="card"><div class="row"><strong>${esc(h.id)}</strong>${button("Refresh models", "refresh-models", `data-id="${esc(h.id)}"`)}</div><div class="chips">${models.filter(m => m.harness_id === h.id).map(m => `<span class="chip">${esc(m.provider ? `${m.provider}/${m.provider_model}` : m.provider_model)}</span>`).join("") || `<span class="muted">The harness reports no model list; it picks its own.</span>`}</div></article>`).join("")}</div>${heading("settings", "Installation settings", button("Edit settings", "edit-installation"))}${facts([["Permission mode", settings.permission_mode], ["Host concurrency", settings.host_concurrency_cap], ["Default theme", settings.ui_theme]])}${rawDetails("All settings", settings)}${investigatorSection}${heading("team", "Default roles", "", defaults.length)}<div class="queue">${defaults.map(role => `<article class="card"><div class="row"><strong>${esc(role.name)} v${role.version}</strong>${button("History", "role-history", `data-name="${esc(role.name)}" data-scope="installation"`)}</div></article>`).join("")}</div>`;
}
async function renderView() {
  const view = `${state.factory?.id}/${state.tab}`;
  let html;
  if (state.tab === "Installation") html = await installation();
  else if (!state.factory) html = `${heading("repo", "Factories", `<button data-action="new-factory">Create factory</button>`)}<p class="empty">No factories yet.</p>`;
  else if (state.factory.status === "archived") html = heading("repo", "Archived factory", deleteFactoryButton);
  else if (state.tab === "Board") html = board();
  else if (state.tab === "Archive") html = await taskArchive();
  else if (state.tab === "Inbox") html = inbox();
  else if (state.tab === "Conversations") return renderConversations();
  else if (state.tab === "Team") html = team();
  else if (state.tab === "Activity") html = activity();
  else if (state.tab === "Roles & pipeline") html = await roles();
  else if (state.tab === "Policy") html = await policy();
  else if (state.tab === "Configuration") html = await configuration();
  else {
    html = heading("retro", "Retrospective", button("Generate report", "retro"));
    try {
      const report = await api("retro.show");
      html += `<p class="report-date">Generated ${esc(report.generated_at)} · Since ${esc(report.since)}</p><div class="metrics">${[["Reopens", report.facts.reopen_count], ["User requests", report.facts.user_asks], ["Undelivered messages", report.facts.undelivered_messages]].map(([label, value]) => `<div><small>${label}</small><strong>${esc(value)}</strong></div>`).join("")}</div>${rawDetails("Full report", report, report.id)}`;
    } catch (error) {
      if (error.message !== "no retrospective report found") throw error;
      html += `<p class="empty">No retrospective yet.</p>`;
    }
  }
  if (view !== `${state.factory?.id}/${state.tab}`) return;
  const content = $("#content");
  const open = new Set(content.dataset.view === view ? [...content.querySelectorAll("details[open][data-detail]")].map(el => el.dataset.detail) : []);
  content.dataset.view = view;
  content.innerHTML = html;
  if (state.tab === "Archive") filterArchive();
  for (const el of content.querySelectorAll("details[data-detail]")) el.open = open.has(el.dataset.detail);
}

async function action(name, element) {
  const id = element.dataset.id;
  if (name === "check-update") {
    await renderView();
    info("Update status checked.");
  } else if (name === "deploy-update") {
    if (!confirm("Deploy the latest Xpedtr release? Active factories will be paused while Xpedtr updates and restarts.")) return;
    await api("update.deploy", {}, null);
    info("Update deployment queued. Xpedtr will restart; this page may reconnect.");
  } else if (name === "reveal-inbox-file") {
    try { await api("inbox.reveal", { id, url: element.dataset.url }); }
    catch (error) {
      if (!element.closest("#dialog")) throw error;
      $("#dialog-error").textContent = error.message;
    }
  } else if (name === "conversation-thread") {
    await selectConversation(id);
  } else if (name === "conversation-older" || name === "conversation-newer") {
    if (name === "conversation-older" && conversation.next && conversation.next !== conversation.pages.at(-1)) conversation.pages.push(conversation.next);
    if (name === "conversation-newer") conversation.pages.pop();
    await renderConversations();
  } else if (name === "ack-health") {
    await api("inbox.answer", { id, answer: "Acknowledged" }); await refresh();
  } else if (name === "retry-bootstrap") {
    await api("factory.bootstrap.retry");
    await refresh();
  } else if (name === "restart-supervisor") {
    await api("factory.supervisor.restart"); await refresh();
  } else if (name === "new-factory") {
    const [harnesses, models, defaultHarness] = await Promise.all([api("harness.list", {}, null), api("model.list", {}, null), api("harness.default", {}, null)]);
    state.defaultHarness = defaultHarness.default_harness;
    openDialog("New factory", field("Name", "name", "", "text", true) + `<div id="repo-rows">${folderField("Repository (optional)", "repo-0")}</div>${button("Add another repository", "repo-row-add")}` + `<p class="muted">Supervisor: the session you talk to. Leave both on default to let the default harness choose.</p><div class="grid2">${harnessModelPickers({}, harnesses, models, "supervisor_")}</div>` + field("Color", "color", "#35d0c0", "color"), async form => {
      const params = { name: form.get("name"), color: form.get("color"), repos: [...form.entries()].filter(([key, value]) => key.startsWith("repo-") && value).map(([, value]) => value) };
      if (form.get("supervisor_harness")) params.supervisor_harness = form.get("supervisor_harness");
      if (form.get("supervisor_model")) params.supervisor_model = form.get("supervisor_model");
      if (form.get("supervisor_effort")) params.supervisor_effort = form.get("supervisor_effort");
      state.factory = await api("factory.create", params, null);
      state.tab = "Board";
    }, "Create");
  } else if (name === "delete-factory") {
    const factory = state.factory;
    openDialog(`Delete ${factory.name}?`, `<p>This permanently deletes the factory, tasks, members, and history. Repositories, worktrees, and native session files are kept.</p>` + field(`Type ${factory.id} to confirm`, "id", "", "text", true), async form => {
      if (form.get("id") !== factory.id) throw new Error("Factory ID does not match.");
      await api("factory.delete", { id: factory.id }, null);
      state.factory = null;
      state.filters = {}; state.archiveSearch = ""; state.tab = "Board"; state.initialized = false;
    }, "Delete permanently");
  } else if (name === "task-detail") {
    await openTask(id);
  } else if (name === "task-defer" || name === "task-resume") {
    const defer = name === "task-defer";
    const label = defer ? "Defer to backlog" : "Return to intake";
    const task = state.tasks.find(task => task.id === id);
    openDialog(label, `<p><strong>${esc(task?.title || id)}</strong></p>` + textField("Note (optional)", "note"), async form => {
      await api("task.transition", { id, to: defer ? "backlog" : "new", note: form.get("note").trim() || (defer ? "Deferred by user." : "Returned to intake by user.") });
      $("#task-detail").close();
    }, label);
  } else if (name === "new-task") {
    openDialog("New task", field("Title", "title", "", "text", true) + textField("Description", "body") + textField("Acceptance criteria (one per line)", "acceptance") + `<label class="check"><input type="checkbox" name="deliver">Have the supervisor send me the result</label>`, form => api("task.create", { labels: form.has("deliver") ? ["user-delivery"] : [], title: form.get("title"), body: form.get("body"), acceptance_criteria: form.get("acceptance").split("\n").map(line => line.trim()).filter(Boolean) }), "Create");
  } else if (name === "pause") {
    await api(state.factory.status === "paused" ? "factory.resume" : "factory.pause");
    await refresh();
  } else if (name === "reply") {
    const item = state.inbox.find(item => item.id === id);
    if (!item) throw new Error("This request is no longer open.");
    const decision = item.kind === "approval" || (item.kind === "permission" && !list(item.options).length);
    const options = decision ? ["Approve", "Reject"] : list(item.options);
    const none = "None of those";
    const linked = item.kind === "user.ask" && !!item.details?.task_id;
    const deferLabel = "Defer task to backlog";
    const choices = options.filter(option => option !== none);
    if (options.length) choices.push(none);
    const deferOption = linked ? `<label class="check"><input type="radio" name="choice" value="backlog" required><span>${deferLabel}<small class="reply-effect">Board action · moves the entire task</small></span></label>` : "";
    const fields = choices.length ? `<fieldset class="checks reply-choices"><legend>Choose one</legend>${choices.map((option, i) => `<label class="check"><input type="radio" name="choice" value="${i}" required>${esc(option)}</label>`).join("")}${deferOption}</fieldset>${textField("Notes (optional)", "notes")}` : `<label>Answer<textarea name="answer"${linked ? "" : " required"}></textarea></label>${linked ? `<label class="check"><input type="checkbox" name="defer_task">${deferLabel}</label>` : ""}`;
    openDialog("Reply", `<p class="question-text"><strong>${questionText(item, "summary")}</strong></p>${item.why && item.why !== item.summary ? `<div class="question-text">${questionText(item, "why")}</div>` : ""}${fields}`, form => {
      if (!choices.length) {
        const answer = form.get("answer").trim();
        if (linked && form.has("defer_task")) return api("inbox.answer", { id, answer: answer ? `${deferLabel}\n\nNotes: ${answer}` : deferLabel, defer_task: true });
        if (!answer) throw new Error("Enter an answer.");
        return api("inbox.answer", { id, answer });
      }
      const selected = form.get("choice");
      const defer = linked && selected === "backlog";
      const choice = defer ? deferLabel : choices[selected];
      if (!choice) throw new Error("Choose a reply.");
      const notes = form.get("notes").trim();
      const answer = notes ? `${choice}\n\nNotes: ${notes}` : choice;
      if (defer) return api("inbox.answer", { id, answer, defer_task: true });
      if (decision) return api(choice === "Approve" ? "inbox.approve" : "inbox.reject", { id, answer });
      if (item.kind === "permission" && choice === "Allow once" && notes) return api("inbox.approve", { id, answer });
      return api("inbox.answer", notes ? { id, answer } : { id, choice });
    }, "Send reply", result => info(result.queued_for ? `Reply queued for @${result.queued_for}.` : ("queued_for" in result ? "Reply saved. No active recipient was available." : "Reply saved.")));
  } else if (name === "stop-member") {
    if (confirm("Stop this member?")) { await api("member.stop", { id }); await refresh(); }
  } else if (name === "open-member") {
    const result = await api("member.open", { id });
    openDialog(`Open in ${result.harness}`, `<label>Resume command<textarea readonly>${esc(result.command)}</textarea></label>`, async () => {}, "Close");
  } else if (name === "add-repo") {
    openDialog("Add repository", folderField("Repository", "path", "", true) + `<label>Default branch<select name="default_branch" disabled><option value="">Choose a repository first</option></select></label>`, form => api("repo.add", { path: form.get("path"), default_branch: form.get("default_branch") || undefined }), "Add");
  } else if (name === "remove-repo") {
    if (confirm("Remove this repository from the factory?")) { await api("repo.remove", { id }); await refresh(); }
  } else if (name === "edit-factory") {
    const factory = state.factory;
    openDialog("Edit factory", field("Name", "name", factory.name, "text", true) + field("Color", "color", factory.color, "color") + folderField("Worktree folder", "worktree_root", factory.worktree_root, true) + numberSelect("Members running at once", "concurrency_cap", factory.concurrency_cap, 16), form => api("factory.update", { patch: { name: form.get("name"), color: form.get("color"), worktree_root: form.get("worktree_root"), concurrency_cap: Number(form.get("concurrency_cap")) } }));
  } else if (name === "edit-investigator") {
    const { investigator: config, investigator_options: options } = await api("installation.show", { investigator_options: true }, null);
    const choices = { [config.harness]: { installed: false, models: [] }, ...options.harnesses };
    const harnesses = Object.entries(choices).map(([kind, h]) => `<option value="${esc(kind)}" ${kind === config.harness ? "selected" : ""}>${esc(kind)}${h.installed ? "" : " (not installed)"}</option>`).join("");
    const efforts = [...new Set([...options.efforts, config.effort])].map(value => `<option ${value === config.effort ? "selected" : ""}>${esc(value)}</option>`).join("");
    const fields = `<label class="check"><input type="checkbox" name="enabled" ${config.enabled ? "checked" : ""}>Enable automatic investigation</label><p class="muted">Health checks and Inbox alerts stay on when the investigator is off. Enabling this authorizes a persistent investigator to diagnose incidents, repair Xpedtr in a separate worktree, and submit tested commits for automatic push to Xpedtr main and deployment on this host. It does not repair the factory’s product repositories.</p>`
      + `<label>Investigator harness<select name="harness">${harnesses}</select></label><div class="grid2"><label>Model ID<input name="model" list="investigator-models" value="${esc(config.model)}" placeholder="Choose or enter an explicit model ID"><datalist id="investigator-models"></datalist></label><label>Effort<select name="effort">${efforts}</select></label></div>`
      + folderField("Xpedtr source checkout (on the daemon host)", "source_dir", config.source_dir);
    openDialog("Incident investigator", fields, form => {
      const values = { enabled: form.has("enabled"), harness: form.get("harness"), model: form.get("model").trim(), effort: form.get("effort"), source_dir: form.get("source_dir") };
      const changes = Object.fromEntries(Object.entries(values).filter(([key, value]) => value !== config[key]));
      if (Object.keys(changes).length) return api("installation.update", { patch: { investigator: changes } }, null);
    });
    const harness = $("#dialog-content select[name=harness]");
    const renderModels = () => { $("#investigator-models").innerHTML = choices[harness.value].models.map(model => `<option value="${esc(model)}"></option>`).join(""); };
    harness.onchange = () => { $("#dialog-content input[name=model]").value = ""; renderModels(); };
    renderModels();
  } else if (name === "edit-installation") {
    const settings = await api("installation.show", {}, null);
    const stages = settings.default_stages.map(stage => Array.isArray(stage) ? { name: stage[0], gates: stage[1] } : stage);
    const mode = `<label>Permission mode<select name="permission_mode">${["yolo", "guarded", "ask"].map(option => `<option ${settings.permission_mode === option ? "selected" : ""}>${option}</option>`).join("")}</select></label>`;
    const theme = `<label>Default theme<select name="ui_theme">${["system", "dark", "light"].map(option => `<option ${settings.ui_theme === option ? "selected" : ""}>${option}</option>`).join("")}</select></label>`;
    openDialog("Installation settings", mode + numberSelect("Simultaneously busy agents, all factories", "host_concurrency_cap", settings.host_concurrency_cap, 32) + theme + `<h3>Default pipeline</h3>${stageEditor(stages)}`, form => api("installation.update", { patch: { permission_mode: form.get("permission_mode"), host_concurrency_cap: Number(form.get("host_concurrency_cap")), ui_theme: form.get("ui_theme"), default_stages: readStages() } }, null));
  } else if (name === "role-history") {
    const roleName = element.dataset.name, scope = element.dataset.scope;
    const history = await api("role.history", { name: roleName, scope });
    const options = history.map(role => `<option value="${role.version}">v${role.version} · ${esc(role.created_at)}</option>`).join("");
    const details = history.map(role => `<details><summary>v${role.version}${role.active ? " · current" : ""}</summary><pre>${esc(JSON.stringify({ instructions: role.instructions, permissions: role.permissions, stages: role.stages, default_model: role.default_model }, null, 2))}</pre></details>`).join("");
    openDialog(`${roleName} history`, `${details}<label>From<select name="from_version">${options}</select></label><label>To<select name="to_version">${options}</select></label><pre id="role-diff"></pre>`, async form => {
      const diff = await api("role.diff", { name: roleName, scope, from_version: Number(form.get("from_version")), to_version: Number(form.get("to_version")) });
      setTimeout(() => openDialog(`${roleName} changes`, `<pre>${esc(JSON.stringify(diff.changes, null, 2))}</pre>`, async () => {}, "Close"), 0);
    }, "Compare");
    const to = $("#dialog-content select[name=to_version]");
    to.value = String(history[history.length - 1].version);
  } else if (name === "new-role" || name === "edit-role") {
    const role = name === "edit-role" ? await api("role.show", { name: element.dataset.name }) : null;
    const labels = { yolo: "Works on its own, no prompts", guarded: "Guarded: asks only for risky actions", ask: "Asks before every action" };
    const mode = `<label>How independently it works<select name="permission_mode"><option value="">Same as the factory</option>${["yolo", "guarded", "ask"].map(option => `<option value="${option}" ${role?.permission_mode === option ? "selected" : ""}>${labels[option]}</option>`).join("")}</select></label>`;
    const templates = role ? "" : `<label>Start from<select name="template">${(await api("role.list")).map(item => `<option value="${esc(item.name)}">${esc(item.name)}: ${esc(item.instructions.split(".")[0])}</option>`).join("")}</select></label>`;
    const fields = (role ? "" : field("Name", "name", "", "text", true) + templates) + textField("Instructions", "instructions", role?.instructions || "") + mode + (role ? `<label>Save to<select name="scope"><option value="factory">This factory</option><option value="installation">All new factories</option></select></label>` : "");
    openDialog(role ? `Edit ${role.name}` : "New role", fields, async form => {
      const patch = { instructions: form.get("instructions"), permission_mode: form.get("permission_mode") || null };
      if (role) return api("role.update", { name: role.name, scope: form.get("scope"), patch });
      const base = await api("role.show", { name: form.get("template") });
      return api("role.create", { name: form.get("name"), permissions: base.permissions, stages: base.stages, ...patch });
    });
  } else if (name === "edit-pipeline") {
    const pipeline = await api("pipeline.show");
    const stages = pipeline.map(stage => ({ name: stage.name, gates: stage.gates }));
    openDialog("Edit pipeline", stageEditor(stages), () => api("pipeline.set", { stages: readStages() }));
  } else if (name === "edit-policy") {
    const current = await api("policy.show");
    const key = element.dataset.key;
    const value = key.startsWith("integration.") ? current.integration?.[key.split(".")[1]] : current[key];
    let input;
    if (key === "permission_mode" || key === "network") {
      const options = key === "permission_mode" ? ["yolo", "guarded", "ask"] : ["allow", "deny", "ask"];
      input = `<label>Value<select name="value">${options.map(option => `<option ${value === option ? "selected" : ""}>${option}</option>`).join("")}</select></label>`;
    } else if (key.startsWith("integration.")) {
      input = `<label>Value<select name="value"><option value="false" ${!value ? "selected" : ""}>No</option><option value="true" ${value ? "selected" : ""}>Yes</option></select></label>`;
    } else if (key === "budget_usd") {
      input = `<label>Budget in USD (empty for none)<input name="value" type="number" min="0" step="any" value="${esc(value ?? "")}"></label>`;
    } else {
      const models = await api("model.list", {}, null);
      input = checks("Allowed models (none checked allows all)", "value", models.map(m => [m.id, m.id]), list(value));
    }
    openDialog(`Edit ${key}`, input, form => {
      const raw = form.get("value");
      const updated = key.startsWith("integration.") ? raw === "true" : key === "budget_usd" ? (raw === "" ? null : Number(raw)) : key === "model_allowlist" ? form.getAll("value") : raw;
      return api("policy.set", { key, value: updated });
    });
  } else if (name === "browse-folder") {
    const input = document.querySelector(`#dialog-content input[name="${element.dataset.name}"]`);
    await showFolders(element.dataset.name, input.value || null);
  } else if (name === "folder-go") {
    await showFolders(element.dataset.name, element.dataset.path);
  } else if (name === "repo-row-add") {
    const rows = $("#repo-rows");
    rows.insertAdjacentHTML("beforeend", folderField("Repository", `repo-${Date.now()}`));
    const row = rows.lastElementChild;
    row.querySelector('[data-action=folder-clear]').outerHTML = button("Remove", "repo-row-remove");
  } else if (name === "repo-row-remove") {
    element.closest(".field").remove();
  } else if (name === "folder-clear") {
    document.querySelector(`#dialog-content input[name="${element.dataset.name}"]`).value = "";
  } else if (name === "folder-use") {
    const { result } = state.browse;
    document.querySelector(`#dialog-content input[name="${element.dataset.name}"]`).value = result.path;
    document.querySelector(`.folder-browser[data-for="${element.dataset.name}"]`).hidden = true;
    const branch = document.querySelector("#dialog-content select[name=default_branch]");
    if (branch) {
      branch.disabled = !result.git;
      branch.innerHTML = result.git ? result.branches.map(b => `<option ${b === (result.branch || "main") ? "selected" : ""}>${esc(b)}</option>`).join("") : `<option value="">Not a git repository</option>`;
    }
    const title = document.querySelector("#dialog-content input[name=name]");
    if (title && !title.value && result.git) title.value = result.path.split("/").pop();
  } else if (name === "stage-add") {
    $("#stage-rows").insertAdjacentHTML("beforeend", stageRow());
  } else if (name === "stage-remove") {
    element.closest(".stage-row").remove();
  } else if (name === "stage-up" || name === "stage-down") {
    const row = element.closest(".stage-row");
    if (name === "stage-up" && row.previousElementSibling) row.previousElementSibling.before(row);
    if (name === "stage-down" && row.nextElementSibling) row.nextElementSibling.after(row);
  } else if (name === "refresh-models") {
    const report = await api("harness.refresh_models", { id }, null);
    if (report[id]?.error) notice(report[id].error);
    await refresh();
  } else if (name === "detect") {
    await api("harness.detect", {}, null); await refresh();
  } else if (name === "priority-up" || name === "priority-down") {
    const harnesses = await api("harness.list", {}, null);
    const order = harnesses.map(harness => harness.id);
    const index = order.indexOf(id);
    const target = index + (name === "priority-up" ? -1 : 1);
    if (index >= 0 && target >= 0 && target < order.length) {
      [order[index], order[target]] = [order[target], order[index]];
      await api("harness.priority", { order }, null); await refresh();
    }
  } else if (name === "test-harness") {
    info("Testing… this starts a real session and can take a minute.");
    const result = await api("harness.test", { id }, null);
    await refresh();
    if (result.healthy && result.native_resumability_verified) info(`${id}: verified`);
    else notice(`${id}: ${result.error || "not verified"}`);
  } else if (name === "launch-member") {
    const result = await api("member.launch", { id });
    if (result.mode === "desktop") { if (!result.note) info(`Sent session link to ${result.app}.`); }
    else await openTerminal(result);
  } else if (name === "terminal-member") {
    await openTerminal(await api("member.open", { id }));
  } else if (name === "retro") {
    await api("retro.generate"); await refresh();
  } else if (name === "notifications") {
    await Notification.requestPermission(); await renderView();
  }
}

document.addEventListener("click", async event => {
  const element = event.target.closest("button");
  if (!element) return;
  try {
    if (element.id === "theme") {
      const current = document.documentElement.dataset.theme || (matchMedia("(prefers-color-scheme: light)").matches ? "light" : "dark");
      document.documentElement.dataset.theme = current === "light" ? "dark" : "light";
      localStorage.setItem("xpedtr-theme", document.documentElement.dataset.theme);
    } else if (element.id === "new-factory") await action("new-factory", element);
    else if (element.id === "installation") { state.tab = "Installation"; renderShell(); await renderView(); }
    else if (element.dataset.factory) {
      state.factory = state.factories.find(factory => factory.id === element.dataset.factory);
      state.inbox = [];
      state.initialized = false;
      state.filters = {}; state.archiveSearch = ""; state.tab = "Board";
      if (state.factory.status !== "archived") await api("factory.select", { id: state.factory.id }, state.factory);
      await refresh();
    } else if (element.dataset.inboxFolder) {
      state.inboxFolder = element.dataset.inboxFolder;
      await renderView();
    } else if (element.dataset.tab) { state.tab = element.dataset.tab; renderShell(); await renderView(); }
    else if (element.dataset.action) await action(element.dataset.action, element);
  } catch (error) { notice(error); }
});
async function openTerminal(target) {
  if (!window.Terminal) throw new Error("Terminal assets are missing");
  const dialog = $("#dialog");
  $("#dialog-content").innerHTML = `<h2>Session ${esc(target.session_id || target.member_id)}</h2><p class="muted mono">${esc(target.command)}${target.cwd ? ` · ${esc(target.cwd)}` : ""}</p><div id="term"></div>`;
  $("#dialog-submit").textContent = "Close";
  dialog.classList.add("wide");
  $("#dialog-form").onsubmit = () => {};
  const term = new Terminal({ cursorBlink: true, fontSize: 13, theme: { background: "#000000" } });
  const fit = new FitAddon.FitAddon();
  term.loadAddon(fit);
  dialog.showModal();
  term.open($("#term"));
  fit.fit();
  const socket = new WebSocket(`ws://${location.host}/api/terminal/${encodeURIComponent(target.factory_id)}/${encodeURIComponent(target.member_id)}`);
  socket.binaryType = "arraybuffer";
  const send = message => socket.readyState === WebSocket.OPEN && socket.send(JSON.stringify(message));
  socket.onopen = () => { fit.fit(); send({ type: "resize", rows: term.rows, cols: term.cols }); term.focus(); };
  socket.onmessage = event => term.write(typeof event.data === "string" ? event.data : new Uint8Array(event.data));
  socket.onclose = () => term.write("\r\n[session closed]\r\n");
  term.onData(data => send({ type: "input", data }));
  const resize = () => { fit.fit(); send({ type: "resize", rows: term.rows, cols: term.cols }); };
  addEventListener("resize", resize);
  dialog.addEventListener("close", () => { removeEventListener("resize", resize); socket.close(); term.dispose(); dialog.classList.remove("wide"); }, { once: true });
}
document.addEventListener("input", event => {
  if (event.target.id === "archive-search") { state.archiveSearch = event.target.value; filterArchive(); return; }
  if (event.target.id !== "conversation-body") return;
  const key = event.target.form.dataset.key;
  if (event.target.value) conversation.drafts.set(key, event.target.value);
  else conversation.drafts.delete(key);
  event.target.setCustomValidity("");
});
document.addEventListener("submit", async event => {
  const form = event.target;
  if (!form.matches(".conversation-composer")) return;
  event.preventDefault();
  const { key, factoryId, threadId } = form.dataset;
  const input = form.querySelector("textarea");
  const body = input.value.trim();
  if (!body) { input.setCustomValidity("Enter a message."); input.reportValidity(); return; }
  if (conversation.sending.has(key)) return;
  conversation.sending.add(key);
  input.readOnly = true;
  form.querySelector("button").disabled = true;
  const current = () => state.factory?.id === factoryId && state.tab === "Conversations" && conversation.id === threadId;
  try {
    await api("conversation.send", { thread_id: threadId, body }, { id: factoryId });
    conversation.drafts.delete(key);
    if (current()) { conversation.pages = []; info("Message queued."); }
  } catch (error) { if (current()) notice(error); }
  finally {
    conversation.sending.delete(key);
    if (current()) {
      const activeForm = $(".conversation-composer");
      if (activeForm?.dataset.key === key) {
        const field = activeForm.querySelector("textarea");
        field.value = conversation.drafts.get(key) || "";
        field.readOnly = false;
        activeForm.querySelector("button").disabled = false;
      }
      try { await renderConversations(); } catch (error) { notice(error); }
    }
  }
});
document.addEventListener("change", async event => {
  if (event.target.id === "conversation-picker") {
    try { await selectConversation(event.target.value); } catch (error) { notice(error); }
    return;
  }
  if (event.target.dataset.defaultHarness !== undefined) {
    try { await api("harness.default", { id: event.target.value || "auto" }, null); await refresh(); } catch (error) { notice(error); }
    return;
  }
  const form = event.target.closest("[data-role-form]");
  if (form) {
    const values = new FormData(form);
    try {
      const params = { name: form.dataset.roleForm };
      if (event.target.name === "harness") { params.harness = values.get("harness") || "default"; params.model = "default"; }
      else if (event.target.name === "effort") params.effort = values.get("effort") || "default";
      else params.model = values.get("model") || "default";
      await api("role.configure", params); await refresh();
    } catch (error) { notice(error); await refresh(); }
    return;
  }
  if (event.target.dataset.filter) {
    state.filters[event.target.dataset.filter] = event.target.value;
    try { await renderView(); } catch (error) { notice(error); }
  }
});
const savedTheme = localStorage.getItem("xpedtr-theme");
if (savedTheme === "light" || savedTheme === "dark") document.documentElement.dataset.theme = savedTheme;
async function start() {
  await startSession();
  await refresh();
  setInterval(poll, 5000);
}
start().catch(notice);
