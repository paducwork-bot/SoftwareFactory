"""Thin Control Plane Runtime facade mounted by `dashboard/server.py` (Phases 1–4 — v4.0.1)."""

from __future__ import annotations

import threading
from pathlib import Path
from typing import Any

from .approval_service import ApprovalService
from .capabilities import CapabilityVerificationHarness
from .chat_service import ChatService
from .context_compiler import ContextCompiler
from .contracts import CompositeCursor, DiskHeadroomMode, ExecutionProfile
from .db import ControlPlaneDB
from .governance_store import GovernanceStore
from .kpi import KPIEngine
from .orchestrator import DAGOrchestrator
from .proactive_observer import ProactiveObserver
from .resource_governor import ResourceGovernor
from .retention import RetentionManager
from .review_runner import ReviewRunner
from .routines import LearningSignalExtractor, RoutineRunner, TelegramExceptionNotifier
from .run_manager import RunManager
from .sandbox import SandboxGate
from .sse import SSEStreamProducer
from .storage_guard import StorageGuard
from .verifier import FixRunner
from .worktree_manager import WorktreeManager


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
                        )
        except Exception as exc:
            try:
                self.db.append_run_event(run_id, "error", {"stage": "finalize_run", "error": str(exc)[:300]})
            except Exception:
                pass

    def reconcile_on_startup(self) -> dict[str, Any]:
        """Reconcile both Control Plane runs and in-flight chat jobs safely without replaying CLI side effects."""
        rec = self.run_manager.reconcile_on_startup()
        interrupted_chat = self.db.reconcile_interrupted_chat_jobs()
        return {
            **rec,
            "interrupted_chat_jobs": [j["job_id"] for j in interrupted_chat],
        }

    def ensure_initialized(self) -> dict[str, Any]:
        with self._lock:
            if self._initialized:
                return {"ok": True}
            self.db.initialize()
            self.db.sync_projects_from_manifest(self.sf_root)
            self.harness.seed_unverified_catalog()
            self.sandbox_gate.load_boot_attestation()
            rec = self.reconcile_on_startup()
            self._initialized = True
            return {"ok": True, "reconciliation": rec}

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
                        self.ensure_initialized()
                        self.routines.run_maintenance_cycle(
                            include_retention=True,
                            attempt_proactive_repair=False,
                            force=False,
                        )
                        self.run_manager.dispatch_queued()
                    except Exception:
                        pass

            t = threading.Thread(target=_loop, daemon=True, name="ControlPlaneMaintenance")
            self._sched_thread = t
            t.start()

    def shutdown(self) -> None:
        self._sched_stop.set()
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

    def status_summary(self) -> dict[str, Any]:
        self.ensure_initialized()
        headroom = self.guard.assert_disk_headroom(DiskHeadroomMode.FINALIZE_OR_CLEANUP)
        ident = headroom["volume"]
        active = self.run_manager._list_non_terminal_active_runs()
        total_active_slots = max(len(active), self.governor.active_slot_count())
        gov = self.governor.evaluate(active_agent_runs=total_active_slots, persist=False)
        adapters = self.db.list_adapter_capabilities()
        return {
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
            "verified_adapters": [a["adapter_id"] for a in adapters if a.get("production_enabled")],
        }

    def list_capabilities(self) -> dict[str, Any]:
        self.ensure_initialized()
        caps = self.db.list_adapter_capabilities()
        out = []
        for c in caps:
            hist = self.db.list_adapter_capability_history(c["adapter_id"], limit=5)
            out.append({**c, "history": hist})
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
            test_command=body.get("test_command"),
            lint_command=body.get("lint_command"),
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
