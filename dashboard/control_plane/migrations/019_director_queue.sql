-- Running retries look up previous outcomes by opportunity, not across all cycles.
CREATE INDEX IF NOT EXISTS idx_kaizen_cycles_opportunity_status
    ON kaizen_cycles(opportunity_id, status);

-- Cover token aggregation and recent activity without reading large verdicts.
CREATE INDEX IF NOT EXISTS idx_kaizen_cycles_created_usage
    ON kaizen_cycles(created_at DESC, status, tokens_used);
