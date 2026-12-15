-- Remote evidence is separate from actual sandbox scores. Never store source or prompts.
CREATE TABLE IF NOT EXISTS resource_reviews (
    repo TEXT PRIMARY KEY COLLATE NOCASE,
    sha TEXT NOT NULL DEFAULT '',
    pushed_at TEXT NOT NULL DEFAULT '',
    checked_at TEXT NOT NULL,
    decision TEXT NOT NULL,
    evidence_json TEXT NOT NULL DEFAULT '{}',
    ai_json TEXT NOT NULL DEFAULT '{}',
    retry_at TEXT,
    intake_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_resource_review_due ON resource_reviews(checked_at);
CREATE TABLE IF NOT EXISTS resource_cycles (
    kind TEXT PRIMARY KEY,
    last_attempt TEXT NOT NULL,
    last_success TEXT,
    report_json TEXT NOT NULL DEFAULT '{}'
);
CREATE TABLE IF NOT EXISTS resource_tasks (
    task_id TEXT PRIMARY KEY,
    project TEXT NOT NULL,
    surface TEXT NOT NULL,
    suggested_json TEXT NOT NULL,
    used_json TEXT NOT NULL DEFAULT '[]',
    outcome TEXT NOT NULL DEFAULT 'unknown',
    manual INTEGER,
    rollback INTEGER NOT NULL DEFAULT 0,
    duration_ms INTEGER,
    tokens INTEGER,
    saved_ms INTEGER,
    saved_tokens INTEGER,
    saved_loc INTEGER,
    bugs INTEGER,
    created_at TEXT NOT NULL,
    finished_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_resource_task_time ON resource_tasks(created_at);
