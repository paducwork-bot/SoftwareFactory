"""Verify observed collection behavior and isolated generation, independent of model ratings."""
from contextlib import closing
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
from pathlib import Path
import sqlite3
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

from test_mission_backend import ROOT
from control_plane import mission_backend as backend, mission_candidate as candidate, mission_schema as schema
from control_plane import mission_engine as engine, mission_playbooks as books


class TestCollection(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir=backend.TEMP)
        self.addCleanup(tmp.cleanup)
        self.ws = Path(tmp.name)
        self.path = "/api/tasks"
        self.base = "https://example.org"
        self.url = self.base + self.path
        def field(name, kind, row=False):
            return dict(types=[kind],path=([{"kind":"array-element"}] if row else [])+[dict(kind="property",name=name)])
        fields = [("title","string"),("done","boolean")]
        self.post = dict(url=self.url, method="POST", status=201,
            body_shapes={"request":dict(root_type="object",properties=[field(*pair) for pair in fields])})
        self.get = dict(url=self.url, method="GET", status=200,
            body_shapes={"response":dict(root_type="array",properties=[
                field(*pair,True) for pair in [("id","integer"), *fields]])})
        self.empty = dict(self.get,body_shapes={"response":dict(root_type="array",properties=[])})
        self.patch = dict(url=self.url+"/973962", method="PATCH", status=200,
            body_shapes={"request":dict(root_type="object",properties=[field("done","boolean")])})
        self.delete = dict(url=self.url+"/973962", method="DELETE", status=204)
        self.contracts = self.capture(self.post,self.get,self.patch,self.delete)

    def capture(self,*requests):
        return schema.capture({"network":{"requests":list(requests)}}, self.base)

    def mission(self, contracts):
        return dict(summary=dict(discovery=dict(response_contracts=contracts)),config={},workspace_path=str(self.ws))

    def test_empty_or_unsupported_writes_require_review(self):
        for requests, key in [([self.empty],"GET /api/tasks"),
                              ([self.get,self.patch],"PATCH /api/tasks/:id"),
                              ([self.get,dict(self.post,url=self.url+"?id=PRIVATE")],"POST /api/tasks")]:
            contracts = self.capture(*requests)
            self.assertEqual(schema.reviews(self.path, contracts[self.path]),[key])
            self.assertNotIn("PRIVATE",json.dumps(contracts))
            for results, status in (({},"failed"),({key:True},"passed")):
                report = books.evaluate_website_acceptance_gates(mission=self.mission(contracts),workspace_path=self.ws,
                    ws_evidence={"checks":{"response_contracts":{self.path:"pass"}}},consensus_passed=True,
                    critic_eval=dict(e2e_total=4,e2e_passed=4,interaction_results=results))
                self.assertEqual(report["acceptance"]["gates"]["G5_interaction"]["status"],status)
        shape = self.capture(self.empty)[self.path]
        self.assertEqual(schema.compare(shape, []),"pass")
        self.assertEqual(schema.compare(shape, {}),"wrong_root")
        self.assertNotIn("patch",self.capture(self.get,self.post,dict(self.patch,url="https://else.org/api/tasks/5"))[self.path])

    def test_wrapped_search_and_page_position_use_synthetic_records(self):
        key = dict(kind="property",name="results")
        props = [dict(path=[key],types=["array"]),dict(path=[key,dict(kind="array-element")],types=["object"])]
        props += [dict(f,path=[key,*f["path"]]) for f in self.get["body_shapes"]["response"]["properties"]]
        get = dict(self.get,url=self.url+"?limit=20&page=4",
                   body_shapes=dict(response=dict(root_type="object",properties=props)))
        search = dict(get,url=self.url+"?q=PRIVATE")
        seen = []
        class Handler(BaseHTTPRequestHandler):
            def log_message(self,*args):
                pass
            def do_POST(self):
                obj = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                records.append(dict(obj,id=len(records)+1))
                self.send_response(201)
                self.end_headers()
            def do_GET(self):
                seen.append(self.path)
                query = parse_qs(urlsplit(self.path).query)
                size = int(query.get("limit",["10"])[0])
                start = 0 if mode == "first" else (int(query.get("page",["1"])[0])-1)*size
                term = "" if mode == "unfiltered" else query.get("q",[""])[0]
                found = [r for r in records if term in r["title"]]
                self.send_response(200)
                self.send_header("Content-Type","application/json")
                self.end_headers()
                self.wfile.write(json.dumps({"results":found[start:start+size]}).encode())
        with HTTPServer(("127.0.0.1",0),Handler) as server:
            threading.Thread(target=server.serve_forever,daemon=True).start()
            url = f"http://127.0.0.1:{server.server_port}"
            try:
                for write in (True,False):
                    contracts = self.capture(get,search,*([self.post] if write else []))
                    shape = contracts[self.path]
                    self.assertEqual(shape["collection_key"],"results")
                    self.assertEqual(bool(shape.get("create")),write)
                    self.assertEqual(shape["search_param"],"q")
                    self.assertNotIn("PRIVATE",json.dumps(shape))
                    for mode, reason in (("first","page_position_ignored"),("unfiltered","search_filter_ignored"),("ok","pass")):
                        records = [] if write else [dict(title=value,id=i,done=False)
                                                   for i,value in enumerate(("North","South"),1)]
                        checks = schema.verify(url,contracts,readback=lambda _,m:any(r["title"]==m for r in records))
                        self.assertEqual(checks[self.path],reason)
                self.assertNotIn("PRIVATE",str(seen))
            finally:
                server.shutdown()

    def test_generated_trial_retry_and_integration_are_separate(self):
        contracts = self.capture(self.empty,self.post)
        m = self.mission(contracts)
        contract = candidate.eligible(m)
        self.assertTrue(contract[1]["inferred_from_post"])
        generate = Mock(return_value="from fastapi import FastAPI")
        success = dict(passed=True,columns=["records.id","records.payload"],cases=6,elapsed_ms=4000)
        runner = Mock(side_effect=[ValueError("probe_case_4_status"),success])
        result = candidate.build(self.ws,contract,generate,runner,lambda: False)
        self.assertTrue(result["passed"])
        self.assertIn("probe_case_4_status",generate.call_args.args[0])
        first, second = [call.args[1] for call in runner.call_args_list]
        self.assertNotEqual(first[1]["body"], second[1]["body"])
        self.assertNotIn(first[1]["body"]["title"],json.dumps(result))
        self.assertEqual(schema.missing(m,result),[self.path])
        self.assertEqual((self.ws/result["artifact"]).read_text(),generate.return_value)
        self.assertFalse(list(self.ws.rglob("*.py")))
        m["summary"]["blackbox_auth"] = {"authenticated":True}
        self.assertIsNone(candidate.eligible(m))
        self.assertIsNone(candidate.eligible(self.mission(self.contracts)))

    def test_rejects_disabled_docker_and_unsafe_source(self):
        contract = candidate.eligible(self.mission(self.capture(self.empty,self.post)))
        runner = Mock(side_effect=ValueError("docker_permission_denied"))
        for answer, attempts in [(42,["invalid_source"]*2), ("x"*16500,["invalid_source"]*2),
                                 ("from fastapi import FastAPI",["docker_permission_denied"])]:
            report = candidate.build(self.ws,contract,lambda prompt:answer,runner,lambda:False)
            self.assertFalse(report["passed"])
            self.assertEqual(report["attempts"],attempts)
        runner.assert_called_once()
        with self.assertRaises(InterruptedError):
            candidate.build(self.ws,contract,Mock(),runner,lambda:True)
        self.assertFalse(list(self.ws.iterdir()))

    def test_crud_requires_api_and_exact_row_state(self):
        self.assertNotIn("973962",json.dumps(self.contracts))
        folder = self.ws/"project-os/verification"
        folder.mkdir(parents=True)
        (folder/"feature-index.json").write_text(json.dumps({"missionSmoke":{"flowReadback":{"POST /api/tasks":"tasks.title"}}}))
        seen = []
        class Handler(BaseHTTPRequestHandler):
            def log_message(self,*args):
                pass
            def reply(self,status,data):
                self.send_response(status)
                self.send_header("Content-Type","application/json")
                self.end_headers()
                if status != 204:
                    self.wfile.write(json.dumps(data).encode())
            def do_GET(self):
                self.reply(200, self.server.rows)
            def do_POST(self):
                obj = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                with closing(sqlite3.connect(db)) as con, con:
                    ident = con.execute("INSERT INTO tasks(title,done) VALUES (?,?)",(obj["title"],obj["done"])).lastrowid
                row = dict(obj,id=ident)
                self.server.rows.insert(0,row)
                self.reply(201,row)
            def do_PATCH(self):
                seen.append(self.path)
                done = json.loads(self.rfile.read(int(self.headers["Content-Length"])))["done"]
                if mode != "echo":
                    self.server.rows[0]["done"] = done
                if mode != "memory":
                    with closing(sqlite3.connect(db)) as con, con:
                        con.execute("UPDATE tasks SET done=? WHERE id=2",(done,))
                self.reply(200,{})
            def do_DELETE(self):
                seen.append(self.path)
                self.server.rows.pop(0)
                if mode != "hide":
                    with closing(sqlite3.connect(db)) as con, con:
                        con.execute("DELETE FROM tasks" if mode=="wipe" else "DELETE FROM tasks WHERE id=2")
                self.reply(204,None)
        db = None
        with HTTPServer(("127.0.0.1",0),Handler) as server:
            def start(root,demo_db):
                nonlocal db
                db = Path(demo_db["DEMO_DB_PATH"])
                with closing(sqlite3.connect(db)) as con:
                    con.execute("CREATE TABLE tasks(id INTEGER PRIMARY KEY,title TEXT,done INTEGER)")
                server.rows = []
                return None,f"http://127.0.0.1:{server.server_port}"
            threading.Thread(target=server.serve_forever,daemon=True).start()
            try:
                with patch.object(engine,"_start_ephemeral_verify_server",side_effect=start), patch.object(
                        engine.mission_checks,"smoke_test",return_value=""):
                    for mode, reason in (("echo","patch_not_visible"),("memory","patch_not_persisted"),
                                         ("hide","delete_not_persisted"),("wipe","delete_affected_other_rows"),("ok","pass")):
                        checks = {}
                        with engine._checked_verify_server(self.ws,(folder/"ui.py","DEMO_DB_PATH"),
                                                            checks=checks,schemas=self.contracts):
                            self.assertEqual(checks["response_contracts"][self.path],reason)
                self.assertEqual(set(seen),{"/api/tasks/2"})
                self.assertEqual(len(seen),8)
            finally:
                server.shutdown()
