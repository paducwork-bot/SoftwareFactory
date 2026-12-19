"""Canonical resource scoring, provenance, role, and trial-validation logic.

Shared single source of truth across:
- `scripts/scan-resources.py`
- `scripts/enrich-registry.py`
- `scripts/sf_resources.py`
- `dashboard/server.py`
- `dashboard/control_plane/github_scout.py`
"""
from __future__ import annotations

import math
from typing import Any


AUTO_WEIGHTS = dict(
    stars=0.22,
    downloads=0.14,
    freshness=0.22,
    issues_health=0.12,
    contributors=0.12,
    typescript=0.06,
    license=0.05,
    release_frequency=0.07,
)

USAGE_STATUSES = ("observed", "recorded_evidence", "inferred_fit", "catalog_only")
SCORE_BASES = ("combined_evidence", "experience_evidence", "ecosystem_only", "unscored")
BENCHMARK_STATUSES = ("winner", "compared", "recorded_unverified", "not_run")


def resource_role_for_type(rtype: Any) -> str:
    """Map resource `type` to its canonical `resource_role`."""
    t = str(rtype or "").strip().lower()
    if t == "blueprint":
        return "architecture_blueprint"
    if t == "reference":
        return "reference_knowledge"
    return "runnable_asset"


def compute_combined_score(r: dict[str, Any]) -> float | None:
    """Compute the 2-layer combined score (40% ecosystem + 60% experience).

    Returns ``None`` when no experience layer exists (ecosystem-only rows must
    never fabricate a combined score).
    """
    auto_score = (r.get("auto_metrics") or {}).get("auto_score")
    ae_score = (r.get("auto_experience") or {}).get("experience_score")
    man_score = (r.get("experience") or {}).get("experience_score")

    if man_score is not None and ae_score is not None:
        exp_layer = round(man_score * 0.55 + ae_score * 0.45, 1)
    elif man_score is not None:
        exp_layer = man_score
    elif ae_score is not None:
        exp_layer = ae_score
    else:
        exp_layer = None

    if auto_score is not None and exp_layer is not None:
        return round(auto_score * 0.4 + exp_layer * 0.6, 1)
    if exp_layer is not None:
        return round(exp_layer, 1)
    return None


def compute_display_score(r: dict[str, Any]) -> float:
    """Resolve the numeric sort/display score consistently across API, index, and UI."""
    cs = r.get("combined_score")
    if cs is not None:
        return float(cs)
    computed = compute_combined_score(r)
    if computed is not None:
        return float(computed)
    am = r.get("auto_metrics") or {}
    if am.get("auto_score") is not None:
        return float(am["auto_score"])
    return 0.0


def index_trials_by_resource(trials: list[dict[str, Any]] | None) -> dict[str, list[dict[str, Any]]]:
    """Index head-to-head trial records by every contender `id`."""
    by_id: dict[str, list[dict[str, Any]]] = {}
    for trial in trials or []:
        if not isinstance(trial, dict):
            continue
        seen_in_trial: set[str] = set()
        for contender in trial.get("contenders") or []:
            if not isinstance(contender, dict):
                continue
            cid = str(contender.get("id") or "").strip()
            if cid and cid not in seen_in_trial:
                seen_in_trial.add(cid)
                by_id.setdefault(cid, []).append(trial)
    return by_id


def _is_positive_finite_number(val: Any) -> bool:
    if val is None or isinstance(val, bool):
        return False
    try:
        num = float(val)
    except (TypeError, ValueError):
        return False
    return math.isfinite(num) and num > 0


def is_verified_trial(trial: Any) -> bool:
    """Return True iff a trial has >= 2 unique contenders, a valid winner, and finite positive duration_ms for all."""
    if not isinstance(trial, dict):
        return False
    winner_id = str(trial.get("winner_id") or "").strip()
    contenders = trial.get("contenders")
    if not winner_id or not isinstance(contenders, list) or len(contenders) < 2:
        return False
    contender_ids: list[str] = []
    for contender in contenders:
        if not isinstance(contender, dict):
            return False
        cid = str(contender.get("id") or "").strip()
        if not cid or not _is_positive_finite_number(contender.get("duration_ms")):
            return False
        contender_ids.append(cid)
    return len(set(contender_ids)) == len(contender_ids) and winner_id in contender_ids


def compute_resource_evidence(
    r: dict[str, Any],
    benchmark_by_id: dict[str, list[dict[str, Any]]] | None = None,
) -> dict[str, Any]:
    """Return explicit, mutually exclusive provenance for usage, scoring, and benchmarks.

    Separates four distinct usage-evidence layers so README/keyword fit or
    ecosystem popularity can never be mistaken for observed usage or a task
    benchmark:
      1. ``observed``: manifest/import/skill scan hit in ``auto_experience.projects_list``
      2. ``recorded_evidence``: recorded ``usage`` project entry or manual ``experience.experience_score``
      3. ``inferred_fit``: prospective README/topic match in ``deep_summary.applicable_projects``
      4. ``catalog_only``: catalog entry with no usage or inferred-fit evidence
    """
    ae = r.get("auto_experience") or {}
    exp = r.get("experience") or {}
    observed_projects = sorted({
        str(p).strip() for p in (ae.get("projects_list") or []) if str(p).strip()
    })
    recorded_projects = sorted({
        str(u.get("project")).strip()
        for u in (r.get("usage") or [])
        if isinstance(u, dict) and str(u.get("project") or "").strip()
    })
    inferred_projects = sorted({
        str(p.get("project")).strip()
        for p in ((r.get("deep_summary") or {}).get("applicable_projects") or [])
        if isinstance(p, dict) and str(p.get("project") or "").strip()
    })

    exp_score = ae.get("experience_score")
    manual_score = exp.get("experience_score")
    has_experience = exp_score is not None or manual_score is not None

    if observed_projects:
        usage_status = "observed"
    elif recorded_projects or manual_score is not None:
        usage_status = "recorded_evidence"
    elif inferred_projects:
        usage_status = "inferred_fit"
    else:
        usage_status = "catalog_only"

    rid = str(r.get("id") or "").strip()
    trials = (benchmark_by_id or {}).get(rid, [])
    valid_trials = [t for t in trials if is_verified_trial(t)]
    wins = sum(1 for t in valid_trials if str(t.get("winner_id") or "").strip() == rid)
    benchmark_status = (
        "winner"
        if wins
        else "compared"
        if valid_trials
        else "recorded_unverified"
        if trials
        else "not_run"
    )

    auto_score = (r.get("auto_metrics") or {}).get("auto_score")
    if auto_score is not None and has_experience:
        score_basis = "combined_evidence"
    elif has_experience:
        score_basis = "experience_evidence"
    elif auto_score is not None:
        score_basis = "ecosystem_only"
    else:
        score_basis = "unscored"

    return {
        "usage_status": usage_status,
        "observed_projects": observed_projects,
        "recorded_projects": recorded_projects,
        "inferred_projects": inferred_projects,
        "has_experience": has_experience,
        "benchmark": {
            "status": benchmark_status,
            "runs": len(valid_trials),
            "unverified_runs": len(trials) - len(valid_trials),
            "wins": wins,
            "last_date": max((str(t.get("date") or "") for t in trials), default=""),
        },
        "score_basis": score_basis,
    }


def summarize_resource_provenance(
    resources: list[dict[str, Any]],
    benchmark_by_id: dict[str, list[dict[str, Any]]] | None = None,
) -> dict[str, Any]:
    """Aggregate exact provenance, role, score-basis, and benchmark counts from one canonical pass.

    Guarantees exact partition invariants:
      - ``observed + recorded_evidence + inferred_fit + catalog_only == total``
      - ``observed + unobserved == total``
      - ``runnable + reference + blueprint == total``
      - ``sum(score_basis_counts.values()) == total``
    """
    usage_counts = {k: 0 for k in USAGE_STATUSES}
    score_counts = {k: 0 for k in SCORE_BASES}
    benchmark_counts = {k: 0 for k in BENCHMARK_STATUSES}
    role_counts = {"runnable": 0, "reference": 0, "blueprint": 0}

    for r in resources:
        if not isinstance(r, dict):
            continue
        ev = r.get("evidence")
        if not isinstance(ev, dict) or "usage_status" not in ev:
            ev = compute_resource_evidence(r, benchmark_by_id)
        us = ev.get("usage_status", "catalog_only")
        if us in usage_counts:
            usage_counts[us] += 1
        sb = ev.get("score_basis", "unscored")
        if sb in score_counts:
            score_counts[sb] += 1
        bm = (ev.get("benchmark") or {}).get("status", "not_run")
        if bm in benchmark_counts:
            benchmark_counts[bm] += 1

        role = resource_role_for_type(r.get("type"))
        if role == "architecture_blueprint":
            role_counts["blueprint"] += 1
        elif role == "reference_knowledge":
            role_counts["reference"] += 1
        else:
            role_counts["runnable"] += 1

    total = sum(usage_counts.values())
    observed = usage_counts["observed"]
    recorded = usage_counts["recorded_evidence"]
    inferred = usage_counts["inferred_fit"]
    catalog_only = usage_counts["catalog_only"]
    return {
        "total": total,
        "observed": observed,
        "recorded_evidence": recorded,
        "inferred_fit": inferred,
        "catalog_only": catalog_only,
        "unobserved": total - observed,
        "no_usage_evidence": inferred + catalog_only,
        "benchmarked": benchmark_counts["winner"] + benchmark_counts["compared"],
        "unverified_trials": benchmark_counts["recorded_unverified"],
        "score_basis_counts": score_counts,
        "benchmark_counts": benchmark_counts,
        "role_counts": role_counts,
    }
