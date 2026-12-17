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


_GATE_PREFIX_RE = re.compile(r"^\[(G\d+)(?:\s+([^\]]+))?\]\s*", re.I)
_E2E_COUNTS_RE = re.compile(r"\(\s*(\d+)\s*/\s*(\d+)\s*passed\s*\)", re.I)
_MOBILE_PARITY_RE = re.compile(r"visual_parity_mobile\s*=\s*(\d+(?:[.,]\d+)?)%", re.I)
_DESKTOP_PARITY_RE = re.compile(r"\(\s*(\d+(?:[.,]\d+)?)%\s*<", re.I)
_G5_G6_GATE_IDS = frozenset({"g5", "g5:interaction", "g6", "g6:visual"})
_RUNNER_VERIFICATION_ERRORS = frozenset({
    "loopback_denied",
    "browser_unavailable",
    "playwright_unavailable",
    "verification_unavailable",
    "verifier_unavailable",
    "smoke_runner_error",
    "runner_error",
    "runner_fault",
    "runner_unavailable",
    "runner_timeout",
    "environment_error",
})
_RUNNER_VERIFICATION_ERROR_RE = re.compile(
    r"(?:^|[_\-\s])("
    r"loopback[_\-\s]?denied|"
    r"browser[_\-\s]?(?:unavailable|missing|launch(?:[_\-\s]?failed)?|crash(?:ed)?)|"
    r"playwright[_\-\s]?(?:unavailable|missing|error|fault|crash(?:ed)?)|"
    r"(?:smoke[_\-\s]?|verification[_\-\s]?)?runner[_\-\s]?(?:error|fault|unavailable|timeout|crash(?:ed)?|blocked)|"
    r"(?:verifier|verification)[_\-\s]?(?:unavailable|blocked)|"
    r"(?:sandbox|permission)[_\-\s]?denied|"
    r"eperm"
    r")(?:$|[_\-\s])",
    re.I,
)


def _split_gate_prefix(text: object) -> tuple[str, str]:
    raw = str(text or "").strip()
    gates: list[str] = []
    while True:
        match = _GATE_PREFIX_RE.match(raw)
        if not match:
            break
        gid = match.group(1).lower()
        label = " ".join((match.group(2) or "").lower().split())
        tag = f"{gid}:{label}" if label else gid
        if tag not in gates:
            gates.append(tag)
        raw = raw[match.end():].strip()
    return ("+".join(gates), raw)


def _verification_errors(report: object) -> tuple[str, ...]:
    if not isinstance(report, dict):
        return ()
    errors: list[str] = []
    artifacts = report.get("artifacts")
    for raw in (
        report.get("verification_error"),
        artifacts.get("verification_error") if isinstance(artifacts, dict) else None,
    ):
        if isinstance(raw, str):
            norm = raw.strip().lower()
            if norm:
                errors.append(norm)
    return tuple(errors)


def _has_verification_error(report: object) -> bool:
    if not isinstance(report, dict):
        return False
    artifacts = report.get("artifacts")
    for raw in (
        report.get("verification_error"),
        artifacts.get("verification_error") if isinstance(artifacts, dict) else None,
    ):
        if isinstance(raw, str):
            if raw.strip():
                return True
        elif raw:
            return True
    return False


def _runner_fault_blocked(report: object) -> bool:
    """True when a runner or verifier environment fault prevented measurement."""
    return any(
        err in _RUNNER_VERIFICATION_ERRORS or bool(_RUNNER_VERIFICATION_ERROR_RE.search(err))
        for err in _verification_errors(report)
    )


def _is_measured_iteration(iteration: object) -> bool:
    if not isinstance(iteration, dict):
        return False
    if iteration.get("status") not in ("approved", "rejected"):
        return False
    if loopback_blocked(iteration) or _has_verification_error(iteration):
        return False
    return True


def _iter_gaps(iteration: dict) -> list[str]:
    raw = iteration.get("gaps")
    if not isinstance(raw, list):
        return []
    return [g for g in raw if isinstance(g, str) and g.strip()]


def _parse_g5_g6_summary(gap: object) -> tuple[str, tuple[int, int] | float | None] | None:
    if not isinstance(gap, str):
        return None
    gate_id, body = _split_gate_prefix(gap)
    low = body.lower()
    if gate_id in ("g5", "g5:interaction") and low.startswith("e2e interaction suite incomplete"):
        match = _E2E_COUNTS_RE.search(body)
        if not match:
            return ("g5:e2e_incomplete", None)
        passed, total = int(match.group(1)), int(match.group(2))
        if total <= 0 or passed > total:
            return ("g5:e2e_incomplete", None)
        return ("g5:e2e_incomplete", (passed, total))
    if gate_id in ("g6", "g6:visual") and low.startswith("mobile viewport check failed"):
        match = _MOBILE_PARITY_RE.search(body)
        if not match:
            return ("g6:mobile_viewport", None)
        score = float(match.group(1).replace(",", "."))
        return ("g6:mobile_viewport", score if 0.0 <= score <= 100.0 else None)
    if gate_id in ("g6", "g6:visual") and low.startswith("desktop visual parity below"):
        match = _DESKTOP_PARITY_RE.search(body)
        if not match:
            return ("g6:desktop_visual", None)
        score = float(match.group(1).replace(",", "."))
        return ("g6:desktop_visual", score if 0.0 <= score <= 100.0 else None)
    return None


def _g5_g6_issue_identity(gap: object) -> str:
    if not isinstance(gap, str) or _parse_g5_g6_summary(gap) is not None:
        return ""
    gate_id, body = _split_gate_prefix(gap)
    if gate_id not in _G5_G6_GATE_IDS:
        return ""
    norm = re.sub(r"(?:vòng|round)\s*#?\d+|:\d+\b", "", body.lower())
    norm = " ".join(norm.split())[:160]
    return f"{gate_id}|{norm}" if norm else ""


def _issue_signature(text: object) -> str:
    gate_id, body = _split_gate_prefix(text)
    norm = re.sub(r"(?:vòng|round)\s*#?\d+|:\d+\b|\d+(?:[.,]\d+)?%", "", body.lower())
    norm = " ".join(norm.split())[:160]
    if not norm:
        return ""
    return f"{gate_id}|{norm}" if gate_id else norm


def _extract_g5_g6_summaries(gaps: list[str]) -> dict[str, tuple[int, int] | float | None]:
    summaries: dict[str, tuple[int, int] | float | None] = {}
    ambiguous: set[str] = set()
    for gap in gaps:
        parsed = _parse_g5_g6_summary(gap)
        if parsed is None:
            continue
        key, value = parsed
        if key in ambiguous:
            continue
        if key not in summaries:
            summaries[key] = value
        elif value is not None:
            prev = summaries[key]
            if prev is None:
                summaries[key] = value
            elif prev != value:
                summaries[key] = None
                ambiguous.add(key)
    return summaries


def _summary_stalled(key: str, latest_val: object, prior_val: object) -> bool:
    if latest_val is None or prior_val is None:
        return False
    if key == "g5:e2e_incomplete":
        p0, t0 = latest_val
        p1, t1 = prior_val
        return p0 <= p1 and (p0 * t1 <= p1 * t0)
    return float(latest_val) <= float(prior_val)


def _g5_g6_stalled(latest_gaps: list[str], prior_gaps: list[str]) -> bool:
    latest_summaries = _extract_g5_g6_summaries(latest_gaps)
    prior_summaries = _extract_g5_g6_summaries(prior_gaps)
    for key in latest_summaries.keys() & prior_summaries.keys():
        if _summary_stalled(key, latest_summaries[key], prior_summaries[key]):
            return True
    latest_ids = {ident for gap in latest_gaps if (ident := _g5_g6_issue_identity(gap))}
    if not latest_ids:
        return False
    prior_ids = {ident for gap in prior_gaps if (ident := _g5_g6_issue_identity(gap))}
    return bool(latest_ids & prior_ids)


def repair_strategy(iterations: list[dict], issues: list[str]) -> str:
    """Only consecutive measured failures count. A runner fault never requests a code rewrite."""
    if not iterations:
        return "repair"
    latest = iterations[0]
    if loopback_blocked(latest) or _runner_fault_blocked(latest):
        return "verify_only"
    if len(iterations) < 2 or not issues:
        return "repair"
    prior = iterations[1]
    if not (_is_measured_iteration(latest) and _is_measured_iteration(prior)):
        return "repair"
    n0, n1 = latest.get("iteration_number"), prior.get("iteration_number")
    if isinstance(n0, int) and not isinstance(n0, bool) and isinstance(n1, int) and not isinstance(n1, bool):
        if n0 != n1 + 1:
            return "repair"

    latest_gaps = _iter_gaps(latest)
    prior_gaps = _iter_gaps(prior)

    primary = issues[0]
    if _parse_g5_g6_summary(primary) is None and not _g5_g6_issue_identity(primary):
        key = _issue_signature(primary)
        if key and any(_issue_signature(g) == key for g in latest_gaps) and any(_issue_signature(g) == key for g in prior_gaps):
            return "diagnose"

    if _g5_g6_stalled(latest_gaps, prior_gaps):
        return "diagnose"
    return "repair"
