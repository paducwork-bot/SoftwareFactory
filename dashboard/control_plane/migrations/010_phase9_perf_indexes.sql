-- SoftwareFactory Execution Control Plane — Phase 9 Performance Indexes (Migration 010)
-- Eliminates full table scans & filesorts on hot dashboard, SSE, KPI, retention, and mission queries.

CREATE INDEX IF NOT EXISTS idx_runs_created_desc
    ON runs(created_at DESC);

CREATE INDEX IF NOT EXISTS idx_runs_error_fingerprint
    ON runs(error_fingerprint)
    WHERE error_fingerprint IS NOT NULL AND error_fingerprint != '';

CREATE INDEX IF NOT EXISTS idx_runs_worktree_path
    ON runs(worktree_path)
    WHERE worktree_path IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_exec_locks_owner_active
    ON execution_locks(owner_run_id)
    WHERE released_at IS NULL;

CREATE INDEX IF NOT EXISTS idx_findings_status_seen
    ON findings(status, last_seen_at DESC);

CREATE INDEX IF NOT EXISTS idx_findings_proj_status_seen
    ON findings(project_id, status, last_seen_at DESC);

CREATE INDEX IF NOT EXISTS idx_conv_status_updated
    ON conversations(status, updated_at DESC);

CREATE INDEX IF NOT EXISTS idx_replay_prompt_expires
    ON run_replay_snapshots(prompt_expires_at)
    WHERE rendered_prompt_redacted IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_deliv_global_kpi
    ON feature_deliveries(status, post_merge_verified, post_merge_verified_at DESC);

CREATE INDEX IF NOT EXISTS idx_deliv_proj_feat_status
    ON feature_deliveries(project_id, feature_id, status, created_at DESC);

CREATE INDEX IF NOT EXISTS idx_wi_deps_depends_on
    ON work_item_dependencies(depends_on_work_item_id);

CREATE INDEX IF NOT EXISTS idx_missions_updated_desc
    ON missions(updated_at DESC);

CREATE INDEX IF NOT EXISTS idx_mvotes_mission_created_desc
    ON mission_consensus_votes(mission_id, created_at DESC);
