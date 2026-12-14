"""Mission work selection and safe reuse of a completed engineering turn."""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

from .mission_playbooks import compute_delivery_fingerprint, fingerprints_match


def verification_context(mission: dict) -> str:
    fields = ("id", "workspace_path", "resolved_url", "target_parity_pct", "config")
    context = json.dumps([mission.get(k) for k in fields], sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(context.encode()).hexdigest()


def pending_verification(mission: dict, iterations: list[dict], latest: int) -> dict | None:
    """Reuse only the builder output. All tests, audits, review and voting must still run."""
    if mission.get("current_phase") != "verify_compare" or not iterations:
        return None
    row = iterations[0]
    if row.get("iteration_number") != latest or row.get("status") != "verifying" or row.get("completed_at"):
        return None
    checkpoint = (row.get("artifacts") or {}).get("pending_verification")
    if not isinstance(checkpoint, dict) or checkpoint.get("context") != verification_context(mission):
        return None
    if (not isinstance(checkpoint.get("implemented"), list)
            or not isinstance(checkpoint.get("tokens_before"), int)
            or not isinstance(checkpoint.get("elapsed"), (int, float))
            or not isinstance(checkpoint.get("builder_model"), str)):
        return None
    current = compute_delivery_fingerprint(Path(mission["workspace_path"]))
    if (not current.get("file_count") or current.get("git_head") == "git-error"
            or not fingerprints_match(checkpoint.get("fingerprint"), current)):
        return None
    return checkpoint


def valid_scores(report: object) -> bool:
    if not isinstance(report, dict):
        return False
    for field in ("functional_parity_pct", "ux_parity_pct"):
        score = report.get(field)
        try:
            if isinstance(score, bool) or not 0 <= float(score) <= 100:
                return False
        except (ValueError, TypeError, OverflowError):
            return False
    return True


def repair_targets(gaps: list[str]) -> list[str]:
    """Keep summaries as fallback only. Do not pass them off as individual bugs."""
    actionable, totals, notes = [], [], []
    for gap in gaps:
        if not isinstance(gap, str) or not gap.strip():
            continue
        if gap.startswith(("RELEASE GATE BLOCKED", "[ceo]", "[team_lead]", "[ux_parity_critic]")):
            notes.append(gap)
        elif gap.startswith(("[G5 Interaction] E2E interaction suite incomplete",
                             "[G6 Visual] Mobile viewport check failed", "[G6 Visual] Desktop visual parity below")):
            totals.append(gap)
        elif not (gap.startswith("[G3 Build]") and "status=not_run" in gap):
            actionable.append(gap)
    return actionable or totals or notes


def mobile_stalled(iterations: list[dict]) -> bool:
    decided = [i for i in iterations if i.get("status") in ("approved", "rejected")][:2]
    return len(decided) == 2 and all(
        any(str(g).startswith("[G6 Visual] Mobile viewport check failed") for g in i.get("gaps", []))
        for i in decided
    )


def repair_role(issue: str) -> str:
    if re.search(r"\.tsx\b|\.css\b|\b(mobile|viewport|sidebar|modal|typography|layout|390px|pixel)\b", issue, re.I):
        return "frontend_builder"
    if re.search(r"\b(api|oauth|sqlite|backend|database|server|webhook|schema)\b|\.ts:\d", issue, re.I):
        return "backend_architect"
    return ""
