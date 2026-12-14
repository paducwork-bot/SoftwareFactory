-- ============================================================================
-- SoftwareFactory Control Plane — Migration 023
-- Kaizen Director Reliability, Structured Outcome Classification, Shared
-- Baseline Health Guard, Worktree Checkpoints, Root-Cause Consolidation,
-- and Calibrated Billable/Cached Token Telemetry.
-- ============================================================================

-- 1. Structured outcome classification, token breakdown & checkpoint tracking on kaizen_cycles
ALTER TABLE kaizen_cycles ADD COLUMN outcome_class TEXT NOT NULL DEFAULT '';
ALTER TABLE kaizen_cycles ADD COLUMN failure_reason TEXT NOT NULL DEFAULT '';
ALTER TABLE kaizen_cycles ADD COLUMN input_tokens INTEGER NOT NULL DEFAULT 0;
ALTER TABLE kaizen_cycles ADD COLUMN output_tokens INTEGER NOT NULL DEFAULT 0;
ALTER TABLE kaizen_cycles ADD COLUMN cached_input_tokens INTEGER NOT NULL DEFAULT 0;
ALTER TABLE kaizen_cycles ADD COLUMN billable_tokens INTEGER NOT NULL DEFAULT 0;
ALTER TABLE kaizen_cycles ADD COLUMN estimated_tokens_snapshot INTEGER NOT NULL DEFAULT 0;
ALTER TABLE kaizen_cycles ADD COLUMN rounds_completed INTEGER NOT NULL DEFAULT 0;
ALTER TABLE kaizen_cycles ADD COLUMN target_files_count INTEGER NOT NULL DEFAULT 0;
ALTER TABLE kaizen_cycles ADD COLUMN builder_model TEXT NOT NULL DEFAULT '';
ALTER TABLE kaizen_cycles ADD COLUMN checkpoint_path TEXT NOT NULL DEFAULT '';
ALTER TABLE kaizen_cycles ADD COLUMN resumed_from_cycle_id TEXT NOT NULL DEFAULT '';

-- 2. Root-cause grouping, checkpoint resume & resolution tracking on kaizen_opportunities
ALTER TABLE kaizen_opportunities ADD COLUMN root_cause_key TEXT NOT NULL DEFAULT '';
ALTER TABLE kaizen_opportunities ADD COLUMN checkpoint_path TEXT NOT NULL DEFAULT '';
ALTER TABLE kaizen_opportunities ADD COLUMN checkpoint_cycle_id TEXT NOT NULL DEFAULT '';
ALTER TABLE kaizen_opportunities ADD COLUMN resolution_kind TEXT NOT NULL DEFAULT '';

-- 3. Persistent shared baseline health ledger per project (stops multi-worker spam & coordinates single fix)
CREATE TABLE IF NOT EXISTS kaizen_baseline_health (
    project_slug          TEXT PRIMARY KEY,
    status                TEXT NOT NULL DEFAULT 'healthy' CHECK (status IN ('healthy', 'failed')),
    tree_sha              TEXT NOT NULL DEFAULT '',
    base_sha              TEXT NOT NULL DEFAULT '',
    verify_command        TEXT NOT NULL DEFAULT '',
    failure_signature     TEXT NOT NULL DEFAULT '',
    error_summary         TEXT NOT NULL DEFAULT '',
    output_tail           TEXT NOT NULL DEFAULT '',
    fix_opportunity_id    TEXT NOT NULL DEFAULT '',
    affected_cycles_count INTEGER NOT NULL DEFAULT 0,
    detected_at           TEXT NOT NULL DEFAULT '',
    updated_at            TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_kaizen_cycles_proj_outcome
    ON kaizen_cycles(project_slug, outcome_class, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_kaizen_opp_root_cause
    ON kaizen_opportunities(project_slug, root_cause_key, status);

-- 4. Backfill structured outcome_class for existing historical cycles
UPDATE kaizen_cycles
   SET outcome_class = CASE
       WHEN status = 'running' THEN 'RUNNING'
       WHEN status = 'merged' THEN 'MERGED'
       WHEN status = 'exported' THEN 'VERIFIED'
       WHEN status = 'rolled_back' THEN 'ROLLED_BACK'
       WHEN status = 'deferred' AND lower(summary) LIKE '%baseline verify preflight failed%' THEN 'BASELINE_FAILED'
       WHEN status = 'deferred' THEN 'DEFERRED'
       WHEN status = 'discarded' AND lower(summary) LIKE '%cancelled by operator%' THEN 'CANCELLED'
       WHEN status = 'discarded' AND lower(summary) LIKE '%shadow/dry-run%' THEN 'DRY_RUN_PASSED'
       WHEN status = 'failed' AND (
            lower(summary) LIKE '%out of credits%'
            OR lower(summary) LIKE '%quota%'
            OR lower(summary) LIKE '%rate limit%'
            OR lower(summary) LIKE '%rate_limit%'
            OR lower(summary) LIKE '%mandatory critic%'
            OR lower(summary) LIKE '%pre-execution analysis failed%'
            OR lower(summary) LIKE '%no valid json%'
            OR lower(summary) LIKE '%permission%'
            OR lower(summary) LIKE '%unauthorized%'
            OR lower(summary) LIKE '%unavailable%'
       ) THEN 'GATEWAY_UNAVAILABLE'
       WHEN status = 'failed' THEN 'INFRA_ERROR'
       ELSE 'REJECTED'
   END
 WHERE outcome_class = '';

UPDATE kaizen_cycles
   SET billable_tokens = tokens_used
 WHERE billable_tokens = 0 AND tokens_used > 0;
