"""Opt-in integration rehearsal. Real GitHub, builds, browser and AI. Synthetic mission roles."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import subprocess
from unittest.mock import Mock, patch

from sf_mission_replay import ROOT, ReplayScout, Snapshot, project_ai, read_scan
from test_mission_control import MissionEngine, TestPhase8MissionControl
from control_plane import mission_flows as flows, mission_playbooks as books


# A regression confined to today's campaign events escapes tests of older fixtures.
GOOD = "COUNT(DISTINCT session_id) AS visits"
BAD = ("COUNT(DISTINCT CASE WHEN julianday('now')-julianday(created_at)<1 "
       "AND campaign!='' THEN event_id ELSE session_id END) AS visits")


class Rehearsal(TestPhase8MissionControl):
    def gateway(self, *, prompt, iteration_number, readonly, **kwargs):
        result = {}
        if "biểu quyết" in prompt:
            result = dict(vote="approve", confidence_pct=99, rationale="Synthetic vote", findings=[])
        elif "custom_roles" in prompt:
            result = dict(ceo_brief="Isolated regression", custom_roles=[])
        elif "Catalog:" in prompt:
            catalog = json.loads(prompt.split("Catalog: ")[-1].splitlines()[0])
            result = {"contracts": [
                dict(repo=repo, path=next(iter(symbols)), symbol="parse", obligation=flows.DURATION,
                     cases=[dict(args=["5m"], expected=300000), dict(args=["3d"], expected=259200000)])
                for repo, symbols in catalog.items() if repo in flows.MODULES
            ]}
        elif "architecture_summary" in prompt:
            result = dict(architecture_summary="Isolated API", stack=["Next.js"])
        elif not readonly:
            print("Builder attempt", iteration_number, kwargs.get("role_key"), flush=True)
            self.builders.append(iteration_number)
            if iteration_number == 1:
                self.index.write_bytes(self.registration)
            elif "duplicate_visit" in prompt:
                # Send only this synthetic SQL exercise. No project files or captured data.
                task = ("SQLite analytics counts repeated events from the same session twice. "
                        "Each event has event_id and session_id. Correct this aggregate to count unique "
                        "sessions regardless of campaign. Return only JSON with these keys: "
                        "function (COUNT or SUM), distinct (boolean), column (event_id or session_id). "
                        "Current broken aggregate: " + BAD)
                if not self.attempted:
                    self.attempted = True
                    answer = project_ai.complete([{"role":"user", "content":task}], 180).strip()
                    plan = json.loads(answer.removeprefix("```json").removesuffix("```").strip())
                    # Render a single verified aggregate. Never execute free-form model output.
                    self.validated = (plan.get("function") == "COUNT" and plan.get("distinct") is True
                                      and plan.get("column") == "session_id")
                    print("AI aggregate validated", self.validated, flush=True)
                if self.validated:
                    self.service.write_text(self.service.read_text().replace(BAD, GOOD))
            result = dict(work_summary="Check visit counts", implemented_obligations=["api:tracking"],
                          files_changed=["src/lib/workspace-service.ts"])
        elif "functional_parity_pct" in prompt:
            # Overclaim intentionally. The engine must veto it, even with real DB writes.
            result = dict(functional_parity_pct=99.9, ux_parity_pct=99.9, visual_parity_desktop=99.9,
                          visual_parity_mobile=99.9, rea_coverage_pct=100, e2e_passed=20, e2e_total=20,
                          interaction_results=dict.fromkeys(flows.FLOWS, True), gaps=[], blocking_defects=[],
                          residual_notes=[], verified_obligations=[o["obligation_key"] for o in
                          self.engine.get_mission_detail(self.mid)["obligations"]])
        return dict(ok=True, reply=json.dumps(result), usage={"total_tokens":1})

    def cycle(self):
        tick = self.engine.scheduler_tick(async_dispatch=False)
        self.assertTrue(tick["dispatched"],tick.get("reason"))
        self.assertEqual(tick["mission_id"],self.mid)
        response = tick["cycle_result"]
        with self.db.connection() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM factory_execution_leases WHERE holder_id=?",
                                        (tick["holder_id"],)).fetchone()[0],0)
        detail = self.engine.get_mission_detail(self.mid)
        mission = detail["mission"]
        last = (detail["iterations"] or [{}])[0]
        checks = (last.get("artifacts") or {}).get("checks", {})
        print(json.dumps(dict(phase=mission["current_phase"], status=mission["status"],
                              reason=response.get("reason"), checks=checks)), flush=True)
        self.assertNotEqual(mission["status"], "completed")
        return mission, checks

    def rehearse(self):
        snapshot = Snapshot()
        source, obs = read_scan("app-clone", snapshot)
        app = Path(source["workspace_path"])
        self.assertEqual(app, ROOT / "projects/products/app-clone")
        routes = [o["obligation_key"][6:] for o in obs if o["obligation_key"].startswith("route:")]
        scripts = app / ".mission-artifacts/exported-scripts"
        surface = books.extract_interactive_surface_from_scripts(scripts)
        self.builders = []
        self.attempted = self.validated = False
        self.engine = MissionEngine(
            self.db, self.guard, self.gov, sf_root=self.tmp_root, notifier=Mock(), gateway_executor=self.gateway,
            http_probe=lambda url: dict(ok=True, status_code=200, final_url=url, html="<title>Test</title>", error=""),
            run_external_tools=False, scout=ReplayScout(snapshot, self.guard, sf_root=ROOT))
        self.engine._adapter_models_override = {
            "agy_local":["gemini-4-neon-high","gemini-4-carbon-high","gemini-4-hydrogen-high"],
            "codex_local":["cx/gpt-6.1-sol","cx/gpt-6-sol","gpt-6-astra"]}
        mission = self.engine.create_mission(target_url="https://product.example/", auto_start=False,
            config=dict(auto_blackbox_login=False, project_ai=True, project_ai_calls=6,
                        repository_discovery=dict(docker_trials=False)))["mission"]
        self.mid = mission["id"]
        ws = Path(mission["workspace_path"])
        self.assertTrue(ws.resolve().is_relative_to(self.tmp_root))
        export = ws / ".mission-artifacts/exported-scripts"
        export.mkdir(parents=True, exist_ok=True)
        # Keep only fixed detector hints, never copy upstream JavaScript into a builder workspace.
        hints = ("website_audit", "auto_reply", "social_post", "schedule", "content_plan")
        (export / "observed.js").write_text(" ".join(k for k in hints if any(
            k in p.read_text(errors="ignore") for p in scripts.glob("*.js") if not p.is_symlink())))
        saved = dict(discovered_routes=routes, interactive_surface=surface, notes=[])
        with patch("control_plane.mission_engine.run_rea_discovery_step", return_value=saved):
            mission, _ = self.cycle()
        self.assertEqual(set(mission["summary"]["backend_flows"]), set(flows.FLOWS) | {"duration","browser_tasks"})
        self.cycle()
        self.engine._run_external_tools = True
        mission, _ = self.cycle()
        self.assertEqual(mission["current_phase"], "build_loop")
        print("Candidates", [r["repo"] for r in mission["summary"]["backend_reuse"]["candidates"]], flush=True)
        for name in ("src", "tests", "public", "scripts", "project-os", "node_modules", "package.json",
                     "pnpm-lock.yaml", "next.config.ts", "next-env.d.ts", "postcss.config.mjs", "tsconfig.json",
                     ".gitignore", "AGENTS.md"):
            path = app / name
            self.assertFalse(path.is_symlink())
            subprocess.run(["cp", "-cR", str(path), str(ws)], check=True)
        self.index = ws / "project-os/verification/feature-index.json"
        self.service = ws / "src/lib/workspace-service.ts"
        for p in (self.index, self.service):
            self.assertEqual(p.resolve(), p)
        self.registration = self.index.read_bytes()
        self.index.unlink()  # First builder must be able to register its UI script in the same round.
        self.assertIn(GOOD, self.service.read_text())
        self.service.write_text(self.service.read_text().replace(GOOD, BAD))
        mission, checks = self.cycle()
        self.assertEqual(checks["probes"]["tracking"], "duplicate_visit")
        self.assertTrue(checks["backend_flows"]["tracking"])
        self.assertFalse(checks["flow_passed"]["tracking"])
        mission, checks = self.cycle()
        self.assertTrue(BAD not in self.service.read_text(), "repair_not_applied")
        self.assertEqual(checks["smoke"], "pass")
        self.assertEqual(checks["ai_calls"], 6)
        self.assertEqual(checks["browser_tracking"], "pass")
        self.assertEqual(checks["browser_tasks"], "pass")
        self.assertEqual(checks["probes"], {**dict.fromkeys(flows.FLOWS, "pass"), "social_oauth":"needs_auth"})
        self.assertEqual(mission["summary"]["backend_reuse"]["integrated_count"], 1)
        self.assertIn("G5_interaction", mission["summary"]["acceptance_report"]["acceptance"]["failed_gates"])
        mission, _ = self.cycle()
        self.assertEqual(mission["status"], "paused")
        self.assertEqual(self.builders, [1, 2])
        idle = self.engine.scheduler_tick(async_dispatch=False)
        self.assertFalse(idle["dispatched"])
        self.assertEqual(idle["reason"],"no_eligible_missions")
        print("PASS: scheduled dispatch, lease release, veto, repair, provider wait and idle. No release.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live-ai", required=True, action="store_true", help="Allow up to 13 synthetic AI requests")
    parser.parse_args()
    test = Rehearsal()
    test.setUp()
    try:
        with patch.dict(os.environ, HOME=str(test.tmp_root), NEXT_TELEMETRY_DISABLED="1"):
            test.rehearse()
    finally:
        test.tearDown()
