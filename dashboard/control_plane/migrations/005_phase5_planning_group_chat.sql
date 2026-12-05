-- ============================================================================
-- SoftwareFactory Control Plane — Migration 005 (Multi-Agent Planning Chat)
-- ============================================================================
-- Additive, backward-compatible extension to Phase 3 Persistent Chat:
--   - conversations.session_mode: 'standard' | 'planning'
--   - conversations.planning_config_json: saved multi-agent roster & debate config
--   - chat_messages.model: concrete CLI model used for this message
--   - chat_messages.metadata_json: planning round, phase, agent role, duration, status

ALTER TABLE conversations ADD COLUMN session_mode TEXT NOT NULL DEFAULT 'standard';
ALTER TABLE conversations ADD COLUMN planning_config_json TEXT NOT NULL DEFAULT '{}';

ALTER TABLE chat_messages ADD COLUMN model TEXT NOT NULL DEFAULT '';
ALTER TABLE chat_messages ADD COLUMN metadata_json TEXT NOT NULL DEFAULT '{}';
