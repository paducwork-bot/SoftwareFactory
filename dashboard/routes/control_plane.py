"""Control Plane HTTP routes (runs, active-runs, findings, sandbox, kpi, DAG, learning, routines)."""

from __future__ import annotations

import secrets
import sys
import traceback
from typing import Any
from urllib.parse import unquote

from control_plane.contracts import (
    MISSION_ITERATION_BATCH,
    ApprovalStaleError,
    CycleDetectedError,
    DirtyRepoError,
    MergeConflictError,
    StorageGuardError,
)


def _send_internal_error(handler: Any, exc: Exception) -> None:
    """Log exception details server-side and return a safe generic 500 response without raw trace/exception leakage (P1.5)."""
    err_id = f"err_{secrets.token_hex(4)}"
    try:
        print(f"[control_plane_route] {err_id}: {type(exc).__name__}: {exc}", file=sys.stderr)
    except Exception:
        pass
    handler._json_response(
        {"ok": False, "error": f"Internal server error (ref: {err_id})", "error_id": err_id},
        status=500,
    )


def handle_control_plane_get(handler: Any, path: str, params: dict, srv: Any) -> bool:
    """Handle Control Plane GET routes. Returns True if matched."""
    if path == "/api/control-plane/status":
        try:
            cp = handler._cp()
            st_out = cp.status_summary()
            live_runs = srv._list_unified_active_runs(cp)
            st_out["open_findings_count"] = cp.gov.count_open_findings()
            st_out["active_cp_runs"] = int(st_out.get("active_runs") or 0)
            st_out["active_chat_jobs"] = sum(1 for r in live_runs if r.get("source") == "chat_job")
            st_out["active_cli_runs"] = sum(1 for r in live_runs if r.get("source") == "cli_playground")
            st_out["active_mission_runs"] = sum(1 for r in live_runs if r.get("source") == "mission_agent")
            st_out["active_kaizen_runs"] = sum(1 for r in live_runs if r.get("source") == "kaizen_director")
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
            result = {
                "ok": True,
                "active_runs": live_runs,
                "count": len(live_runs),
                "chat_jobs_count": sum(1 for r in live_runs if r.get("source") == "chat_job"),
                "cp_runs_count": sum(1 for r in live_runs if r.get("source") == "cp_run"),
                "cli_runs_count": sum(1 for r in live_runs if r.get("source") == "cli_playground"),
                "mission_runs_count": sum(1 for r in live_runs if r.get("source") == "mission_agent"),
                "kaizen_runs_count": sum(1 for r in live_runs if r.get("source") == "kaizen_director"),
            }
            if not proj_slug:
                result["open_findings_count"] = cp.gov.count_open_findings()
            handler._json_response(result)
        except StorageGuardError as exc:
            handler._json_response({"ok": False, "error": str(exc)}, status=503)
        return True

    if path == "/api/runs":
        try:
            limit = srv._parse_int_param(
                params.get("limit", ["50"])[0],
                50,
                min_val=1,
                max_val=500,
                name="limit",
            )
        except ValueError as exc:
            handler._json_response({"ok": False, "error": str(exc)}, status=400)
            return True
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
            try:
                cp = handler._cp()
                cp.ensure_initialized()
                detail = cp.db.get_run_detail(parts[0])
                if not detail:
                    handler._json_response({"ok": False, "error": "Run not found"}, status=404)
                else:
                    handler._json_response({"ok": True, **detail})
            except StorageGuardError as exc:
                handler._json_response({"ok": False, "error": str(exc)}, status=503)
        elif len(parts) == 2 and parts[1] == "stream":
            try:
                handler._serve_run_sse(parts[0], params)
            except StorageGuardError as exc:
                handler._json_response({"ok": False, "error": str(exc)}, status=503)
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
            limit = srv._parse_int_param(
                params.get("limit", ["100"])[0],
                100,
                min_val=1,
                max_val=500,
                name="limit",
            )
        except ValueError as exc:
            handler._json_response({"ok": False, "error": str(exc)}, status=400)
            return True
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

    # ── Phase 8: Long-Horizon Autonomous Missions (GET) ───────────────────────
    if path == "/api/missions/playbooks":
        try:
            cp = handler._cp()
            cp.ensure_initialized()
            handler._json_response(cp.missions.list_playbooks())
        except StorageGuardError as exc:
            handler._json_response({"ok": False, "error": str(exc)}, status=503)
        except Exception as exc:
            traceback.print_exc(file=sys.stderr)
            _send_internal_error(handler, exc)
        return True

    if path == "/api/missions":
        try:
            limit = srv._parse_int_param(
                params.get("limit", ["50"])[0],
                50,
                min_val=1,
                max_val=200,
                name="limit",
            )
        except ValueError as exc:
            handler._json_response({"ok": False, "error": str(exc)}, status=400)
            return True
        try:
            cp = handler._cp()
            cp.ensure_initialized()
            st = params.get("status", [""])[0].strip() or None
            handler._json_response({
                "ok": True,
                "missions": cp.missions.list_missions(status=st, limit=limit),
                "stats": cp.missions.summary_stats(),
            })
        except StorageGuardError as exc:
            handler._json_response({"ok": False, "error": str(exc)}, status=503)
        except Exception as exc:
            traceback.print_exc(file=sys.stderr)
            _send_internal_error(handler, exc)
        return True

    if path.startswith("/api/missions/"):
        rest = path[len("/api/missions/"):].strip("/")
        parts = [unquote(p) for p in rest.split("/") if p]
        if len(parts) == 1:
            try:
                cp = handler._cp()
                cp.ensure_initialized()
                detail = cp.missions.get_mission_detail(parts[0])
                if not detail:
                    handler._json_response({"ok": False, "error": "Mission not found"}, status=404)
                else:
                    handler._json_response({"ok": True, **detail})
            except StorageGuardError as exc:
                handler._json_response({"ok": False, "error": str(exc)}, status=503)
            except Exception as exc:
                traceback.print_exc(file=sys.stderr)
                _send_internal_error(handler, exc)
        else:
            handler._json_response({"ok": False, "error": "Not found"}, status=404)
        return True

    # ── Phase 10: Zero-Human Autonomous Kaizen Director (GET) ─────────────────
    if path == "/api/kaizen/scout/status":
        try:
            cp = handler._cp()
            cp.ensure_initialized()
            handler._json_response(cp.scout.get_scout_status())
        except StorageGuardError as exc:
            handler._json_response({"ok": False, "error": str(exc)}, status=503)
        except Exception as exc:
            traceback.print_exc(file=sys.stderr)
            _send_internal_error(handler, exc)
        return True

    if path == "/api/kaizen/knowledge":
        try:
            cp = handler._cp()
            cp.ensure_initialized()
            handler._json_response(cp.scout.get_knowledge_radar_status(limit=30))
        except StorageGuardError as exc:
            handler._json_response({"ok": False, "error": str(exc)}, status=503)
        except Exception as exc:
            traceback.print_exc(file=sys.stderr)
            _send_internal_error(handler, exc)
        return True

    if path in ("/api/kaizen/status", "/api/kaizen/panel") or path.startswith("/api/kaizen/cycles/"):
        try:
            cp = handler._cp()
            cp.ensure_initialized()
            if path == "/api/kaizen/panel":
                handler._json_response(cp.kaizen.get_factory_panel())
            elif path == "/api/kaizen/status":
                handler._json_response(cp.kaizen.get_director_status())
            else:
                cycle = cp.kaizen.get_cycle_detail(unquote(path[len("/api/kaizen/cycles/"):]))
                if cycle:
                    handler._json_response({"ok": True, "cycle": cycle})
                else:
                    handler._json_response({"ok": False, "error": "Cycle not found"}, status=404)
        except StorageGuardError as exc:
            handler._json_response({"ok": False, "error": str(exc)}, status=503)
        except Exception as exc:
            traceback.print_exc(file=sys.stderr)
            _send_internal_error(handler, exc)
        return True

    if path == "/api/kaizen/proposals":
        try:
            _resolve_authenticated_actor(handler, srv)
            cp = handler._cp()
            cp.ensure_initialized()
            proj = str(params.get("project", [""])[0] or params.get("project_slug", [""])[0] or "").strip()
            state = str(params.get("state", [""])[0] or "").strip()
            lim = srv._parse_int_param(params.get("limit", ["50"])[0], 50, min_val=1, max_val=200, name="limit")
            handler._json_response(cp.kaizen.list_proposals(project_slug=proj, state=state, limit=lim))
        except PermissionError as exc:
            handler._json_response({"ok": False, "error": str(exc)}, status=403)
        except ValueError as exc:
            handler._json_response({"ok": False, "error": str(exc)}, status=400)
        except StorageGuardError as exc:
            handler._json_response({"ok": False, "error": str(exc)}, status=503)
        except Exception as exc:
            traceback.print_exc(file=sys.stderr)
            _send_internal_error(handler, exc)
        return True

    if path == "/api/kaizen/governance/audit":
        try:
            _resolve_authenticated_actor(handler, srv)
            cp = handler._cp()
            cp.ensure_initialized()
            proj = str(params.get("project", [""])[0] or params.get("project_slug", [""])[0] or "").strip()
            lim = srv._parse_int_param(params.get("limit", ["50"])[0], 50, min_val=1, max_val=200, name="limit")
            handler._json_response(cp.kaizen.list_governance_audit(project_slug=proj, limit=lim))
        except PermissionError as exc:
            handler._json_response({"ok": False, "error": str(exc)}, status=403)
        except ValueError as exc:
            handler._json_response({"ok": False, "error": str(exc)}, status=400)
        except StorageGuardError as exc:
            handler._json_response({"ok": False, "error": str(exc)}, status=503)
        except Exception as exc:
            traceback.print_exc(file=sys.stderr)
            _send_internal_error(handler, exc)
        return True

    if path == "/api/knowledge/patterns":
        try:
            _resolve_authenticated_actor(handler, srv)
            from control_plane.antigravity_miner import list_knowledge_patterns

            cp = handler._cp()
            cp.ensure_initialized()
            lim = srv._parse_int_param(params.get("limit", ["50"])[0], 50, min_val=1, max_val=100, name="limit")
            handler._json_response({"ok": True, "patterns": list_knowledge_patterns(cp.db, limit=lim)})
        except PermissionError as exc:
            handler._json_response({"ok": False, "error": str(exc)}, status=403)
        except ValueError as exc:
            handler._json_response({"ok": False, "error": str(exc)}, status=400)
        except StorageGuardError as exc:
            handler._json_response({"ok": False, "error": str(exc)}, status=503)
        except Exception as exc:
            traceback.print_exc(file=sys.stderr)
            _send_internal_error(handler, exc)
        return True

    if path == "/api/kaizen/signals":
        try:
            cp = handler._cp()
            cp.ensure_initialized()
            days = srv._parse_int_param(params.get("days", ["14"])[0], 14, min_val=1, max_val=90, name="days")
            refresh = params.get("refresh", ["0"])[0].strip() in ("1", "true", "yes")
            if refresh:
                handler._json_response(cp.kaizen.refresh_factory_self_signals(lookback_days=days))
            else:
                digest = cp.kaizen.get_factory_signal_digest(lookback_days=days, persist=True)
                handler._json_response({"ok": True, "signal_digest": digest})
        except ValueError as exc:
            handler._json_response({"ok": False, "error": str(exc)}, status=400)
        except StorageGuardError as exc:
            handler._json_response({"ok": False, "error": str(exc)}, status=503)
        except Exception as exc:
            traceback.print_exc(file=sys.stderr)
            _send_internal_error(handler, exc)
        return True

    if path.startswith("/api/kaizen/projects/"):
        rest = path[len("/api/kaizen/projects/"):].strip("/")
        parts = [unquote(p) for p in rest.split("/") if p]
        if len(parts) == 1:
            try:
                cp = handler._cp()
                cp.ensure_initialized()
                handler._json_response(cp.kaizen.get_project_dashboard(parts[0]))
            except (ValueError, FileNotFoundError) as exc:
                handler._json_response({"ok": False, "error": str(exc)}, status=404)
            except StorageGuardError as exc:
                handler._json_response({"ok": False, "error": str(exc)}, status=503)
            except Exception as exc:
                traceback.print_exc(file=sys.stderr)
                _send_internal_error(handler, exc)
        else:
            handler._json_response({"ok": False, "error": "Not found"}, status=404)
        return True

    return False


_OPS_RATE_LIMIT_LOCK = __import__("threading").Lock()
_OPS_LAST_TRIGGER: dict[tuple[str, str], float] = {}


def _check_ops_rate_limit(action: str, principal: str, *, min_interval_seconds: float = 10.0) -> tuple[bool, float]:
    """Simple per-principal cooldown rate limit for expensive scan/mine operations."""
    import time as _time

    now = _time.monotonic()
    key = (action, principal)
    with _OPS_RATE_LIMIT_LOCK:
        prev = _OPS_LAST_TRIGGER.get(key)
        if prev is not None and (now - prev) < min_interval_seconds:
            return False, round(min_interval_seconds - (now - prev), 1)
        _OPS_LAST_TRIGGER[key] = now
    return True, 0.0


def _resolve_authenticated_actor(handler: Any, srv: Any) -> Any:
    """Resolve capability-sealed ActorContext strictly from server-side `_authenticate_request()` (fail-closed)."""
    from control_plane.kaizen_governance import actor_from_auth_ctx

    auth_fn = getattr(handler, "_authenticate_request", None)
    if not callable(auth_fn):
        raise PermissionError("Authenticated operator session or Bearer token required for governance actions")
    auth_ctx = auth_fn()
    return actor_from_auth_ctx(auth_ctx)


def handle_control_plane_post(handler: Any, path: str, body: dict, srv: Any) -> bool:
    """Handle Control Plane POST routes. Returns True if matched."""
    if path == "/api/adapters/verify":
        aid = str(body.get("adapter_id") or "").strip()
        try:
            cp = handler._cp()
            cp.ensure_initialized()
            rep = cp.harness.verify_adapter(aid)
            handler._json_response({"ok": True, "report": rep})
        except ValueError as exc:
            handler._json_response({"ok": False, "error": str(exc)}, status=400)
        except StorageGuardError as exc:
            handler._json_response({"ok": False, "error": str(exc)}, status=503)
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
            except StorageGuardError as exc:
                handler._json_response({"ok": False, "error": str(exc)}, status=503)
        elif len(parts) == 2 and parts[1] == "approve":
            try:
                cp = handler._cp()
                cp.ensure_initialized()
                action = str(body.get("action") or "").strip()
                if action == "auto_approve_merge":
                    handler._json_response(
                        {"ok": False, "error": "Action 'auto_approve_merge' is not allowed over HTTP"},
                        status=400,
                    )
                    return True
                raw_actor = str(body.get("actor") or "human").strip()
                if not raw_actor or raw_actor.lower() == "policy_engine":
                    raw_actor = "human"
                res = cp.approval.decide_approval(
                    run_id=parts[0],
                    action=action,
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
            token_budget = srv._parse_int_param(
                body.get("token_budget"),
                6000,
                min_val=500,
                max_val=32000,
                name="token_budget",
            )
        except ValueError as exc:
            handler._json_response({"ok": False, "error": str(exc)}, status=400)
            return True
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
                token_budget=token_budget,
                custom_instructions=str(body.get("custom_instructions") or ""),
                pinned_files=[str(x) for x in pinned[:20]] if pinned else None,
                excluded_files=[str(x) for x in excluded[:40]] if excluded else None,
            )
            bench = cp.compiler.benchmark_vs_baseline(compiled)
            handler._json_response({"ok": True, "compiled": compiled, "benchmark": bench})
        except (ValueError, TypeError) as exc:
            handler._json_response({"ok": False, "error": str(exc)}, status=400)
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
        except StorageGuardError as exc:
            handler._json_response({"ok": False, "error": str(exc)}, status=503)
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

    # ── Phase 8: Long-Horizon Autonomous Missions (POST) ──────────────────────
    if path == "/api/missions":
        try:
            cp = handler._cp()
            cp.ensure_initialized()
            horizon_hours = srv._parse_int_param(
                body.get("horizon_hours"), 168, min_val=1, max_val=720, name="horizon_hours"
            )
            max_iterations = srv._parse_int_param(
                body.get("max_iterations"), MISSION_ITERATION_BATCH, min_val=1, name="max_iterations"
            )
            raw_mi = body.get("mission_input")
            if isinstance(raw_mi, dict) or str(body.get("source_type") or "").strip():
                payload = dict(raw_mi) if isinstance(raw_mi, dict) else dict(body)
                if not str(payload.get("source_type") or "").strip() and body.get("source_type"):
                    payload["source_type"] = body["source_type"]
                if not str(payload.get("project_id") or "").strip() and str(payload.get("project_slug") or "").strip():
                    payload["project_id"] = str(payload["project_slug"]).strip()
                if payload.get("source_url") is None and str(body.get("target_url") or "").strip():
                    payload["source_url"] = str(body.get("target_url")).strip()
                detail = cp.missions.create_mission_from_input(
                    payload,
                    playbook_key=str(body.get("playbook_key") or "website-reverse-engineer").strip(),
                    horizon_hours=horizon_hours,
                    max_iterations=max_iterations,
                    auto_start=bool(body.get("auto_start", False)),
                    config=body.get("config") if isinstance(body.get("config"), dict) else None,
                )
                handler._json_response(
                    {"ok": True, **detail},
                    status=200 if detail.get("deduplicated") else 201,
                )
                return True
            detail = cp.missions.create_mission(
                target_url=str(body.get("target_url") or "").strip(),
                playbook_key=str(body.get("playbook_key") or "website-reverse-engineer").strip(),
                title=str(body.get("title") or "").strip(),
                chrome_profile=str(body.get("chrome_profile") or "auto").strip(),
                horizon_hours=horizon_hours,
                max_iterations=max_iterations,
                target_parity_pct=float(body.get("target_parity_pct") or 99.0),
                consensus_threshold_pct=float(body.get("consensus_threshold_pct") or 80.0),
                auto_start=bool(body.get("auto_start", True)),
                preview_subdomain=str(body.get("preview_subdomain") or "").strip(),
                config=body.get("config") if isinstance(body.get("config"), dict) else None,
            )
            handler._json_response({"ok": True, **detail}, status=201)
        except (ValueError, TypeError) as exc:
            handler._json_response({"ok": False, "error": str(exc)}, status=400)
        except StorageGuardError as exc:
            handler._json_response({"ok": False, "error": str(exc)}, status=503)
        except Exception as exc:
            traceback.print_exc(file=sys.stderr)
            _send_internal_error(handler, exc)
        return True

    if path.startswith("/api/missions/"):
        rest = path[len("/api/missions/"):].strip("/")
        parts = [unquote(p) for p in rest.split("/") if p]
        if len(parts) < 2:
            handler._json_response({"ok": False, "error": "Not found"}, status=404)
            return True
        mission_id = parts[0]
        action = parts[1]
        try:
            cp = handler._cp()
            cp.ensure_initialized()
            if len(parts) == 2 and action == "step":
                if bool(body.get("sync", False)):
                    res = cp.missions.execute_cycle(mission_id, force_resource=bool(body.get("force", False)))
                    handler._json_response(res)
                else:
                    started = cp.missions.trigger_async_cycle(mission_id)
                    detail = cp.missions.get_mission_detail(mission_id)
                    if not detail:
                        handler._json_response({"ok": False, "error": "Mission not found"}, status=404)
                    else:
                        handler._json_response({"ok": True, "dispatched": started, **detail})
            elif len(parts) == 2 and action == "pause":
                detail = cp.missions.pause_mission(mission_id, reason=str(body.get("reason") or "").strip())
                handler._json_response({"ok": True, **detail})
            elif len(parts) == 2 and action == "resume":
                max_iter_arg = (
                    srv._parse_int_param(body.get("max_iterations"), MISSION_ITERATION_BATCH, min_val=1, name="max_iterations")
                    if body.get("max_iterations") is not None and str(body.get("max_iterations")).strip() != ""
                    else None
                )
                extra_iter_arg = (
                    srv._parse_int_param(body.get("extra_iterations"), MISSION_ITERATION_BATCH, min_val=1, max_val=500, name="extra_iterations")
                    if body.get("extra_iterations") is not None and str(body.get("extra_iterations")).strip() != ""
                    else None
                )
                detail = cp.missions.resume_mission(
                    mission_id,
                    enable_project_ai=body.get("enable_project_ai", False),
                    auto_step=bool(body.get("auto_step", True)),
                    max_iterations=max_iter_arg,
                    extra_iterations=extra_iter_arg,
                )
                handler._json_response({"ok": True, **detail})
            elif len(parts) == 2 and action == "cancel":
                detail = cp.missions.cancel_mission(mission_id)
                handler._json_response({"ok": True, **detail})
            elif len(parts) == 2 and action == "preflight":
                attempt_bb = body.get("attempt_blackbox_login")
                sync_mode = bool(body.get("sync", False))
                attempt_now = attempt_bb is not False and (sync_mode or attempt_bb is True)
                pf = cp.missions.rescan_preflight(
                    mission_id,
                    attempt_login=attempt_now,
                    defer_login=attempt_bb is not False and not attempt_now,
                )
                detail = cp.missions.get_mission_detail(mission_id)
                if detail and detail["mission"]["status"] in ("preflight", "running"):
                    cp.missions.trigger_async_cycle(mission_id)
                handler._json_response({"ok": True, "preflight": pf, **(detail or {})})
            elif len(parts) == 2 and action == "blackbox-login":
                bb_kwargs = {
                    "chrome_profile": str(body.get("chrome_profile") or "").strip(),
                    "auth_provider": str(body.get("auth_provider") or "").strip(),
                    "gmail_account": str(body.get("gmail_account") or "").strip(),
                    "mail_source": str(body.get("mail_source") or "").strip(),
                    "email": str(body.get("email") or "").strip(),
                    "password": str(body.get("password") or "").strip(),
                    "signup_new": bool(body.get("signup_new", False)),
                    "force_login": bool(body.get("force_login", False)),
                    "keep_open": bool(body.get("keep_open", True)),
                    "auto_resume": bool(body.get("auto_resume", True)),
                }
                if bool(body.get("sync", False)):
                    res = cp.missions.run_blackbox_login(mission_id, **bb_kwargs)
                    handler._json_response(res)
                else:
                    detail = cp.missions.get_mission_detail(mission_id)
                    if not detail:
                        handler._json_response({"ok": False, "error": "Mission not found"}, status=404)
                    else:
                        started = cp.missions.trigger_async_blackbox_login(mission_id, **bb_kwargs)
                        handler._json_response({"ok": True, "dispatched": started, **detail})
            elif len(parts) == 2 and action == "directive":
                detail = cp.missions.add_directive(mission_id, str(body.get("directive") or "").strip())
                handler._json_response({"ok": True, **detail})
            elif len(parts) == 2 and action == "agents":
                detail = cp.missions.spawn_agent_role(mission_id, body)
                handler._json_response({"ok": True, **detail})
            elif len(parts) == 2 and action == "reopen":
                detail = cp.missions.reopen_for_feedback(
                    mission_id,
                    str(body.get("feedback") or body.get("directive") or "").strip(),
                    enable_project_ai=body.get("enable_project_ai", False),
                    auto_step=bool(body.get("auto_step", True)),
                )
                handler._json_response({"ok": True, **detail})
            elif len(parts) == 2 and action == "deploy":
                res = cp.missions.deploy_mission_preview(
                    mission_id,
                    subdomain=str(body.get("subdomain") or "").strip(),
                    port=srv._parse_int_param(body.get("port"), 0, min_val=0, max_val=65535, name="port"),
                    attach_mexxai_tunnel=bool(body.get("attach_mexxai_tunnel", False)),
                    dry_run=bool(body.get("dry_run", False)),
                )
                handler._json_response(res)
            elif len(parts) == 3 and action == "resources":
                req_id = parts[2]
                detail = cp.missions.fulfill_resource_request(
                    mission_id,
                    req_id,
                    action=str(body.get("action") or "fulfilled").strip(),
                    note=str(body.get("note") or "").strip(),
                    auto_resume=bool(body.get("auto_resume", True)),
                )
                handler._json_response({"ok": True, **detail})
            else:
                handler._json_response({"ok": False, "error": "Not found"}, status=404)
        except ValueError as exc:
            status_code = 404 if "not found" in str(exc).lower() else 400
            handler._json_response({"ok": False, "error": str(exc)}, status=status_code)
        except StorageGuardError as exc:
            handler._json_response({"ok": False, "error": str(exc)}, status=503)
        except Exception as exc:
            traceback.print_exc(file=sys.stderr)
            _send_internal_error(handler, exc)
        return True

    # ── Phase 10: Zero-Human Autonomous Kaizen Director (POST) ────────────────
    if path == "/api/kaizen/scout/run":
        try:
            cp = handler._cp()
            cp.ensure_initialized()
            max_trials = srv._parse_int_param(body.get("max_arena_trials"), 3, min_val=0, max_val=10, name="max_arena_trials")
            res = cp.scout.run_daily_scout(
                trigger_source="dashboard",
                dry_run=bool(body.get("dry_run", False)),
                max_arena_trials=max_trials,
            )
            handler._json_response(res)
        except (ValueError, TypeError) as exc:
            handler._json_response({"ok": False, "error": str(exc)}, status=400)
        except StorageGuardError as exc:
            handler._json_response({"ok": False, "error": str(exc)}, status=503)
        except Exception as exc:
            traceback.print_exc(file=sys.stderr)
            _send_internal_error(handler, exc)
        return True

    if path == "/api/kaizen/scout/evaluate":
        try:
            cp = handler._cp()
            cp.ensure_initialized()
            repo_url = str(body.get("repo_url") or body.get("repo") or "").strip()
            slot_key = str(body.get("slot_key") or "").strip()
            res = cp.scout.evaluate_manual_repo(
                repo_url,
                slot_key=slot_key,
                run_arena=bool(body.get("run_arena", True)),
            )
            handler._json_response(res)
        except ValueError as exc:
            handler._json_response({"ok": False, "error": str(exc)}, status=400)
        except StorageGuardError as exc:
            handler._json_response({"ok": False, "error": str(exc)}, status=503)
        except Exception as exc:
            traceback.print_exc(file=sys.stderr)
            _send_internal_error(handler, exc)
        return True

    if path == "/api/kaizen/scout/prune":
        try:
            cp = handler._cp()
            cp.ensure_initialized()
            handler._json_response(cp.scout.enforce_anti_entropy_cleanup())
        except StorageGuardError as exc:
            handler._json_response({"ok": False, "error": str(exc)}, status=503)
        except Exception as exc:
            traceback.print_exc(file=sys.stderr)
            _send_internal_error(handler, exc)
        return True

    if path == "/api/kaizen/director":
        try:
            cp = handler._cp()
            cp.ensure_initialized()
            enabled = body.get("enabled") if "enabled" in body else None
            paused_reason = body.get("paused_reason") if "paused_reason" in body else None
            cap = body.get("daily_token_cap") if "daily_token_cap" in body else None
            max_cyc = body.get("max_cycles_per_day") if "max_cycles_per_day" in body else None
            max_par = body.get("max_parallel_cycles") if "max_parallel_cycles" in body else None
            focus_mode = body.get("focus_mode") if "focus_mode" in body else None
            mission_goal = body.get("mission_goal") if "mission_goal" in body else None
            res = cp.kaizen.set_director_config(
                enabled=bool(enabled) if enabled is not None else None,
                paused_reason=str(paused_reason) if paused_reason is not None else None,
                daily_token_cap=int(cap) if cap is not None else None,
                max_cycles_per_day=int(max_cyc) if max_cyc is not None else None,
                max_parallel_cycles=int(max_par) if max_par is not None else None,
                focus_mode=str(focus_mode) if focus_mode is not None else None,
                mission_goal=str(mission_goal) if mission_goal is not None else None,
            )
            handler._json_response(res)
        except (ValueError, TypeError) as exc:
            handler._json_response({"ok": False, "error": str(exc)}, status=400)
        except StorageGuardError as exc:
            handler._json_response({"ok": False, "error": str(exc)}, status=503)
        return True

    if path == "/api/kaizen/self-audit":
        try:
            cp = handler._cp()
            cp.ensure_initialized()
            days = srv._parse_int_param(body.get("lookback_days"), 14, min_val=1, max_val=90, name="lookback_days")
            if bool(body.get("signals_only", False)):
                res = cp.kaizen.refresh_factory_self_signals(lookback_days=days)
            else:
                res = cp.kaizen.run_factory_self_audit(
                    force=bool(body.get("force", True)),
                    lookback_days=days,
                )
            handler._json_response(res)
        except (ValueError, TypeError) as exc:
            handler._json_response({"ok": False, "error": str(exc)}, status=400)
        except StorageGuardError as exc:
            handler._json_response({"ok": False, "error": str(exc)}, status=503)
        except Exception as exc:
            traceback.print_exc(file=sys.stderr)
            _send_internal_error(handler, exc)
        return True

    if path.startswith("/api/kaizen/profiles/"):
        rest = path[len("/api/kaizen/profiles/"):].strip("/")
        parts = [unquote(p) for p in rest.split("/") if p]
        if len(parts) == 1:
            try:
                cp = handler._cp()
                cp.ensure_initialized()
                # Security: never allow client HTTP body to supply arbitrary shell verify_command
                # or escalate external repos to unattended auto_merge_main.
                safe_patch = {k: v for k, v in body.items() if k != "verify_command"}
                if parts[0] != "factory" and str(safe_patch.get("merge_policy") or "").strip() == "auto_merge_main":
                    safe_patch["merge_policy"] = "auto_branch"
                prof = cp.kaizen.upsert_profile(parts[0], safe_patch)
                handler._json_response({"ok": True, "profile": prof})
            except (ValueError, TypeError) as exc:
                handler._json_response({"ok": False, "error": str(exc)}, status=400)
            except StorageGuardError as exc:
                handler._json_response({"ok": False, "error": str(exc)}, status=503)
        else:
            handler._json_response({"ok": False, "error": "Not found"}, status=404)
        return True

    if path == "/api/kaizen/observe":
        try:
            cp = handler._cp()
            cp.ensure_initialized()
            slug = str(body.get("project") or body.get("project_slug") or "").strip()
            if not slug:
                handler._json_response({"ok": False, "error": "project is required"}, status=400)
                return True
            res = cp.kaizen.observe_project(
                slug,
                run_checks=bool(body.get("run_checks", True)),
                run_lint=bool(body.get("run_lint", False)),
                run_build=bool(body.get("run_build", False)),
                write_symbol_index=bool(body.get("write_symbol_index", True)),
            )
            handler._json_response(res)
        except FileNotFoundError as exc:
            handler._json_response({"ok": False, "error": str(exc)}, status=404)
        except (ValueError, TypeError) as exc:
            handler._json_response({"ok": False, "error": str(exc)}, status=400)
        except StorageGuardError as exc:
            handler._json_response({"ok": False, "error": str(exc)}, status=503)
        except Exception as exc:
            traceback.print_exc(file=sys.stderr)
            _send_internal_error(handler, exc)
        return True

    if path == "/api/kaizen/cycle":
        try:
            cp = handler._cp()
            cp.ensure_initialized()
            slug = str(body.get("project") or body.get("project_slug") or "").strip()
            if not slug:
                handler._json_response({"ok": False, "error": "project is required"}, status=400)
                return True
            opp_id = str(body.get("opportunity_id") or "").strip() or None
            axis = str(body.get("axis") or "").strip() or None
            dry_run = bool(body.get("dry_run", False))
            force_res = bool(body.get("force", False))
            if bool(body.get("sync", False)):
                res = cp.kaizen.run_cycle(
                    slug,
                    opportunity_id=opp_id,
                    axis=axis,
                    dry_run=dry_run,
                    force_resource=force_res,
                    bypass_kill_switch=True,
                )
                handler._json_response(res)
            else:
                active_mission = cp.kaizen._find_active_mission_for_project(slug)
                if active_mission is not None:
                    handler._json_response({
                        "ok": True,
                        "dispatched": False,
                        "deferred": True,
                        "reason": "active_mission_in_progress",
                        "mission_id": active_mission["id"],
                        "project_slug": slug,
                    })
                    return True
                admitted, defer_reason, gov_eval = cp.kaizen.check_resource_admission(force_resource=force_res)
                if not admitted:
                    handler._json_response({
                        "ok": True,
                        "dispatched": False,
                        "deferred": True,
                        "reason": defer_reason,
                        "governor": gov_eval,
                        "project_slug": slug,
                    })
                    return True
                dispatched = cp.kaizen.trigger_async_cycle(
                    slug,
                    opportunity_id=opp_id,
                    axis=axis,
                    dry_run=dry_run,
                    force_resource=force_res,
                )
                handler._json_response({"ok": True, "dispatched": dispatched, "project_slug": slug})
        except FileNotFoundError as exc:
            handler._json_response({"ok": False, "error": str(exc)}, status=404)
        except (ValueError, TypeError) as exc:
            handler._json_response({"ok": False, "error": str(exc)}, status=400)
        except StorageGuardError as exc:
            handler._json_response({"ok": False, "error": str(exc)}, status=503)
        except Exception as exc:
            traceback.print_exc(file=sys.stderr)
            _send_internal_error(handler, exc)
        return True

    if path == "/api/kaizen/knowledge/refresh":
        try:
            cp = handler._cp()
            cp.ensure_initialized()
            lim = int(body.get("limit_per_source") or 8)
            handler._json_response(cp.scout.refresh_multi_source_knowledge_radar(limit_per_source=lim))
        except StorageGuardError as exc:
            handler._json_response({"ok": False, "error": str(exc)}, status=503)
        except Exception as exc:
            traceback.print_exc(file=sys.stderr)
            _send_internal_error(handler, exc)
        return True

    if path == "/api/kaizen/scan-projects":
        try:
            actor = _resolve_authenticated_actor(handler, srv)
            allowed, retry_after = _check_ops_rate_limit("scan_projects", actor.principal, min_interval_seconds=10.0)
            if not allowed:
                handler._json_response(
                    {"ok": False, "error": f"Rate limited; retry after {retry_after}s", "retry_after_seconds": retry_after},
                    status=429,
                )
                return True
            cp = handler._cp()
            cp.ensure_initialized()
            slug = str(body.get("project") or body.get("project_slug") or "").strip()
            include_factory = bool(body.get("include_factory", True))
            res = cp.kaizen.scan_active_projects_for_proposals(
                project_slug=slug,
                include_factory=include_factory,
            )
            handler._json_response(res)
        except PermissionError as exc:
            handler._json_response({"ok": False, "error": str(exc)}, status=403)
        except StorageGuardError as exc:
            handler._json_response({"ok": False, "error": str(exc)}, status=503)
        except Exception as exc:
            traceback.print_exc(file=sys.stderr)
            _send_internal_error(handler, exc)
        return True

    if path == "/api/knowledge/mine-sessions":
        try:
            actor = _resolve_authenticated_actor(handler, srv)
            allowed, retry_after = _check_ops_rate_limit("mine_sessions", actor.principal, min_interval_seconds=10.0)
            if not allowed:
                handler._json_response(
                    {"ok": False, "error": f"Rate limited; retry after {retry_after}s", "retry_after_seconds": retry_after},
                    status=429,
                )
                return True
            from control_plane.antigravity_miner import list_knowledge_patterns, mine_antigravity_sessions

            cp = handler._cp()
            cp.ensure_initialized()
            # Security: NEVER accept app_data_dir from HTTP body — always use canonical allowlisted root.
            res = mine_antigravity_sessions(cp.db)
            res["patterns"] = list_knowledge_patterns(cp.db, limit=50)
            handler._json_response(res)
        except PermissionError as exc:
            handler._json_response({"ok": False, "error": str(exc)}, status=403)
        except StorageGuardError as exc:
            handler._json_response({"ok": False, "error": str(exc)}, status=503)
        except Exception as exc:
            traceback.print_exc(file=sys.stderr)
            _send_internal_error(handler, exc)
        return True

    if path.startswith("/api/kaizen/proposals/"):
        rest = path[len("/api/kaizen/proposals/"):].strip("/")
        parts = [unquote(p) for p in rest.split("/") if p]
        if len(parts) == 2 and parts[1] in ("approve", "reject", "reopen"):
            proposal_id, action = parts[0], parts[1]
            try:
                actor = _resolve_authenticated_actor(handler, srv)
                cp = handler._cp()
                cp.ensure_initialized()
                exp_ver_raw = body.get("expected_version")
                exp_ver = int(exp_ver_raw) if exp_ver_raw is not None and str(exp_ver_raw).strip() != "" else None
                if action == "approve":
                    res = cp.kaizen.approve_proposal(
                        proposal_id,
                        actor_ctx=actor,
                        expected_version=exp_ver,
                        note=str(body.get("note") or ""),
                    )
                elif action == "reject":
                    res = cp.kaizen.reject_proposal(
                        proposal_id,
                        actor_ctx=actor,
                        reason=str(body.get("reason") or ""),
                        expected_version=exp_ver,
                    )
                else:
                    res = cp.kaizen.reopen_proposal(
                        proposal_id,
                        actor_ctx=actor,
                        reason=str(body.get("reason") or "reopened_from_ui"),
                    )
                handler._json_response(res, status=200 if res.get("ok") else 409)
            except PermissionError as exc:
                handler._json_response({"ok": False, "error": str(exc)}, status=403)
            except (ValueError, TypeError) as exc:
                handler._json_response({"ok": False, "error": str(exc)}, status=400)
            except StorageGuardError as exc:
                handler._json_response({"ok": False, "error": str(exc)}, status=503)
            except Exception as exc:
                traceback.print_exc(file=sys.stderr)
                _send_internal_error(handler, exc)
            return True

    if path == "/api/kaizen/sync-merge-deploy":
        try:
            actor = _resolve_authenticated_actor(handler, srv)
            cp = handler._cp()
            cp.ensure_initialized()
            project_slug = str(body.get("project_slug") or body.get("project") or "factory").strip() or "factory"
            sync_target = str(body.get("sync_target") or "main").strip().lower()
            res = cp.kaizen.request_sync_merge_deploy(
                project_slug,
                sync_target=sync_target,
                actor_ctx=actor,
            )
            status_code = 200 if res.get("ok") else (409 if res.get("dirty_paths") else 409)
            handler._json_response(res, status=status_code)
        except PermissionError as exc:
            handler._json_response({"ok": False, "error": str(exc)}, status=403)
        except (ValueError, FileNotFoundError) as exc:
            handler._json_response({"ok": False, "error": str(exc)}, status=400)
        except StorageGuardError as exc:
            handler._json_response({"ok": False, "error": str(exc)}, status=503)
        except Exception as exc:
            traceback.print_exc(file=sys.stderr)
            _send_internal_error(handler, exc)
        return True

    if path.startswith("/api/kaizen/cycles/"):
        rest = path[len("/api/kaizen/cycles/"):].strip("/")
        parts = [unquote(p) for p in rest.split("/") if p]
        if len(parts) == 2 and parts[1] in ("approve", "reject", "requeue"):
            cycle_id, action = parts[0], parts[1]
            try:
                actor = _resolve_authenticated_actor(handler, srv)
                cp = handler._cp()
                cp.ensure_initialized()
                if action == "approve":
                    res = cp.kaizen.approve_merge_cycle(
                        cycle_id,
                        actor_ctx=actor,
                        push_main=bool(body.get("push_main", True)),
                    )
                elif action == "requeue":
                    res = cp.kaizen.requeue_conflict_cycle(
                        cycle_id,
                        actor_ctx=actor,
                    )
                else:
                    res = cp.kaizen.reject_merge_cycle(
                        cycle_id,
                        actor_ctx=actor,
                        reason=str(body.get("reason") or "Rejected from Control Plane UI"),
                    )
                handler._json_response(res, status=200 if res.get("ok") else 409)
            except PermissionError as exc:
                handler._json_response({"ok": False, "error": str(exc)}, status=403)
            except (ValueError, FileNotFoundError) as exc:
                handler._json_response({"ok": False, "error": str(exc)}, status=400)
            except StorageGuardError as exc:
                handler._json_response({"ok": False, "error": str(exc)}, status=503)
            except Exception as exc:
                traceback.print_exc(file=sys.stderr)
                _send_internal_error(handler, exc)
            return True

    return False
