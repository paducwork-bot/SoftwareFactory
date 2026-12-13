"""Thin Control Plane Runtime facade mounted by `dashboard/server.py` (Phases 1–4 — v4.0.1)."""

from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Any

from .approval_service import ApprovalService
from .autonomous_director import FactoryMetaDirector
from .capabilities import CapabilityVerificationHarness
from .chat_service import ChatService
from .context_compiler import ContextCompiler
from .contracts import CompositeCursor, DiskHeadroomMode, ExecutionProfile, utc_now_iso
from .db import ControlPlaneDB
from .deploy_coordinator import DeployCoordinator
from .github_scout import GitHubScoutEngine
from .governance_store import GovernanceStore
from .host_cleanup import HostCleanupEngine
from .kpi import KPIEngine
from .mission_engine import MissionEngine
from .mission_playbooks import inspect_toolchain_status
from .orchestrator import DAGOrchestrator
from .proactive_observer import ProactiveObserver
from .resource_governor import ResourceGovernor
from .retention import RetentionManager
from .review_runner import ReviewRunner
from .routines import LearningSignalExtractor, RoutineRunner, TelegramExceptionNotifier
from .run_manager import RunManager, _pid_is_alive, _sig_matches
from .run_shim import get_host_boot_id, get_process_start_sig
from .sandbox import SandboxGate
from .sse import SSEStreamProducer
from .storage_guard import StorageGuard
from .verifier import FixRunner
from .worktree_manager import WorktreeManager, run_git


class ControlPlaneRuntime:
    """Owns the 4-layer Control Plane singletons across Phases 1–4 and startup/shutdown lifecycle."""

    def __init__(
        self,
        *,
        sf_root: Path,
        storage_guard: StorageGuard | None = None,
        db: ControlPlaneDB | None = None,
        use_sandbox: bool = True,
    ) -> None:
        self.sf_root = sf_root
        self.guard = storage_guard or StorageGuard()
        self.db = db or ControlPlaneDB(self.guard)
        self.governor = ResourceGovernor(self.db, self.guard)
        self.sse = SSEStreamProducer(self.db)
        self.gov = GovernanceStore(self.db)
        self.wt = WorktreeManager(self.guard)
        self.sandbox_gate = SandboxGate(
            enabled=use_sandbox,
            volume_root=self.guard.config.volume_root,
            attestation_path=self.guard.config.state_dir / ".sandbox-gate-verified.json",
        )
        self.compiler = ContextCompiler()
        self.chat = ChatService(self.db, self.gov, self.compiler, governor=self.governor)
        self.retention = RetentionManager(self.db, self.guard, self.gov, self.wt)
        self.host_cleanup = HostCleanupEngine(
            sf_root=sf_root,
            retention_runner=self.retention.run_retention,
        )
        self.kpi = KPIEngine(self.db)
        self.observer = ProactiveObserver(self.db, self.gov, sf_root=sf_root)
        self.orchestrator = DAGOrchestrator(self.db, self.governor)
        self.notifier = TelegramExceptionNotifier()
        self.learning = LearningSignalExtractor(self.db, sf_root=sf_root)

        self._lock = threading.Lock()
        self._initialized = False
        self._sched_stop = threading.Event()
        self._sched_thread: threading.Thread | None = None

        self.approval = ApprovalService(
            self.db,
            self.guard,
            self.gov,
            self.wt,
            sandbox_gate_check=self.sandbox_gate.assert_unattended_repair_allowed,
        )
        self.run_manager = RunManager(
            self.db,
            self.guard,
            self.governor,
            on_run_finished=self._on_run_finished,
            readiness_check=self.orchestrator.is_work_item_ready,
        )
        self.review_runner = ReviewRunner(
            self.db,
            self.guard,
            self.run_manager,
            sf_root=sf_root,
            use_sandbox=use_sandbox,
        )
        self.fix_runner = FixRunner(
            self.db,
            self.guard,
            self.run_manager,
            self.gov,
            self.wt,
            sf_root=sf_root,
            use_sandbox=use_sandbox,
            sandbox_gate_check=self.sandbox_gate.assert_unattended_repair_allowed,
            approval_router=self.approval.route_after_verification,
        )
        self.harness = CapabilityVerificationHarness(
            self.db,
            self.guard,
            use_sandbox=use_sandbox,
        )
        self.routines = RoutineRunner(
            self.db,
            self.gov,
            self.governor,
            self.observer,
            self.retention,
            self.sandbox_gate,
            notifier=self.notifier,
            fix_runner=self.fix_runner,
            active_runs_provider=lambda: len(self.run_manager._list_non_terminal_active_runs()),
        )
        self.deploy_coord = DeployCoordinator(
            barrier_path=self.guard.config.worktrees_dir.parent / "sf-deploy-barrier.json",
        )
        self.missions = MissionEngine(
            self.db,
            self.guard,
            self.governor,
            sf_root=sf_root,
            notifier=self.notifier,
            deploy_coordinator=self.deploy_coord,
        )
        self.scout = GitHubScoutEngine(
            self.db,
            self.guard,
            sf_root=sf_root,
        )
        # Close the loop: inject active Capability Slot Champions, Essential stack & Anti-list into all AI Agent contexts
        self.compiler.resource_brief_provider = self.scout.build_agent_tooling_brief
        self.kaizen = FactoryMetaDirector(
            self.db,
            self.guard,
            self.governor,
            self.wt,
            self.missions,
            scout_engine=self.scout,
            sf_root=sf_root,
            notifier=self.notifier,
            deploy_coordinator=self.deploy_coord,
        )

    def _on_run_finished(self, run_id: str) -> None:
        try:
            run = self.db.get_run(run_id)
            if not run:
                return
            prof = run["execution_profile"]
            if prof == ExecutionProfile.REVIEW.value:
                self.review_runner.finalize_review_run(run_id)
            elif prof in (ExecutionProfile.FIX.value, ExecutionProfile.BUILD.value):
                res = self.fix_runner.finalize_fix_run(run_id)
                if isinstance(res, dict):
                    proj = self.db.get_project_by_id(run["project_id"])
                    pslug = proj["slug"] if proj else run["project_id"]
                    if res.get("escalated"):
                        self.notifier.notify_exception(
                            category="work_item_blocked",
                            project_slug=pslug,
                            feature_id=run.get("feature_id"),
                            run_id=run_id,
                            title=f"Work item blocked: {res['escalated']}",
                            details=str(res.get("verification", {}).get("summary") or ""),
                        )
                    elif res.get("routed") == "awaiting_approval":
                        self.notifier.notify_exception(
                            category="awaiting_approval",
                            project_slug=pslug,
                            feature_id=run.get("feature_id"),
                            run_id=run_id,
                            title="Verified fix awaiting human approval",
                            details=f"diff_hash={str(res.get('diff_hash', ''))[:16]}",
                            reply_markup={
                                "inline_keyboard": [[
                                    {"text": "✅ Approve & Merge", "callback_data": f"cb:approve:{run_id}"},
                                    {"text": "❌ Reject", "callback_data": f"cb:reject:{run_id}"},
                                ]]
                            },
                        )
        except Exception as exc:
            try:
                self.db.append_run_event(run_id, "error", {"stage": "finalize_run", "error": str(exc)[:300]})
            except Exception:
                pass

    def reconcile_on_startup(self) -> dict[str, Any]:
        """Reconcile both Control Plane runs and in-flight chat jobs safely without replaying CLI side effects."""
        rec = self.run_manager.reconcile_on_startup()
        finalized_chat: list[str] = []
        reattached_chat: list[str] = []
        skip_ids: set[str] = set()
        current_boot = get_host_boot_id()

        active_chat_rows: list[dict[str, Any]] = []
        for st in ("running", "cancelling"):
            active_chat_rows.extend(self.db.list_chat_jobs(status=st, limit=200))

        for row in active_chat_rows:
            jid = str(row.get("job_id") or "")
            work_dir_str = str(row.get("work_dir") or "").strip()
            if not jid or not work_dir_str:
                continue
            work_dir = Path(work_dir_str)
            exit_path = work_dir / "exit.json"

            # 1) Detached worker finished cleanly while dashboard server was offline
            if exit_path.is_file():
                try:
                    ex = json.loads(exit_path.read_text(encoding="utf-8"))
                    ex_status = str(ex.get("status") or "completed")
                    if ex_status not in ("completed", "cancelled", "failed", "interrupted"):
                        ex_status = "completed"
                    ex_rev = max(int(row.get("state_rev") or 0) + 1, int(ex.get("state_rev") or 0))
                    self.db.update_chat_job(
                        jid,
                        status=ex_status,
                        mode=str(ex.get("mode") or row.get("mode") or "standard"),
                        queued_count=0,
                        finished_at=str(ex.get("finished_at_iso") or utc_now_iso()),
                        interrupted_reason=str(ex.get("interrupted_reason") or ex.get("error") or ""),
                        state_rev=ex_rev,
                        only_if_active=False,
                        full_snapshot=True,
                    )
                    finalized_chat.append(jid)
                    skip_ids.add(jid)
                    continue
                except Exception:
                    pass

            # 2) Detached worker still alive on the same host boot -> preserve for server reattachment
            worker_pid = row.get("worker_pid")
            worker_sig = str(row.get("worker_start_sig") or "").strip()
            row_boot = str(row.get("host_boot_id") or "").strip()
            if (
                worker_pid
                and (not row_boot or row_boot == current_boot)
                and _pid_is_alive(int(worker_pid))
                and _sig_matches(worker_sig, get_process_start_sig(int(worker_pid)))
            ):
                reattached_chat.append(jid)
                skip_ids.add(jid)

        interrupted_chat = self.db.reconcile_interrupted_chat_jobs(skip_job_ids=skip_ids)
        return {
            **rec,
            "finalized_chat_jobs": finalized_chat,
            "reattached_chat_jobs": reattached_chat,
            "interrupted_chat_jobs": [j["job_id"] for j in interrupted_chat],
        }

    def ensure_initialized(self, *, reconcile: bool = True) -> dict[str, Any]:
        with self._lock:
            if self._initialized:
                return {"ok": True}
            self.db.initialize()
            self.db.sync_projects_from_manifest(self.sf_root)
            self.harness.seed_unverified_catalog()
            self.scout.ensure_default_slots()
            self.sandbox_gate.load_boot_attestation()
            boot_sha = ""
            try:
                if (self.sf_root / ".git").exists():
                    head_res = run_git(self.sf_root, ["rev-parse", "HEAD"], timeout=5.0)
                    if head_res.returncode == 0:
                        boot_sha = head_res.stdout.strip()
            except Exception:
                boot_sha = ""
            self.deploy_coord.clear_on_boot(current_sha=boot_sha)
            rec = self.reconcile_on_startup() if reconcile else {}
            self._initialized = True
            return {"ok": True, "reconciliation": rec}

    def run_scheduled_daily_scout(
        self,
        *,
        trigger_source: str = "scheduled_daily",
        force_resource: bool = False,
        dry_run: bool = False,
        max_arena_trials: int = 2,
    ) -> dict[str, Any]:
        """Run Daily GitHub Scout through unified Resource Governor + SQLite lease enforcement.

        Note: `force_resource=True` only skips soft RAM/heavy-workload deferral and NEVER
        bypasses SQLite `global:heavy_slot` + `singleton:daily_scout` execution leases.
        """
        admitted, defer_reason, gov_eval = self.kaizen.check_resource_admission(
            force_resource=force_resource,
        )
        if not admitted:
            return {
                "ok": True,
                "deferred": True,
                "reason": defer_reason,
                "governor": gov_eval,
            }
        return self.scout.run_daily_scout(
            trigger_source=trigger_source,
            dry_run=dry_run,
            max_arena_trials=max_arena_trials,
        )

    def start_maintenance_scheduler(self, interval_seconds: float = 1800.0) -> None:
        """Start an opt-in background thread running resource-aware maintenance & retention cycles."""
        with self._lock:
            if self._sched_thread is not None and self._sched_thread.is_alive():
                return
            self._sched_stop.clear()
            interval = max(60.0, float(interval_seconds))

            def _loop() -> None:
                while not self._sched_stop.wait(timeout=interval):
                    try:
                        if self._sched_stop.is_set():
                            break
                        self.ensure_initialized()
                        if self._sched_stop.is_set():
                            break
                        self.routines.run_maintenance_cycle(
                            include_retention=True,
                            attempt_proactive_repair=False,
                            force=False,
                        )
                        if self._sched_stop.is_set():
                            break
                        try:
                            self.host_cleanup.maybe_run_scheduled_cleanup()
                        except Exception:
                            pass
                        if self._sched_stop.is_set():
                            break
                        self.run_manager.dispatch_queued()
                        # Independent Daily GitHub Scout (0-token, unified SQLite lease guarded)
                        if not self._sched_stop.is_set() and self.scout.should_run_daily_now():
                            self.run_scheduled_daily_scout(
                                trigger_source="scheduled_daily",
                                force_resource=False,
                                dry_run=False,
                                max_arena_trials=2,
                            )
                    except Exception:
                        pass

            t = threading.Thread(target=_loop, daemon=True, name="ControlPlaneMaintenance")
            self._sched_thread = t
            t.start()

    def shutdown(self) -> None:
        self._sched_stop.set()
        try:
            self.missions.stop_scheduler()
        except Exception:
            pass
        try:
            self.kaizen.stop_scheduler()
        except Exception:
            pass
        if self._sched_thread is not None and self._sched_thread.is_alive():
            self._sched_thread.join(timeout=1.5)
        self.run_manager.shutdown()
        try:
            self.db.checkpoint("TRUNCATE")
        except Exception:
            pass
        try:
            self.db.close_all_connections()
        except Exception:
            pass

    def status_summary(self, *, include_toolchain: bool = True) -> dict[str, Any]:
        self.ensure_initialized()
        headroom = self.guard.assert_disk_headroom(DiskHeadroomMode.FINALIZE_OR_CLEANUP)
        ident = headroom["volume"]
        active = self.run_manager._list_non_terminal_active_runs()
        queued_runs = self.db.list_runs(execution_status="queued", limit=200)
        total_active_slots = max(len(active), self.governor.active_slot_count())
        gov = self.governor.evaluate(active_agent_runs=total_active_slots, persist=False)
        gov["pending_background_runs"] = len(queued_runs)
        adapters = self.db.list_adapter_capabilities()
        missions_stats = {}
        try:
            missions_stats = self.missions.summary_stats()
        except Exception:
            missions_stats = {}
        kaizen_stats = {}
        try:
            kaizen_stats = self.kaizen.summary_stats()
        except Exception:
            kaizen_stats = {}
        active_leases: list[dict[str, Any]] = []
        try:
            active_leases = self.db.list_execution_leases(include_expired=False)
        except Exception:
            active_leases = []
        out: dict[str, Any] = {
            "ok": True,
            "volume": {
                "name": ident.volume_name,
                "uuid": ident.volume_uuid,
                "filesystem": ident.filesystem_personality,
                "free_gib": ident.free_gib,
                "db_path": str(self.db.db_path),
            },
            "governor": gov,
            "sandbox_gate": self.sandbox_gate.status(),
            "active_runs": len(active),
            "active_slots": total_active_slots,
            "active_leases": active_leases,
            "verified_adapters": [a["adapter_id"] for a in adapters if a.get("production_enabled")],
            "missions": missions_stats,
            "kaizen": kaizen_stats,
        }
        if include_toolchain:
            out["toolchain"] = inspect_toolchain_status(self.sf_root)
        return out

    def list_capabilities(self) -> dict[str, Any]:
        self.ensure_initialized()
        caps = self.db.list_adapter_capabilities()
        ids = [c["adapter_id"] for c in caps]
        hist_map = self.db.list_adapter_capability_history_batch(ids, limit_per_adapter=5)
        out = [{**c, "history": hist_map.get(c["adapter_id"], [])} for c in caps]
        return {"ok": True, "adapters": out}

    def list_feature_runs(self, project_slug: str, feature_id: str, limit: int = 30) -> dict[str, Any]:
        self.ensure_initialized()
        proj = self.db.get_project_by_slug(project_slug)
        if not proj:
            return {"ok": False, "error": f"Unknown project: {project_slug}"}
        runs = self.db.list_runs(project_id=proj["project_id"], feature_id=feature_id, limit=limit)
        return {"ok": True, "project": project_slug, "project_id": proj["project_id"], "feature_id": feature_id, "runs": runs}

    def start_feature_review(self, project_slug: str, feature_id: str, body: dict[str, Any]) -> dict[str, Any]:
        self.ensure_initialized()
        run = self.review_runner.start_feature_review(
            project_slug=project_slug,
            feature_id=feature_id,
            adapter_override=str(body.get("adapter_id") or "").strip(),
            model=str(body.get("model") or "").strip(),
            timeout_seconds=max(30, min(3600, int(body.get("timeout_seconds") or 420))),
            custom_instructions=str(body.get("custom_instructions") or "").strip(),
            origin_surface=str(body.get("origin_surface") or "feature").strip(),
        )
        return {"ok": True, "run_id": run["id"], "work_item_id": run["work_item_id"], "run": run}

    def start_feature_fix(self, project_slug: str, feature_id: str, body: dict[str, Any]) -> dict[str, Any]:
        self.ensure_initialized()
        instructions = str(body.get("instructions") or "").strip()
        if not instructions:
            raise ValueError("instructions is required for fix/build run")
        profile = str(body.get("execution_profile") or ExecutionProfile.FIX.value).strip()
        run = self.fix_runner.start_feature_fix(
            project_slug=project_slug,
            feature_id=feature_id,
            instructions=instructions,
            execution_profile=profile,
            origin_surface=str(body.get("origin_surface") or "feature").strip(),
            adapter_override=str(body.get("adapter_id") or "").strip(),
            model=str(body.get("model") or "").strip(),
            timeout_seconds=max(30, min(3600, int(body.get("timeout_seconds") or 600))),
            test_command=None,
            lint_command=None,
            finding_id=body.get("finding_id"),
            conversation_id=body.get("conversation_id"),
            bootstrap_pnpm=bool(body.get("bootstrap_pnpm", False)),
        )
        return {"ok": True, "run_id": run["id"], "work_item_id": run["work_item_id"], "run": run}

    def stream_run_sse(
        self,
        run_id: str,
        *,
        raw_cursor: str | None,
        write_frame: Any,
        stop_check: Any = None,
    ) -> CompositeCursor:
        self.ensure_initialized()
        start = CompositeCursor.parse(raw_cursor) if raw_cursor else CompositeCursor(0, 0, 0)
        cond = self.run_manager.get_run_condition(run_id)
        return self.sse.stream_run(
            run_id,
            start_cursor=start,
            write_frame=write_frame,
            wait_condition=cond,
            stop_check=stop_check,
            is_finalizing_check=lambda: self.run_manager.is_run_finalizing(run_id),
        )
