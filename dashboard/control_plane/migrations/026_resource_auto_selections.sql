-- ============================================================================
-- SoftwareFactory Control Plane — Migration 026 (AI Resource Auto-Selection)
-- ============================================================================
-- Records automatic AI resource selections across Chat, Planning, Director,
-- Review, Fix, and Mission flows so Resources UI surfaces live AI usage
-- without manual Apply buttons.
-- ============================================================================

CREATE TABLE IF NOT EXISTS resource_auto_selections (
    id            TEXT PRIMARY KEY,
    resource_id   TEXT NOT NULL,
    resource_name TEXT NOT NULL DEFAULT '',
    resource_kind TEXT NOT NULL DEFAULT 'registry',
    project_slug  TEXT NOT NULL DEFAULT '',
    surface       TEXT NOT NULL DEFAULT 'chat',
    query_snippet TEXT NOT NULL DEFAULT '',
    reason        TEXT NOT NULL DEFAULT '',
    created_at    TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_res_auto_sel_rid_time
    ON resource_auto_selections(resource_id, created_at DESC);

CREATE INDEX IF NOT EXISTS idx_res_auto_sel_time
    ON resource_auto_selections(created_at DESC);
