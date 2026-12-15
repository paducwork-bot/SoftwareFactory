"""Boundary tests for Scout attribution, pinned updates and post-provision replay."""
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock

from test_mission_backend import Scout, SHA, OBS, backend, contract, ControlPlaneDB, _make_test_guard
from test_mission_docker import CASES
from control_plane.backend_adapter import adapter, migration


class BackendRegistryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir=backend.TEMP)
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        guard = _make_test_guard(self.root / "state")
        self.db = ControlPlaneDB(guard)
        self.db.initialize()
        self.addCleanup(self.db.close_all_connections)
        self.scout = backend.GitHubScoutEngine(self.db, guard, sf_root=self.root)

    def test_selector_filters_records_and_never_uses_install_hints(self):
        scout = Scout()
        scout.names = []
        candidate = dict(id="roles", url="https://github.com/org/roles", type="service",
                         verdict="effective", task_matched=True, apply_hint="NEVER_RUN_THIS")
        scout.select_relevant_resources = Mock(return_value={"selected_resources":[candidate,
            dict(candidate, url="https://github.com/org/tool", type="tool"),
            dict(candidate, url="https://github.com/org/slot", slot_key="rea"),
            dict(candidate, url="https://github.com/org/denied"),
            dict(candidate, url="https://github.com/org/unsafe", verdict="ineffective"),
            dict(candidate, url="https://github.com/org/weak", task_matched=False),
            dict(candidate, url="https://github.com/org/other/path")]})
        scout.blocked = {"org/denied"}
        scout.record_auto_selections = self.scout.record_auto_selections
        mission = {"workspace_path": str(self.root), "resolved_url":"https://private.example.org/?secret",
                   "project_slug":"demo", "config":{"repository_discovery":{"search_github":False}},
                   "summary":{}, "preflight":{"archetype":"saas_dashboard"}}
        result = backend.plan(mission, OBS, scout, lambda *_:[contract()], lambda:False, lambda *_:None)
        self.assertEqual(len(result["candidates"]), 1)
        self.assertEqual(result["selected"][0]["source"], "auto_select")
        self.assertNotIn("NEVER_RUN_THIS", json.dumps(result))
        self.assertEqual(result["estimate"]["unit"], "relative_effort")
        stats = self.scout.get_auto_selection_stats()
        self.assertEqual(stats["recent"][0]["surface"], "mission_backend")
        self.assertNotIn("secret", json.dumps(stats))

    def test_ranking_upstream_pin_and_anti_list(self):
        repo = "org/roles"
        with self.db.transaction() as conn:
            for idx in range(7):
                item = {"repo":repo, "sha":SHA, "license":"MIT","integrated":idx != 0,"fallback":idx == 0}
                summary = {"backend_reuse":{"selected":[item],"terms":["rbac"],"archetype":"saas_dashboard"}}
                conn.execute("INSERT INTO missions(id,title,status,created_at,updated_at,summary_json) VALUES(?,?,?,?,?,?)",
                             (str(idx),"roles","completed","now","now",json.dumps(summary)))
        new = "cd"*20
        self.scout.mission_repo_json = Mock(return_value=[{"sha":new}])
        self.assertEqual(self.scout.check_backend_upstreams()["review"],[repo])
        entry = self.scout.backend_registry()[0]
        self.assertEqual((entry["successes"],entry["fallbacks"],entry["weight"]),(6,1,3))
        self.assertEqual(entry["upstream"], "review")
        self.scout.select_relevant_resources = Mock(return_value={"selected_resources":[]})
        def discover(updates):
            opts = {**backend.DEFAULTS, "search_github":False, "evaluate_updates":updates}
            return backend.discover(self.scout, ["rbac"], "saas_dashboard", opts, lambda:None)[0]
        self.assertEqual(discover(False)[0]["sha"],SHA)
        self.assertEqual(discover(True)[0]["sha"],new)
        self.scout._load_registry_cached = lambda: {"resources":[{"url":"https://github.com/ORG/roles.git","verdict":"replaced"}]}
        self.assertEqual(discover(True),[])
        self.assertEqual(self.scout.check_backend_upstreams()["checked"], 0)

    def test_sensitive_samples_rejected_before_staging(self):
        for case in (dict(CASES[0], body={"accessToken":"synthetic"}), dict(CASES[0], path="/orders?api_key=x")):
            with self.assertRaises(ValueError):
                backend.backend_service.validate_contract({"cases":[case, CASES[1]], "obligation":"api:orders"},
                                                          {"api:orders"})

    def test_reversible_ddl_is_additive_and_typed(self):
        columns = ["orders.id"]
        self.assertFalse(migration({"orders.id":"bigint"}, columns))
        for key, typ in [("orders.bad;drop", "text"), ("new.col","text"), ("orders.a","int;drop table orders")]:
            with self.assertRaises(ValueError):
                migration({key:typ},columns)
        scripts = migration({"orders.note":"text","orders.tax":"numeric"},columns)
        self.assertIn('ADD COLUMN "note" text',scripts["up.sql"])
        self.assertIn('DROP COLUMN "tax"',scripts["down.sql"])
        for path in ("//host", "/api/../admin", "https://host"):
            with self.assertRaises(ValueError):
                adapter("SF_BACKEND_0123456789_URL",CASES,path)

    def test_failed_replay_blocks_and_tampering_cannot_execute(self):
        svc = {"entry":"server.js", "runtime":"node", "postgres":False,"redis":False,
               "files":{"server.js":b"// example","package.json":b"{}"}}
        row = {"repo":"org/orders","sha":SHA,"license":"MIT","docs":True,"tests":True,"pushed_at":"2026-11-01"}
        key = "api:orders"
        trial = {"passed":True,"adapter_verified":True,"columns":[],"cases":3,"elapsed_ms":300,
                 "routes":["GET /orders 200"]}
        backend._try_service(row,svc,{"cases":CASES,"obligation":key},{key},lambda *_:trial,[])
        item = backend._stage(self.root,row,svc,{})
        result = {"selected":[item]}
        self.assertEqual(backend.provision(self.root,result),[])
        root = self.root / "services" / item["folder"]
        src = self.root / "src"
        src.mkdir()
        runner = Mock(return_value={**trial,"passed":False})
        def verify(context="demo"):
            return backend.verify_integration(self.root,result,service_runner=runner,cache_context=context)
        self.assertTrue(verify())
        runner.assert_not_called()
        (src / "app.js").write_text("import {callBackend} from '../services/" + item["folder"] +
                                   "/.sf/adapter.mjs'; export const api = () => callBackend('GET','/orders')")
        self.assertTrue(verify())
        self.assertFalse(item["integrated"])
        runner.return_value = trial
        self.assertEqual(verify(),[])
        self.assertEqual(verify(),[])
        self.assertTrue(item["replay"]["cached"])
        self.assertEqual(runner.call_count,2)
        (src/"app.js").write_text((src/"app.js").read_text()+"\n// changed")
        self.assertEqual(verify(),[])
        self.assertFalse(item["replay"]["cached"])
        self.assertEqual(verify("changed-policy"),[])
        item["replay"]["checked_at"]=0
        self.assertEqual(verify("changed-policy"),[])
        self.assertEqual(verify(None),[])
        (root / ".sf/adapter.mjs").write_text("// tampered")
        self.assertTrue(verify())
        self.assertFalse(item["integrated"])
        self.assertEqual(runner.call_count,6)

    @unittest.skipUnless(os.getenv("SF_TEST_MISSION_DOCKER") == "1", "requires local Docker")
    def test_compose_all_three_services(self):
        from test_mission_docker import ORDERS
        svc = {"entry":"server.js","postgres":True,"redis":True,"schema":{"orders.note":"text"},
               "files":{p.name:p.read_bytes() for p in ORDERS.iterdir() if p.is_file()}}
        svc.update(fields={"quantity":"qty"}, browser=True)
        mapped = json.loads(json.dumps(CASES).replace('"qty"', '"quantity"'))
        result = backend.backend_docker.run_service(svc, mapped, lambda:False)
        self.assertTrue(result["browser_verified"])
        self.assertEqual(result["services"], ["db","redis","api"])
        self.assertTrue(result["rollback_verified"])

    @unittest.skipUnless(os.getenv("SF_TEST_MISSION_DOCKER") == "1", "requires local Docker")
    def test_runtime_matrix(self):
        from benchmark_mission_backend import benchmark, PROFILES
        for runtime in PROFILES:
            with self.subTest(runtime=runtime):
                result = benchmark(runtime)
                self.assertTrue(result["replay"]["passed"])

    def test_competition_uses_one_workload_and_holds_back_extra_cases(self):
        key = OBS[0]["obligation_key"]
        one, two = contract(), contract("org/second",cases=[{"args":[1],"expected":99},{"args":[0],"expected":11}])
        extra = [{"args":[2],"expected":3}]
        catalog = {s["repo"]:{"src/index.js":["inc"]} for s in (one,two)}
        suites = backend.competition.common_contracts([one,two],catalog,{key},{key:extra})
        self.assertEqual(suites[0]["suite"],suites[1]["suite"])
        self.assertEqual(suites[1]["cases"],one["cases"]+extra)
        self.assertEqual(len(one["cases"]),2)
        docker = dict(repo="org/one",obligation=key,kind="docker",cases=CASES)
        other = {**docker,"repo":"org/two","cases":[{**c,"path":"/items"} for c in CASES]}
        matched = backend.competition.common_contracts([docker,other],{s["repo"]:{"docker_service":{}}
                                                     for s in (docker,other)},{key},{})
        self.assertEqual(matched[1]["cases"][0]["path"],"/items")
        self.assertEqual(matched[1]["suite"],matched[0]["suite"])

    def test_competition_prevents_duplicate_owners_and_bloat(self):
        def option(repo, keys, effort, score):
            return {"repo":repo,"sha":SHA,"decision":"module","rank_score":score,"source_bytes":100,
                    "reuse_units":effort,"build_units":4*len(keys),"benchmarks":[{"obligation":k} for k in keys]}
        a,b,c = option("a","a",2,91),option("b","b",2,90),option("c","ab",3,91)
        chosen, comparison = backend.competition.choose([a,b,c],["a","b"],True)
        self.assertEqual(chosen,(c,))
        self.assertEqual(comparison["custom"]["effort"],8)
        self.assertEqual(comparison["multi_repo"]["effort"],5)
        self.assertFalse(backend.competition.choose([option("huge","a",30,99)],["a"],True)[0])
        a["service"]=b["service"]={"public_routes":["GET /api/shared"]}
        self.assertEqual(len(backend.competition.choose([a,b],["a","b"],True)[0]),1)

    def test_no_capability_skips_search(self):
        scout=Mock()
        plan=backend.plan({"config":{"backend_strategy":"reuse"}},[],scout,Mock(),lambda:False,Mock())
        self.assertEqual(plan["reason"],"no_obligations")
        scout.mission_registry.assert_not_called()

    def test_update_against_stable_and_staging_cleanup(self):
        from unittest.mock import patch
        scout = Scout()
        scout.local = [{"full_name":"org/roles","source":"mission","sha":SHA,"topics":["rbac"],
                        "history":{"successes":4,"weight":3,"fallbacks":0,"upstream":"review","head_sha":"dc"*20}}]
        m={"workspace_path":str(self.root),"resolved_url":"https://example.org","summary":{},
           "preflight":{"archetype":"saas_dashboard"},"config":{"repository_discovery":{"evaluate_updates":True}}}
        inspect = backend.inspect_candidate
        def inspect_revision(s, row, *args, **kwargs):
            if row["sha"]!=SHA:
                raise ValueError("license_not_allowed")
            return inspect(s,row,*args,**kwargs)
        with patch.object(backend,"inspect_candidate",side_effect=inspect_revision):
            result=backend.plan(m,OBS,scout,lambda *_:[contract()],lambda:False,lambda *_:None)
        self.assertEqual(result["selected"][0]["sha"],SHA)
        self.assertEqual(result["candidates"][1]["reason"],"license_not_allowed")
        stage=self.root/".mission-artifacts/backend-reuse"/result["selected"][0]["folder"]
        backend.discard_staging(self.root,result)
        self.assertTrue(stage.is_dir())
        self.assertFalse(backend.provision(self.root,result))
        (stage/"user.txt").write_text("keep")
        backend.discard_staging(self.root,result)
        self.assertTrue((stage/"user.txt").exists())
        (stage/"user.txt").unlink()
        backend.discard_staging(self.root,result)
        self.assertFalse(stage.exists())

    def test_acceptance_suite_and_score_in_six_domains(self):
        from benchmark_mission_backend import compare, SCENARIOS
        for domain in SCENARIOS:
            with self.subTest(domain=domain):
                self.assertTrue(compare(domain,"competition")["passed"])

    def test_invalid_rename_and_ambiguous_mapping(self):
        for mapping in ({"x":"id","y":"id"},{"a":"b","b":"a"},{"__proto__":"bad"},{"x":"password"}):
            with self.assertRaises(ValueError):
                adapter("SF_BACKEND_0123456789_URL",CASES,"",mapping)

    def test_same_source_and_suite_run_once_with_different_repos(self):
        from unittest.mock import patch
        scout = Scout()
        scout.names = ["org/roles", "org/second"]
        mission = {"config":{}, "workspace_path":str(self.root), "preflight":{"archetype":"saas_dashboard"},
                   "resolved_url":"https://fixture.example.org"}
        with patch.object(backend, "run_contract", wraps=backend.run_contract) as execute:
            result = backend.plan(mission, OBS, scout, lambda *_:[contract(r) for r in scout.names],
                                  lambda:False, lambda *_:None)
        self.assertEqual(execute.call_count,1)
        self.assertEqual((result["trials"],result["skipped"]),(1,1))
        self.assertEqual(len(result["selected"]),1)
        self.assertEqual(result["selected"][0]["fallback_repo"], "org/second")
        self.assertEqual(len(list((self.root/".mission-artifacts/backend-reuse").iterdir())),1)

    def test_registry_counts_mission_once_for_multiple_repos(self):
        items = [{"repo":r,"sha":SHA,"integrated":True} for r in ("a/modules","b/modules")]
        reuse = {"archetype":"learning_platform","integrated_count":2,"required_count":4,
                 "cache_hits":3,"trials":2,"selected":items}
        with self.db.transaction() as conn:
            conn.execute("INSERT INTO missions(id,title,status,created_at,updated_at,summary_json) VALUES(?,?,?,?,?,?)",
                         ("m","demo","completed","now","now",json.dumps({"backend_reuse":reuse})))
        self.assertEqual(len(self.scout.backend_registry()),2)
        stats = self.scout.backend_metrics()
        self.assertEqual((stats["missions"],stats["integrated"],stats["coverage_pct"],stats["cache_hits"]),(1,1,50,3))
        self.assertIsNone(stats["mean_contract_tokens"])
