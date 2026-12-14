#!/usr/bin/env python3
"""Checkpoint 4 Test Suite — Composite-Cursor SSE, Read-Only Review Runner & Tailscale App Security.

Covers:
  - AC-09 + Condition #3:
      (a) Interleaved DB audit events, stdout.log, and stderr.log across mid-stream disconnects & reconnects
      (b) Sent-only cursor advance when write_frame fails AFTER server read ahead (zero lost/duplicated chunks)
      (c) Partial multi-byte UTF-8 chunks split across small buffer boundaries + reconnect
  - AC-10 & AC-11:
      (a) Detached read-only snapshot (`git archive HEAD` + POSIX `a-w`) strips `.git` and `.env`, leaves live repo untouched
      (b) Phase 1 Agent Review enforces `H1 = null`, Hard Gate (cannot be `passed` when H1=null), H3 snapshot check,
          reproducibility provenance, and writes canonical projection to `reviews/<id>.review.json`
      (c) Tampered snapshot causes deterministic H3 failure & `blocked` work item without overwriting review record
  - AC-17:
      (a) Unauthenticated REST & SSE return 401 (spoofed `X-Forwarded-For` does NOT grant auth!)
      (b) Authenticated POST with disallowed Origin or missing `X-SF-Requested-With` returns 403 (CSRF blocked)
      (c) No CORS wildcard `*`; authenticated SSE returns 200 `text/event-stream` with valid Composite Cursor
"""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from email.message import Message
from pathlib import Path

SF_ROOT = Path(__file__).resolve().parent.parent
if str(SF_ROOT / "dashboard") not in sys.path:
    sys.path.insert(0, str(SF_ROOT / "dashboard"))
if str(SF_ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(SF_ROOT / "scripts"))

import server as sf_server  # noqa: E402
from control_plane.contracts import CompositeCursor, ExecutionStatus  # noqa: E402
from control_plane.db import ControlPlaneDB  # noqa: E402
from control_plane.resource_governor import ResourceGovernor  # noqa: E402
from control_plane.review_runner import (  # noqa: E402
    ReviewRunner,
    create_readonly_review_snapshot,
    parse_agent_review_payload,
)
from control_plane.run_manager import RunManager  # noqa: E402
from control_plane.runtime import ControlPlaneRuntime  # noqa: E402
from control_plane.sse import SSEStreamProducer  # noqa: E402
from test_control_plane_cp1 import _make_test_guard  # noqa: E402


def _parse_sse_frames(raw_frames: list[bytes]) -> list[dict]:
    parsed = []
    for raw in raw_frames:
        txt = raw.decode("utf-8")
        if txt.startswith(":"):
            continue
        ev_id = ""
        ev_name = ""
        data_line = ""
        for line in txt.splitlines():
            if line.startswith("id: "):
                ev_id = line[4:].strip()
            elif line.startswith("event: "):
                ev_name = line[7:].strip()
            elif line.startswith("data: "):
                data_line = line[6:].strip()
        if ev_name:
            parsed.append({
                "id": ev_id,
                "event": ev_name,
                "data": json.loads(data_line) if data_line else {},
            })
    return parsed


class TestSSECompositeCursorCondition3(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="sf_cp4_sse_")
        self.vol = Path(self._tmp.name) / "WD_BLACK"
        self.vol.mkdir()
        self.guard = _make_test_guard(self.vol)
        self.db = ControlPlaneDB(self.guard)
        self.db.initialize()
        self.db.upsert_adapter_capability(
            "codex_local",
            cli_version="0.1",
            binary_path=sys.executable,
            supports_readonly=True,
            supports_structured_out=True,
            verification_status="verified",
            production_enabled=True,
        )
        with self.db.transaction() as conn:
            conn.execute(
                """
                INSERT INTO projects_ref(project_id, slug, display_name, canonical_path, status, updated_at)
                VALUES ('proj_sse', 'sse-proj', 'sse-proj', ?, 'active', '2026-12-01T00:00:00Z')
                """,
                (str(self.vol / "proj"),),
            )
        wi = self.db.create_work_item(
            project_id="proj_sse",
            feature_id="f1",
            execution_profile="review",
            title="SSE test",
        )
        self.log_dir = self.guard.config.runs_log_dir / "sse_run_1"
        self.log_dir.mkdir(parents=True, exist_ok=True)
        self.run = self.db.create_run(
            work_item_id=wi["id"],
            project_id="proj_sse",
            feature_id="f1",
            execution_profile="review",
            adapter_id="codex_local",
            repo_root=str(self.vol),
            execution_cwd=str(self.vol),
            log_dir=str(self.log_dir),
        )
        self.db.transition_run_execution(self.run["id"], ExecutionStatus.CLAIMED.value)
        self.db.transition_run_execution(self.run["id"], ExecutionStatus.STARTING.value)
        self.db.transition_run_execution(self.run["id"], ExecutionStatus.RUNNING.value)

    def tearDown(self) -> None:
        self.db.close_all_connections()
        self._tmp.cleanup()

    def test_ac09_cond3_interleaved_db_stdout_stderr_and_unsent_drop_reconnect(self) -> None:
        """Server reads ahead and fails mid-send -> cursor advances ONLY on sent frames; reconnect loses 0 bytes/events."""
        rid = self.run["id"]
        stdout_p = self.log_dir / "stdout.log"
        stderr_p = self.log_dir / "stderr.log"

        # Stage 1: DB events already exist + stdout part 1 + stderr part 1
        stdout_p.write_bytes(b"OUT-LINE-1\nOUT-LINE-2\n")
        stderr_p.write_bytes(b"ERR-LINE-1\n")
        self.db.append_run_event(rid, "metric", {"stage": 1})

        # Stage 2: interleaved DB event + stdout part 2 + stderr part 2 + terminal status
        stdout_p.write_bytes(b"OUT-LINE-1\nOUT-LINE-2\nOUT-LINE-3\n")
        stderr_p.write_bytes(b"ERR-LINE-1\nERR-LINE-2\n")
        self.db.append_run_event(rid, "metric", {"stage": 2})
        self.db.transition_run_execution(rid, ExecutionStatus.SUCCEEDED.value, fields={"exit_code": 0})

        producer = SSEStreamProducer(self.db, chunk_bytes=16, poll_interval_seconds=0.01)

        # Connection #1: accepts 4 frames, then FAILS (BrokenPipeError) on frame #5 AFTER server already read it!
        conn1_frames: list[bytes] = []

        def flaky_writer(frame: bytes) -> bool:
            if len(conn1_frames) >= 4:
                raise BrokenPipeError("client dropped before flush")
            conn1_frames.append(frame)
            return True

        cursor_after_1 = producer.stream_run(rid, start_cursor=CompositeCursor(0, 0, 0), write_frame=flaky_writer)
        parsed1 = _parse_sse_frames(conn1_frames)
        self.assertEqual(len(parsed1), 4)
        # Confirmed cursor MUST equal the exact id of frame #4 (NOT frame #5 which failed to send!)
        self.assertEqual(cursor_after_1.format(), parsed1[-1]["id"])

        # Connection #2: reconnects using client's Last-Event-ID from frame #4, drops again after 3 more frames
        conn2_frames: list[bytes] = []

        def flaky_writer_2(frame: bytes) -> bool:
            if len(conn2_frames) >= 3:
                return False  # Simulate clean write failure returning False
            conn2_frames.append(frame)
            return True

        cursor_after_2 = producer.stream_run(
            rid,
            start_cursor=CompositeCursor.parse(parsed1[-1]["id"]),
            write_frame=flaky_writer_2,
        )
        parsed2 = _parse_sse_frames(conn2_frames)
        self.assertEqual(len(parsed2), 3)
        self.assertEqual(cursor_after_2.format(), parsed2[-1]["id"])

        # Connection #3: reconnects and drains cleanly to run.finished
        conn3_frames: list[bytes] = []
        producer.stream_run(
            rid,
            start_cursor=CompositeCursor.parse(parsed2[-1]["id"]),
            write_frame=lambda f: (conn3_frames.append(f) or True),
        )
        parsed3 = _parse_sse_frames(conn3_frames)
        self.assertEqual(parsed3[-1]["event"], "run.finished")

        all_frames = parsed1 + parsed2 + parsed3
        # Reassemble stdout, stderr, and DB seqs across all 3 connections -> EXACT 100% match, ZERO dupes!
        out_re = "".join(f["data"]["text"] for f in all_frames if f["event"] == "log" and f["data"]["stream"] == "stdout")
        err_re = "".join(f["data"]["text"] for f in all_frames if f["event"] == "log" and f["data"]["stream"] == "stderr")
        db_seqs = [f["data"]["seq"] for f in all_frames if f["data"].get("stream") == "system" and "seq" in f["data"]]

        self.assertEqual(out_re, "OUT-LINE-1\nOUT-LINE-2\nOUT-LINE-3\n")
        self.assertEqual(err_re, "ERR-LINE-1\nERR-LINE-2\n")
        # Strictly sequential with zero duplicates and zero gaps
        self.assertEqual(db_seqs, list(range(1, len(db_seqs) + 1)))

    def test_ac09_cond3_partial_utf8_multibyte_chunks_across_reconnect(self) -> None:
        """Multi-byte Vietnamese UTF-8 split across 17-byte chunks decodes with ZERO corruption across reconnect."""
        rid = self.run["id"]
        original = "Kiểm chứng tiếng Việt 100% — Đạt chuẩn kiểm định độc lập!\nDòng thứ hai: ổ cứng WD_BLACK.\n"
        (self.log_dir / "stdout.log").write_bytes(original.encode("utf-8"))
        self.db.transition_run_execution(rid, ExecutionStatus.SUCCEEDED.value, fields={"exit_code": 0})

        producer = SSEStreamProducer(self.db, chunk_bytes=17, poll_interval_seconds=0.01)
        part1: list[bytes] = []

        def drop_mid(frame: bytes) -> bool:
            if len(part1) >= 6:
                return False
            part1.append(frame)
            return True

        cur1 = producer.stream_run(rid, start_cursor=CompositeCursor(0, 0, 0), write_frame=drop_mid)
        part2: list[bytes] = []
        producer.stream_run(rid, start_cursor=cur1, write_frame=lambda f: (part2.append(f) or True))

        frames = _parse_sse_frames(part1 + part2)
        reassembled = "".join(
            f["data"]["text"] for f in frames if f["event"] == "log" and f["data"]["stream"] == "stdout"
        )
        self.assertEqual(reassembled, original)
        self.assertNotIn("\ufffd", reassembled)


class TestReviewRunnerAndSecurityAC10AC11AC17(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="sf_cp4_rev_")
        self.vol = Path(self._tmp.name) / "WD_BLACK"
        self.vol.mkdir()
        self.guard = _make_test_guard(self.vol)
        self.db = ControlPlaneDB(self.guard)
        self.db.initialize()

        # Build a realistic mini git repo mirroring language-extension layout
        self.repo = self.vol / "projects" / "learning" / "mini-ext"
        (self.repo / "project-os" / "verification" / "features").mkdir(parents=True)
        (self.repo / "project-os" / "verification" / "reviews").mkdir(parents=True)
        (self.repo / "project-os" / "contexts" / "features").mkdir(parents=True)
        (self.repo / "src").mkdir(parents=True)
        (self.repo / "project-os" / "current-state.md").write_text("# Current State\nOK\n", encoding="utf-8")
        (self.repo / "project-os" / "contexts" / "features" / "chat.md").write_text("# Chat Context\n", encoding="utf-8")
        (self.repo / "src" / "chat.ts").write_text("export function chat() { return 'ok'; }\n", encoding="utf-8")
        spec = {
            "version": 1,
            "id": "chat.response",
            "owner": "web",
            "context": "project-os/contexts/features/chat.md",
            "repairPaths": ["src/chat.ts"],
            "status": "covered",
            "flow": [{"id": "send", "path": "src/chat.ts", "next": [], "check": "returns ok"}],
            "scenarios": [{"id": "basic", "lane": "deterministic", "nodes": ["send"], "expect": "returns ok"}],
            "coverage": [{"path": "src/chat.test.ts", "kind": "unit"}],
        }
        (self.repo / "project-os" / "verification" / "features" / "chat.response.json").write_text(
            json.dumps(spec, indent=2), encoding="utf-8"
        )
        # Untracked .env secret that MUST NOT appear inside the read-only snapshot
        (self.repo / ".env").write_text("DATABASE_URL=postgres://secret\n", encoding="utf-8")

        git_bin = "/opt/homebrew/bin/git" if Path("/opt/homebrew/bin/git").is_file() else "/Library/Developer/CommandLineTools/usr/bin/git"
        subprocess.run([git_bin, "-C", str(self.repo), "init", "-q"], check=True)
        subprocess.run([git_bin, "-C", str(self.repo), "config", "user.email", "test@sf.local"], check=True)
        subprocess.run([git_bin, "-C", str(self.repo), "config", "user.name", "SF Test"], check=True)
        subprocess.run([git_bin, "-C", str(self.repo), "add", "src/chat.ts", "project-os"], check=True)
        subprocess.run([git_bin, "-C", str(self.repo), "commit", "-q", "-m", "init"], check=True)

        with self.db.transaction() as conn:
            conn.execute(
                """
                INSERT INTO projects_ref(project_id, slug, display_name, canonical_path, status, updated_at)
                VALUES ('proj_mini_ext', 'mini-ext', 'mini-ext', ?, 'active', '2026-12-01T00:00:00Z')
                """,
                (str(self.repo),),
            )
        self.db.upsert_adapter_capability(
            "codex_local",
            cli_version="0.159.2",
            binary_path=sys.executable,
            supports_streaming=True,
            supports_cancellation=True,
            supports_readonly=True,
            supports_structured_out=True,
            supports_usage_metrics=True,
            verification_status="verified",
            production_enabled=True,
        )

    def tearDown(self) -> None:
        self.db.close_all_connections()
        self._tmp.cleanup()

    def test_ac10_detached_readonly_snapshot_excludes_git_and_env(self) -> None:
        snap = create_readonly_review_snapshot(
            project_dir=self.repo,
            snapshots_root=self.guard.config.review_snapshots_dir,
            snapshot_name="snap_ac10_check",
        )
        sdir: Path = snap["snapshot_dir"]
        self.assertTrue((sdir / "src" / "chat.ts").is_file())
        self.assertFalse((sdir / ".git").exists())
        self.assertFalse((sdir / ".env").exists())
        # POSIX read-only enforcement
        with self.assertRaises(PermissionError):
            (sdir / "pwn.txt").write_text("nope", encoding="utf-8")

    def test_ac10_ac11_review_finalize_h1_null_hard_gate_provenance_and_projection(self) -> None:
        gov = ResourceGovernor(
            self.db,
            self.guard,
            host_probe=lambda: {
                "ram_available_mb": 10000,
                "swap_used_mb": 0,
                "cpu_load_1m": 1.0,
                "wd_black_free_gb": 1500.0,
                "heavy_workloads": [],
            },
        )
        rm = RunManager(self.db, self.guard, gov, poll_interval_seconds=0.04)
        runner = ReviewRunner(self.db, self.guard, rm, sf_root=SF_ROOT, use_sandbox=False)
        try:
            snap = create_readonly_review_snapshot(
                project_dir=self.repo,
                snapshots_root=self.guard.config.review_snapshots_dir,
                snapshot_name="snap_review_flow",
            )
            # Mock CLI claims status="passed" — Hard Gate MUST downgrade since H1=null in Phase 1!
            mock_payload = {
                "status": "passed",
                "gates": {"h1DeterministicPass": True, "h2SecurityInvariants": True, "h3SourceIntegrity": True},
                "breakdown": {"functional": 31, "security": 19, "uxBenchmark": 17, "reliability": 14, "aiQuality": 8},
                "benchmarkStatus": "none",
                "summary": "Reviewed src/chat.ts; clean structure.",
                "findings": [{"severity": "info", "targetType": "node", "targetId": "send", "path": "src/chat.ts", "message": "OK"}],
            }
            cli_out = json.dumps({
                "response": "```sf-agent-review\n" + json.dumps(mock_payload) + "\n```",
                "usage": {"input_tokens": 1200, "output_tokens": 300, "total_tokens": 1500},
                "model": "gpt-5.4",
            })
            run = rm.submit_run(
                project_id="proj_mini_ext",
                feature_id="chat.response",
                execution_profile="review",
                title="Agent Review: chat.response",
                adapter_id="codex_local",
                cmd=[sys.executable, "-c", f"print({cli_out!r})"],
                repo_root=str(self.repo),
                execution_cwd=str(snap["snapshot_dir"]),
                rendered_prompt="review chat.response",
                base_git_commit=snap["base_git_commit"],
                standards_hash="stdhash123",
                context_compiler_version="v1-phase1-review",
                project_os_digest="poshash456",
                policy_snapshot={"phase": 1, "h1_policy": "null_not_assessed"},
                pre_snapshot_digest=snap["pre_snapshot_digest"],
            )
            deadline = time.monotonic() + 8.0
            while time.monotonic() < deadline:
                cur = self.db.get_run(run["id"])
                if cur and cur["execution_status"] == "succeeded":
                    break
                time.sleep(0.04)

            fin = runner.finalize_review_run(run["id"])
            self.assertTrue(fin["ok"])
            detail = self.db.get_run_detail(run["id"])
            self.assertEqual(detail["run"]["verification_status"], "passed")
            self.assertEqual(detail["run"]["total_tokens"], 1500)
            self.assertEqual(detail["work_item"]["status"], "done")
            self.assertEqual(detail["work_item"]["integration_status"], "not_applicable")
            # Provenance recorded in Replay Snapshot (P1 #11)
            self.assertEqual(detail["replay"]["standards_hash"], "stdhash123")
            self.assertEqual(detail["replay"]["project_os_digest"], "poshash456")
            # Canonical projection written to project-os/verification/reviews/chat.response.review.json
            rev_file = self.repo / "project-os" / "verification" / "reviews" / "chat.response.review.json"
            self.assertTrue(rev_file.is_file())
            rev_data = json.loads(rev_file.read_text(encoding="utf-8"))
            self.assertIsNone(rev_data["agentReview"]["gates"]["h1DeterministicPass"])
            self.assertTrue(rev_data["agentReview"]["gates"]["h3SourceIntegrity"])
            self.assertEqual(rev_data["agentReview"]["status"], "needs_fix")  # Hard Gate: not 'passed' while H1=null!
            self.assertEqual(rev_data["agentReview"]["score"], 89.0)
            self.assertEqual(rev_data["history"][-1]["runId"], run["id"])
            # Temp read-only snapshot cleaned up
            self.assertFalse(snap["snapshot_dir"].exists())
        finally:
            rm.shutdown()

    def test_ac10_h3_detects_mutated_snapshot_and_blocks_work_item(self) -> None:
        gov = ResourceGovernor(
            self.db,
            self.guard,
            host_probe=lambda: {
                "ram_available_mb": 10000,
                "swap_used_mb": 0,
                "cpu_load_1m": 1.0,
                "wd_black_free_gb": 1500.0,
                "heavy_workloads": [],
            },
        )
        rm = RunManager(self.db, self.guard, gov, poll_interval_seconds=0.04)
        runner = ReviewRunner(self.db, self.guard, rm, sf_root=SF_ROOT, use_sandbox=False)
        try:
            snap = create_readonly_review_snapshot(
                project_dir=self.repo,
                snapshots_root=self.guard.config.review_snapshots_dir,
                snapshot_name="snap_tamper",
            )
            # Simulate a process tampering with snapshot (chmod u+w then write)
            tamper_script = (
                f"import os, pathlib; p = pathlib.Path({str(snap['snapshot_dir'])!r}); "
                "os.chmod(p, 0o755); (p / 'tampered.txt').write_text('evil'); "
                "print('{\"response\":\"```sf-agent-review\\n{\\\"status\\\":\\\"passed\\\",\\\"gates\\\":{\\\"h2SecurityInvariants\\\":true},\\\"breakdown\\\":{\\\"functional\\\":35}}\\n```\"}')"
            )
            run = rm.submit_run(
                project_id="proj_mini_ext",
                feature_id="chat.response",
                execution_profile="review",
                title="Tamper H3 test",
                adapter_id="codex_local",
                cmd=[sys.executable, "-c", tamper_script],
                repo_root=str(self.repo),
                execution_cwd=str(snap["snapshot_dir"]),
                rendered_prompt="review",
                base_git_commit=snap["base_git_commit"],
                pre_snapshot_digest=snap["pre_snapshot_digest"],
            )
            deadline = time.monotonic() + 8.0
            while time.monotonic() < deadline:
                cur = self.db.get_run(run["id"])
                if cur and cur["execution_status"] == "succeeded":
                    break
                time.sleep(0.04)

            fin = runner.finalize_review_run(run["id"])
            self.assertFalse(fin["ok"])
            detail = self.db.get_run_detail(run["id"])
            self.assertEqual(detail["run"]["verification_status"], "failed")
            self.assertEqual(detail["work_item"]["status"], "blocked")
            self.assertEqual(detail["verifications"][0]["h3_source_integrity"], 0)
            # Review JSON MUST NOT have been written on H3 failure
            rev_file = self.repo / "project-os" / "verification" / "reviews" / "chat.response.review.json"
            self.assertFalse(rev_file.exists())
        finally:
            rm.shutdown()

    def test_ac17_http_sse_auth_csrf_origin_and_xff_hardening(self) -> None:
        cp = ControlPlaneRuntime(sf_root=SF_ROOT, storage_guard=self.guard, db=self.db, use_sandbox=False)
        cp._initialized = True

        wi = self.db.create_work_item(
            project_id="proj_mini_ext",
            feature_id="chat.response",
            execution_profile="review",
            title="HTTP SSE Auth test",
        )
        ld = self.guard.config.runs_log_dir / "http_sse_run"
        ld.mkdir(parents=True, exist_ok=True)
        (ld / "stdout.log").write_text("HELLO_SSE_AUTH\n", encoding="utf-8")
        r = self.db.create_run(
            work_item_id=wi["id"],
            project_id="proj_mini_ext",
            feature_id="chat.response",
            execution_profile="review",
            adapter_id="codex_local",
            repo_root=str(self.repo),
            execution_cwd=str(self.repo),
            log_dir=str(ld),
        )
        self.db.transition_run_execution(r["id"], ExecutionStatus.CLAIMED.value)
        self.db.transition_run_execution(r["id"], ExecutionStatus.STARTING.value)
        self.db.transition_run_execution(r["id"], ExecutionStatus.RUNNING.value)
        self.db.transition_run_execution(r["id"], ExecutionStatus.SUCCEEDED.value, fields={"exit_code": 0})

        def dispatch_http(method: str, path: str, headers: dict[str, str] | None = None, body: bytes = b"") -> tuple[int, dict[str, str], bytes]:
            h = sf_server.DashboardHandler.__new__(sf_server.DashboardHandler)
            h._control_plane_override = cp
            h.client_address = ("127.0.0.1", 55555)
            h.command = method
            h.path = path
            h.requestline = f"{method} {path} HTTP/1.1"
            h.request_version = "HTTP/1.1"
            h.protocol_version = "HTTP/1.1"
            msg = Message()
            for k, v in (headers or {}).items():
                msg[k] = v
            if body and "Content-Length" not in msg:
                msg["Content-Length"] = str(len(body))
            h.headers = msg
            h.rfile = io.BytesIO(body)
            h.wfile = io.BytesIO()
            h.log_message = lambda *a, **kw: None
            if method == "GET":
                h.do_GET()
            elif method == "POST":
                h.do_POST()
            raw = h.wfile.getvalue()
            head_bytes, _, resp_body = raw.partition(b"\r\n\r\n")
            lines = head_bytes.decode("iso-8859-1").split("\r\n")
            status = int(lines[0].split()[1])
            resp_hdrs: dict[str, str] = {}
            for line in lines[1:]:
                if ":" in line:
                    k, v = line.split(":", 1)
                    resp_hdrs[k.strip().lower()] = v.strip()
            return status, resp_hdrs, resp_body

        old_pw = os.environ.get("SF_DASHBOARD_PASSWORD")
        old_sec = os.environ.get("SF_DASHBOARD_SESSION_SECRET")
        old_org = os.environ.get("SF_DASHBOARD_ORIGIN")
        os.environ["SF_DASHBOARD_PASSWORD"] = "test-secret-pw"
        os.environ["SF_DASHBOARD_SESSION_SECRET"] = "test-signing-secret"
        os.environ["SF_DASHBOARD_ORIGIN"] = "https://mac-mini.tail999.ts.net"

        try:
            # 1) Unauthenticated REST & SSE -> 401 (spoofed X-Forwarded-For MUST NOT grant auth!)
            for path in ("/api/runs", f"/api/runs/{r['id']}/stream", "/api/adapters/capabilities"):
                st, hdrs, _ = dispatch_http("GET", path, headers={"X-Forwarded-For": "100.64.0.42"})
                self.assertEqual(st, 401, f"Expected 401 for unauth {path}")
                self.assertNotEqual(hdrs.get("access-control-allow-origin"), "*")

            # 2) Login -> HttpOnly + Secure cookie when served via local HTTPS proxy
            st, hdrs, _ = dispatch_http(
                "POST",
                "/api/auth/login",
                headers={"Content-Type": "application/json", "X-Forwarded-Proto": "https"},
                body=json.dumps({"password": "test-secret-pw"}).encode(),
            )
            self.assertEqual(st, 200)
            set_cookie = hdrs.get("set-cookie", "")
            self.assertIn("HttpOnly", set_cookie)
            self.assertIn("Secure", set_cookie)
            cookie_pair = set_cookie.split(";", 1)[0]

            # 3) Authenticated POST with EVIL Origin -> 403 CSRF blocked, no CORS header
            st, hdrs, _ = dispatch_http(
                "POST",
                f"/api/runs/{r['id']}/cancel",
                headers={
                    "Content-Type": "application/json",
                    "Cookie": cookie_pair,
                    "Origin": "https://evil.attacker.example",
                    "X-SF-Requested-With": "SoftwareFactory",
                },
                body=b"{}",
            )
            self.assertEqual(st, 403)
            self.assertIsNone(hdrs.get("access-control-allow-origin"))

            # 4) Authenticated POST missing X-SF-Requested-With -> 403 CSRF blocked!
            st, _, _ = dispatch_http(
                "POST",
                f"/api/runs/{r['id']}/cancel",
                headers={
                    "Content-Type": "application/json",
                    "Cookie": cookie_pair,
                    "Origin": "https://mac-mini.tail999.ts.net",
                },
                body=b"{}",
            )
            self.assertEqual(st, 403)

            # 5) Authenticated POST with exact Tailscale Origin + CSRF header -> 200 OK
            st, hdrs, _ = dispatch_http(
                "POST",
                f"/api/runs/{r['id']}/cancel",
                headers={
                    "Content-Type": "application/json",
                    "Cookie": cookie_pair,
                    "Origin": "https://mac-mini.tail999.ts.net",
                    "X-SF-Requested-With": "SoftwareFactory",
                },
                body=b"{}",
            )
            self.assertEqual(st, 200)
            self.assertEqual(hdrs.get("access-control-allow-origin"), "https://mac-mini.tail999.ts.net")

            # 6) Authenticated SSE -> 200 text/event-stream with Composite Cursor & HELLO_SSE_AUTH
            st, hdrs, body = dispatch_http(
                "GET",
                f"/api/runs/{r['id']}/stream",
                headers={"Cookie": cookie_pair},
            )
            text = body.decode("utf-8")
            self.assertEqual(st, 200)
            self.assertIn("text/event-stream", hdrs.get("content-type", ""))
            self.assertIn("HELLO_SSE_AUTH", text)
            self.assertIn("event: run.finished", text)
            self.assertIn("id: db:", text)
        finally:
            cp.shutdown()
            for k, old in (
                ("SF_DASHBOARD_PASSWORD", old_pw),
                ("SF_DASHBOARD_SESSION_SECRET", old_sec),
                ("SF_DASHBOARD_ORIGIN", old_org),
            ):
                if old is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = old


if __name__ == "__main__":
    unittest.main()
