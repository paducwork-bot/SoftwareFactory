#!/usr/bin/env python3
"""Regression tests for Unified Workspace-Dashboard Chat, backend project ownership checks, and UI contracts."""

from __future__ import annotations

import base64
import json
import shutil
import subprocess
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
from control_plane.runtime import ControlPlaneRuntime  # noqa: E402
from test_control_plane_cp1 import _make_test_guard  # noqa: E402
from test_control_plane_phase4 import _dispatch_handler  # noqa: E402

# Minimal valid 1x1 PNG bytes for attachment upload tests
_TINY_PNG_B64 = base64.b64encode(
    b"\x89PNG\r\n\x1a\n"
    b"\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06\x00\x00\x00\x1f\x15\xc4\x89"
    b"\x00\x00\x00\nIDATx\x9cc\x00\x01\x00\x00\x05\x00\x01\r\n-\xb4"
    b"\x00\x00\x00\x00IEND\xaeB`\x82"
).decode("ascii")


class TestBackendUnifiedChatOwnership(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="sf_unified_ws_chat_")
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
            cli_version="1.0.0",
            binary_path="/usr/local/bin/codex",
            supports_streaming=True,
            supports_cancellation=True,
            supports_native_resume=True,
            supports_readonly=True,
            supports_structured_out=True,
            supports_usage_metrics=True,
            verification_status="verified",
            production_enabled=True,
        )
        # Seed two distinct active projects alongside `factory`
        with self.cp.db.transaction() as conn:
            for pid, slug, label in (
                ("proj_onlydict", "onlydict", "OnlyDict"),
                ("proj_feedcontrolbot", "feedcontrolbot", "FeedControlBot"),
            ):
                pdir = self.vol / slug
                pdir.mkdir(exist_ok=True)
                conn.execute(
                    """
                    INSERT OR REPLACE INTO projects_ref(
                        project_id, slug, display_name, canonical_path, status, updated_at
                    ) VALUES (?, ?, ?, ?, 'active', '2026-12-21T00:00:00Z')
                    """,
                    (pid, slug, label, str(pdir)),
                )

    def tearDown(self) -> None:
        self.cp.shutdown()
        self._tmp.cleanup()

    def _request(self, method: str, path: str, payload: dict | None = None) -> tuple[int, dict]:
        headers = {"X-SF-Requested-With": "SoftwareFactory"}
        body = b""
        if payload is not None:
            headers["Content-Type"] = "application/json"
            body = json.dumps(payload).encode("utf-8")
        with (
            mock.patch.object(dash_server.DashboardHandler, "_control_plane_override", self.cp),
            mock.patch.object(dash_server, "_load_auth_config", return_value=("", "")),
        ):
            status, _, raw = _dispatch_handler(
                dash_server.DashboardHandler, method, path, body=body, headers=headers
            )
        return status, json.loads(raw.decode("utf-8"))

    def test_01_create_and_get_detail_always_include_canonical_project_slug(self) -> None:
        created = self.cp.chat.create_conversation(project_id="proj_feedcontrolbot", title="Feed thread")
        self.assertEqual(created["project_slug"], "feedcontrolbot")
        self.assertEqual(created["project_display_name"], "FeedControlBot")

        det = self.cp.chat.get_conversation_detail(created["id"])
        self.assertIsNotNone(det)
        self.assertEqual(det["conversation"]["project_slug"], "feedcontrolbot")
        self.assertEqual(det["conversation"]["project_display_name"], "FeedControlBot")

        # HTTP GET /api/conversations/<id> resolves project_slug even if outside a small list limit
        status, data = self._request("GET", f"/api/conversations/{created['id']}")
        self.assertEqual(status, 200)
        self.assertTrue(data["ok"])
        self.assertEqual(data["conversation"]["project_slug"], "feedcontrolbot")

    def test_02_messages_reject_mismatched_expected_project_slug_before_queue_or_send(self) -> None:
        conv = self.cp.chat.create_conversation(project_id="proj_feedcontrolbot", title="Foreign Thread")
        cid = conv["id"]
        url = f"/api/conversations/{cid}/messages"

        with (
            mock.patch.object(dash_server, "_queue_followup_on_active_job") as q_mock,
            mock.patch.object(dash_server, "_start_async_chat_job") as async_mock,
        ):
            # Sync path mismatch -> 409
            st1, d1 = self._request(
                "POST",
                url,
                {"content": "Fix preview", "live_cli": False, "async": False, "expected_project_slug": "onlydict"},
            )
            self.assertEqual(st1, 409)
            self.assertFalse(d1["ok"])
            self.assertEqual(d1["code"], "project_mismatch")
            self.assertEqual(d1["actual_project_slug"], "feedcontrolbot")
            self.assertEqual(d1["expected_project_slug"], "onlydict")

            # Async + queue_if_busy mismatch -> 409 BEFORE queue or dispatch
            st2, d2 = self._request(
                "POST",
                url,
                {
                    "content": "Queue preview",
                    "live_cli": False,
                    "async": True,
                    "queue_if_busy": True,
                    "expected_project_slug": "onlydict",
                },
            )
            self.assertEqual(st2, 409)
            self.assertEqual(d2["code"], "project_mismatch")

            # Non-string expected_project_slug -> 400
            st3, d3 = self._request(
                "POST",
                url,
                {"content": "Bad type", "live_cli": False, "expected_project_slug": 123},
            )
            self.assertEqual(st3, 400)
            self.assertFalse(d3["ok"])

            q_mock.assert_not_called()
            async_mock.assert_not_called()

        # Zero messages persisted in DB
        det_after = self.cp.chat.get_conversation_detail(cid)
        self.assertEqual(det_after["messages"], [])

        # Matching expected_project_slug succeeds (sync)
        st_ok, d_ok = self._request(
            "POST",
            url,
            {"content": "Allowed message", "live_cli": False, "async": False, "expected_project_slug": "feedcontrolbot"},
        )
        self.assertEqual(st_ok, 200)
        self.assertTrue(d_ok["ok"])

        # Backward compatibility: omitted expected_project_slug still succeeds
        st_compat, d_compat = self._request(
            "POST",
            url,
            {"content": "Legacy caller", "live_cli": False, "async": False},
        )
        self.assertEqual(st_compat, 200)
        self.assertTrue(d_compat["ok"])

    def test_03_attachments_and_discard_empty_enforce_project_slug_and_cleanup_files(self) -> None:
        conv = self.cp.chat.create_conversation(project_id="proj_onlydict", title="OnlyDict Preview")
        cid = conv["id"]
        att_dir = (self.guard.config.review_snapshots_dir / "chat-attachments" / cid).resolve()

        # Mismatched expected_project_slug on attachment upload -> 409 and ZERO files on disk
        st_bad, d_bad = self._request(
            "POST",
            f"/api/conversations/{cid}/attachments",
            {
                "filename": "shot.png",
                "data_base64": f"data:image/png;base64,{_TINY_PNG_B64}",
                "expected_project_slug": "feedcontrolbot",
            },
        )
        self.assertEqual(st_bad, 409)
        self.assertEqual(d_bad["code"], "project_mismatch")
        self.assertFalse(att_dir.exists())

        # Matching expected_project_slug succeeds -> 201 and creates file
        st_ok, d_ok = self._request(
            "POST",
            f"/api/conversations/{cid}/attachments",
            {
                "filename": "shot.png",
                "data_base64": f"data:image/png;base64,{_TINY_PNG_B64}",
                "expected_project_slug": "onlydict",
            },
        )
        self.assertEqual(st_ok, 201)
        self.assertTrue(d_ok["ok"])
        uploaded_path = Path(d_ok["path"])
        self.assertTrue(uploaded_path.exists())

        # discard-empty with wrong project_slug -> 409 (must not delete)
        st_dis_bad, d_dis_bad = self._request(
            "POST",
            f"/api/conversations/{cid}/discard-empty",
            {"expected_project_slug": "feedcontrolbot"},
        )
        self.assertEqual(st_dis_bad, 409)
        self.assertEqual(d_dis_bad["code"], "project_mismatch")
        self.assertIsNotNone(self.cp.chat.get_conversation_detail(cid))
        self.assertTrue(uploaded_path.exists())

        # discard-empty with matching project_slug -> deletes empty conv AND attachment directory
        st_dis_ok, d_dis_ok = self._request(
            "POST",
            f"/api/conversations/{cid}/discard-empty",
            {"expected_project_slug": "onlydict"},
        )
        self.assertEqual(st_dis_ok, 200)
        self.assertTrue(d_dis_ok["deleted"])
        self.assertIsNone(self.cp.chat.get_conversation_detail(cid))
        self.assertFalse(att_dir.exists())

    def test_04_existing_conv_attachment_cleanup_protects_committed_and_hydrates_all_mutations(self) -> None:
        conv = self.cp.chat.create_conversation(project_id="proj_onlydict", title="Existing Thread")
        cid = conv["id"]

        # All conversation mutation methods preserve canonical project_slug
        renamed = self.cp.chat.rename_conversation(cid, "Renamed OnlyDict")
        self.assertEqual(renamed["project_slug"], "onlydict")
        updated_cfg = self.cp.chat.update_conversation_planning_config(cid, session_mode="standard")
        self.assertEqual(updated_cfg["project_slug"], "onlydict")

        # Upload two attachments: commit first in a message, leave second uncommitted (e.g. failed/aborted send)
        st1, d1 = self._request(
            "POST",
            f"/api/conversations/{cid}/attachments",
            {
                "filename": "committed.png",
                "data_base64": f"data:image/png;base64,{_TINY_PNG_B64}",
                "expected_project_slug": "onlydict",
            },
        )
        st2, d2 = self._request(
            "POST",
            f"/api/conversations/{cid}/attachments",
            {
                "filename": "orphan.png",
                "data_base64": f"data:image/png;base64,{_TINY_PNG_B64}",
                "expected_project_slug": "onlydict",
            },
        )
        self.assertEqual((st1, st2), (201, 201))
        committed_path = Path(d1["path"])
        orphan_path = Path(d2["path"])
        self.assertTrue(committed_path.exists() and orphan_path.exists())

        # Commit first attachment in a message
        st_msg, _ = self._request(
            "POST",
            f"/api/conversations/{cid}/messages",
            {
                "content": f"Check screenshot\n\n[Attached file: {committed_path}]",
                "live_cli": False,
                "expected_project_slug": "onlydict",
            },
        )
        self.assertEqual(st_msg, 200)

        # Cleanup with wrong project -> 409 and touches nothing
        st_bad, d_bad = self._request(
            "POST",
            f"/api/conversations/{cid}/attachments/cleanup",
            {"filenames": [d2["stored_name"]], "expected_project_slug": "feedcontrolbot"},
        )
        self.assertEqual(st_bad, 409)
        self.assertEqual(d_bad["code"], "project_mismatch")
        self.assertTrue(orphan_path.exists())

        # Cleanup asking for both committed + orphan + traversal -> deletes ONLY orphan, protects committed!
        st_cln, d_cln = self._request(
            "POST",
            f"/api/conversations/{cid}/attachments/cleanup",
            {
                "filenames": [d1["stored_name"], d2["stored_name"], "../escape.png"],
                "expected_project_slug": "onlydict",
            },
        )
        self.assertEqual(st_cln, 200)
        self.assertTrue(d_cln["ok"])
        self.assertEqual(d_cln["deleted"], [d2["stored_name"]])
        self.assertEqual(d_cln["skipped_committed"], [d1["stored_name"]])
        self.assertFalse(orphan_path.exists())
        self.assertTrue(committed_path.exists())

        # Idempotent second cleanup call succeeds cleanly
        st_cln2, d_cln2 = self._request(
            "POST",
            f"/api/conversations/{cid}/attachments/cleanup",
            {"filenames": [d2["stored_name"]], "expected_project_slug": "onlydict"},
        )
        self.assertEqual(st_cln2, 200)
        self.assertEqual(d_cln2["deleted"], [])

        # Archive also returns canonical project_slug
        archived = self.cp.chat.archive_conversation(cid)
        self.assertEqual(archived["project_slug"], "onlydict")
        self.assertEqual(archived["status"], "archived")


class TestFrontendUnifiedChatContracts(unittest.TestCase):
    def test_01_js_syntax_and_zero_legacy_dock_or_provider_tabs(self) -> None:
        ws_js = (SF_ROOT / "dashboard" / "static" / "vscode-workspace.js").read_text(encoding="utf-8")
        chat_js = (SF_ROOT / "dashboard" / "static" / "agent-chat.js").read_text(encoding="utf-8")
        cp_js = (SF_ROOT / "dashboard" / "static" / "control-plane-pages.js").read_text(encoding="utf-8")
        chat_css = (SF_ROOT / "dashboard" / "static" / "agent-chat.css").read_text(encoding="utf-8")
        ws_css = (SF_ROOT / "dashboard" / "static" / "vscode-workspace.css").read_text(encoding="utf-8")

        # 1) No 3 CLI provider tabs in Workspace secondary header
        for forbidden in ("vsc-sec-tabs", "data-cli-adapter", "renderSecondaryCliTabs", "secAdapterId"):
            self.assertNotIn(forbidden, ws_js, f"Legacy CLI tab token still present in vscode-workspace.js: {forbidden}")
        self.assertNotIn(".vsc-sec-tab", ws_css)
        self.assertIn("vsc-sec-title", ws_js)

        # 2) Workspace mounts shared unified chat with defaultProjectSlug (NOT fixedProjectSlug) and filters browser:preview
        self.assertIn("defaultProjectSlug: state.project", ws_js)
        self.assertNotIn("fixedProjectSlug: state.project", ws_js)
        self.assertIn("buf.path !== 'browser:preview'", ws_js)
        self.assertIn("targetProjectSlug: state.project || null", ws_js)
        self.assertIn("chatHostEl._agApi.refreshSessions?.()", ws_js)

        # 3) Project tab (/project/<slug>) remains strictly isolated with fixedProjectSlug & no workspaceDock
        self.assertIn("renderAntigravityChat(container, { fixedProjectSlug: projectSlug })", cp_js)

        # 4) No duplicate workspaceDock UI builders or ag-dock-* styles remain
        for forbidden_dock in (
            "buildDockHeaderHtml",
            "buildDockRecentsHtml",
            "buildDockPopoverHtml",
            "buildDockComposerHtml",
            "dockEmblemForAdapter",
            "ag-dock-",
            "dockViewAll",
            "dockPopover",
        ):
            self.assertNotIn(forbidden_dock, chat_js, f"Duplicate dock code still in agent-chat.js: {forbidden_dock}")
        self.assertNotIn(".ag-dock-", chat_css)

        # 5) Shared prefs separation, immutable sendCtx, AbortController, async insertPrompt & rewritten _agApi
        for required in (
            "_saveSharedPrefs",
            "_saveDashboardSurfaceState",
            "advanceViewGeneration",
            "captureSendContext",
            "assertSendContext",
            "expected_project_slug",
            "async insertPrompt(",
            "async sendPrompt(",
            "ag-foreign-ctx-bar",
            "ag-active-file-chip",
            "ag-ctx-right",
            "async refreshSessions(",
        ):
            self.assertIn(required, chat_js, f"Missing expected unified chat contract in agent-chat.js: {required}")

        # 6) Node syntax verification
        node = shutil.which("node")
        if node:
            for js_file in (
                SF_ROOT / "dashboard" / "static" / "agent-chat.js",
                SF_ROOT / "dashboard" / "static" / "vscode-workspace.js",
                SF_ROOT / "dashboard" / "static" / "control-plane-pages.js",
            ):
                chk = subprocess.run([node, "--check", str(js_file)], capture_output=True, text=True, timeout=15)
                self.assertEqual(chk.returncode, 0, f"Syntax check failed for {js_file.name}: {chk.stderr}")


if __name__ == "__main__":
    unittest.main(verbosity=2)
