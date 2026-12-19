"""Multi-Agent Sequential Consensus Planning Group Chat Orchestrator.

Runs a natural, strictly sequential read-only group discussion inside a persistent
Control Plane conversation with 2-3 agents configured on distinct models / CLI adapters:
  - Every turn runs sequentially (1 CLI process at a time — respects Mac mini M4 24GB RAM
    and lets every agent read the full prior messages before responding).
  - Governed by 2 explicit principles:
      1. User Needs (nhu cầu người dùng)
      2. Technical Logic (logic kỹ thuật & thực tế codebase)
    Tie-breaker: when 2+ approaches are equally sound on technical logic, agents must NOT
    guess or loop — they signal NEED_USER_INPUT to ask the user focused clarifying questions.
  - Continues automatically round-by-round until:
      * Unanimous AGREE across all active agents -> Lead synthesizes Final Consensus Plan
      * Consensus NEED_USER_INPUT -> Lead posts a focused Clarification Card asking the user
      * Internal safety cap (`MAX_CONSENSUS_ROUNDS`) -> Lead synthesizes best plan & surfaces
        any remaining unresolved trade-off.

Every agent message is persisted to SQLite (`chat_messages`) immediately upon completion
so the UI streams each turn live in conversational order.
"""

from __future__ import annotations

import os
import re
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Callable

from .chat_policy import closing_status_line, executable_plan, execution_permission, planning_turn_config
from .contracts import is_real_cli_session_id, new_id
from .run_manager import redact_secrets

MIN_PLANNING_AGENTS = 2
MAX_PLANNING_AGENTS = 3
MAX_CONSENSUS_ROUNDS = 5  # Internal safety guardrail so stubborn models never loop infinitely
DEFAULT_MAX_REVIEW_CYCLES = 3
MAX_REVIEW_CYCLES_CAP = 5

VERDICT_AGREE = "AGREE"
VERDICT_REVISE = "REVISE"
VERDICT_NEED_USER_INPUT = "NEED_USER_INPUT"
VALID_VERDICTS = frozenset({VERDICT_AGREE, VERDICT_REVISE, VERDICT_NEED_USER_INPUT})

REVIEW_VERDICT_PASS = "PASS"
REVIEW_VERDICT_NEEDS_FIX = "NEEDS_FIX"
VALID_REVIEW_VERDICTS = frozenset({REVIEW_VERDICT_PASS, REVIEW_VERDICT_NEEDS_FIX})

_VERDICT_RE = re.compile(
    r"(?im)^[ \t>*-]*[`*_]*\[?\s*VERDICT\s*:\s*(AGREE|REVISE|NEED_USER_INPUT)\s*\]?[`*_]*[ \t]*$"
)
_VERDICT_INLINE_RE = re.compile(
    r"(?i)\[?\s*VERDICT\s*:\s*(AGREE|REVISE|NEED_USER_INPUT)\s*\]?"
)
_REVIEW_VERDICT_RE = re.compile(
    r"(?im)^[ \t>*-]*[`*_]*\[?\s*(?:REVIEW_)?VERDICT\s*:\s*(PASS|NEEDS_FIX)\s*\]?[`*_]*[ \t]*$"
)
_REVIEW_VERDICT_INLINE_RE = re.compile(
    r"(?i)\[?\s*(?:REVIEW_)?VERDICT\s*:\s*(PASS|NEEDS_FIX)\s*\]?"
)

_REVIEW_ROLE_PRIORITY: dict[str, int] = {
    "critic": 0,
    "security": 1,
    "architect": 2,
    "pragmatist": 3,
}

PLANNING_ROLE_PRESETS: dict[str, dict[str, str]] = {
    "architect": {
        "name": "Architect",
        "label": "Kiến trúc sư",
        "persona": (
            "Design clean system architecture, data contracts, module boundaries, "
            "backward compatibility, and maintainable interfaces aligned with the user's real goal."
        ),
    },
    "critic": {
        "name": "Critic",
        "label": "Phản biện",
        "persona": (
            "Act as a rigorous Devil's Advocate. Challenge hidden assumptions, "
            "uncover edge cases, race conditions, security/storage/RAM risks, "
            "tight coupling, over-engineering, and gaps between the plan and user needs."
        ),
    },
    "pragmatist": {
        "name": "Pragmatist",
        "label": "Thực thi & Tối ưu",
        "persona": (
            "Prioritize minimal blast radius, vertical incremental delivery, "
            "concrete file-level execution steps, testability, and operational simplicity."
        ),
    },
    "security": {
        "name": "Security & Ops",
        "label": "Bảo mật & Vận hành",
        "persona": (
            "Focus on threat modeling, auth/CSRF, sandbox and storage boundaries, "
            "failure recovery, observability, and safe migration/rollback."
        ),
    },
}

DEFAULT_ROLE_ORDER = ("architect", "critic", "pragmatist")
_DEFAULT_MODEL_PLACEHOLDER = "(default)"
_READONLY_RECOVERABLE_PHASES = frozenset({"debate", "clarification", "synthesis"})
_HEADLESS_PERM_RETRY_PHASES = frozenset({"opening", "debate", "clarification", "synthesis"})


def _readonly_tool_instruction(adapter_id: str) -> str:
    aid = str(adapter_id or "").strip()
    if aid == "codex_local":
        return "Tool policy: Read-only sandbox inspection is allowed, but NEVER run mutating, build, or test-runner commands."
    if aid == "agy_local":
        return (
            "Tool policy: DO NOT invoke shell/terminal command tools (`run_command`, `bash`, terminal execution — "
            "auto-denied in headless read-only mode). Prefer answering directly from the provided Context Pack; "
            "only use read-only file/search tools (`read_file`, `view_file`, `grep_search`, `list_dir`) on relative "
            "paths inside the current workspace when essential — NEVER read external/parent paths or hidden `.git` "
            "files (auto-denied in headless mode)."
        )
    return (
        "Tool policy: DO NOT invoke shell/terminal command tools (`run_command`, `bash`, terminal execution — "
        "auto-denied in headless read-only mode). Use ONLY read-only file/search tools "
        "(`read_file`, `view_file`, `grep_search`, `list_dir`) or the provided context."
    )


_SESSION_RESUME_NOT_FOUND_RE = re.compile(
    r"(?:session_resume_not_found"
    r"|conversation\s+[\"']?[^\s\"']+[\"']?\s+not\s+found"
    r"|no\s+conversation\s+found"
    r"|session\s+(?:id\s+)?[\"']?[^\s\"']*[\"']?\s*not\s+found)",
    re.IGNORECASE,
)
_NON_RECOVERABLE_SESSION_ERR_RE = re.compile(
    r"(?:timed?\s*out|timeout|deadline"
    r"|rate[\s_-]*limit|too\s+many\s+requests|\b429\b|quota\s+exceeded|credit"
    r"|unauthori[sz]ed|unauthenticated|\b401\b|\b403\b|forbidden|invalid[\s_-]+api[\s_-]+key"
    r"|auth(?:entication|orization)?\s+(?:error|failed|required)"
    r"|cancell?ed)",
    re.IGNORECASE,
)


def responder_has_builtin_session_retry(responder: Any) -> bool:
    """Return True when a responder already performs its own single stale-session retry."""
    if responder is None:
        return False
    if bool(getattr(responder, "_handles_stale_session_retry", False)):
        return True
    qualname = str(getattr(responder, "__qualname__", "") or "")
    return qualname in (
        "_make_planning_agent_responder.<locals>._respond",
        "_make_chat_qa_responder.<locals>._respond",
    )


def _has_partial_output(resp: dict[str, Any], *, streamed_partial: bool = False) -> bool:
    if streamed_partial:
        return True
    if (
        resp.get("partial")
        or resp.get("has_partial_output")
        or resp.get("emitted_partial")
        or resp.get("streamed_chunks")
        or str(resp.get("partial_reply") or "").strip()
    ):
        return True
    meta = resp.get("metadata") if isinstance(resp.get("metadata"), dict) else {}
    if meta.get("partial") or meta.get("has_partial_output") or str(meta.get("partial_reply") or "").strip():
        return True
    reply = str(resp.get("reply") or "").strip()
    if not reply:
        return False
    if "Nội dung" in reply and "đã sinh" in reply:
        return True
    err_clean = str(resp.get("error") or "").strip()
    reply_low = reply.lower()
    is_error_only = (
        reply.startswith("**⚠️")
        or (bool(err_clean) and reply == err_clean)
        or (reply_low.startswith("error:") and bool(_SESSION_RESUME_NOT_FOUND_RE.search(reply)))
    )
    return not is_error_only


_ALLOWED_STRUCTURED_SESSION_ERROR_VALUES = frozenset({
    "session_resume_not_found",
    "session_not_found",
    "conversation_not_found",
    "cli_error",
})
_NON_RECOVERABLE_HTTP_STATUSES = frozenset({401, 403, 408, 429, 499})
_ABORT_OR_TIMEOUT_FLAGS = ("cancelled", "canceled", "interrupted", "timed_out", "timeout")
_PRIOR_RETRY_FLAGS = (
    "reset_session",
    "session_recovered",
    "recovery_attempted",
    "retried",
    "retry_attempted",
    "already_retried",
    "session_retried",
    "failover_from",
    "failover_attempted",
)
_ATTEMPT_COUNT_KEYS = ("attempts", "attempt")
_RETRY_COUNT_KEYS = ("retry_count", "retries", "recovery_attempts", "session_recovery_attempt")
_STRUCTURED_ERROR_KEYS = ("error_kind", "error_type", "error_family", "error_code")
_HTTP_STATUS_KEYS = ("status_code", "http_status")


def _exceeds_count_limit(container: dict[str, Any], keys: tuple[str, ...], limit: int) -> bool:
    for key in keys:
        if key not in container:
            continue
        raw = container.get(key)
        if raw is None or raw == "":
            continue
        if isinstance(raw, bool):
            if raw:
                return True
            continue
        try:
            if int(raw) > limit:
                return True
        except (TypeError, ValueError):
            return True
    return False


def _has_disallowed_structured_error(container: dict[str, Any]) -> bool:
    for key in _HTTP_STATUS_KEYS:
        raw = container.get(key)
        if raw is None or raw == "":
            continue
        if isinstance(raw, bool):
            return True
        try:
            code = int(raw)
        except (TypeError, ValueError):
            return True
        if code in _NON_RECOVERABLE_HTTP_STATUSES or code >= 500:
            return True
    for key in _STRUCTURED_ERROR_KEYS:
        val = str(container.get(key) or "").strip().lower()
        if val and val not in _ALLOWED_STRUCTURED_SESSION_ERROR_VALUES:
            return True
    return False


def is_session_resume_not_found_failure(resp: Any, *, streamed_partial: bool = False) -> bool:
    """Strictly classify confirmed, clean, single-attempt adapter failures caused by session_resume_not_found."""
    if not isinstance(resp, dict):
        return False
    if resp.get("ok") is not False:
        return False
    meta = resp.get("metadata") if isinstance(resp.get("metadata"), dict) else {}
    for container in (resp, meta):
        if any(container.get(k) for k in _ABORT_OR_TIMEOUT_FLAGS):
            return False
        if any(container.get(k) for k in _PRIOR_RETRY_FLAGS):
            return False
        if _exceeds_count_limit(container, _ATTEMPT_COUNT_KEYS, 1):
            return False
        if _exceeds_count_limit(container, _RETRY_COUNT_KEYS, 0):
            return False
        if _has_disallowed_structured_error(container):
            return False
    if _has_partial_output(resp, streamed_partial=streamed_partial):
        return False

    parts = [str(resp.get(k) or "") for k in ("error", "raw_stderr", "error_code", "error_family", "error_kind", "error_type")]
    for mk in ("error_code", "error_family", "error_kind", "error_type"):
        mv = str(meta.get(mk) or "").strip()
        if mv:
            parts.append(mv)
    haystack = "\n".join(p for p in parts if p)
    if not haystack or _NON_RECOVERABLE_SESSION_ERR_RE.search(haystack):
        return False
    return bool(_SESSION_RESUME_NOT_FOUND_RE.search(haystack))


_HEADLESS_PERM_DENIED_RE = re.compile(
    r"(?:jetski:\s*no\s+output\s+produced[^\n]*(?:auto-denied|headless\s+mode\s+cannot\s+prompt|permission)"
    r"|permission\s+that\s+headless\s+mode\s+cannot\s+prompt"
    r"|headless\s+mode\s+cannot\s+prompt"
    r"|requires\s+permission\s+in\s+headless"
    r"|auto-denied[^\n]*(?:permission|permissions\.allow))",
    re.IGNORECASE,
)
_HEADLESS_PERM_PRIOR_RETRY_FLAGS = (
    *_PRIOR_RETRY_FLAGS,
    "context_only_retry",
    "headless_permission_recovered",
)


def _extract_denied_permissions_list(resp: dict[str, Any]) -> list[str]:
    out: list[str] = []
    meta = resp.get("metadata") if isinstance(resp.get("metadata"), dict) else {}
    for container in (resp, meta):
        perm = container.get("permission_denied")
        if isinstance(perm, dict):
            for p in perm.get("permissions") or ():
                ps = str(p or "").strip()
                if ps and ps not in out:
                    out.append(ps)
    return out


def is_headless_permission_denied_failure(resp: Any, *, streamed_partial: bool = False) -> bool:
    """Strictly classify single-attempt headless tool permission auto-denial failures (never interactive/retried)."""
    if not isinstance(resp, dict):
        return False
    if resp.get("ok") is not False:
        return False
    meta = resp.get("metadata") if isinstance(resp.get("metadata"), dict) else {}
    for container in (resp, meta):
        if any(container.get(k) for k in _ABORT_OR_TIMEOUT_FLAGS):
            return False
        if any(container.get(k) for k in _HEADLESS_PERM_PRIOR_RETRY_FLAGS):
            return False
        if _exceeds_count_limit(container, _ATTEMPT_COUNT_KEYS, 1):
            return False
        if _exceeds_count_limit(container, (*_RETRY_COUNT_KEYS, "permission_retry_count"), 0):
            return False
    if _has_partial_output(resp, streamed_partial=streamed_partial):
        return False

    for container in (resp, meta):
        if str(container.get("error_family") or "").strip().lower() == "headless_permission_denied":
            return True

    parts = [
        str(resp.get(k) or "")
        for k in ("error", "raw_stderr", "error_code", "error_family")
    ]
    for container in (resp, meta):
        perm = container.get("permission_denied")
        if isinstance(perm, dict) and perm.get("raw_message"):
            parts.append(str(perm.get("raw_message") or ""))
    haystack = "\n".join(p for p in parts if p)
    if not haystack or _NON_RECOVERABLE_SESSION_ERR_RE.search(haystack):
        return False
    return bool(_HEADLESS_PERM_DENIED_RE.search(haystack))


def build_context_only_fallback_prompt(
    base_prompt: str,
    denied_permissions: list[str] | None = None,
) -> str:
    """Append a strict no-tool context-only fallback directive for a single headless permission retry."""
    perms_note = (
        f" ({', '.join(str(p) for p in denied_permissions if str(p).strip())})"
        if denied_permissions
        else ""
    )
    directive = (
        f"[HEADLESS CONTEXT-ONLY FALLBACK]: Headless tool permission was auto-denied{perms_note}. "
        "DO NOT invoke ANY tool (no `read_file`, `view_file`, `grep_search`, `list_dir`, `run_command`, "
        "`bash`, or MCP tools). Answer directly and concisely using ONLY the Context Pack and discussion "
        "already provided above, preserving the exact required response/verdict format."
    )
    cleaned = str(base_prompt or "").strip()
    if "[HEADLESS CONTEXT-ONLY FALLBACK]" in cleaned:
        return cleaned
    return f"{cleaned}\n\n{directive}" if cleaned else directive


def has_time_budget_for_retry(
    resp: dict[str, Any],
    *,
    deadline_mono: float | None = None,
) -> tuple[bool, float | None]:
    """Verify remaining time budget before a single recovery call without resetting deadlines."""
    reported_raw = resp.get("remaining_budget_seconds") if isinstance(resp, dict) else None
    reported_rem: float | None = None
    if reported_raw is not None:
        try:
            reported_rem = float(reported_raw)
        except (TypeError, ValueError):
            return False, 0.0
        if reported_rem <= 0.0:
            return False, 0.0

    if deadline_mono is not None:
        rem = float(deadline_mono) - time.monotonic()
        if reported_rem is not None:
            rem = min(rem, reported_rem)
        if rem <= 0.0:
            return False, 0.0
        return True, rem

    return True, reported_rem


def normalize_model_name(model: Any, *, max_len: int | None = None) -> str:
    """Normalize a model identifier, stripping only the exact '(default)' placeholder (case-insensitive).

    Preserves casing, length bounds (when `max_len` is given), and semantics of all valid models.
    """
    cleaned = str(model or "").strip()
    if not cleaned or cleaned.lower() == _DEFAULT_MODEL_PLACEHOLDER:
        return ""
    return cleaned[:max_len] if max_len is not None else cleaned


def resolve_effective_model(*candidates: Any, max_len: int | None = None) -> str:
    """Normalize each candidate before fallback; return the first valid model or ''."""
    for candidate in candidates:
        cleaned = normalize_model_name(candidate, max_len=max_len)
        if cleaned:
            return cleaned
    return ""


def sanitize_planning_config_models(raw_config: dict[str, Any] | None) -> dict[str, Any]:
    """Return a copy of planning_config with '(default)' placeholders and transient run keys stripped."""
    if not isinstance(raw_config, dict):
        return {}
    out = dict(raw_config)
    out.pop("execute_plan_message_id", None)
    if "auto_execute" in out:
        out["auto_execute"] = False
    if "executor_permission_mode" in out:
        out["executor_permission_mode"] = "auto"
    for top_key in ("model", "default_model", "executor_model"):
        if top_key in out:
            out[top_key] = normalize_model_name(out.get(top_key), max_len=120)
    raw_participants = out.get("participants")
    if isinstance(raw_participants, list):
        sanitized_participants: list[Any] = []
        for item in raw_participants:
            if isinstance(item, dict) and "model" in item:
                sanitized_participants.append(
                    {
                        **item,
                        "model": normalize_model_name(item.get("model"), max_len=120),
                    }
                )
            else:
                sanitized_participants.append(item)
        out["participants"] = sanitized_participants
    raw_exec = out.get("executor")
    if isinstance(raw_exec, dict) and "model" in raw_exec:
        out["executor"] = {
            **raw_exec,
            "model": normalize_model_name(raw_exec.get("model"), max_len=120),
        }
    return out

_MODEL_PREFIX_RE = re.compile(
    r"^(?:cx|openai|anthropic|google|deepseek|qwen|meta-llama|x-ai|xai|mistralai|groq|openrouter)/",
    re.I,
)
_MODEL_SUFFIX_RE = re.compile(
    r"(?:\[\d+[km]\]|-(?:auto-review|review|xhigh|high|medium|med|low|minimal|latest|preview|exp))+$",
    re.I,
)
_SKIP_AUTO_MODEL_RE = re.compile(r"(?:^|/)(?:auto$|codex-auto-review$)|(?:auto-review|-review)$", re.I)
_SECURITY_GOAL_RE = re.compile(
    r"(?:\b(?:auth|oauth|jwt|csrf|xss|ssrf|rbac|acl|permission|permissions|security|secret|secrets|token|sandbox|migration|migrate|deploy|deployment|production|rollback|infra|infrastructure|docker|firewall|ssl|tls|encrypt|encryption|sql\s+injection)\b|bảo\s*mật|phân\s*quyền|xác\s*thực|triển\s*khai\s*prod)",
    re.I,
)


def normalize_model_variant(adapter_id: str, model: Any = "") -> str:
    """Return a canonical variant key so proxy aliases (e.g. `cx/gpt-6.3-astra` and `gpt-6.3-astra`) match.

    Empty model names fall back to `adapter:<adapter_id>` so two distinct adapters using their
    own CLI defaults are still counted separately when no model catalog is attached.
    """
    aid = str(adapter_id or "").strip().lower()
    raw = normalize_model_name(model).lower()
    if not raw:
        return f"adapter:{aid}" if aid else ""
    cleaned = _MODEL_PREFIX_RE.sub("", raw)
    cleaned = _MODEL_SUFFIX_RE.sub("", cleaned).strip("-_/")
    return cleaned or raw


def normalize_provider_family(adapter_id: str, model: Any = "") -> str:
    """Map an adapter/model pair to a broad underlying model family (`openai`, `anthropic`, `gemini`, ...)."""
    variant = normalize_model_variant(adapter_id, model)
    aid = str(adapter_id or "").strip().lower()
    if not variant or variant.startswith("adapter:"):
        if "claude" in aid or "anthropic" in aid:
            return "anthropic"
        if "codex" in aid or "openai" in aid or "9router" in aid:
            return "openai"
        if "gemini" in aid or "agy" in aid:
            return "gemini"
        if "deepseek" in aid:
            return "deepseek"
        if "xai" in aid or "grok" in aid:
            return "xai"
        return aid or "unknown"
    if variant.startswith(("gpt-", "gpt4", "gpt5", "gpt6", "o1", "o3", "o4", "codex")):
        return "openai"
    if variant.startswith(("claude", "sonnet", "opus", "haiku")):
        return "anthropic"
    if variant.startswith("gemini"):
        return "gemini"
    if variant.startswith("deepseek"):
        return "deepseek"
    if variant.startswith("grok"):
        return "xai"
    if variant.startswith("qwen"):
        return "qwen"
    if variant.startswith("llama"):
        return "llama"
    return variant


def _model_tier_score(model: str, *, is_default: bool = False) -> int:
    low = model.lower()
    score = 40 if is_default else 0
    if any(t in low for t in ("xhigh", "opus", "reasoner", "o3")):
        score += 30
    elif any(t in low for t in ("-high", "pro", "sonnet", "astra", "carbon")):
        score += 24
    elif any(t in low for t in ("-medium", "sol", "terra", "neon", "gpt-5", "gpt-6", "gpt-4.1", "grok-3")):
        score += 18
    if any(t in low for t in ("-low", "-mini", "-lite", "haiku", "flash-lite", "minimal")):
        score -= 16
    elif "flash" in low:
        score -= 8
    return score


def _read_active_cooldowns(db: Any) -> tuple[set[str], set[tuple[str, str]]]:
    """Return `(cooled_adapters, cooled_pairs)` with positive remaining cooldown."""
    if db is None:
        return set(), set()
    try:
        from .gateway_cooldowns import read_cooldowns
        entries = read_cooldowns(db)
    except Exception:
        return set(), set()
    adapters: set[str] = set()
    pairs: set[tuple[str, str]] = set()
    for key, cd in (entries or {}).items():
        try:
            if float(getattr(cd, "remaining", 0.0)) <= 0.0:
                continue
            _scope, aid, mdl = key
        except Exception:
            continue
        aid_s = str(aid or "").strip()
        mdl_s = normalize_model_name(mdl)
        if not aid_s:
            continue
        if not mdl_s:
            adapters.add(aid_s)
        else:
            pairs.add((aid_s, mdl_s.lower()))
    return adapters, pairs


def auto_resolve_planning_participants(
    *,
    verified_map: dict[str, dict[str, Any]],
    adapter_catalog: list[dict[str, Any]] | None = None,
    cooldown_adapters: set[str] | None = None,
    cooldown_pairs: set[tuple[str, str]] | None = None,
    user_goal: str = "",
    desired_count: int = MAX_PLANNING_AGENTS,
) -> list[dict[str, Any]]:
    """Auto-assemble 2–3 diverse planning participants prioritizing distinct families & healthy adapters."""
    target = max(MIN_PLANNING_AGENTS, min(MAX_PLANNING_AGENTS, int(desired_count or MAX_PLANNING_AGENTS)))
    cooled_a = {str(a).strip() for a in (cooldown_adapters or set()) if str(a).strip()}
    cooled_p = {(str(a).strip(), str(m).strip().lower()) for a, m in (cooldown_pairs or set())}

    catalog_by_id: dict[str, dict[str, Any]] = {}
    for item in adapter_catalog or []:
        if isinstance(item, dict) and item.get("id"):
            catalog_by_id[str(item["id"]).strip()] = item

    def _adapter_rank(aid: str) -> tuple[int, str]:
        cap = verified_map.get(aid) or {}
        score = (
            (250 if int(cap.get("supports_readonly") or 0) else 0)
            + (100 if int(cap.get("supports_structured_out") or 0) else 0)
            + (50 if int(cap.get("supports_usage_metrics") or 0) else 0)
            + (25 if int(cap.get("supports_native_resume") or 0) else 0)
        )
        return (-score, aid)

    ordered_aids = sorted(verified_map.keys(), key=_adapter_rank)

    def _build_candidates(skip_cooldowns: bool) -> list[tuple[int, int, str, str]]:
        # Returns tuples: (is_primary_default_rank, -score, adapter_id, model)
        out: list[tuple[int, int, str, str]] = []
        for aid_idx, aid in enumerate(ordered_aids):
            if skip_cooldowns and aid in cooled_a:
                continue
            cat = catalog_by_id.get(aid) or {}
            cfg_obj = cat.get("config") if isinstance(cat.get("config"), dict) else {}
            default_model = normalize_model_name(
                cfg_obj.get("default_model") or cat.get("cli_default_model") or "",
                max_len=120,
            )
            raw_models: list[str] = []
            if default_model and not _SKIP_AUTO_MODEL_RE.search(default_model):
                raw_models.append(default_model)
            for it in cat.get("available_model_items") or []:
                mid = normalize_model_name((it.get("id") if isinstance(it, dict) else it), max_len=120)
                if mid and mid not in raw_models and not _SKIP_AUTO_MODEL_RE.search(mid):
                    raw_models.append(mid)
            for m in cat.get("available_models") or []:
                mid = normalize_model_name(m, max_len=120)
                if mid and mid not in raw_models and not _SKIP_AUTO_MODEL_RE.search(mid):
                    raw_models.append(mid)

            # Avoid duplicate proxy-prefixed models on codex_local or proxy models already represented by default
            aid_low = aid.lower()
            if aid_low == "codex_local":
                raw_models = [m for m in raw_models if not m.lower().startswith("cx/")]
                if "gpt-6.3-astra" in raw_models:
                    raw_models.remove("gpt-6.3-astra")
                    raw_models.insert(0, "gpt-6.3-astra")
            elif aid_low == "custom_api_9router" or "9router" in aid_low:
                raw_models = [default_model] if default_model else raw_models[:1]

            if not raw_models:
                if skip_cooldowns and (aid, "") in cooled_p:
                    continue
                out.append((aid_idx, 0, aid, ""))
                continue

            for m_idx, mid in enumerate(raw_models):
                if skip_cooldowns and (aid, mid.lower()) in cooled_p:
                    continue
                # Keep at most 1 best candidate per model_variant within the same adapter
                tier = _model_tier_score(mid, is_default=(mid == default_model or m_idx == 0))
                out.append((aid_idx if m_idx == 0 else aid_idx + 100, -tier, aid, mid))
        return out

    def _pick_from(candidates: list[tuple[int, int, str, str]]) -> list[tuple[str, str]]:
        chosen: list[tuple[str, str]] = []
        used_families: set[str] = set()
        used_variants: set[str] = set()

        # Pass 1: distinct provider family + distinct model variant (strongest primary first)
        for _a_rank, _neg_tier, aid, mid in sorted(candidates, key=lambda x: (x[0], x[1], x[2], x[3])):
            if len(chosen) >= target:
                break
            fam = normalize_provider_family(aid, mid)
            var = normalize_model_variant(aid, mid)
            if fam in used_families or var in used_variants:
                continue
            chosen.append((aid, mid))
            used_families.add(fam)
            used_variants.add(var)

        # Pass 2: distinct model variant (e.g. gemini-4-carbon vs gemini-4-neon), still never duplicating same variant
        if len(chosen) < target:
            for _a_rank, _neg_tier, aid, mid in sorted(candidates, key=lambda x: (x[1], x[0], x[2], x[3])):
                if len(chosen) >= target:
                    break
                var = normalize_model_variant(aid, mid)
                if var in used_variants:
                    continue
                chosen.append((aid, mid))
                used_variants.add(var)

        return chosen

    healthy_candidates = _build_candidates(skip_cooldowns=True)
    chosen = _pick_from(healthy_candidates)
    if len(chosen) < MIN_PLANNING_AGENTS and (cooled_a or cooled_p):
        chosen = _pick_from(_build_candidates(skip_cooldowns=False))

    # Last-resort: if host only exposes 1 distinct adapter/model, duplicate with Architect + Critic roles
    # so planning can still run rather than crashing when a single provider is configured.
    if len(chosen) == 1:
        chosen.append(chosen[0])
    elif len(chosen) == 0 and ordered_aids:
        chosen = [(ordered_aids[0], ""), (ordered_aids[0], "")]

    is_security = bool(_SECURITY_GOAL_RE.search(str(user_goal or "")))
    if len(chosen) >= 3:
        roles = ("architect", "critic", "security") if is_security else ("architect", "critic", "pragmatist")
    else:
        roles = ("architect", "security") if is_security else ("architect", "critic")

    participants: list[dict[str, Any]] = []
    for idx, (aid, mid) in enumerate(chosen[:target]):
        role = roles[idx % len(roles)]
        preset = PLANNING_ROLE_PRESETS[role]
        participants.append(
            {
                "id": f"agent_{idx + 1}",
                "name": preset["name"],
                "role": role,
                "persona": preset["persona"],
                "adapter_id": aid,
                "model": mid,
                "is_lead": idx == 0,
            }
        )
    return participants


_GOVERNING_PRINCIPLES_BLOCK = "\n".join(
    [
        "## Governing Principles (MANDATORY)",
        "1. **Nhu cầu người dùng (User Needs)**: Match the user's actual goal, workflow, and constraints; avoid over-engineering.",
        "2. **Logic kỹ thuật (Technical Logic)**: Ground claims in real code, edge cases, and system constraints.",
        "- **Tie-breaker**: If 2+ options tie on Technical Logic and depend on unclear user preference, do NOT guess or loop — list options + 1–3 crisp questions and end with `[VERDICT: NEED_USER_INPUT]`.",
    ]
)


def _participant_tag(p: dict[str, Any]) -> str:
    norm_model = normalize_model_name(p.get("model"))
    model_str = f"{p['adapter_id']}/{norm_model}" if norm_model else p["adapter_id"]
    role_str = p.get("role") or "member"
    return f"{p['name']} ({role_str} · {model_str})"


def _parse_verdict(
    reply: str, explicit: str | None, valid: frozenset[str],
    standalone: re.Pattern[str], inline: re.Pattern[str], default: str,
) -> tuple[str, str]:
    text = str(reply or "").rstrip()
    verdict = str(explicit or "").strip().upper()
    last = closing_status_line(text)
    match = standalone.fullmatch(last)
    if match:
        text = text[:-len(last)].strip()
    elif verdict not in valid:
        # Inline tags are advisory only. A quoted example must never approve writes.
        tag = inline.search(last)
        if tag and tag.end() == len(last) and tag.group(1).upper() not in ("AGREE", "PASS"):
            match = tag
    if verdict not in valid:
        verdict = match.group(1).upper() if match else default
    return verdict, text.strip()


def parse_agent_verdict(
    reply_text: str,
    *,
    explicit_verdict: str | None = None,
    is_opening_turn: bool = False,
) -> tuple[str, str]:
    """Extract verdict (`AGREE` | `REVISE` | `NEED_USER_INPUT`) and clean raw tag line from reply."""
    return _parse_verdict(
        reply_text, explicit_verdict, VALID_VERDICTS, _VERDICT_RE, _VERDICT_INLINE_RE,
        "PROPOSAL" if is_opening_turn else VERDICT_REVISE,
    )


def parse_review_verdict(
    reply_text: str,
    *,
    explicit_verdict: str | None = None,
) -> tuple[str, str]:
    """Extract post-execution review verdict (`PASS` | `NEEDS_FIX`) and strip raw tag line.

    Strictly fail-closed: if no explicit verdict tag is found, defaults to `NEEDS_FIX`
    so an ambiguous or truncated review can never falsely report 100% OK.
    """
    return _parse_verdict(
        reply_text, explicit_verdict, VALID_REVIEW_VERDICTS, _REVIEW_VERDICT_RE,
        _REVIEW_VERDICT_INLINE_RE, REVIEW_VERDICT_NEEDS_FIX,
    )


def normalize_planning_config(
    raw_config: dict[str, Any] | None,
    *,
    verified_adapters: list[dict[str, Any]],
    allowed_adapters: list[str] | None = None,
    adapter_catalog: list[dict[str, Any]] | None = None,
    cooldown_adapters: set[str] | None = None,
    cooldown_pairs: set[tuple[str, str]] | None = None,
    user_goal: str = "",
) -> dict[str, Any]:
    """Validate and normalize a Planning Group Chat roster (auto-assembling when `team_mode == 'auto'` or empty)."""
    cfg = raw_config if isinstance(raw_config, dict) else {}
    verified_map = {
        str(a["adapter_id"]): a
        for a in verified_adapters
        if int(a.get("production_enabled") or 0) == 1
    }
    if allowed_adapters:
        allowed_set = {str(x).strip() for x in allowed_adapters if str(x).strip()}
        verified_map = {k: v for k, v in verified_map.items() if k in allowed_set}

    if not verified_map:
        raise ValueError(
            "Không có CLI adapter nào đã verify và được phép sử dụng cho project này."
        )

    raw_team_mode = str(cfg.get("team_mode") or "").strip().lower()
    raw_participants = cfg.get("participants")
    auto_assembled = False
    if raw_participants is None or (isinstance(raw_participants, list) and len(raw_participants) == 0):
        raw_participants = auto_resolve_planning_participants(
            verified_map=verified_map,
            adapter_catalog=adapter_catalog,
            cooldown_adapters=cooldown_adapters,
            cooldown_pairs=cooldown_pairs,
            user_goal=user_goal,
        )
        auto_assembled = True
    elif not isinstance(raw_participants, list):
        raise ValueError("Chế độ Planning cần cấu hình từ 2 đến 3 agent tham gia thảo luận.")
    if len(raw_participants) < MIN_PLANNING_AGENTS or len(raw_participants) > MAX_PLANNING_AGENTS:
        raise ValueError(
            f"Chế độ Planning hỗ trợ từ {MIN_PLANNING_AGENTS} đến {MAX_PLANNING_AGENTS} agent "
            f"(đang nhận {len(raw_participants)})."
        )
    team_mode = "auto" if (auto_assembled or raw_team_mode == "auto") else "custom"

    normalized: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    lead_index: int | None = None

    for idx, item in enumerate(raw_participants):
        if not isinstance(item, dict):
            raise ValueError(f"Agent #{idx + 1} có định dạng không hợp lệ.")
        adapter_id = str(item.get("adapter_id") or "").strip()
        if not adapter_id:
            raise ValueError(f"Agent #{idx + 1} chưa chọn CLI adapter.")
        if adapter_id not in verified_map:
            raise ValueError(
                f"Adapter '{adapter_id}' của Agent #{idx + 1} chưa được verify hoặc không được phép theo policy."
            )

        default_role = DEFAULT_ROLE_ORDER[idx % len(DEFAULT_ROLE_ORDER)]
        role = str(item.get("role") or default_role).strip().lower()[:32] or default_role
        preset = PLANNING_ROLE_PRESETS.get(role, {})
        name = str(item.get("name") or preset.get("name") or f"Agent {idx + 1}").strip()[:40]
        persona = str(item.get("persona") or preset.get("persona") or "").strip()[:300]
        model = normalize_model_name(item.get("model"), max_len=120)

        pid = str(item.get("id") or f"agent_{idx + 1}").strip()[:32] or f"agent_{idx + 1}"
        if pid in seen_ids:
            pid = f"agent_{idx + 1}"
        seen_ids.add(pid)

        is_lead = bool(item.get("is_lead", False))
        if is_lead and lead_index is None:
            lead_index = idx

        normalized.append(
            {
                "id": pid,
                "name": name,
                "role": role,
                "persona": persona,
                "adapter_id": adapter_id,
                "model": model,
                "is_lead": False,
            }
        )

    if lead_index is None:
        lead_index = 0
    normalized[lead_index]["is_lead"] = True

    try:
        max_rounds = int(cfg.get("max_rounds", MAX_CONSENSUS_ROUNDS))
    except (TypeError, ValueError):
        max_rounds = MAX_CONSENSUS_ROUNDS
    max_rounds = max(2, min(MAX_CONSENSUS_ROUNDS, max_rounds))

    default_exec_mode = "parallel_opening" if auto_assembled else "sequential"
    exec_mode = str(cfg.get("execution_mode") or default_exec_mode).strip().lower()
    if exec_mode not in ("sequential", "parallel_opening"):
        exec_mode = default_exec_mode

    auto_execute = cfg.get("auto_execute", False)
    if not isinstance(auto_execute, bool):
        raise ValueError("auto_execute phải là true hoặc false.")
    try:
        raw_cycles = cfg.get("max_review_cycles", cfg.get("max_fix_rounds", DEFAULT_MAX_REVIEW_CYCLES))
        max_review_cycles = int(raw_cycles)
    except (TypeError, ValueError):
        max_review_cycles = DEFAULT_MAX_REVIEW_CYCLES
    max_review_cycles = max(1, min(MAX_REVIEW_CYCLES_CAP, max_review_cycles))

    executor_permission_mode = execution_permission(cfg.get("executor_permission_mode", "auto"))

    # Resolve Execution Agent (defaults to Pragmatist if present, else Lead)
    default_exec_p = next(
        (p for p in normalized if p.get("role") == "pragmatist"),
        normalized[lead_index],
    )
    raw_exec = cfg["executor"] if isinstance(cfg.get("executor"), dict) else {}
    exec_pid = str(raw_exec.get("participant_id") or "").strip()[:32]
    matched_p = next((p for p in normalized if p["id"] == exec_pid), None) if exec_pid else None
    exec_aid = "" if matched_p else str(raw_exec.get("adapter_id") or "").strip()
    if exec_aid and exec_aid not in verified_map and (auto_execute or cfg.get("execute_plan_message_id")):
        raise ValueError(f"Adapter '{exec_aid}' của Execution Agent chưa được verify hoặc không được phép theo policy.")
    if exec_aid and exec_aid in verified_map:
        norm_executor = {
            "participant_id": "",
            "adapter_id": exec_aid,
            "model": normalize_model_name(raw_exec.get("model"), max_len=120),
            "name": str(raw_exec.get("name") or "Executor").strip()[:40] or "Executor",
        }
    else:
        executor = matched_p or default_exec_p
        norm_executor = {
            "participant_id": executor["id"],
            "adapter_id": executor["adapter_id"],
            "model": executor["model"],
            "name": executor["name"],
        }

    distinct_variants = {normalize_model_variant(p["adapter_id"], p["model"]) for p in normalized}
    out_cfg: dict[str, Any] = {
        "team_mode": team_mode,
        "participants": normalized,
        "execution_mode": exec_mode,
        "stop_policy": "consensus",
        "max_rounds": max_rounds,
        "distinct_model_count": len(distinct_variants),
        "auto_execute": auto_execute,
        "executor": norm_executor,
        "executor_permission_mode": executor_permission_mode,
        "max_review_cycles": max_review_cycles,
    }
    exec_plan_mid = str(cfg.get("execute_plan_message_id") or "").strip()[:80]
    if exec_plan_mid:
        out_cfg["execute_plan_message_id"] = exec_plan_mid
    return out_cfg


def _format_transcript(
    entries: list[dict[str, Any]],
    *,
    max_chars_per_entry: int = 1400,
    max_total_chars: int = 8000,
    compact_agrees: bool = True,
) -> str:
    blocks: list[str] = []
    used = 0
    # Prioritize newest entries if transcript exceeds total budget so argv stays bounded
    selected: list[tuple[dict[str, Any], str]] = []
    for entry in reversed(entries):
        verdict = str(entry.get("verdict") or entry.get("phase") or "").strip().upper()
        raw_text = str(entry.get("content") or "").strip()
        if compact_agrees and verdict == VERDICT_AGREE and len(raw_text) > 220:
            first_line = " ".join(raw_text.splitlines())[:200].rstrip()
            text = f"{first_line}… *(đồng thuận)*"
        elif len(raw_text) > max_chars_per_entry:
            text = raw_text[:max_chars_per_entry] + "\n... [truncated]"
        else:
            text = raw_text
        est = len(text) + 72
        if selected and (used + est) > max_total_chars:
            break
        selected.append((entry, text))
        used += est
    selected.reverse()
    if len(selected) < len(entries):
        blocks.append(f"*({len(entries) - len(selected)} lượt đầu đã được nén để tối ưu token)*")
    for entry, text in selected:
        p = entry["participant"]
        rnd = entry["round"]
        verdict = entry.get("verdict") or entry.get("phase") or ""
        blocks.append(
            f"### [Vòng {rnd} · {verdict}] {_participant_tag(p)}\n{text}"
        )
    return "\n\n".join(blocks)


def build_opening_prompt(
    *,
    project_slug: str,
    feature_id: str | None,
    participant: dict[str, Any],
    all_participants: list[dict[str, Any]],
    compiled_prompt_context: str,
    user_goal: str,
    is_parallel: bool = False,
) -> str:
    teammates = ", ".join(
        _participant_tag(p) for p in all_participants if p["id"] != participant["id"]
    )
    scope = f"project `{project_slug}`" + (f" (feature `{feature_id}`)" if feature_id else "")
    turn_intro = (
        f"You are **{participant['name']}** (`{participant['role']}`) in Round 1 (independent parallel opening) of a Multi-Agent Planning session for {scope}."
        if is_parallel
        else f"You are **{participant['name']}** (`{participant['role']}`) speaking FIRST in a Multi-Agent Planning session for {scope}."
    )
    sections = [
        "\n".join(
            [
                turn_intro,
                f"Perspective: {participant['persona'] or 'Provide a rigorous engineering plan.'}",
                f"Teammates: {teammates}.",
                "Mode: STRICTLY READ-ONLY. Inspect at most 3–5 targeted source files if needed (no full-repo scans); DO NOT edit, create, or delete files.",
                _readonly_tool_instruction(participant.get("adapter_id", "")),
                "Output audience: **internal agent-to-agent brief** (collapsed from the user by default). Think deeply before writing, then emit ONLY dense, decision-grade bullets in the user's language — no greetings, no restating the goal, no filler prose, no pasted code blocks (cite `path:line`).",
            ]
        ),
        _GOVERNING_PRINCIPLES_BLOCK,
    ]
    if compiled_prompt_context:
        sections.append(f"## Compiled Project & Thread Context\n{compiled_prompt_context}")
    sections.append(f"## User Planning Goal\n{user_goal}")
    sections.append(
        "\n".join(
            [
                "## Your Turn — Opening Proposal (Round 1)",
                "Return 3 compact bullet groups (**<= 220 words total**, keep exact `path:line` and concrete contracts):",
                "- **Phạm vi**: core user need & scope boundary.",
                "- **Thiết kế**: architecture, affected files/APIs, key rationale.",
                "- **Rủi ro / Mở**: edge cases or true logic ties needing user input.",
                "Final line: EXACTLY one tag — `[VERDICT: REVISE]` (normal proposal) or `[VERDICT: NEED_USER_INPUT]` (only if 2+ options tie on logic; include 1–3 crisp questions).",
            ]
        )
    )
    return "\n\n".join(sections)


def build_sequential_turn_prompt(
    *,
    project_slug: str,
    feature_id: str | None,
    participant: dict[str, Any],
    all_participants: list[dict[str, Any]],
    round_num: int,
    max_rounds: int,
    compiled_prompt_context: str,
    user_goal: str,
    prior_entries: list[dict[str, Any]],
) -> str:
    teammates = ", ".join(
        _participant_tag(p) for p in all_participants if p["id"] != participant["id"]
    )
    scope = f"project `{project_slug}`" + (f" (feature `{feature_id}`)" if feature_id else "")
    transcript = _format_transcript(prior_entries)
    sections = [
        "\n".join(
            [
                f"You are **{participant['name']}** (`{participant['role']}`) in a Multi-Agent Planning session for {scope}.",
                f"Perspective: {participant['persona'] or 'Provide rigorous engineering critique and synthesis.'}",
                f"Teammates: {teammates}.",
                "Mode: STRICTLY READ-ONLY. Verify specific claims in at most 1–2 specific files if needed (no full-repo scans); NEVER edit or create files.",
                _readonly_tool_instruction(participant.get("adapter_id", "")),
                "Output audience: **internal agent-to-agent brief** (collapsed by default). Think deeply, then write ONLY the delta in the user's language — no greetings, no praise, no repeating agreed points.",
            ]
        ),
        _GOVERNING_PRINCIPLES_BLOCK,
    ]
    if compiled_prompt_context:
        sections.append(f"## Compiled Project & Thread Context\n{compiled_prompt_context}")
    sections.append(f"## User Planning Goal\n{user_goal}")
    sections.append(f"## Group Chat So Far\n{transcript}")
    sections.append(
        "\n".join(
            [
                f"## Your Turn — Sequential Critique & Convergence (Round {round_num}/{max_rounds})",
                "- Challenge only real logical flaws, missing edge cases, codebase mismatches (`path:line`), or deviations from user needs. Do NOT invent nitpicks.",
                "- If a peer flagged `NEED_USER_INPUT`, resolve it with Technical Logic if possible (`[VERDICT: REVISE]`); otherwise sharpen 1–3 crisp questions (`[VERDICT: NEED_USER_INPUT]`).",
                "- Length budget: **`<= 30 words`** (1 short line) if `[VERDICT: AGREE]`; **`<= 160 words`** (delta bullets only) if `[VERDICT: REVISE]` or `[VERDICT: NEED_USER_INPUT]`.",
                "Final line: EXACTLY one tag — `[VERDICT: AGREE]`, `[VERDICT: REVISE]`, or `[VERDICT: NEED_USER_INPUT]`.",
            ]
        )
    )
    return "\n\n".join(sections)


def build_synthesis_prompt(
    *,
    project_slug: str,
    feature_id: str | None,
    lead: dict[str, Any],
    compiled_prompt_context: str,
    user_goal: str,
    all_entries: list[dict[str, Any]],
    reached_consensus: bool = True,
) -> str:
    scope = f"project `{project_slug}`" + (f" (feature `{feature_id}`)" if feature_id else "")
    transcript = _format_transcript(all_entries, max_chars_per_entry=1600, max_total_chars=9000)
    consensus_note = (
        "All participating agents reached unanimous consensus."
        if reached_consensus
        else "Max discussion rounds reached — synthesize the strongest consensus plan and highlight any remaining trade-off."
    )
    sections = [
        "\n".join(
            [
                f"You are **{lead['name']}**, **Lead Synthesizer** for {scope}. {consensus_note}",
                "Mode: STRICTLY READ-ONLY. Synthesize strictly from the discussion above and avoid extra codebase scans. DO NOT edit or create repository files.",
                _readonly_tool_instruction(lead.get("adapter_id", "")),
                "This is the ONLY message the user reads by default (debate turns stay collapsed). Reply in the user's language with dense, concrete, execution-ready Markdown — no filler prose or debate pleasantries.",
            ]
        ),
        _GOVERNING_PRINCIPLES_BLOCK,
    ]
    if compiled_prompt_context:
        sections.append(f"## Compiled Project & Thread Context\n{compiled_prompt_context}")
    sections.append(f"## User Planning Goal\n{user_goal}")
    sections.append(f"## Group Discussion\n{transcript}")
    sections.append(
        "\n".join(
            [
                "## Final Task — Final Consensus Plan",
                "1. **Tóm tắt phương án chốt** (2–4 crisp lines tying User Needs + Technical Logic)",
                "2. **Quyết định chốt** (compact Markdown table: `Vấn đề | Quyết định & Lý do` — include only real trade-offs resolved)",
                "3. **Kế hoạch triển khai** (ordered concrete steps, exact file paths, contracts, edge cases)",
                "4. **Rủi ro & Checklist kiểm chứng** (tests, verification checks, rollback note)",
                "Do NOT include a `[VERDICT: ...]` tag.",
            ]
        )
    )
    return "\n\n".join(sections)


def build_clarification_prompt(
    *,
    project_slug: str,
    feature_id: str | None,
    lead: dict[str, Any],
    compiled_prompt_context: str,
    user_goal: str,
    all_entries: list[dict[str, Any]],
) -> str:
    scope = f"project `{project_slug}`" + (f" (feature `{feature_id}`)" if feature_id else "")
    transcript = _format_transcript(all_entries, max_chars_per_entry=1600, max_total_chars=8000)
    sections = [
        "\n".join(
            [
                f"You are **{lead['name']}** summarizing a clarification pause for {scope}.",
                "2+ options tie on Technical Logic and depend on user preference.",
                "Mode: STRICTLY READ-ONLY. Reply in the user's language with crisp, concise Markdown (avoid extra codebase scans).",
                _readonly_tool_instruction(lead.get("adapter_id", "")),
            ]
        ),
    ]
    if compiled_prompt_context:
        sections.append(f"## Compiled Project & Thread Context\n{compiled_prompt_context}")
    sections.append(f"## User Planning Goal\n{user_goal}")
    sections.append(f"## Group Discussion So Far\n{transcript}")
    sections.append(
        "\n".join(
            [
                "## Task — Clarify User Needs Before Finalizing Plan",
                "1. **Đã thống nhất** (brief bullets)",
                "2. **Phương án cân bằng** (compact Option A vs B: pros/cons)",
                "3. **Câu hỏi cần xác nhận** (1–3 direct questions with a recommended default)",
                "Invite the user to reply right here to lock the plan. Do NOT include a `[VERDICT: ...]` tag.",
            ]
        )
    )
    return "\n\n".join(sections)


def _select_reviewers(
    participants: list[dict[str, Any]],
    executor: dict[str, Any],
) -> list[dict[str, Any]]:
    """Select independent post-execution reviewers, prioritizing Critic first."""
    exec_pid = str(executor.get("participant_id") or "").strip()
    exec_pair = (str(executor.get("adapter_id") or ""), normalize_model_name(executor.get("model")))

    if exec_pid:
        peers = [p for p in participants if p.get("id") != exec_pid]
    else:
        peers = [
            p for p in participants
            if (str(p.get("adapter_id") or ""), normalize_model_name(p.get("model"))) != exec_pair
        ]
    chosen = peers if peers else list(participants)
    return [
        p
        for _idx, p in sorted(
            enumerate(chosen),
            key=lambda pair: (_REVIEW_ROLE_PRIORITY.get(str(pair[1].get("role") or ""), 9), pair[0]),
        )
    ]


def _git_ro(project_dir: str, args: list[str], *, timeout: float = 5.0) -> str | None:
    """Run a strictly read-only git command with a short timeout; returns stdout or None."""
    if not project_dir or not os.path.isdir(project_dir):
        return None
    try:
        proc = subprocess.run(
            ["git", "-C", project_dir, *args],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            errors="replace",
            timeout=timeout,
            check=False,
        )
        if proc.returncode != 0:
            return None
        return proc.stdout
    except Exception:
        return None


def _parse_porcelain_paths(porcelain_out: str) -> dict[str, tuple[str, int, int]]:
    """Parse `git status --porcelain` lines into {rel_path: (xy_status, mtime_ns, size)}."""
    entries: dict[str, tuple[str, int, int]] = {}
    for raw_line in (porcelain_out or "").splitlines():
        if len(raw_line) < 4:
            continue
        xy = raw_line[:2]
        path_part = raw_line[3:].strip()
        if " -> " in path_part:
            path_part = path_part.split(" -> ", 1)[1].strip()
        path_part = path_part.strip('"')
        if not path_part:
            continue
        entries[path_part] = (xy, 0, 0)
    return entries


def _stat_paths(project_dir: str, raw_entries: dict[str, tuple[str, int, int]]) -> dict[str, tuple[str, int, int]]:
    base = Path(project_dir)
    out: dict[str, tuple[str, int, int]] = {}
    for rel, (xy, _, _) in raw_entries.items():
        fp = base / rel
        try:
            st = fp.stat()
            out[rel] = (xy, int(st.st_mtime_ns), int(st.st_size))
        except OSError:
            out[rel] = (xy, -1, -1)
    return out


def _capture_workspace_baseline(project_dir: str) -> dict[str, Any]:
    """Capture a lightweight read-only baseline before execution so post-exec review isolates real changes."""
    head = (_git_ro(project_dir, ["rev-parse", "HEAD"]) or "").strip()
    porcelain = _git_ro(project_dir, ["status", "--porcelain"])
    if porcelain is None:
        return {"is_git": False, "head": "", "files": {}}
    files = _stat_paths(project_dir, _parse_porcelain_paths(porcelain))
    return {"is_git": True, "head": head, "files": files}


def _collect_workspace_changes(project_dir: str, baseline: dict[str, Any]) -> dict[str, Any]:
    """Compute files touched and commits created since `baseline` (strictly read-only)."""
    if not baseline.get("is_git"):
        return {
            "is_git": False,
            "changed_files": [],
            "new_commits": [],
            "diff_stat": "",
            "preexisting_dirty_count": 0,
            "summary_markdown": "*(Workspace không phải Git repo — phản biện hãy kiểm tra trực tiếp file đã sửa theo báo cáo của Execution Agent.)*",
        }

    base_head = str(baseline.get("head") or "")
    base_files: dict[str, tuple[str, int, int]] = dict(baseline.get("files") or {})
    cur_head = (_git_ro(project_dir, ["rev-parse", "HEAD"]) or "").strip()
    porcelain = _git_ro(project_dir, ["status", "--porcelain"]) or ""
    cur_files = _stat_paths(project_dir, _parse_porcelain_paths(porcelain))

    touched: list[str] = []
    seen_touched: set[str] = set()

    def _add_touched(p: str) -> None:
        if p and p not in seen_touched:
            seen_touched.add(p)
            touched.append(p)

    # 1. Files created, modified, or status-changed relative to baseline
    for rel, cur_sig in cur_files.items():
        if rel not in base_files or base_files[rel] != cur_sig:
            _add_touched(rel)
    for rel in base_files:
        if rel not in cur_files:
            _add_touched(rel)

    # 2. Files included in any new commits made during execution
    new_commits: list[str] = []
    commit_diff_stat = ""
    if base_head and cur_head and cur_head != base_head:
        log_out = _git_ro(project_dir, ["log", "--oneline", f"{base_head}..{cur_head}"]) or ""
        new_commits = [ln.strip() for ln in log_out.splitlines() if ln.strip()][:20]
        names_out = _git_ro(project_dir, ["diff", "--name-only", f"{base_head}..{cur_head}"]) or ""
        for ln in names_out.splitlines():
            _add_touched(ln.strip())
        commit_diff_stat = (_git_ro(project_dir, ["diff", "--stat", f"{base_head}..{cur_head}"]) or "").strip()

    # 3. Working-tree diff stat strictly scoped to touched files (ignores pre-existing dirty files!)
    wt_diff_stat = ""
    if touched:
        wt_diff_stat = (
            _git_ro(project_dir, ["diff", "--stat", "--", *touched[:40]]) or ""
        ).strip()

    preexisting_dirty_count = sum(
        1 for rel, sig in cur_files.items() if rel in base_files and base_files[rel] == sig
    )

    diff_parts = [p for p in (commit_diff_stat, wt_diff_stat) if p]
    diff_stat = "\n".join(diff_parts)[:3000]

    lines: list[str] = []
    if new_commits:
        lines.append("**New commits created during execution:**")
        for c in new_commits[:10]:
            lines.append(f"- `{c}`")
    if touched:
        lines.append(f"**Files created/modified during execution ({len(touched)}):**")
        for fp in touched[:40]:
            lines.append(f"- `{fp}`")
        if len(touched) > 40:
            lines.append(f"- *(... và {len(touched) - 40} file khác)*")
    else:
        lines.append("**Files created/modified during execution:** *(Chưa ghi nhận thay đổi file mới so với baseline — hãy kiểm tra kỹ xem tác vụ chỉ chạy lệnh hay đã bỏ sót sửa code!)*")
    if diff_stat:
        lines.append(f"\n```text\n{diff_stat}\n```")
    if preexisting_dirty_count > 0:
        lines.append(
            f"*(Lưu ý: Repo đã có sẵn {preexisting_dirty_count} file uncommitted không liên quan từ trước phiên thực thi — KHÔNG coi chúng là lỗi của nhiệm vụ này.)*"
        )

    return {
        "is_git": True,
        "changed_files": touched,
        "new_commits": new_commits,
        "diff_stat": diff_stat,
        "preexisting_dirty_count": preexisting_dirty_count,
        "summary_markdown": "\n".join(lines),
    }


def build_execution_prompt(
    *,
    project_slug: str,
    feature_id: str | None,
    executor: dict[str, Any],
    compiled_prompt_context: str,
    user_goal: str,
    final_plan_text: str,
    permission_mode: str = "auto",
) -> str:
    scope = f"project `{project_slug}`" + (f" (feature `{feature_id}`)" if feature_id else "")
    perm_note = (
        "Mode: Turbo. Implement and verify within the approved scope. Respect repository policy, sandbox restrictions and required human confirmations."
        if permission_mode == "turbo"
        else "Mode: Workspace Auto Execution. Implement the plan and verify changes directly in the workspace."
    )
    sections = [
        "\n".join(
            [
                f"You are **{executor['name']}** acting as the **Selected Execution Agent** for {scope}.",
                "Implement the approved plan below within the scope of the original user request.",
                perm_note,
                "Follow all repository and storage guardrails strictly (e.g., WD_BLACK-only policy where applicable; never delete unrelated user changes).",
                "Reply in the SAME language as the user using concise, evidence-backed Markdown.",
            ]
        ),
        _GOVERNING_PRINCIPLES_BLOCK,
    ]
    if compiled_prompt_context:
        sections.append(f"## Compiled Project Context\n{compiled_prompt_context[:4000]}")
    sections.append(f"## Original User Goal\n{user_goal}")
    sections.append(f"## Approved Plan\n{final_plan_text[:14000]}")
    sections.append(
        "\n".join(
            [
                "## Execution Instructions (Cycle 1)",
                "Execute the ENTIRE Final Consensus Plan end-to-end right now:",
                "1. Implement every agreed step cleanly in the actual codebase (no stubs, no TODO placeholders).",
                "2. Run the relevant tests, syntax/type checks, or verification commands to PROVE your implementation works.",
                "3. Fix any errors you discover before finishing your turn.",
                "4. End with a structured execution report:",
                "   - **Các thay đổi đã thực hiện** (exact file paths + concise summary of changes)",
                "   - **Kết quả kiểm thử / verify** (exact commands executed and pass/fail outputs)",
                "   - **Lưu ý / Rủi ro còn lại** (if any)",
                "An independent Critic/Reviewer agent will inspect your actual files and test results immediately after your turn.",
                "Do NOT include `[VERDICT: ...]` or `[REVIEW_VERDICT: ...]` tags.",
            ]
        )
    )
    return "\n\n".join(sections)


def build_execution_fix_prompt(
    *,
    project_slug: str,
    feature_id: str | None,
    executor: dict[str, Any],
    user_goal: str,
    final_plan_text: str,
    review_feedback: str,
    cycle: int,
    max_cycles: int,
    has_warm_session: bool,
    last_exec_summary: str = "",
    permission_mode: str = "auto",
) -> str:
    scope = f"project `{project_slug}`" + (f" (feature `{feature_id}`)" if feature_id else "")
    if has_warm_session:
        return "\n\n".join(
            [
                f"[SoftwareFactory Auto-Execute · Vòng sửa {cycle}/{max_cycles} · {permission_mode.upper()} · {scope}]",
                "Phản biện (Critic/Reviewer) vừa kiểm tra kết quả thực thi của bạn và yêu cầu chỉnh sửa trước khi nghiệm thu 100%.",
                f"## Danh sách vấn đề cần khắc phục từ Phản biện\n{review_feedback[:8000]}",
                "\n".join(
                    [
                        "## Yêu cầu thực thi tiếp",
                        "1. Khắc phục TRIỆT ĐỂ từng điểm Phản biện đã nêu trong mã nguồn thực tế.",
                        "2. Chạy lại toàn bộ test / kiểm chứng liên quan để chứng minh lỗi đã được xử lý và không gây hồi quy.",
                        "3. Báo cáo ngắn gọn từng mục đã sửa (file/dòng cụ thể) và kết quả chạy lệnh kiểm chứng.",
                        "Do NOT include `[VERDICT: ...]` or `[REVIEW_VERDICT: ...]` tags.",
                    ]
                ),
            ]
        )
    sections = [
        "\n".join(
            [
                f"You are **{executor['name']}** resuming **{permission_mode.upper()} execution** for {scope} — Fix Cycle {cycle}/{max_cycles}.",
                "The independent Critic/Reviewer inspected the previous implementation and requested fixes.",
                "Fix every single item thoroughly, re-run verification commands/tests, and report exact fixes + proof.",
                "Reply in the SAME language as the user using concise Markdown. Do NOT include `[VERDICT: ...]` or `[REVIEW_VERDICT: ...]` tags.",
            ]
        ),
        f"## Original User Goal\n{user_goal}",
        f"## 100% Unanimous Final Consensus Plan\n{final_plan_text[:10000]}",
    ]
    if last_exec_summary:
        sections.append(f"## Previous Execution Report\n{last_exec_summary[:3500]}")
    sections.append(f"## Reviewer Feedback (MUST FIX ALL ITEMS)\n{review_feedback[:8000]}")
    return "\n\n".join(sections)


def build_exec_review_prompt(
    *,
    project_slug: str,
    feature_id: str | None,
    reviewer: dict[str, Any],
    executor: dict[str, Any],
    user_goal: str,
    final_plan_text: str,
    exec_report_text: str,
    workspace_evidence_md: str,
    cycle: int,
    max_cycles: int,
    prior_review_notes: list[str] | None = None,
    peer_pass_notes: list[str] | None = None,
) -> str:
    scope = f"project `{project_slug}`" + (f" (feature `{feature_id}`)" if feature_id else "")
    sections = [
        "\n".join(
            [
                f"You are **{reviewer['name']}** (role: `{reviewer['role']}`) acting as an **Independent Post-Execution Reviewer (Phản biện kiểm chứng)** for {scope} — Check Cycle {cycle}/{max_cycles}.",
                f"Your perspective: {reviewer.get('persona') or 'Verify implementation completeness, correctness, edge cases, and real test evidence.'}",
                f"Execution Agent whose work you are auditing: **{_participant_tag(executor)}**.",
                "Mode: STRICTLY READ-ONLY verification. Inspect the actual modified files in the workspace to verify claims against real code. DO NOT edit, create, or delete any files.",
                _readonly_tool_instruction(reviewer.get("adapter_id", "")),
                "Reply in the SAME language as the user using concise, high-signal Markdown.",
            ]
        ),
        _GOVERNING_PRINCIPLES_BLOCK,
        f"## Original User Goal\n{user_goal}",
        f"## 100% Unanimous Final Consensus Plan (Expected Deliverables)\n{final_plan_text[:10000]}",
        f"## Execution Agent Report (Cycle {cycle})\n{exec_report_text[:6000]}",
        f"## Ground-Truth Workspace Changes Since Execution Started\n{workspace_evidence_md}",
    ]
    if prior_review_notes:
        prior_block = "\n\n---\n\n".join(prior_review_notes[-2:])
        sections.append(
            f"## Prior Review Defects (Verify ALL Were Resolved)\n{prior_block[:4000]}"
        )
    if peer_pass_notes:
        peer_block = "\n\n".join(peer_pass_notes)
        sections.append(
            f"## Peer Reviewer Checks Already Completed This Cycle\n{peer_block[:3000]}"
        )
    sections.append(
        "\n".join(
            [
                f"## Your Audit Task (Cycle {cycle}/{max_cycles})",
                "Audit the ACTUAL implementation on disk against the Final Consensus Plan:",
                "1. **Đầy đủ phạm vi Plan**: Were all agreed requirements & steps genuinely implemented (no missing steps, no stubs)?",
                "2. **Đúng kỹ thuật & An toàn**: Inspect key changed files directly. Check for bugs, edge cases, regressions, broken contracts, syntax errors, or storage/security policy violations.",
                "3. **Kiểm chứng thực tế**: Verify from the execution report and code changes that tests/checks actually passed and match the implementation (do NOT execute shell test commands in read-only review).",
                "4. **Công tâm & Thực tế**: Ignore unrelated pre-existing uncommitted files and minor style preferences. Return `NEEDS_FIX` ONLY for real defects, missing plan items, failing/missing verification, or genuine risks.",
                "",
                "Output audience: **internal verification brief** (collapsed from the user by default). Be concise: `<= 90 words` (short checklist) if `PASS`; numbered defects with exact `path:line` & required fix only if `NEEDS_FIX`.",
                "End your message on the FINAL line with EXACTLY ONE review verdict tag:",
                "- `[REVIEW_VERDICT: PASS]` — Implementation is **100% OK** (complete, correct, verified, ready to report to the user).",
                "- `[REVIEW_VERDICT: NEEDS_FIX]` — Concrete defect(s) or gap(s) remain; provide a numbered list with exact file paths and required fixes so the Execution Agent can immediately fix them.",
            ]
        )
    )
    return "\n\n".join(sections)


def _build_exec_report_markdown(
    *,
    verified_ok: bool,
    outcome_code: str,
    cycles_used: int,
    max_cycles: int,
    executor: dict[str, Any],
    reviewers: list[dict[str, Any]],
    last_exec_res: dict[str, Any] | None,
    last_review_results: list[dict[str, Any]],
    workspace_changes: dict[str, Any],
    error_detail: str = "",
    permission_mode: str = "auto",
) -> str:
    exec_tag = _participant_tag(executor)
    changed_files: list[str] = list(workspace_changes.get("changed_files") or [])
    new_commits: list[str] = list(workspace_changes.get("new_commits") or [])

    if verified_ok:
        header = "## ✅ Nhóm phản biện đã duyệt"
        status_line = (
            f"Kế hoạch được **{exec_tag}** thực thi ({permission_mode.upper()}) "
            f"và được nhóm phản biện đánh giá **PASS** sau **{cycles_used}/{max_cycles}** vòng."
        )
    elif outcome_code == "execution_failed":
        header = "## ⚠️ Báo cáo thực thi — Execution Agent gặp lỗi"
        status_line = (
            f"**{exec_tag}** gặp lỗi trong vòng thực thi **{cycles_used}/{max_cycles}**"
            + (f": `{error_detail}`" if error_detail else ".")
        )
    elif outcome_code == "review_failed":
        header = "## ⚠️ Báo cáo thực thi — Phản biện gặp lỗi kiểm chứng"
        status_line = (
            f"Thực thi đã chạy tới vòng **{cycles_used}/{max_cycles}**, nhưng agent phản biện gặp lỗi CLI "
            "nên **chưa thể xác nhận 100% OK**."
        )
    else:
        header = f"## ⚠️ Báo cáo thực thi — Chưa đạt 100% sau {cycles_used}/{max_cycles} vòng"
        status_line = (
            f"**{exec_tag}** đã thực thi và sửa qua tối đa **{cycles_used}/{max_cycles}** vòng, "
            "nhưng phản biện vẫn còn yêu cầu chỉnh sửa. Xem chi tiết bên dưới để tiếp tục xử lý."
        )

    lines: list[str] = [header, "", status_line, ""]

    # Summary table
    lines.append("| Hạng mục | Chi tiết |")
    lines.append("|---|---|")
    lines.append(f"| **Trạng thái nghiệm thu** | {'✅ Nhóm phản biện đánh giá PASS' if verified_ok else '⚠️ Chưa đạt 100%'} |")
    lines.append(f"| **Agent thực thi ({permission_mode.upper()})** | {exec_tag} |")
    lines.append(f"| **Số vòng thực thi / kiểm tra** | {cycles_used} / {max_cycles} |")
    if last_review_results:
        rev_badges = ", ".join(
            f"{r['participant']['name']}: "
            + ("✅ PASS" if r.get("verdict") == REVIEW_VERDICT_PASS else ("❌ Lỗi" if not r.get("ok") else "↺ NEEDS_FIX"))
            for r in last_review_results
        )
        lines.append(f"| **Kết quả phản biện** | {rev_badges} |")
    elif reviewers:
        lines.append(f"| **Đội phản biện** | {', '.join(r['name'] for r in reviewers)} |")
    lines.append(f"| **File thay đổi ghi nhận** | {len(changed_files)} file" + (f" · {len(new_commits)} commit mới" if new_commits else "") + " |")
    lines.append("")

    if changed_files:
        lines.append("### 📁 Các file đã thay đổi trong phiên thực thi")
        for fp in changed_files[:25]:
            lines.append(f"- `{fp}`")
        if len(changed_files) > 25:
            lines.append(f"- *(... và {len(changed_files) - 25} file khác)*")
        lines.append("")

    if last_review_results:
        lines.append("### 🔍 Tóm tắt từ Phản biện")
        for r in last_review_results:
            rname = r["participant"]["name"]
            rmodel = normalize_model_name(r["participant"].get("model")) or r["participant"]["adapter_id"]
            rv = r.get("verdict") or ("ERROR" if not r.get("ok") else "")
            excerpt = str(r.get("content") or "").strip()
            if len(excerpt) > 1200:
                excerpt = excerpt[:1200].rstrip() + "\n... *(xem đầy đủ ở thẻ phản biện phía trên)*"
            lines.append(f"**{rname}** (`{rmodel}` · `{rv}`):\n\n{excerpt}")
            lines.append("")

    if not verified_ok and last_exec_res and not last_exec_res.get("ok") and last_exec_res.get("content"):
        lines.append("### 🛠️ Chi tiết lỗi từ Execution Agent")
        lines.append(str(last_exec_res["content"])[:1200])
        lines.append("")

    return "\n".join(lines).strip()


def _default_stub_response(turn_ctx: dict[str, Any]) -> dict[str, Any]:
    p = turn_ctx["participant"]
    phase = turn_ctx["phase"]
    rnd = turn_ctx["round"]
    turn_idx = turn_ctx.get("turn_index", 0)
    slug = (turn_ctx.get("project") or {}).get("slug") or "project"
    norm_model = normalize_model_name(p.get("model"))
    model_lbl = norm_model or "cli-default"
    if phase == "opening":
        return {
            "ok": True,
            "reply": (
                f"### Đề xuất mở đầu từ {p['name']} (`{p['adapter_id']}` · `{model_lbl}`)\n\n"
                f"- **Nhu cầu người dùng**: Đáp ứng mục tiêu trên `{slug}` đơn giản, rõ ràng.\n"
                f"- **Logic kỹ thuật**: Tách rõ contract dữ liệu, triển khai theo vertical slice và giữ tương thích ngược.\n\n"
                f"[VERDICT: REVISE]"
            ),
            "model": norm_model,
        }
    if phase == "debate":
        # Stub converges cleanly: turn 1 critiques, subsequent turns agree
        if rnd == 1 and turn_idx == 1:
            return {
                "ok": True,
                "reply": (
                    f"### Phản biện từ {p['name']} (`{p['adapter_id']}` · `{model_lbl}`)\n\n"
                    f"- Đã đọc đề xuất của đồng đội. Cần bổ sung kiểm soát lỗi khi 1 agent fail và lưu metadata rõ ràng.\n\n"
                    f"[VERDICT: REVISE]"
                ),
                "model": norm_model,
            }
        return {
            "ok": True,
            "reply": (
                f"### Phản hồi từ {p['name']} (`{p['adapter_id']}` · `{model_lbl}`)\n\n"
                f"- Phương án sau chỉnh sửa đã đáp ứng đủ cả nhu cầu người dùng lẫn logic kỹ thuật. Tôi đồng thuận chốt plan.\n\n"
                f"[VERDICT: AGREE]"
            ),
            "model": norm_model,
        }
    if phase == "clarification":
        return {
            "ok": True,
            "reply": (
                f"## Cần làm rõ nhu cầu của bạn trước khi chốt Plan\n\n"
                f"1. **Điểm đã thống nhất**: Kiến trúc lõi trên `{slug}`.\n"
                f"2. **Phương án cân bằng về logic**: Phương án A (tối giản) vs Phương án B (mở rộng).\n"
                f"3. **Câu hỏi**: Bạn ưu tiên triển khai nhanh gọn hay tối ưu mở rộng dài hạn?"
            ),
            "model": norm_model,
        }
    return {
        "ok": True,
        "reply": (
            f"## 1. Tóm tắt phương án chốt\n"
            f"Nhóm đã đạt đồng thuận và được tổng hợp bởi **{p['name']}** (`{p['adapter_id']}` · `{model_lbl}`) cho `{slug}`.\n\n"
            f"## 2. Tổng hợp phản biện & Quyết định chốt\n"
            f"| Vấn đề tranh luận | Quyết định chốt |\n|---|---|\n"
            f"| Xử lý lỗi & Tương thích ngược | Bổ sung fallback an toàn và giữ nguyên contract cũ |\n\n"
            f"## 3. Kế hoạch triển khai chi tiết\n"
            f"1. Cập nhật schema & contract.\n2. Triển khai service & API.\n3. Cập nhật UI & chạy test.\n\n"
            f"## 4. Checklist kiểm chứng\n"
            f"- Toàn bộ unit test pass 100%"
        ),
        "model": norm_model,
    }


def _apply_planning_vote(
    agreed: set[str], needs_input: set[str], pid: str, verdict: str, *, opening: bool,
) -> tuple[set[str], set[str], bool]:
    """Return the new votes and whether this turn revised a prior proposal."""
    if verdict == VERDICT_NEED_USER_INPUT:
        return (set() if opening else agreed - {pid}), needs_input | {pid}, False
    if not opening and verdict == VERDICT_AGREE:
        return agreed | {pid}, needs_input - {pid}, False
    # The author backs the new proposal. All peers must evaluate it again.
    return {pid}, needs_input - {pid}, not opening


def _debate_outcome(
    surviving: set[str], spoken: set[str], agreed: set[str], needs_input: set[str],
) -> str | None:
    if not surviving or not surviving.issubset(spoken):
        return None
    if len(surviving) < 2:
        return "solo_fallback"
    if surviving.issubset(agreed):
        return "consensus"
    if surviving.issubset(needs_input) or (len(needs_input) >= 2 and len(needs_input) * 2 >= len(surviving)):
        return "need_user_input"
    return None


def _turn_stage(status: str, verdict: str, phase: str) -> str:
    if status == "cancelled":
        return "Đã dừng"
    if status == "error":
        return "Lỗi CLI"
    return {
        VERDICT_AGREE: "Đồng thuận",
        VERDICT_NEED_USER_INPUT: "Cần hỏi người dùng",
        VERDICT_REVISE: "Đã đề xuất / phản biện",
        "PROPOSAL": "Đã đề xuất / phản biện",
        REVIEW_VERDICT_PASS: "PASS",
        REVIEW_VERDICT_NEEDS_FIX: "Yêu cầu sửa thêm",
    }.get(verdict, "Đã thực thi" if phase == "execution" else "Hoàn tất")


def _participant_info(participant: dict[str, Any], *, with_role: bool = False) -> dict[str, Any]:
    keys = ("id", "name", "role", "adapter_id", "model") if with_role else ("id", "name", "adapter_id", "model")
    return {key: participant[key] for key in keys}


def _safe_load_adapter_catalog() -> list[dict[str, Any]]:
    """Load cached adapter model catalog (no network/CLI refresh) for auto-roster diversity."""
    try:
        import cli_adapters as _ca  # type: ignore
        res = _ca.list_adapters(refresh_models=False, include_runs=False)
        if isinstance(res, dict) and isinstance(res.get("adapters"), list):
            return res["adapters"]
    except Exception:
        pass
    return []


def run_planning_discussion(
    *,
    chat_service: Any,
    conversation_id: str,
    content: str,
    planning_config: dict[str, Any] | None = None,
    feature_id: str | None = None,
    token_budget: int = 6000,
    agent_responder: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
    execution_responder: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
    cancel_event: threading.Event | None = None,
    on_event: Callable[[dict[str, Any]], None] | None = None,
    governor: Any = None,
    deadline_mono: float | None = None,
    adapter_catalog: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Execute a debate-until-consensus Planning Group Chat turn (or execute an already-approved plan)."""
    detail = chat_service.get_conversation_detail(conversation_id)
    if not detail:
        raise ValueError(f"Conversation not found: {conversation_id}")
    conv = detail["conversation"]
    if conv["status"] != "active":
        raise ValueError(f"Conversation {conversation_id} is archived")

    proj = chat_service.db.get_project_by_id(conv["project_id"])
    if not proj:
        raise ValueError(f"Project not found: {conv['project_id']}")

    policy = chat_service.gov.get_or_create_project_policy(proj["project_id"])
    verified = chat_service.db.list_adapter_capabilities()

    effective_raw_cfg = planning_turn_config(planning_config, conv.get("planning_config"))
    needs_auto_roster = not (isinstance(effective_raw_cfg, dict) and effective_raw_cfg.get("participants"))
    cooled_a, cooled_p = _read_active_cooldowns(chat_service.db) if needs_auto_roster else (set(), set())
    eff_catalog = adapter_catalog if adapter_catalog is not None else (_safe_load_adapter_catalog() if needs_auto_roster else None)
    config = normalize_planning_config(
        effective_raw_cfg,
        verified_adapters=verified,
        allowed_adapters=policy.get("allowed_adapters") or None,
        adapter_catalog=eff_catalog,
        cooldown_adapters=cooled_a,
        cooldown_pairs=cooled_p,
        user_goal=content,
    )
    execute_plan_message_id = str(config.pop("execute_plan_message_id", "") or "").strip()
    is_execute_only = bool(execute_plan_message_id)
    approved_plan_msg: dict[str, Any] | None = None
    if is_execute_only:
        for m in reversed(detail.get("messages") or []):
            if str(m.get("id") or "") == execute_plan_message_id:
                if executable_plan(m):
                    approved_plan_msg = m
                break
        if approved_plan_msg is None or not str(approved_plan_msg.get("content") or "").strip():
            raise ValueError("Không tìm thấy kế hoạch đã chốt để triển khai trong cuộc hội thoại này.")

    participants: list[dict[str, Any]] = config["participants"]
    max_rounds: int = int(config["max_rounds"])
    eff_feature_id = feature_id if feature_id is not None else conv.get("feature_id")
    resume_supported_adapters = {
        str(a["adapter_id"]) for a in verified
        if int(1 if a.get("supports_native_resume") is None else a.get("supports_native_resume")) != 0
    }

    approved_md = (approved_plan_msg.get("metadata") if isinstance(approved_plan_msg, dict) and isinstance(approved_plan_msg.get("metadata"), dict) else {})
    turn_id = (
        str(approved_md.get("planning_turn_id") or "").strip() or new_id("plan")
        if is_execute_only
        else new_id("plan")
    )
    lead = next((p for p in participants if p.get("is_lead")), participants[0])

    # Persist roster config without forcing standard conversations into a separate `planning` chat type
    # (Codex-style mixed Plan turns stay inside normal conversations; legacy/playbook planning threads keep their mode).
    persist_cfg = sanitize_planning_config_models(config)
    chat_service.update_conversation_planning_config(
        conversation_id,
        session_mode=None,
        planning_config=persist_cfg,
    )

    auto_exec_enabled = True if is_execute_only else bool(config.get("auto_execute", False))
    executor_cfg: dict[str, Any] = dict(config.get("executor") or {})
    human_msg: dict[str, Any] | None = None
    posted_messages: list[dict[str, Any]] = []

    if is_execute_only:
        all_messages = detail.get("messages") or []
        compiled = chat_service.compiler.compile_context(
            project_dir=proj["canonical_path"],
            project_slug=proj["slug"],
            feature_id=eff_feature_id,
            execution_profile="build",
            conversation_history=all_messages,
            resource_surface="planning",
            resource_query=content,
            token_budget=min(token_budget, 3000),
            custom_instructions=content,
        )
        prompt_ctx = str(compiled.get("prompt_context") or "").strip()
    else:
        # Auto-title new conversations with default placeholder title
        cur_title = str(conv.get("title") or "").strip()
        if (
            not cur_title
            or cur_title in ("Project Agent Chat", "New Conversation", "Planning Group Chat")
            or cur_title.startswith("Engineering Thread")
        ):
            first_line = " ".join((content or "").strip().splitlines()[:1]).strip()
            if first_line:
                chat_service.rename_conversation(conversation_id, redact_secrets(first_line)[:68])

        # Persist human message first
        human_msg = chat_service.append_message(
            conversation_id=conversation_id,
            sender="human",
            content=content,
            adapter_id=lead["adapter_id"],
            model=lead["model"],
            metadata={
                "mode": "planning",
                "planning_turn_id": turn_id,
            },
        )

        # Compile shared project + conversation history ONCE (read-only, strictly budgeted)
        updated_detail = chat_service.get_conversation_detail(conversation_id)
        all_messages = updated_detail["messages"] if updated_detail else [human_msg]
        compiled = chat_service.compiler.compile_context(
            project_dir=proj["canonical_path"],
            project_slug=proj["slug"],
            feature_id=eff_feature_id,
            execution_profile="investigate",
            conversation_history=all_messages,
            resource_surface="planning",
            resource_query=content,
            token_budget=token_budget,
            custom_instructions=content,
        )
        prompt_ctx = str(compiled.get("prompt_context") or "").strip()

        # Post compact group header system message into thread
        roster_summary = " · ".join(_participant_tag(p) for p in participants)
        mode_lbl = "song song V1" if config.get("execution_mode") == "parallel_opening" else "tuần tự"
        team_lbl = "Tự ghép" if config.get("team_mode") == "auto" else "Nhóm Planning"
        start_msg = chat_service.append_message(
            conversation_id=conversation_id,
            sender="system",
            content=(
                f"{team_lbl} ({len(participants)} agents · {mode_lbl}"
                + (
                    f" → tự thực thi bằng {executor_cfg.get('name') or executor_cfg.get('adapter_id')}"
                    if auto_exec_enabled
                    else ""
                )
                + f"): {roster_summary}"
            ),
            adapter_id=lead["adapter_id"],
            metadata={
                "kind": "planning_start",
                "mode": "planning",
                "team_mode": config.get("team_mode", "custom"),
                "execution_mode": config.get("execution_mode", "sequential"),
                "stop_policy": "consensus",
                "planning_turn_id": turn_id,
                "participants": participants,
                "distinct_model_count": config["distinct_model_count"],
                "auto_execute": auto_exec_enabled,
                "executor": executor_cfg,
                "max_review_cycles": int(config.get("max_review_cycles") or DEFAULT_MAX_REVIEW_CYCLES),
            },
        )
        posted_messages.append(start_msg)

    state_lock = threading.Lock()
    live_roster: list[dict[str, Any]] = list(participants)
    agent_states: dict[str, dict[str, Any]] = {
        p["id"]: {
            "id": p["id"],
            "name": p["name"],
            "role": p["role"],
            "adapter_id": p["adapter_id"],
            "model": p["model"],
            "is_lead": bool(p.get("is_lead")),
            "is_executor": bool(auto_exec_enabled and executor_cfg.get("participant_id") == p["id"]),
            "status": "queued",
            "verdict": "",
            "stage": "Chờ lượt",
            "duration_ms": 0,
        }
        for p in participants
    }
    recorded_adapters: set[str] = set()

    def _emit(event_type: str, extra: dict[str, Any] | None = None) -> None:
        if on_event is None:
            return
        with state_lock:
            status_snapshot = [dict(agent_states[p["id"]]) for p in live_roster if p["id"] in agent_states]
            posted_cnt = len(posted_messages)
        payload = {
            "event": event_type,
            "planning_turn_id": turn_id,
            "participants_status": status_snapshot,
            "messages_posted": posted_cnt,
            **(extra or {}),
        }
        try:
            on_event(payload)
        except Exception:
            pass

    def _is_cancelled() -> bool:
        return bool(cancel_event is not None and cancel_event.is_set())

    def _record_adapter_usage(adapter_id: str) -> None:
        with state_lock:
            if adapter_id in recorded_adapters:
                return
            recorded_adapters.add(adapter_id)
        try:
            ins = getattr(chat_service, "_insert_adapter_session_if_absent", None)
            if callable(ins):
                ins(conversation_id=conversation_id, adapter_id=adapter_id, native_session_id="", context_digest=compiled["context_digest"])
            else:
                get_s = getattr(chat_service, "_get_adapter_session", None)
                if not (callable(get_s) and get_s(conversation_id=conversation_id, adapter_id=adapter_id)):
                    chat_service._upsert_adapter_session(
                        conversation_id=conversation_id, adapter_id=adapter_id, native_session_id="", context_digest=compiled["context_digest"],
                    )
        except Exception:
            pass

    participant_sessions: dict[str, str] = {}
    executor_session_id = ""
    participant_seen_indices: dict[str, set[int]] = {}
    headless_perm_retry_used: set[str] = set()

    def _invoke_one(
        participant: dict[str, Any],
        *,
        phase: str,
        round_num: int,
        turn_index: int,
        prompt_text: str,
        parse_verdict: bool = True,
        verdict_mode: str = "planning",
        is_opening_turn: bool = False,
        is_final_plan: bool = False,
        needs_user_input: bool = False,
        resume_session_id: str = "",
        readonly: bool = True,
        turn_execution_mode: str = "review",
        total_rounds_hint: int | None = None,
        extra_metadata: dict[str, Any] | None = None,
        responder_override: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
        store_session_kind: str = "participant",
        fresh_prompt_builder: Callable[[], str] | None = None,
    ) -> dict[str, Any]:
        nonlocal executor_session_id
        pid = participant["id"]
        aid = str(participant["adapter_id"])
        raw_resume_sid = str(resume_session_id or "").strip()
        can_native_resume = aid in resume_supported_adapters
        resume_session_id = (
            raw_resume_sid if (can_native_resume and is_real_cli_session_id(raw_resume_sid)) else ""
        )
        if raw_resume_sid and not resume_session_id:
            if store_session_kind == "participant":
                with state_lock:
                    if participant_sessions.get(pid) == raw_resume_sid:
                        participant_sessions.pop(pid, None)
            elif store_session_kind == "executor":
                with state_lock:
                    if executor_session_id == raw_resume_sid:
                        executor_session_id = ""
            if fresh_prompt_builder is not None:
                prompt_text = fresh_prompt_builder()
        configured_model = normalize_model_name(participant.get("model"), max_len=120)
        eff_total_rounds = total_rounds_hint if total_rounds_hint is not None else max_rounds
        phase_label = (
            "đề xuất mở đầu" if phase == "opening"
            else "đọc thảo luận & phản biện" if phase == "debate"
            else "tổng hợp câu hỏi làm rõ nhu cầu" if phase == "clarification"
            else f"thực thi kế hoạch ({turn_execution_mode.upper()})" if phase == "execution"
            else "phản biện & kiểm chứng kết quả" if phase == "exec_review"
            else "chốt kế hoạch đồng thuận"
        )
        if _is_cancelled():
            with state_lock:
                if pid in agent_states:
                    agent_states[pid]["status"] = "cancelled"
                    agent_states[pid]["stage"] = "Đã dừng"
            return {
                "participant": participant,
                "phase": phase,
                "round": round_num,
                "ok": False,
                "cancelled": True,
                "verdict": "",
                "content": "",
                "message": None,
            }

        with state_lock:
            if pid in agent_states:
                agent_states[pid]["status"] = "running"
                agent_states[pid]["stage"] = f"Đang {phase_label}..."
        event_fields = {"phase": phase, "round": round_num, "total_rounds": eff_total_rounds, "participant_id": pid}
        _emit(
            "agent_start",
            {
                **event_fields,
                "stage": f"Vòng {round_num} · {participant['name']} đang {phase_label}...",
            },
        )

        started_mono = time.monotonic()
        streamed_partial_output = False

        def _agent_progress(prog: dict[str, Any]) -> None:
            nonlocal streamed_partial_output
            if isinstance(prog, dict) and (
                prog.get("partial")
                or prog.get("partial_reply")
                or prog.get("delta")
                or prog.get("chunk")
                or prog.get("output_chunk")
            ):
                streamed_partial_output = True
            st_txt = str(prog.get("stage") or "").strip()
            te = prog.get("tool_event") if isinstance(prog.get("tool_event"), dict) else None
            if not st_txt and te is not None:
                st_txt = str(te.get("label") or "").strip()
            if not st_txt and te is None:
                return
            should_emit = False
            with state_lock:
                if pid in agent_states and agent_states[pid]["status"] == "running":
                    if st_txt:
                        agent_states[pid]["stage"] = st_txt[:100]
                    should_emit = True
            if should_emit:
                ev_extra: dict[str, Any] = {
                    **event_fields,
                    "step": bool(prog.get("step")),
                    "stage": (
                        f"Vòng {round_num} · {participant['name']}: {st_txt[:100]}"
                        if st_txt
                        else f"Vòng {round_num} · {participant['name']} đang {phase_label}..."
                    ),
                }
                if te is not None:
                    ev_extra["tool_event"] = dict(te)
                _emit("agent_progress", ev_extra)

        session_slot = (
            f"exec:{pid}"
            if not readonly
            else (f"review:{pid}" if phase == "exec_review" else pid)
        )
        turn_ctx = {
            "conversation_id": conversation_id,
            "planning_turn_id": turn_id,
            "project": proj,
            "feature_id": eff_feature_id,
            "participant": participant,
            "adapter_id": participant["adapter_id"],
            "model": configured_model,
            "phase": phase,
            "round": round_num,
            "turn_index": turn_index,
            "prompt": prompt_text,
            "session_id": resume_session_id,
            "session_slot": session_slot,
            "readonly": bool(readonly),
            "execution_mode": turn_execution_mode,
            "compiled_context": compiled,
            "cancel_event": cancel_event,
            "on_progress": _agent_progress,
        }

        if deadline_mono is not None:
            turn_ctx["deadline_mono"] = deadline_mono

        chosen_responder = responder_override if responder_override is not None else agent_responder
        try:
            resp = chosen_responder(turn_ctx) if chosen_responder is not None else _default_stub_response(turn_ctx)
        except Exception as exc:
            resp = {
                "ok": False, "error": str(exc), "model": configured_model,
                "reply": f"**⚠️ Lỗi từ {participant['name']} (`{participant['adapter_id']}`)**: `{exc}`",
            }

        is_readonly_participant_turn = (
            bool(readonly)
            and store_session_kind == "participant"
            and turn_execution_mode == "review"
            and phase in _READONLY_RECOVERABLE_PHASES
        )
        used_real_resume_sid = is_real_cli_session_id(resume_session_id)
        is_stale_resume_err = (
            used_real_resume_sid
            and is_session_resume_not_found_failure(resp, streamed_partial=streamed_partial_output)
        )
        recovery_attempted = False
        if (
            is_stale_resume_err
            and is_readonly_participant_turn
            and chosen_responder is not None
            and not responder_has_builtin_session_retry(chosen_responder)
            and not _is_cancelled()
        ):
            has_budget, rem_budget = has_time_budget_for_retry(resp, deadline_mono=deadline_mono)
            if has_budget:
                with state_lock:
                    if participant_sessions.get(pid) == resume_session_id:
                        participant_sessions.pop(pid, None)
                if not _is_cancelled():
                    recovery_attempted = True
                    fresh_prompt = fresh_prompt_builder() if fresh_prompt_builder is not None else prompt_text
                    retry_turn_ctx = {
                        **turn_ctx,
                        "prompt": fresh_prompt,
                        "session_id": "",
                        "session_recovery_attempt": 1,
                    }
                    if rem_budget is not None:
                        retry_turn_ctx["remaining_budget_seconds"] = rem_budget
                    try:
                        resp = chosen_responder(retry_turn_ctx)
                    except Exception as exc:
                        resp = {
                            "ok": False, "error": str(exc), "model": configured_model,
                            "reply": f"**⚠️ Lỗi từ {participant['name']} (`{participant['adapter_id']}`)**: `{exc}`",
                        }
        elif is_stale_resume_err and store_session_kind == "participant":
            with state_lock:
                if participant_sessions.get(pid) == resume_session_id:
                    participant_sessions.pop(pid, None)

        is_readonly_headless_retry_eligible = (
            bool(readonly)
            and store_session_kind == "participant"
            and turn_execution_mode == "review"
            and phase in _HEADLESS_PERM_RETRY_PHASES
        )
        headless_perm_retried = False
        if (
            not recovery_attempted
            and is_readonly_headless_retry_eligible
            and chosen_responder is not None
            and not _is_cancelled()
            and is_headless_permission_denied_failure(resp, streamed_partial=streamed_partial_output)
        ):
            perm_count_fn = getattr(chat_service, "_permission_retry_count", None)
            prior_perm_retries = int(perm_count_fn(conversation_id) or 0) if callable(perm_count_fn) else 0
            with state_lock:
                already_used_in_turn = pid in headless_perm_retry_used
            has_budget, rem_budget = has_time_budget_for_retry(resp, deadline_mono=deadline_mono)
            if prior_perm_retries == 0 and not already_used_in_turn and has_budget:
                with state_lock:
                    headless_perm_retry_used.add(pid)
                    if resume_session_id and participant_sessions.get(pid) == resume_session_id:
                        participant_sessions.pop(pid, None)
                if not _is_cancelled():
                    recovery_attempted = True
                    headless_perm_retried = True
                    base_fallback_prompt = fresh_prompt_builder() if fresh_prompt_builder is not None else prompt_text
                    context_only_prompt = build_context_only_fallback_prompt(
                        base_fallback_prompt,
                        _extract_denied_permissions_list(resp),
                    )
                    retry_turn_ctx = {
                        **turn_ctx,
                        "prompt": context_only_prompt,
                        "session_id": "",
                        "context_only_retry": True,
                        "permission_retry_count": 1,
                    }
                    if rem_budget is not None:
                        retry_turn_ctx["remaining_budget_seconds"] = rem_budget
                    try:
                        resp = chosen_responder(retry_turn_ctx)
                    except Exception as exc:
                        resp = {
                            "ok": False, "error": str(exc), "model": configured_model,
                            "reply": f"**⚠️ Lỗi từ {participant['name']} (`{participant['adapter_id']}`)**: `{exc}`",
                        }

        duration_ms = max(0, int((time.monotonic() - started_mono) * 1000))
        was_cancelled = bool(resp.get("cancelled")) or _is_cancelled()
        is_ok = bool(resp.get("ok", True)) and not was_cancelled and not resp.get("interrupted")
        if phase in ("execution", "synthesis") and not str(resp.get("reply") or "").strip():
            is_ok = False
        if isinstance(resp.get("metadata"), dict) and resp["metadata"].get("status") == "error":
            is_ok = False
        used_model = resolve_effective_model(resp.get("model"), configured_model, max_len=120)
        returned_sid = str(resp.get("session_id") or "").strip()
        resp_meta = resp.get("metadata") if isinstance(resp.get("metadata"), dict) else {}
        if (
            is_ok
            and not resp_meta.get("failover_from")
            and can_native_resume
            and is_real_cli_session_id(returned_sid)
        ):
            with state_lock:
                if store_session_kind == "executor":
                    executor_session_id = returned_sid
                elif store_session_kind == "participant":
                    if (not recovery_attempted) or (pid not in participant_sessions):
                        participant_sessions[pid] = returned_sid
        raw_reply = str(resp.get("reply") or "").strip()

        verdict = ""
        clean_reply = raw_reply
        if is_ok and parse_verdict:
            if verdict_mode == "review":
                verdict, clean_reply = parse_review_verdict(
                    raw_reply,
                    explicit_verdict=resp.get("verdict"),
                )
            else:
                verdict, clean_reply = parse_agent_verdict(
                    raw_reply,
                    explicit_verdict=resp.get("verdict"),
                    is_opening_turn=is_opening_turn,
                )

        if not clean_reply:
            clean_reply = (
                "⏹️ Đã dừng theo yêu cầu."
                if was_cancelled
                else f"({participant['name']} không trả về nội dung)"
            )

        status_str = "cancelled" if was_cancelled else ("ok" if is_ok else "error")

        msg: dict[str, Any] | None = None
        if not was_cancelled:
            _record_adapter_usage(participant["adapter_id"])
            msg_meta: dict[str, Any] = {
                "mode": "planning",
                "planning_turn_id": turn_id,
                "phase": phase,
                "round": round_num,
                "participant_id": pid,
                "agent_name": participant["name"],
                "agent_role": participant["role"],
                "is_lead": bool(participant.get("is_lead")),
                "verdict": verdict,
                "needs_user_input": bool(needs_user_input and is_ok),
                "duration_ms": duration_ms,
                "status": status_str,
                "error": str(resp.get("error") or "")[:300] if not is_ok else "",
            }
            if not readonly:
                msg_meta["execution_mode"] = turn_execution_mode
                msg_meta["is_exec_turn"] = True
            if isinstance(resp.get("metadata"), dict):
                msg_meta.update(resp["metadata"])
            if headless_perm_retried:
                msg_meta["permission_retry_count"] = max(1, int(msg_meta.get("permission_retry_count") or 0))
                if is_ok:
                    msg_meta["headless_permission_recovered"] = True
                elif not was_cancelled and not resp.get("timed_out"):
                    msg_meta.setdefault("error_family", "headless_permission_denied")
                    msg_meta.setdefault("error_kind", "permission_denied")
            elif not is_ok and is_headless_permission_denied_failure(resp, streamed_partial=False):
                msg_meta["error_family"] = "headless_permission_denied"
                msg_meta.setdefault("error_kind", "permission_denied")
            if extra_metadata:
                msg_meta.update(extra_metadata)
            if chosen_responder is None:
                msg_meta["dry_run"] = True
                clean_reply = "**Mô phỏng** · " + clean_reply
            msg_meta["is_final_plan"] = bool(is_final_plan and is_ok and chosen_responder is not None
                                              and not msg_meta.get("needs_user_input"))
            msg = chat_service.append_message(
                conversation_id=conversation_id,
                sender="agent",
                content=clean_reply,
                adapter_id=participant["adapter_id"],
                model=used_model,
                metadata=msg_meta,
            )
            with state_lock:
                posted_messages.append(msg)

        with state_lock:
            if pid in agent_states:
                agent_states[pid]["status"] = "done" if is_ok else status_str
                agent_states[pid]["verdict"] = verdict
                agent_states[pid]["duration_ms"] = duration_ms
                if used_model:
                    agent_states[pid]["model"] = used_model
                done_stage_label = _turn_stage(status_str, verdict, phase)
                agent_states[pid]["stage"] = done_stage_label
            else:
                done_stage_label = "Hoàn tất"

        _emit(
            "agent_done",
            {
                **event_fields,
                "status": status_str,
                "verdict": verdict,
                "duration_ms": duration_ms,
                "message_id": msg["id"] if msg else None,
                "stage": f"Vòng {round_num} · {participant['name']} hoàn tất ({done_stage_label})",
            },
        )
        return {
            "participant": {**participant, "model": used_model or configured_model},
            "phase": phase,
            "round": round_num,
            "ok": is_ok,
            "cancelled": was_cancelled,
            "verdict": verdict,
            "content": clean_reply,
            "duration_ms": duration_ms,
            "message": msg,
            "error": str(resp.get("error") or "") if not is_ok else "",
        }

    # ── Sequential Consensus Loop ──────────────────────────────────────────
    debate_entries: list[dict[str, Any]] = []
    failed_ids: set[str] = set()
    spoken_ids: set[str] = set()
    agreed_ids: set[str] = set()
    need_input_ids: set[str] = set()

    outcome = "max_rounds"  # "consensus" | "need_user_input" | "cancelled" | "failed" | "max_rounds"
    rounds_completed = 0
    global_turn_index = 0

    for rnd in ([] if is_execute_only else range(1, max_rounds + 1)):
        if _is_cancelled():
            outcome = "cancelled"
            break

        active_this_round = [p for p in participants if p["id"] not in failed_ids]
        if not active_this_round:
            outcome = "failed"
            break

        # If we're past Round 1 and fewer than 2 agents survived, no peer review is possible -> solo_fallback (NOT consensus!)
        if rnd > 1 and len(active_this_round) < 2:
            outcome = "solo_fallback"
            break

        round_had_revise = False
        _emit(
            "phase_start",
            {
                "phase": "opening" if rnd == 1 else "debate",
                "round": rnd,
                "total_rounds": max_rounds,
                "stage": (
                    f"Vòng 1 · Thảo luận ({len(active_this_round)} agents)..."
                    if rnd == 1
                    else f"Vòng {rnd} · Phản biện tiếp theo (tái dùng session)..."
                ),
            },
        )

        # Optional parallel fan-out for Round 1 when execution_mode == "parallel_opening",
        # strictly bounded by ResourceGovernor slots so 24GB RAM cap is never exceeded.
        if rnd == 1 and config.get("execution_mode") == "parallel_opening" and len(active_this_round) >= 2:
            from concurrent.futures import ThreadPoolExecutor
            from .contracts import ConcurrencyLimitError

            eff_governor = governor if governor is not None else getattr(chat_service, "governor", None)
            if eff_governor is not None:
                try:
                    free_extra, _ = eff_governor.available_slots(kind="planning_turn", persist=False)
                except TypeError:
                    free_extra, _ = eff_governor.available_slots(persist=False)
                except Exception:
                    free_extra = 0
                # Parent planning job already holds 1 slot; allow at most 1 + free_extra parallel turns.
                max_workers = max(1, min(len(active_this_round), 1 + int(free_extra)))
            else:
                max_workers = len(active_this_round)

            parent_slot_lock = threading.Lock()

            def _invoke_governed(idx_in_round: int, participant_obj: dict[str, Any]) -> dict[str, Any]:
                def _open() -> dict[str, Any]:
                    return _invoke_one(
                        participant_obj,
                        phase="opening",
                        round_num=1,
                        turn_index=global_turn_index + idx_in_round,
                        prompt_text=build_opening_prompt(
                            project_slug=proj["slug"],
                            feature_id=eff_feature_id,
                            participant=participant_obj,
                            all_participants=active_this_round,
                            compiled_prompt_context=prompt_ctx,
                            user_goal=content,
                            is_parallel=True,
                        ),
                        is_opening_turn=True,
                    )

                if eff_governor is None or max_workers <= 1:
                    with parent_slot_lock:
                        return _open()
                # First try claiming the parent's already-held slot without blocking,
                # otherwise acquire an extra ResourceGovernor slot (or fall back to waiting on parent slot).
                if parent_slot_lock.acquire(blocking=False):
                    try:
                        return _open()
                    finally:
                        parent_slot_lock.release()
                try:
                    extra_lease = eff_governor.try_acquire_slot(
                        "planning_turn",
                        f"{turn_id}_{participant_obj['id']}",
                        persist=False,
                    )
                except ConcurrencyLimitError:
                    extra_lease = None
                if extra_lease is not None:
                    try:
                        return _open()
                    finally:
                        eff_governor.release_slot(extra_lease["lease_id"])
                with parent_slot_lock:
                    return _open()

            with ThreadPoolExecutor(max_workers=max_workers) as pool:
                futs = [
                    (p, pool.submit(_invoke_governed, idx, p))
                    for idx, p in enumerate(active_this_round)
                ]
                global_turn_index += len(active_this_round)
                for p, fut in futs:
                    res = None if _is_cancelled() else fut.result()
                    if res is None or res["cancelled"] or _is_cancelled():
                        outcome = "cancelled"
                        for _, pending in futs:
                            pending.cancel()
                        break
                    if not res["ok"]:
                        failed_ids.add(p["id"])
                        continue
                    my_idx = len(debate_entries)
                    debate_entries.append(res)
                    # Record ONLY this participant's own opening entry as seen,
                    # so in Round 2 every participant receives ALL peers' Round 1 proposals!
                    participant_seen_indices[p["id"]] = {my_idx}
                    spoken_ids.add(p["id"])
                    if res["verdict"] == VERDICT_NEED_USER_INPUT:
                        need_input_ids.add(p["id"])
            rounds_completed = 1
            if outcome == "cancelled":
                break
            surviving_ids = {p["id"] for p in participants if p["id"] not in failed_ids}
            if not surviving_ids or not debate_entries:
                outcome = "failed"
                break
            # Parallel proposals are independent. They do not count as peer approvals.
            decision = _debate_outcome(surviving_ids, spoken_ids, agreed_ids, need_input_ids)
            if decision:
                outcome = decision
                break
            continue

        for p in active_this_round:
            if _is_cancelled():
                outcome = "cancelled"
                break

            pid = p["id"]
            with state_lock:
                existing_p_sid = participant_sessions.get(pid, "")
            is_opening = len(debate_entries) == 0
            fresh_builder: Callable[[], str] | None = None
            if is_opening:
                prompt_text = build_opening_prompt(
                    project_slug=proj["slug"],
                    feature_id=eff_feature_id,
                    participant=p,
                    all_participants=active_this_round,
                    compiled_prompt_context=prompt_ctx,
                    user_goal=content,
                )
                turn_phase, resume_sid_for_turn = "opening", ""
            else:
                fresh_builder = lambda _p=p, _active=list(active_this_round), _rnd=rnd, _entries=list(debate_entries): build_sequential_turn_prompt(
                    project_slug=proj["slug"],
                    feature_id=eff_feature_id,
                    participant=_p,
                    all_participants=_active,
                    round_num=_rnd,
                    max_rounds=max_rounds,
                    compiled_prompt_context=prompt_ctx,
                    user_goal=content,
                    prior_entries=_entries,
                )
                turn_phase = "debate"
                if existing_p_sid and pid in participant_seen_indices:
                    seen_set = participant_seen_indices[pid]
                    delta_transcript = _format_transcript(
                        [entry for idx, entry in enumerate(debate_entries) if idx not in seen_set], max_total_chars=5000,
                    )
                    prompt_text = "\n\n".join([
                        f"[Planning · Vòng {rnd}/{max_rounds} · {_participant_tag(p)} · Internal brief]",
                        f"## Ý kiến mới từ đồng đội\n{delta_transcript}",
                        _readonly_tool_instruction(p.get("adapter_id", "")),
                        "Đối chiếu bằng 2 nguyên tắc (Nhu cầu người dùng + Logic kỹ thuật), không đọc lại toàn bộ repo, không khen/nhắc lại điểm đã đồng ý. "
                        "Độ dài: <= 30 từ (1 dòng) nếu AGREE; <= 160 từ (chỉ nêu delta & `path:line`) nếu REVISE/NEED_USER_INPUT. "
                        "Dòng cuối ĐÚNG 1 tag: `[VERDICT: AGREE]`, `[VERDICT: REVISE]`, hoặc `[VERDICT: NEED_USER_INPUT]`.",
                    ])
                    resume_sid_for_turn = existing_p_sid
                else:
                    prompt_text, resume_sid_for_turn = fresh_builder(), ""

            res = _invoke_one(
                p,
                phase=turn_phase,
                round_num=rnd,
                turn_index=global_turn_index,
                prompt_text=prompt_text,
                parse_verdict=True,
                is_opening_turn=is_opening,
                resume_session_id=resume_sid_for_turn,
                fresh_prompt_builder=fresh_builder,
            )
            global_turn_index += 1

            if res["cancelled"] or _is_cancelled():
                outcome = "cancelled"
                break

            if not res["ok"]:
                failed_ids.add(p["id"])
                agreed_ids.discard(p["id"])
                need_input_ids.discard(p["id"])
                continue

            debate_entries.append(res)
            participant_seen_indices[pid] = set(range(len(debate_entries)))
            spoken_ids.add(p["id"])

            agreed_ids, need_input_ids, revised = _apply_planning_vote(
                agreed_ids, need_input_ids, pid, res["verdict"], opening=is_opening,
            )
            round_had_revise |= revised
            surviving_ids = {x["id"] for x in participants if x["id"] not in failed_ids}
            decision = _debate_outcome(surviving_ids, spoken_ids, agreed_ids, need_input_ids)
            if decision:
                outcome = decision
                break

        rounds_completed = rnd
        if outcome in ("consensus", "need_user_input", "cancelled", "failed", "solo_fallback"):
            break

        surviving_ids = {x["id"] for x in participants if x["id"] not in failed_ids}
        if not surviving_ids or not debate_entries:
            outcome = "failed"
            break

        # End-of-round check for NEED_USER_INPUT:
        # Once round >= 2 (meaning teammates have had a chance to refute with logic),
        # if any agent still holds NEED_USER_INPUT and nobody posted REVISE this round, pause & ask user.
        if rnd >= 2 and need_input_ids and not round_had_revise and surviving_ids.issubset(spoken_ids):
            outcome = "need_user_input"
            break

    def _result(outcome_code: str, *, ok: bool, **fields: Any) -> dict[str, Any]:
        return {
            "ok": ok,
            "route_mode": "planning",
            "outcome": outcome_code,
            "cancelled": outcome_code == "cancelled",
            "needs_user_input": outcome_code == "need_user_input",
            "rounds_completed": rounds_completed,
            "planning_turn_id": turn_id,
            "config": config,
            "human_message": human_msg,
            "messages": posted_messages,
            "final_plan_message": None,
            "context_tokens_est": compiled["context_tokens_est"],
            **fields,
        }

    def _stop_discussion(adapter_id: str, message: str, *, failed: bool = False, **fields: Any) -> dict[str, Any]:
        code = "failed" if failed else "cancelled"
        msg = chat_service.append_message(
            conversation_id=conversation_id, sender="system", content=message, adapter_id=adapter_id,
            metadata={"kind": f"planning_{code}", "mode": "planning", "planning_turn_id": turn_id},
        )
        with state_lock:
            posted_messages.append(msg)
        return _result(code, ok=not failed, **fields)

    if is_execute_only and approved_plan_msg is not None:
        outcome = "consensus"
        reached_consensus = True
        rounds_completed = int(approved_md.get("round") or 1)
        surviving_participants = list(participants)
        synthesizer = lead
        synth_res = {
            "ok": True,
            "content": str(approved_plan_msg.get("content") or ""),
            "participant": lead,
            "message": approved_plan_msg,
        }
    else:
        if outcome == "cancelled" or _is_cancelled():
            return _stop_discussion(lead["adapter_id"], "⏹️ Đã dừng phiên thảo luận Planning theo yêu cầu.")

        surviving_participants = [p for p in participants if p["id"] not in failed_ids]
        if not surviving_participants or not debate_entries:
            return _stop_discussion(
                lead["adapter_id"],
                "⚠️ Tất cả các agent đều gặp lỗi nên đã dừng phiên Planning. Hãy kiểm tra kết nối CLI tại mục AI CLI.",
                failed=True, error="All planning agents failed during discussion",
            )

        synthesizer = next(
            (p for p in surviving_participants if p["id"] == lead["id"]),
            surviving_participants[0],
        )

        # ── Outcome A: Pause & Clarify User Needs (Principle 1 Tie-Breaker) ───
        if outcome == "need_user_input":
            _emit(
                "phase_start",
                {
                    "phase": "clarification",
                    "round": rounds_completed,
                    "total_rounds": max_rounds,
                    "stage": f"Có phương án cân bằng về logic — {synthesizer['name']} đang tổng hợp câu hỏi làm rõ nhu cầu của bạn...",
                },
            )
            clar_fresh_builder = lambda: build_clarification_prompt(
                project_slug=proj["slug"],
                feature_id=eff_feature_id,
                lead=synthesizer,
                compiled_prompt_context=prompt_ctx,
                user_goal=content,
                all_entries=debate_entries,
            )
            synth_sid = participant_sessions.get(synthesizer["id"], "")
            if synth_sid and synthesizer["id"] in participant_seen_indices:
                seen_s = participant_seen_indices[synthesizer["id"]]
                unseen = [e for i, e in enumerate(debate_entries) if i not in seen_s]
                delta_part = f"\n\n## Ý kiến mới từ đồng đội\n{_format_transcript(unseen, max_total_chars=5000)}" if unseen else ""
                clar_prompt = (
                    f"[Planning · Tóm tắt câu hỏi làm rõ · {synthesizer['name']} (Lead)]{delta_part}\n\n"
                    f"{_readonly_tool_instruction(synthesizer.get('adapter_id', ''))}\n"
                    "Tổng hợp thật gọn bằng ngôn ngữ của user (không scan thêm repo): "
                    "1) **Đã thống nhất** · 2) **Phương án cân bằng** (A vs B) · 3) **Câu hỏi cần xác nhận** (1–3 câu + mặc định đề xuất). "
                    "Không gắn `[VERDICT: ...]`."
                )
            else:
                clar_prompt = clar_fresh_builder()
            clar_res = _invoke_one(
                synthesizer,
                phase="clarification",
                round_num=rounds_completed,
                turn_index=global_turn_index,
                prompt_text=clar_prompt,
                parse_verdict=False,
                needs_user_input=True,
                resume_session_id=synth_sid,
                fresh_prompt_builder=clar_fresh_builder,
            )
            if clar_res["cancelled"] or _is_cancelled():
                return _stop_discussion(synthesizer["adapter_id"], "⏹️ Đã dừng phiên Planning theo yêu cầu.")

            return _result(
                "need_user_input", ok=bool(clar_res["ok"]),
                adapter_id=clar_res["participant"]["adapter_id"],
                model=resolve_effective_model(clar_res["participant"].get("model"), synthesizer.get("model"), max_len=120),
                agent_message=clar_res["message"], clarification_message=clar_res["message"] if clar_res["ok"] else None,
                work_item=None, run=None,
            )

        # ── Outcome B: Final Consensus Plan Synthesis ──────────────────────────
        reached_consensus = outcome == "consensus"
        _emit(
            "phase_start",
            {
                "phase": "synthesis",
                "round": rounds_completed,
                "total_rounds": max_rounds,
                "stage": (
                    f"Nhóm đã đạt đồng thuận sau {rounds_completed} vòng! {synthesizer['name']} đang chốt kế hoạch cuối cùng..."
                    if reached_consensus
                    else f"Hoàn tất {rounds_completed} vòng thảo luận — {synthesizer['name']} đang tổng hợp kế hoạch tốt nhất..."
                ),
            },
        )
        synth_fresh_builder = lambda: build_synthesis_prompt(
            project_slug=proj["slug"],
            feature_id=eff_feature_id,
            lead=synthesizer,
            compiled_prompt_context=prompt_ctx,
            user_goal=content,
            all_entries=debate_entries,
            reached_consensus=reached_consensus,
        )
        synth_sid = participant_sessions.get(synthesizer["id"], "")
        if synth_sid and synthesizer["id"] in participant_seen_indices:
            seen_s = participant_seen_indices[synthesizer["id"]]
            unseen = [e for i, e in enumerate(debate_entries) if i not in seen_s]
            delta_part = f"\n\n## Ý kiến mới từ đồng đội\n{_format_transcript(unseen, max_total_chars=5500)}" if unseen else ""
            note = "Nhóm đã đồng thuận 100%." if reached_consensus else "Đã hết số vòng tối đa — nêu rõ trade-off còn lại."
            synth_prompt = (
                f"[Planning · Chốt Final Consensus Plan · {synthesizer['name']} (Lead)] {note}{delta_part}\n\n"
                f"{_readonly_tool_instruction(synthesizer.get('adapter_id', ''))}\n"
                "Đây là tin nhắn DUY NHẤT user thấy mặc định (các lượt thảo luận được thu gọn). "
                "Viết gọn, sắc nét, sẵn sàng triển khai (không scan thêm repo, không văn mẫu): "
                "1) **Tóm tắt phương án chốt** · 2) **Quyết định chốt** (bảng `Vấn đề | Quyết định & Lý do` cho các trade-off chính) · "
                "3) **Kế hoạch triển khai** (bước theo thứ tự, file path cụ thể, contract, edge case) · "
                "4) **Rủi ro & Checklist kiểm chứng**. Không gắn `[VERDICT: ...]`."
            )
        else:
            synth_prompt = synth_fresh_builder()
        synth_res = _invoke_one(
            synthesizer,
            phase="synthesis",
            round_num=rounds_completed,
            turn_index=global_turn_index,
            prompt_text=synth_prompt,
            parse_verdict=False,
            is_final_plan=True,
            resume_session_id=synth_sid,
            fresh_prompt_builder=synth_fresh_builder,
        )

        if synth_res["cancelled"] or _is_cancelled():
            return _stop_discussion(
                synthesizer["adapter_id"], "⏹️ Đã dừng phiên Planning trước khi hoàn tất tổng hợp kế hoạch.",
            )

        global_turn_index += 1

    def _plan_result(**fields: Any) -> dict[str, Any]:
        return _result(
            outcome, ok=bool(synth_res["ok"]), reached_consensus=reached_consensus,
            adapter_id=synth_res["participant"]["adapter_id"],
            model=resolve_effective_model(synth_res["participant"].get("model"), synthesizer.get("model"), max_len=120),
            agent_message=synth_res["message"], final_plan_message=synth_res["message"] if synth_res["ok"] else None,
            work_item=None, run=None, **fields,
        )

    if agent_responder is None:
        return _plan_result(dry_run=True, verified_ok=False, execution_cycles=0)
    if not auto_exec_enabled:
        return _plan_result()

    # ── Outcome C: Post-Consensus Auto-Execution (Full Permissions) + Critic Review Loop ──
    max_review_cycles = int(config.get("max_review_cycles") or DEFAULT_MAX_REVIEW_CYCLES)
    perm_mode = config["executor_permission_mode"]
    unanimous_100_consensus = bool(
        reached_consensus and not failed_ids and synth_res["ok"]
        and executable_plan(synth_res.get("message") or {})
    )

    if not unanimous_100_consensus:
        if not synth_res["ok"] or not executable_plan(synth_res.get("message") or {}):
            skip_reason = "Tổng hợp Final Consensus Plan gặp lỗi CLI — tạm dừng trước bước tự động thực thi."
        elif failed_ids:
            skip_reason = (
                f"Có {len(failed_ids)} agent gặp lỗi trong phiên Planning nên chưa đạt đồng thuận 100% "
                "toàn bộ thành viên — tạm dừng trước bước tự động thực thi để bạn kiểm tra."
            )
        else:
            skip_reason = (
                f"Nhóm chưa đạt đồng thuận 100% sau {rounds_completed} vòng thảo luận — "
                "tạm dừng trước bước tự động thực thi để bạn xác nhận."
            )
        skip_msg = chat_service.append_message(
            conversation_id=conversation_id,
            sender="system",
            content=f"⏸️ {skip_reason}",
            adapter_id=synthesizer["adapter_id"],
            metadata={
                "kind": "planning_exec_skipped",
                "mode": "planning",
                "planning_turn_id": turn_id,
                "reason": skip_reason,
                "outcome": outcome,
            },
        )
        with state_lock:
            posted_messages.append(skip_msg)
        _emit(
            "phase_start",
            {
                "phase": "synthesis",
                "round": rounds_completed,
                "total_rounds": max_rounds,
                "stage": skip_reason,
            },
        )
        return _plan_result(
            verified_ok=False, execution_cycles=0, exec_report_message=None,
            execution_summary={
                "ran": False,
                "verified_ok": False,
                "cycles": 0,
                "max_cycles": max_review_cycles,
                "executor": executor_cfg,
                "reviewers": [],
                "changed_files": [],
                "skipped_reason": skip_reason,
            },
        )

    # Resolve Execution Agent participant & independent Reviewers (Critic first)
    exec_pid = str(executor_cfg.get("participant_id") or "").strip()
    matched_exec_p = next((p for p in surviving_participants if p["id"] == exec_pid), None) if exec_pid else None
    if matched_exec_p is not None:
        exec_participant = {
            **matched_exec_p,
            "is_executor": True,
        }
    else:
        exec_participant = {
            "id": "executor",
            "name": str(executor_cfg.get("name") or "Executor"),
            "role": "executor",
            "persona": "Implementation and verification agent.",
            "adapter_id": str(executor_cfg.get("adapter_id") or synthesizer["adapter_id"]),
            "model": normalize_model_name(executor_cfg.get("model"), max_len=120),
            "is_lead": False,
            "is_executor": True,
        }
        with state_lock:
            live_roster.append(exec_participant)
            agent_states[exec_participant["id"]] = {
                "id": exec_participant["id"],
                "name": exec_participant["name"],
                "role": "executor",
                "adapter_id": exec_participant["adapter_id"],
                "model": exec_participant["model"],
                "is_lead": False,
                "is_executor": True,
                "status": "queued",
                "verdict": "",
                "stage": f"Chuẩn bị thực thi ({perm_mode.upper()})",
                "duration_ms": 0,
            }

    reviewers = _select_reviewers(surviving_participants, executor_cfg)
    ws_baseline = _capture_workspace_baseline(proj["canonical_path"])
    final_plan_text = str(synth_res.get("content") or "")

    exec_start_prefix = (
        f"⚡ Bắt đầu thực thi kế hoạch đã duyệt ({perm_mode.upper()})"
        if is_execute_only
        else f"⚡ Đạt đồng thuận 100% — Tự động chuyển sang thực thi ({perm_mode.upper()})"
    )
    exec_start_msg = chat_service.append_message(
        conversation_id=conversation_id,
        sender="system",
        content=(
            f"{exec_start_prefix} "
            f"bằng {_participant_tag(exec_participant)}, sau đó {', '.join(r['name'] for r in reviewers)} "
            f"phản biện kiểm tra lại (tối đa {max_review_cycles} vòng)."
        ),
        adapter_id=exec_participant["adapter_id"],
        model=exec_participant["model"],
        metadata={
            "kind": "planning_exec_start",
            "mode": "planning",
            "planning_turn_id": turn_id,
            "permission_mode": perm_mode,
            "executor": _participant_info(exec_participant, with_role=True),
            "reviewers": [_participant_info(r, with_role=True) for r in reviewers],
            "max_review_cycles": max_review_cycles,
        },
    )
    with state_lock:
        posted_messages.append(exec_start_msg)

    final_exec_outcome = "executed_needs_fix"
    verified_ok = False
    cycles_used = 0
    last_exec_res: dict[str, Any] | None = None
    last_review_results: list[dict[str, Any]] = []
    last_ws_changes: dict[str, Any] = _collect_workspace_changes(proj["canonical_path"], ws_baseline)
    prior_review_notes: list[str] = []
    last_feedback = ""
    exec_error_detail = ""
    was_exec_cancelled = False

    for cycle in range(1, max_review_cycles + 1):
        if _is_cancelled():
            was_exec_cancelled = True
            break

        cycles_used = cycle
        with state_lock:
            for st_pid, st_obj in agent_states.items():
                if st_pid == exec_participant["id"]:
                    st_obj["status"] = "queued"
                    st_obj["verdict"] = ""
                    st_obj["stage"] = f"Chuẩn bị thực thi Vòng {cycle}/{max_review_cycles}..."
                elif any(r["id"] == st_pid for r in reviewers):
                    st_obj["status"] = "queued"
                    st_obj["verdict"] = ""
                    st_obj["stage"] = "Chờ phản biện kiểm tra"

        _emit(
            "phase_start",
            {
                "phase": "execution",
                "round": cycle,
                "total_rounds": max_review_cycles,
                "executor": _participant_info(exec_participant),
                "stage": (
                    f"⚡ Vòng {cycle}/{max_review_cycles} · {exec_participant['name']} đang tự động thực thi ({perm_mode.upper()})..."
                    if cycle == 1
                    else f"⚡ Vòng sửa {cycle}/{max_review_cycles} · {exec_participant['name']} đang khắc phục theo phản biện..."
                ),
            },
        )

        if cycle == 1:
            exec_prompt = build_execution_prompt(
                project_slug=proj["slug"],
                feature_id=eff_feature_id,
                executor=exec_participant,
                compiled_prompt_context=prompt_ctx,
                user_goal=content,
                final_plan_text=final_plan_text,
                permission_mode=perm_mode,
            )
            exec_resume_sid = ""
        else:
            exec_resume_sid = executor_session_id
            exec_prompt = build_execution_fix_prompt(
                project_slug=proj["slug"],
                feature_id=eff_feature_id,
                executor=exec_participant,
                user_goal=content,
                final_plan_text=final_plan_text,
                review_feedback=last_feedback,
                cycle=cycle,
                max_cycles=max_review_cycles,
                has_warm_session=bool(exec_resume_sid),
                permission_mode=perm_mode,
                last_exec_summary=str((last_exec_res or {}).get("content") or ""),
            )

        exec_res = _invoke_one(
            exec_participant,
            phase="execution",
            round_num=cycle,
            turn_index=global_turn_index,
            prompt_text=exec_prompt,
            parse_verdict=False,
            resume_session_id=exec_resume_sid,
            readonly=False,
            turn_execution_mode=perm_mode,
            total_rounds_hint=max_review_cycles,
            responder_override=execution_responder,
            store_session_kind="executor",
            extra_metadata={
                "exec_cycle": cycle,
                "max_review_cycles": max_review_cycles,
                "permission_mode": perm_mode,
            },
        )
        global_turn_index += 1
        last_exec_res = exec_res

        if exec_res["cancelled"] or _is_cancelled():
            was_exec_cancelled = True
            break

        last_ws_changes = _collect_workspace_changes(proj["canonical_path"], ws_baseline)

        if not exec_res["ok"]:
            final_exec_outcome = "execution_failed"
            exec_error_detail = str(exec_res.get("error") or "Execution agent failed")
            verified_ok = False
            break

        # ── Independent Post-Execution Critic / Peer Review ────────────────
        _emit(
            "phase_start",
            {
                "phase": "exec_review",
                "round": cycle,
                "total_rounds": max_review_cycles,
                "stage": f"🔍 Vòng {cycle}/{max_review_cycles} · Phản biện đang kiểm tra kết quả thực thi...",
            },
        )
        cycle_review_results: list[dict[str, Any]] = []
        peer_pass_notes: list[str] = []
        cycle_needs_fix = False
        review_had_error = False
        cycle_feedback_parts: list[str] = []

        for rev in reviewers:
            if _is_cancelled():
                was_exec_cancelled = True
                break
            rev_prompt = build_exec_review_prompt(
                project_slug=proj["slug"],
                feature_id=eff_feature_id,
                reviewer=rev,
                executor=exec_participant,
                user_goal=content,
                final_plan_text=final_plan_text,
                exec_report_text=str(exec_res.get("content") or ""),
                workspace_evidence_md=str(last_ws_changes.get("summary_markdown") or ""),
                cycle=cycle,
                max_cycles=max_review_cycles,
                prior_review_notes=prior_review_notes,
                peer_pass_notes=peer_pass_notes,
            )
            rev_res = _invoke_one(
                rev,
                phase="exec_review",
                round_num=cycle,
                turn_index=global_turn_index,
                prompt_text=rev_prompt,
                parse_verdict=True,
                verdict_mode="review",
                resume_session_id="",
                readonly=True,
                turn_execution_mode="review",
                total_rounds_hint=max_review_cycles,
                store_session_kind="none",
                extra_metadata={"exec_cycle": cycle, "max_review_cycles": max_review_cycles},
            )
            global_turn_index += 1
            if rev_res["cancelled"] or _is_cancelled():
                was_exec_cancelled = True
                break

            cycle_review_results.append(rev_res)

            if not rev_res["ok"]:
                review_had_error = True
                continue
            if rev_res["verdict"] == REVIEW_VERDICT_NEEDS_FIX:
                cycle_needs_fix = True
                cycle_feedback_parts.append(
                    f"### Phản biện từ {rev['name']} ({rev['role']} · Vòng {cycle})\n{rev_res['content']}"
                )
                # Short-circuit remaining reviewers immediately so Execution Agent can fix right away
                break
            # Reviewer confirmed PASS
            peer_pass_notes.append(
                f"- **{rev['name']}** (`{rev['role']}`): Đã kiểm tra và xác nhận `PASS`."
            )

        last_review_results = cycle_review_results
        if was_exec_cancelled:
            break

        if (
            not cycle_needs_fix
            and not review_had_error
            and len(cycle_review_results) == len(reviewers)
            and all(r.get("ok") and r.get("verdict") == REVIEW_VERDICT_PASS for r in cycle_review_results)
        ):
            verified_ok = True
            final_exec_outcome = "executed_verified"
            break

        if cycle_needs_fix:
            last_feedback = "\n\n".join(cycle_feedback_parts)
            prior_review_notes.append(last_feedback)
            if cycle < max_review_cycles:
                retry_exec_model = resolve_effective_model(
                    (last_exec_res or {}).get("participant", {}).get("model"),
                    exec_participant.get("model"),
                    max_len=120,
                )
                retry_msg = chat_service.append_message(
                    conversation_id=conversation_id,
                    sender="system",
                    content=(
                        f"↺ Phản biện chưa duyệt 100% ở Vòng {cycle}/{max_review_cycles} — "
                        f"chuyển lại cho {exec_participant['name']} tiếp tục sửa (Vòng {cycle + 1}/{max_review_cycles})..."
                    ),
                    adapter_id=exec_participant["adapter_id"],
                    model=retry_exec_model,
                    metadata={
                        "kind": "planning_exec_retry",
                        "mode": "planning",
                        "planning_turn_id": turn_id,
                        "cycle": cycle,
                        "next_cycle": cycle + 1,
                        "max_review_cycles": max_review_cycles,
                    },
                )
                with state_lock:
                    posted_messages.append(retry_msg)
                _emit(
                    "phase_start",
                    {
                        "phase": "execution",
                        "round": cycle + 1,
                        "total_rounds": max_review_cycles,
                        "stage": f"↺ Phản biện yêu cầu sửa — chuẩn bị Vòng {cycle + 1}/{max_review_cycles}...",
                    },
                )
                continue
            final_exec_outcome = "executed_needs_fix"
            verified_ok = False
            break

        # Review encountered CLI error(s) and no reviewer produced NEEDS_FIX -> fail closed
        final_exec_outcome = "review_failed"
        verified_ok = False
        break

    if was_exec_cancelled or _is_cancelled():
        return _stop_discussion(
            exec_participant["adapter_id"], "⏹️ Đã dừng chu trình tự động thực thi & phản biện theo yêu cầu.",
            reached_consensus=True, verified_ok=False, execution_cycles=cycles_used,
            final_plan_message=synth_res["message"] if synth_res["ok"] else None, exec_report_message=None,
        )

    # ── Final Verification / Escalation Report Card ────────────────────────
    reporter = reviewers[0] if reviewers else synthesizer
    _emit(
        "phase_start",
        {
            "phase": "exec_report",
            "round": cycles_used,
            "total_rounds": max_review_cycles,
            "stage": (
                f"✅ Nhóm phản biện đã duyệt sau {cycles_used} vòng — đang xuất báo cáo nghiệm thu..."
                if verified_ok
                else f"⚠️ Xuất báo cáo tổng kết sau {cycles_used}/{max_review_cycles} vòng thực thi..."
            ),
        },
    )
    report_md = _build_exec_report_markdown(
        verified_ok=verified_ok,
        outcome_code=final_exec_outcome,
        cycles_used=cycles_used,
        max_cycles=max_review_cycles,
        executor=exec_participant,
        reviewers=reviewers,
        last_exec_res=last_exec_res,
        last_review_results=last_review_results,
        workspace_changes=last_ws_changes,
        error_detail=exec_error_detail,
        permission_mode=perm_mode,
    )
    reporter_last_model = next(
        (
            r["participant"].get("model")
            for r in reversed(last_review_results)
            if (r.get("participant") or {}).get("id") == reporter["id"]
        ),
        "",
    )
    report_model = resolve_effective_model(reporter_last_model, reporter.get("model"), max_len=120)
    final_exec_model = resolve_effective_model(
        (last_exec_res or {}).get("participant", {}).get("model"),
        exec_participant.get("model"),
        max_len=120,
    )
    report_msg = chat_service.append_message(
        conversation_id=conversation_id,
        sender="agent",
        content=report_md,
        adapter_id=reporter["adapter_id"],
        model=report_model,
        metadata={
            "mode": "planning",
            "planning_turn_id": turn_id,
            "phase": "exec_report",
            "round": cycles_used,
            "participant_id": reporter["id"],
            "agent_name": reporter["name"],
            "agent_role": reporter["role"],
            "is_exec_report": True,
            "assessment": "peer_review",
            "verified_ok": verified_ok,
            "exec_outcome": final_exec_outcome,
            "execution_cycles": cycles_used,
            "max_review_cycles": max_review_cycles,
            "permission_mode": perm_mode,
            "executor": _participant_info(exec_participant),
            "changed_files": list(last_ws_changes.get("changed_files") or []),
            "remaining_feedback": last_feedback[:4000] if not verified_ok else "",
            "status": "ok" if (verified_ok or final_exec_outcome == "executed_needs_fix") else "error",
            "error": exec_error_detail[:300] if final_exec_outcome == "execution_failed" else "",
        },
    )
    with state_lock:
        posted_messages.append(report_msg)
    _emit(
        "agent_done",
        {
            "phase": "exec_report",
            "round": cycles_used,
            "total_rounds": max_review_cycles,
            "participant_id": reporter["id"],
            "status": "ok" if verified_ok else "error",
            "verdict": REVIEW_VERDICT_PASS if verified_ok else REVIEW_VERDICT_NEEDS_FIX,
            "message_id": report_msg["id"],
            "stage": (
                f"✅ Đã thực thi và được nhóm phản biện duyệt ({cycles_used} vòng)"
                if verified_ok
                else f"⚠️ Kết thúc sau {cycles_used}/{max_review_cycles} vòng ({final_exec_outcome})"
            ),
        },
    )

    overall_ok = final_exec_outcome in ("executed_verified", "executed_needs_fix")
    return _result(
        final_exec_outcome, ok=overall_ok, reached_consensus=True,
        verified_ok=verified_ok, execution_cycles=cycles_used,
        adapter_id=exec_participant["adapter_id"], model=final_exec_model,
        error=exec_error_detail if not overall_ok else "",
        agent_message=report_msg, final_plan_message=synth_res["message"] if synth_res["ok"] else None,
        exec_report_message=report_msg, work_item=None, run=None,
        execution_summary={
            "ran": True,
            "verified_ok": verified_ok,
            "outcome": final_exec_outcome,
            "cycles": cycles_used,
            "max_cycles": max_review_cycles,
            "permission_mode": perm_mode,
            "executor": _participant_info(exec_participant),
            "reviewers": [_participant_info(r, with_role=True) for r in reviewers],
            "changed_files": list(last_ws_changes.get("changed_files") or []),
            "skipped_reason": "",
        },
    )
