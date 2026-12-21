#!/usr/bin/env python3
"""Comprehensive regression tests for Factory Director P0/P1/P2 reliability upgrades:
  - P0-1: Structured outcome classification (REJECTED/NEEDS_REVISION/BASELINE_FAILED/INFRA_ERROR/GATEWAY_UNAVAILABLE/CANCELLED/VERIFIED/MERGED)
  - P0-2: Shared baseline health guard (tree_sha cache key, single-flight, stop siblings, single baseline_health_fix task)
  - P0-3: Post-failover critic model & family deduplication + critical reject veto
  - P0-4: End-of-cycle critic suggestion gating, root-cause consolidation, Meta-Kaizen recursion guard & queue caps
  - P1-1: Scope-locked revision rounds (pinned Round-1 fixes, incremental round diff, programmatic scope-creep clamping)
  - P1-2: WD_BLACK worktree checkpoints (lossless export + clean/3-way resume on retry + conflict fallback)
  - P1-3: Calibrated token estimation, ROI, cached vs billable token tracking, SSE usage parsing & major threshold decoupling
  - P2:   Accurate dashboard API payloads & outcome_counts consistency
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
for _p in (str(ROOT / "dashboard"), str(ROOT / "scripts")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from test_control_plane_cp1 import _make_test_guard
from adapters.http_provider import _build_chat_request, _parse_non_stream_json
from adapters.parsing import _extract_usage_from_obj, parse_cli_output
from control_plane.autonomous_director import (
    BASELINE_FIX_CATEGORY,
    MAX_CRITIC_SUGGESTIONS_PER_CYCLE,
    MAX_OPEN_SUGGESTIONS_PER_FILE,
    OUTCOME_BASELINE_FAILED,
    OUTCOME_CANCELLED,
    OUTCOME_DRY_RUN_PASSED,
    OUTCOME_GATEWAY_UNAVAILABLE,
    OUTCOME_INFRA_ERROR,
    OUTCOME_MERGED,
    OUTCOME_NEEDS_REVISION,
    OUTCOME_REJECTED,
    FactoryMetaDirector,
    _canonical_critic_model_id,
    _canonicalize_critic_finding,
    _critic_model_family,
    _discover_new_standalone_python_tests,
    _extract_root_cause_key,
    _extract_usage_breakdown,
    _format_verification_receipt,
    _inspect_critic_vote_consistency,
    _is_semantic_duplicate_suggestion,
    _run_added_standalone_python_tests,
    _strip_markdown_inline,
    estimate_opportunity_tokens,
)
from control_plane.db import ControlPlaneDB
from control_plane.factory_self_optimizer import collect_factory_self_signals, synthesize_factory_opportunities
from control_plane.kaizen_benchmark import run_3d_benchmark
from control_plane.kaizen_pareto import evaluate_pareto_ratchet
from control_plane.mission_engine import evaluate_consensus_votes
from control_plane.mission_playbooks import classify_kaizen_decision_impact
from control_plane.resource_governor import ResourceGovernor
from control_plane.routines import TelegramExceptionNotifier
from control_plane.worktree_manager import WorktreeManager, get_worktree_tree_sha, run_git


def _git(cwd: Path, *args: str) -> None:
    res = run_git(cwd, list(args))
    assert res.returncode == 0, f"git {args} failed: {res.stderr}"


class TestDirectorReliabilityUpgrades(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="sf_dir_rel_")
        self.tmp_root = Path(self._tmp.name)
        (self.tmp_root / "projects" / "products").mkdir(parents=True, exist_ok=True)
        (self.tmp_root / "knowledge-base" / "lessons-learned").mkdir(parents=True, exist_ok=True)

        # Create sample project git repo
        self.sample_slug = "sample-reliability-app"
        self.sample_dir = self.tmp_root / "projects" / "products" / self.sample_slug
        (self.sample_dir / "src").mkdir(parents=True, exist_ok=True)
        (self.sample_dir / "tests").mkdir(parents=True, exist_ok=True)
        (self.sample_dir / "src" / "app.py").write_text(
            "def add(a, b):\n    return a + b\n",
            encoding="utf-8",
        )
        (self.sample_dir / "src" / "other.py").write_text(
            "def mul(a, b):\n    return a * b\n",
            encoding="utf-8",
        )
        (self.sample_dir / "tests" / "test_app.py").write_text(
            "import unittest\nfrom src.app import add\n\n"
            "class T(unittest.TestCase):\n"
            "    def test_add(self):\n"
            "        self.assertEqual(add(2, 3), 5)\n",
            encoding="utf-8",
        )
        _git(self.sample_dir, "init", "-b", "main")
        _git(self.sample_dir, "config", "user.name", "Test")
        _git(self.sample_dir, "config", "user.email", "test@local")
        _git(self.sample_dir, "add", "-A")
        _git(self.sample_dir, "commit", "-m", "initial commit")

        self.guard = _make_test_guard(self.tmp_root / "state")
        self.db = ControlPlaneDB(self.guard)
        self.db.initialize()
        (self.tmp_root / "factory.yaml").write_text(
            "projects:\n"
            f"  {self.sample_slug}:\n"
            "    category: products\n"
            "    status: active\n"
            f"    path: projects/products/{self.sample_slug}\n",
            encoding="utf-8",
        )
        self.db.sync_projects_from_manifest(self.tmp_root)
        self.gov = ResourceGovernor(self.db, self.guard)
        self.wt = WorktreeManager(self.guard)
        self.director = FactoryMetaDirector(
            self.db,
            self.guard,
            self.gov,
            self.wt,
            sf_root=self.tmp_root,
            notifier=TelegramExceptionNotifier(bot_token="", chat_id=""),
        )
        self.director.set_director_config(enabled=True)
        self.director.upsert_profile(
            self.sample_slug,
            {
                "merge_policy": "auto_merge_main",
                "verify_command": "python3 -m unittest discover -s tests",
                "immutable_test_globs": ["tests/**"],
            },
        )
        self.director.observe_project(self.sample_slug, run_checks=True, write_symbol_index=False)

    def tearDown(self) -> None:
        try:
            self.director.stop_scheduler()
            self.db.close_all_connections()
        finally:
            self._tmp.cleanup()

    def _seed_gateways(self, *adapter_ids: str) -> None:
        for aid in adapter_ids:
            self.db.upsert_adapter_capability(
                aid,
                cli_version="1.0.0",
                binary_path=f"/usr/local/bin/{aid}",
                supports_streaming=True,
                supports_cancellation=True,
                supports_native_resume=True,
                supports_readonly=True,
                supports_structured_out=True,
                supports_usage_metrics=True,
                verification_status="verified",
                production_enabled=True,
                verification_report={"ok": True},
            )

    def _seed_opp(self, fp: str, *, category: str = "factory_reliability_fix", title: str = "Fix app logic", paths: list[str] | None = None, roi: float = 5.0) -> dict:
        return self.director._upsert_opportunities(
            self.sample_slug,
            [{
                "axis": "energy",
                "playbook_key": "energy-architecture-hardener",
                "category": category,
                "title": title,
                "description": "Test reliability opportunity",
                "target_paths": paths or ["src/app.py"],
                "evidence": {"opportunity_mode": "reliability_upgrade"},
                "expected_gain_pct": 15.0,
                "estimated_tokens": 50000,
                "roi_score": roi,
                "fingerprint": fp,
            }],
        )[0]

    def _passing_bench(self, wt_p: Path, pr: dict, base: dict | None) -> dict:
        b = base or {}
        return {
            "metrics": {
                "git_sha": "cand-ok",
                "branch": "kaizen-ok",
                "source_files_count": int(b.get("source_files_count") or 2),
                "effective_loc": int(b.get("effective_loc") or 20),
                "duplicate_lines_est": 0,
                "dead_export_candidates": 0,
                "dependency_count": 0,
                "bundle_size_kb": 0.0,
                "client_js_kb": 0.0,
                "css_kb": 0.0,
                "typecheck_ms": None,
                "test_ms": 20.0,
                "perf_hotspots_count": 0,
                "lint_errors": 0,
                "type_errors": 0,
                "test_passed": 5,
                "test_failed": 0,
                "context_tokens_est": int(b.get("context_tokens_est") or 500),
                "space_score": 100.0,
                "time_score": 100.0,
                "energy_score": 100.0,
                "composite_score": 100.0,
            },
            "details": {"test_status": "passed", "checks": {"verify_command": {"ok": True, "returncode": 0}}},
        }

    # ── P0-1: Structured Outcome Classification & Zero Infra->Rejected Pollution ──

    def test_01_outcome_classification_separates_infra_gateway_cancel_dryrun_from_rejected(self) -> None:
        self._seed_gateways("agy_local", "codex_local")
        opp1 = self._seed_opp("p01_verify_timeout", paths=["src/app.py"])

        def _edit_ok(wt_p: Path, o: dict, ag: list, pr: dict) -> dict:
            f = wt_p / "src" / "app.py"
            f.write_text(f.read_text(encoding="utf-8") + "\n# edit\n", encoding="utf-8")
            return {"ok": True, "tokens_used": 2000}

        def _verify_cmd_timeout_bench(wt_p: Path, pr: dict, base: dict | None) -> dict:
            b = self._passing_bench(wt_p, pr, base)
            b["metrics"]["test_passed"] = 0
            b["metrics"]["test_failed"] = 1
            b["details"] = {
                "test_status": "failed",
                "verify_output_tail": "Command timed out after 120s",
                "checks": {"verify_command": {"ok": False, "returncode": 124, "summary": "timeout"}},
            }
            return b

        r_inf = self.director.run_cycle(
            self.sample_slug,
            opportunity_id=opp1["id"],
            force_resource=True,
            pre_critic_invoke_fn=lambda **kw: {
                "ok": True, "gateway": "codex_local", "model": "gpt-6.3-astra", "tokens_used": 100,
                "parsed": {"decision": "proceed", "risk_level": "low", "analysis": "ok", "guardrails": []},
            },
            executor_fn=_edit_ok,
            benchmark_fn=_verify_cmd_timeout_bench,
        )
        self.assertEqual(r_inf["outcome_class"], OUTCOME_INFRA_ERROR)
        self.assertEqual(r_inf["cycle"]["status"], "failed")
        self.assertEqual(r_inf["cycle"]["outcome_class"], OUTCOME_INFRA_ERROR)
        st = self.director.get_director_status()
        self.assertEqual(st["director"]["total_discarded_cycles"], 0, "Infra timeout must NOT increment Rejected counter!")
        self.assertEqual(st["true_rejected_cycles"], 0)
        self.assertEqual(st["outcome_counts"][OUTCOME_INFRA_ERROR], 1)
        with self.db.connection() as conn:
            self.assertEqual(conn.execute("SELECT status FROM kaizen_opportunities WHERE id = ?", (opp1["id"],)).fetchone()["status"], "cooldown")

        # Dry-run pass must NOT supersede opportunity or increment Rejected!
        opp2 = self._seed_opp("p01_dryrun", paths=["src/app.py"])
        r_dry = self.director.run_cycle(
            self.sample_slug,
            opportunity_id=opp2["id"],
            dry_run=True,
            force_resource=True,
            pre_critic_invoke_fn=lambda **kw: {
                "ok": True, "gateway": "codex_local", "model": "gpt-6.3-astra", "tokens_used": 100,
                "parsed": {"decision": "proceed", "risk_level": "low", "analysis": "ok", "guardrails": []},
            },
            executor_fn=_edit_ok,
            benchmark_fn=self._passing_bench,
            critic_invoke_fn=lambda **kw: {
                "ok": True, "gateway": kw["critic_agent"]["model_gateway"], "model": kw["critic_agent"]["model_name"],
                "tokens_used": 100, "parsed": {"vote": "approve", "confidence": 0.95, "rationale": "ok", "required_fixes": []},
            },
        )
        self.assertEqual(r_dry["outcome_class"], OUTCOME_DRY_RUN_PASSED)
        with self.db.connection() as conn:
            self.assertEqual(conn.execute("SELECT status FROM kaizen_opportunities WHERE id = ?", (opp2["id"],)).fetchone()["status"], "open")
        self.assertEqual(self.director.get_director_status()["director"]["total_discarded_cycles"], 0)

        # True pre-reject DOES classify as REJECTED and increments Rejected!
        opp3 = self._seed_opp("p01_true_reject", paths=["src/other.py"])
        r_rej = self.director.run_cycle(
            self.sample_slug,
            opportunity_id=opp3["id"],
            force_resource=True,
            pre_critic_invoke_fn=lambda **kw: {
                "ok": True, "gateway": "codex_local", "model": "gpt-6.3-astra", "tokens_used": 100,
                "parsed": {"decision": "reject", "risk_level": "high", "analysis": "Bad idea", "guardrails": []},
            },
            executor_fn=_edit_ok,
        )
        self.assertEqual(r_rej["outcome_class"], OUTCOME_REJECTED)
        st2 = self.director.get_director_status()
        self.assertEqual(st2["director"]["total_discarded_cycles"], 1)
        self.assertEqual(st2["true_rejected_cycles"], 1)

        # factory_self_optimizer defaults strictly to `factory` (does NOT mix non-factory projects!)
        digest_default = collect_factory_self_signals(self.db, self.tmp_root, lookback_days=7)
        self.assertEqual(digest_default["kaizen_health"]["recent_cycles_total"], 0)
        self.assertGreaterEqual(digest_default["kaizen_health"]["other_projects_cycles_total"], 3)
        # And when scoped to `sample_slug`, MUST NOT trigger Meta-Kaizen solely from infra/gateway failures!
        digest = collect_factory_self_signals(self.db, self.tmp_root, lookback_days=7, kaizen_project_slug=self.sample_slug)
        kh = digest["kaizen_health"]
        self.assertEqual(kh["infra_error_count"], 1)
        self.assertEqual(kh["true_rejected_count"], 1)
        synth = synthesize_factory_opportunities(digest, sf_root=self.tmp_root)
        self.assertFalse(any(o["category"] == "factory_kaizen_meta_upgrade" for o in synth))

    # ── P0-2: Shared Baseline Health Guard, Tree-SHA Cache & Single Baseline-Fix Task ──

    def test_deferred_and_discard_cycle_records(self) -> None:
        for status, outcome, expected_opp, attempts in (
            ("deferred", OUTCOME_BASELINE_FAILED, "open", 1),
            ("discarded", OUTCOME_CANCELLED, "open", 1),
            ("failed", OUTCOME_INFRA_ERROR, "cooldown", 2),
            ("discarded", OUTCOME_REJECTED, "superseded", 2),
        ):
            with self.subTest(outcome=outcome):
                opp = self._seed_opp(outcome)
                with self.db.transaction() as conn:
                    conn.execute(
                        "UPDATE kaizen_opportunities SET status='running', attempt_count=2 WHERE id=?", (opp["id"],),
                    )
                    conn.execute(
                        """INSERT INTO kaizen_cycles
                           (id, project_slug, opportunity_id, axis, playbook_key, started_at, created_at,
                            checkpoint_path, resumed_from_cycle_id)
                           VALUES (?, ?, ?, 'energy', 'test', 'start', 'start', 'old', 'previous')""",
                        (outcome, self.sample_slug, opp["id"]),
                    )
                args = dict(
                    reason="Lỗi " * 160, failure_reason="x" * 130, tokens_used=23, t0=time.monotonic(),
                    outcome_class=outcome, candidate_snapshot_id="candidate", immutable_guard={"ok": True},
                    pareto_verdict={"gain": 2}, council_verdict={"note": "đánh giá", "rounds_completed": 3},
                    usage_breakdown={"input_tokens": 15, "output_tokens": -1, "cached_input_tokens": 4, "billable_tokens": 0},
                )
                if status == "deferred":
                    result = self.director._finalize_deferred(outcome, self.sample_slug, opp, **args)
                else:
                    result = self.director._finalize_discard(
                        outcome, self.sample_slug, opp, {}, status=status, rounds_completed=2,
                        checkpoint_path="new", resumed_from_cycle_id="prior", **args,
                    )
                with self.db.connection() as conn:
                    row = dict(conn.execute("SELECT * FROM kaizen_cycles WHERE id=?", (outcome,)).fetchone())
                    state = conn.execute(
                        "SELECT status, attempt_count FROM kaizen_opportunities WHERE id=?", (opp["id"],),
                    ).fetchone()
                self.assertEqual(tuple(state), (expected_opp, attempts))
                self.assertEqual(
                    (row["status"], row["outcome_class"], row["candidate_snapshot_id"]), (status, outcome, "candidate"),
                )
                self.assertEqual(
                    (row["input_tokens"], row["output_tokens"], row["cached_input_tokens"], row["billable_tokens"]),
                    (15, 0, 4, 23),
                )
                self.assertEqual(
                    (row["rounds_completed"], row["checkpoint_path"], row["resumed_from_cycle_id"]),
                    (3, "old", "previous") if status == "deferred" else (2, "new", "prior"),
                )
                prefix = "Baseline failed: " if status == "deferred" else ""
                self.assertEqual(row["summary"], (prefix + args["reason"])[:600])
                self.assertEqual(row["failure_reason"], "x" * 120)
                for key in ("immutable_guard", "pareto_verdict", "council_verdict"):
                    self.assertEqual(row[key + "_json"], json.dumps(args[key], ensure_ascii=False))
                    self.assertEqual(result["cycle"][key], args[key])

    def test_02_shared_baseline_failure_caches_by_tree_sha_pauses_tasks_and_runs_single_fix(self) -> None:
        # 1. Tree-SHA cache hits even when two different overlay commit SHAs have identical tree content!
        tree_sha = get_worktree_tree_sha(self.sample_dir, ref="HEAD")
        self.assertTrue(tree_sha)
        pf1 = self.director._run_baseline_verify_preflight(
            project_slug=self.sample_slug,
            git_root=self.sample_dir,
            wt_path=self.sample_dir,
            base_sha="HEAD",
            verify_command="python3 -m unittest discover -s tests",
        )
        self.assertTrue(pf1["ok"])
        self.assertFalse(pf1["cached"])
        # Different base_sha string, same tree_sha -> MUST hit cache!
        pf2 = self.director._run_baseline_verify_preflight(
            project_slug=self.sample_slug,
            git_root=self.sample_dir,
            wt_path=self.sample_dir,
            base_sha="different_overlay_commit_sha",
            tree_sha=tree_sha,
            verify_command="python3 -m unittest discover -s tests",
        )
        self.assertTrue(pf2["ok"])
        self.assertTrue(pf2["cached"])

        # 2. When baseline preflight fails -> persists BASELINE_FAILED, stops sibling, blocks normal tasks, creates 1 fix task
        opp_norm1 = self._seed_opp("p02_norm1", title="Normal task 1", paths=["src/app.py"])
        opp_norm2 = self._seed_opp("p02_norm2", title="Normal task 2", paths=["src/other.py"])
        sib_ev = self.director._register_live_cycle("kcyc_sib_running", {
            "project_slug": self.sample_slug,
            "category": "factory_reliability_fix",
            "tree_sha": tree_sha,
            "owned_paths": ["src/other.py"],
        })
        try:
            r_bf = self.director.run_cycle(
                self.sample_slug,
                opportunity_id=opp_norm1["id"],
                force_resource=True,
                baseline_preflight_fn=lambda **kw: {
                    "ok": False,
                    "returncode": 1,
                    "test_failed": 1,
                    "tree_sha": tree_sha,
                    "output_tail": "FAIL: test_add (tests.test_app.T)\nAssertionError: 4 != 5 in src/app.py",
                },
                executor_fn=lambda *a, **k: (_ for _ in ()).throw(AssertionError("Builder must not run on failed baseline")),
            )
            self.assertTrue(r_bf.get("deferred"))
            self.assertTrue(r_bf.get("baseline_failed"))
            self.assertEqual(r_bf["outcome_class"], OUTCOME_BASELINE_FAILED)
            self.assertTrue(sib_ev.is_set(), "Sibling non-fix worker on broken tree must be signalled to stop!")
            self.assertIn("kcyc_sib_running", r_bf.get("stopped_siblings") or [])
        finally:
            self.director._clear_live_cycle("kcyc_sib_running")

        bh = self.director.get_baseline_health(self.sample_slug)
        self.assertEqual(bh["status"], "failed")
        self.assertTrue(bh["fix_opportunity_id"])

        # Normal planner MUST schedule ONLY the single baseline_health_fix task (pausing norm1 & norm2!)
        with self.db.connection() as conn:
            planned, reason = self.director._plan_opportunities(conn, self.sample_slug, 4, set())
            self.assertEqual(reason, "")
            self.assertEqual(len(planned), 1)
            p_row = conn.execute("SELECT category FROM kaizen_opportunities WHERE id = ?", (planned[0]["id"],)).fetchone()
            self.assertEqual(p_row["category"], BASELINE_FIX_CATEGORY)

        # Executing baseline_health_fix MUST bypass preflight abort, merge cleanly, and restore baseline_health='healthy'!
        pf_called_for_fix = []

        def _fix_baseline_exec(wt_p: Path, o: dict, ag: list, pr: dict) -> dict:
            f = wt_p / "src" / "app.py"
            f.write_text("def add(a, b):\n    # fixed baseline\n    return a + b\n", encoding="utf-8")
            return {"ok": True, "tokens_used": 1200}

        r_fix = self.director.run_cycle(
            self.sample_slug,
            opportunity_id=bh["fix_opportunity_id"],
            force_resource=True,
            baseline_preflight_fn=lambda **kw: pf_called_for_fix.append(True) or {"ok": False},
            executor_fn=_fix_baseline_exec,
            benchmark_fn=self._passing_bench,
            council_fn=lambda **kw: {"passed": True, "approved": True, "score_pct": 100.0, "votes": []},
            post_merge_verify_fn=lambda *a: {"ok": True},
        )
        self.assertEqual(pf_called_for_fix, [], "baseline_health_fix task must NOT be aborted by preflight!")
        self.assertTrue(r_fix.get("merged"), r_fix)
        self.assertEqual(self.director.get_baseline_health(self.sample_slug)["status"], "healthy")

        # Normal tasks are now unblocked!
        with self.db.connection() as conn:
            planned_after, _ = self.director._plan_opportunities(conn, self.sample_slug, 2, set())
            self.assertGreaterEqual(len(planned_after), 1)
            self.assertIn(planned_after[0]["id"], {opp_norm1["id"], opp_norm2["id"]})

    # ── P0-3: Post-Failover Critic Model & Family Deduplication + Veto ──

    def test_03_post_failover_critic_model_and_family_dedup_and_veto(self) -> None:
        self.assertEqual(_canonical_critic_model_id("9router/cx/gpt-6.3-astra:free"), "gpt-6.3-astra")
        self.assertEqual(_canonical_critic_model_id("openrouter/openai/gpt-6.3-astra"), "gpt-6.3-astra")
        self.assertEqual(_critic_model_family("cx/gpt-6.3-astra"), "gpt-astra")
        self.assertEqual(_critic_model_family("gpt-6.2-astra-high"), "gpt-astra")
        self.assertEqual(_critic_model_family("gemini-4-carbon-high"), "gemini-carbon")
        self.assertEqual(_critic_model_family("gemini-4-carbon-medium"), "gemini-carbon")
        self.assertEqual(_critic_model_family("gemini-4-hydrogen-high"), "gemini-hydrogen")

        self._seed_gateways("agy_local", "codex_local", "custom_api_9router", "claude_local", "deepseek_api")

        spawned = [
            {"role_key": "architect_hardener", "display_name": "Builder", "department": "engineering", "model_gateway": "agy_local", "model_name": "gemini-4-neon-high", "voting_weight": 0.0, "can_vote": False},
            {"role_key": "astra_adversarial_analyst", "display_name": "Astra", "department": "advisory", "model_gateway": "codex_local", "model_name": "gpt-6.3-astra", "voting_weight": 2.0, "can_vote": True, "mandatory_for_major": True},
            {"role_key": "pareto_critic", "display_name": "Pareto", "department": "verification", "model_gateway": "claude_local", "model_name": "claude-sonnet-4-5", "voting_weight": 1.5, "can_vote": True},
        ]
        called: list[tuple[str, str]] = []

        def _mock_failover_critic(*, critic_agent: dict, **kwargs) -> dict:
            gw = critic_agent["model_gateway"]
            mdl = critic_agent["model_name"]
            called.append((gw, mdl))
            if gw == "claude_local":
                return {"ok": False, "parsed": {}, "tokens_used": 0, "gateway": gw, "model": mdl, "error": "quota exhausted"}
            return {
                "ok": True,
                "gateway": gw,
                "model": mdl or ("deepseek-reasoner" if gw == "deepseek_api" else mdl),
                "tokens_used": 150,
                "parsed": {"vote": "approve", "confidence": 0.95, "rationale": "looks good", "required_fixes": []},
            }

        cv = self.director._default_council_vote(
            spawned_agents=spawned,
            immutable_guard={"ok": True, "touched_paths": ["src/app.py"]},
            pareto_verdict={"accepted": True, "verdict": "reliability_verified", "target_gain_pct": 5.0},
            diff_manifest={"files_changed_count": 1, "lines_changed_count": 4, "changed_files": [{"path": "src/app.py"}], "unified_diff": "diff --git a/src/app.py b/src/app.py\n+x\n"},
            worktree_path=self.sample_dir,
            opportunity={"project_slug": self.sample_slug, "axis": "energy", "title": "Test dedup", "category": "factory_reliability_fix"},
            critic_invoke_fn=_mock_failover_critic,
            decision_impact={"is_major": True, "reasons": ["test"]},
        )
        # claude_local hit quota -> MUST NOT failover to custom_api_9router/cx/gpt-6.3-astra (same family as codex_local/gpt-6.3-astra)!
        self.assertFalse(any(gw == "custom_api_9router" for gw, _ in called), f"Failover called duplicate model family 9router: {called}")
        self.assertIn("deepseek_api", cv["external_critics_consulted"])
        self.assertTrue(cv["passed"])

        # Post-invocation guard: if a runtime proxy unexpectedly returns an already-voted model, its second vote is deduped!
        cv_runtime_dup = self.director._default_council_vote(
            spawned_agents=[
                {"role_key": "architect_hardener", "display_name": "Builder", "department": "engineering", "model_gateway": "agy_local", "model_name": "gemini-4-neon-high", "voting_weight": 0.0, "can_vote": False},
                {"role_key": "astra_adversarial_analyst", "display_name": "Astra", "department": "advisory", "model_gateway": "codex_local", "model_name": "gpt-6.3-astra", "voting_weight": 2.0, "can_vote": True, "mandatory_for_major": True},
                {"role_key": "pareto_critic", "display_name": "Pareto", "department": "verification", "model_gateway": "openrouter_api", "model_name": "", "voting_weight": 1.5, "can_vote": True},
            ],
            immutable_guard={"ok": True, "touched_paths": ["src/app.py"]},
            pareto_verdict={"accepted": True, "verdict": "reliability_verified", "target_gain_pct": 5.0},
            diff_manifest={"files_changed_count": 1, "lines_changed_count": 4, "changed_files": [{"path": "src/app.py"}], "unified_diff": "diff --git a/src/app.py b/src/app.py\n+x\n"},
            worktree_path=self.sample_dir,
            opportunity={"project_slug": self.sample_slug, "axis": "energy", "title": "Runtime dup", "category": "factory_reliability_fix"},
            critic_invoke_fn=lambda *, critic_agent, **kw: {
                "ok": True,
                "gateway": critic_agent["model_gateway"],
                "model": "openai/gpt-6.3-astra",  # runtime resolves onto same model!
                "tokens_used": 100,
                "parsed": {"vote": "approve", "confidence": 0.95, "rationale": "ok", "required_fixes": []},
            },
            decision_impact={"is_major": True, "reasons": ["test"]},
        )
        dedup_votes = [vt for vt in cv_runtime_dup["votes"] if vt.get("deduped_duplicate_model")]
        self.assertEqual(len(dedup_votes), 1)
        self.assertEqual(cv_runtime_dup["deduped_duplicate_models"], 1)

        # Defense-in-depth in evaluate_consensus_votes: external reject vetoes auto-merge + duplicate external model ignored
        ev_veto = evaluate_consensus_votes([
            {"role_key": "a", "external_cli_reviewed": True, "model_name": "gpt-6.3-astra", "vote": "approve", "weight": 2.0},
            {"role_key": "b", "external_cli_reviewed": True, "model_name": "cx/gpt-6.3-astra", "vote": "approve", "weight": 2.0},
            {"role_key": "c", "external_cli_reviewed": True, "model_name": "claude-sonnet-4-5", "vote": "reject", "weight": 1.0},
            {"role_key": "d", "external_cli_reviewed": False, "model_name": "0-token deterministic", "vote": "approve", "weight": 3.0},
        ])
        self.assertFalse(ev_veto["passed"], "External critic reject MUST retain veto power!")
        self.assertTrue(ev_veto["critical_veto"])
        self.assertEqual(ev_veto["deduped_duplicate_models"], 1)

    # ── P0-4: End-of-Cycle Suggestion Gating, Root-Cause Consolidation & Queue Caps ──

    def test_04_critic_suggestions_consolidated_capped_and_gated_to_end_of_cycle(self) -> None:
        # 1. Empty target_paths rejected; same root-cause consolidates evidence instead of creating duplicate row
        ing_a = self.director._ingest_critic_suggestions(
            project_slug=self.sample_slug,
            source_gateway="codex_local/gpt-6.3-astra",
            suggestions=[
                {"axis": "energy", "title": "Empty paths should be dropped cleanly", "target_paths": [], "expected_gain_pct": 12},
                {
                    "axis": "energy",
                    "title": "Truyền đầy đủ required_fixes giữa các vòng phản biện",
                    "target_paths": ["src/app.py"],
                    "source_path": "src/app.py",
                    "symbol": "add",
                    "rationale": "Preserve required_fixes across review rounds for add().",
                    "acceptance_check": "Unit tests for add() pass after consolidation.",
                    "expected_gain_pct": 15,
                },
            ],
        )
        self.assertEqual(ing_a, 1)

        # Bilingual paraphrase hitting same root-cause cluster (`required_fixes_handoff`) on same file -> consolidates!
        ing_b = self.director._ingest_critic_suggestions(
            project_slug=self.sample_slug,
            source_gateway="claude_local/claude-sonnet-4-5",
            suggestions=[
                {
                    "axis": "energy",
                    "title": "Preserve pinned_fixes checklist across revision_round handoffs",
                    "target_paths": ["src/app.py"],
                    "source_path": "src/app.py",
                    "symbol": "add",
                    "rationale": "Duplicate cluster hitting add() in src/app.py.",
                    "acceptance_check": "Unit tests for add() pass.",
                    "expected_gain_pct": 14,
                },
            ],
        )
        self.assertEqual(ing_b, 0, "Root-cause duplicate must consolidate into existing open proposal!")
        with self.db.connection() as conn:
            row = conn.execute(
                "SELECT evidence_json FROM kaizen_opportunities WHERE project_slug = ? AND category = 'critic_suggestion'",
                (self.sample_slug,),
            ).fetchone()
        ev = json.loads(row["evidence_json"])
        self.assertEqual(ev.get("supporting_critiques"), 2)

        # 2. Per-file cap (`MAX_OPEN_SUGGESTIONS_PER_FILE`) prevents piling >3 open critic proposals onto src/app.py
        for idx in range(6):
            self.director._ingest_critic_suggestions(
                project_slug=self.sample_slug,
                source_gateway="codex_local/gpt-6.3-astra",
                suggestions=[{
                    "axis": "space",
                    "title": f"Distinct unrelated optimization zeta_{idx}_alpha_{idx * 17}",
                    "target_paths": ["src/app.py"],
                    "source_path": "src/app.py",
                    "symbol": "add",
                    "rationale": f"Distinct grounded optimization #{idx} on add().",
                    "acceptance_check": "Unit tests for add() pass.",
                    "expected_gain_pct": 10,
                }],
            )
        with self.db.connection() as conn:
            cnt_app = conn.execute(
                "SELECT COUNT(*) FROM kaizen_opportunities WHERE project_slug = ? AND category = 'critic_suggestion' AND status = 'open'",
                (self.sample_slug,),
            ).fetchone()[0]
        self.assertLessEqual(cnt_app, MAX_OPEN_SUGGESTIONS_PER_FILE)

        # 3. Meta-Kaizen cycle NEVER spawns recursive [Meta-Kaizen] suggestions, and failed cycles flush 0 suggestions!
        self._seed_gateways("agy_local", "codex_local")
        meta_opp = self._seed_opp(
            "p04_meta_src",
            category="factory_kaizen_meta_upgrade",
            title="[Meta-Kaizen] Optimize review loop",
            paths=["src/other.py"],
        )

        def _edit_other(wt_p: Path, o: dict, ag: list, pr: dict) -> dict:
            f = wt_p / "src" / "other.py"
            f.write_text(f.read_text(encoding="utf-8") + "\n# meta edit\n", encoding="utf-8")
            return {"ok": True, "tokens_used": 1000}

        r_meta = self.director.run_cycle(
            self.sample_slug,
            opportunity_id=meta_opp["id"],
            force_resource=True,
            pre_critic_invoke_fn=lambda **kw: {
                "ok": True, "gateway": "codex_local", "model": "gpt-6.3-astra", "tokens_used": 100,
                "parsed": {"decision": "proceed", "risk_level": "low", "analysis": "ok", "guardrails": []},
            },
            executor_fn=_edit_other,
            benchmark_fn=self._passing_bench,
            critic_invoke_fn=lambda **kw: {
                "ok": True, "gateway": "codex_local", "model": "gpt-6.3-astra", "tokens_used": 100,
                "parsed": {
                    "vote": "approve",
                    "confidence": 0.95,
                    "rationale": "ok",
                    "required_fixes": [],
                    "next_optimization_suggestions": [
                        {"axis": "energy", "title": "[Meta-Kaizen] Recursive meta suggestion should be blocked", "target_paths": ["src/other.py"], "expected_gain_pct": 12},
                        {"axis": "time", "title": "Non-meta follow-up omega_unique_1", "target_paths": ["src/other.py"], "expected_gain_pct": 12},
                        {"axis": "time", "title": "Non-meta follow-up omega_unique_2", "target_paths": ["src/other.py"], "expected_gain_pct": 12},
                        {"axis": "time", "title": "Non-meta follow-up omega_unique_3", "target_paths": ["src/other.py"], "expected_gain_pct": 12},
                    ],
                },
            },
            post_merge_verify_fn=lambda *a: {"ok": True},
        )
        self.assertTrue(r_meta.get("merged"), r_meta)
        with self.db.connection() as conn:
            titles = [
                r["title"]
                for r in conn.execute(
                    "SELECT title FROM kaizen_opportunities WHERE project_slug = ? AND category = 'critic_suggestion'",
                    (self.sample_slug,),
                ).fetchall()
            ]
        self.assertFalse(any("Recursive meta suggestion" in t for t in titles))
        omega_added = [t for t in titles if "omega_unique_" in t]
        self.assertLessEqual(len(omega_added), MAX_CRITIC_SUGGESTIONS_PER_CYCLE)

    # ── P1-1: Scope-Locked Revision Rounds & Programmatic Scope-Creep Clamping ──

    def test_05_scope_locked_rounds_pin_fixes_send_incremental_diff_and_clamp_scope_creep(self) -> None:
        self._seed_gateways("agy_local", "codex_local")
        opp = self._seed_opp("p11_scope_lock", title="Scope lock test", paths=["src/app.py"])
        seen_critic_kwargs: list[dict] = []

        def _two_round_builder(wt_p: Path, o: dict, ag: list, pr: dict) -> dict:
            f = wt_p / "src" / "app.py"
            rr = int(o.get("revision_round") or 1)
            if rr == 1:
                f.write_text("def add(a, b):\n    # round 1\n    return a + b\n", encoding="utf-8")
            else:
                self.assertTrue(o.get("pinned_required_fixes"), "Round 2 builder must receive pinned_required_fixes")
                f.write_text("def add(a, b):\n    # round 2 fixed F1 guard\n    if a is None or b is None:\n        return 0\n    return a + b\n", encoding="utf-8")
            return {"ok": True, "tokens_used": 1000}

        def _scope_creep_critic(**kwargs) -> dict:
            seen_critic_kwargs.append({
                "round": kwargs.get("revision_round"),
                "pinned": kwargs.get("pinned_required_fixes"),
                "inc_diff": kwargs.get("incremental_diff") or "",
            })
            rr = int(kwargs.get("revision_round") or 1)
            if rr == 1:
                return {
                    "ok": True, "gateway": "codex_local", "model": "gpt-6.3-astra", "tokens_used": 100,
                    "parsed": {
                        "vote": "revise",
                        "confidence": 0.9,
                        "rationale": "Missing None guard in add()",
                        "required_fixes": ["src/app.py: guard None inputs in add()"],
                    },
                }
            # Round 2: Critic confirms F1 is fixed & 0 proven regressions, yet tries to sneak in P2 scope creep!
            return {
                "ok": True, "gateway": "codex_local", "model": "gpt-6.3-astra", "tokens_used": 100,
                "parsed": {
                    "vote": "revise",
                    "confidence": 0.85,
                    "rationale": "F1 is fixed, but maybe add docstrings and typing annotations too.",
                    "required_fixes": ["Add Google-style docstrings everywhere"],
                    "pinned_fixes_status": [{"id": "F1", "status": "fixed", "note": "None guard added"}],
                    "verified_regressions": [],
                    "deferred_improvements": ["Add type annotations later"],
                },
            }

        res = self.director.run_cycle(
            self.sample_slug,
            opportunity_id=opp["id"],
            force_resource=True,
            max_revision_rounds=2,
            pre_critic_invoke_fn=lambda **kw: {
                "ok": True, "gateway": "codex_local", "model": "gpt-6.3-astra", "tokens_used": 50,
                "parsed": {"decision": "proceed", "risk_level": "low", "analysis": "ok", "guardrails": []},
            },
            executor_fn=_two_round_builder,
            benchmark_fn=self._passing_bench,
            critic_invoke_fn=_scope_creep_critic,
            post_merge_verify_fn=lambda *a: {"ok": True},
        )
        self.assertTrue(res.get("merged"), f"Scope-creep clamp should allow verified fix to merge: {res}")
        self.assertEqual(len(seen_critic_kwargs), 2)
        self.assertTrue(seen_critic_kwargs[1]["pinned"])
        self.assertIn("round 2 fixed F1 guard", seen_critic_kwargs[1]["inc_diff"])
        cv = res["cycle"]["council_verdict"]
        self.assertIn("Add Google-style docstrings everywhere", cv.get("deferred_improvements") or [])
        self.assertTrue(any(v.get("scope_creep_clamped") for v in (cv.get("votes") or [])))

    # ── P1-2: Worktree Checkpoint Preservation on NEEDS_REVISION & Clean Resume on Retry ──

    def test_06_needs_revision_saves_wd_black_checkpoint_and_resumes_on_retry(self) -> None:
        self._seed_gateways("agy_local", "codex_local")
        opp = self._seed_opp("p12_ckpt_resume", title="Checkpoint resume test", paths=["src/app.py", "src/helper_new.py"])

        # Cycle 1: modifies src/app.py + adds brand-new helper file, exhausts 1 round with `revise` -> NEEDS_REVISION + checkpoint!
        def _cycle1_builder(wt_p: Path, o: dict, ag: list, pr: dict) -> dict:
            (wt_p / "src" / "app.py").write_text("def add(a, b):\n    # partial cycle 1 work\n    return a + b\n", encoding="utf-8")
            (wt_p / "src" / "helper_new.py").write_text("HELPER_READY = True\n", encoding="utf-8")
            return {"ok": True, "tokens_used": 2500}

        r1 = self.director.run_cycle(
            self.sample_slug,
            opportunity_id=opp["id"],
            force_resource=True,
            max_revision_rounds=0,  # exhaust immediately after Round 1 revise
            pre_critic_invoke_fn=lambda **kw: {
                "ok": True, "gateway": "codex_local", "model": "gpt-6.3-astra", "tokens_used": 100,
                "parsed": {"decision": "proceed", "risk_level": "low", "analysis": "ok", "guardrails": []},
            },
            executor_fn=_cycle1_builder,
            benchmark_fn=self._passing_bench,
            critic_invoke_fn=lambda **kw: {
                "ok": True, "gateway": "codex_local", "model": "gpt-6.3-astra", "tokens_used": 100,
                "parsed": {"vote": "revise", "confidence": 0.9, "rationale": "Finish edge case", "required_fixes": ["Handle float rounding in src/app.py"]},
            },
        )
        self.assertEqual(r1["outcome_class"], OUTCOME_NEEDS_REVISION)
        self.assertEqual(self.director.get_director_status()["director"]["total_discarded_cycles"], 0)
        ckpt_path = r1["cycle"]["checkpoint_path"]
        self.assertTrue(ckpt_path and Path(ckpt_path).is_file(), f"Expected checkpoint file saved on WD_BLACK, got: {ckpt_path}")
        # Worktree itself must have been cleaned up by Instant Janitor
        self.assertFalse(Path(r1["cycle"]["worktree_path"]).exists())

        # Cycle 2: wakes opportunity -> automatically re-applies Cycle 1 patch & new file into fresh worktree!
        with self.db.transaction() as conn:
            conn.execute("UPDATE kaizen_opportunities SET status = 'open', cooldown_until = NULL WHERE id = ?", (opp["id"],))

        resumed_seen: dict = {}

        def _cycle2_builder(wt_p: Path, o: dict, ag: list, pr: dict) -> dict:
            resumed_seen["app_content"] = (wt_p / "src" / "app.py").read_text(encoding="utf-8")
            resumed_seen["helper_exists"] = (wt_p / "src" / "helper_new.py").is_file()
            resumed_seen["resumed_ckpt"] = o.get("resumed_checkpoint")
            # Build on top of resumed checkpoint instead of starting over!
            (wt_p / "src" / "app.py").write_text(
                resumed_seen["app_content"] + "# cycle 2 finished rounding\n",
                encoding="utf-8",
            )
            return {"ok": True, "tokens_used": 800}

        r2 = self.director.run_cycle(
            self.sample_slug,
            opportunity_id=opp["id"],
            force_resource=True,
            pre_critic_invoke_fn=lambda **kw: {
                "ok": True, "gateway": "codex_local", "model": "gpt-6.3-astra", "tokens_used": 50,
                "parsed": {"decision": "proceed", "risk_level": "low", "analysis": "ok", "guardrails": []},
            },
            executor_fn=_cycle2_builder,
            benchmark_fn=self._passing_bench,
            critic_invoke_fn=lambda **kw: {
                "ok": True, "gateway": "codex_local", "model": "gpt-6.3-astra", "tokens_used": 50,
                "parsed": {
                    "vote": "approve",
                    "confidence": 0.96,
                    "rationale": "all fixed",
                    "required_fixes": [],
                    "pinned_fixes_status": [{"id": "F1", "status": "fixed", "note": "Rounding handled"}],
                },
            },
            post_merge_verify_fn=lambda *a: {"ok": True},
        )
        self.assertTrue(r2.get("merged"), r2)
        self.assertIn("partial cycle 1 work", resumed_seen["app_content"])
        self.assertTrue(resumed_seen["helper_exists"])
        self.assertTrue((resumed_seen["resumed_ckpt"] or {}).get("applied"))
        self.assertEqual(r2["cycle"]["resumed_from_cycle_id"], r1["cycle"]["id"])
        # Post-merge council_verdict MUST record F1 as 'fixed' (never left 'open'!)
        merged_pinned = (r2["cycle"].get("council_verdict") or {}).get("pinned_required_fixes") or []
        self.assertTrue(merged_pinned and all(p.get("status") == "fixed" for p in merged_pinned), merged_pinned)
        # Checkpoint pointer cleared after successful merge
        with self.db.connection() as conn:
            self.assertEqual(conn.execute("SELECT checkpoint_path FROM kaizen_opportunities WHERE id = ?", (opp["id"],)).fetchone()["checkpoint_path"], "")

    # ── P1-3: Calibrated Token Estimation, Cached vs Billable Tracking & Major Threshold ──

    def test_07_token_calibration_cached_billable_parsing_and_major_threshold(self) -> None:
        # 1. OpenAI streaming request includes stream_options.include_usage=True
        _, _, req_payload = _build_chat_request(
            protocol="openai",
            base_url="http://127.0.0.1:20128/v1",
            api_key="k",
            model="cx/gpt-6.3-astra",
            prompt="hello",
            stream=True,
        )
        self.assertEqual(req_payload.get("stream_options"), {"include_usage": True})

        # 2. Non-stream & CLI parsers preserve both cached_input_tokens and cache_read_tokens + semantics
        _, _, u_anth, _ = _parse_non_stream_json("anthropic", {
            "content": [{"type": "text", "text": "ok"}],
            "usage": {"input_tokens": 500, "output_tokens": 200, "cache_read_input_tokens": 4000, "cache_creation_input_tokens": 300},
        })
        b_anth = _extract_usage_breakdown({"usage": u_anth})
        self.assertEqual(b_anth["cached_input_tokens"], 4000)
        self.assertEqual(b_anth["billable_tokens"], 500 + 300 + 200)
        self.assertEqual(b_anth["total_tokens"], 5000)

        _, _, u_oai, _ = _parse_non_stream_json("openai", {
            "choices": [{"message": {"content": "ok"}}],
            "usage": {"prompt_tokens": 10000, "completion_tokens": 500, "prompt_tokens_details": {"cached_tokens": 8000}},
        })
        b_oai = _extract_usage_breakdown({"usage": u_oai})
        self.assertEqual(b_oai["cached_input_tokens"], 8000)
        self.assertEqual(b_oai["billable_tokens"], 2000 + 500)
        self.assertEqual(b_oai["total_tokens"], 10500)

        # Multi-turn Codex NDJSON accumulates usage across turns!
        ndjson = "\n".join([
            json.dumps({"type": "turn.completed", "usage": {"input_tokens": 10000, "output_tokens": 200, "cached_input_tokens": 8000}}),
            json.dumps({"type": "turn.completed", "usage": {"input_tokens": 12000, "output_tokens": 300, "cached_input_tokens": 10000}}),
        ])
        parsed_cli = parse_cli_output("codex_local", ndjson, "")
        self.assertEqual(parsed_cli["usage"]["input_tokens"], 22000)
        self.assertEqual(parsed_cli["usage"]["cached_input_tokens"], 18000)
        self.assertEqual(parsed_cli["usage"]["cache_read_tokens"], 18000)
        self.assertEqual(parsed_cli["usage"]["output_tokens"], 500)

        # 3. Cold-start token estimate is realistic (NOT 14,000!) and calibrates from history when >=3 cycles exist
        cold = estimate_opportunity_tokens(
            self.db,
            project_slug=self.sample_slug,
            category="factory_kaizen_meta_upgrade",
            target_paths=["src/app.py", "src/other.py"],
            title="[Meta-Kaizen] Upgrade director",
        )
        self.assertGreater(cold["estimated_tokens"], 100_000)
        self.assertLess(cold["estimated_billable_tokens"], cold["estimated_tokens"])

        opp_h = self.director._upsert_opportunities(
            self.sample_slug,
            [{
                "axis": "energy",
                "playbook_key": "energy-architecture-hardener",
                "category": "critic_suggestion",
                "title": "Fix app logic",
                "description": "Test reliability opportunity",
                "target_paths": ["src/app.py"],
                "evidence": {
                    "opportunity_mode": "reliability_upgrade",
                    "raw_suggestion": {
                        "source_path": "src/app.py",
                        "symbol": "add",
                        "rationale": "Historical token calibration test on add().",
                        "acceptance_check": "Tests for add() pass.",
                    },
                },
                "expected_gain_pct": 15.0,
                "estimated_tokens": 50000,
                "roi_score": 5.0,
                "fingerprint": "p13_hist",
            }],
        )[0]
        with self.db.transaction() as conn:
            for idx, (tot, bill) in enumerate([(420_000, 180_000), (480_000, 210_000), (450_000, 195_000)]):
                conn.execute(
                    """
                    INSERT INTO kaizen_cycles (
                        id, project_slug, opportunity_id, axis, playbook_key, merge_policy,
                        status, outcome_class, tokens_used, input_tokens, output_tokens,
                        cached_input_tokens, billable_tokens, rounds_completed, started_at, created_at
                    ) VALUES (?, ?, ?, 'energy', 'energy-architecture-hardener', 'auto_merge_main',
                              'merged', 'MERGED', ?, ?, 5000, ?, ?, 2, '2026-12-14T00:00:00Z', '2026-12-14T00:00:00Z')
                    """,
                    (f"kcyc_hist_{idx}", self.sample_slug, opp_h["id"], tot, tot - 5000, tot - bill, bill),
                )
        learned = estimate_opportunity_tokens(
            self.db,
            project_slug=self.sample_slug,
            category="critic_suggestion",
            target_paths=["src/app.py"],
        )
        self.assertEqual(learned["source"], "history_project_category")
        self.assertGreaterEqual(learned["estimated_tokens"], 300_000)
        self.assertLess(learned["estimated_billable_tokens"], 250_000)

        # 4. Decoupled major threshold: ordinary calibrated 60K non-major task is NOT forced major; Meta-Kaizen IS major!
        small_imp = classify_kaizen_decision_impact({
            "category": "dead_code_pruning",
            "target_paths": ["src/app.py"],
            "estimated_tokens": 60_000,
            "expected_gain_pct": 8.0,
        })
        self.assertFalse(small_imp["is_major"])
        meta_imp = classify_kaizen_decision_impact({
            "category": "factory_kaizen_meta_upgrade",
            "target_paths": ["dashboard/control_plane/autonomous_director.py"],
            "estimated_tokens": 120_000,
            "expected_gain_pct": 15.0,
        })
        self.assertTrue(meta_imp["is_major"])

        # 5. Dashboard payload exposes cached/billable telemetry & outcome_counts consistently
        dash = self.director.get_project_dashboard(self.sample_slug, compact=True)
        self.assertEqual(dash["cycle_outcome_counts"][OUTCOME_MERGED], 3)
        self.assertIn("baseline_health", dash)
        st = self.director.get_director_status(compact=True)
        self.assertGreater(st["token_telemetry"]["cached_input_tokens_all_time"], 0)
        self.assertGreater(st["token_telemetry"]["cache_hit_rate_pct"], 0)

    # ── Round 2 P0-1: Block Auto-Merge on Open P0/P1 Blockers & Contradictory Approvals ──

    def test_08_contradictory_approvals_and_short_p0_regressions_never_auto_merge(self) -> None:
        self._seed_gateways("agy_local", "codex_local")

        def _pre_ok(**kw) -> dict:
            return {
                "ok": True, "gateway": "codex_local", "model": "gpt-6.3-astra", "tokens_used": 50,
                "parsed": {"decision": "proceed", "risk_level": "low", "analysis": "ok", "guardrails": []},
            }

        def _builder_edits_app(wt_p: Path, o: dict, ag: list, pr: dict) -> dict:
            rr = int(o.get("revision_round") or 1)
            (wt_p / "src" / "app.py").write_text(
                f"def add(a, b):\n    # edit {o.get('id', 'x')} round {rr}\n    return a + b\n",
                encoding="utf-8",
            )
            return {"ok": True, "tokens_used": 600}

        # Case 1: AI votes approve while reporting a P0 regression AND F1 unfixed -> re-eval 1x -> still contradictory -> NEEDS_REVISION + checkpoint!
        opp1 = self._seed_opp("r2_p0_approve_p0_unfixed", paths=["src/app.py"])
        c1_calls: list[dict] = []

        def _critic_approve_with_p0_and_unfixed(**kw) -> dict:
            rr = int(kw.get("revision_round") or 1)
            c1_calls.append({"rr": rr, "retry": bool(kw.get("contradiction_retry"))})
            if rr == 1:
                return {
                    "ok": True, "gateway": "codex_local", "model": "gpt-6.3-astra", "tokens_used": 80,
                    "parsed": {"vote": "revise", "confidence": 0.9, "rationale": "Missing check", "required_fixes": ["Fix null handling in add()"]},
                }
            return {
                "ok": True, "gateway": "codex_local", "model": "gpt-6.3-astra", "tokens_used": 80,
                "parsed": {
                    "vote": "approve",
                    "confidence": 0.95,
                    "rationale": "Looks fine",
                    "pinned_fixes_status": [{"id": "F1", "status": "unfixed", "note": "Still missing"}],
                    "verified_regressions": [{"severity": "P0", "evidence": "src/app.py:2 crashes on None", "fix": "Add None check"}],
                },
            }

        r1 = self.director.run_cycle(
            self.sample_slug,
            opportunity_id=opp1["id"],
            force_resource=True,
            max_revision_rounds=2,
            pre_critic_invoke_fn=_pre_ok,
            executor_fn=_builder_edits_app,
            benchmark_fn=self._passing_bench,
            critic_invoke_fn=_critic_approve_with_p0_and_unfixed,
            post_merge_verify_fn=lambda *a: {"ok": True},
        )
        self.assertFalse(r1.get("merged"), f"MUST NOT merge when P0 & F1 unfixed: {r1}")
        self.assertEqual(r1["outcome_class"], OUTCOME_NEEDS_REVISION)
        self.assertEqual(r1["cycle"]["failure_reason"], "contradictory_critic_approval")
        self.assertTrue(r1["cycle"]["checkpoint_path"] and Path(r1["cycle"]["checkpoint_path"]).is_file())
        self.assertEqual(c1_calls, [{"rr": 1, "retry": False}, {"rr": 2, "retry": False}, {"rr": 2, "retry": True}])

        # Case 2: AI votes approve while leaving pinned_fixes_status empty/omitted -> re-eval 1x -> still missing F1 -> NEEDS_REVISION + checkpoint!
        opp2 = self._seed_opp("r2_p0_approve_omitted_f1", paths=["src/app.py"])
        c2_calls: list[dict] = []

        def _critic_approve_omitted_f1(**kw) -> dict:
            rr = int(kw.get("revision_round") or 1)
            c2_calls.append({"rr": rr, "retry": bool(kw.get("contradiction_retry"))})
            if rr == 1:
                return {
                    "ok": True, "gateway": "codex_local", "model": "gpt-6.3-astra", "tokens_used": 80,
                    "parsed": {"vote": "revise", "confidence": 0.9, "rationale": "Fix add", "required_fixes": ["Handle invalid inputs"]},
                }
            return {
                "ok": True, "gateway": "codex_local", "model": "gpt-6.3-astra", "tokens_used": 80,
                "parsed": {"vote": "approve", "confidence": 0.95, "rationale": "Looks good", "pinned_fixes_status": []},
            }

        r2 = self.director.run_cycle(
            self.sample_slug,
            opportunity_id=opp2["id"],
            force_resource=True,
            max_revision_rounds=2,
            pre_critic_invoke_fn=_pre_ok,
            executor_fn=_builder_edits_app,
            benchmark_fn=self._passing_bench,
            critic_invoke_fn=_critic_approve_omitted_f1,
            post_merge_verify_fn=lambda *a: {"ok": True},
        )
        self.assertFalse(r2.get("merged"), f"MUST NOT merge when F1 status is omitted: {r2}")
        self.assertEqual(r2["outcome_class"], OUTCOME_NEEDS_REVISION)
        self.assertEqual(r2["cycle"]["failure_reason"], "contradictory_critic_approval")
        self.assertTrue(r2["cycle"]["checkpoint_path"] and Path(r2["cycle"]["checkpoint_path"]).is_file())
        self.assertEqual(c2_calls, [{"rr": 1, "retry": False}, {"rr": 2, "retry": False}, {"rr": 2, "retry": True}])

        # Case 2b: Contradictory approve resolved cleanly on the 1 re-evaluation -> merges!
        opp2b = self._seed_opp("r2_p0_approve_resolved_on_retry", paths=["src/app.py"])

        def _critic_resolves_on_retry(**kw) -> dict:
            rr = int(kw.get("revision_round") or 1)
            if rr == 1:
                return {
                    "ok": True, "gateway": "codex_local", "model": "gpt-6.3-astra", "tokens_used": 80,
                    "parsed": {"vote": "revise", "confidence": 0.9, "rationale": "Fix add", "required_fixes": ["Handle None"]},
                }
            if not kw.get("contradiction_retry"):
                return {
                    "ok": True, "gateway": "codex_local", "model": "gpt-6.3-astra", "tokens_used": 80,
                    "parsed": {"vote": "approve", "confidence": 0.95, "rationale": "Forgot F1"},
                }
            return {
                "ok": True, "gateway": "codex_local", "model": "gpt-6.3-astra", "tokens_used": 80,
                "parsed": {
                    "vote": "approve", "confidence": 0.96, "rationale": "Confirmed F1 fixed",
                    "pinned_fixes_status": [{"id": "F1", "status": "fixed", "note": "Verified"}],
                },
            }

        r2b = self.director.run_cycle(
            self.sample_slug,
            opportunity_id=opp2b["id"],
            force_resource=True,
            max_revision_rounds=2,
            pre_critic_invoke_fn=_pre_ok,
            executor_fn=_builder_edits_app,
            benchmark_fn=self._passing_bench,
            critic_invoke_fn=_critic_resolves_on_retry,
            post_merge_verify_fn=lambda *a: {"ok": True},
        )
        self.assertTrue(r2b.get("merged"), f"Resolved re-eval should merge cleanly: {r2b}")

        # Case 3: AI votes revise with P0 regression having SHORT fix/evidence text (<6 chars) -> MUST NOT clamp to approve or defer P0!
        opp3 = self._seed_opp("r2_p0_short_fix_text", paths=["src/app.py"])

        def _critic_short_p0_revise(**kw) -> dict:
            rr = int(kw.get("revision_round") or 1)
            if rr == 1:
                return {
                    "ok": True, "gateway": "codex_local", "model": "gpt-6.3-astra", "tokens_used": 80,
                    "parsed": {"vote": "revise", "confidence": 0.9, "rationale": "Fix add", "required_fixes": ["Add guard"]},
                }
            return {
                "ok": True, "gateway": "codex_local", "model": "gpt-6.3-astra", "tokens_used": 80,
                "parsed": {
                    "vote": "revise",
                    "confidence": 0.95,
                    "rationale": "F1 fixed but introduced P0 crash",
                    "pinned_fixes_status": [{"id": "F1", "status": "fixed", "note": "Guard added"}],
                    "verified_regressions": [{"severity": "P0", "evidence": "bug", "fix": "null"}],
                },
            }

        r3 = self.director.run_cycle(
            self.sample_slug,
            opportunity_id=opp3["id"],
            force_resource=True,
            max_revision_rounds=1,  # 2 total rounds -> exhausts on Round 2
            pre_critic_invoke_fn=_pre_ok,
            executor_fn=_builder_edits_app,
            benchmark_fn=self._passing_bench,
            critic_invoke_fn=_critic_short_p0_revise,
            post_merge_verify_fn=lambda *a: {"ok": True},
        )
        self.assertFalse(r3.get("merged"), f"Short P0 regression MUST NEVER be clamped to approve: {r3}")
        self.assertEqual(r3["outcome_class"], OUTCOME_NEEDS_REVISION)
        cv3 = r3["cycle"]["council_verdict"]
        self.assertNotIn("null", cv3.get("deferred_improvements") or [])
        self.assertTrue(any(v.get("has_p0_p1_blocker") for v in (cv3.get("votes") or [])))

    # ── Round 2 P0-2: Strict Git Diff File Scope Guard ──

    def test_09_file_scope_guard_blocks_out_of_scope_edits_allows_new_tests_and_explicit_expansion(self) -> None:
        self._seed_gateways("agy_local", "codex_local")

        def _pre_ok(**kw) -> dict:
            return {
                "ok": True, "gateway": "codex_local", "model": "gpt-6.3-astra", "tokens_used": 40,
                "parsed": {
                    "decision": "proceed",
                    "risk_level": "low",
                    "analysis": "Only touch src/app.py",
                    "guardrails": [],
                    "narrowed_target_paths": ["src/app.py"],
                },
            }

        # 1. Task assigned ONLY src/app.py, Builder modifies src/other.py -> MUST BE BLOCKED (NEVER merge!)
        opp_oos = self._seed_opp("r2_scope_oos", paths=["src/app.py"])

        def _rogue_builder(wt_p: Path, o: dict, ag: list, pr: dict) -> dict:
            (wt_p / "src" / "other.py").write_text("def mul(a, b):\n    # rogue out-of-scope edit\n    return a * b\n", encoding="utf-8")
            return {"ok": True, "tokens_used": 500}

        r_oos = self.director.run_cycle(
            self.sample_slug,
            opportunity_id=opp_oos["id"],
            force_resource=True,
            max_revision_rounds=0,
            pre_critic_invoke_fn=_pre_ok,
            executor_fn=_rogue_builder,
            benchmark_fn=self._passing_bench,
            council_fn=lambda **kw: {"passed": True, "approved": True, "score_pct": 100.0, "votes": []},
            post_merge_verify_fn=lambda *a: {"ok": True},
        )
        self.assertFalse(r_oos.get("merged"), f"Out-of-scope edit MUST NOT merge: {r_oos}")
        self.assertEqual(r_oos["outcome_class"], OUTCOME_REJECTED)
        self.assertEqual(r_oos["cycle"]["failure_reason"], "out_of_scope_file_edit")
        viols = (r_oos["cycle"].get("immutable_guard") or {}).get("violations") or []
        self.assertTrue(any(v.get("code") == "outside_kaizen_scope" and v.get("path") == "src/other.py" for v in viols))

        # 2. Repair round: Round 1 edits src/other.py -> auto-reverted & scope_violation feedback sent; Round 2 edits src/app.py -> merges!
        opp_rep = self._seed_opp("r2_scope_repair", paths=["src/app.py"])
        seen_fb: list[dict] = []

        def _repairing_builder(wt_p: Path, o: dict, ag: list, pr: dict) -> dict:
            rr = int(o.get("revision_round") or 1)
            if rr == 1:
                (wt_p / "src" / "other.py").write_text("def mul(a, b):\n    # accidental edit\n    return a * b\n", encoding="utf-8")
            else:
                seen_fb.append(dict(o.get("revision_feedback") or {}))
                # Verify src/other.py was cleanly reverted!
                self.assertNotIn("accidental edit", (wt_p / "src" / "other.py").read_text(encoding="utf-8"))
                (wt_p / "src" / "app.py").write_text("def add(a, b):\n    # in-scope edit\n    return a + b\n", encoding="utf-8")
            return {"ok": True, "tokens_used": 400}

        r_rep = self.director.run_cycle(
            self.sample_slug,
            opportunity_id=opp_rep["id"],
            force_resource=True,
            max_revision_rounds=1,
            pre_critic_invoke_fn=_pre_ok,
            executor_fn=_repairing_builder,
            benchmark_fn=self._passing_bench,
            council_fn=lambda **kw: {"passed": True, "approved": True, "score_pct": 100.0, "votes": []},
            post_merge_verify_fn=lambda *a: {"ok": True},
        )
        self.assertTrue(r_rep.get("merged"), r_rep)
        self.assertEqual(len(seen_fb), 1)
        self.assertEqual(seen_fb[0].get("kind"), "scope_violation")

        # 3. Brand-new standalone regression test file alongside in-scope src/app.py IS permitted!
        opp_test = self._seed_opp("r2_scope_new_test", paths=["src/app.py"])

        def _builder_with_new_test(wt_p: Path, o: dict, ag: list, pr: dict) -> dict:
            (wt_p / "src" / "app.py").write_text("def add(a, b):\n    # with new test\n    return a + b\n", encoding="utf-8")
            (wt_p / "tests" / "test_add_extra.py").write_text(
                "import unittest\nfrom src.app import add\nclass T2(unittest.TestCase):\n    def test_zero(self): self.assertEqual(add(0, 0), 0)\n",
                encoding="utf-8",
            )
            return {"ok": True, "tokens_used": 400}

        r_new_test = self.director.run_cycle(
            self.sample_slug,
            opportunity_id=opp_test["id"],
            force_resource=True,
            max_revision_rounds=0,
            pre_critic_invoke_fn=_pre_ok,
            executor_fn=_builder_with_new_test,
            benchmark_fn=self._passing_bench,
            council_fn=lambda **kw: {"passed": True, "approved": True, "score_pct": 100.0, "votes": []},
            post_merge_verify_fn=lambda *a: {"ok": True},
        )
        self.assertTrue(r_new_test.get("merged"), f"Additive new test file should be allowed: {r_new_test}")

        # 4. Explicit scope expansion approval (with zero sibling lock conflict) locks path & allows merge!
        opp_exp = self._seed_opp("r2_scope_explicit_expand", paths=["src/app.py"])
        r_exp = self.director.run_cycle(
            self.sample_slug,
            opportunity_id=opp_exp["id"],
            force_resource=True,
            max_revision_rounds=0,
            pre_critic_invoke_fn=_pre_ok,
            executor_fn=_rogue_builder,
            benchmark_fn=self._passing_bench,
            council_fn=lambda **kw: {"passed": True, "approved": True, "score_pct": 100.0, "votes": []},
            post_merge_verify_fn=lambda *a: {"ok": True},
            scope_expansion_invoke_fn=lambda **kw: {
                "ok": True, "tokens_used": 50,
                "parsed": {"scope_expansion_approved": True, "approved_target_paths": ["src/app.py", "src/other.py"]},
            },
        )
        self.assertTrue(r_exp.get("merged"), f"Explicitly approved scope expansion should merge: {r_exp}")

    # ── Round 2 P1-1: Respect cooldown_until, Exponential Backoff & Gateway Slot Gating ──

    def test_10_cooldown_respected_exponential_backoff_and_other_task_selection(self) -> None:
        from datetime import datetime, timedelta, timezone

        # Seed two Factory opportunities: one failed in active future cooldown (+5m), one open eligible task
        seeded = self.director._upsert_opportunities(
            "factory",
            [
                {
                    "fingerprint": "cd_failed_task",
                    "axis": "energy",
                    "playbook_key": "energy-architecture-hardener",
                    "category": "factory_reliability_fix",
                    "title": "Failed factory task cooling down",
                    "target_paths": ["dashboard/control_plane/db.py"],
                    "expected_gain_pct": 25.0,
                    "estimated_tokens": 50000,
                    "roi_score": 9.0,
                },
                {
                    "fingerprint": "cd_other_open_task",
                    "axis": "energy",
                    "playbook_key": "energy-architecture-hardener",
                    "category": "factory_reliability_fix",
                    "title": "Other eligible open factory task",
                    "target_paths": ["dashboard/control_plane/kpi.py"],
                    "expected_gain_pct": 20.0,
                    "estimated_tokens": 50000,
                    "roi_score": 5.0,
                },
            ],
        )
        by_fp = {o["fingerprint"]: o for o in seeded}
        now = datetime.now(timezone.utc)
        future_cd = (now + timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        with self.db.transaction() as conn:
            conn.execute(
                """
                INSERT INTO kaizen_cycles (
                    id, project_slug, opportunity_id, axis, playbook_key, merge_policy,
                    status, outcome_class, summary, started_at, created_at
                ) VALUES ('kcyc_cd_1', 'factory', ?, 'energy', 'energy-architecture-hardener',
                          'auto_merge_main', 'failed', 'NEEDS_REVISION', 'Needs revision', ?, ?)
                """,
                (by_fp["cd_failed_task"]["id"], now.strftime("%Y-%m-%dT%H:%M:%S.%fZ"), now.strftime("%Y-%m-%dT%H:%M:%S.%fZ")),
            )
            conn.execute(
                """
                UPDATE kaizen_opportunities
                   SET status = 'cooldown', last_cycle_id = 'kcyc_cd_1', attempt_count = 1, cooldown_until = ?
                 WHERE id = ?
                """,
                (future_cd, by_fp["cd_failed_task"]["id"]),
            )

        # Next plan MUST respect cooldown_until (NOT wipe it!) and pick the OTHER eligible open task instead!
        with self.db.transaction() as conn:
            planned, reason = self.director._plan_opportunities(conn, "factory", 2, set())
            self.assertEqual(reason, "")
            self.assertEqual([r["id"] for r in planned], [by_fp["cd_other_open_task"]["id"]])
            cd_row = conn.execute(
                "SELECT status, cooldown_until FROM kaizen_opportunities WHERE id = ?",
                (by_fp["cd_failed_task"]["id"],),
            ).fetchone()
            self.assertEqual(cd_row["status"], "cooldown", "Active cooldown MUST NOT be wiped!")
            self.assertEqual(cd_row["cooldown_until"], future_cd)

        # Verify exponential backoff grows across consecutive retryable failures (attempt 1 -> 2m, attempt 2 -> 4m, attempt 3 -> 8m)
        prof_f = self.director.get_or_create_profile("factory")
        opp_bo = by_fp["cd_other_open_task"]
        cd_minutes_seen: list[float] = []
        for att in (1, 2, 3):
            cid = f"kcyc_bo_{att}"
            t_now = datetime.now(timezone.utc)
            iso_now = t_now.strftime("%Y-%m-%dT%H:%M:%S.%fZ")
            with self.db.transaction() as conn:
                conn.execute(
                    "UPDATE kaizen_opportunities SET status = 'running', attempt_count = ? WHERE id = ?",
                    (att, opp_bo["id"]),
                )
                conn.execute(
                    """
                    INSERT INTO kaizen_cycles (
                        id, project_slug, opportunity_id, axis, playbook_key, merge_policy,
                        status, started_at, created_at
                    ) VALUES (?, 'factory', ?, 'energy', 'energy-architecture-hardener', 'auto_merge_main', 'running', ?, ?)
                    """,
                    (cid, opp_bo["id"], iso_now, iso_now),
                )
            self.director._finalize_discard(
                cid, "factory", opp_bo, prof_f,
                status="failed", outcome_class=OUTCOME_NEEDS_REVISION,
                failure_reason="council_revise_exhausted", reason="Needs revision",
                tokens_used=100, t0=time.monotonic(),
            )
            with self.db.connection() as conn:
                cu = conn.execute("SELECT cooldown_until FROM kaizen_opportunities WHERE id = ?", (opp_bo["id"],)).fetchone()["cooldown_until"]
            dt_cu = datetime.fromisoformat(cu.replace("Z", "+00:00"))
            cd_minutes_seen.append((dt_cu - t_now).total_seconds() / 60.0)
        self.assertLess(cd_minutes_seen[0], cd_minutes_seen[1])
        self.assertLess(cd_minutes_seen[1], cd_minutes_seen[2])
        self.assertAlmostEqual(cd_minutes_seen[0], 2.0, delta=0.5)
        self.assertAlmostEqual(cd_minutes_seen[1], 4.0, delta=0.5)
        self.assertAlmostEqual(cd_minutes_seen[2], 8.0, delta=0.5)

        # Gateway/governor slot gating: _wait_for_governor_slot returns False cleanly when 0 slots are free!
        with mock.patch.object(self.gov, "available_slots", return_value=(0, {"ram_pressure_level": "warn"})):
            ok_slot, free_cnt = self.director._wait_for_governor_slot(kind="worker", max_wait_seconds=0.0)
            self.assertFalse(ok_slot)
            self.assertEqual(free_cnt, 0)

    # ── Round 2 P1-2: Recurring Baseline Error & Verification Required Before `healthy` ──

    def test_11_baseline_recurrence_creates_new_fix_and_head_move_requires_recheck(self) -> None:
        t1 = get_worktree_tree_sha(self.sample_dir, ref="HEAD")
        self._seed_opp("r2_bl_normal", title="Normal task", paths=["src/other.py"])

        # 1. Error A occurs on tree T1 -> spawns fix_1
        c1 = self.director._record_baseline_failure_and_coordinate(
            self.sample_slug,
            tree_sha=t1,
            base_sha="HEAD",
            verify_command="python3 -m unittest discover -s tests",
            error_summary="Baseline failed error A on T1",
            output_tail="FAIL: test_add (tests.test_app.T)\nAssertionError: 4 != 5 in src/app.py",
            failure_signature="test_add",
        )
        fix1_id = c1["fix_opportunity_id"]
        self.assertTrue(fix1_id)

        # 2. fix_1 gets merged & baseline becomes healthy
        self.director._set_opportunity_state(fix1_id, status="merged", cycle_id="kcyc_fix1")
        self.director._record_baseline_healthy(self.sample_slug, tree_sha=t1, base_sha="HEAD", verify_command="python3 -m unittest discover -s tests")
        self.assertEqual(self.director.get_baseline_health(self.sample_slug)["status"], "healthy")

        # 3. Later commit produces tree T2 where the EXACT SAME error A recurs!
        (self.sample_dir / "src" / "app.py").write_text("def add(a, b):\n    return a - b  # regression A\n", encoding="utf-8")
        _git(self.sample_dir, "add", "src/app.py")
        _git(self.sample_dir, "commit", "-m", "reintroduce error A")
        t2 = get_worktree_tree_sha(self.sample_dir, ref="HEAD")
        self.assertNotEqual(t1, t2)

        c2 = self.director._record_baseline_failure_and_coordinate(
            self.sample_slug,
            tree_sha=t2,
            base_sha="HEAD",
            verify_command="python3 -m unittest discover -s tests",
            error_summary="Baseline failed error A again on T2",
            output_tail="FAIL: test_add (tests.test_app.T)\nAssertionError: -1 != 5 in src/app.py",
            failure_signature="test_add",
        )
        fix2_id = c2["fix_opportunity_id"]
        self.assertTrue(fix2_id)
        self.assertNotEqual(fix2_id, fix1_id, "Recurrence on T2 MUST create a brand-new fix task instead of reusing merged fix1!")

        # Old fix1 stays merged in history; planner schedules NEW fix2 (NOT baseline_failed_awaiting_manual_fix!)
        with self.db.transaction() as conn:
            self.assertEqual(conn.execute("SELECT status FROM kaizen_opportunities WHERE id = ?", (fix1_id,)).fetchone()["status"], "merged")
            planned, reason = self.director._plan_opportunities(conn, self.sample_slug, 2, set())
            self.assertEqual(reason, "")
            self.assertEqual([r["id"] for r in planned], [fix2_id])

        # 4. External commit moves HEAD to T3 (STILL broken!) -> _plan_opportunities MUST NOT flip baseline to 'healthy'!
        (self.sample_dir / "src" / "other.py").write_text("def mul(a, b):\n    # unrelated edit\n    return a * b\n", encoding="utf-8")
        _git(self.sample_dir, "add", "src/other.py")
        _git(self.sample_dir, "commit", "-m", "unrelated edit while tests still fail")
        t3 = get_worktree_tree_sha(self.sample_dir, ref="HEAD")
        self.assertNotEqual(t2, t3)

        with self.db.transaction() as conn:
            planned_t3, reason_t3 = self.director._plan_opportunities(conn, self.sample_slug, 2, set())
            self.assertEqual(planned_t3, [])
            self.assertEqual(reason_t3, "baseline_needs_recheck")
        self.assertEqual(self.director.get_baseline_health(self.sample_slug)["status"], "failed", "HEAD move without verification MUST NOT mark baseline healthy!")

        # 5. recheck_baseline_health() runs real verify on broken T3 -> stays failed & updates tree_sha=t3!
        rc_fail = self.director.recheck_baseline_health(self.sample_slug)
        self.assertFalse(rc_fail["ok"])
        self.assertEqual(rc_fail["status"], "failed")
        self.assertEqual(self.director.get_baseline_health(self.sample_slug)["tree_sha"], t3)

        # 6. Fix src/app.py on T4 -> recheck_baseline_health() passes verify -> ONLY NOW transitions to 'healthy'!
        (self.sample_dir / "src" / "app.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
        _git(self.sample_dir, "add", "src/app.py")
        _git(self.sample_dir, "commit", "-m", "fix add")
        rc_ok = self.director.recheck_baseline_health(self.sample_slug)
        self.assertTrue(rc_ok["ok"])
        self.assertEqual(rc_ok["status"], "healthy")
        self.assertEqual(self.director.get_baseline_health(self.sample_slug)["status"], "healthy")

    # ── Round 2 P2: Migration 024 Historical Reclassification & Factory-Scoped Health ──

    def test_12_migration_024_history_reclassification_and_factory_scoped_metrics(self) -> None:
        mig_sql = (ROOT / "dashboard" / "control_plane" / "migrations" / "024_kaizen_history_reclassification.sql").read_text(encoding="utf-8")
        now_iso = "2026-12-13T12:00:00.000000Z"

        # Seed legacy historical rows matching the pre-024 live factory.db state
        with self.db.transaction() as conn:
            # Opportunities: 1 auto-merged, 1 directly-fixed (merged with 0 merged cycles), 1 open with blank root_cause_key
            conn.execute(
                """
                INSERT INTO kaizen_opportunities (
                    id, project_slug, axis, playbook_key, category, title, description,
                    target_paths_json, evidence_json, expected_gain_pct, estimated_tokens,
                    roi_score, status, fingerprint, root_cause_key, resolution_kind, created_at, updated_at
                ) VALUES
                  ('kopp_m24_auto', 'factory', 'energy', 'energy-architecture-hardener', 'factory_reliability_fix',
                   'Auto merged opp', '', '["dashboard/control_plane/db.py"]', '{}', 15, 50000, 3.0, 'merged', 'fp_m24_auto', '', '', ?, ?),
                  ('kopp_m24_direct', 'factory', 'energy', 'energy-architecture-hardener', 'factory_website_flow_hardening',
                   'Directly resolved opp outside Kaizen', '', '["dashboard/control_plane/mission_engine.py"]', '{}', 20, 50000, 4.0, 'merged', 'fp_m24_direct', '', '', ?, ?),
                  ('kopp_m24_open', 'factory', 'energy', 'energy-architecture-hardener', 'critic_suggestion',
                   'Truyền đầy đủ required_fixes giữa các vòng phản biện', '', '["dashboard/control_plane/autonomous_director.py"]', '{}', 12, 50000, 2.0, 'open', 'fp_m24_open', '', '', ?, ?)
                """,
                (now_iso, now_iso, now_iso, now_iso, now_iso, now_iso),
            )
            # Cycles: 1 merged, 1 mandatory_critic_failed (REJECTED), 1 missing_worktree (REJECTED),
            # 1 revise-only (REJECTED), 1 true reject (REJECTED), 2 DEFERRED (restart + concurrency), 1 other-project REJECTED
            conn.execute(
                """
                INSERT INTO kaizen_cycles (
                    id, project_slug, opportunity_id, axis, playbook_key, merge_policy,
                    status, outcome_class, failure_reason, summary,
                    immutable_guard_json, council_verdict_json, tokens_used, started_at, created_at
                ) VALUES
                  ('kcyc_m24_merged', 'factory', 'kopp_m24_auto', 'energy', 'energy-architecture-hardener', 'auto_merge_main',
                   'merged', 'MERGED', '', 'Merged ok', '{}', '{}', 100000, ?, ?),
                  ('kcyc_m24_mand', 'factory', 'kopp_m24_open', 'energy', 'energy-architecture-hardener', 'auto_merge_main',
                   'discarded', 'REJECTED', '', 'Consensus council rejected (66.7% <= 80.0%)', '{}',
                   '{"votes":[{"role_key":"astra","mandatory_critic_failed":true,"vote":"reject"}]}', 50000, ?, ?),
                  ('kcyc_m24_wt', 'factory', 'kopp_m24_open', 'energy', 'energy-architecture-hardener', 'auto_merge_main',
                   'discarded', 'REJECTED', '', 'Immutable verification harness violation',
                   '{"ok":false,"violations":[{"code":"missing_worktree","path":"/tmp/x"}]}', '{}', 40000, ?, ?),
                  ('kcyc_m24_rev', 'factory', 'kopp_m24_open', 'energy', 'energy-architecture-hardener', 'auto_merge_main',
                   'discarded', 'REJECTED', '', 'Consensus council rejected after 3 round(s) (66.7% <= 80.0%)', '{}',
                   '{"votes":[{"role_key":"astra","external_cli_reviewed":true,"vote":"revise"}]}', 80000, ?, ?),
                  ('kcyc_m24_true_rej', 'factory', 'kopp_m24_open', 'energy', 'energy-architecture-hardener', 'auto_merge_main',
                   'discarded', 'REJECTED', '', 'Consensus council rejected (50.0% <= 80.0%)', '{}',
                   '{"votes":[{"role_key":"astra","external_cli_reviewed":true,"vote":"reject"}]}', 60000, ?, ?),
                  ('kcyc_m24_def_rst', 'factory', 'kopp_m24_open', 'energy', 'energy-architecture-hardener', 'auto_merge_main',
                   'deferred', 'DEFERRED', '', 'Interrupted by server restart — requeued', '{}', '{}', 0, ?, ?),
                  ('kcyc_m24_def_cc', 'factory', 'kopp_m24_open', 'energy', 'energy-architecture-hardener', 'auto_merge_main',
                   'deferred', 'DEFERRED', '', 'Mandatory gpt-6.3-astra pre-execution analysis failed: Đã đạt giới hạn chạy đồng thời', '{}', '{}', 0, ?, ?),
                  ('kcyc_m24_other_proj', 'other-app', 'kopp_m24_open', 'time', 'turbo-speed-optimizer', 'auto_branch',
                   'discarded', 'REJECTED', '', 'Candidate has 1 failing test(s) (must be 0)', '{}', '{}', 90000, ?, ?)
                """,
                (now_iso,) * 16,
            )
        with self.db.connection() as conn:
            conn.executescript(mig_sql)

        with self.db.connection() as conn:
            by_id = {
                r["id"]: dict(r)
                for r in conn.execute("SELECT id, outcome_class, failure_reason FROM kaizen_cycles WHERE id LIKE 'kcyc_m24_%'").fetchall()
            }
            opps = {
                r["id"]: dict(r)
                for r in conn.execute("SELECT id, resolution_kind, root_cause_key FROM kaizen_opportunities WHERE id LIKE 'kopp_m24_%'").fetchall()
            }
            disc_cnt = conn.execute("SELECT total_discarded_cycles FROM kaizen_director_state WHERE id = 'global'").fetchone()["total_discarded_cycles"]

        self.assertEqual(by_id["kcyc_m24_mand"]["outcome_class"], "GATEWAY_UNAVAILABLE")
        self.assertEqual(by_id["kcyc_m24_mand"]["failure_reason"], "mandatory_critic_unavailable")
        self.assertEqual(by_id["kcyc_m24_wt"]["outcome_class"], "INFRA_ERROR")
        self.assertEqual(by_id["kcyc_m24_wt"]["failure_reason"], "worktree_infra_error")
        self.assertEqual(by_id["kcyc_m24_rev"]["outcome_class"], "NEEDS_REVISION")
        self.assertEqual(by_id["kcyc_m24_rev"]["failure_reason"], "council_revise_exhausted")
        self.assertEqual(by_id["kcyc_m24_true_rej"]["outcome_class"], "REJECTED")
        self.assertEqual(by_id["kcyc_m24_true_rej"]["failure_reason"], "council_rejected")
        self.assertEqual(by_id["kcyc_m24_def_rst"]["failure_reason"], "interrupted_restart")
        self.assertEqual(by_id["kcyc_m24_def_cc"]["failure_reason"], "concurrency_limit")
        self.assertEqual(opps["kopp_m24_auto"]["resolution_kind"], "auto_merged")
        self.assertEqual(opps["kopp_m24_direct"]["resolution_kind"], "direct_fixed")
        self.assertTrue(opps["kopp_m24_open"]["root_cause_key"].startswith("cluster:required_fixes_handoff::"))
        self.assertEqual(disc_cnt, 2)  # true_rej + other_proj

        # Factory self-optimizer `kaizen_health` isolates Factory cycles from `other-app` & counts direct_fixed!
        digest = collect_factory_self_signals(self.db, self.tmp_root, lookback_days=30)
        kh = digest["kaizen_health"]
        self.assertEqual(kh["project_slug"], "factory")
        self.assertEqual(kh["recent_cycles_total"], 7)  # excludes kcyc_m24_other_proj!
        self.assertEqual(kh["other_projects_cycles_total"], 1)
        self.assertEqual(kh["true_rejected_count"], 1)
        self.assertEqual(kh["needs_revision_count"], 1)
        self.assertEqual(kh["gateway_unavailable_count"], 1)
        self.assertEqual(kh["infra_error_count"], 1)
        self.assertEqual(kh["auto_merged_opportunities_count"], 1)
        self.assertEqual(kh["direct_fixed_opportunities_count"], 1)

    # ── Round 3 P0-1: Checkpoint Resume Enforces Pinned Fixes, Blocks Duplicate/Conflicting F1, Marks Fixed on Merge ──

    def test_13_checkpoint_resume_enforces_pinned_fixes_blocks_duplicate_statuses_and_marks_fixed_on_merge(self) -> None:
        self._seed_gateways("agy_local", "codex_local")
        opp = self._seed_opp("r3_ckpt_p0_resume", title="Checkpoint P0 enforcement", paths=["src/app.py"])

        def _pre_ok(**kw) -> dict:
            return {
                "ok": True, "gateway": "codex_local", "model": "gpt-6.3-astra", "tokens_used": 40,
                "parsed": {"decision": "proceed", "risk_level": "low", "analysis": "ok", "guardrails": []},
            }

        def _r1_builder(wt_p: Path, o: dict, ag: list, pr: dict) -> dict:
            (wt_p / "src" / "app.py").write_text("def add(a, b):\n    # r1 partial\n    return a + b\n", encoding="utf-8")
            return {"ok": True, "tokens_used": 400}

        # Cycle 1: Critic flags P0 blocker -> creates F1, exhausts round -> saves checkpoint & NEEDS_REVISION
        r1 = self.director.run_cycle(
            self.sample_slug,
            opportunity_id=opp["id"],
            force_resource=True,
            max_revision_rounds=0,
            pre_critic_invoke_fn=_pre_ok,
            executor_fn=_r1_builder,
            benchmark_fn=self._passing_bench,
            critic_invoke_fn=lambda **kw: {
                "ok": True, "gateway": "codex_local", "model": "gpt-6.3-astra", "tokens_used": 60,
                "parsed": {
                    "vote": "revise",
                    "confidence": 0.95,
                    "rationale": "P0 null deref bug",
                    "required_fixes": [],
                    "verified_regressions": [{"severity": "P0", "evidence": "src/app.py:1", "fix": "Guard None inputs in add"}],
                },
            },
        )
        self.assertEqual(r1["outcome_class"], OUTCOME_NEEDS_REVISION)
        self.assertTrue(r1["cycle"]["checkpoint_path"] and Path(r1["cycle"]["checkpoint_path"]).is_file())

        # Cycle 2 (resumed Round 1!): Builder does NOT fix F1; Critic approves while OMITTING F1 status -> MUST NOT merge!
        with self.db.transaction() as conn:
            conn.execute("UPDATE kaizen_opportunities SET status = 'open', cooldown_until = NULL, attempt_count = 1 WHERE id = ?", (opp["id"],))
        r2_calls: list[dict] = []

        def _critic_r2_omits_f1(**kw) -> dict:
            r2_calls.append({
                "rr": kw.get("revision_round"),
                "pinned": kw.get("pinned_required_fixes"),
                "retry": bool(kw.get("contradiction_retry")),
            })
            return {
                "ok": True, "gateway": "codex_local", "model": "gpt-6.3-astra", "tokens_used": 60,
                "parsed": {"vote": "approve", "confidence": 0.98, "rationale": "LGTM (forgot F1)"},
            }

        r2 = self.director.run_cycle(
            self.sample_slug,
            opportunity_id=opp["id"],
            force_resource=True,
            max_revision_rounds=0,
            pre_critic_invoke_fn=_pre_ok,
            executor_fn=lambda wt_p, o, ag, pr: {"ok": True, "tokens_used": 200},  # leaves resumed partial diff untouched!
            benchmark_fn=self._passing_bench,
            critic_invoke_fn=_critic_r2_omits_f1,
            post_merge_verify_fn=lambda *a: {"ok": True},
        )
        self.assertFalse(r2.get("merged"), f"Resumed Round 1 MUST NOT merge when F1 status is omitted: {r2}")
        self.assertEqual(r2["outcome_class"], OUTCOME_NEEDS_REVISION)
        self.assertEqual(r2["cycle"]["failure_reason"], "contradictory_critic_approval")
        self.assertEqual(len(r2_calls), 2, "Must trigger 1 contradiction re-evaluation on resumed Round 1")
        self.assertEqual(r2_calls[0]["rr"], 1)
        self.assertTrue(r2_calls[0]["pinned"])
        self.assertTrue(r2_calls[1]["retry"])

        # Cycle 3 (resumed Round 1!): Critic returns DUPLICATE/CONFLICTING F1 (`fixed` AND `unfixed`) -> MUST NOT merge!
        with self.db.transaction() as conn:
            conn.execute("UPDATE kaizen_opportunities SET status = 'open', cooldown_until = NULL, attempt_count = 1 WHERE id = ?", (opp["id"],))
        r3_calls: list[bool] = []

        def _critic_r3_conflicting_f1(**kw) -> dict:
            r3_calls.append(bool(kw.get("contradiction_retry")))
            return {
                "ok": True, "gateway": "codex_local", "model": "gpt-6.3-astra", "tokens_used": 60,
                "parsed": {
                    "vote": "approve",
                    "confidence": 0.97,
                    "rationale": "Conflicting status for F1",
                    "pinned_fixes_status": [
                        {"id": "F1", "status": "fixed", "note": "Looks ok"},
                        {"id": "F1", "status": "unfixed", "note": "Actually still broken"},
                    ],
                },
            }

        r3 = self.director.run_cycle(
            self.sample_slug,
            opportunity_id=opp["id"],
            force_resource=True,
            max_revision_rounds=0,
            pre_critic_invoke_fn=_pre_ok,
            executor_fn=lambda wt_p, o, ag, pr: {"ok": True, "tokens_used": 200},
            benchmark_fn=self._passing_bench,
            critic_invoke_fn=_critic_r3_conflicting_f1,
            post_merge_verify_fn=lambda *a: {"ok": True},
        )
        self.assertFalse(r3.get("merged"), f"Duplicate/conflicting F1 status MUST NOT merge: {r3}")
        self.assertEqual(r3["outcome_class"], OUTCOME_NEEDS_REVISION)
        self.assertEqual(r3["cycle"]["failure_reason"], "contradictory_critic_approval")
        self.assertEqual(r3_calls, [False, True])

        # Cycle 4 (resumed Round 1!): Builder fixes F1, Critic cleanly confirms F1 fixed -> merges AND records status='fixed'!
        with self.db.transaction() as conn:
            conn.execute("UPDATE kaizen_opportunities SET status = 'open', cooldown_until = NULL, attempt_count = 1 WHERE id = ?", (opp["id"],))
        def _r4_fix_builder(wt_p: Path, o: dict, ag: list, pr: dict) -> dict:
            (wt_p / "src" / "app.py").write_text(
                "def add(a, b):\n    if a is None or b is None:\n        return 0\n    return a + b\n",
                encoding="utf-8",
            )
            return {"ok": True, "tokens_used": 300}

        r4 = self.director.run_cycle(
            self.sample_slug,
            opportunity_id=opp["id"],
            force_resource=True,
            max_revision_rounds=0,
            pre_critic_invoke_fn=_pre_ok,
            executor_fn=_r4_fix_builder,
            benchmark_fn=self._passing_bench,
            critic_invoke_fn=lambda **kw: {
                "ok": True, "gateway": "codex_local", "model": "gpt-6.3-astra", "tokens_used": 60,
                "parsed": {
                    "vote": "approve",
                    "confidence": 0.99,
                    "rationale": "F1 verified fixed cleanly",
                    "pinned_fixes_status": [{"id": "F1", "status": "fixed", "note": "None guard added"}],
                },
            },
            post_merge_verify_fn=lambda *a: {"ok": True},
        )
        self.assertTrue(r4.get("merged"), f"Cleanly verified resumed fix should merge: {r4}")
        pinned_after = (r4["cycle"].get("council_verdict") or {}).get("pinned_required_fixes") or []
        self.assertEqual(len(pinned_after), 1)
        self.assertEqual(pinned_after[0]["id"], "F1")
        self.assertEqual(pinned_after[0]["status"], "fixed", f"Post-merge pinned status must be 'fixed', got: {pinned_after}")

    # ── Round 3 P0-2: narrowed_target_paths Cannot Disable, Widen, or Replace Base Scope ──

    def test_14_narrowed_target_paths_cannot_disable_or_replace_approved_scope(self) -> None:
        from control_plane.path_policy import validate_kaizen_immutable_harness

        self._seed_gateways("agy_local", "codex_local")

        def _rogue_edit_other(wt_p: Path, o: dict, ag: list, pr: dict) -> dict:
            (wt_p / "src" / "other.py").write_text("def mul(a, b):\n    # sneaky out of scope\n    return a * b\n", encoding="utf-8")
            return {"ok": True, "tokens_used": 300}

        for idx, bad_narrowed in enumerate((
            [""],
            ["./"],
            [".", "*", "**", "**/*", "/"],
            ["src/other.py"],
            ["src"],  # parent dir wider than file base scope src/app.py
        )):
            opp = self._seed_opp(f"r3_bad_narrowed_{idx}", paths=["src/app.py"])
            r = self.director.run_cycle(
                self.sample_slug,
                opportunity_id=opp["id"],
                force_resource=True,
                max_revision_rounds=0,
                pre_critic_invoke_fn=lambda bn=bad_narrowed, **kw: {
                    "ok": True, "gateway": "codex_local", "model": "gpt-6.3-astra", "tokens_used": 40,
                    "parsed": {
                        "decision": "proceed",
                        "risk_level": "low",
                        "analysis": "try to escape scope",
                        "guardrails": [],
                        "narrowed_target_paths": bn,
                    },
                },
                executor_fn=_rogue_edit_other,
                benchmark_fn=self._passing_bench,
                council_fn=lambda **kw: {"passed": True, "approved": True, "score_pct": 100.0, "votes": []},
                post_merge_verify_fn=lambda *a: {"ok": True},
            )
            self.assertFalse(r.get("merged"), f"narrowed_target_paths={bad_narrowed!r} MUST NOT bypass scope guard: {r}")
            self.assertEqual(r["outcome_class"], OUTCOME_REJECTED)
            self.assertEqual(r["cycle"]["failure_reason"], "out_of_scope_file_edit")
            if bad_narrowed == ["src/other.py"]:
                pre_c = (r["cycle"].get("council_verdict") or {}).get("pre_critique") or {}
                self.assertEqual(pre_c.get("ignored_out_of_scope_narrowed_paths"), ["src/other.py"])

        # Direct path_policy fail-closed check: passing explicit blank/dot-only allowed_target_paths still blocks edits!
        (self.sample_dir / "src" / "other.py").write_text("def mul(a, b):\n    # temp\n    return a * b\n", encoding="utf-8")
        try:
            verdict = validate_kaizen_immutable_harness(
                self.sample_dir,
                base_commit="HEAD",
                allowed_target_paths=["", "./"],
            )
            self.assertFalse(verdict["ok"])
            self.assertTrue(any(v.get("code") == "outside_kaizen_scope" for v in verdict["violations"]))
        finally:
            _git(self.sample_dir, "checkout", "--", "src/other.py")

        # Valid narrowing: base=["src/app.py", "src/other.py"], narrowed=["src/app.py"] -> editing src/other.py is STILL blocked!
        opp_narrow = self._seed_opp("r3_valid_narrow_blocks_other", paths=["src/app.py", "src/other.py"])
        r_narrow = self.director.run_cycle(
            self.sample_slug,
            opportunity_id=opp_narrow["id"],
            force_resource=True,
            max_revision_rounds=0,
            pre_critic_invoke_fn=lambda **kw: {
                "ok": True, "gateway": "codex_local", "model": "gpt-6.3-astra", "tokens_used": 40,
                "parsed": {
                    "decision": "refine_scope",
                    "risk_level": "low",
                    "analysis": "Only touch src/app.py",
                    "guardrails": [],
                    "narrowed_target_paths": ["src/app.py"],
                },
            },
            executor_fn=_rogue_edit_other,
            benchmark_fn=self._passing_bench,
            council_fn=lambda **kw: {"passed": True, "approved": True, "score_pct": 100.0, "votes": []},
            post_merge_verify_fn=lambda *a: {"ok": True},
        )
        self.assertFalse(r_narrow.get("merged"))
        self.assertEqual(r_narrow["cycle"]["failure_reason"], "out_of_scope_file_edit")

    # ── Round 3 P1: Healthy Baseline Retires Stale baseline_health_fix Tasks & Guards Builder Entry ──

    def test_15_baseline_healthy_retires_stale_fixes_and_guards_builder_entry(self) -> None:
        opp_norm = self._seed_opp("r3_bl_norm", title="Normal task", paths=["src/other.py"])

        # 1. Fail on T1 -> spawns fix1
        (self.sample_dir / "src" / "app.py").write_text("def add(a, b):\n    return a - b  # broken T1\n", encoding="utf-8")
        _git(self.sample_dir, "add", "src/app.py")
        _git(self.sample_dir, "commit", "-m", "break baseline T1")
        t1 = get_worktree_tree_sha(self.sample_dir, ref="HEAD")
        c1 = self.director._record_baseline_failure_and_coordinate(
            self.sample_slug,
            tree_sha=t1,
            base_sha="HEAD",
            verify_command="python3 -m unittest discover -s tests",
            error_summary="broken T1",
            output_tail="FAIL: test_add in src/app.py",
            failure_signature="test_add",
        )
        fix1_id = c1["fix_opportunity_id"]
        self.assertTrue(fix1_id)

        # 2. Move to T2 (still broken!) -> recheck spawns fix2 AND retires stale fix1!
        (self.sample_dir / "src" / "other.py").write_text("def mul(a, b):\n    # T2\n    return a * b\n", encoding="utf-8")
        _git(self.sample_dir, "add", "src/other.py")
        _git(self.sample_dir, "commit", "-m", "commit T2 still broken")
        rc_t2 = self.director.recheck_baseline_health(self.sample_slug)
        self.assertFalse(rc_t2["ok"])
        fix2_id = rc_t2["fix_opportunity_id"]
        self.assertTrue(fix2_id and fix2_id != fix1_id)

        with self.db.connection() as conn:
            st_fix1 = conn.execute("SELECT status FROM kaizen_opportunities WHERE id = ?", (fix1_id,)).fetchone()["status"]
            open_bl = conn.execute(
                "SELECT id FROM kaizen_opportunities WHERE project_slug = ? AND category = ? AND status = 'open'",
                (self.sample_slug, BASELINE_FIX_CATEGORY),
            ).fetchall()
        self.assertEqual(st_fix1, "superseded", "Old baseline_health_fix must be superseded when newer fix is created!")
        self.assertEqual([r["id"] for r in open_bl], [fix2_id])

        # 3. Even if an extra stray open baseline_health_fix exists, planner schedules ONLY bh['fix_opportunity_id'] (fix2)!
        stray = self._seed_opp("r3_stray_bl_fix", category=BASELINE_FIX_CATEGORY, title="[Baseline Fix] Stray old", paths=["src/app.py"], roi=9999.0)
        with self.db.transaction() as conn:
            planned_fail, reason_fail = self.director._plan_opportunities(conn, self.sample_slug, 4, set())
            self.assertEqual(reason_fail, "")
            self.assertEqual([r["id"] for r in planned_fail], [fix2_id])

        # 4. Fix baseline on T3 and verify -> _record_baseline_healthy retires ALL open/cooldown baseline_health_fix tasks!
        (self.sample_dir / "src" / "app.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
        _git(self.sample_dir, "add", "src/app.py")
        _git(self.sample_dir, "commit", "-m", "fix baseline T3")
        rc_t3 = self.director.recheck_baseline_health(self.sample_slug)
        self.assertTrue(rc_t3["ok"])
        self.assertEqual(self.director.get_baseline_health(self.sample_slug)["status"], "healthy")

        with self.db.connection() as conn:
            rem_open_bl = conn.execute(
                "SELECT id, status FROM kaizen_opportunities WHERE project_slug = ? AND category = ? AND status IN ('open', 'cooldown')",
                (self.sample_slug, BASELINE_FIX_CATEGORY),
            ).fetchall()
        self.assertEqual(rem_open_bl, [], f"Zero open/cooldown baseline fixes may remain after healthy: {rem_open_bl}")

        # Next planner call selects the normal task (NEVER a stale baseline_health_fix!)
        with self.db.transaction() as conn:
            planned_ok, reason_ok = self.director._plan_opportunities(conn, self.sample_slug, 4, set())
            self.assertEqual(reason_ok, "")
            self.assertEqual([r["id"] for r in planned_ok], [opp_norm["id"]])

        # 5. Direct run_cycle on a stale baseline_health_fix when baseline is already healthy -> stops at 0 tokens, Builder NEVER called!
        self.director.observe_project(self.sample_slug, run_checks=True, write_symbol_index=False)
        with self.db.transaction() as conn:
            conn.execute("UPDATE kaizen_opportunities SET status = 'open' WHERE id = ?", (stray["id"],))
        builder_called = []
        r_stale = self.director.run_cycle(
            self.sample_slug,
            opportunity_id=stray["id"],
            force_resource=True,
            executor_fn=lambda *a, **k: builder_called.append(True) or {"ok": True, "tokens_used": 999},
        )
        self.assertEqual(builder_called, [], "Builder MUST NOT be called for a stale baseline_health_fix on healthy baseline!")
        self.assertTrue(r_stale.get("skipped_stale_baseline_fix"), f"Unexpected r_stale: {r_stale}")
        self.assertEqual(r_stale["cycle"]["tokens_used"], 0)
        self.assertEqual(self.director.get_director_status()["director"]["total_discarded_cycles"], 0)
        with self.db.connection() as conn:
            st_stray = conn.execute("SELECT status, resolution_kind FROM kaizen_opportunities WHERE id = ?", (stray["id"],)).fetchone()
            self.assertEqual(st_stray["status"], "superseded")
            self.assertEqual(st_stray["resolution_kind"], "direct_fixed")

    # ── Round 4 Edge Case 1: Standard Task Checkpoint Resume + Failed Critic Gateway -> GATEWAY_UNAVAILABLE ──

    def test_16_standard_task_resume_with_unavailable_critic_gateway_never_merges(self) -> None:
        self._seed_gateways("agy_local", "claude_local")
        # Create a STANDARD (non-major) opportunity: dead_code_pruning, 1 file, small gain & tokens
        opp = self.director._upsert_opportunities(
            self.sample_slug,
            [{
                "axis": "space",
                "playbook_key": "space-lean-architect",
                "category": "dead_code_pruning",
                "title": "Prune unused helper in src/app.py",
                "description": "Standard non-major optimization",
                "target_paths": ["src/app.py"],
                "evidence": {},
                "expected_gain_pct": 5.0,
                "estimated_tokens": 10000,
                "roi_score": 3.0,
                "fingerprint": "r4_std_resume_gw_fail",
            }],
        )[0]
        self.assertFalse(classify_kaizen_decision_impact(opp)["is_major"], "Must be a standard (non-major) task")

        def _space_pass_bench(wt_p: Path, pr: dict, base: dict | None) -> dict:
            b = self._passing_bench(wt_p, pr, base)
            b["metrics"]["effective_loc"] = max(1, int(b["metrics"]["effective_loc"] * 0.8))
            b["metrics"]["space_score"] = 120.0
            b["metrics"]["composite_score"] = 110.0
            return b

        # Cycle 1: Critic flags P0 blocker -> F1 pinned & checkpoint saved (NEEDS_REVISION)
        def _c1_edit(wt_p: Path, o: dict, ag: list, pr: dict) -> dict:
            (wt_p / "src" / "app.py").write_text("def add(a, b):\n    # standard partial\n    return a + b\n", encoding="utf-8")
            return {"ok": True, "tokens_used": 300}

        r1 = self.director.run_cycle(
            self.sample_slug,
            opportunity_id=opp["id"],
            force_resource=True,
            max_revision_rounds=0,
            executor_fn=_c1_edit,
            benchmark_fn=_space_pass_bench,
            critic_invoke_fn=lambda **kw: {
                "ok": True, "gateway": "claude_local", "model": "claude-sonnet-4-5", "tokens_used": 50,
                "parsed": {
                    "vote": "revise",
                    "confidence": 0.95,
                    "rationale": "P0 edge case bug",
                    "required_fixes": ["[P0] Guard negative overflow in src/app.py"],
                },
            },
        )
        self.assertEqual(r1["outcome_class"], OUTCOME_NEEDS_REVISION)
        self.assertTrue(r1["cycle"]["checkpoint_path"] and Path(r1["cycle"]["checkpoint_path"]).is_file())

        # Cycle 2 (resumed!): Critic gateway is DOWN / fails -> standard task MUST NOT fall back to 100% deterministic merge!
        with self.db.transaction() as conn:
            conn.execute("UPDATE kaizen_opportunities SET status = 'open', cooldown_until = NULL, attempt_count = 1 WHERE id = ?", (opp["id"],))
        r2 = self.director.run_cycle(
            self.sample_slug,
            opportunity_id=opp["id"],
            force_resource=True,
            max_revision_rounds=0,
            executor_fn=lambda wt_p, o, ag, pr: {"ok": True, "tokens_used": 100},
            benchmark_fn=_space_pass_bench,
            critic_invoke_fn=lambda **kw: {
                "ok": False, "gateway": "claude_local", "model": "claude-sonnet-4-5",
                "tokens_used": 0, "parsed": {}, "error": "503 gateway unreachable",
            },
            post_merge_verify_fn=lambda *a: {"ok": True},
        )
        self.assertFalse(r2.get("merged"), f"Standard task with open F1 + unavailable critic MUST NOT merge: {r2}")
        self.assertEqual(r2["outcome_class"], OUTCOME_GATEWAY_UNAVAILABLE)
        self.assertEqual(r2["cycle"]["failure_reason"], "pinned_critic_unavailable")
        self.assertTrue(r2["cycle"]["checkpoint_path"] and Path(r2["cycle"]["checkpoint_path"]).is_file())
        self.assertEqual(self.director.get_director_status()["director"]["total_discarded_cycles"], 0)

    # ── Round 4 Edge Case 2: Later-Round P0/P1 in `required_fixes` Gets Pinned as F2 & Must Be Confirmed ──

    def test_17_later_round_p0_in_required_fixes_gets_pinned_and_must_be_confirmed_before_merge(self) -> None:
        self._seed_gateways("agy_local", "codex_local")

        def _pre_ok(**kw) -> dict:
            return {
                "ok": True, "gateway": "codex_local", "model": "gpt-6.3-astra", "tokens_used": 30,
                "parsed": {"decision": "proceed", "risk_level": "low", "analysis": "ok", "guardrails": []},
            }

        def _multi_builder(wt_p: Path, o: dict, ag: list, pr: dict) -> dict:
            rr = int(o.get("revision_round") or 1)
            (wt_p / "src" / "app.py").write_text(
                f"def add(a, b):\n    # {o['id']} round {rr}\n    return a + b\n",
                encoding="utf-8",
            )
            return {"ok": True, "tokens_used": 250}

        # Scenario A: Round 1 -> F1; Round 2 -> F1 fixed + NEW P0 in `required_fixes` -> pinned as F2;
        #             Round 3 -> critic approves confirming ONLY F1 (forgetting F2!) -> MUST BE BLOCKED!
        opp_a = self._seed_opp("r4_p0_req_fixes_block", category="factory_kaizen_meta_upgrade", title="[Meta-Kaizen] Fix A", paths=["src/app.py"])
        r3_seen_pinned: list = []

        def _critic_forgets_f2(**kw) -> dict:
            rr = int(kw.get("revision_round") or 1)
            if rr == 1:
                return {
                    "ok": True, "gateway": "codex_local", "model": "gpt-6.3-astra", "tokens_used": 40,
                    "parsed": {"vote": "revise", "confidence": 0.9, "rationale": "Need F1", "required_fixes": ["Fix F1 input validation"]},
                }
            if rr == 2:
                return {
                    "ok": True, "gateway": "codex_local", "model": "gpt-6.3-astra", "tokens_used": 40,
                    "parsed": {
                        "vote": "revise",
                        "confidence": 0.95,
                        "rationale": "F1 fixed, but found new P0 injection in required_fixes",
                        "pinned_fixes_status": [{"id": "F1", "status": "fixed", "note": "Validated"}],
                        "verified_regressions": [],
                        "required_fixes": ["[P0] Escape SQL parameter in query builder"],
                    },
                }
            r3_seen_pinned.append(list(kw.get("pinned_required_fixes") or []))
            return {
                "ok": True, "gateway": "codex_local", "model": "gpt-6.3-astra", "tokens_used": 40,
                "parsed": {
                    "vote": "approve",
                    "confidence": 0.96,
                    "rationale": "Confirmed F1 only (forgot F2!)",
                    "pinned_fixes_status": [{"id": "F1", "status": "fixed", "note": "Validated"}],
                },
            }

        res_a = self.director.run_cycle(
            self.sample_slug,
            opportunity_id=opp_a["id"],
            force_resource=True,
            max_revision_rounds=2,  # 3 rounds total
            pre_critic_invoke_fn=_pre_ok,
            executor_fn=_multi_builder,
            benchmark_fn=self._passing_bench,
            critic_invoke_fn=_critic_forgets_f2,
            post_merge_verify_fn=lambda *a: {"ok": True},
        )
        self.assertFalse(res_a.get("merged"), f"MUST NOT merge when Round-2 P0 required_fix (F2) is unconfirmed on Round 3: {res_a}")
        self.assertEqual(res_a["outcome_class"], OUTCOME_NEEDS_REVISION)
        self.assertEqual(res_a["cycle"]["failure_reason"], "contradictory_critic_approval")
        self.assertTrue(r3_seen_pinned and any(p.get("id") == "F2" for p in r3_seen_pinned[0]), f"Expected F2 pinned on Round 3: {r3_seen_pinned}")

        # Scenario B: Round 3 explicitly confirms BOTH F1 and F2 fixed -> merges cleanly with both recorded fixed!
        opp_b = self._seed_opp("r4_p0_req_fixes_pass", category="factory_kaizen_meta_upgrade", title="[Meta-Kaizen] Fix B", paths=["src/app.py"])

        def _critic_confirms_f1_and_f2(**kw) -> dict:
            rr = int(kw.get("revision_round") or 1)
            if rr == 1:
                return {
                    "ok": True, "gateway": "codex_local", "model": "gpt-6.3-astra", "tokens_used": 40,
                    "parsed": {"vote": "revise", "confidence": 0.9, "rationale": "Need F1", "required_fixes": ["Fix F1 validation"]},
                }
            if rr == 2:
                return {
                    "ok": True, "gateway": "codex_local", "model": "gpt-6.3-astra", "tokens_used": 40,
                    "parsed": {
                        "vote": "revise",
                        "confidence": 0.95,
                        "rationale": "F1 fixed, new P0 found",
                        "pinned_fixes_status": [{"id": "F1", "status": "fixed", "note": "Done"}],
                        "verified_regressions": [],
                        "required_fixes": ["[P0] Guard null pointer in parser"],
                    },
                }
            return {
                "ok": True, "gateway": "codex_local", "model": "gpt-6.3-astra", "tokens_used": 40,
                "parsed": {
                    "vote": "approve",
                    "confidence": 0.98,
                    "rationale": "Both F1 and F2 verified fixed",
                    "pinned_fixes_status": [
                        {"id": "F1", "status": "fixed", "note": "Done"},
                        {"id": "F2", "status": "fixed", "note": "Null guard added"},
                    ],
                },
            }

        res_b = self.director.run_cycle(
            self.sample_slug,
            opportunity_id=opp_b["id"],
            force_resource=True,
            max_revision_rounds=2,
            pre_critic_invoke_fn=_pre_ok,
            executor_fn=_multi_builder,
            benchmark_fn=self._passing_bench,
            critic_invoke_fn=_critic_confirms_f1_and_f2,
            post_merge_verify_fn=lambda *a: {"ok": True},
        )
        self.assertTrue(res_b.get("merged"), f"Should merge once both F1 & F2 are confirmed fixed: {res_b}")
        pinned_b = (res_b["cycle"].get("council_verdict") or {}).get("pinned_required_fixes") or []
        self.assertEqual([(p["id"], p["status"]) for p in pinned_b], [("F1", "fixed"), ("F2", "fixed")])

    # ── Round 4 Edge Case 3: Invalid/Empty Base target_paths (`["./"]`, `[""]`, `["*"]`) Blocked BEFORE Builder ──

    def test_18_invalid_empty_base_target_paths_blocked_before_builder(self) -> None:
        self._seed_gateways("agy_local", "codex_local")

        for idx, bad_base in enumerate((["./"], [""], ["*"], ["."], [])):
            # Seed malformed pre-037 scope row directly in DB to prove claim & pre-builder BOTH fail closed!
            oid = f"kopp_r4_bad_{idx}"
            now_b = "2026-12-01T00:00:00Z"
            with self.db.transaction() as conn:
                conn.execute(
                    """INSERT INTO kaizen_opportunities (
                           id, project_slug, axis, playbook_key, category, title, description,
                           target_paths_json, evidence_json, expected_gain_pct, estimated_tokens,
                           roi_score, fingerprint, status, governance_tier, approval_state, writer_epoch,
                           created_at, updated_at
                       ) VALUES (?, ?, 'space', 'space-lean-architect', 'dead_code_pruning', ?, 'Invalid scope test',
                                 ?, '{}', 5.0, 10000, 2.0, ?, 'open', 'auto', 'not_required', 37, ?, ?)""",
                    (oid, self.sample_slug, f"Bad base scope {idx}", json.dumps(bad_base), f"r4_bad_base_scope_{idx}", now_b, now_b),
                )
            opp = {"id": oid}
            builder_ran = []
            r = self.director.run_cycle(
                self.sample_slug,
                opportunity_id=opp["id"],
                force_resource=True,
                executor_fn=lambda wt_p, o, ag, pr: builder_ran.append(True) or (
                    (wt_p / "src" / "other.py").write_text("def mul(a, b):\n    return a * b + 1\n", encoding="utf-8")
                    and {"ok": True, "tokens_used": 400}
                ),
                benchmark_fn=self._passing_bench,
                council_fn=lambda **kw: {"passed": True, "approved": True, "score_pct": 100.0, "votes": []},
                post_merge_verify_fn=lambda *a: {"ok": True},
            )
            self.assertFalse(r.get("merged"), f"Invalid base scope {bad_base!r} MUST NOT merge: {r}")
            self.assertEqual(builder_ran, [], f"Builder MUST NOT be called when base scope {bad_base!r} normalizes to empty!")
            self.assertEqual(r["outcome_class"], OUTCOME_REJECTED)
            self.assertIn(
                r.get("reason") or (r.get("cycle") or {}).get("failure_reason"),
                ("empty_target_paths_denied", "invalid_target_paths_denied", "invalid_empty_target_scope"),
            )

        # Invalid base scope `["./"]` is quarantined at upsert (never enters Tier 1 auto queue);
        # valid base scope (`src/other.py`) with explicit scope expansion to `src/app.py` runs locked and merges!
        self.assertEqual(
            self.director._upsert_opportunities(
                self.sample_slug,
                [{
                    "axis": "energy",
                    "playbook_key": "energy-architecture-hardener",
                    "category": "factory_reliability_fix",
                    "title": "Invalid dot-slash base scope quarantined",
                    "description": "Quarantined scope test",
                    "target_paths": ["./"],
                    "evidence": {"opportunity_mode": "reliability_upgrade"},
                    "expected_gain_pct": 15.0,
                    "estimated_tokens": 20000,
                    "roi_score": 4.0,
                    "fingerprint": "r4_bad_base_scope_quarantined",
                }],
            ),
            [],
        )
        opp_ref = self.director._upsert_opportunities(
            self.sample_slug,
            [{
                "axis": "energy",
                "playbook_key": "energy-architecture-hardener",
                "category": "factory_reliability_fix",
                "title": "Refined from valid base scope",
                "description": "Refined scope test",
                "target_paths": ["src/other.py"],
                "evidence": {"opportunity_mode": "reliability_upgrade"},
                "expected_gain_pct": 15.0,
                "estimated_tokens": 20000,
                "roi_score": 4.0,
                "fingerprint": "r4_bad_base_scope_refined",
            }],
        )[0]

        def _edit_app_ok(wt_p: Path, o: dict, ag: list, pr: dict) -> dict:
            (wt_p / "src" / "app.py").write_text("def add(a, b):\n    # refined scope ok\n    return a + b\n", encoding="utf-8")
            return {"ok": True, "tokens_used": 200}

        r_ref = self.director.run_cycle(
            self.sample_slug,
            opportunity_id=opp_ref["id"],
            force_resource=True,
            max_revision_rounds=0,
            pre_critic_invoke_fn=lambda **kw: {
                "ok": True, "gateway": "codex_local", "model": "gpt-6.3-astra", "tokens_used": 30,
                "parsed": {"decision": "proceed", "risk_level": "low", "analysis": "ok", "guardrails": []},
            },
            scope_expansion_invoke_fn=lambda **kw: {
                "ok": True, "tokens_used": 20,
                "parsed": {"scope_expansion_approved": True, "approved_target_paths": ["src/app.py"]},
            },
            executor_fn=_edit_app_ok,
            benchmark_fn=self._passing_bench,
            council_fn=lambda **kw: {"passed": True, "approved": True, "score_pct": 100.0, "votes": []},
            post_merge_verify_fn=lambda *a: {"ok": True},
        )
        self.assertTrue(r_ref.get("merged"), f"Explicitly refined valid scope should allow Builder and merge: {r_ref}")

    # ── Round 5 Case 1: Markdown P0/P1 Formatting Normalized & Only Explicit P2/P3 Auto-Deferred ──

    def test_19_markdown_severity_p0_p1_never_ignored_and_only_explicit_p2_p3_deferred(self) -> None:
        from control_plane.autonomous_director import _extract_finding_severity, _inspect_critic_vote_consistency

        self.assertEqual(_extract_finding_severity("**P0**: Lỗi mất dữ liệu"), "P0")
        self.assertEqual(_extract_finding_severity("**P1**: Lỗi mất dữ liệu"), "P1")
        self.assertEqual(_extract_finding_severity("`P0` crash on empty input"), "P0")
        self.assertEqual(_extract_finding_severity("*P1* - race condition"), "P1")
        self.assertEqual(_extract_finding_severity("__P0__: data corruption"), "P0")
        self.assertEqual(_extract_finding_severity("**Critical**: token leak"), "P0")
        self.assertEqual(_extract_finding_severity("[P2] Clean up docstring"), "P2")

        # Direct consistency check: unlabelled/markdown verified_regressions stay blockers; ONLY explicit P2/P3 defer!
        insp = _inspect_critic_vote_consistency(
            {
                "vote": "revise",
                "pinned_fixes_status": [{"id": "F1", "status": "fixed"}],
                "verified_regressions": [
                    {"severity": "**P0**", "evidence": "a.py:1", "fix": "Fix crash"},
                    {"severity": "", "evidence": "a.py:2", "fix": "Unlabelled regression stays blocker"},
                    {"severity": "**P3**", "evidence": "a.py:3", "fix": "Minor style nit"},
                ],
                "required_fixes": ["**P1**: Fix memory leak"],
            },
            revision_round=2,
            pinned_ids={"F1": "Initial fix"},
        )
        self.assertEqual(len(insp["proven_regressions_out"]), 2)
        self.assertTrue(insp["has_p0_p1_in_req_fixes"])
        self.assertEqual(insp["nonblocking_deferred"], ["Minor style nit"])

        # End-to-end: Round 2 returns `**P0**: ...` and `**P1**: ...` in required_fixes after F1 is fixed -> MUST NOT clamp/merge!
        self._seed_gateways("agy_local", "codex_local")

        def _pre_ok(**kw) -> dict:
            return {
                "ok": True, "gateway": "codex_local", "model": "gpt-6.3-astra", "tokens_used": 20,
                "parsed": {"decision": "proceed", "risk_level": "low", "analysis": "ok", "guardrails": []},
            }

        for idx, md_fix in enumerate(("**P0**: Lỗi mất dữ liệu", "**P1**: Lỗi mất dữ liệu")):
            opp = self._seed_opp(f"r5_md_sev_{idx}", paths=["src/app.py"])

            def _builder(wt_p: Path, o: dict, ag: list, pr: dict) -> dict:
                rr = int(o.get("revision_round") or 1)
                (wt_p / "src" / "app.py").write_text(f"def add(a, b):\n    # {o['id']} r{rr}\n    return a + b\n", encoding="utf-8")
                return {"ok": True, "tokens_used": 200}

            def _md_critic(msg=md_fix, **kw) -> dict:
                rr = int(kw.get("revision_round") or 1)
                if rr == 1:
                    return {
                        "ok": True, "gateway": "codex_local", "model": "gpt-6.3-astra", "tokens_used": 30,
                        "parsed": {"vote": "revise", "confidence": 0.9, "rationale": "F1 needed", "required_fixes": ["Fix F1"]},
                    }
                return {
                    "ok": True, "gateway": "codex_local", "model": "gpt-6.3-astra", "tokens_used": 30,
                    "parsed": {
                        "vote": "revise",
                        "confidence": 0.95,
                        "rationale": "F1 fixed but found markdown severity blocker",
                        "pinned_fixes_status": [{"id": "F1", "status": "fixed", "note": "ok"}],
                        "verified_regressions": [],
                        "required_fixes": [msg],
                    },
                }

            res = self.director.run_cycle(
                self.sample_slug,
                opportunity_id=opp["id"],
                force_resource=True,
                max_revision_rounds=1,  # 2 rounds -> exhausts on Round 2
                pre_critic_invoke_fn=_pre_ok,
                executor_fn=_builder,
                benchmark_fn=self._passing_bench,
                critic_invoke_fn=_md_critic,
                post_merge_verify_fn=lambda *a: {"ok": True},
            )
            self.assertFalse(res.get("merged"), f"Markdown severity {md_fix!r} MUST NEVER be clamped/merged: {res}")
            self.assertEqual(res["outcome_class"], OUTCOME_NEEDS_REVISION)
            pinned_list = (res["cycle"].get("council_verdict") or {}).get("pinned_required_fixes") or []
            self.assertEqual(len(pinned_list), 2, f"Expected F2 pinned for {md_fix!r}, got: {pinned_list}")
            self.assertEqual(pinned_list[1]["id"], "F2")
            self.assertEqual(pinned_list[1]["status"], "open")

    # ── Round 5 Case 2: Full Pinned Ledger Stores >10 Fixes & Never Drops 11th P0 Blocker ──

    def test_20_more_than_ten_pinned_fixes_never_drops_11th_p0_blocker(self) -> None:
        from control_plane.autonomous_director import _select_pinned_fixes_for_prompt

        self._seed_gateways("agy_local", "codex_local")

        def _pre_ok(**kw) -> dict:
            return {
                "ok": True, "gateway": "codex_local", "model": "gpt-6.3-astra", "tokens_used": 20,
                "parsed": {"decision": "proceed", "risk_level": "low", "analysis": "ok", "guardrails": []},
            }

        def _builder(wt_p: Path, o: dict, ag: list, pr: dict) -> dict:
            rr = int(o.get("revision_round") or 1)
            (wt_p / "src" / "app.py").write_text(f"def add(a, b):\n    # {o['id']} r{rr}\n    return a + b\n", encoding="utf-8")
            return {"ok": True, "tokens_used": 200}

        ten_fixes = [f"Fix distinct issue number {i}" for i in range(1, 11)]
        all_ten_fixed = [{"id": f"F{i}", "status": "fixed", "note": "done"} for i in range(1, 11)]

        # Scenario A: Round 1 pins F1..F10; Round 2 confirms F1..F10 fixed + reports 11th P0 blocker (F11);
        #             Round 3 confirms ONLY F1..F10 (omitting F11!) -> MUST NOT merge, saves all 11 in checkpoint!
        opp_a = self._seed_opp("r5_11th_p0_block", paths=["src/app.py"])
        r3_pinned_seen: list = []

        def _critic_11th_omitted(**kw) -> dict:
            rr = int(kw.get("revision_round") or 1)
            if rr == 1:
                return {
                    "ok": True, "gateway": "codex_local", "model": "gpt-6.3-astra", "tokens_used": 30,
                    "parsed": {"vote": "revise", "confidence": 0.9, "rationale": "10 fixes", "required_fixes": ten_fixes},
                }
            if rr == 2:
                return {
                    "ok": True, "gateway": "codex_local", "model": "gpt-6.3-astra", "tokens_used": 30,
                    "parsed": {
                        "vote": "revise",
                        "confidence": 0.95,
                        "rationale": "F1..F10 fixed, but discovered 11th P0 crash!",
                        "pinned_fixes_status": all_ten_fixed,
                        "verified_regressions": [{"severity": "P0", "evidence": "src/app.py:2", "fix": "Fix eleventh P0 crash"}],
                    },
                }
            r3_pinned_seen.append([dict(p) for p in (kw.get("pinned_required_fixes") or [])])
            return {
                "ok": True, "gateway": "codex_local", "model": "gpt-6.3-astra", "tokens_used": 30,
                "parsed": {
                    "vote": "approve",
                    "confidence": 0.96,
                    "rationale": "Only confirmed F1..F10, forgot F11!",
                    "pinned_fixes_status": all_ten_fixed,
                },
            }

        res_a = self.director.run_cycle(
            self.sample_slug,
            opportunity_id=opp_a["id"],
            force_resource=True,
            max_revision_rounds=2,  # 3 rounds total
            pre_critic_invoke_fn=_pre_ok,
            executor_fn=_builder,
            benchmark_fn=self._passing_bench,
            critic_invoke_fn=_critic_11th_omitted,
            post_merge_verify_fn=lambda *a: {"ok": True},
        )
        self.assertFalse(res_a.get("merged"), f"11th P0 blocker (F11) MUST NOT be dropped or merged: {res_a}")
        self.assertEqual(res_a["outcome_class"], OUTCOME_NEEDS_REVISION)
        self.assertTrue(r3_pinned_seen and len(r3_pinned_seen[0]) == 11, f"Expected all 11 pinned fixes tracked: {r3_pinned_seen}")
        self.assertEqual(r3_pinned_seen[0][10]["id"], "F11")
        # Prompt display selector caps at 10 items and puts open F11 FIRST!
        prompt_view, hidden_open = _select_pinned_fixes_for_prompt(r3_pinned_seen[0], max_items=10)
        self.assertEqual(len(prompt_view), 10)
        self.assertEqual(hidden_open, 0)
        self.assertEqual(prompt_view[0]["id"], "F11")

        # Scenario B: Round 3 confirms F11 fixed -> merges cleanly with ALL 11 recorded fixed!
        opp_b = self._seed_opp("r5_11th_p0_pass", paths=["src/app.py"])

        def _critic_11th_confirmed(**kw) -> dict:
            rr = int(kw.get("revision_round") or 1)
            if rr == 1:
                return {
                    "ok": True, "gateway": "codex_local", "model": "gpt-6.3-astra", "tokens_used": 30,
                    "parsed": {"vote": "revise", "confidence": 0.9, "rationale": "10 fixes", "required_fixes": ten_fixes},
                }
            if rr == 2:
                return {
                    "ok": True, "gateway": "codex_local", "model": "gpt-6.3-astra", "tokens_used": 30,
                    "parsed": {
                        "vote": "revise",
                        "confidence": 0.95,
                        "rationale": "F1..F10 fixed, found 11th P0",
                        "pinned_fixes_status": all_ten_fixed,
                        "verified_regressions": [{"severity": "P0", "evidence": "src/app.py:2", "fix": "Fix eleventh P0 crash"}],
                    },
                }
            return {
                "ok": True, "gateway": "codex_local", "model": "gpt-6.3-astra", "tokens_used": 30,
                "parsed": {
                    "vote": "approve",
                    "confidence": 0.99,
                    "rationale": "F11 verified fixed cleanly",
                    "pinned_fixes_status": [{"id": "F11", "status": "fixed", "note": "Crash fixed"}],
                },
            }

        res_b = self.director.run_cycle(
            self.sample_slug,
            opportunity_id=opp_b["id"],
            force_resource=True,
            max_revision_rounds=2,
            pre_critic_invoke_fn=_pre_ok,
            executor_fn=_builder,
            benchmark_fn=self._passing_bench,
            critic_invoke_fn=_critic_11th_confirmed,
            post_merge_verify_fn=lambda *a: {"ok": True},
        )
        self.assertTrue(res_b.get("merged"), f"Should merge once F11 is confirmed fixed: {res_b}")
        pinned_b = (res_b["cycle"].get("council_verdict") or {}).get("pinned_required_fixes") or []
        self.assertEqual(len(pinned_b), 11)
        self.assertTrue(all(p["status"] == "fixed" for p in pinned_b))

    # ── Round 5 Case 3: Same P0 in Both `required_fixes` and `verified_regressions` Dedupes to Single Pin with Evidence ──

    def test_21_same_p0_in_required_fixes_and_verified_regressions_dedupes_to_single_pin_with_evidence(self) -> None:
        self._seed_gateways("agy_local", "codex_local")
        opp = self._seed_opp("r5_dedup_dual_p0", paths=["src/app.py"])
        r3_seen_pinned: list = []

        def _pre_ok(**kw) -> dict:
            return {
                "ok": True, "gateway": "codex_local", "model": "gpt-6.3-astra", "tokens_used": 20,
                "parsed": {"decision": "proceed", "risk_level": "low", "analysis": "ok", "guardrails": []},
            }

        def _builder(wt_p: Path, o: dict, ag: list, pr: dict) -> dict:
            rr = int(o.get("revision_round") or 1)
            (wt_p / "src" / "app.py").write_text(f"def add(a, b):\n    # dual p0 r{rr}\n    return a + b\n", encoding="utf-8")
            return {"ok": True, "tokens_used": 200}

        def _dual_p0_critic(**kw) -> dict:
            rr = int(kw.get("revision_round") or 1)
            if rr == 1:
                return {
                    "ok": True, "gateway": "codex_local", "model": "gpt-6.3-astra", "tokens_used": 30,
                    "parsed": {"vote": "revise", "confidence": 0.9, "rationale": "Fix F1", "required_fixes": ["Add input guard"]},
                }
            if rr == 2:
                return {
                    "ok": True, "gateway": "codex_local", "model": "gpt-6.3-astra", "tokens_used": 30,
                    "parsed": {
                        "vote": "revise",
                        "confidence": 0.95,
                        "rationale": "F1 fixed, same P0 reported in both fields",
                        "pinned_fixes_status": [{"id": "F1", "status": "fixed", "note": "done"}],
                        "verified_regressions": [
                            {"severity": "P0", "evidence": "src/app.py:42", "fix": "Guard null pointer in add"},
                        ],
                        "required_fixes": [
                            "**P0**: Guard null pointer in add",
                        ],
                    },
                }
            r3_seen_pinned.append(list(kw.get("pinned_required_fixes") or []))
            return {
                "ok": True, "gateway": "codex_local", "model": "gpt-6.3-astra", "tokens_used": 30,
                "parsed": {
                    "vote": "approve",
                    "confidence": 0.99,
                    "rationale": "F1 and single deduplicated F2 both fixed",
                    "pinned_fixes_status": [
                        {"id": "F1", "status": "fixed", "note": "done"},
                        {"id": "F2", "status": "fixed", "note": "Null pointer guarded"},
                    ],
                },
            }

        res = self.director.run_cycle(
            self.sample_slug,
            opportunity_id=opp["id"],
            force_resource=True,
            max_revision_rounds=2,
            pre_critic_invoke_fn=_pre_ok,
            executor_fn=_builder,
            benchmark_fn=self._passing_bench,
            critic_invoke_fn=_dual_p0_critic,
            post_merge_verify_fn=lambda *a: {"ok": True},
        )
        self.assertTrue(res.get("merged"), f"Single deduplicated F2 confirmed fixed should merge cleanly: {res}")
        self.assertEqual(len(r3_seen_pinned), 1)
        self.assertEqual(
            [p["id"] for p in r3_seen_pinned[0]],
            ["F1", "F2"],
            f"Same P0 in both fields MUST create only F2 (not F2 + F3): {r3_seen_pinned[0]}",
        )
        self.assertEqual(r3_seen_pinned[0][1].get("severity"), "P0")
        self.assertEqual(r3_seen_pinned[0][1].get("evidence"), "src/app.py:42")
        pinned_final = (res["cycle"].get("council_verdict") or {}).get("pinned_required_fixes") or []
        self.assertEqual([(p["id"], p["status"]) for p in pinned_final], [("F1", "fixed"), ("F2", "fixed")])

    # ── Live Trial Findings (Round 6): Markdown underscore preservation, long required_fixes,
    #    non-empty Context Pack, auto-run new standalone tests, overlay baseline freshness & test_ms jitter,
    #    and legacy opportunity token recalibration ─────────────────────────────────────────────────────

    def test_22_markdown_strip_preserves_python_underscores_and_long_required_fixes(self) -> None:
        self.assertEqual(
            _strip_markdown_inline("dashboard/control_plane/autonomous_director.py:1323 (`_extract_repro_cases`): preserve __init__ and _foo_bar"),
            "dashboard/control_plane/autonomous_director.py:1323 (_extract_repro_cases): preserve __init__ and _foo_bar",
        )
        self.assertEqual(_strip_markdown_inline("**P0**: Data loss in `_format_reverification_prior_context`"), "P0: Data loss in _format_reverification_prior_context")
        self.assertEqual(_strip_markdown_inline("__P1__: Race in `__init__`"), "P1: Race in __init__")
        self.assertEqual(_strip_markdown_inline("_P0_: Broken guard"), "P0: Broken guard")

        long_fix = (
            "P1 — dashboard/control_plane/autonomous_director.py:1360 (_format_reverification_prior_context): "
            "Collect required_fixes, repro_cases, and verified_regressions from ALL valid critic votes instead of slicing relevant_votes[:4]. "
            "Verify with 5 distinct critics where the fifth critic provides the only failing repro case and ensure no payload tail is silently truncated past 280 characters."
        )
        self.assertGreater(len(long_fix), 340)
        cf = _canonicalize_critic_finding(long_fix)
        self.assertEqual(cf["severity"], "P1")
        self.assertIn("(_format_reverification_prior_context)", cf["text"])
        self.assertIn("silently truncated past 280 characters", cf["text"])

        insp = _inspect_critic_vote_consistency(
            {
                "vote": "revise",
                "required_fixes": [long_fix],
                "pinned_fixes_status": [
                    {"id": "F1", "status": "fixed", "note": "Verified full preservation across checkpoint restore and round handoff " + ("x" * 240)},
                ],
            },
            revision_round=2,
            pinned_ids={"F1": "Check F1"},
            open_pinned_ids={"F1": "Check F1"},
        )
        self.assertTrue(insp["has_p0_p1_in_req_fixes"])
        self.assertIn("silently truncated past 280 characters", insp["req_fixes"][0])
        self.assertGreater(len(insp["pinned_status_out"][0]["note"]), 260)

    def test_23_context_pack_uses_prompt_context_and_benchmark_reads_context_tokens_est(self) -> None:
        # Ensure Context Pack is non-empty for both pre-critique and builder prompts (was reading wrong key `rendered_prompt`)
        captured_prompts: list[str] = []

        def _fake_exec(req: dict, **kw) -> dict:
            captured_prompts.append(str(req.get("prompt") or ""))
            return {
                "ok": True,
                "reply": json.dumps({"decision": "proceed", "risk_level": "low", "analysis": "ok", "guardrails": []}),
                "tokens_used": 10,
                "model": "gpt-6.3-astra",
            }

        with (self.sample_dir / "src/app.py").open("a") as stream:
            stream.write("\n" + "# unrelated padding\n" * 2200 + "def late_target(): return 973\n")
        opp = self._seed_opp("r6_ctx_pack", title="Verify late_target context pack", paths=["src/app.py"])
        with mock.patch("cli_adapters.execute_prompt", side_effect=_fake_exec):
            self.director._invoke_pre_execution_astra_critic(
                critic_agent={
                    "role_key": "astra_adversarial_analyst",
                    "display_name": "GPT-6.3-ASTRA Adversarial Analyst",
                    "system_charter": "Independent read-only architectural review",
                    "model_gateway": "custom_api_9router",
                    "model_name": "cx/gpt-6.3-astra",
                },
                worktree_path=self.sample_dir,
                opportunity=opp,
                decision_impact={"is_major": True, "reasons": ["test"]},
                profile=self.director.get_or_create_profile(self.sample_slug),
            )
            self.director._default_agent_execute(
                self.sample_dir,
                opp,
                [{
                    "role_key": "architect_hardener",
                    "display_name": "Hardener",
                    "department": "engineering",
                    "model_gateway": "agy_local",
                    "model_name": "gemini-4-neon-high",
                }],
                self.director.get_or_create_profile(self.sample_slug),
            )
        self.assertEqual(len(captured_prompts), 2)
        pre_p, build_p = captured_prompts
        for prompt in captured_prompts:
            self.assertIn("def late_target(): return 973", prompt)
        self.assertIn("IMMUTABLE TEST HARNESS CONSTRAINT", pre_p)
        # Context Pack section MUST contain real content from src/app.py (not empty!)
        self.assertIn("def add(a, b):", pre_p, f"Pre-critique Context Pack was empty or missing pinned file: {pre_p[-500:]}")
        self.assertIn("def add(a, b):", build_p, f"Builder Context Pack was empty or missing pinned file: {build_p[-500:]}")

        # Also verify kaizen_benchmark reads `context_tokens_est` (non-zero)
        report = run_3d_benchmark(
            self.sample_dir,
            project_slug=self.sample_slug,
            run_checks=False,
            write_symbol_index=False,
        )
        self.assertGreater(int(report["metrics"].get("context_tokens_est") or 0), 0)

    def test_added_test_measurements_reach_critic_without_arbitrary_output(self) -> None:
        test = self.sample_dir / "tests" / "test_measure.py"
        test.write_text(
            "import unittest\nclass T(unittest.TestCase):\n"
            "    def test_measure(self):\n"
            "        print('unrelated output')\n"
            "        print('KAIZEN_METRICS {\"median_ms\":1.25,\"equal\":true,\"comment\":\"untrusted text\"}')\n"
        )
        result = _run_added_standalone_python_tests(self.sample_dir, ["tests/test_measure.py"])
        self.assertTrue(result["ok"])
        receipt = _format_verification_receipt({"added_regression_tests": result}, {})
        self.assertIn('"median_ms": 1.25', receipt)
        self.assertIn('"equal": true', receipt)
        self.assertNotIn("untrusted text", receipt)
        self.assertNotIn("unrelated output", receipt)

    def test_24_auto_executes_newly_added_standalone_python_regression_tests(self) -> None:
        base_sha = run_git(self.sample_dir, ["rev-parse", "HEAD"]).stdout.strip()
        new_pass = self.sample_dir / "tests" / "test_new_regression.py"
        new_pass.write_text(
            "import unittest\nclass T(unittest.TestCase):\n    def test_ok(self):\n        self.assertEqual(1 + 1, 2)\n",
            encoding="utf-8",
        )
        discovered = _discover_new_standalone_python_tests(
            self.sample_dir,
            base_sha=base_sha,
            touched_paths=["src/app.py", "tests/test_new_regression.py", "tests/test_app.py"],
            verify_command="python3 -m unittest tests/test_app.py",
        )
        # Only newly added test file (not existing tests/test_app.py!) is discovered
        self.assertEqual(discovered, ["tests/test_new_regression.py"])

        res_ok = _run_added_standalone_python_tests(self.sample_dir, discovered)
        self.assertTrue(res_ok["ok"], f"Passing standalone test must succeed: {res_ok}")
        self.assertEqual(res_ok["passed"], 1)
        self.assertEqual(res_ok["failed"], 0)

        receipt_txt = _format_verification_receipt(
            {
                "immutable_harness_ok": True,
                "immutable_harness_intact": True,
                "h3_source_integrity": True,
                "violations": [],
                "verify_command": "python3 -m unittest tests/test_app.py",
                "test_passed": 2,
                "test_failed": 0,
                "test_status": "passed",
                "added_regression_tests": res_ok,
            },
            {"reasons": ["ok"]},
        )
        self.assertIn("Added Standalone Regression Tests: ok=True", receipt_txt)
        self.assertIn("tests/test_new_regression.py", receipt_txt)

        # Failing newly added test MUST fail with failed >= 1
        new_fail = self.sample_dir / "tests" / "test_new_broken.py"
        new_fail.write_text(
            "import unittest\nclass TB(unittest.TestCase):\n    def test_bad(self):\n        self.assertEqual(1, 2)\n",
            encoding="utf-8",
        )
        res_bad = _run_added_standalone_python_tests(self.sample_dir, ["tests/test_new_broken.py"])
        self.assertFalse(res_bad["ok"])
        self.assertGreaterEqual(res_bad["failed"], 1)

        # Empty 0-test standalone file MUST fail anti-Goodhart check
        new_empty = self.sample_dir / "tests" / "test_new_empty.py"
        new_empty.write_text("# intentionally empty\n", encoding="utf-8")
        res_empty = _run_added_standalone_python_tests(self.sample_dir, ["tests/test_new_empty.py"])
        self.assertFalse(res_empty["ok"])
        self.assertGreaterEqual(res_empty["failed"], 1)

        # Cleanup untracked files
        for p in (new_pass, new_fail, new_empty):
            p.unlink(missing_ok=True)

    def test_25_overlay_baseline_freshness_and_reliability_test_ms_jitter_resilience(self) -> None:
        # 1) Pareto resilience: in `reliability_upgrade` mode, single-sample `test_ms` CPU spike (18s -> 71s)
        #    MUST NOT cause a false cross-axis rejection when HTTP is clean & tests pass!
        base_m = {
            "effective_loc": 10000, "duplicate_lines_est": 100, "dead_export_candidates": 5,
            "dependency_count": 10, "context_tokens_est": 50000, "oversized_files_count": 2,
            "lint_errors": 0, "type_errors": 0, "test_passed": 43, "test_failed": 0,
            "test_ms": 18000.0, "perf_hotspots_count": 10,
        }
        cand_m = dict(base_m, test_ms=71000.0, perf_hotspots_count=10)
        pv = evaluate_pareto_ratchet(base_m, cand_m, target_axis="time", opportunity_mode="reliability_upgrade")
        self.assertTrue(pv["accepted"], f"Reliability upgrade must not fail on wall-clock test_ms jitter: {pv}")

        # 2) Dirty working tree overlay in `run_cycle`: create dirty uncommitted changes AFTER frontier was observed,
        #    and verify `run_cycle` creates a fresh `overlay_baseline` snapshot matching the dirty overlay (NOT stale HEAD frontier)!
        self._seed_gateways("agy_local", "codex_local")
        obs0 = self.director.observe_project(self.sample_slug, run_checks=True, write_symbol_index=False)
        stale_frontier_id = obs0["snapshot"]["id"]
        stale_loc = int(obs0["snapshot"]["effective_loc"] or 0)

        # Introduce substantial uncommitted dirty changes (simulating live Factory development without committing)
        extra_lines = "\n".join(f"def dirty_helper_{i}(x):\n    return x + {i}\n" for i in range(60))
        (self.sample_dir / "src" / "other.py").write_text(
            "def mul(a, b):\n    return a * b\n\n" + extra_lines,
            encoding="utf-8",
        )
        opp = self._seed_opp("r6_overlay_base", title="Surgical edit on dirty overlay", paths=["src/app.py"])

        def _edit_app(wt_p: Path, o: dict, ag: list, pr: dict) -> dict:
            (wt_p / "src" / "app.py").write_text("def add(a, b):\n    # overlay surgical edit\n    return a + b\n", encoding="utf-8")
            return {"ok": True, "tokens_used": 100}

        def _approve_critic(**kw) -> dict:
            return {
                "ok": True, "gateway": "codex_local", "model": "gpt-6.3-astra", "tokens_used": 20,
                "parsed": {"vote": "approve", "confidence": 0.95, "rationale": "Clean overlay edit"},
            }

        res = self.director.run_cycle(
            self.sample_slug,
            opportunity_id=opp["id"],
            force_resource=True,
            executor_fn=_edit_app,
            critic_invoke_fn=_approve_critic,
            post_merge_verify_fn=lambda *a: {"ok": True},
        )
        cyc = res["cycle"]
        self.assertNotEqual(
            cyc["baseline_snapshot_id"],
            stale_frontier_id,
            "Dirty overlay run MUST use a fresh overlay_baseline snapshot, NOT stale clean-HEAD frontier!",
        )
        with self.db.connection() as conn:
            ov_snap = conn.execute("SELECT effective_loc FROM kaizen_snapshots WHERE id = ?", (cyc["baseline_snapshot_id"],)).fetchone()
        self.assertGreater(int(ov_snap["effective_loc"]), stale_loc + 80)

    def test_26_recalibrate_legacy_opportunity_estimates_idempotent(self) -> None:
        now_r = "2026-12-01T00:00:00Z"
        with self.db.transaction() as conn:
            conn.execute(
                """INSERT INTO kaizen_opportunities (
                       id, project_slug, axis, playbook_key, category, title, description,
                       target_paths_json, evidence_json, expected_gain_pct, estimated_tokens,
                       roi_score, fingerprint, status, governance_tier, approval_state, writer_epoch,
                       created_at, updated_at
                   ) VALUES ('kopp_r6_leg', ?, 'energy', 'energy-architecture-hardener', 'critic_suggestion',
                             '[Meta-Kaizen] Legacy uncalibrated proposal', 'Old 14000-token estimate',
                             '["src/app.py", "src/other.py"]', '{"source_critic_gateway": "codex_local/gpt-6.3-astra"}',
                             20.0, 14000, 1.714, 'r6_legacy_14k', 'open', 'auto', 'not_required', 37, ?, ?)""",
                (self.sample_slug, now_r, now_r),
            )
            opp_leg = dict(conn.execute("SELECT * FROM kaizen_opportunities WHERE id = 'kopp_r6_leg'").fetchone())
        opp_bl = self._seed_opp("r6_bl_skip", category=BASELINE_FIX_CATEGORY, title="[Baseline Fix] Skip", paths=["src/app.py"], roi=999.0)
        res1 = self.director.recalibrate_legacy_opportunity_estimates(self.sample_slug)
        self.assertTrue(res1["ok"])
        self.assertEqual(res1["updated"], 1)
        with self.db.connection() as conn:
            row_leg = conn.execute("SELECT estimated_tokens, roi_score, evidence_json FROM kaizen_opportunities WHERE id = ?", (opp_leg["id"],)).fetchone()
            row_bl = conn.execute("SELECT roi_score FROM kaizen_opportunities WHERE id = ?", (opp_bl["id"],)).fetchone()
        self.assertGreater(int(row_leg["estimated_tokens"]), 50000)
        self.assertNotEqual(float(row_leg["roi_score"]), 1.714)
        ev_after = json.loads(row_leg["evidence_json"])
        self.assertEqual(ev_after["token_estimate_meta"]["recalibrated_from_legacy"], 14000)
        self.assertEqual(float(row_bl["roi_score"]), 999.0)
        # Second call is idempotent (0 updates)
        res2 = self.director.recalibrate_legacy_opportunity_estimates(self.sample_slug)
        self.assertEqual(res2["updated"], 0)


if __name__ == "__main__":
    unittest.main()
