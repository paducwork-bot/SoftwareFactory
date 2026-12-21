-- =============================================================================
-- Migration 038: Hardened Governance Triggers Upgrade (Replaces Early 037 Triggers)
-- =============================================================================
-- Explicitly drops and recreates triggers whose bodies were hardened after
-- Migration 037 so any database previously migrated at version 37 upgrades
-- cleanly without retaining old `CREATE TRIGGER IF NOT EXISTS` definitions:
--   1. `trg_kaizen_opp_block_unapproved_proposal_{insert,update}` strictly require
--      `p.project_slug = NEW.project_slug`, `p.category = NEW.category`,
--      `p.target_paths_json = NEW.target_paths_json`, AND non-empty
--      `p.evidence_digest != '' AND p.evidence_digest = NEW.evidence_digest`.
--   2. `trg_kaizen_prop_immutable_approved_scope` makes `project_slug`, `category`,
--      `target_paths_json`, and `evidence_digest` immutable on approved/promoted proposals.
--   3. `trg_kaizen_opp_block_proposal_to_auto_downgrade` rejects any `proposal -> auto`
--      tier downgrade on existing opportunities.
--   4. `trg_kaizen_opp_block_empty_scope_running_{insert,update}` block `status='running'`
--      with empty `target_paths_json` across ALL categories (including `baseline_health_fix`).
--   5. `trg_kaizen_cycle_enforce_writer_epoch_update` fences stale-epoch updates on `kaizen_cycles`.
--   6. Quarantine any leftover open empty-scope `baseline_health_fix` rows cleanly
--      using full collision-free opportunity IDs (`'kprop_m38_' || o.id`).
--   7. Advance `kaizen_schema_epoch.epoch` to 38.

-- 1. Quarantine any leftover open empty-scope rows (e.g. `baseline_health_fix` from early 037)
INSERT INTO kaizen_proposals (
    id, project_slug, axis, playbook_key, category, title, description,
    target_paths_json, evidence_json, evidence_digest, fingerprint,
    state, version, writer_epoch, created_at, updated_at
)
SELECT
    'kprop_m38_' || o.id,
    o.project_slug,
    o.axis,
    o.playbook_key,
    o.category,
    o.title,
    o.description,
    o.target_paths_json,
    o.evidence_json,
    COALESCE(o.evidence_digest, ''),
    CASE
        WHEN TRIM(COALESCE(o.fingerprint, '')) != '' THEN 'm38:' || o.fingerprint || ':' || o.id
        ELSE 'm38:' || o.id
    END,
    'pending_approval',
    1,
    38,
    o.created_at,
    strftime('%Y-%m-%dT%H:%M:%fZ','now')
  FROM kaizen_opportunities o
 WHERE o.status = 'open'
   AND TRIM(COALESCE(o.target_paths_json, '')) IN ('', '[]')
   AND COALESCE(o.proposal_id, '') = ''
   AND NOT EXISTS (
       SELECT 1 FROM kaizen_proposals existing_p
        WHERE existing_p.id = 'kprop_m38_' || o.id
   );

UPDATE kaizen_opportunities
   SET status = 'superseded',
       governance_tier = 'proposal',
       approval_state = 'pending_approval',
       proposal_id = 'kprop_m38_' || id,
       updated_at = strftime('%Y-%m-%dT%H:%M:%fZ','now')
 WHERE status = 'open'
   AND TRIM(COALESCE(target_paths_json, '')) IN ('', '[]')
   AND COALESCE(proposal_id, '') = '';

-- 2. Drop and recreate unapproved-proposal triggers (strict project + category + target_paths + digest binding)
DROP TRIGGER IF EXISTS trg_kaizen_opp_block_unapproved_proposal_insert;
CREATE TRIGGER trg_kaizen_opp_block_unapproved_proposal_insert
BEFORE INSERT ON kaizen_opportunities
WHEN NEW.governance_tier = 'proposal' AND NEW.status IN ('open', 'running')
BEGIN
    SELECT CASE
        WHEN NEW.approval_state != 'approved' OR COALESCE(NEW.proposal_id, '') = '' THEN
            RAISE(ABORT, 'unapproved proposal opportunity cannot be open or running')
        WHEN NOT EXISTS (
            SELECT 1 FROM kaizen_proposals p
             WHERE p.id = NEW.proposal_id
               AND p.project_slug = NEW.project_slug
               AND p.category = NEW.category
               AND p.target_paths_json = NEW.target_paths_json
               AND p.state IN ('approved', 'promoted')
               AND COALESCE(p.evidence_digest, '') != ''
               AND p.evidence_digest = NEW.evidence_digest
        ) THEN
            RAISE(ABORT, 'proposal_id not approved, wrong project/category/scope, or evidence_digest missing/mismatch')
    END;
END;

DROP TRIGGER IF EXISTS trg_kaizen_opp_block_unapproved_proposal_update;
CREATE TRIGGER trg_kaizen_opp_block_unapproved_proposal_update
BEFORE UPDATE ON kaizen_opportunities
WHEN NEW.governance_tier = 'proposal' AND NEW.status IN ('open', 'running')
BEGIN
    SELECT CASE
        WHEN NEW.approval_state != 'approved' OR COALESCE(NEW.proposal_id, '') = '' THEN
            RAISE(ABORT, 'unapproved proposal opportunity cannot transition to open or running')
        WHEN NOT EXISTS (
            SELECT 1 FROM kaizen_proposals p
             WHERE p.id = NEW.proposal_id
               AND p.project_slug = NEW.project_slug
               AND p.category = NEW.category
               AND p.target_paths_json = NEW.target_paths_json
               AND p.state IN ('approved', 'promoted')
               AND COALESCE(p.evidence_digest, '') != ''
               AND p.evidence_digest = NEW.evidence_digest
        ) THEN
            RAISE(ABORT, 'proposal_id not approved, wrong project/category/scope, or evidence_digest missing/mismatch')
    END;
END;

-- 3. Immutable approved proposal scope/category/project/digest
DROP TRIGGER IF EXISTS trg_kaizen_prop_immutable_approved_scope;
CREATE TRIGGER trg_kaizen_prop_immutable_approved_scope
BEFORE UPDATE ON kaizen_proposals
WHEN OLD.state IN ('approved', 'promoted')
  AND (
      NEW.project_slug != OLD.project_slug
      OR NEW.category != OLD.category
      OR NEW.target_paths_json != OLD.target_paths_json
      OR NEW.evidence_digest != OLD.evidence_digest
  )
BEGIN
    SELECT RAISE(ABORT, 'approved or promoted proposal scope, category, project, and evidence_digest are immutable');
END;

-- 4. Block any downgrade of an existing proposal-governed opportunity to auto
DROP TRIGGER IF EXISTS trg_kaizen_opp_block_proposal_to_auto_downgrade;
CREATE TRIGGER trg_kaizen_opp_block_proposal_to_auto_downgrade
BEFORE UPDATE OF governance_tier, approval_state, proposal_id ON kaizen_opportunities
WHEN OLD.governance_tier = 'proposal' AND NEW.governance_tier != 'proposal'
BEGIN
    SELECT RAISE(ABORT, 'proposal-governed opportunity cannot be downgraded to auto');
END;

-- 5. Drop and recreate empty-scope running triggers across ALL categories
DROP TRIGGER IF EXISTS trg_kaizen_opp_block_empty_scope_running_insert;
CREATE TRIGGER trg_kaizen_opp_block_empty_scope_running_insert
BEFORE INSERT ON kaizen_opportunities
WHEN NEW.status = 'running' AND TRIM(COALESCE(NEW.target_paths_json, '')) IN ('', '[]')
BEGIN
    SELECT RAISE(ABORT, 'opportunity with empty target_paths cannot enter running state');
END;

DROP TRIGGER IF EXISTS trg_kaizen_opp_block_empty_scope_running_update;
CREATE TRIGGER trg_kaizen_opp_block_empty_scope_running_update
BEFORE UPDATE ON kaizen_opportunities
WHEN NEW.status = 'running' AND TRIM(COALESCE(NEW.target_paths_json, '')) IN ('', '[]')
BEGIN
    SELECT RAISE(ABORT, 'opportunity with empty target_paths cannot transition to running state');
END;

-- 6. Drop and recreate kaizen_cycles UPDATE writer_epoch trigger
DROP TRIGGER IF EXISTS trg_kaizen_cycle_enforce_writer_epoch_update;
CREATE TRIGGER trg_kaizen_cycle_enforce_writer_epoch_update
BEFORE UPDATE ON kaizen_cycles
WHEN EXISTS (
    SELECT 1 FROM kaizen_schema_epoch
     WHERE id = 'global' AND strict_writer_epoch = 1 AND NEW.writer_epoch < epoch
)
BEGIN
    SELECT RAISE(ABORT, 'stale writer_epoch rejected by strict_writer_epoch policy');
END;

-- 7. Advance schema epoch to 38
UPDATE kaizen_schema_epoch
   SET epoch = 38,
       updated_at = strftime('%Y-%m-%dT%H:%M:%fZ','now')
 WHERE id = 'global' AND epoch < 38;
