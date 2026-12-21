#!/usr/bin/env python3
"""Comprehensive tests for KnowledgeBaseIndex, ContextCompiler KB Injection,
Incremental Aggregate-Only Antigravity Session Miner, and 0-Token Pattern Proposal Scanner.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SF_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SF_ROOT / "dashboard"))

from control_plane.antigravity_miner import list_knowledge_patterns, mine_antigravity_sessions
from control_plane.context_compiler import ContextCompiler
from control_plane.db import ControlPlaneDB
from control_plane.knowledge_engine import KnowledgeBaseIndex, scan_project_pattern_proposals
from control_plane.storage_guard import StorageGuard, StorageGuardConfig


class TestKnowledgeAndAntigravityMiner(unittest.TestCase):
    def setUp(self) -> None:
        base = Path("/Volumes/WD_BLACK/System/Temp")
        base.mkdir(parents=True, exist_ok=True)
        self._td = tempfile.TemporaryDirectory(dir=base, prefix="sf_kb_test_")
        self.root = Path(self._td.name).resolve()
        self.sf_root = self.root / "sf"
        self.sf_root.mkdir()
        self.kb_root = self.sf_root / "knowledge-base"
        (self.kb_root / "patterns" / "github-blueprints").mkdir(parents=True)
        (self.kb_root / "lessons-learned").mkdir(parents=True)
        (self.kb_root / "tech-radar").mkdir(parents=True)
        (self.kb_root / "postmortems").mkdir(parents=True)

        (self.kb_root / "patterns" / "antigravity-session-patterns.md").write_text(
            "# Antigravity Patterns\n- P03 missing fallback chains\n- P05 chrome lifecycle\n- P08 silent data drops\n",
            encoding="utf-8",
        )
        (self.kb_root / "patterns" / "github-blueprints" / "nested-blueprint.md").write_text(
            "# Nested Blueprint\nBlueprint for fast routing and latency reduction.\n",
            encoding="utf-8",
        )
        # Sensitive file inside KB must be blocked
        (self.kb_root / "patterns" / ".env.md").write_text("# Secret\nAPI_KEY=123456\n", encoding="utf-8")
        # Symlink escaping KB must be rejected
        outside_md = self.root / "outside.md"
        outside_md.write_text("# Outside Secret Doc\nShould never be indexed!\n", encoding="utf-8")
        os.symlink(outside_md, self.kb_root / "patterns" / "escape_link.md")

        self.state_dir = self.root / "state"
        self.cfg = StorageGuardConfig(
            volume_root=Path("/Volumes/WD_BLACK"),
            state_dir=self.state_dir,
            worktrees_dir=self.root / "worktrees",
        )
        self.guard = StorageGuard(self.cfg)
        self.db = ControlPlaneDB(self.guard, db_path=self.state_dir / "factory.db")
        self.db.initialize()

    def tearDown(self) -> None:
        self._td.cleanup()

    def test_01_recursive_kb_scan_rejects_symlinks_and_computes_deterministic_version(self) -> None:
        idx = KnowledgeBaseIndex(self.sf_root, self.db)
        payload = idx.scan_dashboard_payload()
        pat_files = [d["file"] for d in payload["patterns"]]
        self.assertIn("antigravity-session-patterns.md", pat_files)
        self.assertIn("github-blueprints/nested-blueprint.md", pat_files)
        self.assertNotIn("escape_link.md", pat_files)
        self.assertNotIn(".env.md", pat_files)
        ver1 = payload["kb_index_version"]
        self.assertEqual(len(ver1), 16)

        # Updating a doc changes kb_index_version deterministically
        (self.kb_root / "patterns" / "github-blueprints" / "nested-blueprint.md").write_text(
            "# Nested Blueprint v2\nUpdated content.\n",
            encoding="utf-8",
        )
        ver2 = idx.scan_dashboard_payload()["kb_index_version"]
        self.assertNotEqual(ver1, ver2)

    def test_02_context_compiler_kb_injection_untrusted_framing_and_budget(self) -> None:
        idx = KnowledgeBaseIndex(self.sf_root, self.db)
        compiler = ContextCompiler(knowledge_brief_provider=idx.build_knowledge_brief)
        proj = self.root / "sample_proj"
        proj.mkdir()
        (proj / "app.py").write_text("def run():\n    return 'ok'\n", encoding="utf-8")

        res = compiler.compile_context(
            project_dir=proj,
            project_slug="onlydict",
            token_budget=3000,
            custom_instructions="Please add fallback timeout for API calls without breaking existing tests.",
            pinned_files=["app.py"],
            resource_query="fallback chrome latency",
            resource_surface="director",
        )
        ctx = res["prompt_context"]
        self.assertIn("[CURATED_KB_REFERENCE", ctx)
        self.assertIn("ADVISORY ONLY", ctx)
        self.assertIn("Operator Instructions", ctx)
        self.assertIn("app.py", ctx)
        self.assertTrue(res["kb_index_version"])
        kb_refs = [r for r in res["injected_context_refs"] if r.get("kind") == "knowledge_base_doc"]
        self.assertGreaterEqual(len(kb_refs), 1)
        self.assertLessEqual(len(kb_refs), 2)

        # Verify retrieval telemetry persisted
        with self.db.connection() as c:
            cnt = int(c.execute("SELECT COUNT(*) FROM knowledge_retrievals").fetchone()[0])
        self.assertGreaterEqual(cnt, 1)

        # Verify SF_KB_CONTEXT_INJECTION=0 disables cleanly
        with mock.patch.dict(os.environ, {"SF_KB_CONTEXT_INJECTION": "0"}):
            res_off = compiler.compile_context(
                project_dir=proj,
                project_slug="onlydict",
                token_budget=3000,
                custom_instructions="Test disabled KB",
                resource_query="fallback",
            )
            self.assertNotIn("[CURATED_KB_REFERENCE", res_off["prompt_context"])

    def test_03_antigravity_miner_incremental_cursor_partial_line_rotation_and_zero_raw_text(self) -> None:
        agy_root = self.root / "agy_app_data"
        conv_human = agy_root / "brain" / "conv-human-1" / ".system_generated" / "logs"
        conv_human.mkdir(parents=True)
        t_human = conv_human / "transcript.jsonl"
        fake_tok = "sk" + "-" + ("canarytok9" * 3)
        secret_prompt = f"Fix onlydict fallback 429 and chrome crash with token {fake_tok}"
        # Write 1 complete line + 1 partial trailing line (no newline yet)
        line1 = json.dumps({"role": "user", "content": secret_prompt}) + "\n"
        partial = json.dumps({"role": "user", "content": "feedcontrolbot silent drop missing subtitle"})[:-5]
        t_human.write_text(line1 + partial, encoding="utf-8")

        # Also add an automated sf-worktrees session -> MUST be skipped
        conv_auto = agy_root / "brain" / "conv-auto-1" / ".system_generated" / "logs"
        conv_auto.mkdir(parents=True)
        (conv_auto / "transcript.jsonl").write_text(
            json.dumps({"role": "user", "content": "Running autonomous Kaizen cycle in sf-worktrees fallback 429"}) + "\n",
            encoding="utf-8",
        )

        # Pass 1: reads line1, leaves partial line unread
        r1 = mine_antigravity_sessions(self.db, app_data_dir=agy_root)
        self.assertTrue(r1["ok"])
        self.assertEqual(r1["files_scanned"], 2)
        self.assertEqual(r1["automated_skipped"], 1)
        pats1 = {p["pattern_id"]: p for p in list_knowledge_patterns(self.db)}
        self.assertEqual(pats1["P03_missing_fallback_chains"]["frequency"], 1)
        self.assertEqual(pats1["P05_chrome_cdp_lifecycle"]["frequency"], 1)
        self.assertEqual(pats1["P08_silent_partial_data_drops"]["frequency"], 0)
        self.assertIn("onlydict", pats1["P03_missing_fallback_chains"]["affected_projects"])

        # ZERO raw user text or secret token in SQLite!
        with self.db.connection() as c:
            dump = json.dumps([dict(r) for r in c.execute("SELECT * FROM knowledge_patterns").fetchall()])
            dump += json.dumps([dict(r) for r in c.execute("SELECT * FROM knowledge_session_cursors").fetchall()])
        self.assertNotIn(fake_tok, dump)
        self.assertNotIn(secret_prompt, dump)

        # Pass 2: complete the trailing line -> incremental cursor picks up ONLY the newly completed line
        with t_human.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"role": "user", "content": "feedcontrolbot silent drop missing subtitle"})[-5:] + "\n")
        r2 = mine_antigravity_sessions(self.db, app_data_dir=agy_root)
        self.assertEqual(r2["files_scanned"], 1)
        pats2 = {p["pattern_id"]: p for p in list_knowledge_patterns(self.db)}
        self.assertEqual(pats2["P08_silent_partial_data_drops"]["frequency"], 1)
        self.assertEqual(pats2["P03_missing_fallback_chains"]["frequency"], 1)

        # Pass 3: no changes -> 0 files scanned
        r3 = mine_antigravity_sessions(self.db, app_data_dir=agy_root)
        self.assertEqual(r3["files_scanned"], 0)

        # Pass 4: truncate/rewrite file -> cursor resets cleanly
        t_human.write_text(json.dumps({"role": "user", "content": "onlydict lag typing ime"}) + "\n", encoding="utf-8")
        r4 = mine_antigravity_sessions(self.db, app_data_dir=agy_root)
        self.assertEqual(r4["cursor_resets"], 1)
        pats4 = {p["pattern_id"]: p for p in list_knowledge_patterns(self.db)}
        self.assertGreaterEqual(pats4["P04_interaction_latency"]["frequency"], 1)

    def test_04_zero_token_pattern_proposal_scanner(self) -> None:
        proj = self.root / "scan_target"
        (proj / "src").mkdir(parents=True)
        (proj / "src" / "api.py").write_text(
            "import requests\ndef call_api(url):\n    return requests.post('https://api.example.com/v1', json={})\n",
            encoding="utf-8",
        )
        (proj / "src" / "batch.py").write_text(
            "def process_batch(items):\n    for x in items:\n        try:\n            do(x)\n        except Exception:\n            pass\n",
            encoding="utf-8",
        )
        (proj / "src" / "browser.py").write_text(
            "def open_it(pw):\n    return pw.chromium.launch(headless=False)\n",
            encoding="utf-8",
        )
        (proj / "src" / "cfg.ts").write_text(
            "export const BASE = 'https://trade.mexxai.com/api';\n",
            encoding="utf-8",
        )
        props = scan_project_pattern_proposals("onlydict", proj, max_proposals=5)
        cats = {p["category"] for p in props}
        self.assertIn("pattern_missing_fallback", cats)
        self.assertIn("pattern_silent_drop", cats)
        self.assertIn("pattern_chrome_lifecycle", cats)
        self.assertIn("cross_project_pattern_adoption", cats)
        for p in props:
            self.assertEqual(p["governance_tier"], "proposal")
            self.assertTrue(p["target_paths"])
            self.assertTrue(p["acceptance_check"])

    def test_05_kb_no_abs_path_no_raw_preview_secret_md_blocked_toctou_nofollow_and_auth(self) -> None:
        from routes.projects import handle_projects_get

        # 1) Ordinary Markdown filenames containing long, short (>=8 char), or project-specific (Telegram bot) secrets
        #    MUST be excluded from BOTH `/api/knowledge` AND ContextCompiler briefs!
        fake_secret = "sk" + "-" + ("LiveCanarySecretToken9876543210")
        short_pw = "pass" + "word=short9988"
        tg_bot_tok = "123456789" + ":" + "AA" + ("FakeBotTokenPayload1234567890abcd")
        (self.kb_root / "patterns" / "ordinary-notes.md").write_text(
            f"# Ordinary Pattern Notes\nFallback retry note with leaked key {fake_secret}\n",
            encoding="utf-8",
        )
        (self.kb_root / "patterns" / "short-cred-note.md").write_text(
            f"# Short Cred Note\nFallback retry guide {short_pw}\n",
            encoding="utf-8",
        )
        (self.kb_root / "patterns" / "telegram-bot-note.md").write_text(
            f"# Telegram Bot Note\nFallback bot config {tg_bot_tok}\n",
            encoding="utf-8",
        )

        idx = KnowledgeBaseIndex(self.sf_root, self.db)
        payload = idx.scan_dashboard_payload()
        pat_files = [d["file"] for d in payload["patterns"]]
        for blocked_name in ("ordinary-notes.md", "short-cred-note.md", "telegram-bot-note.md"):
            self.assertNotIn(blocked_name, pat_files)
        dumped = json.dumps(payload)
        self.assertNotIn(fake_secret, dumped)
        self.assertNotIn("short9988", dumped)
        self.assertNotIn(tg_bot_tok, dumped)

        # 2) Payload MUST NOT contain absolute `path` or raw `preview` — ONLY relative `rel_path`!
        self.assertTrue(payload["patterns"])
        for doc in payload["patterns"]:
            self.assertNotIn("path", doc, f"Absolute path leaked in KB payload: {doc}")
            self.assertNotIn("preview", doc, f"Raw preview leaked in KB payload: {doc}")
            self.assertTrue(doc["rel_path"].startswith("knowledge-base/"))
            self.assertFalse(doc["rel_path"].startswith("/"))

        # Secret docs also excluded from ContextCompiler brief
        brief_res = idx.build_knowledge_brief(query="ordinary pattern short cred telegram fallback retry", max_chars=900)
        self.assertNotIn(fake_secret, brief_res["brief"])
        self.assertNotIn("short9988", brief_res["brief"])
        self.assertNotIn(tg_bot_tok, brief_res["brief"])
        for blocked_name in ("ordinary-notes.md", "short-cred-note.md", "telegram-bot-note.md"):
            self.assertFalse(any(blocked_name in r["doc_path"] for r in brief_res["refs"]))

        # 3) Symlink TOCTOU race test: swap a regular `.md` file for a symlink to an outside file
        #    RIGHT BETWEEN `os.lstat` and `os.open` -> `O_NOFOLLOW` MUST block with ELOOP!
        race_file = self.kb_root / "patterns" / "race-target.md"
        race_file.write_text("# Benign Race File\nOriginal content.\n", encoding="utf-8")
        outside_secret = self.root / "outside_toctou_secret.md"
        outside_secret.write_text("# OUTSIDE TOCTOU SECRET\nMUST_NEVER_BE_READ\n", encoding="utf-8")

        real_lstat = os.lstat
        swapped = {"done": False}

        def _swap_after_lstat(path_arg, *, dir_fd=None):
            st = real_lstat(path_arg, dir_fd=dir_fd)
            if path_arg == "race-target.md" and not swapped["done"]:
                swapped["done"] = True
                race_file.unlink()
                os.symlink(outside_secret, race_file)
            return st

        with mock.patch("control_plane.knowledge_engine.os.lstat", side_effect=_swap_after_lstat):
            race_payload = idx.scan_dashboard_payload()
        self.assertTrue(swapped["done"])
        race_files = [d["file"] for d in race_payload["patterns"]]
        self.assertNotIn("race-target.md", race_files)
        self.assertNotIn("MUST_NEVER_BE_READ", json.dumps(race_payload))

        # 4) Explicit fail-closed route-level authentication check on GET /api/knowledge:
        #    BOTH an unauthenticated handler AND a handler missing `_authenticate_request` MUST return 403!
        captured: dict = {}

        class _UnauthHandler:
            def _authenticate_request(self):
                return {"authenticated": False, "method": "none", "principal": ""}
            def _json_response(self, data, status=200):
                captured["status"] = status
                captured["data"] = data

        class _NoAuthMethodHandler:
            def _json_response(self, data, status=200):
                captured["status"] = status
                captured["data"] = data

        class _FakeSrv:
            def api_knowledge(self):
                return {"ok": True}

        for h_cls in (_UnauthHandler, _NoAuthMethodHandler):
            captured.clear()
            handled = handle_projects_get(h_cls(), "/api/knowledge", {}, _FakeSrv())
            self.assertTrue(handled)
            self.assertEqual(captured["status"], 403, f"Expected 403 for {h_cls.__name__}: {captured}")


if __name__ == "__main__":
    unittest.main()
