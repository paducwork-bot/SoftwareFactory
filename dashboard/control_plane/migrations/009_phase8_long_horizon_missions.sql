-- ============================================================================
-- SoftwareFactory Control Plane — Migration 009 (Phase 8: Long-Horizon Missions)
-- Autonomous Multi-Agent Loop Engine, Dynamic AI Organization, >80% Consensus
-- Council, Preflight Resource Requests, and REA Obligation Parity Ledger.
-- ============================================================================

CREATE TABLE IF NOT EXISTS missions (
    id                         TEXT PRIMARY KEY,
    playbook_key               TEXT NOT NULL DEFAULT 'website-reverse-engineer',
    title                      TEXT NOT NULL,
    target_url                 TEXT NOT NULL DEFAULT '',
    resolved_url               TEXT NOT NULL DEFAULT '',
    project_slug               TEXT NOT NULL DEFAULT '',
    workspace_path             TEXT NOT NULL DEFAULT '',
    chrome_profile             TEXT NOT NULL DEFAULT 'shared',

    status                     TEXT NOT NULL DEFAULT 'draft' CHECK (status IN (
                                   'draft', 'preflight', 'awaiting_resources',
                                   'org_provisioning', 'running', 'paused',
                                   'consensus_review', 'completed', 'failed', 'cancelled'
                               )),
    current_phase              TEXT NOT NULL DEFAULT 'preflight' CHECK (current_phase IN (
                                   'preflight', 'discovery_rea', 'org_bootstrap',
                                   'architecture_spec', 'build_loop', 'verify_compare',
                                   'consensus_gate', 'release_ready'
                               )),

    iteration_count            INTEGER NOT NULL DEFAULT 0,
    max_iterations             INTEGER NOT NULL DEFAULT 100,
    horizon_hours              INTEGER NOT NULL DEFAULT 168,
    target_parity_pct          REAL NOT NULL DEFAULT 99.0,
    consensus_threshold_pct    REAL NOT NULL DEFAULT 80.0,

    current_functional_parity  REAL NOT NULL DEFAULT 0.0,
    current_ux_parity          REAL NOT NULL DEFAULT 0.0,
    current_overall_parity     REAL NOT NULL DEFAULT 0.0,
    rea_coverage_pct           REAL NOT NULL DEFAULT 0.0,
    obligations_total          INTEGER NOT NULL DEFAULT 0,
    obligations_verified       INTEGER NOT NULL DEFAULT 0,
    clean_room_verified        INTEGER NOT NULL DEFAULT 1,

    no_progress_streak         INTEGER NOT NULL DEFAULT 0,
    max_no_progress_streak     INTEGER NOT NULL DEFAULT 5,
    total_tokens               INTEGER NOT NULL DEFAULT 0,
    estimated_cost_usd         REAL NOT NULL DEFAULT 0.0,

    config_json                TEXT NOT NULL DEFAULT '{}',
    preflight_json             TEXT NOT NULL DEFAULT '{}',
    summary_json               TEXT NOT NULL DEFAULT '{}',
    last_error                 TEXT NOT NULL DEFAULT '',

    started_at                 TEXT,
    deadline_at                TEXT,
    paused_at                  TEXT,
    completed_at               TEXT,
    created_at                 TEXT NOT NULL,
    updated_at                 TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_missions_status
    ON missions(status, updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_missions_playbook
    ON missions(playbook_key, created_at DESC);

CREATE TABLE IF NOT EXISTS mission_resource_requests (
    id                  TEXT PRIMARY KEY,
    mission_id          TEXT NOT NULL REFERENCES missions(id) ON DELETE CASCADE,
    kind                TEXT NOT NULL CHECK (kind IN (
                            'chrome_login', 'sample_media', 'credentials_note',
                            'captcha_handoff', 'architecture_clarification', 'external_asset'
                        )),
    severity            TEXT NOT NULL DEFAULT 'blocking' CHECK (severity IN ('blocking', 'optional')),
    title               TEXT NOT NULL,
    description         TEXT NOT NULL DEFAULT '',
    instructions        TEXT NOT NULL DEFAULT '',
    chrome_profile      TEXT NOT NULL DEFAULT '',
    target_url          TEXT NOT NULL DEFAULT '',
    auto_satisfied_from TEXT NOT NULL DEFAULT '',
    status              TEXT NOT NULL DEFAULT 'pending' CHECK (status IN (
                            'pending', 'fulfilled', 'auto_satisfied', 'dismissed'
                        )),
    user_response_json  TEXT NOT NULL DEFAULT '{}',
    created_at          TEXT NOT NULL,
    resolved_at         TEXT
);

CREATE INDEX IF NOT EXISTS idx_mreq_mission_status
    ON mission_resource_requests(mission_id, status, created_at ASC);

CREATE TABLE IF NOT EXISTS mission_agents (
    id                  TEXT PRIMARY KEY,
    mission_id          TEXT NOT NULL REFERENCES missions(id) ON DELETE CASCADE,
    role_key            TEXT NOT NULL,
    display_name        TEXT NOT NULL,
    department          TEXT NOT NULL DEFAULT 'engineering' CHECK (department IN (
                            'executive', 'leadership', 'reverse_engineering',
                            'engineering', 'verification', 'data_synth'
                        )),
    reports_to_agent_id TEXT,
    model_gateway       TEXT NOT NULL DEFAULT '',
    model_name          TEXT NOT NULL DEFAULT '',
    system_charter      TEXT NOT NULL DEFAULT '',
    voting_weight       REAL NOT NULL DEFAULT 1.0,
    can_vote            INTEGER NOT NULL DEFAULT 1,
    status              TEXT NOT NULL DEFAULT 'idle' CHECK (status IN (
                            'active', 'working', 'idle', 'retired', 'failed'
                        )),
    current_task        TEXT NOT NULL DEFAULT '',
    tasks_completed     INTEGER NOT NULL DEFAULT 0,
    last_run_id         TEXT NOT NULL DEFAULT '',
    created_at          TEXT NOT NULL,
    updated_at          TEXT NOT NULL,
    UNIQUE(mission_id, role_key)
);

CREATE INDEX IF NOT EXISTS idx_magents_mission
    ON mission_agents(mission_id, department, created_at ASC);

CREATE TABLE IF NOT EXISTS mission_iterations (
    id                    TEXT PRIMARY KEY,
    mission_id            TEXT NOT NULL REFERENCES missions(id) ON DELETE CASCADE,
    iteration_number      INTEGER NOT NULL,
    phase                 TEXT NOT NULL,
    objective             TEXT NOT NULL DEFAULT '',
    status                TEXT NOT NULL DEFAULT 'running' CHECK (status IN (
                              'running', 'verifying', 'voting', 'approved',
                              'rejected', 'blocked', 'failed', 'cancelled'
                          )),
    assigned_agents_json  TEXT NOT NULL DEFAULT '[]',
    work_summary          TEXT NOT NULL DEFAULT '',
    functional_parity_pct REAL NOT NULL DEFAULT 0.0,
    ux_parity_pct         REAL NOT NULL DEFAULT 0.0,
    overall_parity_pct    REAL NOT NULL DEFAULT 0.0,
    rea_coverage_pct      REAL NOT NULL DEFAULT 0.0,
    visual_diff_desktop   REAL NOT NULL DEFAULT 0.0,
    visual_diff_mobile    REAL NOT NULL DEFAULT 0.0,
    e2e_passed            INTEGER NOT NULL DEFAULT 0,
    e2e_total             INTEGER NOT NULL DEFAULT 0,
    clean_room_passed     INTEGER NOT NULL DEFAULT 1,
    consensus_score_pct   REAL NOT NULL DEFAULT 0.0,
    consensus_passed      INTEGER NOT NULL DEFAULT 0,
    gaps_json             TEXT NOT NULL DEFAULT '[]',
    artifacts_json        TEXT NOT NULL DEFAULT '{}',
    started_at            TEXT NOT NULL,
    completed_at          TEXT,
    UNIQUE(mission_id, iteration_number)
);

CREATE INDEX IF NOT EXISTS idx_miter_mission
    ON mission_iterations(mission_id, iteration_number DESC);

CREATE TABLE IF NOT EXISTS mission_consensus_votes (
    id               TEXT PRIMARY KEY,
    mission_id       TEXT NOT NULL REFERENCES missions(id) ON DELETE CASCADE,
    iteration_id     TEXT REFERENCES mission_iterations(id) ON DELETE CASCADE,
    proposal_type    TEXT NOT NULL CHECK (proposal_type IN (
                         'phase_gate', 'org_plan', 'iteration_accept', 'release_99_gate'
                     )),
    proposal_summary TEXT NOT NULL DEFAULT '',
    agent_id         TEXT REFERENCES mission_agents(id) ON DELETE SET NULL,
    agent_role       TEXT NOT NULL,
    model_gateway    TEXT NOT NULL DEFAULT '',
    vote             TEXT NOT NULL CHECK (vote IN ('approve', 'revise', 'reject', 'abstain')),
    confidence_pct   REAL NOT NULL DEFAULT 80.0,
    weight           REAL NOT NULL DEFAULT 1.0,
    rationale        TEXT NOT NULL DEFAULT '',
    findings_json    TEXT NOT NULL DEFAULT '[]',
    created_at       TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_mvotes_mission_iter
    ON mission_consensus_votes(mission_id, iteration_id, created_at ASC);

CREATE TABLE IF NOT EXISTS mission_obligations (
    id                    TEXT PRIMARY KEY,
    mission_id            TEXT NOT NULL REFERENCES missions(id) ON DELETE CASCADE,
    obligation_key        TEXT NOT NULL,
    category              TEXT NOT NULL CHECK (category IN (
                              'route', 'user_flow', 'api_contract', 'multi_user',
                              'ux_visual', 'clean_room', 'commercial'
                          )),
    title                 TEXT NOT NULL,
    source_evidence       TEXT NOT NULL DEFAULT '',
    status                TEXT NOT NULL DEFAULT 'discovered' CHECK (status IN (
                              'discovered', 'planned', 'implemented', 'verified', 'gap', 'blocked'
                          )),
    parity_score_pct      REAL NOT NULL DEFAULT 0.0,
    desktop_score_pct     REAL NOT NULL DEFAULT 0.0,
    mobile_score_pct      REAL NOT NULL DEFAULT 0.0,
    verified_by_iteration INTEGER NOT NULL DEFAULT 0,
    details_json          TEXT NOT NULL DEFAULT '{}',
    updated_at            TEXT NOT NULL,
    UNIQUE(mission_id, obligation_key)
);

CREATE INDEX IF NOT EXISTS idx_mobl_mission
    ON mission_obligations(mission_id, category, status);

CREATE TABLE IF NOT EXISTS mission_events (
    seq              INTEGER PRIMARY KEY AUTOINCREMENT,
    mission_id       TEXT NOT NULL REFERENCES missions(id) ON DELETE CASCADE,
    iteration_number INTEGER NOT NULL DEFAULT 0,
    agent_role       TEXT NOT NULL DEFAULT 'system',
    event_type       TEXT NOT NULL,
    severity         TEXT NOT NULL DEFAULT 'info' CHECK (severity IN ('info', 'warn', 'error', 'success')),
    message          TEXT NOT NULL,
    payload_json     TEXT NOT NULL DEFAULT '{}',
    created_at       TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_mevents_mission
    ON mission_events(mission_id, seq DESC);
