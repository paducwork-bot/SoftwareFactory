#!/usr/bin/env python3
"""Regression tests for Unified Dashboard + Agent Chat & Pinned SoftwareFactory (`factory`) Project."""

from __future__ import annotations

import json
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
from control_plane.context_compiler import ContextCompiler  # noqa: E402
from control_plane.runtime import ControlPlaneRuntime  # noqa: E402
from test_control_plane_cp1 import _make_test_guard  # noqa: E402
from test_control_plane_phase4 import _dispatch_handler  # noqa: E402


class TestUnifiedDashboardAndFactoryProject(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="sf_unified_dash_")
        self.vol = Path(self._tmp.name) / "WD_BLACK"
        self.vol.mkdir()
        self.guard = _make_test_guard(self.vol)
        self.cp = ControlPlaneRuntime(sf_root=SF_ROOT, storage_guard=self.guard, use_sandbox=False)
        self.cp.compiler.status_provider = lambda slug: dash_server.build_live_status_context_markdown(
            cp=self.cp, project_slug=slug
        )
        self.cp.ensure_initialized()
        self.cp.db.upsert_adapter_capability(
            "codex_local",
            cli_version="0.159.2",
            binary_path="/opt/homebrew/bin/codex",
            supports_streaming=True,
            supports_cancellation=True,
            supports_native_resume=True,
            supports_readonly=True,
            supports_structured_out=True,
            supports_usage_metrics=True,
            verification_status="verified",
            production_enabled=True,
        )

    def tearDown(self) -> None:
        self.cp.shutdown()
        self._tmp.cleanup()

    def test_dashboard_totals_and_latest_verification_match_history(self) -> None:
        db = self.cp.db
        self.assertEqual(self.cp.kpi.run_totals(), {"all_runs_count": 0, "all_runs_tokens": 0})
        work = db.create_work_item(
            project_id="proj_factory", feature_id="feature", execution_profile="review", title="Review"
        )
        with db.transaction() as conn:
            conn.executemany(
                """INSERT INTO runs(id, work_item_id, project_id, feature_id, execution_profile,
                       adapter_id, execution_status, repo_root, execution_cwd, log_dir,
                       created_at, updated_at, input_tokens, output_tokens, total_tokens)
                   VALUES (?, ?, 'proj_factory', 'feature', 'review', 'codex_local', 'succeeded',
                           '.', '.', '.', ?, '0', ?, ?, ?)""",
                [(str(i), work["id"], str(i), *tokens) for i, tokens in enumerate(
                    [(2, 3, None), (None, 7, None), (4, 5, 0), (None, None, 11)]
                )],
            )
            conn.executemany(
                "INSERT INTO verification_results(id, run_id, created_at, score) VALUES (?, '2', ?, ?)",
                [("latest", "3", 99), ("older", "1", 40), ("middle", "2", 88)],
            )
        totals = self.cp.kpi.run_totals()
        self.assertEqual(totals, {"all_runs_count": 4, "all_runs_tokens": 23})
        full = self.cp.kpi.compute_summary()["totals"]
        self.assertEqual(totals, {key: full[key] for key in totals})
        rows = db.list_runs(project_id="proj_factory", feature_id="feature", execution_status="succeeded", limit=2)
        self.assertEqual([(r["id"], r["verification_score"]) for r in rows], [("3", None), ("2", 99)])
        self.assertEqual(db.list_runs(execution_status="failed"), [])

    def test_dashboard_counts_all_open_findings_but_only_loads_previews(self) -> None:
        with self.cp.db.transaction() as conn:
            conn.executemany(
                """INSERT INTO findings(id, project_id, trigger_source, category, severity,
                       evidence_json, fingerprint, created_at, last_seen_at, status)
                   VALUES (?, 'proj_factory', 'manual', 'test', 'low', '{}', ?, '0', ?, ?)""",
                [(str(i), str(i), str(i), "open" if i < 61 else "resolved") for i in range(65)],
            )

        class Handler(dash_server.DashboardHandler):
            _control_plane_override = self.cp

        with mock.patch.object(dash_server, "_load_auth_config", return_value=("", "")), \
             mock.patch.object(dash_server, "_get_factory_health_cached", return_value={}), \
             mock.patch.object(dash_server, "api_storage_summary", return_value={}), \
             mock.patch.object(self.cp.kpi, "compute_summary") as full_kpi, \
             mock.patch.object(self.cp.kaizen, "summary_stats") as kaizen, \
             mock.patch.object(self.cp.missions, "summary_stats") as missions:
            for path in ("/api/dashboard/summary", "/api/runs/active"):
                status, _, raw = _dispatch_handler(Handler, "GET", path)
                self.assertEqual(status, 200)
                payload = json.loads(raw)
                info = payload.get("control_plane", payload)
                self.assertTrue(info["ok"], info)
                self.assertEqual(info["open_findings_count"], 61)
                if path == "/api/dashboard/summary":
                    self.assertEqual(len(info["open_findings"]), 8)
            full_kpi.assert_not_called()
            kaizen.assert_not_called()
            missions.assert_not_called()

    def test_maintenance_reuses_manifest_and_continues_after_missing_checkout(self) -> None:
        with self.cp.db.transaction() as conn:
            conn.execute("UPDATE projects_ref SET status = 'paused' WHERE slug != 'factory'")
            for name in ("a-missing", "b-present", "c-present"):
                project = self.vol / name
                if name != "a-missing":
                    project.mkdir()
                conn.execute(
                    """INSERT INTO projects_ref(project_id, slug, display_name, canonical_path, status, updated_at)
                       VALUES (?, ?, ?, ?, 'active', '0')""", (name, name, name, str(project)),
                )
        with mock.patch.object(self.cp.observer, "manifest_projects", return_value={}) as load, \
             mock.patch.object(self.cp.governor, "evaluate", return_value={}):
            report = self.cp.routines.run_maintenance_cycle(include_retention=False, force=True)
            load.assert_called_once_with()
            missing, *others = report["projects"]
            self.assertEqual(missing["observe"]["reason"], "project_directory_missing")
            self.assertEqual(missing["dispatched_repairs"], [])
            self.assertEqual([r["observe"]["ok"] for r in others], [True, True])
            with self.assertRaises(FileNotFoundError):
                self.cp.routines.run_maintenance_cycle(project_slug="a-missing", include_retention=False, force=True)

    def test_01_factory_project_pinned_in_projects_ref_and_never_archived(self) -> None:
        rows = self.cp.db.sync_projects_from_manifest(SF_ROOT)
        by_slug = {r["slug"]: r for r in rows}
        self.assertIn("factory", by_slug)
        fac = by_slug["factory"]
        self.assertEqual(fac["project_id"], "proj_factory")
        self.assertEqual(fac["display_name"], "SoftwareFactory")
        self.assertEqual(fac["status"], "active")
        self.assertEqual(Path(fac["canonical_path"]).resolve(), SF_ROOT.resolve())
        self.assertIsNone(fac["archived_at"])

        # Re-sync must preserve factory without archiving
        rows2 = self.cp.db.sync_projects_from_manifest(SF_ROOT)
        fac2 = {r["slug"]: r for r in rows2}["factory"]
        self.assertEqual(fac2["project_id"], "proj_factory")
        self.assertEqual(fac2["status"], "active")

    def test_02_observer_and_routines_safely_skip_factory_root(self) -> None:
        obs = self.cp.observer.observe_project("factory", trigger_source="manual")
        self.assertTrue(obs["ok"])
        self.assertTrue(obs["skipped"])
        self.assertEqual(obs["reason"], "factory_root_project")
        self.assertEqual(obs["findings_created"], 0)

        # Ensure maintenance cycle does not observe 'factory' as a sub-project
        with mock.patch.object(
            self.cp.governor,
            "evaluate",
            return_value={
                "ram_available_mb": 12000,
                "ram_pressure_level": "normal",
                "swap_used_mb": 0,
                "cpu_load_1m": 1.0,
                "wd_black_free_gb": 500.0,
                "heavy_workloads": [],
                "admitted_concurrency": 2,
            },
        ):
            rep = self.cp.routines.run_maintenance_cycle(include_retention=False, force=True)
        scanned_slugs = [p["project_slug"] for p in rep.get("projects") or []]
        self.assertNotIn("factory", scanned_slugs)

    def test_03_factory_files_and_dashboard_summary_http_api(self) -> None:
        self.assertEqual(dash_server._resolve_safe_project("factory"), SF_ROOT.resolve())

        prev_override = dash_server.DashboardHandler._control_plane_override
        dash_server.DashboardHandler._control_plane_override = self.cp
        try:
            with mock.patch.object(dash_server, "_load_auth_config", return_value=("", "")):
                # 1) GET /api/dashboard/summary
                st, _, raw = _dispatch_handler(dash_server.DashboardHandler, "GET", "/api/dashboard/summary")
                self.assertEqual(st, 200)
                data = json.loads(raw.decode("utf-8"))
                self.assertTrue(data["ok"])
                self.assertEqual(data["factory"]["name"], "factory")
                self.assertTrue(data["factory"]["pinned"])
                self.assertTrue(data["factory"]["is_factory"])
                self.assertIn("projects_summary", data)
                self.assertIn("storage", data)
                self.assertIn("control_plane", data)
                self.assertTrue(data["control_plane"]["ok"])

                # 2) GET /api/projects/factory/files excludes sub-projects, Backups, and secret configs
                st_f, _, raw_f = _dispatch_handler(
                    dash_server.DashboardHandler, "GET", "/api/projects/factory/files?limit=200"
                )
                self.assertEqual(st_f, 200)
                fdata = json.loads(raw_f.decode("utf-8"))
                self.assertTrue(fdata["ok"])
                files = fdata["files"]
                self.assertIn("factory.yaml", files)
                for forbidden in (
                    "dashboard/data/tool-connectors-config.json",
                    "dashboard/data/ai-cli-config.json",
                    "dashboard/data/dashboard-auth.json",
                ):
                    self.assertNotIn(forbidden, files)
                self.assertFalse(any(f.startswith(("projects/", "Backups/", "archive/")) for f in files))

                # 3) Create conversation on pinned factory project + context preview
                csrf = {"X-SF-Requested-With": "SoftwareFactory"}
                st_c, _, raw_c = _dispatch_handler(
                    dash_server.DashboardHandler,
                    "POST",
                    "/api/projects/factory/conversations",
                    body=json.dumps({"title": "Factory Status Check"}).encode("utf-8"),
                    headers=csrf,
                )
                self.assertEqual(st_c, 201)
                conv = json.loads(raw_c.decode("utf-8"))["conversation"]
                self.assertEqual(conv["project_id"], "proj_factory")

                st_l, _, raw_l = _dispatch_handler(dash_server.DashboardHandler, "GET", "/api/conversations")
                self.assertEqual(st_l, 200)
                convs = json.loads(raw_l.decode("utf-8"))["conversations"]
                matched = next((c for c in convs if c["id"] == conv["id"]), None)
                self.assertIsNotNone(matched)
                self.assertEqual(matched["project_slug"], "factory")
                self.assertEqual(matched["project_display_name"], "SoftwareFactory")

                st_p, _, raw_p = _dispatch_handler(
                    dash_server.DashboardHandler,
                    "POST",
                    "/api/context/preview",
                    body=json.dumps({"project": "factory", "token_budget": 4500}).encode("utf-8"),
                    headers=csrf,
                )
                self.assertEqual(st_p, 200)
                pdata = json.loads(raw_p.decode("utf-8"))
                self.assertTrue(pdata["ok"])
                compiled = pdata["compiled"]
                self.assertIn("Live SoftwareFactory Dashboard Status", compiled["prompt_context"])
                self.assertTrue(compiled["within_budget"])
                ref_paths = [r["path"] for r in compiled["injected_context_refs"]]
                self.assertIn("dashboard/live-status", ref_paths)
                self.assertIn("factory.yaml", ref_paths)
        finally:
            dash_server.DashboardHandler._control_plane_override = prev_override

    def test_04_factory_chat_turn_receives_live_dashboard_context(self) -> None:
        conv = self.cp.chat.create_conversation(project_id="proj_factory", title="Ask Factory Status")
        captured: dict = {}

        def _fake_qa(handoff_ctx: dict) -> dict:
            captured["project"] = handoff_ctx["project"]
            captured["prompt_context"] = handoff_ctx["compiled_context"]["prompt_context"]
            return {"reply": "SoftwareFactory is healthy.", "native_session_id": "real_cli_1", "model": "gpt-6-astra"}

        res = self.cp.chat.send_message(
            conversation_id=conv["id"],
            content="Tình trạng hiện tại của SoftwareFactory và các project thế nào?",
            mode="qa",
            qa_responder=_fake_qa,
        )
        self.assertTrue(res["ok"])
        self.assertEqual(captured["project"]["slug"], "factory")
        self.assertIn("Live SoftwareFactory Dashboard Status", captured["prompt_context"])
        self.assertIn("Storage Guard:", captured["prompt_context"])
        self.assertIn("Projects:", captured["prompt_context"])

    def test_05_unified_page_html_and_spa_routes(self) -> None:
        html = (SF_ROOT / "dashboard" / "index.html").read_text(encoding="utf-8")
        # Merged into single Dashboard page — no duplicate Agent Chat nav item or separate page section
        self.assertNotIn('data-page="agent-chat"', html)
        self.assertNotIn('id="page-agent-chat"', html)
        self.assertIn('id="page-dashboard"', html)
        self.assertIn('id="cp-agent-chat-body"', html)

        # Backward-compatible SPA routes remain intact
        self.assertTrue(dash_server.DashboardHandler._is_spa_route("/"))
        self.assertTrue(dash_server.DashboardHandler._is_spa_route("/agent-chat"))
        self.assertTrue(dash_server.DashboardHandler._is_spa_route("/agent-chat/conv_abc123"))

    def test_06_chat_execution_modes_direct_without_work_item_hijack(self) -> None:
        conv = self.cp.chat.create_conversation(project_id="proj_factory", title="Direct Codex/AGY Modes")
        seen: list[dict] = []

        def _fake_cli_responder(handoff_ctx: dict) -> dict:
            seen.append({
                "execution_mode": handoff_ctx.get("execution_mode"),
                "content": handoff_ctx.get("content"),
            })
            return {"reply": f"Handled in {handoff_ctx.get('execution_mode')}", "native_session_id": "cli_sess_1"}

        def _should_not_dispatch_wi(_ctx: dict) -> dict:
            raise AssertionError("Normal chat modes (review/auto/turbo) must not hijack into Work Item!")

        for req_mode, prompt_text in (
            ("review", "Fix the bug in server.py — propose diff first"),
            ("auto", "Fix and refactor dashboard/server.py directly"),
            ("turbo", "Build and run tests end-to-end"),
        ):
            res = self.cp.chat.send_message(
                conversation_id=conv["id"],
                content=prompt_text,
                mode=req_mode,
                qa_responder=_fake_cli_responder,
                work_item_executor=_should_not_dispatch_wi,
            )
            self.assertTrue(res["ok"])
            self.assertEqual(res["execution_mode"], req_mode)
            self.assertEqual(res["route_mode"], req_mode)
            self.assertIsNone(res["work_item"])
            self.assertEqual(res["human_message"]["metadata"].get("execution_mode"), req_mode)
            self.assertEqual(res["agent_message"]["metadata"].get("execution_mode"), req_mode)

        self.assertEqual([s["execution_mode"] for s in seen], ["review", "auto", "turbo"])

        # Server responder forwards execution_mode & readonly flag accurately to cli_adapters.execute_prompt
        exec_calls: list[dict] = []

        def _fake_execute_prompt(body: dict, **_kw) -> dict:
            exec_calls.append(dict(body))
            return {"ok": True, "reply": "Done", "session_id": "s1", "model": "gpt-6-astra", "usage": {}}

        responder = dash_server._make_chat_qa_responder(cp=None)
        with mock.patch.object(dash_server.cli_adapters, "execute_prompt", side_effect=_fake_execute_prompt):
            for mode_name, exp_ro in (("review", True), ("auto", False), ("turbo", False)):
                responder({
                    "adapter_id": "codex_local",
                    "project": {"slug": "factory", "canonical_path": str(SF_ROOT)},
                    "content": "Check status",
                    "compiled_context": {"prompt_context": ""},
                    "context_mode": "context_compiler_reconstructed",
                    "native_session_id": "",
                    "execution_mode": mode_name,
                })
                self.assertEqual(exec_calls[-1]["execution_mode"], mode_name)
                self.assertEqual(exec_calls[-1]["readonly"], exp_ro)

    def test_07_visual_report_hybrid_policy_and_prompt_injection(self) -> None:
        # Hybrid policy defaults: factory -> 'auto', sub-projects -> 'off'
        self.assertEqual(dash_server.normalize_visual_mode(None, "factory"), "auto")
        self.assertEqual(dash_server.normalize_visual_mode("", "factory"), "auto")
        self.assertEqual(dash_server.normalize_visual_mode(None, "language-extension"), "off")
        self.assertEqual(dash_server.normalize_visual_mode("slide", "language-extension"), "slide")
        self.assertEqual(dash_server.normalize_visual_mode("off", "factory"), "off")
        self.assertEqual(dash_server.normalize_visual_mode(True, "language-extension"), "auto")
        self.assertEqual(dash_server.normalize_visual_mode(False, "factory"), "off")

        # Prompt instruction builder respects mode & token budget (zero when off)
        self.assertEqual(dash_server.build_visual_prompt_instruction("language-extension", "off"), "")
        fac_instr = dash_server.build_visual_prompt_instruction("factory", "auto")
        self.assertIn("```sf-slide", fac_instr)
        self.assertIn("\"type\":\"donut\"", fac_instr)
        self.assertIn("never invent numbers", fac_instr)
        slide_instr = dash_server.build_visual_prompt_instruction("language-extension", "slide", compact=True)
        self.assertIn("REQUIRED — Slide Mode", slide_instr)
        self.assertIn("```sf-slide", slide_instr)

        # Responder injects Visual section by default for factory, omits for sub-project unless requested
        captured: list[dict] = []

        def _fake_exec(body: dict, **_kw) -> dict:
            captured.append(dict(body))
            return {"ok": True, "reply": "OK", "session_id": "cli_sess_v1", "model": "gpt-6-astra", "usage": {}}

        responder = dash_server._make_chat_qa_responder(cp=None)
        with mock.patch.object(dash_server.cli_adapters, "execute_prompt", side_effect=_fake_exec):
            # 1) Factory default -> Visual templates included
            responder({
                "adapter_id": "codex_local",
                "project": {"slug": "factory", "canonical_path": str(SF_ROOT)},
                "content": "Tổng quan Factory",
                "compiled_context": {"prompt_context": ""},
                "context_mode": "context_compiler_reconstructed",
                "native_session_id": "",
                "execution_mode": "auto",
                "visual_mode": "",
            })
            self.assertIn("## Visual Report & Slide Templates", captured[-1]["prompt"])

            # 2) Sub-project default -> Code-first (zero visual prompt overhead)
            responder({
                "adapter_id": "codex_local",
                "project": {"slug": "language-extension", "canonical_path": str(SF_ROOT)},
                "content": "Fix lint warning",
                "compiled_context": {"prompt_context": ""},
                "context_mode": "context_compiler_reconstructed",
                "native_session_id": "",
                "execution_mode": "auto",
                "visual_mode": "",
            })
            self.assertNotIn("Visual Report & Slide Templates", captured[-1]["prompt"])
            self.assertNotIn("```sf-slide", captured[-1]["prompt"])

            # 3) Sub-project with explicit /slide on native_resume -> includes schema!
            responder({
                "adapter_id": "codex_local",
                "project": {"slug": "language-extension", "canonical_path": str(SF_ROOT)},
                "content": "So sánh tốc độ build",
                "compiled_context": {"prompt_context": ""},
                "context_mode": "native_resume",
                "native_session_id": "real_cli_session_42",
                "execution_mode": "review",
                "visual_mode": "slide",
            })
            self.assertIn("REQUIRED — Slide Mode", captured[-1]["prompt"])
            self.assertIn("```sf-slide", captured[-1]["prompt"])

        # Static assets are wired cleanly in index.html & agent-chat.js
        html = (SF_ROOT / "dashboard" / "index.html").read_text(encoding="utf-8")
        self.assertIn("/static/chat-visuals.css", html)
        chat_js = (SF_ROOT / "dashboard" / "static" / "agent-chat.js").read_text(encoding="utf-8")
        self.assertIn("chat-visuals.js", chat_js)
        self.assertIn("visual_mode:", chat_js)

    def test_08_unified_live_active_runs_api_and_cancel(self) -> None:
        import threading
        import time

        self.cp.db.sync_projects_from_manifest(SF_ROOT)
        prev_override = dash_server.DashboardHandler._control_plane_override
        dash_server.DashboardHandler._control_plane_override = self.cp

        chat_job_id = "chatjob-testlive01"
        cli_run_id = "clirun-testlive02"
        chat_cancel_ev = threading.Event()
        cli_cancel_ev = threading.Event()

        try:
            with mock.patch.object(dash_server, "_load_auth_config", return_value=("", "")):
                # 1) Baseline: no active runs
                st0, _, raw0 = _dispatch_handler(dash_server.DashboardHandler, "GET", "/api/runs/active")
                self.assertEqual(st0, 200)
                d0 = json.loads(raw0.decode("utf-8"))
                self.assertTrue(d0["ok"])
                self.assertEqual(d0["count"], 0)
                self.assertEqual(d0["active_runs"], [])

                # 2) Inject an active chat job + an active CLI playground run
                with dash_server._CHAT_JOBS_LOCK:
                    dash_server._CHAT_JOBS[chat_job_id] = {
                        "job_id": chat_job_id,
                        "conversation_id": "conv_live_1",
                        "project_slug": "factory",
                        "project_name": "SoftwareFactory",
                        "feature_id": "",
                        "conversation_title": "Kiểm tra live runs",
                        "prompt_preview": "Đang phân tích hệ thống...",
                        "started_at_iso": "2026-12-05T07:50:00.000000Z",
                        "status": "running",
                        "mode": "standard",
                        "execution_mode": "auto",
                        "adapter_id": "codex_local",
                        "model": "gpt-5.5",
                        "stage": "Đang đọc mã nguồn...",
                        "steps": 3,
                        "queued_followups": [],
                        "events": [],
                        "event_seq": 0,
                        "cond": threading.Condition(dash_server._CHAT_JOBS_LOCK),
                        "started_at": time.time(),
                        "started_mono": time.monotonic() - 5.0,
                        "finished_at": None,
                        "finished_mono": None,
                        "cancel_event": chat_cancel_ev,
                    }
                with dash_server._ACTIVE_CLI_RUNS_LOCK:
                    dash_server._ACTIVE_CLI_RUNS[cli_run_id] = {
                        "id": cli_run_id,
                        "adapter_id": "agy_local",
                        "model": "gemini-4-neon-medium",
                        "project_slug": "agent-scroll",
                        "execution_mode": "auto",
                        "prompt_preview": "Test CLI prompt",
                        "status": "running",
                        "stage": "Đang chạy AI CLI...",
                        "steps": 1,
                        "started_mono": time.monotonic() - 2.0,
                        "started_at": "2026-12-05T07:50:03.000000Z",
                        "cancel_event": cli_cancel_ev,
                    }

                # 3) GET /api/runs/active sees both and supports ?project filter
                st1, _, raw1 = _dispatch_handler(dash_server.DashboardHandler, "GET", "/api/runs/active")
                self.assertEqual(st1, 200)
                d1 = json.loads(raw1.decode("utf-8"))
                self.assertEqual(d1["count"], 2)
                self.assertEqual(d1["chat_jobs_count"], 1)
                self.assertEqual(d1["cli_runs_count"], 1)
                ids = {r["id"] for r in d1["active_runs"]}
                self.assertEqual(ids, {chat_job_id, cli_run_id})

                st_f, _, raw_f = _dispatch_handler(dash_server.DashboardHandler, "GET", "/api/runs/active?project=factory")
                self.assertEqual(st_f, 200)
                df = json.loads(raw_f.decode("utf-8"))
                self.assertEqual(df["count"], 1)
                self.assertEqual(df["active_runs"][0]["id"], chat_job_id)
                self.assertEqual(df["active_runs"][0]["conversation_id"], "conv_live_1")
                self.assertEqual(df["active_runs"][0]["stage"], "Đang đọc mã nguồn...")

                # 4) /api/control-plane/status, /api/runs, and /api/dashboard/summary all reflect live runs
                st_cp, _, raw_cp = _dispatch_handler(dash_server.DashboardHandler, "GET", "/api/control-plane/status")
                self.assertEqual(st_cp, 200)
                dcp = json.loads(raw_cp.decode("utf-8"))
                self.assertEqual(dcp["active_runs"], 2)
                self.assertEqual(dcp["active_chat_jobs"], 1)
                self.assertEqual(dcp["active_cli_runs"], 1)

                st_runs, _, raw_runs = _dispatch_handler(dash_server.DashboardHandler, "GET", "/api/runs?limit=10")
                self.assertEqual(st_runs, 200)
                druns = json.loads(raw_runs.decode("utf-8"))
                self.assertEqual(len(druns["active_runs"]), 2)

                st_sum, _, raw_sum = _dispatch_handler(dash_server.DashboardHandler, "GET", "/api/dashboard/summary")
                self.assertEqual(st_sum, 200)
                dsum = json.loads(raw_sum.decode("utf-8"))
                self.assertEqual(dsum["control_plane"]["active_runs"], 2)
                self.assertEqual(len(dsum["control_plane"]["live_runs"]), 2)

                # 5) POST /api/runs/active/<id>/cancel cancels chat job & cli run
                st_c1, _, raw_c1 = _dispatch_handler(
                    dash_server.DashboardHandler,
                    "POST",
                    f"/api/runs/active/{chat_job_id}/cancel",
                    body=b"{}",
                    headers={"X-SF-Requested-With": "SoftwareFactory"},
                )
                self.assertEqual(st_c1, 200)
                dc1 = json.loads(raw_c1.decode("utf-8"))
                self.assertTrue(dc1["ok"])
                self.assertEqual(dc1["source"], "chat_job")
                self.assertTrue(chat_cancel_ev.is_set())

                st_c2, _, raw_c2 = _dispatch_handler(
                    dash_server.DashboardHandler,
                    "POST",
                    f"/api/runs/active/{cli_run_id}/cancel",
                    body=b"{}",
                    headers={"X-SF-Requested-With": "SoftwareFactory"},
                )
                self.assertEqual(st_c2, 200)
                dc2 = json.loads(raw_c2.decode("utf-8"))
                self.assertTrue(dc2["ok"])
                self.assertEqual(dc2["source"], "cli_playground")
                self.assertTrue(cli_cancel_ev.is_set())
        finally:
            dash_server.DashboardHandler._control_plane_override = prev_override
            with dash_server._CHAT_JOBS_LOCK:
                dash_server._CHAT_JOBS.pop(chat_job_id, None)
            with dash_server._ACTIVE_CLI_RUNS_LOCK:
                dash_server._ACTIVE_CLI_RUNS.pop(cli_run_id, None)

    def test_09_visual_intent_gating_and_streamlined_chat_ui(self) -> None:
        # Routine coding prompts pay zero visual schema overhead even in `auto` mode
        self.assertEqual(
            dash_server.build_visual_prompt_instruction("factory", "auto", content="Fix lint warning in parser.py"),
            "",
        )
        self.assertEqual(
            dash_server.build_visual_prompt_instruction("language-extension", "auto", content="Sửa lỗi null pointer"),
            "",
        )
        # Visual/comparison prompts automatically receive schema even on sub-projects when `auto`
        sub_cmp = dash_server.build_visual_prompt_instruction(
            "language-extension", "auto", content="So sánh tốc độ build giữa 2 phương án"
        )
        self.assertIn("```sf-slide", sub_cmp)
        # Explicit /slide bypasses intent gating even for terse coding text
        self.assertIn(
            "REQUIRED — Slide Mode",
            dash_server.build_visual_prompt_instruction("language-extension", "slide", content="parser.py"),
        )

        # Verify streamlined UI markers in agent-chat.js & CSS/JS cache bumps
        chat_js = (SF_ROOT / "dashboard" / "static" / "agent-chat.js").read_text(encoding="utf-8")
        self.assertNotIn("ag-visual-toggle", chat_js)
        self.assertNotIn("ag-new-plan-btn", chat_js)
        self.assertNotIn("ag-plan-mode-banner", chat_js)
        self.assertNotIn("ag-composer-new", chat_js)
        self.assertIn("ag-plan-trace", chat_js)
        self.assertIn("/execute-plan", chat_js)
        self.assertIn("ag-escalate-plan-btn", chat_js)

        # Execute-plan route returns 404 for unknown plan_message_id
        prev_override = dash_server.DashboardHandler._control_plane_override
        dash_server.DashboardHandler._control_plane_override = self.cp
        try:
            with mock.patch.object(dash_server, "_load_auth_config", return_value=("", "")):
                conv = self.cp.chat.create_conversation(project_id="proj_factory", title="Empty", session_mode="planning")
                st, _, raw = _dispatch_handler(
                    dash_server.DashboardHandler,
                    "POST",
                    f"/api/conversations/{conv['id']}/execute-plan",
                    body=json.dumps({"plan_message_id": "missing"}).encode("utf-8"),
                    headers={"X-SF-Requested-With": "SoftwareFactory"},
                )
                self.assertEqual(st, 404)
                self.assertFalse(json.loads(raw.decode("utf-8"))["ok"])
        finally:
            dash_server.DashboardHandler._control_plane_override = prev_override

    def test_10_three_pinned_factories_order_and_display_names(self) -> None:
        rows = self.cp.db.sync_projects_from_manifest(SF_ROOT)
        by_slug = {r["slug"]: r for r in rows}
        self.assertEqual(by_slug["factory"]["display_name"], "SoftwareFactory")
        self.assertEqual(by_slug["content-factory"]["display_name"], "Content Factory")
        self.assertEqual(by_slug["agent-browser-factory"]["display_name"], "Agent Browser Factory")

        prev_override = dash_server.DashboardHandler._control_plane_override
        dash_server.DashboardHandler._control_plane_override = self.cp
        try:
            dash_server._invalidate_factory_health_cache()
            with mock.patch.object(dash_server, "_load_auth_config", return_value=("", "")):
                st, _, raw = _dispatch_handler(dash_server.DashboardHandler, "GET", "/api/dashboard/summary")
                self.assertEqual(st, 200)
                data = json.loads(raw.decode("utf-8"))
                self.assertEqual(data["factory"]["display_name"], "SoftwareFactory")
                self.assertTrue(data["factory"]["pinned"])
                self.assertEqual(data["factory"]["pin_order"], 1)

                active = data["projects_summary"]["active_projects"]
                pinned_sub = [p for p in active if p.get("pinned")]
                self.assertEqual([p["name"] for p in pinned_sub[:2]], ["content-factory", "agent-browser-factory"])
                self.assertEqual([p["display_name"] for p in pinned_sub[:2]], ["Content Factory", "Agent Browser Factory"])
                self.assertEqual([p["pin_order"] for p in pinned_sub[:2]], [2, 3])
        finally:
            dash_server.DashboardHandler._control_plane_override = prev_override


if __name__ == "__main__":
    unittest.main()
