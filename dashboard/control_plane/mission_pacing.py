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


def vote_evidence(snapshot: dict) -> str:
    """Budget long reports by field. Never truncate the release decision inputs mid-JSON."""
    def encode(data):
        return json.dumps(data, ensure_ascii=False)

    full = encode(snapshot)
    if len(full) <= 3800:
        return full
    if "workspace_evidence" not in snapshot:  # architecture proposal
        brief = {"abridged": True}
        for key, value in snapshot.items():
            brief[key] = value if len(encode(value)) <= 900 else str(value)[:900]
            if len(encode(brief)) > 3800:
                del brief[key]
        return encode(brief)
    workspace = snapshot["workspace_evidence"] or {}
    acceptance = snapshot.get("acceptance_pre") or {}
    brief = {k: v for k, v in snapshot.items() if isinstance(v, (int, float, bool))}
    brief["workspace_evidence"] = {
        key: workspace.get(key) for key in ("build_status", "typecheck_status", "unit_test_status", "checks")
    }
    brief["reality_passed"] = (workspace.get("reality_audit") or {}).get("passed")
    brief["gate_status"] = {k: v.get("status") for k, v in acceptance.get("gates", {}).items()}
    brief["evidence_complete"] = acceptance.get("evidence_complete")
    brief["evidence_matches_delivery"] = acceptance.get("evidence_matches_delivery")
    brief["git_head"] = (snapshot.get("delivery_fingerprint") or {}).get("git_head")
    brief["abridged"] = True
    for key in ("blocking_defects", "gaps", "residual_notes", "work_summary"):
        value = snapshot.get(key)
        if not value:
            continue
        brief[key] = [str(item)[:240] for item in value[:4]] if isinstance(value, list) else str(value)[:400]
        if len(encode(brief)) > 3800:
            del brief[key]
    return encode(brief)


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
    current = compute_delivery_fingerprint(Path(mission["workspace_path"]), verification=True)
    if (not current.get("file_count") or current.get("git_head") == "git-error"
            or not fingerprints_match(checkpoint.get("fingerprint"), current)):
        return None
    return checkpoint


def loopback_blocked(report: object) -> bool:
    """A local permission denial prevents measurement. A failed assertion or HTTP error does not."""
    if not isinstance(report, dict):
        return False
    if report.get("verification_error") == "loopback_denied":
        return True
    if report.get("e2e_passed") not in (0, "0") or not re.fullmatch(r"[1-9]\d*", str(report.get("e2e_total"))):
        return False
    # Older critics put the OS error in the defect list alongside stale scores.
    for key in ("blocking_defects", "gaps"):
        issues = report.get(key)
        if isinstance(issues, list) and any(
            re.search(r"\b(?:loopback|127\.0\.0\.1|localhost)\b", str(issue), re.I)
            and re.search(r"\b(?:EPERM|Operation not permitted)\b", str(issue), re.I)
            for issue in issues
        ):
            return True
    return False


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


def repair_strategy(iterations: list[dict], issues: list[str]) -> str:
    """Only consecutive measured failures count. A runner fault never requests a code rewrite."""
    if not iterations:
        return "repair"
    if loopback_blocked(iterations[0]):
        return "verify_only"
    if len(iterations) < 2 or not issues:
        return "repair"

    def signature(text):
        text = re.sub(r"^(?:\[G\d+ [^\]]+\]\s*)+", "", str(text).lower(), flags=re.I)
        text = re.sub(r"(?:vòng|round)\s*#?\d+|:\d+\b|\d+(?:[.,]\d+)?%", "", text)
        return " ".join(text.split())[:160]

    key = signature(issues[0])
    if key and all(i.get("status") in ("approved", "rejected")
                   and any(signature(g) == key for g in i.get("gaps", [])) for i in iterations[:2]):
        return "diagnose"
    return "repair"
