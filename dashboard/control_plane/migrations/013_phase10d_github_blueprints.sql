-- ============================================================================
-- SoftwareFactory Control Plane — Migration 013 (Phase 10D: GitHub Architecture
-- Blueprints & Reusable Pattern Cards for Future Project Features)
-- ============================================================================
-- Captures high-leverage architectural patterns from GitHub repos (e.g. Paperclip,
-- gstack, shadcn-admin, kiss-translator) via zero-disk GitHub Trees/Contents API
-- so future features can study & adopt proven designs without bloating local code.
-- ============================================================================

CREATE TABLE IF NOT EXISTS github_blueprints (
    id                        TEXT PRIMARY KEY,
    repo_full_name            TEXT NOT NULL UNIQUE,
    repo_url                  TEXT NOT NULL,
    display_name              TEXT NOT NULL DEFAULT '',
    stars                     INTEGER NOT NULL DEFAULT 0,
    language                  TEXT NOT NULL DEFAULT '',
    license                   TEXT NOT NULL DEFAULT '',
    reuse_mode                TEXT NOT NULL DEFAULT 'extract_pattern_blueprint' CHECK (reuse_mode IN (
                                  'drop_in_tool', 'extract_pattern_blueprint', 'hybrid_fork_or_learn'
                              )),
    summary                   TEXT NOT NULL DEFAULT '',
    architecture_layers_json  TEXT NOT NULL DEFAULT '[]',
    key_directories_json      TEXT NOT NULL DEFAULT '[]',
    borrowable_patterns_json  TEXT NOT NULL DEFAULT '[]',
    avoid_copying_json        TEXT NOT NULL DEFAULT '[]',
    future_feature_hooks_json TEXT NOT NULL DEFAULT '[]',
    key_files_json            TEXT NOT NULL DEFAULT '[]',
    kb_doc_path               TEXT NOT NULL DEFAULT '',
    safety_ok                 INTEGER NOT NULL DEFAULT 1 CHECK (safety_ok IN (0, 1)),
    distilled_at              TEXT NOT NULL,
    updated_at                TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_gh_blueprints_stars
    ON github_blueprints(stars DESC, updated_at DESC);
