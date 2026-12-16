#!/usr/bin/env python3
"""Unit and integration tests for the SoftwareFactory Wildcard Preview Router."""

from __future__ import annotations

import http.client
import json
import os
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

SF_ROOT = Path(__file__).resolve().parent.parent
DASHBOARD_DIR = SF_ROOT / "dashboard"
SCRIPTS_DIR = SF_ROOT / "scripts"
for p in (str(DASHBOARD_DIR), str(SCRIPTS_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

import preview_router_store as prs  # noqa: E402
import ssrf_policy  # noqa: E402
from control_plane.db import ControlPlaneDB  # noqa: E402
from control_plane.mission_engine import MissionEngine  # noqa: E402
from control_plane.resource_governor import ResourceGovernor  # noqa: E402
from control_plane.sandbox import build_sbpl_profile  # noqa: E402
from test_control_plane_cp1 import _make_test_guard  # noqa: E402


def _make_temp_base() -> str | None:
    wd_tmp = Path("/Volumes/WD_BLACK/System/Temp")
    if wd_tmp.is_dir() and os.access(wd_tmp, os.W_OK):
        return str(wd_tmp)
    return None


def _pick_ephemeral_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class TestPreviewRouterStore(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="sf_prs_", dir=_make_temp_base())
        self.tmp = Path(self._tmp.name)
        self.routes_file = self.tmp / "preview-routes.json"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_subdomain_contract_and_diacritics(self) -> None:
        self.assertTrue(prs.is_preview_subdomain("p-shop-7x2km"))
        self.assertTrue(prs.is_preview_subdomain("p-a-1234"))
        self.assertTrue(prs.is_preview_subdomain("p-my-app-ab12cd34"))
        self.assertTrue(prs.is_preview_subdomain("https://p-shop-7x2km.mexxai.com/path"))
        # Must NOT match production names or :3457 single-hyphen `p-<port>` format
        self.assertFalse(prs.is_preview_subdomain("marketing"))
        self.assertFalse(prs.is_preview_subdomain("softwarefactory"))
        self.assertFalse(prs.is_preview_subdomain("p-3242"))
        self.assertFalse(prs.is_preview_subdomain("p-shop"))
        self.assertFalse(prs.is_preview_subdomain("p-shop-123"))  # code too short
        self.assertFalse(prs.is_preview_subdomain("p-shop--7x2km"))
        self.assertFalse(prs.is_preview_hostname("a.p-shop-7x2km.mexxai.com"))  # 2-level forbidden

        sub_vn = prs.build_preview_subdomain("Đơn Hàng Việt")
        self.assertRegex(sub_vn, r"^p-don-hang-viet-[a-z0-9]{5}$")

        sub_auto = prs.build_preview_subdomain("", fallback_slug="bottrade-clone")
        self.assertRegex(sub_auto, r"^p-bottrade-[a-z0-9]{5}$")

        preserved = prs.build_preview_subdomain("p-shop-ab12c", fallback_slug="other")
        self.assertEqual(preserved, "p-shop-ab12c")

        rolled = prs.build_preview_subdomain("p-shop-ab12c", existing={"p-shop-ab12c"})
        self.assertNotEqual(rolled, "p-shop-ab12c")
        self.assertRegex(rolled, r"^p-shop-[a-z0-9]{5}$")

    def test_upsert_permissions_port_bounds_and_ownership(self) -> None:
        entry, action, removed = prs.upsert_preview_route(
            self.routes_file,
            subdomain="p-shop-ab12c",
            port=3250,
            mission_id="mis_1",
            blocked_ports={3242},
        )
        self.assertEqual(action, "preview_route_added")
        self.assertEqual(removed, [])
        self.assertEqual(entry["hostname"], "p-shop-ab12c.mexxai.com")
        mode = stat.S_IMODE(self.routes_file.stat().st_mode)
        self.assertEqual(mode, 0o600)

        # Idempotent unchanged
        _, action2, _ = prs.upsert_preview_route(
            self.routes_file, subdomain="p-shop-ab12c", port=3250, mission_id="mis_1"
        )
        self.assertEqual(action2, "preview_route_unchanged")

        # Another mission cannot hijack hostname or port
        with self.assertRaises(ValueError):
            prs.upsert_preview_route(self.routes_file, subdomain="p-shop-ab12c", port=3251, mission_id="mis_2")
        with self.assertRaises(ValueError):
            prs.upsert_preview_route(self.routes_file, subdomain="p-other-ab12c", port=3250, mission_id="mis_2")

        # Blocked/out-of-range/reserved ports rejected
        for bad_port in (3239, 3300, 3242, 3456, 3457, 3458, 9222, 20128, True):
            with self.assertRaises(ValueError, msg=f"Port {bad_port} should be rejected"):
                prs.upsert_preview_route(
                    self.routes_file,
                    subdomain="p-other-zz99z",
                    port=bad_port,  # type: ignore[arg-type]
                    mission_id="mis_2",
                    blocked_ports={3242},
                )

        # Renaming same mission cleans up stale route
        _, action3, removed3 = prs.upsert_preview_route(
            self.routes_file, subdomain="p-store-xy78z", port=3250, mission_id="mis_1"
        )
        self.assertEqual(action3, "preview_route_added")
        self.assertEqual(removed3, ["p-shop-ab12c.mexxai.com"])
        loaded = prs.load_preview_routes(self.routes_file)
        self.assertEqual(list(loaded.keys()), ["p-store-xy78z.mexxai.com"])

    def test_ssrf_and_sandbox_block_3458(self) -> None:
        self.assertIn(3458, ssrf_policy.get_reserved_control_ports())
        profile = build_sbpl_profile(
            adapter_id="codex_local",
            execution_cwd=self.tmp,
            run_scratch_dir=self.tmp / "scratch",
            network_policy="adapter_only",
        )
        self.assertIn('*:3458', profile)

    def test_upsert_cloudflared_inserts_exact_before_wildcard(self) -> None:
        raw = (
            "tunnel: abc-123\n"
            "ingress:\n"
            "  - hostname: marketing.mexxai.com\n"
            "    service: http://127.0.0.1:3242\n"
            "  - hostname: \"*.mexxai.com\"\n"
            "    service: http://127.0.0.1:3458\n"
            "  - service: http_status:404\n"
        )
        updated, action = MissionEngine._upsert_cloudflared_ingress(raw, "shop.mexxai.com", 3245)
        self.assertEqual(action, "added")
        self.assertLess(updated.index("shop.mexxai.com"), updated.index("*.mexxai.com"))

        raw_no_wc = (
            "tunnel: abc-123\n"
            "ingress:\n"
            "  - hostname: marketing.mexxai.com\n"
            "    service: http://127.0.0.1:3242\n"
            "  - service: http_status:404\n"
        )
        with_wc, wc_action = MissionEngine._upsert_cloudflared_ingress(raw_no_wc, "*.mexxai.com", 3458)
        self.assertEqual(wc_action, "added")
        self.assertIn('hostname: "*.mexxai.com"', with_wc)
        self.assertLess(with_wc.index("marketing.mexxai.com"), with_wc.index("*.mexxai.com"))
        self.assertLess(with_wc.index("*.mexxai.com"), with_wc.index("http_status:404"))


class TestMissionPreviewRouterIntegration(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="sf_mpr_", dir=_make_temp_base())
        self.tmp_root = Path(self._tmp.name)
        (self.tmp_root / "projects" / "products").mkdir(parents=True, exist_ok=True)
        (self.tmp_root / "shared" / "templates" / "web-app").mkdir(parents=True, exist_ok=True)
        self.guard = _make_test_guard(self.tmp_root / "state")
        self.db = ControlPlaneDB(self.guard)
        self.db.initialize()
        self.gov = ResourceGovernor(self.db, self.guard)
        self.routes_file = self.tmp_root / "preview-routes.json"
        self.fake_home = self.tmp_root / "home"
        cf_dir = self.fake_home / ".cloudflared"
        cf_dir.mkdir(parents=True, exist_ok=True)
        self.cf_cfg = cf_dir / "config.yml"
        self.original_yml = (
            "tunnel: 2fa4639a-d9e8-4c8d-8984-20c23b6af1cd\n"
            "ingress:\n"
            "  - hostname: marketing.mexxai.com\n"
            "    service: http://127.0.0.1:3242\n"
            "  - hostname: p-pinned-12345.mexxai.com\n"
            "    service: http://127.0.0.1:3243\n"
            "  - hostname: \"*.mexxai.com\"\n"
            "    service: http://127.0.0.1:3458\n"
            "  - service: http_status:404\n"
        )
        self.cf_cfg.write_text(self.original_yml, encoding="utf-8")

    def tearDown(self) -> None:
        try:
            self.db.close_all_connections()
        finally:
            self._tmp.cleanup()

    def _make_engine(self) -> MissionEngine:
        return MissionEngine(
            self.db,
            self.guard,
            self.gov,
            sf_root=self.tmp_root,
            http_probe=lambda url: {"ok": True, "status_code": 200, "final_url": url, "html": "<html><title>X</title></html>", "error": ""},
            run_external_tools=False,
        )

    def test_reserve_on_create_publish_only_on_deploy(self) -> None:
        engine = self._make_engine()
        clean_env = {k: v for k, v in os.environ.items() if k != "SF_ALLOW_PUBLIC_TUNNEL_MUTATION"}
        clean_env["SF_PREVIEW_ROUTES_FILE"] = str(self.routes_file)
        called_cmds: list[list[str]] = []

        def _fake_subproc(cmd, *args, **kwargs):
            cl = [str(c) for c in cmd]
            called_cmds.append(cl)
            if len(cl) >= 2 and cl[0] == "launchctl" and cl[1] == "print":
                return mock.Mock(returncode=1, stdout="", stderr="")
            return mock.Mock(returncode=0, stdout="OK\n", stderr="")

        with (
            mock.patch.dict(os.environ, clean_env, clear=True),
            mock.patch.object(Path, "home", return_value=self.fake_home),
            mock.patch("control_plane.mission_engine.subprocess.run", side_effect=_fake_subproc),
            mock.patch("control_plane.mission_engine.time.sleep", return_value=None),
            mock.patch("control_plane.mission_engine._sync_project_governance", return_value=None),
            mock.patch.object(MissionEngine, "_auto_commit_milestone", return_value=""),
            mock.patch.object(MissionEngine, "_probe_http_healthy", return_value=(True, 200, "")),
            mock.patch.object(MissionEngine, "_probe_preview_router", return_value=(True, "ok")),
        ):
            created = engine.create_mission(
                target_url="https://shop.example.org",
                title="Shop",
                preview_subdomain="Cửa Hàng",
                auto_start=False,
            )
            mid = created["mission"]["id"]
            sub = created["mission"]["config"]["preview_subdomain"]
            self.assertRegex(sub, r"^p-cua-hang-[a-z0-9]{5}$")
            self.assertEqual(created["mission"]["config"]["preview_url"], f"https://{sub}.mexxai.com")
            # Must NOT publish on create!
            self.assertFalse(self.routes_file.exists())

            ws = Path(created["mission"]["workspace_path"])
            (ws / "package.json").write_text('{"name":"shop","scripts":{"build":"echo ok"}}', encoding="utf-8")

            # dry_run must NOT write preview-routes.json
            dry = engine.deploy_mission_preview(mid, subdomain=sub, port=3255, attach_mexxai_tunnel=True, dry_run=True)
            self.assertTrue(dry["ok"])
            self.assertEqual(dry["deployment"]["routing_mode"], "preview_router")
            self.assertEqual(dry["deployment"]["url"], f"https://{sub}.mexxai.com")
            self.assertFalse(self.routes_file.exists())

            # Real deploy with SF_ALLOW_PUBLIC_TUNNEL_MUTATION unset -> SUCCEEDS via preview_router!
            res = engine.deploy_mission_preview(mid, subdomain=sub, port=3255, attach_mexxai_tunnel=True, dry_run=False)
            self.assertTrue(res["ok"])
            self.assertEqual(res["deployment"]["routing_mode"], "preview_router")
            self.assertEqual(res["deployment"]["tunnel_action"], "preview_route_added")
            self.assertTrue(res["deployment"]["healthy"])
            self.assertEqual(self.cf_cfg.read_text(encoding="utf-8"), self.original_yml)
            self.assertFalse(any("cloudflared" in " ".join(c) for c in called_cmds))
            loaded = prs.load_preview_routes(self.routes_file)
            self.assertEqual(loaded[f"{sub}.mexxai.com"]["port"], 3255)

            # Plain production host & exact pinned p-* host still fail closed!
            with self.assertRaises(ValueError) as ctx_prod:
                engine.deploy_mission_preview(mid, subdomain="marketing", attach_mexxai_tunnel=True, dry_run=True)
            self.assertIn("SF_ALLOW_PUBLIC_TUNNEL_MUTATION=0", str(ctx_prod.exception))

            with self.assertRaises(ValueError) as ctx_pin:
                engine.deploy_mission_preview(mid, subdomain="p-pinned-12345", attach_mexxai_tunnel=True, dry_run=True)
            self.assertIn("SF_ALLOW_PUBLIC_TUNNEL_MUTATION=0", str(ctx_pin.exception))

            # Trying to bind a port owned by static cloudflared config (3242) must fail
            with self.assertRaises(ValueError):
                engine.deploy_mission_preview(mid, subdomain=sub, port=3242, attach_mexxai_tunnel=True, dry_run=True)

            # Second mission cannot steal first mission's reserved subdomain
            created2 = engine.create_mission(
                target_url="https://shop2.example.org",
                title="Shop 2",
                preview_subdomain=sub,
                auto_start=False,
            )
            mid2 = created2["mission"]["id"]
            sub2 = created2["mission"]["config"]["preview_subdomain"]
            self.assertNotEqual(sub2, sub)
            ws2 = Path(created2["mission"]["workspace_path"])
            (ws2 / "package.json").write_text('{"name":"shop2","scripts":{"build":"echo ok"}}', encoding="utf-8")
            with self.assertRaises(ValueError):
                engine.deploy_mission_preview(mid2, subdomain=sub, attach_mexxai_tunnel=True, dry_run=True)


class TestPreviewRouterNodeProcess(unittest.TestCase):
    def test_refuses_non_loopback_bind(self) -> None:
        node_bin = shutil.which("node")
        if not node_bin:
            self.skipTest("node binary not available")
        res = subprocess.run(
            [node_bin, str(DASHBOARD_DIR / "preview_router.mjs")],
            env={"PATH": os.environ.get("PATH", "/opt/homebrew/bin:/usr/bin:/bin"), "SF_PREVIEW_ROUTER_BIND": "0.0.0.0"},
            capture_output=True,
            text=True,
            timeout=5,
        )
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("non-loopback", res.stderr.lower())

    def test_http_forwarding_isolation_and_hot_reload(self) -> None:
        node_bin = shutil.which("node")
        if not node_bin:
            self.skipTest("node binary not available")
        try:
            upstream_port = _pick_ephemeral_port()
            isolated_port = _pick_ephemeral_port()
            router_port = _pick_ephemeral_port()
        except OSError as exc:
            self.skipTest(f"loopback socket bind unavailable in environment: {exc}")

        class _EchoHandler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                return

            def do_GET(self):
                body = json.dumps({
                    "path": self.path,
                    "host": self.headers.get("Host"),
                    "cookie": self.headers.get("Cookie") or "",
                    "xfp": self.headers.get("X-Forwarded-Proto") or "",
                    "xfh": self.headers.get("X-Forwarded-Host") or "",
                    "loop": self.headers.get("X-SF-Preview-Router") or "",
                }).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Set-Cookie", "app_sid=ok123; Path=/; HttpOnly")
                self.send_header("Set-Cookie", "toss=bad; Domain=.mexxai.com; Path=/")
                self.send_header("Set-Cookie", "self_ok=1; Domain=p-demo-abcde.mexxai.com; Path=/")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        upstream = ThreadingHTTPServer(("127.0.0.1", upstream_port), _EchoHandler)
        t = threading.Thread(target=upstream.serve_forever, daemon=True)
        t.start()
        isolated_upstream = ThreadingHTTPServer(("127.0.0.1", isolated_port), _EchoHandler)
        t_iso = threading.Thread(target=isolated_upstream.serve_forever, daemon=True)
        t_iso.start()

        tmp = tempfile.TemporaryDirectory(prefix="sf_pr_node_", dir=_make_temp_base())
        proc = None
        try:
            tmp_p = Path(tmp.name)
            routes_file = tmp_p / "routes.json"
            cf_cfg = tmp_p / "config.yml"
            cf_cfg.write_text(
                f"tunnel: test\ningress:\n  - hostname: prod.mexxai.com\n    service: http://127.0.0.1:{upstream_port + 1}\n  - service: http_status:404\n",
                encoding="utf-8",
            )
            routes_file.write_text(
                json.dumps({
                    "version": 1,
                    "routes": {
                        "p-demo-abcde.mexxai.com": {"port": upstream_port, "mission_id": "m1"},
                        "p-tamper-cfport.mexxai.com": {"port": upstream_port + 1, "mission_id": "m2"},
                        "p-tamper-badp.mexxai.com": {"port": 3456, "mission_id": "m3"},
                        "prod.mexxai.com": {"port": upstream_port, "mission_id": "m4"},
                    },
                }),
                encoding="utf-8",
            )
            env = {
                "PATH": os.environ.get("PATH", "/opt/homebrew/bin:/usr/bin:/bin"),
                "SF_PREVIEW_ROUTER_BIND": "127.0.0.1",
                "SF_PREVIEW_ROUTER_PORT": str(router_port),
                "SF_PREVIEW_PORT": str(isolated_port),
                "SF_PREVIEW_ROUTER_DOMAIN": "mexxai.com",
                "SF_PREVIEW_ROUTES_FILE": str(routes_file),
                "SF_CLOUDFLARED_CONFIG": str(cf_cfg),
                "SF_PREVIEW_PORT_MIN": str(min(3240, upstream_port)),
                "SF_PREVIEW_PORT_MAX": str(max(3299, upstream_port + 2)),
            }
            proc = subprocess.Popen(
                [node_bin, str(DASHBOARD_DIR / "preview_router.mjs")],
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )

            def _req(host: str, path: str = "/", extra: dict[str, str] | None = None):
                conn = http.client.HTTPConnection("127.0.0.1", router_port, timeout=3)
                try:
                    hdrs = {"Host": host}
                    if extra:
                        hdrs.update(extra)
                    conn.request("GET", path, headers=hdrs)
                    resp = conn.getresponse()
                    return resp.status, resp.getheaders(), resp.read()
                finally:
                    conn.close()

            ready = False
            for _ in range(30):
                if proc.poll() is not None:
                    break
                try:
                    st, _, body = _req(f"127.0.0.1:{router_port}", "/__sf_preview_router_health")
                    if st == 200 and json.loads(body).get("ok") is True:
                        ready = True
                        break
                except OSError:
                    time.sleep(0.1)
            self.assertTrue(ready, f"Router failed to start: stderr={proc.stderr.read().decode() if proc.poll() is not None else ''}")

            # 1. Valid preview route forwards cleanly and sanitizes cookies
            st, hdrs, body = _req(
                "p-demo-abcde.mexxai.com",
                "/hello?a=1",
                {"Cookie": "sf_session=SECRET; app_sid=keep; sf_preview_ticket=TOK", "X-Forwarded-Proto": "https"},
            )
            self.assertEqual(st, 200)
            data = json.loads(body)
            self.assertEqual(data["path"], "/hello?a=1")
            self.assertEqual(data["host"], "p-demo-abcde.mexxai.com")
            self.assertEqual(data["xfp"], "https")
            self.assertEqual(data["cookie"], "app_sid=keep")
            self.assertEqual(data["loop"], "1")
            hdr_dict = {}
            for k, v in hdrs:
                hdr_dict.setdefault(k.lower(), []).append(v)
            self.assertEqual(hdr_dict.get("x-robots-tag"), ["noindex, nofollow"])
            set_cookies = hdr_dict.get("set-cookie", [])
            self.assertFalse(any(".mexxai.com" in c and "p-demo-abcde.mexxai.com" not in c for c in set_cookies), set_cookies)
            self.assertTrue(any("toss=bad" in c for c in set_cookies), set_cookies)
            self.assertTrue(any("Domain=p-demo-abcde.mexxai.com" in c for c in set_cookies), set_cookies)

            # 2. Tampered / unknown / reserved hosts return 404
            for bad_host in (
                "unknown.mexxai.com",
                "prod.mexxai.com",
                "p-tamper-cfport.mexxai.com",
                "p-tamper-badp.mexxai.com",
            ):
                st_b, _, _ = _req(bad_host, "/")
                self.assertEqual(st_b, 404, f"{bad_host} must return 404")

            # 2b. `p-<port>.mexxai.com` delegates to the isolated preview listener (:3457),
            # keeping `sf_preview_ticket` while still stripping `sf_session`.
            st_iso, _, body_iso = _req(
                "p-3000.mexxai.com",
                "/iframe",
                {"Cookie": "sf_session=SECRET; sf_preview_ticket=TOK123", "X-Forwarded-Proto": "https"},
            )
            self.assertEqual(st_iso, 200)
            iso_data = json.loads(body_iso)
            self.assertEqual(iso_data["host"], "p-3000.mexxai.com")
            self.assertEqual(iso_data["cookie"], "sf_preview_ticket=TOK123")

            # 3. External host cannot hit health endpoint directly (forwarded to upstream instead -> /__sf_preview_router_health echoed, or 404 for unknown)
            st_hu, _, _ = _req("unknown.mexxai.com", "/__sf_preview_router_health")
            self.assertEqual(st_hu, 404)

            # 4. Loop detection returns 508
            st_loop, _, _ = _req("p-demo-abcde.mexxai.com", "/", {"X-SF-Preview-Router": "1"})
            self.assertEqual(st_loop, 508)

            # 5. Hot-reload via atomic rename
            time.sleep(0.05)
            tmp_file = tmp_p / "routes.json.tmp"
            tmp_file.write_text(
                json.dumps({"version": 1, "routes": {"p-fresh-99999.mexxai.com": {"port": upstream_port, "mission_id": "m5"}}}),
                encoding="utf-8",
            )
            os.replace(tmp_file, routes_file)
            st_old, _, _ = _req("p-demo-abcde.mexxai.com", "/")
            st_new, _, _ = _req("p-fresh-99999.mexxai.com", "/")
            self.assertEqual(st_old, 404)
            self.assertEqual(st_new, 200)
        finally:
            if proc is not None:
                if proc.poll() is None:
                    proc.terminate()
                    try:
                        proc.wait(timeout=3)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                if proc.stdout:
                    proc.stdout.close()
                if proc.stderr:
                    proc.stderr.close()
            upstream.shutdown()
            upstream.server_close()
            isolated_upstream.shutdown()
            isolated_upstream.server_close()
            tmp.cleanup()


if __name__ == "__main__":
    unittest.main()
