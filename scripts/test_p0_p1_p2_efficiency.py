#!/usr/bin/env python3
"""Comprehensive regression suite for P0 + P1 + P2 efficiency, security, streaming & orchestration upgrades."""

from __future__ import annotations

import json
import os
import stat
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

SF_ROOT = Path(__file__).resolve().parent.parent
for _p in (str(SF_ROOT / "dashboard"), str(SF_ROOT / "scripts"), str(SF_ROOT / "dashboard" / "mcp_servers")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import cli_adapters  # noqa: E402
import server as dash_server  # noqa: E402
import tool_connectors as tc  # noqa: E402
import telegram_mtproto_mcp as tg_mcp  # noqa: E402
from test_control_plane_cp1 import _make_test_guard  # noqa: E402
from test_control_plane_phase4 import _dispatch_handler  # noqa: E402
from control_plane.chat_service import ChatService, classify_chat_intent  # noqa: E402
from control_plane.context_compiler import ContextCompiler  # noqa: E402
from control_plane.contracts import ExecutionStatus, LockConflictError, LockMode, WorkItemStatus  # noqa: E402
from control_plane.db import ControlPlaneDB  # noqa: E402
from control_plane.governance_store import GovernanceStore  # noqa: E402
from control_plane.kpi import KPIEngine  # noqa: E402
from control_plane.orchestrator import DAGOrchestrator, paths_overlap  # noqa: E402
from control_plane.planning_chat import (  # noqa: E402
    normalize_planning_config,
    parse_agent_verdict,
)
from control_plane.retention import RetentionManager  # noqa: E402
from control_plane.resource_governor import ResourceGovernor  # noqa: E402
from control_plane.routines import TelegramExceptionNotifier  # noqa: E402
from control_plane.run_manager import RunManager  # noqa: E402
from control_plane.worktree_manager import WorktreeManager  # noqa: E402


def _insert_project(db: ControlPlaneDB, slug: str, canonical_path: str, status: str = "active") -> dict:
    pid = f"proj_{slug.replace('-', '_')}"
    with db.transaction() as conn:
        conn.execute(
            """
            INSERT OR REPLACE INTO projects_ref(project_id, slug, display_name, canonical_path, status, updated_at)
            VALUES (?, ?, ?, ?, ?, '2026-01-01T00:00:00Z')
            """,
            (pid, slug, slug, canonical_path, status),
        )
    return db.get_project_by_slug(slug)  # type: ignore


def _seed_adapters(db: ControlPlaneDB, *adapter_ids: str) -> None:
    for aid in adapter_ids:
        db.upsert_adapter_capability(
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
        )


class TestP0SecurityAndSecretBoundaries(unittest.TestCase):
    def test_static_allowlist_and_spa_deep_link(self) -> None:
        # Must block sensitive internal dashboard files & directory listings
        for forbidden in (
            "/data/tool-connectors-config.json",
            "/data/ai-cli-config.json",
            "/data/dashboard-auth.json",
            "/server.py",
            "/control_plane/db.py",
            "/mcp_servers/telegram_mtproto_mcp.py",
            "/static/",
            "/static/../server.py",
        ):
            self.assertFalse(
                dash_server.DashboardHandler._is_allowed_static_path(forbidden),
                f"Expected static allowlist to deny {forbidden}",
            )

        # Must allow public UI assets
        self.assertTrue(dash_server.DashboardHandler._is_allowed_static_path("/static/agent-chat.js"))
        self.assertTrue(dash_server.DashboardHandler._is_allowed_static_path("/index.html"))

        # Deep-linked /agent-chat/:convId must be served as SPA route
        self.assertTrue(dash_server.DashboardHandler._is_spa_route("/agent-chat/conv_123456"))
        self.assertTrue(dash_server.DashboardHandler._is_spa_route("/agent-chat"))

        # Live handler dispatch blocks /data/* with 403
        with mock.patch.object(dash_server, "_load_auth_config", return_value=("", "")):
            status, _, _ = _dispatch_handler(dash_server.DashboardHandler, "GET", "/server.py")
            self.assertEqual(status, 403)
            status2, _, _ = _dispatch_handler(
                dash_server.DashboardHandler, "GET", "/data/tool-connectors-config.json"
            )
            self.assertEqual(status2, 403)

    def test_api_read_file_blocks_secret_configs(self) -> None:
        for rel in (
            "dashboard/data/tool-connectors-config.json",
            "dashboard/data/ai-cli-config.json",
            "dashboard/data/dashboard-auth.json",
        ):
            res = dash_server.api_read_file(str(SF_ROOT / rel))
            self.assertIn("error", res, f"api_read_file must reject {rel}")
            self.assertNotIn("content", res)

    def test_tool_connectors_secret_masking_and_fail_closed_scope(self) -> None:
        masked = tc._mask_map({
            "TELEGRAM_API_HASH": "abcdef0123456789",
            "TELEGRAM_SESSION_STRING": "1BQANOTEuMDAw...",
            "DATABASE_URL": "postgres://admin:supersecret99@db.internal:5432/prod",
            "SERVICE_ENDPOINT": "postgres://admin:supersecret99@db.internal:5432/prod",
            "PUBLIC_HOST": "example.com",
        })
        self.assertNotIn("abcdef0123456789", masked["TELEGRAM_API_HASH"])
        self.assertNotIn("1BQANOTEuMDAw", masked["TELEGRAM_SESSION_STRING"])
        self.assertNotIn("supersecret99", masked["DATABASE_URL"])
        self.assertNotIn("supersecret99", masked["SERVICE_ENDPOINT"])
        self.assertIn("db.internal", masked["SERVICE_ENDPOINT"])
        self.assertEqual(masked["PUBLIC_HOST"], "example.com")

        # Fail-closed project scoping: when scope == "projects" and project_slug == "", do NOT leak secrets
        with tempfile.TemporaryDirectory() as td:
            fake_cfg = Path(td) / "tool-connectors-config.json"
            fake_cfg.write_text(
                json.dumps({
                    "connectors": {
                        "custom_scoped": {
                            "enabled": True,
                            "scope": "projects",
                            "projects": ["alpha-proj"],
                            "env_overrides": {"SCOPED_API_TOKEN": "top-secret-alpha"},
                        }
                    }
                }),
                encoding="utf-8",
            )
            with mock.patch.object(tc, "CONFIG_PATH", fake_cfg):
                env_empty = tc.get_enabled_tool_env(adapter_id="agy_local", project_slug="")
                self.assertNotIn("SCOPED_API_TOKEN", env_empty)
                env_other = tc.get_enabled_tool_env(adapter_id="agy_local", project_slug="beta-proj")
                self.assertNotIn("SCOPED_API_TOKEN", env_other)
                env_alpha = tc.get_enabled_tool_env(adapter_id="agy_local", project_slug="alpha-proj")
                self.assertEqual(env_alpha.get("SCOPED_API_TOKEN"), "top-secret-alpha")

    def test_approval_http_rejects_policy_engine_forgery_and_client_command(self) -> None:
        captured: dict[str, object] = {}

        class _FakeApproval:
            def decide_approval(self, **kwargs):
                captured.update(kwargs)
                return {"action": kwargs["action"], "status": "approved"}

        class _FakeCP:
            approval = _FakeApproval()

            def ensure_initialized(self):
                return {}

        class _TestHandler(dash_server.DashboardHandler):
            _control_plane_override = _FakeCP()  # type: ignore

        payload = json.dumps({
            "action": "approve_merge",
            "actor": "policy_engine",
            "post_merge_test_command": "echo PWNED",
            "expected_diff_hash": "deadbeef",
        }).encode("utf-8")
        with mock.patch.object(dash_server, "_load_auth_config", return_value=("", "")):
            status, _, raw = _dispatch_handler(
                _TestHandler,
                "POST",
                "/api/runs/run_123/approve",
                headers={
                    "Host": f"127.0.0.1:{dash_server.PORT}",
                    "Origin": f"http://127.0.0.1:{dash_server.PORT}",
                    "X-SF-Requested-With": "SoftwareFactory",
                    "Content-Type": "application/json",
                },
                body=payload,
            )
        self.assertEqual(status, 200, raw.decode("utf-8", errors="replace"))
        self.assertEqual(captured["actor"], "human")
        self.assertIsNone(captured["post_merge_test_command"])

    def test_telegram_bot_api_write_gate_no_mtproto_bypass(self) -> None:
        fake_cfg = {
            "connectors": {
                "telegram_mtproto": {"enabled": True, "env": {"TELEGRAM_ALLOW_WRITE": "true"}},
                "telegram_bot": {
                    "enabled": True,
                    "env": {"TELEGRAM_BOT_TOKEN": "123456:TESTTOKEN", "TELEGRAM_ALLOW_WRITE": "false"},
                },
            }
        }
        with mock.patch.object(tg_mcp, "_load_sf_config", return_value=fake_cfg), mock.patch.dict(
            os.environ, {}, clear=False
        ):
            os.environ.pop("TELEGRAM_ALLOW_WRITE", None)
            res = tg_mcp._tool_send_message({"chat": "12345", "text": "hello", "mode": "bot_api"})
            self.assertFalse(res.get("ok"))
            self.assertIn("TELEGRAM_ALLOW_WRITE", res.get("error", ""))


class TestP0PersistenceTelemetryAndIntent(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="sf_p0b_")
        self.vol = Path(self._tmp.name) / "WD_BLACK"
        self.vol.mkdir()
        self.guard = _make_test_guard(self.vol)
        self.db = ControlPlaneDB(self.guard)
        self.db.initialize()

        self.proj_dir = self.vol / "Documents" / "SoftwareFactory" / "projects" / "web" / "demo"
        self.proj_dir.mkdir(parents=True)
        self.proj = _insert_project(self.db, "demo", str(self.proj_dir))
        _seed_adapters(self.db, "agy_local")

    def tearDown(self) -> None:
        self.db.close_all_connections()
        self._tmp.cleanup()

    def test_verify_cfg_persists_in_sqlite_and_project_lock_conflicts_feature_lock(self) -> None:
        wi = self.db.create_work_item(
            project_id=self.proj["project_id"],
            feature_id="F-01",
            execution_profile="fix",
            title="Test persist verify_cfg",
        )
        run = self.db.create_run(
            work_item_id=wi["id"],
            project_id=self.proj["project_id"],
            feature_id="F-01",
            adapter_id="agy_local",
            execution_profile="fix",
            repo_root=str(self.proj_dir),
            execution_cwd=str(self.proj_dir),
            log_dir=str(self.guard.config.runs_log_dir / "test_run"),
        )
        cfg = {"repair_paths": ["src/main.py"], "test_command": "pytest -q", "base_instructions": "fix it"}
        self.db.save_run_verify_cfg(run["id"], cfg)
        reloaded = self.db.get_run_verify_cfg(run["id"])
        self.assertEqual(reloaded, cfg)

        # Project-wide lock ("__project__") must conflict with feature lock ("F-01")
        self.db.acquire_execution_lock(
            project_id=self.proj["project_id"],
            feature_id=None,
            lock_mode=LockMode.EXCLUSIVE_WRITE,
            owner_run_id=run["id"],
        )
        with self.assertRaises(LockConflictError):
            self.db.acquire_execution_lock(
                project_id=self.proj["project_id"],
                feature_id="F-01",
                lock_mode=LockMode.EXCLUSIVE_WRITE,
                owner_run_id="run_other",
            )
        self.db.release_execution_lock(owner_run_id=run["id"])

        # And feature lock ("F-01") must conflict with project-wide lock ("__project__")
        self.db.acquire_execution_lock(
            project_id=self.proj["project_id"],
            feature_id="F-01",
            lock_mode=LockMode.EXCLUSIVE_WRITE,
            owner_run_id=run["id"],
        )
        with self.assertRaises(LockConflictError):
            self.db.acquire_execution_lock(
                project_id=self.proj["project_id"],
                feature_id=None,
                lock_mode=LockMode.EXCLUSIVE_WRITE,
                owner_run_id="run_proj_wide",
            )
        self.db.release_execution_lock(owner_run_id=run["id"])

    def test_chat_intent_negation_keeps_qa(self) -> None:
        self.assertEqual(classify_chat_intent("Explain how this fix works")[0], "qa")
        self.assertEqual(classify_chat_intent("Don't build yet, just explain the architecture")[0], "qa")
        self.assertEqual(classify_chat_intent("Giải thích cách fix lỗi login hoạt động như thế nào?")[0], "qa")
        self.assertEqual(classify_chat_intent("Fix bug in checkout payment flow")[0], "work_item")

    def test_conversational_runs_feed_kpi_and_cache_hit_rate(self) -> None:
        self.db.record_conversational_run(
            project_id=self.proj["project_id"],
            feature_id=None,
            conversation_id=None,
            adapter_id="agy_local",
            model="gemini-4-neon-medium",
            run_kind="chat_qa",
            title="Inspect architecture",
            repo_root=str(self.proj_dir),
            execution_cwd=str(self.proj_dir),
            ok=True,
            duration_ms=1450,
            usage={
                "input_tokens": 1000,
                "cached_input_tokens": 800,
                "output_tokens": 200,
                "thinking_tokens": 150,
                "total_tokens": 1200,
            },
        )
        kpi = KPIEngine(self.db).compute_summary(project_id=self.proj["project_id"])
        totals = kpi["totals"]
        self.assertEqual(totals["conversational_runs_count"], 1)
        self.assertEqual(totals["conversational_runs_tokens"], 1200)
        self.assertEqual(totals["all_runs_cached_input_tokens"], 800)
        self.assertEqual(totals["all_runs_thinking_tokens"], 150)
        self.assertAlmostEqual(totals["cache_hit_rate"], 0.8, places=3)


class TestP1StreamingWarmPoolCompilerPlanningAndPerf(unittest.TestCase):
    def test_command_preview_capped_and_rich_progress_events(self) -> None:
        huge = cli_adapters.format_command_preview(["agy", "-p", "X" * 40000])
        self.assertLessEqual(len(huge), 520)

        ev_text = cli_adapters._extract_progress_event(
            "agy_local",
            json.dumps({
                "event": "step_update",
                "step_update": {"step_type": "agent_response", "text_delta": "Hello world", "step_index": 2},
            }),
        )
        self.assertIsNotNone(ev_text)
        self.assertEqual(ev_text.get("text_delta"), "Hello world")

        ev_thought = cli_adapters._extract_progress_event(
            "agy_local",
            json.dumps({
                "event": "step_update",
                "step_update": {"step_type": "thought", "text_delta": "Checking imports..."},
            }),
        )
        self.assertIsNotNone(ev_thought)
        self.assertEqual(ev_thought.get("thought_delta"), "Checking imports...")

        ev_tool = cli_adapters._extract_progress_event(
            "agy_local",
            json.dumps({
                "event": "step_update",
                "step_update": {
                    "step_type": "tool",
                    "step_index": 3,
                    "state": "RUNNING",
                    "tool_name": "view_file",
                    "tool_input": {"AbsolutePath": "/Volumes/WD_BLACK/app.py"},
                },
            }),
        )
        self.assertIsNotNone(ev_tool)
        self.assertIsInstance(ev_tool.get("tool_event"), dict)
        self.assertEqual(ev_tool["tool_event"]["name"], "view_file")
        self.assertEqual(ev_tool["tool_event"]["state"], "running")

    def test_persistent_agy_session_pool_reuses_warm_process_across_turns(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sf_warm_agy_") as td:
            mock_agy = Path(td) / "mock_agy.py"
            mock_agy.write_text(
                "#!/usr/bin/env python3\n"
                "import json, os, sys\n"
                "turn = 0\n"
                "for raw in sys.stdin:\n"
                "    raw = raw.strip()\n"
                "    if not raw:\n"
                "        continue\n"
                "    msg = json.loads(raw)\n"
                "    turn += 1\n"
                "    txt = msg.get('message', {}).get('content', '')\n"
                "    pid = os.getpid()\n"
                "    out = f'pid={pid} turn={turn} echo={txt}'\n"
                "    print(json.dumps({'event': 'step_update', 'step_update': {'step_type': 'agent_response', 'text_delta': out, 'step_index': turn}}), flush=True)\n"
                "    print(json.dumps({'event': 'result', 'result': {'conversation_id': 'sess_warm_1', 'status': 'COMPLETED', 'response': out, 'usage': {'input_tokens': 10, 'output_tokens': 5}}}), flush=True)\n",
                encoding="utf-8",
            )
            mock_agy.chmod(mock_agy.stat().st_mode | stat.S_IXUSR)

            pool = cli_adapters.PersistentAgySessionPool(max_workers=2, idle_ttl=60.0)
            deltas: list[str] = []
            try:
                r1 = pool.execute_turn(
                    conv_key="conv_warm_test",
                    binary_path=str(mock_agy),
                    prompt="first",
                    cwd=td,
                    env=os.environ.copy(),
                    timeout_seconds=10,
                    on_progress=lambda p: deltas.append(p["text_delta"]) if p.get("text_delta") else None,
                )
                r2 = pool.execute_turn(
                    conv_key="conv_warm_test",
                    binary_path=str(mock_agy),
                    prompt="second",
                    cwd=td,
                    env=os.environ.copy(),
                    timeout_seconds=10,
                )
                self.assertIsNotNone(r1)
                self.assertIsNotNone(r2)
                self.assertTrue(r1["ok"], r1)
                self.assertTrue(r2["ok"], r2)
                self.assertIn("turn=1", r1["reply"])
                self.assertIn("turn=2", r2["reply"])
                # Same warm process PID reused across both turns!
                pid1 = r1["reply"].split()[0]
                pid2 = r2["reply"].split()[0]
                self.assertEqual(pid1, pid2)
                self.assertEqual(r1["session_id"], "sess_warm_1")
                self.assertTrue(any("echo=first" in d for d in deltas))
            finally:
                pool.shutdown()

    def test_chat_job_sse_and_queue_if_busy(self) -> None:
        job_id = "chatjob-sse-test"
        conv_id = "conv-sse-test"
        with dash_server._CHAT_JOBS_LOCK:
            job = {
                "job_id": job_id,
                "conversation_id": conv_id,
                "status": "running",
                "mode": "standard",
                "adapter_id": "agy_local",
                "model": "gemini-4-neon-medium",
                "stage": "Thinking...",
                "steps": 1,
                "preview": "",
                "stream_text": "partial",
                "stream_thoughts": "step1",
                "tool_events": [],
                "queued_followups": [],
                "events": [],
                "event_seq": 0,
                "cond": threading.Condition(dash_server._CHAT_JOBS_LOCK),
                "planning_phase": "",
                "planning_round": 0,
                "planning_total_rounds": 0,
                "participants_status": [],
                "messages_posted": 0,
                "started_at": time.time(),
                "started_mono": time.monotonic(),
                "finished_at": None,
                "finished_mono": None,
                "cancel_event": threading.Event(),
                "error": "",
                "result": None,
            }
            dash_server._CHAT_JOBS[job_id] = job

        try:
            q_snap = dash_server._queue_followup_on_active_job(conv_id, {"content": "follow up msg"})
            self.assertIsNotNone(q_snap)
            self.assertEqual(q_snap["queued_count"], 1)

            # Complete job on a short timer so SSE streams snapshot + delta + done cleanly
            def _finish():
                time.sleep(0.05)
                with dash_server._CHAT_JOBS_LOCK:
                    j = dash_server._CHAT_JOBS[job_id]
                    dash_server._push_chat_job_event_locked(j, "delta", {"delta": " more", "reset": False})
                    j["status"] = "completed"
                    j["finished_at"] = time.time()
                    j["finished_mono"] = time.monotonic()
                    dash_server._push_chat_job_event_locked(j, "done", dash_server._serialize_chat_job(j))

            t = threading.Thread(target=_finish, daemon=True)
            t.start()
            with mock.patch.object(dash_server, "_load_auth_config", return_value=("", "")):
                status, hdrs, body = _dispatch_handler(
                    dash_server.DashboardHandler,
                    "GET",
                    f"/api/conversations/{conv_id}/jobs/{job_id}/stream",
                )
            t.join(timeout=2.0)
            text = body.decode("utf-8", errors="replace")
            self.assertEqual(status, 200)
            self.assertIn("text/event-stream", hdrs.get("content-type", ""))
            self.assertIn("event: snapshot", text)
            self.assertIn("event: delta", text)
            self.assertIn("event: done", text)
        finally:
            with dash_server._CHAT_JOBS_LOCK:
                dash_server._CHAT_JOBS.pop(job_id, None)

    def test_context_compiler_v3_symbol_outline_compaction_and_reserved_instructions(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sf_cc_v3_") as td:
            proj = Path(td) / "demo"
            (proj / "src").mkdir(parents=True)
            big_py = "\n".join(f"import mod_{i}" for i in range(60)) + "\n\n" + (
                "def critical_billing_handler(user_id: str) -> dict:\n"
                "    return {'ok': True, 'user': user_id}\n"
            )
            (proj / "src" / "billing.py").write_text(big_py, encoding="utf-8")

            compiler = ContextCompiler()
            history = [
                {"sender": "human" if i % 2 == 0 else "agent", "content": f"Turn {i} discussing feature details " + ("z" * 80)}
                for i in range(16)
            ]
            compiled = compiler.compile_context(
                project_dir=proj,
                project_slug="demo",
                execution_profile="review",
                token_budget=900,
                custom_instructions="CRITICAL_RULE_MUST_SURVIVE_BUDGET",
                conversation_history=history,
                pinned_files=["src/billing.py"],
            )
            self.assertEqual(compiled["compiler_version"], "v3-smart-compacted")
            prompt = compiled["prompt_context"]
            self.assertIn("CRITICAL_RULE_MUST_SURVIVE_BUDGET", prompt)
            self.assertIn("critical_billing_handler", prompt)
            self.assertIn("Compacted Earlier Context", prompt)

    def test_planning_chat_persistent_sessions_parallel_opening_and_solo_fallback(self) -> None:
        v1, _ = parse_agent_verdict("Great design!\n\nVERDICT: AGREE")
        self.assertEqual(v1, "AGREE")
        # Inline REVISE inside body should NOT trigger false verdict when trailing line is AGREE
        v2, _ = parse_agent_verdict("I considered REVISE earlier.\nLine 2\nLine 3\nLine 4\nVERDICT: AGREE")
        self.assertEqual(v2, "AGREE")

        with tempfile.TemporaryDirectory(prefix="sf_plan_p1_") as td:
            vol = Path(td) / "WD_BLACK"
            vol.mkdir()
            guard = _make_test_guard(vol)
            db = ControlPlaneDB(guard)
            db.initialize()
            try:
                proj_dir = vol / "proj"
                proj_dir.mkdir()
                proj = _insert_project(db, "plan-demo", str(proj_dir))
                _seed_adapters(db, "agy_local", "codex_local")
                gov = GovernanceStore(db)
                chat = ChatService(db, gov, ContextCompiler())
                verified = [
                    {"adapter_id": "agy_local", "production_enabled": 1},
                    {"adapter_id": "codex_local", "production_enabled": 1},
                ]
                cfg = normalize_planning_config(
                    {
                        "execution_mode": "parallel_opening",
                        "participants": [
                            {"id": "a1", "name": "Architect", "role": "architect", "adapter_id": "agy_local", "is_lead": True},
                            {"id": "a2", "name": "Critic", "role": "critic", "adapter_id": "codex_local", "is_lead": False},
                        ],
                    },
                    verified_adapters=verified,
                )
                self.assertEqual(cfg["execution_mode"], "parallel_opening")
                conv = chat.create_conversation(
                    project_id=proj["project_id"],
                    title="Parallel plan",
                    session_mode="planning",
                    planning_config=cfg,
                )

                seen_sessions: list[tuple[str, int, str]] = []

                def _responder(ctx: dict) -> dict:
                    pid = ctx["participant"]["id"]
                    rnd = int(ctx["round"])
                    seen_sessions.append((pid, rnd, str(ctx.get("session_id") or "")))
                    if ctx["phase"] == "synthesis":
                        return {"ok": True, "reply": "# Final Plan\nReady.", "session_id": f"sid_{pid}"}
                    if rnd == 1:
                        return {"ok": True, "reply": f"{pid} opening proposal\nVERDICT: REVISE", "session_id": f"sid_{pid}"}
                    return {"ok": True, "reply": f"{pid} agrees\nVERDICT: AGREE", "session_id": f"sid_{pid}"}

                res = chat.send_planning_message(
                    conversation_id=conv["id"],
                    content="Design auth service",
                    planning_config=cfg,
                    agent_responder=_responder,
                )
                self.assertTrue(res["ok"])
                self.assertEqual(res["outcome"], "consensus")
                # Round 2+ turns must receive participant's persisted session_id from Round 1!
                r2_calls = [s for s in seen_sessions if s[1] >= 2]
                self.assertTrue(r2_calls)
                for pid, _rnd, sid in r2_calls:
                    self.assertEqual(sid, f"sid_{pid}")

                # Solo fallback test: when 1 of 2 agents fails, outcome MUST NOT be "consensus"
                conv2 = chat.create_conversation(
                    project_id=proj["project_id"],
                    title="Solo fallback",
                    session_mode="planning",
                    planning_config=cfg,
                )

                def _failing_peer(ctx: dict) -> dict:
                    if ctx["participant"]["id"] == "a2":
                        return {"ok": False, "error": "timeout", "reply": "error"}
                    return {"ok": True, "reply": "Only survivor\nVERDICT: AGREE", "session_id": "sid_a1"}

                res2 = chat.send_planning_message(
                    conversation_id=conv2["id"],
                    content="Design cache",
                    planning_config=cfg,
                    agent_responder=_failing_peer,
                )
                self.assertEqual(res2["outcome"], "solo_fallback")
            finally:
                db.close_all_connections()

    def test_sqlite_connection_pool_and_tool_connectors_ttl_cache(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sf_pool_") as td:
            vol = Path(td) / "WD_BLACK"
            vol.mkdir()
            guard = _make_test_guard(vol)
            db = ControlPlaneDB(guard)
            db.initialize()
            try:
                with db.connection() as c1:
                    id1 = id(c1)
                with db.connection() as c2:
                    id2 = id(c2)
                self.assertEqual(id1, id2, "Thread-local SQLite pool must reuse connection")
            finally:
                db.close_all_connections()

            # Tool connectors TTL cache hit & invalidation on _save_config
            fake_home = Path(td) / "home"
            fake_home.mkdir()
            fake_cfg = Path(td) / "tc.json"
            with mock.patch.object(tc, "HOME_DIR", fake_home), mock.patch.object(tc, "CONFIG_PATH", fake_cfg):
                tc.invalidate_connectors_cache()
                with mock.patch.object(tc, "_discover_host_mcp_servers", wraps=tc._discover_host_mcp_servers) as spy_scan:
                    r1 = tc.list_connectors()
                    r2 = tc.list_connectors()
                    self.assertTrue(r1["ok"] and r2["ok"])
                    self.assertEqual(spy_scan.call_count, 1, "Second list_connectors() should hit 30s TTL cache")
                    tc._save_config({"connectors": {}})
                    tc.list_connectors()
                    self.assertEqual(spy_scan.call_count, 2, "_save_config() must invalidate TTL cache")


class TestP2DAGReadinessNotifierAndRetention(unittest.TestCase):
    def test_run_manager_enforces_dag_readiness_and_wildcard_paths_overlap(self) -> None:
        self.assertTrue(paths_overlap(["src/*.ts"], ["src/index.ts"]))
        self.assertFalse(paths_overlap(["src/*.ts"], ["docs/readme.md"]))

        with tempfile.TemporaryDirectory(prefix="sf_p2_dag_") as td:
            vol = Path(td) / "WD_BLACK"
            vol.mkdir()
            guard = _make_test_guard(vol)
            db = ControlPlaneDB(guard)
            db.initialize()
            try:
                proj_dir = vol / "repo"
                proj_dir.mkdir()
                proj = _insert_project(db, "dag-proj", str(proj_dir))
                _seed_adapters(db, "agy_local")
                governor = ResourceGovernor(db, guard)
                orch = DAGOrchestrator(db, governor)
                wi_a = db.create_work_item(project_id=proj["project_id"], feature_id="F-A", execution_profile="fix", title="A")
                wi_b = db.create_work_item(project_id=proj["project_id"], feature_id="F-B", execution_profile="fix", title="B")
                orch.add_dependency(work_item_id=wi_b["id"], depends_on_work_item_id=wi_a["id"])

                rm = RunManager(db, guard, governor, readiness_check=orch.is_work_item_ready)
                # Enqueue run for wi_b (blocked by wi_a)
                run_b = db.create_run(
                    work_item_id=wi_b["id"],
                    project_id=proj["project_id"],
                    feature_id="F-B",
                    adapter_id="agy_local",
                    execution_profile="fix",
                    repo_root=str(proj_dir),
                    execution_cwd=str(proj_dir),
                    log_dir=str(guard.config.runs_log_dir / "run_b"),
                )
                rm._launch_specs[run_b["id"]] = {
                    "cmd": ["/bin/true"],
                    "cwd": str(proj_dir),
                    "adapter_id": "agy_local",
                }
                with mock.patch.object(rm, "_start_claimed_run") as mock_launch:
                    dispatched = rm.dispatch_queued()
                    self.assertEqual(dispatched, [])
                    mock_launch.assert_not_called()

                    # Mark wi_a DONE -> wi_b becomes ready!
                    with db.transaction() as conn:
                        conn.execute(
                            "UPDATE work_items SET status = ? WHERE id = ?",
                            (WorkItemStatus.DONE.value, wi_a["id"]),
                        )
                    dispatched2 = rm.dispatch_queued()
                    self.assertEqual(dispatched2, [run_b["id"]])
                    mock_launch.assert_called_once()
            finally:
                db.close_all_connections()

    def test_telegram_notifier_cooldown_and_streaming_log_truncation(self) -> None:
        calls: list[dict] = []
        notifier = TelegramExceptionNotifier(
            bot_token="12345:FAKE",
            chat_id="999",
            http_post=lambda url, payload: calls.append(payload) or {"ok": True},
            cooldown_seconds=600.0,
        )
        r1 = notifier.notify_exception(
            category="disk_low",
            project_slug="demo",
            title="Disk low",
            details="WD_BLACK low",
        )
        r2 = notifier.notify_exception(
            category="disk_low",
            project_slug="demo",
            title="Disk low",
            details="WD_BLACK low",
        )
        self.assertTrue(r1["sent"])
        self.assertFalse(r2["sent"])
        self.assertEqual(r2["reason"], "cooldown_active")
        self.assertEqual(len(calls), 1)

        # Streaming >20MB log truncation in RetentionManager
        with tempfile.TemporaryDirectory(prefix="sf_ret_stream_") as td:
            vol = Path(td) / "WD_BLACK"
            vol.mkdir()
            guard = _make_test_guard(vol)
            db = ControlPlaneDB(guard)
            db.initialize()
            try:
                gov = GovernanceStore(db)
                wt = WorktreeManager(guard)
                ret = RetentionManager(db, guard, gov, wt)
                proj_dir = vol / "repo"
                proj_dir.mkdir()
                proj = _insert_project(db, "ret-proj", str(proj_dir))
                _seed_adapters(db, "agy_local")
                wi = db.create_work_item(project_id=proj["project_id"], feature_id="F-R", execution_profile="review", title="R")
                log_dir = guard.config.runs_log_dir / "biglog_run"
                log_dir.mkdir(parents=True)
                run = db.create_run(
                    work_item_id=wi["id"],
                    project_id=proj["project_id"],
                    feature_id="F-R",
                    adapter_id="agy_local",
                    execution_profile="review",
                    repo_root=str(proj_dir),
                    execution_cwd=str(proj_dir),
                    log_dir=str(log_dir),
                )
                db.transition_run_execution(run["id"], ExecutionStatus.CLAIMED)
                db.transition_run_execution(run["id"], ExecutionStatus.STARTING)
                db.transition_run_execution(run["id"], ExecutionStatus.RUNNING)
                db.transition_run_execution(run["id"], ExecutionStatus.SUCCEEDED)

                big_log = log_dir / "stdout.log"
                chunk = b"A" * (1024 * 1024)
                with open(big_log, "wb") as f:
                    for _ in range(21):
                        f.write(chunk)
                    f.write(b"\nTAIL_SENTINEL_LINE\n")

                rep = ret.run_retention(project_id=proj["project_id"], dry_run=False)
                self.assertEqual(rep["truncated_log_files_count"], 1)
                self.assertLessEqual(big_log.stat().st_size, 20 * 1024 * 1024)
                tail_content = big_log.read_bytes()[-100:]
                self.assertIn(b"TAIL_SENTINEL_LINE", tail_content)
            finally:
                db.close_all_connections()


if __name__ == "__main__":
    unittest.main()
