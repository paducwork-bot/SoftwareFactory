"""Live, disposable URL to GitHub and AI-written API rehearsal with no host execution of model code."""
import argparse
import json
from pathlib import Path
import threading
from unittest.mock import Mock

from check_mission_autonomy import Trial, MissionEngine, browser, project_ai, ReplayScout, Snapshot, ROOT
from control_plane.docker_manager import DockerEngineManager
from control_plane import mission_schema


class Candidate(Trial):
    def gateway(self, *, prompt, role_key, readonly, **kwargs):
        task = prompt.split("=== ASSIGNMENT ===\n",1)[1]
        if not task.startswith("FACTORY_COLLECTION_TRIAL."):
            return super().gateway(prompt=prompt, role_key=role_key, readonly=readonly, **kwargs)
        self.assertTrue(readonly)
        self.calls += 1
        self.assertLessEqual(self.calls, 6)
        usage = []
        answer = project_ai.complete([dict(role="user", content=task)], 3000, usage=usage)
        self.tokens += usage[0] or 0
        if self.inject and "Previous failure:" not in task:
            data = json.loads(answer.strip().removeprefix("```json").removesuffix("```").strip())
            data["source"] += """
@app.middleware("http")
async def inject_failure(request, call_next):
    from fastapi.responses import JSONResponse
    if request.method == "POST":
        return JSONResponse({}, status_code=201)
    return await call_next(request)
"""
            answer = json.dumps(data)
        return dict(ok=True,reply=answer,usage={"total_tokens":usage[0] or 0})

    def run_trial(self):
        self.lock = threading.Lock()
        self.calls = self.tokens = 0
        self.engine = MissionEngine(self.db,self.guard,self.gov,sf_root=self.tmp_root,notifier=Mock(),
            docker_manager=DockerEngineManager(sf_root=self.tmp_root),gateway_executor=self.gateway,
            run_external_tools=True,scout=ReplayScout(Snapshot(),self.guard,sf_root=ROOT))
        with browser(self.tmp_root,writes=True,search=True) as (target, port):
            m = self.engine.create_mission(target_url=target+"/",auto_start=False,config=dict(
                auto_blackbox_login=False,repository_discovery=dict(max_candidates=4)))["mission"]
            self.mid = m["id"]
            self.ws = Path(m["workspace_path"])
            self.assertTrue(self.ws.resolve().is_relative_to(self.tmp_root))
            self.engine._update_mission(self.mid,preflight_json=dict(m["preflight"],chrome_debug_port=port))
            self.contracts = self.step()["summary"]["discovery"]["response_contracts"]
            shape = self.contracts["/api/catalog"]
            self.assertEqual(shape["create"]["status"],201)
            self.assertEqual(shape["search_param"],"q")
            self.assertEqual(shape["synthetic_params"],["limit","page"])
            self.assertNotIn("Paper",json.dumps(shape))
        self.step()
        detail = self.engine.get_mission_detail(self.mid)
        agent = next(a for a in detail["agents"] if a["role_key"] == "backend_architect")
        self.assertIsNone(self.engine._plan_backend(detail, agent, threading.Event()))
        m = self.engine.get_mission_detail(self.mid)["mission"]
        print("Docker", m["summary"].get("docker_probe"),flush=True)
        reuse = m["summary"]["backend_reuse"]
        print("GitHub",reuse["terms"],[r["repo"] for r in reuse["candidates"]],flush=True)
        self.assertTrue(reuse["candidates"])
        trial = reuse.get("collection_trial", {})
        print(json.dumps(trial), "requests",self.calls,"tokens",self.tokens,flush=True)
        self.assertTrue(trial.get("passed"))
        self.assertEqual(trial["cases"],10)
        if self.inject:
            self.assertEqual(trial["attempts"],["probe_case_4_status","pass"])
        self.assertTrue((self.ws/trial["artifact"]).is_file())
        self.assertEqual(mission_schema.missing(m, trial), ["/api/catalog"])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live-ai",required=True,action="store_true")
    parser.add_argument("--inject-failure", action="store_true", help="Simulate a POST handler that always returns 201")
    test = Candidate()
    test.inject = parser.parse_args().inject_failure
    test.setUp()
    try:
        test.run_trial()
    finally:
        test.tearDown()
