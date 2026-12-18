-- An operation can have several measured implementations. No arguments, prompt or output retained.
CREATE TABLE resource_comparisons (
    slot_key TEXT NOT NULL, version TEXT NOT NULL, tested_at TEXT NOT NULL,
    reference TEXT NOT NULL, provider TEXT NOT NULL, cases INTEGER NOT NULL, correct INTEGER NOT NULL,
    reference_ms REAL NOT NULL, provider_ms REAL NOT NULL,
    reference_tokens_est INTEGER NOT NULL, provider_tokens_est INTEGER NOT NULL,
    mechanism_url TEXT NOT NULL DEFAULT '',
    PRIMARY KEY(slot_key,provider,tested_at)
);
CREATE INDEX idx_resource_comparisons_recent ON resource_comparisons(tested_at);
