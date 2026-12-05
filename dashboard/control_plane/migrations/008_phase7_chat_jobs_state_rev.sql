-- ============================================================================
-- SoftwareFactory Control Plane — Migration 008 (Chat Jobs Monotonic State Rev)
-- Adds monotonic `state_rev` column to `chat_jobs` so full lifecycle snapshots
-- written out of order can never regress newer state or drop partial updates.
-- ============================================================================

ALTER TABLE chat_jobs ADD COLUMN state_rev INTEGER NOT NULL DEFAULT 0;
