"""Offline dispatch, evidence and Docker boundary tests. No GitHub requests or project credentials."""
from contextlib import nullcontext
from io import BytesIO
import json
import os
import stat
import unittest
from unittest.mock import MagicMock, patch
import zipfile

import test_resource_intelligence_v2 as fixtures
from control_plane import resource_supply as supply, resource_actions as a, resource_trials as tr
from control_plane import resource_feedback as rf, mcp_broker, github_scout as gs
from control_plane.contracts import utc_now_iso
from adapters.parsing import _extract_progress_event

SLOT = a.SLOTS["events"]
SHA = "1"*40


class Supply(unittest.TestCase):
    tearDown = fixtures.TestResourceIntelligenceV2.tearDown

    def setUp(self):
        fixtures.TestResourceIntelligenceV2.setUp(self)
        self.scout.ensure_default_slots()
        self.ri = supply.ResourceIntelligence(self.scout)
        self.enterContext(patch.object(self.ri,"_fetch",side_effect=AssertionError("network not allowed")))

    def status(self):
        return self.ri.summary()["supply"]

    def test_dashboard_storage_guard_uses_passive_docker_probe_only(self):
        import server
        from control_plane import docker_manager
        data = dict(
            active_disk_verified=False,
            setting_verified=False,
            setting_on_wd_black=False,
            data_folder_setting="",
            docker_data_dir="/Volumes/WD_BLACK/DockerData",
            note="Docker Desktop stopped",
        )
        with (
            patch.object(docker_manager, "_default_probe_storage", return_value=data) as probe,
            patch.object(server.subprocess, "run", return_value=MagicMock(returncode=0, stdout="")),
        ):
            def docker():
                return next(x for x in server._check_storage_tools() if x["name"] == "Docker DataFolder")

            res_stopped = docker()
            self.assertEqual(res_stopped["status"], "unverified")
            self.assertFalse(res_stopped["ok"])
            # Must call probe ONCE in passive running-VM mode only (never fall back to settings-store.json)
            probe.assert_called_once_with(
                server.WD_BLACK_ROOT, server.HOME_DIR, running=True, allow_settings_probe=False
            )

            probe.reset_mock()
            data.update(active_disk_verified=True)
            res_running = docker()
            self.assertEqual(res_running["status"], "ok")
            self.assertTrue(res_running["ok"])
            probe.assert_called_once_with(
                server.WD_BLACK_ROOT, server.HOME_DIR, running=True, allow_settings_probe=False
            )

    def test_scan_internal_heavy_uses_strict_allowlist_and_prewarm_skips_api_storage(self):
        import plistlib
        import server
        from pathlib import Path

        fake_home = self.tmp_root / "fake_home"
        (fake_home / "Library/Application Support/UnknownTCCApp").mkdir(parents=True)
        (fake_home / "Library/Application Support/Google").mkdir(parents=True)
        (fake_home / "Library/Application Support/Claude/vm_bundles").mkdir(parents=True)
        (fake_home / "Library/Caches/UnknownAppCache").mkdir(parents=True)
        (fake_home / ".codex").mkdir(parents=True)

        scanned: list[str] = []

        def fake_du(path, timeout=15):
            scanned.append(str(path))
            return 250 * 1024  # 250 MB

        with (
            patch.object(server, "HOME_DIR", fake_home),
            patch.object(server, "_du_kb", side_effect=fake_du),
        ):
            rows = server._scan_internal_heavy(min_mb=150)

        names = {r["name"] for r in rows}
        self.assertIn(".codex", names)
        self.assertIn("vm_bundles", names)
        for forbidden in ("UnknownTCCApp", "Google", "UnknownAppCache"):
            self.assertFalse(any(forbidden in p for p in scanned), f"Unexpected TCC scan of {forbidden}: {scanned}")

        # Verify _read_host_automount_status reads plist cleanly without subprocess
        missing_p = self.tmp_root / "missing.plist"
        self.assertFalse(server._read_host_automount_status(missing_p)["enabled"])
        enabled_p = self.tmp_root / "enabled.plist"
        enabled_p.write_bytes(plistlib.dumps({"AutomountDisksWithoutUserLogin": True}))
        self.assertTrue(server._read_host_automount_status(enabled_p)["enabled"])

        # Verify boot prewarm no longer invokes api_storage (which triggers _scan_internal_heavy)
        srv_src = Path(server.__file__).read_text(encoding="utf-8")
        prewarm_idx = srv_src.index("def _prewarm_boot_caches()")
        prewarm_block = srv_src[prewarm_idx : prewarm_idx + 260]
        self.assertNotIn("api_storage(", prewarm_block)

    def test_chat_worker_cannot_acknowledge_dashboard_reload(self):
        from control_plane.runtime import ControlPlaneRuntime
        import threading
        runtime = MagicMock()
        runtime._lock = threading.Lock()
        runtime._initialized = False
        runtime.sf_root = self.tmp_root
        ControlPlaneRuntime.ensure_initialized(runtime,reconcile=False)
        runtime.deploy_coord.clear_on_boot.assert_not_called()
        runtime.db.initialize.assert_called_once()

    def test_reload_excludes_only_detached_backfill_with_proven_owner(self):
        import dashboard_reload_guard as guard
        row = ["resource-review:owner/repo","resource_review","boot|pid=456",utc_now_iso()]
        cli = f"{os.getuid()} 1 /bin/python3 -B -u scripts/sf_resource_reviews.py backfill --limit 85"
        def check(*a, **kw):
            return cli if a[0][0]=="/bin/ps" else "p456\nfcwd\nn"+str(self.tmp_root.resolve())
        with patch.object(guard,"get_host_boot_id",return_value="boot"), \
             patch.object(guard,"get_process_start_sig",return_value="123.1|Python|pgid=456") as start, \
             patch.object(guard.subprocess,"check_output",side_effect=check):
            def independent():
                return guard.independent_review(row,{12},self.tmp_root)
            self.assertTrue(independent())
            self.assertFalse(guard.independent_review(row,{456},self.tmp_root))
            self.assertFalse(guard.independent_review(row,{12},self.tmp_root.parent))
            start.return_value="9999999999.0|Python|pgid=456"
            self.assertFalse(independent())
            start.return_value="123.1|Python|pgid=456"
            cli=cli.replace(" 1 "," 12 ")
            self.assertFalse(independent())
            cli=cli.replace(" 12 "," 1 ").replace("backfill","review")
            self.assertFalse(independent())
            row[0]="global:heavy_slot"
            self.assertFalse(independent())

    def test_scheduler_yields_to_detached_backfill(self):
        import threading
        with supply.lease(self.db,["resource-review:another/active"]):
            with patch.object(self.ri,"deep_batch",side_effect=AssertionError("concurrent analysis")):
                self.assertFalse(self.ri.tick(lambda:(True,),threading.Event(),lane="ai"))

    def test_invocation_survives_daily_probe_only_for_same_version(self):
        a.benchmark(self.db,SLOT)
        data={"events":[{"id":"a"}]}
        self.assertTrue(a.dispatch(self.db,"events",data,"test")["ok"])
        def uses():
            return sum(p["uses"] for p in self.status()["actions"][SLOT]["providers"])
        a.benchmark(self.db,SLOT)
        self.assertEqual(uses(),1)
        with self.db.transaction() as conn:
            conn.execute("UPDATE resource_invocations SET version='previous'")
        self.assertEqual(uses(),0)

    def test_user_input_cannot_disable_browser(self):
        slot=a.SLOTS["browser"]
        with patch.object(a,"execute",side_effect=lambda op,p,data:next(
                out for args,out in a.FIXTURES["browser"] if args==data)):
            a.benchmark(self.db,slot)
        with patch.object(a,"execute",return_value={"invalid_input":True}):
            for selector in ("#not-a-checkbox","..bad","###","7"):
                with self.assertRaises(ValueError):
                    a.dispatch(self.db,"browser",dict(html="<p>hello</p>",selector=selector,click=True),"test")
        self.assertEqual(self.status()["actions"][slot]["ready"],3)
        self.assertIn("action-browser",self.scout.build_agent_tooling_brief("factory",query="check CSS selector"))

    def test_output_tail_and_timeout(self):
        import sys
        code,tail=gs._docker_output([sys.executable,"-B","-c","print('x'*200000+'end')"],{},5)
        self.assertEqual(code,0)
        self.assertTrue(tail.endswith("end"))
        self.assertLessEqual(len(tail),gs._SCOUT_MAX_OUTPUT_BYTES)
        with self.assertRaises(gs.subprocess.TimeoutExpired):
            gs._docker_output([sys.executable,"-B","-c","import time; time.sleep(2)"],{},.05)

    def test_migration_slot_count_and_profile_policy(self):
        self.assertEqual(self.db.initialize(),[])
        self.assertEqual({s["max_fallbacks"] for s in self.scout.get_slot_matrix()},{2})
        self.assertEqual(set(a.OPERATIONS),set(gs._SLOT_KEYWORDS))
        with patch.dict(os.environ,{"SF_DISABLE_SCOUT_EXEC":"1"}):
            self.assertFalse(tr.enabled(self.scout))
        with patch.object(self.scout,"load_profiles_config",return_value={}):
            self.assertFalse(tr.enabled(self.scout))

    def test_adaptive_selection_negative_and_short(self):
        multi = "Playwright browser automation with visual regression and node --test"
        brief = self.scout.build_agent_tooling_brief("factory",query=multi)
        self.assertGreaterEqual(len(rf.brief_ids(brief)),3)
        self.assertFalse(self.scout.build_agent_tooling_brief("factory",query=multi,max_chars=64))
        self.assertFalse(self.scout.build_agent_tooling_brief("factory",query="đặt vé tàu"))
        self.assertEqual(len(rf.brief_ids(self.scout.build_agent_tooling_brief("factory",query="node --test"))),1)

    def test_no_unverified_action_and_repeated_demand(self):
        with self.db.transaction() as conn:
            conn.execute("UPDATE capability_slot_entries SET install_path='' WHERE slot_key=?",(SLOT,))
        for _ in range(3):
            self.scout.build_agent_tooling_brief("factory",query="context compression private-query",record_attribution=True)
        requests = self.status()["requests"]
        self.assertEqual([r["slot_key"] for r in requests],[SLOT])
        with patch.object(self.scout,"fetch_profile_candidates",return_value=([], "error")) as fetch:
            self.assertIsNone(supply.service_request(self.ri,lambda:False))
            self.assertEqual(supply.service_request(self.ri,lambda:True)["errors"],1)
            self.assertIsNone(supply.service_request(self.ri,lambda:True))
            fetch.assert_called_once()
            self.assertNotIn("private-query",str(fetch.call_args))
        self.assertEqual(self.status()["requests"][0]["attempts"],1)
        self.assertNotIn("private-query",json.dumps(self.status()))

    def test_proactive_restock_defers_to_live_and_pending_work(self):
        with patch.object(tr,"candidates",return_value=[{"slot_key":SLOT}]):
            first=supply.replenish(self.ri)
            self.assertTrue(first)
            self.assertNotEqual(first,SLOT)
            self.assertIsNone(supply.replenish(self.ri))
            with self.db.transaction() as conn:
                supply.request_slot(conn,SLOT)
                conn.execute("INSERT INTO resource_demand VALUES(date('now'),?,1,1)",(SLOT,))
                self.assertEqual(supply._due(conn)[0],SLOT)
                conn.execute("UPDATE resource_requests SET pending=0")
            self.assertNotIn(supply.replenish(self.ri),(SLOT,first))

    def test_query_change_retries_empty_slot_without_stale_cursor(self):
        with self.db.transaction() as conn:
            supply.request_slot(conn,SLOT)
            conn.execute("""UPDATE resource_requests SET pending=0,next_at='2999-01-01',
                         result='{"profile":"old","next_page":9}'""")
        with patch.object(supply,"reserve_gaps",return_value={SLOT:1}), \
             patch.object(self.scout,"fetch_profile_candidates",return_value=([],"")) as fetch:
            self.assertEqual(supply.replenish(self.ri),SLOT)
            supply.service_request(self.ri,lambda:True)
            self.assertEqual(fetch.call_args.args[0]["page"],1)
            self.assertIsNone(supply.replenish(self.ri))

    def test_more_pages_for_unresolved_slot(self):
        with self.db.transaction() as conn:
            supply.request_slot(conn,SLOT)
        ignored = [{"full_name":f"acme/{i}", "private":True} for i in range(15)]
        with patch.object(self.scout,"fetch_profile_candidates",side_effect=[(ignored,""),([],"")]) as fetch:
            result = supply.service_request(self.ri,lambda:True)
            self.assertEqual(result["next_page"],2)
            self.assertTrue(self.status()["requests"][0]["pending"])
            with self.db.transaction() as conn:
                conn.execute("UPDATE resource_requests SET next_at=''")
            supply.service_request(self.ri,lambda:True)
            self.assertEqual(fetch.call_args.args[0]["page"],2)
            self.assertFalse(self.status()["requests"][0]["pending"])

    def test_search_radar_duplicates_and_private(self):
        with self.db.transaction() as conn:
            supply.request_slot(conn,SLOT)
        obj = {"full_name":"acme/skills","description":"agent skills","language":"Python","stargazers_count":500}
        unrelated = dict(obj,full_name="acme/unrelated",description="test runner")
        with patch.object(self.scout,"fetch_profile_candidates",return_value=([obj,obj,unrelated,dict(obj,private=True,full_name="acme/other")],"")), \
             patch.object(self.ri,"inspect",return_value={"decision":"screened"}) as inspect:
            result=supply.service_request(self.ri,lambda:True)
            self.assertEqual(result,{"seen":1,"screened":1,"errors":0})
            inspect.assert_called_once_with("acme/skills")
            with self.db.connection() as conn:
                self.assertFalse(conn.execute("SELECT 1 FROM github_candidates WHERE repo_full_name='acme/unrelated'").fetchone())
        self.assertFalse(self.status()["requests"][0]["pending"])

    def test_real_competition_and_verified_offer(self):
        self.assertFalse(a.dispatch(self.db,"events",{"events":[{"id":"private"}]},"factory")["ok"])
        report = a.benchmark(self.db,SLOT)
        self.assertEqual(report["passed"],3)
        self.assertEqual(len(self.status()["comparisons"]),2)
        brief=self.scout.build_agent_tooling_brief("factory",query="lọc sự kiện trùng")
        self.assertIn("softwarefactory/action-events",brief)
        self.assertIn("sf_resource_run",brief)
        self.assertNotIn("private",json.dumps(self.status()))
        with self.db.transaction() as conn:
            conn.execute("UPDATE resource_probes SET version='old'")
        self.assertNotIn("action-events",self.scout.build_agent_tooling_brief("factory",query="lọc sự kiện trùng"))

    def test_automatic_failure_and_cooldown(self):
        a.benchmark(self.db,SLOT)
        first=self.status()["actions"][SLOT]["providers"][0]["provider"]
        execute=a.execute
        def fail(op,p,data):
            if p==first:
                raise OSError("do not store this message")
            return execute(op,p,data)
        payload = {"events":[{"id":"a"},{"id":"b"},{"id":"a"}]}
        with patch.object(a,"execute",side_effect=fail):
            res = a.dispatch(self.db,"events",payload,"factory")
            self.assertEqual(res["keep_indexes"],[0,1])
            self.assertTrue(res["fallback"])
            self.assertFalse(a.dispatch(self.db,"events",payload,"factory")["fallback"])
        self.assertEqual(self.status()["actions"][SLOT]["ready"],2)
        self.assertNotIn("do not store",json.dumps(self.status()))

    def test_two_failures_dispatch_third_then_all_fail_and_recover(self):
        a.benchmark(self.db,SLOT)
        order=[r["provider"] for r in self.status()["actions"][SLOT]["providers"]]
        payload={"events":[{"id":"x"},{"id":"x"}]}
        execute=a.execute
        def fail(op,p,data):
            if p in order[:2]:
                raise OSError("unavailable")
            return execute(op,p,data)
        with patch.object(a,"execute",side_effect=fail) as fn:
            result=a.dispatch(self.db,"events",payload,"factory")
            self.assertTrue(result["fallback"])
            self.assertEqual(result["provider"],order[2])
            self.assertEqual(result["keep_indexes"],[0])
            self.assertEqual(fn.call_count,3)
        with patch.object(a,"execute",side_effect=OSError("outage")):
            self.assertEqual(a.dispatch(self.db,"events",payload,"factory")["error"],"no_verified_provider")
        self.assertTrue(self.status()["requests"][0]["pending"])
        self.assertEqual(self.status()["actions"][SLOT]["ready"],0)
        with self.db.transaction() as conn:
            conn.execute("UPDATE resource_invocations SET created_at=datetime('now','-16 minutes')")
        self.assertEqual(self.status()["actions"][SLOT]["ready"],3)
        self.assertTrue(a.dispatch(self.db,"events",payload,"factory")["ok"])

    def test_operator_safety_and_ram_gate_block_new_work(self):
        self.ri.governor=MagicMock()
        state={"ram_pressure_level":"normal","ram_available_mb":8192,"min_available_ram_mb":8192}
        self.ri.governor.available_slots.return_value=(1,state)
        self.assertFalse(supply.admission(self.ri))
        state["ram_available_mb"]+=1
        self.assertTrue(supply.admission(self.ri))
        state["ram_pressure_level"]="critical"
        self.assertFalse(supply.admission(self.ri))
        state["ram_pressure_level"]="normal"
        with patch.object(self.ri.deploy,"is_draining",return_value=True):
            self.assertFalse(supply.admission(self.ri))

    def test_wrong_answer_loses_even_if_exit_successful(self):
        a.benchmark(self.db,SLOT)
        first=self.status()["actions"][SLOT]["providers"][0]["provider"]
        execute=a.execute
        with patch.object(a,"execute",side_effect=lambda op,p,data: [-1] if p==first else execute(op,p,data)):
            res = a.dispatch(self.db,"events",{"events":[{"id":"x"}]},"factory")
        self.assertTrue(res["fallback"])
        self.assertEqual(res["keep_indexes"],[0])
        with patch.object(a,"execute",return_value=[-1]):
            self.assertEqual(a.benchmark(self.db,SLOT)["passed"],0)
        self.assertEqual(self.status()["actions"][SLOT]["ready"],0)
        self.assertEqual(self.status()["comparisons"],[])

    def test_inputs_and_provider_equivalence(self):
        cases = [
            ("latency",{"times":[1,2,1,300]},300),
            ("duplicates",{"source":"a\nb\nc\na\nb\nc\n"},[3]),
            ("har",{"log":{"entries":[{"request":{"method":"GET","url":"https://host/path?token=never"}}]}},["GET /path"]),
            ("contract",{"cases":[{"actual":True,"expected":1},{"actual":{"k":"v"},"expected":{"k":"v"}}]},[0]),
            ("pixels",{"before":"ff0000ff","after":"ff0000ff"},0),
        ]
        for op,payload,expected in cases:
            data=a.prepare(op,payload)
            self.assertNotIn("never",str(data))
            for p in a.PROVIDERS:
                self.assertEqual(a.execute(op,p,data),expected,(op,p))
        for op,bad in [("latency",{"times":[float("nan")]}),("pixels",{"before":"00","after":"00"}),
                       ("browser",{"html":"<iframe src='file:///x'>","selector":"p"}),("shell",{})]:
            with self.assertRaises(ValueError):
                a.dispatch(self.db,op,bad,"test")

    def test_pause_retains_last_receipt(self):
        a.benchmark(self.db,SLOT)
        before=self.status()["actions"][SLOT]
        self.assertTrue(a.benchmark(self.db,SLOT,allow=lambda:False)["paused"])
        self.assertEqual(before,self.status()["actions"][SLOT])
        with supply.lease(self.db,["resource-action:events"]) as beat:
            self.assertTrue(beat.is_valid())
            with supply.lease(self.db,["resource-action:events"]) as other:
                self.assertIsNone(other)

    def test_tool_broker_uses_caller_scope_and_records_success_only(self):
        broker=mcp_broker.LocalMcpBroker()
        req=dict(id=1,method="tools/call",params={"name":"sf_resource_run","arguments":
                 {"operation":"events","data":{"events":[{"id":"x"}]},"project":"other"}})
        a.benchmark(self.db,SLOT)
        with patch.object(supply,"local_service",return_value=nullcontext(self.ri)), \
             patch.object(supply,"admission",return_value=True), patch.object(mcp_broker.tool_connectors,"_load_config",return_value={}):
            got=broker.handle_jsonrpc(req,{"project_slug":"actual","readonly":True})
        self.assertFalse(got["result"]["isError"],got)
        with self.db.connection() as conn:
            self.assertEqual(conn.execute("SELECT project FROM resource_invocations").fetchone()[0],"actual")
        item=dict(type="mcp_tool_call",tool="sf_resource_run",arguments={"operation":"events"},result=got["result"])
        def parse():
            return _extract_progress_event("codex_local",json.dumps(dict(type="item.completed",item=item)))["tool_event"]
        self.assertEqual(parse()["resource_id"],"softwarefactory/action-events")
        item["result"]["isError"]=True
        self.assertNotIn("resource_id",parse())
        self.assertEqual(rf.command_id("sf resources run events < sample.json"),"softwarefactory/action-events")
        self.assertIsNone(rf.command_id("sf resources run events && false"))

    def test_unpack_pins_commit_and_rejects_links(self):
        for name,mode,sha in [("repo/a",stat.S_IFREG,SHA),("repo/../a",0,SHA),
                              ("repo/link",stat.S_IFLNK,SHA),("repo/a",0,"a"*40)]:
            b=BytesIO()
            with zipfile.ZipFile(b,"w") as z:
                z.comment=sha.encode()
                f=zipfile.ZipInfo(name)
                f.external_attr=(mode|0o644)<<16
                z.writestr(f,"text")
            target=self.tmp_root/"download"
            if mode==stat.S_IFREG:
                tr._unpack(b,target,SHA)
                self.assertEqual((target/"a").read_text(),"text")
            else:
                with self.assertRaises(ValueError):
                    tr._unpack(b,target,SHA)

    def test_container_never_falls_back_to_host(self):
        with patch.object(gs,"_scout_docker_ready_for_runtime",return_value=(False,"","")), \
             patch.object(gs.subprocess,"run",side_effect=AssertionError("host forbidden")):
            with self.assertRaises(gs._ScoutSandboxUnavailableError):
                gs._run_isolated_scout_cmd(["python3","test.py"],repo_dir=self.tmp_root,docker_only=True)
        (self.tmp_root/"tests").mkdir()
        (self.tmp_root/"tests/test_ok.py").touch()
        with patch.object(gs,"_run_isolated_scout_cmd",return_value=(True,0,"Ran 0 tests in 0.000s","docker")) as cmd:
            self.assertEqual(tr.probe(self.tmp_root)["verdict"],"no_evidence")
            self.assertTrue(cmd.call_args.kwargs["docker_only"])

    def test_repo_report_never_auto_promotes_and_cannot_leak_output(self):
        self.scout.upsert_candidate(dict(full_name="acme/safe",description="agent skills",language="Python",
                                         license="MIT",stargazers_count=100))
        with self.db.transaction() as conn:
            conn.execute("""INSERT INTO resource_reviews(repo,sha,checked_at,decision,evidence_json)
                          VALUES('acme/safe',?,?,'screened','{"license":"MIT"}')""",(SHA,utc_now_iso()))
        docker=MagicMock()
        docker.ensure_running_for_project.return_value={"ok":True}
        docker.status.return_value={"storage":{"active_disk_verified":True}}
        def download(repo,sha,root):
            (root/"tests").mkdir()
            (root/"tests/test_demo.py").touch()
        before=self.scout.get_slot_matrix()
        with patch.object(tr,"enabled",return_value=True),patch.object(tr,"download",side_effect=download), \
             patch.object(gs,"_run_isolated_scout_cmd",return_value=(True,0,"untrusted-text Ran 7 tests in 1s","docker")):
            report=tr.trial_next(self.ri,lambda:True,docker=docker)
            self.assertEqual(report["verdict"],"tests_passed")
            self.assertNotIn("untrusted-text",json.dumps(self.status()))
            self.assertEqual(before,self.scout.get_slot_matrix())
            self.assertEqual(tr.candidates(self.ri),[])
            with self.db.transaction() as conn:
                conn.execute("UPDATE resource_reviews SET sha=?",("2"*40,))
            self.assertEqual(self.status()["trials"],[])
            self.assertEqual(len(tr.candidates(self.ri)),1)

    def test_trial_guard_and_stale_result(self):
        self.scout.upsert_candidate(dict(full_name="acme/does",description="agent skills",language="Python",
                                         license="MIT",stargazers_count=100))
        with self.db.transaction() as conn:
            conn.execute("""INSERT INTO resource_reviews(repo,sha,checked_at,decision,evidence_json)
                          VALUES('acme/does',?,?,'screened','{"license":"MIT"}')""",(SHA,utc_now_iso()))
        self.assertEqual(len(tr.candidates(self.ri)),1)
        docker=MagicMock()
        docker.ensure_running_for_project.return_value={"ok":True}
        docker.status.return_value={"storage":{"active_disk_verified":False}}
        def run():
            return tr.trial_next(self.ri,lambda:True,docker=docker)
        def change(*_):
            with self.db.transaction() as conn:
                conn.execute("UPDATE resource_reviews SET sha=?",("2"*40,))
        with patch.object(tr,"enabled",return_value=True),patch.object(tr,"download",side_effect=change) as download, \
             patch.object(tr,"probe",side_effect=AssertionError("stale source")):
            self.assertTrue(run()["paused"])
            download.assert_not_called()
            docker.status.return_value["storage"]["active_disk_verified"]=True
            self.assertTrue(run()["paused"])
            download.assert_called_once()
        self.assertEqual(self.status()["trials"],[])
        self.assertEqual(docker.release_lease.call_count,2)


if __name__=="__main__":
    unittest.main()
