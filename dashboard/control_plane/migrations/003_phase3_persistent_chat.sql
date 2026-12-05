-- ============================================================================
-- SoftwareFactory Control Plane — Migration 003 (Phase 3: Persistent Chat)
-- Spec: v4.0.1 Section 6.3
-- ============================================================================

CREATE TABLE IF NOT EXISTS conversations (
    id              TEXT PRIMARY KEY,
    project_id      TEXT NOT NULL REFERENCES projects_ref(project_id),
    feature_id      TEXT,
    title           TEXT NOT NULL DEFAULT '',
    active_adapter  TEXT NOT NULL DEFAULT '',
    status          TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'archived')),
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_conv_proj
    ON conversations(project_id, feature_id, updated_at DESC);

CREATE TABLE IF NOT EXISTS conversation_adapter_sessions (
    conversation_id    TEXT NOT NULL REFERENCES conversations(id),
    adapter_id         TEXT NOT NULL REFERENCES adapter_capabilities(adapter_id),
    native_session_id  TEXT NOT NULL,
    context_digest     TEXT NOT NULL DEFAULT '',
    last_used_at       TEXT NOT NULL,
    PRIMARY KEY (conversation_id, adapter_id)
);

CREATE TABLE IF NOT EXISTS chat_messages (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    conversation_id TEXT NOT NULL REFERENCES conversations(id),
    sender          TEXT NOT NULL CHECK (sender IN ('human', 'agent', 'system')),
    content         TEXT NOT NULL,
    adapter_id      TEXT,
    linked_work_id  TEXT REFERENCES work_items(id),
    linked_run_id   TEXT REFERENCES runs(id),
    created_at      TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_chat_msg
    ON chat_messages(conversation_id, id ASC);

ALTER TABLE work_items ADD COLUMN conversation_id TEXT REFERENCES conversations(id);
CREATE INDEX IF NOT EXISTS idx_wi_conv ON work_items(conversation_id);
