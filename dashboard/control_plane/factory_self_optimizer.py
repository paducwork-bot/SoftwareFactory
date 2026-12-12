"""Phase 14 Factory-First 24/7 Self-Optimization Intelligence Engine.

Collects real operational telemetry across the entire SoftwareFactory ecosystem
and turns it into high-leverage, file-verified self-optimization opportunities for
SoftwareFactory (`factory`) BEFORE optimizing downstream projects:

  1. Multi-Session Chat & Planning Intelligence (`conversations`, `chat_messages`, `chat_jobs`, `work_items`)
     - Extracts consensus plans (like 3-agent Planning Group sessions), human pain points,
       failed/interrupted chat jobs, and human-intervened work items.
  2. Human Feedback & Review Overrides
     - Human-rejected Kaizen branches, mission human directives/reopens, and review overrides.
  3. Real Operational Errors & Check/Optimization Pipeline Health (`runs`, `findings`, `kaizen_cycles`)
     - Recurring CLI/adapter failures, noisy/open findings, and Kaizen rejection/veto root causes
       so Factory's error-checking and optimization pipelines get steadily sharper.
  4. Website Rebuild Flow by Link (`missions`, `mission_iterations`, `mission_events`, `mission_obligations`)
     - Model failover storms, consensus rejection loops, wall-cap salvages, fast-gate failures,
       and unverified obligations so Factory's web-app build & reverse-engineering flow reaches 100%.
  5. Autonomous Multi-Agent Self-Audit (`run_factory_multi_agent_self_audit`)
     - Replicates the 3-perspective Critic (GPT-6.3-Astra) + Pragmatist/Architect consensus workflow
       strictly READ-ONLY on Factory's real files + live telemetry digest.
"""

from __future__ import annotations

import json
import math
import re
import threading
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

from .contracts import utc_now_iso
from .kaizen_benchmark import _fingerprint
from .mission_engine import _classify_gateway_failure
from .mission_playbooks import (
    MAJOR_CRITIC_DEFAULT_GATEWAY,
    MAJOR_CRITIC_DEFAULT_MODEL,
    choose_diverse_model_for_role,
    resolve_asymmetric_gateway_roles,
)
from .path_policy import is_sensitive_path, is_test_or_verification_path
from .routines import LearningSignalExtractor

DEFAULT_FACTORY_MISSION_GOAL = (
    "Ưu tiên 24/7 tối ưu chính SoftwareFactory trước: tổng hợp tín hiệu từ nhiều session "
    "chat/planning, human feedback, lỗi thực tế (runs/findings/kaizen) và luồng làm lại website "
    "theo link (missions) để chuẩn hóa luồng build app web, luồng check lỗi, tự đề xuất nâng cấp "
    "chính quy trình tự cải tiến (Meta-Kaizen), và tự động áp dụng + deploy mọi cải tiến đã kiểm chứng."
)

VALID_FOCUS_MODES: tuple[str, ...] = ("factory_first", "factory_only", "all_projects")

FACTORY_SELF_OPT_CATEGORIES: frozenset[str] = frozenset({
    "factory_website_flow_hardening",
    "factory_error_and_qa_hardening",
    "factory_session_feedback_upgrade",
    "factory_reliability_fix",
    "factory_director_self_audit",
    "factory_kaizen_meta_upgrade",
})

_NON_FACTORY_PREFIXES: tuple[str, ...] = (
    "projects/",
    "archive/",
    "releases/",
    "assessments/",
    "sandbox/",
    "Backups/",
    "public/",
    "dashboard/data/",
    "shared/chrome-profiles/",
    "shared/credentials/",
    "shared/resource-registry/evaluations/",
)

_HUMAN_SIGNAL_RE = re.compile(
    r"(?:lỗi|chậm|treo|tối ưu|nâng cấp|cải thiện|vấn đề|không chạy|không hoạt động|thất bại|"
    r"director|mission|website|build|check lỗi|feedback|audit|timeout|fail|error|broken|bug|slow|fix)",
    re.I,
)

_FACTORY_FILE_REF_RE = re.compile(
    r"\b((?:dashboard|scripts|shared|standards|knowledge-base)/[A-Za-z0-9_./-]+\.(?:py|js|mjs|ts|tsx|html|css|sh|sql|md|json))\b"
)

_MODEL_FAILOVER_DETAIL_RE = re.compile(r"`([^`]+)`")

_CHAT_JOBS_SAMPLE_LIMIT = 20
_WORK_ITEMS_SAMPLE_LIMIT = 15
_SELF_AUDIT_DIGEST_MAX_CHARS = 9500
_USER_CANCELLED_REASONS: frozenset[str] = frozenset({"cancelled_by_user"})
_DIGEST_TOP_SOURCES: tuple[str, ...] = ("sessions", "human_feedback", "errors", "kaizen_health", "website_missions")

# Priority order: (source_name, min_budget_share, max_str_chars_per_field)
_DIGEST_SOURCE_PRIORITY: tuple[tuple[str, float, int], ...] = (
    ("website_missions", 0.26, 220),
    ("errors", 0.22, 220),
    ("kaizen_health", 0.16, 220),
    ("human_feedback", 0.16, 200),
    ("sessions", 0.20, 160),
)

_DIGEST_LIST_PRIORITY: dict[str, tuple[str, ...]] = {
    "website_missions": ("model_failover_hotspots", "recurring_gaps", "unverified_obligations_by_category", "missions"),
    "errors": ("failed_runs_by_family", "noisy_findings", "findings_by_category"),
    "kaizen_health": ("sample_rejection_reasons",),
    "human_feedback": ("rejected_kaizen_branches", "mission_directives_and_reopens", "review_overrides_sample", "learning_recommendations"),
    "sessions": (
        "failed_or_interrupted_chat_jobs", "final_consensus_plans", "mentioned_factory_files",
        "human_intervened_work_items", "blocked_without_intervention_work_items",
        "failed_without_intervention_work_items", "unknown_intervention_work_items",
        "human_friction_messages", "factory_planning_sessions",
        "cancelled_by_user_chat_jobs", "cancelled_unspecified_chat_jobs",
    ),
}


def _classify_chat_job_outcome(status: Any, reason: Any) -> str:
    st = str(status or "").strip().lower()
    if st in ("failed", "interrupted"):
        return st
    if st == "cancelled":
        rs = str(reason or "").strip().lower()
        return "cancelled_by_user" if rs in _USER_CANCELLED_REASONS else "cancelled_unspecified"
    return "other"


def _parse_non_negative_int(raw: Any) -> int | None:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw if raw >= 0 else None
    try:
        if isinstance(raw, float):
            return int(raw) if math.isfinite(raw) and raw >= 0 and raw.is_integer() else None
        if isinstance(raw, str):
            s = raw.strip()
            return int(s) if (s and s.isascii() and s.isdigit()) else None
    except (TypeError, ValueError, OverflowError):
        return None
    return None


def _classify_work_item_bucket(status: Any, interventions_raw: Any) -> str:
    """Mutually exclusive work-item bucket without coercing NULL/invalid interventions to 0."""
    interv = _parse_non_negative_int(interventions_raw)
    if interv is not None and interv > 0:
        return "human_intervened"
    if interv == 0:
        st = str(status or "").strip().lower()
        if st == "blocked":
            return "blocked_without_intervention"
        if st == "failed":
            return "failed_without_intervention"
    return "unknown_intervention"


_COMPACT_JSON_ENCODER = json.JSONEncoder(ensure_ascii=False, separators=(",", ":"), default=str)
_dumps_compact = _COMPACT_JSON_ENCODER.encode
_KNOWN_KEY_JSON: dict[str, str] = {
    f: _dumps_compact(f) for fields in _DIGEST_LIST_PRIORITY.values() for f in fields
}


def _bound_digest_value(value: Any, *, max_str: int = 180, depth: int = 0) -> Any:
    if value is None or isinstance(value, (bool, int)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, str):
        s = value.strip()
        return (s[: max(1, max_str - 1)] + "…") if len(s) > max_str else s
    if depth >= 5:
        s = str(value).strip()
        return (s[: max(1, max_str - 1)] + "…") if len(s) > max_str else s
    if isinstance(value, dict):
        return {
            str(k): _bound_digest_value(v, max_str=max_str, depth=depth + 1)
            for k, v in value.items()
        }
    if isinstance(value, (list, tuple)):
        nested_str = min(max_str, 140)
        return [_bound_digest_value(item, max_str=nested_str, depth=depth + 1) for item in value]
    s = str(value).strip()
    return (s[: max(1, max_str - 1)] + "…") if len(s) > max_str else s


def _pack_self_audit_digest_json(
    signal_digest: dict[str, Any] | None,
    *,
    max_chars: int = _SELF_AUDIT_DIGEST_MAX_CHARS,
) -> str:
    """Pack a non-mutating, valid JSON copy of signal_digest strictly within max_chars.

    Preserves generated_at, lookback_days, summary_counts and all 5 sources even when empty.
    Lazily bounds/serializes list items at most once, reusing their JSON strings and lengths
    across allocation passes and final assembly. Raises ValueError if max_chars cannot fit
    mandatory metadata.
    """
    limit = _parse_non_negative_int(max_chars)
    if limit is None or limit <= 0:
        raise ValueError(f"max_chars must be a positive integer, got {max_chars!r}")
    raw_digest = signal_digest if isinstance(signal_digest, dict) else {}

    raw_sc = raw_digest.get("summary_counts")
    summary_counts = (
        {str(k): _bound_digest_value(v, max_str=120) for k, v in raw_sc.items()}
        if isinstance(raw_sc, dict)
        else {}
    )
    raw_lookback = raw_digest.get("lookback_days")
    packed: dict[str, Any] = {
        "generated_at": _bound_digest_value(raw_digest.get("generated_at") or "", max_str=64),
        "lookback_days": raw_lookback if isinstance(raw_lookback, int) and not isinstance(raw_lookback, bool) else 0,
        "summary_counts": summary_counts,
    }

    str_cap_by_source = {src: cap for src, _share, cap in _DIGEST_SOURCE_PRIORITY}
    raw_lists: dict[str, dict[str, list[Any]]] = {}
    ordered_fields: dict[str, list[str]] = {}
    kept_counts: dict[str, dict[str, int]] = {}
    input_totals: dict[str, int] = {}

    for src_name in _DIGEST_TOP_SOURCES:
        src_dict = raw_digest.get(src_name) if isinstance(raw_digest.get(src_name), dict) else {}
        str_cap = str_cap_by_source.get(src_name, 180)
        out_src: dict[str, Any] = {}
        list_fields: dict[str, list[Any]] = {}
        for k, v in src_dict.items():
            sk = str(k)
            if sk in ("omitted_count", "omitted_by_field"):
                continue
            if isinstance(v, list):
                list_fields[sk] = v
                out_src[sk] = []
            else:
                out_src[sk] = _bound_digest_value(v, max_str=str_cap)

        ordered = [p for p in _DIGEST_LIST_PRIORITY.get(src_name, ()) if p in list_fields]
        ordered.extend(extra for extra in sorted(list_fields) if extra not in ordered)
        obf = {f: len(list_fields[f]) for f in ordered if list_fields[f]}
        tot_om = sum(obf.values())
        out_src["omitted_count"] = tot_om
        if obf:
            out_src["omitted_by_field"] = obf

        packed[src_name] = out_src
        raw_lists[src_name] = list_fields
        ordered_fields[src_name] = ordered
        kept_counts[src_name] = {f: 0 for f in ordered}
        input_totals[src_name] = tot_om

    include_omitted_by_field = True

    # Measure skeleton with worst-case omitted metadata; compact progressively if > limit.
    base_json = _dumps_compact(packed)
    if len(base_json) > limit:
        for src_name in _DIGEST_TOP_SOURCES:
            out_src = packed[src_name]
            for k in list(out_src):
                if k not in ("omitted_count", "omitted_by_field") and not isinstance(out_src[k], list):
                    out_src[k] = _bound_digest_value(out_src[k], max_str=48)
        packed["summary_counts"] = {
            k: _bound_digest_value(v, max_str=48) for k, v in packed["summary_counts"].items()
        }
        base_json = _dumps_compact(packed)
    if len(base_json) > limit:
        include_omitted_by_field = False
        for src_name in _DIGEST_TOP_SOURCES:
            packed[src_name].pop("omitted_by_field", None)
        base_json = _dumps_compact(packed)
    if len(base_json) > limit:
        for src_name in _DIGEST_TOP_SOURCES:
            for fname in list(ordered_fields[src_name]):
                if not raw_lists[src_name][fname]:
                    packed[src_name].pop(fname, None)
                    ordered_fields[src_name].remove(fname)
        base_json = _dumps_compact(packed)
    if len(base_json) > limit:
        for src_name in _DIGEST_TOP_SOURCES:
            out_src = packed[src_name]
            ordered_fields[src_name] = []
            for k in list(out_src):
                if k != "omitted_count" and (isinstance(out_src[k], list) or not isinstance(out_src[k], (int, float)) or isinstance(out_src[k], bool)):
                    out_src.pop(k, None)
        base_json = _dumps_compact(packed)
    if len(base_json) > limit:
        for src_name in _DIGEST_TOP_SOURCES:
            packed[src_name] = {"omitted_count": input_totals[src_name]}
        packed["summary_counts"] = {
            k: _bound_digest_value(v, max_str=24) for k, v in packed["summary_counts"].items()
        }
        base_json = _dumps_compact(packed)
    if len(base_json) > limit:
        raise ValueError(
            f"max_chars={limit} is insufficient for mandatory self-audit digest metadata (minimum {len(base_json)} chars)"
        )

    available = limit - len(base_json)
    if available <= 0 or not any(raw_lists[s][f] for s in _DIGEST_TOP_SOURCES for f in ordered_fields[s]):
        return base_json

    key_json: dict[str, dict[str, str]] = {
        src: {f: (_KNOWN_KEY_JSON.get(f) or _dumps_compact(f)) for f in ordered_fields[src]}
        for src in _DIGEST_TOP_SOURCES
    }
    key_json_len: dict[str, dict[str, int]] = {
        src: {f: len(kj) for f, kj in kmap.items()}
        for src, kmap in key_json.items()
    }
    kept_item_jsons: dict[str, dict[str, list[str]]] = {
        src: {f: [] for f in ordered_fields[src]}
        for src in _DIGEST_TOP_SOURCES
    }

    def _omitted_meta_len(src_name: str, tot: int, obf: dict[str, int] | None) -> int:
        meta_len = len(str(tot))
        if include_omitted_by_field and obf:
            k_lens = key_json_len[src_name]
            # 20 chars for ',"omitted_by_field":' + 1 for '{'; per-entry +2 accounts for ':' and ','/'}'
            meta_len += 21 + sum(k_lens[k] + 2 + len(str(v)) for k, v in obf.items())
        return meta_len

    current_len = len(base_json)
    omitted_meta_len: dict[str, int] = {
        src: _omitted_meta_len(
            src,
            packed[src]["omitted_count"],
            packed[src].get("omitted_by_field") if include_omitted_by_field else None,
        )
        for src in _DIGEST_TOP_SOURCES
    }

    def _sync_omitted(src_name: str) -> None:
        nonlocal current_len
        out_src = packed[src_name]
        obf: dict[str, int] = {}
        tot = 0
        for fname, items in raw_lists[src_name].items():
            om = len(items) - kept_counts[src_name].get(fname, 0)
            if om > 0:
                obf[fname] = om
                tot += om
        out_src["omitted_count"] = tot
        if include_omitted_by_field and obf:
            out_src["omitted_by_field"] = obf
            new_meta_len = _omitted_meta_len(src_name, tot, obf)
        else:
            out_src.pop("omitted_by_field", None)
            new_meta_len = _omitted_meta_len(src_name, tot, None)
        current_len += new_meta_len - omitted_meta_len[src_name]
        omitted_meta_len[src_name] = new_meta_len

    # Cache (item_json, item_len) across both allocation passes so each item is serialized at most once.
    pending_cache: dict[tuple[str, str], tuple[str, int]] = {}

    def _try_add_next(src_name: str, fname: str, budget_left: int) -> int:
        nonlocal current_len
        raw_items = raw_lists[src_name][fname]
        idx = kept_counts[src_name][fname]
        if idx >= len(raw_items):
            return -1
        key = (src_name, fname)
        cand = pending_cache.get(key)
        if cand is None:
            bounded = _bound_digest_value(raw_items[idx], max_str=str_cap_by_source.get(src_name, 180))
            item_json = _dumps_compact(bounded)
            cand = (item_json, len(item_json))
            pending_cache[key] = cand
        item_json, item_len = cand
        cost = item_len if idx == 0 else (item_len + 1)
        if cost > budget_left:
            return -1
        kept_item_jsons[src_name][fname].append(item_json)
        kept_counts[src_name][fname] = idx + 1
        current_len += cost
        pending_cache.pop(key, None)
        return cost

    # Phase 1: Guaranteed minimum budget floor per source (1st representative item, then priority fill)
    for src_name, share, _cap in _DIGEST_SOURCE_PRIORITY:
        src_budget = int(available * share)
        if src_budget <= 0 or not ordered_fields[src_name]:
            continue
        changed = False
        for fname in ordered_fields[src_name]:
            cost = _try_add_next(src_name, fname, src_budget)
            if cost >= 0:
                src_budget -= cost
                changed = True
        for fname in ordered_fields[src_name]:
            while src_budget > 0:
                cost = _try_add_next(src_name, fname, src_budget)
                if cost < 0:
                    break
                src_budget -= cost
                changed = True
        if changed:
            _sync_omitted(src_name)

    # Phase 2: Reallocate unused capacity (empty-source floors + freed omitted_by_field bytes) by priority
    surplus = max(0, limit - current_len)
    if surplus > 0:
        for only_unrepresented in (True, False):
            for src_name, _share, _cap in _DIGEST_SOURCE_PRIORITY:
                if surplus <= 0:
                    break
                changed = False
                for fname in ordered_fields[src_name]:
                    if only_unrepresented:
                        if kept_counts[src_name][fname] == 0:
                            cost = _try_add_next(src_name, fname, surplus)
                            if cost >= 0:
                                surplus -= cost
                                changed = True
                    else:
                        while surplus > 0:
                            cost = _try_add_next(src_name, fname, surplus)
                            if cost < 0:
                                break
                            surplus -= cost
                            changed = True
                if changed:
                    _sync_omitted(src_name)

    if current_len > limit:
        for src_name, _share, _cap in reversed(_DIGEST_SOURCE_PRIORITY):
            for fname in reversed(ordered_fields[src_name]):
                while kept_counts[src_name][fname] > 0 and current_len > limit:
                    popped_len = len(kept_item_jsons[src_name][fname].pop())
                    kept_counts[src_name][fname] -= 1
                    current_len -= popped_len if kept_counts[src_name][fname] == 0 else (popped_len + 1)
                    _sync_omitted(src_name)
                if current_len <= limit:
                    break
            if current_len <= limit:
                break

    def _render_packed() -> str:
        top_parts = [
            f'"generated_at":{_dumps_compact(packed["generated_at"])}',
            f'"lookback_days":{int(packed["lookback_days"])}',
            f'"summary_counts":{_dumps_compact(packed["summary_counts"])}',
        ]
        for src_name in _DIGEST_TOP_SOURCES:
            src_lists = kept_item_jsons[src_name]
            src_keys = key_json[src_name]
            src_parts: list[str] = []
            for k, v in packed[src_name].items():
                if k in src_lists:
                    src_parts.append(f'{src_keys[k]}:[{",".join(src_lists[k])}]')
                elif k == "omitted_count":
                    src_parts.append(f'"omitted_count":{v}')
                elif k == "omitted_by_field":
                    obf_parts = ",".join(f"{src_keys[fk]}:{fv}" for fk, fv in v.items())
                    src_parts.append(f'"omitted_by_field":{{{obf_parts}}}')
                elif type(v) is int:
                    src_parts.append(f'{_dumps_compact(k)}:{v}')
                else:
                    src_parts.append(f'{_dumps_compact(k)}:{_dumps_compact(v)}')
            top_parts.append(f'"{src_name}":{{{",".join(src_parts)}}}')
        return "{" + ",".join(top_parts) + "}"

    result = _render_packed()
    if len(result) > limit:
        for src_name, _share, _cap in reversed(_DIGEST_SOURCE_PRIORITY):
            for fname in reversed(ordered_fields[src_name]):
                while kept_counts[src_name][fname] > 0 and len(result) > limit:
                    kept_item_jsons[src_name][fname].pop()
                    kept_counts[src_name][fname] -= 1
                    _sync_omitted(src_name)
                    result = _render_packed()
                if len(result) <= limit:
                    break
            if len(result) <= limit:
                break
    if len(result) > limit:
        raise ValueError(
            f"max_chars={limit} exceeded after pruning all optional items ({len(result)} chars)"
        )
    return result


def is_factory_self_opt_opportunity(opportunity: dict[str, Any] | None) -> bool:
    if not isinstance(opportunity, dict):
        return False
    cat = str(opportunity.get("category") or "").strip().lower()
    if cat in FACTORY_SELF_OPT_CATEGORIES:
        return True
    if cat == "critic_suggestion" and str(opportunity.get("project_slug") or "").strip().lower() == "factory":
        return True
    ev = opportunity.get("evidence")
    if isinstance(ev, dict) and ev.get("opportunity_mode") == "reliability_upgrade":
        return True
    return False


def _safe_json(raw: Any, default: Any) -> Any:
    if isinstance(raw, (dict, list)):
        return raw
    if not raw:
        return default
    try:
        parsed = json.loads(str(raw))
        return parsed if isinstance(parsed, type(default)) else default
    except (TypeError, ValueError):
        return default


def _extract_json_block(text: str) -> dict[str, Any]:
    raw = str(text or "").strip()
    if not raw:
        return {}
    fence = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", raw, re.DOTALL)
    if fence:
        try:
            obj = json.loads(fence.group(1))
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError:
            pass
    start = raw.find("{")
    end = raw.rfind("}")
    if start != -1 and end > start:
        try:
            obj = json.loads(raw[start : end + 1])
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError:
            pass
    return {}


def filter_existing_factory_paths(
    sf_root: Path,
    candidates: list[str],
    *,
    allow_standards: bool = False,
) -> list[str]:
    """Return deduplicated relative paths that exist inside SoftwareFactory core (never projects/archive/tests/secrets)."""
    root = Path(sf_root).resolve()
    out: list[str] = []
    seen: set[str] = set()
    for raw in candidates or []:
        rel = str(raw or "").strip().lstrip("./").replace("\\", "/")
        if not rel or rel in seen or ".." in rel.split("/"):
            continue
        if rel.startswith(_NON_FACTORY_PREFIXES):
            continue
        if not allow_standards and rel.startswith("standards/"):
            continue
        if is_sensitive_path(rel) or is_test_or_verification_path(rel):
            continue
        if rel.startswith("scripts/test_") and rel.endswith(".py"):
            continue
        full = (root / rel).resolve()
        try:
            full.relative_to(root)
        except ValueError:
            continue
        if not full.is_file() or full.is_symlink():
            continue
        seen.add(rel)
        out.append(rel)
    return out


def _normalize_run_error_family(error_family: str | None, error_message: str | None) -> str:
    fam = str(error_family or "").strip().lower()
    msg = str(error_message or "").strip().lower()
    if "permission" in msg and ("headless" in msg or "auto-denied" in msg):
        return "headless_permission_denied"
    if "invalid model selection" in msg or "--model" in msg:
        return "invalid_model_selection"
    if "conversation" in msg and "not found" in msg:
        return "session_resume_not_found"
    if "timed out" in msg or "timeout" in msg or fam == "timeout":
        return "cli_timeout"
    if "auth" in msg or "unauthorized" in msg or "401" in msg:
        return "adapter_auth_error"
    if fam:
        return fam[:48]
    return "execution_failure"


def _extract_plan_highlights(markdown_text: str, *, max_items: int = 6) -> list[str]:
    highlights: list[str] = []
    for raw_ln in str(markdown_text or "").splitlines():
        ln = raw_ln.strip()
        if not ln:
            continue
        if ln.startswith(("- **", "* **", "### ", "## ")) or re.match(r"^\|\s*\*?\*?(?:P0|P1)\b", ln):
            cleaned = re.sub(r"\s+", " ", ln).strip("| ").strip()
            if 12 <= len(cleaned) <= 220 and cleaned not in highlights:
                highlights.append(cleaned)
                if len(highlights) >= max_items:
                    break
    return highlights


def collect_factory_self_signals(
    db: Any,
    sf_root: Path,
    *,
    lookback_days: int = 14,
) -> dict[str, Any]:
    """Mine 0-token Factory self-optimization telemetry across sessions, feedback, errors & website missions."""
    root = Path(sf_root).resolve()
    cutoff_iso = (datetime.now(timezone.utc) - timedelta(days=max(1, int(lookback_days)))).strftime(
        "%Y-%m-%dT%H:%M:%S.%fZ"
    )

    sessions_info: dict[str, Any] = {
        "total_recent_conversations": 0,
        "factory_planning_sessions": [],
        "final_consensus_plans": [],
        "human_friction_messages": [],
        "failed_or_interrupted_chat_jobs": [],
        "cancelled_by_user_chat_jobs": [],
        "cancelled_unspecified_chat_jobs": [],
        "chat_jobs_sample_counts": {
            "failed": 0, "interrupted": 0, "cancelled_by_user": 0, "cancelled_unspecified": 0,
            "sample_rows": 0, "sample_limit": _CHAT_JOBS_SAMPLE_LIMIT,
        },
        "human_intervened_work_items": [],
        "blocked_without_intervention_work_items": [],
        "failed_without_intervention_work_items": [],
        "unknown_intervention_work_items": [],
        "work_items_sample_counts": {
            "human_intervened": 0, "blocked_without_intervention": 0,
            "failed_without_intervention": 0, "unknown_intervention": 0,
            "sample_rows": 0, "sample_limit": _WORK_ITEMS_SAMPLE_LIMIT,
        },
        "mentioned_factory_files": [],
    }
    feedback_info: dict[str, Any] = {
        "rejected_kaizen_branches": [],
        "mission_directives_and_reopens": [],
        "review_overrides_count": 0,
        "review_overrides_sample": [],
        "learning_recommendations": [],
    }
    errors_info: dict[str, Any] = {
        "failed_runs_total": 0,
        "failed_runs_by_family": [],
        "open_findings_total": 0,
        "noisy_findings": [],
        "findings_by_category": [],
    }
    kaizen_health: dict[str, Any] = {
        "recent_cycles_total": 0,
        "merged_count": 0,
        "exported_count": 0,
        "discarded_or_failed_count": 0,
        "rolled_back_count": 0,
        "astra_pre_veto_count": 0,
        "pareto_rejected_count": 0,
        "missing_worktree_path_count": 0,
        "missing_worktree_killed_count": 0,
        "mandatory_critic_failed_count": 0,
        "multi_round_revision_count": 0,
        "wasted_discard_tokens": 0,
        "success_rate_pct": 0.0,
        "failure_buckets": [],
        "recurring_critic_fixes": [],
        "sample_rejection_reasons": [],
    }
    website_info: dict[str, Any] = {
        "missions_count": 0,
        "missions": [],
        "model_failover_total": 0,
        "model_failover_hotspots": [],
        "consensus_rejected_total": 0,
        "wall_cap_salvage_total": 0,
        "fast_gate_failed_total": 0,
        "recurring_gaps": [],
        "unverified_obligations_by_category": [],
    }

    mentioned_files: list[str] = []

    with db.connection() as conn:
        # ── 1. Multi-Session Chat & Planning ──────────────────────────────────
        try:
            conv_rows = conn.execute(
                """
                SELECT c.id, p.slug AS project_slug, c.title, c.session_mode, c.updated_at,
                       (SELECT COUNT(*) FROM chat_messages m WHERE m.conversation_id = c.id) AS msg_cnt
                  FROM conversations c
                  LEFT JOIN projects_ref p ON p.project_id = c.project_id
                 WHERE c.updated_at >= ?
                 ORDER BY c.updated_at DESC
                 LIMIT 40
                """,
                (cutoff_iso,),
            ).fetchall()
            sessions_info["total_recent_conversations"] = len(conv_rows)
            for r in conv_rows:
                slug = str(r["project_slug"] or "")
                if slug == "factory" and str(r["session_mode"] or "") == "planning":
                    sessions_info["factory_planning_sessions"].append({
                        "conversation_id": r["id"],
                        "title": str(r["title"] or "")[:160],
                        "msg_cnt": int(r["msg_cnt"] or 0),
                        "updated_at": r["updated_at"],
                    })
        except Exception:
            pass

        try:
            plan_rows = conn.execute(
                """
                SELECT m.conversation_id, c.title, m.model, m.content, m.metadata_json, m.created_at
                  FROM chat_messages m
                  JOIN conversations c ON c.id = m.conversation_id
                  LEFT JOIN projects_ref p ON p.project_id = c.project_id
                 WHERE p.slug = 'factory'
                   AND m.created_at >= ?
                   AND m.metadata_json LIKE '%"is_final_plan": true%'
                 ORDER BY m.created_at DESC
                 LIMIT 6
                """,
                (cutoff_iso,),
            ).fetchall()
            for pr in plan_rows:
                txt = str(pr["content"] or "")
                for fm in _FACTORY_FILE_REF_RE.findall(txt):
                    mentioned_files.append(fm)
                sessions_info["final_consensus_plans"].append({
                    "conversation_id": pr["conversation_id"],
                    "title": str(pr["title"] or "")[:140],
                    "model": str(pr["model"] or ""),
                    "created_at": pr["created_at"],
                    "highlights": _extract_plan_highlights(txt, max_items=6),
                })
        except Exception:
            pass

        try:
            human_rows = conn.execute(
                """
                SELECT m.conversation_id, p.slug AS project_slug, c.title, m.content, m.created_at
                  FROM chat_messages m
                  JOIN conversations c ON c.id = m.conversation_id
                  LEFT JOIN projects_ref p ON p.project_id = c.project_id
                 WHERE m.sender = 'human'
                   AND m.created_at >= ?
                 ORDER BY m.created_at DESC
                 LIMIT 60
                """,
                (cutoff_iso,),
            ).fetchall()
            for hr in human_rows:
                body = str(hr["content"] or "").strip()
                if not body or len(body) < 12:
                    continue
                # Skip huge pasted consensus execution prompts (already captured in final_consensus_plans)
                if len(body) > 3000 and "Final Consensus Plan" in body:
                    continue
                if _HUMAN_SIGNAL_RE.search(body):
                    for fm in _FACTORY_FILE_REF_RE.findall(body):
                        mentioned_files.append(fm)
                    sessions_info["human_friction_messages"].append({
                        "conversation_id": hr["conversation_id"],
                        "project_slug": str(hr["project_slug"] or "factory"),
                        "title": str(hr["title"] or "")[:100],
                        "snippet": re.sub(r"\s+", " ", body)[:240],
                        "created_at": hr["created_at"],
                    })
                    if len(sessions_info["human_friction_messages"]) >= 12:
                        break
        except Exception:
            pass

        try:
            job_rows = conn.execute(
                f"""
                SELECT job_id, conversation_id, status, mode, interrupted_reason, started_at
                  FROM chat_jobs
                 WHERE status IN ('failed', 'interrupted', 'cancelled')
                   AND started_at >= ?
                 ORDER BY started_at DESC
                 LIMIT {_CHAT_JOBS_SAMPLE_LIMIT}
                """,
                (cutoff_iso,),
            ).fetchall()
            failed_or_interrupted_jobs: list[dict[str, Any]] = []
            cancelled_buckets: dict[str, list[dict[str, Any]]] = {"cancelled_by_user": [], "cancelled_unspecified": []}
            job_counts = {
                "failed": 0, "interrupted": 0, "cancelled_by_user": 0, "cancelled_unspecified": 0,
                "sample_rows": len(job_rows), "sample_limit": _CHAT_JOBS_SAMPLE_LIMIT,
            }
            for r in job_rows:
                outcome = _classify_chat_job_outcome(r["status"], r["interrupted_reason"])
                if outcome not in job_counts:
                    continue
                item = {
                    "job_id": r["job_id"], "conversation_id": r["conversation_id"], "status": r["status"],
                    "reason": str(r["interrupted_reason"] or "")[:180], "started_at": r["started_at"],
                }
                job_counts[outcome] += 1
                (failed_or_interrupted_jobs if outcome in ("failed", "interrupted") else cancelled_buckets[outcome]).append(item)
            sessions_info["failed_or_interrupted_chat_jobs"] = failed_or_interrupted_jobs
            sessions_info["cancelled_by_user_chat_jobs"] = cancelled_buckets["cancelled_by_user"]
            sessions_info["cancelled_unspecified_chat_jobs"] = cancelled_buckets["cancelled_unspecified"]
            sessions_info["chat_jobs_sample_counts"] = job_counts
        except Exception:
            pass

        try:
            wi_rows = conn.execute(
                f"""
                SELECT wi.id, p.slug AS project_slug, wi.title, wi.status, wi.human_interventions_count, wi.updated_at
                  FROM work_items wi
                  LEFT JOIN projects_ref p ON p.project_id = wi.project_id
                 WHERE (wi.human_interventions_count > 0 OR wi.status IN ('blocked', 'failed'))
                   AND wi.updated_at >= ?
                 ORDER BY wi.human_interventions_count DESC, wi.updated_at DESC
                 LIMIT {_WORK_ITEMS_SAMPLE_LIMIT}
                """,
                (cutoff_iso,),
            ).fetchall()
            wi_buckets: dict[str, list[dict[str, Any]]] = {
                "human_intervened": [], "blocked_without_intervention": [],
                "failed_without_intervention": [], "unknown_intervention": [],
            }
            for r in wi_rows:
                wi_buckets[_classify_work_item_bucket(r["status"], r["human_interventions_count"])].append(dict(r))
            sessions_info["human_intervened_work_items"] = wi_buckets["human_intervened"]
            sessions_info["blocked_without_intervention_work_items"] = wi_buckets["blocked_without_intervention"]
            sessions_info["failed_without_intervention_work_items"] = wi_buckets["failed_without_intervention"]
            sessions_info["unknown_intervention_work_items"] = wi_buckets["unknown_intervention"]
            sessions_info["work_items_sample_counts"] = {
                **{k: len(v) for k, v in wi_buckets.items()},
                "sample_rows": len(wi_rows),
                "sample_limit": _WORK_ITEMS_SAMPLE_LIMIT,
            }
        except Exception:
            pass

        # ── 2. Human Feedback (Kaizen Rejections & Mission Directives) ────────
        try:
            rej_rows = conn.execute(
                """
                SELECT id, project_slug, axis, summary, approved_by, approved_at
                  FROM kaizen_cycles
                 WHERE approval_status = 'rejected'
                   AND created_at >= ?
                 ORDER BY created_at DESC
                 LIMIT 10
                """,
                (cutoff_iso,),
            ).fetchall()
            feedback_info["rejected_kaizen_branches"] = [dict(r) for r in rej_rows]
        except Exception:
            pass

        try:
            dir_rows = conn.execute(
                """
                SELECT e.mission_id, m.project_slug, e.event_type, e.message, e.created_at
                  FROM mission_events e
                  LEFT JOIN missions m ON m.id = e.mission_id
                 WHERE e.event_type IN ('human_directive', 'directive', 'reopen', 'reopened', 'human_feedback')
                   AND e.created_at >= ?
                 ORDER BY e.seq DESC
                 LIMIT 15
                """,
                (cutoff_iso,),
            ).fetchall()
            feedback_info["mission_directives_and_reopens"] = [
                {
                    "mission_id": r["mission_id"],
                    "project_slug": str(r["project_slug"] or ""),
                    "event_type": r["event_type"],
                    "message": str(r["message"] or "")[:240],
                    "created_at": r["created_at"],
                }
                for r in dir_rows
            ]
        except Exception:
            pass

        # ── 3. Operational Errors (Runs, Findings & Kaizen Cycle Health) ──────
        try:
            run_rows = conn.execute(
                """
                SELECT r.id, p.slug AS project_slug, r.execution_profile, r.adapter_id, r.model,
                       r.execution_status, r.error_family, r.error_message, r.created_at
                  FROM runs r
                  LEFT JOIN projects_ref p ON p.project_id = r.project_id
                 WHERE r.created_at >= ?
                   AND (
                       r.execution_status IN ('failed', 'timed_out', 'timeout', 'error', 'interrupted')
                       OR (r.error_message IS NOT NULL AND r.error_message != '' AND r.execution_status != 'cancelled')
                   )
                 ORDER BY r.created_at DESC
                 LIMIT 50
                """,
                (cutoff_iso,),
            ).fetchall()
            errors_info["failed_runs_total"] = len(run_rows)
            fam_counts: Counter[str] = Counter()
            fam_samples: dict[str, str] = {}
            fam_adapters: dict[str, set[str]] = {}
            for rr in run_rows:
                nfam = _normalize_run_error_family(rr["error_family"], rr["error_message"])
                fam_counts[nfam] += 1
                if nfam not in fam_samples:
                    fam_samples[nfam] = str(rr["error_message"] or rr["execution_status"] or "")[:200]
                fam_adapters.setdefault(nfam, set()).add(str(rr["adapter_id"] or "unknown"))
            errors_info["failed_runs_by_family"] = [
                {
                    "family": fam,
                    "count": cnt,
                    "adapters": sorted(fam_adapters.get(fam) or []),
                    "sample": fam_samples.get(fam, ""),
                }
                for fam, cnt in fam_counts.most_common(8)
            ]
        except Exception:
            pass

        try:
            f_rows = conn.execute(
                """
                SELECT f.id, p.slug AS project_slug, f.feature_id, f.category, f.severity,
                       f.occurrence_count, f.last_seen_at
                  FROM findings f
                  LEFT JOIN projects_ref p ON p.project_id = f.project_id
                 WHERE f.status = 'open'
                 ORDER BY f.occurrence_count DESC, f.last_seen_at DESC
                 LIMIT 100
                """
            ).fetchall()
            errors_info["open_findings_total"] = len(f_rows)
            cat_counts: Counter[str] = Counter()
            noisy: list[dict[str, Any]] = []
            for fr in f_rows:
                cat_counts[str(fr["category"] or "unknown")] += 1
                if int(fr["occurrence_count"] or 0) >= 5:
                    noisy.append({
                        "project_slug": str(fr["project_slug"] or ""),
                        "feature_id": str(fr["feature_id"] or ""),
                        "category": str(fr["category"] or ""),
                        "occurrence_count": int(fr["occurrence_count"] or 0),
                    })
            errors_info["noisy_findings"] = noisy[:10]
            errors_info["findings_by_category"] = [
                {"category": cat, "count": cnt} for cat, cnt in cat_counts.most_common(8)
            ]
        except Exception:
            pass

        try:
            kc_rows = conn.execute(
                """
                SELECT id, project_slug, axis, status, approval_status, tokens_used, summary, rollback_reason,
                       immutable_guard_json, council_verdict_json, pareto_verdict_json, created_at
                  FROM kaizen_cycles
                 WHERE created_at >= ?
                 ORDER BY created_at DESC
                 LIMIT 50
                """,
                (cutoff_iso,),
            ).fetchall()
            kaizen_health["recent_cycles_total"] = len(kc_rows)
            samples: list[dict[str, Any]] = []
            failure_buckets: Counter[str] = Counter()
            fix_samples: list[str] = []
            terminal_count = 0
            for kr in kc_rows:
                st = str(kr["status"] or "")
                toks = max(0, int(kr["tokens_used"] or 0))
                summ = str(kr["summary"] or kr["rollback_reason"] or "")
                ig = _safe_json(kr["immutable_guard_json"], {})
                cv = _safe_json(kr["council_verdict_json"], {})
                pv = _safe_json(kr["pareto_verdict_json"], {})
                if st == "merged":
                    kaizen_health["merged_count"] += 1
                    terminal_count += 1
                elif st == "exported":
                    kaizen_health["exported_count"] += 1
                    terminal_count += 1
                elif st == "rolled_back":
                    kaizen_health["rolled_back_count"] += 1
                    kaizen_health["wasted_discard_tokens"] += toks
                    terminal_count += 1
                    failure_buckets["post_merge_rollback"] += 1
                elif st in ("discarded", "failed"):
                    kaizen_health["discarded_or_failed_count"] += 1
                    kaizen_health["wasted_discard_tokens"] += toks
                    terminal_count += 1
                if int(cv.get("rounds_completed") or 0) >= 2:
                    kaizen_health["multi_round_revision_count"] += 1
                if cv.get("astra_pre_rejected"):
                    kaizen_health["astra_pre_veto_count"] += 1
                    failure_buckets["astra_pre_veto"] += 1
                if pv and pv.get("accepted") is False:
                    kaizen_health["pareto_rejected_count"] += 1
                    failure_buckets["pareto_rejected"] += 1
                if any(
                    isinstance(v, dict) and v.get("code") == "missing_worktree"
                    for v in (ig.get("violations") or [])
                ):
                    kaizen_health["missing_worktree_killed_count"] += 1
                    failure_buckets["missing_worktree_killed"] += 1
                elif any(
                    isinstance(v, dict) and v.get("mandatory_critic_failed")
                    for v in (cv.get("votes") or [])
                ) or "out of credits" in summ.lower():
                    kaizen_health["mandatory_critic_failed_count"] += 1
                    failure_buckets["critic_unavailable_or_quota"] += 1
                elif st in ("discarded", "failed") and "consensus council rejected" in summ.lower():
                    failure_buckets["council_rejected"] += 1
                elif st in ("discarded", "failed") and "immutable" in summ.lower():
                    failure_buckets["immutable_harness_violation"] += 1
                # Collect concrete recurring critic required_fixes from debate transcripts
                for turn in (cv.get("debate_transcript") or []):
                    if not isinstance(turn, dict) or turn.get("phase") != "council_review":
                        continue
                    for vt in (turn.get("votes") or []):
                        if isinstance(vt, dict) and vt.get("external_cli_reviewed"):
                            for fx in (vt.get("required_fixes") or [])[:2]:
                                fxs = re.sub(r"\s+", " ", str(fx or "").strip())[:140]
                                if len(fxs) >= 12 and fxs not in fix_samples and len(fix_samples) < 8:
                                    fix_samples.append(fxs)
                low_s = summ.lower()
                if "worktree" in low_s and ("không tồn tại" in low_s or "vắng mặt" in low_s or "gitignore" in low_s):
                    kaizen_health["missing_worktree_path_count"] += 1
                if st in ("discarded", "failed", "rolled_back") and summ and len(samples) < 8:
                    samples.append({
                        "cycle_id": kr["id"],
                        "project_slug": kr["project_slug"],
                        "axis": kr["axis"],
                        "status": st,
                        "tokens_used": toks,
                        "summary": summ[:220],
                    })
            succ = kaizen_health["merged_count"] + kaizen_health["exported_count"]
            kaizen_health["success_rate_pct"] = round((succ / terminal_count) * 100.0, 1) if terminal_count > 0 else 0.0
            kaizen_health["failure_buckets"] = [
                {"bucket": b, "count": cnt} for b, cnt in failure_buckets.most_common(6)
            ]
            kaizen_health["recurring_critic_fixes"] = fix_samples
            kaizen_health["sample_rejection_reasons"] = samples
        except Exception:
            pass

        # ── 4. Website Rebuild Missions by Link ───────────────────────────────
        try:
            m_rows = conn.execute(
                """
                SELECT id, project_slug, playbook_key, title, target_url, status, current_phase,
                       iteration_count, current_overall_parity, obligations_total, obligations_verified,
                       no_progress_streak, last_error, updated_at
                  FROM missions
                 WHERE updated_at >= ?
                 ORDER BY updated_at DESC
                 LIMIT 10
                """,
                (cutoff_iso,),
            ).fetchall()
            website_info["missions_count"] = len(m_rows)
            website_info["missions"] = [dict(r) for r in m_rows]
        except Exception:
            pass

        try:
            me_rows = conn.execute(
                """
                SELECT e.mission_id, m.project_slug, e.agent_role, e.event_type, e.message, e.created_at
                  FROM mission_events e
                  LEFT JOIN missions m ON m.id = e.mission_id
                 WHERE e.created_at >= ?
                   AND e.event_type IN ('model_failover', 'consensus_rejected', 'wall_cap_salvage', 'fast_gate_failed')
                 ORDER BY e.seq DESC
                 LIMIT 200
                """,
                (cutoff_iso,),
            ).fetchall()
            failover_counter: Counter[tuple[str, str]] = Counter()
            for mr in me_rows:
                et = str(mr["event_type"] or "")
                msg = str(mr["message"] or "")
                if et == "model_failover":
                    website_info["model_failover_total"] += 1
                    toks = _MODEL_FAILOVER_DETAIL_RE.findall(msg)
                    failing_model = toks[1] if len(toks) >= 2 else (toks[0] if toks else "unknown_model")
                    failover_counter[(str(mr["agent_role"] or "agent"), failing_model)] += 1
                elif et == "consensus_rejected":
                    website_info["consensus_rejected_total"] += 1
                elif et == "wall_cap_salvage":
                    website_info["wall_cap_salvage_total"] += 1
                elif et == "fast_gate_failed":
                    website_info["fast_gate_failed_total"] += 1
            website_info["model_failover_hotspots"] = [
                {"agent_role": role, "failing_model": mdl, "count": cnt}
                for (role, mdl), cnt in failover_counter.most_common(8)
            ]
        except Exception:
            pass

        try:
            iter_rows = conn.execute(
                """
                SELECT mi.mission_id, m.project_slug, mi.gaps_json
                  FROM mission_iterations mi
                  LEFT JOIN missions m ON m.id = mi.mission_id
                 WHERE mi.started_at >= ? AND mi.gaps_json IS NOT NULL AND mi.gaps_json != '[]'
                 ORDER BY mi.started_at DESC
                 LIMIT 30
                """,
                (cutoff_iso,),
            ).fetchall()
            gap_counter: Counter[str] = Counter()
            for ir in iter_rows:
                gaps = _safe_json(ir["gaps_json"], [])
                for g in gaps:
                    gt = re.sub(r"\s+", " ", str(g or "").strip())[:140]
                    if len(gt) >= 8:
                        gap_counter[gt] += 1
            website_info["recurring_gaps"] = [
                {"gap": g, "count": cnt} for g, cnt in gap_counter.most_common(8)
            ]
        except Exception:
            pass

        try:
            ob_rows = conn.execute(
                """
                SELECT category, COUNT(*) AS cnt
                  FROM mission_obligations
                 WHERE status != 'verified'
                 GROUP BY category
                 ORDER BY cnt DESC
                 LIMIT 8
                """
            ).fetchall()
            website_info["unverified_obligations_by_category"] = [dict(r) for r in ob_rows]
        except Exception:
            pass

    # Merge LearningSignalExtractor review overrides (0-token filesystem + DB digest)
    try:
        learn = LearningSignalExtractor(db, root).build_digest()
        feedback_info["review_overrides_count"] = int(learn.get("review_overrides_count") or 0)
        feedback_info["review_overrides_sample"] = (learn.get("review_overrides") or [])[:6]
        feedback_info["learning_recommendations"] = (learn.get("recommendations") or [])[:6]
    except Exception:
        pass

    sessions_info["mentioned_factory_files"] = filter_existing_factory_paths(root, mentioned_files)[:12]

    chat_job_counts = sessions_info["chat_jobs_sample_counts"]
    wi_counts = sessions_info["work_items_sample_counts"]
    summary_counts = {
        "sessions_total": sessions_info["total_recent_conversations"],
        "factory_plans_count": len(sessions_info["final_consensus_plans"]),
        "human_friction_count": len(sessions_info["human_friction_messages"]),
        # Sample-bounded counts (chat_jobs LIMIT 20, work_items LIMIT 15)
        "failed_chat_jobs_count": int(chat_job_counts["failed"]),
        "interrupted_chat_jobs_count": int(chat_job_counts["interrupted"]),
        "cancelled_by_user_chat_jobs_count": int(chat_job_counts["cancelled_by_user"]),
        "cancelled_unspecified_chat_jobs_count": int(chat_job_counts["cancelled_unspecified"]),
        "human_intervened_work_items_count": int(wi_counts["human_intervened"]),
        "blocked_without_intervention_count": int(wi_counts["blocked_without_intervention"]),
        "failed_without_intervention_count": int(wi_counts["failed_without_intervention"]),
        "unknown_intervention_work_items_count": int(wi_counts["unknown_intervention"]),
        "human_feedback_count": (
            len(feedback_info["rejected_kaizen_branches"])
            + len(feedback_info["mission_directives_and_reopens"])
            + feedback_info["review_overrides_count"]
        ),
        "failed_runs_count": errors_info["failed_runs_total"],
        "open_findings_count": errors_info["open_findings_total"],
        "noisy_findings_count": len(errors_info["noisy_findings"]),
        "kaizen_discarded_count": kaizen_health["discarded_or_failed_count"] + kaizen_health["rolled_back_count"],
        "website_missions_count": website_info["missions_count"],
        "website_failover_count": website_info["model_failover_total"],
        "website_consensus_rejects": website_info["consensus_rejected_total"],
    }

    return {
        "generated_at": utc_now_iso(),
        "lookback_days": int(lookback_days),
        "summary_counts": summary_counts,
        "sessions": sessions_info,
        "human_feedback": feedback_info,
        "errors": errors_info,
        "kaizen_health": kaizen_health,
        "website_missions": website_info,
    }


def synthesize_factory_opportunities(
    signal_digest: dict[str, Any],
    *,
    sf_root: Path,
    axes_weights: dict[str, float] | None = None,
) -> list[dict[str, Any]]:
    """Convert mined multi-source Factory signals into prioritized, file-verified `factory` Kaizen opportunities."""
    root = Path(sf_root).resolve()
    w = {"space": 1.0, "time": 1.1, "energy": 1.2, **(axes_weights or {})}
    opportunities: list[dict[str, Any]] = []

    def _add(
        *,
        axis: str,
        category: str,
        title: str,
        description: str,
        candidate_paths: list[str],
        evidence: dict[str, Any],
        expected_gain_pct: float,
        estimated_tokens: int,
        fp_key: str,
        priority_boost: float = 1.6,
    ) -> None:
        valid_paths = filter_existing_factory_paths(root, candidate_paths)
        if not valid_paths:
            return
        playbook_by_axis = {
            "space": "subtractive-code-surgeon",
            "time": "turbo-speed-optimizer",
            "energy": "energy-architecture-hardener",
        }
        tok_k = max(1.0, estimated_tokens / 1000.0)
        axis_w = max(0.1, float(w.get(axis, 1.0)))
        roi = round(((expected_gain_pct * axis_w) / tok_k) * priority_boost, 3)
        opportunities.append({
            "project_slug": "factory",
            "axis": axis,
            "playbook_key": playbook_by_axis.get(axis, "energy-architecture-hardener"),
            "category": category,
            "title": title[:180],
            "description": description[:600],
            "target_paths": valid_paths[:8],
            "evidence": {
                **evidence,
                "opportunity_mode": "reliability_upgrade",
                "signal_source": "factory_self_optimizer",
            },
            "expected_gain_pct": round(expected_gain_pct, 2),
            "estimated_tokens": int(estimated_tokens),
            "roi_score": roi,
            "fingerprint": _fingerprint("factory", axis, category, fp_key),
        })

    wm = signal_digest.get("website_missions") or {}
    errs = signal_digest.get("errors") or {}
    kh = signal_digest.get("kaizen_health") or {}
    sess = signal_digest.get("sessions") or {}
    fb = signal_digest.get("human_feedback") or {}

    # ── 1. Website Rebuild & Web-App Build Flow Hardening ─────────────────────
    failovers = int(wm.get("model_failover_total") or 0)
    cons_rej = int(wm.get("consensus_rejected_total") or 0)
    wall_salv = int(wm.get("wall_cap_salvage_total") or 0)
    fast_fail = int(wm.get("fast_gate_failed_total") or 0)
    if failovers >= 3 or cons_rej >= 3 or wall_salv >= 1 or fast_fail >= 1:
        hotspots = wm.get("model_failover_hotspots") or []
        top_hs = hotspots[0] if hotspots else {}
        hs_note = (
            f"Điểm nóng failover: {top_hs.get('agent_role')} / {top_hs.get('failing_model')} ({top_hs.get('count')}x). "
            if top_hs
            else ""
        )
        _add(
            axis="time",
            category="factory_website_flow_hardening",
            title=(
                f"[Factory Web Flow] Chuẩn hóa luồng build/làm lại website theo link "
                f"({failovers} failover, {cons_rej} consensus reject, {wall_salv} wall-cap)"
            ),
            description=(
                f"{hs_note}Cải thiện luồng website-reverse-engineer & web-app build: tự nhớ model lỗi xác thực "
                "để không lặp failover mỗi vòng, rút ngắn thời gian verify/consensus và giảm reject lặp lại "
                "để mọi dự án web sau xây dựng nhanh và chuẩn 100% hơn."
            ),
            candidate_paths=[
                "dashboard/control_plane/mission_engine.py",
                "dashboard/control_plane/mission_playbooks.py",
                "dashboard/control_plane/mission_blackbox_auth.py",
                "scripts/web_qa_flow.py",
                "dashboard/cli_adapters.py",
            ],
            evidence={
                "model_failover_total": failovers,
                "model_failover_hotspots": hotspots[:5],
                "consensus_rejected_total": cons_rej,
                "wall_cap_salvage_total": wall_salv,
                "fast_gate_failed_total": fast_fail,
                "recurring_gaps": (wm.get("recurring_gaps") or [])[:5],
                "missions": [
                    {
                        "id": m.get("id"),
                        "project_slug": m.get("project_slug"),
                        "status": m.get("status"),
                        "iteration_count": m.get("iteration_count"),
                        "parity": m.get("current_overall_parity"),
                    }
                    for m in (wm.get("missions") or [])[:4]
                ],
            },
            expected_gain_pct=28.0,
            estimated_tokens=16000,
            fp_key="website_flow_failover_and_consensus",
            priority_boost=2.1,
        )

    # ── 2. Error-Checking, Findings & Project Optimization Pipeline Hardening ─
    disc_cnt = int(kh.get("discarded_or_failed_count") or 0) + int(kh.get("rolled_back_count") or 0)
    merged_cnt = int(kh.get("merged_count") or 0)
    noisy_f = errs.get("noisy_findings") or []
    open_f = int(errs.get("open_findings_total") or 0)
    rev_over = int(fb.get("review_overrides_count") or 0)
    if (disc_cnt >= 3 and merged_cnt == 0) or disc_cnt >= 5 or len(noisy_f) >= 1 or open_f >= 5 or rev_over >= 1:
        _add(
            axis="energy",
            category="factory_error_and_qa_hardening",
            title=(
                f"[Factory Check & Optimize] Nâng chất lượng luồng check lỗi & tự tối ưu "
                f"({disc_cnt} vòng bị loại, {open_f} findings mở, {len(noisy_f)} cảnh báo lặp)"
            ),
            description=(
                "Tối ưu chính bộ phát hiện cơ hội, Pareto ratchet, ProactiveObserver và ReviewRunner của Factory "
                "dựa trên các lý do phản biện/từ chối thực tế và cảnh báo lặp, để khi áp dụng cho dự án khác "
                "độ chính xác cao, ít false-positive và tỷ lệ merge/fix chuẩn ngay vòng đầu."
            ),
            candidate_paths=[
                "dashboard/control_plane/kaizen_benchmark.py",
                "dashboard/control_plane/kaizen_pareto.py",
                "dashboard/control_plane/autonomous_director.py",
                "dashboard/control_plane/proactive_observer.py",
                "dashboard/control_plane/review_runner.py",
            ],
            evidence={
                "kaizen_health": kh,
                "open_findings_total": open_f,
                "noisy_findings": noisy_f[:5],
                "findings_by_category": (errs.get("findings_by_category") or [])[:5],
                "review_overrides_count": rev_over,
                "review_overrides_sample": (fb.get("review_overrides_sample") or [])[:3],
            },
            expected_gain_pct=25.0,
            estimated_tokens=16000,
            fp_key="error_check_and_kaizen_accuracy",
            priority_boost=1.95,
        )

    # ── 3. Recurring CLI / Runs / Chat-Job Operational Error Hardening ────────
    failed_runs = int(errs.get("failed_runs_total") or 0)
    failed_jobs = sess.get("failed_or_interrupted_chat_jobs") or []
    real_failed_jobs = [j for j in failed_jobs if j.get("status") in ("failed", "interrupted")]
    if failed_runs >= 2 or len(real_failed_jobs) >= 2:
        top_fams = errs.get("failed_runs_by_family") or []
        fam_label = ", ".join(f"{x['family']}({x['count']}x)" for x in top_fams[:3]) or "chat_job_failures"
        _add(
            axis="energy",
            category="factory_reliability_fix",
            title=f"[Factory Reliability] Khắc phục lỗi vận hành lặp lại: {fam_label}",
            description=(
                "Xử lý tận gốc các nhóm lỗi lặp lại trong runs & chat jobs (permission headless, "
                "model selection fallback, resume session, timeout) để mọi session chat/planning và "
                "worker nền chạy ổn định 24/7 không bị gián đoạn."
            ),
            candidate_paths=[
                "dashboard/cli_adapters.py",
                "dashboard/control_plane/chat_service.py",
                "dashboard/control_plane/run_manager.py",
                "dashboard/control_plane/chat_job_worker.py",
                "dashboard/control_plane/planning_chat.py",
            ],
            evidence={
                "failed_runs_total": failed_runs,
                "failed_runs_by_family": top_fams[:5],
                "failed_chat_jobs": real_failed_jobs[:5],
            },
            expected_gain_pct=22.0,
            estimated_tokens=15000,
            fp_key="cli_and_session_reliability:" + (top_fams[0]["family"] if top_fams else "jobs"),
            priority_boost=1.85,
        )

    # ── 4. Multi-Session Consensus Plans & Human Feedback Upgrades ────────────
    plans = sess.get("final_consensus_plans") or []
    friction = sess.get("human_friction_messages") or []
    rej_branches = fb.get("rejected_kaizen_branches") or []
    mission_dirs = fb.get("mission_directives_and_reopens") or []
    if plans or rej_branches or mission_dirs or len(friction) >= 2:
        mentioned = list(sess.get("mentioned_factory_files") or [])
        fallback_targets = [
            "dashboard/control_plane/resource_governor.py",
            "dashboard/control_plane/context_compiler.py",
            "dashboard/control_plane/autonomous_director.py",
            "dashboard/control_plane/db.py",
        ]
        merged_targets = mentioned[:4] + [p for p in fallback_targets if p not in mentioned]
        lead_plan_title = plans[0]["title"] if plans else (
            friction[0]["snippet"][:80] if friction else "Human feedback & session signals"
        )
        _add(
            axis="energy",
            category="factory_session_feedback_upgrade",
            title=f"[Factory Sessions & Feedback] Tối ưu lõi từ {len(plans)} plan đồng thuận & {len(friction) + len(rej_branches) + len(mission_dirs)} phản hồi người dùng",
            description=(
                f"Tổng hợp trực tiếp từ session mẫu ({lead_plan_title}) cùng phản hồi người dùng "
                "(human directives, nhánh Kaizen bị từ chối, câu hỏi/vướng mắc lặp across sessions) "
                "để cải thiện liên tục độ tin cậy, tài nguyên 24GB RAM và trải nghiệm điều phối Factory."
            ),
            candidate_paths=merged_targets[:6],
            evidence={
                "final_consensus_plans": plans[:3],
                "human_friction_messages": friction[:6],
                "rejected_kaizen_branches": rej_branches[:4],
                "mission_directives_and_reopens": mission_dirs[:4],
            },
            expected_gain_pct=24.0,
            estimated_tokens=17000,
            fp_key="sessions_and_human_feedback",
            priority_boost=1.8,
        )

    # ── 5. Meta-Kaizen: Self-Improve the Improvement Process Itself ───────────
    mk_disc = int(kh.get("discarded_or_failed_count") or 0)
    mk_revs = int(kh.get("multi_round_revision_count") or 0)
    mk_wasted = int(kh.get("wasted_discard_tokens") or 0)
    mk_buckets = kh.get("failure_buckets") or []
    mk_succ_pct = float(kh.get("success_rate_pct") or 0.0)
    if mk_disc >= 2 or mk_revs >= 2 or mk_wasted >= 500_000:
        top_b = ", ".join(f"{b['bucket']}({b['count']}x)" for b in mk_buckets[:3]) or "revision_friction"
        _add(
            axis="energy",
            category="factory_kaizen_meta_upgrade",
            title=(
                f"[Meta-Kaizen] Tự nâng cấp quy trình cải tiến (tỷ lệ đạt {mk_succ_pct:.0f}%, "
                f"{mk_revs} vòng phản biện đa lượt, lỗi: {top_b})"
            ),
            description=(
                "Phân tích trực tiếp telemetry thất bại/loại bỏ/phản biện lặp lại của chính Kaizen Director "
                "(prompts Builder & Critic, cổng Pareto/verification, cô lập worktree/retention, quota failover, "
                "và giảm token lãng phí) để vòng tự cải tiến ngày càng nhanh, chính xác ngay từ vòng 1 và ít đốt token hơn."
            ),
            candidate_paths=[
                "dashboard/control_plane/autonomous_director.py",
                "dashboard/control_plane/factory_self_optimizer.py",
                "dashboard/control_plane/kaizen_benchmark.py",
                "dashboard/control_plane/kaizen_pareto.py",
                "dashboard/control_plane/retention.py",
                "dashboard/control_plane/worktree_manager.py",
            ],
            evidence={
                "kaizen_health": kh,
                "failure_buckets": mk_buckets[:6],
                "recurring_critic_fixes": (kh.get("recurring_critic_fixes") or [])[:6],
                "wasted_discard_tokens": mk_wasted,
                "success_rate_pct": mk_succ_pct,
            },
            expected_gain_pct=28.0,
            estimated_tokens=16000,
            fp_key="meta_kaizen_process_upgrade",
            priority_boost=2.0,
        )

    opportunities.sort(key=lambda o: float(o["roi_score"]), reverse=True)
    return opportunities


def _append_self_audit_log(
    sf_root: Path,
    *,
    summary: str,
    proposals: list[dict[str, Any]],
    models_used: list[str],
    signal_counts: dict[str, Any],
) -> str:
    kb_dir = Path(sf_root) / "knowledge-base" / "lessons-learned"
    try:
        kb_dir.mkdir(parents=True, exist_ok=True)
        log_path = kb_dir / "factory-self-audit-log.md"
        if not log_path.exists():
            log_path.write_text(
                "# Factory Director — 24/7 Multi-Agent Self-Audit Ledger\n\n"
                "> Auto-generated READ-ONLY self-audits mined from multi-session chats, human feedback, "
                "operational errors, and website-rebuild missions.\n\n",
                encoding="utf-8",
            )
        lines = [
            f"## {utc_now_iso()} · Models: `{', '.join(models_used) or 'deterministic'}`",
            f"- **Signals**: sessions={signal_counts.get('sessions_total', 0)}, "
            f"feedback={signal_counts.get('human_feedback_count', 0)}, "
            f"failed_runs={signal_counts.get('failed_runs_count', 0)}, "
            f"web_failovers={signal_counts.get('website_failover_count', 0)}, "
            f"kaizen_discarded={signal_counts.get('kaizen_discarded_count', 0)}",
            f"- **Summary**: {summary or 'Completed Factory self-audit.'}",
        ]
        for p in proposals[:6]:
            lines.append(
                f"  - [{p.get('axis', 'energy').upper()} · {p.get('category', 'factory_director_self_audit')}] "
                f"**{p.get('title', '')}** → `{', '.join(p.get('target_paths') or [])}`"
            )
        lines.append("")
        with log_path.open("a", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n")
        return log_path.relative_to(Path(sf_root)).as_posix()
    except OSError:
        return ""


def _list_core_factory_modules(sf_root: Path, limit: int = 35) -> list[str]:
    root = Path(sf_root).resolve()
    candidates: list[str] = []
    for sub in ("dashboard/control_plane", "dashboard/routes", "dashboard", "scripts"):
        d = root / sub
        if not d.is_dir():
            continue
        for fp in sorted(d.iterdir()):
            if not fp.is_file():
                continue
            if fp.suffix not in (".py", ".js", ".sh"):
                continue
            rel = fp.relative_to(root).as_posix()
            if rel.startswith("scripts/test_"):
                continue
            if is_sensitive_path(rel):
                continue
            candidates.append(rel)
    return candidates[:limit]


def run_factory_multi_agent_self_audit(
    sf_root: Path,
    signal_digest: dict[str, Any],
    *,
    verified_gateways: list[dict[str, Any]],
    governor: Any = None,
    mission_goal: str = DEFAULT_FACTORY_MISSION_GOAL,
    axes_weights: dict[str, float] | None = None,
    cycle_id: str = "",
    cancel_event: threading.Event | None = None,
    invoke_fn: Callable[..., dict[str, Any]] | None = None,
    write_log: bool = True,
) -> dict[str, Any]:
    """Run a READ-ONLY multi-perspective Factory self-audit modeled on 3-agent Planning Group Consensus.

    Perspective 1 (Critic — prefers `codex_local/gpt-6.3-astra`):
      Audits Factory telemetry (sessions, human feedback, operational errors, website missions, Kaizen health)
      and exposes high-impact root causes across web-build flows, error-checking/optimization flows & core reliability.
    Perspective 2 (Pragmatist & Architect — prefers `agy_local`):
      Synthesizes Critic findings into bounded, minimal-blast-radius, file-verified surgical proposals.
    """
    root = Path(sf_root).resolve()
    routing = resolve_asymmetric_gateway_roles(verified_gateways)
    all_gws = routing.get("all_verified_gateways") or []
    critic_gw = routing.get("major_critic_gateway") or (routing.get("critic_gateways") or [""])[0]
    critic_model = (
        routing.get("major_critic_model")
        if critic_gw == MAJOR_CRITIC_DEFAULT_GATEWAY
        else choose_diverse_model_for_role(critic_gw, "critic", "advisory")
    )
    synth_gw = routing.get("execution_gateway") or (all_gws[0] if all_gws else "")
    synth_model = choose_diverse_model_for_role(synth_gw, "backend_architect", "engineering") if synth_gw else ""

    core_modules = _list_core_factory_modules(root)
    digest_compact = _pack_self_audit_digest_json(signal_digest, max_chars=_SELF_AUDIT_DIGEST_MAX_CHARS)
    tokens_used = 0
    models_used: list[str] = []

    def _call_cli(*, gw: str, model: str, role_tag: str, prompt: str, timeout_s: int = 3600) -> dict[str, Any]:
        if invoke_fn is not None:
            return invoke_fn(
                gateway=gw,
                model=model,
                role_tag=role_tag,
                prompt=prompt,
                cwd=str(root),
                cancel_event=cancel_event,
            )
        import cli_adapters  # noqa: E402

        res = cli_adapters.execute_prompt(
            {
                "adapter_id": gw,
                "model": model,
                "prompt": prompt,
                "cwd": str(root),
                "readonly": True,
                "execution_mode": "review",
                "timeout_seconds": timeout_s,
                "max_wall_seconds": 0,
            },
            cancel_event=cancel_event,
            concurrency_governor=governor,
            slot_owner_id=f"{cycle_id or 'self_audit'}:{role_tag}",
        )
        usage = res.get("usage") if isinstance(res, dict) else {}
        toks = int((usage or {}).get("total_tokens") or res.get("total_tokens") or 0)
        if toks <= 0 and isinstance(usage, dict):
            toks = max(
                0,
                int(usage.get("input_tokens") or usage.get("prompt_tokens") or 0)
                + int(usage.get("output_tokens") or usage.get("completion_tokens") or 0),
            )
        reply = str(res.get("reply") or res.get("output") or "").strip()
        err_msg = str(res.get("error") or res.get("stderr") or "").strip()
        return {
            "ok": bool(res.get("ok")),
            "parsed": _extract_json_block(reply),
            "tokens_used": toks,
            "raw": reply[:500],
            "error": err_msg[:240],
        }

    if not critic_gw and not synth_gw and invoke_fn is None:
        return {
            "ok": True,
            "skipped": True,
            "reason": "no_verified_gateway_for_self_audit",
            "proposals": [],
            "tokens_used": 0,
            "models_used": [],
            "log_path": "",
        }

    critic_prompt = (
        "STRICT READ-ONLY SOFTWAREFACTORY SELF-AUDIT (Critic · Devil's Advocate — DO NOT edit any files).\n"
        f"24/7 Mission Goal: {mission_goal}\n\n"
        "Priority pillars (ALWAYS optimize SoftwareFactory itself BEFORE other projects):\n"
        "  1. Meta-Kaizen (self-improve the improvement process itself): diagnose Kaizen discard/failure buckets, wasted tokens, multi-round debate friction, prompt/harness/retention/worktree bottlenecks so every future Kaizen cycle succeeds faster with higher precision\n"
        "  2. Standardize web-app build & website-rebuild-by-link flow (missions, REA/QA/acceptance gates, model failover, web templates)\n"
        "  3. Standardize error-checking, review & project-optimization flow (Kaizen benchmark/Pareto, ProactiveObserver, ReviewRunner)\n"
        "  4. Harden Factory core stability across multi-session chat/planning, CLI adapters, Resource Governor & SQLite leases.\n\n"
        f"Real Factory Core Files (ONLY cite paths from this repo, NEVER projects/* or archive/* or scripts/test_*.py):\n"
        f"{json.dumps(core_modules, ensure_ascii=False)}\n\n"
        f"Live Multi-Source Telemetry Digest (sessions, human feedback, errors, website missions, kaizen outcomes):\n"
        f"{digest_compact}\n\n"
        "Inspect the telemetry and relevant core files read-only. Propose the TOP 3–5 concrete, high-ROI, surgical "
        "P0/P1 optimizations (MUST include at least 1 Meta-Kaizen proposal upgrading the Kaizen improvement process itself whenever kaizen_health shows friction or discards).\n"
        "Return ONLY a single JSON object:\n"
        '{"summary": "concise diagnosis", "proposals": [{'
        '"axis": "space"|"time"|"energy", '
        '"category": "factory_kaizen_meta_upgrade"|"factory_website_flow_hardening"|"factory_error_and_qa_hardening"|"factory_session_feedback_upgrade"|"factory_reliability_fix"|"factory_director_self_audit", '
        '"priority": "P0"|"P1", '
        '"title": "concrete optimization title", '
        '"description": "root cause + exact surgical change + why it improves Factory flows", '
        '"target_paths": ["dashboard/control_plane/..."], '
        '"expected_gain_pct": 20'
        "}]}"
    )

    p1_gw = critic_gw or synth_gw
    p1_model = critic_model or synth_model
    r1 = _call_cli(gw=p1_gw, model=p1_model, role_tag="self_audit_critic", prompt=critic_prompt)
    tokens_used += max(0, int(r1.get("tokens_used") or 0))
    if p1_model or p1_gw:
        models_used.append(f"{p1_gw}/{p1_model}" if p1_model else p1_gw)
    p1_parsed = r1.get("parsed") if isinstance(r1.get("parsed"), dict) else {}
    # Automatic quota/credit failover for Self-Audit Perspective 1 (e.g., Codex out of credits -> agy_local carbon critic)
    if (
        (not r1.get("ok") or not p1_parsed.get("proposals"))
        and synth_gw
        and synth_gw != p1_gw
        and _classify_gateway_failure(str(r1.get("error") or ""), str(r1.get("raw") or "")) == "quota_exhausted"
    ):
        fb_critic_model = choose_diverse_model_for_role(synth_gw, "ux_parity_critic", "verification")
        r1_fb = _call_cli(
            gw=synth_gw,
            model=fb_critic_model,
            role_tag="self_audit_critic_fallback",
            prompt=critic_prompt,
        )
        tokens_used += max(0, int(r1_fb.get("tokens_used") or 0))
        models_used.append(f"{synth_gw}/{fb_critic_model}" if fb_critic_model else synth_gw)
        fb_parsed = r1_fb.get("parsed") if isinstance(r1_fb.get("parsed"), dict) else {}
        if r1_fb.get("ok") and fb_parsed:
            p1_parsed = fb_parsed
            p1_gw = synth_gw
            p1_model = fb_critic_model

    final_parsed = p1_parsed
    # Perspective 2: Pragmatist & Architect consensus synthesis when a distinct second gateway exists
    if synth_gw and synth_gw != p1_gw and p1_parsed.get("proposals"):
        synth_prompt = (
            "STRICT READ-ONLY SOFTWAREFACTORY SELF-AUDIT CONSENSUS SYNTHESIS "
            "(Pragmatist + Architect — DO NOT edit any files).\n"
            f"24/7 Mission Goal: {mission_goal}\n\n"
            "Review the Critic's Factory audit below. Keep ONLY proposals with concrete root-cause evidence, "
            "minimal blast radius, real existing Factory file paths (NEVER projects/*, archive/*, or scripts/test_*.py), "
            "and clear testability. Refine titles/descriptions into crisp surgical tasks.\n\n"
            f"Critic Audit JSON:\n{json.dumps(p1_parsed, ensure_ascii=False)[:6000]}\n\n"
            "Return ONLY a single JSON object with the same schema: "
            '{"summary": "consensus summary", "proposals": [...]}'
        )
        r2 = _call_cli(gw=synth_gw, model=synth_model, role_tag="self_audit_synthesizer", prompt=synth_prompt)
        tokens_used += max(0, int(r2.get("tokens_used") or 0))
        models_used.append(f"{synth_gw}/{synth_model}" if synth_model else synth_gw)
        p2_parsed = r2.get("parsed") if isinstance(r2.get("parsed"), dict) else {}
        if r2.get("ok") and isinstance(p2_parsed.get("proposals"), list) and p2_parsed["proposals"]:
            final_parsed = p2_parsed

    raw_props = final_parsed.get("proposals") if isinstance(final_parsed.get("proposals"), list) else []
    w = {"space": 1.0, "time": 1.1, "energy": 1.2, **(axes_weights or {})}
    playbook_by_axis = {
        "space": "subtractive-code-surgeon",
        "time": "turbo-speed-optimizer",
        "energy": "energy-architecture-hardener",
    }

    opportunities: list[dict[str, Any]] = []
    for prop in raw_props[:6]:
        if not isinstance(prop, dict):
            continue
        title = str(prop.get("title") or "").strip()[:170]
        if len(title) < 10:
            continue
        axis = str(prop.get("axis") or "energy").strip().lower()
        if axis not in playbook_by_axis:
            axis = "energy"
        cat = str(prop.get("category") or "factory_director_self_audit").strip().lower()
        if cat not in FACTORY_SELF_OPT_CATEGORIES:
            cat = "factory_director_self_audit"
        tpaths = filter_existing_factory_paths(root, list(prop.get("target_paths") or []))
        if not tpaths:
            continue
        prio = str(prop.get("priority") or "P1").strip().upper()
        gain = max(5.0, min(40.0, float(prop.get("expected_gain_pct") or 20.0)))
        est_tok = 16000
        boost = 2.2 if prio == "P0" else 1.85
        roi = round(((gain * max(0.1, float(w.get(axis, 1.0)))) / (est_tok / 1000.0)) * boost, 3)
        opportunities.append({
            "project_slug": "factory",
            "axis": axis,
            "playbook_key": playbook_by_axis[axis],
            "category": cat,
            "title": f"[Self-Audit {prio}] {title}"[:180],
            "description": str(prop.get("description") or prop.get("rationale") or "")[:600],
            "target_paths": tpaths[:8],
            "evidence": {
                "opportunity_mode": "reliability_upgrade",
                "signal_source": "multi_agent_self_audit",
                "priority": prio,
                "models_used": models_used,
                "audit_summary": str(final_parsed.get("summary") or "")[:400],
                "signal_counts": signal_digest.get("summary_counts") or {},
            },
            "expected_gain_pct": round(gain, 2),
            "estimated_tokens": est_tok,
            "roi_score": roi,
            "fingerprint": _fingerprint("factory", axis, cat, title.lower()),
        })

    audit_summary = str(final_parsed.get("summary") or "").strip()[:500]
    log_rel = ""
    if write_log and (opportunities or audit_summary):
        log_rel = _append_self_audit_log(
            root,
            summary=audit_summary,
            proposals=opportunities,
            models_used=models_used,
            signal_counts=signal_digest.get("summary_counts") or {},
        )

    return {
        "ok": True,
        "skipped": False,
        "summary": audit_summary,
        "proposals": opportunities,
        "proposals_count": len(opportunities),
        "tokens_used": tokens_used,
        "models_used": models_used,
        "log_path": log_rel,
    }
