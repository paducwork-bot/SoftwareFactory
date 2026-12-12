-- ============================================================================
-- SoftwareFactory Control Plane — Migration 017 (Phase 14: Factory-First 24/7
-- Self-Optimization Mission, Unlimited Director Token/Cycle Budget, and
-- Multi-Source Telemetry Signal Digest)
-- ============================================================================

ALTER TABLE kaizen_director_state ADD COLUMN focus_mode TEXT NOT NULL DEFAULT 'factory_first';
ALTER TABLE kaizen_director_state ADD COLUMN mission_goal TEXT NOT NULL DEFAULT '';
ALTER TABLE kaizen_director_state ADD COLUMN last_self_audit_at TEXT;
ALTER TABLE kaizen_director_state ADD COLUMN last_signal_digest_json TEXT NOT NULL DEFAULT '{}';

-- Remove daily token & cycle caps (0 = unlimited) and set Factory-First 24/7 goal
UPDATE kaizen_director_state
   SET daily_token_cap = 0,
       max_cycles_per_day = 0,
       focus_mode = 'factory_first',
       mission_goal = 'Ưu tiên 24/7 tối ưu chính SoftwareFactory trước: tổng hợp tín hiệu từ nhiều session chat/planning, human feedback, lỗi thực tế (runs/findings/kaizen) và luồng làm lại website theo link (missions) để chuẩn hóa luồng build app web, luồng check lỗi và luồng tự tối ưu dự án trước khi cải thiện các project khác.',
       updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
 WHERE id = 'global';

-- Ensure factory profile runs unlimited & active; pause non-factory auto-enrollment by default
UPDATE kaizen_profiles
   SET enabled = 1,
       daily_token_budget = 0,
       max_cycles_per_day = 0,
       cooldown_minutes = CASE WHEN cooldown_minutes > 30 THEN 30 ELSE cooldown_minutes END,
       updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
 WHERE project_slug = 'factory';

UPDATE kaizen_profiles
   SET enabled = 0,
       updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
 WHERE project_slug != 'factory';

-- Supersede legacy poisoned factory opportunities that pointed into gitignored sub-projects/archives
UPDATE kaizen_opportunities
   SET status = 'superseded',
       updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
 WHERE project_slug = 'factory'
   AND status IN ('open', 'cooldown')
   AND (
       target_paths_json LIKE '%"projects/%'
       OR target_paths_json LIKE '%"archive/%'
       OR target_paths_json LIKE '%"releases/%'
       OR target_paths_json LIKE '%"sandbox/%'
   );
