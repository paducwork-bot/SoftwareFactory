"""Offer verified local actions immediately and service outstanding capability requests off the prompt path."""
from __future__ import annotations

import hashlib
import json
import logging
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

from . import resource_actions as actions
from .contracts import new_id, utc_now_iso
from .db import ExecutionLeaseHeartbeat
from .github_scout import _SLOT_KEYWORDS, _repo_key, classify_candidate_track
from .resource_intelligence import ResourceIntelligence

WAKE = threading.Event()


def later(seconds):
    return (datetime.now(timezone.utc)+timedelta(seconds=seconds)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def request_slot(conn, key):
    if key not in actions.OPERATIONS:
        return
    conn.execute("""INSERT INTO resource_requests(slot_key,requested_at) VALUES(?,?)
        ON CONFLICT(slot_key) DO UPDATE SET pending=1,
        requested_at=CASE WHEN pending=0 THEN excluded.requested_at ELSE requested_at END""",(key,utc_now_iso()))
    WAKE.set()


def reserve_gaps(scout):
    """Count available catalog entries separately from tested action providers."""
    return {s["slot_key"]: max(0, 1 + s["max_fallbacks"] - len({
            e["resource_id"].lower() for e in [s["primary"], *s["fallbacks"]] if e and e["available"]
        })) for s in scout.get_slot_matrix() if s["slot_key"] in actions.OPERATIONS}


def _fingerprint(profile):
    return hashlib.sha256(json.dumps(profile,sort_keys=True).encode()).hexdigest()[:16]


def replenish(ri):
    """Prefetch one undersupplied slot at a time. Real requests have priority."""
    from .resource_trials import candidates
    with ri.db.connection() as conn:
        rows = conn.execute("SELECT slot_key,requested_at,pending,result FROM resource_requests").fetchall()
        prior = {r[0]:r[1] for r in rows}
        pending = {r[0] for r in rows if r[2]}
        if conn.execute("SELECT 1 FROM resource_requests WHERE pending AND next_at<=?",(utc_now_iso(),)).fetchone():
            return
    gaps = reserve_gaps(ri.scout)
    testing = {item["slot_key"] for item in candidates(ri)}
    cutoff = later(-21600)
    # A change to public queries invalidates the previous empty search and its page cursor.
    profiles = {p["slot_key"]:_fingerprint(p) for p in ri.scout.load_query_profiles() if p.get("slot_key")}
    changed = {key for key,_,_,raw in rows if key in profiles and raw!="{}"
               and json.loads(raw).get("profile")!=profiles[key]}
    eligible = [s for s,n in gaps.items() if n and s not in testing and s not in pending
                and (s in changed or prior.get(s,"")<cutoff)]
    if not eligible:
        return
    key = min(eligible,key=lambda k:(prior.get(k,""),-gaps[k],k))
    with ri.db.transaction() as conn:
        # Never replace a pending request or reset its backoff.
        row = conn.execute("SELECT pending,requested_at FROM resource_requests WHERE slot_key=?",(key,)).fetchone()
        if not row or (not row[0] and row[1]==prior.get(key) and (key in changed or row[1]<cutoff)):
            if key in changed:
                conn.execute("UPDATE resource_requests SET next_at='', result='{}' WHERE slot_key=?",(key,))
            request_slot(conn,key)
            return key


def status(conn):
    actions_by_slot = actions.readiness(conn)
    requests = [dict(r) for r in conn.execute("SELECT * FROM resource_requests ORDER BY requested_at")]
    trials = [dict(r) for r in conn.execute("""SELECT t.repo,t.sha,t.slot_key,t.checked_at,t.verdict,
        t.retry_at,t.report_json FROM resource_docker_trials t JOIN resource_reviews r
        ON t.repo=r.repo AND t.sha=r.sha ORDER BY t.checked_at DESC""")]
    for row in trials:
        row["report"] = json.loads(row.pop("report_json"))
    for row in requests:
        row["result"] = json.loads(row["result"])
    comparisons = [dict(r) for r in conn.execute("""SELECT c.* FROM resource_comparisons c
        JOIN resource_probes p USING(slot_key,provider,version,tested_at)
        WHERE c.version=? AND julianday(c.tested_at)>=julianday('now','-7 days')
        ORDER BY c.slot_key,c.provider""",(actions.VERSION,))]
    return dict(actions=actions_by_slot,requests=requests,trials=trials,comparisons=comparisons)


@contextmanager
def lease(db, keys):
    holder = new_id("resource")
    if not db.acquire_execution_leases(keys,holder_id=holder,workload_kind="resource_supply",
                                        project_slug="",ttl_seconds=300).get("acquired"):
        yield None
        return
    beat = None
    try:
        beat = ExecutionLeaseHeartbeat(db,keys=keys,holder_id=holder,ttl_seconds=300).start()
        yield beat
    finally:
        if beat:
            beat.stop()
        db.release_execution_leases(keys,holder)


def resolve(ri, key, allow):
    """Use public predefined queries and existing Radar links. No project names, source or prompts."""
    scout = ri.scout
    profile = next((p for p in scout.load_query_profiles() if p.get("slot_key")==key),None)
    if not profile:
        return {"error":"missing_profile"}
    with ri.db.connection() as conn:
        radar = conn.execute("""SELECT title,url FROM knowledge_radar_items
            WHERE julianday(last_seen_at)>=julianday('now','-7 days') ORDER BY score DESC""").fetchall()
    blocked = scout.adoption_blocks()
    seen, reviewed, errors = set(),0,0
    # Continue on later pages rather than repeatedly looking at the same top projects.
    # Each wake consumes one bounded page. GitHub Search exposes the first 1,000 matches.
    with ri.db.connection() as conn:
        prior = conn.execute("SELECT result FROM resource_requests WHERE slot_key=?",(key,)).fetchone()
    previous = json.loads(prior[0]) if prior else {}
    page = max(1,int(previous.get("next_page",1))) if previous.get("profile")==_fingerprint(profile) else 1
    size = min(15,max(1,int(profile.get("max_candidates",10))))
    entries,err = scout.fetch_profile_candidates({**profile,"page":page},fetcher_fn=ri._fetch)
    more = len(entries)>=size and (page+1)*size<=1000
    errors += int(bool(err))
    for title,url in radar:
        if not allow():
            return {"paused":True}
        repo = _repo_key(url)
        if not repo or repo in blocked or not any(w in str(title).lower() for w in _SLOT_KEYWORDS[key]):
            continue
        try:
            meta = ri._fetch("https://api.github.com/repos/"+repo)
            if _repo_key(meta.get("full_name"))==repo:
                entries.append(meta)
        except OSError:
            errors += 1
            break
    for meta in entries:
        if not allow():
            return {"paused":True}
        repo = _repo_key(meta.get("full_name"))
        if not repo or repo in seen or repo in blocked or meta.get("private") or meta.get("archived"):
            continue
        # Search and Radar are leads only. Cross-slot hits must not overwrite a catalog entry.
        if classify_candidate_track(meta,hint_slot=key,hint_track="direct_code")["slot_key"]!=key:
            continue
        seen.add(repo)
        candidate = scout.upsert_candidate(meta,hint_slot=key,hint_track="direct_code",source_tag="on_demand")
        if candidate["slot_key"]!=key or candidate["status"] not in ("discovered","trial_passed","promoted"):
            continue
        try:
            result = ri.inspect(repo)
            if result["decision"]=="screened":
                with ri.db.connection() as conn:
                    previous = conn.execute("""SELECT verdict FROM resource_docker_trials
                        WHERE repo=? AND sha=?""",(repo,result.get("sha",""))).fetchone()
                # An exhausted candidate must not stop the search repeatedly.
                reviewed += int(not previous or previous[0]=="tests_passed")
        except (ValueError, OSError, KeyError) as exc:
            errors += 1
            if getattr(exc,"code",None) in (403,429) or errors>=3:
                break
    if seen:
        scout.sync_watchlist_markdown()
    report = {"seen":len(seen),"screened":reviewed,"errors":errors}
    if errors or more:
        report["next_page"] = page if errors else page+1
    return report


def _due(conn):
    return conn.execute("""SELECT slot_key,attempts FROM resource_requests r
         WHERE pending AND next_at<=? ORDER BY EXISTS (
            SELECT 1 FROM resource_demand d WHERE d.slot_key=r.slot_key AND d.gaps>0
              AND day>=date('now','-6 days')) DESC,requested_at LIMIT 1""",(utc_now_iso(),)).fetchone()


def service_request(ri, allow):
    with ri.db.connection() as conn:
        if not _due(conn):
            return
    with lease(ri.db,["singleton:resource_intelligence"]) as beat:
        if not beat or not allow():
            return
        with ri.db.connection() as conn:
            row = _due(conn)
        if not row:
            return
        key,attempts = row
        start = utc_now_iso()
        profile = next((p for p in ri.scout.load_query_profiles() if p.get("slot_key")==key),{})
        try:
            report = resolve(ri,key,lambda:beat.is_valid() and allow())
        except Exception as exc:
            logging.exception("Resource discovery failed for %s",key)
            report = {"error":type(exc).__name__}
        retry = any(report.get(k) for k in ("paused","error","errors"))
        if not beat.is_valid():
            return
        # Stop active paging as soon as there is a relevant screened option.
        resume = bool(report.get("next_page") and not report.get("screened"))
        delay = min(3600,60*2**min(6,attempts)) if retry else (60 if resume else 900)
        with ri.db.transaction() as conn:
            conn.execute("""UPDATE resource_requests SET attempts=?,pending=?,next_at=?,result=?
                 WHERE slot_key=?""",(attempts+1 if retry else 0,int(retry or resume),later(delay),json.dumps({**report,"profile":_fingerprint(profile)}),key))
            conn.execute("INSERT OR REPLACE INTO resource_cycle_history VALUES(?,?,?,?,?)",
                         ("demand:"+key,start,utc_now_iso(),int(not retry),json.dumps(report)))
        return report


def refresh(ri, allow, *, force=False):
    results = {}
    for slot in actions.OPERATIONS:
        with ri.db.connection() as conn:
            recent = conn.execute("""SELECT count(*) FROM resource_probes WHERE slot_key=? AND version=?
                  AND julianday(tested_at)>julianday('now',CASE WHEN passed THEN '-1 day' ELSE '-30 minutes' END)""",
                  (slot,actions.VERSION)).fetchone()[0]
        if not force and recent==len(actions.providers(slot)):
            continue
        if not allow():
            break
        keys = ["singleton:resource_probes"]
        if slot=="browser-automation":
            keys.append("global:heavy_slot")
        with lease(ri.db,keys) as beat:
            if not beat:
                continue
            # Only a pinned, reviewed mechanism with an exact tag can explain a local fixture.
            source = ""
            if actions.OPERATIONS[slot][0]=="events":
                suggestions = ri.scout.component_probes({"event-deduplication":"Preserve the first occurrence of repeated IDs."})
                source = suggestions[0]["source"] if suggestions else ""
            results[slot] = actions.benchmark(ri.db,slot,allow=lambda:beat.is_valid() and allow(),
                                              mechanism_url=source)
            if results[slot].get("errors"):
                with ri.db.transaction() as conn:
                    request_slot(conn,slot)
    return results


def admission(ri):
    if ri.deploy.is_draining():
        return False
    ri.db.guard.assert_disk_headroom()
    free,state = ri.governor.available_slots("resource_review")
    return bool(free>0 and state.get("ram_pressure_level")!="critical"
                and (state.get("ram_available_mb") or 0)>max(4096,state.get("min_available_ram_mb") or 0)
                and state.get("background_admission_allowed",True))


def run(ri, op, payload, project):
    if not isinstance(op,str) or op not in actions.SLOTS:
        raise ValueError("Unknown resource operation")
    if not admission(ri):
        return {"ok":False,"error":"busy"}
    keys = ["global:heavy_slot"] if op=="browser" else ["resource-action:"+op]
    with lease(ri.db,keys) as beat:
        if not beat:
            return {"ok":False,"error":"busy"}
        return actions.dispatch(ri.db,op,payload,project,allow=lambda:beat.is_valid() and not ri.deploy.is_draining())


@contextmanager
def local_service():
    from .db import ControlPlaneDB
    from .github_scout import GitHubScoutEngine
    from .resource_governor import ResourceGovernor
    from .storage_guard import StorageGuard
    from pathlib import Path
    guard = StorageGuard()
    guard.assert_volume_identity(require_writable=False)
    db = ControlPlaneDB(guard)
    try:
        with db.connection() as conn:
            if not conn.execute("SELECT 1 FROM schema_migrations WHERE version=36").fetchone():
                raise ValueError("Dashboard needs migration 036")
        yield ResourceIntelligence(GitHubScoutEngine(db,guard,sf_root=Path(__file__).resolve().parents[2]),
                                   ResourceGovernor(db,guard))
    finally:
        db.close_all_connections()


def scheduler(runtime):
    stop = runtime._sched_stop
    ri = runtime.resources
    def allow():
        return not stop.is_set() and not ri.deploy.is_draining() and runtime.kaizen.check_resource_admission()[0]
    next_maintenance = ""
    while not stop.is_set():
        WAKE.wait(10)
        WAKE.clear()
        if stop.is_set():
            return
        try:
            runtime.ensure_initialized()
            service_request(ri,allow)
            if next_maintenance<=utc_now_iso() and allow():
                next_maintenance = later(60)
                refresh(ri,allow)
                from .resource_trials import trial_next
                if allow():
                    replenish(ri)
                trial_next(ri,allow,docker=runtime.docker)
        except Exception:
            logging.exception("Resource supply worker failed")
