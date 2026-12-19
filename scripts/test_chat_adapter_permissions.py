"""Offline permission contracts for chat providers and fallback attempts."""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "dashboard"))

import cli_adapters as cli  # noqa: E402
from adapters import http_agent_tools as tools, http_provider  # noqa: E402


class ChatAdapterPermissions(unittest.TestCase):
    def test_http_mode_matches_command_builder_and_dispatch(self):
        with tempfile.TemporaryDirectory() as tmp:
            for mode in ("plan", "plan_single", "planning", "request-review", "qa", "read-only", "typo"):
                with self.subTest(mode=mode):
                    self.assertEqual(cli.normalize_execution_mode(mode), "review")
                    self.assertTrue(all(t["readonly"] for t in tools.get_allowed_tool_specs(execution_mode=mode)))
                    self.assertIn("READ-ONLY", tools.build_tool_system_instruction(tmp, execution_mode=mode))
                    ok, _, _ = tools.execute_workspace_tool(
                        "write_file", {"path": "forbidden", "content": "test"}, cwd=tmp, execution_mode=mode
                    )
                    self.assertFalse(ok)
                    self.assertFalse((Path(tmp) / "forbidden").exists())

    def test_review_overrides_cli_defaults_on_resume(self):
        for aid, flag, extra in (
            ("claude_local", "--permission-mode", "--permission-mode=bypassPermissions --dangerously-skip-permissions --allowedTools Bash"),
            ("gemini_local", "--approval-mode", "--approval-mode yolo --yolo -y --allowed-tools run_shell_command"),
        ):
            with self.subTest(aid=aid):
                cmd = cli.build_command(
                    aid, "test", "test", session_id="current", readonly=True, execution_mode="turbo",
                    adapter_cfg={"extra_args": extra + " --resume=old --model old"},
                )
                self.assertEqual(cmd[cmd.index(flag) + 1], "plan")
                self.assertEqual(cmd[cmd.index("--resume") + 1], "current")
                self.assertNotRegex(" ".join(cmd), "old|yolo|bypassPermissions|skip-permissions|Bash|run_shell_command")

    def test_auto_cannot_be_upgraded_by_default_arguments(self):
        for aid, extra in (
            ("claude_local", "--permission-mode bypassPermissions --dangerously-skip-permissions"),
            ("gemini_local", "--approval-mode=yolo -y"),
        ):
            cmd = cli.build_command(aid, "test", "test", execution_mode="auto", adapter_cfg={"extra_args": extra})
            self.assertNotRegex(" ".join(cmd), "yolo|bypassPermissions|skip-permissions|-y")

    def test_warm_worker_recycled_after_connector_revocation(self):
        pool = cli.PersistentAgySessionPool()
        key = ("session", str(ROOT), "model", "turbo")
        stale = mock.Mock()
        stale.permission_scope = ("factory", {"allow_docker_socket": True})
        stale.lock.locked.return_value = False
        stale.last_used = cli.time.monotonic()
        pool._workers[key] = stale
        with (
            mock.patch.object(cli, "_resolve_chat_host_capabilities_safe", return_value={"allow_docker_socket": False}),
            mock.patch.object(pool, "build_persistent_cmd", side_effect=ValueError("skip replacement")),
        ):
            self.assertIsNone(pool.execute_turn(
                conv_key="session", project_slug="factory", binary_path="agy", prompt="next",
                cwd=str(ROOT), env={}, model="model", execution_mode="turbo",
            ))
        stale.close.assert_called_once()
        self.assertNotIn(key, pool._workers)

    def test_agy_auto_excludes_code_execution_and_sensitive_chrome_inspection(self):
        cmd = cli.build_command("agy_local", "agy", "inspect", execution_mode="auto")
        broker = mock.Mock()
        broker.list_tools_for_caller.side_effect = [
            [{"name": "sf_chrome_status"}],
            [{"name": "chrome_list_pages"}, {"name": "chrome_evaluate_script"}, {"name": "chrome_upload_file"}],
        ]
        cli._agy_chat_broker_permissions(cmd, broker, "factory", "auto", allow_chrome=True)
        self.assertIn("sf-tool-broker/chrome_list_pages", cmd[-1])
        self.assertNotIn("chrome_new_page", cmd[-1])  # Not advertised in this session.
        self.assertNotIn("chrome-devtools-shared", cmd[-1])
        self.assertNotRegex(cmd[-1], "evaluate_script|get_network_request|set_logpoints|upload_file")

    def test_chat_cli_does_not_grant_raw_cdp_even_in_turbo(self):
        from control_plane.sandbox import SandboxGateError

        for aid in ("codex_local", "agy_local"):
            with (
                self.subTest(adapter=aid),
                mock.patch.dict("os.environ", {"SF_AGY_PERSISTENT_SESSIONS": "0", "SF_DISABLE_CLI_SANDBOX": "0"}),
                mock.patch.object(cli, "_resolve_binary", return_value="/bin/echo"),
                mock.patch.object(cli, "_load_config", return_value={"adapters": {}}),
                mock.patch.object(cli, "_resolve_chat_host_capabilities_safe", return_value={
                    "allow_chrome_mcp": True, "chrome_cdp_ports": [9222],
                }),
                mock.patch("tool_connectors.get_enabled_tool_env", return_value={}),
                mock.patch("control_plane.mcp_broker.get_enabled_broker", return_value=None),
                mock.patch("control_plane.sandbox.codex_uses_blocked_local_router", return_value=False),
                mock.patch("control_plane.sandbox.wrap_cmd_in_seatbelt", side_effect=SandboxGateError("dry run")) as wrap,
            ):
                run = cli.execute_prompt({
                    "adapter_id": aid, "prompt": "test", "conversation_id": "session",
                    "execution_mode": "turbo", "cwd": str(ROOT),
                })
                self.assertIn("dry run", run["error"])
                self.assertIsNone(wrap.call_args.kwargs["chrome_cdp_ports"])
                if aid == "codex_local":
                    for name in ("chrome-devtools", "chrome-devtools-shared", "chrome_devtools"):
                        self.assertIn(f"mcp_servers.{name}.enabled=false", wrap.call_args.args[0])

    def test_empty_agy_stderr_permission_denial_is_structured(self):
        from adapters.parsing import parse_cli_output
        for msg in (
            "permission check failed: read_file is not allowed",
            "Permission that headless mode cannot prompt for read_file",
            "Denied by permission policy: read_file",
        ):
            with self.subTest(msg=msg):
                parsed = parse_cli_output("agy_local", "", msg)
                self.assertIn("permission_denied", parsed)
                self.assertTrue(parsed.get("error"))
                self.assertFalse(parsed.get("reply"))

    def test_http_retry_without_tools_ignores_unsolicited_tool_calls(self):
        response = {
            "cmd_preview": "mock", "raw_text": "", "http_status": 200, "model_used": "mock", "usage": {},
            "error_msg": "", "cancelled": False, "timed_out": False, "reply_text": "Text only",
            "tool_calls": [{"name": "write_file", "arguments": {"path": "ignored", "content": "test"}}],
        }
        rejected = {**response, "http_status": 400, "error_msg": "This model does not support tools"}
        with (
            mock.patch.object(http_provider, "_execute_single_http_round", side_effect=[rejected, response]) as rounds,
            mock.patch.object(http_provider, "execute_workspace_tool") as invoke,
        ):
            result = http_provider.execute_http_prompt(
                protocol="openai", base_url="https://example.test/v1", api_key="mock",
                model="mock", prompt="Test", enable_tools=True, execution_mode="auto", cwd=ROOT,
            )
        self.assertEqual(result["reply"], "Text only")
        self.assertIsNone(rounds.call_args.kwargs["tools"])
        invoke.assert_not_called()

    def test_readonly_survives_fallback_even_if_write_retry_allowed(self):
        with (
            mock.patch.object(cli, "find_codex_api_fallback_adapters", return_value=[("a", "m")]),
            mock.patch.object(cli, "execute_prompt", return_value={"ok": True}) as execute,
        ):
            cli.execute_prompt_with_codex_api_fallback(
                {"adapter_id": "codex_local", "prompt": "test", "execution_mode": "plan_single"},
                skip_codex_cli=True, allow_write_fallback=True,
            )
        req = execute.call_args.args[0]
        self.assertTrue(req["readonly"])
        self.assertEqual(req["execution_mode"], "review")

    def test_no_second_write_attempt_after_api_tools_or_denial(self):
        for skip, failure in (
            (False, {"error_kind": "permission_denied", "error": "auto-denied"}),
            (True, {"tool_events": [{"name": "edit_file"}], "error": "HTTP 401 unauthorized"}),
        ):
            with (
                self.subTest(skip=skip),
                mock.patch.object(cli, "find_codex_api_fallback_adapters", return_value=[("a", "m"), ("b", "m")]),
                mock.patch.object(cli, "execute_prompt", return_value={"ok": False, **failure}) as execute,
            ):
                cli.execute_prompt_with_codex_api_fallback(
                    {"adapter_id": "codex_local", "prompt": "test", "execution_mode": "auto"},
                    skip_codex_cli=skip, allow_write_fallback=True,
                )
                execute.assert_called_once()


if __name__ == "__main__":
    unittest.main()
