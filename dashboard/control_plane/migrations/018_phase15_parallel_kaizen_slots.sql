-- ============================================================================
-- SoftwareFactory Control Plane — Migration 018 (Phase 15: Parallel Kaizen
-- Execution Slots — up to 4 concurrent isolated-worktree cycles by default)
-- ============================================================================

ALTER TABLE kaizen_director_state ADD COLUMN max_parallel_cycles INTEGER NOT NULL DEFAULT 4;

UPDATE kaizen_director_state
   SET max_parallel_cycles = 4,
       updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
 WHERE id = 'global'
   AND (max_parallel_cycles IS NULL OR max_parallel_cycles < 1);
