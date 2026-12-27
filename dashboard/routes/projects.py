"""Projects, Storage Guard, Health, Features, Knowledge & Resources HTTP routes."""

from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path
from typing import Any
from urllib.parse import unquote

_PROJ_FILES_CACHE_LOCK = threading.Lock()
_PROJ_FILES_CACHE: dict[tuple[str, bool], tuple[float, list[tuple[str, str]]]] = {}
_PROJ_FILES_TTL = 20.0
_PROJ_FILES_MAX_INDEXED = 6000
_BLOCKED_FILE_EXTS = (".pem", ".key", ".p8", ".p12", ".pfx", ".jks", ".enc", ".session", ".keystore")
_BLOCKED_FILE_NAMES = {
    "tool-connectors-config.json", "ai-cli-config.json",
    "ai-cli-runs.json", "dashboard-auth.json",
}
_BASE_SKIP_DIRS = {
    ".git", "node_modules", ".next", "dist", "build", ".venv", "venv",
    "__pycache__", ".turbo", ".cache", ".wrangler", "coverage", "vendor",
    "Backups", "admin-data", "credentials", "chrome-profiles", ".pnpm-store",
}


def _list_project_files_cached(slug: str, proj_dir: Path, *, include_env: bool) -> list[tuple[str, str]]:
    """Return cached list of (rel_posix, rel_lower) using fast os.scandir with symlink-escape protection."""
    now = time.monotonic()
    key = (f"{slug}:{proj_dir}", include_env)
    with _PROJ_FILES_CACHE_LOCK:
        hit = _PROJ_FILES_CACHE.get(key)
        if hit and (now - hit[0]) < _PROJ_FILES_TTL:
            return hit[1]
    skip_dirs = _BASE_SKIP_DIRS | ({"projects", "archive", "releases", "sandbox"} if slug == "factory" else set())
    root_resolved = proj_dir.resolve()
    root_ignore: set[str] = set()
    ign_file = root_resolved / ".sfignore"
    if ign_file.is_file():
        try:
            for raw in ign_file.read_text(encoding="utf-8", errors="ignore").splitlines():
                line = raw.strip().strip("/")
                if line and not line.startswith("#") and "/" not in line and "\\" not in line:
                    root_ignore.add(line)
        except OSError:
            pass
    entries: list[tuple[str, str]] = []

    def _walk(cur_path: str, rel_prefix: str) -> None:
        if len(entries) >= _PROJ_FILES_MAX_INDEXED:
            return
        try:
            with os.scandir(cur_path) as it:
                dirs: list[tuple[str, str]] = []
                files: list[str] = []
                for de in it:
                    name = de.name
                    try:
                        if de.is_symlink():
                            continue
                        if de.is_dir(follow_symlinks=False):
                            if name not in skip_dirs and not name.startswith((".chrome-", ".venv")) and not (rel_prefix == "" and name in root_ignore):
                                dirs.append((name, de.path))
                        elif de.is_file(follow_symlinks=False):
                            if (
                                (not include_env and name.startswith(".env"))
                                or name in _BLOCKED_FILE_NAMES
                                or name.endswith(_BLOCKED_FILE_EXTS)
                            ):
                                continue
                            files.append(name)
                    except OSError:
                        continue
        except OSError:
            return
        files.sort()
        for fn in files:
            rel = f"{rel_prefix}{fn}" if rel_prefix else fn
            entries.append((rel, rel.lower()))
            if len(entries) >= _PROJ_FILES_MAX_INDEXED:
                return
        dirs.sort(key=lambda pair: pair[0])
        for dn, dpath in dirs:
            _walk(dpath, f"{rel_prefix}{dn}/" if rel_prefix else f"{dn}/")
            if len(entries) >= _PROJ_FILES_MAX_INDEXED:
                return

    _walk(str(root_resolved), "")
    with _PROJ_FILES_CACHE_LOCK:
        _PROJ_FILES_CACHE[key] = (time.monotonic(), entries)
        if len(_PROJ_FILES_CACHE) > 32:
            _PROJ_FILES_CACHE.pop(next(iter(_PROJ_FILES_CACHE)), None)
    return entries

from control_plane.contracts import (
    BudgetExceededError,
    ConcurrencyLimitError,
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
                pref = cp.db.get_project_by_slug(parts[0])
                if not pref:
                    handler._json_response({"ok": False, "error": f"Unknown project: {parts[0]}"}, status=404)
                else:
                    feat = params.get("feature", [""])[0].strip() or None
                    st = params.get("status", [""])[0].strip() or "active"
                    convs = cp.chat.list_conversations(
                        project_id=pref["project_id"],
                        feature_id=feat,
                        status=st,
                        limit=limit,
                    )
                    active_jobs_by_conv = {
                        str(j["conversation_id"]): {
                            "job_id": j["job_id"],
                            "status": j["status"],
                            "mode": j.get("mode") or "standard",
                            "stage": j.get("stage") or "",
                            "detached": bool(j.get("detached", False)),
                        }
                        for j in srv._list_active_chat_jobs(project_slug=parts[0], summary_only=True)
                        if j.get("conversation_id")
                    }
                    handler._json_response({
                        "ok": True,
                        "project": parts[0],
                        "conversations": convs,
                        "active_jobs_by_conv": active_jobs_by_conv,
                    })
            except StorageGuardError as exc:
                handler._json_response({"ok": False, "error": str(exc)}, status=503)
        elif len(parts) == 2 and parts[1] == "files":
            q = params.get("q", [""])[0].strip().lower()
            include_env = params.get("include_env", ["0"])[0] in ("1", "true", "yes")
            try:
                limit = srv._parse_int_param(
                    params.get("limit", ["60"])[0],
                    60,
                    min_val=1,
                    max_val=200,
                    name="limit",
                )
            except ValueError as exc:
                handler._json_response({"ok": False, "error": str(exc)}, status=400)
                return True
            proj_dir = srv._resolve_safe_project(parts[0])
            if not proj_dir:
                handler._json_response({"ok": False, "error": f"Unknown project: {parts[0]}"}, status=404)
            else:
                indexed = _list_project_files_cached(parts[0], proj_dir, include_env=include_env)
                if not q:
                    matched = [rel for rel, _ in indexed[:limit]]
                else:
                    matched = []
                    for rel, rel_low in indexed:
                        if q in rel_low:
                            matched.append(rel)
                            if len(matched) >= limit:
                                break
                handler._json_response({"ok": True, "project": parts[0], "files": matched})
        else:
            handler._json_response({"ok": False, "error": "Not found"}, status=404)
        return True

    if path == "/api/health":
        handler._json_response(srv.api_health())
        return True
    if path == "/api/security/audit":
        check_remote = params.get("remote", ["0"])[0] in ("1", "true", "yes")
        force = params.get("refresh", ["0"])[0] in ("1", "true", "yes")
        res = srv.api_security_audit(check_remote=check_remote, force_refresh=force)
        handler._json_response(res, status=200 if res.get("ok") else 500)
        return True
    if path == "/api/storage":
        force = params.get("refresh", ["0"])[0] in ("1", "true", "yes")
        handler._json_response(srv.api_storage(force_refresh=force))
        return True
    if path == "/api/storage/summary":
        handler._json_response(srv.api_storage_summary())
        return True
    if path == "/api/storage/cleanup":
        force = params.get("refresh", ["0"])[0] in ("1", "true", "yes")
        handler._json_response(srv.api_storage_cleanup(force_refresh=force))
        return True
    if path == "/api/knowledge":
        auth_fn = getattr(handler, "_authenticate_request", None)
        auth_ctx = (auth_fn() or {}) if callable(auth_fn) else {}
        if not callable(auth_fn) or not auth_ctx.get("authenticated"):
            handler._json_response({"ok": False, "error": "Authentication required"}, status=403)
            return True
        handler._json_response(srv.api_knowledge())
        return True
    if path == "/api/chrome-profiles":
        handler._json_response(srv.api_chrome_profiles())
        return True
    if path == "/api/chrome-profiles/overview":
        force = params.get("refresh", ["0"])[0] in ("1", "true", "yes")
        handler._json_response(srv.api_chrome_overview(force=force))
        return True
    if path == "/api/chrome-profiles/processes":
        handler._json_response(srv.api_chrome_live_processes())
        return True
    if path == "/api/chrome-profiles/doctor":
        handler._json_response(srv.api_chrome_doctor())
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
        cp_inst = getattr(handler, "_control_plane_override", None) or srv._CONTROL_PLANE
        handler._json_response(srv.api_resources(params, cp=cp_inst))
        return True
    if path == "/api/resources/auto-select":
        try:
            q_body = {
                "query": params.get("q", params.get("query", [""]))[0],
                "project_slug": params.get("project", params.get("project_slug", [""]))[0],
                "limit": params.get("limit", ["5"])[0],
            }
            handler._json_response(srv.api_resources_auto_select(handler._cp(), q_body))
        except ValueError as exc:
            handler._json_response({"ok": False, "error": str(exc)}, status=400)
        except Exception as exc:
            status = 503 if type(exc).__name__ == "StorageGuardError" else 500
            handler._json_response({"ok": False, "error": str(exc)}, status=status)
        return True
    if path == "/api/resources/intelligence":
        try:
            handler._json_response(srv.api_resources_intelligence(handler._cp()))
        except Exception as exc:
            status = 503 if type(exc).__name__ == "StorageGuardError" else 500
            handler._json_response({"ok": False, "error": str(exc)}, status=status)
        return True
    if path == "/api/resources/labs":
        try:
            from control_plane.project_labs import list_project_labs
            cp = handler._cp()
            cp.ensure_initialized()
            project = str(params.get("project", [""])[0] or "").strip()
            status_f = str(params.get("status", [""])[0] or "").strip()
            inc_removed = str(params.get("include_removed", ["0"])[0] or "0").lower() in ("1", "true", "yes")
            limit = srv._parse_int_param(params.get("limit", ["50"])[0], 50, min_val=1, max_val=200, name="limit")
            offset = srv._parse_int_param(params.get("offset", ["0"])[0], 0, min_val=0, max_val=10000, name="offset")
            res = list_project_labs(
                cp.db,
                project_slug=project,
                status=status_f,
                include_removed=inc_removed,
                limit=limit,
                offset=offset,
            )
            handler._json_response({"ok": True, **res})
        except ValueError as exc:
            handler._json_response({"ok": False, "error": str(exc)}, status=400)
        except Exception as exc:
            status = 503 if type(exc).__name__ == "StorageGuardError" else 500
            handler._json_response({"ok": False, "error": str(exc)}, status=status)
        return True
    if path == "/api/resources/reviews":
        try:
            cp = handler._cp()
            cp.ensure_initialized()
            q = str(params.get("q", [""])[0] or "").strip()[:200]
            policy_state = str(params.get("policy_state", [""])[0] or "").strip()[:64]
            domain = str(params.get("domain", [""])[0] or "").strip()[:64]
            decision = str(params.get("decision", [""])[0] or "").strip()[:64]
            limit = srv._parse_int_param(params.get("limit", ["50"])[0], 50, min_val=1, max_val=200, name="limit")
            offset = srv._parse_int_param(params.get("offset", ["0"])[0], 0, min_val=0, max_val=10000, name="offset")
            handler._json_response(
                cp.resources.list_reviews_filtered(
                    q=q,
                    policy_state=policy_state,
                    domain=domain,
                    decision=decision,
                    limit=limit,
                    offset=offset,
                )
            )
        except ValueError as exc:
            handler._json_response({"ok": False, "error": str(exc)}, status=400)
        except Exception as exc:
            status = 503 if type(exc).__name__ == "StorageGuardError" else 500
            handler._json_response({"ok": False, "error": str(exc)}, status=status)
        return True
    if path == "/api/resources/radar":
        try:
            cp = handler._cp()
            cp.ensure_initialized()
            limit = srv._parse_int_param(
                params.get("limit", ["30"])[0],
                30,
                min_val=1,
                max_val=100,
                name="limit",
            )
            handler._json_response(cp.scout.get_knowledge_radar_status(limit=limit))
        except ValueError as exc:
            handler._json_response({"ok": False, "error": str(exc)}, status=400)
        except Exception as exc:
            status = 503 if type(exc).__name__ == "StorageGuardError" else 500
            handler._json_response({"ok": False, "error": str(exc)}, status=status)
        return True
    if path == "/api/resources/compare":
        handler._json_response(srv.api_resource_compare(params, cp=handler._cp()))
        return True
    if path == "/api/resources/top":
        try:
            handler._json_response(srv.api_top_resources(params, cp=handler._cp()))
        except ValueError as exc:
            handler._json_response({"ok": False, "error": str(exc)}, status=400)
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
            if not srv.FEATURE_ID_RE.match(parts[1]):
                handler._json_response({"ok": False, "error": "Invalid feature ID"}, status=400)
                return True
            try:
                limit = srv._parse_int_param(
                    params.get("limit", ["30"])[0],
                    30,
                    min_val=1,
                    max_val=500,
                    name="limit",
                )
            except ValueError as exc:
                handler._json_response({"ok": False, "error": str(exc)}, status=400)
                return True
            try:
                handler._json_response(handler._cp().list_feature_runs(parts[0], parts[1], limit=limit))
            except StorageGuardError as exc:
                handler._json_response({"ok": False, "error": str(exc)}, status=503)
            except (ValueError, TypeError) as exc:
                handler._json_response({"ok": False, "error": str(exc)}, status=400)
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
        handler._json_response(srv.api_resource_rate(body, cp=handler._cp()))
        return True
    if path == "/api/resources/tier":
        res = srv.api_resource_set_tier(body)
        handler._json_response(res, status=200 if res.get("ok") else 400)
        return True
    if path == "/api/resources/auto-select":
        try:
            handler._json_response(srv.api_resources_auto_select(handler._cp(), body))
        except ValueError as exc:
            handler._json_response({"ok": False, "error": str(exc)}, status=400)
        except Exception as exc:
            status = 503 if type(exc).__name__ == "StorageGuardError" else 500
            handler._json_response({"ok": False, "error": str(exc)}, status=status)
        return True
    if path == "/api/resources/apply":
        try:
            res = srv.api_resource_apply(handler._cp(), body)
            handler._json_response(res, status=200 if res.get("ok") else 400)
        except ValueError as exc:
            handler._json_response({"ok": False, "error": str(exc)}, status=400)
        except Exception as exc:
            status = 503 if type(exc).__name__ == "StorageGuardError" else 500
            handler._json_response({"ok": False, "error": str(exc)}, status=status)
        return True
    if path == "/api/resources/blueprint/distill":
        try:
            cp = handler._cp()
            cp.ensure_initialized()
            repo_url = str(body.get("repo_url") or body.get("repo_full_name") or body.get("repo") or "").strip()
            takeaway = str(body.get("custom_takeaway") or "").strip()
            handler._json_response(
                cp.scout.distill_repo_blueprint(
                    repo_url,
                    save_to_registry=bool(body.get("save_to_registry", True)),
                    save_to_kb=bool(body.get("save_to_kb", True)),
                    custom_takeaway=takeaway,
                )
            )
        except ValueError as exc:
            handler._json_response({"ok": False, "error": str(exc)}, status=400)
        except Exception as exc:
            status = 503 if type(exc).__name__ == "StorageGuardError" else 500
            handler._json_response({"ok": False, "error": str(exc)}, status=status)
        return True
    if path == "/api/resources/trial":
        handler._json_response(srv.api_resource_trial(body, cp=handler._cp()))
        return True
    if path == "/api/resources/rescan":
        res = srv.api_rescan(body.get("mode", "full"))
        if res.get("ok"):
            try:
                res["drift_sync"] = srv.sync_resource_drift_findings(handler._cp(), trigger_source="manual")
            except Exception:
                pass
        handler._json_response(res)
        return True
    if path == "/api/resources/enrich":
        res = srv.api_enrich(
            body.get("id", ""),
            bool(body.get("all", False)),
            only_missing=bool(body.get("only_missing", False)),
        )
        if res.get("ok"):
            try:
                res["drift_sync"] = srv.sync_resource_drift_findings(handler._cp(), trigger_source="manual")
            except Exception:
                pass
        handler._json_response(res)
        return True
    if path == "/api/resources/drift/check":
        try:
            res = srv.api_resources_drift_check(
                handler._cp(),
                rescan=bool(body.get("rescan", True)),
                enrich=bool(body.get("enrich", True)),
            )
            handler._json_response(res, status=200 if res.get("ok") else 500)
        except Exception as exc:
            status = 503 if type(exc).__name__ == "StorageGuardError" else 500
            handler._json_response({"ok": False, "error": str(exc)}, status=status)
        return True
    if path == "/api/resources/drift/sync":
        try:
            res = srv.sync_resource_drift_findings(handler._cp(), trigger_source="manual")
            handler._json_response(res)
        except Exception as exc:
            status = 503 if type(exc).__name__ == "StorageGuardError" else 500
            handler._json_response({"ok": False, "error": str(exc)}, status=status)
        return True
    if path == "/api/resources/drift/remediate":
        try:
            res = srv.api_resources_drift_remediate(handler._cp(), body)
            handler._json_response(res, status=200 if res.get("ok") else 400)
        except ValueError as exc:
            handler._json_response({"ok": False, "error": str(exc)}, status=400)
        except Exception as exc:
            status = 503 if type(exc).__name__ == "StorageGuardError" else 500
            handler._json_response({"ok": False, "error": str(exc)}, status=status)
        return True
    if path == "/api/resources/sync-starred":
        try:
            cp = handler._cp()
            cp.ensure_initialized()
            limit = srv._parse_int_param(body.get("limit"), 30, min_val=1, max_val=100, name="limit")
            handler._json_response(cp.scout.sync_user_starred_repos(limit=limit))
        except ValueError as exc:
            handler._json_response({"ok": False, "error": str(exc)}, status=400)
        except Exception as exc:
            status = 503 if type(exc).__name__ == "StorageGuardError" else 500
            handler._json_response({"ok": False, "error": str(exc)}, status=status)
        return True
    if path == "/api/resources/scout/run":
        try:
            cp = handler._cp()
            cp.ensure_initialized()
            max_trials = srv._parse_int_param(body.get("max_arena_trials"), 3, min_val=0, max_val=10, name="max_arena_trials")
            inc_starred = body.get("include_starred") if "include_starred" in body else None
            handler._json_response(
                cp.scout.run_daily_scout(
                    trigger_source="resources_ui",
                    dry_run=bool(body.get("dry_run", False)),
                    max_arena_trials=max_trials,
                    include_starred=bool(inc_starred) if inc_starred is not None else None,
                )
            )
        except ValueError as exc:
            handler._json_response({"ok": False, "error": str(exc)}, status=400)
        except Exception as exc:
            status = 503 if type(exc).__name__ == "StorageGuardError" else 500
            handler._json_response({"ok": False, "error": str(exc)}, status=status)
        return True
    if path == "/api/resources/scout/goal":
        try:
            from control_plane.resource_policy import resolve_project_scope
            cp = handler._cp()
            cp.ensure_initialized()
            goal = str(body.get("goal") or "").strip()
            pslug = str(body.get("project_slug") or body.get("project") or "").strip()
            if pslug and pslug != "factory":
                pslug = resolve_project_scope(cp.db, pslug).project_slug
            max_res = srv._parse_int_param(body.get("max_results"), 8, min_val=1, max_val=15, name="max_results")
            handler._json_response(
                cp.scout.discover_by_goal(
                    goal,
                    max_results=max_res,
                    project_slug=pslug,
                    run_pre_audit=bool(body.get("run_pre_audit", False)),
                )
            )
        except PermissionError as exc:
            handler._json_response({"ok": False, "error": str(exc)}, status=403)
        except ValueError as exc:
            handler._json_response({"ok": False, "error": str(exc)}, status=400)
        except Exception as exc:
            status = 503 if type(exc).__name__ == "StorageGuardError" else 500
            handler._json_response({"ok": False, "error": str(exc)}, status=status)
        return True
    if path == "/api/resources/scout/evaluate":
        try:
            cp = handler._cp()
            cp.ensure_initialized()
            repo_url = str(body.get("repo_url") or body.get("repo") or "").strip()
            slot_key = str(body.get("slot_key") or "").strip()
            if body.get("pre_audit_only"):
                handler._json_response(cp.scout.inspect_repo_remote(repo_url))
            else:
                handler._json_response(
                    cp.scout.evaluate_manual_repo(
                        repo_url,
                        slot_key=slot_key,
                        run_arena=bool(body.get("run_arena", True)),
                    )
                )
        except ValueError as exc:
            handler._json_response({"ok": False, "error": str(exc)}, status=400)
        except Exception as exc:
            status = 503 if type(exc).__name__ == "StorageGuardError" else 500
            handler._json_response({"ok": False, "error": str(exc)}, status=status)
        return True
    if path == "/api/resources/scout/promote":
        try:
            cp = handler._cp()
            cp.ensure_initialized()
            repo_url = str(body.get("repo_full_name") or body.get("repo_url") or body.get("repo") or "").strip()
            slot_key = str(body.get("slot_key") or "").strip()
            handler._json_response(
                cp.scout.promote_candidate(
                    repo_url,
                    slot_key=slot_key,
                    install_wrapper=bool(body.get("install_wrapper", False)),
                )
            )
        except ValueError as exc:
            handler._json_response({"ok": False, "error": str(exc)}, status=400)
        except Exception as exc:
            status = 503 if type(exc).__name__ == "StorageGuardError" else 500
            handler._json_response({"ok": False, "error": str(exc)}, status=status)
        return True
    if path == "/api/resources/scout/install":
        try:
            cp = handler._cp()
            cp.ensure_initialized()
            slot_key = str(body.get("slot_key") or "").strip()
            resource_id = str(body.get("resource_id") or "").strip()
            handler._json_response(cp.scout.install_slot_wrapper(slot_key, resource_id))
        except ValueError as exc:
            handler._json_response({"ok": False, "error": str(exc)}, status=400)
        except Exception as exc:
            status = 503 if type(exc).__name__ == "StorageGuardError" else 500
            handler._json_response({"ok": False, "error": str(exc)}, status=status)
        return True
    if path == "/api/resources/scout/reject":
        try:
            cp = handler._cp()
            cp.ensure_initialized()
            repo_url = str(body.get("repo_full_name") or body.get("repo_url") or body.get("repo") or "").strip()
            reason = str(body.get("reason") or "Rejected from Resource Intelligence UI").strip()
            handler._json_response(cp.scout.reject_candidate(repo_url, reason=reason))
        except ValueError as exc:
            handler._json_response({"ok": False, "error": str(exc)}, status=400)
        except Exception as exc:
            status = 503 if type(exc).__name__ == "StorageGuardError" else 500
            handler._json_response({"ok": False, "error": str(exc)}, status=status)
        return True
    if path == "/api/resources/scout/prune":
        try:
            cp = handler._cp()
            cp.ensure_initialized()
            handler._json_response(cp.scout.enforce_anti_entropy_cleanup())
        except Exception as exc:
            status = 503 if type(exc).__name__ == "StorageGuardError" else 500
            handler._json_response({"ok": False, "error": str(exc)}, status=status)
        return True
    if path == "/api/resources/radar/refresh":
        try:
            cp = handler._cp()
            cp.ensure_initialized()
            lim = srv._parse_int_param(
                body.get("limit_per_source"),
                8,
                min_val=1,
                max_val=20,
                name="limit_per_source",
            )
            handler._json_response(cp.scout.refresh_multi_source_knowledge_radar(limit_per_source=lim))
        except ValueError as exc:
            handler._json_response({"ok": False, "error": str(exc)}, status=400)
        except Exception as exc:
            status = 503 if type(exc).__name__ == "StorageGuardError" else 500
            handler._json_response({"ok": False, "error": str(exc)}, status=status)
        return True
    if path == "/api/resources/ingest":
        try:
            from control_plane.resource_policy import resolve_project_scope
            cp = handler._cp()
            cp.ensure_initialized()
            repo_url = str(body.get("repo_url") or body.get("repo") or body.get("url") or "").strip()
            note = str(body.get("note") or body.get("custom_takeaway") or "").strip()
            pslug = str(body.get("project_slug") or body.get("project") or "").strip()
            if pslug:
                pslug = resolve_project_scope(cp.db, pslug).project_slug
            handler._json_response(cp.resources.ingest(repo_url, note=note, project_slug=pslug))
        except PermissionError as exc:
            handler._json_response({"ok": False, "error": str(exc)}, status=403)
        except ValueError as exc:
            handler._json_response({"ok": False, "error": str(exc)}, status=400)
        except Exception as exc:
            status = 503 if type(exc).__name__ == "StorageGuardError" else 500
            handler._json_response({"ok": False, "error": str(exc)}, status=status)
        return True
    if path == "/api/resources/ingest-batch":
        try:
            from control_plane.resource_intelligence import IdempotencyConflictError, IdempotencyInProgressError
            cp = handler._cp()
            cp.ensure_initialized()
            raw_repos = body.get("repos")
            if raw_repos is None:
                raw_repos = body.get("repo_urls") or body.get("text") or ""
            note = str(body.get("note") or "").strip()
            pslug = str(body.get("project_slug") or body.get("project") or "").strip()
            idem_key = str(
                body.get("idempotency_key")
                or handler.headers.get("Idempotency-Key")
                or ""
            ).strip()
            res = cp.resources.ingest_batch(
                raw_repos,
                note=note,
                project_slug=pslug,
                idempotency_key=idem_key,
            )
            handler._json_response(res)
        except IdempotencyInProgressError as exc:
            handler._json_response({"ok": False, "in_progress": True, "error": str(exc)}, status=409)
        except IdempotencyConflictError as exc:
            handler._json_response({"ok": False, "error": str(exc)}, status=409)
        except PermissionError as exc:
            handler._json_response({"ok": False, "error": str(exc)}, status=403)
        except ValueError as exc:
            handler._json_response({"ok": False, "error": str(exc)}, status=400)
        except Exception as exc:
            status = 503 if type(exc).__name__ == "StorageGuardError" else 500
            handler._json_response({"ok": False, "error": str(exc)}, status=status)
        return True
    if path == "/api/resources/labs/sync":
        try:
            from control_plane.project_labs import sync_project_labs
            from control_plane.resource_policy import resolve_project_scope
            cp = handler._cp()
            cp.ensure_initialized()
            pslug = str(body.get("project_slug") or body.get("project") or "").strip()
            if pslug:
                pslug = resolve_project_scope(cp.db, pslug).project_slug
            res = sync_project_labs(cp.db, cp.guard, sf_root=cp.sf_root, project_slug=pslug)
            try:
                cp.scout.sync_ai_tooling_index_markdown()
            except Exception:
                pass
            handler._json_response(res)
        except PermissionError as exc:
            handler._json_response({"ok": False, "error": str(exc)}, status=403)
        except ValueError as exc:
            handler._json_response({"ok": False, "error": str(exc)}, status=400)
        except Exception as exc:
            status = 503 if type(exc).__name__ == "StorageGuardError" else 500
            handler._json_response({"ok": False, "error": str(exc)}, status=status)
        return True
    if path == "/api/storage/refresh":
        handler._json_response(srv.api_storage(force_refresh=True))
        return True
    if path == "/api/storage/exception":
        res = srv.api_storage_exception(body)
        handler._json_response(res, status=200 if res.get("ok") else 400)
        return True
    if path == "/api/storage/cleanup/run":
        res = srv.api_storage_cleanup_run(body)
        handler._json_response(res, status=200 if res.get("ok") else 400)
        return True
    if path == "/api/storage/cleanup/policy":
        res = srv.api_storage_cleanup_policy(body)
        handler._json_response(res, status=200 if res.get("ok") else 400)
        return True
    if path == "/api/health/scan":
        handler._json_response(srv.api_health_scan())
        return True
    if path == "/api/security/backup-drill":
        res = srv.api_security_backup_drill()
        handler._json_response(res, status=200 if res.get("ok") else 400)
        return True
    if path == "/api/security/tokens/revoke":
        res = srv.api_security_revoke_token(body)
        handler._json_response(res, status=200 if res.get("ok") else 400)
        return True
    if path == "/api/chrome-profiles/create":
        res = srv.api_chrome_create(body)
        handler._json_response(res, status=201 if res.get("ok") else 400)
        return True
    if path == "/api/chrome-profiles/open":
        res = srv.api_chrome_open(body)
        handler._json_response(res, status=200 if res.get("ok") else 400)
        return True
    if path == "/api/chrome-profiles/close":
        res = srv.api_chrome_close(body)
        handler._json_response(res, status=200 if res.get("ok") else 400)
        return True
    if path == "/api/chrome-profiles/repair":
        res = srv.api_chrome_repair(body)
        status = int(res.get("status") or (200 if res.get("ok") else 400))
        handler._json_response(res, status=status)
        return True
    if path == "/api/chrome-profiles/routes":
        res = srv.api_chrome_save_routes(body)
        handler._json_response(res, status=200 if res.get("ok") else 400)
        return True
    if path == "/api/chrome-profiles/doctor":
        handler._json_response(srv.api_chrome_doctor())
        return True
    if path == "/api/chrome-profiles/processes/stop":
        res = srv.api_chrome_stop_process(body)
        status = int(res.get("status") or (200 if res.get("ok") else 400))
        handler._json_response(res, status=status)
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
            except (ValueError, TypeError, json.JSONDecodeError) as exc:
                handler._json_response({"ok": False, "error": str(exc)}, status=400)
            except StorageGuardError as exc:
                handler._json_response({"ok": False, "error": str(exc)}, status=503)
        elif len(parts) == 2 and parts[1] == "observe":
            trigger_source = str(body.get("trigger_source") or "manual").strip()
            if trigger_source not in {"event", "schedule", "manual"}:
                handler._json_response(
                    {"ok": False, "error": f"Invalid trigger_source: {trigger_source!r}"},
                    status=400,
                )
                return True
            try:
                cp = handler._cp()
                cp.ensure_initialized()
                res = cp.observer.observe_project(
                    parts[0],
                    trigger_source=trigger_source,
                    trigger_idempotency_key=body.get("trigger_idempotency_key"),
                )
                handler._json_response(res)
            except TypeError as exc:
                handler._json_response({"ok": False, "error": str(exc)}, status=400)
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
                if bool(body.get("require_admission", False)):
                    req_mode = "planning" if str(body.get("session_mode") or "").strip().lower() == "planning" else "chat"
                    cp.governor.assert_admission_available(kind=req_mode, persist=False)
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
            except ConcurrencyLimitError as exc:
                handler._json_response(
                    exc.to_dict(),
                    status=exc.http_status,
                    extra_headers={"Retry-After": str(exc.retry_after_seconds)},
                )
            except (ValueError, TypeError) as exc:
                handler._json_response({"ok": False, "error": str(exc)}, status=400)
            except StorageGuardError as exc:
                handler._json_response({"ok": False, "error": str(exc)}, status=503)
        else:
            handler._json_response({"ok": False, "error": "Not found"}, status=404)
        return True

    if path.startswith("/api/features/"):
        rest = path[len("/api/features/"):].strip("/")
        parts = [unquote(p) for p in rest.split("/") if p]
        if len(parts) == 3 and parts[2] in ("review", "benchmark", "runs", "fix"):
            if not srv.FEATURE_ID_RE.match(parts[1]):
                handler._json_response({"ok": False, "error": "Invalid feature ID"}, status=400)
                return True
        if len(parts) == 3 and parts[2] == "review":
            handler._json_response(srv.api_update_feature_review(parts[0], parts[1], body))
        elif len(parts) == 3 and parts[2] == "benchmark":
            handler._json_response(srv.api_update_feature_benchmark(parts[0], parts[1], body))
        elif len(parts) == 3 and parts[2] == "runs":
            try:
                res = handler._cp().start_feature_review(parts[0], parts[1], body)
                handler._json_response(res, status=202)
            except ConcurrencyLimitError as exc:
                handler._json_response(
                    exc.to_dict(),
                    status=exc.http_status,
                    extra_headers={"Retry-After": str(exc.retry_after_seconds)},
                )
            except LockConflictError as exc:
                handler._json_response({"ok": False, "error": str(exc)}, status=409)
            except PermissionError as exc:
                handler._json_response({"ok": False, "error": str(exc)}, status=403)
            except StorageGuardError as exc:
                handler._json_response({"ok": False, "error": str(exc)}, status=503)
            except (ValueError, TypeError, RuntimeError) as exc:
                handler._json_response({"ok": False, "error": str(exc)}, status=400)
        elif len(parts) == 3 and parts[2] == "fix":
            try:
                safe_body = {k: v for k, v in body.items() if k not in ("test_command", "lint_command")}
                res = handler._cp().start_feature_fix(parts[0], parts[1], safe_body)
                handler._json_response(res, status=202)
            except ConcurrencyLimitError as exc:
                handler._json_response(
                    exc.to_dict(),
                    status=exc.http_status,
                    extra_headers={"Retry-After": str(exc.retry_after_seconds)},
                )
            except (SandboxGateError, PermissionError) as exc:
                handler._json_response({"ok": False, "error": str(exc)}, status=403)
            except (LockConflictError, BudgetExceededError) as exc:
                handler._json_response({"ok": False, "error": str(exc)}, status=409)
            except StorageGuardError as exc:
                handler._json_response({"ok": False, "error": str(exc)}, status=503)
            except (ValueError, TypeError, RuntimeError) as exc:
                handler._json_response({"ok": False, "error": str(exc)}, status=400)
        else:
            handler._json_response({"ok": False, "error": "Not found"}, status=404)
        return True

    return False
