#!/usr/bin/env python3
"""API & SSE Contract Tests locking HTTP statuses, JSON keys, SSE event order,
and facade compatibility before & after Phase 3 incremental backend modularization.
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

import cli_adapters  # noqa: E402
import server as dash_server  # noqa: E402
import tool_connectors  # noqa: E402
from control_plane.resource_governor import GovernorThresholds, ResourceGovernor  # noqa: E402
from control_plane.runtime import ControlPlaneRuntime  # noqa: E402
from test_control_plane_cp1 import _make_test_guard  # noqa: E402
from test_control_plane_phase4 import _dispatch_handler  # noqa: E402


def _parse_sse_frames(raw_bytes: bytes) -> list[dict]:
    """Parse standard text/event-stream bytes into ordered frame dicts."""
    frames: list[dict] = []
    cur: dict = {}
    for line in raw_bytes.decode("utf-8", errors="replace").splitlines():
        if not line.strip():
            if cur:
                frames.append(cur)
                cur = {}
            continue
        if line.startswith(":"):
            continue
        if ":" in line:
            k, v = line.split(":", 1)
            k = k.strip()
            v = v.lstrip(" ")
            if k == "data":
                try:
                    cur["data"] = json.loads(v)
                except json.JSONDecodeError:
                    cur["data"] = v
            elif k == "id":
                cur["id"] = int(v) if v.isdigit() else v
            else:
                cur[k] = v
    if cur:
        frames.append(cur)
    return frames


class TestBackendApiAndSseContracts(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="sf_contracts_")
        self.vol = Path(self._tmp.name) / "WD_BLACK"
        self.vol.mkdir()
        self.guard = _make_test_guard(self.vol)
        self.cp = ControlPlaneRuntime(sf_root=SF_ROOT, storage_guard=self.guard, use_sandbox=False)
        self.cp.governor = ResourceGovernor(
            self.cp.db,
            self.guard,
            thresholds=GovernorThresholds(normal_max_runs=2, warn_max_runs=1, critical_max_runs=0),
            host_probe=lambda: {
                "ram_available_mb": 10000,
                "swap_used_mb": 256,
                "cpu_load_1m": 1.0,
                "wd_black_free_gb": 500.0,
                "heavy_workloads": [],
            },
        )
        self.cp.run_manager.governor = self.cp.governor
        self.cp.chat.governor = self.cp.governor
        self.cp.governor.set_external_active_provider(
            lambda: {r["id"] for r in self.cp.run_manager._list_non_terminal_active_runs()}
        )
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
        self._saved_jobs = dict(dash_server._CHAT_JOBS)
        with dash_server._CHAT_JOBS_LOCK:
            dash_server._CHAT_JOBS.clear()
        self._prev_override = dash_server.DashboardHandler._control_plane_override
        dash_server.DashboardHandler._control_plane_override = self.cp
        self.csrf = {"X-SF-Requested-With": "SoftwareFactory", "Content-Type": "application/json"}

    def tearDown(self) -> None:
        dash_server.DashboardHandler._control_plane_override = self._prev_override
        self.cp.shutdown()
        with dash_server._CHAT_JOBS_LOCK:
            dash_server._CHAT_JOBS.clear()
            dash_server._CHAT_JOBS.update(self._saved_jobs)
        self._tmp.cleanup()

    def test_01_chat_http_and_sse_event_order_stage_turn_complete_done(self) -> None:
        """Lock Chat HTTP statuses, JSON keys, and exact SSE order: snapshot -> stage -> turn_complete -> done."""
        with mock.patch.object(dash_server, "_load_auth_config", return_value=("", "")):
            # 1) Create conversation
            st, _, raw = _dispatch_handler(
                dash_server.DashboardHandler,
                "POST",
                "/api/projects/factory/conversations",
                headers=self.csrf,
                body=json.dumps({"title": "Contract SSE Test"}).encode(),
            )
            self.assertEqual(st, 201, raw)
            cdata = json.loads(raw)
            self.assertTrue(cdata["ok"])
            cid = cdata["conversation"]["id"]

            # 2) List & detail contract keys
            st_l, _, raw_l = _dispatch_handler(dash_server.DashboardHandler, "GET", "/api/conversations")
            self.assertEqual(st_l, 200)
            ldata = json.loads(raw_l)
            for k in ("ok", "conversations", "host", "volume"):
                self.assertIn(k, ldata)

            st_d, _, raw_d = _dispatch_handler(dash_server.DashboardHandler, "GET", f"/api/conversations/{cid}")
            self.assertEqual(st_d, 200)
            ddata = json.loads(raw_d)
            for k in ("ok", "conversation", "messages", "adapter_sessions", "active_job", "last_interrupted_job"):
                self.assertIn(k, ddata)

            # 3) Async chat turn with live stage progress + queued follow-up -> verify SSE order stage -> turn_complete -> done
            turn1_started = threading.Event()
            allow_turn1_done = threading.Event()
            sse_connected = threading.Event()

            def _fake_send(**kwargs):
                qa_cb = kwargs.get("qa_responder")
                content = kwargs["content"]
                if content == "Turn A":
                    turn1_started.set()
                    sse_connected.wait(timeout=3.0)
                    # Emit a stage progress event through the real job ring buffer
                    with dash_server._CHAT_JOBS_LOCK:
                        job_obj = next(iter(dash_server._CHAT_JOBS.values()))
                        job_obj["stage"] = "Đang phân tích mã nguồn..."
                        dash_server._push_chat_job_event_locked(
                            job_obj, "stage", {"stage": job_obj["stage"], "steps": 1, "preview": ""}
                        )
                    allow_turn1_done.wait(timeout=3.0)
                _ = qa_cb
                return {"ok": True, "route_mode": "auto", "execution_mode": "auto", "model": "gpt-contract"}

            sse_result: dict = {}

            def _read_sse(jid: str):
                sse_connected.set()
                st_s, hdr_s, body_s = _dispatch_handler(
                    dash_server.DashboardHandler,
                    "GET",
                    f"/api/conversations/{cid}/jobs/{jid}/stream",
                )
                sse_result["status"] = st_s
                sse_result["headers"] = hdr_s
                sse_result["frames"] = _parse_sse_frames(body_s)

            with mock.patch.object(self.cp.chat, "send_message", side_effect=_fake_send):
                st_m, _, raw_m = _dispatch_handler(
                    dash_server.DashboardHandler,
                    "POST",
                    f"/api/conversations/{cid}/messages",
                    headers=self.csrf,
                    body=json.dumps({"content": "Turn A", "mode": "auto", "async": True, "live_cli": False}).encode(),
                )
                self.assertEqual(st_m, 202, raw_m)
                mdata = json.loads(raw_m)
                self.assertTrue(mdata["ok"])
                self.assertTrue(mdata["async"])
                jid = mdata["job"]["job_id"]
                self.assertTrue(turn1_started.wait(timeout=3.0))

                # Connect SSE subscriber while job is running
                t_sse = threading.Thread(target=_read_sse, args=(jid,))
                t_sse.start()
                self.assertTrue(sse_connected.wait(timeout=3.0))
                time.sleep(0.08)

                # Queue follow-up mid-turn via HTTP API
                st_q, _, raw_q = _dispatch_handler(
                    dash_server.DashboardHandler,
                    "POST",
                    f"/api/conversations/{cid}/messages",
                    headers=self.csrf,
                    body=json.dumps({
                        "content": "Turn B followup",
                        "mode": "auto",
                        "async": True,
                        "queue_if_busy": True,
                        "live_cli": False,
                    }).encode(),
                )
                self.assertEqual(st_q, 202, raw_q)
                qdata = json.loads(raw_q)
                self.assertTrue(qdata["queued"])
                self.assertEqual(qdata["job"]["queued_count"], 1)

                allow_turn1_done.set()
                t_sse.join(timeout=6.0)

            self.assertEqual(sse_result.get("status"), 200)
            self.assertIn("text/event-stream", sse_result["headers"].get("content-type", ""))
            events = [f.get("event") for f in sse_result["frames"]]
            self.assertEqual(events[0], "snapshot")
            self.assertEqual(events[-1], "done")
            # Contract: stage -> turn_complete -> done strictly ordered!
            self.assertIn("stage", events)
            self.assertIn("turn_complete", events)
            self.assertLess(events.index("stage"), events.index("turn_complete"))
            self.assertLess(events.index("turn_complete"), events.index("done"))
            done_data = sse_result["frames"][-1]["data"]
            self.assertEqual(done_data["status"], "completed")
            self.assertEqual(done_data["dropped_queued_count"], 0)

            # 4) Rename, archive, and 404 contracts
            st_r, _, raw_r = _dispatch_handler(
                dash_server.DashboardHandler,
                "POST",
                f"/api/conversations/{cid}/rename",
                headers=self.csrf,
                body=json.dumps({"title": "Renamed Contract"}).encode(),
            )
            self.assertEqual(st_r, 200)
            self.assertEqual(json.loads(raw_r)["conversation"]["title"], "Renamed Contract")

            st_a, _, raw_a = _dispatch_handler(
                dash_server.DashboardHandler,
                "POST",
                f"/api/conversations/{cid}/archive",
                headers=self.csrf,
                body=b"{}",
            )
            self.assertEqual(st_a, 200)
            self.assertEqual(json.loads(raw_a)["conversation"]["status"], "archived")

            st_404, _, _ = _dispatch_handler(
                dash_server.DashboardHandler, "GET", f"/api/conversations/{cid}/jobs/nonexistent"
            )
            self.assertEqual(st_404, 404)

    def test_02_control_plane_http_route_contracts(self) -> None:
        with mock.patch.object(dash_server, "_load_auth_config", return_value=("", "")):
            get_contracts = {
                "/api/control-plane/status": ("ok", "volume", "governor", "sandbox_gate", "active_runs", "active_slots", "verified_adapters"),
                "/api/adapters/capabilities": ("ok", "adapters"),
                "/api/runs": ("ok", "runs", "active_runs"),
                "/api/runs/active": ("ok", "active_runs", "count"),
                "/api/findings": ("ok", "findings"),
                "/api/sandbox/status": ("ok", "sandbox_enabled", "sandbox_verified", "unattended_repair_gate_open"),
                "/api/kpi/summary": ("ok", "totals"),
                "/api/orchestration/dag": ("ok", "nodes", "edges"),
                "/api/learning/digest": ("ok", "proposal_only", "recommendations"),
                "/api/projects/factory/policy": ("ok", "project", "policy"),
            }
            for ep, required_keys in get_contracts.items():
                st, _, raw = _dispatch_handler(dash_server.DashboardHandler, "GET", ep)
                self.assertEqual(st, 200, f"{ep} -> {st}: {raw}")
                data = json.loads(raw)
                for k in required_keys:
                    self.assertIn(k, data, f"{ep} missing key {k}")

            # POST /api/context/preview & POST /api/sandbox/verify contracts
            st_ctx, _, raw_ctx = _dispatch_handler(
                dash_server.DashboardHandler,
                "POST",
                "/api/context/preview",
                headers=self.csrf,
                body=json.dumps({"project": "factory", "token_budget": 3000}).encode(),
            )
            self.assertEqual(st_ctx, 200, raw_ctx)
            self.assertIn("compiled", json.loads(raw_ctx))

            st_sb, _, raw_sb = _dispatch_handler(
                dash_server.DashboardHandler,
                "POST",
                "/api/sandbox/verify",
                headers=self.csrf,
                body=b"{}",
            )
            self.assertEqual(st_sb, 200, raw_sb)
            sb_data = json.loads(raw_sb)
            self.assertTrue(sb_data["ok"])
            self.assertIn("report", sb_data)
            self.assertIn("status", sb_data)

    def test_03_projects_and_storage_http_route_contracts(self) -> None:
        with mock.patch.object(dash_server, "_load_auth_config", return_value=("", "")):
            for ep in ("/api/projects", "/api/standards"):
                st, _, raw = _dispatch_handler(dash_server.DashboardHandler, "GET", ep)
                self.assertEqual(st, 200, f"{ep} -> {st}: {raw}")
                self.assertIsInstance(json.loads(raw), list, f"{ep} must return JSON list")

            st_rel, _, raw_rel = _dispatch_handler(dash_server.DashboardHandler, "GET", "/api/releases")
            self.assertEqual(st_rel, 200)
            self.assertIsInstance(json.loads(raw_rel), dict)

            for ep, keys in (
                ("/api/knowledge", ("lessons", "patterns", "tech_radar", "postmortems")),
                ("/api/dashboard/summary", ("ok", "factory", "projects_summary", "storage", "control_plane")),
                ("/api/storage/summary", ("volumes", "guard", "internal_exception", "scanned_at")),
                ("/api/health", ("checks", "passed", "total", "quality", "project_health")),
                ("/api/features", ("projects",)),
                ("/api/projects/factory/files?limit=20", ("ok", "project", "files")),
            ):
                st, _, raw = _dispatch_handler(dash_server.DashboardHandler, "GET", ep)
                self.assertEqual(st, 200, f"{ep} -> {st}: {raw}")
                data = json.loads(raw)
                for k in keys:
                    self.assertIn(k, data, f"{ep} missing key {k}")

            # Storage Guard summary contract includes separated unverified & non_passing_checks
            st_s, _, raw_s = _dispatch_handler(dash_server.DashboardHandler, "GET", "/api/storage/summary")
            gs = json.loads(raw_s)["guard"]["summary"]
            for k in ("passed", "unverified", "accepted", "warnings", "leaks_count", "total", "overall_status", "non_passing_checks"):
                self.assertIn(k, gs)

    def test_04_adapter_and_connector_facade_reexports_contract(self) -> None:
        """Ensure root modules keep full backward-compatible facade exports during modularization."""
        for attr in (
            "normalize_execution_mode",
            "build_command",
            "parse_cli_output",
            "_extract_text_from_obj",
            "_extract_usage_from_obj",
            "_format_agy_tool_progress",
            "_extract_progress_event",
            "_BoundedStreamCapture",
            "_compute_timeout_bounds",
            "_probe_process_group_liveness",
            "_parse_ps_cputime",
            "_format_timeout_error",
            "_WarmAgyWorker",
            "PersistentAgySessionPool",
            "shutdown_persistent_sessions",
            "compact_agy_conversation",
            "execute_prompt",
            "list_adapters",
            "save_adapter_config",
            "test_environment",
        ):
            self.assertTrue(hasattr(cli_adapters, attr), f"cli_adapters missing re-export: {attr}")

        for attr in (
            "_normalize_mcp_entry",
            "_discover_host_mcp_servers",
            "_discover_host_plugins_and_skills",
            "_probe_stdio_mcp",
            "_probe_http_mcp",
            "_upsert_codex_toml_mcp",
            "generate_all_snippets",
            "_resolve_pyrogram_python",
            "_probe_telegram_bot_token",
            "_probe_telegram_mtproto_profile",
            "start_telegram_mtproto_auth",
            "verify_telegram_mtproto_auth",
            "list_connectors",
            "save_connector_config",
            "create_custom_connector",
            "delete_custom_connector",
            "import_mcp_json",
            "test_connector",
            "sync_connector_to_agent",
            "get_enabled_tool_env",
            "build_active_tools_context",
        ):
            self.assertTrue(hasattr(tool_connectors, attr), f"tool_connectors missing re-export: {attr}")

    def test_05_no_orphan_conversation_on_rejected_admission_and_discard_empty(self) -> None:
        """Creating a conversation with require_admission must fail cleanly without inserting a row when blocked;
        discard-empty must delete truly empty orphan conversations while protecting non-empty ones."""
        # Switch governor to RAM-gate default with controllable probe
        probe = {
            "ram_available_mb": 3500,
            "swap_used_mb": 0,
            "cpu_load_1m": 1.0,
            "wd_black_free_gb": 500.0,
            "heavy_workloads": [],
        }
        self.cp.governor = ResourceGovernor(
            self.cp.db,
            self.guard,
            thresholds=GovernorThresholds(),
            host_probe=lambda: dict(probe),
        )
        self.cp.chat.governor = self.cp.governor
        self.cp.run_manager.governor = self.cp.governor

        with mock.patch.object(dash_server, "_load_auth_config", return_value=("", "")):
            before = self.cp.chat.list_all_conversations(limit=50)
            # 1) Under 4 GB RAM + require_admission=True -> rejected with 503 and ZERO DB row created!
            st_rej, hdrs_rej, raw_rej = _dispatch_handler(
                dash_server.DashboardHandler,
                "POST",
                "/api/projects/factory/conversations",
                headers=self.csrf,
                body=json.dumps({
                    "title": "Should Not Exist",
                    "session_mode": "planning",
                    "require_admission": True,
                }).encode(),
            )
            self.assertEqual(st_rej, 503, raw_rej)
            self.assertIn("retry-after", {k.lower() for k in hdrs_rej.keys()})
            p_rej = json.loads(raw_rej)
            self.assertTrue(p_rej["backpressure"])
            self.assertIn("4.0 GB", p_rej["error"])
            self.assertEqual(len(self.cp.chat.list_all_conversations(limit=50)), len(before))

            # 2) Above 4 GB RAM -> conversation created; discard-empty deletes it + temp attachment folder!
            probe["ram_available_mb"] = 8192
            st_ok, _, raw_ok = _dispatch_handler(
                dash_server.DashboardHandler,
                "POST",
                "/api/projects/factory/conversations",
                headers=self.csrf,
                body=json.dumps({
                    "title": "Orphan Empty Test",
                    "session_mode": "planning",
                    "require_admission": True,
                }).encode(),
            )
            self.assertEqual(st_ok, 201, raw_ok)
            orphan_id = json.loads(raw_ok)["conversation"]["id"]
            att_dir = self.guard.config.review_snapshots_dir / "chat-attachments" / orphan_id
            att_dir.mkdir(parents=True, exist_ok=True)
            (att_dir / "tmp.png").write_bytes(b"fake")

            st_del, _, raw_del = _dispatch_handler(
                dash_server.DashboardHandler,
                "POST",
                f"/api/conversations/{orphan_id}/discard-empty",
                headers=self.csrf,
                body=b"{}",
            )
            self.assertEqual(st_del, 200, raw_del)
            self.assertTrue(json.loads(raw_del)["deleted"])
            self.assertIsNone(self.cp.chat.get_conversation_detail(orphan_id))
            self.assertFalse(att_dir.exists())

            # 3) Non-empty conversation MUST NEVER be deleted by discard-empty!
            st_ok2, _, raw_ok2 = _dispatch_handler(
                dash_server.DashboardHandler,
                "POST",
                "/api/projects/factory/conversations",
                headers=self.csrf,
                body=json.dumps({"title": "Has Messages"}).encode(),
            )
            self.assertEqual(st_ok2, 201, raw_ok2)
            real_id = json.loads(raw_ok2)["conversation"]["id"]
            self.cp.chat.append_message(conversation_id=real_id, sender="human", content="Real message")

            st_keep, _, raw_keep = _dispatch_handler(
                dash_server.DashboardHandler,
                "POST",
                f"/api/conversations/{real_id}/discard-empty",
                headers=self.csrf,
                body=b"{}",
            )
            self.assertEqual(st_keep, 200, raw_keep)
            self.assertFalse(json.loads(raw_keep)["deleted"])
            self.assertIsNotNone(self.cp.chat.get_conversation_detail(real_id))


if __name__ == "__main__":
    unittest.main()
