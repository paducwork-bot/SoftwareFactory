"""Control Plane HTTP routes (runs, active-runs, findings, sandbox, kpi, DAG, learning, routines)."""

from __future__ import annotations

from typing import Any
from urllib.parse import unquote

from control_plane.contracts import (
    ApprovalStaleError,
    CycleDetectedError,
    DirtyRepoError,
    MergeConflictError,
    StorageGuardError,
)


def handle_control_plane_get(handler: Any, path: str, params: dict, srv: Any) -> bool:
    """Handle Control Plane GET routes. Returns True if matched."""
    if path == "/api/control-plane/status":
        try:
            cp = handler._cp()
            st_out = cp.status_summary()
            live_runs = srv._list_unified_active_runs(cp)
            st_out["active_cp_runs"] = int(st_out.get("active_runs") or 0)
            st_out["active_chat_jobs"] = sum(1 for r in live_runs if r.get("source") == "chat_job")
            st_out["active_cli_runs"] = sum(1 for r in live_runs if r.get("source") == "cli_playground")
            st_out["active_runs"] = len(live_runs)
            st_out["live_runs"] = live_runs
            st_out["chat_job_durability"] = srv._get_chat_job_durability_status()
            handler._json_response(st_out)
        except StorageGuardError as exc:
            handler._json_response({"ok": False, "error": str(exc)}, status=503)
        return True

    if path == "/api/adapters/capabilities":
        try:
            handler._json_response(handler._cp().list_capabilities())
        except StorageGuardError as exc:
            handler._json_response({"ok": False, "error": str(exc)}, status=503)
        return True

    if path == "/api/runs/active":
        try:
            cp = handler._cp()
            cp.ensure_initialized()
            proj_slug = params.get("project", [""])[0].strip()
            live_runs = srv._list_unified_active_runs(cp, project_slug=proj_slug)
            handler._json_response({
                "ok": True,
                "active_runs": live_runs,
                "count": len(live_runs),
                "chat_jobs_count": sum(1 for r in live_runs if r.get("source") == "chat_job"),
                "cp_runs_count": sum(1 for r in live_runs if r.get("source") == "cp_run"),
                "cli_runs_count": sum(1 for r in live_runs if r.get("source") == "cli_playground"),
            })
        except StorageGuardError as exc:
            handler._json_response({"ok": False, "error": str(exc)}, status=503)
        return True

    if path == "/api/runs":
        try:
            cp = handler._cp()
            cp.ensure_initialized()
            proj_slug = params.get("project", [""])[0].strip()
            proj_id = None
            if proj_slug:
                pref = cp.db.get_project_by_slug(proj_slug)
                proj_id = pref["project_id"] if pref else "__none__"
            feat = params.get("feature", [""])[0].strip() or None
            st = params.get("status", [""])[0].strip() or None
            limit = int(params.get("limit", ["50"])[0] or 50)
            handler._json_response({
                "ok": True,
                "runs": cp.db.list_runs(project_id=proj_id, feature_id=feat, execution_status=st, limit=limit),
                "active_runs": srv._list_unified_active_runs(cp, project_slug=proj_slug),
            })
        except StorageGuardError as exc:
            handler._json_response({"ok": False, "error": str(exc)}, status=503)
        return True

    if path.startswith("/api/runs/"):
        rest = path[len("/api/runs/"):].strip("/")
        parts = [unquote(p) for p in rest.split("/") if p]
        if len(parts) == 1:
            cp = handler._cp()
            cp.ensure_initialized()
            detail = cp.db.get_run_detail(parts[0])
            if not detail:
                handler._json_response({"ok": False, "error": "Run not found"}, status=404)
            else:
                handler._json_response({"ok": True, **detail})
        elif len(parts) == 2 and parts[1] == "stream":
            handler._serve_run_sse(parts[0], params)
        elif len(parts) == 2 and parts[1] == "diff":
            try:
                cp = handler._cp()
                cp.ensure_initialized()
                handler._json_response({"ok": True, **cp.approval.get_run_diff(parts[0])})
            except FileNotFoundError as exc:
                handler._json_response({"ok": False, "error": str(exc)}, status=404)
            except ValueError as exc:
                handler._json_response({"ok": False, "error": str(exc)}, status=404)
            except StorageGuardError as exc:
                handler._json_response({"ok": False, "error": str(exc)}, status=503)
        else:
            handler._json_response({"ok": False, "error": "Not found"}, status=404)
        return True

    if path == "/api/findings":
        try:
            cp = handler._cp()
            cp.ensure_initialized()
            proj_slug = params.get("project", [""])[0].strip()
            proj_id = None
            if proj_slug:
                pref = cp.db.get_project_by_slug(proj_slug)
                proj_id = pref["project_id"] if pref else "__none__"
            feat = params.get("feature", [""])[0].strip() or None
            st = params.get("status", [""])[0].strip() or None
            limit = int(params.get("limit", ["100"])[0] or 100)
            handler._json_response({
                "ok": True,
                "findings": cp.gov.list_findings(project_id=proj_id, feature_id=feat, status=st, limit=limit),
            })
        except StorageGuardError as exc:
            handler._json_response({"ok": False, "error": str(exc)}, status=503)
        return True

    if path == "/api/sandbox/status":
        try:
            cp = handler._cp()
            cp.ensure_initialized()
            handler._json_response({"ok": True, **cp.sandbox_gate.status()})
        except StorageGuardError as exc:
            handler._json_response({"ok": False, "error": str(exc)}, status=503)
        return True

    if path == "/api/kpi/summary":
        try:
            cp = handler._cp()
            cp.ensure_initialized()
            proj_slug = params.get("project", [""])[0].strip()
            proj_id = None
            if proj_slug:
                pref = cp.db.get_project_by_slug(proj_slug)
                proj_id = pref["project_id"] if pref else "__none__"
            from_iso = params.get("from", [""])[0].strip() or None
            to_iso = params.get("to", [""])[0].strip() or None
            handler._json_response(cp.kpi.compute_summary(project_id=proj_id, from_iso=from_iso, to_iso=to_iso))
        except StorageGuardError as exc:
            handler._json_response({"ok": False, "error": str(exc)}, status=503)
        return True

    if path == "/api/orchestration/dag":
        try:
            cp = handler._cp()
            cp.ensure_initialized()
            proj_slug = params.get("project", [""])[0].strip()
            proj_id = None
            if proj_slug:
                pref = cp.db.get_project_by_slug(proj_slug)
                proj_id = pref["project_id"] if pref else "__none__"
            handler._json_response(cp.orchestrator.get_dag(project_id=proj_id))
        except StorageGuardError as exc:
            handler._json_response({"ok": False, "error": str(exc)}, status=503)
        return True

    if path == "/api/learning/digest":
        try:
            cp = handler._cp()
            cp.ensure_initialized()
            proj_slug = params.get("project", [""])[0].strip() or None
            handler._json_response(cp.learning.build_digest(project_slug=proj_slug))
        except StorageGuardError as exc:
            handler._json_response({"ok": False, "error": str(exc)}, status=503)
        return True

    return False


def handle_control_plane_post(handler: Any, path: str, body: dict, srv: Any) -> bool:
    """Handle Control Plane POST routes. Returns True if matched."""
    if path == "/api/adapters/verify":
        aid = str(body.get("adapter_id") or "").strip()
        try:
            cp = handler._cp()
            cp.ensure_initialized()
            rep = cp.harness.verify_adapter(aid)
            handler._json_response({"ok": True, "report": rep})
        except (ValueError, StorageGuardError) as exc:
            handler._json_response({"ok": False, "error": str(exc)}, status=400)
        return True

    if path.startswith("/api/runs/"):
        rest = path[len("/api/runs/"):].strip("/")
        parts = [unquote(p) for p in rest.split("/") if p]
        if len(parts) == 3 and parts[0] == "active" and parts[2] == "cancel":
            try:
                cp = handler._cp()
                cp.ensure_initialized()
                res = srv._cancel_unified_active_run(cp, parts[1])
                if not res:
                    handler._json_response({"ok": False, "error": "Active run not found"}, status=404)
                else:
                    handler._json_response({"ok": True, **res})
            except StorageGuardError as exc:
                handler._json_response({"ok": False, "error": str(exc)}, status=503)
        elif len(parts) == 2 and parts[1] == "cancel":
            try:
                cp = handler._cp()
                cp.ensure_initialized()
                res = cp.run_manager.cancel_run(parts[0])
                handler._json_response({"ok": True, "run": res})
            except ValueError as exc:
                handler._json_response({"ok": False, "error": str(exc)}, status=404)
        elif len(parts) == 2 and parts[1] == "approve":
            try:
                cp = handler._cp()
                cp.ensure_initialized()
                raw_actor = str(body.get("actor") or "human").strip()
                if not raw_actor or raw_actor.lower() == "policy_engine":
                    raw_actor = "human"
                res = cp.approval.decide_approval(
                    run_id=parts[0],
                    action=str(body.get("action") or "").strip(),
                    actor=raw_actor,
                    expected_diff_hash=body.get("expected_diff_hash"),
                    reason=str(body.get("reason") or ""),
                    # Security: never accept arbitrary client-supplied shell command over HTTP
                    post_merge_test_command=None,
                )
                handler._json_response({"ok": True, **res})
            except (ApprovalStaleError, DirtyRepoError, MergeConflictError) as exc:
                handler._json_response({"ok": False, "error": str(exc)}, status=409)
            except ValueError as exc:
                handler._json_response({"ok": False, "error": str(exc)}, status=400)
            except StorageGuardError as exc:
                handler._json_response({"ok": False, "error": str(exc)}, status=503)
        else:
            handler._json_response({"ok": False, "error": "Not found"}, status=404)
        return True

    if path == "/api/sandbox/verify":
        try:
            cp = handler._cp()
            cp.ensure_initialized()
            rep = cp.sandbox_gate.verify(base_dir=cp.guard.config.review_snapshots_dir)
            handler._json_response({"ok": True, "report": rep, "status": cp.sandbox_gate.status()})
        except StorageGuardError as exc:
            handler._json_response({"ok": False, "error": str(exc)}, status=503)
        return True

    if path == "/api/retention/run":
        try:
            cp = handler._cp()
            cp.ensure_initialized()
            proj_slug = str(body.get("project") or "").strip()
            proj_id = None
            if proj_slug:
                pref = cp.db.get_project_by_slug(proj_slug)
                if not pref:
                    handler._json_response({"ok": False, "error": f"Unknown project: {proj_slug}"}, status=404)
                    return True
                proj_id = pref["project_id"]
            rep = cp.retention.run_retention(project_id=proj_id, dry_run=bool(body.get("dry_run", False)))
            handler._json_response(rep)
        except StorageGuardError as exc:
            handler._json_response({"ok": False, "error": str(exc)}, status=503)
        return True

    if path == "/api/context/preview":
        try:
            cp = handler._cp()
            cp.ensure_initialized()
            proj_slug = str(body.get("project") or "").strip()
            pref = cp.db.get_project_by_slug(proj_slug)
            if not pref:
                handler._json_response({"ok": False, "error": f"Unknown project: {proj_slug}"}, status=404)
                return True
            pinned = body.get("pinned_files") if isinstance(body.get("pinned_files"), list) else None
            excluded = body.get("excluded_files") if isinstance(body.get("excluded_files"), list) else None
            compiled = cp.compiler.compile_context(
                project_dir=pref["canonical_path"],
                project_slug=proj_slug,
                feature_id=body.get("feature_id"),
                execution_profile=str(body.get("execution_profile") or "review"),
                token_budget=max(500, min(32000, int(body.get("token_budget") or 6000))),
                custom_instructions=str(body.get("custom_instructions") or ""),
                pinned_files=[str(x) for x in pinned[:20]] if pinned else None,
                excluded_files=[str(x) for x in excluded[:40]] if excluded else None,
            )
            bench = cp.compiler.benchmark_vs_baseline(compiled)
            handler._json_response({"ok": True, "compiled": compiled, "benchmark": bench})
        except StorageGuardError as exc:
            handler._json_response({"ok": False, "error": str(exc)}, status=503)
        return True

    if path == "/api/orchestration/dependencies":
        try:
            cp = handler._cp()
            cp.ensure_initialized()
            edge = cp.orchestrator.add_dependency(
                work_item_id=str(body.get("work_item_id") or "").strip(),
                depends_on_work_item_id=str(body.get("depends_on_work_item_id") or "").strip(),
                dependency_type=str(body.get("dependency_type") or "finish_to_start").strip(),
            )
            handler._json_response({"ok": True, "dependency": edge})
        except CycleDetectedError as exc:
            handler._json_response({"ok": False, "error": str(exc)}, status=409)
        except ValueError as exc:
            handler._json_response({"ok": False, "error": str(exc)}, status=400)
        return True

    if path == "/api/routines/trigger":
        try:
            cp = handler._cp()
            cp.ensure_initialized()
            rep = cp.routines.run_maintenance_cycle(
                project_slug=str(body.get("project") or "").strip() or None,
                include_retention=bool(body.get("include_retention", True)),
                attempt_proactive_repair=bool(body.get("attempt_proactive_repair", False)),
                force=bool(body.get("force", False)),
            )
            handler._json_response(rep)
        except StorageGuardError as exc:
            handler._json_response({"ok": False, "error": str(exc)}, status=503)
        return True

    return False
