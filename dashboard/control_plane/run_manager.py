"""Control Plane Run Manager — Queue, Supervision, Cancellation & Boot-Safe Recovery (v4.0.1).

Handles:
  - Dynamic concurrency admission via ResourceGovernor
  - Feature-level Execution Locks (shared_read vs exclusive_write)
  - Detached Independent Supervisor spawning (`run_shim.py`) with Env Allowlist + optional Seatbelt Sandbox
  - Secret redaction before storing prompts/commands in SQLite
  - Graceful Cancellation (SIGTERM to Supervisor -> Supervisor cleans child_pgid -> atomic exit.json)
  - Boot-safe Startup Reconciliation & Re-attach (AC-08, AC-25)
  - Orphan descendant detection & verified PGID-reuse-safe cleanup when Supervisor dies abnormally (Condition #2)
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable

from .contracts import (
    ConcurrencyLimitError,
    DiskHeadroomMode,
    ExecutionProfile,
    ExecutionStatus,
    LockConflictError,
    LockMode,
    TERMINAL_EXECUTION_STATUSES,
    get_host_boot_id,
    utc_now_iso,
)
from .db import ControlPlaneDB
from .resource_governor import ResourceGovernor
from .run_shim import (
    build_allowlisted_env,
    get_process_start_sig,
    list_pgid_pids,
    process_has_env_marker,
)
from .sandbox import MacOSSeatbeltSandbox
from .storage_guard import StorageGuard

RUN_SHIM_SCRIPT = Path(__file__).resolve().parent / "run_shim.py"

_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\b(sk-[A-Za-z0-9_\-]{12,})\b"), "[REDACTED_API_KEY]"),
    (re.compile(r"\b(gh[pousr]_[A-Za-z0-9]{16,})\b"), "[REDACTED_GH_TOKEN]"),
    (re.compile(r"\b(AIza[0-9A-Za-z_\-]{20,})\b"), "[REDACTED_GOOGLE_KEY]"),
    (re.compile(r"\b(tskey-[A-Za-z0-9_\-]{12,})\b"), "[REDACTED_TS_KEY]"),
    (re.compile(r"(Bearer\s+)[A-Za-z0-9._\-]{16,}", re.I), r"\1[REDACTED_BEARER]"),
    (
        re.compile(r"((?:API_KEY|SECRET|TOKEN|PASSWORD)\s*[=:]\s*['\"]?)([^\s'\",;]{6,})", re.I),
        r"\1[REDACTED]",
    ),
)


def redact_secrets(text: str, extra_secrets: list[str] | None = None) -> str:
    out = text or ""
    if extra_secrets:
        for sec in extra_secrets:
            if sec and len(sec) >= 6:
                out = out.replace(sec, "[REDACTED_SECRET]")
    for pat, repl in _SECRET_PATTERNS:
        out = pat.sub(repl, out)
    return out


def _pid_is_alive(pid: int | None) -> bool:
    if not pid or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _sig_matches(expected_sig: str | None, actual_sig: str | None) -> bool:
    exp = (expected_sig or "").strip()
    act = (actual_sig or "").strip()
    if not exp or not act:
        return False
    if exp == act:
        return True
    # Match microsecond start_ts prefix before first '|' (handles comm change on exec)
    if "|" in exp and "|" in act:
        return exp.split("|", 1)[0] == act.split("|", 1)[0]
    return len(exp) >= 24 and exp[:24] == act[:24]


def _find_verified_pgid_members(
    pgid: int,
    *,
    run_id: str,
    expected_child_pid: int | None,
    expected_child_sig: str | None,
) -> list[int]:
    """Return PIDs in `pgid` ONLY IF proven to belong to `run_id` (prevents PGID reuse kills!).

    Verification passes if a process in `pgid` EITHER:
      - matches `(expected_child_pid, expected_child_sig)`, OR
      - carries `SF_RUN_TOKEN=<run_id>` in its process environment (via KERN_PROCARGS2 / ps eww),
        which is inherited by all child/grandchild descendants even after the CLI parent dies.
    """
    candidates = list_pgid_pids(pgid)
    if not candidates:
        return []

    token_needle = f"SF_RUN_TOKEN={run_id}"
    verified: list[int] = []
    for pid in candidates:
        if expected_child_pid and pid == expected_child_pid:
            if _sig_matches(expected_child_sig, get_process_start_sig(pid)):
                verified.append(pid)
                continue
        if process_has_env_marker(pid, token_needle):
            verified.append(pid)

    return verified


class RunManager:
    """Manages queued, active, cancelled, and re-attached CLI runs."""

    def __init__(
        self,
        db: ControlPlaneDB,
        storage_guard: StorageGuard,
        governor: ResourceGovernor,
        *,
        sandbox: MacOSSeatbeltSandbox | None = None,
        on_run_finished: Callable[[str], None] | None = None,
        readiness_check: Callable[[str], tuple[bool, list[str]]] | None = None,
        poll_interval_seconds: float = 0.15,
    ) -> None:
        self.db = db
        self.guard = storage_guard
        self.governor = governor
        self.sandbox = sandbox or MacOSSeatbeltSandbox(volume_root=storage_guard.config.volume_root)
        self._on_run_finished = on_run_finished
        self._readiness_check = readiness_check
        self._poll_interval = poll_interval_seconds
        self._dispatch_lock = threading.Lock()
        self._monitors: dict[str, threading.Thread] = {}
        self._spawned_supervisors: dict[str, subprocess.Popen[Any]] = {}
        self._stop_event = threading.Event()
        self._launch_specs: dict[str, dict[str, Any]] = {}
        self._stream_waiters: dict[str, threading.Condition] = {}
        self._waiters_lock = threading.Lock()
        self._finalizing_runs: set[str] = set()
        self.governor.set_external_active_provider(
            lambda: {r["id"] for r in self._list_non_terminal_active_runs()}
        )

    def is_run_finalizing(self, run_id: str) -> bool:
        with self._waiters_lock:
            return run_id in self._finalizing_runs

    def shutdown(self) -> None:
        """Stop in-process monitor threads cleanly WITHOUT killing detached supervisors."""
        self._stop_event.set()
        for t in list(self._monitors.values()):
            t.join(timeout=2.0)
        self._monitors.clear()
        # Reap already-finished supervisor handles; intentionally detach still-running ones
        for proc in list(self._spawned_supervisors.values()):
            if proc.poll() is None:
                proc._child_created = False  # Intentional detach so server restart keeps supervisor alive
        self._spawned_supervisors.clear()

    def get_run_condition(self, run_id: str) -> threading.Condition:
        with self._waiters_lock:
            cond = self._stream_waiters.get(run_id)
            if cond is None:
                cond = threading.Condition()
                self._stream_waiters[run_id] = cond
            return cond

    def notify_run_update(self, run_id: str) -> None:
        with self._waiters_lock:
            cond = self._stream_waiters.get(run_id)
        if cond is not None:
            with cond:
                cond.notify_all()

    def is_run_supervisor_alive(self, run_id: str) -> bool:
        run = self.db.get_run(run_id)
        if not run:
            return False
        if run["execution_status"] in TERMINAL_EXECUTION_STATUSES:
            return False
        if run.get("host_boot_id") and run["host_boot_id"] != get_host_boot_id():
            return False
        sup_pid = run.get("supervisor_pid")
        if not _pid_is_alive(sup_pid):
            return False
        return _sig_matches(run.get("supervisor_start_sig"), get_process_start_sig(int(sup_pid)))

    def submit_run(
        self,
        *,
        project_id: str,
        feature_id: str | None,
        execution_profile: str,
        title: str,
        adapter_id: str,
        cmd: list[str],
        repo_root: str,
        execution_cwd: str,
        rendered_prompt: str,
        adapter_env_keys: list[str] | None = None,
        env_overrides: dict[str, str] | None = None,
        model: str = "",
        base_git_commit: str = "",
        origin_surface: str = "feature",
        timeout_seconds: int = 180,
        grace_seconds: float = 7.0,
        use_sandbox: bool = False,
        readonly_workspace: bool = True,
        sandbox_extra_read_paths: list[str] | None = None,
        sandbox_extra_write_paths: list[str] | None = None,
        sandbox_extra_deny_paths: list[str] | None = None,
        injected_context_refs: list[dict[str, Any]] | None = None,
        adapter_capabilities: dict[str, Any] | None = None,
        standards_hash: str = "",
        context_compiler_version: str = "v1-basic",
        project_os_digest: str = "",
        policy_snapshot: dict[str, Any] | None = None,
        pre_snapshot_digest: str = "",
        work_item_id: str | None = None,
        delivery_id: str | None = None,
        finding_id: str | None = None,
        conversation_id: str | None = None,
        worktree_path: str | None = None,
        worktree_branch: str | None = None,
        resumed_from_run_id: str | None = None,
        risk_level: str = "medium",
        max_attempts: int = 3,
        context_tokens_est: int | None = None,
        sandbox_network_policy: str = "adapter_only",
        dispatch_immediately: bool = True,
    ) -> dict[str, Any]:
        """Create Work Item (if needed), persist Run + Replay Snapshot, and trigger dispatch."""
        self.guard.assert_disk_headroom(DiskHeadroomMode.NEW_RUN)

        if work_item_id is None:
            wi = self.db.create_work_item(
                project_id=project_id,
                feature_id=feature_id,
                execution_profile=execution_profile,
                title=title,
                origin_surface=origin_surface,
                risk_level=risk_level,
                max_attempts=max_attempts,
                delivery_id=delivery_id,
                finding_id=finding_id,
                conversation_id=conversation_id,
            )
            work_item_id = wi["id"]

        # Create per-run log dir under verified WD_BLACK/System/Logs/sf-runs/<run_id>
        provisional_log_dir = str(self.guard.config.runs_log_dir)
        run = self.db.create_run(
            work_item_id=work_item_id,
            project_id=project_id,
            feature_id=feature_id,
            execution_profile=execution_profile,
            adapter_id=adapter_id,
            repo_root=repo_root,
            execution_cwd=execution_cwd,
            log_dir=provisional_log_dir,
            model=model,
            base_git_commit=base_git_commit,
            timeout_seconds=timeout_seconds,
            resumed_from_run_id=resumed_from_run_id,
            worktree_path=worktree_path,
            worktree_branch=worktree_branch,
        )
        run_id = run["id"]
        run_log_dir = self.guard.config.runs_log_dir / run_id
        run_scratch_dir = self.guard.config.review_snapshots_dir / f"{run_id}_scratch"
        self.guard.assert_volume_identity(run_log_dir, require_writable=True)
        run_log_dir.mkdir(parents=True, exist_ok=True)
        run_scratch_dir.mkdir(parents=True, exist_ok=True)

        with self.db.transaction(check_headroom=DiskHeadroomMode.FINALIZE_OR_CLEANUP) as conn:
            conn.execute(
                "UPDATE runs SET log_dir = ?, context_tokens_est = COALESCE(?, context_tokens_est) WHERE id = ?",
                (str(run_log_dir), context_tokens_est, run_id),
            )
        run["log_dir"] = str(run_log_dir)
        if context_tokens_est is not None:
            run["context_tokens_est"] = context_tokens_est

        # Redact secrets before persisting prompt/command replay metadata (AC-03)
        extra_secret_vals = [str(v) for v in (env_overrides or {}).values() if v]
        redacted_prompt = redact_secrets(rendered_prompt, extra_secret_vals)
        redacted_cmd = redact_secrets(" ".join(cmd), extra_secret_vals)
        prompt_sha = hashlib.sha256(redacted_prompt.encode("utf-8")).hexdigest()

        self.db.save_replay_snapshot(
            run_id=run_id,
            rendered_prompt_redacted=redacted_prompt,
            prompt_sha256=prompt_sha,
            injected_context_refs=injected_context_refs or [],
            command_preview_redacted=redacted_cmd,
            adapter_capabilities=adapter_capabilities or {},
            standards_hash=standards_hash,
            context_compiler_version=context_compiler_version,
            project_os_digest=project_os_digest,
            policy_snapshot=policy_snapshot or {},
            pre_snapshot_digest=pre_snapshot_digest,
        )

        # Persist launch parameters into log_dir/launch_params.json (never includes secret values outside spec.json)
        launch_cfg = {
            "run_id": run_id,
            "adapter_id": adapter_id,
            "cmd": cmd,
            "cwd": execution_cwd,
            "log_dir": str(run_log_dir),
            "scratch_dir": str(run_scratch_dir),
            "adapter_env_keys": list(adapter_env_keys or []),
            "env_overrides": dict(env_overrides or {}),
            "timeout_seconds": timeout_seconds,
            "grace_seconds": grace_seconds,
            "use_sandbox": use_sandbox,
            "readonly_workspace": readonly_workspace,
            "sandbox_extra_read_paths": list(sandbox_extra_read_paths or []),
            "sandbox_extra_write_paths": list(sandbox_extra_write_paths or []),
            "sandbox_extra_deny_paths": list(sandbox_extra_deny_paths or []),
            "sandbox_network_policy": sandbox_network_policy,
            "repo_root": repo_root,
        }
        self._launch_specs[run_id] = launch_cfg

        if dispatch_immediately:
            self.dispatch_queued()

        return self.db.get_run(run_id) or run

    def dispatch_queued(self) -> list[str]:
        """Claim and start queued runs up to ResourceGovernor's unified dynamic concurrency limit."""
        started_ids: list[str] = []
        with self._dispatch_lock:
            slots, _gov = self.governor.available_slots(persist=True)
            if slots <= 0:
                return started_ids

            queued = self.db.list_runs(execution_status=ExecutionStatus.QUEUED.value, limit=50)
            queued.reverse()  # FIFO oldest first

            for run in queued:
                if slots <= 0:
                    break
                rid = run["id"]
                if rid not in self._launch_specs:
                    continue

                # DAG readiness gate (P2-A): defer queued runs whose upstream work_items are not DONE yet!
                if self._readiness_check is not None and run.get("work_item_id"):
                    try:
                        is_ready, _unmet = self._readiness_check(run["work_item_id"])
                        if not is_ready:
                            continue
                    except Exception:
                        pass

                try:
                    lease = self.governor.try_acquire_slot(
                        "cp_run",
                        rid,
                        persist=False,
                        metadata={"project_id": run["project_id"], "profile": run["execution_profile"]},
                    )
                except ConcurrencyLimitError:
                    break

                lock_mode = (
                    LockMode.SHARED_READ
                    if run["execution_profile"] in (ExecutionProfile.REVIEW.value, ExecutionProfile.INVESTIGATE.value)
                    else LockMode.EXCLUSIVE_WRITE
                )
                try:
                    lock_rec = self.db.acquire_execution_lock(
                        project_id=run["project_id"],
                        feature_id=run["feature_id"],
                        lock_mode=lock_mode,
                        owner_run_id=rid,
                        owner_is_alive=self.is_run_supervisor_alive,
                    )
                except LockConflictError:
                    self.governor.release_slot(lease["lease_id"])
                    continue

                try:
                    self._start_claimed_run(run, lock_rec["id"])
                    started_ids.append(rid)
                    slots -= 1
                except Exception as exc:
                    self.governor.release_slot(lease["lease_id"])
                    self.db.transition_run_execution(
                        rid,
                        ExecutionStatus.FAILED.value,
                        fields={"error_family": "configuration", "error_message": str(exc)[:300]},
                    )
                    self.notify_run_update(rid)

        return started_ids

    def _list_non_terminal_active_runs(self) -> list[dict[str, Any]]:
        with self.db.connection() as conn:
            rows = conn.execute(
                "SELECT * FROM runs WHERE execution_status IN ('claimed', 'starting', 'running')"
            ).fetchall()
            return [dict(r) for r in rows]

    def _start_claimed_run(self, run: dict[str, Any], lock_id: str) -> None:
        rid = run["id"]
        cfg = self._launch_specs.pop(rid)
        self.db.transition_run_execution(rid, ExecutionStatus.CLAIMED.value)

        log_dir = Path(cfg["log_dir"])
        scratch_dir = Path(cfg["scratch_dir"])
        log_dir.mkdir(parents=True, exist_ok=True)
        scratch_dir.mkdir(parents=True, exist_ok=True)

        env = build_allowlisted_env(
            run_id=rid,
            adapter_id=cfg["adapter_id"],
            adapter_env_keys=cfg["adapter_env_keys"],
            env_overrides=cfg["env_overrides"],
            run_scratch_dir=str(scratch_dir),
            volume_root=str(self.guard.config.volume_root),
        )

        final_cmd = list(cfg["cmd"])
        if cfg["use_sandbox"]:
            profile_path = self.sandbox.prepare_profile(
                profile_path=log_dir / "sandbox.sb",
                adapter_id=cfg["adapter_id"],
                execution_cwd=cfg["cwd"],
                run_scratch_dir=scratch_dir,
                readonly_workspace=bool(cfg["readonly_workspace"]),
                network_policy=str(cfg.get("sandbox_network_policy") or "adapter_only"),
                live_repo_root=cfg.get("repo_root"),
                extra_read_paths=cfg["sandbox_extra_read_paths"],
                extra_write_paths=cfg["sandbox_extra_write_paths"],
                extra_deny_paths=cfg["sandbox_extra_deny_paths"],
            )
            final_cmd = self.sandbox.wrap_command(final_cmd, profile_path=profile_path)

        spec_path = log_dir / "spec.json"
        spec_payload = {
            "run_id": rid,
            "cmd": final_cmd,
            "cwd": cfg["cwd"],
            "log_dir": str(log_dir),
            "scratch_dir": str(scratch_dir),
            "timeout_seconds": cfg["timeout_seconds"],
            "grace_seconds": cfg["grace_seconds"],
            "env": env,
        }
        tmp_spec = spec_path.with_suffix(".json.tmp")
        tmp_spec.write_text(json.dumps(spec_payload, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp_spec, spec_path)
        os.chmod(spec_path, 0o600)

        self.db.transition_run_execution(rid, ExecutionStatus.STARTING.value)
        self.notify_run_update(rid)

        sup_proc = subprocess.Popen(
            [sys.executable, str(RUN_SHIM_SCRIPT), str(spec_path)],
            cwd=str(log_dir),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,  # Independent Supervisor process!
        )
        self._spawned_supervisors[rid] = sup_proc

        # Wait briefly for supervisor to emit meta.json
        meta_path = log_dir / "meta.json"
        meta: dict[str, Any] = {}
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if meta_path.is_file():
                try:
                    meta = json.loads(meta_path.read_text(encoding="utf-8"))
                    break
                except (OSError, json.JSONDecodeError):
                    pass
            if sup_proc.poll() is not None and not meta_path.is_file():
                break
            time.sleep(0.02)

        if not meta:
            self.governor.release_slot(f"cp_run:{rid}")
            self.db.transition_run_execution(
                rid,
                ExecutionStatus.FAILED.value,
                fields={"error_family": "configuration", "error_message": "Supervisor failed to emit meta.json"},
            )
            self.notify_run_update(rid)
            return

        if meta.get("spawn_error"):
            self.governor.release_slot(f"cp_run:{rid}")
            self.db.transition_run_execution(
                rid,
                ExecutionStatus.FAILED.value,
                fields={
                    "supervisor_pid": meta.get("supervisor_pid"),
                    "supervisor_start_sig": meta.get("supervisor_start_sig"),
                    "host_boot_id": meta.get("host_boot_id"),
                    "error_family": "configuration",
                    "error_message": str(meta["spawn_error"])[:300],
                },
            )
            self.notify_run_update(rid)
            return

        self.db.transition_run_execution(
            rid,
            ExecutionStatus.RUNNING.value,
            fields={
                "supervisor_pid": meta.get("supervisor_pid"),
                "supervisor_start_sig": meta.get("supervisor_start_sig"),
                "child_pid": meta.get("child_pid"),
                "child_pgid": meta.get("child_pgid"),
                "child_start_sig": meta.get("child_start_sig"),
                "host_boot_id": meta.get("host_boot_id"),
            },
            event_payload={"supervisor_pid": meta.get("supervisor_pid"), "child_pgid": meta.get("child_pgid")},
        )
        self.notify_run_update(rid)
        self._spawn_monitor(rid, lock_id)

    def _spawn_monitor(self, run_id: str, lock_id: str | None) -> None:
        if run_id in self._monitors and self._monitors[run_id].is_alive():
            return
        t = threading.Thread(
            target=self._monitor_loop,
            args=(run_id, lock_id),
            daemon=True,
            name=f"RunMonitor-{run_id}",
        )
        self._monitors[run_id] = t
        t.start()

    def _monitor_loop(self, run_id: str, lock_id: str | None) -> None:
        last_renew = time.monotonic()
        last_out_size = -1
        last_err_size = -1
        while not self._stop_event.is_set():
            run = self.db.get_run(run_id)
            if not run or run["execution_status"] in TERMINAL_EXECUTION_STATUSES:
                break

            log_dir = Path(run["log_dir"])
            exit_path = log_dir / "exit.json"
            if exit_path.is_file():
                # Mark finalizing BEFORE transitioning terminal status so SSE waits for verification events!
                with self._waiters_lock:
                    self._finalizing_runs.add(run_id)
                self._finalize_from_exit_file(run, exit_path)
                break

            # Renew lock lease every 30s while supervisor is alive
            if lock_id and (time.monotonic() - last_renew) >= 30.0:
                self.db.renew_execution_lock(lock_id, run_id, lease_seconds=90)
                last_renew = time.monotonic()

            # Detect abnormal supervisor death (e.g., SIGKILL / OOM on supervisor)
            sup_pid = run.get("supervisor_pid")
            if sup_pid and not _pid_is_alive(sup_pid):
                # Re-check exit.json once to avoid race right as supervisor exits cleanly
                time.sleep(0.05)
                if exit_path.is_file():
                    with self._waiters_lock:
                        self._finalizing_runs.add(run_id)
                    self._finalize_from_exit_file(run, exit_path)
                    break
                self._handle_dead_supervisor(run)
                break

            # Only wake SSE subscribers when stdout/stderr actually grew (eliminates blind 150ms wakeup storms!)
            try:
                cur_out = (log_dir / "stdout.log").stat().st_size
            except OSError:
                cur_out = 0
            try:
                cur_err = (log_dir / "stderr.log").stat().st_size
            except OSError:
                cur_err = 0
            if cur_out != last_out_size or cur_err != last_err_size:
                last_out_size = cur_out
                last_err_size = cur_err
                self.notify_run_update(run_id)

            time.sleep(self._poll_interval)

        # Reap local Popen handle if spawned by this process (avoids zombie supervisor)
        sup_handle = self._spawned_supervisors.pop(run_id, None)
        if sup_handle is not None:
            try:
                sup_handle.wait(timeout=1.0)
            except subprocess.TimeoutExpired:
                sup_handle._child_created = False

        # Clean up spec.json (may contain provider API key env) once terminal
        try:
            run_final = self.db.get_run(run_id)
            if run_final and run_final["execution_status"] in TERMINAL_EXECUTION_STATUSES:
                self.governor.release_slot(f"cp_run:{run_id}")
                spec_p = Path(run_final["log_dir"]) / "spec.json"
                try:
                    if spec_p.exists():
                        spec_p.unlink()
                except OSError:
                    pass
                if self._on_run_finished:
                    try:
                        self._on_run_finished(run_id)
                    except Exception:
                        pass
                if not self._stop_event.is_set():
                    self.dispatch_queued()
        finally:
            self.governor.release_slot(f"cp_run:{run_id}")
            with self._waiters_lock:
                self._finalizing_runs.discard(run_id)
            self.notify_run_update(run_id)
            self._monitors.pop(run_id, None)
            # Evict stale stream waiter conditions to prevent unbounded memory growth
            with self._waiters_lock:
                if len(self._stream_waiters) > 128:
                    self._stream_waiters.pop(run_id, None)

    def _finalize_from_exit_file(self, run: dict[str, Any], exit_path: Path) -> None:
        rid = run["id"]
        try:
            ex = json.loads(exit_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            self.db.transition_run_execution(
                rid,
                ExecutionStatus.FAILED.value,
                fields={"error_family": "interrupted", "error_message": f"Invalid exit.json: {exc}"},
            )
            return

        exit_code = int(ex.get("exit_code", -1))
        cancelled = bool(ex.get("cancelled", False))
        timed_out = bool(ex.get("timed_out", False))
        sig_name = str(ex.get("signal_name") or "")
        duration_ms = ex.get("duration_ms")
        spawn_err = str(ex.get("spawn_error") or "")

        if cancelled:
            target_status = ExecutionStatus.CANCELLED.value
            err_family = "cancelled"
            err_msg = f"Cancelled ({sig_name or 'SIGTERM'})"
        elif timed_out:
            target_status = ExecutionStatus.TIMED_OUT.value
            err_family = "timeout"
            err_msg = f"Timed out after {run['timeout_seconds']}s"
        elif exit_code == 0 and not spawn_err:
            target_status = ExecutionStatus.SUCCEEDED.value
            err_family = None
            err_msg = ""
        else:
            target_status = ExecutionStatus.FAILED.value
            err_family = "execution_error"
            err_msg = spawn_err or f"Exited with code {exit_code}"

        self.db.transition_run_execution(
            rid,
            target_status,
            fields={
                "exit_code": exit_code,
                "signal_name": sig_name,
                "duration_ms": duration_ms,
                "error_family": err_family,
                "error_message": err_msg[:300],
                "finished_at": ex.get("finished_at") or utc_now_iso(),
            },
            event_payload={
                "exit_code": exit_code,
                "signal_name": sig_name,
                "orphan_descendants_cleaned": bool(ex.get("orphan_descendants_cleaned", False)),
                "duration_ms": duration_ms,
            },
        )

    def _handle_dead_supervisor(self, run: dict[str, Any]) -> dict[str, Any]:
        """Handle abnormal supervisor death: verify child_pgid ownership before cleanup (Condition #2)."""
        rid = run["id"]
        current_boot = get_host_boot_id()
        child_pgid = run.get("child_pgid")
        killed_pids: list[int] = []
        pgid_reuse_skipped = False

        if child_pgid and run.get("host_boot_id") == current_boot:
            verified_pids = _find_verified_pgid_members(
                int(child_pgid),
                run_id=rid,
                expected_child_pid=run.get("child_pid"),
                expected_child_sig=run.get("child_start_sig"),
            )
            if verified_pids:
                # Safe to kill ONLY verified members / process group belonging to this run!
                for pid in verified_pids:
                    try:
                        os.kill(pid, signal.SIGTERM)
                    except ProcessLookupError:
                        pass
                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline:
                    if not any(_pid_is_alive(p) for p in verified_pids):
                        break
                    time.sleep(0.05)
                for pid in verified_pids:
                    if _pid_is_alive(pid):
                        try:
                            os.kill(pid, signal.SIGKILL)
                        except ProcessLookupError:
                            pass
                killed_pids = verified_pids
            else:
                # Check if some UNRELATED process is occupying that PGID (PGID reuse guard!)
                try:
                    os.killpg(int(child_pgid), 0)
                    pgid_reuse_skipped = True
                except (ProcessLookupError, PermissionError):
                    pass

        event_info = {
            "reason": "supervisor_died_without_exit_json",
            "orphan_pids_cleaned": killed_pids,
            "pgid_reuse_skipped": pgid_reuse_skipped,
        }
        updated = self.db.transition_run_execution(
            rid,
            ExecutionStatus.INTERRUPTED.value,
            fields={
                "error_family": "interrupted",
                "error_message": "Supervisor terminated abnormally without exit.json",
            },
            event_payload=event_info,
        )
        self.notify_run_update(rid)
        return {"run": updated, **event_info}

    def cancel_run(self, run_id: str) -> dict[str, Any]:
        """Cancel a queued or running run gracefully via Supervisor SIGTERM."""
        run = self.db.get_run(run_id)
        if not run:
            raise ValueError(f"Run not found: {run_id}")
        status = run["execution_status"]
        if status in TERMINAL_EXECUTION_STATUSES:
            return run

        if status == ExecutionStatus.QUEUED.value:
            self._launch_specs.pop(run_id, None)
            updated = self.db.transition_run_execution(
                run_id,
                ExecutionStatus.CANCELLED.value,
                fields={"cancel_requested_at": utc_now_iso(), "error_family": "cancelled", "error_message": "Cancelled while queued"},
            )
            self.notify_run_update(run_id)
            return updated

        now = utc_now_iso()
        with self.db.transaction(check_headroom=DiskHeadroomMode.FINALIZE_OR_CLEANUP) as conn:
            conn.execute(
                "UPDATE runs SET cancel_requested_at = ?, updated_at = ? WHERE id = ?",
                (now, now, run_id),
            )
        self.db.append_run_event(run_id, "lifecycle", {"action": "cancel_requested"})
        self.notify_run_update(run_id)

        sup_pid = run.get("supervisor_pid")
        if (
            sup_pid
            and run.get("host_boot_id") == get_host_boot_id()
            and _pid_is_alive(sup_pid)
            and _sig_matches(run.get("supervisor_start_sig"), get_process_start_sig(int(sup_pid)))
        ):
            # Signal ONLY Supervisor PID (NOT killpg!) so Supervisor executes its SIGTERM handler cleanly
            try:
                os.kill(int(sup_pid), signal.SIGTERM)
            except ProcessLookupError:
                pass
        else:
            # Supervisor already gone -> run dead-supervisor cleanup
            exit_path = Path(run["log_dir"]) / "exit.json"
            if exit_path.is_file():
                self._finalize_from_exit_file(run, exit_path)
            else:
                self._handle_dead_supervisor(run)

        return self.db.get_run(run_id) or run

    def reconcile_on_startup(self) -> dict[str, list[str]]:
        """Boot-safe startup reconciliation: finalize completed, re-attach live, clean dead orphans."""
        report: dict[str, list[str]] = {
            "finalized": [],
            "reattached": [],
            "interrupted": [],
        }
        current_boot = get_host_boot_id()
        active_runs = self._list_non_terminal_active_runs()

        for run in active_runs:
            rid = run["id"]
            log_dir = Path(run["log_dir"])
            exit_path = log_dir / "exit.json"

            # 1) Finished cleanly while server was offline
            if exit_path.is_file():
                self._finalize_from_exit_file(run, exit_path)
                report["finalized"].append(rid)
                continue

            # 2) Different host boot -> impossible for old PID/PGID to belong to this run
            if run.get("host_boot_id") and run["host_boot_id"] != current_boot:
                self.db.transition_run_execution(
                    rid,
                    ExecutionStatus.INTERRUPTED.value,
                    fields={
                        "error_family": "interrupted",
                        "error_message": f"Host rebooted ({run.get('host_boot_id')} -> {current_boot})",
                    },
                    event_payload={"reason": "host_rebooted"},
                )
                report["interrupted"].append(rid)
                continue

            # 3) Live verified supervisor -> re-attach seamlessly (AC-08 & AC-25)
            sup_pid = run.get("supervisor_pid")
            if (
                sup_pid
                and _pid_is_alive(sup_pid)
                and _sig_matches(run.get("supervisor_start_sig"), get_process_start_sig(int(sup_pid)))
            ):
                self.db.append_run_event(
                    rid,
                    "lifecycle",
                    {"action": "reattached_after_restart", "supervisor_pid": sup_pid},
                )
                locks = self.db.list_active_locks(project_id=run["project_id"], feature_id=run.get("feature_id") or "__project__")
                owner_lock = next((l["id"] for l in locks if l["owner_run_id"] == rid), None)
                self._spawn_monitor(rid, owner_lock)
                report["reattached"].append(rid)
                continue

            # 4) Dead supervisor without exit.json -> verified orphan descendant cleanup
            self._handle_dead_supervisor(run)
            report["interrupted"].append(rid)

        return report
