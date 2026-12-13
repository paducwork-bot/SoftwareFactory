"""Phase 10A/10B Factory Meta-Director — Zero-Human Infinite Kaizen Loop Engine.

Orchestrates continuous 3D optimization (Space · Time · Energy) across SoftwareFactory projects:
  1. Global Kill-Switch + Daily Energy (Token & Cycle) Budget Governor + ResourceGovernor gate
  2. Zero-Token 3D Observation & ROI-Ranked Opportunity Queue (`kaizen_benchmark`)
  3. Dynamic Ephemeral AI Org Spawning (`design_kaizen_org_chart`: specialist + cross-gateway council)
  4. Isolated Git Worktree Execution on WD_BLACK (`WorktreeManager`)
  5. Immutable Verification Harness Guard (`validate_kaizen_immutable_harness` — Anti-Goodhart)
  6. 3D Pareto Frontier Ratchet (`evaluate_pareto_ratchet` — Anti-Oscillation & Anti-Churn)
  7. Strict >80% Independent Consensus Council (`evaluate_consensus_votes`)
  8. Full Zero-Human Auto-Merge to `main` + Post-Merge H1 Verification + Automatic `git reset --hard` Rollback
  9. Auto-Distillation into `knowledge-base/lessons-learned/kaizen-auto-log.md` + Instant Worktree Janitor
"""

from __future__ import annotations

import argparse
import glob
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

from .approval_service import _get_repo_merge_lock
from .context_compiler import ContextCompiler
from .contracts import ConcurrencyLimitError, DiskHeadroomMode, new_id, utc_now_iso
from .db import ControlPlaneDB, ExecutionLeaseHeartbeat
from .deploy_coordinator import DeployCoordinator
from .factory_self_optimizer import (
    DEFAULT_FACTORY_MISSION_GOAL,
    VALID_FOCUS_MODES,
    collect_factory_self_signals,
    is_factory_self_opt_opportunity,
    run_factory_multi_agent_self_audit,
    synthesize_factory_opportunities,
)
from .kaizen_benchmark import (
    _fingerprint,
    _run_timed_cmd,
    _wd_black_env,
    discover_opportunities,
    run_3d_benchmark,
)
from .kaizen_pareto import DEFAULT_TOLERANCES, evaluate_pareto_ratchet
from .mission_engine import (
    ACTIVE_MISSION_STATUSES,
    _agy_model_family,
    _classify_gateway_failure,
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
from .path_policy import is_sensitive_path, validate_kaizen_immutable_harness
from .resource_governor import ResourceGovernor
from .routines import TelegramExceptionNotifier
from .storage_guard import StorageGuard
from .worktree_manager import (
    WorktreeManager,
    _is_benign_build_path,
    compute_worktree_diff_manifest,
    get_git_bin,
    parse_porcelain_z,
    resolve_git_root,
    run_git,
)

SF_ROOT = Path(os.environ.get("SF_ROOT") or Path(__file__).resolve().parent.parent.parent)

DEFAULT_PILOT_PROFILES: dict[str, dict[str, Any]] = {
    "factory": {
        "enabled": 1,
        "merge_policy": "auto_merge_main",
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
DEFAULT_MAX_REVISION_ROUNDS = max(0, min(3, int(os.environ.get("SF_KAIZEN_MAX_REVISION_ROUNDS", "2"))))
DEFAULT_MIN_FREE_RAM_MB = max(1024, int(os.environ.get("SF_KAIZEN_MIN_FREE_RAM_MB", "4096")))
DEFAULT_MAX_PARALLEL_CYCLES = max(1, min(6, int(os.environ.get("SF_KAIZEN_MAX_PARALLEL_CYCLES", "4"))))
MAX_PARALLEL_CYCLES_LIMIT = 6
CRITIC_QUOTA_COOLDOWN_SECONDS = max(60, int(os.environ.get("SF_KAIZEN_CRITIC_QUOTA_COOLDOWN_SECONDS", "1800")))
_AGY_CRITIC_FALLBACK_MODELS: tuple[str, ...] = (
    "gemini-4-carbon-high",
    "gemini-4-hydrogen-high",
    "gemini-4-carbon-medium",
    "gemini-4-neon-xhigh",
    "gemini-4-neon-high",
)
DIRECTOR_SINGLETON_LEASE_KEY = "singleton:kaizen_director"
DIRECTOR_SLOT_LEASE_PREFIX = "kaizen_director:slot:"
KAIZEN_SYNC_BRANCH = (os.environ.get("SF_KAIZEN_SYNC_BRANCH") or "kaizen/live").strip() or "kaizen/live"
_NOISY_STATIC_CATEGORIES_FOR_FACTORY: frozenset[str] = frozenset({
    "modularize_oversized_files",
    "duplicate_code_consolidation",
    "dead_code_pruning",
    "dead_exports",
    "eliminate_blocking_io_waterfalls",
    "sql_projection_and_indexing",
})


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


def _norm_rel_paths(paths: Any) -> list[str]:
    """Normalize repo-relative file/dir target paths for deterministic overlap detection."""
    out: list[str] = []
    seen: set[str] = set()
    for p in (paths or []):
        s = str(p or "").strip().replace("\\", "/")
        while s.startswith("./"):
            s = s[2:]
        s = s.strip("/")
        if s and s not in seen:
            seen.add(s)
            out.append(s)
    return out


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


def _extract_usage_total_tokens(res: Any) -> int:
    """Extract total token count across all CLI adapters (handles Codex/Claude shapes where total_tokens is omitted)."""
    if not isinstance(res, dict):
        return 0
    usage = res.get("usage") if isinstance(res.get("usage"), dict) else {}
    raw_tot = usage.get("total_tokens") or res.get("total_tokens")
    if raw_tot is not None:
        try:
            v = int(raw_tot)
            if v > 0:
                return v
        except (TypeError, ValueError):
            pass
    in_tok = usage.get("input_tokens") or usage.get("prompt_tokens") or 0
    out_tok = usage.get("output_tokens") or usage.get("completion_tokens") or 0
    try:
        return max(0, int(in_tok) + int(out_tok))
    except (TypeError, ValueError):
        return 0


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


def _live_repo_dirty_paths(git_root: Path) -> list[str]:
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
        return "", False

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
        return "", False

    add_r = run_git(wt_path, ["add", "-A"])
    if add_r.returncode != 0:
        return "", False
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
        self.notifier = notifier or TelegramExceptionNotifier()
        self.compiler = ContextCompiler()
        self.deploy_coord = deploy_coordinator or DeployCoordinator(
            barrier_path=self.guard.config.worktrees_dir.parent / "sf-deploy-barrier.json",
        )
        self.min_free_ram_mb = max(
            1024,
            int(min_free_ram_mb if min_free_ram_mb is not None else DEFAULT_MIN_FREE_RAM_MB),
        )

        self._lock = threading.Lock()
        self._distill_lock = threading.Lock()
        self._baseline_refresh_locks: dict[str, threading.Lock] = {}
        self._live_cycles: dict[str, dict[str, Any]] = {}
        self._cancel_events: dict[str, threading.Event] = {}
        self._active_cycle_slots: dict[str, str] = {}
        self._pending_worker_spawns: int = 0
        self._critic_gateway_cooldown: dict[str, dict[str, Any]] = {}
        self._codex_quota_cache: tuple[float, dict[str, Any]] | None = None
        self._pending_factory_deploy: dict[str, Any] | None = None
        self._last_factory_deploy: dict[str, Any] | None = None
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
                "execution_mode": it.get("merge_policy") or "auto_merge_main",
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
            live_ids = set(self._live_cycles.keys())
        now = utc_now_iso()
        requeued = 0
        orphaned_wts: list[tuple[str, str, str]] = []
        try:
            with self.db.transaction() as conn:
                rows = conn.execute(
                    "SELECT id, project_slug, opportunity_id, worktree_path, exported_branch FROM kaizen_cycles WHERE status = 'running'"
                ).fetchall()
                for r in rows:
                    cid = str(r["id"] or "")
                    if cid in live_ids:
                        continue
                    conn.execute(
                        """
                        UPDATE kaizen_cycles
                           SET status = 'deferred',
                               summary = CASE WHEN summary = '' THEN 'Interrupted by server restart — requeued' ELSE summary END,
                               finished_at = COALESCE(finished_at, ?)
                         WHERE id = ? AND status = 'running'
                        """,
                        (now, cid),
                    )
                    requeued += 1
                    wt_str = str(r["worktree_path"] or "").strip()
                    if wt_str and not str(r["exported_branch"] or "").strip():
                        orphaned_wts.append((str(r["project_slug"] or ""), cid, wt_str))
                opp_rows = conn.execute(
                    "SELECT id, last_cycle_id FROM kaizen_opportunities WHERE status = 'running'"
                ).fetchall()
                for o in opp_rows:
                    if str(o["last_cycle_id"] or "") in live_ids:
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
                        self.wt.remove_worktree(git_root, wt_p)
                    else:
                        run_git(git_root, ["worktree", "prune"])
                    short_id = cid[-8:]
                    for axis_name in ("space", "time", "energy"):
                        run_git(git_root, ["branch", "-D", f"sf/kaizen-{axis_name}-{short_id}"])
            except Exception:
                pass
        return requeued

    # ── Global Director State & Unlimited / Optional Budget Governor ──────────

    def _ensure_director_row(self) -> dict[str, Any]:
        today = _utc_today_str()
        now = utc_now_iso()
        with self.db.transaction() as conn:
            conn.execute(
                """
                INSERT OR IGNORE INTO kaizen_director_state (
                    id, enabled, paused_reason, daily_token_cap, tokens_used_today,
                    budget_date_utc, cycles_today, max_cycles_per_day, focus_mode,
                    mission_goal, updated_at
                ) VALUES ('global', 0, 'Awaiting explicit activation', 0, 0, ?, 0, 0, 'factory_first', ?, ?)
                """,
                (today, DEFAULT_FACTORY_MISSION_GOAL, now),
            )
            row = dict(conn.execute("SELECT * FROM kaizen_director_state WHERE id = 'global'").fetchone())
            if row.get("budget_date_utc") != today:
                conn.execute(
                    """
                    UPDATE kaizen_director_state
                       SET budget_date_utc = ?, tokens_used_today = 0, cycles_today = 0, updated_at = ?
                     WHERE id = 'global'
                    """,
                    (today, now),
                )
                row["budget_date_utc"] = today
                row["tokens_used_today"] = 0
                row["cycles_today"] = 0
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
        row["remaining_tokens_today"] = (
            None
            if row["token_limit_unlimited"]
            else max(0, int(row["daily_token_cap"]) - int(row["tokens_used_today"]))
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
        if enabled is True or max_parallel_cycles is not None:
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
            "merge_policy": row.get("merge_policy") or "auto_merge_main",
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
        with self.db.transaction() as conn:
            for item in items:
                fp = str(item["fingerprint"])
                existing = conn.execute(
                    "SELECT * FROM kaizen_opportunities WHERE project_slug = ? AND fingerprint = ?",
                    (project_slug, fp),
                ).fetchone()
                if existing:
                    ex = dict(existing)
                    next_status = ex["status"]
                    if next_status == "cooldown" and ex.get("cooldown_until") and ex["cooldown_until"] <= now:
                        next_status = "open"
                    elif next_status == "superseded":
                        next_status = "open"
                    conn.execute(
                        """
                        UPDATE kaizen_opportunities
                           SET title = ?, description = ?, target_paths_json = ?, evidence_json = ?,
                               expected_gain_pct = ?, estimated_tokens = ?, roi_score = ?,
                               status = ?, updated_at = ?
                         WHERE id = ?
                        """,
                        (
                            item["title"],
                            item.get("description") or "",
                            json.dumps(item.get("target_paths") or [], ensure_ascii=False),
                            json.dumps(item.get("evidence") or {}, ensure_ascii=False, default=str),
                            float(item.get("expected_gain_pct") or 5.0),
                            int(item.get("estimated_tokens") or 15000),
                            float(item.get("roi_score") or 1.0),
                            next_status,
                            now,
                            ex["id"],
                        ),
                    )
                    row = dict(conn.execute("SELECT * FROM kaizen_opportunities WHERE id = ?", (ex["id"],)).fetchone())
                else:
                    oid = new_id("kopp")
                    conn.execute(
                        """
                        INSERT INTO kaizen_opportunities (
                            id, project_slug, axis, playbook_key, category, title, description,
                            target_paths_json, evidence_json, expected_gain_pct, estimated_tokens,
                            roi_score, fingerprint, status, attempt_count, created_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'open', 0, ?, ?)
                        """,
                        (
                            oid,
                            project_slug,
                            item["axis"],
                            item["playbook_key"],
                            item["category"],
                            item["title"],
                            item.get("description") or "",
                            json.dumps(item.get("target_paths") or [], ensure_ascii=False),
                            json.dumps(item.get("evidence") or {}, ensure_ascii=False, default=str),
                            float(item.get("expected_gain_pct") or 5.0),
                            int(item.get("estimated_tokens") or 15000),
                            float(item.get("roi_score") or 1.0),
                            fp,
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

    def _hydrate_cycle(self, row: dict[str, Any]) -> dict[str, Any]:
        out = dict(row)
        out["spawned_agents"] = _safe_json_loads(out.get("spawned_agents_json"), [])
        out["immutable_guard"] = _safe_json_loads(out.get("immutable_guard_json"), {})
        out["pareto_verdict"] = _safe_json_loads(out.get("pareto_verdict_json"), {})
        out["council_verdict"] = _safe_json_loads(out.get("council_verdict_json"), {})
        out["post_merge_h1"] = _safe_json_loads(out.get("post_merge_h1_json"), {})
        return out

    # ── Execution Lease & Active Mission Coordination Helpers ─────────────────

    def _find_active_mission_for_project(self, project_slug: str) -> dict[str, Any] | None:
        """Return an active mission owning `project_slug` if any exists (Director yields to Mission Engine)."""
        slug = str(project_slug or "").strip()
        if not slug:
            return None
        statuses = sorted(ACTIVE_MISSION_STATUSES)
        placeholders = ", ".join("?" for _ in statuses)
        try:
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
        except Exception:
            return None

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
        if lease_keys:
            if self.db.verify_execution_leases(lease_keys, holder_id):
                return True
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
                if lk.startswith(DIRECTOR_SLOT_LEASE_PREFIX) and str(row.get("holder_id") or "") == holder_id:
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

            # Yield immediately if another workload (e.g., Mission on same project or exclusive observe) holds project:<slug> or singleton
            active_leases = self.db.list_execution_leases()
            blocking = [
                r for r in active_leases
                if str(r.get("lease_key") or "") in (proj_key, DIRECTOR_SINGLETON_LEASE_KEY)
            ]
            if blocking:
                return None, False, [], {
                    "acquired": False,
                    "reason": "lease_busy",
                    "keys": [proj_key],
                    "conflicts": blocking,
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
                    # Re-check project:<slug> once after claiming slot to guard against concurrent Mission race
                    post_block = [
                        r for r in self.db.list_execution_leases()
                        if str(r.get("lease_key") or "") in (proj_key, DIRECTOR_SINGLETON_LEASE_KEY)
                    ]
                    if post_block:
                        try:
                            self.db.release_execution_leases([slot_key], holder)
                        except Exception:
                            pass
                        return None, False, [], {
                            "acquired": False,
                            "reason": "lease_busy",
                            "keys": [proj_key],
                            "conflicts": post_block,
                        }
                    return holder, True, [slot_key], {**res, "slot_key": slot_key, "slot_index": idx}
                last_conflicts.extend(res.get("conflicts") or [])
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
            if owned_lease:
                lease_hb = ExecutionLeaseHeartbeat(
                    self.db,
                    keys=lease_keys,
                    holder_id=active_holder,
                    ttl_seconds=lease_ttl_seconds,
                ).start()

        try:
            profile = self.get_or_create_profile(project_slug)
            pdir = self._resolve_project_dir(project_slug)
            frontier = self.get_frontier_snapshot(project_slug)

            b_url = benchmark_url.strip() or str(profile.get("benchmark_url") or "").strip()
            report = run_3d_benchmark(
                pdir,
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
            raw_opps = discover_opportunities(
                report,
                project_slug=project_slug,
                axes_weights=profile.get("axes_weights"),
            )
            signal_digest: dict[str, Any] | None = None
            if project_slug == "factory":
                signal_digest = self.get_factory_signal_digest(persist=True)
                self_opps = synthesize_factory_opportunities(
                    signal_digest,
                    sf_root=self.sf_root,
                    axes_weights=profile.get("axes_weights"),
                )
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
                if self_opps or existing_real_cnt > 0:
                    raw_opps = self_opps + [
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
                else:
                    raw_opps = self_opps + raw_opps
                self._supersede_non_factory_opportunities()
            upserted = self._upsert_opportunities(project_slug, raw_opps)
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
                with self.db.transaction() as conn:
                    conn.execute(
                        "UPDATE kaizen_director_state SET last_signal_digest_json = ?, updated_at = ? WHERE id = 'global'",
                        (json.dumps(digest, ensure_ascii=False, default=str)[:48000], utc_now_iso()),
                    )
            except Exception:
                pass
        return digest

    def refresh_factory_self_signals(self, *, lookback_days: int = 14) -> dict[str, Any]:
        """Mine multi-source signals and upsert prioritized `factory` self-optimization opportunities (0-token)."""
        digest = self.get_factory_signal_digest(lookback_days=lookback_days, persist=True)
        prof = self.get_or_create_profile("factory")
        self._supersede_non_factory_opportunities()
        raw_opps = synthesize_factory_opportunities(
            digest,
            sf_root=self.sf_root,
            axes_weights=prof.get("axes_weights"),
        )
        upserted = self._upsert_opportunities("factory", raw_opps) if raw_opps else []
        return {
            "ok": True,
            "signal_digest": digest,
            "opportunities_upserted": len(upserted),
            "opportunities": upserted,
        }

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
        invoke_fn: Callable[..., dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Run an autonomous multi-agent READ-ONLY self-audit of SoftwareFactory and queue verified P0/P1 tasks."""
        if not force and not (self.sf_root / ".git").exists():
            return {"ok": True, "skipped": True, "reason": "factory_git_missing", "proposals": []}

        state = self._ensure_director_row()
        prof = self.get_or_create_profile("factory")
        digest = self.get_factory_signal_digest(lookback_days=lookback_days, persist=True)
        # Always upsert 0-token signal opportunities first
        sig_opps = synthesize_factory_opportunities(
            digest,
            sf_root=self.sf_root,
            axes_weights=prof.get("axes_weights"),
        )
        if sig_opps:
            self._upsert_opportunities("factory", sig_opps)

        audit_res = run_factory_multi_agent_self_audit(
            self.sf_root,
            digest,
            verified_gateways=self._list_verified_gateways(),
            governor=self.governor,
            mission_goal=state["mission_goal"],
            axes_weights=prof.get("axes_weights"),
            cycle_id=new_id("ksaudit"),
            invoke_fn=invoke_fn,
        )
        proposals = audit_res.get("proposals") or []
        upserted = self._upsert_opportunities("factory", proposals) if proposals else []
        toks = max(0, int(audit_res.get("tokens_used") or 0))
        if toks > 0:
            self._record_director_usage(tokens_delta=toks)
        now = utc_now_iso()
        if not audit_res.get("skipped"):
            try:
                with self.db.transaction() as conn:
                    conn.execute(
                        "UPDATE kaizen_director_state SET last_self_audit_at = ?, updated_at = ? WHERE id = 'global'",
                        (now, now),
                    )
            except Exception:
                pass
        return {
            **audit_res,
            "opportunities_upserted": len(upserted),
            "opportunities": upserted,
            "signal_counts": digest.get("summary_counts") or {},
        }

    def get_director_status(self) -> dict[str, Any]:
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
            profiles = [
                self._hydrate_profile(dict(r))
                for r in conn.execute(
                    "SELECT * FROM kaizen_profiles ORDER BY CASE WHEN project_slug = 'factory' THEN 0 ELSE 1 END ASC, project_slug ASC"
                ).fetchall()
            ]
            open_opps = int(
                conn.execute("SELECT COUNT(*) FROM kaizen_opportunities WHERE status = 'open'").fetchone()[0]
            )
            factory_open_opps = int(
                conn.execute(
                    "SELECT COUNT(*) FROM kaizen_opportunities WHERE project_slug = 'factory' AND status = 'open'"
                ).fetchone()[0]
            )
            recent_cycles = [
                self._hydrate_cycle(dict(r))
                for r in conn.execute("SELECT * FROM kaizen_cycles ORDER BY created_at DESC LIMIT 12").fetchall()
            ]
            # Cumulative & 24h token telemetry (completed cycles; in-flight live tokens added below without double-counting)
            cutoff_24h = (datetime.now(timezone.utc) - timedelta(hours=24)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
            tok_all_row = conn.execute(
                """
                SELECT COALESCE(SUM(tokens_used), 0) AS total_tok,
                       COALESCE(AVG(CASE WHEN tokens_used > 0 THEN tokens_used END), 0) AS avg_tok,
                       SUM(CASE WHEN tokens_used > 0 THEN 1 ELSE 0 END) AS nonzero_cnt
                  FROM kaizen_cycles
                 WHERE status != 'running'
                """
            ).fetchone()
            tok_24h_row = conn.execute(
                """
                SELECT COALESCE(SUM(tokens_used), 0) AS total_tok_24h,
                       COUNT(*) AS cycles_24h
                  FROM kaizen_cycles
                 WHERE status != 'running' AND created_at >= ?
                """,
                (cutoff_24h,),
            ).fetchone()
            recent_tok_rows = conn.execute(
                """
                SELECT id, project_slug, axis, status, tokens_used, created_at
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
        tokens_last_24h = int((tok_24h_row["total_tok_24h"] if tok_24h_row else 0) or 0) + tokens_in_flight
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
                "tokens_used": live_t,
                "is_live": lr is not None,
                "created_at": str(r["created_at"] or ""),
            })
        token_telemetry = {
            "tokens_used_today": completed_today_tok,
            "tokens_in_flight": tokens_in_flight,
            "effective_tokens_today": completed_today_tok + tokens_in_flight,
            "tokens_last_24h": tokens_last_24h,
            "tokens_all_time": tokens_all_time,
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
            active_parallel_cnt = len(self._active_cycle_slots)
            pending_deploy = dict(self._pending_factory_deploy) if self._pending_factory_deploy else None
            last_deploy = dict(self._last_factory_deploy) if self._last_factory_deploy else None
        pending_approvals = self.list_pending_merge_approvals()
        signal_digest = state.get("last_signal_digest") or {}
        codex_quota = self._get_codex_quota_snapshot()
        critic_failover = self._get_critic_failover_status(use_live_quota_probe=True)
        deploy_coord_status = self.deploy_coord.get_status(active_counts=self._collect_active_deploy_parties())
        backlog_status = self._get_backlog_status("factory")
        git_sync = self.get_git_sync_status("factory")
        return {
            "ok": True,
            "director": state,
            "min_free_ram_mb": self.min_free_ram_mb,
            "max_parallel_cycles": int(state.get("max_parallel_cycles") or DEFAULT_MAX_PARALLEL_CYCLES),
            "active_parallel_cycles": max(active_parallel_cnt, len(live_runs)),
            "token_telemetry": token_telemetry,
            "scheduler_alive": sched_alive,
            "last_manual_dispatch": last_manual,
            "gateway_routing": routing,
            "codex_quota": codex_quota,
            "critic_failover": critic_failover,
            "deploy_coordination": deploy_coord_status,
            "git_sync": git_sync,
            "backlog_status": backlog_status,
            "auto_deploy": {
                "enabled": True,
                "pending": pending_deploy or (deploy_coord_status if deploy_coord_status.get("active") else None),
                "last_deploy": last_deploy or deploy_coord_status.get("last_deployed"),
            },
            "profiles": profiles,
            "open_opportunities_count": open_opps,
            "factory_open_opportunities_count": factory_open_opps,
            "signal_counts": signal_digest.get("summary_counts") or {},
            "pending_merge_approvals": pending_approvals,
            "pending_merge_approvals_count": len(pending_approvals),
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

    def get_project_dashboard(self, project_slug: str) -> dict[str, Any]:
        profile = self.get_or_create_profile(project_slug)
        frontier = self.get_frontier_snapshot(project_slug)
        with self.db.connection() as conn:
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
            cycles = [
                self._hydrate_cycle(dict(r))
                for r in conn.execute(
                    "SELECT * FROM kaizen_cycles WHERE project_slug = ? ORDER BY created_at DESC LIMIT 60",
                    (project_slug,),
                ).fetchall()
            ]
            successful_cycles = [
                self._hydrate_cycle(dict(r))
                for r in conn.execute(
                    """
                    SELECT * FROM kaizen_cycles
                     WHERE project_slug = ? AND status IN ('exported', 'merged')
                     ORDER BY created_at DESC LIMIT 30
                    """,
                    (project_slug,),
                ).fetchall()
            ]
            status_counts = {
                str(r["status"]): int(r["cnt"])
                for r in conn.execute(
                    "SELECT status, COUNT(*) AS cnt FROM kaizen_cycles WHERE project_slug = ? GROUP BY status",
                    (project_slug,),
                ).fetchall()
            }
        return {
            "ok": True,
            "project_slug": project_slug,
            "profile": profile,
            "frontier_snapshot": frontier,
            "snapshots": snaps,
            "opportunities": opps,
            "cycles": cycles,
            "successful_cycles": successful_cycles,
            "cycle_status_counts": status_counts,
            "pending_merge_approvals": self.list_pending_merge_approvals(project_slug),
            "git_sync": self.get_git_sync_status(project_slug),
            "director": self._ensure_director_row(),
        }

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
        now = utc_now_iso()
        with self.db.transaction() as conn:
            # Re-open expired cooldown opportunities
            conn.execute(
                """
                UPDATE kaizen_opportunities
                   SET status = 'open', cooldown_until = NULL, updated_at = ?
                 WHERE project_slug = ? AND status = 'cooldown'
                   AND cooldown_until IS NOT NULL AND cooldown_until <= ?
                """,
                (now, project_slug, now),
            )
            if opportunity_id:
                row = conn.execute(
                    "SELECT * FROM kaizen_opportunities WHERE id = ? AND project_slug = ?",
                    (opportunity_id, project_slug),
                ).fetchone()
                return self._hydrate_opportunity(dict(row)) if row else None

            clauses = ["project_slug = ?", "status = 'open'", "attempt_count < ?"]
            params: list[Any] = [project_slug, _MAX_OPPORTUNITY_ATTEMPTS]
            if axis and axis in ("space", "time", "energy"):
                clauses.append("axis = ?")
                params.append(axis)
            row = conn.execute(
                f"""
                SELECT * FROM kaizen_opportunities
                 WHERE {' AND '.join(clauses)}
                 ORDER BY roi_score DESC, attempt_count ASC, created_at ASC
                 LIMIT 1
                """,
                params,
            ).fetchone()
            return self._hydrate_opportunity(dict(row)) if row else None

    def _sibling_locked_paths(self, project_slug: str, *, exclude_cycle_id: str = "") -> list[str]:
        """Return sorted repo-relative paths currently owned by OTHER running cycles on `project_slug`."""
        locked: set[str] = set()
        with self._lock:
            for cid, rec in self._live_cycles.items():
                if cid == exclude_cycle_id or rec.get("project_slug") != project_slug:
                    continue
                for p in _norm_rel_paths(rec.get("owned_paths") or []):
                    locked.add(p)
        try:
            with self.db.connection() as conn:
                rows = conn.execute(
                    "SELECT last_cycle_id, target_paths_json FROM kaizen_opportunities WHERE project_slug = ? AND status = 'running'",
                    (project_slug,),
                ).fetchall()
            for r in rows:
                if exclude_cycle_id and str(r["last_cycle_id"] or "") == exclude_cycle_id:
                    continue
                for p in _norm_rel_paths(_safe_json_loads(r["target_paths_json"], [])):
                    locked.add(p)
        except Exception:
            pass
        return sorted(locked)

    def _get_backlog_status(self, project_slug: str = "factory") -> dict[str, Any]:
        """Summarize RETRYABLE backlog (Deferred/Paused Tier 0 + Failed/Connection-Error Tier 1) vs Brand-New (Tier 2).

        Legitimately rejected proposals (`discarded` / `rolled_back` with explicit reason) are FINAL (`superseded`)
        and are NEVER re-queued as pending backlog.
        """
        out = {
            "deferred_count": 0,
            "failed_count": 0,
            "retryable_count": 0,
            "rejected_count": 0,  # backward-compatible alias for retryable failed count
            "new_count": 0,
            "unresolved_backlog_count": 0,
            "backlog_drain_mode": False,
        }
        try:
            with self.db.connection() as conn:
                rows = conn.execute(
                    """
                    SELECT o.status, o.last_cycle_id,
                           (SELECT c.status FROM kaizen_cycles c WHERE c.id = o.last_cycle_id) AS last_cyc_status,
                           EXISTS (
                               SELECT 1 FROM kaizen_cycles pc
                                WHERE pc.opportunity_id = o.id AND pc.status = 'deferred'
                           ) AS had_deferred,
                           EXISTS (
                               SELECT 1 FROM kaizen_cycles pc
                                WHERE pc.opportunity_id = o.id AND pc.status = 'failed'
                           ) AS had_failed
                      FROM kaizen_opportunities o
                     WHERE o.project_slug = ?
                       AND o.status IN ('open', 'running', 'cooldown')
                       AND o.attempt_count < ?
                    """,
                    (project_slug, _MAX_OPPORTUNITY_ATTEMPTS),
                ).fetchall()
            for r in rows:
                ost = str(r["status"] or "").strip().lower()
                lcid = str(r["last_cycle_id"] or "").strip()
                lcst = str(r["last_cyc_status"] or "").strip().lower()
                if ost == "running":
                    if r["had_deferred"]:
                        out["deferred_count"] += 1
                    elif r["had_failed"]:
                        out["failed_count"] += 1
                elif not lcid:
                    out["new_count"] += 1
                elif lcst in ("deferred", "exported"):
                    out["deferred_count"] += 1
                elif lcst == "failed":
                    out["failed_count"] += 1
            out["retryable_count"] = out["deferred_count"] + out["failed_count"]
            out["rejected_count"] = out["failed_count"]
            out["unresolved_backlog_count"] = out["retryable_count"]
            out["backlog_drain_mode"] = out["retryable_count"] > 0
        except Exception:
            pass
        return out

    def _get_last_cycle_postmortem(self, opportunity: dict[str, Any]) -> str:
        """Build a concise postmortem from an opportunity's prior rejected/failed cycle so retries never repeat the same mistake."""
        prev_cid = str(opportunity.get("last_cycle_id") or "").strip()
        if not prev_cid:
            return ""
        try:
            with self.db.connection() as conn:
                row = conn.execute(
                    """
                    SELECT status, summary, immutable_guard_json, pareto_verdict_json, council_verdict_json
                      FROM kaizen_cycles
                     WHERE id = ?
                    """,
                    (prev_cid,),
                ).fetchone()
            if not row or str(row["status"] or "") not in ("discarded", "failed", "rolled_back"):
                return ""
            lines: list[str] = []
            summ = str(row["summary"] or "").strip()
            if summ:
                lines.append(f"- Prior outcome ({row['status']}): {summ[:300]}")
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
            for vt in (cv.get("votes") or []):
                if isinstance(vt, dict) and vt.get("external_cli_reviewed") and vt.get("vote") != "approve":
                    for fx in (vt.get("required_fixes") or [])[:4]:
                        fxs = str(fx or "").strip()
                        if fxs and fxs not in req_fixes:
                            req_fixes.append(fxs[:220])
            if req_fixes:
                lines.append(f"- Prior Critic required fixes: {json.dumps(req_fixes[:4], ensure_ascii=False)}")
            if not lines:
                return ""
            return (
                "\n=== PRIOR ATTEMPT POSTMORTEM (FIX THE ROOT CAUSE — DO NOT REPEAT THIS MISTAKE) ===\n"
                + "\n".join(lines)
                + "\n"
            )
        except Exception:
            return ""

    def _claim_next_opportunity(
        self,
        project_slug: str,
        *,
        cycle_id: str,
        opportunity_id: str | None = None,
        axis: str | None = None,
    ) -> tuple[dict[str, Any] | None, str]:
        """Atomically select and claim ONE open opportunity (`status -> 'running'`) with STRICT file-ownership disjointness.

        When another cycle is already `running` on `project_slug`:
          - NEVER claims an opportunity whose `target_paths` overlap any currently running sibling's `target_paths`.
          - NEVER claims a wildcard opportunity (`target_paths == []`) alongside another running sibling.
          - Returns `(None, 'target_paths_overlap_running')` instead of launching colliding workers.
        """
        now = utc_now_iso()
        # Capture live dynamically narrowed paths from sibling workers before DB transaction
        live_sibling_paths: set[str] = set()
        with self._lock:
            for cid, rec in self._live_cycles.items():
                if cid != cycle_id and rec.get("project_slug") == project_slug:
                    for p in _norm_rel_paths(rec.get("owned_paths") or []):
                        live_sibling_paths.add(p)

        with self.db.transaction() as conn:
            # 0) Auto-retire exhausted opportunities (`attempt_count >= max`) AND any finalized rejected
            #    opportunities (`discarded` / `rolled_back` — already rejected with reason, never retry!)
            conn.execute(
                """
                UPDATE kaizen_opportunities
                   SET status = 'superseded', cooldown_until = NULL, updated_at = ?
                 WHERE project_slug = ? AND status IN ('open', 'cooldown')
                   AND (
                       attempt_count >= ?
                       OR (
                           last_cycle_id IS NOT NULL AND last_cycle_id != ''
                           AND EXISTS (
                               SELECT 1 FROM kaizen_cycles lc
                                WHERE lc.id = kaizen_opportunities.last_cycle_id
                                  AND lc.status IN ('discarded', 'rolled_back')
                           )
                       )
                   )
                """,
                (now, project_slug, _MAX_OPPORTUNITY_ATTEMPTS),
            )
            # 1) Re-open expired cooldown opportunities (retryable transient failures only)
            conn.execute(
                """
                UPDATE kaizen_opportunities
                   SET status = 'open', cooldown_until = NULL, updated_at = ?
                 WHERE project_slug = ? AND status = 'cooldown'
                   AND cooldown_until IS NOT NULL AND cooldown_until <= ?
                """,
                (now, project_slug, now),
            )
            # 2) Strict Retry-First Policy on `factory`: ALWAYS finish retryable Deferred/Paused (Tier 0)
            #    and retryable Failed/Connection-Error (Tier 1) items BEFORE starting ANY brand-new Tier 2 item!
            #    Legitimately rejected (`discarded` / `rolled_back`) proposals are FINAL and excluded.
            unresolved_backlog = 0
            if project_slug == "factory" and not opportunity_id:
                unresolved_backlog = int(
                    conn.execute(
                        """
                        SELECT COUNT(*) FROM kaizen_opportunities o
                         WHERE o.project_slug = ?
                           AND o.attempt_count < ?
                           AND (
                               (
                                   o.status IN ('open', 'cooldown')
                                   AND o.last_cycle_id IS NOT NULL AND o.last_cycle_id != ''
                                   AND EXISTS (
                                       SELECT 1 FROM kaizen_cycles lc
                                        WHERE lc.id = o.last_cycle_id
                                          AND lc.status IN ('deferred', 'failed', 'exported')
                                   )
                               )
                               OR (
                                   o.status = 'running'
                                   AND EXISTS (
                                       SELECT 1 FROM kaizen_cycles pc
                                        WHERE pc.opportunity_id = o.id
                                          AND pc.status IN ('deferred', 'failed')
                                   )
                               )
                           )
                        """,
                        (project_slug, _MAX_OPPORTUNITY_ATTEMPTS),
                    ).fetchone()[0]
                )
                if unresolved_backlog > 0:
                    open_backlog = int(
                        conn.execute(
                            """
                            SELECT COUNT(*) FROM kaizen_opportunities o
                             WHERE o.project_slug = ?
                               AND o.status = 'open'
                               AND o.attempt_count < ?
                               AND o.last_cycle_id IS NOT NULL AND o.last_cycle_id != ''
                               AND EXISTS (
                                   SELECT 1 FROM kaizen_cycles lc
                                    WHERE lc.id = o.last_cycle_id
                                      AND lc.status IN ('deferred', 'failed', 'exported')
                               )
                            """,
                            (project_slug, _MAX_OPPORTUNITY_ATTEMPTS),
                        ).fetchone()[0]
                    )
                    if open_backlog == 0:
                        # Wake cooled-down retryable (`failed` / `deferred`) items immediately so transient errors retry right away!
                        conn.execute(
                            """
                            UPDATE kaizen_opportunities
                               SET status = 'open', cooldown_until = NULL, updated_at = ?
                             WHERE project_slug = ?
                               AND status = 'cooldown'
                               AND attempt_count < ?
                               AND last_cycle_id IS NOT NULL AND last_cycle_id != ''
                               AND EXISTS (
                                   SELECT 1 FROM kaizen_cycles lc
                                    WHERE lc.id = kaizen_opportunities.last_cycle_id
                                      AND lc.status IN ('deferred', 'failed')
                               )
                            """,
                            (now, project_slug, _MAX_OPPORTUNITY_ATTEMPTS),
                        )
            running_rows = conn.execute(
                "SELECT id, target_paths_json FROM kaizen_opportunities WHERE project_slug = ? AND status = 'running'",
                (project_slug,),
            ).fetchall()
            has_running_sibling = len(running_rows) > 0 or bool(live_sibling_paths)
            running_paths: set[str] = set(live_sibling_paths)
            running_has_wildcard = False
            for rr in running_rows:
                rpaths = _norm_rel_paths(_safe_json_loads(rr["target_paths_json"], []))
                if not rpaths:
                    running_has_wildcard = True
                else:
                    running_paths.update(rpaths)

            if opportunity_id:
                row = conn.execute(
                    "SELECT * FROM kaizen_opportunities WHERE id = ? AND project_slug = ? AND status != 'running'",
                    (opportunity_id, project_slug),
                ).fetchone()
                if not row:
                    return None, "no_eligible_opportunity"
                cpaths = _norm_rel_paths(_safe_json_loads(row["target_paths_json"], []))
                if has_running_sibling and (running_has_wildcard or not cpaths or _paths_conflict(cpaths, running_paths)):
                    return None, "target_paths_overlap_running"
                cur = conn.execute(
                    """
                    UPDATE kaizen_opportunities
                       SET status = 'running',
                           cooldown_until = NULL,
                           last_cycle_id = ?,
                           attempt_count = attempt_count + 1,
                           updated_at = ?
                     WHERE id = ? AND status != 'running'
                    """,
                    (cycle_id, now, row["id"]),
                )
                if cur.rowcount != 1:
                    return None, "no_eligible_opportunity"
                updated = conn.execute("SELECT * FROM kaizen_opportunities WHERE id = ?", (row["id"],)).fetchone()
                return (self._hydrate_opportunity(dict(updated)), "") if updated else (None, "no_eligible_opportunity")

            clauses = ["project_slug = ?", "status = 'open'", "attempt_count < ?"]
            params: list[Any] = [project_slug, _MAX_OPPORTUNITY_ATTEMPTS]
            if project_slug == "factory" and unresolved_backlog > 0:
                clauses.append(
                    "last_cycle_id IS NOT NULL AND last_cycle_id != '' "
                    "AND EXISTS (SELECT 1 FROM kaizen_cycles lc WHERE lc.id = kaizen_opportunities.last_cycle_id "
                    "AND lc.status IN ('deferred', 'failed', 'exported'))"
                )
            if axis and axis in ("space", "time", "energy"):
                clauses.append("axis = ?")
                params.append(axis)
            candidates = conn.execute(
                f"""
                SELECT * FROM kaizen_opportunities
                 WHERE {' AND '.join(clauses)}
                 ORDER BY CASE
                            WHEN EXISTS (
                                SELECT 1 FROM kaizen_cycles lc
                                 WHERE lc.id = kaizen_opportunities.last_cycle_id
                                   AND lc.status IN ('deferred', 'exported')
                            ) THEN 0
                            WHEN EXISTS (
                                SELECT 1 FROM kaizen_cycles lc
                                 WHERE lc.id = kaizen_opportunities.last_cycle_id
                                   AND lc.status = 'failed'
                            ) THEN 1
                            ELSE 2
                          END ASC,
                          roi_score DESC, attempt_count ASC, created_at ASC
                 LIMIT 32
                """,
                params,
            ).fetchall()
            if not candidates:
                return None, "no_eligible_opportunity"

            if has_running_sibling:
                if running_has_wildcard:
                    return None, "target_paths_overlap_running"
                chosen = None
                for cand in candidates:
                    cpaths = _norm_rel_paths(_safe_json_loads(cand["target_paths_json"], []))
                    if not cpaths:
                        continue  # Never run wildcard opportunity concurrently with another sibling
                    if not _paths_conflict(cpaths, running_paths):
                        chosen = cand
                        break
                if chosen is None:
                    return None, "target_paths_overlap_running"
            else:
                chosen = candidates[0]

            cur = conn.execute(
                """
                UPDATE kaizen_opportunities
                   SET status = 'running',
                       cooldown_until = NULL,
                       last_cycle_id = ?,
                       attempt_count = attempt_count + 1,
                       updated_at = ?
                 WHERE id = ? AND status = 'open'
                """,
                (cycle_id, now, chosen["id"]),
            )
            if cur.rowcount != 1:
                return None, "no_eligible_opportunity"
            updated = conn.execute("SELECT * FROM kaizen_opportunities WHERE id = ?", (chosen["id"],)).fetchone()
            return (self._hydrate_opportunity(dict(updated)), "") if updated else (None, "no_eligible_opportunity")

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
        now_m = time.monotonic()
        with self._lock:
            entry = self._critic_gateway_cooldown.get(gw)
            if entry:
                if float(entry.get("cooldown_until_mono") or 0.0) <= now_m:
                    self._critic_gateway_cooldown.pop(gw, None)
                else:
                    return dict(entry)
        if use_live_quota_probe and gw == "codex_local":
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
                exact_rem = float(cq["primary_resets_at"]) - time.time() + 15.0
                if 30.0 <= exact_rem <= 6 * 3600.0:
                    cd_sec = exact_rem
                    until_iso = str(cq.get("primary_resets_at_iso") or until_iso)
        entry = {
            "gateway": gw,
            "reason": str(reason or "quota/credit exhausted")[:240],
            "detected_at": utc_now_iso(),
            "cooldown_until_mono": time.monotonic() + cd_sec,
            "cooldown_until_iso": until_iso,
            "fallback_gateway": str(fallback_gw or "").strip(),
            "fallback_model": str(fallback_model or "").strip(),
        }
        with self._lock:
            self._critic_gateway_cooldown[gw] = entry
        return dict(entry)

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
        ext_priority = (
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
        for aid in list(ext_priority) + [g for g in verified_ids if g not in ext_priority and g != "agy_local"]:
            if aid not in verified_ids or aid == primary_gw or aid == "agy_local":
                continue
            if self._is_critic_gateway_cooled_down(aid) is not None:
                continue
            mdl = choose_diverse_model_for_role(aid, "ux_parity_critic", "verification")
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
    ) -> dict[str, Any]:
        """Run a READ-ONLY critic with automatic credit/quota exhaustion failover.

        - Uses primary (`codex_local/gpt-6.3-astra`) whenever healthy & not in credit cooldown.
        - ONLY fails over on explicit quota / out-of-credits / billing / rate-limit errors.
        - Non-quota errors (e.g. timeouts, crashes, malformed JSON) fail closed immediately!
        """
        primary_gw = str(critic_agent.get("model_gateway") or MAJOR_CRITIC_DEFAULT_GATEWAY).strip()
        primary_model = str(critic_agent.get("model_name") or MAJOR_CRITIC_DEFAULT_MODEL).strip()
        use_live_probe = invoker in (self._invoke_pre_execution_astra_critic, self._invoke_external_critic_cli)
        fallbacks = self._resolve_fallback_critic_targets(
            primary_gw,
            primary_model=primary_model,
            builder_gw=builder_gw,
            builder_model=builder_model,
        )
        cooled = self._is_critic_gateway_cooled_down(primary_gw, use_live_quota_probe=use_live_probe)
        attempts: list[tuple[str, str, bool]] = []
        active_fb_reason = ""
        if cooled is not None and fallbacks:
            active_fb_reason = str(cooled.get("reason") or "primary critic gateway quota/credit cooldown")[:240]
            for gw, mdl in fallbacks[:3]:
                attempts.append((gw, mdl, True))
        else:
            attempts.append((primary_gw, primary_model, False))
            for gw, mdl in fallbacks[:3]:
                attempts.append((gw, mdl, True))

        total_tokens = 0
        last_res: dict[str, Any] = {
            "ok": False,
            "parsed": {},
            "tokens_used": 0,
            "gateway": primary_gw,
            "model": primary_model,
            "error": "No critic gateway available",
        }
        for idx, (cand_gw, cand_model, is_fb) in enumerate(attempts):
            cand_agent = dict(critic_agent)
            cand_agent["model_gateway"] = cand_gw
            cand_agent["model_name"] = cand_model
            call_kw = dict(invoke_kwargs)
            call_kw["critic_agent"] = cand_agent
            try:
                res = invoker(**call_kw)
            except TypeError:
                call_kw.pop("revision_round", None)
                call_kw.pop("debate_history", None)
                res = invoker(**call_kw)
            if not isinstance(res, dict):
                res = {"ok": False, "parsed": {}, "tokens_used": 0, "error": "Invalid critic invoker return"}
            total_tokens += max(0, int(res.get("tokens_used") or 0))
            last_res = dict(res)
            last_res["tokens_used"] = total_tokens
            if not last_res.get("gateway"):
                last_res["gateway"] = cand_gw
            if not last_res.get("model"):
                last_res["model"] = cand_model

            if res.get("concurrency_deferred"):
                return last_res

            if res.get("ok") and isinstance(res.get("parsed"), dict) and res.get("parsed"):
                if is_fb:
                    last_res["failover_from"] = f"{primary_gw}/{primary_model}"
                    last_res["failover_reason"] = active_fb_reason or "quota/credit exhausted"
                return last_res

            err_msg = str(res.get("error") or "").strip()
            raw_msg = str(res.get("raw") or "").strip()
            if _is_critic_quota_or_credit_error(err_msg, raw_msg):
                next_gw, next_mdl = (
                    (attempts[idx + 1][0], attempts[idx + 1][1]) if (idx + 1) < len(attempts) else ("", "")
                )
                self._record_critic_gateway_cooldown(
                    cand_gw,
                    err_msg or raw_msg,
                    fallback_gw=next_gw,
                    fallback_model=next_mdl,
                    use_live_quota_probe=use_live_probe,
                )
                if not active_fb_reason:
                    active_fb_reason = (err_msg or raw_msg)[:240]
                continue

            # Non-quota error (timeout, crash, malformed JSON) -> STRICT FAIL-CLOSED!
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
        compiled = self.compiler.compile_context(
            project_dir=worktree_path,
            project_slug=opportunity["project_slug"],
            execution_profile="review",
            token_budget=4000,
            pinned_files=opportunity.get("target_paths") or None,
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
            f"Context Pack:\n{compiled.get('rendered_prompt', '')[:7000]}\n\n"
            "Analyze & critically challenge this major optimization BEFORE the builder writes any code.\n"
            "Check for regression risks, hidden API/UI coupling, over-engineering, or false gains.\n"
            "If the underlying problem is real (even if the initial scope is too broad), prefer decision='refine_scope' with concrete guardrails and an ordered surgical plan.\n"
            "Only set decision='reject' if the premise itself is a false positive, unsafe, or zero ROI — and when rejecting, optionally propose better concrete replacement_proposals.\n\n"
            "Return ONLY a single JSON object:\n"
            '{"decision": "proceed"|"refine_scope"|"reject", "risk_level": "low"|"medium"|"high", '
            '"analysis": "concise architectural trade-off analysis", '
            '"counterarguments": ["specific risk or counter-argument"], '
            '"guardrails": ["mandatory constraint builder must obey"], '
            '"recommended_plan": ["safe surgical step 1", "step 2"], '
            '"narrowed_target_paths": ["src/..."], '
            '"replacement_proposals": [{"axis": "space"|"time"|"energy", "title": "better concrete win", "target_paths": ["src/..."], "expected_gain_pct": 15}]}'
        )
        try:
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
            toks = _extract_usage_total_tokens(res)
            reply = str(res.get("reply") or res.get("output") or "").strip()
            parsed = _extract_json_block(reply)
            ok = bool(res.get("ok")) and bool(parsed)
            err_detail = str(res.get("error") or res.get("stderr") or "").strip()
            return {
                "ok": ok,
                "parsed": parsed,
                "tokens_used": toks,
                "gateway": gw_id,
                "model": model_name,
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

        narrowed_paths = [
            str(p).strip()
            for p in ((pre_critique or {}).get("narrowed_target_paths") or [])
            if str(p).strip()
        ]
        eff_targets = narrowed_paths or (opportunity.get("target_paths") or None)

        # Compile strictly budgeted context via ContextCompiler (Trục 3: Energy efficiency!)
        compiled = self.compiler.compile_context(
            project_dir=worktree_path,
            project_slug=opportunity["project_slug"],
            execution_profile="fix",
            token_budget=5500,
            pinned_files=eff_targets,
        )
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
        if isinstance(revision_feedback, dict) and revision_feedback:
            fb_kind = str(revision_feedback.get("kind") or "council_critique")
            fb_round = int(revision_feedback.get("round") or max(1, revision_round - 1))
            if fb_kind == "verification_failed":
                fb_reasons = revision_feedback.get("reasons") or []
                fb_tail = str(revision_feedback.get("test_tail") or "").strip()[:2200]
                revision_section = (
                    f"\n=== MANDATORY REVISION ROUND #{revision_round} (FIX VERIFICATION FAILURE FROM ROUND #{fb_round}) ===\n"
                    "Your previous edits are STILL in this worktree. DO NOT revert good work; inspect the exact failure below and fix ONLY what broke:\n"
                    f"- Failure reasons: {json.dumps(fb_reasons, ensure_ascii=False)}\n"
                    + (f"- Test/Verification Output Tail:\n{fb_tail}\n" if fb_tail else "")
                    + "Run the relevant test command to verify 0 failures before finishing.\n"
                )
            else:
                critics = revision_feedback.get("critics") or []
                req_fixes = revision_feedback.get("required_fixes") or []
                critic_lines = "\n".join(
                    f"  * {c.get('model') or c.get('role_key')} ({c.get('vote')}): {str(c.get('rationale') or '')[:900]}"
                    for c in critics[:4]
                )
                revision_section = (
                    f"\n=== MANDATORY ADVERSARIAL REVISION ROUND #{revision_round} (RESPOND TO CRITIC FROM ROUND #{fb_round}) ===\n"
                    "Your previous edits are STILL in this worktree. The adversarial reviewer examined your diff and requested concrete fixes before approval:\n"
                    f"{critic_lines}\n"
                    + (f"- Required Fixes Checklist: {json.dumps(req_fixes[:10], ensure_ascii=False)}\n" if req_fixes else "")
                    + "Keep what the reviewer approved, fix EVERY specific issue/line cited above, and verify tests pass (0 failures) without touching immutable test files.\n"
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
            f"{critique_section}"
            f"{revision_section}\n"
            "STRICT INVARIANTS (HARD REJECT IF VIOLATED):\n"
            "1. NEVER modify, delete, rename, or weaken any test file, verification file, or package.json test/typecheck/lint script.\n"
            "2. Keep 100% of external functionality, API contracts, and UI/UX behavior intact.\n"
            "3. Make the smallest, cleanest surgical edit that measurably improves the target axis.\n"
            f"{sibling_lane_rule}\n"
            f"Context Pack:\n{compiled.get('rendered_prompt', '')[:9000]}"
        )

        # Invoke via cli_adapters.execute_prompt (shared Model Gateway engine)
        try:
            import cli_adapters  # noqa: E402

            exec_payload: dict[str, Any] = {
                "adapter_id": gw_id,
                "model": str(specialist.get("model_name") or ""),
                "prompt": prompt,
                "cwd": str(worktree_path),
                "readonly": False,
                "execution_mode": "turbo",
                "timeout_seconds": 360,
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
            toks = _extract_usage_total_tokens(res) or max(1000, len(prompt) // 4)
            return {
                "ok": bool(res.get("ok")),
                "tokens_used": toks,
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
    ) -> dict[str, Any]:
        """Invoke a plugged-in external CLI (`codex_local` / `gpt-6.3-astra`, `claude_local`, `deepseek_api`, ...) strictly READ-ONLY."""
        gw_id = str(critic_agent.get("model_gateway") or "").strip()
        model_name = str(critic_agent.get("model_name") or "").strip()
        compact_diff = str(diff_manifest.get("unified_diff") or "")[:5500]
        pre_block = ""
        if isinstance(pre_critique, dict) and pre_critique:
            pre_block = (
                f"Pre-Execution Guardrails ({pre_critique.get('model') or model_name}): "
                f"{json.dumps(pre_critique.get('guardrails') or [], ensure_ascii=False)[:900]}\n"
            )
        impact_block = ""
        if isinstance(decision_impact, dict) and decision_impact.get("is_major"):
            impact_block = (
                f"Decision Tier: MAJOR OPTIMIZATION ({', '.join(decision_impact.get('reasons') or [])})\n"
            )
        prior_debate_block = ""
        if revision_round > 1 and debate_history:
            prior_reviews = [
                h for h in debate_history
                if h.get("phase") == "council_review" and int(h.get("round") or 0) < revision_round
            ]
            if prior_reviews:
                last_rev = prior_reviews[-1]
                prior_notes = [
                    f"{v.get('model_name') or v.get('role_key')} ({v.get('vote')}): {str(v.get('rationale') or '')[:500]}"
                    for v in (last_rev.get("votes") or [])
                    if v.get("external_cli_reviewed") or v.get("vote") != "approve"
                ]
                prior_debate_block = (
                    f"ADVERSARIAL REVISION ROUND #{revision_round} RE-VERIFICATION:\n"
                    f"Prior Round #{last_rev.get('round')} Critique:\n"
                    + "\n".join(f"  - {n}" for n in prior_notes[:4])
                    + "\nVerify whether the Builder's updated diff resolves EVERY prior finding cleanly without introducing new regressions.\n"
                    "If all blocking issues are now fixed (note: immutable test files CANNOT be edited by Kaizen policy), vote 'approve'.\n"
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
        meta_kaizen_hint = (
            "META-KAIZEN DIRECTIVE: In `next_optimization_suggestions`, ALSO inspect whether the Kaizen improvement process itself "
            "(prompts, context pack, verification harness, Pareto rules, debate loop, retention/worktree lifecycle, quota failover, or token efficiency) "
            "caused unnecessary rounds or friction; if so, include a concrete Meta-Kaizen suggestion upgrading the improvement engine itself "
            "(targeting `dashboard/control_plane/autonomous_director.py`, `factory_self_optimizer.py`, `kaizen_benchmark.py`, `kaizen_pareto.py`, `retention.py`, or `worktree_manager.py`).\n"
            if opportunity.get("project_slug") == "factory"
            else ""
        )
        prompt = (
            "STRICT READ-ONLY ADVERSARIAL CODE REVIEW (DO NOT edit any files).\n"
            f"Role: {critic_agent['display_name']} ({critic_agent['role_key']})\n"
            f"Model: {model_name or gw_id}\n"
            f"Charter: {critic_agent['system_charter']}\n"
            f"Project: {opportunity['project_slug']} · Axis: {opportunity['axis'].upper()} · Review Round: #{revision_round}\n"
            f"{impact_block}"
            f"Goal: {opportunity['title']}\n"
            f"{pre_block}"
            f"{prior_debate_block}"
            f"{pareto_note}"
            f"Files changed ({diff_manifest.get('files_changed_count', 0)}): "
            f"{json.dumps([f.get('path') for f in (diff_manifest.get('changed_files') or [])[:12]])}\n"
            "NOTE: Kaizen Immutable Harness Policy FORBIDS the Builder from modifying existing test files; do NOT reject solely for not editing locked test files if production logic is sound and existing tests pass.\n"
            f"{meta_kaizen_hint}\n"
            f"Compact Unified Diff:\n{compact_diff}\n\n"
            "Use vote='revise' (with concrete 'required_fixes') if the direction is right but specific lines/edge-cases need fixing so the Builder can revise in-place.\n"
            "Return ONLY a single JSON object:\n"
            '{"vote": "approve"|"revise"|"reject", "confidence": 0.9, "rationale": "detailed technical reason", '
            '"required_fixes": ["file.py:line concrete fix required if vote is revise/reject"], '
            '"next_optimization_suggestions": [{"axis": "space"|"time"|"energy", "title": "concrete next win (or [Meta-Kaizen] process upgrade)", '
            '"target_paths": ["src/..."], "expected_gain_pct": 10}]}'
        )
        try:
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
            toks = _extract_usage_total_tokens(res)
            reply = str(res.get("reply") or res.get("output") or "").strip()
            parsed = _extract_json_block(reply)
            ok = bool(res.get("ok")) and bool(parsed)
            err_detail = str(res.get("error") or res.get("stderr") or "").strip()
            return {
                "ok": ok,
                "parsed": parsed,
                "tokens_used": toks,
                "model": model_name,
                "gateway": gw_id,
                "raw": reply[:400],
                "error": "" if ok else (err_detail or "no valid JSON")[:240],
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

    def _ingest_critic_suggestions(
        self,
        *,
        project_slug: str,
        source_gateway: str,
        suggestions: list[dict[str, Any]],
        axes_weights: dict[str, float] | None = None,
    ) -> int:
        """Feed actionable optimization critiques from external CLIs (Claude/DeepSeek/etc.) back into the opportunity queue."""
        playbook_by_axis = {
            "space": "subtractive-code-surgeon",
            "time": "turbo-speed-optimizer",
            "energy": "energy-architecture-hardener",
        }
        w = {"space": 1.0, "time": 1.0, "energy": 1.0, **(axes_weights or {})}
        to_upsert: list[dict[str, Any]] = []
        for s in (suggestions or [])[:3]:
            if not isinstance(s, dict):
                continue
            ax = str(s.get("axis") or "").strip().lower()
            title = str(s.get("title") or "").strip()[:160]
            if ax not in playbook_by_axis or len(title) < 8:
                continue
            tpaths = [str(p).strip() for p in (s.get("target_paths") or []) if str(p).strip()][:8]
            gain = max(3.0, min(40.0, float(s.get("expected_gain_pct") or 10.0)))
            est_tok = 14000
            roi = round((gain * max(0.1, float(w.get(ax, 1.0)))) / (est_tok / 1000.0), 3)
            to_upsert.append({
                "project_slug": project_slug,
                "axis": ax,
                "playbook_key": playbook_by_axis[ax],
                "category": "critic_suggestion",
                "title": f"[{source_gateway} critique] {title}",
                "description": str(s.get("rationale") or s.get("description") or f"Suggested by independent critic {source_gateway}")[:300],
                "target_paths": tpaths,
                "evidence": {"source_critic_gateway": source_gateway, "raw_suggestion": s},
                "expected_gain_pct": gain,
                "estimated_tokens": est_tok,
                "roi_score": roi,
                "fingerprint": _fingerprint(project_slug, ax, "critic_suggestion", title.lower()),
            })
        if not to_upsert:
            return 0
        self._upsert_opportunities(project_slug, to_upsert)
        return len(to_upsert)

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
    ) -> dict[str, Any]:
        """Hybrid 0-Token Evidence + External-CLI Adversarial Critique Council (>80% quorum).

        Token-saving & major-decision governance rules:
          - External CLIs (`codex_local`/`gpt-6.3-astra`, `claude_local`, `deepseek_api`, ...) are ONLY called
            AFTER 0-token Immutable Harness + 3D Pareto Ratchet pass, with a tiny compressed diff pack.
          - For MAJOR optimization decisions, the dedicated `astra_adversarial_analyst` (`gpt-6.3-astra`) is
            consulted FIRST with weight 2.0 (veto power) and fails closed if unavailable/failing.
          - Each distinct external gateway is called at most once per council (no duplicate Codex calls).
          - Any optimization suggestions returned by external critics are automatically queued
            back into `kaizen_opportunities` for `agy_local` to execute in future cycles!
        """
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
        ingested_suggestions = 0
        external_critics_consulted: list[str] = []
        attempted_external_gateways: set[str] = set()
        models_consulted: list[str] = []
        concurrency_deferred_reason = ""

        for v in voters:
            rk = v["role_key"]
            v_gw = str(v.get("model_gateway") or "")
            v_model = str(v.get("model_name") or "")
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

            # Call real plugged-in external CLI critic (GPT-6.3-Astra / Claude / DeepSeek) strictly READ-ONLY!
            can_invoke_ext = (
                is_external_critic
                and v_gw not in attempted_external_gateways
                and (is_mandatory_major or len(external_critics_consulted) < 2)
            )
            if can_invoke_ext:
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
                }
                c_res = self._invoke_critic_with_quota_failover(
                    invoker=invoker,
                    critic_agent=v,
                    invoke_kwargs=invoke_kwargs,
                    builder_gw=builder_gw,
                    builder_model=builder_model,
                )
                critic_tokens_used += max(0, int(c_res.get("tokens_used") or 0))
                if c_res.get("ok") and isinstance(c_res.get("parsed"), dict):
                    parsed = c_res["parsed"]
                    raw_vote = str(parsed.get("vote") or "approve").strip().lower()
                    if raw_vote not in ("approve", "revise", "reject", "abstain"):
                        raw_vote = "approve"
                    actual_gw = str(c_res.get("gateway") or v_gw)
                    actual_model = str(c_res.get("model") or v_model)
                    failover_from = str(c_res.get("failover_from") or "")
                    failover_reason = str(c_res.get("failover_reason") or "")
                    external_critics_consulted.append(actual_gw)
                    if actual_model:
                        models_consulted.append(actual_model)
                    sugg = parsed.get("next_optimization_suggestions")
                    if isinstance(sugg, list) and sugg:
                        ingested_suggestions += self._ingest_critic_suggestions(
                            project_slug=opportunity["project_slug"],
                            source_gateway=f"{actual_gw}/{actual_model}" if actual_model else actual_gw,
                            suggestions=sugg,
                            axes_weights=(profile or {}).get("axes_weights"),
                        )
                    req_fixes = [
                        str(x).strip()[:280]
                        for x in (parsed.get("required_fixes") or [])
                        if str(x).strip()
                    ][:10]
                    votes.append({
                        "role_key": rk,
                        "display_name": v["display_name"],
                        "model_gateway": actual_gw,
                        "model_name": actual_model,
                        "weight": float(v.get("voting_weight") or 1.0),
                        "voting_weight": float(v.get("voting_weight") or 1.0),
                        "vote": raw_vote,
                        "confidence": float(parsed.get("confidence") or 0.9),
                        "rationale": str(parsed.get("rationale") or f"Reviewed by external CLI {actual_gw}")[:1800],
                        "required_fixes": req_fixes,
                        "external_cli_reviewed": True,
                        **({"failover_from": failover_from, "failover_reason": failover_reason} if failover_from else {}),
                    })
                    continue

                if is_mandatory_major:
                    if c_res.get("concurrency_deferred") and not concurrency_deferred_reason:
                        concurrency_deferred_reason = str(c_res.get("error") or "concurrency_limit")[:240]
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
                    })
                    continue

            # Deterministic 0-token fallback / invariant voter
            if rk == "invariant_qa_auditor":
                approve = imm_ok and pareto_verdict.get("verdict") != "invariant_failed"
                rationale = "Immutable harness & test invariants verified intact." if approve else "Invariant/harness failure detected."
            elif rk == "pareto_critic":
                approve = pareto_ok
                rationale = (
                    f"Pareto gain +{pareto_verdict.get('target_gain_pct', 0):.2f}% passes threshold with zero cross-axis breach."
                    if approve
                    else "; ".join(pareto_verdict.get("reasons") or ["Pareto ratchet rejected"])
                )
            else:
                approve = imm_ok and pareto_ok and files_cnt > 0 and lines_cnt <= 2500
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
            "astra_reviewed": astra_reviewed,
            "critic_failover_used": critic_failover_used,
            "decision_impact": decision_impact or {},
            "pre_critique": pre_critique or {},
            "critic_tokens_used": critic_tokens_used,
            "ingested_suggestions": ingested_suggestions,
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
        kb_dir = self.sf_root / "knowledge-base" / "lessons-learned"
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
                return log_path.relative_to(self.sf_root).as_posix()
        except OSError:
            return ""

    # ── Core Zero-Human Optimization Cycle ────────────────────────────────────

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
    ) -> dict[str, Any]:
        """Run one complete, bounded, fail-safe 3D Kaizen cycle with Instant Janitor cleanup."""
        t0 = time.monotonic()
        director = self._ensure_director_row()
        if not bypass_kill_switch and not director["enabled"]:
            return {
                "ok": True,
                "deferred": True,
                "reason": f"director_paused: {director.get('paused_reason') or 'disabled'}",
            }
        daily_tok_cap = int(director["daily_token_cap"] or 0)
        if daily_tok_cap > 0 and int(director["tokens_used_today"]) >= daily_tok_cap:
            return {
                "ok": True,
                "deferred": True,
                "reason": f"daily_token_cap_reached ({director['tokens_used_today']}/{daily_tok_cap})",
            }
        daily_cyc_cap = int(director["max_cycles_per_day"] or 0)
        if daily_cyc_cap > 0 and int(director["cycles_today"]) >= daily_cyc_cap:
            return {
                "ok": True,
                "deferred": True,
                "reason": f"daily_cycle_cap_reached ({director['cycles_today']}/{daily_cyc_cap})",
            }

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
        if owned_lease and lease_keys:
            lease_hb = ExecutionLeaseHeartbeat(
                self.db,
                keys=lease_keys,
                holder_id=active_holder,
                ttl_seconds=lease_ttl_seconds,
            ).start()

        cycle_id = new_id("kcyc")
        with self._lock:
            if len(self._active_cycle_slots) >= max_parallel:
                if lease_hb is not None:
                    lease_hb.stop()
                if owned_lease and lease_keys:
                    try:
                        self.db.release_execution_leases(lease_keys, active_holder)
                    except Exception:
                        pass
                return {"ok": True, "deferred": True, "reason": "parallel_slots_full"}
            self._active_cycle_slots[cycle_id] = project_slug

        wt_info: dict[str, Any] | None = None
        opp: dict[str, Any] | None = None
        live_registered = False
        temp_node_modules_link: Path | None = None

        try:
            pdir = self._resolve_project_dir(project_slug)
            git_root = _ensure_project_git_repo(pdir, project_slug)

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

            opp, claim_reason = self._claim_next_opportunity(
                project_slug,
                cycle_id=cycle_id,
                opportunity_id=opportunity_id,
                axis=axis,
            )
            if opp is None:
                return {"ok": True, "deferred": True, "reason": claim_reason or "no_eligible_opportunity"}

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
                    base_ref="HEAD",
                    bootstrap_pnpm=False,
                )
            wt_path = Path(wt_info["worktree_path"])
            base_sha = wt_info["base_git_commit"]
            wt_branch = wt_info["worktree_branch"]

            # If live repo has uncommitted/untracked changes (e.g. active Factory dev), snapshot them as an
            # ephemeral base commit INSIDE the isolated worktree so agents & tests see real live files!
            if _live_repo_dirty_paths(git_root):
                overlay_sha, overlay_ok = _sync_live_overlay_to_worktree(
                    git_root,
                    wt_path,
                    project_slug=project_slug,
                )
                if overlay_ok and overlay_sha:
                    base_sha = overlay_sha

            now = utc_now_iso()
            with self.db.transaction() as conn:
                conn.execute(
                    """
                    INSERT INTO kaizen_cycles (
                        id, project_slug, opportunity_id, axis, playbook_key, merge_policy,
                        status, base_sha, worktree_path, spawned_agents_json, baseline_snapshot_id,
                        started_at, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, 'running', ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        cycle_id,
                        project_slug,
                        opp["id"],
                        opp["axis"],
                        opp["playbook_key"],
                        profile["merge_policy"],
                        base_sha,
                        str(wt_path),
                        json.dumps(spawned_agents, ensure_ascii=False),
                        frontier["id"],
                        now,
                        now,
                    ),
                )
            should_run_pre_astra = bool(
                decision_impact["is_major"]
                and astra_agent is not None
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
            pre_critique: dict[str, Any] = {}
            debate_transcript: list[dict[str, Any]] = []

            # 0) Pre-Execution Analysis & Adversarial Critique (GPT-6.3-Astra, auto-failover on credit/quota exhaustion)
            if should_run_pre_astra and astra_agent is not None:
                pre_invoker = pre_critic_invoke_fn or self._invoke_pre_execution_astra_critic
                pre_res = self._invoke_critic_with_quota_failover(
                    invoker=pre_invoker,
                    critic_agent=astra_agent,
                    invoke_kwargs={
                        "worktree_path": wt_path,
                        "opportunity": opp,
                        "decision_impact": decision_impact,
                        "profile": profile,
                        "cycle_id": cycle_id,
                        "cancel_event": cancel_ev,
                    },
                    builder_gw=str(specialist.get("model_gateway") or ""),
                    builder_model=str(specialist.get("model_name") or ""),
                )
                pre_toks = max(0, int(pre_res.get("tokens_used") or 0))
                tokens_used += pre_toks
                self._record_cycle_live_tokens(cycle_id, tokens_used, pre_critic_tokens=pre_toks)
                if cancel_ev.is_set():
                    return self._finalize_discard(
                        cycle_id, project_slug, opp, profile,
                        status="discarded", reason="Cancelled by operator", tokens_used=tokens_used, t0=t0,
                    )
                if pre_res.get("concurrency_deferred"):
                    return self._finalize_deferred(
                        cycle_id, project_slug, opp,
                        reason=str(pre_res.get("error") or "ResourceGovernor concurrency limit"),
                        tokens_used=tokens_used,
                        t0=t0,
                    )
                if not pre_res.get("ok") or not isinstance(pre_res.get("parsed"), dict):
                    return self._finalize_discard(
                        cycle_id, project_slug, opp, profile,
                        status="failed",
                        reason=(
                            f"Mandatory {pre_res.get('model') or astra_agent.get('model_name') or MAJOR_CRITIC_DEFAULT_MODEL} "
                            f"pre-execution analysis failed: {str(pre_res.get('error') or 'unavailable')[:220]}"
                        ),
                        tokens_used=tokens_used,
                        t0=t0,
                        council_verdict={
                            "approved": False,
                            "passed": False,
                            "decision_impact": decision_impact,
                            "pre_critique": pre_res,
                            "astra_pre_failed": True,
                        },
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
                pre_decision = str(pre_critique.get("decision") or "proceed").strip().lower()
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
                # Auto-ingest any concrete replacement proposals / suggestions Astra proposed
                repl_suggs = (
                    list(pre_critique.get("replacement_proposals") or [])
                    + list(pre_critique.get("next_optimization_suggestions") or [])
                )
                if repl_suggs:
                    try:
                        self._ingest_critic_suggestions(
                            project_slug=project_slug,
                            source_gateway=f"{pre_critique['gateway']}/{pre_critique['model']}",
                            suggestions=repl_suggs,
                            axes_weights=profile.get("axes_weights"),
                        )
                    except Exception:
                        pass
                if pre_decision == "reject":
                    rej_analysis = str(pre_critique.get("analysis") or "Rejected by pre-execution architectural critique")[:520]
                    res_rej = self._finalize_discard(
                        cycle_id, project_slug, opp, profile,
                        status="discarded",
                        reason=f"[{pre_critique['model']} phản biện từ chối trước khi sửa code]: {rej_analysis}",
                        tokens_used=tokens_used,
                        t0=t0,
                        council_verdict={
                            "approved": False,
                            "passed": False,
                            "decision_impact": decision_impact,
                            "pre_critique": pre_critique,
                            "debate_transcript": debate_transcript,
                            "rounds_completed": 0,
                            "astra_pre_rejected": True,
                        },
                    )
                    # Permanently supersede false-positive generic static proposals on `factory` so they never zombie-loop
                    if project_slug == "factory" and str(opp.get("category") or "") in _NOISY_STATIC_CATEGORIES_FOR_FACTORY:
                        self._set_opportunity_state(opp["id"], status="superseded", cycle_id=cycle_id)
                    return res_rej
                pre_narrowed = _norm_rel_paths(pre_critique.get("narrowed_target_paths") or [])
                if pre_narrowed:
                    self._update_live_cycle(
                        cycle_id,
                        owned_paths=_norm_rel_paths(list(opp.get("target_paths") or []) + pre_narrowed),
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

            revision_feedback: dict[str, Any] | None = None
            prev_verify_failure_sig: tuple[Any, ...] | None = None
            round_num = 0
            imm_guard: dict[str, Any] = {}
            cand_report: dict[str, Any] = {}
            cand_metrics: dict[str, Any] = {}
            cand_snap: dict[str, Any] = {}
            pareto_verdict: dict[str, Any] = {}
            council_verdict: dict[str, Any] = {}
            total_exec_toks = 0
            total_post_toks = 0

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

                exec_toks = max(0, int(exec_res.get("tokens_used") or 0))
                total_exec_toks += exec_toks
                tokens_used += exec_toks
                self._record_cycle_live_tokens(cycle_id, tokens_used, exec_tokens=total_exec_toks)
                debate_transcript.append({
                    "round": round_num,
                    "phase": "builder",
                    "speaker": specialist["display_name"],
                    "model": str(specialist.get("model_name") or specialist.get("model_gateway") or ""),
                    "ok": bool(exec_res.get("ok")),
                    "summary": str(exec_res.get("summary") or "")[:900],
                    "tokens_used": exec_toks,
                })
                if cancel_ev.is_set():
                    return self._finalize_discard(
                        cycle_id, project_slug, opp, profile,
                        status="discarded", reason="Cancelled by operator", tokens_used=tokens_used, t0=t0,
                        council_verdict={"debate_transcript": debate_transcript, "rounds_completed": round_num, "pre_critique": pre_critique},
                    )
                if exec_res.get("concurrency_deferred"):
                    return self._finalize_deferred(
                        cycle_id, project_slug, opp,
                        reason=str(exec_res.get("summary") or "ResourceGovernor concurrency limit"),
                        tokens_used=tokens_used,
                        t0=t0,
                    )
                if not exec_res.get("ok"):
                    return self._finalize_discard(
                        cycle_id, project_slug, opp, profile,
                        status="failed",
                        reason=str(exec_res.get("summary") or "Specialist execution failed"),
                        tokens_used=tokens_used,
                        t0=t0,
                        council_verdict={"debate_transcript": debate_transcript, "rounds_completed": round_num, "pre_critique": pre_critique},
                    )

                # 2) Immutable Verification Harness Guard (BEFORE any node_modules link or benchmark!)
                self._update_live_cycle(cycle_id, stage=f"[Vòng {round_num}] Kiểm tra Immutable Verification Harness Guard...", steps=2)
                imm_guard = validate_kaizen_immutable_harness(
                    wt_path,
                    base_commit=base_sha,
                    extra_immutable_globs=profile.get("immutable_test_globs"),
                )
                if not imm_guard["ok"]:
                    viol_paths = [
                        str(v.get("path") or "").strip()
                        for v in (imm_guard.get("violations") or [])
                        if isinstance(v, dict) and v.get("path")
                    ]
                    debate_transcript.append({
                        "round": round_num,
                        "phase": "verification_failed",
                        "speaker": "Immutable Verification Harness Guard",
                        "verdict": "immutable_harness_violation",
                        "reasons": [
                            f"Touched protected verification/test path(s): {', '.join(viol_paths[:6]) or 'immutable harness'}"
                        ],
                    })
                    if round_num < eff_max_rounds and viol_paths:
                        # Auto-revert violated immutable paths in the worktree and give Builder a clean in-cycle repair round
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
                        revision_feedback = {
                            "kind": "verification_failed",
                            "round": round_num,
                            "reasons": [
                                f"Immutable Verification Harness violation: NEVER modify/create {json.dumps(viol_paths[:6])}. "
                                "Those protected files were reverted — apply ONLY safe production code edits."
                            ],
                            "test_tail": "",
                        }
                        continue
                    viol_detail = f": {', '.join(viol_paths[:4])}" if viol_paths else ""
                    return self._finalize_discard(
                        cycle_id, project_slug, opp, profile,
                        status="discarded",
                        reason=f"Immutable verification harness violation (anti-Goodhart){viol_detail}",
                        tokens_used=tokens_used,
                        t0=t0,
                        immutable_guard=imm_guard,
                        council_verdict={"debate_transcript": debate_transcript, "rounds_completed": round_num, "pre_critique": pre_critique},
                    )
                if not imm_guard.get("touched_paths"):
                    return self._finalize_discard(
                        cycle_id, project_slug, opp, profile,
                        status="discarded",
                        reason="Specialist produced empty diff (0 modified files)",
                        tokens_used=tokens_used,
                        t0=t0,
                        immutable_guard=imm_guard,
                        council_verdict={"debate_transcript": debate_transcript, "rounds_completed": round_num, "pre_critique": pre_critique},
                    )

                # 2b) Cross-Worker File-Ownership Guard: NEVER export/merge edits that strayed onto a sibling worker's locked files
                sibling_locked_now = self._sibling_locked_paths(project_slug, exclude_cycle_id=cycle_id)
                lane_conflicts = _paths_conflict(imm_guard.get("touched_paths") or [], sibling_locked_now)
                if lane_conflicts:
                    return self._finalize_deferred(
                        cycle_id, project_slug, opp,
                        reason=f"Cross-worker file-ownership collision avoided on {', '.join(lane_conflicts[:5])}",
                        tokens_used=tokens_used,
                        t0=t0,
                        immutable_guard=imm_guard,
                    )

                # 3) Candidate 3D Benchmark inside worktree (attach read-only node_modules symlink only for check run)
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
                try:
                    if benchmark_fn is not None:
                        cand_report = benchmark_fn(wt_path, profile, frontier)
                    else:
                        cand_report = run_3d_benchmark(
                            wt_path,
                            project_slug=project_slug,
                            run_checks=True,
                            benchmark_url=str(profile.get("benchmark_url") or ""),
                            verify_command=str(profile.get("verify_command") or ""),
                            write_symbol_index=False,
                            db=self.db,
                            baseline_metrics=frontier,
                            axes_weights=profile.get("axes_weights"),
                        )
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

                # 4) 3D Pareto Frontier Ratchet (or Reliability/Workflow Upgrade Invariant Gate for Factory self-opt)
                opp_mode = "reliability_upgrade" if is_factory_self_opt_opportunity(opp) else "metric_3d"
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
                    frontier,
                    cand_metrics,
                    target_axis=opp["axis"],
                    tolerances=profile.get("tolerances"),
                    min_improvement_pct=float(profile.get("min_improvement_pct") or 3.0),
                    immutable_guard=imm_guard,
                    opportunity_mode=opp_mode,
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
                    can_repair_verify = (
                        round_num < eff_max_rounds
                        and not repeated_same_verify_failure
                        and (
                            int(cand_metrics.get("test_failed") or 0) > 0
                            or int(cand_metrics.get("type_errors") or 0) > 0
                            or int(cand_metrics.get("lint_errors") or 0) > 0
                            or pareto_verdict.get("verdict") in ("insufficient_gain", "below_min_gain", "cross_axis_regression")
                        )
                    )
                    if can_repair_verify:
                        revision_feedback = {
                            "kind": "verification_failed",
                            "round": round_num,
                            "reasons": list(pareto_verdict.get("reasons") or [pareto_verdict["verdict"]]),
                            "test_tail": test_tail,
                        }
                        continue
                    return self._finalize_discard(
                        cycle_id, project_slug, opp, profile,
                        status="discarded",
                        reason="; ".join(pareto_verdict.get("reasons") or [pareto_verdict["verdict"]]),
                        tokens_used=tokens_used,
                        t0=t0,
                        candidate_snapshot_id=cand_snap["id"],
                        immutable_guard=imm_guard,
                        pareto_verdict=pareto_verdict,
                        council_verdict={
                            "approved": False,
                            "passed": False,
                            "decision_impact": decision_impact,
                            "pre_critique": pre_critique,
                            "debate_transcript": debate_transcript,
                            "rounds_completed": round_num,
                        },
                    )

                # 5) Independent Cross-Gateway Consensus Council (>80% quorum — GPT-6.3-Astra + external CLIs review diff!)
                diff_manifest = compute_worktree_diff_manifest(wt_path, base_commit=base_sha)
                post_impact = classify_kaizen_decision_impact(opp, diff_manifest=diff_manifest)
                if (
                    post_impact["is_major"]
                    and not any(a.get("role_key") == "astra_adversarial_analyst" for a in spawned_agents)
                    and any(g.get("adapter_id") == MAJOR_CRITIC_DEFAULT_GATEWAY for g in verified_gws)
                ):
                    spawned_agents.insert(
                        2,
                        build_astra_major_critic_agent(
                            project_slug=project_slug,
                            axis=opp["axis"],
                            gateway_id=MAJOR_CRITIC_DEFAULT_GATEWAY,
                            model_name=MAJOR_CRITIC_DEFAULT_MODEL,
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
                    )
                post_toks = max(0, int(council_verdict.get("critic_tokens_used") or 0))
                total_post_toks += post_toks
                tokens_used += post_toks
                self._record_cycle_live_tokens(cycle_id, tokens_used, post_critic_tokens=total_post_toks)

                council_passed = bool(council_verdict.get("passed") or council_verdict.get("approved"))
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
                            **({"failover_from": vt.get("failover_from")} if vt.get("failover_from") else {}),
                        }
                        for vt in (council_verdict.get("votes") or [])
                    ],
                })
                council_verdict["debate_transcript"] = list(debate_transcript)
                council_verdict["rounds_completed"] = round_num

                if council_passed:
                    break

                if council_verdict.get("concurrency_deferred"):
                    return self._finalize_deferred(
                        cycle_id, project_slug, opp,
                        reason=str(council_verdict.get("concurrency_deferred_reason") or "ResourceGovernor concurrency limit during council review"),
                        tokens_used=tokens_used,
                        t0=t0,
                        candidate_snapshot_id=cand_snap["id"],
                        immutable_guard=imm_guard,
                        pareto_verdict=pareto_verdict,
                        council_verdict=council_verdict,
                    )

                votes_list = list(council_verdict.get("votes") or [])
                mandatory_failed = any(bool(vt.get("mandatory_critic_failed")) for vt in votes_list)
                ext_dissent = [
                    vt for vt in votes_list
                    if vt.get("external_cli_reviewed") and str(vt.get("vote") or "") in ("revise", "reject")
                ]
                has_explicit_revise = any(str(vt.get("vote") or "") == "revise" for vt in ext_dissent)
                # Allow in-place Builder ↔ Critic revision round when an external critic actually reviewed and asked to fix/revise
                eff_loop_cap = max(eff_max_rounds, 2 if (has_explicit_revise and max_revision_rounds is None) else eff_max_rounds)
                if not mandatory_failed and ext_dissent and round_num < eff_loop_cap:
                    req_fixes: list[str] = []
                    for vt in ext_dissent:
                        req_fixes.extend(vt.get("required_fixes") or [])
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
                        "required_fixes": req_fixes[:10],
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

                return self._finalize_discard(
                    cycle_id, project_slug, opp, profile,
                    status="discarded",
                    reason=(
                        f"Consensus council rejected after {round_num} round(s) ({council_pct:.1f}% <= 80.0%)"
                        if round_num > 1
                        else f"Consensus council rejected ({council_pct:.1f}% <= 80.0%)"
                    ),
                    tokens_used=tokens_used,
                    t0=t0,
                    candidate_snapshot_id=cand_snap["id"],
                    immutable_guard=imm_guard,
                    pareto_verdict=pareto_verdict,
                    council_verdict=council_verdict,
                )

            # 6) Shadow / Dry-Run Exit
            merge_policy = profile["merge_policy"]
            if dry_run or merge_policy == "shadow_report":
                return self._finalize_discard(
                    cycle_id, project_slug, opp, profile,
                    status="discarded",
                    reason="Shadow/dry-run mode: Pareto & Council passed; merge intentionally skipped",
                    tokens_used=tokens_used,
                    t0=t0,
                    candidate_snapshot_id=cand_snap["id"],
                    immutable_guard=imm_guard,
                    pareto_verdict=pareto_verdict,
                    council_verdict=council_verdict,
                )

            # Verify execution lease is still owned before committing/merging into main
            lease_still_valid = (
                lease_hb.is_valid()
                if lease_hb is not None
                else self._verify_director_lease_held(project_slug, active_holder, lease_keys=lease_keys)
            )
            if not lease_still_valid:
                return self._finalize_deferred(
                    cycle_id, project_slug, opp,
                    reason="Execution lease lost before merge; requeued for clean retry",
                    tokens_used=tokens_used,
                    t0=t0,
                    candidate_snapshot_id=cand_snap["id"],
                    immutable_guard=imm_guard,
                    pareto_verdict=pareto_verdict,
                    council_verdict=council_verdict,
                )

            # 7) Integrate verified worktree: Branch + Auto-Push GitHub (default) OR direct merge if configured
            self._update_live_cycle(
                cycle_id,
                stage=(
                    "Tạo nhánh tối ưu & đẩy lên GitHub (chờ duyệt Merge main)..."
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
                t0=t0,
                post_merge_verify_fn=post_merge_verify_fn,
                push_fn=push_fn,
            )
        finally:
            if temp_node_modules_link is not None and temp_node_modules_link.is_symlink():
                try:
                    temp_node_modules_link.unlink()
                except OSError:
                    pass
            # Instant Janitor: NEVER leak temporary worktrees on WD_BLACK (serialized on git metadata lock)
            if wt_info is not None:
                try:
                    keep_branch = False
                    with self.db.connection() as conn:
                        r = conn.execute("SELECT status, exported_branch FROM kaizen_cycles WHERE id = ?", (cycle_id,)).fetchone()
                        if r and r["status"] == "exported" and r["exported_branch"]:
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
                                   summary = CASE WHEN summary = '' THEN 'Cycle exited unexpectedly before finalization' ELSE summary END,
                                   finished_at = COALESCE(finished_at, ?)
                             WHERE id = ? AND status = 'running'
                            """,
                            (now_clean, cycle_id),
                        )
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
            # If a `factory` improvement auto-merged into main and all parallel Kaizen slots just drained, trigger safe auto-deploy!
            try:
                self._maybe_trigger_factory_auto_deploy()
            except Exception:
                pass

    def _finalize_deferred(
        self,
        cycle_id: str,
        project_slug: str,
        opp: dict[str, Any],
        *,
        reason: str,
        tokens_used: int,
        t0: float,
        candidate_snapshot_id: str = "",
        immutable_guard: dict[str, Any] | None = None,
        pareto_verdict: dict[str, Any] | None = None,
        council_verdict: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Cleanly defer a cycle hit by a transient RAM/slot cutoff without poisoning the opportunity into cooldown."""
        dur_ms = int((time.monotonic() - t0) * 1000.0)
        now = utc_now_iso()
        with self.db.transaction() as conn:
            conn.execute(
                """
                UPDATE kaizen_cycles
                   SET status = 'deferred', candidate_snapshot_id = ?, immutable_guard_json = ?,
                       pareto_verdict_json = ?, council_verdict_json = ?,
                       tokens_used = ?, duration_ms = ?, summary = ?, finished_at = ?
                 WHERE id = ?
                """,
                (
                    candidate_snapshot_id,
                    json.dumps(immutable_guard or {}, ensure_ascii=False),
                    json.dumps(pareto_verdict or {}, ensure_ascii=False),
                    json.dumps(council_verdict or {}, ensure_ascii=False),
                    tokens_used,
                    dur_ms,
                    f"Deferred (resource/concurrency): {reason}"[:600],
                    now,
                    cycle_id,
                ),
            )
            conn.execute(
                """
                UPDATE kaizen_opportunities
                   SET status = 'open',
                       cooldown_until = NULL,
                       attempt_count = MAX(0, attempt_count - 1),
                       updated_at = ?
                 WHERE id = ?
                """,
                (now, opp["id"]),
            )
            row = dict(conn.execute("SELECT * FROM kaizen_cycles WHERE id = ?", (cycle_id,)).fetchone())
        if tokens_used > 0:
            self._record_director_usage(tokens_delta=tokens_used, cycles_delta=0, discarded_delta=0)
        return {
            "ok": True,
            "deferred": True,
            "merged": False,
            "reason": f"concurrency_deferred: {reason[:220]}",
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
        candidate_snapshot_id: str = "",
        immutable_guard: dict[str, Any] | None = None,
        pareto_verdict: dict[str, Any] | None = None,
        council_verdict: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        dur_ms = int((time.monotonic() - t0) * 1000.0)
        now = utc_now_iso()
        with self.db.transaction() as conn:
            conn.execute(
                """
                UPDATE kaizen_cycles
                   SET status = ?, candidate_snapshot_id = ?, immutable_guard_json = ?,
                       pareto_verdict_json = ?, council_verdict_json = ?,
                       tokens_used = ?, duration_ms = ?, summary = ?, finished_at = ?
                 WHERE id = ?
                """,
                (
                    status,
                    candidate_snapshot_id,
                    json.dumps(immutable_guard or {}, ensure_ascii=False),
                    json.dumps(pareto_verdict or {}, ensure_ascii=False),
                    json.dumps(council_verdict or {}, ensure_ascii=False),
                    tokens_used,
                    dur_ms,
                    reason[:600],
                    now,
                    cycle_id,
                ),
            )
            row = dict(conn.execute("SELECT * FROM kaizen_cycles WHERE id = ?", (cycle_id,)).fetchone())
            opp_att_row = conn.execute("SELECT attempt_count FROM kaizen_opportunities WHERE id = ?", (opp["id"],)).fetchone()
            cur_attempts = int((opp_att_row["attempt_count"] if opp_att_row else opp.get("attempt_count")) or 0)
        # Clean Outcome Policy:
        #   - `failed` (lost connection, timeout, CLI error, git conflict) -> RETRYABLE up to max attempts!
        #   - `discarded` (Astra veto / Council rejected after debate / Pareto rejected / empty diff / cancelled)
        #     -> FINAL REJECTED (with explicit reason in cycle.summary), retired immediately (`superseded`) and NEVER re-queued!
        is_retryable_fail = str(status or "").strip().lower() == "failed"
        if is_retryable_fail and cur_attempts < _MAX_OPPORTUNITY_ATTEMPTS:
            cd_min = min(2, int(profile.get("cooldown_minutes") or 60)) if project_slug == "factory" else min(5, int(profile.get("cooldown_minutes") or 60))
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
        self._record_director_usage(tokens_delta=tokens_used, cycles_delta=1, discarded_delta=1)
        return {"ok": True, "merged": False, "cycle": self._hydrate_cycle(row)}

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
        post_merge_verify_fn: Callable[[Path, dict[str, Any]], dict[str, Any]] | None = None,
        push_fn: Callable[..., dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        # Remove stray Python bytecode dirs created during worktree test verification before committing
        for pyc_dir in list(wt_path.rglob("__pycache__")):
            if pyc_dir.is_dir():
                shutil.rmtree(pyc_dir, ignore_errors=True)
        # Commit clean worktree changes onto temporary worktree branch
        add_res = run_git(wt_path, ["add", "-A"])
        if add_res.returncode != 0:
            return self._finalize_discard(
                cycle_id, project_slug, opp, profile,
                status="failed", reason=f"git add failed: {add_res.stderr[:200]}",
                tokens_used=tokens_used, t0=t0,
                candidate_snapshot_id=cand_snap["id"],
                immutable_guard=imm_guard, pareto_verdict=pareto_verdict, council_verdict=council_verdict,
            )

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
        if c_res.returncode != 0 and "nothing to commit" not in (c_res.stdout + c_res.stderr).lower():
            return self._finalize_discard(
                cycle_id, project_slug, opp, profile,
                status="failed", reason=f"git commit failed: {c_res.stderr[:200]}",
                tokens_used=tokens_used, t0=t0,
                candidate_snapshot_id=cand_snap["id"],
                immutable_guard=imm_guard, pareto_verdict=pareto_verdict, council_verdict=council_verdict,
            )

        merge_policy = profile["merge_policy"]
        lock = _get_repo_merge_lock(git_root)
        with lock:
            dirty_paths = _live_repo_dirty_paths(git_root)
            if merge_policy == "auto_branch" or dirty_paths:
                # Staged local branch workflow: NEVER push individual `kaizen/*` branches or open
                # per-optimization GitHub PRs! Stage locally and wait for the synchronized rest-round
                # batch merge + deploy + GitHub push (auto `origin/kaizen` or 1-click `Merge tổng → main`).
                export_branch = f"kaizen/{opp['axis']}-{cycle_id.split('_')[-1][:8]}"
                run_git(git_root, ["branch", "-f", export_branch, wt_branch])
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
                    + (f" (repo đang có {len(dirty_paths)} file chưa commit)" if dirty_paths else "")
                )
                with self.db.transaction() as conn:
                    conn.execute(
                        """
                        UPDATE kaizen_cycles
                           SET status = 'exported', exported_branch = ?, pushed_remote = ?, pr_url = ?,
                               approval_status = 'awaiting_merge_approval',
                               candidate_snapshot_id = ?,
                               immutable_guard_json = ?, pareto_verdict_json = ?, council_verdict_json = ?,
                               tokens_used = ?, duration_ms = ?, summary = ?, finished_at = ?
                         WHERE id = ?
                        """,
                        (
                            export_branch,
                            pushed_remote,
                            pr_url,
                            cand_snap["id"],
                            json.dumps(imm_guard, ensure_ascii=False),
                            json.dumps(pareto_verdict, ensure_ascii=False),
                            json.dumps(council_verdict, ensure_ascii=False),
                            tokens_used,
                            dur_ms,
                            reason[:600],
                            utc_now_iso(),
                            cycle_id,
                        ),
                    )
                    row = dict(conn.execute("SELECT * FROM kaizen_cycles WHERE id = ?", (cycle_id,)).fetchone())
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

            # Full Zero-Human Auto-Merge straight into current live branch (main)
            pre_head_res = run_git(git_root, ["rev-parse", "HEAD"])
            pre_head = pre_head_res.stdout.strip()
            parent_msg_res = run_git(git_root, ["log", "-1", "--format=%s", f"{wt_branch}^"])
            is_overlay_branch = (
                parent_msg_res.returncode == 0
                and parent_msg_res.stdout.strip().startswith(_OVERLAY_COMMIT_PREFIX)
            )
            if is_overlay_branch:
                m_res = run_git(
                    git_root,
                    [
                        "-c", "user.name=SoftwareFactory Kaizen",
                        "-c", "user.email=kaizen@softwarefactory.local",
                        "cherry-pick", wt_branch,
                    ],
                )
                if m_res.returncode != 0:
                    run_git(git_root, ["cherry-pick", "--abort"])
                    return self._finalize_discard(
                        cycle_id, project_slug, opp, profile,
                        status="failed", reason=f"Cherry-pick conflict on live branch: {(m_res.stderr or m_res.stdout)[:220]}",
                        tokens_used=tokens_used, t0=t0,
                        candidate_snapshot_id=cand_snap["id"],
                        immutable_guard=imm_guard, pareto_verdict=pareto_verdict, council_verdict=council_verdict,
                    )
            else:
                m_res = run_git(git_root, ["merge", "--ff-only", wt_branch])
                if m_res.returncode != 0:
                    m_res = run_git(
                        git_root,
                        [
                            "-c", "user.name=SoftwareFactory Kaizen",
                            "-c", "user.email=kaizen@softwarefactory.local",
                            "merge", "--no-ff", "-m", f"Merge {wt_branch} (Kaizen {opp['axis']})", wt_branch,
                        ],
                    )
                if m_res.returncode != 0:
                    run_git(git_root, ["merge", "--abort"])
                    return self._finalize_discard(
                        cycle_id, project_slug, opp, profile,
                        status="failed", reason=f"Merge conflict on live branch: {m_res.stderr[:220]}",
                        tokens_used=tokens_used, t0=t0,
                        candidate_snapshot_id=cand_snap["id"],
                        immutable_guard=imm_guard, pareto_verdict=pareto_verdict, council_verdict=council_verdict,
                    )

            # Post-Merge H1 Verification (+ pre-deploy Python/JS syntax verification for `factory`) on LIVE repository!
            if post_merge_verify_fn is not None:
                h1_res = post_merge_verify_fn(git_root, profile)
            else:
                h1_res = self._run_post_merge_h1_checks(git_root, project_slug, profile, imm_guard.get("touched_paths") or [])

            if not h1_res.get("ok"):
                # AUTOMATIC ROLLBACK (`git reset --hard <pre_head>`)
                run_git(git_root, ["reset", "--hard", pre_head])
                rb_reason = f"Post-merge H1 verification failed (rc={h1_res.get('returncode')}): {str(h1_res.get('output') or '')[-300:]}"
                dur_ms = int((time.monotonic() - t0) * 1000.0)
                with self.db.transaction() as conn:
                    conn.execute(
                        """
                        UPDATE kaizen_cycles
                           SET status = 'rolled_back', candidate_snapshot_id = ?,
                               immutable_guard_json = ?, pareto_verdict_json = ?,
                               council_verdict_json = ?, post_merge_h1_json = ?,
                               tokens_used = ?, duration_ms = ?, summary = ?,
                               rollback_reason = ?, finished_at = ?
                         WHERE id = ?
                        """,
                        (
                            cand_snap["id"],
                            json.dumps(imm_guard, ensure_ascii=False),
                            json.dumps(pareto_verdict, ensure_ascii=False),
                            json.dumps(council_verdict, ensure_ascii=False),
                            json.dumps(h1_res, ensure_ascii=False),
                            tokens_used,
                            dur_ms,
                            "Auto-rolled back after post-merge H1 failure",
                            rb_reason[:600],
                            utc_now_iso(),
                            cycle_id,
                        ),
                    )
                    row = dict(conn.execute("SELECT * FROM kaizen_cycles WHERE id = ?", (cycle_id,)).fetchone())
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

            merged_sha = run_git(git_root, ["rev-parse", "HEAD"]).stdout.strip()
            # NEVER push to GitHub after a single optimization mid-flight!
            # GitHub push (`origin/kaizen` auto, or `origin/main` on 1-click batch merge)
            # is strictly synchronized with the coordinated Deploy rest round (`DeployCoordinator`).
            main_pushed = False

        # Post-Merge H1 PASSED! Promote frontier snapshot, auto-distill knowledge & queue coordinated Deploy + `origin/kaizen` push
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
        deploy_queued = False
        if project_slug == "factory" and ("unittest" not in sys.modules or self._deploy_fn is not None or self._push_fn is not None):
            self._queue_factory_auto_deploy(
                merged_sha=merged_sha,
                cycle_id=cycle_id,
                title=opp["title"],
                sync_target="kaizen",
                merge_pending=True,
            )
            deploy_queued = True
        dur_ms = int((time.monotonic() - t0) * 1000.0)
        summary = (
            f"Merged {merged_sha[:10]} cục bộ — {opp['axis']} {pareto_verdict.get('target_gain_pct', 0):+.2f}%, "
            f"Council {council_pct:.1f}%, H1 PASS"
            + (f", chờ lượt nghỉ Deploy & Push origin/{KAIZEN_SYNC_BRANCH}" if deploy_queued else ", chờ lượt đồng bộ Push")
        )
        with self.db.transaction() as conn:
            conn.execute(
                """
                UPDATE kaizen_cycles
                   SET status = 'merged', merged_sha = ?, candidate_snapshot_id = ?,
                       immutable_guard_json = ?, pareto_verdict_json = ?,
                       council_verdict_json = ?, post_merge_h1_json = ?,
                       tokens_used = ?, duration_ms = ?, summary = ?,
                       distilled_note_path = ?, finished_at = ?
                 WHERE id = ?
                """,
                (
                    merged_sha,
                    promoted_snap["id"],
                    json.dumps(imm_guard, ensure_ascii=False),
                    json.dumps(pareto_verdict, ensure_ascii=False),
                    json.dumps(council_verdict, ensure_ascii=False),
                    json.dumps(h1_res, ensure_ascii=False),
                    tokens_used,
                    dur_ms,
                    summary,
                    distilled_rel,
                    utc_now_iso(),
                    cycle_id,
                ),
            )
            row = dict(conn.execute("SELECT * FROM kaizen_cycles WHERE id = ?", (cycle_id,)).fetchone())
        self._set_opportunity_state(opp["id"], status="merged", cycle_id=cycle_id)
        self._record_director_usage(tokens_delta=tokens_used, cycles_delta=1, merged_delta=1)
        return {
            "ok": True,
            "merged": True,
            "rolled_back": False,
            "main_pushed": main_pushed,
            "push_deferred_to_deploy": True,
            "auto_deploy_queued": deploy_queued,
            "cycle": self._hydrate_cycle(row),
        }

    def _run_post_merge_h1_checks(
        self,
        git_root: Path,
        project_slug: str,
        profile: dict[str, Any],
        touched_paths: list[str],
    ) -> dict[str, Any]:
        """Run pre-deploy Python/JS syntax checks (for `factory`) + configured `verify_command` on live `main`."""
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
            return _run_timed_cmd(vcmd, git_root, timeout=180, shell=True)
        return {"ok": True, "returncode": 0, "elapsed_ms": 0.0, "output": "No verify_command configured"}

    def _collect_active_deploy_parties(self) -> dict[str, int]:
        """Count active in-flight turns across EVERY SoftwareFactory party before coordinated deploy."""
        with self._lock:
            kaizen_cnt = len(self._active_cycle_slots) + self._pending_worker_spawns
        mission_cnt = 0
        if self.missions is not None:
            try:
                with self.missions._lock:
                    m_ids = set(self.missions._live_turns.keys()) | set(self.missions._active_workers.keys())
                mission_cnt = len(m_ids)
            except Exception:
                mission_cnt = 0
        chat_cnt = 0
        scout_cnt = 0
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
            try:
                scout_cnt = sum(
                    1
                    for r in self.db.list_execution_leases()
                    if str(r.get("lease_key") or "") == "singleton:daily_scout"
                )
            except Exception:
                scout_cnt = 0
        return {
            "kaizen_director": kaizen_cnt,
            "mission_engine": mission_cnt,
            "chat_jobs": chat_cnt,
            "github_scout": scout_cnt,
        }

    def get_git_sync_status(self, project_slug: str = "factory") -> dict[str, Any]:
        """Return lightweight 0-token local Git sync telemetry for `kaizen` & `main` branches."""
        pending = self.list_pending_merge_approvals(project_slug)
        base: dict[str, Any] = {
            "project_slug": project_slug,
            "has_git": False,
            "current_branch": "main",
            "head_sha": "",
            "has_origin": False,
            "kaizen_branch": KAIZEN_SYNC_BRANCH,
            "kaizen_remote_ref": f"origin/{KAIZEN_SYNC_BRANCH}",
            "kaizen_remote_exists": False,
            "kaizen_ahead_count": 0,
            "main_remote_exists": False,
            "main_ahead_count": 0,
            "dirty_paths": [],
            "dirty_count": 0,
            "pending_exported_count": len(pending),
            "needs_kaizen_sync": False,
            "needs_main_merge": len(pending) > 0,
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
                "needs_kaizen_sync": bool(has_origin and (not kaizen_remote_exists or kaizen_ahead > 0 or len(pending) > 0)),
                "needs_main_merge": bool(len(pending) > 0 or (has_origin and main_ahead > 0)),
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
        """Apply one staged local `kaizen/*` branch onto current HEAD (overlay-aware cherry-pick or merge)."""
        chk = run_git(git_root, ["rev-parse", "--verify", export_branch], timeout=10.0)
        if chk.returncode != 0:
            return {"ok": False, "already_merged": False, "error": f"Branch {export_branch} not found locally"}
        anc = run_git(git_root, ["merge-base", "--is-ancestor", export_branch, "HEAD"], timeout=10.0)
        if anc.returncode == 0:
            return {"ok": True, "already_merged": True, "error": ""}

        parent_msg_res = run_git(git_root, ["log", "-1", "--format=%s", f"{export_branch}^"])
        is_overlay_branch = (
            parent_msg_res.returncode == 0
            and parent_msg_res.stdout.strip().startswith(_OVERLAY_COMMIT_PREFIX)
        )
        if is_overlay_branch:
            m_res = run_git(
                git_root,
                [
                    "-c", "user.name=SoftwareFactory Kaizen",
                    "-c", "user.email=kaizen@softwarefactory.local",
                    "cherry-pick", export_branch,
                ],
            )
            if m_res.returncode != 0:
                run_git(git_root, ["cherry-pick", "--abort"])
                return {
                    "ok": False,
                    "already_merged": False,
                    "error": f"Cherry-pick conflict ({export_branch}): {(m_res.stderr or m_res.stdout)[:200]}",
                }
            return {"ok": True, "already_merged": False, "error": ""}

        m_res = run_git(git_root, ["merge", "--ff-only", export_branch])
        if m_res.returncode != 0:
            m_res = run_git(
                git_root,
                [
                    "-c", "user.name=SoftwareFactory Kaizen",
                    "-c", "user.email=kaizen@softwarefactory.local",
                    "merge", "--no-ff", "-m", f"Merge {export_branch} (batch sync by {approved_by})", export_branch,
                ],
            )
        if m_res.returncode != 0:
            run_git(git_root, ["merge", "--abort"])
            return {
                "ok": False,
                "already_merged": False,
                "error": f"Merge conflict ({export_branch}): {(m_res.stderr or m_res.stdout)[:200]}",
            }
        return {"ok": True, "already_merged": False, "error": ""}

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
                       SET status = 'merged', merged_sha = ?, approval_status = 'approved_merged',
                           approved_by = ?, approved_at = ?, post_merge_h1_json = ?,
                           distilled_note_path = ?, summary = ?
                     WHERE id = ?
                    """,
                    (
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

    def batch_merge_pending_cycles(
        self,
        project_slug: str = "factory",
        *,
        approved_by: str = "operator",
        post_merge_verify_fn: Callable[[Path, dict[str, Any]], dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Batch-merge ALL staged local `kaizen/*` branches into live `main` in one synchronized pass.

        Happy path runs Post-Merge H1 verification ONCE across the combined batch; if H1 fails, rolls back
        to `pre_head` and replays step-by-step to isolate and roll back ONLY the offending branch(es).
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
            dirty_paths = _live_repo_dirty_paths(git_root)
            if dirty_paths:
                return {
                    "ok": False,
                    "project_slug": project_slug,
                    "merged_count": 0,
                    "merged_cycle_ids": [],
                    "rolled_back_cycle_ids": [],
                    "skipped_conflicts": [],
                    "dirty_paths": dirty_paths,
                    "error": f"Live repo đang có {len(dirty_paths)} file chưa commit ({', '.join(dirty_paths[:4])}); hãy commit hoặc stash trước khi merge tổng vào main.",
                }

            batch_pre_head = run_git(git_root, ["rev-parse", "HEAD"]).stdout.strip()
            applied: list[dict[str, Any]] = []
            skipped_conflicts: list[dict[str, Any]] = []
            combined_touched: list[str] = []

            for cyc in pending:
                exp_branch = str(cyc["exported_branch"])
                app_res = self._apply_single_exported_branch(git_root, exp_branch, approved_by=approved_by)
                if not app_res["ok"]:
                    skipped_conflicts.append({
                        "cycle_id": cyc["id"],
                        "branch": exp_branch,
                        "error": app_res["error"],
                    })
                    continue
                applied.append(cyc)
                for p in ((cyc.get("immutable_guard") or {}).get("touched_paths") or []):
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
                if post_merge_verify_fn is not None:
                    return post_merge_verify_fn(git_root, profile)
                return self._run_post_merge_h1_checks(git_root, project_slug, profile, paths)

            h1_res = _verify_paths(combined_touched)
            merged_cycles: list[dict[str, Any]] = []
            rolled_back_ids: list[str] = []

            if h1_res.get("ok"):
                merged_sha = run_git(git_root, ["rev-parse", "HEAD"]).stdout.strip()
                merged_cycles = self._finalize_merged_batch_cycles(
                    cycles=applied,
                    project_slug=project_slug,
                    git_root=git_root,
                    merged_sha=merged_sha,
                    h1_res=h1_res,
                    approved_by=approved_by,
                    now=now,
                )
            else:
                # Roll back combined batch and isolate exact offending branch(es)
                run_git(git_root, ["reset", "--hard", batch_pre_head])
                if len(applied) == 1:
                    bad = applied[0]
                    rb_reason = f"Batch Post-Merge H1 failed (rc={h1_res.get('returncode')}): {str(h1_res.get('output') or '')[-300:]}"
                    with self.db.transaction() as conn:
                        conn.execute(
                            """
                            UPDATE kaizen_cycles
                               SET status = 'rolled_back', approval_status = 'rolled_back',
                                   approved_by = ?, approved_at = ?, post_merge_h1_json = ?,
                                   rollback_reason = ?, summary = ?
                             WHERE id = ?
                            """,
                            (approved_by, now, json.dumps(h1_res, ensure_ascii=False), rb_reason[:600], "Auto-rolled back after batch merge H1 failure", bad["id"]),
                        )
                    self._record_director_usage(rollback_delta=1)
                    rolled_back_ids.append(bad["id"])
                    merged_sha = batch_pre_head
                else:
                    good_cycles: list[dict[str, Any]] = []
                    last_good_h1: dict[str, Any] = {"ok": True}
                    for cyc in applied:
                        step_pre = run_git(git_root, ["rev-parse", "HEAD"]).stdout.strip()
                        step_app = self._apply_single_exported_branch(git_root, str(cyc["exported_branch"]), approved_by=approved_by)
                        if not step_app["ok"]:
                            skipped_conflicts.append({
                                "cycle_id": cyc["id"],
                                "branch": str(cyc["exported_branch"]),
                                "error": step_app["error"],
                            })
                            continue
                        step_paths = list((cyc.get("immutable_guard") or {}).get("touched_paths") or [])
                        step_h1 = _verify_paths(step_paths)
                        if step_h1.get("ok"):
                            good_cycles.append(cyc)
                            last_good_h1 = step_h1
                        else:
                            run_git(git_root, ["reset", "--hard", step_pre])
                            rb_reason = f"Batch isolation H1 failed (rc={step_h1.get('returncode')}): {str(step_h1.get('output') or '')[-300:]}"
                            with self.db.transaction() as conn:
                                conn.execute(
                                    """
                                    UPDATE kaizen_cycles
                                       SET status = 'rolled_back', approval_status = 'rolled_back',
                                           approved_by = ?, approved_at = ?, post_merge_h1_json = ?,
                                           rollback_reason = ?, summary = ?
                                     WHERE id = ?
                                    """,
                                    (approved_by, now, json.dumps(step_h1, ensure_ascii=False), rb_reason[:600], "Auto-rolled back during batch H1 isolation", cyc["id"]),
                                )
                            self._record_director_usage(rollback_delta=1)
                            rolled_back_ids.append(cyc["id"])
                    merged_sha = run_git(git_root, ["rev-parse", "HEAD"]).stdout.strip()
                    if good_cycles:
                        merged_cycles = self._finalize_merged_batch_cycles(
                            cycles=good_cycles,
                            project_slug=project_slug,
                            git_root=git_root,
                            merged_sha=merged_sha,
                            h1_res=last_good_h1,
                            approved_by=approved_by,
                            now=now,
                        )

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
        if st.get("status") == "deploying":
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
            git_push_res = self._push_synced_branches(
                git_root=self.sf_root,
                project_slug="factory",
                sync_target=sync_target,
                push_fn=push_fn,
            )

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

    def request_sync_merge_deploy(
        self,
        project_slug: str = "factory",
        *,
        sync_target: str = "main",
        approved_by: str = "dashboard_ui",
        push_fn: Callable[..., dict[str, Any]] | None = None,
        post_merge_verify_fn: Callable[[Path, dict[str, Any]], dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Single-button synchronized batch merge + rest-round deploy + GitHub push (`kaizen` or `main`)."""
        norm_target = str(sync_target or "main").strip().lower()
        if norm_target not in ("kaizen", "main"):
            raise ValueError(f"Invalid sync_target: {sync_target!r} (expected 'kaizen' or 'main')")

        pdir = self._resolve_project_dir(project_slug)
        git_root = resolve_git_root(pdir)
        pending = self.list_pending_merge_approvals(project_slug)
        if pending and (git_root / ".git").exists():
            dirty_paths = _live_repo_dirty_paths(git_root)
            if dirty_paths:
                return {
                    "ok": False,
                    "queued": False,
                    "error": f"Live repo đang có {len(dirty_paths)} file chưa commit ({', '.join(dirty_paths[:4])}); hãy commit hoặc stash trước khi merge tổng.",
                    "dirty_paths": dirty_paths,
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
        approved_by: str = "operator",
        push_main: bool = True,
        post_merge_verify_fn: Callable[[Path, dict[str, Any]], dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Human-approved merge of an exported Kaizen branch into `main` (+ Post-Merge H1 & automatic rollback)."""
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
            dirty_paths = _live_repo_dirty_paths(git_root)
            if dirty_paths:
                return {
                    "ok": False,
                    "merged": False,
                    "error": f"Live repo has {len(dirty_paths)} uncommitted file(s) ({', '.join(dirty_paths[:4])}); commit or stash before merging into main.",
                    "dirty_paths": dirty_paths,
                }
            pre_head = run_git(git_root, ["rev-parse", "HEAD"]).stdout.strip()
            parent_msg_res = run_git(git_root, ["log", "-1", "--format=%s", f"{export_branch}^"])
            is_overlay_branch = (
                parent_msg_res.returncode == 0
                and parent_msg_res.stdout.strip().startswith(_OVERLAY_COMMIT_PREFIX)
            )
            if is_overlay_branch:
                # Cherry-pick ONLY the verified surgical Kaizen commit (never the ephemeral live overlay snapshot)
                m_res = run_git(
                    git_root,
                    [
                        "-c", "user.name=SoftwareFactory Kaizen",
                        "-c", "user.email=kaizen@softwarefactory.local",
                        "cherry-pick", export_branch,
                    ],
                )
                if m_res.returncode != 0:
                    run_git(git_root, ["cherry-pick", "--abort"])
                    return {
                        "ok": False,
                        "merged": False,
                        "error": f"Cherry-pick conflict on main: {(m_res.stderr or m_res.stdout)[:240]}",
                    }
            else:
                m_res = run_git(git_root, ["merge", "--ff-only", export_branch])
                if m_res.returncode != 0:
                    m_res = run_git(
                        git_root,
                        [
                            "-c", "user.name=SoftwareFactory Kaizen",
                            "-c", "user.email=kaizen@softwarefactory.local",
                            "merge", "--no-ff", "-m", f"Merge {export_branch} (approved by {approved_by})", export_branch,
                        ],
                    )
                if m_res.returncode != 0:
                    run_git(git_root, ["merge", "--abort"])
                    return {
                        "ok": False,
                        "merged": False,
                        "error": f"Merge conflict on main: {(m_res.stderr or m_res.stdout)[:240]}",
                    }

            # Post-Merge H1 verification on live `main`
            if post_merge_verify_fn is not None:
                h1_res = post_merge_verify_fn(git_root, profile)
            else:
                vcmd = str(profile.get("verify_command") or "").strip() or _detect_default_verify_command(git_root)
                if vcmd:
                    h1_res = _run_timed_cmd(vcmd, git_root, timeout=180, shell=True)
                else:
                    h1_res = {"ok": True, "returncode": 0, "elapsed_ms": 0.0, "output": "No verify_command configured"}

            if not h1_res.get("ok"):
                run_git(git_root, ["reset", "--hard", pre_head])
                rb_reason = f"Post-merge H1 verification failed (rc={h1_res.get('returncode')}): {str(h1_res.get('output') or '')[-300:]}"
                with self.db.transaction() as conn:
                    conn.execute(
                        """
                        UPDATE kaizen_cycles
                           SET status = 'rolled_back', approval_status = 'rolled_back',
                               approved_by = ?, approved_at = ?, post_merge_h1_json = ?,
                               rollback_reason = ?, summary = ?
                         WHERE id = ?
                        """,
                        (approved_by, now, json.dumps(h1_res, ensure_ascii=False), rb_reason[:600], "Auto-rolled back after human-approved merge H1 failure", cycle_id),
                    )
                    row = dict(conn.execute("SELECT * FROM kaizen_cycles WHERE id = ?", (cycle_id,)).fetchone())
                self._record_director_usage(rollback_delta=1)
                return {"ok": True, "merged": False, "rolled_back": True, "cycle": self._hydrate_cycle(row)}

            merged_sha = run_git(git_root, ["rev-parse", "HEAD"]).stdout.strip()
            main_pushed = False
            if push_main:
                rem = run_git(git_root, ["remote", "get-url", "origin"])
                if rem.returncode == 0 and rem.stdout.strip():
                    cur_br = run_git(git_root, ["branch", "--show-current"]).stdout.strip() or "main"
                    pr = run_git(git_root, ["push", "origin", cur_br], timeout=60.0)
                    main_pushed = pr.returncode == 0
            # Clean up merged local branch best-effort
            run_git(git_root, ["branch", "-d", export_branch])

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
                   SET status = 'merged', merged_sha = ?, approval_status = 'approved_merged',
                       approved_by = ?, approved_at = ?, post_merge_h1_json = ?,
                       distilled_note_path = ?, summary = ?
                 WHERE id = ?
                """,
                (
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
        rejected_by: str = "operator",
        reason: str = "",
    ) -> dict[str, Any]:
        """Human rejection of an exported Kaizen branch (never touches `main`, cleans local branch)."""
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
                   SET status = 'discarded', approval_status = 'rejected',
                       approved_by = ?, approved_at = ?, summary = ?
                 WHERE id = ?
                """,
                (rejected_by, now, rej_summary, cycle_id),
            )
            row = dict(conn.execute("SELECT * FROM kaizen_cycles WHERE id = ?", (cycle_id,)).fetchone())
        if cyc.get("opportunity_id"):
            # Operator explicitly rejected -> permanently retire (`superseded`), never auto-retry!
            self._set_opportunity_state(cyc["opportunity_id"], status="superseded", cycle_id=cycle_id, cooldown_minutes=None)
        self._record_director_usage(discarded_delta=1)
        return {"ok": True, "rejected": True, "cycle": self._hydrate_cycle(row)}

    # ── Background Infinite Loop Scheduler & Heartbeat Tick ───────────────────

    def _enroll_long_term_website_projects(self) -> list[str]:
        """Auto-enroll projects created by Long-Horizon Website Missions into branch-first 24/7 Kaizen."""
        enrolled: list[str] = []
        try:
            with self.db.connection() as conn:
                rows = conn.execute(
                    """
                    SELECT DISTINCT project_slug, target_url, workspace_path
                      FROM missions
                     WHERE project_slug != '' AND target_url != ''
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
                pdir = self._resolve_project_dir(slug)
                _ensure_project_git_repo(pdir, slug)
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
                            "SELECT slug FROM projects_ref WHERE status = 'active' ORDER BY CASE WHEN slug = 'factory' THEN 0 ELSE 1 END ASC, slug ASC"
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
            if not profiles and factory_has_git:
                profiles = [self.get_or_create_profile("factory")]
        elif not profiles:
            seed_slugs = ["factory"] if focus_mode == "factory_first" else list(DEFAULT_PILOT_PROFILES.keys())
            for slug in seed_slugs:
                try:
                    pdir = self._resolve_project_dir(slug)
                    if slug == "factory" and not (pdir / ".git").exists():
                        continue
                    profiles.append(self.get_or_create_profile(slug))
                except Exception:
                    pass

        admitted_now, _defer_preview, gov_preview = self.check_resource_admission(force_resource=force_resource)
        max_parallel = max(1, min(MAX_PARALLEL_CYCLES_LIMIT, int(state.get("max_parallel_cycles") or DEFAULT_MAX_PARALLEL_CYCLES)))
        with self._lock:
            active_now = len(self._active_cycle_slots) + self._pending_worker_spawns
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
            "daily_scout": None,
            "knowledge_radar": None,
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
            with self.db.transaction() as conn:
                conn.execute(
                    "UPDATE kaizen_director_state SET last_tick_at = ?, last_tick_summary_json = ?, updated_at = ? WHERE id = 'global'",
                    (now, json.dumps(tick_summary, ensure_ascii=False, default=str)[:8000], now),
                )
            return {"ok": True, **tick_summary}

        # 0b) Factory-First 0-Token Multi-Source Signal Mining (sessions, human feedback, errors, website missions)
        if factory_has_git:
            try:
                sig_res = self.refresh_factory_self_signals()
                tick_summary["factory_signals"] = {
                    "ok": True,
                    "opportunities_upserted": sig_res.get("opportunities_upserted", 0),
                    "counts": (sig_res.get("signal_digest") or {}).get("summary_counts") or {},
                }
            except Exception as exc:
                tick_summary["factory_signals"] = {"ok": False, "error": str(exc)[:200]}

        # 1) 24/7 Multi-Source Knowledge Radar (GitHub + HackerNews + HuggingFace Papers + arXiv — every 6h, 0-token)
        if self.scout is not None and hasattr(self.scout, "should_run_knowledge_radar_now"):
            try:
                if self.scout.should_run_knowledge_radar_now():
                    kr_res = self.scout.refresh_multi_source_knowledge_radar()
                    tick_summary["knowledge_radar"] = {
                        "ok": kr_res.get("ok"),
                        "total_items": kr_res.get("total_items", 0),
                        "sources": kr_res.get("sources_counts") or {},
                    }
            except Exception as exc:
                tick_summary["knowledge_radar"] = {"ok": False, "error": str(exc)[:200]}

        # 2) Autonomous Daily GitHub Scout (Track A Arena + Track B Watchlist + Anti-Entropy Pruning — 1x/24h)
        # Protected inside run_daily_scout() by unified SQLite lease (`global:heavy_slot` + `singleton:daily_scout`)
        if self.scout is not None:
            try:
                if self.scout.should_run_daily_now():
                    scout_admitted, _, _ = self.check_resource_admission(force_resource=force_resource)
                    if scout_admitted:
                        sres = self.scout.run_daily_scout(trigger_source="director_daily", dry_run=False, max_arena_trials=2)
                        if sres.get("deferred"):
                            tick_summary["daily_scout"] = {
                                "ok": True,
                                "deferred": True,
                                "reason": sres.get("reason") or "lease_busy",
                            }
                        else:
                            tick_summary["daily_scout"] = {
                                "ok": sres.get("ok"),
                                "status": (sres.get("run") or {}).get("status"),
                                "arena_wins": (sres.get("run") or {}).get("arena_wins", 0),
                                "watchlist_count": (sres.get("run") or {}).get("watchlist_count", 0),
                            }
            except Exception as exc:
                tick_summary["daily_scout"] = {"ok": False, "error": str(exc)[:200]}

        # 3) Periodic Autonomous Multi-Agent Factory Self-Audit (ONLY when backlog is low so prior unfinished tasks finish first!)
        factory_open_backlog = 0
        if factory_has_git:
            try:
                with self.db.connection() as conn:
                    factory_open_backlog = int(
                        conn.execute(
                            "SELECT COUNT(*) FROM kaizen_opportunities WHERE project_slug = 'factory' AND status IN ('open', 'running') AND attempt_count < ?",
                            (_MAX_OPPORTUNITY_ATTEMPTS,),
                        ).fetchone()[0]
                    )
            except Exception:
                factory_open_backlog = 0
        if (
            factory_has_git
            and admitted_now
            and factory_open_backlog < 3
            and self.should_run_factory_self_audit(min_interval_hours=6.0)
            and self._list_verified_gateways()
        ):
            try:
                sa_res = self.run_factory_self_audit(force=False)
                tick_summary["factory_self_audit"] = {
                    "ok": sa_res.get("ok"),
                    "skipped": bool(sa_res.get("skipped")),
                    "proposals_count": sa_res.get("proposals_count", 0),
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
            with self.db.transaction() as conn:
                conn.execute(
                    "UPDATE kaizen_director_state SET last_tick_at = ?, last_tick_summary_json = ?, updated_at = ? WHERE id = 'global'",
                    (now, json.dumps(tick_summary, ensure_ascii=False, default=str)[:8000], now),
                )
            return {"ok": True, **tick_summary}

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
                        cur_active = len(self._active_cycle_slots) + self._pending_worker_spawns
                    free_slots = max(0, max_parallel - cur_active)
                    if free_slots <= 0:
                        tick_summary["results"].append({
                            "project_slug": slug,
                            "deferred": False,
                            "merged": False,
                            "spawned": 0,
                            "active_parallel": cur_active,
                            "max_parallel": max_parallel,
                            "reason": "running_at_capacity",
                        })
                        break

                    # Refresh stale 3D frontier ONLY when no parallel cycle is already executing on this repo
                    frontier = self.get_frontier_snapshot(slug)
                    if cur_active == 0 and _is_snapshot_stale(frontier, max_age_hours=6.0):
                        obs_res = self.observe_project(
                            slug,
                            run_checks=True,
                            write_symbol_index=True,
                            trigger_kind="baseline" if frontier is None else "observe",
                        )
                        if obs_res.get("deferred"):
                            tick_summary["results"].append({
                                "project_slug": slug,
                                "deferred": True,
                                "merged": False,
                                "reason": str(obs_res.get("reason") or "lease_busy"),
                            })
                            break

                    # Re-open expired cooldowns, enforce Backlog-First gate (clear Deferred/Rejected before Brand-New),
                    # and greedily count strictly file-disjoint open opportunities
                    with self.db.transaction() as conn:
                        conn.execute(
                            """
                            UPDATE kaizen_opportunities
                               SET status = 'superseded', cooldown_until = NULL, updated_at = ?
                             WHERE project_slug = ? AND status IN ('open', 'cooldown') AND attempt_count >= ?
                            """,
                            (now, slug, _MAX_OPPORTUNITY_ATTEMPTS),
                        )
                        conn.execute(
                            """
                            UPDATE kaizen_opportunities
                               SET status = 'open', cooldown_until = NULL, updated_at = ?
                             WHERE project_slug = ? AND status = 'cooldown'
                               AND cooldown_until IS NOT NULL AND cooldown_until <= ?
                            """,
                            (now, slug, now),
                        )
                        backlog_only_clause = ""
                        if slug == "factory":
                            unresolved_bl = int(
                                conn.execute(
                                    """
                                    SELECT COUNT(*) FROM kaizen_opportunities
                                     WHERE project_slug = ?
                                       AND status IN ('open', 'running', 'cooldown')
                                       AND attempt_count < ?
                                       AND last_cycle_id IS NOT NULL AND last_cycle_id != ''
                                    """,
                                    (slug, _MAX_OPPORTUNITY_ATTEMPTS),
                                ).fetchone()[0]
                            )
                            if unresolved_bl > 0:
                                open_bl = int(
                                    conn.execute(
                                        """
                                        SELECT COUNT(*) FROM kaizen_opportunities
                                         WHERE project_slug = ? AND status = 'open' AND attempt_count < ?
                                           AND last_cycle_id IS NOT NULL AND last_cycle_id != ''
                                        """,
                                        (slug, _MAX_OPPORTUNITY_ATTEMPTS),
                                    ).fetchone()[0]
                                )
                                if open_bl == 0:
                                    conn.execute(
                                        """
                                        UPDATE kaizen_opportunities
                                           SET status = 'open', cooldown_until = NULL, updated_at = ?
                                         WHERE project_slug = ? AND status = 'cooldown' AND attempt_count < ?
                                           AND last_cycle_id IS NOT NULL AND last_cycle_id != ''
                                           AND NOT EXISTS (
                                               SELECT 1 FROM kaizen_cycles lc
                                                WHERE lc.id = kaizen_opportunities.last_cycle_id
                                                  AND lc.status = 'exported'
                                           )
                                        """,
                                        (now, slug, _MAX_OPPORTUNITY_ATTEMPTS),
                                    )
                                backlog_only_clause = "AND last_cycle_id IS NOT NULL AND last_cycle_id != ''"
                        running_opp_rows = conn.execute(
                            "SELECT target_paths_json FROM kaizen_opportunities WHERE project_slug = ? AND status = 'running'",
                            (slug,),
                        ).fetchall()
                        open_opp_rows = conn.execute(
                            f"""
                            SELECT id, target_paths_json FROM kaizen_opportunities
                             WHERE project_slug = ? AND status = 'open' AND attempt_count < ?
                             {backlog_only_clause}
                             ORDER BY CASE
                                        WHEN EXISTS (
                                            SELECT 1 FROM kaizen_cycles lc
                                             WHERE lc.id = kaizen_opportunities.last_cycle_id
                                               AND lc.status IN ('deferred', 'exported')
                                        ) THEN 0
                                        WHEN last_cycle_id IS NOT NULL AND last_cycle_id != '' THEN 1
                                        ELSE 2
                                      END ASC,
                                      roi_score DESC, attempt_count ASC, created_at ASC
                             LIMIT 32
                            """,
                            (slug, _MAX_OPPORTUNITY_ATTEMPTS),
                        ).fetchall()

                    open_cnt = len(open_opp_rows)
                    planned_paths: set[str] = set(self._sibling_locked_paths(slug))
                    has_running_or_planned = cur_active > 0 or len(running_opp_rows) > 0
                    running_wildcard = any(
                        not _norm_rel_paths(_safe_json_loads(rr["target_paths_json"], []))
                        for rr in running_opp_rows
                    )
                    disjoint_cnt = 0
                    if open_cnt > 0 and not (has_running_or_planned and running_wildcard):
                        for cand in open_opp_rows:
                            if disjoint_cnt >= free_slots:
                                break
                            cpaths = _norm_rel_paths(_safe_json_loads(cand["target_paths_json"], []))
                            if has_running_or_planned or disjoint_cnt > 0:
                                if not cpaths or _paths_conflict(cpaths, planned_paths):
                                    continue
                                planned_paths.update(cpaths)
                                disjoint_cnt += 1
                            else:
                                disjoint_cnt += 1
                                if not cpaths:
                                    break  # Wildcard task must run alone on this project
                                planned_paths.update(cpaths)

                    if open_cnt <= 0 or disjoint_cnt <= 0:
                        if cur_active > 0:
                            tick_summary["results"].append({
                                "project_slug": slug,
                                "deferred": False,
                                "merged": False,
                                "spawned": 0,
                                "active_parallel": cur_active,
                                "max_parallel": max_parallel,
                                "reason": "target_paths_overlap_running" if open_cnt > 0 else "running_active_cycles",
                            })
                            break
                        tick_summary["results"].append({
                            "project_slug": slug,
                            "deferred": True,
                            "merged": False,
                            "reason": "no_eligible_opportunity",
                        })
                        continue

                    to_spawn = min(free_slots, disjoint_cnt)
                    spawned_here = 0
                    for _idx in range(to_spawn):
                        ok_adm, _adm_reason, _ = self.check_resource_admission(force_resource=force_resource)
                        if not ok_adm:
                            break
                        with self._lock:
                            if (len(self._active_cycle_slots) + self._pending_worker_spawns) >= max_parallel:
                                break
                            self._pending_worker_spawns += 1

                        def _parallel_worker(target_slug: str = slug, force_res: bool = force_resource) -> None:
                            decremented = False
                            try:
                                # Yield briefly before slot claim only if we are releasing pending count on entry
                                with self._lock:
                                    self._pending_worker_spawns = max(0, self._pending_worker_spawns - 1)
                                    decremented = True
                                self.run_cycle(
                                    target_slug,
                                    force_resource=force_res,
                                    bypass_kill_switch=False,
                                )
                            except Exception:
                                pass
                            finally:
                                if not decremented:
                                    with self._lock:
                                        self._pending_worker_spawns = max(0, self._pending_worker_spawns - 1)
                                self.wake_scheduler()

                        t = threading.Thread(
                            target=_parallel_worker,
                            daemon=True,
                            name=f"KaizenParallel-{slug}-{_idx + 1}",
                        )
                        t.start()
                        spawned_here += 1

                    tick_summary["spawned_count"] += spawned_here
                    with self._lock:
                        tick_summary["active_parallel_cycles"] = len(self._active_cycle_slots) + self._pending_worker_spawns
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
                    if _is_snapshot_stale(frontier, max_age_hours=6.0):
                        obs_res = self.observe_project(
                            slug,
                            run_checks=True,
                            write_symbol_index=True,
                            trigger_kind="baseline" if frontier is None else "observe",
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
                        except Exception:
                            pass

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
        with self._lock:
            if (len(self._active_cycle_slots) + self._pending_worker_spawns) >= max_parallel:
                return False
            self._pending_worker_spawns += 1
            self._last_manual_dispatch = {
                "project_slug": project_slug,
                "opportunity_id": opportunity_id or "",
                "status": "dispatched",
                "at": utc_now_iso(),
            }

        def _worker() -> None:
            decremented = False
            try:
                with self._lock:
                    self._pending_worker_spawns = max(0, self._pending_worker_spawns - 1)
                    decremented = True
                res = self.run_cycle(
                    project_slug,
                    opportunity_id=opportunity_id,
                    axis=axis,
                    dry_run=dry_run,
                    force_resource=force_resource,
                    bypass_kill_switch=True,
                )
                cyc = res.get("cycle") if isinstance(res, dict) else None
                with self._lock:
                    self._last_manual_dispatch = {
                        "project_slug": project_slug,
                        "opportunity_id": opportunity_id or "",
                        "status": "deferred" if res.get("deferred") else ("merged" if res.get("merged") else str((cyc or {}).get("status") or "finished")),
                        "deferred": bool(res.get("deferred")),
                        "merged": bool(res.get("merged")),
                        "reason": str(res.get("reason") or (cyc or {}).get("summary") or "")[:300],
                        "cycle_id": str((cyc or {}).get("id") or ""),
                        "at": utc_now_iso(),
                    }
            except Exception as exc:
                with self._lock:
                    self._last_manual_dispatch = {
                        "project_slug": project_slug,
                        "opportunity_id": opportunity_id or "",
                        "status": "error",
                        "deferred": False,
                        "merged": False,
                        "reason": f"{type(exc).__name__}: {str(exc)[:240]}",
                        "at": utc_now_iso(),
                    }
            finally:
                if not decremented:
                    with self._lock:
                        self._pending_worker_spawns = max(0, self._pending_worker_spawns - 1)
                self.wake_scheduler()

        t = threading.Thread(target=_worker, daemon=True, name=f"KaizenCycle-{project_slug}")
        t.start()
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
