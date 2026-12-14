"""Phase 2 Evidence-Based Proactive Observer — Read-Only Health & Finding Dedup (AC-15).

Reuses `scripts/factory_health.evaluate_project()` and `project-os/` artifacts directly
(zero duplicate scanner). Runs strictly READ-ONLY checks (`Observe` + `Diagnose`),
emitting deduplicated `findings` via atomic `GovernanceStore.upsert_finding()`.
"""

from __future__ import annotations

import hashlib
import json
import os
import sys
import time
from pathlib import Path
from typing import Any

_MODULE_REPO_ROOT = Path(__file__).resolve().parent.parent.parent
SF_ROOT = Path(os.environ.get("SF_ROOT") or _MODULE_REPO_ROOT)
if str(_MODULE_REPO_ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(_MODULE_REPO_ROOT / "scripts"))

import factory_health  # noqa: E402

from .db import ControlPlaneDB  # noqa: E402
from .governance_store import GovernanceStore  # noqa: E402
from .worktree_manager import run_git  # noqa: E402


OBSERVER_MANAGED_CATEGORIES: frozenset[str] = frozenset({
    "feature_map_invalid",
    "security_secret_tracked",
    "quality_gate_gap",
    "review_blocked",
    "review_needs_fix",
    "doc_stale",
})


def _fingerprint(*parts: str) -> str:
    raw = "|".join(str(p or "").strip() for p in parts)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


def detect_doc_staleness(project_dir: Path, *, stale_days: int = 14) -> list[dict[str, Any]]:
    """Detect stale `project-os/` documentation compared to recent git commit activity or age."""
    issues: list[dict[str, Any]] = []
    now = time.time()
    max_age_sec = stale_days * 86400

    # Check latest git commit timestamp if git repo exists
    latest_commit_ts: float | None = None
    git_root = project_dir if (project_dir / ".git").exists() else (project_dir / "app" if (project_dir / "app" / ".git").exists() else None)
    if git_root is not None:
        res = run_git(git_root, ["log", "-1", "--format=%ct"])
        if res.returncode == 0 and res.stdout.strip().isdigit():
            latest_commit_ts = float(res.stdout.strip())

    doc_targets = [
        project_dir / "project-os" / "current-state.md",
        project_dir / "project-os" / "architecture.md",
    ]
    for doc_p in doc_targets:
        rel = doc_p.relative_to(project_dir).as_posix()
        if not doc_p.is_file():
            issues.append({
                "path": rel,
                "reason": "missing_doc",
                "severity": "medium",
                "message": f"Required Project OS doc missing: {rel}",
            })
            continue
        mtime = doc_p.stat().st_mtime
        age_days = round((now - mtime) / 86400, 1)
        behind_git_days = round((latest_commit_ts - mtime) / 86400, 1) if latest_commit_ts and latest_commit_ts > mtime else 0.0
        if (now - mtime) > max_age_sec or behind_git_days > stale_days:
            issues.append({
                "path": rel,
                "reason": "stale_doc",
                "severity": "low",
                "age_days": age_days,
                "behind_git_days": behind_git_days,
                "message": f"{rel} has not been updated in {age_days}d (behind latest commit by {behind_git_days}d)",
            })
    return issues


class ProactiveObserver:
    """Runs read-only project health, feature-map, review, and doc-staleness checks."""

    def __init__(
        self,
        db: ControlPlaneDB,
        gov_store: GovernanceStore,
        *,
        sf_root: Path = SF_ROOT,
    ) -> None:
        self.db = db
        self.gov = gov_store
        self.sf_root = sf_root

    def manifest_projects(self) -> dict[str, Any]:
        return factory_health.parse_factory_manifest(self.sf_root).get("projects") or {}

    def observe_project(
        self,
        project_slug: str,
        *,
        trigger_source: str = "schedule",
        trigger_idempotency_key: str | None = None,
        stale_doc_days: int = 14,
        manifest_projects: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Run strictly read-only evidence collection and emit deduplicated Findings (AC-15)."""
        if project_slug == "factory":
            return {
                "ok": True,
                "skipped": True,
                "reason": "factory_root_project",
                "findings": [],
                "findings_created": 0,
                "findings_deduplicated": 0,
            }

        proj = self.db.get_project_by_slug(project_slug)
        if not proj:
            self.db.sync_projects_from_manifest(self.sf_root)
            proj = self.db.get_project_by_slug(project_slug)
        if not proj:
            raise ValueError(f"Unknown project: {project_slug}")

        policy = self.gov.get_or_create_project_policy(proj["project_id"])
        if not int(policy.get("autonomy_observe") or 0):
            return {
                "ok": True,
                "skipped": True,
                "reason": "autonomy_observe_disabled",
                "findings": [],
            }

        project_dir = Path(proj["canonical_path"])
        if not project_dir.is_dir():
            raise FileNotFoundError(f"Project directory not found: {project_dir}")

        health = factory_health.evaluate_project(
            self.sf_root,
            project_dir,
            manifest_projects=self.manifest_projects() if manifest_projects is None else manifest_projects,
            status_override=str(proj.get("status") or ""),
            include_disk=False,
        )

        emitted: list[dict[str, Any]] = []
        active_fps: set[str] = set()

        def _emit(
            *,
            category: str,
            severity: str,
            feature_id: str | None,
            fp_key: str,
            evidence: dict[str, Any],
        ) -> None:
            fp = _fingerprint(category, feature_id or "__project__", fp_key)
            active_fps.add(fp)
            idem = f"{trigger_idempotency_key}:{category}:{fp_key}" if trigger_idempotency_key else None
            res = self.gov.upsert_finding(
                project_id=proj["project_id"],
                feature_id=feature_id,
                trigger_source=trigger_source,
                category=category,
                severity=severity,
                evidence=evidence,
                fingerprint=fp,
                trigger_idempotency_key=idem,
            )
            emitted.append(res)

        # 1) Feature Map validation failures
        fmap = health.get("feature_map") or {}
        if fmap.get("valid") is False and fmap.get("error"):
            _emit(
                category="feature_map_invalid",
                severity="high",
                feature_id=None,
                fp_key=str(fmap["error"])[:120],
                evidence={"error": str(fmap["error"]), "source": "factory_health.feature_map"},
            )

        # 2) Git secret / hygiene findings
        if health.get("no_secrets_committed") is False:
            sec_msgs = [i["msg"] for i in (health.get("issues") or []) if "secret" in str(i.get("msg", "")).lower()]
            _emit(
                category="security_secret_tracked",
                severity="critical",
                feature_id=None,
                fp_key=(sec_msgs[0] if sec_msgs else "committed_secrets")[:120],
                evidence={"messages": sec_msgs, "source": "factory_health.git"},
            )

        # 3) Quality Gates G0-G4 gaps
        gates = health.get("gates") or {}
        for gate_name, gate_info in gates.items():
            if isinstance(gate_info, dict) and gate_info.get("ok") is False:
                failed_checks = [
                    {"id": c.get("id"), "label": c.get("label"), "detail": c.get("detail")}
                    for c in (gate_info.get("checks") or [])
                    if not c.get("pass")
                ]
                _emit(
                    category="quality_gate_gap",
                    severity="medium" if gate_name in ("G0", "G1") else "low",
                    feature_id=None,
                    fp_key=gate_name,
                    evidence={
                        "gate": gate_name,
                        "failed_checks": failed_checks[:10],
                        "health_score": health.get("health_score"),
                    },
                )

        # 4) Feature Review records marked blocked / needs_fix
        reviews_dir = project_dir / "project-os" / "verification" / "reviews"
        if reviews_dir.is_dir():
            for rev_file in sorted(reviews_dir.glob("*.review.json")):
                try:
                    rev = json.loads(rev_file.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError):
                    continue
                ar = rev.get("agentReview") or {}
                st = ar.get("status")
                fid = rev.get("featureId") or rev_file.stem.replace(".review", "")
                gates = ar.get("gates") or {}
                ar_findings = ar.get("findings") or []
                # Avoid false-positive noise from Phase 1 read-only reviews that passed H2/H3 with 0 findings (H1=null)
                is_clean_phase1_placeholder = (
                    st == "needs_fix"
                    and gates.get("h1DeterministicPass") is None
                    and gates.get("h2SecurityInvariants") is True
                    and gates.get("h3SourceIntegrity") is True
                    and len(ar_findings) == 0
                )
                if st in ("blocked", "needs_fix") and not is_clean_phase1_placeholder:
                    _emit(
                        category=f"review_{st}",
                        severity="high" if st == "blocked" else "medium",
                        feature_id=fid,
                        fp_key=f"{fid}:{st}",
                        evidence={
                            "feature_id": fid,
                            "review_status": st,
                            "score": ar.get("score"),
                            "summary": str(ar.get("summary") or "")[:300],
                            "findings_count": len(ar_findings),
                        },
                    )

        # 5) Documentation staleness (Project OS docs vs latest commits)
        for doc_issue in detect_doc_staleness(project_dir, stale_days=stale_doc_days):
            _emit(
                category="doc_stale",
                severity=doc_issue["severity"],
                feature_id=None,
                fp_key=f"{doc_issue['reason']}:{doc_issue['path']}",
                evidence=doc_issue,
            )

        # 6) Auto-resolve previously open observer-managed findings that passed cleanly on this scan
        resolved_ids: list[str] = []
        open_existing = self.gov.list_findings(project_id=proj["project_id"], status="open", limit=200)
        for fnd in open_existing:
            if fnd.get("category") not in OBSERVER_MANAGED_CATEGORIES:
                continue
            if str(fnd.get("fingerprint") or "") not in active_fps:
                self.gov.resolve_finding(str(fnd["id"]), status="resolved")
                resolved_ids.append(str(fnd["id"]))

        return {
            "ok": True,
            "project_slug": project_slug,
            "project_id": proj["project_id"],
            "health_score": health.get("health_score"),
            "health_status": health.get("health_status"),
            "findings_processed": len(emitted),
            "findings_created": sum(1 for x in emitted if x["created"]),
            "findings_deduplicated": sum(1 for x in emitted if x["deduplicated"]),
            "findings_resolved": len(resolved_ids),
            "resolved_finding_ids": resolved_ids,
            "findings": emitted,
        }
