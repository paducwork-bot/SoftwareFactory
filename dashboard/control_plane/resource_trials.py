"""Automatic Docker-only trials of screened public revisions. No clone hooks, installs or production writes."""
from __future__ import annotations

import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import tempfile
import time
import urllib.request
import zipfile

from . import github_scout as gs
from .contracts import new_id, utc_now_iso
from .resource_policy import AUTO_ADOPT_LICENSES, internal_factory_core_authority, is_valid_sha40
from .resource_supply import lease, later
from .storage_guard import wd_temp_root

MAX_REPO_SIZE_KB = 65536
MAX_TREE_FILES = 20000


def has_supported_test_paths(tree_paths: list[str] | tuple[str, ...]) -> bool:
    """Match the exact test layouts runnable by `probe()` without downloading the ZIP."""
    for raw in tree_paths or ():
        if not isinstance(raw, str):
            continue
        p = raw.lstrip("./")
        parts = PurePosixPath(p).parts
        if not parts or "node_modules" in parts:
            continue
        if len(parts) == 2 and parts[0] == "tests" and parts[1].startswith("test_") and parts[1].endswith(".py"):
            return True
        if PurePosixPath(p).suffix in (".mjs", ".js", ".cjs") and ".test." in parts[-1]:
            return True
    return False


def trial_eligibility(evidence: object) -> tuple[bool, list[str]]:
    """Typed Python pre-filter for Docker trials using screened review evidence.

    Never weakens `_unpack` security checks; only avoids downloading archives
    that are already known to exceed unpack limits or lack supported test files.
    Missing fields on legacy/minimal fixtures default to eligible.
    """
    if isinstance(evidence, str):
        try:
            evidence = json.loads(evidence)
        except json.JSONDecodeError:
            return True, []
    if not isinstance(evidence, dict):
        return True, []

    reasons: list[str] = []
    if evidence.get("truncated") is True:
        reasons.append("truncated_tree")
    size_kb = evidence.get("size_kb")
    if isinstance(size_kb, (int, float)) and not isinstance(size_kb, bool) and size_kb > MAX_REPO_SIZE_KB:
        reasons.append("oversized_repo")
    structure = evidence.get("structure")
    if isinstance(structure, dict):
        files_count = structure.get("files_count")
        if isinstance(files_count, int) and not isinstance(files_count, bool) and files_count > MAX_TREE_FILES:
            reasons.append("too_many_files")
        if structure.get("has_tests") is False:
            reasons.append("no_tests_detected")
    if evidence.get("has_supported_tests") is False:
        reasons.append("no_supported_test_runner")
    return (len(reasons) == 0), reasons


def enabled(scout):
    # The legacy Arena (which may promote, install or use Seatbelt) remains independently disabled.
    if "SF_DISABLE_SCOUT_EXEC" in os.environ and gs.is_scout_exec_disabled():
        return False
    return scout.load_profiles_config().get("policy",{}).get("docker_trials") is True


def _unpack(path, dest, sha):
    with zipfile.ZipFile(path) as z:
        files = z.infolist()
        if z.comment != sha.encode() or not files:
            raise ValueError("invalid_revision")
        if len(files)>20000 or sum(f.file_size for f in files)>128*1024**2:
            raise ValueError("archive_size")
        top = files[0].filename.split("/")[0]
        for f in files:
            parts = PurePosixPath(f.filename).parts
            if (not parts or parts[0]!=top or ".." in parts or "\\" in f.filename or f.filename.startswith("/")
                    or len(parts)>40 or ".git" in parts or re.search(r"[\x00-\x1f]",f.filename)):
                raise ValueError("invalid_path")
            if f.is_dir():
                continue
            if len(parts)<2 or stat.S_IFMT(f.external_attr>>16) not in (0,stat.S_IFREG):
                raise ValueError("not_regular")
            output = dest.joinpath(*parts[1:])
            output.parent.mkdir(parents=True,exist_ok=True)
            with z.open(f) as src, output.open("xb") as dst:
                shutil.copyfileobj(src,dst)
            output.chmod(0o644)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def download(repo,sha,dest):
    if not repo or gs._repo_key(repo)!=repo.lower() or not re.fullmatch("[a-f0-9]{40}",sha):
        raise ValueError("invalid_repo")
    url = f"https://codeload.github.com/{repo}/zip/{sha}"
    opener = urllib.request.build_opener(_NoRedirect)
    limit = 32*1024**2
    deadline = time.monotonic()+60
    with tempfile.TemporaryFile(dir=dest.parent) as handle:
        with opener.open(url,timeout=15) as src:
            while True:
                chunk = src.read(131072)
                if not chunk:
                    break
                if time.monotonic()>deadline or handle.tell()+len(chunk)>limit:
                    raise ValueError("size_or_time")
                handle.write(chunk)
        _unpack(handle,dest,sha)


def probe(root):
    """Run only fixed test runners. A successful exit with zero cases is inconclusive."""
    if any((root/"tests").glob("test_*.py")):
        cmd,kind = ["python3","-m","unittest","discover","-s","tests"], "python"
    else:
        tests = sorted("./"+p.relative_to(root).as_posix() for p in root.rglob("*.test.*")
                       if p.suffix in (".mjs",".js",".cjs") and "node_modules" not in p.parts)
        if not tests:
            return {"verdict":"needs_adapter"}
        cmd,kind = ["node","--test",*tests[:20]], "node"
    start = time.monotonic()
    ok,code,out,backend = gs._run_isolated_scout_cmd(cmd,repo_dir=root,timeout_seconds=30,docker_only=True)
    if backend!="docker":
        raise gs._ScoutSandboxUnavailableError("Docker required")
    ms = round((time.monotonic()-start)*1000,2)
    pattern = r"Ran (\d+) tests? in " if kind=="python" else r"(?:#|ℹ) pass (\d+)"
    counts = re.findall(pattern,out)
    count = int(counts[-1][:8]) if counts else 0
    skipped = re.search(r"skipped=(\d+)",out) if kind=="python" else None
    if skipped:
        count = max(0,count-int(skipped.group(1)[:8]))
    if code in (125,126,127):
        raise gs._ScoutSandboxUnavailableError("Docker runner unavailable")
    verdict = "tests_passed" if ok and count else "no_evidence" if ok else "timeout" if code==124 else "test_error"
    if not ok and ("ModuleNotFoundError" in out or "ERR_MODULE_NOT_FOUND" in out):
        verdict = "missing_dependency"
    # Untrusted output can neither set a production score nor enter a prompt or API response.
    return dict(verdict=verdict,backend=backend,runtime=kind,reported_cases=count,duration_ms=ms,exit_code=code)


def _raw_trial_rows(ri):
    with ri.db.connection() as conn:
        rows = conn.execute("""SELECT c.repo_full_name repo,c.slot_key,r.sha,
            json_extract(r.evidence_json,'$.license') license, r.evidence_json,
            c.execution_policy, r.retry_at, r.last_transport_error
            FROM github_candidates c JOIN resource_reviews r ON r.repo=c.repo_full_name
            LEFT JOIN resource_docker_trials t ON t.repo=r.repo AND t.sha=r.sha
            WHERE c.track='direct_code' AND c.execution_policy='track_a_sandbox'
            AND c.status='discovered' AND c.archived=0 AND r.decision='screened'
            AND COALESCE(r.retry_at,'')='' AND COALESCE(r.last_transport_error,'')=''
            AND julianday(r.checked_at)>=julianday('now','-7 days')
            AND (c.cooldown_until IS NULL OR c.cooldown_until<=?)
            AND (t.repo IS NULL OR t.retry_at<=?)
            AND NOT EXISTS (SELECT 1 FROM capability_slot_entries e WHERE e.role='primary'
                AND e.resource_id=r.repo COLLATE NOCASE)
            ORDER BY t.repo IS NOT NULL,
                coalesce((SELECT sum(gaps) FROM resource_demand d WHERE d.slot_key=c.slot_key
                        AND day>=date('now','-6 days')),0) DESC,
                coalesce(json_extract(r.ai_json,'$.reviewed_lines')>0,0) DESC,
                c.language IN ('Python','JavaScript') DESC,c.star_velocity DESC,c.stars DESC""",
                (utc_now_iso(),utc_now_iso())).fetchall()
    denied = ri.scout.adoption_blocks()
    out = []
    for r in rows:
        d = dict(r)
        if (d["slot_key"] not in gs._SLOT_KEYWORDS or not gs._repo_key(d["repo"])
                or d["repo"].lower() in denied or not is_valid_sha40(d["sha"])
                or str(d["license"]).lower() not in AUTO_ADOPT_LICENSES):
            continue
        ev = gs._safe_json(d.get("evidence_json"), {})
        lt = ev.get("license_triage") if isinstance(ev, dict) else None
        if isinstance(lt, dict) and lt.get("requires_human_review") is True:
            continue
        out.append(d)
    return out


def candidates(ri):
    eligible = []
    for row in _raw_trial_rows(ri):
        ok, _ = trial_eligibility(row.get("evidence_json"))
        if ok:
            eligible.append({k: v for k, v in row.items() if k != "evidence_json"})
    return eligible


def candidate_diagnostics(ri) -> dict[str, int]:
    """Summarize pre-filtered trial exclusions without losing observability."""
    counts: dict[str, int] = {}
    for row in _raw_trial_rows(ri):
        ok, reasons = trial_eligibility(row.get("evidence_json"))
        if not ok:
            for reason in reasons:
                counts[reason] = counts.get(reason, 0) + 1
    return counts


def trial_next(ri, allow, *, docker):
    if not enabled(ri.scout) or not allow():
        return {"paused":True}
    with lease(ri.db,["global:heavy_slot","singleton:resource_docker"]) as beat:
        if not beat:
            return {"paused":True}
        queue = candidates(ri)
        if not queue:
            return {"pending":0}
        item = queue[0]
        repo,sha = item["repo"],item["sha"]
        # Central fail-closed execution policy + immutable SHA gate before touching Docker or network.
        try:
            ri.scout.assert_execution_allowed(
                repo,
                operation="docker_trial",
                effective_sha=sha,
                scope=internal_factory_core_authority("resource_trials.trial_next"),
                slot_key=item["slot_key"],
            )
        except (PermissionError, ValueError) as exc:
            return {"paused": True, "reason": f"policy_denied:{str(exc)[:120]}"}
        ident = new_id("trial")
        def allowed():
            return beat.is_valid() and allow() and enabled(ri.scout)
        if not allowed():
            return {"paused":True}
        ready = docker.ensure_running_for_project("factory",None,scope="verify",
                            reason="resource_docker_trial",lease_id=ident)
        if not ready.get("ok"):
            return {"paused":True,"reason":ready.get("code","docker")}
        try:
            if not docker.status(force=True)["storage"]["active_disk_verified"] or not allowed():
                return {"paused":True,"reason":"storage_or_busy"}
            ri.db.guard.assert_disk_headroom()
            retry = None
            try:
                with tempfile.TemporaryDirectory(dir=wd_temp_root(),prefix="sf-challenger-") as tmp:
                    root = Path(tmp)/"repo"
                    root.mkdir()
                    download(repo,sha,root)
                    safety = gs.run_static_safety_audit(root)
                    if not safety["ok"]:
                        report = {"verdict":"safety_failed","files_scanned":safety["files_scanned"]}
                    else:
                        if not allowed() or item not in candidates(ri):
                            return {"paused":True}
                        report = probe(root)
            except gs._ScoutSandboxUnavailableError:
                return {"paused":True,"reason":"sandbox_unavailable"}
            except (zipfile.BadZipFile,ValueError,RuntimeError,NotImplementedError,FileExistsError) as exc:
                reason = str(exc) if str(exc) in {"invalid_revision","archive_size","size_or_time","invalid_path","not_regular"} else type(exc).__name__
                report = {"verdict":"archive_rejected","reason":reason}
            except OSError as exc:
                retry = later(6*3600)
                report = {"verdict":"retry","reason":type(exc).__name__}
            if not beat.is_valid() or item not in candidates(ri):
                return {"paused":True,"reason":"revision_changed"}
            now = utc_now_iso()
            with ri.db.transaction() as conn:
                if not conn.execute("""SELECT 1 FROM resource_reviews r JOIN github_candidates c ON r.repo=c.repo_full_name
                    WHERE r.repo=? AND r.sha=? AND r.decision='screened' AND c.status='discovered'
                    AND c.slot_key=? AND c.archived=0 AND c.track='direct_code'""",
                    (repo,sha,item["slot_key"])).fetchone():
                    return {"paused":True,"reason":"changed"}
                conn.execute("INSERT OR REPLACE INTO resource_docker_trials VALUES(?,?,?,?,?,?,?)",
                             (repo,sha,item["slot_key"],now,report["verdict"],json.dumps(report),retry))
                if report["verdict"]=="safety_failed":
                    conn.execute("""UPDATE github_candidates SET status='safety_failed',safety_report_json=?,
                        updated_at=? WHERE repo_full_name=?""",(json.dumps(report),now,repo))
            if report["verdict"]=="safety_failed":
                ri.scout.sync_ai_tooling_index_markdown()
            return dict(repo=repo,sha=sha,**report)
        finally:
            docker.release_lease(ident)
