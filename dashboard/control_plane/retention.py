"""Phase 3 Layered Storage Retention Engine (AC-19 — v4.0.1).

Enforces strict separation between disposable raw execution outputs and durable audit/KPI history:
  - Layer 1 (Raw logs on WD_BLACK/System/Logs/sf-runs/<run_id>/): deletes `stdout.log` and
    `stderr.log` past per-project `raw_logs_days` TTL (default 21d) & caps oversized logs (>20MB)
    on terminal runs.
  - Layer 2 (Prompt Text TTL): sets `run_replay_snapshots.rendered_prompt_redacted = NULL`
    past `prompt_expires_at` (default 30d), preserving `prompt_sha256`, `injected_context_refs`,
    and all reproducibility provenance forever!
  - Layer 3 (Resource Telemetry): ensures daily rollups exist in `resource_daily_aggregates`,
    then prunes detailed `resource_snapshots` older than `resource_raw_days` (default 14d).
  - Layer 4 (Orphan Worktrees): sweeps stale worktree directories not tied to active or
    `awaiting_approval` runs when `auto_cleanup_worktree` is enabled.
  - NEVER deletes `runs`, `run_events`, `verification_results`, `approvals`,
    `feature_deliveries`, `conversations`, or `chat_messages`!
"""

from __future__ import annotations

import os
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

from .contracts import DiskHeadroomMode, TERMINAL_EXECUTION_STATUSES, utc_now_iso
from .db import ControlPlaneDB
from .governance_store import DEFAULT_RETENTION_POLICY, GovernanceStore
from .storage_guard import StorageGuard
from .worktree_manager import WorktreeManager

MAX_RAW_LOG_BYTES_PER_FILE = 20 * 1024 * 1024  # 20 MiB cap per log file on terminal runs


def _parse_iso(ts: str | None) -> datetime | None:
    if not ts:
        return None
    s = ts.strip().replace("Z", "+00:00")
    try:
        return datetime.fromisoformat(s)
    except ValueError:
        return None


def _iso_cutoff(now_dt: datetime, days: int) -> str:
    return (now_dt - timedelta(days=max(0, int(days)))).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


class RetentionManager:
    """Executes layered retention on WD_BLACK without ever losing durable audit/KPI/chat records."""

    def __init__(
        self,
        db: ControlPlaneDB,
        storage_guard: StorageGuard,
        gov_store: GovernanceStore,
        worktree_mgr: WorktreeManager,
        *,
        deferred_exporter: Callable[..., dict[str, Any]] | None = None,
        deferred_quota_per_project: int = 20,
    ) -> None:
        self.db = db
        self.guard = storage_guard
        self.gov = gov_store
        self.wt = worktree_mgr
        self.deferred_exporter = deferred_exporter
        self.deferred_quota_per_project = max(1, int(deferred_quota_per_project or 20))

    def run_retention(
        self,
        *,
        project_id: str | None = None,
        now_iso: str | None = None,
        dry_run: bool = False,
        min_worktree_age_seconds: float | None = None,
    ) -> dict[str, Any]:
        """Execute layered retention across raw logs, expired prompts, resource telemetry, and worktrees."""
        self.guard.assert_disk_headroom(DiskHeadroomMode.FINALIZE_OR_CLEANUP)
        now_dt = _parse_iso(now_iso) or datetime.now(timezone.utc)
        now_str = now_dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ")

        # Load per-project retention policies
        policies_by_proj: dict[str, dict[str, Any]] = {}
        with self.db.connection() as conn:
            projs = conn.execute(
                "SELECT project_id FROM projects_ref" + (" WHERE project_id = ?" if project_id else ""),
                (project_id,) if project_id else (),
            ).fetchall()
        for row in projs:
            pid = row["project_id"]
            pol = self.gov.get_or_create_project_policy(pid)
            policies_by_proj[pid] = {**DEFAULT_RETENTION_POLICY, **(pol.get("retention_policy") or {})}

        deleted_log_files: list[str] = []
        truncated_log_files: list[str] = []
        freed_bytes = 0

        # ── Layer 1: Raw stdout.log / stderr.log TTL + 20MB cap on terminal runs ──
        with self.db.connection() as conn:
            q = "SELECT id, project_id, execution_status, log_dir, finished_at, created_at FROM runs"
            params: list[Any] = []
            if project_id:
                q += " WHERE project_id = ?"
                params.append(project_id)
            run_rows = [dict(r) for r in conn.execute(q, params).fetchall()]

        for r in run_rows:
            if r["execution_status"] not in TERMINAL_EXECUTION_STATUSES:
                continue
            rpol = policies_by_proj.get(r["project_id"], DEFAULT_RETENTION_POLICY)
            raw_days = int(rpol.get("raw_logs_days", 21))
            cutoff = _iso_cutoff(now_dt, raw_days)
            ts_ref = r.get("finished_at") or r.get("created_at") or ""
            raw_log_dir = str(r.get("log_dir") or "").strip()
            if not raw_log_dir:
                continue
            log_dir = Path(raw_log_dir)
            if not log_dir.is_dir():
                continue

            # Ensure log_dir stays strictly inside runs_log_dir on WD_BLACK before unlinking anything
            try:
                log_dir_resolved = log_dir.resolve()
                runs_log_root = self.guard.config.runs_log_dir.resolve()
                log_dir_resolved.relative_to(runs_log_root)
                if log_dir_resolved == runs_log_root:
                    continue
                self.guard.assert_volume_identity(log_dir_resolved, require_writable=True)
            except Exception:
                continue

            is_expired = bool(ts_ref and ts_ref < cutoff)
            for fname in ("stdout.log", "stderr.log"):
                fp = log_dir / fname
                if not fp.is_file():
                    continue
                size = fp.stat().st_size
                if is_expired:
                    deleted_log_files.append(str(fp))
                    freed_bytes += size
                    if not dry_run:
                        fp.unlink(missing_ok=True)
                elif size > MAX_RAW_LOG_BYTES_PER_FILE:
                    truncated_log_files.append(str(fp))
                    freed_bytes += size - MAX_RAW_LOG_BYTES_PER_FILE
                    if not dry_run:
                        # Streaming tail copy + atomic replace (prevents OOM on multi-GB logs!)
                        tmp_fp = fp.with_suffix(fp.suffix + f".trim.{os.getpid()}")
                        try:
                            with open(fp, "rb") as src_f, open(tmp_fp, "wb") as dst_f:
                                src_f.seek(max(0, size - MAX_RAW_LOG_BYTES_PER_FILE))
                                while True:
                                    buf = src_f.read(256 * 1024)
                                    if not buf:
                                        break
                                    dst_f.write(buf)
                            os.replace(tmp_fp, fp)
                        finally:
                            if tmp_fp.exists():
                                tmp_fp.unlink(missing_ok=True)

        # ── Layer 2: Null expired rendered_prompt_redacted (preserve sha256 + provenance!) ──
        expired_prompts_nulled = 0
        with self.db.transaction(check_headroom=DiskHeadroomMode.FINALIZE_OR_CLEANUP) as conn:
            if project_id:
                rows_p = conn.execute(
                    """
                    SELECT s.run_id FROM run_replay_snapshots s
                      JOIN runs r ON r.id = s.run_id
                     WHERE r.project_id = ?
                       AND s.rendered_prompt_redacted IS NOT NULL
                       AND s.prompt_expires_at IS NOT NULL
                       AND s.prompt_expires_at < ?
                    """,
                    (project_id, now_str),
                ).fetchall()
            else:
                rows_p = conn.execute(
                    """
                    SELECT run_id FROM run_replay_snapshots
                     WHERE rendered_prompt_redacted IS NOT NULL
                       AND prompt_expires_at IS NOT NULL
                       AND prompt_expires_at < ?
                    """,
                    (now_str,),
                ).fetchall()
            expired_prompts_nulled = len(rows_p)
            if not dry_run and rows_p:
                rids = [x["run_id"] for x in rows_p]
                for i in range(0, len(rids), 400):
                    chunk = rids[i : i + 400]
                    ph = ",".join("?" for _ in chunk)
                    conn.execute(
                        f"UPDATE run_replay_snapshots SET rendered_prompt_redacted = NULL WHERE run_id IN ({ph})",
                        chunk,
                    )

        # ── Layer 3: Roll up & prune detailed resource_snapshots older than resource_raw_days ──
        # Floor cutoff to UTC midnight so a partial day's snapshots are never split across rollups!
        res_days = min(
            (int(p.get("resource_raw_days", 14)) for p in policies_by_proj.values()),
            default=14,
        )
        res_cutoff_dt = (now_dt - timedelta(days=max(0, int(res_days)))).replace(
            hour=0, minute=0, second=0, microsecond=0
        )
        res_cutoff = res_cutoff_dt.strftime("%Y-%m-%dT00:00:00.000000Z")
        pruned_resource_snapshots = 0
        with self.db.transaction(check_headroom=DiskHeadroomMode.FINALIZE_OR_CLEANUP) as conn:
            old_days = [
                r["day_utc"]
                for r in conn.execute(
                    "SELECT DISTINCT substr(captured_at, 1, 10) AS day_utc FROM resource_snapshots WHERE captured_at < ?",
                    (res_cutoff,),
                ).fetchall()
            ]
            for d_utc in old_days:
                self.db._rollup_day_in_txn(conn, d_utc, now_str)
            cnt_row = conn.execute(
                "SELECT COUNT(*) AS c FROM resource_snapshots WHERE captured_at < ?",
                (res_cutoff,),
            ).fetchone()
            pruned_resource_snapshots = int(cnt_row["c"] or 0)
            if not dry_run and pruned_resource_snapshots > 0:
                conn.execute("DELETE FROM resource_snapshots WHERE captured_at < ?", (res_cutoff,))

        # ── Layer 4: Sweep orphaned worktrees (honoring project_id & auto_cleanup_worktree policy) ──
        cleaned_worktrees: list[str] = []
        exported_deferred: list[dict[str, Any]] = []
        if not dry_run:
            # P1.4: Controlled export of TTL/quota-expired `deferred_clean_merge` items BEFORE orphan sweep.
            # If export fails (or no exporter is wired), keep the worktree intact as protected.
            if self.deferred_exporter is not None:
                try:
                    with self.db.connection() as conn:
                        d_clauses = ["status = 'deferred_clean_merge'"]
                        d_params: list[Any] = []
                        if project_id:
                            d_clauses.append("project_id = ?")
                            d_params.append(project_id)
                        deferred_rows = [
                            dict(r)
                            for r in conn.execute(
                                f"""
                                SELECT id, project_id, deferred_at, updated_at, deferred_ttl_seconds
                                  FROM work_items
                                 WHERE {' AND '.join(d_clauses)}
                                 ORDER BY COALESCE(deferred_at, updated_at) ASC
                                """,
                                d_params,
                            ).fetchall()
                        ]
                except Exception:
                    deferred_rows = []
                by_proj: dict[str, list[dict[str, Any]]] = {}
                for dr in deferred_rows:
                    by_proj.setdefault(str(dr["project_id"]), []).append(dr)
                for pid, items in by_proj.items():
                    pol = policies_by_proj.get(pid) or {}
                    quota = max(1, int(pol.get("deferred_merge_quota") or self.deferred_quota_per_project))
                    remaining = list(items)
                    for idx, dr in enumerate(items):
                        d_dt = _parse_iso(dr.get("deferred_at") or dr.get("updated_at"))
                        ttl = max(600, int(dr.get("deferred_ttl_seconds") or 86400))
                        age_sec = (now_dt - d_dt).total_seconds() if d_dt else 0.0
                        reason = ""
                        if age_sec > ttl:
                            reason = "ttl_exceeded"
                        elif len(remaining) > quota:
                            reason = "quota_exceeded"
                        if not reason:
                            continue
                        try:
                            exp_res = self.deferred_exporter(str(dr["id"]), reason=reason)
                        except Exception as exc:
                            exp_res = {"ok": False, "exported": False, "reason": str(exc)[:200], "work_item_id": str(dr["id"])}
                        if exp_res.get("exported"):
                            exported_deferred.append(exp_res)
                            remaining = [x for x in remaining if x["id"] != dr["id"]]

            skip_project_ids = {
                pid
                for pid, pol in policies_by_proj.items()
                if not pol.get("auto_cleanup_worktree", True)
            }
            only_project_ids: set[str] | None = {project_id} if project_id else None
            should_sweep = not (project_id and project_id in skip_project_ids)
            if should_sweep:
                with self.db.connection() as conn:
                    active_wts = {
                        r["worktree_path"]
                        for r in conn.execute(
                            """
                            SELECT r.worktree_path
                              FROM runs r
                              JOIN work_items w ON w.id = r.work_item_id
                             WHERE r.worktree_path IS NOT NULL
                               AND (r.execution_status NOT IN ('succeeded','failed','cancelled','timed_out','interrupted')
                                    OR w.status IN ('in_progress', 'awaiting_approval', 'deferred_clean_merge'))
                            """
                        ).fetchall()
                        if r["worktree_path"]
                    }
                    # Also protect any explicitly stored `deferred_worktree_path` directly on work_items
                    try:
                        for dw in conn.execute(
                            """
                            SELECT deferred_worktree_path
                              FROM work_items
                             WHERE status = 'deferred_clean_merge'
                               AND deferred_worktree_path IS NOT NULL
                               AND deferred_worktree_path != ''
                            """
                        ).fetchall():
                            if dw["deferred_worktree_path"]:
                                active_wts.add(dw["deferred_worktree_path"])
                    except Exception:
                        pass
                    # CRITICAL: Protect all active Autonomous Kaizen Director worktrees so long multi-round
                    # Builder ↔ Critic cycles (>10 min) are NEVER deleted out from under running workers!
                    try:
                        for kr in conn.execute(
                            """
                            SELECT worktree_path
                              FROM kaizen_cycles
                             WHERE status = 'running'
                               AND worktree_path IS NOT NULL
                               AND worktree_path != ''
                            """
                        ).fetchall():
                            if kr["worktree_path"]:
                                active_wts.add(kr["worktree_path"])
                    except Exception:
                        pass
                    try:
                        for kr in conn.execute(
                            """
                            SELECT c.worktree_path
                              FROM kaizen_opportunities o
                              JOIN kaizen_cycles c ON c.id = o.last_cycle_id
                             WHERE o.status = 'running'
                               AND c.worktree_path IS NOT NULL
                               AND c.worktree_path != ''
                            """
                        ).fetchall():
                            if kr["worktree_path"]:
                                active_wts.add(kr["worktree_path"])
                    except Exception:
                        pass
                if min_worktree_age_seconds is not None:
                    eff_min_wt_age = max(0.0, float(min_worktree_age_seconds))
                elif now_iso is not None and abs(time.time() - now_dt.timestamp()) > 3600.0:
                    eff_min_wt_age = 0.0
                else:
                    eff_min_wt_age = 600.0
                cleaned_worktrees = self.wt.sweep_orphan_worktrees(
                    active_worktree_paths=active_wts,
                    only_project_ids=only_project_ids,
                    skip_project_ids=skip_project_ids,
                    min_age_seconds=eff_min_wt_age,
                )
                # Layer 4b: Sweep stale WD_BLACK worktree checkpoints no longer referenced by active opportunities
                try:
                    active_ckpts: set[str] = set()
                    with self.db.connection() as conn:
                        for cr in conn.execute(
                            """
                            SELECT checkpoint_path
                              FROM kaizen_opportunities
                             WHERE status IN ('open', 'running', 'cooldown')
                               AND checkpoint_path IS NOT NULL
                               AND checkpoint_path != ''
                            """
                        ).fetchall():
                            if cr["checkpoint_path"]:
                                active_ckpts.add(str(cr["checkpoint_path"]))
                    self.wt.sweep_old_checkpoints(active_checkpoint_paths=active_ckpts)
                except Exception:
                    pass

        # Collect immutable audit preservation counts for verification reporting
        with self.db.connection() as conn:
            preserved = {
                "runs": conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0],
                "run_events": conn.execute("SELECT COUNT(*) FROM run_events").fetchone()[0],
                "verification_results": conn.execute("SELECT COUNT(*) FROM verification_results").fetchone()[0],
                "approvals": conn.execute("SELECT COUNT(*) FROM approvals").fetchone()[0],
                "feature_deliveries": conn.execute("SELECT COUNT(*) FROM feature_deliveries").fetchone()[0],
                "resource_daily_aggregates": conn.execute("SELECT COUNT(*) FROM resource_daily_aggregates").fetchone()[0],
            }
            # Include chat counts when Migration 003 is applied
            tbls = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
            if "conversations" in tbls:
                preserved["conversations"] = conn.execute("SELECT COUNT(*) FROM conversations").fetchone()[0]
                preserved["chat_messages"] = conn.execute("SELECT COUNT(*) FROM chat_messages").fetchone()[0]

        return {
            "ok": True,
            "dry_run": dry_run,
            "executed_at": now_str,
            "deleted_log_files_count": len(deleted_log_files),
            "deleted_log_files": deleted_log_files,
            "truncated_log_files_count": len(truncated_log_files),
            "freed_bytes": freed_bytes,
            "expired_prompts_nulled": expired_prompts_nulled,
            "pruned_resource_snapshots": pruned_resource_snapshots,
            "cleaned_worktrees": cleaned_worktrees,
            "exported_deferred": exported_deferred,
            "preserved_audit_counts": preserved,
        }
