-- ============================================================================
-- SoftwareFactory Control Plane — Migration 014 (Phase 11: Detached Chat Jobs)
-- Tracks detached worker process identity & WD_BLACK work directory on
-- `chat_jobs` so in-flight Agent Chat executions survive dashboard `server.py`
-- restarts and seamlessly reattach without replaying CLI side effects.
-- ============================================================================

ALTER TABLE chat_jobs ADD COLUMN worker_pid INTEGER;
ALTER TABLE chat_jobs ADD COLUMN worker_start_sig TEXT NOT NULL DEFAULT '';
ALTER TABLE chat_jobs ADD COLUMN host_boot_id TEXT NOT NULL DEFAULT '';
ALTER TABLE chat_jobs ADD COLUMN work_dir TEXT NOT NULL DEFAULT '';
