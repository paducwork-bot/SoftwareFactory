#!/usr/bin/env python3
"""Unit tests for external project linking and `.sfignore` pruning in SoftwareFactory."""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SF_ROOT = Path(__file__).resolve().parent.parent
for _p in (str(SF_ROOT / "scripts"), str(SF_ROOT / "dashboard")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import cli_adapters  # noqa: E402
import factory_health as fh  # noqa: E402
import project_scanner  # noqa: E402
import server as dash_server  # noqa: E402
import sf_project_ai  # noqa: E402
from routes import projects as project_routes  # noqa: E402


def _make_factory(root: Path, projects_yaml: str = "") -> None:
    for rel in (
        "projects/tools",
        "projects/products",
        "archive",
        "sandbox",
        "releases",
        "dashboard/data",
        "standards",
        "knowledge-base/lessons-learned",
        "knowledge-base/patterns",
        "shared/chrome-profiles",
        "shared/agent-config/base-project-os/verification/features",
    ):
        (root / rel).mkdir(parents=True, exist_ok=True)
    (root / "dashboard/index.html").write_text("<html></html>", encoding="utf-8")
    for i in range(5):
        (root / f"standards/std-{i}.md").write_text(f"# Std {i}\n", encoding="utf-8")
    (root / "knowledge-base/lessons-learned/2026-12_ok.md").write_text("# Ok\n", encoding="utf-8")
    (root / "factory.yaml").write_text(
        "factory:\n"
        '  name: "TestFactory"\n'
        "\n"
        "projects:\n"
        f"{projects_yaml}\n"
        "cleanup:\n"
        "  sandbox_ttl_days: 30\n",
        encoding="utf-8",
    )


def _make_external_video_dir(ext_dir: Path) -> None:
    (ext_dir / "project-os/verification/features").mkdir(parents=True, exist_ok=True)
    (ext_dir / "README.md").write_text("# VideoContent\n", encoding="utf-8")
    (ext_dir / ".gitignore").write_text("labs/*\n.env\n", encoding="utf-8")
    (ext_dir / ".sfignore").write_text("# heavy\nlabs\nmedia\n", encoding="utf-8")
    (ext_dir / "project-os/README.md").write_text("# OS\n", encoding="utf-8")
    (ext_dir / "project-os/context.md").write_text("# Context\nVideo studio context documentation for testing.\n", encoding="utf-8")
    (ext_dir / "project-os/architecture.md").write_text("# Architecture\nThree-plane layout architecture documentation.\n", encoding="utf-8")
    (ext_dir / "project-os/current-state.md").write_text("# State\nUpdated: 2026-12-17\n", encoding="utf-8")
    (ext_dir / "project-os/verification/README.md").write_text("# Ver\n", encoding="utf-8")
    (ext_dir / "project-os/verification/feature-index.json").write_text(
        json.dumps({"version": 1, "features": []}) + "\n", encoding="utf-8"
    )


class ExternalProjectSecurityTests(unittest.TestCase):
    def test_resolve_manifest_project_path_guards(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vol = Path(tmp).resolve()
            sf_root = vol / "Documents/SoftwareFactory"
            sf_root.mkdir(parents=True)
            ext_ok = vol / "Documents/VideoContent"
            ext_ok.mkdir(parents=True)
            ext_link = vol / "Documents/VideoLink"
            ext_link.symlink_to(ext_ok)
            sys_dir = vol / "System/Secret"
            sys_dir.mkdir(parents=True)
            inside_shared = sf_root / "shared"
            inside_shared.mkdir(parents=True)

            with mock.patch.dict(os.environ, {"SF_STORAGE_VOLUME": str(vol)}):
                res, is_ext = fh.resolve_manifest_project_path(sf_root, str(ext_ok))
                self.assertEqual(res, ext_ok)
                self.assertTrue(is_ext)

                for bad in (
                    str(ext_link),          # symlink
                    str(sf_root),           # sf_root itself
                    str(sf_root.parent),    # ancestor of sf_root
                    str(vol),               # volume root
                    str(sys_dir),           # forbidden volume dir
                    str(inside_shared),     # absolute path inside sf_root
                    str(Path.home()),       # home dir
                    "/etc",                 # system root
                    f"{ext_ok}/../VideoContent",  # traversal
                    "",                     # empty
                ):
                    with self.subTest(bad=bad):
                        r, flag = fh.resolve_manifest_project_path(sf_root, bad)
                        self.assertIsNone(r)
                        self.assertFalse(flag)

            with tempfile.TemporaryDirectory() as outside_tmp:
                outside = Path(outside_tmp).resolve() / "Other"
                outside.mkdir()
                with mock.patch.dict(os.environ, {"SF_STORAGE_VOLUME": str(vol)}):
                    r, flag = fh.resolve_manifest_project_path(sf_root, str(outside))
                    self.assertIsNone(r)
                    self.assertFalse(flag)


class ExternalProjectDiscoveryAndIgnoreTests(unittest.TestCase):
    def test_discovery_slug_resolution_and_disk_rollup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            sf_root = base / "Documents/SoftwareFactory"
            ext_dir = base / "Documents/VideoContent"
            _make_external_video_dir(ext_dir)
            (ext_dir / "media").mkdir()
            (ext_dir / "media/sample.bin").write_bytes(b"x" * 4096)
            missing_ext = base / "Documents/MissingVideo"

            _make_factory(
                sf_root,
                projects_yaml=(
                    "  video-content:\n"
                    "    category: media\n"
                    "    status: active\n"
                    f"    path: {ext_dir}\n"
                    "    tech: [python, ffmpeg]\n"
                    '    description: "External video studio"\n'
                    "  ghost-video:\n"
                    "    category: media\n"
                    "    status: paused\n"
                    f"    path: {missing_ext}\n"
                ),
            )

            with mock.patch.dict(os.environ, {"SF_STORAGE_VOLUME": str(base)}):
                self.assertEqual(fh.resolve_project_dir(sf_root, "video-content"), ext_dir)
                report = fh.evaluate_factory_health(sf_root, include_disk=True)
                by_name = {p["name"]: p for p in report["projects"]}
                self.assertIn("video-content", by_name)
                self.assertNotIn("VideoContent", by_name)
                vc = by_name["video-content"]
                self.assertTrue(vc["external"])
                self.assertTrue(vc["registered"])
                self.assertEqual(vc["category"], "media")
                g0 = {c["id"]: c["pass"] for c in vc["gates"]["G0"]["checks"]}
                self.assertTrue(g0["naming_convention"])
                self.assertTrue(g0["registered_in_manifest"])

                drift = report["manifest_drift"]
                self.assertEqual([x["name"] for x in drift["phantom"]], ["ghost-video"])
                self.assertEqual(drift["unregistered"], [])
                self.assertEqual(drift["path_mismatch"], [])
                self.assertIn("external_projects", report["disk"])
                self.assertEqual(report["disk"]["projects"], "0K")

                # Direct evaluate_project by path also maps PascalCase folder back to manifest slug
                direct = fh.evaluate_project(sf_root, ext_dir, include_disk=False)
                self.assertEqual(direct["name"], "video-content")
                self.assertTrue(direct["external"])

    def test_sfignore_prunes_root_heavy_dirs_only(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proj = Path(tmp).resolve() / "VideoContent"
            _make_external_video_dir(proj)
            (proj / "labs/repo-a").mkdir(parents=True)
            (proj / "labs/repo-a/test_fake.py").write_text("assert True\n", encoding="utf-8")
            (proj / "labs/repo-a/eslint.config.js").write_text("export default [];\n", encoding="utf-8")
            (proj / "labs/repo-a/package.json").write_text('{"name":"repo-a"}\n', encoding="utf-8")
            (proj / "studio/labs").mkdir(parents=True)
            (proj / "studio/labs/real.py").write_text("x = 1\n", encoding="utf-8")

            sig = fh.inspect_engineering_signals(proj)
            self.assertFalse(sig["has_tests"])
            self.assertFalse(sig["has_linting"])

            scanned = {p.relative_to(proj).as_posix() for p in project_scanner._walk_project_files(proj)}
            self.assertNotIn("labs/repo-a/package.json", scanned)
            self.assertIn("studio/labs/real.py", scanned)

            indexed = {rel for rel, _ in project_routes._list_project_files_cached("video-content", proj, include_env=False)}
            self.assertNotIn("labs/repo-a/package.json", indexed)
            self.assertIn("studio/labs/real.py", indexed)

            manifests = {Path(p).relative_to(proj).as_posix() for p, _ in dash_server._iter_project_manifests(proj)}
            self.assertNotIn("labs/repo-a/package.json", manifests)


class DashboardAndCliBoundaryTests(unittest.TestCase):
    def test_dashboard_cli_adapters_and_sf_ai_boundaries(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            sf_root = base / "Documents/SoftwareFactory"
            ext_dir = base / "Documents/VideoContent"
            other_ext = base / "Documents/Unregistered"
            _make_external_video_dir(ext_dir)
            (ext_dir / ".env").write_text("SECRET=1\n", encoding="utf-8")
            other_ext.mkdir(parents=True)
            (other_ext / "note.md").write_text("nope\n", encoding="utf-8")

            _make_factory(
                sf_root,
                projects_yaml=(
                    "  video-content:\n"
                    "    category: media\n"
                    "    status: active\n"
                    f"    path: {ext_dir}\n"
                ),
            )
            (sf_root / "projects/tools/escape").symlink_to(ext_dir)

            with (
                mock.patch.dict(os.environ, {"SF_STORAGE_VOLUME": str(base)}),
                mock.patch.object(dash_server, "SF_ROOT", sf_root),
                mock.patch.object(cli_adapters, "SF_ROOT", sf_root),
            ):
                self.assertEqual(dash_server._resolve_safe_project("video-content"), ext_dir)
                self.assertIsNone(dash_server._resolve_safe_project("Unregistered"))
                self.assertIsNone(dash_server._resolve_safe_project("escape"))

                ok_read = dash_server.api_read_file(str(ext_dir / "README.md"))
                self.assertTrue(ok_read.get("ok"), ok_read)
                self.assertFalse(dash_server.api_read_file(str(ext_dir / ".env")).get("ok", True))
                self.assertFalse(dash_server.api_read_file(str(other_ext / "note.md")).get("ok", True))

                self.assertEqual(cli_adapters._validate_cwd(str(ext_dir)), ext_dir)
                sub = ext_dir / "project-os"
                self.assertEqual(cli_adapters._validate_cwd(str(sub)), sub)
                with self.assertRaises(ValueError):
                    cli_adapters._validate_cwd(str(other_ext))
                ws_ids = [w["id"] for w in cli_adapters.list_workspaces()]
                self.assertIn("video-content", ws_ids)
                self.assertEqual(fh.find_project_slug_for_path(sf_root, sub), "video-content")

                db_path = base / "factory.db"
                con = sqlite3.connect(db_path)
                con.execute("CREATE TABLE projects_ref (slug, canonical_path, status)")
                con.executemany(
                    "INSERT INTO projects_ref VALUES (?,?,?)",
                    [
                        ("video-content", str(ext_dir), "active"),
                        ("rogue", str(other_ext), "active"),
                        ("escape", "projects/tools/escape", "active"),
                    ],
                )
                con.commit()
                con.close()
                self.assertEqual(sf_project_ai.project_path("video-content", db_path, sf_root), ext_dir)
                for bad in ("rogue", "escape"):
                    with self.assertRaises(ValueError):
                        sf_project_ai.project_path(bad, db_path, sf_root)

    def test_factory_cli_external_lifecycle(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            sf_root = base / "Documents/SoftwareFactory"
            ext_dir = base / "Documents/VideoContent"
            _make_external_video_dir(ext_dir)
            _make_factory(
                sf_root,
                projects_yaml=(
                    "  video-content:\n"
                    "    category: media\n"
                    "    status: active\n"
                    f"    path: {ext_dir}\n"
                ),
            )
            (sf_root / "scripts").mkdir()
            (sf_root / "scripts/factory_health.py").symlink_to(SF_ROOT / "scripts/factory_health.py")

            env = {**os.environ, "SF_ROOT": str(sf_root), "SF_STORAGE_VOLUME": str(base)}
            cli = SF_ROOT / "scripts/factory-cli.sh"

            def run_sf(snippet: str) -> subprocess.CompletedProcess[str]:
                return subprocess.run(
                    ["bash", "-c", f'source "{cli}" && {snippet}'],
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=15,
                )

            ls_res = run_sf("sf list --active")
            self.assertEqual(ls_res.returncode, 0, ls_res.stderr)
            self.assertIn("video-content", ls_res.stdout)
            self.assertIn("external", ls_res.stdout)

            cd_res = run_sf("sf cd video-content && pwd")
            self.assertEqual(cd_res.returncode, 0, cd_res.stderr)
            self.assertIn(str(ext_dir), cd_res.stdout)

            pause_res = run_sf("sf pause video-content")
            self.assertEqual(pause_res.returncode, 0, pause_res.stderr)
            act_res = run_sf("sf activate video-content")
            self.assertEqual(act_res.returncode, 0, act_res.stderr)
            manifest = fh.parse_factory_manifest(sf_root)
            self.assertEqual(manifest["projects"]["video-content"]["status"], "active")
            self.assertEqual(manifest["projects"]["video-content"]["path"], str(ext_dir))

            arch_res = run_sf("sf archive video-content")
            self.assertNotEqual(arch_res.returncode, 0)
            self.assertTrue(ext_dir.is_dir())

            # Also verify default real SF_STORAGE_VOLUME=/Volumes/WD_BLACK rejects System/Temp paths
            if str(ext_dir).startswith("/Volumes/WD_BLACK/System/"):
                r, flag = fh.resolve_manifest_project_path(sf_root, str(ext_dir))
                self.assertIsNone(r)
                self.assertFalse(flag)


if __name__ == "__main__":
    unittest.main()
