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


CONSENSUS_EVIDENCE_SCHEMA_VERSION = "1"
_SUPPORTED_CONSENSUS_EVIDENCE_SCHEMAS = frozenset({"1", "1.0", "v1"})
_WEBSITE_PLAYBOOK_KEYS = frozenset({"website-reverse-engineer"})
_DEDUP_ELIGIBLE_GATES = frozenset({"G5_interaction", "G6_visual"})
_ALL_PRE_CONSENSUS_GATES = frozenset({
    "G1_coverage",
    "G2_implementation",
    "G3_build",
    "G4_runtime",
    "G5_interaction",
    "G6_visual",
    "G7_evidence",
})
_HEALTHY_RUNNER_STATUSES = frozenset({"ok", "pass", "passed", "healthy", "ready", "completed"})
_VALID_DIGEST_RE = re.compile(r"^(?:(?:sha256|sha512|sha1|blake2b|blake2s):)?[0-9a-f]{16,128}$", re.I)
_SHA256_DIGEST_RE = re.compile(r"^(?:sha256:)?([0-9a-f]{64})$", re.I)
_ISO_TS_RE = re.compile(r"\b\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})?\b")
_UUID_RE = re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.I)
_LOOPBACK_PORT_RE = re.compile(r"\b(127\.0\.0\.1|localhost):\d+\b", re.I)
_VOLATILE_METADATA_KEYS = frozenset({
    "timestamp",
    "created_at",
    "updated_at",
    "computed_at",
    "completed_at",
    "started_at",
    "captured_at",
    "evaluated_at",
    "elapsed",
    "duration_sec",
    "duration_ms",
    "round_duration_sec",
    "iteration_id",
    "iteration_number",
    "run_id",
    "trace_id",
    "request_id",
    "span_id",
    "uuid",
    "nonce",
    "correlation_id",
    "session_id",
    "job_id",
    "vote_id",
    "event_id",
    "seq",
})


def _canonical_json_digest(payload: object) -> str | None:
    try:
        encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
    except (TypeError, ValueError):
        return None
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _is_valid_digest(value: object) -> bool:
    return isinstance(value, str) and bool(_VALID_DIGEST_RE.fullmatch(value.strip()))


def _strip_volatile_metadata(value: object) -> object:
    if isinstance(value, dict):
        cleaned: dict[str, object] = {}
        for k, v in value.items():
            ks = str(k).strip()
            if ks.lower() in _VOLATILE_METADATA_KEYS:
                continue
            cleaned[ks] = _strip_volatile_metadata(v)
        return cleaned
    if isinstance(value, list):
        return [_strip_volatile_metadata(item) for item in value]
    if isinstance(value, tuple):
        return [_strip_volatile_metadata(item) for item in value]
    if isinstance(value, float):
        if value != value or value in (float("inf"), float("-inf")):
            raise ValueError("non-finite float in metadata")
        return round(value, 6)
    return value


def _normalize_failure_text(value: object) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    text = _ISO_TS_RE.sub("<ts>", text)
    text = _UUID_RE.sub("<uuid>", text)
    text = _LOOPBACK_PORT_RE.sub(r"\1:<port>", text)
    return " ".join(text.lower().split())[:240]


def _normalize_interaction_status(raw: object) -> str:
    if isinstance(raw, bool):
        return "passed" if raw else "failed"
    if not isinstance(raw, str):
        return ""
    low = raw.strip().lower()
    if low in ("pass", "passed", "ok"):
        return "passed"
    if low in ("fail", "failed"):
        return "failed"
    if low in ("error", "timeout", "skipped", "blocked", "not_executed"):
        return low
    return low


def _has_abridged_evidence(record: dict) -> bool:
    if record.get("abridged") is True:
        return True
    snap = record.get("evidence_snapshot")
    if isinstance(snap, dict) and snap.get("abridged") is True:
        return True
    return False


_UNSETTLED_RECORD_STATUSES = frozenset({
    "voting",
    "failed",
    "cancelled",
    "blocked",
    "unknown",
    "incomplete",
    "deferred",
    "pending_consensus",
    "consensus_review",
})


def _has_resume_or_recovery_flag(mission: dict, record: dict, *, is_resume: bool = False) -> bool:
    if is_resume:
        return True
    for key in ("is_resume", "resume_existing", "checkpoint_resume", "crash_recovery"):
        if record.get(key) is True:
            return True
    artifacts = record.get("artifacts")
    if isinstance(artifacts, dict) and isinstance(artifacts.get("pending_verification"), dict):
        return True
    if str(record.get("status") or "").strip().lower() in _UNSETTLED_RECORD_STATUSES:
        return True
    if (
        record.get("version_mismatch") is True
        or record.get("consensus_deferred") is True
        or record.get("consensus_votes_incomplete") is True
        or record.get("consensus_completed") is False
    ):
        return True
    if "completed_at" in record and not str(record.get("completed_at") or "").strip():
        return True
    if str(mission.get("status") or "").strip().lower() == "consensus_review":
        return True
    if str(mission.get("current_phase") or "").strip().lower() == "consensus_gate":
        return True
    pending_cons = mission.get("pending_consensus")
    if isinstance(pending_cons, dict) and pending_cons:
        return True
    return False


def _has_runner_or_infra_fault(record: dict, *, infra_retry_reason: str = "") -> bool:
    if str(infra_retry_reason or "").strip():
        return True
    if str(record.get("infra_retry_reason") or "").strip():
        return True
    critic_eval = record.get("critic_eval")
    for obj in (record, critic_eval):
        if not isinstance(obj, dict):
            continue
        if loopback_blocked(obj) or _runner_fault_blocked(obj) or _has_verification_error(obj):
            return True
        for rk in ("runner_status", "interaction_runner_status"):
            raw_rs = obj.get(rk)
            if raw_rs is not None:
                if not isinstance(raw_rs, str) or raw_rs.strip().lower() not in _HEALTHY_RUNNER_STATUSES:
                    return True
    return False


def _extract_candidate_digest(record: dict) -> tuple[dict | None, str]:
    raw = record.get("delivery_fingerprint")
    if not isinstance(raw, dict):
        artifacts = record.get("artifacts")
        if isinstance(artifacts, dict) and isinstance(artifacts.get("delivery_fingerprint"), dict):
            raw = artifacts["delivery_fingerprint"]
    if not isinstance(raw, dict):
        return None, "missing_candidate_digest"
    wth = raw.get("working_tree_hash")
    if not _is_valid_digest(wth):
        return None, "missing_or_invalid_working_tree_hash"
    git_head = raw.get("git_head")
    if not isinstance(git_head, str) or not git_head.strip() or git_head.strip().lower() in ("git-error", "error", "unknown"):
        return None, "missing_or_invalid_git_head"
    porcelain = raw.get("git_status_porcelain", "")
    if not isinstance(porcelain, str):
        return None, "invalid_git_status_porcelain"
    file_count = raw.get("file_count")
    if file_count is not None:
        if isinstance(file_count, bool) or not isinstance(file_count, int) or file_count <= 0:
            return None, "invalid_candidate_file_count"
    git_dirty = raw.get("git_dirty")
    if git_dirty is not None and not isinstance(git_dirty, bool):
        return None, "invalid_git_dirty_flag"
    norm_lines = sorted(ln.rstrip() for ln in porcelain.splitlines() if ln.strip())
    if git_dirty is True and not norm_lines and "git_status_porcelain" not in raw:
        return None, "missing_git_status_porcelain"
    payload = {
        "git_head": git_head.strip(),
        "working_tree_hash": wth.strip().lower(),
        "git_status_porcelain": "\n".join(norm_lines),
        "git_dirty": bool(norm_lines) if git_dirty is None else git_dirty,
    }
    if file_count is not None:
        payload["file_count"] = file_count
    return payload, ""


def _normalize_sha256_digest(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    m = _SHA256_DIGEST_RE.fullmatch(value.strip())
    if not m:
        return None
    return m.group(1).lower()


def _normalize_policy_digest(value: object) -> str | None:
    return _normalize_sha256_digest(value)


def _is_historical_consensus_record(record: object) -> bool:
    if not isinstance(record, dict):
        return False
    status = str(record.get("status") or "").strip().lower()
    if status == "rejected":
        return True
    if record.get("consensus_completed") is True:
        return True
    if bool(str(record.get("completed_at") or "").strip()):
        return True
    return False


def _normalize_policy_string_list(raw: object, *, lowercase: bool = False) -> list[str] | None:
    if not isinstance(raw, (list, tuple)):
        return None
    items: set[str] = set()
    for entry in raw:
        if not isinstance(entry, str) or not entry.strip():
            return None
        val = entry.strip()
        items.add(val.lower() if lowercase else val)
    return sorted(items)


def _parse_policy_pct(raw: object, *, allow_zero: bool = True) -> float | None:
    if isinstance(raw, bool) or raw is None:
        return None
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return None
    if val != val or val in (float("inf"), float("-inf")):
        return None
    low = 0.0 if allow_zero else 0.0
    if allow_zero:
        if not 0.0 <= val <= 100.0:
            return None
    elif not low < val <= 100.0:
        return None
    return round(val, 4)


def _normalize_attached_policy_snapshot(raw: object) -> tuple[dict | None, str]:
    if not isinstance(raw, dict):
        return None, "invalid_policy_snapshot"
    required_keys = (
        "policy_version",
        "target_parity_pct",
        "visual_threshold_pct",
        "consensus_threshold_pct",
        "strict_website_gates",
        "required_viewports",
        "required_interactions",
    )
    if any(k not in raw for k in required_keys):
        return None, "incomplete_policy_snapshot"

    raw_ver = raw.get("policy_version")
    if isinstance(raw_ver, bool) or raw_ver is None or not str(raw_ver).strip():
        return None, "invalid_policy_snapshot"
    target_parity = _parse_policy_pct(raw.get("target_parity_pct"), allow_zero=True)
    if target_parity is None:
        return None, "invalid_policy_snapshot"
    vis_threshold = _parse_policy_pct(raw.get("visual_threshold_pct"), allow_zero=False)
    if vis_threshold is None:
        return None, "invalid_policy_snapshot"
    cons_threshold = _parse_policy_pct(raw.get("consensus_threshold_pct"), allow_zero=True)
    if cons_threshold is None:
        return None, "invalid_policy_snapshot"
    strict_gates = raw.get("strict_website_gates")
    if not isinstance(strict_gates, bool):
        return None, "invalid_policy_snapshot"
    req_vps = _normalize_policy_string_list(raw.get("required_viewports"), lowercase=True)
    if req_vps is None:
        return None, "invalid_policy_snapshot"
    req_inters = _normalize_policy_string_list(raw.get("required_interactions"), lowercase=False)
    if req_inters is None:
        return None, "invalid_policy_snapshot"

    normalized: dict[str, object] = {
        "policy_version": str(raw_ver).strip(),
        "target_parity_pct": target_parity,
        "visual_threshold_pct": vis_threshold,
        "consensus_threshold_pct": cons_threshold,
        "strict_website_gates": strict_gates,
        "required_viewports": req_vps,
        "required_interactions": req_inters,
    }
    for key, val in raw.items():
        ks = str(key).strip()
        if ks in normalized or ks.lower() in _VOLATILE_METADATA_KEYS:
            continue
        try:
            normalized[ks] = _strip_volatile_metadata(val)
        except ValueError:
            return None, "invalid_policy_snapshot"
    return normalized, ""


def consensus_policy_snapshot(mission: dict, *, policy_version: str | None = None) -> dict | None:
    """Build a canonical immutable policy snapshot dict from a mission configuration."""
    if not isinstance(mission, dict):
        return None
    record = {"policy_version": policy_version} if policy_version is not None else {}
    snap, err = _derive_policy_snapshot_from_mission(mission, record, {})
    return snap if not err else None


def consensus_policy_digest(policy_snapshot: dict) -> str | None:
    """Return the canonical SHA-256 digest of a complete immutable policy snapshot."""
    norm, err = _normalize_attached_policy_snapshot(policy_snapshot)
    if err or norm is None:
        return None
    return _canonical_json_digest(norm)


def _derive_policy_snapshot_from_mission(
    mission: dict,
    record: dict,
    acceptance: dict,
) -> tuple[dict | None, str]:
    cfg = mission.get("config") if isinstance(mission.get("config"), dict) else {}
    raw_spec = cfg.get("acceptance_spec") if isinstance(cfg.get("acceptance_spec"), dict) else {}
    raw_ver = (
        record.get("policy_version")
        if record.get("policy_version") is not None
        else acceptance.get("policy_version")
        if acceptance.get("policy_version") is not None
        else cfg.get("evaluation_policy_version")
        if cfg.get("evaluation_policy_version") is not None
        else cfg.get("policy_version")
    )
    if isinstance(raw_ver, bool) or raw_ver is None or not str(raw_ver).strip():
        return None, "missing_policy_version"
    policy_version = str(raw_ver).strip()

    target_parity = _parse_policy_pct(mission.get("target_parity_pct", 99.0), allow_zero=True)
    if target_parity is None:
        return None, "invalid_target_parity_pct"

    raw_vis = raw_spec.get("visual_threshold_pct")
    if raw_vis is None or raw_vis == 0 or raw_vis == 0.0:
        vis_threshold = round(min(target_parity, 95.0), 4)
    else:
        vis_threshold = _parse_policy_pct(raw_vis, allow_zero=False)
        if vis_threshold is None:
            return None, "invalid_visual_threshold_pct"

    cons_threshold = _parse_policy_pct(mission.get("consensus_threshold_pct", 80.0), allow_zero=True)
    if cons_threshold is None:
        return None, "invalid_consensus_threshold_pct"

    raw_vps = raw_spec.get("required_viewports")
    if raw_vps is None:
        req_vps: list[str] = []
    else:
        req_vps_norm = _normalize_policy_string_list(raw_vps, lowercase=True)
        if req_vps_norm is None:
            return None, "invalid_required_viewports"
        req_vps = req_vps_norm

    raw_inters = raw_spec.get("required_interactions")
    if raw_inters is None:
        req_inters: list[str] = []
    else:
        req_inters_norm = _normalize_policy_string_list(raw_inters, lowercase=False)
        if req_inters_norm is None:
            return None, "invalid_required_interactions"
        req_inters = req_inters_norm

    strict_gates = bool(cfg.get("strict_website_gates") or raw_spec.get("strict"))

    # Fail closed if explicit record- or acceptance-level policy fields disagree with the authoritative mission policy.
    rec_ver = record.get("policy_version")
    acc_ver = acceptance.get("policy_version")
    if rec_ver is not None and acc_ver is not None:
        if isinstance(rec_ver, bool) or isinstance(acc_ver, bool):
            return None, "invalid_policy_snapshot"
        if str(rec_ver).strip() != str(acc_ver).strip():
            return None, "inconsistent_policy_snapshot"

    for src in (record, acceptance):
        if not isinstance(src, dict):
            continue
        if src.get("target_parity_pct") is not None:
            rec_target = _parse_policy_pct(src.get("target_parity_pct"), allow_zero=True)
            if rec_target is None:
                return None, "invalid_target_parity_pct"
            if rec_target != target_parity:
                return None, "policy_field_mismatch"
        if src.get("visual_threshold_pct") is not None:
            rec_vis = _parse_policy_pct(src.get("visual_threshold_pct"), allow_zero=False)
            if rec_vis is None:
                return None, "invalid_visual_threshold_pct"
            if rec_vis != vis_threshold:
                return None, "policy_field_mismatch"
        if src.get("consensus_threshold_pct") is not None:
            rec_cons = _parse_policy_pct(src.get("consensus_threshold_pct"), allow_zero=True)
            if rec_cons is None:
                return None, "invalid_consensus_threshold_pct"
            if rec_cons != cons_threshold:
                return None, "policy_field_mismatch"
        if src.get("strict_website_gates") is not None:
            if not isinstance(src.get("strict_website_gates"), bool):
                return None, "invalid_policy_snapshot"
            if src.get("strict_website_gates") != strict_gates:
                return None, "policy_field_mismatch"
        if src.get("required_viewports") is not None:
            rec_vps = _normalize_policy_string_list(src.get("required_viewports"), lowercase=True)
            if rec_vps is None:
                return None, "invalid_required_viewports"
            if rec_vps != req_vps:
                return None, "policy_field_mismatch"
        if src.get("required_interactions") is not None:
            rec_inters = _normalize_policy_string_list(src.get("required_interactions"), lowercase=False)
            if rec_inters is None:
                return None, "invalid_required_interactions"
            if rec_inters != req_inters:
                return None, "policy_field_mismatch"

    return {
        "policy_version": policy_version,
        "target_parity_pct": target_parity,
        "visual_threshold_pct": vis_threshold,
        "consensus_threshold_pct": cons_threshold,
        "strict_website_gates": strict_gates,
        "required_viewports": req_vps,
        "required_interactions": req_inters,
    }, ""


def _record_conflicts_with_policy_snapshot(record: dict, acceptance: dict, snapshot: dict) -> bool:
    for src in (record, acceptance):
        if not isinstance(src, dict):
            continue
        if src.get("policy_version") is not None:
            rv = src.get("policy_version")
            if isinstance(rv, bool) or str(rv).strip() != snapshot["policy_version"]:
                return True
        if src.get("target_parity_pct") is not None:
            if _parse_policy_pct(src.get("target_parity_pct"), allow_zero=True) != snapshot["target_parity_pct"]:
                return True
        if src.get("visual_threshold_pct") is not None:
            if _parse_policy_pct(src.get("visual_threshold_pct"), allow_zero=False) != snapshot["visual_threshold_pct"]:
                return True
        if src.get("consensus_threshold_pct") is not None:
            if _parse_policy_pct(src.get("consensus_threshold_pct"), allow_zero=True) != snapshot["consensus_threshold_pct"]:
                return True
        if src.get("strict_website_gates") is not None:
            if src.get("strict_website_gates") is not snapshot["strict_website_gates"]:
                return True
        if src.get("required_viewports") is not None:
            if _normalize_policy_string_list(src.get("required_viewports"), lowercase=True) != snapshot["required_viewports"]:
                return True
        if src.get("required_interactions") is not None:
            if _normalize_policy_string_list(src.get("required_interactions"), lowercase=False) != snapshot["required_interactions"]:
                return True
    return False


def _validate_inline_policy_fields(record: dict, acceptance: dict) -> str:
    rec_ver = record.get("policy_version")
    acc_ver = acceptance.get("policy_version")
    if rec_ver is not None and acc_ver is not None:
        if isinstance(rec_ver, bool) or isinstance(acc_ver, bool):
            return "invalid_policy_snapshot"
        if str(rec_ver).strip() != str(acc_ver).strip():
            return "inconsistent_policy_snapshot"
    for src in (record, acceptance):
        if not isinstance(src, dict):
            continue
        if src.get("policy_version") is not None:
            rv = src.get("policy_version")
            if isinstance(rv, bool) or not str(rv).strip():
                return "invalid_policy_snapshot"
        if src.get("target_parity_pct") is not None:
            if _parse_policy_pct(src.get("target_parity_pct"), allow_zero=True) is None:
                return "invalid_target_parity_pct"
        if src.get("visual_threshold_pct") is not None:
            if _parse_policy_pct(src.get("visual_threshold_pct"), allow_zero=False) is None:
                return "invalid_visual_threshold_pct"
        if src.get("consensus_threshold_pct") is not None:
            if _parse_policy_pct(src.get("consensus_threshold_pct"), allow_zero=True) is None:
                return "invalid_consensus_threshold_pct"
        if src.get("strict_website_gates") is not None:
            if not isinstance(src.get("strict_website_gates"), bool):
                return "invalid_policy_snapshot"
        if src.get("required_viewports") is not None:
            if _normalize_policy_string_list(src.get("required_viewports"), lowercase=True) is None:
                return "invalid_required_viewports"
        if src.get("required_interactions") is not None:
            if _normalize_policy_string_list(src.get("required_interactions"), lowercase=False) is None:
                return "invalid_required_interactions"
    return ""


def _extract_policy_snapshot(
    mission: dict | None,
    record: dict,
    acceptance: dict,
    *,
    require_immutable: bool = False,
) -> tuple[dict | None, str]:
    rec_snap = record.get("policy_snapshot")
    acc_snap = acceptance.get("policy_snapshot")
    attached_snap: dict | None = None
    attached_snap_digest: str | None = None
    if rec_snap is not None:
        norm_rec, err = _normalize_attached_policy_snapshot(rec_snap)
        if err or norm_rec is None:
            return None, err or "invalid_policy_snapshot"
        attached_snap = norm_rec
    if acc_snap is not None:
        norm_acc, err = _normalize_attached_policy_snapshot(acc_snap)
        if err or norm_acc is None:
            return None, err or "invalid_policy_snapshot"
        if attached_snap is not None and norm_acc != attached_snap:
            return None, "inconsistent_policy_snapshot"
        attached_snap = norm_acc

    if attached_snap is not None:
        if _record_conflicts_with_policy_snapshot(record, acceptance, attached_snap):
            return None, "inconsistent_policy_snapshot"
        attached_snap_digest = _canonical_json_digest(attached_snap)
        if attached_snap_digest is None:
            return None, "invalid_policy_snapshot"

    rec_dig = record.get("policy_digest")
    acc_dig = acceptance.get("policy_digest")
    attached_digest: str | None = None
    if rec_dig is not None:
        attached_digest = _normalize_policy_digest(rec_dig)
        if attached_digest is None:
            return None, "invalid_policy_digest"
    if acc_dig is not None:
        norm_acc_dig = _normalize_policy_digest(acc_dig)
        if norm_acc_dig is None:
            return None, "invalid_policy_digest"
        if attached_digest is not None and norm_acc_dig != attached_digest:
            return None, "inconsistent_policy_digest"
        attached_digest = norm_acc_dig

    if attached_snap_digest is not None and attached_digest is not None and attached_digest != attached_snap_digest:
        return None, "policy_digest_mismatch"

    if require_immutable or mission is None:
        inline_err = _validate_inline_policy_fields(record, acceptance)
        if inline_err:
            return None, inline_err
        if attached_snap_digest is not None:
            return {"policy_digest": attached_snap_digest}, ""
        if attached_digest is not None:
            return {"policy_digest": attached_digest}, ""
        return None, "missing_historical_policy_snapshot"

    # Never reconstruct a historical consensus record's policy from live mission config
    # when the record itself lacks an immutable policy snapshot or digest.
    if _is_historical_consensus_record(record) and attached_snap_digest is None and attached_digest is None:
        return None, "missing_historical_policy_snapshot"

    derived_snap, derr = _derive_policy_snapshot_from_mission(mission, record, acceptance)
    if derr or derived_snap is None:
        return None, derr or "missing_policy_version"
    derived_digest = _canonical_json_digest(derived_snap)
    if derived_digest is None:
        return None, "invalid_policy_snapshot"
    if attached_snap_digest is not None and attached_snap_digest != derived_digest:
        return None, "policy_snapshot_mismatch"
    if attached_digest is not None and attached_digest != derived_digest:
        return None, "policy_digest_mismatch"
    return {"policy_digest": derived_digest}, ""


def _extract_acceptance_groups(record: dict) -> tuple[dict | None, dict | None, list[str], str]:
    acceptance = record.get("acceptance")
    if not isinstance(acceptance, dict):
        acceptance = record.get("acceptance_pre")
    if not isinstance(acceptance, dict):
        artifacts = record.get("artifacts")
        if isinstance(artifacts, dict) and isinstance(artifacts.get("acceptance"), dict):
            acceptance = artifacts["acceptance"]
    if not isinstance(acceptance, dict):
        return None, None, [], "missing_acceptance_report"

    gates = acceptance.get("gates")
    if not isinstance(gates, dict) or not gates:
        return None, None, [], "missing_acceptance_gates"
    if acceptance.get("evidence_complete") is not True or acceptance.get("evidence_matches_delivery") is not True:
        return None, None, [], "evidence_incomplete_or_unmatched"

    failed_gates: list[str] = []
    for gk, gv in gates.items():
        if gk == "G8_consensus":
            continue
        if not isinstance(gv, dict):
            return None, None, [], "invalid_gate_entry"
        st = str(gv.get("status") or "").strip().lower()
        if st in ("unknown", "error", "timeout", "skipped", ""):
            return None, None, [], "non_terminal_gate_status"
        if st == "failed":
            failed_gates.append(str(gk))
    failed_gates.sort()

    declared_pre = acceptance.get("pre_consensus_failed_gates")
    if declared_pre is not None:
        if not isinstance(declared_pre, list) or sorted(str(x) for x in declared_pre) != failed_gates:
            return None, None, [], "inconsistent_acceptance_gates"

    if not failed_gates:
        return None, None, [], "no_g5_g6_gate_failure"
    if any(g not in _DEDUP_ELIGIBLE_GATES for g in failed_gates):
        return None, None, [], "non_g5_g6_gate_present"

    raw_texts: list[str] = []
    for key in ("blocking_reasons",):
        vals = acceptance.get(key)
        if isinstance(vals, list):
            raw_texts.extend(str(x) for x in vals if isinstance(x, str) and x.strip())
    for key in ("gaps", "blocking_defects"):
        vals = record.get(key)
        if isinstance(vals, list):
            raw_texts.extend(str(x) for x in vals if isinstance(x, str) and x.strip())

    for text in raw_texts:
        gid, _ = _split_gate_prefix(text)
        if gid:
            parts = gid.split("+")
            if any(p not in _G5_G6_GATE_IDS for p in parts):
                return None, None, [], "non_g5_g6_gate_present"

    failing_criteria: list[dict[str, str]] = []
    raw_criteria = acceptance.get("criteria")
    if isinstance(raw_criteria, list):
        for item in raw_criteria:
            if not isinstance(item, dict):
                continue
            st = str(item.get("status") or "").strip().lower()
            if st != "failed":
                continue
            cid = str(item.get("id") or "").strip()
            cat = str(item.get("category") or "").strip().lower()
            if cid:
                failing_criteria.append({"id": cid, "category": cat, "status": st})
    failing_criteria.sort(key=lambda x: (x["category"], x["id"]))

    categories: set[str] = set()
    other_blocking: set[str] = set()
    for gk in failed_gates:
        g_issues = (gates.get(gk) or {}).get("issues") or []
        prefix = "[G5 Interaction] " if gk == "G5_interaction" else "[G6 Visual] "
        for issue in g_issues:
            if not isinstance(issue, str) or not issue.strip():
                continue
            prefixed = issue if issue.strip().startswith("[") else prefix + issue.strip()
            parsed = _parse_g5_g6_summary(prefixed)
            if parsed is not None:
                categories.add(parsed[0])
            else:
                ident = _g5_g6_issue_identity(prefixed)
                if ident:
                    categories.add(ident)
    for text in raw_texts:
        parsed = _parse_g5_g6_summary(text)
        if parsed is not None:
            categories.add(parsed[0])
            continue
        ident = _g5_g6_issue_identity(text)
        if ident:
            categories.add(ident)
            continue
        gid, _ = _split_gate_prefix(text)
        if not gid and not text.startswith(("RELEASE GATE BLOCKED", "[ceo]", "[team_lead]", "[ux_parity_critic]")):
            sig = _issue_signature(text)
            if sig:
                other_blocking.add(sig)

    sorted_categories = sorted(categories)
    sorted_other = sorted(other_blocking)
    if not failing_criteria and not sorted_categories:
        return None, None, [], "missing_acceptance_failure_details"
    repair_focus = [
        f"{c['category']}:{c['id']}" if c["category"] and not c["id"].startswith(c["category"] + ":") else c["id"]
        for c in failing_criteria
    ]
    for cat in sorted_categories:
        if cat not in repair_focus:
            repair_focus.append(cat)

    groups = {
        "failed_gates": failed_gates,
        "failing_criteria": failing_criteria,
        "failure_categories": sorted_categories,
        "other_blocking_groups": sorted_other,
    }
    return acceptance, groups, repair_focus, ""


def _extract_viewports(record: dict, acceptance_groups: dict) -> tuple[list[dict] | None, set[str], str]:
    critic_eval = record.get("critic_eval") if isinstance(record.get("critic_eval"), dict) else {}
    raw = (
        record.get("viewports")
        if record.get("viewports") is not None
        else record.get("viewport")
        if record.get("viewport") is not None
        else critic_eval.get("viewports")
        if critic_eval.get("viewports") is not None
        else critic_eval.get("viewport")
    )
    if raw is None:
        return None, set(), "missing_viewport_metadata"

    items = [raw] if isinstance(raw, (str, dict)) else list(raw) if isinstance(raw, (list, tuple)) else None
    if not items:
        return None, set(), "missing_viewport_metadata"

    normalized: list[dict] = []
    vp_names: set[str] = set()
    for item in items:
        if isinstance(item, str):
            name = item.strip().lower()
            if not name:
                return None, set(), "invalid_viewport_metadata"
            normalized.append({"name": name})
            vp_names.add(name)
        elif isinstance(item, dict):
            raw_name = item.get("name") or item.get("viewport") or item.get("id")
            if not isinstance(raw_name, str) or not raw_name.strip():
                return None, set(), "invalid_viewport_metadata"
            name = raw_name.strip().lower()
            entry: dict[str, object] = {"name": name}
            for dim in ("width", "height"):
                if dim in item and item[dim] is not None:
                    val = item[dim]
                    if isinstance(val, bool) or not isinstance(val, int) or val <= 0:
                        return None, set(), "invalid_viewport_metadata"
                    entry[dim] = val
            for opt in ("dpr", "device_scale_factor", "orientation", "media"):
                if opt in item and item[opt] is not None:
                    try:
                        entry[opt] = _strip_volatile_metadata(item[opt])
                    except ValueError:
                        return None, set(), "invalid_viewport_metadata"
            normalized.append(entry)
            vp_names.add(name)
        else:
            return None, set(), "invalid_viewport_metadata"

    normalized.sort(key=lambda x: json.dumps(x, sort_keys=True, separators=(",", ":")))

    failing_vps: set[str] = set()
    if "G6_visual" in acceptance_groups["failed_gates"]:
        for crit in acceptance_groups["failing_criteria"]:
            cid = str(crit.get("id") or "")
            if cid.startswith("viewport:"):
                failing_vps.add(cid.split("viewport:", 1)[1].strip().lower())
        for cat in acceptance_groups["failure_categories"]:
            if cat == "g6:mobile_viewport":
                failing_vps.add("mobile")
            elif cat == "g6:desktop_visual":
                failing_vps.add("desktop")
        if failing_vps and not failing_vps.issubset(vp_names):
            return None, set(), "failing_viewport_not_declared"

    return normalized, failing_vps, ""


def _extract_artifact_digests(record: dict, failing_viewports: set[str]) -> tuple[list[dict] | None, str]:
    artifacts_dict = record.get("artifacts") if isinstance(record.get("artifacts"), dict) else {}
    raw = (
        record.get("artifact_digests")
        if record.get("artifact_digests") is not None
        else record.get("evaluation_artifacts")
        if record.get("evaluation_artifacts") is not None
        else artifacts_dict.get("evaluation_artifacts")
        if artifacts_dict.get("evaluation_artifacts") is not None
        else artifacts_dict.get("digests")
    )
    if not raw:
        return None, "missing_artifact_digest"

    entries: list[dict[str, str]] = []
    if isinstance(raw, dict):
        for raw_key, raw_val in raw.items():
            name = str(raw_key or "").strip().replace("\\", "/")
            if not name:
                return None, "invalid_artifact_metadata"
            if isinstance(raw_val, str):
                if not _is_valid_digest(raw_val):
                    return None, "missing_or_invalid_artifact_digest"
                entries.append({"name": name, "digest": raw_val.strip().lower(), "viewport": "", "kind": ""})
            elif isinstance(raw_val, dict):
                dig = raw_val.get("digest") or raw_val.get("sha256") or raw_val.get("content_hash")
                if not _is_valid_digest(dig):
                    return None, "missing_or_invalid_artifact_digest"
                entries.append({
                    "name": name,
                    "digest": str(dig).strip().lower(),
                    "viewport": str(raw_val.get("viewport") or "").strip().lower(),
                    "kind": str(raw_val.get("kind") or raw_val.get("role") or "").strip().lower(),
                })
            else:
                return None, "invalid_artifact_metadata"
    elif isinstance(raw, list):
        for item in raw:
            if not isinstance(item, dict):
                return None, "missing_or_invalid_artifact_digest"
            name = str(item.get("name") or item.get("id") or item.get("path") or "").strip().replace("\\", "/")
            dig = item.get("digest") or item.get("sha256") or item.get("content_hash")
            if not name or not _is_valid_digest(dig):
                return None, "missing_or_invalid_artifact_digest"
            entries.append({
                "name": name,
                "digest": str(dig).strip().lower(),
                "viewport": str(item.get("viewport") or "").strip().lower(),
                "kind": str(item.get("kind") or item.get("role") or "").strip().lower(),
            })
    else:
        return None, "invalid_artifact_metadata"

    if not entries:
        return None, "missing_artifact_digest"

    if failing_viewports:
        for vp in failing_viewports:
            vp_re = re.compile(rf"(?:^|[^a-z0-9]){re.escape(vp)}(?:$|[^a-z0-9])", re.I)
            covered = any(
                e["viewport"] == vp or bool(vp_re.search(e["name"])) or bool(vp_re.search(e["kind"]))
                for e in entries
            )
            if not covered:
                return None, "missing_viewport_artifact_digest"

    entries.sort(key=lambda e: (e["name"], e["viewport"], e["kind"], e["digest"]))
    return entries, ""


def _extract_interactions(record: dict, acceptance_groups: dict) -> tuple[dict | None, str]:
    critic_eval = record.get("critic_eval") if isinstance(record.get("critic_eval"), dict) else {}
    g5_failed = "G5_interaction" in acceptance_groups["failed_gates"]
    raw = (
        record.get("interactions")
        if record.get("interactions") is not None
        else record.get("interaction_results")
        if record.get("interaction_results") is not None
        else critic_eval.get("interactions")
        if critic_eval.get("interactions") is not None
        else critic_eval.get("interaction_results")
    )
    top_runner = (
        record.get("interaction_runner_status")
        if record.get("interaction_runner_status") is not None
        else record.get("runner_status")
        if record.get("runner_status") is not None
        else critic_eval.get("runner_status")
    )
    top_input_digest = (
        record.get("interaction_input_digest")
        if record.get("interaction_input_digest") is not None
        else record.get("test_input_digest")
        if record.get("test_input_digest") is not None
        else record.get("input_digest")
    )
    if top_input_digest is not None and not _is_valid_digest(top_input_digest):
        return None, "invalid_interaction_input_digest"

    e2e_passed = record.get("e2e_passed", critic_eval.get("e2e_passed"))
    e2e_total = record.get("e2e_total", critic_eval.get("e2e_total"))
    if e2e_passed is not None and (isinstance(e2e_passed, bool) or not isinstance(e2e_passed, int) or e2e_passed < 0):
        return None, "invalid_e2e_counts"
    if e2e_total is not None and (isinstance(e2e_total, bool) or not isinstance(e2e_total, int) or e2e_total < 0):
        return None, "invalid_e2e_counts"
    if e2e_passed is not None and e2e_total is not None and e2e_passed > e2e_total:
        return None, "invalid_e2e_counts"

    items: list[dict[str, object]] = []
    if raw is not None:
        raw_pairs: list[tuple[str, object]] = []
        if isinstance(raw, dict):
            raw_pairs = [(str(k), v) for k, v in raw.items()]
        elif isinstance(raw, list):
            for entry in raw:
                if not isinstance(entry, dict):
                    return None, "invalid_interaction_entry"
                ident = str(entry.get("id") or entry.get("name") or entry.get("test_id") or entry.get("scenario") or "").strip()
                raw_pairs.append((ident, entry))
        else:
            return None, "invalid_interaction_entry"

        seen_interaction_keys: set[tuple[str, str]] = set()
        for ident, val in raw_pairs:
            clean_id = ident.strip()
            if not clean_id:
                return None, "missing_interaction_identity"
            if isinstance(val, dict):
                status = _normalize_interaction_status(val.get("status", val.get("outcome", val.get("result"))))
                if not status:
                    return None, "invalid_interaction_status"
                item_runner = val.get("runner_status", top_runner)
                if item_runner is not None:
                    if not isinstance(item_runner, str) or item_runner.strip().lower() not in _HEALTHY_RUNNER_STATUSES:
                        return None, "runner_unavailable"
                cause_raw = (
                    val.get("failure_reason")
                    or val.get("error")
                    or val.get("error_code")
                    or val.get("failure_code")
                    or val.get("assertion")
                    or val.get("reason")
                )
                cause = _normalize_failure_text(cause_raw)
                has_input = False
                input_norm: object = None
                if val.get("input_digest") is not None:
                    if not _is_valid_digest(val.get("input_digest")):
                        return None, "invalid_interaction_input_digest"
                    input_norm = {"digest": str(val["input_digest"]).strip().lower()}
                    has_input = True
                elif "input" in val or "inputs" in val or "fixture" in val:
                    raw_in = val.get("input", val.get("inputs", val.get("fixture")))
                    try:
                        input_norm = _strip_volatile_metadata(raw_in)
                    except ValueError:
                        return None, "invalid_interaction_input"
                    has_input = raw_in is not None
                elif top_input_digest is not None:
                    input_norm = {"digest": str(top_input_digest).strip().lower()}
                    has_input = True

                if g5_failed and status != "passed":
                    if not cause:
                        return None, "missing_interaction_failure_cause"
                    if item_runner is None:
                        return None, "missing_interaction_runner_status"
                    if not has_input:
                        return None, "missing_interaction_input"

                vp_norm = str(val.get("viewport") or "").strip().lower()
                ikey = (clean_id, vp_norm)
                if ikey in seen_interaction_keys:
                    return None, "duplicate_interaction_identity"
                seen_interaction_keys.add(ikey)
                items.append({
                    "id": clean_id,
                    "status": status,
                    "failure_reason": cause,
                    "runner_status": str(item_runner).strip().lower() if isinstance(item_runner, str) else "",
                    "input": input_norm,
                    "viewport": vp_norm,
                })
            else:
                status = _normalize_interaction_status(val)
                if not status:
                    return None, "invalid_interaction_status"
                if g5_failed and status != "passed":
                    return None, "incomplete_g5_interaction_evidence"
                ikey = (clean_id, "")
                if ikey in seen_interaction_keys:
                    return None, "duplicate_interaction_identity"
                seen_interaction_keys.add(ikey)
                items.append({
                    "id": clean_id,
                    "status": status,
                    "failure_reason": "",
                    "runner_status": str(top_runner).strip().lower() if isinstance(top_runner, str) else "",
                    "input": {"digest": str(top_input_digest).strip().lower()} if top_input_digest else None,
                    "viewport": "",
                })

    if g5_failed and not items:
        return None, "missing_interaction_identities"
    if e2e_total is not None and e2e_total > 0:
        if len(items) < e2e_total:
            return None, "incomplete_interaction_identities"
        if e2e_passed is not None:
            expected_failed = e2e_total - e2e_passed
            actual_failed = sum(1 for item in items if item["status"] != "passed")
            if actual_failed != expected_failed:
                return None, "inconsistent_interaction_counts"

    items.sort(key=lambda item: (str(item["id"]), str(item["viewport"]), str(item["status"])))
    return {
        "e2e_passed": e2e_passed,
        "e2e_total": e2e_total,
        "items": items,
    }, ""


def _is_valid_prior_consensus_rejection(prior: object) -> tuple[bool, str]:
    if not isinstance(prior, dict):
        return False, "missing_prior_rejection"
    if str(prior.get("status") or "").strip().lower() != "rejected":
        return False, "prior_consensus_not_valid_rejection"
    cp = prior.get("consensus_passed")
    if cp is True or cp == 1 or cp is None or cp not in (False, 0):
        return False, "prior_consensus_not_valid_rejection"
    if prior.get("version_mismatch") is True or prior.get("consensus_deferred") is True or prior.get("consensus_votes_incomplete") is True:
        return False, "prior_consensus_incomplete"
    if "completed_at" in prior and not str(prior.get("completed_at") or "").strip():
        return False, "prior_consensus_incomplete"
    if not str(prior.get("completed_at") or "").strip() and prior.get("consensus_completed") is not True:
        return False, "prior_consensus_incomplete"
    if _has_runner_or_infra_fault(prior):
        return False, "prior_had_infra_or_runner_fault"
    return True, ""


def consensus_evidence_fingerprint(
    mission: dict,
    evidence: dict,
    *,
    is_resume: bool = False,
    infra_retry_reason: str = "",
    allow_explicit_context: bool = False,
    require_immutable_policy: bool = False,
) -> dict:
    """Build a pure, zero-I/O canonical fingerprint for website G5/G6 consensus evidence.

    Never scans the workspace, never reads artifact files, never accepts abridged
    `vote_evidence()` output, and fails closed (`ok=False`) on missing digests,
    unsupported schemas, non-G5/G6 gates, runner faults, or checkpoint resume.
    When `require_immutable_policy=True`, never reconstructs historical policy or
    verification_context from `mission`; requires immutable snapshots/digests
    attached to `evidence`.
    """
    def _fail(reason: str) -> dict:
        return {
            "ok": False,
            "fingerprint": "",
            "schema_version": CONSENSUS_EVIDENCE_SCHEMA_VERSION,
            "reason": reason,
            "components": {},
            "component_digests": {},
            "repair_focus": [],
        }

    if not isinstance(mission, dict) or not isinstance(evidence, dict):
        return _fail("invalid_evidence_type")
    if _has_abridged_evidence(evidence):
        return _fail("abridged_evidence_rejected")
    if str(evidence.get("status") or "").strip().lower() == "approved" or evidence.get("consensus_passed") in (True, 1):
        return _fail("already_approved_record")

    raw_schema = evidence.get("schema_version", evidence.get("evidence_schema_version"))
    if raw_schema is not None:
        if isinstance(raw_schema, bool) or str(raw_schema).strip().lower() not in _SUPPORTED_CONSENSUS_EVIDENCE_SCHEMAS:
            return _fail("unsupported_schema_version")

    playbook_key = str(mission.get("playbook_key") or "").strip().lower()
    if playbook_key not in _WEBSITE_PLAYBOOK_KEYS:
        return _fail("non_website_mission")

    mission_id = str(mission.get("id") or "").strip()
    workspace_path = str(mission.get("workspace_path") or "").strip()
    if not mission_id or not workspace_path:
        return _fail("missing_mission_identity")
    ev_mission_id = str(evidence.get("mission_id") or "").strip()
    if ev_mission_id and ev_mission_id != mission_id:
        mission_id = ev_mission_id if allow_explicit_context else ""
        if not mission_id:
            return _fail("mission_id_mismatch")

    if _has_resume_or_recovery_flag(mission, evidence, is_resume=is_resume):
        return _fail("checkpoint_resume_active")
    if _has_runner_or_infra_fault(evidence, infra_retry_reason=infra_retry_reason):
        return _fail("runner_fault_or_infra_retry")

    is_historical = _is_historical_consensus_record(evidence)
    explicit_ctx = evidence.get("verification_context")
    if explicit_ctx is None and isinstance(evidence.get("acceptance"), dict):
        explicit_ctx = evidence["acceptance"].get("verification_context")
    if require_immutable_policy:
        if explicit_ctx is None or not str(explicit_ctx).strip():
            return _fail("missing_historical_verification_context")
        norm_ctx = _normalize_sha256_digest(explicit_ctx)
        if norm_ctx is None:
            return _fail("invalid_verification_context")
        ver_ctx = norm_ctx
    else:
        if is_historical and (explicit_ctx is None or not str(explicit_ctx).strip()):
            return _fail("missing_historical_verification_context")
        ver_ctx = verification_context(mission)
        if explicit_ctx is not None:
            norm_ctx = _normalize_sha256_digest(explicit_ctx)
            if norm_ctx is None:
                return _fail("invalid_verification_context")
            if allow_explicit_context:
                ver_ctx = norm_ctx
            elif norm_ctx != ver_ctx:
                return _fail("verification_context_mismatch")

    candidate_digest, err = _extract_candidate_digest(evidence)
    if err or candidate_digest is None:
        return _fail(err or "missing_candidate_digest")

    acceptance, acceptance_groups, repair_focus, err = _extract_acceptance_groups(evidence)
    if err or acceptance is None or acceptance_groups is None:
        return _fail(err or "missing_acceptance_report")

    policy, err = _extract_policy_snapshot(
        None if require_immutable_policy else mission,
        evidence,
        acceptance,
        require_immutable=require_immutable_policy,
    )
    if err or policy is None:
        return _fail(err or "missing_policy_version")

    viewports, failing_vps, err = _extract_viewports(evidence, acceptance_groups)
    if err or viewports is None:
        return _fail(err or "missing_viewport_metadata")

    artifact_digests, err = _extract_artifact_digests(evidence, failing_vps)
    if err or artifact_digests is None:
        return _fail(err or "missing_artifact_digest")

    interactions, err = _extract_interactions(evidence, acceptance_groups)
    if err or interactions is None:
        return _fail(err or "missing_interaction_identities")

    components = {
        "mission_id": mission_id,
        "verification_context": ver_ctx,
        "candidate_digest": candidate_digest,
        "viewports": viewports,
        "artifact_digests": artifact_digests,
        "interactions": interactions,
        "acceptance_failure_groups": acceptance_groups,
        "policy": policy,
    }
    component_digests: dict[str, str] = {}
    for key, val in components.items():
        dig = _canonical_json_digest(val)
        if dig is None:
            return _fail("invalid_metadata_value")
        component_digests[key] = dig

    full_digest = _canonical_json_digest({
        "schema_version": CONSENSUS_EVIDENCE_SCHEMA_VERSION,
        "components": components,
    })
    if full_digest is None:
        return _fail("invalid_metadata_value")

    return {
        "ok": True,
        "fingerprint": full_digest,
        "schema_version": CONSENSUS_EVIDENCE_SCHEMA_VERSION,
        "reason": "ok",
        "components": components,
        "component_digests": component_digests,
        "repair_focus": repair_focus,
    }


def classify_consensus_evidence(
    mission: dict,
    current_evidence: dict,
    prior_rejection: dict | None,
    *,
    prior_mission: dict | None = None,
    is_resume: bool = False,
    infra_retry_reason: str = "",
) -> dict:
    """Shadow-mode pure classifier returning `equivalent`, `changed`, or `unknown`.

    Predicts whether a repeated website G5/G6 consensus evaluation operates on
    provably unchanged evidence without altering dispatch, acceptance, or
    `pending_verification()` contracts.
    """
    def _result(
        classification: str,
        reason: str,
        *,
        current_fp: str = "",
        prior_fp: str = "",
        changed_components: list[str] | None = None,
        repair_focus: list[str] | None = None,
    ) -> dict:
        avoid = classification == "equivalent"
        return {
            "classification": classification,
            "reason": reason,
            "shadow_only": True,
            "would_avoid_consensus": avoid,
            "recommended_action": "repair_or_collect_new_evidence" if avoid else "evaluate_consensus",
            "current_fingerprint": current_fp,
            "prior_fingerprint": prior_fp,
            "changed_components": list(changed_components or []),
            "repair_focus": list(repair_focus or []),
        }

    cur = consensus_evidence_fingerprint(
        mission,
        current_evidence,
        is_resume=is_resume,
        infra_retry_reason=infra_retry_reason,
    )
    if not cur["ok"]:
        return _result("unknown", cur["reason"])

    prior_ok, prior_err = _is_valid_prior_consensus_rejection(prior_rejection)
    if not prior_ok or not isinstance(prior_rejection, dict):
        return _result("unknown", prior_err, current_fp=cur["fingerprint"], repair_focus=cur["repair_focus"])

    # Always require immutable historical policy & verification_context attached to prior_rejection.
    # Never reconstruct historical policy from the live mission or an unanchored prior_mission dict.
    prev = consensus_evidence_fingerprint(
        mission,
        prior_rejection,
        allow_explicit_context=False,
        require_immutable_policy=True,
    )
    if not prev["ok"]:
        return _result("unknown", f"prior_{prev['reason']}", current_fp=cur["fingerprint"], repair_focus=cur["repair_focus"])

    if prior_mission is not None:
        if not isinstance(prior_mission, dict):
            return _result("unknown", "invalid_prior_mission", current_fp=cur["fingerprint"], repair_focus=cur["repair_focus"])
        if str(prior_mission.get("id") or "").strip() != str(mission.get("id") or "").strip():
            return _result("unknown", "prior_mission_id_mismatch", current_fp=cur["fingerprint"], repair_focus=cur["repair_focus"])
        prev_verified = consensus_evidence_fingerprint(
            prior_mission,
            prior_rejection,
            allow_explicit_context=False,
            require_immutable_policy=False,
        )
        if not prev_verified["ok"]:
            return _result("unknown", f"prior_{prev_verified['reason']}", current_fp=cur["fingerprint"], repair_focus=cur["repair_focus"])
        if prev_verified["fingerprint"] != prev["fingerprint"]:
            return _result("unknown", "prior_mission_provenance_mismatch", current_fp=cur["fingerprint"], repair_focus=cur["repair_focus"])

    if cur["fingerprint"] == prev["fingerprint"]:
        return _result(
            "equivalent",
            "equivalent_g5_g6_evidence",
            current_fp=cur["fingerprint"],
            prior_fp=prev["fingerprint"],
            repair_focus=cur["repair_focus"],
        )

    changed = [
        key
        for key in cur["component_digests"]
        if cur["component_digests"][key] != prev["component_digests"].get(key)
    ]
    return _result(
        "changed",
        "evidence_changed",
        current_fp=cur["fingerprint"],
        prior_fp=prev["fingerprint"],
        changed_components=changed,
        repair_focus=cur["repair_focus"],
    )


def replay_consensus_evidence_shadow(mission: dict, records: list[dict]) -> dict:
    """Offline shadow replay over ordered consensus records without mutating mission state."""
    events: list[dict] = []
    last_valid_rejection: dict | None = None
    counts = {"equivalent": 0, "changed": 0, "unknown": 0}

    for idx, rec in enumerate(records or []):
        is_hist_rejected = isinstance(rec, dict) and str(rec.get("status") or "").strip().lower() == "rejected"
        if last_valid_rejection is None:
            if isinstance(rec, dict):
                fp = consensus_evidence_fingerprint(
                    mission,
                    rec,
                    require_immutable_policy=is_hist_rejected,
                )
                if fp["ok"] and is_hist_rejected:
                    fp_cur = consensus_evidence_fingerprint(mission, rec)
                    if not fp_cur["ok"]:
                        fp = fp_cur
            else:
                fp = {"ok": False, "reason": "invalid_evidence_type", "fingerprint": "", "repair_focus": []}
            ev = {
                "index": idx,
                "classification": "unknown",
                "reason": "no_prior_valid_rejection" if fp["ok"] else fp["reason"],
                "shadow_only": True,
                "would_avoid_consensus": False,
                "recommended_action": "evaluate_consensus",
                "current_fingerprint": fp["fingerprint"],
                "prior_fingerprint": "",
                "changed_components": [],
                "repair_focus": list(fp["repair_focus"]),
            }
        else:
            if is_hist_rejected:
                fp_hist = consensus_evidence_fingerprint(mission, rec, require_immutable_policy=True)
                if not fp_hist["ok"]:
                    ev = {
                        "index": idx,
                        "classification": "unknown",
                        "reason": fp_hist["reason"],
                        "shadow_only": True,
                        "would_avoid_consensus": False,
                        "recommended_action": "evaluate_consensus",
                        "current_fingerprint": "",
                        "prior_fingerprint": "",
                        "changed_components": [],
                        "repair_focus": [],
                    }
                else:
                    res = classify_consensus_evidence(mission, rec, last_valid_rejection)
                    ev = {"index": idx, **res}
            else:
                res = classify_consensus_evidence(mission, rec, last_valid_rejection)
                ev = {"index": idx, **res}

        counts[ev["classification"]] += 1
        events.append(ev)

        next_anchor: dict | None = None
        if isinstance(rec, dict):
            valid_prior, _ = _is_valid_prior_consensus_rejection(rec)
            if valid_prior:
                fp_cur = consensus_evidence_fingerprint(mission, rec)
                fp_hist = consensus_evidence_fingerprint(
                    mission,
                    rec,
                    require_immutable_policy=True,
                )
                if fp_cur["ok"] and fp_hist["ok"]:
                    next_anchor = rec
        last_valid_rejection = next_anchor

    total = len(events)
    return {
        "shadow_only": True,
        "total_records": total,
        "equivalent_count": counts["equivalent"],
        "changed_count": counts["changed"],
        "unknown_count": counts["unknown"],
        "avoidable_consensus_calls": counts["equivalent"],
        "avoidable_ratio": round(counts["equivalent"] / total, 4) if total else 0.0,
        "events": events,
    }
