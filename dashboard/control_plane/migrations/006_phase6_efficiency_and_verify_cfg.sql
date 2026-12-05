-- Phase 6: Efficiency, Persistent Verify Config & Unified Telemetry (v4.1.0)
-- Persists FixRunner verification metadata across restarts and records
-- prompt cache / thinking token telemetry across all runs (including chat & planning).

ALTER TABLE runs ADD COLUMN verify_cfg_json TEXT NOT NULL DEFAULT '';
ALTER TABLE runs ADD COLUMN cached_input_tokens INTEGER;
ALTER TABLE runs ADD COLUMN thinking_tokens INTEGER;
ALTER TABLE runs ADD COLUMN run_kind TEXT NOT NULL DEFAULT 'control_plane';

CREATE INDEX IF NOT EXISTS idx_runs_proj_created
    ON runs(project_id, created_at);
CREATE INDEX IF NOT EXISTS idx_runs_kind_created
    ON runs(run_kind, created_at DESC);
