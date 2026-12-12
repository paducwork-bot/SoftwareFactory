#!/usr/bin/env python3
"""Unit tests for SoftwareFactory Multi-Account Gmail OAuth2 + Local MCP Server."""

from __future__ import annotations

import base64
import json
import os
import stat
import subprocess
import sys
import tempfile
import time
import tomllib
import unittest
from pathlib import Path
from unittest import mock

SF_ROOT = Path(__file__).resolve().parent.parent
if str(SF_ROOT / "dashboard") not in sys.path:
    sys.path.insert(0, str(SF_ROOT / "dashboard"))
if str(SF_ROOT / "dashboard" / "mcp_servers") not in sys.path:
    sys.path.insert(0, str(SF_ROOT / "dashboard" / "mcp_servers"))

import tool_connectors as tc  # noqa: E402
import server as dash_server  # noqa: E402
import gmail_mcp as gm  # noqa: E402


class TestGmailOAuthAndMCP(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_root = Path(self._tmp.name)
        self.fake_home = self.tmp_root / "home"
        self.fake_home.mkdir(parents=True, exist_ok=True)
        self.fake_data = self.tmp_root / "data"
        self.fake_data.mkdir(parents=True, exist_ok=True)
        self.fake_cfg = self.fake_data / "tool-connectors-config.json"

        self._patches = [
            mock.patch.object(tc, "HOME_DIR", self.fake_home),
            mock.patch.object(tc, "DATA_DIR", self.fake_data),
            mock.patch.object(tc, "CONFIG_PATH", self.fake_cfg),
            mock.patch.object(gm, "CONFIG_PATH", self.fake_cfg),
        ]
        for p in self._patches:
            p.start()

        with tc._GMAIL_OAUTH_FLOWS_LOCK:
            tc._GMAIL_OAUTH_FLOWS.clear()

        self._orig_agents = tc.TARGET_AGENTS
        self._orig_agent_map = tc.TARGET_AGENT_MAP
        patched_agents = []
        for ag in self._orig_agents:
            rel = Path(ag["config_path"]).relative_to(Path.home())
            patched_agents.append({**ag, "config_path": str(self.fake_home / rel)})
        tc.TARGET_AGENTS = patched_agents
        tc.TARGET_AGENT_MAP = {a["id"]: a for a in patched_agents}
        tc.invalidate_connectors_cache()

    def tearDown(self) -> None:
        with tc._GMAIL_OAUTH_FLOWS_LOCK:
            tc._GMAIL_OAUTH_FLOWS.clear()
        tc.TARGET_AGENTS = self._orig_agents
        tc.TARGET_AGENT_MAP = self._orig_agent_map
        for p in reversed(self._patches):
            p.stop()
        self._tmp.cleanup()

    def test_01_oauth_app_json_import_and_secret_masking(self) -> None:
        cred_json = json.dumps({
            "web": {
                "client_id": "1234567890-abcdef.apps.googleusercontent.com",
                "client_secret": "GOCSPX-super-secret-oauth-val",
            }
        })
        res = tc.save_gmail_oauth_app({"credentials_json": cred_json})
        self.assertTrue(res["ok"])
        self.assertTrue(self.fake_cfg.is_file())
        self.assertEqual(stat.S_IMODE(os.stat(self.fake_cfg).st_mode), 0o600)

        conn = res["connector"]
        self.assertTrue(conn["supports_gmail_oauth"])
        self.assertTrue(conn["oauth_app_configured"])
        self.assertEqual(conn["config"]["env_overrides"]["GOOGLE_CLIENT_ID"], "1234567890-abcdef.apps.googleusercontent.com")
        self.assertEqual(conn["config"]["env_overrides"]["GOOGLE_CLIENT_SECRET"], tc.MASK_SENTINEL)
        self.assertNotIn("GOCSPX-super-secret-oauth-val", json.dumps(res))

        # Re-saving with masked secret preserves stored secret
        res2 = tc.save_gmail_oauth_app({
            "client_id": "999999-updated.apps.googleusercontent.com",
            "client_secret": tc.MASK_SENTINEL,
        })
        self.assertTrue(res2["ok"])
        cfg = tc._load_config()
        self.assertEqual(cfg["connectors"]["gmail_mcp"]["env_overrides"]["GOOGLE_CLIENT_SECRET"], "GOCSPX-super-secret-oauth-val")

    def test_02_multi_account_oauth_pkce_flow_and_replay_guard(self) -> None:
        tc.save_gmail_oauth_app({
            "client_id": "111-client.apps.googleusercontent.com",
            "client_secret": "GOCSPX-my-client-secret",
        })

        # Reject invalid redirect_uri
        bad_uri = tc.start_gmail_oauth({}, redirect_uri="http://evil.example/api/tools/gmail/oauth/callback")
        self.assertFalse(bad_uri["ok"])
        bad_path = tc.start_gmail_oauth({}, redirect_uri="https://softwarefactory.mexxai.com/other")
        self.assertFalse(bad_path["ok"])

        # Account 1: work@gmail.com (Full + allow_send=True)
        started1 = tc.start_gmail_oauth(
            {"label": "Work Mail", "scopes_mode": "full", "allow_send": True, "set_default": True},
            redirect_uri="https://softwarefactory.mexxai.com/api/tools/gmail/oauth/callback",
        )
        self.assertTrue(started1["ok"])
        self.assertIn("access_type=offline", started1["auth_url"])
        self.assertIn("prompt=consent+select_account", started1["auth_url"])
        self.assertIn("code_challenge_method=S256", started1["auth_url"])

        with mock.patch.object(
            tc,
            "_http_post_form_json",
            return_value=(
                True,
                {
                    "access_token": "ya29.work-access-token-111",
                    "refresh_token": "1//work-refresh-token-111",
                    "expires_in": 3600,
                    "scope": " ".join(tc.GMAIL_OAUTH_SCOPES_FULL),
                },
                "",
            ),
        ) as m_post, mock.patch.object(
            tc,
            "_http_get_bearer_json",
            side_effect=[
                (True, {"email": "work@gmail.com", "name": "Work User"}, ""),
                (True, {"emailAddress": "work@gmail.com", "messagesTotal": 420}, ""),
            ],
        ):
            done1 = tc.complete_gmail_oauth_callback(state=started1["state"], code="auth-code-1")
        self.assertTrue(done1["ok"])
        self.assertEqual(done1["email"], "work@gmail.com")
        self.assertTrue(done1["allow_send"])
        self.assertTrue(done1["is_new"])
        # Verify PKCE code_verifier was passed to Google token endpoint
        self.assertIn("code_verifier", m_post.call_args[0][1])

        # Replay of the exact same state MUST fail
        replay = tc.complete_gmail_oauth_callback(state=started1["state"], code="auth-code-1")
        self.assertFalse(replay["ok"])

        # Account 2: support@gmail.com (Read-Only, project-scoped)
        started2 = tc.start_gmail_oauth(
            {
                "label": "OnlyDict Support",
                "scopes_mode": "readonly",
                "scope": "projects",
                "projects": "language-extension, onlydict",
            },
            redirect_uri="http://localhost:3456/api/tools/gmail/oauth/callback",
        )
        self.assertTrue(started2["ok"])
        with mock.patch.object(
            tc,
            "_http_post_form_json",
            return_value=(
                True,
                {
                    "access_token": "ya29.support-access-token-222",
                    "refresh_token": "1//support-refresh-token-222",
                    "expires_in": 3600,
                    "scope": " ".join(tc.GMAIL_OAUTH_SCOPES_READONLY),
                },
                "",
            ),
        ), mock.patch.object(
            tc,
            "_http_get_bearer_json",
            side_effect=[
                (True, {"email": "support@gmail.com", "name": "Support Desk"}, ""),
                (True, {"emailAddress": "support@gmail.com", "messagesTotal": 15}, ""),
            ],
        ):
            done2 = tc.complete_gmail_oauth_callback(state=started2["state"], code="auth-code-2")
        self.assertTrue(done2["ok"])
        self.assertEqual(done2["email"], "support@gmail.com")
        self.assertFalse(done2["allow_send"])
        self.assertTrue(done2["is_new"])

        # Re-authorizing work@gmail.com updates in place (still 2 accounts, keeps refresh_token if omitted)
        started_reauth = tc.start_gmail_oauth(
            {"target_profile_id": done1["profile_id"], "scopes_mode": "full", "allow_send": True},
            redirect_uri="https://softwarefactory.mexxai.com/api/tools/gmail/oauth/callback",
        )
        self.assertIn("login_hint=work%40gmail.com", started_reauth["auth_url"])
        with mock.patch.object(
            tc,
            "_http_post_form_json",
            return_value=(
                True,
                {
                    "access_token": "ya29.work-access-token-new",
                    "expires_in": 3600,
                    "scope": " ".join(tc.GMAIL_OAUTH_SCOPES_FULL),
                },
                "",
            ),
        ), mock.patch.object(
            tc,
            "_http_get_bearer_json",
            side_effect=[
                (True, {"email": "work@gmail.com", "name": "Work User"}, ""),
                (True, {"emailAddress": "work@gmail.com", "messagesTotal": 425}, ""),
            ],
        ):
            done_re = tc.complete_gmail_oauth_callback(state=started_reauth["state"], code="auth-code-3")
        self.assertTrue(done_re["ok"])
        self.assertFalse(done_re["is_new"])
        self.assertTrue(done_re["has_refresh_token"])

        listing = tc.list_connectors()
        by_id = {c["id"]: c for c in listing["connectors"]}
        gconn = by_id["gmail_mcp"]
        self.assertEqual(len(gconn["profiles"]), 2)
        self.assertEqual(gconn["default_profile_id"], done1["profile_id"])
        # Zero secrets leaked in list_connectors or get_enabled_tool_env
        dumped = json.dumps(listing)
        for sec in ("GOCSPX-my-client-secret", "ya29.work-access-token", "1//work-refresh-token", "1//support-refresh-token"):
            self.assertNotIn(sec, dumped)
        env_out = tc.get_enabled_tool_env(adapter_id="codex_local", project_slug="onlydict")
        self.assertNotIn("GMAIL_REFRESH_TOKEN", env_out)
        self.assertNotIn("GMAIL_ACCESS_TOKEN", env_out)
        self.assertNotIn("GOOGLE_CLIENT_SECRET", env_out)

        # Toggle send off/on for work@gmail.com; reject enabling send on readonly support@gmail.com
        t_off = tc.toggle_gmail_profile_send({"profile_id": done1["profile_id"], "allow_send": False})
        self.assertTrue(t_off["ok"])
        self.assertFalse(t_off["allow_send"])
        t_on = tc.toggle_gmail_profile_send({"profile_id": done1["profile_id"], "allow_send": True})
        self.assertTrue(t_on["ok"])
        self.assertTrue(t_on["allow_send"])
        t_ro = tc.toggle_gmail_profile_send({"profile_id": done2["profile_id"], "allow_send": True})
        self.assertFalse(t_ro["ok"])

    def test_03_sync_gmail_mcp_never_duplicates_secrets(self) -> None:
        tc.save_gmail_oauth_app({
            "client_id": "111-client.apps.googleusercontent.com",
            "client_secret": "GOCSPX-secret-should-stay-in-vault",
        })
        r_codex = tc.sync_connector_to_agent({
            "connector_id": "gmail_mcp",
            "target_agent": "codex_local",
            "action": "add",
        })
        self.assertTrue(r_codex["ok"])
        codex_path = Path(tc.TARGET_AGENT_MAP["codex_local"]["config_path"])
        raw_toml = codex_path.read_text(encoding="utf-8")
        self.assertNotIn("GOCSPX-secret-should-stay-in-vault", raw_toml)
        parsed = tomllib.loads(raw_toml)
        srv = parsed["mcp_servers"]["gmail-mcp"]
        self.assertTrue(srv["args"][0].endswith("gmail_mcp.py"))
        self.assertEqual(srv["env"], {"SF_ROOT": str(tc.SF_ROOT)})

        r_agy = tc.sync_connector_to_agent({
            "connector_id": "gmail_mcp",
            "target_agent": "agy_local",
            "action": "add",
        })
        self.assertTrue(r_agy["ok"])
        agy_path = Path(tc.TARGET_AGENT_MAP["agy_local"]["config_path"])
        agy_data = json.loads(agy_path.read_text(encoding="utf-8"))
        self.assertEqual(agy_data["mcpServers"]["gmail-mcp"]["env"], {"SF_ROOT": str(tc.SF_ROOT)})

    def test_04_gmail_mcp_server_stdio_and_multi_account_tools(self) -> None:
        # Seed 2 accounts directly in isolated config vault
        now = int(time.time())
        vault = {
            "version": 1,
            "connectors": {
                "gmail_mcp": {
                    "enabled": True,
                    "default_profile_id": "work_acct",
                    "env_overrides": {
                        "GOOGLE_CLIENT_ID": "111-client.apps.googleusercontent.com",
                        "GOOGLE_CLIENT_SECRET": "GOCSPX-vault-secret",
                    },
                    "profiles": [
                        {
                            "id": "work_acct",
                            "label": "Work Gmail",
                            "account_type": "gmail_oauth",
                            "identity": "work@gmail.com",
                            "enabled": True,
                            "scope": "global",
                            "projects": [],
                            "env_overrides": {
                                "GMAIL_EMAIL": "work@gmail.com",
                                "GMAIL_ACCESS_TOKEN": "ya29.valid-work-token",
                                "GMAIL_REFRESH_TOKEN": "1//valid-work-refresh",
                                "GMAIL_TOKEN_EXPIRES_AT": str(now + 3600),
                                "GMAIL_SCOPES": " ".join(tc.GMAIL_OAUTH_SCOPES_FULL),
                                "GMAIL_ALLOW_SEND": "true",
                            },
                        },
                        {
                            "id": "ro_acct",
                            "label": "Personal ReadOnly",
                            "account_type": "gmail_oauth",
                            "identity": "personal@gmail.com",
                            "enabled": True,
                            "scope": "global",
                            "projects": [],
                            "env_overrides": {
                                "GMAIL_EMAIL": "personal@gmail.com",
                                "GMAIL_ACCESS_TOKEN": "ya29.expired-personal-token",
                                "GMAIL_REFRESH_TOKEN": "1//personal-refresh",
                                "GMAIL_TOKEN_EXPIRES_AT": str(now - 100),  # expired
                                "GMAIL_SCOPES": " ".join(tc.GMAIL_OAUTH_SCOPES_READONLY),
                                "GMAIL_ALLOW_SEND": "false",
                            },
                        },
                    ],
                }
            },
            "custom_connectors": [],
        }
        self.fake_cfg.write_text(json.dumps(vault), encoding="utf-8")
        os.chmod(self.fake_cfg, 0o600)

        # 1. Live subprocess stdio JSON-RPC 2.0 handshake + tools/list + gmail_list_accounts
        env = dict(os.environ)
        env["SF_ROOT"] = str(SF_ROOT)
        env["SF_TOOL_CONNECTORS_CONFIG"] = str(self.fake_cfg)
        reqs = "\n".join([
            json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}}),
            json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}),
            json.dumps({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "gmail_list_accounts", "arguments": {}}}),
        ]) + "\n"
        proc = subprocess.run(
            [sys.executable, str(SF_ROOT / "dashboard" / "mcp_servers" / "gmail_mcp.py")],
            input=reqs,
            capture_output=True,
            text=True,
            env=env,
            timeout=10,
            check=True,
        )
        lines = [json.loads(ln) for ln in proc.stdout.strip().splitlines() if ln.strip()]
        self.assertEqual(len(lines), 3)
        self.assertEqual(lines[0]["result"]["serverInfo"]["name"], "software-factory-gmail-mcp")
        tool_names = [t["name"] for t in lines[1]["result"]["tools"]]
        self.assertIn("gmail_search_messages", tool_names)
        self.assertIn("gmail_send_email", tool_names)
        self.assertIn("gmail_reply_email", tool_names)
        acct_res = json.loads(lines[2]["result"]["content"][0]["text"])
        self.assertEqual(acct_res["count"], 2)
        self.assertNotIn("1//valid-work-refresh", lines[2]["result"]["content"][0]["text"])

        # 2. Read-Only gate blocks sending on ro_acct, allows on work_acct
        with self.assertRaises(PermissionError):
            gm._tool_send_email({
                "account": "personal@gmail.com",
                "to": "dest@example.com",
                "subject": "Blocked",
                "body": "Should fail",
            })

        # 3. CRLF header injection is blocked
        with self.assertRaises(ValueError):
            gm._build_raw_mime(to="victim@example.com\r\nBcc: evil@example.com", subject="Hi", body="Test")

        # 4. Send email + reply email + read message (HTML stripped) via mocked Gmail API
        sample_html_b64 = base64.urlsafe_b64encode(b"<html><body><p>Xin chao <b>ban</b>!</p><script>bad()</script></body></html>").decode("ascii").rstrip("=")
        fake_msg = {
            "id": "msg_123",
            "threadId": "thr_999",
            "labelIds": ["INBOX", "UNREAD"],
            "snippet": "Xin chao ban!",
            "payload": {
                "mimeType": "text/html",
                "headers": [
                    {"name": "From", "value": "Alice <alice@example.com>"},
                    {"name": "To", "value": "work@gmail.com"},
                    {"name": "Subject", "value": "Project Sync"},
                    {"name": "Date", "value": "Fri, 11 Dec 2026 10:00:00 +0700"},
                    {"name": "Message-ID", "value": "<orig-123@example.com>"},
                ],
                "body": {"data": sample_html_b64},
            },
        }
        with mock.patch.object(gm, "_gmail_api_call", return_value=fake_msg):
            read_res = gm._tool_read_message({"message_id": "msg_123", "account": "Work Gmail"})
        self.assertTrue(read_res["ok"])
        self.assertEqual(read_res["account"], "work@gmail.com")
        self.assertIn("Xin chao ban !", read_res["message"]["body"].replace("  ", " "))
        self.assertNotIn("bad()", read_res["message"]["body"])

        with mock.patch.object(
            gm,
            "_gmail_api_call",
            side_effect=[fake_msg, {"id": "sent_456", "threadId": "thr_999"}],
        ) as m_api:
            rep = gm._tool_reply_email({"message_id": "msg_123", "body": "Đã nhận nhé!", "account": "work_acct"})
        self.assertTrue(rep["ok"])
        self.assertEqual(rep["thread_id"], "thr_999")
        self.assertEqual(rep["subject"], "Re: Project Sync")
        sent_payload = m_api.call_args_list[1][1]["json_body"]
        self.assertEqual(sent_payload["threadId"], "thr_999")
        decoded_mime = gm._b64url_decode(sent_payload["raw"]).decode("utf-8", errors="replace")
        self.assertIn("In-Reply-To: <orig-123@example.com>", decoded_mime)

        # 5. Expired token on ro_acct triggers refresh and persists atomically with chmod 600
        fake_resp = mock.MagicMock()
        fake_resp.read.return_value = json.dumps({
            "access_token": "ya29.fresh-personal-token",
            "expires_in": 3600,
        }).encode("utf-8")
        fake_resp.__enter__.return_value = fake_resp
        with mock.patch("urllib.request.urlopen", return_value=fake_resp):
            ctx = gm._resolve_account_context("personal@gmail.com")
            tok = gm._ensure_access_token(ctx)
        self.assertEqual(tok, "ya29.fresh-personal-token")
        persisted = json.loads(self.fake_cfg.read_text(encoding="utf-8"))
        ro_persisted = next(p for p in persisted["connectors"]["gmail_mcp"]["profiles"] if p["id"] == "ro_acct")
        self.assertEqual(ro_persisted["env_overrides"]["GMAIL_ACCESS_TOKEN"], "ya29.fresh-personal-token")
        self.assertEqual(stat.S_IMODE(os.stat(self.fake_cfg).st_mode), 0o600)

    def test_05_server_redirect_uri_allowlist_and_callback_xss_escape(self) -> None:
        handler = dash_server.DashboardHandler.__new__(dash_server.DashboardHandler)
        handler.headers = {"Host": "softwarefactory.mexxai.com", "X-Forwarded-Proto": "https"}
        handler.client_address = ("127.0.0.1", 55555)
        with mock.patch.dict(os.environ, {"SF_DASHBOARD_ORIGIN": "https://softwarefactory.mexxai.com"}):
            uri, err = handler._resolve_gmail_oauth_redirect_uri("")
            self.assertEqual(err, "")
            self.assertEqual(uri, "https://softwarefactory.mexxai.com/api/tools/gmail/oauth/callback")

            bad, bad_err = handler._resolve_gmail_oauth_redirect_uri("https://attacker.evil/api/tools/gmail/oauth/callback")
            self.assertEqual(bad, "")
            self.assertIn("Disallowed", bad_err)

        html_out = handler._render_gmail_oauth_callback_html({
            "ok": False,
            "error": "</script><img src=x onerror=alert(1)>",
        })
        self.assertNotIn("</script><img", html_out)
        self.assertIn("&lt;/script&gt;&lt;img", html_out)

    def test_06_agy_plugin_profile_visibility_and_upgrade_to_local_oauth(self) -> None:
        # Seed Antigravity plugin dir and AGY-managed Gmail profile (zero local tokens)
        (self.fake_home / ".gemini/config/plugins/gmail").mkdir(parents=True, exist_ok=True)
        saved = tc.save_connector_profile({
            "connector_id": "gmail_mcp",
            "profile_id": "agy_paduc_work_gmail_com",
            "label": "Antigravity Gmail",
            "identity": "paduc.work@gmail.com",
            "account_type": "agy_plugin",
            "scope": "global",
            "set_default": True,
            "env_overrides": {"GMAIL_EMAIL": "paduc.work@gmail.com", "GMAIL_ALLOW_SEND": "true"},
        })
        self.assertTrue(saved["ok"])

        # Profile test passes cleanly without needing local refresh_token
        tested = tc.test_connector_profile({"connector_id": "gmail_mcp", "profile_id": "agy_paduc_work_gmail_com"})
        self.assertTrue(tested["ok"])
        self.assertEqual(tested["result"]["status"], "pass")
        self.assertIn("Antigravity", tested["result"]["message"])

        # MCP list_accounts reports auth_source=antigravity_plugin and mcp_ready=False
        accts = gm._tool_list_accounts({})
        self.assertEqual(accts["count"], 1)
        self.assertEqual(accts["accounts"][0]["auth_source"], "antigravity_plugin")
        self.assertFalse(accts["accounts"][0]["mcp_ready"])

        # Calling Local MCP against an AGY-only profile gives a clear upgrade hint
        with self.assertRaises(ValueError) as ctx_err:
            gm._resolve_account_context("paduc.work@gmail.com")
        self.assertIn("Nâng sang Local OAuth", str(ctx_err.exception))

        # Upgrading the same email via Local Google OAuth2 replaces it in place (no duplicate!)
        tc.save_gmail_oauth_app({
            "client_id": "111-client.apps.googleusercontent.com",
            "client_secret": "GOCSPX-upgrade-secret",
        })
        started = tc.start_gmail_oauth(
            {"target_profile_id": "agy_paduc_work_gmail_com", "scopes_mode": "full", "allow_send": True},
            redirect_uri="https://softwarefactory.mexxai.com/api/tools/gmail/oauth/callback",
        )
        self.assertTrue(started["ok"])
        with mock.patch.object(
            tc,
            "_http_post_form_json",
            return_value=(
                True,
                {
                    "access_token": "ya29.upgraded-token",
                    "refresh_token": "1//upgraded-refresh",
                    "expires_in": 3600,
                    "scope": " ".join(tc.GMAIL_OAUTH_SCOPES_FULL),
                },
                "",
            ),
        ), mock.patch.object(
            tc,
            "_http_get_bearer_json",
            side_effect=[
                (True, {"email": "paduc.work@gmail.com", "name": "Pa Duc"}, ""),
                (True, {"emailAddress": "paduc.work@gmail.com", "messagesTotal": 99}, ""),
            ],
        ):
            upgraded = tc.complete_gmail_oauth_callback(state=started["state"], code="code-up")
        self.assertTrue(upgraded["ok"])
        self.assertFalse(upgraded["is_new"])
        self.assertEqual(upgraded["profile_id"], "agy_paduc_work_gmail_com")

        accts_after = gm._tool_list_accounts({})
        self.assertEqual(accts_after["count"], 1)
        self.assertEqual(accts_after["accounts"][0]["auth_source"], "local_oauth")
        self.assertTrue(accts_after["accounts"][0]["mcp_ready"])


if __name__ == "__main__":
    unittest.main()
