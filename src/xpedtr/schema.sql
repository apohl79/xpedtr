CREATE TABLE IF NOT EXISTS schema_migrations (
    version INTEGER PRIMARY KEY,
    applied_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS installation_settings (
    key TEXT PRIMARY KEY,
    value_json TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS harnesses (
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL CHECK (kind IN ('acp', 'cli-claude', 'cli-codex', 'xkodr-app-server')),
    command TEXT NOT NULL,
    args_json TEXT NOT NULL,
    env_allowlist_json TEXT NOT NULL,
    supports_json TEXT NOT NULL,
    authority_json TEXT NOT NULL,
    priority INTEGER NOT NULL,
    installed INTEGER NOT NULL DEFAULT 0,
    healthy INTEGER NOT NULL DEFAULT 0,
    native_resume_template TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS models (
    id TEXT PRIMARY KEY,
    harness_id TEXT NOT NULL REFERENCES harnesses(id) ON DELETE CASCADE,
    provider_model TEXT NOT NULL,
    provider TEXT,
    cost_class TEXT NOT NULL CHECK (cost_class IN ('free-local', 'subscription', 'metered')),
    effort TEXT
);

CREATE TABLE IF NOT EXISTS factories (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL COLLATE NOCASE UNIQUE,
    color TEXT NOT NULL,
    worktree_root TEXT NOT NULL,
    tracker_json TEXT NOT NULL,
    policy_json TEXT NOT NULL,
    concurrency_cap INTEGER NOT NULL CHECK (concurrency_cap > 0),
    status TEXT NOT NULL CHECK (status IN ('active', 'paused', 'archived')),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS factory_repos (
    id TEXT PRIMARY KEY,
    factory_id TEXT NOT NULL REFERENCES factories(id) ON DELETE CASCADE,
    path TEXT NOT NULL,
    default_branch TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE (factory_id, path)
);

CREATE TABLE IF NOT EXISTS factory_bootstrap (
    factory_id TEXT PRIMARY KEY REFERENCES factories(id) ON DELETE CASCADE,
    member_id TEXT REFERENCES members(id),
    reason TEXT
);

CREATE TABLE IF NOT EXISTS roles (
    id TEXT PRIMARY KEY,
    factory_id TEXT REFERENCES factories(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    version INTEGER NOT NULL CHECK (version > 0),
    instructions TEXT NOT NULL,
    permissions_json TEXT NOT NULL,
    default_model TEXT,
    permission_mode TEXT CHECK (permission_mode IS NULL OR permission_mode IN ('yolo', 'guarded', 'ask')),
    stages_json TEXT NOT NULL,
    source TEXT NOT NULL,
    active INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    UNIQUE (factory_id, name, version)
);

CREATE INDEX IF NOT EXISTS roles_factory_active ON roles(factory_id, active, name);

CREATE TABLE IF NOT EXISTS pipeline_stages (
    id TEXT PRIMARY KEY,
    factory_id TEXT NOT NULL REFERENCES factories(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    position INTEGER NOT NULL,
    gates_json TEXT NOT NULL,
    UNIQUE (factory_id, name),
    UNIQUE (factory_id, position)
);

CREATE TABLE IF NOT EXISTS factory_models (
    factory_id TEXT NOT NULL REFERENCES factories(id) ON DELETE CASCADE,
    role_name TEXT NOT NULL,
    model_id TEXT NOT NULL REFERENCES models(id),
    PRIMARY KEY (factory_id, role_name)
);

CREATE TABLE IF NOT EXISTS factory_role_harness (
    factory_id TEXT NOT NULL REFERENCES factories(id) ON DELETE CASCADE,
    role_name TEXT NOT NULL,
    harness_id TEXT NOT NULL REFERENCES harnesses(id),
    PRIMARY KEY (factory_id, role_name)
);

CREATE TABLE IF NOT EXISTS member_session_tokens (
    token_hash TEXT PRIMARY KEY,
    member_id TEXT NOT NULL REFERENCES members(id) ON DELETE CASCADE,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS factory_role_effort (
    factory_id TEXT NOT NULL REFERENCES factories(id) ON DELETE CASCADE,
    role_name TEXT NOT NULL,
    effort TEXT NOT NULL,
    PRIMARY KEY (factory_id, role_name)
);

CREATE TABLE IF NOT EXISTS tasks (
    id TEXT PRIMARY KEY,
    factory_id TEXT NOT NULL REFERENCES factories(id) ON DELETE CASCADE,
    title TEXT NOT NULL,
    body TEXT NOT NULL DEFAULT '',
    labels_json TEXT NOT NULL DEFAULT '[]',
    acceptance_json TEXT NOT NULL DEFAULT '[]',
    stage TEXT NOT NULL DEFAULT 'new',
    state TEXT NOT NULL DEFAULT 'new'
        CHECK (state IN ('new', 'ready', 'in_progress', 'blocked', 'waiting_user', 'done', 'rejected', 'backlog')),
    assignee_id TEXT,
    parent_id TEXT REFERENCES tasks(id) ON DELETE SET NULL,
    blocked_on TEXT CHECK (blocked_on IS NULL OR blocked_on IN ('user', 'task', 'member', 'external')),
    blocked_reason TEXT,
    implementer_id TEXT,
    reviewer_id TEXT,
    verifier_id TEXT,
    reopen_count INTEGER NOT NULL DEFAULT 0 CHECK (reopen_count >= 0),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    FOREIGN KEY (factory_id, assignee_id) REFERENCES members(factory_id, id) DEFERRABLE INITIALLY DEFERRED,
    FOREIGN KEY (factory_id, implementer_id) REFERENCES members(factory_id, id) DEFERRABLE INITIALLY DEFERRED,
    FOREIGN KEY (factory_id, reviewer_id) REFERENCES members(factory_id, id) DEFERRABLE INITIALLY DEFERRED,
    FOREIGN KEY (factory_id, verifier_id) REFERENCES members(factory_id, id) DEFERRABLE INITIALLY DEFERRED
);

CREATE INDEX IF NOT EXISTS tasks_factory_stage ON tasks(factory_id, stage, state);
CREATE INDEX IF NOT EXISTS tasks_assignee_state ON tasks(assignee_id, state);

CREATE TABLE IF NOT EXISTS task_repos (
    task_id TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    repo_id TEXT NOT NULL REFERENCES factory_repos(id) ON DELETE CASCADE,
    PRIMARY KEY (task_id, repo_id)
);

CREATE TABLE IF NOT EXISTS task_dependencies (
    task_id TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    depends_on_id TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    PRIMARY KEY (task_id, depends_on_id),
    CHECK (task_id <> depends_on_id)
);

CREATE TABLE IF NOT EXISTS members (
    id TEXT PRIMARY KEY,
    factory_id TEXT NOT NULL REFERENCES factories(id) ON DELETE CASCADE,
    handle TEXT NOT NULL,
    role_id TEXT REFERENCES roles(id),
    model_id TEXT REFERENCES models(id),
    harness_id TEXT REFERENCES harnesses(id),
    session_ref TEXT,
    native_session_ref TEXT,
    session_cwd TEXT,
    status TEXT NOT NULL CHECK (status IN ('starting', 'idle', 'busy', 'blocked', 'stopped', 'failed')),
    current_task_id TEXT REFERENCES tasks(id) ON DELETE SET NULL,
    spawned_by TEXT REFERENCES members(id) ON DELETE SET NULL,
    token_hash TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (factory_id, id),
    UNIQUE (factory_id, handle)
);

CREATE TABLE IF NOT EXISTS member_assignments (
    member_id TEXT NOT NULL REFERENCES members(id) ON DELETE CASCADE,
    task_id TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    PRIMARY KEY (member_id, task_id)
);

CREATE INDEX IF NOT EXISTS member_assignments_task ON member_assignments(task_id);

CREATE TABLE IF NOT EXISTS messages (
    id TEXT PRIMARY KEY,
    factory_id TEXT NOT NULL REFERENCES factories(id) ON DELETE CASCADE,
    from_member_id TEXT REFERENCES members(id) ON DELETE SET NULL,
    to_member_id TEXT REFERENCES members(id) ON DELETE SET NULL,
    to_user INTEGER NOT NULL DEFAULT 0,
    task_id TEXT REFERENCES tasks(id) ON DELETE SET NULL,
    body TEXT NOT NULL,
    created_at TEXT NOT NULL,
    delivered_at TEXT,
    acknowledged_at TEXT
);

CREATE INDEX IF NOT EXISTS messages_factory_created ON messages(factory_id, created_at DESC);
CREATE INDEX IF NOT EXISTS messages_undelivered ON messages(to_member_id) WHERE delivered_at IS NULL;

CREATE TABLE IF NOT EXISTS decisions (
    id TEXT PRIMARY KEY,
    factory_id TEXT NOT NULL REFERENCES factories(id) ON DELETE CASCADE,
    question TEXT NOT NULL,
    answer TEXT NOT NULL,
    decided_by TEXT NOT NULL,
    scope TEXT NOT NULL CHECK (scope IN ('task', 'factory')),
    task_id TEXT REFERENCES tasks(id) ON DELETE SET NULL,
    links_json TEXT NOT NULL DEFAULT '[]',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    factory_id TEXT NOT NULL REFERENCES factories(id) ON DELETE CASCADE,
    ts TEXT NOT NULL,
    actor TEXT NOT NULL,
    type TEXT NOT NULL,
    task_id TEXT,
    member_id TEXT,
    data_json TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS events_member_type ON events(member_id, type);
CREATE INDEX IF NOT EXISTS events_factory_task_id ON events(factory_id, task_id, id);
CREATE INDEX IF NOT EXISTS events_factory_ts ON events(factory_id, ts DESC, id DESC);
CREATE INDEX IF NOT EXISTS events_factory_type ON events(factory_id, type, ts DESC);

CREATE TRIGGER IF NOT EXISTS events_no_update
BEFORE UPDATE ON events
BEGIN
    SELECT RAISE(ABORT, 'events are append-only');
END;

CREATE TRIGGER IF NOT EXISTS events_no_direct_delete
BEFORE DELETE ON events
WHEN EXISTS (SELECT 1 FROM factories WHERE id = OLD.factory_id)
BEGIN
    SELECT RAISE(ABORT, 'events are append-only');
END;

CREATE TABLE IF NOT EXISTS runs (
    id TEXT PRIMARY KEY,
    factory_id TEXT NOT NULL REFERENCES factories(id) ON DELETE CASCADE,
    member_id TEXT NOT NULL REFERENCES members(id) ON DELETE CASCADE,
    harness_id TEXT REFERENCES harnesses(id),
    model_id TEXT REFERENCES models(id),
    role_version TEXT NOT NULL,
    task_id TEXT REFERENCES tasks(id) ON DELETE SET NULL,
    started_at TEXT NOT NULL,
    ended_at TEXT,
    exit_reason TEXT,
    transcript_ref TEXT,
    usage_json TEXT
);

CREATE TABLE IF NOT EXISTS findings (
    id TEXT PRIMARY KEY,
    factory_id TEXT NOT NULL REFERENCES factories(id) ON DELETE CASCADE,
    task_id TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    member_id TEXT REFERENCES members(id) ON DELETE SET NULL,
    severity TEXT NOT NULL CHECK (severity IN ('critical', 'major', 'minor', 'nit')),
    body TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS evidence (
    id TEXT PRIMARY KEY,
    factory_id TEXT NOT NULL REFERENCES factories(id) ON DELETE CASCADE,
    task_id TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    member_id TEXT REFERENCES members(id) ON DELETE SET NULL,
    kind TEXT NOT NULL,
    ref TEXT NOT NULL,
    summary TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS inbox_items (
    id TEXT PRIMARY KEY,
    factory_id TEXT NOT NULL REFERENCES factories(id) ON DELETE CASCADE,
    kind TEXT NOT NULL CHECK (kind IN ('user.ask', 'approval', 'permission', 'operator.alert')),
    summary TEXT NOT NULL,
    why TEXT NOT NULL DEFAULT '',
    time_needed TEXT NOT NULL DEFAULT '',
    options_json TEXT NOT NULL DEFAULT '[]',
    details_json TEXT NOT NULL DEFAULT '{}',
    status TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'answered', 'approved', 'rejected', 'withdrawn')),
    answer_json TEXT,
    created_at TEXT NOT NULL,
    resolved_at TEXT
);

CREATE TABLE IF NOT EXISTS policy_rules (
    id TEXT PRIMARY KEY,
    factory_id TEXT NOT NULL REFERENCES factories(id) ON DELETE CASCADE,
    pattern TEXT NOT NULL,
    action TEXT NOT NULL CHECK (action IN ('allow', 'deny', 'ask')),
    created_at TEXT NOT NULL,
    UNIQUE (factory_id, pattern)
);

CREATE TABLE IF NOT EXISTS retro_reports (
    id TEXT PRIMARY KEY,
    factory_id TEXT NOT NULL REFERENCES factories(id) ON DELETE CASCADE,
    since TEXT NOT NULL,
    generated_at TEXT NOT NULL,
    facts_json TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS selected_factory (
    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
    factory_id TEXT REFERENCES factories(id) ON DELETE SET NULL
);

INSERT OR IGNORE INTO selected_factory(singleton, factory_id) VALUES (1, NULL);

CREATE TABLE IF NOT EXISTS acp_messages (
    id INTEGER PRIMARY KEY,
    factory_id TEXT NOT NULL,
    member_id TEXT NOT NULL,
    session_id TEXT NOT NULL,
    message_key TEXT NOT NULL,
    speaker TEXT NOT NULL CHECK (speaker IN ('user', 'agent')),
    text TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE (factory_id, member_id, session_id, speaker, message_key),
    FOREIGN KEY (factory_id, member_id) REFERENCES members(factory_id, id) ON DELETE CASCADE
);
