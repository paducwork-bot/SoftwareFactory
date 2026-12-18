-- One cursor per flow. An audit request is not a verified improvement.
CREATE TABLE IF NOT EXISTS kaizen_workflow_reviews (
    workflow TEXT PRIMARY KEY,
    requested_at TEXT NOT NULL,
    attempts INTEGER NOT NULL,
    queued INTEGER NOT NULL
);
