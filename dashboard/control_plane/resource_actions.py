"""Callable offline operations, competition on identical inputs and independent dispatch receipts."""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import sqlite3
import subprocess
import tempfile
import time
from collections import defaultdict
from pathlib import Path
from urllib.parse import urlsplit

from .contracts import new_id, utc_now_iso

ROOT = Path("/Volumes/WD_BLACK/System")
JS = Path(__file__).with_suffix(".mjs")
NODE = ROOT / "Environments/node24/bin/node"
VERSION = hashlib.sha256(Path(__file__).read_bytes()+JS.read_bytes()).hexdigest()[:16]
OPERATIONS = {
    "agent-skills-orchestration": ("events", "events:[{id,...}] to deduplicate event IDs in order"),
    "web-reverse-engineering": ("har", "log.entries from HAR to inventory HTTP methods and paths"),
    "visual-parity-diff": ("pixels", "before,after: equal-size RGBA hex strings for pixel diff"),
    "browser-automation": ("browser", "html,selector,width?,click? to check a static layout or toggle a checkbox offline"),
    "web-perf-benchmark": ("latency", "times:[nonnegative milliseconds] or HAR log to calculate p95"),
    "code-pruning-analysis": ("duplicates", "source:string to locate repeated three-line code blocks"),
    "testing-verification-harness": ("contract", "cases:[{expected,actual}] to compare JSON test results"),
}
SLOTS = {name: slot for slot,(name,_) in OPERATIONS.items()}
BROWSERS = ("chromium-1255", "webkit", "chromium-1234")
PROVIDERS = ("python", "sqlite", "node")
# Inputs and expected outputs are fixed locally, never authored by the tool being judged.
FIXTURES = {
    "events": [([ "r1","r2","r1","r3","r2"], [0,1,3]), (["a","a"], [0])],
    "har": [(["POST /a","GET /b","GET /b"], ["GET /b","POST /a"]), (["GET /"], ["GET /"])],
    "pixels": [([["000000ff","111111ff"],["ff0000ff","ff0000ff"]], 1), ([["a","a"]], 0)],
    "latency": [(list(range(20,0,-1)), 19), ([0,10,0,3], 10)],
    "duplicates": [(["abc","def","abc","abc"],[2,3]), (["a","b"],[])],
    "contract": [([["true","1"],["{}","{}"],["null","false"]], [0,2]), ([["1","1"]], [])],
    "browser": [
        (dict(html='<input type="checkbox" id="accept">',selector="#accept",width=800,click=True),
         dict(count=1,visible=True,checked=True)),
        (dict(html='<style>@media(max-width:500px){.wide{display:none}}</style><p class="wide">OK</p>',
              selector=".wide",width=360,click=False), dict(count=1,visible=False,checked=None)),
    ],
}
QUERIES = {
    "events": "SELECT min(key) i FROM json_each(?) GROUP BY value ORDER BY i",
    "duplicates": "SELECT i FROM (SELECT key i,row_number() OVER(PARTITION BY value ORDER BY key) n FROM json_each(?)) WHERE n>1 ORDER BY i",
    "contract": "SELECT key FROM json_each(?) WHERE value->>0 != value->>1 ORDER BY key",
    "pixels": "SELECT count(*) FROM json_each(?) WHERE value->>0 != value->>1",
    "har": "SELECT DISTINCT value FROM json_each(?) ORDER BY value",
    "latency": "SELECT value FROM json_each(?) ORDER BY value LIMIT 1 OFFSET ?",
}


def prepare(op, args):
    """Canonical data only. No paths, commands, arbitrary network requests or raw HAR secrets in a child."""
    if not isinstance(args, dict) or len(json.dumps(args,allow_nan=False)) > 2_000_000:
        raise ValueError("invalid payload or size")
    if op == "browser":
        html, sel, width, click = args["html"], args["selector"], args.get("width",1280), args.get("click",False)
        if (not isinstance(html,str) or len(html)>120000 or not isinstance(sel,str)
                or not 1 <= len(sel) <= 120
                or any(not re.fullmatch(r"[.#]?[a-zA-Z_][a-zA-Z0-9_-]*(?:[.#][a-zA-Z_][a-zA-Z0-9_-]*)*",s)
                       for s in sel.split(" "))
                or type(width) is not int or not 240<=width<=3000 or type(click) is not bool
                or re.search(r"<\s*(script|iframe|frame|meta|base|object|embed|link|form|a\b|svg)|\bon\w+\s*=|(?:src|href|action)\s*=",html,re.I)):
            raise ValueError("static markup and simple CSS selectors only")
        return dict(html=html,selector=sel,width=width,click=click)
    if op == "events":
        if not isinstance(args["events"],list):
            raise ValueError("events must be a list")
        ids = [e["id"] for e in args["events"]]
        if any(not isinstance(i,str) or not i or "\0" in i or len(i)>256 for i in ids):
            raise ValueError("expected stable string IDs")
        return ids
    if op == "contract":
        if not isinstance(args["cases"],list):
            raise ValueError("cases must be a list")
        canon = lambda x: json.dumps(x,sort_keys=True,allow_nan=False,separators=(",",":"))
        return [[canon(t["actual"]),canon(t["expected"])] for t in args["cases"]]
    if op == "duplicates":
        if not isinstance(args["source"],str):
            raise ValueError("source required")
        lines = args["source"].splitlines()
        return ["\n".join(s.strip() for s in lines[i:i+3]) for i in range(len(lines)-2)]
    if op == "latency":
        times = args.get("times")
        if times is None:
            times = [r["time"] for r in args["log"]["entries"]]
        if not isinstance(times,list) or not times or any(type(t) not in (int,float) or not 0<=t<1e12 for t in times):
            raise ValueError("expected nonnegative timings")
        return times
    if op == "har":
        paths = []
        for e in args["log"]["entries"]:
            r = e["request"]
            url = urlsplit(r["url"])
            if not url.hostname or url.scheme not in ("https","http") or not re.fullmatch("[A-Z]{1,16}",r["method"]):
                raise ValueError("invalid request")
            paths.append(r["method"]+" "+(url.path or "/"))
        return [p.encode("ascii","backslashreplace").decode("ascii") for p in paths]
    if op == "pixels":
        a,b = args["before"].lower(),args["after"].lower()
        if len(a)!=len(b) or len(a)%8 or not re.fullmatch("[0-9a-f]+",a+b):
            raise ValueError("expected equal RGBA buffers")
        return [[a[i:i+8],b[i:i+8]] for i in range(0,len(a),8)]
    raise ValueError("unknown operation")


def execute(op, provider, data):
    if provider == "python":
        if op in ("events","duplicates"):
            first = {}
            return [i for i,v in enumerate(data) if (first.setdefault(v,i)==i)==(op=="events")]
        if op=="contract":
            return [i for i,(a,b) in enumerate(data) if a!=b]
        if op=="pixels":
            return sum(a!=b for a,b in data)
        if op=="har":
            return sorted(set(data))
        if op=="latency":
            return sorted(data)[math.ceil(len(data)*.95)-1]
    raw = json.dumps(data,allow_nan=False)
    if provider=="sqlite":
        conn = sqlite3.connect(":memory:")
        try:
            conn.execute("PRAGMA temp_store=MEMORY")
            bindings = (raw,math.ceil(len(data)*.95)-1) if op=="latency" else (raw,)
            values = [r[0] for r in conn.execute(QUERIES[op],bindings)]
            return values[0] if op in ("latency","pixels") else values
        finally:
            conn.close()
    if provider not in ("node",*BROWSERS):
        raise ValueError("unsupported provider")
    base = ROOT / ("Chrome_Profiles" if op=="browser" else "Temp")
    with tempfile.TemporaryDirectory(dir=base,prefix="sf-action-") as tmp:
        env = {"PATH":"/usr/bin:/bin","HOME":tmp,"TMPDIR":tmp,"SF_ACTION_PROFILE":tmp+"/profile",
               "PLAYWRIGHT_BROWSERS_PATH":str(ROOT/"Caches/playwright"),"LANG":"en_US.UTF-8"}
        res = subprocess.run([str(NODE),str(JS),op,provider],input=raw,text=True,env=env,cwd=tmp,
                             timeout=18,check=True,capture_output=True)
        return json.loads(res.stdout)


def providers(slot):
    return BROWSERS if OPERATIONS[slot][0]=="browser" else PROVIDERS


def _timed(fn):
    start = time.monotonic()
    try:
        value, error = fn(), ""
    except (OSError, ValueError, IndexError, TypeError, sqlite3.Error, subprocess.SubprocessError) as exc:
        value, error = None, type(exc).__name__
    return value,error,max(.001,round(1000*(time.monotonic()-start),3))


def benchmark(db, slot, *, allow=lambda:True, mechanism_url=""):
    """Do not install, execute remote code or use project data. Keep previous receipts on interruption."""
    op = OPERATIONS[slot][0]
    from .context_compiler import estimate_tokens
    results, measurements = [], []
    for provider in providers(slot):
        times, error, tokens, correct = [], "", 0, 0
        for sample,expected in FIXTURES[op]:
            if not allow():
                return {"paused":True}
            value,error,elapsed = _timed(lambda:execute(op,provider,sample))
            times.append(elapsed)
            if error or value!=expected:
                error = error or "mismatch"
                break
            correct += 1
            tokens += estimate_tokens(json.dumps(value,sort_keys=True,separators=(",",":")))
        measurements.append((provider,len(times),correct,sum(times),tokens))
        results.append((slot,provider,VERSION,utc_now_iso(),int(not error),sum(times)/len(times),len(times),error))
    if not allow():
        return {"paused":True}
    # All providers share a batch timestamp, including failed or partial baselines.
    tested_at = utc_now_iso()
    results = [(*row[:3], tested_at, *row[4:]) for row in results]
    with db.transaction() as conn:
        conn.executemany("INSERT OR REPLACE INTO resource_probes VALUES(?,?,?,?,?,?,?,?)",results)
        # A partial or broken baseline cannot establish a comparative advantage.
        baseline,count,right,ms,token_est = measurements[0]
        if count==right and count==len(FIXTURES[op]):
            conn.executemany("INSERT INTO resource_comparisons VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                [(slot,VERSION,results[-1][3],baseline,p,n,c,ms,total,token_est,tok,mechanism_url)
                 for p,n,c,total,tok in measurements[1:] if n==count])
        conn.execute("DELETE FROM resource_comparisons WHERE julianday(tested_at)<julianday('now','-30 days')")
    return {"operation":op,"passed":sum(r[4] for r in results),"tested":len(results),
            "errors":{r[1]:r[-1] for r in results if r[-1]}}


def readiness(conn):
    evidence = defaultdict(list)
    for row in conn.execute("""SELECT p.slot_key,p.provider,p.passed,p.duration_ms,p.tested_at,p.error,
                 count(i.id) uses, coalesce(sum(i.passed=0),0) failures,avg(i.duration_ms) actual_ms,
                 max(i.passed=0 AND julianday(i.created_at)>julianday('now','-15 minutes')) cooling
          FROM resource_probes p LEFT JOIN resource_invocations i ON p.slot_key=i.slot_key AND p.provider=i.provider
             AND i.version=p.version AND i.created_at>=strftime('%Y-%m-%dT%H:%M:%SZ','now','-7 days')
          WHERE p.version=? AND julianday(p.tested_at)>=julianday('now','-7 days')
          GROUP BY p.slot_key,p.provider""",(VERSION,)):
        r = dict(row)
        if r["slot_key"] in OPERATIONS and r["provider"] in providers(r["slot_key"]):
            r["ready"] = bool(r["passed"] and not r["cooling"])
            evidence[r["slot_key"]].append(r)
    def rank(r):
        return (not r["ready"],r["failures"]/max(1,r["uses"]),
                r["actual_ms"] if r["uses"]>=3 else r["duration_ms"])
    return {slot:dict(operation=op,providers=sorted(evidence[slot],key=rank),
                      ready=sum(r["ready"] for r in evidence[slot]))
            for slot,(op,_) in OPERATIONS.items()}


def dispatch(db, op, args, project, *, allow=lambda:True):
    slot = SLOTS.get(op)
    if not slot:
        raise ValueError("unknown resource operation")
    try:
        data = prepare(op,args)
        if not data or len(data)>125000:
            raise ValueError("empty or excessive payload")
    except (KeyError,IndexError,ValueError,TypeError,AttributeError,RecursionError,OverflowError):
        raise ValueError("Invalid input. Expected "+OPERATIONS[slot][1]) from None
    with db.connection() as conn:
        chain = [r["provider"] for r in readiness(conn)[slot]["providers"] if r["ready"]]
    ident = new_id("action")
    attempts, failed = {}, set()
    def attempt(provider):
        if provider not in attempts:
            attempts[provider] = _timed(lambda:execute(op,provider,data))
        return attempts[provider]
    for n,provider in enumerate(chain):
        if not allow():
            return {"ok":False,"error":"busy"}
        value,error,ms = attempt(provider)
        if op=="browser" and not error:
            if isinstance(value,dict) and value.get("invalid_input"):
                raise ValueError("The selector must match a clickable checkbox")
            if not (isinstance(value,dict) and type(value.get("count")) is int and value["count"]>=0
                    and type(value.get("visible")) is bool
                    and (value.get("checked") is None or type(value["checked"]) is bool)):
                error = "invalid_result"
        # A clean exit with a wrong answer must not silently change the caller's result.
        if not error and op!="browser":
            # Never re-run a failed or cooling implementation as a verifier.
            peers = [p for p in chain if p!=provider and p not in failed]
            # Prefer a lightweight independent check. Start Node only on a dispute or failover.
            oracle = next((p for p in peers if p!="node"),None)
            if oracle:
                expected,check_error,_ = attempt(oracle)
                if not check_error and value!=expected:
                    tie = next((p for p in peers if p!=oracle),None)
                    if not tie or not allow():
                        return {"ok":False,"error":"unresolved_disagreement","operation":op}
                    other,tie_error,_ = attempt(tie)
                    if tie_error or (other!=value and other!=expected):
                        return {"ok":False,"error":"unresolved_disagreement","operation":op}
                    if other!=value:
                        error = "mismatch"
        if error:
            failed.add(provider)
        with db.transaction() as conn:
            conn.execute("INSERT INTO resource_invocations VALUES(?,?,?,?,?,?,?,?,?,?)",
                         (ident,slot,provider,project,utc_now_iso(),ms,int(not error),int(n>0),error,VERSION))
        if not error:
            if op=="duplicates":
                value = [i+1 for i in value]
            key = dict(duplicates="repeated_block_lines",contract="failed_indexes",events="keep_indexes",
                       har="routes",pixels="changed_pixels",latency="p95_ms",browser="layout")[op]
            return {"ok":True,"operation":op,"provider":provider,"fallback":bool(n),"duration_ms":ms,key:value}
    from .resource_supply import request_slot
    with db.transaction() as conn:
        request_slot(conn,slot)
    return {"ok":False,"error":"no_verified_provider","operation":op}
