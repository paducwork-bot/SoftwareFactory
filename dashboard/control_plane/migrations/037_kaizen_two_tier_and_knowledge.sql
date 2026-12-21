-- ============================================================================
-- SoftwareFactory Control Plane — Migration 037
-- Two-Tier Kaizen Governance (Auto vs Proposal), DB Writer Epoch Fencing,
-- Append-Only Governance Audit, Bidirectional Proposal Links, and Knowledge
-- Pattern / Incremental Antigravity Session Cursors.
-- ============================================================================

-- 1. Schema Epoch & Maintenance Mode Fence (single global row, protected by triggers)
CREATE TABLE IF NOT EXISTS kaizen_schema_epoch (
    id                  TEXT PRIMARY KEY CHECK (id = 'global'),
    epoch               INTEGER NOT NULL DEFAULT 37 CHECK (epoch >= 37),
    maintenance_mode    INTEGER NOT NULL DEFAULT 0 CHECK (maintenance_mode IN (0, 1)),
    strict_writer_epoch INTEGER NOT NULL DEFAULT 0 CHECK (strict_writer_epoch IN (0, 1)),
    updated_at          TEXT NOT NULL
);

INSERT OR IGNORE INTO kaizen_schema_epoch (id, epoch, maintenance_mode, strict_writer_epoch, updated_at)
VALUES ('global', 37, 0, 0, strftime('%Y-%m-%dT%H:%M:%fZ', 'now'));

CREATE TRIGGER IF NOT EXISTS trg_kaizen_schema_epoch_no_delete
BEFORE DELETE ON kaizen_schema_epoch
BEGIN
    SELECT RAISE(ABORT, 'kaizen_schema_epoch row cannot be deleted');
END;

CREATE TRIGGER IF NOT EXISTS trg_kaizen_schema_epoch_no_downgrade
BEFORE UPDATE OF epoch ON kaizen_schema_epoch
WHEN NEW.epoch < OLD.epoch
BEGIN
    SELECT RAISE(ABORT, 'kaizen_schema_epoch cannot be downgraded');
END;

-- 2. Quarantined Proposals Table (unapproved growth/feature/fallback ideas live here,
--    completely invisible to legacy workers that only read kaizen_opportunities)
CREATE TABLE IF NOT EXISTS kaizen_proposals (
    id                       TEXT PRIMARY KEY,
    project_slug             TEXT NOT NULL,
    axis                     TEXT NOT NULL CHECK (axis IN ('space', 'time', 'energy')),
    playbook_key             TEXT NOT NULL,
    category                 TEXT NOT NULL,
    pattern_id               TEXT NOT NULL DEFAULT '',
    title                    TEXT NOT NULL,
    description              TEXT NOT NULL DEFAULT '',
    rationale                TEXT NOT NULL DEFAULT '',
    acceptance_check         TEXT NOT NULL DEFAULT '',
    target_paths_json        TEXT NOT NULL DEFAULT '[]',
    evidence_json            TEXT NOT NULL DEFAULT '{}',
    base_sha                 TEXT NOT NULL DEFAULT '',
    base_tree_sha            TEXT NOT NULL DEFAULT '',
    evidence_digest          TEXT NOT NULL DEFAULT '',
    scanner_version          TEXT NOT NULL DEFAULT 'scan-v1',
    classifier_version       TEXT NOT NULL DEFAULT 'gov-v1',
    expected_gain_pct        REAL NOT NULL DEFAULT 5.0,
    estimated_tokens         INTEGER NOT NULL DEFAULT 15000,
    roi_score                REAL NOT NULL DEFAULT 1.0,
    fingerprint              TEXT NOT NULL,
    root_cause_key           TEXT NOT NULL DEFAULT '',
    state                    TEXT NOT NULL DEFAULT 'pending_approval' CHECK (state IN (
                                 'pending_approval', 'approved', 'rejected', 'expired', 'promoted'
                             )),
    version                  INTEGER NOT NULL DEFAULT 1 CHECK (version >= 1),
    decision_actor           TEXT NOT NULL DEFAULT '',
    decision_actor_source    TEXT NOT NULL DEFAULT '',
    decision_reason          TEXT NOT NULL DEFAULT '',
    decided_at               TEXT,
    rejection_cooldown_until TEXT,
    promoted_opportunity_id  TEXT REFERENCES kaizen_opportunities(id) ON DELETE SET NULL,
    writer_epoch             INTEGER NOT NULL DEFAULT 37,
    created_at               TEXT NOT NULL,
    updated_at               TEXT NOT NULL,
    UNIQUE(project_slug, fingerprint)
);

CREATE INDEX IF NOT EXISTS idx_kaizen_proposals_state_proj
    ON kaizen_proposals(state, project_slug, roi_score DESC, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_kaizen_proposals_pattern
    ON kaizen_proposals(pattern_id, state);
CREATE INDEX IF NOT EXISTS idx_kaizen_proposals_promoted
    ON kaizen_proposals(promoted_opportunity_id);

-- 3. Immutable Append-Only Governance Audit Log (enforced by SQLite triggers)
CREATE TABLE IF NOT EXISTS kaizen_governance_audit (
    id                 TEXT PRIMARY KEY,
    entity_type        TEXT NOT NULL CHECK (entity_type IN ('proposal', 'opportunity', 'cycle', 'migration', 'maintenance')),
    entity_id          TEXT NOT NULL,
    project_slug       TEXT NOT NULL,
    from_state         TEXT NOT NULL DEFAULT '',
    to_state           TEXT NOT NULL DEFAULT '',
    actor              TEXT NOT NULL,
    actor_source       TEXT NOT NULL,
    reason             TEXT NOT NULL DEFAULT '',
    expected_version   INTEGER,
    observed_tree_sha  TEXT NOT NULL DEFAULT '',
    evidence_digest    TEXT NOT NULL DEFAULT '',
    classifier_version TEXT NOT NULL DEFAULT 'gov-v1',
    created_at         TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_kaizen_gov_audit_entity
    ON kaizen_governance_audit(entity_type, entity_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_kaizen_gov_audit_proj
    ON kaizen_governance_audit(project_slug, created_at DESC);

CREATE TRIGGER IF NOT EXISTS trg_kaizen_gov_audit_no_update
BEFORE UPDATE ON kaizen_governance_audit
BEGIN
    SELECT RAISE(ABORT, 'kaizen_governance_audit is append-only');
END;

CREATE TRIGGER IF NOT EXISTS trg_kaizen_gov_audit_no_delete
BEFORE DELETE ON kaizen_governance_audit
BEGIN
    SELECT RAISE(ABORT, 'kaizen_governance_audit is append-only');
END;

-- 4. Governance & Claim-Snapshot Columns on kaizen_opportunities
ALTER TABLE kaizen_opportunities ADD COLUMN governance_tier TEXT NOT NULL DEFAULT 'auto' CHECK (governance_tier IN ('auto', 'proposal'));
ALTER TABLE kaizen_opportunities ADD COLUMN approval_state TEXT NOT NULL DEFAULT 'not_required' CHECK (approval_state IN ('not_required', 'pending_approval', 'approved', 'rejected'));
ALTER TABLE kaizen_opportunities ADD COLUMN proposal_id TEXT NOT NULL DEFAULT '';
ALTER TABLE kaizen_opportunities ADD COLUMN pattern_id TEXT NOT NULL DEFAULT '';
ALTER TABLE kaizen_opportunities ADD COLUMN base_sha TEXT NOT NULL DEFAULT '';
ALTER TABLE kaizen_opportunities ADD COLUMN base_tree_sha TEXT NOT NULL DEFAULT '';
ALTER TABLE kaizen_opportunities ADD COLUMN evidence_digest TEXT NOT NULL DEFAULT '';
ALTER TABLE kaizen_opportunities ADD COLUMN classifier_version TEXT NOT NULL DEFAULT 'gov-v1';
ALTER TABLE kaizen_opportunities ADD COLUMN claim_token TEXT NOT NULL DEFAULT '';
ALTER TABLE kaizen_opportunities ADD COLUMN claimed_parent_sha TEXT NOT NULL DEFAULT '';
ALTER TABLE kaizen_opportunities ADD COLUMN claim_boot_id TEXT NOT NULL DEFAULT '';
ALTER TABLE kaizen_opportunities ADD COLUMN claim_expires_at TEXT;
ALTER TABLE kaizen_opportunities ADD COLUMN writer_epoch INTEGER NOT NULL DEFAULT 0;

CREATE INDEX IF NOT EXISTS idx_kaizen_opp_gov_state
    ON kaizen_opportunities(project_slug, governance_tier, approval_state, status);
CREATE INDEX IF NOT EXISTS idx_kaizen_opp_proposal_id
    ON kaizen_opportunities(proposal_id);

-- 5. Governance & Claim Columns on kaizen_cycles
ALTER TABLE kaizen_cycles ADD COLUMN governance_tier TEXT NOT NULL DEFAULT 'auto' CHECK (governance_tier IN ('auto', 'proposal'));
ALTER TABLE kaizen_cycles ADD COLUMN governance_downgrade_reason TEXT NOT NULL DEFAULT '';
ALTER TABLE kaizen_cycles ADD COLUMN proposal_id TEXT NOT NULL DEFAULT '';
ALTER TABLE kaizen_cycles ADD COLUMN claim_token TEXT NOT NULL DEFAULT '';
ALTER TABLE kaizen_cycles ADD COLUMN writer_epoch INTEGER NOT NULL DEFAULT 0;

-- 6. Deterministic, Zero-Orphan Quarantine Backfill for Pre-Existing Open/Cooldown Rows
--    Any pre-existing open/cooldown opportunity that is NOT a known auto-safe fix/opt with
--    non-empty target_paths is quarantined into kaizen_proposals and marked superseded
--    (terminal — unclaimable by both old and new workers!).
INSERT OR IGNORE INTO kaizen_proposals (
    id, project_slug, axis, playbook_key, category, pattern_id, title, description,
    rationale, acceptance_check, target_paths_json, evidence_json,
    base_sha, base_tree_sha, evidence_digest, scanner_version, classifier_version,
    expected_gain_pct, estimated_tokens, roi_score, fingerprint, root_cause_key,
    state, version, writer_epoch, created_at, updated_at
)
SELECT
    'kprop_bf_' || id,
    project_slug,
    axis,
    playbook_key,
    category,
    '',
    title,
    description,
    'Quarantined during Migration 037 for human governance review',
    '',
    target_paths_json,
    evidence_json,
    '',
    '',
    '',
    'migration-037',
    'gov-v1',
    expected_gain_pct,
    estimated_tokens,
    roi_score,
    COALESCE(NULLIF(fingerprint, ''), 'bf_' || id),
    root_cause_key,
    'pending_approval',
    1,
    37,
    created_at,
    strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
FROM kaizen_opportunities
WHERE status IN ('open', 'cooldown')
  AND (
      target_paths_json IN ('', '[]')
      OR category IN (
          'feature_proposal', 'capability_expansion', 'ux_enhancement',
          'cross_project_pattern_adoption', 'pattern_missing_fallback',
          'pattern_silent_drop', 'pattern_chrome_lifecycle',
          'pattern_mobile_parity', 'pattern_interaction_latency',
          'pattern_stale_deploy_guard', 'pattern_architecture_upgrade'
      )
      OR category LIKE 'pattern_%'
      OR category LIKE 'proposal_%'
      OR (
          category = 'critic_suggestion'
          AND (
              NOT json_valid(evidence_json)
              OR json_type(evidence_json, '$.raw_suggestion.source_path') != 'text'
              OR json_type(evidence_json, '$.raw_suggestion.symbol') != 'text'
              OR json_type(evidence_json, '$.raw_suggestion.rationale') != 'text'
              OR json_type(evidence_json, '$.raw_suggestion.acceptance_check') != 'text'
          )
      )
  );

-- Link every quarantined opportunity deterministically to its canonical proposal ID (even on duplicate fingerprints!)
UPDATE kaizen_opportunities
   SET governance_tier = 'proposal',
       approval_state = 'pending_approval',
       proposal_id = COALESCE(
           (SELECT p.id FROM kaizen_proposals p
             WHERE p.project_slug = kaizen_opportunities.project_slug
               AND p.fingerprint = COALESCE(NULLIF(kaizen_opportunities.fingerprint, ''), 'bf_' || kaizen_opportunities.id)
             LIMIT 1),
           ''
       ),
       status = 'superseded',
       cooldown_until = NULL,
       writer_epoch = 37,
       updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
 WHERE status IN ('open', 'cooldown')
   AND (
      target_paths_json IN ('', '[]')
      OR category IN (
          'feature_proposal', 'capability_expansion', 'ux_enhancement',
          'cross_project_pattern_adoption', 'pattern_missing_fallback',
          'pattern_silent_drop', 'pattern_chrome_lifecycle',
          'pattern_mobile_parity', 'pattern_interaction_latency',
          'pattern_stale_deploy_guard', 'pattern_architecture_upgrade'
      )
      OR category LIKE 'pattern_%'
      OR category LIKE 'proposal_%'
      OR (
          category = 'critic_suggestion'
          AND (
              NOT json_valid(evidence_json)
              OR json_type(evidence_json, '$.raw_suggestion.source_path') != 'text'
              OR json_type(evidence_json, '$.raw_suggestion.symbol') != 'text'
              OR json_type(evidence_json, '$.raw_suggestion.rationale') != 'text'
              OR json_type(evidence_json, '$.raw_suggestion.acceptance_check') != 'text'
          )
      )
   );

UPDATE kaizen_opportunities SET writer_epoch = 37 WHERE writer_epoch = 0;
UPDATE kaizen_cycles SET writer_epoch = 37 WHERE writer_epoch = 0;

-- 7. DB-Level Governance & Maintenance Fencing Triggers
CREATE TRIGGER IF NOT EXISTS trg_kaizen_opp_maintenance_insert
BEFORE INSERT ON kaizen_opportunities
WHEN EXISTS (SELECT 1 FROM kaizen_schema_epoch WHERE id = 'global' AND maintenance_mode = 1)
BEGIN
    SELECT RAISE(ABORT, 'kaizen_opportunities write blocked: database in maintenance_mode');
END;

CREATE TRIGGER IF NOT EXISTS trg_kaizen_opp_maintenance_update
BEFORE UPDATE ON kaizen_opportunities
WHEN EXISTS (SELECT 1 FROM kaizen_schema_epoch WHERE id = 'global' AND maintenance_mode = 1)
BEGIN
    SELECT RAISE(ABORT, 'kaizen_opportunities write blocked: database in maintenance_mode');
END;

CREATE TRIGGER IF NOT EXISTS trg_kaizen_prop_maintenance_insert
BEFORE INSERT ON kaizen_proposals
WHEN EXISTS (SELECT 1 FROM kaizen_schema_epoch WHERE id = 'global' AND maintenance_mode = 1)
BEGIN
    SELECT RAISE(ABORT, 'kaizen_proposals write blocked: database in maintenance_mode');
END;

CREATE TRIGGER IF NOT EXISTS trg_kaizen_prop_maintenance_update
BEFORE UPDATE ON kaizen_proposals
WHEN EXISTS (SELECT 1 FROM kaizen_schema_epoch WHERE id = 'global' AND maintenance_mode = 1)
BEGIN
    SELECT RAISE(ABORT, 'kaizen_proposals write blocked: database in maintenance_mode');
END;

CREATE TRIGGER IF NOT EXISTS trg_kaizen_cyc_maintenance_insert
BEFORE INSERT ON kaizen_cycles
WHEN EXISTS (SELECT 1 FROM kaizen_schema_epoch WHERE id = 'global' AND maintenance_mode = 1)
BEGIN
    SELECT RAISE(ABORT, 'kaizen_cycles write blocked: database in maintenance_mode');
END;

CREATE TRIGGER IF NOT EXISTS trg_kaizen_cyc_maintenance_update
BEFORE UPDATE ON kaizen_cycles
WHEN EXISTS (SELECT 1 FROM kaizen_schema_epoch WHERE id = 'global' AND maintenance_mode = 1)
BEGIN
    SELECT RAISE(ABORT, 'kaizen_cycles write blocked: database in maintenance_mode');
END;

-- Strict Writer Epoch Fence (enforced whenever strict_writer_epoch = 1)
CREATE TRIGGER IF NOT EXISTS trg_kaizen_opp_writer_epoch_insert
BEFORE INSERT ON kaizen_opportunities
WHEN EXISTS (
    SELECT 1 FROM kaizen_schema_epoch
     WHERE id = 'global' AND strict_writer_epoch = 1 AND NEW.writer_epoch < epoch
)
BEGIN
    SELECT RAISE(ABORT, 'stale writer_epoch rejected on kaizen_opportunities INSERT');
END;

CREATE TRIGGER IF NOT EXISTS trg_kaizen_opp_writer_epoch_update
BEFORE UPDATE ON kaizen_opportunities
WHEN EXISTS (
    SELECT 1 FROM kaizen_schema_epoch
     WHERE id = 'global' AND strict_writer_epoch = 1 AND NEW.writer_epoch < epoch
)
BEGIN
    SELECT RAISE(ABORT, 'stale writer_epoch rejected on kaizen_opportunities UPDATE');
END;

CREATE TRIGGER IF NOT EXISTS trg_kaizen_cyc_writer_epoch_insert
BEFORE INSERT ON kaizen_cycles
WHEN EXISTS (
    SELECT 1 FROM kaizen_schema_epoch
     WHERE id = 'global' AND strict_writer_epoch = 1 AND NEW.writer_epoch < epoch
)
BEGIN
    SELECT RAISE(ABORT, 'stale writer_epoch rejected on kaizen_cycles INSERT');
END;

CREATE TRIGGER IF NOT EXISTS trg_kaizen_cyc_writer_epoch_update
BEFORE UPDATE ON kaizen_cycles
WHEN EXISTS (
    SELECT 1 FROM kaizen_schema_epoch
     WHERE id = 'global' AND strict_writer_epoch = 1 AND NEW.writer_epoch < epoch
)
BEGIN
    SELECT RAISE(ABORT, 'stale writer_epoch rejected on kaizen_cycles UPDATE');
END;

-- Unapproved Proposal Hard-Block (INSERT and UPDATE) — strictly requires non-empty committed digest!
CREATE TRIGGER IF NOT EXISTS trg_kaizen_opp_block_unapproved_proposal_insert
BEFORE INSERT ON kaizen_opportunities
WHEN NEW.governance_tier = 'proposal'
  AND NEW.status IN ('open', 'running')
  AND (
      NEW.approval_state != 'approved'
      OR NEW.proposal_id = ''
      OR NEW.evidence_digest = ''
      OR NOT EXISTS (
          SELECT 1 FROM kaizen_proposals p
           WHERE p.id = NEW.proposal_id
             AND p.project_slug = NEW.project_slug
             AND p.state IN ('approved', 'promoted')
             AND p.evidence_digest != ''
             AND p.evidence_digest = NEW.evidence_digest
      )
  )
BEGIN
    SELECT RAISE(ABORT, 'unapproved or unlinked proposal cannot be inserted as open/running');
END;

CREATE TRIGGER IF NOT EXISTS trg_kaizen_opp_block_unapproved_proposal_update
BEFORE UPDATE OF status, governance_tier, approval_state, proposal_id, evidence_digest ON kaizen_opportunities
WHEN NEW.governance_tier = 'proposal'
  AND NEW.status IN ('open', 'running')
  AND (
      NEW.approval_state != 'approved'
      OR NEW.proposal_id = ''
      OR NEW.evidence_digest = ''
      OR NOT EXISTS (
          SELECT 1 FROM kaizen_proposals p
           WHERE p.id = NEW.proposal_id
             AND p.project_slug = NEW.project_slug
             AND p.state IN ('approved', 'promoted')
             AND p.evidence_digest != ''
             AND p.evidence_digest = NEW.evidence_digest
      )
  )
BEGIN
    SELECT RAISE(ABORT, 'unapproved or unlinked proposal cannot transition to open/running');
END;

-- Empty target_paths Hard-Block on Running Transition (applies to ALL categories including baseline_health_fix)
CREATE TRIGGER IF NOT EXISTS trg_kaizen_opp_block_empty_scope_running_insert
BEFORE INSERT ON kaizen_opportunities
WHEN NEW.status = 'running'
  AND TRIM(COALESCE(NEW.target_paths_json, '')) IN ('', '[]')
BEGIN
    SELECT RAISE(ABORT, 'opportunity with empty target_paths cannot enter running state');
END;

CREATE TRIGGER IF NOT EXISTS trg_kaizen_opp_block_empty_scope_running_update
BEFORE UPDATE OF status, target_paths_json ON kaizen_opportunities
WHEN NEW.status = 'running'
  AND TRIM(COALESCE(NEW.target_paths_json, '')) IN ('', '[]')
BEGIN
    SELECT RAISE(ABORT, 'opportunity with empty target_paths cannot transition to running state');
END;

-- Explicit Proposal-Only Categories Cannot Be Auto-Executed (INSERT and UPDATE)
CREATE TRIGGER IF NOT EXISTS trg_kaizen_opp_block_proposal_cat_as_auto_insert
BEFORE INSERT ON kaizen_opportunities
WHEN NEW.governance_tier = 'auto'
  AND NEW.status IN ('open', 'running')
  AND (
      NEW.category IN (
          'feature_proposal', 'capability_expansion', 'ux_enhancement',
          'cross_project_pattern_adoption', 'pattern_missing_fallback',
          'pattern_silent_drop', 'pattern_chrome_lifecycle',
          'pattern_mobile_parity', 'pattern_interaction_latency',
          'pattern_stale_deploy_guard', 'pattern_architecture_upgrade'
      )
      OR NEW.category LIKE 'pattern_%'
      OR NEW.category LIKE 'proposal_%'
  )
BEGIN
    SELECT RAISE(ABORT, 'proposal-only category cannot be inserted with governance_tier=auto');
END;

CREATE TRIGGER IF NOT EXISTS trg_kaizen_opp_block_proposal_cat_as_auto_update
BEFORE UPDATE OF status, governance_tier, category ON kaizen_opportunities
WHEN NEW.governance_tier = 'auto'
  AND NEW.status IN ('open', 'running')
  AND (
      NEW.category IN (
          'feature_proposal', 'capability_expansion', 'ux_enhancement',
          'cross_project_pattern_adoption', 'pattern_missing_fallback',
          'pattern_silent_drop', 'pattern_chrome_lifecycle',
          'pattern_mobile_parity', 'pattern_interaction_latency',
          'pattern_stale_deploy_guard', 'pattern_architecture_upgrade'
      )
      OR NEW.category LIKE 'pattern_%'
      OR NEW.category LIKE 'proposal_%'
  )
BEGIN
    SELECT RAISE(ABORT, 'proposal-only category cannot run with governance_tier=auto');
END;

-- 8. Knowledge Pipeline: Incremental Session Cursors, Aggregate Patterns & Retrieval Telemetry
CREATE TABLE IF NOT EXISTS knowledge_session_cursors (
    source_path     TEXT PRIMARY KEY,
    device_id       INTEGER NOT NULL DEFAULT 0,
    inode           INTEGER NOT NULL DEFAULT 0,
    file_size       INTEGER NOT NULL DEFAULT 0,
    byte_offset     INTEGER NOT NULL DEFAULT 0,
    prefix_sha256   TEXT NOT NULL DEFAULT '',
    processed_lines INTEGER NOT NULL DEFAULT 0,
    updated_at      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS knowledge_patterns (
    pattern_id             TEXT PRIMARY KEY,
    domain                 TEXT NOT NULL DEFAULT 'general',
    title                  TEXT NOT NULL,
    severity               TEXT NOT NULL DEFAULT 'medium' CHECK (severity IN ('critical', 'high', 'medium', 'low')),
    default_tier           TEXT NOT NULL DEFAULT 'proposal' CHECK (default_tier IN ('auto', 'proposal')),
    frequency              INTEGER NOT NULL DEFAULT 0,
    affected_projects_json TEXT NOT NULL DEFAULT '[]',
    summary                TEXT NOT NULL DEFAULT '',
    guidance_ref           TEXT NOT NULL DEFAULT '',
    last_seen_at           TEXT NOT NULL,
    updated_at             TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS knowledge_retrievals (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    project_slug     TEXT NOT NULL,
    surface          TEXT NOT NULL,
    doc_path         TEXT NOT NULL,
    doc_sha256       TEXT NOT NULL,
    kb_index_version TEXT NOT NULL,
    created_at       TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_knowledge_retrievals_proj_created
    ON knowledge_retrievals(project_slug, created_at DESC);
