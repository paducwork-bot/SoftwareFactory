-- ============================================================================
-- SoftwareFactory Control Plane — Migration 004 (Phase 4: Orchestration DAG)
-- Spec: v4.0.1 Section 6.3
-- ============================================================================

CREATE TABLE IF NOT EXISTS work_item_dependencies (
    work_item_id            TEXT NOT NULL REFERENCES work_items(id),
    depends_on_work_item_id TEXT NOT NULL REFERENCES work_items(id),
    dependency_type         TEXT NOT NULL DEFAULT 'finish_to_start' CHECK (dependency_type IN ('finish_to_start', 'artifact')),
    created_at              TEXT NOT NULL,
    PRIMARY KEY (work_item_id, depends_on_work_item_id),
    CHECK (work_item_id != depends_on_work_item_id)
);
