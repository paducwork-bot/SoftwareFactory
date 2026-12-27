-- =============================================================================
-- Migration 039: Revision-Scoped Reviews, Project Labs, Provenance,
--                Artifact Digests, Concurrency Fencing & Batch Idempotency
-- =============================================================================
-- Additive, non-destructive upgrade for GitHub Resource Intelligence v2:
--   1. `resource_review_revisions`: keys screening + license/host triage by
--      immutable `(repo, sha)` so pinned lab SHAs never clobber HEAD reviews.
--   2. `resource_reviews`: adds monotonic `writer_gen` CAS counter plus
--      separate transport-retry telemetry (`last_transport_error`, `retry_count`)
--      so transient 429/5xx errors preserve last-known-good evidence.
--   3. `project_lab_entries`: project-scoped lab state (`content-factory`, etc.)
--      isolated from global Factory Core slots and other projects, with
--      `removed_at` reconciliation when slugs leave `configs/lab-registry.json`.
--   4. `resource_provenance`: many-to-many provenance table replacing single
--      mutable source tags.
--   5. `resource_artifact_digests`: two-phase (`pending_sha256` -> `active_sha256`)
--      + monotonic `artifact_gen` CAS integrity store for external runtime docs.
--   6. `resource_batch_idempotency`: bounded 15-minute idempotency cache for
--      `POST /api/resources/ingest-batch`.
--   7. `github_candidates`: adds fail-closed `execution_policy` (`metadata_only`
--      by default; `track_a_sandbox` backfilled only for existing `direct_code`
--      with non-empty Factory Core `slot_key`) and `domain_tags_json`.

CREATE TABLE IF NOT EXISTS resource_review_revisions (
    repo                TEXT NOT NULL COLLATE NOCASE,
    sha                 TEXT NOT NULL,
    github_id           INTEGER,
    is_default_head     INTEGER NOT NULL DEFAULT 0 CHECK (is_default_head IN (0, 1)),
    pushed_at           TEXT NOT NULL DEFAULT '',
    checked_at          TEXT NOT NULL,
    decision            TEXT NOT NULL,
    policy_state        TEXT NOT NULL DEFAULT 'study_only' CHECK (policy_state IN (
                            'eligible', 'hard_exclusion', 'revalidation_required',
                            'operational_retry', 'study_only'
                        )),
    license_spdx        TEXT NOT NULL DEFAULT '',
    license_triage_json TEXT NOT NULL DEFAULT '{}',
    host_fit_json       TEXT NOT NULL DEFAULT '{}',
    evidence_json       TEXT NOT NULL DEFAULT '{}',
    ai_json             TEXT NOT NULL DEFAULT '{}',
    writer_gen          INTEGER NOT NULL DEFAULT 1,
    PRIMARY KEY (repo, sha)
);

CREATE INDEX IF NOT EXISTS idx_resource_review_revisions_checked
    ON resource_review_revisions (repo COLLATE NOCASE, checked_at DESC);

ALTER TABLE resource_reviews ADD COLUMN writer_gen INTEGER NOT NULL DEFAULT 0;
ALTER TABLE resource_reviews ADD COLUMN last_transport_error TEXT NOT NULL DEFAULT '';
ALTER TABLE resource_reviews ADD COLUMN retry_count INTEGER NOT NULL DEFAULT 0;

CREATE TABLE IF NOT EXISTS project_lab_entries (
    project_slug        TEXT NOT NULL,
    lab_slug            TEXT NOT NULL,
    canonical_repo      TEXT NOT NULL DEFAULT '' COLLATE NOCASE,
    github_id           INTEGER,
    repo_url            TEXT NOT NULL DEFAULT '',
    docs_url            TEXT NOT NULL DEFAULT '',
    pinned_sha          TEXT NOT NULL DEFAULT '',
    git_pin_status      TEXT NOT NULL DEFAULT 'unpinned_or_package_pin' CHECK (git_pin_status IN (
                            'verified_sha', 'unpinned_or_package_pin', 'local_archive'
                        )),
    pinned_digest_json  TEXT NOT NULL DEFAULT '{}',
    category            TEXT NOT NULL DEFAULT '',
    lab_status          TEXT NOT NULL DEFAULT 'queued',
    execution_mode      TEXT NOT NULL DEFAULT '',
    license_declared    TEXT NOT NULL DEFAULT '',
    notes_sanitized     TEXT NOT NULL DEFAULT '',
    source_sha256       TEXT NOT NULL DEFAULT '',
    synced_at           TEXT NOT NULL,
    removed_at          TEXT,
    PRIMARY KEY (project_slug, lab_slug)
);

CREATE INDEX IF NOT EXISTS idx_project_lab_entries_repo
    ON project_lab_entries (canonical_repo COLLATE NOCASE, project_slug, removed_at);

CREATE TABLE IF NOT EXISTS resource_provenance (
    repo          TEXT NOT NULL COLLATE NOCASE,
    source_kind   TEXT NOT NULL CHECK (source_kind IN (
                      'query_profile', 'slot_incumbent', 'user_intake',
                      'user_starred', 'manual_slot', 'project_lab',
                      'registry_scan', 'goal_finder', 'demand', 'on_demand', 'legacy_backfill'
                  )),
    project_slug  TEXT NOT NULL DEFAULT '',
    source_ref    TEXT NOT NULL DEFAULT '',
    first_seen_at TEXT NOT NULL,
    last_seen_at  TEXT NOT NULL,
    PRIMARY KEY (repo, source_kind, project_slug, source_ref)
);

CREATE INDEX IF NOT EXISTS idx_resource_provenance_project
    ON resource_provenance (project_slug, source_kind, repo COLLATE NOCASE);

CREATE TABLE IF NOT EXISTS resource_artifact_digests (
    artifact_path  TEXT PRIMARY KEY,
    artifact_gen   INTEGER NOT NULL DEFAULT 0,
    active_sha256  TEXT NOT NULL DEFAULT '',
    pending_sha256 TEXT,
    body_sha256    TEXT NOT NULL DEFAULT '',
    schema_version INTEGER NOT NULL DEFAULT 2,
    generated_at   TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS resource_batch_idempotency (
    idempotency_key TEXT PRIMARY KEY,
    request_hash    TEXT NOT NULL,
    response_json   TEXT NOT NULL,
    created_at      TEXT NOT NULL,
    expires_at      TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_resource_batch_idempotency_expires
    ON resource_batch_idempotency (expires_at);

ALTER TABLE github_candidates ADD COLUMN execution_policy TEXT NOT NULL DEFAULT 'metadata_only'
    CHECK (execution_policy IN ('track_a_sandbox', 'metadata_only'));
ALTER TABLE github_candidates ADD COLUMN domain_tags_json TEXT NOT NULL DEFAULT '[]';

-- Idempotent backfill: only existing Track A direct_code rows with a valid slot keep track_a_sandbox.
UPDATE github_candidates
   SET execution_policy = 'track_a_sandbox'
 WHERE track = 'direct_code' AND TRIM(COALESCE(slot_key, '')) != '';

-- Backfill existing pinned SHA reviews into `resource_review_revisions` without rewriting verdicts.
INSERT OR IGNORE INTO resource_review_revisions (
    repo, sha, github_id, is_default_head, pushed_at, checked_at,
    decision, policy_state, license_spdx, license_triage_json,
    host_fit_json, evidence_json, ai_json, writer_gen
)
SELECT
    repo,
    sha,
    CAST(json_extract(evidence_json, '$.github_id') AS INTEGER),
    1,
    pushed_at,
    checked_at,
    decision,
    CASE
        WHEN decision IN ('blocked', 'archived') THEN 'hard_exclusion'
        WHEN decision = 'license_review' THEN 'study_only'
        WHEN decision = 'incomplete' THEN 'operational_retry'
        WHEN decision = 'screened' AND julianday(checked_at) < julianday('now', '-7 days') THEN 'revalidation_required'
        ELSE 'eligible'
    END,
    COALESCE(json_extract(evidence_json, '$.license'), ''),
    COALESCE(json_extract(evidence_json, '$.license_triage'), '{}'),
    COALESCE(json_extract(evidence_json, '$.host_fit'), '{}'),
    evidence_json,
    ai_json,
    CASE WHEN writer_gen > 0 THEN writer_gen ELSE 1 END
FROM resource_reviews
WHERE length(sha) = 40;

UPDATE resource_reviews SET writer_gen = 1 WHERE writer_gen = 0;

-- Backfill provenance for existing candidates and slot incumbents.
INSERT OR IGNORE INTO resource_provenance (repo, source_kind, project_slug, source_ref, first_seen_at, last_seen_at)
SELECT
    lower(repo_full_name),
    CASE
        WHEN track = 'direct_code' AND TRIM(COALESCE(slot_key, '')) != '' THEN 'query_profile'
        ELSE 'legacy_backfill'
    END,
    'factory',
    COALESCE(slot_key, ''),
    created_at,
    last_seen_at
FROM github_candidates
WHERE TRIM(COALESCE(repo_full_name, '')) != '';

INSERT OR IGNORE INTO resource_provenance (repo, source_kind, project_slug, source_ref, first_seen_at, last_seen_at)
SELECT
    lower(resource_id),
    'slot_incumbent',
    'factory',
    slot_key,
    promoted_at,
    updated_at
FROM capability_slot_entries
WHERE repo_url != '' AND resource_id LIKE '%/%';
