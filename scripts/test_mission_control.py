#!/usr/bin/env python3
"""Phase 8 Test Suite — Long-Horizon Autonomous Mission Control, Dynamic AI Org, >80% Consensus & Clean-Room.

Covers:
  - Migration 009 idempotent schema & tables
  - Preflight Recon: iframe URL discovery (Upstart lesson), auth-wall detection & minimal
    Chrome login resource request (TikTok lesson), auto-satisfaction of WD_BLACK media/synthetic assets
  - Dynamic Self-Organizing AI Org Chart: treats adapters (`codex_local`, `agy_local`) purely as
    Model Gateways, enforces cross-gateway diversity between Builders and Independent Verifiers,
    and supports CEO custom role spawning
  - Strict Consensus Quorum (> 80%): 80.0% rejects/revises, > 80.0% auto-approves
  - Strict Clean-Room Enforcer: detects target-origin API/CDN calls, triggers mandatory Clean-Room
    Auditor veto, caps parity, and passes once removed
  - Full End-to-End Autonomous Loop lifecycle (Preflight -> Fulfill -> Discovery -> Org Bootstrap
    -> Spec Consensus -> Build/Verify/Consensus Iterations -> 99% Completion) + Stall Escalation
  - HTTP REST API routes (`/api/missions*`) + Auth/CSRF enforcement + `/api/control-plane/status`
  - Managed WD_BLACK Toolchain readiness (`rea`, `perfectclone`, `dittu`)
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SF_ROOT = Path(__file__).resolve().parent.parent
for _p in (str(SF_ROOT / "dashboard"), str(SF_ROOT / "scripts")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import server as dash_server  # noqa: E402
from test_control_plane_cp1 import _inside_benchmark_sandbox, _make_test_guard  # noqa: E402
from test_control_plane_phase4 import _dispatch_handler  # noqa: E402
from control_plane.contracts import utc_now_iso  # noqa: E402
from control_plane.db import ControlPlaneDB  # noqa: E402
from control_plane.mission_engine import MissionEngine, evaluate_consensus_votes  # noqa: E402
from control_plane.mission_playbooks import (  # noqa: E402
    design_dynamic_org_chart,
    inspect_toolchain_status,
    run_website_preflight,
    scan_clean_room_compliance,
)
from control_plane.resource_governor import ResourceGovernor  # noqa: E402
from control_plane.routines import TelegramExceptionNotifier  # noqa: E402
from control_plane.runtime import ControlPlaneRuntime  # noqa: E402
from control_plane.storage_guard import wd_temp_root


def _seed_verified_gateways(db: ControlPlaneDB, gateway_ids: list[str]) -> None:
    for aid in gateway_ids:
        db.upsert_adapter_capability(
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


class TestIterationDecisions(unittest.TestCase):
    def test_focus_prioritizes_role_then_parity_status_and_key(self) -> None:
        from control_plane.mission_engine import _iteration_focus

        obligations = [
            {"obligation_key": key, "category": category, "status": status, "parity_score_pct": parity}
            for key, category, status, parity in (
                ("api", "api_contract", "gap", 0), ("z", "route", "gap", 10),
                ("b", "user_flow", "pending", 10), ("a", "route", "discovered", 10),
                ("ui", "ux_visual", "pending", 2),
            )
        ]
        gaps = ["small", "P1 issue", " P1   issue ", "P0", "broken", "last"]
        for role, expected in (("frontend_builder", ["ui", "a", "z"]), ("team_lead", ["api", "ui", "a"])):
            focus, ranked = _iteration_focus(obligations, gaps, role)
            self.assertEqual([item["obligation_key"] for item in focus], expected)
            self.assertEqual(ranked, ["P0", "broken", "P1 issue", "small"])

    def test_gate_labels_and_deferred_build(self) -> None:
        from control_plane.mission_engine import _apply_acceptance_gates

        gaps = ["existing", "[G2 Check] same"]
        build = "[G3 Build] status=not_run"
        reasons = ["[G1 Check] existing", "[G8 Check] same", build, "[G4 Check] new", "[G4 Check] new"]
        early, defects = _apply_acceptance_gates(gaps, [], reasons, at_target=False, build_status="not_run")
        self.assertEqual(early, [reasons[3], reasons[0], gaps[1]])
        self.assertEqual(defects, [])
        final, defects = _apply_acceptance_gates(gaps, [], reasons, at_target=True, build_status="not_run")
        self.assertEqual(final, [build, *early])
        self.assertEqual(defects, reasons[:-1])
        self.assertEqual(gaps, ["existing", "[G2 Check] same"])


class TestPhase8MissionControl(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(
            prefix="sf_mission_test_",
            dir=wd_temp_root(),
        )
        self.tmp_root = Path(self._tmp.name)
        (self.tmp_root / "projects" / "products").mkdir(parents=True, exist_ok=True)
        (self.tmp_root / "shared" / "templates" / "web-app").mkdir(parents=True, exist_ok=True)
        self.guard = _make_test_guard(self.tmp_root / "state")
        self.db = ControlPlaneDB(self.guard)
        self.db.initialize()
        _seed_verified_gateways(self.db, ["codex_local", "agy_local"])
        self.gov = ResourceGovernor(self.db, self.guard)

    def tearDown(self) -> None:
        try:
            self.db.close_all_connections()
        finally:
            self._tmp.cleanup()

    def test_01_preflight_iframe_resolution_and_tiktok_login_request(self) -> None:
        # 1) Wrapper page with embedded iframe (Upstart lesson)
        def probe_iframe(url: str) -> dict:
            return {
                "ok": True,
                "status_code": 200,
                "final_url": url,
                "html": '<html><head><title>Theme Preview</title></head><body><iframe src="https://upstart-astro.pages.dev/"></iframe></body></html>',
                "error": "",
            }

        pf_up = run_website_preflight(
            target_url="https://getastrothemes.com/demo/upstart/",
            sf_root=SF_ROOT,
            http_probe=probe_iframe,
        )
        self.assertEqual(pf_up["iframe_url"], "https://upstart-astro.pages.dev/")
        self.assertEqual(pf_up["resolved_url"], "https://upstart-astro.pages.dev/")
        self.assertEqual(pf_up["blocking_requests_count"], 0)

        # 2) Auth-gated video platform (TikTok) -> recommends unified shared profile & requests login, auto-satisfies media/data
        def probe_tiktok(url: str) -> dict:
            return {
                "ok": True,
                "status_code": 200,
                "final_url": url,
                "html": "<html><head><title>TikTok</title></head><body><video></video></body></html>",
                "error": "",
            }

        pf_tt = run_website_preflight(
            target_url="https://www.tiktok.com/",
            sf_root=SF_ROOT,
            http_probe=probe_tiktok,
        )
        self.assertEqual(pf_tt["archetype"], "social_video_feed")
        self.assertTrue(pf_tt["login_required"])
        self.assertEqual(pf_tt["recommended_chrome_profile"], "shared")
        self.assertEqual(pf_tt["blocking_requests_count"], 1)
        blocking = [r for r in pf_tt["resource_requests"] if r["severity"] == "blocking"]
        self.assertEqual(blocking[0]["kind"], "chrome_login")
        self.assertEqual(blocking[0]["chrome_profile"], "shared")
        auto_sat = [r for r in pf_tt["resource_requests"] if r["status"] == "auto_satisfied"]
        self.assertGreaterEqual(len(auto_sat), 1)

    def test_02_dynamic_org_chart_cross_gateway_and_consensus_boundary(self) -> None:
        roles = design_dynamic_org_chart(
            archetype="social_video_feed",
            target_url="https://www.tiktok.com/",
            available_gateways=[
                {"adapter_id": "codex_local", "production_enabled": 1},
                {"adapter_id": "agy_local", "production_enabled": 1},
            ],
            ceo_custom_roles=[
                {
                    "role_key": "realtime_dm_specialist",
                    "display_name": "Realtime DM Engineer",
                    "department": "engineering",
                    "system_charter": "Build self-hosted WebSocket DM.",
                }
            ],
        )
        by_key = {r["role_key"]: r for r in roles}
        self.assertIn("ceo", by_key)
        self.assertIn("team_lead", by_key)
        self.assertIn("rea_analyst", by_key)
        self.assertIn("video_feed_specialist", by_key)
        self.assertIn("realtime_dm_specialist", by_key)
        self.assertIn("qa_e2e_engineer", by_key)
        self.assertIn("ux_parity_critic", by_key)
        self.assertIn("cleanroom_security_auditor", by_key)
        # Cross-gateway independence: builders vs independent verifiers use distinct model gateways
        self.assertNotEqual(
            by_key["backend_architect"]["model_gateway"],
            by_key["ux_parity_critic"]["model_gateway"],
        )

        # Consensus >80% strict boundary: 80.0% MUST NOT pass; 80.1%+ MUST pass
        t_exact_80 = evaluate_consensus_votes(
            [
                {"vote": "approve", "weight": 4.0},
                {"vote": "revise", "weight": 1.0},
            ],
            threshold_pct=80.0,
        )
        self.assertEqual(t_exact_80["score_pct"], 80.0)
        self.assertFalse(t_exact_80["passed"])

        t_above_80 = evaluate_consensus_votes(
            [
                {"vote": "approve", "weight": 4.1},
                {"vote": "revise", "weight": 0.9},
            ],
            threshold_pct=80.0,
        )
        self.assertGreater(t_above_80["score_pct"], 80.0)
        self.assertTrue(t_above_80["passed"])

    def test_03_clean_room_scanner_catches_origin_api_and_clears_when_fixed(self) -> None:
        app_dir = self.tmp_root / "cleanroom_sample"
        (app_dir / "src").mkdir(parents=True)
        bad_file = app_dir / "src" / "feed.ts"
        bad_file.write_text(
            'export async function loadFeed() { return fetch("https://www.tiktok.com/api/recommend/item_list/"); }\n',
            encoding="utf-8",
        )
        res_bad = scan_clean_room_compliance(app_dir, "https://www.tiktok.com/")
        self.assertFalse(res_bad["passed"])
        self.assertEqual(len(res_bad["violations"]), 1)
        self.assertIn("feed.ts", res_bad["violations"][0]["file"])

        # Fix to self-hosted local API
        bad_file.write_text(
            'export async function loadFeed() { return fetch("/api/v1/feed?cursor=0"); }\n',
            encoding="utf-8",
        )
        res_good = scan_clean_room_compliance(app_dir, "https://www.tiktok.com/")
        self.assertTrue(res_good["passed"])
        self.assertEqual(res_good["violations"], [])

    def test_04_end_to_end_long_horizon_loop_with_cleanroom_veto_and_99_completion(self) -> None:
        sent_alerts: list[dict] = []

        def fake_post(url: str, payload: dict) -> dict:
            sent_alerts.append(payload)
            return {"ok": True}

        notifier = TelegramExceptionNotifier(
            bot_token="123:test_token",
            chat_id="999",
            http_post=fake_post,
            cooldown_seconds=0.0,
        )

        def fake_tiktok_probe(url: str) -> dict:
            return {
                "ok": True,
                "status_code": 200,
                "final_url": url,
                "html": "<html><head><title>TikTok</title></head><body><video></video></body></html>",
                "error": "",
            }

        def fake_gateway(
            *,
            adapter_id: str,
            model: str,
            prompt: str,
            cwd: str,
            readonly: bool,
            timeout_seconds: int,
            role_key: str,
            mission: dict,
            iteration_number: int,
        ) -> dict:
            ws = Path(cwd)
            if role_key == "ceo" and "thiết kế" in prompt.lower() or (role_key == "ceo" and "custom_roles" in prompt):
                return {
                    "ok": True,
                    "reply": '```json\n{"ceo_brief": "Build 99% multi-user short-video platform.", "custom_roles": [{"role_key": "feed_cache_eng", "display_name": "Feed Cache Engineer", "department": "engineering", "system_charter": "Fast cursor pagination"}]}\n```',
                    "usage": {"total_tokens": 500},
                }
            # Council evidence also contains the spec and parity fields. Only return them for authoring turns.
            if role_key == "team_lead" and "architecture_summary" in prompt and "biểu quyết" not in prompt:
                return {
                    "ok": True,
                    "reply": '```json\n{"architecture_summary": "Next.js 16 + SQLite multi-user auth + self-hosted video feed API", "stack": ["nextjs", "sqlite"]}\n```',
                    "usage": {"total_tokens": 600},
                }
            # Build turns
            if not readonly and role_key in ("backend_architect", "frontend_builder", "team_lead"):
                (ws / "src").mkdir(exist_ok=True)
                if iteration_number == 1:
                    # Deliberately introduce an origin API call in Iteration 1 -> Clean-Room must catch & reject!
                    (ws / "src" / "api.ts").write_text(
                        'export const ENDPOINT = "https://api.tiktok.com/feed";\n',
                        encoding="utf-8",
                    )
                    return {
                        "ok": True,
                        "reply": '```json\n{"work_summary": "Initial scaffold", "implemented_obligations": ["route:/foryou"]}\n```',
                        "usage": {"total_tokens": 800},
                    }
                else:
                    # Clean-room self-hosted backend!
                    (ws / "src" / "api.ts").write_text(
                        'export const ENDPOINT = "/api/internal/feed";\n',
                        encoding="utf-8",
                    )
                    return {
                        "ok": True,
                        "reply": '```json\n{"work_summary": "Full clean-room multi-user backend + 99% UX parity", "implemented_obligations": ["multiuser:auth_and_rbac", "route:/foryou"]}\n```',
                        "usage": {"total_tokens": 900},
                    }
            # Independent verifier turn
            if role_key == "ux_parity_critic" and "functional_parity_pct" in prompt and "biểu quyết" not in prompt:
                if iteration_number == 1:
                    return {
                        "ok": True,
                        "reply": '```json\n{"functional_parity_pct": 85.0, "ux_parity_pct": 82.0, "rea_coverage_pct": 60.0, "visual_diff_desktop": 84.0, "visual_diff_mobile": 80.0, "e2e_passed": 5, "e2e_total": 8, "verified_obligations": [], "gaps": ["Missing DM flow"]}\n```',
                        "usage": {"total_tokens": 400},
                    }
                return {
                    "ok": True,
                    "reply": '```json\n{"functional_parity_pct": 99.4, "ux_parity_pct": 99.1, "rea_coverage_pct": 99.0, "visual_diff_desktop": 99.3, "visual_diff_mobile": 99.0, "e2e_passed": 24, "e2e_total": 24, "verified_obligations": ["multiuser:auth_and_rbac", "route:/foryou", "ux:desktop_1440_pixel_parity", "ux:mobile_390_pixel_parity"], "gaps": []}\n```',
                    "usage": {"total_tokens": 450},
                }
            # Consensus Council votes
            if "biểu quyết" in prompt:
                if iteration_number == 1 and role_key in ("qa_e2e_engineer", "ux_parity_critic"):
                    return {
                        "ok": True,
                        "reply": '```json\n{"vote": "revise", "confidence_pct": 95, "rationale": "Clean-room violation & missing DM", "findings": ["Fix origin API leak"]}\n```',
                        "usage": {"total_tokens": 200},
                    }
                return {
                    "ok": True,
                    "reply": '```json\n{"vote": "approve", "confidence_pct": 96, "rationale": "Meets clean-room multi-user & parity bar", "findings": []}\n```',
                    "usage": {"total_tokens": 200},
                }
            return {"ok": True, "reply": "{}", "usage": {"total_tokens": 100}}

        engine = MissionEngine(
            self.db,
            self.guard,
            self.gov,
            sf_root=self.tmp_root,
            notifier=notifier,
            gateway_executor=fake_gateway,
            http_probe=fake_tiktok_probe,
            run_external_tools=False,
        )

        # 1. Create mission -> Preflight blocks for Chrome login & sends Telegram alert
        created = engine.create_mission(
            target_url="https://www.tiktok.com/",
            title="TikTok 99% Full-Stack Clone",
            auto_start=False,
        )
        mid = created["mission"]["id"]
        self.assertEqual(created["mission"]["status"], "awaiting_resources")
        self.assertEqual(len(sent_alerts), 1)
        blocking_req = next(
            r for r in created["resource_requests"]
            if r["severity"] == "blocking" and r["status"] == "pending"
        )

        # 2. User fulfills Chrome login -> mission auto-advances to discovery_rea
        after_fulfill = engine.fulfill_resource_request(
            mid, blocking_req["id"], action="fulfilled", note="Logged in on feedcontrolbot", auto_resume=False
        )
        self.assertEqual(after_fulfill["mission"]["status"], "running")
        self.assertEqual(after_fulfill["mission"]["current_phase"], "discovery_rea")

        # 3. Step Discovery REA -> seeds obligations
        r_disc = engine.execute_cycle(mid, force_resource=True)
        self.assertEqual(r_disc["phase"], "discovery_rea")
        self.assertGreaterEqual(r_disc["obligations_total"], 10)

        # 4. Step Org Bootstrap -> CEO dynamically spawns org + custom `feed_cache_eng`
        r_org = engine.execute_cycle(mid, force_resource=True)
        self.assertEqual(r_org["phase"], "org_bootstrap")
        agent_roles = {a["role_key"] for a in r_org["detail"]["agents"]}
        self.assertIn("ceo", agent_roles)
        self.assertIn("feed_cache_eng", agent_roles)
        self.assertIn("cleanroom_security_auditor", agent_roles)

        # 5. Step Architecture Spec -> >80% consensus approves -> enters build_loop
        r_spec = engine.execute_cycle(mid, force_resource=True)
        self.assertTrue(r_spec["consensus"]["passed"])
        self.assertEqual(r_spec["detail"]["mission"]["current_phase"], "build_loop")

        arch = Path(r_spec["detail"]["mission"]["workspace_path"]) / "project-os" / "architecture.md"
        self.assertNotRegex(arch.read_text(encoding="utf-8"), r"TradingView|Binance|/api/brokers|Pine Script")

        # 6. Iteration 1 -> Clean-room violation detected -> auditor vetoes & parity capped <= 75%
        r_it1 = engine.execute_cycle(mid, force_resource=True)
        self.assertFalse(r_it1["clean_room_passed"])
        self.assertLessEqual(r_it1["overall_parity_pct"], 75.0)
        self.assertFalse(r_it1["consensus"]["passed"])
        self.assertEqual(r_it1["detail"]["mission"]["status"], "running")
        self.assertFalse(r_it1["detail"]["mission"]["clean_room_verified"])

        # 7. Iteration 2 -> Clean-room fixed + 99.26% parity + >80% consensus -> COMPLETED!
        r_it2 = engine.execute_cycle(mid, force_resource=True)
        self.assertTrue(r_it2["clean_room_passed"])
        self.assertGreaterEqual(r_it2["overall_parity_pct"], 99.0)
        self.assertTrue(r_it2["consensus"]["passed"])
        self.assertEqual(r_it2["detail"]["mission"]["status"], "completed")
        self.assertEqual(r_it2["detail"]["mission"]["current_phase"], "release_ready")
        self.assertGreater(r_it2["detail"]["mission"]["total_tokens"], 0)

    def test_05_http_mission_routes_csrf_and_toolchain_readiness(self) -> None:
        cp = ControlPlaneRuntime(sf_root=self.tmp_root, storage_guard=self.guard, db=self.db, use_sandbox=False)
        cp.ensure_initialized()
        # Use offline deterministic probe for HTTP route test
        cp.missions._http_probe = lambda url: {
            "ok": True,
            "status_code": 200,
            "final_url": url,
            "html": "<html><head><title>Demo App</title></head><body><h1>Public App</h1></body></html>",
            "error": "",
        }
        cp.missions._run_external_tools = False

        secret = "phase8_mission_secret"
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
            _control_plane_override = cp

        try:
            with mock.patch.object(dash_server, "_load_auth_config", return_value=("pw", secret)):
                # 0. Unauthenticated GET /api/missions -> 401
                st_unauth, _, _ = _dispatch_handler(_TestHandler, "GET", "/api/missions")
                self.assertEqual(st_unauth, 401)

                # 1. GET /api/missions/playbooks
                st, _, raw = _dispatch_handler(_TestHandler, "GET", "/api/missions/playbooks", headers=auth_headers)
                self.assertEqual(st, 200)
                pb_data = json.loads(raw)
                self.assertTrue(pb_data["ok"])
                self.assertEqual(pb_data["playbooks"][0]["key"], "website-reverse-engineer")
                self.assertEqual(pb_data["playbooks"][0]["default_max_iterations"], 100)

                # 2. POST /api/missions without CSRF header -> 403 blocked
                st_no_csrf, _, _ = _dispatch_handler(
                    _TestHandler,
                    "POST",
                    "/api/missions",
                    headers=no_csrf_headers,
                    body=json.dumps({"target_url": "https://example.com", "auto_start": False}).encode(),
                )
                self.assertEqual(st_no_csrf, 403)

                # 3. POST /api/missions with Auth + CSRF -> 201 Created
                st_create, _, raw_create = _dispatch_handler(
                    _TestHandler,
                    "POST",
                    "/api/missions",
                    headers=auth_headers,
                    body=json.dumps({
                        "target_url": "https://example.com",
                        "title": "Example Clone",
                        "auto_start": False,
                    }).encode(),
                )
                self.assertEqual(st_create, 201)
                created = json.loads(raw_create)
                self.assertTrue(created["ok"])
                mid = created["mission"]["id"]
                self.assertEqual(created["mission"]["status"], "running")

                # 4. POST directive + spawn agent + pause
                st_dir, _, raw_dir = _dispatch_handler(
                    _TestHandler,
                    "POST",
                    f"/api/missions/{mid}/directive",
                    headers=auth_headers,
                    body=json.dumps({"directive": "Focus mobile 390px nav first"}).encode(),
                )
                self.assertEqual(st_dir, 200)
                self.assertTrue(json.loads(raw_dir)["ok"])

                st_ag, _, raw_ag = _dispatch_handler(
                    _TestHandler,
                    "POST",
                    f"/api/missions/{mid}/agents",
                    headers=auth_headers,
                    body=json.dumps({
                        "role_key": "accessibility_auditor",
                        "display_name": "A11y Auditor",
                        "department": "verification",
                    }).encode(),
                )
                self.assertEqual(st_ag, 200)
                self.assertTrue(any(a["role_key"] == "accessibility_auditor" for a in json.loads(raw_ag)["agents"]))

                st_pause, _, raw_pause = _dispatch_handler(
                    _TestHandler,
                    "POST",
                    f"/api/missions/{mid}/pause",
                    headers=auth_headers,
                    body=b"{}",
                )
                self.assertEqual(st_pause, 200)
                self.assertEqual(json.loads(raw_pause)["mission"]["status"], "paused")
                self.assertEqual(created["mission"]["max_iterations"], 100)
                for count, limit, expected in [(53, 100, 100), (100, 100, 200), (200, 200, 300), (1000, 1000, 1100)]:
                    cp.missions._update_mission(mid, status="paused", current_phase="build_loop",
                                                iteration_count=count, max_iterations=limit)
                    status, _, payload = _dispatch_handler(
                        _TestHandler, "POST", f"/api/missions/{mid}/resume", headers=auth_headers,
                        body=json.dumps({"auto_step": False}).encode(),
                    )
                    self.assertEqual(status, 200)
                    self.assertEqual(json.loads(payload)["mission"]["max_iterations"], expected)

                # 5. /api/control-plane/status remains backward-compatible and includes missions summary
                st_cp, _, raw_cp = _dispatch_handler(_TestHandler, "GET", "/api/control-plane/status", headers=auth_headers)
                self.assertEqual(st_cp, 200)
                cp_data = json.loads(raw_cp)
                self.assertTrue(cp_data["ok"])
                self.assertIn("missions", cp_data)
                self.assertGreaterEqual(cp_data["missions"]["total_missions"], 1)
        finally:
            cp.shutdown()

        # 6. Verify real WD_BLACK toolchain installation
        tc = inspect_toolchain_status(SF_ROOT)
        self.assertTrue(tc["tools"]["rea"]["installed"], "rea-run.sh must be installed on WD_BLACK")
        self.assertTrue(tc["tools"]["perfectclone"]["installed"], "perfectclone-run.sh must be installed on WD_BLACK")
        self.assertTrue(tc["tools"]["dittu"]["installed"], "dittu-run.sh must be installed on WD_BLACK")

    def test_06_create_mission_blank_title_orphan_cleanup_and_http_500_guard(self) -> None:
        cp = ControlPlaneRuntime(sf_root=self.tmp_root, storage_guard=self.guard, db=self.db, use_sandbox=False)
        cp.ensure_initialized()
        cp.missions._http_probe = lambda url: {
            "ok": True,
            "status_code": 200,
            "final_url": url,
            "html": "<html><head><title>Bot Trade Forex</title></head><body><h1>BotTradeForex</h1></body></html>",
            "error": "",
        }
        cp.missions._run_external_tools = False

        secret = "phase8_mission_secret_blank_title"
        token = dash_server._make_session_token(secret)
        auth_headers = {
            "Host": "127.0.0.1:3456",
            "Origin": "http://127.0.0.1:3456",
            "Cookie": f"{dash_server.SESSION_COOKIE_NAME}={token}",
            "X-SF-Requested-With": "SoftwareFactory",
            "Content-Type": "application/json",
        }

        class _TestHandler(dash_server.DashboardHandler):
            _control_plane_override = cp

        try:
            with mock.patch.object(dash_server, "_load_auth_config", return_value=("pw", secret)):
                # 1. Creating a mission with empty/omitted title auto-derives title from hostname
                st_blank, _, raw_blank = _dispatch_handler(
                    _TestHandler,
                    "POST",
                    "/api/missions",
                    headers=auth_headers,
                    body=json.dumps({
                        "target_url": "https://bottradeforex.com/",
                        "title": "",
                        "auto_start": False,
                    }).encode(),
                )
                self.assertEqual(st_blank, 201)
                created = json.loads(raw_blank)
                self.assertTrue(created["ok"])
                self.assertEqual(created["mission"]["title"], "Reverse Engineer bottradeforex.com")
                self.assertEqual(created["mission"]["project_slug"], "bottradeforex-clone")

                # 2. Unexpected internal error returns JSON HTTP 500 instead of dropping socket (502 behind proxy)
                with mock.patch.object(cp.missions, "create_mission", side_effect=RuntimeError("boom")):
                    st_err, _, raw_err = _dispatch_handler(
                        _TestHandler,
                        "POST",
                        "/api/missions",
                        headers=auth_headers,
                        body=json.dumps({
                            "target_url": "https://example.org/",
                            "title": "",
                            "auto_start": False,
                        }).encode(),
                    )
                self.assertEqual(st_err, 500)
                err_data = json.loads(raw_err)
                self.assertFalse(err_data["ok"])
                self.assertRegex(err_data["error_id"], r"^err_[0-9a-f]{8}$")
                self.assertIn(err_data["error_id"], err_data["error"])
                self.assertNotIn("RuntimeError", str(err_data))
                self.assertNotIn("boom", str(err_data))

            # 3. DB failure during create_mission does not leak an orphaned workspace directory
            products_dir = self.tmp_root / "projects" / "products"
            before_dirs = set(p.name for p in products_dir.iterdir())
            with mock.patch.object(self.db, "transaction", side_effect=RuntimeError("db write failed")):
                with self.assertRaises(RuntimeError):
                    cp.missions.create_mission(
                        target_url="https://orphan-check.example/",
                        title="",
                        auto_start=False,
                    )
            after_dirs = set(p.name for p in products_dir.iterdir())
            self.assertEqual(before_dirs, after_dirs)
        finally:
            cp.shutdown()

    def test_07_quota_exhaustion_model_and_gateway_failover_and_backoff(self) -> None:
        from adapters.parsing import parse_cli_output  # noqa: E402

        # 0. Parsing stderr quota errors even when stdout is empty
        parsed_err = parse_cli_output(
            "agy_local",
            "",
            "jetski: HTTP 429 RESOURCE_EXHAUSTED: quota exceeded for model gemini-4-neon-high",
        )
        self.assertIn("429", parsed_err.get("error") or "")

        sent_alerts: list[dict] = []

        class _FakeNotifier:
            def notify_exception(self, **kwargs):
                sent_alerts.append(kwargs)
                return {"ok": True}

        calls: list[tuple[str, str]] = []
        mode = {"scenario": "intra_cli"}

        def fake_gateway(
            *,
            adapter_id: str,
            model: str = "",
            prompt: str,
            cwd: str,
            readonly: bool,
            timeout_seconds: int,
            role_key: str,
            mission: dict,
            iteration_number: int,
        ) -> dict:
            calls.append((adapter_id, model))
            sc = mode["scenario"]
            if sc == "intra_cli":
                if adapter_id == "agy_local" and model == "gemini-4-neon-high":
                    return {"ok": False, "reply": "", "error": "HTTP 429 RESOURCE_EXHAUSTED quota exceeded"}
                return {
                    "ok": True,
                    "reply": '```json\n{"work_summary": "Fallback to carbon-high succeeded", "implemented_obligations": []}\n```',
                    "usage": {"total_tokens": 120},
                }
            if sc == "cross_gateway":
                if adapter_id == "agy_local":
                    return {"ok": False, "reply": "", "error": "rate limit exceeded: insufficient_quota"}
                return {
                    "ok": True,
                    "reply": '```json\n{"work_summary": "Cross-gateway codex_local succeeded", "implemented_obligations": []}\n```',
                    "usage": {"total_tokens": 150},
                }
            if sc == "timeout_breaker":
                if adapter_id == "codex_local":
                    return {"ok": False, "reply": "", "error": "CLI timed out after 240s without output"}
                return {
                    "ok": True,
                    "reply": '```json\n{"work_summary": "Recovered on agy_local after codex timeout breaker"}\n```',
                    "usage": {"total_tokens": 90},
                }
            # all_exhausted
            return {"ok": False, "reply": "", "error": "HTTP 429 quota exceeded on all models"}

        engine = MissionEngine(
            self.db,
            self.guard,
            self.gov,
            sf_root=self.tmp_root,
            notifier=_FakeNotifier(),
            gateway_executor=fake_gateway,
            http_probe=lambda url: {
                "ok": True,
                "status_code": 200,
                "final_url": url,
                "html": "<html><head><title>Quota Test</title></head><body><h1>Test</h1></body></html>",
                "error": "",
            },
            run_external_tools=False,
        )
        engine._adapter_models_override = {
            "agy_local": [
                "gemini-4-neon-high",
                "gemini-4-carbon-high",
                "gemini-4-hydrogen-high",
                "gemini-4-neon-medium",
            ],
            "codex_local": ["gpt-6-astra", "cx/gpt-6.1-sol", "cx/gpt-6-sol"],
        }

        created = engine.create_mission(
            target_url="https://quota-test.example/",
            title="Quota Failover Test",
            auto_start=False,
        )
        mid = created["mission"]["id"]
        engine.execute_cycle(mid, force_resource=True)  # discovery_rea
        engine.execute_cycle(mid, force_resource=True)  # org_bootstrap
        detail = engine.get_mission_detail(mid)
        assert detail is not None
        mission = detail["mission"]
        builder = next(a for a in detail["agents"] if a["role_key"] == "backend_architect")
        builder_agy = dict(builder)
        builder_agy["model_gateway"] = "agy_local"
        builder_agy["model_name"] = ""

        # 0b. Multi-model role diversity: distinct roles on same gateway spread across neon, carbon, and hydrogen!
        engine._model_cooldown_until.clear()
        engine._gw_cooldown_until.clear()
        engine._gw_fail_streak.clear()
        ch_ceo, _ = engine._build_gateway_fallback_chain("agy_local", "", role_key="ceo", department="executive")
        ch_fe, _ = engine._build_gateway_fallback_chain("agy_local", "", role_key="frontend_builder", department="engineering")
        ch_qa, _ = engine._build_gateway_fallback_chain("agy_local", "", role_key="qa_e2e_engineer", department="verification")
        self.assertEqual(ch_ceo[0], ("agy_local", "gemini-4-neon-high"))
        self.assertEqual(ch_fe[0], ("agy_local", "gemini-4-hydrogen-high"))
        self.assertEqual(ch_qa[0], ("agy_local", "gemini-4-carbon-high"))
        # Critic avoiding Builder's exact model rotates cleanly to a sibling model family
        ch_cr, _ = engine._build_gateway_fallback_chain(
            "agy_local", "", role_key="ux_parity_critic", department="verification", avoid_model="gemini-4-carbon-high"
        )
        self.assertNotEqual(ch_cr[0][1], "gemini-4-carbon-high")

        # 1. Intra-CLI failover: agy neon-high 429 -> immediately falls back to agy carbon-high
        calls.clear()
        mode["scenario"] = "intra_cli"
        res1 = engine._invoke_agent_role(
            mission=mission,
            agent=builder_agy,
            prompt="Build feature 1",
            stage="Build 1",
            readonly=False,
            iteration_number=1,
        )
        self.assertTrue(res1["ok"])
        self.assertEqual(res1["gateway"], "agy_local")
        self.assertEqual(res1["model"], "gemini-4-carbon-high")
        self.assertEqual(calls, [("agy_local", "gemini-4-neon-high"), ("agy_local", "gemini-4-carbon-high")])
        qstat = engine.summary_stats()["gateway_quota_status"]
        self.assertFalse(qstat["healthy"])
        self.assertTrue(any(c["model"] == "gemini-4-neon-high" for c in qstat["cooled_models"]))

        # 2. Cross-gateway failover: remaining agy families (carbon, hydrogen) also hit 429 -> crosses to codex_local/gpt-6-astra
        calls.clear()
        mode["scenario"] = "cross_gateway"
        res2 = engine._invoke_agent_role(
            mission=mission,
            agent=builder_agy,
            prompt="Build feature 2",
            stage="Build 2",
            readonly=False,
            iteration_number=2,
        )
        self.assertTrue(res2["ok"])
        self.assertEqual(res2["gateway"], "codex_local")
        self.assertEqual(res2["model"], "gpt-6-astra")
        self.assertIn(("codex_local", "gpt-6-astra"), calls)
        # Verify neon-high was skipped because it's still in 30m cooldown!
        self.assertNotIn(("agy_local", "gemini-4-neon-high"), calls)

        # 3. Gateway-wide timeout circuit breaker: 2 timeouts on codex_local cool the entire gateway and skip 3rd codex model
        engine._model_cooldown_until.clear()
        engine._gw_cooldown_until.clear()
        engine._gw_fail_streak.clear()
        calls.clear()
        mode["scenario"] = "timeout_breaker"
        builder_codex = dict(builder)
        builder_codex["model_gateway"] = "codex_local"
        builder_codex["model_name"] = ""
        res3 = engine._invoke_agent_role(
            mission=mission,
            agent=builder_codex,
            prompt="Verify feature 3",
            stage="Verify 3",
            readonly=True,
            iteration_number=3,
        )
        self.assertTrue(res3["ok"])
        self.assertEqual(res3["gateway"], "agy_local")
        # Only 2 codex models tried before tripping gateway breaker (3rd codex model cx/gpt-6-sol skipped!)
        self.assertNotIn(("codex_local", "cx/gpt-6-sol"), calls)
        self.assertTrue(any(g["adapter_id"] == "codex_local" for g in engine.gateway_quota_status()["cooled_gateways"]))

        # 4. All models across all gateways exhausted -> graceful quota_backoff without incrementing no_progress_streak
        engine._model_cooldown_until.clear()
        engine._gw_cooldown_until.clear()
        engine._gw_fail_streak.clear()
        engine._update_mission(mid, status="running", current_phase="build_loop", no_progress_streak=0)
        mode["scenario"] = "all_exhausted"
        sent_alerts.clear()
        # Run with only 2 models total so a single turn exhausts every model across both gateways
        engine._adapter_models_override = {
            "agy_local": ["gemini-4-neon-high"],
            "codex_local": ["gpt-6-astra"],
        }
        res_iter = engine.execute_cycle(mid, force_resource=True)
        self.assertTrue(res_iter.get("ok"))
        self.assertTrue(res_iter.get("deferred"))
        self.assertEqual(res_iter.get("reason"), "quota_exhausted_all")
        after_detail = engine.get_mission_detail(mid)
        assert after_detail is not None
        self.assertEqual(after_detail["mission"]["status"], "running")
        self.assertEqual(after_detail["mission"]["no_progress_streak"], 0)
        self.assertGreater(after_detail["mission"]["next_eligible_at"], utc_now_iso())
        self.assertGreaterEqual(len(sent_alerts), 1)
        self.assertTrue(any(e["event_type"] == "quota_backoff" for e in after_detail["events"]))

    def test_08_interactive_surface_mining_feedback_reopen_and_preview_deploy(self) -> None:
        from control_plane.mission_playbooks import (  # noqa: E402
            audit_parity_reality,
            build_initial_obligations,
            extract_interactive_surface_from_scripts,
        )

        # 1. Interactive surface miner finds modals, popovers/menus, shortcuts, capabilities & 3rd-party hosts
        scripts_dir = self.tmp_root / "sample_scripts"
        scripts_dir.mkdir(parents=True, exist_ok=True)
        (scripts_dir / "app.js").write_text(
            'function tabAddMenu(a){ openMenu(0,0,[{html:"Chart mới… Ctrl+Alt+T"}]); }\n'
            'function openSymbolSearch(){ dialog("Chart mới – chọn symbols", ""); }\n'
            'function openAlertDialog(){ dialog("Tạo cảnh báo", "<input id=alExp><input id=alMail>Gửi email<input id=alTg>Kết nối Telegram"); }\n'
            'function beep(){ new AudioContext(); Notification.requestPermission(); new Notification("ok"); }\n'
            'fetch("/api/brokers"); fetch("/api/telegram/link"); fetch("https://api.binance.com/api/v3/klines");\n',
            encoding="utf-8",
        )
        surface = extract_interactive_surface_from_scripts(scripts_dir)
        self.assertIn("tabAddMenu", surface["popovers_and_menus"])
        self.assertTrue(any("openSymbolSearch" in x or "Chart mới" in x for x in surface["modals_and_dialogs"]))
        self.assertIn("Ctrl+Alt+T", surface["keyboard_shortcuts"])
        self.assertIn("/api/brokers", surface["api_paths"])
        self.assertIn("api.binance.com", surface["observed_external_hosts"])
        det_keys = {c["key"] for c in surface["detected_capabilities"]}
        self.assertIn("telegram_integration", det_keys)
        self.assertIn("email_notifications", det_keys)
        self.assertIn("browser_notifications", det_keys)
        self.assertIn("web_audio_sound", det_keys)

        # 1b. Anti-Stub Reality Gate catches UI-only stub and caps score strictly < 99%, then passes once implemented
        stub_ws = self.tmp_root / "stub_check_ws"
        (stub_ws / ".mission-artifacts" / "exported-scripts").mkdir(parents=True, exist_ok=True)
        (stub_ws / ".mission-artifacts" / "exported-scripts" / "app.js").write_text(
            (scripts_dir / "app.js").read_text(encoding="utf-8"),
            encoding="utf-8",
        )
        (stub_ws / "src").mkdir(parents=True, exist_ok=True)
        # Only a UI checkbox saving chatId -> MUST fail reality audit!
        (stub_ws / "src" / "panel.tsx").write_text('const telegramChatId = "123"; // stub only\n', encoding="utf-8")
        ra_fail = audit_parity_reality(stub_ws)
        self.assertFalse(ra_fail["passed"])
        self.assertLess(ra_fail["score_cap_pct"], 95.0)
        self.assertGreaterEqual(len(ra_fail["missing_capabilities"]), 4)
        # Implement all real capabilities -> MUST pass reality audit with 100.0 cap!
        (stub_ws / "src" / "real.ts").write_text(
            'const tg = "https://api.telegram.org/bot"; const SMTP_HOST = process.env.SMTP_HOST;\n'
            'const expiresAt = Date.now(); const AlertModal = () => null;\n'
            'Notification.requestPermission(); new Notification("Hi"); new AudioContext();\n',
            encoding="utf-8",
        )
        ra_pass = audit_parity_reality(stub_ws)
        self.assertTrue(ra_pass["passed"])
        self.assertEqual(ra_pass["score_cap_pct"], 100.0)

        # 2. Trading terminal archetype + mandatory interactive/catalog/live-preview obligations
        obs = build_initial_obligations(
            archetype="trading_terminal",
            resolved_url="https://bottradeforex.com/",
        )
        ob_keys = {o["obligation_key"] for o in obs}
        self.assertIn("ux:interactive_menus_modals_parity", ob_keys)
        self.assertIn("ux:data_catalog_completeness", ob_keys)
        self.assertIn("commercial:live_preview_and_smoke", ob_keys)
        self.assertIn("flow:new_chart_and_symbol_picker", ob_keys)

        # 3. HTTP routes: POST /api/missions/<id>/deploy (dry_run) & /reopen from completed
        cp = ControlPlaneRuntime(sf_root=self.tmp_root, storage_guard=self.guard, db=self.db, use_sandbox=False)
        cp.ensure_initialized()
        cp.missions._http_probe = lambda url: {
            "ok": True,
            "status_code": 200,
            "final_url": url,
            "html": "<html><head><title>Chart Terminal</title></head><body>lightweight-charts XAUUSD</body></html>",
            "error": "",
        }
        cp.missions._run_external_tools = False

        secret = "phase8_v2_deploy_reopen_secret"
        token = dash_server._make_session_token(secret)
        auth_headers = {
            "Host": "127.0.0.1:3456",
            "Origin": "http://127.0.0.1:3456",
            "Cookie": f"{dash_server.SESSION_COOKIE_NAME}={token}",
            "X-SF-Requested-With": "SoftwareFactory",
            "Content-Type": "application/json",
        }

        class _TestHandler(dash_server.DashboardHandler):
            _control_plane_override = cp

        try:
            with mock.patch.object(dash_server, "_load_auth_config", return_value=("pw", secret)):
                st_c, _, raw_c = _dispatch_handler(
                    _TestHandler,
                    "POST",
                    "/api/missions",
                    headers=auth_headers,
                    body=json.dumps({"target_url": "https://charts.example/", "auto_start": False}).encode(),
                )
                self.assertEqual(st_c, 201)
                created = json.loads(raw_c)
                mid = created["mission"]["id"]
                self.assertEqual(created["mission"]["preflight"]["archetype"], "trading_terminal")

                # Seed obligations via discovery_rea + fake package.json in workspace
                cp.missions.execute_cycle(mid, force_resource=True)
                ws = Path(created["mission"]["workspace_path"])
                (ws / "package.json").write_text('{"name":"demo","scripts":{"build":"echo ok"}}', encoding="utf-8")

                # Mark completed, then test 1-click deploy (dry_run)
                cp.missions._update_mission(mid, status="completed", current_phase="release_ready")
                def simulate_preview():
                    return _dispatch_handler(
                        _TestHandler,
                        "POST",
                        f"/api/missions/{mid}/deploy",
                        headers=auth_headers,
                        body=json.dumps({"subdomain": "mytrade", "attach_mexxai_tunnel": True, "dry_run": True}).encode(),
                    )

                with mock.patch.object(cp.missions, "_allow_public_tunnel_mutation", return_value=False):
                    locked, _, denied = simulate_preview()
                    self.assertEqual(locked, 400)
                    self.assertIn("SF_ALLOW_PUBLIC_TUNNEL_MUTATION=0", json.loads(denied)["error"])
                with mock.patch.object(cp.missions, "_allow_public_tunnel_mutation", return_value=True):
                    st_dep, _, raw_dep = simulate_preview()
                self.assertEqual(st_dep, 200)
                dep_data = json.loads(raw_dep)
                self.assertTrue(dep_data["ok"])
                self.assertEqual(dep_data["deployment"]["url"], "https://mytrade.mexxai.com")
                self.assertTrue(dep_data["deployment"]["simulated_only"])
                self.assertEqual(dep_data["deployment"]["subdomain"], "mytrade")
                self.assertNotIn("deployment", dep_data["mission"]["summary"])
                self.assertNotIn("deployment", cp.missions.get_mission_detail(mid)["mission"]["summary"])

                # Test operator feedback reopen from completed -> running / build_loop
                st_re, _, raw_re = _dispatch_handler(
                    _TestHandler,
                    "POST",
                    f"/api/missions/{mid}/reopen",
                    headers=auth_headers,
                    body=json.dumps({"feedback": "Nâng cấp modal Chart mới giống mẫu", "auto_step": False}).encode(),
                )
                self.assertEqual(st_re, 200)
                re_data = json.loads(raw_re)
                self.assertTrue(re_data["ok"])
                self.assertEqual(re_data["mission"]["status"], "running")
                self.assertEqual(re_data["mission"]["current_phase"], "build_loop")
                self.assertIsNone(re_data["mission"]["completed_at"])
                self.assertTrue(
                    any("OPERATOR FEEDBACK REOPEN" in d["text"] for d in re_data["mission"]["config"]["directives"])
                )
        finally:
            cp.shutdown()

    def test_09_v3_fast_gate_evidence_council_tiered_critic_and_p2_caps(self) -> None:
        from control_plane.mission_engine import (  # noqa: E402
            _classify_gateway_failure,
            _collect_workspace_evidence,
            _prioritize_gaps,
            _read_regression_checklist,
            _update_regression_checklist,
        )

        # 0. Failure classifier must NOT misclassify CLI timeout as auth_error due to numbers/app logs in stderr
        self.assertEqual(
            _classify_gateway_failure(
                "CLI timed out after 240s without output (total 1485s)",
                "App E2E test checked /api/auth -> HTTP 401 Unauthorized; price=3771.403",
            ),
            "timeout",
        )
        self.assertEqual(
            _classify_gateway_failure("HTTP 429 RESOURCE_EXHAUSTED", ""),
            "quota_exhausted",
        )
        self.assertEqual(
            _classify_gateway_failure("CLI timed out after 900s (max runtime limit)", ""),
            "wall_cap",
        )
        self.assertEqual(
            _classify_gateway_failure("HTTP 401 invalid_api_key", ""),
            "auth_error",
        )
        self.assertEqual(
            _classify_gateway_failure(
                'AGY_ERROR: {"short_error":"PERMISSION_DENIED (code 403): Verify your account to continue.","error_code":403}',
                "",
            ),
            "auth_error",
        )
        self.assertEqual(
            _classify_gateway_failure(
                'jetski: no output produced - a tool required the "read_file" permission that headless mode cannot prompt for, so it was auto-denied.',
                "",
            ),
            "permission_denied",
        )
        # 0b. Two consecutive wall_cap hits cool only the slow model for 30m (NEVER the entire gateway!)
        self._wall_test_engine = MissionEngine(self.db, self.guard, self.gov, sf_root=self.tmp_root, run_external_tools=False)
        self._wall_test_engine._record_gateway_outcome("agy_local", "gemini-4-carbon-high", ok=False, failure_kind="wall_cap")
        self._wall_test_engine._record_gateway_outcome("agy_local", "gemini-4-carbon-high", ok=False, failure_kind="wall_cap")
        q_wc = self._wall_test_engine.gateway_quota_status()
        self.assertEqual(len(q_wc["cooled_gateways"]), 0)
        self.assertTrue(any(c["model"] == "gemini-4-carbon-high" and c["retry_in_seconds"] > 1000 for c in q_wc["cooled_models"]))

        # 1. Gap prioritization & regression-memory persistence
        ranked = _prioritize_gaps(
            [
                "Minor tooltip padding 2px",
                "P0 regression: IndicatorSettingsModal Esc does not revert",
                "Cosmetic border alpha",
                "[ANTI-STUB REALITY GAP · telegram_integration] Missing real Bot API",
                "FAST GATE FAILED (npm test fail(1))",
                "Another minor spacing note",
            ],
            limit=4,
        )
        self.assertEqual(len(ranked), 4)
        self.assertIn("P0 regression", ranked[0])
        self.assertIn("ANTI-STUB", ranked[1])
        self.assertIn("FAST GATE", ranked[2])

        reg_ws = self.tmp_root / "reg_ws"
        reg_ws.mkdir(parents=True, exist_ok=True)
        items = _update_regression_checklist(
            reg_ws,
            ["P0 regression: Esc key fails to revert settings", "Minor color tweak"],
        )
        self.assertEqual(len(items), 1)
        self.assertIn("Esc key fails to revert", _read_regression_checklist(reg_ws))

        # 2. Full Mission Engine v3 flow with recorded invocations (including max_wall_seconds!)
        invocations: list[dict] = []

        def fake_v3_gateway(
            *,
            adapter_id: str,
            model: str = "",
            prompt: str,
            cwd: str,
            readonly: bool,
            timeout_seconds: int,
            role_key: str,
            mission: dict,
            iteration_number: int,
            max_wall_seconds: int | None = None,
        ) -> dict:
            invocations.append({
                "adapter_id": adapter_id,
                "model": model,
                "role_key": role_key,
                "readonly": readonly,
                "timeout_seconds": timeout_seconds,
                "max_wall_seconds": max_wall_seconds,
                "iteration_number": iteration_number,
                "prompt": prompt,
            })
            ws = Path(cwd)
            if role_key == "ceo" and "ceo_brief" in prompt:
                return {"ok": True, "reply": '```json\n{"ceo_brief": "V3 fast clean-room plan", "custom_roles": []}\n```', "usage": {"total_tokens": 80}}
            if role_key == "team_lead" and "architecture_summary" in prompt and "biểu quyết" not in prompt:
                return {"ok": True, "reply": '```json\n{"architecture_summary": "Modular clean-room v3", "stack": ["nextjs"]}\n```', "usage": {"total_tokens": 100}}
            if not readonly and role_key in ("backend_architect", "frontend_builder", "team_lead"):
                (ws / "src").mkdir(exist_ok=True)
                (ws / "src" / "app.ts").write_text(f"// iter {iteration_number}\nexport const ok = true;\n", encoding="utf-8")
                if iteration_number == 1:
                    # Deliberately leave a failing unit test script to trigger the 0-token Pre-Critic Fast Gate!
                    (ws / "package.json").write_text(
                        json.dumps({"name": "v3-demo", "scripts": {"test": "node -e \"console.error('unit_fail'); process.exit(1)\""}}),
                        encoding="utf-8",
                    )
                else:
                    # Fix the unit test so Builder passes Fast Gate!
                    (ws / "package.json").write_text(
                        json.dumps({"name": "v3-demo", "scripts": {"test": "node -e \"process.exit(0)\""}}),
                        encoding="utf-8",
                    )
                return {
                    "ok": True,
                    "reply": '```json\n{"work_summary": "Updated src/app.ts & tests", "implemented_obligations": ["route:/"], "files_changed": ["src/app.ts"]}\n```',
                    "usage": {"total_tokens": 200},
                }
            if role_key == "ux_parity_critic" and "functional_parity_pct" in prompt and "biểu quyết" not in prompt:
                if iteration_number == 2:
                    return {
                        "ok": True,
                        "reply": '```json\n{"functional_parity_pct": 88.0, "ux_parity_pct": 86.0, "rea_coverage_pct": 70.0, "verified_obligations": ["route:/"], "gaps": ["P0 regression: modal Esc revert"]}\n```',
                        "usage": {"total_tokens": 120},
                    }
                return {
                    "ok": True,
                    "reply": '```json\n{"functional_parity_pct": 99.5, "ux_parity_pct": 99.2, "rea_coverage_pct": 100.0, "visual_parity_desktop": 99.2, "visual_parity_mobile": 98.4, "verified_obligations": [], "gaps": []}\n```',
                    "usage": {"total_tokens": 150},
                }
            if "biểu quyết" in prompt:
                return {
                    "ok": True,
                    "reply": '```json\n{"vote": "approve", "confidence_pct": 95, "rationale": "Evidence-only approved", "findings": []}\n```',
                    "usage": {"total_tokens": 60},
                }
            return {"ok": True, "reply": "{}", "usage": {"total_tokens": 50}}

        engine = MissionEngine(
            self.db,
            self.guard,
            self.gov,
            sf_root=self.tmp_root,
            gateway_executor=fake_v3_gateway,
            http_probe=lambda url: {
                "ok": True,
                "status_code": 200,
                "final_url": url,
                "html": "<html><head><title>V3 Forex Chart</title></head><body>lightweight-charts XAUUSD</body></html>",
                "error": "",
            },
            run_external_tools=False,
        )
        engine._adapter_models_override = {
            "agy_local": [
                "gemini-4-neon-high",
                "gemini-4-carbon-high",
                "gemini-4-hydrogen-high",
                "gemini-4-neon-medium",
                "gemini-4-carbon-medium",
                "gemini-4-hydrogen-medium",
            ],
            "codex_local": ["cx/gpt-6.1-sol", "cx/gpt-6-sol", "gpt-6-astra"],
        }

        created = engine.create_mission(target_url="https://v3-charts.example/", auto_start=False)
        mid = created["mission"]["id"]
        ws = Path(created["mission"]["workspace_path"])

        # Seed exported target script BEFORE P2 discovery_rea -> Day-1 must auto-seed cap:* obligations!
        exp_dir = ws / ".mission-artifacts" / "exported-scripts"
        exp_dir.mkdir(parents=True, exist_ok=True)
        (exp_dir / "bundle.js").write_text(
            'function openAlertDialog(){ dialog("Tạo cảnh báo", "Kết nối Telegram"); new AudioContext(); }\n',
            encoding="utf-8",
        )
        r_disc = engine.execute_cycle(mid, force_resource=True)
        self.assertEqual(r_disc["phase"], "discovery_rea")
        ob_keys = {o["obligation_key"] for o in r_disc["detail"]["obligations"]}
        self.assertIn("cap:telegram_integration", ob_keys)
        self.assertIn("cap:web_audio_sound", ob_keys)
        self.assertIn("cap:telegram_integration", (ws / ".mission-artifacts" / "discovery-map.md").read_text(encoding="utf-8"))

        # Advance through P3 org_bootstrap & P4 architecture_spec
        engine.execute_cycle(mid, force_resource=True)
        r_spec = engine.execute_cycle(mid, force_resource=True)
        self.assertTrue(r_spec["consensus"]["passed"])
        # Verify architecture spec contains reusable E2E & ephemeral port standard
        arch_text = (ws / "project-os" / "architecture.md").read_text(encoding="utf-8")
        self.assertIn("verify-parity.mjs", arch_text)
        self.assertIn("regression-checklist.md", arch_text)

        # Remove exported-scripts so Anti-Stub Reality Gate passes cleanly for Iter 1-3 testing
        import shutil
        shutil.rmtree(exp_dir)
        (ws / ".mission-artifacts" / "interactive-surface-map.json").unlink(missing_ok=True)

        # 3. Iteration #1: enable external tools -> failing `npm test` MUST trip 0-Token Pre-Critic Fast Gate!
        if _inside_benchmark_sandbox():
            self.enterContext(mock.patch("control_plane.mission_checks.probe_loopback", return_value=None))
        engine._run_external_tools = True
        invocations.clear()
        r_fg = engine.execute_cycle(mid, force_resource=True)
        self.assertTrue(r_fg.get("fast_gate_failed"))
        # ONLY Builder ran — ZERO Critic and ZERO Council calls!
        self.assertEqual(len(invocations), 1)
        self.assertEqual(invocations[0]["role_key"], "backend_architect")
        self.assertEqual(invocations[0]["max_wall_seconds"], 1200)  # bootstrap sprint cap
        self.assertTrue(any(e["event_type"] == "fast_gate_failed" for e in r_fg["detail"]["events"]))

        # Verify `_collect_workspace_evidence(..., run_unit_tests=True)` reports git_changed_files + unit_test_status
        ev_check = _collect_workspace_evidence(ws, run_unit_tests=True)
        self.assertTrue(ev_check["unit_test_status"].startswith("fail"))
        self.assertIn("src/app.ts", ev_check["git_changed_files"])

        # 4. Iteration #2 (prev_overall < 92%, iter % 3 != 0):
        #    - Fast Gate PASSES (`npm test` exit 0)
        #    - Critic uses cached distinct-family `agy_local` (NOT `codex_local`, NOT Builder's model!)
        #    - Council for `iteration_accept` runs ONLY 3 diverse `-medium` voters with ZERO TOOL CALLS & max_wall=90!
        invocations.clear()
        r_it2 = engine.execute_cycle(mid, force_resource=True)
        self.assertFalse(r_it2.get("fast_gate_failed", False))
        self.assertTrue(r_it2["consensus"]["passed"])

        b2 = next(i for i in invocations if not i["readonly"])
        c2 = next(i for i in invocations if i["role_key"] == "ux_parity_critic" and "functional_parity_pct" in i["prompt"])
        v2 = [i for i in invocations if "biểu quyết" in i["prompt"]]

        self.assertEqual(b2["max_wall_seconds"], 900)  # regular sprint wall cap
        self.assertEqual(c2["adapter_id"], "agy_local")  # tiered cached critic!
        self.assertNotEqual(c2["model"], b2["model"])  # distinct model family from Builder!
        self.assertEqual(c2["max_wall_seconds"], 540)
        self.assertIn("git_changed_files", c2["prompt"])
        # Regression checklist populated from Critic's P0 regression gap
        self.assertIn("modal Esc revert", _read_regression_checklist(ws))

        self.assertEqual(len(v2), 3)  # 3-voter fast council instead of 6!
        for vote_call in v2:
            self.assertEqual(vote_call["adapter_id"], "agy_local")
            self.assertIn("-medium", vote_call["model"])
            self.assertEqual(vote_call["max_wall_seconds"], 90)
            self.assertIn("ZERO TOOL CALLS", vote_call["prompt"])

        # 5. Iteration #3 (iter % 3 == 0 milestone + release_99_gate):
        #    Mark all obligations verified so Iter #3 qualifies for `release_99_gate`!
        with self.db.transaction() as conn:
            conn.execute("UPDATE mission_obligations SET status = 'verified', parity_score_pct = 99.0 WHERE mission_id = ?", (mid,))
        invocations.clear()
        r_it3 = engine.execute_cycle(mid, force_resource=True)
        self.assertTrue(r_it3["consensus"]["passed"])
        self.assertEqual(r_it3["detail"]["mission"]["status"], "completed")

        c3 = next(i for i in invocations if i["role_key"] == "ux_parity_critic" and "functional_parity_pct" in i["prompt"])
        v3 = [i for i in invocations if "biểu quyết" in i["prompt"]]
        self.assertEqual(c3["adapter_id"], "codex_local")  # milestone cross-provider Critic!
        self.assertGreaterEqual(len(v3), 5)  # FULL high-tier council on release_99_gate!
        for vote_call in v3:
            self.assertEqual(vote_call["max_wall_seconds"], 120)
            self.assertIn("ZERO TOOL CALLS", vote_call["prompt"])

    def test_10_v34_zero_defect_release_gate_and_e2e_snapshot(self) -> None:
        from control_plane.mission_engine import _classify_release_defects  # noqa: E402

        # 1. Deterministic defect vs residual note classifier
        blk, res = _classify_release_defects(
            [
                "Missing favicon asset causes browser console 404",
                "computeFlyoutPos clamps top at 48px, overlapping top XAUUSD header",
                "Desktop chrome pixel diff due to clean-room brand badge & minor toolbar spacing",
                "External Email (Resend/SMTP) and Telegram Bot API delivery verified via mock-payload tests rather than live external credential delivery",
            ],
            explicit_residual=["Subtle hover bug causing 404 console error"],
        )
        self.assertEqual(len(blk), 3)
        self.assertEqual(len(res), 2)

        # 2. End-to-end Zero-Defect Release Gate:
        #    Iter 1: 99.3% parity BUT has a console 404 -> MUST BLOCK release_99_gate!
        #    Iter 2: 99.4% parity, 0 blocking defects, 2 residual notes, E2E 10/10 -> MUST pass e2e_passed/e2e_total to Council & close with top_gaps == []!
        vote_prompts: list[str] = []

        def fake_zd_gateway(
            *,
            adapter_id: str,
            model: str = "",
            prompt: str,
            cwd: str,
            readonly: bool,
            timeout_seconds: int,
            role_key: str,
            mission: dict,
            iteration_number: int,
            max_wall_seconds: int | None = None,
        ) -> dict:
            if role_key == "ceo" and "ceo_brief" in prompt:
                return {"ok": True, "reply": '```json\n{"ceo_brief": "Zero-defect test", "custom_roles": []}\n```', "usage": {"total_tokens": 50}}
            if role_key == "team_lead" and "architecture_summary" in prompt and "biểu quyết" not in prompt:
                return {"ok": True, "reply": '```json\n{"architecture_summary": "Zero-defect spec"}\n```', "usage": {"total_tokens": 50}}
            if not readonly:
                return {"ok": True, "reply": '```json\n{"work_summary": "Polished defects", "implemented_obligations": []}\n```', "usage": {"total_tokens": 80}}
            if role_key == "ux_parity_critic" and "functional_parity_pct" in prompt and "biểu quyết" not in prompt:
                if iteration_number == 1:
                    return {
                        "ok": True,
                        "reply": (
                            '```json\n{"functional_parity_pct": 99.4, "ux_parity_pct": 99.2, "rea_coverage_pct": 100.0, "visual_parity_desktop": 99.2, "visual_parity_mobile": 98.4, '
                            '"e2e_passed": 10, "e2e_total": 10, '
                            '"blocking_defects": ["Missing favicon causes browser console 404"], '
                            '"residual_notes": ["Clean-room brand badge differs slightly"]}\n```'
                        ),
                        "usage": {"total_tokens": 90},
                    }
                return {
                    "ok": True,
                    "reply": (
                        '```json\n{"functional_parity_pct": 99.5, "ux_parity_pct": 99.3, "rea_coverage_pct": 100.0, "visual_parity_desktop": 99.2, "visual_parity_mobile": 98.4, '
                        '"e2e_passed": 10, "e2e_total": 10, '
                        '"blocking_defects": [], '
                        '"residual_notes": ["Clean-room brand badge differs slightly", "External SMTP/Telegram verified via mock-payload tests"]}\n```'
                    ),
                    "usage": {"total_tokens": 90},
                }
            if "biểu quyết" in prompt:
                vote_prompts.append(prompt)
                return {"ok": True, "reply": '```json\n{"vote": "approve", "confidence_pct": 96, "rationale": "Clean release"}\n```', "usage": {"total_tokens": 40}}
            return {"ok": True, "reply": "{}", "usage": {"total_tokens": 30}}

        engine = MissionEngine(
            self.db,
            self.guard,
            self.gov,
            sf_root=self.tmp_root,
            gateway_executor=fake_zd_gateway,
            http_probe=lambda url: {"ok": True, "status_code": 200, "final_url": url, "html": "<html><title>ZD</title><body>app</body></html>", "error": ""},
            run_external_tools=False,
        )
        created = engine.create_mission(target_url="https://zd-gate.example/", auto_start=False)
        mid = created["mission"]["id"]
        engine.execute_cycle(mid, force_resource=True)  # P2
        engine.execute_cycle(mid, force_resource=True)  # P3
        engine.execute_cycle(mid, force_resource=True)  # P4

        # Iter 1: 99.3% parity WITH console 404 -> MUST NOT complete!
        vote_prompts.clear()
        r1 = engine.execute_cycle(mid, force_resource=True)
        self.assertEqual(r1["detail"]["mission"]["status"], "running")
        self.assertTrue(any("Zero-Defect Gate" in g for g in r1["detail"]["mission"]["summary"]["top_gaps"]))
        self.assertTrue(all("`iteration_accept`" in p for p in vote_prompts))

        # Iter 2: 0 blocking defects, E2E 10/10 -> MUST enter release_99_gate, include E2E in snapshot, and close with top_gaps == []!
        vote_prompts.clear()
        r2 = engine.execute_cycle(mid, force_resource=True)
        self.assertEqual(r2["detail"]["mission"]["status"], "completed")
        self.assertEqual(r2["detail"]["mission"]["summary"]["top_gaps"], [])
        self.assertEqual(len(r2["detail"]["mission"]["summary"]["residual_notes"]), 2)
        self.assertTrue(any("`release_99_gate`" in p and '"e2e_passed": 10' in p and '"e2e_total": 10' in p for p in vote_prompts))

    def test_11_v35_artifact_prune_favicon_gate_and_efficiency_telemetry(self) -> None:
        from control_plane.mission_engine import (  # noqa: E402
            _collect_workspace_evidence,
            _prune_mission_artifacts,
        )

        # 1. `_prune_mission_artifacts` deletes old verification runs + heavy copied workspace/node_modules/.next
        #    while preserving all core artifacts and compact PNG/JSON evidence of the newest runs.
        prune_ws = self.tmp_root / "prune_ws"
        art = prune_ws / ".mission-artifacts"
        (art / "exported-scripts").mkdir(parents=True, exist_ok=True)
        (art / "site-recon-summary.md").write_text("# Recon\n", encoding="utf-8")
        (art / "reference-live.png").write_bytes(b"PNG_REF")
        (art / "regression-checklist.md").write_text("- keep me\n", encoding="utf-8")
        (art / "exported-scripts" / "app.js").write_text("console.log('ok');\n", encoding="utf-8")
        # Stray top-level copied workspace
        (art / "workspace").mkdir(parents=True, exist_ok=True)
        (art / "workspace" / "stray.bin").write_bytes(b"X" * 65536)

        base_ts = 1_700_000_000.0
        for idx, name in enumerate(("verification-r1", "verification-r2", "verification-r3"), start=1):
            vd = art / name
            (vd / "workspace" / "src").mkdir(parents=True, exist_ok=True)
            (vd / "node_modules" / "pkg").mkdir(parents=True, exist_ok=True)
            (vd / ".next").mkdir(parents=True, exist_ok=True)
            (vd / "report.json").write_text(json.dumps({"round": idx}), encoding="utf-8")
            (vd / "desktop.png").write_bytes(b"PNG_SMALL")
            (vd / "workspace" / "src" / "dup.ts").write_bytes(b"A" * 65536)
            (vd / "node_modules" / "pkg" / "index.js").write_bytes(b"B" * 65536)
            (vd / ".next" / "chunk.js").write_bytes(b"C" * 65536)
            os.utime(vd, (base_ts + idx * 10, base_ts + idx * 10))

        p1 = _prune_mission_artifacts(prune_ws, keep_recent_runs=2, mission_completed=False)
        self.assertGreater(p1["freed_bytes"], 300_000)
        self.assertEqual(p1["removed_dirs"], 1)
        self.assertGreaterEqual(p1["removed_heavy_subdirs"], 7)  # 3 heavy subdirs x 2 kept runs + 1 stray workspace
        self.assertFalse((art / "verification-r1").exists())
        self.assertFalse((art / "workspace").exists())
        for kept in ("verification-r2", "verification-r3"):
            self.assertTrue((art / kept / "report.json").is_file())
            self.assertTrue((art / kept / "desktop.png").is_file())
            self.assertFalse((art / kept / "workspace").exists())
            self.assertFalse((art / kept / "node_modules").exists())
            self.assertFalse((art / kept / ".next").exists())
        # Core artifacts intact
        for core_rel in ("site-recon-summary.md", "reference-live.png", "regression-checklist.md", "exported-scripts/app.js"):
            self.assertTrue((art / core_rel).is_file())

        # Mission completed -> keep only newest 1 verification folder
        p2 = _prune_mission_artifacts(prune_ws, keep_recent_runs=1, mission_completed=True)
        self.assertEqual(p2["removed_dirs"], 1)
        self.assertFalse((art / "verification-r2").exists())
        self.assertTrue((art / "verification-r3" / "report.json").is_file())

        # 2. Deterministic 0-token Web Quality Hygiene favicon gate + Auto-Prune + efficiency_metrics + postmortem + max_tokens_budget
        gw_calls: list[str] = []

        def fake_v35_gateway(
            *,
            adapter_id: str,
            model: str = "",
            prompt: str,
            cwd: str,
            readonly: bool,
            timeout_seconds: int,
            role_key: str,
            mission: dict,
            iteration_number: int,
            max_wall_seconds: int | None = None,
        ) -> dict:
            gw_calls.append(f"{role_key}:{iteration_number}")
            ws = Path(cwd)
            if role_key == "ceo" and "ceo_brief" in prompt:
                return {"ok": True, "reply": '```json\n{"ceo_brief": "v3.5 efficiency test", "custom_roles": []}\n```', "usage": {"total_tokens": 60}}
            if role_key == "team_lead" and "architecture_summary" in prompt and "biểu quyết" not in prompt:
                return {"ok": True, "reply": '```json\n{"architecture_summary": "v3.5 spec"}\n```', "usage": {"total_tokens": 60}}
            if not readonly:
                (ws / "src" / "app").mkdir(parents=True, exist_ok=True)
                (ws / "src" / "app" / "layout.tsx").write_text("export default function Layout({ children }: any) { return children; }\n", encoding="utf-8")
                if iteration_number >= 2:
                    # Iter #2 adds favicon asset so 0-token Web Hygiene gate passes!
                    (ws / "src" / "app" / "icon.svg").write_text('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 16 16"/>', encoding="utf-8")
                return {"ok": True, "reply": '```json\n{"work_summary": "Built Next.js frontend", "implemented_obligations": []}\n```', "usage": {"total_tokens": 120}}
            if role_key == "ux_parity_critic" and "functional_parity_pct" in prompt and "biểu quyết" not in prompt:
                # Simulate a messy Critic creating a heavy verification workspace copy -> Auto-Prune must wipe it!
                junk_dir = ws / ".mission-artifacts" / f"verification-r{iteration_number}" / "workspace"
                junk_dir.mkdir(parents=True, exist_ok=True)
                (junk_dir / "heavy.bin").write_bytes(b"Z" * 131072)
                return {
                    "ok": True,
                    "reply": (
                        '```json\n{"functional_parity_pct": 99.5, "ux_parity_pct": 99.3, "rea_coverage_pct": 100.0, "visual_parity_desktop": 99.2, "visual_parity_mobile": 98.4, '
                        '"e2e_passed": 8, "e2e_total": 8, "blocking_defects": [], "residual_notes": ["Clean-room brand diff"]}\n```'
                    ),
                    "usage": {"total_tokens": 110},
                }
            if "biểu quyết" in prompt:
                return {"ok": True, "reply": '```json\n{"vote": "approve", "confidence_pct": 95, "rationale": "Approved"}\n```', "usage": {"total_tokens": 50}}
            return {"ok": True, "reply": "{}", "usage": {"total_tokens": 20}}

        engine = MissionEngine(
            self.db,
            self.guard,
            self.gov,
            sf_root=self.tmp_root,
            gateway_executor=fake_v35_gateway,
            http_probe=lambda url: {"ok": True, "status_code": 200, "final_url": url, "html": "<html><title>V35</title><body>app</body></html>", "error": ""},
            run_external_tools=False,
        )
        created = engine.create_mission(target_url="https://v35-eff.example/", auto_start=False)
        mid = created["mission"]["id"]
        ws = Path(created["mission"]["workspace_path"])
        engine.execute_cycle(mid, force_resource=True)  # P2
        engine.execute_cycle(mid, force_resource=True)  # P3
        engine.execute_cycle(mid, force_resource=True)  # P4

        # Iter #1: Next.js web app WITHOUT favicon -> 0-token Web Hygiene gate MUST block release_99_gate!
        r1 = engine.execute_cycle(mid, force_resource=True)
        ev1 = _collect_workspace_evidence(ws)
        self.assertTrue(ev1["is_web_frontend"])
        self.assertFalse(ev1["has_favicon_asset"])
        self.assertEqual(r1["detail"]["mission"]["status"], "running")
        self.assertTrue(any("0-token Web Hygiene" in g for g in r1["detail"]["mission"]["summary"]["top_gaps"]))
        # Auto-prune wiped verification-r1/workspace immediately after Iter #1!
        self.assertFalse((ws / ".mission-artifacts" / "verification-r1" / "workspace").exists())
        eff1 = r1["detail"]["mission"]["summary"]["efficiency_metrics"]
        self.assertEqual(eff1["tracked_rounds"], 1)
        self.assertGreater(eff1["last_round_tokens"], 0)
        self.assertGreater(eff1["total_pruned_mb"], 0.0)

        # Iter #2: Adds src/app/icon.svg -> passes 0-token hygiene + release_99_gate, completes, writes efficiency-postmortem.md!
        r2 = engine.execute_cycle(mid, force_resource=True)
        ev2 = _collect_workspace_evidence(ws)
        self.assertTrue(ev2["has_favicon_asset"])
        self.assertEqual(r2["detail"]["mission"]["status"], "completed")
        self.assertEqual(r2["detail"]["mission"]["summary"]["top_gaps"], [])
        self.assertFalse((ws / ".mission-artifacts" / "verification-r2" / "workspace").exists())
        eff2 = r2["detail"]["mission"]["summary"]["efficiency_metrics"]
        self.assertEqual(eff2["tracked_rounds"], 2)
        self.assertGreaterEqual(eff2["avg_round_seconds"], 0.1)
        pm_file = ws / ".mission-artifacts" / "efficiency-postmortem.md"
        self.assertTrue(pm_file.is_file())
        pm_text = pm_file.read_text(encoding="utf-8")
        self.assertIn("Final Parity", pm_text)
        self.assertIn("Total Junk Reclaimed", pm_text)

        # 3. Hard Token Budget Guard (`config.max_tokens_budget`) pauses safely BEFORE invoking any LLM!
        cfg = dict(r2["detail"]["mission"]["config"] or {})
        cfg["max_tokens_budget"] = 100
        engine._update_mission(mid, status="running", current_phase="build_loop", config_json=cfg, completed_at=None)
        gw_calls.clear()
        r_bud = engine.execute_cycle(mid, force_resource=True)
        self.assertTrue(r_bud.get("paused"))
        self.assertEqual(r_bud.get("reason"), "max_tokens_budget_reached")
        self.assertEqual(len(gw_calls), 0)
        after_bud = engine.get_mission_detail(mid)
        assert after_bud is not None
        self.assertEqual(after_bud["mission"]["status"], "paused")
        self.assertTrue(any(e["event_type"] == "token_budget_reached" for e in after_bud["events"]))

    def test_12_v36_factory_governance_and_100_health_compliance(self) -> None:
        import subprocess
        import sys as _sys

        # Seed a real factory.yaml inside tmp_root so v3.6 auto-registers & refreshes snapshots end-to-end!
        (self.tmp_root / "factory.yaml").write_text(
            'factory:\n  name: "SoftwareFactoryTest"\n\nprojects:\n',
            encoding="utf-8",
        )

        def fake_v36_gateway(
            *,
            adapter_id: str,
            model: str = "",
            prompt: str,
            cwd: str,
            readonly: bool,
            timeout_seconds: int,
            role_key: str,
            mission: dict,
            iteration_number: int,
            max_wall_seconds: int | None = None,
        ) -> dict:
            ws = Path(cwd)
            if role_key == "ceo" and "ceo_brief" in prompt:
                return {"ok": True, "reply": '```json\n{"ceo_brief": "v3.6 100/100 governance test", "custom_roles": []}\n```', "usage": {"total_tokens": 50}}
            if role_key == "team_lead" and "architecture_summary" in prompt and "biểu quyết" not in prompt:
                return {"ok": True, "reply": '```json\n{"architecture_summary": "Next.js + SQLite modular clean-room architecture"}\n```', "usage": {"total_tokens": 50}}
            if not readonly:
                (ws / "package.json").write_text(
                    json.dumps({"name": "v36-app", "dependencies": {"next": "15.0.0", "react": "19.0.0"}, "scripts": {"test": "node --test"}}),
                    encoding="utf-8",
                )
                (ws / "tsconfig.json").write_text('{"compilerOptions":{"strict":true}}\n', encoding="utf-8")
                (ws / "src" / "app").mkdir(parents=True, exist_ok=True)
                (ws / "src" / "app" / "layout.tsx").write_text("export default function Layout({ children }: any) { return children; }\n", encoding="utf-8")
                (ws / "src" / "app" / "page.tsx").write_text("export default function Page() { return <main>V36</main>; }\n", encoding="utf-8")
                (ws / "src" / "app" / "icon.svg").write_text('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 16 16"/>', encoding="utf-8")
                (ws / "tests").mkdir(parents=True, exist_ok=True)
                (ws / "tests" / "core.test.mjs").write_text('import assert from "node:assert/strict"; assert.equal(1 + 1, 2);\n', encoding="utf-8")
                return {"ok": True, "reply": '```json\n{"work_summary": "Built complete compliant app with tests", "implemented_obligations": []}\n```', "usage": {"total_tokens": 100}}
            if role_key == "ux_parity_critic" and "functional_parity_pct" in prompt and "biểu quyết" not in prompt:
                return {
                    "ok": True,
                    "reply": '```json\n{"functional_parity_pct": 99.6, "ux_parity_pct": 99.4, "rea_coverage_pct": 100.0, "visual_parity_desktop": 99.2, "visual_parity_mobile": 98.4, "e2e_passed": 6, "e2e_total": 6, "blocking_defects": [], "residual_notes": []}\n```',
                    "usage": {"total_tokens": 80},
                }
            if "biểu quyết" in prompt:
                return {"ok": True, "reply": '```json\n{"vote": "approve", "confidence_pct": 97, "rationale": "Clean 100/100 release"}\n```', "usage": {"total_tokens": 40}}
            return {"ok": True, "reply": "{}", "usage": {"total_tokens": 20}}

        engine = MissionEngine(
            self.db,
            self.guard,
            self.gov,
            sf_root=self.tmp_root,
            gateway_executor=fake_v36_gateway,
            http_probe=lambda url: {"ok": True, "status_code": 200, "final_url": url, "html": "<html><title>V36</title><body>app</body></html>", "error": ""},
            run_external_tools=False,
        )
        created = engine.create_mission(target_url="https://v36-gov.example/", auto_start=False)
        mid = created["mission"]["id"]
        slug = created["mission"]["project_slug"]
        ws = Path(created["mission"]["workspace_path"])

        # Immediately after create_mission -> registered in factory.yaml + valid feature map + fresh docs!
        fy_text = (self.tmp_root / "factory.yaml").read_text(encoding="utf-8")
        self.assertIn(f"  {slug}:", fy_text)
        self.assertTrue((ws / "project-os" / "verification" / "feature-index.json").is_file())
        self.assertTrue((ws / "project-os" / "current-state.md").is_file())

        # Complete full lifecycle P2 -> P3 -> P4 -> Build/Release
        engine.execute_cycle(mid, force_resource=True)  # P2
        engine.execute_cycle(mid, force_resource=True)  # P3
        engine.execute_cycle(mid, force_resource=True)  # P4
        r_done = engine.execute_cycle(mid, force_resource=True)  # Release 99%
        self.assertEqual(r_done["detail"]["mission"]["status"], "completed")

        # Validate feature map with the real SoftwareFactory validator script!
        val_script = Path(__file__).resolve().parent / "validate-feature-map.py"
        val_proc = subprocess.run([_sys.executable, str(val_script), str(ws)], capture_output=True, text=True, timeout=10)
        self.assertEqual(val_proc.returncode, 0, msg=val_proc.stderr + val_proc.stdout)

        # Evaluate real SoftwareFactory health & G0-G4 gates -> MUST be 100/100 and ALL 5 GATES PASS!
        scripts_dir = str(Path(__file__).resolve().parent)
        if scripts_dir not in _sys.path:
            _sys.path.insert(0, scripts_dir)
        import factory_health as fh  # noqa: E402

        report = fh.evaluate_project(self.tmp_root, ws, include_disk=False)
        self.assertTrue(report["registered"])
        self.assertEqual(report["status"], "active")
        self.assertEqual(report["git_dirty"], 0)
        self.assertEqual(report["feature_map"]["covered"], 1)
        self.assertEqual(report["health_score"], 100, msg=f"Expected 100/100, got {report['health_score']}: {report['issues']}")
        for gname in ("G0", "G1", "G2", "G3", "G4"):
            self.assertTrue(report["gates"][gname]["ok"], msg=f"Gate {gname} failed: {report['gates'][gname]}")

    def test_13_blackbox_login_autonomous_preflight_discovery_and_http_api(self) -> None:
        from control_plane.mission_blackbox_auth import (
            build_mission_auth_instructions,
            inspect_blackbox_login_readiness,
            resolve_real_onboarding_profile,
            run_mission_blackbox_login,
            sanitize_mission_auth_config,
        )
        from test_web_qa_flow import _FakeGmailAndOtpDriver, _FakeMailFetcher, _FakeOnboardingDriver
        from web_qa.mail_verifier import VerificationArtifact

        # 0. Toolchain readiness reports Blackbox Login installed
        bb_ready = inspect_blackbox_login_readiness(SF_ROOT)
        self.assertTrue(bb_ready["installed"])
        tc = inspect_toolchain_status(SF_ROOT, force=True)
        self.assertIn("blackbox_login", tc["tools"])
        self.assertTrue(tc["tools"]["blackbox_login"]["installed"])

        # 1. Security hygiene: sanitize_mission_auth_config strips plaintext password from SQLite config & saves to 0600 AccountVault
        raw_cfg = {
            "auto_blackbox_login": True,
            "blackbox_auth_provider": "auto",
            "blackbox_email": "ops@example.com",
            "blackbox_password": "SuperSecretPassword!99",
            "blackbox_gmail_account": "paduc.work@gmail.com",
        }
        clean_cfg = sanitize_mission_auth_config(self.tmp_root, "https://saas-app.example.com/", raw_cfg)
        self.assertNotIn("blackbox_password", clean_cfg)
        self.assertNotIn("password", clean_cfg)
        self.assertTrue(clean_cfg.get("blackbox_credentials_in_vault"))
        vault_file = self.tmp_root / "shared" / "credentials" / "web-qa-accounts.json"
        self.assertTrue(vault_file.is_file())
        self.assertEqual(vault_file.stat().st_mode & 0o777, 0o600)

        # 2. Real end-to-end run_mission_blackbox_login wiring (BlackBoxWebQAFlow ensure_auth + Gmail OTP, 0 files inside projects/)
        drv_real = _FakeGmailAndOtpDriver(
            origin="https://otp-portal.example.com",
            require_email_verify=True,
            verify_mode="split_otp",
            expected_otp="778899",
        )
        mail_real = _FakeMailFetcher(
            email_base="paduc.work@gmail.com",
            artifact=VerificationArtifact(
                found=True,
                source="gmail-cli",
                subject="Verify your account",
                otp_code="778899",
            ),
        )
        bb_real_res = run_mission_blackbox_login(
            target_url="https://otp-portal.example.com/",
            sf_root=self.tmp_root,
            chrome_profile="web-qa",
            auth_provider="auto",
            keep_open=True,
            pacing_scale=0.0,
            driver_factory=lambda **kw: drv_real,
            mail_fetcher=mail_real,
            sleep_fn=lambda _: None,
        )
        self.assertTrue(bb_real_res["ok"], json.dumps(bb_real_res, indent=2))
        self.assertTrue(bb_real_res["authenticated"])
        self.assertEqual(bb_real_res["auth_method"], "auto_signup_otp")
        self.assertTrue(bb_real_res["live_tab_ready"])
        self.assertTrue(bb_real_res["reload_persisted"])
        # Evidence report must stay strictly outside projects/
        self.assertIn("/assessments/web-qa/", bb_real_res["report_md"])
        self.assertNotIn("/projects/", bb_real_res["report_md"])

        # 2b. Real-data onboarding profile resolution (NEVER example.com, NEVER self-crawls target host!)
        (vault_file.parent / "web-qa-mail.json").write_text(json.dumps({"gmail_email": "qa@fixture.test"}))
        prof_digi = resolve_real_onboarding_profile(self.tmp_root, "https://app.digiagent.vn/")
        self.assertEqual(prof_digi["website_url"], "https://onlydict.com")
        self.assertNotIn("example.com", prof_digi["website_url"])
        self.assertEqual(prof_digi.get("email"), "qa@fixture.test")
        prof_self = resolve_real_onboarding_profile(self.tmp_root, "https://onlydict.com/")
        self.assertNotEqual(prof_self["website_url"], "https://onlydict.com")
        self.assertIn("mexxai.com", prof_self["website_url"])

        # 2c. End-to-end Mission Blackbox Login + Multi-Step Auto-Onboarding + Paywall Safety Gate
        drv_ob = _FakeOnboardingDriver()
        bb_ob_res = run_mission_blackbox_login(
            target_url="https://saas-onboard.example.com/",
            sf_root=self.tmp_root,
            chrome_profile="web-qa",
            auto_onboarding=True,
            onboarding_profile={"org_name": "Mission Studio", "website_url": "https://mission-studio.example.com"},
            keep_open=True,
            pacing_scale=0.0,
            driver_factory=lambda **kw: drv_ob,
            sleep_fn=lambda _: None,
        )
        self.assertTrue(bb_ob_res["ok"], json.dumps(bb_ob_res, indent=2))
        self.assertEqual(bb_ob_res["onboarding_status"], "completed")
        self.assertEqual(bb_ob_res["onboarding_steps_completed"], 4)
        self.assertEqual(bb_ob_res["final_url"], "https://saas-onboard.example.com/dashboard")
        self.assertIn("/automations", bb_ob_res["discovered_routes"])
        self.assertEqual(drv_ob.ob_values.get("#ws-name"), "Mission Studio")
        self.assertEqual(drv_ob.url, "https://saas-onboard.example.com/dashboard")

        # Hard credit-card paywall during onboarding MUST NOT return ok=True and must emit Vietnamese handoff instructions
        drv_pay = _FakeOnboardingDriver(hard_paywall=True)
        bb_pay_res = run_mission_blackbox_login(
            target_url="https://saas-onboard.example.com/",
            sf_root=self.tmp_root,
            chrome_profile="web-qa",
            auto_onboarding=True,
            keep_open=True,
            pacing_scale=0.0,
            driver_factory=lambda **kw: drv_pay,
            sleep_fn=lambda _: None,
        )
        self.assertFalse(bb_pay_res["ok"])
        self.assertEqual(bb_pay_res["onboarding_status"], "blocked_paywall")
        self.assertTrue(any(b.get("code") == "onboarding_paywall" for b in bb_pay_res["blockers"]))
        pay_instr = build_mission_auth_instructions(
            chrome_profile="web-qa",
            cdp_port=9226,
            target_url="https://saas-onboard.example.com/",
            blockers=bb_pay_res["blockers"],
        )
        self.assertIn("thanh toán", pay_instr)

        # 3. 100% Autonomous Preflight on login-gated site (zero human blocker, zero Telegram alert!)
        sent_alerts: list[dict] = []
        notifier = TelegramExceptionNotifier(
            bot_token="123:test_token",
            chat_id="999",
            http_post=lambda url, payload: (sent_alerts.append(payload), {"ok": True})[1],
            cooldown_seconds=0.0,
        )

        def probe_login_wall(url: str) -> dict:
            return {
                "ok": True,
                "status_code": 200,
                "final_url": "https://app-gated.example.com/login",
                "html": "<html><title>Sign In</title><body><form>Sign In <input type='password'/></form></body></html>",
                "error": "",
            }

        bb_calls: list[dict] = []

        def fake_bb_success(**kwargs) -> dict:
            bb_calls.append(kwargs)
            return {
                "ok": True,
                "authenticated": True,
                "auth_outcome": "authenticated",
                "verdict": "PASS",
                "chrome_profile": kwargs.get("chrome_profile") or "web-qa",
                "target_url": kwargs["target_url"],
                "final_url": "https://app-gated.example.com/dashboard",
                "origin": "https://app-gated.example.com",
                "account_email": "paduc.work+sfqa-app@gmail.com",
                "auth_method": "auto_signup_otp",
                "reload_persisted": True,
                "live_tab_ready": True,
                "blocker_kind": "",
                "blockers": [],
                "discovered_routes": ["/dashboard", "/settings"],
                "discovered_nav_items": [
                    {"pathname": "/dashboard", "text": "Dashboard"},
                    {"pathname": "/settings", "text": "Cài đặt"},
                ],
                "blueprint": {
                    "landing_url": "https://app-gated.example.com/dashboard",
                    "oauth_providers": ["google"],
                    "login_field_roles": ["email", "password"],
                    "signup_field_roles": ["email", "password"],
                },
                "report_md": str(self.tmp_root / "assessments" / "web-qa" / "app-gated" / "report.md"),
                "report_json": str(self.tmp_root / "assessments" / "web-qa" / "app-gated" / "report.json"),
                "duration_seconds": 1.2,
                "error": "",
            }

        engine_auto = MissionEngine(
            self.db,
            self.guard,
            self.gov,
            sf_root=self.tmp_root,
            notifier=notifier,
            http_probe=probe_login_wall,
            blackbox_login_runner=fake_bb_success,
            run_external_tools=False,
        )
        created_auto = engine_auto.create_mission(
            target_url="https://app-gated.example.com/",
            title="Autonomous Login Mission",
            auto_start=False,
            config={"blackbox_email": "secret@example.com", "blackbox_password": "DontLeakPassword!42"},
        )
        mid_auto = created_auto["mission"]["id"]
        self.assertEqual(created_auto["mission"]["status"], "running")
        self.assertEqual(created_auto["mission"]["current_phase"], "discovery_rea")
        self.assertEqual(created_auto["mission"]["resolved_url"], "https://app-gated.example.com/dashboard")
        self.assertEqual(len(sent_alerts), 0, "100% auto login must NOT send blocking Telegram alerts")
        self.assertNotIn("blackbox_password", created_auto["mission"]["config"])
        self.assertEqual(len(bb_calls), 1)
        login_reqs = [r for r in created_auto["resource_requests"] if r["kind"] == "chrome_login"]
        self.assertEqual(len(login_reqs), 1)
        self.assertEqual(login_reqs[0]["status"], "auto_satisfied")
        self.assertIn("Blackbox Auto-Login", login_reqs[0]["auto_satisfied_from"])

        # Discovery REA merges Blackbox discovered routes & writes sanitized blackbox-auth-summary.json
        r_disc = engine_auto.execute_cycle(mid_auto, force_resource=True)
        self.assertEqual(r_disc["phase"], "discovery_rea")
        ws_auto = Path(created_auto["mission"]["workspace_path"])
        summary_art = ws_auto / ".mission-artifacts" / "blackbox-auth-summary.json"
        self.assertTrue(summary_art.is_file())
        summary_text = summary_art.read_text(encoding="utf-8")
        self.assertNotIn("DontLeakPassword!42", summary_text)
        ob_keys = {o["obligation_key"] for o in r_disc["detail"]["obligations"]}
        self.assertIn("route:/dashboard", ob_keys)
        self.assertIn("route:/settings", ob_keys)
        map_txt = (ws_auto / ".mission-artifacts" / "discovery-map.md").read_text(encoding="utf-8")
        self.assertIn("Black-Box Live Auth & DOM Blueprint", map_txt)
        self.assertIn("Authenticated Workspace Sidebar Screens", map_txt)
        recon_txt = (ws_auto / ".mission-artifacts" / "site-recon-summary.md").read_text(encoding="utf-8")
        self.assertIn("Authenticated Workspace Navigation", recon_txt)
        self.assertIn("`/settings` — Cài đặt", recon_txt)

        # 4. Client-side SPA hidden CAPTCHA wall caught in Discovery REA -> pauses cleanly in awaiting_resources!
        def probe_spa_shell(url: str) -> dict:
            return {
                "ok": True,
                "status_code": 200,
                "final_url": url,
                "html": "<html><title>SPA</title><body><div id='root'></div></body></html>",
                "error": "",
            }

        bb_mode = {"allow": False}

        def fake_bb_captcha_then_google(**kwargs) -> dict:
            if not bb_mode["allow"]:
                return {
                    "ok": False,
                    "authenticated": False,
                    "auth_outcome": "blocked",
                    "verdict": "BLOCKED",
                    "chrome_profile": kwargs.get("chrome_profile") or "web-qa",
                    "target_url": kwargs["target_url"],
                    "origin": "https://spa-hidden.example.com",
                    "account_email": "",
                    "auth_method": "unknown",
                    "reload_persisted": None,
                    "live_tab_ready": False,
                    "blocker_kind": "captcha_handoff",
                    "blockers": [{"code": "captcha_on_login", "message": "Cloudflare Turnstile detected; never bypassed."}],
                    "discovered_routes": [],
                    "blueprint": None,
                    "report_md": "",
                    "report_json": "",
                    "duration_seconds": 0.8,
                    "error": "[captcha_on_login] Cloudflare Turnstile detected; never bypassed.",
                }
            return {
                "ok": True,
                "authenticated": True,
                "auth_outcome": "authenticated",
                "verdict": "PASS",
                "chrome_profile": kwargs.get("chrome_profile") or "web-qa",
                "target_url": kwargs["target_url"],
                "origin": "https://spa-hidden.example.com",
                "account_email": "paduc.work@gmail.com",
                "auth_method": "google_oauth",
                "reload_persisted": True,
                "live_tab_ready": True,
                "blocker_kind": "",
                "blockers": [],
                "discovered_routes": ["/workspace"],
                "blueprint": {"oauth_providers": ["google"]},
                "report_md": "",
                "report_json": "",
                "duration_seconds": 0.9,
                "error": "",
            }

        cp = ControlPlaneRuntime(sf_root=self.tmp_root, storage_guard=self.guard, db=self.db, use_sandbox=False)
        cp.ensure_initialized()
        cp.missions._http_probe = probe_spa_shell
        cp.missions._blackbox_login_runner = fake_bb_captcha_then_google
        cp.missions._run_external_tools = False
        cp.missions.notifier = notifier

        created_spa = cp.missions.create_mission(
            target_url="https://spa-hidden.example.com/",
            title="SPA Hidden Auth Mission",
            auto_start=False,
        )
        mid_spa = created_spa["mission"]["id"]
        # Passive HTTP was 200 empty SPA shell -> enters discovery_rea
        self.assertEqual(created_spa["mission"]["status"], "running")
        self.assertEqual(created_spa["mission"]["current_phase"], "discovery_rea")

        # Discovery REA catches live CAPTCHA -> pauses in awaiting_resources cleanly (never scrapes login wall!)
        r_blk = cp.missions.execute_cycle(mid_spa, force_resource=True)
        self.assertFalse(r_blk["ok"])
        self.assertTrue(r_blk.get("blocked"))
        self.assertEqual(r_blk["detail"]["mission"]["status"], "awaiting_resources")
        self.assertEqual(r_blk["detail"]["mission"]["current_phase"], "discovery_rea")
        self.assertTrue(
            any(r["kind"] == "captcha_handoff" and r["status"] == "pending" for r in r_blk["detail"]["resource_requests"])
        )

        # 5. HTTP POST /api/missions/<id>/blackbox-login recovers & resumes mission automatically (CSRF-protected!)
        secret = "bb_http_secret"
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
            _control_plane_override = cp

        bb_mode["allow"] = True
        with mock.patch.object(dash_server, "_load_auth_config", return_value=("pw", secret)):
            # Missing CSRF must be rejected (403)
            st_csrf, _, _ = _dispatch_handler(
                _TestHandler,
                "POST",
                f"/api/missions/{mid_spa}/blackbox-login",
                headers=no_csrf_headers,
                body=json.dumps({"sync": True, "auto_resume": False}).encode(),
            )
            self.assertEqual(st_csrf, 403)

            # Authenticated CSRF request runs Blackbox Login, auto-satisfies blocker, resumes mission!
            st_ok, _, raw_ok = _dispatch_handler(
                _TestHandler,
                "POST",
                f"/api/missions/{mid_spa}/blackbox-login",
                headers=auth_headers,
                body=json.dumps({"sync": True, "auth_provider": "google", "auto_resume": False}).encode(),
            )
            body_ok = json.loads(raw_ok)
            self.assertEqual(st_ok, 200, body_ok)
            self.assertTrue(body_ok["ok"])
            self.assertEqual(body_ok["blackbox_login"]["auth_method"], "google_oauth")
            self.assertEqual(body_ok["mission"]["status"], "running")
            self.assertEqual(body_ok["mission"]["current_phase"], "discovery_rea")
            self.assertTrue(
                all(r["status"] != "pending" for r in body_ok["resource_requests"] if r["severity"] == "blocking")
            )

        # 6. Async auto_start=True on login-gated site -> returns immediately, auto-logs in on worker & chains into discovery_rea -> org_bootstrap!
        cp_async = ControlPlaneRuntime(sf_root=self.tmp_root, storage_guard=self.guard, db=self.db, use_sandbox=False)
        cp_async.ensure_initialized()
        cp_async.missions._http_probe = probe_login_wall
        cp_async.missions._blackbox_login_runner = fake_bb_success
        cp_async.missions._run_external_tools = False
        cp_async.missions.notifier = notifier

        created_async = cp_async.missions.create_mission(
            target_url="https://app-gated.example.com/",
            title="Async 100% Auto Mission",
            auto_start=True,
        )
        mid_async = created_async["mission"]["id"]
        # Wait briefly for background MissionWorker to finish Blackbox Preflight + chained Discovery REA
        worker = cp_async.missions._active_workers.get(mid_async)
        if worker is not None:
            worker.join(timeout=10.0)
        after_async = cp_async.missions.get_mission_detail(mid_async)
        assert after_async is not None
        self.assertEqual(after_async["mission"]["status"], "org_provisioning")
        self.assertEqual(after_async["mission"]["current_phase"], "org_bootstrap")
        self.assertTrue((after_async["mission"].get("summary") or {}).get("blackbox_auth", {}).get("authenticated"))

    def test_14_codex_always_prefers_gpt63_astra_and_normalizes_legacy_cx_profiles(self) -> None:
        from control_plane.mission_engine import (  # noqa: E402
            _DEFAULT_FAMILY_FALLBACKS,
            _classify_gateway_failure,
            _select_fallback_models_for_adapter,
        )
        from control_plane.mission_playbooks import (  # noqa: E402
            choose_diverse_model_for_role,
            design_dynamic_org_chart,
        )

        # 1. Every Codex role (critics, analysts, engineering specialists, custom roles) defaults to gpt-6.3-astra
        for rk, dept in (
            ("ux_parity_critic", "verification"),
            ("qa_e2e_engineer", "verification"),
            ("cleanroom_security_auditor", "verification"),
            ("rea_analyst", "reverse_engineering"),
            ("workflow_realtime_specialist", "engineering"),
            ("market_chart_specialist", "engineering"),
            ("frontend_builder", "engineering"),
            ("custom_worker", "engineering"),
        ):
            self.assertEqual(choose_diverse_model_for_role("codex_local", rk, dept), "gpt-6.3-astra")
            self.assertEqual(
                choose_diverse_model_for_role(
                    "codex_local",
                    rk,
                    dept,
                    ["cx/gpt-6.1-sol", "gpt-6.2-sol", "gpt-6.3-astra", "cx/gpt-6-sol"],
                ),
                "gpt-6.3-astra",
            )

        # 2. Full dynamic org chart assigns gpt-6.3-astra to ALL codex_local agents (incl. saas_dashboard specialist)
        org = design_dynamic_org_chart(
            archetype="saas_dashboard",
            target_url="https://app.digiagent.vn",
            available_gateways=[
                {"adapter_id": "agy_local", "production_enabled": 1},
                {"adapter_id": "codex_local", "production_enabled": 1},
            ],
        )
        codex_roles = [r for r in org if r["model_gateway"] == "codex_local"]
        self.assertGreaterEqual(len(codex_roles), 4)
        for r in codex_roles:
            self.assertEqual(r["model_name"], "gpt-6.3-astra", msg=f"Role {r['role_key']} got {r['model_name']}")

        # 3. Default fallbacks & fallback ordering prioritize gpt-6.3-astra ahead of legacy cx/*
        self.assertEqual(_DEFAULT_FAMILY_FALLBACKS["codex_local"][0], "gpt-6.3-astra")
        ordered = _select_fallback_models_for_adapter(
            "codex_local",
            ["cx/gpt-6.1-sol", "gpt-6.2-sol", "gpt-6.3-astra"],
            preferred_model="",
        )
        self.assertEqual(ordered[0], "gpt-6.3-astra")
        self.assertEqual(ordered[-1], "cx/gpt-6.1-sol")

        # 4. Unsupported model error + benign MCP startup auth warning MUST NOT trip gateway-wide auth_error
        mcp_stderr = '2026-12-12T10:29:54Z WARN codex_mcp_startup: MCP server unavailable server_name="supabase" reason="authentication required; sign in to the MCP server"'
        self.assertEqual(
            _classify_gateway_failure(
                "The 'cx/gpt-6.1-sol' model is not supported when using Codex with a ChatGPT account.",
                mcp_stderr,
            ),
            "model_unsupported",
        )
        self.assertEqual(_classify_gateway_failure("", mcp_stderr), "other")

        # 5. Live MissionEngine filters cx/* profiles, auto-populates spawned codex role, and normalizes legacy active DB rows
        engine = MissionEngine(
            db=self.db,
            storage_guard=self.guard,
            governor=self.gov,
            sf_root=self.tmp_root,
            http_probe=lambda url: {"ok": True, "status_code": 200, "final_url": url, "html": "<html><body>SaaS</body></html>", "error": ""},
            run_external_tools=False,
        )
        fake_cfg = {
            "adapters": {
                "codex_local": {
                    "default_model": "gpt-6.3-astra",
                    "models_cache": {
                        "cli_default_model": "gpt-6.3-astra",
                        "items": [
                            {"id": "gpt-6.3-astra", "source": "cli_live", "is_default": True},
                            {"id": "gpt-6.2-sol", "source": "cli_live", "is_default": False},
                            {"id": "cx/gpt-6.1-sol", "source": "cli_profile", "is_default": False},
                        ],
                    },
                }
            }
        }
        import cli_adapters  # noqa: E402
        with mock.patch.object(cli_adapters, "_load_config", return_value=fake_cfg):
            cached = engine._get_cached_models_for_adapter("codex_local")
            self.assertEqual(cached[0], "gpt-6.3-astra")
            self.assertNotIn("cx/gpt-6.1-sol", cached)

            created = engine.create_mission(target_url="https://app.digiagent.vn", title="Astra Check", auto_start=False)
            mid = created["mission"]["id"]
            # Spawn a dynamic codex specialist with blank model_name -> auto-assigned gpt-6.3-astra
            d1 = engine.spawn_agent_role(mid, {
                "role_key": "ux_parity_critic",
                "display_name": "Visual Critic",
                "department": "verification",
                "model_gateway": "codex_local",
            })
            ag = next(a for a in d1["agents"] if a["role_key"] == "ux_parity_critic")
            self.assertEqual(ag["model_name"], "gpt-6.3-astra")

            # Simulate legacy active mission row still holding cx/gpt-6.1-sol -> normalize_legacy_codex_agents upgrades it
            with self.db.transaction() as conn:
                conn.execute(
                    "UPDATE mission_agents SET model_name = 'cx/gpt-6.1-sol' WHERE mission_id = ? AND role_key = 'ux_parity_critic'",
                    (mid,),
                )
            upgraded = engine.normalize_legacy_codex_agents()
            self.assertEqual(upgraded, 1)
            d2 = engine.get_mission_detail(mid)
            assert d2 is not None
            ag2 = next(a for a in d2["agents"] if a["role_key"] == "ux_parity_critic")
            self.assertEqual(ag2["model_name"], "gpt-6.3-astra")

            # Even without DB normalization, fallback chain for a legacy cx/* preferred_model self-heals to gpt-6.3-astra
            chain, _ = engine._build_gateway_fallback_chain(
                "codex_local",
                "cx/gpt-6.1-sol",
                role_key="ux_parity_critic",
                department="verification",
            )
            self.assertEqual(chain[0], ("codex_local", "gpt-6.3-astra"))

            # model_unsupported failure cools only the unsupported model, NOT the whole codex_local gateway
            engine._record_gateway_outcome("codex_local", "cx/gpt-6.1-sol", ok=False, failure_kind="model_unsupported")
            qstat = engine.gateway_quota_status()
            self.assertEqual(qstat["cooled_gateways"], [])
            self.assertTrue(any(m["model"] == "cx/gpt-6.1-sol" for m in qstat["cooled_models"]))

    def test_19_visual_diff_scale_and_zero_defect_clause_regression(self) -> None:
        """Regress Vong #16/#20 false-fail bug: diff-scale visual_diff_* + negated audit clauses + gate dedup."""
        from control_plane.mission_engine import _classify_release_defects  # noqa: E402
        from control_plane.mission_playbooks import (  # noqa: E402
            normalize_visual_parity_score,
            resolve_visual_parity_metric,
            strip_zero_defect_clauses,
        )

        # 1. Visual parity normalization (zero false auto-pass)
        self.assertEqual(normalize_visual_parity_score(4.76, ux_pct=99.9), 95.24)
        self.assertEqual(normalize_visual_parity_score(3.2, ux_pct=99.9), 96.8)
        self.assertEqual(normalize_visual_parity_score(7.33, ux_pct=92.0), 92.67)  # still < 95
        self.assertEqual(normalize_visual_parity_score(0.0938, ux_pct=97.8), 90.62)  # still < 95
        self.assertEqual(normalize_visual_parity_score(0.032, ux_pct=99.5), 96.8)
        self.assertEqual(normalize_visual_parity_score(0.0, ux_pct=99.5), 0.0)  # never invert 0.0 -> 100
        self.assertEqual(normalize_visual_parity_score(62.0, ux_pct=100.0), 62.0)  # mid-range parity stays low
        self.assertEqual(normalize_visual_parity_score(4.0, ux_pct=99.0, explicit_parity=True), 4.0)
        self.assertEqual(
            resolve_visual_parity_metric(
                {"visual_parity_desktop": 97.5, "visual_diff_desktop": 2.5},
                parity_key="visual_parity_desktop",
                diff_key="visual_diff_desktop",
                ux_pct=99.0,
            ),
            97.5,
        )

        # 2. Negated zero-defect audit clauses must NOT promote residual_notes to blocking_defects
        v20_note = (
            "No mobile 390px target reference screenshot exists in .mission-artifacts/; "
            "Mobile 390x844 UX parity was verified via Playwright layout & touch-target audit "
            "(0px horizontal overflow, 0 broken images, Escape/backdrop modal dismissal, and >=40px h-10 inputs/selects)."
        )
        v16_note = (
            "Local verification server runs with local_outbox email worker without external SMTP; "
            "confirmed 0 outbound requests, 0 console/page errors, 0 HTTP >=400 responses, and 0 SSR hydration warnings."
        )
        perf_note = "Response took 500ms on 1404px desktop viewport."
        blk, res = _classify_release_defects(
            [],
            explicit_residual=[
                v20_note,
                v16_note,
                perf_note,
                "0 broken images, but /pricing returns 404 console error",
                "Modal top=0 overlapping header",
                "10 broken images on gallery page",
            ],
        )
        self.assertEqual(len(res), 3)
        self.assertEqual(len(blk), 3)
        self.assertIn("0 broken images, but /pricing returns 404 console error", blk)
        self.assertIn("Modal top=0 overlapping header", blk)
        self.assertIn("10 broken images on gallery page", blk)
        self.assertNotIn("broken", strip_zero_defect_clauses(v20_note).lower())

        # 3. End-to-end: Iter 1 has a real modal defect (must NOT duplicate [G5] + bare text);
        #    Iter 2 mirrors exact Vong #20 Critic payload (4.76 / 3.2 diff + v20_note in residual_notes) -> completes cleanly!
        def fake_gateway(
            *,
            adapter_id: str,
            model: str = "",
            prompt: str,
            cwd: str,
            readonly: bool,
            timeout_seconds: int,
            role_key: str,
            mission: dict,
            iteration_number: int,
            max_wall_seconds: int | None = None,
        ) -> dict:
            if role_key == "ceo" and "ceo_brief" in prompt:
                return {"ok": True, "reply": '```json\n{"ceo_brief": "Parity regression test", "custom_roles": []}\n```', "usage": {"total_tokens": 30}}
            if role_key == "team_lead" and "architecture_summary" in prompt and "biểu quyết" not in prompt:
                return {"ok": True, "reply": '```json\n{"architecture_summary": "Clean arch"}\n```', "usage": {"total_tokens": 30}}
            if not readonly:
                return {"ok": True, "reply": '```json\n{"work_summary": "Fixed modal", "implemented_obligations": []}\n```', "usage": {"total_tokens": 50}}
            if role_key == "ux_parity_critic" and "functional_parity_pct" in prompt and "biểu quyết" not in prompt:
                if iteration_number == 1:
                    return {
                        "ok": True,
                        "reply": json.dumps({
                            "functional_parity_pct": 99.5,
                            "ux_parity_pct": 99.5,
                            "rea_coverage_pct": 100.0,
                            "visual_diff_desktop": 4.76,
                            "visual_diff_mobile": 3.2,
                            "e2e_passed": 52,
                            "e2e_total": 52,
                            "blocking_defects": ["CreateAlert modal fails to close on Escape"],
                            "residual_notes": [v20_note],
                            "gaps": [],
                        }),
                        "usage": {"total_tokens": 60},
                    }
                return {
                    "ok": True,
                    "reply": json.dumps({
                        "functional_parity_pct": 99.9,
                        "ux_parity_pct": 99.9,
                        "rea_coverage_pct": 100.0,
                        "visual_diff_desktop": 4.76,
                        "visual_diff_mobile": 3.2,
                        "e2e_passed": 52,
                        "e2e_total": 52,
                        "blocking_defects": [],
                        "residual_notes": [v20_note, v16_note],
                        "gaps": [],
                    }),
                    "usage": {"total_tokens": 60},
                }
            if "biểu quyết" in prompt:
                return {"ok": True, "reply": '```json\n{"vote": "approve", "confidence_pct": 97, "rationale": "Verified"}\n```', "usage": {"total_tokens": 30}}
            return {"ok": True, "reply": "{}", "usage": {"total_tokens": 20}}

        engine = MissionEngine(
            self.db,
            self.guard,
            self.gov,
            sf_root=self.tmp_root,
            gateway_executor=fake_gateway,
            http_probe=lambda url: {"ok": True, "status_code": 200, "final_url": url, "html": "<html><title>Reg</title><body>app</body></html>", "error": ""},
            run_external_tools=False,
        )
        created = engine.create_mission(target_url="https://parity-fix.example/", auto_start=False)
        mid = created["mission"]["id"]
        engine.execute_cycle(mid, force_resource=True)  # P2
        engine.execute_cycle(mid, force_resource=True)  # P3
        engine.execute_cycle(mid, force_resource=True)  # P4

        # Iter 1: real modal defect -> blocked, NOT duplicated, G6 Visual PASSED (95.24% & 96.8%)!
        r1 = engine.execute_cycle(mid, force_resource=True)
        self.assertEqual(r1["detail"]["mission"]["status"], "running")
        top1 = r1["detail"]["mission"]["summary"]["top_gaps"]
        modal_hits = [g for g in top1 if "CreateAlert modal fails to close on Escape" in g]
        self.assertEqual(len(modal_hits), 1, f"Expected no duplicate G5 defect, got: {top1}")
        self.assertTrue(modal_hits[0].startswith("[G5 Interaction]"))
        self.assertEqual(r1["acceptance_report"]["acceptance"]["gates"]["G6_visual"]["status"], "passed")

        # Iter 2: Vong #20 exact payload -> completes cleanly with top_gaps == []!
        r2 = engine.execute_cycle(mid, force_resource=True)
        self.assertEqual(r2["detail"]["mission"]["status"], "completed")
        self.assertEqual(r2["detail"]["mission"]["summary"]["top_gaps"], [])
        self.assertEqual(len(r2["detail"]["mission"]["summary"]["residual_notes"]), 2)
        self.assertEqual(r2["acceptance_report"]["acceptance"]["gates"]["G5_interaction"]["status"], "passed")
        self.assertEqual(r2["acceptance_report"]["acceptance"]["gates"]["G6_visual"]["status"], "passed")

    def test_20_late_worker_cannot_resume_paused_or_cancelled_mission(self) -> None:
        engine = MissionEngine(
            self.db, self.guard, self.gov, sf_root=self.tmp_root,
            http_probe=lambda url: {"ok": True, "status_code": 200, "final_url": url,
                                    "html": "<html><title>Pause</title></html>", "error": ""},
            run_external_tools=False,
        )
        mid = engine.create_mission(target_url="https://pause.example/", auto_start=False)["mission"]["id"]
        paused = engine.pause_mission(mid)["mission"]
        # Simulate delayed builder failure, consensus and fast-gate writes.
        for patch in (
            {"status": "running", "current_phase": "build_loop", "last_error": "late failure"},
            {"status": "consensus_review", "current_phase": "consensus_gate"},
            {"status": "running", "current_phase": "build_loop", "paused_at": None, "no_progress_streak": 1},
        ):
            engine._update_mission(mid, **patch)
            current = engine.get_mission_detail(mid)["mission"]
            self.assertEqual(current["status"], "paused")
            self.assertEqual(current["paused_at"], paused["paused_at"])
            self.assertEqual(current["current_phase"], patch["current_phase"])
            self.assertTrue(engine.execute_cycle(mid, force_resource=True)["skipped"])
        resumed = engine.resume_mission(mid, auto_step=False)["mission"]
        self.assertEqual(resumed["status"], "running")
        self.assertIsNone(resumed["paused_at"])
        engine.cancel_mission(mid)
        engine._update_mission(mid, status="running", current_phase="build_loop")
        self.assertEqual(engine.get_mission_detail(mid)["mission"]["status"], "cancelled")

    def test_18_resource_busy_never_burns_iterations_and_resume_extends_max_iterations(self) -> None:
        from control_plane.mission_engine import DEFAULT_RESUME_EXTEND_ITERATIONS, MissionEngine  # noqa: E402
        from control_plane.resource_governor import ConcurrencyLimitError  # noqa: E402

        calls: list[tuple[str, str, str]] = []
        mode = {"behavior": "normal"}

        def fake_gateway(
            *,
            adapter_id: str,
            model: str,
            prompt: str,
            cwd: str,
            readonly: bool,
            timeout_seconds: int,
            role_key: str,
            mission: dict,
            iteration_number: int,
        ) -> dict:
            calls.append((role_key, adapter_id, model))
            if role_key == "ceo" and "custom_roles" in prompt:
                return {"ok": True, "reply": '```json\n{"ceo_brief": "Org OK", "custom_roles": []}\n```', "usage": {"total_tokens": 20}}
            if role_key == "team_lead" and "architecture_summary" in prompt and "biểu quyết" not in prompt:
                return {"ok": True, "reply": '```json\n{"architecture_summary": "Spec OK"}\n```', "usage": {"total_tokens": 20}}
            if mode["behavior"] == "builder_busy" and not readonly:
                raise ConcurrencyLimitError(
                    "Đã đạt giới hạn chạy đồng thời (1/1 slots nền đang bận, mức warn) (Swap 5100MB >= 4096MB). Vui lòng chờ tác vụ khác hoàn tất.",
                    admitted_slots=1,
                    active_slots=1,
                    pressure_level="warn",
                    kind="cli_adapter",
                )
            if mode["behavior"] == "council_busy" and "biểu quyết" in prompt:
                raise ConcurrencyLimitError(
                    "Đã đạt giới hạn chạy đồng thời (1/1 slots nền đang bận, mức warn).",
                    admitted_slots=1,
                    active_slots=1,
                    pressure_level="warn",
                    kind="cli_adapter",
                )
            if not readonly:
                return {"ok": True, "reply": '```json\n{"work_summary": "Improved UI", "implemented_obligations": []}\n```', "usage": {"total_tokens": 30}}
            if role_key == "ux_parity_critic" and "functional_parity_pct" in prompt and "biểu quyết" not in prompt:
                return {
                    "ok": True,
                    "reply": json.dumps({
                        "functional_parity_pct": 95.0,
                        "ux_parity_pct": 94.0,
                        "rea_coverage_pct": 100.0,
                        "visual_parity_desktop": 95.0,
                        "visual_parity_mobile": 95.0,
                        "e2e_passed": 5,
                        "e2e_total": 5,
                        "blocking_defects": [],
                        "gaps": ["Minor polish"],
                    }),
                    "usage": {"total_tokens": 25},
                }
            if "biểu quyết" in prompt:
                return {"ok": True, "reply": '```json\n{"vote": "approve", "confidence_pct": 92, "rationale": "Progress OK"}\n```', "usage": {"total_tokens": 15}}
            return {"ok": True, "reply": "{}", "usage": {"total_tokens": 10}}

        engine = MissionEngine(
            self.db,
            self.guard,
            self.gov,
            sf_root=self.tmp_root,
            gateway_executor=fake_gateway,
            http_probe=lambda url: {"ok": True, "status_code": 200, "final_url": url, "html": "<html><title>BusyTest</title><body>app</body></html>", "error": ""},
            run_external_tools=False,
        )
        engine._adapter_models_override = {
            "agy_local": ["gemini-4-neon-high", "gemini-4-carbon-high"],
            "codex_local": ["gpt-6.3-astra"],
        }
        created = engine.create_mission(
            target_url="https://slot-guard.example/",
            max_iterations=2,
            auto_start=False,
        )
        mid = created["mission"]["id"]
        engine.execute_cycle(mid, force_resource=True)  # P2 discovery
        engine.execute_cycle(mid, force_resource=True)  # P3 org
        engine.execute_cycle(mid, force_resource=True)  # P4 spec

        # 1. Builder hits ConcurrencyLimitError -> single attempt (no model failover / cooldown), iteration rolled back!
        mode["behavior"] = "builder_busy"
        calls.clear()
        res_busy = engine.execute_cycle(mid, force_resource=True)
        self.assertTrue(res_busy.get("ok"))
        self.assertTrue(res_busy.get("deferred"))
        self.assertEqual(res_busy.get("reason"), "resource_slot_busy")
        self.assertTrue(res_busy.get("iteration_rolled_back"))
        self.assertEqual(len(calls), 1, f"Expected no cross-model failover on ConcurrencyLimitError, got {calls}")
        self.assertEqual(engine.gateway_quota_status()["cooled_models"], [])
        self.assertEqual(engine.gateway_quota_status()["cooled_gateways"], [])

        d_busy = engine.get_mission_detail(mid)
        assert d_busy is not None
        self.assertEqual(d_busy["mission"]["status"], "running")
        self.assertEqual(d_busy["mission"]["iteration_count"], 0)
        self.assertEqual(d_busy["mission"]["no_progress_streak"], 0)
        self.assertEqual(len(d_busy["iterations"]), 0)
        self.assertTrue(bool(d_busy["mission"].get("next_eligible_at")))
        self.assertTrue(any(e["event_type"] == "resource_backoff" for e in d_busy["events"]))

        # Clear backoff & verify tick_active_missions / execute_cycle pre-dispatch slot guard
        engine._update_mission(mid, next_eligible_at=None)
        orig_avail = self.gov.available_slots
        self.gov.available_slots = lambda kind=None, persist=False: (0, {"ram_pressure_level": "warn", "reasons": ["Swap 5100MB >= 4096MB"]})  # type: ignore[method-assign]
        try:
            tick_busy = engine.scheduler_tick(async_dispatch=False, force_resource=False)
            self.assertFalse(tick_busy.get("dispatched"))
            self.assertEqual(tick_busy.get("reason"), "resource_slot_busy")

            cyc_busy = engine.execute_cycle(mid, force_resource=False)
            self.assertTrue(cyc_busy.get("deferred"))
            self.assertEqual(cyc_busy.get("reason"), "resource_slot_busy")
            d_pre = engine.get_mission_detail(mid)
            assert d_pre is not None
            self.assertEqual(d_pre["mission"]["iteration_count"], 0)
            self.assertEqual(len(d_pre["iterations"]), 0)
        finally:
            self.gov.available_slots = orig_avail  # type: ignore[method-assign]

        # 2. Council hits ConcurrencyLimitError -> preserves consensus_gate checkpoint & records 0 fake revise votes
        engine._update_mission(mid, next_eligible_at=None)
        mode["behavior"] = "council_busy"
        res_cb = engine.execute_cycle(mid, force_resource=True)
        self.assertTrue(res_cb.get("deferred"))
        self.assertEqual(res_cb.get("reason"), "resource_slot_busy")
        d_cb = engine.get_mission_detail(mid)
        assert d_cb is not None
        self.assertEqual(d_cb["mission"]["status"], "consensus_review")
        self.assertEqual(d_cb["mission"]["current_phase"], "consensus_gate")
        self.assertEqual(d_cb["mission"]["iteration_count"], 1)
        iter1_id = d_cb["iterations"][0]["id"]
        iter1_votes = [v for v in d_cb["consensus_votes"] if v.get("iteration_id") == iter1_id]
        self.assertEqual(len(iter1_votes), 0, "Resource-busy council must NOT persist fake revise votes")

        # Recover consensus_gate cleanly without creating a new iteration
        engine._update_mission(mid, next_eligible_at=None)
        mode["behavior"] = "normal"
        res_rec = engine.execute_cycle(mid, force_resource=True)
        self.assertTrue(res_rec.get("ok"))
        self.assertTrue(res_rec.get("resumed_consensus"))
        d_rec = engine.get_mission_detail(mid)
        assert d_rec is not None
        self.assertEqual(d_rec["mission"]["iteration_count"], 1)
        self.assertEqual(d_rec["mission"]["status"], "running")

        # 3. Complete iter #2, hit max_iterations=2 -> pauses; resume_mission auto-extends max_iterations!
        r_iter2 = engine.execute_cycle(mid, force_resource=True)
        self.assertTrue(r_iter2.get("ok"))
        r_cap = engine.execute_cycle(mid, force_resource=True)
        self.assertTrue(r_cap.get("paused"))
        self.assertEqual(r_cap.get("reason"), "max_iterations_reached")
        d_cap = engine.get_mission_detail(mid)
        assert d_cap is not None
        self.assertEqual(d_cap["mission"]["status"], "paused")
        self.assertEqual(d_cap["mission"]["iteration_count"], 2)
        self.assertEqual(d_cap["mission"]["max_iterations"], 2)

        resumed = engine.resume_mission(mid, auto_step=False)
        self.assertEqual(resumed["mission"]["status"], "running")
        self.assertEqual(resumed["mission"]["max_iterations"], 2 + DEFAULT_RESUME_EXTEND_ITERATIONS)
        self.assertEqual(resumed["mission"]["last_error"], "")

        # Next cycle executes iter #3 cleanly instead of re-pausing!
        r_iter3 = engine.execute_cycle(mid, force_resource=True)
        self.assertTrue(r_iter3.get("ok"))
        self.assertFalse(r_iter3.get("paused", False))
        self.assertEqual(r_iter3.get("iteration_number"), 3)

        # Explicit max_iterations override on resume works too
        engine.pause_mission(mid, reason="manual check")
        resumed_explicit = engine.resume_mission(mid, auto_step=False, max_iterations=200)
        self.assertEqual(resumed_explicit["mission"]["max_iterations"], 200)

    def test_22_codex_quota_failover_to_9router_api_and_builder_guard(self) -> None:
        """Codex CLI workspace credit exhaustion cools whole codex_local gateway, jumps straight to custom_api_9router/cx/gpt-6.3-astra for readonly turns, and NEVER routes write builders to HTTP APIs."""
        from control_plane.mission_playbooks import choose_diverse_model_for_role  # noqa: E402

        # 1. Model picker for custom_api_9router must prefer cx/gpt-6.3-astra (never modulo-index cx/codex-auto-review)
        picked = choose_diverse_model_for_role(
            "custom_api_9router",
            "ux_parity_critic",
            "verification",
            ["cx/codex-auto-review", "cx/gpt-5.6-luna", "cx/gpt-6.2-astra", "cx/gpt-6.3-astra"],
        )
        self.assertEqual(picked, "cx/gpt-6.3-astra")

        # 2. Seed agy_local + codex_local + custom_api_9router as verified gateways
        for aid, ver, binp, ro in (
            ("agy_local", "1.5.21", "/usr/local/bin/agy", True),
            ("codex_local", "0.159.2", "/usr/local/bin/codex", True),
            ("custom_api_9router", "http-openai", "http://127.0.0.1:20128/v1", False),
        ):
            self.db.upsert_adapter_capability(
                aid,
                cli_version=ver,
                binary_path=binp,
                supports_streaming=True,
                supports_cancellation=True,
                supports_native_resume=ro,
                supports_readonly=ro,
                supports_structured_out=True,
                supports_usage_metrics=True,
                verification_status="verified",
                production_enabled=True,
                verification_report={"ok": True},
            )

        calls: list[tuple[str, str]] = []

        def _exec_mock(**kwargs):
            gw = kwargs["adapter_id"]
            mdl = kwargs["model"]
            calls.append((gw, mdl))
            if gw == "codex_local":
                return {
                    "ok": False,
                    "reply": "",
                    "error": "Your workspace is out of credits. Ask your workspace owner to refill in order to continue.",
                }
            return {
                "ok": True,
                "reply": '```json\n{"functional_parity_pct": 96.0, "ux_parity_pct": 95.0, "gaps": []}\n```',
                "usage": {"total_tokens": 320},
            }

        engine = MissionEngine(
            self.db,
            self.guard,
            self.gov,
            sf_root=self.tmp_root,
            gateway_executor=_exec_mock,
            run_external_tools=False,
        )
        engine._adapter_models_override = {
            "agy_local": ["gemini-4-neon-high", "gemini-4-carbon-high", "gemini-4-hydrogen-high"],
            "codex_local": ["gpt-6.3-astra", "gpt-6.2-astra", "gpt-6.2-sol", "gpt-6.1-terra", "gpt-6.1-sol"],
            "custom_api_9router": ["cx/codex-auto-review", "cx/gpt-6.3-astra", "cx/gpt-6.2-astra", "cx/gpt-6.1-sol"],
        }

        # Write-capable Builder chain (readonly=False) MUST exclude HTTP-only custom_api_9router
        builder_chain, _ = engine._build_gateway_fallback_chain(
            "agy_local", "", role_key="frontend_builder", department="engineering", readonly=False
        )
        self.assertTrue(all(gw != "custom_api_9router" for gw, _ in builder_chain), builder_chain)

        # Read-only Critic chain (readonly=True) prioritizes custom_api_9router/cx/gpt-6.3-astra right after codex_local
        critic_chain, _ = engine._build_gateway_fallback_chain(
            "codex_local", "gpt-6.3-astra", role_key="ux_parity_critic", department="verification", readonly=True
        )
        non_codex = [(gw, m) for gw, m in critic_chain if gw != "codex_local"]
        self.assertEqual(non_codex[0], ("custom_api_9router", "cx/gpt-6.3-astra"))

        detail = engine.create_mission(
            target_url="https://demo.example.com",
            title="Failover 9Router Test",
            auto_start=False,
        )
        mission = detail["mission"]
        critic_agent = {
            "id": "mag_critic_9r",
            "role_key": "ux_parity_critic",
            "display_name": "UX Critic",
            "department": "verification",
            "model_gateway": "codex_local",
            "model_name": "gpt-6.3-astra",
            "system_charter": "Audit parity read-only",
        }
        with self.db.transaction() as conn:
            conn.execute(
                "INSERT INTO mission_agents(id, mission_id, role_key, display_name, department, model_gateway, model_name, system_charter, voting_weight, can_vote, status, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1.5, 1, 'idle', datetime('now'), datetime('now'))",
                ("mag_critic_9r", mission["id"], "ux_parity_critic", "UX Critic", "verification", "codex_local", "gpt-6.3-astra", "Audit"),
            )

        # Turn 1: codex_local hits out-of-credits -> skips ALL other codex_local models -> jumps straight to custom_api_9router/cx/gpt-6.3-astra
        res1 = engine._invoke_agent_role(
            mission=mission,
            agent=critic_agent,
            prompt="Audit round 1",
            stage="Verify 1",
            readonly=True,
            iteration_number=1,
        )
        self.assertTrue(res1["ok"], res1)
        self.assertEqual(res1["gateway"], "custom_api_9router")
        self.assertEqual(res1["model"], "cx/gpt-6.3-astra")
        self.assertEqual(calls, [("codex_local", "gpt-6.3-astra"), ("custom_api_9router", "cx/gpt-6.3-astra")])
        qstat = engine.gateway_quota_status()
        self.assertTrue(any(g["adapter_id"] == "codex_local" for g in qstat["cooled_gateways"]), qstat)

        # Turn 2: codex_local is already gateway-cooled -> 0 wasted calls to codex_local, goes straight to custom_api_9router!
        calls.clear()
        res2 = engine._invoke_agent_role(
            mission=mission,
            agent=critic_agent,
            prompt="Audit round 2",
            stage="Verify 2",
            readonly=True,
            iteration_number=2,
        )
        self.assertTrue(res2["ok"], res2)
        self.assertEqual(calls, [("custom_api_9router", "cx/gpt-6.3-astra")])

    def test_23_local_tools_critic_excludes_http_api_and_g3_build_guard(self) -> None:
        """Live Playwright/visual Critic (`requires_local_tools=True`) MUST exclude stateless HTTP APIs
        (failing over codex_local -> agy_local distinct model family instead of 9Router deadlock),
        and intermediate <90% rounds must not pollute top_gaps with deferred G3 `status=not_run`."""
        for aid, ver, binp, ro in (
            ("agy_local", "1.5.21", "/usr/local/bin/agy", True),
            ("codex_local", "0.159.2", "/usr/local/bin/codex", True),
            ("custom_api_9router", "http-openai", "http://127.0.0.1:20128/v1", False),
        ):
            self.db.upsert_adapter_capability(
                aid,
                cli_version=ver,
                binary_path=binp,
                supports_streaming=True,
                supports_cancellation=True,
                supports_native_resume=ro,
                supports_readonly=ro,
                supports_structured_out=True,
                supports_usage_metrics=True,
                verification_status="verified",
                production_enabled=True,
                verification_report={"ok": True},
            )

        calls: list[tuple[str, str]] = []

        def _exec_mock(**kwargs):
            gw = kwargs["adapter_id"]
            mdl = kwargs["model"]
            calls.append((gw, mdl))
            if gw == "codex_local":
                return {
                    "ok": False,
                    "reply": "",
                    "error": "Your workspace is out of credits.",
                }
            return {
                "ok": True,
                "reply": '```json\n{"functional_parity_pct": 96.5, "ux_parity_pct": 95.5, "visual_parity_desktop": 96.0, "visual_parity_mobile": 95.2, "e2e_passed": 12, "e2e_total": 12, "blocking_defects": [], "gaps": []}\n```',
                "usage": {"total_tokens": 250},
            }

        engine = MissionEngine(
            self.db,
            self.guard,
            self.gov,
            sf_root=self.tmp_root,
            gateway_executor=_exec_mock,
            run_external_tools=False,
        )
        engine._adapter_models_override = {
            "agy_local": ["gemini-4-neon-high", "gemini-4-carbon-high", "gemini-4-hydrogen-high"],
            "codex_local": ["gpt-6.3-astra", "gpt-6.2-astra"],
            "custom_api_9router": ["cx/gpt-6.3-astra", "cx/gpt-6.2-astra"],
        }

        # 1. Local-tools Critic chain MUST exclude stateless HTTP API custom_api_9router
        local_critic_chain, _ = engine._build_gateway_fallback_chain(
            "codex_local",
            "gpt-6.3-astra",
            role_key="ux_parity_critic",
            department="verification",
            avoid_model="gemini-4-neon-high",
            readonly=True,
            requires_local_tools=True,
        )
        self.assertTrue(
            all(gw != "custom_api_9router" for gw, _ in local_critic_chain),
            local_critic_chain,
        )
        non_codex = [(gw, m) for gw, m in local_critic_chain if gw != "codex_local"]
        self.assertTrue(non_codex and non_codex[0][0] == "agy_local", local_critic_chain)
        self.assertNotEqual(non_codex[0][1], "gemini-4-neon-high", local_critic_chain)

        detail = engine.create_mission(
            target_url="https://demo.example.com",
            title="Local Tools Critic Failover Test",
            auto_start=False,
        )
        mission = detail["mission"]
        critic_agent = {
            "id": "mag_critic_local",
            "role_key": "ux_parity_critic",
            "display_name": "UX Critic",
            "department": "verification",
            "model_gateway": "codex_local",
            "model_name": "gpt-6.3-astra",
            "system_charter": "Run Playwright E2E and screenshot diff",
        }
        with self.db.transaction() as conn:
            conn.execute(
                "INSERT INTO mission_agents(id, mission_id, role_key, display_name, department, model_gateway, model_name, system_charter, voting_weight, can_vote, status, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1.5, 1, 'idle', datetime('now'), datetime('now'))",
                ("mag_critic_local", mission["id"], "ux_parity_critic", "UX Critic", "verification", "codex_local", "gpt-6.3-astra", "Audit"),
            )

        # 2. When codex_local hits out-of-credits during requires_local_tools=True,
        # it MUST jump to agy_local (distinct from Builder's avoid_model), NEVER custom_api_9router!
        res = engine._invoke_agent_role(
            mission=mission,
            agent=critic_agent,
            prompt="Run Playwright visual diff",
            stage="Verify live",
            readonly=True,
            requires_local_tools=True,
            iteration_number=1,
            avoid_model="gemini-4-neon-high",
        )
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["gateway"], "agy_local")
        self.assertNotEqual(res["model"], "gemini-4-neon-high")
        self.assertTrue(all(gw != "custom_api_9router" for gw, _ in calls), calls)

        # 3. Intermediate round (<90%) where prod build is intentionally deferred (`not_run`):
        # G3_build stays `failed` in acceptance_report, but `gaps` must NOT be polluted by `status=not_run`!
        ws = Path(mission["workspace_path"])
        (ws / "package.json").write_text('{"name":"demo","scripts":{"build":"echo ok"}}', encoding="utf-8")
        (ws / "node_modules").mkdir(exist_ok=True)
        (ws / "src" / "app").mkdir(parents=True, exist_ok=True)
        (ws / "src" / "app" / "page.tsx").write_text("export default function Page(){return <main>ok</main>}\n", encoding="utf-8")
        (ws / "src" / "app" / "icon.svg").write_text("<svg/>", encoding="utf-8")

        def _mid_round_gw(**kwargs):
            role = kwargs.get("role_key") or ""
            ro = kwargs.get("readonly", False)
            prompt = kwargs.get("prompt") or ""
            if role == "ceo" and "custom_roles" in prompt:
                return {"ok": True, "reply": '```json\n{"ceo_brief": "OK", "custom_roles": []}\n```', "usage": {"total_tokens": 10}}
            if role == "team_lead" and "architecture_summary" in prompt and "biểu quyết" not in prompt:
                return {"ok": True, "reply": '```json\n{"architecture_summary": "OK"}\n```', "usage": {"total_tokens": 10}}
            if not ro:
                return {"ok": True, "reply": '```json\n{"work_summary": "Built dashboard", "implemented_obligations": []}\n```', "usage": {"total_tokens": 10}}
            if "functional_parity_pct" in prompt and "biểu quyết" not in prompt:
                return {
                    "ok": True,
                    "reply": json.dumps({
                        "functional_parity_pct": 85.0,
                        "ux_parity_pct": 82.0,
                        "rea_coverage_pct": 80.0,
                        "visual_parity_desktop": 86.0,
                        "visual_parity_mobile": 84.0,
                        "e2e_passed": 5,
                        "e2e_total": 5,
                        "blocking_defects": [],
                        "gaps": ["Refine spacing on hero section"],
                    }),
                    "usage": {"total_tokens": 10},
                }
            return {"ok": True, "reply": '```json\n{"vote": "approve", "confidence_pct": 90, "rationale": "Good progress"}\n```', "usage": {"total_tokens": 10}}

        eng2 = MissionEngine(
            self.db,
            self.guard,
            self.gov,
            sf_root=self.tmp_root,
            gateway_executor=_mid_round_gw,
            http_probe=lambda url: {"ok": True, "status_code": 200, "final_url": url, "html": "<html><title>Demo</title><body>hi</body></html>", "error": ""},
            run_external_tools=False,
        )
        m2 = eng2.create_mission(target_url="https://mid-round.example/", title="G3 Guard Test", auto_start=False)
        mid2 = m2["mission"]["id"]
        ws2 = Path(m2["mission"]["workspace_path"])
        (ws2 / "package.json").write_text('{"name":"demo","scripts":{"build":"echo ok"}}', encoding="utf-8")
        (ws2 / "node_modules").mkdir(exist_ok=True)
        (ws2 / "src" / "app").mkdir(parents=True, exist_ok=True)
        (ws2 / "src" / "app" / "page.tsx").write_text("export default function Page(){return <main>ok</main>}\n", encoding="utf-8")
        (ws2 / "src" / "app" / "icon.svg").write_text("<svg/>", encoding="utf-8")
        eng2.execute_cycle(mid2, force_resource=True)  # P2 discovery
        eng2.execute_cycle(mid2, force_resource=True)  # P3 org
        eng2.execute_cycle(mid2, force_resource=True)  # P4 spec
        eng2.execute_cycle(mid2, force_resource=True)  # P5 build_loop iter #1
        det2 = eng2.get_mission_detail(mid2)
        assert det2 is not None
        summary2 = det2["mission"]["summary"]
        top_gaps2 = summary2.get("top_gaps") or []
        self.assertFalse(
            any("[G3 Build]" in g and "status=not_run" in g for g in top_gaps2),
            f"Deferred G3 not_run polluted top_gaps: {top_gaps2}",
        )
        acc2 = (summary2.get("acceptance_report") or {}).get("acceptance") or {}
        self.assertEqual((acc2.get("gates") or {}).get("G3_build", {}).get("status"), "failed")
        self.assertFalse(acc2.get("completed_100"))


class TestZombieLiveTurnAndEpermRecovery(unittest.TestCase):
    """Regression suite for 3h+ zombie Active Runs entries caused by WD_BLACK EPERM & live-turn leaks."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="sf_zombie_turn_", dir=wd_temp_root())
        self.tmp_root = Path(self._tmp.name)
        (self.tmp_root / "projects" / "products").mkdir(parents=True, exist_ok=True)
        (self.tmp_root / "shared" / "templates" / "web-app").mkdir(parents=True, exist_ok=True)
        self.guard = _make_test_guard(self.tmp_root / "state")
        self.db = ControlPlaneDB(self.guard)
        self.db.initialize()
        _seed_verified_gateways(self.db, ["codex_local", "agy_local"])
        self.gov = ResourceGovernor(
            self.db,
            self.guard,
            host_probe=lambda: {
                "ram_available_mb": 12288,
                "swap_used_mb": 0,
                "cpu_load_1m": 1.0,
                "wd_black_free_gb": 1200.0,
                "internal_ssd_free_gb": 80.0,
                "heavy_workloads": [],
            },
        )

    def tearDown(self) -> None:
        try:
            self.db.close_all_connections()
        finally:
            self._tmp.cleanup()

    def _create_bootstrapped_mission(self, engine: MissionEngine) -> tuple[dict, list[dict]]:
        created = engine.create_mission(
            target_url="https://zombie-guard.example/",
            title="Zombie Guard Demo",
            auto_start=False,
        )
        mid = created["mission"]["id"]
        engine.execute_cycle(mid, force_resource=True)  # discovery
        engine.execute_cycle(mid, force_resource=True)  # org_bootstrap
        det = engine.get_mission_detail(mid)
        assert det is not None
        return det["mission"], det["agents"]

    def test_01_set_agent_status_eperm_does_not_leak_live_turn_or_poison_cooldowns(self) -> None:
        calls: list[tuple[str, str]] = []

        def _gw(**kwargs):
            role = kwargs.get("role_key") or ""
            prompt = kwargs.get("prompt") or ""
            if role == "ceo" and "custom_roles" in prompt:
                return {"ok": True, "reply": '```json\n{"ceo_brief": "OK", "custom_roles": []}\n```', "usage": {"total_tokens": 10}}
            calls.append((str(kwargs.get("adapter_id") or ""), str(kwargs.get("model") or "")))
            return {"ok": True, "reply": "{}", "usage": {"total_tokens": 1}}

        engine = MissionEngine(
            self.db,
            self.guard,
            self.gov,
            sf_root=self.tmp_root,
            gateway_executor=_gw,
            http_probe=lambda url: {"ok": True, "status_code": 200, "final_url": url, "html": "<html><title>Demo</title></html>", "error": ""},
            run_external_tools=False,
        )
        mission, agents = self._create_bootstrapped_mission(engine)
        critic = next(a for a in agents if a["role_key"] == "ux_parity_critic")

        # Reproduce exact macOS EPERM failure inside `_set_agent_status` right after `_register_live_turn`
        with mock.patch.object(
            engine,
            "_set_agent_status",
            side_effect=PermissionError(1, "Operation not permitted", "/Volumes/WD_BLACK/System/SoftwareFactory/factory.db"),
        ):
            res = engine._invoke_agent_role(
                mission=mission,
                agent=critic,
                prompt="Kiểm chứng ĐỘC LẬP Vòng #170",
                stage="Vòng #170 · Critic đang đối chiếu 99%",
                readonly=True,
                requires_local_tools=True,
                iteration_number=170,
            )

        self.assertFalse(res["ok"])
        self.assertTrue(res.get("resource_busy"), res)
        self.assertTrue(res.get("host_storage_error"), res)
        self.assertEqual(calls, [], "Host EPERM must abort immediately without burning failover calls")
        self.assertEqual(engine.list_live_runs(), [], "Live turn leaked after _set_agent_status raised EPERM!")
        self.assertEqual(engine.active_live_turn_count(), 0)
        self.assertEqual(engine.active_in_flight_count(), 0)
        qstatus = engine.gateway_quota_status()
        self.assertEqual(qstatus["cooled_models"], [], f"Host EPERM poisoned model cooldowns: {qstatus}")
        self.assertEqual(qstatus["cooled_gateways"], [], f"Host EPERM poisoned gateway cooldowns: {qstatus}")

    def test_02_dead_thread_zombie_turns_auto_reaped_and_stale_cancel_keeps_mission_running(self) -> None:
        import threading

        engine = MissionEngine(
            self.db,
            self.guard,
            self.gov,
            sf_root=self.tmp_root,
            gateway_executor=lambda **kw: {"ok": True, "reply": '```json\n{"ceo_brief":"OK","custom_roles":[]}\n```', "usage": {"total_tokens": 5}},
            http_probe=lambda url: {"ok": True, "status_code": 200, "final_url": url, "html": "<html><title>Demo</title></html>", "error": ""},
            run_external_tools=False,
        )
        mission, _ = self._create_bootstrapped_mission(engine)
        mid = mission["id"]

        # Simulate a leaked live turn whose owning thread has already terminated
        leaked_ids: list[str] = []

        def _spawn_and_leak() -> None:
            tid = engine._register_live_turn(
                mission=mission,
                agent_role="ux_parity_critic",
                agent_display_name="Visual & 99% UX Parity Critic",
                adapter_id="agy_local",
                model="gemini-4-neon-high",
                stage="Vòng #170 · stale zombie turn",
                prompt_preview="Kiểm chứng ĐỘC LẬP Vòng #170",
                iteration_number=170,
            )
            leaked_ids.append(tid)

        t1 = threading.Thread(target=_spawn_and_leak)
        t1.start()
        t1.join()
        self.assertEqual(len(leaked_ids), 1)

        # Clicking Stop ("Dừng") on a dead-thread zombie clears it WITHOUT pausing the active mission
        cancel_res = engine.cancel_live_run(leaked_ids[0])
        self.assertIsNotNone(cancel_res)
        assert cancel_res is not None
        self.assertEqual(cancel_res["status"], "cleared_stale")
        det_after_cancel = engine.get_mission_detail(mid)
        assert det_after_cancel is not None
        self.assertEqual(det_after_cancel["mission"]["status"], "running")

        # Second leaked dead-thread turn is automatically reaped by list_live_runs() and active_in_flight_count()
        t2 = threading.Thread(target=_spawn_and_leak)
        t2.start()
        t2.join()
        self.assertEqual(len(engine._live_turns), 1)
        self.assertEqual(engine.list_live_runs(), [])
        self.assertEqual(engine.active_live_turn_count(), 0)
        self.assertEqual(engine.active_in_flight_count(), 0)
        self.assertEqual(len(engine._live_turns), 0)

    def test_03_append_run_eperm_does_not_crash_execute_prompt(self) -> None:
        import cli_adapters

        sample = {
            "id": "run-eperm-test",
            "timestamp": "2026-12-13 20:28:24",
            "adapter_id": "agy_local",
            "ok": True,
            "reply": "ok",
        }
        with mock.patch.object(
            cli_adapters,
            "_atomic_write_secret_text",
            side_effect=PermissionError(1, "Operation not permitted", "ai-cli-runs.json"),
        ):
            # Must not raise PermissionError and discard a completed CLI result
            cli_adapters._append_run(sample)

    def test_04_stale_verifying_iteration_auto_closed_and_prev_gaps_preserved(self) -> None:
        captured_build_prompts: list[str] = []

        def _gw(**kwargs):
            role = kwargs.get("role_key") or ""
            ro = kwargs.get("readonly", False)
            prompt = kwargs.get("prompt") or ""
            if role == "ceo" and "custom_roles" in prompt:
                return {"ok": True, "reply": '```json\n{"ceo_brief": "OK", "custom_roles": []}\n```', "usage": {"total_tokens": 10}}
            if role == "team_lead" and "architecture_summary" in prompt and "biểu quyết" not in prompt:
                return {"ok": True, "reply": '```json\n{"architecture_summary": "OK"}\n```', "usage": {"total_tokens": 10}}
            if not ro:
                captured_build_prompts.append(prompt)
                return {"ok": True, "reply": '```json\n{"work_summary": "Fixed real gap", "implemented_obligations": []}\n```', "usage": {"total_tokens": 10}}
            if "functional_parity_pct" in prompt and "biểu quyết" not in prompt:
                return {
                    "ok": True,
                    "reply": json.dumps({
                        "functional_parity_pct": 92.0,
                        "ux_parity_pct": 91.0,
                        "rea_coverage_pct": 95.0,
                        "visual_parity_desktop": 92.0,
                        "visual_parity_mobile": 91.0,
                        "e2e_passed": 10,
                        "e2e_total": 10,
                        "blocking_defects": [],
                        "gaps": ["Keep polishing header shadow"],
                    }),
                    "usage": {"total_tokens": 10},
                }
            return {"ok": True, "reply": '```json\n{"vote": "approve", "confidence_pct": 95, "rationale": "LGTM"}\n```', "usage": {"total_tokens": 10}}

        engine = MissionEngine(
            self.db,
            self.guard,
            self.gov,
            sf_root=self.tmp_root,
            gateway_executor=_gw,
            http_probe=lambda url: {"ok": True, "status_code": 200, "final_url": url, "html": "<html><title>Demo</title></html>", "error": ""},
            run_external_tools=False,
        )
        mission, _ = self._create_bootstrapped_mission(engine)
        mid = mission["id"]
        engine.execute_cycle(mid, force_resource=True)  # architecture_spec -> build_loop

        # Seed iteration #1 (approved with real gap) + orphaned crashed iteration #2 (verifying, empty gaps)
        with self.db.transaction() as conn:
            conn.execute(
                """
                INSERT INTO mission_iterations(
                    id, mission_id, iteration_number, phase, objective, status,
                    work_summary, gaps_json, started_at, completed_at
                ) VALUES (?, ?, 1, 'build_loop', 'Iter 1', 'approved', 'Done', ?, '2026-12-13T10:00:00Z', '2026-12-13T10:10:00Z')
                """,
                ("mit_prev_ok", mid, json.dumps(["CRITICAL_REAL_GAP_FROM_ITER_1"])),
            )
            conn.execute(
                """
                INSERT INTO mission_iterations(
                    id, mission_id, iteration_number, phase, objective, status,
                    work_summary, gaps_json, started_at, completed_at
                ) VALUES (?, ?, 2, 'build_loop', 'Iter 2', 'verifying', 'Crashed mid critic', '[]', '2026-12-13T11:00:00Z', NULL)
                """,
                ("mit_crashed_verifying", mid),
            )
            conn.execute("UPDATE missions SET iteration_count = 2 WHERE id = ?", (mid,))

        # Run iteration #3
        res = engine.execute_cycle(mid, force_resource=True)
        self.assertTrue(res.get("ok"), res)

        # Orphaned iteration #2 must now be finalized as 'failed' with completed_at populated
        with self.db.connection() as conn:
            row2 = conn.execute(
                "SELECT status, completed_at, work_summary FROM mission_iterations WHERE id = ?",
                ("mit_crashed_verifying",),
            ).fetchone()
        self.assertIsNotNone(row2)
        self.assertEqual(row2["status"], "failed")
        self.assertIsNotNone(row2["completed_at"])
        self.assertIn("Interrupted before completion", row2["work_summary"])

        # Iteration #3's Builder prompt must have preserved CRITICAL_REAL_GAP_FROM_ITER_1
        self.assertTrue(captured_build_prompts)
        self.assertIn("CRITICAL_REAL_GAP_FROM_ITER_1", captured_build_prompts[-1])

    def test_05_deploy_parties_count_reaps_dead_mission_turns(self) -> None:
        import threading
        from control_plane.autonomous_director import FactoryMetaDirector
        from control_plane.worktree_manager import WorktreeManager

        engine = MissionEngine(
            self.db,
            self.guard,
            self.gov,
            sf_root=self.tmp_root,
            gateway_executor=lambda **kw: {"ok": True, "reply": '```json\n{"ceo_brief":"OK","custom_roles":[]}\n```', "usage": {"total_tokens": 5}},
            http_probe=lambda url: {"ok": True, "status_code": 200, "final_url": url, "html": "<html><title>Demo</title></html>", "error": ""},
            run_external_tools=False,
        )
        mission, _ = self._create_bootstrapped_mission(engine)

        def _leak() -> None:
            engine._register_live_turn(
                mission=mission,
                agent_role="ux_parity_critic",
                agent_display_name="Critic",
                adapter_id="agy_local",
                model="gemini-4-hydrogen-high",
                stage="stale",
                prompt_preview="stale",
                iteration_number=173,
            )

        t = threading.Thread(target=_leak)
        t.start()
        t.join()

        director = FactoryMetaDirector(
            self.db,
            self.guard,
            self.gov,
            WorktreeManager(self.guard),
            mission_engine=engine,
            sf_root=self.tmp_root,
        )
        director._deploy_fn = lambda: {"ok": True}
        parties = director._collect_active_deploy_parties()
        self.assertEqual(parties["mission_engine"], 0, parties)


class TestMissionPreviewDeployReliability(unittest.TestCase):
    """Regression suite for preview port drift, cloudflared ingress sync, public 502 checks & summary.deployment preservation."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(
            prefix="sf_mission_deploy_rel_",
            dir=wd_temp_root(),
        )
        self.tmp_root = Path(self._tmp.name)
        (self.tmp_root / "projects" / "products").mkdir(parents=True, exist_ok=True)
        (self.tmp_root / "shared" / "templates" / "web-app").mkdir(parents=True, exist_ok=True)
        self.guard = _make_test_guard(self.tmp_root / "state")
        self.db = ControlPlaneDB(self.guard)
        self.db.initialize()
        _seed_verified_gateways(self.db, ["codex_local", "agy_local"])
        self.gov = ResourceGovernor(self.db, self.guard)

    def tearDown(self) -> None:
        try:
            self.db.close_all_connections()
        finally:
            self._tmp.cleanup()

    def _create_mission_with_pkg(self, engine: MissionEngine) -> tuple[str, Path]:
        res = engine.create_mission(target_url="https://example.org", title="Marketing App", auto_start=False)
        mid = res["mission"]["id"]
        ws = Path(res["mission"]["workspace_path"])
        (ws / "package.json").write_text('{"name":"demo","scripts":{"build":"echo ok"}}', encoding="utf-8")
        return mid, ws

    def test_01_cloudflared_ingress_parse_and_upsert_port_sync(self) -> None:
        raw_yml = (
            "tunnel: 2fa4639a-d9e8-4c8d-8984-20c23b6af1cd\n"
            "protocol: http2\n\n"
            "ingress:\n"
            "  - hostname: api.mexxai.com\n"
            "    service: http://localhost:20128\n"
            "  - hostname: rub.mexxai.com\n"
            "    service: http://127.0.0.1:3220  \n"
            "    originRequest:\n"
            "      connectTimeout: 5s\n"
            "  - hostname: my-marketing.mexxai.com\n"
            "    service: http://127.0.0.1:3249\n"
            "  - hostname: marketing.mexxai.com\n"
            "    service: http://127.0.0.1:3241\n\n"
            "  - service: http_status:404\n"
        )
        ports = MissionEngine._parse_cloudflared_ingress_ports(raw_yml)
        self.assertEqual(ports["api.mexxai.com"], 20128)
        self.assertEqual(ports["rub.mexxai.com"], 3220)
        self.assertEqual(ports["my-marketing.mexxai.com"], 3249)
        self.assertEqual(ports["marketing.mexxai.com"], 3241)

        # Drift update: marketing.mexxai.com 3241 -> 3242 (must NOT touch my-marketing or originRequest)
        updated, action = MissionEngine._upsert_cloudflared_ingress(raw_yml, "marketing.mexxai.com", 3242)
        self.assertEqual(action, "updated")
        updated_ports = MissionEngine._parse_cloudflared_ingress_ports(updated)
        self.assertEqual(updated_ports["marketing.mexxai.com"], 3242)
        self.assertEqual(updated_ports["my-marketing.mexxai.com"], 3249)
        self.assertIn("connectTimeout: 5s", updated)

        # Idempotent unchanged check
        same, action2 = MissionEngine._upsert_cloudflared_ingress(updated, "marketing.mexxai.com", 3242)
        self.assertEqual(action2, "unchanged")
        self.assertEqual(same, updated)

        # Add brand new hostname before catch-all
        added, action3 = MissionEngine._upsert_cloudflared_ingress(updated, "fresh.mexxai.com", 3243)
        self.assertEqual(action3, "added")
        added_ports = MissionEngine._parse_cloudflared_ingress_ports(added)
        self.assertEqual(added_ports["fresh.mexxai.com"], 3243)
        self.assertLess(added.index("hostname: fresh.mexxai.com"), added.index("http_status:404"))

    def test_02_pick_free_preview_port_reuses_own_hostname_port(self) -> None:
        cfg = self.tmp_root / "config.yml"
        cfg.write_text(
            "tunnel: test-id\ningress:\n"
            "  - hostname: trade.mexxai.com\n"
            "    service: http://127.0.0.1:3291\n"
            "  - hostname: marketing.mexxai.com\n"
            "    service: http://127.0.0.1:3292\n"
            "  - service: http_status:404\n",
            encoding="utf-8",
        )
        # Reuses its own port 3292 instead of skipping it and drifting!
        own = MissionEngine._pick_free_preview_port(cloudflared_cfg_path=cfg, hostname="marketing.mexxai.com")
        self.assertEqual(own, 3292)

        # A different hostname must NOT take 3291 or 3292
        other = MissionEngine._pick_free_preview_port(cloudflared_cfg_path=cfg, hostname="other.mexxai.com")
        self.assertNotIn(other, {3291, 3292})

    def test_03_deploy_updates_stale_tunnel_port_and_flags_public_502(self) -> None:
        engine = MissionEngine(
            self.db,
            self.guard,
            self.gov,
            sf_root=self.tmp_root,
            http_probe=lambda url: {"ok": True, "status_code": 200, "final_url": url, "html": "<html><title>M</title></html>", "error": ""},
            run_external_tools=False,
        )
        mid, ws = self._create_mission_with_pkg(engine)
        fake_home = self.tmp_root / "fake_home"
        cf_dir = fake_home / ".cloudflared"
        cf_dir.mkdir(parents=True, exist_ok=True)
        cf_cfg = cf_dir / "config.yml"
        cf_cfg.write_text(
            "tunnel: 2fa4639a-d9e8-4c8d-8984-20c23b6af1cd\n"
            "ingress:\n"
            "  - hostname: trade.mexxai.com\n"
            "    service: http://127.0.0.1:3240\n"
            "  - hostname: marketing.mexxai.com\n"
            "    service: http://127.0.0.1:3241\n\n"
            "  - service: http_status:404\n",
            encoding="utf-8",
        )
        fake_cf_bin = self.tmp_root / "cloudflared"
        fake_cf_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        fake_cf_bin.chmod(0o755)

        # Seed existing deployment at drifted port 3242 (reproducing the exact production mismatch!)
        engine._update_mission(
            mid,
            summary_json={
                "deployment": {
                    "url": "https://marketing.mexxai.com",
                    "local_url": "http://127.0.0.1:3242",
                    "subdomain": "marketing",
                    "port": 3242,
                    "deployed_at": "2026-12-14T10:00:00Z",
                }
            },
        )
        # Seed commercial:live_preview_and_smoke obligation to verify it is only verified when truly healthy
        with self.db.transaction() as conn:
            conn.execute(
                """
                INSERT INTO mission_obligations(
                    id, mission_id, obligation_key, category, title, status, parity_score_pct, updated_at
                ) VALUES ('mobl_live_smoke', ?, 'commercial:live_preview_and_smoke', 'commercial', 'Live Preview', 'discovered', 0.0, ?)
                """,
                (mid, utc_now_iso()),
            )

        called_cmds: list[list[str]] = []

        def _fake_subproc(cmd, *args, **kwargs):
            cmd_list = [str(c) for c in cmd]
            called_cmds.append(cmd_list)
            # launchctl print should report not loaded so bootout loop exits immediately
            if len(cmd_list) >= 2 and cmd_list[0] == "launchctl" and cmd_list[1] == "print":
                return mock.Mock(returncode=1, stdout="", stderr="")
            return mock.Mock(returncode=0, stdout="OK\n", stderr="")

        # Case A: Public 502 while local 3242 is healthy -> MUST sync config.yml to 3242 AND report healthy=False!
        def _probe_502(base_url: str, **kwargs):
            if base_url.startswith("http://127.0.0.1:3242"):
                return True, 200, ""
            return False, 502, f"HTTP 502 from {base_url}/"

        with (
            mock.patch.dict(os.environ, {"SF_ALLOW_PUBLIC_TUNNEL_MUTATION": "1"}),
            mock.patch.object(Path, "home", return_value=fake_home),
            mock.patch("control_plane.mission_engine.shutil.which", side_effect=lambda name: str(fake_cf_bin) if name == "cloudflared" else f"/usr/bin/{name}"),
            mock.patch("control_plane.mission_engine.subprocess.run", side_effect=_fake_subproc),
            mock.patch("control_plane.mission_engine.time.sleep", return_value=None),
            mock.patch("control_plane.mission_engine._sync_project_governance", return_value=None),
            mock.patch.object(MissionEngine, "_auto_commit_milestone", return_value=""),
            mock.patch.object(MissionEngine, "_probe_http_healthy", side_effect=_probe_502),
        ):
            res_502 = engine.deploy_mission_preview(mid, subdomain="marketing", attach_mexxai_tunnel=True, dry_run=False)

        dep_502 = res_502["deployment"]
        self.assertEqual(dep_502["port"], 3242)
        self.assertEqual(dep_502["tunnel_action"], "updated")
        self.assertTrue(dep_502["tunnel_port_synced"])
        self.assertTrue(dep_502["local_healthy"])
        self.assertFalse(dep_502["public_healthy"])
        self.assertEqual(dep_502["public_status_code"], 502)
        self.assertFalse(dep_502["healthy"])
        self.assertIn("502", dep_502["health_error"])
        # config.yml must now map marketing.mexxai.com -> 3242 and cloudflared must have been validated + kickstarted
        synced_ports = MissionEngine._parse_cloudflared_ingress_ports(cf_cfg.read_text(encoding="utf-8"))
        self.assertEqual(synced_ports["marketing.mexxai.com"], 3242)
        self.assertTrue(any("validate" in c for c in called_cmds), called_cmds)
        self.assertTrue(any("com.cloudflare.cloudflared.mexxai" in " ".join(c) for c in called_cmds), called_cmds)
        # Obligation must NOT be marked verified when public URL returned 502
        with self.db.connection() as conn:
            ob_status = conn.execute(
                "SELECT status FROM mission_obligations WHERE mission_id = ? AND obligation_key = 'commercial:live_preview_and_smoke'",
                (mid,),
            ).fetchone()["status"]
        self.assertEqual(ob_status, "discovered")

        # Case B: Public URL returns 200 -> healthy=True, tunnel_action="unchanged", obligation verified!
        called_cmds.clear()

        def _probe_200(base_url: str, **kwargs):
            return True, 200, ""

        with (
            mock.patch.dict(os.environ, {"SF_ALLOW_PUBLIC_TUNNEL_MUTATION": "1"}),
            mock.patch.object(Path, "home", return_value=fake_home),
            mock.patch("control_plane.mission_engine.shutil.which", side_effect=lambda name: str(fake_cf_bin) if name == "cloudflared" else f"/usr/bin/{name}"),
            mock.patch("control_plane.mission_engine.subprocess.run", side_effect=_fake_subproc),
            mock.patch("control_plane.mission_engine.time.sleep", return_value=None),
            mock.patch("control_plane.mission_engine._sync_project_governance", return_value=None),
            mock.patch.object(MissionEngine, "_auto_commit_milestone", return_value=""),
            mock.patch.object(MissionEngine, "_probe_http_healthy", side_effect=_probe_200),
        ):
            res_200 = engine.deploy_mission_preview(mid, subdomain="marketing", attach_mexxai_tunnel=True, dry_run=False)

        dep_200 = res_200["deployment"]
        self.assertTrue(dep_200["healthy"])
        self.assertTrue(dep_200["public_healthy"])
        self.assertEqual(dep_200["tunnel_action"], "unchanged")
        self.assertEqual(dep_200["health_error"], "")
        with self.db.connection() as conn:
            ob_status2 = conn.execute(
                "SELECT status FROM mission_obligations WHERE mission_id = ? AND obligation_key = 'commercial:live_preview_and_smoke'",
                (mid,),
            ).fetchone()["status"]
        self.assertEqual(ob_status2, "verified")

    def test_04_stale_summary_write_preserves_concurrent_deployment(self) -> None:
        engine = MissionEngine(
            self.db,
            self.guard,
            self.gov,
            sf_root=self.tmp_root,
            http_probe=lambda url: {"ok": True, "status_code": 200, "final_url": url, "html": "<html><title>M</title></html>", "error": ""},
            run_external_tools=False,
        )
        mid, _ = self._create_mission_with_pkg(engine)

        # Snapshot taken at start of long-running iteration (no deployment yet)
        stale_summary = dict((engine.get_mission_detail(mid)["mission"].get("summary") or {}))
        self.assertNotIn("deployment", stale_summary)

        # Concurrent real deploy writes summary.deployment (dry_run is pure simulation and must not mutate DB)
        fake_home = self.tmp_root / "fake_home_stale"
        fake_home.mkdir(parents=True, exist_ok=True)

        def _fake_subproc_ok(cmd, *args, **kwargs):
            cmd_list = [str(c) for c in cmd]
            if len(cmd_list) >= 2 and cmd_list[0] == "launchctl" and cmd_list[1] == "print":
                return mock.Mock(returncode=1, stdout="", stderr="")
            return mock.Mock(returncode=0, stdout="OK\n", stderr="")

        with (
            mock.patch.dict(os.environ, {"SF_ALLOW_PUBLIC_TUNNEL_MUTATION": "1"}),
            mock.patch.object(Path, "home", return_value=fake_home),
            mock.patch.object(MissionEngine, "_pick_free_preview_port", return_value=3242),
            mock.patch("control_plane.mission_engine.subprocess.run", side_effect=_fake_subproc_ok),
            mock.patch("control_plane.mission_engine.time.sleep", return_value=None),
            mock.patch("control_plane.mission_engine._sync_project_governance", return_value=None),
            mock.patch.object(MissionEngine, "_auto_commit_milestone", return_value=""),
            mock.patch.object(MissionEngine, "_probe_http_healthy", return_value=(True, 200, "")),
        ):
            dep_res = engine.deploy_mission_preview(mid, subdomain="marketing", port=3242, attach_mexxai_tunnel=False, dry_run=False)
        newer_dep = dep_res["deployment"]
        self.assertEqual(newer_dep["port"], 3242)

        # Long-running iteration finishes and writes stale_summary (missing deployment)
        stale_summary["latest_iteration"] = 6
        engine._update_mission(mid, summary_json=stale_summary)
        after1 = engine.get_mission_detail(mid)["mission"]["summary"]
        self.assertEqual(after1["latest_iteration"], 6)
        self.assertEqual(after1["deployment"]["port"], 3242)

        # Even if a stale snapshot carries an OLDER deployment timestamp, newer deployment must win
        engine._update_mission(
            mid,
            summary_json={
                "latest_iteration": 7,
                "deployment": {
                    "url": "https://marketing.mexxai.com",
                    "port": 3241,
                    "subdomain": "marketing",
                    "deployed_at": "2020-01-01T00:00:00Z",
                },
            },
        )
        after2 = engine.get_mission_detail(mid)["mission"]["summary"]
        self.assertEqual(after2["latest_iteration"], 7)
        self.assertEqual(after2["deployment"]["port"], 3242)
        self.assertEqual(engine._get_live_deployment(mid)["port"], 3242)

    def test_05_deploy_reuses_config_port_when_dep_missing_and_rolls_back_on_validate_fail(self) -> None:
        engine = MissionEngine(
            self.db,
            self.guard,
            self.gov,
            sf_root=self.tmp_root,
            http_probe=lambda url: {"ok": True, "status_code": 200, "final_url": url, "html": "<html><title>M</title></html>", "error": ""},
            run_external_tools=False,
        )
        mid, _ = self._create_mission_with_pkg(engine)
        fake_home = self.tmp_root / "fake_home_rb"
        cf_dir = fake_home / ".cloudflared"
        cf_dir.mkdir(parents=True, exist_ok=True)
        cf_cfg = cf_dir / "config.yml"
        original_yml = (
            "tunnel: 2fa4639a-d9e8-4c8d-8984-20c23b6af1cd\n"
            "ingress:\n"
            "  - hostname: marketing.mexxai.com\n"
            "    service: http://127.0.0.1:3241\n"
            "  - service: http_status:404\n"
        )
        cf_cfg.write_text(original_yml, encoding="utf-8")
        fake_cf_bin = self.tmp_root / "cloudflared_rb"
        fake_cf_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        fake_cf_bin.chmod(0o755)

        # Case 1: summary.deployment is missing -> MUST reuse port 3241 from config.yml instead of drifting to 3242
        with (
            mock.patch.dict(os.environ, {"SF_ALLOW_PUBLIC_TUNNEL_MUTATION": "1"}),
            mock.patch.object(Path, "home", return_value=fake_home),
        ):
            dry = engine.deploy_mission_preview(mid, subdomain="marketing", attach_mexxai_tunnel=True, dry_run=True)
        self.assertEqual(dry["deployment"]["port"], 3241)

        # Case 2: Explicit port change to 3245 when `cloudflared ingress validate` fails -> MUST restore original_yml!
        def _fake_subproc_fail_validate(cmd, *args, **kwargs):
            cmd_list = [str(c) for c in cmd]
            if len(cmd_list) >= 2 and cmd_list[0] == "launchctl" and cmd_list[1] == "print":
                return mock.Mock(returncode=1, stdout="", stderr="")
            if "validate" in cmd_list:
                return mock.Mock(returncode=1, stdout="", stderr="invalid ingress rule")
            return mock.Mock(returncode=0, stdout="OK\n", stderr="")

        with (
            mock.patch.dict(os.environ, {"SF_ALLOW_PUBLIC_TUNNEL_MUTATION": "1"}),
            mock.patch.object(Path, "home", return_value=fake_home),
            mock.patch("control_plane.mission_engine.shutil.which", side_effect=lambda name: str(fake_cf_bin) if name == "cloudflared" else f"/usr/bin/{name}"),
            mock.patch("control_plane.mission_engine.subprocess.run", side_effect=_fake_subproc_fail_validate),
            mock.patch("control_plane.mission_engine.time.sleep", return_value=None),
            mock.patch.object(MissionEngine, "_probe_http_healthy", return_value=(True, 200, "")),
        ):
            with self.assertRaises(RuntimeError) as ctx:
                engine.deploy_mission_preview(mid, subdomain="marketing", port=3245, attach_mexxai_tunnel=True, dry_run=False)
        self.assertIn("cloudflared ingress validate failed", str(ctx.exception))
        self.assertEqual(cf_cfg.read_text(encoding="utf-8"), original_yml)

    def test_06_p0_tunnel_mutation_kill_switch_and_pure_dry_run(self) -> None:
        engine = MissionEngine(
            self.db,
            self.guard,
            self.gov,
            sf_root=self.tmp_root,
            http_probe=lambda url: {"ok": True, "status_code": 200, "final_url": url, "html": "<html><title>M</title></html>", "error": ""},
            run_external_tools=False,
        )
        mid, _ = self._create_mission_with_pkg(engine)
        fake_home = self.tmp_root / "fake_home_p0"
        cf_dir = fake_home / ".cloudflared"
        cf_dir.mkdir(parents=True, exist_ok=True)
        cf_cfg = cf_dir / "config.yml"
        original_yml = (
            "tunnel: 2fa4639a-d9e8-4c8d-8984-20c23b6af1cd\n"
            "ingress:\n"
            "  - hostname: trade.mexxai.com\n"
            "    service: http://127.0.0.1:3240\n"
            "  - hostname: marketing.mexxai.com\n"
            "    service: http://127.0.0.1:3241\n"
            "  - service: http_status:404\n"
        )
        cf_cfg.write_text(original_yml, encoding="utf-8")

        with self.db.transaction() as conn:
            conn.execute(
                """
                INSERT INTO mission_obligations(
                    id, mission_id, obligation_key, category, title, status, parity_score_pct, updated_at
                ) VALUES ('mobl_p0_dry', ?, 'commercial:live_preview_and_smoke', 'commercial', 'Live Preview', 'discovered', 0.0, ?)
                """,
                (mid, utc_now_iso()),
            )

        clean_env = {k: v for k, v in os.environ.items() if k != "SF_ALLOW_PUBLIC_TUNNEL_MUTATION"}
        called_cmds: list[list[str]] = []

        def _fake_subproc_p0(cmd, *args, **kwargs):
            cmd_list = [str(c) for c in cmd]
            called_cmds.append(cmd_list)
            if len(cmd_list) >= 2 and cmd_list[0] == "launchctl" and cmd_list[1] == "print":
                return mock.Mock(returncode=1, stdout="", stderr="")
            return mock.Mock(returncode=0, stdout="OK\n", stderr="")

        with (
            mock.patch.dict(os.environ, clean_env, clear=True),
            mock.patch.object(Path, "home", return_value=fake_home),
            mock.patch("control_plane.mission_engine.subprocess.run", side_effect=_fake_subproc_p0),
            mock.patch("control_plane.mission_engine.time.sleep", return_value=None),
            mock.patch("control_plane.mission_engine._sync_project_governance", return_value=None),
            mock.patch.object(MissionEngine, "_auto_commit_milestone", return_value=""),
            mock.patch.object(MissionEngine, "_probe_http_healthy", return_value=(True, 200, "")),
        ):
            # 1) Default unset env -> attach_mexxai_tunnel=True MUST be rejected without mutating config.yml or running subprocesses
            with self.assertRaises(ValueError) as ctx1:
                engine.deploy_mission_preview(mid, subdomain="marketing", attach_mexxai_tunnel=True, dry_run=False)
            self.assertIn("SF_ALLOW_PUBLIC_TUNNEL_MUTATION=0", str(ctx1.exception))
            self.assertEqual(cf_cfg.read_text(encoding="utf-8"), original_yml)
            self.assertEqual(called_cmds, [])

            # 2) Explicit local deploy requesting a tunnel-owned port (3240) MUST be refused
            with self.assertRaises(ValueError) as ctx2:
                engine.deploy_mission_preview(mid, port=3240, attach_mexxai_tunnel=False, dry_run=False)
            self.assertIn("routed by Cloudflare Tunnel", str(ctx2.exception))
            self.assertEqual(called_cmds, [])

            # 3) Pure dry_run simulation on independent local port MUST NOT write summary.deployment, obligation, or deployment_live event
            dry = engine.deploy_mission_preview(mid, port=3399, attach_mexxai_tunnel=False, dry_run=True)
            self.assertTrue(dry["ok"])
            self.assertTrue(dry["dry_run"])
            self.assertEqual(dry["deployment"]["port"], 3399)
            self.assertEqual(dry["deployment"]["url"], "http://127.0.0.1:3399")
            detail_after_dry = engine.get_mission_detail(mid)
            self.assertNotIn("deployment", (detail_after_dry["mission"].get("summary") or {}))
            with self.db.connection() as conn:
                ob_status = conn.execute(
                    "SELECT status FROM mission_obligations WHERE id = 'mobl_p0_dry'"
                ).fetchone()["status"]
                dep_events = conn.execute(
                    "SELECT COUNT(*) AS c FROM mission_events WHERE mission_id = ? AND event_type = 'deployment_live'",
                    (mid,),
                ).fetchone()["c"]
            self.assertEqual(ob_status, "discovered")
            self.assertEqual(dep_events, 0)

            # 4) Independent local deploy on non-tunnel port MUST succeed without touching cloudflared
            local_res = engine.deploy_mission_preview(mid, port=3399, attach_mexxai_tunnel=False, dry_run=False)
            self.assertTrue(local_res["ok"])
            self.assertFalse(local_res["deployment"]["tunnel_attached"])
            self.assertEqual(local_res["deployment"]["url"], "http://127.0.0.1:3399")
            self.assertFalse(any("cloudflared" in " ".join(c) for c in called_cmds))
            self.assertEqual(cf_cfg.read_text(encoding="utf-8"), original_yml)
            called_cmds.clear()

            # 5) Seed an existing tunnel deployment -> auto-redeploy inheriting tunnel_attached=True MUST fail closed & preserve existing deployment
            existing = {
                "url": "https://marketing.mexxai.com",
                "local_url": "http://127.0.0.1:3241",
                "subdomain": "marketing",
                "port": 3241,
                "tunnel_attached": True,
                "deployed_at": "2099-01-01T00:00:00Z",
            }
            engine._update_mission(mid, summary_json={"deployment": existing})
            with self.assertRaises(ValueError):
                engine.deploy_mission_preview(mid, subdomain="marketing", port=3241, attach_mexxai_tunnel=True, dry_run=False)
            # Local deploy without explicit port also MUST NOT overwrite existing tunnel-owned port 3241
            with self.assertRaises(ValueError):
                engine.deploy_mission_preview(mid, attach_mexxai_tunnel=False, dry_run=False)
            self.assertEqual(called_cmds, [])
            self.assertEqual(engine.get_mission_detail(mid)["mission"]["summary"]["deployment"]["port"], 3241)
            self.assertEqual(cf_cfg.read_text(encoding="utf-8"), original_yml)


if __name__ == "__main__":
    unittest.main()
