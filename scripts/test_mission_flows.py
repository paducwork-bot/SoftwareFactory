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
from control_plane import mission_engine as engine, mission_schema as schema, mission_probes as probes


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

    def test_generic_response_shapes_are_private_bounded_and_enforced(self):
        prop = {"path":[{"kind":"array-element"},{"kind":"property","name":"stock"}],"types":["number"]}
        shape = {"root_type":"array", "properties":[prop, dict(prop,path=[prop["path"][0],
                 {"kind":"property","name":"secret"}])]}
        row = dict(method="GET", url="https://example.org/api/catalog?code=PRIVATE", status=200,
                   body_shapes={"response":shape, "raw":"PRIVATE"})
        raw = {"network":{"requests":[row, dict(row, method="POST",url="https://example.org/api/update"),
                 dict(row,url="https://example.org.fake/api/orders"),dict(row,url="https://example.org/api/logout")]}}
        got = schema.capture(raw, "https://example.org")
        self.assertEqual(got, {"/api/catalog":{"root":"array","fields":{"stock":["number"]},"query_omitted":True}})
        self.assertEqual(schema.verify("http://external.invalid",got),{"/api/catalog":"not_checked"})
        self.assertEqual(schema.compare(got["/api/catalog"], [{"stock":4}]), "pass")
        for invalid in ([], [{"stock":False}], [{}], {"stock":4}):
            self.assertNotEqual(schema.compare(got["/api/catalog"], invalid), "pass")
        self.m["summary"]["discovery"] = {"response_contracts":got}
        for proof, state in (({}, "failed"), ({"/api/catalog":"wrong_root"},"failed"),
                             ({"/api/catalog":"pass"},"passed")):
            gate = books.evaluate_website_acceptance_gates(mission=self.m,workspace_path=self.root,
                ws_evidence={"checks":{"response_contracts":proof}},
                critic_eval=dict(e2e_total=50,e2e_passed=50,overall_parity_pct=100),
                consensus_passed=True)["acceptance"]["gates"]["G5_interaction"]
            self.assertEqual(gate["status"],state)

    def test_rea_matches_origin_and_excludes_other_tabs(self):
        from types import SimpleNamespace
        targets = [{"url":url, "target_id":"unrelated"} for url in [
            "https://example.org.fake/?session=PRIVATE", "https://example.org:88", "http://example.org"]]
        output = json.dumps({"normalized_result":{"targets":targets}})
        with patch.object(books.subprocess,"run",return_value=SimpleNamespace(returncode=0,stdout=output)) as cli:
            result = books.run_rea_discovery_step(resolved_url="https://example.org/", artifacts_dir=self.root,blocked={})
        self.assertEqual(result["capture_status"], "no_target")
        self.assertEqual(result["rea_targets"], [])
        self.assertNotIn("PRIVATE", json.dumps(result))
        self.assertFalse((self.root / "rea-browser-targets.json").exists())
        self.assertFalse(any(c.args[0][1] == "inspect-web-page" for c in cli.call_args_list))

    def test_private_query_is_never_replayed_and_routes_rotate(self):
        raw = {"network":{"requests":[dict(method="GET", status=200,
            url="https://example.org/api/" + path, body_shapes={"response":{"root_type":"array"}})
            for path in ["feed?since=PRIVATE", "inventory?key=PRIVATE", "profile"]]}}
        contracts = schema.capture(raw, "https://example.org")
        self.assertNotIn("PRIVATE", json.dumps(contracts))
        seen = []
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass
            def do_GET(self):
                seen.append(self.path)
                self.send_response(403 if self.path.endswith("profile") else 200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b"{}")
        with HTTPServer(("127.0.0.1", 0), Handler) as server:
            threading.Thread(target=server.serve_forever, daemon=True).start()
            try:
                got = schema.verify(f"http://127.0.0.1:{server.server_port}", contracts)
            finally:
                server.shutdown()
        self.assertEqual(seen, ["/api/feed?since=0","/api/profile"])
        self.assertEqual(list(got.values()), ["wrong_root","needs_query_context","needs_test_session"])
        self.m["summary"]["discovery"] = {"response_contracts":contracts}
        history = [{"artifacts":{"checks":{"response_contracts":got,"schema_focus":path}}} for path in got]
        self.assertEqual(schema.focus(self.m, history[:1])[0], "/api/inventory")
        self.assertEqual(schema.focus(self.m, history * 4), ("/api/feed", 4, "wrong_root"))

    def test_authenticated_workspace_requires_session_probe_and_revocation(self):
        self.m["summary"].update(backend_flows=["tracking"], blackbox_auth={"authenticated":True})
        checks = dict(smoke="pass", probes={"tracking":"pass"}, backend_flows={"tracking":True})
        self.assertTrue(flows.requires_identity(self.m))
        def gate(result):
            return books.evaluate_website_acceptance_gates(mission=self.m,workspace_path=self.root,
                ws_evidence={"checks":dict(checks,identity=result)},
                critic_eval=dict(e2e_total=10,e2e_passed=10,interaction_results={"tracking":True}),
                consensus_passed=True)["acceptance"]["gates"]["G5_interaction"]["status"]
        self.assertEqual(gate(None),"failed")
        self.assertEqual(gate("session_still_active"),"failed")
        self.assertEqual(gate("pass"),"passed")
        class Stale:
            def __init__(self,url,deadline):
                self.email = self.cookie = str(id(self))
                self.prefix = "/api/proxy/" + self.cookie + "/"
                self.http_only = True
            def api(self,*args,**kwargs):
                return dict(authenticated=True,user={"email":self.email},workspaces=[{"slug":self.email}])
        with patch.object(probes,"Client",Stale):
            self.assertEqual(probes.identity("http://127.0.0.1:1",self.root,None),"session_still_active")
        self.m["summary"]["blackbox_auth"]["authenticated"] = False
        self.assertFalse(flows.requires_identity(self.m))

    def test_startup_requires_matching_origin_and_independent_interaction(self):
        target = "https://example.org"
        row = dict(url=target+"/api/list?limit=PRIVATE",status=200,mime_type="application/json",method="GET")
        rows = [row,dict(row,method="POST"),dict(row,status=403,url=target+"/api/private"),
                dict(row,mime_type="text/html",url=target+"/api/html"),dict(row,url=target+"/api/logout"),
                dict(row,url="https://example.org.fake/api/other"),dict(row,url=target+"/api/metrics")]
        got = schema.startup(dict(api_responses=rows),target)
        self.assertEqual(set(got),{"/api/list","/api/metrics"})
        self.assertNotIn("PRIVATE", json.dumps(got))
        self.assertEqual(got["/api/list"]["synthetic_params"],["limit"])
        self.assertEqual(schema.compare(got["/api/list"],{"error":"no"}),"error_response")
        self.assertEqual(schema.compare(got["/api/list"],[]),"empty_result")
        disc = dict(response_contracts={"/api/metrics":dict(root="array",fields={"name":["string"]})})
        auth = dict(ok=True,final_url=target,startup_apis=got)
        schema.merge_startup(disc,auth,target+":8080")
        self.assertNotIn("/api/list",disc["response_contracts"])
        schema.merge_startup(disc,auth,target)
        self.assertNotIn("transport_only",disc["response_contracts"]["/api/metrics"])
        self.m["summary"]["discovery"] = disc
        for results, state in (({}, "failed"),({"GET /api/list":True},"passed")):
            gate = books.evaluate_website_acceptance_gates(mission=self.m,workspace_path=self.root,
                ws_evidence={"checks":{"response_contracts":dict.fromkeys(got,"pass")}},
                critic_eval=dict(e2e_total=10,e2e_passed=10,interaction_results=results),
                consensus_passed=True)["acceptance"]["gates"]["G5_interaction"]
            self.assertEqual(gate["status"],state)

    def test_pagination_and_two_synthetic_accounts(self):
        path = "/api/items"
        fields = {"title":["string"]}
        contract = dict(root="array",fields=fields,create=dict(fields=fields,status=201),synthetic_params=["limit"])
        class Handler(BaseHTTPRequestHandler):
            def log_message(self,*args):
                pass
            def respond(self,status,data,user=None):
                self.send_response(status)
                self.send_header("Content-Type","application/json")
                if user:
                    self.send_header("Set-Cookie","tenant="+user+"; HttpOnly")
                self.end_headers()
                self.wfile.write(json.dumps(data).encode())
            def do_POST(self):
                row = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                if self.path == "/api/auth/register":
                    user = row["name"]
                    self.server.rows["tenant="+user] = [{"title":"Tea"},{"title":"Paper"}]
                    return self.respond(201,{"workspace":{"slug":user}},user)
                self.server.rows[self.headers["Cookie"]].insert(0,row)
                self.respond(201,row)
            def do_GET(self):
                user = self.headers.get("Cookie")
                if user not in self.server.rows:
                    return self.respond(401,{})
                rows = self.server.rows[user]
                if self.server.mode == "shared":
                    rows = next(iter(self.server.rows.values()))
                if self.server.mode != "unpaged" and self.path.endswith("limit=1"):
                    rows = rows[:1]
                self.respond(200,rows)
        with HTTPServer(("127.0.0.1",0),Handler) as server:
            threading.Thread(target=server.serve_forever,daemon=True).start()
            try:
                url = f"http://127.0.0.1:{server.server_port}"
                for mode,reason in (("shared","tenant_isolation_unverified"),("unpaged","page_size_ignored"),("private","pass")):
                    server.mode, server.rows = mode, {}
                    result = schema.verify(url,{path:contract},readback=lambda *_:True)
                    self.assertEqual(result[path],reason)
                    self.assertEqual(len(server.rows),2)
                    self.assertFalse(any(key in json.dumps(result) for key in server.rows))
            finally:
                server.shutdown()

    def test_nested_shapes_optional_fields_and_catalog_search(self):
        def prop(names, kind, count=2):
            return dict(path=[{"kind":"property", "name":k} if k else {"kind":"array-element"}
                              for k in names.split("/")], types=[kind], observations=count)
        properties = [prop("items","array",1),prop("items/","object"),prop("items//name","string"),
                      prop("items//price","number"),prop("items//label","string",1),prop("items//token","string")]
        row = dict(method="GET", url="https://example.org:443/api/privateTenant?limit=7", status=200,
                   body_shapes={"response":dict(root_type="object",properties=properties)})
        got = schema.capture({"network":{"requests":[row]}}, "https://example.org")
        contract = got["/api/privateTenant"]
        self.assertNotIn("token", json.dumps(contract))
        valid = [{"name":"Tea","price":12,"label":"hot"},{"name":"Coffee","price":10}]
        self.assertEqual(schema.compare(contract, {"items":valid}), "pass")
        for invalid, reason in (({"price":1},"missing_items[].name"), ({"name":"a","price":"x"},"type_items[].price")):
            self.assertEqual(schema.compare(contract, {"items":[*valid,invalid]}), reason)
        self.assertNotEqual(schema.compare(contract, {"items":[]}), "pass")
        self.assertEqual(schema.compare({"root":"array","fields":{"price":["number"]}},[valid[0],{}]), "missing_price")
        self.m["preflight"]["archetype"] = "content_web_app"
        self.assertEqual(backend.goals(self.m,[]), ([], "simple_site"))
        self.m["summary"]["discovery"] = {"response_contracts":got}
        self.assertEqual(backend.goals(self.m,[]), (["pagination","json-schema"], ""))
        self.m["config"]["acceptance_spec"] = {"requires_backend":False}
        self.assertEqual(backend.goals(self.m,[]), ([], "no_backend"))

    def test_observed_post_needs_actual_sqlite_and_api_readback(self):
        prop = {"kind":"property","name":"name"}
        field = dict(path=[prop],types=["string"])
        create = dict(root_type="object",properties=[field])
        read = dict(root_type="array",properties=[dict(field,path=[{"kind":"array-element"},prop])])
        post = dict(method="POST",url="https://example.org/api/items",status=201,body_shapes={"request":create})
        get = dict(post, method="GET", status=200, body_shapes={"response":read})
        def capture(row):
            return schema.capture({"network":{"requests":[row,get]}}, "https://example.org")
        contracts = capture(post)
        path = "/api/items"
        self.assertEqual(contracts[path]["create"],dict(fields={"name":["string"]},status=201))
        for unsafe in [dict(post, url=post["url"]+"?password=PRIVATE"), dict(post, status=400), dict(post,
                     body_shapes={"request":dict(create,properties=[field,dict(field,path=[dict(prop,name="token")])])})]:
            self.assertNotIn("create", capture(unsafe)[path])
        folder = self.root/"project-os/verification"
        folder.mkdir(parents=True)
        (folder/"feature-index.json").write_text(json.dumps({"missionSmoke":{"flowReadback":{"POST /api/items":"items.name"}}}))
        db = self.root/"items.sqlite"
        rows = [{"name":"Seed"}]
        class Handler(BaseHTTPRequestHandler):
            def log_message(self,*args):
                pass
            def do_GET(self):
                self.send_response(200)
                self.send_header("Content-Type","application/json")
                self.end_headers()
                self.wfile.write(json.dumps(rows).encode())
            def do_POST(self):
                row = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                if self.server.mode != "echo":
                    rows.append(row)
                if self.server.mode == "persist":
                    with sqlite3.connect(db) as conn:
                        conn.execute("CREATE TABLE items(name TEXT)")
                        conn.execute("INSERT INTO items VALUES (?)",(row["name"],))
                    conn.close()
                self.send_response(201)
                self.end_headers()
        with HTTPServer(("127.0.0.1", 0), Handler) as server:
            threading.Thread(target=server.serve_forever, daemon=True).start()
            try:
                url = f"http://127.0.0.1:{server.server_port}"
                self.assertEqual(schema.verify(url,contracts)[path],"needs_isolated_readback")
                with patch.object(engine.mission_checks,"smoke_test",return_value=""):
                    for mode, reason in (("echo","create_not_visible"),("memory","create_not_persisted"),("persist","pass")):
                        server.mode = mode
                        checks = {}
                        def start(root, demo_db):
                            nonlocal db
                            db = Path(demo_db["DEMO_DB_PATH"])
                            return None,url
                        with patch.object(engine,"_start_ephemeral_verify_server",side_effect=start), engine._checked_verify_server(
                                self.root,(folder/"ui.py","DEMO_DB_PATH"),checks=checks,schemas=contracts):
                            self.assertEqual(checks["response_contracts"][path], reason)
                            self.assertNotIn(rows[-1]["name"],json.dumps(checks))
            finally:
                server.shutdown()

    def test_workspace_chat_needs_browser_and_provider_history(self):
        from types import SimpleNamespace
        found = flows.detect(["/demo/tasks", "/demo/chatbots", "/api/runs/23/events"], {})
        self.assertEqual(found, ["ai_turn","browser_tasks"])
        self.m["summary"]["backend_flows"] = found
        checks = dict(ai_calls=2,smoke="pass",probes={"ai_turn":"pass"},backend_flows={"ai_turn":True})
        self.assertEqual(flows.missing(self.m,checks,{"ai_turn":True}),("ai_turn",))
        checks["browser_tasks"] = "pass"
        self.assertFalse(flows.missing(self.m,checks,{"ai_turn":True}))
        workspace = object.__new__(probes.Workspace)
        workspace.ai = SimpleNamespace(lock=threading.Lock())
        workspace.browser_turn = lambda *_:"pass"
        with self.assertRaisesRegex(probes.Failure, "provider_turns_unverified"):
            workspace.ai_turn("sfexample")
        def browser(prompts,expected):
            history = []
            for question, answer in zip(prompts,expected):
                history.append(dict(role="user",content=question))
                workspace.ai.observe(history,answer)
                history.append(dict(role="assistant",content=answer))
            return "pass"
        workspace.browser_turn = browser
        workspace.ai_turn("sfexample")
        self.assertIsNone(workspace.ai.observe)
        self.assertNotEqual(engine._backend_contract_digest(self.m), engine._backend_contract_digest(
            dict(self.m,summary={"backend_flows":["ai_turn"]})))

    def test_browser_consent_is_an_additional_tracking_requirement(self):
        for path in ("/visits.js","/api/visits"):
            observed = flows.detect([path], {})
            self.assertEqual(observed, ["tracking","browser_tracking"])
            self.assertIn("data-consent", flows.brief(observed))
            self.m["summary"]["backend_flows"] = observed
            checks = dict(smoke="pass",probes={"tracking":"pass"},backend_flows={"tracking":True})
            self.assertEqual(flows.missing(self.m,checks,{"tracking":True}),("tracking",))
            checks["browser_tracking"] = "pass"
            self.assertFalse(flows.missing(self.m,checks,{"tracking":True}))
        self.assertEqual(flows.detect(["/api/ga4/reports"],{}),["tracking"])

    def test_ai_access_is_separate_from_feature_discovery(self):
        self.assertEqual(flows.detect(["/api/summary"], {"project_ai":True}), [])
        self.assertEqual(flows.detect([], {"acceptance_spec":{"required_interactions":["ai_turn"]}}), ["ai_turn"])

    def test_deferred_access_waits_only_after_actionable_work(self):
        self.m["summary"]["backend_flows"] = ["ai_turn", "tracking", "social_oauth"]
        checks = {"smoke":"pass", "flow_passed":{"tracking":True},
                  "probes":{"ai_turn":"needs_ai", "social_oauth":"needs_auth", "tracking":"pass"}}
        self.assertEqual(len(flows.waiting(self.m,checks,[])),2)
        self.assertFalse(flows.waiting(self.m,checks,[dict(obligation_key="route:/other")]))
        self.assertFalse(flows.waiting(self.m,dict(checks,integration_errors=1),[]))
        checks["flow_passed"]["tracking"] = False
        checks["probes"]["tracking"] = "duplicate_visit"
        self.assertFalse(flows.waiting(self.m,checks,[]))
        item = flows.focus(self.m,[{"artifacts":{"checks":checks}}])
        self.assertEqual(item["key"], "tracking")
        self.assertIn("duplicate_visit",item["hint"])

    def test_unknown_origin_and_unrelated_ai_success_do_not_pass(self):
        self.assertEqual(probes.run("http://external.invalid","",{},None,{"ai_turn":"test"}),
                         {"ai_turn":"register_invalid_origin"})
        from types import SimpleNamespace
        workspace = object.__new__(probes.Workspace)
        workspace.ai = SimpleNamespace(lock=threading.Lock(), successes=2)
        workspace.isolated = lambda _: None
        def fake(path, body=None, **kwargs):
            if path == "tasks":
                workspace.ai.observe([{"role":"user","content":"other"}], "42")
                return {"run":{"id":"synthetic"}}
            if path.endswith("messages"):
                return {}
            return {"events":[{"message":v,"event_type":"assistant.reply"} for v in ("147","158")]}
        workspace.api = fake
        with patch.object(probes.secrets,"randbelow",return_value=0):
            with self.assertRaisesRegex(probes.Failure, "provider_turns_unverified"):
                workspace.ai_turn("sfexample")
        self.assertIsNone(workspace.ai.observe)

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
        routes = ["/tenant/library", "/tenant/media", "/api/proxy/tenant/brands/1/dna", "/tenant/chatbots", "/tenant/content", "/tenant/calendar", "/tenant/plans", "/tenant/crm", "/api/proxy/tenant/runs/123/events", "/tenant/automations",
                  "/api/proxy/tenant/social/oauth/start?code=PRIVATE", "/api/proxy/tenant/site-connections",
                  "/api/proxy/tenant/analytics/connections"]
        folder = self.root / "exported-scripts"
        folder.mkdir()
        for n in range(60):
            (folder / f"x{n:02}.js").write_text('website_audit schedule auto_reply social_post content_plan "/api/test?key=PRIVATE"' if n == 59 else 'analytics')
        (folder / "leak.js").symlink_to(self.root / "outside.js")
        (self.root / "outside.js").write_text('"/api/symlink"')
        self.assertEqual(books.extract_interactive_surface_from_scripts(folder)["api_paths"], ["/api/test"])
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
assert "SF_MISSION_CHALLENGES" not in os.environ
""")
        def start(root, *, demo_db):
            class Handler(BaseHTTPRequestHandler):
                def respond(self, status, value, name=None):
                    self.send_response(status)
                    if name:
                        self.send_header("Set-Cookie", "tenant=" + name + "; HttpOnly")
                    self.end_headers()
                    self.wfile.write(json.dumps(value).encode())
                def do_GET(self):
                    slug = self.path.split("/")[3]
                    if self.headers["Cookie"] != "tenant=" + slug:
                        return self.respond(403, {})
                    with sqlite3.connect(demo_db["TEST_DB_PATH"]) as db:
                        count = db.execute("SELECT count(DISTINCT sid) FROM events WHERE tenant=?", (slug,)).fetchone()[0]
                    db.close()
                    self.respond(200, {"overview":{"kpis":{"websiteVisits":count}}})
                def do_POST(self):
                    data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                    db = sqlite3.connect(demo_db["TEST_DB_PATH"])
                    db.execute("CREATE TABLE IF NOT EXISTS events(tenant, id PRIMARY KEY, name, sid)")
                    if self.path == "/api/auth/register":
                        db.close()
                        name = data["name"]
                        return self.respond(201, {"workspace":{"slug":name}}, name)
                    row = db.execute("INSERT OR IGNORE INTO events VALUES(?,?,?,?)",
                        (self.path.split("/")[3], data["event_id"], data["campaign"], data["session_id"]))
                    db.commit()
                    db.close()
                    self.respond(201 if row.rowcount else 200, {})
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
                self.assertEqual(checks, {"backend_flows":{"tracking":True},"probes":{"tracking":"pass"}})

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
        self.assertEqual(vote(checks,results), "failed")
        checks["probes"] = dict(tracking="pass", ai_turn="pass")
        self.assertEqual(vote(checks,results), "passed")
        self.assertEqual(vote(dict(checks,probes=dict(tracking="pass",ai_turn="provider_turns_unverified")),results), "failed")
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
        eng._apply_feedback("legacy","recheck",enable_project_ai=True)
        detail = eng.get_mission_detail("legacy")
        self.assertIs(detail["mission"]["config"]["project_ai"], True)
        self.assertEqual(detail["mission"]["config"]["project_ai_calls"], 6)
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
