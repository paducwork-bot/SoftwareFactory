#!/usr/bin/env python3
"""Unit tests for scripts/factory_health.py (unified health, quality gates & scaffolder)."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import factory_health as fh  # noqa: E402


def _make_fake_factory(root: Path) -> None:
    """Create a minimal SoftwareFactory layout inside a temp dir."""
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
        "shared/templates/edge-service/src",
    ):
        (root / rel).mkdir(parents=True, exist_ok=True)

    (root / "dashboard/index.html").write_text("<html></html>", encoding="utf-8")
    for i in range(5):
        (root / f"standards/std-{i}.md").write_text(f"# Standard {i}\n", encoding="utf-8")
    (root / "knowledge-base/lessons-learned/2026-11_test.md").write_text("# Lesson\n", encoding="utf-8")

    base_pos = root / "shared/agent-config/base-project-os"
    (base_pos / "README.md").write_text("# Project OS\n", encoding="utf-8")
    (base_pos / "context.md").write_text("# Context\nProject: [Project Name]\nCategory: [learning | automation | ai | tools | products]\n", encoding="utf-8")
    (base_pos / "architecture.md").write_text("# Architecture\n[System diagram]\n", encoding="utf-8")
    (base_pos / "current-state.md").write_text("# Current State\nUpdated: [YYYY-MM-DD]\n", encoding="utf-8")
    (base_pos / "setup.md").write_text("# Setup\nRun pnpm install and pnpm dev.\n" + "x" * 40, encoding="utf-8")
    (base_pos / "engineering.md").write_text("# Engineering\nStrict TypeScript and tests required.\n" + "x" * 40, encoding="utf-8")
    (base_pos / "verification/README.md").write_text("# Verification\n", encoding="utf-8")
    (base_pos / "verification/feature-index.json").write_text(
        json.dumps({"version": 1, "features": []}, indent=2) + "\n", encoding="utf-8"
    )
    (root / "shared/templates/edge-service/template.json").write_text(
        json.dumps({"id": "edge-service", "tier": "phase-1", "tech": ["cloudflare-workers", "hono"]}) + "\n",
        encoding="utf-8",
    )
    (root / "shared/templates/edge-service/wrangler.jsonc").write_text('{"name":"starter"}\n', encoding="utf-8")
    (root / "shared/templates/edge-service/src/index.ts").write_text("export default {};\n", encoding="utf-8")

    (root / "factory.yaml").write_text(
        "factory:\n"
        '  name: "TestFactory"\n'
        "\n"
        "projects:\n"
        "  existing-app:\n"
        "    category: products\n"
        "    status: active\n"
        "    path: projects/products/existing-app\n"
        "    tech: [typescript]\n"
        '    description: "Existing product"\n'
        '    repo: ""\n'
        '    created: "2026-11"\n'
        "\n"
        "# ── Cleanup Rules ──\n"
        "cleanup:\n"
        "  sandbox_ttl_days: 30\n",
        encoding="utf-8",
    )


class ScaffoldAndManifestTests(unittest.TestCase):
    def test_scaffold_creates_feature_map_and_registers_in_manifest(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _make_fake_factory(root)

            res = fh.scaffold_project(
                sf_root=root,
                name="demo-worker",
                category="tools",
                template="cloudflare-worker",  # tests backward-compatible alias -> edge-service
                description="Demo worker",
            )
            self.assertTrue(res["ok"])
            self.assertEqual(res["template"], "edge-service")
            self.assertTrue(res["registered_in_manifest"])

            proj = root / "projects/tools/demo-worker"
            self.assertTrue((proj / "project-os/verification/feature-index.json").is_file())
            self.assertTrue((proj / "project-os/verification/README.md").is_file())
            self.assertTrue((proj / "wrangler.jsonc").is_file())
            self.assertTrue((proj / ".gitignore").is_file())
            self.assertFalse((proj / "template.json").exists())

            manifest = fh.parse_factory_manifest(root)
            self.assertIn("demo-worker", manifest["projects"])
            self.assertEqual(manifest["projects"]["demo-worker"]["category"], "tools")
            self.assertEqual(manifest["projects"]["demo-worker"]["path"], "projects/tools/demo-worker")
            self.assertEqual(manifest["projects"]["demo-worker"]["tech"], ["cloudflare-workers", "hono"])
            # Cleanup section below projects must stay intact
            self.assertEqual(manifest["cleanup"]["sandbox_ttl_days"], 30)

    def test_manifest_drift_detects_phantom_and_unregistered(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _make_fake_factory(root)
            # existing-app is in factory.yaml but NOT on disk -> phantom
            # rogue-tool is on disk but NOT in factory.yaml -> unregistered
            (root / "projects/tools/rogue-tool").mkdir(parents=True)

            report = fh.evaluate_factory_health(root, include_disk=False)
            phantom_names = [x["name"] for x in report["manifest_drift"]["phantom"]]
            unreg_names = [x["name"] for x in report["manifest_drift"]["unregistered"]]
            self.assertEqual(phantom_names, ["existing-app"])
            self.assertEqual(unreg_names, ["rogue-tool"])

            checks = {c["name"]: c for c in report["checks"]}
            self.assertFalse(checks["Zero phantom projects in factory.yaml"]["pass"])
            self.assertFalse(checks["All workspace projects registered in factory.yaml"]["pass"])


class GitSecretAndQualityGateTests(unittest.TestCase):
    def test_engineering_signals_check_boundary_names_without_opening_directories(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "apps" / "demo" / "src"
            deep = src / "ignored"
            deep.mkdir(parents=True)
            (deep / "test_deep.py").touch()
            (deep / "Dockerfile").touch()
            (deep / "tsconfig.json").touch()
            with mock.patch.object(fh.os, "scandir", wraps=fh.os.scandir) as scan:
                self.assertFalse(any(fh.inspect_engineering_signals(root).values()))
                self.assertNotIn(deep, [Path(c.args[0]) for c in scan.call_args_list])
            (src / "tests").mkdir()
            (src / ".pnpm-store").mkdir()
            (src / "Dockerfile").touch()
            (src / "eslint.config.js").touch()
            self.assertTrue(all(fh.inspect_engineering_signals(root).values()))


    def _init_git_repo(self, repo: Path) -> None:
        git = fh.get_git_bin()
        subprocess.run([git, "init", "-q"], cwd=repo, check=True)
        subprocess.run([git, "config", "user.email", "test@example.com"], cwd=repo, check=True)
        subprocess.run([git, "config", "user.name", "Test"], cwd=repo, check=True)

    def test_gitignored_env_does_not_false_positive_while_tracked_secret_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _make_fake_factory(root)
            res = fh.scaffold_project(root, "secure-app", category="tools")
            self.assertTrue(res["ok"])
            proj = Path(res["path"])
            self._init_git_repo(proj)

            # Create a gitignored local .env with real-looking secret -> MUST NOT fail
            (proj / ".env").write_text("OPENAI_API_KEY=sk-1234567890abcdefghijklmnop\n", encoding="utf-8")
            git = fh.get_git_bin()
            subprocess.run([git, "add", "README.md", ".gitignore", "project-os"], cwd=proj, check=True)
            subprocess.run([git, "commit", "-q", "-m", "init"], cwd=proj, check=True)

            info_clean = fh.inspect_git_and_secrets(proj)
            self.assertTrue(info_clean["no_secrets_committed"], f"Unexpected findings: {info_clean['secret_findings']}")

            # Now track a file containing a live token -> MUST fail
            (proj / "config.json").write_text('{"apiKey": "sk-1234567890abcdefghijklmnop"}\n', encoding="utf-8")
            subprocess.run([git, "add", "config.json"], cwd=proj, check=True)
            info_leak = fh.inspect_git_and_secrets(proj)
            self.assertFalse(info_leak["no_secrets_committed"])
            self.assertTrue(any("config.json" in f for f in info_leak["secret_findings"]))

    def test_empty_feature_map_warns_and_g3_catches_stray_env_local(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _make_fake_factory(root)
            fh.scaffold_project(root, "app-one", category="products", status="active", template="cloudflare-worker")
            proj = root / "projects/products/app-one"
            (proj / ".env.local").write_text("DATABASE_URL=postgres://localhost/test\n", encoding="utf-8")

            ev = fh.evaluate_project(root, proj, include_disk=False)
            self.assertTrue(ev["gates"]["G0"]["checks"][-1]["pass"])  # feature_map_valid
            g2_by_id = {c["id"]: c for c in ev["gates"]["G2"]["checks"]}
            self.assertFalse(g2_by_id["feature_map_populated"]["pass"])
            g3_by_id = {c["id"]: c for c in ev["gates"]["G3"]["checks"]}
            self.assertFalse(g3_by_id["no_stray_env_local"]["pass"])
            self.assertEqual(ev["health_status"], "warning")


class BackupFreshnessTests(unittest.TestCase):
    def test_backup_requires_both_offhost_and_freshness(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bk_dir = root / "Backups/onlydict/application"
            bk_dir.mkdir(parents=True)
            meta = bk_dir / "last-success.json"

            now = datetime.now(timezone.utc)
            fresh_ts = (now - timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
            stale_ts = (now - timedelta(hours=72)).strftime("%Y-%m-%dT%H:%M:%SZ")

            # 1. Fresh but not replicated -> FAIL
            meta.write_text(json.dumps({"lastSuccess": fresh_ts, "offhostReplicated": False}), encoding="utf-8")
            self.assertFalse(fh.inspect_backup_status(root)["ok"])

            # 2. Replicated but stale (>36h) -> FAIL
            meta.write_text(
                json.dumps({"lastSuccess": stale_ts, "offhostReplicated": True, "offhostVerifiedAt": stale_ts}),
                encoding="utf-8",
            )
            res_stale = fh.inspect_backup_status(root)
            self.assertFalse(res_stale["ok"])
            self.assertIn("old", res_stale["detail"])

            # 3. Fresh AND verified off-host -> PASS
            meta.write_text(
                json.dumps({"lastSuccess": fresh_ts, "offhostReplicated": True, "offhostVerifiedAt": fresh_ts}),
                encoding="utf-8",
            )
            res_ok = fh.inspect_backup_status(root)
            self.assertTrue(res_ok["ok"])
            self.assertTrue(res_ok["fresh"])

    def test_write_scan_snapshots_produces_valid_json(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _make_fake_factory(root)
            fh.scaffold_project(root, "existing-app", category="products", status="active", register=False)
            fh.write_scan_snapshots(root, mode="all")

            reg = json.loads((root / "dashboard/data/projects-registry.json").read_text(encoding="utf-8"))
            hlth = json.loads((root / "dashboard/data/health-report.json").read_text(encoding="utf-8"))
            self.assertEqual(reg["summary"]["active"], 1)
            self.assertIn("checks", hlth)
            self.assertIn("project_health", hlth)


class RealTemplatesSuiteTests(unittest.TestCase):
    def test_all_seven_real_templates_scaffold_and_pass_g1_without_host_hardcoding(self) -> None:
        real_root = SCRIPTS_DIR.parent
        templates = fh.list_templates(real_root)
        ids = [t["id"] for t in templates]
        expected_ids = {
            "web-app",
            "edge-service",
            "python-engine",
            "browser-extension",
            "backend-service",
            "desktop-app",
            "mobile-app",
        }
        self.assertEqual(set(ids), expected_ids)
        # Phase 1 templates come before Phase 2
        self.assertEqual([t["tier"] for t in templates[:4]], ["phase-1"] * 4)
        self.assertEqual([t["tier"] for t in templates[4:]], ["phase-2"] * 3)

        # Ensure no template file hardcodes host-specific WD_BLACK paths
        for t in templates:
            tdir = Path(t["path"])
            for f in tdir.rglob("*"):
                if f.is_file():
                    content = f.read_text(encoding="utf-8", errors="ignore")
                    self.assertNotIn("/Volumes/WD_BLACK", content, f"Hardcoded host path in {f}")

        # Scaffold every single template into an isolated temp factory and check G0/G1 signals
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _make_fake_factory(root)
            import shutil

            shutil.rmtree(root / "shared/templates")
            shutil.copytree(real_root / "shared/templates", root / "shared/templates")

            for tpl_id in expected_ids:
                pname = f"sample-{tpl_id}"
                res = fh.scaffold_project(root, pname, category="tools", template=tpl_id)
                self.assertTrue(res["ok"], f"{tpl_id} failed: {res}")
                proj = Path(res["path"])
                self.assertFalse((proj / "template.json").exists(), f"{tpl_id} leaked template.json")
                self.assertTrue((proj / ".env.example").is_file(), f"{tpl_id} missing .env.example")

                ev = fh.evaluate_project(root, proj, include_disk=False)
                g1 = {c["id"]: c["pass"] for c in ev["gates"]["G1"]["checks"]}
                self.assertTrue(g1["has_tests"], f"{tpl_id} failed G1 has_tests")
                self.assertTrue(g1["has_linting"], f"{tpl_id} failed G1 has_linting")
                self.assertTrue(g1["has_gitignore"], f"{tpl_id} failed G1 has_gitignore")
                self.assertTrue(ev["has_feature_map"], f"{tpl_id} failed feature_map")


if __name__ == "__main__":
    unittest.main()
