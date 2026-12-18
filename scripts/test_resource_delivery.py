"""Offline tests of resource delivery, safety gates, and evidence across retries."""
import json
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import test_resource_intelligence_v2 as fixtures
import server
from control_plane import resource_feedback as rf
from control_plane.context_compiler import ContextCompiler
from control_plane.contracts import utc_now_iso
from control_plane.resource_intelligence import ResourceIntelligence


class Delivery(unittest.TestCase):
    tearDown = fixtures.TestResourceIntelligenceV2.tearDown

    def setUp(self):
        fixtures.TestResourceIntelligenceV2.setUp(self)
        self.scout.ensure_default_slots()
        self.cp = SimpleNamespace(scout=self.scout, ensure_initialized=lambda: None)
        self.ri = ResourceIntelligence(self.scout)
        self.enterContext(patch.object(server, "SF_ROOT", self.tmp_root))
        self.enterContext(patch.object(server, "REGISTRY_PATH", self.scout.registry_path))

    def observe(self, task, run, rid, surface="director", verification=False):
        rf.observe(self.db, task, "factory", surface, [rid], run_id=run, verification=verification,
                   events=[dict(name="command_execution", resource_id=rid, state="done")])

    def screen(self, repo, decision="screened"):
        with self.db.transaction() as conn:
            conn.execute("INSERT OR REPLACE INTO resource_reviews(repo,checked_at,decision,sha) VALUES(?,?,?,?)",
                         (repo, utc_now_iso(), decision, "a"*40))

    def test_context_after_both_director_slices(self):
        compiler = ContextCompiler(resource_brief_provider=self.scout.build_agent_tooling_brief)
        test = self.tmp_root / "scripts/test_kaizen_manifest_comparability.py"
        test.parent.mkdir(exist_ok=True)
        test.touch()
        for profile, budget, cap, prefix in [("fix",5500,9000,6000), ("review",5500,14000,10500),
                                             ("review",4000,7000,5250)]:
            ctx = compiler.compile_context(project_dir=self.tmp_root, project_slug="factory", token_budget=budget,
                pinned_files=["dashboard/control_plane/kaizen_pareto.py"], execution_profile=profile,
                resource_surface="director", custom_instructions="ế"*20000,
                resource_query="[codex_local/abc critique] python3 -m unittest Suggested by independent critic codex_local/abc")
            prompt = ctx["prompt_context"]
            ids = rf.from_refs(ctx, ("x"*prefix + prompt)[:cap])
            self.assertEqual(ids, ["softwarefactory/stdlib-test-runners", "softwarefactory/test-kaizen-manifest-comparability"])
            self.assertLessEqual(ctx["context_tokens_est"], budget)
        self.assertEqual(self.ri.summary()["demand"][0]["gaps"], 0)

    def test_bilingual_and_resume(self):
        self.assertFalse(self.scout.build_agent_tooling_brief("factory", query="Fix SQL projection for dashboard/control_plane/db.py"))
        for q in ("node --test", "kiểm thử đơn vị", "unit tests", "python3 -B -m unittest"):
            self.assertIn("softwarefactory/stdlib-test-runners", self.scout.build_agent_tooling_brief("factory", query=q))
        self.assertEqual(rf.command_id("python3 -B -m unittest"), rf.command_id("node --test"))
        self.assertEqual(rf.canonical("Microsoft/Playwright"), "playwright")
        block, ids = self.scout.build_turn_resource_delta(project_slug="factory", query="Playwright",
            already_injected_ids={"microsoft/playwright"})
        self.assertEqual((block,ids), ("",[]))

    def test_live_fallback_and_demand(self):
        with self.db.transaction() as conn:
            conn.execute("UPDATE capability_slot_entries SET role='fallback' WHERE slot_key='agent-skills-orchestration'")
            conn.execute("""INSERT INTO capability_slot_entries(id,slot_key,resource_id,display_name,repo_url,role,
                promoted_at,updated_at,evidence_json) VALUES('bad','agent-skills-orchestration','acme/bad','bad',
                'https://github.com/acme/bad','primary',?,?,'{"score_version":2}')""", (utc_now_iso(),utc_now_iso()))
        def get():
            return self.scout.build_agent_tooling_brief("factory",query="context compression",record_attribution=True)
        self.assertIn("softwarefactory/context-compiler-v3", get())
        with self.db.transaction() as conn:
            conn.execute("UPDATE capability_slot_entries SET install_path='' WHERE role='fallback'")
        self.assertNotIn("acme/bad", get())
        self.assertEqual(self.ri.summary()["demand"], [{"slot_key":"agent-skills-orchestration","requests":2,"gaps":1}])

    def test_gap_drives_search_and_review_without_sending_task(self):
        slot = "agent-skills-orchestration"
        with self.db.transaction() as conn:
            conn.execute("UPDATE capability_slot_entries SET install_path='' WHERE slot_key=?", (slot,))
            conn.execute("INSERT INTO resource_demand VALUES(date('now'),'unclassified',20,20)")
            conn.execute("INSERT INTO resource_demand VALUES(date('now','-7 days'),'browser-automation',30,30)")
        self.scout.build_agent_tooling_brief("factory", query="context compression private_token_01",
                                             record_attribution=True)
        first = dict(full_name="acme/less-popular", description="agent skills and context compression",
                     language="Python", license="MIT", stargazers_count=1500)
        second = dict(first, full_name="acme/popular", description="playwright browser automation", stargazers_count=10000)
        self.scout.upsert_candidate(second, hint_slot="browser-automation", hint_track="direct_code")
        with patch.object(self.scout,"fetch_profile_candidates",return_value=([first, first, dict(second,private=True)], "")) as fetch:
            report = self.ri.discover()
        self.assertEqual(report, {"profiles":[slot],"seen":1,"errors":0})
        fetch.assert_called_once()
        self.assertEqual(fetch.call_args.args[0]["slot_key"],slot)
        self.assertNotIn("private_token_01",str(fetch.call_args))
        for repo in (first, second):
            self.screen(repo["full_name"])
        self.assertEqual(self.ri.pending_reviews(2), [first["full_name"],second["full_name"]])

    def test_apply_blocked_and_study_only(self):
        data = server.load_registry_data()
        data["resources"][0].update(install_method="INSTALL_MARKER",
            deep_summary={"how_to_apply":{"steps":["INSTALL_MARKER"]}})
        self.scout.registry_path.write_text(json.dumps(data))
        self.screen("microsoft/playwright", "license_review")
        body = {"repo_url":"MICROSOFT/playwright.git","action":"save_playbook"}
        for mode in ("adopt_pattern", "integrate_tool", "prototype_feature"):
            self.assertFalse(server.api_resource_apply(self.cp, dict(body,apply_mode=mode))["ok"])
        self.assertFalse(server.api_resource_apply(self.cp, dict(body,resource_id="eshaangulati123-perfectclone"))["ok"])
        self.assertFalse(server.api_resource_apply(self.cp, {"repo_url":"unknown/repo"})["ok"])
        self.assertNotIn("playwright", [r["id"] for r in server.api_top_resources(cp=self.cp)])
        self.assertFalse(server.api_resource_compare({"ids":["playwright"]},self.cp)["resources"][0]["install_method"])
        self.assertFalse((self.tmp_root / "knowledge-base/patterns/apply-playbooks").exists())
        self.screen("microsoft/playwright")
        applied = server.api_resource_apply(self.cp,body)
        self.assertTrue(applied["ok"], applied)
        self.assertNotIn("INSTALL_MARKER", (self.tmp_root/applied["playbook_path"]).read_text())
        self.assertTrue(server.api_resource_apply(self.cp,dict(body,apply_mode="integrate_tool"))["ok"])

    def test_trial_draft_evidence_and_license(self):
        a,b = "playwright","eshaangulati123-perfectclone"
        items = [dict(id=a,duration_ms=4),dict(id=b,duration_ms=13)]
        def trial(**kw):
            body = dict(task="same scenario",contenders=items,winner_id=a,notes="same inputs")
            return server.api_resource_trial({**body,**kw},self.cp)
        self.assertTrue(trial(winner_id="",notes="",contenders=[{"id":a},{"id":b}])["ok"])
        self.assertEqual(server.load_registry_data()["resources"][1]["verdict"],"effective")
        self.screen("microsoft/playwright")
        self.screen("eshaangulati123/perfectclone","license_review")
        self.assertFalse(trial()["ok"])
        self.screen("eshaangulati123/perfectclone")
        before = self.scout.registry_path.read_bytes()
        for kw in (dict(contenders=[]),dict(contenders=[items[0]]*2),dict(winner_id="other"),dict(notes=""),
                   dict(contenders=[items[0],dict(id=b,duration_ms="nan")]),
                   dict(contenders=[items[0],dict(id=b,duration_ms=0)]),
                   dict(contenders=[items[0],dict(id=b,duration_ms=10,sha="b"*40)])):
            self.assertFalse(trial(**kw)["ok"])
        self.assertEqual(before,self.scout.registry_path.read_bytes())
        result = trial()
        self.assertTrue(result["ok"],result)
        self.assertEqual(result["trial"]["contenders"][0]["sha"],"a"*40)
        self.assertEqual(server.load_registry_data()["resources"][1]["verdict"], "replaced")
        self.assertIn("perfectclone` → dùng `playwright",self.scout.ai_index_md_path.read_text())

    def test_rate_and_full_rescan(self):
        body = dict(id="playwright",verdict="essential")
        self.assertFalse(server.api_resource_rate(body,self.cp)["ok"])
        body["experience"] = dict(bugs_hit=0,evidence_notes="deploy green")
        self.assertFalse(server.api_resource_rate(body,self.cp)["ok"])
        self.screen("microsoft/playwright")
        self.assertFalse(server.api_resource_rate(dict(body,verdict="invented"),self.cp)["ok"])
        self.assertTrue(server.api_resource_rate(body,self.cp)["ok"])
        data = server.load_registry_data()
        data["resources"][1]["verdict_source"] = "auto"
        self.scout.registry_path.write_text(json.dumps(data))
        scan = fixtures._load_script_module("scan_delivery",fixtures.SF_ROOT/"scripts/scan-resources.py")
        scan.REGISTRY = self.scout.registry_path
        scan.update_registry({}, [{"name":"example","status":"active"}])
        first, second = server.load_registry_data()["resources"]
        self.assertEqual(first["verdict_source"],"manual")
        self.assertEqual((second["verdict"],second["prior_verdict"]),("not_tested","effective"))

    def cycle(self, name):
        now = utc_now_iso()
        with self.db.transaction() as c:
            c.execute("""INSERT INTO kaizen_cycles(id,project_slug,axis,playbook_key,status,outcome_class,
                post_merge_h1_json,started_at,finished_at,created_at,merge_policy)
                VALUES (?,'factory','energy','energy-architecture-hardener','merged','MERGED',
                '{"ok":true}',?,?,?,'auto_merge_main')""",(name,now,now,now))

    def test_director_reconciliation_and_verified_affinity(self):
        for i in range(3):
            tid = f"case{i}"
            self.cycle(tid)
            self.observe(tid, f"r{i}","microsoft/playwright")
            self.observe(tid, tid, "softwarefactory/stdlib-test-runners",verification=True)
        for _ in range(2):
            rf.reconcile(self.db)
            self.assertEqual(self.ri.summary()["automated"],3)
            self.assertEqual(set(rf.weights(self.db,"factory","director")),{"playwright"})
            self.assertEqual(set(rf.proven_fit(self.db,"factory","director")),{"playwright"})
        with self.db.connection() as c:
            self.assertEqual(c.execute("SELECT usage_count FROM capability_slot_entries WHERE resource_id='microsoft/playwright'").fetchone()[0],3)
        rf.evaluate(self.db,"case0","r0","playwright","failed","reproducible timeout")
        self.assertFalse(rf.proven_fit(self.db,"factory","director"))

    def test_failed_agent_turn_is_not_rewarded_by_a_later_merge(self):
        self.cycle("retry")
        rf.observe(self.db,"retry","factory","director",["playwright"],run_id="failed-turn",turn_ok=False,
                   events=[dict(name="run_command",resource_id="playwright",state="done")])
        rf.reconcile(self.db)
        self.assertFalse(rf.weights(self.db,"factory","director"))
        self.assertEqual(self.ri.summary()["automated"],0)

    def test_new_revision_invalidates_previous_rating(self):
        self.screen("microsoft/playwright")
        rating = dict(id="playwright",verdict="effective",experience=dict(bugs_hit=0,evidence_notes="passed"))
        self.assertTrue(server.api_resource_rate(rating,self.cp)["ok"])
        with self.db.transaction() as c:
            c.execute("UPDATE resource_reviews SET sha=?", ("b"*40,))
        self.assertEqual(self.scout.adoption_blocks()["microsoft/playwright"],"review_changed")
        self.assertTrue(server.api_resource_rate(rating,self.cp)["ok"])
        self.assertNotIn("microsoft/playwright",self.scout.adoption_blocks())

    def test_mission_manual_and_approved_turn(self):
        now = utc_now_iso()
        with self.db.transaction() as c:
            c.execute("""INSERT INTO missions(id,title,project_slug,status,clean_room_verified,obligations_total,
                obligations_verified,completed_at,created_at,updated_at)
                VALUES ('m','Demo','factory','completed',1,2,2,?,?,?)""",(now,now,now))
            c.execute("""INSERT INTO mission_iterations(id,mission_id,iteration_number,phase,status,
                consensus_passed,resource_run_id,started_at) VALUES('it','m',1,'build_loop','approved',1,'good',?)""",(now,))
        self.observe("m","bad","playwright","mission")
        self.observe("m","good","vitest","mission")
        rf.reconcile(self.db)
        self.assertEqual(self.ri.summary()["automated"],1)
        with self.db.transaction() as c:
            self.assertEqual(c.execute("SELECT outcome FROM resource_outcome_records WHERE run_id='bad'").fetchone()[0],"unknown")
            c.execute("""INSERT INTO mission_resource_requests(id,mission_id,kind,title,status,created_at)
                VALUES('q','m','external_asset','Asset','fulfilled',?)""",(now,))
        rf.reconcile(self.db)
        self.assertEqual(self.ri.summary()["automated"],0)

    def test_retry_and_chat_do_not_share_success(self):
        self.db.sync_projects_from_manifest(self.tmp_root)
        self.db.upsert_adapter_capability("fixture")
        common = dict(project_id="proj_factory",feature_id=None,execution_profile="fix")
        wi = self.db.create_work_item(**common,title="case")["id"]
        def attempt(ok,cmd):
            rid = self.db.create_run(**common,work_item_id=wi,adapter_id="fixture",repo_root=str(self.tmp_root),
                execution_cwd=str(self.tmp_root),log_dir=str(self.tmp_root))["id"]
            with self.db.transaction() as c:
                c.execute("UPDATE runs SET finished_at=?,execution_status=? WHERE id=?",
                          (utc_now_iso(),"succeeded" if ok else "failed",rid))
                c.execute("UPDATE work_items SET active_run_id=NULL WHERE id=?",(wi,))
            self.db.record_verification_result(run_id=rid,h1_deterministic=ok,h2_security=True,h3_source_integrity=True,
                score=100 if ok else 0,pillars={},violations=[],summary="",findings=[],
                verification_status="passed" if ok else "failed",test_command=cmd,test_exit_code=0 if ok else 1)
            return rid
        self.observe(wi,attempt(False,"npx vitest run"),"vitest","fix")
        second = attempt(True,"other")
        self.observe(second,second,"playwright","chat")
        rf.reconcile(self.db)
        rows = {r["surface"]:r for r in self.ri.summary()["surfaces"]}
        self.assertEqual((rows["fix"]["matched_verified"],rows["fix"]["used"],rows["fix"]["automated"]),(0,0,0))
        self.assertEqual((rows["chat"]["verified"],rows["chat"]["matched_verified"]),(1,1))

    def test_reads_and_structured_events(self):
        path = self.tmp_root/"stdout.log"
        ev = {"type":"item.completed","item":{"type":"command_execution","command":"npx vitest run","exit_code":0}}
        path.write_text("npx playwright\n"+json.dumps(ev)+"\n")
        self.assertEqual([e["resource_id"] for e in rf.completed_commands(path,"codex_local")],["vitest"])
        rf.observe(self.db,"t","factory","director",["softwarefactory/test-resource-delivery"],run_id="r",
                   events=[dict(name="view_file",state="done",detail="scripts/test_resource_delivery.py")])
        self.assertEqual(self.ri.summary()["surfaces"][0]["used"],0)
        with self.db.connection() as c:
            self.assertEqual(rf.effectiveness(c)[0]["patterns"],1)

    def test_cycle_history(self):
        with patch.object(self.ri,"discover",return_value={}), patch.object(self.ri,"screen_batch",return_value={}), \
             patch.object(self.ri,"deep_batch",return_value={}):
            self.ri.tick(lambda:(True,),threading.Event())
        self.assertEqual({r["kind"] for r in self.ri.summary()["history"]},{"weekly","feedback","ai","demand","screen"})


if __name__ == "__main__":
    unittest.main()

