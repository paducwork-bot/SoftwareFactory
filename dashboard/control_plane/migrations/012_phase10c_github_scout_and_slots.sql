-- ============================================================================
-- SoftwareFactory Control Plane — Migration 012 (Phase 10C: Daily GitHub Scout,
-- 2-Track Triage, Replaceable Capability Slots & Anti-Entropy Arena Ledger)
-- ============================================================================
-- Principle: Every tool (including rea, dittu, perfectclone, etc.) is ONLY a
-- replaceable champion occupying a Capability Slot with a hard Anti-Entropy
-- cap (max 1 Primary + max 1 Fallback). Losers are retired & cleaned up.
-- Off-track repos are noted concisely in Idea Watchlist — NEVER cloned/installed.
-- ============================================================================

CREATE TABLE IF NOT EXISTS capability_slots (
    slot_key          TEXT PRIMARY KEY,
    display_name      TEXT NOT NULL,
    description       TEXT NOT NULL DEFAULT '',
    axis_focus        TEXT NOT NULL DEFAULT 'time' CHECK (axis_focus IN ('space', 'time', 'energy', 'all')),
    max_primaries     INTEGER NOT NULL DEFAULT 1 CHECK (max_primaries = 1),
    max_fallbacks     INTEGER NOT NULL DEFAULT 1 CHECK (max_fallbacks BETWEEN 0 AND 2),
    benchmark_kind    TEXT NOT NULL DEFAULT 'cli_smoke_and_footprint',
    created_at        TEXT NOT NULL,
    updated_at        TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS capability_slot_entries (
    id                 TEXT PRIMARY KEY,
    slot_key           TEXT NOT NULL REFERENCES capability_slots(slot_key) ON DELETE CASCADE,
    resource_id        TEXT NOT NULL,
    display_name       TEXT NOT NULL DEFAULT '',
    repo_url           TEXT NOT NULL DEFAULT '',
    role               TEXT NOT NULL DEFAULT 'primary' CHECK (role IN ('primary', 'fallback', 'retired')),
    install_path       TEXT NOT NULL DEFAULT '',
    arena_score        REAL NOT NULL DEFAULT 50.0,
    execution_ms       REAL,
    footprint_kb       REAL NOT NULL DEFAULT 0.0,
    dependency_count   INTEGER NOT NULL DEFAULT 0,
    runnable_verified  INTEGER NOT NULL DEFAULT 0 CHECK (runnable_verified IN (0, 1)),
    replaced_by        TEXT NOT NULL DEFAULT '',
    retired_reason     TEXT NOT NULL DEFAULT '',
    usage_count        INTEGER NOT NULL DEFAULT 0,
    last_used_at       TEXT,
    evidence_json      TEXT NOT NULL DEFAULT '{}',
    promoted_at        TEXT NOT NULL,
    updated_at         TEXT NOT NULL,
    UNIQUE(slot_key, resource_id)
);

CREATE INDEX IF NOT EXISTS idx_slot_entries_slot_role
    ON capability_slot_entries(slot_key, role, arena_score DESC);

CREATE TABLE IF NOT EXISTS github_scout_runs (
    id                     TEXT PRIMARY KEY,
    trigger_source         TEXT NOT NULL DEFAULT 'daily',
    status                 TEXT NOT NULL DEFAULT 'running' CHECK (status IN ('running', 'completed', 'partial', 'failed')),
    dry_run                INTEGER NOT NULL DEFAULT 0 CHECK (dry_run IN (0, 1)),
    profiles_scanned       INTEGER NOT NULL DEFAULT 0,
    candidates_found       INTEGER NOT NULL DEFAULT 0,
    direct_code_count      INTEGER NOT NULL DEFAULT 0,
    watchlist_count        INTEGER NOT NULL DEFAULT 0,
    rejected_safety_count  INTEGER NOT NULL DEFAULT 0,
    arena_wins             INTEGER NOT NULL DEFAULT 0,
    arena_losses           INTEGER NOT NULL DEFAULT 0,
    clones_cleaned         INTEGER NOT NULL DEFAULT 0,
    summary_json           TEXT NOT NULL DEFAULT '{}',
    error                  TEXT NOT NULL DEFAULT '',
    started_at             TEXT NOT NULL,
    finished_at            TEXT
);

CREATE INDEX IF NOT EXISTS idx_scout_runs_started
    ON github_scout_runs(started_at DESC);

CREATE TABLE IF NOT EXISTS github_candidates (
    id                  TEXT PRIMARY KEY,
    repo_full_name      TEXT NOT NULL UNIQUE,
    repo_url            TEXT NOT NULL,
    track               TEXT NOT NULL DEFAULT 'idea_watchlist' CHECK (track IN (
                            'direct_code', 'idea_watchlist', 'rejected'
                        )),
    slot_key            TEXT NOT NULL DEFAULT '',
    status              TEXT NOT NULL DEFAULT 'discovered' CHECK (status IN (
                            'discovered', 'watchlisted', 'safety_failed', 'trial_passed',
                            'promoted', 'lost_arena', 'rejected', 'stale'
                        )),
    stars               INTEGER NOT NULL DEFAULT 0,
    prev_stars          INTEGER NOT NULL DEFAULT 0,
    star_velocity       INTEGER NOT NULL DEFAULT 0,
    forks               INTEGER NOT NULL DEFAULT 0,
    open_issues         INTEGER NOT NULL DEFAULT 0,
    language            TEXT NOT NULL DEFAULT '',
    license             TEXT NOT NULL DEFAULT '',
    pushed_at           TEXT NOT NULL DEFAULT '',
    archived            INTEGER NOT NULL DEFAULT 0 CHECK (archived IN (0, 1)),
    topics_json         TEXT NOT NULL DEFAULT '[]',
    description         TEXT NOT NULL DEFAULT '',
    why_useful          TEXT NOT NULL DEFAULT '',
    future_trigger      TEXT NOT NULL DEFAULT '',
    triage_reason       TEXT NOT NULL DEFAULT '',
    safety_report_json  TEXT NOT NULL DEFAULT '{}',
    arena_report_json   TEXT NOT NULL DEFAULT '{}',
    cooldown_until      TEXT,
    last_seen_at        TEXT NOT NULL,
    created_at          TEXT NOT NULL,
    updated_at          TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_gh_cand_track_status
    ON github_candidates(track, status, star_velocity DESC, stars DESC);
CREATE INDEX IF NOT EXISTS idx_gh_cand_slot
    ON github_candidates(slot_key, status);
