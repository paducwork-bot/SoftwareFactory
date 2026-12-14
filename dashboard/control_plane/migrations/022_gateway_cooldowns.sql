-- ============================================================================
-- SoftwareFactory Control Plane — Migration 022 (Persistent Gateway & Model
-- Cooldowns for Long-Horizon Missions)
-- Persists quota/auth/timeout/wall-cap circuit-breaker cooldowns across
-- dashboard reloads and restarts so zero-credit or failing models are never
-- hammered repeatedly after every restart.
-- ============================================================================

CREATE TABLE IF NOT EXISTS gateway_cooldowns (
    scope        TEXT NOT NULL CHECK (scope IN ('gateway', 'model')),
    adapter_id   TEXT NOT NULL,
    model_id     TEXT NOT NULL DEFAULT '',
    reason       TEXT NOT NULL DEFAULT '',
    trip_count   INTEGER NOT NULL DEFAULT 1,
    expires_at   TEXT NOT NULL,
    updated_at   TEXT NOT NULL,
    PRIMARY KEY (scope, adapter_id, model_id)
);

CREATE INDEX IF NOT EXISTS idx_gateway_cooldowns_expires
    ON gateway_cooldowns(expires_at ASC);
