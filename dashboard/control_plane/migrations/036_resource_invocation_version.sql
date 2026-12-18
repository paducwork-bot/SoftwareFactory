-- Only the same adapter revision may affect selection after a re-benchmark.
ALTER TABLE resource_invocations ADD COLUMN version TEXT NOT NULL DEFAULT '';
CREATE INDEX idx_resource_invocation_rank ON resource_invocations(version,slot_key,provider,created_at);
