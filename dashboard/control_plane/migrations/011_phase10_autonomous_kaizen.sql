-- ============================================================================
-- SoftwareFactory Control Plane — Migration 011 (Phase 10: Autonomous Kaizen)
-- Zero-Human Infinite Optimization Loop: 3D Fitness Profiles (Space/Time/Energy),
-- Pareto Frontier Snapshot Ledger, Opportunity Queue, Autonomous Cycles & Audit,
-- and Global Director Kill-Switch / Daily Energy Budget State.
-- ============================================================================

CREATE TABLE IF NOT EXISTS kaizen_director_state (
    id                      TEXT PRIMARY KEY CHECK (id = 'global'),
    enabled                 INTEGER NOT NULL DEFAULT 0 CHECK (enabled IN (0, 1)),
    paused_reason           TEXT NOT NULL DEFAULT '',
    daily_token_cap         INTEGER NOT NULL DEFAULT 500000,
    tokens_used_today       INTEGER NOT NULL DEFAULT 0,
    budget_date_utc         TEXT NOT NULL DEFAULT '',
    cycles_today            INTEGER NOT NULL DEFAULT 0,
    max_cycles_per_day      INTEGER NOT NULL DEFAULT 24,
    total_merged_cycles     INTEGER NOT NULL DEFAULT 0,
    total_discarded_cycles  INTEGER NOT NULL DEFAULT 0,
    total_rollbacks         INTEGER NOT NULL DEFAULT 0,
    last_tick_at            TEXT,
    last_tick_summary_json  TEXT NOT NULL DEFAULT '{}',
    updated_at              TEXT NOT NULL
);

INSERT OR IGNORE INTO kaizen_director_state (
    id, enabled, paused_reason, daily_token_cap, tokens_used_today,
    budget_date_utc, cycles_today, max_cycles_per_day, updated_at
) VALUES (
    'global', 0, 'Awaiting explicit activation via Control Plane or CLI',
    500000, 0, '', 0, 24, strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
);

CREATE TABLE IF NOT EXISTS kaizen_profiles (
    project_slug               TEXT PRIMARY KEY,
    enabled                    INTEGER NOT NULL DEFAULT 1 CHECK (enabled IN (0, 1)),
    merge_policy               TEXT NOT NULL DEFAULT 'auto_merge_main' CHECK (merge_policy IN (
                                   'auto_merge_main', 'auto_branch', 'shadow_report'
                               )),
    reference_urls_json        TEXT NOT NULL DEFAULT '[]',
    axes_weights_json          TEXT NOT NULL DEFAULT '{"space": 1.0, "time": 1.0, "energy": 1.0}',
    tolerances_json            TEXT NOT NULL DEFAULT '{"max_space_regression_pct": 8.0, "max_time_regression_pct": 5.0, "max_energy_regression_pct": 5.0}',
    min_improvement_pct        REAL NOT NULL DEFAULT 3.0,
    daily_token_budget         INTEGER NOT NULL DEFAULT 250000,
    max_cycles_per_day         INTEGER NOT NULL DEFAULT 12,
    cooldown_minutes           INTEGER NOT NULL DEFAULT 60,
    immutable_test_globs_json  TEXT NOT NULL DEFAULT '["tests/**", "__tests__/**", "e2e/**", "project-os/verification/**"]',
    verify_command             TEXT NOT NULL DEFAULT '',
    benchmark_url              TEXT NOT NULL DEFAULT '',
    config_json                TEXT NOT NULL DEFAULT '{}',
    created_at                 TEXT NOT NULL,
    updated_at                 TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS kaizen_snapshots (
    id                      TEXT PRIMARY KEY,
    project_slug            TEXT NOT NULL,
    git_sha                 TEXT NOT NULL DEFAULT '',
    branch                  TEXT NOT NULL DEFAULT '',
    trigger_kind            TEXT NOT NULL DEFAULT 'baseline' CHECK (trigger_kind IN (
                                'baseline', 'candidate', 'merged', 'rollback', 'observe'
                            )),
    axis                    TEXT NOT NULL DEFAULT 'all' CHECK (axis IN (
                                'all', 'space', 'time', 'energy'
                            )),
    is_frontier             INTEGER NOT NULL DEFAULT 0 CHECK (is_frontier IN (0, 1)),

    -- Space metrics (Trục 1: Dung lượng)
    source_files_count      INTEGER NOT NULL DEFAULT 0,
    effective_loc           INTEGER NOT NULL DEFAULT 0,
    duplicate_lines_est     INTEGER NOT NULL DEFAULT 0,
    dead_export_candidates  INTEGER NOT NULL DEFAULT 0,
    dependency_count        INTEGER NOT NULL DEFAULT 0,
    bundle_size_kb          REAL NOT NULL DEFAULT 0.0,
    client_js_kb            REAL NOT NULL DEFAULT 0.0,
    css_kb                  REAL NOT NULL DEFAULT 0.0,

    -- Time metrics (Trục 2: Thời gian)
    typecheck_ms            REAL,
    test_ms                 REAL,
    build_ms                REAL,
    http_ttfb_ms            REAL,
    http_p95_ms             REAL,
    symbol_index_ms         REAL,
    perf_hotspots_count     INTEGER NOT NULL DEFAULT 0,

    -- Energy metrics (Trục 3: Năng lượng & Chất lượng)
    lint_errors             INTEGER NOT NULL DEFAULT 0,
    type_errors             INTEGER NOT NULL DEFAULT 0,
    test_passed             INTEGER NOT NULL DEFAULT 0,
    test_failed             INTEGER NOT NULL DEFAULT 0,
    context_tokens_est      INTEGER NOT NULL DEFAULT 0,
    tokens_per_improvement  REAL,
    cache_hit_rate          REAL,
    first_pass_rate         REAL,

    -- Normalized 3D Pareto scores
    space_score             REAL NOT NULL DEFAULT 100.0,
    time_score              REAL NOT NULL DEFAULT 100.0,
    energy_score            REAL NOT NULL DEFAULT 100.0,
    composite_score         REAL NOT NULL DEFAULT 100.0,

    metrics_json            TEXT NOT NULL DEFAULT '{}',
    created_at              TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_kaizen_snapshots_proj_created
    ON kaizen_snapshots(project_slug, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_kaizen_snapshots_frontier
    ON kaizen_snapshots(project_slug, is_frontier, created_at DESC);

CREATE TABLE IF NOT EXISTS kaizen_opportunities (
    id                 TEXT PRIMARY KEY,
    project_slug       TEXT NOT NULL,
    axis               TEXT NOT NULL CHECK (axis IN ('space', 'time', 'energy')),
    playbook_key       TEXT NOT NULL,
    category           TEXT NOT NULL,
    title              TEXT NOT NULL,
    description        TEXT NOT NULL DEFAULT '',
    target_paths_json  TEXT NOT NULL DEFAULT '[]',
    evidence_json      TEXT NOT NULL DEFAULT '{}',
    expected_gain_pct  REAL NOT NULL DEFAULT 5.0,
    estimated_tokens   INTEGER NOT NULL DEFAULT 15000,
    roi_score          REAL NOT NULL DEFAULT 1.0,
    fingerprint        TEXT NOT NULL,
    status             TEXT NOT NULL DEFAULT 'open' CHECK (status IN (
                           'open', 'running', 'merged', 'discarded', 'cooldown', 'superseded'
                       )),
    cooldown_until     TEXT,
    attempt_count      INTEGER NOT NULL DEFAULT 0,
    last_cycle_id      TEXT NOT NULL DEFAULT '',
    created_at         TEXT NOT NULL,
    updated_at         TEXT NOT NULL,
    UNIQUE(project_slug, fingerprint)
);

CREATE INDEX IF NOT EXISTS idx_kaizen_opp_rank
    ON kaizen_opportunities(project_slug, status, roi_score DESC);
CREATE INDEX IF NOT EXISTS idx_kaizen_opp_status
    ON kaizen_opportunities(status, roi_score DESC);

CREATE TABLE IF NOT EXISTS kaizen_cycles (
    id                     TEXT PRIMARY KEY,
    project_slug           TEXT NOT NULL,
    opportunity_id         TEXT REFERENCES kaizen_opportunities(id) ON DELETE SET NULL,
    axis                   TEXT NOT NULL CHECK (axis IN ('space', 'time', 'energy')),
    playbook_key           TEXT NOT NULL,
    merge_policy           TEXT NOT NULL DEFAULT 'auto_merge_main',
    status                 TEXT NOT NULL DEFAULT 'running' CHECK (status IN (
                               'running', 'merged', 'exported', 'rolled_back',
                               'discarded', 'deferred', 'failed'
                           )),
    base_sha               TEXT NOT NULL DEFAULT '',
    merged_sha             TEXT NOT NULL DEFAULT '',
    exported_branch        TEXT NOT NULL DEFAULT '',
    worktree_path          TEXT NOT NULL DEFAULT '',
    spawned_agents_json    TEXT NOT NULL DEFAULT '[]',
    baseline_snapshot_id   TEXT NOT NULL DEFAULT '',
    candidate_snapshot_id  TEXT NOT NULL DEFAULT '',
    immutable_guard_json   TEXT NOT NULL DEFAULT '{}',
    pareto_verdict_json    TEXT NOT NULL DEFAULT '{}',
    council_verdict_json   TEXT NOT NULL DEFAULT '{}',
    post_merge_h1_json     TEXT NOT NULL DEFAULT '{}',
    tokens_used            INTEGER NOT NULL DEFAULT 0,
    duration_ms            INTEGER NOT NULL DEFAULT 0,
    summary                TEXT NOT NULL DEFAULT '',
    rollback_reason        TEXT NOT NULL DEFAULT '',
    distilled_note_path    TEXT NOT NULL DEFAULT '',
    started_at             TEXT NOT NULL,
    finished_at            TEXT,
    created_at             TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_kaizen_cycles_proj
    ON kaizen_cycles(project_slug, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_kaizen_cycles_status
    ON kaizen_cycles(status, created_at DESC);
