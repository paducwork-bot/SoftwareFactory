"""Phase 2 Independent Verification Engine (H1/H2/H3/G0-G4) & Bounded Repair Loop (v4.0.1).

Responsibilities:
  - H3 (`h3_source_integrity`): Deterministic `path_policy.validate_worktree_paths()`
  - H2 (`h2_security`): Committed/working secret value scan (reusing `factory_health` regexes)
    + optional deterministic lint/typecheck command
  - H1 (`h1_deterministic`): Independent deterministic test command executed by Control Plane
    inside the isolated worktree (NEVER trusting the Agent's self-reported outcome)
  - G0-G4 Summary: Reuses `scripts/factory_health.evaluate_project()`
  - FixRunner: Isolated `fix`/`build` runs in git worktrees with:
      * AC-26 Hard Sandbox Gate for unattended proactive repair
      * Daily token/cost budget brake
      * Bounded Repair Loop (`max_repair_attempts` + `error_fingerprint` circuit breaker)
      * Automatic routing to `ApprovalService` (auto-approve low-risk vs awaiting_approval)
"""

from __future__ import annotations

from . import resource_feedback

import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Callable

_MODULE_REPO_ROOT = Path(__file__).resolve().parent.parent.parent
SF_ROOT = Path(os.environ.get("SF_ROOT") or _MODULE_REPO_ROOT)
for _p in (str(_MODULE_REPO_ROOT / "dashboard"), str(_MODULE_REPO_ROOT / "scripts")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import cli_adapters  # noqa: E402
import factory_health  # noqa: E402

from .capabilities import select_adapter  # noqa: E402
from .contracts import (  # noqa: E402
    ApprovalStatus,
    BudgetExceededError,
    DiskHeadroomMode,
    ExecutionProfile,
    ExecutionStatus,
    SandboxGateError,
    VerificationStatus,
    WorkItemStatus,
    new_id,
    utc_now_iso,
)
from .db import ControlPlaneDB  # noqa: E402
from .docker_manager import (  # noqa: E402
    command_uses_docker,
    project_has_docker_files,
    sanitize_project_docker_policy,
)
from .governance_store import GovernanceStore  # noqa: E402
from .path_policy import validate_worktree_paths  # noqa: E402
from .run_manager import RunManager, redact_secrets  # noqa: E402
from .storage_guard import StorageGuard  # noqa: E402
from .worktree_manager import WorktreeManager, compute_worktree_diff_manifest  # noqa: E402


def compute_error_fingerprint(text: str) -> str:
    """Normalize transient timestamps/line numbers/worktree paths to fingerprint recurring test errors."""
    norm = (text or "").strip()
    norm = re.sub(r"0x[0-9a-fA-F]+", "<hex>", norm)
    norm = re.sub(r"\b\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z?\b", "<ts>", norm)
    norm = re.sub(r"\b\d+(?:\.\d+)?\s*(?:ms|s)\b", "<dur>", norm)
    norm = re.sub(r"/sf-worktrees/[^/\s'\"]+", "/sf-worktrees/<wt>", norm)
    norm = re.sub(r"\bline\s+\d+\b", "line <n>", norm, flags=re.I)
    norm = re.sub(r":\d+(?::\d+)?\b", ":<n>", norm)
    norm = re.sub(r"\s+", " ", norm)[:2000]
    return hashlib.sha256(norm.encode("utf-8")).hexdigest()[:20]


def _build_verifier_env(worktree_path: Path, volume_root: Path) -> dict[str, str]:
    """Minimal allowlisted environment for deterministic verification commands (WD_BLACK caches, no host secrets)."""
    sys_dir = volume_root / "System"
    env = {
        "PATH": os.environ.get("PATH", "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"),
        "HOME": str(Path.home()),
        "LANG": "en_US.UTF-8",
        "LC_ALL": "en_US.UTF-8",
        "CI": "1",
        "TMPDIR": str(sys_dir / "Temp"),
        "PNPM_STORE_DIR": str(volume_root / ".pnpm-store"),
        "PNPM_HOME": str(sys_dir / "Environments" / "pnpm"),
        "NPM_CONFIG_PREFIX": str(sys_dir / "Environments" / "npm-global"),
        "NPM_CONFIG_CACHE": str(sys_dir / "Caches" / "npm_cache"),
        "PIP_CACHE_DIR": str(sys_dir / "Caches" / "pip_cache"),
        "UV_CACHE_DIR": str(sys_dir / "Caches" / "uv"),
        "PLAYWRIGHT_BROWSERS_PATH": str(sys_dir / "Caches" / "playwright"),
        "OLLAMA_MODELS": str(sys_dir / "Caches" / "ollama"),
        "CARGO_HOME": str(sys_dir / "Environments" / "cargo"),
        "RUSTUP_HOME": str(sys_dir / "Environments" / "rustup"),
        "GOPATH": str(sys_dir / "Environments" / "go"),
        "GOMODCACHE": str(sys_dir / "Caches" / "go-mod"),
        "GOCACHE": str(sys_dir / "Caches" / "go-build"),
        "BUN_INSTALL": str(sys_dir / "Environments" / "bun"),
        "SF_VERIFIER_CWD": str(worktree_path),
    }
    return env


_SHELL_META_RE = re.compile(r"(?:;|&&|\|\||\||`|\$\(|>|<|\n|\r)")
_SAFE_FEATURE_ID_RE = re.compile(r"^[A-Za-z0-9._-]+$")


def _coerce_safe_argv(cmd: list[str] | str | None) -> tuple[list[str] | None, str]:
    """Convert a command to a safe argv list for `shell=False` execution, rejecting shell metacharacters."""
    if not cmd:
        return None, ""
    if isinstance(cmd, str):
        raw = cmd.strip()
        if not raw:
            return None, ""
        if _SHELL_META_RE.search(raw):
            return None, "Rejected unsafe shell metacharacters in verification command"
        try:
            argv = shlex.split(raw)
        except ValueError as exc:
            return None, f"Invalid command syntax: {exc}"
        return (argv, "") if argv else (None, "Empty verification command")
    if isinstance(cmd, (list, tuple)):
        argv = [str(part) for part in cmd if part is not None and str(part) != ""]
        return (argv, "") if argv else (None, "Empty verification command")
    return None, f"Unsupported command type: {type(cmd).__name__}"


def run_h1_test_command(
    *,
    cwd: Path | str,
    test_command: list[str] | str,
    volume_root: Path | str = "/Volumes/WD_BLACK",
    timeout_seconds: int = 180,
) -> dict[str, Any]:
    """Execute the declared deterministic H1 verification command independently."""
    wt = Path(cwd)
    if not test_command:
        return {
            "passed": False,
            "exit_code": None,
            "command_str": "",
            "output_tail": "No deterministic test_command declared for H1 verification",
            "error_fingerprint": compute_error_fingerprint("missing_h1_test_command"),
        }

    env = _build_verifier_env(wt, Path(volume_root))
    argv, argv_err = _coerce_safe_argv(test_command)
    cmd_str = test_command if isinstance(test_command, str) else " ".join(str(x) for x in test_command)
    if not argv:
        err_msg = argv_err or "No deterministic test_command declared for H1 verification"
        return {
            "passed": False,
            "exit_code": 126 if argv_err else None,
            "command_str": cmd_str,
            "output_tail": err_msg,
            "error_fingerprint": compute_error_fingerprint(f"unsafe_h1|{err_msg}"),
        }

    from .sandbox import SandboxGateError, wrap_cmd_in_seatbelt

    vol_path = Path(volume_root)
    tmp_root = (vol_path / "System" / "Temp") if (vol_path / "System" / "Temp").is_dir() else wt.parent
    try:
        with tempfile.TemporaryDirectory(dir=tmp_root, prefix="sf_h1_sb_") as sb_dir:
            env["TMPDIR"] = sb_dir
            wrapped_argv, _ = wrap_cmd_in_seatbelt(
                argv,
                execution_cwd=wt,
                scratch_dir=sb_dir,
                adapter_id="custom_cli",
                readonly_workspace=False,
                network_policy="deny_all",
                volume_root=vol_path,
            )
            res = subprocess.run(
                wrapped_argv,
                cwd=str(wt),
                env=env,
                shell=False,
                capture_output=True,
                text=True,
                timeout=timeout_seconds,
            )
        combined = ((res.stdout or "") + "\n" + (res.stderr or "")).strip()
        tail = redact_secrets(combined[-4000:])
        passed = res.returncode == 0
        return {
            "passed": passed,
            "exit_code": int(res.returncode),
            "command_str": cmd_str,
            "output_tail": tail,
            "error_fingerprint": "" if passed else compute_error_fingerprint(f"rc={res.returncode}|{tail}"),
        }
    except SandboxGateError as exc:
        return {
            "passed": False,
            "exit_code": 126,
            "command_str": cmd_str,
            "output_tail": f"H1 verification blocked (sandbox unavailable): {exc}",
            "error_fingerprint": compute_error_fingerprint(f"sandbox_h1|{exc}"),
        }
    except subprocess.TimeoutExpired:
        return {
            "passed": False,
            "exit_code": 124,
            "command_str": cmd_str,
            "output_tail": f"H1 test command timed out after {timeout_seconds}s",
            "error_fingerprint": compute_error_fingerprint(f"timeout|{cmd_str}"),
        }
    except OSError as exc:
        return {
            "passed": False,
            "exit_code": 127,
            "command_str": cmd_str,
            "output_tail": f"Failed to execute H1 command: {exc}",
            "error_fingerprint": compute_error_fingerprint(f"oserror|{exc}"),
        }


def run_h2_security_and_lint(
    *,
    worktree_path: Path | str,
    changed_files: list[dict[str, Any]],
    lint_command: list[str] | str | None = None,
    volume_root: Path | str = "/Volumes/WD_BLACK",
    timeout_seconds: int = 120,
) -> dict[str, Any]:
    """Run independent H2 Security & Lint verification over changed worktree files."""
    wt = Path(worktree_path)
    violations: list[dict[str, Any]] = []

    for item in changed_files:
        rel = str(item.get("path") or "")
        if not rel:
            continue
        if (
            factory_health.TRACKED_SECRET_FILE_RE.search(rel)
            and not factory_health.SAFE_EXAMPLE_RE.search(rel)
        ):
            violations.append({
                "code": "h2_secret_filename",
                "path": rel,
                "message": f"Secret filename detected in diff: {rel}",
            })
            continue

        fp = wt / rel
        if fp.is_file() and not fp.is_symlink():
            try:
                content = fp.read_text(encoding="utf-8", errors="ignore")[:512 * 1024]
                m = factory_health.LIVE_SECRET_VALUE_RE.search(content)
                if m:
                    violations.append({
                        "code": "h2_live_secret_value",
                        "path": rel,
                        "message": f"Potential live secret token detected inside {rel}",
                    })
            except OSError:
                pass

    lint_exit: int | None = None
    lint_tail = ""
    if lint_command:
        lint_argv, lint_err = _coerce_safe_argv(lint_command)
        if not lint_argv:
            lint_exit = 126
            violations.append({
                "code": "h2_unsafe_lint_command",
                "path": "",
                "message": lint_err or "Invalid lint command",
            })
        else:
            from .sandbox import SandboxGateError, wrap_cmd_in_seatbelt

            env = _build_verifier_env(wt, Path(volume_root))
            vol_path = Path(volume_root)
            tmp_root = (vol_path / "System" / "Temp") if (vol_path / "System" / "Temp").is_dir() else wt.parent
            try:
                with tempfile.TemporaryDirectory(dir=tmp_root, prefix="sf_h2_sb_") as sb_dir:
                    env["TMPDIR"] = sb_dir
                    wrapped_lint, _ = wrap_cmd_in_seatbelt(
                        lint_argv,
                        execution_cwd=wt,
                        scratch_dir=sb_dir,
                        adapter_id="custom_cli",
                        readonly_workspace=False,
                        network_policy="deny_all",
                        volume_root=vol_path,
                    )
                    res = subprocess.run(
                        wrapped_lint,
                        cwd=str(wt),
                        env=env,
                        shell=False,
                        capture_output=True,
                        text=True,
                        timeout=timeout_seconds,
                    )
                lint_exit = int(res.returncode)
                lint_tail = redact_secrets(((res.stdout or "") + "\n" + (res.stderr or "")).strip()[-2000:])
                if res.returncode != 0:
                    violations.append({
                        "code": "h2_lint_failed",
                        "path": "",
                        "message": f"Lint/typecheck exited {res.returncode}: {lint_tail[:300]}",
                    })
            except (subprocess.TimeoutExpired, OSError, SandboxGateError) as exc:
                lint_exit = 126 if isinstance(exc, SandboxGateError) else 124
                violations.append({"code": "h2_lint_error", "path": "", "message": str(exc)[:240]})

    passed = len(violations) == 0
    return {
        "passed": passed,
        "violations": violations,
        "lint_exit_code": lint_exit,
        "lint_tail": lint_tail,
        "error_fingerprint": "" if passed else compute_error_fingerprint(json.dumps(violations, sort_keys=True)),
    }


def verify_worktree(
    *,
    worktree_path: Path | str,
    execution_profile: str,
    base_commit: str,
    repair_paths: list[str] | None = None,
    allowed_repair_override: list[str] | None = None,
    declared_test_paths: list[str] | None = None,
    test_command: list[str] | str | None = None,
    lint_command: list[str] | str | None = None,
    volume_root: Path | str = "/Volumes/WD_BLACK",
    timeout_seconds: int = 180,
    docker_blocked_reason: str | None = None,
) -> dict[str, Any]:
    """Run complete independent Phase 2 verification: H3 Path Policy + Diff Hash + H2 + H1."""
    wt = Path(worktree_path)
    diff_manifest = compute_worktree_diff_manifest(wt, base_commit=base_commit)

    h3 = validate_worktree_paths(
        wt,
        execution_profile=execution_profile,
        repair_paths=repair_paths,
        allowed_repair_override=allowed_repair_override,
        declared_test_paths=declared_test_paths,
        base_commit=base_commit,
    )
    # Check H3 BEFORE running any untrusted worktree lint_command or H1 test_command!
    if not h3["ok"]:
        h2 = run_h2_security_and_lint(
            worktree_path=wt,
            changed_files=diff_manifest["changed_files"],
            lint_command=None,
            volume_root=volume_root,
            timeout_seconds=min(120, timeout_seconds),
        )
        h1 = {
            "passed": False,
            "exit_code": None,
            "command_str": test_command if isinstance(test_command, str) else " ".join(test_command or []),
            "output_tail": "Skipped H1 test execution because H3 Path Policy failed",
            "error_fingerprint": compute_error_fingerprint("h3_blocked_h1"),
        }
    else:
        h2 = run_h2_security_and_lint(
            worktree_path=wt,
            changed_files=diff_manifest["changed_files"],
            lint_command=lint_command,
            volume_root=volume_root,
            timeout_seconds=min(120, timeout_seconds),
        )
        if docker_blocked_reason:
            cmd_str = test_command if isinstance(test_command, str) else " ".join(str(x) for x in (test_command or []))
            h1 = {
                "passed": False,
                "exit_code": 126,
                "command_str": cmd_str,
                "output_tail": docker_blocked_reason,
                "error_fingerprint": compute_error_fingerprint(f"docker_blocked|{docker_blocked_reason}"),
            }
        else:
            h1 = run_h1_test_command(
                cwd=wt,
                test_command=test_command or [],
                volume_root=volume_root,
                timeout_seconds=timeout_seconds,
            )

    all_violations = list(h3["violations"]) + list(h2["violations"])
    all_passed = bool(h1["passed"] and h2["passed"] and h3["ok"])
    err_fp = ""
    if not all_passed:
        err_fp = (
            h1["error_fingerprint"]
            if not h1["passed"]
            else h2["error_fingerprint"]
            if not h2["passed"]
            else compute_error_fingerprint(json.dumps(h3["violations"], sort_keys=True))
        )

    summary_parts = [
        f"H1={'PASS' if h1['passed'] else 'FAIL'} (rc={h1['exit_code']})",
        f"H2={'PASS' if h2['passed'] else 'FAIL'}",
        f"H3={'PASS' if h3['ok'] else 'FAIL'}",
        f"files={diff_manifest['files_changed_count']}",
        f"lines={diff_manifest['lines_changed_count']}",
    ]
    return {
        "passed": all_passed,
        "h1_deterministic": bool(h1["passed"]),
        "h2_security": bool(h2["passed"]),
        "h3_source_integrity": bool(h3["ok"]),
        "violations": all_violations,
        "diff_manifest": diff_manifest,
        "h1": h1,
        "h2": h2,
        "h3": h3,
        "error_fingerprint": err_fp,
        "summary": " · ".join(summary_parts),
    }


def _load_feature_spec_safe(project_dir: Path, feature_id: str | None) -> dict[str, Any]:
    if not feature_id:
        return {}
    spec_path = project_dir / "project-os" / "verification" / "features" / f"{feature_id}.json"
    if not spec_path.is_file():
        return {}
    try:
        return json.loads(spec_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def _infer_default_test_command(project_dir: Path, spec: dict[str, Any]) -> list[str]:
    """Infer deterministic H1 argv command from feature spec / project package.json / Python / Rust / Go."""
    if spec.get("testCommand"):
        argv, _err = _coerce_safe_argv(spec["testCommand"])
        return argv or []
    raw_fid = str(spec.get("id") or "").strip()
    clean_fid = raw_fid if (raw_fid and _SAFE_FEATURE_ID_RE.match(raw_fid) and ".." not in raw_fid) else ""
    pkg_app = project_dir / "app" / "package.json"
    if pkg_app.is_file():
        try:
            pkg = json.loads(pkg_app.read_text(encoding="utf-8"))
            scripts = pkg.get("scripts") or {}
            if clean_fid and "verify:feature" in scripts:
                return ["pnpm", "--dir", "app", "run", "verify:feature", "--", clean_fid]
            if "test" in scripts:
                return ["pnpm", "--dir", "app", "test"]
        except (OSError, json.JSONDecodeError):
            pass
    pkg_root = project_dir / "package.json"
    if pkg_root.is_file():
        try:
            pkg = json.loads(pkg_root.read_text(encoding="utf-8"))
            scripts = pkg.get("scripts") or {}
            if clean_fid and "verify:feature" in scripts:
                return ["pnpm", "run", "verify:feature", "--", clean_fid]
            if "test" in scripts:
                return ["pnpm", "test"]
        except (OSError, json.JSONDecodeError):
            pass
    if (project_dir / "scripts").is_dir() and list((project_dir / "scripts").glob("test_*.py")):
        return [sys.executable, "-m", "unittest", "discover", "-s", "scripts", "-p", "test_*.py"]
    if (project_dir / "tests").is_dir() and list((project_dir / "tests").glob("test_*.py")):
        return [sys.executable, "-m", "unittest", "discover", "-s", "tests", "-p", "test_*.py"]
    if (project_dir / "Cargo.toml").is_file():
        return ["cargo", "test"]
    if (project_dir / "go.mod").is_file():
        return ["go", "test", "./..."]
    return []


class FixRunner:
    """Orchestrates isolated `fix`/`build` executions, verification, and Bounded Repair Loop."""

    def __init__(
        self,
        db: ControlPlaneDB,
        storage_guard: StorageGuard,
        run_manager: RunManager,
        gov_store: GovernanceStore,
        worktree_mgr: WorktreeManager,
        *,
        sf_root: Path = SF_ROOT,
        use_sandbox: bool = True,
        sandbox_gate_check: Callable[[dict[str, Any]], None] | None = None,
        approval_router: Callable[[str, dict[str, Any], dict[str, Any]], dict[str, Any]] | None = None,
        docker_manager: Any = None,
        resource_brief_provider: Callable[..., str] | None = None,
    ) -> None:
        self.db = db
        self.guard = storage_guard
        self.rm = run_manager
        self.gov = gov_store
        self.wt = worktree_mgr
        self.sf_root = sf_root
        self.use_sandbox = use_sandbox
        self._sandbox_gate_check = sandbox_gate_check
        self._approval_router = approval_router
        self.docker_manager = docker_manager
        self.resource_brief_provider = resource_brief_provider
        # Per-work-item verification config (test_command, lint_command, repair_paths, retry_cmd_builder)
        self._run_verify_cfg: dict[str, dict[str, Any]] = {}

    def set_approval_router(
        self, router: Callable[[str, dict[str, Any], dict[str, Any]], dict[str, Any]]
    ) -> None:
        self._approval_router = router

    def set_sandbox_gate_check(self, checker: Callable[[dict[str, Any]], None]) -> None:
        self._sandbox_gate_check = checker

    def _check_budget(self, project_id: str, policy: dict[str, Any]) -> None:
        usage = self.gov.get_project_daily_usage(project_id)
        tok_limit = policy.get("daily_token_budget")
        cost_limit = policy.get("daily_cost_usd_budget")
        if tok_limit is not None and usage["total_tokens"] >= int(tok_limit):
            raise BudgetExceededError(
                f"Daily token budget exceeded for {project_id}: {usage['total_tokens']} >= {tok_limit}"
            )
        if cost_limit is not None and usage["cost_usd"] >= float(cost_limit):
            raise BudgetExceededError(
                f"Daily cost budget exceeded for {project_id}: ${usage['cost_usd']:.4f} >= ${float(cost_limit):.4f}"
            )

    def start_feature_fix(
        self,
        *,
        project_slug: str,
        feature_id: str,
        instructions: str,
        execution_profile: str = ExecutionProfile.FIX.value,
        origin_surface: str = "feature",
        adapter_override: str = "",
        model: str = "",
        timeout_seconds: int = 300,
        test_command: list[str] | str | None = None,
        lint_command: list[str] | str | None = None,
        repair_paths_override: list[str] | None = None,
        declared_test_paths: list[str] | None = None,
        finding_id: str | None = None,
        conversation_id: str | None = None,
        bootstrap_pnpm: bool = False,
        custom_cmd_builder: Callable[[Path, int, str], list[str]] | None = None,
        work_item_id: str | None = None,
        existing_worktree_path: str | None = None,
        existing_worktree_branch: str | None = None,
        existing_base_commit: str | None = None,
        resumed_from_run_id: str | None = None,
        base_instructions: str | None = None,
        dispatch_immediately: bool = True,
    ) -> dict[str, Any]:
        """Start an isolated `fix` or `build` run in a dedicated WD_BLACK git worktree."""
        if execution_profile not in (ExecutionProfile.FIX.value, ExecutionProfile.BUILD.value):
            raise ValueError(f"FixRunner requires profile 'fix' or 'build', got: {execution_profile!r}")

        self.guard.assert_disk_headroom(DiskHeadroomMode.NEW_RUN)
        proj = self.db.get_project_by_slug(project_slug)
        if not proj:
            self.db.sync_projects_from_manifest(self.sf_root)
            proj = self.db.get_project_by_slug(project_slug)
        if not proj:
            raise ValueError(f"Unknown project: {project_slug}")
        if proj["status"] == "archived":
            raise PermissionError(f"Project '{project_slug}' is archived.")

        policy = self.gov.get_or_create_project_policy(proj["project_id"])

        # AC-26 Hard Security Gate: Unattended proactive repair MUST be blocked unless ExecutionSandbox is verified!
        is_unattended = origin_surface in ("event", "schedule")
        if is_unattended:
            if not int(policy.get("autonomy_repair") or 0):
                raise SandboxGateError(
                    f"Project '{project_slug}' has autonomy_repair=0; unattended proactive repair is disabled."
                )
            if self._sandbox_gate_check is None:
                raise SandboxGateError(
                    "AC-26 Hard Gate: Unattended proactive repair is hard-blocked because ExecutionSandbox verification is not enabled."
                )
            self._sandbox_gate_check(policy)

        self._check_budget(proj["project_id"], policy)

        project_dir = Path(proj["canonical_path"])
        spec = _load_feature_spec_safe(project_dir, feature_id)

        repair_paths = list(repair_paths_override if repair_paths_override is not None else (spec.get("repairPaths") or []))
        allowed_override = list(policy.get("allowed_repair_override_list") or [])
        test_paths = list(declared_test_paths or [])
        if spec.get("test") and spec["test"] not in test_paths:
            test_paths.append(str(spec["test"]))
        for cov in spec.get("coverage") or []:
            cp = cov.get("path") if isinstance(cov, dict) else None
            if cp and cp not in test_paths:
                test_paths.append(str(cp))

        resolved_test_cmd = test_command if test_command is not None else _infer_default_test_command(project_dir, spec)

        # Select verified adapter (or honour custom_cmd_builder with verified adapter record)
        adapter_rec = select_adapter(
            self.db,
            project_default=str(policy.get("default_adapter") or ""),
            allowed_adapters=policy.get("allowed_adapters") or None,
            user_override=adapter_override,
            require_readonly=False,
            require_structured=False,
        )
        adapter_id = adapter_rec["adapter_id"]
        adapter_spec = cli_adapters.get_adapter_spec(adapter_id) or {"env_keys": []}
        cli_cfg = cli_adapters._load_config().get("adapters", {}).get(adapter_id, {})

        # Create/get active FeatureDelivery so all retries/work items roll up to 1 delivery (P0 #5)
        delivery_id: str | None = None
        if work_item_id is None:
            delivery = self.gov.get_active_or_create_delivery(
                project_id=proj["project_id"],
                feature_id=feature_id,
            )
            delivery_id = delivery["id"]

        # Create isolated git worktree on WD_BLACK (or reuse existing worktree for repair loop attempt)
        created_wt = False
        if existing_worktree_path and Path(existing_worktree_path).is_dir():
            wt_path = existing_worktree_path
            wt_branch = existing_worktree_branch or ""
            base_commit = existing_base_commit or ""
        else:
            wt_info = self.wt.create_worktree(
                project_dir=project_dir,
                project_id=proj["project_id"],
                feature_id=feature_id,
                run_id=new_id("wt"),
                bootstrap_pnpm=bootstrap_pnpm,
            )
            wt_path = wt_info["worktree_path"]
            wt_branch = wt_info["worktree_branch"]
            base_commit = wt_info["base_git_commit"]
            created_wt = True

        try:
            tooling_brief = ""
            if self.resource_brief_provider is not None:
                try:
                    tooling_brief = str(
                        self.resource_brief_provider(
                            project_slug,
                            query=f"{feature_id} {instructions}"[:700],
                            max_chars=1100,
                            surface=f"fix_runner:{execution_profile}",
                            record_attribution=True,
                        )
                        or ""
                    ).strip()
                except TypeError:
                    try:
                        tooling_brief = str(self.resource_brief_provider(project_slug) or "").strip()
                    except Exception:
                        tooling_brief = ""
                except Exception:
                    tooling_brief = ""
            prompt = self._build_fix_prompt(
                project_slug=project_slug,
                feature_id=feature_id,
                execution_profile=execution_profile,
                repair_paths=repair_paths + allowed_override,
                instructions=instructions,
                tooling_brief=tooling_brief,
            )

            attempt_hint = 1
            if work_item_id:
                with self.db.connection() as conn:
                    wrow = conn.execute("SELECT attempt_count FROM work_items WHERE id = ?", (work_item_id,)).fetchone()
                    if wrow:
                        attempt_hint = int(wrow["attempt_count"]) + 1

            eff_model = str(model or cli_cfg.get("default_model") or "").strip()
            if adapter_id == "codex_local" and (not eff_model or eff_model.lower().startswith("cx/")):
                eff_model = cli_adapters.CODEX_ASTRA_MODEL
            if custom_cmd_builder is not None:
                cmd = custom_cmd_builder(Path(wt_path), attempt_hint, instructions)
                extra_read: list[str] = []
            else:
                binary_path = adapter_rec["binary_path"] or cli_adapters._resolve_binary(
                    adapter_spec, cli_cfg, cli_adapters._build_env(cli_cfg.get("env_overrides"), adapter_id=adapter_id)
                )
                if not binary_path:
                    raise RuntimeError(f"Adapter binary unavailable for {adapter_id}")
                cmd = cli_adapters.build_command(
                    adapter_id,
                    binary_path,
                    prompt,
                    model=eff_model,
                    cwd=wt_path,
                    timeout_seconds=timeout_seconds,
                    adapter_cfg=cli_cfg,
                    probe_mode=False,
                )
                extra_read = [str(Path(binary_path).resolve().parent)]

            # Worktree sandbox: writable ONLY inside wt_path + scratch, hard-denying live repo_root & secrets!
            net_policy = str((policy.get("env_network_policy") or {}).get("network_policy") or "adapter_only")
            raw_docker_pol = policy.get("docker_policy")
            docker_pol = (
                self.docker_manager.effective_project_policy(raw_docker_pol)
                if self.docker_manager is not None
                else sanitize_project_docker_policy(raw_docker_pol)
            )
            # P1.3: Never grant raw host Docker socket to autonomous agents unless explicitly unlocked via env flag
            allow_docker_sock = (
                docker_pol["access"] == "agent_allowed"
                and str(os.environ.get("SF_ALLOW_SANDBOX_DOCKER_SOCKET") or "").strip().lower() in ("1", "true", "yes")
            )
            agent_docker_lease_id = ""
            agent_docker_started = False
            if (
                allow_docker_sock
                and self.docker_manager is not None
                and (project_has_docker_files(project_dir) or command_uses_docker(resolved_test_cmd))
            ):
                agent_docker_lease_id = f"agent:{proj['project_id']}:{feature_id}:{int(time.time())}"
                ens = self.docker_manager.ensure_running_for_project(
                    project_slug,
                    docker_pol,
                    scope="agent",
                    reason=f"{execution_profile}:{project_slug}:{feature_id}",
                    lease_id=agent_docker_lease_id,
                )
                if not ens.get("ok"):
                    raise RuntimeError(str(ens.get("error") or "Docker preflight failed"))
                agent_docker_started = bool(ens.get("started_by_call"))

            extra_deny = [str(project_dir.resolve())]
            # Ensure git common dir (.git) metadata for worktree operations stays readable only if needed
            # while live working tree remains protected.

            raw_max_repair = policy.get("max_repair_attempts")
            max_attempts = max(0, 3 if raw_max_repair is None else int(raw_max_repair))
            adapter_env_keys = list(adapter_spec.get("env_keys") or [])
            if allow_docker_sock and "DOCKER_HOST" not in adapter_env_keys:
                adapter_env_keys.append("DOCKER_HOST")
            run = self.rm.submit_run(
                project_id=proj["project_id"],
                feature_id=feature_id,
                execution_profile=execution_profile,
                title=f"{execution_profile.capitalize()}: {feature_id}",
                adapter_id=adapter_id,
                cmd=cmd,
                repo_root=str(project_dir),
                execution_cwd=wt_path,
                rendered_prompt=prompt,
                injected_context_refs=[{"kind":"factory_tooling_brief",
                                        "resource_ids":resource_feedback.brief_ids(tooling_brief)}] if tooling_brief else [],
                adapter_env_keys=adapter_env_keys,
                env_overrides=cli_cfg.get("env_overrides"),
                model=eff_model,
                base_git_commit=base_commit,
                origin_surface=origin_surface,
                timeout_seconds=timeout_seconds,
                use_sandbox=self.use_sandbox and custom_cmd_builder is None,
                readonly_workspace=False,
                sandbox_extra_read_paths=extra_read,
                sandbox_extra_deny_paths=extra_deny,
                sandbox_network_policy=net_policy,
                sandbox_allow_docker_socket=allow_docker_sock,
                work_item_id=work_item_id,
                delivery_id=delivery_id,
                finding_id=finding_id,
                conversation_id=conversation_id,
                worktree_path=wt_path,
                worktree_branch=wt_branch,
                resumed_from_run_id=resumed_from_run_id,
                max_attempts=max_attempts,
                policy_snapshot={
                    "phase": 2,
                    "approval_mode": policy["approval_mode"],
                    "autonomy_repair": policy["autonomy_repair"],
                    "autonomy_integrate": policy["autonomy_integrate"],
                    "max_repair_attempts": max_attempts,
                    "docker_access": docker_pol["access"],
                    "docker_auto_start": docker_pol["auto_start"],
                },
                dispatch_immediately=False,
            )

            # Register verification config in memory AND persist to SQLite BEFORE dispatching
            # so reattached runs after server restarts never lose H3 repair_paths or H1 test_command!
            base_instr = base_instructions if base_instructions is not None else instructions
            verify_cfg = {
                "project_slug": project_slug,
                "feature_id": feature_id,
                "repair_paths": repair_paths,
                "allowed_repair_override": allowed_override,
                "declared_test_paths": test_paths,
                "test_command": resolved_test_cmd,
                "lint_command": lint_command,
                "instructions": instructions,
                "base_instructions": base_instr,
                "custom_cmd_builder": custom_cmd_builder,
                "adapter_override": adapter_override,
                "model": model,
                "timeout_seconds": timeout_seconds,
                "origin_surface": origin_surface,
                "agent_docker_lease_id": agent_docker_lease_id,
                "agent_docker_started": agent_docker_started,
            }
            self._run_verify_cfg[run["id"]] = verify_cfg
            self.db.save_run_verify_cfg(run["id"], verify_cfg)
        except Exception:
            if "agent_docker_lease_id" in locals() and agent_docker_lease_id and self.docker_manager is not None:
                try:
                    self.docker_manager.release_project_lease(
                        agent_docker_lease_id,
                        project_docker_policy=docker_pol,
                        started_by_call=agent_docker_started,
                    )
                except Exception:
                    pass
            if created_wt:
                try:
                    self.wt.remove_worktree(
                        project_dir=project_dir,
                        worktree_path=wt_path,
                        branch_name=wt_branch,
                        delete_branch=True,
                    )
                except Exception:
                    pass
            raise

        if finding_id:
            try:
                self.gov.link_finding_to_work_item(finding_id, run["work_item_id"])
            except Exception:
                pass

        if dispatch_immediately:
            self.rm.dispatch_queued()

        return self.db.get_run(run["id"]) or run

    @staticmethod
    def _build_fix_prompt(
        *,
        project_slug: str,
        feature_id: str,
        execution_profile: str,
        repair_paths: list[str],
        instructions: str,
        tooling_brief: str = "",
    ) -> str:
        paths_txt = ", ".join(f"`{p}`" for p in repair_paths) if repair_paths else "(per feature spec)"
        lines = [
            f"You are executing a Phase 2 isolated `{execution_profile}` run for feature `{feature_id}` in project `{project_slug}`.",
            "",
            "STRICT CONSTRAINTS:",
            f"1. ONLY edit files within allowed paths: {paths_txt}.",
            "2. Do NOT edit test files or `project-os/verification/` when profile is `fix`.",
            "3. Do NOT create secrets (`.env`, `*.key`, `*.pem`) or run `git push`.",
            "4. Control Plane will run independent H1/H2/H3 verification on your worktree after exit.",
        ]
        if tooling_brief.strip():
            lines.extend([
                "",
                "VERIFIED FACTORY STACK & AUTO-SELECTED RESOURCES:",
                tooling_brief.strip(),
            ])
        lines.extend([
            "",
            "TASK INSTRUCTIONS:",
            instructions.strip(),
        ])
        return "\n".join(lines)

    def finalize_fix_run(self, run_id: str) -> dict[str, Any] | None:
        """Independently verify worktree (H1/H2/H3), run Bounded Repair Loop, or route to Approval."""
        detail = self.db.get_run_detail(run_id)
        if not detail:
            return None
        run = detail["run"]
        if run["execution_profile"] not in (ExecutionProfile.FIX.value, ExecutionProfile.BUILD.value):
            return None
        if run["verification_status"] != VerificationStatus.NOT_RUN.value:
            return None

        # Atomically claim verification ('not_run' -> 'running') to prevent duplicate verification/retry races
        with self.db.transaction(check_headroom=DiskHeadroomMode.FINALIZE_OR_CLEANUP) as conn:
            claim_res = conn.execute(
                """
                UPDATE runs
                   SET verification_status = ?, updated_at = ?
                 WHERE id = ? AND verification_status = ?
                """,
                (
                    VerificationStatus.RUNNING.value,
                    utc_now_iso(),
                    run_id,
                    VerificationStatus.NOT_RUN.value,
                ),
            )
            if claim_res.rowcount != 1:
                return None

        wi = detail["work_item"]
        # Pop from in-memory dict (prevents leak) and fall back to persisted SQLite verify_cfg_json after restart!
        cfg = self._run_verify_cfg.pop(run_id, None) or self.db.get_run_verify_cfg(run_id)

        # Non-succeeded CLI execution -> mark skipped & decide retry vs blocked
        if run["execution_status"] != ExecutionStatus.SUCCEEDED.value:
            if cfg.get("agent_docker_lease_id") and self.docker_manager is not None:
                try:
                    p_pol = self.gov.get_or_create_project_policy(run["project_id"])
                    self.docker_manager.release_project_lease(
                        cfg.get("agent_docker_lease_id"),
                        project_docker_policy=p_pol.get("docker_policy"),
                        started_by_call=bool(cfg.get("agent_docker_started")),
                    )
                except Exception:
                    pass
            with self.db.transaction(check_headroom=DiskHeadroomMode.FINALIZE_OR_CLEANUP) as conn:
                now = utc_now_iso()
                conn.execute(
                    "UPDATE runs SET verification_status = 'skipped', updated_at = ? WHERE id = ?",
                    (now, run_id),
                )
                wi_status = (
                    WorkItemStatus.CANCELLED.value
                    if run["execution_status"] == ExecutionStatus.CANCELLED.value
                    else WorkItemStatus.BLOCKED.value
                )
                conn.execute(
                    "UPDATE work_items SET status = ?, updated_at = ? WHERE id = ?",
                    (wi_status, now, run["work_item_id"]),
                )
            return {"ok": False, "reason": f"execution_status={run['execution_status']}"}

        # Parse CLI usage metrics if available (cap read at 2 MiB to prevent OOM on giant logs)
        log_dir = Path(run["log_dir"])
        max_log_read = 2 * 1024 * 1024
        stdout_p = log_dir / "stdout.log"
        stderr_p = log_dir / "stderr.log"
        stdout_text = stdout_p.read_bytes()[-max_log_read:].decode("utf-8", errors="replace") if stdout_p.is_file() else ""
        stderr_text = stderr_p.read_bytes()[-max_log_read:].decode("utf-8", errors="replace") if stderr_p.is_file() else ""
        if run["adapter_id"] in cli_adapters.ADAPTER_MAP:
            cli_parsed = cli_adapters.parse_cli_output(run["adapter_id"], stdout_text, stderr_text)
            usage = cli_parsed.get("usage") or {}
            if any(
                usage.get(k) is not None
                for k in ("input_tokens", "output_tokens", "total_tokens", "cost_usd", "cache_read_tokens", "thinking_tokens")
            ):
                with self.db.transaction(check_headroom=DiskHeadroomMode.FINALIZE_OR_CLEANUP) as conn:
                    conn.execute(
                        """
                        UPDATE runs
                           SET input_tokens = COALESCE(?, input_tokens),
                               output_tokens = COALESCE(?, output_tokens),
                               total_tokens = COALESCE(?, total_tokens),
                               cached_input_tokens = COALESCE(?, cached_input_tokens),
                               thinking_tokens = COALESCE(?, thinking_tokens),
                               cost_usd = COALESCE(?, cost_usd),
                               updated_at = ?
                         WHERE id = ?
                        """,
                        (
                            usage.get("input_tokens"),
                            usage.get("output_tokens"),
                            usage.get("total_tokens"),
                            usage.get("cache_read_tokens"),
                            usage.get("thinking_tokens"),
                            usage.get("cost_usd"),
                            utc_now_iso(),
                            run_id,
                        ),
                    )

        wt_path = run.get("worktree_path") or run["execution_cwd"]
        proj_policy = self.gov.get_or_create_project_policy(run["project_id"])
        raw_h1_dp = proj_policy.get("docker_policy")
        docker_pol = (
            self.docker_manager.effective_project_policy(raw_h1_dp)
            if self.docker_manager is not None
            else sanitize_project_docker_policy(raw_h1_dp)
        )
        test_cmd = cfg.get("test_command")
        needs_docker_for_h1 = command_uses_docker(test_cmd) or (
            docker_pol["access"] in ("verify_only", "agent_allowed")
            and docker_pol["auto_start"]
            and project_has_docker_files(wt_path)
        )
        docker_blocked_reason: str | None = None
        h1_docker_lease_id = ""
        h1_docker_started = False
        if needs_docker_for_h1:
            if docker_pol["access"] == "disabled":
                pslug = cfg.get("project_slug") or run["project_id"]
                docker_blocked_reason = (
                    f"Dự án '{pslug}' chưa được cấp quyền Docker (docker_policy.access=disabled). "
                    "Bật 'verify_only' hoặc 'agent_allowed' trong Governance Policy hoặc Tools Hub → Docker Engine."
                )
            elif self.docker_manager is not None:
                h1_docker_lease_id = f"h1:{run_id}"
                ens = self.docker_manager.ensure_running_for_project(
                    str(cfg.get("project_slug") or run["project_id"]),
                    docker_pol,
                    scope="verify",
                    reason=f"h1_verify:{run_id}",
                    lease_id=h1_docker_lease_id,
                )
                if not ens.get("ok"):
                    docker_blocked_reason = str(ens.get("error") or "Docker daemon unavailable for H1 verify")
                    h1_docker_lease_id = ""
                else:
                    h1_docker_started = bool(ens.get("started_by_call"))

        try:
            ver = verify_worktree(
                worktree_path=wt_path,
                execution_profile=run["execution_profile"],
                base_commit=run.get("base_git_commit") or "",
                repair_paths=cfg.get("repair_paths"),
                allowed_repair_override=cfg.get("allowed_repair_override"),
                declared_test_paths=cfg.get("declared_test_paths"),
                test_command=test_cmd,
                lint_command=cfg.get("lint_command"),
                volume_root=self.guard.config.volume_root,
                docker_blocked_reason=docker_blocked_reason,
            )
        finally:
            if self.docker_manager is not None:
                if h1_docker_lease_id:
                    try:
                        self.docker_manager.release_project_lease(
                            h1_docker_lease_id,
                            project_docker_policy=docker_pol,
                            started_by_call=h1_docker_started,
                        )
                    except Exception:
                        pass
                if cfg.get("agent_docker_lease_id"):
                    try:
                        self.docker_manager.release_project_lease(
                            cfg.get("agent_docker_lease_id"),
                            project_docker_policy=docker_pol,
                            started_by_call=bool(cfg.get("agent_docker_started")),
                        )
                    except Exception:
                        pass
        diff_manifest = ver["diff_manifest"]

        # Persist error_fingerprint on run if verification failed
        if not ver["passed"]:
            with self.db.transaction(check_headroom=DiskHeadroomMode.FINALIZE_OR_CLEANUP) as conn:
                conn.execute(
                    "UPDATE runs SET error_family = ?, error_fingerprint = ?, updated_at = ? WHERE id = ?",
                    (
                        "policy_violation" if not ver["h3_source_integrity"] else "verification_failed",
                        ver["error_fingerprint"],
                        utc_now_iso(),
                        run_id,
                    ),
                )

        verif_row = self.db.record_verification_result(
            run_id=run_id,
            h1_deterministic=ver["h1_deterministic"],
            h2_security=ver["h2_security"],
            h3_source_integrity=ver["h3_source_integrity"],
            score=100.0 if ver["passed"] else 0.0,
            pillars={},
            violations=ver["violations"],
            summary=ver["summary"],
            findings=[],
            verification_status=VerificationStatus.PASSED.value if ver["passed"] else VerificationStatus.FAILED.value,
            work_item_status=None,  # Decided below by Approval / Bounded Repair Loop
            diff_hash=diff_manifest["diff_hash"],
            test_command=ver["h1"]["command_str"],
            test_exit_code=ver["h1"]["exit_code"],
        )
        self.db.update_replay_outcome(
            run_id,
            changed_files=diff_manifest["changed_files"],
            parsed_output={
                "h1": ver["h1"],
                "h2": ver["h2"],
                "h3": ver["h3"],
                "diff_hash": diff_manifest["diff_hash"],
                "files_changed": diff_manifest["files_changed_count"],
                "lines_changed": diff_manifest["lines_changed_count"],
            },
        )

        # ── Path A: All Independent Gates PASS -> Route to Risk-Based Approval ─
        if ver["passed"]:
            if self._approval_router is not None:
                return self._approval_router(run_id, verif_row, diff_manifest)
            with self.db.transaction(check_headroom=DiskHeadroomMode.FINALIZE_OR_CLEANUP) as conn:
                now = utc_now_iso()
                conn.execute(
                    "UPDATE runs SET approval_status = ?, updated_at = ? WHERE id = ?",
                    (ApprovalStatus.PENDING.value, now, run_id),
                )
                conn.execute(
                    "UPDATE work_items SET status = ?, updated_at = ? WHERE id = ?",
                    (WorkItemStatus.AWAITING_APPROVAL.value, now, run["work_item_id"]),
                )
            return {"ok": True, "routed": "awaiting_approval", "verification": verif_row, "diff_manifest": diff_manifest}

        # ── Path B: H3 Policy Violation -> Immediate Escalation (No Retry!) ────
        if not ver["h3_source_integrity"]:
            with self.db.transaction(check_headroom=DiskHeadroomMode.FINALIZE_OR_CLEANUP) as conn:
                conn.execute(
                    "UPDATE work_items SET status = ?, updated_at = ? WHERE id = ?",
                    (WorkItemStatus.BLOCKED.value, utc_now_iso(), run["work_item_id"]),
                )
            self.db.append_run_event(
                run_id,
                "warning",
                {"action": "escalated_blocked", "reason": "h3_path_policy_violation", "violations": ver["violations"]},
            )
            return {"ok": False, "escalated": "h3_path_policy_violation", "verification": verif_row}

        # ── Path C: H1/H2 Failed, H3 Passed -> Bounded Repair Loop ─────────────
        policy = self.gov.get_or_create_project_policy(run["project_id"])
        raw_max_repair = policy.get("max_repair_attempts")
        policy_max_repair = 3 if raw_max_repair is None else max(0, int(raw_max_repair))
        max_attempts = min(int(wi["max_attempts"]), policy_max_repair)
        cur_attempt = int(run["attempt_number"])

        # Check circuit breaker: identical error_fingerprint on consecutive attempts!
        prev_fp = ""
        if run.get("resumed_from_run_id"):
            prev_run = self.db.get_run(run["resumed_from_run_id"])
            if prev_run:
                prev_fp = str(prev_run.get("error_fingerprint") or "")

        stop_reason = ""
        if cur_attempt >= max_attempts:
            stop_reason = f"max_attempts_reached ({cur_attempt}/{max_attempts})"
        elif prev_fp and prev_fp == ver["error_fingerprint"]:
            stop_reason = f"no_progress_circuit_breaker (fingerprint={ver['error_fingerprint']})"
        else:
            try:
                self._check_budget(run["project_id"], policy)
            except BudgetExceededError as exc:
                stop_reason = f"budget_exceeded ({exc})"

        if stop_reason or not cfg:
            with self.db.transaction(check_headroom=DiskHeadroomMode.FINALIZE_OR_CLEANUP) as conn:
                conn.execute(
                    "UPDATE work_items SET status = ?, updated_at = ? WHERE id = ?",
                    (WorkItemStatus.BLOCKED.value, utc_now_iso(), run["work_item_id"]),
                )
            self.db.append_run_event(
                run_id,
                "warning",
                {"action": "escalated_blocked", "reason": stop_reason or "no_retry_config"},
            )
            return {"ok": False, "escalated": stop_reason or "no_retry_config", "verification": verif_row}

        # Queue next bounded repair attempt reusing the same work_item_id and worktree.
        # Anchor to base_instructions so retry feedback never compounds quadratically across attempts!
        base_instr = str(cfg.get("base_instructions") or cfg.get("instructions") or "")
        retry_instructions = (
            f"{base_instr}\n\n"
            f"PREVIOUS ATTEMPT #{cur_attempt} FAILED INDEPENDENT VERIFICATION:\n"
            f"- Summary: {ver['summary']}\n"
            f"- H1 Test Output Tail:\n{ver['h1']['output_tail'][:1500]}\n"
            f"- H2 Violations: {json.dumps(ver['h2']['violations'])}\n"
            "Fix the root cause strictly inside repairPaths."
        )
        next_run = self.start_feature_fix(
            project_slug=cfg["project_slug"],
            feature_id=cfg["feature_id"],
            instructions=retry_instructions,
            execution_profile=run["execution_profile"],
            origin_surface=cfg.get("origin_surface", "feature"),
            adapter_override=cfg.get("adapter_override", ""),
            model=cfg.get("model", ""),
            timeout_seconds=int(cfg.get("timeout_seconds", 300)),
            test_command=cfg.get("test_command"),
            lint_command=cfg.get("lint_command"),
            repair_paths_override=cfg.get("repair_paths"),
            declared_test_paths=cfg.get("declared_test_paths"),
            custom_cmd_builder=cfg.get("custom_cmd_builder"),
            work_item_id=run["work_item_id"],
            existing_worktree_path=wt_path,
            existing_worktree_branch=run.get("worktree_branch"),
            existing_base_commit=run.get("base_git_commit"),
            resumed_from_run_id=run_id,
            base_instructions=base_instr,
            dispatch_immediately=True,
        )
        self.db.append_run_event(
            run_id,
            "lifecycle",
            {"action": "bounded_repair_retry", "next_run_id": next_run["id"], "attempt": cur_attempt + 1},
        )
        return {"ok": False, "retrying": True, "next_run_id": next_run["id"], "verification": verif_row}
