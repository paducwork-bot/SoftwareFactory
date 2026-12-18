-- Work queue contains capability names only, never user queries or sample payloads.
UPDATE capability_slots SET max_fallbacks=2 WHERE max_fallbacks=1;
CREATE TABLE resource_requests (
    slot_key TEXT PRIMARY KEY REFERENCES capability_slots(slot_key),
    requested_at TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
    next_at TEXT NOT NULL DEFAULT '', pending INTEGER NOT NULL DEFAULT 1,
    result TEXT NOT NULL DEFAULT '{}'
);
CREATE TABLE resource_probes (
    slot_key TEXT NOT NULL, provider TEXT NOT NULL, version TEXT NOT NULL,
    tested_at TEXT NOT NULL, passed INTEGER NOT NULL, duration_ms REAL NOT NULL,
    cases INTEGER NOT NULL, error TEXT NOT NULL DEFAULT '',
    PRIMARY KEY(slot_key,provider)
);
CREATE TABLE resource_invocations (
    id TEXT NOT NULL, slot_key TEXT NOT NULL, provider TEXT NOT NULL, project TEXT NOT NULL,
    created_at TEXT NOT NULL, duration_ms REAL NOT NULL, passed INTEGER NOT NULL,
    fallback INTEGER NOT NULL, error TEXT NOT NULL DEFAULT '',
    PRIMARY KEY(id,provider)
);
CREATE INDEX resource_invocation_time ON resource_invocations(created_at);
CREATE TABLE resource_docker_trials (
    repo TEXT NOT NULL COLLATE NOCASE, sha TEXT NOT NULL, slot_key TEXT NOT NULL,
    checked_at TEXT NOT NULL, verdict TEXT NOT NULL, report_json TEXT NOT NULL, retry_at TEXT,
    PRIMARY KEY(repo,sha)
);
