-- ============================================================================
-- SoftwareFactory Control Plane — Migration 015 (Phase 12: Unified Execution
-- Leases, Fair Long-Horizon Mission Scheduler & Delivery Version Guard)
-- ============================================================================

CREATE TABLE IF NOT EXISTS factory_execution_leases (
    lease_key     TEXT PRIMARY KEY,
    holder_id     TEXT NOT NULL,
    workload_kind TEXT NOT NULL,
    project_slug  TEXT NOT NULL DEFAULT '',
    host_boot_id  TEXT NOT NULL DEFAULT '',
    acquired_at   TEXT NOT NULL,
    heartbeat_at  TEXT NOT NULL,
    expires_at    TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_factory_execution_leases_expires
    ON factory_execution_leases(expires_at ASC);

CREATE INDEX IF NOT EXISTS idx_factory_execution_leases_holder
    ON factory_execution_leases(holder_id);

ALTER TABLE missions ADD COLUMN last_dispatched_at TEXT;
ALTER TABLE missions ADD COLUMN next_eligible_at TEXT;
ALTER TABLE missions ADD COLUMN pending_consensus_json TEXT NOT NULL DEFAULT '{}';
ALTER TABLE missions ADD COLUMN delivery_fingerprint_json TEXT NOT NULL DEFAULT '{}';

CREATE INDEX IF NOT EXISTS idx_missions_dispatch_fairness
    ON missions(status, next_eligible_at ASC, last_dispatched_at ASC, created_at ASC, id ASC);
