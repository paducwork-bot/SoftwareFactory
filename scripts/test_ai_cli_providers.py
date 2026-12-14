#!/usr/bin/env python3
"""Automated tests for Direct AI API Providers, Custom AI Connections & API Key Management."""

from __future__ import annotations

import io
import json
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.parse
from pathlib import Path
from unittest import mock

SF_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(SF_ROOT / "dashboard"))

import cli_adapters  # noqa: E402
from adapters import http_provider  # noqa: E402
from control_plane.capabilities import CapabilityVerificationHarness, select_adapter  # noqa: E402
from control_plane.db import ControlPlaneDB  # noqa: E402
from control_plane.storage_guard import StorageGuard, StorageGuardConfig  # noqa: E402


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


class _MockTransport:
    """In-process HTTP transport verifying exact URLs, auth headers, JSON payloads, SSE streams & HTTP errors."""

    def __init__(self) -> None:
        self.last_headers: dict[str, str] = {}
        self.last_path: str = ""
        self.last_url: str = ""
        self.last_body: dict = {}

    def __call__(self, req, url: str, timeout: float):
        parsed = urllib.parse.urlparse(url)
        headers = {k.lower(): v for k, v in req.header_items()}
        self.last_headers = headers
        self.last_url = url
        self.last_path = parsed.path + (f"?{parsed.query}" if parsed.query else "")
        method = req.get_method().upper()
        data = json.loads(req.data.decode("utf-8")) if getattr(req, "data", None) else {}
        self.last_body = data

        if method == "GET":
            if parsed.path == "/openai/v1/models":
                if headers.get("authorization") != "Bearer sk-test-openai-secret-999999":
                    err_body = json.dumps({"error": {"message": "Invalid API key sk-test-openai-secret-999999"}}).encode()
                    raise urllib.error.HTTPError(url, 401, "Unauthorized", {}, io.BytesIO(err_body))
                return _FakeHTTPResponse(json.dumps({"data": [{"id": "gpt-test-1"}, {"id": "gpt-test-2"}]}).encode())
            if parsed.path == "/anthropic/v1/models":
                if headers.get("x-api-key") != "sk-ant-test-secret-888888":
                    raise urllib.error.HTTPError(url, 401, "Unauthorized", {}, io.BytesIO(b'{"error":{"message":"bad key"}}'))
                return _FakeHTTPResponse(
                    json.dumps({"data": [{"id": "claude-test-sonnet", "display_name": "Claude Test Sonnet"}]}).encode()
                )
            if parsed.path == "/gemini/v1beta/models":
                if headers.get("x-goog-api-key") != "AIzaSyTestGeminiKey123456789012345":
                    raise urllib.error.HTTPError(url, 403, "Forbidden", {}, io.BytesIO(b'{"error":{"message":"forbidden"}}'))
                payload = {
                    "models": [
                        {
                            "name": "models/gemini-2.5-flash",
                            "displayName": "Gemini 2.5 Flash",
                            "supportedGenerationMethods": ["generateContent"],
                        }
                    ]
                }
                return _FakeHTTPResponse(json.dumps(payload).encode())

        if method == "POST":
            if parsed.path == "/openai/v1/chat/completions":
                if data.get("stream"):
                    chunks = [
                        {"model": data.get("model"), "choices": [{"delta": {"reasoning_content": "thinking..."}}]},
                        {"model": data.get("model"), "choices": [{"delta": {"content": "Hello "}}]},
                        {"model": data.get("model"), "choices": [{"delta": {"content": "OpenAI!"}}]},
                        {"model": data.get("model"), "choices": [], "usage": {"prompt_tokens": 11, "completion_tokens": 7}},
                    ]
                    raw = "".join(f"data: {json.dumps(ch)}\n\n" for ch in chunks) + "data: [DONE]\n\n"
                    return _FakeHTTPResponse(raw.encode(), content_type="text/event-stream")
                reply = '{"ok":true,"token":"HARNESS_PING_42"}' if "HARNESS_PING_42" in json.dumps(data) else "PONG"
                out = {
                    "model": data.get("model"),
                    "choices": [{"message": {"role": "assistant", "content": reply}}],
                    "usage": {"prompt_tokens": 9, "completion_tokens": 4},
                }
                return _FakeHTTPResponse(json.dumps(out).encode())

            if parsed.path == "/anthropic/v1/messages":
                if data.get("stream"):
                    events = [
                        {"type": "message_start", "message": {"model": data.get("model"), "usage": {"input_tokens": 15}}},
                        {"type": "content_block_delta", "delta": {"type": "thinking_delta", "thinking": "pondering"}},
                        {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "Hello Claude!"}},
                        {"type": "message_delta", "usage": {"output_tokens": 6}},
                    ]
                    raw = "".join(f"data: {json.dumps(ev)}\n\n" for ev in events)
                    return _FakeHTTPResponse(raw.encode(), content_type="text/event-stream")
                out = {
                    "model": data.get("model"),
                    "content": [{"type": "text", "text": "PONG"}],
                    "usage": {"input_tokens": 8, "output_tokens": 2},
                }
                return _FakeHTTPResponse(json.dumps(out).encode())

            if parsed.path.startswith("/gemini/v1beta/models/"):
                if "streamGenerateContent" in parsed.path:
                    ev = {
                        "modelVersion": "gemini-2.5-flash",
                        "candidates": [{"content": {"parts": [{"text": "Hello Gemini!"}]}}],
                        "usageMetadata": {"promptTokenCount": 12, "candidatesTokenCount": 5},
                    }
                    return _FakeHTTPResponse(f"data: {json.dumps(ev)}\n\n".encode(), content_type="text/event-stream")
                out = {
                    "modelVersion": "gemini-2.5-flash",
                    "candidates": [{"content": {"parts": [{"text": "PONG"}]}}],
                    "usageMetadata": {"promptTokenCount": 5, "candidatesTokenCount": 2},
                }
                return _FakeHTTPResponse(json.dumps(out).encode())

        raise urllib.error.HTTPError(url, 404, "Not Found", {}, io.BytesIO(b"not found"))


class TestAiCliProvidersAndKeys(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._td.name)
        self.cfg_path = self.tmp_dir / "ai-cli-config.json"
        self.runs_path = self.tmp_dir / "ai-cli-runs.json"
        self.transport = _MockTransport()
        self.base = "https://mock-ai.local"
        self._patches = [
            mock.patch.object(cli_adapters, "CONFIG_PATH", self.cfg_path),
            mock.patch.object(cli_adapters, "RUNS_PATH", self.runs_path),
            mock.patch.object(cli_adapters, "DATA_DIR", self.tmp_dir),
            mock.patch.object(http_provider, "_urlopen_for_url", side_effect=self.transport),
        ]
        for p in self._patches:
            p.start()
        cli_adapters._MODEL_CACHE.clear()

    def tearDown(self) -> None:
        for p in reversed(self._patches):
            p.stop()
        cli_adapters._MODEL_CACHE.clear()
        self._td.cleanup()

    def test_01_builtin_api_providers_and_presets_listed(self) -> None:
        res = cli_adapters.list_adapters()
        self.assertTrue(res["ok"])
        ids = {a["id"] for a in res["adapters"]}
        for expected in ("openai_api", "anthropic_api", "gemini_api", "openrouter_api", "deepseek_api", "groq_api", "xai_api"):
            self.assertIn(expected, ids)
        self.assertGreaterEqual(len(res.get("api_presets") or []), 8)
        claude_cli = next(a for a in res["adapters"] if a["id"] == "claude_local")
        self.assertEqual(claude_cli["base_url_env_key"], "ANTHROPIC_BASE_URL")
        self.assertIn("ANTHROPIC_API_KEY", claude_cli["env_keys"])

    def test_02_openai_streaming_models_masking_and_clear(self) -> None:
        secret_key = "sk-test-openai-secret-999999"
        save_res = cli_adapters.save_adapter_config({
            "adapter_id": "openai_api",
            "base_url": f"{self.base}/openai/v1",
            "api_key": secret_key,
            "default_model": "gpt-test-1",
            "extra_headers": "X-Custom-Client: SoftwareFactory\nX-Secret-Token: topsecretvalue123",
        })
        self.assertTrue(save_res["ok"])

        # Secrets MUST be masked in list_adapters()
        listed = cli_adapters.list_adapters()
        oa = next(a for a in listed["adapters"] if a["id"] == "openai_api")
        self.assertTrue(oa["installed"])
        self.assertEqual(oa["api_key_source"], "config")
        self.assertEqual(oa["config"]["api_key"], cli_adapters.MASK_SENTINEL)
        self.assertEqual(oa["config"]["extra_headers"]["X-Secret-Token"], cli_adapters.MASK_SENTINEL)
        self.assertNotIn(secret_key, json.dumps(oa))

        # Preserving MASK_SENTINEL keeps the stored secret intact
        save2 = cli_adapters.save_adapter_config({
            "adapter_id": "openai_api",
            "api_key": cli_adapters.MASK_SENTINEL,
            "default_model": "gpt-test-2",
        })
        self.assertTrue(save2["ok"])

        # Fetch live models
        m_res = cli_adapters.fetch_adapter_models({"adapter_id": "openai_api"})
        self.assertTrue(m_res["ok"], m_res)
        self.assertEqual(m_res["models"], ["gpt-test-1", "gpt-test-2"])

        # Execute streaming prompt and collect progress deltas
        events: list[dict] = []
        run = cli_adapters.execute_prompt(
            {"adapter_id": "openai_api", "prompt": "Say hello"},
            on_progress=lambda ev: events.append(ev),
        )
        self.assertTrue(run["ok"], run)
        self.assertEqual(run["reply"], "Hello OpenAI!")
        self.assertEqual(run["usage"].get("input_tokens"), 11)
        self.assertEqual(run["usage"].get("output_tokens"), 7)
        self.assertEqual(self.transport.last_headers.get("x-custom-client"), "SoftwareFactory")
        self.assertTrue(any(e.get("thought_delta") == "thinking..." for e in events))
        self.assertNotIn(secret_key, json.dumps(run))

        # Test connection (preflight + live PONG probe)
        t_res = cli_adapters.test_environment({"adapter_id": "openai_api", "run_probe": True})
        self.assertTrue(t_res["ok"], t_res)
        self.assertEqual(t_res["status"], "pass")
        self.assertEqual(t_res["probe"]["reply"], "PONG")

        # Clear API key explicitly
        clr = cli_adapters.save_adapter_config({"adapter_id": "openai_api", "clear_api_key": True})
        self.assertTrue(clr["ok"])
        raw_cfg = json.loads(self.cfg_path.read_text(encoding="utf-8"))
        self.assertNotIn("api_key", raw_cfg["adapters"]["openai_api"])

    def test_03_anthropic_and_gemini_protocols(self) -> None:
        # Anthropic streaming
        ant_key = "sk-ant-test-secret-888888"
        cli_adapters.save_adapter_config({
            "adapter_id": "anthropic_api",
            "base_url": f"{self.base}/anthropic/v1",
            "api_key": ant_key,
            "default_model": "claude-test-sonnet",
        })
        ant_models = cli_adapters.fetch_adapter_models({"adapter_id": "anthropic_api"})
        self.assertTrue(ant_models["ok"], ant_models)
        self.assertIn("claude-test-sonnet", ant_models["models"])

        ant_events: list[dict] = []
        ant_run = cli_adapters.execute_prompt(
            {"adapter_id": "anthropic_api", "prompt": "Hi"},
            on_progress=lambda ev: ant_events.append(ev),
        )
        self.assertTrue(ant_run["ok"], ant_run)
        self.assertEqual(ant_run["reply"], "Hello Claude!")
        self.assertEqual(ant_run["usage"], {"input_tokens": 15, "output_tokens": 6})
        self.assertTrue(any(e.get("thought_delta") == "pondering" for e in ant_events))
        self.assertNotIn(ant_key, json.dumps(ant_run))

        # Gemini REST (header auth, never leaks key in URL)
        gem_key = "AIzaSyTestGeminiKey123456789012345"
        cli_adapters.save_adapter_config({
            "adapter_id": "gemini_api",
            "base_url": f"{self.base}/gemini/v1beta",
            "api_key": gem_key,
            "default_model": "gemini-2.5-flash",
        })
        gem_models = cli_adapters.fetch_adapter_models({"adapter_id": "gemini_api"})
        self.assertTrue(gem_models["ok"], gem_models)
        self.assertIn("gemini-2.5-flash", gem_models["models"])

        gem_run = cli_adapters.execute_prompt({"adapter_id": "gemini_api", "prompt": "Hi Gemini"})
        self.assertTrue(gem_run["ok"], gem_run)
        self.assertEqual(gem_run["reply"], "Hello Gemini!")
        self.assertEqual(gem_run["usage"], {"input_tokens": 12, "output_tokens": 5})
        self.assertEqual(self.transport.last_headers.get("x-goog-api-key"), gem_key)
        self.assertNotIn(gem_key, self.transport.last_url)
        self.assertNotIn(gem_key, json.dumps(gem_run))

    def test_04_custom_api_and_custom_cli_crud_and_validation(self) -> None:
        # Reject invalid URL scheme
        bad = cli_adapters.create_custom_adapter({
            "label": "Bad Scheme",
            "kind": "api",
            "protocol": "openai",
            "base_url": "file:///etc/passwd",
        })
        self.assertFalse(bad["ok"])

        # Create custom API provider
        created = cli_adapters.create_custom_adapter({
            "label": "My Kimi Proxy",
            "provider": "Moonshot",
            "kind": "api",
            "protocol": "openai",
            "base_url": f"{self.base}/openai/v1",
            "api_key": "sk-test-openai-secret-999999",
            "default_model": "gpt-test-1",
        })
        self.assertTrue(created["ok"], created)
        cid = created["adapter_id"]
        self.assertTrue(cid.startswith("custom_api_"))

        listed = cli_adapters.list_adapters()
        found = next((a for a in listed["adapters"] if a["id"] == cid), None)
        self.assertIsNotNone(found)
        self.assertTrue(found["custom"])
        self.assertTrue(found["installed"])

        run = cli_adapters.execute_prompt({"adapter_id": cid, "prompt": "hi"})
        self.assertTrue(run["ok"], run)

        # Create custom Local CLI
        cli_created = cli_adapters.create_custom_adapter({
            "label": "Echo Bot CLI",
            "kind": "cli",
            "command_template": "/bin/echo {prompt}",
            "primary_env_key": "ECHO_API_KEY",
            "api_key": "secret-echo-123",
        })
        self.assertTrue(cli_created["ok"], cli_created)
        cli_id = cli_created["adapter_id"]
        cli_run = cli_adapters.execute_prompt({"adapter_id": cli_id, "prompt": "HELLO_CUSTOM_CLI"})
        self.assertTrue(cli_run["ok"], cli_run)
        self.assertIn("HELLO_CUSTOM_CLI", cli_run["reply"])

        # Cannot delete built-in adapter
        self.assertFalse(cli_adapters.delete_custom_adapter("openai_api")["ok"])

        # Can delete custom adapters
        self.assertTrue(cli_adapters.delete_custom_adapter(cid)["ok"])
        self.assertTrue(cli_adapters.delete_custom_adapter(cli_id)["ok"])
        after_ids = {a["id"] for a in cli_adapters.list_adapters()["adapters"]}
        self.assertNotIn(cid, after_ids)
        self.assertNotIn(cli_id, after_ids)

    def test_05_error_redaction_and_cooperative_cancel(self) -> None:
        # Wrong key returns 401 whose body includes a secret — must be redacted!
        _, err = http_provider.discover_models(
            protocol="openai",
            base_url=f"{self.base}/openai/v1",
            api_key="sk-wrong-key-should-be-redacted-1234",
        )
        self.assertIn("401", err)
        self.assertNotIn("sk-test-openai-secret-999999", err)
        self.assertNotIn("sk-wrong-key-should-be-redacted-1234", err)

        # Pre-set cancel_event immediately cancels
        ev = threading.Event()
        ev.set()
        canceled = http_provider.execute_http_prompt(
            protocol="openai",
            base_url=f"{self.base}/openai/v1",
            api_key="sk-test-openai-secret-999999",
            model="gpt-test-1",
            prompt="cancel me",
            cancel_event=ev,
        )
        self.assertFalse(canceled["ok"])
        self.assertTrue(canceled["cancelled"])

    def test_06_control_plane_capability_verify_for_api_adapter(self) -> None:
        created = cli_adapters.create_custom_adapter({
            "label": "Verified API Test",
            "kind": "api",
            "protocol": "openai",
            "base_url": f"{self.base}/openai/v1",
            "api_key": "sk-test-openai-secret-999999",
            "default_model": "gpt-test-1",
        })
        aid = created["adapter_id"]

        db_path = self.tmp_dir / "cp.sqlite3"
        guard = StorageGuard(
            StorageGuardConfig(
                volume_root=self.tmp_dir,
                state_dir=self.tmp_dir / "state",
                worktrees_dir=self.tmp_dir / "wt",
                review_snapshots_dir=self.tmp_dir / "snaps",
                runs_log_dir=self.tmp_dir / "logs",
            )
        )
        guard.assert_disk_headroom = lambda *a, **kw: None  # type: ignore[assignment]
        guard.assert_volume_identity = lambda *a, **kw: None  # type: ignore[assignment]
        guard.assert_path_on_volume = lambda p, *a, **kw: Path(p)  # type: ignore[assignment]
        db = ControlPlaneDB(guard, db_path=db_path)
        self.addCleanup(db.close_all_connections)
        db.migrate()

        harness = CapabilityVerificationHarness(db, guard, use_sandbox=False, timeout_seconds=15)
        harness.seed_unverified_catalog()
        report = harness.verify_adapter(aid)
        self.assertTrue(report["mandatory_passed"], report)
        self.assertGreaterEqual(report["score"], 1500)

        # Usable by Agent Chat (require_readonly=False)
        selected_chat = select_adapter(db, user_override=aid, require_readonly=False, require_structured=False)
        self.assertEqual(selected_chat["adapter_id"], aid)

        # Not misrouted to local filesystem Review Runner (require_readonly=True)
        with self.assertRaises(ValueError):
            select_adapter(db, user_override=aid, require_readonly=True, require_structured=True)


if __name__ == "__main__":
    unittest.main(verbosity=2)
