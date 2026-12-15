#!/usr/bin/env python3
"""Unit tests for SoftwareFactory Tools, Plugins & MCP Connector Engine."""

from __future__ import annotations

import json
import os
import stat
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path
from unittest import mock

SF_ROOT = Path(__file__).resolve().parent.parent
if str(SF_ROOT / "dashboard") not in sys.path:
    sys.path.insert(0, str(SF_ROOT / "dashboard"))

import tool_connectors as tc  # noqa: E402
import server as dash_server  # noqa: E402


class TestToolConnectorsEngine(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_root = Path(self._tmp.name)
        self.fake_home = self.tmp_root / "home"
        self.fake_home.mkdir(parents=True, exist_ok=True)
        self.fake_data = self.tmp_root / "data"
        self.fake_data.mkdir(parents=True, exist_ok=True)
        self.fake_cfg = self.fake_data / "tool-connectors-config.json"

        # Patch HOME_DIR, DATA_DIR, CONFIG_PATH, TARGET_AGENTS, TARGET_AGENT_MAP
        self._patches = [
            mock.patch.object(tc, "HOME_DIR", self.fake_home),
            mock.patch.object(tc, "DATA_DIR", self.fake_data),
            mock.patch.object(tc, "CONFIG_PATH", self.fake_cfg),
        ]
        for p in self._patches:
            p.start()

        self._orig_agents = tc.TARGET_AGENTS
        self._orig_agent_map = tc.TARGET_AGENT_MAP
        patched_agents = []
        for ag in self._orig_agents:
            rel = Path(ag["config_path"]).relative_to(Path.home())
            patched_agents.append({**ag, "config_path": str(self.fake_home / rel)})
        tc.TARGET_AGENTS = patched_agents
        tc.TARGET_AGENT_MAP = {a["id"]: a for a in patched_agents}

    def tearDown(self) -> None:
        tc.TARGET_AGENTS = self._orig_agents
        tc.TARGET_AGENT_MAP = self._orig_agent_map
        for p in reversed(self._patches):
            p.stop()
        self._tmp.cleanup()

    def test_01_host_discovery_and_secret_masking(self) -> None:
        # Seed Antigravity plugin (cloudflare + skills) and Codex MCP server (paddle)
        cf_skill_dir = self.fake_home / ".gemini/config/plugins/cloudflare/skills/workers-best-practices"
        cf_skill_dir.mkdir(parents=True, exist_ok=True)
        (cf_skill_dir / "SKILL.md").write_text("# Cloudflare Workers\n", encoding="utf-8")

        codex_toml = self.fake_home / ".codex/config.toml"
        codex_toml.parent.mkdir(parents=True, exist_ok=True)
        codex_toml.write_text(
            'model = "gpt-6-astra"\n\n'
            '[mcp_servers.paddle]\n'
            'url = "https://mcp.paddle.com/mcp"\n',
            encoding="utf-8",
        )

        claude_json = self.fake_home / ".claude.json"
        claude_json.write_text(
            json.dumps({
                "mcpServers": {
                    "custom-secret-srv": {
                        "url": "https://example.internal/mcp",
                        "headers": {"Authorization": "Bearer super-secret-value-123"},
                    }
                }
            }),
            encoding="utf-8",
        )

        listing = tc.list_connectors()
        self.assertTrue(listing["ok"])
        by_id = {c["id"]: c for c in listing["connectors"]}

        # Cloudflare built-in card merges AGY plugin discovery
        self.assertIn("cloudflare", by_id)
        cf = by_id["cloudflare"]
        self.assertTrue(cf["agent_bindings"]["agy_local"]["installed"])
        self.assertIn("workers-best-practices", cf["plugin_skills"])
        self.assertEqual(cf["status"], "connected")

        # Codex unclaimed MCP server surfaced automatically
        self.assertIn("host_mcp_paddle", by_id)
        paddle = by_id["host_mcp_paddle"]
        self.assertTrue(paddle["agent_bindings"]["codex_local"]["installed"])
        self.assertEqual(paddle["mcp"]["url"], "https://mcp.paddle.com/mcp")

        # Secret header in Claude config is strictly masked
        self.assertIn("host_mcp_custom-secret-srv", by_id)
        secret_srv = by_id["host_mcp_custom-secret-srv"]
        self.assertEqual(secret_srv["mcp"]["headers"]["Authorization"], tc.MASK_SENTINEL)
        self.assertNotIn("super-secret-value-123", json.dumps(listing))

    def test_02_save_config_preserves_masked_secrets_and_chmod_600(self) -> None:
        res1 = tc.save_connector_config({
            "connector_id": "cloudflare",
            "enabled": True,
            "env_overrides": {
                "CLOUDFLARE_API_TOKEN": "cf_live_secret_xyz",
                "CLOUDFLARE_ACCOUNT_ID": "acct_12345",
            },
            "scope": "projects",
            "projects": ["onlydict"],
            "bound_adapters": ["agy_local", "codex_local"],
        })
        self.assertTrue(res1["ok"])
        self.assertTrue(self.fake_cfg.is_file())
        mode = stat.S_IMODE(os.stat(self.fake_cfg).st_mode)
        self.assertEqual(mode, 0o600)

        # Response masks token but keeps non-secret account ID readable
        cfg_out = res1["connector"]["config"]["env_overrides"]
        self.assertEqual(cfg_out["CLOUDFLARE_API_TOKEN"], tc.MASK_SENTINEL)
        self.assertEqual(cfg_out["CLOUDFLARE_ACCOUNT_ID"], "acct_12345")

        # Re-saving with sentinel preserves the real secret in storage
        res2 = tc.save_connector_config({
            "connector_id": "cloudflare",
            "env_overrides": {
                "CLOUDFLARE_API_TOKEN": tc.MASK_SENTINEL,
                "CLOUDFLARE_ACCOUNT_ID": "acct_99999",
            },
        })
        self.assertTrue(res2["ok"])
        env_for_agy = tc.get_enabled_tool_env(adapter_id="agy_local", project_slug="onlydict")
        self.assertEqual(env_for_agy.get("CLOUDFLARE_API_TOKEN"), "cf_live_secret_xyz")
        self.assertEqual(env_for_agy.get("CLOUDFLARE_ACCOUNT_ID"), "acct_99999")

        # Adapter/project scoping works
        self.assertEqual(tc.get_enabled_tool_env(adapter_id="claude_local", project_slug="onlydict"), {})
        self.assertEqual(tc.get_enabled_tool_env(adapter_id="agy_local", project_slug="other-proj"), {})

    def test_03_custom_crud_and_import_mcp_json(self) -> None:
        created = tc.create_custom_connector({
            "name": "Stripe MCP",
            "kind": "mcp",
            "category": "comms",
            "mcp": {"transport": "streamable-http", "url": "https://mcp.stripe.com"},
            "env_keys": "STRIPE_API_KEY",
        })
        self.assertTrue(created["ok"])
        cid = created["connector_id"]
        self.assertEqual(created["connector"]["mcp"]["url"], "https://mcp.stripe.com")

        # Import standard mcpServers JSON
        imp = tc.import_mcp_json({
            "json_text": json.dumps({
                "mcpServers": {
                    "memory-box": {"command": "npx", "args": ["-y", "@modelcontextprotocol/server-memory"]},
                    "sentry-remote": {"url": "https://mcp.sentry.dev/mcp"},
                }
            })
        })
        self.assertTrue(imp["ok"])
        self.assertEqual(imp["count"], 2)

        # Delete custom connector
        deleted = tc.delete_custom_connector(cid)
        self.assertTrue(deleted["ok"])
        self.assertFalse(tc.delete_custom_connector(cid)["ok"])

    def test_04_sync_to_agy_json_and_codex_toml_with_backup(self) -> None:
        # Prepare pre-existing Codex config.toml with other settings
        codex_path = Path(tc.TARGET_AGENT_MAP["codex_local"]["config_path"])
        codex_path.parent.mkdir(parents=True, exist_ok=True)
        codex_path.write_text('model = "gpt-6-astra"\napproval_policy = "on-request"\n', encoding="utf-8")

        # Sync Cloudflare MCP to Codex TOML
        r_add_codex = tc.sync_connector_to_agent({
            "connector_id": "cloudflare",
            "target_agent": "codex_local",
            "action": "add",
        })
        self.assertTrue(r_add_codex["ok"])
        self.assertTrue((codex_path.with_name(codex_path.name + ".sf-bak")).is_file())
        parsed_toml = tomllib.loads(codex_path.read_text(encoding="utf-8"))
        self.assertEqual(parsed_toml["model"], "gpt-6-astra")
        self.assertEqual(parsed_toml["mcp_servers"]["cloudflare"]["url"], "https://mcp.cloudflare.com/mcp")

        # Remove Cloudflare MCP from Codex TOML cleanly
        r_rm_codex = tc.sync_connector_to_agent({
            "connector_id": "cloudflare",
            "target_agent": "codex_local",
            "action": "remove",
        })
        self.assertTrue(r_rm_codex["ok"])
        parsed_after = tomllib.loads(codex_path.read_text(encoding="utf-8"))
        self.assertEqual(parsed_after["model"], "gpt-6-astra")
        self.assertNotIn("cloudflare", parsed_after.get("mcp_servers", {}))

        # Sync Cloudflare MCP to Antigravity JSON
        r_add_agy = tc.sync_connector_to_agent({
            "connector_id": "cloudflare",
            "target_agent": "agy_local",
            "action": "add",
        })
        self.assertTrue(r_add_agy["ok"])
        agy_path = Path(tc.TARGET_AGENT_MAP["agy_local"]["config_path"])
        agy_data = json.loads(agy_path.read_text(encoding="utf-8"))
        self.assertEqual(agy_data["mcpServers"]["cloudflare"]["url"], "https://mcp.cloudflare.com/mcp")

    def test_05_stdio_mcp_live_handshake_probe(self) -> None:
        # Spin up a tiny mock stdio JSON-RPC 2.0 MCP server script
        mock_srv = self.tmp_root / "mock_mcp.py"
        mock_srv.write_text(
            "import json, sys\n"
            "line = sys.stdin.readline()\n"
            "req = json.loads(line)\n"
            "resp = {'jsonrpc': '2.0', 'id': req.get('id', 1), 'result': {'protocolVersion': '2024-11-05', 'serverInfo': {'name': 'mock-sf-mcp', 'version': '0.9.1'}}}\n"
            "sys.stdout.write(json.dumps(resp) + '\\n')\n"
            "sys.stdout.flush()\n",
            encoding="utf-8",
        )
        created = tc.create_custom_connector({
            "name": "Mock Stdio MCP",
            "kind": "mcp",
            "mcp": {"transport": "stdio", "command": sys.executable, "args": [str(mock_srv)]},
        })
        self.assertTrue(created["ok"])
        res = tc.test_connector({"connector_id": created["connector_id"], "live_probe": True})
        self.assertTrue(res["ok"])
        self.assertEqual(res["result"]["status"], "pass")
        msgs = " ".join(c["message"] for c in res["result"]["checks"])
        self.assertIn("mock-sf-mcp", msgs)

    def test_06_spa_route_and_context_builder(self) -> None:
        self.assertTrue(dash_server.DashboardHandler._is_spa_route("/tools"))
        tc.create_custom_connector({
            "name": "Internal Deploy MCP",
            "kind": "mcp",
            "mcp": {"transport": "streamable-http", "url": "https://deploy.local/mcp"},
            "env_overrides": {"API_SECRET_TOKEN": "top_secret_do_not_leak"},
        })
        ctx = tc.build_active_tools_context()
        self.assertIn("Internal Deploy MCP", ctx)
        self.assertNotIn("top_secret_do_not_leak", ctx)

    def test_07_multi_profile_crud_project_scoping_and_masking(self) -> None:
        # Save two bot profiles scoped to different projects
        r1 = tc.save_connector_profile({
            "connector_id": "telegram_bot",
            "profile_id": "feedcontrolbot",
            "label": "FeedControlBot",
            "scope": "projects",
            "projects": ["feedcontrolbot"],
            "set_default": True,
            "env_overrides": {
                "TELEGRAM_BOT_TOKEN": "1111111:AAA_FEED_SECRET_TOKEN",
                "TELEGRAM_CHAT_ID": "-1001111",
            },
        })
        self.assertTrue(r1["ok"])
        r2 = tc.save_connector_profile({
            "connector_id": "telegram_bot",
            "profile_id": "onlydict_bot",
            "label": "OnlyDict Alerts",
            "scope": "projects",
            "projects": ["onlydict"],
            "set_default": False,
            "env_overrides": {
                "TELEGRAM_BOT_TOKEN": "2222222:BBB_ONLYDICT_SECRET",
                "TELEGRAM_CHAT_ID": "-1002222",
            },
        })
        self.assertTrue(r2["ok"])

        # Masking verified in serialized connector output
        conn = r2["connector"]
        self.assertEqual(conn["profile_count"], 2)
        self.assertEqual(conn["default_profile_id"], "feedcontrolbot")
        for p in conn["profiles"]:
            self.assertEqual(p["env_overrides"]["TELEGRAM_BOT_TOKEN"], tc.MASK_SENTINEL)
        self.assertNotIn("AAA_FEED_SECRET_TOKEN", json.dumps(conn))
        self.assertNotIn("BBB_ONLYDICT_SECRET", json.dumps(conn))

        # Project-specific env resolution picks matching non-secret metadata,
        # while NEVER leaking TELEGRAM_BOT_TOKEN into AI CLI subprocesses (P1.5 High #5)!
        env_feed = tc.get_enabled_tool_env(project_slug="feedcontrolbot")
        self.assertNotIn("TELEGRAM_BOT_TOKEN", env_feed)
        self.assertEqual(env_feed["TELEGRAM_CHAT_ID"], "-1001111")
        env_od = tc.get_enabled_tool_env(project_slug="onlydict")
        self.assertNotIn("TELEGRAM_BOT_TOKEN", env_od)
        self.assertEqual(env_od["TELEGRAM_CHAT_ID"], "-1002222")

        # Switch default profile and delete
        r_def = tc.set_default_profile("telegram_bot", "onlydict_bot")
        self.assertTrue(r_def["ok"])
        self.assertEqual(r_def["connector"]["default_profile_id"], "onlydict_bot")

        r_del = tc.delete_connector_profile("telegram_bot", "onlydict_bot")
        self.assertTrue(r_del["ok"])
        self.assertEqual(r_del["connector"]["profile_count"], 1)
        self.assertEqual(r_del["connector"]["default_profile_id"], "feedcontrolbot")

    def test_08_telegram_mtproto_mcp_protocol_and_write_guard(self) -> None:
        import subprocess
        mcp_script = SF_ROOT / "dashboard" / "mcp_servers" / "telegram_mtproto_mcp.py"
        # Save a read-only MTProto profile into isolated temp config
        tc.save_connector_profile({
            "connector_id": "telegram_mtproto",
            "profile_id": "test_acct",
            "label": "Test Account",
            "set_default": True,
            "env_overrides": {
                "TELEGRAM_API_ID": "12345",
                "TELEGRAM_API_HASH": "secret_hash_never_leak",
                "TELEGRAM_ALLOW_WRITE": "false",
            },
        })
        # Verify sync_connector_to_agent never leaks secrets for telegram_mtproto
        sync_res = tc.sync_connector_to_agent({
            "connector_id": "telegram_mtproto",
            "target_agent": "agy_local",
            "action": "add",
        })
        self.assertTrue(sync_res["ok"])
        agy_cfg_text = Path(tc.TARGET_AGENT_MAP["agy_local"]["config_path"]).read_text(encoding="utf-8")
        self.assertNotIn("secret_hash_never_leak", agy_cfg_text)

        # Spawn stdio MCP server and test initialize + tools/list + write guard (isolated temp config)
        env = dict(os.environ)
        env["SF_ROOT"] = str(SF_ROOT)
        env["SF_TOOL_CONNECTORS_CONFIG"] = str(tc.CONFIG_PATH)
        proc = subprocess.Popen(
            [sys.executable, str(mcp_script)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
        )
        try:
            assert proc.stdin is not None and proc.stdout is not None
            for req in (
                {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}},
                {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {
                        "name": "tg_create_bot_via_botfather",
                        "arguments": {"name": "Blocked Bot", "username": "blocked_test_bot"},
                    },
                },
            ):
                proc.stdin.write(json.dumps(req) + "\n")
                proc.stdin.flush()
                resp = json.loads(proc.stdout.readline())
                if req["id"] == 1:
                    self.assertEqual(resp["result"]["serverInfo"]["name"], "software-factory-telegram-mtproto")
                elif req["id"] == 2:
                    names = {t["name"] for t in resp["result"]["tools"]}
                    self.assertIn("tg_create_bot_via_botfather", names)
                    self.assertIn("tg_list_chats", names)
                    self.assertIn("tg_check_bot_health", names)
                elif req["id"] == 3:
                    # Must be blocked because TELEGRAM_ALLOW_WRITE=false
                    self.assertTrue(resp["result"]["isError"])
                    self.assertIn("TELEGRAM_ALLOW_WRITE", resp["result"]["content"][0]["text"])
        finally:
            for s in (proc.stdin, proc.stdout, proc.stderr):
                if s is not None:
                    s.close()
            proc.wait(timeout=5)


if __name__ == "__main__":
    unittest.main()
