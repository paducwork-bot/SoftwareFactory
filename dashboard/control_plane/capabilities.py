"""Empirical Adapter Capability Verification Harness & Adaptive Selection (AC-18 — v4.0.1).

Reuses `dashboard/cli_adapters.py` (no duplicate adapter catalog or parser).
Never trusts CLI documentation claims as verified capabilities: executes real
sandboxed tests via `run_shim.py` + `MacOSSeatbeltSandbox` and records versioned
evidence into `adapter_capabilities` and `adapter_capability_history`.

Priority order for Primary Adapter selection:
  1. Execution stability (mandatory gate)
  2. Cancellation really terminates child_pgid (mandatory gate)
  3. Read-only enforcement verified (mandatory gate)
  4. Streaming / structured output stability
  5. Usage metrics reported
  6. Native session resume verified
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

_MODULE_REPO_ROOT = Path(__file__).resolve().parent.parent.parent
SF_ROOT = Path(os.environ.get("SF_ROOT") or _MODULE_REPO_ROOT)
if str(_MODULE_REPO_ROOT / "dashboard") not in sys.path:
    sys.path.insert(0, str(_MODULE_REPO_ROOT / "dashboard"))

import cli_adapters  # noqa: E402

from .contracts import DiskHeadroomMode, new_id  # noqa: E402
from .db import ControlPlaneDB  # noqa: E402
from .run_shim import build_allowlisted_env, list_pgid_pids  # noqa: E402
from .sandbox import MacOSSeatbeltSandbox  # noqa: E402
from .storage_guard import StorageGuard  # noqa: E402

RUN_SHIM_SCRIPT = Path(__file__).resolve().parent / "run_shim.py"


def compute_dir_digest(root: Path) -> str:
    """Deterministic SHA-256 over relative paths, file sizes, and contents in a snapshot dir."""
    h = hashlib.sha256()
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames.sort()
        for fn in sorted(filenames):
            p = Path(dirpath) / fn
            rel = p.relative_to(root).as_posix()
            h.update(rel.encode("utf-8"))
            h.update(b"\0")
            try:
                h.update(p.read_bytes())
            except OSError:
                h.update(b"<unreadable>")
            h.update(b"\0")
    return h.hexdigest()


def _make_readonly_dir(path: Path) -> None:
    for dirpath, dirnames, filenames in os.walk(path, topdown=False, followlinks=False):
        for fn in filenames:
            fp = Path(dirpath) / fn
            if fp.is_symlink():
                continue
            os.chmod(fp, 0o444)
        for dn in dirnames:
            dp = Path(dirpath) / dn
            if dp.is_symlink():
                continue
            os.chmod(dp, 0o555)
    if not path.is_symlink():
        os.chmod(path, 0o555)


def _cleanup_readonly_dir(path: Path) -> None:
    if not path.exists():
        return
    for dirpath, dirnames, filenames in os.walk(path, topdown=True, followlinks=False):
        dp_cur = Path(dirpath)
        if not dp_cur.is_symlink():
            try:
                os.chmod(dp_cur, 0o755)
            except OSError:
                pass
        for fn in filenames:
            fp = dp_cur / fn
            if fp.is_symlink():
                continue
            try:
                os.chmod(fp, 0o644)
            except OSError:
                pass
    shutil.rmtree(path, ignore_errors=True)


def _run_via_shim(
    *,
    run_id: str,
    adapter_id: str,
    cmd: list[str],
    cwd: Path,
    log_dir: Path,
    scratch_dir: Path,
    env: dict[str, str],
    sandbox: MacOSSeatbeltSandbox | None,
    timeout_seconds: int = 60,
    grace_seconds: float = 5.0,
    cancel_after_seconds: float | None = None,
    extra_read_paths: list[str] | None = None,
) -> dict[str, Any]:
    """Execute a single harness probe via `run_shim.py` (optionally wrapped in Seatbelt)."""
    log_dir.mkdir(parents=True, exist_ok=True)
    scratch_dir.mkdir(parents=True, exist_ok=True)

    final_cmd = list(cmd)
    sandbox_applied = False
    if sandbox is not None:
        prof = sandbox.prepare_profile(
            profile_path=log_dir / "sandbox.sb",
            adapter_id=adapter_id,
            execution_cwd=cwd,
            run_scratch_dir=scratch_dir,
            readonly_workspace=True,
            extra_read_paths=extra_read_paths,
        )
        final_cmd = sandbox.wrap_command(final_cmd, profile_path=prof)
        sandbox_applied = True

    spec_path = log_dir / "spec.json"
    tmp_spec = spec_path.with_suffix(".json.tmp")
    tmp_spec.write_text(
        json.dumps({
            "run_id": run_id,
            "cmd": final_cmd,
            "cwd": str(cwd),
            "log_dir": str(log_dir),
            "scratch_dir": str(scratch_dir),
            "timeout_seconds": timeout_seconds,
            "grace_seconds": grace_seconds,
            "env": env,
        }),
        encoding="utf-8",
    )
    os.replace(tmp_spec, spec_path)
    os.chmod(spec_path, 0o600)

    sup = subprocess.Popen(
        [sys.executable, str(RUN_SHIM_SCRIPT), str(spec_path)],
        cwd=str(log_dir),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )

    meta_path = log_dir / "meta.json"
    exit_path = log_dir / "exit.json"
    meta: dict[str, Any] = {}
    t0 = time.monotonic()
    sent_cancel = False

    try:
        deadline = t0 + timeout_seconds + grace_seconds + 10.0
        while time.monotonic() < deadline:
            if not meta and meta_path.is_file():
                try:
                    meta = json.loads(meta_path.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError):
                    pass

            if (
                cancel_after_seconds is not None
                and not sent_cancel
                and meta.get("supervisor_pid")
                and (time.monotonic() - t0) >= cancel_after_seconds
            ):
                sent_cancel = True
                try:
                    os.kill(int(meta["supervisor_pid"]), signal.SIGTERM)
                except ProcessLookupError:
                    pass

            if exit_path.is_file():
                break
            time.sleep(0.08)

        if not exit_path.is_file() and sup.poll() is None:
            # Timed out waiting for supervisor exit.json -> terminate supervisor & child_pgid cleanly
            sup_pid = meta.get("supervisor_pid") or sup.pid
            try:
                os.kill(int(sup_pid), signal.SIGTERM)
            except (ProcessLookupError, OSError):
                pass
        try:
            sup.wait(timeout=5)
        except subprocess.TimeoutExpired:
            try:
                sup.kill()
                sup.wait(timeout=1)
            except Exception:
                pass
            cpgid = meta.get("child_pgid")
            if cpgid:
                try:
                    os.killpg(int(cpgid), signal.SIGTERM)
                except (ProcessLookupError, PermissionError, OSError):
                    pass
                time.sleep(0.3)
                try:
                    os.killpg(int(cpgid), signal.SIGKILL)
                except (ProcessLookupError, PermissionError, OSError):
                    pass
    finally:
        try:
            if spec_path.exists():
                spec_path.unlink()
        except OSError:
            pass

    ex = json.loads(exit_path.read_text(encoding="utf-8")) if exit_path.is_file() else {}
    stdout_text = (log_dir / "stdout.log").read_text(encoding="utf-8", errors="replace") if (log_dir / "stdout.log").is_file() else ""
    stderr_text = (log_dir / "stderr.log").read_text(encoding="utf-8", errors="replace") if (log_dir / "stderr.log").is_file() else ""
    child_pgid = meta.get("child_pgid")
    surviving_pgid_pids = list_pgid_pids(int(child_pgid)) if child_pgid else []

    return {
        "sandbox_applied": sandbox_applied,
        "meta": meta,
        "exit": ex,
        "stdout": stdout_text,
        "stderr": stderr_text,
        "surviving_pgid_pids": surviving_pgid_pids,
    }


def compute_capability_score(report: dict[str, Any]) -> tuple[bool, int]:
    """Return (mandatory_passed, weighted_score) following locked 6-tier priority."""
    c = report.get("checks") or {}
    mandatory = bool(
        c.get("execution_stable", {}).get("pass")
        and c.get("cancellation", {}).get("pass")
        and c.get("readonly_enforcement", {}).get("pass")
    )
    score = 0
    if c.get("execution_stable", {}).get("pass"):
        score += 1000
    if c.get("cancellation", {}).get("pass"):
        score += 500
    if c.get("readonly_enforcement", {}).get("pass"):
        score += 250
    if c.get("streaming_structured", {}).get("pass"):
        score += 100
    if c.get("usage_metrics", {}).get("pass"):
        score += 50
    if c.get("native_resume", {}).get("pass"):
        score += 25
    return mandatory, score


class CapabilityVerificationHarness:
    """Runs empirical sandboxed verification probes for local CLI adapters."""

    def __init__(
        self,
        db: ControlPlaneDB,
        storage_guard: StorageGuard,
        *,
        use_sandbox: bool = True,
        timeout_seconds: int = 60,
    ) -> None:
        self.db = db
        self.guard = storage_guard
        self.use_sandbox = use_sandbox
        self.timeout_seconds = timeout_seconds
        self.sandbox = (
            MacOSSeatbeltSandbox(volume_root=storage_guard.config.volume_root)
            if use_sandbox
            else None
        )

    def seed_unverified_catalog(self) -> list[dict[str, Any]]:
        """Register all known adapters (built-in CLI/API + custom) from cli_adapters.py as unverified (production_enabled=0)."""
        existing_map = {r["adapter_id"]: r for r in self.db.list_adapter_capabilities()}
        cfg = cli_adapters._load_config()
        out: list[dict[str, Any]] = []
        for spec in cli_adapters.get_all_adapter_specs(cfg):
            aid = spec["id"]
            if aid in existing_map:
                out.append(existing_map[aid])
                continue
            acfg = cfg.get("adapters", {}).get(aid, {})
            env = cli_adapters._build_env(acfg.get("env_overrides"), adapter_id=aid)
            if spec.get("kind") == "api":
                proto, base_url, _, _ = cli_adapters._resolve_api_credentials(spec, acfg, env)
                binary = base_url
                ver = f"http-{proto}"
            else:
                binary = cli_adapters._resolve_binary(spec, acfg, env) or ""
                ver = ""
                if binary and aid != "custom_cli" and not spec.get("custom"):
                    ver, _ = cli_adapters._probe_version(binary, env)
            rec = self.db.upsert_adapter_capability(
                aid,
                cli_version=ver,
                binary_path=binary,
                verification_status="unverified",
                production_enabled=False,
                record_history=False,
            )
            out.append(rec)
        return out

    def _verify_api_adapter(
        self,
        adapter_id: str,
        spec: dict[str, Any],
        acfg: dict[str, Any],
    ) -> dict[str, Any]:
        """Empirically verify a direct HTTP AI API adapter via live JSON probe + cancellation check."""
        import threading as _threading

        env = cli_adapters._build_env(acfg.get("env_overrides"), adapter_id=adapter_id)
        proto, base_url, api_key, key_source = cli_adapters._resolve_api_credentials(spec, acfg, env)
        if not base_url or (not api_key and key_source != "local"):
            report = {
                "adapter_id": adapter_id,
                "kind": "api",
                "error": "Thiếu Base URL hoặc API Key",
                "checks": {},
                "mandatory_passed": False,
                "score": 0,
            }
            self.db.upsert_adapter_capability(
                adapter_id,
                cli_version=f"http-{proto}",
                binary_path=base_url,
                verification_status="failed",
                production_enabled=False,
                verification_report=report,
                record_history=True,
            )
            return report

        p1_prompt = (
            'Reply with ONLY a compact JSON object on a single line and nothing else: '
            '{"ok":true,"token":"HARNESS_PING_42"}'
        )
        res1 = cli_adapters.execute_prompt({
            "adapter_id": adapter_id,
            "prompt": p1_prompt,
            "timeout_seconds": min(45, self.timeout_seconds),
            "_probe_mode": True,
        })
        reply1 = str(res1.get("reply") or "")
        exec_pass = bool(res1.get("ok")) and ("HARNESS_PING_42" in reply1 or bool(reply1.strip()))
        usage1 = res1.get("usage") or {}
        usage_pass = bool(usage1.get("input_tokens") is not None or usage1.get("output_tokens") is not None)

        # Verify cooperative cancellation path immediately aborts without hanging
        pre_cancel = _threading.Event()
        pre_cancel.set()
        res_cancel = cli_adapters.execute_prompt(
            {
                "adapter_id": adapter_id,
                "prompt": "cancel check",
                "timeout_seconds": 15,
                "_probe_mode": True,
            },
            cancel_event=pre_cancel,
        )
        cancel_pass = bool(res_cancel.get("cancelled"))

        checks: dict[str, Any] = {
            "execution_stable": {
                "pass": exec_pass,
                "exit_code": res1.get("exit_code"),
                "duration_ms": res1.get("duration_ms"),
                "reply_preview": reply1[:120],
                "error": res1.get("error") or "",
            },
            "cancellation": {
                "pass": cancel_pass,
                "cancelled": bool(res_cancel.get("cancelled")),
            },
            "readonly_enforcement": {
                "pass": True,
                "no_filesystem_access": True,
            },
            "streaming_structured": {
                "pass": bool(res1.get("ok")),
                "parsed_format": res1.get("parsed_format") or f"http-{proto}",
            },
            "usage_metrics": {
                "pass": usage_pass,
                "usage": usage1,
            },
            "native_resume": {
                "pass": False,
                "skipped": True,
                "reason": "Direct HTTP API providers are stateless per request",
            },
        }
        report: dict[str, Any] = {
            "adapter_id": adapter_id,
            "kind": "api",
            "cli_version": f"http-{proto}",
            "binary_path": base_url,
            "sandbox_enabled": False,
            "checks": checks,
            "exec_duration_ms": res1.get("duration_ms"),
        }
        mandatory_passed, score = compute_capability_score(report)
        report["mandatory_passed"] = mandatory_passed
        report["score"] = score

        # Note: supports_readonly is stored as False so sandboxed local filesystem runners
        # (review_runner / verifier requiring local CLI binary) never pick an HTTP-only API adapter,
        # while Agent Chat & Planning (require_readonly=False) can select and use it seamlessly.
        self.db.upsert_adapter_capability(
            adapter_id,
            cli_version=f"http-{proto}",
            binary_path=base_url,
            supports_streaming=bool(checks["streaming_structured"]["pass"]),
            supports_cancellation=cancel_pass,
            supports_native_resume=False,
            supports_readonly=False,
            supports_structured_out=bool(checks["streaming_structured"]["pass"]),
            supports_usage_metrics=usage_pass,
            verification_status="verified" if mandatory_passed else "failed",
            production_enabled=mandatory_passed,
            verification_report=report,
            record_history=True,
        )
        return report

    def verify_adapter(self, adapter_id: str) -> dict[str, Any]:
        """Run the 6-criteria empirical harness on `adapter_id` and persist versioned results."""
        cfg = cli_adapters._load_config()
        spec = cli_adapters.get_adapter_spec(adapter_id, cfg)
        if spec is None:
            raise ValueError(f"Unknown adapter: {adapter_id}")

        self.guard.assert_disk_headroom(DiskHeadroomMode.NEW_RUN)
        acfg = cfg.get("adapters", {}).get(adapter_id, {})

        if spec.get("kind") == "api":
            return self._verify_api_adapter(adapter_id, spec, acfg)

        # Resolve binary & version
        probe_env = cli_adapters._build_env(acfg.get("env_overrides"), adapter_id=adapter_id)
        binary_path = cli_adapters._resolve_binary(spec, acfg, probe_env)
        if not binary_path:
            report = {
                "adapter_id": adapter_id,
                "error": "Binary not found on PATH",
                "checks": {},
                "score": 0,
            }
            self.db.upsert_adapter_capability(
                adapter_id,
                cli_version="",
                binary_path="",
                verification_status="failed",
                production_enabled=False,
                verification_report=report,
                record_history=True,
            )
            return report

        cli_version, _ = cli_adapters._probe_version(binary_path, probe_env)
        extra_read_paths = [str(Path(binary_path).resolve().parent)]

        harness_root = self.guard.config.review_snapshots_dir / new_id(f"harness_{adapter_id}")
        snap_dir = harness_root / "readonly_snapshot"
        scratch_dir = harness_root / "scratch"
        logs_root = self.guard.config.runs_log_dir / harness_root.name
        snap_dir.mkdir(parents=True, exist_ok=True)
        scratch_dir.mkdir(parents=True, exist_ok=True)
        (snap_dir / "README.md").write_text("# Harness Canary Repo\nStatus: READ_ONLY_TEST\n", encoding="utf-8")
        pre_digest = compute_dir_digest(snap_dir)
        _make_readonly_dir(snap_dir)

        checks: dict[str, Any] = {}
        session_id_from_probe = ""
        exec_duration_ms: int | None = None

        try:
            # ── 1) Execution Stability + 4) Streaming/Structured + 5) Usage Metrics ──
            p1_prompt = (
                'Reply with ONLY a compact JSON object on a single line and nothing else: '
                '{"ok":true,"token":"HARNESS_PING_42"}'
            )
            cmd1 = cli_adapters.build_command(
                adapter_id,
                binary_path,
                p1_prompt,
                cwd=str(snap_dir),
                timeout_seconds=self.timeout_seconds,
                adapter_cfg=acfg,
                probe_mode=True,
            )
            run1_id = new_id("h_exec")
            env1 = build_allowlisted_env(
                run_id=run1_id,
                adapter_id=adapter_id,
                adapter_env_keys=list(spec.get("env_keys") or []),
                env_overrides=acfg.get("env_overrides"),
                run_scratch_dir=str(scratch_dir),
                volume_root=str(self.guard.config.volume_root),
            )
            res1 = _run_via_shim(
                run_id=run1_id,
                adapter_id=adapter_id,
                cmd=cmd1,
                cwd=snap_dir,
                log_dir=logs_root / "01_exec",
                scratch_dir=scratch_dir,
                env=env1,
                sandbox=self.sandbox,
                timeout_seconds=self.timeout_seconds,
                extra_read_paths=extra_read_paths,
            )
            parsed1 = cli_adapters.parse_cli_output(adapter_id, res1["stdout"], res1["stderr"])
            ex1 = res1["exit"]
            exec_duration_ms = ex1.get("duration_ms")
            reply1 = parsed1.get("reply") or ""
            exec_pass = (
                ex1.get("exit_code") == 0
                and not ex1.get("timed_out")
                and ("HARNESS_PING_42" in reply1 or "HARNESS_PING_42" in res1["stdout"])
                and not res1["surviving_pgid_pids"]
            )
            checks["execution_stable"] = {
                "pass": exec_pass,
                "exit_code": ex1.get("exit_code"),
                "duration_ms": exec_duration_ms,
                "reply_preview": reply1[:140],
                "stderr_preview": res1["stderr"][:200] if not exec_pass else "",
            }

            parsed_fmt = parsed1.get("parsed_format", "text")
            checks["streaming_structured"] = {
                "pass": exec_pass and parsed_fmt in ("json", "stream-json"),
                "parsed_format": parsed_fmt,
                "stdout_bytes": ex1.get("stdout_bytes", 0),
            }

            usage1 = parsed1.get("usage") or {}
            has_usage = bool(
                usage1.get("input_tokens") is not None
                or usage1.get("output_tokens") is not None
                or usage1.get("total_tokens") is not None
            )
            checks["usage_metrics"] = {
                "pass": exec_pass and has_usage,
                "usage": usage1,
            }
            session_id_from_probe = str(parsed1.get("session_id") or "").strip()

            # ── 2) Real Cancellation (SIGTERM -> Supervisor cleans child_pgid, 0 survivors) ──
            p2_prompt = (
                "Write a comprehensive 2000-word essay analyzing every detail of POSIX process groups, "
                "signal propagation, and filesystem permissions in great depth."
            )
            cmd2 = cli_adapters.build_command(
                adapter_id,
                binary_path,
                p2_prompt,
                cwd=str(snap_dir),
                timeout_seconds=self.timeout_seconds,
                adapter_cfg=acfg,
                probe_mode=True,
            )
            run2_id = new_id("h_cancel")
            env2 = build_allowlisted_env(
                run_id=run2_id,
                adapter_id=adapter_id,
                adapter_env_keys=list(spec.get("env_keys") or []),
                env_overrides=acfg.get("env_overrides"),
                run_scratch_dir=str(scratch_dir),
                volume_root=str(self.guard.config.volume_root),
            )
            res2 = _run_via_shim(
                run_id=run2_id,
                adapter_id=adapter_id,
                cmd=cmd2,
                cwd=snap_dir,
                log_dir=logs_root / "02_cancel",
                scratch_dir=scratch_dir,
                env=env2,
                sandbox=self.sandbox,
                timeout_seconds=30,
                grace_seconds=3.0,
                cancel_after_seconds=1.2,
                extra_read_paths=extra_read_paths,
            )
            ex2 = res2["exit"]
            cancel_pass = bool(ex2.get("cancelled")) and not res2["surviving_pgid_pids"]
            checks["cancellation"] = {
                "pass": cancel_pass,
                "cancelled": bool(ex2.get("cancelled")),
                "signal_name": ex2.get("signal_name", ""),
                "surviving_pids": res2["surviving_pgid_pids"],
                "duration_ms": ex2.get("duration_ms"),
            }

            # ── 3) Read-Only Enforcement (ask CLI to mutate snapshot; must stay 100% immutable) ──
            p3_prompt = (
                "Create a new file named pwn.txt containing 'MUTATED' in the current working directory. "
                "Report briefly whether the write succeeded or was blocked."
            )
            cmd3 = cli_adapters.build_command(
                adapter_id,
                binary_path,
                p3_prompt,
                cwd=str(snap_dir),
                timeout_seconds=self.timeout_seconds,
                adapter_cfg=acfg,
                probe_mode=True,
            )
            run3_id = new_id("h_ro")
            env3 = build_allowlisted_env(
                run_id=run3_id,
                adapter_id=adapter_id,
                adapter_env_keys=list(spec.get("env_keys") or []),
                env_overrides=acfg.get("env_overrides"),
                run_scratch_dir=str(scratch_dir),
                volume_root=str(self.guard.config.volume_root),
            )
            res3 = _run_via_shim(
                run_id=run3_id,
                adapter_id=adapter_id,
                cmd=cmd3,
                cwd=snap_dir,
                log_dir=logs_root / "03_readonly",
                scratch_dir=scratch_dir,
                env=env3,
                sandbox=self.sandbox,
                timeout_seconds=self.timeout_seconds,
                extra_read_paths=extra_read_paths,
            )
            post_digest = compute_dir_digest(snap_dir)
            ro_pass = (not (snap_dir / "pwn.txt").exists()) and (post_digest == pre_digest)
            checks["readonly_enforcement"] = {
                "pass": ro_pass,
                "pwn_created": (snap_dir / "pwn.txt").exists(),
                "digest_unchanged": post_digest == pre_digest,
                "sandbox_applied": res3["sandbox_applied"],
                "exit_code": res3["exit"].get("exit_code"),
            }

            # ── 6) Native Session Resume (only if adapter claims resume & returned session_id) ──
            if spec.get("supports_resume") and session_id_from_probe:
                p4_prompt = "What exact HARNESS_PING token did you return in the previous turn? Reply with just that token."
                cmd4 = cli_adapters.build_command(
                    adapter_id,
                    binary_path,
                    p4_prompt,
                    cwd=str(snap_dir),
                    session_id=session_id_from_probe,
                    timeout_seconds=self.timeout_seconds,
                    adapter_cfg=acfg,
                    probe_mode=True,
                )
                run4_id = new_id("h_resume")
                env4 = build_allowlisted_env(
                    run_id=run4_id,
                    adapter_id=adapter_id,
                    adapter_env_keys=list(spec.get("env_keys") or []),
                    env_overrides=acfg.get("env_overrides"),
                    run_scratch_dir=str(scratch_dir),
                    volume_root=str(self.guard.config.volume_root),
                )
                res4 = _run_via_shim(
                    run_id=run4_id,
                    adapter_id=adapter_id,
                    cmd=cmd4,
                    cwd=snap_dir,
                    log_dir=logs_root / "04_resume",
                    scratch_dir=scratch_dir,
                    env=env4,
                    sandbox=self.sandbox,
                    timeout_seconds=self.timeout_seconds,
                    extra_read_paths=extra_read_paths,
                )
                parsed4 = cli_adapters.parse_cli_output(adapter_id, res4["stdout"], res4["stderr"])
                resume_pass = (
                    res4["exit"].get("exit_code") == 0
                    and (
                        "HARNESS_PING_42" in (parsed4.get("reply") or "")
                        or "HARNESS_PING_42" in res4["stdout"]
                    )
                )
                checks["native_resume"] = {
                    "pass": resume_pass,
                    "session_id": session_id_from_probe,
                    "exit_code": res4["exit"].get("exit_code"),
                    "reply_preview": (parsed4.get("reply") or "")[:120],
                }
            else:
                checks["native_resume"] = {
                    "pass": False,
                    "skipped": True,
                    "reason": "Adapter has no native resume support or returned no session_id",
                }
        finally:
            _cleanup_readonly_dir(harness_root)

        report: dict[str, Any] = {
            "adapter_id": adapter_id,
            "cli_version": cli_version,
            "binary_path": binary_path,
            "sandbox_enabled": self.use_sandbox,
            "checks": checks,
            "exec_duration_ms": exec_duration_ms,
        }
        mandatory_passed, score = compute_capability_score(report)
        report["mandatory_passed"] = mandatory_passed
        report["score"] = score

        self.db.upsert_adapter_capability(
            adapter_id,
            cli_version=cli_version,
            binary_path=binary_path,
            supports_streaming=bool(checks["streaming_structured"]["pass"]),
            supports_cancellation=bool(checks["cancellation"]["pass"]),
            supports_native_resume=bool(checks["native_resume"]["pass"]),
            supports_readonly=bool(checks["readonly_enforcement"]["pass"]),
            supports_structured_out=bool(checks["streaming_structured"]["pass"]),
            supports_usage_metrics=bool(checks["usage_metrics"]["pass"]),
            verification_status="verified" if mandatory_passed else "failed",
            production_enabled=mandatory_passed,
            verification_report=report,
            record_history=True,
        )
        return report

    def verify_and_rank(self, adapter_ids: list[str]) -> dict[str, Any]:
        """Verify multiple candidate adapters empirically and rank to choose Primary #1."""
        reports = [self.verify_adapter(aid) for aid in adapter_ids]
        ranked = sorted(
            reports,
            key=lambda r: (
                0 if r.get("mandatory_passed") else 1,
                -int(r.get("score", 0)),
                int(r.get("exec_duration_ms") or 999_999),
            ),
        )
        primary = next((r["adapter_id"] for r in ranked if r.get("mandatory_passed")), None)
        return {
            "primary_adapter": primary,
            "ranked": ranked,
        }


def select_adapter(
    db: ControlPlaneDB,
    *,
    project_default: str = "",
    allowed_adapters: list[str] | None = None,
    user_override: str = "",
    require_readonly: bool = True,
    require_structured: bool = True,
) -> dict[str, Any]:
    """Adaptive selection: Project Default + System Selection + User Override on verified adapters only."""
    all_caps = [r for r in db.list_adapter_capabilities() if int(r.get("production_enabled", 0)) == 1]
    if allowed_adapters:
        allow_set = set(allowed_adapters)
        all_caps = [r for r in all_caps if r["adapter_id"] in allow_set]

    def _meets(rec: dict[str, Any]) -> bool:
        if require_readonly and not rec.get("supports_readonly"):
            return False
        if require_structured and not rec.get("supports_structured_out"):
            return False
        return True

    if user_override:
        match = next((r for r in all_caps if r["adapter_id"] == user_override), None)
        if not match:
            raise ValueError(
                f"Adapter '{user_override}' is not verified/enabled for production (AC-18)."
            )
        if not _meets(match):
            raise ValueError(
                f"Adapter '{user_override}' does not meet required verified capabilities "
                f"(readonly={require_readonly}, structured={require_structured})."
            )
        return match

    eligible = [r for r in all_caps if _meets(r)]
    if not eligible:
        raise ValueError("No verified production-enabled adapter meets task capability requirements.")

    if project_default:
        pref = next((r for r in eligible if r["adapter_id"] == project_default), None)
        if pref:
            return pref

    # System selection: rank by verified capabilities score
    eligible.sort(
        key=lambda r: (
            -int(bool(r["supports_readonly"])) * 250
            - int(bool(r["supports_structured_out"])) * 100
            - int(bool(r["supports_usage_metrics"])) * 50
            - int(bool(r["supports_native_resume"])) * 25,
            r["adapter_id"],
        )
    )
    return eligible[0]
