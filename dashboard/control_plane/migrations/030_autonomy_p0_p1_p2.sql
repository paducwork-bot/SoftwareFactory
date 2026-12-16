-- sf:foreign_keys_off
-- ============================================================================
-- SoftwareFactory Control Plane — Migration 030
-- Autonomy & Self-Improvement Plan (P0.4 / P1.1-P1.4 / P2.5):
--   1. `budget_reservations` table for Atomic SQLite Budget Reservation (P0.4)
--   2. Safe `work_items` rebuild adding `deferred_clean_merge` status,
--      `rolled_back` integration_status, and durable deferred merge metadata
--   3. `resource_run_evidence` & `resource_outcome_records` for per-run and
--      per-backend idempotent attribution in `resource_feedback.py` (P2.5)
--   4. Default `kaizen_director_state.max_parallel_cycles` reset from legacy 4
--      to 1 when still at the uncustomized default (P0.4)
-- ============================================================================

-- 1) Atomic SQLite Budget Reservation ledger (idempotent per cycle_id)
CREATE TABLE IF NOT EXISTS budget_reservations (
    cycle_id         TEXT PRIMARY KEY,
    scope            TEXT NOT NULL DEFAULT 'global',
    project_slug     TEXT NOT NULL DEFAULT '',
    estimated_cost   INTEGER NOT NULL DEFAULT 0,
    actual_cost      INTEGER,
    status           TEXT NOT NULL DEFAULT 'reserved'
                     CHECK (status IN ('reserved', 'committed', 'released')),
    budget_date_utc  TEXT NOT NULL,
    reserved_at      TEXT NOT NULL,
    updated_at       TEXT NOT NULL,
    released_reason  TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_budget_res_scope_date_status
    ON budget_reservations(scope, budget_date_utc, status);

-- 2) Reset legacy default parallel cycles 4 -> 1 (can still be raised explicitly via config)
UPDATE kaizen_director_state
   SET max_parallel_cycles = 1,
       updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
 WHERE id = 'global'
   AND max_parallel_cycles = 4;

-- 3) Rebuild `work_items` to widen CHECK constraints & add durable deferred merge metadata
--    (preserves all 20 existing columns, rows, and 4 indexes; FK integrity checked before commit)
CREATE TABLE work_items__new (
    id                         TEXT PRIMARY KEY,
    project_id                 TEXT NOT NULL REFERENCES projects_ref(project_id),
    feature_id                 TEXT,
    execution_profile          TEXT NOT NULL CHECK (execution_profile IN ('review', 'fix', 'build', 'investigate')),
    origin_surface             TEXT NOT NULL DEFAULT 'feature'
                               CHECK (origin_surface IN ('dashboard', 'project', 'feature', 'chat', 'event', 'schedule')),
    title                      TEXT NOT NULL,
    status                     TEXT NOT NULL CHECK (status IN (
                                   'todo', 'in_progress', 'awaiting_approval', 'deferred_clean_merge',
                                   'blocked', 'done', 'cancelled'
                               )),
    integration_status         TEXT NOT NULL DEFAULT 'not_started' CHECK (integration_status IN (
                                   'not_started', 'not_applicable', 'merged', 'exported', 'failed', 'rolled_back'
                               )),
    risk_level                 TEXT NOT NULL DEFAULT 'medium' CHECK (risk_level IN ('low', 'medium', 'high')),
    active_run_id              TEXT,
    max_attempts               INTEGER NOT NULL DEFAULT 3,
    attempt_count              INTEGER NOT NULL DEFAULT 0,
    human_interventions_count  INTEGER NOT NULL DEFAULT 0,
    archived_at                TEXT,
    created_at                 TEXT NOT NULL,
    completed_at               TEXT,
    updated_at                 TEXT NOT NULL,
    delivery_id                TEXT REFERENCES feature_deliveries(id),
    finding_id                 TEXT REFERENCES findings(id),
    conversation_id            TEXT REFERENCES conversations(id),
    deferred_at                TEXT,
    deferred_reason            TEXT NOT NULL DEFAULT '',
    deferred_target_branch     TEXT NOT NULL DEFAULT '',
    deferred_base_commit       TEXT NOT NULL DEFAULT '',
    deferred_diff_hash         TEXT NOT NULL DEFAULT '',
    deferred_worktree_path     TEXT NOT NULL DEFAULT '',
    deferred_retry_count       INTEGER NOT NULL DEFAULT 0,
    deferred_ttl_seconds       INTEGER NOT NULL DEFAULT 86400
);

INSERT INTO work_items__new (
    id, project_id, feature_id, execution_profile, origin_surface, title,
    status, integration_status, risk_level, active_run_id, max_attempts,
    attempt_count, human_interventions_count, archived_at, created_at,
    completed_at, updated_at, delivery_id, finding_id, conversation_id
)
SELECT
    id, project_id, feature_id, execution_profile, origin_surface, title,
    status, integration_status, risk_level, active_run_id, max_attempts,
    attempt_count, human_interventions_count, archived_at, created_at,
    completed_at, updated_at, delivery_id, finding_id, conversation_id
FROM work_items;

DROP TABLE work_items;
ALTER TABLE work_items__new RENAME TO work_items;

CREATE INDEX IF NOT EXISTS idx_wi_proj_feat
    ON work_items(project_id, feature_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_wi_status
    ON work_items(status, integration_status);
CREATE INDEX IF NOT EXISTS idx_wi_delivery
    ON work_items(delivery_id);
CREATE INDEX IF NOT EXISTS idx_wi_conv
    ON work_items(conversation_id);
CREATE INDEX IF NOT EXISTS idx_wi_deferred
    ON work_items(status, deferred_at)
    WHERE status = 'deferred_clean_merge';

-- 4) Per-run resource usage evidence & idempotent outcome attribution (extends resource_feedback.py)
CREATE TABLE IF NOT EXISTS resource_run_evidence (
    task_id      TEXT NOT NULL,
    run_id       TEXT NOT NULL,
    resource_id  TEXT NOT NULL,
    project      TEXT NOT NULL DEFAULT '',
    surface      TEXT NOT NULL DEFAULT '',
    signal       TEXT NOT NULL CHECK (signal IN ('suggested', 'used')),
    evidence_src TEXT NOT NULL DEFAULT '',
    recorded_at  TEXT NOT NULL,
    PRIMARY KEY (task_id, run_id, resource_id, signal)
);
CREATE INDEX IF NOT EXISTS idx_rre_task_run
    ON resource_run_evidence(task_id, run_id);
CREATE INDEX IF NOT EXISTS idx_rre_proj_surf_sig
    ON resource_run_evidence(project, surface, signal, recorded_at);

CREATE TABLE IF NOT EXISTS resource_outcome_records (
    attribution_key TEXT PRIMARY KEY,
    kind            TEXT NOT NULL CHECK (kind IN ('work_item_run', 'kaizen_cycle', 'mission_backend', 'chat')),
    task_id         TEXT NOT NULL,
    run_id          TEXT NOT NULL DEFAULT '',
    backend_id      TEXT NOT NULL DEFAULT '',
    resource_id     TEXT NOT NULL,
    project         TEXT NOT NULL,
    surface         TEXT NOT NULL,
    outcome         TEXT NOT NULL CHECK (outcome IN ('verified', 'failed', 'fallback', 'unknown')),
    rollback        INTEGER NOT NULL DEFAULT 0,
    manual          INTEGER NOT NULL DEFAULT 0,
    recorded_at     TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_ror_proj_surf_time
    ON resource_outcome_records(project, surface, recorded_at);
CREATE INDEX IF NOT EXISTS idx_ror_task
    ON resource_outcome_records(task_id);
