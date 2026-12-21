#!/usr/bin/env python3
"""Regression tests for Kaizen conflict-prevention locks and merge_conflict lifecycle.

Verifies:
  1. `_plan_opportunities` / `_claim_next_opportunity` skips opportunities overlapping
     staged `exported` (`awaiting_merge_approval`) branches and returns
     `target_paths_overlap_exported` when all eligible tasks overlap.
  2. `_plan_opportunities` / `_claim_next_opportunity` skips opportunities overlapping
     uncommitted dirty files on live `main` and returns `target_paths_dirty_in_live_repo`
     when all eligible tasks target dirty files (while preserving explicit `opportunity_id`).
  3. `batch_merge_pending_cycles` merges clean sibling branches, aborts conflicted
     cherry-picks cleanly, quarantines conflicted cycles as `approval_status='merge_conflict'`
     with `conflict_files`, and removes them from `pending_exported_count`.
  4. `requeue_conflict_cycle` (and `reject_merge_cycle`) cleanly retire the stale branch
     and reopen (or supersede) the opportunity on fresh HEAD.
"""

from __future__ import annotations

import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

SF_ROOT = Path(__file__).resolve().parent.parent
for _p in (str(SF_ROOT / "dashboard"), str(SF_ROOT / "scripts")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from control_plane.autonomous_director import (  # noqa: E402
    _MAX_OPPORTUNITY_ATTEMPTS,
    _OVERLAY_COMMIT_PREFIX,
    FactoryMetaDirector,
)
from control_plane.contracts import utc_now_iso  # noqa: E402
from control_plane.db import ControlPlaneDB  # noqa: E402
from control_plane.resource_governor import ResourceGovernor  # noqa: E402
from control_plane.routines import TelegramExceptionNotifier  # noqa: E402
from control_plane.worktree_manager import WorktreeManager, run_git  # noqa: E402
from test_control_plane_cp1 import _inside_benchmark_sandbox, _make_test_guard  # noqa: E402


class TestKaizenConflictPrevention(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="sf_kaizen_conflict_")
        self.root = Path(self._tmp.name)
        self.proj = self.root / "sample-proj"
        (self.proj / "src").mkdir(parents=True)
        (self.proj / "src" / "hot.py").write_text("VALUE = 1\n", encoding="utf-8")
        (self.proj / "src" / "clean.py").write_text("CLEAN = 1\n", encoding="utf-8")
        (self.proj / "src" / "shared.py").write_text("LINE = 'base'\n", encoding="utf-8")
        (self.proj / "src" / "wip.py").write_text("WIP = 1\n", encoding="utf-8")

        run_git(self.proj, ["init", "-b", "main"])
        run_git(self.proj, ["config", "user.name", "Test User"])
        run_git(self.proj, ["config", "user.email", "test@example.com"])
        run_git(self.proj, ["add", "."])
        run_git(self.proj, ["commit", "-m", "chore: initial commit"])

        self.guard = _make_test_guard(self.root / "guard")
        self.db = ControlPlaneDB(self.guard)
        self.db.initialize()
        self.governor = ResourceGovernor(self.db, self.guard)
        self.wt = WorktreeManager(self.guard)
        self.director = FactoryMetaDirector(
            self.db,
            self.guard,
            self.governor,
            self.wt,
            sf_root=self.root,
            notifier=TelegramExceptionNotifier(bot_token="", chat_id=""),
        )
        self.director._resolve_project_dir = lambda slug: self.proj  # type: ignore[method-assign]
        self.director.upsert_profile("sample", {"enabled": True, "merge_policy": "auto_branch"})

    def tearDown(self) -> None:
        self.db.close_all_connections()
        self._tmp.cleanup()

    def _seed_opp(self, opp_id: str, *, paths: list[str], roi: float = 10.0, status: str = "open") -> None:
        now = utc_now_iso()
        with self.db.transaction() as conn:
            conn.execute(
                """
                INSERT INTO kaizen_opportunities (
                    id, project_slug, axis, playbook_key, category, title, description,
                    target_paths_json, evidence_json, expected_gain_pct, estimated_tokens,
                    roi_score, status, fingerprint, created_at, updated_at
                ) VALUES (?, 'sample', 'energy', 'energy-architecture-hardener', 'reliability_fix',
                          ?, 'desc', ?, '{}', 5.0, 1000, ?, ?, ?, ?, ?)
                """,
                (opp_id, f"Task {opp_id}", json.dumps(paths), roi, status, f"fp_{opp_id}", now, now),
            )

    def _seed_exported_cycle(
        self,
        cycle_id: str,
        opp_id: str,
        branch: str,
        touched_paths: list[str],
        *,
        approval_status: str = "awaiting_merge_approval",
    ) -> None:
        now = utc_now_iso()
        guard_json = json.dumps({"ok": True, "touched_paths": touched_paths})
        with self.db.transaction() as conn:
            conn.execute(
                """
                INSERT INTO kaizen_cycles (
                    id, project_slug, opportunity_id, axis, playbook_key, merge_policy,
                    status, exported_branch, approval_status, immutable_guard_json,
                    summary, started_at, finished_at, created_at
                ) VALUES (?, 'sample', ?, 'energy', 'energy-architecture-hardener', 'auto_branch',
                          'exported', ?, ?, ?, 'Exported branch', ?, ?, ?)
                """,
                (cycle_id, opp_id, branch, approval_status, guard_json, now, now, now),
            )

    def _factory_auto(self, h1, *, during_review=None):
        d = self.director
        if _inside_benchmark_sandbox():
            # macOS forbids nesting. Only run the fixture inside the outer offline sandbox.
            def fixture_command(argv, *, execution_cwd, scratch_dir, **kwargs):
                self.assertTrue(Path(execution_cwd).resolve().is_relative_to(self.root))
                return argv, Path(scratch_dir)
            self.enterContext(mock.patch("control_plane.sandbox.wrap_cmd_in_seatbelt", fixture_command))
        (self.proj / "test_smoke.py").write_text(
            "import unittest\nfrom src.wip import WIP\nclass Smoke(unittest.TestCase):\n"
            "    def test_clean_base(self): self.assertEqual(WIP, 1)\n"
        )
        run_git(self.proj, ["add", "test_smoke.py"])
        run_git(self.proj, ["commit", "-m", "smoke test", "--", "test_smoke.py"])
        d.set_director_config(enabled=True, focus_mode="factory_only")
        d.upsert_profile("factory", {"enabled": True, "merge_policy": "auto_merge_main",
                                     "verify_command": "python3 -m unittest discover"})
        self._seed_opp("auto", paths=["src/clean.py"])
        with self.db.transaction() as conn:
            conn.execute("UPDATE kaizen_opportunities SET project_slug='factory', category='factory_reliability_fix'")
        for aid in ("agy_local", "codex_local"):
            self.db.upsert_adapter_capability(
                aid, cli_version="1", binary_path="/mock/" + aid, supports_streaming=True,
                supports_cancellation=True, supports_native_resume=True, supports_readonly=True,
                supports_structured_out=True, supports_usage_metrics=True, verification_status="verified",
                production_enabled=True, verification_report={"ok": True},
            )

        checkouts = []

        def build(wt, *args):
            checkouts.append(wt)
            self.assertNotEqual(wt, self.proj)
            self.assertEqual((wt / "src/wip.py").read_text(), "WIP = 1\n")
            self.assertFalse((wt / "draft.py").exists())
            (wt / "src/clean.py").write_text("CLEAN = 2\n")
            return {"ok": True, "tokens_used": 100}

        def review(**kw):
            if during_review:
                during_review(checkouts[-1])
            return {"passed": True, "approved": True, "score_pct": 100, "votes": []}

        d._deploy_fn = mock.Mock()
        d._push_fn = mock.Mock()
        signals = {"candidate_count": 0, "signal_digest": {}, "opportunities": []}
        with mock.patch.object(d, "refresh_factory_self_signals", return_value=signals), \
                mock.patch("control_plane.autonomous_director._sync_live_overlay_to_worktree",
                           side_effect=AssertionError("auto must not copy chat edits")):
            result = d.run_cycle(
                "factory", force_resource=True, opportunity_id="auto", executor_fn=build,
                pre_critic_invoke_fn=lambda **kw: {
                    "ok": True, "gateway": "codex_local", "model": "gpt-6.3-astra",
                    "parsed": {"decision": "proceed", "risk_level": "low", "analysis": "OK", "guardrails": []},
                },
                council_fn=review, post_merge_verify_fn=h1,
            )
        d._deploy_fn.assert_not_called()
        d._push_fn.assert_not_called()
        self.assertFalse(d.deploy_coord.is_draining())
        self.assertEqual(d.list_pending_merge_approvals("factory"), [])
        self.assertEqual(run_git(self.proj, ["branch", "--list", "sf/*", "kaizen/*"]).stdout, "")
        return result

    def test_factory_auto_preserves_unrelated_staged_unstaged_and_untracked_work(self):
        wip = self.proj / "src/wip.py"
        wip.write_text("WIP = 2\n")
        run_git(self.proj, ["add", "src/wip.py"])
        wip.write_text("WIP = 3\n")
        (self.proj / "draft.py").write_text("unfinished(\n")

        def verify(wt, profile):
            self.assertNotEqual(wt, self.proj)
            self.assertEqual((wt / "src/clean.py").read_text(), "CLEAN = 2\n")
            self.assertEqual((self.proj / "src/clean.py").read_text(), "CLEAN = 1\n")
            self.assertEqual((wt / "src/wip.py").read_text(), "WIP = 1\n")
            self.assertFalse((wt / "draft.py").exists())
            return {"ok": True}

        result = self._factory_auto(verify)
        self.assertTrue(result.get("merged"), result.get("cycle", {}).get("summary") or result.get("reason"))
        self.assertFalse(result["auto_deploy_queued"])
        self.assertEqual(run_git(self.proj, ["show", "HEAD:src/wip.py"]).stdout, "WIP = 1\n")
        self.assertEqual(run_git(self.proj, ["show", ":src/wip.py"]).stdout, "WIP = 2\n")
        self.assertEqual(wip.read_text(), "WIP = 3\n")
        self.assertEqual((self.proj / "src/clean.py").read_text(), "CLEAN = 2\n")
        self.assertEqual((self.proj / "draft.py").read_text(), "unfinished(\n")
        self.assertTrue(Path(result["cycle"]["distilled_note_path"]).is_relative_to(self.guard.config.runs_log_dir))

    def test_factory_auto_h1_failure_preserves_concurrent_edits(self):
        head = []
        def fail(wt, profile):
            head.append(run_git(self.proj, ["rev-parse", "HEAD"]).stdout)
            self.assertEqual((self.proj / "src/clean.py").read_text(), "CLEAN = 1\n")
            (self.proj / "src/clean.py").write_text("CHAT = 1\n")
            return {"ok": False, "returncode": 1}
        result = self._factory_auto(fail)
        self.assertTrue(result.get("rolled_back"), result.get("cycle", {}).get("summary"))
        self.assertEqual(run_git(self.proj, ["rev-parse", "HEAD"]).stdout, head[0])
        self.assertEqual((self.proj / "src/clean.py").read_text(), "CHAT = 1\n")

    def test_factory_auto_requeues_if_chat_edits_target_during_h1(self):
        def edit(wt, profile):
            (self.proj / "src/clean.py").write_text("CHAT = 1\n")
            return {"ok": True}
        result = self._factory_auto(edit)
        self.assertEqual(result["cycle"]["failure_reason"], "lane_collision_deferred")
        self.assertEqual((self.proj / "src/clean.py").read_text(), "CHAT = 1\n")
        with self.db.connection() as conn:
            self.assertEqual(tuple(conn.execute("SELECT status, attempt_count FROM kaizen_opportunities WHERE id='auto'").fetchone()), ("open", 0))

    def test_factory_auto_refuses_branch_switch_at_same_sha(self):
        def switch(wt, profile):
            run_git(self.proj, ["switch", "-c", "chat"])
            return {"ok": True}
        result = self._factory_auto(switch)
        self.assertTrue(result.get("deferred"))
        self.assertEqual(run_git(self.proj, ["branch", "--show-current"]).stdout.strip(), "chat")
        self.assertEqual((self.proj / "src/clean.py").read_text(), "CLEAN = 1\n")

    def test_factory_auto_rechecks_policy_after_h1(self):
        def pause(wt, profile):
            self.director.upsert_profile("factory", {"merge_policy": "auto_branch"})
            return {"ok": True}
        result = self._factory_auto(pause)
        self.assertEqual(result["cycle"]["failure_reason"], "publication_paused")
        self.assertEqual((self.proj / "src/clean.py").read_text(), "CLEAN = 1\n")

    def test_factory_auto_rejects_changes_after_review(self):
        def tamper(wt):
            (wt / "src/clean.py").write_text("CLEAN = 999\n")
        verify = mock.Mock(return_value={"ok": True})
        result = self._factory_auto(verify, during_review=tamper)
        verify.assert_not_called()
        self.assertEqual(result["cycle"]["failure_reason"], "review_tree_changed")
        self.assertEqual((self.proj / "src/clean.py").read_text(), "CLEAN = 1\n")

    def test_factory_auto_integrates_disjoint_commit_before_h1(self):
        def advance(wt):
            (self.proj / "src/hot.py").write_text("VALUE = 77\n")
            run_git(self.proj, ["commit", "-am", "chat improvement"])
        def verify(wt, profile):
            self.assertEqual((wt / "src/hot.py").read_text(), "VALUE = 77\n")
            return {"ok": True}
        result = self._factory_auto(verify, during_review=advance)
        self.assertTrue(result.get("merged"), result["cycle"]["summary"])
        self.assertEqual((self.proj / "src/hot.py").read_text(), "VALUE = 77\n")
        self.assertEqual((self.proj / "src/clean.py").read_text(), "CLEAN = 2\n")

    def test_factory_auto_does_not_publish_if_head_moves_during_h1(self):
        def advance(wt, profile):
            (self.proj / "src/hot.py").write_text("VALUE = 77\n")
            run_git(self.proj, ["commit", "-am", "chat improvement"])
            return {"ok": True}
        result = self._factory_auto(advance)
        self.assertTrue(result.get("deferred"))
        self.assertEqual((self.proj / "src/hot.py").read_text(), "VALUE = 77\n")
        self.assertEqual((self.proj / "src/clean.py").read_text(), "CLEAN = 1\n")

    def test_factory_auto_discovers_independent_work_when_queue_is_blocked(self):
        d = self.director
        d.sf_root = self.proj
        d.upsert_profile("factory", {"enabled": True, "merge_policy": "auto_merge_main"})
        for n in range(3):
            self._seed_opp(str(n), paths=["src/wip.py"])
        with self.db.transaction() as conn:
            conn.execute("UPDATE kaizen_opportunities SET project_slug='factory'")
        profile = d.get_or_create_profile("factory")
        self.assertFalse(d._factory_audit_has_capacity(profile))
        (self.proj / "src/wip.py").write_text("WIP = 2\n")
        (self.proj / "draft.py").write_text("private draft")
        self.assertTrue(d._factory_audit_has_capacity(profile))
        self.assertFalse(d._factory_audit_has_capacity({"merge_policy": "auto_branch"}))
        def inspect(root, digest, **kw):
            self.assertNotEqual(root, self.proj)
            self.assertEqual((root / "src/wip.py").read_text(), "WIP = 1\n")
            self.assertFalse((root / "draft.py").exists())
            self.assertIn("src/wip.py", kw["mission_goal"])
            self.assertNotIn("draft.py", kw["mission_goal"])
            self.assertEqual([g["adapter_id"] for g in kw["verified_gateways"]], ["agy_local", "custom_api_9router"])
            return {"ok": True}
        available = [{"adapter_id": a} for a in ("agy_local", "codex_local", "custom_api_9router")]
        with (mock.patch.object(d, "_list_verified_gateways", return_value=available),
              mock.patch.object(d, "_is_critic_gateway_cooled_down",
                                side_effect=lambda gw, **kw: gw == "codex_local" and kw.get("use_live_quota_probe")),
              mock.patch("control_plane.autonomous_director.run_factory_multi_agent_self_audit", side_effect=inspect) as audit):
            d.run_factory_self_audit(factory_signals={"signal_digest": {}})
            audit.assert_called_once()
            self.assertFalse(audit.call_args.args[0].exists())

    def test_01_exported_branch_locks_overlapping_target_paths(self) -> None:
        self._seed_opp("opp_staged", paths=["src/hot.py"], roi=20.0, status="cooldown")
        self._seed_exported_cycle("cyc_staged", "opp_staged", "kaizen/energy-staged", ["src/hot.py"])
        self._seed_opp("opp_hot_dup", paths=["src/hot.py"], roi=50.0, status="open")
        self._seed_opp("opp_clean", paths=["src/clean.py"], roi=5.0, status="open")

        self.assertIn("src/hot.py", self.director._sibling_locked_paths("sample"))

        # High-ROI overlapping opportunity is skipped in favor of clean disjoint opportunity
        claimed, reason = self.director._claim_next_opportunity("sample", cycle_id="cyc_next_1")
        self.assertEqual(reason, "")
        self.assertIsNotNone(claimed)
        self.assertEqual(claimed["id"], "opp_clean")

        # Mark clean task merged so only overlapping hot task remains open
        with self.db.transaction() as conn:
            conn.execute("UPDATE kaizen_opportunities SET status = 'merged' WHERE id = 'opp_clean'")

        claimed2, reason2 = self.director._claim_next_opportunity("sample", cycle_id="cyc_next_2")
        self.assertIsNone(claimed2)
        self.assertEqual(reason2, "target_paths_overlap_exported")

    def test_02_dirty_live_repo_paths_locked_during_auto_scheduling(self) -> None:
        # Modify src/wip.py uncommitted on live main
        (self.proj / "src" / "wip.py").write_text("WIP = 2  # human editing\n", encoding="utf-8")
        self._seed_opp("opp_wip", paths=["src/wip.py"], roi=99.0, status="open")
        self._seed_opp("opp_clean", paths=["src/clean.py"], roi=10.0, status="open")

        # Auto-scheduling skips dirty src/wip.py and selects clean src/clean.py
        claimed, reason = self.director._claim_next_opportunity("sample", cycle_id="cyc_d1")
        self.assertEqual(reason, "")
        self.assertIsNotNone(claimed)
        self.assertEqual(claimed["id"], "opp_clean")

        with self.db.transaction() as conn:
            conn.execute("UPDATE kaizen_opportunities SET status = 'merged' WHERE id = 'opp_clean'")

        # When only dirty-file task remains, auto-scheduling defers cleanly instead of risking overlay drift
        claimed2, reason2 = self.director._claim_next_opportunity("sample", cycle_id="cyc_d2")
        self.assertIsNone(claimed2)
        self.assertEqual(reason2, "target_paths_dirty_in_live_repo")

        # Explicit opportunity_id claim still works for manual/targeted invocations
        explicit, reason_exp = self.director._claim_next_opportunity(
            "sample", cycle_id="cyc_d3", opportunity_id="opp_wip"
        )
        self.assertEqual(reason_exp, "")
        self.assertIsNotNone(explicit)
        self.assertEqual(explicit["id"], "opp_wip")

    def test_factory_skips_blocked_phase_then_resumes_it_without_moving_cutoff(self) -> None:
        d = self.director
        wip = self.proj / "src/wip.py"
        wip.write_text("WIP = 2\n")
        self._seed_opp("meta", paths=["src/wip.py"])
        self._seed_opp("core", paths=["src/clean.py"])
        with self.db.transaction() as conn:
            conn.execute("UPDATE kaizen_opportunities SET project_slug='factory'")
            conn.execute("UPDATE kaizen_opportunities SET category='factory_kaizen_meta_upgrade' WHERE id='meta'")
            blocked = {}
            planned, reason = d._plan_opportunities(conn, "factory", 4, set(), blocked=blocked)
            self.assertEqual(blocked, {"meta": "target_paths_dirty_in_live_repo"})
            self.assertEqual(([r["id"] for r in planned], reason), (["core"], ""))
            cutoff = d._factory_phase(conn)[0]
        self._seed_opp("later", paths=["src/shared.py"], roi=100)
        with self.db.transaction() as conn:
            conn.execute("UPDATE kaizen_opportunities SET project_slug='factory' WHERE id='later'")
        self.assertEqual(d._claim_next_opportunity("factory", cycle_id="one")[0]["id"], "core")
        self.assertIsNone(d._claim_next_opportunity("factory", cycle_id="wait")[0])
        d._set_opportunity_state("core", status="merged", cycle_id="one")
        self.assertEqual(d._claim_next_opportunity("factory", cycle_id="two")[0]["id"], "later")
        with self.db.connection() as conn:
            self.assertEqual(d._factory_phase(conn)[0], cutoff)
            self.assertEqual(tuple(conn.execute("SELECT status, attempt_count FROM kaizen_opportunities WHERE id='meta'").fetchone()), ("open", 0))
        wip.write_text("WIP = 1\n")
        self.assertEqual(d._claim_next_opportunity("factory", cycle_id="three")[0]["id"], "meta")

    def test_factory_skips_export_locked_retry_but_keeps_lock(self) -> None:
        self._seed_opp("retry", paths=["src/hot.py"])
        self._seed_opp("new", paths=["src/clean.py"])
        self._seed_exported_cycle("previous", "retry", "", [])
        self._seed_opp("staged", paths=["src/hot.py"], status="cooldown")
        self._seed_exported_cycle("pending", "staged", "kaizen/pending", ["src/hot.py"])
        with self.db.transaction() as conn:
            conn.execute("UPDATE kaizen_opportunities SET project_slug='factory'")
            conn.execute("UPDATE kaizen_cycles SET project_slug='factory'")
            conn.execute("UPDATE kaizen_cycles SET status='failed' WHERE id='previous'")
            conn.execute("UPDATE kaizen_opportunities SET last_cycle_id='previous', attempt_count=1 WHERE id='retry'")
        self.assertEqual(self.director._claim_next_opportunity("factory", cycle_id="clean")[0]["id"], "new")
        self.assertEqual(self.director._claim_next_opportunity("factory", cycle_id="blocked"), (None, "target_paths_overlap_exported"))

    def test_03_batch_merge_quarantines_conflict_and_merges_clean_sibling(self) -> None:
        base_sha = run_git(self.proj, ["rev-parse", "HEAD"]).stdout.strip()

        # Create overlay branch A (clean change on src/clean.py)
        run_git(self.proj, ["checkout", "-b", "kaizen/energy-clean111", base_sha])
        run_git(self.proj, ["commit", "--allow-empty", "-m", f"{_OVERLAY_COMMIT_PREFIX} clean"])
        (self.proj / "src" / "clean.py").write_text("CLEAN = 2\n", encoding="utf-8")
        run_git(self.proj, ["add", "src/clean.py"])
        run_git(self.proj, ["commit", "-m", "kaizen(energy): clean update"])

        # Create overlay branch B (conflicting change on src/shared.py)
        run_git(self.proj, ["checkout", "-b", "kaizen/space-conf222", base_sha])
        run_git(self.proj, ["commit", "--allow-empty", "-m", f"{_OVERLAY_COMMIT_PREFIX} conflict"])
        (self.proj / "src" / "shared.py").write_text("LINE = 'from_kaizen_branch'\n", encoding="utf-8")
        run_git(self.proj, ["add", "src/shared.py"])
        run_git(self.proj, ["commit", "-m", "kaizen(space): conflicting update"])

        # Advance main independently on the exact same line of src/shared.py
        run_git(self.proj, ["checkout", "main"])
        (self.proj / "src" / "shared.py").write_text("LINE = 'from_newer_main'\n", encoding="utf-8")
        run_git(self.proj, ["add", "src/shared.py"])
        run_git(self.proj, ["commit", "-m", "feat: newer main edit"])

        self._seed_opp("opp_a", paths=["src/clean.py"], status="cooldown")
        self._seed_opp("opp_b", paths=["src/shared.py"], status="cooldown")
        self._seed_exported_cycle("cyc_a", "opp_a", "kaizen/energy-clean111", ["src/clean.py"])
        self._seed_exported_cycle("cyc_b", "opp_b", "kaizen/space-conf222", ["src/shared.py"])

        res = self.director.batch_merge_pending_cycles(
            "sample",
            approved_by="operator",
            post_merge_verify_fn=lambda _root, _prof: {"ok": True, "returncode": 0, "output": "OK"},
        )
        self.assertTrue(res["ok"])
        self.assertEqual(res["merged_count"], 1)
        self.assertEqual(res["merged_cycle_ids"], ["cyc_a"])
        self.assertEqual(len(res["skipped_conflicts"]), 1)
        self.assertEqual(res["skipped_conflicts"][0]["cycle_id"], "cyc_b")
        self.assertTrue(res["skipped_conflicts"][0]["conflict"])
        self.assertIn("src/shared.py", res["skipped_conflicts"][0]["conflict_files"])

        # Repo is clean and main has Branch A's change while keeping main's newer src/shared.py
        self.assertFalse((self.proj / ".git" / "CHERRY_PICK_HEAD").exists())
        self.assertEqual((self.proj / "src" / "clean.py").read_text(encoding="utf-8"), "CLEAN = 2\n")
        self.assertEqual((self.proj / "src" / "shared.py").read_text(encoding="utf-8"), "LINE = 'from_newer_main'\n")

        # Conflicted cycle is quarantined out of pending Merge tổng queue
        cyc_b = self.director.get_cycle_detail("cyc_b")
        self.assertIsNotNone(cyc_b)
        self.assertEqual(cyc_b["status"], "exported")
        self.assertEqual(cyc_b["approval_status"], "merge_conflict")
        self.assertEqual(cyc_b["failure_reason"], "merge_conflict")
        self.assertIn("src/shared.py", cyc_b["summary"])

        sync = self.director.get_git_sync_status("sample")
        self.assertEqual(sync["pending_exported_count"], 0)
        self.assertEqual(sync["conflict_exported_count"], 1)

        # Requeue must remain runnable even if the export consumed the final attempt.
        with self.db.transaction() as conn:
            conn.execute("UPDATE kaizen_opportunities SET attempt_count = ?, last_cycle_id = 'cyc_b' WHERE id = 'opp_b'",
                         (_MAX_OPPORTUNITY_ATTEMPTS,))
        # Requeue retires stale branch and reopens opp_b cleanly on fresh HEAD
        from control_plane.kaizen_governance import actor_from_auth_ctx
        rq = self.director.requeue_conflict_cycle("cyc_b", actor_ctx=actor_from_auth_ctx({"authenticated": True, "method": "session", "principal": "session:dashboard_ui"}))
        self.assertTrue(rq["ok"] and rq["requeued"] and rq["opportunity_reopened"])
        self.assertEqual(rq["cycle"]["status"], "deferred")
        self.assertEqual(rq["cycle"]["approval_status"], "requeued_after_conflict")

        br_chk = run_git(self.proj, ["rev-parse", "--verify", "kaizen/space-conf222"])
        self.assertNotEqual(br_chk.returncode, 0, "Stale conflicted branch must be deleted on requeue")

        sync2 = self.director.get_git_sync_status("sample")
        self.assertEqual(sync2["conflict_exported_count"], 0)

        claimed_again, reason_again = self.director._claim_next_opportunity("sample", cycle_id="cyc_b_retry")
        self.assertEqual(reason_again, "")
        self.assertIsNotNone(claimed_again)
        self.assertEqual(claimed_again["id"], "opp_b")

    def test_04_reject_dismisses_merge_conflict_cycle(self) -> None:
        base_sha = run_git(self.proj, ["rev-parse", "HEAD"]).stdout.strip()
        run_git(self.proj, ["branch", "kaizen/space-stale999", base_sha])
        self._seed_opp("opp_stale", paths=["src/shared.py"], status="cooldown")
        self._seed_exported_cycle(
            "cyc_stale",
            "opp_stale",
            "kaizen/space-stale999",
            ["src/shared.py"],
            approval_status="merge_conflict",
        )

        from control_plane.kaizen_governance import actor_from_auth_ctx
        rej = self.director.reject_merge_cycle("cyc_stale", actor_ctx=actor_from_auth_ctx({"authenticated": True, "method": "session", "principal": "session:dashboard_ui"}), reason="Superseded")
        self.assertTrue(rej["ok"] and rej["rejected"])
        self.assertEqual(rej["cycle"]["status"], "discarded")
        self.assertEqual(rej["cycle"]["approval_status"], "rejected")
        sync = self.director.get_git_sync_status("sample")
        self.assertEqual(sync["conflict_exported_count"], 0)

    def test_05_approve_conflict_quarantine_and_http_requeue_route(self) -> None:
        from routes.control_plane import handle_control_plane_post  # noqa: E402

        base_sha = run_git(self.proj, ["rev-parse", "HEAD"]).stdout.strip()
        run_git(self.proj, ["checkout", "-b", "kaizen/energy-apprconf", base_sha])
        run_git(self.proj, ["commit", "--allow-empty", "-m", f"{_OVERLAY_COMMIT_PREFIX} appr"])
        (self.proj / "src" / "shared.py").write_text("LINE = 'branch_side'\n", encoding="utf-8")
        run_git(self.proj, ["add", "src/shared.py"])
        run_git(self.proj, ["commit", "-m", "kaizen(energy): conflicting edit"])
        run_git(self.proj, ["checkout", "main"])
        (self.proj / "src" / "shared.py").write_text("LINE = 'main_side'\n", encoding="utf-8")
        run_git(self.proj, ["add", "src/shared.py"])
        run_git(self.proj, ["commit", "-m", "feat: main edit"])

        self._seed_opp("opp_appr", paths=["src/shared.py"], status="cooldown")
        self._seed_exported_cycle("cyc_appr", "opp_appr", "kaizen/energy-apprconf", ["src/shared.py"])

        from control_plane.kaizen_governance import actor_from_auth_ctx
        with mock.patch("control_plane.autonomous_director.run_git", wraps=run_git) as calls:
            appr = self.director.approve_merge_cycle("cyc_appr", actor_ctx=actor_from_auth_ctx({"authenticated": True, "method": "session", "principal": "session:operator"}), push_main=False)
        self.assertFalse(any("cherry-pick" in c.args[1] for c in calls.call_args_list),
                         "A predictable overlay conflict must never touch the live index")
        self.assertFalse(appr["ok"])
        self.assertTrue(appr.get("conflict"))
        self.assertIn("src/shared.py", appr.get("conflict_files") or [])
        cyc_after = self.director.get_cycle_detail("cyc_appr")
        self.assertEqual(cyc_after["approval_status"], "merge_conflict")

        # Exercise real HTTP route POST /api/kaizen/cycles/<id>/requeue
        captured: dict = {}

        class _FakeCP:
            def __init__(self, kaizen):
                self.kaizen = kaizen

            def ensure_initialized(self):
                return None

        class _FakeHandler:
            def __init__(self, kaizen):
                self._cp_inst = _FakeCP(kaizen)

            def _cp(self):
                return self._cp_inst

            def _authenticate_request(self):
                return {"authenticated": True, "method": "session", "principal": "session:dashboard_ui"}

            def _json_response(self, payload, status=200):
                captured["status"] = status
                captured["payload"] = payload

        handled = handle_control_plane_post(
            _FakeHandler(self.director),
            "/api/kaizen/cycles/cyc_appr/requeue",
            {"requested_by": "dashboard_ui"},
            None,
        )
        self.assertTrue(handled)
        self.assertEqual(captured["status"], 200)
        self.assertTrue(captured["payload"]["ok"])
        self.assertTrue(captured["payload"]["requeued"])
        self.assertTrue(captured["payload"]["opportunity_reopened"])

    def test_06_rename_locks_original_and_new_path(self) -> None:
        run_git(self.proj, ["mv", "src/hot.py", "src/renamed.py"])
        self._seed_opp("old", paths=["src/hot.py"])
        self._seed_opp("new", paths=["src/renamed.py"])
        claimed, reason = self.director._claim_next_opportunity("sample", cycle_id="rename")
        self.assertIsNone(claimed)
        self.assertEqual(reason, "target_paths_dirty_in_live_repo")

    def test_07_unknown_status_does_not_dispatch(self) -> None:
        self._seed_opp("edit", paths=["src/clean.py"])
        with mock.patch("control_plane.autonomous_director._live_repo_dirty_paths",
                        return_value=["<git-status-failed>"]):
            claimed, reason = self.director._claim_next_opportunity("sample", cycle_id="unknown")
        self.assertIsNone(claimed)
        self.assertEqual(reason, "git_status_unavailable")

    def test_recent_observation_prevents_repeating_checks_on_old_frontier(self) -> None:
        d = self.director
        def save(trigger, sha, failed=0):
            return d._save_snapshot(
                project_slug="sample", metrics={"git_sha": sha, "test_failed": failed, "test_passed": 2},
                details={}, trigger_kind=trigger, promote_frontier=trigger == "baseline",
            )
        original = save("baseline", "v1")
        with self.db.transaction() as conn:
            conn.execute("UPDATE kaizen_snapshots SET created_at='2000-01-01T00:00:00Z'")
        save("candidate", "v1")
        save("observe", "other")
        frontier = d.get_frontier_snapshot("sample")
        self.assertTrue(d._observation_due("sample", frontier))
        save("observe", "v1")
        self.assertFalse(d._observation_due("sample", frontier))
        self.assertEqual(d.get_frontier_snapshot("sample")["id"], original["id"])

    def test_refused_snapshot_releases_claim_before_execution(self) -> None:
        self.director.observe_project("sample", run_checks=False, write_symbol_index=False)
        self._seed_opp("edit", paths=["src/clean.py"])
        (self.proj / "src/wip.py").write_text("WIP = 2\n")
        hook = self.proj / ".git/hooks/pre-commit"
        hook.write_text("#!/bin/sh\nexit 1\n")
        hook.chmod(0o755)
        executor = mock.Mock(return_value={"ok": False, "error": "unexpected execution"})
        result = self.director.run_cycle(
            "sample", opportunity_id="edit", bypass_kill_switch=True, force_resource=True, executor_fn=executor,
        )
        self.assertEqual(result.get("reason"), "overlay_snapshot_failed")
        executor.assert_not_called()
        with self.db.connection() as conn:
            row = conn.execute("SELECT status, attempt_count, last_cycle_id FROM kaizen_opportunities WHERE id='edit'").fetchone()
            self.assertEqual(tuple(row), ("open", 0, ""))
        self.assertEqual((self.proj / "src/wip.py").read_text(), "WIP = 2\n")

    def _integrate_after_review(self, policy: str) -> dict:
        base = run_git(self.proj, ["rev-parse", "HEAD"]).stdout.strip()
        wt = self.root / "review"
        self.assertEqual(run_git(self.proj, ["worktree", "add", "-b", "review", str(wt), base]).returncode, 0)
        (wt / "src/shared.py").write_text("LINE = 'worker'\n")
        self._seed_opp("review", paths=["src/clean.py"])
        opp, _ = self.director._claim_next_opportunity("sample", cycle_id="cyc_review")
        self.assertIsNotNone(opp)
        now = utc_now_iso()
        with self.db.transaction() as conn:
            conn.execute("""INSERT INTO kaizen_cycles
                (id, project_slug, opportunity_id, axis, playbook_key, status, started_at, created_at)
                VALUES ('cyc_review', 'sample', 'review', 'energy', 'energy-architecture-hardener',
                        'running', ?, ?)""", (now, now))
        if policy == "auto_merge_main":
            (self.proj / "src/shared.py").write_text("LINE = 'new main'\n")
            run_git(self.proj, ["commit", "-am", "main advanced during review"])
        else:
            self._seed_opp("other", paths=["src/hot.py"], status="cooldown")
            self._seed_exported_cycle("other_cycle", "other", "kaizen/energy-other", ["src/shared.py"])
        with mock.patch("control_plane.autonomous_director.run_git", wraps=run_git) as calls:
            result = self.director._integrate_verified_worktree(
                cycle_id="cyc_review", project_slug="sample", git_root=self.proj,
                wt_path=wt, base_sha=base, wt_branch="review", opp=opp,
                profile={"merge_policy": policy}, cand_snap={"id": "candidate"},
                cand_metrics={}, cand_details={}, imm_guard={"ok": True, "touched_paths": ["src/shared.py"]},
                pareto_verdict={}, council_verdict={}, tokens_used=0, t0=time.monotonic(),
            )
        self.assertFalse(any("merge" in c.args[1] or "cherry-pick" in c.args[1] for c in calls.call_args_list))
        self.assertEqual(run_git(self.proj, ["status", "--porcelain"]).stdout, "")
        self.assertTrue(result.get("deferred"), result)
        return result

    def test_08_sibling_exported_during_review_blocks_second_export(self) -> None:
        result = self._integrate_after_review("auto_branch")
        self.assertEqual(result["cycle"]["failure_reason"], "lane_collision_deferred")
        self.assertEqual(run_git(self.proj, ["branch", "--list", "kaizen/*"]).stdout, "")
        # The builder also touched a file outside the original target. Don't spin on retries.
        claimed, reason = self.director._claim_next_opportunity("sample", cycle_id="retry")
        self.assertIsNone(claimed)
        self.assertEqual(reason, "target_paths_overlap_exported")

    def test_09_direct_merge_preflights_new_head_and_defers_cleanly(self) -> None:
        result = self._integrate_after_review("auto_merge_main")
        self.assertEqual(result["cycle"]["failure_reason"], "merge_conflict_deferred")
        self.assertEqual((self.proj / "src/shared.py").read_text(), "LINE = 'new main'\n")
        again, _ = self.director._claim_next_opportunity("sample", cycle_id="retry")
        self.assertEqual(again["id"], "review")

    def test_10_requeue_rejects_clean_pending_branch(self) -> None:
        branch = "kaizen/energy-waiting"
        run_git(self.proj, ["branch", branch, "HEAD"])
        self._seed_opp("pending", paths=["src/hot.py"], status="cooldown")
        self._seed_exported_cycle("waiting", "pending", branch, ["src/hot.py"])
        from control_plane.kaizen_governance import actor_from_auth_ctx
        with self.assertRaises(ValueError):
            self.director.requeue_conflict_cycle("waiting", actor_ctx=actor_from_auth_ctx({"authenticated": True, "method": "session", "principal": "session:operator"}))
        self.assertEqual(run_git(self.proj, ["rev-parse", "--verify", branch]).returncode, 0)

    def test_11_applied_overlay_is_idempotent(self) -> None:
        branch = "kaizen/energy-replay"
        run_git(self.proj, ["checkout", "-b", branch])
        (self.proj / "src/wip.py").write_text("WIP = 99\n")
        run_git(self.proj, ["commit", "-am", f"{_OVERLAY_COMMIT_PREFIX} snapshot"])
        (self.proj / "src/clean.py").write_text("CLEAN = 2\n")
        run_git(self.proj, ["commit", "-am", "approved work"])
        run_git(self.proj, ["checkout", "main"])
        first = self.director._apply_single_exported_branch(self.proj, branch)
        self.assertTrue(first["ok"])
        before = run_git(self.proj, ["rev-parse", "HEAD"]).stdout
        replay = self.director._apply_single_exported_branch(self.proj, branch)
        self.assertTrue(replay["ok"] and replay["already_merged"])
        self.assertEqual(run_git(self.proj, ["rev-parse", "HEAD"]).stdout, before)
        self.assertEqual((self.proj / "src/wip.py").read_text(), "WIP = 1\n")
        self.assertEqual((self.proj / "src/clean.py").read_text(), "CLEAN = 2\n")

    def test_12_main_advances_during_preview(self) -> None:
        branch = "kaizen/energy-late"
        run_git(self.proj, ["checkout", "-b", branch])
        (self.proj / "src/clean.py").write_text("CLEAN = 2\n")
        run_git(self.proj, ["commit", "-am", "approved work"])
        run_git(self.proj, ["checkout", "main"])

        def advance_main(repo, args, **kwargs):
            res = run_git(repo, args, **kwargs)
            if args[0] == "merge-tree":
                (repo / "src/clean.py").write_text("CLEAN = 3\n")
                run_git(repo, ["commit", "-am", "concurrent edit"])
            return res

        with mock.patch("control_plane.autonomous_director.run_git", side_effect=advance_main) as calls:
            result = self.director._apply_single_exported_branch(self.proj, branch)
        self.assertFalse(result["ok"] or result["conflict"])
        self.assertFalse(any("merge" in c.args[1] for c in calls.call_args_list))
        self.assertEqual((self.proj / "src/clean.py").read_text(), "CLEAN = 3\n")

    def test_13_batch_merge_clean_worktree_preserves_unrelated_wip_even_with_h1_rollback(self) -> None:
        base_sha = run_git(self.proj, ["rev-parse", "HEAD"]).stdout.strip()

        # Overlay branch A: valid edit on src/clean.py
        run_git(self.proj, ["checkout", "-b", "kaizen/energy-goodwip", base_sha])
        (self.proj / "src/wip.py").write_text("WIP = 'ephemeral_overlay'\n", encoding="utf-8")
        run_git(self.proj, ["commit", "-am", f"{_OVERLAY_COMMIT_PREFIX} goodwip"])
        (self.proj / "src/clean.py").write_text("CLEAN = 42\n", encoding="utf-8")
        run_git(self.proj, ["commit", "-am", "kaizen(energy): update clean.py"])

        # Normal branch B: failing H1 edit on src/shared.py
        run_git(self.proj, ["checkout", "-b", "kaizen/time-badh1", base_sha])
        (self.proj / "src/shared.py").write_text("LINE = 'FAIL_H1'\n", encoding="utf-8")
        run_git(self.proj, ["commit", "-am", "kaizen(time): bad h1 edit"])
        run_git(self.proj, ["checkout", "main"])

        self._seed_opp("opp_goodwip", paths=["src/clean.py"], status="cooldown")
        self._seed_opp("opp_badh1", paths=["src/shared.py"], status="cooldown")
        self._seed_exported_cycle("cyc_goodwip", "opp_goodwip", "kaizen/energy-goodwip", ["src/clean.py"])
        self._seed_exported_cycle("cyc_badh1", "opp_badh1", "kaizen/time-badh1", ["src/shared.py"])

        # Create 3 unrelated WIP states in live repo: unstaged tracked, staged tracked, and untracked
        (self.proj / "src/wip.py").write_text("WIP = 'human_unstaged'\n", encoding="utf-8")
        (self.proj / "src/hot.py").write_text("VALUE = 'human_staged'\n", encoding="utf-8")
        run_git(self.proj, ["add", "src/hot.py"])
        (self.proj / "notes_wip.txt").write_text("keep me untouched\n", encoding="utf-8")

        sync_before = self.director.get_git_sync_status("sample")
        self.assertEqual(sync_before["dirty_count"], 3)
        self.assertEqual(sync_before["blocking_dirty_count"], 0)
        self.assertEqual(sync_before["blocking_dirty_paths"], [])

        def selective_h1(wt_root: Path, _prof: dict) -> dict:
            # Verify H1 runs inside a clean worktree (without human's live WIP edits!)
            self.assertFalse((wt_root / "notes_wip.txt").exists())
            self.assertEqual((wt_root / "src/wip.py").read_text(encoding="utf-8"), "WIP = 1\n")
            if "FAIL_H1" in (wt_root / "src/shared.py").read_text(encoding="utf-8"):
                return {"ok": False, "returncode": 1, "output": "simulated H1 failure on shared.py"}
            return {"ok": True, "returncode": 0, "output": "OK"}

        res = self.director.batch_merge_pending_cycles(
            "sample",
            approved_by="operator",
            post_merge_verify_fn=selective_h1,
        )
        self.assertTrue(res["ok"], f"Expected clean worktree merge to succeed with unrelated WIP: {res}")
        self.assertEqual(res["merged_cycle_ids"], ["cyc_goodwip"])
        self.assertEqual(res["rolled_back_cycle_ids"], ["cyc_badh1"])

        # Live repo got good Kaizen edit, never got bad H1 edit, and kept ALL 3 WIP files intact!
        self.assertEqual((self.proj / "src/clean.py").read_text(encoding="utf-8"), "CLEAN = 42\n")
        self.assertEqual((self.proj / "src/shared.py").read_text(encoding="utf-8"), "LINE = 'base'\n")
        self.assertEqual((self.proj / "src/wip.py").read_text(encoding="utf-8"), "WIP = 'human_unstaged'\n")
        self.assertEqual((self.proj / "src/hot.py").read_text(encoding="utf-8"), "VALUE = 'human_staged'\n")
        self.assertEqual((self.proj / "notes_wip.txt").read_text(encoding="utf-8"), "keep me untouched\n")

        # Staged index state on src/hot.py and unstaged state on src/wip.py are preserved, NOT committed!
        porcelain = run_git(self.proj, ["status", "--porcelain"]).stdout
        self.assertIn("M  src/hot.py", porcelain)
        self.assertIn(" M src/wip.py", porcelain)
        self.assertIn("?? notes_wip.txt", porcelain)
        head_files = run_git(self.proj, ["show", "--name-only", "--format=", "HEAD"]).stdout.splitlines()
        self.assertEqual([f for f in head_files if f.strip()], ["src/clean.py"])

        # No leaked temporary worktrees or sf/integrate-* branches
        wt_list = run_git(self.proj, ["worktree", "list", "--porcelain"]).stdout
        self.assertEqual(wt_list.count("worktree "), 1)
        branches = run_git(self.proj, ["branch", "--list", "sf/*"]).stdout.strip()
        self.assertEqual(branches, "")

    def test_14_batch_merge_and_approve_block_overlapping_dirty_file(self) -> None:
        base_sha = run_git(self.proj, ["rev-parse", "HEAD"]).stdout.strip()
        run_git(self.proj, ["checkout", "-b", "kaizen/energy-overlap", base_sha])
        (self.proj / "src/clean.py").write_text("CLEAN = 77\n", encoding="utf-8")
        run_git(self.proj, ["commit", "-am", "kaizen(energy): edit clean.py"])
        run_git(self.proj, ["checkout", "main"])

        self._seed_opp("opp_ov", paths=["src/clean.py"], status="cooldown")
        self._seed_exported_cycle("cyc_ov", "opp_ov", "kaizen/energy-overlap", ["src/clean.py"])

        # Edit BOTH overlapping src/clean.py and unrelated src/wip.py in live repo
        (self.proj / "src/clean.py").write_text("CLEAN = 'human_edit'\n", encoding="utf-8")
        (self.proj / "src/wip.py").write_text("WIP = 'unrelated'\n", encoding="utf-8")

        sync = self.director.get_git_sync_status("sample")
        self.assertEqual(sync["dirty_count"], 2)
        self.assertEqual(sync["blocking_dirty_count"], 1)
        self.assertEqual(sync["blocking_dirty_paths"], ["src/clean.py"])

        bm = self.director.batch_merge_pending_cycles("sample", approved_by="operator")
        self.assertFalse(bm["ok"])
        self.assertEqual(bm.get("blocking_dirty_paths"), ["src/clean.py"])
        self.assertEqual((self.proj / "src/clean.py").read_text(encoding="utf-8"), "CLEAN = 'human_edit'\n")

        from control_plane.kaizen_governance import actor_from_auth_ctx
        appr = self.director.approve_merge_cycle("cyc_ov", actor_ctx=actor_from_auth_ctx({"authenticated": True, "method": "session", "principal": "session:operator"}), push_main=False)
        self.assertFalse(appr["ok"])
        self.assertEqual(appr.get("blocking_dirty_paths"), ["src/clean.py"])
        self.assertEqual((self.proj / "src/clean.py").read_text(encoding="utf-8"), "CLEAN = 'human_edit'\n")

    def test_15_approve_merge_clean_worktree_preserves_unrelated_wip_on_rollback_and_pass(self) -> None:
        base_sha = run_git(self.proj, ["rev-parse", "HEAD"]).stdout.strip()

        run_git(self.proj, ["checkout", "-b", "kaizen/energy-apprbad", base_sha])
        (self.proj / "src/shared.py").write_text("LINE = 'bad_appr'\n", encoding="utf-8")
        run_git(self.proj, ["commit", "-am", "kaizen(energy): bad approve"])

        run_git(self.proj, ["checkout", "-b", "kaizen/energy-apprgood", base_sha])
        (self.proj / "src/clean.py").write_text("CLEAN = 88\n", encoding="utf-8")
        run_git(self.proj, ["commit", "-am", "kaizen(energy): good approve"])
        run_git(self.proj, ["checkout", "main"])

        self._seed_opp("opp_ab", paths=["src/shared.py"], status="cooldown")
        self._seed_opp("opp_ag", paths=["src/clean.py"], status="cooldown")
        self._seed_exported_cycle("cyc_ab", "opp_ab", "kaizen/energy-apprbad", ["src/shared.py"])
        self._seed_exported_cycle("cyc_ag", "opp_ag", "kaizen/energy-apprgood", ["src/clean.py"])

        (self.proj / "src/wip.py").write_text("WIP = 'do_not_clobber'\n", encoding="utf-8")

        # 1) Failing H1 rolls back ONLY inside worktree; live WIP untouched
        from control_plane.kaizen_governance import actor_from_auth_ctx
        _op = actor_from_auth_ctx({"authenticated": True, "method": "session", "principal": "session:operator"})
        r_bad = self.director.approve_merge_cycle(
            "cyc_ab",
            actor_ctx=_op,
            push_main=False,
            post_merge_verify_fn=lambda _wt, _prof: {"ok": False, "returncode": 1, "output": "boom"},
        )
        self.assertTrue(r_bad["ok"] and r_bad.get("rolled_back") and not r_bad.get("merged"))
        self.assertEqual((self.proj / "src/wip.py").read_text(encoding="utf-8"), "WIP = 'do_not_clobber'\n")
        self.assertEqual((self.proj / "src/shared.py").read_text(encoding="utf-8"), "LINE = 'base'\n")

        # 2) Passing H1 fast-forwards live main cleanly; live WIP still untouched & uncommitted
        r_good = self.director.approve_merge_cycle(
            "cyc_ag",
            actor_ctx=_op,
            push_main=False,
            post_merge_verify_fn=lambda _wt, _prof: {"ok": True, "returncode": 0, "output": "OK"},
        )
        self.assertTrue(r_good["ok"] and r_good.get("merged"))
        self.assertEqual((self.proj / "src/clean.py").read_text(encoding="utf-8"), "CLEAN = 88\n")
        self.assertEqual((self.proj / "src/wip.py").read_text(encoding="utf-8"), "WIP = 'do_not_clobber'\n")

    def test_16_no_human_auto_sync_push_reload_conflict_retry_and_boot_label(self) -> None:
        import time
        from control_plane.autonomous_director import AUTO_DEPLOY_MAX_DEFER_SECONDS, AUTO_REQUEUE_MAX_CONFLICTS
        from control_plane.deploy_coordinator import DeployCoordinator

        # 1) Manual safe_reload_cli barrier records sync_target='local' on boot, not 'kaizen'
        barrier = self.root / "barrier.json"
        barrier.write_text(json.dumps({
            "status": "deploying",
            "target_sha": "abc1234",
            "requested_by": "safe_reload_cli",
        }), encoding="utf-8")
        barrier.chmod(0o600)
        dc = DeployCoordinator(barrier_path=barrier)
        dc.clear_on_boot(current_sha="abc1234")
        self.assertEqual(dc.get_status()["last_deployed"]["sync_target"], "local")

        # Set up factory repo with bare origin
        d = self.director
        d.sf_root = self.proj
        (self.proj / "dashboard").mkdir(exist_ok=True)
        (self.proj / "dashboard" / "app.py").write_text("V = 1\n", encoding="utf-8")
        run_git(self.proj, ["add", "dashboard/app.py"])
        run_git(self.proj, ["commit", "-m", "init dashboard"])
        bare = self.root / "origin.git"
        run_git(self.proj, ["init", "--bare", str(bare)])
        run_git(self.proj, ["remote", "add", "origin", str(bare)])
        run_git(self.proj, ["push", "-u", "origin", "main"])
        boot_sha = run_git(self.proj, ["rev-parse", "HEAD"]).stdout.strip()
        d._boot_head_sha = boot_sha
        d.upsert_profile("factory", {"enabled": True, "merge_policy": "auto_merge_main"})
        prof = d.get_or_create_profile("factory")

        deployed: list[dict] = []
        d._deploy_fn = lambda payload: (deployed.append(dict(payload)) or {"ok": True})

        # 2) Non-runtime commit while worker is busy -> auto-pushes origin/main without triggering reload
        (self.proj / "README.md").write_text("docs\n", encoding="utf-8")
        run_git(self.proj, ["add", "README.md"])
        run_git(self.proj, ["commit", "-m", "docs update"])
        docs_sha = run_git(self.proj, ["rev-parse", "HEAD"]).stdout.strip()
        with d._lock:
            d._active_cycle_slots["live_1"] = "kaizen_director:slot:1"
        r_docs = d._maybe_auto_sync_factory(prof)
        self.assertTrue((r_docs.get("git_push") or {}).get("main_pushed"))
        self.assertEqual(run_git(bare, ["rev-parse", "main"]).stdout.strip(), docs_sha)
        self.assertEqual(deployed, [])
        self.assertFalse(d.deploy_coord.is_draining())

        # 3) Runtime Python commit with dirty runtime WIP -> still auto-pushes origin/main, defers reload
        (self.proj / "dashboard" / "app.py").write_text("V = 2\n", encoding="utf-8")
        run_git(self.proj, ["add", "dashboard/app.py"])
        run_git(self.proj, ["commit", "-m", "runtime update"])
        rt_sha = run_git(self.proj, ["rev-parse", "HEAD"]).stdout.strip()
        (self.proj / "dashboard" / "wip_edit.py").write_text("WIP = 1\n", encoding="utf-8")
        with d._lock:
            d._active_cycle_slots.pop("live_1", None)
        r_wip = d._maybe_auto_sync_factory(prof)
        self.assertTrue((r_wip.get("git_push") or {}).get("main_pushed"))
        self.assertEqual(run_git(bare, ["rev-parse", "main"]).stdout.strip(), rt_sha)
        self.assertEqual(r_wip.get("reload_deferred"), "dirty_runtime_wip")
        self.assertEqual(deployed, [])

        # 4) Remove dirty WIP while worker is busy: does NOT drain before max defer, drains after max defer
        (self.proj / "dashboard" / "wip_edit.py").unlink()
        with d._lock:
            d._active_cycle_slots["live_2"] = "kaizen_director:slot:1"
            d._reload_first_needed_at = time.monotonic()
        r_busy = d._maybe_auto_sync_factory(prof)
        self.assertFalse(r_busy.get("draining"))
        self.assertEqual(deployed, [])

        with d._lock:
            d._reload_first_needed_at = time.monotonic() - AUTO_DEPLOY_MAX_DEFER_SECONDS - 5
        r_drain = d._maybe_auto_sync_factory(prof)
        self.assertTrue(r_drain.get("draining"))
        self.assertTrue(d.deploy_coord.is_draining())
        with d._lock:
            d._active_cycle_slots.pop("live_2", None)
        d.deploy_coord.notify_party_idle("kaizen_director")
        self.assertEqual(len(deployed), 1)
        self.assertEqual(d._boot_head_sha, rt_sha)
        self.assertFalse(d.get_git_sync_status("factory")["needs_reload"])

        # 5) Auto-requeue merge_conflict cycles up to AUTO_REQUEUE_MAX_CONFLICTS, then stop
        self._seed_opp("opp_conf", paths=["src/clean.py"], status="cooldown")
        with self.db.transaction() as conn:
            conn.execute("UPDATE kaizen_opportunities SET project_slug='factory' WHERE id='opp_conf'")
        for i in range(AUTO_REQUEUE_MAX_CONFLICTS + 1):
            br = f"kaizen/energy-conf{i}"
            cid = f"cyc_conf_{i}"
            run_git(self.proj, ["branch", br, "HEAD"])
            self._seed_exported_cycle(cid, "opp_conf", br, ["src/clean.py"], approval_status="merge_conflict")
            with self.db.transaction() as conn:
                conn.execute("UPDATE kaizen_cycles SET project_slug='factory' WHERE id=?", (cid,))
            requeued = d._auto_requeue_conflicted_cycles("factory")
            if i < AUTO_REQUEUE_MAX_CONFLICTS:
                self.assertEqual(requeued, [cid])
            else:
                self.assertEqual(requeued, [])

        # 6) Auto-push failure sets retry cooldown and records error
        (self.proj / "README.md").write_text("docs 2\n", encoding="utf-8")
        run_git(self.proj, ["add", "README.md"])
        run_git(self.proj, ["commit", "-m", "docs update 2"])
        d._push_fn = lambda **_kw: {"ok": False, "pushed": False, "error": "network down", "reason": ""}
        r_fail = d._maybe_auto_sync_factory(prof)
        self.assertEqual((r_fail.get("git_push") or {}).get("error"), "network down")
        self.assertGreater(d._auto_push_next_retry_at, time.monotonic())
        self.assertEqual((d.get_git_sync_status("factory").get("last_auto_push") or {}).get("error"), "network down")
        # Immediate retry is suppressed by cooldown
        r_cool = d._maybe_auto_sync_factory(prof)
        self.assertNotIn("git_push", r_cool)


if __name__ == "__main__":
    unittest.main()
