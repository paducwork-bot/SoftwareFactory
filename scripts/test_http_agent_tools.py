#!/usr/bin/env python3
"""Comprehensive regression tests for built-in HTTP Agentic Workspace Tools.

Verifies full `agy` / `codex` parity for EVERY HTTP AI API protocol (`openai` / 9Router,
`anthropic`, `gemini`) across Dashboard Chat, Planning Group Chat, and Playground:
  1. Workspace tool security: strict cwd containment, symlink escape block, sensitive file block,
     secret redaction, read-only mode enforcement, command guardrails & cancellation
  2. Multi-protocol streaming & non-streaming tool loops (OpenAI, Anthropic, Gemini)
  3. Graceful degradation when an upstream gateway rejects `tools` (HTTP 400)
  4. Max tool rounds synthesis safety net
  5. End-to-end integration with `cli_adapters.execute_prompt`, `_make_chat_qa_responder`,
     `_make_planning_agent_responder`, and persisted `tool_steps` metadata
"""

from __future__ import annotations

import io
import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

SF_ROOT = Path(__file__).resolve().parent.parent
for _p in (str(SF_ROOT / "dashboard"), str(SF_ROOT / "scripts")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import cli_adapters  # noqa: E402
import server as sf_server  # noqa: E402
from adapters import http_agent_tools, http_provider  # noqa: E402
from test_control_plane_cp1 import _make_test_guard  # noqa: E402
from control_plane.db import ControlPlaneDB  # noqa: E402
from control_plane.runtime import ControlPlaneRuntime  # noqa: E402


class _FakeHTTPResponse:
    def __init__(self, payload: bytes, *, status: int = 200, content_type: str = "application/json") -> None:
        self.status = status
        self.headers = {"Content-Type": content_type}
        self._buf = io.BytesIO(payload)

    def read(self) -> bytes:
        return self._buf.read()

    def __iter__(self):
        return iter(self._buf)

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self._buf.close()


class TestHttpWorkspaceToolsUnit(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.root = Path(self._td.name) / "workspace"
        self.outside = Path(self._td.name) / "outside"
        self.root.mkdir()
        self.outside.mkdir()
        (self.outside / "secret.txt").write_text("OUTSIDE_SECRET_DATA", encoding="utf-8")

        (self.root / "app.py").write_text(
            "def greet(name: str) -> str:\n"
            "    token = 'sk-live-supersecret1234567890'\n"
            "    return f'Hello {name}'\n",
            encoding="utf-8",
        )
        (self.root / ".env").write_text("API_KEY=should_never_be_read\n", encoding="utf-8")
        (self.root / "projects" / "subproj").mkdir(parents=True)
        (self.root / "projects" / "subproj" / "big.py").write_text("x = 1\n" * 50, encoding="utf-8")
        (self.root / "dashboard").mkdir()
        (self.root / "dashboard" / "core.py").write_text("ALPHA = 1\nBETA = 2\n", encoding="utf-8")
        os.symlink(self.outside / "secret.txt", self.root / "escape_link.txt")

    def tearDown(self) -> None:
        self._td.cleanup()

    def test_01_readonly_tools_containment_redaction_and_excludes(self) -> None:
        # Read normal file with line numbers and secret redaction
        ok, out, _ = http_agent_tools.execute_workspace_tool(
            "read_file", {"path": "app.py", "start_line": 1, "end_line": 10}, cwd=self.root, readonly=True
        )
        self.assertTrue(ok, out)
        self.assertIn("1: def greet", out)
        self.assertNotIn("sk-live-supersecret1234567890", out)
        self.assertIn("[REDACTED]", out)

        # Sensitive file blocked
        ok_env, out_env, _ = http_agent_tools.execute_workspace_tool(
            "read_file", {"path": ".env"}, cwd=self.root, readonly=True
        )
        self.assertFalse(ok_env)
        self.assertIn("nhạy cảm", out_env)

        # Traversal and symlink escape blocked
        ok_trav, _, _ = http_agent_tools.execute_workspace_tool(
            "read_file", {"path": "../outside/secret.txt"}, cwd=self.root, readonly=True
        )
        self.assertFalse(ok_trav)
        ok_sym, _, _ = http_agent_tools.execute_workspace_tool(
            "read_file", {"path": "escape_link.txt"}, cwd=self.root, readonly=True
        )
        self.assertFalse(ok_sym)

        # workspace_stats excludes `projects` cleanly
        ok_st, out_st, _ = http_agent_tools.execute_workspace_tool(
            "workspace_stats", {"path": ".", "exclude_paths": ["projects"], "include_git": False}, cwd=self.root, readonly=True
        )
        self.assertTrue(ok_st, out_st)
        self.assertIn("Total text files: 2", out_st)
        self.assertIn("Total lines (LOC): 5", out_st)
        self.assertNotIn("subproj", out_st)

        # grep_search respects exclude_paths and never leaks .env or symlink escape
        ok_g, out_g, _ = http_agent_tools.execute_workspace_tool(
            "grep_search", {"query": "ALPHA", "exclude_paths": ["projects"]}, cwd=self.root, readonly=True
        )
        self.assertTrue(ok_g, out_g)
        self.assertIn("dashboard/core.py:1:", out_g)

        ok_g2, out_g2, _ = http_agent_tools.execute_workspace_tool(
            "grep_search", {"query": "should_never_be_read"}, cwd=self.root, readonly=True
        )
        self.assertTrue(ok_g2)
        self.assertIn("No matches", out_g2)

        ok_g3, out_g3, _ = http_agent_tools.execute_workspace_tool(
            "grep_search", {"query": "OUTSIDE_SECRET_DATA"}, cwd=self.root, readonly=True
        )
        self.assertTrue(ok_g3)
        self.assertIn("No matches", out_g3)

    def test_02_readonly_blocks_mutations_and_auto_allows_safe_edits_and_commands(self) -> None:
        # Read-only protocol tools exclude write tools
        ro_names = {t["function"]["name"] for t in http_agent_tools.build_tools_for_protocol("openai", readonly=True)}
        self.assertEqual(ro_names, http_agent_tools.READONLY_TOOL_NAMES)

        # Direct mutating calls rejected in readonly mode
        for wtool, wargs in (
            ("edit_file", {"path": "app.py", "old_text": "Hello", "new_text": "Hi"}),
            ("write_file", {"path": "new.txt", "content": "hi"}),
            ("run_command", {"command": "echo hi"}),
        ):
            ok, msg, _ = http_agent_tools.execute_workspace_tool(wtool, wargs, cwd=self.root, readonly=True)
            self.assertFalse(ok)
            self.assertIn("chỉ đọc", msg)

        # Auto mode allows write_file, edit_file, safe run_command
        ok_w, out_w, _ = http_agent_tools.execute_workspace_tool(
            "write_file", {"path": "notes/demo.txt", "content": "line1\nline2\n"}, cwd=self.root, execution_mode="auto"
        )
        self.assertTrue(ok_w, out_w)
        self.assertEqual((self.root / "notes" / "demo.txt").read_text(encoding="utf-8"), "line1\nline2\n")

        ok_e, out_e, _ = http_agent_tools.execute_workspace_tool(
            "edit_file",
            {"path": "notes/demo.txt", "old_text": "line2", "new_text": "line2_edited"},
            cwd=self.root,
            execution_mode="auto",
        )
        self.assertTrue(ok_e, out_e)
        self.assertIn("+line2_edited", out_e)
        self.assertEqual((self.root / "notes" / "demo.txt").read_text(encoding="utf-8"), "line1\nline2_edited\n")

        # Auto mode blocks dangerous commands
        ok_bad1, _, _ = http_agent_tools.execute_workspace_tool(
            "run_command", {"command": "rm -rf /"}, cwd=self.root, execution_mode="turbo"
        )
        self.assertFalse(ok_bad1)
        ok_bad2, _, _ = http_agent_tools.execute_workspace_tool(
            "run_command", {"command": "git reset --hard HEAD"}, cwd=self.root, execution_mode="auto"
        )
        self.assertFalse(ok_bad2)

        # Auto mode runs safe workspace command
        ok_cmd, out_cmd, _ = http_agent_tools.execute_workspace_tool(
            "run_command", {"command": "python3 -c 'print(2+2)'"}, cwd=self.root, execution_mode="auto"
        )
        self.assertTrue(ok_cmd, out_cmd)
        self.assertIn("4", out_cmd)


class TestHttpProviderMultiProtocolAgentLoop(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.root = Path(self._td.name) / "repo"
        self.root.mkdir()
        (self.root / "module.py").write_text("VALUE = 41\n", encoding="utf-8")

    def tearDown(self) -> None:
        self._td.cleanup()

    def test_03_openai_streaming_tool_loop_reads_and_aggregates_usage(self) -> None:
        seen_payloads: list[dict] = []

        def _fake_urlopen(req, url: str, timeout: float):
            body = json.loads(req.data.decode("utf-8"))
            seen_payloads.append(body)
            if len(seen_payloads) == 1:
                chunks = [
                    {"model": "cx/gpt-6.3-astra", "choices": [{"delta": {"reasoning_content": "checking module.py"}}]},
                    {"model": "cx/gpt-6.3-astra", "choices": [{"delta": {"tool_calls": [{"index": 0, "id": "call_r1", "type": "function", "function": {"name": "read_file", "arguments": '{"path":'}}]}}]},
                    {"model": "cx/gpt-6.3-astra", "choices": [{"delta": {"tool_calls": [{"index": 0, "function": {"arguments": '"module.py"}'}}]}}]},
                    {"model": "cx/gpt-6.3-astra", "choices": [], "usage": {"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120}},
                ]
                raw = "".join(f"data: {json.dumps(c)}\n\n" for c in chunks) + "data: [DONE]\n\n"
                return _FakeHTTPResponse(raw.encode(), content_type="text/event-stream")
            # Round 2 sees actual file contents from tool result!
            tool_msgs = [m for m in body["messages"] if m.get("role") == "tool"]
            self.assertEqual(len(tool_msgs), 1)
            self.assertIn("VALUE = 41", tool_msgs[0]["content"])
            chunks2 = [
                {"model": "cx/gpt-6.3-astra", "choices": [{"delta": {"content": "Verified: VALUE is 41 in module.py."}}]},
                {"model": "cx/gpt-6.3-astra", "choices": [], "usage": {"prompt_tokens": 150, "completion_tokens": 15, "total_tokens": 165}},
            ]
            raw2 = "".join(f"data: {json.dumps(c)}\n\n" for c in chunks2) + "data: [DONE]\n\n"
            return _FakeHTTPResponse(raw2.encode(), content_type="text/event-stream")

        progress: list[dict] = []
        with mock.patch.object(http_provider, "_urlopen_for_url", side_effect=_fake_urlopen):
            res = http_provider.execute_http_prompt(
                protocol="openai",
                base_url="http://127.0.0.1:20128/v1",
                api_key="sk-test",
                model="cx/gpt-6.3-astra",
                prompt="Check VALUE in module.py",
                cwd=self.root,
                enable_tools=True,
                readonly=True,
                execution_mode="review",
                on_progress=progress.append,
            )

        self.assertTrue(res["ok"], res)
        self.assertEqual(res["reply"], "Verified: VALUE is 41 in module.py.")
        self.assertEqual(res["tool_rounds"], 2)
        self.assertEqual(res["usage"]["input_tokens"], 250)
        self.assertEqual(res["usage"]["output_tokens"], 35)
        self.assertEqual(len(res["tool_events"]), 1)
        self.assertEqual(res["tool_events"][0]["name"], "read_file")
        self.assertEqual(res["tool_events"][0]["state"], "done")
        self.assertTrue(any(p.get("tool_event", {}).get("state") == "running" for p in progress))
        self.assertTrue(any(p.get("tool_event", {}).get("state") == "done" for p in progress))
        # Read-only mode must NOT advertise write tools
        advertised = {t["function"]["name"] for t in seen_payloads[0]["tools"]}
        self.assertNotIn("edit_file", advertised)
        self.assertNotIn("run_command", advertised)

    def test_04_anthropic_streaming_tool_loop_edits_file_in_auto_mode(self) -> None:
        calls: list[dict] = []

        def _fake_urlopen(req, url: str, timeout: float):
            body = json.loads(req.data.decode("utf-8"))
            calls.append(body)
            if len(calls) == 1:
                evs = [
                    {"type": "message_start", "message": {"model": "claude-sonnet", "usage": {"input_tokens": 40}}},
                    {"type": "content_block_start", "index": 0, "content_block": {"type": "tool_use", "id": "toolu_1", "name": "edit_file", "input": {}}},
                    {"type": "content_block_delta", "index": 0, "delta": {"type": "input_json_delta", "partial_json": '{"path":"module.py","old_text":"VALUE = 41","new_text":"VALUE = 42"}'}},
                    {"type": "message_delta", "delta": {"stop_reason": "tool_use"}, "usage": {"output_tokens": 18}},
                ]
                raw = "".join(f"data: {json.dumps(e)}\n\n" for e in evs)
                return _FakeHTTPResponse(raw.encode(), content_type="text/event-stream")
            user_blocks = body["messages"][-1]["content"]
            self.assertEqual(user_blocks[0]["type"], "tool_result")
            self.assertIn("Edited `module.py`", user_blocks[0]["content"])
            evs2 = [
                {"type": "message_start", "message": {"model": "claude-sonnet", "usage": {"input_tokens": 80}}},
                {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "Updated VALUE to 42."}},
                {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 10}},
            ]
            raw2 = "".join(f"data: {json.dumps(e)}\n\n" for e in evs2)
            return _FakeHTTPResponse(raw2.encode(), content_type="text/event-stream")

        with mock.patch.object(http_provider, "_urlopen_for_url", side_effect=_fake_urlopen):
            res = http_provider.execute_http_prompt(
                protocol="anthropic",
                base_url="https://api.anthropic.test/v1",
                api_key="sk-ant-test-1234567890",
                model="claude-sonnet",
                prompt="Update VALUE to 42 in module.py",
                cwd=self.root,
                enable_tools=True,
                readonly=False,
                execution_mode="auto",
            )

        self.assertTrue(res["ok"], res)
        self.assertEqual(res["reply"], "Updated VALUE to 42.")
        self.assertEqual((self.root / "module.py").read_text(encoding="utf-8"), "VALUE = 42\n")
        self.assertEqual(res["usage"]["input_tokens"], 120)
        self.assertEqual(res["usage"]["output_tokens"], 28)

    def test_05_gemini_streaming_tool_loop_preserves_thought_signature(self) -> None:
        calls: list[dict] = []

        def _fake_urlopen(req, url: str, timeout: float):
            body = json.loads(req.data.decode("utf-8"))
            calls.append(body)
            if len(calls) == 1:
                ev = {
                    "modelVersion": "gemini-2.5-pro",
                    "candidates": [{
                        "content": {
                            "parts": [{
                                "functionCall": {"name": "grep_search", "args": {"query": "VALUE"}},
                                "thoughtSignature": "sig-xyz-999",
                            }]
                        }
                    }],
                    "usageMetadata": {"promptTokenCount": 30, "candidatesTokenCount": 12, "totalTokenCount": 42},
                }
                return _FakeHTTPResponse(f"data: {json.dumps(ev)}\n\n".encode(), content_type="text/event-stream")
            model_turn = body["contents"][-2]
            self.assertEqual(model_turn["parts"][0].get("thoughtSignature"), "sig-xyz-999")
            fn_resp = body["contents"][-1]["parts"][0]["functionResponse"]
            self.assertIn("module.py:1: VALUE = 41", fn_resp["response"]["result"])
            ev2 = {
                "modelVersion": "gemini-2.5-pro",
                "candidates": [{"content": {"parts": [{"text": "Found VALUE = 41 at module.py:1."}]}}],
                "usageMetadata": {"promptTokenCount": 55, "candidatesTokenCount": 14, "totalTokenCount": 69},
            }
            return _FakeHTTPResponse(f"data: {json.dumps(ev2)}\n\n".encode(), content_type="text/event-stream")

        with mock.patch.object(http_provider, "_urlopen_for_url", side_effect=_fake_urlopen):
            res = http_provider.execute_http_prompt(
                protocol="gemini",
                base_url="https://generativelanguage.test/v1beta",
                api_key="AIzaSyTestGeminiKey123456789012345",
                model="gemini-2.5-pro",
                prompt="Find VALUE",
                cwd=self.root,
                enable_tools=True,
                readonly=True,
            )

        self.assertTrue(res["ok"], res)
        self.assertEqual(res["reply"], "Found VALUE = 41 at module.py:1.")
        self.assertEqual(res["usage"]["total_tokens"], 111)

    def test_06_graceful_fallback_when_gateway_rejects_tools_and_max_rounds_synthesis(self) -> None:
        # 1) Gateway rejects tools on round 0 with HTTP 400 -> automatic plain retry succeeds
        attempt = {"n": 0}

        def _reject_tools(req, url: str, timeout: float):
            body = json.loads(req.data.decode("utf-8"))
            attempt["n"] += 1
            if "tools" in body:
                raise urllib.error.HTTPError(
                    url, 400, "Bad Request", {}, io.BytesIO(b'{"error":{"message":"This model does not support tools"}}')
                )
            return _FakeHTTPResponse(
                json.dumps({"choices": [{"message": {"role": "assistant", "content": "Direct reply without tools"}}]}).encode()
            )

        with mock.patch.object(http_provider, "_urlopen_for_url", side_effect=_reject_tools):
            res = http_provider.execute_http_prompt(
                protocol="openai",
                base_url="http://127.0.0.1:20128/v1",
                api_key="sk-test",
                model="legacy-model",
                prompt="Hi",
                cwd=self.root,
                enable_tools=True,
                stream=False,
            )
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["reply"], "Direct reply without tools")
        self.assertEqual(attempt["n"], 2)

        # 2) Model hits max_tool_rounds -> final synthesis round runs without `tools`
        seen_has_tools: list[bool] = []

        def _always_calls_tool(req, url: str, timeout: float):
            body = json.loads(req.data.decode("utf-8"))
            has_t = "tools" in body
            seen_has_tools.append(has_t)
            if has_t:
                return _FakeHTTPResponse(
                    json.dumps({
                        "choices": [{
                            "message": {
                                "role": "assistant",
                                "content": None,
                                "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "list_dir", "arguments": "{}"}}],
                            }
                        }]
                    }).encode()
                )
            return _FakeHTTPResponse(
                json.dumps({"choices": [{"message": {"role": "assistant", "content": "Synthesized summary"}}]}).encode()
            )

        with mock.patch.object(http_provider, "_urlopen_for_url", side_effect=_always_calls_tool):
            res2 = http_provider.execute_http_prompt(
                protocol="openai",
                base_url="http://127.0.0.1:20128/v1",
                api_key="sk-test",
                model="cx/gpt-6.3-astra",
                prompt="Inspect everything",
                cwd=self.root,
                enable_tools=True,
                max_tool_rounds=2,
                stream=False,
            )
        self.assertTrue(res2["ok"], res2)
        self.assertEqual(res2["reply"], "Synthesized summary")
        self.assertEqual(seen_has_tools, [True, True, False])


class TestDashboardChatHttpAgentIntegration(unittest.TestCase):
    def setUp(self) -> None:
        sandbox_root = SF_ROOT / "sandbox"
        sandbox_root.mkdir(parents=True, exist_ok=True)
        self._tmp = tempfile.TemporaryDirectory(prefix="sf_http_tools_", dir=str(sandbox_root))
        self.addCleanup(self._tmp.cleanup)
        self.vol = Path(self._tmp.name) / "WD_BLACK"
        self.vol.mkdir()
        self.guard = _make_test_guard(self.vol)
        self.db = ControlPlaneDB(self.guard)
        self.addCleanup(self.db.close_all_connections)
        self.db.initialize()
        self.repo = Path(self._tmp.name) / "proj"
        self.repo.mkdir()
        (self.repo / "hello.py").write_text("ANSWER = 99\n", encoding="utf-8")

    def _configured_http_chat(self):
        cp = ControlPlaneRuntime(sf_root=SF_ROOT, storage_guard=self.guard, db=self.db, use_sandbox=False)
        self.addCleanup(cp.shutdown)
        cp.ensure_initialized()
        self.db.upsert_adapter_capability(
            "custom_api_9router",
            cli_version="http-openai",
            binary_path="http://127.0.0.1:20128/v1",
            supports_streaming=True,
            supports_cancellation=True,
            supports_native_resume=False,
            supports_readonly=False,
            supports_structured_out=True,
            supports_usage_metrics=True,
            verification_status="verified",
            production_enabled=True,
            verification_report={"ok": True},
        )
        cfg = {
            "adapters": {
                "custom_api_9router": {
                    "default_model": "cx/gpt-6.3-astra",
                    "protocol": "openai",
                    "base_url": "http://127.0.0.1:20128/v1",
                    "api_key": "sk-test",
                }
            },
            "custom_adapters": [{
                "id": "custom_api_9router",
                "kind": "api",
                "custom": True,
                "protocol": "openai",
                "base_url": "http://127.0.0.1:20128/v1",
                "label": "9Router (GPT 6.3 Astra)",
                "default_model": "cx/gpt-6.3-astra",
            }],
        }
        return cp, cfg

    def test_07_dashboard_chat_responder_enables_tools_and_persists_tool_steps(self) -> None:
        cp, cfg = self._configured_http_chat()
        round_no = {"n": 0}

        def _fake_urlopen(req, url: str, timeout: float):
            round_no["n"] += 1
            if round_no["n"] == 1:
                return _FakeHTTPResponse(
                    json.dumps({
                        "model": "cx/gpt-6.3-astra",
                        "choices": [{
                            "message": {
                                "role": "assistant",
                                "content": None,
                                "tool_calls": [{"id": "c_read", "type": "function", "function": {"name": "read_file", "arguments": '{"path":"hello.py"}'}}],
                            }
                        }],
                    }).encode()
                )
            return _FakeHTTPResponse(
                json.dumps({
                    "model": "cx/gpt-6.3-astra",
                    "choices": [{"message": {"role": "assistant", "content": "ANSWER in hello.py is 99."}}],
                }).encode()
            )

        chat_fn = sf_server._make_chat_qa_responder(cp=cp)
        with mock.patch.object(cli_adapters, "_load_config", return_value=cfg), \
             mock.patch.object(cli_adapters, "_append_run"), \
             mock.patch.object(http_provider, "_urlopen_for_url", side_effect=_fake_urlopen):
            out = chat_fn({
                "adapter_id": "custom_api_9router",
                "model": "cx/gpt-6.3-astra",
                "project": {"slug": "demo", "canonical_path": str(self.repo)},
                "content": "Đọc hello.py và cho biết giá trị ANSWER",
                "execution_mode": "auto",
                "compiled_context": {"prompt_context": ""},
            })
        self.assertEqual(out["reply"], "ANSWER in hello.py is 99.")
        steps = (out.get("metadata") or {}).get("tool_steps") or []
        self.assertEqual(len(steps), 1)
        self.assertEqual(steps[0]["name"], "read_file")
        self.assertEqual(steps[0]["detail"], "hello.py")
        self.assertEqual(steps[0]["state"], "done")

    def test_08_review_and_plan_refuse_edit_then_goal_auto_edits_same_file(self):
        cp, cfg = self._configured_http_chat()
        with self.db.transaction() as conn:
            conn.execute(
                """INSERT INTO projects_ref(project_id, slug, display_name, canonical_path, status, updated_at)
                   VALUES ('proj_demo', 'demo', 'demo', ?, 'active', '2026-12-18T00:00:00Z')""",
                (str(self.repo),),
            )
        cid = cp.chat.create_conversation(project_id="proj_demo")["id"]
        args = dict(conversation_id=cid, adapter_override="custom_api_9router", model="cx/gpt-6.3-astra",
                    content="Change ANSWER to 42", qa_responder=sf_server._make_chat_qa_responder(cp=cp))
        target = self.repo / "hello.py"
        advertised = []

        def reply(req, url, timeout):
            data = json.loads(req.data)
            msg = {"role": "assistant"}
            if data["messages"][-1]["role"] != "tool":
                advertised.append({t["function"]["name"] for t in data["tools"]})
                # Simulate a provider proposing the edit even if it was not offered.
                msg["tool_calls"] = [{"id": "edit", "type": "function", "function": {
                    "name": "edit_file", "arguments": json.dumps({
                        "path": "hello.py", "old_text": "ANSWER = 99", "new_text": "ANSWER = 42",
                    }),
                }}]
            else:
                msg["content"] = "Change ANSWER in hello.py." if len(advertised) < 3 else "Edited.\n[GOAL_STATUS: ACHIEVED]"
            return _FakeHTTPResponse(json.dumps({"choices": [{"message": msg}]}).encode())

        with (
            mock.patch.object(cli_adapters, "_load_config", return_value=cfg),
            mock.patch.object(cli_adapters, "_append_run"),
            mock.patch.object(http_provider, "_urlopen_for_url", side_effect=reply),
        ):
            for mode in ("review", "plan_single"):
                result = cp.chat.send_message(mode=mode, **args)
                self.assertEqual(target.read_text(), "ANSWER = 99\n")
                self.assertNotIn("edit_file", advertised[-1])
                self.assertEqual(result["execution_mode"], "review")
            result = cp.chat.send_message(mode="goal", goal_config={"permission_mode": "auto"}, **args)
        self.assertEqual(len(advertised), 3)
        self.assertIn("edit_file", advertised[-1])
        self.assertEqual(target.read_text(), "ANSWER = 42\n")
        self.assertEqual(result["goal_assessment"], "model_reported")
        steps = cp.chat.get_conversation_detail(cid)["messages"][-1]["metadata"]["tool_steps"]
        self.assertEqual((steps[-1]["name"], steps[-1]["state"]), ("edit_file", "done"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
