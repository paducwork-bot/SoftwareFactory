"""Two-Tier Kaizen Governance, Single Enforcement Point & Post-Build Diff Risk Gate (Migration 037).

Enforces the strict boundary between:
  - Tier 1 (`auto`): verified bug fixes, internal performance wins, and safe logic
    consolidation — runs autonomously in isolated worktrees (staged `auto_branch` for
    external projects; narrow `auto_merge_main` allowlist + Post-Build Diff Risk Gate
    for `factory`).
  - Tier 2 (`proposal`): feature additions, new fallback mechanisms, cross-project
    pattern adoption, architectural/UX expansions, and risky refactors — quarantined
    in `kaizen_proposals` with ZERO builder execution until an authenticated operator
    explicitly clicks Approve (with optimistic version locking, committed-tree digest
    verification, and append-only audit logging).
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import pwd
import re
import secrets
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .contracts import new_id, utc_now_iso
from .kaizen_proposals import evidence_error
from .path_policy import is_sensitive_path, is_test_or_verification_path
from .run_shim import get_host_boot_id
from .worktree_manager import get_worktree_tree_sha, resolve_git_root, run_git_isolated

CURRENT_SCHEMA_EPOCH = 38
CLASSIFIER_VERSION = "gov-v1"
SCANNER_VERSION = "scan-v1"
DEFAULT_REJECTION_COOLDOWN_DAYS = 14
MAX_PENDING_PROPOSALS_PER_PROJECT = 15
DEFAULT_CLAIM_TTL_SECONDS = 1800

# Categories allowed to execute automatically WITHOUT prior human proposal approval:
# bug fixes, speed/performance optimizations, and consolidating tangled/duplicate/dead logic.
# Note: External projects default to `auto_branch` (staged local branch, never unattended main merge).
AUTO_EXECUTE_CATEGORIES: frozenset[str] = frozenset({
    "baseline_health_fix",
    "verified_bug",
    "factory_reliability_fix",
    "factory_error_and_qa_hardening",
    "factory_website_flow_hardening",
    "regression_fix",
    "factory_kaizen_meta_upgrade",
    "factory_session_feedback_upgrade",
    "factory_director_self_audit",
    "director_reflection",
    "duplicate_code_consolidation",
    "logic_consolidation",
    "overlapping_flow_merge",
    "dead_exports",
    "dead_code_pruning",
    "unused_dependencies",
    "modularize_oversized_files",
    "zero_lint_type_hygiene",
    "eliminate_blocking_io_waterfalls",
    "lazy_split_heavy_imports",
    "api_get_caching_and_projection",
    "sql_projection_and_indexing",
    "perf",
})

# Narrower subset allowed to `auto_merge_main` on `factory` (still gated by executable
# test proof + Pareto + Critic Council + Post-Build Diff Risk Gate + H1).
AUTO_MERGE_MAIN_CATEGORIES: frozenset[str] = frozenset({
    "baseline_health_fix",
    "verified_bug",
    "factory_reliability_fix",
    "factory_error_and_qa_hardening",
    "factory_website_flow_hardening",
    "regression_fix",
    "logic_consolidation",
    "overlapping_flow_merge",
})

# Categories that MUST ALWAYS be quarantined in `kaizen_proposals` until user approves
# (adding new features, fallbacks, UX expansions, cross-project pattern adoptions).
PROPOSAL_ONLY_CATEGORIES: frozenset[str] = frozenset({
    "feature_proposal",
    "capability_expansion",
    "ux_enhancement",
    "cross_project_pattern_adoption",
    "pattern_missing_fallback",
    "pattern_silent_drop",
    "pattern_chrome_lifecycle",
    "pattern_mobile_parity",
    "pattern_interaction_latency",
    "pattern_stale_deploy_guard",
    "pattern_architecture_upgrade",
})

# Signals indicating a suggestion adds new capability/fallback/UX/contract instead of a pure fix.
_GROWTH_OR_FALLBACK_SIGNAL_RE = re.compile(
    r"(?:"
    r"thêm\s+(?:tính năng|chức năng|fallback|dự phòng|chế độ|nút|tab|màn|endpoint|api|provider|bảng|cột|tích hợp)|"
    r"đề xuất\s+(?:tính năng|nâng cấp|mở rộng|fallback)|"
    r"\b(?:add|introduce|implement|create|build)\s+(?:new\s+)?(?:feature|fallback|failover|mode|tab|screen|endpoint|route|widget|panel|provider|integration|migration|table|column)\b|"
    r"\b(?:new\s+feature|feature\s+request|architectural\s+expansion|schema\s+migration)\b"
    r")",
    re.I,
)

# High-risk paths that Post-Build Diff Risk Gate blocks from unattended `auto_merge_main`.
_AUTO_MERGE_BLOCKED_BASENAMES: frozenset[str] = frozenset({
    "auth_store.py",
    "ssrf_policy.py",
    "sandbox.py",
    "path_policy.py",
    "kaizen_governance.py",
    "autonomous_director.py",
    "worktree_manager.py",
    "chrome_profiles.py",
    "chrome_session.py",
    "safe-reload-dashboard.sh",
    "sf_db_maintenance.py",
    "package.json",
    "package-lock.json",
    "pnpm-lock.yaml",
    "yarn.lock",
    "requirements.txt",
    "pyproject.toml",
    "factory.yaml",
    "wrangler.toml",
    "wrangler.json",
    "wrangler.jsonc",
    "Dockerfile",
    "docker-compose.yml",
    "docker-compose.yaml",
})

_AUTO_MERGE_BLOCKED_PREFIXES: tuple[str, ...] = (
    ".git",
    ".github/",
    "dashboard/control_plane/migrations/",
    "shared/credentials/",
    "shared/git-hooks/",
    "standards/",
    "prisma/",
    "drizzle/",
)

_AUTO_MERGE_BLOCKED_EXTS: tuple[str, ...] = (
    ".sql",
    ".plist",
    ".prisma",
)

_DESTRUCTIVE_DIFF_RE = re.compile(
    r"^\+(?!\+\+).*(?:"
    r"\bDROP\s+TABLE\b|\bALTER\s+TABLE\b|\bTRUNCATE\s+TABLE\b|"
    r"\bDELETE\s+FROM\s+[A-Za-z_]\w*\s*(?:;|$)|"
    r"\bshutil\.rmtree\s*\("
    r")",
    re.I,
)

_PUBLIC_ROUTE_DIFF_RE = re.compile(
    r"^[+-](?![+-]{2}).*(?:"
    r"@app\.(?:route|get|post|put|delete|patch)\(|"
    r"router\.(?:get|post|put|delete|patch)\(|"
    r"if\s+path\s*(?:==|in|\.startswith)\s*\(?[\"']/api/"
    r")",
)

MAX_AUTO_MERGE_CHANGED_LINES = 250
MAX_AUTO_MERGE_CHANGED_FILES = 4

_RESERVED_HUMAN_PRINCIPALS: frozenset[str] = frozenset({
    "system",
    "director",
    "policy_engine",
    "auto",
    "anonymous",
})


@dataclass(frozen=True)
class ActorContext:
    """Boundary-sealed actor identity for governance transitions.

    Note: Sealing prevents accidental/ordinary dataclass construction (`ActorContext(...)`)
    from bypassing auth-boundary adapters (HTTP session/Bearer, verified Telegram admin,
    or OS-UID CLI); it is an in-process architectural guardrail, not an OS isolation boundary
    against arbitrary code executing inside the same Python interpreter.
    """

    principal: str
    source: str  # 'session' | 'bearer' | 'cli' | 'telegram' | 'internal'
    _auth_seal: str = field(default="", repr=False, compare=False)

    def validate_human(self) -> "ActorContext":
        p = str(self.principal or "").strip()
        s = str(self.source or "").strip().lower()
        if not p or s not in ("session", "bearer", "cli", "telegram"):
            raise PermissionError(f"Human actor authentication required (got source={s!r}, principal={p!r})")
        if p.lower() in _RESERVED_HUMAN_PRINCIPALS:
            raise PermissionError(f"Invalid human actor principal: {p!r}")
        if not _verify_actor_seal(s, p, str(self._auth_seal or "")):
            raise PermissionError(
                f"Unverified ActorContext (source={s!r}, principal={p!r}): must be minted via trusted auth boundary"
            )
        return self


def _init_actor_boundary():
    """Encapsulate per-process seal key and trusted boundary minting functions inside a closure."""
    seal_key = secrets.token_bytes(32)

    def _sign(source: str, principal: str) -> str:
        msg = f"{source}\0{principal}".encode("utf-8")
        return hmac.new(seal_key, msg, hashlib.sha256).hexdigest()

    def _verify(source: str, principal: str, provided: str) -> bool:
        return bool(provided) and hmac.compare_digest(provided, _sign(source, principal))

    def _mint(principal: str, source: str) -> ActorContext:
        p = str(principal or "").strip()
        s = str(source or "").strip().lower()
        if not p or s not in ("session", "bearer", "cli", "telegram"):
            raise PermissionError(f"Cannot mint invalid human actor (source={s!r}, principal={p!r})")
        if p.lower() in _RESERVED_HUMAN_PRINCIPALS:
            raise PermissionError(f"Cannot mint reserved human actor principal: {p!r}")
        return ActorContext(principal=p, source=s, _auth_seal=_sign(s, p))

    def _from_auth_ctx(auth_ctx: dict[str, Any] | None) -> ActorContext:
        """Mint a boundary-sealed ActorContext strictly from server-side `_authenticate_request()`."""
        ctx = auth_ctx or {}
        if ctx.get("authenticated"):
            principal = str(ctx.get("principal") or "").strip()
            raw_method = str(ctx.get("method") or "").strip().lower()
            if raw_method in ("cookie", "session"):
                method = "session"
            elif raw_method == "bearer":
                method = "bearer"
            else:
                raise PermissionError(f"Unsupported authenticated HTTP method: {raw_method!r}")
            if not principal:
                principal = f"{method}:authenticated_operator"
            return _mint(principal, method)
        raise PermissionError("Authenticated operator session or Bearer token required for governance actions")

    def _from_verified_telegram(admin_id: Any, *, cfg: dict[str, Any]) -> ActorContext:
        """Mint a boundary-sealed Telegram ActorContext ONLY after verifying `admin_id` against configured admins."""
        aid = str(admin_id or "").strip()
        admins = [str(x).strip() for x in (cfg.get("admin_ids") or []) if str(x).strip()]
        if not admins:
            def_cid = str(cfg.get("chat_id") or "").strip()
            if def_cid and not def_cid.startswith("-"):
                admins = [def_cid]
        if not aid or aid not in admins:
            raise PermissionError(f"Unauthorized Telegram actor: {aid!r}")
        return _mint(f"telegram:{aid}", "telegram")

    def _from_local_cli() -> ActorContext:
        """Mint a boundary-sealed local CLI ActorContext derived strictly from OS effective UID (never env/args)."""
        euid = os.geteuid()
        try:
            uname = pwd.getpwuid(euid).pw_name
        except KeyError:
            uname = f"uid{euid}"
        return _mint(f"cli:{uname}(uid={euid})", "cli")

    return _verify, _from_auth_ctx, _from_verified_telegram, _from_local_cli


_verify_actor_seal, actor_from_auth_ctx, actor_from_verified_telegram, actor_from_local_cli = _init_actor_boundary()
del _init_actor_boundary


def _utc_plus_days(days: int) -> str:
    return (datetime.now(timezone.utc) + timedelta(days=max(1, int(days)))).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _utc_plus_seconds(seconds: int) -> str:
    return (datetime.now(timezone.utc) + timedelta(seconds=max(30, int(seconds)))).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _validate_and_norm_target_paths(paths: list[str] | tuple[str, ...] | None) -> tuple[list[str], list[str]]:
    """Normalize repository-relative target paths and report any rejected invalid/traversal/wildcard paths."""
    out: list[str] = []
    rejected: list[str] = []
    seen: set[str] = set()
    for raw in paths or []:
        if not isinstance(raw, str):
            rejected.append(str(raw))
            continue
        s = raw.strip().replace("\\", "/")
        if not s:
            rejected.append(raw)
            continue
        if "\x00" in s or s.startswith("/") or "*" in s or "?" in s:
            rejected.append(raw)
            continue
        while s.startswith("./"):
            s = s[2:]
        s = s.rstrip("/")
        if not s or s == "." or ".." in Path(s).parts:
            rejected.append(raw)
            continue
        if s not in seen:
            seen.add(s)
            out.append(s)
    return sorted(out), rejected


def _norm_paths(paths: list[str] | tuple[str, ...] | None) -> list[str]:
    norm, _ = _validate_and_norm_target_paths(paths)
    return norm


def compute_committed_evidence_digest(
    repo_root: Path | str,
    *,
    ref: str = "HEAD",
    target_paths: list[str] | tuple[str, ...] | None = None,
    scanner_version: str = SCANNER_VERSION,
    evidence_payload: dict[str, Any] | None = None,
) -> dict[str, str]:
    """Compute canonical SHA-256 digest strictly from committed Git tree objects (zero TOCTOU with dirty disk)."""
    root = Path(repo_root).resolve()
    git_root: Path | None = None
    try:
        git_root = resolve_git_root(root)
    except ValueError:
        git_root = None

    norm_paths = _norm_paths(target_paths)
    base_sha = ""
    base_tree_sha = ""
    file_hashes: dict[str, str] = {}

    if git_root is not None:
        head_res = run_git_isolated(git_root, ["rev-parse", "--verify", ref])
        if head_res.returncode == 0:
            base_sha = head_res.stdout.strip()
            base_tree_sha = get_worktree_tree_sha(git_root, ref=base_sha) or ""
        for rel in norm_paths:
            if is_sensitive_path(rel):
                file_hashes[rel] = "SENSITIVE_BLOCKED"
                continue
            if base_sha:
                show = run_git_isolated(git_root, ["show", f"{base_sha}:{rel}"])
                if show.returncode == 0:
                    normalized = show.stdout.replace("\r\n", "\n").encode("utf-8", errors="replace")
                    file_hashes[rel] = hashlib.sha256(normalized).hexdigest()
                else:
                    file_hashes[rel] = "MISSING_IN_COMMIT"
            else:
                file_hashes[rel] = "NO_COMMIT"
    else:
        # Non-git repo (read-only proposal scan only): hash bounded regular files safely, rejecting symlinks
        for rel in norm_paths:
            if is_sensitive_path(rel):
                file_hashes[rel] = "SENSITIVE_BLOCKED"
                continue
            fp = root / rel
            try:
                if fp.is_symlink() or not fp.is_file():
                    file_hashes[rel] = "UNREADABLE"
                    continue
                resolved = fp.resolve(strict=True)
                if not resolved.is_relative_to(root):
                    file_hashes[rel] = "OUTSIDE_ROOT"
                    continue
                raw = resolved.read_bytes()[:512_000].decode("utf-8", errors="replace").replace("\r\n", "\n")
                file_hashes[rel] = hashlib.sha256(raw.encode("utf-8")).hexdigest()
            except OSError:
                file_hashes[rel] = "UNREADABLE"

    # Strip volatile timestamps before hashing evidence payload
    ev_clean = {}
    if isinstance(evidence_payload, dict):
        for k in sorted(evidence_payload.keys()):
            if k in ("observed_at", "scanned_at", "timestamp", "created_at", "updated_at", "token_estimate_meta"):
                continue
            ev_clean[k] = evidence_payload[k]

    canonical = json.dumps(
        {
            "v": 1,
            "scanner_version": str(scanner_version or SCANNER_VERSION),
            "base_tree_sha": base_tree_sha,
            "files": file_hashes,
            "evidence": ev_clean,
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        default=str,
    )
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    return {
        "base_sha": base_sha,
        "base_tree_sha": base_tree_sha,
        "evidence_digest": digest,
    }


def classify_opportunity_governance(
    item: dict[str, Any],
    *,
    project_slug: str,
    repo_root: Path | None = None,
) -> dict[str, str]:
    """Deterministically classify a candidate opportunity into Tier 1 (`auto`) or Tier 2 (`proposal`).

    Fail-closed to `'proposal'` whenever:
      - category is in PROPOSAL_ONLY_CATEGORIES or starts with `pattern_`
      - target_paths is empty or contains sensitive/high-risk files
      - title/description indicates a new feature, fallback, or contract expansion
      - critic_suggestion lacks valid 4-field verified evidence
    """
    explicit_tier = str(item.get("governance_tier") or "").strip().lower()
    cat = str(item.get("category") or "").strip().lower()
    title = str(item.get("title") or "").strip()
    desc = str(item.get("description") or "").strip()
    raw_paths = item.get("target_paths") if isinstance(item.get("target_paths"), list) else []
    target_paths, rejected_paths = _validate_and_norm_target_paths(raw_paths)
    combined_text = f"{title}\n{desc}"

    if explicit_tier == "proposal":
        return {"governance_tier": "proposal", "reason": "explicit_proposal_tier", "classifier_version": CLASSIFIER_VERSION}

    if cat in PROPOSAL_ONLY_CATEGORIES or cat.startswith("pattern_") or cat.startswith("proposal_"):
        return {"governance_tier": "proposal", "reason": f"proposal_only_category:{cat}", "classifier_version": CLASSIFIER_VERSION}

    if rejected_paths:
        return {"governance_tier": "proposal", "reason": f"invalid_or_traversal_target_path:{rejected_paths[0][:80]}", "classifier_version": CLASSIFIER_VERSION}

    if not target_paths:
        return {"governance_tier": "proposal", "reason": "empty_target_paths_fail_closed", "classifier_version": CLASSIFIER_VERSION}

    for rel in target_paths:
        if is_sensitive_path(rel):
            return {"governance_tier": "proposal", "reason": f"sensitive_target:{rel}", "classifier_version": CLASSIFIER_VERSION}

    if _GROWTH_OR_FALLBACK_SIGNAL_RE.search(combined_text):
        return {"governance_tier": "proposal", "reason": "growth_or_fallback_signal_detected", "classifier_version": CLASSIFIER_VERSION}

    if cat == "critic_suggestion":
        ev = item.get("evidence") if isinstance(item.get("evidence"), dict) else {}
        raw_sug = ev.get("raw_suggestion") if isinstance(ev.get("raw_suggestion"), dict) else None
        if not raw_sug or evidence_error(raw_sug, target_paths, repo_root):
            return {"governance_tier": "proposal", "reason": "unverified_critic_suggestion", "classifier_version": CLASSIFIER_VERSION}
        return {"governance_tier": "auto", "reason": "verified_fix_or_opt_critic_suggestion", "classifier_version": CLASSIFIER_VERSION}

    if cat in AUTO_EXECUTE_CATEGORIES:
        return {"governance_tier": "auto", "reason": f"auto_execute_category:{cat}", "classifier_version": CLASSIFIER_VERSION}

    # Unknown category -> fail-closed to proposal
    return {"governance_tier": "proposal", "reason": f"unknown_category_fail_closed:{cat or 'empty'}", "classifier_version": CLASSIFIER_VERSION}


def evaluate_post_build_diff_policy(
    wt_path: Path,
    *,
    base_sha: str,
    head_sha: str = "HEAD",
    project_slug: str,
    category: str,
    approved_scope_paths: list[str] | tuple[str, ...] | None = None,
    has_executable_test_proof: bool = False,
    governance_tier: str = "auto",
    require_factory_for_auto_merge: bool = True,
    tested_tree_sha: str = "",
    commit_tree_sha: str = "",
) -> dict[str, Any]:
    """Post-Build Diff Risk Gate deciding whether a verified candidate may `auto_merge_main`.

    Never deletes work — returns `allow_auto_merge=False` with concrete `reasons` so the
    Director downgrades integration to `exported` (`auto_branch` awaiting human approval)
    and records an immutable audit event.
    """
    reasons: list[str] = []
    cat = str(category or "").strip().lower()
    scope_set = set(_norm_paths(list(approved_scope_paths or [])))

    # 1. External projects stage clean local branches unless caller explicitly opts out of factory-only gate.
    if require_factory_for_auto_merge and project_slug != "factory":
        reasons.append(f"external_project_branch_only:{project_slug}")

    # 2. Approved proposals ALWAYS stage on a verified branch before final main merge.
    #    On `factory`, only narrow verified bugfix/consolidation categories may auto-merge into main.
    if governance_tier == "proposal":
        reasons.append("approved_proposal_stages_branch_first")
    elif project_slug == "factory" and cat not in AUTO_MERGE_MAIN_CATEGORIES:
        reasons.append(f"category_requires_branch_review:{cat}")

    if not has_executable_test_proof:
        reasons.append("missing_executable_test_proof")

    if tested_tree_sha or commit_tree_sha:
        if not tested_tree_sha or not commit_tree_sha or tested_tree_sha != commit_tree_sha:
            reasons.append("tested_tree_sha_mismatch")

    raw_res = run_git_isolated(wt_path, ["diff", "--raw", "--no-abbrev", "--no-renames", "-z", base_sha, head_sha])
    if raw_res.returncode != 0:
        return {"allow_auto_merge": False, "reasons": ["git_diff_raw_failed"], "touched_paths": [], "changed_lines": 0}

    tokens = raw_res.stdout.split("\0")
    touched: list[str] = []
    i = 0
    while i < len(tokens):
        meta = tokens[i]
        i += 1
        if not meta.startswith(":"):
            continue
        if i >= len(tokens):
            break
        rel = tokens[i].replace("\\", "/")
        i += 1
        if not rel:
            continue
        touched.append(rel)
        parts = meta[1:].split()
        old_mode = parts[0] if len(parts) > 0 else ""
        new_mode = parts[1] if len(parts) > 1 else ""
        status = parts[4] if len(parts) > 4 else ""

        # Block symlinks (120000), submodules (160000), and executable mode changes
        if old_mode in ("120000", "160000") or new_mode in ("120000", "160000"):
            reasons.append(f"symlink_or_submodule_change:{rel}")
        if old_mode and new_mode and old_mode != "000000" and new_mode != "000000" and old_mode != new_mode:
            reasons.append(f"file_mode_changed:{rel}:{old_mode}->{new_mode}")

        base = Path(rel).name
        if base in _AUTO_MERGE_BLOCKED_BASENAMES:
            reasons.append(f"blocked_core_or_config_file:{rel}")
        if any(rel == p.rstrip("/") or rel.startswith(p) for p in _AUTO_MERGE_BLOCKED_PREFIXES):
            reasons.append(f"blocked_path_prefix:{rel}")
        if any(rel.lower().endswith(ext) for ext in _AUTO_MERGE_BLOCKED_EXTS):
            reasons.append(f"blocked_extension:{rel}")
        if is_sensitive_path(rel):
            reasons.append(f"sensitive_path:{rel}")
        # Deleting or modifying pre-existing tests is forbidden for auto-merge (adding new regression test allowed)
        if is_test_or_verification_path(rel) and status != "A":
            reasons.append(f"existing_test_modified_or_deleted:{rel}:{status}")
        if not is_test_or_verification_path(rel):
            if not scope_set:
                reasons.append("empty_approved_scope")
            elif rel not in scope_set:
                reasons.append(f"out_of_approved_scope:{rel}")

    if not touched:
        reasons.append("empty_touched_paths")
    prod_touched = [p for p in touched if not is_test_or_verification_path(p)]
    if len(prod_touched) > MAX_AUTO_MERGE_CHANGED_FILES:
        reasons.append(f"too_many_files:{len(prod_touched)}>{MAX_AUTO_MERGE_CHANGED_FILES}")

    diff_res = run_git_isolated(wt_path, ["diff", "--unified=0", "--no-renames", base_sha, head_sha])
    changed_lines = 0
    if diff_res.returncode == 0:
        cur_file = ""
        for line in diff_res.stdout.splitlines():
            if line.startswith("+++ b/"):
                cur_file = line[6:].strip()
                continue
            if line.startswith(("+++", "---", "@@")):
                continue
            if line.startswith(("+", "-")):
                if not is_test_or_verification_path(cur_file):
                    changed_lines += 1
                    if _DESTRUCTIVE_DIFF_RE.match(line):
                        reasons.append(f"destructive_sql_or_rmtree:{cur_file}")
                    if _PUBLIC_ROUTE_DIFF_RE.match(line):
                        reasons.append(f"public_route_or_export_changed:{cur_file}")
    else:
        reasons.append("git_diff_patch_failed")

    if changed_lines > MAX_AUTO_MERGE_CHANGED_LINES:
        reasons.append(f"diff_too_large_for_auto_merge:{changed_lines}>{MAX_AUTO_MERGE_CHANGED_LINES}")

    dedup_reasons = list(dict.fromkeys(reasons))
    return {
        "allow_auto_merge": len(dedup_reasons) == 0,
        "reasons": dedup_reasons,
        "touched_paths": touched,
        "changed_lines": changed_lines,
    }


class KaizenGovernanceService:
    """Single Enforcement Point for Kaizen proposals, opportunities, claims, and audit logs."""

    def __init__(self, db: Any, sf_root: Path) -> None:
        self.db = db
        self.sf_root = Path(sf_root).resolve()

    def get_schema_epoch_state(self, conn: sqlite3.Connection | None = None) -> dict[str, Any]:
        def _read(c: sqlite3.Connection) -> dict[str, Any]:
            exists = c.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='kaizen_schema_epoch'"
            ).fetchone()
            if not exists:
                return {"epoch": 0, "maintenance_mode": 0, "strict_writer_epoch": 0}
            row = c.execute("SELECT * FROM kaizen_schema_epoch WHERE id = 'global'").fetchone()
            return dict(row) if row else {"epoch": 0, "maintenance_mode": 0, "strict_writer_epoch": 0}

        if conn is not None:
            return _read(conn)
        with self.db.connection() as c:
            return _read(c)

    def assert_writer_ready(self, conn: sqlite3.Connection) -> int:
        state = self.get_schema_epoch_state(conn)
        if int(state.get("maintenance_mode") or 0) == 1:
            raise RuntimeError("Database is currently in maintenance_mode")
        db_epoch = int(state.get("epoch") or 0)
        if db_epoch > CURRENT_SCHEMA_EPOCH:
            raise RuntimeError(f"Schema epoch mismatch: DB epoch {db_epoch} > app epoch {CURRENT_SCHEMA_EPOCH}")
        return max(db_epoch, CURRENT_SCHEMA_EPOCH)

    def record_audit(
        self,
        conn: sqlite3.Connection,
        *,
        entity_type: str,
        entity_id: str,
        project_slug: str,
        from_state: str,
        to_state: str,
        actor: ActorContext,
        reason: str = "",
        expected_version: int | None = None,
        observed_tree_sha: str = "",
        evidence_digest: str = "",
    ) -> str:
        aid = new_id("kgaud")
        conn.execute(
            """
            INSERT INTO kaizen_governance_audit (
                id, entity_type, entity_id, project_slug, from_state, to_state,
                actor, actor_source, reason, expected_version, observed_tree_sha,
                evidence_digest, classifier_version, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                aid,
                entity_type,
                entity_id,
                project_slug,
                from_state,
                to_state,
                str(actor.principal)[:120],
                str(actor.source)[:40],
                str(reason or "")[:500],
                expected_version,
                str(observed_tree_sha or "")[:64],
                str(evidence_digest or "")[:64],
                CLASSIFIER_VERSION,
                utc_now_iso(),
            ),
        )
        return aid

    def upsert_proposal(
        self,
        project_slug: str,
        item: dict[str, Any],
        *,
        repo_root: Path | None = None,
        actor: ActorContext | None = None,
    ) -> dict[str, Any] | None:
        """Create or refresh a quarantined proposal in `kaizen_proposals` (honors rejection TTL & per-project cap)."""
        now = utc_now_iso()
        target_paths = _norm_paths(item.get("target_paths") if isinstance(item.get("target_paths"), list) else [])
        ev = item.get("evidence") if isinstance(item.get("evidence"), dict) else {}
        scanner_ver = str(item.get("scanner_version") or SCANNER_VERSION)
        digest_info = (
            compute_committed_evidence_digest(
                repo_root,
                target_paths=target_paths,
                scanner_version=scanner_ver,
                evidence_payload=ev,
            )
            if repo_root is not None
            else {"base_sha": "", "base_tree_sha": "", "evidence_digest": str(item.get("evidence_digest") or "")}
        )
        fp = str(item.get("fingerprint") or "").strip()
        if not fp:
            fp = hashlib.sha256(
                f"{project_slug}|{item.get('category')}|{item.get('title')}|{','.join(target_paths)}".encode("utf-8")
            ).hexdigest()[:24]

        sys_actor = actor or ActorContext(principal="system:scanner", source="internal")
        with self.db.transaction() as conn:
            epoch = self.assert_writer_ready(conn)
            existing = conn.execute(
                "SELECT * FROM kaizen_proposals WHERE project_slug = ? AND fingerprint = ?",
                (project_slug, fp),
            ).fetchone()
            if existing:
                st = str(existing["state"] or "")
                if st in ("approved", "promoted"):
                    return self._hydrate_proposal(dict(existing))
                if st == "rejected":
                    cd_until = str(existing["rejection_cooldown_until"] or "")
                    same_evidence = bool(existing["evidence_digest"] and existing["evidence_digest"] == digest_info["evidence_digest"])
                    if same_evidence and cd_until and cd_until > now:
                        return None
                    # TTL expired OR code/evidence materially changed -> reopen cleanly with audit
                    conn.execute(
                        """
                        UPDATE kaizen_proposals
                           SET title = ?, description = ?, rationale = ?, acceptance_check = ?,
                               target_paths_json = ?, evidence_json = ?, base_sha = ?, base_tree_sha = ?,
                               evidence_digest = ?, scanner_version = ?, state = 'pending_approval',
                               version = version + 1, rejection_cooldown_until = NULL,
                               writer_epoch = ?, updated_at = ?
                         WHERE id = ?
                        """,
                        (
                            str(item.get("title") or existing["title"])[:260],
                            str(item.get("description") or "")[:1500],
                            str(item.get("rationale") or "")[:1000],
                            str(item.get("acceptance_check") or "")[:600],
                            json.dumps(target_paths, ensure_ascii=False),
                            json.dumps(ev, ensure_ascii=False, default=str),
                            digest_info["base_sha"],
                            digest_info["base_tree_sha"],
                            digest_info["evidence_digest"],
                            scanner_ver,
                            epoch,
                            now,
                            existing["id"],
                        ),
                    )
                    self.record_audit(
                        conn,
                        entity_type="proposal",
                        entity_id=existing["id"],
                        project_slug=project_slug,
                        from_state="rejected",
                        to_state="pending_approval",
                        actor=sys_actor,
                        reason="reopened_after_ttl_or_evidence_change",
                        expected_version=int(existing["version"]),
                        observed_tree_sha=digest_info["base_tree_sha"],
                        evidence_digest=digest_info["evidence_digest"],
                    )
                    row = conn.execute("SELECT * FROM kaizen_proposals WHERE id = ?", (existing["id"],)).fetchone()
                    return self._hydrate_proposal(dict(row))
                # Pending or expired: refresh evidence snapshot if changed
                next_state = "pending_approval" if st == "expired" else st
                if (
                    existing["evidence_digest"] != digest_info["evidence_digest"]
                    or existing["base_tree_sha"] != digest_info["base_tree_sha"]
                    or st == "expired"
                ):
                    conn.execute(
                        """
                        UPDATE kaizen_proposals
                           SET title = ?, description = ?, rationale = ?, acceptance_check = ?,
                               target_paths_json = ?, evidence_json = ?, base_sha = ?, base_tree_sha = ?,
                               evidence_digest = ?, scanner_version = ?, state = ?,
                               expected_gain_pct = ?, estimated_tokens = ?, roi_score = ?,
                               version = version + 1, writer_epoch = ?, updated_at = ?
                         WHERE id = ?
                        """,
                        (
                            str(item.get("title") or existing["title"])[:260],
                            str(item.get("description") or "")[:1500],
                            str(item.get("rationale") or existing["rationale"])[:1000],
                            str(item.get("acceptance_check") or existing["acceptance_check"])[:600],
                            json.dumps(target_paths, ensure_ascii=False),
                            json.dumps(ev, ensure_ascii=False, default=str),
                            digest_info["base_sha"],
                            digest_info["base_tree_sha"],
                            digest_info["evidence_digest"],
                            scanner_ver,
                            next_state,
                            float(item.get("expected_gain_pct") or existing["expected_gain_pct"] or 5.0),
                            int(item.get("estimated_tokens") or existing["estimated_tokens"] or 15000),
                            float(item.get("roi_score") or existing["roi_score"] or 1.0),
                            epoch,
                            now,
                            existing["id"],
                        ),
                    )
                row = conn.execute("SELECT * FROM kaizen_proposals WHERE id = ?", (existing["id"],)).fetchone()
                return self._hydrate_proposal(dict(row))

            # Cap open pending proposals per project to prevent noise/queue pollution
            pending_cnt = int(
                conn.execute(
                    "SELECT COUNT(*) FROM kaizen_proposals WHERE project_slug = ? AND state = 'pending_approval'",
                    (project_slug,),
                ).fetchone()[0]
            )
            if pending_cnt >= MAX_PENDING_PROPOSALS_PER_PROJECT:
                return None

            pid = new_id("kprop")
            axis = str(item.get("axis") or "energy").strip().lower()
            if axis not in ("space", "time", "energy"):
                axis = "energy"
            conn.execute(
                """
                INSERT INTO kaizen_proposals (
                    id, project_slug, axis, playbook_key, category, pattern_id, title, description,
                    rationale, acceptance_check, target_paths_json, evidence_json,
                    base_sha, base_tree_sha, evidence_digest, scanner_version, classifier_version,
                    expected_gain_pct, estimated_tokens, roi_score, fingerprint, root_cause_key,
                    state, version, writer_epoch, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending_approval', 1, ?, ?, ?)
                """,
                (
                    pid,
                    project_slug,
                    axis,
                    str(item.get("playbook_key") or "energy-architecture-hardener"),
                    str(item.get("category") or "feature_proposal"),
                    str(item.get("pattern_id") or "")[:64],
                    str(item.get("title") or "Untitled proposal")[:260],
                    str(item.get("description") or "")[:1500],
                    str(item.get("rationale") or "")[:1000],
                    str(item.get("acceptance_check") or "")[:600],
                    json.dumps(target_paths, ensure_ascii=False),
                    json.dumps(ev, ensure_ascii=False, default=str),
                    digest_info["base_sha"],
                    digest_info["base_tree_sha"],
                    digest_info["evidence_digest"],
                    scanner_ver,
                    CLASSIFIER_VERSION,
                    float(item.get("expected_gain_pct") or 8.0),
                    int(item.get("estimated_tokens") or 18000),
                    float(item.get("roi_score") or 1.0),
                    fp,
                    str(item.get("root_cause_key") or "")[:160],
                    epoch,
                    now,
                    now,
                ),
            )
            self.record_audit(
                conn,
                entity_type="proposal",
                entity_id=pid,
                project_slug=project_slug,
                from_state="",
                to_state="pending_approval",
                actor=sys_actor,
                reason=str(item.get("classification_reason") or "quarantined_proposal"),
                expected_version=1,
                observed_tree_sha=digest_info["base_tree_sha"],
                evidence_digest=digest_info["evidence_digest"],
            )
            row = conn.execute("SELECT * FROM kaizen_proposals WHERE id = ?", (pid,)).fetchone()
            return self._hydrate_proposal(dict(row))

    def list_proposals(
        self,
        *,
        project_slug: str = "",
        state: str = "",
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        lim = max(1, min(200, int(limit or 50)))
        clauses = ["1=1"]
        params: list[Any] = []
        if project_slug and project_slug != "all":
            clauses.append("project_slug = ?")
            params.append(project_slug)
        if state and state != "all":
            clauses.append("state = ?")
            params.append(state)
        params.append(lim)
        with self.db.connection() as conn:
            rows = conn.execute(
                f"""
                SELECT * FROM kaizen_proposals
                 WHERE {' AND '.join(clauses)}
                 ORDER BY CASE state WHEN 'pending_approval' THEN 0 WHEN 'approved' THEN 1 WHEN 'promoted' THEN 2 ELSE 3 END,
                          roi_score DESC, created_at DESC
                 LIMIT ?
                """,
                params,
            ).fetchall()
        return [self._hydrate_proposal(dict(r)) for r in rows]

    def proposal_counts(self, project_slug: str = "") -> dict[str, int]:
        with self.db.connection() as conn:
            if project_slug and project_slug != "all":
                rows = conn.execute(
                    "SELECT state, COUNT(*) AS cnt FROM kaizen_proposals WHERE project_slug = ? GROUP BY state",
                    (project_slug,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT state, COUNT(*) AS cnt FROM kaizen_proposals GROUP BY state"
                ).fetchall()
        counts = {"pending_approval": 0, "approved": 0, "promoted": 0, "rejected": 0, "expired": 0, "total": 0}
        for r in rows:
            st = str(r["state"] or "")
            c = int(r["cnt"] or 0)
            counts[st] = c
            counts["total"] += c
        return counts

    def approve_proposal(
        self,
        proposal_id: str,
        *,
        actor: ActorContext,
        repo_root: Path | None = None,
        expected_version: int | None = None,
        note: str = "",
    ) -> dict[str, Any]:
        """Atomically approve a pending proposal and promote it to a linked executable opportunity."""
        if not isinstance(actor, ActorContext):
            raise PermissionError("Authenticated ActorContext is required")
        actor.validate_human()
        now = utc_now_iso()

        with self.db.transaction() as conn:
            epoch = self.assert_writer_ready(conn)
            row = conn.execute("SELECT * FROM kaizen_proposals WHERE id = ?", (proposal_id,)).fetchone()
            if not row:
                raise ValueError(f"Unknown proposal: {proposal_id}")
            prop = dict(row)
            cur_ver = int(prop["version"])
            if prop["state"] != "pending_approval":
                return {
                    "ok": False,
                    "conflict": True,
                    "error": f"Proposal {proposal_id} is not pending_approval (state={prop['state']})",
                    "proposal": self._hydrate_proposal(prop),
                }
            if expected_version is not None and int(expected_version) != cur_ver:
                return {
                    "ok": False,
                    "conflict": True,
                    "error": f"Version mismatch: expected {expected_version}, current {cur_ver}",
                    "proposal": self._hydrate_proposal(prop),
                }

            target_paths, rejected_paths = _validate_and_norm_target_paths(json.loads(prop["target_paths_json"] or "[]"))
            if rejected_paths or not target_paths:
                return {
                    "ok": False,
                    "conflict": True,
                    "error": "Proposal has empty or invalid target_paths and cannot be approved for execution.",
                    "proposal": self._hydrate_proposal(prop),
                }
            if repo_root is None or not Path(repo_root).is_dir():
                return {
                    "ok": False,
                    "conflict": True,
                    "error": "Cannot verify proposal evidence: repository root is unavailable.",
                    "proposal": self._hydrate_proposal(prop),
                }
            ev = json.loads(prop["evidence_json"] or "{}")
            # Fail-closed: proposals lacking a committed-tree evidence_digest (e.g., migration backfill)
            # MUST be expired and rescanned before approval — never skip committed-tree verification!
            if not str(prop.get("evidence_digest") or "").strip():
                conn.execute(
                    """
                    UPDATE kaizen_proposals
                       SET state = 'expired', version = version + 1,
                           decision_actor = ?, decision_actor_source = ?,
                           decision_reason = 'missing_evidence_digest_rescan_required',
                           decided_at = ?, writer_epoch = ?, updated_at = ?
                     WHERE id = ? AND state = 'pending_approval' AND version = ?
                    """,
                    (actor.principal, actor.source, now, epoch, now, proposal_id, cur_ver),
                )
                self.record_audit(
                    conn,
                    entity_type="proposal",
                    entity_id=proposal_id,
                    project_slug=prop["project_slug"],
                    from_state="pending_approval",
                    to_state="expired",
                    actor=actor,
                    reason="missing_evidence_digest_rescan_required",
                    expected_version=cur_ver,
                )
                updated_prop = conn.execute("SELECT * FROM kaizen_proposals WHERE id = ?", (proposal_id,)).fetchone()
                return {
                    "ok": False,
                    "stale": True,
                    "conflict": True,
                    "error": "Proposal thiếu evidence_digest hợp lệ (đã đánh dấu hết hạn) — cần quét lại đề xuất mới.",
                    "proposal": self._hydrate_proposal(dict(updated_prop)),
                }

            fresh = compute_committed_evidence_digest(
                repo_root,
                target_paths=target_paths,
                scanner_version=str(prop["scanner_version"] or SCANNER_VERSION),
                evidence_payload=ev,
            )
            observed_tree = fresh["base_tree_sha"]
            observed_digest = fresh["evidence_digest"]
            observed_sha = fresh["base_sha"]
            if not observed_tree or fresh["evidence_digest"] != prop["evidence_digest"]:
                expire_reason = "non_git_or_missing_tree_at_approval" if not observed_tree else "stale_evidence_at_approval"
                conn.execute(
                    """
                    UPDATE kaizen_proposals
                       SET state = 'expired', version = version + 1,
                           decision_actor = ?, decision_actor_source = ?,
                           decision_reason = ?,
                           decided_at = ?, writer_epoch = ?, updated_at = ?
                     WHERE id = ? AND state = 'pending_approval' AND version = ?
                    """,
                    (actor.principal, actor.source, expire_reason, now, epoch, now, proposal_id, cur_ver),
                )
                self.record_audit(
                    conn,
                    entity_type="proposal",
                    entity_id=proposal_id,
                    project_slug=prop["project_slug"],
                    from_state="pending_approval",
                    to_state="expired",
                    actor=actor,
                    reason=expire_reason,
                    expected_version=cur_ver,
                    observed_tree_sha=observed_tree,
                    evidence_digest=observed_digest,
                )
                updated_prop = conn.execute("SELECT * FROM kaizen_proposals WHERE id = ?", (proposal_id,)).fetchone()
                return {
                    "ok": False,
                    "stale": True,
                    "conflict": True,
                    "error": (
                        "Proposal không có Git commit hợp lệ để kiểm chứng."
                        if not observed_tree
                        else "Proposal đã cũ vì mã nguồn đã thay đổi — cần quét lại đề xuất mới."
                    ),
                    "proposal": self._hydrate_proposal(dict(updated_prop)),
                }

            # Conditional transition prevents double-approval race
            cur = conn.execute(
                """
                UPDATE kaizen_proposals
                   SET state = 'promoted',
                       version = version + 1,
                       decision_actor = ?,
                       decision_actor_source = ?,
                       decision_reason = ?,
                       decided_at = ?,
                       writer_epoch = ?,
                       updated_at = ?
                 WHERE id = ? AND state = 'pending_approval' AND version = ?
                """,
                (actor.principal, actor.source, str(note or "approved_by_operator")[:400], now, epoch, now, proposal_id, cur_ver),
            )
            if cur.rowcount != 1:
                return {"ok": False, "conflict": True, "error": "Concurrent proposal state transition"}

            # Promote into a freshly linked kaizen_opportunities row inside the SAME transaction
            opp_id = new_id("kopp")
            opp_fp = f"prop:{proposal_id}:v{cur_ver + 1}"
            ev_with_prop = dict(ev)
            ev_with_prop["approved_proposal_id"] = proposal_id
            ev_with_prop["approved_by"] = actor.principal
            ev_with_prop["pattern_id"] = prop["pattern_id"]
            if note:
                ev_with_prop["operator_note"] = str(note)[:400]
            conn.execute(
                """
                INSERT INTO kaizen_opportunities (
                    id, project_slug, axis, playbook_key, category, title, description,
                    target_paths_json, evidence_json, expected_gain_pct, estimated_tokens,
                    roi_score, fingerprint, root_cause_key, status, attempt_count,
                    governance_tier, approval_state, proposal_id, pattern_id,
                    base_sha, base_tree_sha, evidence_digest, classifier_version,
                    writer_epoch, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'open', 0,
                          'proposal', 'approved', ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    opp_id,
                    prop["project_slug"],
                    prop["axis"],
                    prop["playbook_key"],
                    prop["category"],
                    prop["title"],
                    prop["description"],
                    prop["target_paths_json"],
                    json.dumps(ev_with_prop, ensure_ascii=False, default=str),
                    prop["expected_gain_pct"],
                    prop["estimated_tokens"],
                    prop["roi_score"],
                    opp_fp,
                    prop["root_cause_key"],
                    proposal_id,
                    prop["pattern_id"],
                    observed_sha or prop["base_sha"],
                    observed_tree or prop["base_tree_sha"],
                    observed_digest or prop["evidence_digest"],
                    CLASSIFIER_VERSION,
                    epoch,
                    now,
                    now,
                ),
            )
            conn.execute(
                "UPDATE kaizen_proposals SET promoted_opportunity_id = ?, updated_at = ? WHERE id = ?",
                (opp_id, now, proposal_id),
            )
            self.record_audit(
                conn,
                entity_type="proposal",
                entity_id=proposal_id,
                project_slug=prop["project_slug"],
                from_state="pending_approval",
                to_state="promoted",
                actor=actor,
                reason=str(note or f"promoted_to:{opp_id}")[:400],
                expected_version=cur_ver,
                observed_tree_sha=observed_tree,
                evidence_digest=observed_digest,
            )
            final_prop = conn.execute("SELECT * FROM kaizen_proposals WHERE id = ?", (proposal_id,)).fetchone()
            final_opp = conn.execute("SELECT * FROM kaizen_opportunities WHERE id = ?", (opp_id,)).fetchone()

        return {
            "ok": True,
            "approved": True,
            "proposal": self._hydrate_proposal(dict(final_prop)),
            "opportunity": dict(final_opp),
        }

    def reject_proposal(
        self,
        proposal_id: str,
        *,
        actor: ActorContext,
        reason: str,
        expected_version: int | None = None,
        cooldown_days: int = DEFAULT_REJECTION_COOLDOWN_DAYS,
    ) -> dict[str, Any]:
        """Atomically reject a pending proposal (mandatory non-empty reason + 14-day TTL)."""
        if not isinstance(actor, ActorContext):
            raise PermissionError("Authenticated ActorContext is required")
        actor.validate_human()
        clean_reason = str(reason or "").strip()
        if not clean_reason:
            raise ValueError("Rejection reason is required")
        now = utc_now_iso()
        cd_until = _utc_plus_days(cooldown_days)

        with self.db.transaction() as conn:
            epoch = self.assert_writer_ready(conn)
            row = conn.execute("SELECT * FROM kaizen_proposals WHERE id = ?", (proposal_id,)).fetchone()
            if not row:
                raise ValueError(f"Unknown proposal: {proposal_id}")
            prop = dict(row)
            cur_ver = int(prop["version"])
            if prop["state"] != "pending_approval":
                return {
                    "ok": False,
                    "conflict": True,
                    "error": f"Proposal {proposal_id} cannot be rejected from state={prop['state']}",
                    "proposal": self._hydrate_proposal(prop),
                }
            if expected_version is not None and int(expected_version) != cur_ver:
                return {
                    "ok": False,
                    "conflict": True,
                    "error": f"Version mismatch: expected {expected_version}, current {cur_ver}",
                    "proposal": self._hydrate_proposal(prop),
                }

            cur = conn.execute(
                """
                UPDATE kaizen_proposals
                   SET state = 'rejected',
                       version = version + 1,
                       decision_actor = ?,
                       decision_actor_source = ?,
                       decision_reason = ?,
                       decided_at = ?,
                       rejection_cooldown_until = ?,
                       writer_epoch = ?,
                       updated_at = ?
                 WHERE id = ? AND state = 'pending_approval' AND version = ?
                """,
                (actor.principal, actor.source, clean_reason[:400], now, cd_until, epoch, now, proposal_id, cur_ver),
            )
            if cur.rowcount != 1:
                return {"ok": False, "conflict": True, "error": "Concurrent proposal state transition"}

            # Ensure no linked opportunity stays open
            conn.execute(
                """
                UPDATE kaizen_opportunities
                   SET status = 'superseded', approval_state = 'rejected',
                       cooldown_until = NULL, writer_epoch = ?, updated_at = ?
                 WHERE proposal_id = ? AND status IN ('open', 'cooldown')
                """,
                (epoch, now, proposal_id),
            )
            self.record_audit(
                conn,
                entity_type="proposal",
                entity_id=proposal_id,
                project_slug=prop["project_slug"],
                from_state="pending_approval",
                to_state="rejected",
                actor=actor,
                reason=clean_reason,
                expected_version=cur_ver,
                observed_tree_sha=str(prop["base_tree_sha"] or ""),
                evidence_digest=str(prop["evidence_digest"] or ""),
            )
            final_prop = conn.execute("SELECT * FROM kaizen_proposals WHERE id = ?", (proposal_id,)).fetchone()
        return {"ok": True, "rejected": True, "proposal": self._hydrate_proposal(dict(final_prop))}

    def reopen_proposal(
        self,
        proposal_id: str,
        *,
        actor: ActorContext,
        reason: str = "reopened_by_operator",
    ) -> dict[str, Any]:
        """Reopen a previously rejected or expired proposal for fresh review."""
        if not isinstance(actor, ActorContext):
            raise PermissionError("Authenticated ActorContext is required")
        actor.validate_human()
        now = utc_now_iso()
        with self.db.transaction() as conn:
            epoch = self.assert_writer_ready(conn)
            row = conn.execute("SELECT * FROM kaizen_proposals WHERE id = ?", (proposal_id,)).fetchone()
            if not row:
                raise ValueError(f"Unknown proposal: {proposal_id}")
            prop = dict(row)
            if prop["state"] not in ("rejected", "expired"):
                return {
                    "ok": False,
                    "conflict": True,
                    "error": f"Only rejected/expired proposals can be reopened (state={prop['state']})",
                    "proposal": self._hydrate_proposal(prop),
                }
            cur_ver = int(prop["version"])
            conn.execute(
                """
                UPDATE kaizen_proposals
                   SET state = 'pending_approval', version = version + 1,
                       rejection_cooldown_until = NULL, writer_epoch = ?, updated_at = ?
                 WHERE id = ? AND version = ?
                """,
                (epoch, now, proposal_id, cur_ver),
            )
            self.record_audit(
                conn,
                entity_type="proposal",
                entity_id=proposal_id,
                project_slug=prop["project_slug"],
                from_state=prop["state"],
                to_state="pending_approval",
                actor=actor,
                reason=str(reason or "reopened_by_operator")[:400],
                expected_version=cur_ver,
                observed_tree_sha=str(prop["base_tree_sha"] or ""),
                evidence_digest=str(prop["evidence_digest"] or ""),
            )
            final_prop = conn.execute("SELECT * FROM kaizen_proposals WHERE id = ?", (proposal_id,)).fetchone()
        return {"ok": True, "reopened": True, "proposal": self._hydrate_proposal(dict(final_prop))}

    def validate_and_stamp_claim_tx(
        self,
        conn: sqlite3.Connection,
        opp_row: dict[str, Any],
        *,
        cycle_id: str,
        repo_root: Path | None = None,
    ) -> tuple[bool, str, dict[str, str]]:
        """Single Enforcement Point invoked inside claim transaction for ALL execution paths.

        Checks:
          1. schema_epoch & maintenance_mode
          2. governance_tier / approval_state / linked kaizen_proposals consistency
          3. non-empty target_paths for auto-tier
          4. committed-tree evidence_digest staleness (atomically expiring BOTH opportunity & proposal!)
        """
        epoch = self.assert_writer_ready(conn)
        opp_id = str(opp_row["id"])
        slug = str(opp_row["project_slug"])
        cat = str(opp_row.get("category") or "").strip().lower()
        tier = str(opp_row.get("governance_tier") or "auto")
        appr = str(opp_row.get("approval_state") or "not_required")
        prop_id = str(opp_row.get("proposal_id") or "")
        raw_tpaths = json.loads(opp_row.get("target_paths_json") or "[]")
        tpaths, rejected_tpaths = _validate_and_norm_target_paths(raw_tpaths if isinstance(raw_tpaths, list) else [])
        now = utc_now_iso()

        if rejected_tpaths:
            return False, "invalid_target_paths_denied", {}
        if not tpaths:
            return False, "empty_target_paths_denied", {}

        if tier == "proposal":
            if appr != "approved" or not prop_id:
                return False, "proposal_approval_required", {}
            prow = conn.execute(
                "SELECT * FROM kaizen_proposals WHERE id = ? AND project_slug = ?",
                (prop_id, slug),
            ).fetchone()
            if not prow or prow["state"] not in ("approved", "promoted"):
                return False, "proposal_not_approved", {}
            if prow["promoted_opportunity_id"] and prow["promoted_opportunity_id"] != opp_id:
                return False, "proposal_link_mismatch", {}
            # Fail-closed re-verification: ALWAYS require repo_root, committed tree, and non-empty matching digest!
            stale_reason = ""
            fresh_tree = ""
            fresh_digest = ""
            if repo_root is None or not Path(repo_root).is_dir():
                stale_reason = "missing_repo_root_at_claim"
            elif not str(prow["evidence_digest"] or "").strip():
                stale_reason = "missing_evidence_digest_at_claim"
            else:
                ev = json.loads(prow["evidence_json"] or "{}")
                fresh = compute_committed_evidence_digest(
                    repo_root,
                    target_paths=tpaths,
                    scanner_version=str(prow["scanner_version"] or SCANNER_VERSION),
                    evidence_payload=ev,
                )
                fresh_tree = fresh["base_tree_sha"]
                fresh_digest = fresh["evidence_digest"]
                if not fresh_tree:
                    stale_reason = "missing_git_tree_at_claim"
                elif fresh_digest != prow["evidence_digest"]:
                    stale_reason = "stale_evidence_at_claim"

            if stale_reason:
                # Atomic expire BOTH opportunity & proposal in same transaction!
                conn.execute(
                    """
                    UPDATE kaizen_opportunities
                       SET status = 'superseded', approval_state = 'rejected',
                           cooldown_until = NULL, writer_epoch = ?, updated_at = ?
                     WHERE id = ?
                    """,
                    (epoch, now, opp_id),
                )
                conn.execute(
                    """
                    UPDATE kaizen_proposals
                       SET state = 'expired', version = version + 1,
                           decision_reason = ?,
                           writer_epoch = ?, updated_at = ?
                     WHERE id = ?
                    """,
                    (stale_reason, epoch, now, prop_id),
                )
                self.record_audit(
                    conn,
                    entity_type="proposal",
                    entity_id=prop_id,
                    project_slug=slug,
                    from_state=str(prow["state"]),
                    to_state="expired",
                    actor=ActorContext("system:director", "internal"),
                    reason=f"{stale_reason}:{opp_id}",
                    expected_version=int(prow["version"]),
                    observed_tree_sha=fresh_tree,
                    evidence_digest=fresh_digest,
                )
                return False, "proposal_stale_expired", {}
        else:
            if cat in PROPOSAL_ONLY_CATEGORIES or cat.startswith("pattern_") or cat.startswith("proposal_"):
                return False, "proposal_only_category_blocked", {}

        claim_token = new_id("kclaim")
        parent_sha = ""
        if repo_root is not None:
            try:
                groot = resolve_git_root(repo_root)
                h = run_git_isolated(groot, ["rev-parse", "--verify", "HEAD"])
                if h.returncode == 0:
                    parent_sha = h.stdout.strip()
            except ValueError:
                pass

        boot_id = ""
        try:
            boot_id = str(get_host_boot_id() or "")
        except Exception:
            pass

        return True, "", {
            "claim_token": claim_token,
            "claimed_parent_sha": parent_sha,
            "claim_boot_id": boot_id,
            "claim_expires_at": _utc_plus_seconds(DEFAULT_CLAIM_TTL_SECONDS),
            "writer_epoch": str(epoch),
        }

    def list_audit(self, *, project_slug: str = "", limit: int = 50) -> list[dict[str, Any]]:
        lim = max(1, min(200, int(limit or 50)))
        with self.db.connection() as conn:
            if project_slug and project_slug != "all":
                rows = conn.execute(
                    "SELECT * FROM kaizen_governance_audit WHERE project_slug = ? ORDER BY created_at DESC LIMIT ?",
                    (project_slug, lim),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM kaizen_governance_audit ORDER BY created_at DESC LIMIT ?",
                    (lim,),
                ).fetchall()
        return [dict(r) for r in rows]

    @staticmethod
    def _hydrate_proposal(row: dict[str, Any]) -> dict[str, Any]:
        out = dict(row)
        try:
            out["target_paths"] = json.loads(out.get("target_paths_json") or "[]")
        except (TypeError, ValueError):
            out["target_paths"] = []
        try:
            out["evidence"] = json.loads(out.get("evidence_json") or "{}")
        except (TypeError, ValueError):
            out["evidence"] = {}
        return out
