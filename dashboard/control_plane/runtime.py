"""Thin Control Plane Runtime facade mounted by `dashboard/server.py` (Phases 1–4 — v4.0.1)."""

from __future__ import annotations

import json
import logging
import os
import sys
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
from .deploy_coordinator import DeployCoordinator, resolve_deploy_barrier_path
from .docker_manager import DockerEngineManager
from .github_scout import GitHubScoutEngine
from .governance_store import GovernanceStore
from .host_cleanup import HostCleanupEngine
from .knowledge_engine import KnowledgeBaseIndex
from .kpi import KPIEngine
from .mission_engine import MissionEngine
from .mission_playbooks import inspect_toolchain_status
from .orchestrator import DAGOrchestrator
from .proactive_observer import ProactiveObserver
from .resource_intelligence import ResourceIntelligence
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
        self.knowledge = KnowledgeBaseIndex(sf_root=sf_root, db=self.db)
        self.scout = GitHubScoutEngine(
            self.db,
            self.guard,
            sf_root=sf_root,
        )
        self.resources = ResourceIntelligence(self.scout, self.governor)
        # Close the loop: inject task-aware Capability Champions, Auto-Selected Resources & Curated KB into AI Agent contexts
        self.compiler.resource_brief_provider = self.scout.build_agent_tooling_brief
        self.compiler.knowledge_brief_provider = self.knowledge.build_knowledge_brief
        self.chat = ChatService(self.db, self.gov, self.compiler, governor=self.governor)
        self.retention = RetentionManager(self.db, self.guard, self.gov, self.wt)
        self.host_cleanup = HostCleanupEngine(
            sf_root=sf_root,
            retention_runner=self.retention.run_retention,
        )
        self.docker = DockerEngineManager(
            sf_root=sf_root,
            storage_guard=self.guard,
            governor=self.governor,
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
        self._review_thread: threading.Thread | None = None
        self._supply_thread: threading.Thread | None = None

        self.approval = ApprovalService(
            self.db,
            self.guard,
            self.gov,
            self.wt,
            sandbox_gate_check=self.sandbox_gate.assert_unattended_repair_allowed,
        )
        self.retention.deferred_exporter = self.approval.expire_or_export_deferred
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
            compiler=self.compiler,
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
            docker_manager=self.docker,
            resource_brief_provider=self.scout.build_agent_tooling_brief,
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
            approval=self.approval,
            learning=self.learning,
        )
        self.deploy_coord = DeployCoordinator(
            barrier_path=self.guard.config.deploy_barrier_path,
        )
        self.missions = MissionEngine(
            self.db,
            self.guard,
            self.governor,
            sf_root=sf_root,
            notifier=self.notifier,
            deploy_coordinator=self.deploy_coord,
            defer_cooldown_load=True,
            scout=self.scout,
            docker_manager=self.docker,
        )
        self.kaizen = FactoryMetaDirector(
            self.db,
            self.guard,
            self.governor,
            self.wt,
            self.missions,
            scout_engine=self.scout,
            knowledge_index=self.knowledge,
            sf_root=sf_root,
            notifier=self.notifier,
            deploy_coordinator=self.deploy_coord,
        )
        self.routines.director = self.kaizen

    def _on_run_finished(self, run_id: str) -> None:
        try:
            run = self.db.get_run(run_id)
            if not run:
                return
            prof = run["execution_profile"]
            if prof == ExecutionProfile.REVIEW.value:
                self.review_runner.finalize_review_run(run_id)
            elif prof in (ExecutionProfile.FIX.value, ExecutionProfile.BUILD.value):
                try:
                    res = self.fix_runner.finalize_fix_run(run_id)
                finally:
                    try:
                        wi_id = str(run.get("work_item_id") or "").strip()
                        if wi_id and hasattr(self.kaizen, "budget"):
                            with self.db.connection() as conn:
                                wrow = conn.execute(
                                    "SELECT finding_id FROM work_items WHERE id = ?",
                                    (wi_id,),
                                ).fetchone()
                            fnd_id = str(wrow["finding_id"] or "").strip() if wrow else ""
                            if fnd_id:
                                latest_run = self.db.get_run(run_id) or run
                                r_key = f"repair:{fnd_id}"
                                tok = int(latest_run.get("total_tokens") or 0)
                                if tok > 0:
                                    self.kaizen.budget.commit(r_key, tok)
                                else:
                                    self.kaizen.budget.release(r_key, reason="run_finished_without_usage")
                    except Exception:
                        logging.debug("Failed to settle proactive repair budget reservation", exc_info=True)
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
                        full_hash = str(res.get("diff_hash") or "").strip()
                        hash8 = full_hash[:8]
                        approve_cb = f"cb:approve:{run_id}:{hash8}" if hash8 else f"cb:approve:{run_id}"
                        self.notifier.notify_exception(
                            category="awaiting_approval",
                            project_slug=pslug,
                            feature_id=run.get("feature_id"),
                            run_id=run_id,
                            title="Verified fix awaiting human approval",
                            details=(
                                f"diff_hash={full_hash[:16]} · Lệnh duyệt: /approve {run_id} {hash8}"
                                if hash8
                                else f"diff_hash={full_hash[:16]}"
                            ),
                            reply_markup={
                                "inline_keyboard": [[
                                    {"text": f"✅ Approve {hash8 or '& Merge'}", "callback_data": approve_cb},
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
        released_budgets: dict[str, Any] = {}
        try:
            released_budgets = self.kaizen.budget.reconcile_orphaned()
        except Exception:
            released_budgets = {}
        return {
            **rec,
            "finalized_chat_jobs": finalized_chat,
            "reattached_chat_jobs": reattached_chat,
            "interrupted_chat_jobs": [j["job_id"] for j in interrupted_chat],
            "reconciled_budget_reservations": released_budgets,
        }

    def ensure_initialized(self, *, reconcile: bool = True) -> dict[str, Any]:
        with self._lock:
            if self._initialized:
                return {"ok": True}
            self.db.initialize()
            self.missions.load_persisted_cooldowns()
            self.db.sync_projects_from_manifest(self.sf_root)
            self.harness.seed_unverified_catalog()
            self.scout.ensure_default_slots()
            try:
                from .project_labs import sync_project_labs
                sync_project_labs(self.db, self.guard, self.sf_root)
            except Exception:
                logging.debug("Initial project lab sync skipped", exc_info=True)
            try:
                self.scout.bootstrap_runtime_artifacts()
            except Exception:
                logging.debug("Initial runtime artifact bootstrap skipped", exc_info=True)
            self.sandbox_gate.load_boot_attestation()
            boot_sha = ""
            try:
                if (self.sf_root / ".git").exists():
                    head_res = run_git(self.sf_root, ["rev-parse", "HEAD"], timeout=5.0)
                    if head_res.returncode == 0:
                        boot_sha = head_res.stdout.strip()
            except Exception:
                boot_sha = ""
            # Only the serving dashboard can acknowledge a deploy. Detached chat workers,
            # CLI tools and offline runtimes initialize the same class on every launch.
            self.boot_sha = boot_sha
            self.kaizen.record_boot_sha(boot_sha)
            rec = self.reconcile_on_startup() if reconcile else {}
            self._initialized = True
            return {"ok": True, "reconciliation": rec}

    def run_scheduled_daily_scout(
        self,
        *,
        trigger_source: str = "scheduled_daily",
        force_resource: bool = False,
        dry_run: bool = False,
        max_arena_trials: int | None = None,
        include_starred: bool | None = None,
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
        if max_arena_trials is None:
            ram = gov_eval.get("ram_available_mb") or 0
            max_arena_trials = 2 if ram < 8192 or self.governor.active_slot_count() else (4 if ram < 12288 else 6)
        return self.scout.run_daily_scout(
            trigger_source=trigger_source,
            dry_run=dry_run,
            max_arena_trials=max_arena_trials,
            include_starred=include_starred,
        )

    def run_scheduled_knowledge_radar(
        self,
        *,
        interval_hours: float = 6.0,
        limit_per_source: int = 8,
        force: bool = False,
        sync_starred: bool | None = None,
    ) -> dict[str, Any]:
        """Run independent 0-token multi-source Knowledge Radar + backend upstream + GitHub Stars auto-sync."""
        self.ensure_initialized()
        if not force and not self.scout.should_run_knowledge_radar_now(interval_hours=interval_hours):
            return {"ok": True, "skipped": True, "reason": "fresh"}
        kr_res = self.scout.refresh_multi_source_knowledge_radar(limit_per_source=limit_per_source)
        upstream_res: dict[str, Any] | None = None
        if hasattr(self.scout, "check_backend_upstreams"):
            try:
                upstream_res = self.scout.check_backend_upstreams()
            except Exception as exc:
                upstream_res = {"ok": False, "error": str(exc)[:200]}
        starred_res: dict[str, Any] | None = None
        auto_bp_res: dict[str, Any] | None = None
        do_starred = (
            bool(sync_starred)
            if sync_starred is not None
            else ("unittest" not in sys.modules)
        )
        if do_starred and hasattr(self.scout, "sync_user_starred_repos"):
            try:
                starred_res = self.scout.sync_user_starred_repos(limit=30)
            except Exception as exc:
                starred_res = {"ok": False, "error": str(exc)[:200]}
        # Decouple blueprint distillation from starred_res.ok so transient star-sync failures never stall blueprints
        if do_starred and hasattr(self.scout, "auto_distill_top_blueprints"):
            try:
                auto_bp_res = self.scout.auto_distill_top_blueprints(max_per_run=1)
            except Exception as exc:
                auto_bp_res = {"ok": False, "error": str(exc)[:200]}
        return {
            **kr_res,
            "backend_upstream": upstream_res,
            "starred_sync": starred_res,
            "auto_blueprints": auto_bp_res,
        }

    def _run_resource_updates(self) -> None:
        self.ensure_initialized()
        if self.deploy_coord.is_draining():
            return
        starred_synced = False
        try:
            result = self.run_scheduled_knowledge_radar()
            starred_synced = bool((result.get("starred_sync") or {}).get("ok"))
            if result.get("errors"):
                logging.warning("Knowledge Radar partial refresh: %s", result["errors"])
        except Exception:
            logging.exception("Knowledge Radar failed")
        if not self._sched_stop.is_set() and not self.deploy_coord.is_draining() and self.scout.should_run_daily_now():
            # The Arena queue includes Radar's freshly synced stars.
            try:
                self.run_scheduled_daily_scout(include_starred=False if starred_synced else None)
            except Exception:
                logging.exception("Daily Scout failed")
        if not self._sched_stop.is_set():
            self.resources.tick(self.kaizen.check_resource_admission, self._sched_stop, lane="maintenance")

    def start_maintenance_scheduler(self, interval_seconds: float = 1800.0) -> None:
        """Start an opt-in background thread running resource-aware maintenance & retention cycles."""
        with self._lock:
            if self._sched_thread is not None and self._sched_thread.is_alive():
                return
            self._sched_stop.clear()
            interval = max(60.0, float(interval_seconds))

            def _loop() -> None:
                # Catch up overdue feeds even when the dashboard restarts frequently.
                first = interval > 60
                delay = 60.0 if first else interval
                while not self._sched_stop.wait(timeout=delay):
                    try:
                        self._run_resource_updates()
                    except Exception:
                        logging.exception("Resource scheduler failed")
                    if first:
                        first = False
                        delay = interval - 60
                        continue
                    delay = interval
                    def _scheduled_maintenance_cycle() -> Any:
                        enable_repair = str(
                            os.environ.get("SF_ENABLE_SCHEDULED_PROACTIVE_REPAIR", "")
                        ).strip().lower() in ("1", "true", "yes")
                        return self.routines.run_maintenance_cycle(attempt_proactive_repair=enable_repair)

                    for job in (_scheduled_maintenance_cycle, self.host_cleanup.maybe_run_scheduled_cleanup,
                                self.docker.maybe_auto_stop_idle, self.run_manager.dispatch_queued):
                        if self._sched_stop.is_set():
                            break
                        try:
                            job()
                        except Exception:
                            logging.exception("Maintenance job failed: %s", getattr(job, "__name__", "maintenance_job"))

            # Independent reviews can take several minutes. Keep maintenance and run dispatch responsive.
            def _reviews():
                while not self._sched_stop.wait(timeout=30):
                    try:
                        self.ensure_initialized()
                        self.resources.tick(self.kaizen.check_resource_admission, self._sched_stop, lane="ai")
                    except Exception:
                        logging.exception("Resource component review failed")
            if not self._review_thread or not self._review_thread.is_alive():
                self._review_thread = threading.Thread(target=_reviews, daemon=True, name="ResourceReviews")
                self._review_thread.start()
            if not self._supply_thread or not self._supply_thread.is_alive():
                from .resource_supply import scheduler
                self._supply_thread = threading.Thread(target=scheduler,args=(self,),daemon=True,name="ResourceSupply")
                self._supply_thread.start()
            t = threading.Thread(target=_loop, daemon=True, name="ControlPlaneMaintenance")
            self._sched_thread = t
            t.start()

    def shutdown(self) -> None:
        self._sched_stop.set()
        if self._supply_thread is not None and self._supply_thread.is_alive():
            from .resource_supply import WAKE
            WAKE.set()
            self._supply_thread.join(timeout=2.0)
        if self._review_thread is not None and self._review_thread.is_alive():
            self._review_thread.join(timeout=2.0)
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

    def status_summary(self, *, include_toolchain: bool = True, include_details: bool = True) -> dict[str, Any]:
        self.ensure_initialized()
        headroom = self.guard.assert_disk_headroom(DiskHeadroomMode.FINALIZE_OR_CLEANUP)
        ident = headroom["volume"]
        active_count, queued_count = self.db.count_run_activity()
        total_active_slots = max(active_count, self.governor.active_slot_count())
        gov = self.governor.evaluate(active_agent_runs=total_active_slots, persist=False)
        gov["pending_background_runs"] = queued_count
        adapters = self.db.list_adapter_capabilities()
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
            "active_runs": active_count,
            "active_slots": total_active_slots,
            "verified_adapters": [a["adapter_id"] for a in adapters if a.get("production_enabled")],
        }
        if include_details:
            for key, service in (("missions", self.missions), ("kaizen", self.kaizen)):
                try:
                    out[key] = service.summary_stats()
                except Exception:
                    out[key] = {}
            try:
                out["active_leases"] = self.db.list_execution_leases(include_expired=False)
            except Exception:
                out["active_leases"] = []
        if include_toolchain:
            out["toolchain"] = inspect_toolchain_status(self.sf_root, blocked=self.scout.adoption_blocks())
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
