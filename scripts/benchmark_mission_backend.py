"""Offline GitHub/agent fixtures, live Docker services. Run on WD_BLACK with Docker open."""
import json
from pathlib import Path
import tempfile
import time

from test_mission_docker import CASES, ORDERS, Scout, backend


def cases(route, one, two):
    return [{"method": "GET", "path": f"/{route}/{idx}", "expected": {"status": 200, "body": obj}}
            for idx, obj in enumerate((one, two), start=1)]


PROFILES = {
    "node": ("ecommerce_marketplace", {p.name: p.read_text() for p in ORDERS.iterdir() if p.is_file()},
             CASES, {"orders.note": "text"}),
    "fastapi": ("learning_platform", {"main.py": """
import os, redis
from fastapi import FastAPI
app = FastAPI()
cache = redis.Redis.from_url(os.environ['REDIS_URL'])
@app.get('/lesson/{idx}')
def lesson(idx: int):
    cache.set('lesson', idx * 10)
    return {'points':int(cache.get('lesson'))}
"""}, cases("lesson", {"points": 10}, {"points": 20}), {}),
    "go": ("saas_dashboard", {"main.go": """
package main
import ("net/http"; "encoding/json")
func main() {
 http.HandleFunc("/role/1", func(w http.ResponseWriter,r *http.Request){json.NewEncoder(w).Encode(map[string]bool{"edit":true})})
 http.HandleFunc("/role/2", func(w http.ResponseWriter,r *http.Request){json.NewEncoder(w).Encode(map[string]bool{"edit":false})})
 http.ListenAndServe("127.0.0.1:8080",nil)
}
"""}, cases("role", {"edit": True}, {"edit": False}), {}),
    "java": ("saas_dashboard", {"Main.java": """
import com.sun.net.httpserver.HttpServer;
import java.net.InetSocketAddress;
class Main {
 public static void main(String[] args) throws Exception {
   var server=HttpServer.create(new InetSocketAddress("127.0.0.1",8080),0);
   server.createContext("/seats/", e -> {
     byte[] data=(e.getRequestURI().getPath().endsWith("1") ? "[1]" : "[1,2]").getBytes();
     e.sendResponseHeaders(200,data.length);
     try(var out=e.getResponseBody()){out.write(data);}
   });
   server.start();
 }
}
"""}, cases("seats", [1], [1, 2]), {}),
    "django": ("learning_platform", {"manage.py": """
from django.conf import settings
from django.core.management import execute_from_command_line
from django.http import JsonResponse
from django.urls import path
settings.configure(SECRET_KEY='temporary', ALLOWED_HOSTS=['127.0.0.1'], ROOT_URLCONF=__name__)
urlpatterns=[path('score/<int:key>',lambda req,key:JsonResponse({'score':5 * key}))]
execute_from_command_line()
"""}, cases("score", {"score": 5}, {"score": 10}), {}),
}


def benchmark(runtime, replay=True):
    kind, files, requests, schema = PROFILES[runtime]
    scout = Scout()
    repo = "fixture/" + runtime
    scout.names = [repo]
    scout.contents = {"LICENSE": "MIT License", "tests/test_api.py": "# fixture", "README.md": "Example REST API", **files}
    key = "api:fixture"
    contract = {"repo": repo, "kind": "docker", "obligation": key, "cases": requests,
                "schema": schema, "target_path": "/api/demo"}
    with tempfile.TemporaryDirectory(dir=backend.TEMP) as tmp:
        ws = Path(tmp)
        mission = {"workspace_path": tmp, "config": {}, "resolved_url": "https://fixture.example.org",
                   "preflight": {"archetype": kind}, "summary": {"discovery":{"discovered_routes":["/api/demo"]}}}
        start = time.monotonic()
        result = backend.plan(mission, [{"category":"api_contract","obligation_key":key,"title":"Fixture"}],
                              scout, lambda *_: [contract], lambda: False, lambda *_: None)
        if not result["selected"]:
            raise RuntimeError(result["candidates"])
        item = result["selected"][0]
        trial = item["benchmarks"][0]
        if item["service"]["runtime"] != runtime or not trial["adapter_verified"]:
            raise AssertionError(item["service"])
        if schema and not trial["rollback_verified"]:
            raise AssertionError("migration")
        if runtime == "fastapi" and "redis" not in trial["services"]:
            raise AssertionError("redis")
        attempts = 0
        if replay:
            attempts += 1
            if backend.provision(ws, result):
                raise AssertionError("provision")
            (ws / "src").mkdir()
            entry = "../services/" + item["folder"] + "/.sf/adapter.mjs"
            (ws / "src/routes.js").write_text(f"import {{callBackend}} from '{entry}'; export const handle = (m,p,b)=>callBackend(m,p,b)")
            problems = backend.verify_integration(ws, result, service_runner=lambda svc, cs:
                                                  backend.backend_docker.run_service(svc, cs, lambda: False))
            if problems or not item["integrated"]:
                raise AssertionError(problems)
        return {"domain":kind, "runtime":runtime, "trial_ms":trial["elapsed_ms"], "elapsed_ms":round((time.monotonic()-start)*1000),
                "services":trial["services"], "memory_samples":trial["memory_samples"], "passed":trial["cases"],
                "rollback":trial["rollback_verified"], "replay":item.get("replay"), "tokens":None,
                "covered_obligations":result["covered_count"], "total_obligations":result["required_count"],
                "integrated_pct":round(100 * int(item["integrated"]) * result["covered_count"] / result["required_count"]),
                "repair_rounds":attempts-1 if attempts else None, "estimate":result["estimate"]}


# The same hidden boundary is used to grade each mode. This measures verification,
# not the effort of authoring an application. The incumbent sees only public cases.
SCENARIOS = {
    "ecommerce_marketplace": ("orders_inventory", "Math.max(0,a-b)", "a-b", [(8,3,5),(7,5,2),(1,2,0)]),
    "learning_platform": ("scoring_and_rewards", "Math.min(100,a+b)", "a+b", [(5,4,9),(30,5,35),(90,15,100)]),
    "saas_dashboard": ("permissions", "a===b && a!==0", "a===b", [(3,3,True),(2,1,False),(0,0,False)]),
    "trading_terminal": ("alerts", "a>=b", "a>b", [(8,5,True),(3,4,False),(5,5,True)]),
    "social_feed": ("cursor", "Math.min(a,b)", "b", [(8,2,2),(5,4,4),(2,6,2)]),
    "booking": ("capacity", "a>=b && b>0", "a>=b", [(8,2,True),(1,4,False),(6,0,False)]),
}


def compare(domain, mode):
    from test_mission_backend import contract
    import resource
    name, good, flawed, examples = SCENARIOS[domain]
    key = "api:" + name
    tests = [{"args":[a,b],"expected":expected} for a,b,expected in examples]
    def code(expression):
        return "export function calculate(a,b){return " + expression + ";}"

    def usage():
        return sum(r.ru_utime+r.ru_stime for r in (resource.getrusage(resource.RUSAGE_SELF),
                                                   resource.getrusage(resource.RUSAGE_CHILDREN)))

    with tempfile.TemporaryDirectory(dir=backend.TEMP) as tmp:
        ws = Path(tmp)
        sources = {}
        for repo, expr in [("fixture/incumbent",flawed), ("fixture/alternative",good)]:
            s = Scout()
            s.contents["src/index.js"] = code(expr)
            sources[repo] = s
        class Fixture(Scout):
            def mission_repo_json(self, path, **params):
                if path.startswith("repos/"):
                    return sources["/".join(path.split("/")[1:3])].mission_repo_json(path, **params)
                return super().mission_repo_json(path, **params)
        scout = Fixture()
        scout.names = list(sources)[:1 if mode=="single" else 2]
        spec = {"backend_cases":{key:tests[2:]}} if mode=="competition" else {}
        mission = {"workspace_path":tmp, "resolved_url":"https://fixture.example.org",
                   "preflight":{"archetype":domain}, "summary":{},
                   "config":{"backend_strategy":"reuse","acceptance_spec":spec}}
        obs = [{"category":"api_contract","obligation_key":key,"title":name}]
        def propose(*_):
            return [contract(repo, symbol="calculate", obligation=key, cases=tests[:2]) for repo in scout.names]

        start, cpu = time.monotonic(), usage()
        trials, source, source_files = 0, code(good).encode(), 1
        if mode!="custom":
            result = backend.plan(mission,obs,scout,propose,lambda:False,lambda *_:None)
            if not result["selected"] or backend.provision(ws,result):
                raise AssertionError(result)
            backend.discard_staging(ws,result)
            item = result["selected"][0]
            path = "vendor/"+item["folder"]+"/index.js"
            (ws/"src/caller.js").write_text("import {calculate} from './"+path+"'; export const call=(a,b)=>calculate(a,b)")
            if backend.verify_integration(ws,result):
                raise AssertionError("not integrated")
            trials, source, source_files = result["trials"], (ws/"src"/path).read_bytes(),len(item["hashes"])
        graded = backend.run_contract(source,".js","calculate",tests)
        return dict(domain=domain,mode=mode,passed=graded["passed"],trials=trials,
                    wall_ms=round((time.monotonic()-start)*1000),cpu_ms=round((usage()-cpu)*1000),
                    files=source_files,tokens=None)


if __name__ == "__main__":
    import argparse
    cli = argparse.ArgumentParser()
    cli.add_argument("--compare", action="store_true")
    args = cli.parse_args()
    if args.compare:
        for domain in SCENARIOS:
            for mode in ("custom", "single", "competition"):
                print(json.dumps(compare(domain,mode)), flush=True)
    else:
        for profile in PROFILES:
            print(json.dumps(benchmark(profile)), flush=True)
