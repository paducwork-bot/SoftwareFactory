"""Phase 1-2 hardening, failure-injection, isolation, and rollback regression suite for GitHub Resources v2."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "dashboard"))

from control_plane import project_labs, resource_policy, resource_trials
from control_plane.autonomous_director import FactoryMetaDirector
from control_plane.contracts import utc_now_iso
from control_plane.db import ControlPlaneDB
from control_plane.deploy_coordinator import DeployCoordinator
from control_plane.github_scout import GitHubScoutEngine
from control_plane.resource_governor import ResourceGovernor
from control_plane.resource_intelligence import ResourceIntelligence
from control_plane.storage_guard import wd_temp_root
from control_plane.worktree_manager import WorktreeManager
from test_control_plane_cp1 import _make_test_guard
import server as dash_server


SHA_A = "a" * 40
SHA_B = "b" * 40
SHA_C = "c" * 40


def _make_isolated_env(prefix: str = "sf_res_v2_hard_"):
    tmp_root = Path(tempfile.mkdtemp(prefix=prefix, dir=wd_temp_root()))
    (tmp_root / "shared" / "resource-registry").mkdir(parents=True, exist_ok=True)
    (tmp_root / "shared" / "resource-registry" / "registry.json").write_text(
        json.dumps({"resources": [], "trials": []}, indent=2),
        encoding="utf-8",
    )
    shutil.copy2(
        ROOT / "shared" / "resource-registry" / "query-profiles.json",
        tmp_root / "shared" / "resource-registry" / "query-profiles.json",
    )
    guard = _make_test_guard(tmp_root / "state")
    state_dir = guard.config.state_dir
    db = ControlPlaneDB(guard)
    db.initialize()
    scout = GitHubScoutEngine(db, guard, sf_root=tmp_root)
    scout.ensure_default_slots()
    ri = ResourceIntelligence(scout)
    return tmp_root, state_dir, guard, db, scout, ri


class ResourceV2HardeningTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_root, self.state_dir, self.guard, self.db, self.scout, self.ri = _make_isolated_env()

    def tearDown(self) -> None:
        try:
            self.db.close_all_connections()
        finally:
            shutil.rmtree(self.tmp_root, ignore_errors=True)

    # ── 1. Deploy Barrier Hardening & Dirty-Worktree Preflight ──────────────
    def test_01_deploy_barrier_dirty_preflight_max_age_and_retry_cap(self) -> None:
        from datetime import datetime, timedelta, timezone
        from control_plane.deploy_coordinator import acquire_cli_deploy_barrier

        barrier_file = self.tmp_root / "tmp" / "sf-deploy-barrier.json"
        coord = DeployCoordinator(
            barrier_path=barrier_file,
            ttl_seconds=60.0,
            max_age_seconds=120.0,
            max_revert_retries=3,
        )

        # (a) Revert retry cap stops infinite 30s reload retry loop
        coord.request_deploy(target_sha=SHA_A, reason="reload_test", requested_by="test")
        for idx in range(1, 3):
            st = coord.revert_to_draining(error=f"fail_{idx}")
            self.assertEqual(st["status"], "draining")
            self.assertEqual(st["retry_count"], idx)
        st3 = coord.revert_to_draining(error="fail_3")
        self.assertEqual(st3["status"], "failed")
        self.assertTrue(st3["recovery_required"])
        self.assertEqual(st3["retry_count"], 3)
        self.assertIn("max_reload_retries_exceeded", st3["last_error"])

        # (b) Absolute max_age_seconds expires long-stalled draining barrier even if updated_at is fresh
        coord.cancel_deploy()
        coord.request_deploy(target_sha=SHA_A, reason="stalled_reload", requested_by="test")
        payload = json.loads(barrier_file.read_text(encoding="utf-8"))
        old_iso = (datetime.now(timezone.utc) - timedelta(seconds=500)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        payload["requested_at"] = old_iso  # > 120s max_age_seconds
        payload["updated_at"] = utc_now_iso()  # fresh heartbeat!
        barrier_file.write_text(json.dumps(payload), encoding="utf-8")
        expired = coord.get_status()
        self.assertEqual(expired["status"], "failed")
        self.assertTrue(expired["recovery_required"])
        self.assertEqual(expired["last_error"], "barrier_max_age_expired_recovery_required")

        # (c) verifier_gated barrier is NEVER auto-cleared by max_age_seconds (fresh heartbeat stays draining)
        coord.cancel_deploy()
        acquire_cli_deploy_barrier(barrier_file, target_sha=SHA_A)
        payload = json.loads(barrier_file.read_text(encoding="utf-8"))
        payload["requested_at"] = old_iso
        payload["updated_at"] = utc_now_iso()
        barrier_file.write_text(json.dumps(payload), encoding="utf-8")
        vg = coord.get_status()
        self.assertEqual(vg["status"], "deploying")
        self.assertFalse(vg.get("recovery_required"))
        self.assertEqual(json.loads(barrier_file.read_text(encoding="utf-8")).get("release_mode"), "verifier_gated")

        # (d) _maybe_trigger_factory_auto_deploy skips when barrier is failed
        barrier_file.unlink()
        coord.request_deploy(target_sha=SHA_A, reason="storm", requested_by="test")
        for _ in range(3):
            coord.revert_to_draining(error="rc1")
        director = FactoryMetaDirector(
            db=self.db,
            storage_guard=self.guard,
            governor=ResourceGovernor(self.db, self.guard),
            worktree_mgr=WorktreeManager(self.guard),
            sf_root=self.tmp_root,
            deploy_coordinator=coord,
        )
        self.assertIsNone(director._maybe_trigger_factory_auto_deploy())

    # ── 2. Runtime-Docs Bootstrap, Read-Once Verification, Crash Injection & Git Rollback ──
    def test_02_runtime_docs_read_once_crash_concurrency_and_git_rollback(self) -> None:
        # Clean checkout bootstrap creates all 3 artifacts outside Git repo
        boot = self.scout.bootstrap_runtime_artifacts(force=True)
        self.assertTrue(boot["integrity"]["ok"])
        for rel in (
            "shared/resource-registry/AI_TOOLING_INDEX.md",
            "knowledge-base/tech-radar/github-watchlist.md",
            "knowledge-base/tech-radar/multi-source-digest.md",
        ):
            self.assertFalse((self.tmp_root / rel).exists(), f"runtime write leaked into repo: {rel}")

        idx_path = self.scout.ai_index_md_path
        ok, content, reason = resource_policy.read_verified_runtime_artifact(self.db, idx_path)
        self.assertTrue(ok, reason)
        self.assertIn("SoftwareFactory AI Auto-Tooling Index", content or "")

        # Tampering with bytes fails closed
        idx_path.write_text("# tampered\n", encoding="utf-8")
        ok2, content2, reason2 = resource_policy.read_verified_runtime_artifact(self.db, idx_path)
        self.assertFalse(ok2)
        self.assertIsNone(content2)
        self.assertEqual(reason2, "digest_mismatch")

        # Symlink replacement fails closed via O_NOFOLLOW
        decoy = self.tmp_root / "decoy.md"
        decoy.write_text("decoy", encoding="utf-8")
        idx_path.unlink()
        idx_path.symlink_to(decoy)
        ok3, _, reason3 = resource_policy.read_verified_runtime_artifact(self.db, idx_path)
        self.assertFalse(ok3)
        self.assertEqual(reason3, "symlink_or_unreadable")
        idx_path.unlink()

        # Repair via bootstrap
        self.scout.bootstrap_runtime_artifacts(force=True)
        self.assertTrue(resource_policy.read_verified_runtime_artifact(self.db, idx_path)[0])

        # Failure injection: crash after_pending -> pending_sha256 remains set -> read fails closed
        def _boom_pending(stage: str) -> None:
            if stage == "after_pending":
                raise RuntimeError("injected_crash_after_pending")

        with self.assertRaisesRegex(RuntimeError, "injected_crash_after_pending"):
            resource_policy.write_runtime_artifact(self.db, idx_path, "# new v1\n", _crash_hook=_boom_pending)
        ok_p, _, reason_p = resource_policy.read_verified_runtime_artifact(self.db, idx_path)
        self.assertFalse(ok_p)
        self.assertEqual(reason_p, "pending_crash_recovery")

        # Failure injection: crash after_replace -> new bytes on disk, pending_sha256 set -> read fails closed
        def _boom_replace(stage: str) -> None:
            if stage == "after_replace":
                raise RuntimeError("injected_crash_after_replace")

        with self.assertRaisesRegex(RuntimeError, "injected_crash_after_replace"):
            resource_policy.write_runtime_artifact(self.db, idx_path, "# new v2\n", _crash_hook=_boom_replace)
        ok_r, _, reason_r = resource_policy.read_verified_runtime_artifact(self.db, idx_path)
        self.assertFalse(ok_r)
        self.assertEqual(reason_r, "pending_crash_recovery")

        # Deterministic repair restores active verified state
        rep = self.scout.bootstrap_runtime_artifacts(force=True)
        self.assertTrue(rep["integrity"]["ok"])

        # Concurrent 2-writer serialization via SQLite per-artifact lease
        errors: list[Exception] = []

        def _writer(tag: str) -> None:
            try:
                for i in range(4):
                    resource_policy.write_runtime_artifact(
                        self.db, idx_path, f"# Concurrent {tag} iter {i}\n"
                    )
            except Exception as exc:
                errors.append(exc)

        t1 = threading.Thread(target=_writer, args=("A",))
        t2 = threading.Thread(target=_writer, args=("B",))
        t1.start()
        t2.start()
        t1.join(timeout=15)
        t2.join(timeout=15)
        self.assertEqual(errors, [])
        self.assertTrue(resource_policy.read_verified_runtime_artifact(self.db, idx_path)[0])

        # Real temp Git repo rollback test via scripts/rollback-resource-v2.sh --no-reload
        git_repo = self.tmp_root / "rollback_git_repo"
        git_repo.mkdir()
        def _git(*args: str) -> str:
            res = subprocess.run(
                ["git", "-C", str(git_repo), *args],
                capture_output=True, text=True, check=True,
                env={**os.environ, "GIT_AUTHOR_NAME": "Test", "GIT_AUTHOR_EMAIL": "t@local",
                     "GIT_COMMITTER_NAME": "Test", "GIT_COMMITTER_EMAIL": "t@local"},
            )
            return res.stdout.strip()

        _git("init", "-q")
        for rel in (
            "shared/resource-registry/AI_TOOLING_INDEX.md",
            "knowledge-base/tech-radar/github-watchlist.md",
            "knowledge-base/tech-radar/multi-source-digest.md",
        ):
            p = git_repo / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(f"# pre-v2 {rel}\n", encoding="utf-8")
        _git("add", ".")
        _git("commit", "-q", "-m", "pre-v2")
        pre_v2_sha = _git("rev-parse", "HEAD")

        # v2 commit replaces tracked files with static pointer stubs
        for rel in (
            "shared/resource-registry/AI_TOOLING_INDEX.md",
            "knowledge-base/tech-radar/github-watchlist.md",
            "knowledge-base/tech-radar/multi-source-digest.md",
        ):
            (git_repo / rel).write_text(f"# static pointer {rel}\n", encoding="utf-8")
        _git("add", ".")
        _git("commit", "-q", "-m", "v2 stubs")

        # Run real rollback script (--no-reload) and verify clean checkout with zero collisions
        rb = subprocess.run(
            [
                "bash", str(ROOT / "scripts" / "rollback-resource-v2.sh"),
                pre_v2_sha,
                "--no-reload",
                "--repo-root", str(git_repo),
            ],
            capture_output=True, text=True,
            env={**os.environ, "SF_ROLLBACK_BACKUP_DIR": str(self.tmp_root / "rb_backups")},
        )
        self.assertEqual(rb.returncode, 0, f"Rollback failed: {rb.stdout}\n{rb.stderr}")
        self.assertEqual(_git("rev-parse", "HEAD"), pre_v2_sha)
        self.assertEqual(_git("status", "--porcelain"), "")

    # ── 3. 4-State Policy Separation & Legacy Anti-List Parser Compatibility ──
    def test_03_four_state_policy_anti_list_purity_and_legacy_parser(self) -> None:
        with self.db.transaction() as conn:
            # 75 expired screened repos (simulating a multi-day stall)
            for i in range(75):
                conn.execute(
                    "INSERT INTO resource_reviews(repo, sha, checked_at, decision, evidence_json) VALUES(?, ?, datetime('now', '-10 days'), 'screened', ?)",
                    (f"acme/expired-{i}", SHA_A, json.dumps({"license": "MIT", "license_triage": {"spdx_id": "MIT", "requires_human_review": False}})),
                )
            # 3 hard exclusions + 1 license_review + 1 operational_retry
            conn.execute("INSERT INTO resource_reviews(repo, sha, checked_at, decision, evidence_json) VALUES('acme/hard-blocked', ?, datetime('now'), 'blocked', '{}')", (SHA_A,))
            conn.execute("INSERT INTO resource_reviews(repo, sha, checked_at, decision, evidence_json) VALUES('acme/hard-archived', ?, datetime('now'), 'archived', '{}')", (SHA_A,))
            conn.execute(
                "INSERT INTO github_candidates(id, repo_full_name, repo_url, track, status, archived, execution_policy, last_seen_at, created_at, updated_at) VALUES('c_sf', 'acme/hard-safety', 'https://github.com/acme/hard-safety', 'direct_code', 'safety_failed', 0, 'metadata_only', datetime('now'), datetime('now'), datetime('now'))"
            )
            conn.execute("INSERT INTO resource_reviews(repo, sha, checked_at, decision, evidence_json) VALUES('acme/needs-lic', ?, datetime('now'), 'license_review', '{}')", (SHA_A,))
            conn.execute(
                "INSERT INTO resource_reviews(repo, sha, checked_at, decision, retry_at, last_transport_error, evidence_json) VALUES('acme/retry-429', ?, datetime('now'), 'screened', datetime('now', '+1 hour'), 'http_429', ?)",
                (SHA_A, json.dumps({"license": "MIT", "license_triage": {"spdx_id": "MIT", "requires_human_review": False}})),
            )

        idx_path = Path(self.scout.sync_ai_tooling_index_markdown())
        ok, text, reason = resource_policy.read_verified_runtime_artifact(self.db, idx_path)
        self.assertTrue(ok, reason)
        assert text is not None

        # Legacy parser contract: split("## 4. Anti-List", 1)[1].split("## 5.", 1)[0]
        anti_section = text.split("## 4. Anti-List", 1)[1].split("## 5.", 1)[0]
        self.assertIn("acme/hard-blocked", anti_section)
        self.assertIn("acme/hard-archived", anti_section)
        self.assertIn("acme/hard-safety", anti_section)
        self.assertNotIn("acme/expired-0", anti_section)
        self.assertNotIn("acme/expired-74", anti_section)
        self.assertNotIn("acme/needs-lic", anti_section)
        self.assertNotIn("acme/retry-429", anti_section)

        # Meanwhile adoption_blocks() MUST still block all expired, license_review, and operational_retry repos!
        blocks = self.scout.adoption_blocks()
        self.assertEqual(blocks.get("acme/expired-0"), "review_expired")
        self.assertEqual(blocks.get("acme/expired-74"), "review_expired")
        self.assertEqual(blocks.get("acme/needs-lic"), "license_review")
        self.assertEqual(blocks.get("acme/retry-429"), "operational_retry")
        self.assertEqual(blocks.get("acme/hard-blocked"), "blocked")

    # ── 4. Enforced License Triage & Conservative M4 Host-Fit ───────────────
    def test_04_enforced_license_triage_and_conservative_host_fit(self) -> None:
        # MPL-2.0, Unlicense, NOASSERTION, and MIT code + CC-BY-NC-4.0 weights MUST all require human review
        for spdx, readme in [
            ("MPL-2.0", "Normal tool"),
            ("Unlicense", "Public domain"),
            ("NOASSERTION", "Custom license"),
            ("MIT", "Code is MIT. Model weights are licensed under CC-BY-NC-4.0 (non-commercial)."),
        ]:
            triage = resource_policy.evaluate_license_triage(
                repo_meta={"license": {"spdx_id": spdx}, "description": "demo"},
                tree_paths=["README.md", "LICENSE", "src/main.py", "src/a.py", "src/b.py"],
                manifests={"README.md": readme},
            )
            self.assertTrue(triage["requires_human_review"], f"Expected human review for {spdx} / {readme}")

        # Verify ResourceIntelligence.inspect() enforces decision='license_review' on MIT code + CC-BY-NC weights
        def _fake_fetch(url: str):
            if url.endswith("/repos/acme/nc-weights"):
                return {
                    "id": 9001, "full_name": "acme/nc-weights", "private": False, "archived": False,
                    "default_branch": "main", "stargazers_count": 500, "pushed_at": "2026-12-20T00:00:00Z",
                    "description": "TTS voice synthesis with MLX Apple Silicon support",
                    "license": {"spdx_id": "MIT"}, "topics": ["tts", "mlx"],
                }
            if "/commits?per_page=1" in url:
                return [{"sha": SHA_A}]
            if "/commits/main" in url:
                return {"sha": SHA_A}
            if "/git/trees/" in url:
                return {"truncated": False, "tree": [
                    {"path": "README.md", "type": "blob"},
                    {"path": "LICENSE", "type": "blob"},
                    {"path": "pyproject.toml", "type": "blob"},
                    {"path": "src/tts.py", "type": "blob"},
                    {"path": "tests/test_tts.py", "type": "blob"},
                ]}
            if "/contents/README.md" in url:
                import base64
                raw = "Runs on Apple Silicon M4 via MLX headless CLI. Model weights are CC-BY-NC-4.0 non-commercial only."
                return {"encoding": "base64", "content": base64.b64encode(raw.encode()).decode()}
            if "/contents/pyproject.toml" in url:
                import base64
                raw = "[project]\nname='nc-weights'\n[project.scripts]\nnc-tts='src.tts:main'\n"
                return {"encoding": "base64", "content": base64.b64encode(raw.encode()).decode()}
            if "/contents/LICENSE" in url:
                import base64
                return {"encoding": "base64", "content": base64.b64encode(b"MIT License").decode()}
            raise OSError(f"unexpected {url}")

        self.ri._fetch = _fake_fetch  # type: ignore[assignment]
        res = self.ri.inspect("acme/nc-weights")
        self.assertEqual(res["decision"], "license_review")
        self.assertTrue(res["license_triage"]["requires_human_review"])
        self.assertTrue(res["license_triage"]["code_vs_weights_mismatch"])
        self.assertEqual(res["host_fit"]["apple_silicon_fit"], "explicit_arm64_signal")
        self.assertTrue(res["host_fit"]["heuristic_only"])

        # Execution gate MUST deny even if candidate were Track A
        self.scout.upsert_candidate(
            {"full_name": "acme/nc-weights", "description": "agent skills", "license": "MIT", "stargazers_count": 500},
            hint_slot="agent-skills-orchestration",
            hint_track="direct_code",
        )
        with self.assertRaises(PermissionError):
            self.scout.assert_execution_allowed(
                "acme/nc-weights",
                operation="docker_trial",
                effective_sha=SHA_A,
                scope=resource_policy.internal_factory_core_authority("test"),
                slot_key="agent-skills-orchestration",
            )
        self.assertEqual(resource_trials.candidates(self.ri), [])

        # Conservative host_fit defaults to unknown when no explicit signals exist
        hf_unknown = resource_policy.evaluate_host_fit(
            repo_meta={"description": "Generic Python helper", "topics": [], "size": 50},
            tree_paths=["src/app.py"],
            manifests={"README.md": "Just a library."},
        )
        self.assertEqual(hf_unknown["apple_silicon_fit"], "unknown")
        self.assertTrue(hf_unknown["heuristic_only"])

    # ── 5. Project Isolation, Scope Forgery, Symlink Defense & Lab Reconciliation ──
    def test_05_project_isolation_scope_forgery_symlink_and_reconciliation(self) -> None:
        proj_a = self.tmp_root / "projects" / "media" / "content-factory"
        proj_b = self.tmp_root / "projects" / "media" / "other-lab"
        (proj_a / "configs").mkdir(parents=True)
        (proj_b / "configs").mkdir(parents=True)

        with self.db.transaction() as conn:
            conn.execute(
                "INSERT INTO projects_ref(project_id, slug, display_name, canonical_path, status, updated_at) VALUES('p_a', 'content-factory', 'Content Factory', ?, 'active', ?)",
                (str(proj_a), utc_now_iso()),
            )
            conn.execute(
                "INSERT INTO projects_ref(project_id, slug, display_name, canonical_path, status, updated_at) VALUES('p_b', 'other-lab', 'Other Lab', ?, 'active', ?)",
                (str(proj_b), utc_now_iso()),
            )

        # Direct construction of FactoryCoreAuthority and forging ProjectScope("factory") MUST fail!
        with self.assertRaises(PermissionError):
            resource_policy.FactoryCoreAuthority(caller="forged", _token=object())
        with self.assertRaises(PermissionError):
            resource_policy.resolve_project_scope(self.db, "factory")
        with self.assertRaises(PermissionError):
            resource_policy.resolve_project_scope(self.db, "nonexistent-project")

        # Seed existing global Track A direct_code repo `acme/dual-tool`
        self.scout.upsert_candidate(
            {"full_name": "acme/dual-tool", "description": "agent skills orchestration", "license": "MIT", "stargazers_count": 1000},
            hint_slot="agent-skills-orchestration",
            hint_track="direct_code",
        )
        with self.db.transaction() as conn:
            conn.execute(
                "INSERT INTO resource_reviews(repo, sha, checked_at, decision, evidence_json) VALUES('acme/dual-tool', ?, ?, 'screened', ?)",
                (SHA_A, utc_now_iso(), json.dumps({"license": "MIT", "license_triage": {"spdx_id": "MIT", "requires_human_review": False}})),
            )
            conn.execute(
                "INSERT INTO resource_review_revisions(repo, sha, decision, policy_state, checked_at, license_spdx, license_triage_json, host_fit_json, evidence_json) VALUES('acme/dual-tool', ?, 'screened', 'eligible', ?, 'MIT', ?, '{}', '{}')",
                (SHA_A, utc_now_iso(), json.dumps({"spdx_id": "MIT", "requires_human_review": False})),
            )

        # Lab A marks dual-tool rejected + adds brand-new lab-only repo `acme/video-lab-only`
        (proj_a / "configs" / "lab-registry.json").write_text(
            json.dumps({
                "version": 1,
                "candidates": [
                    {
                        "slug": "dual-tool-lab",
                        "category": "video-engine",
                        "status": "rejected",
                        "repo_url": "https://github.com/acme/dual-tool",
                        "pinned_sha": SHA_A,
                        "notes": "Too slow for 4K",
                    },
                    {
                        "slug": "video-engine",
                        "category": "video-engine",
                        "status": "testing",
                        "repo_url": "https://github.com/acme/video-lab-only",
                        "pinned_sha": SHA_B,
                        "notes": "Testing headless render",
                    },
                ],
            }),
            encoding="utf-8",
        )
        # Lab B marks dual-tool testing
        (proj_b / "configs" / "lab-registry.json").write_text(
            json.dumps({
                "version": 1,
                "candidates": [
                    {
                        "slug": "dual-tool-b",
                        "category": "video-engine",
                        "status": "testing",
                        "repo_url": "https://github.com/acme/dual-tool",
                        "pinned_sha": SHA_A,
                    },
                ],
            }),
            encoding="utf-8",
        )

        sync_res = project_labs.sync_project_labs(self.db, self.guard, sf_root=self.tmp_root)
        self.assertEqual(sync_res["errors"], [])

        # Global direct_code row MUST NOT be mutated or overwritten by project lab sync!
        with self.db.connection() as conn:
            dual_cand = conn.execute("SELECT track, execution_policy, status FROM github_candidates WHERE repo_full_name='acme/dual-tool'").fetchone()
            lab_cand = conn.execute("SELECT track, execution_policy FROM github_candidates WHERE repo_full_name='acme/video-lab-only'").fetchone()
        self.assertEqual(dual_cand["track"], "direct_code")
        self.assertEqual(dual_cand["execution_policy"], "track_a_sandbox")
        self.assertEqual(lab_cand["track"], "idea_watchlist")
        self.assertEqual(lab_cand["execution_policy"], "metadata_only")

        # Scoped blocking: rejected in content-factory ONLY, NOT global or other-lab!
        scope_a = resource_policy.resolve_project_scope(self.db, "content-factory")
        scope_b = resource_policy.resolve_project_scope(self.db, "other-lab")
        self.assertIn("acme/dual-tool", self.scout.adoption_blocks(scope=scope_a))
        self.assertNotIn("acme/dual-tool", self.scout.adoption_blocks(scope=scope_b))
        self.assertNotIn("acme/dual-tool", self.scout.adoption_blocks())

        # Lab-only repo MUST be denied by Factory Core execution gate even if screened
        with self.db.transaction() as conn:
            conn.execute(
                "INSERT INTO resource_review_revisions(repo, sha, decision, policy_state, checked_at, license_spdx, license_triage_json, host_fit_json, evidence_json) VALUES('acme/video-lab-only', ?, 'screened', 'eligible', ?, 'MIT', ?, '{}', '{}')",
                (SHA_B, utc_now_iso(), json.dumps({"spdx_id": "MIT", "requires_human_review": False})),
            )
        with self.assertRaises(PermissionError):
            self.scout.assert_execution_allowed(
                "acme/video-lab-only",
                operation="clone",
                effective_sha=SHA_B,
                scope=resource_policy.internal_factory_core_authority("test"),
            )

        # Manifest removal reconciliation: drop `video-engine` from Lab A manifest -> marked removed_from_manifest
        (proj_a / "configs" / "lab-registry.json").write_text(
            json.dumps({"version": 1, "candidates": []}), encoding="utf-8"
        )
        sync2 = project_labs.sync_project_labs(self.db, self.guard, sf_root=self.tmp_root, project_slug="content-factory")
        self.assertGreaterEqual(sync2["total_removed"], 2)
        with self.db.connection() as conn:
            rem_row = conn.execute(
                "SELECT lab_status, removed_at FROM project_lab_entries WHERE project_slug='content-factory' AND lab_slug='video-engine'"
            ).fetchone()
        self.assertEqual(rem_row["lab_status"], "removed_from_manifest")
        self.assertIsNotNone(rem_row["removed_at"])

        # O_NOFOLLOW symlink defense on configs/lab-registry.json
        outside = self.tmp_root / "outside.json"
        outside.write_text('{"version":1,"candidates":[]}', encoding="utf-8")
        (proj_b / "configs" / "lab-registry.json").unlink()
        (proj_b / "configs" / "lab-registry.json").symlink_to(outside)
        parsed_sym, _, sym_status = project_labs.read_lab_registry_fd_safe(proj_b)
        self.assertIsNone(parsed_sym)
        self.assertEqual(sym_status, "symlink_rejected")

    # ── 6. Immutable SHA-40 Execution Gate, Operational Retry & Pin Drift ───
    def test_06_immutable_sha_gate_operational_retry_and_pin_drift(self) -> None:
        self.scout.upsert_candidate(
            {"full_name": "acme/pin-tool", "description": "agent skills orchestration", "license": "MIT", "stargazers_count": 900},
            hint_slot="agent-skills-orchestration",
            hint_track="direct_code",
        )
        with self.db.transaction() as conn:
            conn.execute(
                "INSERT INTO resource_reviews(repo, sha, checked_at, decision, evidence_json) VALUES('acme/pin-tool', ?, ?, 'screened', ?)",
                (SHA_B, utc_now_iso(), json.dumps({"license": "MIT", "license_triage": {"spdx_id": "MIT", "requires_human_review": False}})),
            )
            conn.execute(
                "INSERT INTO resource_review_revisions(repo, sha, decision, policy_state, checked_at, license_spdx, license_triage_json, host_fit_json, evidence_json) VALUES('acme/pin-tool', ?, 'screened', 'eligible', ?, 'MIT', ?, '{}', '{}')",
                (SHA_B, utc_now_iso(), json.dumps({"spdx_id": "MIT", "requires_human_review": False})),
            )
        auth = resource_policy.internal_factory_core_authority("test")

        # Empty, branch name, short SHA, and mismatched SHA all denied!
        for bad_sha in ("", "main", "deadbeef", SHA_C):
            with self.assertRaises((ValueError, PermissionError)):
                self.scout.assert_execution_allowed(
                    "acme/pin-tool", operation="clone", effective_sha=bad_sha, scope=auth, slot_key="agent-skills-orchestration"
                )
        # Matching exact 40-hex SHA allowed!
        ok_gate = self.scout.assert_execution_allowed(
            "acme/pin-tool", operation="clone", effective_sha=SHA_B, scope=auth, slot_key="agent-skills-orchestration"
        )
        self.assertTrue(ok_gate["ok"])

        # Operational retry preserves prior good review while blocking unattended execution!
        self.ri.retry("acme/pin-tool", error="http_429_rate_limit")
        with self.db.connection() as conn:
            row = conn.execute("SELECT decision, sha, last_transport_error, retry_count FROM resource_reviews WHERE repo='acme/pin-tool'").fetchone()
        self.assertEqual(row["decision"], "screened")
        self.assertEqual(row["sha"], SHA_B)
        self.assertEqual(row["last_transport_error"], "http_429_rate_limit")
        self.assertEqual(row["retry_count"], 1)
        with self.assertRaisesRegex(PermissionError, "operational_retry"):
            self.scout.assert_execution_allowed(
                "acme/pin-tool", operation="docker_trial", effective_sha=SHA_B, scope=auth, slot_key="agent-skills-orchestration"
            )

        # Pin drift detection: pinned SHA_A behind HEAD SHA_B -> behind_head
        proj = self.tmp_root / "projects" / "media" / "vf"
        (proj / "configs").mkdir(parents=True)
        with self.db.transaction() as conn:
            conn.execute(
                "INSERT INTO projects_ref(project_id, slug, display_name, canonical_path, status, updated_at) VALUES('p_vf', 'vf', 'VF', ?, 'active', ?)",
                (str(proj), utc_now_iso()),
            )
        (proj / "configs" / "lab-registry.json").write_text(
            json.dumps({
                "version": 1,
                "candidates": [
                    {"slug": "behind", "category": "video", "status": "adopted", "repo_url": "https://github.com/acme/pin-tool", "pinned_sha": SHA_A},
                    {"slug": "aligned", "category": "video", "status": "testing", "repo_url": "https://github.com/acme/pin-tool", "pinned_sha": SHA_B},
                    {"slug": "pkg", "category": "video", "status": "adopted", "repo_url": "https://github.com/acme/pin-tool"},
                    {"slug": "local", "category": "video", "status": "adopted", "repo_url": "local-archive://demo.tar.gz"},
                ],
            }),
            encoding="utf-8",
        )
        project_labs.sync_project_labs(self.db, self.guard, sf_root=self.tmp_root, project_slug="vf")
        listing = project_labs.list_project_labs(self.db, project_slug="vf")
        by_slug = {it["lab_slug"]: it["pin_drift_status"] for it in listing["items"]}
        self.assertEqual(by_slug["behind"], "behind_head")
        self.assertEqual(by_slug["aligned"], "aligned")
        self.assertEqual(by_slug["pkg"], "unpinned_or_package_pin")
        self.assertEqual(by_slug["local"], "local_archive")

    # ── 7. Stale-Review CAS writer_gen Rejection ────────────────────────────
    def test_07_stale_review_cas_writer_gen_rejection(self) -> None:
        # Simulate newer review committed with writer_gen=5 and newer pushed_at
        with self.db.transaction() as conn:
            conn.execute(
                """INSERT INTO resource_reviews(repo, sha, pushed_at, checked_at, decision, evidence_json, writer_gen)
                   VALUES('acme/cas-repo', ?, '2026-12-26T12:00:00Z', ?, 'screened', ?, 5)""",
                (SHA_B, utc_now_iso(), json.dumps({"license": "MIT", "pushed_at": "2026-12-26T12:00:00Z"})),
            )

        # Simulate an inspect() run whose remote fetch returns an OLDER pushed_at AND concurrent writer bumps gen mid-flight
        def _stale_fetch(url: str):
            if url.endswith("/repos/acme/cas-repo"):
                with self.db.transaction() as conn:
                    conn.execute("UPDATE resource_reviews SET writer_gen=6 WHERE repo='acme/cas-repo'")
                return {
                    "id": 77, "full_name": "acme/cas-repo", "private": False, "archived": False,
                    "default_branch": "main", "stargazers_count": 200, "pushed_at": "2026-12-20T00:00:00Z",
                    "description": "Older snapshot", "license": {"spdx_id": "MIT"}, "topics": [],
                }
            if "/commits?per_page=1" in url:
                return [{"sha": SHA_A}]
            if "/git/trees/" in url:
                return {"truncated": False, "tree": [{"path": "README.md", "type": "blob"}]}
            if "/contents/README.md" in url:
                import base64
                return {"encoding": "base64", "content": base64.b64encode(b"old").decode()}
            raise OSError(f"unexpected {url}")

        self.ri._fetch = _stale_fetch  # type: ignore[assignment]
        res = self.ri.inspect("acme/cas-repo")
        self.assertTrue(res.get("stale_write_rejected"))
        self.assertEqual(res["sha"], SHA_B)
        # DB row MUST still retain the newer SHA_B and writer_gen=6!
        with self.db.connection() as conn:
            row = conn.execute("SELECT sha, writer_gen FROM resource_reviews WHERE repo='acme/cas-repo'").fetchone()
        self.assertEqual(row["sha"], SHA_B)
        self.assertEqual(row["writer_gen"], 6)

    # ── 8. Phase 3 HTTP APIs: Auth, CSRF, 32KiB 413, Idempotency 409, Partial Failure & Media Profiles ──
    def test_08_phase3_http_apis_batch_idempotency_csrf_auth_and_media_profiles(self) -> None:
        from control_plane.runtime import ControlPlaneRuntime
        from test_control_plane_phase4 import _dispatch_handler

        # Verify all 4 new media profiles exist and are strictly track=idea_watchlist + metadata_only
        profiles_cfg = json.loads((ROOT / "shared" / "resource-registry" / "query-profiles.json").read_text(encoding="utf-8"))
        by_id = {p["id"]: p for p in profiles_cfg.get("profiles") or []}
        for pid in (
            "media-programmatic-video-v1",
            "media-local-tts-voice-v1",
            "media-asr-subtitles-v1",
            "media-map-3d-animation-v1",
        ):
            self.assertIn(pid, by_id)
            self.assertEqual(by_id[pid]["track"], "idea_watchlist")
            self.assertEqual(by_id[pid]["slot_key"], "")
            self.assertEqual(by_id[pid]["execution_policy"], "metadata_only")

        proj = self.tmp_root / "projects" / "media" / "content-factory"
        (proj / "configs").mkdir(parents=True)
        (self.tmp_root / "factory.yaml").write_text(
            "projects:\n"
            "  content-factory:\n"
            "    path: projects/media/content-factory\n"
            "    status: active\n",
            encoding="utf-8",
        )
        (proj / "configs" / "lab-registry.json").write_text(
            json.dumps({
                "version": 1,
                "candidates": [{
                    "slug": "revideo",
                    "category": "video",
                    "status": "testing",
                    "repo_url": "https://github.com/redotvideo/revideo",
                    "pinned_sha": SHA_A,
                }],
            }),
            encoding="utf-8",
        )
        with self.db.transaction() as conn:
            conn.execute(
                "INSERT INTO projects_ref(project_id, slug, display_name, canonical_path, status, updated_at) VALUES('p_cf', 'content-factory', 'Content Factory', ?, 'active', ?)",
                (str(proj), utc_now_iso()),
            )

        rt = ControlPlaneRuntime(sf_root=self.tmp_root, storage_guard=self.guard, db=self.db, use_sandbox=False)
        try:
            rt.ensure_initialized()
            fetch_calls: list[str] = []

            def _fake_batch_fetch(url: str):
                fetch_calls.append(url)
                if "acme/fail-one" in url:
                    raise OSError("simulated_network_error")
                if "/commits?per_page=1" in url:
                    return [{"sha": SHA_A}]
                if "/git/trees/" in url:
                    return {"truncated": False, "tree": [{"path": "README.md", "type": "blob"}]}
                if "/contents/README.md" in url:
                    import base64
                    return {"encoding": "base64", "content": base64.b64encode(b"Apple Silicon MLX headless CLI").decode()}
                if "/repos/" in url:
                    slug = url.split("/repos/", 1)[1].split("?", 1)[0]
                    return {
                        "id": abs(hash(slug)) % 100000 + 1, "full_name": slug, "private": False, "archived": False,
                        "default_branch": "main", "stargazers_count": 300, "pushed_at": "2026-12-25T00:00:00Z",
                        "description": "Demo repo", "license": {"spdx_id": "MIT"}, "topics": ["mlx"],
                    }
                raise OSError(f"unexpected {url}")

            rt.resources._fetch = _fake_batch_fetch  # type: ignore[assignment]

            secret = "phase3_res_secret"
            token = dash_server._make_session_token(secret)
            auth_headers = {
                "Host": "127.0.0.1:3456",
                "Origin": "http://127.0.0.1:3456",
                "Cookie": f"{dash_server.SESSION_COOKIE_NAME}={token}",
                "X-SF-Requested-With": "SoftwareFactory",
                "Content-Type": "application/json",
            }
            no_csrf = {k: v for k, v in auth_headers.items() if k != "X-SF-Requested-With"}
            no_auth = {k: v for k, v in auth_headers.items() if k != "Cookie"}

            class _H(dash_server.DashboardHandler):
                _control_plane_override = rt

            def _call(method: str, path: str, headers: dict, payload: dict | None = None):
                raw = json.dumps(payload).encode("utf-8") if payload is not None else b""
                hdrs = dict(headers)
                if payload is not None:
                    hdrs["Content-Length"] = str(len(raw))
                status, _resp_hdrs, body_bytes = _dispatch_handler(_H, method, path, headers=hdrs, body=raw)
                data = json.loads(body_bytes.decode("utf-8")) if body_bytes else {}
                return status, data

            with mock.patch.object(dash_server, "_load_auth_config", return_value=("pw_hash", secret)):
                # 1) Unauthenticated -> 401; missing CSRF header -> 403
                st_401, _ = _call("POST", "/api/resources/ingest-batch", no_auth, {"repos": ["acme/one"]})
                self.assertEqual(st_401, 401)
                st_403, _ = _call("POST", "/api/resources/ingest-batch", no_csrf, {"repos": ["acme/one"]})
                self.assertEqual(st_403, 403)

                # 2) Oversized > 32 KiB body -> 413
                st_413, _ = _call("POST", "/api/resources/ingest-batch", auth_headers, {"repos": ["acme/one"], "note": "x" * 34000})
                self.assertEqual(st_413, 413)

                # 3) Forged project_slug='factory' or unknown -> 403
                st_pf, _ = _call("POST", "/api/resources/ingest-batch", auth_headers, {"repos": ["acme/one"], "project_slug": "factory"})
                self.assertEqual(st_pf, 403)
                st_pu, _ = _call("POST", "/api/resources/ingest-batch", auth_headers, {"repos": ["acme/one"], "project_slug": "unknown-proj"})
                self.assertEqual(st_pu, 403)

                # 4) > 10 deduplicated repos -> 400
                too_many = [f"acme/r{i}" for i in range(11)]
                st_400, _ = _call("POST", "/api/resources/ingest-batch", auth_headers, {"repos": too_many})
                self.assertEqual(st_400, 400)

                # 5) Partial failure resilience + idempotency replay + 409 mismatch
                st_ok, resp1 = _call(
                    "POST", "/api/resources/ingest-batch", auth_headers,
                    {"repos": ["acme/good-one", "acme/fail-one", "acme/good-one"], "project_slug": "content-factory", "idempotency_key": "batch-key-1"},
                )
                self.assertEqual(st_ok, 200, resp1)
                self.assertEqual(resp1["deduped_count"], 2)
                self.assertFalse(resp1["replayed"])
                self.assertEqual(len(resp1["items"]), 2)
                calls_after_first = len(fetch_calls)

                # Replay with same idempotency_key + same payload -> cached, 0 new fetches
                st_rep, resp2 = _call(
                    "POST", "/api/resources/ingest-batch", auth_headers,
                    {"repos": ["acme/good-one", "acme/fail-one"], "project_slug": "content-factory", "idempotency_key": "batch-key-1"},
                )
                self.assertEqual(st_rep, 200)
                self.assertTrue(resp2["replayed"])
                self.assertEqual(len(fetch_calls), calls_after_first)

                # Same idempotency_key + DIFFERENT payload -> 409 Conflict!
                st_409, _ = _call(
                    "POST", "/api/resources/ingest-batch", auth_headers,
                    {"repos": ["acme/different"], "project_slug": "content-factory", "idempotency_key": "batch-key-1"},
                )
                self.assertEqual(st_409, 409)

                # 6) Quota floor (<20 remaining) defers remaining items without failing request
                rt.scout._http_stats["rate_limit_remaining"] = 10
                st_q, resp_q = _call(
                    "POST", "/api/resources/ingest-batch", auth_headers,
                    {"repos": ["acme/q-test"]},
                )
                self.assertEqual(st_q, 200)
                self.assertEqual(resp_q["quota_deferred"], 1)
                self.assertEqual(resp_q["items"][0]["status"], "quota_deferred")
                rt.scout._http_stats["rate_limit_remaining"] = 4000

                # 7) POST /api/resources/labs/sync + GET /api/resources/labs + GET /api/resources/reviews
                st_ls, resp_ls = _call(
                    "POST", "/api/resources/labs/sync", auth_headers,
                    {"project_slug": "content-factory"},
                )
                self.assertEqual(st_ls, 200, resp_ls)
                self.assertEqual(resp_ls["total_entries"], 1)

                st_gl, resp_gl = _call("GET", "/api/resources/labs?project=content-factory", auth_headers)
                self.assertEqual(st_gl, 200)
                self.assertEqual(resp_gl["total"], 1)
                self.assertEqual(resp_gl["items"][0]["lab_slug"], "revideo")

                st_gr, resp_gr = _call("GET", "/api/resources/reviews?q=good-one&limit=10", auth_headers)
                self.assertEqual(st_gr, 200)
                self.assertEqual(resp_gr["total"], 1)
                self.assertEqual(resp_gr["items"][0]["repo"], "acme/good-one")
                self.assertEqual(resp_gr["items"][0]["host_fit"]["apple_silicon_fit"], "explicit_arm64_signal")
        finally:
            rt.shutdown()

    # ── 9. Gate 2 Hardening: Slot Isolation, Concurrent Idempotency Claim, Parent Symlink, Malformed Barrier & Blocking Timeout ──
    def test_09_gate2_slot_isolation_concurrent_idempotency_parent_symlink_and_deadlines(self) -> None:
        from control_plane.resource_intelligence import IdempotencyInProgressError

        # (a) Cross-slot scope mismatch denied!
        self.scout.upsert_candidate(
            {"full_name": "acme/slot-a-only", "description": "agent skills orchestration", "license": "MIT", "stargazers_count": 1200},
            hint_slot="agent-skills-orchestration",
            hint_track="direct_code",
        )
        with self.db.transaction() as conn:
            conn.execute(
                "INSERT INTO resource_reviews(repo, sha, checked_at, decision, evidence_json, writer_gen) VALUES('acme/slot-a-only', ?, ?, 'screened', ?, 1)",
                (SHA_A, utc_now_iso(), json.dumps({"license": "MIT", "license_triage": {"spdx_id": "MIT", "requires_human_review": False}})),
            )
            conn.execute(
                "INSERT INTO resource_review_revisions(repo, sha, decision, policy_state, checked_at, license_spdx, license_triage_json, host_fit_json, evidence_json) VALUES('acme/slot-a-only', ?, 'screened', 'eligible', ?, 'MIT', ?, '{}', '{}')",
                (SHA_A, utc_now_iso(), json.dumps({"spdx_id": "MIT", "requires_human_review": False})),
            )
        auth = resource_policy.internal_factory_core_authority("test")
        # Exact matching slot passes
        self.assertTrue(
            self.scout.assert_execution_allowed(
                "acme/slot-a-only", operation="docker_trial", effective_sha=SHA_A, scope=auth, slot_key="agent-skills-orchestration"
            )["ok"]
        )
        # Different valid slot MUST be denied!
        with self.assertRaisesRegex(PermissionError, "slot_key mismatch"):
            self.scout.assert_execution_allowed(
                "acme/slot-a-only", operation="docker_trial", effective_sha=SHA_A, scope=auth, slot_key="browser-automation"
            )

        # (b) retry() bumps writer_gen so concurrent stale inspect cannot overwrite retry fencing
        with self.db.connection() as conn:
            gen_before = int(conn.execute("SELECT writer_gen FROM resource_reviews WHERE repo='acme/slot-a-only'").fetchone()["writer_gen"])
        self.ri.retry("acme/slot-a-only", error="http_503")
        with self.db.connection() as conn:
            row_after = conn.execute("SELECT writer_gen, last_transport_error FROM resource_reviews WHERE repo='acme/slot-a-only'").fetchone()
        self.assertEqual(int(row_after["writer_gen"]), gen_before + 1)
        self.assertEqual(row_after["last_transport_error"], "http_503")

        # (c) Symlinked `runtime-docs` parent directory fails closed on BOTH read AND write!
        self.scout.bootstrap_runtime_artifacts(force=True)
        attacker_dir = self.tmp_root / "attacker_target"
        attacker_dir.mkdir()
        rt_dir = self.scout.runtime_docs_dir
        shutil.rmtree(rt_dir)
        rt_dir.symlink_to(attacker_dir)
        ok_rd, _, rd_reason = resource_policy.read_verified_runtime_artifact(self.db, self.scout.ai_index_md_path)
        self.assertFalse(ok_rd)
        self.assertEqual(rd_reason, "parent_symlink_or_unreadable")
        with self.assertRaises(PermissionError):
            resource_policy.write_runtime_artifact(self.db, self.scout.ai_index_md_path, "# must not escape\n")
        self.assertEqual(list(attacker_dir.iterdir()), [], "write_runtime_artifact escaped through symlinked parent!")
        rt_dir.unlink()

        # (d) Malformed/missing timestamps on active non-verifier_gated deploy barrier fail closed!
        bar_path = self.tmp_root / "tmp" / "malformed-barrier.json"
        coord = DeployCoordinator(barrier_path=bar_path, ttl_seconds=60.0, max_age_seconds=120.0)
        coord.request_deploy(target_sha=SHA_A, reason="bad_ts", requested_by="test")
        raw_bar = json.loads(bar_path.read_text(encoding="utf-8"))
        raw_bar["requested_at"] = "not-an-iso-date"
        raw_bar["updated_at"] = ""
        bar_path.write_text(json.dumps(raw_bar), encoding="utf-8")
        st_bad = coord.get_status()
        self.assertEqual(st_bad["status"], "failed")
        self.assertTrue(st_bad["recovery_required"])
        self.assertEqual(st_bad["last_error"], "barrier_timestamp_malformed_recovery_required")

        # (e) Concurrent same-key batch idempotency race: atomic claim prevents duplicate fetches!
        started_ev = threading.Event()
        release_ev = threading.Event()
        fetch_counter = {"n": 0}

        def _slow_fetch(url: str):
            fetch_counter["n"] += 1
            if url.endswith("/repos/acme/race-repo"):
                started_ev.set()
                release_ev.wait(timeout=5.0)
                return {
                    "id": 555, "full_name": "acme/race-repo", "private": False, "archived": False,
                    "default_branch": "main", "stargazers_count": 300, "pushed_at": "2026-12-26T00:00:00Z",
                    "description": "Race test", "license": {"spdx_id": "MIT"}, "topics": [],
                }
            if "/commits?per_page=1" in url:
                return [{"sha": SHA_A}]
            if "/git/trees/" in url:
                return {"truncated": False, "tree": [{"path": "README.md", "type": "blob"}]}
            if "/contents/README.md" in url:
                import base64
                return {"encoding": "base64", "content": base64.b64encode(b"ok").decode()}
            raise OSError(f"unexpected {url}")

        res_box: dict = {}

        def _run_first():
            res_box["first"] = self.ri.ingest_batch(
                ["acme/race-repo"], idempotency_key="concurrent-race-k1", fetch=_slow_fetch
            )

        t1 = threading.Thread(target=_run_first)
        t1.start()
        self.assertTrue(started_ev.wait(timeout=3.0))

        # Second concurrent caller with identical key & payload MUST get IdempotencyInProgressError without fetching!
        with self.assertRaises(IdempotencyInProgressError):
            self.ri.ingest_batch(["acme/race-repo"], idempotency_key="concurrent-race-k1", fetch=_slow_fetch)

        release_ev.set()
        t1.join(timeout=5.0)
        self.assertTrue(res_box["first"]["ok"])
        count_after_first = fetch_counter["n"]

        # Subsequent replay after completion returns cached result with 0 extra fetches
        replayed = self.ri.ingest_batch(["acme/race-repo"], idempotency_key="concurrent-race-k1", fetch=_slow_fetch)
        self.assertTrue(replayed["replayed"])
        self.assertEqual(fetch_counter["n"], count_after_first)

        # (f) Blocking transport exceeding per-item & total timeout caps returns promptly as timeout_deferred,
        #     records terminal idempotency state (same-key replay does 0 duplicate fetches), and commits 0 late DB writes!
        unblock_ev = threading.Event()
        hang_calls = {"n": 0}

        def _blocking_fetch(url: str):
            hang_calls["n"] += 1
            unblock_ev.wait(timeout=5.0)
            return {
                "id": 999, "full_name": "acme/hang-1", "private": False, "archived": False,
                "default_branch": "main", "stargazers_count": 300, "pushed_at": "2026-12-26T00:00:00Z",
                "description": "Late reply", "license": {"spdx_id": "MIT"}, "topics": [],
            }

        t0 = time.monotonic()
        to_res = self.ri.ingest_batch(
            ["acme/hang-1", "acme/hang-2"],
            idempotency_key="timeout-idem-k1",
            fetch=_blocking_fetch,
            item_timeout_seconds=0.12,
            total_timeout_seconds=0.22,
        )
        elapsed = time.monotonic() - t0
        self.assertLess(elapsed, 1.0, f"Blocking fetch blew past interruptible budget ({elapsed:.2f}s)")
        self.assertEqual(to_res["timed_out"], 2)
        self.assertTrue(all(it["status"] == "timeout_deferred" for it in to_res["items"]))

        # Replaying same key IMMEDIATELY returns deterministic terminal response with ZERO extra fetches!
        calls_before_replay = hang_calls["n"]
        to_replay = self.ri.ingest_batch(
            ["acme/hang-1", "acme/hang-2"],
            idempotency_key="timeout-idem-k1",
            fetch=_blocking_fetch,
        )
        self.assertTrue(to_replay["replayed"])
        self.assertEqual(to_replay["timed_out"], 2)
        self.assertEqual(hang_calls["n"], calls_before_replay)

        # Even AFTER the blocked read-only fetch unblocks, ZERO late DB mutations occur for acme/hang-1!
        unblock_ev.set()
        time.sleep(0.08)
        with self.db.connection() as conn:
            hang_rev = conn.execute("SELECT 1 FROM resource_reviews WHERE repo IN ('acme/hang-1','acme/hang-2')").fetchone()
            hang_cand = conn.execute("SELECT 1 FROM github_candidates WHERE repo_full_name IN ('acme/hang-1','acme/hang-2')").fetchone()
        self.assertIsNone(hang_rev)
        self.assertIsNone(hang_cand)

        # (g) Claim expiry takeover fencing: if a stale owner loses its expired claim to a new owner,
        #     stale finalization fails CAS (IdempotencyConflictError) and cannot overwrite the new owner's row!
        from control_plane.resource_intelligence import IdempotencyConflictError
        owner_swapped = threading.Event()
        takeover_done = threading.Event()

        def _fenced_fetch(url: str):
            if url.endswith("/repos/acme/fence-repo"):
                # Simulate claim expiring and being taken over by another owner mid-flight
                with self.db.transaction() as conn:
                    conn.execute(
                        """UPDATE resource_batch_idempotency
                              SET response_json = json_set(response_json, '$.owner', 'new_owner_999')
                            WHERE idempotency_key = 'fence-idem-k1'"""
                    )
                owner_swapped.set()
                takeover_done.set()
                return {
                    "id": 888, "full_name": "acme/fence-repo", "private": False, "archived": False,
                    "default_branch": "main", "stargazers_count": 300, "pushed_at": "2026-12-26T00:00:00Z",
                    "description": "Fence test", "license": {"spdx_id": "MIT"}, "topics": [],
                }
            if "/commits?per_page=1" in url:
                return [{"sha": SHA_A}]
            if "/git/trees/" in url:
                return {"truncated": False, "tree": [{"path": "README.md", "type": "blob"}]}
            if "/contents/README.md" in url:
                import base64
                return {"encoding": "base64", "content": base64.b64encode(b"ok").decode()}
            raise OSError(f"unexpected {url}")

        with self.assertRaises(IdempotencyConflictError):
            self.ri.ingest_batch(["acme/fence-repo"], idempotency_key="fence-idem-k1", fetch=_fenced_fetch)
        self.assertTrue(owner_swapped.is_set())
        with self.db.connection() as conn:
            fenced_row = conn.execute("SELECT response_json FROM resource_batch_idempotency WHERE idempotency_key='fence-idem-k1'").fetchone()
            fenced_rev = conn.execute("SELECT 1 FROM resource_reviews WHERE repo='acme/fence-repo'").fetchone()
            fenced_cand = conn.execute("SELECT 1 FROM github_candidates WHERE repo_full_name='acme/fence-repo'").fetchone()
        self.assertIsNotNone(fenced_row)
        self.assertEqual(json.loads(fenced_row["response_json"])["owner"], "new_owner_999")
        self.assertIsNone(fenced_rev, "Stale owner committed resource_reviews after losing claim!")
        self.assertIsNone(fenced_cand, "Stale owner committed github_candidates after losing claim!")

        # (h) Transactional fence inside EACH mutation boundary directly: upsert_candidate, retry (OSError), ingest_github_repo!
        stale_fence = ("fence-idem-k1", "stale_owner_old")
        # 1. upsert_candidate rejects inside BEGIN IMMEDIATE -> 0 rows in github_candidates & resource_provenance
        with self.assertRaises(IdempotencyConflictError):
            self.scout.upsert_candidate(
                {"full_name": "acme/stale-cand", "description": "demo", "license": "MIT", "stargazers_count": 100},
                allow_low_stars=True,
                source_tag="user_submitted",
                idempotency_fence=stale_fence,
            )
        # 2. retry() rejects inside BEGIN IMMEDIATE on OSError path -> 0 rows in resource_reviews
        with self.assertRaises(IdempotencyConflictError):
            self.ri.retry("acme/stale-retry", error="http_503", idempotency_fence=stale_fence, set_intake_at=True)
        # 3. ingest_github_repo() / distill_repo_blueprint() rejects inside BEGIN IMMEDIATE -> 0 blueprints or candidates
        fake_insp = {
            "ok": True,
            "repo_full_name": "acme/stale-bp",
            "repo_url": "https://github.com/acme/stale-bp",
            "complete": True,
            "meta": {
                "full_name": "acme/stale-bp", "name": "stale-bp", "private": False, "archived": False,
                "stargazers_count": 500, "language": "Python", "license": {"spdx_id": "MIT"}, "description": "demo",
            },
            "pre_audit": {"ok": True, "risk_level": "low", "findings": [], "structure": {}},
            "tree_paths": ["README.md", "src/app.py"],
            "manifests": {"README.md": "demo"},
        }
        with self.assertRaises(IdempotencyConflictError):
            self.scout.ingest_github_repo("acme/stale-bp", run_arena=False, inspection=fake_insp, idempotency_fence=stale_fence)
        with self.assertRaises(IdempotencyConflictError):
            self.scout.distill_repo_blueprint("acme/stale-bp", inspection=fake_insp, idempotency_fence=stale_fence)

        with self.db.connection() as conn:
            self.assertIsNone(conn.execute("SELECT 1 FROM github_candidates WHERE repo_full_name IN ('acme/stale-cand','acme/stale-bp')").fetchone())
            self.assertIsNone(conn.execute("SELECT 1 FROM resource_provenance WHERE repo IN ('acme/stale-cand','acme/stale-bp')").fetchone())
            self.assertIsNone(conn.execute("SELECT 1 FROM resource_reviews WHERE repo='acme/stale-retry'").fetchone())
            self.assertIsNone(conn.execute("SELECT 1 FROM github_blueprints WHERE repo_full_name='acme/stale-bp'").fetchone())

        # (i) Zero external side effects (arena, KB write, registry.json, watchlist/AI-index projections) on takeover AFTER _inspect_body commit!
        with self.assertRaises(ValueError):
            self.scout.ingest_github_repo("acme/stale-bp", run_arena=True, inspection=fake_insp, idempotency_fence=stale_fence)

        reg_before = self.scout.registry_path.read_text(encoding="utf-8")
        orig_inspect = self.ri.inspect

        def _takeover_after_inspect(*args, **kwargs):
            res = orig_inspect(*args, **kwargs)
            # Swap claim ownership IMMEDIATELY AFTER _inspect_body commits, right before ingest_github_repo / finalization!
            with self.db.transaction() as conn:
                conn.execute(
                    """UPDATE resource_batch_idempotency
                          SET response_json = json_set(response_json, '$.owner', 'post_inspect_owner_2')
                        WHERE idempotency_key = 'post-inspect-takeover-k1'"""
                )
            return res

        def _post_inspect_fetch(url: str):
            if url.endswith("/repos/acme/post-insp"):
                return {
                    "id": 777, "full_name": "acme/post-insp", "private": False, "archived": False,
                    "default_branch": "main", "stargazers_count": 400, "pushed_at": "2026-12-26T00:00:00Z",
                    "description": "Post inspect takeover test", "license": {"spdx_id": "MIT"}, "topics": [],
                }
            if "/commits?per_page=1" in url:
                return [{"sha": SHA_A}]
            if "/git/trees/" in url:
                return {"truncated": False, "tree": [{"path": "README.md", "type": "blob"}]}
            if "/contents/README.md" in url:
                import base64
                return {"encoding": "base64", "content": base64.b64encode(b"ok").decode()}
            raise OSError(f"unexpected {url}")

        with mock.patch.object(self.ri, "inspect", side_effect=_takeover_after_inspect), \
             mock.patch.object(self.scout, "run_head_to_head_arena") as m_arena, \
             mock.patch.object(self.scout, "sync_watchlist_markdown") as m_wl, \
             mock.patch.object(self.scout, "sync_ai_tooling_index_markdown") as m_idx:
            with self.assertRaises(IdempotencyConflictError):
                self.ri.ingest_batch(["acme/post-insp"], idempotency_key="post-inspect-takeover-k1", fetch=_post_inspect_fetch)
            m_arena.assert_not_called()
            m_wl.assert_not_called()
            m_idx.assert_not_called()
        self.assertEqual(self.scout.registry_path.read_text(encoding="utf-8"), reg_before)
        self.assertFalse((self.scout.blueprints_kb_dir / "acme-post-insp.md").exists())
        with self.db.connection() as conn:
            self.assertIsNone(conn.execute("SELECT 1 FROM github_blueprints WHERE repo_full_name='acme/post-insp'").fetchone())
            row_pi = conn.execute("SELECT response_json FROM resource_batch_idempotency WHERE idempotency_key='post-inspect-takeover-k1'").fetchone()
            self.assertEqual(json.loads(row_pi["response_json"])["owner"], "post_inspect_owner_2")

        # (j) Takeover during initial metadata fetch returning invalid/private OR identity-changed metadata:
        #     MUST NOT update resource_reviews OR call sync_ai_tooling_index_markdown!
        with self.db.transaction() as conn:
            conn.execute(
                """INSERT INTO resource_reviews(repo, sha, checked_at, decision, evidence_json, writer_gen)
                   VALUES('acme/err-fence-priv', ?, ?, 'screened', ?, 2)""",
                (SHA_A, utc_now_iso(), json.dumps({"github_id": 1001, "license": "MIT"})),
            )
            conn.execute(
                """INSERT INTO resource_reviews(repo, sha, checked_at, decision, evidence_json, writer_gen)
                   VALUES('acme/err-fence-id', ?, ?, 'screened', ?, 2)""",
                (SHA_A, utc_now_iso(), json.dumps({"github_id": 2002, "license": "MIT"})),
            )

        def _priv_takeover_fetch(url: str):
            with self.db.transaction() as conn:
                conn.execute(
                    "UPDATE resource_batch_idempotency SET response_json = json_set(response_json, '$.owner', 'err_owner_2') WHERE idempotency_key='err-priv-k1'"
                )
            return {"full_name": "acme/err-fence-priv", "private": True}

        def _id_mismatch_takeover_fetch(url: str):
            with self.db.transaction() as conn:
                conn.execute(
                    "UPDATE resource_batch_idempotency SET response_json = json_set(response_json, '$.owner', 'err_owner_3') WHERE idempotency_key='err-id-k1'"
                )
            return {"id": 99999, "full_name": "acme/err-fence-id", "private": False}

        with mock.patch.object(self.scout, "sync_ai_tooling_index_markdown") as m_idx_err:
            with self.assertRaises(IdempotencyConflictError):
                self.ri.ingest_batch(["acme/err-fence-priv"], idempotency_key="err-priv-k1", fetch=_priv_takeover_fetch)
            with self.assertRaises(IdempotencyConflictError):
                self.ri.ingest_batch(["acme/err-fence-id"], idempotency_key="err-id-k1", fetch=_id_mismatch_takeover_fetch)
            m_idx_err.assert_not_called()

        with self.db.connection() as conn:
            r_priv = conn.execute("SELECT decision, writer_gen FROM resource_reviews WHERE repo='acme/err-fence-priv'").fetchone()
            r_id = conn.execute("SELECT decision, writer_gen FROM resource_reviews WHERE repo='acme/err-fence-id'").fetchone()
        self.assertEqual(r_priv["decision"], "screened")
        self.assertEqual(int(r_priv["writer_gen"]), 2)
        self.assertEqual(r_id["decision"], "screened")
        self.assertEqual(int(r_id["writer_gen"]), 2)

        # (k) Runtime blueprint distillation MUST write strictly under runtime-docs/github-blueprints/
        #     and NEVER create files inside the git worktree (sf_root/knowledge-base/patterns/github-blueprints/).
        def _clean_bp_fetch(url: str):
            if url.endswith("/repos/acme/clean-runtime-bp"):
                return {
                    "id": 7701,
                    "full_name": "acme/clean-runtime-bp",
                    "html_url": "https://github.com/acme/clean-runtime-bp",
                    "description": "Apple Silicon MLX audio tool",
                    "stargazers_count": 320,
                    "language": "Python",
                    "default_branch": "main",
                    "pushed_at": "2026-12-20T00:00:00Z",
                    "license": {"spdx_id": "MIT"},
                }
            if "/commits?per_page=1" in url:
                return [{"sha": SHA_A}]
            if "/git/trees/" in url:
                return {"truncated": False, "tree": [{"path": "README.md", "type": "blob"}]}
            if "/contents/README.md" in url:
                import base64
                return {"encoding": "base64", "content": base64.b64encode(b"# Clean Runtime BP\n").decode()}
            raise OSError(f"unexpected {url}")

        bp_out = self.scout.distill_repo_blueprint("acme/clean-runtime-bp", fetcher_fn=_clean_bp_fetch)
        self.assertTrue(bp_out["ok"])
        kb_doc_path = Path(bp_out["blueprint"]["kb_doc_path"])
        self.assertTrue(kb_doc_path.is_file())
        self.assertTrue(kb_doc_path.is_relative_to(self.scout.runtime_docs_dir / "github-blueprints"))
        self.assertFalse((self.tmp_root / "knowledge-base" / "patterns" / "github-blueprints" / "acme-clean-runtime-bp.md").exists())


if __name__ == "__main__":
    unittest.main()
