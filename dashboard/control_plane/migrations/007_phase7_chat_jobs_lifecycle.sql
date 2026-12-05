-- ============================================================================
-- SoftwareFactory Control Plane — Migration 007 (Phase 7: Minimal Chat Job Durability)
-- Persists chat job lifecycle metadata ONLY (never SSE stream chunks) so server
-- restarts deterministically reconcile orphaned running/cancelling jobs to
-- `interrupted` without ever replaying CLI side effects.
-- ============================================================================

CREATE TABLE IF NOT EXISTS chat_jobs (
    job_id             TEXT PRIMARY KEY,
    conversation_id    TEXT NOT NULL REFERENCES conversations(id),
    status             TEXT NOT NULL CHECK (
                           status IN ('running', 'cancelling', 'completed', 'cancelled', 'failed', 'interrupted')
                       ),
    mode               TEXT NOT NULL DEFAULT 'standard',
    started_at         TEXT NOT NULL,
    finished_at        TEXT,
    queued_count       INTEGER NOT NULL DEFAULT 0,
    interrupted_reason TEXT NOT NULL DEFAULT '',
    updated_at         TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_chat_jobs_status
    ON chat_jobs(status, updated_at DESC);

CREATE INDEX IF NOT EXISTS idx_chat_jobs_conv
    ON chat_jobs(conversation_id, started_at DESC);
