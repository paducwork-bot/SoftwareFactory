#!/usr/bin/env python3
"""Standalone regression tests for `agy_local` CLI execution boundary in `dashboard/cli_adapters.py`.

Verifies final argv before spawn (one-shot, persistent warm pool, standard chat,
planning, feature run, fresh session, and resume) without spawning real CLIs.
"""

from __future__ import annotations

import collections
import copy
import io
import json
import queue
import sys
import threading
import time
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

SF_ROOT = Path(__file__).resolve().parent.parent
if str(SF_ROOT / "dashboard") not in sys.path:
    sys.path.insert(0, str(SF_ROOT / "dashboard"))

import cli_adapters  # noqa: E402
import tool_connectors  # noqa: E402


class _FakeStdin:
    def __init__(self, on_write: Any) -> None:
        self._on_write = on_write

    def write(self, data: str) -> int:
        self._on_write(data)
        return len(data)

    def flush(self) -> None:
        pass

    def close(self) -> None:
        pass


class _FakeWarmWorker:
    def __init__(
        self,
        key: tuple[str, str, str, str],
        cmd: list[str],
        cwd: str,
        env: dict[str, str],
        **_kwargs: Any,
    ) -> None:
        self.key = key
        self.cmd = list(cmd)
        self.cwd = cwd
        self.env = dict(env)
        self.lock = threading.Lock()
        self._stderr_lock = threading.Lock()
        self.last_used = time.monotonic()
        self.session_id = ""
        self.permission_scope = None
        self.stderr_buf: collections.deque[tuple[int, str]] = collections.deque(maxlen=64)
        self.stderr_seq = 0
        self.stderr_last_activity = 0.0
        self.stdout_queue: queue.Queue[str | None] = queue.Queue()
        self.closed = False
        self.proc = mock.Mock(pid=91234)
        self.proc.poll.return_value = None
        self.proc.stdout = object()
        self.proc.stdin = _FakeStdin(self._on_frame)

    def _on_frame(self, _frame: str) -> None:
        self.stdout_queue.put(
            json.dumps({
                "event": "result",
                "result": {
                    "conversation_id": "real-warm-sid-1",
                    "status": "SUCCESS",
                    "response": "OK",
                },
            })
            + "\n"
        )

    def is_alive(self) -> bool:
        return not self.closed

    def close(self) -> None:
        self.closed = True


class _FakePopen:
    def __init__(self, stdout_text: str) -> None:
        self.pid = 99123
        self.stdout = io.StringIO(stdout_text)
        self.stderr = io.StringIO("")

    def poll(self) -> int:
        return 0


class TestAgyExecutionBoundaryRegression(unittest.TestCase):
    def setUp(self) -> None:
        self.pool = cli_adapters.PersistentAgySessionPool(max_workers=4, idle_ttl=60.0)

    def tearDown(self) -> None:
        self.pool.shutdown()

    def test_01_empty_placeholder_and_dangling_effort_stripped_while_valid_preserved(self) -> None:
        invalid_effort_cases = (
            '--effort ""',
            '--effort "   "',
            "--effort=",
            "--effort=   ",
            "--effort (default)",
            "--effort=(DEFAULT)",
            "--effort=-bad",
            "--effort",
            "--effort --verbose",
            "--verbose --effort -- --effort ''",
        )
        for extra in invalid_effort_cases:
            with self.subTest(extra_args=extra):
                cfg = {"extra_args": extra}
                snap = copy.deepcopy(cfg)
                for mode in ("", "review", "auto", "turbo"):
                    oneshot = cli_adapters.build_command(
                        "agy_local", "/mock/agy", "ping",
                        model="gemini-4-neon-high", adapter_cfg=cfg, execution_mode=mode,
                    )
                    persist = self.pool.build_persistent_cmd(
                        "/mock/agy", model="gemini-4-neon-high", adapter_cfg=cfg, execution_mode=mode,
                    )
                    for argv in (oneshot, persist):
                        pre = argv[: argv.index("--")] if "--" in argv else argv
                        self.assertNotIn("--effort", pre, argv)
                        self.assertFalse(any(t.startswith("--effort=") for t in pre), argv)
                        if "--verbose" in extra:
                            self.assertIn("--verbose", pre, argv)
                        if "-- --effort ''" in extra:
                            self.assertEqual(argv[argv.index("--"):], ["--", "--effort", ""])
                self.assertEqual(cfg, snap)

        # Valid effort flags (split and equals) are preserved across all modes
        for extra, expected_tokens in (
            ("--effort high", ["--effort", "high"]),
            ("--effort=medium", ["--effort=medium"]),
            ("--effort none", ["--effort", "none"]),
            ('--effort=" xhigh "', ["--effort=xhigh"]),
            ('--effort "" --effort low', ["--effort", "low"]),
        ):
            with self.subTest(valid_extra=extra):
                cfg = {"extra_args": extra}
                for argv in (
                    cli_adapters.build_command("agy_local", "/mock/agy", "ping", model="custom/m:1", adapter_cfg=cfg, execution_mode="auto"),
                    self.pool.build_persistent_cmd("/mock/agy", model="custom/m:1", adapter_cfg=cfg, execution_mode="auto"),
                ):
                    for tok in expected_tokens:
                        self.assertIn(tok, argv)

    def test_02_synthetic_and_flag_session_args_stripped_and_real_sessions_preserved(self) -> None:
        real_sid = "00000000-1111-2222-3333-444444444444"
        bad_session_extras = (
            "--conversation plan_agy_local_0001_aaaa",
            "--conversation=sess_0001_bbbb",
            "--resume plan_123",
            "--resume=sess_456",
            "-r plan_789",
            "-r=sess_000",
            '--conversation ""',
            "--conversation=",
            "--conversation=-bad",
            "--resume=--evil",
            "-r=-x",
            "--conversation --verbose",
            "--resume",
            "--conversation -- --conversation plan_literal",
        )
        # Non-chat / feature run (`execution_mode=""`) must ALSO sanitize extra_args session flags
        for extra in bad_session_extras:
            with self.subTest(extra_args=extra):
                cfg = {"extra_args": extra}
                for argv in (
                    cli_adapters.build_command("agy_local", "/mock/agy", "task", execution_mode="", adapter_cfg=cfg),
                    self.pool.build_persistent_cmd("/mock/agy", execution_mode="", adapter_cfg=cfg),
                ):
                    pre = argv[: argv.index("--")] if "--" in argv else argv
                    self.assertFalse(
                        any(t in ("--conversation", "--resume", "-r") or t.startswith(("--conversation=", "--resume=", "-r=")) for t in pre),
                        f"Leaked invalid session flag in {argv}",
                    )
                    if "--verbose" in extra:
                        self.assertIn("--verbose", pre)
                    if "plan_literal" in extra:
                        self.assertEqual(argv[argv.index("--"):], ["--", "--conversation", "plan_literal"])

        # Real external session in extra_args preserved when execution_mode="" and session_id=""
        cfg_real = {"extra_args": f"--conversation {real_sid} --effort high"}
        for argv in (
            cli_adapters.build_command("agy_local", "/mock/agy", "task", execution_mode="", adapter_cfg=cfg_real),
            self.pool.build_persistent_cmd("/mock/agy", execution_mode="", adapter_cfg=cfg_real),
        ):
            self.assertEqual(argv[argv.index("--conversation") + 1], real_sid)
            self.assertEqual(argv[argv.index("--effort") + 1], "high")

        # Explicit real session_id deduplicates extra_args session flags even when execution_mode=""
        caller_sid = "11111111-2222-3333-4444-555555555555"
        for argv in (
            cli_adapters.build_command(
                "agy_local", "/mock/agy", "resume",
                session_id=caller_sid, execution_mode="", adapter_cfg=cfg_real,
            ),
            self.pool.build_persistent_cmd(
                "/mock/agy", session_id=caller_sid, execution_mode="", adapter_cfg=cfg_real,
            ),
        ):
            self.assertEqual(argv.count("--conversation"), 1)
            self.assertEqual(argv[argv.index("--conversation") + 1], caller_sid)
            self.assertNotIn(real_sid, argv)

    def test_03_spawn_boundary_argv_modes_permissions_and_single_spawn(self) -> None:
        """Inspect final argv right before spawn across standard chat, planning, feature run, fresh & resume."""
        cfg = {
            "default_model": "(default)",
            "extra_args": '--model (DEFAULT) --model=(default) --effort "" --effort= --conversation plan_123 --resume=sess_9 --verbose',
        }
        cfg_payload = {"default_adapter": "agy_local", "adapters": {"agy_local": copy.deepcopy(cfg)}}
        stdout_ok = json.dumps({
            "event": "result",
            "result": {"conversation_id": "real-out-1", "status": "SUCCESS", "response": "OK"},
        }) + "\n"

        # 1) One-shot spawn boundary: feature run (execution_mode=""), planning (readonly=True), chat review/auto
        scenarios = (
            ("feature_fresh", "", False, "", "(default)", ""),
            ("feature_resume", "", False, "real-feat-1", "custom/team-model:v1", "custom/team-model:v1"),
            ("planning_ro_synth_sid", "review", True, "plan_agy_local_123", "gemini-4-neon-high", "gemini-4-neon-high"),
            ("chat_auto_resume", "auto", False, "real-chat-1", "custom/unverified-explicit", "custom/unverified-explicit"),
        )
        for label, mode, ro, sid, req_model, expected_model in scenarios:
            with self.subTest(scenario=label):
                spawned_cmds: list[list[str]] = []

                def _fake_popen(cmd: list[str], **_kw: Any) -> _FakePopen:
                    spawned_cmds.append(list(cmd))
                    return _FakePopen(stdout_ok)

                with (
                    mock.patch.dict("os.environ", {"SF_AGY_PERSISTENT_SESSIONS": "0"}),
                    mock.patch.object(cli_adapters, "_cli_sandbox_disabled", return_value=True),
                    mock.patch.object(cli_adapters, "_load_config", return_value=copy.deepcopy(cfg_payload)),
                    mock.patch.object(cli_adapters, "_resolve_binary", return_value="/mock/agy"),
                    mock.patch.object(cli_adapters, "_append_run"),
                    mock.patch.object(tool_connectors, "get_enabled_tool_env", return_value={}),
                    mock.patch.object(cli_adapters.subprocess, "Popen", side_effect=_fake_popen),
                ):
                    res = cli_adapters.execute_prompt({
                        "adapter_id": "agy_local",
                        "prompt": "hello",
                        "cwd": str(SF_ROOT),
                        "model": req_model,
                        "session_id": sid,
                        "execution_mode": mode,
                        "readonly": ro,
                    })

                self.assertTrue(res["ok"], res)
                self.assertEqual(len(spawned_cmds), 1, "Must spawn exactly once with zero hidden retries")
                argv = spawned_cmds[0]
                self.assertNotIn("(default)", argv)
                self.assertNotIn("(DEFAULT)", argv)
                self.assertNotIn("--effort", argv)
                self.assertNotIn("--effort=", argv)
                self.assertNotIn("plan_123", argv)
                self.assertNotIn("plan_agy_local_123", argv)
                self.assertNotIn("sess_9", argv)
                self.assertIn("--verbose", argv)
                if expected_model:
                    self.assertEqual(argv.count("--model"), 1)
                    self.assertEqual(argv[argv.index("--model") + 1], expected_model)
                else:
                    self.assertNotIn("--model", argv)
                if sid.startswith("real-"):
                    self.assertEqual(argv.count("--conversation"), 1)
                    self.assertEqual(argv[argv.index("--conversation") + 1], sid)
                else:
                    self.assertNotIn("--conversation", argv)
                # Permissions never escalated
                self.assertNotIn("--dangerously-skip-permissions", argv)
                if ro or mode == "review":
                    self.assertIn("--settings", argv)
                    perms = json.loads(argv[argv.index("--settings") + 1])["permissions"]["allow"]
                    self.assertFalse(any("command" in p for p in perms))

        # 2) Persistent pool spawn boundary
        warm_spawned: list[_FakeWarmWorker] = []

        def _warm_factory(key: tuple[str, str, str, str], cmd: list[str], cwd: str, env: dict[str, str], **kw: Any) -> _FakeWarmWorker:
            w = _FakeWarmWorker(key, cmd, cwd, env, **kw)
            warm_spawned.append(w)
            return w

        with (
            mock.patch.object(cli_adapters, "_WarmAgyWorker", side_effect=_warm_factory),
            mock.patch.object(self.pool, "_ensure_reaper_started"),
        ):
            warm_res = self.pool.execute_turn(
                conv_key="conv_1000000000000_00000001",
                binary_path="/mock/agy",
                prompt="review status",
                cwd=str(SF_ROOT),
                env={},
                model="(default)",
                session_id="sess_fake_123",
                execution_mode="review",
                readonly=True,
                adapter_cfg=cfg,
                timeout_seconds=10,
            )
        self.assertIsNotNone(warm_res)
        assert warm_res is not None
        self.assertTrue(warm_res["ok"])
        self.assertEqual(len(warm_spawned), 1)
        warm_cmd = warm_spawned[0].cmd
        self.assertNotIn("--model", warm_cmd)
        self.assertNotIn("--effort", warm_cmd)
        self.assertNotIn("--conversation", warm_cmd)
        self.assertNotIn("--dangerously-skip-permissions", warm_cmd)
        self.assertEqual(warm_cmd[warm_cmd.index("--mode") + 1], "plan")
        self.assertIn("--verbose", warm_cmd)

    def test_04_other_adapters_argv_unchanged(self) -> None:
        codex_cmd = cli_adapters.build_command(
            "codex_local", "/mock/codex", "check",
            model="gpt-6.3-astra", cwd=str(SF_ROOT), execution_mode="review",
            adapter_cfg={"extra_args": "-c model_reasoning_effort=high"},
        )
        self.assertEqual(
            codex_cmd,
            [
                "/mock/codex", "exec", "--json", "-m", "gpt-6.3-astra",
                "-C", str(SF_ROOT), "--sandbox", "read-only", "--skip-git-repo-check",
                "-c", "model_reasoning_effort=high", "--", "check",
            ],
        )
        claude_cmd = cli_adapters.build_command(
            "claude_local", "/mock/claude", "check",
            model="sonnet", session_id="claude-real-1", execution_mode="auto",
            adapter_cfg={"extra_args": "--verbose"},
        )
        self.assertEqual(
            claude_cmd,
            [
                "/mock/claude", "-p", "check", "--output-format", "json",
                "--model", "sonnet", "--resume", "claude-real-1",
                "--permission-mode", "acceptEdits", "--verbose",
            ],
        )
        gemini_cmd = cli_adapters.build_command(
            "gemini_local", "/mock/gemini", "check",
            model="gemini-2.5-pro", session_id="gem-real-1", execution_mode="review",
            adapter_cfg={"extra_args": "--debug"},
        )
        self.assertEqual(
            gemini_cmd,
            [
                "/mock/gemini", "-p", "check", "--output-format", "json",
                "-m", "gemini-2.5-pro", "--resume", "gem-real-1",
                "--approval-mode", "plan", "--debug",
            ],
        )

    def test_05_model_precedence_split_equals_separator_and_no_error_retry(self) -> None:
        """Verify model precedence, custom model preservation, `--` separator, config immutability,
        and zero hidden retries on deterministic permission/model errors."""
        # 1) Precedence: request_model > extra_args (--model / --model=) > default_model > ""
        cfg = {
            "default_model": "cfg-default/v1",
            "extra_args": '--model (default) --model=custom/from-extra -- --model (default) --effort ""',
        }
        snap = copy.deepcopy(cfg)
        cmd_req = cli_adapters.build_command(
            "agy_local", "/mock/agy", "hi",
            model="custom/explicit-req", adapter_cfg=cfg, execution_mode="auto",
        )
        self.assertEqual(cmd_req.count("--model"), 2)  # one before `--`, one verbatim after `--`
        pre = cmd_req[: cmd_req.index("--")]
        self.assertEqual(pre[pre.index("--model") + 1], "custom/explicit-req")
        self.assertEqual(cmd_req[cmd_req.index("--"):], ["--", "--model", "(default)", "--effort", ""])

        # Request `(default)` falls through to valid extra_args model (never emits `(default)`)
        cmd_extra = cli_adapters.build_command(
            "agy_local", "/mock/agy", "hi",
            model="(DEFAULT)", adapter_cfg=cfg, execution_mode="auto",
        )
        pre_extra = cmd_extra[: cmd_extra.index("--")]
        self.assertEqual(pre_extra[pre_extra.index("--model") + 1], "custom/from-extra")
        self.assertNotIn("(default)", pre_extra)
        self.assertNotIn("(DEFAULT)", pre_extra)

        # Sentinel in both request and extra_args falls through to valid cfg.default_model
        cfg_only_default = {"default_model": "custom/cfg-default", "extra_args": '--model "" --model=(default)'}
        cmd_def = cli_adapters.build_command(
            "agy_local", "/mock/agy", "hi",
            model="(default)", adapter_cfg=cfg_only_default, execution_mode="",
        )
        self.assertEqual(cmd_def[cmd_def.index("--model") + 1], "custom/cfg-default")
        self.assertEqual(cfg, snap)

        # Flag-like model rejected instead of silently falling back or passing to CLI
        with self.assertRaises(ValueError):
            cli_adapters.build_command(
                "agy_local", "/mock/agy", "hi",
                model="-bad-model", adapter_cfg=cfg_only_default,
            )
        with self.assertRaises(ValueError):
            cli_adapters.build_command(
                "agy_local", "/mock/agy", "hi",
                model="", adapter_cfg={"extra_args": "--model=-bad"},
            )

        # 2) Deterministic permission_denied error does NOT retry or escalate permissions
        class _FailPopen:
            def __init__(self) -> None:
                self.pid = 99124
                self.stdout = io.StringIO(
                    json.dumps({
                        "event": "result",
                        "result": {
                            "conversation_id": "real-perm-1",
                            "status": "SUCCESS",
                            "response": "",
                            "denied_actions": [{"action": "read_file", "display_name": "Read"}],
                        },
                    })
                    + "\n"
                )
                self.stderr = io.StringIO(
                    'jetski: no output produced — a tool required the "read_file" permission '
                    "that headless mode cannot prompt for, so it was auto-denied."
                )

            def poll(self) -> int:
                return 1

        spawned: list[list[str]] = []

        def _fail_popen(cmd: list[str], **_kw: Any) -> _FailPopen:
            spawned.append(list(cmd))
            return _FailPopen()

        cfg_payload = {"default_adapter": "agy_local", "adapters": {"agy_local": copy.deepcopy(cfg)}}
        with (
            mock.patch.dict("os.environ", {"SF_AGY_PERSISTENT_SESSIONS": "0"}),
            mock.patch.object(cli_adapters, "_cli_sandbox_disabled", return_value=True),
            mock.patch.object(cli_adapters, "_load_config", return_value=cfg_payload),
            mock.patch.object(cli_adapters, "_resolve_binary", return_value="/mock/agy"),
            mock.patch.object(cli_adapters, "_append_run"),
            mock.patch.object(tool_connectors, "get_enabled_tool_env", return_value={}),
            mock.patch.object(cli_adapters.subprocess, "Popen", side_effect=_fail_popen),
        ):
            res = cli_adapters.execute_prompt({
                "adapter_id": "agy_local",
                "prompt": "inspect",
                "cwd": str(SF_ROOT),
                "model": "(default)",
                "execution_mode": "review",
                "readonly": True,
            })

        self.assertFalse(res["ok"])
        self.assertEqual(len(spawned), 1, "Deterministic permission_denied must never auto-retry")
        self.assertNotIn("--dangerously-skip-permissions", spawned[0])
        self.assertEqual((res.get("permission_denied") or {}).get("permissions"), ["read_file"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
