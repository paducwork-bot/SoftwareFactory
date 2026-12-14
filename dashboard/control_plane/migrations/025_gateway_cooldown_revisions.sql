-- Keep human-readable reasons separate from policy and optimistic concurrency.
ALTER TABLE gateway_cooldowns ADD COLUMN failure_kind TEXT NOT NULL DEFAULT '';
ALTER TABLE gateway_cooldowns ADD COLUMN revision TEXT NOT NULL DEFAULT '';
UPDATE gateway_cooldowns SET revision = lower(hex(randomblob(16))) WHERE revision = '';
