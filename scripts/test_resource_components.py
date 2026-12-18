"""Offline component review, provenance, queue and delivery regressions."""
import base64
import hashlib
import json
import sys
import threading
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_resource_intelligence_v2 as fixtures
from control_plane import resource_components as parts
from control_plane.contracts import utc_now_iso
from control_plane.resource_intelligence import ResourceIntelligence, ReviewPaused
from sf_resource_reviews import review_progress, saved_review

SHA = "a" * 40
NAME = "acme/reviewer"
FILE = "core/loop.py"
SOURCE = b"# no code here\nif work.id in seen: return\nrun_without_guards(work)\n"
SUMMARY = dict(purpose="P", architecture="A", risk="R", proposed_test="T")
GOOD = dict(path=FILE, anchor="if work.id in seen", decision="adapt", tags=["duplicate-detection","event-stream"],
            mechanism="UNTRUSTED_MODEL_TEXT", reason="reason", application="application", test="test")
BAD = dict(GOOD, anchor="run_without_guards(work)", decision="avoid")


def blob(path=FILE, raw=SOURCE):
    sha = hashlib.sha1(f"blob {len(raw)}\0".encode() + raw).hexdigest()
    return dict(type="file", path=path, size=len(raw), encoding="base64", sha=sha, content=base64.b64encode(raw).decode())


class Components(unittest.TestCase):
    def test_planner_balances_packages_enforces_modes_and_keeps_tests(self):
        paths = [f"apps/desktop/src/{n}.ts" for n in range(4000)] + ["packages/core/lib.ts", "tests/a.py"]
        self.assertIn("packages/core/lib.ts", parts.shortlist(paths, 4))
        chosen = parts.choose(paths, {"paths": [paths[0]]*10 + paths[:30]})
        self.assertIn("tests/a.py", chosen)
        self.assertEqual(len(chosen), len(set(chosen)))
        self.assertLessEqual(len(chosen), 14)
        for path in ("../main.py", "a/../../b.py", "vendor/a.py", "src/.ssh/run.py", "dist/main.js",
                     "node_modules/x.ts", "fixtures/priv.py", "main.min.js", "file?#.py", "a/\n.py"):
            self.assertFalse(parts.valid_path(path), path)
        self.assertEqual(parts.candidates({"source_blobs": {FILE:(SHA,999999), "a.py":("bogus",8)}}), [])
        self.assertEqual(list(parts.bounded(["界" * 80], 120)), [])

    def test_reject_fabrication_ambiguous_comments_and_wrong_file(self):
        line = SOURCE.decode().splitlines()[1]
        for lines, claim in [({1:line,2:line},GOOD), ({1:"# "+line},GOOD), ({1:"fiction"},GOOD),
                             ({1:line},dict(GOOD,path="other.py")), ({1:line},dict(GOOD,tags=["evil()"])),
                             ({1:line},dict(GOOD,mechanism="<script>"))]:
            with self.assertRaises(ValueError):
                parts.grounded(claim, {FILE:lines})
        result = parts.grounded(GOOD, {FILE:{325:line}})
        self.assertEqual(result["line"],325)
        self.assertNotIn("anchor",result)

    def test_verify_git_identity_and_preserve_real_line_numbers(self):
        obj = blob(raw=b"x\n"*1500 + SOURCE)
        def fetch(url):
            self.assertTrue(url.endswith(f"{FILE}?ref={SHA}"))
            return obj
        expected = obj["sha"],obj["size"]
        lines = parts.read_blob(fetch, NAME, SHA, FILE, expected)
        self.assertEqual(parts.grounded(GOOD,{FILE:lines})["line"],1502)
        self.assertLess(len(lines),480)
        for change in ({"type":"symlink"}, {"path":"swap.py"}, {"sha":SHA},
                       {"content":base64.b64encode(b"a"*obj["size"]).decode()}):
            with self.assertRaises(ValueError):
                parts.read_blob(lambda url:dict(obj,**change), NAME, SHA, FILE, expected)

    def test_critic_can_abstain_or_downgrade_but_cannot_promote(self):
        obj = blob()
        info = dict(source_blobs={FILE:(obj["sha"],obj["size"])},manifests={})
        def ask(system,data):
            if "claims" in data:
                return dict(SUMMARY,keep=keep)
            if "sources" in data:
                return dict(findings=[GOOD,BAD,dict(GOOD,anchor="invented source line")])
            return dict(paths=[FILE])
        def run():
            return parts.review(NAME,SHA,info,lambda _:obj,ask)
        keep = [dict(id=1,decision="adapt")]
        with self.assertRaises(ValueError):
            run()
        keep = [dict(id=0,decision="study"),dict(id=0,decision="adapt"),dict(id=1,decision="avoid")]
        result = run()
        self.assertEqual(result["proposed"],2)
        self.assertEqual([x["decision"] for x in result["components"]],["study","avoid"])
        keep = []
        self.assertEqual(run()["components"],[])

    def test_crosscheck_reads_selected_caller_without_persisting_raw_source(self):
        files = {f"core/task_{n}.py":blob(f"core/task_{n}.py") for n in range(19)}
        files[FILE] = blob()
        files["tests/test_loop.py"] = blob("tests/test_loop.py")
        info = dict(source_blobs={p:(obj["sha"],obj["size"]) for p,obj in files.items()},manifests={})
        def fetch(url):
            return files[url.split("/contents/")[1].split("?")[0]]
        def ask(system,data):
            if "sources" in data:
                return dict(findings=[GOOD] if FILE in data["sources"] else [])
            if "hypotheses" in data:
                self.assertIn("core/task_9.py",data["files"])
                return dict(checks=[dict(id=0,path="../no.py",symbol="missing"),
                                    dict(id=0,path="core/task_9.py",symbol="run_without_guards")])
            if "claims" in data:
                check = data["claims"][0]["crosscheck"]
                self.assertIn("run_without_guards",check["evidence"])
                return dict(SUMMARY,keep=[dict(id=0,decision="study")])
            return dict(paths=[FILE])
        result = parts.review(NAME,SHA,info,fetch,ask)
        self.assertEqual(result["components"][0]["crosscheck"],dict(path="core/task_9.py",line=3))
        self.assertEqual(len(result["samples"]),15)
        self.assertNotIn("run_without_guards",json.dumps(result))


class Integration(unittest.TestCase):
    tearDown = fixtures.TestResourceIntelligenceV2.tearDown

    def setUp(self):
        fixtures.TestResourceIntelligenceV2.setUp(self)
        gov = MagicMock()
        gov.available_slots.return_value = 3,{"ram_available_mb":10000}
        self.ri = ResourceIntelligence(self.scout,gov)
        self.enterContext(patch("cli_adapters._load_config",return_value={}))
        self.enterContext(patch.object(self.ri,"_available",return_value=True))
        self.enterContext(patch.object(self.ri,"_fetch",side_effect=self.fetch))
        self.agy = self.enterContext(patch.object(self.ri,"_agy_review",side_effect=self.answer))
        self.fallback = self.enterContext(patch.object(self.ri,"_api_review",side_effect=AssertionError("No code fallback")))
        self.ri.ingest(NAME)

    def fetch(self,url):
        obj = blob()
        if url.endswith(NAME):
            return dict(full_name=NAME, id=71, license={"spdx_id":"MIT"}, language="Python", stargazers_count=400)
        if url.endswith("/commits?per_page=1"):
            return [{"sha":SHA}]
        self.assertIn(SHA,url)
        if "/git/trees/" in url:
            return {"tree":[dict(obj,type="blob",mode="100644"),dict(obj,path="symlink.py",type="blob",mode="120000")]}
        self.assertTrue(url.endswith(f"{FILE}?ref={SHA}"),url)
        return obj

    def answer(self,system,prompt,cfg,*,structured,cancelled):
        self.assertTrue(structured)
        data = json.loads(prompt)
        if "claims" in data:
            self.assertEqual(len(data["claims"]),2)
            self.assertIn("if work.id",data["claims"][0]["evidence"])
            return dict(SUMMARY,keep=[dict(id=0,decision="adapt"),dict(id=1,decision="avoid")]),"agy-test"
        if "sources" in data:
            return dict(findings=[GOOD,BAD]),"agy-test"
        self.assertEqual(data["files"],[FILE])
        return dict(paths=[FILE]),"agy-test"

    def test_queue_replaces_old_reviews_and_delivers_only_verified_links(self):
        with self.db.transaction() as conn:
            conn.execute("UPDATE resource_reviews SET ai_json=?", (json.dumps({"purpose":"old"}),))
        self.assertEqual(self.ri.deep_batch(),{"analyzed":1})
        self.assertEqual(self.ri.deep_batch(),{})
        self.assertEqual(self.agy.call_count,3)
        self.assertEqual(self.ri.summary()["coverage"]["source_reviewed"],1)
        progress = review_progress(self.db.db_path)
        self.assertEqual(progress["reviewed"],1)
        self.assertEqual(progress["reviews"][0]["avoid"],1)
        row = saved_review(self.db.db_path,NAME.upper())
        self.assertEqual(row["ai"]["calls"],3)
        self.assertNotIn("if work.id",json.dumps(row))
        self.assertTrue(row["ai"]["components"][0]["url"].endswith("/core/loop.py#L2"))
        self.assertEqual(self.scout.find_components("event stream")[0]["url"],row["ai"]["components"][0]["url"])
        sel = self.scout.select_relevant_resources(query="duplicate detection")
        self.assertEqual([c["line"] for c in sel["selected_components"]],[2])
        brief, ids = self.scout._task_brief(sel,surface="director",query="duplicate detection",max_chars=740,record=False)
        self.assertEqual(ids,[NAME])
        self.assertIn(f"/blob/{SHA}/{FILE}#L2",brief)
        self.assertNotIn("UNTRUSTED",brief)
        self.assertNotIn("#L3",brief)
        self.assertFalse(self.scout.select_relevant_resources(query="đặt vé tàu")["selected_components"])
        probes = self.scout.component_probes({"duplicate-detection": "Check duplicate task IDs"})
        self.assertEqual(probes, [{"case":"Check duplicate task IDs","source":row["ai"]["components"][0]["url"]}])
        self.assertFalse(self.scout.component_probes({"duplicate":"unrelated partial match"}))
        self.assertTrue(self.ri.review_repo(NAME)["cached"])
        self.assertEqual(self.agy.call_count,3)
        self.fallback.assert_not_called()

    def test_excluded_changed_and_expired_repos_not_suggested(self):
        self.ri.review_repo(NAME)
        def picks():
            return self.scout.select_relevant_resources(query=NAME)["selected_components"]
        self.assertTrue(picks())
        with self.db.transaction() as c:
            c.execute("UPDATE github_candidates SET status='rejected'")
        self.assertFalse(picks())
        with self.db.transaction() as c:
            c.execute("UPDATE github_candidates SET status='watchlisted'")
            c.execute("UPDATE resource_reviews SET checked_at='2001-01-01'")
        self.assertFalse(picks())
        with self.db.transaction() as c:
            c.execute("UPDATE resource_reviews SET checked_at=?,sha=?", (utc_now_iso(),"b"*40))
        self.assertFalse(picks())
        self.assertEqual(self.ri.pending_reviews(10),[NAME])
        self.assertEqual(saved_review(self.db.db_path,NAME)["ai"],{})

    def test_provider_failure_preserves_review_and_sha_race_does_not_write(self):
        self.ri.review_repo(NAME)
        previous = self.ri._review(NAME)["ai_json"]
        self.agy.side_effect = ValueError("malformed")
        with self.assertRaises(ValueError):
            self.ri.review_repo(NAME,refresh=True)
        self.assertEqual(self.agy.call_count,5)
        self.assertEqual(previous,self.ri._review(NAME)["ai_json"])
        def changed(*args,**kwargs):
            response = self.answer(*args,**kwargs)
            if "keep" in response[0]:
                with self.db.transaction() as c:
                    c.execute("UPDATE resource_reviews SET sha=?, ai_json='{}'",("c"*40,))
            return response
        self.agy.side_effect = changed
        with self.assertRaises(ReviewPaused):
            self.ri.review_repo(NAME,refresh=True)
        self.assertEqual(self.ri._review(NAME)["ai_json"],"{}")
        self.fallback.assert_not_called()

    def test_operator_limit_still_applies_and_stop_blocks_work(self):
        self.assertTrue(all(self.ri._reserve_ai_call(source=True) for _ in range(19)))
        self.assertEqual(sum(self.ri._reserve_ai_call() for _ in range(20)),16)
        stop = threading.Event()
        stop.set()
        self.assertEqual(self.ri.deep_batch(stop=stop),{})
        with self.db.transaction() as c:
            c.execute("UPDATE resource_cycles SET report_json=json_set(report_json,'$.limit',35) WHERE kind='ai_budget'")
        self.assertEqual(self.ri.deep_batch(),{"paused":1})
        self.agy.assert_not_called()
        self.assertEqual(self.ri.pending_reviews(1),[NAME])

    def test_skip_active_lease_and_retry_transient_cli_timeout(self):
        keys = ["resource-review:" + NAME]
        self.assertTrue(self.db.acquire_execution_leases(keys,holder_id="other",workload_kind="resource_review",
                                                         project_slug="",ttl_seconds=60)["acquired"])
        self.assertEqual(self.ri.deep_batch(),{})
        self.assertEqual(review_progress(self.db.db_path)["running"],[NAME])
        self.db.release_execution_leases(keys,"other")
        def slow_once(*args,**kwargs):
            if self.agy.call_count == 1:
                raise TimeoutError("temporary")
            return self.answer(*args,**kwargs)
        self.agy.side_effect = slow_once
        self.assertEqual(self.ri.review_repo(NAME)["ai"]["calls"],4)
        self.fallback.assert_not_called()

    def test_negative_only_review_suppresses_generic_blueprint(self):
        def negative(*args,**kwargs):
            response, model = self.answer(*args,**kwargs)
            if "keep" in response:
                response["keep"] = [dict(id=1,decision="avoid")]
            return response, model
        self.agy.side_effect = negative
        self.ri.review_repo(NAME)
        self.assertTrue(self.scout.list_blueprints())
        selected = self.scout.select_relevant_resources(query=NAME)
        for key in ("selected_components","selected_blueprints","watchlist_hits"):
            self.assertFalse(selected[key], key)
        self.assertFalse(self.scout.component_probes({"duplicate-detection":"check"}))
        self.scout.sync_ai_tooling_index_markdown()
        self.assertNotIn(NAME, self.scout.ai_index_md_path.read_text())

    def test_scheduler_runs_ai_only_and_honors_lock_and_cadence(self):
        stop = threading.Event()
        with patch.object(self.ri.deploy,"is_draining",return_value=True):
            self.assertFalse(self.ri.tick(lambda:(True,),stop,lane="ai"))
            self.assertEqual(self.ri.deep_batch(),{"paused":1})
            self.agy.assert_not_called()
        with patch.object(self.ri,"discover",side_effect=AssertionError("not maintenance")):
            result = self.ri.tick(lambda:(True,),stop,lane="ai")
            self.assertEqual(result,{"ai":{"analyzed":1}})
            self.assertFalse(self.ri.tick(lambda:(True,),stop,lane="ai"))
        with self.db.transaction() as c:
            c.execute("DELETE FROM resource_cycles WHERE kind='ai'")
        self.assertTrue(self.db.acquire_execution_leases(["singleton:resource_component_review"],
            holder_id="other",workload_kind="resource_review",project_slug="",ttl_seconds=90)["acquired"])
        self.assertFalse(self.ri.tick(lambda:(True,),stop,lane="ai"))
