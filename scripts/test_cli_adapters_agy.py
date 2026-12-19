#!/usr/bin/env python3
"""Regression tests for Antigravity CLI (`agy_local`) stream-json, progress, and timeouts."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SF_ROOT = Path(__file__).resolve().parent.parent
if str(SF_ROOT / "dashboard") not in sys.path:
    sys.path.insert(0, str(SF_ROOT / "dashboard"))

import cli_adapters  # noqa: E402
import server as dashboard_server  # noqa: E402
from control_plane.planning_chat import (  # noqa: E402
    build_opening_prompt,
    build_sequential_turn_prompt,
    build_synthesis_prompt,
)


class TestAgyStreamJsonAndTimeouts(unittest.TestCase):
    def test_native_resume_keeps_mode_and_model(self) -> None:
        self.assertTrue(cli_adapters.get_adapter_spec("codex_local")["supports_resume"])
        cfg = {"extra_args": "--sandbox=danger-full-access --dangerously-bypass-approvals-and-sandbox "
                             "-c approval_policy=never -c model_reasoning_effort=high --ephemeral"}
        for mode, sandbox in (("review", "read-only"), ("auto", "workspace-write"), ("turbo", "")):
            cmd = cli_adapters.build_command(
                "codex_local", "codex", "second", model="gpt-6.3-astra", cwd=str(SF_ROOT),
                session_id="thread-42", execution_mode=mode, adapter_cfg=cfg,
            )
            self.assertEqual(cmd[-4:], ["resume", "thread-42", "--", "second"])
            self.assertEqual(cmd[cmd.index("-m") + 1], "gpt-6.3-astra")
            self.assertNotIn("--ephemeral", cmd)
            self.assertNotIn("approval_policy=never", cmd)
            self.assertNotIn("--sandbox=danger-full-access", cmd)
            self.assertIn("model_reasoning_effort=high", cmd)
            self.assertEqual("--dangerously-bypass-approvals-and-sandbox" in cmd, mode == "turbo")
            if sandbox:
                self.assertEqual(cmd[cmd.index("--sandbox") + 1], sandbox)
        self.assertNotIn("resume", cli_adapters.build_command("codex_local", "codex", "x", session_id="plan_1"))

    def test_agy_chat_mode_cannot_be_overridden_by_extra_flags(self) -> None:
        cfg = {"extra_args": "--mode accept-edits --disable-slash-commands --dangerously-skip-permissions "
                             "--conversation wrong --settings {} --effort high"}
        for mode in ("auto", "review", "turbo"):
            options = dict(adapter_cfg=cfg, execution_mode=mode, session_id="real", model="gemini-4-neon-high")
            commands = [
                cli_adapters.build_command("agy_local", "agy", "hello", **options),
                cli_adapters._AGY_POOL.build_persistent_cmd("agy", **options),
            ]
            for cmd in commands:
                self.assertEqual(cmd[cmd.index("--conversation") + 1], "real")
                self.assertNotIn("wrong", cmd)
                self.assertNotIn("--disable-slash-commands", cmd)
                self.assertIn("--effort", cmd)
                self.assertEqual("--dangerously-skip-permissions" in cmd, mode == "turbo")
                if mode != "turbo":
                    self.assertEqual(cmd[cmd.index("--mode") + 1], "plan" if mode == "review" else mode)

    def test_broker_token_hidden_in_history_context_and_command_preview(self) -> None:
        from control_plane.run_manager import redact_secrets
        token = "sfmb_" + "test_123-" * 5
        for value in (cli_adapters._redact_run_text(token), cli_adapters.format_command_preview([token]),
                      redact_secrets(token)):
            self.assertNotIn(token, value)
            self.assertIn("REDACTED", value)

    def test_agy_session_scoped_mcp_read_permissions(self) -> None:
        broker = mock.Mock()
        broker.list_tools_for_caller.return_value = [{"name": "sf_broker_status"}, {"name": "unexpected/*"}]
        for mode in ("review", "auto", "turbo"):
            cmd = cli_adapters.build_command("agy_local", "agy", "prompt", execution_mode=mode)
            cli_adapters._agy_chat_broker_permissions(cmd, broker, "beta", mode)
            if mode == "turbo":
                self.assertNotIn("--settings", cmd)
                continue
            broker.list_tools_for_caller.assert_called_with(
                {"adapter_id": "agy_local", "project_slug": "beta", "readonly": True})
            rules = json.loads(cmd[cmd.index("--settings") + 1])["permissions"]["allow"]
            self.assertEqual([r for r in rules if r.startswith("mcp")], ["mcp(sf-tool-broker/sf_broker_status)"])
            self.assertEqual("read_file" in rules, mode == "review")
        custom = ["agy", "--mode", "auto", "--settings", "local.json"]
        cli_adapters._agy_chat_broker_permissions(custom, broker, "beta", "auto")
        self.assertEqual(custom[-2:], ["--settings", "local.json"])

    def test_auto_git_reads_are_local_and_independent_of_mcp(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            head = root / ".git/HEAD"
            ref = root / ".git/refs/heads/feature/one"
            ref.parent.mkdir(parents=True)
            head.write_text("ref: refs/heads/feature/one\n")
            self.assertEqual(cli_adapters._agy_git_read_rules(str(root)), [f"read_file({head})"])
            ref.write_text("a" * 40)
            broker = mock.Mock()
            broker.list_tools_for_caller.return_value = [{"name": "sf_broker_status"}]
            for source in (None, broker):
                cmd = ["agy", "--mode", "auto"]
                cli_adapters._agy_chat_broker_permissions(cmd, source, "demo", "auto", cwd=str(root))
                self.assertEqual(cmd.count("--settings"), 1)
                rules = json.loads(cmd[cmd.index("--settings") + 1])["permissions"]["allow"]
                expected = [f"read_file({head})", f"read_file({ref})"]
                if source:
                    expected.append("mcp(sf-tool-broker/sf_broker_status)")
                self.assertEqual(rules, expected)
            custom = ["agy", "--settings=custom.json"]
            cli_adapters._agy_chat_broker_permissions(custom, broker, "demo", "auto", cwd=str(root))
            self.assertEqual(custom, ["agy", "--settings=custom.json"])

    def test_auto_git_hook_reads_are_exact_regular_files_only(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            hooks = root / ".git/hooks"
            hooks.mkdir(parents=True)
            (root / ".git/HEAD").write_text("ref: refs/heads/main\n")
            (root / ".git/refs/heads").mkdir(parents=True)
            (root / ".git/refs/heads/main").write_text("a" * 40)
            pre_commit = hooks / "pre-commit"
            pre_push = hooks / "pre-push"
            pre_commit.write_text("#!/bin/sh\n", encoding="utf-8")
            pre_push.write_text("#!/bin/sh\n", encoding="utf-8")
            rules = cli_adapters._agy_git_read_rules(str(root))
            self.assertIn(f"read_file({pre_commit})", rules)
            self.assertIn(f"read_file({pre_push})", rules)
            outside = root / "outside-hook"
            outside.write_text("secret", encoding="utf-8")
            pre_commit.unlink()
            pre_commit.symlink_to(outside)
            rules = cli_adapters._agy_git_read_rules(str(root))
            self.assertNotIn(f"read_file({pre_commit})", rules)

    def test_git_rule_rejects_symlinks_path_traversal_and_globs(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            secret = root / "secret"
            secret.write_text("private")
            head = root / ".git/HEAD"
            (head.parent / "refs/heads").mkdir(parents=True)
            ref = head.parent / "refs/heads/main"
            ref.symlink_to(secret)
            for name in ("main", "../../../secret", "*", "foo)"):
                head.write_text(f"ref: refs/heads/{name}\n")
                self.assertEqual(cli_adapters._agy_git_read_rules(str(root)), [f"read_file({head})"])
            head.unlink()
            head.symlink_to(secret)
            self.assertEqual(cli_adapters._agy_git_read_rules(str(root)), [])
            linked = root / "other"
            linked.mkdir()
            (linked / ".git").symlink_to(head.parent)
            self.assertEqual(cli_adapters._agy_git_read_rules(str(linked)), [])

    def test_read_denial_does_not_suggest_turbo_or_claim_success(self) -> None:
        step = {"step_type": "tool", "tool_name": "read_file", "state": "ERROR",
                "tool_info": {"parameters": {"Path": "/repo/.git/HEAD"},
                              "error": {"message": "permission check failed for read_file: user denied permission"}}}
        event = cli_adapters._extract_progress_event("agy_local", json.dumps({"event": "step_update", "step_update": step}))
        self.assertEqual(event["tool_event"]["state"], "error")
        self.assertNotIn("Đã đọc", event["stage"])
        run = {"ok": False, "permission_denied": {"permissions": ["read_file"],
               "blocked_tools": [{"tool_name": "read_file", "target": "/repo/.git/HEAD"}]}}
        for mode in ("auto", "review"):
            message, md = dashboard_server._format_permission_denied_reply("agy_local", run, execution_mode=mode)
            self.assertNotIn("Turbo", message)
            self.assertNotIn("permissions.allow", message)
            self.assertIn("/repo/.git/HEAD", message)
            self.assertEqual(md["settings_hint"], "")

    def test_long_chat_stdin_and_full_response(self) -> None:
        prompt = "Tin nhắn dài " * 23000 + "FINAL_MARKER"
        with tempfile.TemporaryDirectory() as td:
            fake = Path(td) / "chat"
            fake.write_text(
                "#!/usr/bin/env python3\n"
                "import json,sys\n"
                "s=sys.stdin.read()\n"
                "if '--input-format' in sys.argv: s=json.loads(s)['message']['content']\n"
                "assert 'FINAL_MARKER' not in str(sys.argv)\n"
                "print(json.dumps({'response':s}))\n",
                encoding="utf-8",
            )
            fake.chmod(0o700)
            with (
                mock.patch.dict("os.environ", {"CODEX_HOME": td, "SF_AGY_PERSISTENT_SESSIONS": "0"}),
                mock.patch.object(cli_adapters, "_append_run"),
                mock.patch.object(cli_adapters, "_resolve_binary", return_value=str(fake)),
                mock.patch.object(cli_adapters, "_load_config", return_value={"adapters": {}}),
                mock.patch("tool_connectors.get_enabled_tool_env", return_value={}),
            ):
                for aid in ("codex_local", "agy_local"):
                    run = cli_adapters.execute_prompt(dict(
                        adapter_id=aid, prompt=prompt, conversation_id="long", execution_mode="review",
                    ))
                    self.assertTrue(run["ok"], run.get("error"))
                    self.assertEqual(run["reply"], prompt)
                    self.assertNotIn("FINAL_MARKER", run["command_preview"])
                    self.assertLess(len(cli_adapters._sanitize_run_entry_for_disk(run)["reply"]), len(prompt))

    def test_codex_reconnect_final_answer_and_mcp_tool_status(self) -> None:
        events = [
            {"type": "thread.started", "thread_id": "thread-42"},
            {"type": "error", "message": "Reconnecting... 1/5"},
            {"type": "item.completed", "item": {"type": "agent_message", "text": "Working"}},
            {"type": "item.completed", "item": {"type": "agent_message", "phase": "final_answer", "text": "Done"}},
            {"type": "turn.completed"},
        ]
        parsed = cli_adapters.parse_cli_output("codex_local", "\n".join(map(json.dumps, events)), "")
        self.assertEqual(parsed["reply"], "Done")
        self.assertFalse(parsed.get("error"))
        item = {"type": "mcp_tool_call", "id": "unique", "server": "sf", "tool": "status", "arguments": "private"}
        for kind, state in (("item.started", "running"), ("item.completed", "done")):
            event = cli_adapters._extract_progress_event("codex_local", json.dumps({"type": kind, "item": item}))
            self.assertEqual(event["tool_event"]["state"], state)
            self.assertNotIn("private", str(event))

    def test_chat_attachments_scoped_to_conversation(self) -> None:
        cid = "conv_123_0123abcd"
        self.assertEqual(cli_adapters._chat_attachment_dirs("../other"), [])
        self.assertEqual(cli_adapters._chat_attachment_dirs("conv_123_0123abcd/../other"), [])
        self.assertEqual(cli_adapters._chat_attachment_dirs(cid + ":lead"), cli_adapters._chat_attachment_dirs(cid))
        self.assertEqual(Path(cli_adapters._chat_attachment_dirs(cid)[0]).name, cid)

    def test_01_build_command_uses_stream_json_and_headroom_timeout(self) -> None:
        cmd = cli_adapters.build_command(
            "agy_local",
            "/Users/sever/.local/bin/agy",
            "Analyze architecture",
            model="gemini-4-carbon-medium",
            timeout_seconds=420,
            readonly=True,
        )
        self.assertIn("--output-format", cmd)
        self.assertEqual(cmd[cmd.index("--output-format") + 1], "stream-json")
        self.assertIn("--print-timeout", cmd)
        self.assertEqual(cmd[cmd.index("--print-timeout") + 1], "435s")
        self.assertIn("--disable-slash-commands", cmd)
        self.assertEqual(cmd[cmd.index("--model") + 1], "gemini-4-carbon-medium")

        # Respect explicit overrides in extra_args without duplicating flags
        cmd_override = cli_adapters.build_command(
            "agy_local",
            "/Users/sever/.local/bin/agy",
            "Ping",
            timeout_seconds=90,
            adapter_cfg={"extra_args": "--output-format json --print-timeout 60s"},
        )
        self.assertEqual(cmd_override.count("--output-format"), 1)
        self.assertEqual(cmd_override[cmd_override.index("--output-format") + 1], "json")
        self.assertEqual(cmd_override.count("--print-timeout"), 1)
        self.assertEqual(cmd_override[cmd_override.index("--print-timeout") + 1], "60s")

    def test_02_parse_agy_stream_json_complete_trace(self) -> None:
        lines = [
            json.dumps({
                "event": "init",
                "conversation_id": "conv-123",
                "init": {"model": "gemini-4-neon-low", "cwd": "/tmp/repo", "tools": ["read_file"]},
            }),
            json.dumps({
                "event": "step_update",
                "step_update": {"conversation_id": "conv-123", "step_index": 0, "state": "DONE", "step_type": "user_input"},
            }),
            json.dumps({
                "event": "step_update",
                "step_update": {
                    "conversation_id": "conv-123",
                    "step_index": 1,
                    "state": "ACTIVE",
                    "step_type": "agent_response",
                    "text_delta": "Let me read the file first.",
                },
            }),
            json.dumps({
                "event": "step_update",
                "step_update": {
                    "conversation_id": "conv-123",
                    "step_index": 2,
                    "state": "ACTIVE",
                    "step_type": "tool",
                    "tool_name": "read_file",
                    "tool_info": {"name": "read_file", "parameters": {"Path": "/repo/app/main.py"}},
                },
            }),
            json.dumps({
                "event": "step_update",
                "step_update": {
                    "conversation_id": "conv-123",
                    "step_index": 3,
                    "state": "ACTIVE",
                    "step_type": "agent_response",
                    "text_delta": "Final ",
                },
            }),
            json.dumps({
                "event": "step_update",
                "step_update": {
                    "conversation_id": "conv-123",
                    "step_index": 3,
                    "state": "DONE",
                    "step_type": "agent_response",
                    "text_delta": "answer.",
                    "usage": {"input_tokens": 100, "output_tokens": 20, "total_tokens": 120},
                },
            }),
            json.dumps({
                "event": "result",
                "result": {
                    "conversation_id": "conv-123",
                    "status": "SUCCESS",
                    "response": "Final answer.\n",
                    "duration_seconds": 9.5,
                    "num_turns": 1,
                    "usage": {
                        "input_tokens": 18266,
                        "output_tokens": 215,
                        "thinking_tokens": 94,
                        "cache_read_tokens": 13811,
                        "total_tokens": 18481,
                    },
                },
            }),
        ]
        parsed = cli_adapters.parse_cli_output("agy_local", "\n".join(lines), "")
        self.assertEqual(parsed["parsed_format"], "stream-json")
        self.assertEqual(parsed["session_id"], "conv-123")
        self.assertEqual(parsed["model_used"], "gemini-4-neon-low")
        self.assertEqual(parsed["reply"], "Final answer.")
        # Authoritative cumulative usage from result event wins over single-step usage
        self.assertEqual(parsed["usage"]["input_tokens"], 18266)
        self.assertEqual(parsed["usage"]["output_tokens"], 215)
        self.assertEqual(parsed["usage"]["total_tokens"], 18481)
        self.assertEqual(parsed["usage"]["thinking_tokens"], 94)
        self.assertEqual(parsed["usage"]["cache_read_tokens"], 13811)

    def test_03_parse_agy_stream_json_interrupted_and_legacy_json(self) -> None:
        # Case A: Interrupted mid-response (no final result event) -> recovers streamed text_delta
        interrupted_mid_text = "\n".join([
            json.dumps({"event": "init", "conversation_id": "conv-a", "init": {"model": "gemini-4-carbon-high"}}),
            json.dumps({"event": "step_update", "step_update": {"step_type": "tool", "tool_name": "read_file", "state": "DONE"}}),
            json.dumps({"event": "step_update", "step_update": {"step_type": "agent_response", "state": "ACTIVE", "text_delta": "### 1. Plan\n"}}),
            json.dumps({"event": "step_update", "step_update": {"step_type": "agent_response", "state": "ACTIVE", "text_delta": "Part 2"}}),
        ])
        p_mid = cli_adapters.parse_cli_output("agy_local", interrupted_mid_text, "error: interrupted\n")
        self.assertEqual(p_mid["parsed_format"], "stream-json")
        self.assertEqual(p_mid["session_id"], "conv-a")
        self.assertEqual(p_mid["model_used"], "gemini-4-carbon-high")
        self.assertEqual(p_mid["reply"], "### 1. Plan\nPart 2")

        # Case B: Interrupted during tool use (no text_delta yet) -> reply stays empty, never leaks raw JSON!
        interrupted_no_text = "\n".join([
            json.dumps({"event": "init", "conversation_id": "conv-b", "init": {"model": "gemini-4-carbon-high"}}),
            json.dumps({"event": "step_update", "step_update": {"step_type": "tool", "tool_name": "read_file", "state": "ACTIVE"}}),
        ])
        p_empty = cli_adapters.parse_cli_output("agy_local", interrupted_no_text, "error: interrupted\n")
        self.assertEqual(p_empty["parsed_format"], "stream-json")
        self.assertEqual(p_empty["reply"], "")

        # Case C: Error result event
        err_stream = "\n".join([
            json.dumps({"event": "init", "conversation_id": "conv-c", "init": {"model": "gemini-4-neon-high"}}),
            json.dumps({"event": "result", "result": {"conversation_id": "conv-c", "status": "ERROR", "error": "quota exceeded"}}),
        ])
        p_err = cli_adapters.parse_cli_output("agy_local", err_stream, "")
        self.assertEqual(p_err.get("error"), "quota exceeded")
        self.assertEqual(p_err["reply"], "")

        # Case D: Legacy single-object --output-format json remains supported
        legacy_json = json.dumps({
            "conversation_id": "conv-legacy",
            "status": "SUCCESS",
            "response": "PONG",
            "usage": {"input_tokens": 100, "output_tokens": 2, "total_tokens": 102},
        })
        p_leg = cli_adapters.parse_cli_output("agy_local", legacy_json, "")
        self.assertEqual(p_leg["parsed_format"], "json")
        self.assertEqual(p_leg["session_id"], "conv-legacy")
        self.assertEqual(p_leg["reply"], "PONG")

    def test_04_extract_agy_progress_events(self) -> None:
        ev_init = cli_adapters._extract_progress_event(
            "agy_local",
            json.dumps({"event": "init", "init": {"model": "gemini-4-carbon-high"}}),
        )
        assert ev_init is not None
        self.assertIn("Đã kết nối", ev_init["stage"])
        self.assertIn("gemini-4-carbon-high", ev_init["stage"])
        self.assertFalse(ev_init["step"])

        ev_read = cli_adapters._extract_progress_event(
            "agy_local",
            json.dumps({
                "event": "step_update",
                "step_update": {
                    "state": "ACTIVE",
                    "step_type": "tool",
                    "tool_name": "read_file",
                    "tool_info": {"parameters": {"Path": "/repo/feedcrawler/account_pools.py"}},
                },
            }),
        )
        assert ev_read is not None
        self.assertIn("Đang đọc: account_pools.py", ev_read["stage"])
        self.assertTrue(ev_read["step"])

        ev_cmd = cli_adapters._extract_progress_event(
            "agy_local",
            json.dumps({
                "event": "step_update",
                "step_update": {
                    "state": "ACTIVE",
                    "step_type": "tool",
                    "tool_name": "run_command",
                    "tool_info": {"parameters": {"CommandLine": "grep -n discovery src/app.ts"}},
                },
            }),
        )
        assert ev_cmd is not None
        self.assertIn("Đang chạy lệnh: grep -n discovery", ev_cmd["stage"])
        self.assertTrue(ev_cmd["step"])

        ev_delta = cli_adapters._extract_progress_event(
            "agy_local",
            json.dumps({
                "event": "step_update",
                "step_update": {"state": "ACTIVE", "step_type": "agent_response", "text_delta": "Hello"},
            }),
        )
        assert ev_delta is not None
        self.assertEqual(ev_delta["stage"], "Đang viết phản hồi...")
        self.assertFalse(ev_delta["step"])

        ev_res = cli_adapters._extract_progress_event(
            "agy_local",
            json.dumps({"event": "result", "result": {"status": "SUCCESS"}}),
        )
        assert ev_res is not None
        self.assertEqual(ev_res["stage"], "Đang hoàn tất câu trả lời...")

    def test_05_resolve_effective_timeout_and_failure_formatting(self) -> None:
        with tempfile.TemporaryDirectory(prefix="sf_cli_cfg_") as td:
            cfg_file = Path(td) / "ai-cli-config.json"
            cfg_file.write_text(
                json.dumps({
                    "default_adapter": "agy_local",
                    "adapters": {
                        "agy_local": {"timeout_seconds": 540},
                        "codex_local": {"timeout_seconds": 90},
                    },
                }),
                encoding="utf-8",
            )
            with mock.patch.object(cli_adapters, "CONFIG_PATH", cfg_file):
                # Higher user config wins over default
                self.assertEqual(
                    cli_adapters.resolve_effective_timeout("agy_local", default_seconds=420),
                    540,
                )
                # Lower generic config (90s) does not undercut Planning default (420s)
                self.assertEqual(
                    cli_adapters.resolve_effective_timeout("codex_local", default_seconds=420),
                    420,
                )
                # Unknown/unconfigured adapter falls back to default
                self.assertEqual(
                    cli_adapters.resolve_effective_timeout("claude_local", default_seconds=300),
                    300,
                )

        # Timeout failure suppresses redundant `error: interrupted` stderr and keeps partial reply
        stderr_hint, partial = dashboard_server._format_cli_failure_details({
            "timed_out": True,
            "raw_stderr": "error: interrupted\n",
            "reply": "### 1. Draft plan\nPartial content here.",
        })
        self.assertEqual(stderr_hint, "")
        self.assertIn("Partial content here.", partial)

        # Non-timeout error preserves stderr and does not treat reply as partial draft
        stderr_hint2, partial2 = dashboard_server._format_cli_failure_details({
            "timed_out": False,
            "raw_stderr": "auth failed: token expired",
            "reply": "raw",
        })
        self.assertIn("auth failed", stderr_hint2)
        self.assertEqual(partial2, "")

    def test_06_planning_prompts_include_inspection_budget(self) -> None:
        p1 = {"id": "a1", "name": "Architect", "role": "architect", "persona": "Arch", "adapter_id": "agy_local", "model": "gemini-4-carbon-medium"}
        p2 = {"id": "a2", "name": "Critic", "role": "critic", "persona": "Crit", "adapter_id": "codex_local", "model": "gpt-6-astra"}
        prop = build_opening_prompt(
            project_slug="demo",
            feature_id=None,
            participant=p1,
            all_participants=[p1, p2],
            compiled_prompt_context="state",
            user_goal="evaluate idea",
        )
        self.assertIn("3–5 targeted source files", prop)

        crit = build_sequential_turn_prompt(
            project_slug="demo",
            feature_id=None,
            participant=p2,
            all_participants=[p1, p2],
            round_num=1,
            max_rounds=3,
            compiled_prompt_context="state",
            user_goal="evaluate idea",
            prior_entries=[{"participant": p1, "phase": "opening", "round": 1, "content": "Prop"}],
        )
        self.assertIn("1–2 specific files", crit)

        synth = build_synthesis_prompt(
            project_slug="demo",
            feature_id=None,
            lead=p1,
            compiled_prompt_context="state",
            user_goal="evaluate idea",
            all_entries=[{"participant": p1, "phase": "opening", "round": 1, "content": "Prop"}],
        )
        self.assertIn("avoid extra codebase scans", synth)

    def test_07_execution_modes_review_auto_turbo_cli_flags(self) -> None:
        # Antigravity CLI (`agy_local`)
        agy_rev = cli_adapters.build_command("agy_local", "/usr/bin/agy", "Check code", execution_mode="review")
        self.assertNotIn("--disable-slash-commands", agy_rev)
        self.assertNotIn("--dangerously-skip-permissions", agy_rev)
        self.assertEqual(agy_rev[agy_rev.index("--mode") + 1], "plan")

        agy_auto = cli_adapters.build_command("agy_local", "/usr/bin/agy", "Fix bug", execution_mode="auto")
        self.assertIn("--mode", agy_auto)
        self.assertEqual(agy_auto[agy_auto.index("--mode") + 1], "auto")
        self.assertNotIn("--dangerously-skip-permissions", agy_auto)

        agy_turbo = cli_adapters.build_command("agy_local", "/usr/bin/agy", "Ship it", execution_mode="turbo")
        self.assertIn("--dangerously-skip-permissions", agy_turbo)
        self.assertNotIn("--mode", agy_turbo)

        # Persistent warm pool command mirrors execution modes
        pool = cli_adapters.PersistentAgySessionPool()
        self.assertIn("--mode", pool.build_persistent_cmd("/usr/bin/agy", execution_mode="auto"))
        self.assertIn("--dangerously-skip-permissions", pool.build_persistent_cmd("/usr/bin/agy", execution_mode="turbo"))
        self.assertNotIn("--dangerously-skip-permissions", pool.build_persistent_cmd("/usr/bin/agy", execution_mode="review"))

        # OpenAI Codex CLI (`codex_local`)
        cx_rev = cli_adapters.build_command("codex_local", "/usr/bin/codex", "Audit", execution_mode="review")
        self.assertEqual(cx_rev[cx_rev.index("--sandbox") + 1], "read-only")
        self.assertNotIn("--dangerously-bypass-approvals-and-sandbox", cx_rev)

        cx_auto = cli_adapters.build_command("codex_local", "/usr/bin/codex", "Fix", execution_mode="auto")
        self.assertEqual(cx_auto[cx_auto.index("--sandbox") + 1], "workspace-write")
        self.assertNotIn("--dangerously-bypass-approvals-and-sandbox", cx_auto)

        cx_turbo = cli_adapters.build_command("codex_local", "/usr/bin/codex", "Refactor", execution_mode="turbo")
        self.assertIn("--dangerously-bypass-approvals-and-sandbox", cx_turbo)
        self.assertNotIn("--sandbox", cx_turbo)

        # Claude Code (`claude_local`)
        cc_rev = cli_adapters.build_command("claude_local", "/usr/bin/claude", "Audit", execution_mode="review")
        self.assertEqual(cc_rev[cc_rev.index("--permission-mode") + 1], "plan")
        cc_auto = cli_adapters.build_command("claude_local", "/usr/bin/claude", "Edit", execution_mode="auto")
        self.assertEqual(cc_auto[cc_auto.index("--permission-mode") + 1], "acceptEdits")
        cc_turbo = cli_adapters.build_command("claude_local", "/usr/bin/claude", "Ship", execution_mode="turbo")
        self.assertIn("--dangerously-skip-permissions", cc_turbo)

        # Gemini CLI (`gemini_local`)
        gm_turbo = cli_adapters.build_command("gemini_local", "/usr/bin/gemini", "Run", execution_mode="turbo")
        self.assertIn("--yolo", gm_turbo)
        gm_rev = cli_adapters.build_command("gemini_local", "/usr/bin/gemini", "Explain", execution_mode="review")
        self.assertNotIn("--yolo", gm_rev)

    def test_08_activity_aware_timeout_bounds_and_subprocess_behavior(self) -> None:
        # 1) Pure bounds calculation (8-hour continuous runtime ceiling for coding turns, strict for probes/<=60s)
        self.assertEqual(cli_adapters._compute_timeout_bounds(45, probe_mode=True), (45.0, 45.0))
        self.assertEqual(cli_adapters._compute_timeout_bounds(60, probe_mode=False), (60.0, 60.0))
        self.assertEqual(cli_adapters._compute_timeout_bounds(300, probe_mode=False), (300.0, 28800.0))
        self.assertEqual(cli_adapters._compute_timeout_bounds(600, probe_mode=False), (600.0, 28800.0))
        self.assertEqual(cli_adapters._compute_timeout_bounds(3600, probe_mode=False), (3600.0, 28800.0))
        self.assertEqual(cli_adapters._compute_timeout_bounds(600, probe_mode=False, max_wall_seconds=0), (600.0, None))
        with mock.patch.dict("os.environ", {"SF_CLI_MAX_WALL_SECONDS": "0"}):
            self.assertEqual(cli_adapters._compute_timeout_bounds(600, probe_mode=False), (600.0, None))

        # 1b) BSD/macOS ps cputime parser
        self.assertAlmostEqual(cli_adapters._parse_ps_cputime("0:01.25"), 1.25)
        self.assertAlmostEqual(cli_adapters._parse_ps_cputime("12:34.50"), 754.5)
        self.assertAlmostEqual(cli_adapters._parse_ps_cputime("2:03:04"), 7384.0)
        self.assertAlmostEqual(cli_adapters._parse_ps_cputime("1-01:00:00"), 90000.0)

        # 1c) Bounded stream capture preserves header (thread.started) + final tail under strict byte limit
        cap = cli_adapters._BoundedStreamCapture(max_bytes=1200, keep_head_lines=2)
        cap.append(json.dumps({"type": "thread.started", "thread_id": "tid-long-run"}) + "\n")
        cap.append(json.dumps({"type": "turn.started"}) + "\n")
        for i in range(100):
            cap.append(json.dumps({"type": "item.completed", "item": {"id": f"r{i}", "type": "reasoning", "text": "x" * 120}}) + "\n")
        cap.append(json.dumps({"type": "item.completed", "item": {"id": "final", "type": "agent_message", "text": "6-hour task complete!"}}) + "\n")
        self.assertTrue(cap.truncated)
        self.assertLess(len(cap.getvalue().encode("utf-8")), 2500)
        parsed_long = cli_adapters.parse_cli_output("codex_local", cap.getvalue(), "")
        self.assertEqual(parsed_long["session_id"], "tid-long-run")
        self.assertEqual(parsed_long["reply"], "6-hour task complete!")

        # 2) Real subprocess tests for sliding idle timeout vs CPU liveness vs stall vs hard wall-clock ceiling
        with tempfile.TemporaryDirectory(prefix="sf_sliding_to_") as td:
            cfg_file = Path(td) / "ai-cli-config.json"
            runs_file = Path(td) / "ai-cli-runs.json"
            cfg_file.write_text(json.dumps({"default_adapter": "codex_local", "adapters": {}}), encoding="utf-8")
            runs_file.write_text("[]", encoding="utf-8")

            # Fake CLI script that accepts mode in prompt: "stream" | "stall" | "spam" | "silent_work"
            fake_cli = Path(td) / "fake_codex.py"
            fake_cli.write_text(
                "#!/usr/bin/env python3\n"
                "import json, sys, time\n"
                "mode = sys.argv[-1]\n"
                "if mode == 'stream':\n"
                "    for i in range(6):\n"
                "        print(json.dumps({'type': 'item.completed', 'item': {'id': f'r{i}', 'type': 'reasoning', 'text': f'step {i}'}}), flush=True)\n"
                "        time.sleep(0.15)\n"
                "    print(json.dumps({'type': 'item.completed', 'item': {'id': 'm1', 'type': 'agent_message', 'text': 'All done!'}}), flush=True)\n"
                "elif mode == 'silent_work':\n"
                "    print(json.dumps({'type': 'item.started', 'item': {'id': 'c1', 'type': 'command_execution', 'command': 'npm install'}}), flush=True)\n"
                "    time.sleep(0.95)\n"
                "    print(json.dumps({'type': 'item.completed', 'item': {'id': 'm1', 'type': 'agent_message', 'text': 'Silent build done!'}}), flush=True)\n"
                "elif mode == 'stall':\n"
                "    print(json.dumps({'type': 'item.completed', 'item': {'id': 'r0', 'type': 'reasoning', 'text': 'starting'}}), flush=True)\n"
                "    time.sleep(5)\n"
                "elif mode == 'spam':\n"
                "    while True:\n"
                "        print(json.dumps({'type': 'item.completed', 'item': {'id': 'r0', 'type': 'reasoning', 'text': 'tick'}}), flush=True)\n"
                "        time.sleep(0.1)\n",
                encoding="utf-8",
            )
            fake_cli.chmod(0o755)

            with (
                mock.patch.dict("os.environ", {"CODEX_HOME": td}),
                mock.patch.object(cli_adapters, "CONFIG_PATH", cfg_file),
                mock.patch.object(cli_adapters, "RUNS_PATH", runs_file),
                mock.patch.object(cli_adapters, "MIN_TIMEOUT_SECONDS", 0.2),
                mock.patch.object(cli_adapters, "_resolve_binary", return_value=str(fake_cli)),
                mock.patch.object(
                    cli_adapters,
                    "build_command",
                    side_effect=lambda _aid, bp, prompt, **_kw: [sys.executable, bp, prompt],
                ),
            ):
                # A) Actively streaming process runs ~0.9s (> 0.45s idle timeout) and SUCCEEDS!
                res_stream = cli_adapters.execute_prompt({
                    "adapter_id": "codex_local",
                    "prompt": "stream",
                    "cwd": str(SF_ROOT),
                    "timeout_seconds": 0.45,
                    "max_wall_seconds": 3.0,
                })
                self.assertTrue(res_stream["ok"], res_stream)
                self.assertFalse(res_stream["timed_out"])
                self.assertEqual(res_stream["reply"], "All done!")

                # B) Silent long-running tool whose process-group CPU advances stays alive PAST idle_timeout!
                cpu_counter = {"v": 0.0}

                def _fake_active_cpu(_pgid: int) -> tuple[int, float]:
                    cpu_counter["v"] += 0.25
                    return (2, cpu_counter["v"])

                with mock.patch.object(cli_adapters, "_probe_process_group_liveness", side_effect=_fake_active_cpu):
                    res_silent = cli_adapters.execute_prompt({
                        "adapter_id": "codex_local",
                        "prompt": "silent_work",
                        "cwd": str(SF_ROOT),
                        "timeout_seconds": 0.45,
                        "max_wall_seconds": 3.0,
                    })
                self.assertTrue(res_silent["ok"], res_silent)
                self.assertFalse(res_silent["timed_out"])
                self.assertEqual(res_silent["reply"], "Silent build done!")

                # C) Truly stalled process (zero stdout AND zero CPU advancement) -> killed at idle timeout
                with mock.patch.object(cli_adapters, "_probe_process_group_liveness", return_value=(1, 0.02)):
                    res_stall = cli_adapters.execute_prompt({
                        "adapter_id": "codex_local",
                        "prompt": "stall",
                        "cwd": str(SF_ROOT),
                        "timeout_seconds": 0.4,
                        "max_wall_seconds": 3.0,
                    })
                self.assertFalse(res_stall["ok"])
                self.assertTrue(res_stall["timed_out"])
                self.assertIn("without output", res_stall["error"])

                # D) Infinite spammer still gets terminated at hard max_wall_seconds
                res_spam = cli_adapters.execute_prompt({
                    "adapter_id": "codex_local",
                    "prompt": "spam",
                    "cwd": str(SF_ROOT),
                    "timeout_seconds": 0.4,
                    "max_wall_seconds": 0.9,
                })
                self.assertFalse(res_spam["ok"])
                self.assertTrue(res_spam["timed_out"])
                self.assertIn("max runtime limit", res_spam["error"])

    def test_09_codex_file_change_progress_and_timeout_formatting(self) -> None:
        # Codex file_change event produces rich tool_event progress
        ev_fc = cli_adapters._extract_progress_event(
            "codex_local",
            json.dumps({
                "type": "item.completed",
                "item": {
                    "id": "item_12",
                    "type": "file_change",
                    "changes": [
                        {"path": "/repo/src/storage.ts", "kind": "add"},
                        {"path": "/repo/src/store.ts", "kind": "add"},
                    ],
                },
            }),
        )
        assert ev_fc is not None
        self.assertIn("Đã sửa tệp: storage.ts, store.ts", ev_fc["stage"])
        self.assertEqual(ev_fc["tool_event"]["name"], "file_change")
        self.assertEqual(ev_fc["tool_event"]["state"], "done")

        # Benign Codex stdin + rmcp AuthRequired startup stderr is suppressed on timeout
        noisy_codex_stderr = (
            "Reading additional input from stdin...\n"
            "2026-12-04T12:53:12.094051Z ERROR rmcp::transport::worker: worker quit with fatal: "
            "Transport channel closed, when AuthRequired(AuthRequiredError { www_authenticate_header: \"Bearer\" })\n"
        )
        hint, partial = dashboard_server._format_cli_failure_details({
            "timed_out": True,
            "raw_stderr": noisy_codex_stderr,
            "reply": "Partial codex draft.",
        })
        self.assertEqual(hint, "")
        self.assertEqual(partial, "Partial codex draft.")

        # Adapter-specific timeout suggestions do not suggest Gemini models for Codex
        codex_sugg = dashboard_server._format_timeout_suggestion("codex_local")
        self.assertIn("gpt-5.6-sol", codex_sugg)
        self.assertNotIn("gemini-4-neon-medium", codex_sugg)
        agy_sugg = dashboard_server._format_timeout_suggestion("agy_local")
        self.assertIn("gemini-4-neon-medium", agy_sugg)

        # Higher ceiling up to 1800s is respected
        with tempfile.TemporaryDirectory(prefix="sf_cli_cfg_hi_") as td:
            cfg_file = Path(td) / "ai-cli-config.json"
            cfg_file.write_text(
                json.dumps({"default_adapter": "codex_local", "adapters": {"codex_local": {"timeout_seconds": 1200}}}),
                encoding="utf-8",
            )
            with mock.patch.object(cli_adapters, "CONFIG_PATH", cfg_file):
                self.assertEqual(cli_adapters.resolve_effective_timeout("codex_local", default_seconds=420), 1200)

    def test_10_permission_denied_parsing_progress_and_chat_formatting(self) -> None:
        blocked_cmd = "launchctl kickstart -k gui/501/com.feedcontrolbot.rub-web"
        stream_stdout = "\n".join([
            json.dumps({
                "event": "init",
                "conversation_id": "7b01795b-91eb-4c7a-8839-e4e05345ac2e",
                "init": {"model": "gemini-4-neon-high"},
            }),
            json.dumps({
                "event": "step_update",
                "step_update": {
                    "conversation_id": "7b01795b-91eb-4c7a-8839-e4e05345ac2e",
                    "step_index": 105,
                    "state": "ERROR",
                    "step_type": "tool",
                    "tool_name": "run_command",
                    "tool_info": {
                        "name": "run_command",
                        "parameters": {"CommandLine": blocked_cmd},
                        "error": {
                            "type": "TOOL_ERROR",
                            "message": (
                                f'permission check failed for unsandboxed "{blocked_cmd}": '
                                f"user denied permission to run command:\n{blocked_cmd}"
                            ),
                        },
                    },
                },
            }),
            json.dumps({
                "event": "result",
                "result": {
                    "conversation_id": "7b01795b-91eb-4c7a-8839-e4e05345ac2e",
                    "status": "SUCCESS",
                    "response": "",
                    "denied_actions": [{"action": "command", "display_name": "Bash"}],
                },
            }),
        ])
        full_stderr = (
            'jetski: no output produced — a tool required the "command" permission that headless mode '
            "cannot prompt for, so it was auto-denied. Add an allow-rule under permissions.allow in "
            "settings.json (e.g. command(<target>)). Alternatively, re-run with "
            "--dangerously-skip-permissions to auto-approve all tools."
        )

        # 1) Full stream-json + stderr parsing preserves full error and structured permission_denied payload
        parsed = cli_adapters.parse_cli_output("agy_local", stream_stdout, full_stderr)
        self.assertEqual(parsed["reply"], "")
        self.assertIn("--dangerously-skip-permissions", parsed.get("error", ""))
        perm = parsed.get("permission_denied") or {}
        self.assertEqual(perm.get("permissions"), ["command"])
        self.assertEqual(perm.get("display_names"), ["Bash"])
        self.assertEqual(perm.get("settings_hint"), "command(launchctl kickstart)")
        self.assertEqual(len(perm.get("blocked_tools") or []), 1)
        self.assertEqual(perm["blocked_tools"][0]["command"], blocked_cmd)

        # 2) Even if stderr is empty, denied_actions + empty response still flags permission_denied & error
        parsed_no_stderr = cli_adapters.parse_cli_output("agy_local", stream_stdout, "")
        self.assertTrue(parsed_no_stderr.get("error"))
        self.assertEqual((parsed_no_stderr.get("permission_denied") or {}).get("permissions"), ["command"])

        # 3) Live progress event marks permission-blocked tool step as error (not still running)
        prog = cli_adapters._extract_progress_event("agy_local", stream_stdout.splitlines()[1])
        assert prog is not None
        self.assertIn("Bị chặn quyền chạy lệnh", prog["stage"])
        self.assertFalse(prog["step"])
        self.assertEqual(prog["tool_event"]["state"], "error")

        # 4) Server formats a clear Vietnamese permission-denied reply (never misleading "Không thể nhận phản hồi")
        failed_run = {
            "ok": False,
            "exit_code": 1,
            "timed_out": False,
            "cancelled": False,
            "model": "gemini-4-neon-high",
            "session_id": "7b01795b-91eb-4c7a-8839-e4e05345ac2e",
            "error": parsed["error"],
            "raw_stdout": stream_stdout,
            "raw_stderr": full_stderr,
            "permission_denied": perm,
        }
        formatted = dashboard_server._format_permission_denied_reply(
            "agy_local",
            failed_run,
            execution_mode="auto",
            used_model="gemini-4-neon-high",
            retry_prompt="deploy đi",
        )
        assert formatted is not None
        reply_md, meta = formatted
        self.assertIn("Không có quyền thực thi lệnh", reply_md)
        self.assertIn(blocked_cmd, reply_md)
        self.assertIn("Turbo", reply_md)
        self.assertIn("command(launchctl kickstart)", reply_md)
        self.assertNotIn("Không thể nhận phản hồi", reply_md)
        self.assertNotIn("Kiểm tra kết nối / đăng nhập CLI", reply_md)
        self.assertEqual(meta["error_kind"], "permission_denied")
        self.assertEqual(meta["denied_commands"], [blocked_cmd])
        self.assertEqual(meta["retry_prompt"], "deploy đi")

        # 5) End-to-end _make_chat_qa_responder preserves native_session_id and passes permission metadata
        responder = dashboard_server._make_chat_qa_responder()
        with mock.patch.object(cli_adapters, "execute_prompt", return_value=failed_run):
            resp = responder({
                "adapter_id": "agy_local",
                "project": {"slug": "feedcontrolbot", "canonical_path": str(SF_ROOT)},
                "content": "deploy đi",
                "context_mode": "native_resume",
                "native_session_id": "7b01795b-91eb-4c7a-8839-e4e05345ac2e",
                "model": "gemini-4-neon-high",
                "execution_mode": "auto",
            })
        self.assertIn("Không có quyền thực thi lệnh", resp["reply"])
        self.assertEqual(resp["native_session_id"], "7b01795b-91eb-4c7a-8839-e4e05345ac2e")
        self.assertEqual((resp.get("metadata") or {}).get("error_kind"), "permission_denied")

        # 6) Non-permission failures (auth 401/403, timeout, model error) MUST NOT be misclassified
        for non_perm_run in (
            {"ok": False, "error": "HTTP 403 Forbidden: invalid API key", "raw_stderr": "403 unauthorized"},
            {"ok": False, "timed_out": True, "error": "CLI timed out after 300s", "raw_stderr": "auto-denied"},
            {"ok": False, "error": "The 'cx/gpt-6.1-sol' model is not supported", "raw_stderr": "authentication required"},
        ):
            self.assertIsNone(cli_adapters.extract_permission_denial_info(non_perm_run))

    def test_11_codex_default_model_and_jsonl_error_parsing(self) -> None:
        # 1) Builtin codex_local spec defaults to gpt-6.3-astra
        spec = cli_adapters.get_adapter_spec("codex_local")
        assert spec is not None
        self.assertEqual(spec["default_model"], "gpt-6.3-astra")
        self.assertEqual(spec["suggested_models"][0], "gpt-6.3-astra")

        # 2) Codex JSONL `error` / `turn.failed` events populate parsed["error"] instead of being masked by MCP stderr warnings
        stdout_err = "\n".join([
            json.dumps({"type": "thread.started", "thread_id": "t_err_1"}),
            json.dumps({"type": "turn.started"}),
            json.dumps({"type": "error", "message": "The 'cx/gpt-6.1-sol' model is not supported when using Codex with a ChatGPT account."}),
            json.dumps({"type": "turn.failed", "error": {"message": "The 'cx/gpt-6.1-sol' model is not supported when using Codex with a ChatGPT account."}}),
        ])
        stderr_warn = '2026-12-12T10:29:54Z WARN codex_mcp_startup: MCP server unavailable server_name="supabase" reason="authentication required"\n'
        parsed = cli_adapters.parse_cli_output("codex_local", stdout_err, stderr_warn)
        self.assertEqual(
            parsed["error"],
            "The 'cx/gpt-6.1-sol' model is not supported when using Codex with a ChatGPT account.",
        )

    def test_12_worktree_sf_root_env_isolation(self) -> None:
        """Subprocesses launched inside a Kaizen worktree must never inherit launchd's live SF_ROOT."""
        from control_plane.kaizen_benchmark import _wd_black_env

        with tempfile.TemporaryDirectory(prefix="sf_wt_env_") as td:
            wt_factory = Path(td) / "wt_factory"
            (wt_factory / "dashboard").mkdir(parents=True)
            (wt_factory / "dashboard" / "server.py").write_text("# stub\n", encoding="utf-8")
            wt_other = Path(td) / "wt_other_project"
            wt_other.mkdir(parents=True)

            with mock.patch.dict("os.environ", {"SF_ROOT": "/Volumes/WD_BLACK/Documents/SoftwareFactory"}):
                b_fac = _wd_black_env(cwd=wt_factory)
                self.assertEqual(b_fac.get("SF_ROOT"), str(wt_factory.resolve()))
                b_oth = _wd_black_env(cwd=wt_other)
                self.assertNotIn("SF_ROOT", b_oth)

                c_fac = cli_adapters._build_env(adapter_id="agy_local", cwd=wt_factory)
                self.assertEqual(c_fac.get("SF_ROOT"), str(wt_factory.resolve()))
                c_oth = cli_adapters._build_env(adapter_id="agy_local", cwd=wt_other)
                self.assertNotIn("SF_ROOT", c_oth)


if __name__ == "__main__":
    unittest.main(verbosity=2)
