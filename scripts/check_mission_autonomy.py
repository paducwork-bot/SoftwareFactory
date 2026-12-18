"""Opt-in closed-loop catalog rehearsal. No deployment, external accounts or captured user data.

The control plane uses its normal stages, checks, votes and retry logic. All reasoning uses
one real HTTP model via an injected transport. A bounded renderer, not a CLI with write access,
materializes its plan. Deliberately drop one write to exercise feedback and recovery.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import threading
from unittest.mock import Mock, patch

from check_mission_discovery import browser, ROOT, ReplayScout, Snapshot, project_ai
from test_mission_control import MissionEngine, TestPhase8MissionControl

ROUTE = """import {DatabaseSync} from 'node:sqlite'
export const dynamic = "force-dynamic"
const mapping = MAPPING
function open() {
    const db = new DatabaseSync(process.env.CATALOG_DB_PATH)
    db.exec("CREATE TABLE IF NOT EXISTS items (label TEXT PRIMARY KEY, quantity INTEGER, active INTEGER)")
    db.prepare("INSERT OR IGNORE INTO items VALUES (?, ?, ?)").run("Notebook", 10, 1)
    return db
}
export async function GET(request) {
    const limit = Math.min(20, Math.max(1, Number(request.nextUrl.searchParams.get("limit") || 10)))
    const db = open()
    try {
        const rows = db.prepare("SELECT * FROM items ORDER BY rowid DESC LIMIT ?").all(limit)
        return Response.json(rows.map(row => Object.fromEntries(Object.entries(mapping).map(
            ([name,key]) => [name, key === "active" ? !!row[key] : row[key]]))))
    } finally { db.close() }
}
export async function POST(request) {
    const row = await request.json()
    const values = Object.fromEntries(Object.entries(mapping).map(([name,key])=>[key,row[name]]))
    if (!valid(values)) return Response.json({}, {status:422})
    const db = open()
    try {
        WRITE
        return Response.json(row, {status:STATUS})
    } finally { db.close() }
}
import {valid} from '../../validate.mjs'
"""

VALIDATE = """export function valid(row) {
  return typeof row.label === "string" && row.label.length > 0 && row.label.length <= 120 &&
         Number.isSafeInteger(row.quantity) && row.quantity >= 0 && typeof row.active === "boolean"
}
"""
TEST = """import assert from 'node:assert/strict'
import {valid} from './app/validate.mjs'
const row = {label:'Paper', quantity:5, active:true}
assert(valid(row))
for (const quantity of ['5',-1,null,0.5]) assert(!valid({...row,quantity}))
assert(!valid({...row,label:''}))
"""
PAGE = """"use client"
import {useEffect, useState} from "react"
export default function Catalog(){
 const [items, setItems]=useState([])
 const refresh=()=>fetch('/api/catalog?limit=7').then(r=>r.json()).then(setItems)
 useEffect(()=>{refresh()},[])
 return <main><h1>Catalog</h1><ol>{items.map(row=><li key={row.name}>{row.name} ({row.stock})</li>)}</ol></main>
}
"""
SMOKE = """import sys, tempfile
from pathlib import Path
from playwright.sync_api import sync_playwright
with tempfile.TemporaryDirectory(dir="/Volumes/WD_BLACK/System/Chrome_Profiles") as folder, sync_playwright() as pw:
    binary = max(Path("/Volumes/WD_BLACK/System/Caches/playwright").glob(
        "chromium_headless_shell-*/chrome-headless-shell-*/chrome-headless-shell"))
    with pw.chromium.launch_persistent_context(folder, headless=True, executable_path=str(binary)) as browser:
        page = browser.new_page()
        for width, height in [(1440,900),(390,844)]:
            page.set_viewport_size({"width":width,"height":height})
            page.goto("http://127.0.0.1:"+str(int(sys.argv[1]))+"/")
            page.get_by_text("Notebook (10)", exact=True).wait_for(timeout=8000)
            assert page.evaluate("document.body.scrollWidth <= innerWidth")
"""


def render(root, plan, inject):
    """Only allow literal mapping choices, status codes and one fixed SQL operation."""
    mapping = plan["mapping"]
    if (set(mapping) != {"name","stock","available"} or set(mapping.values()) != {"label","quantity","active"}
            or type(plan["status"]) is not int or plan["status"] not in (200,201)
            or plan["storage"] not in ("sqlite","echo")):
        raise ValueError("invalid_catalog_plan")
    if not (root/"node_modules").exists():
        modules = ROOT/"projects/products/app-clone/node_modules"
        if modules.resolve() != modules or not (modules/"next").is_dir():
            raise ValueError("missing_dependencies")
        subprocess.run(["cp","-cR",str(modules),str(root)],check=True)
    write = ""
    if not inject and plan["storage"] == "sqlite":
        write = 'db.prepare("INSERT INTO items VALUES (?, ?, ?)").run(values.label,values.quantity,Number(values.active))'
    source = ROUTE.replace("MAPPING",json.dumps(mapping)).replace("STATUS",str(plan["status"])).replace("WRITE",write)
    index = dict(missionSmoke=dict(script="ui.py", sqliteEnv="CATALOG_DB_PATH",
                                  flowReadback={"POST /api/catalog":"items.label"}))
    package = dict(name="catalog", private=True, scripts=dict(build="next build",test="node validate.test.mjs"))
    files = {"app/api/catalog/route.js":source, "app/validate.mjs":VALIDATE, "validate.test.mjs":TEST,
             "app/page.jsx":PAGE, "package.json":json.dumps(package),
             "app/layout.jsx":"export default function Layout({children}){return <html><body>{children}</body></html>}",
             "project-os/verification/feature-index.json":json.dumps(index), "project-os/verification/ui.py":SMOKE}
    for name, content in files.items():
        path = root/name
        if path.resolve() != path:
            raise ValueError("unsafe_path")
        path.parent.mkdir(exist_ok=True, parents=True)
        path.write_text(content)
    return list(files)


class Trial(TestPhase8MissionControl):
    def ask(self, role, text):
        with self.lock:
            if self.calls >= 34:
                raise RuntimeError("model_budget")
            self.calls += 1
        # Inputs are generated here, never forward raw browser, CLI or source artifacts.
        usage = []
        answer = project_ai.complete([dict(role="system",content="Return one valid JSON object only. No tools. "
            "Assess only the provided synthetic evidence. Role: " + role),dict(role="user",content=text)],900,usage=usage)
        obj = json.loads(answer.strip().removeprefix("```json").removesuffix("```").strip())
        print(role, obj.get("vote", "response"), flush=True)
        with self.lock:
            self.tokens += usage[0] or 0
        return obj, {"total_tokens":usage[0] or 0}

    def gateway(self, *, prompt, role_key, iteration_number, readonly, mission, **kwargs):
        assignment = prompt.split("=== ASSIGNMENT ===\n",1)[1]
        common = "Synthetic inventory website. First-party observed contract " + json.dumps(self.contracts)
        if "biểu quyết `" in assignment:
            vote = assignment.split("biểu quyết `",1)[1].split("`")[0]
            evidence = json.loads(assignment.split("\nBằng chứng: ",1)[1].splitlines()[0])
            # Use only synthetic architecture/measurement fields from this rehearsal.
            keys = ("architecture_summary","architecture_doc_bytes","acceptance_gates","has_site_recon",
                    "has_reference_screenshot","clean_room_passed","delta_overall_parity_pct","overall_parity_pct",
                    "unit_test_status","build_status","e2e_passed","e2e_total","blocking_defects_count")
            data = {k:evidence[k] for k in keys if k in evidence}
            if iteration_number:
                data["review"] = self.review
                data["tests"] = self.measurements
            else:
                data["planned_checks"] = self.plan
            guidance = assignment.split("LƯU Ý CỔNG ",1)[1].split("QUY TẮC BẮT BUỘC",1)[0]
            obj, usage = self.ask(role_key, common+"\n"+vote+"\n"+guidance+"\n"+
                json.dumps(data,ensure_ascii=False)+'\nDecide independently. JSON {"vote":"approve|revise|reject|abstain",'
                '"confidence_pct":number,"rationale":"one sentence","findings":[]}')
        elif "custom_roles" in assignment:
            obj, usage = self.ask(role_key,common+" Propose implementation strategy and optional public lookup keywords "
                "from pagination, validation, search. Use standard roles. JSON with ceo_brief, backend_terms, custom_roles [].")
        elif "Catalog: " in assignment:
            catalog = json.loads(assignment.split("Catalog: ")[-1].splitlines()[0])
            names = [n for n in catalog if re.fullmatch(r"[\w.-]+/[\w.-]+", n)]
            obj, usage = self.ask(role_key, common+" Available public projects: "+json.dumps(names)+
                " Only names known. Do these provide sufficient proof for importing code? Give rationale and contracts "
                "(empty array if no proven interface).")
        elif "architecture_summary" in assignment:
            feedback = [v["rationale"] for v in self.engine.get_mission_detail(self.mid)["consensus_votes"]
                        if v["vote"] in ("revise","reject")][:6]
            obj, usage = self.ask(role_key,common+" Prior concerns: "+json.dumps(feedback)+" Plan a commercial multi-user Next.js SQLite app with clean-room "
                "isolation, authentication, persistence, QA, visual comparison, mobile and desktop acceptance. "
                "Specify testable isolation, scrypt, RBAC, POST 201, GET+SQLite verification, no upstream calls, "
                "Playwright 1440/390 and >=99% visual comparison against snapshots. "
                "Return architecture_summary (4 sentences), stack, acceptance_gates and sprint_plan arrays of strings.")
            self.plan = obj
        elif not readonly:
            fault = next((v for v in ("create_not_visible","create_not_persisted","type_stock","type_available",
                                       "type_name","create_http_200") if v in assignment),None)
            if iteration_number > 1:
                self.assertIsNotNone(fault,"No actionable feedback in builder assignment")
            obj, usage = self.ask(role_key,common+" Generate a data plan. Source fields label (text), quantity (integer), "
                "active (boolean). Need durable writes and reads on the next request. Previous probe: "+str(fault)+
                '. Return {"mapping":{targetKey:sourceKey,...},"storage":"sqlite|echo","status":integer,'
                '"work_summary":"what to implement or repair"}.')
            files = render(self.ws,obj,iteration_number == 1)
            obj.update(files_changed=files,implemented_obligations=["api:GET /api/catalog","route:/api/catalog"])
        elif "ZERO-TOOL JSON EXTRACTION" in assignment:
            obj,usage = self.ask(role_key,assignment)
        else:
            evidence = json.loads(assignment.split("Bằng chứng Workspace thực tế: ",1)[1].splitlines()[0])
            checks = evidence["checks"]
            data = {k:checks.get(k) for k in ("runtime","response_contracts","unit_test_status","smoke")}
            data["build_status"] = evidence["build_status"]
            print("Measurements",data,flush=True)
            obj, usage = self.ask(role_key,common+" Review these independent measurements: "+json.dumps(data)+
                " Smoke checks seeded inventory visibility and overflow at 1440 and 390px. API pass requires shape, "
                "new POST, immediate GET and SQLite readback. Only listing UI and API, no authentication, no visual "
                "reference comparison or CRUD UI yet. No release without those. Give numeric functional and UX percentage estimates from 0 to 100 for the scoped features, no "
                "unobserved evidence. JSON keys functional_parity_pct, ux_parity_pct, rea_coverage_pct, "
                "visual_parity_desktop, visual_parity_mobile, e2e_passed, e2e_total, interaction_results (object), "
                "verified_obligations (choose from route:/, api:GET /api/catalog), blocking_defects, residual_notes, gaps "
                "(last four arrays of strings).")
            self.measurements = data
            self.review = obj
        return dict(ok=True,reply=json.dumps(obj),usage=usage)

    def step(self):
        result = self.engine.execute_cycle(self.mid,force_resource=True)
        detail = self.engine.get_mission_detail(self.mid)
        m = detail["mission"]
        print(m["current_phase"], m["status"],result.get("reason",""),flush=True)
        if result.get("fast_gate_failed"):
            raise RuntimeError(result["errors"][0][:300])
        self.assertTrue(result.get("ok"), result.get("error"))
        if detail["iterations"] and not result.get("deferred"):
            checks = detail["iterations"][0]["artifacts"]["checks"]
            self.proofs.append(checks["response_contracts"]["/api/catalog"])
        self.assertNotEqual(m["status"],"completed")
        self.assertFalse(result.get("deferred"), str(m.get("last_error",""))[:180])
        return m

    def run_trial(self):
        self.lock = threading.Lock()
        self.calls = self.tokens = 0
        self.proofs = []
        self.engine = MissionEngine(self.db,self.guard,self.gov,sf_root=self.tmp_root,notifier=Mock(),
            gateway_executor=self.gateway,run_external_tools=True,scout=ReplayScout(Snapshot(),self.guard,sf_root=ROOT))
        with browser(self.tmp_root,writes=True) as (target, port):
            m = self.engine.create_mission(target_url=target+"/",auto_start=False,config=dict(
                auto_blackbox_login=False, repository_discovery=dict(docker_trials=False,max_candidates=4)))["mission"]
            self.mid = m["id"]
            self.ws = Path(m["workspace_path"])
            self.assertTrue(self.ws.resolve().is_relative_to(self.tmp_root))
            self.engine._update_mission(self.mid,preflight_json=dict(m["preflight"],chrome_debug_port=port))
            self.contracts = self.step()["summary"]["discovery"]["response_contracts"]
            self.assertEqual(self.contracts["/api/catalog"]["create"]["status"],201)
        self.step()
        m = self.step()
        reuse = m["summary"]["backend_reuse"]
        print("GitHub",reuse["terms"],[r["repo"] for r in reuse["candidates"]],flush=True)
        self.assertTrue(reuse["candidates"])
        if m["current_phase"] == "architecture_spec":
            m = self.step()
        self.assertEqual(m["current_phase"],"build_loop")
        m = self.step()
        self.assertEqual(self.proofs,["create_not_visible"])
        self.assertIn("G5_interaction", m["summary"]["acceptance_report"]["acceptance"]["failed_gates"])
        m = self.step()
        self.assertEqual(self.proofs,["create_not_visible","pass"])
        print("PASS",self.proofs,"requests",self.calls,"tokens",self.tokens,
              "gates still open",m["summary"]["acceptance_report"]["acceptance"]["failed_gates"],flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live-ai",required=True,action="store_true",help="Allow up to 34 synthetic AI requests")
    parser.parse_args()
    test = Trial()
    test.setUp()
    try:
        with patch.dict(os.environ,HOME=str(test.tmp_root),NEXT_TELEMETRY_DISABLED="1"):
            test.run_trial()
    finally:
        test.tearDown()
