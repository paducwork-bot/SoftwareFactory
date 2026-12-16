"""Phase 2 Evidence-Based Proactive Observer — Read-Only Health & Finding Dedup (AC-15).

Reuses `scripts/factory_health.evaluate_project()` and `project-os/` artifacts directly
(zero duplicate scanner). Runs strictly READ-ONLY checks (`Observe` + `Diagnose`),
emitting deduplicated `findings` via atomic `GovernanceStore.upsert_finding()`.
"""

from __future__ import annotations

import hashlib
import json
import logging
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

logger = logging.getLogger(__name__)


OBSERVER_MANAGED_CATEGORIES: frozenset[str] = frozenset({
    "feature_map_invalid",
    "security_secret_tracked",
    "quality_gate_gap",
    "review_blocked",
    "review_needs_fix",
    "doc_stale",
})

REVIEW_FINDING_CATEGORIES: frozenset[str] = frozenset({
    "review_blocked",
    "review_needs_fix",
})

REVIEW_CONTENT_SIGNATURE_VERSION = "v1"

_VOLATILE_REVIEW_KEYS: frozenset[str] = frozenset({
    "timestamp",
    "createdAt",
    "created_at",
    "updatedAt",
    "updated_at",
    "lastRunAt",
    "last_run_at",
    "observedAt",
    "observed_at",
    "scannedAt",
    "scanned_at",
    "runId",
    "run_id",
})


def _fingerprint(*parts: str) -> str:
    raw = "|".join(str(p or "").strip() for p in parts)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


def _normalize_review_value(value: Any) -> Any:
    """Strip volatile metadata keys while preserving list order and meaningful values."""
    if isinstance(value, dict):
        return {
            str(k): _normalize_review_value(v)
            for k, v in value.items()
            if str(k) not in _VOLATILE_REVIEW_KEYS
        }
    if isinstance(value, list):
        return [_normalize_review_value(item) for item in value]
    return value


def build_review_content_signature(
    status: str,
    gates: dict[str, Any] | None,
    findings: list[Any] | None,
) -> str:
    """Compute a deterministic, versioned SHA-256 signature from meaningful review content only."""
    payload = {
        "v": 1,
        "status": str(status or "").strip(),
        "gates": _normalize_review_value(gates if isinstance(gates, dict) else {}),
        "findings": _normalize_review_value(findings if isinstance(findings, list) else []),
    }
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    return f"{REVIEW_CONTENT_SIGNATURE_VERSION}:{digest}"


def _combine_review_content_signatures(signatures: list[str]) -> str:
    """Deterministically combine signatures when multiple review files map to one (featureId, status)."""
    unique = sorted(set(signatures))
    if len(unique) == 1:
        return unique[0]
    canonical = json.dumps(
        {"v": 1, "sources": unique},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    return f"{REVIEW_CONTENT_SIGNATURE_VERSION}:{digest}"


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

        proj_status = str(proj.get("status") or "").strip().lower()
        if proj_status != "active":
            self.gov.suppress_inactive_project_findings()
            return {
                "ok": True,
                "skipped": True,
                "reason": f"project_{proj_status or 'inactive'}",
                "project_slug": project_slug,
                "project_id": proj["project_id"],
                "findings": [],
                "findings_created": 0,
                "findings_deduplicated": 0,
                "findings_resolved": 0,
            }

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
        review_scan_unscoped_incomplete = False
        incomplete_review_groups: set[tuple[str, str]] = set()
        review_groups: dict[tuple[str, str], list[dict[str, Any]]] = {}

        review_files: list[Path] = []
        try:
            dir_entries = list(reviews_dir.iterdir())
        except FileNotFoundError as exc:
            try:
                is_broken_symlink = reviews_dir.is_symlink()
            except OSError:
                is_broken_symlink = True
            if is_broken_symlink:
                review_scan_unscoped_incomplete = True
                logger.warning(
                    "ProactiveObserver[%s]: review directory %s is an unresolvable symlink (%s: %s)",
                    project_slug,
                    reviews_dir,
                    type(exc).__name__,
                    exc,
                )
            dir_entries = []
        except OSError as exc:
            review_scan_unscoped_incomplete = True
            dir_entries = []
            logger.warning(
                "ProactiveObserver[%s]: failed to list review directory %s (%s: %s)",
                project_slug,
                reviews_dir,
                type(exc).__name__,
                exc,
            )

        if dir_entries:
            review_files = sorted(
                entry for entry in dir_entries if entry.name.endswith(".review.json")
            )

        def _mark_review_file_invalid(
            rev_file: Path,
            reason: str,
            *,
            scoped_fid: str | None = None,
            scoped_status: str | None = None,
        ) -> None:
            nonlocal review_scan_unscoped_incomplete
            logger.warning(
                "ProactiveObserver[%s]: skipping invalid review file %s (%s)",
                project_slug,
                rev_file,
                reason,
            )
            if scoped_fid:
                if scoped_status in ("blocked", "needs_fix"):
                    incomplete_review_groups.add((scoped_fid, scoped_status))
                else:
                    incomplete_review_groups.add((scoped_fid, "blocked"))
                    incomplete_review_groups.add((scoped_fid, "needs_fix"))
            else:
                review_scan_unscoped_incomplete = True

        for rev_file in review_files:
            try:
                rev = json.loads(rev_file.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
                _mark_review_file_invalid(rev_file, f"{type(exc).__name__}: {exc}")
                continue
            if not isinstance(rev, dict):
                _mark_review_file_invalid(rev_file, f"root must be JSON object, got {type(rev).__name__}")
                continue
            raw_fid = rev.get("featureId")
            if raw_fid is not None and not isinstance(raw_fid, str):
                _mark_review_file_invalid(rev_file, f"featureId must be string, got {type(raw_fid).__name__}")
                continue
            explicit_fid = raw_fid.strip() if isinstance(raw_fid, str) and raw_fid.strip() else None

            raw_ar = rev.get("agentReview")
            if raw_ar is not None and not isinstance(raw_ar, dict):
                _mark_review_file_invalid(
                    rev_file,
                    f"agentReview must be object, got {type(raw_ar).__name__}",
                    scoped_fid=explicit_fid,
                )
                continue
            ar = raw_ar or {}
            st = ar.get("status")
            if st is not None and not isinstance(st, str):
                _mark_review_file_invalid(
                    rev_file,
                    f"agentReview.status must be string, got {type(st).__name__}",
                    scoped_fid=explicit_fid,
                )
                continue
            raw_gates = ar.get("gates")
            if raw_gates is not None and not isinstance(raw_gates, dict):
                _mark_review_file_invalid(
                    rev_file,
                    f"agentReview.gates must be object, got {type(raw_gates).__name__}",
                    scoped_fid=explicit_fid,
                    scoped_status=st,
                )
                continue
            raw_findings = ar.get("findings")
            if raw_findings is not None and not isinstance(raw_findings, list):
                _mark_review_file_invalid(
                    rev_file,
                    f"agentReview.findings must be array, got {type(raw_findings).__name__}",
                    scoped_fid=explicit_fid,
                    scoped_status=st,
                )
                continue

            fid = explicit_fid or rev_file.stem.replace(".review", "")
            ar_gates = raw_gates or {}
            ar_findings = raw_findings or []
            # Avoid false-positive noise from Phase 1 read-only reviews that passed H2/H3 with 0 findings (H1=null)
            is_clean_phase1_placeholder = (
                st == "needs_fix"
                and ar_gates.get("h1DeterministicPass") is None
                and ar_gates.get("h2SecurityInvariants") is True
                and ar_gates.get("h3SourceIntegrity") is True
                and len(ar_findings) == 0
            )
            if st in ("blocked", "needs_fix") and not is_clean_phase1_placeholder:
                sig = build_review_content_signature(st, ar_gates, ar_findings)
                review_groups.setdefault((fid, st), []).append({
                    "is_canonical_file": rev_file.name == f"{fid}.review.json",
                    "score": ar.get("score"),
                    "summary": str(ar.get("summary") or "")[:300],
                    "findings_count": len(ar_findings),
                    "content_signature": sig,
                })

        if review_scan_unscoped_incomplete:
            if review_groups:
                logger.warning(
                    "ProactiveObserver[%s]: deferring %d review group(s) because review scan was incomplete",
                    project_slug,
                    len(review_groups),
                )
        else:
            for (fid, st), entries in review_groups.items():
                if (fid, st) in incomplete_review_groups:
                    logger.warning(
                        "ProactiveObserver[%s]: deferring review group (%s, %s) due to incomplete source file(s)",
                        project_slug,
                        fid,
                        st,
                    )
                    continue
                primary = next((e for e in entries if e["is_canonical_file"]), entries[0])
                combined_sig = _combine_review_content_signatures([e["content_signature"] for e in entries])
                total_findings_count = (
                    primary["findings_count"]
                    if len(entries) == 1
                    else sum(int(e["findings_count"]) for e in entries)
                )
                _emit(
                    category=f"review_{st}",
                    severity="high" if st == "blocked" else "medium",
                    feature_id=fid,
                    fp_key=f"{fid}:{st}",
                    evidence={
                        "feature_id": fid,
                        "review_status": st,
                        "score": primary["score"],
                        "summary": primary["summary"],
                        "findings_count": total_findings_count,
                        "content_signature": combined_sig,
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

        deferred_review_fps: set[str] = {
            _fingerprint(f"review_{st}", fid, f"{fid}:{st}")
            for fid, st in incomplete_review_groups
        }

        # 6) Auto-resolve previously open observer-managed findings that passed cleanly on this scan
        resolved_ids: list[str] = []
        open_existing = self.gov.list_findings(project_id=proj["project_id"], status="open", limit=200)
        for fnd in open_existing:
            cat = fnd.get("category")
            if cat not in OBSERVER_MANAGED_CATEGORIES:
                continue
            # Defer auto-resolve for review categories when the relevant review inputs could not be verified,
            # since featureId may differ from filename and we must not refresh last_seen_at artificially.
            if cat in REVIEW_FINDING_CATEGORIES:
                if review_scan_unscoped_incomplete:
                    continue
                fnd_fp = str(fnd.get("fingerprint") or "")
                fnd_fid = str(fnd.get("feature_id") or "")
                fnd_st = str(cat).removeprefix("review_")
                if fnd_fp in deferred_review_fps or (fnd_fid, fnd_st) in incomplete_review_groups:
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
