"""Schema version registry and DDL for `<DATA_DIR>/board-state.sqlite3`."""

SCHEMA_VERSION = 8
DB_FILENAME = 'board-state.sqlite3'
BACKUP_DIRNAME = 'json-backups'

SCHEMA_V1_NAME = 'initial_board_state_consolidation'

SCHEMA_V1_DDL = '''
CREATE TABLE IF NOT EXISTS schema_migrations (
    version     INTEGER PRIMARY KEY,
    name        TEXT NOT NULL,
    applied_at  REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS migrated_files (
    filename        TEXT PRIMARY KEY,
    status          TEXT NOT NULL,
    source_sha256   TEXT,
    source_mtime_ns INTEGER,
    backup_path     TEXT,
    row_count       INTEGER NOT NULL DEFAULT 0,
    error           TEXT,
    migrated_at     REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS observed_sessions (
    session_id            TEXT PRIMARY KEY,
    provider              TEXT NOT NULL,
    native_session_id     TEXT NOT NULL,
    title                 TEXT,
    cwd                   TEXT,
    project_name          TEXT,
    status                TEXT NOT NULL,
    status_pending        INTEGER NOT NULL DEFAULT 0,
    origin                TEXT,
    endpoint              TEXT,
    sub_origin            TEXT,
    model                 TEXT,
    effort                TEXT,
    turn_id               TEXT,
    last_event            TEXT,
    desktop_local_id      TEXT,
    launch_id             TEXT,
    created_by_board      INTEGER NOT NULL DEFAULT 0,
    app_unread            INTEGER NOT NULL DEFAULT 0,
    needs_input           INTEGER NOT NULL DEFAULT 0,
    idle_receive_capable  INTEGER,
    created_at            REAL NOT NULL DEFAULT 0,
    updated_at            REAL NOT NULL DEFAULT 0,
    last_activity_at      REAL NOT NULL DEFAULT 0,
    prompt_at             REAL,
    last_turn_tokens      INTEGER,
    last_turn_duration_ms INTEGER,
    total_tokens          INTEGER,
    metadata_json         TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_observed_sessions_updated
    ON observed_sessions(updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_observed_sessions_provider
    ON observed_sessions(provider, status);

CREATE TABLE IF NOT EXISTS created_threads (
    session_id   TEXT PRIMARY KEY,
    provider     TEXT NOT NULL DEFAULT 'codex',
    title        TEXT,
    cwd          TEXT,
    updated_at   REAL NOT NULL DEFAULT 0,
    payload_json TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS read_markers (
    session_id TEXT PRIMARY KEY,
    seen_at    REAL NOT NULL,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS archived_sessions (
    session_id  TEXT PRIMARY KEY,
    archived_at REAL NOT NULL,
    updated_at  REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS followup_requests (
    request_key TEXT PRIMARY KEY,
    session_id  TEXT NOT NULL,
    request_id  TEXT NOT NULL,
    accepted_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_followup_requests_accepted
    ON followup_requests(accepted_at DESC);

CREATE TABLE IF NOT EXISTS runtime_kv (
    key        TEXT PRIMARY KEY,
    value_json TEXT NOT NULL,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS session_prefs (
    provider        TEXT NOT NULL,
    session_id      TEXT NOT NULL,
    standby_minutes INTEGER NOT NULL DEFAULT 0,
    away            INTEGER NOT NULL DEFAULT 0,
    remote_allow    INTEGER NOT NULL DEFAULT 0,
    extra_json      TEXT NOT NULL DEFAULT '{}',
    updated_at      REAL NOT NULL,
    PRIMARY KEY (provider, session_id)
);

CREATE TABLE IF NOT EXISTS usage_snapshots (
    provider     TEXT PRIMARY KEY,
    sampled_at   REAL NOT NULL,
    plan_tier    TEXT,
    payload_json TEXT NOT NULL,
    updated_at   REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS confirmation_settings (
    session_id TEXT PRIMARY KEY,
    enabled    INTEGER NOT NULL DEFAULT 1,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS confirmation_pending (
    session_id   TEXT PRIMARY KEY,
    source       TEXT NOT NULL,
    phase        TEXT NOT NULL,
    prompt       TEXT,
    turn_id      TEXT,
    summary      TEXT,
    payload_json TEXT NOT NULL,
    updated_at   REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS feishu_state (
    state_key  TEXT PRIMARY KEY,
    value_json TEXT NOT NULL,
    updated_at REAL NOT NULL
);
'''

SCHEMA_V2_NAME = 'session_worktrees_and_wait_queue'

SCHEMA_V2_DDL = '''
CREATE TABLE IF NOT EXISTS session_worktrees (
    session_id       TEXT PRIMARY KEY,
    repo_root        TEXT NOT NULL,
    worktree_path    TEXT NOT NULL,
    branch_name      TEXT NOT NULL,
    base_ref         TEXT NOT NULL,
    base_commit      TEXT NOT NULL,
    host             TEXT NOT NULL,
    channel          TEXT,
    managed_by_tower INTEGER NOT NULL CHECK (managed_by_tower IN (0, 1)),
    status           TEXT NOT NULL CHECK (status IN (
        'creating', 'active', 'ready_to_merge', 'merged', 'abandoned', 'cleaned', 'orphaned', 'broken'
    )),
    size_bytes       INTEGER NOT NULL DEFAULT 0 CHECK (size_bytes >= 0),
    file_count       INTEGER NOT NULL DEFAULT 0 CHECK (file_count >= 0),
    meta_json        TEXT NOT NULL DEFAULT '{}',
    created_at       REAL NOT NULL,
    updated_at       REAL NOT NULL,
    cleaned_at       REAL
);
CREATE INDEX IF NOT EXISTS idx_session_worktrees_created ON session_worktrees(created_at);
CREATE INDEX IF NOT EXISTS idx_session_worktrees_repo ON session_worktrees(repo_root);
CREATE INDEX IF NOT EXISTS idx_session_worktrees_status ON session_worktrees(status);

CREATE TABLE IF NOT EXISTS worktree_wait_queue (
    session_id       TEXT PRIMARY KEY,
    repo_root        TEXT NOT NULL,
    host             TEXT NOT NULL,
    title            TEXT NOT NULL,
    payload_json     TEXT NOT NULL,
    waiting_for_json TEXT NOT NULL,
    status           TEXT NOT NULL CHECK (status IN (
        'waiting', 'dispatching', 'dispatched', 'promoted', 'cancelled', 'failed'
    )),
    dirty_warning    TEXT,
    error_message    TEXT,
    created_at       REAL NOT NULL,
    updated_at       REAL NOT NULL,
    started_at       REAL
);
CREATE INDEX IF NOT EXISTS idx_worktree_wait_queue_fifo
    ON worktree_wait_queue(repo_root, status, created_at);
CREATE UNIQUE INDEX IF NOT EXISTS idx_worktree_wait_queue_dispatching
    ON worktree_wait_queue(repo_root) WHERE status = 'dispatching';

CREATE TABLE IF NOT EXISTS worktree_repo_prefs (
    repo_root  TEXT PRIMARY KEY,
    preference TEXT NOT NULL CHECK (preference IN ('wait_main', 'use_worktree', 'direct_main')),
    updated_at REAL NOT NULL
);
'''

SCHEMA_V3_NAME = 'worktree_integration_jobs_and_repo_leases'

SCHEMA_V3_DDL = '''
CREATE TABLE IF NOT EXISTS worktree_integration_jobs (
    job_id              TEXT PRIMARY KEY,
    repo_root           TEXT NOT NULL,
    worktree_session_id TEXT NOT NULL,
    bound_session_id    TEXT,
    turn_key            TEXT NOT NULL,
    branch_name         TEXT NOT NULL,
    target_branch       TEXT NOT NULL,
    head_commit         TEXT,
    merged_commit       TEXT,
    deploy_requested    INTEGER NOT NULL DEFAULT 0 CHECK (deploy_requested IN (0, 1)),
    deploy_summary      TEXT,
    state               TEXT NOT NULL CHECK (state IN (
        'pending', 'queued', 'merging', 'conflict_returning', 'merged', 'blocked', 'skipped', 'deployed'
    )),
    blocker             TEXT,
    message             TEXT,
    conflict_attempts   INTEGER NOT NULL DEFAULT 0,
    meta_json           TEXT NOT NULL DEFAULT '{}',
    created_at          REAL NOT NULL,
    updated_at          REAL NOT NULL,
    blocked_at          REAL,
    completed_at        REAL
);
CREATE INDEX IF NOT EXISTS idx_wt_int_jobs_created ON worktree_integration_jobs(created_at);
CREATE INDEX IF NOT EXISTS idx_wt_int_jobs_repo_state
    ON worktree_integration_jobs(repo_root, state, created_at);
CREATE INDEX IF NOT EXISTS idx_wt_int_jobs_session
    ON worktree_integration_jobs(worktree_session_id, created_at DESC);
CREATE UNIQUE INDEX IF NOT EXISTS idx_wt_int_jobs_turn
    ON worktree_integration_jobs(worktree_session_id, turn_key);

CREATE TABLE IF NOT EXISTS worktree_repo_leases (
    repo_root        TEXT PRIMARY KEY,
    holder_kind      TEXT NOT NULL CHECK (holder_kind IN ('merge', 'deploy', 'post_commit')),
    holder_id        TEXT NOT NULL,
    owner_session_id TEXT,
    acquired_at      REAL NOT NULL,
    heartbeat_at     REAL NOT NULL,
    expires_at       REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS worktree_repo_integrators (
    repo_root             TEXT PRIMARY KEY,
    session_id            TEXT NOT NULL UNIQUE,
    host                  TEXT NOT NULL DEFAULT 'codex',
    title                 TEXT NOT NULL,
    active_run_session_id TEXT,
    active_batch_id       TEXT,
    status                TEXT NOT NULL DEFAULT 'idle' CHECK (status IN ('idle', 'deploying', 'blocked')),
    last_deployed_commit  TEXT,
    meta_json             TEXT NOT NULL DEFAULT '{}',
    created_at            REAL NOT NULL,
    updated_at            REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_wt_repo_integrators_created ON worktree_repo_integrators(created_at);
'''

SCHEMA_V4_NAME = 'turn_triggers_table'

SCHEMA_V4_DDL = '''
CREATE TABLE IF NOT EXISTS turn_triggers (
    session_id   TEXT NOT NULL,
    request_id   TEXT NOT NULL,
    kind         TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    created_at   REAL NOT NULL,
    PRIMARY KEY (session_id, request_id)
);
CREATE INDEX IF NOT EXISTS idx_turn_triggers_request ON turn_triggers(request_id);
CREATE INDEX IF NOT EXISTS idx_turn_triggers_created ON turn_triggers(created_at DESC);
'''

SCHEMA_V5_NAME = 'todo_sink_tables'

SCHEMA_V5_DDL = '''
CREATE TABLE IF NOT EXISTS todo_sink_meta (
    key        TEXT PRIMARY KEY,
    value_int  INTEGER NOT NULL DEFAULT 0,
    value_text TEXT NOT NULL DEFAULT '',
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS todo_sink_outbox (
    canonical_key TEXT PRIMARY KEY,
    event_id      TEXT NOT NULL,
    event_seq     INTEGER NOT NULL,
    event_type    TEXT NOT NULL,
    trigger_reason TEXT NOT NULL,
    node          TEXT NOT NULL,
    session_id    TEXT NOT NULL,
    payload_json  TEXT NOT NULL,
    fingerprint   TEXT NOT NULL DEFAULT '',
    attempts      INTEGER NOT NULL DEFAULT 0,
    next_retry_at REAL NOT NULL DEFAULT 0,
    last_error    TEXT NOT NULL DEFAULT '',
    created_at    REAL NOT NULL,
    updated_at    REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_todo_sink_outbox_due
    ON todo_sink_outbox(next_retry_at ASC, event_seq ASC);

CREATE TABLE IF NOT EXISTS todo_sink_sessions (
    canonical_key       TEXT PRIMARY KEY,
    session_id          TEXT NOT NULL,
    node                TEXT NOT NULL,
    pushed_active       INTEGER NOT NULL DEFAULT 0,
    last_event_seq      INTEGER NOT NULL DEFAULT 0,
    last_event_type     TEXT NOT NULL DEFAULT '',
    last_tier           TEXT NOT NULL DEFAULT '',
    last_trigger_reason TEXT NOT NULL DEFAULT '',
    last_fingerprint    TEXT NOT NULL DEFAULT '',
    last_pushed_at      REAL NOT NULL DEFAULT 0,
    updated_at          REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_todo_sink_sessions_active
    ON todo_sink_sessions(pushed_active, updated_at DESC);
'''

SCHEMA_V6_NAME = 'human_input_events_table'

SCHEMA_V6_DDL = '''
CREATE TABLE IF NOT EXISTS human_input_events (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id TEXT NOT NULL UNIQUE,
    session_id TEXT NOT NULL,
    request_id TEXT NOT NULL,
    source TEXT NOT NULL CHECK (source IN ('board', 'board_desktop', 'desktop_native')),
    input_kind TEXT NOT NULL CHECK (input_kind = 'human'),
    provenance_verified INTEGER NOT NULL CHECK (provenance_verified = 1),
    principal TEXT NOT NULL DEFAULT '',
    device_id TEXT,
    text TEXT NOT NULL,
    event_ts REAL NOT NULL,
    created_at TEXT NOT NULL,
    turn_id TEXT,
    UNIQUE (session_id, request_id)
);
CREATE INDEX IF NOT EXISTS idx_human_input_events_session_seq
    ON human_input_events(session_id, seq ASC);
'''

SCHEMA_V7_NAME = 'todo_sink_checkpoints_tables'

SCHEMA_V7_DDL = '''
CREATE TABLE IF NOT EXISTS todo_sink_checkpoint_outbox (
    checkpoint_key TEXT PRIMARY KEY,
    node TEXT NOT NULL,
    session_id TEXT NOT NULL,
    checkpoint_version INTEGER NOT NULL,
    payload_json TEXT NOT NULL,
    integrity_sha256 TEXT NOT NULL,
    is_restricted INTEGER NOT NULL DEFAULT 0,
    fingerprint TEXT NOT NULL DEFAULT '',
    attempts INTEGER NOT NULL DEFAULT 0,
    next_retry_at REAL NOT NULL DEFAULT 0,
    last_error TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_todo_sink_checkpoint_outbox_due
    ON todo_sink_checkpoint_outbox(next_retry_at ASC, updated_at ASC);
CREATE TABLE IF NOT EXISTS todo_sink_checkpoint_state (
    checkpoint_key TEXT PRIMARY KEY,
    node TEXT NOT NULL,
    session_id TEXT NOT NULL,
    last_acked_version INTEGER NOT NULL DEFAULT 0,
    last_fingerprint TEXT NOT NULL DEFAULT '',
    last_restricted INTEGER NOT NULL DEFAULT 0,
    last_outcome TEXT NOT NULL DEFAULT '',
    last_pushed_at REAL NOT NULL DEFAULT 0,
    updated_at REAL NOT NULL
);
'''

SCHEMA_V8_NAME = 'worktree_repo_post_deploy_verify'
SCHEMA_V8_DDL = """
CREATE TABLE IF NOT EXISTS worktree_repo_post_deploy_verify (
    repo_root TEXT PRIMARY KEY,
    enabled INTEGER NOT NULL DEFAULT 0,
    steps_json TEXT NOT NULL DEFAULT '[]',
    updated_at REAL NOT NULL
);
"""

DATA_TABLES = (
    'observed_sessions',
    'created_threads',
    'read_markers',
    'archived_sessions',
    'followup_requests',
    'runtime_kv',
    'session_prefs',
    'usage_snapshots',
    'confirmation_settings',
    'confirmation_pending',
    'feishu_state',
    'session_worktrees',
    'worktree_wait_queue',
    'worktree_repo_prefs',
    'worktree_repo_post_deploy_verify',
    'worktree_integration_jobs',
    'worktree_repo_leases',
    'worktree_repo_integrators',
    'turn_triggers',
    'todo_sink_meta',
    'todo_sink_outbox',
    'todo_sink_sessions',
    'human_input_events',
    'todo_sink_checkpoint_outbox',
    'todo_sink_checkpoint_state',
)

MIGRATIONS = (
    (1, SCHEMA_V1_NAME, SCHEMA_V1_DDL),
    (2, SCHEMA_V2_NAME, SCHEMA_V2_DDL),
    (3, SCHEMA_V3_NAME, SCHEMA_V3_DDL),
    (4, SCHEMA_V4_NAME, SCHEMA_V4_DDL),
    (5, SCHEMA_V5_NAME, SCHEMA_V5_DDL),
    (6, SCHEMA_V6_NAME, SCHEMA_V6_DDL),
    (7, SCHEMA_V7_NAME, SCHEMA_V7_DDL),
    (8, SCHEMA_V8_NAME, SCHEMA_V8_DDL),
)


# Installed on first writable open of both existing and new databases; no version migration.
OBSERVED_DOMAIN_TRIGGERS = tuple(
    f"""CREATE TRIGGER IF NOT EXISTS observed_domain_{action.lower()}
    AFTER {action} ON observed_sessions BEGIN
        INSERT INTO runtime_kv(key, value_json, updated_at) VALUES('__observed_rev__', '1', 0)
        ON CONFLICT(key) DO UPDATE SET
            value_json = CAST(CAST(value_json AS INTEGER) + 1 AS TEXT), updated_at = 0;
    END""" for action in ('INSERT', 'UPDATE', 'DELETE')
)

WORKTREE_SORT_INDEXES = (
    'CREATE INDEX IF NOT EXISTS idx_session_worktrees_created ON session_worktrees(created_at)',
    'CREATE INDEX IF NOT EXISTS idx_wt_int_jobs_created ON worktree_integration_jobs(created_at)',
    'CREATE INDEX IF NOT EXISTS idx_wt_repo_integrators_created ON worktree_repo_integrators(created_at)',
)
