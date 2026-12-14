"""Standalone regression tests for _format_critic_guardrails budget and integrity."""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
for _p in (str(ROOT / "dashboard"), str(ROOT / "scripts")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import cli_adapters  # noqa: E402
from control_plane.autonomous_director import (  # noqa: E402
    FactoryMetaDirector,
    _format_critic_guardrails,
    _inspect_critic_vote_consistency,
)
from control_plane.db import ControlPlaneDB  # noqa: E402
from control_plane.resource_governor import ResourceGovernor  # noqa: E402
from control_plane.routines import TelegramExceptionNotifier  # noqa: E402
from control_plane.worktree_manager import WorktreeManager, run_git  # noqa: E402
from test_control_plane_cp1 import _make_test_guard  # noqa: E402


class TestFormatCriticGuardrailsBudget(unittest.TestCase):
    def test_oversized_first_item_is_skipped_and_short_later_item_kept_intact(self) -> None:
        out = _format_critic_guardrails(
            {"model": "m", "guardrails": ["A" * 2500 + " KEEP_LOCK", "KEEP_TESTS"]},
            max_chars=2400,
        )
        self.assertLessEqual(len(out), 2400)
        self.assertIn("  - KEEP_TESTS\n", out)
        self.assertNotIn("AAAA", out)
        self.assertNotIn("KEEP_LOCK", out)
        self.assertNotIn("…", out)
        self.assertIn("(+1 more guardrails)", out)

    def test_skips_oversized_middle_item_and_preserves_order_of_fitting_items(self) -> None:
        item_a = "A" * 1600
        item_b = "B" * 1000
        out = _format_critic_guardrails(
            {"model": "m", "guardrails": [item_a, item_b, "KEEP_TESTS"]},
            max_chars=2400,
        )
        self.assertLessEqual(len(out), 2400)
        self.assertIn(f"  - {item_a}\n", out)
        self.assertIn("  - KEEP_TESTS\n", out)
        self.assertNotIn("BBBB", out)
        self.assertLess(out.index(item_a), out.index("KEEP_TESTS"))
        self.assertIn("(+1 more guardrails)", out)

    def test_reserves_budget_for_omitted_notice_on_tight_boundary(self) -> None:
        out = _format_critic_guardrails(
            {"model": "m", "guardrails": ["A" * 2348, "KEEP_TESTS", "KEEP_LOCK"]},
            max_chars=2400,
        )
        self.assertLessEqual(len(out), 2400)
        self.assertIn("  - KEEP_TESTS\n", out)
        self.assertIn("  - KEEP_LOCK\n", out)
        self.assertNotIn("AAAA", out)
        self.assertLess(out.index("KEEP_TESTS"), out.index("KEEP_LOCK"))
        self.assertIn("(+1 more guardrails)", out)

    def test_exact_fit_and_normal_list_output_unchanged(self) -> None:
        items = ["Do not edit tests", "Keep signature stable"]
        expected = (
            "Pre-Execution Guardrails (gpt-6.3-astra):\n"
            "  - Do not edit tests\n"
            "  - Keep signature stable\n"
        )
        self.assertEqual(
            _format_critic_guardrails(
                {"model": "gpt-6.3-astra", "guardrails": items},
                max_chars=2400,
            ),
            expected,
        )
        # Exact budget equal to full rendered length keeps every item with no notice.
        self.assertEqual(
            _format_critic_guardrails(
                {"model": "gpt-6.3-astra", "guardrails": items},
                max_chars=len(expected),
            ),
            expected,
        )
        # Fallback model used when pre_critique omits model.
        fallback_out = _format_critic_guardrails(
            {"guardrails": ["Keep lock"]},
            fallback_model="fallback-m",
            max_chars=2400,
        )
        self.assertEqual(
            fallback_out,
            "Pre-Execution Guardrails (fallback-m):\n  - Keep lock\n",
        )

    def test_exact_budget_fit_with_omitted_notice(self) -> None:
        header = "Pre-Execution Guardrails (m):\n"
        first = "A" * 2340
        bullet0 = f"  - {first}\n"
        notice = "  - (+2 more guardrails)\n"
        self.assertEqual(len(header) + len(bullet0) + len(notice), 2400)

        out = _format_critic_guardrails(
            {"model": "m", "guardrails": [first, "KEEP_TESTS", "KEEP_LOCK"]},
            max_chars=2400,
        )
        self.assertEqual(len(out), 2400)
        self.assertEqual(out, header + bullet0 + notice)

    def test_empty_and_blank_inputs(self) -> None:
        self.assertEqual(_format_critic_guardrails(None), "")
        self.assertEqual(_format_critic_guardrails({}), "")
        self.assertEqual(_format_critic_guardrails({"model": "m", "guardrails": []}), "")
        self.assertEqual(
            _format_critic_guardrails({"model": "m", "guardrails": ["", "   ", None]}),
            "",
        )

    def test_small_and_degenerate_budgets(self) -> None:
        critique = {"model": "m", "guardrails": ["X" * 80, "Y" * 80]}
        header = "Pre-Execution Guardrails (m):\n"
        notice = "  - (+2 more guardrails)\n"
        compact = "(+2 more guardrails)"

        # Fits header + omitted notice, but no guardrail bullet.
        out_hdr = _format_critic_guardrails(critique, max_chars=len(header) + len(notice))
        self.assertEqual(out_hdr, header + notice)
        self.assertLessEqual(len(out_hdr), len(header) + len(notice))

        # Too small for header + notice, fits bullet notice.
        out_notice = _format_critic_guardrails(critique, max_chars=len(notice))
        self.assertEqual(out_notice, notice)
        self.assertLessEqual(len(out_notice), len(notice))

        # Too small for bullet notice, fits compact notice.
        out_compact = _format_critic_guardrails(critique, max_chars=len(compact))
        self.assertEqual(out_compact, compact)
        self.assertLessEqual(len(out_compact), len(compact))

        # Too small for any notice -> empty string.
        for budget in (len(compact) - 1, 5, 0, -10):
            out_empty = _format_critic_guardrails(critique, max_chars=budget)
            self.assertEqual(out_empty, "")

    def test_unicode_items_never_sliced_mid_content(self) -> None:
        long_vi = "Không được cắt giữa chừng điều kiện " + ("đảm bảo an toàn " * 160) + "GIỮ_KHÓA"
        short_vi = "Giữ nguyên giao diện tiếng Việt 🔒"
        out = _format_critic_guardrails(
            {"model": "m", "guardrails": [long_vi, short_vi]},
            max_chars=2400,
        )
        self.assertLessEqual(len(out), 2400)
        self.assertIn(f"  - {short_vi}\n", out)
        self.assertNotIn("GIỮ_KHÓA", out)
        self.assertNotIn("Không được cắt", out)
        self.assertIn("(+1 more guardrails)", out)

    def test_two_digit_omitted_count_respects_budget_and_exact_count(self) -> None:
        items = [f"LONG_{i:02d}_" + ("Z" * 200) for i in range(12)] + ["SHORT_END"]
        out = _format_critic_guardrails({"model": "m", "guardrails": items}, max_chars=500)
        self.assertLessEqual(len(out), 500)
        self.assertIn("  - SHORT_END\n", out)
        kept_items = [
            line[4:]
            for line in out.splitlines()
            if line.startswith("  - ") and not line.startswith("  - (+")
        ]
        expected_omitted = len(items) - len(kept_items)
        self.assertGreaterEqual(expected_omitted, 10)
        self.assertIn(f"(+{expected_omitted} more guardrails)", out)
        # Verify relative order matches input order.
        positions = [items.index(k) for k in kept_items]
        self.assertEqual(positions, sorted(positions))


class TestCriticRevisionPromptIntegration(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="sf_guardrail_budget_")
        self.tmp_root = Path(self._tmp.name)
        (self.tmp_root / "projects" / "products").mkdir(parents=True, exist_ok=True)
        (self.tmp_root / "knowledge-base" / "lessons-learned").mkdir(parents=True, exist_ok=True)

        self.sample_slug = "sample-guardrail-app"
        self.sample_dir = self.tmp_root / "projects" / "products" / self.sample_slug
        (self.sample_dir / "src").mkdir(parents=True, exist_ok=True)
        (self.sample_dir / "src" / "app.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
        for args in (
            ["init", "-b", "main"],
            ["config", "user.name", "Test"],
            ["config", "user.email", "test@local"],
            ["add", "-A"],
            ["commit", "-m", "initial"],
        ):
            res = run_git(self.sample_dir, args)
            self.assertEqual(res.returncode, 0, res.stderr)

        self.guard = _make_test_guard(self.tmp_root / "state")
        self.db = ControlPlaneDB(self.guard)
        self.db.initialize()
        (self.tmp_root / "factory.yaml").write_text(
            f"projects:\n  {self.sample_slug}:\n    category: products\n    status: active\n"
            f"    path: projects/products/{self.sample_slug}\n",
            encoding="utf-8",
        )
        self.db.sync_projects_from_manifest(self.tmp_root)
        self.gov = ResourceGovernor(self.db, self.guard)
        self.wt = WorktreeManager(self.guard)
        self.director = FactoryMetaDirector(
            self.db,
            self.guard,
            self.gov,
            self.wt,
            sf_root=self.tmp_root,
            notifier=TelegramExceptionNotifier(bot_token="", chat_id=""),
        )

    def tearDown(self) -> None:
        try:
            self.director.stop_scheduler()
            self.db.close_all_connections()
        finally:
            self._tmp.cleanup()

    def test_revision_prompt_single_checklist_intact_guardrail_and_unverified_block(self) -> None:
        critic_agent = {
            "role_key": "astra_adversarial_analyst",
            "display_name": "GPT-6.3-ASTRA Adversarial Analyst & Critic",
            "model_gateway": "codex_local",
            "model_name": "gpt-6.3-astra",
            "system_charter": "Audit carefully.",
        }
        opp = {
            "id": "opp-gr-1",
            "project_slug": self.sample_slug,
            "axis": "energy",
            "playbook_key": "energy-architecture-hardener",
            "category": "critic_suggestion",
            "title": "Harden guardrail budget",
            "description": "Preserve intact guardrails in budget",
            "target_paths": ["src/app.py"],
            "evidence": {},
        }
        diff_manifest = {
            "files_changed_count": 1,
            "changed_files": [{"path": "src/app.py", "lines_added": 1, "lines_deleted": 0}],
            "unified_diff": (
                "diff --git a/src/app.py b/src/app.py\n"
                "--- a/src/app.py\n"
                "+++ b/src/app.py\n"
                "@@ -1,2 +1,3 @@\n"
                " def add(a, b):\n"
                "+    # check\n"
                "     return a + b\n"
            ),
        }
        pre_critique = {
            "model": "gpt-6.3-astra",
            "guardrails": ["A" * 2500 + " KEEP_LOCK", "KEEP_TESTS"],
        }
        # Many long open pinned fixes force truncation/omission in checklist so unverified_pinned_ids is populated.
        pinned_fixes = [
            {
                "id": f"F{i}",
                "text": f"src/app.py:{i} Fix blocker #{i} " + ("detail " * 90),
                "status": "open",
            }
            for i in range(1, 14)
        ]
        debate_history = [
            {
                "round": 1,
                "votes": [
                    {
                        "role_key": "astra_adversarial_analyst",
                        "model_name": "gpt-6.3-astra",
                        "vote": "revise",
                        "rationale": "Open blockers remain.",
                        "required_fixes": [pinned_fixes[0]["text"]],
                        "external_cli_reviewed": True,
                    }
                ],
            }
        ]

        captured: list[str] = []

        def _fake_exec(payload: dict, **kwargs) -> dict:
            captured.append(str(payload.get("prompt") or ""))
            return {
                "ok": True,
                "reply": json.dumps(
                    {
                        "vote": "approve",
                        "confidence": 0.9,
                        "rationale": "Looks good.",
                        "required_fixes": [],
                        "pinned_fixes_status": [
                            {"id": f["id"], "status": "fixed", "note": "checked"}
                            for f in pinned_fixes
                        ],
                    }
                ),
            }

        with mock.patch.object(cli_adapters, "execute_prompt", side_effect=_fake_exec):
            res = self.director._invoke_external_critic_cli(
                critic_agent=critic_agent,
                worktree_path=self.sample_dir,
                opportunity=opp,
                pareto_verdict={"accepted": True},
                diff_manifest=diff_manifest,
                pre_critique=pre_critique,
                debate_history=debate_history,
                pinned_required_fixes=pinned_fixes,
                revision_round=2,
            )

        self.assertEqual(len(captured), 1)
        prompt = captured[0]
        # Exactly one pinned required fixes checklist in the prompt.
        self.assertEqual(prompt.count("PINNED REQUIRED FIXES CHECKLIST"), 1)
        # Guardrail block preserves intact KEEP_TESTS and does not leak truncated 'A' fragment.
        self.assertIn("  - KEEP_TESTS\n", prompt)
        self.assertNotIn("AAAA", prompt)
        self.assertIn("(+1 more guardrails)", prompt)
        # Unverified pinned IDs remain populated and block an optimistic approve vote.
        unverified = res.get("unverified_pinned_ids") or []
        self.assertTrue(unverified, "Expected truncated/omitted open pinned fixes to be marked unverified")
        pinned_map = {f["id"]: f["text"] for f in pinned_fixes}
        consistency = _inspect_critic_vote_consistency(
            res["parsed"],
            revision_round=2,
            pinned_ids=pinned_map,
            open_pinned_ids=pinned_map,
            unverified_pinned_ids=unverified,
        )
        contradictions = consistency.get("contradiction_reasons") or []
        self.assertTrue(
            any("truncated" in c or "unverified" in c or "omitted" in c for c in contradictions),
            f"Expected approve contradiction for unverified pinned IDs, got: {contradictions}",
        )


if __name__ == "__main__":
    unittest.main()
