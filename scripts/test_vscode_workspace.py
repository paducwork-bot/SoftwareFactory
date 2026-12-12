#!/usr/bin/env python3
"""
Tests for SoftwareFactory VS Code Workspace Backend API & Dashboard Server Routes.
Covers path traversal/symlink guards, secret blocking, CRUD, search, git diff/log,
scoped terminal execution, SPA routes, and CSRF enforcement.
"""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from email.message import Message
from pathlib import Path
from unittest import mock

SF_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(SF_ROOT / "dashboard"))
sys.path.insert(0, str(SF_ROOT / "scripts"))

import server as dash_server  # noqa: E402
import workspace_api  # noqa: E402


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
    if method == "GET":
        h.do_GET()
    elif method == "POST":
        h.do_POST()
    return status_holder[0], resp_headers, buf.getvalue()


def _make_git_project(root: Path) -> Path:
    proj = root / "demo-proj"
    proj.mkdir(parents=True)
    (proj / "README.md").write_text("# Demo Project\n\nHello world\n", encoding="utf-8")
    (proj / "src").mkdir()
    (proj / "src" / "app.ts").write_text("export function greet(name: string) {\n  return `Hi ${name}`;\n}\n", encoding="utf-8")
    (proj / ".env").write_text("SECRET_TOKEN=supersecret\n", encoding="utf-8")
    (proj / ".env.local").write_text("LOCAL_KEY=localonly\n", encoding="utf-8")
    (proj / ".env.example").write_text("SECRET_TOKEN=\n", encoding="utf-8")
    (proj / "private.key").write_text("-----BEGIN PRIVATE KEY-----\n", encoding="utf-8")
    (proj / "node_modules").mkdir()
    (proj / "node_modules" / "pkg.js").write_text("module.exports = 1;\n", encoding="utf-8")
    (proj / "bin.dat").write_bytes(b"\x00\x01\x02binary")

    git_bin = workspace_api._GIT_BIN
    subprocess.run([git_bin, "init", "-b", "main"], cwd=str(proj), check=True, capture_output=True)
    subprocess.run([git_bin, "config", "user.email", "test@example.com"], cwd=str(proj), check=True, capture_output=True)
    subprocess.run([git_bin, "config", "user.name", "Tester"], cwd=str(proj), check=True, capture_output=True)
    subprocess.run([git_bin, "add", "README.md", "src/app.ts", ".env.example"], cwd=str(proj), check=True, capture_output=True)
    subprocess.run([git_bin, "commit", "-m", "init demo project"], cwd=str(proj), check=True, capture_output=True)
    return proj


class TestWorkspaceApiUnit(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="sf_ws_test_")
        self.tmp_root = Path(self._tmp.name)
        self.proj = _make_git_project(self.tmp_root)

    def tearDown(self):
        self._tmp.cleanup()

    def test_security_path_traversal_and_secrets_blocked(self):
        outside = self.tmp_root / "outside.txt"
        outside.write_text("secret outside", encoding="utf-8")
        escape_link = self.proj / "escape.txt"
        os.symlink(outside, escape_link)

        for bad in ("../outside.txt", "/etc/passwd", "escape.txt", "private.key", ".git/config", "src/../../outside.txt"):
            res = workspace_api.workspace_read_file(self.proj, bad)
            self.assertFalse(res.get("ok"), f"Expected blocked read for {bad}: {res}")

        # .env, .env.local, and .env.example should be readable & editable like VS Code
        for env_name, expected_frag in (
            (".env", "SECRET_TOKEN=supersecret"),
            (".env.local", "LOCAL_KEY=localonly"),
            (".env.example", "SECRET_TOKEN="),
        ):
            ok_env = workspace_api.workspace_read_file(self.proj, env_name)
            self.assertTrue(ok_env.get("ok"), f"Expected readable {env_name}: {ok_env}")
            self.assertEqual(ok_env["language"], "dotenv")
            self.assertIn(expected_frag, ok_env["content"])

        saved_env = workspace_api.workspace_save_file(
            self.proj, ".env.local", "LOCAL_KEY=updated_local\n"
        )
        self.assertTrue(saved_env.get("ok"), saved_env)
        self.assertEqual((self.proj / ".env.local").read_text(encoding="utf-8"), "LOCAL_KEY=updated_local\n")

    def test_tree_listing_sorting_and_git_flags(self):
        (self.proj / "README.md").write_text("# Demo Project\n\nModified line\n", encoding="utf-8")
        (self.proj / "notes.md").write_text("Untracked file\n", encoding="utf-8")

        res = workspace_api.workspace_tree(self.proj, "", depth=2)
        self.assertTrue(res["ok"])
        self.assertEqual(res["root_path"], str(self.proj.resolve()))
        names = [e["name"] for e in res["entries"]]
        # Folders come before files; .git hidden
        self.assertNotIn(".git", names)
        self.assertLess(names.index("src"), names.index("README.md"))

        by_path = {e["path"]: e for e in res["entries"]}
        self.assertTrue(by_path["node_modules"]["ignored"])
        self.assertFalse(by_path[".env"]["protected"])
        self.assertTrue(by_path[".env"]["sensitive"])
        self.assertFalse(by_path[".env.example"]["sensitive"])
        self.assertTrue(by_path["private.key"]["protected"])
        self.assertEqual(by_path["README.md"]["git"], "M")
        self.assertEqual(by_path["notes.md"]["git"], "U")

    def test_read_save_conflict_and_binary(self):
        rd = workspace_api.workspace_read_file(self.proj, "src/app.ts")
        self.assertTrue(rd["ok"])
        self.assertEqual(rd["language"], "typescript")
        self.assertFalse(rd["binary"])

        # Save with stale expected_mtime_ms triggers conflict
        conflict = workspace_api.workspace_save_file(
            self.proj, "src/app.ts", "// changed\n", expected_mtime_ms=1000
        )
        self.assertFalse(conflict["ok"])
        self.assertTrue(conflict.get("conflict"))

        # Save with matching mtime succeeds atomically
        saved = workspace_api.workspace_save_file(
            self.proj, "src/app.ts", "export const x = 42;\n", expected_mtime_ms=rd["mtime_ms"]
        )
        self.assertTrue(saved["ok"])
        self.assertEqual((self.proj / "src" / "app.ts").read_text(encoding="utf-8"), "export const x = 42;\n")

        # Binary file detected cleanly
        bin_res = workspace_api.workspace_read_file(self.proj, "bin.dat")
        self.assertTrue(bin_res["ok"])
        self.assertTrue(bin_res["binary"])
        self.assertTrue(bin_res["readonly"])

    def test_create_rename_delete_crud(self):
        c1 = workspace_api.workspace_create_entry(self.proj, "docs/guide.md", kind="file", content="# Guide\n")
        self.assertTrue(c1["ok"])
        self.assertTrue((self.proj / "docs" / "guide.md").is_file())

        rn = workspace_api.workspace_rename_entry(self.proj, "docs/guide.md", "docs/manual.md")
        self.assertTrue(rn["ok"])
        self.assertFalse((self.proj / "docs" / "guide.md").exists())
        self.assertTrue((self.proj / "docs" / "manual.md").is_file())

        dl = workspace_api.workspace_delete_entry(self.proj, "docs/manual.md")
        self.assertTrue(dl["ok"])
        self.assertFalse((self.proj / "docs" / "manual.md").exists())

        # Copy / duplicate file & folder (including dotfiles + self-copy & protected guards)
        cp1 = workspace_api.workspace_copy_entry(self.proj, "src/app.ts", dest_dir="src")
        self.assertTrue(cp1["ok"], cp1)
        self.assertEqual(cp1["new_path"], "src/app copy.ts")
        self.assertTrue((self.proj / "src" / "app copy.ts").is_file())

        cp2 = workspace_api.workspace_copy_entry(self.proj, "src/app.ts", dest_dir="src")
        self.assertTrue(cp2["ok"], cp2)
        self.assertEqual(cp2["new_path"], "src/app copy 2.ts")

        cp_env = workspace_api.workspace_copy_entry(self.proj, ".env.local", dest_dir="")
        self.assertTrue(cp_env["ok"], cp_env)
        self.assertEqual(cp_env["new_path"], ".env.local copy")

        cp_dir = workspace_api.workspace_copy_entry(self.proj, "src", dest_dir="")
        self.assertTrue(cp_dir["ok"], cp_dir)
        self.assertEqual(cp_dir["new_path"], "src copy")
        self.assertTrue((self.proj / "src copy" / "app.ts").is_file())

        # Cannot copy folder into itself or copy protected key
        bad_self = workspace_api.workspace_copy_entry(self.proj, "src", dest_dir="src")
        self.assertFalse(bad_self["ok"])
        bad_key = workspace_api.workspace_copy_entry(self.proj, "private.key", dest_dir="")
        self.assertFalse(bad_key["ok"])

        # Deleting project root is refused
        bad_del = workspace_api.workspace_delete_entry(self.proj, "")
        self.assertFalse(bad_del["ok"])

    def test_search_respects_exclusions(self):
        res = workspace_api.workspace_search(self.proj, "greet")
        self.assertTrue(res["ok"])
        self.assertTrue(any(m["path"] == "src/app.ts" for m in res["matches"]))

        # Secrets in .env must never leak via search (both rg and Python fallback)
        sec = workspace_api.workspace_search(self.proj, "supersecret")
        self.assertTrue(sec["ok"])
        self.assertEqual(sec["matches"], [])

        with mock.patch.object(workspace_api.shutil, "which", return_value=None):
            sec_py = workspace_api.workspace_search(self.proj, "supersecret")
            self.assertTrue(sec_py["ok"])
            self.assertEqual(sec_py["matches"], [])

    def test_git_status_diff_and_log(self):
        (self.proj / "README.md").write_text("# Demo Project\n\nUpdated!\n", encoding="utf-8")
        st = workspace_api.workspace_git_status(self.proj)
        self.assertTrue(st["ok"])
        self.assertTrue(st["is_git"])
        self.assertEqual(st["branch"], "main")
        self.assertTrue(any(c["path"] == "README.md" and c["code"] == "M" for c in st["changes"]))
        self.assertGreaterEqual(len(st["commits"]), 1)

        diff = workspace_api.workspace_git_diff(self.proj, "README.md")
        self.assertTrue(diff["ok"])
        self.assertIn("+Updated!", diff["diff"])

        flog = workspace_api.workspace_git_file_log(self.proj, "README.md")
        self.assertTrue(flog["ok"])
        self.assertEqual(len(flog["commits"]), 1)

    def test_terminal_exec_and_cd_sandbox(self):
        r1 = workspace_api.workspace_terminal_exec(self.proj, "echo hello-vsc")
        self.assertTrue(r1["ok"])
        self.assertEqual(r1["exit_code"], 0)
        self.assertIn("hello-vsc", r1["stdout"])

        r_cd = workspace_api.workspace_terminal_exec(self.proj, "cd src")
        self.assertTrue(r_cd["ok"])
        self.assertEqual(r_cd["exit_code"], 0)
        self.assertEqual(r_cd["cwd"], "src")

        r_esc = workspace_api.workspace_terminal_exec(self.proj, "cd ..", rel_cwd="")
        self.assertTrue(r_esc["ok"])
        self.assertEqual(r_esc["exit_code"], 1)
        self.assertIn("blocked", r_esc["stderr"].lower())


class TestWorkspaceServerRoutes(unittest.TestCase):
    def test_spa_routes_and_static_allowlist(self):
        self.assertTrue(dash_server.DashboardHandler._is_spa_route("/workspace"))
        self.assertTrue(dash_server.DashboardHandler._is_spa_route("/workspace/onlydict"))
        self.assertTrue(dash_server.DashboardHandler._is_spa_route("/workspace/language-extension"))
        self.assertTrue(dash_server.DashboardHandler._is_allowed_static_path("/static/vscode-workspace.js"))
        self.assertTrue(dash_server.DashboardHandler._is_allowed_static_path("/static/vscode-workspace.css"))

    def test_http_endpoints_and_csrf(self):
        tmp = tempfile.TemporaryDirectory(prefix="sf_ws_http_")
        proj = _make_git_project(Path(tmp.name))
        secret = "ws_test_secret"
        token = dash_server._make_session_token(secret)
        auth_headers = {
            "Host": "127.0.0.1:3456",
            "Origin": "http://127.0.0.1:3456",
            "Cookie": f"{dash_server.SESSION_COOKIE_NAME}={token}",
            "X-SF-Requested-With": "SoftwareFactory",
            "Content-Type": "application/json",
        }
        try:
            with (
                mock.patch.object(dash_server, "_resolve_safe_project", side_effect=lambda name: proj if name == "demo-proj" else None),
                mock.patch.object(dash_server, "_load_auth_config", return_value=("pw", secret)),
            ):
                # 1) Unauthenticated GET tree -> 401
                st, _, _ = _dispatch_handler(dash_server.DashboardHandler, "GET", "/api/workspace/demo-proj/tree")
                self.assertEqual(st, 401)

                # 2) Authenticated GET tree -> 200
                st, _, body = _dispatch_handler(
                    dash_server.DashboardHandler, "GET", "/api/workspace/demo-proj/tree", headers=auth_headers
                )
                self.assertEqual(st, 200, body)
                data = json.loads(body)
                self.assertTrue(data["ok"])
                self.assertTrue(any(e["path"] == "README.md" for e in data["entries"]))

                # 3) Authenticated GET file -> 200 (including .env)
                st, _, body = _dispatch_handler(
                    dash_server.DashboardHandler, "GET", "/api/workspace/demo-proj/file?path=README.md", headers=auth_headers
                )
                self.assertEqual(st, 200, body)
                self.assertEqual(json.loads(body)["language"], "markdown")

                st, _, body = _dispatch_handler(
                    dash_server.DashboardHandler, "GET", "/api/workspace/demo-proj/file?path=.env", headers=auth_headers
                )
                self.assertEqual(st, 200, body)
                self.assertEqual(json.loads(body)["language"], "dotenv")

                # 3b) /api/projects/<slug>/files hides .env by default, includes with include_env=1
                st, _, body = _dispatch_handler(
                    dash_server.DashboardHandler, "GET", "/api/projects/demo-proj/files?limit=50", headers=auth_headers
                )
                self.assertEqual(st, 200, body)
                self.assertNotIn(".env", json.loads(body)["files"])

                st, _, body = _dispatch_handler(
                    dash_server.DashboardHandler, "GET", "/api/projects/demo-proj/files?limit=50&include_env=1", headers=auth_headers
                )
                self.assertEqual(st, 200, body)
                self.assertIn(".env", json.loads(body)["files"])
                self.assertNotIn("private.key", json.loads(body)["files"])

                # 4) Authenticated GET search & git -> 200
                st, _, body = _dispatch_handler(
                    dash_server.DashboardHandler, "GET", "/api/workspace/demo-proj/search?q=greet", headers=auth_headers
                )
                self.assertEqual(st, 200, body)
                self.assertTrue(json.loads(body)["matches"])

                st, _, body = _dispatch_handler(
                    dash_server.DashboardHandler, "GET", "/api/workspace/demo-proj/git", headers=auth_headers
                )
                self.assertEqual(st, 200, body)
                self.assertEqual(json.loads(body)["branch"], "main")

                # 5) POST save WITHOUT CSRF header -> 403
                no_csrf = {k: v for k, v in auth_headers.items() if k != "X-SF-Requested-With"}
                st, _, _ = _dispatch_handler(
                    dash_server.DashboardHandler,
                    "POST",
                    "/api/workspace/demo-proj/file/save",
                    headers=no_csrf,
                    body=json.dumps({"path": "README.md", "content": "hi"}).encode(),
                )
                self.assertEqual(st, 403)

                # 6) POST save WITH CSRF header -> 200
                st, _, body = _dispatch_handler(
                    dash_server.DashboardHandler,
                    "POST",
                    "/api/workspace/demo-proj/file/save",
                    headers=auth_headers,
                    body=json.dumps({"path": "README.md", "content": "# Updated via HTTP\n"}).encode(),
                )
                self.assertEqual(st, 200, body)
                self.assertTrue(json.loads(body)["ok"])
                self.assertEqual((proj / "README.md").read_text(encoding="utf-8"), "# Updated via HTTP\n")

                # 6b) POST copy WITH CSRF header -> 201
                st, _, body = _dispatch_handler(
                    dash_server.DashboardHandler,
                    "POST",
                    "/api/workspace/demo-proj/file/copy",
                    headers=auth_headers,
                    body=json.dumps({"old_path": "README.md", "dest_dir": ""}).encode(),
                )
                self.assertEqual(st, 201, body)
                cp_data = json.loads(body)
                self.assertTrue(cp_data["ok"])
                self.assertEqual(cp_data["new_path"], "README copy.md")
                self.assertTrue((proj / "README copy.md").is_file())

                # 7) POST terminal exec WITH CSRF -> 200
                st, _, body = _dispatch_handler(
                    dash_server.DashboardHandler,
                    "POST",
                    "/api/workspace/demo-proj/terminal/exec",
                    headers=auth_headers,
                    body=json.dumps({"command": "echo ok-http"}).encode(),
                )
                self.assertEqual(st, 200, body)
                self.assertIn("ok-http", json.loads(body)["stdout"])
        finally:
            tmp.cleanup()


if __name__ == "__main__":
    unittest.main(verbosity=2)
