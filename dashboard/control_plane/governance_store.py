"""Phase 2 Governance Persistence — Policies, Findings Dedup, Deliveries & Approvals (v4.0.1).

Covers:
  - Per-project Autonomy & Risk-Based Approval Policies (`project_policies`, AC-16)
  - Atomic Evidence-Based Finding Deduplication (`findings`, `uq_findings_active_fp`,
    `uq_findings_trigger_idem`, AC-15, P0 #6)
  - Normalized Feature Deliveries (`feature_deliveries` with `post_merge_verified_at`
    and `post_merge_verification_result_id`, P0 #5)
  - Immutable Diff-Hash Approvals (`approvals`, AC-22)
  - Daily Token & Cost Usage query for Budget Brake
"""

from __future__ import annotations

import json
import re
import sqlite3
from typing import Any

from .contracts import DiskHeadroomMode, new_id, utc_now_iso
from .db import ControlPlaneDB
from .docker_manager import sanitize_project_docker_policy

DEFAULT_HIGH_RISK_PATHS: list[str] = [
    "**/auth/**",
    "**/billing/**",
    "**/migrations/**",
    "**/*.sql",
    "wrangler.toml",
    ".github/**",
    "**/safety.md",
]

DEFAULT_RETENTION_POLICY: dict[str, Any] = {
    "raw_logs_days": 21,
    "prompt_days": 30,
    "resource_raw_days": 14,
    "auto_cleanup_worktree": True,
}

REVIEW_CONTENT_SIGNATURE_CATEGORIES: frozenset[str] = frozenset({
    "review_blocked",
    "review_needs_fix",
})

RESOURCE_DRIFT_CONTENT_SIGNATURE_CATEGORIES: frozenset[str] = frozenset({
    "resource_security_advisory",
    "resource_version_drift",
    "resource_archived",
    "resource_license_changed",
})

CONTENT_SIGNATURE_DEDUP_CATEGORIES: frozenset[str] = (
    REVIEW_CONTENT_SIGNATURE_CATEGORIES | RESOURCE_DRIFT_CONTENT_SIGNATURE_CATEGORIES
)

_CONTENT_SIGNATURE_RE = re.compile(r"^v[1-9][0-9]*:[0-9a-f]{16,128}$")


def _extract_valid_content_signature(evidence: dict[str, Any]) -> str | None:
    """Return a validated versioned content_signature from evidence, or None for legacy/absent callers."""
    if not isinstance(evidence, dict):
        return None
    raw = evidence.get("content_signature")
    if not isinstance(raw, str):
        return None
    sig = raw.strip()
    if not _CONTENT_SIGNATURE_RE.fullmatch(sig):
        return None
    return sig


def _parse_json_field(raw: str | None, fallback: Any, *, expected_type: type | None = None) -> Any:
    if not raw:
        return fallback
    try:
        parsed = json.loads(raw)
    except (TypeError, json.JSONDecodeError):
        return fallback
    if expected_type is not None and not isinstance(parsed, expected_type):
        return fallback
    return parsed


def _hydrate_policy(row: dict[str, Any]) -> dict[str, Any]:
    out = dict(row)
    out["allowed_adapters"] = _parse_json_field(row.get("allowed_adapters_json"), [], expected_type=list)
    out["maintenance_schedule_obj"] = _parse_json_field(row.get("maintenance_schedule"), {}, expected_type=dict)
    out["high_risk_paths"] = _parse_json_field(
        row.get("high_risk_paths_json"), list(DEFAULT_HIGH_RISK_PATHS), expected_type=list
    )
    out["allowed_repair_override_list"] = _parse_json_field(
        row.get("allowed_repair_override"), [], expected_type=list
    )
    out["resource_limits"] = _parse_json_field(row.get("resource_limits_json"), {}, expected_type=dict)
    out["retention_policy"] = {
        **DEFAULT_RETENTION_POLICY,
        **_parse_json_field(row.get("retention_policy_json"), {}, expected_type=dict),
    }
    env_net = _parse_json_field(row.get("env_network_policy_json"), {}, expected_type=dict)
    out["env_network_policy"] = env_net
    out["docker_policy"] = sanitize_project_docker_policy(env_net.get("docker"))
    return out


class GovernanceStore:
    """Data access layer for Phase 2 governance tables in `factory.db`."""

    def __init__(self, db: ControlPlaneDB) -> None:
        self.db = db

    # ── Project Policies (AC-16) ─────────────────────────────────────────────

    def get_or_create_project_policy(self, project_id: str) -> dict[str, Any]:
        # Fast read-only path first (avoids global BEGIN IMMEDIATE write lock on every policy read!)
        with self.db.connection() as conn:
            row = conn.execute(
                "SELECT * FROM project_policies WHERE project_id = ?", (project_id,)
            ).fetchone()
            if row:
                return _hydrate_policy(dict(row))
        with self.db.transaction(check_headroom=DiskHeadroomMode.FINALIZE_OR_CLEANUP) as conn:
            row = conn.execute(
                "SELECT * FROM project_policies WHERE project_id = ?", (project_id,)
            ).fetchone()
            if row:
                return _hydrate_policy(dict(row))
            now = utc_now_iso()
            conn.execute(
                """
                INSERT INTO project_policies(project_id, updated_at)
                VALUES (?, ?)
                """,
                (project_id, now),
            )
            created = conn.execute(
                "SELECT * FROM project_policies WHERE project_id = ?", (project_id,)
            ).fetchone()
            return _hydrate_policy(dict(created))

    def update_project_policy(self, project_id: str, patch: dict[str, Any]) -> dict[str, Any]:
        cur_policy = self.get_or_create_project_policy(project_id)

        allowed_scalar = {
            "default_adapter": str,
            "autonomy_observe": lambda v: int(bool(v)),
            "autonomy_diagnose": lambda v: int(bool(v)),
            "autonomy_repair": lambda v: int(bool(v)),
            "autonomy_integrate": lambda v: int(bool(v)),
            "approval_mode": str,
            "max_auto_merge_files": int,
            "max_auto_merge_lines": int,
            "max_repair_attempts": int,
            "daily_token_budget": lambda v: None if v is None or v == "" else int(v),
            "daily_cost_usd_budget": lambda v: None if v is None or v == "" else float(v),
        }
        json_map = {
            "allowed_adapters": ("allowed_adapters_json", list),
            "allowed_adapters_json": ("allowed_adapters_json", list),
            "maintenance_schedule": ("maintenance_schedule", dict),
            "high_risk_paths": ("high_risk_paths_json", list),
            "high_risk_paths_json": ("high_risk_paths_json", list),
            "allowed_repair_override": ("allowed_repair_override", list),
            "resource_limits": ("resource_limits_json", dict),
            "retention_policy": ("retention_policy_json", dict),
        }

        sets: list[str] = []
        vals: list[Any] = []
        for k, v in patch.items():
            if k in allowed_scalar:
                coerced = allowed_scalar[k](v)
                if k == "approval_mode" and coerced not in ("human_required", "auto_approve_low_risk"):
                    raise ValueError(f"Invalid approval_mode: {coerced!r}")
                if k in ("max_auto_merge_files", "max_auto_merge_lines", "max_repair_attempts") and coerced < 0:
                    raise ValueError(f"{k} must be >= 0")
                sets.append(f"{k} = ?")
                vals.append(coerced)
            elif k in json_map:
                col, expected_type = json_map[k]
                jstr = v if isinstance(v, str) else json.dumps(v, ensure_ascii=False)
                parsed = json.loads(jstr)
                if not isinstance(parsed, expected_type):
                    raise ValueError(
                        f"Policy field {k!r} must be a JSON {expected_type.__name__}, got {type(parsed).__name__}"
                    )
                sets.append(f"{col} = ?")
                vals.append(jstr)

        if "env_network_policy" in patch or "docker_policy" in patch:
            merged_env_net = dict(cur_policy.get("env_network_policy") or {})
            if "env_network_policy" in patch:
                raw_en = patch["env_network_policy"]
                parsed_en = json.loads(raw_en) if isinstance(raw_en, str) else raw_en
                if not isinstance(parsed_en, dict):
                    raise ValueError(
                        f"Policy field 'env_network_policy' must be a JSON dict, got {type(parsed_en).__name__}"
                    )
                existing_docker = merged_env_net.get("docker")
                merged_env_net = dict(parsed_en)
                if "docker" in merged_env_net:
                    merged_env_net["docker"] = sanitize_project_docker_policy(
                        merged_env_net["docker"], strict=True
                    )
                elif existing_docker is not None and "docker_policy" not in patch:
                    merged_env_net["docker"] = sanitize_project_docker_policy(existing_docker)
            if "docker_policy" in patch:
                raw_dp = patch["docker_policy"]
                parsed_dp = json.loads(raw_dp) if isinstance(raw_dp, str) else raw_dp
                merged_env_net["docker"] = sanitize_project_docker_policy(parsed_dp, strict=True)
            sets.append("env_network_policy_json = ?")
            vals.append(json.dumps(merged_env_net, ensure_ascii=False))

        if not sets:
            return self.get_or_create_project_policy(project_id)

        sets.append("updated_at = ?")
        vals.append(utc_now_iso())
        vals.append(project_id)

        with self.db.transaction(check_headroom=DiskHeadroomMode.FINALIZE_OR_CLEANUP) as conn:
            conn.execute(f"UPDATE project_policies SET {', '.join(sets)} WHERE project_id = ?", vals)
            row = conn.execute(
                "SELECT * FROM project_policies WHERE project_id = ?", (project_id,)
            ).fetchone()
            return _hydrate_policy(dict(row))

    # ── Findings Atomic Deduplication (AC-15, P0 #6) ─────────────────────────

    def upsert_finding(
        self,
        *,
        project_id: str,
        feature_id: str | None,
        trigger_source: str,
        category: str,
        severity: str,
        evidence: dict[str, Any],
        fingerprint: str,
        trigger_idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Atomically insert or deduplicate an evidence-backed Finding under BEGIN IMMEDIATE.

        Guarantees zero duplicate open/linked rows under concurrent triggers via both
        `uq_findings_trigger_idem` and `uq_findings_active_fp`.
        """
        if trigger_source not in ("event", "schedule", "manual"):
            raise ValueError(f"Invalid trigger_source: {trigger_source!r}")
        if severity not in ("critical", "high", "medium", "low"):
            raise ValueError(f"Invalid severity: {severity!r}")
        if not fingerprint or not fingerprint.strip():
            raise ValueError("Finding fingerprint is required")

        now = utc_now_iso()
        evidence_json = json.dumps(evidence, ensure_ascii=False)
        incoming_review_sig = (
            _extract_valid_content_signature(evidence)
            if category in CONTENT_SIGNATURE_DEDUP_CATEGORIES
            else None
        )
        fid = new_id("fnd")
        idem = (trigger_idempotency_key or "").strip() or None

        with self.db.transaction(check_headroom=DiskHeadroomMode.FINALIZE_OR_CLEANUP) as conn:
            # 1) Exact idempotency-key guard first (prevents double counting the exact same trigger event)
            if idem is not None:
                existing_idem = conn.execute(
                    """
                    SELECT * FROM findings
                     WHERE project_id = ? AND trigger_idempotency_key = ?
                    """,
                    (project_id, idem),
                ).fetchone()
                if existing_idem:
                    return {
                        "finding": dict(existing_idem),
                        "created": False,
                        "deduplicated": True,
                        "dedup_reason": "idempotency_key",
                    }

            # 2) Atomic UPSERT on partial unique index uq_findings_active_fp(project_id, fingerprint)
            #    WHERE status IN ('open', 'linked')
            #    For observer review findings carrying a valid versioned content_signature:
            #      - matching signature or one-time backfill of an unsigned legacy row keeps occurrence_count
            #      - changed signature increments occurrence_count by 1
            #    Legacy callers without content_signature and all non-review categories always increment.
            existing_active = conn.execute(
                """
                SELECT id FROM findings
                 WHERE project_id = ? AND fingerprint = ? AND status IN ('open', 'linked')
                """,
                (project_id, fingerprint),
            ).fetchone()

            conn.execute(
                """
                INSERT INTO findings(
                    id, project_id, feature_id, trigger_source, trigger_idempotency_key,
                    category, severity, evidence_json, fingerprint,
                    occurrence_count, status, work_item_id, created_at, last_seen_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1, 'open', NULL, ?, ?)
                ON CONFLICT(project_id, fingerprint) WHERE status IN ('open', 'linked')
                DO UPDATE SET
                    occurrence_count = CASE
                        WHEN ? IS NOT NULL
                         AND findings.category IN (
                             'review_blocked', 'review_needs_fix',
                             'resource_security_advisory', 'resource_version_drift',
                             'resource_archived', 'resource_license_changed'
                         )
                         AND excluded.category = findings.category
                         AND (
                             NOT json_valid(findings.evidence_json)
                             OR json_type(findings.evidence_json, '$.content_signature') IS NULL
                             OR json_type(findings.evidence_json, '$.content_signature') != 'text'
                             OR trim(json_extract(findings.evidence_json, '$.content_signature')) = ''
                             OR trim(json_extract(findings.evidence_json, '$.content_signature')) = ?
                         )
                        THEN findings.occurrence_count
                        ELSE findings.occurrence_count + 1
                    END,
                    last_seen_at = excluded.last_seen_at,
                    evidence_json = excluded.evidence_json,
                    severity = CASE
                        WHEN excluded.severity = 'critical' THEN 'critical'
                        WHEN findings.severity = 'critical' THEN 'critical'
                        WHEN excluded.severity = 'high' THEN 'high'
                        WHEN findings.severity = 'high' THEN 'high'
                        ELSE excluded.severity
                    END
                """,
                (
                    fid,
                    project_id,
                    feature_id,
                    trigger_source,
                    idem,
                    category,
                    severity,
                    evidence_json,
                    fingerprint,
                    now,
                    now,
                    incoming_review_sig,
                    incoming_review_sig,
                ),
            )
            row = conn.execute(
                """
                SELECT * FROM findings
                 WHERE project_id = ? AND fingerprint = ? AND status IN ('open', 'linked')
                """,
                (project_id, fingerprint),
            ).fetchone()
            created = existing_active is None
            return {
                "finding": dict(row),
                "created": created,
                "deduplicated": not created,
                "dedup_reason": "" if created else "active_fingerprint",
            }

    def count_open_findings(self, *, active_only: bool = False) -> int:
        """Use the status index, independent of pagination and evidence size."""
        with self.db.connection() as conn:
            if active_only:
                return conn.execute(
                    """
                    SELECT COUNT(*)
                      FROM findings f
                      JOIN projects_ref p ON p.project_id = f.project_id
                     WHERE f.status = 'open' AND p.status = 'active'
                    """
                ).fetchone()[0]
            return conn.execute("SELECT COUNT(*) FROM findings WHERE status = 'open'").fetchone()[0]

    def suppress_inactive_project_findings(self) -> dict[str, Any]:
        """Suppress lingering open unlinked findings for paused/archived projects while preserving history."""
        now = utc_now_iso()
        with self.db.transaction(check_headroom=DiskHeadroomMode.FINALIZE_OR_CLEANUP) as conn:
            rows = conn.execute(
                """
                SELECT f.id, p.slug AS project_slug, p.status AS project_status, f.category
                  FROM findings f
                  JOIN projects_ref p ON p.project_id = f.project_id
                 WHERE f.status = 'open'
                   AND f.work_item_id IS NULL
                   AND p.status != 'active'
                """
            ).fetchall()
            suppressed_ids = [str(r["id"]) for r in rows]
            if suppressed_ids:
                for i in range(0, len(suppressed_ids), 400):
                    chunk = suppressed_ids[i : i + 400]
                    ph = ",".join("?" for _ in chunk)
                    conn.execute(
                        f"UPDATE findings SET status = 'dismissed', resolved_at = ? WHERE id IN ({ph}) AND status = 'open'",
                        [now, *chunk],
                    )
        return {
            "suppressed_count": len(suppressed_ids),
            "suppressed_ids": suppressed_ids,
        }

    def list_eligible_repair_findings(
        self,
        *,
        project_id: str | None = None,
        categories: tuple[str, ...] = ("review_needs_fix", "review_blocked"),
        include_project_scoped: bool = False,
        verified_ids: list[str] | None = None,
        limit: int = 10,
    ) -> list[dict[str, Any]]:
        """Select actionable open findings strictly on active projects, applying eligibility & dedup BEFORE LIMIT."""
        cats = tuple(str(c).strip() for c in categories if str(c).strip())
        if not cats:
            return []
        clauses: list[str] = [
            "p.status = 'active'",
            "p.slug != 'factory'",
            "f.status = 'open'",
            "f.work_item_id IS NULL",
            f"f.category IN ({','.join('?' for _ in cats)})",
        ]
        params: list[Any] = list(cats)
        if verified_ids is not None:
            clauses.append("f.id IN (SELECT value FROM json_each(?))")
            params.append(json.dumps(verified_ids))
            clauses.append("""EXISTS (SELECT 1 FROM director_remediations r WHERE r.finding_id=f.id
                              AND r.state='verified' AND r.evidence_json=f.evidence_json)""")
        if project_id:
            clauses.append("f.project_id = ?")
            params.append(project_id)
        if include_project_scoped:
            clauses.append(
                "((f.feature_id IS NOT NULL AND trim(f.feature_id) != '') "
                "OR f.category IN ('resource_security_advisory', 'resource_version_drift'))"
            )
        else:
            clauses.append("(f.feature_id IS NOT NULL AND trim(f.feature_id) != '')")

        # Prevent duplicate work items for the same finding, same (project_id, fingerprint), or active feature fix
        clauses.append(
            """
            NOT EXISTS (
                SELECT 1
                  FROM work_items w
                  LEFT JOIN findings wf ON wf.id = w.finding_id
                 WHERE w.project_id = f.project_id
                   AND w.status IN ('todo', 'in_progress', 'awaiting_approval', 'deferred_clean_merge')
                   AND (
                       w.finding_id = f.id
                       OR (wf.fingerprint IS NOT NULL AND wf.fingerprint = f.fingerprint)
                       OR (
                           f.feature_id IS NOT NULL
                           AND trim(f.feature_id) != ''
                           AND w.feature_id = f.feature_id
                           AND w.execution_profile IN ('fix', 'build')
                       )
                   )
            )
            """
        )
        where = " AND ".join(clauses)
        params.append(max(1, min(200, int(limit))))
        with self.db.connection() as conn:
            rows = conn.execute(
                f"""
                SELECT f.*, p.slug AS project_slug, p.status AS project_status
                  FROM findings f
                  JOIN projects_ref p ON p.project_id = f.project_id
                 WHERE {where}
                 ORDER BY
                    CASE f.severity
                        WHEN 'critical' THEN 4
                        WHEN 'high' THEN 3
                        WHEN 'medium' THEN 2
                        ELSE 1
                    END DESC,
                    f.last_seen_at DESC
                 LIMIT ?
                """,
                params,
            ).fetchall()
            out: list[dict[str, Any]] = []
            seen_fp: set[tuple[str, str]] = set()
            for r in rows:
                d = dict(r)
                fp_key = (str(d.get("project_id") or ""), str(d.get("fingerprint") or ""))
                if fp_key in seen_fp:
                    continue
                seen_fp.add(fp_key)
                d["evidence"] = _parse_json_field(d.get("evidence_json"), {})
                out.append(d)
            return out

    def list_findings(
        self,
        *,
        project_id: str | None = None,
        feature_id: str | None = None,
        status: str | None = None,
        active_only: bool = False,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if active_only:
            clauses.append("p.status = 'active'")
        if project_id:
            clauses.append("f.project_id = ?")
            params.append(project_id)
        if feature_id:
            clauses.append("f.feature_id = ?")
            params.append(feature_id)
        if status:
            clauses.append("f.status = ?")
            params.append(status)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(max(1, min(500, int(limit))))
        with self.db.connection() as conn:
            rows = conn.execute(
                f"""
                SELECT f.*, p.slug AS project_slug
                  FROM findings f
                  JOIN projects_ref p ON p.project_id = f.project_id
                  {where}
                 ORDER BY f.last_seen_at DESC
                 LIMIT ?
                """,
                params,
            ).fetchall()
            out = []
            for r in rows:
                d = dict(r)
                d["evidence"] = _parse_json_field(d.get("evidence_json"), {})
                out.append(d)
            return out

    def link_finding_to_work_item(self, finding_id: str, work_item_id: str) -> dict[str, Any]:
        now = utc_now_iso()
        with self.db.transaction(check_headroom=DiskHeadroomMode.FINALIZE_OR_CLEANUP) as conn:
            conn.execute(
                """
                UPDATE findings
                   SET status = 'linked', work_item_id = ?, last_seen_at = ?
                 WHERE id = ? AND status IN ('open', 'linked')
                """,
                (work_item_id, now, finding_id),
            )
            row = conn.execute("SELECT * FROM findings WHERE id = ?", (finding_id,)).fetchone()
            if not row:
                raise ValueError(f"Finding not found: {finding_id}")
            return dict(row)

    def resolve_finding(self, finding_id: str, *, status: str = "resolved") -> dict[str, Any]:
        if status not in ("resolved", "dismissed"):
            raise ValueError(f"Invalid terminal finding status: {status!r}")
        now = utc_now_iso()
        with self.db.transaction(check_headroom=DiskHeadroomMode.FINALIZE_OR_CLEANUP) as conn:
            conn.execute(
                "UPDATE findings SET status = ?, resolved_at = ?, last_seen_at = ? WHERE id = ?",
                (status, now, now, finding_id),
            )
            row = conn.execute("SELECT * FROM findings WHERE id = ?", (finding_id,)).fetchone()
            if not row:
                raise ValueError(f"Finding not found: {finding_id}")
            return dict(row)

    # ── Feature Deliveries (P0 #5 KPI Normalization) ─────────────────────────

    def create_feature_delivery(self, *, project_id: str, feature_id: str) -> dict[str, Any]:
        did = new_id("deliv")
        now = utc_now_iso()
        with self.db.transaction(check_headroom=DiskHeadroomMode.NEW_RUN) as conn:
            conn.execute(
                """
                INSERT INTO feature_deliveries(
                    id, project_id, feature_id, status, post_merge_verified,
                    created_at, updated_at
                ) VALUES (?, ?, ?, 'in_progress', 0, ?, ?)
                """,
                (did, project_id, feature_id, now, now),
            )
            row = conn.execute("SELECT * FROM feature_deliveries WHERE id = ?", (did,)).fetchone()
            return dict(row)

    def get_active_or_create_delivery(self, *, project_id: str, feature_id: str) -> dict[str, Any]:
        with self.db.transaction(check_headroom=DiskHeadroomMode.NEW_RUN) as conn:
            row = conn.execute(
                """
                SELECT * FROM feature_deliveries
                 WHERE project_id = ? AND feature_id = ? AND status = 'in_progress'
                 ORDER BY created_at DESC LIMIT 1
                """,
                (project_id, feature_id),
            ).fetchone()
            if row:
                return dict(row)
            did = new_id("deliv")
            now = utc_now_iso()
            conn.execute(
                """
                INSERT INTO feature_deliveries(
                    id, project_id, feature_id, status, post_merge_verified,
                    created_at, updated_at
                ) VALUES (?, ?, ?, 'in_progress', 0, ?, ?)
                """,
                (did, project_id, feature_id, now, now),
            )
            created = conn.execute("SELECT * FROM feature_deliveries WHERE id = ?", (did,)).fetchone()
            return dict(created)

    def get_delivery(self, delivery_id: str) -> dict[str, Any] | None:
        with self.db.connection() as conn:
            row = conn.execute("SELECT * FROM feature_deliveries WHERE id = ?", (delivery_id,)).fetchone()
            return dict(row) if row else None

    def mark_delivery_merged(
        self,
        delivery_id: str,
        *,
        post_merge_verified: bool,
        post_merge_verification_result_id: str | None = None,
        merged_at: str | None = None,
        post_merge_verified_at: str | None = None,
    ) -> dict[str, Any]:
        now = utc_now_iso()
        m_at = merged_at or now
        pm_at = (post_merge_verified_at or now) if post_merge_verified else None
        with self.db.transaction(check_headroom=DiskHeadroomMode.FINALIZE_OR_CLEANUP) as conn:
            conn.execute(
                """
                UPDATE feature_deliveries
                   SET status = 'merged',
                       merged_at = COALESCE(merged_at, ?),
                       post_merge_verified = ?,
                       post_merge_verified_at = ?,
                       post_merge_verification_result_id = ?,
                       updated_at = ?
                 WHERE id = ?
                """,
                (
                    m_at,
                    int(bool(post_merge_verified)),
                    pm_at,
                    post_merge_verification_result_id,
                    now,
                    delivery_id,
                ),
            )
            row = conn.execute("SELECT * FROM feature_deliveries WHERE id = ?", (delivery_id,)).fetchone()
            if not row:
                raise ValueError(f"Delivery not found: {delivery_id}")
            return dict(row)

    def mark_delivery_exported(self, delivery_id: str) -> dict[str, Any]:
        """Mark delivery as exported branch (explicitly NOT merged / NOT post_merge_verified)."""
        now = utc_now_iso()
        with self.db.transaction(check_headroom=DiskHeadroomMode.FINALIZE_OR_CLEANUP) as conn:
            conn.execute(
                """
                UPDATE feature_deliveries
                   SET status = 'exported',
                       post_merge_verified = 0,
                       post_merge_verified_at = NULL,
                       updated_at = ?
                 WHERE id = ?
                """,
                (now, delivery_id),
            )
            row = conn.execute("SELECT * FROM feature_deliveries WHERE id = ?", (delivery_id,)).fetchone()
            if not row:
                raise ValueError(f"Delivery not found: {delivery_id}")
            return dict(row)

    def mark_delivery_abandoned(self, delivery_id: str) -> dict[str, Any]:
        now = utc_now_iso()
        with self.db.transaction(check_headroom=DiskHeadroomMode.FINALIZE_OR_CLEANUP) as conn:
            conn.execute(
                "UPDATE feature_deliveries SET status = 'abandoned', updated_at = ? WHERE id = ?",
                (now, delivery_id),
            )
            row = conn.execute("SELECT * FROM feature_deliveries WHERE id = ?", (delivery_id,)).fetchone()
            if not row:
                raise ValueError(f"Delivery not found: {delivery_id}")
            return dict(row)

    # ── Approvals & Human Interventions (AC-22) ──────────────────────────────

    def record_approval(
        self,
        *,
        run_id: str,
        work_item_id: str,
        verification_result_id: str,
        action: str,
        actor: str,
        diff_hash: str,
        base_commit: str,
        head_commit: str,
        risk_evaluation: dict[str, Any] | None = None,
        reason: str = "",
        target_branch: str | None = None,
        resulting_commit: str | None = None,
        invalidated_at: str | None = None,
        invalidation_reason: str | None = None,
    ) -> dict[str, Any]:
        aid = new_id("appr")
        now = utc_now_iso()
        with self.db.transaction(check_headroom=DiskHeadroomMode.FINALIZE_OR_CLEANUP) as conn:
            conn.execute(
                """
                INSERT INTO approvals(
                    id, run_id, work_item_id, verification_result_id,
                    action, actor, diff_hash, base_commit, head_commit,
                    invalidated_at, invalidation_reason, risk_evaluation_json,
                    reason, target_branch, resulting_commit, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    aid,
                    run_id,
                    work_item_id,
                    verification_result_id,
                    action,
                    actor,
                    diff_hash,
                    base_commit,
                    head_commit,
                    invalidated_at,
                    invalidation_reason,
                    json.dumps(risk_evaluation or {}, ensure_ascii=False),
                    reason,
                    target_branch,
                    resulting_commit,
                    now,
                ),
            )
            self.db._append_event_in_txn(
                conn,
                run_id,
                "approval",
                {
                    "approval_id": aid,
                    "action": action,
                    "actor": actor,
                    "diff_hash": diff_hash[:16],
                    "invalidated": bool(invalidated_at),
                    "target_branch": target_branch,
                    "resulting_commit": resulting_commit,
                    "reason": reason[:200],
                },
            )
            row = conn.execute("SELECT * FROM approvals WHERE id = ?", (aid,)).fetchone()
            return dict(row)

    def invalidate_run_approvals(self, run_id: str, *, reason: str) -> int:
        now = utc_now_iso()
        with self.db.transaction(check_headroom=DiskHeadroomMode.FINALIZE_OR_CLEANUP) as conn:
            res = conn.execute(
                """
                UPDATE approvals
                   SET invalidated_at = ?, invalidation_reason = ?
                 WHERE run_id = ? AND invalidated_at IS NULL
                """,
                (now, reason, run_id),
            )
            self.db._append_event_in_txn(
                conn,
                run_id,
                "warning",
                {"code": "approval_invalidated", "reason": reason, "count": int(res.rowcount)},
            )
            return int(res.rowcount)

    def list_approvals(self, run_id: str) -> list[dict[str, Any]]:
        with self.db.connection() as conn:
            rows = conn.execute(
                "SELECT * FROM approvals WHERE run_id = ? ORDER BY created_at DESC",
                (run_id,),
            ).fetchall()
            return [dict(r) for r in rows]

    def increment_human_interventions(self, work_item_id: str, delta: int = 1) -> int:
        now = utc_now_iso()
        with self.db.transaction(check_headroom=DiskHeadroomMode.FINALIZE_OR_CLEANUP) as conn:
            conn.execute(
                """
                UPDATE work_items
                   SET human_interventions_count = human_interventions_count + ?,
                       updated_at = ?
                 WHERE id = ?
                """,
                (int(delta), now, work_item_id),
            )
            row = conn.execute(
                "SELECT human_interventions_count FROM work_items WHERE id = ?",
                (work_item_id,),
            ).fetchone()
            return int(row["human_interventions_count"]) if row else 0

    # ── Daily Budget Accounting ──────────────────────────────────────────────

    def get_project_daily_usage(self, project_id: str, *, day_utc: str | None = None) -> dict[str, Any]:
        day = day_utc or utc_now_iso()[:10]
        day_start = f"{day}T00:00:00"
        day_end = f"{day}T99:99:99"
        with self.db.connection() as conn:
            row = conn.execute(
                """
                SELECT
                    COUNT(*) AS runs_count,
                    COALESCE(SUM(COALESCE(total_tokens, COALESCE(input_tokens, 0) + COALESCE(output_tokens, 0))), 0) AS total_tokens,
                    COALESCE(SUM(COALESCE(cost_usd, 0.0)), 0.0) AS cost_usd
                  FROM runs
                 WHERE project_id = ? AND created_at >= ? AND created_at <= ?
                """,
                (project_id, day_start, day_end),
            ).fetchone()
            return {
                "project_id": project_id,
                "day_utc": day,
                "runs_count": int(row["runs_count"] or 0),
                "total_tokens": int(row["total_tokens"] or 0),
                "cost_usd": round(float(row["cost_usd"] or 0.0), 6),
            }
