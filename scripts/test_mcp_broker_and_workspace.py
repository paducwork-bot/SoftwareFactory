#!/usr/bin/env python3
"""Unit tests for Google Workspace MCP, Loopback MCP Broker, Sandbox broker_port, and connector honesty probes."""

from __future__ import annotations

import json
import os
import socket
import stat
import subprocess
import sys
import tempfile
import tomllib
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

SF_ROOT = Path(__file__).resolve().parent.parent
for _p in (str(SF_ROOT / "dashboard"), str(SF_ROOT / "dashboard" / "mcp_servers")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import gmail_mcp as gm  # noqa: E402
import google_workspace_mcp as gws  # noqa: E402
import tool_connectors as tc  # noqa: E402
from adapters import http_agent_tools  # noqa: E402
from control_plane import mcp_broker, sandbox  # noqa: E402


_NO_PROXY = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _pick_free_broker_port() -> int | None:
    for p in sandbox.MCP_BROKER_PORTS:
        with socket.socket() as s:
            try:
                s.bind(("127.0.0.1", p))
                return p
            except OSError:
                continue
    return None


def _http_json(url: str, *, method: str = "GET", headers: dict[str, str] | None = None, body: dict | None = None) -> tuple[int, dict]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    hdrs = dict(headers or {})
    if data is not None:
        hdrs.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    try:
        with _NO_PROXY.open(req, timeout=5.0) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return resp.status, (json.loads(raw) if raw.strip() else {})
    except urllib.error.HTTPError as exc:
        with exc:
            raw = exc.read().decode("utf-8", errors="replace") if exc.fp else "{}"
        try:
            return exc.code, json.loads(raw)
        except Exception:
            return exc.code, {"raw": raw}


class TestMcpBrokerAndWorkspace(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.fake_home = self.root / "home"
        self.fake_data = self.root / "data"
        self.fake_wd = self.root / "wd_system"
        for d in (self.fake_home, self.fake_data, self.fake_wd):
            d.mkdir(parents=True, exist_ok=True)
        self.fake_cfg = self.fake_data / "tool-connectors-config.json"

        self._patches = [
            mock.patch.object(tc, "HOME_DIR", self.fake_home),
            mock.patch.object(tc, "DATA_DIR", self.fake_data),
            mock.patch.object(tc, "CONFIG_PATH", self.fake_cfg),
            mock.patch.object(tc, "WD_BLACK_SYSTEM", self.fake_wd),
            mock.patch.object(gm, "CONFIG_PATH", self.fake_cfg),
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
        tc.invalidate_connectors_cache()

    def tearDown(self) -> None:
        tc.TARGET_AGENTS = self._orig_agents
        tc.TARGET_AGENT_MAP = self._orig_agent_map
        for p in reversed(self._patches):
            p.stop()
        self._tmp.cleanup()

    def _seed_workspace_oauth(self, *, allow_write: bool = True, readonly_scopes: bool = False) -> None:
        tc.save_gmail_oauth_app({
            "client_id": "999-test.apps.googleusercontent.com",
            "client_secret": "GOCSPX-super-secret-client",
        })
        scopes = tc.GOOGLE_ALL_OAUTH_SCOPES_READONLY if readonly_scopes else tc.GOOGLE_ALL_OAUTH_SCOPES_FULL
        tc.save_connector_profile({
            "connector_id": "gmail_mcp",
            "profile_id": "main_google",
            "label": "Main Google",
            "identity": "owner@example.com",
            "account_type": "gmail_oauth",
            "set_default": True,
            "env_overrides": {
                "GMAIL_EMAIL": "owner@example.com",
                "GMAIL_ACCESS_TOKEN": "ya29.valid-test-access-token-123456",
                "GMAIL_REFRESH_TOKEN": "1//valid-test-refresh-token-654321",
                "GMAIL_TOKEN_EXPIRES_AT": "4102444800",
                "GMAIL_SCOPES": " ".join(scopes),
                "GMAIL_ALLOW_SEND": "true" if (allow_write and not readonly_scopes) else "false",
                "GOOGLE_ALLOW_WORKSPACE_WRITE": "true" if (allow_write and not readonly_scopes) else "false",
            },
        })
        tc.save_connector_config({"connector_id": "gmail_mcp", "enabled": True})
        tc.save_connector_config({"connector_id": "google_workspace", "enabled": True})

    def test_chat_broker_respects_project_and_adapter_scope(self) -> None:
        config = {"connector_id": "sf_tool_broker", "enabled": True, "scope": "projects",
                  "projects": ["feedcontrolbot"], "bound_adapters": ["codex_local"]}
        with mock.patch.object(mcp_broker, "get_running_broker", return_value=object()) as running:
            tc.save_connector_config(config)
            self.assertIs(mcp_broker.get_enabled_broker("codex_local", "feedcontrolbot"), running.return_value)
            self.assertIsNone(mcp_broker.get_enabled_broker("agy_local", "feedcontrolbot"))
            self.assertIsNone(mcp_broker.get_enabled_broker("codex_local", "onlydict"))
            tc.save_connector_config({**config, "enabled": False})
            self.assertIsNone(mcp_broker.get_enabled_broker("codex_local", "feedcontrolbot"))

    def test_01_sandbox_broker_port_policy(self) -> None:
        args = dict(adapter_id="codex_local", execution_cwd=SF_ROOT, run_scratch_dir=str(self.root))
        base = sandbox.build_sbpl_profile(**args)
        self.assertIn('(remote tcp "*:3459")', base)
        self.assertNotIn('(allow network-outbound (remote tcp "localhost:3459"))', base)

        prof = sandbox.build_sbpl_profile(**args, readonly_workspace=False, broker_port=3459)
        self.assertIn('(allow network-outbound (remote tcp "localhost:3459"))', prof)
        self.assertIn('(deny network-outbound (remote ip "localhost:*"))', prof)
        self.assertNotIn('localhost:3456', prof)

        for bad in (3456, 3458, 3469, 20128, "3459", True, 3459.0):
            with self.subTest(bad=bad), self.assertRaises(sandbox.SandboxGateError):
                sandbox.build_sbpl_profile(**args, broker_port=bad)
        with self.assertRaises(sandbox.SandboxGateError):
            sandbox.build_sbpl_profile(**args, network_policy="deny_all", broker_port=3459)
        with self.assertRaises(sandbox.SandboxGateError):
            sandbox.build_sbpl_profile(**args, readonly_workspace=True, verify_port=3320, broker_port=3459)

    def test_02_google_workspace_mcp_gates_and_api(self) -> None:
        self._seed_workspace_oauth(allow_write=False)
        accts = gws._tool_list_accounts({})
        self.assertEqual(accts["count"], 1)
        self.assertTrue(accts["accounts"][0]["workspace_ready"])
        self.assertEqual(accts["accounts"][0]["capabilities"]["sheets"], "write")
        self.assertFalse(accts["accounts"][0]["allow_workspace_write"])

        # Write gate blocks mutations even when OAuth scopes allow write
        with self.assertRaises(PermissionError):
            gws._tool_docs_create({"title": "Blocked"})
        with self.assertRaises(ValueError):
            gws._tool_docs_get({"document_id": "../escape"})

        # Enable workspace write gate
        tog = tc.toggle_google_workspace_write({"profile_id": "main_google", "allow_write": True})
        self.assertTrue(tog["ok"])

        def _fake_urlopen(req, timeout=25.0):
            url = req.full_url
            m = mock.MagicMock()
            m.__enter__.return_value = m
            if "/drive/v3/files" in url:
                m.read.return_value = json.dumps({"files": [{"id": "f1", "name": "Roadmap"}]}).encode()
            elif "/docs.googleapis.com/v1/documents" in url and req.get_method() == "POST":
                m.read.return_value = json.dumps({"documentId": "doc1", "title": "Spec"}).encode()
            elif "/spreadsheets/s1/values/" in url:
                m.read.return_value = json.dumps({"range": "Sheet1!A1:B1", "values": [["k", "v"]]}).encode()
            elif "/calendars/primary/events" in url and req.get_method() == "POST":
                m.read.return_value = json.dumps({"id": "ev1", "summary": "Sync"}).encode()
            else:
                m.read.return_value = b"{}"
            return m

        with mock.patch("urllib.request.urlopen", side_effect=_fake_urlopen):
            dl = gws._tool_drive_list({"name_contains": "Road"})
            self.assertEqual(dl["count"], 1)
            dc = gws._tool_docs_create({"title": "Spec"})
            self.assertEqual(dc["document_id"], "doc1")
            sr = gws._tool_sheets_read_values({"spreadsheet_id": "s1", "range": "Sheet1!A1:B1"})
            self.assertEqual(sr["values"], [["k", "v"]])
            ce = gws._tool_calendar_create_event({"summary": "Sync", "start": "2026-12-20T10:00:00Z", "end": "2026-12-20T10:30:00Z"})
            self.assertEqual(ce["event_id"], "ev1")

    def test_03_shared_oauth_callback_and_rclone_export(self) -> None:
        tc.save_gmail_oauth_app({
            "client_id": "888-shared.apps.googleusercontent.com",
            "client_secret": "GOCSPX-shared-secret-xyz",
        })
        started = tc.start_gmail_oauth(
            {"scopes_mode": "workspace_full", "allow_send": True, "allow_workspace_write": True},
            redirect_uri="https://softwarefactory.mexxai.com/api/tools/gmail/oauth/callback",
        )
        self.assertTrue(started["ok"])
        self.assertIn("spreadsheets", started["auth_url"])
        self.assertIn("calendar", started["auth_url"])

        with mock.patch.object(
            tc,
            "_http_post_form_json",
            return_value=(True, {
                "access_token": "ya29.shared-access-tok",
                "refresh_token": "1//shared-refresh-tok",
                "expires_in": 3600,
                "scope": " ".join(tc.GOOGLE_ALL_OAUTH_SCOPES_FULL),
            }, ""),
        ), mock.patch.object(
            tc,
            "_http_get_bearer_json",
            side_effect=[
                (True, {"email": "paduc@example.com", "name": "Paduc"}, ""),
                (True, {"emailAddress": "paduc@example.com", "messagesTotal": 12}, ""),
            ],
        ):
            done = tc.complete_gmail_oauth_callback(state=started["state"], code="abc")
        self.assertTrue(done["ok"])
        self.assertTrue(done["workspace_scopes_granted"])
        self.assertTrue(done["allow_workspace_write"])
        self.assertTrue(done["rclone_exported"])
        auto_rc = (self.fake_wd / "Environments/rclone/rclone.conf").read_text(encoding="utf-8")
        self.assertIn("[gdrive]", auto_rc)

        # Export rclone.conf on fake WD_BLACK (preserving another remote)
        rclone_path = self.fake_wd / "Environments/rclone/rclone.conf"
        rclone_path.parent.mkdir(parents=True, exist_ok=True)
        rclone_path.write_text("[other]\ntype = local\n", encoding="utf-8")

        exp = tc.export_rclone_google_oauth_config({"remote_name": "gdrive"})
        self.assertTrue(exp["ok"], exp)
        self.assertEqual(stat.S_IMODE(os.stat(rclone_path).st_mode), 0o600)
        txt = rclone_path.read_text(encoding="utf-8")
        self.assertIn("[other]", txt)
        self.assertIn("[gdrive]", txt)
        self.assertIn("1//shared-refresh-tok", txt)
        self.assertIn("scope = drive", txt)

    def test_04_broker_auth_host_origin_readonly_scoping_and_bridge(self) -> None:
        port = _pick_free_broker_port()
        if port is None:
            self.skipTest("No free broker port")
        self._seed_workspace_oauth(allow_write=True)
        tc.save_connector_config({
            "connector_id": "cloudflare",
            "enabled": True,
            "scope": "projects",
            "projects": ["feedcontrolbot"],
            "bound_adapters": ["codex_local"],
            "env_overrides": {"CLOUDFLARE_API_TOKEN": "cf_scoped_secret_987654", "CLOUDFLARE_ACCOUNT_ID": "acc_1"},  # gitleaks:allow
        })

        broker = mcp_broker.LocalMcpBroker(port=port)
        broker.start()
        try:
            st, h = _http_json(f"http://127.0.0.1:{port}/health")
            self.assertEqual(st, 200)
            self.assertTrue(h["ok"])

            # Missing token -> 401
            st, _ = _http_json(broker.url, method="POST", body={"jsonrpc": "2.0", "id": 1, "method": "ping"})
            self.assertEqual(st, 401)

            ro_tok = broker.issue_token(adapter_id="codex_local", project_slug="onlydict", readonly=True, ttl_seconds=60)
            rw_tok = broker.issue_token(adapter_id="codex_local", project_slug="feedcontrolbot", readonly=False, ttl_seconds=60)

            # Cross-origin browser request -> 403
            st, _ = _http_json(
                broker.url, method="POST",
                headers={"Authorization": f"Bearer {ro_tok}", "Origin": "https://evil.example"},
                body={"jsonrpc": "2.0", "id": 1, "method": "ping"},
            )
            self.assertEqual(st, 403)

            # DNS rebinding Host -> 421
            st, _ = _http_json(
                broker.url, method="POST",
                headers={"Authorization": f"Bearer {ro_tok}", "Host": "evil.example"},
                body={"jsonrpc": "2.0", "id": 1, "method": "ping"},
            )
            self.assertEqual(st, 421)

            # Readonly token hides and blocks write tools
            st, listed = _http_json(
                broker.url, method="POST",
                headers={"Authorization": f"Bearer {ro_tok}"},
                body={"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            )
            self.assertEqual(st, 200)
            ro_names = {t["name"] for t in listed["result"]["tools"]}
            self.assertIn("sf_broker_status", ro_names)
            self.assertIn("gws_drive_list", ro_names)
            self.assertNotIn("gws_docs_create", ro_names)
            self.assertNotIn("gmail_send_email", ro_names)

            st, blocked = _http_json(
                broker.url, method="POST",
                headers={"Authorization": f"Bearer {ro_tok}"},
                body={"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "gws_docs_create", "arguments": {"title": "No"}}},
            )
            self.assertEqual(st, 200)
            self.assertTrue(blocked["result"]["isError"])

            # Cloudflare scoping: onlydict cannot use feedcontrolbot's token
            st, cf_denied = _http_json(
                broker.url, method="POST",
                headers={"Authorization": f"Bearer {ro_tok}"},
                body={"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "sf_cloudflare_whoami"}},
            )
            self.assertTrue(cf_denied["result"]["isError"])
            self.assertNotIn("cf_scoped_secret_987654", json.dumps(cf_denied))

            # Cloudflare scoping: feedcontrolbot succeeds & never leaks token
            fake_cf = mock.MagicMock()
            fake_cf.__enter__.return_value = fake_cf
            fake_cf.read.return_value = json.dumps({"success": True, "result": {"id": "tid1", "status": "active"}}).encode()
            with mock.patch.object(mcp_broker._DIRECT_OPENER, "open", return_value=fake_cf):
                st, cf_ok = _http_json(
                    broker.url, method="POST",
                    headers={"Authorization": f"Bearer {rw_tok}"},
                    body={"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "sf_cloudflare_whoami"}},
                )
            self.assertFalse(cf_ok["result"]["isError"])
            self.assertNotIn("cf_scoped_secret_987654", json.dumps(cf_ok))

            # http_agent_tools integration (off by default, works when enabled, redacts token)
            self.assertNotIn("sf_tools_list", {t["name"] for t in http_agent_tools.get_allowed_tool_specs()})
            self.assertIn("sf_tools_list", {t["name"] for t in http_agent_tools.get_allowed_tool_specs(broker_enabled=True)})
            ok_h, out_h, _ = http_agent_tools.execute_workspace_tool(
                "sf_tool_call",
                {"tool_name": "sf_broker_status", "arguments": {}},
                cwd=self.root,
                broker_url=broker.url,
                broker_token=ro_tok,
            )
            self.assertTrue(ok_h, out_h)
            self.assertNotIn(ro_tok, out_h)
            self.assertNotIn("1//valid-test-refresh-token-654321", out_h)

            # Stdio bridge proxies initialize + tools/list
            bridge = SF_ROOT / "dashboard" / "mcp_servers" / "mcp_broker_bridge.py"
            b_env = {**os.environ, "SF_MCP_BROKER_URL": broker.url, "SF_MCP_BROKER_TOKEN": ro_tok}
            proc = subprocess.run(
                [sys.executable, str(bridge)],
                input=json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}) + "\n",
                capture_output=True, text=True, timeout=5.0, env=b_env,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            init_resp = json.loads(proc.stdout.strip())
            self.assertEqual(init_resp["result"]["serverInfo"]["name"], "software-factory-tool-broker")

            # Bridge rejects non-loopback URL
            bad_proc = subprocess.run(
                [sys.executable, str(bridge)],
                input="", capture_output=True, text=True, timeout=5.0,
                env={**os.environ, "SF_MCP_BROKER_URL": "https://evil.example/mcp", "SF_MCP_BROKER_TOKEN": ro_tok},
            )
            self.assertNotEqual(bad_proc.returncode, 0)

            # Revoked token -> 401
            broker.revoke_token(ro_tok)
            st, _ = _http_json(
                broker.url, method="POST",
                headers={"Authorization": f"Bearer {ro_tok}"},
                body={"jsonrpc": "2.0", "id": 6, "method": "ping"},
            )
            self.assertEqual(st, 401)
        finally:
            broker.stop()

    def test_05_honest_probes_anti_list_and_broker_sync(self) -> None:
        # Seed Antigravity plugins only (no CLI auth, no local OAuth)
        for pname in ("cloudflare", "gdrive", "gdocs", "gsheets", "gcalendar"):
            (self.fake_home / f".gemini/config/plugins/{pname}").mkdir(parents=True, exist_ok=True)
        # Seed Codex supabase MCP — must NOT auto-enable because anti_list=True
        codex_toml = self.fake_home / ".codex/config.toml"
        codex_toml.parent.mkdir(parents=True, exist_ok=True)
        codex_toml.write_text('[mcp_servers.supabase]\nurl = "https://mcp.supabase.com/mcp"\n', encoding="utf-8")

        listing = tc.list_connectors(force_refresh=True)
        by_id = {c["id"]: c for c in listing["connectors"]}
        self.assertFalse(by_id["supabase"]["enabled"])
        self.assertTrue(by_id["supabase"]["anti_list"])
        self.assertIn("gcalendar", by_id["google_workspace"]["agent_bindings"]["agy_local"]["plugin_names"])

        # Cloudflare probe with 401 MCP and no CLI must warn (not false-green)
        with mock.patch.object(tc, "_probe_http_mcp", return_value=("warn", "HTTP 401", "")), \
             mock.patch("shutil.which", return_value=None):
            cf_res = tc.test_connector({"connector_id": "cloudflare", "live_probe": True})
        self.assertEqual(cf_res["result"]["status"], "warn")

        # Cloudflare with global token emits cf_scope_warn
        tc.save_connector_config({
            "connector_id": "cloudflare",
            "enabled": True,
            "scope": "global",
            "env_overrides": {"CLOUDFLARE_API_TOKEN": "cf_tok_global_123456"},  # gitleaks:allow
        })
        with mock.patch.object(tc, "_probe_http_mcp", return_value=("warn", "HTTP 401", "")), \
             mock.patch("shutil.which", return_value=None):
            cf_g = tc.test_connector({"connector_id": "cloudflare", "live_probe": False})
        codes = {c["code"] for c in cf_g["result"]["checks"]}
        self.assertIn("cf_scope_warn", codes)

        # Google Workspace & Drive with only AGY plugins must warn (not false-green)
        gws_res = tc.test_connector({"connector_id": "google_workspace", "live_probe": False})
        self.assertEqual(gws_res["result"]["status"], "warn")
        real_which = tc.shutil.which
        def _no_drive_cli(name, path=None):
            if name in ("rclone", "gdrive"):
                return None
            return real_which(name, path=path)
        with mock.patch("shutil.which", side_effect=_no_drive_cli):
            gd_res = tc.test_connector({"connector_id": "google_drive", "live_probe": False})
        self.assertEqual(gd_res["result"]["status"], "warn")

        # Sync sf_tool_broker to Codex TOML & AGY JSON (zero secrets)
        r_cx = tc.sync_connector_to_agent({"connector_id": "sf_tool_broker", "target_agent": "codex_local", "action": "add"})
        self.assertTrue(r_cx["ok"], r_cx)
        parsed = tomllib.loads(codex_toml.read_text(encoding="utf-8"))
        self.assertEqual(parsed["mcp_servers"]["sf-tool-broker"]["url"], "http://127.0.0.1:3459/mcp")
        self.assertEqual(parsed["mcp_servers"]["sf-tool-broker"]["bearer_token_env_var"], "SF_MCP_BROKER_TOKEN")

        agy_config = self.fake_home / ".gemini/config/mcp_config.json"
        agy_config.parent.mkdir(parents=True, exist_ok=True)
        external = self.fake_wd / "Environments/antigravity/mcp_config.json"
        external.parent.mkdir(parents=True)
        external.write_text('{"mcpServers":{"existing":{}}}', encoding="utf-8")
        agy_config.symlink_to(external)
        r_agy = tc.sync_connector_to_agent({"connector_id": "sf_tool_broker", "target_agent": "agy_local", "action": "add"})
        self.assertTrue(r_agy["ok"], r_agy)
        self.assertTrue(agy_config.is_symlink())
        agy_cfg = json.loads(external.read_text(encoding="utf-8"))
        self.assertIn("existing", agy_cfg["mcpServers"])
        self.assertIn("mcp_broker_bridge.py", agy_cfg["mcpServers"]["sf-tool-broker"]["args"][0])


if __name__ == "__main__":
    unittest.main()
