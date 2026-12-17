"""One isolated AppClone backend iteration. Operates on a disposable copy inside WD_BLACK/System/Temp."""
import argparse
import contextlib
import hashlib
import http.client
from http.server import HTTPServer
import json
import os
from pathlib import Path
import secrets
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "dashboard"))
from control_plane import mission_flows as flows, mission_playbooks as books, project_ai
from control_plane.backend_sandbox import TEMP, NODE
from control_plane.mission_checks import AuditSite


def request(port, path, body=None, headers=None):
    with contextlib.closing(http.client.HTTPConnection("127.0.0.1", port, timeout=58)) as conn:
        conn.request("POST" if body is not None else "GET", path, json.dumps(body) if body is not None else None,
                     {"Content-Type":"application/json", **(headers or {})})
        response = conn.getresponse()
        data = response.read()
        return response.status, json.loads(data or b"{}"), (response.getheader("Set-Cookie") or "").split(";")[0]


def check(port, origin, db, markers, ai, *, exercise_ai):
    status, login, cookie = request(port, "/api/auth/demo", {})
    assert status < 300 and cookie and login["authenticated"] and db.is_file()
    def api(path, body=None, extra=None):
        return request(port, "/api/proxy/onlydict-gur4/" + path, body, {"Cookie":cookie, **(extra or {})})[:2]
    def audits():
        with contextlib.closing(sqlite3.connect(db.as_uri()+"?mode=ro",uri=True)) as con:
            return con.execute("SELECT count(*) FROM website_audits").fetchone()[0]
    tests = {}
    if exercise_ai:
        a = 29 + secrets.randbelow(43)
        question = f"Reference {markers['ai_turn']}. Reply with only the number {a} times 7."
        code, task = api("tasks", {"mode":"fast","prompt":question})
        chat = False
        if code == 201:
            route = "tasks/" + task["run"]["id"]
            code, follow = api(route + "/messages", {"message":"Add 11 to that number. Only the number."})
            _, history = api(route)
            replies = [e["message"].strip() for e in history["events"] if e["event_type"]=="assistant.reply"]
            chat = code == 201 and replies == [str(a*7), str(a*7+11)] and ai.successes >= 2
        tests["ai_turn"] = chat
    unauth, _ = api("oauth/start", {"provider":"facebook"})
    legacy, _ = api("social/oauth/start?platform=facebook")
    bad, _ = api("oauth/callback", {"provider":"facebook","code":"invalid","state":"invalid"})
    tests["oauth_negative"] = (unauth == 503 and legacy == 503 and bad >= 400)
    # No consent or external token is supplied by this local test.
    tests["social_oauth"] = False
    _, initial = api("overview?days=30")
    name = markers["tracking"]
    sample = {"event_id":name,"session_id":name,"campaign":name}
    first, _ = api("analytics/events",sample)
    duplicate, _ = api("analytics/events",sample)
    _, latest = api("overview?days=30")
    tests["tracking"] = (initial["overview"]["kpis"]["websiteVisits"] is None and first == 201 and duplicate == 200
                          and latest["overview"]["kpis"]["websiteVisits"] == 1)
    count = audits()
    bad, _ = api("overview/audit",{"target_url":"https://unreachable-mission.invalid"})
    target = origin+"/complete/"+markers["site_audit"]
    good, one = api("overview/audit",{"target_url":target})
    poor, two = api("overview/audit",{"target_url":origin+"/minimal"})
    tests["site_audit"] = (bad >= 400 and good == poor == 201 and audits() == count + 2
                           and one["audit"]["website_score"] > two["audit"]["website_score"])
    _, job = api("automations",{"name":"Test SEO","action_type":"seo_audit",
                "config":{"target_url":origin+"/complete/"+markers["automation_effect"]}})
    route = "automations/"+job["automation"]["id"]+"/run"
    before = audits()
    header = {"Idempotency-Key":markers["automation_effect"]}
    code, run = api(route,{},header)
    code2, again = api(route,{},header)
    tests["automation_effect"] = (code==code2==200 and audits()==before+1
            and run["run"]["status"]=="completed" and run["run"]["id"]==again["run"]["id"])
    return tests


def run(app, label, exercise_ai):
    if (not app.is_relative_to(TEMP) or app.resolve()!=app or app.name!="app" or (app/".git").exists()
            or any(app.glob(".env*")) or not (app/"src/lib/workspace-service.ts").is_file()):
        raise ValueError("Use an isolated AppClone copy without .env files or git in WD_BLACK/System/Temp")
    started = time.monotonic()
    digest = hashlib.sha256()
    for path in sorted((app/"src").rglob("*")):
        if path.is_file():
            digest.update(str(path.relative_to(app)).encode())
            digest.update(path.read_bytes())
    with tempfile.TemporaryDirectory(dir=TEMP) as tmp, HTTPServer(("127.0.0.1",0),AuditSite) as site:
        origin = f"http://127.0.0.1:{site.server_port}"
        db = Path(tmp)/"pilot.sqlite"
        env = dict(PATH=str(NODE.parent)+":/usr/bin:/bin", HOME=tmp, TMPDIR=tmp, NEXT_TELEMETRY_DISABLED="1",
                   DIGIAGENT_DB_PATH=str(db), DIGIAGENT_AUDIT_ORIGINS=origin, DIGIAGENT_ALLOW_DEMO_LOGIN="1", NODE_ENV="production")
        base = [str(NODE),"node_modules/next/dist/bin/next"]
        with (app.parent/(label+".build.log")).open("w") as log:
            subprocess.run(base+["build"],cwd=app,env=env,stdout=log,stderr=subprocess.STDOUT,check=True,timeout=180)
        db = Path(tmp)/"smoke.sqlite"
        env["DIGIAGENT_DB_PATH"]=str(db)
        threading.Thread(target=site.serve_forever,daemon=True).start()
        with socket.socket() as sock:
            sock.bind(("127.0.0.1",0))
            port = sock.getsockname()[1]
        markers=flows.challenges(flows.FLOWS)
        with project_ai.session("app-clone",calls=4) as (grant, ai):
            hook=Path(tmp)/"local.cjs"
            hook.write_text("""const net=require('node:net'),connect=net.Socket.prototype.connect;
const allowed=[process.env.SF_AI_BASE_URL,process.env.DIGIAGENT_AUDIT_ORIGINS].map(url=>new URL(url).port)
net.Socket.prototype.connect=function(...args){
 const o=Array.isArray(args[0])?args[0][0]:args[0]
 if(o?.host==='127.0.0.1' && allowed.includes(String(o.port))) return connect.apply(this,args)
 throw new Error('offline pilot')
}""")
            server=subprocess.Popen([str(NODE),"--require",str(hook),*base[1:],"start","-p",str(port),"-H","127.0.0.1"],
                    cwd=app,env={**env,**grant},stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
            try:
                for _ in range(200):
                    if server.poll() is not None:
                        raise RuntimeError("App exited")
                    try:
                        if request(port,"/api/health")[0]==200:
                            break
                    except ConnectionRefusedError:
                        time.sleep(.1)
                tests=check(port,origin,db,markers,ai,exercise_ai=exercise_ai)
                observed=flows.readback(app,db,markers)
                counts=list(ai.token_counts)
                checks=dict(smoke="pass",backend_flows=observed,ai_calls=ai.successes)
            finally:
                server.terminate()
                server.wait(10)
                site.shutdown()
    active=[k for k in flows.FLOWS if k in tests]
    mission=dict(config={"project_ai":exercise_ai},summary={"backend_flows":active})
    evidence=dict(checks=checks,build_status="pass")
    gates=books.evaluate_website_acceptance_gates(mission=mission,workspace_path=app,ws_evidence=evidence,
        critic_eval={"interaction_results":{k:tests[k] for k in active},"e2e_passed":sum(tests.values()),
                     "e2e_total":len(tests)},consensus_passed=False)["acceptance"]["gates"]
    return dict(round=label,source=digest.hexdigest()[:12],seconds=round(time.monotonic()-started,1),
                tests=tests,readback=observed,g5=gates["G5_interaction"]["status"],ai_calls=checks["ai_calls"],
                provider_tokens=sum(counts) if all(counts) else None, missing=flows.missing(mission,checks,tests))


if __name__=="__main__":
    parser=argparse.ArgumentParser()
    parser.add_argument("app",type=Path)
    parser.add_argument("label",choices=[str(i) for i in range(1,11)])
    parser.add_argument("--skip-ai",action="store_true")
    args=parser.parse_args()
    result=run(args.app,args.label,not args.skip_ai)
    print(json.dumps(result))
    with (args.app.parent/"pilot.jsonl").open("a") as stream:
        stream.write(json.dumps(result)+"\n")
