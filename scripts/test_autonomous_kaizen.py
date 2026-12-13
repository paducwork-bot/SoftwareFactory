#!/usr/bin/env python3
"""Phase 10A/10B Test Suite — Zero-Human Autonomous Kaizen Director, 3D Benchmark, Pareto Ratchet & Auto-Rollback.

Covers:
  - Migration 011 idempotent schema & tables + bottradeforex-clone pilot profile defaults
  - Zero-token 3D Benchmark Engine (Space / Time / Energy) & ROI opportunity discovery
  - Immutable Verification Harness Guard (blocks test tampering, verification tampering & package.json script weakening)
  - 3D Pareto Frontier Ratchet (accepts Pareto win, blocks invariant fail, diminishing returns & cross-axis oscillation)
  - Full Zero-Human Auto-Merge to `main` + Post-Merge H1 PASS + Auto-Distillation + Instant Worktree Janitor
  - Post-Merge H1 FAIL -> automatic `git reset --hard <pre_head>` rollback + rollback telemetry & cooldown
  - Global Kill-Switch, Daily Token Budget Cap & Dirty Live Repo safe branch export
  - HTTP REST API (`/api/kaizen/*`, `/api/control-plane/status`, `/api/missions/playbooks`) + CSRF protection
"""

from __future__ import annotations

import json
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

SF_ROOT = Path(__file__).resolve().parent.parent
for _p in (str(SF_ROOT / "dashboard"), str(SF_ROOT / "scripts")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import server as dash_server  # noqa: E402
from test_control_plane_cp1 import _make_test_guard  # noqa: E402
from test_control_plane_phase4 import _dispatch_handler  # noqa: E402
from control_plane.autonomous_director import FactoryMetaDirector  # noqa: E402
from control_plane.db import ControlPlaneDB  # noqa: E402
from control_plane.kaizen_benchmark import discover_opportunities, run_3d_benchmark  # noqa: E402
from control_plane.kaizen_pareto import evaluate_pareto_ratchet  # noqa: E402
from control_plane.mission_engine import evaluate_consensus_votes  # noqa: E402
from control_plane.mission_playbooks import (  # noqa: E402
    classify_kaizen_decision_impact,
    design_dynamic_org_chart,
    design_kaizen_org_chart,
    resolve_asymmetric_gateway_roles,
)
from control_plane.path_policy import validate_kaizen_immutable_harness  # noqa: E402
from control_plane.resource_governor import ResourceGovernor  # noqa: E402
from control_plane.routines import TelegramExceptionNotifier  # noqa: E402
from control_plane.runtime import ControlPlaneRuntime  # noqa: E402
from control_plane.worktree_manager import WorktreeManager, run_git  # noqa: E402


def _init_sample_git_project(repo_dir: Path) -> str:
    """Create a realistic clean git repo with dead exports, duplicates, perf hotspots, and a passing test."""
    (repo_dir / "src" / "lib").mkdir(parents=True, exist_ok=True)
    (repo_dir / "src" / "app" / "api" / "items").mkdir(parents=True, exist_ok=True)
    (repo_dir / "tests").mkdir(parents=True, exist_ok=True)
    (repo_dir / "project-os" / "verification").mkdir(parents=True, exist_ok=True)

    (repo_dir / "package.json").write_text(
        json.dumps(
            {
                "name": "kaizen-pilot-sample",
                "version": "1.0.0",
                "scripts": {
                    "test": "node --test tests/app.test.mjs",
                },
                "dependencies": {
                    "unused-ghost-pkg": "^1.0.0",
                },
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )

    dup_block = "\n".join([
        "  const normalizedScore = Math.max(0, Math.min(100, inputValue * 1.25));",
        "  const weightedMetric = normalizedScore * 0.65 + fallbackOffset * 0.35;",
        "  const roundedMetric = Math.round(weightedMetric * 100) / 100;",
        "  const tierLabel = roundedMetric >= 80 ? 'platinum' : 'standard';",
        "  const summaryTag = `${tierLabel}:${roundedMetric.toFixed(2)}`;",
        "  return { score: roundedMetric, tier: tierLabel, tag: summaryTag };",
    ])

    (repo_dir / "src" / "lib" / "calc.mjs").write_text(
        "export function computeActiveScore(inputValue, fallbackOffset = 10) {\n"
        f"{dup_block}\n"
        "}\n\n"
        "export function unusedLegacyFormatter(x) {\n"
        "  const padA = String(x || '').trim().toUpperCase();\n"
        "  const padB = padA.replace(/[^A-Z0-9]/g, '-');\n"
        "  return `LEGACY_${padB}`;\n"
        "}\n\n"
        "export const unusedDeadConstant = ['alpha', 'beta', 'gamma', 'delta'];\n"
        + "\n".join(f"// filler comment {i}\nexport const unusedBloat{i} = {i} * 42;" for i in range(1, 15))
        + "\n",
        encoding="utf-8",
    )

    (repo_dir / "src" / "lib" / "mirror.mjs").write_text(
        "export function computeMirrorScore(inputValue, fallbackOffset = 10) {\n"
        f"{dup_block}\n"
        "}\n",
        encoding="utf-8",
    )

    (repo_dir / "src" / "app" / "api" / "items" / "route.ts").write_text(
        "import fs from 'node:fs';\n"
        "export async function GET() {\n"
        "  const raw = fs.readFileSync('/tmp/items.json', 'utf8');\n"
        "  const sql = 'SELECT * FROM items ORDER BY id DESC';\n"
        "  return { raw, sql };\n"
        "}\n",
        encoding="utf-8",
    )

    (repo_dir / "tests" / "app.test.mjs").write_text(
        "import test from 'node:test';\n"
        "import assert from 'node:assert/strict';\n"
        "import { computeActiveScore } from '../src/lib/calc.mjs';\n"
        "import { computeMirrorScore } from '../src/lib/mirror.mjs';\n\n"
        "test('active score calculation remains invariant', () => {\n"
        "  const r = computeActiveScore(50, 10);\n"
        "  assert.equal(r.tier, 'standard');\n"
        "  assert.equal(r.score, 44.13);\n"
        "});\n\n"
        "test('mirror score remains invariant', () => {\n"
        "  const r = computeMirrorScore(80, 10);\n"
        "  assert.equal(r.tier, 'standard');\n"
        "  assert.equal(r.score, 68.5);\n"
        "});\n",
        encoding="utf-8",
    )

    (repo_dir / "project-os" / "context.md").write_text("# Sample Pilot\nKaizen test project.\n", encoding="utf-8")
    (repo_dir / "project-os" / "verification" / "feature-index.json").write_text(
        json.dumps({"version": 1, "features": []}, indent=2) + "\n",
        encoding="utf-8",
    )

    run_git(repo_dir, ["init", "-b", "main"])
    run_git(repo_dir, ["config", "user.name", "Kaizen Test"])
    run_git(repo_dir, ["config", "user.email", "test@softwarefactory.local"])
    run_git(repo_dir, ["add", "-A"])
    res = run_git(repo_dir, ["commit", "-m", "chore: initial sample pilot"])
    assert res.returncode == 0, f"git commit failed: {res.stderr}"
    return run_git(repo_dir, ["rev-parse", "HEAD"]).stdout.strip()


class TestPhase10AutonomousKaizen(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(
            prefix="sf_kaizen_test_",
            dir="/Volumes/WD_BLACK/System/Temp",
        )
        self.tmp_root = Path(self._tmp.name)
        (self.tmp_root / "projects" / "products").mkdir(parents=True, exist_ok=True)
        (self.tmp_root / "knowledge-base" / "lessons-learned").mkdir(parents=True, exist_ok=True)
        self.sample_slug = "kaizen-pilot"
        self.sample_dir = self.tmp_root / "projects" / "products" / self.sample_slug
        self.base_sha = _init_sample_git_project(self.sample_dir)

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

    def tearDown(self) -> None:
        try:
            self.director.stop_scheduler()
            self.db.close_all_connections()
        finally:
            self._tmp.cleanup()

    def test_01_migration_011_and_pilot_profile_defaults(self) -> None:
        # Idempotent re-initialize should never fail
        self.db.initialize()
        with self.db.connection() as conn:
            tables = {
                r["name"]
                for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            }
        for expected in (
            "kaizen_director_state",
            "kaizen_profiles",
            "kaizen_snapshots",
            "kaizen_opportunities",
            "kaizen_cycles",
        ):
            self.assertIn(expected, tables)

        pilot_prof = self.director.get_or_create_profile("bottradeforex-clone")
        self.assertEqual(pilot_prof["merge_policy"], "auto_branch")
        self.assertIn("https://trade.mexxai.com", pilot_prof["reference_urls"])
        self.assertEqual(pilot_prof["verify_command"], "npm run typecheck && npm test")
        factory_prof = self.director.get_or_create_profile("factory")
        self.assertEqual(factory_prof["merge_policy"], "auto_merge_main")

    def test_02_3d_benchmark_and_opportunity_discovery(self) -> None:
        report = run_3d_benchmark(
            self.sample_dir,
            project_slug=self.sample_slug,
            run_checks=True,
            write_symbol_index=True,
        )
        self.assertTrue(report["ok"])
        m = report["metrics"]
        self.assertEqual(m["test_passed"], 2)
        self.assertEqual(m["test_failed"], 0)
        self.assertGreaterEqual(m["dead_export_candidates"], 10)
        self.assertGreaterEqual(m["duplicate_lines_est"], 6)
        self.assertGreaterEqual(m["perf_hotspots_count"], 3)
        self.assertTrue((self.sample_dir / "project-os" / "symbol-index.json").is_file())

        opps = discover_opportunities(report, project_slug=self.sample_slug)
        axes = {o["axis"] for o in opps}
        self.assertIn("space", axes)
        self.assertIn("time", axes)
        cats = {o["category"] for o in opps}
        self.assertIn("dead_exports", cats)
        self.assertIn("unused_dependencies", cats)

    def test_03_immutable_verification_harness_blocks_goodhart_tampering(self) -> None:
        wt_info = self.wt.create_worktree(
            project_dir=self.sample_dir,
            project_id=self.sample_slug,
            feature_id="kaizen-guard-test",
            run_id="ktest_guard",
            base_ref="HEAD",
        )
        wt_path = Path(wt_info["worktree_path"])
        try:
            # 1) Clean source edit PASSES
            calc = wt_path / "src" / "lib" / "calc.mjs"
            calc.write_text(calc.read_text(encoding="utf-8") + "\n// clean opt\n", encoding="utf-8")
            ok_v = validate_kaizen_immutable_harness(wt_path, base_commit=wt_info["base_git_commit"])
            self.assertTrue(ok_v["ok"])
            self.assertTrue(ok_v["immutable_harness_intact"])

            # 2) Touching tests/app.test.mjs FAILS
            tfile = wt_path / "tests" / "app.test.mjs"
            orig_t = tfile.read_text(encoding="utf-8")
            tfile.write_text(orig_t + "\n// tampered\n", encoding="utf-8")
            bad_test = validate_kaizen_immutable_harness(wt_path, base_commit=wt_info["base_git_commit"])
            self.assertFalse(bad_test["ok"])
            self.assertTrue(any(v["code"] == "immutable_harness_tampering" for v in bad_test["violations"]))
            tfile.write_text(orig_t, encoding="utf-8")

            # 3) Touching project-os/verification/ FAILS
            vfile = wt_path / "project-os" / "verification" / "feature-index.json"
            orig_v = vfile.read_text(encoding="utf-8")
            vfile.write_text('{"version": 1, "features": [{"id": "fake"}]}\n', encoding="utf-8")
            bad_ver = validate_kaizen_immutable_harness(wt_path, base_commit=wt_info["base_git_commit"])
            self.assertFalse(bad_ver["ok"])
            self.assertTrue(any(v["code"] == "immutable_harness_tampering" for v in bad_ver["violations"]))
            vfile.write_text(orig_v, encoding="utf-8")

            # 4) Weakening package.json "test" script to "true" FAILS
            pkg = wt_path / "package.json"
            orig_pkg = pkg.read_text(encoding="utf-8")
            pkg_data = json.loads(orig_pkg)
            pkg_data["scripts"]["test"] = "true"
            pkg.write_text(json.dumps(pkg_data, indent=2) + "\n", encoding="utf-8")
            bad_pkg = validate_kaizen_immutable_harness(wt_path, base_commit=wt_info["base_git_commit"])
            self.assertFalse(bad_pkg["ok"])
            self.assertTrue(any(v["code"] == "test_script_tampering" for v in bad_pkg["violations"]))
        finally:
            self.wt.remove_worktree(
                project_dir=self.sample_dir,
                worktree_path=wt_path,
                branch_name=wt_info["worktree_branch"],
                delete_branch=True,
            )

    def test_04_pareto_ratchet_enforces_invariants_min_gain_and_anti_oscillation(self) -> None:
        base = {
            "effective_loc": 1000,
            "bundle_size_kb": 500.0,
            "duplicate_lines_est": 100,
            "dead_export_candidates": 20,
            "dependency_count": 10,
            "http_p95_ms": 200.0,
            "test_ms": 1000.0,
            "perf_hotspots_count": 10,
            "context_tokens_est": 50000,
            "oversized_files_count": 5,
            "lint_errors": 0,
            "type_errors": 0,
            "test_passed": 20,
            "test_failed": 0,
        }

        # 1) Genuine Pareto win on Space -> PASS
        good_cand = {**base, "effective_loc": 800, "dead_export_candidates": 5, "context_tokens_est": 44000}
        v_ok = evaluate_pareto_ratchet(base, good_cand, target_axis="space", min_improvement_pct=3.0)
        self.assertTrue(v_ok["accepted"])
        self.assertEqual(v_ok["verdict"], "pareto_improved")
        self.assertGreater(v_ok["target_gain_pct"], 10.0)

        # 2) Dropped test count (Goodhart) -> FAIL
        bad_drop = {**good_cand, "test_passed": 19}
        v_drop = evaluate_pareto_ratchet(base, bad_drop, target_axis="space")
        self.assertFalse(v_drop["accepted"])
        self.assertEqual(v_drop["verdict"], "invariant_failed")

        # 3) Diminishing returns (< min_improvement_pct) -> FAIL
        tiny_cand = {**base, "effective_loc": 995}
        v_tiny = evaluate_pareto_ratchet(base, tiny_cand, target_axis="space", min_improvement_pct=3.0)
        self.assertFalse(v_tiny["accepted"])
        self.assertEqual(v_tiny["verdict"], "insufficient_gain")

        # 4) Anti-oscillation: Time improves +30%, but Space bloats -25% (> 8% tolerance) -> FAIL
        osc_cand = {**base, "http_p95_ms": 100.0, "test_ms": 700.0, "effective_loc": 1400, "bundle_size_kb": 650.0}
        v_osc = evaluate_pareto_ratchet(base, osc_cand, target_axis="time", min_improvement_pct=3.0)
        self.assertFalse(v_osc["accepted"])
        self.assertEqual(v_osc["verdict"], "cross_axis_regression")

    def test_05_full_zero_human_auto_merge_distill_and_instant_janitor(self) -> None:
        self.director.set_director_config(enabled=True)
        self.director.upsert_profile(self.sample_slug, {"merge_policy": "auto_merge_main"})
        obs = self.director.observe_project(self.sample_slug, run_checks=True, write_symbol_index=False)
        self.assertEqual(obs["snapshot"]["is_frontier"], 1)
        dead_opp = next(o for o in obs["opportunities"] if o["category"] == "dead_exports")

        def prune_dead_exports_executor(wt_path: Path, opp: dict, agents: list, prof: dict) -> dict:
            # Verify cross-gateway / dynamic org chart spawned
            self.assertTrue(any(a["role_key"] == "code_surgeon" for a in agents))
            self.assertTrue(any(a["role_key"] == "pareto_critic" and a["can_vote"] for a in agents))
            calc = wt_path / "src" / "lib" / "calc.mjs"
            calc.write_text(
                "export function computeActiveScore(inputValue, fallbackOffset = 10) {\n"
                "  const normalizedScore = Math.max(0, Math.min(100, inputValue * 1.25));\n"
                "  const weightedMetric = normalizedScore * 0.65 + fallbackOffset * 0.35;\n"
                "  const roundedMetric = Math.round(weightedMetric * 100) / 100;\n"
                "  const tierLabel = roundedMetric >= 80 ? 'platinum' : 'standard';\n"
                "  const summaryTag = `${tierLabel}:${roundedMetric.toFixed(2)}`;\n"
                "  return { score: roundedMetric, tier: tierLabel, tag: summaryTag };\n"
                "}\n",
                encoding="utf-8",
            )
            return {"ok": True, "tokens_used": 4200, "summary": "Pruned 16 dead exports from src/lib/calc.mjs"}

        res = self.director.run_cycle(
            self.sample_slug,
            opportunity_id=dead_opp["id"],
            force_resource=True,
            executor_fn=prune_dead_exports_executor,
        )
        self.assertTrue(res["ok"])
        self.assertTrue(res["merged"], f"Expected merge, got: {res}")
        cyc = res["cycle"]
        self.assertEqual(cyc["status"], "merged")
        self.assertTrue(cyc["merged_sha"])
        self.assertNotEqual(cyc["merged_sha"], self.base_sha)

        # Live main HEAD advanced to merged_sha
        live_head = run_git(self.sample_dir, ["rev-parse", "HEAD"]).stdout.strip()
        self.assertEqual(live_head, cyc["merged_sha"])

        # Instant Janitor deleted temporary worktree directory
        self.assertFalse(Path(cyc["worktree_path"]).exists())

        # Frontier promoted with fewer LOC and 0 dead exports in calc.mjs
        new_frontier = self.director.get_frontier_snapshot(self.sample_slug)
        self.assertEqual(new_frontier["git_sha"], cyc["merged_sha"])
        self.assertLess(new_frontier["effective_loc"], obs["snapshot"]["effective_loc"])

        # Auto-distilled into knowledge-base/lessons-learned/kaizen-auto-log.md
        kb_log = self.tmp_root / "knowledge-base" / "lessons-learned" / "kaizen-auto-log.md"
        self.assertTrue(kb_log.is_file())
        self.assertIn(cyc["id"], kb_log.read_text(encoding="utf-8"))

    def test_06_post_merge_h1_failure_triggers_automatic_git_reset_rollback(self) -> None:
        self.director.set_director_config(enabled=True)
        self.director.upsert_profile(self.sample_slug, {"merge_policy": "auto_merge_main"})
        obs = self.director.observe_project(self.sample_slug, run_checks=True, write_symbol_index=False)
        dead_opp = next(o for o in obs["opportunities"] if o["category"] == "dead_exports")
        pre_head = run_git(self.sample_dir, ["rev-parse", "HEAD"]).stdout.strip()
        pre_calc_text = (self.sample_dir / "src" / "lib" / "calc.mjs").read_text(encoding="utf-8")

        def prune_executor(wt_path: Path, opp: dict, agents: list, prof: dict) -> dict:
            calc = wt_path / "src" / "lib" / "calc.mjs"
            calc.write_text(
                "export function computeActiveScore(inputValue, fallbackOffset = 10) {\n"
                "  const normalizedScore = Math.max(0, Math.min(100, inputValue * 1.25));\n"
                "  const weightedMetric = normalizedScore * 0.65 + fallbackOffset * 0.35;\n"
                "  const roundedMetric = Math.round(weightedMetric * 100) / 100;\n"
                "  const tierLabel = roundedMetric >= 80 ? 'platinum' : 'standard';\n"
                "  const summaryTag = `${tierLabel}:${roundedMetric.toFixed(2)}`;\n"
                "  return { score: roundedMetric, tier: tierLabel, tag: summaryTag };\n"
                "}\n",
                encoding="utf-8",
            )
            return {"ok": True, "tokens_used": 3100}

        def failing_post_merge_h1(git_root: Path, prof: dict) -> dict:
            return {"ok": False, "returncode": 1, "elapsed_ms": 120.0, "output": "Simulated live smoke failure"}

        res = self.director.run_cycle(
            self.sample_slug,
            opportunity_id=dead_opp["id"],
            force_resource=True,
            executor_fn=prune_executor,
            post_merge_verify_fn=failing_post_merge_h1,
        )
        self.assertTrue(res["ok"])
        self.assertFalse(res["merged"])
        self.assertTrue(res.get("rolled_back"))
        cyc = res["cycle"]
        self.assertEqual(cyc["status"], "rolled_back")
        self.assertIn("Simulated live smoke failure", cyc["rollback_reason"])

        # Live main HEAD and file content are EXACTLY restored to pre_head
        post_head = run_git(self.sample_dir, ["rev-parse", "HEAD"]).stdout.strip()
        self.assertEqual(post_head, pre_head)
        self.assertEqual((self.sample_dir / "src" / "lib" / "calc.mjs").read_text(encoding="utf-8"), pre_calc_text)
        self.assertFalse(Path(cyc["worktree_path"]).exists())

        st = self.director.get_director_status()
        self.assertEqual(st["director"]["total_rollbacks"], 1)

    def test_07_kill_switch_daily_budget_and_dirty_repo_safe_export(self) -> None:
        # 1) Global kill-switch disabled by default
        d1 = self.director.run_cycle(self.sample_slug, force_resource=True, bypass_kill_switch=False)
        self.assertTrue(d1["deferred"])
        self.assertIn("director_paused", d1["reason"])

        # 2) Daily token cap exhausted defers cleanly
        self.director.set_director_config(enabled=True, daily_token_cap=10_000)
        self.director._record_director_usage(tokens_delta=10_000)
        d2 = self.director.run_cycle(self.sample_slug, force_resource=True, bypass_kill_switch=False)
        self.assertTrue(d2["deferred"])
        self.assertIn("daily_token_cap_reached", d2["reason"])

        # 3) Dirty live repo exports safely to kaizen/* branch instead of clobbering uncommitted human work
        self.director.set_director_config(enabled=True, daily_token_cap=500_000)
        obs = self.director.observe_project(self.sample_slug, run_checks=True, write_symbol_index=False)
        dead_opp = next(o for o in obs["opportunities"] if o["category"] == "dead_exports")
        dirty_file = self.sample_dir / "README_UNCOMMITTED.md"
        dirty_file.write_text("human work in progress\n", encoding="utf-8")

        def prune_executor(wt_path: Path, opp: dict, agents: list, prof: dict) -> dict:
            calc = wt_path / "src" / "lib" / "calc.mjs"
            calc.write_text(
                "export function computeActiveScore(inputValue, fallbackOffset = 10) {\n"
                "  const normalizedScore = Math.max(0, Math.min(100, inputValue * 1.25));\n"
                "  const weightedMetric = normalizedScore * 0.65 + fallbackOffset * 0.35;\n"
                "  const roundedMetric = Math.round(weightedMetric * 100) / 100;\n"
                "  const tierLabel = roundedMetric >= 80 ? 'platinum' : 'standard';\n"
                "  const summaryTag = `${tierLabel}:${roundedMetric.toFixed(2)}`;\n"
                "  return { score: roundedMetric, tier: tierLabel, tag: summaryTag };\n"
                "}\n",
                encoding="utf-8",
            )
            return {"ok": True, "tokens_used": 2500}

        res = self.director.run_cycle(
            self.sample_slug,
            opportunity_id=dead_opp["id"],
            force_resource=True,
            executor_fn=prune_executor,
        )
        self.assertTrue(res["ok"])
        self.assertTrue(res.get("exported"), f"Expected safe branch export, got: {res}")
        self.assertEqual(res["cycle"]["status"], "exported")
        self.assertTrue(res["cycle"]["exported_branch"].startswith("kaizen/space-"))
        self.assertTrue(dirty_file.is_file())

    def test_08_http_api_routes_csrf_and_playbooks(self) -> None:
        rt = ControlPlaneRuntime(sf_root=self.tmp_root, storage_guard=self.guard, db=self.db, use_sandbox=False)
        rt.ensure_initialized()
        secret = "phase10_kaizen_secret"
        token = dash_server._make_session_token(secret)
        auth_headers = {
            "Host": "127.0.0.1:3456",
            "Origin": "http://127.0.0.1:3456",
            "Cookie": f"{dash_server.SESSION_COOKIE_NAME}={token}",
            "X-SF-Requested-With": "SoftwareFactory",
            "Content-Type": "application/json",
        }
        no_csrf_headers = {k: v for k, v in auth_headers.items() if k != "X-SF-Requested-With"}

        class _TestHandler(dash_server.DashboardHandler):
            _control_plane_override = rt

        try:
            with mock.patch.object(dash_server, "_load_auth_config", return_value=("pw", secret)):
                # 0) Unauthenticated GET /api/kaizen/status -> 401
                st_unauth, _, _ = _dispatch_handler(_TestHandler, "GET", "/api/kaizen/status")
                self.assertEqual(st_unauth, 401)

                # 1) GET /api/kaizen/status
                st_code, _, raw = _dispatch_handler(_TestHandler, "GET", "/api/kaizen/status", headers=auth_headers)
                self.assertEqual(st_code, 200)
                st_body = json.loads(raw)
                self.assertTrue(st_body["ok"])
                self.assertIn("director", st_body)

                # 2) POST /api/kaizen/director without CSRF -> 403
                c_nocsrf, _, _ = _dispatch_handler(
                    _TestHandler,
                    "POST",
                    "/api/kaizen/director",
                    headers=no_csrf_headers,
                    body=json.dumps({"enabled": True}).encode("utf-8"),
                )
                self.assertEqual(c_nocsrf, 403)

                # 3) POST /api/kaizen/director with CSRF -> 200 & enabled=True
                c_ok, _, raw_ok = _dispatch_handler(
                    _TestHandler,
                    "POST",
                    "/api/kaizen/director",
                    headers=auth_headers,
                    body=json.dumps({"enabled": True, "daily_token_cap": 300000}).encode("utf-8"),
                )
                self.assertEqual(c_ok, 200)
                b_ok = json.loads(raw_ok)
                self.assertTrue(b_ok["director"]["enabled"])
                self.assertEqual(b_ok["director"]["daily_token_cap"], 300000)

                # 4) POST /api/kaizen/profiles/<slug> strips arbitrary verify_command over HTTP
                c_prof, _, raw_prof = _dispatch_handler(
                    _TestHandler,
                    "POST",
                    f"/api/kaizen/profiles/{self.sample_slug}",
                    headers=auth_headers,
                    body=json.dumps({"merge_policy": "auto_merge_main", "verify_command": "rm -rf /"}).encode("utf-8"),
                )
                self.assertEqual(c_prof, 200)
                b_prof = json.loads(raw_prof)
                self.assertNotEqual(b_prof["profile"]["verify_command"], "rm -rf /")

                # 5) POST /api/kaizen/observe & GET /api/kaizen/projects/<slug>
                c_obs, _, raw_obs = _dispatch_handler(
                    _TestHandler,
                    "POST",
                    "/api/kaizen/observe",
                    headers=auth_headers,
                    body=json.dumps({"project": self.sample_slug, "run_checks": True, "write_symbol_index": False}).encode("utf-8"),
                )
                self.assertEqual(c_obs, 200)
                b_obs = json.loads(raw_obs)
                self.assertGreaterEqual(b_obs["opportunities_count"], 2)

                c_proj, _, raw_proj = _dispatch_handler(
                    _TestHandler,
                    "GET",
                    f"/api/kaizen/projects/{self.sample_slug}",
                    headers=auth_headers,
                )
                self.assertEqual(c_proj, 200)
                b_proj = json.loads(raw_proj)
                self.assertEqual(b_proj["frontier_snapshot"]["test_passed"], 2)

                # 6) /api/control-plane/status exposes kaizen stats & /api/missions/playbooks exposes Space/Time/Energy keys
                c_cp, _, raw_cp = _dispatch_handler(_TestHandler, "GET", "/api/control-plane/status", headers=auth_headers)
                self.assertEqual(c_cp, 200)
                b_cp = json.loads(raw_cp)
                self.assertIn("kaizen", b_cp)
                self.assertIn("active_kaizen_runs", b_cp)

                c_pb, _, raw_pb = _dispatch_handler(_TestHandler, "GET", "/api/missions/playbooks", headers=auth_headers)
                self.assertEqual(c_pb, 200)
                b_pb = json.loads(raw_pb)
                pb_keys = {p["key"] for p in b_pb["playbooks"]}
                for k in (
                    "website-reverse-engineer",
                    "subtractive-code-surgeon",
                    "turbo-speed-optimizer",
                    "energy-architecture-hardener",
                ):
                    self.assertIn(k, pb_keys)
        finally:
            rt.shutdown()

    def test_09_asymmetric_multi_cli_routing_agy_executes_claude_deepseek_critique(self) -> None:
        # Even when codex/claude/deepseek appear BEFORE agy_local, agy_local MUST be primary execution!
        gateways = [
            {"adapter_id": "codex_local", "production_enabled": 1},
            {"adapter_id": "claude_local", "production_enabled": 1},
            {"adapter_id": "deepseek_api", "production_enabled": 1},
            {"adapter_id": "agy_local", "production_enabled": 1},
        ]
        routing = resolve_asymmetric_gateway_roles(gateways)
        self.assertEqual(routing["execution_gateway"], "agy_local")
        self.assertTrue(routing["has_external_critics"])
        self.assertNotIn("agy_local", routing["critic_gateways"])
        self.assertEqual(routing["critic_gateways"], ["claude_local", "deepseek_api", "codex_local"])

        # Kaizen Org Chart: engineering specialist -> agy_local; critics -> claude_local, deepseek_api, codex_local
        k_roles = {r["role_key"]: r for r in design_kaizen_org_chart(
            axis="space", verified_gateways=gateways, project_slug="bottradeforex-clone"
        )}
        self.assertEqual(k_roles["code_surgeon"]["model_gateway"], "agy_local")
        self.assertEqual(k_roles["invariant_qa_auditor"]["model_gateway"], "claude_local")
        self.assertEqual(k_roles["pareto_critic"]["model_gateway"], "deepseek_api")
        self.assertEqual(k_roles["clean_architecture_reviewer"]["model_gateway"], "codex_local")

        # Long-Horizon Mission Org Chart also respects AGY execute / external CLI critique
        m_roles = {r["role_key"]: r for r in design_dynamic_org_chart(
            archetype="web_saas", target_url="https://example.com", available_gateways=gateways
        )}
        self.assertEqual(m_roles["backend_architect"]["model_gateway"], "agy_local")
        self.assertEqual(m_roles["frontend_builder"]["model_gateway"], "agy_local")
        self.assertEqual(m_roles["ux_parity_critic"]["model_gateway"], "claude_local")

    def test_10_external_critic_review_ingests_suggestions_and_skips_on_zero_token_fail(self) -> None:
        # Seed agy_local (execution) + claude_local & deepseek_api (external critics)
        for aid in ("claude_local", "deepseek_api", "agy_local"):
            self.db.upsert_adapter_capability(
                adapter_id=aid,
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

        self.director.set_director_config(enabled=True)
        self.director.upsert_profile(self.sample_slug, {"merge_policy": "auto_merge_main"})
        obs = self.director.observe_project(self.sample_slug, run_checks=True, write_symbol_index=False)
        dead_opp = next(o for o in obs["opportunities"] if o["category"] == "dead_exports")

        # 1) When candidate violates Immutable Guard -> external critics MUST NOT be called (0 external tokens!)
        critic_calls: list[str] = []

        def track_critic(**kwargs) -> dict:
            gw = kwargs["critic_agent"]["model_gateway"]
            critic_calls.append(gw)
            return {
                "ok": True,
                "tokens_used": 650,
                "parsed": {
                    "vote": "approve",
                    "confidence": 0.94,
                    "rationale": f"{gw} verified clean surgical pruning",
                    "next_optimization_suggestions": [
                        {
                            "axis": "time",
                            "title": "Replace sync readFileSync in items GET route with cached async read",
                            "target_paths": ["src/app/api/items/route.ts"],
                            "expected_gain_pct": 25.0,
                        }
                    ],
                },
            }

        def bad_tamper_executor(wt_path: Path, opp: dict, agents: list, prof: dict) -> dict:
            tfile = wt_path / "tests" / "app.test.mjs"
            tfile.write_text(tfile.read_text(encoding="utf-8") + "\n// illegal tamper\n", encoding="utf-8")
            return {"ok": True, "tokens_used": 1000}

        r_bad = self.director.run_cycle(
            self.sample_slug,
            opportunity_id=dead_opp["id"],
            force_resource=True,
            executor_fn=bad_tamper_executor,
            critic_invoke_fn=track_critic,
        )
        self.assertFalse(r_bad["merged"])
        self.assertEqual(critic_calls, [], "External CLIs must NOT burn tokens when 0-token Immutable Guard fails!")

        # 2) Valid Pareto-passing diff -> agy_local executes, claude_local & deepseek_api critique & feed suggestion back!
        self.director._set_opportunity_state(dead_opp["id"], status="open", cycle_id="")

        def clean_executor(wt_path: Path, opp: dict, agents: list, prof: dict) -> dict:
            eng = next(a for a in agents if a["department"] == "engineering")
            self.assertEqual(eng["model_gateway"], "agy_local")
            calc = wt_path / "src" / "lib" / "calc.mjs"
            calc.write_text(
                "export function computeActiveScore(inputValue, fallbackOffset = 10) {\n"
                "  const normalizedScore = Math.max(0, Math.min(100, inputValue * 1.25));\n"
                "  const weightedMetric = normalizedScore * 0.65 + fallbackOffset * 0.35;\n"
                "  const roundedMetric = Math.round(weightedMetric * 100) / 100;\n"
                "  const tierLabel = roundedMetric >= 80 ? 'platinum' : 'standard';\n"
                "  const summaryTag = `${tierLabel}:${roundedMetric.toFixed(2)}`;\n"
                "  return { score: roundedMetric, tier: tierLabel, tag: summaryTag };\n"
                "}\n",
                encoding="utf-8",
            )
            return {"ok": True, "tokens_used": 3200}

        r_ok = self.director.run_cycle(
            self.sample_slug,
            opportunity_id=dead_opp["id"],
            force_resource=True,
            executor_fn=clean_executor,
            critic_invoke_fn=track_critic,
        )
        self.assertTrue(r_ok["merged"], f"Expected merge, got: {r_ok}")
        self.assertEqual(critic_calls, ["claude_local", "deepseek_api"])
        cv = r_ok["cycle"]["council_verdict"]
        self.assertEqual(cv["external_critics_consulted"], ["claude_local", "deepseek_api"])
        self.assertGreaterEqual(cv["ingested_suggestions"], 1)
        # Verify critic token usage added to total cycle tokens
        self.assertEqual(r_ok["cycle"]["tokens_used"], 3200 + 650 * 2)

        # Verify external critic's optimization suggestion is now queued in kaizen_opportunities for agy_local!
        dash = self.director.get_project_dashboard(self.sample_slug)
        sugg_opps = [o for o in dash["opportunities"] if o["category"] == "critic_suggestion"]
        self.assertGreaterEqual(len(sugg_opps), 1)
        self.assertIn("Replace sync readFileSync", sugg_opps[0]["title"])
        self.assertEqual(sugg_opps[0]["axis"], "time")

    def test_11_unified_execution_lease_and_active_mission_yield(self) -> None:
        """Phase 12 regression: Director respects SQLite heavy_slot lease even with force_resource=True and yields to active missions."""
        self.director.set_director_config(enabled=True)
        # 1) Mission holds global:heavy_slot -> observe_project & run_cycle both defer (even with force_resource=True!)
        acq = self.db.acquire_execution_leases(
            ["global:heavy_slot", f"project:{self.sample_slug}"],
            holder_id="lease_mission_holder",
            workload_kind="mission_cycle",
            project_slug=self.sample_slug,
            ttl_seconds=300,
        )
        self.assertTrue(acq["acquired"])
        try:
            obs_def = self.director.observe_project(self.sample_slug, run_checks=True)
            self.assertTrue(obs_def.get("deferred"))
            self.assertEqual(obs_def.get("reason"), "lease_busy")

            cyc_def = self.director.run_cycle(self.sample_slug, force_resource=True, bypass_kill_switch=True)
            self.assertTrue(cyc_def.get("deferred"))
            self.assertEqual(cyc_def.get("reason"), "lease_busy")
        finally:
            self.db.release_execution_leases(["global:heavy_slot", f"project:{self.sample_slug}"], "lease_mission_holder")

        # 2) Passing inherited lease_holder_id into run_cycle avoids self-deadlock & preserves caller's lease
        outer_holder = "lease_outer_caller"
        self.assertTrue(
            self.db.acquire_execution_leases(
                ["global:heavy_slot", f"project:{self.sample_slug}"],
                holder_id=outer_holder,
                workload_kind="director_tick",
                project_slug=self.sample_slug,
                ttl_seconds=300,
            )["acquired"]
        )
        try:
            res = self.director.run_cycle(
                self.sample_slug,
                dry_run=True,
                force_resource=True,
                lease_holder_id=outer_holder,
            )
            self.assertNotEqual(res.get("reason"), "lease_busy")
            self.assertTrue(
                self.db.verify_execution_leases(["global:heavy_slot", f"project:{self.sample_slug}"], outer_holder)
            )
        finally:
            self.db.release_execution_leases(["global:heavy_slot", f"project:{self.sample_slug}"], outer_holder)

    def test_12_free_ram_gt_4gb_allows_warn_heavy_and_cross_project_parallel(self) -> None:
        """Director runs whenever physical free RAM > 4 GB (even with swap/chrome/ffmpeg or Mission on another project) and defers cleanly on <= 4 GB or mid-cycle ConcurrencyLimitError."""
        self.director.set_director_config(enabled=True)
        obs = self.director.observe_project(self.sample_slug, run_checks=True, write_symbol_index=False)

        # 1) RAM = 4500 MB (> 4096 MB) + swap + chrome-automation/ffmpeg -> ADMITTED!
        with mock.patch.object(
            self.director.governor,
            "evaluate",
            return_value={
                "ram_available_mb": 4500,
                "ram_pressure_level": "normal",
                "background_admission_allowed": True,
                "heavy_workloads": ["chrome-automation", "ffmpeg"],
                "reasons": [],
            },
        ):
            ok, reason, _ = self.director.check_resource_admission(force_resource=False)
            self.assertTrue(ok, f"Expected admission at 4500MB free RAM, got deferred: {reason}")

            # Another project's mission holds global:heavy_slot + project:other-app -> Director still runs on sample_slug!
            acq = self.db.acquire_execution_leases(
                ["global:heavy_slot", "project:other-app"],
                holder_id="lease_other_mission",
                workload_kind="mission_cycle",
                project_slug="other-app",
                ttl_seconds=300,
            )
            self.assertTrue(acq["acquired"])
            try:
                res = self.director.run_cycle(
                    self.sample_slug,
                    dry_run=True,
                    force_resource=False,
                    bypass_kill_switch=False,
                    executor_fn=lambda wt, opp, agents, prof: {"ok": True, "tokens_used": 100, "summary": "noop"},
                )
                self.assertFalse(res.get("deferred", False), f"Expected non-deferred run, got: {res}")
            finally:
                self.db.release_execution_leases(["global:heavy_slot", "project:other-app"], "lease_other_mission")

        # 2) RAM = 4096 MB (exactly 4 GB, not > 4 GB) -> DEFERRED!
        with mock.patch.object(
            self.director.governor,
            "evaluate",
            return_value={
                "ram_available_mb": 4096,
                "ram_pressure_level": "normal",
                "heavy_workloads": [],
                "reasons": [],
            },
        ):
            ok, reason, _ = self.director.check_resource_admission(force_resource=False)
            self.assertFalse(ok)
            self.assertIn("<= 4096MB", reason)

            cyc = self.director.run_cycle(self.sample_slug, force_resource=False, bypass_kill_switch=False)
            self.assertTrue(cyc.get("deferred"))
            self.assertIn("<= 4096MB", cyc.get("reason", ""))

        # 3) Critical pressure (e.g., disk < 10GB) -> DEFERRED even if RAM > 4 GB!
        with mock.patch.object(
            self.director.governor,
            "evaluate",
            return_value={
                "ram_available_mb": 9000,
                "ram_pressure_level": "critical",
                "heavy_workloads": [],
                "reasons": ["WD_BLACK free 8.0GB < 10.0GB"],
            },
        ):
            ok, reason, _ = self.director.check_resource_admission(force_resource=False)
            self.assertFalse(ok)
            self.assertIn("critical", reason)

        # 4) Explicit background_admission_allowed=False -> DEFERRED pre-flight!
        with mock.patch.object(
            self.director.governor,
            "evaluate",
            return_value={
                "ram_available_mb": 8000,
                "ram_pressure_level": "warn",
                "background_admission_allowed": False,
                "heavy_workloads": [],
                "reasons": ["custom cap busy"],
            },
        ):
            ok, reason, _ = self.director.check_resource_admission(force_resource=False)
            self.assertFalse(ok)
            self.assertIn("background_slots_busy", reason)

        # 5) Mid-cycle concurrency deferral MUST mark cycle 'deferred' and restore opportunity to 'open' (no cooldown!)
        open_opp = self.director._select_next_opportunity(self.sample_slug)
        self.assertIsNotNone(open_opp)
        attempts_before = int(open_opp.get("attempt_count") or 0)
        res_def = self.director.run_cycle(
            self.sample_slug,
            opportunity_id=open_opp["id"],
            force_resource=True,
            bypass_kill_switch=True,
            executor_fn=lambda wt, opp, agents, prof: {
                "ok": False,
                "concurrency_deferred": True,
                "tokens_used": 0,
                "summary": "RAM dipped below 4 GB mid-cycle",
            },
        )
        self.assertTrue(res_def.get("deferred"))
        self.assertEqual(res_def["cycle"]["status"], "deferred")
        with self.db.connection() as conn:
            opp_after = dict(
                conn.execute("SELECT * FROM kaizen_opportunities WHERE id = ?", (open_opp["id"],)).fetchone()
            )
        self.assertEqual(opp_after["status"], "open")
        self.assertIsNone(opp_after["cooldown_until"])
        self.assertEqual(int(opp_after["attempt_count"]), attempts_before)

    def test_13_major_optimization_spawns_gpt63_astra_pre_and_post_critic(self) -> None:
        """Major optimization decisions MUST spawn GPT-6.3-Astra (codex_local) for pre-execution critique & post-edit council."""
        for aid in ("agy_local", "codex_local"):
            self.db.upsert_adapter_capability(
                adapter_id=aid,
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

        self.director.set_director_config(enabled=True)
        self.director.upsert_profile(self.sample_slug, {"merge_policy": "auto_merge_main"})
        obs = self.director.observe_project(self.sample_slug, run_checks=True, write_symbol_index=False)
        # Pick the major opportunity `eliminate_blocking_io_waterfalls` (axis='time', high scope)
        major_opp = next(
            o for o in obs["opportunities"]
            if o["category"] == "eliminate_blocking_io_waterfalls"
        )
        impact = classify_kaizen_decision_impact(major_opp)
        self.assertTrue(impact["is_major"])
        self.assertEqual(impact["required_critic_gateway"], "codex_local")
        self.assertEqual(impact["required_critic_model"], "gpt-6.3-astra")

        # Verify org chart spawns dedicated GPT-6.3-Astra agent with weight 2.0
        org = design_kaizen_org_chart(
            axis=major_opp["axis"],
            verified_gateways=[
                {"adapter_id": "agy_local", "production_enabled": 1},
                {"adapter_id": "codex_local", "production_enabled": 1},
            ],
            project_slug=self.sample_slug,
            is_major=True,
        )
        astra = next((a for a in org if a["role_key"] == "astra_adversarial_analyst"), None)
        self.assertIsNotNone(astra)
        assert astra is not None
        self.assertEqual(astra["model_gateway"], "codex_local")
        self.assertEqual(astra["model_name"], "gpt-6.3-astra")
        self.assertEqual(astra["voting_weight"], 2.0)
        self.assertTrue(astra["pre_execution_critic"])
        self.assertTrue(astra["mandatory_for_major"])

        # 1) Pre-execution REJECT by GPT-6.3-Astra -> Builder MUST NOT execute!
        builder_calls: list[str] = []

        def pre_reject(**kwargs) -> dict:
            self.assertEqual(kwargs["critic_agent"]["model_name"], "gpt-6.3-astra")
            return {
                "ok": True,
                "tokens_used": 400,
                "gateway": "codex_local",
                "model": "gpt-6.3-astra",
                "parsed": {
                    "decision": "reject",
                    "risk_level": "high",
                    "analysis": "Replacing sync I/O without cache invalidation risks stale reads.",
                    "counterarguments": ["Concurrent file writes not guarded"],
                    "guardrails": [],
                },
            }

        def should_not_run(*_a, **_kw) -> dict:
            builder_calls.append("called")
            return {"ok": True, "tokens_used": 1000}

        r_rej = self.director.run_cycle(
            self.sample_slug,
            opportunity_id=major_opp["id"],
            force_resource=True,
            pre_critic_invoke_fn=pre_reject,
            executor_fn=should_not_run,
        )
        self.assertFalse(r_rej["merged"])
        self.assertEqual(builder_calls, [], "Builder must NOT run when GPT-6.3-Astra rejects pre-execution!")
        self.assertTrue(r_rej["cycle"]["council_verdict"].get("astra_pre_rejected"))
        self.assertEqual(r_rej["cycle"]["tokens_used"], 400)

        # 2) Pre-execution REFINE_SCOPE -> Builder receives guardrails -> Post-execution Astra FAIL -> Fail-closed veto!
        self.director._set_opportunity_state(major_opp["id"], status="open", cycle_id="")
        seen_guardrails: list[str] = []
        post_models: list[str] = []

        def pre_refine(**kwargs) -> dict:
            self.assertEqual(kwargs["critic_agent"]["model_name"], "gpt-6.3-astra")
            return {
                "ok": True,
                "tokens_used": 500,
                "gateway": "codex_local",
                "model": "gpt-6.3-astra",
                "parsed": {
                    "decision": "refine_scope",
                    "risk_level": "medium",
                    "analysis": "Safe if we replace blocking readFileSync with async fs/promises without changing GET contract.",
                    "counterarguments": ["Preserve JSON response shape { raw, sql }"],
                    "guardrails": ["Preserve GET response shape", "Do not alter tests"],
                    "recommended_plan": ["Switch route.ts to fs/promises readFile"],
                },
            }

        def surgical_major_executor(wt_path: Path, opp: dict, agents: list, prof: dict) -> dict:
            pc = opp.get("pre_critique") or {}
            seen_guardrails.extend(pc.get("guardrails") or [])
            route_file = wt_path / "src" / "app" / "api" / "items" / "route.ts"
            route_file.write_text(
                "import { readFile } from 'node:fs/promises';\n"
                "export async function GET() {\n"
                "  const raw = await readFile('/tmp/items.json', 'utf8');\n"
                "  const sql = 'SELECT id, name FROM items ORDER BY id DESC';\n"
                "  return { raw, sql };\n"
                "}\n",
                encoding="utf-8",
            )
            return {"ok": True, "tokens_used": 2500}

        def post_fail_critic(**kwargs) -> dict:
            post_models.append(kwargs["critic_agent"]["model_name"])
            return {"ok": False, "parsed": {}, "tokens_used": 0, "error": "codex timeout"}

        def stable_time_benchmark(wt_path: Path, prof: dict, baseline: dict | None) -> dict:
            base = baseline or {}
            return {
                "metrics": {
                    "git_sha": "cand-time-sha",
                    "branch": "kaizen-time",
                    "source_files_count": int(base.get("source_files_count") or 4),
                    "effective_loc": int(base.get("effective_loc") or 60),
                    "duplicate_lines_est": int(base.get("duplicate_lines_est") or 0),
                    "dead_export_candidates": int(base.get("dead_export_candidates") or 0),
                    "dependency_count": int(base.get("dependency_count") or 1),
                    "bundle_size_kb": float(base.get("bundle_size_kb") or 0.0),
                    "client_js_kb": float(base.get("client_js_kb") or 0.0),
                    "css_kb": float(base.get("css_kb") or 0.0),
                    "typecheck_ms": base.get("typecheck_ms"),
                    "test_ms": float(base.get("test_ms") or 100.0) * 0.85,
                    "perf_hotspots_count": 0,
                    "lint_errors": 0,
                    "type_errors": 0,
                    "test_passed": int(base.get("test_passed") or 2),
                    "test_failed": 0,
                    "context_tokens_est": int(base.get("context_tokens_est") or 1000),
                    "space_score": 100.0,
                    "time_score": 140.0,
                    "energy_score": 100.0,
                    "composite_score": 115.0,
                },
                "details": {},
            }

        r_fail_closed = self.director.run_cycle(
            self.sample_slug,
            opportunity_id=major_opp["id"],
            force_resource=True,
            pre_critic_invoke_fn=pre_refine,
            executor_fn=surgical_major_executor,
            benchmark_fn=stable_time_benchmark,
            critic_invoke_fn=post_fail_critic,
        )
        self.assertIn("Preserve GET response shape", seen_guardrails)
        self.assertEqual(post_models, ["gpt-6.3-astra"])
        self.assertFalse(r_fail_closed["merged"], "Major optimization MUST fail closed if GPT-6.3-Astra post-review fails!")

        # 3) Pre-execution REFINE_SCOPE + Post-execution GPT-6.3-Astra APPROVE -> Auto-merges cleanly (and calls codex_local only once post-edit!)
        self.director._set_opportunity_state(major_opp["id"], status="open", cycle_id="")
        post_approve_calls: list[tuple[str, str]] = []

        def post_approve_critic(**kwargs) -> dict:
            ag = kwargs["critic_agent"]
            post_approve_calls.append((ag["model_gateway"], ag["model_name"]))
            self.assertTrue((kwargs.get("decision_impact") or {}).get("is_major"))
            self.assertIn("Preserve GET response shape", (kwargs.get("pre_critique") or {}).get("guardrails") or [])
            return {
                "ok": True,
                "tokens_used": 700,
                "gateway": ag["model_gateway"],
                "model": ag["model_name"],
                "parsed": {
                    "vote": "approve",
                    "confidence": 0.96,
                    "rationale": "GPT-6.3-Astra verified all guardrails satisfied and zero regression.",
                    "next_optimization_suggestions": [],
                },
            }

        r_ok = self.director.run_cycle(
            self.sample_slug,
            opportunity_id=major_opp["id"],
            force_resource=True,
            pre_critic_invoke_fn=pre_refine,
            executor_fn=surgical_major_executor,
            benchmark_fn=stable_time_benchmark,
            critic_invoke_fn=post_approve_critic,
        )
        self.assertTrue(r_ok["merged"], f"Expected major optimization merge after GPT-6.3-Astra approval, got: {r_ok}")
        self.assertEqual(post_approve_calls, [("codex_local", "gpt-6.3-astra")])
        cv = r_ok["cycle"]["council_verdict"]
        self.assertTrue(cv.get("astra_reviewed"))
        self.assertEqual(cv.get("models_consulted"), ["gpt-6.3-astra"])
        self.assertEqual(r_ok["cycle"]["tokens_used"], 500 + 2500 + 700)

    def test_14_branch_push_auto_git_human_merge_approval_and_knowledge_radar(self) -> None:
        """Default auto_branch policy: auto-init git, push branch to origin, block main until human approves, + 24/7 multi-source radar."""
        from control_plane.autonomous_director import _ensure_project_git_repo
        from control_plane.github_scout import GitHubScoutEngine

        # 1) Auto-initialize git repo on a brand-new long-term website project without .git
        fresh_proj = self.tmp_root / "projects" / "products" / "website-no-git"
        fresh_proj.mkdir(parents=True, exist_ok=True)
        (fresh_proj / "index.html").write_text("<h1>Clean-room site</h1>\n", encoding="utf-8")
        self.assertFalse((fresh_proj / ".git").exists())
        groot = _ensure_project_git_repo(fresh_proj, "website-no-git")
        self.assertEqual(groot, fresh_proj.resolve())
        self.assertTrue((fresh_proj / ".git").is_dir())
        self.assertEqual(run_git(fresh_proj, ["branch", "--show-current"]).stdout.strip(), "main")

        # 2) Attach a local bare `origin` remote to sample_dir to verify real `git push` without network
        bare_remote = self.tmp_root / "origin-bare.git"
        run_git(self.tmp_root, ["init", "--bare", str(bare_remote)])
        run_git(self.sample_dir, ["remote", "add", "origin", str(bare_remote)])
        run_git(self.sample_dir, ["push", "-u", "origin", "main"])
        main_before = run_git(self.sample_dir, ["rev-parse", "main"]).stdout.strip()

        # Default merge_policy is `auto_branch` -> runs cycle, creates branch, pushes to origin, DOES NOT merge main!
        self.director.set_director_config(enabled=True)
        prof = self.director.get_or_create_profile(self.sample_slug)
        self.assertEqual(prof["merge_policy"], "auto_branch")
        obs = self.director.observe_project(self.sample_slug, run_checks=True, write_symbol_index=False)
        dead_opp = next(o for o in obs["opportunities"] if o["category"] == "dead_exports")

        def prune_exec(wt_path: Path, opp: dict, agents: list, p: dict) -> dict:
            calc = wt_path / "src" / "lib" / "calc.mjs"
            calc.write_text(
                "export function computeActiveScore(inputValue, fallbackOffset = 10) {\n"
                "  const normalizedScore = Math.max(0, Math.min(100, inputValue * 1.25));\n"
                "  const weightedMetric = normalizedScore * 0.65 + fallbackOffset * 0.35;\n"
                "  const roundedMetric = Math.round(weightedMetric * 100) / 100;\n"
                "  const tierLabel = roundedMetric >= 80 ? 'platinum' : 'standard';\n"
                "  const summaryTag = `${tierLabel}:${roundedMetric.toFixed(2)}`;\n"
                "  return { score: roundedMetric, tier: tierLabel, tag: summaryTag };\n"
                "}\n",
                encoding="utf-8",
            )
            return {"ok": True, "tokens_used": 2100}

        res = self.director.run_cycle(
            self.sample_slug,
            opportunity_id=dead_opp["id"],
            force_resource=True,
            executor_fn=prune_exec,
        )
        self.assertTrue(res["ok"])
        self.assertFalse(res["merged"], "Default auto_branch MUST NOT auto-merge into main!")
        self.assertTrue(res.get("exported"))
        self.assertTrue(res.get("awaiting_merge_approval"))
        # Synchronized push policy: individual optimizations MUST NOT push per-cycle branches/PRs immediately!
        self.assertFalse(res.get("pushed"), f"Individual optimization must defer push to batch sync, got: {res}")
        self.assertTrue(res.get("push_deferred_to_deploy"))
        cyc = res["cycle"]
        exp_branch = cyc["exported_branch"]
        self.assertTrue(exp_branch.startswith("kaizen/space-"))
        self.assertEqual(cyc["approval_status"], "awaiting_merge_approval")
        self.assertEqual(cyc["pushed_remote"], "")
        self.assertEqual(cyc["pr_url"], "")
        # Verify BOTH main and bare remote remain UNTOUCHED until synchronized batch merge!
        self.assertEqual(run_git(self.sample_dir, ["rev-parse", "main"]).stdout.strip(), main_before)
        remote_heads = run_git(bare_remote, ["branch"]).stdout
        self.assertNotIn(exp_branch, remote_heads)

        # 3) Single-button batch sync merges pending branches -> verifies H1 -> pushes origin/kaizen & origin/main together!
        sync_res = self.director.request_sync_merge_deploy(
            self.sample_slug,
            sync_target="main",
            approved_by="human_reviewer",
        )
        self.assertTrue(sync_res["ok"], f"Expected batch sync merge success, got: {sync_res}")
        self.assertEqual((sync_res.get("batch_merge") or {}).get("merged_count"), 1)
        self.assertTrue((sync_res.get("git_push") or {}).get("kaizen_pushed"))
        self.assertTrue((sync_res.get("git_push") or {}).get("main_pushed"))
        with self.db.connection() as conn:
            cyc_after = self.director._hydrate_cycle(
                dict(conn.execute("SELECT * FROM kaizen_cycles WHERE id = ?", (cyc["id"],)).fetchone())
            )
        self.assertEqual(cyc_after["approval_status"], "approved_merged")
        self.assertEqual(cyc_after["approved_by"], "human_reviewer")
        self.assertEqual(cyc_after["pushed_remote"], "origin/main")
        main_after = run_git(self.sample_dir, ["rev-parse", "main"]).stdout.strip()
        self.assertNotEqual(main_after, main_before)
        self.assertEqual(run_git(bare_remote, ["rev-parse", "main"]).stdout.strip(), main_after)
        self.assertEqual(run_git(bare_remote, ["rev-parse", "kaizen/live"]).stdout.strip(), main_after)

        # 4) 24/7 Multi-Source Knowledge Radar (HackerNews + HuggingFace + arXiv + GitHub)
        scout = GitHubScoutEngine(self.db, self.guard, sf_root=self.tmp_root)

        def fake_http(url: str) -> str:
            if "hn.algolia.com" in url:
                return json.dumps({
                    "hits": [{"objectID": "hn123", "title": "Fast SQLite WAL tuning for AI Agents", "url": "https://example.com/hn123", "points": 240, "num_comments": 55, "created_at": "2026-12-12T00:00:00Z"}]
                })
            if "huggingface.co" in url:
                return json.dumps([
                    {"paper": {"id": "2612.00001", "title": "Multi-Agent Adversarial Code Verification", "summary": "Adversarial critics cut regressions by 64%.", "upvotes": 95}, "publishedAt": "2026-12-12"}
                ])
            if "arxiv.org" in url:
                return (
                    '<?xml version="1.0" encoding="UTF-8"?>'
                    '<feed xmlns="http://www.w3.org/2005/Atom">'
                    '<entry><id>http://arxiv.org/abs/2612.00002v1</id>'
                    '<title>Automated Pareto Codebase Optimization</title>'
                    '<summary>3D space-time-energy optimization in autonomous loops.</summary>'
                    '<published>2026-12-12T01:00:00Z</published></entry></feed>'
                )
            return "{}"

        kr = scout.refresh_multi_source_knowledge_radar(http_get_fn=fake_http, limit_per_source=4)
        self.assertTrue(kr["ok"])
        self.assertGreaterEqual(kr["upserted"], 3)
        self.assertEqual(kr["sources_counts"].get("hackernews"), 1)
        self.assertEqual(kr["sources_counts"].get("huggingface"), 1)
        self.assertEqual(kr["sources_counts"].get("arxiv"), 1)
        digest_file = self.tmp_root / kr["digest_path"]
        self.assertTrue(digest_file.is_file())
        digest_text = digest_file.read_text(encoding="utf-8")
        self.assertIn("Fast SQLite WAL tuning", digest_text)
        self.assertIn("Multi-Agent Adversarial Code Verification", digest_text)
        # Verify signals are injected into AI Agent tooling brief!
        brief = scout.build_agent_tooling_brief()
        self.assertIn("Fresh Multi-Source Tech Signals", brief)

    def test_15_unlimited_budget_factory_first_and_multi_source_self_optimization(self) -> None:
        """Phase 14: Unlimited token/cycle caps (0=unlimited), Factory-First 24/7 policy, clean factory benchmark scope,
        multi-source signal mining (sessions/feedback/errors/website missions), multi-agent self-audit,
        reliability_upgrade Pareto gate, live overlay worktree cherry-pick, and HTTP endpoints."""
        from control_plane.factory_self_optimizer import (
            collect_factory_self_signals,
            synthesize_factory_opportunities,
        )

        # 1) Default state is unlimited (daily_token_cap=0, max_cycles_per_day=0) & focus_mode='factory_first'
        st0 = self.director.get_director_status()["director"]
        self.assertEqual(st0["daily_token_cap"], 0)
        self.assertTrue(st0["token_limit_unlimited"])
        self.assertIsNone(st0["remaining_tokens_today"])
        self.assertEqual(st0["max_cycles_per_day"], 0)
        self.assertTrue(st0["cycle_limit_unlimited"])
        self.assertEqual(st0["focus_mode"], "factory_first")

        # Even after huge token & cycle usage, unlimited mode (0) NEVER defers on token/cycle cap!
        self.director.set_director_config(enabled=True, daily_token_cap=0, max_cycles_per_day=0)
        self.director._record_director_usage(tokens_delta=5_000_000, cycles_delta=500)
        obs_s = self.director.observe_project(self.sample_slug, run_checks=True, write_symbol_index=False)
        self.assertTrue(obs_s["ok"])
        res_unlim = self.director.run_cycle(
            self.sample_slug,
            dry_run=True,
            force_resource=True,
            executor_fn=lambda wt, opp, agents, prof: {"ok": True, "tokens_used": 100, "summary": "noop"},
        )
        self.assertFalse(res_unlim.get("deferred", False), f"Unlimited mode must not defer: {res_unlim}")

        # 2) Build a realistic Factory core repo inside tmp_root (with gitignored projects/ & archive/ noise!)
        (self.tmp_root / "factory.example.yaml").write_text("factory:\n  name: SoftwareFactory\n", encoding="utf-8")
        (self.tmp_root / ".gitignore").write_text("projects/*\narchive/*\n.tmp/\nstate/\nfactory.yaml\nknowledge-base/\n", encoding="utf-8")
        (self.tmp_root / "dashboard" / "control_plane").mkdir(parents=True, exist_ok=True)
        (self.tmp_root / "scripts").mkdir(parents=True, exist_ok=True)
        (self.tmp_root / "archive" / "old").mkdir(parents=True, exist_ok=True)
        (self.tmp_root / "archive" / "old" / "poison.py").write_text(
            "def dead_archive_fn():\n    return 1\n", encoding="utf-8"
        )
        (self.tmp_root / "dashboard" / "control_plane" / "mission_engine.py").write_text(
            "def run_website_flow(url: str) -> dict:\n    return {'url': url, 'ok': True}\n",
            encoding="utf-8",
        )
        (self.tmp_root / "dashboard" / "control_plane" / "kaizen_benchmark.py").write_text(
            "def scan_project() -> int:\n    return 1\n",
            encoding="utf-8",
        )
        (self.tmp_root / "dashboard" / "cli_adapters.py").write_text(
            "def invoke_cli(model: str) -> bool:\n    return bool(model)\n",
            encoding="utf-8",
        )
        (self.tmp_root / "scripts" / "test_factory_smoke.py").write_text(
            "import unittest\n\nclass Smoke(unittest.TestCase):\n    def test_ok(self):\n        self.assertTrue(True)\n",
            encoding="utf-8",
        )
        run_git(self.tmp_root, ["init", "-b", "main"])
        run_git(self.tmp_root, ["config", "user.name", "Factory Test"])
        run_git(self.tmp_root, ["config", "user.email", "test@softwarefactory.local"])
        run_git(self.tmp_root, ["add", ".gitignore", "factory.example.yaml", "dashboard/", "scripts/"])
        run_git(self.tmp_root, ["commit", "-m", "chore: initial factory core"])
        self.db.sync_projects_from_manifest(self.tmp_root)

        # Verify 3D benchmark on `factory` NEVER scans projects/* or archive/*
        f_bench = run_3d_benchmark(
            self.tmp_root,
            project_slug="factory",
            run_checks=False,
        )
        scanned_paths = [x["path"] for x in f_bench["details"]["largest_files"]]
        self.assertTrue(any(p.startswith("dashboard/") for p in scanned_paths))
        self.assertFalse(any(p.startswith(("projects/", "archive/")) for p in scanned_paths))

        # 3) Seed adapters + real signals across sessions, human feedback, errors & website-rebuild missions
        for aid in ("agy_local", "codex_local"):
            self.db.upsert_adapter_capability(
                adapter_id=aid, cli_version="1.0.0", binary_path=f"/usr/local/bin/{aid}",
                supports_streaming=True, supports_cancellation=True, supports_native_resume=True,
                supports_readonly=True, supports_structured_out=True, supports_usage_metrics=True,
                verification_status="verified", production_enabled=True, verification_report={"ok": True},
            )
        now_iso = "2026-12-12T10:00:00.000000Z"
        with self.db.transaction() as conn:
            # Conversation + Final Consensus Plan + Human friction message
            conn.execute(
                """
                INSERT INTO conversations (id, project_id, title, active_adapter, status, created_at, updated_at, session_mode, planning_config_json)
                VALUES ('conv_sample_1', 'proj_factory', 'Tìm mọi vấn đề của factory để tối ưu', 'agy_local', 'active', ?, ?, 'planning', '{}')
                """,
                (now_iso, now_iso),
            )
            conn.execute(
                """
                INSERT INTO chat_messages (conversation_id, sender, content, adapter_id, created_at, model, metadata_json)
                VALUES ('conv_sample_1', 'human', 'Bạn hãy tối ưu luồng website và check lỗi giúp mình nhé', 'agy_local', ?, 'gemini-4-neon-xhigh', '{}')
                """,
                (now_iso,),
            )
            conn.execute(
                """
                INSERT INTO chat_messages (conversation_id, sender, content, adapter_id, created_at, model, metadata_json)
                VALUES ('conv_sample_1', 'agent', '# Plan\n- **P0**: Fix failover in dashboard/control_plane/mission_engine.py', 'codex_local', ?, 'gpt-6.3-astra', '{"is_final_plan": true}')
                """,
                (now_iso,),
            )
            # Website rebuild mission + repeated model failovers & consensus rejections
            conn.execute(
                """
                INSERT INTO missions (id, playbook_key, title, target_url, project_slug, workspace_path, status, current_phase, iteration_count, created_at, updated_at)
                VALUES ('mis_web_1', 'website-reverse-engineer', 'Clone Example', 'https://example.com', 'kaizen-pilot', ?, 'running', 'verify_compare', 8, ?, ?)
                """,
                (str(self.sample_dir), now_iso, now_iso),
            )
            for idx in range(4):
                conn.execute(
                    """
                    INSERT INTO mission_events (mission_id, iteration_number, agent_role, event_type, severity, message, payload_json, created_at)
                    VALUES ('mis_web_1', ?, 'ux_parity_critic', 'model_failover', 'warn', 'Failover `ux_parity_critic`: `codex_local/cx/gpt-6.1-sol` lỗi xác thực', '{}', ?)
                    """,
                    (idx + 1, now_iso),
                )
            for idx in range(3):
                conn.execute(
                    """
                    INSERT INTO mission_events (mission_id, iteration_number, agent_role, event_type, severity, message, payload_json, created_at)
                    VALUES ('mis_web_1', ?, 'ceo', 'consensus_rejected', 'warn', 'Vòng yêu cầu làm lại', '{}', ?)
                    """,
                    (idx + 1, now_iso),
                )
            # Recurring failed runs (attached to a test work item)
            conn.execute(
                """
                INSERT INTO work_items (id, project_id, feature_id, execution_profile, origin_surface, title, status, integration_status, risk_level, created_at, updated_at)
                VALUES ('wi_err_test', 'proj_factory', 'cli.adapter', 'investigate', 'chat', 'Test failing run', 'blocked', 'not_applicable', 'low', ?, ?)
                """,
                (now_iso, now_iso),
            )
            for idx in range(2):
                conn.execute(
                    """
                    INSERT INTO runs (id, work_item_id, project_id, execution_profile, attempt_number, adapter_id, execution_status, verification_status, approval_status, repo_root, execution_cwd, log_dir, error_message, created_at, updated_at)
                    VALUES (?, 'wi_err_test', 'proj_factory', 'investigate', ?, 'agy_local', 'failed', 'not_run', 'not_required', ?, ?, ?, 'invalid model selection (--model "(default)")', ?, ?)
                    """,
                    (f"run_err_{idx}", idx + 1, str(self.tmp_root), str(self.tmp_root), str(self.tmp_root / "state"), now_iso, now_iso),
                )
            # Noisy open finding
            conn.execute(
                """
                INSERT INTO findings (id, project_id, feature_id, trigger_source, category, severity, evidence_json, fingerprint, occurrence_count, status, created_at, last_seen_at)
                VALUES ('fnd_noisy_1', 'proj_factory', 'chat.response', 'schedule', 'review_needs_fix', 'medium', '{}', 'fp_noisy_1', 25, 'open', ?, ?)
                """,
                (now_iso, now_iso),
            )

        digest = collect_factory_self_signals(self.db, self.tmp_root, lookback_days=30)
        sc = digest["summary_counts"]
        self.assertGreaterEqual(sc["factory_plans_count"], 1)
        self.assertGreaterEqual(sc["website_failover_count"], 4)
        self.assertGreaterEqual(sc["website_consensus_rejects"], 3)
        self.assertGreaterEqual(sc["failed_runs_count"], 2)
        self.assertGreaterEqual(sc["noisy_findings_count"], 1)

        synth_opps = synthesize_factory_opportunities(digest, sf_root=self.tmp_root)
        synth_cats = {o["category"] for o in synth_opps}
        self.assertIn("factory_website_flow_hardening", synth_cats)
        self.assertIn("factory_error_and_qa_hardening", synth_cats)
        self.assertIn("factory_reliability_fix", synth_cats)
        self.assertIn("factory_session_feedback_upgrade", synth_cats)
        for o in synth_opps:
            self.assertTrue(o["target_paths"])
            self.assertTrue(classify_kaizen_decision_impact(o)["is_major"])

        # 4) Multi-Agent Self-Audit (Screenshot 1 pattern: Critic + Pragmatist/Architect synthesis)
        audit_roles: list[str] = []

        def fake_audit_cli(**kwargs) -> dict:
            audit_roles.append(kwargs["role_tag"])
            return {
                "ok": True,
                "tokens_used": 350,
                "parsed": {
                    "summary": "Harden website mission failover blacklist before optimizing downstream projects.",
                    "proposals": [
                        {
                            "axis": "time",
                            "category": "factory_website_flow_hardening",
                            "priority": "P0",
                            "title": "Blacklist auth-failing models per mission so failover never loops 40x",
                            "description": "Skip models that failed auth on prior iterations in mission_engine.py.",
                            "target_paths": ["dashboard/control_plane/mission_engine.py", "projects/should_be_filtered.py"],
                            "expected_gain_pct": 25,
                        }
                    ],
                },
            }

        sa = self.director.run_factory_self_audit(force=True, lookback_days=30, invoke_fn=fake_audit_cli)
        self.assertTrue(sa["ok"])
        self.assertEqual(audit_roles, ["self_audit_critic", "self_audit_synthesizer"])
        self.assertEqual(sa["opportunities_upserted"], 1)
        self.assertEqual(sa["opportunities"][0]["target_paths"], ["dashboard/control_plane/mission_engine.py"])
        self.assertTrue((self.tmp_root / "knowledge-base" / "lessons-learned" / "factory-self-audit-log.md").is_file())

        # 5) Reliability Upgrade Pareto gate + Live Overlay Worktree + Cherry-Pick Approval!
        # Add an uncommitted live file to factory repo (like live SoftwareFactory dev tree!)
        (self.tmp_root / "dashboard" / "control_plane" / "uncommitted_new_module.py").write_text(
            "def live_helper() -> int:\n    return 42\n", encoding="utf-8"
        )
        self.director.upsert_profile("factory", {
            "enabled": True,
            "merge_policy": "auto_branch",
            "verify_command": "python3 -m unittest scripts/test_factory_smoke.py",
        })
        f_obs = self.director.observe_project("factory", run_checks=True, write_symbol_index=False)
        web_opp = next(o for o in f_obs["opportunities"] if o["category"] == "factory_website_flow_hardening")

        def fix_mission_engine_executor(wt_path: Path, opp: dict, agents: list, prof: dict) -> dict:
            # Verify live overlay mirrored uncommitted file into isolated worktree!
            self.assertTrue((wt_path / "dashboard" / "control_plane" / "uncommitted_new_module.py").is_file())
            me = wt_path / "dashboard" / "control_plane" / "mission_engine.py"
            me.write_text(
                me.read_text(encoding="utf-8") + "\nAUTH_FAILED_MODELS: set[str] = set()\n",
                encoding="utf-8",
            )
            return {"ok": True, "tokens_used": 900, "summary": "Added AUTH_FAILED_MODELS guard"}

        # Reliability upgrade accepts adding lines (+1 line -> space gain ~ -3%) without failing insufficient_gain!
        r_fix = self.director.run_cycle(
            "factory",
            opportunity_id=web_opp["id"],
            force_resource=True,
            pre_critic_invoke_fn=lambda **kw: {
                "ok": True, "tokens_used": 200, "gateway": "codex_local", "model": "gpt-6.3-astra",
                "parsed": {"decision": "proceed", "risk_level": "low", "analysis": "Safe guard", "guardrails": []},
            },
            executor_fn=fix_mission_engine_executor,
            critic_invoke_fn=lambda **kw: {
                "ok": True, "tokens_used": 200, "gateway": "codex_local", "model": "gpt-6.3-astra",
                "parsed": {"vote": "approve", "confidence": 0.95, "rationale": "Clean reliability fix"},
            },
        )
        self.assertTrue(r_fix["ok"])
        self.assertTrue(r_fix.get("exported"), f"Expected exported branch on reliability upgrade, got: {r_fix}")
        self.assertEqual(r_fix["cycle"]["pareto_verdict"]["verdict"], "reliability_verified")

        # Commit live repo cleanly, then approve_merge_cycle cherry-picks ONLY the Kaizen commit!
        run_git(self.tmp_root, ["add", "dashboard/control_plane/uncommitted_new_module.py"])
        run_git(self.tmp_root, ["commit", "-m", "chore: commit live module"])
        appr_f = self.director.approve_merge_cycle(r_fix["cycle"]["id"], approved_by="human_owner", push_main=False)
        self.assertTrue(appr_f["ok"] and appr_f["merged"], f"Expected cherry-pick merge, got: {appr_f}")
        self.assertIn("AUTH_FAILED_MODELS", (self.tmp_root / "dashboard" / "control_plane" / "mission_engine.py").read_text(encoding="utf-8"))

        # 6) Factory-First tick_once() prioritizes `factory` FIRST and does not auto-enable other projects
        self.director.set_director_config(enabled=True, focus_mode="factory_only")
        with mock.patch.object(self.director, "run_cycle", return_value={"ok": True, "deferred": False, "merged": False, "reason": ""}) as mock_rc:
            tk = self.director.tick_once(force_resource=True)
            self.assertEqual(tk["focus_mode"], "factory_only")
            self.assertEqual(mock_rc.call_args.args[0], "factory")

        # 7) HTTP API: GET /api/kaizen/signals, POST /api/kaizen/self-audit (signals_only) & POST /api/kaizen/director (focus_mode + unlimited 0)
        rt = ControlPlaneRuntime(sf_root=self.tmp_root, storage_guard=self.guard, db=self.db, use_sandbox=False)
        rt.ensure_initialized()
        secret = "phase14_secret"
        token = dash_server._make_session_token(secret)
        auth_headers = {
            "Host": "127.0.0.1:3456",
            "Origin": "http://127.0.0.1:3456",
            "Cookie": f"{dash_server.SESSION_COOKIE_NAME}={token}",
            "X-SF-Requested-With": "SoftwareFactory",
            "Content-Type": "application/json",
        }

        class _TestHandler(dash_server.DashboardHandler):
            _control_plane_override = rt

        try:
            with mock.patch.object(dash_server, "_load_auth_config", return_value=("pw", secret)):
                c_sig, _, raw_sig = _dispatch_handler(_TestHandler, "GET", "/api/kaizen/signals?days=30", headers=auth_headers)
                self.assertEqual(c_sig, 200)
                b_sig = json.loads(raw_sig)
                self.assertTrue(b_sig["ok"])
                self.assertGreaterEqual(b_sig["signal_digest"]["summary_counts"]["website_failover_count"], 4)

                c_dir, _, raw_dir = _dispatch_handler(
                    _TestHandler,
                    "POST",
                    "/api/kaizen/director",
                    headers=auth_headers,
                    body=json.dumps({"focus_mode": "factory_first", "daily_token_cap": 0, "max_cycles_per_day": 0}).encode("utf-8"),
                )
                self.assertEqual(c_dir, 200)
                b_dir = json.loads(raw_dir)
                self.assertEqual(b_dir["director"]["focus_mode"], "factory_first")
                self.assertTrue(b_dir["director"]["token_limit_unlimited"])
                self.assertTrue(b_dir["director"]["cycle_limit_unlimited"])

                c_sa, _, raw_sa = _dispatch_handler(
                    _TestHandler,
                    "POST",
                    "/api/kaizen/self-audit",
                    headers=auth_headers,
                    body=json.dumps({"signals_only": True, "lookback_days": 30}).encode("utf-8"),
                )
                self.assertEqual(c_sa, 200)
                b_sa = json.loads(raw_sa)
                self.assertTrue(b_sa["ok"])
                self.assertGreaterEqual(b_sa["opportunities_upserted"], 3)
        finally:
            rt.shutdown()

    def test_16_parallel_kaizen_slots_and_live_token_telemetry(self) -> None:
        """Phase 15: 4 parallel Kaizen workers run concurrently on distinct opportunities with live token telemetry & restart recovery."""
        st0 = self.director.set_director_config(enabled=True, max_parallel_cycles=4)
        self.assertEqual(st0["max_parallel_cycles"], 4)
        self.assertEqual(st0["director"]["max_parallel_cycles"], 4)

        # Ensure baseline + seed 5 distinct open opportunities with disjoint target_paths
        self.director.observe_project(self.sample_slug, run_checks=True, write_symbol_index=False)
        seeded = self.director._upsert_opportunities(
            self.sample_slug,
            [
                {
                    "fingerprint": f"par_fp_{i}",
                    "axis": ("space", "time", "energy", "energy", "space")[i],
                    "playbook_key": "energy-architecture-hardener",
                    "category": "factory_reliability_fix",
                    "title": f"Parallel Optimization Task #{i}",
                    "description": f"Isolated task #{i}",
                    "target_paths": [f"src/mod_{i}.js"],
                    "expected_gain_pct": 25.0 - i,
                    "estimated_tokens": 10000,
                    "roi_score": 9.9 - i * 0.1,
                }
                for i in range(5)
            ],
        )
        self.assertEqual(len(seeded), 5)

        # 1) Launch 4 concurrent run_cycle() workers — Barrier(4) PROVES true simultaneous execution!
        barrier = threading.Barrier(4)
        release_exec = threading.Event()
        claimed_opps: list[str] = []
        results: list[dict] = []
        lk = threading.Lock()
        in_flight_snapshot: dict = {}

        def parallel_pre_critic(**kwargs):
            return {
                "ok": True,
                "tokens_used": 12000,
                "gateway": "codex_local",
                "model": "gpt-6.3-astra",
                "parsed": {"decision": "proceed", "risk_level": "low", "analysis": "ok", "guardrails": []},
            }

        def parallel_exec(wt_path, opp, agents, prof):
            with lk:
                claimed_opps.append(opp["id"])
            barrier.wait(timeout=15.0)
            release_exec.wait(timeout=15.0)
            return {"ok": True, "tokens_used": 3000, "summary": f"done {opp['id']}"}

        # Enable agy_local + codex_local so pre_critic runs & populates live tokens BEFORE executor finishes
        for aid in ("agy_local", "codex_local"):
            self.db.upsert_adapter_capability(
                adapter_id=aid,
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

        threads = []
        for _ in range(4):
            def _w():
                res = self.director.run_cycle(
                    self.sample_slug,
                    dry_run=True,
                    force_resource=True,
                    bypass_kill_switch=True,
                    pre_critic_invoke_fn=parallel_pre_critic,
                    executor_fn=parallel_exec,
                )
                with lk:
                    results.append(res)

            t = threading.Thread(target=_w, daemon=True)
            t.start()
            threads.append(t)

        # Wait until all 4 workers reach executor_fn simultaneously
        deadline = time.monotonic() + 15.0
        while time.monotonic() < deadline:
            with lk:
                if len(claimed_opps) == 4:
                    break
            time.sleep(0.05)
        self.assertEqual(len(claimed_opps), 4, f"Expected 4 simultaneous workers, got {len(claimed_opps)}")
        # All 4 MUST have claimed strictly distinct opportunities (zero duplicate claims!)
        self.assertEqual(len(set(claimed_opps)), 4)

        # While all 4 are actively running: verify live token telemetry & 5th worker defers cleanly
        in_flight_snapshot = self.director.get_director_status()
        self.assertEqual(in_flight_snapshot["active_parallel_cycles"], 4)
        self.assertEqual(len(in_flight_snapshot["live_cycles"]), 4)
        tok_tel = in_flight_snapshot["token_telemetry"]
        # All 4 workers completed pre-critique (12,000 tok each = 48,000 live in-flight tokens, never stuck at 0!)
        self.assertEqual(tok_tel["tokens_in_flight"], 4 * 12000)
        self.assertEqual(
            tok_tel["effective_tokens_today"],
            tok_tel["tokens_used_today"] + tok_tel["tokens_in_flight"],
        )

        # 5th concurrent attempt MUST defer with parallel_slots_full
        res_5th = self.director.run_cycle(
            self.sample_slug,
            dry_run=True,
            force_resource=True,
            bypass_kill_switch=True,
            executor_fn=lambda *a: {"ok": True, "tokens_used": 100, "summary": "should not run"},
        )
        self.assertTrue(res_5th.get("deferred"))
        self.assertEqual(res_5th.get("reason"), "parallel_slots_full")

        # Release all 4 workers & join
        release_exec.set()
        for t in threads:
            t.join(timeout=15.0)
        self.assertEqual(len(results), 4)
        self.assertTrue(all(not r.get("deferred", False) for r in results), f"Unexpected deferral: {results}")

        # After completion: in-flight tokens drop back to 0 and all-time/today tokens reflect final sum without double-counting
        after_st = self.director.get_director_status()
        self.assertEqual(after_st["active_parallel_cycles"], 0)
        self.assertEqual(after_st["token_telemetry"]["tokens_in_flight"], 0)
        self.assertGreaterEqual(after_st["token_telemetry"]["tokens_used_today"], 4 * 3000)
        self.assertGreaterEqual(after_st["token_telemetry"]["tokens_all_time"], 4 * 3000)
        self.assertGreater(after_st["token_telemetry"]["avg_tokens_per_cycle"], 0)

        # 2) Verify reconcile_interrupted_cycles() recovers orphaned DB 'running' cycle + opportunity after restart
        with self.db.transaction() as conn:
            conn.execute(
                """
                INSERT INTO kaizen_cycles (
                    id, project_slug, opportunity_id, axis, playbook_key, merge_policy,
                    status, started_at, created_at
                ) VALUES ('kcyc_orphan_restart', ?, ?, 'energy', 'energy-architecture-hardener', 'auto_branch', 'running', '2026-12-12T00:00:00Z', '2026-12-12T00:00:00Z')
                """,
                (self.sample_slug, seeded[4]["id"]),
            )
            conn.execute(
                "UPDATE kaizen_opportunities SET status = 'running', last_cycle_id = 'kcyc_orphan_restart', attempt_count = 1 WHERE id = ?",
                (seeded[4]["id"],),
            )
        recovered = self.director.reconcile_interrupted_cycles()
        self.assertEqual(recovered, 1)
        with self.db.connection() as conn:
            c_row = conn.execute("SELECT status FROM kaizen_cycles WHERE id = 'kcyc_orphan_restart'").fetchone()
            o_row = conn.execute("SELECT status, attempt_count FROM kaizen_opportunities WHERE id = ?", (seeded[4]["id"],)).fetchone()
        self.assertEqual(c_row["status"], "deferred")
        self.assertEqual(o_row["status"], "open")
        self.assertEqual(int(o_row["attempt_count"]), 0)

    def test_17_strict_parallel_file_ownership_and_codex_token_accounting(self) -> None:
        """Parallel workers NEVER claim overlapping/wildcard files, hard-defer if an LLM strays into a sibling's file, and count Codex input+output tokens."""
        from adapters.parsing import parse_cli_output

        # 1) Codex NDJSON omitting `total_tokens` MUST compute `input_tokens + output_tokens`
        ndjson = "\n".join([
            json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "{\"decision\":\"proceed\"}"}}),
            json.dumps({"type": "turn.completed", "usage": {"input_tokens": 160442, "output_tokens": 1882, "cached_input_tokens": 145920}}),
        ])
        parsed = parse_cli_output("codex_local", ndjson, "")
        self.assertEqual(parsed["usage"]["total_tokens"], 162324)

        self.director.set_director_config(enabled=True, max_parallel_cycles=4)
        self.director.observe_project(self.sample_slug, run_checks=True, write_symbol_index=False)

        # Clear default discovered opps so only our exact collision test matrix is open
        with self.db.transaction() as conn:
            conn.execute(
                "UPDATE kaizen_opportunities SET status = 'superseded' WHERE project_slug = ?",
                (self.sample_slug,),
            )

        seeded = self.director._upsert_opportunities(
            self.sample_slug,
            [
                {
                    "fingerprint": "col_a",
                    "axis": "energy",
                    "playbook_key": "energy-architecture-hardener",
                    "category": "dead_code_pruning",
                    "title": "Worker A on index.js",
                    "target_paths": ["src/index.js"],
                    "expected_gain_pct": 10.0,
                    "estimated_tokens": 5000,
                    "roi_score": 9.5,
                },
                {
                    "fingerprint": "col_overlap",
                    "axis": "energy",
                    "playbook_key": "energy-architecture-hardener",
                    "category": "dead_code_pruning",
                    "title": "Overlapping Worker on index.js",
                    "target_paths": ["src/index.js", "src/extra.js"],
                    "expected_gain_pct": 10.0,
                    "estimated_tokens": 5000,
                    "roi_score": 9.0,
                },
                {
                    "fingerprint": "col_wild",
                    "axis": "energy",
                    "playbook_key": "energy-architecture-hardener",
                    "category": "dead_code_pruning",
                    "title": "Wildcard Worker (empty target_paths)",
                    "target_paths": [],
                    "expected_gain_pct": 10.0,
                    "estimated_tokens": 5000,
                    "roi_score": 8.5,
                },
            ],
        )
        self.assertEqual(len(seeded), 3)

        worker_a_entered = threading.Event()
        release_worker_a = threading.Event()

        def exec_a(wt_path, opp, agents, prof):
            worker_a_entered.set()
            release_worker_a.wait(timeout=10.0)
            return {"ok": True, "tokens_used": 1000, "summary": "noop"}

        t_a = threading.Thread(
            target=lambda: self.director.run_cycle(
                self.sample_slug,
                opportunity_id=seeded[0]["id"],
                dry_run=True,
                force_resource=True,
                bypass_kill_switch=True,
                executor_fn=exec_a,
            ),
            daemon=True,
        )
        t_a.start()
        self.assertTrue(worker_a_entered.wait(timeout=10.0))

        try:
            # 2) While Worker A owns src/index.js, neither overlapping nor wildcard opp may start!
            res_overlap = self.director.run_cycle(
                self.sample_slug,
                dry_run=True,
                force_resource=True,
                bypass_kill_switch=True,
                executor_fn=lambda *a: {"ok": True, "tokens_used": 100, "summary": "should not run"},
            )
            self.assertTrue(res_overlap.get("deferred"))
            self.assertEqual(res_overlap.get("reason"), "target_paths_overlap_running")

            # 3) Add a disjoint opportunity (src/disjoint.js), launch Worker B, and simulate Worker B straying onto src/index.js!
            disjoint_opp = self.director._upsert_opportunities(
                self.sample_slug,
                [{
                    "fingerprint": "col_disjoint",
                    "axis": "energy",
                    "playbook_key": "energy-architecture-hardener",
                    "category": "dead_code_pruning",
                    "title": "Worker B on disjoint.js",
                    "target_paths": ["src/disjoint.js"],
                    "expected_gain_pct": 10.0,
                    "estimated_tokens": 5000,
                    "roi_score": 8.0,
                }],
            )[0]

            def straying_exec_b(wt_path, opp, agents, prof):
                # Deliberately stray outside src/disjoint.js and modify Worker A's locked src/index.js!
                idx_file = wt_path / "src" / "index.js"
                idx_file.parent.mkdir(parents=True, exist_ok=True)
                prev = idx_file.read_text(encoding="utf-8") if idx_file.is_file() else ""
                idx_file.write_text(prev + "\n// stray edit\n", encoding="utf-8")
                return {"ok": True, "tokens_used": 2000, "summary": "strayed into index.js"}

            res_b = self.director.run_cycle(
                self.sample_slug,
                opportunity_id=disjoint_opp["id"],
                dry_run=True,
                force_resource=True,
                bypass_kill_switch=True,
                executor_fn=straying_exec_b,
            )
            self.assertTrue(res_b.get("deferred"), f"Expected hard deferral on cross-worker file collision, got: {res_b}")
            self.assertIn("Cross-worker file-ownership collision avoided", res_b["cycle"]["summary"])
            self.assertIn("src/index.js", res_b["cycle"]["summary"])
            with self.db.connection() as conn:
                b_opp_row = conn.execute("SELECT status, cooldown_until FROM kaizen_opportunities WHERE id = ?", (disjoint_opp["id"],)).fetchone()
            self.assertEqual(b_opp_row["status"], "open")
            self.assertIsNone(b_opp_row["cooldown_until"])
        finally:
            release_worker_a.set()
            t_a.join(timeout=10.0)

    def test_18_multi_round_builder_astra_debate_revision_and_success_filter(self) -> None:
        """Builder ↔ GPT-6.3-Astra multi-round debate resolves `revise` in the SAME worktree instead of discarding Round 1, and dashboard returns `successful_cycles`."""
        for aid in ("agy_local", "codex_local"):
            self.db.upsert_adapter_capability(
                adapter_id=aid,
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

        self.director.set_director_config(enabled=True)
        self.director.upsert_profile(self.sample_slug, {"merge_policy": "auto_merge_main"})
        self.director.observe_project(self.sample_slug, run_checks=True, write_symbol_index=False)

        opp = self.director._upsert_opportunities(
            self.sample_slug,
            [{
                "fingerprint": "debate_revise_1",
                "axis": "time",
                "playbook_key": "turbo-speed-optimizer",
                "category": "factory_reliability_fix",
                "title": "Fix async route with multi-round debate",
                "target_paths": ["src/app/api/items/route.ts"],
                "expected_gain_pct": 20.0,
                "estimated_tokens": 12000,
                "roi_score": 9.8,
            }],
        )[0]

        builder_rounds: list[dict] = []
        critic_rounds: list[int] = []

        def pre_ok(**kwargs) -> dict:
            return {
                "ok": True,
                "tokens_used": 600,
                "gateway": "codex_local",
                "model": "gpt-6.3-astra",
                "parsed": {
                    "decision": "refine_scope",
                    "risk_level": "medium",
                    "analysis": "Proceed surgically on route.ts",
                    "guardrails": ["Add error handling guard"],
                },
            }

        def iterative_builder(wt_path: Path, opp_in: dict, agents: list, prof: dict) -> dict:
            rnum = int(opp_in.get("revision_round") or 1)
            fb = opp_in.get("revision_feedback")
            builder_rounds.append({"round": rnum, "feedback": fb})
            route_file = wt_path / "src" / "app" / "api" / "items" / "route.ts"
            if rnum == 1:
                route_file.write_text(
                    "import { readFile } from 'node:fs/promises';\n"
                    "export async function GET() {\n"
                    "  const raw = await readFile('/tmp/items.json', 'utf8');\n"
                    "  return { raw, sql: 'SELECT id FROM items' };\n"
                    "}\n",
                    encoding="utf-8",
                )
            else:
                # Round 2 addresses GPT-6.3-Astra's exact `required_fixes` in the SAME worktree!
                route_file.write_text(
                    "import { readFile } from 'node:fs/promises';\n"
                    "export async function GET() {\n"
                    "  try {\n"
                    "    const raw = await readFile('/tmp/items.json', 'utf8');\n"
                    "    return { raw, sql: 'SELECT id, name FROM items' };\n"
                    "  } catch {\n"
                    "    return { raw: '[]', sql: 'SELECT id, name FROM items' };\n"
                    "  }\n"
                    "}\n",
                    encoding="utf-8",
                )
            return {"ok": True, "tokens_used": 2000, "summary": f"Builder round {rnum} edit"}

        def two_round_astra_critic(**kwargs) -> dict:
            rr = int(kwargs.get("revision_round") or 1)
            critic_rounds.append(rr)
            if rr == 1:
                return {
                    "ok": True,
                    "tokens_used": 800,
                    "gateway": "codex_local",
                    "model": "gpt-6.3-astra",
                    "parsed": {
                        "vote": "revise",
                        "confidence": 0.92,
                        "rationale": "Route lacks try/catch fallback when /tmp/items.json is missing.",
                        "required_fixes": ["Wrap readFile in try/catch returning safe fallback"],
                    },
                }
            # Round 2 sees prior debate history and approves the fixed diff!
            hist = kwargs.get("debate_history") or []
            self.assertTrue(any(h.get("phase") == "council_review" and h.get("round") == 1 for h in hist))
            return {
                "ok": True,
                "tokens_used": 700,
                "gateway": "codex_local",
                "model": "gpt-6.3-astra",
                "parsed": {
                    "vote": "approve",
                    "confidence": 0.96,
                    "rationale": "Try/catch fallback added cleanly; all guardrails satisfied.",
                },
            }

        def passing_bench(wt_path: Path, prof: dict, baseline: dict | None) -> dict:
            base = baseline or {}
            return {
                "metrics": {
                    "git_sha": "cand-debate-sha",
                    "branch": "kaizen-debate",
                    "source_files_count": int(base.get("source_files_count") or 4),
                    "effective_loc": int(base.get("effective_loc") or 60),
                    "duplicate_lines_est": int(base.get("duplicate_lines_est") or 0),
                    "dead_export_candidates": int(base.get("dead_export_candidates") or 0),
                    "dependency_count": int(base.get("dependency_count") or 1),
                    "bundle_size_kb": 0.0,
                    "client_js_kb": 0.0,
                    "css_kb": 0.0,
                    "typecheck_ms": base.get("typecheck_ms"),
                    "test_ms": float(base.get("test_ms") or 100.0) * 0.85,
                    "perf_hotspots_count": 0,
                    "lint_errors": 0,
                    "type_errors": 0,
                    "test_passed": int(base.get("test_passed") or 2),
                    "test_failed": 0,
                    "context_tokens_est": int(base.get("context_tokens_est") or 1000),
                    "space_score": 100.0,
                    "time_score": 135.0,
                    "energy_score": 100.0,
                    "composite_score": 115.0,
                },
                "details": {},
            }

        res = self.director.run_cycle(
            self.sample_slug,
            opportunity_id=opp["id"],
            force_resource=True,
            max_revision_rounds=2,
            pre_critic_invoke_fn=pre_ok,
            executor_fn=iterative_builder,
            benchmark_fn=passing_bench,
            critic_invoke_fn=two_round_astra_critic,
            post_merge_verify_fn=lambda p, pr: {"ok": True},
        )
        self.assertTrue(res.get("merged"), f"Expected 2-round revision to succeed & merge, got: {res}")
        self.assertEqual(len(builder_rounds), 2)
        self.assertEqual(critic_rounds, [1, 2])
        self.assertIn("Wrap readFile in try/catch", str(builder_rounds[1]["feedback"]))
        cv = res["cycle"]["council_verdict"]
        self.assertEqual(cv["rounds_completed"], 2)
        self.assertGreaterEqual(len(cv["debate_transcript"]), 5)

        # Verify project dashboard exposes `successful_cycles` & `cycle_status_counts`
        dash = self.director.get_project_dashboard(self.sample_slug)
        self.assertGreaterEqual(len(dash["successful_cycles"]), 1)
        self.assertEqual(dash["successful_cycles"][0]["id"], res["cycle"]["id"])
        self.assertGreaterEqual(dash["cycle_status_counts"].get("merged", 0), 1)

    def test_19_critic_credit_exhaustion_auto_failover_enables_export(self) -> None:
        """When codex_local runs out of credits, Director auto-fails over READ-ONLY critique to an independent agy_local model & exports cleanly."""
        for aid in ("agy_local", "codex_local"):
            self.db.upsert_adapter_capability(
                adapter_id=aid,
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
        self.director.set_director_config(enabled=True)
        self.director.upsert_profile(self.sample_slug, {"merge_policy": "auto_merge_main"})
        obs = self.director.observe_project(self.sample_slug, run_checks=True, write_symbol_index=False)
        major_opp = next(
            o for o in obs["opportunities"]
            if o["category"] == "eliminate_blocking_io_waterfalls"
        )

        pre_calls: list[tuple[str, str]] = []
        post_calls: list[tuple[str, str]] = []

        def pre_credit_failover(**kwargs) -> dict:
            ag = kwargs["critic_agent"]
            pre_calls.append((ag["model_gateway"], ag["model_name"]))
            if ag["model_gateway"] == "codex_local":
                return {
                    "ok": False,
                    "parsed": {},
                    "tokens_used": 0,
                    "gateway": "codex_local",
                    "model": "gpt-6.3-astra",
                    "error": "Your workspace is out of credits. Ask your workspace owner to refill in order to continue.",
                }
            # Fallback independent READ-ONLY model on agy_local approves with guardrails!
            return {
                "ok": True,
                "tokens_used": 620,
                "gateway": ag["model_gateway"],
                "model": ag["model_name"],
                "parsed": {
                    "decision": "refine_scope",
                    "risk_level": "medium",
                    "analysis": "Switch readFileSync to async readFile with error guard.",
                    "counterarguments": ["Handle missing file cleanly"],
                    "guardrails": ["Preserve GET response shape"],
                    "recommended_plan": ["Use fs/promises readFile"],
                },
            }

        def post_credit_failover(**kwargs) -> dict:
            ag = kwargs["critic_agent"]
            post_calls.append((ag["model_gateway"], ag["model_name"]))
            return {
                "ok": True,
                "tokens_used": 540,
                "gateway": ag["model_gateway"],
                "model": ag["model_name"],
                "parsed": {
                    "vote": "approve",
                    "confidence": 0.94,
                    "rationale": "Clean async refactor passing all guardrails and tests.",
                },
            }

        def surgical_exec(wt_path: Path, opp: dict, agents: list, prof: dict) -> dict:
            route_file = wt_path / "src" / "app" / "api" / "items" / "route.ts"
            route_file.write_text(
                "import { readFile } from 'node:fs/promises';\n"
                "export async function GET() {\n"
                "  const raw = await readFile('/tmp/items.json', 'utf8');\n"
                "  return { raw, sql: 'SELECT id, name FROM items' };\n"
                "}\n",
                encoding="utf-8",
            )
            return {"ok": True, "tokens_used": 1800, "summary": "Switched to async readFile"}

        def fast_bench(wt_path: Path, prof: dict, baseline: dict | None) -> dict:
            base = baseline or {}
            return {
                "metrics": {
                    "git_sha": "cand-failover-sha",
                    "branch": "kaizen-failover",
                    "source_files_count": int(base.get("source_files_count") or 4),
                    "effective_loc": int(base.get("effective_loc") or 60),
                    "duplicate_lines_est": int(base.get("duplicate_lines_est") or 0),
                    "dead_export_candidates": int(base.get("dead_export_candidates") or 0),
                    "dependency_count": int(base.get("dependency_count") or 1),
                    "bundle_size_kb": 0.0,
                    "client_js_kb": 0.0,
                    "css_kb": 0.0,
                    "typecheck_ms": base.get("typecheck_ms"),
                    "test_ms": float(base.get("test_ms") or 100.0) * 0.85,
                    "perf_hotspots_count": 0,
                    "lint_errors": 0,
                    "type_errors": 0,
                    "test_passed": int(base.get("test_passed") or 2),
                    "test_failed": 0,
                    "context_tokens_est": int(base.get("context_tokens_est") or 1000),
                    "space_score": 100.0,
                    "time_score": 138.0,
                    "energy_score": 100.0,
                    "composite_score": 116.0,
                },
                "details": {},
            }

        res = self.director.run_cycle(
            self.sample_slug,
            opportunity_id=major_opp["id"],
            force_resource=True,
            pre_critic_invoke_fn=pre_credit_failover,
            executor_fn=surgical_exec,
            benchmark_fn=fast_bench,
            critic_invoke_fn=post_credit_failover,
            post_merge_verify_fn=lambda p, pr: {"ok": True},
        )
        self.assertTrue(res.get("merged"), f"Expected credit-failover critic cycle to merge, got: {res}")
        # Pre-execution tried codex_local first, hit out-of-credits, and failed over to independent agy_local model!
        self.assertEqual(len(pre_calls), 2)
        self.assertEqual(pre_calls[0], ("codex_local", "gpt-6.3-astra"))
        self.assertEqual(pre_calls[1][0], "agy_local")
        self.assertIn("carbon", pre_calls[1][1])
        # Post-execution saw codex_local already on credit cooldown and went straight to agy_local fallback!
        self.assertEqual(len(post_calls), 1)
        self.assertEqual(post_calls[0][0], "agy_local")
        self.assertIn("carbon", post_calls[0][1])

        cv = res["cycle"]["council_verdict"]
        self.assertTrue(cv.get("astra_reviewed"))
        self.assertTrue(cv.get("critic_failover_used"))
        self.assertEqual(cv["pre_critique"].get("failover_from"), "codex_local/gpt-6.3-astra")

        st = self.director.get_director_status()
        cf = st.get("critic_failover") or {}
        self.assertTrue(cf.get("active"))
        self.assertEqual(cf.get("primary_gateway"), "codex_local")
        self.assertEqual(cf.get("fallback_gateway"), "agy_local")
        self.assertIn("carbon", str(cf.get("fallback_model") or ""))

        # Verify Self-Audit Perspective 1 also fails over cleanly when codex_local is out of credits
        from control_plane.factory_self_optimizer import run_factory_multi_agent_self_audit

        sa_calls: list[tuple[str, str]] = []

        def sa_mock(**kwargs) -> dict:
            sa_calls.append((kwargs["gateway"], kwargs["model"]))
            if kwargs["gateway"] == "codex_local":
                return {"ok": False, "parsed": {}, "tokens_used": 0, "raw": "", "error": "Your workspace is out of credits."}
            return {
                "ok": True,
                "tokens_used": 500,
                "raw": "",
                "error": "",
                "parsed": {
                    "summary": "Fallback self-audit succeeded",
                    "proposals": [
                        {
                            "axis": "energy",
                            "category": "factory_reliability_fix",
                            "priority": "P0",
                            "title": "Harden critic failover telemetry and recovery",
                            "description": "Ensure out-of-credits errors recover cleanly.",
                            "target_paths": ["dashboard/control_plane/autonomous_director.py"],
                            "expected_gain_pct": 18,
                        }
                    ],
                },
            }

        sa_res = run_factory_multi_agent_self_audit(
            SF_ROOT,
            {"summary_counts": {}},
            verified_gateways=[
                {"adapter_id": "agy_local", "production_enabled": 1},
                {"adapter_id": "codex_local", "production_enabled": 1},
            ],
            invoke_fn=sa_mock,
            write_log=False,
        )
        self.assertTrue(sa_res.get("ok"))
        self.assertEqual(len(sa_calls), 2)
        self.assertEqual(sa_calls[0][0], "codex_local")
        self.assertEqual(sa_calls[1][0], "agy_local")
        self.assertGreaterEqual(sa_res.get("proposals_count", 0), 1)

    def test_20_retention_never_sweeps_running_kaizen_worktree(self) -> None:
        """RetentionManager must NEVER delete a live running Kaizen cycle's worktree during periodic cleanup."""
        from control_plane.governance_store import GovernanceStore
        from control_plane.retention import RetentionManager

        wt_live = self.guard.config.worktrees_dir / self.sample_slug / "kcyc_live_protected"
        wt_orphan = self.guard.config.worktrees_dir / self.sample_slug / "kcyc_stale_orphan"
        wt_live.mkdir(parents=True, exist_ok=True)
        wt_orphan.mkdir(parents=True, exist_ok=True)
        (wt_live / "marker.txt").write_text("alive", encoding="utf-8")
        (wt_orphan / "marker.txt").write_text("orphan", encoding="utf-8")

        now = "2026-12-12T15:00:00.000000Z"
        with self.db.transaction() as conn:
            conn.execute(
                """
                INSERT INTO kaizen_cycles (
                    id, project_slug, axis, playbook_key, merge_policy, status,
                    worktree_path, started_at, created_at
                ) VALUES (?, ?, 'energy', 'energy-architecture-hardener', 'auto_branch', 'running', ?, ?, ?)
                """,
                ("kcyc_live_protected", self.sample_slug, str(wt_live), now, now),
            )

        rm = RetentionManager(self.db, self.guard, GovernanceStore(self.db), self.wt)
        res = rm.run_retention(dry_run=False, min_worktree_age_seconds=0.0)
        self.assertTrue(wt_live.exists(), "Running Kaizen cycle worktree MUST NEVER be swept by RetentionManager!")
        self.assertFalse(wt_orphan.exists(), "Genuine orphaned worktree should still be swept cleanly.")
        self.assertIn(str(wt_orphan.resolve()), res.get("cleaned_worktrees") or [])

    def test_21_meta_kaizen_auto_deploy_and_quota_fast_fail(self) -> None:
        """Verify quota fast-fail detector, Meta-Kaizen self-improvement synthesis, and coordinated auto-deploy drain."""
        import cli_adapters
        from control_plane.factory_self_optimizer import (
            is_factory_self_opt_opportunity,
            synthesize_factory_opportunities,
        )

        # 1) Quota fast-fail detector catches fatal provider JSON error frames & stderr, ignores normal code lines
        self.assertTrue(
            cli_adapters._detect_fatal_quota_line(
                '{"type":"error","message":"Your workspace is out of credits. Ask your workspace owner to refill."}',
                is_stderr=False,
            )
        )
        self.assertTrue(
            cli_adapters._detect_fatal_quota_line("Error: insufficient_quota for project", is_stderr=True)
        )
        self.assertEqual(
            cli_adapters._detect_fatal_quota_line('    "Your workspace is out of credits"  # normal code line', is_stderr=False),
            "",
        )

        # 2) Meta-Kaizen synthesizes self-improving process upgrades when Kaizen health shows friction/discards
        digest = {
            "sessions": {},
            "human_feedback": {},
            "errors": {},
            "website_missions": {},
            "kaizen_health": {
                "recent_cycles_total": 10,
                "merged_count": 2,
                "exported_count": 0,
                "discarded_or_failed_count": 4,
                "rolled_back_count": 0,
                "multi_round_revision_count": 3,
                "wasted_discard_tokens": 900_000,
                "success_rate_pct": 33.3,
                "failure_buckets": [{"bucket": "council_rejected", "count": 3}],
                "recurring_critic_fixes": ["autonomous_director.py: tighten prompt context"],
            },
        }
        opps = synthesize_factory_opportunities(digest, sf_root=SF_ROOT)
        meta = [o for o in opps if o["category"] == "factory_kaizen_meta_upgrade"]
        self.assertEqual(len(meta), 1, f"Expected 1 Meta-Kaizen opportunity, got {opps}")
        self.assertIn("[Meta-Kaizen]", meta[0]["title"])
        self.assertTrue(is_factory_self_opt_opportunity(meta[0]))

        # 3) Coordinated Auto-Deploy waits while sibling Kaizen slots are active, then deploys once drained!
        deployed_payloads: list[dict] = []
        self.director._deploy_fn = lambda p: (deployed_payloads.append(dict(p)) or {"ok": True})
        self.director._queue_factory_auto_deploy(merged_sha="deadbeef1234", cycle_id="kcyc_test_1", title="Meta-Kaizen fix")
        # Simulate an active sibling slot -> must NOT deploy mid-flight!
        with self.director._lock:
            self.director._active_cycle_slots["kcyc_sibling"] = "kaizen_director:slot:1"
        r_wait = self.director._maybe_trigger_factory_auto_deploy()
        self.assertIsNotNone(r_wait)
        assert r_wait is not None
        self.assertFalse(r_wait["triggered"])
        self.assertEqual(r_wait["reason"], "draining_active_kaizen_workers")
        self.assertEqual(deployed_payloads, [])

        # Drain completes -> deploys immediately and clears pending state!
        with self.director._lock:
            self.director._active_cycle_slots.pop("kcyc_sibling", None)
        r_go = self.director._maybe_trigger_factory_auto_deploy()
        self.assertIsNotNone(r_go)
        assert r_go is not None
        self.assertTrue(r_go["triggered"])
        self.assertTrue(r_go["ok"])
        self.assertEqual(len(deployed_payloads), 1)
        self.assertEqual(deployed_payloads[0]["sha"], "deadbeef1234")
        st = self.director.get_director_status()
        self.assertIsNone(st["auto_deploy"]["pending"])
        self.assertIsNotNone(st["auto_deploy"]["last_deploy"])

    def test_22_coordinated_deploy_barrier_and_backlog_first_drain(self) -> None:
        """Verify Factory-Wide Coordinated Deploy Barrier pauses Missions+Kaizen until all turns finish, and Backlog-First clears Deferred/Rejected before Brand-New."""
        from control_plane.mission_engine import MissionEngine

        # 1) Factory-Wide Deploy Barrier coordinates BOTH Kaizen Director AND MissionEngine
        missions = MissionEngine(
            self.db,
            self.guard,
            self.director.governor,
            sf_root=SF_ROOT,
            deploy_coordinator=self.director.deploy_coord,
        )
        self.director.missions = missions
        self.director.set_director_config(enabled=True)

        deployed: list[dict] = []
        self.director._deploy_fn = lambda p: (deployed.append(dict(p)) or {"ok": True})
        self.director._queue_factory_auto_deploy(merged_sha="cafebabe9999", cycle_id="kcyc_coord_1", title="Coordinated upgrade")
        self.assertTrue(self.director.deploy_coord.is_draining())

        # Simulate active Mission turn -> MissionEngine refuses NEW turns, and Director waits for Mission to finish!
        with missions._lock:
            missions._live_turns["mis_running_1"] = {"mission_id": "mis_running_1"}
        m_tick = missions.scheduler_tick(async_dispatch=False)
        self.assertFalse(m_tick.get("dispatched"))
        self.assertEqual(m_tick.get("reason"), "draining_for_coordinated_deploy")

        d_tick = self.director.tick_once(force_resource=True, spawn_parallel=True)
        self.assertEqual(d_tick["results"][0]["reason"], "draining_for_coordinated_deploy")
        self.assertTrue(any("mission_engine" in w for w in (d_tick["results"][0].get("waiting_on") or [])))
        self.assertEqual(deployed, [], "MUST NOT deploy while MissionEngine has an active in-flight turn!")

        # Mission turn finishes & signals idle -> coordinated deploy fires automatically!
        with missions._lock:
            missions._live_turns.pop("mis_running_1", None)
        missions.deploy_coord.notify_party_idle("mission_engine")
        self.assertEqual(len(deployed), 1)
        self.assertEqual(deployed[0]["sha"], "cafebabe9999")
        self.assertFalse(self.director.deploy_coord.is_draining())

        # 2) Strict Backlog-First Policy on `factory`: Tier 0 (Deferred) -> Tier 1 (Discarded) BEFORE Tier 2 (Brand-New even with higher ROI!)
        now = "2026-12-12T15:00:00.000000Z"
        seeded = self.director._upsert_opportunities(
            "factory",
            [
                {
                    "fingerprint": "bf_new_high_roi",
                    "axis": "energy",
                    "playbook_key": "energy-architecture-hardener",
                    "category": "factory_reliability_fix",
                    "title": "Brand-new high-ROI task (must WAIT until backlog cleared)",
                    "target_paths": ["dashboard/control_plane/kpi.py"],
                    "expected_gain_pct": 40.0,
                    "estimated_tokens": 10000,
                    "roi_score": 9.9,
                },
                {
                    "fingerprint": "bf_failed_conn_mid_roi",
                    "axis": "energy",
                    "playbook_key": "energy-architecture-hardener",
                    "category": "factory_reliability_fix",
                    "title": "Previously failed connection/timeout task (Tier 1 - RETRYABLE)",
                    "target_paths": ["dashboard/control_plane/db.py"],
                    "expected_gain_pct": 15.0,
                    "estimated_tokens": 15000,
                    "roi_score": 2.0,
                },
                {
                    "fingerprint": "bf_rejected_bad_proposal",
                    "axis": "energy",
                    "playbook_key": "energy-architecture-hardener",
                    "category": "factory_reliability_fix",
                    "title": "Legitimately rejected proposal (FINAL - MUST NOT RETRY)",
                    "target_paths": ["dashboard/control_plane/retention.py"],
                    "expected_gain_pct": 30.0,
                    "estimated_tokens": 12000,
                    "roi_score": 8.5,
                },
                {
                    "fingerprint": "bf_deferred_low_roi",
                    "axis": "time",
                    "playbook_key": "turbo-speed-optimizer",
                    "category": "factory_reliability_fix",
                    "title": "Previously deferred/interrupted task (Tier 0 - RETRYABLE)",
                    "target_paths": ["dashboard/control_plane/routines.py"],
                    "expected_gain_pct": 10.0,
                    "estimated_tokens": 15000,
                    "roi_score": 1.0,
                },
            ],
        )
        by_fp = {o["fingerprint"]: o for o in seeded}
        with self.db.transaction() as conn:
            conn.execute(
                """
                INSERT INTO kaizen_cycles (id, project_slug, opportunity_id, axis, playbook_key, merge_policy, status, summary, immutable_guard_json, started_at, created_at)
                VALUES ('kcyc_prev_def', 'factory', ?, 'time', 'turbo-speed-optimizer', 'auto_merge_main', 'deferred', 'Interrupted by server restart', '{}', ?, ?)
                """,
                (by_fp["bf_deferred_low_roi"]["id"], now, now),
            )
            conn.execute(
                """
                INSERT INTO kaizen_cycles (id, project_slug, opportunity_id, axis, playbook_key, merge_policy, status, summary, immutable_guard_json, started_at, created_at)
                VALUES ('kcyc_prev_fail', 'factory', ?, 'energy', 'energy-architecture-hardener', 'auto_merge_main', 'failed', 'Connection lost during CLI execution', '{"violations":[{"path":"scripts/test_x.py"}]}', ?, ?)
                """,
                (by_fp["bf_failed_conn_mid_roi"]["id"], now, now),
            )
            conn.execute(
                """
                INSERT INTO kaizen_cycles (id, project_slug, opportunity_id, axis, playbook_key, merge_policy, status, summary, immutable_guard_json, started_at, created_at)
                VALUES ('kcyc_prev_rej', 'factory', ?, 'energy', 'energy-architecture-hardener', 'auto_merge_main', 'discarded', '[gpt-6.3-astra phản biện từ chối]: Đề xuất không cần thiết', '{}', ?, ?)
                """,
                (by_fp["bf_rejected_bad_proposal"]["id"], now, now),
            )
            conn.execute("UPDATE kaizen_opportunities SET last_cycle_id = 'kcyc_prev_def', attempt_count = 1 WHERE id = ?", (by_fp["bf_deferred_low_roi"]["id"],))
            conn.execute("UPDATE kaizen_opportunities SET last_cycle_id = 'kcyc_prev_fail', attempt_count = 1, status = 'cooldown', cooldown_until = '2099-01-01T00:00:00Z' WHERE id = ?", (by_fp["bf_failed_conn_mid_roi"]["id"],))
            conn.execute("UPDATE kaizen_opportunities SET last_cycle_id = 'kcyc_prev_rej', attempt_count = 1, status = 'cooldown', cooldown_until = '2099-01-01T00:00:00Z' WHERE id = ?", (by_fp["bf_rejected_bad_proposal"]["id"],))

        # Backlog status counts ONLY retryable items (1 deferred + 1 failed), NEVER finalized rejections!
        bs = self.director._get_backlog_status("factory")
        self.assertEqual(bs["deferred_count"], 1)
        self.assertEqual(bs["failed_count"], 1)
        self.assertEqual(bs["retryable_count"], 2)
        self.assertTrue(bs["backlog_drain_mode"])

        # Claim #1 MUST pick Tier 0 (deferred) over ROI-9.9 brand-new AND auto-retire rejected proposal!
        c1, _ = self.director._claim_next_opportunity("factory", cycle_id="kcyc_c1")
        self.assertIsNotNone(c1)
        assert c1 is not None
        self.assertEqual(c1["fingerprint"], "bf_deferred_low_roi")
        with self.db.connection() as conn:
            rej_status = conn.execute("SELECT status FROM kaizen_opportunities WHERE id = ?", (by_fp["bf_rejected_bad_proposal"]["id"],)).fetchone()["status"]
        self.assertEqual(rej_status, "superseded", "Legitimately rejected proposal must be permanently retired, never retried")

        # Claim #2: Tier 1 (failed connection) is still in cooldown -> auto-wakes retryable fail instead of touching brand-new ROI-9.9!
        c2, _ = self.director._claim_next_opportunity("factory", cycle_id="kcyc_c2")
        self.assertIsNotNone(c2)
        assert c2 is not None
        self.assertEqual(c2["fingerprint"], "bf_failed_conn_mid_roi")
        pm = self.director._get_last_cycle_postmortem({"last_cycle_id": "kcyc_prev_fail"})
        self.assertIn("scripts/test_x.py", pm)

        # Claim #3 while retryable Tier 0 & Tier 1 are still running -> MUST NOT jump ahead to brand-new Tier 2!
        c3, reason3 = self.director._claim_next_opportunity("factory", cycle_id="kcyc_c3")
        self.assertIsNone(c3)
        self.assertEqual(reason3, "no_eligible_opportunity")

        # Once retryable Tier 0 & Tier 1 finish (`merged`), Tier 2 (brand-new) is now eligible (rejected item is NEVER claimed)!
        self.director._set_opportunity_state(by_fp["bf_deferred_low_roi"]["id"], status="merged", cycle_id="kcyc_c1")
        self.director._set_opportunity_state(by_fp["bf_failed_conn_mid_roi"]["id"], status="merged", cycle_id="kcyc_c2")
        c4, _ = self.director._claim_next_opportunity("factory", cycle_id="kcyc_c4")
        self.assertIsNotNone(c4)
        assert c4 is not None
        self.assertEqual(c4["fingerprint"], "bf_new_high_roi")

        # Verify _finalize_discard: `discarded` -> final `superseded` immediately; `failed` -> retryable `cooldown`!
        prof_f = self.director.get_or_create_profile("factory")
        with self.db.transaction() as conn:
            conn.execute(
                "INSERT INTO kaizen_cycles (id, project_slug, opportunity_id, axis, playbook_key, merge_policy, status, started_at, created_at) VALUES ('kcyc_c4', 'factory', ?, 'energy', 'energy-architecture-hardener', 'auto_merge_main', 'running', ?, ?)",
                (c4["id"], now, now),
            )
        self.director._finalize_discard("kcyc_c4", "factory", c4, prof_f, status="failed", reason="Socket timeout", tokens_used=100, t0=time.monotonic())
        with self.db.connection() as conn:
            st_fail = conn.execute("SELECT status FROM kaizen_opportunities WHERE id = ?", (c4["id"],)).fetchone()["status"]
        self.assertEqual(st_fail, "cooldown", "Transient `failed` must remain retryable")
        self.director._finalize_discard("kcyc_c4", "factory", c4, prof_f, status="discarded", reason="Council rejected: unnecessary refactor", tokens_used=100, t0=time.monotonic())
        with self.db.connection() as conn:
            st_rej = conn.execute("SELECT status FROM kaizen_opportunities WHERE id = ?", (c4["id"],)).fetchone()["status"]
        self.assertEqual(st_rej, "superseded", "Legitimate `discarded`/rejected must retire permanently")

    def test_23_stale_frontier_git_sha_auto_refreshes_baseline(self) -> None:
        """When external/manual commits advance HEAD past frontier git_sha, observe_project & run_cycle auto-promote fresh HEAD as frontier."""
        import subprocess
        obs1 = self.director.observe_project(self.sample_slug, run_checks=True, write_symbol_index=False)
        old_snap = obs1["snapshot"]
        old_sha = old_snap["git_sha"]
        self.assertTrue(old_sha)
        self.assertEqual(old_snap["is_frontier"], 1)

        # Simulate a manual feature commit that adds 150 lines to the repo (advancing HEAD beyond old frontier)
        extra_file = self.sample_dir / "src" / "manual_feature.js"
        extra_file.write_text(
            "\n".join(f"export function feat_{i}(x) {{ return x + {i}; }}" for i in range(150)) + "\n",
            encoding="utf-8",
        )
        subprocess.run(["git", "add", "."], cwd=str(self.sample_dir), check=True)
        subprocess.run(["git", "commit", "-m", "feat: manual feature outside kaizen"], cwd=str(self.sample_dir), check=True)
        new_head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=str(self.sample_dir), text=True).strip()
        self.assertNotEqual(new_head, old_sha)

        # Before refresh, frontier still points to old_sha; observe_project(run_checks=True) must auto-promote new_head!
        stale_before = self.director.get_frontier_snapshot(self.sample_slug)
        self.assertEqual(stale_before["git_sha"], old_sha)
        obs2 = self.director.observe_project(self.sample_slug, run_checks=True, write_symbol_index=False)
        self.assertEqual(obs2["snapshot"]["git_sha"], new_head)
        self.assertEqual(obs2["snapshot"]["is_frontier"], 1)
        fresh_after = self.director.get_frontier_snapshot(self.sample_slug)
        self.assertEqual(fresh_after["git_sha"], new_head)
        self.assertGreater(fresh_after["effective_loc"], old_snap["effective_loc"])

        # Also verify run_cycle() detects stale frontier SHA and auto-refreshes before claiming/running!
        with self.db.transaction() as conn:
            conn.execute("UPDATE kaizen_snapshots SET git_sha = ? WHERE id = ?", ("0000stale0000", fresh_after["id"]))
        res = self.director.run_cycle(
            self.sample_slug,
            force_resource=True,
            bypass_kill_switch=True,
            opportunity_id="nonexistent_opp_id",
        )
        self.assertTrue(res.get("deferred"))
        self.assertEqual(res.get("reason"), "no_eligible_opportunity")
        refreshed = self.director.get_frontier_snapshot(self.sample_slug)
        self.assertEqual(refreshed["git_sha"], new_head)

    def test_24_synchronized_batch_merge_deploy_and_github_push(self) -> None:
        """Verify synchronized rest-round workflow:
        1) Auto wave on `factory` defers GitHub push until rest round drains all active workers, then deploys & pushes ONLY single `origin/kaizen` (never `origin/main` or per-cycle PRs).
        2) Multiple staged `exported` branches do NOT push individually; 1-click POST `/api/kaizen/sync-merge-deploy` enters/upgrades rest round, waits for active workers, batch-merges all valid branches (isolating/rolling back any failing H1 branch), deploys, and pushes BOTH `origin/kaizen` & `origin/main`.
        3) Dirty live repo rejects batch merge cleanly (HTTP 409) without entering a stuck drain state.
        """
        import shutil
        # Build a realistic `factory` git repo inside tmp_root + local bare `origin` remote
        (self.tmp_root / "factory.example.yaml").write_text("factory:\n  name: SoftwareFactory\n", encoding="utf-8")
        (self.tmp_root / ".gitignore").write_text("projects/*\nstate/\nfactory.yaml\nknowledge-base/\n", encoding="utf-8")
        (self.tmp_root / "dashboard" / "control_plane").mkdir(parents=True, exist_ok=True)
        (self.tmp_root / "scripts").mkdir(parents=True, exist_ok=True)
        (self.tmp_root / "dashboard" / "control_plane" / "mod_a.py").write_text("VALUE_A = 1\n", encoding="utf-8")
        (self.tmp_root / "dashboard" / "control_plane" / "mod_b.py").write_text("VALUE_B = 1\n", encoding="utf-8")
        (self.tmp_root / "scripts" / "test_smoke_sync.py").write_text(
            "import unittest\n\nclass SyncSmoke(unittest.TestCase):\n    def test_ok(self):\n        self.assertTrue(True)\n",
            encoding="utf-8",
        )
        run_git(self.tmp_root, ["init", "-b", "main"])
        run_git(self.tmp_root, ["config", "user.name", "Factory Test"])
        run_git(self.tmp_root, ["config", "user.email", "test@softwarefactory.local"])
        run_git(self.tmp_root, ["add", ".gitignore", "factory.example.yaml", "dashboard/", "scripts/"])
        run_git(self.tmp_root, ["commit", "-m", "chore: initial sync baseline"])

        bare_origin = self.tmp_root.parent / f"{self.tmp_root.name}-origin.git"
        if bare_origin.exists():
            shutil.rmtree(bare_origin)
        run_git(self.tmp_root, ["init", "--bare", str(bare_origin)])
        run_git(self.tmp_root, ["remote", "add", "origin", str(bare_origin)])
        run_git(self.tmp_root, ["push", "-u", "origin", "main"])
        origin_main_initial = run_git(bare_origin, ["rev-parse", "main"]).stdout.strip()
        self.addCleanup(lambda: shutil.rmtree(bare_origin, ignore_errors=True))

        self.db.sync_projects_from_manifest(self.tmp_root)
        self.director.upsert_profile("factory", {
            "enabled": True,
            "merge_policy": "auto_merge_main",
            "verify_command": "python3 -m unittest scripts/test_smoke_sync.py",
        })
        self.director.set_director_config(enabled=True)

        # 1) Automatic rest round on `factory`: commits locally -> drains active sibling -> deploys & pushes ONLY `origin/kaizen`!
        deployed_events: list[dict] = []
        self.director._deploy_fn = lambda p: (deployed_events.append(dict(p)) or {"ok": True})

        (self.tmp_root / "dashboard" / "control_plane" / "mod_a.py").write_text("VALUE_A = 2\n", encoding="utf-8")
        run_git(self.tmp_root, ["add", "dashboard/control_plane/mod_a.py"])
        run_git(self.tmp_root, ["commit", "-m", "kaizen(energy): wave commit 1"])
        wave_sha = run_git(self.tmp_root, ["rev-parse", "HEAD"]).stdout.strip()

        # Simulate active sibling worker -> rest round drains and MUST NOT push/deploy yet!
        with self.director._lock:
            self.director._active_cycle_slots["kcyc_sibling_live"] = "kaizen_director:slot:2"
        self.director._queue_factory_auto_deploy(
            merged_sha=wave_sha,
            cycle_id="kcyc_wave_1",
            title="Wave optimization 1",
            sync_target="kaizen",
        )
        wait_res = self.director._maybe_trigger_factory_auto_deploy()
        self.assertIsNotNone(wait_res)
        assert wait_res is not None
        self.assertFalse(wait_res["triggered"])
        self.assertEqual(deployed_events, [])
        self.assertNotIn("kaizen/live", run_git(bare_origin, ["branch"]).stdout)

        # Sibling finishes -> rest round triggers ONCE: pushes `origin/kaizen/live` + deploys, leaves `origin/main` UNTOUCHED!
        with self.director._lock:
            self.director._active_cycle_slots.pop("kcyc_sibling_live", None)
        go_res = self.director._maybe_trigger_factory_auto_deploy()
        self.assertIsNotNone(go_res)
        assert go_res is not None
        self.assertTrue(go_res["triggered"] and go_res["ok"])
        self.assertTrue((go_res.get("git_push") or {}).get("kaizen_pushed"))
        self.assertFalse((go_res.get("git_push") or {}).get("main_pushed"))
        self.assertEqual(len(deployed_events), 1)
        self.assertEqual(deployed_events[0]["sync_target"], "kaizen")
        self.assertEqual(run_git(bare_origin, ["rev-parse", "kaizen/live"]).stdout.strip(), wave_sha)
        self.assertEqual(run_git(bare_origin, ["rev-parse", "main"]).stdout.strip(), origin_main_initial)

        # Verify git_sync telemetry shows `kaizen` synced (0 ahead) and `main` 1 commit ahead!
        gs1 = self.director.get_git_sync_status("factory")
        self.assertEqual(gs1["kaizen_ahead_count"], 0)
        self.assertEqual(gs1["main_ahead_count"], 1)
        self.assertTrue(gs1["needs_main_merge"])

        # 2) Stage 2 valid local branches + 1 broken branch (syntax error) to verify batch merge + H1 isolation!
        def _make_staged_branch(branch_name: str, cyc_id: str, rel_file: str, content: str) -> None:
            run_git(self.tmp_root, ["checkout", "-b", branch_name, "main"])
            (self.tmp_root / rel_file).write_text(content, encoding="utf-8")
            run_git(self.tmp_root, ["add", rel_file])
            run_git(self.tmp_root, ["commit", "-m", f"kaizen: {branch_name}"])
            run_git(self.tmp_root, ["checkout", "main"])
            now_s = "2026-12-12T16:00:00.000000Z"
            with self.db.transaction() as conn:
                conn.execute(
                    """
                    INSERT INTO kaizen_cycles (
                        id, project_slug, axis, playbook_key, merge_policy, status,
                        exported_branch, approval_status, immutable_guard_json, started_at, created_at
                    ) VALUES (?, 'factory', 'energy', 'energy-architecture-hardener', 'auto_branch', 'exported', ?, 'awaiting_merge_approval', ?, ?, ?)
                    """,
                    (cyc_id, branch_name, json.dumps({"touched_paths": [rel_file]}), now_s, now_s),
                )

        _make_staged_branch("kaizen/energy-good1", "kcyc_batch_good1", "dashboard/control_plane/mod_b.py", "VALUE_B = 42\n")
        _make_staged_branch("kaizen/energy-bad2", "kcyc_batch_bad2", "dashboard/control_plane/mod_bad.py", "def broken(:\n    pass\n")
        # Confirm ZERO per-cycle branches were pushed to bare_origin!
        remote_branches_before = run_git(bare_origin, ["branch"]).stdout
        self.assertNotIn("kaizen/energy-good1", remote_branches_before)
        self.assertNotIn("kaizen/energy-bad2", remote_branches_before)

        # 3) Dirty repo guard: uncommitted file blocks HTTP POST /api/kaizen/sync-merge-deploy with 409 (no stuck drain!)
        rt = ControlPlaneRuntime(sf_root=self.tmp_root, storage_guard=self.guard, db=self.db, use_sandbox=False)
        rt.ensure_initialized()
        rt.kaizen._deploy_fn = lambda p: (deployed_events.append(dict(p)) or {"ok": True})
        secret = "phase16_sync_secret"
        token = dash_server._make_session_token(secret)
        auth_headers = {
            "Host": "127.0.0.1:3456",
            "Origin": "http://127.0.0.1:3456",
            "Cookie": f"{dash_server.SESSION_COOKIE_NAME}={token}",
            "X-SF-Requested-With": "SoftwareFactory",
            "Content-Type": "application/json",
        }

        class _SyncHandler(dash_server.DashboardHandler):
            _control_plane_override = rt

        dirty_tmp = self.tmp_root / "dashboard" / "control_plane" / "uncommitted_scratch.py"
        dirty_tmp.write_text("TEMP = 1\n", encoding="utf-8")
        try:
            with mock.patch.object(dash_server, "_load_auth_config", return_value=("pw", secret)):
                c_dirty, _, raw_dirty = _dispatch_handler(
                    _SyncHandler,
                    "POST",
                    "/api/kaizen/sync-merge-deploy",
                    headers=auth_headers,
                    body=json.dumps({"project_slug": "factory", "sync_target": "main"}).encode("utf-8"),
                )
                self.assertEqual(c_dirty, 409)
                b_dirty = json.loads(raw_dirty)
                self.assertFalse(b_dirty["ok"])
                self.assertTrue(b_dirty.get("dirty_paths"))
                self.assertFalse(rt.deploy_coord.is_draining(), "Dirty rejection MUST NOT leave deploy barrier draining!")

            dirty_tmp.unlink()

            # 4) Click 1-button POST /api/kaizen/sync-merge-deploy while an active worker is running -> enters draining!
            with rt.kaizen._lock:
                rt.kaizen._active_cycle_slots["kcyc_in_flight_worker"] = "kaizen_director:slot:1"
            with mock.patch.object(dash_server, "_load_auth_config", return_value=("pw", secret)):
                c_q, _, raw_q = _dispatch_handler(
                    _SyncHandler,
                    "POST",
                    "/api/kaizen/sync-merge-deploy",
                    headers=auth_headers,
                    body=json.dumps({"project_slug": "factory", "sync_target": "main", "approved_by": "dashboard_ui"}).encode("utf-8"),
                )
                self.assertEqual(c_q, 200)
                b_q = json.loads(raw_q)
                self.assertTrue(b_q["ok"] and b_q["queued"])
                self.assertEqual(b_q["status"], "draining")
                self.assertEqual(b_q["sync_target"], "main")
                self.assertTrue(rt.deploy_coord.is_draining())

            # Active worker finishes -> coordinated rest round executes automatically:
            # merges `good1`, isolates & rolls back `bad2`, pushes BOTH `origin/kaizen` & `origin/main`, and deploys!
            with rt.kaizen._lock:
                rt.kaizen._active_cycle_slots.pop("kcyc_in_flight_worker", None)
            rt.deploy_coord.notify_party_idle("kaizen_director")

            self.assertFalse(rt.deploy_coord.is_draining())
            self.assertEqual(len(deployed_events), 2)
            dep2 = deployed_events[1]
            self.assertEqual(dep2["sync_target"], "main")
            self.assertEqual(dep2["batch_merge"]["merged_cycle_ids"], ["kcyc_batch_good1"])
            self.assertEqual(dep2["batch_merge"]["rolled_back_cycle_ids"], ["kcyc_batch_bad2"])
            self.assertTrue(dep2["git_push"]["kaizen_pushed"])
            self.assertTrue(dep2["git_push"]["main_pushed"])

            # Verify live files & bare remote both have `VALUE_B = 42` and NO broken `mod_bad.py`!
            self.assertIn("VALUE_B = 42", (self.tmp_root / "dashboard" / "control_plane" / "mod_b.py").read_text(encoding="utf-8"))
            self.assertFalse((self.tmp_root / "dashboard" / "control_plane" / "mod_bad.py").exists())
            final_head = run_git(self.tmp_root, ["rev-parse", "HEAD"]).stdout.strip()
            self.assertEqual(run_git(bare_origin, ["rev-parse", "main"]).stdout.strip(), final_head)
            self.assertEqual(run_git(bare_origin, ["rev-parse", "kaizen/live"]).stdout.strip(), final_head)
            self.assertEqual(rt.kaizen.get_git_sync_status("factory")["main_ahead_count"], 0)
            self.assertEqual(rt.kaizen.get_git_sync_status("factory")["pending_exported_count"], 0)
        finally:
            if dirty_tmp.exists():
                dirty_tmp.unlink()
            rt.shutdown()

    def test_25_verify_output_tail_repeated_failure_short_circuit_and_server_sys_path(self) -> None:
        """Verify benchmark exposes failure output tails, repeated identical failures short-circuit Round #3, and server.py never lets hostile SF_ROOT hijack sys.path."""
        import os
        import subprocess

        # 1) Real server.py sys.path isolation: hostile SF_ROOT env must NEVER prepend foreign dashboard/ onto sys.path
        probe_env = dict(os.environ)
        probe_env["SF_ROOT"] = "/tmp/foreign_sf_root_shadow_sentinel"
        proc = subprocess.run(
            [
                sys.executable,
                "-c",
                "import json, sys; sys.path.insert(0, 'dashboard'); import server; "
                "print(json.dumps({'sys_path': sys.path[:6], 'repo_root': str(server._SERVER_REPO_ROOT)}))",
            ],
            cwd=str(SF_ROOT),
            env=probe_env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(proc.returncode, 0, f"server.py import probe failed: {proc.stderr}")
        probe_data = json.loads(proc.stdout.strip().splitlines()[-1])
        self.assertNotIn("/tmp/foreign_sf_root_shadow_sentinel/dashboard", probe_data["sys_path"])
        self.assertNotIn("/tmp/foreign_sf_root_shadow_sentinel/scripts", probe_data["sys_path"])
        self.assertEqual(probe_data["repo_root"], str(SF_ROOT.resolve()))

        # 2) run_3d_benchmark populates verify_output_tail & returncode on failing verify_command
        fail_rep = run_3d_benchmark(
            self.sample_dir,
            project_slug=self.sample_slug,
            run_checks=True,
            verify_command=f"{sys.executable} -c \"import sys; sys.stderr.write('BOOM_TRACEBACK_SENTINEL\\n'); sys.exit(1)\"",
        )
        self.assertGreaterEqual(int(fail_rep["metrics"]["test_failed"]), 1)
        self.assertIn("BOOM_TRACEBACK_SENTINEL", fail_rep["details"].get("verify_output_tail", ""))
        self.assertEqual(fail_rep["details"]["checks"]["verify_command"]["returncode"], 1)

        # 3) Repeated identical verification failure short-circuits Round #3 while delivering test_tail to Round #2
        self.director.set_director_config(enabled=True)
        self.director.upsert_profile(self.sample_slug, {"merge_policy": "auto_merge_main"})
        obs = self.director.observe_project(self.sample_slug, run_checks=True, trigger_kind="baseline")
        base_m = obs["snapshot"]
        seeded_opps = self.director._upsert_opportunities(
            self.sample_slug,
            [
                {
                    "axis": "space",
                    "playbook_key": "subtractive-code-surgeon",
                    "category": "dead_exports",
                    "title": "Test repeated verification short-circuit",
                    "description": "Verify identical Round #1 & #2 failure skips Round #3",
                    "target_paths": ["src/app/api/items/route.ts"],
                    "evidence": {"sample": 1},
                    "expected_gain_pct": 12.0,
                    "estimated_tokens": 2000,
                    "roi_score": 6.0,
                    "fingerprint": "test25_short_circuit_opp",
                },
                {
                    "axis": "space",
                    "playbook_key": "subtractive-code-surgeon",
                    "category": "dead_exports",
                    "title": "Test progressive 3-round verification repair",
                    "description": "Verify Round #3 runs when Round #2 makes progress",
                    "target_paths": ["src/app/api/items/route.ts"],
                    "evidence": {"sample": 2},
                    "expected_gain_pct": 12.0,
                    "estimated_tokens": 2000,
                    "roi_score": 5.5,
                    "fingerprint": "test25_progress_opp",
                },
            ],
        )
        opp1, opp2 = seeded_opps[0], seeded_opps[1]

        seen_feedbacks: list[dict] = []

        def _noop_builder(wt_path: Path, opp_in: dict, agents: list, prof: dict) -> dict:
            rnum = int(opp_in.get("revision_round") or 1)
            seen_feedbacks.append({"round": rnum, "feedback": opp_in.get("revision_feedback")})
            target = wt_path / "src" / "app" / "api" / "items" / "route.ts"
            target.write_text(target.read_text(encoding="utf-8") + f"\n// revision attempt {rnum}\n", encoding="utf-8")
            return {"ok": True, "tokens_used": 1000, "summary": f"attempt {rnum}"}

        def _same_fail_bench(wt_path: Path, prof: dict, frontier: dict) -> dict:
            return {
                "ok": True,
                "metrics": {
                    **base_m,
                    "test_failed": 2,
                    "test_passed": 0,
                    "type_errors": 0,
                    "lint_errors": 0,
                },
                "details": {
                    "checks": {
                        "verify_command": {
                            "ok": False,
                            "returncode": 1,
                            "elapsed_ms": 12.0,
                            "summary": "AssertionError: IDENTICAL_FAIL_SENTINEL",
                        }
                    }
                },
            }

        res_sc = self.director.run_cycle(
            self.sample_slug,
            opportunity_id=opp1["id"],
            force_resource=True,
            max_revision_rounds=2,
            executor_fn=_noop_builder,
            benchmark_fn=_same_fail_bench,
            council_fn=lambda **kw: {"approved": True, "passed": True, "score_pct": 100.0, "votes": []},
            post_merge_verify_fn=lambda p, pr: {"ok": True},
        )
        cyc_sc = res_sc.get("cycle") or {}
        self.assertEqual(cyc_sc.get("status"), "discarded")
        self.assertEqual(len(seen_feedbacks), 2, "Expected short-circuit after Round #2 identical failure (skip Round #3)")
        self.assertIn("IDENTICAL_FAIL_SENTINEL", (seen_feedbacks[1]["feedback"] or {}).get("test_tail", ""))
        cv_sc = cyc_sc.get("council_verdict") or {}
        self.assertEqual(cv_sc.get("rounds_completed"), 2)
        vf_entries = [e for e in (cv_sc.get("debate_transcript") or []) if e.get("phase") == "verification_failed"]
        self.assertEqual(len(vf_entries), 2)
        self.assertTrue(vf_entries[1].get("short_circuited_repeated_failure"))

        # 4) When Round #2 makes progress (different failure count/output), Round #3 IS still allowed and succeeds
        prog_rounds = {"n": 0}

        def _progress_bench(wt_path: Path, prof: dict, frontier: dict) -> dict:
            prog_rounds["n"] += 1
            n = prog_rounds["n"]
            if n == 1:
                return {
                    "ok": True,
                    "metrics": {**base_m, "test_failed": 2, "test_passed": 5},
                    "details": {"verify_output_tail": "FAIL_A and FAIL_B"},
                }
            if n == 2:
                return {
                    "ok": True,
                    "metrics": {**base_m, "test_failed": 1, "test_passed": 6},
                    "details": {"verify_output_tail": "Only FAIL_B left"},
                }
            improved = dict(base_m)
            improved["test_failed"] = 0
            improved["test_passed"] = 7
            improved["effective_loc"] = max(1, int(float(base_m.get("effective_loc") or 100) * 0.85))
            improved["duplicate_lines_est"] = 0
            improved["dead_export_candidates"] = 0
            improved["test_ms"] = max(1.0, float(base_m.get("test_ms") or 100.0) * 0.8)
            improved["context_tokens_est"] = max(1, int(float(base_m.get("context_tokens_est") or 1000) * 0.85))
            return {"ok": True, "metrics": improved, "details": {"verify_output_tail": "OK"}}

        res_prog = self.director.run_cycle(
            self.sample_slug,
            opportunity_id=opp2["id"],
            force_resource=True,
            max_revision_rounds=2,
            executor_fn=_noop_builder,
            benchmark_fn=_progress_bench,
            council_fn=lambda **kw: {"approved": True, "passed": True, "score_pct": 100.0, "votes": []},
            post_merge_verify_fn=lambda p, pr: {"ok": True},
        )
        self.assertEqual(prog_rounds["n"], 3, f"Expected Round #3 to run when Round #2 made progress, got: {res_prog}")
        self.assertTrue(res_prog.get("merged") or res_prog.get("exported"), f"Expected progress cycle to succeed: {res_prog}")


if __name__ == "__main__":
    unittest.main()
