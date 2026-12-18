-- No prompts or source excerpts. Keep aggregate runs and bounded unmet demand.
CREATE TABLE IF NOT EXISTS resource_cycle_history (
    kind TEXT NOT NULL, started_at TEXT NOT NULL, finished_at TEXT NOT NULL,
    succeeded INTEGER NOT NULL, report_json TEXT NOT NULL, PRIMARY KEY(kind,started_at)
);
CREATE TABLE IF NOT EXISTS resource_demand (
    day TEXT NOT NULL, slot_key TEXT NOT NULL, requests INTEGER NOT NULL DEFAULT 0,
    gaps INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(day,slot_key)
);
ALTER TABLE mission_iterations ADD COLUMN resource_run_id TEXT NOT NULL DEFAULT '';
CREATE INDEX IF NOT EXISTS idx_resource_outcome_run
    ON resource_outcome_records(task_id,run_id,resource_id);
