"""Offline Resource Intelligence tests. All test state stays on WD_BLACK."""
import base64
import json
import os
import threading
import unittest
from unittest.mock import patch

import test_resource_intelligence_v2 as fixtures
from control_plane import resource_feedback as feedback
from control_plane.contracts import utc_now_iso
from control_plane.github_scout import compute_arena_score
from control_plane.resource_intelligence import ResourceIntelligence


class TestResources(unittest.TestCase):
    setUp = fixtures.TestResourceIntelligenceV2.setUp
    tearDown = fixtures.TestResourceIntelligenceV2.tearDown
    sha = 'a'*40

    def fetch(self, url, **kwargs):
        if url.endswith("acme/notes"):
            return dict(full_name="acme/notes", license={"spdx_id": "MIT"}, id=15, language="Python",
                        description="Local notes app", stargazers_count=600)
        if url.endswith("/commits?per_page=1"):
            return [{"sha": self.sha}]
        if "/issues?" in url:
            return []
        self.assertIn(self.sha, url)
        if "/git/trees/" in url:
            return {"tree": [{"path": "README.md","type":"blob"}]}
        return {"content":base64.b64encode(b"Study notes").decode()}

    def test_intake_pin_duplicate_change_and_ai_cap(self):
        ri=ResourceIntelligence(self.scout)
        with patch.object(self.scout, "_github_get_json", side_effect=self.fetch), patch.object(
            ri,"_infer",return_value={"purpose":"test","at":utc_now_iso()}) as ai:
            self.assertTrue(ri.ingest("https://github.com/acme/notes")["ok"])
            self.assertEqual(ri.deep_batch(),{"analyzed":1})
            self.assertEqual(ri.ingest("acme/notes")["outcome"],"unchanged")
            self.assertEqual(ri.deep_batch(),{})
            ai.assert_called_once()
            self.sha='b'*40
            ri.ingest("acme/notes")
            self.assertEqual(ri._review("acme/notes")["ai_json"],"{}")
            self.assertEqual(sum(ri._reserve_ai_call() for _ in range(20)),15)

    def test_gates_and_retry(self):
        ri=ResourceIntelligence(self.scout)
        def gh(url):
            if url.endswith("acme/notes"):
                return {**self.fetch(url), **extra}
            return self.fetch(url)
        for extra,reason in (({"license":None},"license_review"),({"archived":True},"archived")):
            r=ri.ingest("acme/notes",fetch=gh)
            self.assertEqual(r["outcome"],reason)
            self.assertIn("acme/notes",self.scout.safety_blocks())
            self.assertFalse(self.scout.list_blueprints())
        for extra in ({"private":True},{"full_name":"owner/moved","id":None}):
            with self.assertRaises(ValueError):
                ri.ingest("acme/notes",fetch=gh)
        def truncated(url):
            return {"truncated":True, "tree":[]} if "/git/trees/" in url else self.fetch(url)
        self.assertEqual(ri.ingest("acme/notes",fetch=truncated)["outcome"],"incomplete")
        self.assertTrue(ri._review("acme/notes")["retry_at"])
        with self.db.transaction() as conn:
            conn.execute("UPDATE resource_reviews SET retry_at='2001-01-01'")
        self.assertEqual(ri.screen_batch(1,fetch=self.fetch),{"screened":1})
        self.assertNotIn("acme/notes",self.scout.safety_blocks())
        self.assertTrue(self.scout.list_blueprints())

    def test_schedule_and_cleanup(self):
        ri=ResourceIntelligence(self.scout)
        stop=threading.Event()
        self.cache_dir.mkdir(exist_ok=True)
        stale=self.cache_dir/("gh_"+'1'*32+".json")
        live=self.cache_dir/"untouched.json"
        for p in [stale,live]:
            p.write_text("{}")
            os.utime(p,(1,1))
        with patch.object(ri,"screen_batch",return_value={}),patch.object(ri,"deep_batch",return_value={}),patch.object(
                ri,"discover",side_effect=RuntimeError("offline")):
            self.assertFalse(ri.tick(lambda:(False,),stop))
            with self.assertLogs(level="ERROR"):
                result=ri.tick(lambda:(True,),stop)
            self.assertIn("error",result["demand"])
            self.assertEqual(result["weekly"]["expired_cache"],1)
            self.assertTrue(live.exists())
            self.assertFalse(ri.tick(lambda:(True,),stop))
            self.assertTrue(self.db.acquire_execution_leases(["singleton:resource_intelligence"],
                holder_id="other",workload_kind="resource_review",project_slug="",ttl_seconds=90)["acquired"])
            self.assertFalse(ri.tick(lambda:(True,),stop))

    def test_automation_requires_verified_use_no_manual_no_rollback(self):
        ri=ResourceIntelligence(self.scout)
        self.assertIsNone(ri.summary()["automation_pct"])
        self.db.sync_projects_from_manifest(self.tmp_root)
        common=dict(project_id="proj_factory",feature_id=None,execution_profile="fix")
        wi=self.db.create_work_item(**common,title="fixture")["id"]
        for _ in range(2):
            feedback.observe(self.db,wi,"factory","fix",["vitest"])
        feedback.observe(self.db,"other","factory","fix",[],required=True)
        self.db.upsert_adapter_capability("fixture")
        run=self.db.create_run(**common,work_item_id=wi,adapter_id="fixture",repo_root=str(self.tmp_root),
                               execution_cwd=str(self.tmp_root),log_dir=str(self.tmp_root))
        with self.db.transaction() as conn:
            conn.execute("UPDATE runs SET finished_at=?,execution_status='succeeded'", (utc_now_iso(),))
        self.db.record_verification_result(run_id=run["id"],h1_deterministic=True,h2_security=True,
            h3_source_integrity=True,score=100,pillars={},violations=[],summary="",findings=[],
            verification_status="passed",test_command="npx vitest run",test_exit_code=0)
        feedback.reconcile(self.db)
        self.assertEqual(ri.summary()["automation_pct"],50)
        self.assertGreater(feedback.weights(self.db,"factory","fix")["vitest"],0)
        with self.db.transaction() as conn:
            conn.execute("UPDATE work_items SET human_interventions_count=1")
        feedback.reconcile(self.db)
        self.assertEqual(ri.summary()["automation_pct"],0)
        with self.db.transaction() as conn:
            conn.execute("UPDATE resource_tasks SET rollback=1,manual=0")
        self.assertLess(feedback.weights(self.db,"factory","fix")["vitest"],0)
        self.assertEqual(ri.summary()["automation_pct"],0)
        self.assertIsNone(feedback.command_id("echo vitest"))
        self.assertIsNone(feedback.command_id("npx vitest || true"))

    def test_no_real_trial_no_promotion(self):
        base=dict(execution_ms=4,footprint_kb=20,dependency_count=0,stars=12000,star_velocity=22,
                  runnable_pass=True,slot_match=True)
        for tier,lic in (("syntax_only","MIT"),("cli_exec","MIT"),("slot_benchmark","")):
            self.assertFalse(compute_arena_score(**base,verification_tier=tier,license_id=lic)["eligible_to_win"])
        self.assertTrue(compute_arena_score(**base,verification_tier="slot_benchmark",license_id="MIT")["eligible_to_win"])
        self.scout.upsert_candidate(self.fetch("acme/notes"))
        with self.assertRaises(ValueError):
            self.scout.promote_candidate("acme/notes",slot_key="browser-automation")
        with patch.dict(os.environ,{"SF_DISABLE_SCOUT_EXEC":"1"}), patch.object(self.scout,"_clone_to_sandbox") as clone:
            result=self.scout.run_head_to_head_arena({"slot_key":"browser-automation","repo_full_name":"acme/notes"})
            self.assertEqual(result["verdict"],"skipped_disabled")
            clone.assert_not_called()

    def test_identity_and_pinned_review(self):
        ri = ResourceIntelligence(self.scout)
        def moved(url):
            if url.endswith(("new/notes","acme/notes")):
                return {"full_name":"new/notes","id":15, "license":{"spdx_id":"MIT"}}
            return self.fetch(url)
        result = ri.inspect("acme/notes", fetch=moved)
        self.assertEqual(result["evidence"]["canonical"], "new/notes")
        self.assertTrue(ri.inspect("acme/notes", fetch=moved)["cached"])
        def different(url):
            return {**self.fetch(url),"id":16} if url.endswith("acme/notes") else self.fetch(url)
        with self.assertRaises(ValueError):
            ri.inspect("acme/notes",fetch=different)
        self.assertIn("acme/notes", self.scout.safety_blocks())

    def test_chat_telemetry_requires_a_completed_command(self):
        ri = ResourceIntelligence(self.scout)
        event = {"name":"run_command","state":"error","resource_id":"vitest"}
        feedback.observe(self.db,"turn","demo","planning",["vitest"],events=[event])
        self.assertEqual(ri.summary()["surfaces"][0]["used"],0)
        feedback.observe(self.db,"turn","demo","planning",["vitest"],events=[{**event,"state":"done"}])
        row = ri.summary()["surfaces"][0]
        self.assertEqual((row["tasks"],row["used"],row["verified"],row["automated"]), (1,1,0,0))
        self.assertEqual(feedback.command_id("node --test test.mjs"), "softwarefactory/stdlib-test-runners")

    def test_auto_selection_after_license_change(self):
        ri = ResourceIntelligence(self.scout)
        def fetch(url):
            if url.endswith("microsoft/playwright"):
                return {"full_name":"microsoft/playwright","license":None,"language":"JS","stargazers_count":4000}
            return self.fetch(url)
        self.assertTrue(self.scout.get_slot_champion("browser-automation"))
        ri.inspect("microsoft/playwright",fetch=fetch)
        self.assertFalse(self.scout.get_slot_champion("browser-automation"))
        self.assertFalse(self.scout.select_relevant_resources(query="playwright")["selected_resources"])
        self.assertIn("microsoft/playwright",self.scout.mission_registry("")[1])

    def test_ai_unavailable_keeps_evidence_and_backs_off(self):
        ri = ResourceIntelligence(self.scout)
        ri.ingest("acme/notes",fetch=self.fetch)
        with patch.object(ri,"_fetch",side_effect=self.fetch),patch.object(ri,"_infer",side_effect=TimeoutError()):
            with self.assertLogs(level="WARNING"):
                self.assertEqual(ri.deep_batch(),{"deferred":1})
            self.assertEqual(ri.deep_batch(),{})
        row=ri._review("acme/notes")
        self.assertEqual(row["sha"],self.sha)
        self.assertTrue(row["retry_at"])
        self.assertEqual(row["ai_json"],"{}")

    def test_explicit_tool_beats_incidental_description(self):
        path = self.scout.registry_path
        reg = json.loads(path.read_text())
        reg["resources"] = [
            {"id":"vitest","name":"Vitest","leverage_tier":"baseline","verdict":"essential"},
            {"id":"addon","name":"Addon","description":"works with Vitest","verdict":"effective",
             "deep_summary":{"applicable_projects":[{"project":"factory"}]}},
        ]
        path.write_text(json.dumps(reg))
        picks = self.scout.select_relevant_resources(project_slug="factory", query="vitest")
        self.assertEqual([r["id"] for r in picks["selected_resources"]],["vitest"])
        self.assertNotIn("vitest",feedback.brief_ids(self.scout.build_agent_tooling_brief(project_slug="factory")))

    def _review_engine(self):
        from unittest.mock import MagicMock
        ri = ResourceIntelligence(self.scout, MagicMock())
        for aid in ("agy_local", "custom_api_9router"):
            self.db.upsert_adapter_capability(aid, verification_status="verified",
                                              production_enabled=True, supports_readonly=aid == "agy_local")
        self.enterContext(patch.dict(os.environ, SF_RESOURCE_AI_ADAPTER="custom_api_9router"))
        self.enterContext(patch("cli_adapters._load_config", return_value={}))
        return ri

    def test_agy_first_uses_empty_workspace_and_no_connectors(self):
        from pathlib import Path
        ri = self._review_engine()
        reply = json.dumps(dict(purpose="A",architecture="B",risk="C",proposed_test="D"))
        def sandbox(args, **kwargs):
            self.assertTrue(kwargs["readonly_workspace"])
            self.assertEqual(kwargs["live_repo_root"], self.tmp_root)
            path = Path(kwargs["scratch_dir"])/"sandbox.sb"
            path.touch()
            return args, path
        with patch("control_plane.resource_intelligence.wrap_cmd_in_seatbelt", side_effect=sandbox), \
             patch("cli_adapters._resolve_binary", return_value="agy"), \
             patch("control_plane.resource_intelligence.subprocess.Popen") as spawn, \
             patch.object(ri, "_api_review") as api, patch.dict(os.environ, GITHUB_TOKEN="fixture"):
            spawn.return_value.returncode = 0
            spawn.return_value.communicate.return_value = (json.dumps({"result":reply,"model":"gemini-test"}),"")
            response = ri._infer({"repo":"acme/notes"})
            self.assertEqual(response["adapter"],"agy_local")
            self.assertEqual(response["model"],"gemini-test")
            args = spawn.call_args.args[0]
            self.assertIn("--disable-slash-commands",args)
            self.assertNotIn("--dangerously-skip-permissions",args)
            self.assertNotIn("--conversation",args)
            self.assertEqual(json.loads(args[args.index("--settings")+1])["permissions"]["deny"], ["*"])
            self.assertNotIn("GITHUB_TOKEN",spawn.call_args.kwargs["env"])
            self.assertFalse(spawn.call_args.kwargs["cwd"].exists())
            api.assert_not_called()

    def test_failed_cli_fallback_charges_both_attempts(self):
        ri = self._review_engine()
        with patch.object(ri,"_agy_review",side_effect=ValueError("invalid json")), \
             patch.object(ri,"_api_review",return_value={"adapter":"custom_api_9router"}) as api, \
             self.assertLogs(level="WARNING"):
            self.assertTrue(ri._reserve_ai_call())
            result=ri._infer({"repo":"acme/notes"})
            self.assertEqual(result["fallback_from"], "agy_local")
            self.assertEqual(result["adapter"], "custom_api_9router")
            api.assert_called_once()
            self.assertEqual(sum(ri._reserve_ai_call() for _ in range(14)),14)
            with self.assertRaises(RuntimeError):
                ri._infer({})
            api.assert_called_once()

    def test_skip_unverified_agy_and_no_unverified_fallback(self):
        ri = self._review_engine()
        self.db.upsert_adapter_capability("agy_local",verification_status="unverified",production_enabled=True)
        with patch.object(ri,"_agy_review") as agy, patch.object(ri,"_api_review",return_value={}) as api:
            ri._infer({})
            self.db.upsert_adapter_capability("custom_api_9router",production_enabled=False)
            with self.assertRaises(RuntimeError):
                ri._infer({})
            agy.assert_not_called()
            api.assert_called_once()

    def test_same_day_ai_budget_override_preserves_fields_and_expires_next_day(self):
        from control_plane.resource_intelligence import _after
        ri = ResourceIntelligence(self.scout)
        stop = threading.Event()
        hour_ago = _after(-1)
        with self.db.transaction() as conn:
            conn.execute("""INSERT INTO resource_cycles(kind,last_attempt,report_json) VALUES('ai_budget',?,?)""",
                         (utc_now_iso(), json.dumps({"calls": 16, "limit": 18, "batch": 12, "interval_hours": 0.4})))
            conn.execute("""INSERT INTO resource_cycles(kind,last_attempt,last_success,report_json)
                            VALUES('ai',?,?,'{}')""", (hour_ago, hour_ago))
        self.assertEqual(ri.summary()["ai_daily_limit"], 18)
        self.assertEqual(ri.summary()["ai_batch_limit"], 12)
        self.assertEqual(sum(ri._reserve_ai_call() for _ in range(5)), 2)
        with patch.object(ri, "screen_batch", return_value={}), patch.object(ri, "discover", return_value={}), \
             patch.object(ri, "weekly", return_value={}), patch.object(ri, "deep_batch", return_value={}) as deep:
            ri.tick(lambda: (True,), stop)
            self.assertEqual(deep.call_args.args[0], 12)
        # Yesterday's override falls back to defaults and drops stale override keys on next reservation.
        with self.db.transaction() as conn:
            conn.execute("""UPDATE resource_cycles SET last_attempt='2001-01-01T00:00:00Z' WHERE kind='ai_budget'""")
        self.assertEqual(ri.summary()["ai_daily_limit"], 16)
        self.assertEqual(sum(ri._reserve_ai_call() for _ in range(20)), 16)
