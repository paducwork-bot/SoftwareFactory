#!/usr/bin/env python3
"""Standalone regression tests for recurring Factory headless CLI reliability defects.

Covers:
  (a) agy_local --model "(default)" and --effort "" stripping (split and = forms)
  (b) Legacy planning_config and chat_messages "(default)" sanitization on DB read hydration
  (c) jetski headless read_file auto-denial classification and bounded single context-only retry
      in planning_chat and chat_service (strictly gated by deadline budget and _permission_retry_count)
  (d) codex_local `in mcp_servers.chrome-devtools-shared` startup config failure recovery
      (single retry preserving declared config.toml entries, plus fail-fast diagnostic on broken config)
"""

from __future__ import annotations

import copy
import io
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

SF_ROOT = Path(__file__).resolve().parent.parent
for _p in (str(SF_ROOT / "dashboard"), str(SF_ROOT / "scripts")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import cli_adapters  # noqa: E402
import tool_connectors  # noqa: E402
from control_plane.chat_service import ChatService  # noqa: E402
from control_plane.context_compiler import ContextCompiler  # noqa: E402
from control_plane.db import ControlPlaneDB  # noqa: E402
from control_plane.governance_store import GovernanceStore  # noqa: E402
from control_plane.planning_chat import (  # noqa: E402
    _readonly_tool_instruction,
    is_headless_permission_denied_failure,
    sanitize_planning_config_models,
)
from test_control_plane_cp1 import _make_test_guard  # noqa: E402


class _FakePopen:
    def __init__(self, stdout_text: str, stderr_text: str = "", returncode: int = 0) -> None:
        self.pid = 92401
        self.stdout = io.StringIO(stdout_text)
        self.stderr = io.StringIO(stderr_text)
        self._rc = returncode

    def poll(self) -> int:
        return self._rc


def _seed_project_and_adapters(db: ControlPlaneDB, proj_dir: Path) -> None:
    with db.transaction() as conn:
        conn.execute(
            """
            INSERT INTO projects_ref(project_id, slug, display_name, canonical_path, status, updated_at)
            VALUES ('proj_rel', 'rel-proj', 'Reliability Project', ?, 'active', '2026-12-19T00:00:00Z')
            """,
            (str(proj_dir),),
        )
    for aid in ("agy_local", "codex_local"):
        db.upsert_adapter_capability(
            aid,
            cli_version="1.0.0",
            binary_path=f"/mock/{aid}",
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


class TestFactoryHeadlessReliability(unittest.TestCase):
    def setUp(self) -> None:
        sandbox_root = SF_ROOT / "sandbox"
        sandbox_root.mkdir(parents=True, exist_ok=True)
        self._tmp = tempfile.TemporaryDirectory(prefix="sf_headless_rel_", dir=str(sandbox_root))
        self.vol = Path(self._tmp.name) / "WD_BLACK"
        self.vol.mkdir()
        self.proj_dir = self.vol / "proj"
        self.proj_dir.mkdir()
        (self.proj_dir / "README.md").write_text("# Reliability Test Project\n", encoding="utf-8")
        self.guard = _make_test_guard(self.vol)
        self.db = ControlPlaneDB(self.guard)
        self.db.initialize()
        _seed_project_and_adapters(self.db, self.proj_dir)
        self.gov = GovernanceStore(self.db)
        self.compiler = ContextCompiler()
        self.chat = ChatService(self.db, self.gov, self.compiler)

    def tearDown(self) -> None:
        self.db.close_all_connections()
        self._tmp.cleanup()

    def test_01_agy_strips_default_model_and_empty_effort_flags(self) -> None:
        cfg = {
            "default_model": "(default)",
            "extra_args": '--model "(default)" --model=(DEFAULT) --effort "" --effort= --effort (default) --verbose',
        }
        cmd = cli_adapters.build_command(
            "agy_local",
            "/mock/agy",
            "check reliability",
            model="(default)",
            adapter_cfg=cfg,
            execution_mode="review",
            readonly=True,
        )
        self.assertNotIn("--model", cmd)
        self.assertNotIn("(default)", cmd)
        self.assertNotIn("--effort", cmd)
        self.assertFalse(any(tok.startswith("--effort=") for tok in cmd))
        self.assertIn("--verbose", cmd)

        # Valid explicit effort and model remain intact
        cmd_valid = cli_adapters.build_command(
            "agy_local",
            "/mock/agy",
            "check reliability",
            model="gemini-4-neon-high",
            adapter_cfg={"extra_args": '--effort "" --effort high'},
            execution_mode="review",
        )
        self.assertEqual(cmd_valid[cmd_valid.index("--model") + 1], "gemini-4-neon-high")
        self.assertEqual(cmd_valid[cmd_valid.index("--effort") + 1], "high")

    def test_02_legacy_planning_config_and_message_hydration_strip_default_placeholder(self) -> None:
        conv = self.chat.create_conversation(
            project_id="proj_rel",
            title="Legacy Planning",
            session_mode="planning",
        )
        legacy_cfg = {
            "team_mode": "custom",
            "model": "(default)",
            "default_model": "(DEFAULT)",
            "executor_model": " (default) ",
            "participants": [
                {"id": "a1", "name": "Arch", "role": "architect", "adapter_id": "agy_local", "model": "(default)"},
                {"id": "a2", "name": "Crit", "role": "critic", "adapter_id": "codex_local", "model": "gpt-6.3-astra"},
            ],
            "executor": {"participant_id": "a1", "adapter_id": "agy_local", "model": "(DEFAULT)"},
        }
        # Simulate pre-existing legacy DB rows containing unsanitized "(default)"
        with self.db.transaction() as conn:
            conn.execute(
                "UPDATE conversations SET planning_config_json = ? WHERE id = ?",
                (json.dumps(legacy_cfg), conv["id"]),
            )
            conn.execute(
                """
                INSERT INTO chat_messages(
                    conversation_id, sender, content, adapter_id, model, metadata_json, created_at
                ) VALUES (?, 'agent', 'Legacy turn', 'agy_local', '(default)', '{}', '2026-12-19T00:00:00Z')
                """,
                (conv["id"],),
            )

        detail = self.chat.get_conversation_detail(conv["id"])
        self.assertIsNotNone(detail)
        assert detail is not None
        hydrated_cfg = detail["conversation"]["planning_config"]
        self.assertEqual(hydrated_cfg["model"], "")
        self.assertEqual(hydrated_cfg["default_model"], "")
        self.assertEqual(hydrated_cfg["executor_model"], "")
        self.assertEqual(hydrated_cfg["participants"][0]["model"], "")
        self.assertEqual(hydrated_cfg["participants"][1]["model"], "gpt-6.3-astra")
        self.assertEqual(hydrated_cfg["executor"]["model"], "")
        self.assertEqual(detail["messages"][0]["model"], "")

        # Direct helper check preserves valid models and strips placeholders
        san = sanitize_planning_config_models(legacy_cfg)
        self.assertEqual(san["participants"][0]["model"], "")
        self.assertEqual(san["participants"][1]["model"], "gpt-6.3-astra")

    def test_03_jetski_headless_read_file_denial_classification_and_planning_single_retry(self) -> None:
        jetski_err = (
            'jetski: no output produced — a tool required the "read_file" permission '
            "that headless mode cannot prompt for, so it was auto-denied. "
            "Add an allow-rule under permissions.allow in settings.json"
        )
        # 1) Deterministic classifier in cli_adapters.execute_prompt (0 retries at CLI layer)
        spawned: list[list[str]] = []

        def _fake_popen(cmd: list[str], **_kw: Any) -> _FakePopen:
            spawned.append(list(cmd))
            return _FakePopen(
                json.dumps({
                    "event": "result",
                    "result": {
                        "conversation_id": "real-agy-01",
                        "status": "SUCCESS",
                        "response": "",
                        "denied_actions": [{"action": "read_file", "display_name": "Read"}],
                    },
                }) + "\n",
                stderr_text=jetski_err,
                returncode=1,
            )

        cfg_payload = {"default_adapter": "agy_local", "adapters": {"agy_local": {}}}
        with (
            mock.patch.dict("os.environ", {"SF_AGY_PERSISTENT_SESSIONS": "0"}),
            mock.patch.object(cli_adapters, "_cli_sandbox_disabled", return_value=True),
            mock.patch.object(cli_adapters, "_load_config", return_value=cfg_payload),
            mock.patch.object(cli_adapters, "_resolve_binary", return_value="/mock/agy"),
            mock.patch.object(cli_adapters, "_append_run"),
            mock.patch.object(tool_connectors, "get_enabled_tool_env", return_value={}),
            mock.patch.object(cli_adapters.subprocess, "Popen", side_effect=_fake_popen),
        ):
            cli_res = cli_adapters.execute_prompt({
                "adapter_id": "agy_local",
                "prompt": "inspect plan",
                "cwd": str(SF_ROOT),
                "execution_mode": "review",
                "readonly": True,
            })

        self.assertFalse(cli_res["ok"])
        self.assertEqual(len(spawned), 1)
        self.assertEqual(cli_res.get("error_kind"), "permission_denied")
        self.assertEqual(cli_res.get("error_family"), "headless_permission_denied")
        self.assertEqual((cli_res.get("permission_denied") or {}).get("permissions"), ["read_file"])

        # 2) agy_local planning instruction prefers Context Pack and warns against external/hidden reads
        agy_instr = _readonly_tool_instruction("agy_local")
        self.assertIn("Context Pack", agy_instr)
        self.assertIn("auto-denied in headless mode", agy_instr)
        self.assertIn("read_file", agy_instr)

        # 3) Planning single context-only fallback succeeds on retry #1
        conv = self.chat.create_conversation(project_id="proj_rel", title="Planning Headless Fallback", session_mode="planning")
        planning_cfg = {
            "team_mode": "custom",
            "execution_mode": "sequential",
            "participants": [
                {"id": "a1", "name": "Arch", "role": "architect", "adapter_id": "agy_local", "model": "(default)", "is_lead": True},
                {"id": "a2", "name": "Crit", "role": "critic", "adapter_id": "codex_local", "model": "gpt-6.3-astra"},
            ],
            "max_rounds": 2,
        }
        a1_calls: list[dict[str, Any]] = []

        def _responder(ctx: dict[str, Any]) -> dict[str, Any]:
            pid = ctx["participant"]["id"]
            if ctx["phase"] == "synthesis":
                return {"ok": True, "reply": "## Final Plan\nContext-only consensus.", "model": ctx["model"]}
            if pid == "a1":
                a1_calls.append(dict(ctx))
                if len(a1_calls) == 1:
                    return {
                        "ok": False,
                        "error": jetski_err,
                        "reply": f"**⚠️ Arch**: `{jetski_err}`",
                        "model": ctx["model"],
                        "metadata": {
                            "status": "error",
                            "error_kind": "permission_denied",
                            "error_family": "headless_permission_denied",
                            "permission_denied": {"permissions": ["read_file"], "raw_message": jetski_err},
                        },
                    }
                if ctx["round"] == 1:
                    return {"ok": True, "reply": "Context-only proposal.\n[VERDICT: REVISE]", "model": ctx["model"]}
                return {"ok": True, "reply": "Agreed.\n[VERDICT: AGREE]", "model": ctx["model"]}
            return {"ok": True, "reply": "Agreed.\n[VERDICT: AGREE]", "model": ctx["model"]}

        plan_res = self.chat.send_planning_message(
            conversation_id=conv["id"],
            content="Design safe reliability fix",
            planning_config=planning_cfg,
            agent_responder=_responder,
            deadline_mono=time.monotonic() + 60.0,
        )
        self.assertTrue(plan_res["ok"], plan_res)
        self.assertGreaterEqual(len(a1_calls), 2)
        self.assertTrue(a1_calls[1].get("context_only_retry"))
        self.assertIn("[HEADLESS CONTEXT-ONLY FALLBACK]", a1_calls[1]["prompt"])
        self.assertEqual(a1_calls[1]["session_id"], "")

        # 4) Single-retry hard cap + exhausted budget gate in planning_chat
        conv_cap = self.chat.create_conversation(project_id="proj_rel", title="Planning Cap", session_mode="planning")
        cap_calls = 0

        def _always_denied(ctx: dict[str, Any]) -> dict[str, Any]:
            nonlocal cap_calls
            if ctx["participant"]["id"] == "a1":
                cap_calls += 1
                return {
                    "ok": False,
                    "error": jetski_err,
                    "reply": f"**⚠️ Arch**: `{jetski_err}`",
                    "model": ctx["model"],
                    "metadata": {"status": "error", "error_kind": "permission_denied", "error_family": "headless_permission_denied"},
                }
            return {"ok": True, "reply": "Peer ok.\n[VERDICT: REVISE]", "model": ctx["model"]}

        # Expired deadline blocks even the first retry
        self.chat.send_planning_message(
            conversation_id=conv_cap["id"],
            content="Budget expired",
            planning_config=planning_cfg,
            agent_responder=_always_denied,
            deadline_mono=time.monotonic() - 1.0,
        )
        self.assertEqual(cap_calls, 1, "Expired budget must forbid headless permission retry")

        # Fresh conversation with valid budget retries at most once (2 total calls max)
        conv_cap2 = self.chat.create_conversation(project_id="proj_rel", title="Planning Cap 2", session_mode="planning")
        cap_calls = 0
        self.chat.send_planning_message(
            conversation_id=conv_cap2["id"],
            content="Always denied",
            planning_config=planning_cfg,
            agent_responder=_always_denied,
            deadline_mono=time.monotonic() + 60.0,
        )
        self.assertEqual(cap_calls, 2, "Must execute at most 1 context-only retry per turn")

    def test_04_chat_service_readonly_headless_single_retry_and_permission_count_cap(self) -> None:
        jetski_err = (
            'jetski: no output produced — a tool required the "read_file" permission '
            "that headless mode cannot prompt for, so it was auto-denied."
        )
        conv = self.chat.create_conversation(project_id="proj_rel", title="Standard Review Fallback")
        calls: list[dict[str, Any]] = []

        def _recover_once(ctx: dict[str, Any]) -> dict[str, Any]:
            calls.append(dict(ctx))
            if len(calls) == 1:
                return {
                    "ok": False,
                    "error": jetski_err,
                    "reply": f"**⚠️ Blocked**: `{jetski_err}`",
                    "metadata": {
                        "status": "error",
                        "error_kind": "permission_denied",
                        "error_family": "headless_permission_denied",
                        "permission_denied": {"permissions": ["read_file"], "raw_message": jetski_err},
                    },
                }
            return {"ok": True, "reply": "Answered from Context Pack only.", "model": "gemini-4-neon-high"}

        res = self.chat.send_message(
            conversation_id=conv["id"],
            content="Explain architecture",
            mode="review",
            adapter_override="agy_local",
            qa_responder=_recover_once,
            deadline_mono=time.monotonic() + 60.0,
        )
        self.assertTrue(res["ok"], res)
        self.assertEqual(len(calls), 2)
        self.assertTrue(calls[1].get("context_only_retry"))
        self.assertIn("[HEADLESS CONTEXT-ONLY FALLBACK]", calls[1]["compiled_context"]["prompt_context"])
        self.assertTrue(res["agent_message"]["metadata"].get("headless_permission_recovered"))
        self.assertEqual(res["agent_message"]["metadata"].get("permission_retry_count"), 1)

        # In auto (non-readonly) mode, NEVER auto-retry headless permission denials
        conv_auto = self.chat.create_conversation(project_id="proj_rel", title="Auto Mode No Retry")
        auto_calls = 0

        def _deny_auto(_ctx: dict[str, Any]) -> dict[str, Any]:
            nonlocal auto_calls
            auto_calls += 1
            return {
                "ok": False,
                "error": jetski_err,
                "reply": "Blocked",
                "metadata": {"status": "error", "error_kind": "permission_denied", "error_family": "headless_permission_denied"},
            }

        res_auto = self.chat.send_message(
            conversation_id=conv_auto["id"],
            content="Edit file",
            mode="auto",
            adapter_override="agy_local",
            qa_responder=_deny_auto,
            deadline_mono=time.monotonic() + 60.0,
        )
        self.assertFalse(res_auto["ok"])
        self.assertEqual(auto_calls, 1)

        # Subsequent readonly turn after persisted permission_denied must NOT auto-retry (gated by _permission_retry_count)
        res_second = self.chat.send_message(
            conversation_id=conv_auto["id"],
            content="Review after denial",
            mode="review",
            adapter_override="agy_local",
            qa_responder=_deny_auto,
            deadline_mono=time.monotonic() + 60.0,
        )
        self.assertFalse(res_second["ok"])
        self.assertEqual(auto_calls, 2, "Persisted permission_denied count > 0 must suppress auto-retry")

        # Strict classifier rejects generic/retried/partial responses
        self.assertFalse(is_headless_permission_denied_failure({
            "ok": False, "error": jetski_err, "permission_retry_count": 1,
        }))
        self.assertFalse(is_headless_permission_denied_failure({
            "ok": False, "reply": "Stopped", "metadata": {"status": "error", "error_kind": "permission_denied"},
        }))

    def test_05_codex_local_mcp_config_error_single_retry_and_fail_fast(self) -> None:
        codex_home = Path(self._tmp.name) / "codex_home"
        codex_home.mkdir()
        # Only `chrome-devtools` is validly declared; `chrome-devtools-shared` and `chrome_devtools` are absent!
        (codex_home / "config.toml").write_text(
            '[mcp_servers.chrome-devtools]\ncommand = "npx"\nargs = ["chrome-devtools-mcp"]\n',
            encoding="utf-8",
        )
        codex_err_stderr = (
            "Error loading config: data did not match any variant of untagged enum McpServerTransportConfig\n"
            "in `mcp_servers.chrome-devtools-shared`\n"
        )
        codex_ok_stdout = json.dumps({
            "type": "item.completed",
            "item": {"type": "agent_message", "text": "Codex recovered cleanly"},
        }) + "\n"

        wrapped_cmds: list[list[str]] = []

        def _fake_wrap(cmd: list[str], **kwargs: Any) -> tuple[list[str], dict[str, Any]]:
            self.assertIsNone(kwargs.get("chrome_cdp_ports"))
            wrapped_cmds.append(list(cmd))
            return list(cmd), {}

        popen_calls = 0

        def _fake_popen_recover(cmd: list[str], **_kw: Any) -> _FakePopen:
            nonlocal popen_calls
            popen_calls += 1
            if popen_calls == 1:
                return _FakePopen("", stderr_text=codex_err_stderr, returncode=1)
            return _FakePopen(codex_ok_stdout, stderr_text="", returncode=0)

        cfg_payload = {"default_adapter": "codex_local", "adapters": {"codex_local": {}}}
        with (
            mock.patch.dict("os.environ", {"SF_DISABLE_CLI_SANDBOX": "0", "CODEX_HOME": str(codex_home)}),
            mock.patch.object(cli_adapters, "WD_BLACK_SYSTEM", self.vol / "System"),
            mock.patch.object(cli_adapters, "_load_config", return_value=copy.deepcopy(cfg_payload)),
            mock.patch.object(cli_adapters, "_resolve_binary", return_value="/mock/codex"),
            mock.patch.object(cli_adapters, "_append_run"),
            mock.patch.object(tool_connectors, "get_enabled_tool_env", return_value={}),
            mock.patch("control_plane.mcp_broker.get_enabled_broker", return_value=None),
            mock.patch("control_plane.sandbox.codex_uses_blocked_local_router", return_value=False),
            mock.patch("control_plane.sandbox.wrap_cmd_in_seatbelt", side_effect=_fake_wrap),
            mock.patch.object(cli_adapters.subprocess, "Popen", side_effect=_fake_popen_recover),
        ):
            (self.vol / "System" / "Temp").mkdir(parents=True, exist_ok=True)
            res = cli_adapters.execute_prompt({
                "adapter_id": "codex_local",
                "prompt": "check codex",
                "cwd": str(SF_ROOT),
                "execution_mode": "review",
                "readonly": True,
                "timeout_seconds": 30,
            })

        self.assertTrue(res["ok"], res)
        self.assertEqual(popen_calls, 2)
        self.assertEqual(res.get("mcp_config_retry_count"), 1)
        # Attempt 1 preserved all 3 disable overrides; Attempt 2 dropped absent ones while keeping declared chrome-devtools
        self.assertIn("mcp_servers.chrome-devtools-shared.enabled=false", wrapped_cmds[0])
        self.assertNotIn("mcp_servers.chrome-devtools-shared.enabled=false", wrapped_cmds[1])
        self.assertNotIn("mcp_servers.chrome_devtools.enabled=false", wrapped_cmds[1])
        self.assertIn("mcp_servers.chrome-devtools.enabled=false", wrapped_cmds[1])

        # Persistent config.toml breakage must cap at 1 retry and emit actionable codex_mcp_config_error
        popen_calls_fail = 0

        def _fake_popen_always_fail(cmd: list[str], **_kw: Any) -> _FakePopen:
            nonlocal popen_calls_fail
            popen_calls_fail += 1
            return _FakePopen("", stderr_text=codex_err_stderr, returncode=1)

        with (
            mock.patch.dict("os.environ", {"SF_DISABLE_CLI_SANDBOX": "0", "CODEX_HOME": str(codex_home)}),
            mock.patch.object(cli_adapters, "WD_BLACK_SYSTEM", self.vol / "System"),
            mock.patch.object(cli_adapters, "_load_config", return_value=copy.deepcopy(cfg_payload)),
            mock.patch.object(cli_adapters, "_resolve_binary", return_value="/mock/codex"),
            mock.patch.object(cli_adapters, "_append_run"),
            mock.patch.object(tool_connectors, "get_enabled_tool_env", return_value={}),
            mock.patch("control_plane.mcp_broker.get_enabled_broker", return_value=None),
            mock.patch("control_plane.sandbox.codex_uses_blocked_local_router", return_value=False),
            mock.patch("control_plane.sandbox.wrap_cmd_in_seatbelt", side_effect=_fake_wrap),
            mock.patch.object(cli_adapters.subprocess, "Popen", side_effect=_fake_popen_always_fail),
        ):
            res_fail = cli_adapters.execute_prompt({
                "adapter_id": "codex_local",
                "prompt": "check codex fail",
                "cwd": str(SF_ROOT),
                "execution_mode": "review",
                "readonly": True,
                "timeout_seconds": 30,
            })

        self.assertFalse(res_fail["ok"])
        self.assertEqual(popen_calls_fail, 2, "Must never exceed 1 retry on Codex MCP config errors")
        self.assertEqual(res_fail.get("error_family"), "codex_mcp_config_error")
        self.assertEqual(res_fail.get("error_kind"), "mcp_config_error")
        self.assertIn("mcp_servers.chrome-devtools-shared", res_fail.get("error", ""))


if __name__ == "__main__":
    unittest.main(verbosity=2)
