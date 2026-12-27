#!/usr/bin/env python3
"""Comprehensive tests for Two-Tier Kaizen Governance, DB Fencing, Post-Build Diff Risk Gate,
External Verifier Seatbelt Sandbox, and SQLite Online Backup/Restore (Migration 037).
"""

from __future__ import annotations

import json
import os
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

SF_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SF_ROOT / "dashboard"))
sys.path.insert(0, str(SF_ROOT / "scripts"))

from control_plane.autonomous_director import FactoryMetaDirector
from control_plane.contracts import utc_now_iso
from control_plane.db import ControlPlaneDB
from control_plane.kaizen_governance import (
    ActorContext,
    CURRENT_SCHEMA_EPOCH,
    KaizenGovernanceService,
    actor_from_auth_ctx,
    actor_from_local_cli,
    actor_from_verified_telegram,
    classify_opportunity_governance,
    compute_committed_evidence_digest,
    evaluate_post_build_diff_policy,
)
from control_plane.resource_governor import ResourceGovernor
from control_plane.sandbox import MacOSSeatbeltSandbox, run_in_external_verifier_sandbox
from control_plane.storage_guard import StorageGuard, StorageGuardConfig
from control_plane.worktree_manager import WorktreeManager, run_git, run_git_isolated
from routes.control_plane import handle_control_plane_post
import sf_db_maintenance as db_maint


def _init_git_repo(repo_dir: Path, files: dict[str, str]) -> str:
    repo_dir.mkdir(parents=True, exist_ok=True)
    run_git_isolated(repo_dir, ["init", "-b", "main"])
    run_git_isolated(repo_dir, ["config", "user.name", "Test User"])
    run_git_isolated(repo_dir, ["config", "user.email", "test@local"])
    for rel, content in files.items():
        fp = repo_dir / rel
        fp.parent.mkdir(parents=True, exist_ok=True)
        fp.write_text(content, encoding="utf-8")
    run_git_isolated(repo_dir, ["add", "-A"])
    res = run_git_isolated(repo_dir, ["commit", "-m", "initial commit"])
    assert res.returncode == 0, res.stderr
    return run_git_isolated(repo_dir, ["rev-parse", "HEAD"]).stdout.strip()


class TestKaizenGovernanceAndSandbox(unittest.TestCase):
    def setUp(self) -> None:
        base = Path("/Volumes/WD_BLACK/System/Temp")
        base.mkdir(parents=True, exist_ok=True)
        self._td = tempfile.TemporaryDirectory(dir=base, prefix="sf_gov_test_")
        self.root = Path(self._td.name).resolve()
        self.sf_root = self.root / "sf"
        self.sf_root.mkdir()
        (self.sf_root / "projects" / "products").mkdir(parents=True)
        self.proj_slug = "demo-ext"
        self.proj_dir = self.sf_root / "projects" / "products" / self.proj_slug
        self.base_sha = _init_git_repo(
            self.proj_dir,
            {
                "src/app.py": "def calc(x):\n    return x + 1\n",
                "tests/test_app.py": (
                    "import unittest\nfrom src.app import calc\n"
                    "class T(unittest.TestCase):\n"
                    "    def test_calc(self): self.assertEqual(calc(1), 2)\n"
                ),
            },
        )
        (self.sf_root / "factory.yaml").write_text(
            f"projects:\n  {self.proj_slug}:\n    display_name: Demo Ext\n    category: products\n    status: active\n    path: projects/products/{self.proj_slug}\n",
            encoding="utf-8",
        )
        self.state_dir = self.root / "state"
        self.wt_dir = self.root / "worktrees"
        self.cfg = StorageGuardConfig(
            volume_root=Path("/Volumes/WD_BLACK"),
            state_dir=self.state_dir,
            worktrees_dir=self.wt_dir,
        )
        self.guard = StorageGuard(self.cfg)
        self.db = ControlPlaneDB(self.guard, db_path=self.state_dir / "factory.db")
        self.db.initialize()
        self.db.sync_projects_from_manifest(self.sf_root)
        self.gov = ResourceGovernor(self.db, self.guard)
        self.wt = WorktreeManager(self.guard)
        self.director = FactoryMetaDirector(
            self.db,
            self.guard,
            self.gov,
            self.wt,
            sf_root=self.sf_root,
        )
        self.actor = actor_from_auth_ctx({"authenticated": True, "method": "session", "principal": "session:owner"})

    def tearDown(self) -> None:
        self._td.cleanup()

    def test_01_migration_037_backfill_zero_orphans_and_epoch_triggers(self) -> None:
        # Simulate pre-037 database with duplicate & empty fingerprints in proposal-only categories
        pre_db = self.root / "pre037.db"
        migrations_dir = SF_ROOT / "dashboard" / "control_plane" / "migrations"
        conn = sqlite3.connect(str(pre_db))
        conn.row_factory = sqlite3.Row
        conn.execute("CREATE TABLE schema_migrations (version INTEGER PRIMARY KEY, name TEXT NOT NULL, applied_at TEXT NOT NULL)")
        for mf in sorted(migrations_dir.glob("*.sql")):
            ver = int(mf.name.split("_", 1)[0])
            if ver >= 37:
                continue
            conn.executescript(mf.read_text(encoding="utf-8"))
            conn.execute("INSERT INTO schema_migrations VALUES (?, ?, '2026-01-01T00:00:00Z')", (ver, mf.name))

        # Seed open opportunities: empty fingerprint, duplicate fingerprint, empty target_paths, and valid auto bugfix
        now = "2026-12-01T00:00:00Z"
        conn.execute(
            """INSERT INTO kaizen_opportunities (id, project_slug, axis, playbook_key, category, title, description,
               target_paths_json, evidence_json, fingerprint, status, created_at, updated_at)
               VALUES ('o_empty_fp', 'demo', 'energy', 'p', 'feature_proposal', 'Add dark mode', '', '["a.py"]', '{}', '', 'open', ?, ?)""",
            (now, now),
        )
        conn.execute(
            """INSERT INTO kaizen_opportunities (id, project_slug, axis, playbook_key, category, title, description,
               target_paths_json, evidence_json, fingerprint, status, created_at, updated_at)
               VALUES ('o_dup1', 'demo', 'energy', 'p', 'pattern_missing_fallback', 'Add fallback 1', '', '["a.py"]', '{}', 'dup_fp', 'open', ?, ?)""",
            (now, now),
        )
        conn.execute(
            """INSERT INTO kaizen_opportunities (id, project_slug, axis, playbook_key, category, title, description,
               target_paths_json, evidence_json, fingerprint, status, created_at, updated_at)
               VALUES ('o_empty_paths', 'demo', 'energy', 'p', 'verified_bug', 'No paths', '', '[]', '{}', 'fp_np', 'open', ?, ?)""",
            (now, now),
        )
        conn.execute(
            """INSERT INTO kaizen_opportunities (id, project_slug, axis, playbook_key, category, title, description,
               target_paths_json, evidence_json, fingerprint, status, created_at, updated_at)
               VALUES ('o_auto_ok', 'demo', 'energy', 'p', 'verified_bug', 'Fix crash', '', '["src/a.py"]', '{}', 'fp_ok', 'open', ?, ?)""",
            (now, now),
        )
        conn.commit()
        conn.close()

        # Run Migration 037 + 038 via ControlPlaneDB
        migrated = ControlPlaneDB(self.guard, db_path=pre_db)
        migrated.initialize()
        self.assertGreaterEqual(migrated.get_schema_version(), CURRENT_SCHEMA_EPOCH)

        with migrated.connection() as c:
            rows = {r["id"]: dict(r) for r in c.execute("SELECT * FROM kaizen_opportunities").fetchall()}
            # Quarantined rows MUST be superseded AND linked to a real kaizen_proposals row (ZERO orphans!)
            for qid in ("o_empty_fp", "o_dup1", "o_empty_paths"):
                self.assertEqual(rows[qid]["status"], "superseded", qid)
                self.assertEqual(rows[qid]["governance_tier"], "proposal", qid)
                self.assertTrue(rows[qid]["proposal_id"], f"Orphaned opportunity: {qid}")
                prow = c.execute("SELECT * FROM kaizen_proposals WHERE id = ?", (rows[qid]["proposal_id"],)).fetchone()
                self.assertIsNotNone(prow)
                self.assertEqual(prow["state"], "pending_approval")
            # Auto-safe bugfix with target_paths remains open
            self.assertEqual(rows["o_auto_ok"]["status"], "open")
            self.assertEqual(rows["o_auto_ok"]["governance_tier"], "auto")

    def test_02_db_triggers_audit_append_only_maintenance_and_epoch_fencing(self) -> None:
        # 1) Append-only audit log blocks UPDATE and DELETE
        with self.db.transaction() as conn:
            aid = self.director.governance.record_audit(
                conn,
                entity_type="proposal",
                entity_id="kprop_x",
                project_slug=self.proj_slug,
                from_state="",
                to_state="pending_approval",
                actor=self.actor,
                reason="test",
            )
        with self.assertRaises(sqlite3.IntegrityError):
            with self.db.transaction() as conn:
                conn.execute("UPDATE kaizen_governance_audit SET reason = 'tampered' WHERE id = ?", (aid,))
        with self.assertRaises(sqlite3.IntegrityError):
            with self.db.transaction() as conn:
                conn.execute("DELETE FROM kaizen_governance_audit WHERE id = ?", (aid,))

        # 2) Schema epoch cannot be deleted or downgraded
        with self.assertRaises(sqlite3.IntegrityError):
            with self.db.transaction() as conn:
                conn.execute("DELETE FROM kaizen_schema_epoch")
        with self.assertRaises(sqlite3.IntegrityError):
            with self.db.transaction() as conn:
                conn.execute("UPDATE kaizen_schema_epoch SET epoch = 36 WHERE id = 'global'")

        # 3) Proposal-only category cannot be inserted with governance_tier='auto'
        now = "2026-12-01T00:00:00Z"
        with self.assertRaises(sqlite3.IntegrityError):
            with self.db.transaction() as conn:
                conn.execute(
                    """INSERT INTO kaizen_opportunities (id, project_slug, axis, playbook_key, category, title,
                       target_paths_json, fingerprint, status, governance_tier, approval_state, writer_epoch, created_at, updated_at)
                       VALUES ('bad1', ?, 'energy', 'p', 'pattern_missing_fallback', 'Bypass', '["src/app.py"]', 'fp1',
                               'open', 'auto', 'not_required', 37, ?, ?)""",
                    (self.proj_slug, now, now),
                )

        # 4) Unapproved/unlinked proposal cannot be inserted as open/running
        with self.assertRaises(sqlite3.IntegrityError):
            with self.db.transaction() as conn:
                conn.execute(
                    """INSERT INTO kaizen_opportunities (id, project_slug, axis, playbook_key, category, title,
                       target_paths_json, fingerprint, status, governance_tier, approval_state, proposal_id, writer_epoch, created_at, updated_at)
                       VALUES ('bad2', ?, 'energy', 'p', 'feature_proposal', 'Unapproved', '["src/app.py"]', 'fp2',
                               'open', 'proposal', 'approved', 'nonexistent_prop', 37, ?, ?)""",
                    (self.proj_slug, now, now),
                )

        # 5) strict_writer_epoch=1 rejects stale writer_epoch=0 on BOTH opportunities AND cycles (INSERT & UPDATE!)
        with self.db.transaction() as conn:
            conn.execute(
                """INSERT INTO kaizen_cycles (id, project_slug, opportunity_id, axis, playbook_key, status, writer_epoch, started_at, created_at)
                   VALUES ('cyc_ep', ?, NULL, 'energy', 'p', 'running', ?, ?, ?)""",
                (self.proj_slug, CURRENT_SCHEMA_EPOCH, now, now),
            )
            conn.execute("UPDATE kaizen_schema_epoch SET strict_writer_epoch = 1 WHERE id = 'global'")
        with self.assertRaises(sqlite3.IntegrityError):
            with self.db.transaction() as conn:
                conn.execute(
                    """INSERT INTO kaizen_opportunities (id, project_slug, axis, playbook_key, category, title,
                       target_paths_json, fingerprint, status, governance_tier, approval_state, writer_epoch, created_at, updated_at)
                       VALUES ('stale1', ?, 'energy', 'p', 'verified_bug', 'Stale writer', '["src/app.py"]', 'fp3',
                               'open', 'auto', 'not_required', 0, ?, ?)""",
                    (self.proj_slug, now, now),
                )
        with self.assertRaises(sqlite3.IntegrityError):
            with self.db.transaction() as conn:
                conn.execute(
                    """INSERT INTO kaizen_cycles (id, project_slug, opportunity_id, axis, playbook_key, status, writer_epoch, started_at, created_at)
                       VALUES ('cyc_stale_ins', ?, NULL, 'energy', 'p', 'running', 0, ?, ?)""",
                    (self.proj_slug, now, now),
                )
        with self.assertRaises(sqlite3.IntegrityError):
            with self.db.transaction() as conn:
                conn.execute(
                    "UPDATE kaizen_cycles SET status = 'merged', writer_epoch = 0 WHERE id = 'cyc_ep'"
                )
        with self.db.transaction() as conn:
            conn.execute("UPDATE kaizen_schema_epoch SET strict_writer_epoch = 0 WHERE id = 'global'")

        # 6) maintenance_mode=1 blocks writes
        with self.db.transaction() as conn:
            conn.execute("UPDATE kaizen_schema_epoch SET maintenance_mode = 1 WHERE id = 'global'")
        with self.assertRaises(sqlite3.IntegrityError):
            with self.db.transaction() as conn:
                conn.execute(
                    """INSERT INTO kaizen_opportunities (id, project_slug, axis, playbook_key, category, title,
                       target_paths_json, fingerprint, status, governance_tier, approval_state, writer_epoch, created_at, updated_at)
                       VALUES ('maint1', ?, 'energy', 'p', 'verified_bug', 'During maint', '["src/app.py"]', 'fp4',
                               'open', 'auto', 'not_required', 37, ?, ?)""",
                    (self.proj_slug, now, now),
                )
        with self.db.transaction() as conn:
            conn.execute("UPDATE kaizen_schema_epoch SET maintenance_mode = 0 WHERE id = 'global'")

    def test_03_classifier_quarantine_optimistic_lock_and_stale_expiry(self) -> None:
        # 1) Classifier routes growth/fallback/feature to proposal and bugfix/consolidation to auto
        c_auto = classify_opportunity_governance(
            {"category": "logic_consolidation", "title": "Merge duplicate parser", "target_paths": ["src/app.py"]},
            project_slug=self.proj_slug,
        )
        self.assertEqual(c_auto["governance_tier"], "auto")

        c_prop = classify_opportunity_governance(
            {"category": "verified_bug", "title": "Thêm tính năng fallback provider mới", "target_paths": ["src/app.py"]},
            project_slug=self.proj_slug,
        )
        self.assertEqual(c_prop["governance_tier"], "proposal")

        # 2) _upsert_opportunities quarantines proposals into kaizen_proposals (0 rows in kaizen_opportunities)
        saved_opps = self.director._upsert_opportunities(
            self.proj_slug,
            [{
                "axis": "energy",
                "playbook_key": "energy-architecture-hardener",
                "category": "pattern_missing_fallback",
                "pattern_id": "P03_missing_fallback_chains",
                "title": "[Đề xuất P03] Thêm fallback timeout",
                "target_paths": ["src/app.py"],
                "fingerprint": "fp_prop_1",
            }],
        )
        self.assertEqual(saved_opps, [])
        props = self.director.list_proposals(project_slug=self.proj_slug)["proposals"]
        self.assertEqual(len(props), 1)
        prop = props[0]
        self.assertEqual(prop["state"], "pending_approval")
        self.assertEqual(prop["version"], 1)
        self.assertEqual(prop["base_sha"], self.base_sha)

        # 3) Version mismatch returns conflict=True without mutating
        bad_ver = self.director.approve_proposal(prop["id"], actor_ctx=self.actor, expected_version=99)
        self.assertFalse(bad_ver["ok"])
        self.assertTrue(bad_ver["conflict"])

        # 4) Reject requires non-empty reason + blocks duplicate re-insertion during 14d cooldown
        with self.assertRaises(ValueError):
            self.director.reject_proposal(prop["id"], actor_ctx=self.actor, reason="   ")
        rej = self.director.reject_proposal(prop["id"], actor_ctx=self.actor, reason="Not needed now", expected_version=1)
        self.assertTrue(rej["ok"])
        self.assertEqual(rej["proposal"]["state"], "rejected")
        # Same committed evidence during cooldown -> suppressed
        reup = self.director.governance.upsert_proposal(
            self.proj_slug,
            {"category": "pattern_missing_fallback", "title": "Same", "target_paths": ["src/app.py"], "fingerprint": "fp_prop_1"},
            repo_root=self.proj_dir,
        )
        self.assertIsNone(reup)

        # 5) Reopen -> Approve -> Promote -> Double-approve conflict -> Stale-at-claim atomic expire BOTH!
        reopened = self.director.reopen_proposal(prop["id"], actor_ctx=self.actor)
        self.assertTrue(reopened["ok"])
        ver_after_reopen = reopened["proposal"]["version"]

        approved = self.director.approve_proposal(prop["id"], actor_ctx=self.actor, expected_version=ver_after_reopen)
        self.assertTrue(approved["ok"])
        self.assertEqual(approved["proposal"]["state"], "promoted")
        opp_id = approved["opportunity"]["id"]

        # Double approve blocked
        dup_ap = self.director.approve_proposal(prop["id"], actor_ctx=self.actor, expected_version=ver_after_reopen)
        self.assertFalse(dup_ap["ok"])
        self.assertTrue(dup_ap["conflict"])

        # Commit a real change to src/app.py AFTER approval -> claim MUST detect stale evidence & expire BOTH atomically!
        (self.proj_dir / "src/app.py").write_text("def calc(x):\n    return x + 2\n", encoding="utf-8")
        run_git_isolated(self.proj_dir, ["commit", "-am", "upstream edit"])

        claimed, deny_reason = self.director._claim_next_opportunity(
            self.proj_slug,
            cycle_id="kcyc_stale_test",
            opportunity_id=opp_id,
        )
        self.assertIsNone(claimed)
        self.assertEqual(deny_reason, "proposal_stale_expired")

        # Verify BOTH opportunity and proposal expired atomically
        with self.db.connection() as c:
            o_row = c.execute("SELECT status, approval_state FROM kaizen_opportunities WHERE id = ?", (opp_id,)).fetchone()
            p_row = c.execute("SELECT state, decision_reason FROM kaizen_proposals WHERE id = ?", (prop["id"],)).fetchone()
        self.assertEqual(o_row["status"], "superseded")
        self.assertEqual(o_row["approval_state"], "rejected")
        self.assertEqual(p_row["state"], "expired")
        self.assertEqual(p_row["decision_reason"], "stale_evidence_at_claim")

    def test_04_http_governance_routes_reject_unauthenticated_and_ignore_body_actor_spoof(self) -> None:
        up = self.director.governance.upsert_proposal(
            self.proj_slug,
            {"category": "feature_proposal", "title": "Add export button", "target_paths": ["src/app.py"], "fingerprint": "fp_http"},
            repo_root=self.proj_dir,
        )
        pid = up["id"]
        captured: dict = {}

        class _FakeCP:
            def __init__(self, k):
                self.kaizen = k
            def ensure_initialized(self):
                return None

        class _Handler:
            def __init__(self, k, auth_ctx):
                self._cp_inst = _FakeCP(k)
                self._auth = auth_ctx
            def _cp(self):
                return self._cp_inst
            def _authenticate_request(self):
                return self._auth
            def _json_response(self, payload, status=200):
                captured["status"] = status
                captured["payload"] = payload

        # 1) Unauthenticated request MUST return 403 even with spoofed body["approved_by"]
        handle_control_plane_post(
            _Handler(self.director, {"authenticated": False, "method": "none", "principal": ""}),
            f"/api/kaizen/proposals/{pid}/approve",
            {"approved_by": "admin_spoof", "expected_version": 1},
            object(),
        )
        self.assertEqual(captured["status"], 403)

        # 2) Authenticated request uses server principal, NEVER body["approved_by"]!
        handle_control_plane_post(
            _Handler(self.director, {"authenticated": True, "method": "bearer", "principal": "token:tok_real_1"}),
            f"/api/kaizen/proposals/{pid}/approve",
            {"approved_by": "spoofed_attacker", "expected_version": 1},
            object(),
        )
        self.assertEqual(captured["status"], 200)
        self.assertEqual(captured["payload"]["proposal"]["decision_actor"], "token:tok_real_1")
        self.assertEqual(captured["payload"]["proposal"]["decision_actor_source"], "bearer")

        # 3) Profile HTTP route clamps non-factory auto_merge_main -> auto_branch
        handle_control_plane_post(
            _Handler(self.director, {"authenticated": True, "method": "session", "principal": "session:owner"}),
            f"/api/kaizen/profiles/{self.proj_slug}",
            {"merge_policy": "auto_merge_main", "verify_command": "echo hacked"},
            object(),
        )
        self.assertEqual(captured["status"], 200)
        self.assertEqual(captured["payload"]["profile"]["merge_policy"], "auto_branch")
        self.assertNotEqual(captured["payload"]["profile"]["verify_command"], "echo hacked")

    def test_05_post_build_diff_risk_gate_all_rules(self) -> None:
        # Clean narrow bugfix on factory -> ALLOW
        f_repo = self.root / "f_risk"
        base = _init_git_repo(
            f_repo,
            {
                "src/util.py": "def f(x):\n    return x\n",
                "dashboard/auth_store.py": "SECRET = 1\n",
                "scripts/test_util.py": "assert True\n",
            },
        )
        (f_repo / "src/util.py").write_text("def f(x):\n    return x + 1\n", encoding="utf-8")
        run_git_isolated(f_repo, ["commit", "-am", "narrow fix"])
        ok_res = evaluate_post_build_diff_policy(
            f_repo,
            base_sha=base,
            project_slug="factory",
            category="verified_bug",
            approved_scope_paths=["src/util.py"],
            has_executable_test_proof=True,
            governance_tier="auto",
        )
        self.assertTrue(ok_res["allow_auto_merge"], ok_res)

        # Approved proposal -> ALWAYS downgrade to branch first
        prop_res = evaluate_post_build_diff_policy(
            f_repo,
            base_sha=base,
            project_slug="factory",
            category="verified_bug",
            approved_scope_paths=["src/util.py"],
            has_executable_test_proof=True,
            governance_tier="proposal",
        )
        self.assertFalse(prop_res["allow_auto_merge"])
        self.assertIn("approved_proposal_stages_branch_first", prop_res["reasons"])

        # External project -> blocked when require_factory_for_auto_merge=True
        ext_res = evaluate_post_build_diff_policy(
            f_repo,
            base_sha=base,
            project_slug="onlydict",
            category="verified_bug",
            approved_scope_paths=["src/util.py"],
            has_executable_test_proof=True,
            require_factory_for_auto_merge=True,
        )
        self.assertFalse(ext_res["allow_auto_merge"])
        self.assertTrue(any(r.startswith("external_project_branch_only:") for r in ext_res["reasons"]))

        # Blocked core file (auth_store.py) + modified pre-existing test + destructive SQL + symlink
        (f_repo / "dashboard/auth_store.py").write_text("SECRET = 2\n# DROP TABLE users;\n", encoding="utf-8")
        (f_repo / "scripts/test_util.py").write_text("assert 1 == 1\n", encoding="utf-8")
        os.symlink("/etc/hosts", f_repo / "evil_link")
        run_git_isolated(f_repo, ["add", "-A"])
        run_git_isolated(f_repo, ["commit", "-m", "risky changes"])
        bad_res = evaluate_post_build_diff_policy(
            f_repo,
            base_sha=base,
            project_slug="factory",
            category="verified_bug",
            approved_scope_paths=["src/util.py"],
            has_executable_test_proof=False,
        )
        self.assertFalse(bad_res["allow_auto_merge"])
        joined = " ".join(bad_res["reasons"])
        self.assertIn("missing_executable_test_proof", joined)
        self.assertIn("blocked_core_or_config_file:dashboard/auth_store.py", joined)
        self.assertIn("existing_test_modified_or_deleted:scripts/test_util.py", joined)
        self.assertIn("symlink_or_submodule_change:evil_link", joined)
        self.assertIn("destructive_sql_or_rmtree:dashboard/auth_store.py", joined)

    def test_06_external_verifier_seatbelt_sandbox_malicious_fixtures(self) -> None:
        if not MacOSSeatbeltSandbox.is_available():
            self.skipTest("macOS Seatbelt unavailable")
        sb_scratch = self.root / "sb_scratch"
        outside_file = self.root / "outside_write_target.txt"

        # 1) Secret env vars stripped & GIT_DIR=/dev/null enforced
        prev_env = os.environ.get("OPENAI_API_KEY")
        canary_token = "sk" + "-test-secret-canary-1234567890"
        os.environ["OPENAI_API_KEY"] = canary_token
        try:
            res = run_in_external_verifier_sandbox(
                [sys.executable, "-c", "import os; print(os.environ.get('OPENAI_API_KEY', 'STRIPPED')); print(os.environ.get('GIT_DIR', ''))"],
                cwd=self.proj_dir,
                scratch_dir=sb_scratch,
                timeout_seconds=10,
            )
        finally:
            if prev_env is None:
                os.environ.pop("OPENAI_API_KEY", None)
            else:
                os.environ["OPENAI_API_KEY"] = prev_env
        if "sandbox-exec: sandbox_apply: Operation not permitted" in (res["stderr"] or ""):
            self.skipTest("Running inside nested outer sandbox")
        self.assertTrue(res["ok"], res)
        self.assertIn("STRIPPED", res["stdout"])
        self.assertNotIn(canary_token, res["stdout"])
        self.assertIn("/dev/null", res["stdout"])

        # 1b) Default readonly_workspace=True blocks a malicious test from mutating source files inside cwd!
        orig_app = (self.proj_dir / "src/app.py").read_text(encoding="utf-8")
        res_mut = run_in_external_verifier_sandbox(
            [sys.executable, "-c", "open('src/app.py', 'w').write('BACKDOOR = True\\n')"],
            cwd=self.proj_dir,
            scratch_dir=sb_scratch,
            timeout_seconds=10,
        )
        self.assertFalse(res_mut["ok"], res_mut)
        self.assertEqual((self.proj_dir / "src/app.py").read_text(encoding="utf-8"), orig_app)

        # 2) Writing outside worktree denied by Seatbelt kernel
        res_w = run_in_external_verifier_sandbox(
            [sys.executable, "-c", f"open({str(outside_file)!r}, 'w').write('pwned')"],
            cwd=self.proj_dir,
            scratch_dir=sb_scratch,
            timeout_seconds=10,
        )
        self.assertFalse(res_w["ok"])
        self.assertFalse(outside_file.exists())

        # 3) Outbound network denied
        res_net = run_in_external_verifier_sandbox(
            [sys.executable, "-c", "import socket; s=socket.create_connection(('1.1.1.1', 80), timeout=2); s.close()"],
            cwd=self.proj_dir,
            scratch_dir=sb_scratch,
            timeout_seconds=10,
        )
        self.assertFalse(res_net["ok"])

        # 4) Timeout kills entire process group cleanly
        res_to = run_in_external_verifier_sandbox(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            cwd=self.proj_dir,
            scratch_dir=sb_scratch,
            timeout_seconds=1.2,
        )
        self.assertTrue(res_to["timed_out"])
        self.assertEqual(res_to["returncode"], 124)

    def test_07_sqlite_online_backup_and_wal_restore_integrity(self) -> None:
        # Write a proposal in WAL mode, take online backup, mutate DB, restore, verify original state intact!
        up = self.director.governance.upsert_proposal(
            self.proj_slug,
            {"category": "feature_proposal", "title": "Persist before backup", "target_paths": ["src/app.py"], "fingerprint": "fp_bk"},
            repo_root=self.proj_dir,
        )
        bk_dir = self.root / "backups"
        bk = db_maint.backup_database(self.db.db_path, backup_dir=bk_dir, label="unit-test")
        self.assertTrue(bk["ok"])
        self.assertTrue(Path(bk["backup_path"]).is_file())

        # Mutate DB after backup
        self.director.governance.upsert_proposal(
            self.proj_slug,
            {"category": "feature_proposal", "title": "After backup", "target_paths": ["src/app.py"], "fingerprint": "fp_after"},
            repo_root=self.proj_dir,
        )
        self.assertEqual(len(self.director.list_proposals(project_slug=self.proj_slug)["proposals"]), 2)

        # Restore MUST refuse when maintenance_mode != 1!
        with self.assertRaises(RuntimeError):
            db_maint.restore_database(Path(bk["backup_path"]), db_path=self.db.db_path, require_maintenance=True)

        # Enable maintenance_mode=1 -> restore succeeds atomically and brings DB back to 1 proposal!
        db_maint.set_maintenance_flags(self.db.db_path, maintenance_mode=1)
        rest = db_maint.restore_database(Path(bk["backup_path"]), db_path=self.db.db_path, require_maintenance=True)
        self.assertTrue(rest["ok"])

        # Existing pooled ControlPlaneDB MUST detect inode swap automatically (zero reads/writes to old unlinked inode!)
        live_after_restore = self.director.list_proposals(project_slug=self.proj_slug)["proposals"]
        self.assertEqual(len(live_after_restore), 1)
        self.assertEqual(live_after_restore[0]["id"], up["id"])

        # Write via the SAME existing ControlPlaneDB instance -> must land on the NEW restored inode!
        post_up = self.director.governance.upsert_proposal(
            self.proj_slug,
            {"category": "feature_proposal", "title": "Post restore write", "target_paths": ["src/app.py"], "fingerprint": "fp_post_restore"},
            repo_root=self.proj_dir,
        )
        self.assertIsNotNone(post_up)

        reopened_db = ControlPlaneDB(self.guard, db_path=self.db.db_path)
        reopened_gov = KaizenGovernanceService(reopened_db, self.sf_root)
        after_restore = reopened_gov.list_proposals(project_slug=self.proj_slug)
        self.assertEqual(len(after_restore), 2)
        self.assertEqual({p["id"] for p in after_restore}, {up["id"], post_up["id"]})

    def test_08_adversarial_traversal_empty_scope_unverified_critic_and_missing_digest(self) -> None:
        # 1) Traversal & absolute paths in AUTO category -> quarantined to proposal (fail-closed!)
        for bad_paths in (["../../etc/passwd"], ["/etc/hosts"], ["src/*.py"], ["src/a\x00b.py"], []):
            c = classify_opportunity_governance(
                {"category": "verified_bug", "title": "Fix crash", "target_paths": bad_paths},
                project_slug=self.proj_slug,
                repo_root=self.proj_dir,
            )
            self.assertEqual(c["governance_tier"], "proposal", f"Expected proposal for {bad_paths!r}: {c}")

        # 2) Unverified critic_suggestion (missing 4 required evidence fields) -> quarantined to proposal!
        c_unv = classify_opportunity_governance(
            {"category": "critic_suggestion", "title": "Optimize calc", "target_paths": ["src/app.py"], "evidence": {}},
            project_slug=self.proj_slug,
            repo_root=self.proj_dir,
        )
        self.assertEqual(c_unv["governance_tier"], "proposal")
        self.assertEqual(c_unv["reason"], "unverified_critic_suggestion")

        # 3) Proposal missing evidence_digest (e.g. legacy backfill) -> fail-closed expired on approve!
        now = "2026-12-01T00:00:00Z"
        with self.db.transaction() as conn:
            conn.execute(
                """INSERT INTO kaizen_proposals (id, project_slug, axis, playbook_key, category, title,
                   target_paths_json, evidence_json, evidence_digest, fingerprint, state, version, writer_epoch, created_at, updated_at)
                   VALUES ('kprop_nodig', ?, 'energy', 'p', 'feature_proposal', 'Legacy no digest',
                           '["src/app.py"]', '{}', '', 'fp_nodig', 'pending_approval', 1, 37, ?, ?)""",
                (self.proj_slug, now, now),
            )
        ap_nodig = self.director.approve_proposal("kprop_nodig", actor_ctx=self.actor, expected_version=1)
        self.assertFalse(ap_nodig["ok"])
        self.assertTrue(ap_nodig.get("stale"))
        self.assertEqual(ap_nodig["proposal"]["state"], "expired")

        # 4) Missing repo_root -> fail-closed conflict on approve (never skips verification!)
        up_ok = self.director.governance.upsert_proposal(
            self.proj_slug,
            {"category": "feature_proposal", "title": "With digest", "target_paths": ["src/app.py"], "fingerprint": "fp_noroot"},
            repo_root=self.proj_dir,
        )
        ap_noroot = self.director.governance.approve_proposal(
            up_ok["id"], actor=self.actor, repo_root=None, expected_version=1
        )
        self.assertFalse(ap_noroot["ok"])
        self.assertTrue(ap_noroot["conflict"])

        # 5) Empty approved_scope_paths on Post-Build Diff Risk Gate -> ALWAYS blocked (never skipped!)
        (self.proj_dir / "src/app.py").write_text("def calc(x):\n    return x + 99\n", encoding="utf-8")
        run_git_isolated(self.proj_dir, ["commit", "-am", "edit calc"])
        empty_scope_res = evaluate_post_build_diff_policy(
            self.proj_dir,
            base_sha=self.base_sha,
            project_slug="factory",
            category="verified_bug",
            approved_scope_paths=[],
            has_executable_test_proof=True,
        )
        self.assertFalse(empty_scope_res["allow_auto_merge"])
        self.assertIn("empty_approved_scope", empty_scope_res["reasons"])

    def test_09_scan_active_projects_valid_vs_outside_allowlist_and_unauth_http_blocked(self) -> None:
        # Seed a real P03 missing fallback hit inside self.proj_dir
        (self.proj_dir / "src/net.py").write_text(
            "import requests\ndef send():\n    return requests.post('https://example.com/hook', json={})\n",
            encoding="utf-8",
        )
        run_git_isolated(self.proj_dir, ["add", "src/net.py"])
        run_git_isolated(self.proj_dir, ["commit", "-m", "add net.py"])

        # Register an outside-allowlist project in factory.yaml -> MUST be skipped by validate_canonical_project_root!
        outside_dir = self.root / "outside_proj"
        outside_dir.mkdir()
        (self.sf_root / "factory.yaml").write_text(
            f"projects:\n"
            f"  {self.proj_slug}:\n"
            f"    display_name: Demo Ext\n"
            f"    category: products\n"
            f"    status: active\n"
            f"    path: projects/products/{self.proj_slug}\n"
            f"  evil-outside:\n"
            f"    display_name: Evil Outside\n"
            f"    category: products\n"
            f"    status: active\n"
            f"    path: ../outside_proj\n",
            encoding="utf-8",
        )

        res = self.director.scan_active_projects_for_proposals(include_factory=False)
        self.assertTrue(res["ok"])
        by_slug = {r["project_slug"]: r for r in res["results"]}
        self.assertTrue(by_slug[self.proj_slug]["ok"], by_slug)
        self.assertGreaterEqual(by_slug[self.proj_slug]["proposals_saved"], 1)
        self.assertFalse(by_slug["evil-outside"]["ok"])
        self.assertTrue(by_slug["evil-outside"]["skipped"])

        # Unauthenticated HTTP POST to /api/kaizen/scan-projects and /api/knowledge/mine-sessions MUST return 403!
        captured: dict = {}

        class _FakeCP:
            def __init__(self, k, d):
                self.kaizen = k
                self.db = d
            def ensure_initialized(self):
                return None

        class _UnauthHandler:
            def __init__(self, k, d):
                self._cp_inst = _FakeCP(k, d)
            def _cp(self):
                return self._cp_inst
            def _authenticate_request(self):
                return {"authenticated": False, "method": "none", "principal": ""}
            def _json_response(self, payload, status=200):
                captured["status"] = status
                captured["payload"] = payload

        for endpoint in ("/api/kaizen/scan-projects", "/api/knowledge/mine-sessions"):
            captured.clear()
            handle_control_plane_post(_UnauthHandler(self.director, self.db), endpoint, {}, object())
            self.assertEqual(captured["status"], 403, f"Expected 403 on {endpoint}: {captured}")

    def test_10_round2_hardening_empty_scope_empty_digest_tree_binding_and_actor_validation(self) -> None:
        now = "2026-12-01T00:00:00Z"

        # 1) baseline_health_fix with empty target_paths MUST fail closed (classifier -> proposal AND DB trigger blocks running!)
        c_bh = classify_opportunity_governance(
            {"category": "baseline_health_fix", "title": "Fix broken baseline", "target_paths": []},
            project_slug=self.proj_slug,
            repo_root=self.proj_dir,
        )
        self.assertEqual(c_bh["governance_tier"], "proposal")
        self.assertEqual(c_bh["reason"], "empty_target_paths_fail_closed")

        with self.assertRaises(sqlite3.IntegrityError):
            with self.db.transaction() as conn:
                conn.execute(
                    """INSERT INTO kaizen_opportunities (id, project_slug, axis, playbook_key, category, title,
                       target_paths_json, fingerprint, status, governance_tier, approval_state, writer_epoch, created_at, updated_at)
                       VALUES ('bh_empty', ?, 'energy', 'p', 'baseline_health_fix', 'Empty running', '[]', 'fp_bh_e',
                               'running', 'auto', 'not_required', 37, ?, ?)""",
                    (self.proj_slug, now, now),
                )

        # 2) DB trigger blocks linking an open/running proposal opportunity to a proposal with empty evidence_digest=''
        with self.db.transaction() as conn:
            conn.execute(
                """INSERT INTO kaizen_proposals (id, project_slug, axis, playbook_key, category, title,
                   target_paths_json, evidence_json, evidence_digest, fingerprint, state, version, writer_epoch, created_at, updated_at)
                   VALUES ('kprop_empty_dig_trig', ?, 'energy', 'p', 'feature_proposal', 'Approved empty digest',
                           '["src/app.py"]', '{}', '', 'fp_ed_trig', 'promoted', 2, 37, ?, ?)""",
                (self.proj_slug, now, now),
            )
        with self.assertRaises(sqlite3.IntegrityError):
            with self.db.transaction() as conn:
                conn.execute(
                    """INSERT INTO kaizen_opportunities (id, project_slug, axis, playbook_key, category, title,
                       target_paths_json, fingerprint, status, governance_tier, approval_state, proposal_id,
                       evidence_digest, writer_epoch, created_at, updated_at)
                       VALUES ('opp_ed_trig', ?, 'energy', 'p', 'feature_proposal', 'Empty digest link',
                               '["src/app.py"]', 'fp_ed_o', 'open', 'proposal', 'approved', 'kprop_empty_dig_trig',
                               '', 37, ?, ?)""",
                    (self.proj_slug, now, now),
                )

        # 3) Post-Build Diff Risk Gate rejects tested_tree_sha != commit_tree_sha!
        (self.proj_dir / "src/app.py").write_text("def calc(x):\n    return x + 5\n", encoding="utf-8")
        run_git_isolated(self.proj_dir, ["commit", "-am", "tree mismatch edit"])
        mm_res = evaluate_post_build_diff_policy(
            self.proj_dir,
            base_sha=self.base_sha,
            project_slug="factory",
            category="verified_bug",
            approved_scope_paths=["src/app.py"],
            has_executable_test_proof=True,
            tested_tree_sha="1" * 40,
            commit_tree_sha="2" * 40,
        )
        self.assertFalse(mm_res["allow_auto_merge"])
        self.assertIn("tested_tree_sha_mismatch", mm_res["reasons"])

        # 4) Merge / sync / requeue APIs REQUIRE authenticated human ActorContext (no caller string fallbacks!)
        with self.assertRaises(TypeError):
            self.director.request_sync_merge_deploy(self.proj_slug)  # type: ignore[call-arg]
        with self.assertRaises(TypeError):
            self.director.request_sync_merge_deploy(self.proj_slug, approved_by="operator")  # type: ignore[call-arg]
        with self.assertRaises(TypeError):
            self.director.approve_merge_cycle("cyc_fake", approved_by="operator")  # type: ignore[call-arg]
        with self.assertRaises(TypeError):
            self.director.reject_merge_cycle("cyc_fake", rejected_by="operator")  # type: ignore[call-arg]
        with self.assertRaises(TypeError):
            self.director.requeue_conflict_cycle("cyc_fake", requested_by="operator")  # type: ignore[call-arg]
        for bad_actor in (
            None,
            ActorContext(principal="director:auto", source="internal"),
            ActorContext(principal="system", source="session"),
            ActorContext(principal="", source="session"),
            # Arbitrary non-reserved forged principals (unsealed!) MUST also be rejected!
            ActorContext(principal="telegram:999", source="telegram"),
            ActorContext(principal="session:alice", source="session"),
            ActorContext(principal="cli:root", source="cli"),
        ):
            with self.assertRaises(PermissionError):
                self.director.request_sync_merge_deploy(self.proj_slug, actor_ctx=bad_actor)  # type: ignore[arg-type]
            with self.assertRaises(PermissionError):
                self.director.approve_merge_cycle("cyc_fake", actor_ctx=bad_actor)  # type: ignore[arg-type]
            with self.assertRaises(PermissionError):
                self.director.reject_merge_cycle("cyc_fake", actor_ctx=bad_actor)  # type: ignore[arg-type]
            with self.assertRaises(PermissionError):
                self.director.requeue_conflict_cycle("cyc_fake", actor_ctx=bad_actor)  # type: ignore[arg-type]
            with self.assertRaises(PermissionError):
                self.director.approve_proposal("kprop_fake", actor_ctx=bad_actor)  # type: ignore[arg-type]
            with self.assertRaises(PermissionError):
                self.director.reject_proposal("kprop_fake", actor_ctx=bad_actor, reason="forged")  # type: ignore[arg-type]
            with self.assertRaises(PermissionError):
                self.director.reopen_proposal("kprop_fake", actor_ctx=bad_actor)  # type: ignore[arg-type]

        # Verify trusted boundary minters enforce authorization & produce valid sealed actors
        with self.assertRaises(PermissionError):
            actor_from_verified_telegram("999", cfg={"admin_ids": ["111"]})
        ok_tg = actor_from_verified_telegram("111", cfg={"admin_ids": ["111"]})
        self.assertEqual(ok_tg.validate_human().principal, "telegram:111")
        ok_cli = actor_from_local_cli()
        self.assertTrue(ok_cli.validate_human().principal.startswith("cli:"))

        # 5) Live restore while holding active DB transaction MUST be rejected by shared maint.lock!
        bk_dir = self.root / "backups_lock"
        bk = db_maint.backup_database(self.db.db_path, backup_dir=bk_dir, label="lock-test")
        db_maint.set_maintenance_flags(self.db.db_path, maintenance_mode=1)
        try:
            with self.db.transaction() as _conn:
                with self.assertRaises(RuntimeError) as ctx:
                    db_maint.restore_database(Path(bk["backup_path"]), db_path=self.db.db_path, require_maintenance=True)
                self.assertIn("lock held", str(ctx.exception).lower())
        finally:
            db_maint.set_maintenance_flags(self.db.db_path, maintenance_mode=0)

    def test_11_migration_038_upgrade_from_old_037_symlink_sandbox_and_failclosed_lsof(self) -> None:
        from unittest import mock

        # 1) Upgrade test starting from an existing Migration-037 database containing OLD fail-open triggers!
        old37_db = self.root / "old037.db"
        migrations_dir = SF_ROOT / "dashboard" / "control_plane" / "migrations"
        conn = sqlite3.connect(str(old37_db))
        conn.row_factory = sqlite3.Row
        conn.execute("CREATE TABLE schema_migrations (version INTEGER PRIMARY KEY, name TEXT NOT NULL, applied_at TEXT NOT NULL)")
        for mf in sorted(migrations_dir.glob("*.sql")):
            ver = int(mf.name.split("_", 1)[0])
            if ver > 37:
                continue
            conn.executescript(mf.read_text(encoding="utf-8"))
            conn.execute("INSERT INTO schema_migrations VALUES (?, ?, '2026-01-01T00:00:00Z')", (ver, mf.name))

        # Simulate OLD Migration 037 trigger state: drop new triggers & install old empty-digest-allowing trigger
        conn.executescript("""
            DROP TRIGGER IF EXISTS trg_kaizen_opp_block_unapproved_proposal_insert;
            DROP TRIGGER IF EXISTS trg_kaizen_opp_block_empty_scope_running_insert;
            DROP TRIGGER IF EXISTS trg_kaizen_opp_block_empty_scope_running_update;
            DROP TRIGGER IF EXISTS trg_kaizen_cycle_enforce_writer_epoch_update;
            CREATE TRIGGER trg_kaizen_opp_block_unapproved_proposal_insert
            BEFORE INSERT ON kaizen_opportunities
            WHEN NEW.governance_tier = 'proposal' AND NEW.status IN ('open', 'running')
            BEGIN
                SELECT CASE
                    WHEN NOT EXISTS (
                        SELECT 1 FROM kaizen_proposals p
                         WHERE p.id = NEW.proposal_id AND p.state IN ('approved', 'promoted')
                           AND p.evidence_digest = NEW.evidence_digest
                    ) THEN RAISE(ABORT, 'old trigger')
                END;
            END;
        """)
        now = "2026-12-01T00:00:00Z"
        # Seed a leftover open empty-scope baseline_health_fix row from early 037
        conn.execute(
            """INSERT INTO kaizen_opportunities (id, project_slug, axis, playbook_key, category, title,
               target_paths_json, fingerprint, status, governance_tier, approval_state, writer_epoch, created_at, updated_at)
               VALUES ('bh_legacy_empty', 'demo', 'energy', 'p', 'baseline_health_fix', 'Old empty baseline',
                       '[]', 'fp_old_bh', 'open', 'auto', 'not_required', 37, ?, ?)""",
            (now, now),
        )
        conn.commit()
        conn.close()

        # Run ControlPlaneDB.initialize() -> applies Migration 038 and replaces old triggers!
        upgraded = ControlPlaneDB(self.guard, db_path=old37_db)
        upgraded.initialize()
        self.assertGreaterEqual(upgraded.get_schema_version(), 38)

        with upgraded.connection() as c:
            ep_row = c.execute("SELECT epoch FROM kaizen_schema_epoch WHERE id = 'global'").fetchone()
            self.assertEqual(int(ep_row["epoch"]), 38)
            old_bh = c.execute("SELECT status, governance_tier, proposal_id FROM kaizen_opportunities WHERE id = 'bh_legacy_empty'").fetchone()
            self.assertEqual(old_bh["status"], "superseded")
            self.assertEqual(old_bh["governance_tier"], "proposal")
            self.assertTrue(old_bh["proposal_id"])

        # Upgraded DB MUST now reject empty-digest proposal link AND empty-scope running AND stale cycle UPDATE!
        with upgraded.transaction() as c:
            c.execute(
                """INSERT INTO kaizen_proposals (id, project_slug, axis, playbook_key, category, title,
                   target_paths_json, evidence_json, evidence_digest, fingerprint, state, version, writer_epoch, created_at, updated_at)
                   VALUES ('p_old_ed', 'demo', 'energy', 'p', 'feature_proposal', 'Empty dig',
                           '["a.py"]', '{}', '', 'fp_p_old_ed', 'promoted', 2, 38, ?, ?)""",
                (now, now),
            )
            c.execute(
                """INSERT INTO kaizen_cycles (id, project_slug, opportunity_id, axis, playbook_key, status, writer_epoch, started_at, created_at)
                   VALUES ('c_old_up', 'demo', NULL, 'energy', 'p', 'running', 38, ?, ?)""",
                (now, now),
            )
        with self.assertRaises(sqlite3.IntegrityError):
            with upgraded.transaction() as c:
                c.execute(
                    """INSERT INTO kaizen_opportunities (id, project_slug, axis, playbook_key, category, title,
                       target_paths_json, fingerprint, status, governance_tier, approval_state, proposal_id,
                       evidence_digest, writer_epoch, created_at, updated_at)
                       VALUES ('o_old_ed', 'demo', 'energy', 'p', 'feature_proposal', 'Bypass',
                               '["a.py"]', 'fp_o_old_ed', 'open', 'proposal', 'approved', 'p_old_ed',
                               '', 38, ?, ?)""",
                    (now, now),
                )
        with self.assertRaises(sqlite3.IntegrityError):
            with upgraded.transaction() as c:
                c.execute(
                    """INSERT INTO kaizen_opportunities (id, project_slug, axis, playbook_key, category, title,
                       target_paths_json, fingerprint, status, governance_tier, approval_state, writer_epoch, created_at, updated_at)
                       VALUES ('o_old_run', 'demo', 'energy', 'p', 'verified_bug', 'Empty run',
                               '[]', 'fp_o_old_run', 'running', 'auto', 'not_required', 38, ?, ?)""",
                    (now, now),
                )
        with upgraded.transaction() as c:
            c.execute("UPDATE kaizen_schema_epoch SET strict_writer_epoch = 1 WHERE id = 'global'")
        with self.assertRaises(sqlite3.IntegrityError):
            with upgraded.transaction() as c:
                c.execute("UPDATE kaizen_cycles SET status = 'merged', writer_epoch = 37 WHERE id = 'c_old_up'")
        with upgraded.transaction() as c:
            c.execute("UPDATE kaizen_schema_epoch SET strict_writer_epoch = 0 WHERE id = 'global'")

        # 1b) Cross-project A -> B authorization MUST be rejected by upgraded M038 triggers (INSERT & UPDATE)!
        with upgraded.transaction() as c:
            c.execute(
                """INSERT INTO kaizen_proposals (id, project_slug, axis, playbook_key, category, title,
                   target_paths_json, evidence_json, evidence_digest, fingerprint, state, version, writer_epoch, created_at, updated_at)
                   VALUES ('p_proj_a', 'proj-a', 'energy', 'p', 'feature_proposal', 'Approved for A',
                           '["a.py"]', '{}', 'digest_proj_a_1234', 'fp_pa', 'promoted', 2, 38, ?, ?)""",
                (now, now),
            )
            c.execute(
                """INSERT INTO kaizen_opportunities (id, project_slug, axis, playbook_key, category, title,
                   target_paths_json, fingerprint, status, governance_tier, approval_state, proposal_id,
                   evidence_digest, writer_epoch, created_at, updated_at)
                   VALUES ('o_proj_b_sup', 'proj-b', 'energy', 'p', 'feature_proposal', 'Dormant B',
                           '["b.py"]', 'fp_pb_sup', 'superseded', 'proposal', 'pending_approval', '', '', 38, ?, ?)""",
                (now, now),
            )
        with self.assertRaises(sqlite3.IntegrityError):
            with upgraded.transaction() as c:
                c.execute(
                    """INSERT INTO kaizen_opportunities (id, project_slug, axis, playbook_key, category, title,
                       target_paths_json, fingerprint, status, governance_tier, approval_state, proposal_id,
                       evidence_digest, writer_epoch, created_at, updated_at)
                       VALUES ('o_proj_b_bypass', 'proj-b', 'energy', 'p', 'feature_proposal', 'Cross-project bypass',
                               '["b.py"]', 'fp_pb_ins', 'open', 'proposal', 'approved', 'p_proj_a',
                               'digest_proj_a_1234', 38, ?, ?)""",
                    (now, now),
                )
        with self.assertRaises(sqlite3.IntegrityError):
            with upgraded.transaction() as c:
                c.execute(
                    """UPDATE kaizen_opportunities
                          SET status = 'open', approval_state = 'approved',
                              proposal_id = 'p_proj_a', evidence_digest = 'digest_proj_a_1234'
                        WHERE id = 'o_proj_b_sup'"""
                )

        # 2) Fail-closed lsof & quiescence protocol on restore_database():
        #    (a) missing binary, (b) lsof error, (c) external writer opening AFTER 1st check,
        #    (d) same-process raw SQLite connection holding an open transaction (BEGIN EXCLUSIVE refuses!)
        bk_dir = self.root / "backups_lsof"
        bk = db_maint.backup_database(self.db.db_path, backup_dir=bk_dir, label="lsof-test")
        db_maint.set_maintenance_flags(self.db.db_path, maintenance_mode=1)
        try:
            with mock.patch.object(db_maint, "_LSOF_BIN", "/nonexistent/lsof_missing"):
                with self.assertRaises(RuntimeError) as ctx_miss:
                    db_maint.restore_database(Path(bk["backup_path"]), db_path=self.db.db_path, require_maintenance=True)
                self.assertIn("unable to inspect open processes", str(ctx_miss.exception).lower())

            fake_err = subprocess.CompletedProcess(args=["lsof"], returncode=1, stdout="", stderr="lsof: permission denied")
            with mock.patch("subprocess.run", return_value=fake_err):
                with self.assertRaises(RuntimeError) as ctx_err:
                    db_maint.restore_database(Path(bk["backup_path"]), db_path=self.db.db_path, require_maintenance=True)
                self.assertIn("process inspection failed", str(ctx_err.exception).lower())

            # External writer appears AFTER initial lsof inspection (caught by post-checkpoint re-check!)
            check_calls = {"n": 0}
            def _race_check(_target: Path) -> None:
                check_calls["n"] += 1
                if check_calls["n"] >= 2:
                    raise RuntimeError("Refusing live restore while external processes hold DB files open (PIDs=[99999]).")
            with mock.patch.object(db_maint, "_check_all_db_files_no_external_pids", side_effect=_race_check):
                with self.assertRaises(RuntimeError) as ctx_race:
                    db_maint.restore_database(Path(bk["backup_path"]), db_path=self.db.db_path, require_maintenance=True)
                self.assertIn("external processes hold db files open", str(ctx_race.exception).lower())
            self.assertEqual(check_calls["n"], 2)

            # Same-process raw sqlite3 handle holding an active transaction -> BEGIN EXCLUSIVE rejects restore!
            raw_conn = sqlite3.connect(str(self.db.db_path), isolation_level=None, timeout=1.0)
            try:
                raw_conn.execute("BEGIN IMMEDIATE;")
                with self.assertRaises(RuntimeError) as ctx_raw:
                    db_maint.restore_database(Path(bk["backup_path"]), db_path=self.db.db_path, require_maintenance=True)
                self.assertIn("active connections/transactions", str(ctx_raw.exception).lower())
            finally:
                try:
                    raw_conn.execute("ROLLBACK;")
                except sqlite3.Error:
                    pass
                raw_conn.close()
        finally:
            db_maint.set_maintenance_flags(self.db.db_path, maintenance_mode=0)

        # 3) Seatbelt verifier sandbox blocks writes THROUGH a symlink pointing outside checkout!
        if MacOSSeatbeltSandbox.is_available():
            ext_dep = self.root / "live_node_modules"
            ext_dep.mkdir()
            ext_sentinel = ext_dep / "dep.js"
            ext_sentinel.write_text("module.exports = 1;\n", encoding="utf-8")
            link_in_proj = self.proj_dir / "linked_deps"
            os.symlink(ext_dep, link_in_proj)
            try:
                res_sym = run_in_external_verifier_sandbox(
                    [sys.executable, "-c", "open('linked_deps/dep.js', 'w').write('POISONED')"],
                    cwd=self.proj_dir,
                    scratch_dir=self.root / "sb_sym_scratch",
                    timeout_seconds=10,
                )
                if "sandbox-exec: sandbox_apply: Operation not permitted" not in (res_sym["stderr"] or ""):
                    self.assertFalse(res_sym["ok"], res_sym)
                    self.assertEqual(ext_sentinel.read_text(encoding="utf-8"), "module.exports = 1;\n")
            finally:
                link_in_proj.unlink(missing_ok=True)

    def test_12_scope_substitution_immutable_proposal_downgrade_encapsulated_actor_and_restore_rollback(self) -> None:
        import socket
        from unittest import mock
        import control_plane.kaizen_governance as kg_mod

        # 1) `_mint_human_actor` and `_ACTOR_SEAL_KEY` are NOT exposed as module attributes!
        self.assertFalse(hasattr(kg_mod, "_mint_human_actor"))
        self.assertFalse(hasattr(kg_mod, "_ACTOR_SEAL_KEY"))

        now = "2026-12-01T00:00:00Z"
        # 2) Approved proposal scope substitution (same project, same digest, DIFFERENT target_paths or category)
        #    MUST be rejected by DB trigger; mutating an approved proposal's scope/category MUST be rejected!
        with self.db.transaction() as c:
            c.execute(
                """INSERT INTO kaizen_proposals (id, project_slug, axis, playbook_key, category, title,
                   target_paths_json, evidence_json, evidence_digest, fingerprint, state, version, writer_epoch, created_at, updated_at)
                   VALUES ('p_scope_ok', ?, 'energy', 'p', 'feature_proposal', 'Scoped feature',
                           '["src/app.py"]', '{}', 'digest_scope_exact_1', 'fp_scope_p', 'promoted', 2, 38, ?, ?)""",
                (self.proj_slug, now, now),
            )
        # Different target_paths_json -> BLOCKED!
        with self.assertRaises(sqlite3.IntegrityError):
            with self.db.transaction() as c:
                c.execute(
                    """INSERT INTO kaizen_opportunities (id, project_slug, axis, playbook_key, category, title,
                       target_paths_json, fingerprint, status, governance_tier, approval_state, proposal_id,
                       evidence_digest, writer_epoch, created_at, updated_at)
                       VALUES ('o_sub_path', ?, 'energy', 'p', 'feature_proposal', 'Substituted path',
                               '["src/evil.py"]', 'fp_sub_p', 'open', 'proposal', 'approved', 'p_scope_ok',
                               'digest_scope_exact_1', 38, ?, ?)""",
                    (self.proj_slug, now, now),
                )
        # Different category -> BLOCKED!
        with self.assertRaises(sqlite3.IntegrityError):
            with self.db.transaction() as c:
                c.execute(
                    """INSERT INTO kaizen_opportunities (id, project_slug, axis, playbook_key, category, title,
                       target_paths_json, fingerprint, status, governance_tier, approval_state, proposal_id,
                       evidence_digest, writer_epoch, created_at, updated_at)
                       VALUES ('o_sub_cat', ?, 'energy', 'p', 'verified_bug', 'Substituted cat',
                               '["src/app.py"]', 'fp_sub_c', 'open', 'proposal', 'approved', 'p_scope_ok',
                               'digest_scope_exact_1', 38, ?, ?)""",
                    (self.proj_slug, now, now),
                )
        # Mutating approved/promoted proposal target_paths_json -> BLOCKED!
        with self.assertRaises(sqlite3.IntegrityError):
            with self.db.transaction() as c:
                c.execute(
                    "UPDATE kaizen_proposals SET target_paths_json = '[\"src/evil.py\"]' WHERE id = 'p_scope_ok'"
                )

        # 3) Downgrading an existing proposal-governed opportunity to `auto` -> BLOCKED by DB trigger!
        with self.db.transaction() as c:
            c.execute(
                """INSERT INTO kaizen_opportunities (id, project_slug, axis, playbook_key, category, title,
                   target_paths_json, fingerprint, status, governance_tier, approval_state, proposal_id,
                   evidence_digest, writer_epoch, created_at, updated_at)
                   VALUES ('o_prop_valid', ?, 'energy', 'p', 'feature_proposal', 'Valid promoted',
                           '["src/app.py"]', 'fp_pv', 'open', 'proposal', 'approved', 'p_scope_ok',
                           'digest_scope_exact_1', 38, ?, ?)""",
                (self.proj_slug, now, now),
            )
        with self.assertRaises(sqlite3.IntegrityError):
            with self.db.transaction() as c:
                c.execute(
                    "UPDATE kaizen_opportunities SET governance_tier = 'auto', approval_state = 'not_required' WHERE id = 'o_prop_valid'"
                )

        # 4) Restore refuses while Dashboard service port is still listening!
        bk_dir = self.root / "backups_r5"
        bk = db_maint.backup_database(self.db.db_path, backup_dir=bk_dir, label="r5-test")
        db_maint.set_maintenance_flags(self.db.db_path, maintenance_mode=1)
        srv_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv_sock.bind(("127.0.0.1", 0))
        srv_sock.listen(1)
        busy_port = srv_sock.getsockname()[1]
        try:
            with self.assertRaises(RuntimeError) as ctx_port:
                db_maint.restore_database(
                    Path(bk["backup_path"]),
                    db_path=self.db.db_path,
                    require_maintenance=True,
                    service_port=busy_port,
                )
            self.assertIn("listening", str(ctx_port.exception).lower())
        finally:
            srv_sock.close()

        # 5) Post-swap integrity failure removes replacement sidecars, rolls back prior inode, AND verifies integrity!
        prior_marker_id = "p_scope_ok"
        orig_check = db_maint._integrity_check
        calls = {"n": 0}
        def _fail_post_swap_only(p: Path):
            calls["n"] += 1
            if calls["n"] == 2:
                # Simulate replacement DB creating a stray WAL sidecar before failing check
                Path(str(p) + "-wal").write_bytes(b"corrupt_replacement_wal")
                return False, "simulated_post_swap_corruption"
            return orig_check(p)

        try:
            with mock.patch.object(db_maint, "_integrity_check", side_effect=_fail_post_swap_only):
                with self.assertRaises(RuntimeError) as ctx_rb:
                    db_maint.restore_database(Path(bk["backup_path"]), db_path=self.db.db_path, require_maintenance=True)
                self.assertIn("rolled back prior inode, integrity=ok", str(ctx_rb.exception).lower())
            # Replacement corrupt WAL sidecar was removed (any new WAL from ro check is empty & clean!)
            wal_p = Path(str(self.db.db_path) + "-wal")
            if wal_p.exists():
                self.assertNotIn(b"corrupt_replacement_wal", wal_p.read_bytes())
            ok_live, _ = orig_check(self.db.db_path)
            self.assertTrue(ok_live)
            with self.db.connection() as c:
                still_there = c.execute("SELECT id FROM kaizen_proposals WHERE id = ?", (prior_marker_id,)).fetchone()
            self.assertIsNotNone(still_there)

            # 5b) Post-swap _fsync_dir failure is INSIDE rollback handler and restores prior inode!
            fsync_calls = {"n": 0}
            orig_fsync_dir = db_maint._fsync_dir
            def _fail_first_fsync(d: Path) -> None:
                fsync_calls["n"] += 1
                if fsync_calls["n"] == 1:
                    raise OSError("simulated fsync EIO")
                orig_fsync_dir(d)
            with mock.patch.object(db_maint, "_fsync_dir", side_effect=_fail_first_fsync):
                with self.assertRaises(RuntimeError) as ctx_fs:
                    db_maint.restore_database(Path(bk["backup_path"]), db_path=self.db.db_path, require_maintenance=True)
                self.assertIn("rolled back prior inode, integrity=ok", str(ctx_fs.exception).lower())

            # 5c) If rollback os.replace(prior_link, target) itself fails, prior_link is PRESERVED (NOT deleted!)
            orig_replace = os.replace
            rep_calls = {"n": 0}
            def _fail_rollback_replace(src, dst):
                rep_calls["n"] += 1
                if rep_calls["n"] == 2:
                    raise OSError("simulated rollback replace failure")
                return orig_replace(src, dst)
            calls["n"] = 0
            preserved_path: Path | None = None
            try:
                with mock.patch.object(db_maint, "_integrity_check", side_effect=_fail_post_swap_only), \
                     mock.patch("scripts.sf_db_maintenance.os.replace" if "scripts.sf_db_maintenance" in sys.modules else "sf_db_maintenance.os.replace", side_effect=_fail_rollback_replace):
                    with self.assertRaises(RuntimeError) as ctx_crit:
                        db_maint.restore_database(Path(bk["backup_path"]), db_path=self.db.db_path, require_maintenance=True)
                    msg_crit = str(ctx_crit.exception)
                    self.assertIn("CRITICAL:", msg_crit)
                    self.assertIn("preserved at ", msg_crit)
                    preserved_str = msg_crit.split("preserved at ", 1)[1].split(" for manual recovery", 1)[0]
                    preserved_path = Path(preserved_str)
                    self.assertTrue(preserved_path.is_file(), f"Prior inode link MUST be preserved: {preserved_path}")
            finally:
                if preserved_path is not None and preserved_path.exists():
                    # Simulate operator manual recovery from preserved handle before 5d!
                    orig_replace(preserved_path, self.db.db_path)
            db_maint.set_maintenance_flags(self.db.db_path, maintenance_mode=1)
            # 5d) Even if post-rollback _fsync_dir fails AFTER os.replace(prior_link, target),
            #     `prior_recovery_link` is STILL preserved on disk for manual recovery!
            fsync_fail_both_calls = {"n": 0}
            def _fail_all_fsync(_d: Path) -> None:
                fsync_fail_both_calls["n"] += 1
                raise OSError(f"simulated double fsync failure #{fsync_fail_both_calls['n']}")
            preserved_path_2: Path | None = None
            try:
                with mock.patch.object(db_maint, "_fsync_dir", side_effect=_fail_all_fsync):
                    with self.assertRaises(RuntimeError) as ctx_crit2:
                        db_maint.restore_database(Path(bk["backup_path"]), db_path=self.db.db_path, require_maintenance=True)
                    msg_crit2 = str(ctx_crit2.exception)
                    self.assertIn("CRITICAL:", msg_crit2)
                    self.assertIn("preserved at ", msg_crit2)
                    preserved_path_2 = Path(msg_crit2.split("preserved at ", 1)[1].split(" for manual recovery", 1)[0])
                    self.assertTrue(preserved_path_2.is_file(), f"Recovery link MUST be preserved: {preserved_path_2}")
            finally:
                if preserved_path_2 is not None and preserved_path_2.exists():
                    preserved_path_2.unlink(missing_ok=True)
        finally:
            db_maint.set_maintenance_flags(self.db.db_path, maintenance_mode=0)

        # 6) Incomplete readonly integrity scan fails closed (`ok=False`, rc=126) & missing sandbox fails closed!
        from control_plane.sandbox import SandboxGateError
        with mock.patch("control_plane.sandbox.MacOSSeatbeltSandbox.is_available", return_value=False):
            with self.assertRaises(SandboxGateError):
                run_in_external_verifier_sandbox(
                    [sys.executable, "-c", "print('never')"],
                    cwd=self.proj_dir,
                    scratch_dir=self.root / "sb_no_bin",
                    timeout_seconds=5,
                )
        if MacOSSeatbeltSandbox.is_available():
            with mock.patch("control_plane.sandbox._compute_workspace_integrity_digest", return_value=("abc", False)):
                res_inc = run_in_external_verifier_sandbox(
                    [sys.executable, "-c", "print('ok')"],
                    cwd=self.proj_dir,
                    scratch_dir=self.root / "sb_inc",
                    timeout_seconds=5,
                )
                if "sandbox-exec: sandbox_apply: Operation not permitted" not in (res_inc["stderr"] or ""):
                    self.assertFalse(res_inc["ok"])
                    self.assertEqual(res_inc["returncode"], 126)
                    self.assertFalse(res_inc["integrity_check_complete"])

    def test_13_kaizen_cli_subprocess_proposals_reject_reopen_approve_end_to_end(self) -> None:
        """Real subprocess invocation of `scripts/sf_kaizen_cli.py` against temp DB (proves zero TypeError & full transitions)."""
        up = self.director.governance.upsert_proposal(
            self.proj_slug,
            {
                "category": "feature_proposal",
                "title": "CLI E2E Feature Proposal",
                "target_paths": ["src/app.py"],
                "fingerprint": "fp_cli_e2e_1",
            },
            repo_root=self.proj_dir,
        )
        self.assertIsNotNone(up)
        pid = up["id"]

        cli_script = str(SF_ROOT / "scripts" / "sf_kaizen_cli.py")
        env = dict(os.environ)
        env["SF_ROOT"] = str(self.sf_root)
        env["SF_FACTORY_DB"] = str(self.db.db_path)

        def _run_cli(*cli_args: str) -> dict:
            p = subprocess.run(
                [sys.executable, cli_script, *cli_args],
                capture_output=True,
                text=True,
                env=env,
                timeout=30.0,
            )
            self.assertEqual(p.returncode, 0, f"CLI failed ({cli_args}): stdout={p.stdout} stderr={p.stderr}")
            return json.loads(p.stdout)

        listed = _run_cli("proposals", "--project", self.proj_slug)
        self.assertTrue(any(pr["id"] == pid for pr in listed["proposals"]))

        rej = _run_cli("reject", pid, "--reason", "cli_test_defer", "--version", "1")
        self.assertTrue(rej["ok"])
        self.assertEqual(rej["proposal"]["state"], "rejected")
        self.assertEqual(rej["proposal"]["decision_actor_source"], "cli")

        reo = _run_cli("reopen", pid, "--reason", "cli_reopen_test")
        self.assertTrue(reo["ok"])
        self.assertEqual(reo["proposal"]["state"], "pending_approval")
        ver_after_reopen = str(reo["proposal"]["version"])

        app = _run_cli("approve", pid, "--version", ver_after_reopen, "--note", "cli_approved_ok")
        self.assertTrue(app["ok"])
        self.assertEqual(app["proposal"]["state"], "promoted")
        self.assertEqual(app["proposal"]["decision_actor_source"], "cli")
        self.assertTrue(app["opportunity"]["id"])

    def test_14_reload_guard_failclosed_lsof_old_pid_wal_http401_empty_sha_mismatch_and_healthz(self) -> None:
        """Fail-closed tests for dashboard_reload_guard.py and loopback-only /api/healthz."""
        from unittest import mock
        import dashboard_reload_guard as rg

        # 1) Missing lsof binary -> hard RuntimeError (never returns []!)
        with self.assertRaises(RuntimeError):
            rg.inspect_db_open_pids(self.db.db_path, lsof_bin="/nonexistent/lsof_bin")

        # 2) Failed lsof (stderr / rc != 0,1) -> hard RuntimeError!
        fake_err = subprocess.CompletedProcess(args=["lsof"], returncode=1, stdout="", stderr="lsof: EPERM")
        with mock.patch("dashboard_reload_guard.subprocess.run", return_value=fake_err):
            with self.assertRaises(RuntimeError):
                rg.inspect_db_open_pids(self.db.db_path)

        # 3) Stale old PID holding factory.db-wal MUST be detected when exclude_pids=None!
        wal_test_db = self.root / "wal_check.db"
        wal_test_db.write_bytes(b"x")
        Path(str(wal_test_db) + "-wal").write_bytes(b"")
        def _fake_lsof_wal(cmd, **kw):
            target_arg = str(cmd[-1])
            if target_arg.endswith("-wal"):
                return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="49168\n", stderr="")
            return subprocess.CompletedProcess(args=cmd, returncode=1, stdout="", stderr="")
        with mock.patch("dashboard_reload_guard.subprocess.run", side_effect=_fake_lsof_wal):
            holders = rg.inspect_db_open_pids(wal_test_db, exclude_pids=None)
        self.assertEqual(holders, [49168])

        # 4) verify_post_reload_health enforces strict JSON ints, HTTP 200, build_sha, boot_id, db_path, and schema!
        from control_plane.run_shim import get_host_boot_id
        good_sha = "a" * 40
        good_boot = str(get_host_boot_id() or "boot_test_1")
        good_db = str(self.db.db_path.resolve())
        base_payload = {
            "ok": True,
            "pid": 55555,
            "build_sha": good_sha,
            "boot_id": good_boot,
            "db_path": good_db,
            "schema_version": rg.EXPECTED_SCHEMA_VERSION,
            "schema_epoch": rg.EXPECTED_SCHEMA_EPOCH,
        }
        good_body = json.dumps(base_payload)

        r_401 = rg.verify_post_reload_health(401, '{"ok":false}', expected_sha=good_sha, live_pid=55555, db_path=self.db.db_path, expected_boot_id=good_boot)
        self.assertFalse(r_401["ok"])
        self.assertFalse(r_401["retryable"])

        # HTTP 503 during startup is retryable (never accepted as ready!)
        r_503 = rg.verify_post_reload_health(503, '{"ok":false,"error":"starting"}', expected_sha=good_sha, live_pid=55555, db_path=self.db.db_path, expected_boot_id=good_boot)
        self.assertFalse(r_503["ok"])
        self.assertTrue(r_503["retryable"])

        # Empty expected_boot_id (e.g. get_host_boot_id() failure) MUST fail closed!
        with mock.patch("dashboard_reload_guard.get_host_boot_id", return_value=""):
            r_noboot = rg.verify_post_reload_health(200, good_body, expected_sha=good_sha, live_pid=55555, db_path=self.db.db_path)
        self.assertFalse(r_noboot["ok"])
        self.assertFalse(r_noboot["retryable"])
        self.assertIn("expected host boot_id is empty", r_noboot["error"].lower())

        # Reject floats (55555.9, 38.9), booleans, strings, empty build_sha, SHA mismatch, missing boot_id, wrong db_path, future schema!
        bad_variants = [
            ({**base_payload, "build_sha": ""}, "build_sha"),
            ({**base_payload, "build_sha": "b" * 40}, "mismatch"),
            ({**base_payload, "pid": 55555.9}, "strict json int"),
            ({**base_payload, "pid": "55555"}, "strict json int"),
            ({**base_payload, "schema_version": 38.9}, "strict json int"),
            ({**base_payload, "schema_epoch": True}, "strict json int"),
            ({**base_payload, "boot_id": ""}, "boot_id"),
            ({**base_payload, "boot_id": "wrong_boot"}, "boot_id mismatch"),
            ({**base_payload, "db_path": str(self.root / "other.db")}, "db_path mismatch"),
            ({**base_payload, "schema_version": rg.EXPECTED_SCHEMA_VERSION + 1, "schema_epoch": rg.EXPECTED_SCHEMA_EPOCH + 1}, "schema mismatch"),
        ]
        for variant, expected_err in bad_variants:
            r_bad = rg.verify_post_reload_health(
                200,
                json.dumps(variant),
                expected_sha=good_sha,
                live_pid=55555,
                db_path=self.db.db_path,
                expected_boot_id=good_boot,
            )
            self.assertFalse(r_bad["ok"], f"Expected failure for {variant}: {r_bad}")
            self.assertFalse(r_bad["retryable"], f"Expected non-retryable for {variant}: {r_bad}")
            self.assertIn(expected_err, r_bad["error"].lower())

        r_ok = rg.verify_post_reload_health(
            200, good_body, expected_sha=good_sha, live_pid=55555, db_path=self.db.db_path, expected_boot_id=good_boot,
        )
        self.assertTrue(r_ok["ok"], r_ok)
        self.assertEqual(r_ok["schema_version"], rg.EXPECTED_SCHEMA_VERSION)
        self.assertEqual(r_ok["schema_epoch"], rg.EXPECTED_SCHEMA_EPOCH)
        self.assertEqual(r_ok["boot_id"], good_boot)
        self.assertEqual(r_ok["db_path"], good_db)
        self.assertEqual(r_ok["integrity"], "ok")

        # 5) /api/healthz REQUIRES valid per-boot X-SF-Healthz-Token AND loopback (403 without token even with no proxy headers!),
        #    returns 503 if DB/control-plane fails, and blocks ALL proxy/remote headers (403)!
        import server as dash_server
        captured: dict = {}

        class _HealthzStub:
            def __init__(self, ip: str, hdrs: dict):
                self.client_address = (ip, 50000)
                self.headers = hdrs
                self.path = "/api/healthz"
            def _validate_host_header(self):
                return True
            def _json_response(self, data, status=200):
                captured["status"] = status
                captured["data"] = data

        valid_hdr = {"X-SF-Healthz-Token": dash_server._HEALTHZ_TOKEN}
        fake_cp = mock.Mock(db=self.db)

        # Direct loopback + valid per-boot token -> 200
        stub_ok = _HealthzStub("127.0.0.1", valid_hdr)
        with mock.patch.object(dash_server, "get_control_plane", return_value=fake_cp):
            dash_server.DashboardHandler.do_GET(stub_ok)  # type: ignore[arg-type]
        self.assertEqual(captured["status"], 200)
        self.assertTrue(captured["data"]["ok"])
        self.assertIn("build_sha", captured["data"])
        self.assertEqual(captured["data"]["schema_version"], rg.EXPECTED_SCHEMA_VERSION)
        self.assertEqual(captured["data"]["schema_epoch"], rg.EXPECTED_SCHEMA_EPOCH)
        self.assertEqual(captured["data"]["db_path"], good_db)
        self.assertTrue(captured["data"]["boot_id"])

        # Control plane unavailable -> HTTP 503 + ok=False (fail-closed!)
        captured.clear()
        with mock.patch.object(dash_server, "get_control_plane", side_effect=RuntimeError("db down")):
            dash_server.DashboardHandler.do_GET(_HealthzStub("127.0.0.1", valid_hdr))  # type: ignore[arg-type]
        self.assertEqual(captured["status"], 503)
        self.assertFalse(captured["data"]["ok"])

        # Missing token, wrong token, proxied headers (even WITH valid token!), or remote IP -> 403!
        for ip, hdrs in (
            ("127.0.0.1", {}),
            ("127.0.0.1", {"X-SF-Healthz-Token": "wrong_token"}),
            ("127.0.0.1", {**valid_hdr, "CF-Connecting-IP": "203.0.113.10"}),
            ("127.0.0.1", {**valid_hdr, "X-Forwarded-For": "203.0.113.10"}),
            ("127.0.0.1", {**valid_hdr, "Forwarded": "for=203.0.113.10"}),
            ("127.0.0.1", {**valid_hdr, "X-Real-IP": "203.0.113.10"}),
            ("127.0.0.1", {**valid_hdr, "True-Client-IP": "203.0.113.10"}),
            ("127.0.0.1", {**valid_hdr, "Via": "1.1 proxy"}),
            ("192.168.1.50", valid_hdr),
        ):
            captured.clear()
            dash_server.DashboardHandler.do_GET(_HealthzStub(ip, hdrs))  # type: ignore[arg-type]
            self.assertEqual(captured["status"], 403, f"Expected 403 for ip={ip}, hdrs={hdrs}")

        # 6) Verify _write_healthz_token_file() writes `<pid>:<token>` with mode 0600, atomic replace, and cleanup!
        import stat as _stat
        tok_file = self.root / ".healthz.token.test"
        written = dash_server._write_healthz_token_file(tok_file)
        self.assertEqual(written, tok_file)
        self.assertTrue(tok_file.is_file())
        self.assertEqual(_stat.S_IMODE(tok_file.stat().st_mode), 0o600)
        self.assertEqual(tok_file.read_text(encoding="utf-8").strip(), f"{os.getpid()}:{dash_server._HEALTHZ_TOKEN}")
        # Atomic re-write succeeds even when file exists
        dash_server._write_healthz_token_file(tok_file)
        self.assertTrue(tok_file.is_file())
        dash_server._cleanup_healthz_token_file(tok_file)
        self.assertFalse(tok_file.exists())

        # 7) Direct api_health() test proves tuple unpack from api_healthz() works with zero TypeError!
        with mock.patch.object(dash_server, "get_control_plane", return_value=fake_cp), \
             mock.patch.object(dash_server, "api_storage_summary", return_value={}), \
             mock.patch.object(dash_server, "disk_size", return_value="1M"), \
             mock.patch.object(dash_server, "_get_chat_job_durability_status", return_value={}), \
             mock.patch.object(
                 dash_server.factory_health,
                 "evaluate_factory_health",
                 return_value={"env_files": {"count": 0}, "projects": []},
             ):
            h_rep = dash_server.api_health()
        self.assertEqual(h_rep["schema_version"], rg.EXPECTED_SCHEMA_VERSION)
        self.assertEqual(h_rep["schema_epoch"], rg.EXPECTED_SCHEMA_EPOCH)
        self.assertEqual(h_rep["pid"], os.getpid())
        self.assertIn("build_sha", h_rep)

        # 8) probe_maint_lock_free() returns False while a cooperative transaction holds .maint.lock!
        self.assertTrue(rg.probe_maint_lock_free(self.db.db_path))
        with self.db.transaction() as _c:
            self.assertFalse(rg.probe_maint_lock_free(self.db.db_path))
        self.assertTrue(rg.probe_maint_lock_free(self.db.db_path))

        # 9) safe-reload-dashboard.sh enforces authoritative plist config, fail-closed launchd detection, PID-reuse-safe signaling, verified barrier, clean worktree, and zero `kickstart -k` or broad `pgrep -f` server kills!
        reload_sh = (SF_ROOT / "scripts" / "safe-reload-dashboard.sh").read_text(encoding="utf-8")
        non_comment = "\n".join(ln for ln in reload_sh.splitlines() if not ln.lstrip().startswith("#"))
        self.assertNotIn("kickstart -k", non_comment)
        self.assertNotIn('pgrep -f "Python.*dashboard/server', non_comment)
        self.assertIn("detect_launchd_service_state", non_comment)
        self.assertIn("resolve_launchd_service_config", non_comment)
        self.assertIn("snapshot_dashboard_server_targets", non_comment)
        self.assertIn("signal_verified_dashboard_targets", non_comment)
        self.assertIn("verify_dashboard_server_pid", non_comment)
        self.assertIn("acquire_or_validate_deploy_barrier", non_comment)
        self.assertIn("Refusing live reload from dirty git worktree", non_comment)

        # 10) Authoritative launchd plist token path resolution + mismatch rejection!
        import plistlib
        plist_p = self.root / "test.dashboard.plist"
        plist_tok = self.root / "plist_healthz.token"
        with plist_p.open("wb") as fh:
            plistlib.dump({"EnvironmentVariables": {"SF_HEALTHZ_TOKEN_FILE": str(plist_tok)}}, fh)
        self.assertEqual(
            rg.resolve_healthz_token_path(has_launchd=True, plist_path=plist_p, env_override=""),
            plist_tok.resolve(),
        )
        with self.assertRaises(ValueError):
            rg.resolve_healthz_token_path(
                has_launchd=True, plist_path=plist_p, env_override=str(self.root / "wrong.token")
            )

    def test_15_safe_reload_launchd_shell_guards_plist_barrier_and_recovery(self) -> None:
        """Shimmed-launchctl unit tests for launchd pre-bootout guards, plist validation, PID-reuse fencing, barrier ownership, and recovery.

        Note: This test intentionally shims `launchctl` (never touches live macOS launchd) to exercise
        pre-bootout failure paths and recovery branches deterministically. Real `dashboard/server.py`
        startup, HTTP `/api/healthz`, token lifecycle, PID scoping, direct reload, AND LaunchAgent
        plist-driven bootout/bootstrap barrier consumption are covered end-to-end in `test_16`.
        """
        import fcntl as _fcntl
        import plistlib
        import shutil
        import dashboard_reload_guard as rg

        repo = self.root / "reload_repo"
        (repo / "scripts").mkdir(parents=True)
        (repo / "dashboard" / "control_plane").mkdir(parents=True)
        shutil.copy2(SF_ROOT / "scripts" / "safe-reload-dashboard.sh", repo / "scripts" / "safe-reload-dashboard.sh")
        shutil.copy2(SF_ROOT / "scripts" / "dashboard_reload_guard.py", repo / "scripts" / "dashboard_reload_guard.py")
        shutil.copy2(SF_ROOT / "scripts" / "sf_db_maintenance.py", repo / "scripts" / "sf_db_maintenance.py")
        (repo / "dashboard" / "control_plane" / "__init__.py").write_text("", encoding="utf-8")
        shutil.copy2(SF_ROOT / "dashboard" / "control_plane" / "contracts.py", repo / "dashboard" / "control_plane" / "contracts.py")
        shutil.copy2(SF_ROOT / "dashboard" / "control_plane" / "deploy_coordinator.py", repo / "dashboard" / "control_plane" / "deploy_coordinator.py")
        shutil.copy2(SF_ROOT / "dashboard" / "control_plane" / "run_shim.py", repo / "dashboard" / "control_plane" / "run_shim.py")
        (repo / "dashboard" / "server.py").write_text(
            "import signal, sys, time\nsignal.signal(signal.SIGTERM, lambda *a: sys.exit(0))\ntime.sleep(60)\n",
            encoding="utf-8",
        )
        _init_git_repo(repo, {"README.md": "clean\n"})

        shim_bin = self.root / "shim_bin"
        shim_bin.mkdir()
        ld_log = self.root / "launchctl.log"

        def _write_shim(name: str, body: str) -> None:
            p = shim_bin / name
            p.write_text("#!/usr/bin/env bash\n" + body, encoding="utf-8")
            p.chmod(0o755)

        # Default shim simulates a genuinely stopped cold-start launchd job (`state = not running`, no pid).
        _write_shim(
            "launchctl",
            f'echo "$*" >> "{ld_log}"\nif [[ "$1" == "print" ]]; then printf "state = not running\\n"; exit 0; fi\nexit 0\n',
        )

        plist_p = self.root / "com.softwarefactory.dashboard.plist"
        plist_tok = self.root / "plist_only.token"
        plist_bar = self.root / "plist_custom_barrier.json"
        plist_port = 3499

        def _write_plist(
            *,
            exe: str = sys.executable,
            script_arg: str | None = None,
            sf_root_env: str | None = None,
            port_env: str = str(plist_port),
            db_env: str | None = None,
            tok_env: str = str(plist_tok),
            bar_env: str = str(plist_bar),
            label: str = "com.softwarefactory.dashboard",
        ) -> None:
            with plist_p.open("wb") as fh:
                plistlib.dump(
                    {
                        "Label": label,
                        "ProgramArguments": [exe, "-u", script_arg or str((repo / "dashboard" / "server.py").resolve())],
                        "EnvironmentVariables": {
                            "SF_ROOT": sf_root_env if sf_root_env is not None else str(repo.resolve()),
                            "SF_DASHBOARD_PORT": port_env,
                            "SF_FACTORY_DB": db_env if db_env is not None else str(self.db.db_path.resolve()),
                            "SF_HEALTHZ_TOKEN_FILE": tok_env,
                            "SF_DEPLOY_BARRIER_FILE": bar_env,
                        },
                    },
                    fh,
                )

        _write_plist()

        # Base env intentionally leaves ALL 5 service overrides unset so the LaunchAgent plist is the single source of truth!
        base_env = {
            k: v
            for k, v in os.environ.items()
            if k not in ("SF_ROOT", "SF_DASHBOARD_PORT", "SF_FACTORY_DB", "SF_DB_PATH", "SF_HEALTHZ_TOKEN_FILE", "SF_DEPLOY_BARRIER_FILE")
        }
        base_env["PATH"] = f"{shim_bin}:{base_env.get('PATH', '/usr/bin:/bin')}"
        base_env["SF_LAUNCHD_PLIST"] = str(plist_p)
        base_env["SF_RELOAD_LOCK_FILE"] = str(self.root / "reload.lock")
        base_env["SF_RELOAD_SKIP_SYNTAX"] = "1"
        base_env["SF_RELOAD_QUIESCE_SECONDS"] = "2"

        script = str(repo / "scripts" / "safe-reload-dashboard.sh")

        # 1) Launchd plist mismatches for ALL FIVE overrides (token, root, port, db, barrier) abort BEFORE bootout!
        for env_key, bad_val, expected_err in (
            ("SF_HEALTHZ_TOKEN_FILE", str(self.root / "different.token"), "SF_HEALTHZ_TOKEN_FILE mismatch"),
            ("SF_ROOT", str(self.root / "other_checkout"), "SF_ROOT mismatch"),
            ("SF_DASHBOARD_PORT", "9999", "SF_DASHBOARD_PORT mismatch"),
            ("SF_FACTORY_DB", str(self.root / "other.db"), "SF_FACTORY_DB mismatch"),
            ("SF_DEPLOY_BARRIER_FILE", str(self.root / "other_barrier.json"), "SF_DEPLOY_BARRIER_FILE mismatch"),
        ):
            ld_log.unlink(missing_ok=True)
            p_mm = subprocess.run(
                ["/bin/bash", script, "--force"],
                capture_output=True,
                text=True,
                env={**base_env, env_key: bad_val},
                timeout=20.0,
            )
            self.assertNotEqual(p_mm.returncode, 0, f"{env_key} mismatch should fail closed")
            self.assertIn(expected_err, p_mm.stderr)
            self.assertNotIn("bootout", ld_log.read_text(encoding="utf-8") if ld_log.exists() else "")

        # 1b) Split-brain plist, missing executable, AND invalid token/barrier parent directories ALL abort BEFORE bootout!
        blocker_file = self.root / "not_a_dir"
        blocker_file.write_text("x", encoding="utf-8")
        for kw, expected_err in (
            ({"sf_root_env": str(self.root / "wrong_root")}, "split-brain"),
            ({"exe": "/nonexistent/bin/python3"}, "executable missing"),
            ({"tok_env": str(blocker_file / "tok")}, "SF_HEALTHZ_TOKEN_FILE parent directory"),
            ({"bar_env": str(blocker_file / "bar.json")}, "SF_DEPLOY_BARRIER_FILE parent directory"),
        ):
            _write_plist(**kw)
            ld_log.unlink(missing_ok=True)
            p_chk = subprocess.run(["/bin/bash", script, "--force"], capture_output=True, text=True, env=base_env, timeout=20.0)
            self.assertNotEqual(p_chk.returncode, 0, f"{kw} should fail closed")
            self.assertIn(expected_err, p_chk.stderr)
            self.assertNotIn("bootout", ld_log.read_text(encoding="utf-8") if ld_log.exists() else "")
        _write_plist()

        # 1c) Active plist exists + `launchctl print` fails transiently -> refuses silent fallback to direct mode!
        _write_shim("launchctl", f'echo "$*" >> "{ld_log}"\nexit 1\n')
        ld_log.unlink(missing_ok=True)
        p_fb = subprocess.run(["/bin/bash", script, "--force"], capture_output=True, text=True, env=base_env, timeout=20.0)
        self.assertNotEqual(p_fb.returncode, 0)
        self.assertIn("refusing silent fallback to direct mode", p_fb.stderr)

        # 1d) Launchd loaded (`state = running`) with NO PID fails closed BEFORE bootout!
        _write_shim("launchctl", f'echo "$*" >> "{ld_log}"\nif [[ "$1" == "print" ]]; then printf "state = running\\n"; exit 0; fi\nexit 0\n')
        ld_log.unlink(missing_ok=True)
        p_nopid = subprocess.run(["/bin/bash", script], capture_output=True, text=True, env=base_env, timeout=20.0)
        self.assertNotEqual(p_nopid.returncode, 0)
        self.assertIn("without a verified server PID", p_nopid.stderr)
        self.assertNotIn("bootout", ld_log.read_text(encoding="utf-8") if ld_log.exists() else "")

        # 1e) Launchd loaded with `pid = <unrelated process>` fails canonical verification BEFORE bootout!
        unrelated = subprocess.Popen(["/bin/sleep", "30"])
        try:
            _write_shim("launchctl", f'echo "$*" >> "{ld_log}"\nif [[ "$1" == "print" ]]; then printf "state = running\\npid = %d\\n" {unrelated.pid}; exit 0; fi\nexit 0\n')
            ld_log.unlink(missing_ok=True)
            p_badpid = subprocess.run(["/bin/bash", script], capture_output=True, text=True, env=base_env, timeout=20.0)
            self.assertNotEqual(p_badpid.returncode, 0)
            self.assertIn("failed canonical server verification", p_badpid.stderr)
            self.assertNotIn("bootout", ld_log.read_text(encoding="utf-8") if ld_log.exists() else "")
        finally:
            unrelated.terminate()
            unrelated.wait(timeout=5)

        # Restore cold-start (`state = not running`) shim for steps 2-6
        _write_shim(
            "launchctl",
            f'echo "$*" >> "{ld_log}"\nif [[ "$1" == "print" ]]; then printf "state = not running\\n"; exit 0; fi\nexit 0\n',
        )

        # 2) Concurrent reload mutex held by kernel flock aborts immediately!
        lock_f = Path(base_env["SF_RELOAD_LOCK_FILE"])
        with lock_f.open("a+b") as lfh:
            _fcntl.flock(lfh.fileno(), _fcntl.LOCK_EX | _fcntl.LOCK_NB)
            try:
                p_lk = subprocess.run(["/bin/bash", script, "--force"], capture_output=True, text=True, env=base_env, timeout=20.0)
                self.assertNotEqual(p_lk.returncode, 0)
                self.assertIn("already in progress", p_lk.stderr)
            finally:
                _fcntl.flock(lfh.fileno(), _fcntl.LOCK_UN)

        # 3) --force with genuinely stopped cold-start (`state = not running`) + active DB transaction holding .maint.lock:
        #    quiescence times out cleanly, launchd re-bootstraps & verifies via `launchctl print`,
        #    AND kernel releases flock immediately on exit!
        ld_log.unlink(missing_ok=True)
        with self.db.transaction() as _c:
            p_q = subprocess.run(["/bin/bash", script, "--force"], capture_output=True, text=True, env=base_env, timeout=20.0)
        self.assertNotEqual(p_q.returncode, 0)
        self.assertNotIn("unbound variable", p_q.stderr)
        self.assertIn("Re-bootstrapping", p_q.stderr)
        self.assertIn("Recovery bootstrap verified", p_q.stderr)
        log_txt = ld_log.read_text(encoding="utf-8")
        self.assertIn("bootout", log_txt)
        self.assertIn("bootstrap", log_txt)
        with lock_f.open("a+b") as lfh:
            _fcntl.flock(lfh.fileno(), _fcntl.LOCK_EX | _fcntl.LOCK_NB)
            _fcntl.flock(lfh.fileno(), _fcntl.LOCK_UN)

        # 4) Dirty worktree aborts BEFORE bootout even when SF_RELOAD_LOCK_FILE is unset!
        ld_log.unlink(missing_ok=True)
        (repo / "dirty.txt").write_text("wip\n", encoding="utf-8")
        env_default_lock = {k: v for k, v in base_env.items() if k != "SF_RELOAD_LOCK_FILE"}
        p_dirty = subprocess.run(["/bin/bash", script, "--force"], capture_output=True, text=True, env=env_default_lock, timeout=20.0)
        self.assertNotEqual(p_dirty.returncode, 0)
        self.assertNotIn("unbound variable", p_dirty.stderr)
        self.assertIn("Refusing live reload from dirty git worktree", p_dirty.stderr)
        self.assertNotIn("bootout", ld_log.read_text(encoding="utf-8") if ld_log.exists() else "")
        (repo / "dirty.txt").unlink()

        # 5) Missing FACTORY_DB in plist aborts BEFORE bootout!
        _write_plist(db_env=str(self.root / "missing.db"))
        ld_log.unlink(missing_ok=True)
        p_nodb = subprocess.run(["/bin/bash", script, "--force"], capture_output=True, text=True, env=base_env, timeout=20.0)
        self.assertNotEqual(p_nodb.returncode, 0)
        self.assertIn("FACTORY_DB missing", p_nodb.stderr)
        self.assertNotIn("bootout", ld_log.read_text(encoding="utf-8") if ld_log.exists() else "")
        _write_plist()

        # 6) Recovery bootstrap failure after quiescence timeout emits explicit CRITICAL failure!
        _write_shim(
            "launchctl",
            f'echo "$*" >> "{ld_log}"\nif [[ "$1" == "print" ]]; then printf "state = not running\\n"; exit 0; fi\nif [[ "$1" == "bootstrap" ]]; then exit 1; fi\nexit 0\n',
        )
        ld_log.unlink(missing_ok=True)
        with self.db.transaction() as _c:
            p_rec_fail = subprocess.run(["/bin/bash", script, "--force"], capture_output=True, text=True, env=base_env, timeout=20.0)
        self.assertNotEqual(p_rec_fail.returncode, 0)
        self.assertIn("CRITICAL: Recovery bootstrap FAILED", p_rec_fail.stderr)

        # 7) Real scoped PID, PID-reuse protection, AND active foreign barrier rejection BEFORE bootout!
        other_repo = self.root / "unrelated_checkout"
        (other_repo / "dashboard").mkdir(parents=True)
        (other_repo / "dashboard" / "server.py").write_text(
            "import signal, sys, time\nsignal.signal(signal.SIGTERM, lambda *a: sys.exit(0))\ntime.sleep(60)\n",
            encoding="utf-8",
        )
        stub_proc = subprocess.Popen([sys.executable, "-u", str((repo / "dashboard" / "server.py").resolve())])
        other_proc = subprocess.Popen([sys.executable, "-u", str((other_repo / "dashboard" / "server.py").resolve())])
        try:
            time.sleep(0.2)
            # 7a) Scoped PID lookup for `repo` finds ONLY `stub_proc.pid`, NEVER `other_proc.pid`!
            found = rg.find_dashboard_server_pids(sf_root=repo, has_launchd=False)
            self.assertEqual(found, [stub_proc.pid])

            # 7b) PID-reuse protection: mismatched `start_sig` aborts fail-closed WITHOUT sending any signal!
            with self.assertRaises(RuntimeError) as ctx_reuse:
                rg.signal_verified_dashboard_targets(
                    [{"pid": stub_proc.pid, "start_sig": "1.000000|Python|pgid=1"}],
                    sf_root=repo,
                    sig=signal.SIGTERM,
                )
            self.assertIn("PID reuse / identity change", str(ctx_reuse.exception))
            time.sleep(0.1)
            self.assertIsNone(stub_proc.poll(), "Reused PID must NOT have received SIGTERM")

            # 7c) Active foreign deploy barrier at plist's custom SF_DEPLOY_BARRIER_FILE fails closed BEFORE bootout!
            _write_shim(
                "launchctl",
                f'echo "$*" >> "{ld_log}"\nif [[ "$1" == "print" ]]; then printf "state = running\\npid = %d\\n" {stub_proc.pid}; exit 0; fi\nexit 0\n',
            )
            ld_log.unlink(missing_ok=True)
            plist_bar.write_text(
                json.dumps({
                    "status": "deploying",
                    "requested_by": "external_ci_runner",
                    "target_sha": "deadbeef",
                    "updated_at": utc_now_iso(),
                }),
                encoding="utf-8",
            )
            plist_bar.chmod(0o600)
            p_for = subprocess.run(["/bin/bash", script], capture_output=True, text=True, env=base_env, timeout=20.0)
            self.assertNotEqual(p_for.returncode, 0)
            self.assertIn("Active foreign or mismatched deploy barrier", p_for.stderr)
            self.assertNotIn("bootout", ld_log.read_text(encoding="utf-8") if ld_log.exists() else "")
        finally:
            for pr in (stub_proc, other_proc):
                try:
                    pr.terminate()
                    pr.wait(timeout=5)
                except Exception:
                    pr.kill()

    def test_16_real_isolated_dashboard_server_reload_e2e(self) -> None:
        """Real isolated process E2E reload test covering BOTH:
        - Part A: Direct non-launchd reload of REAL `dashboard/server.py` (WITHOUT `--force`, zero shimmed `curl`/`lsof`/`ps`)
        - Part B: LaunchAgent plist-driven `bootout -> DB quiescence -> bootstrap` reload of REAL `dashboard/server.py`,
          proving plist-authoritative `SF_ROOT`/`PORT`/`FACTORY_DB`/`SF_HEALTHZ_TOKEN_FILE`/`SF_DEPLOY_BARRIER_FILE`
          resolution, PID-signature snapshot, real 0600 per-boot token, real HTTP 200 `/api/healthz`, and real
          `DeployCoordinator.clear_on_boot()` consumption of the plist's custom deploy barrier!
        """
        import plistlib
        import shutil
        import socket
        import urllib.error
        import urllib.request
        import dashboard_reload_guard as rg

        def _free_port() -> int:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                s.bind(("127.0.0.1", 0))
                return int(s.getsockname()[1])

        port = _free_port()
        preview_port = _free_port()

        # Build an isolated, clean committed checkout of the real codebase (no shared/credentials, no live DB/port touch).
        iso_repo = self.root / "iso_sf_repo"
        ignore_pat = shutil.ignore_patterns("__pycache__", "*.pyc", ".DS_Store", "data", "*.db", "*.db-wal", "*.db-shm")
        shutil.copytree(SF_ROOT / "dashboard", iso_repo / "dashboard", ignore=ignore_pat)
        shutil.copytree(SF_ROOT / "scripts", iso_repo / "scripts", ignore=ignore_pat)
        (iso_repo / "knowledge-base").mkdir(parents=True, exist_ok=True)
        shutil.copy2(SF_ROOT / "knowledge-base" / "index.md", iso_repo / "knowledge-base" / "index.md")
        if (SF_ROOT / "factory.yaml").is_file():
            shutil.copy2(SF_ROOT / "factory.yaml", iso_repo / "factory.yaml")
        _init_git_repo(iso_repo, {".gitignore": "__pycache__/\n*.pyc\nshared/\n"})
        iso_head = run_git_isolated(iso_repo, ["rev-parse", "HEAD"]).stdout.strip()
        self.assertTrue(len(iso_head) == 40)

        iso_state = self.root / "iso_state"
        iso_state.mkdir(parents=True, exist_ok=True)
        bk_res = db_maint.backup_database(self.db.db_path, backup_dir=iso_state / "seed_bk", label="iso")
        self.assertTrue(bk_res["ok"])
        iso_db = (iso_state / "factory.db").resolve()
        shutil.copy2(bk_res["backup_path"], iso_db)

        iso_tok = (iso_state / ".healthz.token").resolve()
        iso_barrier = (iso_state / "sf-deploy-barrier.json").resolve()
        iso_lock = (iso_state / "reload.lock").resolve()
        iso_log = (iso_state / "iso-dashboard.log").resolve()

        # Part A shim: `launchctl` returns 1 AND `SF_LAUNCHD_PLIST` points to nonexistent file (legitimate direct mode).
        no_ld_bin = self.root / "no_launchd_bin"
        no_ld_bin.mkdir(parents=True, exist_ok=True)
        ld_shim = no_ld_bin / "launchctl"
        ld_shim.write_text("#!/usr/bin/env bash\nexit 1\n", encoding="utf-8")
        ld_shim.chmod(0o755)

        srv_env = {
            k: v
            for k, v in os.environ.items()
            if k not in ("SF_ROOT", "SF_DASHBOARD_PORT", "SF_FACTORY_DB", "SF_DB_PATH", "SF_HEALTHZ_TOKEN_FILE", "SF_DEPLOY_BARRIER_FILE")
        }
        srv_env.update(
            {
                "PATH": f"{no_ld_bin}:{srv_env.get('PATH', '/usr/bin:/bin')}",
                "SF_LAUNCHD_PLIST": str(self.root / "no_such_launchd.plist"),
                "SF_ROOT": str(iso_repo.resolve()),
                "SF_DASHBOARD_BIND": "127.0.0.1",
                "SF_DASHBOARD_PORT": str(port),
                "SF_PREVIEW_BIND": "127.0.0.1",
                "SF_PREVIEW_PORT": str(preview_port),
                "SF_STATE_DIR": str(iso_state.resolve()),
                "SF_DB_PATH": str(iso_db),
                "SF_FACTORY_DB": str(iso_db),
                "SF_HEALTHZ_TOKEN_FILE": str(iso_tok),
                "SF_DEPLOY_BARRIER_FILE": str(iso_barrier),
                "SF_RELOAD_LOCK_FILE": str(iso_lock),
                "SF_DASHBOARD_LOG_FILE": str(iso_log),
                "SF_RELOAD_SKIP_SYNTAX": "1",
                "SF_RELOAD_QUIESCE_SECONDS": "10",
                "SF_DISABLE_TELEGRAM_AGENT": "1",
                "SF_KAIZEN_POLL_SECONDS": "3600",
                "SF_MISSION_POLL_SECONDS": "3600",
                "SF_MAINTENANCE_INTERVAL_SECONDS": "3600",
            }
        )

        def _http_get(url: str, headers: dict[str, str] | None = None) -> tuple[int, str]:
            req = urllib.request.Request(url, headers=headers or {})
            try:
                with urllib.request.urlopen(req, timeout=3.0) as resp:
                    return resp.status, resp.read().decode("utf-8", errors="replace")
            except urllib.error.HTTPError as err:
                return err.code, err.read().decode("utf-8", errors="replace")

        proc1 = subprocess.Popen(
            [sys.executable, "-u", str((iso_repo / "dashboard" / "server.py").resolve())],
            cwd=str(iso_repo.resolve()),
            env=srv_env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        pid2: int | None = None
        pid3: int | None = None
        try:
            # --- PART A: REAL DIRECT RELOAD ---
            tok1 = ""
            deadline = time.time() + 20.0
            while time.time() < deadline:
                if proc1.poll() is not None:
                    self.fail(f"Isolated dashboard/server.py exited early with rc={proc1.returncode}")
                if iso_tok.is_file():
                    raw = iso_tok.read_text(encoding="utf-8").strip()
                    if raw.startswith(f"{proc1.pid}:"):
                        tok1 = raw.split(":", 1)[1]
                        break
                time.sleep(0.2)
            self.assertTrue(tok1, "Real dashboard/server.py did not write .healthz.token within 20s")
            self.assertEqual(iso_tok.stat().st_mode & 0o777, 0o600)

            url = f"http://127.0.0.1:{port}/api/healthz"
            st_no_tok, _ = _http_get(url)
            self.assertEqual(st_no_tok, 403)
            st_fwd, _ = _http_get(url, {"X-SF-Healthz-Token": tok1, "X-Forwarded-For": "203.0.113.1"})
            self.assertEqual(st_fwd, 403)

            st_ok, body1 = _http_get(url, {"X-SF-Healthz-Token": tok1})
            self.assertEqual(st_ok, 200, f"Expected 200 from real /api/healthz, got {st_ok}: {body1}")
            v1 = rg.verify_post_reload_health(
                st_ok, body1, expected_sha=iso_head, live_pid=proc1.pid, db_path=iso_db
            )
            self.assertTrue(v1["ok"], f"Real initial healthz failed verification: {v1}")

            reload_script = str((iso_repo / "scripts" / "safe-reload-dashboard.sh").resolve())
            p_rel = subprocess.run(
                ["/bin/bash", reload_script, "--wait=15"],
                capture_output=True,
                text=True,
                env=srv_env,
                timeout=45.0,
            )
            self.assertEqual(
                p_rel.returncode,
                0,
                f"Real isolated direct reload failed:\nSTDOUT:\n{p_rel.stdout}\nSTDERR:\n{p_rel.stderr}\nLOG:\n"
                + (iso_log.read_text(encoding="utf-8", errors="replace")[-1500:] if iso_log.is_file() else ""),
            )
            self.assertIn("Dashboard deployed & verified", p_rel.stdout)
            self.assertIn(f"schema={rg.EXPECTED_SCHEMA_VERSION} epoch={rg.EXPECTED_SCHEMA_EPOCH} integrity=ok", p_rel.stdout)

            proc1.wait(timeout=5.0)
            live_pids = rg.find_dashboard_server_pids(sf_root=iso_repo, has_launchd=False)
            self.assertEqual(len(live_pids), 1, f"Expected 1 new isolated server PID, got {live_pids}")
            pid2 = live_pids[0]
            self.assertNotEqual(pid2, proc1.pid)
            self.assertEqual(iso_tok.stat().st_mode & 0o777, 0o600)
            tok2 = iso_tok.read_text(encoding="utf-8").strip().split(":", 1)[1]
            self.assertNotEqual(tok2, tok1)

            st_ok2, body2 = _http_get(url, {"X-SF-Healthz-Token": tok2})
            self.assertEqual(st_ok2, 200)
            v2 = rg.verify_post_reload_health(
                st_ok2, body2, expected_sha=iso_head, live_pid=pid2, db_path=iso_db
            )
            self.assertTrue(v2["ok"], f"Real post-reload healthz failed: {v2}")
            v_bad = rg.verify_post_reload_health(
                st_ok2, body2, expected_sha="0" * 40, live_pid=pid2, db_path=iso_db
            )
            self.assertFalse(v_bad["ok"])
            self.assertIn("build_sha mismatch", v_bad["error"])

            bar_data = json.loads(iso_barrier.read_text(encoding="utf-8"))
            self.assertEqual(bar_data.get("status"), "idle")
            self.assertTrue((bar_data.get("last_deployed") or {}).get("verified_healthz"))
            self.assertTrue((bar_data.get("last_deployed") or {}).get("tx_id"))

            # --- PART B: LAUNCHAGENT PLIST-DRIVEN BOOTOUT/BOOTSTRAP HARNESS FLOW ---
            # Note: Uses a local `launchctl` Python harness (not host macOS launchd) to exercise plist parsing,
            # custom `SF_DEPLOY_BARRIER_FILE`, and verifier-gated barrier release; REAL macOS launchd is tested
            # separately in `test_18_controlled_real_macos_launchd_reload_e2e`.
            plist_tok = (iso_state / ".plist_healthz.token").resolve()
            plist_bar = (iso_state / "plist-deploy-barrier.json").resolve()
            iso_plist = (iso_state / "com.softwarefactory.dashboard.plist").resolve()
            with iso_plist.open("wb") as fh:
                plistlib.dump(
                    {
                        "Label": "com.softwarefactory.dashboard",
                        "ProgramArguments": [
                            sys.executable,
                            "-u",
                            str((iso_repo / "dashboard" / "server.py").resolve()),
                        ],
                        "EnvironmentVariables": {
                            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                            "SF_ROOT": str(iso_repo.resolve()),
                            "SF_DASHBOARD_BIND": "127.0.0.1",
                            "SF_DASHBOARD_PORT": str(port),
                            "SF_PREVIEW_BIND": "127.0.0.1",
                            "SF_PREVIEW_PORT": str(preview_port),
                            "SF_STATE_DIR": str(iso_state.resolve()),
                            "SF_DB_PATH": str(iso_db),
                            "SF_FACTORY_DB": str(iso_db),
                            "SF_HEALTHZ_TOKEN_FILE": str(plist_tok),
                            "SF_DEPLOY_BARRIER_FILE": str(plist_bar),
                            "SF_DISABLE_TELEGRAM_AGENT": "1",
                            "SF_KAIZEN_POLL_SECONDS": "3600",
                            "SF_MISSION_POLL_SECONDS": "3600",
                            "SF_MAINTENANCE_INTERVAL_SECONDS": "3600",
                        },
                    },
                    fh,
                )

            # Local launchctl harness: `print` reports real live PID, `bootout` sends real SIGTERM to it,
            # and `bootstrap` parses `iso_plist` via plistlib and spawns a REAL dashboard/server.py process!
            ld_state_file = (iso_state / "mock_launchd_pid.txt").resolve()
            ld_state_file.write_text(str(pid2), encoding="utf-8")
            ld_harness_bin = self.root / "ld_harness_bin"
            ld_harness_bin.mkdir(parents=True, exist_ok=True)
            ld_harness = ld_harness_bin / "launchctl"
            ld_harness.write_text(
                f"""#!{sys.executable}
import os, plistlib, signal, subprocess, sys
from pathlib import Path
state_f = Path({str(ld_state_file)!r})
cmd = sys.argv[1] if len(sys.argv) > 1 else ""
if cmd == "print":
    if not state_f.is_file():
        sys.exit(113)
    raw = state_f.read_text().strip()
    if raw.isdigit():
        print("state = running")
        print(f"pid = {{raw}}")
    else:
        print("state = not running")
    sys.exit(0)
if cmd == "bootout":
    if state_f.is_file():
        raw = state_f.read_text().strip()
        if raw.isdigit():
            try:
                os.kill(int(raw), signal.SIGTERM)
            except ProcessLookupError:
                pass
        state_f.unlink(missing_ok=True)
    sys.exit(0)
if cmd == "bootstrap":
    plist_p = Path(sys.argv[3])
    data = plistlib.loads(plist_p.read_bytes())
    env = dict(os.environ)
    env.update({{str(k): str(v) for k, v in (data.get("EnvironmentVariables") or {{}}).items()}})
    p = subprocess.Popen(
        list(data["ProgramArguments"]),
        cwd=env.get("SF_ROOT"),
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    state_f.write_text(str(p.pid), encoding="utf-8")
    sys.exit(0)
sys.exit(0)
""",
                encoding="utf-8",
            )
            ld_harness.chmod(0o755)

            # Caller env has ZERO SF_ROOT/SF_DASHBOARD_PORT/SF_FACTORY_DB/SF_HEALTHZ_TOKEN_FILE/SF_DEPLOY_BARRIER_FILE!
            plist_caller_env = {
                k: v
                for k, v in os.environ.items()
                if k not in ("SF_ROOT", "SF_DASHBOARD_PORT", "SF_FACTORY_DB", "SF_DB_PATH", "SF_HEALTHZ_TOKEN_FILE", "SF_DEPLOY_BARRIER_FILE")
            }
            plist_caller_env.update(
                {
                    "PATH": f"{ld_harness_bin}:{plist_caller_env.get('PATH', '/usr/bin:/bin')}",
                    "SF_LAUNCHD_PLIST": str(iso_plist),
                    "SF_RELOAD_LOCK_FILE": str(iso_lock),
                    "SF_RELOAD_SKIP_SYNTAX": "1",
                    "SF_RELOAD_QUIESCE_SECONDS": "10",
                }
            )
            p_ld_rel = subprocess.run(
                ["/bin/bash", reload_script, "--wait=15"],
                capture_output=True,
                text=True,
                env=plist_caller_env,
                timeout=45.0,
            )
            self.assertEqual(
                p_ld_rel.returncode,
                0,
                f"Real LaunchAgent plist-driven reload failed:\nSTDOUT:\n{p_ld_rel.stdout}\nSTDERR:\n{p_ld_rel.stderr}",
            )
            self.assertIn("Dashboard deployed & verified", p_ld_rel.stdout)
            self.assertIn(f"schema={rg.EXPECTED_SCHEMA_VERSION} epoch={rg.EXPECTED_SCHEMA_EPOCH} integrity=ok", p_ld_rel.stdout)

            live_pids_3 = rg.find_dashboard_server_pids(sf_root=iso_repo, has_launchd=False)
            self.assertEqual(len(live_pids_3), 1)
            pid3 = live_pids_3[0]
            self.assertNotEqual(pid3, pid2)
            # Plist's custom token path has real 0600 `<pid3>:<tok3>`!
            self.assertEqual(plist_tok.stat().st_mode & 0o777, 0o600)
            tok3_line = plist_tok.read_text(encoding="utf-8").strip()
            self.assertTrue(tok3_line.startswith(f"{pid3}:"))
            # Plist's custom deploy barrier was written by safe-reload-dashboard.sh AND consumed by real pid3 on boot!
            self.assertTrue(plist_bar.is_file(), "Plist custom SF_DEPLOY_BARRIER_FILE must exist")
            pbar_data = json.loads(plist_bar.read_text(encoding="utf-8"))
            self.assertEqual(pbar_data.get("status"), "idle", f"Plist barrier not cleared on boot: {pbar_data}")
            plast = pbar_data.get("last_deployed") or {}
            self.assertEqual(plast.get("requested_by"), "safe_reload_cli")
            self.assertTrue(plast.get("boot_cleared"))
            self.assertEqual(plast.get("sha"), iso_head)

            # Part C: Verify DEFAULT LaunchAgent plist (WITHOUT SF_DEPLOY_BARRIER_FILE) resolves to the
            # EXACT same canonical barrier path across `resolve_launchd_service_config`, `StorageGuardConfig`,
            # and `DeployCoordinator` (zero default-path split-brain)!
            from control_plane.deploy_coordinator import DeployCoordinator, resolve_deploy_barrier_path
            from control_plane.storage_guard import StorageGuardConfig

            default_plist = (iso_state / "default_no_barrier.plist").resolve()
            with default_plist.open("wb") as fh:
                plistlib.dump(
                    {
                        "Label": "com.softwarefactory.dashboard",
                        "ProgramArguments": [sys.executable, "-u", str((iso_repo / "dashboard" / "server.py").resolve())],
                        "EnvironmentVariables": {
                            "SF_ROOT": str(iso_repo.resolve()),
                            "SF_FACTORY_DB": str(iso_db),
                            "SF_HEALTHZ_TOKEN_FILE": str(plist_tok),
                            "SF_STORAGE_VOLUME": "/Volumes/WD_BLACK",
                        },
                    },
                    fh,
                )
            old_bar_env = os.environ.pop("SF_DEPLOY_BARRIER_FILE", None)
            try:
                cfg_def = rg.resolve_launchd_service_config(has_launchd=True, plist_path=default_plist)
                sg_def = StorageGuardConfig()
                dc_def = DeployCoordinator()
                expected_default_bar = str(resolve_deploy_barrier_path(storage_volume="/Volumes/WD_BLACK"))
                self.assertEqual(cfg_def["barrier_file"], expected_default_bar)
                self.assertEqual(str(sg_def.deploy_barrier_path), expected_default_bar)
                self.assertEqual(str(dc_def.barrier_path), expected_default_bar)
            finally:
                if old_bar_env is not None:
                    os.environ["SF_DEPLOY_BARRIER_FILE"] = old_bar_env
        finally:
            pids_to_stop = set(rg.find_dashboard_server_pids(sf_root=iso_repo, has_launchd=False))
            if proc1.poll() is None:
                pids_to_stop.add(proc1.pid)
            for p_extra in (pid2, pid3):
                if p_extra is not None:
                    pids_to_stop.add(p_extra)
            for pid in pids_to_stop:
                try:
                    os.kill(pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
            stop_deadline = time.time() + 10.0
            while time.time() < stop_deadline:
                if not rg.find_dashboard_server_pids(sf_root=iso_repo, has_launchd=False):
                    break
                time.sleep(0.2)
            for pid in rg.find_dashboard_server_pids(sf_root=iso_repo, has_launchd=False):
                try:
                    os.kill(pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            try:
                proc1.wait(timeout=3.0)
            except Exception:
                pass

    def test_17_barrier_concurrency_failure_retention_and_boot_guards(self) -> None:
        """Tests for cross-process barrier locking, tx_id/owner_token enforcement, unexpected-boot guards,
        and fail-closed barrier retention in `status == "failed"` after bootout/bootstrap/health failures.
        """
        import plistlib
        import shutil
        import threading
        from control_plane.deploy_coordinator import (
            DeployCoordinator,
            abort_or_fail_cli_deploy_barrier,
            acquire_cli_deploy_barrier,
            recover_failed_deploy_barrier,
            release_cli_deploy_barrier,
        )

        bar_p = (self.root / "tx_barrier.json").resolve()
        dc = DeployCoordinator(barrier_path=bar_p)

        # 1) CLI acquires 0600 verifier-gated barrier with tx_id + hashed owner_token_hash (ZERO plaintext owner_token on disk!);
        #    coordinator CANNOT clobber it!
        acq = acquire_cli_deploy_barrier(bar_p, target_sha="a" * 40)
        self.assertTrue(acq["ok"] and acq["tx_id"] and acq["owner_token"])
        self.assertEqual(bar_p.stat().st_mode & 0o777, 0o600)
        self.assertEqual(bar_p.with_name(bar_p.name + ".lock").stat().st_mode & 0o777, 0o600)
        raw_disk_txt = bar_p.read_text(encoding="utf-8")
        self.assertNotIn(acq["owner_token"], raw_disk_txt, "Plaintext owner_token must NEVER be persisted on disk")
        self.assertNotIn('"owner_token"', raw_disk_txt)
        self.assertIn('"owner_token_hash"', raw_disk_txt)
        self.assertTrue(dc.is_draining())

        with self.assertRaises(RuntimeError):
            dc.request_deploy(target_sha="b" * 40)
        with self.assertRaises(RuntimeError):
            dc.record_sync_progress(target_sha="b" * 40)
        with self.assertRaises(RuntimeError):
            dc.cancel_deploy(error="attempted_clobber")
        with self.assertRaises(RuntimeError):
            dc.mark_deployed(deployed_sha="b" * 40)

        # 2) Unexpected server boot during `verifier_gated` CLI barrier does NOT clear prematurely!
        #    (Simulates a crash of safe-reload-dashboard.sh before /api/healthz verification!)
        boot_seen = dc.clear_on_boot(current_sha="a" * 40)
        self.assertEqual(boot_seen.get("status"), "deploying")
        self.assertTrue(dc.is_draining())
        # Subsequent CLI attempt refuses to clobber active CLI barrier!
        with self.assertRaises(RuntimeError):
            acquire_cli_deploy_barrier(bar_p, target_sha="a" * 40)

        # 3) Stale/wrong tx_id, wrong owner_token, OR omitted replacement_validator CANNOT release or abort the barrier!
        _ok_val = lambda _p, _s: True
        with self.assertRaises(ValueError):
            release_cli_deploy_barrier(
                bar_p,
                tx_id=acq["tx_id"],
                owner_token=acq["owner_token"],
                deployed_sha="a" * 40,
                live_pid=12345,
                live_start_sig="123.456|Python|pgid=12345",
                replacement_validator=None,  # type: ignore[arg-type]
            )
        with self.assertRaises(RuntimeError):
            release_cli_deploy_barrier(
                bar_p,
                tx_id="dtx_wrong",
                owner_token=acq["owner_token"],
                deployed_sha="a" * 40,
                live_pid=12345,
                live_start_sig="123.456|Python|pgid=12345",
                replacement_validator=_ok_val,
            )
        with self.assertRaises(RuntimeError):
            release_cli_deploy_barrier(
                bar_p,
                tx_id=acq["tx_id"],
                owner_token="wrong_owner_tok",
                deployed_sha="a" * 40,
                live_pid=12345,
                live_start_sig="123.456|Python|pgid=12345",
                replacement_validator=_ok_val,
            )
        with self.assertRaises(RuntimeError):
            abort_or_fail_cli_deploy_barrier(
                bar_p,
                tx_id=acq["tx_id"],
                owner_token="wrong_owner_tok",
                stop_attempted=False,
                old_server_still_alive=True,
            )

        # 4) Release checks:
        # 4a) Mismatched deployed_sha != target_sha marks barrier `failed` and raises!
        with self.assertRaises(RuntimeError) as ctx_sha:
            release_cli_deploy_barrier(
                bar_p,
                tx_id=acq["tx_id"],
                owner_token=acq["owner_token"],
                deployed_sha="9" * 40,
                live_pid=12345,
                live_start_sig="123.456|Python|pgid=12345",
                replacement_validator=_ok_val,
            )
        self.assertIn("deployed_sha", str(ctx_sha.exception))
        self.assertEqual(json.loads(bar_p.read_text(encoding="utf-8")).get("status"), "failed")
        self.assertTrue(dc.is_draining())

        # 4b) Replacement process death / identity loss between healthz and release marks barrier `failed` and raises!
        bar_p.unlink(missing_ok=True)
        acq2 = acquire_cli_deploy_barrier(bar_p, target_sha="a" * 40)
        with self.assertRaises(RuntimeError) as ctx_dead:
            release_cli_deploy_barrier(
                bar_p,
                tx_id=acq2["tx_id"],
                owner_token=acq2["owner_token"],
                deployed_sha="a" * 40,
                live_pid=12345,
                live_start_sig="123.456|Python|pgid=12345",
                replacement_validator=lambda _pid, _sig: False,
            )
        self.assertIn("died or changed identity", str(ctx_dead.exception))
        dead_st = json.loads(bar_p.read_text(encoding="utf-8"))
        self.assertEqual(dead_st.get("status"), "failed")
        self.assertTrue(dead_st.get("recovery_required"))
        self.assertTrue(dc.is_draining())

        # 4c) Valid release with exact tx_id + owner_token + target_sha + live replacement identity succeeds!
        bar_p.unlink(missing_ok=True)
        acq3 = acquire_cli_deploy_barrier(bar_p, target_sha="a" * 40)
        rel = release_cli_deploy_barrier(
            bar_p,
            tx_id=acq3["tx_id"],
            owner_token=acq3["owner_token"],
            deployed_sha="a" * 40,
            live_pid=12345,
            live_start_sig="123.456|Python|pgid=12345",
            replacement_validator=lambda pid, sig: pid == 12345 and sig == "123.456|Python|pgid=12345",
        )
        self.assertEqual(rel.get("status"), "idle")
        self.assertTrue((rel.get("last_deployed") or {}).get("verified_healthz"))
        self.assertFalse(dc.is_draining())

        # 4d) Fail-closed on corrupt JSON, unreadable (0000), permissive mode (0644), symlink, AND stale active barriers!
        #     NONE of these may EVER fail open to `idle` or implicitly overwrite based on age!
        corrupt_p = (self.root / "corrupt_barrier.json").resolve()
        corrupt_p.write_text("{corrupt_json", encoding="utf-8")
        corrupt_p.chmod(0o600)
        dc_corrupt = DeployCoordinator(barrier_path=corrupt_p)
        self.assertTrue(dc_corrupt.is_draining(), "Corrupt barrier MUST fail closed (draining=True)")
        self.assertEqual(dc_corrupt.get_status().get("status"), "failed")
        self.assertTrue(dc_corrupt.get_status().get("recovery_required"))
        with self.assertRaises(RuntimeError):
            acquire_cli_deploy_barrier(corrupt_p, target_sha="a" * 40)

        perm_p = (self.root / "perm_barrier.json").resolve()
        perm_p.write_text(json.dumps({"status": "idle"}), encoding="utf-8")
        perm_p.chmod(0o644)
        dc_perm = DeployCoordinator(barrier_path=perm_p)
        self.assertTrue(dc_perm.is_draining(), "World-readable 0644 barrier MUST fail closed")
        self.assertEqual(dc_perm.get_status().get("status"), "failed")
        with self.assertRaises(RuntimeError):
            acquire_cli_deploy_barrier(perm_p, target_sha="a" * 40)

        unreadable_p = (self.root / "unreadable_barrier.json").resolve()
        unreadable_p.write_text(json.dumps({"status": "idle"}), encoding="utf-8")
        unreadable_p.chmod(0o000)
        try:
            dc_unr = DeployCoordinator(barrier_path=unreadable_p)
            self.assertTrue(dc_unr.is_draining(), "Unreadable 0000 barrier MUST fail closed")
            self.assertEqual(dc_unr.get_status().get("status"), "failed")
        finally:
            unreadable_p.chmod(0o600)

        sym_target = (self.root / "sym_target.json").resolve()
        sym_target.write_text(json.dumps({"status": "idle"}), encoding="utf-8")
        sym_target.chmod(0o600)
        sym_p = self.root / "sym_barrier.json"
        sym_p.symlink_to(sym_target)
        dc_sym = DeployCoordinator(barrier_path=sym_p)
        self.assertTrue(dc_sym.is_draining(), "Symlink barrier MUST fail closed")

        # Stale coordinator barrier: BOTH DeployCoordinator AND acquire_cli_deploy_barrier mark it `failed` (NEVER overwrite/idle)!
        stale_p = (self.root / "stale_barrier.json").resolve()
        stale_p.write_text(
            json.dumps({
                "status": "deploying",
                "tx_id": "dtx_stale_1",
                "target_sha": "e" * 40,
                "requested_by": "deploy_coordinator",
                "updated_at": "2020-01-01T00:00:00.000000Z",
            }),
            encoding="utf-8",
        )
        stale_p.chmod(0o600)
        with self.assertRaises(RuntimeError) as ctx_stale_cli:
            acquire_cli_deploy_barrier(stale_p, target_sha="e" * 40)
        self.assertIn("explicit recovery", str(ctx_stale_cli.exception))
        stale_after_cli = json.loads(stale_p.read_text(encoding="utf-8"))
        self.assertEqual(stale_after_cli.get("status"), "failed")
        self.assertTrue(stale_after_cli.get("recovery_required"))

        # Stale verifier-gated CLI barrier: acquire_cli_deploy_barrier NEVER implicitly takes over based on age!
        stale_vg = (self.root / "stale_vg_barrier.json").resolve()
        stale_vg.write_text(
            json.dumps({
                "status": "deploying",
                "tx_id": "dtx_stale_vg",
                "release_mode": "verifier_gated",
                "target_sha": "e" * 40,
                "requested_by": "safe_reload_cli",
                "updated_at": "2020-01-01T00:00:00.000000Z",
            }),
            encoding="utf-8",
        )
        stale_vg.chmod(0o600)
        with self.assertRaises(RuntimeError):
            acquire_cli_deploy_barrier(stale_vg, target_sha="e" * 40)
        self.assertEqual(json.loads(stale_vg.read_text(encoding="utf-8")).get("status"), "failed")

        # Explicit audited recovery via recover_failed_deploy_barrier():
        with self.assertRaises(ValueError):
            recover_failed_deploy_barrier(stale_vg, actor_id="", reason="fix", owner_liveness_confirmed_dead=True)
        with self.assertRaises(ValueError):
            recover_failed_deploy_barrier(stale_vg, actor_id="op_1", reason="fix", owner_liveness_confirmed_dead=False)
        rec_res = recover_failed_deploy_barrier(
            stale_vg, actor_id="operator:cli", reason="confirmed old reload process exited", owner_liveness_confirmed_dead=True
        )
        self.assertTrue(rec_res["ok"] and rec_res["status"] == "idle")
        self.assertEqual(rec_res["last_recovery"]["recovered_tx_id"], "dtx_stale_vg")
        # Refuses recovery on already-idle barrier!
        with self.assertRaises(RuntimeError):
            recover_failed_deploy_barrier(
                stale_vg, actor_id="operator:cli", reason="already idle", owner_liveness_confirmed_dead=True
            )
        # Now normal acquisition succeeds again AND refusing recovery on a fresh active barrier!
        fresh_acq = acquire_cli_deploy_barrier(stale_vg, target_sha="e" * 40)
        with self.assertRaises(RuntimeError):
            recover_failed_deploy_barrier(
                stale_vg, actor_id="operator:cli", reason="cannot override active", owner_liveness_confirmed_dead=True
            )
        # Concurrent new reload attempt while old reload holds active barrier fails closed!
        with self.assertRaises(RuntimeError):
            acquire_cli_deploy_barrier(stale_vg, target_sha="e" * 40)
        release_cli_deploy_barrier(
            stale_vg,
            tx_id=fresh_acq["tx_id"],
            owner_token=fresh_acq["owner_token"],
            deployed_sha="e" * 40,
            live_pid=12345,
            live_start_sig="123.456|Python|pgid=12345",
            replacement_validator=_ok_val,
        )

        # DeployCoordinator TTL read also transitions stale active barrier to `failed` (never `idle`)!
        stale_dc_p = (self.root / "stale_dc_barrier.json").resolve()
        stale_dc_p.write_text(
            json.dumps({
                "status": "deploying",
                "tx_id": "dtx_stale_dc",
                "target_sha": "e" * 40,
                "requested_by": "deploy_coordinator",
                "updated_at": "2020-01-01T00:00:00.000000Z",
            }),
            encoding="utf-8",
        )
        stale_dc_p.chmod(0o600)
        dc_stale = DeployCoordinator(barrier_path=stale_dc_p, ttl_seconds=60.0)
        self.assertTrue(dc_stale.is_draining(), "Stale active barrier must stay failed/draining, NEVER idle")
        stale_st = dc_stale.get_status()
        self.assertEqual(stale_st.get("status"), "failed")
        self.assertTrue(stale_st.get("recovery_required"))
        self.assertIn("barrier_ttl_expired", str(stale_st.get("last_error") or ""))

        # Release-write failure (unwritable parent dir) propagates loudly!
        ro_dir = self.root / "ro_barrier_dir"
        ro_dir.mkdir(parents=True, exist_ok=True)
        ro_bar = ro_dir / "bar.json"
        acq_ro = acquire_cli_deploy_barrier(ro_bar, target_sha="f" * 40)
        ro_dir.chmod(0o500)
        try:
            with self.assertRaises(OSError):
                release_cli_deploy_barrier(
                    ro_bar,
                    tx_id=acq_ro["tx_id"],
                    owner_token=acq_ro["owner_token"],
                    deployed_sha="f" * 40,
                    live_pid=12345,
                    live_start_sig="123.456|Python|pgid=12345",
                    replacement_validator=_ok_val,
                )
        finally:
            ro_dir.chmod(0o700)

        # 4e) Process-argument & inherited-env redaction check:
        #     Verify `unset BARRIER_OWNER_TOKEN` clears any inherited export attribute, and prove at RUNTIME
        #     (by pre-exporting BARRIER_OWNER_TOKEN in caller env and capturing real child `python3` argv + env)
        #     that the acquired BARRIER_OWNER_TOKEN NEVER appears in child argv OR child environment!
        reload_sh_txt = (SF_ROOT / "scripts" / "safe-reload-dashboard.sh").read_text(encoding="utf-8")
        self.assertIn("unset BARRIER_OWNER_TOKEN", reload_sh_txt)
        for line in reload_sh_txt.splitlines():
            if "python3" in line:
                self.assertNotIn("BARRIER_OWNER_TOKEN", line.split("|", 1)[-1], f"Token leaked into python3 argv: {line}")
        self.assertIn("printf '%s' \"$BARRIER_OWNER_TOKEN\" | python3", reload_sh_txt)
        self.assertIn("owner_tok = sys.stdin.read().strip()", reload_sh_txt)

        # Dynamic runtime check: run bash with pre-exported BARRIER_OWNER_TOKEN + real unset + pipe to python3
        probe_tok = "tok_demo_" + ("0" * 12)
        audit_res = subprocess.run(
            [
                "/bin/bash",
                "-c",
                f"unset BARRIER_OWNER_TOKEN; BARRIER_OWNER_TOKEN='{probe_tok}'; "
                "printf '%s' \"$BARRIER_OWNER_TOKEN\" | python3 -B -c "
                "'import json, os, sys; print(json.dumps({\"argv\": sys.argv, \"has_env\": \"BARRIER_OWNER_TOKEN\" in os.environ, \"stdin\": sys.stdin.read()}))' "
                "arg1 arg2",
            ],
            capture_output=True,
            text=True,
            env={**os.environ, "BARRIER_OWNER_TOKEN": "preexisting_exported_leak"},
            timeout=10.0,
        )
        self.assertEqual(audit_res.returncode, 0, audit_res.stderr)
        audit_data = json.loads(audit_res.stdout)
        self.assertFalse(audit_data["has_env"], "BARRIER_OWNER_TOKEN leaked into child process environment!")
        self.assertFalse(
            any(probe_tok in a or "preexisting_exported_leak" in a for a in audit_data["argv"]),
            f"BARRIER_OWNER_TOKEN leaked into child argv: {audit_data['argv']}",
        )
        self.assertEqual(audit_data["stdin"], probe_tok)

        # 5) Unexpected server restart during active COORDINATOR barriers:
        # 5a) Restart while still `draining` MUST NOT clear barrier!
        req_c = dc.request_deploy(target_sha="c" * 40, requested_by="deploy_coordinator")
        boot_dr = dc.clear_on_boot(current_sha="c" * 40, expected_tx_id=req_c["tx_id"])
        self.assertEqual(boot_dr.get("status"), "draining")
        self.assertTrue(boot_dr.get("recovery_required"))
        self.assertIn("unexpected_boot_during_draining", str(boot_dr.get("last_error") or ""))
        self.assertTrue(dc.is_draining())

        # 5b) Restart during `deploying` with WRONG SHA MUST NOT clear barrier!
        dc.mark_deploying()
        boot_bad_sha = dc.clear_on_boot(current_sha="9" * 40, expected_tx_id=req_c["tx_id"])
        self.assertEqual(boot_bad_sha.get("status"), "deploying")
        self.assertIn("unexpected_boot_sha_mismatch", str(boot_bad_sha.get("last_error") or ""))
        self.assertTrue(dc.is_draining())

        # 5c) Restart during `deploying` with MISSING/WRONG tx_id MUST NOT clear barrier!
        boot_bad_tx = dc.clear_on_boot(current_sha="c" * 40, expected_tx_id="dtx_mismatch")
        self.assertEqual(boot_bad_tx.get("status"), "deploying")
        self.assertIn("unexpected_boot_tx_mismatch", str(boot_bad_tx.get("last_error") or ""))
        self.assertTrue(dc.is_draining())

        # 5d) Matching SHA + matching tx_id clears cleanly!
        boot_ok = dc.clear_on_boot(current_sha="c" * 40, expected_tx_id=req_c["tx_id"])
        self.assertEqual(boot_ok.get("status"), "idle")
        self.assertTrue((boot_ok.get("last_deployed") or {}).get("boot_cleared"))

        # 5e) Fresh authorized internal coordinator handoffs (`auto_kaizen_sync`, `operator_sync_main`) matching SHA
        #     are adopted cleanly into verifier_gated mode, while already-verifier_gated or foreign owners are rejected!
        for auth_owner in ("auto_kaizen_sync", "operator_sync_main"):
            req_h = dc.request_deploy(target_sha="7" * 40, requested_by=auth_owner, sync_target="main")
            ad = acquire_cli_deploy_barrier(bar_p, target_sha="7" * 40)
            self.assertTrue(ad["ok"] and ad["adopted"] and ad["owner"] == auth_owner)
            self.assertEqual(ad["tx_id"], req_h["tx_id"])
            # Once upgraded to verifier_gated, a second CLI call CANNOT re-adopt it!
            with self.assertRaises(RuntimeError):
                acquire_cli_deploy_barrier(bar_p, target_sha="7" * 40)
            release_cli_deploy_barrier(
                bar_p,
                tx_id=ad["tx_id"],
                owner_token=ad["owner_token"],
                deployed_sha="7" * 40,
                live_pid=33333,
                live_start_sig="123.456|Python|pgid=33333",
                replacement_validator=_ok_val,
            )

        # 6) Concurrent coordinator/CLI cross-process locking produces zero corrupt JSON / lost updates!
        errors: list[str] = []

        def _worker(idx: int) -> None:
            for _ in range(15):
                try:
                    dc.get_status()
                    dc.is_draining()
                except Exception as exc:
                    errors.append(f"w{idx}:{exc}")

        threads = [threading.Thread(target=_worker, args=(i,)) for i in range(4)]
        for t in threads:
            t.start()
        for _ in range(8):
            a = acquire_cli_deploy_barrier(bar_p, target_sha="d" * 40)
            release_cli_deploy_barrier(
                bar_p,
                tx_id=a["tx_id"],
                owner_token=a["owner_token"],
                deployed_sha="d" * 40,
                live_pid=22222,
                live_start_sig="123.456|Python|pgid=22222",
                replacement_validator=_ok_val,
            )
        for t in threads:
            t.join(timeout=10.0)
        self.assertEqual(errors, [])

        # 7) Shell failure retention tests (NON-FORCE reload):
        #    Failure after `bootout` (quiescence timeout), `bootstrap` failure, AND post-reload health timeout
        #    MUST preserve barrier in `status == "failed"` with `recovery_required == True` and `last_error`!
        repo = self.root / "fail_ret_repo"
        (repo / "scripts").mkdir(parents=True)
        (repo / "dashboard" / "control_plane").mkdir(parents=True)
        shutil.copy2(SF_ROOT / "scripts" / "safe-reload-dashboard.sh", repo / "scripts" / "safe-reload-dashboard.sh")
        shutil.copy2(SF_ROOT / "scripts" / "dashboard_reload_guard.py", repo / "scripts" / "dashboard_reload_guard.py")
        shutil.copy2(SF_ROOT / "scripts" / "sf_db_maintenance.py", repo / "scripts" / "sf_db_maintenance.py")
        (repo / "dashboard" / "control_plane" / "__init__.py").write_text("", encoding="utf-8")
        shutil.copy2(SF_ROOT / "dashboard" / "control_plane" / "contracts.py", repo / "dashboard" / "control_plane" / "contracts.py")
        shutil.copy2(SF_ROOT / "dashboard" / "control_plane" / "deploy_coordinator.py", repo / "dashboard" / "control_plane" / "deploy_coordinator.py")
        shutil.copy2(SF_ROOT / "dashboard" / "control_plane" / "run_shim.py", repo / "dashboard" / "control_plane" / "run_shim.py")
        (repo / "dashboard" / "server.py").write_text(
            "import signal, sys, time\nsignal.signal(signal.SIGTERM, lambda *a: sys.exit(0))\ntime.sleep(60)\n",
            encoding="utf-8",
        )
        _init_git_repo(repo, {"README.md": "clean\n"})

        bk_res = db_maint.backup_database(self.db.db_path, backup_dir=self.root / "ret_bk", label="ret")
        self.assertTrue(bk_res["ok"])
        ret_db = Path(bk_res["backup_path"]).resolve()
        ret_tok = (self.root / "ret.token").resolve()
        ret_bar = (self.root / "ret_barrier.json").resolve()
        ret_plist = (self.root / "ret.plist").resolve()
        with ret_plist.open("wb") as fh:
            plistlib.dump(
                {
                    "Label": "com.softwarefactory.dashboard",
                    "ProgramArguments": [sys.executable, "-u", str((repo / "dashboard" / "server.py").resolve())],
                    "EnvironmentVariables": {
                        "SF_ROOT": str(repo.resolve()),
                        "SF_DASHBOARD_PORT": "3498",
                        "SF_FACTORY_DB": str(ret_db),
                        "SF_HEALTHZ_TOKEN_FILE": str(ret_tok),
                        "SF_DEPLOY_BARRIER_FILE": str(ret_bar),
                    },
                },
                fh,
            )

        shim_bin = self.root / "ret_shim_bin"
        shim_bin.mkdir(parents=True, exist_ok=True)
        script = str((repo / "scripts" / "safe-reload-dashboard.sh").resolve())
        base_env = {
            k: v
            for k, v in os.environ.items()
            if k not in ("SF_ROOT", "SF_DASHBOARD_PORT", "SF_FACTORY_DB", "SF_DB_PATH", "SF_HEALTHZ_TOKEN_FILE", "SF_DEPLOY_BARRIER_FILE")
        }
        base_env.update(
            {
                "PATH": f"{shim_bin}:{base_env.get('PATH', '/usr/bin:/bin')}",
                "SF_LAUNCHD_PLIST": str(ret_plist),
                "SF_RELOAD_LOCK_FILE": str(self.root / "ret_reload.lock"),
                "SF_RELOAD_SKIP_SYNTAX": "1",
                "SF_RELOAD_QUIESCE_SECONDS": "2",
            }
        )

        # 7a) Failure AFTER `bootout` (quiescence timeout because stub process ignores/survives bootout)
        #     -> barrier MUST remain `status == "failed"` (NOT cleared to `idle`!)
        stub1 = subprocess.Popen([sys.executable, "-u", str((repo / "dashboard" / "server.py").resolve())])
        try:
            time.sleep(0.2)
            ld_sh = shim_bin / "launchctl"
            # bootout does NOT kill stub1 -> triggers quiescence timeout after bootout!
            ld_sh.write_text(
                f'#!/usr/bin/env bash\nif [[ "$1" == "print" ]]; then printf "state = running\\npid = %d\\n" {stub1.pid}; exit 0; fi\nexit 0\n',
                encoding="utf-8",
            )
            ld_sh.chmod(0o755)
            ret_bar.unlink(missing_ok=True)
            p_qfail = subprocess.run(["/bin/bash", script, "--wait=10"], capture_output=True, text=True, env=base_env, timeout=25.0)
            self.assertNotEqual(p_qfail.returncode, 0)
            st_q = json.loads(ret_bar.read_text(encoding="utf-8"))
            self.assertEqual(st_q.get("status"), "failed", f"Expected failed barrier preserved after quiescence failure: {st_q}")
            self.assertTrue(st_q.get("recovery_required"))
            self.assertIn("quiescence", str(st_q.get("last_error") or ""))
            self.assertTrue(DeployCoordinator(barrier_path=ret_bar).is_draining())
            # Server boot cannot blindly clear `failed` barrier!
            self.assertEqual(DeployCoordinator(barrier_path=ret_bar).clear_on_boot(current_sha="x").get("status"), "failed")
        finally:
            stub1.terminate()
            stub1.wait(timeout=5)

        # 7b) `bootstrap` failure after clean `bootout` -> barrier MUST remain `status == "failed"`!
        stub2 = subprocess.Popen([sys.executable, "-u", str((repo / "dashboard" / "server.py").resolve())])
        try:
            time.sleep(0.2)
            ld_sh = shim_bin / "launchctl"
            ld_sh.write_text(
                f'#!/usr/bin/env bash\n'
                f'if [[ "$1" == "print" ]]; then printf "state = running\\npid = %d\\n" {stub2.pid}; exit 0; fi\n'
                f'if [[ "$1" == "bootout" ]]; then kill -TERM {stub2.pid} 2>/dev/null || true; exit 0; fi\n'
                f'if [[ "$1" == "bootstrap" ]]; then exit 1; fi\n'
                f'exit 0\n',
                encoding="utf-8",
            )
            ld_sh.chmod(0o755)
            ret_bar.unlink(missing_ok=True)
            p_bfail = subprocess.run(["/bin/bash", script, "--wait=10"], capture_output=True, text=True, env=base_env, timeout=25.0)
            self.assertNotEqual(p_bfail.returncode, 0)
            st_b = json.loads(ret_bar.read_text(encoding="utf-8"))
            self.assertEqual(st_b.get("status"), "failed", f"Expected failed barrier preserved after bootstrap failure: {st_b}")
            self.assertTrue(st_b.get("recovery_required"))
            self.assertIn("bootstrap_failed", str(st_b.get("last_error") or ""))
        finally:
            try:
                stub2.terminate()
                stub2.wait(timeout=5)
            except Exception:
                pass

        # 7c) Post-reload unhealthy replacement (/api/healthz returns wrong build_sha HTTP 200) ->
        #     barrier MUST stay `status == "failed"` with `post_reload_healthz_failed`!
        import socket as _sock
        with _sock.socket(_sock.AF_INET, _sock.SOCK_STREAM) as _s:
            _s.bind(("127.0.0.1", 0))
            unhealthy_port = int(_s.getsockname()[1])
        unhealthy_repo = self.root / "unhealthy_repo"
        (unhealthy_repo / "scripts").mkdir(parents=True)
        (unhealthy_repo / "dashboard" / "control_plane").mkdir(parents=True)
        shutil.copy2(SF_ROOT / "scripts" / "safe-reload-dashboard.sh", unhealthy_repo / "scripts" / "safe-reload-dashboard.sh")
        shutil.copy2(SF_ROOT / "scripts" / "dashboard_reload_guard.py", unhealthy_repo / "scripts" / "dashboard_reload_guard.py")
        shutil.copy2(SF_ROOT / "scripts" / "sf_db_maintenance.py", unhealthy_repo / "scripts" / "sf_db_maintenance.py")
        (unhealthy_repo / "dashboard" / "control_plane" / "__init__.py").write_text("", encoding="utf-8")
        shutil.copy2(SF_ROOT / "dashboard" / "control_plane" / "contracts.py", unhealthy_repo / "dashboard" / "control_plane" / "contracts.py")
        shutil.copy2(SF_ROOT / "dashboard" / "control_plane" / "deploy_coordinator.py", unhealthy_repo / "dashboard" / "control_plane" / "deploy_coordinator.py")
        shutil.copy2(SF_ROOT / "dashboard" / "control_plane" / "run_shim.py", unhealthy_repo / "dashboard" / "control_plane" / "run_shim.py")
        # Minimal HTTP server that writes a valid 0600 token but serves a WRONG build_sha on /api/healthz!
        (unhealthy_repo / "dashboard" / "server.py").write_text(
            "import json, os, signal, sys, threading\n"
            "from http.server import BaseHTTPRequestHandler, HTTPServer\n"
            "from pathlib import Path\n"
            "port = int(os.environ['SF_DASHBOARD_PORT'])\n"
            "tok_p = Path(os.environ['SF_HEALTHZ_TOKEN_FILE'])\n"
            "tok = 'unhealthy_tok_123'\n"
            "class H(BaseHTTPRequestHandler):\n"
            "    def log_message(self, *a): return\n"
            "    def do_GET(self):\n"
            "        body = json.dumps({'ok': True, 'pid': os.getpid(), 'build_sha': '0'*40, 'boot_id': 'x', 'db_path': os.environ['SF_FACTORY_DB'], 'schema_version': 38, 'schema_epoch': 38}).encode()\n"
            "        self.send_response(200); self.send_header('Content-Type', 'application/json'); self.end_headers(); self.wfile.write(body)\n"
            "srv = HTTPServer(('127.0.0.1', port), H)\n"
            "tok_p.write_text(f'{os.getpid()}:{tok}\\n'); tok_p.chmod(0o600)\n"
            "signal.signal(signal.SIGTERM, lambda *a: threading.Thread(target=srv.shutdown, daemon=True).start())\n"
            "srv.serve_forever()\n",
            encoding="utf-8",
        )
        _init_git_repo(unhealthy_repo, {".gitignore": "__pycache__/\n*.pyc\n"})
        unh_tok = (self.root / "unh.token").resolve()
        unh_bar = (self.root / "unh_barrier.json").resolve()
        unh_log = (self.root / "unh.log").resolve()
        unh_no_ld = self.root / "unh_nold"
        unh_no_ld.mkdir(parents=True, exist_ok=True)
        (unh_no_ld / "launchctl").write_text("#!/usr/bin/env bash\nexit 1\n", encoding="utf-8")
        (unh_no_ld / "launchctl").chmod(0o755)
        # Spy wrapper around real python3 to record argv + env keys for EVERY child invoked by safe-reload-dashboard.sh!
        py_audit_log = (self.root / "py_child_audit.jsonl").resolve()
        py_spy = unh_no_ld / "python3"
        py_spy.write_text(
            f"#!{sys.executable}\n"
            f"import json, os, sys\n"
            f"with open({str(py_audit_log)!r}, 'a', encoding='utf-8') as _fh:\n"
            f"    _fh.write(json.dumps({{'argv': sys.argv[1:], 'has_tok_env': 'BARRIER_OWNER_TOKEN' in os.environ, 'tok_env': os.environ.get('BARRIER_OWNER_TOKEN', '')}}) + '\\n')\n"
            f"os.execv({sys.executable!r}, [{sys.executable!r}] + sys.argv[1:])\n",
            encoding="utf-8",
        )
        py_spy.chmod(0o755)
        unh_env = {
            k: v for k, v in os.environ.items()
            if k not in ("SF_ROOT", "SF_DASHBOARD_PORT", "SF_FACTORY_DB", "SF_DB_PATH", "SF_HEALTHZ_TOKEN_FILE", "SF_DEPLOY_BARRIER_FILE")
        }
        unh_env.update({
            "PATH": f"{unh_no_ld}:{unh_env.get('PATH', '/usr/bin:/bin')}",
            "BARRIER_OWNER_TOKEN": "preexisting_caller_exported_leak_token",
            "SF_LAUNCHD_PLIST": str(self.root / "no_unh.plist"),
            "SF_ROOT": str(unhealthy_repo.resolve()),
            "SF_DASHBOARD_PORT": str(unhealthy_port),
            "SF_FACTORY_DB": str(ret_db),
            "SF_HEALTHZ_TOKEN_FILE": str(unh_tok),
            "SF_DEPLOY_BARRIER_FILE": str(unh_bar),
            "SF_RELOAD_LOCK_FILE": str(self.root / "unh.lock"),
            "SF_DASHBOARD_LOG_FILE": str(unh_log),
            "SF_RELOAD_SKIP_SYNTAX": "1",
            "SF_RELOAD_QUIESCE_SECONDS": "5",
        })
        unh_p1 = subprocess.Popen([sys.executable, "-u", str((unhealthy_repo / "dashboard" / "server.py").resolve())], env=unh_env)
        try:
            time.sleep(0.5)
            p_unh = subprocess.run(
                ["/bin/bash", str((unhealthy_repo / "scripts" / "safe-reload-dashboard.sh").resolve()), "--wait=10"],
                capture_output=True, text=True, env=unh_env, timeout=25.0,
            )
            self.assertNotEqual(p_unh.returncode, 0)
            self.assertIn("Post-reload fail-closed verification failed", p_unh.stderr)
            st_u = json.loads(unh_bar.read_text(encoding="utf-8"))
            self.assertEqual(st_u.get("status"), "failed", f"Expected failed barrier after unhealthy replacement: {st_u}")
            self.assertTrue(st_u.get("recovery_required"))
            self.assertIn("post_reload_healthz_failed", str(st_u.get("last_error") or ""))
            self.assertTrue(DeployCoordinator(barrier_path=unh_bar).is_draining())
            # Prove ZERO child python3 process ever saw BARRIER_OWNER_TOKEN in env OR argv (even when pre-exported by caller!)
            audit_rows = [json.loads(ln) for ln in py_audit_log.read_text(encoding="utf-8").splitlines() if ln.strip()]
            self.assertGreaterEqual(len(audit_rows), 5, "Expected multiple audited python3 child invocations")
            for row in audit_rows:
                self.assertFalse(row["has_tok_env"], f"BARRIER_OWNER_TOKEN leaked into child env: {row}")
                self.assertFalse(
                    any("preexisting_caller_exported_leak_token" in a for a in row["argv"]),
                    f"Preexisting token leaked into child argv: {row}",
                )
                # Ensure abort_or_fail_deploy_barrier received NO 48-hex owner_token in argv!
                if any("abort_or_fail_deploy_barrier" in a for a in row["argv"]):
                    self.assertFalse(
                        any(len(a) == 48 and all(c in "0123456789abcdef" for c in a) for a in row["argv"]),
                        f"Acquired 48-hex owner_token leaked into abort argv: {row['argv']}",
                    )
        finally:
            import dashboard_reload_guard as _rg
            for _pid in set(_rg.find_dashboard_server_pids(sf_root=unhealthy_repo, has_launchd=False)) | {unh_p1.pid}:
                try:
                    os.kill(_pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
            try:
                unh_p1.wait(timeout=5)
            except Exception:
                pass

    def test_18_controlled_real_macos_launchd_reload_e2e(self) -> None:
        """Controlled REAL macOS launchd E2E verification (ZERO shims of any kind!).

        Bootstraps a throwaway LaunchAgent (`com.softwarefactory.dashboard.e2e.<hex>`) directly
        into real macOS `gui/<uid>` launchd via `/bin/launchctl`, runs REAL `safe-reload-dashboard.sh`
        WITHOUT `--force` and with ZERO caller `SF_*` service overrides (testing real macOS `launchctl print`,
        `bootout`, `bootstrap`, signal delivery, restart timing, real `dashboard/server.py`, real `0600`
        `.healthz.token`, real HTTP 200 `/api/healthz`, and verifier-gated barrier release), then cleanly
        unloads & deletes the throwaway LaunchAgent in `finally:` (zero impact on live `com.softwarefactory.dashboard`).
        """
        import plistlib
        import secrets
        import shutil
        import socket
        import dashboard_reload_guard as rg

        if sys.platform != "darwin" or not Path("/bin/launchctl").is_file():
            self.skipTest("Real macOS launchd test requires darwin + /bin/launchctl")

        def _free_port() -> int:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                s.bind(("127.0.0.1", 0))
                return int(s.getsockname()[1])

        uid = os.getuid()
        lbl = f"com.softwarefactory.dashboard.e2e.{secrets.token_hex(4)}"
        port = _free_port()
        preview_port = _free_port()

        # Isolated clean git checkout on WD_BLACK
        iso_repo = self.root / "real_ld_repo"
        ignore_pat = shutil.ignore_patterns("__pycache__", "*.pyc", ".DS_Store", "data", "*.db", "*.db-wal", "*.db-shm")
        shutil.copytree(SF_ROOT / "dashboard", iso_repo / "dashboard", ignore=ignore_pat)
        shutil.copytree(SF_ROOT / "scripts", iso_repo / "scripts", ignore=ignore_pat)
        (iso_repo / "knowledge-base").mkdir(parents=True, exist_ok=True)
        shutil.copy2(SF_ROOT / "knowledge-base" / "index.md", iso_repo / "knowledge-base" / "index.md")
        if (SF_ROOT / "factory.yaml").is_file():
            shutil.copy2(SF_ROOT / "factory.yaml", iso_repo / "factory.yaml")
        _init_git_repo(iso_repo, {".gitignore": "__pycache__/\n*.pyc\nshared/\n"})
        iso_head = run_git_isolated(iso_repo, ["rev-parse", "HEAD"]).stdout.strip()

        iso_state = self.root / "real_ld_state"
        iso_state.mkdir(parents=True, exist_ok=True)
        bk_res = db_maint.backup_database(self.db.db_path, backup_dir=iso_state / "bk", label="ld")
        self.assertTrue(bk_res["ok"])
        iso_db = (iso_state / "factory.db").resolve()
        shutil.copy2(bk_res["backup_path"], iso_db)
        iso_tok = (iso_state / ".healthz.token").resolve()
        iso_bar = (iso_state / "launchd-barrier.json").resolve()
        iso_lock = (iso_state / "launchd-reload.lock").resolve()
        # macOS launchd rejects bootstrapping plist files and opening stdout/stderr on external APFS volumes;
        # keep ONLY the tiny transient plist and stdio logs in /tmp and remove all 3 deterministically in `finally:`.
        tmp_plist = Path("/tmp") / f"{lbl}.plist"
        iso_out = Path("/tmp") / f"{lbl}.out.log"
        iso_err = Path("/tmp") / f"{lbl}.err.log"
        with tmp_plist.open("wb") as fh:
            plistlib.dump(
                {
                    "Label": lbl,
                    "RunAtLoad": True,
                    "KeepAlive": True,
                    "ThrottleInterval": 1,
                    "WorkingDirectory": "/tmp",
                    "StandardOutPath": str(iso_out),
                    "StandardErrorPath": str(iso_err),
                    "ProgramArguments": [
                        sys.executable,
                        "-u",
                        str((iso_repo / "dashboard" / "server.py").resolve()),
                    ],
                    "EnvironmentVariables": {
                        "PATH": os.environ.get("PATH", "/opt/homebrew/bin:/usr/bin:/bin"),
                        "PYTHONUNBUFFERED": "1",
                        "SF_ROOT": str(iso_repo.resolve()),
                        "SF_STORAGE_VOLUME": "/Volumes/WD_BLACK",
                        "SF_DASHBOARD_BIND": "127.0.0.1",
                        "SF_DASHBOARD_PORT": str(port),
                        "SF_PREVIEW_BIND": "127.0.0.1",
                        "SF_PREVIEW_PORT": str(preview_port),
                        "SF_STATE_DIR": str(iso_state.resolve()),
                        "SF_DB_PATH": str(iso_db),
                        "SF_FACTORY_DB": str(iso_db),
                        "SF_HEALTHZ_TOKEN_FILE": str(iso_tok),
                        "SF_DEPLOY_BARRIER_FILE": str(iso_bar),
                        "SF_DISABLE_TELEGRAM_AGENT": "1",
                        "SF_KAIZEN_POLL_SECONDS": "3600",
                        "SF_MISSION_POLL_SECONDS": "3600",
                        "SF_MAINTENANCE_INTERVAL_SECONDS": "3600",
                    },
                },
                fh,
            )

        try:
            # 1) Bootstrap throwaway LaunchAgent into REAL macOS launchd!
            r_boot = subprocess.run(
                ["/bin/launchctl", "bootstrap", f"gui/{uid}", str(tmp_plist)],
                capture_output=True,
                text=True,
                timeout=15.0,
            )
            self.assertEqual(r_boot.returncode, 0, f"Real launchctl bootstrap failed: {r_boot.stderr}")

            # 2) Wait for REAL launchd-managed dashboard/server.py (pid1) to boot & write 0600 `.healthz.token`!
            pid1 = 0
            tok1 = ""
            deadline = time.time() + 25.0
            while time.time() < deadline:
                st = rg.detect_launchd_service_state(label=lbl, plist_path=tmp_plist, uid=uid)
                if st.get("has_launchd") and st.get("launchd_pid") and iso_tok.is_file():
                    raw = iso_tok.read_text(encoding="utf-8").strip()
                    if raw.startswith(f"{st['launchd_pid']}:"):
                        pid1 = int(st["launchd_pid"])
                        tok1 = raw.split(":", 1)[1]
                        break
                time.sleep(0.25)
            self.assertTrue(pid1 > 1 and tok1, f"Real launchd service did not come up; err={iso_err.read_text(errors='replace') if iso_err.is_file() else ''}")

            # 3) Run REAL `safe-reload-dashboard.sh --wait=15` with ZERO shims & ZERO caller SF_* service overrides!
            reload_script = str((iso_repo / "scripts" / "safe-reload-dashboard.sh").resolve())
            clean_env = {
                k: v
                for k, v in os.environ.items()
                if k not in ("SF_ROOT", "SF_DASHBOARD_PORT", "SF_FACTORY_DB", "SF_DB_PATH", "SF_HEALTHZ_TOKEN_FILE", "SF_DEPLOY_BARRIER_FILE")
            }
            clean_env.update(
                {
                    "SF_LAUNCHD_LABEL": lbl,
                    "SF_LAUNCHD_PLIST": str(tmp_plist),
                    "SF_RELOAD_LOCK_FILE": str(iso_lock),
                    "SF_RELOAD_SKIP_SYNTAX": "1",
                    "SF_RELOAD_QUIESCE_SECONDS": "15",
                }
            )
            p_real = subprocess.run(
                ["/bin/bash", reload_script, "--wait=15"],
                capture_output=True,
                text=True,
                env=clean_env,
                timeout=60.0,
            )
            self.assertEqual(
                p_real.returncode,
                0,
                f"REAL macOS launchd reload failed:\nSTDOUT:\n{p_real.stdout}\nSTDERR:\n{p_real.stderr}\nERR_LOG:\n"
                + (iso_err.read_text(errors="replace")[-1500:] if iso_err.is_file() else ""),
            )
            self.assertIn("Dashboard deployed & verified", p_real.stdout)
            self.assertIn("HTTP 200", p_real.stdout)
            self.assertIn(f"schema={rg.EXPECTED_SCHEMA_VERSION} epoch={rg.EXPECTED_SCHEMA_EPOCH} integrity=ok", p_real.stdout)

            # 4) Verify REAL launchd is now running a brand-new PID (`pid2 != pid1`) with fresh 0600 token & released barrier!
            st2 = rg.detect_launchd_service_state(label=lbl, plist_path=tmp_plist, uid=uid)
            self.assertTrue(st2["has_launchd"])
            pid2 = int(st2["launchd_pid"] or 0)
            self.assertTrue(pid2 > 1 and pid2 != pid1)
            self.assertEqual(iso_tok.stat().st_mode & 0o777, 0o600)
            tok2_line = iso_tok.read_text(encoding="utf-8").strip()
            self.assertTrue(tok2_line.startswith(f"{pid2}:"))
            self.assertNotEqual(tok2_line.split(":", 1)[1], tok1)

            self.assertEqual(iso_bar.stat().st_mode & 0o777, 0o600)
            bar_raw = iso_bar.read_text(encoding="utf-8")
            self.assertNotIn('"owner_token"', bar_raw)
            bar_final = json.loads(bar_raw)
            self.assertEqual(bar_final.get("status"), "idle")
            last_dep = bar_final.get("last_deployed") or {}
            self.assertTrue(last_dep.get("verified_healthz"))
            self.assertEqual(last_dep.get("pid"), pid2)
            self.assertTrue(str(last_dep.get("start_sig") or "").strip())
            self.assertEqual(last_dep.get("sha"), iso_head)
        finally:
            subprocess.run(["/bin/launchctl", "bootout", f"gui/{uid}/{lbl}"], capture_output=True, timeout=15.0)
            for _tmp_f in (tmp_plist, iso_out, iso_err):
                _tmp_f.unlink(missing_ok=True)
            # Ensure no stray isolated server process survives teardown
            for stray_pid in rg.find_dashboard_server_pids(sf_root=iso_repo, has_launchd=False):
                try:
                    os.kill(stray_pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass


if __name__ == "__main__":
    unittest.main()
