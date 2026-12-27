"""Phase 10A/10B Factory Meta-Director — Zero-Human Infinite Kaizen Loop Engine.

Orchestrates continuous 3D optimization (Space · Time · Energy) across SoftwareFactory projects:
  1. Global Kill-Switch + Daily Energy (Token & Cycle) Budget Governor + ResourceGovernor gate
  2. Zero-Token 3D Observation & ROI-Ranked Opportunity Queue (`kaizen_benchmark`)
  3. Dynamic Ephemeral AI Org Spawning (`design_kaizen_org_chart`: specialist + cross-gateway council)
  4. Isolated Git Worktree Execution on WD_BLACK (`WorktreeManager`)
  5. Immutable Verification Harness Guard (`validate_kaizen_immutable_harness` — Anti-Goodhart)
  6. 3D Pareto Frontier Ratchet (`evaluate_pareto_ratchet` — Anti-Oscillation & Anti-Churn)
  7. Strict >80% Independent Consensus Council (`evaluate_consensus_votes`)
  8. Verify the integrated commit in isolation before fast-forwarding local main
  9. Auto-Distillation into `knowledge-base/lessons-learned/kaizen-auto-log.md` + Instant Worktree Janitor
"""

from __future__ import annotations

from . import factory_self_optimizer, finding_bridge, kaizen_workflows, resource_feedback, scheduling_policy as policy

import argparse
import glob
import inspect
import json
import math
import os
import re
import shutil
import sqlite3
import statistics
import subprocess
import sys
import threading
import time
from contextlib import contextmanager, nullcontext
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

from .approval_service import _get_repo_merge_lock
from .context_compiler import ContextCompiler
from .contracts import ConcurrencyLimitError, DiskHeadroomMode, new_id, utc_now_iso
from .db import (
    DIRECTOR_SINGLETON_LEASE_KEY,
    DIRECTOR_SLOT_LEASE_PREFIX,
    ControlPlaneDB,
    ExecutionLeaseHeartbeat,
)
from .deploy_coordinator import DeployCoordinator, resolve_deploy_barrier_path
from .planning_chat import _readonly_tool_instruction
from .factory_self_optimizer import (
    DEFAULT_FACTORY_MISSION_GOAL,
    VALID_FOCUS_MODES,
    _pack_self_audit_digest_json,
    collect_factory_self_signals,
    is_factory_self_opt_opportunity,
    run_factory_multi_agent_self_audit,
    synthesize_factory_opportunities,
)
from .gateway_cooldowns import GatewayCooldown, clear_gateway, observe_gateway, read_gateway_cooldown, save_gateway
from .kaizen_benchmark import (
    _fingerprint,
    _parse_test_counts,
    _run_timed_cmd,
    _wd_black_env,
    discover_opportunities,
    run_3d_benchmark,
)
from .kaizen_pareto import DEFAULT_TOLERANCES, evaluate_pareto_ratchet
from .kaizen_governance import (
    ActorContext,
    CLASSIFIER_VERSION,
    CURRENT_SCHEMA_EPOCH,
    KaizenGovernanceService,
    _norm_paths as _gov_norm_paths,
    classify_opportunity_governance,
    compute_committed_evidence_digest,
    evaluate_post_build_diff_policy,
)
from .knowledge_engine import KnowledgeBaseIndex, scan_project_pattern_proposals
from . import kaizen_proposals as proposals
from .mission_engine import (
    ACTIVE_MISSION_STATUSES,
    _agy_model_family,
    _classify_gateway_failure,
    _is_http_api_gateway,
    evaluate_consensus_votes,
)
from .mission_playbooks import (
    MAJOR_CRITIC_DEFAULT_GATEWAY,
    MAJOR_CRITIC_DEFAULT_MODEL,
    build_astra_major_critic_agent,
    choose_diverse_model_for_role,
    classify_kaizen_decision_impact,
    design_kaizen_org_chart,
    resolve_asymmetric_gateway_roles,
)
from .path_policy import (
    is_sensitive_path,
    is_test_or_verification_path,
    match_glob_or_prefix,
    validate_kaizen_immutable_harness,
)
from .budget_reservation import BudgetReservationStore, select_scoped_verify_tests
from .resource_governor import ResourceGovernor
from .routines import TelegramExceptionNotifier
from .sandbox import codex_uses_blocked_local_router
from .storage_guard import StorageGuard
from .worktree_manager import (
    WorktreeManager,
    _is_benign_build_path,
    compute_worktree_diff_manifest,
    get_git_bin,
    get_worktree_tree_sha,
    parse_porcelain_z,
    resolve_git_root,
    run_git,
    validate_canonical_project_root,
)

SF_ROOT = Path(os.environ.get("SF_ROOT") or Path(__file__).resolve().parent.parent.parent)

DEFAULT_PILOT_PROFILES: dict[str, dict[str, Any]] = {
    "factory": {
        "enabled": 1,
        "merge_policy": "auto_branch",
        "reference_urls": [],
        "axes_weights": {"space": 1.0, "time": 1.15, "energy": 1.25},
        "tolerances": {"max_space_regression_pct": 6.0, "max_time_regression_pct": 5.0, "max_energy_regression_pct": 5.0},
        "min_improvement_pct": 3.0,
        "daily_token_budget": 0,
        "max_cycles_per_day": 0,
        "cooldown_minutes": 30,
        "immutable_test_globs": ["scripts/test_*.py", "standards/**"],
        "verify_command": "python3 -m unittest scripts/test_autonomous_kaizen.py scripts/test_github_scout_arena.py",
        "benchmark_url": "",
    },
    "bottradeforex-clone": {
        "enabled": 0,
        "merge_policy": "auto_branch",
        "reference_urls": ["https://trade.mexxai.com"],
        "axes_weights": {"space": 1.0, "time": 1.2, "energy": 1.0},
        "tolerances": {"max_space_regression_pct": 8.0, "max_time_regression_pct": 5.0, "max_energy_regression_pct": 5.0},
        "min_improvement_pct": 3.0,
        "daily_token_budget": 0,
        "max_cycles_per_day": 0,
        "cooldown_minutes": 60,
        "immutable_test_globs": ["tests/**", "__tests__/**", "e2e/**", "project-os/verification/**"],
        "verify_command": "npm run typecheck && npm test",
        "benchmark_url": "",
    },
}

_OVERLAY_COMMIT_PREFIX = "chore(kaizen-snapshot):"
_FACTORY_OVERLAY_SKIP_PREFIXES = (
    "projects/",
    "archive/",
    "releases/",
    "assessments/",
    "sandbox/",
    "public/",
    "Backups/",
    "dashboard/data/",
    "shared/chrome-profiles/",
    "shared/credentials/",
    "shared/resource-registry/evaluations/",
)

_MAX_OPPORTUNITY_ATTEMPTS = 4
BASELINE_FIX_CATEGORY = "baseline_health_fix"
MAX_CRITIC_SUGGESTIONS_PER_CYCLE = max(1, min(6, int(os.environ.get("SF_KAIZEN_MAX_SUGGESTIONS_PER_CYCLE", "2"))))
MAX_OPEN_CRITIC_SUGGESTIONS = max(4, min(60, int(os.environ.get("SF_KAIZEN_MAX_OPEN_CRITIC_SUGGESTIONS", "12"))))
MAX_OPEN_SUGGESTIONS_PER_FILE = max(1, min(12, int(os.environ.get("SF_KAIZEN_MAX_OPEN_PER_FILE", "3"))))

OUTCOME_RUNNING = "RUNNING"
OUTCOME_MERGED = "MERGED"
OUTCOME_VERIFIED = "VERIFIED"
OUTCOME_REJECTED = "REJECTED"
OUTCOME_NEEDS_REVISION = "NEEDS_REVISION"
OUTCOME_BASELINE_FAILED = "BASELINE_FAILED"
OUTCOME_INFRA_ERROR = "INFRA_ERROR"
OUTCOME_GATEWAY_UNAVAILABLE = "GATEWAY_UNAVAILABLE"
OUTCOME_CANCELLED = "CANCELLED"
OUTCOME_ROLLED_BACK = "ROLLED_BACK"
OUTCOME_DEFERRED = "DEFERRED"
OUTCOME_DRY_RUN_PASSED = "DRY_RUN_PASSED"

ALL_OUTCOME_CLASSES: tuple[str, ...] = (
    OUTCOME_MERGED,
    OUTCOME_VERIFIED,
    OUTCOME_REJECTED,
    OUTCOME_NEEDS_REVISION,
    OUTCOME_BASELINE_FAILED,
    OUTCOME_INFRA_ERROR,
    OUTCOME_GATEWAY_UNAVAILABLE,
    OUTCOME_CANCELLED,
    OUTCOME_ROLLED_BACK,
    OUTCOME_DEFERRED,
    OUTCOME_DRY_RUN_PASSED,
    OUTCOME_RUNNING,
)

# Older critics stored the Meta-Kaizen tag in the title rather than the category.
_FACTORY_META_SQL = """(o.category = 'factory_kaizen_meta_upgrade'
    OR (o.category = 'critic_suggestion' AND o.title LIKE '%[Meta-Kaizen]%'))"""

# Keep the dashboard preview and worker claim order aligned within each retry tier.
_EVIDENCE_PRIORITY_SQL = """CASE
    WHEN o.project_slug != 'factory' OR o.category != 'critic_suggestion' THEN 0
    WHEN NOT json_valid(o.evidence_json) THEN 1
    WHEN json_type(o.evidence_json, '$.raw_suggestion.acceptance_check') = 'text'
     AND json_type(o.evidence_json, '$.raw_suggestion.symbol') = 'text'
     AND json_type(o.evidence_json, '$.raw_suggestion.rationale') = 'text'
     AND json_type(o.evidence_json, '$.raw_suggestion.source_path') = 'text' THEN 0
    ELSE 1 END"""

MAX_ARCHITECTURE_DIFF_LINES = 2500
DEFAULT_MAX_REVISION_ROUNDS = max(0, min(3, int(os.environ.get("SF_KAIZEN_MAX_REVISION_ROUNDS", "2"))))
DEFAULT_MIN_FREE_RAM_MB = max(1024, int(os.environ.get("SF_KAIZEN_MIN_FREE_RAM_MB", "4096")))
DEFAULT_MAX_PARALLEL_CYCLES = max(1, min(6, int(os.environ.get("SF_KAIZEN_MAX_PARALLEL_CYCLES", "1"))))
MAX_PARALLEL_CYCLES_LIMIT = 6
CRITIC_QUOTA_COOLDOWN_SECONDS = max(60, int(os.environ.get("SF_KAIZEN_CRITIC_QUOTA_COOLDOWN_SECONDS", "1800")))
DEFAULT_CRITIC_CLI_DIFF_CHARS = max(4000, min(60000, int(os.environ.get("SF_KAIZEN_CRITIC_CLI_DIFF_CHARS", "16000"))))
DEFAULT_CRITIC_HTTP_DIFF_CHARS = max(8000, min(120000, int(os.environ.get("SF_KAIZEN_CRITIC_HTTP_DIFF_CHARS", "36000"))))
DEFAULT_BUILDER_MAX_WALL_SECONDS = max(180, min(3600, int(os.environ.get("SF_KAIZEN_BUILDER_MAX_WALL_SECONDS", "720"))))
DEFAULT_BASELINE_PREFLIGHT_TTL_SECONDS = max(30, min(3600, int(os.environ.get("SF_KAIZEN_BASELINE_PREFLIGHT_TTL_SECONDS", "300"))))
_UNIFIED_HUNK_HDR_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
_EXTRA_TEST_SUFFIX_RE = re.compile(r"(^|/)[^/]+_test\.[a-z0-9]+$", re.IGNORECASE)
_FINDING_PATH_LOC_RE = re.compile(
    r"(?<![A-Za-z0-9_./\\-])"
    r"((?:[^\s`\"'()\[\]{}<>,;:!?]+/)?[^\s`\"'()\[\]{}<>,;:!?]+\.[A-Za-z0-9_+-]{1,12})"
    r"(?:"
    r"(?::|#L?)(\d+)(?:\s*[-–]\s*L?(\d+))?(?::\d+)?"
    r"|\s*\(?\s*(?:lines?|L)\s*(\d+)(?:\s*[-–]\s*L?(\d+))?\s*\)?"
    r")?",
    re.IGNORECASE,
)
_STATE_TRANSITION_LINE_RE = re.compile(
    r"^[+-](?![+-]{2})\s*(?:"
    r"(?:if|elif|else|return|raise|throw|try|except|catch|while|for|match|case|switch)\b|"
    r".*\b(?:status|state|phase|verdict|outcome|vote|fixed|unfixed|approve|approved|reject|rejected|"
    r"revise|retry|rollback|merge|lock|lease|transition|commit|execute|update|delete|insert)\b|"
    r".*(?:self\.[A-Za-z_]\w*|\[['\"][^'\"]+['\"]\])\s*="
    r")",
    re.IGNORECASE,
)
_TEST_EVIDENCE_LINE_RE = re.compile(
    r"^[+-]\s*(?:"
    r"(?:async\s+)?def\s+test_\w+|class\s+Test\w+|"
    r"(?:describe|it|test)\s*\(|func\s+Test\w+|#\[test\]|fn\s+test_\w+|"
    r"assert\b|self\.assert\w*|pytest\.raises|expect\s*\(|assert(?:_eq|_ne)?!|"
    r"t\.(?:Error|Fatal)\w*"
    r")",
)
_AGY_CRITIC_FALLBACK_MODELS: tuple[str, ...] = (
    "gemini-4-carbon-high",
    "gemini-4-hydrogen-high",
    "gemini-4-carbon-medium",
    "gemini-4-neon-xhigh",
    "gemini-4-neon-high",
)
FACTORY_AUDIT_LEASE_KEY = "singleton:factory_self_audit"
KAIZEN_SYNC_BRANCH = (os.environ.get("SF_KAIZEN_SYNC_BRANCH") or "kaizen/live").strip() or "kaizen/live"
AUTO_DEPLOY_MAX_DEFER_SECONDS = max(60, int(os.environ.get("SF_KAIZEN_AUTO_DEPLOY_MAX_DEFER_SECONDS", "900")))
AUTO_PUSH_RETRY_COOLDOWN_SECONDS = max(30, int(os.environ.get("SF_KAIZEN_AUTO_PUSH_RETRY_COOLDOWN_SECONDS", "300")))
AUTO_REQUEUE_MAX_CONFLICTS = max(0, min(5, int(os.environ.get("SF_KAIZEN_AUTO_REQUEUE_MAX_CONFLICTS", "2"))))
_NOISY_STATIC_CATEGORIES_FOR_FACTORY: frozenset[str] = frozenset({
    "modularize_oversized_files",
    "duplicate_code_consolidation",
    "dead_code_pruning",
    "dead_exports",
    "eliminate_blocking_io_waterfalls",
    "sql_projection_and_indexing",
})

_EXCLUDED_SUGGESTION_PATH_SEGMENTS: frozenset[str] = frozenset({
    "referral",
    "referrals",
    "referral-source-code",
    ".tmp",
    ".plasmo",
    "node_modules",
    "__pycache__",
    ".git",
    ".venv",
    "venv",
})

_SEMANTIC_STOPWORDS: frozenset[str] = frozenset({
    "the", "and", "for", "with", "that", "this", "from", "into", "when", "only",
    "using", "used", "instead", "without", "before", "after", "under", "over",
    "each", "every", "all", "not", "are", "was", "were", "has", "have", "had",
    "meta", "kaizen", "critique", "factory", "dashboard", "control", "plane",
    "của", "cho", "khi", "với", "các", "trong", "không", "trước", "sau", "thay",
    "bằng", "theo", "từng", "toàn", "được", "để", "nên", "tại", "trên", "một",
})


_MODEL_PROXY_PREFIXES: tuple[str, ...] = (
    "9router/", "cx/", "openai/", "anthropic/", "google/", "openrouter/",
    "deepseek/", "xai/", "groq/", "litellm/", "vertex/", "bedrock/",
    "azure/", "together/", "fireworks/",
)
_MODEL_DATE_SUFFIX_RE = re.compile(r"-(?:20\d{6}|20\d{2}-\d{2}-\d{2})$")
_MODEL_TIER_SUFFIX_RE = re.compile(r"-(?:xhigh|high|medium|low|mini|flash|turbo|preview|latest)$")


def _canonical_critic_model_id(model_name: str) -> str:
    """Normalize nested proxy/provider prefixes & tags (e.g. `9router/cx/gpt-6.3-astra:free` == `gpt-6.3-astra`)."""
    raw = str(model_name or "").strip().lower()
    if not raw or raw in ("0-token deterministic", "deterministic_local", "local"):
        return ""
    changed = True
    while changed:
        changed = False
        for prefix in _MODEL_PROXY_PREFIXES:
            if raw.startswith(prefix):
                raw = raw[len(prefix):].strip()
                changed = True
                break
    if ":" in raw:
        raw = raw.split(":", 1)[0].strip()
    return raw


def _critic_model_family(model_name: str) -> str:
    """Map concrete model variants to their underlying model family for independent cross-family critique."""
    canon = _canonical_critic_model_id(model_name)
    if not canon:
        return ""
    if "astra" in canon:
        return "gpt-astra"
    if "claude" in canon:
        return "claude"
    if "deepseek" in canon:
        return "deepseek"
    if "gemini" in canon:
        return f"gemini-{_agy_model_family(canon)}"
    if "grok" in canon:
        return "grok"
    if "llama" in canon:
        return "llama"
    if "qwen" in canon:
        return "qwen"
    if canon.startswith("gpt-"):
        return "openai-gpt"
    if re.match(r"^o\d+(?:-|$)", canon):
        return "openai-o"
    stripped = _MODEL_DATE_SUFFIX_RE.sub("", canon)
    stripped = _MODEL_TIER_SUFFIX_RE.sub("", stripped)
    return stripped or canon


_ROOT_CAUSE_CLUSTERS: tuple[tuple[str, tuple[str, ...], tuple[str, ...]], ...] = (
    (
        "required_fixes_handoff",
        ("required_fixes", "vòng phản biện", "moving_goalpost", "moving-goalpost", "pinned_fixes", "scope_lock"),
        ("revision_round", "goalpost", "checklist", "phản biện", "vòng sửa"),
    ),
    (
        "infra_vs_code_classification",
        ("outcome_class", "gateway_unavailable", "lỗi hạ tầng", "phân biệt lỗi hạ tầng", "misclassified rejected"),
        ("infra_error", "hạ tầng", "rejected", "quota", "credit", "timeout"),
    ),
    (
        "baseline_test_preflight",
        ("baseline preflight", "baseline verify", "test_33", "lỗi nền", "module kiểm thử mới", "immutable_harness"),
        ("preflight", "baseline", "verify_command", "unittest", "kiểm thử"),
    ),
    (
        "review_diff_context_budget",
        ("diff_pack", "prefix-truncated", "truncated review diff", "đóng gói git diff", "phân bổ context", "context_budget"),
        ("truncat", "unified_diff", "review diff", "context", "budget", "prompt"),
    ),
    (
        "critic_model_dedup",
        ("trùng model", "same_model", "same-model", "same-brain", "canonical_critic", "duplicate critic"),
        ("9router", "failover", "duplicate", "quorum", "consensus", "astra"),
    ),
    (
        "worktree_checkpoint_resume",
        ("worktree checkpoint", "dọn workspace", "lưu bản sửa", "git patch", "orphan worktree"),
        ("worktree", "checkpoint", "patch", "resume", "cleanup", "overlay"),
    ),
    (
        "proposal_queue_dedup",
        ("hàng đợi chồng chéo", "meta-kaizen spam", "critic_suggestion", "queue spam", "estimated_tokens"),
        ("dedup", "chồng chéo", "spam", "backlog", "roi_score", "meta-kaizen"),
    ),
)


def _is_meta_kaizen_item(title: str = "", category: str = "") -> bool:
    cat = str(category or "").strip().lower()
    if cat == "factory_kaizen_meta_upgrade":
        return True
    return "[meta-kaizen]" in str(title or "").lower()


def _extract_root_cause_key(
    title: str,
    description: str = "",
    target_paths: list[str] | None = None,
    category: str = "",
) -> str:
    """Compute a stable root-cause cluster key combining primary target file + normalized technical theme."""
    norm_paths = _norm_rel_paths(target_paths or [])
    primary_file = Path(norm_paths[0]).name.lower() if norm_paths else (str(category or "global").strip().lower() or "global")
    blob = f"{title or ''} {description or ''}".lower()
    matched_clusters: list[str] = []
    for cluster_name, strong_phrases, weak_tokens in _ROOT_CAUSE_CLUSTERS:
        if any(p in blob for p in strong_phrases):
            matched_clusters.append(cluster_name)
        elif sum(1 for t in weak_tokens if t in blob) >= 2:
            matched_clusters.append(cluster_name)
    if matched_clusters:
        return f"{primary_file}::{matched_clusters[0]}"
    toks = sorted(_extract_semantic_tokens(title))[:4]
    if not toks:
        toks = sorted(_extract_semantic_tokens(description))[:4]
    return f"{primary_file}::{'_'.join(toks)}" if toks else ""


def _extract_semantic_tokens(text: str) -> set[str]:
    """Extract normalized technical keywords from a suggestion title/description for semantic deduplication."""
    cleaned = re.sub(r"^\[[^\]]+\]\s*", "", str(text or "").strip())
    cleaned = re.sub(r"\[(?:meta-kaizen|self-audit[^\]]*)\]", " ", cleaned, flags=re.I)
    tokens: set[str] = set()
    for raw in re.findall(r"[A-Za-z0-9_À-ỹ]{3,}", cleaned.lower()):
        if raw in _SEMANTIC_STOPWORDS or raw.isdigit():
            continue
        tokens.add(raw)
    return tokens


def _is_semantic_duplicate_suggestion(
    cand_title: str,
    cand_paths: list[str],
    existing_title: str,
    existing_paths: list[str],
    *,
    cand_desc: str = "",
    existing_desc: str = "",
    cand_root_cause: str = "",
    existing_root_cause: str = "",
) -> bool:
    """Return True when two suggestions target overlapping files with matching root cause or close technical intent."""
    c_norm = _norm_rel_paths(cand_paths)
    e_norm = _norm_rel_paths(existing_paths)
    paths_overlap = (not c_norm and not e_norm) or bool(_paths_conflict(c_norm, e_norm))
    if not paths_overlap:
        return False
    c_rc = cand_root_cause or _extract_root_cause_key(cand_title, cand_desc, c_norm)
    e_rc = existing_root_cause or _extract_root_cause_key(existing_title, existing_desc, e_norm)
    # Match on canonical root-cause cluster (named cluster from _ROOT_CAUSE_CLUSTERS) on overlapping files
    if c_rc and e_rc and c_rc == e_rc and any(c_rc.endswith(f"::{cn}") for cn, _, _ in _ROOT_CAUSE_CLUSTERS):
        return True
    c_toks = _extract_semantic_tokens(cand_title)
    e_toks = _extract_semantic_tokens(existing_title)
    if c_toks and e_toks:
        inter = c_toks & e_toks
        union = c_toks | e_toks
        jaccard = len(inter) / max(1, len(union))
        overlap = len(inter) / max(1, min(len(c_toks), len(e_toks)))
        if jaccard >= 0.45 or (len(inter) >= 4 and overlap >= 0.60):
            return True
    if cand_desc or existing_desc:
        cb_toks = _extract_semantic_tokens(f"{cand_title} {cand_desc}")
        eb_toks = _extract_semantic_tokens(f"{existing_title} {existing_desc}")
        if cb_toks and eb_toks:
            inter_b = cb_toks & eb_toks
            union_b = cb_toks | eb_toks
            jac_b = len(inter_b) / max(1, len(union_b))
            ov_b = len(inter_b) / max(1, min(len(cb_toks), len(eb_toks)))
            if jac_b >= 0.42 or (len(inter_b) >= 5 and ov_b >= 0.62):
                return True
    return False


def _extract_baseline_failure_signature(output_tail: str, rc: int = 1) -> str:
    """Derive a stable failure signature from test output so parallel workers recognize the exact same baseline bug."""
    txt = str(output_tail or "").strip()
    matches = re.findall(r"(?:FAIL|ERROR):\s+([A-Za-z0-9_.\-/]+)", txt)
    if not matches:
        matches = re.findall(r"(test_[A-Za-z0-9_]+)", txt)
    if matches:
        uniq = sorted(set(matches))[:3]
        return "|".join(uniq)[:140]
    err_lines = [
        ln.strip()
        for ln in txt.splitlines()
        if any(tok in ln for tok in ("AssertionError", "SyntaxError", "ImportError", "ModuleNotFoundError", "TypeError", "Error:"))
    ]
    if err_lines:
        return re.sub(r"\s+", " ", err_lines[-1])[:120]
    return f"rc={rc}:{_fingerprint('baseline', str(rc), txt[-240:])[:12]}"


def _infer_outcome_class(
    status: str,
    *,
    reason: str = "",
    council_verdict: dict[str, Any] | None = None,
    immutable_guard: dict[str, Any] | None = None,
) -> str:
    """Map raw cycle status + evidence into one canonical outcome_class without lumping infra errors into REJECTED."""
    st = str(status or "").strip().lower()
    low = str(reason or "").strip().lower()
    cv = council_verdict if isinstance(council_verdict, dict) else {}
    ig = immutable_guard if isinstance(immutable_guard, dict) else {}
    if st == "running":
        return OUTCOME_RUNNING
    if st == "merged":
        return OUTCOME_MERGED
    if st == "exported":
        return OUTCOME_VERIFIED
    if st == "rolled_back":
        return OUTCOME_ROLLED_BACK
    if st == "deferred":
        if "baseline verify preflight failed" in low or "baseline_failed" in low:
            return OUTCOME_BASELINE_FAILED
        return OUTCOME_DEFERRED
    if st == "discarded":
        if "cancelled by operator" in low or "operator_cancelled" in low:
            return OUTCOME_CANCELLED
        if "shadow/dry-run" in low or "dry-run" in low:
            return OUTCOME_DRY_RUN_PASSED
        return OUTCOME_REJECTED
    if st == "failed":
        if cv.get("needs_revision") or "needs_revision" in low or "revision rounds exhausted" in low:
            return OUTCOME_NEEDS_REVISION
        if (
            cv.get("astra_pre_failed")
            or any(isinstance(v, dict) and v.get("mandatory_critic_failed") for v in (cv.get("votes") or []))
            or _classify_gateway_failure(reason, "") in ("quota_exhausted", "auth_error", "permission_denied", "model_unsupported")
            or any(
                tok in low
                for tok in (
                    "out of credits",
                    "quota",
                    "rate limit",
                    "rate_limit",
                    "mandatory critic",
                    "pre-execution analysis failed",
                    "no valid json",
                    "unauthorized",
                    "permission denied",
                    "unavailable",
                )
            )
        ):
            return OUTCOME_GATEWAY_UNAVAILABLE
        if any(
            isinstance(v, dict) and str(v.get("code") or "") in ("missing_worktree", "git_status_error")
            for v in (ig.get("violations") or [])
        ):
            return OUTCOME_INFRA_ERROR
        return OUTCOME_INFRA_ERROR
    return OUTCOME_REJECTED


def _filter_valid_suggestion_paths(paths: list[str], project_dir: Path | None) -> tuple[list[str], bool]:
    """Filter out excluded/referral/gitignored paths; return `(cleaned_paths, all_supplied_dropped)`."""
    raw_norm = _norm_rel_paths(paths)
    if not raw_norm:
        return [], False
    kept: list[str] = []
    for p in raw_norm:
        parts = set(Path(p).parts)
        if parts & _EXCLUDED_SUGGESTION_PATH_SEGMENTS:
            continue
        if is_sensitive_path(p):
            continue
        if project_dir is not None and project_dir.is_dir():
            fp = project_dir / p
            if not fp.exists() and not fp.parent.exists():
                continue
        kept.append(p)
    return kept, (len(kept) == 0)


def _utc_today_str() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def _iso_after_minutes(minutes: int) -> str:
    dt = datetime.now(timezone.utc) + timedelta(minutes=max(1, int(minutes)))
    return dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _safe_json_loads(raw: Any, default: Any) -> Any:
    if isinstance(raw, (dict, list)):
        return raw
    if not raw:
        return default
    try:
        val = json.loads(str(raw))
        return val if isinstance(val, type(default)) else default
    except (TypeError, ValueError):
        return default


def _split_unified_diff_sections(raw_diff: str) -> list[tuple[str, str]]:
    """Split a unified diff into `(path_label, section_text)` entries without breaking inside hunk bodies."""
    if not raw_diff or not raw_diff.strip():
        return []
    lines = raw_diff.splitlines(keepends=True)
    sections: list[tuple[str, str]] = []
    cur_label = ""
    cur_lines: list[str] = []
    in_file_header = False
    is_synthetic_untracked = False
    old_rem = 0
    new_rem = 0

    def _extract_plus_label(hdr_line: str) -> str:
        raw = hdr_line[4:].strip()
        if raw.startswith("b/"):
            return raw[2:]
        return raw

    def _extract_git_hdr_label(hdr_line: str) -> str:
        idx = hdr_line.rfind(" b/")
        if idx != -1:
            return hdr_line[idx + 3 :].strip()
        return hdr_line[11:].strip()

    for i, line in enumerate(lines):
        stripped = line.rstrip("\r\n")
        in_hunk = old_rem > 0 or new_rem > 0
        # Unified diff hunk lines always start with ' ', '+', '-', or '\\', never 'diff --git '.
        is_git_hdr = stripped.startswith("diff --git ")
        next_stripped = lines[i + 1].rstrip("\r\n") if (i + 1) < len(lines) else ""
        is_untracked_hdr = (
            not in_hunk
            and not in_file_header
            and stripped == "--- /dev/null"
            and next_stripped.startswith("+++ ")
        )
        if is_git_hdr or is_untracked_hdr:
            if cur_lines:
                sections.append((cur_label or "diff", "".join(cur_lines)))
            cur_lines = [line]
            cur_label = _extract_git_hdr_label(stripped) if is_git_hdr else ""
            in_file_header = True
            is_synthetic_untracked = is_untracked_hdr
            old_rem = 0
            new_rem = 0
            continue

        cur_lines.append(line)
        if not in_hunk:
            if in_file_header and stripped.startswith("+++ "):
                lbl = _extract_plus_label(stripped)
                if lbl and lbl != "/dev/null":
                    cur_label = lbl
                if is_synthetic_untracked:
                    in_file_header = False
            else:
                hm = _UNIFIED_HUNK_HDR_RE.match(stripped)
                if hm:
                    in_file_header = False
                    old_rem = int(hm.group(2)) if hm.group(2) is not None else 1
                    new_rem = int(hm.group(4)) if hm.group(4) is not None else 1
        else:
            if line.startswith(" ") or stripped == "":
                old_rem = max(0, old_rem - 1)
                new_rem = max(0, new_rem - 1)
            elif line.startswith("-"):
                old_rem = max(0, old_rem - 1)
            elif line.startswith("+"):
                new_rem = max(0, new_rem - 1)
            elif line.startswith("\\"):
                pass
            else:
                old_rem = 0
                new_rem = 0

    if cur_lines:
        sections.append((cur_label or "diff", "".join(cur_lines)))
    return sections


_DIFF_FILE_LINE_REF_RE = re.compile(
    r"(?<![A-Za-z0-9_./-])"
    r"(?:\./)?((?:[A-Za-z0-9_.-]+/)*[A-Za-z0-9_.-]+\.[A-Za-z][A-Za-z0-9]{0,7})"
    r"(?::(\d+)(?:\s*[-–]\s*(\d+))?|#L(\d+)(?:-L?(\d+))?|\s*\(?\s*lines?\s+(\d+)(?:\s*[-–]\s*(\d+))?\s*\)?)",
    re.IGNORECASE,
)
_HUNK_NEAR_LINE_TOLERANCE = 8


def _norm_diff_path(raw_path: str) -> str:
    """Normalize a repository-relative path without stripping real `a/` or `b/` directories."""
    p = str(raw_path or "").strip().strip("`'\"()[]")
    while p.startswith("./"):
        p = p[2:]
    return p


def _extract_reliable_diff_line_refs(
    priority_refs: list[dict[str, Any]] | None,
    sections: list[tuple[str, str]],
) -> dict[int, list[tuple[int, int]]]:
    """Extract unambiguous `(section_idx -> [(start_line, end_line), ...])` refs from open pinned fixes.

    Preserves real repository paths already unprefixed by `_split_unified_diff_sections` (never
    stripping `a/` or `b/` a second time), refuses ambiguous basename/suffix collisions across ALL
    involved old/new paths BEFORE excluding renamed sections, refuses keyword-only/line-less refs,
    and refuses old-path-only rename refs.
    """
    if not priority_refs or not sections:
        return {}
    norm_labels = [_norm_diff_path(lbl) for lbl, _ in sections]
    old_paths: list[str] = [""] * len(sections)
    renamed_indices: set[int] = set()
    for idx, (lbl, sec) in enumerate(sections):
        nl = norm_labels[idx]
        old_p = ""
        sec_lines = sec.splitlines()[:12]
        has_git_hdr = bool(sec_lines and sec_lines[0].startswith("diff --git "))
        for hline in sec_lines:
            if hline.startswith("@@ "):
                break
            if hline.startswith("rename from "):
                old_p = _norm_diff_path(hline[len("rename from "):])
                renamed_indices.add(idx)
                break
            if hline.startswith("--- "):
                raw_minus = hline[4:].split("\t", 1)[0].strip()
                if raw_minus == "/dev/null":
                    continue
                if has_git_hdr and raw_minus.startswith("a/"):
                    cand_old = _norm_diff_path(raw_minus[2:])
                elif raw_minus.startswith("a/") and not nl.startswith("a/"):
                    cand_old = _norm_diff_path(raw_minus[2:])
                else:
                    cand_old = _norm_diff_path(raw_minus)
                if cand_old and nl and cand_old != nl:
                    old_p = cand_old
                    renamed_indices.add(idx)
                    break
        if old_p and nl and old_p != nl:
            renamed_indices.add(idx)
        old_paths[idx] = old_p

    section_all_paths: list[set[str]] = []
    exact_new_map: dict[str, list[int]] = {}
    all_exact_map: dict[str, set[int]] = {}
    all_basename_map: dict[str, set[int]] = {}
    has_ab_repo_prefix = False
    for idx, nl in enumerate(norm_labels):
        paths_here: set[str] = set()
        if nl:
            paths_here.add(nl)
            exact_new_map.setdefault(nl, []).append(idx)
        if old_paths[idx]:
            paths_here.add(old_paths[idx])
        section_all_paths.append(paths_here)
        for p in paths_here:
            if p.startswith(("a/", "b/")):
                has_ab_repo_prefix = True
            all_exact_map.setdefault(p, set()).add(idx)
            base = p.rsplit("/", 1)[-1]
            if base:
                all_basename_map.setdefault(base, set()).add(idx)

    refs_by_section: dict[int, list[tuple[int, int]]] = {}
    seen_pairs: set[tuple[int, int, int]] = set()
    for item in priority_refs:
        if not isinstance(item, dict):
            continue
        if str(item.get("status") or "open").strip().lower() == "fixed":
            continue
        for field in ("evidence", "text"):
            limit = _FINDING_EVIDENCE_MAX_CHARS if field == "evidence" else _REQUIRED_FIX_TEXT_MAX_CHARS + 5
            raw = str(item.get(field) or "")[:limit]
            if not raw:
                continue
            for m in _DIFF_FILE_LINE_REF_RE.finditer(raw):
                ref_path = _norm_diff_path(m.group(1))
                if not ref_path:
                    continue
                s_str = m.group(2) or m.group(4) or m.group(6)
                e_str = m.group(3) or m.group(5) or m.group(7) or s_str
                try:
                    start_ln = int(s_str)
                    end_ln = int(e_str)
                except (TypeError, ValueError):
                    continue
                if start_ln < 1:
                    continue
                if end_ln < start_ln:
                    end_ln = start_ln
                # Resolve section strictly unambiguously against real repo `new_path`, checking
                # uniqueness across ALL involved paths (old & new, including renamed sections) FIRST.
                matched_idx: int | None = None
                if ref_path in exact_new_map:
                    exact_cands = exact_new_map[ref_path]
                    all_exact_cands = all_exact_map.get(ref_path) or set()
                    if len(exact_cands) == 1 and all_exact_cands == {exact_cands[0]}:
                        matched_idx = exact_cands[0]
                elif "/" in ref_path:
                    if not has_ab_repo_prefix and ref_path.startswith("b/"):
                        git_stripped = ref_path[2:]
                        if git_stripped in exact_new_map:
                            exact_cands = exact_new_map[git_stripped]
                            all_exact_cands = all_exact_map.get(git_stripped) or set()
                            if len(exact_cands) == 1 and all_exact_cands == {exact_cands[0]}:
                                matched_idx = exact_cands[0]
                    if matched_idx is None:
                        suffix = "/" + ref_path
                        all_cands = {
                            i
                            for i, paths_here in enumerate(section_all_paths)
                            if any(p == ref_path or p.endswith(suffix) for p in paths_here)
                        }
                        if len(all_cands) == 1:
                            cand = next(iter(all_cands))
                            if cand not in renamed_indices and norm_labels[cand].endswith(suffix):
                                matched_idx = cand
                else:
                    all_cands = all_basename_map.get(ref_path) or set()
                    if len(all_cands) == 1:
                        cand = next(iter(all_cands))
                        if cand not in renamed_indices and norm_labels[cand].rsplit("/", 1)[-1] == ref_path:
                            matched_idx = cand
                if matched_idx is None:
                    continue
                key = (matched_idx, start_ln, end_ln)
                if key not in seen_pairs:
                    seen_pairs.add(key)
                    refs_by_section.setdefault(matched_idx, []).append((start_ln, end_ln))
    return refs_by_section


def _parse_section_hunks(sec: str) -> tuple[int, list[dict[str, int]]]:
    """Parse a single file diff section into `(header_end_offset, hunks)` using unified-diff hunk accounting."""
    lines = sec.splitlines(keepends=True)
    hunks: list[dict[str, int]] = []
    pos = 0
    old_rem = 0
    new_rem = 0
    cur_hunk: dict[str, int] | None = None
    header_end: int | None = None

    for line in lines:
        line_len = len(line)
        stripped = line.rstrip("\r\n")
        in_hunk = old_rem > 0 or new_rem > 0
        if not in_hunk:
            hm = _UNIFIED_HUNK_HDR_RE.match(stripped)
            if hm:
                if cur_hunk is not None:
                    cur_hunk["end"] = pos
                    hunks.append(cur_hunk)
                if header_end is None:
                    header_end = pos
                old_start = int(hm.group(1))
                old_cnt = int(hm.group(2)) if hm.group(2) is not None else 1
                new_start = int(hm.group(3))
                new_cnt = int(hm.group(4)) if hm.group(4) is not None else 1
                old_rem = old_cnt
                new_rem = new_cnt
                cur_hunk = {
                    "start": pos,
                    "hdr_end": pos + line_len,
                    "end": pos + line_len,
                    "old_start": old_start,
                    "old_cnt": old_cnt,
                    "old_end": old_start + max(1, old_cnt) - 1,
                    "new_start": new_start,
                    "new_cnt": new_cnt,
                    "new_end": new_start + max(1, new_cnt) - 1,
                }
                pos += line_len
                continue
        else:
            if line.startswith(" ") or stripped == "":
                old_rem = max(0, old_rem - 1)
                new_rem = max(0, new_rem - 1)
            elif line.startswith("-"):
                old_rem = max(0, old_rem - 1)
            elif line.startswith("+"):
                new_rem = max(0, new_rem - 1)
            elif line.startswith("\\"):
                pass
            else:
                old_rem = 0
                new_rem = 0
        pos += line_len
        if cur_hunk is not None:
            cur_hunk["end"] = pos

    if cur_hunk is not None:
        cur_hunk["end"] = len(sec)
        hunks.append(cur_hunk)
    return (header_end if header_end is not None else len(sec)), hunks


def _locate_ref_offset_in_hunk(sec: str, hunk: dict[str, int], refs: list[tuple[int, int]]) -> int:
    """Find the character offset inside `sec` for the first cited line in `hunk`.

    Strictly prioritizes new-side (`+` / context) coordinates over old-side (`-`) coordinates,
    and ONLY checks a line against the coordinate(s) that line actually consumes.
    """
    old_ln = hunk["old_start"]
    new_ln = hunk["new_start"]
    pos = hunk["hdr_end"]
    old_match_pos: int | None = None
    body = sec[hunk["hdr_end"] : hunk["end"]]
    for line in body.splitlines(keepends=True):
        stripped = line.rstrip("\r\n")
        if line.startswith(" ") or stripped == "":
            consumes_old = True
            consumes_new = True
        elif line.startswith("-"):
            consumes_old = True
            consumes_new = False
        elif line.startswith("+"):
            consumes_old = False
            consumes_new = True
        else:
            consumes_old = False
            consumes_new = False

        if consumes_new and any(r_s <= new_ln <= r_e for r_s, r_e in refs):
            return pos
        if consumes_old and old_match_pos is None and any(r_s <= old_ln <= r_e for r_s, r_e in refs):
            old_match_pos = pos

        if consumes_old:
            old_ln += 1
        if consumes_new:
            new_ln += 1
        pos += len(line)
    return old_match_pos if old_match_pos is not None else hunk["hdr_end"]


def _compact_section_with_priority_hunks(
    label: str,
    sec: str,
    alloc: int,
    line_refs: list[tuple[int, int]],
) -> tuple[str, int] | None:
    """Compact one oversized file section within `alloc`, preserving matched priority hunks plus head & tail.

    Returns `(chunk, matched_hunks_count)` or `None` when no reliable hunk matches (so caller runs the
    existing head+tail algorithm identically).
    """
    header_end, hunks = _parse_section_hunks(sec)
    if not hunks:
        return None
    probe_marker = f"\n... [{len(sec)} chars omitted in {label}] ...\n"
    if header_end > int(alloc * 0.25) or alloc <= header_end + len(probe_marker) + 80:
        return None

    def _range_distance(r_s: int, r_e: int, h_s: int, h_e: int) -> int:
        if r_e < h_s:
            return h_s - r_e
        if r_s > h_e:
            return r_s - h_e
        return 0

    matched_indices: set[int] = set()
    unmatched_refs: list[tuple[int, int]] = []
    for r_s, r_e in line_refs:
        new_hits = [
            hi
            for hi, h in enumerate(hunks)
            if h.get("new_cnt", 1) > 0 and _range_distance(r_s, r_e, h["new_start"], h["new_end"]) == 0
        ]
        if new_hits:
            matched_indices.update(new_hits)
            continue
        old_hits = [
            hi
            for hi, h in enumerate(hunks)
            if h.get("old_cnt", 1) > 0 and _range_distance(r_s, r_e, h["old_start"], h["old_end"]) == 0
        ]
        if old_hits:
            matched_indices.update(old_hits)
            continue
        unmatched_refs.append((r_s, r_e))

    # Bounded proximity fallback for minor line shifts when exact overlap missed
    def _hunk_coord_distance(r_s: int, r_e: int, h: dict[str, int]) -> int:
        dists: list[int] = []
        if h.get("new_cnt", 1) > 0:
            dists.append(_range_distance(r_s, r_e, h["new_start"], h["new_end"]))
        if h.get("old_cnt", 1) > 0:
            dists.append(_range_distance(r_s, r_e, h["old_start"], h["old_end"]))
        return min(dists) if dists else 10**9

    for r_s, r_e in unmatched_refs:
        scored = [(_hunk_coord_distance(r_s, r_e, h), hi) for hi, h in enumerate(hunks)]
        scored.sort(key=lambda t: t[0])
        if scored and scored[0][0] <= _HUNK_NEAR_LINE_TOLERANCE:
            if len(scored) == 1 or scored[0][0] < scored[1][0]:
                matched_indices.add(scored[0][1])

    if not matched_indices:
        return None

    sorted_h_idxs = sorted(matched_indices)
    # Cap matched hunk count if marker overhead alone would crowd out head/tail under very tight budgets
    max_hunks_fit = max(0, (alloc - header_end - 80) // (len(probe_marker) + 80))
    if max_hunks_fit <= 0:
        return None
    if len(sorted_h_idxs) > max_hunks_fit:
        sorted_h_idxs = sorted_h_idxs[:max_hunks_fit]
    # Cap total priority-hunk share at 55% of post-header budget (and reserve gap markers + head/tail room)
    est_hunk_markers = (len(sorted_h_idxs) + 1) * len(probe_marker)
    max_prio_budget = min(
        int((alloc - header_end) * 0.55),
        max(0, alloc - header_end - est_hunk_markers - 60),
    )
    if max_prio_budget < 80:
        return None
    h_lens = [hunks[hi]["end"] - hunks[hi]["start"] for hi in sorted_h_idxs]
    h_caps = [0] * len(sorted_h_idxs)
    rem_p = max_prio_budget
    for pos, idx_k in enumerate(sorted(range(len(sorted_h_idxs)), key=lambda k: h_lens[k])):
        share = rem_p // (len(sorted_h_idxs) - pos)
        take = h_lens[idx_k] if h_lens[idx_k] <= share else share
        h_caps[idx_k] = take
        rem_p = max(0, rem_p - take)

    prio_spans: list[tuple[int, int]] = []
    for idx_k, hi in enumerate(sorted_h_idxs):
        h = hunks[hi]
        cap = h_caps[idx_k]
        h_len = h["end"] - h["start"]
        if h_len <= cap:
            prio_spans.append((h["start"], h["end"]))
        else:
            hdr_len = h["hdr_end"] - h["start"]
            if cap <= hdr_len + 40:
                prio_spans.append((h["start"], min(h["end"], h["start"] + max(40, cap))))
            else:
                focus = _locate_ref_offset_in_hunk(sec, h, line_refs)
                body_cap = cap - hdr_len
                half = body_cap // 2
                win_s = max(h["hdr_end"], focus - half)
                win_e = min(h["end"], win_s + body_cap)
                win_s = max(h["hdr_end"], win_e - body_cap)
                if win_s <= h["hdr_end"] + len(probe_marker):
                    prio_spans.append((h["start"], min(h["end"], h["start"] + cap)))
                else:
                    # Keep hunk header + centered window around cited line within cap
                    win_cap = max(20, body_cap - len(probe_marker))
                    win_s2 = max(h["hdr_end"], focus - (win_cap // 2))
                    win_e2 = min(h["end"], win_s2 + win_cap)
                    win_s2 = max(h["hdr_end"], win_e2 - win_cap)
                    prio_spans.append((h["start"], h["hdr_end"]))
                    prio_spans.append((win_s2, win_e2))

    prio_spans.sort()
    first_prio_s = prio_spans[0][0]
    last_prio_e = prio_spans[-1][1]
    prio_chars = sum(e - s for s, e in prio_spans)
    # Reserve worst-case markers between head, each priority span, and tail
    est_markers = (len(prio_spans) + 1) * len(probe_marker)
    rem_ht = max(0, alloc - header_end - prio_chars - est_markers)

    head_avail = max(0, first_prio_s - header_end)
    tail_avail = max(0, len(sec) - last_prio_e)
    head_want = min(head_avail, int(rem_ht * 0.62))
    tail_want = min(tail_avail, rem_ht - head_want)
    # Reallocate unused tail budget back to head (or vice versa)
    leftover = rem_ht - head_want - tail_want
    if leftover > 0:
        extra_h = min(head_avail - head_want, leftover)
        head_want += extra_h
        leftover -= extra_h
    if leftover > 0:
        extra_t = min(tail_avail - tail_want, leftover)
        tail_want += extra_t

    raw_spans: list[tuple[int, int]] = [(0, header_end + head_want)]
    raw_spans.extend(prio_spans)
    if tail_want > 0:
        raw_spans.append((len(sec) - tail_want, len(sec)))
    raw_spans.sort()

    # Merge overlapping or tiny gaps (smaller than marker length) so we never emit a marker bigger than the gap
    merged: list[list[int]] = []
    for s, e in raw_spans:
        if e <= s:
            continue
        if not merged:
            merged.append([s, e])
        elif s <= merged[-1][1] + len(probe_marker):
            if e > merged[-1][1]:
                merged[-1][1] = e
        else:
            merged.append([s, e])

    parts: list[str] = []
    for i, (s, e) in enumerate(merged):
        if i > 0:
            gap = s - merged[i - 1][1]
            parts.append(f"\n... [{gap} chars omitted in {label}] ...\n")
        parts.append(sec[s:e])
    chunk = "".join(parts)
    if len(chunk) > alloc:
        chunk = chunk[:alloc]
    return chunk, len(matched_indices)


def _norm_rev_diff_path(raw_path: str) -> str:
    """Normalize a diff/finding file path without fuzzy suffix guessing."""
    s = str(raw_path or "").split("\t", 1)[0].strip().strip("`\"'")
    if not s or s in ("/dev/null", "dev/null"):
        return ""
    s = s.replace("\\", "/")
    while s.startswith("./"):
        s = s[2:]
    if s.startswith(("a/", "b/")):
        s = s[2:]
    s = s.lstrip("/")
    return "" if s in ("", "dev/null") else s


def _explain_empty_diff(item: dict, verdict: dict) -> None:
    """Explain a builder stop on the dashboard without changing the recorded verdict."""
    if item.get("failure_reason") != "empty_diff" or not isinstance(verdict, dict):
        return
    turns = verdict.get("debate_transcript")
    if not isinstance(turns, list):
        return
    for turn in reversed(turns):
        if not isinstance(turn, dict) or turn.get("phase") != "builder":
            continue
        report = str(turn.get("summary") or "").lower()
        if "no_change: below_threshold" in report or "no-merge / stop per acceptance gate" in report:
            item["summary"] = "Builder báo mức cải thiện không đạt ngưỡng nghiệm thu. Không giữ bản sửa."
        elif "no_change: present_on_base" in report or "optimization already present on current checkout" in report:
            item["summary"] = "Builder báo mã hiện tại đã có tối ưu này. Không có bản sửa mới."
        return


def _is_critic_test_path(path: str) -> bool:
    """Reuse path_policy test detection plus `*_test.<ext>` convention."""
    norm = _norm_rev_diff_path(path)
    return bool(norm and (is_test_or_verification_path(norm) or _EXTRA_TEST_SUFFIX_RE.search(norm)))


def _parse_diff_section_structure(label: str, sec: str, index: int) -> dict[str, Any]:
    """Parse one unified diff section into header metadata and complete hunks in a single pass."""
    lines = sec.splitlines(keepends=True)
    header_lines: list[str] = []
    hunks: list[dict[str, Any]] = []
    old_path = ""
    new_path = ""
    has_diff_header = False
    is_synthetic_untracked = False
    cur_hunk: dict[str, Any] | None = None
    in_header = True

    def _finish_hunk() -> None:
        nonlocal cur_hunk
        if cur_hunk is None:
            return
        cur_hunk["text"] = "".join(cur_hunk.pop("_lines"))
        cur_hunk["is_state_transition"] = cur_hunk["state_lines"] > 0
        cur_hunk["upstream_truncated"] = (
            cur_hunk["actual_old_lines"] < cur_hunk["old_count"]
            or cur_hunk["actual_new_lines"] < cur_hunk["new_count"]
        )
        hunks.append(cur_hunk)
        cur_hunk = None

    for i, line in enumerate(lines):
        stripped = line.rstrip("\r\n")
        # In unified diffs, hunk body lines start with ' ', '+', '-', or '\\'; column-0 `@@ ... @@` always starts a hunk.
        hm = _UNIFIED_HUNK_HDR_RE.match(stripped)
        if hm:
            in_header = False
            _finish_hunk()
            cur_hunk = {
                "index": len(hunks),
                "header_line": line,
                "_lines": [line],
                "old_start": int(hm.group(1)),
                "old_count": int(hm.group(2)) if hm.group(2) is not None else 1,
                "new_start": int(hm.group(3)),
                "new_count": int(hm.group(4)) if hm.group(4) is not None else 1,
                "actual_old_lines": 0,
                "actual_new_lines": 0,
                "state_lines": 0,
                "is_synthetic_untracked": False,
                "upstream_truncated": False,
            }
            continue
        if in_header:
            header_lines.append(line)
            if stripped.startswith("diff --git "):
                has_diff_header = True
                rest = stripped[11:].strip()
                mid = rest.rfind(" b/")
                if mid != -1:
                    old_path = old_path or _norm_rev_diff_path(rest[:mid])
                    new_path = new_path or _norm_rev_diff_path(rest[mid + 1 :])
            elif stripped.startswith("rename from "):
                old_path = _norm_rev_diff_path(stripped[12:])
            elif stripped.startswith("rename to "):
                new_path = _norm_rev_diff_path(stripped[10:])
            elif stripped.startswith("--- "):
                if stripped == "--- /dev/null" and i == 0:
                    has_diff_header = True
                    is_synthetic_untracked = True
                old_path = "" if stripped == "--- /dev/null" else _norm_rev_diff_path(stripped[4:])
            elif stripped.startswith("+++ "):
                new_path = "" if stripped == "+++ /dev/null" else _norm_rev_diff_path(stripped[4:])
                if is_synthetic_untracked:
                    next_s = lines[i + 1].rstrip("\r\n") if (i + 1) < len(lines) else ""
                    if not _UNIFIED_HUNK_HDR_RE.match(next_s):
                        body_lines = lines[i + 1 :]
                        if body_lines:
                            st_lines = sum(1 for bl in body_lines if _STATE_TRANSITION_LINE_RE.match(bl))
                            hunks.append({
                                "index": 0,
                                "header_line": "",
                                "text": "".join(body_lines),
                                "old_start": 0,
                                "old_count": 0,
                                "new_start": 1,
                                "new_count": len(body_lines),
                                "actual_old_lines": 0,
                                "actual_new_lines": len(body_lines),
                                "state_lines": st_lines,
                                "is_state_transition": st_lines > 0,
                                "is_synthetic_untracked": True,
                                "upstream_truncated": False,
                            })
                        break
            continue
        if cur_hunk is not None:
            cur_hunk["_lines"].append(line)
            if line.startswith("-"):
                cur_hunk["actual_old_lines"] += 1
            elif line.startswith("+"):
                cur_hunk["actual_new_lines"] += 1
            elif line.startswith("\\"):
                pass
            elif line.startswith(" ") or (
                stripped == ""
                and cur_hunk["actual_old_lines"] < cur_hunk["old_count"]
                and cur_hunk["actual_new_lines"] < cur_hunk["new_count"]
            ):
                cur_hunk["actual_old_lines"] += 1
                cur_hunk["actual_new_lines"] += 1
            if _STATE_TRANSITION_LINE_RE.match(stripped):
                cur_hunk["state_lines"] += 1

    _finish_hunk()
    norm_lbl = _norm_rev_diff_path(label)
    if not old_path and not new_path and norm_lbl:
        new_path = norm_lbl
    display_path = new_path or old_path or norm_lbl or label
    return {
        "index": index,
        "label": label,
        "display_path": display_path,
        "old_path": old_path,
        "new_path": new_path,
        "raw_text": sec,
        "header_text": "".join(header_lines),
        "has_diff_header": has_diff_header,
        "is_test": _is_critic_test_path(display_path),
        "is_untracked_no_hunk": is_synthetic_untracked and bool(hunks and hunks[0].get("is_synthetic_untracked")),
        "has_upstream_truncated_hunk": any(h.get("upstream_truncated") for h in hunks),
        "hunks": hunks,
    }


def _extract_open_finding_targets(
    prior_findings: list[Any] | None,
    known_paths: set[str],
) -> tuple[dict[str, list[tuple[int, int]]], set[str], set[str]]:
    """Extract exact-path & grounded line-range targets from open prior findings in O(F)."""
    if not prior_findings or not known_paths:
        return {}, set(), set()
    exact_ranges: dict[str, list[tuple[int, int]]] = {}
    file_level_paths: set[str] = set()
    all_paths: set[str] = set()
    extless_paths = {p for p in known_paths if "." not in p.rsplit("/", 1)[-1]}

    for item in prior_findings:
        blobs: list[str] = []
        if isinstance(item, dict):
            if str(item.get("status") or "open").strip().lower() == "fixed":
                continue
            for key in ("text", "evidence", "fix"):
                val = str(item.get(key) or "").strip()
                if val:
                    blobs.append(val[:2000])
        else:
            val = str(item or "").strip()
            if val:
                blobs.append(val[:2000])
        for blob in blobs:
            for m in _FINDING_PATH_LOC_RE.finditer(blob):
                cand = _norm_rev_diff_path(m.group(1))
                if not cand or cand not in known_paths:
                    continue
                all_paths.add(cand)
                s_ln = m.group(2) or m.group(4)
                e_ln = m.group(3) or m.group(5)
                if s_ln:
                    lo = int(s_ln)
                    hi = int(e_ln) if e_ln else lo
                    if hi < lo:
                        lo, hi = hi, lo
                    exact_ranges.setdefault(cand, []).append((lo, hi))
                else:
                    file_level_paths.add(cand)
            if extless_paths:
                for ep in extless_paths:
                    em = re.search(
                        rf"(?<![A-Za-z0-9_./\\-]){re.escape(ep)}(?:(?::|#L?)(\d+)(?:\s*[-–]\s*L?(\d+))?)?(?![A-Za-z0-9_./\\-])",
                        blob,
                    )
                    if em:
                        all_paths.add(ep)
                        if em.group(1):
                            lo = int(em.group(1))
                            hi = int(em.group(2)) if em.group(2) else lo
                            exact_ranges.setdefault(ep, []).append((min(lo, hi), max(lo, hi)))
                        else:
                            file_level_paths.add(ep)
    return exact_ranges, file_level_paths, all_paths


def _hunk_span_anchors(start: int, count: int, ranges: list[tuple[int, int]]) -> list[int]:
    """Return anchor lines inside `[start, start+count-1]` that overlap `ranges`."""
    if not ranges:
        return []
    if count > 0:
        h_lo, h_hi = start, start + count - 1
    elif start > 0:
        h_lo, h_hi = start, start
    else:
        return []
    anchors: list[int] = []
    for lo, hi in ranges:
        if not (hi < h_lo or lo > h_hi):
            anchors.append(max(lo, h_lo))
    return anchors


def _format_upstream_partial_hunk(hunk: dict[str, Any], label: str) -> str:
    """Append an explicit PARTIAL marker to a hunk already truncated by upstream diff limits."""
    txt = hunk["text"]
    if txt and not txt.endswith("\n"):
        txt += "\n"
    if hunk.get("is_synthetic_untracked"):
        marker = f"... [PARTIAL HUNK in {label}: upstream truncated] ...\n"
    else:
        exp_old = int(hunk.get("old_count") or 0)
        exp_new = int(hunk.get("new_count") or 0)
        act_old = int(hunk.get("actual_old_lines") or 0)
        act_new = int(hunk.get("actual_new_lines") or 0)
        marker = (
            f"... [PARTIAL HUNK in {label}: upstream truncated "
            f"(got -{act_old}/+{act_new}, expected -{exp_old}/+{exp_new} lines)] ...\n"
        )
    return txt + marker


def _slice_oversized_hunk(
    hunk: dict[str, Any],
    budget: int,
    *,
    label: str,
    anchor_lines: list[int] | None = None,
    use_old_coords: bool = False,
) -> str:
    """Slice an oversized hunk cleanly on line boundaries with explicit PARTIAL markers."""
    is_up_trunc = bool(hunk.get("upstream_truncated"))
    text = hunk["text"]
    base_text = _format_upstream_partial_hunk(hunk, label) if is_up_trunc else text
    if len(base_text) <= budget:
        return base_text
    if budget <= 0:
        return ""
    if budget < 48:
        return "[PARTIAL HUNK]"[:budget]

    hdr = hunk.get("header_line") or ""
    body_text = text[len(hdr) :] if hdr and text.startswith(hdr) else text
    body_lines = body_text.splitlines(keepends=True)
    if len(hdr) + 44 > budget:
        tag = " ... [PARTIAL HUNK]\n"
        keep_h = max(0, budget - len(tag))
        return (hdr[:keep_h] + tag)[:budget]

    rem = budget - len(hdr)
    up_tail_m = f"... [PARTIAL HUNK in {label}: upstream truncated] ...\n" if is_up_trunc else ""
    if anchor_lines and body_lines:
        target = anchor_lines[0]
        anchor_idx = -1
        best_dist = 10**9
        old_ln = int(hunk.get("old_start") or 1)
        new_ln = int(hunk.get("new_start") or 1)
        for idx, bl in enumerate(body_lines):
            if bl.startswith("\\"):
                continue
            if bl.startswith("-"):
                consumes_old, consumes_new = True, False
            elif bl.startswith("+"):
                consumes_old, consumes_new = False, True
            else:
                consumes_old, consumes_new = True, True
            if (use_old_coords and consumes_old) or ((not use_old_coords) and consumes_new):
                cur_ln = old_ln if use_old_coords else new_ln
                dist = abs(cur_ln - target)
                if dist < best_dist:
                    best_dist = dist
                    anchor_idx = idx
            if consumes_old:
                old_ln += 1
            if consumes_new:
                new_ln += 1

        if anchor_idx >= 0:
            top_probe = f"... [PARTIAL HUNK in {label}: {len(text)} chars omitted before finding] ...\n"
            bot_probe = f"... [PARTIAL HUNK in {label}: {len(text)} chars omitted after finding] ...\n"
            lo_idx = anchor_idx
            hi_idx = anchor_idx + 1
            win_chars = len(body_lines[anchor_idx])
            init_top = len(top_probe) if lo_idx > 0 else 0
            init_bot = (len(bot_probe) + 1) if hi_idx < len(body_lines) else ((len(up_tail_m) + 1) if up_tail_m else 0)
            if win_chars + init_top + init_bot <= rem:
                while lo_idx > 0 or hi_idx < len(body_lines):
                    progressed = False
                    if lo_idx > 0:
                        need_top = len(top_probe) if (lo_idx - 1) > 0 else 0
                        need_bot = (
                            (len(bot_probe) + 1)
                            if hi_idx < len(body_lines)
                            else ((len(up_tail_m) + 1) if up_tail_m else 0)
                        )
                        cand = win_chars + len(body_lines[lo_idx - 1])
                        if cand + need_top + need_bot <= rem:
                            lo_idx -= 1
                            win_chars = cand
                            progressed = True
                    if hi_idx < len(body_lines):
                        need_top = len(top_probe) if lo_idx > 0 else 0
                        need_bot = (
                            (len(bot_probe) + 1)
                            if (hi_idx + 1) < len(body_lines)
                            else ((len(up_tail_m) + 1) if up_tail_m else 0)
                        )
                        cand = win_chars + len(body_lines[hi_idx])
                        if cand + need_top + need_bot <= rem:
                            win_chars = cand
                            hi_idx += 1
                            progressed = True
                    if not progressed:
                        break
                om_before = sum(len(x) for x in body_lines[:lo_idx])
                om_after = sum(len(x) for x in body_lines[hi_idx:])
                top_m = f"... [PARTIAL HUNK in {label}: {om_before} chars omitted before finding] ...\n" if om_before > 0 else ""
                if om_after > 0:
                    bot_m = f"... [PARTIAL HUNK in {label}: {om_after} chars omitted after finding] ...\n"
                elif up_tail_m:
                    bot_m = up_tail_m
                else:
                    bot_m = ""
                mid = "".join(body_lines[lo_idx:hi_idx])
                if bot_m and mid and not mid.endswith("\n"):
                    bot_m = "\n" + bot_m
                out = hdr + top_m + mid + bot_m
                if len(out) <= budget:
                    return out

    probe = f"... [PARTIAL HUNK in {label}: {len(text)} chars omitted] ...\n"
    up_extra = (len(up_tail_m) + 1) if up_tail_m else 0
    if rem <= len(probe) + up_extra + 24:
        suffix = " (upstream truncated)" if is_up_trunc else ""
        return (hdr + f"... [PARTIAL HUNK in {label}: {len(body_text)} chars omitted{suffix}] ...\n")[:budget]

    avail = rem - len(probe) - up_extra - 1
    head_cap = max(20, int(avail * 0.62))
    tail_cap = max(0, avail - head_cap)
    head_parts: list[str] = []
    head_used = 0
    head_end = 0
    for idx, bl in enumerate(body_lines):
        if head_used + len(bl) > head_cap:
            break
        head_parts.append(bl)
        head_used += len(bl)
        head_end = idx + 1

    tail_parts: list[str] = []
    tail_used = 0
    tail_start = len(body_lines)
    for idx in range(len(body_lines) - 1, head_end - 1, -1):
        bl = body_lines[idx]
        if tail_used + len(bl) > tail_cap:
            break
        tail_parts.append(bl)
        tail_used += len(bl)
        tail_start = idx
    tail_parts.reverse()

    if not head_parts and not tail_parts:
        h_s = body_text[:head_cap]
        t_s = body_text[-tail_cap:] if tail_cap > 0 else ""
        om = max(1, len(body_text) - len(h_s) - len(t_s))
        mid_m = f"\n... [PARTIAL HUNK in {label}: {om} chars omitted] ...\n"
        end_m = (("\n" + up_tail_m) if (up_tail_m and t_s and not t_s.endswith("\n")) else up_tail_m)
        out = hdr + h_s + mid_m + t_s + end_m
        if len(out) > budget:
            trim = len(out) - budget
            if len(t_s) >= trim:
                t_s = t_s[trim:]
            else:
                h_s = h_s[: max(0, len(h_s) - (trim - len(t_s)))]
                t_s = ""
            om = max(1, len(body_text) - len(h_s) - len(t_s))
            end_m = (("\n" + up_tail_m) if (up_tail_m and t_s and not t_s.endswith("\n")) else up_tail_m)
            out = (hdr + h_s + f"\n... [PARTIAL HUNK in {label}: {om} chars omitted] ...\n" + t_s + end_m)[:budget]
        return out

    om = max(1, len(body_text) - head_used - tail_used)
    h_str = "".join(head_parts)
    t_str = "".join(tail_parts)
    mid_m = f"... [PARTIAL HUNK in {label}: {om} chars omitted] ...\n"
    if h_str and not h_str.endswith("\n"):
        mid_m = "\n" + mid_m
    end_m = (("\n" + up_tail_m) if (up_tail_m and t_str and not t_str.endswith("\n")) else up_tail_m)
    out = hdr + h_str + mid_m + t_str + end_m
    return out if len(out) <= budget else (hdr + h_str + f"\n... [PARTIAL HUNK in {label}: {om} chars omitted] ...\n" + up_tail_m)[:budget]


def _compact_test_section(
    sec: dict[str, Any],
    budget: int,
    *,
    exact_finding_hunks: set[int] | None = None,
    anchor_by_hunk: dict[int, list[int]] | None = None,
    use_old_by_hunk: dict[int, bool] | None = None,
    use_old_coords: bool = False,
    include_context: bool = False,
    force_compact: bool = False,
) -> str:
    """Compact a test diff while preserving test names, assertions, and explicit PARTIAL markers."""
    raw = sec["raw_text"]
    has_up_trunc = bool(sec.get("has_upstream_truncated_hunk"))
    if not force_compact and not has_up_trunc and len(raw) <= budget:
        return raw
    hdr = sec["header_text"]
    label = sec["label"]
    if budget <= len(hdr) + 32:
        tag = f"... [PARTIAL test diff in {label}] ...\n"
        if len(hdr) + len(tag) <= budget:
            return hdr + tag
        return (hdr[: max(0, budget - 16)] + "[PARTIAL test]")[:budget]

    exact_set = exact_finding_hunks or set()
    anchors_map = anchor_by_hunk or {}
    old_map = use_old_by_hunk or {}
    rem = budget - len(hdr)
    out_parts: list[str] = [hdr]
    used = len(hdr)
    trailing_probe = f"... [PARTIAL test diff in {label}: 999999 more line(s) omitted] ...\n"

    # First reserve any exact-finding hunks inside this test file (shortest-first so small findings fit complete)
    hunks = sec["hunks"]
    hunk_outputs: dict[int, str] = {}
    if exact_set:
        exact_hunks_list = [h for h in hunks if h["index"] in exact_set]
        has_other_hunks = len(exact_hunks_list) < len(hunks)
        other_reserve = min(320, int(rem * 0.20)) if has_other_hunks else 0
        exact_rem = max(200, rem - other_reserve)
        for pos_e, eh in enumerate(sorted(exact_hunks_list, key=lambda x: len(x["text"]))):
            hi = eh["index"]
            h_use_old = old_map.get(hi, use_old_coords)
            share_e = max(160, exact_rem // (len(exact_hunks_list) - pos_e))
            alloc_e = min(share_e, exact_rem)
            base_txt = _format_upstream_partial_hunk(eh, label) if eh.get("upstream_truncated") else eh["text"]
            if len(base_txt) <= alloc_e:
                piece = base_txt
            else:
                piece = _slice_oversized_hunk(
                    eh, alloc_e, label=label, anchor_lines=anchors_map.get(hi), use_old_coords=h_use_old
                )
            hunk_outputs[hi] = piece
            exact_rem = max(0, exact_rem - len(piece))

    exact_reserved = sum(len(v) for v in hunk_outputs.values())
    rem_for_digest = max(0, budget - len(hdr) - exact_reserved)

    # Walk hunks in order and keep test names + assertions (plus multi-line assertion continuations)
    total_lines_remaining = sum(len(h["text"].splitlines()) for h in hunks if h["index"] not in hunk_outputs)
    digest_used = 0
    budget_exhausted = False
    any_omitted = False

    for h in hunks:
        hi = h["index"]
        if hi in hunk_outputs:
            piece = hunk_outputs[hi]
            if used + len(piece) <= budget:
                out_parts.append(piece)
                used += len(piece)
            if piece != h["text"]:
                any_omitted = True
            continue

        h_lines = h["text"].splitlines(keepends=True)
        if budget_exhausted:
            any_omitted = True
            continue

        # Identify essential test lines in a single linear pass
        keep_flags = [False] * len(h_lines)
        cont_left = 0
        open_delims = 0
        for li, ln in enumerate(h_lines):
            st = ln.rstrip("\r\n")
            if li == 0 and h.get("header_line"):
                keep_flags[li] = True
                cont_left = 0
                open_delims = 0
                continue
            if _TEST_EVIDENCE_LINE_RE.match(st):
                keep_flags[li] = True
                delta = (st.count("(") + st.count("[")) - (st.count(")") + st.count("]"))
                open_delims = max(0, delta)
                cont_left = 3 if open_delims > 0 else 0
            elif cont_left > 0 and st.startswith(("+", "-")) and len(ln) <= 180:
                keep_flags[li] = True
                open_delims = max(0, open_delims + (st.count("(") + st.count("[")) - (st.count(")") + st.count("]")))
                cont_left = (cont_left - 1) if open_delims > 0 else 0
            else:
                cont_left = 0
                open_delims = 0

        if include_context:
            # Allow 1 short line around kept assertions when extra budget is available
            extra_idx: list[int] = []
            for li, kf in enumerate(keep_flags):
                if kf and not (li == 0 and h.get("header_line")):
                    for nb in (li - 1, li + 1):
                        if 0 <= nb < len(h_lines) and not keep_flags[nb] and len(h_lines[nb]) <= 120:
                            extra_idx.append(nb)
            for nb in extra_idx:
                keep_flags[nb] = True

        has_any_evidence = any(keep_flags[li] for li in range(1 if h.get("header_line") else 0, len(h_lines)))
        if not has_any_evidence:
            # Pure fixture hunk: keep only header + 1-2 brief lines + PARTIAL fixture marker
            preview_count = 3 if h.get("header_line") else 2
            preview_lines = h_lines[:preview_count]
            om_lines = max(0, len(h_lines) - len(preview_lines))
            chunk = "".join(
                (pl if len(pl) <= 160 else pl[:140] + " ... [PARTIAL]\n") for pl in preview_lines
            )
            if om_lines > 0 or h.get("upstream_truncated"):
                any_omitted = True
                if chunk and not chunk.endswith("\n"):
                    chunk += "\n"
                if om_lines > 0:
                    chunk += f"... [PARTIAL test diff in {label}: {om_lines} fixture/body line(s) omitted] ...\n"
                if h.get("upstream_truncated"):
                    chunk += f"... [PARTIAL test diff in {label}: upstream truncated] ...\n"
            if digest_used + len(chunk) + len(trailing_probe) <= rem_for_digest and used + len(chunk) <= budget:
                out_parts.append(chunk)
                used += len(chunk)
                digest_used += len(chunk)
                total_lines_remaining = max(0, total_lines_remaining - len(h_lines))
            else:
                budget_exhausted = True
                any_omitted = True
            continue

        omitted_run = 0
        for li, ln in enumerate(h_lines):
            total_lines_remaining = max(0, total_lines_remaining - 1)
            if not keep_flags[li]:
                omitted_run += 1
                any_omitted = True
                continue
            cand = ln if len(ln) <= 240 else (ln[:200] + " ... [PARTIAL line]\n")
            if len(ln) > 240:
                any_omitted = True
            if not cand.endswith("\n"):
                cand += "\n"
            om_marker = (
                f"... [PARTIAL test diff in {label}: {omitted_run} fixture/body line(s) omitted] ...\n"
                if omitted_run > 0
                else ""
            )
            need = len(om_marker) + len(cand)
            reserve_tail = len(trailing_probe) if total_lines_remaining > 0 else 0
            if digest_used + need + reserve_tail > rem_for_digest or used + need + reserve_tail > budget:
                total_lines_remaining += omitted_run + 1
                budget_exhausted = True
                any_omitted = True
                break
            if om_marker:
                out_parts.append(om_marker)
                used += len(om_marker)
                digest_used += len(om_marker)
                omitted_run = 0
            out_parts.append(cand)
            used += len(cand)
            digest_used += len(cand)

        if not budget_exhausted and omitted_run > 0:
            om_marker = f"... [PARTIAL test diff in {label}: {omitted_run} fixture/body line(s) omitted] ...\n"
            if used + len(om_marker) <= budget:
                out_parts.append(om_marker)
                used += len(om_marker)
                digest_used += len(om_marker)

        if not budget_exhausted and h.get("upstream_truncated"):
            any_omitted = True
            up_m = f"... [PARTIAL test diff in {label}: upstream truncated] ...\n"
            if used + len(up_m) <= budget:
                out_parts.append(up_m)
                used += len(up_m)
                digest_used += len(up_m)

    if budget_exhausted and total_lines_remaining > 0:
        end_m = f"... [PARTIAL test diff in {label}: {total_lines_remaining} more line(s) omitted] ...\n"
        if used + len(end_m) <= budget:
            out_parts.append(end_m)

    if not any_omitted and not budget_exhausted and not has_up_trunc and len(raw) <= budget:
        return raw

    out = "".join(out_parts)
    if len(out) > budget:
        out = out[:budget]
    return out


def _render_prod_section(
    sec: dict[str, Any],
    selected_indices: set[int],
    partial_overrides: dict[int, str],
) -> str:
    """Render a diff section preserving monotonic hunk order and explicit omission/PARTIAL markers."""
    hunks = sec["hunks"]
    if not hunks:
        return sec["raw_text"]
    has_upstream_partial = any(h.get("upstream_truncated") for h in hunks)
    if len(selected_indices) == len(hunks) and not partial_overrides and not has_upstream_partial:
        return sec["raw_text"]
    parts: list[str] = [sec["header_text"]]
    label = sec["label"]
    om_hunks = 0
    om_chars = 0

    def _flush_omitted() -> None:
        nonlocal om_hunks, om_chars
        if om_hunks > 0:
            if parts and parts[-1] and not parts[-1].endswith("\n"):
                parts.append("\n")
            parts.append(f"... [{om_hunks} hunk(s), {om_chars} chars omitted in {label}] ...\n")
            om_hunks = 0
            om_chars = 0

    for h in hunks:
        hi = h["index"]
        if hi in selected_indices:
            _flush_omitted()
            if hi in partial_overrides:
                parts.append(partial_overrides[hi])
            elif h.get("upstream_truncated"):
                parts.append(_format_upstream_partial_hunk(h, label))
            else:
                parts.append(h["text"])
        else:
            om_hunks += 1
            om_chars += len(h["text"])
    _flush_omitted()
    return "".join(parts)


def _format_revision_diff_pack(
    sections: list[tuple[str, str]],
    *,
    limit: int,
    total_chars: int,
    prior_findings: list[Any] | None = None,
    coordinate_space: str = "cumulative",
    upstream_truncated: bool = False,
    upstream_truncated_files: list[str] | None = None,
) -> tuple[str, dict[str, Any]] | None:
    """Prioritize open prior-finding locations & complete production state-transition hunks before test fixtures.

    Returns `None` if no recognizable unified diff structure exists so the caller falls back cleanly.
    """
    parsed = [_parse_diff_section_structure(lbl, sec, idx) for idx, (lbl, sec) in enumerate(sections)]
    if not any(s["hunks"] or s["has_diff_header"] for s in parsed):
        return None

    upstream_tf_norm = {_norm_rev_diff_path(tf) for tf in (upstream_truncated_files or []) if _norm_rev_diff_path(tf)}
    if upstream_truncated and parsed:
        last_sec = parsed[-1]
        if last_sec["hunks"] and not last_sec["hunks"][-1]["text"].endswith("\n"):
            last_sec["hunks"][-1]["upstream_truncated"] = True
    for s in parsed:
        if upstream_tf_norm and (
            _norm_rev_diff_path(s["label"]) in upstream_tf_norm
            or s["new_path"] in upstream_tf_norm
            or s["old_path"] in upstream_tf_norm
        ):
            if s["hunks"]:
                s["hunks"][-1]["upstream_truncated"] = True
        s["has_upstream_truncated_hunk"] = any(h.get("upstream_truncated") for h in s["hunks"])
    effective_upstream_truncated = upstream_truncated or any(s["has_upstream_truncated_hunk"] for s in parsed)

    known_paths: set[str] = set()
    for s in parsed:
        if s["new_path"]:
            known_paths.add(s["new_path"])
        if s["old_path"]:
            known_paths.add(s["old_path"])

    exact_ranges, file_level_paths, all_finding_paths = _extract_open_finding_targets(prior_findings, known_paths)
    is_incremental = coordinate_space == "incremental"
    matched_ranges_by_path: dict[str, set[tuple[int, int]]] = {}
    exact_hunks_by_sec: dict[int, set[int]] = {}
    anchors_by_sec: dict[int, dict[int, list[int]]] = {}
    use_old_by_sec: dict[int, bool] = {}
    use_old_by_hunk_by_sec: dict[int, dict[int, bool]] = {}

    for s in parsed:
        si = s["index"]
        np_ = s["new_path"]
        op_ = s["old_path"]
        s["is_finding_file"] = bool((np_ and np_ in all_finding_paths) or (op_ and op_ in all_finding_paths))
        s["is_file_level_finding"] = bool((np_ and np_ in file_level_paths) or (op_ and op_ in file_level_paths))
        sec_use_old = is_incremental and bool(op_)
        if not is_incremental and (not np_ or (op_ and op_ != np_ and op_ in exact_ranges and np_ not in exact_ranges)):
            sec_use_old = True
        use_old_by_sec[si] = sec_use_old
        for h in s["hunks"]:
            is_up_h = bool(h.get("upstream_truncated"))
            eff_old_count = int(h.get("actual_old_lines") or 0) if is_up_h else int(h["old_count"])
            eff_new_count = int(h.get("actual_new_lines") or 0) if is_up_h else int(h["new_count"])
            anchors: list[int] = []
            anchor_use_old = sec_use_old
            if is_incremental:
                if op_ and op_ in exact_ranges and (eff_old_count > 0 or not is_up_h):
                    anchors = _hunk_span_anchors(h["old_start"], eff_old_count, exact_ranges[op_])
                    anchor_use_old = True
                    for r in exact_ranges[op_]:
                        if _hunk_span_anchors(h["old_start"], eff_old_count, [r]):
                            matched_ranges_by_path.setdefault(op_, set()).add(r)
                elif not op_ and np_ and np_ in exact_ranges and (eff_new_count > 0 or not is_up_h):
                    anchors = _hunk_span_anchors(h["new_start"], eff_new_count, exact_ranges[np_])
                    anchor_use_old = False
                    for r in exact_ranges[np_]:
                        if _hunk_span_anchors(h["new_start"], eff_new_count, [r]):
                            matched_ranges_by_path.setdefault(np_, set()).add(r)
            else:
                if np_ and np_ in exact_ranges and eff_new_count > 0:
                    anchors = _hunk_span_anchors(h["new_start"], eff_new_count, exact_ranges[np_])
                    anchor_use_old = False
                    for r in exact_ranges[np_]:
                        if _hunk_span_anchors(h["new_start"], eff_new_count, [r]):
                            matched_ranges_by_path.setdefault(np_, set()).add(r)
                if not anchors and op_ and op_ in exact_ranges and eff_old_count > 0 and (
                    h["new_count"] == 0 or op_ != np_
                ):
                    anchors = _hunk_span_anchors(h["old_start"], eff_old_count, exact_ranges[op_])
                    anchor_use_old = True
                    for r in exact_ranges[op_]:
                        if _hunk_span_anchors(h["old_start"], eff_old_count, [r]):
                            matched_ranges_by_path.setdefault(op_, set()).add(r)
            h["exact_finding_match"] = bool(anchors)
            h["anchor_lines"] = anchors
            h["anchor_use_old"] = anchor_use_old
            use_old_by_hunk_by_sec.setdefault(si, {})[h["index"]] = anchor_use_old
            if anchors:
                exact_hunks_by_sec.setdefault(si, set()).add(h["index"])
                anchors_by_sec.setdefault(si, {})[h["index"]] = anchors

    unmatched_locations: list[str] = []
    for p, rlist in exact_ranges.items():
        matched_set = matched_ranges_by_path.get(p) or set()
        for lo, hi in rlist:
            if (lo, hi) not in matched_set:
                unmatched_locations.append(f"{p}:{lo}" if lo == hi else f"{p}:{lo}-{hi}")

    n = len(parsed)
    sep = "\n"
    sep_total = len(sep) * max(0, n - 1)
    avail = max(0, limit - sep_total)

    selected: dict[int, set[int]] = {i: set() for i in range(n)}
    partials: dict[int, dict[int, str]] = {i: {} for i in range(n)}
    current_rendered: list[str] = [_render_prod_section(s, set(), {}) for s in parsed]
    used = sum(len(r) for r in current_rendered)
    omitted_extra_files = 0
    dropped_indices: set[int] = set()

    # If even minimal headers exceed budget (e.g., dozens of files under tiny cap), drop lowest-priority sections cleanly
    if used > avail:
        drop_order = sorted(
            range(n),
            key=lambda i: (
                0 if parsed[i]["is_test"] else 1,
                0 if not parsed[i]["is_finding_file"] else 1,
                -len(current_rendered[i]),
            ),
        )
        footer_reserve = 64
        for idx_d in drop_order:
            if used + (footer_reserve if omitted_extra_files > 0 else 0) <= avail:
                break
            used -= len(current_rendered[idx_d])
            current_rendered[idx_d] = ""
            dropped_indices.add(idx_d)
            omitted_extra_files += 1
            avail = max(0, limit - len(sep) * max(0, (n - omitted_extra_files) - 1))
        if omitted_extra_files > 0:
            avail = max(0, avail - footer_reserve)

    remaining = max(0, avail - used)
    locked_full: set[int] = set(dropped_indices)
    for i, s in enumerate(parsed):
        if i not in dropped_indices and not s["hunks"]:
            locked_full.add(i)

    def _allocate_oversized_prod_hunks(items: list[tuple[int, int]], pool_budget: int) -> None:
        nonlocal remaining
        if not items or pool_budget < 180 or remaining < 180:
            return
        pool = min(pool_budget, remaining)
        for pos_o, (si, hi) in enumerate(items):
            if pool < 180 or remaining < 180:
                break
            s = parsed[si]
            if hi in selected[si]:
                continue
            h = s["hunks"][hi]
            share = max(180, pool // (len(items) - pos_o))
            alloc_pool = min(share, pool, remaining)
            trial_sel = selected[si] | {hi}
            probe_partials = {**partials[si], hi: ""}
            overhead = len(_render_prod_section(s, trial_sel, probe_partials))
            hunk_budget = alloc_pool + len(current_rendered[si]) - overhead
            if hunk_budget < 160:
                continue
            sliced = _slice_oversized_hunk(
                h,
                hunk_budget,
                label=s["label"],
                anchor_lines=h.get("anchor_lines"),
                use_old_coords=h.get("anchor_use_old", use_old_by_sec.get(si, False)),
            )
            trial_partials = {**partials[si], hi: sliced}
            trial_str = _render_prod_section(s, trial_sel, trial_partials)
            delta = len(trial_str) - len(current_rendered[si])
            if delta <= remaining and delta <= pool:
                selected[si] = trial_sel
                partials[si] = trial_partials
                current_rendered[si] = trial_str
                remaining -= delta
                pool -= max(0, delta)

    # 1. Estimate compact floor reserves for small production files & stripped test evidence (NO budget spent yet)
    small_thresh = min(1200, max(350, avail // max(4, n + 1)))
    small_prod_candidates = sorted(
        [
            s
            for s in parsed
            if not s["is_test"] and s["index"] not in locked_full and len(s["raw_text"]) <= small_thresh
        ],
        key=lambda s: (0 if s["is_finding_file"] else 1, len(s["raw_text"]), s["index"]),
    )
    small_prod_reserve = min(
        int(avail * 0.20),
        sum(
            max(0, len(_render_prod_section(s, {h["index"] for h in s["hunks"]}, {})) - len(current_rendered[s["index"]]))
            for s in small_prod_candidates
        ),
    )
    non_finding_tests = [
        s
        for s in parsed
        if s["is_test"]
        and s["index"] not in locked_full
        and s["hunks"]
        and s["index"] not in exact_hunks_by_sec
    ]
    compact_test_reserve = 0
    if non_finding_tests:
        est_cap = int(avail * 0.18)
        per_est = max(240, est_cap // len(non_finding_tests))
        for ts in non_finding_tests:
            tsi = ts["index"]
            preview = _compact_test_section(
                ts,
                len(current_rendered[tsi]) + per_est,
                use_old_by_hunk=use_old_by_hunk_by_sec.get(tsi),
                use_old_coords=use_old_by_sec.get(tsi, False),
                force_compact=True,
            )
            compact_test_reserve += max(0, len(preview) - len(current_rendered[tsi]))
        compact_test_reserve = min(est_cap, compact_test_reserve)

    # 2. Tier 0 (EXACT FINDING HUNKS — highest priority, BEFORE test fixtures & lower-tier production hunks)
    tier0_prod_hunks: list[tuple[int, int, int, int]] = []
    tier0_test_secs: list[int] = []
    for s in parsed:
        si = s["index"]
        if si in locked_full or not s["hunks"]:
            continue
        if s["is_test"]:
            if si in exact_hunks_by_sec:
                tier0_test_secs.append(si)
        else:
            for h in s["hunks"]:
                if h["exact_finding_match"]:
                    tier0_prod_hunks.append((1 if h.get("upstream_truncated") else 0, len(h["text"]), si, h["index"]))
    tier0_prod_hunks.sort()

    tier0_oversized_prod: list[tuple[int, int]] = []
    for _up, _hlen, si, hi in tier0_prod_hunks:
        s = parsed[si]
        if hi in selected[si]:
            continue
        trial_sel = selected[si] | {hi}
        trial_str = _render_prod_section(s, trial_sel, partials[si])
        delta = len(trial_str) - len(current_rendered[si])
        if delta <= remaining:
            selected[si] = trial_sel
            current_rendered[si] = trial_str
            remaining -= delta
        else:
            tier0_oversized_prod.append((si, hi))

    tier0_test_handled: set[int] = set()
    tier0_oversized_test: list[int] = []
    for si in tier0_test_secs:
        s = parsed[si]
        ex_set = exact_hunks_by_sec.get(si) or set()
        need_exact = sum(
            len(_format_upstream_partial_hunk(s["hunks"][hi], s["label"]) if s["hunks"][hi].get("upstream_truncated") else s["hunks"][hi]["text"])
            for hi in ex_set
        )
        target_b = len(s["header_text"]) + need_exact + 400
        compact = _compact_test_section(
            s,
            target_b,
            exact_finding_hunks=ex_set,
            anchor_by_hunk=anchors_by_sec.get(si),
            use_old_by_hunk=use_old_by_hunk_by_sec.get(si),
            use_old_coords=use_old_by_sec.get(si, False),
            force_compact=True,
        )
        delta = len(compact) - len(current_rendered[si])
        if delta <= remaining:
            current_rendered[si] = compact
            remaining -= delta
            tier0_test_handled.add(si)
            if compact == s["raw_text"] and not s["has_upstream_truncated_hunk"]:
                selected[si] = {hk["index"] for hk in s["hunks"]}
                locked_full.add(si)
        else:
            tier0_oversized_test.append(si)

    # Immediately allocate anchor-centered PARTIAL fragments for any oversized Tier 0 findings BEFORE lower tiers
    total_ov_t0 = len(tier0_oversized_prod) + len(tier0_oversized_test)
    if total_ov_t0 > 0 and remaining >= 180:
        floor_reserve = min(small_prod_reserve + compact_test_reserve, int(remaining * 0.25)) if remaining >= 600 else 0
        tier0_pool = max(180, remaining - floor_reserve)
        prod_pool = (
            tier0_pool
            if not tier0_oversized_test
            else max(180, (tier0_pool * len(tier0_oversized_prod)) // total_ov_t0)
        )
        if tier0_oversized_prod:
            _allocate_oversized_prod_hunks(tier0_oversized_prod, prod_pool)
        if tier0_oversized_test and remaining >= 180:
            test_pool = max(0, remaining - floor_reserve)
            for pos_t, si in enumerate(tier0_oversized_test):
                if test_pool < 180 or remaining < 180:
                    break
                s = parsed[si]
                share = max(180, test_pool // (len(tier0_oversized_test) - pos_t))
                target_b = len(current_rendered[si]) + min(share, test_pool, remaining)
                compact = _compact_test_section(
                    s,
                    target_b,
                    exact_finding_hunks=exact_hunks_by_sec.get(si),
                    anchor_by_hunk=anchors_by_sec.get(si),
                    use_old_by_hunk=use_old_by_hunk_by_sec.get(si),
                    use_old_coords=use_old_by_sec.get(si, False),
                    force_compact=True,
                )
                delta = len(compact) - len(current_rendered[si])
                if delta <= remaining and compact != current_rendered[si]:
                    current_rendered[si] = compact
                    remaining -= delta
                    test_pool -= max(0, delta)
                    tier0_test_handled.add(si)

    # 3A. Preserve small production files completely (never starved by giant files, honoring upstream PARTIAL markers)
    small_cap = int(avail * 0.25)
    small_used = 0
    for s in small_prod_candidates:
        si = s["index"]
        if si in locked_full:
            continue
        all_h = {h["index"] for h in s["hunks"]}
        full_rendered = _render_prod_section(s, all_h, {})
        delta = len(full_rendered) - len(current_rendered[si])
        if delta <= remaining and (small_used + max(0, delta)) <= small_cap:
            selected[si] = all_h
            partials[si] = {}
            current_rendered[si] = full_rendered
            remaining -= delta
            small_used += max(0, delta)
            locked_full.add(si)

    # 3B. Reserve compact test evidence ONLY (names + assertions + PARTIAL marker, stripping fixtures before prod tiers)
    test_secs = [
        s
        for s in parsed
        if s["is_test"] and s["index"] not in locked_full and s["index"] not in tier0_test_handled and s["hunks"]
    ]
    has_prod_work = any((not s["is_test"]) and s["index"] not in locked_full and s["hunks"] for s in parsed)
    if test_secs and has_prod_work and remaining > 0:
        test_reserve_cap = min(remaining, int(avail * 0.20))
        per_test_cap = max(240, test_reserve_cap // len(test_secs))
        for s in sorted(test_secs, key=lambda x: (0 if x["is_finding_file"] else 1, len(x["raw_text"]), x["index"])):
            si = s["index"]
            target_b = len(current_rendered[si]) + min(per_test_cap, test_reserve_cap)
            compact = _compact_test_section(
                s,
                target_b,
                exact_finding_hunks=exact_hunks_by_sec.get(si),
                anchor_by_hunk=anchors_by_sec.get(si),
                use_old_by_hunk=use_old_by_hunk_by_sec.get(si),
                use_old_coords=use_old_by_sec.get(si, False),
                force_compact=True,
            )
            delta = len(compact) - len(current_rendered[si])
            if delta <= remaining and delta <= test_reserve_cap:
                current_rendered[si] = compact
                remaining -= delta
                test_reserve_cap -= max(0, delta)
                if compact == s["raw_text"] and not s["has_upstream_truncated_hunk"]:
                    selected[si] = {h["index"] for h in s["hunks"]}
                    locked_full.add(si)

    # 4. Production priority hunks tier-by-tier:
    #    Tier 1 (finding-file prod state) -> Tier 2 (prod state) -> Tier 3 (finding-file prod) -> Tier 4 (remaining prod)
    #    Oversized hunks of a higher tier receive PARTIAL slices BEFORE lower tiers consume the remaining budget.
    tiered_prod: dict[int, list[tuple[int, int, int, int]]] = {1: [], 2: [], 3: [], 4: []}
    for s in parsed:
        si = s["index"]
        if si in locked_full or s["is_test"] or not s["hunks"]:
            continue
        for h in s["hunks"]:
            hi = h["index"]
            if hi in selected[si] or h["exact_finding_match"]:
                continue
            if s["is_finding_file"] and h["is_state_transition"]:
                tier = 1
            elif h["is_state_transition"]:
                tier = 2
            elif s["is_finding_file"]:
                tier = 3
            else:
                tier = 4
            tiered_prod[tier].append((1 if h.get("upstream_truncated") else 0, -int(h["state_lines"]), si, hi))

    for cur_tier in (1, 2, 3, 4):
        if remaining <= 0:
            break
        tier_items = tiered_prod[cur_tier]
        if not tier_items:
            continue
        tier_items.sort()
        tier_oversized: list[tuple[int, int]] = []
        for _up, _neg_st, si, hi in tier_items:
            s = parsed[si]
            if hi in selected[si]:
                continue
            trial_sel = selected[si] | {hi}
            trial_str = _render_prod_section(s, trial_sel, partials[si])
            delta = len(trial_str) - len(current_rendered[si])
            if delta <= remaining:
                selected[si] = trial_sel
                current_rendered[si] = trial_str
                remaining -= delta
            else:
                tier_oversized.append((si, hi))
        if tier_oversized and remaining >= 180:
            eligible_ov = [
                (si, hi)
                for si, hi in tier_oversized
                if cur_tier <= 2 or (not selected[si] and not partials[si])
            ]
            _allocate_oversized_prod_hunks(eligible_ov, remaining)

    # 5. Distribute leftover budget to remaining test sections (full if fits, else richer test evidence + PARTIAL)
    rem_tests = [s for s in parsed if s["is_test"] and s["index"] not in locked_full and s["hunks"]]
    if rem_tests and remaining > 80:
        rem_tests.sort(key=lambda s: (0 if s["is_finding_file"] else 1, len(s["raw_text"]), s["index"]))
        for pos, s in enumerate(rem_tests):
            if remaining <= 0:
                break
            si = s["index"]
            share = remaining // (len(rem_tests) - pos)
            all_h = {h["index"] for h in s["hunks"]}
            full_rendered = _render_prod_section(s, all_h, {})
            full_delta = len(full_rendered) - len(current_rendered[si])
            if full_delta <= remaining:
                selected[si] = all_h
                current_rendered[si] = full_rendered
                remaining -= full_delta
                locked_full.add(si)
                continue
            target_b = min(len(full_rendered), len(current_rendered[si]) + share)
            compact = _compact_test_section(
                s,
                target_b,
                exact_finding_hunks=exact_hunks_by_sec.get(si),
                anchor_by_hunk=anchors_by_sec.get(si),
                use_old_by_hunk=use_old_by_hunk_by_sec.get(si),
                use_old_coords=use_old_by_sec.get(si, False),
                include_context=True,
            )
            delta = len(compact) - len(current_rendered[si])
            if 0 < delta <= remaining:
                current_rendered[si] = compact
                remaining -= delta

    kept_rendered = [r for i, r in enumerate(current_rendered) if i not in dropped_indices]
    if omitted_extra_files > 0:
        kept_rendered.append(f"... [PARTIAL: {omitted_extra_files} additional file(s) omitted due to budget] ...")
    out = sep.join(kept_rendered)
    if len(out) > limit:
        out = out[:limit]

    truncated_files: list[str] = list(upstream_truncated_files or [])
    seen_tf: set[str] = set(truncated_files)
    for i, s in enumerate(parsed):
        if (
            i in dropped_indices
            or current_rendered[i] != s["raw_text"]
            or s["has_upstream_truncated_hunk"]
        ) and s["label"] not in seen_tf:
            truncated_files.append(s["label"])
            seen_tf.add(s["label"])
    if effective_upstream_truncated and not truncated_files:
        truncated_files.append("upstream_diff_limit")

    complete_prod_hunks = sum(
        1
        for i, s in enumerate(parsed)
        if not s["is_test"] and i not in dropped_indices
        for hi in selected[i]
        if hi not in partials[i] and not s["hunks"][hi].get("upstream_truncated")
    )
    partial_hunks = sum(
        1
        for i, s in enumerate(parsed)
        if i not in dropped_indices
        for hi in selected[i]
        if hi in partials[i] or s["hunks"][hi].get("upstream_truncated")
    )
    finding_matched_hunks = sum(len(v) for v in exact_hunks_by_sec.values())
    return out, {
        "truncated": True,
        "upstream_truncated": effective_upstream_truncated,
        "shown_chars": len(out),
        "total_chars": total_chars,
        "files_in_diff": n,
        "truncated_files": truncated_files,
        "revision_prioritized": True,
        "finding_matched_hunks": finding_matched_hunks,
        "finding_unmatched_locations": unmatched_locations,
        "complete_prod_hunks": complete_prod_hunks,
        "partial_hunks": partial_hunks,
    }


def _detect_upstream_truncation(
    diff_manifest: dict[str, Any] | None,
    sections: list[tuple[str, str]],
) -> tuple[bool, list[str]]:
    """Detect upstream diff_truncated flag or untracked 24KB cap from manifest metadata without reading worktree."""
    manifest = diff_manifest or {}
    upstream = bool(manifest.get("diff_truncated"))
    trunc_files: list[str] = []
    changed = manifest.get("changed_files")
    if isinstance(changed, list) and sections:
        untracked_expected = {
            _norm_rev_diff_path(str(f.get("path") or "")): int(f.get("lines_added") or 0)
            for f in changed
            if isinstance(f, dict) and str(f.get("status") or "").strip() == "??" and int(f.get("lines_added") or 0) > 0
        }
        if untracked_expected:
            for lbl, sec in sections:
                norm = _norm_rev_diff_path(lbl)
                exp_lines = untracked_expected.get(norm)
                if exp_lines and len(sec) >= 24000:
                    actual_plus = sum(1 for ln in sec.splitlines() if ln.startswith("+") and not ln.startswith("+++ "))
                    if actual_plus < exp_lines:
                        upstream = True
                        trunc_files.append(lbl)
    return upstream, trunc_files



def _format_critic_diff_pack(
    diff_manifest: dict[str, Any],
    *,
    max_chars: int = DEFAULT_CRITIC_CLI_DIFF_CHARS,
    priority_refs: list[dict[str, Any]] | None = None,
    prioritize_revision: bool = False,
    prior_findings: list[Any] | None = None,
    coordinate_space: str = "cumulative",
) -> tuple[str, dict[str, Any]]:
    """Build a bounded unified diff pack that preserves every changed file fairly.

    In round 1 (`prioritize_revision=False`), preserves fair share across files and, when
    `priority_refs` contains reliable open `(path, line)` references for a truncated file,
    preserves matched priority hunk(s) within that file's budget. In revision rounds
    (`prioritize_revision=True`), prioritizes open prior-finding hunks and complete
    production state-transition hunks before bulky test fixtures.
    """
    raw_diff = str((diff_manifest or {}).get("unified_diff") or "")
    limit = max(1000, int(max_chars))
    sections = _split_unified_diff_sections(raw_diff)
    total_chars = len(raw_diff)
    upstream_truncated, upstream_trunc_files = _detect_upstream_truncation(diff_manifest, sections)
    if total_chars <= limit:
        tf = list(upstream_trunc_files)
        if upstream_truncated and not tf:
            tf = ["upstream_diff_limit"]
        return raw_diff, {
            "truncated": upstream_truncated,
            "upstream_truncated": upstream_truncated,
            "shown_chars": total_chars,
            "total_chars": total_chars,
            "files_in_diff": len(sections),
            "truncated_files": tf,
            "prioritized_files": [],
            "prioritized_hunks_count": 0,
        }

    if not sections:
        marker = f"\n... [{max(0, total_chars - limit)} chars omitted] ...\n"
        keep = max(40, limit - len(marker))
        head = int(keep * 0.65)
        tail = keep - head
        out = raw_diff[:head] + marker + (raw_diff[-tail:] if tail > 0 else "")
        out = out[:limit]
        return out, {
            "truncated": True,
            "upstream_truncated": upstream_truncated,
            "shown_chars": len(out),
            "total_chars": total_chars,
            "files_in_diff": 0,
            "truncated_files": ["diff"],
            "prioritized_files": [],
            "prioritized_hunks_count": 0,
        }

    if prioritize_revision:
        rev_res = _format_revision_diff_pack(
            sections,
            limit=limit,
            total_chars=total_chars,
            prior_findings=prior_findings,
            coordinate_space=coordinate_space,
            upstream_truncated=upstream_truncated,
            upstream_truncated_files=upstream_trunc_files,
        )
        if rev_res is not None:
            return rev_res

    n = len(sections)
    sep = "\n"
    sep_total = len(sep) * max(0, n - 1)
    avail = max(n, limit - sep_total)
    budgets = [0] * n
    rem = avail
    for pos, idx in enumerate(sorted(range(n), key=lambda k: len(sections[k][1]))):
        share = rem // (n - pos)
        sec_len = len(sections[idx][1])
        alloc = sec_len if sec_len <= share else share
        budgets[idx] = alloc
        rem -= alloc

    reliable_refs = _extract_reliable_diff_line_refs(priority_refs, sections) if priority_refs else {}
    rendered: list[str] = []
    truncated_files: list[str] = list(upstream_trunc_files)
    seen_tf: set[str] = set(truncated_files)
    prioritized_files: list[str] = []
    prioritized_hunks_count = 0
    for idx, (label, sec) in enumerate(sections):
        alloc = budgets[idx]
        if len(sec) <= alloc:
            rendered.append(sec)
            continue
        if label not in seen_tf:
            truncated_files.append(label)
            seen_tf.add(label)
        sec_refs = reliable_refs.get(idx)
        if sec_refs:
            prio_res = _compact_section_with_priority_hunks(label, sec, alloc, sec_refs)
            if prio_res is not None:
                chunk_p, h_cnt = prio_res
                rendered.append(chunk_p)
                prioritized_files.append(label)
                prioritized_hunks_count += h_cnt
                continue
        probe_marker = f"\n... [{len(sec)} chars omitted in {label}] ...\n"
        if alloc <= len(probe_marker) + 40:
            rendered.append(sec[:alloc])
            continue
        keep = alloc - len(probe_marker)
        head = max(20, int(keep * 0.62))
        tail = max(0, keep - head)
        omitted = max(1, len(sec) - (head + tail))
        marker = f"\n... [{omitted} chars omitted in {label}] ...\n"
        chunk = sec[:head] + marker + (sec[-tail:] if tail > 0 else "")
        if len(chunk) > alloc:
            excess = len(chunk) - alloc
            if tail >= excess:
                tail -= excess
            else:
                head = max(0, head - (excess - tail))
                tail = 0
            omitted = max(1, len(sec) - (head + tail))
            marker = f"\n... [{omitted} chars omitted in {label}] ...\n"
            chunk = (sec[:head] + marker + (sec[-tail:] if tail > 0 else ""))[:alloc]
        rendered.append(chunk)

    out = sep.join(rendered)
    if len(out) > limit:
        out = out[:limit]
    return out, {
        "truncated": True,
        "upstream_truncated": upstream_truncated,
        "shown_chars": len(out),
        "total_chars": total_chars,
        "files_in_diff": n,
        "truncated_files": truncated_files,
        "prioritized_files": prioritized_files,
        "prioritized_hunks_count": prioritized_hunks_count,
    }


def _format_critic_guardrails(
    pre_critique: dict[str, Any] | None,
    *,
    fallback_model: str = "",
    max_chars: int = 2400,
) -> str:
    """Render intact pre-execution guardrails within max_chars without mid-item truncation."""
    if not isinstance(pre_critique, dict) or not pre_critique or max_chars <= 0:
        return ""
    raw_items = pre_critique.get("guardrails") or []
    items = [str(g).strip() for g in raw_items if g is not None and str(g).strip()]
    if not items:
        return ""
    header = f"Pre-Execution Guardrails ({pre_critique.get('model') or fallback_model}):\n"
    bullets = [f"  - {item}\n" for item in items]
    if len(header) + sum(len(b) for b in bullets) <= max_chars:
        return header + "".join(bullets)

    total_items = len(bullets)
    lines: list[str] = []
    used = len(header)
    for bullet in bullets:
        remaining_if_kept = total_items - (len(lines) + 1)
        notice_len = len(f"  - (+{remaining_if_kept} more guardrails)\n") if remaining_if_kept > 0 else 0
        if used + len(bullet) + notice_len <= max_chars:
            lines.append(bullet)
            used += len(bullet)

    omitted = total_items - len(lines)
    notice = f"  - (+{omitted} more guardrails)\n"
    if lines:
        return header + "".join(lines) + notice
    if len(header) + len(notice) <= max_chars:
        return header + notice
    if len(notice) <= max_chars:
        return notice
    compact_notice = f"(+{omitted} more guardrails)"
    if len(compact_notice) <= max_chars:
        return compact_notice
    return ""


def _format_verification_receipt(
    verification_receipt: dict[str, Any] | None,
    pareto_verdict: dict[str, Any],
) -> str:
    """Format machine-verified test & invariant evidence so stateless HTTP critics can verify zero regressions."""
    if isinstance(verification_receipt, dict) and verification_receipt:
        lines = ["VERIFICATION & INVARIANT RECEIPT (machine-verified on candidate worktree):"]
        lines.append(
            f"- Immutable Harness: ok={bool(verification_receipt.get('immutable_harness_ok'))}, "
            f"intact={bool(verification_receipt.get('immutable_harness_intact'))}, "
            f"h3_source_integrity={bool(verification_receipt.get('h3_source_integrity'))}, "
            f"violations={json.dumps(verification_receipt.get('violations') or [], ensure_ascii=False)}"
        )
        vcmd = str(verification_receipt.get("verify_command") or "").strip()
        if vcmd:
            lines.append(f"- Verify Command: `{vcmd}`")
        lines.append(
            f"- Test Results: passed={int(verification_receipt.get('test_passed') or 0)}, "
            f"failed={int(verification_receipt.get('test_failed') or 0)}, "
            f"status={verification_receipt.get('test_status') or 'unknown'}, "
            f"type_errors={verification_receipt.get('type_errors')}, "
            f"lint_errors={verification_receipt.get('lint_errors')}"
        )
        reasons = verification_receipt.get("pareto_reasons") or pareto_verdict.get("reasons") or []
        if reasons:
            lines.append(f"- Pareto Reasons: {'; '.join(str(r) for r in reasons)[:600]}")
        if verification_receipt.get("workflow_probe"):
            lines.append("- Same offline probe on base and candidate. Check that the assertion tests "
                         "the agreed case and the measurement method is sound: "
                         + json.dumps(verification_receipt["workflow_probe"], sort_keys=True))
        added_tests = verification_receipt.get("added_regression_tests")
        if isinstance(added_tests, dict) and added_tests.get("files"):
            lines.append(
                f"- Added Standalone Regression Tests: ok={bool(added_tests.get('ok'))}, "
                f"files={json.dumps(list(added_tests.get('files') or []), ensure_ascii=False)}, "
                f"passed={int(added_tests.get('passed') or 0)}, "
                f"failed={int(added_tests.get('failed') or 0)}"
            )
            if added_tests.get("ok") and added_tests.get("measurements"):
                lines.append(
                    "- Test-reported measurements (validate the methodology against the diff): "
                    + json.dumps(added_tests["measurements"], sort_keys=True)
                )
        tail = str(verification_receipt.get("verify_output_tail") or "").strip()
        if tail:
            lines.append(f"- Verify Output Tail:\n```\n{tail[-1200:]}\n```")
        return "\n".join(lines) + "\n"

    reasons = pareto_verdict.get("reasons") or []
    if reasons:
        return f"Pareto Verification Summary: {'; '.join(str(r) for r in reasons)[:600]}\n"
    return ""


def _discover_new_standalone_python_tests(
    wt_path: Path,
    *,
    base_sha: str,
    touched_paths: list[str],
    verify_command: str = "",
) -> list[str]:
    """Return newly added standalone Python unittest files in `touched_paths` not already run by `verify_command`."""
    vcmd = str(verify_command or "")
    out: list[str] = []
    seen: set[str] = set()
    for raw in (touched_paths or []):
        rel = str(raw or "").strip().replace("\\", "/").lstrip("./")
        if not rel or rel in seen or not rel.endswith(".py"):
            continue
        name = Path(rel).name
        if not (name.startswith("test_") or name.endswith("_test.py")):
            continue
        if rel in vcmd or name in vcmd:
            continue
        fpath = wt_path / rel
        if not fpath.is_file():
            continue
        if base_sha:
            existed = run_git(wt_path, ["cat-file", "-e", f"{base_sha}:{rel}"])
            if existed.returncode == 0:
                continue
        seen.add(rel)
        out.append(rel)
    return out


def _run_added_standalone_python_tests(
    wt_path: Path,
    new_test_files: list[str],
    *,
    timeout_seconds: int = 180,
) -> dict[str, Any]:
    """Execute newly added standalone Python regression tests via `python3 -m unittest` and return structured evidence."""
    files = [str(f).strip() for f in (new_test_files or []) if str(f).strip()]
    if not files:
        return {"ok": True, "returncode": 0, "elapsed_ms": 0.0, "files": [], "passed": 0, "failed": 0, "output_tail": ""}
    res = _run_timed_cmd(
        [sys.executable, "-m", "unittest", *files],
        wt_path,
        timeout=max(30, int(timeout_seconds)),
    )
    tp, tf = _parse_test_counts(res.get("output") or "", int(res.get("returncode") or 0))
    ok = bool(res.get("ok")) and tf == 0 and tp > 0
    if not ok and tf == 0:
        # Non-zero exit or 0 executed tests (anti-Goodhart empty test file) must count as a failure
        tf = 1
    out_raw = str(res.get("output") or "")
    # Send bounded numeric evidence to the reviewer, never arbitrary test stdout.
    measurements = {}
    for line in out_raw.splitlines():
        if not line.startswith("KAIZEN_METRICS ") or len(line) > 2400:
            continue
        try:
            data = json.loads(line.removeprefix("KAIZEN_METRICS "))
        except (ValueError, RecursionError):
            continue
        if isinstance(data, dict):
            for key, value in data.items():
                if len(measurements) >= 40:
                    break
                if (re.fullmatch(r"[a-zA-Z][a-zA-Z0-9_.]{0,47}", key)
                        and isinstance(value, (int, float)) and abs(value) <= 1e18):
                    measurements[key] = value
    return {
        "ok": ok,
        "returncode": int(res.get("returncode") or 0),
        "elapsed_ms": float(res.get("elapsed_ms") or 0.0),
        "files": files,
        "measurements": measurements,
        "passed": int(tp),
        "failed": int(tf),
        "output_tail": out_raw[-2400:] if not ok else out_raw[-600:],
    }


def _norm_rel_paths(paths: Any) -> list[str]:
    """Normalize repo-relative file/dir target paths for deterministic overlap detection."""
    out: list[str] = []
    seen: set[str] = set()
    for p in (paths or []):
        raw = str(p or "").strip().replace("\\", "/")
        if not raw or raw.startswith("/"):
            continue
        s = raw
        while s.startswith("./"):
            s = s[2:]
        s = s.strip("/")
        if not s or s in (".", "..") or ".." in s.split("/"):
            continue
        if s not in seen:
            seen.add(s)
            out.append(s)
    return out


def _norm_scope_paths(paths: Any) -> list[str]:
    """Normalize scope target paths while rejecting root wildcards/empty/dot/traversal escapes."""
    out: list[str] = []
    seen: set[str] = set()
    for p in _norm_rel_paths(paths):
        first_seg = p.split("/", 1)[0]
        if not first_seg or any(ch in first_seg for ch in ("*", "?", "[")):
            continue
        if p not in seen:
            seen.add(p)
            out.append(p)
    return out


def _is_narrowed_path_within_base(candidate: str, base_paths: list[str]) -> bool:
    """Return True ONLY when `candidate` stays strictly within `base_paths` (never widens or replaces scope)."""
    cand = str(candidate or "").strip()
    if not cand or not base_paths:
        return False
    if any(ch in cand for ch in ("*", "?", "[")):
        if cand in base_paths:
            return True
        prefix_parts: list[str] = []
        for part in cand.split("/"):
            if any(ch in part for ch in ("*", "?", "[")):
                break
            prefix_parts.append(part)
        prefix = "/".join(prefix_parts)
        if not prefix:
            return False
        return any(
            (not any(ch in bp for ch in ("*", "?", "[")))
            and (prefix == bp or prefix.startswith(bp + "/"))
            for bp in base_paths
        )
    return any(match_glob_or_prefix(cand, bp) for bp in base_paths)


def _resolve_approved_scope_paths(
    base_target_paths: Any,
    narrowed_target_paths: Any = None,
) -> tuple[list[str], list[str]]:
    """Compute effective approved scope paths, guaranteeing `narrowed_target_paths` can ONLY narrow `base_target_paths`.

    Returns `(approved_scope_paths, rejected_narrowed_paths)`:
      - Normalizes both inputs first (stripping empty, `.`, `./`, `/`, `..`, and root wildcards like `*`/`**`).
      - If normalized `narrowed_target_paths` is empty, falls back to normalized `base_target_paths`.
      - Drops any narrowed path outside `base_target_paths` (scope expansion MUST go through `scope_expansion_approved`);
        if no valid narrowed path remains, falls back to `base_target_paths`.
    """
    base = _norm_scope_paths(base_target_paths)
    narrowed = _norm_scope_paths(narrowed_target_paths)
    if not base:
        return narrowed, []
    if not narrowed:
        return base, []
    valid = [p for p in narrowed if _is_narrowed_path_within_base(p, base)]
    rejected = [p for p in narrowed if p not in valid]
    return (valid if valid else base), rejected


def _paths_conflict(paths_a: Any, paths_b: Any) -> list[str]:
    """Return sorted conflicting paths where any entry in `paths_a` equals or nests inside/around any entry in `paths_b`."""
    a_list = _norm_rel_paths(paths_a)
    b_list = _norm_rel_paths(paths_b)
    if not a_list or not b_list:
        return []
    hits: set[str] = set()
    for pa in a_list:
        for pb in b_list:
            if pa == pb or pa.startswith(pb + "/") or pb.startswith(pa + "/"):
                hits.add(pa)
                break
    return sorted(hits)


def _read_codex_local_quota_snapshot(max_files: int = 35) -> dict[str, Any]:
    """Read latest non-null Codex CLI `rate_limits` snapshot from `~/.codex/sessions/**/*.jsonl` (0-token, read-only)."""
    empty: dict[str, Any] = {
        "available": False,
        "plan_type": "",
        "primary_used_pct": None,
        "primary_window_minutes": None,
        "primary_resets_at": None,
        "primary_resets_at_iso": "",
        "secondary_used_pct": None,
        "secondary_resets_at_iso": "",
        "has_credits": False,
        "exhausted": False,
    }
    try:
        sess_root = Path(os.path.expanduser("~/.codex/sessions"))
        if not sess_root.is_dir():
            return empty
        files = sorted(
            glob.glob(str(sess_root / "**" / "*.jsonl"), recursive=True),
            key=os.path.getmtime,
            reverse=True,
        )[:max_files]
        now_ts = time.time()
        for fp in files:
            try:
                lines = Path(fp).read_text(encoding="utf-8", errors="replace").splitlines()
            except OSError:
                continue
            for ln in reversed(lines):
                if "rate_limits" not in ln:
                    continue
                try:
                    obj = json.loads(ln)
                except ValueError:
                    continue
                rl = (obj.get("payload") or {}).get("rate_limits") if isinstance(obj, dict) else None
                if not isinstance(rl, dict):
                    rl = obj.get("rate_limits") if isinstance(obj, dict) else None
                if not isinstance(rl, dict):
                    continue
                prim = rl.get("primary") if isinstance(rl.get("primary"), dict) else None
                sec = rl.get("secondary") if isinstance(rl.get("secondary"), dict) else None
                if not prim and not sec:
                    continue
                creds = rl.get("credits") if isinstance(rl.get("credits"), dict) else {}
                has_credits = bool(creds.get("has_credits") or creds.get("unlimited"))
                p_used = float(prim["used_percent"]) if (prim and prim.get("used_percent") is not None) else None
                p_res = int(prim["resets_at"]) if (prim and prim.get("resets_at") is not None) else None
                s_used = float(sec["used_percent"]) if (sec and sec.get("used_percent") is not None) else None
                s_res = int(sec["resets_at"]) if (sec and sec.get("resets_at") is not None) else None
                p_iso = (
                    datetime.fromtimestamp(p_res, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
                    if p_res
                    else ""
                )
                s_iso = (
                    datetime.fromtimestamp(s_res, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
                    if s_res
                    else ""
                )
                p_exhausted = bool(p_used is not None and p_used >= 100.0 and p_res and p_res > now_ts and not has_credits)
                s_exhausted = bool(s_used is not None and s_used >= 100.0 and s_res and s_res > now_ts and not has_credits)
                return {
                    "available": True,
                    "plan_type": str(rl.get("plan_type") or ""),
                    "primary_used_pct": p_used,
                    "primary_window_minutes": int(prim["window_minutes"]) if (prim and prim.get("window_minutes")) else None,
                    "primary_resets_at": p_res,
                    "primary_resets_at_iso": p_iso,
                    "secondary_used_pct": s_used,
                    "secondary_resets_at_iso": s_iso,
                    "has_credits": has_credits,
                    "exhausted": bool(p_exhausted or s_exhausted),
                }
    except Exception:
        pass
    return empty


def _is_critic_quota_or_credit_error(error_text: str, raw_text: str = "") -> bool:
    """Return True ONLY for explicit quota / out-of-credits / billing / rate-limit errors (never timeouts)."""
    err = str(error_text or "").strip()
    if err and _classify_gateway_failure(err, "") == "quota_exhausted":
        return True
    raw = str(raw_text or "").strip()
    if not err and raw and _classify_gateway_failure(raw, "") == "quota_exhausted":
        return True
    return False


def _is_critic_gateway_failover_error(error_text: str, raw_text: str = "") -> tuple[bool, str]:
    """Return `(should_failover, failure_kind)` for quota, auth, permission, unsupported-model, or missing-binary gateway failures.

    Timeouts, crashes, and malformed JSON remain strictly fail-closed (`should_failover=False`).
    """
    err = str(error_text or "").strip()
    raw = str(raw_text or "").strip()
    kind = _classify_gateway_failure(err, "") if err else (_classify_gateway_failure(raw, "") if raw else "other")
    if kind in ("quota_exhausted", "auth_error", "permission_denied", "model_unsupported", "binary_unavailable"):
        return True, kind
    return False, kind


def _extract_usage_breakdown(res: Any) -> dict[str, int]:
    """Extract normalized `(total, input, output, cached_input, billable)` token counts across all adapters."""
    empty = {
        "total_tokens": 0,
        "input_tokens": 0,
        "output_tokens": 0,
        "cached_input_tokens": 0,
        "billable_tokens": 0,
    }
    if not isinstance(res, dict):
        return empty
    usage = res.get("usage") if isinstance(res.get("usage"), dict) else {}
    if not usage and isinstance(res.get("usage_breakdown"), dict):
        ub = res["usage_breakdown"]
        return {k: max(0, int(ub.get(k) or 0)) for k in empty}

    def _int_val(*vals: Any) -> int:
        for v in vals:
            if v is not None and not isinstance(v, bool):
                try:
                    return max(0, int(v))
                except (TypeError, ValueError):
                    continue
        return 0

    inp = _int_val(usage.get("input_tokens"), usage.get("prompt_tokens"), res.get("input_tokens"))
    out = _int_val(usage.get("output_tokens"), usage.get("completion_tokens"), res.get("output_tokens"))
    ptd = usage.get("prompt_tokens_details") if isinstance(usage.get("prompt_tokens_details"), dict) else {}
    cached = _int_val(
        usage.get("cached_input_tokens"),
        usage.get("cache_read_tokens"),
        usage.get("cache_read_input_tokens"),
        usage.get("prompt_cache_hit_tokens"),
        ptd.get("cached_tokens"),
        res.get("cached_input_tokens"),
    )
    cache_create = _int_val(usage.get("cache_creation_input_tokens"), usage.get("cache_write_tokens"))
    raw_tot = _int_val(usage.get("total_tokens"), res.get("total_tokens"), res.get("tokens_used"))

    semantics = str(usage.get("usage_semantics") or "").strip().lower()
    is_anthropic = semantics == "anthropic" or "cache_read_input_tokens" in usage or "cache_creation_input_tokens" in usage

    if inp == 0 and out == 0 and cached == 0:
        return {
            "total_tokens": raw_tot,
            "input_tokens": 0,
            "output_tokens": 0,
            "cached_input_tokens": 0,
            "billable_tokens": raw_tot,
        }

    if is_anthropic:
        uncached_inp = inp
        total_inp = inp + cached + cache_create
        billable = uncached_inp + cache_create + out
        total = max(raw_tot, total_inp + out)
    else:
        eff_cached = min(inp, cached) if inp > 0 else cached
        uncached_inp = max(0, inp - eff_cached)
        total_inp = max(inp, eff_cached)
        billable = uncached_inp + out
        total = max(raw_tot, total_inp + out)
        cached = eff_cached

    return {
        "total_tokens": total,
        "input_tokens": total_inp,
        "output_tokens": out,
        "cached_input_tokens": cached,
        "billable_tokens": billable,
    }


def _add_usage_breakdowns(acc: dict[str, int], delta: dict[str, int] | None) -> dict[str, int]:
    if not isinstance(delta, dict):
        return acc
    for k in ("total_tokens", "input_tokens", "output_tokens", "cached_input_tokens", "billable_tokens"):
        acc[k] = max(0, int(acc.get(k) or 0)) + max(0, int(delta.get(k) or 0))
    return acc


def _extract_usage_total_tokens(res: Any) -> int:
    """Extract total token count across all CLI adapters (handles Codex/Claude shapes where total_tokens is omitted)."""
    return _extract_usage_breakdown(res)["total_tokens"]


def estimate_opportunity_tokens(
    db: ControlPlaneDB | None,
    *,
    project_slug: str,
    category: str,
    target_paths: list[str] | None = None,
    title: str = "",
    expected_rounds: float | None = None,
    model_name: str = "",
) -> dict[str, Any]:
    """Estimate realistic cycle token cost calibrated from historical `kaizen_cycles`, file count, rounds, and model."""
    cat = str(category or "").strip().lower()
    paths = _norm_rel_paths(target_paths or [])
    file_count = max(1, len(paths))
    is_meta = _is_meta_kaizen_item(title, cat)
    is_heavy = is_meta or cat in (
        "factory_kaizen_meta_upgrade",
        "factory_website_flow_hardening",
        "factory_error_and_qa_hardening",
        "factory_reliability_fix",
        "factory_director_self_audit",
        "modularize_oversized_files",
        "architecture_refactor",
        "eliminate_blocking_io_waterfalls",
    )

    hist_billable: list[int] = []
    hist_total: list[int] = []
    hist_rounds: list[int] = []
    source = "calibrated_prior"
    if db is not None:
        try:
            with db.connection() as conn:
                queries = [
                    (
                        "history_project_category",
                        """
                        SELECT c.tokens_used, c.billable_tokens, c.rounds_completed
                          FROM kaizen_cycles c
                          JOIN kaizen_opportunities o ON o.id = c.opportunity_id
                         WHERE c.project_slug = ? AND o.category = ?
                           AND c.status != 'running' AND c.tokens_used > 0
                           AND COALESCE(c.outcome_class, '') NOT IN ('BASELINE_FAILED', 'CANCELLED')
                         ORDER BY c.created_at DESC LIMIT 30
                        """,
                        (project_slug, cat),
                    ),
                    (
                        "history_category",
                        """
                        SELECT c.tokens_used, c.billable_tokens, c.rounds_completed
                          FROM kaizen_cycles c
                          JOIN kaizen_opportunities o ON o.id = c.opportunity_id
                         WHERE o.category = ?
                           AND c.status != 'running' AND c.tokens_used > 0
                           AND COALESCE(c.outcome_class, '') NOT IN ('BASELINE_FAILED', 'CANCELLED')
                         ORDER BY c.created_at DESC LIMIT 30
                        """,
                        (cat,),
                    ),
                    (
                        "history_project",
                        """
                        SELECT c.tokens_used, c.billable_tokens, c.rounds_completed
                          FROM kaizen_cycles c
                         WHERE c.project_slug = ?
                           AND c.status != 'running' AND c.tokens_used > 0
                           AND COALESCE(c.outcome_class, '') NOT IN ('BASELINE_FAILED', 'CANCELLED')
                         ORDER BY c.created_at DESC LIMIT 40
                        """,
                        (project_slug,),
                    ),
                ]
                for src_label, sql, params in queries:
                    rows = conn.execute(sql, params).fetchall()
                    if len(rows) >= 3:
                        source = src_label
                        for r in rows:
                            tot = max(0, int(r["tokens_used"] or 0))
                            bill = max(0, int(r["billable_tokens"] or 0)) or tot
                            rnd = max(1, int(r["rounds_completed"] or 1))
                            if tot > 0:
                                hist_total.append(tot)
                                hist_billable.append(bill)
                                hist_rounds.append(rnd)
                        break
        except Exception:
            pass

    file_scale = 1.0 + 0.16 * max(0, min(8, file_count - 1))
    low_m = str(model_name or "").lower()
    if any(t in low_m for t in ("xhigh", "astra", "opus")):
        model_scale = 1.15
    elif any(t in low_m for t in ("flash", "mini", "lite")):
        model_scale = 0.78
    else:
        model_scale = 1.0

    if len(hist_total) >= 3:
        base_total = float(statistics.median(hist_total))
        base_billable = float(statistics.median(hist_billable))
        avg_rounds = float(statistics.median(hist_rounds)) if hist_rounds else 1.5
        round_ratio = (float(expected_rounds) / max(1.0, avg_rounds)) if expected_rounds else 1.0
        est_total = int(round(base_total * min(1.8, max(0.75, file_scale / 1.16)) * round_ratio * model_scale))
        est_billable = int(round(base_billable * min(1.8, max(0.75, file_scale / 1.16)) * round_ratio * model_scale))
    else:
        eff_rounds = float(expected_rounds) if expected_rounds else (1.8 if is_heavy else 1.25)
        base_per_round = 110_000.0 if is_meta else (85_000.0 if is_heavy else 45_000.0)
        est_total = int(round(base_per_round * eff_rounds * file_scale * model_scale))
        # Typical prompt-cache savings ~35% on multi-turn worktrees
        est_billable = int(round(est_total * 0.65))

    est_total = max(15_000, min(3_000_000, est_total))
    est_billable = max(10_000, min(est_total, est_billable))
    return {
        "estimated_tokens": est_total,
        "estimated_billable_tokens": est_billable,
        "source": source,
        "samples": len(hist_total),
        "file_count": file_count,
    }


def _extract_json_block(text: str) -> dict[str, Any]:
    """Extract first valid JSON object from an external critic CLI response."""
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


_MD_CODE_RE = re.compile(r"`+([^`\n]+)`+")
_MD_BOLD_STAR_RE = re.compile(r"\*\*([^*\n]+)\*\*")
_MD_BOLD_UNDER_RE = re.compile(
    r"(?<!\w)__(?!(?:init|new|del|repr|str|eq|ne|lt|le|gt|ge|hash|bool|len|iter|next|enter|exit|call|getattr|setattr|getitem|setitem|contains|dict|class|name|main|file|all|doc|slots|post_init)__)([^_\n]+?)__(?!\w)"
)
_MD_STRIKE_RE = re.compile(r"~~([^~\n]+)~~")
_MD_ITALIC_STAR_RE = re.compile(r"(?<!\w)\*([^*\n]+?)\*(?!\w)")
_MD_ITALIC_UNDER_RE = re.compile(r"(?<!\w)_([^_\n]+?)_(?!\w)")
_MD_STRAY_DECOR_RE = re.compile(r"\*+|`+|~~")
_MD_LEAD_MARKER_RE = re.compile(r"^\s*(?:[#>*+-]+\s+)+")
_PIN_ID_PREFIX_RE = re.compile(r"^(?:\[F\d+\]\s*)+", re.IGNORECASE)
_SEVERITY_TOKEN_RE = re.compile(r"(?:^|[\[\s(:/-])(P[0-3])(?:[\]\s):,.-]|$)", re.IGNORECASE)
_LEAD_SEVERITY_WORD_RE = re.compile(
    r"^\s*(?:severity\s*[:=-]\s*)?(?:\[|\()?\s*(P[0-3]|critical|blocker|severe|high|medium|low|minor|nit|style)\s*(?:\]|\))?\s*(?:[:\-–—]|\s+)",
    re.IGNORECASE,
)
_SEVERITY_WORD_MAP: dict[str, str] = {
    "p0": "P0",
    "p1": "P1",
    "p2": "P2",
    "p3": "P3",
    "critical": "P0",
    "blocker": "P0",
    "severe": "P0",
    "high": "P1",
    "medium": "P2",
    "low": "P3",
    "minor": "P3",
    "nit": "P3",
    "style": "P3",
}
_PROMPT_PINNED_DISPLAY_LIMIT = 10
_REQUIRED_FIX_TEXT_MAX_CHARS = 800
_PINNED_NOTE_MAX_CHARS = 450
_FINDING_EVIDENCE_MAX_CHARS = 400
_PROMPT_PINNED_CHECKLIST_MAX_CHARS = 8000
_PROMPT_BUILDER_RATIONALE_WITH_PINNED_MAX_CHARS = 360
_PROMPT_CRITIC_RATIONALE_WITH_PINNED_MAX_CHARS = 280


def _strip_markdown_inline(text: str) -> str:
    """Strip inline Markdown emphasis/code/bullet formatting without corrupting Python identifiers like `_foo_bar` or `__init__`."""
    s = str(text or "").strip()
    if not s:
        return ""
    s = _MD_LEAD_MARKER_RE.sub("", s)
    s = _MD_CODE_RE.sub(r"\1", s)
    s = _MD_BOLD_STAR_RE.sub(r"\1", s)
    s = _MD_BOLD_UNDER_RE.sub(r"\1", s)
    s = _MD_STRIKE_RE.sub(r"\1", s)
    s = _MD_ITALIC_STAR_RE.sub(r"\1", s)
    s = _MD_ITALIC_UNDER_RE.sub(r"\1", s)
    s = _MD_STRAY_DECOR_RE.sub("", s)
    return re.sub(r"\s+", " ", s).strip()


def _extract_finding_severity(text: str, *, explicit_severity: str = "") -> str:
    """Return canonical severity (`P0`..`P3` or `""`) after stripping Markdown formatting."""
    if explicit_severity:
        clean_exp = _strip_markdown_inline(explicit_severity).strip("[]():- ")
        m_exp = _SEVERITY_TOKEN_RE.search(clean_exp)
        if m_exp:
            return m_exp.group(1).upper()
        mapped = _SEVERITY_WORD_MAP.get(clean_exp.lower())
        if mapped:
            return mapped
    clean_txt = _strip_markdown_inline(text)
    if not clean_txt:
        return ""
    clean_txt = _PIN_ID_PREFIX_RE.sub("", clean_txt).strip()
    m_tok = _SEVERITY_TOKEN_RE.search(clean_txt)
    if m_tok:
        return m_tok.group(1).upper()
    m_word = _LEAD_SEVERITY_WORD_RE.match(clean_txt)
    if m_word:
        return _SEVERITY_WORD_MAP.get(m_word.group(1).lower(), "")
    return ""


def _canonicalize_critic_finding(
    text: str,
    *,
    severity: str = "",
    evidence: str = "",
) -> dict[str, str]:
    """Normalize a critic finding from `required_fixes` or `verified_regressions` into one canonical shape.

    Strips Markdown, severity tags, and inline evidence parentheticals to compute a deterministic
    `dedup_key` while keeping `evidence` separate so identical findings reported in both fields never
    duplicate into separate pinned IDs (e.g. F2 + F3).
    """
    raw_txt = _PIN_ID_PREFIX_RE.sub("", str(text or "").strip()).strip()
    clean_ev = _strip_markdown_inline(evidence) if evidence else ""
    sev = _extract_finding_severity(raw_txt, explicit_severity=severity)
    plain = _strip_markdown_inline(raw_txt)
    # Remove leading severity decorator (e.g. "[P0]", "P0:", "**P0**:", "Critical -")
    body = _LEAD_SEVERITY_WORD_RE.sub("", plain).strip()
    if not body:
        body = plain
    # Strip trailing parenthetical evidence if it matches `clean_ev` or looks like a file/line citation
    m_paren = re.search(r"\s*\(([^()]{2,160})\)\s*$", body)
    if m_paren:
        paren_inner = _strip_markdown_inline(m_paren.group(1))
        if (
            (clean_ev and paren_inner.lower() == clean_ev.lower())
            or re.search(r"(?:\.[a-z0-9]{1,5}(?::\d+)?|line\s+\d+|:\d+)", paren_inner, re.IGNORECASE)
        ):
            if not clean_ev:
                clean_ev = paren_inner[:_FINDING_EVIDENCE_MAX_CHARS]
            body = body[: m_paren.start()].strip()
    body_clean = body.strip(" \t\r\n-:;.")
    body_key = re.sub(r"[^a-z0-9\u00c0-\u1ef9]+", " ", body_clean.lower()).strip()
    if not body_key:
        body_key = re.sub(r"\s+", " ", plain.lower()).strip()
    display_body = body_clean or plain or clean_ev or (f"Resolve reported {sev} blocker" if sev else "")
    # The ledger is lossless. Only the prompt formatter may shorten criteria,
    # since it also tells the validator which IDs were not fully visible.
    display_text = f"[{sev}] {display_body}" if sev else display_body
    dedup_key = f"{sev or 'UNSPEC'}::{body_key}" if body_key else ""
    return {
        "severity": sev,
        "text": display_text,
        "evidence": clean_ev,
        "body_key": body_key,
        "dedup_key": dedup_key,
    }


def _select_pinned_fixes_for_prompt(
    pinned_required_fixes: list[dict[str, Any]] | None,
    *,
    max_items: int = _PROMPT_PINNED_DISPLAY_LIMIT,
) -> tuple[list[dict[str, Any]], int]:
    """Select pinned fixes for prompt display, ALWAYS retaining every open blocker first."""
    items = [p for p in (pinned_required_fixes or []) if isinstance(p, dict) and str(p.get("text") or "").strip()]
    open_items = [p for p in items if str(p.get("status") or "open").strip().lower() != "fixed"]
    fixed_items = [p for p in items if str(p.get("status") or "open").strip().lower() == "fixed"]
    limit = max(1, int(max_items))
    fixed_slots = max(0, limit - len(open_items))
    chosen = open_items + fixed_items[:fixed_slots]
    return chosen, 0


def _restore_pinned_fixes_from_checkpoint(ck_meta: dict[str, Any] | None) -> list[dict[str, Any]]:
    """Restore full criteria and evidence before applying any display limits.

    Maintains full backward compatibility with legacy checkpoints storing only `remaining_required_fixes`
    or shorter/partial entries without `severity`, `evidence`, or `fixed_in_round`.
    """
    if not isinstance(ck_meta, dict):
        return []
    ck_pinned = ck_meta.get("pinned_required_fixes") or []
    if isinstance(ck_pinned, list) and ck_pinned:
        restored: list[dict[str, Any]] = []
        for i, x in enumerate(ck_pinned, start=1):
            if not isinstance(x, dict):
                continue
            txt = str(x.get("text") or "").strip()
            if not txt:
                continue
            entry: dict[str, Any] = {
                "id": str(x.get("id") or f"F{i}").strip() or f"F{i}",
                "text": txt,
                "status": str(x.get("status") or "open").strip().lower() or "open",
                "round_added": int(x.get("round_added") or 1),
            }
            if x.get("severity"):
                entry["severity"] = str(x["severity"]).strip().upper()
            if x.get("evidence"):
                ev = str(x["evidence"]).strip()
                if ev:
                    entry["evidence"] = ev
            if x.get("fixed_in_round") is not None:
                try:
                    entry["fixed_in_round"] = int(x["fixed_in_round"])
                except (TypeError, ValueError):
                    pass
            restored.append(entry)
        if restored:
            return restored

    rem = ck_meta.get("remaining_required_fixes")
    if isinstance(rem, list) and rem:
        return _canonicalize_fallback_required_fixes(rem, round_added=1)
    return []


def _canonicalize_fallback_required_fixes(
    raw_fixes: list[Any] | None,
    *,
    round_added: int = 1,
) -> list[dict[str, Any]]:
    return _append_pinned_findings([], [{"required_fixes": raw_fixes or []}], round_added)


def _extract_fallback_pinned_fixes_from_debate(last_rev: dict[str, Any] | None) -> list[dict[str, Any]]:
    """Rebuild a missing ledger without modifying the recorded votes."""
    if not isinstance(last_rev, dict):
        return []
    votes = [
        v for v in (last_rev.get("votes") or [])
        if isinstance(v, dict) and not v.get("deduped_duplicate_model")
    ]
    return _append_pinned_findings([], votes, int(last_rev.get("round") or 1))


def _format_pinned_fixes_checklist(
    pinned_required_fixes: list[dict[str, Any]] | None,
    *,
    header: str = "PINNED REQUIRED FIXES CHECKLIST (LOCKED — CHECK ALL OPEN ITEMS FIRST):",
    include_fixed: bool = True,
    max_chars: int = _PROMPT_PINNED_CHECKLIST_MAX_CHARS,
    max_fixed_items: int = _PROMPT_PINNED_DISPLAY_LIMIT,
) -> tuple[str, dict[str, Any]]:
    """Shared checklist renderer for Builder & Critic prompts.

    Guarantees:
      - Prioritizes budget strictly for OPEN blockers before fixed items.
      - Displays every open blocker ID with full canonical `text` (up to 800 chars) and separate
        `Evidence:` line (up to 400 chars) whenever within budget — never dropping past 10 items.
      - Under tight budgets, compacts open entries proportionally (keeping both ID, criteria, and
        evidence) and drops verbose fixed entries to a 1-line summary.
      - If even compact entries cannot fit all open IDs, explicitly names omitted/trimmed IDs and
        instructs fail-closed `unfixed`/unverified handling.
    """
    budget = max(200, int(max_chars))
    raw_items = [
        p for p in (pinned_required_fixes or [])
        if isinstance(p, dict) and str(p.get("text") or "").strip()
    ]
    open_items: list[dict[str, Any]] = []
    fixed_items: list[dict[str, Any]] = []
    for idx, p in enumerate(raw_items, start=1):
        pid = str(p.get("id") or f"F{idx}").strip() or f"F{idx}"
        status = str(p.get("status") or "open").strip().lower() or "open"
        raw_txt = str(p.get("text") or "").strip()
        raw_ev = str(p.get("evidence") or "").strip()
        # A normalized "[P1] " may be longer than the original "P1: ".
        # Charge the 800-character limit to the criterion alone.
        sev = str(p.get("severity") or "").strip().upper()
        tag = re.match(r"^\[(P[0-3])\]\s+", raw_txt, re.IGNORECASE)
        if tag and (not sev or tag.group(1).upper() == sev):
            sev = tag.group(1).upper()
            raw_txt = raw_txt[tag.end():]
        sev_prefix = f"[{sev}] " if sev and not re.match(
            rf"^\[?{re.escape(sev)}\]?(?:[:\s-]|$)", raw_txt, re.IGNORECASE
        ) else ""
        txt = raw_txt[:_REQUIRED_FIX_TEXT_MAX_CHARS]
        ev = raw_ev[:_FINDING_EVIDENCE_MAX_CHARS]
        pre_truncated = txt != raw_txt or ev != raw_ev
        rec: dict[str, Any] = {
            "id": pid,
            "status": status,
            "sev_prefix": sev_prefix,
            "text": txt,
            "evidence": ev,
            "pre_truncated": pre_truncated,
        }
        if status == "fixed":
            fixed_items.append(rec)
        else:
            open_items.append(rec)

    meta: dict[str, Any] = {
        "open_total": len(open_items),
        "open_shown": 0,
        "open_truncated_ids": [],
        "open_omitted_ids": [],
        "fixed_total": len(fixed_items),
        "fixed_shown": 0,
        "budget_exhausted": False,
        "chars_used": 0,
    }
    if not open_items and not (include_fixed and fixed_items):
        return "", meta

    def _render_open_full(rec: dict[str, Any]) -> str:
        base = f"  * [{rec['id']}] ({rec['status']}) {rec['sev_prefix']}{rec['text']}"
        if rec["evidence"]:
            return f"{base}\n    Evidence: {rec['evidence']}"
        return base

    def _render_open_bounded(rec: dict[str, Any], cap: int) -> tuple[str, bool]:
        full = _render_open_full(rec)
        if len(full) <= cap:
            return full, bool(rec["pre_truncated"])
        prefix = f"  * [{rec['id']}] ({rec['status']}) {rec['sev_prefix']}"
        ev_prefix = "\n    Evidence: "
        avail = cap - len(prefix)
        if avail <= 12:
            return f"{prefix}{rec['text'][:max(1, avail - 1)]}…", True
        if rec["evidence"]:
            ev_need = len(ev_prefix) + len(rec["evidence"])
            # Guarantee evidence gets a fair share so long text never wipes it out
            max_ev_alloc = min(ev_need, max(len(ev_prefix) + 32, int(avail * 0.42)))
            if avail >= len(ev_prefix) + 44:
                ev_text_cap = max(16, max_ev_alloc - len(ev_prefix))
                if len(rec["evidence"]) <= ev_text_cap:
                    ev_part = f"{ev_prefix}{rec['evidence']}"
                else:
                    ev_part = f"{ev_prefix}{rec['evidence'][:ev_text_cap - 1]}…"
                txt_cap = avail - len(ev_part)
                if len(rec["text"]) <= txt_cap:
                    txt_part = rec["text"]
                else:
                    txt_part = f"{rec['text'][:txt_cap - 1]}…"
                return f"{prefix}{txt_part}{ev_part}", True
        txt_cap = max(8, avail)
        txt_part = rec["text"] if len(rec["text"]) <= txt_cap else f"{rec['text'][:txt_cap - 1]}…"
        return f"{prefix}{txt_part}", True

    header_line = f"{header}\n"
    full_open_lines = [_render_open_full(r) for r in open_items]
    full_open_block = ("\n".join(full_open_lines) + "\n") if full_open_lines else ""

    lines_out: list[str] = []
    # Tier 1: All open items fit at full canonical length
    if len(header_line) + len(full_open_block) <= budget:
        lines_out.extend(full_open_lines)
        meta["open_shown"] = len(open_items)
        pre_truncated_ids = [r["id"] for r in open_items if r["pre_truncated"]]
        meta["open_truncated_ids"] = pre_truncated_ids
        used = len(header_line) + len(full_open_block)
        if pre_truncated_ids:
            t_ids_str = ", ".join(pre_truncated_ids[:20])
            if len(pre_truncated_ids) > 20:
                t_ids_str += f" (+{len(pre_truncated_ids) - 20} more)"
            notice = (
                f"  ! BUDGET NOTICE: Details trimmed for open blocker(s): {t_ids_str} — "
                "if verification criteria are incomplete, keep status='unfixed' (do NOT assume fixed)."
            )
            if used + len(notice) + 1 <= budget:
                lines_out.append(notice)
                used += len(notice) + 1
            elif budget - used - 1 >= 40:
                short_notice = f"  ! BUDGET NOTICE: Trimmed {t_ids_str}; keep unverified items 'unfixed'."
                short_line = short_notice[: budget - used - 1]
                lines_out.append(short_line)
                used += len(short_line) + 1
        if include_fixed and fixed_items:
            fixed_slots = max(0, max(1, int(max_fixed_items)) - len(open_items))
            shown_fixed: list[str] = []
            for rec in fixed_items[:fixed_slots]:
                f_line = f"  * [{rec['id']}] (fixed) {rec['sev_prefix']}{rec['text'][:140]}"
                if used + len(f_line) + 1 <= budget:
                    lines_out.append(f_line)
                    shown_fixed.append(rec["id"])
                    used += len(f_line) + 1
                else:
                    break
            meta["fixed_shown"] = len(shown_fixed)
            remaining_fixed = [r["id"] for r in fixed_items[len(shown_fixed):]]
            if remaining_fixed:
                rem_ids_str = ", ".join(remaining_fixed[:24])
                if len(remaining_fixed) > 24:
                    rem_ids_str += f" (+{len(remaining_fixed) - 24} more)"
                summary_line = f"  * Already closed (fixed): {rem_ids_str} ({len(remaining_fixed)} item(s))"
                if used + len(summary_line) + 1 <= budget:
                    lines_out.append(summary_line)
                    used += len(summary_line) + 1
        rendered = header_line + "\n".join(lines_out) + "\n"
        meta["chars_used"] = len(rendered)
        return rendered, meta

    # Tier 2 / Tier 3: Open items exceed budget -> drop verbose fixed items, prioritize ALL open IDs
    notice_reserve = 220
    avail_for_open = budget - len(header_line) - notice_reserve
    min_readable_per_item = 52
    if open_items and avail_for_open >= len(open_items) * (min_readable_per_item + 1):
        # Water-filling character allocation across all open items so short items stay full
        n_open = len(open_items)
        full_lens = [len(s) for s in full_open_lines]
        item_caps = [0] * n_open
        rem_chars = max(n_open * min_readable_per_item, avail_for_open - n_open)
        for pos, idx in enumerate(sorted(range(n_open), key=lambda k: full_lens[k])):
            share = rem_chars // (n_open - pos)
            alloc = full_lens[idx] if full_lens[idx] <= share else max(min_readable_per_item, share)
            item_caps[idx] = alloc
            rem_chars = max(0, rem_chars - alloc)

        truncated_ids: list[str] = []
        for idx, rec in enumerate(open_items):
            line_s, was_trunc = _render_open_bounded(rec, item_caps[idx])
            lines_out.append(line_s)
            if was_trunc:
                truncated_ids.append(rec["id"])
        meta["open_shown"] = len(open_items)
        meta["open_truncated_ids"] = truncated_ids
        if truncated_ids:
            t_ids_str = ", ".join(truncated_ids[:20])
            if len(truncated_ids) > 20:
                t_ids_str += f" (+{len(truncated_ids) - 20} more)"
            notice = (
                f"  ! BUDGET NOTICE: Details trimmed for open blocker(s): {t_ids_str} — "
                "if verification criteria are incomplete, keep status='unfixed' (do NOT assume fixed)."
            )
            used_now = len(header_line) + sum(len(x) + 1 for x in lines_out)
            if used_now + len(notice) + 1 <= budget:
                lines_out.append(notice)
            else:
                short_notice = f"  ! BUDGET NOTICE: Trimmed {t_ids_str}; keep unverified items 'unfixed'."
                lines_out.append(short_notice[: max(0, budget - used_now - 1)])
        rendered = header_line + "\n".join(lines_out) + "\n"
        meta["chars_used"] = len(rendered)
        return rendered, meta

    # Tier 3: Extreme budget exhaustion — render as many open items as fit, explicitly list ALL omitted IDs
    meta["budget_exhausted"] = True

    def _build_t3_warning(omitted_ids: list[str], max_warn_len: int) -> str:
        prefix = "  ! INCOMPLETE CHECKLIST (BUDGET EXHAUSTED): Omitted open ID(s): "
        suffix = " — keep status='unfixed'/unverified (do NOT approve)."
        ids_room = max(16, max_warn_len - len(prefix) - len(suffix))
        chosen_ids: list[str] = []
        used_ids = 0
        for oid in omitted_ids:
            add_len = len(oid) + (2 if chosen_ids else 0)
            if used_ids + add_len <= ids_room - 12 or not chosen_ids:
                chosen_ids.append(oid)
                used_ids += add_len
            else:
                break
        rem_cnt = len(omitted_ids) - len(chosen_ids)
        omitted_str = ", ".join(chosen_ids) if chosen_ids else "none"
        if rem_cnt > 0:
            omitted_str += f" (+{rem_cnt} more)"
        line = f"{prefix}{omitted_str}{suffix}"
        if len(line) > max_warn_len:
            short_prefix = "  ! BUDGET EXHAUSTED — Omitted: "
            short_suffix = " (keep 'unfixed')"
            room2 = max(8, max_warn_len - len(short_prefix) - len(short_suffix))
            line = f"{short_prefix}{omitted_str[:room2]}{short_suffix}"
        return line[:max_warn_len]

    warning_reserve = min(220, max(96, budget - len(header_line) - 1))
    used = len(header_line)
    shown_open = 0
    truncated_ids_t3: list[str] = []
    omitted_ids_t3: list[str] = []
    for rec in open_items:
        room = budget - used - warning_reserve - 2
        if room >= min_readable_per_item:
            cap = min(len(_render_open_full(rec)), max(min_readable_per_item, min(140, room)))
            line_s, was_trunc = _render_open_bounded(rec, cap)
            if used + len(line_s) + 1 + warning_reserve + 1 <= budget:
                lines_out.append(line_s)
                used += len(line_s) + 1
                shown_open += 1
                if was_trunc:
                    truncated_ids_t3.append(rec["id"])
                continue
        omitted_ids_t3.append(rec["id"])

    meta["open_shown"] = shown_open
    meta["open_truncated_ids"] = truncated_ids_t3
    meta["open_omitted_ids"] = omitted_ids_t3
    avail_warn = max(48, budget - used - 1)
    lines_out.append(_build_t3_warning(omitted_ids_t3, avail_warn))
    rendered = header_line + "\n".join(lines_out) + "\n"
    meta["chars_used"] = len(rendered)
    return rendered, meta


def _sync_pinned_required_fixes(
    pinned_ledger: list[dict[str, Any]],
    *,
    votes: list[dict[str, Any]],
    round_num: int,
    include_new_findings: bool = False,
) -> list[dict[str, Any]]:
    """Single source of truth for updating pinned-fix statuses and deduplicating/appending blockers.

    - Never drops blockers beyond a fixed 10-item cap: stores the complete ledger internally.
    - Updates status (`fixed`/`open`) fail-closed across all non-deduped external critic votes.
    - When `include_new_findings=True`:
        * If the ledger is empty (first revision round), pins all unique dissenting findings.
        * If the ledger already exists (later rounds), pins every new P0/P1 (or unlabelled
          `verified_regressions`) blocker from BOTH `verified_regressions` and `required_fixes`,
          deduplicating by canonical severity + body while merging evidence separately.
    """
    ext_votes = [
        vt for vt in (votes or [])
        if isinstance(vt, dict)
        and vt.get("external_cli_reviewed")
        and not vt.get("deduped_duplicate_model")
    ]

    # 1) Update statuses on existing pinned items from all external critic votes (fail-closed)
    if pinned_ledger and ext_votes:
        vote_statuses_by_pid: dict[str, list[str]] = {}
        for vt in ext_votes:
            seen_in_vote: dict[str, list[str]] = {}
            for ps in (vt.get("pinned_fixes_status") or []):
                if isinstance(ps, dict) and ps.get("id"):
                    pid_s = str(ps["id"]).strip()
                    st_s = str(ps.get("status") or "").strip().lower()
                    seen_in_vote.setdefault(pid_s, []).append(st_s)
            for item_p in pinned_ledger:
                pid_p = str(item_p.get("id") or "").strip()
                if not pid_p:
                    continue
                was_fixed = str(item_p.get("status") or "open").strip().lower() == "fixed"
                sts_here = seen_in_vote.get(pid_p) or []
                if len(sts_here) == 1 and sts_here[0] == "fixed":
                    if not vt.get("contradictory_approval_blocked") or was_fixed:
                        vote_statuses_by_pid.setdefault(pid_p, []).append("fixed")
                    else:
                        # Contradictory vote cannot close a still-open item!
                        vote_statuses_by_pid.setdefault(pid_p, []).append("unfixed")
                elif sts_here:
                    # Explicit `unfixed`, duplicate/conflicting, or invalid status -> re-open!
                    vote_statuses_by_pid.setdefault(pid_p, []).append("unfixed")
                elif not was_fixed:
                    # Missing confirmation for an OPEN pinned fix -> keep open!
                    vote_statuses_by_pid.setdefault(pid_p, []).append("missing")
        for item_p in pinned_ledger:
            pid_p = str(item_p.get("id") or "").strip()
            st_list = vote_statuses_by_pid.get(pid_p) or []
            if any(s in ("unfixed", "missing") for s in st_list):
                item_p["status"] = "open"
            elif st_list and all(s == "fixed" for s in st_list):
                item_p["status"] = "fixed"
                item_p.setdefault("fixed_in_round", round_num)

    if not include_new_findings:
        return pinned_ledger

    # 2) Collect & deduplicate newly reported blockers from dissenting external votes
    dissent_votes = [
        vt for vt in ext_votes
        if str(vt.get("vote") or "") in ("revise", "reject")
        or vt.get("contradictory_approval_blocked")
        or vt.get("has_p0_p1_blocker")
    ]
    if not dissent_votes:
        return pinned_ledger

    return _append_pinned_findings(pinned_ledger, dissent_votes, round_num)


def _append_pinned_findings(
    pinned_ledger: list[dict[str, Any]], dissent_votes: list[dict[str, Any]], round_num: int,
) -> list[dict[str, Any]]:
    """Canonicalize, filter and deduplicate findings for both live and restored ledgers."""
    ledger_was_empty = not pinned_ledger
    existing_by_body: dict[str, dict[str, Any]] = {}
    existing_by_dedup: dict[str, dict[str, Any]] = {}
    existing_id_set: set[str] = set()
    for item_p in pinned_ledger:
        pid_u = str(item_p.get("id") or "").strip().upper()
        if pid_u:
            existing_id_set.add(pid_u)
        cf = _canonicalize_critic_finding(
            str(item_p.get("text") or ""),
            severity=str(item_p.get("severity") or ""),
            evidence=str(item_p.get("evidence") or ""),
        )
        if cf["body_key"]:
            existing_by_body[cf["body_key"]] = item_p
        if cf["dedup_key"]:
            existing_by_dedup[cf["dedup_key"]] = item_p

    def _upsert_finding(finding: dict[str, str]) -> None:
        if not finding["text"] or not finding["body_key"]:
            return
        match = existing_by_dedup.get(finding["dedup_key"]) or existing_by_body.get(finding["body_key"])
        if match is not None:
            if finding["evidence"] and not str(match.get("evidence") or "").strip():
                match["evidence"] = finding["evidence"]
            if finding["severity"] in ("P0", "P1") and str(match.get("severity") or "") not in ("P0", "P1"):
                match["severity"] = finding["severity"]
            return
        next_id = len(pinned_ledger) + 1
        while f"F{next_id}" in existing_id_set:
            next_id += 1
        new_id_lbl = f"F{next_id}"
        entry: dict[str, Any] = {
            "id": new_id_lbl,
            "text": finding["text"],
            "status": "open",
            "round_added": round_num,
            **({"severity": finding["severity"]} if finding["severity"] else {}),
            **({"evidence": finding["evidence"]} if finding["evidence"] else {}),
        }
        pinned_ledger.append(entry)
        existing_id_set.add(new_id_lbl.upper())
        existing_by_body[finding["body_key"]] = entry
        if finding["dedup_key"]:
            existing_by_dedup[finding["dedup_key"]] = entry

    for vt in dissent_votes:
        # Process `verified_regressions` first so rich separate `evidence` attaches cleanly to the canonical finding
        for vr in (vt.get("verified_regressions") or []):
            if not isinstance(vr, dict):
                continue
            raw_fix = str(vr.get("fix") or vr.get("summary") or vr.get("description") or vr.get("evidence") or "").strip()
            raw_ev = str(vr.get("evidence") or "").strip()
            raw_sev = str(vr.get("severity") or "").strip()
            cf = _canonicalize_critic_finding(raw_fix, severity=raw_sev, evidence=raw_ev)
            if cf["severity"] in ("P2", "P3"):
                continue
            if not cf["severity"]:
                cf = _canonicalize_critic_finding(raw_fix, severity="P1", evidence=raw_ev)
            _upsert_finding(cf)

        for fx in (vt.get("required_fixes") or []):
            fxs = str(fx or "").strip()
            if not fxs:
                continue
            # Skip synthetic echoes referencing an already-pinned ID (e.g. "[F1] ...")
            m_fid = re.match(r"^\[(F\d+)\]\s*", fxs, re.IGNORECASE)
            if not ledger_was_empty and m_fid and m_fid.group(1).upper() in existing_id_set:
                continue
            cf = _canonicalize_critic_finding(fxs)
            if ledger_was_empty:
                if cf["severity"] in ("P2", "P3"):
                    continue
                _upsert_finding(cf)
            elif cf["severity"] in ("P0", "P1"):
                _upsert_finding(cf)

    return pinned_ledger


def _inspect_critic_vote_consistency(
    parsed: dict[str, Any],
    *,
    revision_round: int,
    pinned_ids: dict[str, str],
    open_pinned_ids: dict[str, str] | None = None,
    acceptance_review: dict[str, Any] | None = None,
    unverified_pinned_ids: set[str] | list[str] | tuple[str, ...] | None = None,
) -> dict[str, Any]:
    """Validate structured critic vote against P0/P1 blockers, required_fixes, and pinned_fixes_status.

    Guarantees:
      - Markdown formatting (`**P0**:`, `**P1**:`, `` `P0` ``, `*P1*`, etc.) is normalized BEFORE
        severity extraction across BOTH `verified_regressions` and `required_fixes`.
      - Only explicitly tagged `P2`/`P3` items in `verified_regressions` are moved to `deferred_improvements`;
        any P0/P1 or unlabelled regression stays a blocker regardless of text length.
      - Identical findings reported in both `verified_regressions` and `required_fixes` are deduplicated
        with separate `evidence` preservation.
      - Whenever open pinned fixes exist (ANY round, including Round 1 resumed from a checkpoint, and
        even beyond 10 total items!), EVERY open pinned fix must have a single unambiguous `status == 'fixed'`.
      - Any open pinned ID whose verification criteria were truncated or omitted from the critic checklist
        (`unverified_pinned_ids`) is forced to remain unverified (`unfixed`) and CANNOT be closed or approved.
      - Duplicate, conflicting (`fixed` + `unfixed`), or invalid statuses for ANY pinned ID fail closed.
    """
    raw_vote = str(parsed.get("vote") or "").strip().lower()
    raw_req_fixes = [
        str(x).strip()
        for x in (parsed.get("required_fixes") or [])
        if str(x).strip()
    ]
    req_findings = [_canonicalize_critic_finding(fx) for fx in raw_req_fixes]
    p01_req_findings = [f for f in req_findings if f["severity"] in ("P0", "P1")]
    has_p0_p1_in_req_fixes = bool(p01_req_findings)

    required_open_map = open_pinned_ids if open_pinned_ids is not None else pinned_ids
    unverified_set = {
        str(pid).strip()
        for pid in (unverified_pinned_ids or ())
        if str(pid).strip() in required_open_map
    }

    pinned_status_out: list[dict[str, str]] = []
    statuses_by_pid: dict[str, list[str]] = {}
    notes_by_pid: dict[str, str] = {}
    duplicate_pinned_ids: list[str] = []
    conflicting_pinned_ids: list[str] = []
    invalid_status_pinned_ids: list[str] = []
    pinned_status_raw = parsed.get("pinned_fixes_status")
    if pinned_ids and isinstance(pinned_status_raw, list):
        for ps in pinned_status_raw:
            if not isinstance(ps, dict):
                continue
            pid = str(ps.get("id") or "").strip()
            if pid not in pinned_ids:
                continue
            pst = str(ps.get("status") or "").strip().lower()
            note = str(ps.get("note") or "")[:_PINNED_NOTE_MAX_CHARS]
            if pid not in statuses_by_pid:
                statuses_by_pid[pid] = []
                notes_by_pid[pid] = note
            elif note and not notes_by_pid[pid]:
                notes_by_pid[pid] = note
            statuses_by_pid[pid].append(pst)
            if pst not in ("fixed", "unfixed") and pid not in invalid_status_pinned_ids:
                invalid_status_pinned_ids.append(pid)

        for pid in pinned_ids:
            seen_list = statuses_by_pid.get(pid) or []
            if not seen_list:
                continue
            if len(seen_list) > 1:
                duplicate_pinned_ids.append(pid)
                if len(set(seen_list)) > 1:
                    conflicting_pinned_ids.append(pid)
            # Fail-closed resolution: ONLY `fixed` if there is a single unambiguous 'fixed' entry
            # AND the critic checklist presented the item's full verification criteria!
            if pid in unverified_set:
                eff_st = "unfixed"
                base_note = notes_by_pid.get(pid, "")
                note_out = (
                    f"[unverified: checklist criteria truncated/omitted] {base_note}".strip()[:_PINNED_NOTE_MAX_CHARS]
                    if base_note
                    else "Unverified: checklist criteria truncated or omitted from critic prompt"
                )
            else:
                eff_st = "fixed" if (len(seen_list) == 1 and seen_list[0] == "fixed") else "unfixed"
                note_out = notes_by_pid.get(pid, "")
            pinned_status_out.append({
                "id": pid,
                "status": eff_st,
                "note": note_out,
            })

    proven_regressions_out: list[dict[str, str]] = []
    seen_reg_keys: set[str] = set()
    nonblocking_deferred: list[str] = []
    deferred_impr_raw = parsed.get("deferred_improvements")
    if isinstance(deferred_impr_raw, list):
        for di in deferred_impr_raw:
            sdi = str(di or "").strip()[:240]
            if sdi and sdi not in nonblocking_deferred:
                nonblocking_deferred.append(sdi)

    verified_regs_raw = parsed.get("verified_regressions")
    if isinstance(verified_regs_raw, list):
        for vr in verified_regs_raw:
            if not isinstance(vr, dict):
                continue
            raw_sev = str(vr.get("severity") or "").strip()
            evid = str(vr.get("evidence") or "").strip()
            fix_txt = str(vr.get("fix") or "").strip()
            desc_txt = str(vr.get("summary") or vr.get("description") or vr.get("issue") or "").strip()
            cf = _canonicalize_critic_finding(
                fix_txt or desc_txt or evid,
                severity=raw_sev,
                evidence=evid,
            )
            if cf["severity"] in ("P2", "P3"):
                # Only explicitly identified P2/P3 improvements are auto-deferred!
                cand_def = (fix_txt or desc_txt or evid)[:240]
                if cand_def and cand_def not in nonblocking_deferred:
                    nonblocking_deferred.append(cand_def)
            else:
                eff_sev = cf["severity"] if cf["severity"] in ("P0", "P1") else "P1"
                rk = f"{eff_sev}::{cf['body_key']}" if cf["body_key"] else f"{eff_sev}::{len(proven_regressions_out)}"
                if rk in seen_reg_keys:
                    continue
                seen_reg_keys.add(rk)
                proven_regressions_out.append({
                    "severity": eff_sev,
                    "evidence": cf["evidence"] or desc_txt or fix_txt or f"{eff_sev} regression reported by critic",
                    "fix": fix_txt or desc_txt or evid or f"Resolve reported {eff_sev} regression",
                })

    reported_map = {ps["id"]: ps["status"] for ps in pinned_status_out}
    unverified_open_ids = [pid for pid in required_open_map if pid in unverified_set]
    unfixed_pinned_ids = [pid for pid in pinned_ids if reported_map.get(pid) == "unfixed"]
    missing_pinned_ids = [pid for pid in required_open_map if pid not in reported_map] if required_open_map else []
    has_malformed_pinned = bool(duplicate_pinned_ids or conflicting_pinned_ids or invalid_status_pinned_ids)
    all_pinned_closed = (
        bool(pinned_ids)
        and not has_malformed_pinned
        and not unverified_open_ids
        and not unfixed_pinned_ids
        and all(reported_map.get(pid) == "fixed" for pid in required_open_map)
    )

    contradiction_reasons: list[str] = []
    if raw_vote == "approve":
        if acceptance_review is not None and not proposals.acceptance_confirmed(parsed, acceptance_review):
            contradiction_reasons.append("Approval requires acceptance_passed=true and acceptance_evidence naming the agreed symbol and observed result")
        if proven_regressions_out:
            sevs = ", ".join(sorted({r["severity"] for r in proven_regressions_out}))
            contradiction_reasons.append(
                f"Voted 'approve' while reporting {len(proven_regressions_out)} open {sevs} verified_regressions"
            )
        if raw_req_fixes:
            contradiction_reasons.append(
                f"Voted 'approve' while returning {len(raw_req_fixes)} non-empty required_fixes"
            )
        if pinned_ids:
            if unverified_open_ids:
                contradiction_reasons.append(
                    f"Voted 'approve' while pinned fix(es) had truncated/omitted checklist criteria and must remain unverified: {', '.join(unverified_open_ids)}"
                )
            if conflicting_pinned_ids:
                contradiction_reasons.append(
                    f"Voted 'approve' with conflicting pinned_fixes_status entries for: {', '.join(conflicting_pinned_ids)}"
                )
            elif duplicate_pinned_ids:
                contradiction_reasons.append(
                    f"Voted 'approve' with duplicate pinned_fixes_status entries for: {', '.join(duplicate_pinned_ids)}"
                )
            if invalid_status_pinned_ids:
                contradiction_reasons.append(
                    f"Voted 'approve' with invalid pinned_fixes_status value for: {', '.join(invalid_status_pinned_ids)}"
                )
            pure_unfixed = [
                pid for pid in unfixed_pinned_ids
                if pid not in duplicate_pinned_ids and pid not in invalid_status_pinned_ids and pid not in unverified_set
            ]
            if pure_unfixed:
                contradiction_reasons.append(
                    f"Voted 'approve' while pinned fix(es) remain unfixed: {', '.join(pure_unfixed)}"
                )
            pure_missing = [pid for pid in missing_pinned_ids if pid not in unverified_set]
            if pure_missing:
                contradiction_reasons.append(
                    f"Voted 'approve' without explicit 'fixed' confirmation in pinned_fixes_status for: {', '.join(pure_missing)}"
                )

    has_open_pinned = bool(pinned_ids and (unfixed_pinned_ids or missing_pinned_ids or unverified_open_ids or has_malformed_pinned))
    has_p0_p1_blocker = bool(proven_regressions_out or has_p0_p1_in_req_fixes or has_open_pinned)
    return {
        "raw_vote": raw_vote,
        "req_fixes": raw_req_fixes,
        "p01_req_findings": p01_req_findings,
        "has_p0_p1_in_req_fixes": has_p0_p1_in_req_fixes,
        "pinned_status_out": pinned_status_out,
        "proven_regressions_out": proven_regressions_out,
        "nonblocking_deferred": nonblocking_deferred,
        "reported_map": reported_map,
        "unverified_pinned_ids": unverified_open_ids,
        "unfixed_pinned_ids": unfixed_pinned_ids,
        "missing_pinned_ids": missing_pinned_ids,
        "duplicate_pinned_ids": duplicate_pinned_ids,
        "conflicting_pinned_ids": conflicting_pinned_ids,
        "invalid_status_pinned_ids": invalid_status_pinned_ids,
        "all_pinned_closed": all_pinned_closed,
        "contradiction_reasons": contradiction_reasons,
        "has_p0_p1_blocker": has_p0_p1_blocker,
    }


def _is_snapshot_stale(snapshot: dict[str, Any] | None, *, max_age_hours: float = 6.0) -> bool:
    if not snapshot:
        return True
    ts = str(snapshot.get("created_at") or "").strip()
    if not ts:
        return True
    try:
        dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        age_hours = (datetime.now(timezone.utc) - dt).total_seconds() / 3600.0
        return age_hours >= max_age_hours
    except ValueError:
        return True


def _factory_auto_merge(project_slug: str, profile: dict[str, Any]) -> bool:
    return project_slug == "factory" and profile.get("merge_policy") == "auto_merge_main"


def _main_available(git_root: Path) -> bool:
    branch = run_git(git_root, ["symbolic-ref", "-q", "HEAD"])
    return (branch.returncode == 0 and branch.stdout.strip() == "refs/heads/main"
            and not _live_repo_in_progress_git_op(git_root))


def _live_repo_dirty_paths(git_root: Path, *, include_generated: bool = False) -> list[str]:
    """Return non-benign dirty paths in the live repo so auto-merge never clobbers uncommitted work."""
    proc = subprocess.run(
        [get_git_bin(), "-C", str(git_root), "status", "--porcelain=v1", "-z", "-uall"],
        capture_output=True,
        timeout=20,
    )
    if proc.returncode != 0:
        return ["<git-status-failed>"]
    dirty: list[str] = []
    for entry in parse_porcelain_z(proc.stdout):
        xy = entry["xy"]
        rel = entry["path"]
        if "R" in xy and entry.get("orig_path"):
            dirty.append(entry["orig_path"])
        if include_generated:
            dirty.append(rel)
            continue
        if xy == "??" and _is_benign_build_path(rel):
            continue
        # Ignore transient runtime sqlite/logs & auto-generated Kaizen/Radar ledgers so auto-updates never block auto-merge
        if (
            rel.startswith(("data/", ".mission-artifacts/"))
            or rel.endswith(".tsbuildinfo")
            or rel in (
                "knowledge-base/lessons-learned/kaizen-auto-log.md",
                "knowledge-base/lessons-learned/factory-self-audit-log.md",
                "knowledge-base/tech-radar/multi-source-digest.md",
                "knowledge-base/tech-radar/github-watchlist.md",
            )
        ):
            continue
        dirty.append(rel)
    return dirty


def _is_factory_python_runtime_path(rel_path: str) -> bool:
    """Return True if a repo-relative Python file is loaded into the live dashboard process."""
    p = str(rel_path or "").replace("\\", "/").lstrip("./")
    if not p or p.startswith(("dashboard/data/", "dashboard/scripts/", "dashboard/mcp_servers/")):
        return False
    return p.startswith("dashboard/") and p.endswith(".py")


def _is_factory_reload_guard_path(rel_path: str) -> bool:
    """Return True if an uncommitted edit could be loaded or syntax-checked during auto-reload."""
    p = str(rel_path or "").replace("\\", "/").lstrip("./")
    if _is_factory_python_runtime_path(p):
        return True
    return p.startswith("dashboard/static/") and p.endswith((".js", ".mjs"))


def _live_repo_in_progress_git_op(git_root: Path) -> str:
    """Return active Git operation marker name if live repo is mid-merge/rebase/cherry-pick/revert."""
    git_entry = git_root / ".git"
    git_dir: Path | None = None
    if git_entry.is_dir():
        git_dir = git_entry
    elif git_entry.is_file():
        res = run_git(git_root, ["rev-parse", "--git-dir"], timeout=5.0)
        if res.returncode == 0 and res.stdout.strip():
            raw = Path(res.stdout.strip())
            git_dir = raw if raw.is_absolute() else (git_root / raw)
    if git_dir is None or not git_dir.is_dir():
        return ""
    for marker in ("MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "rebase-merge", "rebase-apply", "sequencer", "BISECT_START", "index.lock"):
        if (git_dir / marker).exists():
            return marker
    return ""


def _live_repo_unmerged_paths(git_root: Path) -> list[str]:
    """Return paths currently in an unmerged/conflicted index state in the live repo."""
    res = run_git(git_root, ["diff", "--name-only", "--diff-filter=U", "-z"], timeout=10.0)
    if res.returncode != 0:
        return ["<git-status-failed>"]
    return _norm_rel_paths(res.stdout.split("\0"))


def _branch_effective_touched_paths(
    git_root: Path,
    export_branch: str,
    fallback_paths: list[str] | None = None,
) -> list[str] | None:
    """Return the exact paths an exported Kaizen branch will modify when applied onto HEAD.

    Returns ``None`` (fail-closed) if Git cannot safely determine the branch diff.
    """
    fb = _norm_rel_paths(fallback_paths or [])
    branch_name = str(export_branch or "").strip()
    if not branch_name:
        return fb
    tip = run_git(git_root, ["rev-parse", "--verify", f"{branch_name}^{{commit}}"], timeout=10.0)
    if tip.returncode != 0:
        return fb
    sha = tip.stdout.strip()
    anc = run_git(git_root, ["merge-base", "--is-ancestor", sha, "HEAD"], timeout=10.0)
    if anc.returncode == 0:
        return []
    if anc.returncode != 1:
        return None
    parent = run_git(git_root, ["log", "-1", "--format=%s", f"{sha}^"], timeout=10.0)
    if parent.returncode == 0 and parent.stdout.strip().startswith(_OVERLAY_COMMIT_PREFIX):
        diff = run_git(git_root, ["diff", "--no-renames", "--name-only", "-z", f"{sha}^", sha], timeout=10.0)
    else:
        mb = run_git(git_root, ["merge-base", "HEAD", sha], timeout=10.0)
        if mb.returncode != 0 or not mb.stdout.strip():
            return None
        diff = run_git(git_root, ["diff", "--no-renames", "--name-only", "-z", mb.stdout.strip(), sha], timeout=10.0)
    if diff.returncode != 0:
        return None
    return sorted(set(_norm_rel_paths(diff.stdout.split("\0"))) | set(fb))


def _live_repo_blocking_dirty_paths(
    git_root: Path,
    target_paths: list[str] | None,
    *,
    all_dirty: list[str] | None = None,
) -> tuple[list[str], list[str], str]:
    """Classify live dirty paths into ``(all_dirty, blocking_dirty, active_git_op)``.

    Only dirty files that overlap ``target_paths`` (or active Git ops / unmerged entries / unknown diffs)
    block a clean-worktree merge + fast-forward into live ``main``.
    """
    dirty_list = list(all_dirty) if all_dirty is not None else _live_repo_dirty_paths(git_root)
    git_op = _live_repo_in_progress_git_op(git_root)
    if git_op:
        return dirty_list, (dirty_list if dirty_list else [f"<{git_op}>"]), git_op
    if not dirty_list:
        return [], [], ""
    if "<git-status-failed>" in dirty_list:
        return dirty_list, dirty_list, ""
    if target_paths is None:
        return dirty_list, dirty_list, ""
    unmerged = _live_repo_unmerged_paths(git_root)
    if "<git-status-failed>" in unmerged:
        return dirty_list, dirty_list, ""
    overlap = _paths_conflict(dirty_list, target_paths)
    blocking = sorted(set(overlap) | set(unmerged))
    return dirty_list, blocking, ""


def _check_live_dirty_syntax_for_factory(git_root: Path, dirty_paths: list[str]) -> dict[str, Any]:
    """Verify live uncommitted dashboard ``.py`` / ``.js`` files parse cleanly before Factory reload."""
    if not dirty_paths or "<git-status-failed>" in dirty_paths:
        return {"ok": True, "bad_files": [], "error": ""}
    py_rels = [
        p for p in dirty_paths
        if p.startswith("dashboard/") and p.endswith(".py") and (git_root / p).is_file()
    ]
    js_rels = [
        p for p in dirty_paths
        if p.startswith("dashboard/") and p.endswith((".js", ".mjs")) and (git_root / p).is_file()
    ]
    bad_files: list[str] = []
    details: list[str] = []
    if py_rels:
        syn = subprocess.run(
            [sys.executable, "-m", "py_compile", *[str(git_root / p) for p in py_rels]],
            cwd=str(git_root),
            capture_output=True,
            text=True,
            timeout=30,
        )
        if syn.returncode != 0:
            for p in py_rels:
                one = subprocess.run(
                    [sys.executable, "-m", "py_compile", str(git_root / p)],
                    cwd=str(git_root),
                    capture_output=True,
                    text=True,
                    timeout=15,
                )
                if one.returncode != 0:
                    bad_files.append(p)
                    details.append((one.stderr or one.stdout or "").strip()[:180])
            if not bad_files:
                bad_files.extend(py_rels[:4])
                details.append((syn.stderr or syn.stdout or "").strip()[:180])
    node_bin = shutil.which("node") if js_rels else None
    if node_bin and js_rels:
        for p in js_rels:
            jsyn = subprocess.run(
                [node_bin, "--check", str(git_root / p)],
                cwd=str(git_root),
                capture_output=True,
                text=True,
                timeout=15,
            )
            if jsyn.returncode != 0:
                bad_files.append(p)
                details.append((jsyn.stderr or jsyn.stdout or "").strip()[:180])
    if bad_files:
        detail_hint = f" ({details[0]})" if details and details[0] else ""
        return {
            "ok": False,
            "bad_files": bad_files,
            "error": (
                f"File chưa commit trên dashboard đang lỗi cú pháp ({', '.join(bad_files[:4])})"
                f"{detail_hint}; hãy sửa hoặc stash trước khi Merge tổng & Reload dashboard."
            ),
        }
    return {"ok": True, "bad_files": [], "error": ""}


def _sync_live_overlay_to_worktree(
    git_root: Path,
    wt_path: Path,
    *,
    project_slug: str = "",
) -> tuple[str, bool]:
    """Mirror uncommitted/untracked non-ignored live files into an isolated worktree as an ephemeral base commit.

    Never touches the live repo's HEAD, index, or working tree. Ensures specialists, Astra critics,
    and `verify_command` operate on the real current code even when `main` has uncommitted work.
    """
    proc = subprocess.run(
        [get_git_bin(), "-C", str(git_root), "status", "--porcelain=v1", "-z", "-uall"],
        capture_output=True,
        timeout=20,
    )
    if proc.returncode != 0:
        return "", False
    entries = parse_porcelain_z(proc.stdout)
    if not entries:
        return "", True

    is_factory = str(project_slug or "").strip().lower() == "factory"
    changed_any = False
    for entry in entries:
        xy = entry["xy"]
        rel = entry["path"].lstrip("./")
        if not rel or ".." in rel.split("/"):
            continue
        if _is_benign_build_path(rel):
            continue
        if rel.startswith(("data/", ".mission-artifacts/")) or rel.endswith(".tsbuildinfo"):
            continue
        if is_factory and rel.startswith(_FACTORY_OVERLAY_SKIP_PREFIXES):
            continue
        if is_sensitive_path(rel):
            continue
        src = git_root / rel
        dst = wt_path / rel
        if ("D" in xy and not src.exists()) or not src.exists():
            if dst.exists() and not dst.is_dir():
                try:
                    dst.unlink()
                    changed_any = True
                except OSError:
                    pass
            continue
        if src.is_symlink() or not src.is_file():
            continue
        try:
            if src.stat().st_size > 2 * 1024 * 1024:
                continue
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
            changed_any = True
        except OSError:
            continue

    if not changed_any:
        return "", True

    add_r = run_git(wt_path, ["add", "-A"])
    if add_r.returncode != 0:
        return "", False
    if run_git(wt_path, ["diff", "--cached", "--quiet"]).returncode == 0:
        return "", True
    c_r = run_git(
        wt_path,
        [
            "-c", "user.name=SoftwareFactory Kaizen",
            "-c", "user.email=kaizen@softwarefactory.local",
            "commit", "-m", f"{_OVERLAY_COMMIT_PREFIX} live working-tree overlay (ephemeral base)",
        ],
    )
    if c_r.returncode != 0:
        return "", False
    sha = run_git(wt_path, ["rev-parse", "HEAD"]).stdout.strip()
    return (sha, bool(sha))


def _ensure_project_git_repo(project_dir: Path, project_slug: str = "") -> Path:
    """Return project's git root, auto-initializing a clean `main` git repository if missing (for project repos)."""
    try:
        return resolve_git_root(project_dir)
    except ValueError:
        if project_slug == "factory":
            raise
    project_dir = Path(project_dir).resolve()
    if not project_dir.is_dir():
        raise FileNotFoundError(f"Project directory missing: {project_dir}")

    gitignore = project_dir / ".gitignore"
    if not gitignore.exists():
        gitignore.write_text(
            "node_modules/\n.next/\n.turbo/\n.data/\n.mission-artifacts/\ndist/\nbuild/\n__pycache__/\n.venv/\n*.tsbuildinfo\n.DS_Store\n",
            encoding="utf-8",
        )
    init_res = run_git(project_dir, ["init", "-b", "main"])
    if init_res.returncode != 0:
        raise RuntimeError(f"git init failed for {project_slug or project_dir.name}: {init_res.stderr[:200]}")
    run_git(project_dir, ["config", "user.name", "SoftwareFactory Kaizen"])
    run_git(project_dir, ["config", "user.email", "kaizen@softwarefactory.local"])
    run_git(project_dir, ["add", "-A"])
    commit_res = run_git(
        project_dir,
        [
            "-c", "user.name=SoftwareFactory Kaizen",
            "-c", "user.email=kaizen@softwarefactory.local",
            "commit", "--allow-empty", "-m", f"chore(init): initialize git baseline for {project_slug or project_dir.name}",
        ],
    )
    if commit_res.returncode != 0:
        raise RuntimeError(f"initial git commit failed for {project_dir}: {commit_res.stderr[:200]}")
    return project_dir


def _detect_default_verify_command(project_dir: Path) -> str:
    pkg_file = project_dir / "package.json"
    if pkg_file.is_file():
        try:
            scripts = json.loads(pkg_file.read_text(encoding="utf-8", errors="replace")).get("scripts") or {}
            cmds: list[str] = []
            if "typecheck" in scripts:
                cmds.append("npm run typecheck")
            if "test" in scripts:
                cmds.append("npm test")
            if cmds:
                return " && ".join(cmds)
        except (OSError, json.JSONDecodeError):
            pass
    if (project_dir / "tests").is_dir() and any((project_dir / "tests").glob("test_*.py")):
        return "python3 -m unittest discover -s tests"
    scripts_dir = project_dir / "scripts"
    if scripts_dir.is_dir():
        max_entries = 1024
        max_files = 64
        max_bytes = 512 * 1024
        candidates: list[Path] = []
        try:
            with os.scandir(scripts_dir) as entries:
                entry_count = 0
                for entry in entries:
                    entry_count += 1
                    if entry_count > max_entries:
                        return ""
                    if entry.is_dir(follow_symlinks=True):
                        # `unittest discover -s scripts` imports and recurses into any
                        # direct subpackage containing `__init__.py`, even when its
                        # name does not match `test_*.py`. Fail closed when any
                        # subpackage is present so discovery stays flat and in-scope.
                        if os.path.isfile(os.path.join(entry.path, "__init__.py")):
                            return ""
                        continue
                    name = entry.name
                    if (
                        name.startswith("test_")
                        and name.endswith(".py")
                        and re.fullmatch(r"test_\w*\.py", name)
                        and entry.is_file(follow_symlinks=True)
                    ):
                        candidates.append(Path(entry.path))
        except OSError:
            return ""
        if not candidates:
            return ""

        import ast

        try_types: tuple[type[ast.AST], ...] = (
            (ast.Try, ast.TryStar) if hasattr(ast, "TryStar") else (ast.Try,)
        )

        def _iter_scope_stmts(stmts: list[ast.stmt]) -> list[ast.stmt]:
            out: list[ast.stmt] = []
            for stmt in stmts:
                out.append(stmt)
                if isinstance(stmt, ast.If):
                    out.extend(_iter_scope_stmts(stmt.body))
                    out.extend(_iter_scope_stmts(stmt.orelse))
                elif isinstance(stmt, try_types):
                    out.extend(_iter_scope_stmts(stmt.body))
                    for handler in stmt.handlers:
                        out.extend(_iter_scope_stmts(handler.body))
                    out.extend(_iter_scope_stmts(stmt.orelse))
                    out.extend(_iter_scope_stmts(stmt.finalbody))
            return out

        def _is_unittest_base(
            base: ast.expr,
            mod_aliases: set[str],
            case_names: set[str],
        ) -> bool:
            if isinstance(base, ast.Name):
                return base.id in case_names
            if isinstance(base, ast.Attribute) and base.attr in ("TestCase", "IsolatedAsyncioTestCase"):
                if isinstance(base.value, ast.Name) and base.value.id in mod_aliases:
                    return True
                if (
                    isinstance(base.value, ast.Attribute)
                    and base.value.attr == "case"
                    and isinstance(base.value.value, ast.Name)
                    and base.value.value.id in mod_aliases
                ):
                    return True
            return False

        def _has_unittest_cases(file_path: Path) -> bool:
            try:
                if not file_path.is_file():
                    return False
                size = file_path.stat().st_size
                if size <= 0 or size > max_bytes:
                    return False
                with file_path.open("rb") as fh:
                    raw = fh.read(max_bytes + 1)
                if len(raw) > max_bytes:
                    return False
            except OSError:
                return False
            text = raw.decode("utf-8", errors="ignore")
            if "unittest" not in text:
                return False
            try:
                tree = ast.parse(text, filename=str(file_path))
            except (SyntaxError, ValueError, TypeError):
                return False

            mod_aliases: set[str] = set()
            case_names: set[str] = set()
            for stmt in _iter_scope_stmts(tree.body):
                if isinstance(stmt, ast.Import):
                    for alias in stmt.names:
                        if alias.name in ("unittest", "unittest.case"):
                            mod_aliases.add(alias.asname or "unittest")
                elif isinstance(stmt, ast.ImportFrom) and stmt.level == 0:
                    if stmt.module in ("unittest", "unittest.case"):
                        for alias in stmt.names:
                            if alias.name in ("TestCase", "IsolatedAsyncioTestCase"):
                                case_names.add(alias.asname or alias.name)
                            elif stmt.module == "unittest" and alias.name == "case":
                                mod_aliases.add(alias.asname or "case")
                elif isinstance(stmt, ast.ClassDef):
                    if any(_is_unittest_base(b, mod_aliases, case_names) for b in stmt.bases):
                        case_names.add(stmt.name)
                        for member in _iter_scope_stmts(stmt.body):
                            if isinstance(member, (ast.FunctionDef, ast.AsyncFunctionDef)) and member.name.startswith("test"):
                                return True
                elif (
                    isinstance(stmt, ast.FunctionDef)
                    and stmt.name == "load_tests"
                    and len(stmt.args.args) >= 3
                    and (mod_aliases or case_names)
                ):
                    return True
            return False

        candidates.sort()
        for cand in candidates[:max_files]:
            if _has_unittest_cases(cand):
                return "python3 -m unittest discover -s scripts -p 'test_*.py'"
    return ""


class FactoryMetaDirector:
    """Always-on Zero-Human Manager Agent orchestrating infinite 3D Kaizen loops."""

    def __init__(
        self,
        db: ControlPlaneDB,
        storage_guard: StorageGuard,
        governor: ResourceGovernor,
        worktree_mgr: WorktreeManager,
        mission_engine: Any = None,
        *,
        scout_engine: Any = None,
        knowledge_index: KnowledgeBaseIndex | None = None,
        sf_root: Path = SF_ROOT,
        notifier: TelegramExceptionNotifier | None = None,
        min_free_ram_mb: int | None = None,
        deploy_coordinator: DeployCoordinator | None = None,
    ) -> None:
        self.db = db
        self.guard = storage_guard
        self.governor = governor
        self.wt = worktree_mgr
        self.missions = mission_engine
        self.scout = scout_engine
        self.sf_root = Path(sf_root)
        self.knowledge = knowledge_index or KnowledgeBaseIndex(self.sf_root, self.db)
        self.governance = KaizenGovernanceService(self.db, self.sf_root)
        self.notifier = notifier or TelegramExceptionNotifier()
        self.compiler = ContextCompiler(
            resource_brief_provider=(
                scout_engine.build_agent_tooling_brief
                if scout_engine is not None and hasattr(scout_engine, "build_agent_tooling_brief")
                else None
            ),
            knowledge_brief_provider=self.knowledge.build_knowledge_brief,
        )
        self.budget = BudgetReservationStore(self.db)
        self.deploy_coord = deploy_coordinator or DeployCoordinator(
            barrier_path=self.guard.config.deploy_barrier_path,
        )
        self.min_free_ram_mb = max(
            1024,
            int(min_free_ram_mb if min_free_ram_mb is not None else DEFAULT_MIN_FREE_RAM_MB),
        )

        self._lock = threading.Lock()
        self._distill_lock = threading.Lock()
        self._suggestion_ingest_lock = threading.Lock()
        self._baseline_refresh_locks: dict[str, threading.Lock] = {}
        self._baseline_preflight_locks: dict[tuple[str, str, str], threading.Lock] = {}
        self._live_cycles: dict[str, dict[str, Any]] = {}
        self._cancel_events: dict[str, threading.Event] = {}
        self._active_cycle_slots: dict[str, str] = {}
        self._pending_workers: set[threading.Thread] = set()
        self._critic_cooldown_lock = threading.Lock()
        self._critic_gateway_cooldown: dict[str, dict[str, Any]] = {}
        self._baseline_preflight_cache: dict[tuple[str, str, str], dict[str, Any]] = {}
        self._overlay_baseline_cache: dict[tuple[str, str, str], dict[str, Any]] = {}
        self._codex_quota_cache: tuple[float, dict[str, Any]] | None = None
        self._pending_factory_deploy: dict[str, Any] | None = None
        self._last_factory_deploy: dict[str, Any] | None = None
        self._boot_head_sha: str = ""
        self._reload_first_needed_at: float | None = None
        self._last_auto_push: dict[str, Any] | None = None
        self._auto_push_next_retry_at: float = 0.0
        self._auto_push_lock = threading.Lock()
        self._deploy_fn: Callable[[dict[str, Any]], dict[str, Any]] | None = None
        self._push_fn: Callable[..., dict[str, Any]] | None = None
        self._sched_stop = threading.Event()
        self._sched_wake = threading.Event()
        self._sched_thread: threading.Thread | None = None
        self._last_manual_dispatch: dict[str, Any] | None = None
        self.deploy_coord.register_idle_callback(lambda _party: self._maybe_trigger_factory_auto_deploy())

    # ── Live Active Runs Visibility (Control Plane `/api/runs/active`) ────────

    def list_live_runs(self, *, project_slug: str = "") -> list[dict[str, Any]]:
        now_m = time.monotonic()
        with self._lock:
            items = list(self._live_cycles.values())
        out: list[dict[str, Any]] = []
        for it in items:
            if project_slug and it.get("project_slug") != project_slug:
                continue
            out.append({
                "id": it["cycle_id"],
                "source": "kaizen_director",
                "kind": "kaizen",
                "project_slug": it.get("project_slug") or "",
                "project_name": it.get("project_slug") or "",
                "opportunity_id": it.get("opportunity_id") or "",
                "slot_key": it.get("slot_key") or "",
                "feature_id": f"kaizen.{it.get('axis', 'space')}",
                "conversation_id": "",
                "conversation_title": "",
                "prompt_preview": it.get("title") or "",
                "execution_profile": "kaizen_optimize",
                "execution_mode": it.get("merge_policy") or "auto_branch",
                "adapter_id": it.get("adapter_id") or "kaizen_director",
                "model": it.get("model") or "",
                "execution_status": "cancelling" if it.get("cancelling") else "running",
                "stage": it.get("stage") or "Đang tối ưu 3D...",
                "steps": int(it.get("steps") or 0),
                "tokens_used": int(it.get("tokens_used") or 0),
                "estimated_stream_tokens": int(it.get("estimated_stream_tokens") or 0),
                "pre_critic_tokens": int(it.get("pre_critic_tokens") or 0),
                "exec_tokens": int(it.get("exec_tokens") or 0),
                "post_critic_tokens": int(it.get("post_critic_tokens") or 0),
                "queued_followups": 0,
                "planning_phase": it.get("axis") or "",
                "planning_round": 0,
                "planning_total_rounds": 0,
                "participants_status": it.get("participants_status") or [],
                "elapsed_ms": int(max(0.0, (now_m - float(it.get("started_mono", now_m))) * 1000.0)),
                "started_at": it.get("started_at") or "",
                "cancellable": True,
            })
        return out

    def cancel_live_run(self, cycle_id: str) -> dict[str, Any] | None:
        with self._lock:
            ev = self._cancel_events.get(cycle_id)
            rec = self._live_cycles.get(cycle_id)
            if ev is None or rec is None:
                return None
            ev.set()
            rec["cancelling"] = True
            rec["stage"] = "Đang hủy vòng Kaizen..."
            return {"cancelled": True, "cycle_id": cycle_id}

    def _register_live_cycle(self, cycle_id: str, meta: dict[str, Any]) -> threading.Event:
        ev = threading.Event()
        with self._lock:
            self._cancel_events[cycle_id] = ev
            self._live_cycles[cycle_id] = {**meta, "cycle_id": cycle_id, "started_mono": time.monotonic()}
        return ev

    def _update_live_cycle(self, cycle_id: str, **patch: Any) -> None:
        with self._lock:
            if cycle_id in self._live_cycles:
                self._live_cycles[cycle_id].update(patch)

    def _clear_live_cycle(self, cycle_id: str) -> None:
        with self._lock:
            self._live_cycles.pop(cycle_id, None)
            self._cancel_events.pop(cycle_id, None)

    def _record_cycle_live_tokens(
        self,
        cycle_id: str,
        tokens_used: int,
        *,
        pre_critic_tokens: int | None = None,
        exec_tokens: int | None = None,
        post_critic_tokens: int | None = None,
    ) -> None:
        """Persist & broadcast live token consumption during a running cycle (never stays stuck at 0 tok)."""
        clean_toks = max(0, int(tokens_used or 0))
        patch: dict[str, Any] = {
            "tokens_used": clean_toks,
            "estimated_stream_tokens": clean_toks,
        }
        if pre_critic_tokens is not None:
            patch["pre_critic_tokens"] = max(0, int(pre_critic_tokens))
        if exec_tokens is not None:
            patch["exec_tokens"] = max(0, int(exec_tokens))
        if post_critic_tokens is not None:
            patch["post_critic_tokens"] = max(0, int(post_critic_tokens))
        self._update_live_cycle(cycle_id, **patch)
        try:
            with self.db.transaction() as conn:
                conn.execute(
                    "UPDATE kaizen_cycles SET tokens_used = ? WHERE id = ?",
                    (clean_toks, cycle_id),
                )
        except Exception:
            pass

    def _make_cli_progress_handler(
        self,
        cycle_id: str,
        *,
        phase_prefix: str,
        base_tokens_getter: Callable[[], int] | None = None,
    ) -> Callable[[dict[str, Any]], None]:
        """Track live CLI steps & streamed output token estimates while an agent CLI turn is in flight."""
        acc = {"chars": 0}

        def _on_progress(prog: dict[str, Any]) -> None:
            if not cycle_id or not isinstance(prog, dict):
                return
            delta_txt = str(prog.get("text_delta") or prog.get("thought_delta") or prog.get("preview") or "")
            if delta_txt:
                acc["chars"] += len(delta_txt)
            base_tok = int(base_tokens_getter()) if base_tokens_getter is not None else 0
            est_tok = base_tok + max(0, acc["chars"] // 4)
            stage_txt = str(prog.get("stage") or "").strip()
            with self._lock:
                rec = self._live_cycles.get(cycle_id)
                if rec is None:
                    return
                if est_tok > int(rec.get("estimated_stream_tokens") or 0):
                    rec["estimated_stream_tokens"] = est_tok
                if prog.get("step"):
                    rec["steps"] = int(rec.get("steps") or 0) + 1
                if stage_txt and len(stage_txt) <= 180:
                    rec["stage"] = f"{phase_prefix}: {stage_txt}"

        return _on_progress

    def reconcile_interrupted_cycles(self) -> int:
        """Recover orphaned DB `running` cycles/opportunities & stale worktrees left behind after a server restart."""
        with self._lock:
            live_ids = set(self._live_cycles) | set(self._active_cycle_slots)
        now = utc_now_iso()
        requeued = 0
        orphaned_wts: list[tuple[str, str, str]] = []
        try:
            with self.db.transaction() as conn:
                # A CLI tick or another dashboard process may own work that
                # cannot appear in this instance's in-memory worker registry.
                owned_projects = {
                    lease["project_slug"] for lease in self.db.list_execution_leases()
                    if lease["lease_key"].startswith(DIRECTOR_SLOT_LEASE_PREFIX)
                    or lease["workload_kind"] in ("director_tick", "director_cycle")
                }
                rows = conn.execute(
                    "SELECT id, project_slug, opportunity_id, worktree_path, exported_branch FROM kaizen_cycles WHERE status = 'running'"
                ).fetchall()
                for r in rows:
                    cid = str(r["id"] or "")
                    if cid in live_ids or r["project_slug"] in owned_projects:
                        continue
                    conn.execute(
                        """
                        UPDATE kaizen_cycles
                           SET status = 'deferred',
                               outcome_class = ?,
                               failure_reason = CASE WHEN failure_reason = '' THEN 'interrupted_restart' ELSE failure_reason END,
                               summary = CASE WHEN summary = '' THEN 'Interrupted by server restart — requeued' ELSE summary END,
                               finished_at = COALESCE(finished_at, ?)
                         WHERE id = ? AND status = 'running'
                        """,
                        (OUTCOME_DEFERRED, now, cid),
                    )
                    requeued += 1
                    wt_str = str(r["worktree_path"] or "").strip()
                    if wt_str and not str(r["exported_branch"] or "").strip():
                        orphaned_wts.append((str(r["project_slug"] or ""), cid, wt_str))
                opp_rows = conn.execute(
                    "SELECT id, project_slug, last_cycle_id FROM kaizen_opportunities WHERE status = 'running'"
                ).fetchall()
                for o in opp_rows:
                    if str(o["last_cycle_id"] or "") in live_ids or o["project_slug"] in owned_projects:
                        continue
                    conn.execute(
                        """
                        UPDATE kaizen_opportunities
                           SET status = 'open',
                               cooldown_until = NULL,
                               attempt_count = MAX(0, attempt_count - 1),
                               updated_at = ?
                         WHERE id = ? AND status = 'running'
                        """,
                        (now, o["id"]),
                    )
        except Exception:
            pass
        # Best-effort cleanup of orphaned interrupted worktrees & unexported temporary branches
        for slug, cid, wt_str in orphaned_wts:
            try:
                pdir = self._resolve_project_dir(slug)
                git_root = resolve_git_root(pdir)
                wt_p = Path(wt_str)
                with _get_repo_merge_lock(git_root):
                    if wt_p.exists():
                        self.wt.remove_worktree(project_dir=git_root, worktree_path=wt_p)
                    else:
                        run_git(git_root, ["worktree", "prune"])
                    short_id = cid[-8:]
                    for axis_name in ("space", "time", "energy"):
                        run_git(git_root, ["branch", "-D", f"sf/kaizen-{axis_name}-{short_id}"])
            except Exception:
                pass
        try:
            self.budget.reconcile_orphaned(active_cycle_ids=live_ids)
        except Exception:
            pass
        return requeued

    # ── Global Director State & Unlimited / Optional Budget Governor ──────────

    def _ensure_director_row(self) -> dict[str, Any]:
        today = _utc_today_str()
        query = "SELECT * FROM kaizen_director_state WHERE id = 'global'"
        with self.db.connection() as conn:
            current = conn.execute(query).fetchone()
        # Polling status should not contend for SQLite's single writer slot.
        if current is None or current["budget_date_utc"] != today:
            with self.db.transaction() as conn:
                now = utc_now_iso()
                conn.execute(
                    """
                    INSERT OR IGNORE INTO kaizen_director_state (
                        id, enabled, paused_reason, daily_token_cap, tokens_used_today,
                        budget_date_utc, cycles_today, max_cycles_per_day, max_parallel_cycles,
                        focus_mode, mission_goal, updated_at
                    ) VALUES ('global', 0, 'Awaiting explicit activation', 0, 0, ?, 0, 0, ?, 'factory_first', ?, ?)
                    """,
                    (today, DEFAULT_MAX_PARALLEL_CYCLES, DEFAULT_FACTORY_MISSION_GOAL, now),
                )
                conn.execute(
                    """
                    UPDATE kaizen_director_state
                       SET budget_date_utc = ?, tokens_used_today = 0, cycles_today = 0, updated_at = ?
                     WHERE id = 'global' AND budget_date_utc != ?
                    """,
                    (today, now, today),
                )
                current = conn.execute(query).fetchone()
        row = dict(current)
        row["enabled"] = bool(row.get("enabled"))
        row["daily_token_cap"] = max(0, int(row.get("daily_token_cap") or 0))
        row["max_cycles_per_day"] = max(0, int(row.get("max_cycles_per_day") or 0))
        raw_par = row.get("max_parallel_cycles")
        row["max_parallel_cycles"] = max(
            1,
            min(
                MAX_PARALLEL_CYCLES_LIMIT,
                int(raw_par if raw_par is not None and int(raw_par) > 0 else DEFAULT_MAX_PARALLEL_CYCLES),
            ),
        )
        row["token_limit_unlimited"] = row["daily_token_cap"] <= 0
        row["cycle_limit_unlimited"] = row["max_cycles_per_day"] <= 0
        row["focus_mode"] = (
            str(row.get("focus_mode") or "factory_first").strip().lower()
            if str(row.get("focus_mode") or "").strip().lower() in VALID_FOCUS_MODES
            else "factory_first"
        )
        row["mission_goal"] = str(row.get("mission_goal") or "").strip() or DEFAULT_FACTORY_MISSION_GOAL
        row["last_self_audit_at"] = str(row.get("last_self_audit_at") or "")
        row["last_tick_summary"] = _safe_json_loads(row.get("last_tick_summary_json"), {})
        row["last_signal_digest"] = _safe_json_loads(row.get("last_signal_digest_json"), {})
        reserved_today = 0
        if hasattr(self, "budget"):
            try:
                reserved_today = self.budget.active_reserved_total(budget_date_utc=today)
            except Exception:
                reserved_today = 0
        row["reserved_tokens_today"] = reserved_today
        row["remaining_tokens_today"] = (
            None
            if row["token_limit_unlimited"]
            else max(0, int(row["daily_token_cap"]) - int(row["tokens_used_today"]) - reserved_today)
        )
        row["remaining_cycles_today"] = (
            None
            if row["cycle_limit_unlimited"]
            else max(0, int(row["max_cycles_per_day"]) - int(row["cycles_today"]))
        )
        return row

    def set_director_config(
        self,
        *,
        enabled: bool | None = None,
        paused_reason: str | None = None,
        daily_token_cap: int | None = None,
        max_cycles_per_day: int | None = None,
        max_parallel_cycles: int | None = None,
        focus_mode: str | None = None,
        mission_goal: str | None = None,
    ) -> dict[str, Any]:
        self._ensure_director_row()
        updates: list[str] = ["updated_at = ?"]
        params: list[Any] = [utc_now_iso()]
        if enabled is not None:
            updates.append("enabled = ?")
            params.append(1 if enabled else 0)
            if enabled and paused_reason is None:
                updates.append("paused_reason = ?")
                params.append("")
        if paused_reason is not None:
            updates.append("paused_reason = ?")
            params.append(str(paused_reason)[:300])
        if daily_token_cap is not None:
            raw_cap = int(daily_token_cap)
            # 0 (or <= 0) means UNLIMITED tokens; positive values enforce an explicit daily cap
            cap = 0 if raw_cap <= 0 else max(10_000, min(500_000_000, raw_cap))
            updates.append("daily_token_cap = ?")
            params.append(cap)
        if max_cycles_per_day is not None:
            raw_mx = int(max_cycles_per_day)
            # 0 (or <= 0) means UNLIMITED daily cycles
            mx = 0 if raw_mx <= 0 else max(1, min(1000, raw_mx))
            updates.append("max_cycles_per_day = ?")
            params.append(mx)
        if max_parallel_cycles is not None:
            par = max(1, min(MAX_PARALLEL_CYCLES_LIMIT, int(max_parallel_cycles)))
            updates.append("max_parallel_cycles = ?")
            params.append(par)
        if focus_mode is not None:
            fm = str(focus_mode).strip().lower()
            if fm not in VALID_FOCUS_MODES:
                raise ValueError(f"Invalid focus_mode: {focus_mode!r} (expected one of {VALID_FOCUS_MODES})")
            updates.append("focus_mode = ?")
            params.append(fm)
        if mission_goal is not None:
            mg = str(mission_goal).strip()[:1200] or DEFAULT_FACTORY_MISSION_GOAL
            updates.append("mission_goal = ?")
            params.append(mg)
        with self.db.transaction() as conn:
            conn.execute(f"UPDATE kaizen_director_state SET {', '.join(updates)} WHERE id = 'global'", params)
        if enabled is True or any(v is not None for v in (max_parallel_cycles, max_cycles_per_day, daily_token_cap)):
            self.wake_scheduler()
        return self.get_director_status()

    def _record_director_usage(
        self,
        *,
        tokens_delta: int = 0,
        cycles_delta: int = 0,
        merged_delta: int = 0,
        discarded_delta: int = 0,
        rollback_delta: int = 0,
    ) -> None:
        self._ensure_director_row()
        with self.db.transaction() as conn:
            conn.execute(
                """
                UPDATE kaizen_director_state
                   SET tokens_used_today = tokens_used_today + ?,
                       cycles_today = cycles_today + ?,
                       total_merged_cycles = total_merged_cycles + ?,
                       total_discarded_cycles = total_discarded_cycles + ?,
                       total_rollbacks = total_rollbacks + ?,
                       updated_at = ?
                 WHERE id = 'global'
                """,
                (
                    max(0, int(tokens_delta)),
                    max(0, int(cycles_delta)),
                    max(0, int(merged_delta)),
                    max(0, int(discarded_delta)),
                    max(0, int(rollback_delta)),
                    utc_now_iso(),
                ),
            )

    def _hydrate_profile(self, row: dict[str, Any]) -> dict[str, Any]:
        return {
            "project_slug": row["project_slug"],
            "enabled": bool(row.get("enabled")),
            "merge_policy": row.get("merge_policy") or "auto_branch",
            "reference_urls": _safe_json_loads(row.get("reference_urls_json"), []),
            "axes_weights": _safe_json_loads(row.get("axes_weights_json"), {"space": 1.0, "time": 1.0, "energy": 1.0}),
            "tolerances": _safe_json_loads(row.get("tolerances_json"), dict(DEFAULT_TOLERANCES)),
            "min_improvement_pct": float(row.get("min_improvement_pct") or 3.0),
            "daily_token_budget": max(0, int(row.get("daily_token_budget") if row.get("daily_token_budget") is not None else 0)),
            "max_cycles_per_day": max(0, int(row.get("max_cycles_per_day") if row.get("max_cycles_per_day") is not None else 0)),
            "cooldown_minutes": int(row.get("cooldown_minutes") or 60),
            "immutable_test_globs": _safe_json_loads(
                row.get("immutable_test_globs_json"),
                ["tests/**", "__tests__/**", "e2e/**", "project-os/verification/**"],
            ),
            "verify_command": row.get("verify_command") or "",
            "benchmark_url": row.get("benchmark_url") or "",
            "config": _safe_json_loads(row.get("config_json"), {}),
            "created_at": row.get("created_at") or "",
            "updated_at": row.get("updated_at") or "",
        }

    def _resolve_project_dir(self, project_slug: str) -> Path:
        proj = self.db.get_project_by_slug(project_slug)
        if not proj:
            try:
                self.db.sync_projects_from_manifest(self.sf_root)
                proj = self.db.get_project_by_slug(project_slug)
            except Exception:
                proj = None
        if proj and proj.get("canonical_path"):
            p = Path(proj["canonical_path"]).resolve()
            if p.is_dir():
                return p
        for cat in ("products", "learning", "automation", "ai", "tools"):
            cand = (self.sf_root / "projects" / cat / project_slug).resolve()
            if cand.is_dir():
                return cand
        raise FileNotFoundError(f"Unknown or missing project directory for slug: {project_slug}")

    def get_or_create_profile(self, project_slug: str) -> dict[str, Any]:
        slug = str(project_slug or "").strip()
        if not slug:
            raise ValueError("project_slug is required")
        with self.db.connection() as conn:
            row = conn.execute("SELECT * FROM kaizen_profiles WHERE project_slug = ?", (slug,)).fetchone()
            if row:
                return self._hydrate_profile(dict(row))

        preset = DEFAULT_PILOT_PROFILES.get(slug) or {}
        verify_cmd = str(preset.get("verify_command") or "")
        if not verify_cmd:
            try:
                verify_cmd = _detect_default_verify_command(self._resolve_project_dir(slug))
            except Exception:
                verify_cmd = ""

        now = utc_now_iso()
        with self.db.transaction() as conn:
            conn.execute(
                """
                INSERT OR IGNORE INTO kaizen_profiles (
                    project_slug, enabled, merge_policy, reference_urls_json, axes_weights_json,
                    tolerances_json, min_improvement_pct, daily_token_budget, max_cycles_per_day,
                    cooldown_minutes, immutable_test_globs_json, verify_command, benchmark_url,
                    config_json, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    slug,
                    int(preset.get("enabled", 1)),
                    str(preset.get("merge_policy", "auto_branch")),
                    json.dumps(preset.get("reference_urls", []), ensure_ascii=False),
                    json.dumps(preset.get("axes_weights", {"space": 1.0, "time": 1.0, "energy": 1.0}), ensure_ascii=False),
                    json.dumps(preset.get("tolerances", DEFAULT_TOLERANCES), ensure_ascii=False),
                    float(preset.get("min_improvement_pct", 3.0)),
                    int(preset.get("daily_token_budget", 0)),
                    int(preset.get("max_cycles_per_day", 0)),
                    int(preset.get("cooldown_minutes", 60)),
                    json.dumps(
                        preset.get("immutable_test_globs", ["tests/**", "__tests__/**", "e2e/**", "project-os/verification/**"]),
                        ensure_ascii=False,
                    ),
                    verify_cmd,
                    str(preset.get("benchmark_url", "")),
                    json.dumps({}, ensure_ascii=False),
                    now,
                    now,
                ),
            )
            row = conn.execute("SELECT * FROM kaizen_profiles WHERE project_slug = ?", (slug,)).fetchone()
        return self._hydrate_profile(dict(row))

    def upsert_profile(self, project_slug: str, patch: dict[str, Any]) -> dict[str, Any]:
        cur = self.get_or_create_profile(project_slug)
        merge_policy = str(patch.get("merge_policy") or cur["merge_policy"]).strip()
        if merge_policy not in ("auto_merge_main", "auto_branch", "shadow_report"):
            raise ValueError(f"Invalid merge_policy: {merge_policy!r}")

        enabled = cur["enabled"] if "enabled" not in patch else bool(patch["enabled"])
        ref_urls = patch.get("reference_urls") if isinstance(patch.get("reference_urls"), list) else cur["reference_urls"]
        axes_w = patch.get("axes_weights") if isinstance(patch.get("axes_weights"), dict) else cur["axes_weights"]
        tols = patch.get("tolerances") if isinstance(patch.get("tolerances"), dict) else cur["tolerances"]
        imm_globs = (
            patch.get("immutable_test_globs")
            if isinstance(patch.get("immutable_test_globs"), list)
            else cur["immutable_test_globs"]
        )
        min_imp = float(patch.get("min_improvement_pct", cur["min_improvement_pct"]))
        raw_daily_tok = int(patch.get("daily_token_budget", cur["daily_token_budget"]))
        daily_tok = 0 if raw_daily_tok <= 0 else max(10_000, raw_daily_tok)
        raw_max_cyc = int(patch.get("max_cycles_per_day", cur["max_cycles_per_day"]))
        max_cyc = 0 if raw_max_cyc <= 0 else max(1, raw_max_cyc)
        cd_min = max(1, int(patch.get("cooldown_minutes", cur["cooldown_minutes"])))
        verify_cmd = str(patch.get("verify_command", cur["verify_command"])).strip()
        bench_url = str(patch.get("benchmark_url", cur["benchmark_url"])).strip()

        with self.db.transaction() as conn:
            conn.execute(
                """
                UPDATE kaizen_profiles
                   SET enabled = ?, merge_policy = ?, reference_urls_json = ?, axes_weights_json = ?,
                       tolerances_json = ?, min_improvement_pct = ?, daily_token_budget = ?,
                       max_cycles_per_day = ?, cooldown_minutes = ?, immutable_test_globs_json = ?,
                       verify_command = ?, benchmark_url = ?, updated_at = ?
                 WHERE project_slug = ?
                """,
                (
                    1 if enabled else 0,
                    merge_policy,
                    json.dumps([str(u).strip() for u in ref_urls if str(u).strip()][:10], ensure_ascii=False),
                    json.dumps(axes_w, ensure_ascii=False),
                    json.dumps(tols, ensure_ascii=False),
                    max(0.5, min(80.0, min_imp)),
                    daily_tok,
                    max_cyc,
                    cd_min,
                    json.dumps([str(g).strip() for g in imm_globs if str(g).strip()][:30], ensure_ascii=False),
                    verify_cmd[:400],
                    bench_url[:300],
                    utc_now_iso(),
                    project_slug,
                ),
            )
        return self.get_or_create_profile(project_slug)

    # ── Snapshots & Opportunity Persistence ───────────────────────────────────

    def _get_baseline_refresh_lock(self, project_slug: str) -> threading.Lock:
        with self._lock:
            lk = self._baseline_refresh_locks.get(project_slug)
            if lk is None:
                lk = threading.Lock()
                self._baseline_refresh_locks[project_slug] = lk
            return lk

    def _get_baseline_preflight_lock(self, cache_key: tuple[str, str, str]) -> threading.Lock:
        with self._lock:
            lk = self._baseline_preflight_locks.get(cache_key)
            if lk is None:
                if len(self._baseline_preflight_locks) > 64:
                    self._baseline_preflight_locks.clear()
                lk = threading.Lock()
                self._baseline_preflight_locks[cache_key] = lk
            return lk

    def get_baseline_health(self, project_slug: str) -> dict[str, Any]:
        """Return persisted shared baseline health state for `project_slug`."""
        try:
            with self.db.connection() as conn:
                row = conn.execute(
                    "SELECT * FROM kaizen_baseline_health WHERE project_slug = ?",
                    (project_slug,),
                ).fetchone()
            if row:
                return dict(row)
        except Exception:
            pass
        return {
            "project_slug": project_slug,
            "status": "healthy",
            "tree_sha": "",
            "base_sha": "",
            "verify_command": "",
            "failure_signature": "",
            "error_summary": "",
            "output_tail": "",
            "fix_opportunity_id": "",
            "affected_cycles_count": 0,
            "detected_at": "",
            "updated_at": "",
        }

    def _record_baseline_healthy(
        self,
        project_slug: str,
        *,
        tree_sha: str = "",
        base_sha: str = "",
        verify_command: str = "",
    ) -> None:
        now = utc_now_iso()
        try:
            with self.db.transaction() as conn:
                conn.execute(
                    """
                    INSERT INTO kaizen_baseline_health (
                        project_slug, status, tree_sha, base_sha, verify_command,
                        failure_signature, error_summary, output_tail, fix_opportunity_id,
                        affected_cycles_count, detected_at, updated_at
                    ) VALUES (?, 'healthy', ?, ?, ?, '', '', '', '', 0, '', ?)
                    ON CONFLICT(project_slug) DO UPDATE SET
                        status = 'healthy',
                        tree_sha = CASE WHEN excluded.tree_sha != '' THEN excluded.tree_sha ELSE kaizen_baseline_health.tree_sha END,
                        base_sha = CASE WHEN excluded.base_sha != '' THEN excluded.base_sha ELSE kaizen_baseline_health.base_sha END,
                        verify_command = CASE WHEN excluded.verify_command != '' THEN excluded.verify_command ELSE kaizen_baseline_health.verify_command END,
                        failure_signature = '',
                        error_summary = '',
                        output_tail = '',
                        fix_opportunity_id = '',
                        affected_cycles_count = 0,
                        updated_at = excluded.updated_at
                    """,
                    (project_slug, tree_sha, base_sha, verify_command[:400], now),
                )
                # Retire any stale open/cooldown baseline_health_fix tasks once baseline is verified healthy!
                conn.execute(
                    """
                    UPDATE kaizen_opportunities
                       SET status = 'superseded',
                           cooldown_until = NULL,
                           resolution_kind = CASE WHEN COALESCE(resolution_kind, '') = '' THEN 'direct_fixed' ELSE resolution_kind END,
                           updated_at = ?
                     WHERE project_slug = ?
                       AND category = ?
                       AND status IN ('open', 'cooldown')
                    """,
                    (now, project_slug, BASELINE_FIX_CATEGORY),
                )
        except Exception:
            pass

    def _extract_baseline_fix_target_paths(
        self,
        project_slug: str,
        output_tail: str,
        profile: dict[str, Any] | None = None,
    ) -> list[str]:
        """Extract plausible non-immutable production file paths cited in a baseline test traceback."""
        try:
            pdir = self._resolve_project_dir(project_slug).resolve()
        except Exception:
            return []
        imm_globs = list((profile or {}).get("immutable_test_globs") or [])

        def _is_test_rel(rel_p: str) -> bool:
            return any(glob.fnmatch.fnmatch(rel_p, g) for g in imm_globs) or Path(rel_p).name.startswith("test_")

        def _resolve_repo_rel(raw_match: str) -> str:
            rel = raw_match.lstrip("./")
            if str(pdir) in raw_match:
                try:
                    rel = str(Path(raw_match).resolve().relative_to(pdir)).replace("\\", "/")
                except Exception:
                    return ""
            elif raw_match.startswith("/"):
                # Worktree checkout path: match longest existing repo-relative suffix under pdir
                parts = [p for p in raw_match.split("/") if p]
                rel = ""
                for idx in range(len(parts)):
                    cand = "/".join(parts[idx:])
                    if ".." not in cand.split("/") and (pdir / cand).is_file():
                        rel = cand
                        break
            if not rel or ".." in rel.split("/") or is_sensitive_path(rel):
                return ""
            try:
                resolved = (pdir / rel).resolve()
                resolved.relative_to(pdir)
            except Exception:
                return ""
            return rel if resolved.is_file() else ""

        found: list[str] = []
        cited_tests: list[str] = []
        for match in re.findall(r"([A-Za-z0-9_./-]+\.(?:py|js|mjs|ts|tsx|jsx))", str(output_tail or "")):
            rel = _resolve_repo_rel(match)
            if not rel:
                continue
            if _is_test_rel(rel):
                if rel not in cited_tests and len(cited_tests) < 5:
                    cited_tests.append(rel)
                continue
            if rel not in found:
                found.append(rel)
            if len(found) >= 5:
                break

        # When a baseline assertion fails inside a test file (e.g. unittest traceback only cites tests/test_app.py),
        # trace direct local imports from the cited test file(s) to ground a narrow production target scope.
        if not found and cited_tests:
            for test_rel in cited_tests:
                try:
                    snippet = (pdir / test_rel).read_text(encoding="utf-8", errors="ignore")[:8192]
                except OSError:
                    continue
                if test_rel.endswith(".py"):
                    py_mods = re.findall(
                        r"^\s*(?:from\s+([A-Za-z0-9_.]+)\s+import|import\s+([A-Za-z0-9_.]+))",
                        snippet,
                        flags=re.M,
                    )
                    for m_from, m_imp in py_mods:
                        mod = (m_from or m_imp or "").strip().lstrip(".")
                        if not mod:
                            continue
                        parts = [p for p in mod.split(".") if p]
                        candidates: list[str] = []
                        if parts:
                            candidates.append("/".join(parts) + ".py")
                            candidates.append("/".join(parts) + "/__init__.py")
                        if len(parts) > 1:
                            candidates.append("/".join(parts[:-1]) + ".py")
                        for cand in candidates:
                            c_rel = _resolve_repo_rel(cand)
                            if c_rel and not _is_test_rel(c_rel) and c_rel not in found:
                                found.append(c_rel)
                                break
                        if len(found) >= 5:
                            break
                else:
                    js_specs = re.findall(
                        r"""(?:from\s+['"](\.[^'"]+)['"]|require\(\s*['"](\.[^'"]+)['"]\s*\))""",
                        snippet,
                    )
                    test_parent = (pdir / test_rel).parent
                    for s1, s2 in js_specs:
                        spec = (s1 or s2 or "").strip()
                        if not spec:
                            continue
                        base_cand = test_parent / spec
                        for ext in ("", ".ts", ".tsx", ".js", ".mjs", ".jsx", "/index.ts", "/index.js"):
                            try:
                                rp = Path(str(base_cand) + ext).resolve()
                                rel_c = str(rp.relative_to(pdir)).replace("\\", "/")
                            except Exception:
                                continue
                            if rp.is_file() and not is_sensitive_path(rel_c) and not _is_test_rel(rel_c) and rel_c not in found:
                                found.append(rel_c)
                                break
                        if len(found) >= 5:
                            break
                if len(found) >= 5:
                    break

        if not found and project_slug == "factory":
            for fallback_p in (
                "dashboard/control_plane/mission_playbooks.py",
                "dashboard/control_plane/autonomous_director.py",
            ):
                if (pdir / fallback_p).is_file():
                    found.append(fallback_p)
        return found

    def _record_baseline_failure_and_coordinate(
        self,
        project_slug: str,
        *,
        tree_sha: str,
        base_sha: str,
        verify_command: str,
        error_summary: str,
        output_tail: str,
        failure_signature: str,
        profile: dict[str, Any] | None = None,
        exclude_cycle_id: str = "",
    ) -> dict[str, Any]:
        """Persist shared `BASELINE_FAILED`, stop sibling workers on the broken tree, and create a SINGLE baseline-fix task."""
        now = utc_now_iso()
        sig = str(failure_signature or "").strip() or _extract_baseline_failure_signature(output_tail)
        norm_cmd = str(verify_command or "").strip()
        rc_key = f"baseline::{tree_sha[:16]}::{sig[:80]}"
        target_paths = self._extract_baseline_fix_target_paths(project_slug, output_tail, profile=profile)
        est = estimate_opportunity_tokens(
            self.db,
            project_slug=project_slug,
            category=BASELINE_FIX_CATEGORY,
            target_paths=target_paths,
            title=f"[Baseline Fix] {sig}",
        )
        base_fp = _fingerprint(project_slug, "energy", BASELINE_FIX_CATEGORY, tree_sha, norm_cmd, sig)
        fix_opp_id = ""
        try:
            # 1. Reuse an ACTIVE (`open`/`running`/`cooldown`) baseline_health_fix task for this exact broken tree + sig.
            #    NEVER reuse an already-`merged` or `superseded` historical fix task!
            with self.db.connection() as conn:
                active_ex = conn.execute(
                    """
                    SELECT id FROM kaizen_opportunities
                     WHERE project_slug = ? AND category = ?
                       AND status IN ('open', 'running', 'cooldown')
                       AND attempt_count < ?
                       AND (fingerprint = ? OR root_cause_key = ?)
                     ORDER BY created_at DESC LIMIT 1
                    """,
                    (project_slug, BASELINE_FIX_CATEGORY, _MAX_OPPORTUNITY_ATTEMPTS, base_fp, rc_key),
                ).fetchone()
                if active_ex:
                    fix_opp_id = str(active_ex["id"])
                else:
                    hist_ex = conn.execute(
                        "SELECT id FROM kaizen_opportunities WHERE project_slug = ? AND fingerprint = ? LIMIT 1",
                        (project_slug, base_fp),
                    ).fetchone()
                    fp = (
                        _fingerprint(
                            project_slug, "energy", BASELINE_FIX_CATEGORY, tree_sha, norm_cmd, sig, new_id("recur")
                        )
                        if hist_ex
                        else base_fp
                    )
            if not fix_opp_id:
                fix_item = {
                    "project_slug": project_slug,
                    "axis": "energy",
                    "playbook_key": "energy-architecture-hardener",
                    "category": BASELINE_FIX_CATEGORY,
                    "title": f"[Baseline Fix] Resolve shared failing baseline check: {sig}"[:175],
                    "description": (
                        f"Baseline verification failed on tree {tree_sha[:12]} before edits ({error_summary[:240]}). "
                        "Fix ONLY the root production defect causing this baseline failure without modifying immutable tests."
                    )[:600],
                    "target_paths": target_paths,
                    "evidence": {
                        "opportunity_mode": "reliability_upgrade",
                        "baseline_failed": True,
                        "tree_sha": tree_sha,
                        "base_sha": base_sha,
                        "failure_signature": sig,
                        "verify_command": norm_cmd[:400],
                        "output_tail": str(output_tail or "")[-1400:],
                    },
                    "expected_gain_pct": 35.0,
                    "estimated_tokens": est["estimated_tokens"],
                    "roi_score": 999.0,
                    "fingerprint": fp,
                    "root_cause_key": rc_key,
                }
                saved = self._upsert_opportunities(project_slug, [fix_item])
                if saved:
                    fix_opp_id = str(saved[0]["id"])
                else:
                    with self.db.connection() as conn:
                        ex_open = conn.execute(
                            """
                            SELECT id FROM kaizen_opportunities
                             WHERE project_slug = ? AND category = ?
                               AND status IN ('open', 'running', 'cooldown')
                               AND attempt_count < ?
                               AND (fingerprint = ? OR root_cause_key = ?)
                             ORDER BY created_at DESC LIMIT 1
                            """,
                            (project_slug, BASELINE_FIX_CATEGORY, _MAX_OPPORTUNITY_ATTEMPTS, fp, rc_key),
                        ).fetchone()
                        if ex_open:
                            fix_opp_id = str(ex_open["id"])
        except Exception:
            fix_opp_id = ""

        try:
            with self.db.transaction() as conn:
                conn.execute(
                    """
                    INSERT INTO kaizen_baseline_health (
                        project_slug, status, tree_sha, base_sha, verify_command,
                        failure_signature, error_summary, output_tail, fix_opportunity_id,
                        affected_cycles_count, detected_at, updated_at
                    ) VALUES (?, 'failed', ?, ?, ?, ?, ?, ?, ?, 1, ?, ?)
                    ON CONFLICT(project_slug) DO UPDATE SET
                        status = 'failed',
                        tree_sha = excluded.tree_sha,
                        base_sha = excluded.base_sha,
                        verify_command = excluded.verify_command,
                        failure_signature = excluded.failure_signature,
                        error_summary = excluded.error_summary,
                        output_tail = excluded.output_tail,
                        fix_opportunity_id = CASE
                            WHEN excluded.fix_opportunity_id != '' THEN excluded.fix_opportunity_id
                            ELSE kaizen_baseline_health.fix_opportunity_id
                        END,
                        affected_cycles_count = CASE
                            WHEN kaizen_baseline_health.status = 'failed'
                             AND kaizen_baseline_health.tree_sha = excluded.tree_sha
                            THEN kaizen_baseline_health.affected_cycles_count + 1
                            ELSE 1
                        END,
                        detected_at = CASE
                            WHEN kaizen_baseline_health.status = 'failed'
                             AND kaizen_baseline_health.tree_sha = excluded.tree_sha
                             AND kaizen_baseline_health.detected_at != ''
                            THEN kaizen_baseline_health.detected_at
                            ELSE excluded.detected_at
                        END,
                        updated_at = excluded.updated_at
                    """,
                    (
                        project_slug,
                        tree_sha,
                        base_sha,
                        verify_command[:400],
                        sig[:160],
                        error_summary[:400],
                        str(output_tail or "")[-1400:],
                        fix_opp_id,
                        now,
                        now,
                    ),
                )
                if fix_opp_id:
                    # Retire older open/cooldown baseline_health_fix tasks so only the current active fix remains!
                    conn.execute(
                        """
                        UPDATE kaizen_opportunities
                           SET status = 'superseded',
                               cooldown_until = NULL,
                               resolution_kind = CASE WHEN COALESCE(resolution_kind, '') = '' THEN 'superseded' ELSE resolution_kind END,
                               updated_at = ?
                         WHERE project_slug = ?
                           AND category = ?
                           AND id != ?
                           AND status IN ('open', 'cooldown')
                        """,
                        (now, project_slug, BASELINE_FIX_CATEGORY, fix_opp_id),
                    )
        except Exception:
            pass

        # Stop sibling non-baseline-fix workers currently running on the exact same broken tree!
        stopped_siblings: list[str] = []
        with self._lock:
            for cid, rec in list(self._live_cycles.items()):
                if cid == exclude_cycle_id:
                    continue
                if rec.get("project_slug") != project_slug:
                    continue
                if str(rec.get("category") or "") == BASELINE_FIX_CATEGORY:
                    continue
                rec_tree = str(rec.get("tree_sha") or "")
                if tree_sha and rec_tree and rec_tree != tree_sha:
                    continue
                rec["baseline_failed_stop"] = True
                rec["baseline_failed_reason"] = error_summary[:240]
                rec["stage"] = f"Dừng do lỗi nền chung ({sig[:60]})..."
                ev = self._cancel_events.get(cid)
                if ev is not None:
                    ev.set()
                stopped_siblings.append(cid)

        return {
            "status": "failed",
            "tree_sha": tree_sha,
            "failure_signature": sig,
            "fix_opportunity_id": fix_opp_id,
            "stopped_siblings": stopped_siblings,
        }

    @contextmanager
    def _clean_checkout(self, git_root: Path, project_slug: str, ref: str):
        """Temporary committed snapshot. Never copy the live index, untracked files, or live dependency symlinks."""
        info = self.wt.create_worktree(
            project_dir=git_root, project_id=project_slug, feature_id="kaizen-check",
            run_id=new_id("kcheck"), base_ref=ref, bootstrap_pnpm=False,
        )
        try:
            yield Path(info["worktree_path"])
        finally:
            self.wt.remove_worktree(
                project_dir=git_root, worktree_path=info["worktree_path"],
                branch_name=info["worktree_branch"], delete_branch=True,
            )

    def recheck_baseline_health(
        self,
        project_slug: str,
        *,
        baseline_preflight_fn: Callable[..., dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Re-run 0-token baseline verification on current HEAD before allowing `failed` -> `healthy`."""
        profile = self.get_or_create_profile(project_slug)
        verify_cmd = str(profile.get("verify_command") or "").strip()
        pdir = self._resolve_project_dir(project_slug)
        git_root = resolve_git_root(pdir)
        cur_head = ""
        cur_tree = ""
        if (git_root / ".git").exists():
            h_res = run_git(git_root, ["rev-parse", "HEAD"], timeout=10.0)
            if h_res.returncode == 0:
                cur_head = (h_res.stdout or "").strip()
            cur_tree = get_worktree_tree_sha(git_root, ref="HEAD") or cur_head
        if not verify_cmd and baseline_preflight_fn is None:
            self._record_baseline_healthy(project_slug, tree_sha=cur_tree, base_sha=cur_head, verify_command="")
            return {"ok": True, "status": "healthy", "tree_sha": cur_tree, "base_sha": cur_head}

        isolated = _factory_auto_merge(project_slug, profile)
        if isolated and (not cur_head or not _main_available(git_root)):
            return {"ok": True, "deferred": True, "reason": "main_unavailable"}
        use_ext_clean_recheck = bool(
            not isolated
            and project_slug != "factory"
            and cur_head
            and (git_root / ".git").exists()
            and git_root.resolve() == pdir.resolve()
        )
        if isolated:
            checkout = self._clean_checkout(git_root, project_slug, cur_head)
        elif use_ext_clean_recheck:
            checkout = self._clean_checkout(git_root, project_slug, cur_head)
        else:
            checkout = nullcontext(git_root)
        with checkout as check_path:
            verify = baseline_preflight_fn or self._run_baseline_verify_preflight
            pf = verify(
                project_slug=project_slug,
                git_root=git_root,
                wt_path=check_path,
                base_sha=cur_head or "HEAD",
                tree_sha=cur_tree,
                verify_command=verify_cmd,
            )
        if isinstance(pf, dict) and pf.get("ok"):
            self._record_baseline_healthy(
                project_slug,
                tree_sha=str(pf.get("tree_sha") or cur_tree),
                base_sha=cur_head,
                verify_command=verify_cmd,
            )
            return {"ok": True, "status": "healthy", "tree_sha": str(pf.get("tree_sha") or cur_tree), "base_sha": cur_head}

        pf_rc = pf.get("returncode") if isinstance(pf, dict) else -1
        pf_fail = pf.get("test_failed") if isinstance(pf, dict) else 1
        pf_tail = str((pf or {}).get("output_tail") or (pf or {}).get("error") or "").strip()
        pf_sig = str((pf or {}).get("failure_signature") or "") or _extract_baseline_failure_signature(pf_tail, int(pf_rc or 1))
        pf_reason = f"Baseline recheck failed on {(cur_head or 'HEAD')[:10]} (rc={pf_rc}, failed={pf_fail})"
        coord = self._record_baseline_failure_and_coordinate(
            project_slug,
            tree_sha=str((pf or {}).get("tree_sha") or cur_tree),
            base_sha=cur_head,
            verify_command=verify_cmd,
            error_summary=pf_reason,
            output_tail=pf_tail,
            failure_signature=pf_sig,
            profile=profile,
        )
        return {
            "ok": False,
            "status": "failed",
            "tree_sha": str((pf or {}).get("tree_sha") or cur_tree),
            "base_sha": cur_head,
            "failure_signature": coord.get("failure_signature", pf_sig),
            "fix_opportunity_id": coord.get("fix_opportunity_id", ""),
        }

    def _observation_due(self, project_slug: str, frontier: dict[str, Any] | None) -> bool:
        """Observing an unchanged revision does not promote a new Pareto frontier."""
        if not frontier or not frontier.get("git_sha"):
            return _is_snapshot_stale(frontier)
        if not _is_snapshot_stale(frontier):
            return False
        with self.db.connection() as conn:
            row = conn.execute(
                """SELECT created_at, test_failed FROM kaizen_snapshots
                    WHERE project_slug=? AND git_sha=? AND trigger_kind='observe'
                    ORDER BY created_at DESC LIMIT 1""",
                (project_slug, frontier["git_sha"]),
            ).fetchone()
        if not row:
            return True
        # Retry failed observations sooner without running the suite every heartbeat.
        return _is_snapshot_stale(dict(row), max_age_hours=5 / 60 if row["test_failed"] else 6)

    def get_frontier_snapshot(self, project_slug: str) -> dict[str, Any] | None:
        with self.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM kaizen_snapshots
                 WHERE project_slug = ? AND is_frontier = 1
                 ORDER BY created_at DESC LIMIT 1
                """,
                (project_slug,),
            ).fetchone()
            if not row:
                row = conn.execute(
                    """
                    SELECT * FROM kaizen_snapshots
                     WHERE project_slug = ?
                     ORDER BY created_at DESC LIMIT 1
                    """,
                    (project_slug,),
                ).fetchone()
        if not row:
            return None
        d = dict(row)
        d["metrics_detail"] = _safe_json_loads(d.get("metrics_json"), {})
        return d

    def _save_snapshot(
        self,
        *,
        project_slug: str,
        metrics: dict[str, Any],
        details: dict[str, Any],
        trigger_kind: str,
        axis: str = "all",
        promote_frontier: bool = False,
    ) -> dict[str, Any]:
        snap_id = new_id("ksnap")
        now = utc_now_iso()
        with self.db.transaction() as conn:
            if promote_frontier:
                conn.execute(
                    "UPDATE kaizen_snapshots SET is_frontier = 0 WHERE project_slug = ? AND is_frontier = 1",
                    (project_slug,),
                )
            conn.execute(
                """
                INSERT INTO kaizen_snapshots (
                    id, project_slug, git_sha, branch, trigger_kind, axis, is_frontier,
                    source_files_count, effective_loc, duplicate_lines_est, dead_export_candidates,
                    dependency_count, bundle_size_kb, client_js_kb, css_kb,
                    typecheck_ms, test_ms, build_ms, http_ttfb_ms, http_p95_ms, symbol_index_ms,
                    perf_hotspots_count,
                    lint_errors, type_errors, test_passed, test_failed, context_tokens_est,
                    tokens_per_improvement, cache_hit_rate, first_pass_rate,
                    space_score, time_score, energy_score, composite_score,
                    metrics_json, created_at
                ) VALUES (
                    ?, ?, ?, ?, ?, ?, ?,
                    ?, ?, ?, ?, ?, ?, ?, ?,
                    ?, ?, ?, ?, ?, ?, ?,
                    ?, ?, ?, ?, ?, ?, ?, ?,
                    ?, ?, ?, ?,
                    ?, ?
                )
                """,
                (
                    snap_id,
                    project_slug,
                    str(metrics.get("git_sha") or ""),
                    str(metrics.get("branch") or ""),
                    trigger_kind,
                    axis,
                    1 if promote_frontier else 0,
                    int(metrics.get("source_files_count") or 0),
                    int(metrics.get("effective_loc") or 0),
                    int(metrics.get("duplicate_lines_est") or 0),
                    int(metrics.get("dead_export_candidates") or 0),
                    int(metrics.get("dependency_count") or 0),
                    float(metrics.get("bundle_size_kb") or 0.0),
                    float(metrics.get("client_js_kb") or 0.0),
                    float(metrics.get("css_kb") or 0.0),
                    metrics.get("typecheck_ms"),
                    metrics.get("test_ms"),
                    metrics.get("build_ms"),
                    metrics.get("http_ttfb_ms"),
                    metrics.get("http_p95_ms"),
                    metrics.get("symbol_index_ms"),
                    int(metrics.get("perf_hotspots_count") or 0),
                    int(metrics.get("lint_errors") or 0),
                    int(metrics.get("type_errors") or 0),
                    int(metrics.get("test_passed") or 0),
                    int(metrics.get("test_failed") or 0),
                    int(metrics.get("context_tokens_est") or 0),
                    metrics.get("tokens_per_improvement"),
                    metrics.get("cache_hit_rate"),
                    metrics.get("first_pass_rate"),
                    float(metrics.get("space_score") or 100.0),
                    float(metrics.get("time_score") or 100.0),
                    float(metrics.get("energy_score") or 100.0),
                    float(metrics.get("composite_score") or 100.0),
                    json.dumps(details, ensure_ascii=False, default=str)[:32000],
                    now,
                ),
            )
            row = dict(conn.execute("SELECT * FROM kaizen_snapshots WHERE id = ?", (snap_id,)).fetchone())
        row["metrics_detail"] = details
        return row

    def _upsert_opportunities(self, project_slug: str, items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        now = utc_now_iso()
        saved: list[dict[str, Any]] = []
        try:
            repo_root: Path | None = self._resolve_project_dir(project_slug)
        except Exception:
            repo_root = None

        auto_items: list[tuple[dict[str, Any], dict[str, str]]] = []
        for item in items:
            cls = classify_opportunity_governance(item, project_slug=project_slug, repo_root=repo_root)
            if cls["governance_tier"] == "proposal":
                self.governance.upsert_proposal(
                    project_slug,
                    {**item, "classification_reason": cls["reason"]},
                    repo_root=repo_root,
                )
                continue
            auto_items.append((item, cls))

        if not auto_items:
            return saved

        with self.db.transaction() as conn:
            epoch = self.governance.assert_writer_ready(conn)
            for item, cls in auto_items:
                fp = str(item["fingerprint"])
                existing = conn.execute(
                    "SELECT * FROM kaizen_opportunities WHERE project_slug = ? AND fingerprint = ?",
                    (project_slug, fp),
                ).fetchone()
                if existing and (
                    existing["status"] in ("running", "merged", "discarded")
                    or (existing["status"] == "superseded" and (existing["last_cycle_id"] or existing["attempt_count"]))
                ):
                    # Never move a running worker's locks or reopen a final rejection.
                    continue
                tpaths = _gov_norm_paths(item.get("target_paths") or [])
                ev = item.get("evidence") or {}
                digest_info = (
                    compute_committed_evidence_digest(
                        repo_root,
                        target_paths=tpaths,
                        evidence_payload=ev if isinstance(ev, dict) else {},
                    )
                    if repo_root is not None
                    else {"base_sha": "", "base_tree_sha": "", "evidence_digest": ""}
                )
                root_cause = str(item.get("root_cause_key") or "").strip() or _extract_root_cause_key(
                    item["title"],
                    item.get("description") or "",
                    tpaths,
                    item.get("category") or "",
                )
                values = (
                    item["title"],
                    item.get("description") or "",
                    json.dumps(tpaths, ensure_ascii=False),
                    json.dumps(ev, ensure_ascii=False, default=str),
                    float(item.get("expected_gain_pct") or 5.0),
                    int(item.get("estimated_tokens") or 15000),
                    float(item.get("roi_score") or 1.0),
                    root_cause[:160],
                )
                if existing:
                    oid = existing["id"]
                    row = dict(existing)
                    # Never downgrade an existing proposal-governed opportunity to `auto`!
                    if str(row.get("governance_tier") or "") == "proposal":
                        continue
                    status = "open" if existing["status"] == "superseded" else existing["status"]
                    columns = ("title", "description", "target_paths_json", "evidence_json",
                               "expected_gain_pct", "estimated_tokens", "roi_score", "root_cause_key")
                    if status != row["status"] or values != tuple(row.get(key) for key in columns):
                        conn.execute(
                            """
                            UPDATE kaizen_opportunities
                               SET title = ?, description = ?, target_paths_json = ?, evidence_json = ?,
                                   expected_gain_pct = ?, estimated_tokens = ?, roi_score = ?,
                                   root_cause_key = ?, status = ?,
                                   base_sha = COALESCE(NULLIF(?, ''), base_sha),
                                   base_tree_sha = COALESCE(NULLIF(?, ''), base_tree_sha),
                                   evidence_digest = COALESCE(NULLIF(?, ''), evidence_digest),
                                   classifier_version = ?, writer_epoch = ?, updated_at = ?
                             WHERE id = ? AND governance_tier != 'proposal'
                            """,
                            (
                                *values,
                                status,
                                digest_info["base_sha"],
                                digest_info["base_tree_sha"],
                                digest_info["evidence_digest"],
                                cls["classifier_version"],
                                epoch,
                                now,
                                oid,
                            ),
                        )
                        row.update(zip(columns, values))
                        row.update(status=status, updated_at=now)
                else:
                    oid = new_id("kopp")
                    conn.execute(
                        """
                        INSERT INTO kaizen_opportunities (
                            id, project_slug, axis, playbook_key, category, title, description,
                            target_paths_json, evidence_json, expected_gain_pct, estimated_tokens,
                            roi_score, root_cause_key, fingerprint, status, attempt_count,
                            governance_tier, approval_state, base_sha, base_tree_sha, evidence_digest,
                            classifier_version, writer_epoch, created_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'open', 0,
                                  'auto', 'not_required', ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            oid,
                            project_slug,
                            item["axis"],
                            item["playbook_key"],
                            item["category"],
                            *values,
                            fp,
                            digest_info["base_sha"],
                            digest_info["base_tree_sha"],
                            digest_info["evidence_digest"],
                            cls["classifier_version"],
                            epoch,
                            now,
                            now,
                        ),
                    )
                    row = dict(conn.execute("SELECT * FROM kaizen_opportunities WHERE id = ?", (oid,)).fetchone())
                row["target_paths"] = _safe_json_loads(row.get("target_paths_json"), [])
                row["evidence"] = _safe_json_loads(row.get("evidence_json"), {})
                saved.append(row)
        return saved

    def _hydrate_opportunity(self, row: dict[str, Any]) -> dict[str, Any]:
        out = dict(row)
        out["target_paths"] = _safe_json_loads(out.get("target_paths_json"), [])
        out["evidence"] = _safe_json_loads(out.get("evidence_json"), {})
        out["decision_impact"] = classify_kaizen_decision_impact(out)
        return out

    def _calibrate_opportunity_items(
        self,
        project_slug: str,
        items: list[dict[str, Any]],
        *,
        axes_weights: dict[str, float] | None = None,
    ) -> list[dict[str, Any]]:
        """Calibrate `estimated_tokens` and `roi_score` from historical actual cycle cost + file/round scope."""
        w = {"space": 1.0, "time": 1.0, "energy": 1.0, **(axes_weights or {})}
        out: list[dict[str, Any]] = []
        for raw in items:
            item = dict(raw)
            cat = str(item.get("category") or "").strip().lower()
            ax = str(item.get("axis") or "energy").strip().lower()
            tpaths = item.get("target_paths") if isinstance(item.get("target_paths"), list) else []
            ev = dict(item.get("evidence") or {}) if isinstance(item.get("evidence"), dict) else {}
            est = estimate_opportunity_tokens(
                self.db,
                project_slug=project_slug,
                category=cat,
                target_paths=tpaths,
                title=str(item.get("title") or ""),
            )
            est_total = est["estimated_tokens"]
            est_billable = est["estimated_billable_tokens"]
            gain = max(1.0, float(item.get("expected_gain_pct") or 5.0))
            prio = str(ev.get("priority") or "").strip().upper()
            boost = 2.2 if prio == "P0" else (1.85 if prio == "P1" else (1.8 if cat.startswith("factory_") else 1.0))
            # Keep consistent ROI units (gain % per 1K billable tokens) so calibrated scores stay comparable
            cal_roi = round(((gain * max(0.1, float(w.get(ax, 1.0)))) / max(1.0, est_billable / 1000.0)) * boost, 3)
            ev["token_estimate_meta"] = {
                "estimated_tokens": est_total,
                "estimated_billable_tokens": est_billable,
                "source": est["source"],
                "samples": est["samples"],
            }
            item["estimated_tokens"] = est_total
            item["roi_score"] = cal_roi
            item["evidence"] = ev
            item["root_cause_key"] = item.get("root_cause_key") or _extract_root_cause_key(
                str(item.get("title") or ""),
                str(item.get("description") or ""),
                tpaths,
                cat,
            )
            out.append(item)
        return out

    def recalibrate_legacy_opportunity_estimates(
        self,
        project_slug: str,
        *,
        legacy_threshold: int = 20000,
        axes_weights: dict[str, float] | None = None,
    ) -> dict[str, Any]:
        """Recalibrate stale legacy open/cooldown opportunity token estimates & ROI scores from historical actuals."""
        slug = str(project_slug or "").strip()
        if not slug:
            return {"ok": False, "updated": 0}
        if axes_weights is None:
            prof = self.get_or_create_profile(slug)
            axes_weights = prof.get("axes_weights") if isinstance(prof, dict) else None
        w = {"space": 1.0, "time": 1.0, "energy": 1.0, **(axes_weights or {})}
        with self.db.connection() as conn:
            rows = conn.execute(
                """
                SELECT id, axis, category, title, target_paths_json, evidence_json,
                       expected_gain_pct, estimated_tokens, roi_score
                  FROM kaizen_opportunities
                 WHERE project_slug = ?
                   AND status IN ('open', 'cooldown')
                   AND category != ?
                   AND COALESCE(estimated_tokens, 0) <= ?
                """,
                (slug, BASELINE_FIX_CATEGORY, max(1000, int(legacy_threshold))),
            ).fetchall()
        updates: list[tuple[int, float, str, str, str]] = []
        now = utc_now_iso()
        for r in rows:
            ev = _safe_json_loads(r["evidence_json"], {})
            if not isinstance(ev, dict):
                ev = {}
            if isinstance(ev.get("token_estimate_meta"), dict) and ev["token_estimate_meta"].get("source"):
                continue
            tpaths = _safe_json_loads(r["target_paths_json"], [])
            cat = str(r["category"] or "").strip().lower()
            ax = str(r["axis"] or "energy").strip().lower()
            est = estimate_opportunity_tokens(
                self.db,
                project_slug=slug,
                category=cat,
                target_paths=tpaths if isinstance(tpaths, list) else [],
                title=str(r["title"] or ""),
            )
            est_total = int(est["estimated_tokens"])
            est_bill = int(est["estimated_billable_tokens"])
            gain = max(1.0, float(r["expected_gain_pct"] or 5.0))
            prio = str(ev.get("priority") or "").strip().upper()
            boost = 2.2 if prio == "P0" else (1.85 if prio == "P1" else (1.8 if cat.startswith("factory_") else 1.0))
            cal_roi = round(((gain * max(0.1, float(w.get(ax, 1.0)))) / max(1.0, est_bill / 1000.0)) * boost, 3)
            ev["token_estimate_meta"] = {
                "estimated_tokens": est_total,
                "estimated_billable_tokens": est_bill,
                "source": est["source"],
                "samples": est["samples"],
                "recalibrated_from_legacy": int(r["estimated_tokens"] or 0),
            }
            updates.append((est_total, cal_roi, json.dumps(ev, ensure_ascii=False, default=str), now, str(r["id"])))
        if updates:
            with self.db.transaction() as conn:
                conn.executemany(
                    """
                    UPDATE kaizen_opportunities
                       SET estimated_tokens = ?,
                           roi_score = ?,
                           evidence_json = ?,
                           updated_at = ?
                     WHERE id = ?
                    """,
                    updates,
                )
        return {"ok": True, "project_slug": slug, "updated": len(updates)}

    def _hydrate_cycle(self, row: dict[str, Any]) -> dict[str, Any]:
        out = dict(row)
        out["spawned_agents"] = _safe_json_loads(out.get("spawned_agents_json"), [])
        out["immutable_guard"] = _safe_json_loads(out.get("immutable_guard_json"), {})
        out["pareto_verdict"] = _safe_json_loads(out.get("pareto_verdict_json"), {})
        out["council_verdict"] = _safe_json_loads(out.get("council_verdict_json"), {})
        out["post_merge_h1"] = _safe_json_loads(out.get("post_merge_h1_json"), {})
        if not str(out.get("outcome_class") or "").strip():
            out["outcome_class"] = _infer_outcome_class(
                str(out.get("status") or ""),
                reason=str(out.get("summary") or out.get("rollback_reason") or ""),
                council_verdict=out["council_verdict"],
                immutable_guard=out["immutable_guard"],
            )
        _explain_empty_diff(out, out["council_verdict"])
        return out

    # ── Execution Lease & Active Mission Coordination Helpers ─────────────────

    def _find_active_mission_for_project(self, project_slug: str) -> dict[str, Any] | None:
        """Return an active mission owning `project_slug` if any exists (Director yields to Mission Engine)."""
        slug = str(project_slug or "").strip()
        if not slug:
            return None
        statuses = sorted(ACTIVE_MISSION_STATUSES)
        placeholders = ", ".join("?" for _ in statuses)
        with self.db.connection() as conn:
            row = conn.execute(
                f"""
                SELECT id, status, current_phase, title
                  FROM missions
                 WHERE project_slug = ? AND status IN ({placeholders})
                 ORDER BY updated_at DESC
                 LIMIT 1
                """,
                [slug, *statuses],
            ).fetchone()
        return dict(row) if row else None

    def _wait_for_governor_slot(
        self,
        *,
        kind: str = "worker",
        owner_id: str = "",
        cancel_event: threading.Event | None = None,
        max_wait_seconds: float | None = None,
    ) -> tuple[bool, int]:
        """Wait briefly for a free ResourceGovernor/gateway execution slot before invoking an AI CLI."""
        wait_cap = (
            float(max_wait_seconds)
            if max_wait_seconds is not None
            else (0.0 if "unittest" in sys.modules else 15.0)
        )
        lease_id = f"{str(kind or 'worker').strip() or 'worker'}:{str(owner_id or '').strip()}" if owner_id else ""
        deadline = time.monotonic() + max(0.0, wait_cap)
        while True:
            try:
                if lease_id and hasattr(self.governor, "_slot_lock") and hasattr(self.governor, "_active_leases"):
                    with self.governor._slot_lock:
                        if lease_id in self.governor._active_leases:
                            return True, 1
                free_slots, gov = self.governor.available_slots(kind, persist=False)
                if gov.get("ram_pressure_level") != "critical" and int(free_slots) > 0:
                    return True, int(free_slots)
            except Exception:
                return True, 1
            if (cancel_event is not None and cancel_event.is_set()) or time.monotonic() >= deadline:
                return False, 0
            sleep_s = min(0.5, max(0.05, deadline - time.monotonic()))
            if cancel_event is not None:
                if cancel_event.wait(sleep_s):
                    return False, 0
            else:
                time.sleep(sleep_s)

    def check_resource_admission(
        self,
        *,
        force_resource: bool = False,
    ) -> tuple[bool, str, dict[str, Any]]:
        """Allow autonomous Kaizen execution whenever disk is healthy, background slot is open, and free RAM > min_free_ram_mb (default >4 GB).

        macOS inactive swap and background Chrome profiles NEVER block Kaizen as long as physical free RAM > 4 GB.
        """
        gov_eval = self.governor.evaluate(
            active_agent_runs=self.governor.active_slot_count(),
            persist=False,
        )
        if force_resource:
            return True, "", gov_eval

        pressure = str(gov_eval.get("ram_pressure_level") or "normal")
        ram_mb = gov_eval.get("ram_available_mb")
        if pressure == "critical":
            reasons = "; ".join(str(r) for r in (gov_eval.get("reasons") or []))
            detail = reasons or f"ram={ram_mb}MB"
            return False, f"resource_governor_deferral (critical: {detail})", gov_eval
        if ram_mb is None:
            return (
                False,
                f"resource_governor_deferral (ram_telemetry_unavailable, require>{self.min_free_ram_mb}MB)",
                gov_eval,
            )
        if int(ram_mb) <= self.min_free_ram_mb:
            return (
                False,
                f"resource_governor_deferral (free_ram={int(ram_mb)}MB <= {self.min_free_ram_mb}MB)",
                gov_eval,
            )
        if gov_eval.get("background_admission_allowed") is False:
            return (
                False,
                "resource_governor_deferral (background_slots_busy)",
                gov_eval,
            )
        if "admitted_background_slots" in gov_eval or "admitted_concurrency" in gov_eval:
            try:
                counts = self.governor.active_slot_counts()
                allowed_bg, _free_bg, eff_admitted, eff_active = self.governor._evaluate_kind_quota(
                    "worker",
                    gov_eval,
                    counts,
                )
                with self._lock:
                    live_kaizen_cnt = len(self._live_cycles) + len(self._pending_workers)
                eff_busy = max(int(eff_active or 0), live_kaizen_cnt)
                if not allowed_bg or (eff_admitted is not None and eff_busy >= int(eff_admitted)):
                    return (
                        False,
                        f"resource_governor_deferral (background_slots_busy {eff_busy}/{eff_admitted}, level={pressure})",
                        gov_eval,
                    )
            except Exception:
                pass
        return True, "", gov_eval

    def _director_lease_keys(self, project_slug: str) -> list[str]:
        """Exclusive observe lease keys (`singleton:kaizen_director` + `project:<slug>`)."""
        return [DIRECTOR_SINGLETON_LEASE_KEY, f"project:{project_slug}"]

    def _verify_director_lease_held(
        self,
        project_slug: str,
        holder_id: str,
        *,
        lease_keys: list[str] | None = None,
    ) -> bool:
        if lease_keys and not any(key.startswith(DIRECTOR_SLOT_LEASE_PREFIX) for key in lease_keys):
            return self.db.verify_execution_leases(lease_keys, holder_id)
        proj_key = f"project:{project_slug}"
        if self.db.verify_execution_leases([DIRECTOR_SINGLETON_LEASE_KEY, proj_key], holder_id):
            return True
        # Backward-compatible support for callers passing an outer `global:heavy_slot` + `project:<slug>` lease
        if self.db.verify_execution_leases(["global:heavy_slot", proj_key], holder_id):
            return True
        # Multi-slot parallel Director lease verification (`kaizen_director:slot:<N>`)
        try:
            for row in self.db.list_execution_leases():
                lk = str(row.get("lease_key") or "")
                if (
                    lk.startswith(DIRECTOR_SLOT_LEASE_PREFIX)
                    and row.get("holder_id") == holder_id
                    and row.get("project_slug") == project_slug
                    and (not lease_keys or lk in lease_keys)
                ):
                    return True
        except Exception:
            pass
        return False

    def _acquire_or_verify_director_cycle_lease(
        self,
        project_slug: str,
        *,
        max_parallel_cycles: int,
        workload_kind: str = "director_cycle",
        lease_holder_id: str | None = None,
        ttl_seconds: int = 900,
    ) -> tuple[str | None, bool, list[str], dict[str, Any]]:
        """Acquire ONE parallel Director execution slot (`kaizen_director:slot:0..N-1`) while yielding to active project leases (e.g., Missions).

        - If `lease_holder_id` is provided, inherits the caller's verified lease without acquiring or releasing.
        - If an active non-parallel lease holds `project:<slug>` (e.g., Mission on the same project) or `singleton:kaizen_director`,
          defers immediately (`lease_busy`) — preserving Phase 12 exclusivity with Missions & exclusive observes.
        - Otherwise atomically claims the first free slot among `0 .. max_parallel_cycles - 1`.
        """
        proj_key = f"project:{project_slug}"
        inherited = str(lease_holder_id or "").strip()
        try:
            if inherited:
                if self._verify_director_lease_held(project_slug, inherited):
                    return inherited, False, [], {"acquired": True, "inherited": True, "keys": []}
                return None, False, [], {
                    "acquired": False,
                    "reason": "lease_busy",
                    "keys": [proj_key],
                    "conflicts": [],
                }

            cap = max(1, min(MAX_PARALLEL_CYCLES_LIMIT, int(max_parallel_cycles or DEFAULT_MAX_PARALLEL_CYCLES)))
            holder = new_id("lease_dir")
            last_conflicts: list[dict[str, Any]] = []
            for idx in range(cap):
                slot_key = f"{DIRECTOR_SLOT_LEASE_PREFIX}{idx}"
                res = self.db.acquire_execution_leases(
                    [slot_key],
                    holder_id=holder,
                    workload_kind=workload_kind,
                    project_slug=project_slug,
                    ttl_seconds=ttl_seconds,
                )
                if res.get("acquired"):
                    return holder, True, [slot_key], {**res, "slot_key": slot_key, "slot_index": idx}
                conflicts = res.get("conflicts") or []
                if any(r["lease_key"] != slot_key for r in conflicts):
                    return None, False, [], res
                last_conflicts.extend(conflicts)
            return None, False, [], {
                "acquired": False,
                "reason": "parallel_slots_full",
                "keys": [f"{DIRECTOR_SLOT_LEASE_PREFIX}0..{cap - 1}"],
                "conflicts": last_conflicts,
            }
        except Exception as exc:
            return None, False, [], {
                "acquired": False,
                "reason": "lease_error",
                "error": str(exc)[:240],
                "keys": [proj_key],
                "conflicts": [],
            }

    def _acquire_or_verify_director_lease(
        self,
        project_slug: str,
        *,
        workload_kind: str,
        lease_holder_id: str | None = None,
        ttl_seconds: int = 600,
    ) -> tuple[str | None, bool, dict[str, Any]]:
        """Acquire or inherit atomic SQLite leases (`singleton:kaizen_director` + `project:<slug>`).

        Returns `(holder_id, owned_lease, meta)`. Only the initial owner (`owned_lease=True`)
        may renew or release the leases; nested helpers inherit `lease_holder_id` without self-deadlock.
        """
        lease_keys = self._director_lease_keys(project_slug)
        inherited = str(lease_holder_id or "").strip()
        try:
            if inherited:
                if self._verify_director_lease_held(project_slug, inherited):
                    return inherited, False, {"acquired": True, "inherited": True, "keys": lease_keys}
                return None, False, {
                    "acquired": False,
                    "reason": "lease_busy",
                    "keys": lease_keys,
                    "conflicts": [],
                }
            holder = new_id("lease_dir")
            res = self.db.acquire_execution_leases(
                lease_keys,
                holder_id=holder,
                workload_kind=workload_kind,
                project_slug=project_slug,
                ttl_seconds=ttl_seconds,
            )
            if res.get("acquired"):
                return holder, True, res
            return None, False, res
        except Exception as exc:
            return None, False, {
                "acquired": False,
                "reason": "lease_error",
                "error": str(exc)[:240],
                "keys": lease_keys,
                "conflicts": [],
            }

    # ── Public Observation & Dashboard Read APIs ──────────────────────────────

    def observe_project(
        self,
        project_slug: str,
        *,
        run_checks: bool = True,
        run_lint: bool = False,
        run_build: bool = False,
        benchmark_url: str = "",
        write_symbol_index: bool = True,
        trigger_kind: str = "observe",
        lease_holder_id: str | None = None,
        factory_signals: dict[str, Any] | None = None,
        lease_ttl_seconds: int = 600,
    ) -> dict[str, Any]:
        """Run a zero-token 3D benchmark on a project, save snapshot, and refresh ROI opportunity queue."""
        needs_heavy_lease = bool(run_checks or run_lint or run_build)
        lease_keys = self._director_lease_keys(project_slug)
        active_holder: str | None = None
        owned_lease = False
        lease_hb: ExecutionLeaseHeartbeat | None = None

        if needs_heavy_lease:
            active_holder, owned_lease, lease_res = self._acquire_or_verify_director_lease(
                project_slug,
                workload_kind="director_observe",
                lease_holder_id=lease_holder_id,
                ttl_seconds=lease_ttl_seconds,
            )
            if not active_holder:
                return {
                    "ok": True,
                    "deferred": True,
                    "reason": str(lease_res.get("reason") or "lease_busy"),
                    "project_slug": project_slug,
                    "conflicts": lease_res.get("conflicts") or [],
                    "error": lease_res.get("error", ""),
                }
        try:
            if owned_lease:
                lease_hb = ExecutionLeaseHeartbeat(
                    self.db,
                    keys=lease_keys,
                    holder_id=active_holder,
                    ttl_seconds=lease_ttl_seconds,
                ).start()

            profile = self.get_or_create_profile(project_slug)
            pdir = self._resolve_project_dir(project_slug)
            frontier = self.get_frontier_snapshot(project_slug)

            b_url = benchmark_url.strip() or str(profile.get("benchmark_url") or "").strip()
            isolated = _factory_auto_merge(project_slug, profile)
            if isolated and not _main_available(pdir):
                return {"ok": True, "deferred": True, "reason": "main_unavailable"}
            ext_git_root = resolve_git_root(pdir) if (project_slug != "factory" and run_checks) else None
            use_ext_clean = bool(
                not isolated
                and ext_git_root is not None
                and ext_git_root.resolve() == pdir.resolve()
                and (ext_git_root / ".git").exists()
                and run_git(ext_git_root, ["rev-parse", "--verify", "HEAD"], timeout=5.0).returncode == 0
            )
            if isolated:
                checkout = self._clean_checkout(pdir, project_slug, "refs/heads/main")
            elif use_ext_clean and ext_git_root is not None:
                checkout = self._clean_checkout(ext_git_root, project_slug, "HEAD")
            else:
                checkout = nullcontext(pdir)
            with checkout as check_path:
                report = run_3d_benchmark(
                    check_path,
                    project_slug=project_slug,
                    run_checks=run_checks,
                    run_lint=run_lint,
                    run_build=run_build,
                    benchmark_url=b_url,
                    verify_command=str(profile.get("verify_command") or ""),
                    write_symbol_index=write_symbol_index,
                    db=self.db,
                    baseline_metrics=frontier,
                    axes_weights=profile.get("axes_weights"),
                )
                cur_sha = str((report.get("metrics") or {}).get("git_sha") or "").strip()
                obs_tree = get_worktree_tree_sha(check_path, ref="HEAD") or cur_sha
            frontier_sha = str((frontier or {}).get("git_sha") or "").strip()
            head_moved = bool(cur_sha and frontier_sha and cur_sha != frontier_sha)
            promote_baseline = (frontier is None) or (
                bool(run_checks) and (trigger_kind == "baseline" or head_moved)
            )
            snap = self._save_snapshot(
                project_slug=project_slug,
                metrics=report["metrics"],
                details=report["details"],
                trigger_kind="baseline" if promote_baseline else trigger_kind,
                axis="all",
                promote_frontier=promote_baseline,
            )
            if run_checks and int((report.get("metrics") or {}).get("test_failed") or 0) == 0:
                self._record_baseline_healthy(
                    project_slug,
                    tree_sha=obs_tree,
                    base_sha=cur_sha,
                    verify_command=str(profile.get("verify_command") or ""),
                )
            raw_opps = discover_opportunities(
                report,
                project_slug=project_slug,
                axes_weights=profile.get("axes_weights"),
            )
            raw_opps = self._calibrate_opportunity_items(
                project_slug,
                raw_opps,
                axes_weights=profile.get("axes_weights"),
            )
            signal_digest = None
            signal_opps = []
            if project_slug == "factory":
                signals = factory_signals if factory_signals is not None else self.refresh_factory_self_signals()
                signal_digest = signals["signal_digest"]
                signal_opps = signals["opportunities"]
                # Keep Factory queue strictly high-signal: avoid cluttering it with generic 0-token regex noise
                # (oversized files, dup-line heuristics, fake sync-IO) whenever real signals / Self-Audit / Astra proposals exist.
                with self.db.connection() as conn:
                    existing_real_cnt = int(
                        conn.execute(
                            """
                            SELECT COUNT(*) FROM kaizen_opportunities
                             WHERE project_slug = 'factory'
                               AND status IN ('open', 'running')
                               AND category NOT IN (
                                   'modularize_oversized_files', 'duplicate_code_consolidation',
                                   'dead_code_pruning', 'dead_exports',
                                   'eliminate_blocking_io_waterfalls', 'sql_projection_and_indexing'
                               )
                            """
                        ).fetchone()[0]
                    )
                if signals["candidate_count"] or existing_real_cnt > 0:
                    raw_opps = [
                        o for o in raw_opps
                        if str(o.get("category") or "") not in _NOISY_STATIC_CATEGORIES_FOR_FACTORY
                    ]
                    with self.db.transaction() as conn:
                        conn.execute(
                            """
                            UPDATE kaizen_opportunities
                               SET status = 'superseded', updated_at = ?
                             WHERE project_slug = 'factory'
                               AND status IN ('open', 'cooldown')
                               AND category IN (
                                   'modularize_oversized_files', 'duplicate_code_consolidation',
                                   'dead_code_pruning', 'dead_exports',
                                   'eliminate_blocking_io_waterfalls', 'sql_projection_and_indexing'
                               )
                            """,
                            (utc_now_iso(),),
                        )
            upserted = signal_opps + (self._upsert_opportunities(project_slug, raw_opps) if raw_opps else [])
            return {
                "ok": True,
                "project_slug": project_slug,
                "profile": profile,
                "snapshot": snap,
                "opportunities_count": len(upserted),
                "opportunities": upserted,
                "details": report["details"],
                "signal_digest": signal_digest,
            }
        finally:
            if lease_hb is not None:
                lease_hb.stop()
            if owned_lease and active_holder:
                try:
                    self.db.release_execution_leases(lease_keys, active_holder)
                except Exception:
                    pass

    def _supersede_non_factory_opportunities(self) -> None:
        """Mark legacy `factory` opportunities pointing at gitignored sub-projects/archives as superseded."""
        try:
            with self.db.transaction() as conn:
                conn.execute(
                    """
                    UPDATE kaizen_opportunities
                       SET status = 'superseded', updated_at = ?
                     WHERE project_slug = 'factory'
                       AND status IN ('open', 'cooldown')
                       AND (
                           target_paths_json LIKE '%"projects/%'
                           OR target_paths_json LIKE '%"archive/%'
                           OR target_paths_json LIKE '%"releases/%'
                           OR target_paths_json LIKE '%"sandbox/%'
                       )
                    """,
                    (utc_now_iso(),),
                )
        except Exception:
            pass

    def get_factory_signal_digest(self, *, lookback_days: int = 14, persist: bool = True) -> dict[str, Any]:
        """Collect 0-token multi-source Factory self-optimization signals (sessions, feedback, errors, web missions)."""
        digest = collect_factory_self_signals(self.db, self.sf_root, lookback_days=lookback_days)
        if persist:
            try:
                self._ensure_director_row()
                encoded = json.dumps(digest, ensure_ascii=False, default=str, separators=(",", ":"))
                if len(encoded) > 48000:
                    encoded = _pack_self_audit_digest_json(digest, max_chars=48000)
                with self.db.transaction() as conn:
                    conn.execute(
                        "UPDATE kaizen_director_state SET last_signal_digest_json = ?, updated_at = ? WHERE id = 'global'",
                        (encoded, utc_now_iso()),
                    )
            except Exception:
                pass
        return digest

    def refresh_factory_self_signals(self, *, lookback_days: int = 14) -> dict[str, Any]:
        """Mine multi-source signals and upsert prioritized `factory` self-optimization opportunities (0-token)."""
        finding_bridge.sync(self.db)
        factory_self_optimizer.reflect(self.db, self.sf_root)
        digest = self.get_factory_signal_digest(lookback_days=lookback_days, persist=True)
        prof = self.get_or_create_profile("factory")
        self._supersede_non_factory_opportunities()
        raw_opps = synthesize_factory_opportunities(
            digest,
            sf_root=self.sf_root,
            axes_weights=prof.get("axes_weights"),
        )
        raw_opps = self._calibrate_opportunity_items("factory", raw_opps, axes_weights=prof.get("axes_weights"))
        upserted = self._upsert_opportunities("factory", raw_opps) if raw_opps else []
        return {
            "ok": True,
            "signal_digest": digest,
            "candidate_count": len(raw_opps),
            "opportunities_upserted": len(upserted),
            "opportunities": upserted,
        }

    def _factory_audit_has_capacity(self, profile: dict[str, Any]) -> bool:
        """A queue blocked by chat edits must not prevent discovery of independent tasks."""
        isolated = _factory_auto_merge("factory", profile)
        busy = self._live_dirty_locked_paths("factory") if isolated else set()
        if busy is None:
            return False
        with self.db.connection() as conn:
            rows = conn.execute(
                """SELECT status, target_paths_json FROM kaizen_opportunities
                   WHERE project_slug = 'factory' AND status IN ('open', 'running') AND attempt_count < ?""",
                (_MAX_OPPORTUNITY_ATTEMPTS,),
            )
            count = 0
            for row in rows:
                if busy and row["status"] == "open":
                    paths = _norm_rel_paths(_safe_json_loads(row["target_paths_json"], []))
                    if not paths or _paths_conflict(paths, busy):
                        continue
                count += 1
                if count >= 3:
                    return False
        return True

    def should_run_factory_self_audit(self, *, min_interval_hours: float = 6.0) -> bool:
        """Return True when Factory is due for a multi-agent READ-ONLY self-audit (like 3-agent Planning)."""
        state = self._ensure_director_row()
        last_at = str(state.get("last_self_audit_at") or "").strip()
        if not last_at:
            return True
        try:
            dt = datetime.fromisoformat(last_at.replace("Z", "+00:00"))
            age_hours = (datetime.now(timezone.utc) - dt).total_seconds() / 3600.0
        except ValueError:
            return True
        if age_hours >= min_interval_hours:
            return True
        # If Factory has zero open self-opt opportunities left, allow an earlier refresh after 1 hour
        if age_hours >= 1.0:
            try:
                with self.db.connection() as conn:
                    open_self = int(
                        conn.execute(
                            """
                            SELECT COUNT(*) FROM kaizen_opportunities
                             WHERE project_slug = 'factory'
                               AND status = 'open'
                               AND category LIKE 'factory_%'
                            """
                        ).fetchone()[0]
                    )
                if open_self == 0:
                    return True
            except Exception:
                pass
        return False

    def run_factory_self_audit(
        self,
        *,
        force: bool = False,
        lookback_days: int = 14,
        factory_signals: dict[str, Any] | None = None,
        invoke_fn: Callable[..., dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Run an autonomous multi-agent READ-ONLY self-audit of SoftwareFactory and queue verified P0/P1 tasks."""
        if not force and not (self.sf_root / ".git").exists():
            return {"ok": True, "skipped": True, "reason": "factory_git_missing", "proposals": []}

        # Scheduler, CLI and dashboard can request this expensive pass at once.
        keys = [FACTORY_AUDIT_LEASE_KEY]
        holder = new_id("lease_audit")
        claim = self.db.acquire_execution_leases(
            keys, holder_id=holder, workload_kind="factory_self_audit", project_slug="factory", ttl_seconds=900,
        )
        if not claim["acquired"]:
            return {"ok": True, "skipped": True, "reason": "audit_in_progress", "proposals": []}
        heartbeat = ExecutionLeaseHeartbeat(self.db, keys=keys, holder_id=holder, ttl_seconds=900)
        try:
            if self.deploy_coord.is_draining():
                return {"ok": True, "skipped": True, "reason": "draining_for_coordinated_deploy", "proposals": []}
            heartbeat.start()
            state = self._ensure_director_row()
            prof = self.get_or_create_profile("factory")
            if factory_signals is None:
                factory_signals = self.refresh_factory_self_signals(lookback_days=lookback_days)
            digest = factory_signals["signal_digest"]

            isolated = _factory_auto_merge("factory", prof)
            busy = set()
            goal = state["mission_goal"]
            gateways = self._list_verified_gateways()
            if isolated:
                if invoke_fn is None:
                    # Match live Council routing without putting chat or Mission on cooldown.
                    gateways = [g for g in gateways if not self._is_critic_gateway_cooled_down(
                        g["adapter_id"], use_live_quota_probe=True,
                    )]
                busy = self._live_dirty_locked_paths("factory")
                if busy is None or not _main_available(self.sf_root):
                    return {"ok": True, "skipped": True, "reason": "main_unavailable", "proposals": []}
                # Only name tracked source files. Never disclose new private filenames to reviewers.
                tracked = run_git(self.sf_root, ["ls-tree", "-r", "--name-only", "-z", "refs/heads/main"])
                excluded = sorted(busy.intersection(tracked.stdout.split("\0")))
                if excluded:
                    goal += "\nSkip files being edited in other sessions: " + json.dumps(excluded[:40])
            checkout = self._clean_checkout(self.sf_root, "factory", "refs/heads/main") if isolated else nullcontext(self.sf_root)
            with checkout as audit_root:
                started_at = utc_now_iso()
                available = factory_self_optimizer.workflow_paths(audit_root, busy)
                with self.db.connection() as conn:
                    choices = kaizen_workflows.plan(conn, available, lookback_days=lookback_days)
                    focus = choices[0] if choices else None
                    if focus:
                        focus["prior_results"] = kaizen_workflows.history(conn, focus["paths"])
                if focus and hasattr(self.scout, "component_probes"):
                    cases = kaizen_workflows.COMPONENT_CASES.get(focus["workflow"], {})
                    references = self.scout.component_probes(cases)
                    if isinstance(references, list) and references:
                        focus["optional_local_experiments"] = references
                audit_res = run_factory_multi_agent_self_audit(
                    audit_root,
                    digest,
                    verified_gateways=gateways,
                    governor=self.governor,
                    mission_goal=goal,
                    axes_weights=prof.get("axes_weights"),
                    cycle_id=new_id("ksaudit"),
                    write_log=not isolated,
                    workflow=focus,
                    busy=busy,
                    invoke_fn=invoke_fn,
                    db=self.db,
                )
            proposals = audit_res.get("proposals") or []
            proposals = self._calibrate_opportunity_items("factory", proposals, axes_weights=prof.get("axes_weights"))
            # Apply cross-category semantic + root-cause dedup so self-audit never creates overlapping queue spam
            deduped_props: list[dict[str, Any]] = []
            if proposals:
                with self._suggestion_ingest_lock:
                    existing_pool = self._load_existing_proposal_pool("factory")
                    seen_cases = {item.get("fingerprint") for item in existing_pool}
                    for prop in proposals:
                        if prop.get("fingerprint") in seen_cases:
                            continue
                        p_title = str(prop.get("title") or "")
                        p_desc = str(prop.get("description") or "")
                        p_paths = prop.get("target_paths") if isinstance(prop.get("target_paths"), list) else []
                        p_rc = str(prop.get("root_cause_key") or "")
                        if any(
                            _is_semantic_duplicate_suggestion(
                                p_title,
                                p_paths,
                                ex["title"],
                                ex["target_paths"],
                                cand_desc=p_desc,
                                existing_desc=ex["description"],
                                cand_root_cause=p_rc,
                                existing_root_cause=ex["root_cause_key"],
                            )
                            for ex in existing_pool
                        ):
                            continue
                        deduped_props.append(prop)
                        seen_cases.add(prop.get("fingerprint"))
                        existing_pool.append({
                            "id": "",
                            "title": p_title,
                            "description": p_desc,
                            "target_paths": p_paths,
                            "root_cause_key": p_rc,
                            "status": "open",
                            "category": str(prop.get("category") or ""),
                        })
                    upserted = self._upsert_opportunities("factory", deduped_props) if deduped_props else []
            else:
                upserted = []
            toks = max(0, int(audit_res.get("tokens_used") or 0))
            if toks > 0:
                self._record_director_usage(tokens_delta=toks)
            now = utc_now_iso()
            if not audit_res.get("skipped"):
                try:
                    with self.db.transaction() as conn:
                        if focus and audit_res.get("workflow_answered"):
                            key = focus["workflow"]
                            queued = sum((o.get("evidence") or {}).get("workflow") == key for o in upserted)
                            kaizen_workflows.record(conn, key, started_at, queued)
                        conn.execute(
                            "UPDATE kaizen_director_state SET last_self_audit_at = ?, updated_at = ? WHERE id = 'global'",
                            (now, now),
                        )
                except sqlite3.Error as exc:
                    audit_res["record_error"] = str(exc)[:160]
            return {
                **audit_res,
                "opportunities_upserted": len(upserted),
                "opportunities": upserted,
                "signal_counts": digest.get("summary_counts") or {},
            }
        finally:
            heartbeat.stop()
            self.db.release_execution_leases(keys, holder)
            self.deploy_coord.notify_party_idle("kaizen_director")

    def get_director_status(self, *, compact: bool = False) -> dict[str, Any]:
        state = self._ensure_director_row()
        focus_mode = state["focus_mode"]
        # Ensure `factory` pilot profile exists when git repo is present; only auto-seed non-factory pilots in all_projects
        pilots = ["factory"] if focus_mode in ("factory_first", "factory_only") else list(DEFAULT_PILOT_PROFILES.keys())
        for pilot_slug in pilots:
            try:
                pdir = self._resolve_project_dir(pilot_slug)
                if pilot_slug == "factory" and not (pdir / ".git").exists():
                    continue
                self.get_or_create_profile(pilot_slug)
            except Exception:
                pass
        with self.db.connection() as conn:
            profiles = []
            recent_cycles = []
            if not compact:
                profiles = [
                    self._hydrate_profile(dict(r))
                    for r in conn.execute(
                        "SELECT * FROM kaizen_profiles ORDER BY CASE WHEN project_slug = 'factory' THEN 0 ELSE 1 END, project_slug"
                    )
                ]
                recent_cycles = [
                    self._hydrate_cycle(dict(r))
                    for r in conn.execute("SELECT * FROM kaizen_cycles ORDER BY created_at DESC LIMIT 12")
                ]
            open_opps, factory_open_opps = conn.execute(
                """SELECT COUNT(*), COUNT(*) FILTER (WHERE project_slug = 'factory')
                     FROM kaizen_opportunities WHERE status = 'open'"""
            ).fetchone()
            # Cumulative & 24h token telemetry (completed cycles; in-flight live tokens added below without double-counting)
            cutoff_24h = (datetime.now(timezone.utc) - timedelta(hours=24)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
            tok_all_row = conn.execute(
                """
                SELECT COALESCE(SUM(tokens_used), 0) AS total_tok,
                       COALESCE(SUM(cached_input_tokens), 0) AS cached_tok,
                       COALESCE(SUM(CASE WHEN billable_tokens > 0 THEN billable_tokens ELSE tokens_used END), 0) AS billable_tok,
                       COALESCE(SUM(input_tokens), 0) AS input_tok,
                       COALESCE(AVG(CASE WHEN tokens_used > 0 THEN tokens_used END), 0) AS avg_tok,
                       SUM(CASE WHEN tokens_used > 0 THEN 1 ELSE 0 END) AS nonzero_cnt
                  FROM kaizen_cycles
                 WHERE status != 'running'
                """
            ).fetchone()
            tok_24h_row = conn.execute(
                """
                SELECT COALESCE(SUM(tokens_used), 0) AS total_tok_24h,
                       COALESCE(SUM(CASE WHEN billable_tokens > 0 THEN billable_tokens ELSE tokens_used END), 0) AS billable_tok_24h,
                       COALESCE(SUM(cached_input_tokens), 0) AS cached_tok_24h,
                       COUNT(*) AS cycles_24h
                  FROM kaizen_cycles
                 WHERE status != 'running' AND created_at >= ?
                """,
                (cutoff_24h,),
            ).fetchone()
            outcome_rows = conn.execute(
                """
                SELECT COALESCE(NULLIF(outcome_class, ''), UPPER(status)) AS oc, COUNT(*) AS cnt
                  FROM kaizen_cycles
                 GROUP BY oc
                """
            ).fetchall()
            global_outcome_counts = {k: 0 for k in ALL_OUTCOME_CLASSES}
            for oc_r in outcome_rows:
                oc_k = str(oc_r["oc"] or "").upper()
                global_outcome_counts[oc_k] = global_outcome_counts.get(oc_k, 0) + int(oc_r["cnt"] or 0)
            direct_resolved_count = int(
                conn.execute(
                    "SELECT COUNT(*) FROM kaizen_opportunities WHERE resolution_kind = 'direct_fixed'"
                ).fetchone()[0]
            )
            recent_tok_rows = conn.execute(
                """
                SELECT id, project_slug, axis, status, outcome_class, tokens_used, cached_input_tokens, billable_tokens, created_at
                  FROM kaizen_cycles
                 WHERE tokens_used > 0 OR status = 'running'
                 ORDER BY created_at DESC
                 LIMIT 10
                """
            ).fetchall()
        gov = self.governor.evaluate(active_agent_runs=self.governor.active_slot_count(), persist=False)
        routing = resolve_asymmetric_gateway_roles(self._list_verified_gateways())
        live_runs = self.list_live_runs()
        live_by_id = {str(lr.get("id") or ""): lr for lr in live_runs}
        tokens_in_flight = sum(
            max(int(lr.get("tokens_used") or 0), int(lr.get("estimated_stream_tokens") or 0))
            for lr in live_runs
        )
        completed_today_tok = int(state.get("tokens_used_today") or 0)
        tokens_all_time = int((tok_all_row["total_tok"] if tok_all_row else 0) or 0) + tokens_in_flight
        cached_all_time = int((tok_all_row["cached_tok"] if tok_all_row else 0) or 0)
        billable_all_time = int((tok_all_row["billable_tok"] if tok_all_row else 0) or 0) + tokens_in_flight
        input_all_time = int((tok_all_row["input_tok"] if tok_all_row else 0) or 0)
        cache_hit_rate_pct = round((cached_all_time / input_all_time) * 100.0, 1) if input_all_time > 0 else 0.0
        tokens_last_24h = int((tok_24h_row["total_tok_24h"] if tok_24h_row else 0) or 0) + tokens_in_flight
        billable_last_24h = int((tok_24h_row["billable_tok_24h"] if tok_24h_row else 0) or 0) + tokens_in_flight
        cached_last_24h = int((tok_24h_row["cached_tok_24h"] if tok_24h_row else 0) or 0)
        avg_tokens_per_cycle = int(round(float((tok_all_row["avg_tok"] if tok_all_row else 0) or 0)))
        nonzero_cycles_count = int((tok_all_row["nonzero_cnt"] if tok_all_row else 0) or 0)
        recent_cycle_tokens: list[dict[str, Any]] = []
        for r in recent_tok_rows:
            cid = str(r["id"] or "")
            lr = live_by_id.get(cid)
            live_t = (
                max(int(lr.get("tokens_used") or 0), int(lr.get("estimated_stream_tokens") or 0))
                if lr is not None
                else int(r["tokens_used"] or 0)
            )
            recent_cycle_tokens.append({
                "id": cid,
                "project_slug": str(r["project_slug"] or ""),
                "axis": str(r["axis"] or ""),
                "status": str(r["status"] or ""),
                "outcome_class": str(r["outcome_class"] or ""),
                "tokens_used": live_t,
                "cached_input_tokens": int(r["cached_input_tokens"] or 0),
                "billable_tokens": int(r["billable_tokens"] or live_t),
                "is_live": lr is not None,
                "created_at": str(r["created_at"] or ""),
            })
        token_telemetry = {
            "tokens_used_today": completed_today_tok,
            "tokens_in_flight": tokens_in_flight,
            "effective_tokens_today": completed_today_tok + tokens_in_flight,
            "tokens_last_24h": tokens_last_24h,
            "billable_tokens_24h": billable_last_24h,
            "cached_input_tokens_24h": cached_last_24h,
            "tokens_all_time": tokens_all_time,
            "billable_tokens_all_time": billable_all_time,
            "cached_input_tokens_all_time": cached_all_time,
            "cache_hit_rate_pct": cache_hit_rate_pct,
            "avg_tokens_per_cycle": avg_tokens_per_cycle,
            "nonzero_cycles_count": nonzero_cycles_count,
            "cycles_last_24h": int((tok_24h_row["cycles_24h"] if tok_24h_row else 0) or 0),
            "unlimited": bool(state.get("token_limit_unlimited", True)),
            "daily_token_cap": int(state.get("daily_token_cap") or 0),
            "recent_cycle_tokens": recent_cycle_tokens,
        }
        with self._lock:
            last_manual = dict(self._last_manual_dispatch) if self._last_manual_dispatch else None
            sched_alive = bool(self._sched_thread is not None and self._sched_thread.is_alive())
            active_parallel_cnt = len(self._active_cycle_slots) + len(self._pending_workers)
            pending_deploy = dict(self._pending_factory_deploy) if self._pending_factory_deploy else None
            last_deploy = dict(self._last_factory_deploy) if self._last_factory_deploy else None
            last_auto_push = dict(self._last_auto_push) if self._last_auto_push else None
        pending_approvals = [] if compact else self.list_pending_merge_approvals()
        signal_digest = state.get("last_signal_digest") or {}
        codex_quota = self._get_codex_quota_snapshot()
        critic_failover = self._get_critic_failover_status(use_live_quota_probe=True)
        deploy_coord_status = self.deploy_coord.get_status(active_counts=self._collect_active_deploy_parties())
        backlog_status = self._get_backlog_status("factory")
        with self.db.connection() as conn:
            feedback = {
                "workflows": kaizen_workflows.coverage(conn),
                "resources": resource_feedback.effectiveness(conn),
                "reflection": factory_self_optimizer.report(conn),
                "findings": [dict(row) for row in conn.execute("""
                    SELECT p.slug,f.category,f.severity,r.target_path,r.state,r.cause_group_key,r.recurrence_count,
                           r.opportunity_id,f.work_item_id FROM director_remediations r
                    JOIN findings f ON f.id=r.finding_id JOIN projects_ref p USING(project_id)
                    WHERE p.status='active' AND f.status IN ('linked','open')
                    ORDER BY f.last_seen_at DESC LIMIT 50""")],
            }
        git_sync = self.get_git_sync_status("factory")
        baseline_health = self.get_baseline_health("factory")
        proposal_counts = self.governance.proposal_counts()
        if compact:
            for field in ("last_signal_digest", "last_signal_digest_json", "last_tick_summary_json"):
                state.pop(field, None)
        return {
            "ok": True,
            "director": state,
            "min_free_ram_mb": self.min_free_ram_mb,
            "max_parallel_cycles": int(state.get("max_parallel_cycles") or DEFAULT_MAX_PARALLEL_CYCLES),
            "active_parallel_cycles": max(active_parallel_cnt, len(live_runs)),
            "token_telemetry": token_telemetry,
            "outcome_counts": global_outcome_counts,
            "true_rejected_cycles": int(global_outcome_counts.get(OUTCOME_REJECTED, 0)),
            "direct_resolved_count": direct_resolved_count,
            "baseline_health": baseline_health,
            "scheduler_alive": sched_alive,
            "last_manual_dispatch": last_manual,
            "gateway_routing": routing,
            "codex_quota": codex_quota,
            "critic_failover": critic_failover,
            "deploy_coordination": deploy_coord_status,
            "git_sync": git_sync,
            "backlog_status": backlog_status,
            "director_feedback": feedback,
            "scheduler_shadow": getattr(self, "_last_shadow", None),
            "auto_deploy": {
                "enabled": True,
                "pending": pending_deploy or (deploy_coord_status if deploy_coord_status.get("active") else None),
                "last_deploy": last_deploy or deploy_coord_status.get("last_deployed"),
                "last_auto_push": last_auto_push,
            },
            "profiles": profiles,
            "open_opportunities_count": open_opps,
            "factory_open_opportunities_count": factory_open_opps,
            "proposals_counts": proposal_counts,
            "pending_proposals_count": int(proposal_counts.get("pending_approval") or 0),
            "active_projects": self.list_active_project_slugs(),
            "signal_counts": signal_digest.get("summary_counts") or {},
            "pending_merge_approvals": pending_approvals,
            "pending_merge_approvals_count": git_sync["pending_exported_count"] if compact else len(pending_approvals),
            "live_cycles": live_runs,
            "recent_cycles": recent_cycles,
            "governor": gov,
        }

    def list_pending_merge_approvals(self, project_slug: str = "") -> list[dict[str, Any]]:
        """List verified exported branches pushed to GitHub and awaiting human approval to merge into `main`."""
        with self.db.connection() as conn:
            if project_slug:
                rows = conn.execute(
                    """
                    SELECT * FROM kaizen_cycles
                     WHERE project_slug = ?
                       AND status = 'exported'
                       AND exported_branch != ''
                       AND (approval_status = 'awaiting_merge_approval' OR approval_status = '')
                     ORDER BY created_at DESC LIMIT 20
                    """,
                    (project_slug,),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT * FROM kaizen_cycles
                     WHERE status = 'exported'
                       AND exported_branch != ''
                       AND (approval_status = 'awaiting_merge_approval' OR approval_status = '')
                     ORDER BY created_at DESC LIMIT 30
                    """
                ).fetchall()
        return [self._hydrate_cycle(dict(r)) for r in rows]

    def get_cycle_detail(self, cycle_id: str) -> dict[str, Any] | None:
        with self.db.connection() as conn:
            row = conn.execute("SELECT * FROM kaizen_cycles WHERE id = ?", (cycle_id,)).fetchone()
        return self._hydrate_cycle(dict(row)) if row else None

    @staticmethod
    def _cycle_summary(row: sqlite3.Row) -> dict[str, Any]:
        item = dict(row)
        verdict = _safe_json_loads(item.pop("council_verdict_json"), {})
        item["rounds_completed"] = int(item.get("rounds_completed") or verdict.get("rounds_completed") or 0)
        item["has_review"] = bool(verdict.get("pre_critique") or verdict.get("debate_transcript") or verdict.get("votes"))
        if not str(item.get("outcome_class") or "").strip():
            item["outcome_class"] = _infer_outcome_class(
                str(item.get("status") or ""),
                reason=str(item.get("summary") or item.get("rollback_reason") or ""),
                council_verdict=verdict,
            )
        _explain_empty_diff(item, verdict)
        return item

    def get_factory_panel(self) -> dict[str, Any]:
        """One refresh of the Factory tab, without duplicate Git probes or review transcripts."""
        status = self.get_director_status(compact=True)
        status["project"] = self.get_project_dashboard("factory", compact=True)
        status["proposals"] = self.governance.list_proposals(limit=40)
        if self.scout is not None:
            status["scout"] = self.scout.get_panel_summary()
        return status

    def get_project_dashboard(self, project_slug: str, *, compact: bool = False) -> dict[str, Any]:
        profile = self.get_or_create_profile(project_slug)
        frontier = self.get_frontier_snapshot(project_slug)
        if compact and frontier:
            frontier.pop("metrics_json", None)
            frontier.pop("metrics_detail", None)
        with self.db.connection() as conn:
            if compact:
                # Filter before LIMIT so archived tasks cannot hide the live queue.
                opps = []
                cutoff, _, _ = self._factory_phase(conn)
                if project_slug != "factory":
                    cutoff = "9999"
                active = policy.mode(project_slug) == "active"
                order = (policy.ORDER.format(evidence=_EVIDENCE_PRIORITY_SQL) if active else
                         f"next_batch, meta_kaizen DESC, retry_rank, {_EVIDENCE_PRIORITY_SQL}, "
                         "o.roi_score DESC, o.attempt_count, o.created_at, o.id")
                for r in conn.execute(
                    f"""
                    SELECT o.id, o.status, o.axis, o.title, o.roi_score, o.expected_gain_pct,
                           o.estimated_tokens, o.target_paths_json, {_FACTORY_META_SQL} AS meta_kaizen,
                           o.created_at > ? AS next_batch, {policy.FIELDS}
                      FROM kaizen_opportunities o LEFT JOIN kaizen_cycles lc ON lc.id = o.last_cycle_id
                     WHERE o.project_slug = ? AND (o.status='running' OR
                           (o.status='open' AND lc.status IS NOT 'exported' AND {policy.ELIGIBLE}))
                     ORDER BY (o.status='running') DESC, {order} LIMIT 30
                    """,
                    (cutoff, project_slug),
                ):
                    item = dict(r)
                    item["target_paths"] = _safe_json_loads(item.pop("target_paths_json"), [])
                    opps.append(item)
            else:
                snaps = [
                    dict(r)
                    for r in conn.execute(
                        "SELECT * FROM kaizen_snapshots WHERE project_slug = ? ORDER BY created_at DESC LIMIT 20",
                        (project_slug,),
                    ).fetchall()
                ]
                opps = [
                    self._hydrate_opportunity(dict(r))
                    for r in conn.execute(
                        """
                        SELECT * FROM kaizen_opportunities
                         WHERE project_slug = ?
                         ORDER BY CASE
                                    WHEN EXISTS (
                                        SELECT 1 FROM kaizen_cycles lc
                                         WHERE lc.id = kaizen_opportunities.last_cycle_id
                                           AND lc.status IN ('deferred', 'exported')
                                    ) THEN 0
                                    WHEN last_cycle_id IS NOT NULL AND last_cycle_id != '' THEN 1
                                    ELSE 2
                                  END ASC,
                                  roi_score DESC, updated_at DESC
                         LIMIT 30
                        """,
                        (project_slug,),
                    ).fetchall()
                ]
            fields = (
                "id, axis, status, outcome_class, failure_reason, summary, rollback_reason, "
                "tokens_used, cached_input_tokens, billable_tokens, duration_ms, rounds_completed, "
                "checkpoint_path, resumed_from_cycle_id, merged_sha, exported_branch, "
                "approval_status, pushed_remote, pr_url, started_at, finished_at, council_verdict_json" if compact else "*"
            )

            def load_cycles(success_only: bool) -> list[dict[str, Any]]:
                clause = "AND status IN ('exported', 'merged')" if success_only else ""
                rows = conn.execute(
                    f"SELECT {fields} FROM kaizen_cycles WHERE project_slug = ? {clause} ORDER BY created_at DESC LIMIT ?",
                    (project_slug, 30 if success_only else 60),
                )
                return [self._cycle_summary(r) if compact else self._hydrate_cycle(dict(r)) for r in rows]

            cycles = load_cycles(False)
            successful_cycles = load_cycles(True)
            status_counts = {
                str(r["status"]): int(r["cnt"])
                for r in conn.execute(
                    "SELECT status, COUNT(*) AS cnt FROM kaizen_cycles WHERE project_slug = ? GROUP BY status",
                    (project_slug,),
                ).fetchall()
            }
            outcome_counts = {k: 0 for k in ALL_OUTCOME_CLASSES}
            for r in conn.execute(
                """
                SELECT COALESCE(NULLIF(outcome_class, ''), UPPER(status)) AS oc, COUNT(*) AS cnt
                  FROM kaizen_cycles
                 WHERE project_slug = ?
                 GROUP BY oc
                """,
                (project_slug,),
            ).fetchall():
                oc_k = str(r["oc"] or "").upper()
                outcome_counts[oc_k] = outcome_counts.get(oc_k, 0) + int(r["cnt"] or 0)
            direct_resolved_proj = int(
                conn.execute(
                    "SELECT COUNT(*) FROM kaizen_opportunities WHERE project_slug = ? AND resolution_kind = 'direct_fixed'",
                    (project_slug,),
                ).fetchone()[0]
            )
        dashboard = {
            "ok": True,
            "project_slug": project_slug,
            "profile": {"merge_policy": profile["merge_policy"]} if compact else profile,
            "frontier_snapshot": frontier,
            "opportunities": opps,
            "cycles": cycles,
            "successful_cycles": successful_cycles,
            "cycle_status_counts": status_counts,
            "cycle_outcome_counts": outcome_counts,
            "direct_resolved_count": direct_resolved_proj,
            "baseline_health": self.get_baseline_health(project_slug),
        }
        if not compact:
            dashboard.update({
                "snapshots": snaps,
                "pending_merge_approvals": self.list_pending_merge_approvals(project_slug),
                "git_sync": self.get_git_sync_status(project_slug),
                "director": self._ensure_director_row(),
            })
        return dashboard

    def summary_stats(self) -> dict[str, Any]:
        try:
            st = self._ensure_director_row()
            with self.db.connection() as conn:
                open_opps = int(conn.execute("SELECT COUNT(*) FROM kaizen_opportunities WHERE status = 'open'").fetchone()[0])
                prof_cnt = int(conn.execute("SELECT COUNT(*) FROM kaizen_profiles WHERE enabled = 1").fetchone()[0])
            return {
                "enabled": bool(st["enabled"]),
                "focus_mode": st["focus_mode"],
                "mission_goal": st["mission_goal"],
                "tokens_used_today": int(st["tokens_used_today"]),
                "daily_token_cap": int(st["daily_token_cap"]),
                "token_limit_unlimited": bool(st["token_limit_unlimited"]),
                "cycles_today": int(st["cycles_today"]),
                "max_cycles_per_day": int(st["max_cycles_per_day"]),
                "cycle_limit_unlimited": bool(st["cycle_limit_unlimited"]),
                "total_merged_cycles": int(st["total_merged_cycles"]),
                "total_rollbacks": int(st["total_rollbacks"]),
                "open_opportunities": open_opps,
                "enabled_projects": prof_cnt,
                "live_cycles": len(self.list_live_runs()),
                "gateway_routing": resolve_asymmetric_gateway_roles(self._list_verified_gateways()),
            }
        except Exception:
            return {"enabled": False, "live_cycles": 0}

    # ── Opportunity Selection & Specialist Execution ──────────────────────────

    def _select_next_opportunity(
        self,
        project_slug: str,
        *,
        opportunity_id: str | None = None,
        axis: str | None = None,
    ) -> dict[str, Any] | None:
        locked = self._live_owned_paths(project_slug)
        with self.db.transaction() as conn:
            rows, _ = self._plan_opportunities(conn, project_slug, 1, locked, opportunity_id, axis)
            if not rows:
                return None
            row = conn.execute("SELECT * FROM kaizen_opportunities WHERE id = ?", (rows[0]["id"],)).fetchone()
            return self._hydrate_opportunity(dict(row))

    def _sibling_locked_paths(self, project_slug: str, *, exclude_cycle_id: str = "") -> list[str]:
        """Return sorted repo-relative paths currently owned by OTHER running cycles or staged exported branches."""
        locked = self._live_owned_paths(project_slug, exclude_cycle_id)
        try:
            with self.db.connection() as conn:
                rows = conn.execute(
                    "SELECT last_cycle_id, target_paths_json FROM kaizen_opportunities WHERE project_slug = ? AND status = 'running'",
                    (project_slug,),
                ).fetchall()
                exported_locked = self._exported_locked_paths(conn, project_slug, exclude_cycle_id=exclude_cycle_id)
            for r in rows:
                if exclude_cycle_id and str(r["last_cycle_id"] or "") == exclude_cycle_id:
                    continue
                for p in _norm_rel_paths(_safe_json_loads(r["target_paths_json"], [])):
                    locked.add(p)
            locked.update(exported_locked)
        except Exception:
            pass
        return sorted(locked)

    @staticmethod
    def _factory_phase(conn: sqlite3.Connection, *, start_batch: bool = False) -> tuple[str, bool, int]:
        """Drain this batch's Director work before allowing other Factory work."""
        state = conn.execute("SELECT factory_batch_cutoff FROM kaizen_director_state WHERE id = 'global'").fetchone()
        cutoff = state[0] if state else ""
        rows = conn.execute(
            f"""
            SELECT o.created_at, {_FACTORY_META_SQL} AS meta
              FROM kaizen_opportunities o LEFT JOIN kaizen_cycles lc ON lc.id = o.last_cycle_id
             WHERE o.project_slug = 'factory'
               AND (o.status = 'running' OR ({policy.ELIGIBLE} AND
                    o.attempt_count < ? AND (lc.status IS NULL OR lc.status NOT IN ('exported','discarded','rolled_back'))
                    AND (o.status = 'open' OR (o.status = 'cooldown' AND
                        (o.cooldown_until <= ? OR lc.status IN ('failed','deferred'))))
               ))
            """, (_MAX_OPPORTUNITY_ATTEMPTS, utc_now_iso()),
        ).fetchall()
        current = [r for r in rows if r["created_at"] <= cutoff]
        if not current:
            current = rows
            new_cutoff = max((r["created_at"] for r in rows), default="")
            if start_batch and new_cutoff != cutoff:
                conn.execute("UPDATE kaizen_director_state SET factory_batch_cutoff = ? WHERE id = 'global'", (new_cutoff,))
            cutoff = new_cutoff
        meta_count = sum(r["meta"] for r in current)
        if policy.mode("factory") == "active":
            return cutoff, False, len(current)
        return cutoff, bool(meta_count), meta_count or len(current)

    @staticmethod
    def _queue_counts(
        conn: sqlite3.Connection, project_slug: str, *, scope: str = "", scope_params: tuple = (),
    ) -> dict[str, int]:
        # A first attempt in flight is not a retry. A final retry still blocks
        # new work even though claiming it incremented attempt_count to the cap.
        row = conn.execute(
            f"""
            WITH queue AS (
                SELECT o.status, CASE
                    WHEN o.last_cycle_id = '' AND o.status!='running' THEN 'new'
                    ELSE {policy.PREVIOUS}
                END AS outcome
                FROM kaizen_opportunities o
                LEFT JOIN kaizen_cycles lc ON lc.id = o.last_cycle_id
                WHERE o.project_slug = ? {scope} AND (o.status = 'running' OR
                    (o.status IN ('open', 'cooldown') AND o.attempt_count < ?))
            )
            SELECT COUNT(*) FILTER (WHERE outcome = 'deferred') AS deferred_count,
                   COUNT(*) FILTER (WHERE outcome = 'failed') AS failed_count,
                   COUNT(*) FILTER (WHERE outcome = 'new') AS new_count,
                   COUNT(*) FILTER (WHERE status = 'open' AND outcome IN ('failed','deferred')) AS open_retries,
                   COUNT(*) FILTER (WHERE status = 'running' AND outcome IN ('failed','deferred')) AS running_retries,
                   COUNT(*) FILTER (WHERE status = 'cooldown' AND outcome IN ('failed','deferred')) AS cooling_retries
              FROM queue
            """,
            (project_slug, *scope_params, _MAX_OPPORTUNITY_ATTEMPTS),
        ).fetchone()
        return dict(row)

    def _get_backlog_status(self, project_slug: str = "factory") -> dict[str, Any]:
        with self.db.connection() as conn:
            counts = self._queue_counts(conn, project_slug)
            _, meta, remaining = self._factory_phase(conn) if project_slug == "factory" else ("", False, 0)
        retries = counts["deferred_count"] + counts["failed_count"]
        return {
            "deferred_count": counts["deferred_count"],
            "failed_count": counts["failed_count"],
            "retryable_count": retries,
            "rejected_count": counts["failed_count"],  # legacy alias
            "new_count": counts["new_count"],
            "unresolved_backlog_count": retries,
            "backlog_drain_mode": retries > 0,
            "scheduler_mode": policy.mode(project_slug),
            "phase": ("meta_kaizen" if meta else "factory") if remaining else "idle",
            "phase_remaining": remaining,
        }

    def _get_last_cycle_postmortem(self, opportunity: dict[str, Any]) -> str:
        """Build a concise postmortem from an opportunity's prior rejected/failed cycle so retries never repeat the same mistake."""
        prev_cid = str(opportunity.get("previous_cycle_id", opportunity.get("last_cycle_id")) or "").strip()
        if not prev_cid:
            return ""
        try:
            with self.db.connection() as conn:
                row = conn.execute(
                    """
                    SELECT status, outcome_class, failure_reason, summary, checkpoint_path,
                           immutable_guard_json, pareto_verdict_json, council_verdict_json
                      FROM kaizen_cycles
                     WHERE id = ?
                    """,
                    (prev_cid,),
                ).fetchone()
            if not row or str(row["status"] or "") not in ("discarded", "failed", "rolled_back", "deferred"):
                return ""
            lines: list[str] = []
            oc_lbl = str(row["outcome_class"] or row["status"] or "")
            summ = str(row["summary"] or "").strip()
            if summ:
                lines.append(f"- Prior outcome ({oc_lbl}): {summ[:300]}")
            ig = _safe_json_loads(row["immutable_guard_json"], {})
            viol_paths = [
                str(v.get("path") or "")
                for v in (ig.get("violations") or [])
                if isinstance(v, dict) and v.get("path")
            ]
            if viol_paths:
                lines.append(
                    f"- HARD PROHIBITION from prior attempt: NEVER modify/create {json.dumps(viol_paths[:6])} (caused immutable harness rejection)."
                )
            pv = _safe_json_loads(row["pareto_verdict_json"], {})
            if pv and pv.get("accepted") is False and pv.get("reasons"):
                lines.append(f"- Prior Pareto failure: {'; '.join(str(x) for x in (pv.get('reasons') or [])[:3])[:260]}")
            cv = _safe_json_loads(row["council_verdict_json"], {})
            req_fixes: list[str] = []
            for pfx in (cv.get("pinned_required_fixes") or []):
                if isinstance(pfx, dict) and str(pfx.get("status") or "open") != "fixed":
                    fxs = str(pfx.get("text") or "").strip()
                    if fxs and fxs not in req_fixes:
                        req_fixes.append(fxs[:240])
            for vt in (cv.get("votes") or []):
                if isinstance(vt, dict) and vt.get("external_cli_reviewed") and vt.get("vote") != "approve":
                    for fx in (vt.get("required_fixes") or [])[:6]:
                        fxs = str(fx or "").strip()
                        if fxs and fxs not in req_fixes:
                            req_fixes.append(fxs[:240])
            if req_fixes:
                lines.append(f"- Prior Critic required fixes: {json.dumps(req_fixes[:8], ensure_ascii=False)}")
            if not lines:
                return ""
            return (
                "\n=== PRIOR ATTEMPT POSTMORTEM (FIX THE ROOT CAUSE — DO NOT REPEAT THIS MISTAKE) ===\n"
                + "\n".join(lines)
                + "\n"
            )
        except Exception:
            return ""

    def _live_owned_paths(self, project_slug: str, exclude_cycle_id: str = "") -> set[str]:
        with self._lock:
            return {
                path for cid, rec in self._live_cycles.items()
                if cid != exclude_cycle_id and rec.get("project_slug") == project_slug
                for path in _norm_rel_paths(rec.get("owned_paths"))
            }

    def _exported_locked_paths(
        self,
        conn: sqlite3.Connection,
        project_slug: str,
        *,
        exclude_cycle_id: str = "",
    ) -> set[str]:
        """Return normalized paths touched by staged `exported` branches awaiting merge on `project_slug`."""
        locked: set[str] = set()
        rows = conn.execute(
            """
            SELECT c.id, c.immutable_guard_json, o.target_paths_json
              FROM kaizen_cycles c
              LEFT JOIN kaizen_opportunities o ON o.id = c.opportunity_id
             WHERE c.project_slug = ?
               AND c.status = 'exported'
               AND c.exported_branch != ''
               AND (c.approval_status = 'awaiting_merge_approval' OR c.approval_status = '')
            """,
            (project_slug,),
        ).fetchall()
        for r in rows:
            if exclude_cycle_id and str(r["id"] or "") == exclude_cycle_id:
                continue
            guard = _safe_json_loads(r["immutable_guard_json"], {})
            if isinstance(guard, dict):
                locked.update(_norm_rel_paths(guard.get("touched_paths")))
            locked.update(_norm_rel_paths(_safe_json_loads(r["target_paths_json"], [])))
        return locked

    def _live_dirty_locked_paths(self, project_slug: str) -> set[str] | None:
        """None means Git could not establish which live files are safe to edit."""
        try:
            pdir = self._resolve_project_dir(project_slug)
            git_root = resolve_git_root(pdir)
        except (ValueError, FileNotFoundError):
            # Queue planning also supports projects without a Git checkout.
            return set()
        try:
            raw_dirty = _live_repo_dirty_paths(git_root)
        except (OSError, subprocess.SubprocessError):
            return None
        if "<git-status-failed>" in raw_dirty:
            return None
        locked = set(_norm_rel_paths(raw_dirty))
        if git_root.is_relative_to(pdir) and git_root != pdir:
            prefix = git_root.relative_to(pdir).as_posix() + "/"
            locked.update(prefix + path for path in list(locked))
        return locked

    def _plan_opportunities(
        self,
        conn: sqlite3.Connection,
        project_slug: str,
        limit: int,
        locked: set[str],
        opportunity_id: str | None = None,
        axis: str | None = None,
        *,
        blocked: dict[str, str] | None = None,
    ) -> tuple[list[sqlite3.Row], str]:
        """Use one queue policy for scheduler previews and atomic worker claims."""
        now = utc_now_iso()
        conn.execute(
            """
            UPDATE kaizen_opportunities
               SET status = 'superseded', cooldown_until = NULL, updated_at = ?
             WHERE project_slug = ? AND status IN ('open', 'cooldown')
               AND (attempt_count >= ? OR EXISTS (
                   SELECT 1 FROM kaizen_cycles lc WHERE lc.id = kaizen_opportunities.last_cycle_id
                     AND lc.status IN ('discarded', 'rolled_back')
                     AND COALESCE(lc.outcome_class, '') NOT IN ('NEEDS_REVISION', 'CANCELLED', 'DRY_RUN_PASSED')
               ))
            """,
            (now, project_slug, _MAX_OPPORTUNITY_ATTEMPTS),
        )
        # Exported branches await approval, even after their cooldown expires.
        conn.execute(
            """
            UPDATE kaizen_opportunities
               SET status = 'open', cooldown_until = NULL, updated_at = ?
             WHERE project_slug = ? AND status = 'cooldown'
               AND (cooldown_until IS NULL OR cooldown_until <= ?)
               AND NOT EXISTS (SELECT 1 FROM kaizen_cycles lc
                                WHERE lc.id = kaizen_opportunities.last_cycle_id AND lc.status = 'exported')
            """,
            (now, project_slug, now),
        )
        # Shared Baseline Health Gate: if baseline is broken for current HEAD/tree, pause normal tasks
        # and schedule ONLY the single dedicated `fix_opportunity_id` for the current failure until resolved!
        baseline_fix_only = False
        baseline_fix_target_id = ""
        if not opportunity_id:
            bh = conn.execute(
                "SELECT * FROM kaizen_baseline_health WHERE project_slug = ? AND status = 'failed'",
                (project_slug,),
            ).fetchone()
            if bh:
                # NEVER mark baseline `healthy` merely because HEAD moved — verification MUST re-run and pass!
                head_moved_unverified = False
                try:
                    pdir = self._resolve_project_dir(project_slug)
                    if (pdir / ".git").exists() and not _live_repo_dirty_paths(pdir):
                        cur_tree = get_worktree_tree_sha(pdir, ref="HEAD")
                        if cur_tree and bh["tree_sha"] and cur_tree != bh["tree_sha"]:
                            head_moved_unverified = True
                except Exception:
                    pass
                if head_moved_unverified:
                    return [], "baseline_needs_recheck"
                cur_fix_id = str(bh["fix_opportunity_id"] or "").strip()
                if cur_fix_id:
                    fix_running = conn.execute(
                        """
                        SELECT 1 FROM kaizen_opportunities
                         WHERE project_slug = ? AND category = ? AND id = ? AND status = 'running' LIMIT 1
                        """,
                        (project_slug, BASELINE_FIX_CATEGORY, cur_fix_id),
                    ).fetchone()
                else:
                    fix_running = conn.execute(
                        """
                        SELECT 1 FROM kaizen_opportunities
                         WHERE project_slug = ? AND category = ? AND status = 'running' LIMIT 1
                        """,
                        (project_slug, BASELINE_FIX_CATEGORY),
                    ).fetchone()
                if fix_running:
                    return [], "baseline_fix_in_progress"
                if cur_fix_id:
                    fix_open = conn.execute(
                        """
                        SELECT id FROM kaizen_opportunities
                         WHERE project_slug = ? AND category = ? AND id = ? AND status = 'open' AND attempt_count < ? LIMIT 1
                        """,
                        (project_slug, BASELINE_FIX_CATEGORY, cur_fix_id, _MAX_OPPORTUNITY_ATTEMPTS),
                    ).fetchone()
                else:
                    fix_open = conn.execute(
                        """
                        SELECT id FROM kaizen_opportunities
                         WHERE project_slug = ? AND category = ? AND status = 'open' AND attempt_count < ? LIMIT 1
                        """,
                        (project_slug, BASELINE_FIX_CATEGORY, _MAX_OPPORTUNITY_ATTEMPTS),
                    ).fetchone()
                if not fix_open:
                    if cur_fix_id:
                        fix_cooling = conn.execute(
                            """
                            SELECT 1 FROM kaizen_opportunities
                             WHERE project_slug = ? AND category = ? AND id = ? AND status = 'cooldown' AND attempt_count < ? LIMIT 1
                            """,
                            (project_slug, BASELINE_FIX_CATEGORY, cur_fix_id, _MAX_OPPORTUNITY_ATTEMPTS),
                        ).fetchone()
                    else:
                        fix_cooling = conn.execute(
                            """
                            SELECT 1 FROM kaizen_opportunities
                             WHERE project_slug = ? AND category = ? AND status = 'cooldown' AND attempt_count < ? LIMIT 1
                            """,
                            (project_slug, BASELINE_FIX_CATEGORY, _MAX_OPPORTUNITY_ATTEMPTS),
                        ).fetchone()
                    if fix_cooling:
                        return [], "baseline_fix_in_cooldown"
                    return [], "baseline_failed_awaiting_manual_fix"
                baseline_fix_only = True
                baseline_fix_target_id = str(fix_open["id"])
            else:
                # Baseline is healthy: retire any lingering open/cooldown baseline_health_fix tasks so scheduler never runs them!
                conn.execute(
                    """
                    UPDATE kaizen_opportunities
                       SET status = 'superseded',
                           cooldown_until = NULL,
                           resolution_kind = CASE WHEN COALESCE(resolution_kind, '') = '' THEN 'direct_fixed' ELSE resolution_kind END,
                           updated_at = ?
                     WHERE project_slug = ?
                       AND category = ?
                       AND status IN ('open', 'cooldown')
                    """,
                    (now, project_slug, BASELINE_FIX_CATEGORY),
                )
        factory_cutoff = None
        filters = [
            "o.project_slug = ?",
            "o.status = 'open'",
            "lc.status IS NOT 'exported'",
            "(COALESCE(o.governance_tier, 'auto') = 'auto' OR (o.governance_tier = 'proposal' AND o.approval_state = 'approved'))",
        ]
        params: list[Any] = [project_slug]
        if baseline_fix_only:
            filters.append("o.category = ?")
            params.append(BASELINE_FIX_CATEGORY)
            if baseline_fix_target_id:
                filters.append("o.id = ?")
                params.append(baseline_fix_target_id)
        elif opportunity_id:
            filters.append("o.id = ?")
            params.append(opportunity_id)
        else:
            filters.append("o.category != ?")
            params.append(BASELINE_FIX_CATEGORY)
            if project_slug == "factory":
                factory_cutoff, _, _ = self._factory_phase(conn, start_batch=True)
            if axis in ("space", "time", "energy"):
                filters.append("o.axis = ?")
                params.append(axis)

        mode = policy.mode(project_slug)
        filters.append(policy.ELIGIBLE)
        if os.getenv("SF_FINDING_BRIDGE", "1") == "0":
            filters.append("o.category!='verified_bug'")
        if os.getenv("SF_DIRECTOR_REFLECTION", "active") != "active":
            filters.append("o.category!='director_reflection'")
        # Legacy barriers are used only for rollback and shadow comparison.
        running_locked = set(locked)
        active_tier = None
        for row in conn.execute(
            f"""SELECT o.target_paths_json, o.created_at, {_FACTORY_META_SQL} AS meta,
                       {policy.PREVIOUS} IN ('failed','deferred') AS retry
                  FROM kaizen_opportunities o WHERE o.project_slug = ? AND o.status = 'running'""",
            (project_slug,),
        ):
            if factory_cutoff is not None:
                tier = (row["created_at"] > factory_cutoff, not row["meta"], not row["retry"])
                active_tier = tier if active_tier is None else min(active_tier, tier)
            paths = _norm_rel_paths(_safe_json_loads(row["target_paths_json"], []))
            if not paths:
                return [], "target_paths_overlap_running"
            running_locked.update(paths)

        # Prevent self-inflicted merge conflicts before burning tokens:
        # during automatic scheduling, do not dispatch tasks whose target paths overlap
        # staged `exported` branches awaiting merge OR files currently modified uncommitted on live `main`.
        exported_locked: set[str] = set()
        dirty_locked: set[str] = set()
        if not opportunity_id:
            exported_locked = self._exported_locked_paths(conn, project_slug)
            dirty = self._live_dirty_locked_paths(project_slug)
            if dirty is None:
                return [], "git_status_unavailable"
            dirty_locked = dirty

        # Stream narrow records until all free slots are filled. The first
        # disjoint task may rank well below a cluster of overlapping tasks.
        tier_sql = "0 AS next_batch, 0 AS core, 0 AS fresh"
        if factory_cutoff is not None:
            tier_sql = f"""o.created_at > ? AS next_batch, NOT {_FACTORY_META_SQL} AS core,
                           CASE WHEN lc.status IN ('failed','deferred') THEN 0 ELSE 1 END AS fresh"""
            params.insert(0, factory_cutoff)
        def ordered_candidates(order):
            return conn.execute(
                f"""
                SELECT o.id, o.target_paths_json, o.last_cycle_id, {tier_sql}, {policy.FIELDS},
                       CASE WHEN lc.failure_reason = 'lane_collision_deferred'
                            THEN lc.immutable_guard_json END AS collision_guard
                  FROM kaizen_opportunities o LEFT JOIN kaizen_cycles lc ON lc.id = o.last_cycle_id
                 WHERE {' AND '.join(filters)}
                 ORDER BY {order}
                """, params,
            )

        if mode != "disabled":
            proposed, proposal_reason = policy.choose(
                ordered_candidates(policy.ORDER.format(evidence=_EVIDENCE_PRIORITY_SQL)), limit,
                running_locked, exported_locked, dirty_locked, _norm_rel_paths, _paths_conflict,
                blocked if mode == "active" else None, current_running=bool(active_tier and not active_tier[0]),
            )
            if mode == "active":
                return proposed, proposal_reason
        candidates = ordered_candidates(f"next_batch, core, fresh, retry_rank, {_EVIDENCE_PRIORITY_SQL}, "
                                "o.roi_score DESC, o.attempt_count, o.created_at, o.id")
        selected = []
        reason = "no_eligible_opportunity"
        for candidate in candidates:
            tier = (candidate["next_batch"], candidate["core"], candidate["fresh"])
            if active_tier is not None and tier > active_tier:
                break
            paths = _norm_rel_paths(_safe_json_loads(candidate["target_paths_json"], []))
            # A collision may involve a test or helper outside the original proposal.
            # Keep that file in the retry check until the earlier worker releases it.
            if candidate["collision_guard"]:
                guard = _safe_json_loads(candidate["collision_guard"], {})
                if isinstance(guard, dict):
                    paths.extend(_norm_rel_paths(guard.get("touched_paths")))
            blocker = ""
            if running_locked and (not paths or _paths_conflict(paths, running_locked)):
                blocker = "target_paths_overlap_running"
                active_tier = tier
            elif exported_locked and (not paths or _paths_conflict(paths, exported_locked)):
                blocker = "target_paths_overlap_exported"
            elif dirty_locked and (not paths or _paths_conflict(paths, dirty_locked)):
                blocker = "target_paths_dirty_in_live_repo"
            if blocker:
                if blocked is not None and len(blocked) < 30:
                    blocked[candidate["id"]] = blocker
                if reason == "no_eligible_opportunity" or blocker == "target_paths_overlap_running":
                    reason = blocker
                continue
            active_tier = tier
            selected.append(candidate)
            if len(selected) >= limit or not paths:
                break
            running_locked.update(paths)
        if mode == "shadow":
            self._last_shadow = {"project": project_slug, "at": now,
                                 "legacy": [r["id"] for r in selected],
                                 "proposed": [r["id"] for r in proposed],
                                 "reason": proposal_reason}
        return selected, "" if selected else reason

    def _claim_next_opportunity(
        self,
        project_slug: str,
        *,
        cycle_id: str,
        opportunity_id: str | None = None,
        axis: str | None = None,
    ) -> tuple[dict[str, Any] | None, str]:
        locked = self._live_owned_paths(project_slug, cycle_id)
        try:
            pdir: Path | None = self._resolve_project_dir(project_slug)
        except Exception:
            pdir = None
        with self.db.transaction() as conn:
            rows, reason = self._plan_opportunities(conn, project_slug, 1, locked, opportunity_id, axis)
            if not rows:
                return None, reason
            chosen = rows[0]
            chosen_full = conn.execute("SELECT * FROM kaizen_opportunities WHERE id = ?", (chosen["id"],)).fetchone()
            if not chosen_full:
                return None, "no_eligible_opportunity"
            ok_claim, deny_reason, claim_meta = self.governance.validate_and_stamp_claim_tx(
                conn,
                dict(chosen_full),
                cycle_id=cycle_id,
                repo_root=pdir,
            )
            if not ok_claim:
                return None, deny_reason or "governance_claim_denied"
            cur = conn.execute(
                """
                UPDATE kaizen_opportunities
                   SET status = 'running', cooldown_until = NULL, last_cycle_id = ?,
                       attempt_count = attempt_count + 1,
                       claim_token = ?, claimed_parent_sha = ?, claim_boot_id = ?,
                       claim_expires_at = ?, writer_epoch = ?, updated_at = ?
                 WHERE id = ? AND status = 'open'
                """,
                (
                    cycle_id,
                    claim_meta.get("claim_token", ""),
                    claim_meta.get("claimed_parent_sha", ""),
                    claim_meta.get("claim_boot_id", ""),
                    claim_meta.get("claim_expires_at"),
                    int(claim_meta.get("writer_epoch") or CURRENT_SCHEMA_EPOCH),
                    utc_now_iso(),
                    chosen["id"],
                ),
            )
            if cur.rowcount != 1:
                return None, "no_eligible_opportunity"
            updated = conn.execute("SELECT * FROM kaizen_opportunities WHERE id = ?", (chosen["id"],)).fetchone()
        opportunity = self._hydrate_opportunity(dict(updated))
        opportunity["previous_cycle_id"] = chosen["last_cycle_id"]
        return opportunity, ""

    def _set_opportunity_state(
        self,
        opportunity_id: str,
        *,
        status: str,
        cycle_id: str,
        cooldown_minutes: int | None = None,
        increment_attempt: bool = False,
    ) -> None:
        cd_until = _iso_after_minutes(cooldown_minutes) if cooldown_minutes else None
        with self.db.transaction() as conn:
            conn.execute(
                """
                UPDATE kaizen_opportunities
                   SET status = ?,
                       cooldown_until = ?,
                       last_cycle_id = ?,
                       attempt_count = attempt_count + ?,
                       updated_at = ?
                 WHERE id = ?
                """,
                (status, cd_until, cycle_id, 1 if increment_attempt else 0, utc_now_iso(), opportunity_id),
            )

    def _list_verified_gateways(self) -> list[dict[str, Any]]:
        try:
            caps = self.db.list_adapter_capabilities()
            return [c for c in caps if c.get("production_enabled")]
        except Exception:
            return []

    def _get_codex_quota_snapshot(self, *, ttl_seconds: float = 30.0) -> dict[str, Any]:
        now_m = time.monotonic()
        with self._lock:
            if self._codex_quota_cache is not None and (now_m - self._codex_quota_cache[0]) < ttl_seconds:
                return dict(self._codex_quota_cache[1])
        snap = _read_codex_local_quota_snapshot()
        with self._lock:
            self._codex_quota_cache = (now_m, snap)
        return dict(snap)

    @staticmethod
    def _critic_cooldown_entry(gw: str, cooldown: GatewayCooldown) -> dict[str, Any]:
        return {
            "gateway": gw,
            "reason": (cooldown.reason or "quota/credit cooldown")[:240],
            "detected_at": cooldown.updated_at or utc_now_iso(),
            "cooldown_until_mono": time.monotonic() + cooldown.remaining,
            "cooldown_until_iso": cooldown.expires_at,
            "fallback_gateway": "",
            "fallback_model": "",
            "from_shared_db": True,
        }

    def _read_db_gateway_cooldown(self, gateway_id: str) -> dict[str, Any] | None:
        gw = str(gateway_id or "").strip()
        cooldown = read_gateway_cooldown(self.db, gw)
        return self._critic_cooldown_entry(gw, cooldown) if cooldown else None

    def _persist_db_gateway_cooldown(
        self, gateway_id: str, *, reason: str = "", expires_at: str = "", clear: bool = False,
        failure_kind: str = "quota_exhausted",
    ) -> GatewayCooldown | None:
        gw = str(gateway_id or "").strip()
        if clear:
            clear_gateway(self.db, gw, read_gateway_cooldown(self.db, gw, include_expired=True))
        elif expires_at:
            return save_gateway(self.db, gw, reason=reason or failure_kind, failure_kind=failure_kind, expires_at=expires_at)
        return None

    def _is_critic_gateway_cooled_down(
        self,
        gateway_id: str,
        *,
        use_live_quota_probe: bool = False,
    ) -> dict[str, Any] | None:
        """Return active quota/credit cooldown entry for a critic gateway, auto-clearing if expired."""
        gw = str(gateway_id or "").strip()
        if not gw:
            return None
        with self._critic_cooldown_lock:
            try:
                current = observe_gateway(self.db, gw)
                readable = True
            except Exception:
                current, readable = None, False
            now_m = time.monotonic()
            entry = self._critic_gateway_cooldown.get(gw)
            if entry and entry["cooldown_until_mono"] > now_m:
                # Only trust a cached DB value when SQLite is unavailable or its revision still matches.
                if not readable or (entry.get("_local_only") and not (current and current.remaining > 1.0)) or (
                    current and current.remaining > 1.0 and entry.get("_revision") == current.revision
                    and entry["cooldown_until_iso"] == current.expires_at
                ):
                    return {k: v for k, v in entry.items() if not k.startswith("_")}
            self._critic_gateway_cooldown.pop(gw, None)
            if current and current.remaining > 1.0:
                entry = self._critic_cooldown_entry(gw, current)
                self._critic_gateway_cooldown[gw] = {**entry, "_revision": current.revision}
                return entry
        if use_live_quota_probe and gw == "codex_local":
            # This is a CLI routing constraint, not a quota event. Re-evaluate
            # on every live call without writing a shared gateway cooldown.
            if codex_uses_blocked_local_router():
                return {"gateway": gw, "reason": "Sandbox CLI chặn kết nối tới 9Router nội bộ"}
            cq = self._get_codex_quota_snapshot()
            if cq.get("exhausted") and cq.get("primary_resets_at"):
                rem_sec = max(15.0, float(cq["primary_resets_at"]) - time.time() + 15.0)
                return {
                    "gateway": "codex_local",
                    "reason": (
                        f"Codex 5h quota {int(round(float(cq.get('primary_used_pct') or 100)))}% "
                        f"(weekly {int(round(float(cq.get('secondary_used_pct') or 0)))}%)"
                    ),
                    "detected_at": utc_now_iso(),
                    "cooldown_until_mono": now_m + rem_sec,
                    "cooldown_until_iso": str(cq.get("primary_resets_at_iso") or ""),
                    "fallback_gateway": "",
                    "fallback_model": "",
                    "from_live_quota": True,
                }
        return None

    def _record_critic_gateway_cooldown(
        self,
        gateway_id: str,
        reason: str,
        *,
        fallback_gw: str = "",
        fallback_model: str = "",
        cooldown_seconds: float | None = None,
        use_live_quota_probe: bool = False,
        failure_kind: str = "quota_exhausted",
    ) -> dict[str, Any]:
        gw = str(gateway_id or "").strip()
        cd_sec = max(
            60.0,
            float(cooldown_seconds if cooldown_seconds is not None else CRITIC_QUOTA_COOLDOWN_SECONDS),
        )
        until_iso = (datetime.now(timezone.utc) + timedelta(seconds=cd_sec)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        if use_live_quota_probe and gw == "codex_local" and cooldown_seconds is None:
            cq = self._get_codex_quota_snapshot(ttl_seconds=5.0)
            if cq.get("exhausted") and cq.get("primary_resets_at"):
                reset_with_grace = float(cq["primary_resets_at"]) + 15.0
                exact_rem = reset_with_grace - time.time()
                if 30.0 <= exact_rem <= 6 * 3600.0:
                    cd_sec = exact_rem
                    until_iso = datetime.fromtimestamp(reset_with_grace, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        entry = {
            "gateway": gw,
            "reason": str(reason or "quota/credit exhausted")[:240],
            "detected_at": utc_now_iso(),
            "cooldown_until_mono": time.monotonic() + cd_sec,
            "cooldown_until_iso": until_iso,
            "fallback_gateway": str(fallback_gw or "").strip(),
            "fallback_model": str(fallback_model or "").strip(),
        }
        with self._critic_cooldown_lock:
            saved = self._persist_db_gateway_cooldown(
                gw, reason=entry["reason"], failure_kind=failure_kind, expires_at=until_iso,
            )
            if saved:
                if saved.expires_at != until_iso:
                    entry = {
                        **self._critic_cooldown_entry(gw, saved),
                        "fallback_gateway": entry["fallback_gateway"],
                        "fallback_model": entry["fallback_model"],
                    }
                entry["detected_at"] = saved.updated_at
            self._critic_gateway_cooldown[gw] = {
                **entry, "_revision": saved.revision if saved else None, "_local_only": saved is None,
            }
        return entry

    def _resolve_fallback_critic_targets(
        self,
        primary_gw: str,
        *,
        primary_model: str = "",
        builder_gw: str = "",
        builder_model: str = "",
    ) -> list[tuple[str, str]]:
        """Build ordered READ-ONLY adversarial critic failover targets when primary hits credit/quota exhaustion.

        Order:
          1. Any OTHER verified non-builder external gateway (Claude/DeepSeek/Anthropic/Gemini/OpenRouter/...)
          2. Independent model families on verified `agy_local` (preferring a distinct family from Builder,
             e.g. `gemini-4-carbon-high` / `gemini-4-hydrogen-high` vs Builder's `neon`).
        """
        verified = self._list_verified_gateways()
        verified_ids = [
            str(g.get("adapter_id") or "").strip()
            for g in verified
            if str(g.get("adapter_id") or "").strip() and g.get("adapter_id") != "deterministic_local"
        ]
        ordered: list[tuple[str, str]] = []
        seen: set[tuple[str, str]] = {(str(primary_gw or "").strip(), str(primary_model or "").strip())}

        def _add(gw: str, mdl: str) -> None:
            key = (str(gw or "").strip(), str(mdl or "").strip())
            if not key[0] or key in seen:
                return
            seen.add(key)
            ordered.append(key)

        # 1) Other verified external gateways first (prefer gateways distinct from both primary and builder)
        # When `codex_local` exhausts credits, prefer custom 9Router / Codex proxy API gateways FIRST
        # (preserves true `cx/gpt-6.3-astra` cross-provider critique before falling back to `agy_local`).
        def _is_codex_proxy(g: str) -> bool:
            if g == "custom_api_9router" or "9router" in g.lower():
                return True
            try:
                import cli_adapters  # noqa: E402

                return bool(cli_adapters.is_codex_proxy_api_adapter(g))
            except Exception:
                return False

        custom_codex_proxies = [
            g for g in verified_ids
            if g != primary_gw and g != "agy_local" and _is_codex_proxy(g)
        ]
        custom_other_apis = [
            g for g in verified_ids
            if g != primary_gw and g != "agy_local" and g.startswith("custom_api_") and g not in custom_codex_proxies
        ]
        base_ext_priority = (
            "claude_local",
            "deepseek_api",
            "anthropic_api",
            "gemini_local",
            "openrouter_api",
            "openai_api",
            "gemini_api",
            "groq_api",
            "xai_api",
            "codex_local",
        )
        if primary_gw == "codex_local":
            ext_order = [
                *custom_codex_proxies,
                *custom_other_apis,
                *base_ext_priority,
            ]
        else:
            ext_order = [
                *base_ext_priority,
                *custom_codex_proxies,
                *custom_other_apis,
            ]
        ext_order += [g for g in verified_ids if g not in ext_order and g != "agy_local"]
        for aid in ext_order:
            if aid not in verified_ids or aid == primary_gw or aid == "agy_local":
                continue
            if self._is_critic_gateway_cooled_down(aid) is not None:
                continue
            mdl = choose_diverse_model_for_role(aid, "ux_parity_critic", "verification")
            if not mdl:
                try:
                    import cli_adapters  # noqa: E402

                    acfg = (cli_adapters._load_config().get("adapters") or {}).get(aid) or {}
                    mdl = str(acfg.get("default_model") or "").strip()
                except Exception:
                    mdl = ""
            _add(aid, mdl)

        # 2) Independent READ-ONLY model families on verified `agy_local` (distinct from Builder's family first!)
        if "agy_local" in verified_ids and self._is_critic_gateway_cooled_down("agy_local") is None:
            builder_fam = _agy_model_family(builder_model) if builder_model else "neon"
            distinct_fam = [m for m in _AGY_CRITIC_FALLBACK_MODELS if _agy_model_family(m) != builder_fam]
            same_fam = [m for m in _AGY_CRITIC_FALLBACK_MODELS if _agy_model_family(m) == builder_fam]
            for mdl in distinct_fam + same_fam:
                if primary_gw == "agy_local" and mdl == primary_model:
                    continue
                _add("agy_local", mdl)

        return ordered

    def _get_critic_failover_status(self, *, use_live_quota_probe: bool = False) -> dict[str, Any]:
        """Report whether the primary adversarial critic gateway is on credit/quota failover."""
        cooled = self._is_critic_gateway_cooled_down(
            MAJOR_CRITIC_DEFAULT_GATEWAY,
            use_live_quota_probe=use_live_quota_probe,
        )
        cq = self._get_codex_quota_snapshot() if (use_live_quota_probe and MAJOR_CRITIC_DEFAULT_GATEWAY == "codex_local") else {}
        if not cooled:
            return {
                "active": False,
                "primary_gateway": MAJOR_CRITIC_DEFAULT_GATEWAY,
                "primary_model": MAJOR_CRITIC_DEFAULT_MODEL,
                "reason": "",
                "detected_at": "",
                "cooldown_until": "",
                "fallback_gateway": "",
                "fallback_model": "",
                "primary_used_pct": cq.get("primary_used_pct"),
                "secondary_used_pct": cq.get("secondary_used_pct"),
                "resets_at": str(cq.get("primary_resets_at_iso") or ""),
            }
        fb_gw = str(cooled.get("fallback_gateway") or "").strip()
        fb_mdl = str(cooled.get("fallback_model") or "").strip()
        if not fb_gw:
            cands = self._resolve_fallback_critic_targets(
                MAJOR_CRITIC_DEFAULT_GATEWAY,
                primary_model=MAJOR_CRITIC_DEFAULT_MODEL,
            )
            if cands:
                fb_gw, fb_mdl = cands[0]
        return {
            "active": True,
            "primary_gateway": MAJOR_CRITIC_DEFAULT_GATEWAY,
            "primary_model": MAJOR_CRITIC_DEFAULT_MODEL,
            "reason": str(cooled.get("reason") or ""),
            "detected_at": str(cooled.get("detected_at") or ""),
            "cooldown_until": str(cooled.get("cooldown_until_iso") or ""),
            "fallback_gateway": fb_gw,
            "fallback_model": fb_mdl,
            "primary_used_pct": cq.get("primary_used_pct"),
            "secondary_used_pct": cq.get("secondary_used_pct"),
            "resets_at": str(cq.get("primary_resets_at_iso") or cooled.get("cooldown_until_iso") or ""),
        }

    def _invoke_critic_with_quota_failover(
        self,
        *,
        invoker: Callable[..., dict[str, Any]],
        critic_agent: dict[str, Any],
        invoke_kwargs: dict[str, Any],
        builder_gw: str = "",
        builder_model: str = "",
        exclude_gateways: set[str] | frozenset[str] | None = None,
        exclude_models: set[str] | frozenset[str] | None = None,
        exclude_model_families: set[str] | frozenset[str] | None = None,
    ) -> dict[str, Any]:
        """Run a READ-ONLY critic with automatic credit/quota/auth/permission failover and post-failover model dedup.

        - Uses primary (`codex_local/gpt-6.3-astra`) whenever healthy & not in cooldown.
        - Fails over on quota/credits/billing/auth/permission/unsupported-model gateway failures.
        - Enforces `exclude_gateways`, `exclude_models`, and `exclude_model_families` on fallback selection so
          failover NEVER routes a second seat onto an already-consulted model brain or model family.
        - Non-gateway errors (e.g. timeouts, crashes, malformed JSON) fail closed immediately!
        """
        primary_gw = str(critic_agent.get("model_gateway") or MAJOR_CRITIC_DEFAULT_GATEWAY).strip()
        is_default_major = primary_gw == MAJOR_CRITIC_DEFAULT_GATEWAY or bool(critic_agent.get("mandatory_for_major"))
        primary_model = str(
            critic_agent.get("model_name") or (MAJOR_CRITIC_DEFAULT_MODEL if is_default_major else "")
        ).strip()
        use_live_probe = invoker in (self._invoke_pre_execution_astra_critic, self._invoke_external_critic_cli)
        fallbacks = self._resolve_fallback_critic_targets(
            primary_gw,
            primary_model=primary_model,
            builder_gw=builder_gw,
            builder_model=builder_model,
        )
        excluded_gws = {str(g).strip() for g in (exclude_gateways or ()) if str(g).strip()}
        excluded_mdls = {_canonical_critic_model_id(m) for m in (exclude_models or ()) if _canonical_critic_model_id(m)}
        excluded_fams = {str(f).strip().lower() for f in (exclude_model_families or ()) if str(f).strip()}
        has_exclusions = bool(excluded_gws or excluded_mdls or excluded_fams)

        def _is_excluded_target(gw: str, mdl: str) -> bool:
            if excluded_gws and gw in excluded_gws:
                return True
            if excluded_gws and builder_gw and gw == builder_gw:
                return True
            canon = _canonical_critic_model_id(mdl)
            if excluded_mdls and canon and canon in excluded_mdls:
                return True
            fam = _critic_model_family(mdl)
            if excluded_fams and fam and fam in excluded_fams:
                return True
            return False

        if has_exclusions:
            fallbacks = [
                (gw, mdl)
                for gw, mdl in fallbacks
                if not _is_excluded_target(gw, mdl)
            ]
        cooled = self._is_critic_gateway_cooled_down(primary_gw, use_live_quota_probe=use_live_probe)
        attempts: list[tuple[str, str, bool]] = []
        active_fb_reason = ""
        if cooled is not None:
            if fallbacks:
                active_fb_reason = str(cooled.get("reason") or "primary critic gateway quota/credit cooldown")[:240]
                for gw, mdl in fallbacks[:3]:
                    attempts.append((gw, mdl, True))
            elif has_exclusions:
                return {
                    "ok": False,
                    "skipped_duplicate_gateway": True,
                    "skipped_duplicate_model": bool(excluded_mdls or excluded_fams),
                    "parsed": {},
                    "tokens_used": 0,
                    "usage_breakdown": _extract_usage_breakdown({}),
                    "attempted_gateways": [],
                    "gateway": primary_gw,
                    "model": primary_model,
                    "error": "All fallback critic gateways/models already consulted in this council",
                }
            else:
                return {
                    "ok": False, "parsed": {}, "tokens_used": 0,
                    "usage_breakdown": _extract_usage_breakdown({}),
                    "attempted_gateways": [],
                    "gateway": primary_gw, "model": primary_model,
                    "error": "Critic gateway is cooling down and no fallback is available",
                }
        else:
            attempts.append((primary_gw, primary_model, False))
            for gw, mdl in fallbacks[:3]:
                attempts.append((gw, mdl, True))

        total_tokens = 0
        total_usage = _extract_usage_breakdown({})
        tried_gws: list[str] = []
        last_res: dict[str, Any] = {
            "ok": False,
            "parsed": {},
            "tokens_used": 0,
            "usage_breakdown": dict(total_usage),
            "attempted_gateways": [],
            "gateway": primary_gw,
            "model": primary_model,
            "error": "No critic gateway available",
        }
        # Filter optional fields before invocation for older adapters. A
        # TypeError inside the critic must never replay a paid request.
        call_kwargs = dict(invoke_kwargs)
        try:
            params = inspect.signature(invoker).parameters
        except (TypeError, ValueError):
            params = None
        if params is not None and not any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
            for key in (
                "verification_receipt",
                "revision_round",
                "debate_history",
                "pinned_required_fixes",
                "incremental_diff",
                "contradiction_reasons",
                "contradiction_retry",
            ):
                if key not in params:
                    call_kwargs.pop(key, None)

        for idx, (cand_gw, cand_model, is_fb) in enumerate(attempts):
            if is_fb and self._is_critic_gateway_cooled_down(cand_gw, use_live_quota_probe=use_live_probe) is not None:
                continue
            if cand_gw and cand_gw not in tried_gws:
                tried_gws.append(cand_gw)
            cand_agent = {**critic_agent, "model_gateway": cand_gw, "model_name": cand_model}
            res = invoker(**{**call_kwargs, "critic_agent": cand_agent})
            if not isinstance(res, dict):
                res = {"ok": False, "parsed": {}, "tokens_used": 0, "error": "Invalid critic invoker return"}
            step_usage = _extract_usage_breakdown(res)
            _add_usage_breakdowns(total_usage, step_usage)
            total_tokens += max(0, int(res.get("tokens_used") or step_usage["total_tokens"] or 0))
            last_res = dict(res)
            last_res["tokens_used"] = total_tokens
            last_res["usage_breakdown"] = dict(total_usage)
            last_res["attempted_gateways"] = list(tried_gws)
            if not last_res.get("gateway"):
                last_res["gateway"] = cand_gw
            if not last_res.get("model"):
                last_res["model"] = cand_model

            if res.get("concurrency_deferred"):
                return last_res

            if res.get("ok") and isinstance(res.get("parsed"), dict) and res.get("parsed"):
                # The primary was admitted only when no active cooldown existed.
                # A row written while it ran belongs to another attempt.
                if is_fb:
                    last_res["failover_from"] = f"{primary_gw}/{primary_model}"
                    last_res["failover_reason"] = active_fb_reason or "quota/credit exhausted"
                return last_res

            err_msg = str(res.get("error") or "").strip()
            raw_msg = str(res.get("raw") or "").strip()
            should_fb, fb_kind = _is_critic_gateway_failover_error(err_msg, raw_msg)
            if should_fb:
                next_gw, next_mdl = (
                    (attempts[idx + 1][0], attempts[idx + 1][1]) if (idx + 1) < len(attempts) else ("", "")
                )
                self._record_critic_gateway_cooldown(
                    cand_gw,
                    err_msg or raw_msg,
                    fallback_gw=next_gw,
                    fallback_model=next_mdl,
                    use_live_quota_probe=use_live_probe and fb_kind == "quota_exhausted",
                    failure_kind=fb_kind,
                )
                if not active_fb_reason:
                    active_fb_reason = (err_msg or raw_msg)[:240]
                continue

            # Non-gateway error (timeout, crash, malformed JSON) -> STRICT FAIL-CLOSED!
            return last_res

        return last_res

    def _invoke_pre_execution_astra_critic(
        self,
        *,
        critic_agent: dict[str, Any],
        worktree_path: Path,
        opportunity: dict[str, Any],
        decision_impact: dict[str, Any],
        profile: dict[str, Any],
        cycle_id: str = "",
        cancel_event: threading.Event | None = None,
    ) -> dict[str, Any]:
        """Spawn a READ-ONLY GPT-6.3-Astra adversarial analyst BEFORE editing code for major optimizations."""
        gw_id = str(critic_agent.get("model_gateway") or MAJOR_CRITIC_DEFAULT_GATEWAY).strip()
        model_name = str(critic_agent.get("model_name") or MAJOR_CRITIC_DEFAULT_MODEL).strip()
        stateless_or_headless_ro = _is_http_api_gateway(gw_id) or gw_id == "agy_local"
        opp_query = " ".join(
            str(x)
            for x in (
                opportunity.get("title") or "",
                opportunity.get("rationale") or "",
                opportunity.get("category") or "",
                opportunity.get("description") or "",
            )
            if x
        )[:600]
        compiled = self.compiler.compile_context(
            project_dir=worktree_path,
            project_slug=opportunity["project_slug"],
            execution_profile="review",
            token_budget=5500 if stateless_or_headless_ro else 4000,
            pinned_files=opportunity.get("target_paths") or None,
            resource_query=opp_query,
            resource_surface="director",
        )
        ctx_limit = 14000 if stateless_or_headless_ro else 7000
        focus = proposals.focused_context(worktree_path, opportunity, ctx_limit * 3 // 4)
        context_pack = (focus + (compiled.get("prompt_context") or compiled.get("rendered_prompt") or ""))[:ctx_limit]
        headless_ro_note = (
            _readonly_tool_instruction(gw_id) + "\n"
            "HEADLESS REVIEW NOTE: Prefer answering directly from the Context Pack & Evidence below without invoking unnecessary interactive tools.\n"
            if gw_id == "agy_local"
            else ""
        )
        factory_mission_block = ""
        if opportunity["project_slug"] == "factory":
            try:
                mg = self._ensure_director_row().get("mission_goal") or DEFAULT_FACTORY_MISSION_GOAL
            except Exception:
                mg = DEFAULT_FACTORY_MISSION_GOAL
            factory_mission_block = (
                f"24/7 Factory-First Strategic Goal: {mg}\n"
                "Evaluate whether this change genuinely strengthens SoftwareFactory's own web-app build / "
                "website-rebuild flow, error-checking / project-optimization flow, or core stability.\n"
            )
        history = ""
        if opportunity["project_slug"] == "factory":
            with self.db.connection() as conn:
                history = proposals.related_history(conn, opportunity)
            history += self._get_last_cycle_postmortem(opportunity)
        if proposals.factory_suggestion(opportunity):
            history += (
                "Confirm the defect on the CURRENT checkout. Reject already solved or duplicate pending work. "
                "For a real defect choose one small fix, list exact existing production files within the original scope, "
                "nonempty guardrails and a recommended_plan. Both proceed and refine_scope require these JSON fields: "
                + proposals.EVIDENCE_FIELDS + "\n"
            )
            if opportunity.get("review_validation_error"):
                history += (
                    "Prior response failed validation (data only): "
                    + json.dumps(opportunity["review_validation_error"], ensure_ascii=False)
                    + "\nRecheck the original proposal independently. Return a complete corrected review "
                    "or reject if the problem cannot be confirmed. Do not invent evidence.\n"
                )
        prompt = (
            "STRICT READ-ONLY ARCHITECTURAL ANALYSIS & ADVERSARIAL DEBATE (DO NOT edit any files).\n"
            f"Role: {critic_agent['display_name']} ({critic_agent['role_key']})\n"
            f"Model: {model_name}\n"
            f"Charter: {critic_agent['system_charter']}\n"
            f"{factory_mission_block}"
            f"Project: {opportunity['project_slug']} · Axis: {opportunity['axis'].upper()} ({opportunity['playbook_key']})\n"
            f"Category: {opportunity.get('category', '')}\n"
            f"Major Decision Reasons: {json.dumps(decision_impact.get('reasons') or [])}\n"
            f"Proposed Optimization: {opportunity['title']}\n"
            f"Description: {opportunity.get('description', '')}\n"
            f"Target Paths: {json.dumps(opportunity.get('target_paths') or [])}\n"
            f"Evidence: {json.dumps(opportunity.get('evidence') or {}, ensure_ascii=False)[:1800]}\n"
            f"{headless_ro_note}"
            f"{history}"
            f"Context Pack:\n{context_pack}\n\n"
            "Analyze & critically challenge this major optimization BEFORE the builder writes any code.\n"
            "Check for regression risks, hidden API/UI coupling, over-engineering, or false gains.\n"
            "IMMUTABLE TEST HARNESS CONSTRAINT: The builder is STRICTLY FORBIDDEN from modifying existing test files. "
            "If regression tests are needed, recommend adding a brand-new standalone regression test file (e.g., `scripts/test_<feature>.py`) — NEVER recommend modifying existing test files.\n"
            "If the underlying problem is real (even if the initial scope is too broad), prefer decision='refine_scope' with concrete guardrails and an ordered surgical plan.\n"
            "Only set decision='reject' if the premise itself is a false positive, unsafe, or zero ROI — and when rejecting, optionally propose better concrete replacement_proposals.\n\n"
            "Return ONLY a single JSON object:\n"
            '{"decision": "proceed"|"refine_scope"|"reject", "risk_level": "low"|"medium"|"high", '
            '"analysis": "concise architectural trade-off analysis", '
            '"counterarguments": ["specific risk or counter-argument"], '
            '"guardrails": ["mandatory constraint builder must obey"], '
            '"recommended_plan": ["safe surgical step 1", "step 2"], '
            '"narrowed_target_paths": ["src/..."], '
            + (proposals.EVIDENCE_FIELDS + ", " if proposals.factory_suggestion(opportunity) else "")
            + '"replacement_proposals": [{"axis": "space"|"time"|"energy", "title": "better concrete win", "target_paths": ["src/..."], '
            + proposals.EVIDENCE_FIELDS + ', "expected_gain_pct": 15}]}'
        )
        try:
            slot_ok, _ = self._wait_for_governor_slot(
                kind="worker",
                owner_id=f"{cycle_id}:pre_critic:{critic_agent['role_key']}" if cycle_id else "",
                cancel_event=cancel_event,
            )
            if not slot_ok:
                return {
                    "ok": False,
                    "concurrency_deferred": True,
                    "parsed": {},
                    "tokens_used": 0,
                    "gateway": gw_id,
                    "model": model_name,
                    "error": "Gateway/ResourceGovernor slots busy — deferred before calling AI",
                }
            import cli_adapters  # noqa: E402

            res = cli_adapters.execute_prompt(
                {
                    "adapter_id": gw_id,
                    "model": model_name,
                    "prompt": prompt,
                    "cwd": str(worktree_path),
                    "readonly": True,
                    "execution_mode": "review",
                    "timeout_seconds": 3600,
                    "max_wall_seconds": 0,
                },
                cancel_event=cancel_event,
                on_progress=self._make_cli_progress_handler(
                    cycle_id,
                    phase_prefix=f"🧠 {model_name}",
                ) if cycle_id else None,
                concurrency_governor=self.governor,
                slot_owner_id=f"{cycle_id}:pre_critic:{critic_agent['role_key']}" if cycle_id else None,
            )
            resource_feedback.observe(self.db, cycle_id, opportunity["project_slug"], "director",
                                      resource_feedback.from_refs(compiled, context_pack), required=True,
                                      events=res.get("tool_events"), run_id=new_id("critic"), turn_ok=bool(res.get("ok")))
            ub = _extract_usage_breakdown(res)
            toks = ub["total_tokens"]
            resolved_model = str(res.get("model") or model_name or "").strip()
            reply = str(res.get("reply") or res.get("output") or "").strip()
            parsed = _extract_json_block(reply)
            ok = bool(res.get("ok")) and bool(parsed)
            err_detail = str(res.get("error") or res.get("stderr") or "").strip()
            return {
                "ok": ok,
                "parsed": parsed,
                "tokens_used": toks,
                "usage_breakdown": ub,
                "gateway": gw_id,
                "model": resolved_model,
                "raw": reply[:400],
                "error": "" if ok else (err_detail or "Invalid or empty JSON critique from Astra")[:240],
            }
        except ConcurrencyLimitError as exc:
            return {
                "ok": False,
                "concurrency_deferred": True,
                "parsed": {},
                "tokens_used": 0,
                "gateway": gw_id,
                "model": model_name,
                "error": str(exc)[:240],
            }
        except Exception as exc:
            return {
                "ok": False,
                "parsed": {},
                "tokens_used": 0,
                "gateway": gw_id,
                "model": model_name,
                "error": str(exc)[:240],
            }

    def _default_agent_execute(
        self,
        worktree_path: Path,
        opportunity: dict[str, Any],
        spawned_agents: list[dict[str, Any]],
        profile: dict[str, Any],
        *,
        cycle_id: str = "",
        cancel_event: threading.Event | None = None,
        pre_critique: dict[str, Any] | None = None,
        revision_feedback: dict[str, Any] | None = None,
        revision_round: int = 1,
    ) -> dict[str, Any]:
        """Execute specialist optimization inside isolated worktree via verified Model Gateway."""
        specialist = next((a for a in spawned_agents if a["department"] == "engineering"), spawned_agents[0])
        gw_id = specialist.get("model_gateway") or ""
        if not gw_id or gw_id == "deterministic_local":
            return {
                "ok": False,
                "tokens_used": 0,
                "summary": "No verified LLM Model Gateway enabled for autonomous code mutation (use Settings -> Verify Adapter or supply deterministic executor).",
            }

        eff_targets, _ = _resolve_approved_scope_paths(
            opportunity.get("target_paths"),
            (pre_critique or {}).get("narrowed_target_paths"),
        )
        narrowed_paths = eff_targets if (pre_critique or {}).get("narrowed_target_paths") else []
        eff_targets = eff_targets or None

        # Compile strictly budgeted context via ContextCompiler (Trục 3: Energy efficiency!)
        exec_opp_query = " ".join(
            str(x)
            for x in (
                opportunity.get("title") or "",
                opportunity.get("rationale") or "",
                opportunity.get("category") or "",
                opportunity.get("description") or "",
            )
            if x
        )[:600]
        compiled = self.compiler.compile_context(
            project_dir=worktree_path,
            project_slug=opportunity["project_slug"],
            execution_profile="fix",
            token_budget=5500,
            pinned_files=eff_targets,
            resource_query=exec_opp_query,
            resource_surface="director",
        )
        focus = proposals.focused_context(worktree_path, dict(opportunity, target_paths=eff_targets), 6000, pre_critique)
        context_pack = (focus + (compiled.get("prompt_context") or compiled.get("rendered_prompt") or ""))[:9000]
        critique_section = ""
        if isinstance(pre_critique, dict) and pre_critique:
            c_model = str(pre_critique.get("model") or MAJOR_CRITIC_DEFAULT_MODEL)
            c_analysis = str(pre_critique.get("analysis") or "").strip()[:800]
            c_counters = pre_critique.get("counterarguments") or []
            c_guards = pre_critique.get("guardrails") or []
            c_plan = pre_critique.get("recommended_plan") or []
            critique_section = (
                f"\nMANDATORY PRE-EXECUTION ADVERSARIAL CRITIQUE ({c_model}):\n"
                f"- Decision: {pre_critique.get('decision', 'proceed')} (risk={pre_critique.get('risk_level', 'medium')})\n"
                f"- Analysis: {c_analysis}\n"
                f"- Counter-arguments to address: {json.dumps(c_counters[:6], ensure_ascii=False)}\n"
                f"- Mandatory Guardrails: {json.dumps(c_guards[:8], ensure_ascii=False)}\n"
                f"- Recommended Surgical Plan: {json.dumps(c_plan[:8], ensure_ascii=False)}\n"
                + (f"- Narrowed Target Paths: {json.dumps(narrowed_paths[:8], ensure_ascii=False)}\n" if narrowed_paths else "")
                + "You MUST satisfy every guardrail above; the same critic model will audit your diff.\n"
            )

        factory_goal_section = ""
        if opportunity["project_slug"] == "factory":
            try:
                mg = self._ensure_director_row().get("mission_goal") or DEFAULT_FACTORY_MISSION_GOAL
            except Exception:
                mg = DEFAULT_FACTORY_MISSION_GOAL
            factory_goal_section = f"24/7 Factory-First Strategic Goal: {mg}\n"
        revision_section = ""
        pinned_list_from_fb = (
            revision_feedback.get("pinned_required_fixes")
            if isinstance(revision_feedback, dict)
            else None
        ) or []
        if isinstance(revision_feedback, dict) and revision_feedback:
            fb_kind = str(revision_feedback.get("kind") or "council_critique")
            fb_round = int(revision_feedback.get("round") or max(1, revision_round - 1))
            pinned_keep_block = ""
            if fb_kind in ("scope_violation", "verification_failed"):
                pinned_keep_block, _ = _format_pinned_fixes_checklist(
                    pinned_list_from_fb,
                    header="- Still-Pinned Council Required Fixes (DO NOT REGRESS OR DROP THESE):",
                    include_fixed=False,
                )
            if fb_kind == "scope_violation":
                fb_reasons = revision_feedback.get("reasons") or []
                oos_list = revision_feedback.get("out_of_scope_paths") or []
                approved_list = revision_feedback.get("approved_scope_paths") or eff_targets or []
                revision_section = (
                    f"\n=== MANDATORY REVISION ROUND #{revision_round} (FIX OUT-OF-SCOPE FILE VIOLATION FROM ROUND #{fb_round}) ===\n"
                    f"Unauthorized edits outside your approved file scope were REVERTED: {json.dumps(oos_list[:8], ensure_ascii=False)}\n"
                    f"- Failure reasons: {json.dumps(fb_reasons, ensure_ascii=False)}\n"
                    f"- STRICT APPROVED SCOPE: {json.dumps(approved_list[:12], ensure_ascii=False)} (plus brand-new standalone regression test files if needed).\n"
                    + pinned_keep_block
                    + "Do NOT touch any file outside the approved scope.\n"
                )
            elif fb_kind == "verification_failed":
                fb_reasons = revision_feedback.get("reasons") or []
                fb_tail = str(revision_feedback.get("test_tail") or "").strip()[:2200]
                revision_section = (
                    f"\n=== MANDATORY REVISION ROUND #{revision_round} (FIX VERIFICATION FAILURE FROM ROUND #{fb_round}) ===\n"
                    "Your previous edits are STILL in this worktree. DO NOT revert good work; inspect the exact failure below and fix ONLY what broke:\n"
                    f"- Failure reasons: {json.dumps(fb_reasons, ensure_ascii=False)}\n"
                    + (f"- Test/Verification Output Tail:\n{fb_tail}\n" if fb_tail else "")
                    + pinned_keep_block
                    + "Run the relevant test command to verify 0 failures before finishing.\n"
                )
            else:
                critics = revision_feedback.get("critics") or []
                req_fixes = revision_feedback.get("required_fixes") or []
                effective_builder_pinned: list[dict[str, Any]] = list(pinned_list_from_fb) if pinned_list_from_fb else []
                if not effective_builder_pinned and req_fixes:
                    effective_builder_pinned = _canonicalize_fallback_required_fixes(
                        req_fixes,
                        round_added=fb_round,
                    )
                pinned_lines, builder_ck_meta = _format_pinned_fixes_checklist(
                    effective_builder_pinned,
                    header="- Pinned Scope-Locked Required Fixes (MUST CLOSE EVERY OPEN ITEM):",
                    include_fixed=True,
                    max_chars=_PROMPT_PINNED_CHECKLIST_MAX_CHARS,
                )
                if pinned_lines:
                    rat_cap = (
                        180
                        if builder_ck_meta.get("chars_used", 0) > int(_PROMPT_PINNED_CHECKLIST_MAX_CHARS * 0.6)
                        else _PROMPT_BUILDER_RATIONALE_WITH_PINNED_MAX_CHARS
                    )
                else:
                    rat_cap = 900
                critic_lines = "\n".join(
                    f"  * {c.get('model') or c.get('role_key')} ({c.get('vote')}): {str(c.get('rationale') or '')[:rat_cap]}"
                    for c in critics[:4]
                )
                revision_section = (
                    f"\n=== MANDATORY ADVERSARIAL REVISION ROUND #{revision_round} (RESPOND TO CRITIC FROM ROUND #{fb_round}) ===\n"
                    "Your previous edits are STILL in this worktree. The adversarial reviewer examined your diff and requested concrete fixes before approval:\n"
                    + (f"{critic_lines}\n" if critic_lines else "")
                    + pinned_lines
                    + "Keep what the reviewer approved, fix EVERY specific issue/line cited above, and verify tests pass (0 failures) without touching immutable test files.\n"
                )

        resumed_section = ""
        resumed_ckpt = opportunity.get("resumed_checkpoint") if isinstance(opportunity, dict) else None
        if revision_round == 1 and isinstance(resumed_ckpt, dict) and resumed_ckpt.get("applied"):
            ck_meta = resumed_ckpt.get("checkpoint") if isinstance(resumed_ckpt.get("checkpoint"), dict) else {}
            ck_files = ck_meta.get("changed_files") or []
            resumed_pinned = _restore_pinned_fixes_from_checkpoint(ck_meta)
            if not resumed_pinned and isinstance(opportunity.get("pinned_required_fixes"), list):
                resumed_pinned = list(opportunity["pinned_required_fixes"])
            resumed_checklist, _ = _format_pinned_fixes_checklist(
                resumed_pinned,
                header="- Pinned Required Fixes to Close from Prior Checkpoint (MUST CLOSE EVERY OPEN ITEM):",
                include_fixed=True,
                max_chars=_PROMPT_PINNED_CHECKLIST_MAX_CHARS,
            )
            resumed_section = (
                f"\n=== RESUMED FROM PREVIOUS CHECKPOINT (cycle {ck_meta.get('cycle_id', '')}, mode={resumed_ckpt.get('mode', 'clean')}) ===\n"
                f"Your prior partial implementation has ALREADY been cleanly re-applied in this worktree across {len(ck_files)} file(s): "
                f"{json.dumps(ck_files[:10], ensure_ascii=False)}.\n"
                + f"Prior patch size: {ck_meta.get('lines_changed_count', 'unknown')} added + deleted lines.\n"
                + resumed_checklist
                + "DO NOT rewrite from scratch — inspect the existing edits in the worktree and finish ONLY the remaining fixes & verification.\n"
            )

        prior_postmortem = self._get_last_cycle_postmortem(opportunity) if revision_round == 1 else ""
        sibling_locked = self._sibling_locked_paths(opportunity["project_slug"], exclude_cycle_id=cycle_id)
        sibling_lane_rule = (
            f"4. PARALLEL FILE-OWNERSHIP ISOLATION: NEVER modify these files currently locked by sibling parallel workers: {json.dumps(sibling_locked[:20])}. Stay strictly within your Target Paths.\n"
            if sibling_locked
            else ""
        )
        verify_cmd_hint = str(profile.get("verify_command") or "").strip()
        verify_cmd_line = f"Verification Command: {verify_cmd_hint}\n" if verify_cmd_hint else ""
        probe_rule = (
            "Include exactly one new standalone scripts/test_*.py unittest (max 64 KiB, offline, 60s). "
            "It must run unchanged on both trees, fail an assertion on base, and pass on candidate. "
            "Avoid import errors, skips, live browsers and external services. Use deterministic inputs.\n"
            if proposals.workflow_suggestion(opportunity) else ""
        )
        prompt = (
            f"You are the {specialist['display_name']} for SoftwareFactory Zero-Human Kaizen.\n"
            f"{factory_goal_section}"
            f"Target Axis: {opportunity['axis'].upper()} ({opportunity['playbook_key']}) · Category: {opportunity.get('category', '')}\n"
            f"Task: {opportunity['title']}\n"
            f"Description: {opportunity.get('description', '')}\n"
            f"Target Paths: {json.dumps(eff_targets or [])}\n"
            f"{verify_cmd_line}"
            f"Evidence: {json.dumps(opportunity.get('evidence') or {}, ensure_ascii=False)[:1800]}\n"
            f"{prior_postmortem}"
            f"{resumed_section}"
            f"{critique_section}"
            f"{proposals.acceptance_prompt(pre_critique)}"
            f"{probe_rule}"
            "Run temporary probes inline in this WD_BLACK worktree. Do not write benchmark scripts, "
            "artifacts or caches to your home or agent scratch folder. "
            "Before a local performance optimization, measure the target's share of end-to-end cost. "
            "If even eliminating that cost cannot meet the agreed target, stop early and report the bound. "
            "When leaving no edits, start your report with NO_CHANGE: below_threshold for insufficient "
            "measured gain, or NO_CHANGE: present_on_base for an existing solution. Cite observations. "
            "Keep the new test focused and concise. Reproduce the original defect and assert the corrected "
            "behavior. For performance work, compare identical inputs and verify output parity. "
            "For measured acceptance criteria, print one KAIZEN_METRICS line followed by a flat JSON object "
            "on the same line in a new standalone unittest. Report measured numbers or booleans only "
            "(up to 40 short metric keys, e.g. typical.p95_ms, typical.equal). Never hard-code results.\n"
            f"{revision_section}\n"
            "STRICT INVARIANTS (HARD REJECT IF VIOLATED):\n"
            "1. NEVER modify, delete, rename, or weaken any EXISTING test file, verification file, standards/**, or package.json test/typecheck/lint script (adding a brand-new standalone regression test file is permitted when needed).\n"
            "2. Keep 100% of external functionality, API contracts, and UI/UX behavior intact.\n"
            "3. STRICT FILE SCOPE LOCK: Modify ONLY files within your declared Target Paths above (plus brand-new standalone regression test files). Unauthorized edits outside Target Paths are automatically blocked/reverted.\n"
            f"4. Limit the entire patch to {MAX_ARCHITECTURE_DIFF_LINES} added + deleted lines, including new tests. "
            "Keep all coverage and scope constraints intact.\n"
            f"{sibling_lane_rule}\n"
            f"Context Pack:\n{context_pack}"
        )

        # Invoke via cli_adapters.execute_prompt (shared Model Gateway engine)
        try:
            slot_ok, _ = self._wait_for_governor_slot(kind="worker", owner_id=cycle_id, cancel_event=cancel_event)
            if not slot_ok:
                return {
                    "ok": False,
                    "concurrency_deferred": True,
                    "tokens_used": 0,
                    "summary": f"Concurrency deferred ({gw_id}): gateway/governor slots busy — waiting for free slot",
                    "adapter_id": gw_id,
                }
            import cli_adapters  # noqa: E402

            exec_payload: dict[str, Any] = {
                "adapter_id": gw_id,
                "model": str(specialist.get("model_name") or ""),
                "prompt": prompt,
                "cwd": str(worktree_path),
                "readonly": False,
                "execution_mode": "turbo",
                "timeout_seconds": 360,
                "max_wall_seconds": DEFAULT_BUILDER_MAX_WALL_SECONDS,
            }
            def _cur_cycle_base_tokens() -> int:
                with self._lock:
                    rec = self._live_cycles.get(cycle_id)
                    return int((rec or {}).get("tokens_used") or 0)

            res = cli_adapters.execute_prompt(
                exec_payload,
                cancel_event=cancel_event,
                on_progress=self._make_cli_progress_handler(
                    cycle_id,
                    phase_prefix=f"⚡ {specialist['display_name']}",
                    base_tokens_getter=_cur_cycle_base_tokens,
                ) if cycle_id else None,
                concurrency_governor=self.governor,
                slot_owner_id=cycle_id or None,
            )
            resource_feedback.observe(self.db, cycle_id, opportunity["project_slug"], "director",
                                      resource_feedback.from_refs(compiled, context_pack), required=True,
                                      events=res.get("tool_events"), run_id=new_id("builder"), turn_ok=bool(res.get("ok")))
            ub = _extract_usage_breakdown(res)
            toks = ub["total_tokens"] or max(1000, len(prompt) // 4)
            if ub["total_tokens"] == 0:
                ub["total_tokens"] = toks
                ub["billable_tokens"] = toks
            return {
                "ok": bool(res.get("ok")),
                "timed_out": bool(res.get("timed_out")),
                "error": str(res.get("error") or "")[:300],
                "tokens_used": toks,
                "usage_breakdown": ub,
                "model": str(res.get("model") or specialist.get("model_name") or ""),
                "summary": str(res.get("reply") or res.get("output") or res.get("error") or "")[:600],
                "adapter_id": gw_id,
            }
        except ConcurrencyLimitError as exc:
            return {
                "ok": False,
                "concurrency_deferred": True,
                "tokens_used": 0,
                "summary": f"Concurrency deferred ({gw_id}): {str(exc)[:300]}",
                "adapter_id": gw_id,
            }
        except Exception as exc:
            return {
                "ok": False,
                "tokens_used": 0,
                "summary": f"Gateway execution error ({gw_id}): {str(exc)[:300]}",
                "adapter_id": gw_id,
            }

    def _invoke_external_critic_cli(
        self,
        *,
        critic_agent: dict[str, Any],
        worktree_path: Path,
        opportunity: dict[str, Any],
        pareto_verdict: dict[str, Any],
        diff_manifest: dict[str, Any],
        cycle_id: str = "",
        cancel_event: threading.Event | None = None,
        pre_critique: dict[str, Any] | None = None,
        decision_impact: dict[str, Any] | None = None,
        revision_round: int = 1,
        debate_history: list[dict[str, Any]] | None = None,
        verification_receipt: dict[str, Any] | None = None,
        pinned_required_fixes: list[dict[str, Any]] | None = None,
        incremental_diff: str = "",
        contradiction_reasons: list[str] | None = None,
        contradiction_retry: bool = False,
    ) -> dict[str, Any]:
        """Invoke a plugged-in external CLI (`codex_local` / `gpt-6.3-astra`, `claude_local`, `deepseek_api`, ...) strictly READ-ONLY."""
        gw_id = str(critic_agent.get("model_gateway") or "").strip()
        model_name = str(critic_agent.get("model_name") or "").strip()
        stateless_http = _is_http_api_gateway(gw_id)
        headless_agy = gw_id == "agy_local"
        diff_budget = DEFAULT_CRITIC_HTTP_DIFF_CHARS if (stateless_http or headless_agy) else DEFAULT_CRITIC_CLI_DIFF_CHARS
        has_pinned_scope = bool(pinned_required_fixes or (revision_round > 1 and debate_history))
        is_revision_pack = bool(has_pinned_scope or revision_round > 1)
        prior_reviews = [
            h for h in (debate_history or [])
            if h.get("phase") == "council_review" and int(h.get("round") or 0) < revision_round
        ] if has_pinned_scope else []
        last_rev = prior_reviews[-1] if prior_reviews else None
        effective_pinned: list[dict[str, Any]] = []
        if has_pinned_scope:
            if pinned_required_fixes:
                effective_pinned = list(pinned_required_fixes)
            elif last_rev:
                effective_pinned = _extract_fallback_pinned_fixes_from_debate(last_rev)
        open_priority_refs = [
            p for p in effective_pinned
            if isinstance(p, dict) and str(p.get("status") or "open").strip().lower() != "fixed"
        ]
        open_prior_findings: list[Any] = []
        if is_revision_pack:
            if open_priority_refs:
                open_prior_findings = [
                    item_p for item_p in open_priority_refs
                    if str(item_p.get("text") or "").strip() or str(item_p.get("evidence") or "").strip()
                ]
            elif last_rev:
                for v in (last_rev.get("votes") or []):
                    for fx in (v.get("required_fixes") or []):
                        s_fx = str(fx).strip()
                        if s_fx:
                            open_prior_findings.append(s_fx)
                    for vr in (v.get("verified_regressions") or []):
                        if isinstance(vr, dict):
                            open_prior_findings.append(vr)
            if contradiction_reasons:
                open_prior_findings.extend(str(r).strip() for r in contradiction_reasons if str(r).strip())
        compact_diff, diff_meta = _format_critic_diff_pack(
            diff_manifest,
            max_chars=diff_budget,
            priority_refs=open_priority_refs or None,
            prioritize_revision=is_revision_pack,
            prior_findings=open_prior_findings if is_revision_pack else None,
            coordinate_space="cumulative",
        )
        pre_block = _format_critic_guardrails(pre_critique, fallback_model=model_name)
        receipt_block = _format_verification_receipt(verification_receipt, pareto_verdict)
        changed_summary = [
            f"{f.get('path')} (+{int(f.get('lines_added') or 0)}/-{int(f.get('lines_deleted') or 0)})"
            for f in (diff_manifest.get("changed_files") or [])[:16]
            if isinstance(f, dict) and f.get("path")
        ]
        if diff_meta.get("truncated") or diff_meta.get("upstream_truncated"):
            upstream_suffix = "; upstream_diff_truncated=True" if diff_meta.get("upstream_truncated") else ""
            diff_coverage_note = (
                f"Diff Coverage: PARTIAL ({diff_meta['shown_chars']}/{diff_meta['total_chars']} chars across "
                f"{diff_meta['files_in_diff']} file(s); truncated={json.dumps(diff_meta.get('truncated_files') or [])}"
                f"{upstream_suffix})\n"
            )
        else:
            diff_coverage_note = (
                f"Diff Coverage: COMPLETE (100% — {diff_meta['shown_chars']} chars across "
                f"{diff_meta['files_in_diff']} file(s), zero truncation)\n"
            )
        if stateless_http:
            stateless_note = (
                "TRANSPORT NOTE (Stateless HTTP Review): You do not have local file-read tools in this transport. "
                "Judge correctness, safety, and zero-regression strictly from the Verification Receipt and Unified Diff supplied above; "
                "do NOT vote 'revise' solely because unchanged code elsewhere in the repository is outside the diff unless you find a concrete defect or contradiction in the changed lines.\n"
            )
        elif headless_agy:
            stateless_note = (
                _readonly_tool_instruction(gw_id) + "\n"
                "TRANSPORT NOTE (Headless Print-Mode Review): Evaluate directly from the Verification Receipt and Unified Diff supplied above without invoking unnecessary shell/filesystem tools, and return ONLY the JSON object.\n"
            )
        else:
            stateless_note = ""
        impact_block = ""
        if isinstance(decision_impact, dict) and decision_impact.get("is_major"):
            impact_block = (
                f"Decision Tier: MAJOR OPTIMIZATION ({', '.join(decision_impact.get('reasons') or [])})\n"
            )
        prior_debate_block = ""
        critic_ck_meta: dict[str, Any] = {}
        unverified_pinned_ids: list[str] = []
        if has_pinned_scope:
            fixes_block, critic_ck_meta = _format_pinned_fixes_checklist(
                effective_pinned,
                header="PINNED REQUIRED FIXES CHECKLIST (LOCKED — CHECK ALL OPEN ITEMS FIRST):",
                include_fixed=True,
                max_chars=_PROMPT_PINNED_CHECKLIST_MAX_CHARS,
            )
            unverified_pinned_ids = list(
                dict.fromkeys(
                    list(critic_ck_meta.get("open_truncated_ids") or [])
                    + list(critic_ck_meta.get("open_omitted_ids") or [])
                )
            )
            if fixes_block:
                prior_rat_cap = (
                    140
                    if critic_ck_meta.get("chars_used", 0) > int(_PROMPT_PINNED_CHECKLIST_MAX_CHARS * 0.6)
                    else _PROMPT_CRITIC_RATIONALE_WITH_PINNED_MAX_CHARS
                )
            else:
                prior_rat_cap = 500
            prior_notes = [
                f"{v.get('model_name') or v.get('role_key')} ({v.get('vote')}): {str(v.get('rationale') or '')[:prior_rat_cap]}"
                for v in ((last_rev or {}).get("votes") or [])
                if not v.get("deduped_duplicate_model") and (v.get("external_cli_reviewed") or v.get("vote") != "approve")
            ]
            inc_diff_block = ""
            inc_raw = incremental_diff.strip() if incremental_diff else ""
            if inc_raw:
                inc_budget = min(10000, diff_budget // 2)
                if len(inc_raw) <= inc_budget:
                    inc_trimmed = inc_raw
                else:
                    inc_trimmed, _ = _format_critic_diff_pack(
                        {"unified_diff": inc_raw},
                        max_chars=inc_budget,
                        prioritize_revision=True,
                        prior_findings=open_prior_findings,
                        coordinate_space="incremental",
                    )
                inc_diff_block = (
                    f"INCREMENTAL DIFF SINCE PRIOR ROUND (#{revision_round - 1} -> #{revision_round}):\n"
                    f"{inc_trimmed}\n"
                )
            if prior_notes or fixes_block:
                prior_debate_block = (
                    f"ADVERSARIAL REVISION ROUND #{revision_round} RE-VERIFICATION (SCOPE-LOCKED):\n"
                    + (
                        f"Prior Round #{last_rev.get('round')} Critique:\n"
                        + "\n".join(f"  - {n}" for n in prior_notes[:4])
                        + "\n"
                        if prior_notes and last_rev
                        else ""
                    )
                    + fixes_block
                    + inc_diff_block
                    + "ANTI-MOVING-GOALPOST POLICY (MANDATORY):\n"
                    "1. Focus STRICTLY on verifying every PINNED required fix above (`pinned_fixes_status`: fixed/unfixed).\n"
                    "2. ONLY add a new blocking item in `verified_regressions` if you have concrete evidence in the diff/receipt of a NEW P0/P1 regression introduced by the revision.\n"
                    "3. NEVER expand scope with secondary P2/P3 improvements; place any follow-up ideas in `deferred_improvements` (or `next_optimization_suggestions`) and vote 'approve' once all pinned blockers are fixed and Verification Receipt tests pass.\n"
                )
        pareto_mode = str(pareto_verdict.get("opportunity_mode") or ("reliability_upgrade" if is_factory_self_opt_opportunity(opportunity) else "metric_3d"))
        pareto_note = (
            f"Gate Mode: {pareto_mode} (accepted={bool(pareto_verdict.get('accepted'))})\n"
            f"Measured 3D Pareto Gains: {json.dumps(pareto_verdict.get('axis_gains_pct') or {})}\n"
            + (
                "IMPORTANT (reliability_upgrade mode): This task is a Factory core correctness/reliability hardening fix (NOT a LOC-deletion refactor). "
                "Modest LOC/context additions within tolerance and `test_ms` fluctuations from parallel CPU load are EXPECTED and already accepted by the Pareto gate. "
                "Evaluate strictly on production correctness, edge cases, safety, and zero regressions — do NOT reject or revise solely for slight negative space/energy/time percentages.\n"
                if pareto_mode == "reliability_upgrade"
                else ""
            )
        )
        is_curr_meta = _is_meta_kaizen_item(
            str(opportunity.get("title") or ""),
            str(opportunity.get("category") or ""),
        )
        meta_kaizen_hint = (
            "META-KAIZEN DIRECTIVE: Only if the Kaizen engine itself caused a clear P0/P1 bottleneck in this cycle, "
            "you may include AT MOST 1 concrete `[Meta-Kaizen]` item in `next_optimization_suggestions` with exact existing `target_paths`.\n"
            if opportunity.get("project_slug") == "factory" and not is_curr_meta
            else ""
        )
        round2_schema_extra = (
            ', "pinned_fixes_status": [{"id": "F1", "status": "fixed"|"unfixed", "note": "brief evidence"}], '
            '"verified_regressions": [{"severity": "P0"|"P1", "evidence": "exact file:line or failing test", "fix": "concrete fix"}], '
            '"deferred_improvements": ["non-blocking P2/P3 idea for later"]'
            if has_pinned_scope
            else ""
        )
        contradiction_block = ""
        if contradiction_retry or contradiction_reasons:
            c_lines = "\n".join(f"  - {str(r)[:240]}" for r in (contradiction_reasons or [])[:6])
            contradiction_block = (
                "MANDATORY CONTRADICTION RE-EVALUATION (YOUR PREVIOUS VOTE WAS INCONSISTENT):\n"
                f"{c_lines}\n"
                "Rules for this re-evaluation:\n"
                "- You MUST NOT return vote='approve' if ANY P0/P1 regression, required_fixes item, or unfixed/unverified pinned fix (F1..Fn) remains.\n"
                "- For every pinned fix F1..Fn listed above, you MUST return an explicit entry in `pinned_fixes_status` with status 'fixed' or 'unfixed'.\n"
                "- If any blocker or unfixed pinned item remains, return vote='revise' with clear `required_fixes`.\n\n"
            )
        prompt = (
            "STRICT READ-ONLY ADVERSARIAL CODE REVIEW (DO NOT edit any files).\n"
            f"Role: {critic_agent['display_name']} ({critic_agent['role_key']})\n"
            f"Model: {model_name or gw_id}\n"
            f"Charter: {critic_agent['system_charter']}\n"
            f"Project: {opportunity['project_slug']} · Axis: {opportunity['axis'].upper()} · Review Round: #{revision_round}\n"
            f"{impact_block}"
            f"Goal: {opportunity['title']}\n"
            f"{contradiction_block}"
            f"{pre_block}"
            f"{proposals.acceptance_prompt(pre_critique)}"
            f"{prior_debate_block}"
            f"{pareto_note}"
            f"{receipt_block}"
            f"Files changed ({diff_manifest.get('files_changed_count', 0)}): "
            f"{json.dumps(changed_summary or [f.get('path') for f in (diff_manifest.get('changed_files') or [])[:16]], ensure_ascii=False)}\n"
            f"{diff_coverage_note}"
            "NOTE: Kaizen Immutable Harness Policy FORBIDS the Builder from modifying existing test files; do NOT reject solely for not editing locked test files if production logic is sound and existing tests pass.\n"
            f"{stateless_note}"
            f"{meta_kaizen_hint}\n"
            "Suggest only observed, unresolved problems on existing production files. Return [] if no such evidence.\n"
            f"Unified Diff:\n{compact_diff}\n\n"
            "SEVERITY & VOTING DISCIPLINE:\n"
            "- Reserve vote='revise' or 'reject' STRICTLY for concrete P0/P1 production blockers (real functional bugs, data corruption/loss, security leaks on realistic inputs, real race conditions, or broken contracts).\n"
            "- Do NOT vote 'revise' for speculative P2/P3 corner cases, stylistic nitpicks, or nice-to-have hardening outside the stated scope — approve the verified fix and record P2/P3 ideas in `next_optimization_suggestions`.\n"
            "Return ONLY a single JSON object:\n"
            '{"vote": "approve"|"revise"|"reject", "confidence": 0.9, "rationale": "detailed technical reason", '
            '"required_fixes": ["file.py:line concrete fix required if vote is revise/reject"], '
            '"next_optimization_suggestions": [{"axis": "space"|"time"|"energy", "title": "concrete next win", '
            '"target_paths": ["src/..."], ' + proposals.EVIDENCE_FIELDS + ', "expected_gain_pct": 10}]'
            + (', "acceptance_passed": true|false, "acceptance_evidence": "specific test or measurement and actual result"'
               if proposals.factory_suggestion(opportunity) else "")
            + f"{round2_schema_extra}}}"
        )
        try:
            slot_ok, _ = self._wait_for_governor_slot(
                kind="worker",
                owner_id=f"{cycle_id}:critic:{critic_agent['role_key']}" if cycle_id else "",
                cancel_event=cancel_event,
            )
            if not slot_ok:
                return {
                    "ok": False,
                    "concurrency_deferred": True,
                    "parsed": {},
                    "tokens_used": 0,
                    "model": model_name,
                    "gateway": gw_id,
                    "error": "Gateway/ResourceGovernor slots busy — deferred before calling critic AI",
                }
            import cli_adapters  # noqa: E402

            def _cur_council_base_tokens() -> int:
                with self._lock:
                    rec = self._live_cycles.get(cycle_id)
                    return int((rec or {}).get("tokens_used") or 0)

            res = cli_adapters.execute_prompt(
                {
                    "adapter_id": gw_id,
                    "model": model_name,
                    "prompt": prompt,
                    "cwd": str(worktree_path),
                    "readonly": True,
                    "execution_mode": "review",
                    "timeout_seconds": 3600,
                    "max_wall_seconds": 0,
                },
                cancel_event=cancel_event,
                on_progress=self._make_cli_progress_handler(
                    cycle_id,
                    phase_prefix=f"⚖️ {model_name or gw_id}",
                    base_tokens_getter=_cur_council_base_tokens,
                ) if cycle_id else None,
                concurrency_governor=self.governor,
                slot_owner_id=f"{cycle_id}:critic:{critic_agent['role_key']}" if cycle_id else None,
            )
            ub = _extract_usage_breakdown(res)
            toks = ub["total_tokens"]
            resolved_model = str(res.get("model") or model_name or "").strip()
            reply = str(res.get("reply") or res.get("output") or "").strip()
            parsed = _extract_json_block(reply)
            ok = bool(res.get("ok")) and bool(parsed)
            err_detail = str(res.get("error") or res.get("stderr") or "").strip()
            return {
                "ok": ok,
                "parsed": parsed,
                "tokens_used": toks,
                "usage_breakdown": ub,
                "model": resolved_model,
                "gateway": gw_id,
                "raw": reply[:400],
                "error": "" if ok else (err_detail or "no valid JSON")[:240],
                "unverified_pinned_ids": unverified_pinned_ids,
                "checklist_meta": critic_ck_meta,
            }
        except ConcurrencyLimitError as exc:
            return {
                "ok": False,
                "concurrency_deferred": True,
                "parsed": {},
                "tokens_used": 0,
                "model": model_name,
                "gateway": gw_id,
                "error": str(exc)[:240],
            }
        except Exception as exc:
            return {"ok": False, "parsed": {}, "tokens_used": 0, "model": model_name, "gateway": gw_id, "error": str(exc)[:240]}

    def _load_existing_proposal_pool(self, project_slug: str, *, rejected_lookback_days: int = 14) -> list[dict[str, Any]]:
        """Load active + recently rejected proposals across ALL categories for cross-category root-cause dedup."""
        cutoff = (datetime.now(timezone.utc) - timedelta(days=max(1, int(rejected_lookback_days)))).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        pool: list[dict[str, Any]] = []
        try:
            with self.db.connection() as conn:
                rows = conn.execute(
                    """
                    SELECT id, category, title, description, target_paths_json, root_cause_key, status, evidence_json, fingerprint
                      FROM kaizen_opportunities
                     WHERE project_slug = ?
                       AND (
                           status IN ('open', 'running', 'cooldown', 'merged')
                           OR (status IN ('discarded', 'superseded') AND updated_at >= ?)
                       )
                    """,
                    (project_slug, cutoff),
                ).fetchall()
            for r in rows:
                tpaths = _safe_json_loads(r["target_paths_json"], [])
                title = str(r["title"] or "")
                desc = str(r["description"] or "")
                rc = str(r["root_cause_key"] or "").strip() or _extract_root_cause_key(title, desc, tpaths, str(r["category"] or ""))
                pool.append({
                    "id": str(r["id"] or ""),
                    "category": str(r["category"] or ""),
                    "title": title,
                    "description": desc,
                    "target_paths": tpaths,
                    "root_cause_key": rc,
                    "fingerprint": r["fingerprint"],
                    "status": str(r["status"] or ""),
                    "evidence": _safe_json_loads(r["evidence_json"], {}),
                })
        except Exception:
            pool = []
        return pool

    def _consolidate_evidence_into_existing_proposal(
        self,
        opp_id: str,
        *,
        source_gateway: str,
        suggestion: dict[str, Any],
    ) -> None:
        """Merge supporting evidence from a duplicate/grouped suggestion into an existing open proposal."""
        if not opp_id:
            return
        try:
            now = utc_now_iso()
            with self.db.transaction() as conn:
                row = conn.execute(
                    "SELECT project_slug, category, axis, target_paths_json, evidence_json, status "
                    "FROM kaizen_opportunities WHERE id = ?",
                    (opp_id,),
                ).fetchone()
                if not row or str(row["status"] or "") not in ("open", "cooldown"):
                    return
                ev = _safe_json_loads(row["evidence_json"], {})
                if not isinstance(ev, dict):
                    ev = {}
                if row["project_slug"] == "factory":
                    # A coarse cluster match can suppress duplicates, but cannot prove the same defect.
                    # Only refresh a matching open legacy item using already validated intake data.
                    raw = ev.get("raw_suggestion")
                    if (row["status"] != "open" or row["category"] != "critic_suggestion"
                            or not isinstance(raw, dict)
                            or row["axis"] != str(suggestion.get("axis") or "").strip().lower()
                            or str(raw.get("title") or "").strip().casefold() != suggestion["title"].strip().casefold()
                            or set(_safe_json_loads(row["target_paths_json"], [])) != set(suggestion["target_paths"])
                            or any(raw.get(k) and raw[k] != suggestion[k] for k in ("source_path", "symbol"))):
                        return
                    if not raw.get("acceptance_check"):
                        ev["raw_suggestion"] = {**raw, **suggestion}
                ev["supporting_critiques"] = int(ev.get("supporting_critiques") or 1) + 1
                notes = list(ev.get("consolidated_titles") or [])
                cand_t = str(suggestion.get("title") or "").strip()[:140]
                if cand_t and cand_t not in notes:
                    notes.append(cand_t)
                ev["consolidated_titles"] = notes[-5:]
                ev["last_supporting_gateway"] = source_gateway
                conn.execute(
                    "UPDATE kaizen_opportunities SET evidence_json = ?, updated_at = ? WHERE id = ?",
                    (json.dumps(ev, ensure_ascii=False, default=str), now, opp_id),
                )
        except Exception:
            pass

    def _ingest_critic_suggestions(
        self,
        *,
        project_slug: str,
        source_gateway: str,
        suggestions: list[dict[str, Any]],
        axes_weights: dict[str, float] | None = None,
        max_suggestions: int | None = None,
        source_is_meta_kaizen: bool = False,
        max_meta_kaizen: int | None = None,
    ) -> int:
        """Feed actionable optimization critiques into the queue with root-cause consolidation, dedup & hard caps."""
        playbook_by_axis = {
            "space": "subtractive-code-surgeon",
            "time": "turbo-speed-optimizer",
            "energy": "energy-architecture-hardener",
        }
        w = {"space": 1.0, "time": 1.0, "energy": 1.0, **(axes_weights or {})}
        try:
            proj_dir: Path | None = self._resolve_project_dir(project_slug)
        except Exception:
            proj_dir = None

        eff_max_new = max(0, int(max_suggestions if max_suggestions is not None else 3))
        eff_max_meta = (
            0
            if source_is_meta_kaizen
            else max(0, int(max_meta_kaizen if max_meta_kaizen is not None else 1))
        )
        if eff_max_new == 0 or not suggestions:
            return 0

        with self._suggestion_ingest_lock:
            existing_pool = self._load_existing_proposal_pool(project_slug)
            open_critic_rows = [
                ex for ex in existing_pool
                if ex["category"] == "critic_suggestion" and ex["status"] in ("open", "running", "cooldown")
            ]
            open_critic_count = len(open_critic_rows)
            open_per_file: dict[str, int] = {}
            for ex in open_critic_rows:
                for p in _norm_rel_paths(ex.get("target_paths") or []):
                    open_per_file[p] = open_per_file.get(p, 0) + 1

            to_upsert: list[dict[str, Any]] = []
            meta_added = 0
            for s in (suggestions or []):
                if len(to_upsert) >= eff_max_new:
                    break
                if not isinstance(s, dict):
                    continue
                ax = str(s.get("axis") or "").strip().lower()
                if not isinstance(s.get("title"), str):
                    continue
                title = s["title"].strip()[:360]
                if ax not in playbook_by_axis or len(title) < 8:
                    continue
                desc = str(s.get("rationale") or s.get("description") or f"Suggested by independent critic {source_gateway}")[:300]
                is_meta = _is_meta_kaizen_item(title, "critic_suggestion")
                if is_meta and meta_added >= eff_max_meta:
                    continue
                supplied = s.get("target_paths")
                if not isinstance(supplied, list) or not all(isinstance(p, str) for p in supplied):
                    continue
                if any("\x00" in path for path in supplied):
                    continue
                raw_tpaths = [p.strip() for p in supplied if p.strip()][:8]
                # Require concrete valid target paths so critic suggestions never create full-repo serial locks
                if not raw_tpaths:
                    continue
                tpaths, all_dropped = _filter_valid_suggestion_paths(raw_tpaths, proj_dir)
                if all_dropped or not tpaths:
                    continue
                if project_slug == "factory" and (
                    len(tpaths) != len(supplied) or proposals.evidence_error(s, tpaths, proj_dir)
                ):
                    continue
                try:
                    gain = float(s.get("expected_gain_pct", 10.0))
                except (TypeError, ValueError, OverflowError):
                    continue
                if isinstance(s.get("expected_gain_pct"), bool) or not math.isfinite(gain) or gain <= 0:
                    continue
                gain = max(3.0, min(40.0, gain))
                cand_rc = _extract_root_cause_key(title, desc, tpaths, "critic_suggestion")

                matched_existing = next(
                    (
                        ex for ex in existing_pool
                        if _is_semantic_duplicate_suggestion(
                            title,
                            tpaths,
                            ex["title"],
                            ex["target_paths"],
                            cand_desc=desc,
                            existing_desc=ex["description"],
                            cand_root_cause=cand_rc,
                            existing_root_cause=ex["root_cause_key"],
                        )
                    ),
                    None,
                )
                if matched_existing is not None:
                    if matched_existing.get("status") in ("open", "cooldown") and matched_existing.get("id"):
                        self._consolidate_evidence_into_existing_proposal(
                            matched_existing["id"],
                            source_gateway=source_gateway,
                            suggestion=s,
                        )
                    continue

                # Sharing a file alone is not evidence for another proposal.
                saturated_file = next(
                    (p for p in tpaths if open_per_file.get(p, 0) >= MAX_OPEN_SUGGESTIONS_PER_FILE),
                    "",
                )
                if open_critic_count >= MAX_OPEN_CRITIC_SUGGESTIONS or saturated_file:
                    continue

                est = estimate_opportunity_tokens(
                    self.db,
                    project_slug=project_slug,
                    category="factory_kaizen_meta_upgrade" if is_meta else "critic_suggestion",
                    target_paths=tpaths,
                    title=title,
                )
                est_tok = est["estimated_tokens"]
                est_bill = est["estimated_billable_tokens"]
                roi = round((gain * max(0.1, float(w.get(ax, 1.0)))) / max(1.0, est_bill / 1000.0), 3)
                full_title = f"[{source_gateway} critique] {title}"
                to_upsert.append({
                    "project_slug": project_slug,
                    "axis": ax,
                    "playbook_key": playbook_by_axis[ax],
                    "category": "critic_suggestion",
                    "title": full_title,
                    "description": desc,
                    "target_paths": tpaths,
                    "evidence": {
                        "source_critic_gateway": source_gateway,
                        "raw_suggestion": s,
                        "supporting_critiques": 1,
                        "token_estimate_meta": {
                            "estimated_tokens": est_tok,
                            "estimated_billable_tokens": est_bill,
                            "source": est["source"],
                            "samples": est["samples"],
                        },
                    },
                    "expected_gain_pct": gain,
                    "estimated_tokens": est_tok,
                    "roi_score": roi,
                    "root_cause_key": cand_rc,
                    "fingerprint": _fingerprint(project_slug, ax, "critic_suggestion", cand_rc, title.lower(), *sorted(tpaths)),
                })
                open_critic_count += 1
                if is_meta:
                    meta_added += 1
                for p in tpaths:
                    open_per_file[p] = open_per_file.get(p, 0) + 1
                existing_pool.append({
                    "id": "",
                    "category": "critic_suggestion",
                    "title": full_title,
                    "description": desc,
                    "target_paths": tpaths,
                    "root_cause_key": cand_rc,
                    "status": "open",
                    "evidence": {},
                })
            if not to_upsert:
                return 0
            return len(self._upsert_opportunities(project_slug, to_upsert))

    def _default_council_vote(
        self,
        *,
        spawned_agents: list[dict[str, Any]],
        immutable_guard: dict[str, Any],
        pareto_verdict: dict[str, Any],
        diff_manifest: dict[str, Any],
        worktree_path: Path | None = None,
        opportunity: dict[str, Any] | None = None,
        profile: dict[str, Any] | None = None,
        cycle_id: str = "",
        cancel_event: threading.Event | None = None,
        critic_invoke_fn: Callable[..., dict[str, Any]] | None = None,
        pre_critique: dict[str, Any] | None = None,
        decision_impact: dict[str, Any] | None = None,
        revision_round: int = 1,
        debate_history: list[dict[str, Any]] | None = None,
        verification_receipt: dict[str, Any] | None = None,
        pinned_required_fixes: list[dict[str, Any]] | None = None,
        incremental_diff: str = "",
        defer_suggestion_ingestion: bool = False,
    ) -> dict[str, Any]:
        """Hybrid 0-Token Evidence + External-CLI Adversarial Critique Council (>80% quorum).

        Token-saving & major-decision governance rules:
          - External CLIs (`codex_local`/`gpt-6.3-astra`, `claude_local`, `deepseek_api`, ...) are ONLY called
            AFTER 0-token Immutable Harness + 3D Pareto Ratchet pass, with a compressed diff pack.
          - For MAJOR optimization decisions, the dedicated `astra_adversarial_analyst` (`gpt-6.3-astra`) is
            consulted FIRST with weight 2.0 (veto power) and fails closed if unavailable/failing.
          - Each real underlying model / model family casts AT MOST ONE vote per round — checked BOTH
            before invocation AND after failover/runtime model resolution!
          - Round 2+ enforces scope-locking against `pinned_required_fixes`, moving secondary P2/P3 ideas
            to `deferred_improvements` rather than expanding blocking scope.
        """
        acceptance_review = (pre_critique or {}) if proposals.factory_suggestion(opportunity) else None
        raw_voters = [a for a in spawned_agents if a.get("can_vote")]
        # Always prioritize mandatory major-decision critic (GPT-6.3-Astra) first
        voters = sorted(raw_voters, key=lambda a: 0 if a.get("mandatory_for_major") else 1)
        builder = next((a for a in spawned_agents if a.get("department") == "engineering"), None)
        builder_gw = str((builder or {}).get("model_gateway") or "")
        builder_model = str((builder or {}).get("model_name") or "")
        is_major = bool((decision_impact or {}).get("is_major"))

        votes: list[dict[str, Any]] = []
        imm_ok = bool(immutable_guard.get("ok"))
        pareto_ok = bool(pareto_verdict.get("accepted"))
        files_cnt = int(diff_manifest.get("files_changed_count") or 0)
        lines_cnt = int(diff_manifest.get("lines_changed_count") or 0)

        critic_tokens_used = 0
        critic_usage_breakdown = _extract_usage_breakdown({})
        ingested_suggestions = 0
        collected_suggestions: list[tuple[str, list[dict[str, Any]]]] = []
        deferred_improvements_all: list[str] = []
        external_critics_consulted: list[str] = []
        attempted_external_gateways: set[str] = set()
        consulted_canonical_models: set[str] = set()
        consulted_model_families: set[str] = set()
        models_consulted: list[str] = []
        concurrency_deferred_reason = ""
        pinned_ids = {
            str(p.get("id") or "").strip(): str(p.get("text") or "").strip()
            for p in (pinned_required_fixes or [])
            if isinstance(p, dict) and str(p.get("id") or "").strip()
        }
        open_pinned_ids = {
            str(p.get("id") or "").strip(): str(p.get("text") or "").strip()
            for p in (pinned_required_fixes or [])
            if isinstance(p, dict)
            and str(p.get("id") or "").strip()
            and str(p.get("status") or "open").strip().lower() != "fixed"
        }

        for v in voters:
            rk = v["role_key"]
            v_gw = str(v.get("model_gateway") or "")
            v_model = str(v.get("model_name") or "")
            v_canon_model = _canonical_critic_model_id(v_model)
            v_model_family = _critic_model_family(v_model)
            is_mandatory_major = bool(v.get("mandatory_for_major") and is_major)
            is_external_critic = bool(
                v_gw
                and v_gw != "deterministic_local"
                and v_gw != builder_gw
                and imm_ok
                and pareto_ok
                and worktree_path is not None
                and opportunity is not None
            )

            # Avoid invoking the same underlying model OR model family twice across gateways within one round.
            same_model_already_voted = bool(
                not is_mandatory_major
                and (
                    (v_canon_model and v_canon_model in consulted_canonical_models)
                    or (v_model_family and v_model_family in consulted_model_families)
                )
            )
            can_invoke_ext = (
                is_external_critic
                and v_gw not in attempted_external_gateways
                and not same_model_already_voted
                and (is_mandatory_major or len(external_critics_consulted) < 2)
            )
            c_res: dict[str, Any] = {}
            if can_invoke_ext:
                prior_gateways = frozenset(attempted_external_gateways)
                prior_models = frozenset(consulted_canonical_models)
                prior_families = frozenset(consulted_model_families)
                attempted_external_gateways.add(v_gw)
                invoker = critic_invoke_fn or self._invoke_external_critic_cli
                invoke_kwargs: dict[str, Any] = {
                    "worktree_path": worktree_path,
                    "opportunity": opportunity,
                    "pareto_verdict": pareto_verdict,
                    "diff_manifest": diff_manifest,
                    "cycle_id": cycle_id,
                    "cancel_event": cancel_event,
                    "pre_critique": pre_critique,
                    "decision_impact": decision_impact,
                    "revision_round": revision_round,
                    "debate_history": debate_history,
                    "verification_receipt": verification_receipt,
                    "pinned_required_fixes": pinned_required_fixes,
                    "incremental_diff": incremental_diff,
                }
                c_res = self._invoke_critic_with_quota_failover(
                    invoker=invoker,
                    critic_agent=v,
                    invoke_kwargs=invoke_kwargs,
                    builder_gw=builder_gw,
                    builder_model=builder_model,
                    exclude_gateways=None if is_mandatory_major else prior_gateways,
                    exclude_models=None if is_mandatory_major else prior_models,
                    exclude_model_families=None if is_mandatory_major else prior_families,
                )
                step_ub = _extract_usage_breakdown(c_res)
                _add_usage_breakdowns(critic_usage_breakdown, step_ub)
                critic_tokens_used += max(0, int(c_res.get("tokens_used") or step_ub["total_tokens"] or 0))
                for tried_gw in (c_res.get("attempted_gateways") or []):
                    if str(tried_gw or "").strip():
                        attempted_external_gateways.add(str(tried_gw).strip())
                actual_gw_res = str(c_res.get("gateway") or "").strip()
                if actual_gw_res and not c_res.get("skipped_duplicate_gateway"):
                    attempted_external_gateways.add(actual_gw_res)
                parsed = c_res["parsed"] if isinstance(c_res.get("parsed"), dict) else {}
                raw_vote = str(parsed.get("vote") or "").strip().lower()
                if c_res.get("ok") and raw_vote in ("approve", "revise", "reject", "abstain"):
                    actual_gw = str(c_res.get("gateway") or v_gw)
                    actual_model = str(c_res.get("model") or v_model)
                    actual_canon = _canonical_critic_model_id(actual_model)
                    actual_family = _critic_model_family(actual_model)
                    # POST-FAILOVER / POST-RESOLUTION DUPLICATE GUARD:
                    # Even if a runtime proxy or fallback resolved onto an already-consulted model/family,
                    # NEVER count a second weighted vote from the same real model or model family!
                    post_dup = bool(
                        not is_mandatory_major
                        and (
                            (actual_canon and actual_canon in consulted_canonical_models)
                            or (actual_family and actual_family in consulted_model_families)
                        )
                    )
                    if post_dup:
                        votes.append({
                            "role_key": rk,
                            "display_name": v["display_name"],
                            "model_gateway": actual_gw,
                            "model_name": actual_model,
                            "canonical_model": actual_canon,
                            "model_family": actual_family,
                            "weight": 0.0,
                            "voting_weight": 0.0,
                            "vote": "abstain",
                            "confidence": 0.0,
                            "rationale": f"Deduplicated post-failover vote: model/family `{actual_model}` already voted in this round.",
                            "required_fixes": [],
                            "external_cli_reviewed": True,
                            "deduped_duplicate_model": True,
                        })
                        continue

                    failover_from = str(c_res.get("failover_from") or "")
                    failover_reason = str(c_res.get("failover_reason") or "")
                    external_critics_consulted.append(actual_gw)
                    if actual_model:
                        models_consulted.append(actual_model)
                    if actual_canon:
                        consulted_canonical_models.add(actual_canon)
                    if actual_family:
                        consulted_model_families.add(actual_family)

                    # STRICT BLOCKER & CONTRADICTION VALIDATION (ALL ROUNDS):
                    #   - P0/P1 regressions are NEVER dropped or moved into deferred_improvements regardless of text length.
                    #   - Round 2+ requires explicit `status == 'fixed'` for EVERY pinned fix F1..Fn before approving.
                    #   - Any open pinned ID whose checklist criteria were truncated/omitted stays unverified (`unfixed`).
                    #   - Contradictory `approve` votes trigger ONE targeted re-evaluation; if still contradictory,
                    #     merge is hard-blocked (`revise` + `contradictory_approval_blocked` + `critical_veto`).
                    def _extract_unverified_ids(res_dict: dict[str, Any]) -> set[str]:
                        raw_u = res_dict.get("unverified_pinned_ids")
                        if not raw_u and isinstance(res_dict.get("checklist_meta"), dict):
                            cm = res_dict["checklist_meta"]
                            raw_u = list(cm.get("open_truncated_ids") or []) + list(cm.get("open_omitted_ids") or [])
                        return {
                            str(pid).strip()
                            for pid in (raw_u or [])
                            if str(pid).strip() in open_pinned_ids
                        }

                    unverified_ids = _extract_unverified_ids(c_res)
                    insp = _inspect_critic_vote_consistency(
                        parsed,
                        revision_round=revision_round,
                        pinned_ids=pinned_ids,
                        acceptance_review=acceptance_review,
                        open_pinned_ids=open_pinned_ids,
                        unverified_pinned_ids=unverified_ids,
                    )
                    contradiction_retried = False
                    contradictory_approval_blocked = False
                    contradiction_reasons_final: list[str] = list(insp["contradiction_reasons"])

                    if raw_vote == "approve" and contradiction_reasons_final:
                        contradiction_retried = True
                        retry_agent = {**v, "model_gateway": actual_gw, "model_name": actual_model}
                        retry_invoke_kwargs = {
                            **invoke_kwargs,
                            "contradiction_reasons": list(contradiction_reasons_final),
                            "contradiction_retry": True,
                        }
                        try:
                            re_res = self._invoke_critic_with_quota_failover(
                                invoker=invoker,
                                critic_agent=retry_agent,
                                invoke_kwargs=retry_invoke_kwargs,
                                builder_gw=builder_gw,
                                builder_model=builder_model,
                                exclude_gateways=None if is_mandatory_major else prior_gateways,
                                exclude_models=None if is_mandatory_major else prior_models,
                                exclude_model_families=None if is_mandatory_major else prior_families,
                            )
                        except Exception as exc_re:
                            re_res = {"ok": False, "parsed": {}, "tokens_used": 0, "error": str(exc_re)[:240]}
                        if not isinstance(re_res, dict):
                            re_res = {"ok": False, "parsed": {}, "tokens_used": 0}
                        re_ub = _extract_usage_breakdown(re_res)
                        _add_usage_breakdowns(critic_usage_breakdown, re_ub)
                        critic_tokens_used += max(0, int(re_res.get("tokens_used") or re_ub["total_tokens"] or 0))
                        re_parsed = re_res.get("parsed") if isinstance(re_res.get("parsed"), dict) else {}
                        re_vote = str(re_parsed.get("vote") or "").strip().lower()
                        if re_res.get("ok") and re_vote in ("approve", "revise", "reject", "abstain"):
                            if re_res.get("gateway"):
                                actual_gw = str(re_res["gateway"])
                            if re_res.get("model"):
                                actual_model = str(re_res["model"])
                                actual_canon = _canonical_critic_model_id(actual_model)
                                actual_family = _critic_model_family(actual_model)
                            if re_res.get("failover_from") and not failover_from:
                                failover_from = str(re_res.get("failover_from") or "")
                                failover_reason = str(re_res.get("failover_reason") or "")
                            re_unverified_ids = _extract_unverified_ids(re_res)
                            if not re_unverified_ids and unverified_ids and "unverified_pinned_ids" not in re_res and "checklist_meta" not in re_res:
                                re_unverified_ids = set(unverified_ids)
                            re_insp = _inspect_critic_vote_consistency(
                                re_parsed,
                                revision_round=revision_round,
                                pinned_ids=pinned_ids,
                                acceptance_review=acceptance_review,
                                open_pinned_ids=open_pinned_ids,
                                unverified_pinned_ids=re_unverified_ids,
                            )
                            if re_vote != "approve" or not re_insp["contradiction_reasons"]:
                                # Critic resolved the contradiction cleanly!
                                parsed = re_parsed
                                raw_vote = re_vote
                                insp = re_insp
                                contradiction_reasons_final = []
                            else:
                                # Still contradictory after re-evaluation -> merge findings and block approval!
                                parsed = re_parsed
                                insp = re_insp
                                contradiction_reasons_final = list(re_insp["contradiction_reasons"])
                                contradictory_approval_blocked = True
                        else:
                            contradictory_approval_blocked = True
                            contradiction_reasons_final.append("Re-evaluation failed to return a valid consistent JSON vote")

                    for di in insp["nonblocking_deferred"]:
                        if di not in deferred_improvements_all:
                            deferred_improvements_all.append(di)

                    scope_creep_clamped = False
                    eff_vote = raw_vote
                    eff_rationale = str(parsed.get("rationale") or f"Reviewed by external CLI {actual_gw}")[:1800]
                    req_fixes = list(insp["req_fixes"])
                    pinned_status_out = list(insp["pinned_status_out"])
                    proven_regressions_out = list(insp["proven_regressions_out"])
                    has_p0_p1_blocker = bool(insp["has_p0_p1_blocker"])

                    if contradictory_approval_blocked:
                        eff_vote = "revise"
                        has_p0_p1_blocker = True
                        synth_fixes: list[str] = []
                        seen_synth_keys: set[str] = set()
                        for pid in dict.fromkeys(
                            insp["unfixed_pinned_ids"] + insp["missing_pinned_ids"] + insp["unverified_pinned_ids"]
                        ):
                            ptxt = f"[{pid}] {pinned_ids.get(pid, 'Verify pinned fix')}"
                            if ptxt not in synth_fixes:
                                synth_fixes.append(ptxt)
                        for reg in proven_regressions_out:
                            cf_r = _canonicalize_critic_finding(reg["fix"], severity=reg["severity"], evidence=reg["evidence"])
                            if cf_r["body_key"] not in seen_synth_keys:
                                seen_synth_keys.add(cf_r["body_key"])
                                synth_fixes.append(cf_r["text"])
                        for fx in req_fixes:
                            cf_f = _canonicalize_critic_finding(fx)
                            if cf_f["body_key"] not in seen_synth_keys:
                                seen_synth_keys.add(cf_f["body_key"])
                                synth_fixes.append(fx)
                        if not synth_fixes:
                            synth_fixes.append("; ".join(contradiction_reasons_final))
                        req_fixes = synth_fixes
                        eff_rationale = (
                            f"[Contradictory Approval Blocked after re-evaluation: {'; '.join(contradiction_reasons_final)[:240]}] "
                            + eff_rationale
                        )[:1800]
                    elif eff_vote == "revise":
                        if pinned_ids:
                            if (
                                insp["all_pinned_closed"]
                                and (acceptance_review is None or proposals.acceptance_confirmed(parsed, acceptance_review))
                                and not proven_regressions_out
                                and not insp["has_p0_p1_in_req_fixes"]
                            ):
                                # All open pinned blockers are explicitly fixed and 0 P0/P1 regressions remain -> clamp P2/P3 scope creep!
                                for extra_fx in req_fixes:
                                    if extra_fx not in deferred_improvements_all:
                                        deferred_improvements_all.append(extra_fx)
                                req_fixes = []
                                eff_vote = "approve"
                                has_p0_p1_blocker = False
                                scope_creep_clamped = True
                                eff_rationale = (
                                    f"[Scope-Lock: all {len(pinned_ids)} pinned blocker(s) fixed, 0 P0/P1 regressions] "
                                    + eff_rationale
                                )[:1800]
                            else:
                                # Preserve EVERY unfixed/missing pinned item and EVERY deduplicated P0/P1 blocker!
                                unfixed_texts = [
                                    pinned_ids[pid]
                                    for pid in dict.fromkeys(
                                        insp["unfixed_pinned_ids"] + insp["missing_pinned_ids"] + insp["unverified_pinned_ids"]
                                    )
                                    if pid in pinned_ids
                                ]
                                dedup_blocker_texts: list[str] = []
                                seen_blk_keys: set[str] = set()
                                for r in proven_regressions_out:
                                    cf_r = _canonicalize_critic_finding(r["fix"], severity=r["severity"], evidence=r["evidence"])
                                    if cf_r["body_key"] and cf_r["body_key"] not in seen_blk_keys:
                                        seen_blk_keys.add(cf_r["body_key"])
                                        dedup_blocker_texts.append(cf_r["text"])
                                for pf in insp["p01_req_findings"]:
                                    if pf["body_key"] and pf["body_key"] not in seen_blk_keys:
                                        seen_blk_keys.add(pf["body_key"])
                                        dedup_blocker_texts.append(pf["text"])
                                filtered_fixes: list[str] = []
                                for item_fx in (unfixed_texts + dedup_blocker_texts):
                                    if item_fx and item_fx not in filtered_fixes:
                                        filtered_fixes.append(item_fx)
                                if filtered_fixes:
                                    req_fixes = filtered_fixes
                                has_p0_p1_blocker = bool(
                                    proven_regressions_out
                                    or insp["unfixed_pinned_ids"]
                                    or insp["missing_pinned_ids"]
                                    or insp["unverified_pinned_ids"]
                                    or insp["has_p0_p1_in_req_fixes"]
                                )
                        elif proven_regressions_out:
                            seen_r1_keys = {_canonicalize_critic_finding(fx)["body_key"] for fx in req_fixes}
                            for reg in proven_regressions_out:
                                cf_r = _canonicalize_critic_finding(reg["fix"], severity=reg["severity"], evidence=reg["evidence"])
                                if cf_r["body_key"] not in seen_r1_keys:
                                    seen_r1_keys.add(cf_r["body_key"])
                                    req_fixes.append(cf_r["text"])
                            has_p0_p1_blocker = True

                    # Collect suggestions (deferred to end-of-cycle in run_cycle() to stop mid-cycle queue spam!)
                    sugg = parsed.get("next_optimization_suggestions")
                    if not contradictory_approval_blocked and isinstance(sugg, list) and sugg:
                        src_gw_lbl = f"{actual_gw}/{actual_model}" if actual_model else actual_gw
                        if defer_suggestion_ingestion:
                            collected_suggestions.append((src_gw_lbl, list(sugg)))
                        else:
                            ingested_suggestions += self._ingest_critic_suggestions(
                                project_slug=opportunity["project_slug"],
                                source_gateway=src_gw_lbl,
                                suggestions=sugg,
                                axes_weights=(profile or {}).get("axes_weights"),
                                source_is_meta_kaizen=_is_meta_kaizen_item(
                                    str(opportunity.get("title") or ""),
                                    str(opportunity.get("category") or ""),
                                ),
                            )

                    vote_entry: dict[str, Any] = {
                        "role_key": rk,
                        "display_name": v["display_name"],
                        "model_gateway": actual_gw,
                        "model_name": actual_model,
                        "canonical_model": actual_canon,
                        "model_family": actual_family,
                        "weight": float(v.get("voting_weight") or 1.0),
                        "voting_weight": float(v.get("voting_weight") or 1.0),
                        "vote": eff_vote,
                        **({
                            "acceptance_passed": proposals.acceptance_confirmed(parsed, acceptance_review),
                            "acceptance_evidence": str(parsed.get("acceptance_evidence") or "")[:600],
                        } if acceptance_review is not None else {}),
                        "confidence": float(parsed.get("confidence") or 0.9),
                        "rationale": eff_rationale,
                        "required_fixes": req_fixes,
                        "external_cli_reviewed": True,
                        **({"pinned_fixes_status": pinned_status_out} if pinned_status_out else {}),
                        **({"verified_regressions": proven_regressions_out} if proven_regressions_out else {}),
                        **({"scope_creep_clamped": True} if scope_creep_clamped else {}),
                        **({"has_p0_p1_blocker": True, "critical_veto": True} if has_p0_p1_blocker else {}),
                        **(
                            {
                                "contradictory_approval_blocked": True,
                                "contradiction_reasons": contradiction_reasons_final[:6],
                                "critical_veto": True,
                            }
                            if contradictory_approval_blocked
                            else {}
                        ),
                        **({"contradiction_retried": True} if contradiction_retried else {}),
                        **({"failover_from": failover_from, "failover_reason": failover_reason} if failover_from else {}),
                    }
                    votes.append(vote_entry)
                    continue

            if c_res.get("concurrency_deferred") and not concurrency_deferred_reason:
                concurrency_deferred_reason = str(c_res.get("error") or "concurrency_limit")[:240]

            if is_mandatory_major:
                # Fail-closed: NEVER silently approve a major optimization if mandatory GPT-6.3-Astra review failed!
                votes.append({
                    "role_key": rk,
                    "display_name": v["display_name"],
                    "model_gateway": v_gw,
                    "model_name": v_model,
                    "weight": float(v.get("voting_weight") or 2.0),
                    "voting_weight": float(v.get("voting_weight") or 2.0),
                    "vote": "reject",
                    "confidence": 0.99,
                    "rationale": (
                        f"Mandatory {v_model or MAJOR_CRITIC_DEFAULT_MODEL} adversarial critique failed/unavailable "
                        f"({str(c_res.get('error') or 'no valid JSON')[:140]}); blocking auto-merge for major optimization."
                    ),
                    "external_cli_reviewed": False,
                    "mandatory_critic_failed": True,
                    "critical_veto": True,
                })
                continue

            # Deterministic 0-token fallback / invariant voter
            if rk == "invariant_qa_auditor":
                approve = imm_ok and pareto_verdict.get("verdict") != "invariant_failed"
                rationale = "Immutable harness & test invariants verified intact." if approve else "Invariant/harness failure detected."
            elif rk == "pareto_critic":
                approve = pareto_ok
                rationale = (
                    f"Pareto gain {float(pareto_verdict.get('target_gain_pct') or 0):+.2f}% passes threshold with zero cross-axis breach."
                    if approve
                    else "; ".join(pareto_verdict.get("reasons") or ["Pareto ratchet rejected"])
                )
            else:
                approve = imm_ok and pareto_ok and files_cnt > 0 and lines_cnt <= MAX_ARCHITECTURE_DIFF_LINES
                rationale = (
                    f"Surgical diff bounded ({files_cnt} files, {lines_cnt} lines), zero sensitive touches."
                    if approve
                    else f"Diff rejected by architecture guard (files={files_cnt}, lines={lines_cnt})."
                )
            votes.append({
                "role_key": rk,
                "display_name": v["display_name"],
                "model_gateway": "deterministic_local",
                "model_name": "0-token deterministic",
                "weight": float(v.get("voting_weight") or 1.0),
                "voting_weight": float(v.get("voting_weight") or 1.0),
                "vote": "approve" if approve else "reject",
                "confidence": 0.95 if approve else 0.98,
                "rationale": rationale,
                "external_cli_reviewed": False,
            })

        res = evaluate_consensus_votes(votes, threshold_pct=80.0)
        if is_major:
            required = {v["role_key"] for v in voters if v.get("mandatory_for_major")}
            approved = {v["role_key"] for v in votes if v.get("external_cli_reviewed") and v["vote"] == "approve"}
            if not required.issubset(approved):
                res["passed"] = False
        valid_ext_votes = [
            vt for vt in votes
            if vt.get("external_cli_reviewed") and not vt.get("deduped_duplicate_model")
        ]
        pinned_critic_unavailable = bool(open_pinned_ids and not valid_ext_votes)
        if pinned_critic_unavailable:
            # Fail-closed even on `standard` tasks: open pinned fixes MUST be confirmed by a live external critic!
            res["passed"] = False
            res["critical_veto"] = True
        astra_reviewed = any(
            vt.get("role_key") == "astra_adversarial_analyst" and vt.get("external_cli_reviewed")
            for vt in votes
        )
        critic_failover_used = bool(
            any(vt.get("failover_from") for vt in votes)
            or (isinstance(pre_critique, dict) and pre_critique.get("failover_from"))
        )
        return {
            **res,
            "approved": bool(res.get("passed")),
            "approval_pct": float(res.get("score_pct") or 0.0),
            "votes": votes,
            "external_critics_consulted": external_critics_consulted,
            "models_consulted": models_consulted,
            "model_families_consulted": sorted(consulted_model_families),
            "astra_reviewed": astra_reviewed,
            "critic_failover_used": critic_failover_used,
            "pinned_critic_unavailable": pinned_critic_unavailable,
            "decision_impact": decision_impact or {},
            "pre_critique": pre_critique or {},
            "critic_tokens_used": critic_tokens_used,
            "critic_usage_breakdown": critic_usage_breakdown,
            "ingested_suggestions": ingested_suggestions,
            "collected_suggestions": collected_suggestions,
            "deferred_improvements": deferred_improvements_all[:12],
            "concurrency_deferred": bool(concurrency_deferred_reason),
            "concurrency_deferred_reason": concurrency_deferred_reason,
        }

    def _distill_verified_win(
        self,
        *,
        cycle_id: str,
        project_slug: str,
        opportunity: dict[str, Any],
        merged_sha: str,
        pareto_verdict: dict[str, Any],
        tokens_used: int,
    ) -> str:
        """Auto-distill verified winning optimization into knowledge-base/lessons-learned/kaizen-auto-log.md."""
        isolated = project_slug == "factory" and _factory_auto_merge(project_slug, self.get_or_create_profile(project_slug))
        kb_dir = (self.guard.config.runs_log_dir / "kaizen" if isolated
                  else self.sf_root / "knowledge-base" / "lessons-learned")
        try:
            with self._distill_lock:
                kb_dir.mkdir(parents=True, exist_ok=True)
                log_path = kb_dir / "kaizen-auto-log.md"
                if not log_path.exists():
                    log_path.write_text(
                        "# Autonomous Kaizen — Verified Optimization Ledger\n\n"
                        "> Auto-distilled by FactoryMetaDirector ONLY after Immutable Harness + Pareto Ratchet + >80% Council + Post-Merge H1 pass.\n\n",
                        encoding="utf-8",
                    )
                gains = pareto_verdict.get("axis_gains_pct") or {}
                entry = (
                    f"## {utc_now_iso()} · `{project_slug}` · [{opportunity['axis'].upper()}] `{opportunity['category']}`\n"
                    f"- **Cycle**: `{cycle_id}` · **Commit**: `{merged_sha[:12]}` · **Tokens**: `{tokens_used}`\n"
                    f"- **Action**: {opportunity['title']}\n"
                    f"- **Verified 3D Gains**: Space `{gains.get('space', 0):+.2f}%` | Time `{gains.get('time', 0):+.2f}%` | Energy `{gains.get('energy', 0):+.2f}%`\n"
                    f"- **Targets**: `{', '.join(opportunity.get('target_paths') or []) or 'project-wide'}`\n\n"
                )
                with log_path.open("a", encoding="utf-8") as fh:
                    fh.write(entry)
                return str(log_path) if isolated else log_path.relative_to(self.sf_root).as_posix()
        except OSError:
            return ""

    # ── Core Zero-Human Optimization Cycle ────────────────────────────────────

    @staticmethod
    def _budget_deferral(state: dict[str, Any]) -> str:
        if state["remaining_tokens_today"] == 0:
            return f"daily_token_cap_reached ({state['tokens_used_today']}/{state['daily_token_cap']})"
        if state["remaining_cycles_today"] == 0:
            return f"daily_cycle_cap_reached ({state['cycles_today']}/{state['max_cycles_per_day']})"
        return ""

    def _run_baseline_verify_preflight(
        self,
        *,
        project_slug: str,
        git_root: Path,
        wt_path: Path,
        base_sha: str,
        verify_command: str,
        tree_sha: str = "",
        timeout_seconds: int = 120,
    ) -> dict[str, Any]:
        """Run a 0-token verification preflight on the clean base worktree.

        Keyed by `(project_slug, tree_sha, verify_command)` with single-flight locking so parallel
        workers on a dirty live repo (distinct overlay commit timestamps, identical git tree SHA)
        never miss cache or launch 4 simultaneous test suites.
        """
        cmd = str(verify_command or "").strip()
        if not cmd:
            return {
                "ok": True,
                "cached": False,
                "returncode": 0,
                "test_passed": 0,
                "test_failed": 0,
                "output_tail": "",
                "tree_sha": str(tree_sha or base_sha or ""),
                "failure_signature": "",
            }
        eff_tree = str(tree_sha or "").strip()
        if not eff_tree and wt_path.is_dir():
            eff_tree = get_worktree_tree_sha(wt_path, ref=base_sha) if base_sha else ""
        if not eff_tree:
            eff_tree = str(base_sha or "")
        cache_key = (str(project_slug), eff_tree, cmd)

        def _check_cache() -> dict[str, Any] | None:
            now_m = time.monotonic()
            with self._lock:
                cached = self._baseline_preflight_cache.get(cache_key)
            if cached is None:
                return None
            if cached.get("ok"):
                return {**cached, "cached": True}
            if (now_m - float(cached.get("_ts") or 0.0)) < DEFAULT_BASELINE_PREFLIGHT_TTL_SECONDS:
                return {**cached, "cached": True}
            return None

        hit = _check_cache()
        if hit is not None:
            return hit

        # Single-flight execution lock per (project, tree_sha, verify_command)
        sf_lock = self._get_baseline_preflight_lock(cache_key)
        with sf_lock:
            hit2 = _check_cache()
            if hit2 is not None:
                return hit2

            temp_nm: Path | None = None
            src_nm = git_root / "node_modules"
            wt_nm = wt_path / "node_modules"
            _audit_log_rel = "knowledge-base/lessons-learned/factory-self-audit-log.md"
            if src_nm.is_dir() and not wt_nm.exists():
                try:
                    wt_nm.symlink_to(src_nm)
                    temp_nm = wt_nm
                except OSError:
                    temp_nm = None
            try:
                res = _run_timed_cmd(cmd, wt_path, timeout=timeout_seconds, shell=True)
            finally:
                if temp_nm is not None and temp_nm.is_symlink():
                    try:
                        temp_nm.unlink()
                    except OSError:
                        pass
                if (wt_path / _audit_log_rel).exists():
                    try:
                        run_git(wt_path, ["checkout", "--", _audit_log_rel])
                    except Exception:
                        pass

            rc = int(res.get("returncode") if res.get("returncode") is not None else -1)
            out = str(res.get("output") or "").strip()
            passed, failed = _parse_test_counts(out, rc)
            ok = (rc == 0 and failed == 0)
            sig = "" if ok else _extract_baseline_failure_signature(out[-1200:], rc)
            entry = {
                "ok": ok,
                "cached": False,
                "returncode": rc,
                "test_passed": passed,
                "test_failed": failed,
                "elapsed_ms": res.get("elapsed_ms"),
                "output_tail": out[-1200:],
                "tree_sha": eff_tree,
                "failure_signature": sig,
                "_ts": time.monotonic(),
            }
            with self._lock:
                if len(self._baseline_preflight_cache) > 64:
                    self._baseline_preflight_cache.clear()
                self._baseline_preflight_cache[cache_key] = entry
            if ok:
                self._record_baseline_healthy(
                    project_slug,
                    tree_sha=eff_tree,
                    base_sha=base_sha,
                    verify_command=cmd,
                )
            return entry

    def _capture_round_tree_and_incremental_diff(
        self,
        wt_path: Path,
        base_sha: str,
        prev_tree_sha: str,
        *,
        cycle_id: str,
    ) -> tuple[str, str]:
        """Snapshot the worktree's current edits into a git tree SHA via a temporary index & return `(cur_tree, incremental_diff)`."""
        if not wt_path.is_dir() or not base_sha:
            return "", ""
        manifest = compute_worktree_diff_manifest(wt_path, base_commit=base_sha)
        changed_files = [
            f for f in (manifest.get("changed_files") or [])
            if isinstance(f, dict)
            and f.get("path")
            and not is_sensitive_path(str(f["path"]))
            and not _is_benign_build_path(str(f["path"]))
        ]
        tmp_idx = wt_path.parent / f".round-idx-{cycle_id[-8:]}-{os.getpid()}"
        env = dict(os.environ)
        env["GIT_INDEX_FILE"] = str(tmp_idx)
        cur_tree = ""
        inc_diff = ""
        try:
            rt = subprocess.run(
                [get_git_bin(), "-C", str(wt_path), "read-tree", base_sha],
                env=env,
                capture_output=True,
                timeout=20.0,
            )
            if rt.returncode != 0:
                return "", ""
            add_paths = [str(f["path"]) for f in changed_files if (wt_path / str(f["path"])).exists() or (wt_path / str(f["path"])).is_symlink()]
            rm_paths = [str(f["path"]) for f in changed_files if not ((wt_path / str(f["path"])).exists() or (wt_path / str(f["path"])).is_symlink())]
            if add_paths:
                subprocess.run(
                    [get_git_bin(), "-C", str(wt_path), "add", "--force", "--", *add_paths],
                    env=env,
                    capture_output=True,
                    timeout=20.0,
                )
            if rm_paths:
                subprocess.run(
                    [get_git_bin(), "-C", str(wt_path), "rm", "--cached", "--ignore-unmatch", "-q", "--", *rm_paths],
                    env=env,
                    capture_output=True,
                    timeout=20.0,
                )
            wt_proc = subprocess.run(
                [get_git_bin(), "-C", str(wt_path), "write-tree"],
                env=env,
                capture_output=True,
                text=True,
                timeout=20.0,
            )
            if wt_proc.returncode == 0:
                cur_tree = wt_proc.stdout.strip()
            if cur_tree and prev_tree_sha and cur_tree != prev_tree_sha:
                df = run_git(wt_path, ["diff", prev_tree_sha, cur_tree], timeout=20.0)
                if df.returncode == 0:
                    inc_diff = df.stdout or ""
        except Exception:
            pass
        finally:
            try:
                if tmp_idx.exists():
                    tmp_idx.unlink()
            except OSError:
                pass
        return cur_tree, inc_diff

    def _flush_cycle_suggestions(
        self,
        *,
        project_slug: str,
        opp: dict[str, Any],
        profile: dict[str, Any],
        pending_suggestions: list[tuple[str, list[dict[str, Any]]]],
        max_total: int = MAX_CRITIC_SUGGESTIONS_PER_CYCLE,
    ) -> int:
        """End-of-cycle gated suggestion flush with hard per-cycle cap and Meta-Kaizen recursion guard."""
        if not pending_suggestions or max_total <= 0:
            return 0
        src_is_meta = _is_meta_kaizen_item(str(opp.get("title") or ""), str(opp.get("category") or ""))
        remaining = max(0, int(max_total))
        total_ingested = 0
        for src_gw, sug_list in pending_suggestions:
            if remaining <= 0:
                break
            if not sug_list:
                continue
            try:
                added = self._ingest_critic_suggestions(
                    project_slug=project_slug,
                    source_gateway=src_gw,
                    suggestions=sug_list,
                    axes_weights=profile.get("axes_weights"),
                    max_suggestions=remaining,
                    source_is_meta_kaizen=src_is_meta,
                    max_meta_kaizen=0 if src_is_meta else 1,
                )
                total_ingested += added
                remaining -= added
            except Exception:
                pass
        return total_ingested

    def _save_cycle_checkpoint_if_useful(
        self,
        *,
        wt_path: Path | None,
        base_sha: str,
        cycle_id: str,
        project_slug: str,
        opp: dict[str, Any],
        outcome_class: str,
        failure_reason: str = "",
        imm_guard: dict[str, Any] | None = None,
        cand_metrics: dict[str, Any] | None = None,
        pinned_required_fixes: list[dict[str, Any]] | None = None,
        remaining_required_fixes: list[str] | None = None,
    ) -> str:
        """Persist a reusable WD_BLACK git patch checkpoint before worktree cleanup when partial work is worth resuming."""
        if wt_path is None or not wt_path.is_dir() or not base_sha:
            return ""
        if outcome_class not in (
            OUTCOME_NEEDS_REVISION,
            OUTCOME_INFRA_ERROR,
            OUTCOME_GATEWAY_UNAVAILABLE,
            OUTCOME_DEFERRED,
            OUTCOME_CANCELLED,
        ):
            return ""
        if isinstance(imm_guard, dict) and imm_guard and not imm_guard.get("ok"):
            return ""
        try:
            res = self.wt.export_worktree_checkpoint(
                wt_path=wt_path,
                base_sha=base_sha,
                cycle_id=cycle_id,
                project_slug=project_slug,
                opportunity_id=str(opp.get("id") or ""),
                outcome_class=outcome_class,
                failure_reason=failure_reason,
                test_results={
                    "test_passed": int((cand_metrics or {}).get("test_passed") or 0),
                    "test_failed": int((cand_metrics or {}).get("test_failed") or 0),
                    "lint_errors": int((cand_metrics or {}).get("lint_errors") or 0),
                    "type_errors": int((cand_metrics or {}).get("type_errors") or 0),
                },
                pinned_required_fixes=pinned_required_fixes or [],
                remaining_required_fixes=remaining_required_fixes or [],
            )
            if not res.get("saved"):
                return ""
            ckpt_path = str(res["checkpoint_path"])
            now = utc_now_iso()
            with self.db.transaction() as conn:
                conn.execute(
                    "UPDATE kaizen_cycles SET checkpoint_path = ? WHERE id = ?",
                    (ckpt_path, cycle_id),
                )
                conn.execute(
                    """
                    UPDATE kaizen_opportunities
                       SET checkpoint_path = ?, checkpoint_cycle_id = ?, updated_at = ?
                     WHERE id = ?
                    """,
                    (ckpt_path, cycle_id, now, opp["id"]),
                )
            return ckpt_path
        except Exception:
            return ""

    def _clear_opportunity_checkpoint(self, opp_id: str) -> None:
        if not opp_id:
            return
        try:
            with self.db.transaction() as conn:
                conn.execute(
                    "UPDATE kaizen_opportunities SET checkpoint_path = '', checkpoint_cycle_id = '' WHERE id = ?",
                    (opp_id,),
                )
        except Exception:
            pass

    def run_cycle(
        self,
        project_slug: str,
        *,
        opportunity_id: str | None = None,
        axis: str | None = None,
        dry_run: bool = False,
        force_resource: bool = False,
        bypass_kill_switch: bool = False,
        lease_holder_id: str | None = None,
        lease_ttl_seconds: int = 900,
        max_revision_rounds: int | None = None,
        executor_fn: Callable[[Path, dict[str, Any], list[dict[str, Any]], dict[str, Any]], dict[str, Any]] | None = None,
        council_fn: Callable[..., dict[str, Any]] | None = None,
        pre_critic_invoke_fn: Callable[..., dict[str, Any]] | None = None,
        critic_invoke_fn: Callable[..., dict[str, Any]] | None = None,
        benchmark_fn: Callable[[Path, dict[str, Any], dict[str, Any] | None], dict[str, Any]] | None = None,
        post_merge_verify_fn: Callable[[Path, dict[str, Any]], dict[str, Any]] | None = None,
        push_fn: Callable[..., dict[str, Any]] | None = None,
        baseline_preflight_fn: Callable[..., dict[str, Any]] | None = None,
        scope_expansion_invoke_fn: Callable[..., dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Run one complete, bounded, fail-safe 3D Kaizen cycle with Instant Janitor cleanup."""
        t0 = time.monotonic()
        if self.deploy_coord.is_draining():
            return {"ok": True, "deferred": True, "reason": "draining_for_coordinated_deploy"}
        director = self._ensure_director_row()
        if not bypass_kill_switch and not director["enabled"]:
            return {
                "ok": True,
                "deferred": True,
                "reason": f"director_paused: {director.get('paused_reason') or 'disabled'}",
            }
        budget_reason = self._budget_deferral(director)
        if budget_reason:
            return {"ok": True, "deferred": True, "reason": budget_reason}

        # Yield project exclusively to Mission Engine whenever an active mission exists
        active_mission = self._find_active_mission_for_project(project_slug)
        if active_mission is not None:
            return {
                "ok": True,
                "deferred": True,
                "reason": "active_mission_in_progress",
                "mission_id": active_mission["id"],
            }

        # Resource Governor (physical free RAM > 4 GB default) + WD_BLACK Storage Headroom check
        # Note: force_resource=True skips ONLY soft RAM deferral — NEVER SQLite execution leases.
        self.guard.assert_disk_headroom(DiskHeadroomMode.NEW_RUN)
        admitted, defer_reason, gov_eval = self.check_resource_admission(force_resource=force_resource)
        if not admitted:
            return {
                "ok": True,
                "deferred": True,
                "reason": defer_reason,
                "governor": gov_eval,
            }

        profile = self.get_or_create_profile(project_slug)
        if not profile["enabled"] and not bypass_kill_switch:
            return {"ok": True, "deferred": True, "reason": "project_profile_disabled"}

        max_parallel = max(1, min(MAX_PARALLEL_CYCLES_LIMIT, int(director.get("max_parallel_cycles") or DEFAULT_MAX_PARALLEL_CYCLES)))
        active_holder, owned_lease, lease_keys, lease_res = self._acquire_or_verify_director_cycle_lease(
            project_slug,
            max_parallel_cycles=max_parallel,
            workload_kind="director_cycle",
            lease_holder_id=lease_holder_id,
            ttl_seconds=lease_ttl_seconds,
        )
        if not active_holder:
            return {
                "ok": True,
                "deferred": True,
                "reason": str(lease_res.get("reason") or "lease_busy"),
                "conflicts": lease_res.get("conflicts") or [],
                "error": lease_res.get("error", ""),
            }
        slot_key = str(lease_res.get("slot_key") or "")

        lease_hb: ExecutionLeaseHeartbeat | None = None
        cycle_id = new_id("kcyc")
        with self._lock:
            # Transfer a pending worker into its slot atomically, so a deploy
            # or another tick cannot mistake a worker starting up for idle.
            self._pending_workers.discard(threading.current_thread())
            remaining = director["remaining_cycles_today"]
            full = len(self._active_cycle_slots) >= max_parallel
            reserved = remaining is not None and len(self._active_cycle_slots) >= remaining
            if not full and not reserved:
                self._active_cycle_slots[cycle_id] = project_slug
        if full or reserved:
            if owned_lease and lease_keys:
                try:
                    self.db.release_execution_leases(lease_keys, active_holder)
                except Exception:
                    pass
            reason = "parallel_slots_full" if full else "daily_cycle_budget_reserved"
            return {"ok": True, "deferred": True, "reason": reason}

        wt_info: dict[str, Any] | None = None
        opp: dict[str, Any] | None = None
        live_registered = False
        temp_node_modules_link: Path | None = None
        budget_reserved = False
        proj_budget_key = ""
        proj_budget_reserved = False

        try:
            # Admission can take time. Recheck after publishing our active slot.
            if self.deploy_coord.is_draining():
                return {"ok": True, "deferred": True, "reason": "draining_for_coordinated_deploy"}
            if owned_lease and lease_keys:
                lease_hb = ExecutionLeaseHeartbeat(
                    self.db,
                    keys=lease_keys,
                    holder_id=active_holder,
                    ttl_seconds=lease_ttl_seconds,
                ).start()

            pdir = self._resolve_project_dir(project_slug)
            git_root = _ensure_project_git_repo(pdir, project_slug)
            isolated = _factory_auto_merge(project_slug, profile)
            if isolated and not _main_available(git_root):
                return {"ok": True, "deferred": True, "reason": "main_unavailable"}

            head_proc = run_git(git_root, ["rev-parse", "HEAD"])
            head_sha = (head_proc.stdout or "").strip() if head_proc.returncode == 0 else ""
            frontier = self.get_frontier_snapshot(project_slug)
            frontier_stale = bool(
                frontier is not None
                and head_sha
                and str(frontier.get("git_sha") or "").strip()
                and str(frontier.get("git_sha") or "").strip() != head_sha
            )
            if frontier is None or frontier_stale:
                with self._get_baseline_refresh_lock(project_slug):
                    frontier = self.get_frontier_snapshot(project_slug)
                    frontier_stale = bool(
                        frontier is not None
                        and head_sha
                        and str(frontier.get("git_sha") or "").strip()
                        and str(frontier.get("git_sha") or "").strip() != head_sha
                    )
                    if frontier is None or frontier_stale:
                        obs = self.observe_project(
                            project_slug,
                            run_checks=True,
                            write_symbol_index=False,
                            trigger_kind="baseline",
                            lease_holder_id=active_holder,
                        )
                        if obs.get("deferred"):
                            return {
                                "ok": True,
                                "deferred": True,
                                "reason": str(obs.get("reason") or "lease_busy"),
                                "conflicts": obs.get("conflicts") or [],
                            }
                        frontier = obs["snapshot"]

            if isolated and (not head_sha or str(frontier.get("git_sha") or "") != head_sha
                             or not _main_available(git_root)):
                return {"ok": True, "deferred": True, "reason": "baseline_head_changed"}

            opp, claim_reason = self._claim_next_opportunity(
                project_slug,
                cycle_id=cycle_id,
                opportunity_id=opportunity_id,
                axis=axis,
            )
            if opp is None:
                c_reason = claim_reason or "no_eligible_opportunity"
                resp: dict[str, Any] = {"ok": True, "deferred": True, "reason": c_reason}
                if c_reason in (
                    "empty_target_paths_denied",
                    "invalid_target_paths_denied",
                    "proposal_approval_required",
                    "proposal_only_category_blocked",
                    "proposal_stale_expired",
                ):
                    resp["merged"] = False
                    resp["outcome_class"] = OUTCOME_REJECTED
                return resp

            # P0.4 — Atomic SQLite Budget Reservation before launching worktree/agents
            est_cost = max(0, int(opp.get("estimated_tokens") or 15000))
            if hasattr(self, "budget"):
                bres = self.budget.reserve(
                    cycle_id,
                    est_cost,
                    scope="global",
                    project_slug=project_slug,
                )
                if not bres.get("ok"):
                    return {"ok": True, "deferred": True, "reason": str(bres.get("reason") or "daily_token_budget_insufficient")}
                budget_reserved = True
                proj_daily_cap = max(0, int(profile.get("daily_token_budget") or 0))
                if proj_daily_cap > 0:
                    proj_budget_key = f"{cycle_id}::proj:{project_slug}"
                    pbres = self.budget.reserve(
                        proj_budget_key,
                        est_cost,
                        scope=f"project:{project_slug}",
                        project_slug=project_slug,
                        daily_cap=proj_daily_cap,
                    )
                    if not pbres.get("ok"):
                        self.budget.release(cycle_id, reason="project_budget_insufficient")
                        budget_reserved = False
                        proj_budget_key = ""
                        return {
                            "ok": True,
                            "deferred": True,
                            "reason": f"project_{pbres.get('reason') or 'daily_token_budget_insufficient'}",
                        }
                    proj_budget_reserved = True

            verified_gws = self._list_verified_gateways()
            decision_impact = classify_kaizen_decision_impact(opp)
            spawned_agents = design_kaizen_org_chart(
                axis=opp["axis"],
                verified_gateways=verified_gws,
                project_slug=project_slug,
                is_major=decision_impact["is_major"],
                opportunity_category=str(opp.get("category") or ""),
            )
            specialist = next((a for a in spawned_agents if a["department"] == "engineering"), spawned_agents[1])
            astra_agent = next((a for a in spawned_agents if a.get("pre_execution_critic")), None)

            # Create isolated git worktree on WD_BLACK (serialized on git metadata lock so parallel workers never collide on .git/index.lock)
            with _get_repo_merge_lock(git_root):
                wt_info = self.wt.create_worktree(
                    project_dir=git_root,
                    project_id=project_slug,
                    feature_id=f"kaizen-{opp['axis']}",
                    run_id=cycle_id,
                    base_ref=head_sha if isolated else "HEAD",
                    bootstrap_pnpm=False,
                )
            wt_path = Path(wt_info["worktree_path"])
            base_sha = wt_info["base_git_commit"]
            wt_branch = wt_info["worktree_branch"]

            # If live repo has uncommitted/untracked changes (e.g. active Factory dev), snapshot them as an
            # ephemeral base commit INSIDE the isolated worktree so agents & tests see real live files!
            overlay_applied = False
            if not isolated and _live_repo_dirty_paths(git_root):
                overlay_sha, overlay_ok = _sync_live_overlay_to_worktree(
                    git_root,
                    wt_path,
                    project_slug=project_slug,
                )
                if not overlay_ok:
                    # A rejected snapshot can leave the entire live diff staged in
                    # this worktree. Never present it as the specialist's changes.
                    with self.db.transaction() as conn:
                        conn.execute(
                            """UPDATE kaizen_opportunities
                                  SET status='open', attempt_count=MAX(0, attempt_count-1),
                                      last_cycle_id=?, updated_at=?
                                WHERE id=? AND status='running' AND last_cycle_id=?""",
                            (opp["previous_cycle_id"], utc_now_iso(), opp["id"], cycle_id),
                        )
                    print(f"[Kaizen] {project_slug}: overlay_snapshot_failed, check Git hooks", file=sys.stderr)
                    return {"ok": False, "deferred": True, "reason": "overlay_snapshot_failed"}
                if overlay_sha:
                    base_sha = overlay_sha
                    overlay_applied = True
            base_tree_sha = get_worktree_tree_sha(wt_path, ref=base_sha) or base_sha

            # Measure (or reuse content-addressed cache for) an accurate baseline snapshot on the live dirty overlay!
            # Prevents comparing today's candidate against a stale clean-HEAD frontier from hours/days ago.
            baseline_snap = frontier
            verify_cmd_for_base = str(profile.get("verify_command") or "").strip()
            if (
                overlay_applied
                and base_sha
                and base_sha != head_sha
                and benchmark_fn is None
                and baseline_preflight_fn is None
            ):
                ov_cache_key = (project_slug, base_tree_sha, verify_cmd_for_base)
                with self._lock:
                    cached_ov = self._overlay_baseline_cache.get(ov_cache_key)
                if cached_ov is not None:
                    baseline_snap = cached_ov
                else:
                    with self._get_baseline_refresh_lock(f"{project_slug}:overlay:{base_tree_sha[:16]}"):
                        with self._lock:
                            cached_ov = self._overlay_baseline_cache.get(ov_cache_key)
                        if cached_ov is not None:
                            baseline_snap = cached_ov
                        else:
                            ov_nm_link: Path | None = None
                            src_nm_ov = git_root / "node_modules"
                            wt_nm_ov = wt_path / "node_modules"
                            if src_nm_ov.is_dir() and not wt_nm_ov.exists():
                                try:
                                    wt_nm_ov.symlink_to(src_nm_ov)
                                    ov_nm_link = wt_nm_ov
                                except OSError:
                                    ov_nm_link = None
                            try:
                                ov_report = run_3d_benchmark(
                                    wt_path,
                                    project_slug=project_slug,
                                    run_checks=True,
                                    benchmark_url=str(profile.get("benchmark_url") or ""),
                                    verify_command=verify_cmd_for_base,
                                    write_symbol_index=False,
                                    db=self.db,
                                    baseline_metrics=frontier,
                                    axes_weights=profile.get("axes_weights"),
                                )
                            finally:
                                if ov_nm_link is not None and ov_nm_link.is_symlink():
                                    try:
                                        ov_nm_link.unlink()
                                    except OSError:
                                        pass
                                _audit_log_ov = "knowledge-base/lessons-learned/factory-self-audit-log.md"
                                if (wt_path / _audit_log_ov).exists():
                                    try:
                                        run_git(wt_path, ["checkout", "--", _audit_log_ov])
                                    except Exception:
                                        pass
                            ov_metrics = ov_report.get("metrics") or {}
                            ov_details = ov_report.get("details") or {}
                            ov_details["tree_sha"] = base_tree_sha
                            ov_details["overlay_baseline"] = True
                            ov_checks = ov_details.get("checks") if isinstance(ov_details.get("checks"), dict) else {}
                            ov_vchk = ov_checks.get("verify_command") if isinstance(ov_checks.get("verify_command"), dict) else {}
                            ov_verify_passed = (
                                int(ov_metrics.get("test_failed") or 0) == 0
                                and (not ov_vchk or bool(ov_vchk.get("ok", True)))
                            )
                            ov_snap = self._save_snapshot(
                                project_slug=project_slug,
                                metrics=ov_metrics,
                                details=ov_details,
                                trigger_kind="baseline",
                                axis=opp["axis"],
                                promote_frontier=False,
                            )
                            baseline_snap = ov_snap
                            if ov_verify_passed:
                                with self._lock:
                                    self._overlay_baseline_cache[ov_cache_key] = ov_snap
                                    if verify_cmd_for_base:
                                        self._baseline_preflight_cache[ov_cache_key] = {
                                            "ok": True,
                                            "tree_sha": base_tree_sha,
                                            "returncode": int(ov_vchk.get("returncode") or 0),
                                            "test_passed": int(ov_metrics.get("test_passed") or 0),
                                            "test_failed": 0,
                                            "output_tail": str(ov_details.get("verify_output_tail") or "")[-1400:],
                                            "cached": True,
                                        }

            now = utc_now_iso()
            est_tok_snapshot = max(0, int(opp.get("estimated_tokens") or 0))
            target_files_cnt = len(_norm_rel_paths(opp.get("target_paths") or []))
            builder_model_name = str(specialist.get("model_name") or specialist.get("model_gateway") or "")
            with self.db.transaction() as conn:
                epoch = self.governance.assert_writer_ready(conn)
                conn.execute(
                    """
                    INSERT INTO kaizen_cycles (
                        id, project_slug, opportunity_id, axis, playbook_key, merge_policy,
                        status, outcome_class, base_sha, worktree_path, spawned_agents_json,
                        baseline_snapshot_id, estimated_tokens_snapshot, target_files_count,
                        builder_model, governance_tier, proposal_id, claim_token, writer_epoch,
                        started_at, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, 'running', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        cycle_id,
                        project_slug,
                        opp["id"],
                        opp["axis"],
                        opp["playbook_key"],
                        profile["merge_policy"],
                        OUTCOME_RUNNING,
                        base_sha,
                        str(wt_path),
                        json.dumps(spawned_agents, ensure_ascii=False),
                        baseline_snap["id"],
                        est_tok_snapshot,
                        target_files_cnt,
                        builder_model_name,
                        str(opp.get("governance_tier") or "auto"),
                        str(opp.get("proposal_id") or ""),
                        str(opp.get("claim_token") or ""),
                        epoch,
                        now,
                        now,
                    ),
                )
            should_run_pre_astra = bool(
                decision_impact["is_major"]
                and astra_agent is not None
                and str(opp.get("category") or "") != BASELINE_FIX_CATEGORY
                and (
                    pre_critic_invoke_fn is not None
                    or (
                        executor_fn is None
                        and str(astra_agent.get("model_gateway") or "") not in ("", "deterministic_local", str(specialist.get("model_gateway") or ""))
                    )
                )
            )
            initial_stage = (
                f"Spawning {astra_agent['display_name']} phân tích & phản biện quyết định tối ưu lớn..."
                if should_run_pre_astra and astra_agent is not None
                else f"Spawning {specialist['display_name']} trong worktree cô lập..."
            )
            cancel_ev = self._register_live_cycle(cycle_id, {
                "project_slug": project_slug,
                "opportunity_id": opp["id"],
                "category": str(opp.get("category") or ""),
                "tree_sha": base_tree_sha,
                "owned_paths": _norm_rel_paths(opp.get("target_paths") or []),
                "slot_key": slot_key,
                "axis": opp["axis"],
                "title": opp["title"],
                "merge_policy": profile["merge_policy"],
                "adapter_id": specialist.get("model_gateway") or "kaizen_director",
                "model": specialist.get("model_name") or "",
                "stage": initial_stage,
                "steps": 1,
                "tokens_used": 0,
                "estimated_stream_tokens": 0,
                "pre_critic_tokens": 0,
                "exec_tokens": 0,
                "post_critic_tokens": 0,
                "started_at": now,
                "participants_status": [
                    {
                        "name": a["display_name"],
                        "role": a["role_key"],
                        "model": a.get("model_name") or "",
                        "status": (
                            "running"
                            if (should_run_pre_astra and a.get("pre_execution_critic"))
                            or (not should_run_pre_astra and a["role_key"] == specialist["role_key"])
                            else "pending"
                        ),
                    }
                    for a in spawned_agents
                ],
            })
            live_registered = True

            tokens_used = 0
            cycle_usage = _extract_usage_breakdown({})
            pre_critique: dict[str, Any] = {}
            debate_transcript: list[dict[str, Any]] = []
            pending_cycle_suggestions: list[tuple[str, list[dict[str, Any]]]] = []
            pinned_required_fixes: list[dict[str, Any]] = []
            cycle_deferred_improvements: list[str] = []
            resumed_from_cycle_id = ""

            def _cancel_outcome_and_reason() -> tuple[str, str]:
                with self._lock:
                    rec = self._live_cycles.get(cycle_id) or {}
                    if rec.get("baseline_failed_stop"):
                        return OUTCOME_BASELINE_FAILED, str(rec.get("baseline_failed_reason") or "Stopped due to shared baseline failure")
                return OUTCOME_CANCELLED, "Cancelled by operator"

            # 0a-bis) Zero-Token Target Existence Preflight (prevents burning tokens on deleted/renamed files)
            verify_cmd_preflight = str(profile.get("verify_command") or "").strip()
            is_baseline_fix_task = str(opp.get("category") or "") == BASELINE_FIX_CATEGORY
            if not is_baseline_fix_task and executor_fn is None:
                opp_targets = _norm_rel_paths(opp.get("target_paths") or [])
                if opp_targets and all(not (wt_path / rel).exists() for rel in opp_targets):
                    res_missing = self._finalize_discard(
                        cycle_id,
                        project_slug,
                        opp,
                        profile,
                        status="discarded",
                        outcome_class=OUTCOME_REJECTED,
                        failure_reason="empty_diff_already_resolved",
                        reason=f"Target files no longer exist on current checkout ({', '.join(opp_targets[:3])}) — closed at 0 tokens",
                        tokens_used=0,
                        t0=t0,
                        usage_breakdown=cycle_usage,
                    )
                    try:
                        with self.db.transaction() as conn:
                            conn.execute(
                                "UPDATE kaizen_opportunities SET status = 'superseded', resolution_kind = 'direct_fixed', updated_at = ? WHERE id = ?",
                                (utc_now_iso(), opp["id"]),
                            )
                    except Exception:
                        pass
                    return res_missing

            # 0a) Zero-Token Baseline Health Preflight (keyed by content-addressed tree_sha + single-flight lock;
            #     for `baseline_health_fix` tasks, verify baseline is STILL broken and this task is still current BEFORE calling AI!)
            if is_baseline_fix_task:
                bh_now = self.get_baseline_health(project_slug)
                bh_status_now = str(bh_now.get("status") or "healthy").strip().lower()
                bh_fix_id_now = str(bh_now.get("fix_opportunity_id") or "").strip()
                bh_tree_now = str(bh_now.get("tree_sha") or "").strip()
                stale_bl_reason = ""
                stale_bl_res_kind = "direct_fixed"
                if bh_status_now != "failed":
                    stale_bl_reason = "Baseline is already healthy — retired stale baseline_health_fix task at 0 tokens"
                    stale_bl_res_kind = "direct_fixed"
                elif bh_fix_id_now and bh_fix_id_now != str(opp.get("id") or ""):
                    stale_bl_reason = (
                        f"Obsolete baseline_health_fix task (superseded by active {bh_fix_id_now}) — stopped at 0 tokens"
                    )
                    stale_bl_res_kind = "superseded"
                elif (
                    bh_tree_now
                    and base_tree_sha
                    and bh_tree_now != base_tree_sha
                    and (baseline_preflight_fn is not None or verify_cmd_preflight)
                ):
                    # HEAD moved since this baseline_health_fix was created -> re-verify before spending AI tokens!
                    if baseline_preflight_fn is not None:
                        bf_pf = baseline_preflight_fn(
                            project_slug=project_slug,
                            git_root=git_root,
                            wt_path=wt_path,
                            base_sha=base_sha,
                            verify_command=verify_cmd_preflight,
                        )
                    else:
                        bf_pf = self._run_baseline_verify_preflight(
                            project_slug=project_slug,
                            git_root=git_root,
                            wt_path=wt_path,
                            base_sha=base_sha,
                            tree_sha=base_tree_sha,
                            verify_command=verify_cmd_preflight,
                        )
                    if isinstance(bf_pf, dict) and bf_pf.get("ok"):
                        self._record_baseline_healthy(
                            project_slug,
                            tree_sha=str(bf_pf.get("tree_sha") or base_tree_sha),
                            base_sha=base_sha,
                            verify_command=verify_cmd_preflight,
                        )
                        stale_bl_reason = (
                            f"Baseline already passes verification on current tree {base_tree_sha[:12]} — "
                            "retired stale baseline_health_fix at 0 tokens"
                        )
                        stale_bl_res_kind = "direct_fixed"
                if stale_bl_reason:
                    res_stale = self._finalize_discard(
                        cycle_id,
                        project_slug,
                        opp,
                        profile,
                        status="discarded",
                        outcome_class=OUTCOME_CANCELLED,
                        failure_reason="baseline_already_healthy" if stale_bl_res_kind == "direct_fixed" else "obsolete_baseline_fix",
                        reason=stale_bl_reason,
                        tokens_used=0,
                        t0=t0,
                        usage_breakdown=cycle_usage,
                    )
                    try:
                        with self.db.transaction() as conn:
                            conn.execute(
                                """
                                UPDATE kaizen_opportunities
                                   SET status = 'superseded',
                                       cooldown_until = NULL,
                                       resolution_kind = CASE WHEN COALESCE(resolution_kind, '') = '' THEN ? ELSE resolution_kind END,
                                       updated_at = ?
                                 WHERE id = ?
                                """,
                                (stale_bl_res_kind, utc_now_iso(), opp["id"]),
                            )
                    except Exception:
                        pass
                    res_stale["skipped_stale_baseline_fix"] = True
                    return res_stale

            should_run_preflight = bool(
                not is_baseline_fix_task
                and (
                    baseline_preflight_fn is not None
                    or (benchmark_fn is None and executor_fn is None and verify_cmd_preflight)
                )
            )
            if should_run_preflight:
                self._update_live_cycle(
                    cycle_id,
                    stage=f"Kiểm tra sức khỏe nền 0-token trên base {base_sha[:10]}...",
                    steps=1,
                )
                if baseline_preflight_fn is not None:
                    pf_res = baseline_preflight_fn(
                        project_slug=project_slug,
                        git_root=git_root,
                        wt_path=wt_path,
                        base_sha=base_sha,
                        verify_command=verify_cmd_preflight,
                    )
                else:
                    pf_res = self._run_baseline_verify_preflight(
                        project_slug=project_slug,
                        git_root=git_root,
                        wt_path=wt_path,
                        base_sha=base_sha,
                        tree_sha=base_tree_sha,
                        verify_command=verify_cmd_preflight,
                    )
                if not isinstance(pf_res, dict) or not pf_res.get("ok"):
                    pf_rc = pf_res.get("returncode") if isinstance(pf_res, dict) else -1
                    pf_fail = pf_res.get("test_failed") if isinstance(pf_res, dict) else 1
                    pf_tail = str((pf_res or {}).get("output_tail") or (pf_res or {}).get("error") or "").strip()
                    pf_tail_one = " ".join(pf_tail.splitlines()[-4:])[:240]
                    pf_sig = str((pf_res or {}).get("failure_signature") or "") or _extract_baseline_failure_signature(pf_tail, int(pf_rc or 1))
                    pf_reason = (
                        f"Baseline verify preflight failed on {base_sha[:10]} "
                        f"(rc={pf_rc}, failed={pf_fail}) — stopped at 0 tokens"
                        + (f": {pf_tail_one}" if pf_tail_one else "")
                    )
                    coord = self._record_baseline_failure_and_coordinate(
                        project_slug,
                        tree_sha=str((pf_res or {}).get("tree_sha") or base_tree_sha),
                        base_sha=base_sha,
                        verify_command=verify_cmd_preflight,
                        error_summary=pf_reason,
                        output_tail=pf_tail,
                        failure_signature=pf_sig,
                        profile=profile,
                        exclude_cycle_id=cycle_id,
                    )
                    res_bf = self._finalize_deferred(
                        cycle_id,
                        project_slug,
                        opp,
                        reason=pf_reason,
                        tokens_used=0,
                        t0=t0,
                        outcome_class=OUTCOME_BASELINE_FAILED,
                        failure_reason="baseline_preflight_failed",
                        usage_breakdown=cycle_usage,
                    )
                    res_bf["baseline_failed"] = True
                    res_bf["failure_signature"] = coord.get("failure_signature", pf_sig)
                    res_bf["fix_opportunity_id"] = coord.get("fix_opportunity_id", "")
                    res_bf["stopped_siblings"] = coord.get("stopped_siblings") or []
                    return res_bf
                else:
                    self._record_baseline_healthy(
                        project_slug,
                        tree_sha=str(pf_res.get("tree_sha") or base_tree_sha),
                        base_sha=base_sha,
                        verify_command=verify_cmd_preflight,
                    )

            # 0b) Resume from saved WD_BLACK Checkpoint on retry (if compatible with current base tree!)
            saved_ckpt_path = str(opp.get("checkpoint_path") or "").strip()
            if saved_ckpt_path and not is_baseline_fix_task:
                ckpt_res = self.wt.apply_worktree_checkpoint(
                    wt_path=wt_path,
                    checkpoint_path=saved_ckpt_path,
                )
                if ckpt_res.get("applied"):
                    ck_meta = ckpt_res.get("checkpoint") if isinstance(ckpt_res.get("checkpoint"), dict) else {}
                    resumed_from_cycle_id = str(ck_meta.get("cycle_id") or opp.get("checkpoint_cycle_id") or "")
                    opp["resumed_checkpoint"] = ckpt_res
                    pinned_required_fixes = _restore_pinned_fixes_from_checkpoint(ck_meta)
                    try:
                        with self.db.transaction() as conn:
                            conn.execute(
                                "UPDATE kaizen_cycles SET resumed_from_cycle_id = ? WHERE id = ?",
                                (resumed_from_cycle_id, cycle_id),
                            )
                    except Exception:
                        pass
                    debate_transcript.append({
                        "round": 0,
                        "phase": "checkpoint_resumed",
                        "speaker": "Factory Meta-Director",
                        "resumed_from_cycle_id": resumed_from_cycle_id,
                        "mode": str(ckpt_res.get("mode") or "clean"),
                        "changed_files": list(ckpt_res.get("changed_files") or [])[:12],
                    })
                else:
                    self._clear_opportunity_checkpoint(str(opp.get("id") or ""))
                    debate_transcript.append({
                        "round": 0,
                        "phase": "checkpoint_resume_skipped",
                        "speaker": "Factory Meta-Director",
                        "reason": str(ckpt_res.get("reason") or "incompatible")[:220],
                    })

            if proposals.factory_suggestion(opp) and not should_run_pre_astra:
                return self._finalize_discard(
                    cycle_id, project_slug, opp, profile, status="failed",
                    outcome_class=OUTCOME_GATEWAY_UNAVAILABLE, failure_reason="pre_critic_unavailable",
                    reason="Independent Factory pre-review unavailable. Builder not started.",
                    tokens_used=tokens_used, t0=t0, usage_breakdown=cycle_usage,
                )

            def _cycle_progress() -> dict[str, Any]:
                # Read the current token total at the exit point, after the last agent turn.
                return {
                    "tokens_used": tokens_used, "t0": t0, "usage_breakdown": cycle_usage,
                    "resumed_from_cycle_id": resumed_from_cycle_id,
                }

            # 0) Pre-Execution Analysis & Adversarial Critique (GPT-6.3-Astra, auto-failover on credit/quota exhaustion)
            if should_run_pre_astra and astra_agent is not None:
                pre_invoker = pre_critic_invoke_fn or self._invoke_pre_execution_astra_critic
                pre_toks = 0
                pre_input = opp
                # Only repair an incomplete positive review once on the first attempt.
                # Never solicit a different answer to a rejection or repeat an unavailable gateway.
                for review_index in range(2):
                    pre_res = self._invoke_critic_with_quota_failover(
                        invoker=pre_invoker,
                        critic_agent=astra_agent,
                        invoke_kwargs={
                            "worktree_path": wt_path,
                            "opportunity": pre_input,
                            "decision_impact": decision_impact,
                            "profile": profile,
                            "cycle_id": cycle_id,
                            "cancel_event": cancel_ev,
                        },
                        builder_gw=str(specialist.get("model_gateway") or ""),
                        builder_model=str(specialist.get("model_name") or ""),
                    )
                    pre_ub = _extract_usage_breakdown(pre_res)
                    _add_usage_breakdowns(cycle_usage, pre_ub)
                    turn_tokens = max(0, int(pre_res.get("tokens_used") or pre_ub["total_tokens"] or 0))
                    pre_toks += turn_tokens
                    tokens_used += turn_tokens
                    self._record_cycle_live_tokens(cycle_id, tokens_used, pre_critic_tokens=pre_toks)
                    pre_payload = pre_res["parsed"] if isinstance(pre_res.get("parsed"), dict) else {}
                    pre_decision = str(pre_payload.get("decision") or "").strip().lower()
                    problem = ""
                    if (cancel_ev.is_set() or pre_res.get("concurrency_deferred") or not pre_res.get("ok")
                            or not proposals.factory_suggestion(opp) or pre_decision not in ("proceed", "refine_scope")):
                        break
                    pre_payload["decision"] = pre_decision
                    problem = proposals.review_error(pre_payload, _norm_scope_paths(opp.get("target_paths")), wt_path)
                    if not problem or review_index or int(opp.get("attempt_count") or 0) > 1:
                        break
                    pre_input = {**opp, "review_validation_error": problem[:240]}
                if cancel_ev.is_set():
                    c_out, c_rsn = _cancel_outcome_and_reason()
                    if c_out == OUTCOME_BASELINE_FAILED:
                        return self._finalize_deferred(
                            cycle_id, project_slug, opp,
                            reason=c_rsn,
                            outcome_class=OUTCOME_BASELINE_FAILED, failure_reason="shared_baseline_stop",
                            **_cycle_progress(),
                        )
                    return self._finalize_discard(
                        cycle_id, project_slug, opp, profile,
                        status="discarded", reason=c_rsn,
                        outcome_class=OUTCOME_CANCELLED, failure_reason="operator_cancelled",
                        **_cycle_progress(),
                    )
                if pre_res.get("concurrency_deferred"):
                    return self._finalize_deferred(
                        cycle_id, project_slug, opp,
                        reason=str(pre_res.get("error") or "ResourceGovernor concurrency limit"),
                        outcome_class=OUTCOME_DEFERRED,
                        failure_reason="concurrency_deferred",
                        **_cycle_progress(),
                    )
                if not pre_res.get("ok") or pre_decision not in ("proceed", "refine_scope", "reject"):
                    return self._finalize_discard(
                        cycle_id, project_slug, opp, profile,
                        status="failed",
                        outcome_class=OUTCOME_GATEWAY_UNAVAILABLE,
                        failure_reason="pre_critic_unavailable",
                        reason=(
                            f"Mandatory {pre_res.get('model') or astra_agent.get('model_name') or MAJOR_CRITIC_DEFAULT_MODEL} "
                            f"pre-execution analysis failed: {str(pre_res.get('error') or 'unavailable')[:220]}"
                        ),
                        council_verdict={
                            "approved": False,
                            "passed": False,
                            "decision_impact": decision_impact,
                            "pre_critique": pre_res,
                            "astra_pre_failed": True,
                        },
                        **_cycle_progress(),
                    )
                if problem:
                    return self._finalize_discard(
                        cycle_id, project_slug, opp, profile, status="failed",
                        outcome_class=OUTCOME_NEEDS_REVISION, failure_reason="proposal_evidence_missing",
                        reason=f"Pre-review incomplete before builder: {problem}",
                        council_verdict={"pre_critique": pre_payload, "approved": False},
                        **_cycle_progress(),
                    )
                pre_critique = {
                    **pre_res["parsed"],
                    "gateway": str(pre_res.get("gateway") or astra_agent.get("model_gateway") or ""),
                    "model": str(pre_res.get("model") or astra_agent.get("model_name") or MAJOR_CRITIC_DEFAULT_MODEL),
                    "tokens_used": pre_toks,
                    **(
                        {
                            "failover_from": str(pre_res.get("failover_from") or ""),
                            "failover_reason": str(pre_res.get("failover_reason") or ""),
                        }
                        if pre_res.get("failover_from")
                        else {}
                    ),
                }
                debate_transcript.append({
                    "round": 0,
                    "phase": "pre_critique",
                    "speaker": pre_critique["model"],
                    "decision": pre_decision,
                    "risk_level": str(pre_critique.get("risk_level") or "medium"),
                    "analysis": str(pre_critique.get("analysis") or "")[:2000],
                    "counterarguments": list(pre_critique.get("counterarguments") or [])[:8],
                    "guardrails": list(pre_critique.get("guardrails") or [])[:8],
                    "recommended_plan": list(pre_critique.get("recommended_plan") or [])[:8],
                    "tokens_used": pre_toks,
                    **(
                        {
                            "failover_from": pre_critique["failover_from"],
                            "failover_reason": pre_critique.get("failover_reason") or "",
                        }
                        if pre_critique.get("failover_from")
                        else {}
                    ),
                })
                # Persist Round 0 pre-critique live so clicking "Xem full" while running shows Astra's critique immediately
                try:
                    with self.db.transaction() as conn:
                        conn.execute(
                            "UPDATE kaizen_cycles SET council_verdict_json = ? WHERE id = ?",
                            (
                                json.dumps(
                                    {
                                        "decision_impact": decision_impact,
                                        "pre_critique": pre_critique,
                                        "debate_transcript": list(debate_transcript),
                                        "rounds_completed": 0,
                                    },
                                    ensure_ascii=False,
                                ),
                                cycle_id,
                            ),
                        )
                except Exception:
                    pass
                # Buffer pre-critique suggestions until end-of-cycle (prevents mid-cycle queue spam!)
                repl_suggs = (
                    list(pre_critique.get("replacement_proposals") or [])
                    + list(pre_critique.get("next_optimization_suggestions") or [])
                )
                pre_src_gw = f"{pre_critique['gateway']}/{pre_critique['model']}"
                if pre_decision == "reject":
                    # On pre-reject, allow AT MOST 1 concrete replacement proposal into queue
                    if repl_suggs:
                        self._flush_cycle_suggestions(
                            project_slug=project_slug,
                            opp=opp,
                            profile=profile,
                            pending_suggestions=[(pre_src_gw, repl_suggs[:2])],
                            max_total=1,
                        )
                    rej_analysis = str(pre_critique.get("analysis") or "Rejected by pre-execution architectural critique")[:520]
                    res_rej = self._finalize_discard(
                        cycle_id, project_slug, opp, profile,
                        status="discarded",
                        outcome_class=OUTCOME_REJECTED,
                        failure_reason="astra_pre_reject",
                        reason=f"[{pre_critique['model']} phản biện từ chối trước khi sửa code]: {rej_analysis}",
                        council_verdict={
                            "approved": False,
                            "passed": False,
                            "decision_impact": decision_impact,
                            "pre_critique": pre_critique,
                            "debate_transcript": debate_transcript,
                            "rounds_completed": 0,
                            "astra_pre_rejected": True,
                        },
                        **_cycle_progress(),
                    )
                    # Permanently supersede false-positive generic static proposals on `factory` so they never zombie-loop
                    if project_slug == "factory" and str(opp.get("category") or "") in _NOISY_STATIC_CATEGORIES_FOR_FACTORY:
                        self._set_opportunity_state(opp["id"], status="superseded", cycle_id=cycle_id)
                    return res_rej
                elif repl_suggs:
                    pending_cycle_suggestions.append((pre_src_gw, repl_suggs[:2]))
                base_scope_paths = _norm_scope_paths(opp.get("target_paths") or [])
                resolved_pre_scope, rejected_pre_narrowed = _resolve_approved_scope_paths(
                    base_scope_paths,
                    pre_critique.get("narrowed_target_paths"),
                )
                if rejected_pre_narrowed:
                    pre_critique["ignored_out_of_scope_narrowed_paths"] = list(rejected_pre_narrowed)
                pre_narrowed = resolved_pre_scope if pre_critique.get("narrowed_target_paths") else []
                if pre_narrowed:
                    pre_lane_conflicts = _paths_conflict(
                        pre_narrowed,
                        self._sibling_locked_paths(project_slug, exclude_cycle_id=cycle_id),
                    )
                    if pre_lane_conflicts:
                        return self._finalize_deferred(
                            cycle_id, project_slug, opp,
                            reason=f"Narrowed scope collides with sibling locked paths: {', '.join(pre_lane_conflicts[:5])}",
                            outcome_class=OUTCOME_DEFERRED,
                            failure_reason="lane_collision_deferred",
                            council_verdict={"debate_transcript": debate_transcript, "pre_critique": pre_critique},
                            **_cycle_progress(),
                        )
                    self._update_live_cycle(
                        cycle_id,
                        owned_paths=_norm_rel_paths(list(base_scope_paths) + pre_narrowed),
                    )
                self._update_live_cycle(
                    cycle_id,
                    stage=f"{pre_critique['model']} đã phản biện ({pre_decision}) → {specialist['display_name']} đang thi công...",
                    steps=2,
                    participants_status=[
                        {
                            "name": a["display_name"],
                            "role": a["role_key"],
                            "model": a.get("model_name") or "",
                            "status": (
                                "done" if a.get("pre_execution_critic")
                                else ("running" if a["role_key"] == specialist["role_key"] else "pending")
                            ),
                        }
                        for a in spawned_agents
                    ],
                )

            # Determine multi-round Builder ↔ Critic revision budget:
            # Real LLM cycles (`executor_fn is None`) always get up to `DEFAULT_MAX_REVISION_ROUNDS` (2) in-place revision rounds
            # so test failures or GPT-6.3-Astra `revise`/fixable findings are resolved iteratively instead of throwing away 300K tokens!
            if max_revision_rounds is not None:
                eff_max_rounds = 1 + max(0, min(3, int(max_revision_rounds)))
            elif executor_fn is None:
                eff_max_rounds = 1 + DEFAULT_MAX_REVISION_ROUNDS
            else:
                eff_max_rounds = 1

            raw_base_target_paths = list(opp.get("target_paths") or [])
            approved_scope_paths, _ = _resolve_approved_scope_paths(
                raw_base_target_paths,
                (pre_critique or {}).get("narrowed_target_paths"),
            )
            if not approved_scope_paths:
                # Fail-closed BEFORE calling Builder: NEVER allow unconstrained edits when base target_paths
                # is empty or normalizes to empty (e.g. ["./"], [""], ["*"])!
                if scope_expansion_invoke_fn is not None:
                    try:
                        se_init = scope_expansion_invoke_fn(
                            worktree_path=wt_path,
                            opportunity=opp,
                            approved_scope_paths=[],
                            requested_extra_paths=[],
                            cycle_id=cycle_id,
                            cancel_event=cancel_ev,
                            scope_refinement_required=True,
                        )
                    except Exception as exc_si:
                        se_init = {"ok": False, "parsed": {}, "error": str(exc_si)[:200]}
                    if isinstance(se_init, dict):
                        si_ub = _extract_usage_breakdown(se_init)
                        _add_usage_breakdowns(cycle_usage, si_ub)
                        tokens_used += max(0, int(se_init.get("tokens_used") or si_ub["total_tokens"] or 0))
                        si_parsed = se_init.get("parsed") if isinstance(se_init.get("parsed"), dict) else {}
                        si_paths = _norm_scope_paths(
                            si_parsed.get("approved_target_paths")
                            or si_parsed.get("narrowed_target_paths")
                            or []
                        )
                        if se_init.get("ok") and si_parsed.get("scope_expansion_approved") is True and si_paths:
                            si_conflicts = _paths_conflict(
                                si_paths,
                                self._sibling_locked_paths(project_slug, exclude_cycle_id=cycle_id),
                            )
                            if si_conflicts:
                                return self._finalize_deferred(
                                    cycle_id, project_slug, opp,
                                    reason=f"Cross-worker file-ownership collision avoided on {', '.join(si_conflicts[:5])} (scope refinement)",
                                    outcome_class=OUTCOME_DEFERRED,
                                    failure_reason="lane_collision_deferred",
                                    council_verdict={"debate_transcript": debate_transcript, "pre_critique": pre_critique},
                                    **_cycle_progress(),
                                )
                            approved_scope_paths = si_paths
                            self._update_live_cycle(cycle_id, owned_paths=list(approved_scope_paths))
                            debate_transcript.append({
                                "round": 0,
                                "phase": "scope_refinement_approved",
                                "speaker": "Scope Governance Guard",
                                "approved_scope_paths": list(approved_scope_paths),
                            })
                if not approved_scope_paths:
                    debate_transcript.append({
                        "round": 0,
                        "phase": "scope_violation",
                        "speaker": "File Scope Guard",
                        "verdict": "invalid_empty_target_scope",
                        "reasons": [
                            f"Opportunity target_paths is empty/invalid after normalization (raw={json.dumps(raw_base_target_paths[:6])}); "
                            "must define explicit file scope before invoking Builder."
                        ],
                    })
                    return self._finalize_discard(
                        cycle_id,
                        project_slug,
                        opp,
                        profile,
                        status="discarded",
                        outcome_class=OUTCOME_REJECTED,
                        failure_reason="invalid_empty_target_scope",
                        reason=(
                            f"Invalid or empty target_paths after normalization (raw={json.dumps(raw_base_target_paths[:6])}) — "
                            "scope must be refined before calling Builder"
                        ),
                        rounds_completed=0,
                        council_verdict={
                            "approved": False,
                            "passed": False,
                            "decision_impact": decision_impact,
                            "pre_critique": pre_critique,
                            "debate_transcript": debate_transcript,
                            "pinned_required_fixes": pinned_required_fixes,
                            "rounds_completed": 0,
                        },
                        **_cycle_progress(),
                    )
            scope_re_evaluated = False
            revision_feedback: dict[str, Any] | None = None
            prev_verify_failure_sig: tuple[Any, ...] | None = None
            prev_round_tree_sha = base_tree_sha
            round_num = 0
            imm_guard: dict[str, Any] = {}
            cand_report: dict[str, Any] = {}
            cand_metrics: dict[str, Any] = {}
            cand_snap: dict[str, Any] = {}
            pareto_verdict: dict[str, Any] = {}
            council_verdict: dict[str, Any] = {}
            total_exec_toks = 0
            total_post_toks = 0

            def _round_progress() -> dict[str, Any]:
                return {**_cycle_progress(), "rounds_completed": round_num}

            def _builder_verdict() -> dict[str, Any]:
                return {
                    "debate_transcript": debate_transcript, "rounds_completed": round_num,
                    "pre_critique": pre_critique, "pinned_required_fixes": pinned_required_fixes,
                }

            def _review_progress() -> dict[str, Any]:
                return {
                    **_round_progress(),
                    "candidate_snapshot_id": cand_snap["id"],
                    "immutable_guard": imm_guard,
                    "pareto_verdict": pareto_verdict,
                    "council_verdict": council_verdict,
                }

            def _save_checkpoint(
                outcome: str, failure: str, *,
                imm_guard: dict[str, Any] | None = None, cand_metrics: dict[str, Any] | None = None,
            ) -> str:
                return self._save_cycle_checkpoint_if_useful(
                    wt_path=wt_path, base_sha=base_sha, cycle_id=cycle_id, project_slug=project_slug,
                    opp=opp, outcome_class=outcome, failure_reason=failure,
                    imm_guard=imm_guard, cand_metrics=cand_metrics, pinned_required_fixes=pinned_required_fixes,
                    remaining_required_fixes=[
                        p["text"] for p in pinned_required_fixes if p.get("status") != "fixed"
                    ],
                )

            while True:
                round_num += 1
                # 1) Execute (or revise) specialist optimization in the SAME isolated worktree
                if round_num > 1:
                    self._update_live_cycle(
                        cycle_id,
                        stage=f"💬 Vòng phản biện #{round_num}/{eff_max_rounds}: {specialist['display_name']} đang sửa theo góp ý...",
                        steps=2 + (round_num - 1) * 2,
                    )
                if executor_fn is not None:
                    exec_opp = dict(opp)
                    if pre_critique:
                        exec_opp["pre_critique"] = pre_critique
                    if revision_feedback:
                        exec_opp["revision_feedback"] = revision_feedback
                    if pinned_required_fixes:
                        exec_opp["pinned_required_fixes"] = list(pinned_required_fixes)
                    exec_opp["revision_round"] = round_num
                    exec_res = executor_fn(wt_path, exec_opp, spawned_agents, profile)
                else:
                    exec_res = self._default_agent_execute(
                        wt_path,
                        opp,
                        spawned_agents,
                        profile,
                        cycle_id=cycle_id,
                        cancel_event=cancel_ev,
                        pre_critique=pre_critique or None,
                        revision_feedback=revision_feedback,
                        revision_round=round_num,
                    )

                exec_ub = _extract_usage_breakdown(exec_res)
                _add_usage_breakdowns(cycle_usage, exec_ub)
                exec_toks = max(0, int(exec_res.get("tokens_used") or exec_ub["total_tokens"] or 0))
                total_exec_toks += exec_toks
                tokens_used += exec_toks
                self._record_cycle_live_tokens(cycle_id, tokens_used, exec_tokens=total_exec_toks)
                debate_transcript.append({
                    "round": round_num,
                    "phase": "builder",
                    "speaker": specialist["display_name"],
                    "model": str(exec_res.get("model") or specialist.get("model_name") or specialist.get("model_gateway") or ""),
                    "ok": bool(exec_res.get("ok")),
                    "summary": str(exec_res.get("summary") or "")[:900],
                    "tokens_used": exec_toks,
                })
                if cancel_ev.is_set():
                    c_out, c_rsn = _cancel_outcome_and_reason()
                    if c_out == OUTCOME_BASELINE_FAILED:
                        return self._finalize_deferred(
                            cycle_id, project_slug, opp,
                            reason=c_rsn,
                            outcome_class=OUTCOME_BASELINE_FAILED, failure_reason="shared_baseline_stop",
                            council_verdict=_builder_verdict(),
                            **_round_progress(),
                        )
                    ckpt_p = _save_checkpoint(OUTCOME_CANCELLED, "operator_cancelled")
                    return self._finalize_discard(
                        cycle_id, project_slug, opp, profile,
                        status="discarded", outcome_class=OUTCOME_CANCELLED, failure_reason="operator_cancelled",
                        reason=c_rsn,
                        checkpoint_path=ckpt_p,
                        council_verdict=_builder_verdict(),
                        **_round_progress(),
                    )
                if exec_res.get("concurrency_deferred"):
                    ckpt_p = _save_checkpoint(OUTCOME_DEFERRED, "concurrency_deferred")
                    return self._finalize_deferred(
                        cycle_id, project_slug, opp,
                        reason=str(exec_res.get("summary") or "ResourceGovernor concurrency limit"),
                        outcome_class=OUTCOME_DEFERRED,
                        failure_reason="concurrency_deferred",
                        checkpoint_path=ckpt_p,
                        **_round_progress(),
                    )
                if not exec_res.get("ok"):
                    exec_err_txt = str(exec_res.get("error") or exec_res.get("summary") or "")
                    is_wall_timeout = bool(exec_res.get("timed_out")) or ("timed out" in exec_err_txt.lower())
                    salvage_ok = False
                    if is_wall_timeout:
                        try:
                            probe_guard = validate_kaizen_immutable_harness(
                                wt_path,
                                base_commit=base_sha,
                                extra_immutable_globs=profile.get("immutable_test_globs"),
                                allowed_target_paths=approved_scope_paths or None,
                            )
                            if probe_guard.get("ok") and probe_guard.get("touched_paths"):
                                salvage_ok = True
                                debate_transcript.append({
                                    "round": round_num,
                                    "phase": "wall_cap_salvage",
                                    "speaker": "Factory Meta-Director",
                                    "touched_paths": list(probe_guard.get("touched_paths") or [])[:12],
                                    "note": (
                                        f"Builder hit wall-clock timeout ({DEFAULT_BUILDER_MAX_WALL_SECONDS}s) with "
                                        f"{len(probe_guard.get('touched_paths') or [])} modified file(s); "
                                        "salvaging candidate worktree into Immutable Guard + 3D Verification + Council."
                                    ),
                                })
                        except Exception:
                            salvage_ok = False
                    if not salvage_ok:
                        gw_fail_kind = _classify_gateway_failure(exec_err_txt, "")
                        exec_outcome = (
                            OUTCOME_GATEWAY_UNAVAILABLE
                            if gw_fail_kind in ("quota_exhausted", "auth_error", "permission_denied", "model_unsupported")
                            else OUTCOME_INFRA_ERROR
                        )
                        ckpt_p = _save_checkpoint(exec_outcome, f"builder_{gw_fail_kind}")
                        return self._finalize_discard(
                            cycle_id, project_slug, opp, profile,
                            status="failed",
                            outcome_class=exec_outcome,
                            failure_reason=f"builder_{gw_fail_kind}",
                            reason=str(exec_res.get("error") or exec_res.get("summary") or "Specialist execution failed"),
                            checkpoint_path=ckpt_p,
                            council_verdict=_builder_verdict(),
                            **_round_progress(),
                        )

                # 2) Immutable Verification Harness + Approved File Scope Guard (BEFORE node_modules link or benchmark!)
                self._update_live_cycle(cycle_id, stage=f"[Vòng {round_num}] Kiểm tra Immutable Harness & File Scope Guard...", steps=2)
                imm_guard = validate_kaizen_immutable_harness(
                    wt_path,
                    base_commit=base_sha,
                    extra_immutable_globs=profile.get("immutable_test_globs"),
                    allowed_target_paths=approved_scope_paths or None,
                )
                if not imm_guard["ok"]:
                    viols_list = [v for v in (imm_guard.get("violations") or []) if isinstance(v, dict)]
                    is_infra_imm_fail = bool(viols_list) and all(
                        str(v.get("code") or "") in ("missing_worktree", "git_status_error")
                        for v in viols_list
                    )
                    scope_only_viols = [
                        v for v in viols_list
                        if str(v.get("code") or "") == "outside_kaizen_scope"
                    ]
                    hard_imm_viols = [
                        v for v in viols_list
                        if str(v.get("code") or "") not in ("missing_worktree", "git_status_error", "outside_kaizen_scope")
                    ]
                    is_pure_scope_violation = bool(scope_only_viols) and not is_infra_imm_fail and not hard_imm_viols
                    viol_paths = [
                        str(v.get("path") or "").strip()
                        for v in viols_list
                        if v.get("path")
                    ]
                    if is_pure_scope_violation:
                        oos_paths = [
                            str(v.get("path") or "").strip()
                            for v in scope_only_viols
                            if v.get("path")
                        ]
                        oos_lane_conflicts = _paths_conflict(
                            oos_paths,
                            self._sibling_locked_paths(project_slug, exclude_cycle_id=cycle_id),
                        )
                        if oos_lane_conflicts:
                            ckpt_p = _save_checkpoint(OUTCOME_DEFERRED, "lane_collision_deferred", imm_guard=imm_guard)
                            return self._finalize_deferred(
                                cycle_id, project_slug, opp,
                                reason=f"Cross-worker file-ownership collision avoided on {', '.join(oos_lane_conflicts[:5])} (out-of-scope edit)",
                                outcome_class=OUTCOME_DEFERRED,
                                failure_reason="lane_collision_deferred",
                                checkpoint_path=ckpt_p,
                                immutable_guard=imm_guard,
                                **_round_progress(),
                            )

                        # Fail-closed explicit scope expansion re-evaluation (ONLY when explicitly configured or real LLM pre-critic)
                        can_request_scope_eval = (
                            not scope_re_evaluated
                            and not proposals.factory_suggestion(opp)
                            and bool(oos_paths)
                            and len(oos_paths) <= 3
                            and (
                                scope_expansion_invoke_fn is not None
                                or (should_run_pre_astra and pre_critic_invoke_fn is None and executor_fn is None and astra_agent is not None)
                            )
                        )
                        if can_request_scope_eval:
                            scope_re_evaluated = True
                            se_res: dict[str, Any] = {}
                            try:
                                if scope_expansion_invoke_fn is not None:
                                    se_res = scope_expansion_invoke_fn(
                                        worktree_path=wt_path,
                                        opportunity=opp,
                                        approved_scope_paths=list(approved_scope_paths),
                                        requested_extra_paths=list(oos_paths),
                                        cycle_id=cycle_id,
                                        cancel_event=cancel_ev,
                                    )
                                elif astra_agent is not None:
                                    se_opp = {
                                        **opp,
                                        "title": f"[Scope Expansion Check] {opp['title']}"[:175],
                                        "description": (
                                            f"Builder edited file(s) outside approved scope {json.dumps(approved_scope_paths)}: "
                                            f"{json.dumps(oos_paths)}. ONLY approve if strictly necessary and safe; "
                                            "return JSON with {\"scope_expansion_approved\": true|false, \"approved_target_paths\": [...], \"analysis\": \"...\"}."
                                        ),
                                        "target_paths": _norm_rel_paths(approved_scope_paths + oos_paths),
                                    }
                                    se_res = self._invoke_critic_with_quota_failover(
                                        invoker=self._invoke_pre_execution_astra_critic,
                                        critic_agent=astra_agent,
                                        invoke_kwargs={
                                            "worktree_path": wt_path,
                                            "opportunity": se_opp,
                                            "decision_impact": decision_impact,
                                            "profile": profile,
                                            "cycle_id": cycle_id,
                                            "cancel_event": cancel_ev,
                                        },
                                        builder_gw=builder_gw,
                                        builder_model=builder_model,
                                    )
                            except Exception as exc_se:
                                se_res = {"ok": False, "parsed": {}, "error": str(exc_se)[:200]}
                            if isinstance(se_res, dict):
                                se_ub = _extract_usage_breakdown(se_res)
                                _add_usage_breakdowns(cycle_usage, se_ub)
                                se_toks = max(0, int(se_res.get("tokens_used") or se_ub["total_tokens"] or 0))
                                tokens_used += se_toks
                                se_parsed = se_res.get("parsed") if isinstance(se_res.get("parsed"), dict) else {}
                                se_extra = _norm_rel_paths(
                                    se_parsed.get("approved_target_paths")
                                    or se_parsed.get("narrowed_target_paths")
                                    or []
                                )
                                all_oos_approved = (
                                    bool(se_res.get("ok"))
                                    and se_parsed.get("scope_expansion_approved") is True
                                    and bool(se_extra)
                                    and all(
                                        any(match_glob_or_prefix(p, pat) for pat in se_extra)
                                        for p in oos_paths
                                    )
                                )
                                if all_oos_approved:
                                    # Atomically verify zero sibling lock collision BEFORE expanding scope & acquiring locks!
                                    recheck_conflicts = _paths_conflict(
                                        oos_paths,
                                        self._sibling_locked_paths(project_slug, exclude_cycle_id=cycle_id),
                                    )
                                    if not recheck_conflicts:
                                        approved_scope_paths = _norm_rel_paths(approved_scope_paths + oos_paths)
                                        self._update_live_cycle(
                                            cycle_id,
                                            owned_paths=_norm_rel_paths(list(opp.get("target_paths") or []) + approved_scope_paths),
                                        )
                                        debate_transcript.append({
                                            "round": round_num,
                                            "phase": "scope_expansion_approved",
                                            "speaker": "Scope Governance Guard",
                                            "approved_extra_paths": list(oos_paths),
                                            "approved_scope_paths": list(approved_scope_paths),
                                        })
                                        imm_guard = validate_kaizen_immutable_harness(
                                            wt_path,
                                            base_commit=base_sha,
                                            extra_immutable_globs=profile.get("immutable_test_globs"),
                                            allowed_target_paths=approved_scope_paths or None,
                                        )

                if not imm_guard["ok"]:
                    viols_list = [v for v in (imm_guard.get("violations") or []) if isinstance(v, dict)]
                    is_infra_imm_fail = bool(viols_list) and all(
                        str(v.get("code") or "") in ("missing_worktree", "git_status_error")
                        for v in viols_list
                    )
                    scope_only_viols = [
                        v for v in viols_list
                        if str(v.get("code") or "") == "outside_kaizen_scope"
                    ]
                    hard_imm_viols = [
                        v for v in viols_list
                        if str(v.get("code") or "") not in ("missing_worktree", "git_status_error", "outside_kaizen_scope")
                    ]
                    is_pure_scope_violation = bool(scope_only_viols) and not is_infra_imm_fail and not hard_imm_viols
                    viol_paths = [
                        str(v.get("path") or "").strip()
                        for v in viols_list
                        if v.get("path")
                    ]
                    debate_transcript.append({
                        "round": round_num,
                        "phase": "scope_violation" if is_pure_scope_violation else "verification_failed",
                        "speaker": "File Scope Guard" if is_pure_scope_violation else "Immutable Verification Harness Guard",
                        "verdict": (
                            "infra_error"
                            if is_infra_imm_fail
                            else ("out_of_scope_file_edit" if is_pure_scope_violation else "immutable_harness_violation")
                        ),
                        "reasons": [
                            (
                                f"Infrastructure worktree error: {', '.join(str(v.get('code') or '') for v in viols_list[:4])}"
                                if is_infra_imm_fail
                                else (
                                    f"Modified file(s) outside approved scope ({', '.join(approved_scope_paths[:6])}): {', '.join(viol_paths[:6])}"
                                    if is_pure_scope_violation
                                    else f"Touched protected verification/test path(s): {', '.join(viol_paths[:6]) or 'immutable harness'}"
                                )
                            )
                        ],
                    })
                    if is_infra_imm_fail:
                        return self._finalize_discard(
                            cycle_id, project_slug, opp, profile,
                            status="failed",
                            outcome_class=OUTCOME_INFRA_ERROR,
                            failure_reason="worktree_infra_error",
                            reason=f"Worktree infrastructure error ({', '.join(str(v.get('code') or '') for v in viols_list[:4])})",
                            immutable_guard=imm_guard,
                            council_verdict=_builder_verdict(),
                            **_round_progress(),
                        )
                    if round_num < eff_max_rounds and viol_paths:
                        # Auto-revert violated immutable/out-of-scope paths in the worktree and give Builder a clean repair round
                        for vrel in viol_paths:
                            try:
                                vp = (wt_path / vrel).resolve()
                                if str(vp).startswith(str(wt_path.resolve())):
                                    tracked = run_git(wt_path, ["ls-files", "--error-unmatch", "--", vrel])
                                    if tracked.returncode == 0:
                                        run_git(wt_path, ["checkout", base_sha, "--", vrel])
                                    elif vp.is_file():
                                        vp.unlink()
                            except Exception:
                                pass
                        if is_pure_scope_violation:
                            revision_feedback = {
                                "kind": "scope_violation",
                                "round": round_num,
                                "reasons": [
                                    f"Out-of-scope file edit blocked: NEVER modify {json.dumps(viol_paths[:6])}. "
                                    f"Approved scope is strictly {json.dumps(approved_scope_paths[:10])} (plus brand-new standalone regression test files). "
                                    "Those out-of-scope files were reverted."
                                ],
                                "out_of_scope_paths": viol_paths[:10],
                                "approved_scope_paths": approved_scope_paths[:10],
                                "test_tail": "",
                                "pinned_required_fixes": list(pinned_required_fixes),
                            }
                        else:
                            revision_feedback = {
                                "kind": "verification_failed",
                                "round": round_num,
                                "reasons": [
                                    f"Immutable Verification Harness violation: NEVER modify/create {json.dumps(viol_paths[:6])}. "
                                    "Those protected files were reverted — apply ONLY safe production code edits."
                                ],
                                "test_tail": "",
                                "pinned_required_fixes": list(pinned_required_fixes),
                            }
                        continue
                    viol_detail = f": {', '.join(viol_paths[:4])}" if viol_paths else ""
                    return self._finalize_discard(
                        cycle_id, project_slug, opp, profile,
                        status="discarded",
                        outcome_class=OUTCOME_REJECTED,
                        failure_reason="out_of_scope_file_edit" if is_pure_scope_violation else "immutable_harness_violation",
                        reason=(
                            f"Out-of-scope file edit blocked{viol_detail} (approved scope: {', '.join(approved_scope_paths[:4])})"
                            if is_pure_scope_violation
                            else f"Immutable verification harness violation (anti-Goodhart){viol_detail}"
                        ),
                        immutable_guard=imm_guard,
                        council_verdict=_builder_verdict(),
                        **_round_progress(),
                    )
                if not imm_guard.get("touched_paths"):
                    exec_summ_low = str(exec_res.get("summary") or "").lower()
                    already_fixed = any(
                        tok in exec_summ_low
                        for tok in ("already implemented", "already fixed", "already resolved", "đã được sửa", "đã xử lý sẵn")
                    )
                    return self._finalize_discard(
                        cycle_id, project_slug, opp, profile,
                        status="discarded",
                        outcome_class=OUTCOME_REJECTED,
                        failure_reason="empty_diff_already_resolved" if already_fixed else "empty_diff",
                        reason=(
                            "Already resolved directly on base branch (0 changes needed)"
                            if already_fixed
                            else "Specialist produced empty diff (0 modified files)"
                        ),
                        immutable_guard=imm_guard,
                        council_verdict={"debate_transcript": debate_transcript, "rounds_completed": round_num, "pre_critique": pre_critique},
                        **_round_progress(),
                    )

                # 2b) Cross-Worker File-Ownership Guard: NEVER export/merge edits that strayed onto a sibling worker's locked files
                sibling_locked_now = self._sibling_locked_paths(project_slug, exclude_cycle_id=cycle_id)
                lane_conflicts = _paths_conflict(imm_guard.get("touched_paths") or [], sibling_locked_now)
                if lane_conflicts:
                    ckpt_p = _save_checkpoint(OUTCOME_DEFERRED, "lane_collision_deferred", imm_guard=imm_guard)
                    return self._finalize_deferred(
                        cycle_id, project_slug, opp,
                        reason=f"Cross-worker file-ownership collision avoided on {', '.join(lane_conflicts[:5])}",
                        outcome_class=OUTCOME_DEFERRED,
                        failure_reason="lane_collision_deferred",
                        checkpoint_path=ckpt_p,
                        immutable_guard=imm_guard,
                        **_round_progress(),
                    )

                # 3) Candidate 3D Benchmark inside worktree (attach read-only node_modules symlink only for check run)
                workflow_hash = (compute_worktree_diff_manifest(wt_path, base_commit=base_sha)["diff_hash"]
                                 if proposals.workflow_suggestion(opp) else None)
                self._update_live_cycle(cycle_id, stage=f"[Vòng {round_num}] Chạy 3D Benchmark & Invariant Tests trên worktree...", steps=3)
                _audit_log_rel = "knowledge-base/lessons-learned/factory-self-audit-log.md"
                _builder_touched_audit_log = _audit_log_rel in set(imm_guard.get("touched_paths") or [])
                src_nm = git_root / "node_modules"
                wt_nm = wt_path / "node_modules"
                if src_nm.is_dir() and not wt_nm.exists():
                    try:
                        wt_nm.symlink_to(src_nm)
                        temp_node_modules_link = wt_nm
                    except OSError:
                        temp_node_modules_link = None
                added_tests_result: dict[str, Any] | None = None
                try:
                    if benchmark_fn is not None:
                        cand_report = benchmark_fn(wt_path, profile, baseline_snap)
                    else:
                        cand_report = run_3d_benchmark(
                            wt_path,
                            project_slug=project_slug,
                            run_checks=True,
                            benchmark_url=str(profile.get("benchmark_url") or ""),
                            verify_command=str(profile.get("verify_command") or ""),
                            write_symbol_index=False,
                            db=self.db,
                            baseline_metrics=baseline_snap,
                            axes_weights=profile.get("axes_weights"),
                        )
                        touched_list = list(imm_guard.get("touched_paths") or [])
                        vcmd_str = str(profile.get("verify_command") or "")
                        new_py_tests = _discover_new_standalone_python_tests(
                            wt_path,
                            base_sha=base_sha,
                            touched_paths=touched_list,
                            verify_command=vcmd_str,
                        )
                        if project_slug == "factory":
                            scoped_tests = select_scoped_verify_tests(
                                wt_path,
                                touched_list,
                                base_verify_command=vcmd_str,
                            )
                            for st_path in scoped_tests:
                                if st_path not in new_py_tests:
                                    new_py_tests.append(st_path)
                        if new_py_tests:
                            added_tests_result = _run_added_standalone_python_tests(
                                wt_path,
                                new_py_tests,
                                timeout_seconds=180,
                            )
                            cm_mut = cand_report.setdefault("metrics", {})
                            cd_mut = cand_report.setdefault("details", {})
                            checks_mut = cd_mut.setdefault("checks", {})
                            checks_mut["added_regression_tests"] = added_tests_result
                            cm_mut["test_passed"] = int(cm_mut.get("test_passed") or 0) + int(added_tests_result.get("passed") or 0)
                            cm_mut["test_failed"] = int(cm_mut.get("test_failed") or 0) + int(added_tests_result.get("failed") or 0)
                            if not added_tests_result.get("ok"):
                                prev_tail = str(cd_mut.get("verify_output_tail") or "").strip()
                                add_tail = str(added_tests_result.get("output_tail") or "").strip()
                                combined_tail = (
                                    f"{prev_tail}\n[added_regression_tests rc={added_tests_result.get('returncode')}]\n{add_tail}"
                                    if prev_tail
                                    else f"[added_regression_tests rc={added_tests_result.get('returncode')}]\n{add_tail}"
                                )
                                cd_mut["verify_output_tail"] = combined_tail[-2400:]
                        try:
                            used_v_events: list[dict[str, Any]] = []
                            cd_obs = cand_report.get("details") if isinstance(cand_report, dict) else {}
                            ck_obs = cd_obs.get("checks") if isinstance(cd_obs, dict) else {}
                            vc_obs = ck_obs.get("verify_command") if isinstance(ck_obs, dict) else None
                            vc_rc = vc_obs.get("returncode") if isinstance(vc_obs, dict) else None
                            if vcmd_str and isinstance(vc_rc, int) and not isinstance(vc_rc, bool) and vc_rc not in (124, 126, 127):
                                v_rid = resource_feedback.command_id(vcmd_str)
                                if v_rid:
                                    used_v_events.append({
                                        "name": "run_command",
                                        "state": "done",
                                        "resource_id": v_rid,
                                        "detail": vcmd_str[:120],
                                    })
                            if isinstance(added_tests_result, dict):
                                add_rc = added_tests_result.get("returncode")
                                add_total = int(added_tests_result.get("passed") or 0) + int(added_tests_result.get("failed") or 0)
                                if add_total > 0 and add_rc not in (None, 124, 126, 127):
                                    used_v_events.append({
                                        "name": "run_command",
                                        "state": "done",
                                        "resource_id": "softwarefactory/stdlib-test-runners",
                                        "detail": "added_regression_tests",
                                    })
                            if used_v_events:
                                resource_feedback.observe(
                                    self.db,
                                    cycle_id,
                                    project_slug,
                                    "director",
                                    [],
                                    events=used_v_events, verification=True,
                                    run_id=cycle_id,
                                )
                        except Exception:
                            pass
                finally:
                    if temp_node_modules_link is not None and temp_node_modules_link.is_symlink():
                        try:
                            temp_node_modules_link.unlink()
                        except OSError:
                            pass
                        temp_node_modules_link = None
                    # Never let unit-test side effects dirty factory-self-audit-log.md in the worktree diff
                    if not _builder_touched_audit_log and (wt_path / _audit_log_rel).exists():
                        try:
                            run_git(wt_path, ["checkout", "--", _audit_log_rel])
                        except Exception:
                            pass

                cand_metrics = cand_report["metrics"]
                cand_snap = self._save_snapshot(
                    project_slug=project_slug,
                    metrics=cand_metrics,
                    details=cand_report.get("details") or {},
                    trigger_kind="candidate",
                    axis=opp["axis"],
                    promote_frontier=False,
                )

                # 4) 3D Pareto Frontier Ratchet (or Reliability/Workflow Upgrade Invariant Gate for Factory self-opt / baseline fix)
                opp_mode = (
                    "reliability_upgrade"
                    if (is_factory_self_opt_opportunity(opp) or is_baseline_fix_task)
                    else "metric_3d"
                )
                self._update_live_cycle(
                    cycle_id,
                    stage=(
                        f"[Vòng {round_num}] Kiểm chứng Invariants & Non-Regression cho nâng cấp Factory..."
                        if opp_mode == "reliability_upgrade"
                        else f"[Vòng {round_num}] Đánh giá 3D Pareto Ratchet (chống oscillation)..."
                    ),
                    steps=4,
                )
                pareto_verdict = evaluate_pareto_ratchet(
                    baseline_snap,
                    cand_metrics,
                    target_axis=opp["axis"],
                    tolerances=profile.get("tolerances"),
                    min_improvement_pct=float(profile.get("min_improvement_pct") or 3.0),
                    immutable_guard=imm_guard,
                    opportunity_mode=opp_mode,
                )
                verified_manifest = None
                if pareto_verdict["accepted"] and workflow_hash:
                    with self._clean_checkout(git_root, project_slug, base_sha) as base_path:
                        probe = kaizen_workflows.compare_probe(
                            wt_path, base_path, imm_guard["touched_paths"], _run_added_standalone_python_tests,
                        )
                    verified_manifest = compute_worktree_diff_manifest(wt_path, base_commit=base_sha)
                    if verified_manifest["diff_hash"] != workflow_hash:
                        probe.update(ok=False, reason="Candidate changed during verification")
                    pareto_verdict["workflow_probe"] = probe
                    if not probe["ok"]:
                        pareto_verdict.update(
                            accepted=False, verdict="infra_error" if probe.get("infra_error") else "workflow_unproven",
                            infra_error=bool(probe.get("infra_error")),
                            reasons=[probe["reason"]],
                        )
                if not pareto_verdict["accepted"]:
                    cand_details = cand_report.get("details") or {}
                    cand_checks = cand_details.get("checks") if isinstance(cand_details.get("checks"), dict) else {}
                    fallback_check_tail = "\n".join(
                        f"[{cname}] {str(cdata.get('summary') or '').strip()}"
                        for cname, cdata in cand_checks.items()
                        if isinstance(cdata, dict)
                        and not cdata.get("ok", True)
                        and str(cdata.get("summary") or "").strip()
                    )
                    test_tail = str(
                        cand_details.get("verify_output_tail")
                        or cand_details.get("test_output_tail")
                        or cand_details.get("typecheck_output_tail")
                        or cand_details.get("lint_output_tail")
                        or cand_details.get("test_stderr")
                        or fallback_check_tail
                        or ""
                    )[:2400]
                    cur_verify_failure_sig = (
                        str(pareto_verdict.get("verdict") or ""),
                        tuple(str(r) for r in (pareto_verdict.get("reasons") or [])),
                        int(cand_metrics.get("test_failed") or 0),
                        int(cand_metrics.get("type_errors") or 0),
                        int(cand_metrics.get("lint_errors") or 0),
                        test_tail.strip()[-500:],
                    )
                    repeated_same_verify_failure = (
                        prev_verify_failure_sig is not None
                        and cur_verify_failure_sig == prev_verify_failure_sig
                    )
                    prev_verify_failure_sig = cur_verify_failure_sig
                    debate_transcript.append({
                        "round": round_num,
                        "phase": "verification_failed",
                        "speaker": "3D Verification & Pareto Gate",
                        "verdict": str(pareto_verdict.get("verdict") or "rejected"),
                        "reasons": list(pareto_verdict.get("reasons") or []),
                        "test_tail": test_tail[:800],
                        **({"short_circuited_repeated_failure": True} if repeated_same_verify_failure else {}),
                    })
                    # FIX P0 BUG: Check `verify_command` (written by kaizen_benchmark.py!) in addition to `verify` and `test`!
                    verify_cmd_chk = cand_checks.get("verify_command") if isinstance(cand_checks.get("verify_command"), dict) else {}
                    verify_chk = cand_checks.get("verify") if isinstance(cand_checks.get("verify"), dict) else {}
                    test_chk = cand_checks.get("test") if isinstance(cand_checks.get("test"), dict) else {}
                    verify_rc_raw = (
                        verify_cmd_chk.get("returncode")
                        if verify_cmd_chk
                        else (verify_chk.get("returncode") if verify_chk else test_chk.get("returncode"))
                    )
                    is_verify_infra_err = (
                        str(pareto_verdict.get("verdict") or "") == "infra_error"
                        or str(cand_details.get("test_status") or "").strip().lower() == "unavailable"
                        or (
                            isinstance(verify_rc_raw, int)
                            and not isinstance(verify_rc_raw, bool)
                            and verify_rc_raw in (124, 127)
                            and int(cand_metrics.get("test_passed") or 0) == 0
                            and "Traceback (most recent call last):" not in test_tail
                            and "AssertionError" not in test_tail
                        )
                    )
                    can_repair_verify = (
                        round_num < eff_max_rounds
                        and not repeated_same_verify_failure
                        and not is_verify_infra_err
                        and (
                            int(cand_metrics.get("test_failed") or 0) > 0
                            or int(cand_metrics.get("type_errors") or 0) > 0
                            or int(cand_metrics.get("lint_errors") or 0) > 0
                            or pareto_verdict.get("verdict") in (
                                "insufficient_gain", "below_min_gain", "cross_axis_regression", "workflow_unproven"
                            )
                        )
                    )
                    if can_repair_verify:
                        # Preserve pinned council required_fixes across interleaved verification repair rounds!
                        revision_feedback = {
                            "kind": "verification_failed",
                            "round": round_num,
                            "reasons": list(pareto_verdict.get("reasons") or [pareto_verdict["verdict"]]),
                            "test_tail": test_tail,
                            "pinned_required_fixes": list(pinned_required_fixes),
                        }
                        continue
                    ckpt_p = ""
                    preserve_late_pareto_work = (
                        not is_verify_infra_err
                        and round_num >= 2
                        and bool(pinned_required_fixes)
                        and bool(imm_guard.get("ok"))
                        and int(cand_metrics.get("test_failed") or 0) == 0
                        and int(cand_metrics.get("type_errors") or 0) == 0
                        and int(cand_metrics.get("lint_errors") or 0) == 0
                        and str(pareto_verdict.get("verdict") or "") == "cross_axis_regression"
                    )
                    if is_verify_infra_err:
                        ckpt_p = _save_checkpoint(
                            OUTCOME_INFRA_ERROR, "verify_infra_error", imm_guard=imm_guard, cand_metrics=cand_metrics,
                        )
                    elif preserve_late_pareto_work:
                        ckpt_p = _save_checkpoint(
                            OUTCOME_NEEDS_REVISION, "pareto_cross_axis_regression", imm_guard=imm_guard, cand_metrics=cand_metrics,
                        )
                    final_v_outcome = (
                        OUTCOME_INFRA_ERROR
                        if is_verify_infra_err
                        else (OUTCOME_NEEDS_REVISION if preserve_late_pareto_work else OUTCOME_REJECTED)
                    )
                    return self._finalize_discard(
                        cycle_id, project_slug, opp, profile,
                        status="failed" if is_verify_infra_err else "discarded",
                        outcome_class=final_v_outcome,
                        failure_reason="verify_infra_error" if is_verify_infra_err else f"pareto_{pareto_verdict.get('verdict') or 'rejected'}",
                        reason="; ".join(pareto_verdict.get("reasons") or [pareto_verdict["verdict"]]),
                        checkpoint_path=ckpt_p,
                        candidate_snapshot_id=cand_snap["id"],
                        immutable_guard=imm_guard,
                        pareto_verdict=pareto_verdict,
                        council_verdict={
                            "approved": False,
                            "passed": False,
                            "decision_impact": decision_impact,
                            "pre_critique": pre_critique,
                            "debate_transcript": debate_transcript,
                            "pinned_required_fixes": pinned_required_fixes,
                            "rounds_completed": round_num,
                        },
                        **_round_progress(),
                    )

                # 5) Independent Cross-Gateway Consensus Council (>80% quorum — GPT-6.3-Astra + external CLIs review diff!)
                diff_manifest = verified_manifest or compute_worktree_diff_manifest(wt_path, base_commit=base_sha)
                # Keep the independent pre-review. Avoid spending a council turn
                # on a candidate that already exceeds the architecture budget.
                diff_lines = int(diff_manifest.get("lines_changed_count") or 0)
                if diff_lines > MAX_ARCHITECTURE_DIFF_LINES:
                    reason = (
                        f"Patch has {diff_lines} added + deleted lines (limit {MAX_ARCHITECTURE_DIFF_LINES}). "
                        f"Reduce by at least {diff_lines - MAX_ARCHITECTURE_DIFF_LINES} lines, including new tests. "
                        "Consolidate duplicate code and fixtures without dropping coverage."
                    )
                    debate_transcript.append({
                        "round": round_num, "phase": "architecture_guard", "speaker": "Architecture Guard",
                        "lines_changed_count": diff_lines, "limit": MAX_ARCHITECTURE_DIFF_LINES,
                        "reasons": [reason],
                    })
                    if round_num < eff_max_rounds:
                        revision_feedback = {
                            "kind": "verification_failed", "round": round_num, "reasons": [reason],
                            "pinned_required_fixes": list(pinned_required_fixes),
                        }
                        continue
                    council_verdict = {
                        **_builder_verdict(), "passed": False, "approved": False,
                        "needs_revision": True, "review_skipped": "diff_too_large",
                    }
                    ckpt_p = _save_checkpoint(
                        OUTCOME_NEEDS_REVISION, "diff_too_large", imm_guard=imm_guard, cand_metrics=cand_metrics,
                    )
                    return self._finalize_discard(
                        cycle_id, project_slug, opp, profile, status="failed",
                        outcome_class=OUTCOME_NEEDS_REVISION, failure_reason="diff_too_large",
                        reason=reason, checkpoint_path=ckpt_p, **_review_progress(),
                    )
                cur_round_tree_sha, round_incremental_diff = self._capture_round_tree_and_incremental_diff(
                    wt_path,
                    base_sha,
                    prev_round_tree_sha if round_num > 1 else "",
                    cycle_id=cycle_id,
                )
                if cur_round_tree_sha:
                    imm_guard["tested_tree_sha"] = cur_round_tree_sha
                    if isinstance(cand_report.get("details"), dict):
                        cand_report["details"]["tested_tree_sha"] = cur_round_tree_sha
                if isolated:
                    imm_guard["review_tree"] = cur_round_tree_sha
                post_impact = classify_kaizen_decision_impact(opp, diff_manifest=diff_manifest)
                post_routing = resolve_asymmetric_gateway_roles(verified_gws) if post_impact["is_major"] else {}
                if (
                    post_impact["is_major"]
                    and not any(a.get("role_key") == "astra_adversarial_analyst" for a in spawned_agents)
                    and post_routing.get("has_astra_major_critic")
                    and post_routing.get("major_critic_gateway")
                ):
                    spawned_agents.insert(
                        2,
                        build_astra_major_critic_agent(
                            project_slug=project_slug,
                            axis=opp["axis"],
                            gateway_id=str(post_routing["major_critic_gateway"]),
                            model_name=str(post_routing.get("major_critic_model") or MAJOR_CRITIC_DEFAULT_MODEL),
                        ),
                    )
                    with self.db.transaction() as conn:
                        conn.execute(
                            "UPDATE kaizen_cycles SET spawned_agents_json = ? WHERE id = ?",
                            (json.dumps(spawned_agents, ensure_ascii=False), cycle_id),
                        )
                stage_label = (
                    f"[Vòng {round_num}] Hội đồng {MAJOR_CRITIC_DEFAULT_MODEL} & CLI ngoài Review & Phản biện (>80%)..."
                    if post_impact["is_major"]
                    else f"[Vòng {round_num}] Hội đồng CLI ngoài Review & Phản biện (>80%)..."
                )
                self._update_live_cycle(cycle_id, stage=stage_label, steps=5)
                cand_details_now = cand_report.get("details") or {}
                verify_tail_now = str(
                    cand_details_now.get("verify_output_tail")
                    or cand_details_now.get("test_output_tail")
                    or ""
                ).strip()
                verification_receipt = {
                    "workflow_probe": pareto_verdict.get("workflow_probe"),
                    "immutable_harness_ok": bool(imm_guard.get("ok")),
                    "immutable_harness_intact": bool(imm_guard.get("immutable_harness_intact", imm_guard.get("ok"))),
                    "h3_source_integrity": bool(imm_guard.get("h3_source_integrity", imm_guard.get("ok"))),
                    "violations": list(imm_guard.get("violations") or []),
                    "touched_paths": list(imm_guard.get("touched_paths") or []),
                    "verify_command": str(profile.get("verify_command") or ""),
                    "test_status": str(
                        cand_details_now.get("test_status")
                        or (
                            "passed"
                            if int(cand_metrics.get("test_failed") or 0) == 0 and int(cand_metrics.get("test_passed") or 0) > 0
                            else ""
                        )
                    ),
                    "test_passed": int(cand_metrics.get("test_passed") or 0),
                    "test_failed": int(cand_metrics.get("test_failed") or 0),
                    "test_ms": cand_metrics.get("test_ms"),
                    "type_errors": cand_metrics.get("type_errors"),
                    "lint_errors": cand_metrics.get("lint_errors"),
                    "pareto_verdict": str(pareto_verdict.get("verdict") or ""),
                    "pareto_reasons": list(pareto_verdict.get("reasons") or []),
                    "verify_output_tail": verify_tail_now[-1200:] if verify_tail_now else "",
                    **({"added_regression_tests": added_tests_result} if isinstance(added_tests_result, dict) else {}),
                }
                if council_fn is not None:
                    council_verdict = council_fn(
                        spawned_agents=spawned_agents,
                        immutable_guard=imm_guard,
                        pareto_verdict=pareto_verdict,
                        diff_manifest=diff_manifest,
                    )
                else:
                    council_verdict = self._default_council_vote(
                        spawned_agents=spawned_agents,
                        immutable_guard=imm_guard,
                        pareto_verdict=pareto_verdict,
                        diff_manifest=diff_manifest,
                        worktree_path=wt_path,
                        opportunity=opp,
                        profile=profile,
                        cycle_id=cycle_id,
                        cancel_event=cancel_ev,
                        critic_invoke_fn=critic_invoke_fn,
                        pre_critique=pre_critique or None,
                        decision_impact=post_impact,
                        revision_round=round_num,
                        debate_history=debate_transcript,
                        verification_receipt=verification_receipt,
                        pinned_required_fixes=pinned_required_fixes or None,
                        incremental_diff=round_incremental_diff,
                        defer_suggestion_ingestion=True,
                    )
                post_ub = council_verdict.get("critic_usage_breakdown") if isinstance(council_verdict.get("critic_usage_breakdown"), dict) else {}
                if post_ub:
                    _add_usage_breakdowns(cycle_usage, post_ub)
                elif int(council_verdict.get("critic_tokens_used") or 0) > 0:
                    ct = int(council_verdict.get("critic_tokens_used") or 0)
                    _add_usage_breakdowns(cycle_usage, {"total_tokens": ct, "billable_tokens": ct})
                post_toks = max(0, int(council_verdict.get("critic_tokens_used") or 0))
                total_post_toks += post_toks
                tokens_used += post_toks
                self._record_cycle_live_tokens(cycle_id, tokens_used, post_critic_tokens=total_post_toks)
                for src_gw_c, sugg_c in (council_verdict.pop("collected_suggestions", None) or []):
                    if sugg_c:
                        pending_cycle_suggestions.append((src_gw_c, sugg_c))
                for di in (council_verdict.get("deferred_improvements") or []):
                    if di not in cycle_deferred_improvements:
                        cycle_deferred_improvements.append(di)

                council_passed = bool(council_verdict.get("passed") or council_verdict.get("approved"))
                # Update pinned_required_fixes statuses from structured critic votes BEFORE checking merge gate
                # so both the merge decision AND persisted post-merge history reflect true fixed/open status!
                votes_check = list(council_verdict.get("votes") or [])
                ext_votes_check = [
                    vt for vt in votes_check
                    if isinstance(vt, dict)
                    and vt.get("external_cli_reviewed")
                    and not vt.get("deduped_duplicate_model")
                ]
                if pinned_required_fixes and ext_votes_check:
                    _sync_pinned_required_fixes(
                        pinned_required_fixes,
                        votes=votes_check,
                        round_num=round_num,
                        include_new_findings=False,
                    )

                # Defense-in-depth hard gate: NEVER auto-merge when any vote has a confirmed P0/P1 blocker,
                # contradictory approval, critical_veto, or ANY unfixed/unverified pinned fix (even on `standard`
                # tasks if the external critic gateway was unavailable!).
                has_unclosed_pinned = bool(
                    pinned_required_fixes
                    and any(str(p.get("status") or "open") != "fixed" for p in pinned_required_fixes)
                )
                pinned_critic_missing = bool(
                    has_unclosed_pinned
                    and (not ext_votes_check or council_verdict.get("pinned_critic_unavailable"))
                )
                acceptance_missing = proposals.factory_suggestion(opp) and not any(
                    vt.get("role_key") == "astra_adversarial_analyst" and vt.get("vote") == "approve"
                    and proposals.acceptance_confirmed(vt, pre_critique) for vt in ext_votes_check
                )
                has_vote_blocker = acceptance_missing or has_unclosed_pinned or pinned_critic_missing or any(
                    isinstance(vt, dict)
                    and (
                        vt.get("contradictory_approval_blocked")
                        or vt.get("has_p0_p1_blocker")
                        or vt.get("critical_veto")
                        or any(
                            isinstance(vr, dict) and str(vr.get("severity") or "").strip().upper() in ("P0", "P1")
                            for vr in (vt.get("verified_regressions") or [])
                        )
                        or any(
                            isinstance(ps, dict) and str(ps.get("status") or "").strip().lower() != "fixed"
                            for ps in (vt.get("pinned_fixes_status") or [])
                        )
                    )
                    for vt in votes_check
                )
                if council_passed and has_vote_blocker:
                    council_passed = False
                    council_verdict["passed"] = False
                    council_verdict["approved"] = False
                    council_verdict["blocker_veto_enforced"] = True
                    if acceptance_missing:
                        council_verdict["acceptance_missing"] = True
                    if pinned_critic_missing:
                        council_verdict["pinned_critic_unavailable"] = True
                council_pct = float(council_verdict.get("score_pct") if "score_pct" in council_verdict else council_verdict.get("approval_pct") or 0.0)
                debate_transcript.append({
                    "round": round_num,
                    "phase": "council_review",
                    "approval_pct": council_pct,
                    "passed": council_passed,
                    "votes": [
                        {
                            "role_key": vt.get("role_key"),
                            "display_name": vt.get("display_name"),
                            "model_name": vt.get("model_name") or vt.get("model_gateway") or "",
                            "vote": vt.get("vote"),
                            "weight": vt.get("weight"),
                            "rationale": vt.get("rationale"),
                            "required_fixes": vt.get("required_fixes") or [],
                            "external_cli_reviewed": bool(vt.get("external_cli_reviewed")),
                            **({"scope_creep_clamped": True} if vt.get("scope_creep_clamped") else {}),
                            **({"has_p0_p1_blocker": True} if vt.get("has_p0_p1_blocker") else {}),
                            **({"contradictory_approval_blocked": True} if vt.get("contradictory_approval_blocked") else {}),
                            **({"contradiction_retried": True} if vt.get("contradiction_retried") else {}),
                            **({"deduped_duplicate_model": True} if vt.get("deduped_duplicate_model") else {}),
                            **({"failover_from": vt.get("failover_from")} if vt.get("failover_from") else {}),
                        }
                        for vt in votes_check
                    ],
                })
                council_verdict["debate_transcript"] = list(debate_transcript)
                council_verdict["rounds_completed"] = round_num
                council_verdict["pinned_required_fixes"] = list(pinned_required_fixes)
                council_verdict["deferred_improvements"] = list(cycle_deferred_improvements[:12])

                if cancel_ev.is_set():
                    c_out, c_rsn = _cancel_outcome_and_reason()
                    if c_out == OUTCOME_BASELINE_FAILED:
                        return self._finalize_deferred(
                            cycle_id, project_slug, opp,
                            reason=c_rsn,
                            outcome_class=OUTCOME_BASELINE_FAILED, failure_reason="shared_baseline_stop",
                            **_review_progress(),
                        )
                    ckpt_p = _save_checkpoint(
                        OUTCOME_CANCELLED, "operator_cancelled", imm_guard=imm_guard, cand_metrics=cand_metrics,
                    )
                    return self._finalize_discard(
                        cycle_id, project_slug, opp, profile,
                        status="discarded", outcome_class=OUTCOME_CANCELLED, failure_reason="operator_cancelled",
                        reason=c_rsn,
                        checkpoint_path=ckpt_p,
                        **_review_progress(),
                    )

                if council_passed:
                    break

                if council_verdict.get("concurrency_deferred"):
                    ckpt_p = _save_checkpoint(
                        OUTCOME_DEFERRED, "council_concurrency_deferred", imm_guard=imm_guard, cand_metrics=cand_metrics,
                    )
                    return self._finalize_deferred(
                        cycle_id, project_slug, opp,
                        reason=str(council_verdict.get("concurrency_deferred_reason") or "ResourceGovernor concurrency limit during council review"),
                        outcome_class=OUTCOME_DEFERRED,
                        failure_reason="council_concurrency_deferred",
                        checkpoint_path=ckpt_p,
                        **_review_progress(),
                    )

                votes_list = list(council_verdict.get("votes") or [])
                pinned_critic_failed = bool(council_verdict.get("pinned_critic_unavailable")) or pinned_critic_missing
                mandatory_failed = any(bool(vt.get("mandatory_critic_failed")) for vt in votes_list) or pinned_critic_failed
                contradictory_blocked = bool(council_verdict.get("acceptance_missing")) or any(
                    bool(vt.get("contradictory_approval_blocked")) for vt in votes_list
                )
                ext_dissent = [
                    vt for vt in votes_list
                    if vt.get("external_cli_reviewed")
                    and not vt.get("deduped_duplicate_model")
                    and (
                        str(vt.get("vote") or "") in ("revise", "reject")
                        or vt.get("contradictory_approval_blocked")
                        or vt.get("has_p0_p1_blocker")
                    )
                ]
                has_explicit_revise = bool(contradictory_blocked) or any(
                    str(vt.get("vote") or "") == "revise" or vt.get("has_p0_p1_blocker")
                    for vt in ext_dissent
                )
                has_hard_reject_only = bool(ext_dissent) and not has_explicit_revise and not any(
                    vt.get("required_fixes") for vt in ext_dissent
                )
                # Sync full pinned-fix ledger via the single shared manager (no 10-item drop cap, canonical dedup!)
                _sync_pinned_required_fixes(
                    pinned_required_fixes,
                    votes=votes_list,
                    round_num=round_num,
                    include_new_findings=True,
                )
                council_verdict["pinned_required_fixes"] = [dict(p) for p in pinned_required_fixes]
                open_pinned_texts = [
                    p["text"] for p in pinned_required_fixes if str(p.get("status") or "open") != "fixed"
                ]
                if not open_pinned_texts:
                    fallback_canon = _canonicalize_fallback_required_fixes(
                        [
                            fx
                            for vt in ext_dissent
                            for fx in (vt.get("required_fixes") or [])
                            if str(fx).strip()
                        ],
                        round_added=round_num,
                    )
                    open_pinned_texts = [p["text"] for p in fallback_canon]

                # Allow in-place Builder ↔ Critic revision round when an external critic asked to fix/revise
                # (If approval remained contradictory AFTER re-evaluation, stop immediately, checkpoint & mark NEEDS_REVISION!)
                eff_loop_cap = max(eff_max_rounds, 2 if (has_explicit_revise and max_revision_rounds is None) else eff_max_rounds)
                if not mandatory_failed and not contradictory_blocked and ext_dissent and not has_hard_reject_only and round_num < eff_loop_cap:
                    if cur_round_tree_sha:
                        prev_round_tree_sha = cur_round_tree_sha
                    revision_feedback = {
                        "kind": "council_critique",
                        "round": round_num,
                        "approval_pct": council_pct,
                        "critics": [
                            {
                                "role_key": vt.get("role_key"),
                                "model": vt.get("model_name") or vt.get("model_gateway") or "",
                                "vote": vt.get("vote"),
                                "rationale": vt.get("rationale") or "",
                            }
                            for vt in ext_dissent
                        ],
                        "required_fixes": list(open_pinned_texts),
                        "pinned_required_fixes": [dict(p) for p in pinned_required_fixes],
                    }
                    # Persist live debate transcript so Dashboard shows ongoing back-and-forth immediately
                    try:
                        with self.db.transaction() as conn:
                            conn.execute(
                                "UPDATE kaizen_cycles SET council_verdict_json = ? WHERE id = ?",
                                (json.dumps(council_verdict, ensure_ascii=False), cycle_id),
                            )
                    except Exception:
                        pass
                    continue

                if mandatory_failed:
                    exit_status = "failed"
                    exit_outcome = OUTCOME_GATEWAY_UNAVAILABLE
                    exit_fail_reason = "pinned_critic_unavailable" if pinned_critic_failed else "mandatory_critic_unavailable"
                    exit_reason = (
                        f"Critic gateway unavailable to verify {len(open_pinned_texts)} open pinned blocker(s) on round {round_num} — checkpoint preserved"
                        if pinned_critic_failed
                        else (
                            f"Mandatory critic infrastructure failure after {round_num} round(s) ({council_pct:.1f}% <= 80.0%)"
                            if round_num > 1
                            else f"Mandatory critic infrastructure failure ({council_pct:.1f}% <= 80.0%)"
                        )
                    )
                elif contradictory_blocked:
                    council_verdict["needs_revision"] = True
                    council_verdict["contradictory_approval_blocked"] = True
                    exit_status = "failed"
                    exit_outcome = OUTCOME_NEEDS_REVISION
                    exit_fail_reason = "contradictory_critic_approval"
                    exit_reason = (
                        f"Blocked contradictory critic approval after re-evaluation on round {round_num} — "
                        f"checkpoint saved with {len(open_pinned_texts)} unresolved blocker(s)"
                    )
                elif has_explicit_revise:
                    # Critic asked for revisions (`revise`), NOT an architectural `reject` -> preserve partial work as NEEDS_REVISION!
                    council_verdict["needs_revision"] = True
                    exit_status = "failed"
                    exit_outcome = OUTCOME_NEEDS_REVISION
                    exit_fail_reason = "council_revise_exhausted"
                    exit_reason = (
                        f"Needs revision after {round_num} round(s) ({council_pct:.1f}% <= 80.0%) — "
                        f"partial work checkpointed with {len(open_pinned_texts)} remaining item(s)"
                    )
                else:
                    exit_status = "discarded"
                    exit_outcome = OUTCOME_REJECTED
                    exit_fail_reason = "council_rejected"
                    exit_reason = (
                        f"Consensus council rejected after {round_num} round(s) ({council_pct:.1f}% <= 80.0%)"
                        if round_num > 1
                        else f"Consensus council rejected ({council_pct:.1f}% <= 80.0%)"
                    )

                ckpt_p = ""
                if exit_outcome in (OUTCOME_GATEWAY_UNAVAILABLE, OUTCOME_NEEDS_REVISION):
                    ckpt_p = self._save_cycle_checkpoint_if_useful(
                        wt_path=wt_path,
                        base_sha=base_sha,
                        cycle_id=cycle_id,
                        project_slug=project_slug,
                        opp=opp,
                        outcome_class=exit_outcome,
                        failure_reason=exit_fail_reason,
                        imm_guard=imm_guard,
                        cand_metrics=cand_metrics,
                        pinned_required_fixes=[dict(p) for p in pinned_required_fixes],
                        remaining_required_fixes=list(open_pinned_texts),
                    )
                return self._finalize_discard(
                    cycle_id, project_slug, opp, profile,
                    status=exit_status,
                    outcome_class=exit_outcome,
                    failure_reason=exit_fail_reason,
                    reason=exit_reason,
                    checkpoint_path=ckpt_p,
                    **_review_progress(),
                )

            # 6) Shadow / Dry-Run Exit
            merge_policy = profile["merge_policy"]
            if dry_run or merge_policy == "shadow_report":
                return self._finalize_discard(
                    cycle_id, project_slug, opp, profile,
                    status="discarded",
                    outcome_class=OUTCOME_DRY_RUN_PASSED,
                    failure_reason="dry_run_passed",
                    reason="Shadow/dry-run mode: Pareto & Council passed; merge intentionally skipped",
                    **_review_progress(),
                )

            # Verify execution lease is still owned before committing/merging into main
            lease_still_valid = (
                lease_hb.is_valid()
                if lease_hb is not None
                else self._verify_director_lease_held(project_slug, active_holder, lease_keys=lease_keys)
            )
            if not lease_still_valid:
                ckpt_p = _save_checkpoint(
                    OUTCOME_DEFERRED, "lease_lost_before_merge", imm_guard=imm_guard, cand_metrics=cand_metrics,
                )
                return self._finalize_deferred(
                    cycle_id, project_slug, opp,
                    reason="Execution lease lost before merge; requeued for clean retry",
                    outcome_class=OUTCOME_DEFERRED,
                    failure_reason="lease_lost_before_merge",
                    checkpoint_path=ckpt_p,
                    **_review_progress(),
                )

            # End-of-cycle gated suggestion flush (ONLY on verified/passing cycles, capped per cycle!)
            if pending_cycle_suggestions:
                flushed_cnt = self._flush_cycle_suggestions(
                    project_slug=project_slug,
                    opp=opp,
                    profile=profile,
                    pending_suggestions=pending_cycle_suggestions,
                    max_total=MAX_CRITIC_SUGGESTIONS_PER_CYCLE,
                )
                council_verdict["ingested_suggestions"] = int(council_verdict.get("ingested_suggestions") or 0) + flushed_cnt

            # 7) Integrate verified worktree: Branch + Auto-Push GitHub (default) OR direct merge if configured
            self._update_live_cycle(
                cycle_id,
                stage=(
                    "Tạo nhánh tối ưu cục bộ chờ duyệt..."
                    if profile["merge_policy"] == "auto_branch"
                    else "Auto-Merge & Post-Merge H1 Verification..."
                ),
                steps=6,
            )
            return self._integrate_verified_worktree(
                cycle_id=cycle_id,
                project_slug=project_slug,
                git_root=git_root,
                wt_path=wt_path,
                base_sha=base_sha,
                wt_branch=wt_branch,
                opp=opp,
                profile=profile,
                cand_snap=cand_snap,
                cand_metrics=cand_metrics,
                cand_details=cand_report.get("details") or {},
                imm_guard=imm_guard,
                pareto_verdict=pareto_verdict,
                council_verdict=council_verdict,
                tokens_used=tokens_used,
                usage_breakdown=cycle_usage,
                rounds_completed=round_num,
                resumed_from_cycle_id=resumed_from_cycle_id,
                t0=t0,
                publication_allowed=lambda: (
                    self._verify_director_lease_held(project_slug, active_holder, lease_keys=lease_keys)
                    and not cancel_ev.is_set()
                    and not self.deploy_coord.is_draining()
                    and self._find_active_mission_for_project(project_slug) is None
                    and (bypass_kill_switch or self._ensure_director_row()["enabled"])
                ),
                post_merge_verify_fn=post_merge_verify_fn,
                push_fn=push_fn,
            )
        finally:
            if temp_node_modules_link is not None and temp_node_modules_link.is_symlink():
                try:
                    temp_node_modules_link.unlink()
                except OSError:
                    pass
            # Instant Janitor: NEVER leak temporary worktrees or temporary `sf/*` branches on WD_BLACK
            if wt_info is not None:
                try:
                    keep_branch = False
                    with self.db.connection() as conn:
                        r = conn.execute("SELECT status, exported_branch FROM kaizen_cycles WHERE id = ?", (cycle_id,)).fetchone()
                        if r and r["status"] == "exported" and r["exported_branch"] and r["exported_branch"] == wt_info["worktree_branch"]:
                            keep_branch = True
                    with _get_repo_merge_lock(Path(wt_info["git_root"])):
                        self.wt.remove_worktree(
                            project_dir=wt_info["git_root"],
                            worktree_path=wt_info["worktree_path"],
                            branch_name=wt_info["worktree_branch"],
                            delete_branch=not keep_branch,
                        )
                except Exception:
                    pass
            # If an unexpected error aborted before _finalize_*, restore the claimed opportunity so it never sticks in 'running'
            if opp is not None:
                try:
                    now_clean = utc_now_iso()
                    with self.db.transaction() as conn:
                        conn.execute(
                            """
                            UPDATE kaizen_opportunities
                               SET status = 'open',
                                   cooldown_until = NULL,
                                   attempt_count = MAX(0, attempt_count - 1),
                                   updated_at = ?
                             WHERE id = ? AND status = 'running' AND last_cycle_id = ?
                            """,
                            (now_clean, opp["id"], cycle_id),
                        )
                        conn.execute(
                            """
                            UPDATE kaizen_cycles
                               SET status = 'failed',
                                   outcome_class = CASE WHEN outcome_class IN ('', 'RUNNING') THEN ? ELSE outcome_class END,
                                   failure_reason = CASE WHEN failure_reason = '' THEN 'unexpected_exit' ELSE failure_reason END,
                                   summary = CASE WHEN summary = '' THEN 'Cycle exited unexpectedly before finalization' ELSE summary END,
                                   finished_at = COALESCE(finished_at, ?)
                             WHERE id = ? AND status = 'running'
                            """,
                            (OUTCOME_INFRA_ERROR, now_clean, cycle_id),
                        )
                except Exception:
                    pass
            if (budget_reserved or proj_budget_reserved) and hasattr(self, "budget"):
                try:
                    actual_tok = None
                    with self.db.connection() as conn:
                        crow = conn.execute(
                            "SELECT status, tokens_used FROM kaizen_cycles WHERE id = ?",
                            (cycle_id,),
                        ).fetchone()
                        if crow is not None and str(crow["status"] or "") != "running" and int(crow["tokens_used"] or 0) > 0:
                            actual_tok = int(crow["tokens_used"])
                    if budget_reserved:
                        if actual_tok is not None:
                            self.budget.commit(cycle_id, actual_tok)
                        else:
                            self.budget.release(cycle_id, reason="cycle_exited_without_usage")
                    if proj_budget_reserved and proj_budget_key:
                        if actual_tok is not None:
                            self.budget.commit(proj_budget_key, actual_tok)
                        else:
                            self.budget.release(proj_budget_key, reason="cycle_exited_without_usage")
                except Exception:
                    pass
            if live_registered:
                self._clear_live_cycle(cycle_id)
            with self._lock:
                self._active_cycle_slots.pop(cycle_id, None)
            if lease_hb is not None:
                lease_hb.stop()
            if owned_lease and active_holder and lease_keys:
                try:
                    self.db.release_execution_leases(lease_keys, active_holder)
                except Exception:
                    pass
            # An independently requested deploy may now proceed if all participants are idle.
            try:
                self._maybe_trigger_factory_auto_deploy()
            except Exception:
                pass

    @staticmethod
    def _cycle_token_counts(tokens_used: int, usage_breakdown: dict[str, int] | None) -> tuple[int, int, int, int, int]:
        ub = usage_breakdown or {}
        return (
            tokens_used,
            max(0, int(ub.get("input_tokens") or 0)),
            max(0, int(ub.get("output_tokens") or 0)),
            max(0, int(ub.get("cached_input_tokens") or 0)),
            max(0, int(ub.get("billable_tokens") or tokens_used)),
        )

    @staticmethod
    def _write_cycle_outcome(
        conn: sqlite3.Connection,
        cycle_id: str,
        *,
        status: str,
        outcome_class: str,
        failure_reason: str,
        candidate_snapshot_id: str,
        immutable_guard: dict[str, Any] | None,
        pareto_verdict: dict[str, Any] | None,
        council_verdict: dict[str, Any] | None,
        token_counts: tuple[int, int, int, int, int],
        rounds_completed: int,
        checkpoint_path: str,
        resumed_from_cycle_id: str,
        dur_ms: int,
        summary: str,
        finished_at: str,
    ) -> None:
        """Write only the cycle row. The caller owns the transaction and opportunity policy."""
        conn.execute(
            """
            UPDATE kaizen_cycles
               SET status = ?, outcome_class = ?, failure_reason = ?,
                   candidate_snapshot_id = ?, immutable_guard_json = ?,
                   pareto_verdict_json = ?, council_verdict_json = ?,
                   tokens_used = ?, input_tokens = ?, output_tokens = ?,
                   cached_input_tokens = ?, billable_tokens = ?,
                   rounds_completed = ?, checkpoint_path = COALESCE(NULLIF(?, ''), checkpoint_path),
                   resumed_from_cycle_id = COALESCE(NULLIF(?, ''), resumed_from_cycle_id),
                   duration_ms = ?, summary = ?, finished_at = ?
             WHERE id = ?
            """,
            (
                status,
                outcome_class,
                failure_reason[:120],
                candidate_snapshot_id,
                json.dumps(immutable_guard or {}, ensure_ascii=False),
                json.dumps(pareto_verdict or {}, ensure_ascii=False),
                json.dumps(council_verdict or {}, ensure_ascii=False),
                *token_counts,
                rounds_completed,
                checkpoint_path,
                resumed_from_cycle_id,
                dur_ms,
                summary[:600],
                finished_at,
                cycle_id,
            ),
        )

    @staticmethod
    def _restore_opportunity_attempt(conn: sqlite3.Connection, opportunity_id: str, now: str) -> None:
        conn.execute(
            """
            UPDATE kaizen_opportunities
               SET status = 'open',
                   cooldown_until = NULL,
                   attempt_count = MAX(0, attempt_count - 1),
                   updated_at = ?
             WHERE id = ?
            """,
            (now, opportunity_id),
        )

    def _finalize_deferred(
        self,
        cycle_id: str,
        project_slug: str,
        opp: dict[str, Any],
        *,
        reason: str,
        tokens_used: int,
        t0: float,
        outcome_class: str = "",
        failure_reason: str = "",
        usage_breakdown: dict[str, int] | None = None,
        rounds_completed: int = 0,
        checkpoint_path: str = "",
        resumed_from_cycle_id: str = "",
        candidate_snapshot_id: str = "",
        immutable_guard: dict[str, Any] | None = None,
        pareto_verdict: dict[str, Any] | None = None,
        council_verdict: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Cleanly defer a cycle hit by transient RAM/slot/baseline cutoff without poisoning the opportunity."""
        dur_ms = int((time.monotonic() - t0) * 1000.0)
        now = utc_now_iso()
        eff_outcome = str(outcome_class or "").strip().upper() or _infer_outcome_class(
            "deferred", reason=reason, council_verdict=council_verdict, immutable_guard=immutable_guard
        )
        token_counts = self._cycle_token_counts(tokens_used, usage_breakdown)
        eff_rounds = max(0, int(rounds_completed or (council_verdict or {}).get("rounds_completed") or 0))
        summ_prefix = "Baseline failed: " if eff_outcome == OUTCOME_BASELINE_FAILED else "Deferred (resource/concurrency): "
        with self.db.transaction() as conn:
            self._write_cycle_outcome(
                conn, cycle_id, status="deferred", outcome_class=eff_outcome,
                failure_reason=failure_reason, candidate_snapshot_id=candidate_snapshot_id,
                immutable_guard=immutable_guard, pareto_verdict=pareto_verdict, council_verdict=council_verdict,
                token_counts=token_counts, rounds_completed=eff_rounds, checkpoint_path=checkpoint_path,
                resumed_from_cycle_id=resumed_from_cycle_id, dur_ms=dur_ms, summary=f"{summ_prefix}{reason}", finished_at=now,
            )
            self._restore_opportunity_attempt(conn, opp["id"], now)
            row = dict(conn.execute("SELECT * FROM kaizen_cycles WHERE id = ?", (cycle_id,)).fetchone())
        if tokens_used > 0:
            self._record_director_usage(tokens_delta=tokens_used, cycles_delta=0, discarded_delta=0)
        reason_prefix = "baseline_failed" if eff_outcome == OUTCOME_BASELINE_FAILED else "concurrency_deferred"
        return {
            "ok": True,
            "deferred": True,
            "merged": False,
            "outcome_class": eff_outcome,
            "reason": f"{reason_prefix}: {reason[:220]}",
            "cycle": self._hydrate_cycle(row),
        }

    def _finalize_discard(
        self,
        cycle_id: str,
        project_slug: str,
        opp: dict[str, Any],
        profile: dict[str, Any],
        *,
        status: str,
        reason: str,
        tokens_used: int,
        t0: float,
        outcome_class: str = "",
        failure_reason: str = "",
        usage_breakdown: dict[str, int] | None = None,
        rounds_completed: int = 0,
        checkpoint_path: str = "",
        resumed_from_cycle_id: str = "",
        candidate_snapshot_id: str = "",
        immutable_guard: dict[str, Any] | None = None,
        pareto_verdict: dict[str, Any] | None = None,
        council_verdict: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        dur_ms = int((time.monotonic() - t0) * 1000.0)
        now = utc_now_iso()
        eff_outcome = str(outcome_class or "").strip().upper() or _infer_outcome_class(
            status, reason=reason, council_verdict=council_verdict, immutable_guard=immutable_guard
        )
        token_counts = self._cycle_token_counts(tokens_used, usage_breakdown)
        eff_rounds = max(0, int(rounds_completed or (council_verdict or {}).get("rounds_completed") or 0))
        with self.db.transaction() as conn:
            self._write_cycle_outcome(
                conn, cycle_id, status=status, outcome_class=eff_outcome,
                failure_reason=failure_reason, candidate_snapshot_id=candidate_snapshot_id,
                immutable_guard=immutable_guard, pareto_verdict=pareto_verdict, council_verdict=council_verdict,
                token_counts=token_counts, rounds_completed=eff_rounds, checkpoint_path=checkpoint_path,
                resumed_from_cycle_id=resumed_from_cycle_id, dur_ms=dur_ms, summary=reason, finished_at=now,
            )
            row = dict(conn.execute("SELECT * FROM kaizen_cycles WHERE id = ?", (cycle_id,)).fetchone())
            opp_att_row = conn.execute("SELECT attempt_count FROM kaizen_opportunities WHERE id = ?", (opp["id"],)).fetchone()
            cur_attempts = int((opp_att_row["attempt_count"] if opp_att_row else opp.get("attempt_count")) or 0)

        # Clean Outcome Policy (never lump infra/gateway/cancelled/needs_revision into REJECTED!):
        #   - CANCELLED / DRY_RUN_PASSED -> restore opportunity to `open` without incrementing attempt_count or Rejected count
        #   - INFRA_ERROR / GATEWAY_UNAVAILABLE / NEEDS_REVISION -> RETRYABLE (`cooldown` with checkpoint) up to max attempts, 0 Rejected count!
        #   - REJECTED -> FINAL REJECTED (`superseded`), increments `total_discarded_cycles` (+1), clears stale checkpoint!
        if eff_outcome in (OUTCOME_CANCELLED, OUTCOME_DRY_RUN_PASSED):
            with self.db.transaction() as conn:
                self._restore_opportunity_attempt(conn, opp["id"], now)
            self._record_director_usage(tokens_delta=tokens_used, cycles_delta=0, discarded_delta=0)
            return {"ok": True, "merged": False, "outcome_class": eff_outcome, "cycle": self._hydrate_cycle(row)}

        is_retryable_outcome = eff_outcome in (OUTCOME_INFRA_ERROR, OUTCOME_GATEWAY_UNAVAILABLE, OUTCOME_NEEDS_REVISION) or (
            str(status or "").strip().lower() == "failed" and eff_outcome != OUTCOME_REJECTED
        )
        if is_retryable_outcome and cur_attempts < _MAX_OPPORTUNITY_ATTEMPTS:
            base_cd = 2 if project_slug == "factory" else 5
            if eff_outcome == OUTCOME_GATEWAY_UNAVAILABLE:
                base_cd = max(base_cd, 5)
            max_cd = max(base_cd, min(60, int(profile.get("cooldown_minutes") or 60)))
            backoff_step = max(0, int(cur_attempts or 1) - 1)
            cd_min = min(max_cd, base_cd * (2 ** backoff_step))
            self._set_opportunity_state(
                opp["id"],
                status="cooldown",
                cycle_id=cycle_id,
                cooldown_minutes=cd_min,
            )
        else:
            # Finalized rejection (or retryable failure exhausted max attempts) -> retire cleanly (`superseded`)
            self._set_opportunity_state(
                opp["id"],
                status="superseded",
                cycle_id=cycle_id,
                cooldown_minutes=None,
            )
            self._clear_opportunity_checkpoint(str(opp.get("id") or ""))
            res_kind = "direct_fixed" if failure_reason == "empty_diff_already_resolved" else (
                "rejected" if eff_outcome == OUTCOME_REJECTED else "superseded"
            )
            try:
                with self.db.transaction() as conn:
                    conn.execute(
                        "UPDATE kaizen_opportunities SET resolution_kind = ? WHERE id = ?",
                        (res_kind, opp["id"]),
                    )
            except Exception:
                pass

        # CRITICAL FIX: Only count TRUE REJECTED proposals/code in `total_discarded_cycles`!
        is_true_rejection = eff_outcome == OUTCOME_REJECTED and failure_reason != "empty_diff_already_resolved"
        self._record_director_usage(
            tokens_delta=tokens_used,
            cycles_delta=1,
            discarded_delta=1 if is_true_rejection else 0,
        )
        return {"ok": True, "merged": False, "outcome_class": eff_outcome, "cycle": self._hydrate_cycle(row)}

    def _ensure_github_remote_and_push(
        self,
        *,
        git_root: Path,
        project_slug: str,
        branch_name: str,
        pr_title: str = "",
        pr_body: str = "",
        auto_create_remote: bool = True,
        push_fn: Callable[..., dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Push an optimization branch to GitHub (`origin`) and open/reuse a PR into `main` (NEVER pushes `main`)."""
        if push_fn is not None:
            return push_fn(
                git_root=git_root,
                project_slug=project_slug,
                branch_name=branch_name,
                pr_title=pr_title,
                pr_body=pr_body,
            )
        if os.environ.get("SF_KAIZEN_AUTO_PUSH", "1").strip() in ("0", "false", "no"):
            return {"ok": True, "pushed": False, "pushed_remote": "", "pr_url": "", "reason": "auto_push_disabled"}

        rem = run_git(git_root, ["remote", "get-url", "origin"])
        remote_url = rem.stdout.strip() if rem.returncode == 0 else ""

        # Auto-create a private GitHub repository for real SoftwareFactory projects under `projects/` that lack `origin`
        in_real_projects = False
        try:
            git_root.resolve().relative_to((self.sf_root / "projects").resolve())
            in_real_projects = True
        except ValueError:
            in_real_projects = False

        gh_bin = shutil.which("gh") or ("/opt/homebrew/bin/gh" if os.path.isfile("/opt/homebrew/bin/gh") else "")
        allow_repo_create = (
            auto_create_remote
            and not remote_url
            and project_slug != "factory"
            and in_real_projects
            and bool(gh_bin)
            and ("unittest" not in sys.modules or os.environ.get("SF_KAIZEN_ALLOW_GH_REPO_CREATE") == "1")
        )
        if allow_repo_create:
            repo_name = re.sub(r"[^a-zA-Z0-9._-]+", "-", project_slug).strip("-.") or "sf-project"
            try:
                auth_chk = subprocess.run([gh_bin, "auth", "status"], capture_output=True, text=True, timeout=8)
                if auth_chk.returncode == 0:
                    owner_proc = subprocess.run(
                        [gh_bin, "api", "user", "--jq", ".login"],
                        capture_output=True, text=True, timeout=10,
                    )
                    owner = owner_proc.stdout.strip() if owner_proc.returncode == 0 else ""
                    create_proc = subprocess.run(
                        [
                            gh_bin, "repo", "create", repo_name,
                            "--private",
                            "--source", str(git_root),
                            "--remote", "origin",
                            "--description", f"SoftwareFactory autonomous project: {project_slug}",
                        ],
                        cwd=str(git_root),
                        capture_output=True,
                        text=True,
                        timeout=30,
                    )
                    if create_proc.returncode != 0 and owner:
                        # Repo might already exist under owner -> attach origin cleanly
                        fallback_url = f"https://github.com/{owner}/{repo_name}.git"
                        run_git(git_root, ["remote", "add", "origin", fallback_url])
                    rem2 = run_git(git_root, ["remote", "get-url", "origin"])
                    remote_url = rem2.stdout.strip() if rem2.returncode == 0 else ""
                    if remote_url:
                        # Push base `main` once so PRs against `main` have a remote base branch
                        run_git(git_root, ["push", "-u", "origin", "main"], timeout=60.0)
            except Exception:
                pass

        if not remote_url:
            return {
                "ok": True,
                "pushed": False,
                "remote_url": "",
                "pushed_remote": "",
                "pr_url": "",
                "reason": "no_origin_remote",
            }

        push_res = run_git(git_root, ["push", "-u", "origin", branch_name, "--force-with-lease"], timeout=60.0)
        if push_res.returncode != 0:
            return {
                "ok": False,
                "pushed": False,
                "remote_url": remote_url,
                "pushed_remote": "",
                "pr_url": "",
                "error": (push_res.stderr or push_res.stdout or "git push failed").strip()[:260],
            }

        pushed_remote = f"origin/{branch_name}"
        pr_url = ""
        if gh_bin and "github.com" in remote_url.lower() and "unittest" not in sys.modules:
            try:
                existing_pr = subprocess.run(
                    [gh_bin, "pr", "list", "--head", branch_name, "--base", "main", "--json", "url", "--jq", ".[0].url"],
                    cwd=str(git_root),
                    capture_output=True,
                    text=True,
                    timeout=15,
                )
                if existing_pr.returncode == 0 and existing_pr.stdout.strip().startswith("http"):
                    pr_url = existing_pr.stdout.strip()
                else:
                    pr_create = subprocess.run(
                        [
                            gh_bin, "pr", "create",
                            "--base", "main",
                            "--head", branch_name,
                            "--title", (pr_title or f"kaizen: {branch_name}")[:120],
                            "--body", (pr_body or "Autonomous Kaizen verified optimization branch — awaiting human approval to merge into main.")[:3000],
                        ],
                        cwd=str(git_root),
                        capture_output=True,
                        text=True,
                        timeout=25,
                    )
                    if pr_create.returncode == 0:
                        for line in (pr_create.stdout or "").splitlines():
                            s = line.strip()
                            if s.startswith("http"):
                                pr_url = s
                                break
            except Exception:
                pass

        return {
            "ok": True,
            "pushed": True,
            "remote_url": remote_url,
            "pushed_remote": pushed_remote,
            "pr_url": pr_url,
            "error": "",
        }

    def _integrate_verified_worktree(
        self,
        *,
        cycle_id: str,
        project_slug: str,
        git_root: Path,
        wt_path: Path,
        base_sha: str,
        wt_branch: str,
        opp: dict[str, Any],
        profile: dict[str, Any],
        cand_snap: dict[str, Any],
        cand_metrics: dict[str, Any],
        cand_details: dict[str, Any],
        imm_guard: dict[str, Any],
        pareto_verdict: dict[str, Any],
        council_verdict: dict[str, Any],
        tokens_used: int,
        t0: float,
        usage_breakdown: dict[str, int] | None = None,
        rounds_completed: int = 1,
        resumed_from_cycle_id: str = "",
        post_merge_verify_fn: Callable[[Path, dict[str, Any]], dict[str, Any]] | None = None,
        push_fn: Callable[..., dict[str, Any]] | None = None,
        publication_allowed: Callable[[], bool] | None = None,
    ) -> dict[str, Any]:
        ub = usage_breakdown or {}
        inp_t = max(0, int(ub.get("input_tokens") or 0))
        out_t = max(0, int(ub.get("output_tokens") or 0))
        cache_t = max(0, int(ub.get("cached_input_tokens") or 0))
        bill_t = max(0, int(ub.get("billable_tokens") or tokens_used))
        eff_rounds = max(1, int(rounds_completed or council_verdict.get("rounds_completed") or 1))

        def integration_failure(code: str, reason: str) -> dict[str, Any]:
            checkpoint = self._save_cycle_checkpoint_if_useful(
                wt_path=wt_path, base_sha=base_sha, cycle_id=cycle_id, project_slug=project_slug,
                opp=opp, outcome_class=OUTCOME_INFRA_ERROR, failure_reason=code,
                imm_guard=imm_guard, cand_metrics=cand_metrics,
                pinned_required_fixes=council_verdict.get("pinned_required_fixes"),
            )
            return self._finalize_discard(
                cycle_id, project_slug, opp, profile,
                status="failed", outcome_class=OUTCOME_INFRA_ERROR, failure_reason=code,
                reason=reason, checkpoint_path=checkpoint,
                tokens_used=tokens_used, t0=t0,
                usage_breakdown=ub, rounds_completed=eff_rounds, resumed_from_cycle_id=resumed_from_cycle_id,
                candidate_snapshot_id=cand_snap["id"],
                immutable_guard=imm_guard, pareto_verdict=pareto_verdict, council_verdict=council_verdict,
            )

        # Remove stray Python bytecode dirs created during worktree test verification before committing
        for pyc_dir in list(wt_path.rglob("__pycache__")):
            if pyc_dir.is_dir():
                shutil.rmtree(pyc_dir, ignore_errors=True)
        # Commit clean worktree changes onto temporary worktree branch
        add_res = run_git(wt_path, ["add", "-A"])
        if add_res.returncode != 0:
            return integration_failure("git_add_failed", f"git add failed: {add_res.stderr[:200]}")

        council_pct = float(
            council_verdict.get("score_pct")
            if "score_pct" in council_verdict
            else council_verdict.get("approval_pct") or 0.0
        )
        commit_msg = (
            f"kaizen({opp['axis']}): {opp['title'][:72]}\n\n"
            f"Cycle: {cycle_id}\n"
            f"Playbook: {opp['playbook_key']}\n"
            f"Pareto-Gain: {pareto_verdict.get('target_gain_pct', 0):+.2f}%\n"
            f"Council-Approval: {council_pct:.1f}%\n"
        )
        # Ensure local commit identity exists even in clean sandbox repos
        c_res = run_git(
            wt_path,
            [
                "-c", "user.name=SoftwareFactory Kaizen",
                "-c", "user.email=kaizen@softwarefactory.local",
                "commit", "-m", commit_msg,
            ],
        )
        if c_res.returncode != 0:
            return integration_failure("git_commit_failed", f"git commit failed: {(c_res.stderr or c_res.stdout)[:200]}")

        def defer_integration(code: str, reason: str) -> dict[str, Any]:
            checkpoint = self._save_cycle_checkpoint_if_useful(
                wt_path=wt_path, base_sha=base_sha, cycle_id=cycle_id, project_slug=project_slug,
                opp=opp, outcome_class=OUTCOME_DEFERRED, failure_reason=code,
                imm_guard=imm_guard, cand_metrics=cand_metrics,
                pinned_required_fixes=council_verdict.get("pinned_required_fixes"),
            )
            return self._finalize_deferred(
                cycle_id, project_slug, opp, reason=reason, failure_reason=code,
                outcome_class=OUTCOME_DEFERRED, checkpoint_path=checkpoint,
                tokens_used=tokens_used, t0=t0, usage_breakdown=ub, rounds_completed=eff_rounds,
                resumed_from_cycle_id=resumed_from_cycle_id, candidate_snapshot_id=cand_snap["id"],
                immutable_guard=imm_guard, pareto_verdict=pareto_verdict, council_verdict=council_verdict,
            )

        # Include both sides of renames and any paths added after the initial review.
        changed = run_git(wt_path, ["diff", "--no-renames", "--name-only", "-z", base_sha, "HEAD"])
        if changed.returncode:
            return integration_failure("git_diff_failed", changed.stderr[:200])
        touched = _norm_rel_paths(changed.stdout.split("\0"))
        isolated = _factory_auto_merge(project_slug, profile)
        tip = run_git(wt_path, ["rev-parse", "--verify", "HEAD"]).stdout.strip()
        commit_tree_sha = get_worktree_tree_sha(wt_path, tip) if tip else ""
        if isolated:
            # Bind publication to the exact tree reviewed by Council, including file modes.
            parent = run_git(wt_path, ["show", "-s", "--format=%P", tip])
            if (not tip or parent.returncode or parent.stdout.strip() != base_sha
                    or not imm_guard.get("ok") or not imm_guard.get("review_tree")
                    or commit_tree_sha != imm_guard["review_tree"]
                    or not touched or set(touched) != set(imm_guard["touched_paths"])
                    or any(path.startswith(_FACTORY_OVERLAY_SKIP_PREFIXES) for path in touched)):
                return integration_failure("review_tree_changed", "Commit differs from the reviewed Factory change")
        imm_guard = {**imm_guard, "touched_paths": touched}
        merge_policy = profile["merge_policy"]
        lock = _get_repo_merge_lock(git_root)
        with lock:
            # The earlier ownership check predates benchmarks and review. Serialize this
            # check with publication so two workers cannot both export the same file.
            dirty_paths = _live_repo_dirty_paths(git_root, include_generated=isolated)
            if "<git-status-failed>" in dirty_paths:
                return integration_failure("git_status_unavailable", "Cannot verify live repository status")
            with self.db.connection() as conn:
                pending = self._exported_locked_paths(conn, project_slug, exclude_cycle_id=cycle_id)
            collisions = _paths_conflict(touched, [*pending, *dirty_paths])
            if collisions:
                return defer_integration(
                    "lane_collision_deferred", f"Pending branch or live edits on {', '.join(collisions[:5])}",
                )

            # Check main-head conflicts BEFORE deciding branch export vs auto-merge so conflicting
            # direct-merge candidates defer cleanly instead of exporting a stale conflicting branch.
            downgrade_reason = ""
            effective_merge_policy = merge_policy
            if merge_policy == "auto_merge_main" and (not dirty_paths or isolated):
                pre_head_chk = run_git(git_root, ["rev-parse", "--verify", "HEAD"]).stdout.strip()
                if pre_head_chk and pre_head_chk != base_sha:
                    anc_chk = run_git(git_root, ["merge-base", "--is-ancestor", base_sha, pre_head_chk])
                    up_chk = run_git(git_root, ["diff", "--no-renames", "--name-only", "-z", base_sha, pre_head_chk])
                    if anc_chk.returncode or up_chk.returncode or _paths_conflict(touched, up_chk.stdout.split("\0")):
                        return defer_integration("merge_conflict_deferred", "Reviewed paths or base changed on main")
                # Post-Build Diff Risk Gate (Migration 037): approved proposals, risky diffs,
                # or non-allowlisted Factory categories safely downgrade to `auto_branch`.
                # Cryptographically bind executable test proof to the exact committed tree SHA.
                tested_tree_sha = str(
                    imm_guard.get("tested_tree_sha")
                    or imm_guard.get("review_tree")
                    or (cand_details.get("tested_tree_sha") if isinstance(cand_details, dict) else "")
                    or ""
                ).strip()
                tree_matches_tested = bool(
                    tested_tree_sha and commit_tree_sha and tested_tree_sha == commit_tree_sha
                )
                test_chk_detail = (cand_details.get("checks") or {}).get("test") if isinstance(cand_details, dict) else None
                test_chk_failed = isinstance(test_chk_detail, dict) and test_chk_detail.get("ok") is False
                has_test_proof = bool(
                    int(cand_metrics.get("test_passed") or 0) > 0
                    and int(cand_metrics.get("test_failed") or 0) == 0
                    and not test_chk_failed
                    and tree_matches_tested
                )
                effective_scope = list(opp.get("target_paths") or [])
                for tr in (council_verdict.get("debate_transcript") or []):
                    if isinstance(tr, dict) and tr.get("phase") == "scope_expansion_approved":
                        for sp in (tr.get("approved_scope_paths") or tr.get("approved_extra_paths") or []):
                            if isinstance(sp, str) and sp not in effective_scope:
                                effective_scope.append(sp)
                diff_policy = evaluate_post_build_diff_policy(
                    wt_path,
                    base_sha=base_sha,
                    head_sha="HEAD",
                    project_slug=project_slug,
                    category=str(opp.get("category") or ""),
                    approved_scope_paths=effective_scope,
                    has_executable_test_proof=has_test_proof,
                    tested_tree_sha=tested_tree_sha,
                    commit_tree_sha=commit_tree_sha,
                    governance_tier=str(opp.get("governance_tier") or "auto"),
                    require_factory_for_auto_merge=False,
                )
                if not diff_policy["allow_auto_merge"]:
                    effective_merge_policy = "auto_branch"
                    downgrade_reason = ",".join(diff_policy["reasons"][:6])[:300]

            if effective_merge_policy == "auto_branch" or (dirty_paths and not isolated):
                # Staged local branch workflow: NEVER push individual `kaizen/*` branches or open
                # per-optimization GitHub PRs! Stage locally and wait for the synchronized rest-round
                # batch merge + deploy + GitHub push (auto `origin/kaizen` or 1-click `Merge tổng → main`).
                export_branch = f"kaizen/{opp['axis']}-{cycle_id.split('_')[-1][:8]}"
                branch_res = run_git(git_root, ["branch", export_branch, wt_branch])
                if branch_res.returncode != 0:
                    return integration_failure("git_branch_failed", f"Cannot create {export_branch}: {branch_res.stderr[:200]}")
                pushed_remote = ""
                pr_url = ""
                pushed_now = False
                if push_fn is not None:
                    # Explicit test/caller hook override only
                    push_res = self._ensure_github_remote_and_push(
                        git_root=git_root,
                        project_slug=project_slug,
                        branch_name=export_branch,
                        pr_title=f"kaizen({opp['axis']}): {opp['title'][:72]}",
                        pr_body="",
                        push_fn=push_fn,
                    )
                    pushed_remote = str(push_res.get("pushed_remote") or "")
                    pr_url = str(push_res.get("pr_url") or "")
                    pushed_now = bool(push_res.get("pushed"))
                dur_ms = int((time.monotonic() - t0) * 1000.0)
                reason = (
                    f"Đã lưu nhánh cục bộ {export_branch} — gom chờ lượt đồng bộ Deploy & Push GitHub"
                    + (f" (hạ cấp an toàn từ auto_merge: {downgrade_reason})" if downgrade_reason else "")
                    + (f" (repo đang có {len(dirty_paths)} file chưa commit)" if dirty_paths else "")
                )
                with self.db.transaction() as conn:
                    conn.execute(
                        """
                        UPDATE kaizen_cycles
                           SET status = 'exported', outcome_class = ?, exported_branch = ?, pushed_remote = ?, pr_url = ?,
                               approval_status = 'awaiting_merge_approval',
                               governance_downgrade_reason = ?,
                               candidate_snapshot_id = ?,
                               immutable_guard_json = ?, pareto_verdict_json = ?, council_verdict_json = ?,
                               tokens_used = ?, input_tokens = ?, output_tokens = ?,
                               cached_input_tokens = ?, billable_tokens = ?, rounds_completed = ?,
                               resumed_from_cycle_id = COALESCE(NULLIF(?, ''), resumed_from_cycle_id),
                               duration_ms = ?, summary = ?, finished_at = ?
                         WHERE id = ?
                        """,
                        (
                            OUTCOME_VERIFIED,
                            export_branch,
                            pushed_remote,
                            pr_url,
                            downgrade_reason,
                            cand_snap["id"],
                            json.dumps(imm_guard, ensure_ascii=False),
                            json.dumps(pareto_verdict, ensure_ascii=False),
                            json.dumps(council_verdict, ensure_ascii=False),
                            tokens_used,
                            inp_t,
                            out_t,
                            cache_t,
                            bill_t,
                            eff_rounds,
                            resumed_from_cycle_id,
                            dur_ms,
                            reason[:600],
                            utc_now_iso(),
                            cycle_id,
                        ),
                    )
                    if downgrade_reason:
                        self.governance.record_audit(
                            conn,
                            entity_type="cycle",
                            entity_id=cycle_id,
                            project_slug=project_slug,
                            from_state="auto_merge_main",
                            to_state="exported_auto_branch",
                            actor=ActorContext("system:diff_risk_gate", "internal"),
                            reason=downgrade_reason,
                            observed_tree_sha=get_worktree_tree_sha(wt_path, "HEAD") or "",
                        )
                    row = dict(conn.execute("SELECT * FROM kaizen_cycles WHERE id = ?", (cycle_id,)).fetchone())
                self._clear_opportunity_checkpoint(str(opp.get("id") or ""))
                # Put opportunity into long cooldown while staged for batch sync so Director moves on to next win
                self._set_opportunity_state(
                    opp["id"],
                    status="cooldown",
                    cycle_id=cycle_id,
                    cooldown_minutes=max(720, int(profile.get("cooldown_minutes") or 60) * 12),
                )
                self._record_director_usage(tokens_delta=tokens_used, cycles_delta=1)
                pending_cnt = len(self.list_pending_merge_approvals(project_slug))
                self.notifier.notify_exception(
                    category="awaiting_approval",
                    project_slug=project_slug,
                    feature_id=f"kaizen.{opp['axis']}",
                    run_id=cycle_id,
                    title=f"Kaizen đã gom {pending_cnt} tối ưu chờ đồng bộ ({project_slug})",
                    details=(
                        f"Nhánh cục bộ: {export_branch} (chưa push lẻ lên GitHub)\n"
                        f"Gain: {opp['axis']} {pareto_verdict.get('target_gain_pct', 0):+.2f}% · Council {council_pct:.1f}%\n"
                        f"Bấm 1 nút bên dưới khi muốn mở lượt nghỉ gộp tổng → main, Deploy & Push."
                    ),
                    reply_markup={
                        "inline_keyboard": [[
                            {"text": f"🚀 Merge tổng → main & Sync ({pending_cnt})", "callback_data": f"cb:kaizen_sync_main:{project_slug}"},
                        ]]
                    },
                )
                return {
                    "ok": True,
                    "merged": False,
                    "exported": True,
                    "awaiting_merge_approval": True,
                    "pushed": pushed_now,
                    "push_deferred_to_deploy": not pushed_now,
                    "pushed_remote": pushed_remote,
                    "pr_url": pr_url,
                    "cycle": self._hydrate_cycle(row),
                }

            # Build and verify the exact integrated tree away from the live index.
            # The checkout may advance while a worker is building or while H1 runs.
            pre_head = run_git(git_root, ["rev-parse", "--verify", "HEAD"]).stdout.strip()
            if not pre_head or not _main_available(git_root):
                return defer_integration("main_unavailable", "Main is not checked out or Git is busy")
            if pre_head != base_sha:
                ancestry = run_git(git_root, ["merge-base", "--is-ancestor", base_sha, pre_head])
                upstream = run_git(git_root, ["diff", "--no-renames", "--name-only", "-z", base_sha, pre_head])
                if ancestry.returncode or upstream.returncode or _paths_conflict(touched, upstream.stdout.split("\0")):
                    return defer_integration("merge_conflict_deferred", "Reviewed paths or base changed on main")
            with self._clean_checkout(git_root, project_slug, pre_head) as check_path:
                applied = self._apply_single_exported_branch(check_path, tip, approved_by="auto_kaizen")
                if not applied["ok"]:
                    if applied["conflict"]:
                        return defer_integration("merge_conflict_deferred", applied["error"])
                    return integration_failure("git_apply_failed", applied["error"])
                merged_sha = run_git(check_path, ["rev-parse", "--verify", "HEAD"]).stdout.strip()
                if not merged_sha or merged_sha == pre_head:
                    return defer_integration("merge_conflict_deferred", "No new integrated commit")
                if merged_sha != tip:
                    # A rename or merge driver could silently redirect an otherwise clean change.
                    args = ["diff", "--raw", "--no-abbrev", "--no-renames", "-z"]
                    reviewed = run_git(check_path, [*args, base_sha, tip])
                    integrated = run_git(check_path, [*args, pre_head, merged_sha])
                    if reviewed.returncode or integrated.returncode or reviewed.stdout != integrated.stdout:
                        return defer_integration("merge_conflict_deferred", "Integrated diff changed on main")
                h1_res = self._run_h1_in_integration_worktree(
                    git_root=git_root, wt_path=check_path, project_slug=project_slug,
                    profile=profile, touched_paths=touched, post_merge_verify_fn=post_merge_verify_fn,
                )

            if not h1_res.get("ok"):
                # Logical rollback only. No live files, index entries or refs were changed.
                rb_reason = f"Post-merge H1 verification failed (rc={h1_res.get('returncode')}): {str(h1_res.get('output') or '')[-300:]}"
                dur_ms = int((time.monotonic() - t0) * 1000.0)
                with self.db.transaction() as conn:
                    conn.execute(
                        """
                        UPDATE kaizen_cycles
                           SET status = 'rolled_back', outcome_class = ?, failure_reason = 'post_merge_h1_rollback',
                               candidate_snapshot_id = ?,
                               immutable_guard_json = ?, pareto_verdict_json = ?,
                               council_verdict_json = ?, post_merge_h1_json = ?,
                               tokens_used = ?, input_tokens = ?, output_tokens = ?,
                               cached_input_tokens = ?, billable_tokens = ?, rounds_completed = ?,
                               resumed_from_cycle_id = COALESCE(NULLIF(?, ''), resumed_from_cycle_id),
                               duration_ms = ?, summary = ?,
                               rollback_reason = ?, finished_at = ?
                         WHERE id = ?
                        """,
                        (
                            OUTCOME_ROLLED_BACK,
                            cand_snap["id"],
                            json.dumps(imm_guard, ensure_ascii=False),
                            json.dumps(pareto_verdict, ensure_ascii=False),
                            json.dumps(council_verdict, ensure_ascii=False),
                            json.dumps(h1_res, ensure_ascii=False),
                            tokens_used,
                            inp_t,
                            out_t,
                            cache_t,
                            bill_t,
                            eff_rounds,
                            resumed_from_cycle_id,
                            dur_ms,
                            "Auto-rolled back after post-merge H1 failure",
                            rb_reason[:600],
                            utc_now_iso(),
                            cycle_id,
                        ),
                    )
                    row = dict(conn.execute("SELECT * FROM kaizen_cycles WHERE id = ?", (cycle_id,)).fetchone())
                self._clear_opportunity_checkpoint(str(opp.get("id") or ""))
                self._set_opportunity_state(
                    opp["id"],
                    status="superseded" if project_slug == "factory" else "cooldown",
                    cycle_id=cycle_id,
                    cooldown_minutes=None if project_slug == "factory" else max(120, int(profile.get("cooldown_minutes") or 60) * 2),
                )
                self._record_director_usage(tokens_delta=tokens_used, cycles_delta=1, rollback_delta=1)
                self.notifier.notify_exception(
                    category="work_item_blocked",
                    project_slug=project_slug,
                    feature_id=f"kaizen.{opp['axis']}",
                    run_id=cycle_id,
                    title=f"Kaizen auto-rollback on {project_slug} ({opp['axis']})",
                    details=rb_reason,
                )
                return {"ok": True, "merged": False, "rolled_back": True, "cycle": self._hydrate_cycle(row)}

            if publication_allowed is not None and not publication_allowed():
                return defer_integration("publication_paused", "Director, lease, mission or deploy state changed")
            if isolated:
                current = self.get_or_create_profile(project_slug)
                if (not current["enabled"] or current["merge_policy"] != merge_policy
                        or current["verify_command"] != profile["verify_command"]):
                    return defer_integration("publication_paused", "Factory profile changed")
                if _paths_conflict(touched, self._sibling_locked_paths(project_slug, exclude_cycle_id=cycle_id)):
                    return defer_integration("lane_collision_deferred", "Another worker reserved reviewed paths")
            ff = self._fast_forward_live_from_verified_sha(
                git_root=git_root, expected_head=pre_head, verified_sha=merged_sha, require_main=True,
            )
            if not ff["ok"]:
                return defer_integration("lane_collision_deferred", ff["error"])

        # Local publication is independent of the operator's coordinated deploy/push.
        promoted_snap = self._save_snapshot(
            project_slug=project_slug,
            metrics={**cand_metrics, "git_sha": merged_sha},
            details=cand_details,
            trigger_kind="merged",
            axis=opp["axis"],
            promote_frontier=True,
        )
        distilled_rel = self._distill_verified_win(
            cycle_id=cycle_id,
            project_slug=project_slug,
            opportunity=opp,
            merged_sha=merged_sha,
            pareto_verdict=pareto_verdict,
            tokens_used=tokens_used,
        )
        dur_ms = int((time.monotonic() - t0) * 1000.0)
        summary = (
            f"Merged {merged_sha[:10]} cục bộ — {opp['axis']} {pareto_verdict.get('target_gain_pct', 0):+.2f}%, "
            f"Council {council_pct:.1f}%, H1 PASS"
        )
        with self.db.transaction() as conn:
            conn.execute(
                """
                UPDATE kaizen_cycles
                   SET status = 'merged', outcome_class = ?, merged_sha = ?, candidate_snapshot_id = ?,
                       immutable_guard_json = ?, pareto_verdict_json = ?,
                       council_verdict_json = ?, post_merge_h1_json = ?,
                       tokens_used = ?, input_tokens = ?, output_tokens = ?,
                       cached_input_tokens = ?, billable_tokens = ?, rounds_completed = ?,
                       resumed_from_cycle_id = COALESCE(NULLIF(?, ''), resumed_from_cycle_id),
                       duration_ms = ?, summary = ?,
                       distilled_note_path = ?, finished_at = ?
                 WHERE id = ?
                """,
                (
                    OUTCOME_MERGED,
                    merged_sha,
                    promoted_snap["id"],
                    json.dumps(imm_guard, ensure_ascii=False),
                    json.dumps(pareto_verdict, ensure_ascii=False),
                    json.dumps(council_verdict, ensure_ascii=False),
                    json.dumps(h1_res, ensure_ascii=False),
                    tokens_used,
                    inp_t,
                    out_t,
                    cache_t,
                    bill_t,
                    eff_rounds,
                    resumed_from_cycle_id,
                    dur_ms,
                    summary,
                    distilled_rel,
                    utc_now_iso(),
                    cycle_id,
                ),
            )
            row = dict(conn.execute("SELECT * FROM kaizen_cycles WHERE id = ?", (cycle_id,)).fetchone())
            conn.execute(
                "UPDATE kaizen_opportunities SET resolution_kind = 'auto_merged', checkpoint_path = '', checkpoint_cycle_id = '' WHERE id = ?",
                (opp["id"],),
            )
        self._set_opportunity_state(opp["id"], status="merged", cycle_id=cycle_id)
        if str(opp.get("category") or "") == BASELINE_FIX_CATEGORY:
            merged_tree = get_worktree_tree_sha(git_root, ref=merged_sha) or merged_sha
            self._record_baseline_healthy(
                project_slug,
                tree_sha=merged_tree,
                base_sha=merged_sha,
                verify_command=str(profile.get("verify_command") or ""),
            )
        self._record_director_usage(tokens_delta=tokens_used, cycles_delta=1, merged_delta=1)
        return {
            "ok": True,
            "merged": True,
            "rolled_back": False,
            "main_pushed": False,
            "push_deferred_to_deploy": True,
            "auto_deploy_queued": False,
            "cycle": self._hydrate_cycle(row),
        }

    def _run_post_merge_h1_checks(
        self,
        git_root: Path,
        project_slug: str,
        profile: dict[str, Any],
        touched_paths: list[str],
    ) -> dict[str, Any]:
        """Run Factory syntax checks and the configured verification in the supplied checkout."""
        if project_slug == "factory":
            py_files = [
                str(git_root / p)
                for p in (touched_paths or [])
                if str(p).endswith(".py") and (git_root / p).is_file()
            ]
            if py_files:
                syn = subprocess.run(
                    [sys.executable, "-m", "py_compile", *py_files],
                    cwd=str(git_root),
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                if syn.returncode != 0:
                    return {
                        "ok": False,
                        "returncode": syn.returncode,
                        "elapsed_ms": 0.0,
                        "output": f"py_compile failed: {(syn.stderr or syn.stdout)[:400]}",
                    }
            node_bin = shutil.which("node")
            if node_bin:
                js_files = [
                    str(git_root / p)
                    for p in (touched_paths or [])
                    if str(p).endswith((".js", ".mjs")) and (git_root / p).is_file()
                ]
                for jf in js_files:
                    jsyn = subprocess.run(
                        [node_bin, "--check", jf],
                        cwd=str(git_root),
                        capture_output=True,
                        text=True,
                        timeout=15,
                    )
                    if jsyn.returncode != 0:
                        return {
                            "ok": False,
                            "returncode": jsyn.returncode,
                            "elapsed_ms": 0.0,
                            "output": f"node --check failed on {Path(jf).name}: {(jsyn.stderr or jsyn.stdout)[:400]}",
                        }
        vcmd = str(profile.get("verify_command") or "").strip() or _detect_default_verify_command(git_root)
        if vcmd:
            base_res = _run_timed_cmd(
                vcmd,
                git_root,
                timeout=180,
                shell=True,
                external_sandbox=(project_slug != "factory"),
            )
            if not base_res.get("ok") or project_slug != "factory" or not touched_paths:
                return base_res
            scoped_tests = select_scoped_verify_tests(git_root, list(touched_paths), base_verify_command=vcmd)
            if not scoped_tests:
                return base_res
            scoped_res = _run_added_standalone_python_tests(git_root, scoped_tests, timeout_seconds=180)
            if not scoped_res.get("ok"):
                return {
                    "ok": False,
                    "returncode": int(scoped_res.get("returncode") or 1),
                    "elapsed_ms": float(base_res.get("elapsed_ms") or 0.0) + float(scoped_res.get("elapsed_ms") or 0.0),
                    "output": f"scoped factory verify failed ({', '.join(scoped_tests)}): {str(scoped_res.get('output_tail') or '')[:800]}",
                }
            return {
                **base_res,
                "scoped_tests": scoped_tests,
                "elapsed_ms": float(base_res.get("elapsed_ms") or 0.0) + float(scoped_res.get("elapsed_ms") or 0.0),
            }
        return {"ok": True, "returncode": 0, "elapsed_ms": 0.0, "output": "No verify_command configured"}

    def _collect_active_deploy_parties(self) -> dict[str, int]:
        """Count active in-flight turns across EVERY SoftwareFactory party before coordinated deploy."""
        with self._lock:
            kaizen_cnt = len(self._active_cycle_slots) + len(self._pending_workers)
        mission_cnt = 0
        if self.missions is not None:
            try:
                if hasattr(self.missions, "active_in_flight_count"):
                    mission_cnt = int(self.missions.active_in_flight_count())
                else:
                    with self.missions._lock:
                        m_ids = set(self.missions._live_turns.keys()) | set(self.missions._active_workers.keys())
                    mission_cnt = len(m_ids)
            except Exception:
                mission_cnt = 0
        chat_cnt = 0
        if self._deploy_fn is None:
            try:
                with self.db.connection() as conn:
                    chat_cnt = int(
                        conn.execute(
                            "SELECT COUNT(*) FROM chat_jobs WHERE status IN ('running', 'cancelling')"
                        ).fetchone()[0]
                        or 0
                    )
            except Exception:
                chat_cnt = 0
        # Local registries miss CLI workers and scheduler handoffs. Deduplicate
        # the two keys of each mission and avoid counting local workers twice.
        leases = self.db.list_execution_leases()
        mission_holders = {
            r["holder_id"] for r in leases
            if r["workload_kind"] in ("mission_cycle", "mission_scheduler", "mission_preflight", "mission_operator")
        }
        director_holders = {
            r["holder_id"] for r in leases
            if r["lease_key"].startswith(DIRECTOR_SLOT_LEASE_PREFIX)
            or r["lease_key"] == DIRECTOR_SINGLETON_LEASE_KEY
            or r["workload_kind"] == "director_tick"
        }
        kaizen_cnt = max(kaizen_cnt, len(director_holders))
        kaizen_cnt += sum(r["lease_key"] == FACTORY_AUDIT_LEASE_KEY for r in leases)
        mission_cnt = max(mission_cnt, len(mission_holders))
        scout_cnt = sum(r["lease_key"] == "singleton:daily_scout" for r in leases)
        return {
            "kaizen_director": kaizen_cnt,
            "mission_engine": mission_cnt,
            "chat_jobs": chat_cnt,
            "github_scout": scout_cnt,
        }

    def record_boot_sha(self, sha: str) -> None:
        """Record the Git HEAD commit running in the current dashboard process."""
        clean = str(sha or "").strip()
        if not clean:
            return
        with self._lock:
            if not self._boot_head_sha:
                self._boot_head_sha = clean

    def _resolve_boot_head_sha(self, current_head: str) -> str:
        with self._lock:
            if self._boot_head_sha:
                return self._boot_head_sha
            if current_head:
                self._boot_head_sha = current_head
                return current_head
            return ""

    def _inspect_factory_reload_state(
        self,
        git_root: Path,
        head_sha: str,
        *,
        dirty: list[str] | None = None,
    ) -> dict[str, Any]:
        """Check whether committed Python runtime files changed since boot and if live WIP should defer auto-reload."""
        boot_sha = self._resolve_boot_head_sha(head_sha)
        changed_runtime: list[str] = []
        if boot_sha and head_sha and boot_sha != head_sha:
            diff_r = run_git(git_root, ["diff", "--no-renames", "--name-only", "-z", boot_sha, head_sha], timeout=5.0)
            if diff_r.returncode == 0:
                changed_runtime = [
                    p for p in _norm_rel_paths(diff_r.stdout.split("\0"))
                    if _is_factory_python_runtime_path(p)
                ]
        needs_reload = bool(changed_runtime)
        dirty_all = dirty if dirty is not None else _live_repo_dirty_paths(git_root)
        dirty_runtime = [
            p for p in dirty_all
            if p == "<git-status-failed>" or _is_factory_reload_guard_path(p)
        ]
        with self._lock:
            if needs_reload:
                if self._reload_first_needed_at is None:
                    self._reload_first_needed_at = time.monotonic()
            else:
                self._reload_first_needed_at = None
        return {
            "boot_sha": boot_sha,
            "needs_reload": needs_reload,
            "runtime_changed_count": len(changed_runtime),
            "dirty_runtime_paths": dirty_runtime[:8],
            "dirty_runtime_count": len(dirty_runtime),
            "reload_deferred_reason": "dirty_runtime_wip" if (needs_reload and dirty_runtime) else "",
        }

    def get_git_sync_status(self, project_slug: str = "factory") -> dict[str, Any]:
        """Return lightweight 0-token local Git sync telemetry for `kaizen` & `main` branches."""
        with self.db.connection() as conn:
            pending_count = conn.execute(
                """SELECT COUNT(*) FROM kaizen_cycles
                    WHERE project_slug = ? AND status = 'exported' AND exported_branch != ''
                      AND approval_status IN ('awaiting_merge_approval', '')""",
                (project_slug,),
            ).fetchone()[0]
            conflict_count = conn.execute(
                """SELECT COUNT(*) FROM kaizen_cycles
                    WHERE project_slug = ? AND status = 'exported' AND exported_branch != ''
                      AND approval_status = 'merge_conflict'""",
                (project_slug,),
            ).fetchone()[0]
            prof_row = conn.execute(
                "SELECT merge_policy FROM kaizen_profiles WHERE project_slug = ?",
                (project_slug,),
            ).fetchone()
        merge_policy = str(prof_row["merge_policy"] if prof_row else "auto_branch")
        auto_push_env_on = os.environ.get("SF_KAIZEN_AUTO_PUSH", "1").strip().lower() not in ("0", "false", "no")
        with self._lock:
            last_auto_push = dict(self._last_auto_push) if (project_slug == "factory" and self._last_auto_push) else None
        base: dict[str, Any] = {
            "project_slug": project_slug,
            "has_git": False,
            "current_branch": "main",
            "head_sha": "",
            "boot_sha": "",
            "has_origin": False,
            "kaizen_branch": KAIZEN_SYNC_BRANCH,
            "kaizen_remote_ref": f"origin/{KAIZEN_SYNC_BRANCH}",
            "kaizen_remote_exists": False,
            "kaizen_ahead_count": 0,
            "main_remote_exists": False,
            "main_ahead_count": 0,
            "dirty_paths": [],
            "dirty_count": 0,
            "blocking_dirty_paths": [],
            "blocking_dirty_count": 0,
            "dirty_runtime_paths": [],
            "dirty_runtime_count": 0,
            "needs_reload": False,
            "runtime_changed_count": 0,
            "reload_deferred_reason": "",
            "auto_sync_enabled": bool(project_slug == "factory" and merge_policy == "auto_merge_main" and auto_push_env_on),
            "last_auto_push": last_auto_push,
            "pending_exported_count": pending_count,
            "conflict_exported_count": conflict_count,
            "needs_kaizen_sync": False,
            "needs_main_merge": pending_count > 0,
        }
        try:
            pdir = self._resolve_project_dir(project_slug)
            git_root = resolve_git_root(pdir)
            if not (git_root / ".git").exists():
                return base
            cur_br_res = run_git(git_root, ["branch", "--show-current"], timeout=5.0)
            cur_br = (cur_br_res.stdout or "").strip() or "main"
            head_res = run_git(git_root, ["rev-parse", "HEAD"], timeout=5.0)
            head_sha = (head_res.stdout or "").strip() if head_res.returncode == 0 else ""
            rem_res = run_git(git_root, ["remote", "get-url", "origin"], timeout=5.0)
            has_origin = bool(rem_res.returncode == 0 and (rem_res.stdout or "").strip())

            kaizen_remote_exists = False
            kaizen_ahead = 0
            main_remote_exists = False
            main_ahead = 0
            if has_origin and head_sha:
                kz_remote_ref = f"refs/remotes/origin/{KAIZEN_SYNC_BRANCH}"
                kz_ref = run_git(git_root, ["rev-parse", "--verify", kz_remote_ref], timeout=5.0)
                if kz_ref.returncode == 0:
                    kaizen_remote_exists = True
                    cnt_r = run_git(git_root, ["rev-list", "--count", f"{kz_remote_ref}..HEAD"], timeout=5.0)
                    if cnt_r.returncode == 0:
                        try:
                            kaizen_ahead = int((cnt_r.stdout or "0").strip())
                        except ValueError:
                            kaizen_ahead = 0
                else:
                    kaizen_ahead = 1

                m_ref_name = f"refs/remotes/origin/{cur_br}"
                m_ref = run_git(git_root, ["rev-parse", "--verify", m_ref_name], timeout=5.0)
                if m_ref.returncode == 0:
                    main_remote_exists = True
                    cnt_m = run_git(git_root, ["rev-list", "--count", f"{m_ref_name}..HEAD"], timeout=5.0)
                    if cnt_m.returncode == 0:
                        try:
                            main_ahead = int((cnt_m.stdout or "0").strip())
                        except ValueError:
                            main_ahead = 0
                else:
                    main_ahead = 1

            dirty = _live_repo_dirty_paths(git_root)
            blocking_dirty: list[str] = []
            if pending_count > 0 and (dirty or _live_repo_in_progress_git_op(git_root)):
                pending_rows = self.list_pending_merge_approvals(project_slug)
                if pending_rows:
                    _, blocking_dirty, _, _ = self._inspect_pending_merge_dirty_conflicts(git_root, pending_rows)
            reload_info: dict[str, Any] = {}
            if project_slug == "factory":
                reload_info = self._inspect_factory_reload_state(git_root, head_sha, dirty=dirty)
            base.update({
                "has_git": True,
                "current_branch": cur_br,
                "head_sha": head_sha,
                "has_origin": has_origin,
                "kaizen_remote_exists": kaizen_remote_exists,
                "kaizen_ahead_count": kaizen_ahead,
                "main_remote_exists": main_remote_exists,
                "main_ahead_count": main_ahead,
                "dirty_paths": dirty[:8],
                "dirty_count": len(dirty),
                "blocking_dirty_paths": blocking_dirty[:8],
                "blocking_dirty_count": len(blocking_dirty),
                "needs_kaizen_sync": bool(has_origin and (not kaizen_remote_exists or kaizen_ahead > 0 or pending_count > 0)),
                "needs_main_merge": bool(pending_count > 0 or (has_origin and main_ahead > 0)),
                **reload_info,
            })
        except Exception:
            pass
        return base

    def _push_synced_branches(
        self,
        *,
        git_root: Path,
        project_slug: str,
        sync_target: str = "kaizen",
        push_fn: Callable[..., dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Synchronized rest-round GitHub push: ALWAYS updates single `origin/kaizen` branch;
        pushes `origin/main` ONLY when `sync_target == 'main'` (never creates per-cycle branches/PRs)."""
        norm_target = "main" if str(sync_target or "").strip().lower() == "main" else "kaizen"
        effective_push_fn = push_fn or self._push_fn
        if effective_push_fn is not None:
            return effective_push_fn(
                git_root=git_root,
                project_slug=project_slug,
                sync_target=norm_target,
            )
        if os.environ.get("SF_KAIZEN_AUTO_PUSH", "1").strip().lower() in ("0", "false", "no"):
            return {
                "ok": True,
                "pushed": False,
                "sync_target": norm_target,
                "kaizen_pushed": False,
                "main_pushed": False,
                "pushed_remote": "",
                "reason": "auto_push_disabled",
                "error": "",
            }
        if not (git_root / ".git").exists():
            return {
                "ok": True,
                "pushed": False,
                "sync_target": norm_target,
                "kaizen_pushed": False,
                "main_pushed": False,
                "pushed_remote": "",
                "reason": "no_git_repo",
                "error": "",
            }
        rem = run_git(git_root, ["remote", "get-url", "origin"], timeout=10.0)
        remote_url = (rem.stdout or "").strip() if rem.returncode == 0 else ""
        if not remote_url:
            return {
                "ok": True,
                "pushed": False,
                "sync_target": norm_target,
                "kaizen_pushed": False,
                "main_pushed": False,
                "pushed_remote": "",
                "reason": "no_origin_remote",
                "error": "",
            }
        # Never hit real network remotes during unittest unless explicitly testing with local bare repo
        is_network_remote = remote_url.startswith(("http://", "https://", "ssh://", "git@"))
        if "unittest" in sys.modules and is_network_remote:
            return {
                "ok": True,
                "pushed": False,
                "sync_target": norm_target,
                "kaizen_pushed": False,
                "main_pushed": False,
                "pushed_remote": "",
                "reason": "unittest_remote_skipped",
                "error": "",
            }

        head_res = run_git(git_root, ["rev-parse", "HEAD"], timeout=10.0)
        head_sha = (head_res.stdout or "").strip() if head_res.returncode == 0 else ""
        cur_br_res = run_git(git_root, ["branch", "--show-current"], timeout=10.0)
        cur_br = (cur_br_res.stdout or "").strip() or "main"

        # 1) Update single rolling local `kaizen/live` branch to HEAD and push `origin/kaizen/live`
        # Using `kaizen/live` avoids Git D/F ref-lock conflicts with staged or legacy `kaizen/<axis>-<id>` branches!
        kz_branch = KAIZEN_SYNC_BRANCH
        kz_remote_label = f"origin/{kz_branch}"
        if cur_br != kz_branch and head_sha:
            br_res = run_git(git_root, ["branch", "-f", kz_branch, head_sha], timeout=15.0)
            if br_res.returncode != 0:
                return {
                    "ok": False,
                    "pushed": False,
                    "sync_target": norm_target,
                    "sha": head_sha,
                    "remote_url": remote_url,
                    "kaizen_pushed": False,
                    "kaizen_remote": "",
                    "main_pushed": False,
                    "main_remote": "",
                    "pushed_remote": "",
                    "reason": "",
                    "error": (br_res.stderr or br_res.stdout or f"git branch -f {kz_branch} failed").strip()[:260],
                }
        kz_push = run_git(git_root, ["push", "-u", "origin", kz_branch], timeout=60.0)
        if kz_push.returncode != 0:
            kz_push = run_git(git_root, ["push", "-u", "origin", kz_branch, "--force-with-lease"], timeout=60.0)
        kaizen_pushed = kz_push.returncode == 0
        kaizen_error = "" if kaizen_pushed else (kz_push.stderr or kz_push.stdout or f"git push origin {kz_branch} failed").strip()[:260]

        # 2) Push `origin/main` (strict fast-forward — NEVER force-push `main`) ONLY when sync_target == "main"
        main_pushed = False
        main_error = ""
        if norm_target == "main":
            m_push = run_git(git_root, ["push", "-u", "origin", cur_br], timeout=60.0)
            main_pushed = m_push.returncode == 0
            main_error = "" if main_pushed else (m_push.stderr or m_push.stdout or f"git push origin {cur_br} failed").strip()[:260]

        # 3) Record pushed_remote on merged cycles cleanly
        try:
            with self.db.transaction() as conn:
                if main_pushed:
                    conn.execute(
                        """
                        UPDATE kaizen_cycles
                           SET pushed_remote = ?
                         WHERE project_slug = ? AND status = 'merged'
                           AND (pushed_remote = '' OR pushed_remote = ? OR pushed_remote = 'origin/kaizen')
                        """,
                        (f"origin/{cur_br}", project_slug, kz_remote_label),
                    )
                elif kaizen_pushed:
                    conn.execute(
                        """
                        UPDATE kaizen_cycles
                           SET pushed_remote = ?
                         WHERE project_slug = ? AND status = 'merged'
                           AND pushed_remote = ''
                        """,
                        (kz_remote_label, project_slug),
                    )
        except Exception:
            pass

        ok = main_pushed if norm_target == "main" else kaizen_pushed
        pushed_remote = f"origin/{cur_br}" if main_pushed else (kz_remote_label if kaizen_pushed else "")
        return {
            "ok": ok,
            "pushed": bool(kaizen_pushed or main_pushed),
            "sync_target": norm_target,
            "sha": head_sha,
            "remote_url": remote_url,
            "kaizen_branch": kz_branch,
            "kaizen_pushed": kaizen_pushed,
            "kaizen_remote": kz_remote_label if kaizen_pushed else "",
            "main_pushed": main_pushed,
            "main_remote": f"origin/{cur_br}" if main_pushed else "",
            "pushed_remote": pushed_remote,
            "reason": "",
            "error": (main_error if (norm_target == "main" and not main_pushed) else kaizen_error),
        }

    def _apply_single_exported_branch(
        self,
        git_root: Path,
        export_branch: str,
        *,
        approved_by: str = "operator",
    ) -> dict[str, Any]:
        """Apply a verified branch under the repo lock, testing divergent histories off-index first."""
        def result(error: str = "", *, files: list[str] | None = None, already: bool = False) -> dict[str, Any]:
            return {
                "ok": not error, "already_merged": already, "conflict": bool(files),
                "conflict_files": files or [], "error": error,
            }

        tip = run_git(git_root, ["rev-parse", "--verify", f"{export_branch}^{{commit}}"], timeout=10.0)
        if tip.returncode:
            return result(f"Branch {export_branch} not found locally")
        sha = tip.stdout.strip()
        current = run_git(git_root, ["rev-parse", "--verify", "HEAD"])
        if current.returncode:
            return result(f"Cannot verify HEAD: {current.stderr[:200]}")
        head = current.stdout.strip()
        anc = run_git(git_root, ["merge-base", "--is-ancestor", sha, head], timeout=10.0)
        if anc.returncode == 0:
            return result(already=True)
        if anc.returncode != 1:
            return result(f"Cannot verify ancestry of {export_branch}: {anc.stderr[:200]}")
        parent = run_git(git_root, ["log", "-1", "--format=%s", f"{sha}^"])
        if parent.returncode:
            return result(f"Cannot verify parent of {export_branch}: {parent.stderr[:200]}")
        overlay = parent.stdout.strip().startswith(_OVERLAY_COMMIT_PREFIX)
        # A cherry-pick uses the snapshot parent as its base. A normal merge uses
        # the common ancestor. Never fold the operator's snapshot into live HEAD.
        args = ["merge-tree", "--write-tree", "--name-only", "--no-messages", "-z"]
        if overlay:
            args.append(f"--merge-base={sha}^")
        preview = run_git(git_root, [*args, head, sha])
        if run_git(git_root, ["rev-parse", "--verify", "HEAD"]).stdout.strip() != head:
            return result("HEAD changed during merge preview. Retry on the new HEAD.")
        tree, *paths = preview.stdout.split("\0")
        if preview.returncode:
            files = [p for p in paths if p] if preview.returncode == 1 else []
            if files:
                return result(f"Merge conflict ({export_branch}): {', '.join(files[:4])}", files=files)
            return result(f"Git merge preview failed ({export_branch}): {preview.stderr[:200]}")
        if overlay and tree == get_worktree_tree_sha(git_root, ref=head):
            return result(already=True)

        identity = ["-c", "user.name=SoftwareFactory Kaizen", "-c", "user.email=kaizen@softwarefactory.local"]
        if overlay:
            cmd = ["cherry-pick", sha]
        else:
            cmd = ["merge", "--ff", "-m", f"Merge {export_branch} (batch sync by {approved_by})", sha]
        applied = run_git(git_root, [*identity, *cmd])
        if applied.returncode == 0:
            return result()

        # An external edit can still race the preview. Never label unrelated
        # Git errors (e.g. an index lock) as content conflicts.
        unmerged = run_git(git_root, ["diff", "--name-only", "--diff-filter=U", "-z"])
        files = [p for p in unmerged.stdout.split("\0") if p] if not unmerged.returncode else []
        marker = "CHERRY_PICK_HEAD" if overlay else "MERGE_HEAD"
        active = run_git(git_root, ["rev-parse", "--verify", marker])
        if active.returncode == 0 and active.stdout.strip() == sha:
            aborted = run_git(git_root, [cmd[0], "--abort"])
            if aborted.returncode:
                raise RuntimeError(f"Cannot abort {cmd[0]} of {export_branch}: {aborted.stderr[:200]}")
        return result(f"{cmd[0]} failed ({export_branch}): {(applied.stderr or applied.stdout)[:200]}", files=files)

    def _mark_cycle_merge_conflict(
        self,
        cycle_id: str,
        *,
        branch: str,
        conflict_files: list[str],
        error: str,
    ) -> None:
        """Quarantine a conflicted exported branch out of `Merge tổng` so it never blocks subsequent syncs."""
        files_hint = ", ".join(conflict_files[:4]) if conflict_files else branch
        if len(conflict_files) > 4:
            files_hint += f" +{len(conflict_files) - 4}"
        summary = (
            f"Xung đột merge ({files_hint}) — đã tách khỏi hàng đợi Merge tổng; "
            "bấm 'Chạy lại' trên HEAD mới hoặc 'Bỏ qua'."
        )[:600]
        with self.db.transaction() as conn:
            conn.execute(
                """
                UPDATE kaizen_cycles
                   SET approval_status = 'merge_conflict',
                       failure_reason = 'merge_conflict',
                       rollback_reason = ?,
                       summary = ?
                 WHERE id = ? AND status = 'exported'
                """,
                (str(error or "")[:600], summary, cycle_id),
            )

    def _finalize_merged_batch_cycles(
        self,
        *,
        cycles: list[dict[str, Any]],
        project_slug: str,
        git_root: Path,
        merged_sha: str,
        h1_res: dict[str, Any],
        approved_by: str,
        now: str,
    ) -> list[dict[str, Any]]:
        """Persist DB updates, frontier promotion, lesson distillation, and branch cleanup for a verified batch merge."""
        if not cycles:
            return []
        last_snap_id = ""
        finalized: list[dict[str, Any]] = []
        for cyc in cycles:
            cid = str(cyc["id"])
            exp_branch = str(cyc.get("exported_branch") or "")
            if cyc.get("candidate_snapshot_id"):
                last_snap_id = str(cyc["candidate_snapshot_id"])
            opp_row = None
            if cyc.get("opportunity_id"):
                with self.db.connection() as conn:
                    r_opp = conn.execute("SELECT * FROM kaizen_opportunities WHERE id = ?", (cyc["opportunity_id"],)).fetchone()
                    if r_opp:
                        opp_row = self._hydrate_opportunity(dict(r_opp))
            distilled_rel = ""
            if opp_row:
                distilled_rel = self._distill_verified_win(
                    cycle_id=cid,
                    project_slug=project_slug,
                    opportunity=opp_row,
                    merged_sha=merged_sha,
                    pareto_verdict=cyc.get("pareto_verdict") or {},
                    tokens_used=int(cyc.get("tokens_used") or 0),
                )
                self._set_opportunity_state(opp_row["id"], status="merged", cycle_id=cid)
            summary = f"Gộp tổng ({approved_by}) → {merged_sha[:10]} (H1 PASS, đồng bộ Deploy & Push)"
            with self.db.transaction() as conn:
                conn.execute(
                    """
                    UPDATE kaizen_cycles
                       SET status = 'merged', outcome_class = ?, merged_sha = ?, approval_status = 'approved_merged',
                           approved_by = ?, approved_at = ?, post_merge_h1_json = ?,
                           distilled_note_path = ?, summary = ?
                     WHERE id = ?
                    """,
                    (
                        OUTCOME_MERGED,
                        merged_sha,
                        approved_by,
                        now,
                        json.dumps(h1_res, ensure_ascii=False),
                        distilled_rel,
                        summary,
                        cid,
                    ),
                )
                row = dict(conn.execute("SELECT * FROM kaizen_cycles WHERE id = ?", (cid,)).fetchone())
                if opp_row:
                    conn.execute(
                        "UPDATE kaizen_opportunities SET resolution_kind = 'auto_merged', checkpoint_path = '', checkpoint_cycle_id = '' WHERE id = ?",
                        (opp_row["id"],),
                    )
            finalized.append(self._hydrate_cycle(row))
            if exp_branch:
                run_git(git_root, ["branch", "-D", exp_branch])
        if last_snap_id:
            with self.db.transaction() as conn:
                conn.execute("UPDATE kaizen_snapshots SET is_frontier = 0 WHERE project_slug = ? AND is_frontier = 1", (project_slug,))
                conn.execute(
                    "UPDATE kaizen_snapshots SET is_frontier = 1, git_sha = ?, trigger_kind = 'merged' WHERE id = ?",
                    (merged_sha, last_snap_id),
                )
        self._record_director_usage(merged_delta=len(finalized))
        return finalized

    def _inspect_pending_merge_dirty_conflicts(
        self,
        git_root: Path,
        cycles: list[dict[str, Any]],
    ) -> tuple[list[str], list[str], bool, str]:
        """Inspect live dirty files against the exact paths touched by pending exported branches.

        Returns ``(all_dirty, blocking_dirty, touched_known, git_op)``.
        """
        all_dirty = _live_repo_dirty_paths(git_root)
        git_op = _live_repo_in_progress_git_op(git_root)
        if git_op:
            return all_dirty, (all_dirty if all_dirty else [f"<{git_op}>"]), True, git_op
        if not all_dirty:
            return [], [], True, ""
        if "<git-status-failed>" in all_dirty:
            return all_dirty, all_dirty, False, ""

        touched_union: set[str] = set()
        touched_known = True
        for cyc in cycles:
            exp_branch = str(cyc.get("exported_branch") or "").strip()
            fallback = list((cyc.get("immutable_guard") or {}).get("touched_paths") or [])
            branch_paths = _branch_effective_touched_paths(git_root, exp_branch, fallback_paths=fallback)
            if branch_paths is None:
                touched_known = False
                break
            touched_union.update(branch_paths)

        target_paths: list[str] | None = sorted(touched_union) if touched_known else None
        all_dirty, blocking_dirty, active_op = _live_repo_blocking_dirty_paths(
            git_root,
            target_paths,
            all_dirty=all_dirty,
        )
        return all_dirty, blocking_dirty, touched_known, active_op

    @staticmethod
    def _format_blocking_dirty_error(
        all_dirty: list[str],
        blocking_dirty: list[str],
        *,
        touched_known: bool,
        git_op: str,
        action_label: str = "merge tổng vào main",
    ) -> str:
        if git_op:
            return f"Live repo đang có thao tác git dở dang ({git_op}); hãy hoàn tất trước khi {action_label}."
        if "<git-status-failed>" in blocking_dirty or "<git-status-failed>" in all_dirty:
            return f"Không thể kiểm tra git status của live repo trước khi {action_label}."
        if not touched_known:
            return (
                f"Không xác định được danh sách file thay đổi của nhánh chờ gộp trong khi live repo có "
                f"{len(all_dirty)} file chưa commit ({', '.join(all_dirty[:4])}); hãy commit hoặc stash trước khi {action_label}."
            )
        return (
            f"Live repo đang có {len(blocking_dirty)} file chưa commit trùng với nhánh Kaizen chờ gộp "
            f"({', '.join(blocking_dirty[:4])}); hãy commit hoặc stash các file trùng này trước khi {action_label}."
        )

    def _run_h1_in_integration_worktree(
        self,
        *,
        git_root: Path,
        wt_path: Path,
        project_slug: str,
        profile: dict[str, Any],
        touched_paths: list[str],
        post_merge_verify_fn: Callable[[Path, dict[str, Any]], dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Run Post-Merge H1 verification inside a clean integration worktree (read-only deps symlinked)."""
        temp_links: list[Path] = []
        for rel_dep in ("node_modules", "app/node_modules", ".venv"):
            src = git_root / rel_dep
            dst = wt_path / rel_dep
            if src.is_dir() and dst.parent.is_dir() and not dst.exists() and not dst.is_symlink():
                try:
                    dst.symlink_to(src)
                    temp_links.append(dst)
                except OSError:
                    pass
        try:
            if post_merge_verify_fn is not None:
                return post_merge_verify_fn(wt_path, profile)
            return self._run_post_merge_h1_checks(wt_path, project_slug, profile, touched_paths)
        finally:
            for link in temp_links:
                if link.is_symlink():
                    try:
                        link.unlink()
                    except OSError:
                        pass

    def _fast_forward_live_from_verified_sha(
        self,
        *,
        git_root: Path,
        expected_head: str,
        verified_sha: str,
        action_label: str = "merge tổng vào main",
        require_main: bool = False,
    ) -> dict[str, Any]:
        """Atomically fast-forward live ``main`` to a clean-worktree-verified commit without touching unrelated WIP files."""
        if not verified_sha or verified_sha == expected_head:
            return {
                "ok": True,
                "merged_sha": expected_head,
                "dirty_paths": [],
                "blocking_dirty_paths": [],
                "error": "",
            }
        cur_head_res = run_git(git_root, ["rev-parse", "--verify", "HEAD"], timeout=10.0)
        cur_head = cur_head_res.stdout.strip() if cur_head_res.returncode == 0 else ""
        if cur_head != expected_head:
            return {
                "ok": False,
                "merged_sha": cur_head or expected_head,
                "dirty_paths": [],
                "blocking_dirty_paths": [],
                "error": "HEAD của live repo đã thay đổi trong lúc chạy kiểm thử H1; hãy thử Merge tổng lại.",
            }
        diff_res = run_git(git_root, ["diff", "--no-renames", "--name-only", "-z", expected_head, verified_sha], timeout=10.0)
        if diff_res.returncode != 0:
            return {
                "ok": False,
                "merged_sha": expected_head,
                "dirty_paths": [],
                "blocking_dirty_paths": [],
                "error": f"Không đọc được danh sách file của commit đã kiểm thử: {(diff_res.stderr or diff_res.stdout)[:200]}",
            }
        final_touched = _norm_rel_paths(diff_res.stdout.split("\0"))
        fresh_dirty, fresh_blocking, git_op = _live_repo_blocking_dirty_paths(
            git_root, final_touched, all_dirty=_live_repo_dirty_paths(git_root, include_generated=require_main),
        )
        if fresh_blocking:
            return {
                "ok": False,
                "merged_sha": expected_head,
                "dirty_paths": fresh_dirty,
                "blocking_dirty_paths": fresh_blocking,
                "error": self._format_blocking_dirty_error(
                    fresh_dirty,
                    fresh_blocking,
                    touched_known=True,
                    git_op=git_op,
                    action_label=action_label,
                ),
            }
        if require_main and (not _main_available(git_root)
                             or run_git(git_root, ["rev-parse", "--verify", "HEAD"]).stdout.strip() != expected_head):
            return {"ok": False, "error": "Main changed before publication"}
        ff_res = run_git(git_root, ["merge", "--ff-only", "--no-autostash", "--no-overwrite-ignore", verified_sha], timeout=30.0)
        if ff_res.returncode != 0:
            return {
                "ok": False,
                "merged_sha": expected_head,
                "dirty_paths": fresh_dirty,
                "blocking_dirty_paths": fresh_blocking or final_touched,
                "error": f"git merge --ff-only thất bại (file WIP được giữ nguyên): {(ff_res.stderr or ff_res.stdout).strip()[:260]}",
            }
        return {
            "ok": True,
            "merged_sha": verified_sha,
            "dirty_paths": fresh_dirty,
            "blocking_dirty_paths": [],
            "error": "",
        }

    def batch_merge_pending_cycles(
        self,
        project_slug: str = "factory",
        *,
        approved_by: str = "operator",
        post_merge_verify_fn: Callable[[Path, dict[str, Any]], dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Batch-merge ALL staged local `kaizen/*` branches via a clean integration worktree into live `main`.

        Applies pending branches and runs Post-Merge H1 verification (+ step-by-step isolation rollback on failure)
        entirely inside a temporary clean worktree, then atomically fast-forwards live `main` only after H1 passes.
        Unrelated uncommitted WIP files in the live repo are never committed, rolled back, or modified.
        """
        with self.db.connection() as conn:
            rows = conn.execute(
                """
                SELECT * FROM kaizen_cycles
                 WHERE project_slug = ?
                   AND status = 'exported'
                   AND exported_branch != ''
                   AND (approval_status = 'awaiting_merge_approval' OR approval_status = '')
                 ORDER BY created_at ASC
                """,
                (project_slug,),
            ).fetchall()
        pending = [self._hydrate_cycle(dict(r)) for r in rows]
        profile = self.get_or_create_profile(project_slug)
        pdir = self._resolve_project_dir(project_slug)
        git_root = resolve_git_root(pdir)
        now = utc_now_iso()

        if not (git_root / ".git").exists():
            return {
                "ok": True,
                "project_slug": project_slug,
                "merged_count": 0,
                "merged_cycle_ids": [],
                "rolled_back_cycle_ids": [],
                "skipped_conflicts": [],
                "merged_sha": "",
            }
        cur_head = run_git(git_root, ["rev-parse", "HEAD"]).stdout.strip()
        if not pending:
            return {
                "ok": True,
                "project_slug": project_slug,
                "merged_count": 0,
                "merged_cycle_ids": [],
                "rolled_back_cycle_ids": [],
                "skipped_conflicts": [],
                "merged_sha": cur_head,
            }

        lock = _get_repo_merge_lock(git_root)
        with lock:
            all_dirty, blocking_dirty, touched_known, git_op = self._inspect_pending_merge_dirty_conflicts(git_root, pending)
            if blocking_dirty:
                return {
                    "ok": False,
                    "project_slug": project_slug,
                    "merged_count": 0,
                    "merged_cycle_ids": [],
                    "rolled_back_cycle_ids": [],
                    "skipped_conflicts": [],
                    "dirty_paths": all_dirty,
                    "blocking_dirty_paths": blocking_dirty,
                    "error": self._format_blocking_dirty_error(
                        all_dirty,
                        blocking_dirty,
                        touched_known=touched_known,
                        git_op=git_op,
                        action_label="merge tổng vào main",
                    ),
                }

            batch_pre_head = run_git(git_root, ["rev-parse", "HEAD"]).stdout.strip()
            wt_path: Path | None = None
            wt_branch: str | None = None
            try:
                wt_run_id = new_id("kmerge")
                wt_info = self.wt.create_worktree(
                    project_dir=git_root,
                    project_id=f"{project_slug}_merge",
                    feature_id="integrate",
                    run_id=wt_run_id,
                    base_ref=batch_pre_head,
                    bootstrap_pnpm=False,
                )
                wt_path = Path(wt_info["worktree_path"])
                wt_branch = str(wt_info["worktree_branch"])

                applied: list[dict[str, Any]] = []
                skipped_conflicts: list[dict[str, Any]] = []
                combined_touched: list[str] = []

                for cyc in pending:
                    exp_branch = str(cyc["exported_branch"])
                    cyc_paths = _branch_effective_touched_paths(
                        wt_path,
                        exp_branch,
                        fallback_paths=list((cyc.get("immutable_guard") or {}).get("touched_paths") or []),
                    ) or list((cyc.get("immutable_guard") or {}).get("touched_paths") or [])
                    app_res = self._apply_single_exported_branch(wt_path, exp_branch, approved_by=approved_by)
                    if not app_res["ok"]:
                        c_files = list(app_res.get("conflict_files") or [])
                        if app_res.get("conflict"):
                            self._mark_cycle_merge_conflict(
                                cyc["id"],
                                branch=exp_branch,
                                conflict_files=c_files,
                                error=app_res["error"],
                            )
                        skipped_conflicts.append({
                            "cycle_id": cyc["id"],
                            "branch": exp_branch,
                            "conflict": bool(app_res.get("conflict")),
                            "conflict_files": c_files,
                            "error": app_res["error"],
                        })
                        continue
                    applied.append(cyc)
                    for p in cyc_paths:
                        if str(p) not in combined_touched:
                            combined_touched.append(str(p))

                if not applied:
                    return {
                        "ok": False,
                        "project_slug": project_slug,
                        "merged_count": 0,
                        "merged_cycle_ids": [],
                        "rolled_back_cycle_ids": [],
                        "skipped_conflicts": skipped_conflicts,
                        "merged_sha": batch_pre_head,
                        "error": skipped_conflicts[0]["error"] if skipped_conflicts else "No branches merged",
                    }

                def _verify_paths(paths: list[str]) -> dict[str, Any]:
                    assert wt_path is not None
                    return self._run_h1_in_integration_worktree(
                        git_root=git_root,
                        wt_path=wt_path,
                        project_slug=project_slug,
                        profile=profile,
                        touched_paths=paths,
                        post_merge_verify_fn=post_merge_verify_fn,
                    )

                h1_res = _verify_paths(combined_touched)
                verified_cycles: list[dict[str, Any]] = []
                verified_h1: dict[str, Any] = h1_res
                rolled_back_ids: list[str] = []

                if h1_res.get("ok"):
                    verified_cycles = list(applied)
                    verified_sha = run_git(wt_path, ["rev-parse", "HEAD"]).stdout.strip()
                else:
                    # Roll back ONLY the temporary integration worktree and isolate exact offending branch(es)
                    run_git(wt_path, ["reset", "--hard", batch_pre_head])
                    run_git(wt_path, ["clean", "-fd"])
                    if len(applied) == 1:
                        bad = applied[0]
                        rb_reason = f"Batch Post-Merge H1 failed (rc={h1_res.get('returncode')}): {str(h1_res.get('output') or '')[-300:]}"
                        with self.db.transaction() as conn:
                            conn.execute(
                                """
                                UPDATE kaizen_cycles
                                   SET status = 'rolled_back', outcome_class = ?, failure_reason = 'batch_h1_rollback',
                                       approval_status = 'rolled_back',
                                       approved_by = ?, approved_at = ?, post_merge_h1_json = ?,
                                       rollback_reason = ?, summary = ?
                                 WHERE id = ?
                                """,
                                (OUTCOME_ROLLED_BACK, approved_by, now, json.dumps(h1_res, ensure_ascii=False), rb_reason[:600], "Auto-rolled back after batch merge H1 failure", bad["id"]),
                            )
                        if bad.get("opportunity_id"):
                            self._set_opportunity_state(bad["opportunity_id"], status="superseded", cycle_id=bad["id"], cooldown_minutes=None)
                        self._record_director_usage(rollback_delta=1)
                        rolled_back_ids.append(bad["id"])
                        verified_sha = batch_pre_head
                    else:
                        good_cycles: list[dict[str, Any]] = []
                        last_good_h1: dict[str, Any] = {"ok": True}
                        for cyc in applied:
                            step_pre = run_git(wt_path, ["rev-parse", "HEAD"]).stdout.strip()
                            exp_branch = str(cyc["exported_branch"])
                            step_paths = _branch_effective_touched_paths(
                                wt_path,
                                exp_branch,
                                fallback_paths=list((cyc.get("immutable_guard") or {}).get("touched_paths") or []),
                            ) or list((cyc.get("immutable_guard") or {}).get("touched_paths") or [])
                            step_app = self._apply_single_exported_branch(wt_path, exp_branch, approved_by=approved_by)
                            if not step_app["ok"]:
                                c_files = list(step_app.get("conflict_files") or [])
                                if step_app.get("conflict"):
                                    self._mark_cycle_merge_conflict(
                                        cyc["id"],
                                        branch=exp_branch,
                                        conflict_files=c_files,
                                        error=step_app["error"],
                                    )
                                skipped_conflicts.append({
                                    "cycle_id": cyc["id"],
                                    "branch": exp_branch,
                                    "conflict": bool(step_app.get("conflict")),
                                    "conflict_files": c_files,
                                    "error": step_app["error"],
                                })
                                continue
                            step_h1 = _verify_paths(step_paths)
                            if step_h1.get("ok"):
                                good_cycles.append(cyc)
                                last_good_h1 = step_h1
                            else:
                                run_git(wt_path, ["reset", "--hard", step_pre])
                                run_git(wt_path, ["clean", "-fd"])
                                rb_reason = f"Batch isolation H1 failed (rc={step_h1.get('returncode')}): {str(step_h1.get('output') or '')[-300:]}"
                                with self.db.transaction() as conn:
                                    conn.execute(
                                        """
                                        UPDATE kaizen_cycles
                                           SET status = 'rolled_back', outcome_class = ?, failure_reason = 'batch_h1_rollback',
                                               approval_status = 'rolled_back',
                                               approved_by = ?, approved_at = ?, post_merge_h1_json = ?,
                                               rollback_reason = ?, summary = ?
                                         WHERE id = ?
                                        """,
                                        (OUTCOME_ROLLED_BACK, approved_by, now, json.dumps(step_h1, ensure_ascii=False), rb_reason[:600], "Auto-rolled back during batch H1 isolation", cyc["id"]),
                                    )
                                if cyc.get("opportunity_id"):
                                    self._set_opportunity_state(cyc["opportunity_id"], status="superseded", cycle_id=cyc["id"], cooldown_minutes=None)
                                self._record_director_usage(rollback_delta=1)
                                rolled_back_ids.append(cyc["id"])
                        verified_sha = run_git(wt_path, ["rev-parse", "HEAD"]).stdout.strip()
                        verified_cycles = good_cycles
                        verified_h1 = last_good_h1

                merged_cycles: list[dict[str, Any]] = []
                merged_sha = batch_pre_head
                if verified_cycles:
                    ff_res = self._fast_forward_live_from_verified_sha(
                        git_root=git_root,
                        expected_head=batch_pre_head,
                        verified_sha=verified_sha,
                        action_label="merge tổng vào main",
                    )
                    if not ff_res["ok"]:
                        return {
                            "ok": False,
                            "project_slug": project_slug,
                            "merged_count": 0,
                            "merged_cycle_ids": [],
                            "rolled_back_cycle_ids": rolled_back_ids,
                            "skipped_conflicts": skipped_conflicts,
                            "dirty_paths": ff_res.get("dirty_paths") or [],
                            "blocking_dirty_paths": ff_res.get("blocking_dirty_paths") or [],
                            "merged_sha": ff_res.get("merged_sha") or batch_pre_head,
                            "error": str(ff_res.get("error") or "Fast-forward merge failed"),
                        }
                    merged_sha = str(ff_res["merged_sha"])
                    merged_cycles = self._finalize_merged_batch_cycles(
                        cycles=verified_cycles,
                        project_slug=project_slug,
                        git_root=git_root,
                        merged_sha=merged_sha,
                        h1_res=verified_h1,
                        approved_by=approved_by,
                        now=now,
                    )
            finally:
                if wt_path is not None:
                    try:
                        self.wt.remove_worktree(
                            project_dir=git_root,
                            worktree_path=wt_path,
                            branch_name=wt_branch,
                            delete_branch=True,
                        )
                    except Exception:
                        pass

        return {
            "ok": bool(merged_cycles or not rolled_back_ids),
            "project_slug": project_slug,
            "merged_count": len(merged_cycles),
            "merged_cycle_ids": [c["id"] for c in merged_cycles],
            "rolled_back_cycle_ids": rolled_back_ids,
            "skipped_conflicts": skipped_conflicts,
            "merged_sha": merged_sha,
            "error": (
                ""
                if merged_cycles
                else (
                    "Post-Merge H1 failed — đã tự động rollback an toàn"
                    if rolled_back_ids
                    else (skipped_conflicts[0]["error"] if skipped_conflicts else "")
                )
            ),
        }

    def _queue_factory_auto_deploy(
        self,
        *,
        merged_sha: str,
        cycle_id: str = "",
        title: str = "",
        sync_target: str = "kaizen",
        merge_pending: bool = True,
        approved_by: str = "",
        requested_by: str = "kaizen_director",
        reason: str = "",
    ) -> dict[str, Any]:
        """Broadcast Factory-wide rest-round barrier so all parties finish current turns, then deploy & push together."""
        norm_target = "main" if str(sync_target or "").strip().lower() == "main" else "kaizen"
        default_reason = (
            f"Lượt nghỉ đồng bộ Merge tổng → main, Deploy & Push origin/main ({merged_sha[:10]})"
            if norm_target == "main"
            else f"Lượt nghỉ đồng bộ Deploy & Push origin/kaizen ({merged_sha[:10]})"
        )
        payload = self.deploy_coord.request_deploy(
            target_sha=merged_sha,
            requested_by=requested_by,
            cycle_id=cycle_id,
            title=title,
            reason=reason or default_reason,
            sync_target=norm_target,
            merge_pending=merge_pending,
            approved_by=approved_by,
            project_slug="factory",
        )
        with self._lock:
            self._pending_factory_deploy = {
                "sha": payload.get("target_sha") or merged_sha,
                "sync_target": payload.get("sync_target") or norm_target,
                "merge_pending": bool(payload.get("merge_pending")),
                "approved_by": str(payload.get("approved_by") or ""),
                "cycle_ids": list(payload.get("cycle_ids") or []),
                "titles": list(payload.get("titles") or []),
                "queued_at": payload.get("requested_at") or utc_now_iso(),
                "deploying": payload.get("status") == "deploying",
            }
        return payload

    def _has_active_chat_jobs(self) -> bool:
        try:
            with self.db.connection() as conn:
                cnt = conn.execute(
                    "SELECT COUNT(*) FROM chat_jobs WHERE status IN ('running', 'cancelling')"
                ).fetchone()[0]
                return int(cnt or 0) > 0
        except Exception:
            return False

    def _maybe_trigger_factory_auto_deploy(
        self,
        *,
        push_fn: Callable[..., dict[str, Any]] | None = None,
        post_merge_verify_fn: Callable[[Path, dict[str, Any]], dict[str, Any]] | None = None,
    ) -> dict[str, Any] | None:
        """Execute coordinated rest-round Batch Merge + GitHub Push + Live Deploy ONLY once ALL parties are idle."""
        if not self.deploy_coord.is_draining():
            return None
        counts = self._collect_active_deploy_parties()
        st = self.deploy_coord.get_status(active_counts=counts)
        if st.get("status") in ("deploying", "failed"):
            return None
        if st.get("waiting_on"):
            reason = (
                "draining_active_kaizen_workers"
                if counts.get("kaizen_director", 0) > 0 and counts.get("mission_engine", 0) == 0
                else f"waiting_for_parties: {', '.join(st['waiting_on'])}"
            )
            return {
                "triggered": False,
                "reason": reason,
                "waiting_on": st["waiting_on"],
                "active_counts": counts,
                "pending": st,
            }

        locked_payload = self.deploy_coord.mark_deploying()
        if locked_payload is None:
            return None

        sync_target = "main" if str(locked_payload.get("sync_target") or "").strip().lower() == "main" else "kaizen"
        merge_pending = bool(locked_payload.get("merge_pending"))
        approved_by = str(locked_payload.get("approved_by") or ("auto_kaizen" if sync_target == "kaizen" else "operator"))
        target_sha = str(locked_payload.get("target_sha") or "")

        with self._lock:
            if self._pending_factory_deploy is not None:
                self._pending_factory_deploy["deploying"] = True

        # Step 1: Synchronized Batch Merge of staged local `kaizen/*` branches inside the rest round
        batch_merge_res: dict[str, Any] = {
            "ok": True,
            "merged_count": 0,
            "merged_cycle_ids": [],
            "rolled_back_cycle_ids": [],
            "skipped_conflicts": [],
            "merged_sha": target_sha,
        }
        has_factory_git = (self.sf_root / ".git").exists()
        if has_factory_git:
            if sync_target == "main":
                live_dirty = _live_repo_dirty_paths(self.sf_root)
                syn_chk = _check_live_dirty_syntax_for_factory(self.sf_root, live_dirty)
                if not syn_chk["ok"]:
                    err_msg = str(syn_chk["error"])
                    self.deploy_coord.cancel_deploy(error=err_msg)
                    with self._lock:
                        self._pending_factory_deploy = None
                    return {
                        "triggered": False,
                        "ok": False,
                        "error": err_msg,
                        "dirty_paths": live_dirty,
                        "blocking_dirty_paths": syn_chk.get("bad_files") or [],
                        "syntax_error_paths": syn_chk.get("bad_files") or [],
                        "batch_merge": batch_merge_res,
                    }
            pending_exported = self.list_pending_merge_approvals("factory")
            if pending_exported:
                prof = self.get_or_create_profile("factory")
                should_merge = (sync_target == "main") or (
                    merge_pending
                    and prof.get("merge_policy") == "auto_merge_main"
                    and not _live_repo_dirty_paths(self.sf_root)
                )
                if should_merge:
                    batch_merge_res = self.batch_merge_pending_cycles(
                        "factory",
                        approved_by=approved_by,
                        post_merge_verify_fn=post_merge_verify_fn,
                    )
                    if sync_target == "main" and not batch_merge_res.get("ok"):
                        err_msg = str(batch_merge_res.get("error") or "Batch merge failed")
                        self.deploy_coord.cancel_deploy(error=err_msg)
                        with self._lock:
                            self._pending_factory_deploy = None
                        return {
                            "triggered": False,
                            "ok": False,
                            "error": err_msg,
                            "dirty_paths": batch_merge_res.get("dirty_paths") or [],
                            "blocking_dirty_paths": batch_merge_res.get("blocking_dirty_paths") or [],
                            "batch_merge": batch_merge_res,
                        }
            if batch_merge_res.get("merged_count", 0) > 0 and batch_merge_res.get("merged_sha"):
                target_sha = str(batch_merge_res["merged_sha"])
            elif not target_sha:
                head_r = run_git(self.sf_root, ["rev-parse", "HEAD"], timeout=5.0)
                if head_r.returncode == 0 and head_r.stdout.strip():
                    target_sha = head_r.stdout.strip()

        # Step 2: Synchronized GitHub Push (`origin/kaizen` ALWAYS; `origin/main` when sync_target == 'main')
        # MUST run BEFORE safe-reload-dashboard.sh restarts the server process!
        git_push_res: dict[str, Any] = {
            "ok": True,
            "pushed": False,
            "sync_target": sync_target,
            "kaizen_pushed": False,
            "main_pushed": False,
            "pushed_remote": "",
            "reason": "no_git_repo",
            "error": "",
        }
        if has_factory_git or push_fn is not None or self._push_fn is not None:
            skip_redundant_push = False
            if (
                has_factory_git
                and push_fn is None
                and self._push_fn is None
                and str(locked_payload.get("requested_by") or "") == "auto_kaizen_sync"
                and int(batch_merge_res.get("merged_count") or 0) == 0
                and sync_target == "main"
            ):
                gs_now = self.get_git_sync_status("factory")
                if gs_now.get("main_remote_exists") and int(gs_now.get("main_ahead_count") or 0) == 0 and int(gs_now.get("kaizen_ahead_count") or 0) == 0:
                    skip_redundant_push = True
                    git_push_res = {
                        "ok": True,
                        "pushed": False,
                        "sync_target": sync_target,
                        "sha": target_sha,
                        "kaizen_pushed": False,
                        "main_pushed": False,
                        "pushed_remote": "",
                        "reason": "already_up_to_date",
                        "error": "",
                    }
            if not skip_redundant_push:
                git_push_res = self._push_synced_branches(
                    git_root=self.sf_root,
                    project_slug="factory",
                    sync_target=sync_target,
                    push_fn=push_fn,
                )
            with self._lock:
                if git_push_res.get("pushed") or git_push_res.get("error"):
                    self._last_auto_push = {**git_push_res, "at": utc_now_iso()}
                if git_push_res.get("ok"):
                    self._auto_push_next_retry_at = 0.0

        # Persist pre-restart batch_merge + git_push results onto the barrier file so they survive server reload
        self.deploy_coord.record_sync_progress(
            target_sha=target_sha,
            batch_merge=batch_merge_res,
            git_push=git_push_res,
        )

        # If operator explicitly requested `main` push with 0 new local merges and git push failed hard, abort reload & surface error
        hard_push_failure = (
            sync_target == "main"
            and int(batch_merge_res.get("merged_count") or 0) == 0
            and not git_push_res.get("ok")
            and not git_push_res.get("reason")
            and bool(git_push_res.get("error"))
            and self._deploy_fn is None
        )
        if hard_push_failure:
            err_msg = str(git_push_res.get("error") or "GitHub push failed")
            self.deploy_coord.cancel_deploy(error=err_msg)
            with self._lock:
                self._pending_factory_deploy = None
            return {
                "triggered": True,
                "ok": False,
                "error": err_msg,
                "batch_merge": batch_merge_res,
                "git_push": git_push_res,
            }

        merged_cids = list(locked_payload.get("cycle_ids") or [])
        for cid in (batch_merge_res.get("merged_cycle_ids") or []):
            if cid not in merged_cids:
                merged_cids.append(cid)
        payload = {
            **locked_payload,
            "sha": target_sha,
            "target_sha": target_sha,
            "sync_target": sync_target,
            "cycle_ids": merged_cids,
            "batch_merge": batch_merge_res,
            "git_push": git_push_res,
        }

        # Step 3: Synchronized Live Deploy (injectable test hook or detached safe-reload-dashboard.sh)
        if self._deploy_fn is not None:
            try:
                res = self._deploy_fn(payload) or {"ok": True}
            except Exception as exc:
                res = {"ok": False, "error": str(exc)[:240]}
            if res.get("ok"):
                rec = self.deploy_coord.mark_deployed(
                    deployed_sha=payload["sha"],
                    result=res,
                    batch_merge=batch_merge_res,
                    git_push=git_push_res,
                )
                with self._lock:
                    self._last_factory_deploy = rec
                    self._pending_factory_deploy = None
                    if payload.get("sha"):
                        self._boot_head_sha = str(payload["sha"])
                    self._reload_first_needed_at = None
            else:
                self.deploy_coord.revert_to_draining(error=str(res.get("error") or "deploy failed"))
                with self._lock:
                    if self._pending_factory_deploy is not None:
                        self._pending_factory_deploy["deploying"] = False
            return {
                "triggered": True,
                "ok": bool(res.get("ok")),
                "payload": payload,
                "batch_merge": batch_merge_res,
                "git_push": git_push_res,
                "result": res,
            }

        script_path = self.sf_root / "scripts" / "safe-reload-dashboard.sh"
        if not script_path.is_file():
            rec = self.deploy_coord.mark_deployed(
                deployed_sha=payload["sha"],
                result={"ok": True, "reason": "reload_script_missing"},
                batch_merge=batch_merge_res,
                git_push=git_push_res,
            )
            with self._lock:
                self._last_factory_deploy = rec
                self._pending_factory_deploy = None
                if payload.get("sha"):
                    self._boot_head_sha = str(payload["sha"])
                self._reload_first_needed_at = None
            return {
                "triggered": True,
                "reload_skipped": True,
                "ok": bool(git_push_res.get("ok", True) or bool(git_push_res.get("reason"))),
                "reason": "reload_script_missing",
                "batch_merge": batch_merge_res,
                "git_push": git_push_res,
                "payload": payload,
            }

        log_dir = Path("/Volumes/WD_BLACK/System/Logs")
        try:
            log_dir.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass
        log_file = log_dir / "kaizen-auto-deploy.log"

        def _spawn_detached_reload() -> None:
            ok_dep = False
            rc_code = -1
            try:
                with log_file.open("a", encoding="utf-8") as lf:
                    lf.write(
                        f"\n=== [{utc_now_iso()}] Coordinated Sync Deploy ({sync_target}) SHA={payload.get('sha', '')[:10]} "
                        f"batch_merged={batch_merge_res.get('merged_count', 0)} pushed={git_push_res.get('pushed_remote') or 'none'} "
                        f"cycles={payload.get('cycle_ids')} (all parties drained: {counts}) ===\n"
                    )
                    lf.flush()
                    proc = subprocess.Popen(
                        ["/bin/bash", str(script_path), "--wait=300"],
                        cwd=str(self.sf_root),
                        stdout=lf,
                        stderr=lf,
                        stdin=subprocess.DEVNULL,
                        start_new_session=True,
                        env=_wd_black_env(),
                    )
                    rc_code = proc.wait()
                    ok_dep = rc_code == 0
            except Exception:
                ok_dep = False
            finally:
                if ok_dep:
                    rec = self.deploy_coord.mark_deployed(
                        deployed_sha=payload["sha"],
                        result={"ok": True, "returncode": rc_code},
                        batch_merge=batch_merge_res,
                        git_push=git_push_res,
                    )
                    with self._lock:
                        self._last_factory_deploy = rec
                        self._pending_factory_deploy = None
                        if payload.get("sha"):
                            self._boot_head_sha = str(payload["sha"])
                        self._reload_first_needed_at = None
                else:
                    self.deploy_coord.revert_to_draining(error=f"safe-reload exited rc={rc_code}")
                    with self._lock:
                        if self._pending_factory_deploy is not None:
                            self._pending_factory_deploy["deploying"] = False

        threading.Thread(
            target=_spawn_detached_reload,
            daemon=True,
            name=f"KaizenAutoDeploy-{str(payload.get('sha') or '')[:8]}",
        ).start()
        return {
            "triggered": True,
            "ok": True,
            "payload": payload,
            "batch_merge": batch_merge_res,
            "git_push": git_push_res,
        }

    def _auto_requeue_conflicted_cycles(self, project_slug: str = "factory") -> list[str]:
        """Automatically requeue quarantined merge-conflict cycles up to AUTO_REQUEUE_MAX_CONFLICTS per opportunity."""
        if AUTO_REQUEUE_MAX_CONFLICTS <= 0:
            return []
        with self.db.connection() as conn:
            rows = conn.execute(
                """
                SELECT id, opportunity_id FROM kaizen_cycles
                 WHERE project_slug = ?
                   AND status = 'exported'
                   AND exported_branch != ''
                   AND approval_status = 'merge_conflict'
                 ORDER BY created_at ASC
                 LIMIT 10
                """,
                (project_slug,),
            ).fetchall()
        requeued: list[str] = []
        for r in rows:
            opp_id = str(r["opportunity_id"] or "").strip()
            if not opp_id:
                continue
            with self.db.connection() as conn:
                prior = int(
                    conn.execute(
                        "SELECT COUNT(*) FROM kaizen_cycles WHERE opportunity_id = ? AND failure_reason = 'merge_conflict_requeued'",
                        (opp_id,),
                    ).fetchone()[0]
                    or 0
                )
            if prior >= AUTO_REQUEUE_MAX_CONFLICTS:
                continue
            try:
                res = self._auto_requeue_conflict_cycle_internal(str(r["id"]))
                if res.get("requeued"):
                    requeued.append(str(r["id"]))
            except Exception:
                continue
        return requeued

    def _maybe_auto_sync_factory(self, profile: dict[str, Any]) -> dict[str, Any]:
        """Zero-human Factory sync on heartbeat: requeue conflicts, push `origin/main` non-disruptively,
        and trigger coordinated reload only when runtime Python changed (idle immediately, or after max defer),
        while never interrupting active turns or loading dirty runtime WIP."""
        if profile.get("merge_policy") != "auto_merge_main":
            return {}
        if not (self.sf_root / ".git").exists():
            return {}
        if not _main_available(self.sf_root):
            return {"skipped": True, "reason": "main_unavailable"}

        summary: dict[str, Any] = {}
        requeued = self._auto_requeue_conflicted_cycles("factory")
        if requeued:
            summary["requeued_conflicts"] = requeued

        git_sync = self.get_git_sync_status("factory")
        counts = self._collect_active_deploy_parties()
        all_idle = all(int(v or 0) == 0 for v in counts.values())
        chat_busy = int(counts.get("chat_jobs") or 0) > 0
        pending_cnt = int(git_sync.get("pending_exported_count") or 0)
        blocking_dirty_cnt = int(git_sync.get("blocking_dirty_count") or 0)
        dirty_runtime_cnt = int(git_sync.get("dirty_runtime_count") or 0)
        needs_reload = bool(git_sync.get("needs_reload"))
        can_merge_pending = pending_cnt > 0 and blocking_dirty_cnt == 0
        wants_deploy = needs_reload or can_merge_pending

        auto_deploy_env_on = os.environ.get("SF_KAIZEN_AUTO_DEPLOY", "1").strip().lower() not in ("0", "false", "no")
        allow_auto_deploy = auto_deploy_env_on and (
            "unittest" not in sys.modules or self._deploy_fn is not None or self._push_fn is not None
        )
        with self._lock:
            first_needed = self._reload_first_needed_at
            next_retry = self._auto_push_next_retry_at
        waited_sec = (time.monotonic() - first_needed) if first_needed is not None else 0.0
        ready_to_deploy_now = (
            allow_auto_deploy
            and wants_deploy
            and dirty_runtime_cnt == 0
            and (all_idle or (not chat_busy and waited_sec >= AUTO_DEPLOY_MAX_DEFER_SECONDS))
        )

        # 1) Non-disruptive fast-forward push of committed `main` (never touches WIP files or pauses running workers)
        auto_push_env_on = os.environ.get("SF_KAIZEN_AUTO_PUSH", "1").strip().lower() not in ("0", "false", "no")
        if (
            auto_push_env_on
            and git_sync.get("has_origin")
            and int(git_sync.get("main_ahead_count") or 0) > 0
            and pending_cnt == 0
            and not ready_to_deploy_now
            and time.monotonic() >= next_retry
            and self._auto_push_lock.acquire(blocking=False)
        ):
            try:
                gp = self._push_synced_branches(
                    git_root=self.sf_root,
                    project_slug="factory",
                    sync_target="main",
                )
                with self._lock:
                    if gp.get("pushed") or gp.get("error"):
                        self._last_auto_push = {**gp, "at": utc_now_iso()}
                    if gp.get("ok"):
                        self._auto_push_next_retry_at = 0.0
                    elif not gp.get("reason"):
                        self._auto_push_next_retry_at = time.monotonic() + AUTO_PUSH_RETRY_COOLDOWN_SECONDS
                summary["git_push"] = gp
                if gp.get("error") and not gp.get("reason"):
                    self.notifier.notify_exception(
                        category="work_item_blocked",
                        project_slug="factory",
                        feature_id="kaizen.sync",
                        run_id=str(git_sync.get("head_sha") or "")[:12],
                        title="Kaizen auto-push origin/main thất bại",
                        details=str(gp.get("error") or ""),
                    )
            finally:
                self._auto_push_lock.release()

        # 2) Coordinated live reload (when Python runtime changed since boot or legacy exported branches await merge)
        if wants_deploy and allow_auto_deploy:
            if dirty_runtime_cnt > 0:
                summary["reload_deferred"] = "dirty_runtime_wip"
                summary["dirty_runtime_paths"] = list(git_sync.get("dirty_runtime_paths") or [])
            elif ready_to_deploy_now:
                live_dirty = _live_repo_dirty_paths(self.sf_root)
                syn_chk = _check_live_dirty_syntax_for_factory(self.sf_root, live_dirty) if live_dirty else {"ok": True}
                if not syn_chk["ok"]:
                    summary["reload_deferred"] = "dirty_syntax_error"
                    summary["error"] = str(syn_chk.get("error") or "")
                elif live_dirty and self._deploy_fn is None:
                    # safe-reload-dashboard.sh refuses ANY dirty git worktree (rc=1);
                    # never enter `draining` when the live repo is dirty or all background workers freeze.
                    summary["reload_deferred"] = "dirty_worktree_blocked"
                    summary["dirty_paths"] = live_dirty[:20]
                else:
                    head_sha = str(git_sync.get("head_sha") or "")
                    self._queue_factory_auto_deploy(
                        merged_sha=head_sha,
                        sync_target="main",
                        merge_pending=True,
                        approved_by="auto_kaizen",
                        requested_by="auto_kaizen_sync",
                        reason=f"Tự động đồng bộ & reload main ({head_sha[:10]})",
                    )
                    dep_res = self._maybe_trigger_factory_auto_deploy()
                    summary["deploy"] = dep_res
                    summary["triggered"] = bool(dep_res and dep_res.get("triggered"))
                    summary["draining"] = bool(self.deploy_coord.is_draining() or (dep_res and not dep_res.get("triggered") and dep_res.get("ok") is not False))

        return summary

    def request_sync_merge_deploy(
        self,
        project_slug: str = "factory",
        *,
        sync_target: str = "main",
        actor_ctx: ActorContext,
        push_fn: Callable[..., dict[str, Any]] | None = None,
        post_merge_verify_fn: Callable[[Path, dict[str, Any]], dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Single-button synchronized batch merge + rest-round deploy + GitHub push (`kaizen` or `main`)."""
        if not isinstance(actor_ctx, ActorContext):
            raise PermissionError("Authenticated ActorContext is required for sync-merge-deploy")
        resolved_actor = actor_ctx.validate_human()
        approved_by = resolved_actor.principal
        norm_target = str(sync_target or "main").strip().lower()
        if norm_target not in ("kaizen", "main"):
            raise ValueError(f"Invalid sync_target: {sync_target!r} (expected 'kaizen' or 'main')")
        with self.db.transaction() as conn:
            self.governance.record_audit(
                conn,
                entity_type="cycle",
                entity_id=f"sync:{project_slug}:{norm_target}",
                project_slug=project_slug,
                from_state="exported",
                to_state=f"sync_merge_deploy:{norm_target}",
                actor=resolved_actor,
                reason=f"request_sync_merge_deploy:{norm_target}",
            )

        pdir = self._resolve_project_dir(project_slug)
        git_root = resolve_git_root(pdir)
        pending = self.list_pending_merge_approvals(project_slug)
        if (git_root / ".git").exists():
            if pending:
                all_dirty, blocking_dirty, touched_known, git_op = self._inspect_pending_merge_dirty_conflicts(git_root, pending)
                if blocking_dirty:
                    return {
                        "ok": False,
                        "queued": False,
                        "error": self._format_blocking_dirty_error(
                            all_dirty,
                            blocking_dirty,
                            touched_known=touched_known,
                            git_op=git_op,
                            action_label="merge tổng",
                        ),
                        "dirty_paths": all_dirty,
                        "blocking_dirty_paths": blocking_dirty,
                        "pending_exported_count": len(pending),
                    }
            else:
                all_dirty = _live_repo_dirty_paths(git_root)
            if project_slug == "factory" and all_dirty:
                syn_chk = _check_live_dirty_syntax_for_factory(git_root, all_dirty)
                if not syn_chk["ok"]:
                    return {
                        "ok": False,
                        "queued": False,
                        "error": syn_chk["error"],
                        "dirty_paths": all_dirty,
                        "blocking_dirty_paths": syn_chk.get("bad_files") or [],
                        "syntax_error_paths": syn_chk.get("bad_files") or [],
                        "pending_exported_count": len(pending),
                    }

        # Non-factory downstream projects: batch-merge + synchronized single GitHub push immediately (no dashboard reload)
        if project_slug != "factory":
            bm = self.batch_merge_pending_cycles(
                project_slug,
                approved_by=approved_by,
                post_merge_verify_fn=post_merge_verify_fn,
            )
            if pending and not bm.get("ok"):
                return {
                    "ok": False,
                    "queued": False,
                    "project_slug": project_slug,
                    "sync_target": norm_target,
                    "batch_merge": bm,
                    "error": str(bm.get("error") or "Batch merge failed"),
                    "dirty_paths": bm.get("dirty_paths") or [],
                    "blocking_dirty_paths": bm.get("blocking_dirty_paths") or [],
                }
            gp = self._push_synced_branches(
                git_root=git_root,
                project_slug=project_slug,
                sync_target=norm_target,
                push_fn=push_fn,
            )
            return {
                "ok": bool(gp.get("ok", True) or bool(gp.get("reason"))),
                "queued": False,
                "triggered": True,
                "status": "completed",
                "project_slug": project_slug,
                "sync_target": norm_target,
                "batch_merge": bm,
                "git_push": gp,
                "git_sync": self.get_git_sync_status(project_slug),
                "error": "" if (gp.get("ok", True) or bool(gp.get("reason"))) else str(gp.get("error") or "GitHub push failed"),
            }

        # Factory: enter (or upgrade) the coordinated rest-round barrier (`DeployCoordinator`)
        head_sha = ""
        if (git_root / ".git").exists():
            hr = run_git(git_root, ["rev-parse", "HEAD"], timeout=5.0)
            if hr.returncode == 0:
                head_sha = hr.stdout.strip()
        self._queue_factory_auto_deploy(
            merged_sha=head_sha,
            sync_target=norm_target,
            merge_pending=True,
            approved_by=approved_by,
            requested_by=f"operator_sync_{norm_target}",
            reason=(
                f"Lượt nghỉ đồng bộ Merge tổng → main, Deploy & Push GitHub ({approved_by})"
                if norm_target == "main"
                else f"Lượt nghỉ đồng bộ Deploy & Push origin/kaizen ({approved_by})"
            ),
        )
        dep_res = self._maybe_trigger_factory_auto_deploy(
            push_fn=push_fn,
            post_merge_verify_fn=post_merge_verify_fn,
        )
        counts = self._collect_active_deploy_parties()
        dc_status = self.deploy_coord.get_status(active_counts=counts)
        if dep_res is None:
            return {
                "ok": True,
                "queued": True,
                "status": dc_status.get("status") or "deploying",
                "project_slug": "factory",
                "sync_target": norm_target,
                "waiting_on": dc_status.get("waiting_on") or [],
                "pending_exported_count": len(pending),
                "git_sync": self.get_git_sync_status("factory"),
                "deploy_coordination": dc_status,
            }
        if not dep_res.get("triggered"):
            if dep_res.get("ok") is False:
                return {
                    "ok": False,
                    "queued": False,
                    "status": "error",
                    "project_slug": "factory",
                    "sync_target": norm_target,
                    "error": str(dep_res.get("error") or "Sync failed"),
                    "dirty_paths": dep_res.get("dirty_paths") or [],
                    "blocking_dirty_paths": dep_res.get("blocking_dirty_paths") or [],
                    "batch_merge": dep_res.get("batch_merge"),
                    "git_sync": self.get_git_sync_status("factory"),
                    "deploy_coordination": dc_status,
                }
            return {
                "ok": True,
                "queued": True,
                "status": "draining",
                "project_slug": "factory",
                "sync_target": norm_target,
                "reason": str(dep_res.get("reason") or "waiting_for_parties"),
                "waiting_on": dep_res.get("waiting_on") or [],
                "pending_exported_count": len(pending),
                "git_sync": self.get_git_sync_status("factory"),
                "deploy_coordination": dc_status,
            }
        return {
            "ok": bool(dep_res.get("ok", True)),
            "queued": False,
            "triggered": True,
            "status": "deploying" if self.deploy_coord.is_draining() else "completed",
            "project_slug": "factory",
            "sync_target": norm_target,
            "batch_merge": dep_res.get("batch_merge"),
            "git_push": dep_res.get("git_push"),
            "deploy": dep_res,
            "error": str(dep_res.get("error") or ""),
            "git_sync": self.get_git_sync_status("factory"),
            "deploy_coordination": dc_status,
        }

    # ── Human Approval Gate for Merging Exported Branches into `main` ─────────

    def approve_merge_cycle(
        self,
        cycle_id: str,
        *,
        actor_ctx: ActorContext,
        push_main: bool = True,
        post_merge_verify_fn: Callable[[Path, dict[str, Any]], dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Human-approved merge of an exported Kaizen branch into `main` (+ Post-Merge H1 & automatic rollback)."""
        if not isinstance(actor_ctx, ActorContext):
            raise PermissionError("Authenticated ActorContext is required to approve merge")
        resolved_actor = actor_ctx.validate_human()
        approved_by = resolved_actor.principal
        with self.db.connection() as conn:
            raw = conn.execute("SELECT * FROM kaizen_cycles WHERE id = ?", (cycle_id,)).fetchone()
        if not raw:
            raise ValueError(f"Unknown Kaizen cycle: {cycle_id}")
        cyc = self._hydrate_cycle(dict(raw))
        if cyc["status"] != "exported" or not cyc.get("exported_branch"):
            raise ValueError(f"Cycle {cycle_id} is not awaiting branch merge approval (status={cyc['status']})")
        if cyc.get("approval_status") in ("approved_merged", "rejected"):
            raise ValueError(f"Cycle {cycle_id} already finalized (approval_status={cyc['approval_status']})")

        project_slug = cyc["project_slug"]
        export_branch = str(cyc["exported_branch"])
        profile = self.get_or_create_profile(project_slug)
        pdir = self._resolve_project_dir(project_slug)
        git_root = resolve_git_root(pdir)
        now = utc_now_iso()

        lock = _get_repo_merge_lock(git_root)
        with lock:
            all_dirty, blocking_dirty, touched_known, git_op = self._inspect_pending_merge_dirty_conflicts(git_root, [cyc])
            if blocking_dirty:
                return {
                    "ok": False,
                    "merged": False,
                    "error": self._format_blocking_dirty_error(
                        all_dirty,
                        blocking_dirty,
                        touched_known=touched_known,
                        git_op=git_op,
                        action_label="merge vào main",
                    ),
                    "dirty_paths": all_dirty,
                    "blocking_dirty_paths": blocking_dirty,
                }
            pre_head = run_git(git_root, ["rev-parse", "HEAD"]).stdout.strip()
            wt_path: Path | None = None
            wt_branch: str | None = None
            try:
                wt_run_id = new_id("kappr")
                wt_info = self.wt.create_worktree(
                    project_dir=git_root,
                    project_id=f"{project_slug}_merge",
                    feature_id="approve",
                    run_id=wt_run_id,
                    base_ref=pre_head,
                    bootstrap_pnpm=False,
                )
                wt_path = Path(wt_info["worktree_path"])
                wt_branch = str(wt_info["worktree_branch"])

                cyc_paths = _branch_effective_touched_paths(
                    wt_path,
                    export_branch,
                    fallback_paths=list((cyc.get("immutable_guard") or {}).get("touched_paths") or []),
                ) or list((cyc.get("immutable_guard") or {}).get("touched_paths") or [])
                app_res = self._apply_single_exported_branch(wt_path, export_branch, approved_by=approved_by)
                if not app_res["ok"]:
                    c_files = list(app_res.get("conflict_files") or [])
                    if app_res.get("conflict"):
                        self._mark_cycle_merge_conflict(
                            cycle_id,
                            branch=export_branch,
                            conflict_files=c_files,
                            error=app_res["error"],
                        )
                    return {
                        "ok": False,
                        "merged": False,
                        "conflict": bool(app_res.get("conflict")),
                        "conflict_files": c_files,
                        "error": app_res["error"],
                    }

                # Post-Merge H1 verification inside clean integration worktree (never resets live repo!)
                h1_res = self._run_h1_in_integration_worktree(
                    git_root=git_root,
                    wt_path=wt_path,
                    project_slug=project_slug,
                    profile=profile,
                    touched_paths=cyc_paths,
                    post_merge_verify_fn=post_merge_verify_fn,
                )

                if not h1_res.get("ok"):
                    rb_reason = f"Post-merge H1 verification failed (rc={h1_res.get('returncode')}): {str(h1_res.get('output') or '')[-300:]}"
                    with self.db.transaction() as conn:
                        conn.execute(
                            """
                            UPDATE kaizen_cycles
                               SET status = 'rolled_back', outcome_class = ?, failure_reason = 'approved_merge_h1_rollback',
                                   approval_status = 'rolled_back',
                                   approved_by = ?, approved_at = ?, post_merge_h1_json = ?,
                                   rollback_reason = ?, summary = ?
                             WHERE id = ?
                            """,
                            (OUTCOME_ROLLED_BACK, approved_by, now, json.dumps(h1_res, ensure_ascii=False), rb_reason[:600], "Auto-rolled back after human-approved merge H1 failure", cycle_id),
                        )
                        row = dict(conn.execute("SELECT * FROM kaizen_cycles WHERE id = ?", (cycle_id,)).fetchone())
                    if cyc.get("opportunity_id"):
                        self._set_opportunity_state(cyc["opportunity_id"], status="superseded", cycle_id=cycle_id, cooldown_minutes=None)
                    self._record_director_usage(rollback_delta=1)
                    return {"ok": True, "merged": False, "rolled_back": True, "cycle": self._hydrate_cycle(row)}

                verified_sha = run_git(wt_path, ["rev-parse", "HEAD"]).stdout.strip()
                ff_res = self._fast_forward_live_from_verified_sha(
                    git_root=git_root,
                    expected_head=pre_head,
                    verified_sha=verified_sha,
                    action_label="merge vào main",
                )
                if not ff_res["ok"]:
                    return {
                        "ok": False,
                        "merged": False,
                        "dirty_paths": ff_res.get("dirty_paths") or [],
                        "blocking_dirty_paths": ff_res.get("blocking_dirty_paths") or [],
                        "error": str(ff_res.get("error") or "Fast-forward merge failed"),
                    }
                merged_sha = str(ff_res["merged_sha"])
                main_pushed = False
                if push_main:
                    rem = run_git(git_root, ["remote", "get-url", "origin"])
                    if rem.returncode == 0 and rem.stdout.strip():
                        cur_br = run_git(git_root, ["branch", "--show-current"]).stdout.strip() or "main"
                        pr = run_git(git_root, ["push", "origin", cur_br], timeout=60.0)
                        main_pushed = pr.returncode == 0
                # Clean up merged local branch best-effort
                run_git(git_root, ["branch", "-d", export_branch])
            finally:
                if wt_path is not None:
                    try:
                        self.wt.remove_worktree(
                            project_dir=git_root,
                            worktree_path=wt_path,
                            branch_name=wt_branch,
                            delete_branch=True,
                        )
                    except Exception:
                        pass

        # Promote candidate snapshot to frontier if present & distill verified win
        with self.db.transaction() as conn:
            if cyc.get("candidate_snapshot_id"):
                conn.execute("UPDATE kaizen_snapshots SET is_frontier = 0 WHERE project_slug = ? AND is_frontier = 1", (project_slug,))
                conn.execute(
                    "UPDATE kaizen_snapshots SET is_frontier = 1, git_sha = ?, trigger_kind = 'merged' WHERE id = ?",
                    (merged_sha, cyc["candidate_snapshot_id"]),
                )
        opp_row = None
        if cyc.get("opportunity_id"):
            with self.db.connection() as conn:
                r_opp = conn.execute("SELECT * FROM kaizen_opportunities WHERE id = ?", (cyc["opportunity_id"],)).fetchone()
                if r_opp:
                    opp_row = self._hydrate_opportunity(dict(r_opp))
        distilled_rel = ""
        if opp_row:
            distilled_rel = self._distill_verified_win(
                cycle_id=cycle_id,
                project_slug=project_slug,
                opportunity=opp_row,
                merged_sha=merged_sha,
                pareto_verdict=cyc.get("pareto_verdict") or {},
                tokens_used=int(cyc.get("tokens_used") or 0),
            )
            self._set_opportunity_state(opp_row["id"], status="merged", cycle_id=cycle_id)

        summary = (
            f"Approved by {approved_by} & merged {merged_sha[:10]} into main (Post-Merge H1 PASS"
            + (", pushed origin/main)" if main_pushed else ")")
        )
        with self.db.transaction() as conn:
            conn.execute(
                """
                UPDATE kaizen_cycles
                   SET status = 'merged', outcome_class = ?, merged_sha = ?, approval_status = 'approved_merged',
                       approved_by = ?, approved_at = ?, post_merge_h1_json = ?,
                       distilled_note_path = ?, summary = ?
                 WHERE id = ?
                """,
                (
                    OUTCOME_MERGED,
                    merged_sha,
                    approved_by,
                    now,
                    json.dumps(h1_res, ensure_ascii=False),
                    distilled_rel,
                    summary,
                    cycle_id,
                ),
            )
            row = dict(conn.execute("SELECT * FROM kaizen_cycles WHERE id = ?", (cycle_id,)).fetchone())
            if opp_row:
                conn.execute(
                    "UPDATE kaizen_opportunities SET resolution_kind = 'auto_merged', checkpoint_path = '', checkpoint_cycle_id = '' WHERE id = ?",
                    (opp_row["id"],),
                )
            self.governance.record_audit(
                conn,
                entity_type="cycle",
                entity_id=cycle_id,
                project_slug=project_slug,
                from_state="exported",
                to_state="merged",
                actor=resolved_actor,
                reason=f"approve_merge_cycle:{merged_sha[:12]}",
                observed_tree_sha=merged_sha,
            )
        self._record_director_usage(merged_delta=1)
        return {
            "ok": True,
            "merged": True,
            "rolled_back": False,
            "main_pushed": main_pushed,
            "needs_server_reload": project_slug == "factory",
            "cycle": self._hydrate_cycle(row),
        }

    def reject_merge_cycle(
        self,
        cycle_id: str,
        *,
        actor_ctx: ActorContext,
        reason: str = "",
    ) -> dict[str, Any]:
        """Human rejection of an exported Kaizen branch (never touches `main`, cleans local branch)."""
        if not isinstance(actor_ctx, ActorContext):
            raise PermissionError("Authenticated ActorContext is required to reject merge")
        resolved_actor = actor_ctx.validate_human()
        rejected_by = resolved_actor.principal
        with self.db.connection() as conn:
            raw = conn.execute("SELECT * FROM kaizen_cycles WHERE id = ?", (cycle_id,)).fetchone()
        if not raw:
            raise ValueError(f"Unknown Kaizen cycle: {cycle_id}")
        cyc = self._hydrate_cycle(dict(raw))
        if cyc["status"] != "exported":
            raise ValueError(f"Cycle {cycle_id} is not awaiting branch approval (status={cyc['status']})")

        export_branch = str(cyc.get("exported_branch") or "")
        if export_branch:
            try:
                pdir = self._resolve_project_dir(cyc["project_slug"])
                git_root = resolve_git_root(pdir)
                run_git(git_root, ["branch", "-D", export_branch])
            except Exception:
                pass

        now = utc_now_iso()
        rej_summary = f"Rejected by {rejected_by}: {reason or 'Operator declined merge to main'}"[:600]
        with self.db.transaction() as conn:
            conn.execute(
                """
                UPDATE kaizen_cycles
                   SET status = 'discarded', outcome_class = ?, failure_reason = 'operator_rejected_branch',
                       approval_status = 'rejected',
                       approved_by = ?, approved_at = ?, summary = ?
                 WHERE id = ?
                """,
                (OUTCOME_REJECTED, rejected_by, now, rej_summary, cycle_id),
            )
            row = dict(conn.execute("SELECT * FROM kaizen_cycles WHERE id = ?", (cycle_id,)).fetchone())
            self.governance.record_audit(
                conn,
                entity_type="cycle",
                entity_id=cycle_id,
                project_slug=cyc["project_slug"],
                from_state="exported",
                to_state="rejected",
                actor=resolved_actor,
                reason=str(reason or "operator_rejected_branch")[:400],
            )
        if cyc.get("opportunity_id"):
            # Operator explicitly rejected -> permanently retire (`superseded`), never auto-retry!
            self._set_opportunity_state(cyc["opportunity_id"], status="superseded", cycle_id=cycle_id, cooldown_minutes=None)
            self._clear_opportunity_checkpoint(str(cyc["opportunity_id"]))
        self._record_director_usage(discarded_delta=1)
        return {"ok": True, "rejected": True, "cycle": self._hydrate_cycle(row)}

    def requeue_conflict_cycle(
        self,
        cycle_id: str,
        *,
        actor_ctx: ActorContext,
    ) -> dict[str, Any]:
        """Human-initiated retire of a conflicted exported branch and reopen on fresh HEAD."""
        if not isinstance(actor_ctx, ActorContext):
            raise PermissionError("Authenticated ActorContext is required to requeue conflicted cycle")
        resolved_actor = actor_ctx.validate_human()
        return self._requeue_conflict_cycle_impl(cycle_id, resolved_actor=resolved_actor)

    def _auto_requeue_conflict_cycle_internal(self, cycle_id: str) -> dict[str, Any]:
        """Explicitly non-human internal automation hook for bounded merge-conflict auto-requeue."""
        return self._requeue_conflict_cycle_impl(
            cycle_id,
            resolved_actor=ActorContext(principal="director:auto_requeue", source="internal"),
        )

    def _requeue_conflict_cycle_impl(
        self,
        cycle_id: str,
        *,
        resolved_actor: ActorContext,
    ) -> dict[str, Any]:
        requested_by = resolved_actor.principal
        with self.db.connection() as conn:
            raw = conn.execute("SELECT * FROM kaizen_cycles WHERE id = ?", (cycle_id,)).fetchone()
        if not raw:
            raise ValueError(f"Unknown Kaizen cycle: {cycle_id}")
        cyc = self._hydrate_cycle(dict(raw))
        if cyc["status"] != "exported" or cyc.get("approval_status") != "merge_conflict":
            raise ValueError(f"Cycle {cycle_id} is not a quarantined merge conflict")

        export_branch = str(cyc.get("exported_branch") or "")
        if export_branch:
            try:
                pdir = self._resolve_project_dir(cyc["project_slug"])
                git_root = resolve_git_root(pdir)
                run_git(git_root, ["branch", "-D", export_branch])
            except Exception:
                pass

        now = utc_now_iso()
        summary = f"Đã mở lại hàng đợi trên HEAD mới sau xung đột merge ({requested_by})"[:600]
        opp_id = str(cyc.get("opportunity_id") or "")
        reopened_opp = False
        with self.db.transaction() as conn:
            conn.execute(
                """
                UPDATE kaizen_cycles
                   SET status = 'deferred',
                       outcome_class = ?,
                       failure_reason = 'merge_conflict_requeued',
                       approval_status = 'requeued_after_conflict',
                       approved_by = ?,
                       approved_at = ?,
                       summary = ?
                 WHERE id = ?
                """,
                (OUTCOME_DEFERRED, requested_by, now, summary, cycle_id),
            )
            row = dict(conn.execute("SELECT * FROM kaizen_cycles WHERE id = ?", (cycle_id,)).fetchone())
            self.governance.record_audit(
                conn,
                entity_type="cycle",
                entity_id=cycle_id,
                project_slug=cyc["project_slug"],
                from_state="merge_conflict",
                to_state="requeued_after_conflict",
                actor=resolved_actor,
                reason="requeue_conflict_cycle",
            )
            if opp_id:
                cur = conn.execute(
                    """
                    UPDATE kaizen_opportunities
                       SET status = 'open',
                           cooldown_until = NULL,
                           attempt_count = MAX(0, attempt_count - 1),
                           checkpoint_path = '',
                           checkpoint_cycle_id = '',
                           updated_at = ?
                     WHERE id = ?
                    """,
                    (now, opp_id),
                )
                reopened_opp = cur.rowcount > 0
        return {
            "ok": True,
            "requeued": True,
            "opportunity_id": opp_id,
            "opportunity_reopened": reopened_opp,
            "cycle": self._hydrate_cycle(row),
        }

    # ── Two-Tier Governance Proposal Inbox & Multi-Project Read-Only Scanner ─

    def list_active_project_slugs(self) -> list[str]:
        """List active SoftwareFactory project slugs (always putting `factory` first)."""
        slugs: list[str] = ["factory"]
        try:
            with self.db.connection() as conn:
                rows = conn.execute(
                    "SELECT slug FROM projects_ref WHERE status = 'active' ORDER BY slug"
                ).fetchall()
            for r in rows:
                s = str(r["slug"] or "").strip()
                if s and s not in slugs:
                    slugs.append(s)
        except Exception:
            pass
        return slugs

    def list_proposals(
        self,
        *,
        project_slug: str = "",
        state: str = "",
        limit: int = 50,
    ) -> dict[str, Any]:
        items = self.governance.list_proposals(project_slug=project_slug, state=state, limit=limit)
        counts = self.governance.proposal_counts(project_slug=project_slug)
        return {
            "ok": True,
            "project_slug": project_slug or "all",
            "state": state or "all",
            "counts": counts,
            "proposals": items,
            "active_projects": self.list_active_project_slugs(),
        }

    def approve_proposal(
        self,
        proposal_id: str,
        *,
        actor_ctx: ActorContext,
        expected_version: int | None = None,
        note: str = "",
    ) -> dict[str, Any]:
        if not isinstance(actor_ctx, ActorContext):
            raise PermissionError("Authenticated ActorContext is required to approve proposal")
        actor_ctx.validate_human()
        with self.db.connection() as conn:
            row = conn.execute("SELECT project_slug FROM kaizen_proposals WHERE id = ?", (proposal_id,)).fetchone()
        if not row:
            raise ValueError(f"Unknown proposal: {proposal_id}")
        slug = str(row["project_slug"])
        try:
            repo_root: Path | None = self._resolve_project_dir(slug)
        except Exception:
            repo_root = None
        return self.governance.approve_proposal(
            proposal_id,
            actor=actor_ctx,
            repo_root=repo_root,
            expected_version=expected_version,
            note=note,
        )

    def reject_proposal(
        self,
        proposal_id: str,
        *,
        actor_ctx: ActorContext,
        reason: str,
        expected_version: int | None = None,
    ) -> dict[str, Any]:
        if not isinstance(actor_ctx, ActorContext):
            raise PermissionError("Authenticated ActorContext is required to reject proposal")
        actor_ctx.validate_human()
        return self.governance.reject_proposal(
            proposal_id,
            actor=actor_ctx,
            reason=reason,
            expected_version=expected_version,
        )

    def reopen_proposal(
        self,
        proposal_id: str,
        *,
        actor_ctx: ActorContext,
        reason: str = "reopened_by_operator",
    ) -> dict[str, Any]:
        if not isinstance(actor_ctx, ActorContext):
            raise PermissionError("Authenticated ActorContext is required to reopen proposal")
        actor_ctx.validate_human()
        return self.governance.reopen_proposal(
            proposal_id,
            actor=actor_ctx,
            reason=reason,
        )

    def list_governance_audit(self, *, project_slug: str = "", limit: int = 50) -> dict[str, Any]:
        return {
            "ok": True,
            "project_slug": project_slug or "all",
            "audit": self.governance.list_audit(project_slug=project_slug, limit=limit),
        }

    def scan_active_projects_for_proposals(
        self,
        *,
        project_slug: str = "",
        include_factory: bool = True,
        max_proposals_per_project: int = 3,
    ) -> dict[str, Any]:
        """Zero-token read-only multi-project scan emitting quarantined Tier 2 proposals (never auto-executes)."""
        try:
            self.db.sync_projects_from_manifest(self.sf_root)
        except Exception:
            pass
        if project_slug and project_slug != "all":
            targets = [project_slug]
        else:
            targets = self.list_active_project_slugs()
            if not include_factory:
                targets = [s for s in targets if s != "factory"]

        scanned: list[dict[str, Any]] = []
        total_upserted = 0
        for slug in targets:
            try:
                pdir = self._resolve_project_dir(slug)
                validate_canonical_project_root(pdir, allowed_roots=(self.sf_root,))
            except Exception as exc:
                scanned.append({"project_slug": slug, "ok": False, "skipped": True, "reason": str(exc)[:160], "proposals": 0})
                continue

            # Ensure external project profiles exist safely in `auto_branch` mode (never auto_merge_main)
            if slug != "factory":
                try:
                    prof = self.get_or_create_profile(slug)
                    if prof.get("merge_policy") == "auto_merge_main":
                        self.upsert_profile(slug, {"merge_policy": "auto_branch"})
                except Exception:
                    pass

            candidates = scan_project_pattern_proposals(
                slug,
                pdir,
                max_proposals=max_proposals_per_project,
            )
            saved_ids: list[str] = []
            for cand in candidates:
                up = self.governance.upsert_proposal(slug, cand, repo_root=pdir)
                if up is not None:
                    saved_ids.append(up["id"])
                    total_upserted += 1
            scanned.append({
                "project_slug": slug,
                "ok": True,
                "has_git": (pdir / ".git").exists(),
                "proposals_found": len(candidates),
                "proposals_saved": len(saved_ids),
                "proposal_ids": saved_ids,
            })

        return {
            "ok": True,
            "projects_scanned": len(scanned),
            "proposals_saved": total_upserted,
            "counts": self.governance.proposal_counts(),
            "results": scanned,
        }

    # ── Background Infinite Loop Scheduler & Heartbeat Tick ───────────────────

    def _enroll_long_term_website_projects(self) -> list[str]:
        """Auto-enroll projects created by Long-Horizon Website Missions into branch-first 24/7 Kaizen."""
        enrolled: list[str] = []
        try:
            with self.db.connection() as conn:
                rows = conn.execute(
                    """
                    SELECT DISTINCT project_slug, target_url
                      FROM missions
                     WHERE playbook_key = 'website-reverse-engineer' AND status = 'completed'
                       AND project_slug != '' AND target_url != ''
                     ORDER BY updated_at DESC
                    """
                ).fetchall()
        except Exception:
            return enrolled
        for r in rows:
            slug = str(r["project_slug"] or "").strip()
            turl = str(r["target_url"] or "").strip()
            if not slug:
                continue
            try:
                # Only run_cycle may initialize Git, after it holds the project slot.
                self._resolve_project_dir(slug)
                prof = self.get_or_create_profile(slug)
                refs = list(prof.get("reference_urls") or [])
                if turl and turl not in refs:
                    refs.append(turl)
                    self.upsert_profile(slug, {"reference_urls": refs})
                enrolled.append(slug)
            except Exception:
                continue
        return enrolled

    def tick_once(
        self,
        *,
        force_resource: bool = False,
        spawn_parallel: bool = False,
    ) -> dict[str, Any]:
        """24/7 Heartbeat: Factory-First self-optimization from sessions/feedback/errors/website-missions before other projects.

        When `spawn_parallel=True` (used by the 24/7 background scheduler), dispatches up to `max_parallel_cycles`
        (default 4) concurrent isolated-worktree cycles without blocking the heartbeat loop.
        """
        state = self._ensure_director_row()
        now = utc_now_iso()
        if not state["enabled"]:
            return {"ok": True, "skipped": True, "reason": "director_disabled"}

        focus_mode = str(state.get("focus_mode") or "factory_first")
        factory_has_git = (self.sf_root / ".git").exists()

        # Auto-Discovery: ALWAYS ensure `factory` profile exists when git repo is present.
        # Under `factory_first` / `factory_only`, do NOT auto-enable downstream projects —
        # their sessions, errors, and website-rebuild missions feed Factory's self-optimization first!
        try:
            self.db.sync_projects_from_manifest(self.sf_root)
            if factory_has_git:
                self.get_or_create_profile("factory")
            if focus_mode == "all_projects":
                with self.db.connection() as conn:
                    active_slugs = [
                        str(r["slug"])
                        for r in conn.execute(
                            """SELECT slug FROM projects_ref p WHERE status = 'active'
                               AND NOT EXISTS (SELECT 1 FROM missions m WHERE m.project_slug = p.slug
                                               AND m.status != 'completed')
                               ORDER BY CASE WHEN slug = 'factory' THEN 0 ELSE 1 END ASC, slug ASC"""
                        ).fetchall()
                    ]
                for slug in active_slugs:
                    try:
                        pdir = self._resolve_project_dir(slug)
                        if slug == "factory" and not (pdir / ".git").exists():
                            continue
                        self.get_or_create_profile(slug)
                    except Exception:
                        continue
                self._enroll_long_term_website_projects()
        except Exception:
            pass

        with self.db.connection() as conn:
            profiles = [
                self._hydrate_profile(dict(r))
                for r in conn.execute(
                    """
                    SELECT * FROM kaizen_profiles
                     WHERE enabled = 1
                     ORDER BY CASE WHEN project_slug = 'factory' THEN 0 ELSE 1 END ASC, updated_at ASC
                    """
                ).fetchall()
            ]
        if focus_mode == "factory_only":
            profiles = [p for p in profiles if p["project_slug"] == "factory"]
        elif not profiles:
            seed_slugs = ["factory"] if focus_mode == "factory_first" else list(DEFAULT_PILOT_PROFILES.keys())
            for slug in seed_slugs:
                try:
                    pdir = self._resolve_project_dir(slug)
                    if slug == "factory" and not (pdir / ".git").exists():
                        continue
                    profile = self.get_or_create_profile(slug)
                    if profile["enabled"]:
                        profiles.append(profile)
                except Exception:
                    pass

        admitted_now, _defer_preview, gov_preview = self.check_resource_admission(force_resource=force_resource)
        max_parallel = max(1, min(MAX_PARALLEL_CYCLES_LIMIT, int(state.get("max_parallel_cycles") or DEFAULT_MAX_PARALLEL_CYCLES)))
        with self._lock:
            active_now = len(self._active_cycle_slots) + len(self._pending_workers)
        tick_summary: dict[str, Any] = {
            "ticked_at": now,
            "focus_mode": focus_mode,
            "token_limit_unlimited": bool(state.get("token_limit_unlimited")),
            "max_parallel_cycles": max_parallel,
            "active_parallel_cycles": active_now,
            "spawned_count": 0,
            "ram_available_mb": gov_preview.get("ram_available_mb"),
            "min_free_ram_mb": self.min_free_ram_mb,
            "ram_admitted": admitted_now,
            "gateway_routing": resolve_asymmetric_gateway_roles(self._list_verified_gateways()),
            "results": [],
            "factory_signals": None,
            "factory_self_audit": None,
        }

        # 0) Factory-Wide Coordinated Deploy Rendezvous Gate:
        # If ANY party requested a deploy (`DeployCoordinator.is_draining()`), DO NOT start Scout,
        # Self-Audit, or new Kaizen cycles — wait until ALL parties finish their current turns and deploy together!
        if self.deploy_coord.is_draining():
            dep_res = self._maybe_trigger_factory_auto_deploy()
            tick_summary["auto_deploy"] = dep_res
            tick_summary["results"].append({
                "project_slug": "factory",
                "deferred": False,
                "merged": False,
                "spawned": 0,
                "reason": "draining_for_coordinated_deploy",
                "waiting_on": (dep_res or {}).get("waiting_on") or [],
            })
            return self._finish_tick(tick_summary)

        factory_profile = next((p for p in profiles if p["project_slug"] == "factory"), None)
        if factory_has_git and factory_profile and factory_profile.get("merge_policy") == "auto_merge_main":
            try:
                auto_sync_res = self._maybe_auto_sync_factory(factory_profile)
                if auto_sync_res:
                    tick_summary["auto_sync"] = auto_sync_res
                    if auto_sync_res.get("draining") or self.deploy_coord.is_draining() or auto_sync_res.get("triggered"):
                        tick_summary["auto_deploy"] = auto_sync_res.get("deploy")
                        tick_summary["results"].append({
                            "project_slug": "factory",
                            "deferred": False,
                            "merged": False,
                            "spawned": 0,
                            "reason": "draining_for_coordinated_deploy" if (auto_sync_res.get("draining") or self.deploy_coord.is_draining()) else "auto_synced_and_deployed",
                            "waiting_on": (auto_sync_res.get("deploy") or {}).get("waiting_on") or [],
                        })
                        return self._finish_tick(tick_summary)
            except Exception as exc:
                tick_summary["auto_sync"] = {"ok": False, "error": str(exc)[:200]}

        # A deferred worker used to wake this same tick immediately, causing
        # continuous scans and thread creation until the next UTC day.
        budget_reason = self._budget_deferral(state)
        if budget_reason:
            tick_summary["results"].append({"deferred": True, "reason": budget_reason, "spawned": 0})
            return self._finish_tick(tick_summary)

        # 0b) Factory-First 0-Token Multi-Source Signal Mining (sessions, human feedback, errors, website missions)
        # Share one snapshot across mining, self-audit and baseline observation
        # for this tick only. Manual requests still collect a fresh snapshot.
        sig_res = None
        factory_enabled = factory_has_git and any(p["project_slug"] == "factory" for p in profiles)
        if factory_enabled:
            try:
                sig_res = self.refresh_factory_self_signals()
                tick_summary["factory_signals"] = {
                    "ok": True,
                    "opportunities_upserted": sig_res.get("opportunities_upserted", 0),
                    "counts": (sig_res.get("signal_digest") or {}).get("summary_counts") or {},
                }
            except Exception as exc:
                tick_summary["factory_signals"] = {"ok": False, "error": str(exc)[:200]}

        # 1) Periodic Autonomous Multi-Agent Factory Self-Audit (ONLY when backlog is low so prior unfinished tasks finish first!)
        # Note: 24/7 Knowledge Radar (6h), Backend upstream checks, and Daily GitHub Scout (24h)
        # run independently in ControlPlaneMaintenance (Resources domain) so pausing Kaizen never stalls Radar.
        if (
            factory_enabled
            and admitted_now
            and self.should_run_factory_self_audit(min_interval_hours=6.0)
            and self._list_verified_gateways()
            and self._factory_audit_has_capacity(factory_profile or {})
        ):
            try:
                sa_res = self.run_factory_self_audit(force=False, factory_signals=sig_res)
                tick_summary["factory_self_audit"] = {
                    "ok": sa_res.get("ok"),
                    "skipped": bool(sa_res.get("skipped")),
                    "proposals_count": sa_res.get("proposals_count", 0),
                    "workflow": sa_res.get("workflow"),
                    "opportunities_upserted": sa_res.get("opportunities_upserted", 0),
                    "models_used": sa_res.get("models_used") or [],
                    "log_path": sa_res.get("log_path") or "",
                }
            except Exception as exc:
                tick_summary["factory_self_audit"] = {"ok": False, "error": str(exc)[:200]}

        # 3b) Coordinated Auto-Deploy Drain Gate: if a verified `factory` merge is awaiting live deploy,
        # drain currently-running workers instead of spawning new ones, and deploy as soon as slots hit 0!
        with self._lock:
            has_pending_deploy = self._pending_factory_deploy is not None
        if has_pending_deploy:
            dep_res = self._maybe_trigger_factory_auto_deploy()
            tick_summary["auto_deploy"] = dep_res
            tick_summary["results"].append({
                "project_slug": "factory",
                "deferred": False,
                "merged": False,
                "spawned": 0,
                "reason": "draining_for_auto_deploy",
            })
            return self._finish_tick(tick_summary)

        if tick_summary["factory_self_audit"]:
            state = self._ensure_director_row()
            budget_reason = self._budget_deferral(state)
            if budget_reason:
                tick_summary["results"].append({"deferred": True, "reason": budget_reason, "spawned": 0})
                return self._finish_tick(tick_summary)

        # 4) Autonomous 3D Observe (if missing or >6h stale) & Optimization Cycles (parallel when `spawn_parallel=True`)
        # Under `factory_first`, `factory` ALWAYS runs first and downstream projects only run if `factory` has no open work!
        if spawn_parallel:
            for prof in profiles:
                slug = prof["project_slug"]
                try:
                    active_mission = self._find_active_mission_for_project(slug)
                    if active_mission is not None:
                        tick_summary["results"].append({
                            "project_slug": slug,
                            "deferred": True,
                            "merged": False,
                            "reason": "active_mission_in_progress",
                            "mission_id": active_mission["id"],
                        })
                        continue

                    admitted, defer_reason, _gov_eval = self.check_resource_admission(force_resource=force_resource)
                    if not admitted:
                        tick_summary["results"].append({
                            "project_slug": slug,
                            "deferred": True,
                            "merged": False,
                            "reason": defer_reason,
                        })
                        break

                    with self._lock:
                        cur_active = len(self._active_cycle_slots) + len(self._pending_workers)
                        pending_now = len(self._pending_workers)
                    slot_limit = max_parallel
                    if state["remaining_cycles_today"] is not None:
                        slot_limit = min(slot_limit, state["remaining_cycles_today"])
                    free_slots = max(0, slot_limit - cur_active)
                    gov_slot_limited = False
                    if free_slots > 0 and not force_resource:
                        try:
                            gov_free_slots, _ = self.governor.available_slots("worker", persist=False)
                            if int(gov_free_slots) < 999:
                                capped_slots = max(0, int(gov_free_slots) - pending_now)
                                if capped_slots < free_slots:
                                    free_slots = capped_slots
                                    if free_slots <= 0:
                                        gov_slot_limited = True
                        except Exception:
                            pass
                    if free_slots <= 0:
                        tick_summary["results"].append({
                            "project_slug": slug,
                            "deferred": gov_slot_limited,
                            "merged": False,
                            "spawned": 0,
                            "active_parallel": cur_active,
                            "max_parallel": max_parallel,
                            "reason": (
                                "gateway_slots_busy"
                                if gov_slot_limited
                                else ("running_at_capacity" if cur_active >= max_parallel else "daily_cycle_budget_reserved")
                            ),
                        })
                        break

                    # Refresh stale 3D frontier ONLY when no parallel cycle is already executing on this repo
                    frontier = self.get_frontier_snapshot(slug)
                    if cur_active == 0 and self._observation_due(slug, frontier):
                        obs_res = self.observe_project(
                            slug,
                            run_checks=True,
                            write_symbol_index=True,
                            trigger_kind="baseline" if frontier is None else "observe",
                            factory_signals=sig_res if slug == "factory" else None,
                        )
                        if obs_res.get("deferred"):
                            tick_summary["results"].append({
                                "project_slug": slug,
                                "deferred": True,
                                "merged": False,
                                "reason": str(obs_res.get("reason") or "lease_busy"),
                            })
                            break

                    locked = self._live_owned_paths(slug)
                    blocked: dict[str, str] = {}
                    with self.db.transaction() as conn:
                        planned, reason = self._plan_opportunities(conn, slug, free_slots, locked, blocked=blocked)
                    if not planned and reason == "baseline_needs_recheck" and cur_active == 0:
                        self.recheck_baseline_health(slug)
                        with self.db.transaction() as conn:
                            planned, reason = self._plan_opportunities(conn, slug, free_slots, locked, blocked=blocked)
                    if slug == "factory":
                        tick_summary["blocked_opportunities"] = blocked
                    if not planned:
                        tick_summary["results"].append({
                            "project_slug": slug,
                            "deferred": not cur_active,
                            "merged": False,
                            "spawned": 0,
                            "active_parallel": cur_active,
                            "max_parallel": max_parallel,
                            "reason": "running_active_cycles" if cur_active and reason == "no_eligible_opportunity" else reason,
                        })
                        if cur_active:
                            break
                        continue

                    spawned_here = 0
                    for idx in range(len(planned)):
                        if not self._start_cycle_worker(
                            slug, slot_limit, force_resource=force_resource, name=f"KaizenParallel-{slug}-{idx + 1}",
                        ):
                            break
                        spawned_here += 1

                    tick_summary["spawned_count"] += spawned_here
                    with self._lock:
                        tick_summary["active_parallel_cycles"] = len(self._active_cycle_slots) + len(self._pending_workers)
                    tick_summary["results"].append({
                        "project_slug": slug,
                        "deferred": False,
                        "merged": False,
                        "spawned": spawned_here,
                        "active_parallel": tick_summary["active_parallel_cycles"],
                        "max_parallel": max_parallel,
                        "reason": f"parallel_dispatched ({spawned_here})",
                    })
                    if focus_mode in ("factory_only", "factory_first") and slug == "factory":
                        break
                except Exception as exc:
                    tick_summary["results"].append({"project_slug": slug, "error": str(exc)[:240]})
        else:
            for prof in profiles:
                slug = prof["project_slug"]
                tick_holder: str | None = None
                tick_hb: ExecutionLeaseHeartbeat | None = None
                tick_lease_keys = self._director_lease_keys(slug)
                try:
                    active_mission = self._find_active_mission_for_project(slug)
                    if active_mission is not None:
                        tick_summary["results"].append({
                            "project_slug": slug,
                            "deferred": True,
                            "merged": False,
                            "reason": "active_mission_in_progress",
                            "mission_id": active_mission["id"],
                        })
                        continue

                    admitted, defer_reason, _gov_eval = self.check_resource_admission(force_resource=force_resource)
                    if not admitted:
                        tick_summary["results"].append({
                            "project_slug": slug,
                            "deferred": True,
                            "merged": False,
                            "reason": defer_reason,
                        })
                        break

                    tick_holder, owned_tick_lease, lease_res = self._acquire_or_verify_director_lease(
                        slug,
                        workload_kind="director_tick",
                        lease_holder_id=None,
                        ttl_seconds=900,
                    )
                    if not tick_holder:
                        reason = str(lease_res.get("reason") or "lease_busy")
                        conflict_keys = {str(c.get("lease_key") or "") for c in (lease_res.get("conflicts") or [])}
                        global_busy = (
                            (DIRECTOR_SINGLETON_LEASE_KEY in conflict_keys)
                            or ("global:heavy_slot" in conflict_keys)
                            or (reason == "lease_error")
                        )
                        tick_summary["results"].append({
                            "project_slug": slug,
                            "deferred": True,
                            "merged": False,
                            "reason": reason if reason == "lease_error" else "lease_busy",
                            "conflict_keys": sorted(conflict_keys),
                        })
                        if global_busy or (focus_mode == "factory_first" and slug == "factory"):
                            break
                        continue

                    if owned_tick_lease:
                        tick_hb = ExecutionLeaseHeartbeat(
                            self.db,
                            keys=tick_lease_keys,
                            holder_id=tick_holder,
                            ttl_seconds=900,
                        ).start()

                    frontier = self.get_frontier_snapshot(slug)
                    if self._observation_due(slug, frontier):
                        obs_res = self.observe_project(
                            slug,
                            run_checks=True,
                            write_symbol_index=True,
                            trigger_kind="baseline" if frontier is None else "observe",
                            factory_signals=sig_res if slug == "factory" else None,
                            lease_holder_id=tick_holder,
                        )
                        if obs_res.get("deferred"):
                            tick_summary["results"].append({
                                "project_slug": slug,
                                "deferred": True,
                                "merged": False,
                                "reason": str(obs_res.get("reason") or "lease_busy"),
                            })
                            break
                    res = self.run_cycle(
                        slug,
                        force_resource=force_resource,
                        bypass_kill_switch=False,
                        lease_holder_id=tick_holder,
                    )
                    tick_summary["results"].append({
                        "project_slug": slug,
                        "deferred": res.get("deferred", False),
                        "merged": res.get("merged", False),
                        "reason": res.get("reason", ""),
                    })
                    if not res.get("deferred"):
                        try:
                            with self.db.transaction() as conn:
                                conn.execute(
                                    "UPDATE kaizen_profiles SET updated_at = ? WHERE project_slug = ?",
                                    (utc_now_iso(), slug),
                                )
                        except Exception:
                            pass
                        break  # Execute at most 1 synchronous cycle in CLI/test tick_once()
                    if focus_mode == "factory_first" and slug == "factory" and res.get("reason") != "no_eligible_opportunity":
                        break  # Never bypass Factory for another project when Factory was only temporarily deferred
                except Exception as exc:
                    tick_summary["results"].append({"project_slug": slug, "error": str(exc)[:240]})
                finally:
                    if tick_hb is not None:
                        tick_hb.stop()
                    if tick_holder:
                        try:
                            self.db.release_execution_leases(tick_lease_keys, tick_holder)
                            self.deploy_coord.notify_party_idle("kaizen_director")
                        except Exception:
                            pass

        return self._finish_tick(tick_summary)

    def _finish_tick(self, tick_summary: dict[str, Any]) -> dict[str, Any]:
        now = tick_summary["ticked_at"]
        with self.db.transaction() as conn:
            conn.execute(
                "UPDATE kaizen_director_state SET last_tick_at = ?, last_tick_summary_json = ?, updated_at = ? WHERE id = 'global'",
                (now, json.dumps(tick_summary, ensure_ascii=False), utc_now_iso()),
            )
        return {"ok": True, **tick_summary}

    def trigger_async_cycle(
        self,
        project_slug: str,
        *,
        opportunity_id: str | None = None,
        axis: str | None = None,
        dry_run: bool = False,
        force_resource: bool = False,
    ) -> bool:
        state = self._ensure_director_row()
        max_parallel = max(1, min(MAX_PARALLEL_CYCLES_LIMIT, int(state.get("max_parallel_cycles") or DEFAULT_MAX_PARALLEL_CYCLES)))
        return self._start_cycle_worker(
            project_slug, max_parallel, name=f"KaizenCycle-{project_slug}", manual=True,
            opportunity_id=opportunity_id, axis=axis, dry_run=dry_run, force_resource=force_resource,
        )

    def _start_cycle_worker(
        self,
        project_slug: str,
        slot_limit: int,
        *,
        name: str,
        force_resource: bool,
        manual: bool = False,
        opportunity_id: str | None = None,
        axis: str | None = None,
        dry_run: bool = False,
    ) -> bool:
        dispatch = {"project_slug": project_slug, "opportunity_id": opportunity_id or ""}

        def _worker() -> None:
            result: dict[str, Any] = {}
            try:
                result = self.run_cycle(
                    project_slug, opportunity_id=opportunity_id, axis=axis, dry_run=dry_run,
                    force_resource=force_resource, bypass_kill_switch=manual,
                )
                if manual:
                    cycle = result.get("cycle") or {}
                    status = "deferred" if result.get("deferred") else ("merged" if result.get("merged") else cycle.get("status", "finished"))
                    with self._lock:
                        self._last_manual_dispatch = {
                            **dispatch, "status": status, "deferred": bool(result.get("deferred")),
                            "merged": bool(result.get("merged")), "cycle_id": cycle.get("id", ""),
                            "reason": str(result.get("reason") or cycle.get("summary") or "")[:300],
                            "at": utc_now_iso(),
                        }
            except Exception as exc:
                if manual:
                    with self._lock:
                        self._last_manual_dispatch = {
                            **dispatch, "status": "error", "deferred": False, "merged": False,
                            "reason": f"{type(exc).__name__}: {str(exc)[:240]}", "at": utc_now_iso(),
                        }
            finally:
                with self._lock:
                    self._pending_workers.discard(threading.current_thread())
                # Back off to the normal heartbeat on lease/resource deferral
                # or startup failure. Only completed work merits an early tick.
                if result and not result.get("deferred"):
                    self.wake_scheduler()

        worker = threading.Thread(target=_worker, daemon=True, name=name)
        with self._lock:
            if self.deploy_coord.is_draining():
                return False
            if len(self._active_cycle_slots) + len(self._pending_workers) >= slot_limit:
                return False
            self._pending_workers.add(worker)
            if manual:
                self._last_manual_dispatch = {**dispatch, "status": "dispatched", "at": utc_now_iso()}
        try:
            worker.start()
        except Exception:
            with self._lock:
                self._pending_workers.discard(worker)
            raise
        return True

    def wake_scheduler(self) -> None:
        """Wake the background Director scheduler immediately (e.g., when toggled active in UI or a parallel slot frees)."""
        with self._lock:
            alive = self._sched_thread is not None and self._sched_thread.is_alive()
        if alive:
            self._sched_wake.set()

    def start_scheduler(self, poll_interval_seconds: float = 30.0) -> None:
        with self._lock:
            if self._sched_thread is not None and self._sched_thread.is_alive():
                return
            self._sched_stop.clear()
            self._sched_wake.clear()
            interval = max(15.0, float(poll_interval_seconds))
            initial_delay = min(10.0, interval)

            def _loop() -> None:
                try:
                    self.reconcile_interrupted_cycles()
                except Exception:
                    pass
                first_wait = True
                while not self._sched_stop.is_set():
                    wait_sec = initial_delay if first_wait else interval
                    first_wait = False
                    self._sched_wake.wait(timeout=wait_sec)
                    self._sched_wake.clear()
                    if self._sched_stop.is_set():
                        break
                    try:
                        self.tick_once(spawn_parallel=True)
                    except Exception:
                        pass

            t = threading.Thread(target=_loop, daemon=True, name="KaizenMetaDirectorScheduler")
            self._sched_thread = t
            t.start()

    def stop_scheduler(self) -> None:
        self._sched_stop.set()
        self._sched_wake.set()
        with self._lock:
            for ev in self._cancel_events.values():
                ev.set()
        if self._sched_thread is not None and self._sched_thread.is_alive():
            self._sched_thread.join(timeout=1.5)


def _cli_main(argv: list[str] | None = None) -> int:
    """CLI entrypoint for Prefect / launchd: `python3 -m control_plane.autonomous_director --tick`."""
    parser = argparse.ArgumentParser(description="SoftwareFactory Zero-Human Kaizen Meta-Director (Factory-First 24/7)")
    parser.add_argument("--tick", action="store_true", help="Run one autonomous director tick")
    parser.add_argument("--observe", default="", help="Run 0-token 3D benchmark + opportunity discovery on project slug")
    parser.add_argument("--signals", action="store_true", help="Mine 0-token Factory self-optimization signals & queue tasks")
    parser.add_argument("--self-audit", action="store_true", help="Run multi-agent READ-ONLY Factory self-audit")
    parser.add_argument("--focus-mode", default="", choices=["", *VALID_FOCUS_MODES], help="Set Director focus mode")
    parser.add_argument("--unlimited", action="store_true", help="Remove daily token & cycle caps (0 = unlimited)")
    parser.add_argument("--enable", action="store_true", help="Enable global zero-human director loop")
    parser.add_argument("--pause", action="store_true", help="Pause global zero-human director loop (kill-switch)")
    parser.add_argument("--status", action="store_true", help="Print director status JSON")
    parser.add_argument("--force", action="store_true", help="Bypass resource governor deferral")
    args = parser.parse_args(argv)

    from .runtime import ControlPlaneRuntime

    rt = ControlPlaneRuntime(sf_root=SF_ROOT)
    try:
        rt.ensure_initialized()
        if args.focus_mode or args.unlimited:
            out = rt.kaizen.set_director_config(
                enabled=True if args.enable else (False if args.pause else None),
                focus_mode=args.focus_mode or None,
                daily_token_cap=0 if args.unlimited else None,
                max_cycles_per_day=0 if args.unlimited else None,
            )
        elif args.enable:
            out = rt.kaizen.set_director_config(enabled=True)
        elif args.pause:
            out = rt.kaizen.set_director_config(enabled=False, paused_reason="Paused via CLI")
        elif args.signals:
            out = rt.kaizen.refresh_factory_self_signals()
        elif args.self_audit:
            out = rt.kaizen.run_factory_self_audit(force=args.force)
        elif args.observe.strip():
            out = rt.kaizen.observe_project(args.observe.strip(), run_checks=True, write_symbol_index=True)
        elif args.tick:
            out = rt.kaizen.tick_once(force_resource=args.force)
        else:
            out = rt.kaizen.get_director_status()
        print(json.dumps(out, ensure_ascii=False, indent=2, default=str))
        return 0 if out.get("ok") else 1
    finally:
        rt.shutdown()


if __name__ == "__main__":
    sys.exit(_cli_main())
