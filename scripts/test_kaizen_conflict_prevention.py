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
from test_control_plane_cp1 import _make_test_guard  # noqa: E402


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
        rq = self.director.requeue_conflict_cycle("cyc_b", requested_by="dashboard_ui")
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

        rej = self.director.reject_merge_cycle("cyc_stale", rejected_by="dashboard_ui", reason="Superseded")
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

        with mock.patch("control_plane.autonomous_director.run_git", wraps=run_git) as calls:
            appr = self.director.approve_merge_cycle("cyc_appr", approved_by="operator", push_main=False)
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
        with self.assertRaises(ValueError):
            self.director.requeue_conflict_cycle("waiting")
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


if __name__ == "__main__":
    unittest.main()
