-- ============================================================================
-- SoftwareFactory Control Plane — Migration 016 (Phase 13: Branch-First GitHub
-- Push, Human Merge Approval Gate for `main`, and 24/7 Multi-Source Knowledge Radar)
-- ============================================================================

ALTER TABLE kaizen_cycles ADD COLUMN pushed_remote TEXT NOT NULL DEFAULT '';
ALTER TABLE kaizen_cycles ADD COLUMN pr_url TEXT NOT NULL DEFAULT '';
ALTER TABLE kaizen_cycles ADD COLUMN approval_status TEXT NOT NULL DEFAULT '';
ALTER TABLE kaizen_cycles ADD COLUMN approved_by TEXT NOT NULL DEFAULT '';
ALTER TABLE kaizen_cycles ADD COLUMN approved_at TEXT;

CREATE INDEX IF NOT EXISTS idx_kaizen_cycles_approval
    ON kaizen_cycles(approval_status, created_at DESC);

-- Switch existing profiles to safe branch-first policy (auto-branch + push GitHub; human approval to merge main)
UPDATE kaizen_profiles
   SET merge_policy = 'auto_branch',
       updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
 WHERE merge_policy = 'auto_merge_main';

CREATE TABLE IF NOT EXISTS knowledge_radar_items (
    id            TEXT PRIMARY KEY,
    source        TEXT NOT NULL,
    external_id   TEXT NOT NULL,
    title         TEXT NOT NULL,
    url           TEXT NOT NULL,
    summary       TEXT NOT NULL DEFAULT '',
    tags_json     TEXT NOT NULL DEFAULT '[]',
    score         REAL NOT NULL DEFAULT 0.0,
    published_at  TEXT NOT NULL DEFAULT '',
    discovered_at TEXT NOT NULL,
    last_seen_at  TEXT NOT NULL,
    UNIQUE(source, external_id)
);

CREATE INDEX IF NOT EXISTS idx_knowledge_radar_source_score
    ON knowledge_radar_items(source, score DESC, last_seen_at DESC);
