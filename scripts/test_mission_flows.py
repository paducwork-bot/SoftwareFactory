"""Isolated scan, reference safety, API readback and release gate regressions."""
import json
from http.server import BaseHTTPRequestHandler, HTTPServer
import threading
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from test_mission_backend import Scout, OBS
import test_factory_b_fixes as fixtures
import sf_resources
from control_plane import mission_backend as backend, mission_flows as flows, mission_playbooks as books
from control_plane import mission_engine as engine


class TestFlows(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir=backend.TEMP)
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.m = dict(summary={}, config={}, resolved_url="https://private.example.org", workspace_path=tmp.name,
                      preflight={"archetype": "saas_dashboard"})

    def test_backend_priority_pivot_and_bounded_attempts(self):
        self.m["summary"].update(backend_flows=list(flows.FLOWS))
        self.assertEqual(flows.focus(self.m, [])["key"], "ai_turn")
        def attempt(key, passed):
            return {"artifacts":{"checks":{"flow_focus":key, "flow_passed":passed}}}
        two = [attempt("ai_turn", {"ai_turn":False})] * 2
        self.assertEqual(flows.focus(self.m, two)["key"], "site_audit")
        self.m["summary"]["backend_flows"] = ["ai_turn"]
        self.assertEqual(flows.focus(self.m, two)["strategy"], "alternate")
        self.assertEqual(flows.focus(self.m, two * 2)["strategy"], "blocked")
        self.assertFalse(flows.focus(self.m, [attempt("ai_turn", {"ai_turn":True})] + two))
        self.assertEqual(flows.missing(self.m, {"smoke":"pass", "backend_flows":{"ai_turn":True}},
                                       {"ai_turn":True}), ("ai_turn",))

    def test_alternatives_require_specific_description_and_license(self):
        self.m["summary"].update(backend_flows=["site_audit"])
        class Search(Scout):
            def mission_repo_json(self, path, **params):
                if path == "search/repositories":
                    return {"items":[{"full_name":"other/fast","topics":["lighthouse"]},
                                     {"full_name":"other/service","description":"Run Google Lighthouse in CI"}]}
                return super().mission_repo_json(path, **params)
        plan = backend.plan(self.m, OBS, Search(), lambda *_: [], lambda:False, lambda *_:None)
        refs = [r for r in plan["candidates"] if r.get("alternative")]
        self.assertEqual([r["repo"] for r in refs], ["other/service"])
        self.assertEqual(refs[0]["decision"], "reference")
        self.assertEqual(refs[0]["license"], "MIT")
        self.assertNotIn("other/service", [r["repo"] for r in plan["selected"]])

    def test_signals_and_privacy(self):
        routes = ["/tenant/chatbots", "/api/proxy/tenant/runs/123/events", "/tenant/automations",
                  "/api/proxy/tenant/social/oauth/start?code=PRIVATE", "/api/proxy/tenant/site-connections",
                  "/api/proxy/tenant/analytics/connections"]
        folder = self.root / "exported-scripts"
        folder.mkdir()
        for n in range(60):
            (folder / f"x{n:02}.js").write_text('website_audit schedule' if n == 59 else 'analytics')
        detected = flows.detect(routes, {}, self.root)
        self.assertEqual(set(detected), {*flows.FLOWS, "duration"})
        self.assertEqual(flows.detect(routes, {"acceptance_spec":{"requires_backend":False}}, self.root), [])
        self.assertEqual(flows.detect(["/help?next=/api/ai/chat", "/privacy", "/analytics"], {}, self.root), [])
        self.m["summary"].update(backend_flows=detected, backend_terms=["rbac", "PRIVATE"])
        scout = Scout()
        scout.blocked = {"panva/oauth4webapi"}
        terms, _ = backend.goals(self.m, OBS)
        rows, _ = backend.discover(scout, terms, "saas_dashboard", backend.DEFAULTS, lambda: None, flows=detected)
        self.assertNotIn("panva/oauth4webapi", [r["repo"] for r in rows])
        self.assertIn("web-analytics", terms)
        self.assertNotIn("tenant/", str(scout.calls))
        self.assertNotIn("PRIVATE", str(scout.calls))
        self.assertLessEqual(len(rows), 10)

    def test_no_github_setting(self):
        self.m["summary"]["backend_flows"] = ["site_audit"]
        self.m["config"]["repository_discovery"] = {"search_github":False}
        scout = Scout()
        plan = backend.plan(self.m, OBS, scout, lambda *_: [], lambda:False, lambda *_:None)
        self.assertEqual(plan["candidates"], [])
        self.assertEqual(scout.calls, [])
        self.assertIn("site_audit", backend.brief(plan))

    def test_only_transient_discovery_is_retryable(self):
        plan = {"terms":["web-analytics"], "errors":["web-analytics: HTTP_503"]}
        self.assertTrue(backend.retry_discovery(plan))
        self.assertFalse(backend.retry_discovery(dict(plan, trials=1)))
        self.assertFalse(backend.retry_discovery(dict(plan, errors=["HTTP_401"])))
        self.assertFalse(backend.retry_discovery(dict(plan, errors=["license_not_allowed"])))

    def test_references_cannot_be_executed(self):
        self.m["summary"]["backend_flows"] = ["tracking"]
        scout = Scout()
        scout.names = ["umami-software/umami"]
        plan = backend.plan(self.m, OBS, scout, lambda *_: self.fail("reference passed to architect"),
                            lambda:False, lambda *_:None)
        self.assertEqual(plan["selected"], [])
        self.assertEqual(plan["candidates"][0]["decision"], "reference")
        self.assertNotIn("/git/blobs", str(scout.calls))
        self.assertIn("umami-software/umami", backend.brief(plan))

    def test_checked_server_real_subprocess_api_and_sqlite(self):
        folder = self.root / "project-os/verification"
        folder.mkdir(parents=True)
        (folder / "feature-index.json").write_text(json.dumps({"missionSmoke":{
            "sqliteEnv":"TEST_DB_PATH","script":"verify.py","flowReadback":{"tracking":"events.name"}}}))
        script = folder / "verify.py"
        script.write_text("""import http.client, json, os, sys
assert "TEST_DB_PATH" not in os.environ and "SF_AI_API_KEY" not in os.environ
marker = json.loads(os.environ["SF_MISSION_CHALLENGES"])["tracking"]
conn = http.client.HTTPConnection("127.0.0.1", int(sys.argv[1]), timeout=3)
conn.request("POST", "/api/track", marker.encode())
assert conn.getresponse().status == 201
""")
        def start(root, *, demo_db):
            class Handler(BaseHTTPRequestHandler):
                def do_POST(self):
                    db = sqlite3.connect(demo_db["TEST_DB_PATH"])
                    db.execute("CREATE TABLE events(name TEXT)")
                    db.execute("INSERT INTO events VALUES(?)", (self.rfile.read(int(self.headers["Content-Length"])).decode(),))
                    db.commit()
                    db.close()
                    self.send_response(201)
                    self.end_headers()
                def log_message(self, *args):
                    pass
            server = HTTPServer(("127.0.0.1", 0), Handler)
            threading.Thread(target=server.serve_forever, daemon=True).start()
            return server, f"http://127.0.0.1:{server.server_port}"
        def stop(server):
            server.shutdown()
            server.server_close()
        checks = {}
        with patch.object(engine,"_start_ephemeral_verify_server",start), patch.object(engine,"_stop_ephemeral_verify_server",stop):
            with engine._checked_verify_server(self.root, engine.mission_checks.registered_smoke(self.root),
                    flows=["tracking"], checks=checks) as (_, failure):
                self.assertEqual(failure, "")
                self.assertEqual(checks, {"backend_flows":{"tracking":True}})

    def test_isolated_readback_and_no_sql_from_manifest(self):
        folder = self.root / "project-os/verification"
        folder.mkdir(parents=True)
        index = folder / "feature-index.json"
        index.write_text(json.dumps({"missionSmoke":{"flowReadback":{"tracking":"events.name",
            "site_audit":"events.name; DELETE FROM events", "social_oauth":"v.name"}}}))
        db = self.root / "local.sqlite"
        markers = flows.challenges(["tracking","site_audit","social_oauth"])
        conn = sqlite3.connect(db)
        conn.execute("CREATE TABLE events(name TEXT)")
        conn.execute("CREATE VIEW v AS SELECT name FROM events")
        conn.executemany("INSERT INTO events VALUES (?)", [(s,) for s in markers.values()])
        conn.commit()
        conn.close()
        self.assertEqual(flows.readback(self.root, db, markers), {"tracking":True,"site_audit":False,"social_oauth":False})
        self.assertFalse(flows.readback(self.root, db, flows.challenges(["tracking"]))["tracking"])
        link = self.root / "link"
        link.symlink_to(db)
        self.assertFalse(any(flows.readback(self.root, link, markers).values()))

    def test_integration_g5_requires_current_readback_and_independent_result(self):
        self.m["summary"]["backend_flows"] = ["tracking", "ai_turn"]
        self.m["config"]["project_ai"] = True
        checks = dict(smoke="pass", ai_calls=2, backend_flows={"tracking":True, "ai_turn":True})
        results = dict(tracking="passed", ai_turn="passed")
        def vote(checks, interactions):
            return books.evaluate_website_acceptance_gates(mission=self.m,workspace_path=self.root,
                ws_evidence={"checks":checks}, critic_eval=dict(e2e_total=87, e2e_passed=87,
                overall_parity_pct=100, interaction_results=interactions),
                consensus_passed=True)["acceptance"]["gates"]["G5_interaction"]["status"]
        self.assertEqual(vote(checks,results), "passed")
        self.assertEqual(vote(checks,{}), "failed")
        self.assertEqual(vote({},results), "failed")
        self.assertEqual(vote(dict(checks,ai_calls=1),results), "failed")
        self.assertEqual(vote(dict(checks,backend_flows={"tracking":1,"ai_turn":True}),results), "failed")

    def test_reopening_legacy_keeps_scan_but_enters_planning(self):
        fixture = fixtures.TestLongHorizonFallbackHardening()
        fixture.setUp()
        self.addCleanup(fixture.tearDown)
        eng = fixture._make_engine()
        fixture._seed_mission_and_agents(eng, "legacy")
        eng._update_mission("legacy", status="completed", current_phase="release_ready",
                            summary_json={"discovery":{"discovered_routes":["/api/analytics/events"]}})
        eng._apply_feedback("legacy","recheck")
        detail = eng.get_mission_detail("legacy")
        self.assertEqual(detail["mission"]["current_phase"],"architecture_spec")
        self.assertIn("api:tracking",[o["obligation_key"] for o in detail["obligations"]])
        eng._update_obligations_after_iteration(mission_id="legacy",iteration_number=1,implemented_keys=[],
            verified_keys=[],clean_room_ok=True,desktop_score=None,mobile_score=None,failed_flows=("tracking",))
        self.assertEqual(next(o["status"] for o in eng.get_mission_detail("legacy")["obligations"]
                              if o["obligation_key"]=="api:tracking"), "gap")

    def test_scoped_connector(self):
        p = {"slug":"app","ai_session_eligible":True}
        c = dict(id="bot",enabled=True,runtime="identity_verified")
        self.assertEqual(sf_resources.project_scope(p,c,{},[{"scope":"projects","projects":["other"]}],set()),"outside_project_scope")
        self.assertEqual(sf_resources.project_scope(p,c,{"bound_adapters":[]},[],{"a"}),"no_verified_adapter")
        self.assertEqual(sf_resources.project_scope(p,c,{},[],set()),"identity_only")

    def test_saved_report_is_not_a_plan(self):
        name = "mis_123_demo"
        path = backend.replay_path(self.root, name)
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps(dict(mission_id=name, mode="isolated_replay", candidates=[])))
        self.assertIsNotNone(backend.saved_replay(self.root, name))
        self.assertIsNone(backend.saved_replay(self.root, "../etc"))
        path.write_text(json.dumps(dict(mission_id="other", mode="isolated_replay", candidates=[])))
        self.assertIsNone(backend.saved_replay(self.root, name))


if __name__ == "__main__":
    unittest.main()
