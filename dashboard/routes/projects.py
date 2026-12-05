"""Projects, Storage Guard, Health, Features, Knowledge & Resources HTTP routes."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any
from urllib.parse import unquote

from control_plane.contracts import (
    BudgetExceededError,
    LockConflictError,
    SandboxGateError,
    StorageGuardError,
)
from control_plane.planning_chat import normalize_planning_config


def handle_projects_get(handler: Any, path: str, params: dict, srv: Any) -> bool:
    """Handle Projects, Storage, Health, Features, Knowledge, and Resources GET routes."""
    if path == "/api/projects":
        handler._json_response(srv.api_projects())
        return True

    if path == "/api/dashboard/summary":
        try:
            cp = handler._cp()
            cp.ensure_initialized()
        except Exception:
            cp = None
        handler._json_response(srv.api_dashboard_summary(cp=cp))
        return True

    if path.startswith("/api/projects/"):
        rest = path[len("/api/projects/"):].strip("/")
        parts = [unquote(p) for p in rest.split("/") if p]
        if len(parts) == 2 and parts[1] == "overview":
            force = params.get("refresh", ["0"])[0] in ("1", "true", "yes")
            handler._json_response(srv.api_project_overview(parts[0], force=force))
        elif len(parts) == 2 and parts[1] == "policy":
            try:
                cp = handler._cp()
                cp.ensure_initialized()
                pref = cp.db.get_project_by_slug(parts[0])
                if not pref:
                    handler._json_response({"ok": False, "error": f"Unknown project: {parts[0]}"}, status=404)
                else:
                    pol = cp.gov.get_or_create_project_policy(pref["project_id"])
                    handler._json_response({"ok": True, "project": parts[0], "policy": pol})
            except StorageGuardError as exc:
                handler._json_response({"ok": False, "error": str(exc)}, status=503)
        elif len(parts) == 2 and parts[1] == "conversations":
            try:
                cp = handler._cp()
                cp.ensure_initialized()
                pref = cp.db.get_project_by_slug(parts[0])
                if not pref:
                    handler._json_response({"ok": False, "error": f"Unknown project: {parts[0]}"}, status=404)
                else:
                    feat = params.get("feature", [""])[0].strip() or None
                    convs = cp.chat.list_conversations(project_id=pref["project_id"], feature_id=feat)
                    handler._json_response({"ok": True, "project": parts[0], "conversations": convs})
            except StorageGuardError as exc:
                handler._json_response({"ok": False, "error": str(exc)}, status=503)
        elif len(parts) == 2 and parts[1] == "files":
            q = params.get("q", [""])[0].strip().lower()
            limit = max(1, min(200, int(params.get("limit", ["60"])[0] or 60)))
            proj_dir = srv._resolve_safe_project(parts[0])
            if not proj_dir:
                handler._json_response({"ok": False, "error": f"Unknown project: {parts[0]}"}, status=404)
            else:
                skip_dirs = {
                    ".git", "node_modules", ".next", "dist", "build", ".venv", "venv",
                    "__pycache__", ".turbo", ".cache", ".wrangler", "coverage", "vendor",
                    "Backups", "admin-data", "credentials",
                }
                if parts[0] == "factory":
                    skip_dirs = skip_dirs | {"projects", "archive", "releases", "sandbox"}
                blocked_names = {
                    "tool-connectors-config.json", "ai-cli-config.json",
                    "ai-cli-runs.json", "dashboard-auth.json",
                }
                matched: list[str] = []
                for dp, dnames, fnames in os.walk(proj_dir):
                    dnames[:] = sorted(d for d in dnames if d not in skip_dirs and not d.startswith(".chrome-"))
                    for fn in sorted(fnames):
                        if (
                            fn.startswith(".env")
                            or fn in blocked_names
                            or fn.endswith((".pem", ".key", ".p8", ".p12", ".pfx", ".jks", ".enc", ".session"))
                        ):
                            continue
                        rel = (Path(dp) / fn).relative_to(proj_dir).as_posix()
                        if not q or q in rel.lower():
                            matched.append(rel)
                            if len(matched) >= limit:
                                break
                    if len(matched) >= limit:
                        break
                handler._json_response({"ok": True, "project": parts[0], "files": matched})
        else:
            handler._json_response({"ok": False, "error": "Not found"}, status=404)
        return True

    if path == "/api/health":
        handler._json_response(srv.api_health())
        return True
    if path == "/api/storage":
        force = params.get("refresh", ["0"])[0] in ("1", "true", "yes")
        handler._json_response(srv.api_storage(force_refresh=force))
        return True
    if path == "/api/storage/summary":
        handler._json_response(srv.api_storage_summary())
        return True
    if path == "/api/knowledge":
        handler._json_response(srv.api_knowledge())
        return True
    if path == "/api/chrome-profiles":
        handler._json_response(srv.api_chrome_profiles())
        return True
    if path == "/api/releases":
        handler._json_response(srv.api_releases())
        return True
    if path == "/api/standards":
        handler._json_response(srv.api_standards())
        return True
    if path == "/api/templates":
        handler._json_response(srv.factory_health.list_templates(srv.SF_ROOT))
        return True
    if path == "/api/resources":
        handler._json_response(srv.api_resources(params))
        return True
    if path == "/api/resources/compare":
        handler._json_response(srv.api_resource_compare(params))
        return True
    if path == "/api/resources/top":
        handler._json_response(srv.api_top_resources(params))
        return True
    if path == "/api/read-file":
        file_path = params.get("path", [""])[0]
        handler._json_response(srv.api_read_file(file_path))
        return True

    if path == "/api/features":
        handler._json_response(srv.api_features_overview())
        return True
    if path.startswith("/api/features/"):
        rest = path[len("/api/features/"):].strip("/")
        parts = [unquote(p) for p in rest.split("/") if p]
        if len(parts) == 1:
            handler._json_response(srv.api_project_features(parts[0]))
        elif len(parts) == 2 and parts[1] == "asset":
            handler._serve_feature_asset(parts[0], params.get("path", [""])[0])
        elif len(parts) == 3 and parts[2] == "runs":
            limit = int(params.get("limit", ["30"])[0] or 30)
            handler._json_response(handler._cp().list_feature_runs(parts[0], parts[1], limit=limit))
        else:
            handler._json_response({"ok": False, "error": "Not found"}, status=404)
        return True

    return False


def handle_projects_post(handler: Any, path: str, body: dict, srv: Any) -> bool:
    """Handle Projects, Storage, Health, Features, and Resources POST routes."""
    if path == "/api/projects/new":
        handler._json_response(srv.api_new_project(body))
        return True
    if path == "/api/resources/add":
        handler._json_response(srv.api_resource_add(body))
        return True
    if path == "/api/resources/rate":
        handler._json_response(srv.api_resource_rate(body))
        return True
    if path == "/api/resources/trial":
        handler._json_response(srv.api_resource_trial(body))
        return True
    if path == "/api/resources/rescan":
        handler._json_response(srv.api_rescan(body.get("mode", "full")))
        return True
    if path == "/api/resources/enrich":
        handler._json_response(srv.api_enrich(body.get("id", ""), bool(body.get("all", False))))
        return True
    if path == "/api/storage/refresh":
        handler._json_response(srv.api_storage(force_refresh=True))
        return True
    if path == "/api/storage/exception":
        res = srv.api_storage_exception(body)
        handler._json_response(res, status=200 if res.get("ok") else 400)
        return True
    if path == "/api/health/scan":
        handler._json_response(srv.api_health_scan())
        return True

    if path.startswith("/api/projects/"):
        rest = path[len("/api/projects/"):].strip("/")
        parts = [unquote(p) for p in rest.split("/") if p]
        if len(parts) == 2 and parts[1] == "policy":
            try:
                cp = handler._cp()
                cp.ensure_initialized()
                pref = cp.db.get_project_by_slug(parts[0])
                if not pref:
                    handler._json_response({"ok": False, "error": f"Unknown project: {parts[0]}"}, status=404)
                    return True
                pol = cp.gov.update_project_policy(pref["project_id"], body)
                handler._json_response({"ok": True, "project": parts[0], "policy": pol})
            except (ValueError, json.JSONDecodeError) as exc:
                handler._json_response({"ok": False, "error": str(exc)}, status=400)
            except StorageGuardError as exc:
                handler._json_response({"ok": False, "error": str(exc)}, status=503)
        elif len(parts) == 2 and parts[1] == "observe":
            try:
                cp = handler._cp()
                cp.ensure_initialized()
                res = cp.observer.observe_project(
                    parts[0],
                    trigger_source=str(body.get("trigger_source") or "manual"),
                    trigger_idempotency_key=body.get("trigger_idempotency_key"),
                )
                handler._json_response(res)
            except (ValueError, FileNotFoundError) as exc:
                handler._json_response({"ok": False, "error": str(exc)}, status=404)
            except StorageGuardError as exc:
                handler._json_response({"ok": False, "error": str(exc)}, status=503)
        elif len(parts) == 2 and parts[1] == "conversations":
            try:
                cp = handler._cp()
                cp.ensure_initialized()
                pref = cp.db.get_project_by_slug(parts[0])
                if not pref:
                    handler._json_response({"ok": False, "error": f"Unknown project: {parts[0]}"}, status=404)
                    return True
                raw_plan_cfg = body.get("planning_config") if isinstance(body.get("planning_config"), dict) else None
                norm_plan_cfg = None
                if raw_plan_cfg and raw_plan_cfg.get("participants"):
                    policy = cp.gov.get_or_create_project_policy(pref["project_id"])
                    norm_plan_cfg = normalize_planning_config(
                        raw_plan_cfg,
                        verified_adapters=cp.db.list_adapter_capabilities(),
                        allowed_adapters=policy.get("allowed_adapters") or None,
                    )
                conv = cp.chat.create_conversation(
                    project_id=pref["project_id"],
                    feature_id=body.get("feature_id"),
                    title=str(body.get("title") or ""),
                    session_mode=str(body.get("session_mode") or "standard"),
                    planning_config=norm_plan_cfg if norm_plan_cfg is not None else raw_plan_cfg,
                )
                handler._json_response({"ok": True, "conversation": conv}, status=201)
            except ValueError as exc:
                handler._json_response({"ok": False, "error": str(exc)}, status=400)
            except StorageGuardError as exc:
                handler._json_response({"ok": False, "error": str(exc)}, status=503)
        else:
            handler._json_response({"ok": False, "error": "Not found"}, status=404)
        return True

    if path.startswith("/api/features/"):
        rest = path[len("/api/features/"):].strip("/")
        parts = [unquote(p) for p in rest.split("/") if p]
        if len(parts) == 3 and parts[2] == "review":
            handler._json_response(srv.api_update_feature_review(parts[0], parts[1], body))
        elif len(parts) == 3 and parts[2] == "benchmark":
            handler._json_response(srv.api_update_feature_benchmark(parts[0], parts[1], body))
        elif len(parts) == 3 and parts[2] == "runs":
            try:
                res = handler._cp().start_feature_review(parts[0], parts[1], body)
                handler._json_response(res, status=202)
            except LockConflictError as exc:
                handler._json_response({"ok": False, "error": str(exc)}, status=409)
            except PermissionError as exc:
                handler._json_response({"ok": False, "error": str(exc)}, status=403)
            except StorageGuardError as exc:
                handler._json_response({"ok": False, "error": str(exc)}, status=503)
            except (ValueError, RuntimeError) as exc:
                handler._json_response({"ok": False, "error": str(exc)}, status=400)
        elif len(parts) == 3 and parts[2] == "fix":
            try:
                res = handler._cp().start_feature_fix(parts[0], parts[1], body)
                handler._json_response(res, status=202)
            except (SandboxGateError, PermissionError) as exc:
                handler._json_response({"ok": False, "error": str(exc)}, status=403)
            except (LockConflictError, BudgetExceededError) as exc:
                handler._json_response({"ok": False, "error": str(exc)}, status=409)
            except StorageGuardError as exc:
                handler._json_response({"ok": False, "error": str(exc)}, status=503)
            except (ValueError, RuntimeError) as exc:
                handler._json_response({"ok": False, "error": str(exc)}, status=400)
        else:
            handler._json_response({"ok": False, "error": "Not found"}, status=404)
        return True

    return False
