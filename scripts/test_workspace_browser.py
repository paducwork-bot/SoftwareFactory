#!/usr/bin/env python3
"""
Tests for SoftwareFactory Embedded Workspace Browser Preview Engine & Server Routes.
Covers:
  - Port & URL scheme validation (SSRF / scheme guards)
  - Injected Visual Inspector Bridge JS syntax verification (node --check)
  - Same-origin reverse proxy (header stripping, Set-Cookie isolation, redirect rewriting,
    HTML inspector injection, loop detection, Referer-aware static/API subrequests)
  - Project Chrome Extension discovery & path-traversal protection
  - WD_BLACK-only Chrome profile directory enforcement
  - RFC 6455 stdlib WebSocket client framing roundtrip
  - Auth & CSRF protection on /api/preview/* endpoints
"""

from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import re
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import unittest
from email.message import Message
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock
from urllib.parse import urlparse

SF_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(SF_ROOT / "dashboard"))
sys.path.insert(0, str(SF_ROOT / "scripts"))

import preview_browser  # noqa: E402
import server as dash_server  # noqa: E402


def _dispatch_handler(
    handler_cls,
    method: str,
    path: str,
    *,
    headers: dict[str, str] | None = None,
    body: bytes = b"",
    client_ip: str = "127.0.0.1",
) -> tuple[int, dict[str, str], bytes]:
    h = handler_cls.__new__(handler_cls)
    h.client_address = (client_ip, 54321)
    h.command = method
    h.path = path
    h.request_version = "HTTP/1.1"
    msg = Message()
    for k, v in (headers or {}).items():
        msg[k] = v
    if body and "Content-Length" not in msg:
        msg["Content-Length"] = str(len(body))
    h.headers = msg
    h.rfile = io.BytesIO(body)
    buf = io.BytesIO()
    h.wfile = buf
    status_holder = [200]
    resp_headers: dict[str, str] = {}

    def send_response(code, message=None):
        status_holder[0] = int(code)

    def send_header(k, v):
        resp_headers[k] = v

    def end_headers():
        pass

    h.send_response = send_response
    h.send_header = send_header
    h.end_headers = end_headers
    h.send_error = lambda code, message=None: status_holder.__setitem__(0, int(code))
    getattr(h, f"do_{method}")()
    return status_holder[0], resp_headers, buf.getvalue()


class _DemoLocalAppHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/":
            body = b"<!doctype html><html><head><title>Demo App</title></head><body><button id='cta'>Click</button></body></html>"
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Content-Security-Policy", "default-src 'self'; frame-ancestors 'none'")
            self.send_header("Set-Cookie", "sf_session=evil_override; Path=/")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif self.path == "/no-referrer-app":
            body = (
                b"<!doctype html><html><head>"
                b'<meta name="referrer" content="no-referrer" />'
                b'<link rel="stylesheet" href="/styles.css" referrerpolicy="no-referrer" />'
                b"</head><body>"
                b'<img id="pic" src="/api/media/1" referrerpolicy="no-referrer" />'
                b'<script type="module" src="/app.js" referrerpolicy="strict-origin"></script>'
                b'<script>const keep = "<img referrerpolicy=\\"no-referrer\\">";</script>'
                b"</body></html>"
            )
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif self.path == "/redirect":
            self.send_response(302)
            self.send_header("Location", "/dashboard?tab=1")
            self.end_headers()
        elif self.path == "/_next/static/chunk.js":
            body = b"console.log('local-chunk');"
            self.send_response(200)
            self.send_header("Content-Type", "application/javascript")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            self.send_response(404)
            self.end_headers()

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        raw = self.rfile.read(length) if length else b""
        resp = json.dumps({"echo": raw.decode("utf-8", errors="ignore"), "path": self.path}).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(resp)))
        self.end_headers()
        self.wfile.write(resp)

    def log_message(self, format, *args):
        pass


class TestPreviewBrowserUnit(unittest.TestCase):
    def test_port_and_url_validation(self):
        self.assertEqual(preview_browser.validate_local_port(3000), 3000)
        self.assertEqual(preview_browser.validate_local_port("5173"), 5173)
        for bad in (0, 22, 80, 443, 1023, 65536, -1, "abc", None):
            with self.assertRaises(ValueError):
                preview_browser.validate_local_port(bad)

        self.assertEqual(preview_browser.validate_preview_url("localhost:3000"), "http://localhost:3000")
        self.assertEqual(preview_browser.validate_preview_url(":5173/app"), "http://127.0.0.1:5173/app")
        self.assertEqual(preview_browser.validate_preview_url("example.com"), "https://example.com")
        self.assertEqual(
            preview_browser.validate_preview_url("chrome-extension://abcdef/popup.html"),
            "chrome-extension://abcdef/popup.html",
        )
        for bad_url in ("file:///etc/passwd", "javascript:alert(1)", "data:text/html,hi", "chrome://settings"):
            with self.assertRaises(ValueError):
                preview_browser.validate_preview_url(bad_url)

    def test_inspector_bridge_js_syntax(self):
        script_tag = preview_browser.build_inspector_bridge_script(3000, "http://127.0.0.1:3000")
        m = re.search(r"<script[^>]*>([\s\S]*)</script>", script_tag)
        self.assertIsNotNone(m)
        js_body = m.group(1)
        with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False, encoding="utf-8") as tf:
            tf.write(js_body)
            tmp_path = tf.name
        try:
            proc = subprocess.run(["node", "--check", tmp_path], capture_output=True, text=True)
            self.assertEqual(proc.returncode, 0, f"Inspector JS syntax error:\n{proc.stderr}")
        finally:
            os.unlink(tmp_path)

    def test_extension_discovery_and_path_traversal(self):
        with tempfile.TemporaryDirectory(prefix="sf_ext_test_") as td:
            root = Path(td)
            # Raw source manifest
            src_ext = root / "src"
            src_ext.mkdir()
            (src_ext / "manifest.json").write_text(json.dumps({
                "manifest_version": 3,
                "name": "My Ext Src",
                "version": "0.1.0",
                "action": {"default_popup": "popup.html"},
            }), encoding="utf-8")
            # Built manifest (should rank first!)
            built_ext = root / "dist" / "chrome-mv3"
            built_ext.mkdir(parents=True)
            (built_ext / "manifest.json").write_text(json.dumps({
                "manifest_version": 3,
                "name": "My Ext Built",
                "version": "0.1.0",
                "action": {"default_popup": "popup.html"},
            }), encoding="utf-8")
            # Ignored node_modules manifest
            nm_ext = root / "node_modules" / "pkg"
            nm_ext.mkdir(parents=True)
            (nm_ext / "manifest.json").write_text(json.dumps({
                "manifest_version": 3,
                "name": "Should Ignore",
            }), encoding="utf-8")

            exts = preview_browser.discover_project_extensions(root)
            self.assertEqual(len(exts), 2)
            self.assertEqual(exts[0]["path"], "dist/chrome-mv3")
            self.assertTrue(exts[0]["is_built"])
            self.assertEqual(exts[0]["default_popup"], "popup.html")

            # Safe resolution vs traversal
            resolved = preview_browser.resolve_safe_extension_dir(root, "dist/chrome-mv3")
            self.assertEqual(resolved, built_ext.resolve())
            with self.assertRaises(ValueError):
                preview_browser.resolve_safe_extension_dir(root, "../../etc")
            with self.assertRaises(ValueError):
                preview_browser.resolve_safe_extension_dir(root, "missing_dir")

    def test_wd_black_temp_dir_policy_enforced(self):
        with mock.patch.object(preview_browser, "WD_BLACK_SYSTEM", Path("/nonexistent_wd_black_test_dir")):
            with self.assertRaises(RuntimeError):
                preview_browser._ensure_wd_black_temp_dir()

    def test_probe_closes_connection_even_on_http_timeout(self):
        with (mock.patch.object(socket, "create_connection"),
              mock.patch.object(preview_browser.http.client, "HTTPConnection") as http):
            http.return_value.getresponse.side_effect = TimeoutError()
            result = preview_browser._probe_single_port(3456, set())
            self.assertFalse(result["is_http"])
            http.return_value.close.assert_called_once()

    def test_simple_ws_client_roundtrip(self):
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind(("127.0.0.1", 0))
        port = srv.getsockname()[1]
        srv.listen(1)

        def _ws_echo_server():
            conn, _ = srv.accept()
            try:
                req = b""
                while b"\r\n\r\n" not in req:
                    req += conn.recv(4096)
                m = re.search(rb"Sec-WebSocket-Key:\s*([^\r\n]+)", req, re.IGNORECASE)
                key = m.group(1).strip()
                accept = base64.b64encode(
                    hashlib.sha1(key + b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11").digest()
                ).decode("ascii")
                conn.sendall(
                    f"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Accept: {accept}\r\n\r\n".encode("ascii")
                )
                # Read masked client frame
                hdr = conn.recv(2)
                length = hdr[1] & 0x7F
                mask = conn.recv(4)
                payload = conn.recv(length)
                unmasked = bytes(b ^ mask[i & 3] for i, b in enumerate(payload))
                # Send unmasked server echo frame
                resp_hdr = bytes([0x81, len(unmasked)])
                conn.sendall(resp_hdr + unmasked)
            finally:
                conn.close()
                srv.close()

        t = threading.Thread(target=_ws_echo_server, daemon=True)
        t.start()

        ws = preview_browser._SimpleWSClient(f"ws://127.0.0.1:{port}/devtools/page/1", timeout=3.0)
        try:
            ws.send_text('{"id":1,"method":"Ping"}')
            echoed = ws.recv_text()
            self.assertEqual(echoed, '{"id":1,"method":"Ping"}')
        finally:
            ws.close()
            t.join(timeout=2.0)


class TestPreviewProxyServerRoutes(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.demo_server = ThreadingHTTPServer(("127.0.0.1", 0), _DemoLocalAppHandler)
        cls.demo_port = cls.demo_server.server_address[1]
        cls.demo_thread = threading.Thread(target=cls.demo_server.serve_forever, daemon=True)
        cls.demo_thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.demo_server.shutdown()
        cls.demo_server.server_close()

    def test_proxy_html_injection_header_stripping_and_redirect(self):
        # Same-origin /api/preview-proxy/* MUST be permanently removed from Dashboard :3456 (410 Gone)
        with mock.patch.object(dash_server, "_load_auth_config", return_value=("", "test_secret_p12")):
            st_legacy, _, _ = _dispatch_handler(
                dash_server.DashboardHandler,
                "GET",
                f"/api/preview-proxy/{self.demo_port}/",
                headers={"Host": "127.0.0.1:3456"},
            )
            self.assertEqual(st_legacy, 410)

            # Mint isolated preview ticket from Dashboard :3456
            st_t, _, body_t = _dispatch_handler(
                dash_server.DashboardHandler,
                "POST",
                "/api/preview/ticket",
                headers={
                    "Host": "127.0.0.1:3456",
                    "Origin": "http://127.0.0.1:3456",
                    "X-SF-Requested-With": "SoftwareFactory",
                    "Content-Type": "application/json",
                },
                body=json.dumps({"port": self.demo_port, "path": "/"}).encode("utf-8"),
            )
            self.assertEqual(st_t, 200)
            td = json.loads(body_t.decode("utf-8"))
            self.assertEqual(td["mode"], "isolated_iframe")
            self.assertEqual(td["preview_origin"], f"http://preview-{self.demo_port}.localhost:{dash_server.PREVIEW_PORT}")
            self.assertIn("_sf_ticket=", td["preview_url"])

            # Ticket bootstrap on IsolatedPreviewProxyHandler sets Host-only HttpOnly cookie & redirects without ticket in URL
            parsed_pu = urlparse(td["preview_url"])
            preview_host = f"preview-{self.demo_port}.localhost:{dash_server.PREVIEW_PORT}"
            st_boot, hdrs_boot, _ = _dispatch_handler(
                dash_server.IsolatedPreviewProxyHandler,
                "GET",
                f"{parsed_pu.path}?{parsed_pu.query}",
                headers={"Host": preview_host},
            )
            self.assertEqual(st_boot, 302)
            self.assertEqual(hdrs_boot.get("Location"), "/")
            set_ck = hdrs_boot.get("Set-Cookie", "")
            self.assertIn(f"{preview_browser.PREVIEW_COOKIE_NAME}=", set_ck)
            self.assertIn("HttpOnly", set_ck)
            self.assertNotIn("Domain=", set_ck)
            ticket_cookie = set_ck.split(";", 1)[0]

            # Misdirected Host (non-preview host) -> 421
            st_421, _, _ = _dispatch_handler(
                dash_server.IsolatedPreviewProxyHandler,
                "GET",
                "/",
                headers={"Host": f"127.0.0.1:{dash_server.PREVIEW_PORT}", "Cookie": ticket_cookie},
            )
            self.assertEqual(st_421, 421)

            # Missing or wrong-port ticket -> 403
            st_no_ck, _, _ = _dispatch_handler(
                dash_server.IsolatedPreviewProxyHandler,
                "GET",
                "/",
                headers={"Host": preview_host},
            )
            self.assertEqual(st_no_ck, 403)
            st_wrong_port, _, _ = _dispatch_handler(
                dash_server.IsolatedPreviewProxyHandler,
                "GET",
                "/",
                headers={"Host": f"preview-{self.demo_port + 1}.localhost:{dash_server.PREVIEW_PORT}", "Cookie": ticket_cookie},
            )
            self.assertEqual(st_wrong_port, 403)

            # Authenticated isolated preview request succeeds, strips X-Frame-Options, injects dashboardOrigin, preserves isolated origin
            st, hdrs, body = _dispatch_handler(
                dash_server.IsolatedPreviewProxyHandler,
                "GET",
                "/",
                headers={"Host": preview_host, "Cookie": f"{ticket_cookie}; sf_session=SHOULD_NEVER_LEAK"},
            )
            self.assertEqual(st, 200)
            low_hdrs = {k.lower(): v for k, v in hdrs.items()}
            self.assertNotIn("x-frame-options", low_hdrs)
            self.assertIn("frame-ancestors http://127.0.0.1:3456", low_hdrs.get("content-security-policy", ""))
            self.assertIn(b'data-sf-inspector="1"', body)
            self.assertIn(b'"dashboardOrigin": "http://127.0.0.1:3456"', body)
            self.assertIn(b"<button id='cta'>Click</button>", body)

            # Redirect stays inside isolated origin root (/dashboard?tab=1)
            st2, hdrs2, _ = _dispatch_handler(
                dash_server.IsolatedPreviewProxyHandler,
                "GET",
                "/redirect",
                headers={"Host": preview_host, "Cookie": ticket_cookie},
            )
            self.assertEqual(st2, 302)
            self.assertEqual(hdrs2.get("Location"), "/dashboard?tab=1")

            # Loop protection
            st_loop, _, _ = _dispatch_handler(
                dash_server.IsolatedPreviewProxyHandler,
                "GET",
                "/",
                headers={"Host": preview_host, "Cookie": ticket_cookie, "X-SF-Preview-Proxy": "1"},
            )
            self.assertEqual(st_loop, 508)

    def test_proxy_rewrites_no_referrer_header_and_html_tags(self):
        self.assertEqual(preview_browser._sanitize_proxy_referrer_policy("no-referrer"), "same-origin")
        self.assertEqual(preview_browser._sanitize_proxy_referrer_policy("origin"), "origin-when-cross-origin")
        self.assertEqual(
            preview_browser._sanitize_proxy_referrer_policy("strict-origin"),
            "strict-origin-when-cross-origin",
        )
        self.assertEqual(
            preview_browser._sanitize_proxy_referrer_policy("no-referrer, strict-origin"),
            "strict-origin-when-cross-origin",
        )
        self.assertEqual(
            preview_browser._sanitize_proxy_referrer_policy("strict-origin-when-cross-origin"),
            "strict-origin-when-cross-origin",
        )

        # Reversed meta attribute order & non-referrer data-* attributes preserved
        html_in = (
            b'<meta content="no-referrer" name="referrer">'
            b'<img data-referrerpolicy="no-referrer" referrerpolicy=\'origin\' src="/a.png">'
        )
        html_out = preview_browser._rewrite_html_referrer_policy(html_in)
        self.assertIn(b'<meta content="same-origin" name="referrer">', html_out)
        self.assertIn(b'data-referrerpolicy="no-referrer"', html_out)
        self.assertIn(b"referrerpolicy='origin-when-cross-origin'", html_out)

        with mock.patch.object(dash_server, "_load_auth_config", return_value=("", "test_secret_p12")):
            ticket, _ = preview_browser.issue_preview_ticket(
                self.demo_port,
                dashboard_origin="http://127.0.0.1:3456",
                signing_secret="test_secret_p12",
            )
            preview_host = f"preview-{self.demo_port}.localhost:{dash_server.PREVIEW_PORT}"
            st, hdrs, body = _dispatch_handler(
                dash_server.IsolatedPreviewProxyHandler,
                "GET",
                "/no-referrer-app",
                headers={"Host": preview_host, "Cookie": f"{preview_browser.PREVIEW_COOKIE_NAME}={ticket}"},
            )
            self.assertEqual(st, 200)
            low_hdrs = {k.lower(): v for k, v in hdrs.items()}
            self.assertEqual(low_hdrs.get("referrer-policy"), "same-origin")
            self.assertIn(b'<meta name="referrer" content="same-origin" />', body)
            self.assertIn(b'href="/styles.css" referrerpolicy="same-origin"', body)
            self.assertIn(b'src="/api/media/1" referrerpolicy="same-origin"', body)
            self.assertIn(b'src="/app.js" referrerpolicy="strict-origin-when-cross-origin"', body)
            # Inline script literal untouched
            self.assertIn(b'const keep = "<img referrerpolicy=\\"no-referrer\\">";', body)

    def test_isolated_preview_subrequests_and_no_dashboard_referer_hijack(self):
        with mock.patch.object(dash_server, "_load_auth_config", return_value=("", "test_secret_p12")):
            ticket, _ = preview_browser.issue_preview_ticket(
                self.demo_port,
                dashboard_origin="http://127.0.0.1:3456",
                signing_secret="test_secret_p12",
            )
            preview_host = f"preview-{self.demo_port}.localhost:{dash_server.PREVIEW_PORT}"
            ck = f"{preview_browser.PREVIEW_COOKIE_NAME}={ticket}"

            # Asset & POST directly on isolated preview origin work cleanly without Referer hack
            st, _, body = _dispatch_handler(
                dash_server.IsolatedPreviewProxyHandler,
                "GET",
                "/_next/static/chunk.js",
                headers={"Host": preview_host, "Cookie": ck},
            )
            self.assertEqual(st, 200)
            self.assertIn(b"local-chunk", body)

            st_p, _, body_p = _dispatch_handler(
                dash_server.IsolatedPreviewProxyHandler,
                "POST",
                "/submit-form",
                headers={"Host": preview_host, "Cookie": ck, "Content-Type": "text/plain"},
                body=b"hello=world",
            )
            self.assertEqual(st_p, 200)
            self.assertEqual(json.loads(body_p.decode("utf-8")), {"echo": "hello=world", "path": "/submit-form"})

            # Dashboard :3456 NEVER proxies based on Referer anymore!
            ref = f"http://127.0.0.1:3456/api/preview-proxy/{self.demo_port}/"
            st_sf, _, body_sf = _dispatch_handler(
                dash_server.DashboardHandler,
                "GET",
                "/api/preview/ports",
                headers={"Host": "127.0.0.1:3456", "Referer": ref},
            )
            self.assertEqual(st_sf, 200)
            self.assertTrue(json.loads(body_sf.decode("utf-8")).get("ok"))

            st_no_hijack, _, _ = _dispatch_handler(
                dash_server.DashboardHandler,
                "GET",
                "/_next/static/chunk.js",
                headers={"Host": "127.0.0.1:3456", "Referer": ref},
            )
            self.assertNotEqual(st_no_hijack, 200)

    def test_p1_2_ssrf_policy_blocked_ports_remote_fallback_and_cdp_busy(self):
        import ssrf_policy

        # 1) Reserved ports MUST be blocked from preview ticket issuance (CDP, Dashboard, 9router, Ollama, Postgres, Prefect)
        with mock.patch.object(dash_server, "_load_auth_config", return_value=("", "test_secret_p12")):
            for bad_port in (3456, 3457, 9220, 9222, 9226, 20128, 11434, 5432, 4200):
                st_b, _, _ = _dispatch_handler(
                    dash_server.DashboardHandler,
                    "POST",
                    "/api/preview/ticket",
                    headers={
                        "Host": "127.0.0.1:3456",
                        "Origin": "http://127.0.0.1:3456",
                        "X-SF-Requested-With": "SoftwareFactory",
                        "Content-Type": "application/json",
                    },
                    body=json.dumps({"port": bad_port}).encode("utf-8"),
                )
                self.assertEqual(st_b, 400, f"Port {bad_port} MUST be blocked from preview")

            # 2) Remote HTTPS without SF_PREVIEW_PUBLIC_DOMAIN -> falls back to cdp_stream (no Mixed Content)
            with mock.patch.dict(os.environ, {"SF_PREVIEW_PUBLIC_DOMAIN": ""}, clear=False):
                c_remote = preview_browser.resolve_preview_access_contract(
                    dashboard_origin="https://softwarefactory.mexxai.com",
                    port=self.demo_port,
                )
                self.assertEqual(c_remote["mode"], "cdp_stream")

            # 3) Remote HTTPS WITH SF_PREVIEW_PUBLIC_DOMAIN -> isolated p-<port>.<domain>
            c_cf = preview_browser.resolve_preview_access_contract(
                dashboard_origin="https://softwarefactory.mexxai.com",
                port=self.demo_port,
                public_preview_domain="preview.mexxai.com",
            )
            self.assertEqual(c_cf["mode"], "isolated_iframe")
            self.assertEqual(c_cf["preview_origin"], f"https://p-{self.demo_port}.preview.mexxai.com")

            # 4) Tailscale IP -> falls back to cdp_stream (avoids cross-preview shared IP origin)
            c_ts = preview_browser.resolve_preview_access_contract(
                dashboard_origin="http://100.122.179.54:3456",
                port=self.demo_port,
            )
            self.assertEqual(c_ts["mode"], "cdp_stream")

        # 5) Shared SSRF policy blocks metadata, LAN, Tailscale CGNAT, and reserved loopback ports
        for bad_url in (
            "http://169.254.169.254/latest/meta-data/",
            "http://metadata.google.internal/computeMetadata/v1/",
            "http://10.0.0.5:8080/",
            "http://192.168.1.1/",
            "http://100.122.179.54:3456/",
            "http://127.0.0.1:3456/api/projects",
            "http://127.0.0.1:9222/json/list",
        ):
            with self.assertRaises(ValueError, msg=f"SSRF policy MUST block {bad_url}"):
                ssrf_policy.validate_outbound_url(bad_url, allow_loopback=True, resolve_dns=False)

        # Public outbound check also blocks loopback completely
        with self.assertRaises(ValueError):
            ssrf_policy.validate_outbound_url("http://127.0.0.1:3000/", allow_loopback=False, resolve_dns=False)

        # 6) Non-preemptive CDP session manager raises CDPSessionBusyError (HTTP 409) instead of killing active session
        mgr = preview_browser.CDPBrowserManager()
        fake_sess = mock.Mock()
        fake_sess.is_alive.return_value = True
        fake_sess.session_id = "cdp_busy_test"
        fake_sess.owner_id = "sess_owner_a"
        fake_sess.task_label = "onlydict"
        fake_sess.status_dict.return_value = {"running": True, "session_id": "cdp_busy_test", "owner_id": "sess_owner_a", "task_label": "onlydict"}
        mgr._session = fake_sess
        with self.assertRaises(preview_browser.CDPSessionBusyError) as ctx_busy:
            mgr.start_session(url="http://127.0.0.1:3000", owner_id="sess_owner_b", task_label="app-clone", force_takeover=False)
        self.assertEqual(ctx_busy.exception.active_session["session_id"], "cdp_busy_test")
        fake_sess.close.assert_not_called()

    def test_auth_and_csrf_enforced_on_preview_endpoints(self):
        with mock.patch.object(dash_server, "_load_auth_config", return_value=("secretpw", "secretkey")):
            st, _, _ = _dispatch_handler(dash_server.DashboardHandler, "GET", "/api/preview/ports")
            self.assertEqual(st, 401)
            st2, _, _ = _dispatch_handler(
                dash_server.DashboardHandler, "GET", f"/api/preview-proxy/{self.demo_port}/"
            )
            self.assertEqual(st2, 401)
            st_tk, _, _ = _dispatch_handler(
                dash_server.DashboardHandler,
                "POST",
                "/api/preview/ticket",
                body=json.dumps({"port": self.demo_port}).encode("utf-8"),
            )
            self.assertEqual(st_tk, 401)
            st3, _, _ = _dispatch_handler(
                dash_server.DashboardHandler,
                "POST",
                "/api/preview/cdp/start",
                body=b'{"url":"http://127.0.0.1:3000"}',
            )
            self.assertEqual(st3, 401)

        # Authenticated but missing CSRF custom header on /api/preview/cdp/stop
        with mock.patch.object(dash_server, "_load_auth_config", return_value=("", "")):
            st_csrf, _, _ = _dispatch_handler(
                dash_server.DashboardHandler,
                "POST",
                "/api/preview/cdp/stop",
                headers={"Host": "127.0.0.1:3456"},
                body=b"{}",
            )
            self.assertEqual(st_csrf, 403)

            st_ok, _, body_ok = _dispatch_handler(
                dash_server.DashboardHandler,
                "POST",
                "/api/preview/cdp/stop",
                headers={"Host": "127.0.0.1:3456", "X-SF-Requested-With": "SoftwareFactory"},
                body=b"{}",
            )
            self.assertEqual(st_ok, 200)
            self.assertTrue(json.loads(body_ok.decode("utf-8")).get("ok"))

            # CSRF enforced on new extension endpoints
            for ep in (
                "/api/preview/cdp/extensions/load",
                "/api/preview/cdp/extensions/unload",
                "/api/preview/cdp/extensions/reload",
                "/api/preview/cdp/extensions/action",
                "/api/preview/cdp/extensions/view/close",
            ):
                st_ec, _, _ = _dispatch_handler(
                    dash_server.DashboardHandler,
                    "POST",
                    ep,
                    headers={"Host": "127.0.0.1:3456"},
                    body=b"{}",
                )
                self.assertEqual(st_ec, 403, f"Expected CSRF 403 on {ep}")

            # Workspace extensions returned in /api/preview/ports
            st_p, _, body_p = _dispatch_handler(
                dash_server.DashboardHandler,
                "GET",
                "/api/preview/ports?project=language-extension",
                headers={"Host": "127.0.0.1:3456"},
            )
            self.assertEqual(st_p, 200)
            data_p = json.loads(body_p.decode("utf-8"))
            self.assertIn("workspace_extensions", data_p)
            self.assertIsInstance(data_p["workspace_extensions"], list)

    def test_unpacked_extension_resolution_and_i18n(self):
        with tempfile.TemporaryDirectory(prefix="sf_unpacked_test_") as td:
            sf_root = Path(td)
            proj = sf_root / "projects" / "learning" / "demo-ext"
            built = proj / "dist" / "chrome-mv3"
            (built / "_locales" / "en").mkdir(parents=True)
            (built / "_locales" / "en" / "messages.json").write_text(
                json.dumps({"app_name": {"message": "Demo Dictionary"}}), encoding="utf-8"
            )
            (built / "manifest.json").write_text(
                json.dumps({
                    "manifest_version": 3,
                    "name": "__MSG_app_name__",
                    "version": "1.2.0",
                    "side_panel": {"default_path": "sidepanel.html"},
                    "content_scripts": [{"matches": ["<all_urls>"], "js": ["content.js"]}],
                }),
                encoding="utf-8",
            )

            all_exts = preview_browser.discover_workspace_extensions(sf_root, current_project="demo-ext")
            self.assertEqual(len(all_exts), 1)
            self.assertEqual(all_exts[0]["name"], "Demo Dictionary")
            self.assertTrue(all_exts[0]["from_current_project"])
            self.assertTrue(all_exts[0]["has_content_scripts"])
            self.assertEqual(all_exts[0]["side_panel"], "sidepanel.html")

            resolved, meta = preview_browser.resolve_safe_unpacked_extension_dir(
                sf_root, project_dir=proj, project_slug="demo-ext", ext_path="dist/chrome-mv3"
            )
            self.assertEqual(resolved, built.resolve())
            self.assertEqual(meta["name"], "Demo Dictionary")

            # Reject external path outside WD_BLACK / sf_root
            with self.assertRaises(ValueError):
                preview_browser.resolve_safe_unpacked_extension_dir(
                    sf_root, project_dir=proj, ext_path="/etc"
                )
            with self.assertRaises(ValueError):
                preview_browser.resolve_safe_unpacked_extension_dir(
                    sf_root, project_dir=proj, ext_path="../../etc"
                )

    def test_trigger_extension_action_does_not_deadlock_and_syncs_window_bounds(self):
        """Regression test: trigger_extension_action must not self-deadlock on _lock -> status_dict()
        and must expand Chrome window bounds + refresh main page screencast so the webpage stays full-width."""
        calls: list[tuple[str, dict | None]] = []

        class _FakeCDP:
            def __init__(self, role: str):
                self.role = role
                self._alive = True

            def call(self, method: str, params=None, timeout: float = 12.0):
                calls.append((f"{self.role}:{method}", params))
                if method == "Browser.getWindowForTarget":
                    return {"windowId": 42, "bounds": {"width": 500, "height": 800, "windowState": "normal"}}
                if method == "Target.getTargets":
                    filt = (params or {}).get("filter") or []
                    if any(f.get("type") == "tab" for f in filt):
                        return {"targetInfos": [{"targetId": "tab-1", "type": "tab", "embedderData": {"tabActive": True}}]}
                    # Return spawned sidepanel target only after triggerAction ran
                    if any(c[0] == "browser:Extensions.triggerAction" for c in calls):
                        return {
                            "targetInfos": [{
                                "targetId": "ext-sp-1",
                                "type": "page",
                                "url": "chrome-extension://ext123/sidepanel.html",
                            }]
                        }
                    return {"targetInfos": []}
                return {}

            def send_async(self, method: str, params=None):
                calls.append((f"{self.role}:{method}", params))

            def close(self):
                self._alive = False

        class _FakeProc:
            def poll(self):
                return None

        class _FakeExtView:
            def __init__(self, **kwargs):
                self.view_id = "ev_test1"
                self.target_id = kwargs["target_id"]
                self.url = kwargs["url"]
                self.extension_id = kwargs["extension_id"]
                self.extension_name = kwargs["extension_name"]
                self.kind = kwargs["kind"]
                self.width = kwargs["width"]
                self.height = kwargs["height"]
                self._alive = True

            def is_alive(self):
                return self._alive

            def status_dict(self):
                return {
                    "view_id": self.view_id,
                    "target_id": self.target_id,
                    "extension_id": self.extension_id,
                    "extension_name": self.extension_name,
                    "kind": self.kind,
                    "url": self.url,
                    "title": self.extension_name,
                    "width": self.width,
                    "height": self.height,
                    "alive": self._alive,
                }

            def set_viewport(self, w: int, h: int):
                self.width = int(w)
                self.height = int(h)
                return self.status_dict()

            def close(self, browser_cdp=None):
                self._alive = False

        sess = preview_browser.CDPBrowserSession.__new__(preview_browser.CDPBrowserSession)
        sess.session_id = "cdp_test"
        sess.width = 1280
        sess.height = 800
        sess.current_url = "https://www.bilibili.com/en"
        sess.title = "Bilibili"
        sess.console_errors = []
        sess._console_lock = threading.Lock()
        sess.loaded_extensions = [{
            "id": "ext123",
            "name": "Onlydict",
            "version": "0.1.2",
            "manifest_version": 3,
            "path": "app/apps/extension/build/chrome-mv3-prod",
            "abs_path": "/Volumes/WD_BLACK/ext",
            "project": "language-extension",
            "default_popup": "",
            "side_panel": "sidepanel.html",
            "options_page": "options.html",
            "has_action": True,
            "has_content_scripts": True,
            "popup_url": "",
            "sidepanel_url": "chrome-extension://ext123/sidepanel.html",
            "options_url": "chrome-extension://ext123/options.html",
        }]
        sess.extension_id = "ext123"
        sess.extension_name = "Onlydict"
        sess.extension_popup_url = "chrome-extension://ext123/sidepanel.html"
        sess.extension_warning = ""
        sess._ext_view = None
        sess.main_page_target_id = "main-page-1"
        sess.debug_port = 55555
        sess.last_activity = 0.0
        sess._lock = threading.RLock()
        sess._frame_cond = threading.Condition()
        sess._closed = False
        sess.is_persistent_profile = False
        sess._proc = _FakeProc()
        sess._browser_cdp = _FakeCDP("browser")
        sess._page_cdp = _FakeCDP("page")

        result_box: dict = {}
        err_box: list[BaseException] = []

        def _run():
            try:
                with mock.patch.object(preview_browser, "_ExtViewPanel", _FakeExtView):
                    result_box["res"] = sess.trigger_extension_action("ext123", mode="action", width=380, height=720)
            except BaseException as exc:
                err_box.append(exc)

        t = threading.Thread(target=_run, daemon=True)
        t.start()
        t.join(timeout=3.0)
        self.assertFalse(t.is_alive(), "trigger_extension_action deadlocked on self._lock!")
        self.assertEqual(err_box, [])
        res = result_box["res"]
        self.assertTrue(res["triggered"])
        self.assertTrue(res["view_opened"])
        self.assertEqual(res["ext_view"]["kind"], "sidepanel")
        self.assertEqual(res["ext_view"]["extension_id"], "ext123")

        # Verify Chrome window bounds were enlarged beyond 1280+380 and main screencast was refreshed
        bounds_calls = [p for m, p in calls if m == "browser:Browser.setWindowBounds"]
        self.assertTrue(bounds_calls, "Expected Browser.setWindowBounds to expand narrow window")
        self.assertGreaterEqual(bounds_calls[0]["bounds"]["width"], 1280 + 480)
        self.assertGreaterEqual(bounds_calls[0]["bounds"]["height"], 800 + 160)
        page_methods = [m for m, _ in calls if m.startswith("page:")]
        self.assertIn("page:Emulation.clearDeviceMetricsOverride", page_methods)
        self.assertIn("page:Emulation.setDeviceMetricsOverride", page_methods)
        self.assertIn("page:Page.startScreencast", page_methods)


if __name__ == "__main__":
    unittest.main()
