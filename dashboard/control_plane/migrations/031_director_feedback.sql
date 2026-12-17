CREATE TABLE IF NOT EXISTS director_remediations (
    remediation_key TEXT PRIMARY KEY,
    cause_group_key TEXT NOT NULL,
    finding_id TEXT NOT NULL REFERENCES findings(id) ON DELETE CASCADE,
    target_path TEXT NOT NULL,
    evidence_json TEXT NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('pending_verification','stale','verified','pending_recheck','resolved','not_applicable')),
    opportunity_id TEXT UNIQUE REFERENCES kaizen_opportunities(id) ON DELETE SET NULL,
    recurrence_count INTEGER NOT NULL DEFAULT 0,
    verified_at TEXT,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_director_finding ON director_remediations(finding_id);
CREATE INDEX IF NOT EXISTS idx_director_prior ON kaizen_cycles(opportunity_id, created_at);
CREATE TABLE IF NOT EXISTS director_reflections (
    cause TEXT PRIMARY KEY, latest_cycle TEXT NOT NULL, baseline_json TEXT NOT NULL,
    opportunity_id TEXT REFERENCES kaizen_opportunities(id) ON DELETE SET NULL, created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS resource_evaluations (
    task_id TEXT NOT NULL, run_id TEXT NOT NULL, resource_id TEXT NOT NULL,
    decision TEXT NOT NULL CHECK(decision IN ('trial','rejected','applied','benefit','failed')),
    reason TEXT NOT NULL, recorded_at TEXT NOT NULL,
    PRIMARY KEY(task_id,run_id,resource_id,decision)
);

-- Retain signatures, not review text. Repeated scans of the same evidence are
-- observations, not separate failures. A new signature starts a new episode.
CREATE TABLE IF NOT EXISTS director_evidence_history (
    id INTEGER PRIMARY KEY, finding_id TEXT NOT NULL REFERENCES findings(id) ON DELETE CASCADE,
    signature TEXT NOT NULL, observations INTEGER NOT NULL DEFAULT 1,
    first_seen TEXT NOT NULL, last_seen TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_director_history ON director_evidence_history(finding_id,id);
INSERT INTO director_evidence_history(finding_id,signature,first_seen,last_seen)
    SELECT id,COALESCE(json_extract(evidence_json,'$.content_signature'),''),last_seen_at,last_seen_at
    FROM findings WHERE status IN ('open','linked') AND json_valid(evidence_json);
CREATE TRIGGER IF NOT EXISTS director_observe_insert AFTER INSERT ON findings
WHEN json_valid(NEW.evidence_json) BEGIN
    INSERT INTO director_evidence_history(finding_id,signature,first_seen,last_seen)
    VALUES(NEW.id,COALESCE(json_extract(NEW.evidence_json,'$.content_signature'),''),NEW.last_seen_at,NEW.last_seen_at);
END;
CREATE TRIGGER IF NOT EXISTS director_observe_update AFTER UPDATE OF evidence_json ON findings
WHEN json_valid(NEW.evidence_json) BEGIN
    UPDATE director_evidence_history SET observations=observations+1,last_seen=NEW.last_seen_at
      WHERE id=(SELECT max(id) FROM director_evidence_history WHERE finding_id=NEW.id)
        AND signature=COALESCE(json_extract(NEW.evidence_json,'$.content_signature'),'');
    INSERT INTO director_evidence_history(finding_id,signature,first_seen,last_seen)
      SELECT NEW.id,COALESCE(json_extract(NEW.evidence_json,'$.content_signature'),''),NEW.last_seen_at,NEW.last_seen_at
      WHERE changes()=0;
END;

-- Preserve custom operator goals.
UPDATE kaizen_director_state SET mission_goal='Bảo vệ baseline và ưu tiên sửa lỗi đã xác minh. Dùng dữ liệu vận hành để giảm retry, đo chi phí và hiệu quả trước khi tối ưu Director, chat, planning, build web, Mission, QA, quản lý tài nguyên và triển khai. Dùng phản hồi và số liệu thực tế. Chỉ áp dụng thay đổi đã kiểm chứng theo chính sách gộp và triển khai hiện hành.'
 WHERE id='global' AND mission_goal='Ưu tiên 1: Director tự tối ưu luồng cải tiến của chính mình (Meta-Kaizen), từ chọn việc, phân công và kiểm chứng đến phản biện, phục hồi lỗi và đo hiệu quả. Ưu tiên 2: tối ưu lõi SoftwareFactory và các luồng liên quan, gồm chat, planning, build web, Mission, QA, quản lý tài nguyên và triển khai. Dùng phản hồi và số liệu thực tế. Chỉ áp dụng thay đổi đã kiểm chứng theo chính sách gộp và triển khai hiện hành.';
