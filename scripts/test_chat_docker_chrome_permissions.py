#!/usr/bin/env python3
"""Regression tests for Chat Auto/Turbo Docker & Chrome permissions across AGY, Codex, and 9Router."""

from __future__ import annotations

import json
import os
import socket
import sys
import tempfile
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

SF_ROOT = Path(__file__).resolve().parent.parent
for _p in (str(SF_ROOT / "dashboard"), str(SF_ROOT / "dashboard" / "mcp_servers"), str(SF_ROOT / "scripts")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import chrome_profiles  # noqa: E402
import cli_adapters  # noqa: E402
import tool_connectors as tc  # noqa: E402
from adapters import http_agent_tools, http_provider  # noqa: E402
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


def _http_json(url: str, *, method: str = "POST", headers: dict[str, str] | None = None, body: dict | None = None) -> tuple[int, dict]:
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
        return exc.code, json.loads(raw) if raw.strip() else {}


class TestChatDockerChromePermissions(unittest.TestCase):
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
        ]
        for p in self._patches:
            p.start()
        tc.invalidate_connectors_cache()

    def tearDown(self) -> None:
        for p in reversed(self._patches):
            p.stop()
        self._tmp.cleanup()

    def test_01_seatbelt_chrome_cdp_and_docker_policy_boundaries(self) -> None:
        args = dict(adapter_id="codex_local", execution_cwd=SF_ROOT, run_scratch_dir=str(self.root))
        default_prof = sandbox.build_sbpl_profile(**args, readonly_workspace=False)
        self.assertIn('(remote tcp "*:9222")', default_prof)
        self.assertNotIn('(allow network-outbound (remote tcp "localhost:9222"))', default_prof)

        # Writable Turbo profile with broker and Docker socket, no raw CDP.
        prof = sandbox.build_sbpl_profile(
            **args,
            readonly_workspace=False,
            allow_docker_socket=True,
            broker_port=3459,
        )
        self.assertIn('(allow network-outbound (remote tcp "localhost:3459"))', prof)
        self.assertNotIn('(allow network-outbound (remote tcp "localhost:9222"))', prof)
        self.assertNotIn('(allow network-outbound (remote tcp "localhost:9226"))', prof)
        self.assertIn('(allow network-outbound\n    (literal "/var/run/docker.sock")', prof)
        # Dashboard port, 9Router port, secrets, and Chrome profile dirs stay denied!
        self.assertNotIn('localhost:3456', prof)
        self.assertNotIn('localhost:20128', prof)
        self.assertIn("shared/chrome-profiles", prof)
        self.assertIn("shared/credentials", prof)

        # Reject invalid ports, booleans, read-only workspace, deny_all, or verify_port combo
        for bad in ([9219], [9222], [9226], [9224], [9240], [3456], ["9222"], [True], [9222.0], "9222"):
            with self.subTest(bad=bad), self.assertRaises(sandbox.SandboxGateError):
                sandbox.build_sbpl_profile(**args, readonly_workspace=False, chrome_cdp_ports=bad)  # type: ignore[arg-type]
        with self.assertRaises(sandbox.SandboxGateError):
            sandbox.build_sbpl_profile(**args, readonly_workspace=True, chrome_cdp_ports=[9222])
        with self.assertRaises(sandbox.SandboxGateError):
            sandbox.build_sbpl_profile(**args, readonly_workspace=False, network_policy="deny_all", chrome_cdp_ports=[9222])
        with self.assertRaises(sandbox.SandboxGateError):
            sandbox.build_sbpl_profile(**args, readonly_workspace=True, allow_docker_socket=True)

    def test_02_broker_docker_and_chrome_readonly_vs_auto_turbo_and_9router_bridge(self) -> None:
        port = _pick_free_broker_port()
        if port is None:
            self.skipTest("No free broker port")
        tc.save_connector_config({"connector_id": "docker", "enabled": True})
        tc.save_connector_config({"connector_id": "chrome_devtools_mcp", "enabled": True})

        fake_mgr = mock.Mock()
        fake_mgr.effective_project_policy.return_value = {"access": "agent_allowed", "auto_start": True}
        fake_mgr.get_policy.return_value = {"factory_full_access": True}
        fake_mgr.status.return_value = {
            "installed": True,
            "running": True,
            "daemon_ready": True,
            "server_version": "29.5.3",
            "running_containers": 1,
            "total_containers": 2,
            "ram_mb": 900,
            "storage": {"wd_black_mounted": True, "on_wd_black": True},
            "active_leases": [],
            "policy": {"factory_full_access": True},
        }
        fake_mgr.start.return_value = {"ok": True, "already_running": False, "message": "Started", "status": {"daemon_ready": True, "running_containers": 0}}
        fake_mgr.stop.return_value = {"ok": True, "already_stopped": False, "message": "Stopped"}

        fake_chrome_tools = [
            {"name": "chrome_list_pages", "description": "[Chrome shared] list pages", "inputSchema": {"type": "object", "properties": {}}},
            {"name": "chrome_navigate_page", "description": "[Chrome shared] navigate", "inputSchema": {"type": "object", "properties": {}}},
        ]

        broker = mcp_broker.LocalMcpBroker(port=port)
        broker.start()
        try:
            ro_tok = broker.issue_token(adapter_id="custom_api_9router", project_slug="onlydict", readonly=True, ttl_seconds=60)
            rw_9r_tok = broker.issue_token(adapter_id="custom_api_9router", project_slug="onlydict", readonly=False, ttl_seconds=60)
            rw_agy_tok = broker.issue_token(adapter_id="agy_local", project_slug="onlydict", readonly=False, ttl_seconds=60)

            with (
                mock.patch.object(mcp_broker, "_get_docker_manager", return_value=fake_mgr),
                mock.patch.object(mcp_broker, "_lookup_project_docker_policy_raw", return_value=None),
                mock.patch.object(broker._chrome_bridge, "list_tools", return_value=fake_chrome_tools),
                mock.patch.object(broker._chrome_bridge, "call_tool", return_value={"ok": True, "tool": "list_pages", "output": "1: https://example.com"}) as mock_bridge_call,
                mock.patch.object(chrome_profiles, "open_profile", return_value={"ok": True, "profile": "shared", "debug_port": 9222, "url": "https://example.com", "already_running": True}),
                mock.patch.object(chrome_profiles, "close_profile", return_value={"ok": True, "profile": "shared", "method": "cdp_browser_close", "graceful": True}),
                mock.patch.object(chrome_profiles, "parse_chrome_profiles_manifest", return_value={"default_profile": "shared", "profiles": {"shared": {"debug_port": 9222, "keychain_mode": "mock"}}}),
                mock.patch.object(chrome_profiles, "list_profiles", return_value=[{"name": "shared", "scope": "shared", "security_zone": "automation", "debug_port": 9222, "running": True, "cdp_active": True, "active_leases": 0, "initialized": True, "valid_structure": True, "warnings": [], "issues": []}]),
            ):
                # 1) Readonly token sees only status tools; start/stop/open/close/chrome_* hidden & blocked
                st, ro_list = _http_json(broker.url, headers={"Authorization": f"Bearer {ro_tok}"}, body={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
                self.assertEqual(st, 200)
                ro_names = {t["name"] for t in ro_list["result"]["tools"]}
                self.assertIn("sf_docker_status", ro_names)
                self.assertIn("sf_chrome_status", ro_names)
                for write_tool in ("sf_docker_start", "sf_docker_stop", "sf_chrome_open", "sf_chrome_close", "chrome_list_pages"):
                    self.assertNotIn(write_tool, ro_names)
                    st_b, blocked = _http_json(
                        broker.url,
                        headers={"Authorization": f"Bearer {ro_tok}"},
                        body={"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": write_tool, "arguments": {}}},
                    )
                    self.assertEqual(st_b, 200)
                    self.assertTrue(blocked["result"]["isError"])

                # 2) 9Router auto/turbo token sees Docker + Chrome lifecycle + bridged chrome_* DevTools tools!
                st, rw_list = _http_json(broker.url, headers={"Authorization": f"Bearer {rw_9r_tok}"}, body={"jsonrpc": "2.0", "id": 3, "method": "tools/list"})
                self.assertEqual(st, 200)
                rw_names = {t["name"] for t in rw_list["result"]["tools"]}
                for expected in ("sf_docker_status", "sf_docker_start", "sf_docker_stop", "sf_chrome_status", "sf_chrome_open", "chrome_list_pages", "chrome_navigate_page"):
                    self.assertIn(expected, rw_names)

                self.assertNotIn("sf_chrome_close", rw_names)

                # CLI cannot bypass the broker via the user's native DevTools config.
                native = self.fake_home / ".codex" / "config.toml"
                native.parent.mkdir(exist_ok=True)
                native.write_text("[mcp_servers.chrome-devtools]\nenabled=true\n")
                rw_codex_tok = broker.issue_token(adapter_id="codex_local", project_slug="onlydict",
                                                   readonly=False, execution_mode="turbo")
                for cli_token in (rw_agy_tok, rw_codex_tok):
                    st, cli_list = _http_json(broker.url, headers={"Authorization": f"Bearer {cli_token}"},
                                              body={"jsonrpc": "2.0", "id": 4, "method": "tools/list"})
                    self.assertEqual(st, 200)
                    cli_names = {t["name"] for t in cli_list["result"]["tools"]}
                    self.assertIn("sf_docker_start", cli_names)
                    self.assertIn("sf_chrome_open", cli_names)
                    self.assertIn("chrome_list_pages", cli_names)

                # 4) 9Router can invoke sf_docker_start, sf_chrome_open, and chrome_list_pages via http_agent_tools!
                ok_d, out_d, _ = http_agent_tools.execute_workspace_tool(
                    "sf_tool_call",
                    {"tool_name": "sf_docker_start", "arguments": {"reason": "test"}},
                    cwd=self.root,
                    execution_mode="auto",
                    broker_url=broker.url,
                    broker_token=rw_9r_tok,
                )
                self.assertTrue(ok_d, out_d)
                self.assertIn("Started", out_d)

                ok_c, out_c, _ = http_agent_tools.execute_workspace_tool(
                    "sf_tool_call",
                    {"tool_name": "sf_chrome_open", "arguments": {"profile": "shared"}},
                    cwd=self.root,
                    execution_mode="auto",
                    broker_url=broker.url,
                    broker_token=rw_9r_tok,
                )
                self.assertTrue(ok_c, out_c)
                self.assertIn("9222", out_c)

                ok_p, out_p, _ = http_agent_tools.execute_workspace_tool(
                    "sf_tool_call",
                    {"tool_name": "chrome_list_pages", "arguments": {}},
                    cwd=self.root,
                    execution_mode="auto",
                    broker_url=broker.url,
                    broker_token=rw_9r_tok,
                )
                self.assertTrue(ok_p, out_p)
                self.assertIn("https://example.com", out_p)
                mock_bridge_call.assert_called_once()

                # 4b) sf_tools_list supports filter & never outputs truncated JSON
                ok_fl, out_fl, _ = http_agent_tools.execute_workspace_tool(
                    "sf_tools_list",
                    {"filter": "chrome_navigate"},
                    cwd=self.root,
                    execution_mode="auto",
                    broker_url=broker.url,
                    broker_token=rw_9r_tok,
                )
                self.assertTrue(ok_fl, out_fl)
                fl_obj = json.loads(out_fl)
                self.assertEqual(fl_obj["count"], 1)
                self.assertEqual(fl_obj["tools"][0]["name"], "chrome_navigate_page")

                # 5) Docker policy denial when project is verify_only
                fake_mgr.effective_project_policy.return_value = {"access": "verify_only", "auto_start": False}
                ok_den, out_den, _ = http_agent_tools.execute_workspace_tool(
                    "sf_tool_call",
                    {"tool_name": "sf_docker_start", "arguments": {}},
                    cwd=self.root,
                    execution_mode="auto",
                    broker_url=broker.url,
                    broker_token=rw_9r_tok,
                )
                self.assertFalse(ok_den)
                self.assertIn("verify_only", out_den)
        finally:
            broker.stop()

    def test_03_chrome_bridge_blocks_host_file_exfil_and_confines_file_path(self) -> None:
        bridge = mcp_broker._ChromeDevToolsBridge()
        # upload_file, take_heapsnapshot, screencast_* are hard-blocked
        for blocked in ("chrome_upload_file", "chrome_take_heapsnapshot", "chrome_screencast_start"):
            res = bridge.call_tool({}, blocked, {"filePath": "/Users/sever/.ssh/id_ed25519"})
            self.assertFalse(res["ok"])
            self.assertIn("bị chặn", res["error"])

        # filePath traversal is rewritten strictly inside WD_BLACK/System/Temp/sf-chrome-artifacts
        safe_path = mcp_broker._sanitize_chrome_artifact_path("../../.ssh/id_ed25519", default_ext=".png")
        self.assertTrue(str(safe_path).startswith(str((Path(os.environ.get("SF_STORAGE_VOLUME", "/Volumes/WD_BLACK")) / "System" / "Temp" / "sf-chrome-artifacts").resolve())))
        self.assertNotIn("..", safe_path.parts)

    def test_04_agy_auto_grants_docker_and_chrome_without_system_bypass(self) -> None:
        broker = mock.Mock()
        broker.list_tools_for_caller.side_effect = lambda caller: (
            [{"name": "sf_broker_status"}, {"name": "sf_docker_status"}, {"name": "sf_chrome_status"}]
            + ([] if caller.get("readonly", True) else [
                {"name": "chrome_list_pages"}, {"name": "chrome_navigate_page"},
                {"name": "sf_docker_start"}, {"name": "sf_docker_stop"}, {"name": "sf_chrome_open"},
            ])
        )

        cmd_auto = cli_adapters.build_command("agy_local", "agy", "run", execution_mode="auto")
        cli_adapters._agy_chat_broker_permissions(
            cmd_auto, broker, "onlydict", "auto", allow_docker_lifecycle=True, allow_chrome=True
        )
        rules = json.loads(cmd_auto[cmd_auto.index("--settings") + 1])["permissions"]["allow"]
        self.assertNotIn("command(docker)", rules)
        self.assertIn("mcp(sf-tool-broker/sf_docker_start)", rules)
        self.assertIn("mcp(sf-tool-broker/sf_docker_stop)", rules)
        self.assertIn("mcp(sf-tool-broker/sf_chrome_open)", rules)
        self.assertNotIn("mcp(sf-tool-broker/sf_chrome_close)", rules)
        self.assertIn("mcp(sf-tool-broker/chrome_list_pages)", rules)
        self.assertNotIn("mcp(chrome-devtools-shared/list_pages)", rules)
        self.assertIn("mcp(sf-tool-broker/chrome_navigate_page)", rules)
        # Blocked tools and system/mail write tools are NOT auto-approved in Auto mode
        self.assertNotIn("mcp(chrome-devtools-shared/upload_file)", rules)
        self.assertNotIn("mcp(sf-tool-broker/gmail_send_email)", rules)
        self.assertNotIn("--dangerously-skip-permissions", cmd_auto)

        # Review mode ignores allow_docker/allow_chrome completely
        cmd_rev = cli_adapters.build_command("agy_local", "agy", "audit", execution_mode="review")
        cli_adapters._agy_chat_broker_permissions(
            cmd_rev, broker, "onlydict", "review", allow_docker_lifecycle=True, allow_chrome=True
        )
        rev_rules = json.loads(cmd_rev[cmd_rev.index("--settings") + 1])["permissions"]["allow"]
        self.assertNotIn("command(docker)", rev_rules)
        self.assertNotIn("mcp(sf-tool-broker/sf_docker_start)", rev_rules)
        self.assertNotIn("mcp(chrome-devtools-shared/list_pages)", rev_rules)
        self.assertNotIn("mcp(sf-tool-broker/chrome_list_pages)", rev_rules)

    def test_05_http_agent_system_rules_auto_keeps_system_blocks_while_allowing_docker_chrome(self) -> None:
        # Auto mode still blocks system/destructive commands while advertising Docker & Chrome
        ok_sudo, msg_sudo, _ = http_agent_tools.execute_workspace_tool(
            "run_command", {"command": "sudo ls"}, cwd=self.root, execution_mode="auto", allow_docker_socket=True
        )
        self.assertFalse(ok_sudo)
        self.assertIn("Turbo", msg_sudo)

        instr_auto = http_agent_tools.build_tool_system_instruction(
            self.root,
            readonly=False,
            execution_mode="auto",
            broker_enabled=True,
            allow_docker_socket=True,
            allow_chrome_mcp=True,
        )
        self.assertNotIn("Docker Engine is ENABLED", instr_auto)
        self.assertIn("sf_docker_start", instr_auto)
        self.assertIn("sf_chrome_open", instr_auto)
        self.assertIn("chrome_list_pages", instr_auto)
        self.assertIn("Turbo-only", instr_auto)

        instr_rev = http_agent_tools.build_tool_system_instruction(
            self.root,
            readonly=True,
            execution_mode="review",
            broker_enabled=True,
            allow_docker_socket=True,
            allow_chrome_mcp=True,
        )
        self.assertNotIn("Docker Engine is ENABLED", instr_rev)
        self.assertIn("read-only", instr_rev.lower())

        # Progress chip labels for Broker Docker & Chrome calls
        lbl_dk, _ = http_agent_tools.format_tool_progress_labels("sf_tool_call", {"tool_name": "sf_docker_start"}, state="running")
        lbl_ch, _ = http_agent_tools.format_tool_progress_labels("sf_tool_call", {"tool_name": "chrome_navigate_page"}, state="done")
        self.assertIn("Docker", lbl_dk)
        self.assertIn("Chrome", lbl_ch)

    def test_06_http_raw_docker_requires_turbo_and_chrome_requires_bridge(self) -> None:
        captured: dict = {}

        def _fake_wrap(cmd, **kwargs):
            captured.update(kwargs)
            return ["/bin/sh", "-c", "echo ok"], Path(self.root / "fake.sb")

        with mock.patch("control_plane.sandbox.wrap_cmd_in_seatbelt", side_effect=_fake_wrap):
            ok, out, _ = http_agent_tools.execute_workspace_tool(
                "run_command",
                {"command": "docker ps"},
                cwd=self.root,
                execution_mode="auto",
                allow_docker_socket=True,
                chrome_cdp_ports=[9222],
            )
        self.assertTrue(ok, out)
        self.assertFalse(captured["allow_docker_socket"])
        self.assertIsNone(captured["chrome_cdp_ports"])
        with mock.patch("control_plane.sandbox.wrap_cmd_in_seatbelt", side_effect=_fake_wrap):
            ok, out, _ = http_agent_tools.execute_workspace_tool(
                "run_command", {"command": "docker ps"}, cwd=self.root,
                execution_mode="turbo", allow_docker_socket=True, chrome_cdp_ports=[9222],
            )
        self.assertTrue(ok, out)
        self.assertTrue(captured["allow_docker_socket"])
        self.assertIsNone(captured["chrome_cdp_ports"])

    def test_bridge_routes_and_cleans_only_the_current_sessions_pages(self):
        broker = mcp_broker.LocalMcpBroker()
        bridge = broker._chrome_bridge
        token = broker.issue_token(adapter_id="custom_api_9router", readonly=False)
        context = broker.verify_token(token)["chrome_context"]
        response = {"result": {
            "structuredContent": {"pages": [
                {"id": 1, "url": "unrelated"},
                {"id": 2, "url": "other-project", "isolatedContext": "other"},
                {"id": 3, "url": "https://example.com", "isolatedContext": context},
            ]},
            "content": [{"type": "text", "text": "unrelated other-project"}],
        }}
        with (mock.patch.object(bridge, "_ensure_cdp_running", return_value=False),
              mock.patch.object(bridge, "_ensure_started_locked"),
              mock.patch.object(bridge, "_proc", mock.Mock()),
              mock.patch.object(bridge, "_rpc_locked", return_value=response) as rpc):
            def call(name, **args):
                return bridge.call_tool({}, "chrome_" + name, args, context=context)
            self.assertFalse(call("new_page", url="file:///tmp")["ok"])
            self.assertFalse(call("new_page", url="http://127.0.0.1:9222/json")["ok"])
            self.assertFalse(call("navigate_page", pageId=3, initScript="script")["ok"])
            self.assertFalse(call("click", uid="1")["ok"])
            rpc.assert_not_called()
            result = call("new_page", url="https://example.com", isolatedContext="other")
            self.assertTrue(result["ok"], result)
            self.assertEqual(rpc.call_args.args[1]["arguments"]["isolatedContext"], context)
            self.assertNotIn("unrelated", result["output"])
            self.assertNotIn("other-project", result["output"])
            self.assertEqual(json.loads(result["output"])["pages"][0]["id"], 3)
            for page in (1, 2):
                self.assertFalse(call("close_page", pageId=page)["ok"])
                self.assertEqual(rpc.call_args.args[1]["name"], "list_pages")
            self.assertTrue(call("take_snapshot", pageId=3)["ok"])
            rpc.reset_mock()
            broker.revoke_token(token)
            self.assertEqual(rpc.call_count, 2)
            self.assertEqual(rpc.call_args.args[1], {"name": "close_page", "arguments": {"pageId": 3}})

    def test_token_revocation_expiry_and_shutdown_clean_up_once(self):
        broker = mcp_broker.LocalMcpBroker()
        bridge = broker._chrome_bridge
        tokens = [broker.issue_token(adapter_id="codex_local", readonly=False,
                                     execution_mode="turbo", ttl_seconds=ttl) for ttl in (60, 10, 3600)]
        first, expired, live = (broker.verify_token(token) for token in tokens)
        with (mock.patch.object(bridge, "release_context") as release,
              mock.patch.object(bridge, "_ensure_cdp_running") as launch):
            broker.revoke_token(tokens[0])
            broker.revoke_token(tokens[0])
            self.assertIsNone(broker.verify_token(tokens[0]))
            broker._prune_tokens(expired["expires_at"] + 1)
            self.assertIsNone(broker.verify_token(tokens[1]))
            self.assertIsNotNone(broker.verify_token(tokens[2]))
            broker.stop()
            self.assertEqual(release.call_args_list, [
                mock.call(c["chrome_context"]) for c in (first, expired, live)
            ])
            # An HTTP request may have authenticated immediately before revocation.
            for caller in (first, expired, live):
                self.assertTrue(caller["revoked"].is_set())
                call = {"id": 2, "method": "tools/call", "params": {"name": "chrome_new_page"}}
                self.assertTrue(broker.handle_jsonrpc(call, caller)["result"]["isError"])
                self.assertFalse(bridge.call_tool({}, "chrome_new_page", {"url": "about:blank"},
                                                context=caller["chrome_context"], revoked=caller["revoked"])["ok"])
            launch.assert_not_called()

    def test_drive_only_cannot_access_other_workspace_tools(self):
        broker = mcp_broker.LocalMcpBroker()
        caller = {"adapter_id": "custom_api_9router", "readonly": False, "execution_mode": "turbo"}
        cfg = {"connectors": {"google_drive": {"enabled": True}}}
        with (mock.patch.object(tc, "_load_config", return_value=cfg),
              mock.patch.dict(mcp_broker.google_workspace_mcp.TOOL_HANDLERS, {"gws_docs_create": mock.Mock()})):
            names = {tool["name"] for tool in broker.list_tools_for_caller(caller)}
            self.assertIn("gws_drive_list", names)
            self.assertNotIn("gws_docs_create", names)
            self.assertNotIn("gws_calendar_list_events", names)
            req = {"id": 1, "method": "tools/call", "params": {"name": "gws_docs_create"}}
            self.assertTrue(broker.handle_jsonrpc(req, caller)["result"]["isError"])
            mcp_broker.google_workspace_mcp.TOOL_HANDLERS["gws_docs_create"].assert_not_called()

    def test_host_permissions_fail_closed_and_bind_to_mode(self):
        cfg = {"connectors": {name: {"enabled": True, "bound_adapters": ["agy_local"]}
                              for name in ("docker", "chrome_devtools_mcp")}}
        mgr = mock.Mock()
        mgr.effective_project_policy.return_value = {"access": "agent_allowed"}
        manifest = {"profiles": {"shared": {"keychain_mode": "mock", "debug_port": 9222},
                                 "web-qa": {"debug_port": 9226}}}
        with (mock.patch.object(tc, "_load_config", return_value=cfg),
              mock.patch.object(mcp_broker, "_get_docker_manager", return_value=mgr),
              mock.patch.object(chrome_profiles, "parse_chrome_profiles_manifest", return_value=manifest)):
            resolve = mcp_broker.resolve_chat_host_capabilities
            for mode in ("review", "plan", "unknown", ""):
                caps = resolve("agy_local", "factory", execution_mode=mode)
                self.assertFalse(caps["allow_docker_lifecycle"])
                self.assertFalse(caps["allow_docker_socket"])
                self.assertFalse(caps["chrome_cdp_ports"])
            auto = resolve("agy_local", "factory")
            self.assertTrue(auto["allow_docker_lifecycle"])
            self.assertFalse(auto["allow_docker_socket"])
            self.assertTrue(auto["allow_chrome_mcp"])
            self.assertEqual(auto["chrome_cdp_ports"], [])
            self.assertEqual(resolve("agy_local", "factory", execution_mode="turbo")["chrome_cdp_ports"], [])
            self.assertTrue(resolve("agy_local", "factory", execution_mode="turbo")["allow_docker_socket"])
            self.assertFalse(resolve("", "factory", execution_mode="turbo")["allow_docker_socket"])
            with mock.patch.dict(os.environ, {"SF_DB_PATH": str(self.root / "missing.db")}):
                self.assertFalse(resolve("agy_local", "project", execution_mode="turbo")["allow_docker_socket"])
            manifest["profiles"]["shared"]["debug_port"] = 9226
            self.assertFalse(resolve("agy_local", "factory")["allow_chrome_mcp"])

    def test_direct_broker_calls_cannot_override_lifecycle_or_mail_permissions(self):
        broker = mcp_broker.LocalMcpBroker()
        cfg = {"connectors": {name: {"enabled": True} for name in ("docker", "chrome_devtools_mcp", "gmail_mcp")}}
        mgr = mock.Mock()
        mgr.effective_project_policy.return_value = {"access": "agent_allowed"}
        token = broker.issue_token(adapter_id="custom_api_9router", project_slug="factory", readonly=False)
        caller = broker.verify_token(token)
        with (mock.patch.object(tc, "_load_config", return_value=cfg),
              mock.patch.object(mcp_broker, "_get_docker_manager", return_value=mgr),
              mock.patch.object(chrome_profiles, "open_profile") as open_profile,
              mock.patch.object(chrome_profiles, "close_profile") as close_profile,
              mock.patch.object(broker._chrome_bridge, "list_tools", return_value=[]),
              mock.patch.object(broker._chrome_bridge, "call_tool") as call_tool,
              mock.patch.dict(mcp_broker.gmail_mcp.TOOL_HANDLERS, {"gmail_send_email": mock.Mock()})):
            self.assertNotIn("gmail_send_email", {t["name"] for t in broker.list_tools_for_caller(caller)})
            for name, args in (
                ("sf_docker_stop", {"force": "false"}), ("sf_docker_stop", {"stop_containers": True}),
                ("sf_chrome_close", {}), ("sf_chrome_open", {"profile": "web-qa"}),
                ("chrome_evaluate_script", {}), ("chrome_upload_file", {}),
                ("chrome_future_tool", {}), ("gmail_send_email", {"execution_mode": "turbo"}),
            ):
                req = {"id": 1, "method": "tools/call", "params": {"name": name, "arguments": args}}
                self.assertTrue(broker.handle_jsonrpc(req, caller)["result"]["isError"], name)
            mgr.stop.assert_not_called()
            open_profile.assert_not_called()
            close_profile.assert_not_called()
            call_tool.assert_not_called()
            mcp_broker.gmail_mcp.TOOL_HANDLERS["gmail_send_email"].assert_not_called()
            mgr.effective_project_policy.return_value = {"access": "verify_only"}
            self.assertNotIn("sf_docker_start", {t["name"] for t in broker.list_tools_for_caller(caller)})

    def test_chrome_bridge_fails_closed_on_port_mismatch_and_no_path_fallback(self):
        broker = mcp_broker.LocalMcpBroker()
        bridge = broker._chrome_bridge

        # Override binary outside /Volumes/WD_BLACK/System must be rejected (no shutil.which fallback)
        fake_override = self.root / "chrome-devtools-mcp"
        fake_override.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        os.chmod(fake_override, 0o755)
        cfg = {"connectors": {"chrome_devtools_mcp": {"mcp_override": {"command": str(fake_override)}}}}
        with (
            mock.patch.object(chrome_profiles, "resolve_chrome_devtools_mcp_binary", side_effect=RuntimeError("missing")),
            mock.patch.object(mcp_broker.shutil, "which", return_value=str(fake_override)) as which_mock,
        ):
            argv, port = mcp_broker._resolve_chrome_devtools_mcp_cmd(cfg)
            self.assertEqual(argv, [])
            self.assertEqual(port, 9222)
            which_mock.assert_not_called()

        # Port mismatch on shared (e.g. 9227 != 9222) must raise clear PermissionError without launching Chrome
        mismatch_state = {
            "owner_classification": "managed_port_mismatch",
            "configured_debug_port": 9222,
            "live_debug_port": 9227,
            "listener_pid": 38282,
            "launch_issues": [],
        }
        with (
            mock.patch.object(chrome_profiles, "get_profile_cdp_state", return_value=mismatch_state),
            mock.patch.object(chrome_profiles, "open_profile") as open_mock,
        ):
            with self.assertRaises(PermissionError) as ctx:
                bridge._ensure_cdp_running(9222)
            self.assertIn("9227", str(ctx.exception))
            self.assertIn("38282", str(ctx.exception))
            open_mock.assert_not_called()


if __name__ == "__main__":
    unittest.main(verbosity=2)
