-- ============================================================================
-- SoftwareFactory Control Plane — Migration 001 (Phase 1: Execution Foundation)
-- Spec: v4.0.1 — Clean Progressive Schema (zero Phase 2/3 columns in work_items)
-- ============================================================================

CREATE TABLE IF NOT EXISTS schema_migrations (
    version      INTEGER PRIMARY KEY,
    name         TEXT NOT NULL,
    applied_at   TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS projects_ref (
    project_id     TEXT PRIMARY KEY,
    slug           TEXT NOT NULL UNIQUE,
    display_name   TEXT NOT NULL,
    canonical_path TEXT NOT NULL,
    status         TEXT NOT NULL DEFAULT 'active',
    archived_at    TEXT,
    updated_at     TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS adapter_capabilities (
    adapter_id               TEXT PRIMARY KEY,
    cli_version              TEXT NOT NULL DEFAULT '',
    binary_path              TEXT NOT NULL DEFAULT '',
    supports_streaming       INTEGER NOT NULL DEFAULT 0,
    supports_cancellation    INTEGER NOT NULL DEFAULT 0,
    supports_native_resume   INTEGER NOT NULL DEFAULT 0,
    supports_readonly        INTEGER NOT NULL DEFAULT 0,
    supports_structured_out  INTEGER NOT NULL DEFAULT 0,
    supports_usage_metrics   INTEGER NOT NULL DEFAULT 0,
    verification_status      TEXT NOT NULL DEFAULT 'unverified'
                             CHECK (verification_status IN ('unverified', 'verified', 'failed')),
    production_enabled       INTEGER NOT NULL DEFAULT 0,
    verified_at              TEXT,
    verification_report_json TEXT NOT NULL DEFAULT '{}',
    config_json              TEXT NOT NULL DEFAULT '{}',
    updated_at               TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS adapter_capability_history (
    id                  TEXT PRIMARY KEY,
    adapter_id          TEXT NOT NULL REFERENCES adapter_capabilities(adapter_id),
    cli_version         TEXT NOT NULL,
    binary_path         TEXT NOT NULL,
    capabilities_json   TEXT NOT NULL,
    verification_status TEXT NOT NULL CHECK (verification_status IN ('verified', 'failed')),
    report_json         TEXT NOT NULL,
    verified_at         TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_cap_hist
    ON adapter_capability_history(adapter_id, verified_at DESC);

CREATE TABLE IF NOT EXISTS work_items (
    id                         TEXT PRIMARY KEY,
    project_id                 TEXT NOT NULL REFERENCES projects_ref(project_id),
    feature_id                 TEXT,
    execution_profile          TEXT NOT NULL CHECK (execution_profile IN ('review', 'fix', 'build', 'investigate')),
    origin_surface             TEXT NOT NULL DEFAULT 'feature'
                               CHECK (origin_surface IN ('dashboard', 'project', 'feature', 'chat', 'event', 'schedule')),
    title                      TEXT NOT NULL,
    status                     TEXT NOT NULL CHECK (status IN (
                                   'todo', 'in_progress', 'awaiting_approval', 'blocked', 'done', 'cancelled'
                               )),
    integration_status         TEXT NOT NULL DEFAULT 'not_started' CHECK (integration_status IN (
                                   'not_started', 'not_applicable', 'merged', 'exported', 'failed'
                               )),
    risk_level                 TEXT NOT NULL DEFAULT 'medium' CHECK (risk_level IN ('low', 'medium', 'high')),
    active_run_id              TEXT,
    max_attempts               INTEGER NOT NULL DEFAULT 3,
    attempt_count              INTEGER NOT NULL DEFAULT 0,
    human_interventions_count  INTEGER NOT NULL DEFAULT 0,
    archived_at                TEXT,
    created_at                 TEXT NOT NULL,
    completed_at               TEXT,
    updated_at                 TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_wi_proj_feat
    ON work_items(project_id, feature_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_wi_status
    ON work_items(status, integration_status);

CREATE TABLE IF NOT EXISTS runs (
    id                    TEXT PRIMARY KEY,
    work_item_id          TEXT NOT NULL REFERENCES work_items(id),
    project_id            TEXT NOT NULL REFERENCES projects_ref(project_id),
    feature_id            TEXT,
    execution_profile     TEXT NOT NULL CHECK (execution_profile IN ('review', 'fix', 'build', 'investigate')),
    attempt_number        INTEGER NOT NULL DEFAULT 1,
    adapter_id            TEXT NOT NULL REFERENCES adapter_capabilities(adapter_id),
    model                 TEXT NOT NULL DEFAULT '',
    adapter_session_id    TEXT NOT NULL DEFAULT '',
    resumed_from_run_id   TEXT REFERENCES runs(id),

    execution_status      TEXT NOT NULL CHECK (execution_status IN (
                              'queued', 'claimed', 'starting', 'running',
                              'succeeded', 'failed', 'cancelled', 'timed_out', 'interrupted'
                          )),
    verification_status   TEXT NOT NULL DEFAULT 'not_run' CHECK (verification_status IN (
                              'not_run', 'running', 'passed', 'failed', 'skipped'
                          )),
    approval_status       TEXT NOT NULL DEFAULT 'not_required' CHECK (approval_status IN (
                              'not_required', 'pending', 'auto_approved', 'approved',
                              'changes_requested', 'rejected', 'discarded'
                          )),

    repo_root             TEXT NOT NULL,
    execution_cwd         TEXT NOT NULL,
    base_git_commit       TEXT NOT NULL DEFAULT '',
    worktree_path         TEXT,
    worktree_branch       TEXT,

    log_dir               TEXT NOT NULL,
    supervisor_pid        INTEGER,
    supervisor_start_sig  TEXT,
    child_pid             INTEGER,
    child_pgid            INTEGER,
    child_start_sig       TEXT,
    host_boot_id          TEXT,
    timeout_seconds       INTEGER NOT NULL DEFAULT 180,
    cancel_requested_at   TEXT,

    exit_code             INTEGER,
    signal_name           TEXT,
    error_family          TEXT,
    error_fingerprint     TEXT,
    error_message         TEXT NOT NULL DEFAULT '',
    context_tokens_est    INTEGER,
    input_tokens          INTEGER,
    output_tokens         INTEGER,
    total_tokens          INTEGER,
    cost_usd              REAL,
    peak_ram_mb           INTEGER,
    duration_ms           INTEGER,

    created_at            TEXT NOT NULL,
    started_at            TEXT,
    finished_at           TEXT,
    updated_at            TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_runs_feat_hist
    ON runs(project_id, feature_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_runs_exec
    ON runs(execution_status, created_at ASC);
CREATE INDEX IF NOT EXISTS idx_runs_wi
    ON runs(work_item_id, attempt_number ASC);

CREATE TABLE IF NOT EXISTS execution_locks (
    id            TEXT PRIMARY KEY,
    project_id    TEXT NOT NULL REFERENCES projects_ref(project_id),
    feature_id    TEXT NOT NULL,
    lock_mode     TEXT NOT NULL CHECK (lock_mode IN ('shared_read', 'exclusive_write')),
    owner_run_id  TEXT NOT NULL REFERENCES runs(id),
    acquired_at   TEXT NOT NULL,
    lease_until   TEXT NOT NULL,
    released_at   TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_exec_locks_exclusive
    ON execution_locks(project_id, feature_id)
    WHERE released_at IS NULL AND lock_mode = 'exclusive_write';
CREATE INDEX IF NOT EXISTS idx_exec_locks_active
    ON execution_locks(project_id, feature_id, lock_mode)
    WHERE released_at IS NULL;

CREATE TABLE IF NOT EXISTS run_replay_snapshots (
    run_id                    TEXT PRIMARY KEY REFERENCES runs(id),
    rendered_prompt_redacted  TEXT,
    prompt_sha256             TEXT NOT NULL,
    prompt_expires_at         TEXT,
    injected_context_refs     TEXT NOT NULL DEFAULT '[]',
    command_preview_redacted  TEXT NOT NULL DEFAULT '',
    adapter_capabilities_json TEXT NOT NULL DEFAULT '{}',
    standards_hash            TEXT NOT NULL DEFAULT '',
    context_compiler_version  TEXT NOT NULL DEFAULT 'v1-basic',
    project_os_digest         TEXT NOT NULL DEFAULT '',
    policy_snapshot_json      TEXT NOT NULL DEFAULT '{}',
    pre_snapshot_digest       TEXT NOT NULL DEFAULT '',
    changed_files_json        TEXT NOT NULL DEFAULT '[]',
    parsed_output_json        TEXT NOT NULL DEFAULT '{}',
    created_at                TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS run_events (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id        TEXT NOT NULL REFERENCES runs(id),
    seq           INTEGER NOT NULL,
    event_type    TEXT NOT NULL CHECK (event_type IN (
                      'lifecycle', 'verification', 'approval', 'metric', 'warning', 'error'
                  )),
    payload_json  TEXT NOT NULL,
    created_at    TEXT NOT NULL,
    UNIQUE(run_id, seq)
);
CREATE INDEX IF NOT EXISTS idx_run_events_run
    ON run_events(run_id, id ASC);

CREATE TABLE IF NOT EXISTS verification_results (
    id                  TEXT PRIMARY KEY,
    run_id              TEXT NOT NULL REFERENCES runs(id),
    h1_deterministic    INTEGER,
    h2_security         INTEGER,
    h3_source_integrity INTEGER,
    score               REAL,
    pillars_json        TEXT NOT NULL DEFAULT '{}',
    violations_json     TEXT NOT NULL DEFAULT '[]',
    diff_hash           TEXT,
    test_command        TEXT NOT NULL DEFAULT '',
    test_exit_code      INTEGER,
    summary             TEXT NOT NULL DEFAULT '',
    findings_json       TEXT NOT NULL DEFAULT '[]',
    created_at          TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_verif_run
    ON verification_results(run_id, created_at DESC);

CREATE TABLE IF NOT EXISTS resource_snapshots (
    id                    INTEGER PRIMARY KEY AUTOINCREMENT,
    captured_at           TEXT NOT NULL,
    ram_available_mb      INTEGER,
    ram_pressure_level    TEXT CHECK (ram_pressure_level IN ('normal', 'warn', 'critical')),
    swap_used_mb          INTEGER,
    cpu_load_1m           REAL,
    wd_black_free_gb      REAL,
    active_agent_runs     INTEGER NOT NULL DEFAULT 0,
    heavy_workloads_json  TEXT NOT NULL DEFAULT '[]',
    admitted_concurrency  INTEGER NOT NULL DEFAULT 2
);
CREATE INDEX IF NOT EXISTS idx_res_snap_time
    ON resource_snapshots(captured_at DESC);

CREATE TABLE IF NOT EXISTS resource_daily_aggregates (
    day_utc               TEXT PRIMARY KEY,
    samples_count         INTEGER NOT NULL DEFAULT 0,
    ram_available_min_mb  INTEGER,
    ram_available_avg_mb  INTEGER,
    swap_peak_mb          INTEGER,
    cpu_load_peak         REAL,
    wd_black_free_min_gb  REAL,
    peak_concurrent_runs  INTEGER NOT NULL DEFAULT 0,
    warn_samples          INTEGER NOT NULL DEFAULT 0,
    critical_samples      INTEGER NOT NULL DEFAULT 0,
    updated_at            TEXT NOT NULL
);
