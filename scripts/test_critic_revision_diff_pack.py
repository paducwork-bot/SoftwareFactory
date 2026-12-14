#!/usr/bin/env python3
"""Standalone regression tests for revision-aware critic diff packing & incremental diff prioritization."""

from __future__ import annotations

import sys
import threading
import time
import tracemalloc
import unittest
from pathlib import Path
from unittest.mock import patch

SF_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(SF_ROOT / "dashboard"))

from control_plane.autonomous_director import (  # noqa: E402
    DEFAULT_CRITIC_CLI_DIFF_CHARS,
    DEFAULT_CRITIC_HTTP_DIFF_CHARS,
    FactoryMetaDirector,
    _PROMPT_PINNED_DISPLAY_LIMIT,
    _format_critic_diff_pack,
)


def _make_large_prod_diff(
    path: str = "dashboard/control_plane/state_engine.py",
    *,
    middle_sentinel: str = "TRANSITION_SENTINEL_V2",
    finding_sentinel: str = "PRIOR_FINDING_GUARD_LINE",
) -> str:
    """Build a realistic multi-hunk production diff (~22KB) with state-transition & finding hunks in the middle."""
    parts = [
        f"diff --git a/{path} b/{path}\n",
        f"--- a/{path}\n",
        f"+++ b/{path}\n",
    ]
    # Hunks 0-3: early helper/doc/constant blocks (~13.5KB so both CLI 16K and HTTP 36K fair-share miss middle hunks)
    for idx, start in enumerate((10, 120, 240, 310)):
        body = "".join(f"+# doc helper block {idx} line {j:02d} {'a' * 75}\n" for j in range(34))
        parts.append(f"@@ -{start},1 +{start},35 @@ def helper_block_{idx}():\n keep_{idx}\n{body}")

    # Hunk 3: middle production state-transition hunk (around lines 400-413; exact -2/+9 counts)
    parts.append(
        "@@ -400,2 +400,9 @@ def apply_verdict_transition(self, item, votes):\n"
        "     prev_status = item.get('status')\n"
        "-    item['status'] = 'fixed'\n"
        "+    if not votes or any(v.get('vote') != 'approve' for v in votes):\n"
        "+        item['status'] = 'open'\n"
        "+        return {'verdict': 'revise', 'marker': '" + middle_sentinel + "'}\n"
        "+    if item.get('evidence_missing'):\n"
        "+        raise ValueError('cannot transition to fixed without evidence')\n"
        "+    item['status'] = 'fixed'\n"
        "+    self._transition_count += 1\n"
        "+    return {'verdict': 'approve', 'status': item['status']}\n"
    )

    # Hunk 4: exact prior-finding location hunk (lines 520-528; exact -2/+9 counts)
    parts.append(
        "@@ -520,2 +520,9 @@ def guard_ledger_close(self, ledger, vote):\n"
        "     if not ledger:\n"
        "         return False\n"
        "+    # " + finding_sentinel + "\n"
        "+    if vote.get('contradictory_approval_blocked'):\n"
        "+        for entry in ledger:\n"
        "+            if entry.get('status') != 'fixed':\n"
        "+                entry['status'] = 'open'\n"
        "+        return False\n"
        "+    return True\n"
    )

    # Hunks 5-8: late logging/comment blocks (~12KB) so middle hunks sit deep inside the middle of the file
    for idx, start in enumerate((700, 860, 1020, 1180)):
        body = "".join(f"+# trailing metadata block {idx} line {j:02d} {'z' * 72}\n" for j in range(36))
        parts.append(f"@@ -{start},1 +{start},37 @@ def trailing_meta_{idx}():\n tail_{idx}\n{body}")

    return "".join(parts)


def _make_huge_test_diff(
    path: str = "scripts/test_state_engine_regression.py",
    *,
    untracked_no_hunk: bool = False,
) -> str:
    """Build a ~42KB test diff with massive fixtures before & after real test names and assertions."""
    fixture_before = "".join(f"+FIXTURE_BEFORE_{i:03d} = '{'F' * 95}'\n" for i in range(180))
    tests_core = (
        "+class TestStateEngineTransitions(unittest.TestCase):\n"
        "+    def test_blocks_fixed_transition_without_evidence(self):\n"
        "+        res = apply_verdict_transition(item, votes)\n"
        "+        self.assertEqual(\n"
        "+            res['verdict'],\n"
        "+            'revise',\n"
        "+        )\n"
        "+        self.assertIn('TRANSITION_SENTINEL_V2', res['marker'])\n"
        "+\n"
        "+    def test_contradictory_vote_reopens_ledger(self):\n"
        "+        ok = guard_ledger_close(ledger, {'contradictory_approval_blocked': True})\n"
        "+        self.assertFalse(ok)\n"
        "+        assert ledger[0]['status'] == 'open'\n"
    )
    fixture_after = "".join(f"+FIXTURE_AFTER_{i:03d} = '{'B' * 95}'\n" for i in range(180))
    if untracked_no_hunk:
        return f"--- /dev/null\n+++ b/{path}\n" + fixture_before + tests_core + fixture_after
    total_lines = 180 + len(tests_core.splitlines()) + 180
    return (
        f"diff --git a/{path} b/{path}\n"
        "new file mode 100644\n"
        "--- /dev/null\n"
        f"+++ b/{path}\n"
        f"@@ -0,0 +1,{total_lines} @@\n"
        + fixture_before
        + tests_core
        + fixture_after
    )


def _make_small_file_diff(path: str = "dashboard/control_plane/tiny_flags.py", sentinel: str = "TINY_FILE_INTACT = True") -> str:
    return (
        f"diff --git a/{path} b/{path}\n"
        f"--- a/{path}\n"
        f"+++ b/{path}\n"
        "@@ -1,1 +1,3 @@\n"
        " FLAG_A = 1\n"
        f"+{sentinel}\n"
        "+FLAG_B = 2\n"
    )


class TestCriticRevisionDiffPack(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = SF_ROOT
        self.director = FactoryMetaDirector.__new__(FactoryMetaDirector)
        self.director._lock = threading.Lock()
        self.director._live_cycles = {}
        self.director.governor = None
        self.director._wait_for_governor_slot = lambda **kw: (True, "")  # type: ignore[method-assign]

    def test_01_baseline_vs_revision_64k_cli_and_http_budgets(self) -> None:
        """Locks baseline loss on ~64K diff and proves revision mode preserves finding, state transition, small file & test assertions."""
        prod_diff = _make_large_prod_diff()
        small_diff = _make_small_file_diff()
        test_diff = _make_huge_test_diff()
        combined = prod_diff + "\n" + small_diff + "\n" + test_diff
        self.assertGreater(len(combined), 60000)

        # Baseline (round 1 default fair-share): loses middle state-transition & prior-finding hunks on BOTH CLI and HTTP
        base_cli, base_cli_meta = _format_critic_diff_pack({"unified_diff": combined}, max_chars=DEFAULT_CRITIC_CLI_DIFF_CHARS)
        base_http, base_http_meta = _format_critic_diff_pack({"unified_diff": combined}, max_chars=DEFAULT_CRITIC_HTTP_DIFF_CHARS)
        self.assertLessEqual(len(base_cli), DEFAULT_CRITIC_CLI_DIFF_CHARS)
        self.assertLessEqual(len(base_http), DEFAULT_CRITIC_HTTP_DIFF_CHARS)
        self.assertNotIn("TRANSITION_SENTINEL_V2", base_cli)
        self.assertNotIn("PRIOR_FINDING_GUARD_LINE", base_cli)
        self.assertNotIn("TRANSITION_SENTINEL_V2", base_http)
        self.assertFalse(base_cli_meta.get("revision_prioritized"))
        self.assertFalse(base_http_meta.get("revision_prioritized"))

        findings = [
            {
                "id": "F1",
                "status": "open",
                "text": "[P1] Ledger close must reopen unfixed blockers",
                "evidence": "dashboard/control_plane/state_engine.py:523-528",
            }
        ]

        for budget in (DEFAULT_CRITIC_CLI_DIFF_CHARS, DEFAULT_CRITIC_HTTP_DIFF_CHARS):
            rev_pack, rev_meta = _format_critic_diff_pack(
                {"unified_diff": combined},
                max_chars=budget,
                prioritize_revision=True,
                prior_findings=findings,
                coordinate_space="cumulative",
            )
            self.assertLessEqual(len(rev_pack), budget)
            self.assertTrue(rev_meta["truncated"])
            self.assertTrue(rev_meta["revision_prioritized"])
            self.assertGreaterEqual(rev_meta["finding_matched_hunks"], 1)
            self.assertEqual(rev_meta["finding_unmatched_locations"], [])
            # Complete finding hunk + complete middle state-transition hunk + intact small file
            self.assertIn("PRIOR_FINDING_GUARD_LINE", rev_pack)
            self.assertIn("@@ -520,2 +520,9 @@", rev_pack)
            self.assertIn("TRANSITION_SENTINEL_V2", rev_pack)
            self.assertIn("@@ -400,2 +400,9 @@", rev_pack)
            self.assertIn("TINY_FILE_INTACT = True", rev_pack)
            self.assertFalse(rev_meta["upstream_truncated"])
            # Test names & assertions survive while bulky fixture body is marked PARTIAL
            self.assertIn("def test_blocks_fixed_transition_without_evidence", rev_pack)
            self.assertIn("def test_contradictory_vote_reopens_ledger", rev_pack)
            self.assertIn("self.assertIn('TRANSITION_SENTINEL_V2'", rev_pack)
            self.assertIn("assert ledger[0]['status'] == 'open'", rev_pack)
            self.assertIn("PARTIAL test diff", rev_pack)
            self.assertNotIn("FIXTURE_BEFORE_100", rev_pack)
            self.assertIn("scripts/test_state_engine_regression.py", rev_meta["truncated_files"])
            self.assertNotIn("dashboard/control_plane/tiny_flags.py", rev_meta["truncated_files"])

    def test_02_within_budget_invariance_and_upstream_truncation_never_complete(self) -> None:
        """Within-budget diffs remain verbatim; upstream diff_truncated=True or untracked 24KB cap NEVER reports COMPLETE."""
        small = _make_small_file_diff()
        pack, meta = _format_critic_diff_pack({"unified_diff": small}, max_chars=DEFAULT_CRITIC_CLI_DIFF_CHARS)
        self.assertEqual(pack, small)
        self.assertFalse(meta["truncated"])
        self.assertFalse(meta["upstream_truncated"])

        # Upstream diff_truncated=True even when len(unified_diff) << budget
        pack_u, meta_u = _format_critic_diff_pack(
            {"unified_diff": small, "diff_truncated": True},
            max_chars=DEFAULT_CRITIC_CLI_DIFF_CHARS,
            prioritize_revision=True,
        )
        self.assertEqual(pack_u, small)
        self.assertTrue(meta_u["truncated"])
        self.assertTrue(meta_u["upstream_truncated"])

        # Upstream untracked 24KB cap detected from changed_files metadata without worktree reads
        untracked_24k = "--- /dev/null\n+++ b/scripts/test_capped.py\n" + ("+x = '" + "a" * 90 + "'\n") * 260
        self.assertGreaterEqual(len(untracked_24k), 24000)
        _, meta_cap = _format_critic_diff_pack(
            {
                "unified_diff": untracked_24k,
                "diff_truncated": False,
                "changed_files": [{"path": "scripts/test_capped.py", "status": "??", "lines_added": 900, "lines_deleted": 0}],
            },
            max_chars=DEFAULT_CRITIC_HTTP_DIFF_CHARS,
        )
        self.assertTrue(meta_cap["truncated"])
        self.assertTrue(meta_cap["upstream_truncated"])
        self.assertIn("scripts/test_capped.py", meta_cap["truncated_files"])

    def test_03_incremental_diff_coordinate_space_distinction_and_budget(self) -> None:
        """Incremental diff uses prior-round OLD coords, never ambiguously matching shifted NEW coords, and respects inc_budget."""
        # Hunk A inserts 125 lines at line 10 (OLD: 10..12, NEW: 10..137 -> NEW overlaps 120, OLD does NOT!)
        # Hunk B fixes prior-round line 120 (OLD: 118..122 -> OLD overlaps 120, NEW: 243..249!)
        filler_a = "".join(f"+# inserted doc line {i:03d} {'q' * 70}\n" for i in range(125))
        filler_mid = "".join(f"+# spacer hunk line {i:03d} {'w' * 70}\n" for i in range(60))
        inc_prod = (
            "diff --git a/src/engine.py b/src/engine.py\n"
            "--- a/src/engine.py\n"
            "+++ b/src/engine.py\n"
            "@@ -10,1 +10,126 @@ def top_banner():\n"
            " banner = True\n"
            f"{filler_a}"
            "@@ -60,1 +185,61 @@ def middle_pad():\n"
            " pad = True\n"
            f"{filler_mid}"
            "@@ -118,4 +243,7 @@ def close_blocker(state):\n"
            "     if not state:\n"
            "         return None\n"
            "-    state['status'] = 'fixed'\n"
            "+    if state.get('verified'):\n"
            "+        state['status'] = 'fixed'\n"
            "+        return 'INC_OLD_COORD_EXACT_MATCH'\n"
            "+    state['status'] = 'open'\n"
            "     return state['status']\n"
        )
        inc_test = _make_huge_test_diff("scripts/test_inc_big.py")
        inc_combined = inc_test + "\n" + inc_prod  # Test fixture deliberately comes FIRST!

        # Under CLI incremental budget (8000), raw slicing would only show fixture lines from test_inc_big.py!
        findings = [{"id": "F1", "status": "open", "text": "Fix close_blocker", "evidence": "src/engine.py:120"}]
        inc_pack, inc_meta = _format_critic_diff_pack(
            {"unified_diff": inc_combined},
            max_chars=8000,
            prioritize_revision=True,
            prior_findings=findings,
            coordinate_space="incremental",
        )
        self.assertLessEqual(len(inc_pack), 8000)
        self.assertEqual(inc_meta["finding_matched_hunks"], 1)
        self.assertEqual(inc_meta["finding_unmatched_locations"], [])
        self.assertIn("INC_OLD_COORD_EXACT_MATCH", inc_pack)
        self.assertIn("@@ -118,4 +243,7 @@", inc_pack)
        # Hunk A (125 lines of comments, OLD=10..10) must NOT steal finding match from Hunk B!
        self.assertNotIn("inserted doc line 050", inc_pack)
        self.assertIn("def test_blocks_fixed_transition_without_evidence", inc_pack)

        # Verify that if line 120 was ONLY inside Hunk A's NEW range (not OLD), incremental mode reports unmatched (no ambiguity!)
        inc_only_a = (
            "diff --git a/src/engine.py b/src/engine.py\n"
            "--- a/src/engine.py\n"
            "+++ b/src/engine.py\n"
            "@@ -10,1 +10,126 @@ def top_banner():\n"
            " banner = True\n"
            f"{filler_a}"
        ) + "\n" + inc_test
        _, inc_unmatched_meta = _format_critic_diff_pack(
            {"unified_diff": inc_only_a},
            max_chars=8000,
            prioritize_revision=True,
            prior_findings=findings,
            coordinate_space="incremental",
        )
        self.assertEqual(inc_unmatched_meta["finding_matched_hunks"], 0)
        self.assertIn("src/engine.py:120", inc_unmatched_meta["finding_unmatched_locations"])

    def test_04_shifted_finding_and_exact_path_only_no_fuzzy_match(self) -> None:
        """Shifted finding lines and non-exact/basename paths must NOT produce false coordinate matches."""
        prod = _make_large_prod_diff("dashboard/control_plane/state_engine.py")
        test = _make_huge_test_diff()
        combined = prod + "\n" + test

        # Shifted line 460 (not inside any hunk span) + basename-only 'state_engine.py:523' + wrong dir 'other/state_engine.py:523'
        findings = [
            {"id": "F1", "status": "open", "text": "Shifted line", "evidence": "dashboard/control_plane/state_engine.py:460"},
            {"id": "F2", "status": "open", "text": "Basename only state_engine.py:523"},
            {"id": "F3", "status": "open", "text": "Wrong path other/state_engine.py:523"},
        ]
        pack, meta = _format_critic_diff_pack(
            {"unified_diff": combined},
            max_chars=DEFAULT_CRITIC_CLI_DIFF_CHARS,
            prioritize_revision=True,
            prior_findings=findings,
            coordinate_space="cumulative",
        )
        self.assertLessEqual(len(pack), DEFAULT_CRITIC_CLI_DIFF_CHARS)
        # Zero false coordinate matches; shifted line recorded explicitly as unmatched
        self.assertEqual(meta["finding_matched_hunks"], 0)
        self.assertIn("dashboard/control_plane/state_engine.py:460", meta["finding_unmatched_locations"])
        # Still prioritizes complete production state-transition hunks in the finding-referenced file!
        self.assertIn("TRANSITION_SENTINEL_V2", pack)
        self.assertIn("PRIOR_FINDING_GUARD_LINE", pack)

    def test_05_edge_cases_untracked_rename_deletion_unicode_oversized_and_fallback(self) -> None:
        """Covers untracked without @@, rename, deletion, Unicode, oversized single hunk PARTIAL marker, and unstructured fallback."""
        # A. Untracked test file without @@ + rename + deletion + Unicode path & assertion
        untracked_test = _make_huge_test_diff("scripts/test_untracked_no_hunk.py", untracked_no_hunk=True)
        renamed_prod = (
            "diff --git a/src/old_guard.py b/src/báo_cáo_guard.py\n"
            "similarity index 88%\n"
            "rename from src/old_guard.py\n"
            "rename to src/báo_cáo_guard.py\n"
            "--- a/src/old_guard.py\n"
            "+++ b/src/báo_cáo_guard.py\n"
            "@@ -40,3 +40,5 @@ def kiểm_tra(status):\n"
            "     if not status:\n"
            "         return 'EMPTY'\n"
            "-    return status == 'ok'\n"
            "+    if status != 'verified':\n"
            "+        return 'CẦN_KIỂM_TRA_LẠI'\n"
            "+    return 'OK'\n"
        )
        pure_rename = (
            "diff --git a/src/moved_a.py b/src/moved_b.py\n"
            "similarity index 100%\n"
            "rename from src/moved_a.py\n"
            "rename to src/moved_b.py\n"
        )
        deleted_prod = (
            "diff --git a/src/legacy_unsafe.py b/src/legacy_unsafe.py\n"
            "deleted file mode 100644\n"
            "--- a/src/legacy_unsafe.py\n"
            "+++ /dev/null\n"
            "@@ -1,3 +0,0 @@\n"
            "-def legacy_bypass():\n"
            "-    status = 'approved'\n"
            "-    return 'DELETED_LEGACY_SENTINEL'\n"
        )
        combined = untracked_test + "\n" + renamed_prod + "\n" + pure_rename + "\n" + deleted_prod
        findings = [
            {"id": "F1", "status": "open", "text": "Check renamed old path", "evidence": "src/old_guard.py:42"},
            {"id": "F2", "status": "open", "text": "Verify unsafe bypass removed", "evidence": "src/legacy_unsafe.py:2"},
        ]
        pack, meta = _format_critic_diff_pack(
            {"unified_diff": combined},
            max_chars=4000,
            prioritize_revision=True,
            prior_findings=findings,
            coordinate_space="cumulative",
        )
        self.assertLessEqual(len(pack), 4000)
        self.assertGreaterEqual(meta["finding_matched_hunks"], 2)
        self.assertIn("CẦN_KIỂM_TRA_LẠI", pack)
        self.assertIn("rename to src/moved_b.py", pack)
        self.assertIn("DELETED_LEGACY_SENTINEL", pack)
        self.assertIn("def test_blocks_fixed_transition_without_evidence", pack)
        self.assertIn("PARTIAL test diff", pack)

        # B. Oversized single production hunk (20KB under 4KB limit): MUST emit explicit PARTIAL HUNK & preserve finding line!
        big_lines = []
        for ln in range(1, 260):
            if ln == 135:
                big_lines.append("+    if state['mode'] == 'critical': return 'ANCHOR_LINE_135_FOUND'\n")
            else:
                big_lines.append(f"+    row_{ln:03d} = '{'x' * 72}'\n")
        oversized_prod = (
            "diff --git a/src/giant.py b/src/giant.py\n"
            "--- a/src/giant.py\n"
            "+++ b/src/giant.py\n"
            "@@ -1,1 +1,260 @@ def giant_fn():\n"
            " start = 0\n"
            + "".join(big_lines)
        )
        ov_pack, ov_meta = _format_critic_diff_pack(
            {"unified_diff": oversized_prod},
            max_chars=3000,
            prioritize_revision=True,
            prior_findings=[{"id": "F1", "status": "open", "text": "Fix anchor", "evidence": "src/giant.py:135"}],
        )
        self.assertLessEqual(len(ov_pack), 3000)
        self.assertEqual(ov_meta["partial_hunks"], 1)
        self.assertIn("PARTIAL HUNK", ov_pack)
        self.assertIn("ANCHOR_LINE_135_FOUND", ov_pack)
        self.assertIn("@@ -1,1 +1,260 @@", ov_pack)

        # C. Unstructured diff text falls back cleanly without crashing
        raw_unstructured = "plain unstructured log line\n" * 400
        fb_pack, fb_meta = _format_critic_diff_pack(
            {"unified_diff": raw_unstructured},
            max_chars=1500,
            prioritize_revision=True,
            prior_findings=[{"id": "F1", "status": "open", "text": "src/giant.py:135"}],
        )
        self.assertLessEqual(len(fb_pack), 1500)
        self.assertTrue(fb_meta["truncated"])
        self.assertIn("chars omitted", fb_pack)

    def test_06_invoke_external_critic_cli_transports_hidden_ledger_and_contradiction_retry(self) -> None:
        """Verifies real prompts via mocked execute_prompt across CLI, HTTP, AGY, contradiction retry, hidden open ledger & upstream truncation."""
        import cli_adapters  # noqa: E402

        prod_diff = _make_large_prod_diff()
        small_diff = _make_small_file_diff()
        test_diff = _make_huge_test_diff()
        combined = prod_diff + "\n" + small_diff + "\n" + test_diff
        inc_diff = test_diff + "\n" + (
            "diff --git a/dashboard/control_plane/state_engine.py b/dashboard/control_plane/state_engine.py\n"
            "--- a/dashboard/control_plane/state_engine.py\n"
            "+++ b/dashboard/control_plane/state_engine.py\n"
            "@@ -520,2 +520,5 @@ def guard_ledger_close(self, ledger, vote):\n"
            "     if not ledger:\n"
            "         return False\n"
            "+    # INC_FIX_SENTINEL_R2\n"
            "+    if vote.get('contradictory_approval_blocked'):\n"
            "+        return False\n"
        )

        # Build a ledger where:
        # - First item is FIXED (must NOT steal priority)
        # - Next _PROMPT_PINNED_DISPLAY_LIMIT items are generic open items
        # - Final open item is HIDDEN past _PROMPT_PINNED_DISPLAY_LIMIT AND has long text >260 chars before evidence!
        ledger: list[dict[str, str]] = [
            {"id": "F1", "status": "fixed", "text": "Already fixed doc comment", "evidence": "dashboard/control_plane/state_engine.py:15"},
        ]
        for idx in range(2, _PROMPT_PINNED_DISPLAY_LIMIT + 3):
            ledger.append({"id": f"F{idx}", "status": "open", "text": f"[P1] Open blocker #{idx} without file path"})
        ledger.append({
            "id": f"F{_PROMPT_PINNED_DISPLAY_LIMIT + 3}",
            "status": "open",
            "text": "[P0] " + ("detailed context " * 25) + "must guard contradictory close",
            "evidence": "dashboard/control_plane/state_engine.py:523-528",
        })

        base_manifest = {
            "diff_hash": "deadbeef1234",
            "unified_diff": combined,
            "diff_truncated": False,
            "files_changed_count": 3,
            "changed_files": [
                {"path": "dashboard/control_plane/state_engine.py", "lines_added": 250, "lines_deleted": 2},
                {"path": "dashboard/control_plane/tiny_flags.py", "lines_added": 2, "lines_deleted": 0},
                {"path": "scripts/test_state_engine_regression.py", "lines_added": 370, "lines_deleted": 0},
            ],
        }
        orig_manifest_hash = base_manifest["diff_hash"]

        for gw_id, expected_diff_budget in (
            ("codex_local", DEFAULT_CRITIC_CLI_DIFF_CHARS),
            ("custom_api_9router", DEFAULT_CRITIC_HTTP_DIFF_CHARS),
            ("agy_local", DEFAULT_CRITIC_HTTP_DIFF_CHARS),
        ):
            captured: list[str] = []

            def _fake_exec(payload: dict, **kwargs) -> dict:
                captured.append(str(payload.get("prompt") or ""))
                return {
                    "ok": True,
                    "reply": '{"vote":"approve","confidence":0.95,"rationale":"ok","required_fixes":[],"next_optimization_suggestions":[],"pinned_fixes_status":[]}',
                    "usage": {"total_tokens": 100},
                }

            with patch.object(cli_adapters, "execute_prompt", side_effect=_fake_exec):
                res = self.director._invoke_external_critic_cli(
                    critic_agent={
                        "role_key": "astra_adversarial_analyst",
                        "display_name": "Astra",
                        "model_gateway": gw_id,
                        "model_name": "cx/gpt-6.3-astra",
                        "system_charter": "Audit strictly.",
                    },
                    worktree_path=self.tmp_dir,
                    opportunity={"project_slug": "factory", "axis": "space", "title": "[Meta-Kaizen] Diff pack", "category": "critic_suggestion"},
                    pareto_verdict={"accepted": True, "opportunity_mode": "reliability_upgrade", "axis_gains_pct": {"space": 0.0, "time": 0.0, "energy": 0.0}},
                    diff_manifest=base_manifest,
                    revision_round=2,
                    pinned_required_fixes=ledger,
                    incremental_diff=inc_diff,
                    contradiction_retry=(gw_id == "agy_local"),
                    contradiction_reasons=(["Unverified open blocker F13"] if gw_id == "agy_local" else None),
                )
            self.assertTrue(res["ok"])
            self.assertEqual(len(captured), 1)
            prompt = captured[0]
            # Manifest never mutated
            self.assertEqual(base_manifest["diff_hash"], orig_manifest_hash)
            # Extract unified diff section & incremental diff section to verify exact transport budgets
            u_start = prompt.index("Unified Diff:\n") + len("Unified Diff:\n")
            u_end = prompt.index("\n\nSEVERITY & VOTING DISCIPLINE:")
            u_section = prompt[u_start:u_end]
            self.assertLessEqual(len(u_section), expected_diff_budget)
            self.assertIn("PRIOR_FINDING_GUARD_LINE", u_section)
            self.assertIn("TRANSITION_SENTINEL_V2", u_section)
            self.assertIn("TINY_FILE_INTACT = True", u_section)
            self.assertIn("def test_contradictory_vote_reopens_ledger", u_section)
            self.assertIn("Diff Coverage: PARTIAL", prompt)
            self.assertNotIn("Diff Coverage: COMPLETE", prompt)

            inc_marker = "INCREMENTAL DIFF SINCE PRIOR ROUND (#1 -> #2):\n"
            i_start = prompt.index(inc_marker) + len(inc_marker)
            i_end = prompt.index("\nANTI-MOVING-GOALPOST POLICY")
            i_section = prompt[i_start:i_end]
            expected_inc_budget = min(10000, expected_diff_budget // 2)
            self.assertLessEqual(len(i_section), expected_inc_budget)
            self.assertIn("INC_FIX_SENTINEL_R2", i_section)
            if gw_id == "agy_local":
                self.assertIn("MANDATORY CONTRADICTION RE-EVALUATION", prompt)

        # Also verify upstream diff_truncated=True NEVER reports COMPLETE in prompt even when small diff fits
        captured_up: list[str] = []
        with patch.object(
            cli_adapters,
            "execute_prompt",
            side_effect=lambda payload, **kw: (
                captured_up.append(str(payload.get("prompt") or "")),
                {"ok": True, "reply": '{"vote":"approve","confidence":0.9,"rationale":"ok","required_fixes":[],"next_optimization_suggestions":[]}', "usage": {"total_tokens": 50}},
            )[1],
        ):
            self.director._invoke_external_critic_cli(
                critic_agent={"role_key": "astra", "display_name": "Astra", "model_gateway": "custom_api_9router", "model_name": "cx/gpt-6.3-astra", "system_charter": "Audit."},
                worktree_path=self.tmp_dir,
                opportunity={"project_slug": "factory", "axis": "space", "title": "Upstream check", "category": "critic_suggestion"},
                pareto_verdict={"accepted": True, "axis_gains_pct": {}},
                diff_manifest={"unified_diff": small_diff, "diff_truncated": True, "files_changed_count": 1, "changed_files": [{"path": "dashboard/control_plane/tiny_flags.py"}]},
                revision_round=2,
            )
        self.assertIn("Diff Coverage: PARTIAL", captured_up[0])
        self.assertIn("upstream_diff_truncated=true", captured_up[0].lower())
        self.assertNotIn("Diff Coverage: COMPLETE", captured_up[0])

    def test_07_performance_and_memory_linear_scaling(self) -> None:
        """Formatter handles ~120KB diff + 50 findings rapidly with bounded memory."""
        big_diff = "\n".join([
            _make_large_prod_diff("dashboard/control_plane/mod_a.py"),
            _make_large_prod_diff("dashboard/control_plane/mod_b.py"),
            _make_huge_test_diff("scripts/test_big_a.py"),
            _make_huge_test_diff("scripts/test_big_b.py"),
        ])
        self.assertGreater(len(big_diff), 120000)
        findings = [
            {"id": f"F{i}", "status": "open", "text": f"Check line {100 + i}", "evidence": f"dashboard/control_plane/mod_{'a' if i % 2 == 0 else 'b'}.py:{520 + (i % 8)}"}
            for i in range(50)
        ]
        tracemalloc.start()
        t0 = time.perf_counter()
        pack, meta = _format_critic_diff_pack(
            {"unified_diff": big_diff},
            max_chars=DEFAULT_CRITIC_CLI_DIFF_CHARS,
            prioritize_revision=True,
            prior_findings=findings,
        )
        elapsed = time.perf_counter() - t0
        _, peak_bytes = tracemalloc.get_traced_memory()
        tracemalloc.stop()

        self.assertLessEqual(len(pack), DEFAULT_CRITIC_CLI_DIFF_CHARS)
        self.assertGreaterEqual(meta["finding_matched_hunks"], 2)
        self.assertLess(elapsed, 0.5, f"Formatter too slow: {elapsed:.3f}s")
        self.assertLess(peak_bytes, 16 * 1024 * 1024, f"Peak memory too high: {peak_bytes} bytes")

    def test_08_f1_exact_finding_beats_test_fixture_and_lower_tier_prod(self) -> None:
        """[F1] Exact finding allocates BEFORE uncompacted test fixtures and lower-tier prod hunks (both complete & oversized)."""
        # Scenario A (critic exact reproduction): ~1.58KB test fixture + ~6.2KB unrelated prod + ~7.1KB exact finding under 8KB inc budget
        # Uncompacted test (~1577) + exact finding (~7100) > 8000, whereas compact test (~550) + exact finding (~7100) <= 8000!
        test_fixture_lines = "".join(f"+FIXTURE_ROW_{i:02d} = '{'f' * 76}'\n" for i in range(13))
        test_body = (
            "+def test_exact_finding_regression():\n"
            "+    res = run_guard(payload)\n"
            "+    assert res['status'] == 'open'\n"
            "+    assert res['marker'] == 'EXACT_FINDING_FIX_V3'\n"
        )
        test_total_lines = 13 + len(test_body.splitlines())
        mid_test_diff = (
            "diff --git a/scripts/test_guard_regression.py b/scripts/test_guard_regression.py\n"
            "new file mode 100644\n"
            "--- /dev/null\n"
            "+++ b/scripts/test_guard_regression.py\n"
            f"@@ -0,0 +1,{test_total_lines} @@\n"
            + test_fixture_lines
            + test_body
        )
        self.assertGreater(len(mid_test_diff), 1500)
        self.assertLess(len(mid_test_diff), 1750)

        unrelated_body = "".join(f"+    unrelated_line_{i:02d} = '{'u' * 66}'\n" for i in range(66))
        finding_body = (
            "     if not ledger:\n"
            "         return False\n"
            "-    state['status'] = 'fixed'\n"
            "+    if state.get('needs_evidence'):\n"
            "+        state['status'] = 'open'\n"
            "+        return 'EXACT_FINDING_FIX_V3'\n"
            + "".join(f"+    guard_detail_{i:02d} = '{'g' * 72}'\n" for i in range(69))
        )
        prod_diff = (
            "diff --git a/src/guard_engine.py b/src/guard_engine.py\n"
            "--- a/src/guard_engine.py\n"
            "+++ b/src/guard_engine.py\n"
            f"@@ -10,1 +10,{1 + 66} @@ def unrelated_helper():\n"
            "     keep = True\n"
            f"{unrelated_body}"
            f"@@ -200,3 +266,{2 + 3 + 69} @@ def fix_open_blocker(ledger, state):\n"
            f"{finding_body}"
        )
        self.assertGreater(len(mid_test_diff) + len(finding_body), 8000)
        combined = mid_test_diff + "\n" + prod_diff
        findings = [{"id": "F1", "status": "open", "text": "Fix open blocker", "evidence": "src/guard_engine.py:202"}]

        pack, meta = _format_critic_diff_pack(
            {"unified_diff": combined},
            max_chars=8000,
            prioritize_revision=True,
            prior_findings=findings,
            coordinate_space="incremental",
        )
        self.assertLessEqual(len(pack), 8000)
        self.assertEqual(meta["finding_matched_hunks"], 1)
        self.assertEqual(meta["complete_prod_hunks"], 1)
        self.assertEqual(meta["partial_hunks"], 0)
        # Exact finding hunk MUST be 100% COMPLETE, test assertions preserved, fixture & unrelated prod omitted!
        self.assertIn("EXACT_FINDING_FIX_V3", pack)
        self.assertIn("guard_detail_68", pack)
        self.assertIn("def test_exact_finding_regression", pack)
        self.assertIn("assert res['marker'] == 'EXACT_FINDING_FIX_V3'", pack)
        self.assertIn("PARTIAL test diff", pack)
        self.assertNotIn("FIXTURE_ROW_05", pack)
        self.assertNotIn("unrelated_line_30", pack)

        # Scenario B: OVERSIZED exact finding hunk (~12KB) + 1.5KB test + 4KB lower-tier prod hunk under 8KB budget
        # Must allocate anchor-centered PARTIAL fragment for Tier 0 BEFORE lower-tier prod hunk consumes remaining budget!
        ov_finding_lines = []
        for idx in range(130):
            if idx == 65:
                ov_finding_lines.append("-    old_bug = 'OVERSIZED_OLD_ANCHOR_LINE'\n")
            else:
                ov_finding_lines.append(f"-    old_pad_{idx:03d} = '{'p' * 72}'\n")
        ov_finding_lines.append("+    fixed_val = 'OVERSIZED_FIX_SENTINEL'\n")
        small_unrelated = "".join(f"+    state_note_{i:02d} = '{'s' * 62}'\n" for i in range(42))
        ov_prod = (
            "diff --git a/src/guard_engine.py b/src/guard_engine.py\n"
            "--- a/src/guard_engine.py\n"
            "+++ b/src/guard_engine.py\n"
            f"@@ -10,1 +10,{1 + 42} @@ def state_helper():\n"
            "     status = 'ready'\n"
            f"{small_unrelated}"
            "@@ -200,130 +242,1 @@ def big_cleanup():\n"
            + "".join(ov_finding_lines)
        )
        ov_pack, ov_meta = _format_critic_diff_pack(
            {"unified_diff": mid_test_diff + "\n" + ov_prod},
            max_chars=8000,
            prioritize_revision=True,
            prior_findings=[{"id": "F1", "status": "open", "text": "Fix big_cleanup", "evidence": "src/guard_engine.py:265"}],
            coordinate_space="incremental",
        )
        self.assertLessEqual(len(ov_pack), 8000)
        self.assertEqual(ov_meta["finding_matched_hunks"], 1)
        self.assertGreaterEqual(ov_meta["partial_hunks"], 1)
        self.assertIn("PARTIAL HUNK", ov_pack)
        self.assertIn("OVERSIZED_OLD_ANCHOR_LINE", ov_pack)
        self.assertIn("def test_exact_finding_regression", ov_pack)
        self.assertNotIn("state_note_20", ov_pack)

    def test_09_f2_anchor_ignores_non_consuming_lines_large_replacement(self) -> None:
        """[F2] Large replacement (200 '-' -> 1 '+') in NEW coords & (200 '+' -> 1 '-') in OLD coords anchors on the consuming line."""
        # A. Cumulative NEW coords: 200 deleted lines replaced by 1 added line (~18KB under 16KB CLI budget)
        deleted_200 = "".join(f"-    legacy_row_{i:03d} = '{'d' * 76}'\n" for i in range(200))
        replace_diff = (
            "diff --git a/src/replacer.py b/src/replacer.py\n"
            "--- a/src/replacer.py\n"
            "+++ b/src/replacer.py\n"
            "@@ -100,200 +100,1 @@ def replace_block():\n"
            + deleted_200
            + "+    return 'ACTUAL_NEW_FIX_AT_LINE_100'\n"
            + "\\ No newline at end of file\n"
        )
        self.assertGreater(len(replace_diff), DEFAULT_CRITIC_CLI_DIFF_CHARS)
        pack_new, meta_new = _format_critic_diff_pack(
            {"unified_diff": replace_diff},
            max_chars=DEFAULT_CRITIC_CLI_DIFF_CHARS,
            prioritize_revision=True,
            prior_findings=[{"id": "F2", "status": "open", "text": "Check replacement", "evidence": "src/replacer.py:100"}],
            coordinate_space="cumulative",
        )
        self.assertLessEqual(len(pack_new), DEFAULT_CRITIC_CLI_DIFF_CHARS)
        self.assertEqual(meta_new["finding_matched_hunks"], 1)
        self.assertEqual(meta_new["partial_hunks"], 1)
        self.assertIn("PARTIAL HUNK", pack_new)
        self.assertIn("ACTUAL_NEW_FIX_AT_LINE_100", pack_new)

        # B. Incremental OLD coords: 200 added lines inserted before 1 deleted line at OLD line 100 (~18KB under 8KB inc budget)
        added_200 = "".join(f"+    added_row_{i:03d} = '{'a' * 76}'\n" for i in range(200))
        insert_before_del = (
            "diff --git a/src/replacer.py b/src/replacer.py\n"
            "--- a/src/replacer.py\n"
            "+++ b/src/replacer.py\n"
            "@@ -100,1 +100,200 @@ def replace_block():\n"
            + added_200
            + "-    return 'ACTUAL_OLD_LINE_100_REMOVED'\n"
            + "\\ No newline at end of file\n"
        )
        pack_old, meta_old = _format_critic_diff_pack(
            {"unified_diff": insert_before_del},
            max_chars=8000,
            prioritize_revision=True,
            prior_findings=[{"id": "F2", "status": "open", "text": "Verify removal", "evidence": "src/replacer.py:100"}],
            coordinate_space="incremental",
        )
        self.assertLessEqual(len(pack_old), 8000)
        self.assertEqual(meta_old["finding_matched_hunks"], 1)
        self.assertEqual(meta_old["partial_hunks"], 1)
        self.assertIn("PARTIAL HUNK", pack_old)
        self.assertIn("ACTUAL_OLD_LINE_100_REMOVED", pack_old)

    def test_10_f3_upstream_mid_hunk_truncation_marked_partial_and_honest_coverage(self) -> None:
        """[F3] Upstream 262,144-byte mid-hunk truncation is marked PARTIAL, excluded from complete_prod_hunks, and recorded in partial_hunks/truncated_files."""
        # Build a realistic >262,144-char diff whose final production hunk is sliced mid-hunk at 262,144 chars
        filler_hunks = []
        for idx in range(26):
            start = 10 + idx * 120
            body = "".join(f"+# bulk_section_{idx:02d}_line_{j:03d} {'x' * 74}\n" for j in range(95))
            filler_hunks.append(f"@@ -{start},1 +{start},96 @@ def bulk_{idx}():\n keep_{idx}\n{body}")
        first_file = (
            "diff --git a/src/bulk_module.py b/src/bulk_module.py\n"
            "--- a/src/bulk_module.py\n"
            "+++ b/src/bulk_module.py\n"
            + "".join(filler_hunks)
        )
        # Final file sits right across the 262,144-char upstream boundary with 1 complete hunk + 1 cut mid-hunk!
        final_file_complete_hunk = (
            "@@ -10,2 +10,4 @@ def intact_transition(state):\n"
            "     prev = state.get('status')\n"
            "-    state['status'] = 'fixed'\n"
            "+    if state.get('verified'):\n"
            "+        state['status'] = 'fixed'\n"
            "+        return 'INTACT_HUNK_OK'\n"
        )
        final_file_long_hunk = (
            "@@ -100,2 +102,80 @@ def truncated_tail_transition(state):\n"
            "     status = state.get('status')\n"
            "-    state['phase'] = 'done'\n"
            "+    if status == 'open':\n"
            "+        state['phase'] = 'UPSTREAM_CUT_HEAD_PRESENT'\n"
            + "".join(f"+    tail_step_{i:02d} = '{'t' * 70}'\n" for i in range(77))
        )
        final_file = (
            "diff --git a/src/tail_engine.py b/src/tail_engine.py\n"
            "--- a/src/tail_engine.py\n"
            "+++ b/src/tail_engine.py\n"
            + final_file_complete_hunk
            + final_file_long_hunk
        )
        raw_full = first_file + "\n" + final_file
        # Slice so that final_file_long_hunk starts well before 262,144 and gets cut mid-hunk (keeping ~15 lines, losing ~65 lines)
        cut_marker = "tail_step_15"
        cut_idx = raw_full.index(cut_marker)
        # Pad first_file if needed so the cut happens right at 262,144 chars just like worktree_manager.py
        if cut_idx < 262144:
            pad_needed = 262144 - cut_idx
            pad_lines = max(1, pad_needed // 90)
            extra_pad = (
                "diff --git a/src/pad_module.py b/src/pad_module.py\n"
                "--- a/src/pad_module.py\n"
                "+++ b/src/pad_module.py\n"
                f"@@ -1,1 +1,{1 + pad_lines} @@ def pad():\n"
                " p = 0\n"
                + "".join(f"+# pad_{i:04d} {'p' * 76}\n" for i in range(pad_lines))
            )
            raw_full = first_file + "\n" + extra_pad + "\n" + final_file
        cut_at = raw_full.index(cut_marker)
        upstream_sliced = raw_full[:cut_at]
        self.assertGreaterEqual(len(upstream_sliced), 262000)

        # Finding A points to line 104 (present BEFORE upstream cut); Finding B points to line 165 (LOST AFTER upstream cut!)
        findings = [
            {"id": "F1", "status": "open", "text": "Check head before cut", "evidence": "src/tail_engine.py:104"},
            {"id": "F2", "status": "open", "text": "Check tail after cut", "evidence": "src/tail_engine.py:165"},
        ]
        pack, meta = _format_critic_diff_pack(
            {"unified_diff": upstream_sliced, "diff_truncated": True},
            max_chars=DEFAULT_CRITIC_CLI_DIFF_CHARS,
            prioritize_revision=True,
            prior_findings=findings,
            coordinate_space="cumulative",
        )
        self.assertLessEqual(len(pack), DEFAULT_CRITIC_CLI_DIFF_CHARS)
        self.assertTrue(meta["truncated"])
        self.assertTrue(meta["upstream_truncated"])
        # Finding A matched; Finding B (cut away by upstream) MUST NOT falsely match!
        self.assertEqual(meta["finding_matched_hunks"], 1)
        self.assertIn("src/tail_engine.py:165", meta["finding_unmatched_locations"])
        # Upstream-truncated hunk MUST carry explicit PARTIAL HUNK + upstream truncated marker!
        self.assertIn("UPSTREAM_CUT_HEAD_PRESENT", pack)
        self.assertIn("PARTIAL HUNK in src/tail_engine.py: upstream truncated", pack)
        # Coverage honesty: tail_engine.py MUST be in truncated_files, partial_hunks >= 1, and truncated fragment excluded from complete_prod_hunks!
        self.assertIn("src/tail_engine.py", meta["truncated_files"])
        self.assertGreaterEqual(meta["partial_hunks"], 1)

        # Isolate ONLY final_file truncated mid-hunk (small enough that its 2 hunks fit easily in 16KB alongside a 20KB test file):
        # Verify complete_prod_hunks counts ONLY the 1 intact hunk (NOT the upstream-truncated fragment!) and partial_hunks == 1!
        small_up_trunc = _make_huge_test_diff("scripts/test_tail.py") + "\n" + final_file[: final_file.index(cut_marker)]
        pack_iso, meta_iso = _format_critic_diff_pack(
            {"unified_diff": small_up_trunc, "diff_truncated": True},
            max_chars=DEFAULT_CRITIC_CLI_DIFF_CHARS,
            prioritize_revision=True,
            prior_findings=[{"id": "F1", "status": "open", "text": "Check head", "evidence": "src/tail_engine.py:104"}],
            coordinate_space="cumulative",
        )
        self.assertLessEqual(len(pack_iso), DEFAULT_CRITIC_CLI_DIFF_CHARS)
        self.assertIn("INTACT_HUNK_OK", pack_iso)
        self.assertIn("UPSTREAM_CUT_HEAD_PRESENT", pack_iso)
        self.assertIn("PARTIAL HUNK in src/tail_engine.py: upstream truncated", pack_iso)
        self.assertEqual(meta_iso["complete_prod_hunks"], 1)
        self.assertEqual(meta_iso["partial_hunks"], 1)
        self.assertIn("src/tail_engine.py", meta_iso["truncated_files"])
        self.assertTrue(meta_iso["upstream_truncated"])


if __name__ == "__main__":
    unittest.main()
