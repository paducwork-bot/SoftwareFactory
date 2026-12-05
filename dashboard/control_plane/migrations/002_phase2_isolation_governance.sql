-- ============================================================================
-- SoftwareFactory Control Plane — Migration 002 (Phase 2: Isolation & Governance)
-- Spec: v4.0.1 Section 6.3
-- ============================================================================

CREATE TABLE IF NOT EXISTS project_policies (
    project_id              TEXT PRIMARY KEY REFERENCES projects_ref(project_id),
    default_adapter         TEXT NOT NULL DEFAULT '',
    allowed_adapters_json   TEXT NOT NULL DEFAULT '[]',
    maintenance_schedule    TEXT NOT NULL DEFAULT '{}',
    autonomy_observe        INTEGER NOT NULL DEFAULT 1,
    autonomy_diagnose       INTEGER NOT NULL DEFAULT 1,
    autonomy_repair         INTEGER NOT NULL DEFAULT 0,
    autonomy_integrate      INTEGER NOT NULL DEFAULT 0,
    approval_mode           TEXT NOT NULL DEFAULT 'human_required'
                            CHECK (approval_mode IN ('human_required', 'auto_approve_low_risk')),
    high_risk_paths_json    TEXT NOT NULL DEFAULT '["**/auth/**","**/billing/**","**/migrations/**","**/*.sql","wrangler.toml",".github/**","**/safety.md"]',
    allowed_repair_override TEXT NOT NULL DEFAULT '[]',
    max_auto_merge_files    INTEGER NOT NULL DEFAULT 5,
    max_auto_merge_lines    INTEGER NOT NULL DEFAULT 250,
    max_repair_attempts     INTEGER NOT NULL DEFAULT 3,
    daily_token_budget      INTEGER,
    daily_cost_usd_budget   REAL,
    resource_limits_json    TEXT NOT NULL DEFAULT '{}',
    retention_policy_json   TEXT NOT NULL DEFAULT '{"raw_logs_days":21,"prompt_days":30,"resource_raw_days":14,"auto_cleanup_worktree":true}',
    env_network_policy_json TEXT NOT NULL DEFAULT '{}',
    updated_at              TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS feature_deliveries (
    id                                TEXT PRIMARY KEY,
    project_id                        TEXT NOT NULL REFERENCES projects_ref(project_id),
    feature_id                        TEXT NOT NULL,
    status                            TEXT NOT NULL CHECK (status IN ('in_progress', 'merged', 'exported', 'abandoned')),
    post_merge_verified               INTEGER NOT NULL DEFAULT 0,
    post_merge_verified_at            TEXT,
    post_merge_verification_result_id TEXT REFERENCES verification_results(id),
    created_at                        TEXT NOT NULL,
    merged_at                         TEXT,
    updated_at                        TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_deliv_kpi
    ON feature_deliveries(project_id, status, post_merge_verified, post_merge_verified_at DESC);

CREATE TABLE IF NOT EXISTS approvals (
    id                     TEXT PRIMARY KEY,
    run_id                 TEXT NOT NULL REFERENCES runs(id),
    work_item_id           TEXT NOT NULL REFERENCES work_items(id),
    verification_result_id TEXT NOT NULL REFERENCES verification_results(id),
    action                 TEXT NOT NULL CHECK (action IN (
                               'auto_approve_merge', 'approve_merge', 'export_branch',
                               'request_changes', 'reject', 'discard'
                           )),
    actor                  TEXT NOT NULL DEFAULT 'human',
    diff_hash              TEXT NOT NULL,
    base_commit            TEXT NOT NULL,
    head_commit            TEXT NOT NULL,
    invalidated_at         TEXT,
    invalidation_reason    TEXT,
    risk_evaluation_json   TEXT NOT NULL DEFAULT '{}',
    reason                 TEXT NOT NULL DEFAULT '',
    target_branch          TEXT,
    resulting_commit       TEXT,
    created_at             TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_approvals_run
    ON approvals(run_id, created_at DESC);

CREATE TABLE IF NOT EXISTS findings (
    id                      TEXT PRIMARY KEY,
    project_id              TEXT NOT NULL REFERENCES projects_ref(project_id),
    feature_id              TEXT,
    trigger_source          TEXT NOT NULL CHECK (trigger_source IN ('event', 'schedule', 'manual')),
    trigger_idempotency_key TEXT,
    category                TEXT NOT NULL,
    severity                TEXT NOT NULL CHECK (severity IN ('critical', 'high', 'medium', 'low')),
    evidence_json           TEXT NOT NULL,
    fingerprint             TEXT NOT NULL,
    occurrence_count        INTEGER NOT NULL DEFAULT 1,
    status                  TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'linked', 'resolved', 'dismissed')),
    work_item_id            TEXT REFERENCES work_items(id),
    created_at              TEXT NOT NULL,
    last_seen_at            TEXT NOT NULL,
    resolved_at             TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_findings_active_fp
    ON findings(project_id, fingerprint)
    WHERE status IN ('open', 'linked');
CREATE UNIQUE INDEX IF NOT EXISTS uq_findings_trigger_idem
    ON findings(project_id, trigger_idempotency_key)
    WHERE trigger_idempotency_key IS NOT NULL;

ALTER TABLE work_items ADD COLUMN delivery_id TEXT REFERENCES feature_deliveries(id);
ALTER TABLE work_items ADD COLUMN finding_id  TEXT REFERENCES findings(id);
CREATE INDEX IF NOT EXISTS idx_wi_delivery ON work_items(delivery_id);
