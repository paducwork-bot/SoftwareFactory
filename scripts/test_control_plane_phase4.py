#!/usr/bin/env python3
"""Phase 4 Checkpoint Test Suite — DAG Orchestration, Routines, Telegram Alerts, Learning & API Security.

Covers:
  - Migration 004 (`work_item_dependencies` DAG): cycle detection (`CycleDetectedError`),
    finish_to_start & artifact readiness ordering
  - Multi-Run Orchestration: parallel dispatch for non-overlapping features vs file-ownership
    overlap conflict blocking (`blocked_by_path_conflict`)
  - Resource-Aware Scheduling: defers scheduled/proactive work & maintenance routines when host
    RAM pressure != normal or heavy workloads (Chrome/Docker/FFmpeg) are active
  - Telegram Exception Notifier: exception-only filtering, secret redaction, and verified exclusion
    of `SF_TELEGRAM_BOT_TOKEN` from `run_shim.build_allowlisted_env`
  - Continuous Engineering Improvement (`LearningSignalExtractor`): proposal-only digest mined from
    `override_agent_review` entries & recurring failure fingerprints
  - Full Phase 2/3/4 HTTP REST API integration & Auth/CSRF enforcement (`DashboardHandler`)
"""

from __future__ import annotations

import io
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
from test_control_plane_cp1 import _make_test_guard  # noqa: E402
from test_control_plane_phase2 import _init_sample_git_project  # noqa: E402
from control_plane.contracts import CycleDetectedError, ExecutionStatus, WorkItemStatus  # noqa: E402
from control_plane.db import ControlPlaneDB  # noqa: E402
from control_plane.governance_store import GovernanceStore  # noqa: E402
from control_plane.orchestrator import DAGOrchestrator, paths_overlap  # noqa: E402
from control_plane.proactive_observer import ProactiveObserver  # noqa: E402
from control_plane.resource_governor import GovernorThresholds, ResourceGovernor  # noqa: E402
from control_plane.retention import RetentionManager  # noqa: E402
from control_plane.routines import (  # noqa: E402
    LearningSignalExtractor,
    RoutineRunner,
    TelegramExceptionNotifier,
)
from control_plane.run_shim import build_allowlisted_env  # noqa: E402
from control_plane.runtime import ControlPlaneRuntime  # noqa: E402
from control_plane.sandbox import SandboxGate  # noqa: E402
from control_plane.worktree_manager import WorktreeManager  # noqa: E402


def _dispatch_handler(
    handler_cls,
    method: str,
    path: str,
    *,
    headers: dict[str, str] | None = None,
    body: bytes = b"",
    client_ip: str = "127.0.0.1",
) -> tuple[int, dict[str, str], bytes]:
    from email.message import Message

    h = handler_cls.__new__(handler_cls)
    h.client_address = (client_ip, 54321)
    h.command = method
    h.path = path
    h.request_version = "HTTP/1.1"
    h.requestline = f"{method} {path} HTTP/1.1"
    h.close_connection = True
    msg = Message()
    for k, v in (headers or {}).items():
        msg[k] = v
    if body and "Content-Length" not in msg:
        msg["Content-Length"] = str(len(body))
    h.headers = msg
    h.rfile = io.BytesIO(body)
    h.wfile = io.BytesIO()
    h.log_message = lambda *a, **kw: None  # type: ignore

    if method == "GET":
        h.do_GET()
    elif method == "POST":
        h.do_POST()
    else:
        raise ValueError(method)

    raw = h.wfile.getvalue()
    head, _, resp_body = raw.partition(b"\r\n\r\n")
    lines = head.decode("iso-8859-1", errors="replace").split("\r\n")
    status = int(lines[0].split(" ", 2)[1])
    resp_hdrs: dict[str, str] = {}
    for ln in lines[1:]:
        if ":" in ln:
            k, v = ln.split(":", 1)
            resp_hdrs[k.strip().lower()] = v.strip()
    return status, resp_hdrs, resp_body


class TestPhase4AutonomousOperations(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="sf_phase4_")
        self.vol = Path(self._tmp.name) / "WD_BLACK"
        self.vol.mkdir()
        self.guard = _make_test_guard(self.vol)
        self.db = ControlPlaneDB(self.guard)
        self.applied = self.db.initialize()
        self.gov = GovernanceStore(self.db)
        self.wt = WorktreeManager(self.guard)
        self.probe_state = {
            "ram_available_mb": 12000,
            "swap_used_mb": 0,
            "cpu_load_1m": 1.2,
            "wd_black_free_gb": 500.0,
            "heavy_workloads": [],
        }
        self.governor = ResourceGovernor(
            self.db,
            self.guard,
            host_probe=lambda: dict(self.probe_state),
        )
        self.db.upsert_adapter_capability(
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

        self.proj_dir = self.vol / "projects" / "products" / "delta"
        _init_sample_git_project(self.proj_dir)
        with self.db.transaction() as conn:
            conn.execute(
                """
                INSERT INTO projects_ref(project_id, slug, display_name, canonical_path, status, updated_at)
                VALUES ('proj_delta', 'delta', 'delta', ?, 'active', '2026-12-01T00:00:00Z')
                """,
                (str(self.proj_dir),),
            )

        self.orch = DAGOrchestrator(self.db, self.governor)

    def tearDown(self) -> None:
        self.db.close_all_connections()
        self._tmp.cleanup()

    def test_dag_cycle_detection_and_topological_readiness(self) -> None:
        self.assertIn(4, self.applied)

        wi_a = self.db.create_work_item(
            project_id="proj_delta", feature_id="feat.a", execution_profile="fix", title="Step A"
        )
        wi_b = self.db.create_work_item(
            project_id="proj_delta", feature_id="feat.b", execution_profile="fix", title="Step B"
        )
        wi_c = self.db.create_work_item(
            project_id="proj_delta", feature_id="feat.b", execution_profile="review", title="Step C"
        )

        # Self-cycle rejected
        with self.assertRaises(CycleDetectedError):
            self.orch.add_dependency(work_item_id=wi_a["id"], depends_on_work_item_id=wi_a["id"])

        # Valid chain: C -> B -> A
        self.orch.add_dependency(work_item_id=wi_b["id"], depends_on_work_item_id=wi_a["id"])
        self.orch.add_dependency(work_item_id=wi_c["id"], depends_on_work_item_id=wi_b["id"])

        # Transitive cycle A -> C rejected!
        with self.assertRaises(CycleDetectedError):
            self.orch.add_dependency(work_item_id=wi_a["id"], depends_on_work_item_id=wi_c["id"])

        # Initially only A is ready
        dag0 = self.orch.get_dag(project_id="proj_delta")
        self.assertEqual(dag0["ready_work_item_ids"], [wi_a["id"]])
        self.assertIn(wi_b["id"], dag0["waiting_by_deps"])
        self.assertIn(wi_c["id"], dag0["waiting_by_deps"])

        # Complete A -> B becomes ready, C still waiting on B
        with self.db.transaction() as conn:
            conn.execute("UPDATE work_items SET status = 'done' WHERE id = ?", (wi_a["id"],))
        dag1 = self.orch.get_dag(project_id="proj_delta")
        self.assertEqual(dag1["ready_work_item_ids"], [wi_b["id"]])
        self.assertIn(wi_c["id"], dag1["waiting_by_deps"])

        # Complete B -> C becomes ready!
        with self.db.transaction() as conn:
            conn.execute("UPDATE work_items SET status = 'done' WHERE id = ?", (wi_b["id"],))
        dag2 = self.orch.get_dag(project_id="proj_delta")
        self.assertEqual(dag2["ready_work_item_ids"], [wi_c["id"]])

    def test_parallel_dispatch_file_ownership_and_resource_aware_deferral(self) -> None:
        self.assertTrue(paths_overlap(["src/feat_a/"], ["src/feat_a/calc.py"]))
        self.assertFalse(paths_overlap(["src/feat_a/"], ["src/feat_b/"]))

        wi_a = self.db.create_work_item(
            project_id="proj_delta", feature_id="feat.a", execution_profile="fix",
            title="Fix A", origin_surface="feature",
        )
        wi_a_overlap = self.db.create_work_item(
            project_id="proj_delta", feature_id="feat.a", execution_profile="fix",
            title="Fix A Overlap", origin_surface="feature",
        )
        wi_b = self.db.create_work_item(
            project_id="proj_delta", feature_id="feat.b", execution_profile="fix",
            title="Fix B", origin_surface="feature",
        )
        wi_sched = self.db.create_work_item(
            project_id="proj_delta", feature_id="feat.b", execution_profile="review",
            title="Scheduled Observe", origin_surface="schedule",
        )

        # Normal pressure (RAM >= 4 GB, uncapped): A, B, and scheduled review dispatch in parallel; A_overlap is blocked by path conflict!
        plan1 = self.orch.plan_parallel_dispatch(project_id="proj_delta")
        disp_ids = [w["id"] for w in plan1["dispatchable"]]
        self.assertEqual(disp_ids, [wi_a["id"], wi_b["id"], wi_sched["id"]])
        self.assertEqual([x["work_item_id"] for x in plan1["blocked_by_path_conflict"]], [wi_a_overlap["id"]])

        # Default policy (RAM > 4 GB): Chrome automation does NOT block or throttle!
        self.probe_state["heavy_workloads"] = ["chrome-automation"]
        plan_chrome_ok = self.orch.plan_parallel_dispatch(project_id="proj_delta")
        self.assertEqual([w["id"] for w in plan_chrome_ok["dispatchable"]], [wi_a["id"], wi_b["id"], wi_sched["id"]])

        # Explicit strict threshold (throttle_on_heavy_workloads=True, bg_warn=1): scheduled item MUST be deferred
        # and background quota caps concurrent feature work items to 1!
        strict_gov = ResourceGovernor(
            self.db,
            self.guard,
            thresholds=GovernorThresholds(throttle_on_heavy_workloads=True, background_warn_max_runs=1),
            host_probe=lambda: dict(self.probe_state),
        )
        strict_orch = DAGOrchestrator(self.db, strict_gov)
        plan2 = strict_orch.plan_parallel_dispatch(project_id="proj_delta")
        deferred_ids2 = [x["work_item_id"] for x in plan2["deferred_resource"]]
        self.assertIn(wi_sched["id"], deferred_ids2)
        self.assertEqual(plan2["admitted_background_concurrency"], 1)
        self.assertEqual([w["id"] for w in plan2["dispatchable"]], [wi_a["id"]])
        self.assertIn(wi_b["id"], deferred_ids2)

        # RAM <= 4 GB -> critical (admitted=0): ALL new items are deferred!
        self.probe_state["ram_available_mb"] = 3500
        plan3 = self.orch.plan_parallel_dispatch(project_id="proj_delta")
        self.assertEqual(plan3["dispatchable"], [])
        self.assertEqual(plan3["admitted_concurrency"], 0)

    def test_routines_resource_deferral_telegram_notifier_and_learning_digest(self) -> None:
        sent_payloads: list[tuple[str, dict]] = []

        def fake_post(url: str, payload: dict) -> dict:
            sent_payloads.append((url, payload))
            return {"ok": True}

        notifier = TelegramExceptionNotifier(
            bot_token="123456:TEST_BOT_TOKEN",
            chat_id="-100999",
            http_post=fake_post,
        )

        # 1) Telegram exception-only filtering & secret redaction
        non_exc = notifier.notify_exception(
            category="routine_ok", project_slug="delta", title="All good", details="noop"
        )
        self.assertFalse(non_exc["sent"])
        self.assertEqual(len(sent_payloads), 0)

        exc_res = notifier.notify_exception(
            category="work_item_blocked",
            project_slug="delta",
            feature_id="feat.a",
            run_id="run_123",
            title="Blocked by H3",
            details="Leaked token sk-secretvalue1234567890 must never leave host!",
        )
        self.assertTrue(exc_res["sent"])
        self.assertEqual(len(sent_payloads), 1)
        self.assertNotIn("sk-secretvalue1234567890", sent_payloads[0][1]["text"])
        self.assertIn("[REDACTED_API_KEY]", sent_payloads[0][1]["text"])

        # 2) Verify SF_TELEGRAM_BOT_TOKEN is NEVER leaked into agent CLI env allowlist!
        with mock.patch.dict(os.environ, {"SF_TELEGRAM_BOT_TOKEN": "999:SUPER_SECRET", "SF_TELEGRAM_CHAT_ID": "42"}):
            agent_env = build_allowlisted_env(
                run_id="run_env_chk",
                adapter_id="codex_local",
                adapter_env_keys=["OPENAI_API_KEY"],
                env_overrides=None,
                run_scratch_dir=str(self.vol / "System/Temp/scratch"),
                volume_root=str(self.vol),
            )
        self.assertNotIn("SF_TELEGRAM_BOT_TOKEN", agent_env)
        self.assertNotIn("SF_TELEGRAM_CHAT_ID", agent_env)

        # 3) RoutineRunner resource-aware deferral vs normal execution
        obs = ProactiveObserver(self.db, self.gov, sf_root=SF_ROOT)
        ret = RetentionManager(self.db, self.guard, self.gov, self.wt)
        gate = SandboxGate(enabled=True, volume_root=self.vol)
        routines = RoutineRunner(self.db, self.gov, self.governor, obs, ret, gate, notifier=notifier)

        # Physical RAM <= 4 GB -> critical -> defers maintenance
        self.probe_state["ram_available_mb"] = 4096
        def_rep = routines.run_maintenance_cycle(project_slug="delta")
        self.assertTrue(def_rep["deferred"])

        # Physical RAM > 4 GB -> runs cleanly even with background Chrome active
        self.probe_state["ram_available_mb"] = 8192
        self.probe_state["heavy_workloads"] = ["chrome-automation"]
        ok_rep = routines.run_maintenance_cycle(project_slug="delta", attempt_proactive_repair=True)
        self.assertFalse(ok_rep["deferred"])
        self.assertEqual(len(ok_rep["projects"]), 1)
        self.assertIn("blocked_ac26", ok_rep["projects"][0]["proactive_repair_gate"])

        # 4) LearningSignalExtractor: proposal-only digest from override_agent_review + recurring failures
        (self.proj_dir / "project-os/verification/reviews/feat.a.review.json").write_text(
            json.dumps({
                "featureId": "feat.a",
                "history": [
                    {"timestamp": "2026-12-01T10:00:00Z", "actor": "human", "action": "override_agent_review", "summary": "False positive on rate limit"}
                ],
            }),
            encoding="utf-8",
        )
        wi = self.db.create_work_item(
            project_id="proj_delta", feature_id="feat.a", execution_profile="fix", title="Repeated fail"
        )
        for _ in range(2):
            r = self.db.create_run(
                work_item_id=wi["id"], project_id="proj_delta", feature_id="feat.a",
                execution_profile="fix", adapter_id="codex_local",
                repo_root=str(self.proj_dir), execution_cwd=str(self.proj_dir),
                log_dir=str(self.guard.config.runs_log_dir),
            )
            self.db.transition_run_execution(r["id"], ExecutionStatus.CLAIMED.value)
            self.db.transition_run_execution(r["id"], ExecutionStatus.STARTING.value)
            self.db.transition_run_execution(r["id"], ExecutionStatus.RUNNING.value)
            self.db.transition_run_execution(
                r["id"],
                ExecutionStatus.FAILED.value,
                fields={"error_family": "verification_failed", "error_fingerprint": "fp_repeat_001"},
            )

        extractor = LearningSignalExtractor(self.db, sf_root=SF_ROOT)
        digest = extractor.build_digest(project_slug="delta")
        self.assertTrue(digest["proposal_only"])
        self.assertEqual(digest["review_overrides_count"], 1)
        self.assertEqual(len(digest["recurring_failures"]), 1)
        self.assertGreaterEqual(len(digest["recommendations"]), 2)
        self.assertTrue(all(r["proposal_only"] for r in digest["recommendations"]))

    def test_phase2_3_4_http_api_routes_and_csrf_auth_hardening(self) -> None:
        cp = ControlPlaneRuntime(sf_root=SF_ROOT, storage_guard=self.guard, db=self.db, use_sandbox=False)
        cp._initialized = True  # Use seeded test projects_ref without overwriting from manifest
        secret = "phase4_test_secret"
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
                # 1) Unauthenticated GET /api/kpi/summary -> 401
                st, _, _ = _dispatch_handler(_TestHandler, "GET", "/api/kpi/summary")
                self.assertEqual(st, 401)

                # 2) Authenticated POST /api/projects/delta/policy WITHOUT CSRF header -> 403
                no_csrf = {k: v for k, v in auth_headers.items() if k != "X-SF-Requested-With"}
                st, _, _ = _dispatch_handler(
                    _TestHandler, "POST", "/api/projects/delta/policy",
                    headers=no_csrf, body=json.dumps({"approval_mode": "auto_approve_low_risk"}).encode(),
                )
                self.assertEqual(st, 403)

                # 3) Authenticated POST /api/projects/delta/policy WITH CSRF -> 200
                st, _, body = _dispatch_handler(
                    _TestHandler, "POST", "/api/projects/delta/policy",
                    headers=auth_headers, body=json.dumps({"approval_mode": "auto_approve_low_risk", "max_auto_merge_files": 3}).encode(),
                )
                self.assertEqual(st, 200, body)
                self.assertEqual(json.loads(body)["policy"]["max_auto_merge_files"], 3)

                # 4) Create Conversation + send message via HTTP API
                st, _, body = _dispatch_handler(
                    _TestHandler, "POST", "/api/projects/delta/conversations",
                    headers=auth_headers, body=json.dumps({"feature_id": "feat.a", "title": "API Chat"}).encode(),
                )
                self.assertEqual(st, 201, body)
                cid = json.loads(body)["conversation"]["id"]

                st, _, body = _dispatch_handler(
                    _TestHandler, "POST", f"/api/conversations/{cid}/messages",
                    headers=auth_headers, body=json.dumps({"content": "Explain calc.py", "mode": "qa"}).encode(),
                )
                self.assertEqual(st, 200, body)
                self.assertEqual(json.loads(body)["route_mode"], "qa")

                # 5) KPI Summary, DAG, Learning Digest, Sandbox Status -> 200
                for ep in ("/api/kpi/summary?project=delta", "/api/orchestration/dag?project=delta", "/api/learning/digest?project=delta", "/api/sandbox/status"):
                    st, _, body = _dispatch_handler(_TestHandler, "GET", ep, headers=auth_headers)
                    self.assertEqual(st, 200, f"{ep}: {body}")
                    self.assertTrue(json.loads(body)["ok"])
        finally:
            cp.shutdown()


if __name__ == "__main__":
    unittest.main()
