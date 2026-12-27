"""Read-only permission inventory. Never export keys, headers, cookies or profile identities."""
import argparse
import collections
import contextlib
import datetime
import importlib.metadata
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
_SCRIPTS = str(Path(__file__).resolve().parent)
if _SCRIPTS not in sys.path:
    sys.path.insert(0, _SCRIPTS)
sys.path.insert(0, str(ROOT / "dashboard"))
import factory_health as _factory_health
from resource_scoring import (
    compute_resource_evidence,
    index_trials_by_resource,
    summarize_resource_provenance,
)
import tool_connectors
from control_plane import docker_manager, github_scout, mission_backend, project_ai
from control_plane.project_labs import list_project_labs, sync_project_labs
from control_plane.resource_policy import (
    read_verified_runtime_artifact,
    resolve_project_scope,
    resolve_runtime_docs_dir,
)
from control_plane.storage_guard import StorageGuard


class _RoConnAdapter:
    """Read-only adapter matching ControlPlaneDB.connection() for zero-write artifact verification."""

    def __init__(self, conn: sqlite3.Connection):
        self._conn = conn

    @contextlib.contextmanager
    def connection(self):
        yield self._conn


def classify(item, blocked, watched):
    repo = github_scout._repo_key(item.get("url"))
    meta = (item.get("auto_metrics") or {}).get("data") or {}
    license_id = meta.get("license") or "unknown"
    names = {repo, item["id"].lower(), item["name"].lower()} - {""}
    if (names.intersection(blocked) or item.get("verdict") in ("replaced", "ineffective")
            or meta.get("archived") or item.get("archived") or (item.get("blueprint") or {}).get("safety_ok") is False):
        usage, share = "blocked", "blocked"
    elif repo in watched:
        usage, share = "watchlist", "blocked"
    else:
        usage = "candidate" if github_scout._auto_pickable(item, blocked, named=True) else "review"
        if item["type"] == "service":
            share = "service_terms"
        elif item["type"] in ("reference", "blueprint"):
            share = "reference_review"
        elif license_id in mission_backend.LICENSES:
            share = "verify_revision_and_notices"
        else:
            share = "license_review"
    return dict(id=item["id"], category=item["type"], usage=usage, license=license_id, redistribution=share)


def probe_connector(cid, cfg):
    """Only fixed identity commands. Never return provider responses or profile identifiers."""
    commands = {"github": ["gh", "auth", "status", "--hostname", "github.com"],
                "cloudflare": ["wrangler", "whoami"], "google_drive": ["rclone", "listremotes"]}
    if cid in commands:
        env = tool_connectors._build_probe_env()
        if not shutil.which(commands[cid][0], path=env["PATH"]):
            return "cli_missing"
        env.update(GH_NO_UPDATE_NOTIFIER="1", WRANGLER_SEND_METRICS="false", NO_COLOR="1")
        code, out, _ = tool_connectors._run_quick_cmd(commands[cid], env=env, timeout=15)
        if code:
            return "probe_failed"
        if cid == "google_drive":
            return "remote_config_only" if out else "no_remotes"
        if cid == "cloudflare" and not re.search(r"logged in with|authenticated with", out, re.I):
            return "identity_unconfirmed"
        return "identity_verified"
    statuses = []
    for profile in cfg.get("profiles") or []:
        if not profile.get("enabled", True) or not profile.get("id") or profile.get("account_type") == "agy_plugin":
            continue
        if cid == "telegram_bot":
            token = (profile.get("env_overrides") or {}).get("TELEGRAM_BOT_TOKEN")
            if token and token != tool_connectors.MASK_SENTINEL:
                statuses.append(tool_connectors._probe_telegram_bot_token(token)[0])
            else:
                statuses.append("missing")
        elif cid == "telegram_mtproto":
            settings = profile.get("env_overrides") or {}
            if settings.get("TELEGRAM_SESSION_FILE") or settings.get("TELEGRAM_SESSION_STRING"):
                statuses.append(tool_connectors._probe_telegram_mtproto_profile(profile_id=profile["id"])[0])
            else:
                statuses.append("missing")
        elif cid == "gmail_mcp":
            statuses.append(tool_connectors._probe_gmail_profile(profile_id=profile["id"])[0])
    if statuses:
        if all(s == "pass" for s in statuses):
            return "identity_verified"
        return "partial" if "pass" in statuses else "probe_failed"
    return "unverified"


def ownership_enforced():
    try:
        result = subprocess.run(["/sbin/mount"], capture_output=True, text=True, timeout=4, check=True)
        for line in result.stdout.splitlines():
            if " on /Volumes/WD_BLACK (" in line:
                return "noowners" not in line
    except (OSError, subprocess.SubprocessError):
        pass
    return None


def private_path(path):
    try:
        stat = path.stat()
        return path.resolve() == path and stat.st_uid == os.getuid() and not stat.st_mode & 0o077
    except OSError:
        return False


def direct_dependencies(root):
    """Inspect installed package metadata only. No builds, package imports or network resolution."""
    records = []

    def add(folder, ecosystem, name, license_id, version):
        license_id = str(license_id or "unknown")
        if "https://gsap.com/standard-license" in license_id:
            license_id = "GSAP Standard"
        elif not re.fullmatch(r"[a-zA-Z0-9 .()+-]{1,72}", license_id):
            license_id = "unknown"
        version = str(version or "")
        records.append(dict(folder=str(folder.relative_to(root)), ecosystem=ecosystem, package=name,
                            version=version if re.fullmatch(r"[a-zA-Z0-9.+_-]{1,80}", version) else None,
                            license=license_id, review="verify_notices" if license_id in mission_backend.LICENSES
                            else "manual_review"))

    for pattern in ("", "app", "app/*", "app/apps/*", "app/packages/*", "apps/*", "packages/*"):
        for folder in (root.glob(pattern) if pattern else [root]):
            if not folder.is_dir() or folder.resolve() != folder or folder.name.startswith(".") or folder.name == "node_modules":
                continue
            manifest = folder / "package.json"
            if manifest.is_file() and not manifest.is_symlink():
                data = json.loads(manifest.read_text())
                for name in sorted(set(data.get("dependencies", {})) | set(data.get("optionalDependencies", {}))):
                    if not re.fullmatch(r"(@[\w.-]+/)?[\w.-]+", name) or ".." in name:
                        continue
                    meta = {}
                    for parent in (folder, *folder.parents):
                        package = parent / "node_modules" / name / "package.json"
                        if package.is_file() and package.resolve().is_relative_to(root):
                            meta = json.loads(package.read_text())
                            break
                        if parent == root:
                            break
                    add(folder, "npm", name, meta.get("license"), meta.get("version"))
            req = folder / "requirements.txt"
            if req.is_file() and not req.is_symlink():
                paths = [str(p) for p in folder.glob(".venv/lib/python*/site-packages") if p.resolve().is_relative_to(root)]
                installed = {re.sub(r"[-_.]+", "-", d.name.lower()): d for d in importlib.metadata.distributions(path=paths)
                             if d.name and Path(d.locate_file("")).resolve().is_relative_to(root)}
                for line in req.read_text().splitlines():
                    match = re.match(r"^([a-zA-Z0-9_][\w.-]*)(?:[<>=!~\[;\s]|$)", line.strip())
                    if match:
                        name = match[1]
                        dist = installed.get(re.sub(r"[-_.]+", "-", name.lower()))
                        meta = dist.metadata if dist else {}
                        add(folder, "pip", name, meta.get("License-Expression") or meta.get("License"), meta.get("Version"))
    return records


def project_scope(project, connector, cfg, profiles, adapters):
    """A scoped inventory, not a permission grant. Never copy connector env or tokens."""
    if not project["ai_session_eligible"]:
        return "inactive_or_non_product"
    state = connector["runtime"]
    if state == "blocked" or not connector["enabled"]:
        return "blocked" if state == "blocked" else "disabled"
    if connector["id"] == "docker" and project["docker_policy"] == "disabled":
        return "denied"
    def applies(item):
        scope = item.get("scope") or "global"
        return scope == "global" or (scope == "projects" and project["slug"] in (item.get("projects") or []))
    if not applies(cfg) or (profiles and not any(applies(p) for p in profiles)):
        return "outside_project_scope"
    if isinstance(cfg.get("bound_adapters"), list) and not adapters.intersection(cfg["bound_adapters"]):
        return "no_verified_adapter"
    if state == "daemon_ready":
        return "managed_verify"
    if state == "identity_verified":
        return "identity_only"
    return state


def inventory(probe=False, bootstrap=False):
    directory = ROOT / "shared/resource-registry"
    guard = StorageGuard()
    guard.assert_volume_identity(require_writable=bool(bootstrap))
    runtime_docs_dir = resolve_runtime_docs_dir(guard)
    idx_path = runtime_docs_dir / "AI_TOOLING_INDEX.md"
    if bootstrap:
        from control_plane.db import ControlPlaneDB
        db_rw = ControlPlaneDB(guard)
        try:
            scout = github_scout.GitHubScoutEngine(db_rw, guard, sf_root=ROOT)
            scout.bootstrap_runtime_artifacts(force=True)
        finally:
            db_rw.close_all_connections()

    blocked: set[str] = set()
    artifact_integrity: dict = {"ok": False, "status": "unverified", "path": str(idx_path)}
    mgr = docker_manager.DockerEngineManager(sf_root=ROOT)
    current = mgr.status(force=True)
    with contextlib.closing(sqlite3.connect(project_ai.DB.as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        def rows(query):
            return [dict(r) for r in db.execute(query)]

        # Read-once O_NOFOLLOW verification of runtime AI_TOOLING_INDEX.md against SQLite digest
        try:
            ok_art, art_text, art_reason = read_verified_runtime_artifact(_RoConnAdapter(db), idx_path)
            artifact_integrity = {"ok": ok_art, "status": art_reason, "path": str(idx_path)}
            if ok_art and art_text and "## 4. Anti-List" in art_text:
                anti_section = art_text.split("## 4. Anti-List", 1)[1].split("## 5.", 1)[0]
                blocked.update(name.lower() for name in re.findall(r"^- `([^`]+)`", anti_section, re.M))
        except sqlite3.Error as exc:
            artifact_integrity = {"ok": False, "status": f"db_error:{type(exc).__name__}", "path": str(idx_path)}

        reviews = rows("SELECT repo,decision,sha,evidence_json FROM resource_reviews ORDER BY repo")
        candidates = rows("SELECT repo_full_name AS repo,track,status,archived FROM github_candidates ORDER BY repo")
        for r in reviews:
            ev_raw = r.pop("evidence_json", "{}")
            if r["decision"] != "screened":
                blocked.add(r["repo"].lower())
            else:
                try:
                    ev = json.loads(ev_raw or "{}")
                except (ValueError, TypeError):
                    ev = {}
                lt = ev.get("license_triage") if isinstance(ev, dict) else None
                if isinstance(lt, dict) and lt.get("requires_human_review") is True:
                    blocked.add(r["repo"].lower())
        blocked.update(r["repo"].lower() for r in candidates if r["archived"] or r["status"] in ("safety_failed", "rejected"))
        watched = {r["repo"].lower() for r in candidates if r["track"] == "idea_watchlist"}
        slots = rows("SELECT slot_key,role,resource_id,runnable_verified,install_path FROM capability_slot_entries ORDER BY slot_key")
        for s in slots:
            path = s.pop("install_path")
            s["path_present"] = bool(path and (ROOT / path).exists())
            s["blocked"] = s["resource_id"].lower() in blocked
        adapters = rows("SELECT adapter_id,verification_status,production_enabled FROM adapter_capabilities ORDER BY adapter_id")
        projects = rows("""SELECT slug,status,canonical_path,json_extract(env_network_policy_json,'$.docker') AS policy
                           FROM projects_ref LEFT JOIN project_policies USING(project_id) ORDER BY slug""")
        for p in projects:
            raw = json.loads(p.pop("policy") or "{}")
            policy = mgr.effective_project_policy(raw)
            p["docker_policy"] = policy["access"]
            p["docker_inherited"] = policy["inherited_global"]
            p["auto_start"] = policy["auto_start"]
            path = ROOT / p.pop("canonical_path")
            ext_root = _factory_health.resolve_registered_external_project(ROOT, p["slug"])
            p["ai_session_eligible"] = (
                p["status"] == "active"
                and path.is_dir()
                and not path.is_symlink()
                and path == path.resolve()
                and (path.is_relative_to(ROOT / "projects") or (ext_root is not None and path == ext_root))
            )
            if p["ai_session_eligible"]:
                p["direct_dependencies"] = direct_dependencies(path)
    reg_data = json.loads((directory / "registry.json").read_text())
    for item in reg_data.get("resources") or []:
        if isinstance(item, dict) and str(item.get("verdict") or "").lower() in ("replaced", "ineffective", "safety_failed"):
            if item.get("name"):
                blocked.add(str(item["name"]).strip().lower())
            rkey = github_scout._repo_key(item.get("url"))
            if rkey:
                blocked.add(rkey)
    trial_by_id = index_trials_by_resource(reg_data.get("trials"))
    raw_resources = reg_data.get("resources") or []
    reg_enriched = []
    for r in raw_resources:
        if not isinstance(r, dict):
            continue
        cls = classify(r, blocked, watched)
        safe_r = {**r, "deep_summary": {}} if cls["usage"] in ("blocked", "watchlist") else r
        ev = compute_resource_evidence(safe_r, trial_by_id)
        reg_enriched.append({**safe_r, "evidence": ev, "_classified": cls})
    registry = [
        {
            **r["_classified"],
            "usage_status": r["evidence"]["usage_status"],
            "score_basis": r["evidence"]["score_basis"],
            "benchmark_status": r["evidence"]["benchmark"]["status"],
            "observed_projects": r["evidence"]["observed_projects"],
        }
        for r in reg_enriched
    ]
    high_lev_enriched = [r for r in reg_enriched if r.get("leverage_tier") != "baseline"]
    registry_provenance = {
        "all": summarize_resource_provenance(reg_enriched),
        "high_leverage": summarize_resource_provenance(high_lev_enriched),
        "baseline_count": len(reg_enriched) - len(high_lev_enriched),
        "scan_target_count": int((reg_data.get("last_scan") or {}).get("projects_scanned") or 0),
    }
    catalog = tool_connectors.list_connectors()
    connectors = []
    config = tool_connectors._load_config().get("connectors", {})
    verified = {a["adapter_id"] for a in adapters if a["verification_status"] == "verified" and a["production_enabled"]}
    for c in catalog["connectors"]:
        profiles = [p for p in c.get("profiles", []) if p["enabled"]]
        state = "unverified" if c["enabled"] else "disabled"
        if c["status"] in ("needs_auth", "error"):
            state = c["status"]
        if c["id"] == "docker":
            state = "daemon_ready" if current["daemon_ready"] else "daemon_unavailable"
        if c["id"].lower() in blocked:
            state = "blocked"
        if probe and state == "unverified":
            state = probe_connector(c["id"], config.get(c["id"], {}))
        connectors.append(dict(id=c["id"], catalog=c["status"], enabled=c["enabled"], installed=c["installed"],
                               runtime=state, saved_test=(c.get("last_test") or {}).get("status", "none"),
                               profiles=[{"scope": p["scope"], "project_count": len(p["projects"])} for p in profiles]))
        for project in projects:
            if project["ai_session_eligible"]:
                project.setdefault("connector_scope", {})[c["id"]] = project_scope(
                    project, connectors[-1], config.get(c["id"], {}), profiles, verified)
    try:
        project_ai.provider()
        ai_configured = True
    except (ValueError, KeyError, TypeError, AttributeError, OSError, sqlite3.Error):
        ai_configured = False
    creds = ROOT / "shared/credentials"
    files = list(creds.glob("*.json"))
    private = {"ownership_enforced": ownership_enforced(), "factory_database": private_path(project_ai.DB),
               "credentials_directory": private_path(creds),
               "credential_files": bool(files) and all(private_path(p) for p in files),
               "chrome_profiles_directory": private_path(ROOT / "shared/chrome-profiles"),
               "connector_config": private_path(tool_connectors.CONFIG_PATH),
               "ai_config": private_path(ROOT / "dashboard/data/ai-cli-config.json")}
    return dict(time=datetime.datetime.now().astimezone().isoformat(), registry=registry,
                registry_provenance=registry_provenance, artifact_integrity=artifact_integrity,
                connectors=connectors,
                identity_checks_requested=probe, storage_checks=private,
                projects=projects, adapters=adapters, slots=slots, reviews=reviews, candidates=candidates,
                ai_configured=ai_configured, docker={k:current[k] for k in ("state","daemon_ready","desktop_socket_present")},
                templates=sorted(p.parent.name for p in (ROOT/"shared/templates").glob("*/template.json")),
                shared_libs={p.name: any(f.name not in (".gitkeep", ".DS_Store") for f in p.iterdir())
                             for p in (ROOT/"shared/libs").iterdir() if p.is_dir()})


def summary(report):
    for field, key in [("registry", "usage"), ("registry", "usage_status"), ("registry", "score_basis"),
                       ("registry", "benchmark_status"), ("registry", "redistribution"), ("connectors", "runtime"),
                       ("adapters", "verification_status"), ("projects", "status"), ("slots", "role"),
                       ("reviews", "decision"), ("candidates", "status")]:
        print(field, key, len(report[field]), dict(collections.Counter(r[key] for r in report[field])))
    prov = report.get("registry_provenance") or {}
    if prov:
        hl = prov.get("high_leverage") or {}
        print(
            "Registry scan",
            f"projects_scanned={prov.get('scan_target_count', 0)}",
            f"high_leverage={hl.get('total', 0)}",
            f"observed={hl.get('observed', 0)}",
            f"recorded={hl.get('recorded_evidence', 0)}",
            f"no_usage={hl.get('no_usage_evidence', 0)}",
            f"benchmarked={hl.get('benchmarked', 0)}",
        )
    print("Runtime index integrity", report.get("artifact_integrity"))
    print("Docker", report["docker"], "AI configured", report["ai_configured"])
    print("Eligible for local AI sessions", ", ".join(p["slug"] for p in report["projects"] if p["ai_session_eligible"]))
    print("Enabled connectors requiring attention", ", ".join(c["id"] for c in report["connectors"]
          if c["enabled"] and c["runtime"] not in ("daemon_ready", "identity_verified")))
    print("Storage checks", report["storage_checks"])
    for p in report["projects"]:
        if "direct_dependencies" in p:
            print(p["slug"], "direct dependencies", dict(collections.Counter(d["review"] for d in p["direct_dependencies"])))
    print("No redistribution approvals or credentials issued.")


def _cli_screen(argv):
    from control_plane.db import ControlPlaneDB
    from control_plane.resource_governor import ResourceGovernor
    from control_plane.resource_intelligence import ResourceIntelligence

    parser = argparse.ArgumentParser(prog="sf resources screen")
    parser.add_argument("action", choices=["screen"])
    parser.add_argument("repos", nargs="+", help="1..10 GitHub URLs or owner/repo slugs")
    parser.add_argument("--project", default="", help="Active project slug (e.g. content-factory)")
    parser.add_argument("--note", default="", help="Optional triage note")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)

    deduped: list[str] = []
    seen: set[str] = set()
    for raw in args.repos:
        full, _ = github_scout.parse_github_repo_full_name(raw)
        key = full.lower()
        if key not in seen:
            seen.add(key)
            deduped.append(full)
    if len(deduped) > 10:
        parser.error("Maximum 10 deduplicated repositories per screen call")

    guard = StorageGuard()
    guard.assert_volume_identity(require_writable=True)
    db = ControlPlaneDB(guard)
    try:
        pslug = str(args.project or "").strip()
        if pslug:
            scope = resolve_project_scope(db, pslug)
            pslug = scope.project_slug
        scout = github_scout.GitHubScoutEngine(db, guard, sf_root=ROOT)
        ri = ResourceIntelligence(scout, ResourceGovernor(db, guard))
        results = []
        for repo in deduped:
            try:
                res = ri.ingest(repo, note=args.note, project_slug=pslug)
                labs = list_project_labs(db, project_slug=pslug or None, limit=200).get("items") or []
                lab_match = next(
                    (it for it in labs if str(it.get("canonical_repo") or "").lower() == repo.lower()),
                    None,
                )
                results.append({**res, "project_lab": lab_match})
            except Exception as exc:
                results.append({"ok": False, "repo": repo, "error": str(exc)})
        payload = {"ok": all(r.get("ok") for r in results), "project_slug": pslug, "items": results}
        if args.json:
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        else:
            for item in results:
                if not item.get("ok"):
                    print(f"❌ {item.get('repo')}: {item.get('error')}")
                    continue
                lt = item.get("license_triage") or {}
                hf = item.get("host_fit") or {}
                lab = item.get("project_lab") or {}
                lab_tag = f" · lab={lab.get('project_slug')}:{lab.get('lab_status')}" if lab else ""
                print(
                    f"• {item.get('repo')} [{item.get('decision')} / {item.get('policy_state')}] "
                    f"license={lt.get('spdx_id', '?')} (review={lt.get('requires_human_review')}) "
                    f"m4={hf.get('apple_silicon_fit', 'unknown')} mode={hf.get('automation_mode', 'unknown')}{lab_tag}"
                )
        return 0 if payload["ok"] else 1
    except (ValueError, PermissionError, OSError) as exc:
        parser.error(str(exc))
    finally:
        db.close_all_connections()


def _cli_goal(argv):
    from control_plane.db import ControlPlaneDB

    parser = argparse.ArgumentParser(prog="sf resources goal")
    parser.add_argument("action", choices=["goal"])
    parser.add_argument("query", nargs="+", help="Natural-language goal (VI/EN)")
    parser.add_argument("--project", default="", help="Optional active project slug")
    parser.add_argument("--limit", type=int, default=8)
    parser.add_argument("--pre-audit", action="store_true")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)

    guard = StorageGuard()
    guard.assert_volume_identity(require_writable=True)
    db = ControlPlaneDB(guard)
    try:
        pslug = str(args.project or "").strip()
        if pslug and pslug != "factory":
            scope = resolve_project_scope(db, pslug)
            pslug = scope.project_slug
        scout = github_scout.GitHubScoutEngine(db, guard, sf_root=ROOT)
        res = scout.discover_by_goal(
            " ".join(args.query),
            max_results=max(1, min(15, args.limit)),
            project_slug=pslug,
            run_pre_audit=bool(args.pre_audit),
        )
        if args.json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
        else:
            print(f"Goal: {res.get('goal')}  (query: {res.get('normalized_query')})")
            if res.get("project_lab_matches"):
                print("\nProject Labs:")
                for item in res["project_lab_matches"]:
                    print(f"  - [{item['project_slug']}] {item['lab_slug']} ({item['lab_status']}) · {item['canonical_repo']} · pin={item['pin_drift_status']}")
            if res.get("local_recommendations"):
                print("\nLocal Champions / Registry:")
                for item in res["local_recommendations"]:
                    print(f"  - [{item.get('source')}] {item.get('name') or item.get('id')} — {item.get('reason', '')}")
            if res.get("github_candidates"):
                print("\nLive GitHub Candidates:")
                for item in res["github_candidates"]:
                    print(f"  - {item.get('repo_full_name')} ★{item.get('stars', 0)} [{item.get('track')}] — {str(item.get('description') or '')[:100]}")
            if res.get("error"):
                print(f"\n⚠️ GitHub note: {res['error']}")
        return 0 if res.get("ok") else 1
    except (ValueError, PermissionError, OSError) as exc:
        parser.error(str(exc))
    finally:
        db.close_all_connections()


def _cli_labs(argv):
    from control_plane.db import ControlPlaneDB

    parser = argparse.ArgumentParser(prog="sf resources labs")
    parser.add_argument("action", choices=["labs"])
    parser.add_argument("--project", default="", help="Optional active project slug")
    parser.add_argument("--status", default="", help="Filter by lab_status")
    parser.add_argument("--sync", action="store_true", help="Re-sync configs/lab-registry.json before listing")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)

    guard = StorageGuard()
    guard.assert_volume_identity(require_writable=bool(args.sync))
    db = ControlPlaneDB(guard)
    try:
        pslug = str(args.project or "").strip()
        if pslug:
            scope = resolve_project_scope(db, pslug)
            pslug = scope.project_slug
        sync_res = None
        if args.sync:
            sync_res = sync_project_labs(db, guard, sf_root=ROOT, project_slug=pslug or None)
        listing = list_project_labs(
            db,
            project_slug=pslug or None,
            status=str(args.status or "").strip() or None,
            limit=200,
        )
        payload = {"ok": True, **listing}
        if sync_res is not None:
            payload["sync"] = sync_res
        if args.json:
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        else:
            print(f"Tracked Project Labs: {payload['total']} (showing {len(payload['items'])})")
            for it in payload["items"]:
                lt = it.get("license_triage") or {}
                hf = it.get("host_fit") or {}
                print(
                    f"  - [{it['project_slug']}] {it['lab_slug']} ({it['lab_status']}) "
                    f"repo={it['canonical_repo'] or 'local'} pin={it['pin_drift_status']} "
                    f"head={it['head_decision'] or 'unscreened'} lic={lt.get('spdx_id', '?')} m4={hf.get('apple_silicon_fit', 'unknown')}"
                )
        return 0
    except (ValueError, PermissionError, OSError) as exc:
        parser.error(str(exc))
    finally:
        db.close_all_connections()


if __name__ == "__main__":
    if sys.argv[1:2] == ["screen"]:
        sys.exit(_cli_screen(sys.argv[1:]))
    if sys.argv[1:2] == ["goal"]:
        sys.exit(_cli_goal(sys.argv[1:]))
    if sys.argv[1:2] == ["labs"]:
        sys.exit(_cli_labs(sys.argv[1:]))
    if sys.argv[1:2] in (["run"],["supply"],["bench"]):
        from control_plane import resource_supply as supply
        parser = argparse.ArgumentParser(prog="sf resources")
        parser.add_argument("action",choices=["run","bench","supply"])
        parser.add_argument("operation",nargs="?",choices=list(supply.actions.SLOTS))
        args = parser.parse_args()
        try:
            with supply.local_service() as ri:
                if args.action=="run":
                    if not args.operation:
                        parser.error("run requires an operation and JSON stdin")
                    data = sys.stdin.buffer.read(2_000_001)
                    if len(data)>2_000_000:
                        parser.error("maximum input 2 MB")
                    res = supply.run(ri,args.operation,json.loads(data),"cli")
                elif args.action=="bench":
                    res = supply.refresh(ri,lambda:supply.admission(ri),force=True)
                    res["ok"] = len(res)==len(supply.actions.OPERATIONS) and all(t.get("passed")==3 for t in res.values())
                else:
                    with ri.db.connection() as conn:
                        res = supply.status(conn)
                    res["reserve_gaps"] = supply.reserve_gaps(ri.scout)
                print(json.dumps(res,ensure_ascii=False,indent=2))
                sys.exit(0 if res.get("ok",True) else 1)
        except (ValueError,OSError) as exc:
            parser.error(str(exc))
    if sys.argv[1:2] in (["review"], ["backfill"], ["find"]):
        import sf_resource_reviews
        sys.exit(sf_resource_reviews.main())
    parser = argparse.ArgumentParser()
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--project", help="Show the effective inventory for one active app")
    parser.add_argument("--probe", action="store_true", help="Check enabled CLI and local profile identities without sending messages")
    parser.add_argument("--bootstrap", action="store_true", help="Deterministically regenerate runtime-docs/ artifacts from SQLite")
    args = parser.parse_args()
    data = inventory(probe=args.probe, bootstrap=args.bootstrap)
    if args.project:
        match = next((p for p in data["projects"] if p["slug"] == args.project and p["ai_session_eligible"]), None)
        if match is None:
            parser.error("Expected an active app under projects/")
        if args.json:
            print(json.dumps({**match, "ai_configured": data["ai_configured"]}, ensure_ascii=False, indent=2))
        else:
            print(args.project, "AI configured", data["ai_configured"], "Docker", match["docker_policy"])
            for name, scope in match["connector_scope"].items():
                print(name, scope)
        sys.exit(0)
    if args.json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
    else:
        summary(data)
