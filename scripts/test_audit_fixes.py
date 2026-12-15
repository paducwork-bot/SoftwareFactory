#!/usr/bin/env python3
"""Regression test suite locking in all Critical & High audit fixes across SoftwareFactory."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tarfile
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
import factory_health  # noqa: E402
import preview_browser  # noqa: E402
import server as dash_server  # noqa: E402
import tool_connectors  # noqa: E402
import workspace_api  # noqa: E402
from adapters import parsing as cli_parsing  # noqa: E402
from connectors import mcp_probe  # noqa: E402
from control_plane import approval_service, path_policy, review_runner, sse, verifier  # noqa: E402
from control_plane.contracts import ExecutionProfile, LockMode, VolumeIdentityError  # noqa: E402
from control_plane.db import ControlPlaneDB  # noqa: E402
from control_plane.runtime import ControlPlaneRuntime  # noqa: E402
from mcp_servers import telegram_mtproto_mcp as tg_mcp  # noqa: E402
from test_control_plane_cp1 import _make_test_guard  # noqa: E402
from test_control_plane_phase4 import _dispatch_handler  # noqa: E402


class TestAuditCriticalAndHighFixes(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="sf_audit_reg_")
        self.vol = Path(self._tmp.name) / "WD_BLACK"
        self.vol.mkdir()
        self.guard = _make_test_guard(self.vol)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    # ── C1 & C2: SQLite self-deadlock, nested SAVEPOINT, bounded pool & _closed ─

    def test_c1_c2_db_reentrant_lock_savepoint_bounded_pool_and_closed_guard(self) -> None:
        db = ControlPlaneDB(self.guard)
        db.initialize()
        try:
            # 1) Nested transaction SAVEPOINT rollback must not deadlock or roll back outer txn
            db.sync_projects_from_manifest(SF_ROOT)
            with db.transaction() as conn:
                conn.execute("UPDATE projects_ref SET status = 'paused' WHERE project_id = 'proj_factory'")
                try:
                    with db.transaction() as inner:
                        inner.execute("UPDATE projects_ref SET status = 'archived' WHERE project_id = 'proj_factory'")
                        raise RuntimeError("inner rollback")
                except RuntimeError:
                    pass
            proj = db.get_project_by_id("proj_factory")
            self.assertEqual(proj["status"], "paused")

            # 2) acquire_execution_lock with expired lease calling db.get_run inside owner_is_alive
            #    MUST NOT self-deadlock on the same thread!
            db.upsert_adapter_capability(
                "codex_local",
                cli_version="1.0.0",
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
            wi1 = db.create_work_item(
                project_id="proj_factory",
                feature_id="feat.lock",
                execution_profile=ExecutionProfile.REVIEW.value,
                title="WI1",
            )
            wi2 = db.create_work_item(
                project_id="proj_factory",
                feature_id="feat.lock",
                execution_profile=ExecutionProfile.FIX.value,
                title="WI2",
            )
            run1 = db.create_run(
                work_item_id=wi1["id"],
                project_id="proj_factory",
                feature_id="feat.lock",
                execution_profile=ExecutionProfile.REVIEW.value,
                adapter_id="codex_local",
                repo_root=str(self.vol),
                execution_cwd=str(self.vol),
                log_dir=str(self.vol / "System" / "Logs" / "r1"),
            )
            run2 = db.create_run(
                work_item_id=wi2["id"],
                project_id="proj_factory",
                feature_id="feat.lock",
                execution_profile=ExecutionProfile.FIX.value,
                adapter_id="codex_local",
                repo_root=str(self.vol),
                execution_cwd=str(self.vol),
                log_dir=str(self.vol / "System" / "Logs" / "r2"),
            )
            lk1 = db.acquire_execution_lock(
                project_id="proj_factory",
                feature_id="feat.lock",
                lock_mode=LockMode.EXCLUSIVE_WRITE,
                owner_run_id=run1["id"],
            )
            with db.transaction() as conn:
                conn.execute(
                    "UPDATE execution_locks SET lease_until = '2020-01-01T00:00:00.000000Z' WHERE id = ?",
                    (lk1["id"],),
                )

            callback_called = {"n": 0}

            def _reentrant_alive_check(owner_run_id: str) -> bool:
                callback_called["n"] += 1
                row = db.get_run(owner_run_id)
                self.assertIsNotNone(row)
                return False  # dead -> reclaimable

            lk2 = db.acquire_execution_lock(
                project_id="proj_factory",
                feature_id="feat.lock",
                lock_mode=LockMode.EXCLUSIVE_WRITE,
                owner_run_id=run2["id"],
                owner_is_alive=_reentrant_alive_check,
            )
            self.assertEqual(callback_called["n"], 1)
            self.assertEqual(lk2["owner_run_id"], run2["id"])

            # 3) Bounded pool: 40 ephemeral threads must NOT leak >16 SQLite connections
            errs: list[Exception] = []

            def _ephemeral() -> None:
                try:
                    _ = db.get_project_by_id("proj_factory")
                except Exception as exc:
                    errs.append(exc)

            threads = [threading.Thread(target=_ephemeral) for _ in range(40)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=5.0)
            self.assertEqual(errs, [])
            with db._pool_lock:
                self.assertLessEqual(len(db._pooled_conns), 16)
        finally:
            db.close_all_connections()

        # 4) Closed DB refuses silent reopen post-shutdown
        with self.assertRaises(Exception):
            db.get_project_by_id("proj_factory")

    # ── C3: _WarmAgyWorker.close() must not deadlock on live stdout reader ────

    def test_c3_warm_agy_worker_close_no_deadlock(self) -> None:
        worker = cli_adapters._WarmAgyWorker(
            key=("conv1", str(self.vol), "", "auto"),
            cmd=[sys.executable, "-u", "-c", "import time; time.sleep(30)"],
            cwd=str(self.vol),
            env=os.environ.copy(),
        )
        time.sleep(0.05)  # let drain threads block on stdout/stderr readline()
        t0 = time.monotonic()
        worker.close()
        elapsed = time.monotonic() - t0
        self.assertLess(elapsed, 4.0, "worker.close() deadlocked on BufferedReader!")
        self.assertIsNotNone(worker.proc.poll())

    # ── C4: _probe_stdio_mcp rejects JSON-RPC error and handles noisy stderr ──

    def test_c4_mcp_probe_stdio_rejects_error_and_handles_noisy_stderr(self) -> None:
        # 1) JSON-RPC error response must NOT return "pass"
        err_script = (
            "import sys, json; "
            "_ = sys.stdin.readline(); "
            "print(json.dumps({'jsonrpc':'2.0','id':1,'error':{'code':-32000,'message':'boom'}}), flush=True)"
        )
        # Use a file fixture so the handshake runs under the default stdio policy.
        fixture = self.vol / "fixture_mcp.py"
        fixture.write_text(err_script, encoding="utf-8")
        status, msg, _ = mcp_probe._probe_stdio_mcp(
            sys.executable, [str(fixture)], os.environ.copy(), timeout=3.0
        )
        self.assertIn(status, ("warn", "fail"), msg)

        # 2) Noisy stderr + timeout while alive must return cleanly without hanging
        noisy_script = (
            "import sys, time; "
            "sys.stderr.write('boot log line\\n'); sys.stderr.flush(); "
            "time.sleep(10)"
        )
        fixture.write_text(noisy_script, encoding="utf-8")
        t0 = time.monotonic()
        status2, _msg2, _err2 = mcp_probe._probe_stdio_mcp(
            sys.executable, [str(fixture)], os.environ.copy(), timeout=0.6
        )
        self.assertLess(time.monotonic() - t0, 3.5, "_probe_stdio_mcp hung on live stderr!")
        self.assertIn(status2, ("warn", "fail"))

    # ── C6: Verifier forbids shell=True/metachars + route strips commands & validates feature_id ─

    def test_c6_verifier_forbids_shell_injection_and_route_strips_client_commands(self) -> None:
        res_bad = verifier.run_h1_test_command(
            cwd=self.vol,
            test_command="echo hi; rm -rf /tmp/nope",
            volume_root=self.vol,
        )
        self.assertFalse(res_bad["passed"])
        self.assertIn("shell", res_bad["output_tail"].lower())

        cp = ControlPlaneRuntime(sf_root=SF_ROOT, storage_guard=self.guard, use_sandbox=False)
        cp.ensure_initialized()
        prev_override = dash_server.DashboardHandler._control_plane_override
        dash_server.DashboardHandler._control_plane_override = cp
        csrf = {"X-SF-Requested-With": "SoftwareFactory", "Content-Type": "application/json"}
        try:
            with mock.patch.object(dash_server, "_load_auth_config", return_value=("", "")):
                # Path traversal feature_id rejected with 400
                st_trav, _, _ = _dispatch_handler(
                    dash_server.DashboardHandler,
                    "POST",
                    "/api/features/factory/..%2F..%2Fsecret/fix",
                    headers=csrf,
                    body=b"{}",
                )
                self.assertEqual(st_trav, 400)

                # Client-supplied test_command/lint_command stripped before reaching start_feature_fix
                captured: dict = {}

                def _fake_fix(slug: str, fid: str, body: dict) -> dict:
                    captured["body"] = dict(body)
                    return {"ok": True}

                with mock.patch.object(cp, "start_feature_fix", side_effect=_fake_fix):
                    st_fix, _, _ = _dispatch_handler(
                        dash_server.DashboardHandler,
                        "POST",
                        "/api/features/factory/valid.feat/fix",
                        headers=csrf,
                        body=json.dumps({"test_command": "true", "lint_command": "id"}).encode(),
                    )
                    self.assertEqual(st_fix, 202)
                    self.assertNotIn("test_command", captured["body"])
                    self.assertNotIn("lint_command", captured["body"])
        finally:
            dash_server.DashboardHandler._control_plane_override = prev_override
            cp.shutdown()

    # ── C7, C8, M12, L23: do_HEAD auth/allowlist, preview hardening, non-dict JSON, auto_approve block ─

    def _dispatch_head(self, path: str, headers: dict[str, str] | None = None) -> int:
        import io
        from email.message import Message

        raw_out = io.BytesIO()
        handler = dash_server.DashboardHandler.__new__(dash_server.DashboardHandler)
        handler.directory = str(SF_ROOT / "dashboard")
        handler.path = path
        handler.command = "HEAD"
        handler.requestline = f"HEAD {path} HTTP/1.1"
        handler.request_version = "HTTP/1.1"
        handler.client_address = ("127.0.0.1", 54321)
        msg = Message()
        msg["Host"] = "127.0.0.1:3456"
        for k, v in (headers or {}).items():
            msg[k] = v
        handler.headers = msg
        handler.rfile = io.BytesIO(b"")
        handler.wfile = raw_out
        handler.close_connection = True
        handler.log_message = lambda *a, **k: None
        handler.do_HEAD()
        first_line = raw_out.getvalue().split(b"\r\n", 1)[0].decode("latin-1", "replace")
        return int(first_line.split(" ")[1])

    def test_c7_c8_m12_l23_http_security_boundaries(self) -> None:
        # C7: Unauthenticated HEAD /server.py blocked (401/302), authenticated HEAD /server.py -> 403
        with mock.patch.object(dash_server, "_load_auth_config", return_value=("secretpw", "sec")):
            st_unauth = self._dispatch_head("/server.py")
            self.assertIn(st_unauth, (302, 401))
        with mock.patch.object(dash_server, "_load_auth_config", return_value=("", "")):
            st_forb = self._dispatch_head("/server.py")
            self.assertEqual(st_forb, 403)
            st_ok = self._dispatch_head("/static/agent-chat.css")
            self.assertEqual(st_ok, 200)

            # C8: Preview proxy rejects Dashboard port 3456 & escapes XSS in 502 error HTML
            with self.assertRaises(ValueError):
                preview_browser.validate_local_port(3456)
            st_502, _hdrs_502, html_502 = preview_browser.proxy_local_http(
                port=19999,
                target_path="/<svg/onload=alert(1)>\r\n",
                method="GET",
                req_headers={},
            )
            self.assertEqual(st_502, 502)
            self.assertNotIn(b"<svg/onload=alert(1)>", html_502)

            # C8: Non-proxy API POST from preview iframe / Referer blocked with 403
            st_iframe, _, _ = _dispatch_handler(
                dash_server.DashboardHandler,
                "POST",
                "/api/storage/refresh",
                headers={
                    "X-SF-Requested-With": "SoftwareFactory",
                    "Sec-Fetch-Dest": "iframe",
                    "Content-Type": "application/json",
                },
                body=b"{}",
            )
            self.assertEqual(st_iframe, 403)

            # M12: Non-dict JSON POST returns 400 cleanly instead of crashing
            st_list, _, body_list = _dispatch_handler(
                dash_server.DashboardHandler,
                "POST",
                "/api/auth/login",
                headers={"Content-Type": "application/json"},
                body=b"[1, 2, 3]",
            )
            self.assertEqual(st_list, 400)
            self.assertFalse(json.loads(body_list)["ok"])

            # L23: HTTP POST /api/runs/<id>/approve rejects action=auto_approve_merge
            cp = ControlPlaneRuntime(sf_root=SF_ROOT, storage_guard=self.guard, use_sandbox=False)
            cp.ensure_initialized()
            prev_ov = dash_server.DashboardHandler._control_plane_override
            dash_server.DashboardHandler._control_plane_override = cp
            try:
                st_auto, _, _ = _dispatch_handler(
                    dash_server.DashboardHandler,
                    "POST",
                    "/api/runs/run_fake/approve",
                    headers={"X-SF-Requested-With": "SoftwareFactory", "Content-Type": "application/json"},
                    body=json.dumps({"action": "auto_approve_merge"}).encode(),
                )
                self.assertEqual(st_auto, 400)
            finally:
                dash_server.DashboardHandler._control_plane_override = prev_ov
                cp.shutdown()

    # ── C9: workspace_search .env bypass & review_runner root .env tar filter ─

    def test_c9_dotfile_strip_and_env_secret_filtering(self) -> None:
        proj = self.vol / "proj_env"
        proj.mkdir()
        (proj / ".env").write_text("SUPER_SECRET_TOKEN=leaked_value_12345\n", encoding="utf-8")
        (proj / ".gitignore").write_text("node_modules/\n", encoding="utf-8")
        (proj / "app.py").write_text("print('hello')\n", encoding="utf-8")

        # 1) resolve_project_path handles ./.gitignore without stripping the leading dot
        resolved_gi, gi_err = workspace_api.resolve_project_path(proj, "./.gitignore", must_exist=True)
        self.assertIsNone(gi_err)
        self.assertIsNotNone(resolved_gi)
        self.assertEqual(resolved_gi.name, ".gitignore")

        # 2) workspace_search with file_glob=".env*" MUST NOT return .env matches
        res = workspace_api.workspace_search(proj, "SUPER_SECRET_TOKEN", file_glob=".env*")
        self.assertTrue(res["ok"])
        self.assertEqual(res["matches"], [], f".env leaked in workspace_search: {res['matches']}")

        # 3) review_runner tar extraction strips root .env cleanly
        (proj / ".git").mkdir()
        tar_path = self.vol / "sample.tar"
        snapshots_root = self.vol / "System" / "ReviewSnapshots"
        snapshots_root.mkdir(parents=True, exist_ok=True)
        with tarfile.open(tar_path, "w") as tf:
            tf.add(proj / ".env", arcname=".env")
            tf.add(proj / "app.py", arcname="app.py")
        def _fake_git_run(cmd, **kw):
            if "archive" in cmd and kw.get("stdout") is not None:
                kw["stdout"].write(tar_path.read_bytes())
                return subprocess.CompletedProcess(cmd, 0, b"", b"")
            if "rev-parse" in cmd:
                return subprocess.CompletedProcess(cmd, 0, "deadbeef\n", "")
            return subprocess.CompletedProcess(cmd, 0, b"", b"")

        with mock.patch.object(review_runner.subprocess, "run", side_effect=_fake_git_run):
            snap_info = review_runner.create_readonly_review_snapshot(
                project_dir=proj,
                snapshots_root=snapshots_root,
                snapshot_name="snap_env",
            )
        snap_dir = Path(snap_info["snapshot_dir"])
        self.assertTrue((snap_dir / "app.py").is_file())
        self.assertFalse((snap_dir / ".env").exists(), "Root .env leaked into review snapshot!")
        for root_d, dirs, files in os.walk(snap_dir):
            os.chmod(root_d, 0o700)
            for fn in files:
                os.chmod(Path(root_d) / fn, 0o600)

    # ── C10: Telegram MTProto write gate ignores process env override when loaded from config ─

    def test_c10_telegram_mtproto_write_gate_ignores_env_fallback(self) -> None:
        with mock.patch.dict(os.environ, {"TELEGRAM_ALLOW_WRITE": "true"}):
            self.assertFalse(tg_mcp._is_write_allowed({}, from_config=True))
            self.assertTrue(tg_mcp._is_write_allowed({"TELEGRAM_ALLOW_WRITE": "true"}, from_config=True))

    # ── C11: index.html has zero JSON.stringify inside onclick and escapes single quotes ─

    def test_c11_frontend_no_json_stringify_onclick_and_single_quote_escape(self) -> None:
        html = (SF_ROOT / "dashboard" / "index.html").read_text(encoding="utf-8")
        self.assertIsNone(
            re.search(r'onclick="[^"]*\$\{JSON\.stringify', html),
            "Found broken/XSS JSON.stringify inside double-quoted onclick attribute!",
        )
        m = re.search(r"const escapeHtml\s*=\s*[^\n]+", html)
        self.assertIsNotNone(m)
        self.assertIn("&#39;", m.group(0))

    # ── C12: scaffold_project blocks template traversal & substitutes starter names ─

    def test_c12_scaffold_blocks_traversal_and_personalizes_templates(self) -> None:
        fake_root = self.vol / "sf"
        (fake_root / "projects" / "tools").mkdir(parents=True)
        (fake_root / "shared" / "templates").mkdir(parents=True)
        # Copy real edge-service template
        import shutil
        shutil.copytree(SF_ROOT / "shared" / "templates" / "edge-service", fake_root / "shared" / "templates" / "edge-service")
        (fake_root / "shared" / "credentials").mkdir(parents=True)
        (fake_root / "shared" / "credentials" / "secret.txt").write_text("TOP_SECRET", encoding="utf-8")
        (fake_root / "factory.yaml").write_text("projects:\n", encoding="utf-8")

        # Traversal rejected
        bad1 = factory_health.scaffold_project(fake_root, "evil-one", category="tools", template="../../shared/credentials", register=False)
        self.assertFalse(bad1["ok"])
        bad2 = factory_health.scaffold_project(fake_root, "evil-two", category="tools", template="/etc", register=False)
        self.assertFalse(bad2["ok"])

        # Valid scaffold personalizes wrangler.jsonc and package.json
        good = factory_health.scaffold_project(fake_root, "my-edge-api", category="tools", template="edge-service", register=False)
        self.assertTrue(good["ok"], good)
        wr = (fake_root / "projects" / "tools" / "my-edge-api" / "wrangler.jsonc").read_text(encoding="utf-8")
        self.assertIn('"name": "my-edge-api"', wr)
        self.assertNotIn("edge-service-starter", wr)

    # ── H5, H6, H10, M5, H3/H4/H5 CLI/Connectors ──────────────────────────────

    def test_high_and_medium_hardening_invariants(self) -> None:
        # H5: StorageGuard rejects non-existent .. path escaping WD_BLACK
        escape_path = self.vol / "System" / "Temp" / "nonexistent_dir" / ".." / ".." / ".." / ".." / "Users" / "sever" / "pwn.db"
        with self.assertRaises(VolumeIdentityError):
            self.guard.assert_volume_identity(target_path=escape_path)

        # H10: ApprovalService respects max_auto_merge_files=0 (does not fall back to 5)
        risk = approval_service.evaluate_diff_risk(
            diff_manifest={"changed_files": [{"path": "src/a.py"}], "files_changed": 1, "lines_changed": 2},
            policy={"max_auto_merge_files": 0, "max_auto_merge_lines": 0},
        )
        self.assertIn(risk["risk_level"], ("medium", "high"))
        self.assertFalse(risk["auto_merge_eligible"])

        # M5: trim_incomplete_utf8 handles pure 1-3 byte UTF-8 prefix (Vietnamese)
        self.assertEqual(sse.trim_incomplete_utf8(b"\xe1\xba"), b"")
        viet = "Tiếng".encode("utf-8")
        # Truncate middle of 3-byte 'ế' (bytes 2..4): 'Ti' + 2 incomplete bytes -> keeps only b"Ti"
        self.assertEqual(sse.trim_incomplete_utf8(viet[:4]), b"Ti")

        # H6: planning_chat parallel_opening Round 2 shows peers' Round 1 proposals
        cp = ControlPlaneRuntime(sf_root=SF_ROOT, storage_guard=self.guard, use_sandbox=False)
        cp.ensure_initialized()
        for aid in ("agy_local", "codex_local"):
            cp.db.upsert_adapter_capability(
                aid,
                cli_version="1.0.0",
                binary_path=f"/opt/homebrew/bin/{aid}",
                supports_streaming=True,
                supports_cancellation=True,
                supports_native_resume=True,
                supports_readonly=True,
                supports_structured_out=True,
                supports_usage_metrics=True,
                verification_status="verified",
                production_enabled=True,
            )
        try:
            conv = cp.chat.create_conversation(project_id="proj_factory", title="Parallel R2 Peer Check")
            seen_by_agent_r2: dict[str, str] = {}

            def _responder(ctx: dict) -> dict:
                pid = ctx["participant"]["id"]
                rnd = ctx["round"]
                if rnd == 2:
                    seen_by_agent_r2[pid] = ctx["prompt"]
                    return {"ok": True, "reply": f"{pid} agrees.\n[VERDICT: AGREE]", "model": "m"}
                return {"ok": True, "reply": f"PROPOSAL_FROM_{pid}", "model": "m"}

            plan_res = cp.chat.send_planning_message(
                conversation_id=conv["id"],
                content="Design X",
                planning_config={
                    "execution_mode": "parallel_opening",
                    "max_rounds": 2,
                    "participants": [
                        {"id": "a1", "name": "Arch", "role": "architect", "adapter_id": "agy_local", "model": "m", "is_lead": True},
                        {"id": "a2", "name": "Crit", "role": "critic", "adapter_id": "codex_local", "model": "m", "is_lead": False},
                        {"id": "a3", "name": "Prag", "role": "pragmatist", "adapter_id": "codex_local", "model": "m", "is_lead": False},
                    ],
                },
                agent_responder=_responder,
            )
            self.assertTrue(plan_res["ok"], f"plan_res failed: {plan_res}")
            self.assertIn("PROPOSAL_FROM_a1", seen_by_agent_r2["a2"])
            self.assertIn("PROPOSAL_FROM_a1", seen_by_agent_r2["a3"])
            self.assertIn("PROPOSAL_FROM_a2", seen_by_agent_r2["a3"])
        finally:
            cp.shutdown()

        # CLI adapters: strips dashboard secrets, inserts -- before prompt, parsing handles null part & init sid
        with mock.patch.dict(os.environ, {"SF_DASHBOARD_PASSWORD": "pw!", "SF_DASHBOARD_SESSION_SECRET": "sec!"}):
            env = cli_adapters._build_env({"env_overrides": {}})
            self.assertNotIn("SF_DASHBOARD_PASSWORD", env)
            self.assertNotIn("SF_DASHBOARD_SESSION_SECRET", env)
        codex_cmd = cli_adapters.build_command(
            "codex_local", "/usr/bin/codex", "- bullet prompt", cwd=str(self.vol)
        )
        self.assertEqual(codex_cmd[-2:], ["--", "- bullet prompt"])
        parsed = cli_parsing.parse_cli_output(
            "agy_local",
            '{"event":"init","conversation_id":"conv_init_99","model":"g"}\n'
            '{"type":"text","part":null}\n',
            "",
        )
        self.assertEqual(parsed["session_id"], "conv_init_99")

        # Tool connectors: preserves partially masked URL creds on save
        masked = tool_connectors._mask_map({"REDIS_URL": "redis://user:supersecret@localhost:6379"})
        merged = tool_connectors._merge_secret_map(
            {"REDIS_URL": "redis://user:supersecret@localhost:6379"},
            masked,
        )
        self.assertEqual(merged["REDIS_URL"], "redis://user:supersecret@localhost:6379")

        # Shell CLI: backup-to-google-drive.sh syntax & no internal-SSD $TMPDIR fallback
        bsh = (SF_ROOT / "scripts" / "backup-to-google-drive.sh").read_text(encoding="utf-8")
        self.assertIn("mktemp -d", bsh)
        self.assertNotIn('"$TMPDIR/sf-drive-check', bsh)


if __name__ == "__main__":
    unittest.main()
