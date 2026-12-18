"""One isolated AppClone backend iteration. Operates on a disposable copy inside WD_BLACK/System/Temp."""
import argparse
import contextlib
import hashlib
import http.client
from http.server import HTTPServer
import json
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "dashboard"))
from control_plane import mission_flows as flows, mission_playbooks as books, mission_probes, project_ai
from control_plane.backend_sandbox import TEMP, NODE
from control_plane.mission_checks import AuditSite, registered_smoke, smoke_test


def request(port, path, body=None, headers=None):
    with contextlib.closing(http.client.HTTPConnection("127.0.0.1", port, timeout=58)) as conn:
        conn.request("POST" if body is not None else "GET", path, json.dumps(body) if body is not None else None,
                     {"Content-Type":"application/json", **(headers or {})})
        response = conn.getresponse()
        data = response.read()
        return response.status, json.loads(data or b"{}"), (response.getheader("Set-Cookie") or "").split(";")[0]


def run(app, label, exercise_ai):
    if (not app.is_relative_to(TEMP) or app.resolve()!=app or app.name!="app" or (app/".git").exists()
            or any(app.glob(".env*")) or not (app/"src/lib/workspace-service.ts").is_file()):
        raise ValueError("Use an isolated AppClone copy without .env files or git in WD_BLACK/System/Temp")
    smoke = registered_smoke(app)
    if not smoke or smoke[1] != "DIGIAGENT_DB_PATH":
        raise ValueError("AppClone mobile verification must be registered")
    started = time.monotonic()
    digest = hashlib.sha256()
    for path in sorted((app/"src").rglob("*")):
        if path.is_file():
            digest.update(str(path.relative_to(app)).encode())
            digest.update(path.read_bytes())
    with tempfile.TemporaryDirectory(dir=TEMP) as tmp, HTTPServer(("127.0.0.1",0),AuditSite) as site:
        site.pages = {}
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
        session = project_ai.session("app-clone", calls=6) if exercise_ai else contextlib.nullcontext(({}, None))
        with session as (grant, ai):
            hook=Path(tmp)/"local.cjs"
            hook.write_text("""const net=require('node:net'),connect=net.Socket.prototype.connect;
const allowed=[process.env.SF_AI_BASE_URL,process.env.DIGIAGENT_AUDIT_ORIGINS].filter(Boolean).map(url=>new URL(url).port)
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
                identity = mission_probes.identity(f"http://127.0.0.1:{port}",app,db)
                probes = mission_probes.run(f"http://127.0.0.1:{port}", origin, site.pages, ai, markers, duration=True)
                observed = flows.readback(app, db, markers)
                tests = {k: result == "pass" and observed[k] for k, result in probes.items()}
                counts = list(ai.token_counts) if ai else []
                failure = smoke_test(smoke[0], f"http://127.0.0.1:{port}")
                checks = dict(identity=identity,smoke="fail" if failure else "pass", probes=probes, backend_flows=observed,
                              ai_calls=ai.successes if ai else 0)
            finally:
                server.terminate()
                server.wait(10)
                site.shutdown()
    active=[k for k in flows.FLOWS if k in tests]
    mission=dict(config={"project_ai":exercise_ai},summary={"backend_flows":active,"blackbox_auth":{"authenticated":True}})
    evidence=dict(checks=checks,build_status="pass")
    gates=books.evaluate_website_acceptance_gates(mission=mission,workspace_path=app,ws_evidence=evidence,
        critic_eval={"interaction_results":{k:tests[k] for k in active},"e2e_passed":sum(tests.values()),
                     "e2e_total":len(tests)},consensus_passed=False)["acceptance"]["gates"]
    return dict(round=label,source=digest.hexdigest()[:12],seconds=round(time.monotonic()-started,1),
                identity=identity,smoke=checks["smoke"],tests=tests,probes=probes,readback=observed,g5=gates["G5_interaction"]["status"],ai_calls=checks["ai_calls"],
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
