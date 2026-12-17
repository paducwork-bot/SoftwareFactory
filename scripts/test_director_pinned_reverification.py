"""Regression tests for Director checkpoint, revision and review behavior."""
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
    DEFAULT_CRITIC_CLI_DIFF_CHARS,
    DEFAULT_CRITIC_HTTP_DIFF_CHARS,
    _FINDING_EVIDENCE_MAX_CHARS,
    _REQUIRED_FIX_TEXT_MAX_CHARS,
    FactoryMetaDirector,
    _format_critic_diff_pack,
    _format_pinned_fixes_checklist,
    _restore_pinned_fixes_from_checkpoint,
    _inspect_critic_vote_consistency,
    _sync_pinned_required_fixes,
)
from control_plane.db import ControlPlaneDB  # noqa: E402
from control_plane.resource_governor import ResourceGovernor  # noqa: E402
from control_plane.routines import TelegramExceptionNotifier  # noqa: E402
from control_plane.worktree_manager import WorktreeManager, run_git  # noqa: E402
from test_control_plane_cp1 import _make_test_guard  # noqa: E402


def _git(cwd: Path, *args: str) -> None:
    res = run_git(cwd, list(args))
    assert res.returncode == 0, f"git {args} failed: {res.stderr}"


def _build_large_multi_hunk_diff(
    path: str = "dashboard/control_plane/autonomous_director.py",
    *,
    num_hunks: int = 16,
    target_hunk_index: int = 8,
    target_sentinel: str = "TARGET_MIDDLE_HUNK_SENTINEL_LINE_420",
) -> tuple[str, int]:
    """Build a ~24KB unified diff with distinct hunks and return `(diff_text, target_line)`."""
    lines = [
        f"diff --git a/{path} b/{path}",
        "index 1111111..2222222 100644",
        f"--- a/{path}",
        f"+++ b/{path}",
    ]
    target_line = 0
    for h in range(num_hunks):
        start_ln = 100 + h * 100
        hunk_body: list[str] = [f"@@ -{start_ln},18 +{start_ln},22 @@ def section_{h}():"]
        for offset in range(18):
            ln_no = start_ln + offset
            if h == target_hunk_index and offset == 10:
                target_line = ln_no
                hunk_body.append(f"+    marker = '{target_sentinel}'  # line {ln_no}")
            else:
                hunk_body.append(f"+    val_{h}_{offset} = '{'z' * 52}_{h}_{offset}'")
        for extra in range(4):
            hunk_body.append(f"+    extra_{h}_{extra} = '{'y' * 48}_{h}_{extra}'")
        lines.extend(hunk_body)
    return "\n".join(lines) + "\n", target_line


class TestDirectorPinnedReverification(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="sf_dir_pin_rev_")
        self.tmp_root = Path(self._tmp.name)
        (self.tmp_root / "projects" / "products").mkdir(parents=True, exist_ok=True)
        (self.tmp_root / "knowledge-base" / "lessons-learned").mkdir(parents=True, exist_ok=True)

        self.sample_slug = "sample-reverify-app"
        self.sample_dir = self.tmp_root / "projects" / "products" / self.sample_slug
        (self.sample_dir / "src").mkdir(parents=True, exist_ok=True)
        (self.sample_dir / "tests").mkdir(parents=True, exist_ok=True)
        (self.sample_dir / "src" / "app.py").write_text(
            "def add(a, b):\n    return a + b\n",
            encoding="utf-8",
        )
        (self.sample_dir / "tests" / "test_app.py").write_text(
            "import unittest\nfrom src.app import add\n\n"
            "class T(unittest.TestCase):\n"
            "    def test_add(self):\n"
            "        self.assertEqual(add(2, 3), 5)\n",
            encoding="utf-8",
        )
        _git(self.sample_dir, "init", "-b", "main")
        _git(self.sample_dir, "config", "user.name", "Test")
        _git(self.sample_dir, "config", "user.email", "test@local")
        _git(self.sample_dir, "add", "-A")
        _git(self.sample_dir, "commit", "-m", "initial commit")

        self.guard = _make_test_guard(self.tmp_root / "state")
        self.db = ControlPlaneDB(self.guard)
        self.db.initialize()
        (self.tmp_root / "factory.yaml").write_text(
            "projects:\n"
            f"  {self.sample_slug}:\n"
            "    category: products\n"
            "    status: active\n"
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
        self.director.set_director_config(enabled=True)
        self.director.upsert_profile(
            self.sample_slug,
            {
                "merge_policy": "auto_merge_main",
                "verify_command": "python3 -m unittest discover -s tests",
                "immutable_test_globs": ["tests/**"],
            },
        )
        self.director.observe_project(self.sample_slug, run_checks=True, write_symbol_index=False)

    def tearDown(self) -> None:
        try:
            self.director.stop_scheduler()
            self.db.close_all_connections()
        finally:
            self._tmp.cleanup()

    def _critic_agent(self, gateway: str = "codex_local", model: str = "gpt-6.3-astra") -> dict:
        return {
            "role_key": "astra_adversarial_analyst",
            "display_name": "GPT-6.3-ASTRA Adversarial Analyst & Critic",
            "model_gateway": gateway,
            "model_name": model,
            "system_charter": "Audit carefully.",
        }

    def _builder_agent(self) -> list[dict]:
        return [
            {
                "role_key": "energy_hardener",
                "display_name": "Energy & Architecture Hardener",
                "department": "engineering",
                "model_gateway": "agy_local",
                "model_name": "gemini-4-neon-high",
                "can_vote": False,
            }
        ]

    def _sample_opp(self) -> dict:
        return {
            "id": "opp-reverify-1",
            "project_slug": self.sample_slug,
            "axis": "energy",
            "playbook_key": "energy-architecture-hardener",
            "category": "critic_suggestion",
            "title": "Harden pinned re-verification",
            "description": "Preserve all open blockers and target hunks",
            "target_paths": ["src/app.py"],
            "evidence": {},
        }

    def _sample_profile(self) -> dict:
        return {
            "verify_command": "python3 -m unittest discover -s tests",
            "immutable_test_globs": ["tests/**"],
        }

    def _capture_critic_prompt(self, *, gateway="codex_local", model="gpt-6.3-astra",
                               diff_manifest=None, revision_round=2, **kwargs):
        with mock.patch.object(cli_adapters, "execute_prompt", return_value={
            "ok": True, "reply": json.dumps({"vote": "revise", "required_fixes": []}),
        }) as execute:
            self.director._invoke_external_critic_cli(
                critic_agent=self._critic_agent(gateway, model), worktree_path=self.sample_dir,
                opportunity=self._sample_opp(), pareto_verdict={"accepted": True},
                diff_manifest=diff_manifest or self._manifest(), revision_round=revision_round, **kwargs,
            )
        execute.assert_called_once()
        return execute.call_args.args[0]["prompt"]

    def _capture_builder_prompt(self, *, opportunity=None, revision_feedback=None, revision_round=2):
        with mock.patch.object(cli_adapters, "execute_prompt", return_value={"ok": True, "reply": "done"}) as execute:
            self.director._default_agent_execute(
                self.sample_dir, opportunity or self._sample_opp(), self._builder_agent(), self._sample_profile(),
                revision_feedback=revision_feedback, revision_round=revision_round,
            )
        execute.assert_called_once()
        return execute.call_args.args[0]["prompt"]

    @staticmethod
    def _manifest():
        return {
            "unified_diff": "diff --git a/src/app.py b/src/app.py\n--- a/src/app.py\n+++ b/src/app.py\n@@ -1,2 +1,3 @@\n def add(a, b):\n+    # ok\n     return a + b\n",
            "files_changed_count": 1, "lines_changed_count": 1,
            "changed_files": [{"path": "src/app.py", "lines_added": 1, "lines_deleted": 0}],
        }

    def _seed_cycle(self, fingerprint):
        for gateway in ("agy_local", "codex_local"):
            self.db.upsert_adapter_capability(
                gateway, cli_version="1.0.0", binary_path=f"/usr/local/bin/{gateway}",
                supports_streaming=True, supports_cancellation=True, supports_native_resume=True,
                supports_readonly=True, supports_structured_out=True, supports_usage_metrics=True,
                verification_status="verified", production_enabled=True, verification_report={"ok": True},
            )
        return self.director._upsert_opportunities(self.sample_slug, [{
            **self._sample_opp(), "category": "factory_reliability_fix",
            "evidence": {"opportunity_mode": "reliability_upgrade"}, "expected_gain_pct": 10.0,
            "estimated_tokens": 5000, "roi_score": 5.0, "fingerprint": fingerprint,
        }])[0]

    @staticmethod
    def _passing_bench(wt_p, pr, base):
        return {
            "metrics": {
                "git_sha": "cand", "branch": "k", "source_files_count": 1, "effective_loc": 10,
                "duplicate_lines_est": 0, "dead_export_candidates": 0, "dependency_count": 0,
                "bundle_size_kb": 0.0, "client_js_kb": 0.0, "css_kb": 0.0, "typecheck_ms": None,
                "test_ms": 10.0, "perf_hotspots_count": 0, "lint_errors": 0, "type_errors": 0,
                "test_passed": 1, "test_failed": 0, "context_tokens_est": int((base or {}).get("context_tokens_est") or 100),
                "space_score": 100.0, "time_score": 100.0, "energy_score": 100.0, "composite_score": 100.0,
            },
            "details": {"test_status": "passed", "checks": {"verify_command": {"ok": True, "returncode": 0}}},
        }

    def _run_cycle(self, opp, critic, rounds=2, **kwargs):
        return self.director.run_cycle(
            self.sample_slug, opportunity_id=opp["id"], force_resource=True, dry_run=True,
            max_revision_rounds=rounds, benchmark_fn=self._passing_bench, critic_invoke_fn=critic,
            pre_critic_invoke_fn=lambda **kw: {
                "ok": True, "gateway": "codex_local", "model": "gpt-6.3-astra", "tokens_used": 10,
                "parsed": {"decision": "proceed", "risk_level": "low", "analysis": "ok", "guardrails": []},
            }, **kwargs,
        )

    def test_01_all_open_fixes_visible_and_required(self):
        items = [
            {"id": f"F{i}", "severity": "P0" if i == 11 else "P1", "status": "open",
             "text": f"Resolve blocker check_{i}", "evidence": f"src/app.py:{10+i}"}
            for i in range(1, 12)
        ]
        prompts = [
            self._capture_critic_prompt(pinned_required_fixes=items),
            self._capture_critic_prompt(gateway="custom_api_9router", model="cx/gpt-6.3-astra",
                                        pinned_required_fixes=items),
        ]
        for kind in ("council_critique", "verification_failed", "scope_violation"):
            prompts.append(self._capture_builder_prompt(revision_feedback={
                "kind": kind, "pinned_required_fixes": items,
            }))
        for prompt in prompts:
            for item in items:
                for value in (f"[{item['id']}]", item["text"], item["evidence"]):
                    self.assertIn(value, prompt)
        result = _inspect_critic_vote_consistency(
            {"vote": "approve", "pinned_fixes_status": [{"id": p["id"], "status": "fixed"} for p in items[:-1]]},
            revision_round=2, pinned_ids={p["id"]: p["text"] for p in items},
        )
        self.assertIn("F11", result["missing_pinned_ids"])
        self.assertTrue(result["contradiction_reasons"])

    def test_02_long_criteria_and_evidence(self):
        item = {"id": "F1", "text": "X" * 337 + "HTTP 403", "evidence": "Y" * 310 + "src/app.py:121"}
        for prompt in (
            self._capture_critic_prompt(pinned_required_fixes=[item]),
            self._capture_builder_prompt(revision_feedback={"pinned_required_fixes": [item]}),
        ):
            self.assertIn(item["text"], prompt)
            self.assertIn(item["evidence"], prompt)

    def test_03_fallback_without_ledger_preserves_all_open_fixes_and_filters_p2_p3(self) -> None:
        long_fix_11 = (
            "P0: src/app.py:88 — " + ("detail " * 42) + "FALLBACK_ELEVENTH_TAIL_MARKER"
        )
        self.assertGreater(len(long_fix_11), 300)
        req_fixes = [f"P1: src/app.py:{i} — fix fallback item {i}" for i in range(1, 11)] + [
            long_fix_11,
            "P2: optional cosmetic rename for later",
            "P3: nice-to-have docstring polish",
        ]
        debate_history = [{
            "round": 1,
            "phase": "council_review",
            "passed": False,
            "votes": [{
                "role_key": "astra_adversarial_analyst",
                "model_name": "gpt-6.3-astra",
                "vote": "revise",
                "external_cli_reviewed": True,
                "rationale": "Prior rationale summary " + ("R" * 600),
                "required_fixes": req_fixes,
            }],
        }]

        prompt = self._capture_critic_prompt(
            revision_round=2,
            debate_history=debate_history,
            pinned_required_fixes=None,
        )
        for i in range(1, 11):
            self.assertIn(f"fix fallback item {i}", prompt)
        self.assertIn("FALLBACK_ELEVENTH_TAIL_MARKER", prompt)
        self.assertIn("[F11]", prompt)
        self.assertNotIn("optional cosmetic rename for later", prompt)
        self.assertNotIn("nice-to-have docstring polish", prompt)
        # Rationale should stay compact rather than repeating raw 600-char wall when checklist exists
        self.assertNotIn("R" * 450, prompt)

    def test_04_checkpoint_resume_preserves_full_text_evidence_and_legacy_format(self) -> None:
        opp = self._seed_cycle("resume")
        # Create a real checkpoint with long text (~500 chars) and long evidence (~320 chars)
        text_tail = "CKPT_TEXT_TAIL_BEYOND_280"
        ev_tail = "CKPT_EVIDENCE_TAIL_BEYOND_220"
        long_text = "[P0] " + ("preserve full blocker context across checkpoint resume " * 8) + text_tail
        long_ev = "src/app.py:42 — " + ("detailed stacktrace and assertion proof " * 7) + ev_tail
        self.assertGreater(len(long_text), 350)
        self.assertLess(len(long_text), _REQUIRED_FIX_TEXT_MAX_CHARS)
        self.assertGreater(len(long_ev), 260)
        self.assertLess(len(long_ev), _FINDING_EVIDENCE_MAX_CHARS)

        # Export a real checkpoint patch using WorktreeManager
        base_sha = run_git(self.sample_dir, ["rev-parse", "HEAD"]).stdout.strip()
        wt_info = self.wt.create_worktree(
            project_dir=self.sample_dir,
            project_id=self.sample_slug,
            feature_id="ckpt_seed",
            run_id="run_ckpt_seed",
        )
        wt_tmp = Path(wt_info["worktree_path"])
        try:
            (wt_tmp / "src" / "app.py").write_text("def add(a, b):\n    # partial work\n    return a + b\n", encoding="utf-8")
            exp = self.wt.export_worktree_checkpoint(
                wt_path=wt_tmp,
                base_sha=base_sha,
                cycle_id="cyc_prev",
                project_slug=self.sample_slug,
                opportunity_id="opp_ckpt_1",
                outcome_class="NEEDS_REVISION",
                failure_reason="council_revise_exhausted",
                pinned_required_fixes=[
                    {"id": "F1", "severity": "P0", "status": "open", "round_added": 1, "text": long_text, "evidence": long_ev},
                    {"id": "F2", "severity": "P1", "status": "fixed", "round_added": 1, "fixed_in_round": 2, "text": "[P1] Already closed"},
                ],
                remaining_required_fixes=[long_text],
            )
            self.assertTrue(exp["saved"])
            ckpt_path = exp["checkpoint_path"]
        finally:
            self.wt.remove_worktree(
                project_dir=self.sample_dir,
                worktree_path=wt_tmp,
                branch_name=wt_info["worktree_branch"],
                delete_branch=True,
            )

        with self.db.transaction() as conn:
            conn.execute(
                "UPDATE kaizen_opportunities SET checkpoint_path = ?, checkpoint_cycle_id = ? WHERE id = ?",
                (ckpt_path, "cyc_prev", opp["id"]),
            )

        seen_pinned_in_critic: list[list[dict]] = []
        seen_builder_prompts: list[str] = []

        def _fake_builder(payload: dict, **kwargs) -> dict:
            seen_builder_prompts.append(str(payload.get("prompt") or ""))
            return {"ok": True, "reply": "fixed", "usage": {"total_tokens": 100}}

        def _critic(**kw) -> dict:
            seen_pinned_in_critic.append([dict(p) for p in (kw.get("pinned_required_fixes") or [])])
            return {
                "ok": True,
                "gateway": "codex_local",
                "model": "gpt-6.3-astra",
                "tokens_used": 50,
                "parsed": {
                    "vote": "approve",
                    "confidence": 0.98,
                    "rationale": "F1 fixed cleanly",
                    "required_fixes": [],
                    "pinned_fixes_status": [{"id": "F1", "status": "fixed", "note": "verified"}],
                },
            }

        with mock.patch.object(cli_adapters, "execute_prompt", side_effect=_fake_builder):
            res = self._run_cycle(opp, _critic)

        self.assertTrue(seen_pinned_in_critic, f"Expected critic call on resumed checkpoint: {res}")
        restored_f1 = seen_pinned_in_critic[0][0]
        self.assertIn(text_tail, restored_f1["text"])
        self.assertIn(ev_tail, restored_f1.get("evidence", ""))
        self.assertEqual(seen_pinned_in_critic[0][1].get("fixed_in_round"), 2)

        # Builder resumed Round-1 prompt must ALSO show full F1 criteria & evidence!
        self.assertTrue(seen_builder_prompts)
        self.assertIn("[F1]", seen_builder_prompts[0])
        self.assertIn(text_tail, seen_builder_prompts[0])
        self.assertIn(ev_tail, seen_builder_prompts[0])

        # Legacy checkpoint (remaining_required_fixes only, no pinned_required_fixes) still renders cleanly
        legacy_opp = dict(self._sample_opp())
        legacy_opp["resumed_checkpoint"] = {
            "applied": True,
            "mode": "clean",
            "checkpoint": {
                "cycle_id": "cyc_legacy",
                "changed_files": ["src/app.py"],
                "remaining_required_fixes": [f"Legacy fix item {i}" for i in range(1, 13)],
            },
        }
        legacy_prompt = self._capture_builder_prompt(opportunity=legacy_opp, revision_round=1)
        self.assertIn("Legacy fix item 1", legacy_prompt)
        self.assertIn("Legacy fix item 12", legacy_prompt)

    def test_05_compact_diff_preserves_middle_hunk_with_reliable_ref_and_keeps_invariants(self) -> None:
        target_path = "dashboard/control_plane/autonomous_director.py"
        big_diff, target_line = _build_large_multi_hunk_diff(
            path=target_path,
            num_hunks=16,
            target_hunk_index=8,
            target_sentinel="TARGET_MIDDLE_HUNK_SENTINEL_LINE_910",
        )
        small_diff = (
            "diff --git a/src/small_helper.py b/src/small_helper.py\n"
            "--- a/src/small_helper.py\n"
            "+++ b/src/small_helper.py\n"
            "@@ -1,2 +1,3 @@\n"
            " def ok():\n"
            "+    SMALL_HELPER_INTACT = True\n"
            "     return 1\n"
        )
        combined = big_diff + "\n" + small_diff
        self.assertGreater(len(combined), DEFAULT_CRITIC_CLI_DIFF_CHARS)
        self.assertLess(len(combined), DEFAULT_CRITIC_HTTP_DIFF_CHARS)

        # (a) Within HTTP budget: byte-for-byte identical even if priority_refs are provided
        pinned_ref = [{
            "id": "F1",
            "status": "open",
            "severity": "P0",
            "text": f"[P0] Fix regression at {target_path}:{target_line}",
            "evidence": f"{target_path}:{target_line}",
        }]
        http_pack, http_meta = _format_critic_diff_pack(
            {"unified_diff": combined},
            max_chars=DEFAULT_CRITIC_HTTP_DIFF_CHARS,
            priority_refs=pinned_ref,
        )
        self.assertEqual(http_pack, combined)
        self.assertFalse(http_meta["truncated"])

        # (b) Under CLI budget WITHOUT priority_refs: reproduces baseline head+tail losing middle hunk
        cli_baseline, cli_base_meta = _format_critic_diff_pack(
            {"unified_diff": combined},
            max_chars=DEFAULT_CRITIC_CLI_DIFF_CHARS,
        )
        self.assertTrue(cli_base_meta["truncated"])
        self.assertLessEqual(len(cli_baseline), DEFAULT_CRITIC_CLI_DIFF_CHARS)
        self.assertNotIn("TARGET_MIDDLE_HUNK_SENTINEL_LINE_910", cli_baseline)
        self.assertIn("SMALL_HELPER_INTACT = True", cli_baseline)

        # (c) Under CLI budget WITH reliable path+line ref: preserves middle hunk + head + tail + small file!
        cli_prio, cli_prio_meta = _format_critic_diff_pack(
            {"unified_diff": combined},
            max_chars=DEFAULT_CRITIC_CLI_DIFF_CHARS,
            priority_refs=pinned_ref,
        )
        self.assertTrue(cli_prio_meta["truncated"])
        self.assertLessEqual(len(cli_prio), DEFAULT_CRITIC_CLI_DIFF_CHARS)
        self.assertIn("TARGET_MIDDLE_HUNK_SENTINEL_LINE_910", cli_prio)
        self.assertIn("SMALL_HELPER_INTACT = True", cli_prio)
        # Head and tail of big file still partially represented so regressions elsewhere are not hidden
        self.assertIn("def section_0():", cli_prio)
        self.assertIn("extra_15_3", cli_prio)
        # Omitted regions are explicitly marked
        self.assertIn("chars omitted in dashboard/control_plane/autonomous_director.py", cli_prio)

        # (d) End-to-end through _invoke_external_critic_cli (CLI budget + contradiction retry)
        critic_prompt = self._capture_critic_prompt(
            gateway="codex_local",
            model="gpt-6.3-astra",
            diff_manifest={
                "unified_diff": combined,
                "files_changed_count": 2,
                "changed_files": [
                    {"path": target_path, "lines_added": 300, "lines_deleted": 0},
                    {"path": "src/small_helper.py", "lines_added": 1, "lines_deleted": 0},
                ],
            },
            revision_round=2,
            pinned_required_fixes=pinned_ref,
            contradiction_reasons=["Voted 'approve' without explicit 'fixed' confirmation for F1"],
            contradiction_retry=True,
        )
        self.assertIn("TARGET_MIDDLE_HUNK_SENTINEL_LINE_910", critic_prompt)
        self.assertIn("MANDATORY CONTRADICTION RE-EVALUATION", critic_prompt)

    def test_06_ambiguous_or_unreliable_refs_keep_exact_baseline_algorithm(self) -> None:
        diff_a, ln_a = _build_large_multi_hunk_diff(
            path="pkg_a/shared.py", num_hunks=12, target_hunk_index=6, target_sentinel="SENTINEL_A"
        )
        diff_b, _ = _build_large_multi_hunk_diff(
            path="pkg_b/shared.py", num_hunks=12, target_hunk_index=6, target_sentinel="SENTINEL_B"
        )
        dup_combined = diff_a + "\n" + diff_b
        budget = 14000

        base_pack, _ = _format_critic_diff_pack({"unified_diff": dup_combined}, max_chars=budget)

        # Ambiguous basename-only ref (`shared.py:710`) must NOT guess -> exact baseline output
        ambig_pack, _ = _format_critic_diff_pack(
            {"unified_diff": dup_combined},
            max_chars=budget,
            priority_refs=[{"id": "F1", "status": "open", "text": f"Fix shared.py:{ln_a}", "evidence": f"shared.py:{ln_a}"}],
        )
        self.assertEqual(ambig_pack, base_pack)

        # Keyword-only ref without line number -> exact baseline output
        kw_pack, _ = _format_critic_diff_pack(
            {"unified_diff": dup_combined},
            max_chars=budget,
            priority_refs=[{"id": "F1", "status": "open", "text": "Fix SENTINEL_A in pkg_a/shared.py", "evidence": "pkg_a/shared.py"}],
        )
        self.assertEqual(kw_pack, base_pack)

        # Exact disambiguated path (`pkg_a/shared.py:<ln_a>`) DOES prioritize pkg_a only
        exact_pack, _ = _format_critic_diff_pack(
            {"unified_diff": dup_combined},
            max_chars=budget,
            priority_refs=[{"id": "F1", "status": "open", "text": f"Fix pkg_a/shared.py:{ln_a}", "evidence": f"pkg_a/shared.py:{ln_a}"}],
        )
        self.assertIn("SENTINEL_A", exact_pack)
        self.assertLessEqual(len(exact_pack), budget)

        # Renamed file cited ONLY by old path -> unreliable -> exact baseline output
        ren_diff, ren_ln = _build_large_multi_hunk_diff(
            path="src/new_module.py", num_hunks=16, target_hunk_index=8, target_sentinel="RENAMED_SENTINEL"
        )
        ren_diff = ren_diff.replace(
            "diff --git a/src/new_module.py b/src/new_module.py\nindex 1111111..2222222 100644\n--- a/src/new_module.py",
            "diff --git a/src/old_module.py b/src/new_module.py\nrename from src/old_module.py\nrename to src/new_module.py\n--- a/src/old_module.py",
            1,
        )
        ren_base, _ = _format_critic_diff_pack({"unified_diff": ren_diff}, max_chars=DEFAULT_CRITIC_CLI_DIFF_CHARS)
        ren_old_ref, _ = _format_critic_diff_pack(
            {"unified_diff": ren_diff},
            max_chars=DEFAULT_CRITIC_CLI_DIFF_CHARS,
            priority_refs=[{"id": "F1", "status": "open", "text": f"Fix src/old_module.py:{ren_ln}", "evidence": f"src/old_module.py:{ren_ln}"}],
        )
        self.assertEqual(ren_old_ref, ren_base)

        # Renamed file moved to subdirectory with SAME basename (`shared.py` -> `sub/shared.py`):
        # basename-only ref must NOT match, while exact new path DOES match!
        moved_diff, moved_ln = _build_large_multi_hunk_diff(
            path="sub/shared.py", num_hunks=16, target_hunk_index=8, target_sentinel="MOVED_SAME_BASENAME_SENTINEL"
        )
        moved_diff = moved_diff.replace(
            "diff --git a/sub/shared.py b/sub/shared.py\nindex 1111111..2222222 100644\n--- a/sub/shared.py",
            "diff --git a/shared.py b/sub/shared.py\nrename from shared.py\nrename to sub/shared.py\n--- a/shared.py",
            1,
        )
        moved_base, _ = _format_critic_diff_pack({"unified_diff": moved_diff}, max_chars=DEFAULT_CRITIC_CLI_DIFF_CHARS)
        moved_basename_ref, _ = _format_critic_diff_pack(
            {"unified_diff": moved_diff},
            max_chars=DEFAULT_CRITIC_CLI_DIFF_CHARS,
            priority_refs=[{"id": "F1", "status": "open", "text": f"Fix shared.py:{moved_ln}", "evidence": f"shared.py:{moved_ln}"}],
        )
        self.assertEqual(moved_basename_ref, moved_base)
        moved_exact_ref, _ = _format_critic_diff_pack(
            {"unified_diff": moved_diff},
            max_chars=DEFAULT_CRITIC_CLI_DIFF_CHARS,
            priority_refs=[{"id": "F1", "status": "open", "text": f"Fix sub/shared.py:{moved_ln}", "evidence": f"sub/shared.py:{moved_ln}"}],
        )
        self.assertIn("MOVED_SAME_BASENAME_SENTINEL", moved_exact_ref)
        self.assertLessEqual(len(moved_exact_ref), DEFAULT_CRITIC_CLI_DIFF_CHARS)

        # Many priority hunks & huge single hunk under tight budget must stay strictly <= max_chars
        many_refs = [
            {"id": f"F{i}", "status": "open", "text": f"Fix pkg_a/shared.py:{100 + i * 100 + 5}", "evidence": f"pkg_a/shared.py:{100 + i * 100 + 5}"}
            for i in range(12)
        ]
        tight_many, _ = _format_critic_diff_pack({"unified_diff": diff_a}, max_chars=1800, priority_refs=many_refs)
        self.assertLessEqual(len(tight_many), 1800)

        huge_single = (
            "diff --git a/src/huge.py b/src/huge.py\n"
            "--- a/src/huge.py\n"
            "+++ b/src/huge.py\n"
            "@@ -1,1 +1,320 @@\n"
            + "".join(
                f"+{'HUGE_HUNK_CENTER_SENTINEL = 160' if i == 160 else f'row_{i:04d} = ' + 'w' * 55}\n"
                for i in range(1, 321)
            )
        )
        huge_pack, huge_meta = _format_critic_diff_pack(
            {"unified_diff": huge_single},
            max_chars=4000,
            priority_refs=[{"id": "F1", "status": "open", "text": "Fix src/huge.py:160", "evidence": "src/huge.py:160"}],
        )
        self.assertTrue(huge_meta["truncated"])
        self.assertLessEqual(len(huge_pack), 4000)
        self.assertIn("HUGE_HUNK_CENTER_SENTINEL = 160", huge_pack)

        # Diff without hunks (e.g. synthetic untracked file) works cleanly without error
        untracked = "--- /dev/null\n+++ b/src/new_file.py\n" + "".join(f"+line_{i} = {'x' * 60}\n" for i in range(400))
        ut_base, _ = _format_critic_diff_pack({"unified_diff": untracked}, max_chars=4000)
        ut_ref, ut_meta = _format_critic_diff_pack(
            {"unified_diff": untracked},
            max_chars=4000,
            priority_refs=[{"id": "F1", "status": "open", "text": "Fix src/new_file.py:200", "evidence": "src/new_file.py:200"}],
        )
        self.assertEqual(ut_ref, ut_base)
        self.assertTrue(ut_meta["truncated"])
        self.assertLessEqual(len(ut_ref), 4000)

    def test_07_upstream_diff_truncated_reflected_in_coverage_note(self) -> None:
        small_diff = (
            "diff --git a/src/app.py b/src/app.py\n"
            "--- a/src/app.py\n"
            "+++ b/src/app.py\n"
            "@@ -1,2 +1,3 @@\n"
            " def add(a, b):\n"
            "+    # small slice\n"
            "     return a + b\n"
        )
        pack, meta = _format_critic_diff_pack(
            {"unified_diff": small_diff, "diff_truncated": True},
            max_chars=DEFAULT_CRITIC_CLI_DIFF_CHARS,
        )
        self.assertEqual(pack, small_diff)
        self.assertTrue(meta["truncated"])
        self.assertTrue(meta.get("upstream_truncated"))

        prompt = self._capture_critic_prompt(
            diff_manifest={
                "unified_diff": small_diff,
                "diff_truncated": True,
                "files_changed_count": 1,
                "changed_files": [{"path": "src/app.py", "lines_added": 1, "lines_deleted": 0}],
            },
            revision_round=1,
        )
        self.assertIn("Diff Coverage: PARTIAL", prompt)
        self.assertIn("upstream_diff_truncated=True", prompt)
        self.assertNotIn("Diff Coverage: COMPLETE", prompt)

    def test_08_checklist_budget_exhaustion_prioritizes_open_over_fixed_and_reports_shortfall(self) -> None:
        huge_open = [
            {
                "id": f"F{i}",
                "severity": "P0",
                "status": "open",
                "text": f"[P0] Blocker {i}: " + ("critical verification detail " * 18),
                "evidence": f"src/app.py:{i} — " + ("proof " * 25),
            }
            for i in range(1, 16)
        ]
        fixed_items = [
            {"id": f"F{i}", "severity": "P1", "status": "fixed", "text": f"[P1] Fixed item {i}"}
            for i in range(16, 22)
        ]

        # Moderate budget: compacts open items & collapses fixed items, still keeps ALL 15 open IDs!
        rendered_mod, meta_mod = _format_pinned_fixes_checklist(
            huge_open + fixed_items,
            max_chars=2400,
        )
        self.assertLessEqual(len(rendered_mod), 2400)
        for i in range(1, 16):
            self.assertIn(f"[F{i}]", rendered_mod)
        self.assertTrue(meta_mod["open_truncated_ids"])
        self.assertIn("unfixed", rendered_mod.lower())

        # Tiny budget: cannot fit all 15 open items -> explicitly reports omitted IDs & keeps unverified warning
        rendered_tiny, meta_tiny = _format_pinned_fixes_checklist(
            huge_open + fixed_items,
            max_chars=420,
        )
        self.assertLessEqual(len(rendered_tiny), 420)
        self.assertTrue(meta_tiny["budget_exhausted"])
        self.assertTrue(meta_tiny["open_omitted_ids"])
        self.assertIn("unfixed", rendered_tiny.lower())
        for omitted_id in meta_tiny["open_omitted_ids"][:3]:
            self.assertIn(omitted_id, rendered_tiny)

    def test_09_f1_truncated_or_omitted_checklist_ids_stay_unverified_and_block_approval(self) -> None:
        # Reproduce 8 open blockers with ~775-char text + ~340-char evidence (> 8000-char checklist budget)
        eight_huge = [
            {
                "id": f"F{i}",
                "severity": "P1",
                "status": "open",
                "round_added": 1,
                "text": f"[P1] Blocker F{i}: " + (f"verify_criterion_{i}_" * 44)[:755],
                "evidence": f"src/app.py:{100 + i} — " + (f"proof_detail_{i}_" * 24)[:320],
            }
            for i in range(1, 9)
        ]
        for item in eight_huge:
            self.assertGreaterEqual(len(item["text"]), 760)
            self.assertGreaterEqual(len(item["evidence"]), 320)

        self._check_unverified(eight_huge)
        self._check_unverified([{"id": "F0", "text": "short", "status": "open"}, *eight_huge], vote="revise")

    def _check_unverified(self, items, vote="approve"):
        reply = json.dumps({
            "vote": vote, "confidence": 0.95, "rationale": "Checked.", "required_fixes": [],
            "pinned_fixes_status": [{"id": p["id"], "status": "fixed", "note": "ok"} for p in items],
        })
        critic = {**self._critic_agent(), "department": "review", "can_vote": True,
                  "voting_weight": 2.0, "mandatory_for_major": True}
        # A synthetic vote must not depend on the operator's live CLI quota.
        with mock.patch.object(self.director, "_is_critic_gateway_cooled_down", return_value=None), \
             mock.patch.object(cli_adapters, "execute_prompt", return_value={"ok": True, "reply": reply}):
            verdict = self.director._default_council_vote(
                spawned_agents=[*self._builder_agent(), critic], immutable_guard={"ok": True},
                pareto_verdict={"accepted": True, "opportunity_mode": "reliability_upgrade", "axis_gains_pct": {}},
                diff_manifest=self._manifest(), worktree_path=self.sample_dir, opportunity=self._sample_opp(),
                profile=self._sample_profile(), decision_impact={"is_major": True}, revision_round=2,
                pinned_required_fixes=[dict(p) for p in items],
            )
        self.assertFalse(verdict["passed"])
        external, = [v for v in verdict["votes"] if v.get("external_cli_reviewed")]
        if vote == "approve":
            self.assertEqual(external["vote"], "revise")
            self.assertTrue(external["contradictory_approval_blocked"])
        statuses = {p["id"]: p["status"] for p in external["pinned_fixes_status"]}
        ledger = _sync_pinned_required_fixes([dict(p) for p in items], votes=verdict["votes"], round_num=2)
        for item in ledger:
            visible = item["id"] == "F0"
            self.assertEqual(statuses[item["id"]], "fixed" if visible else "unfixed")
            self.assertEqual(item["status"], "fixed" if visible else "open")

    def test_10_f2_scope_violation_preserves_open_pinned_checklist_in_builder_prompt(self) -> None:
        pinned = [
            {
                "id": "F1",
                "severity": "P0",
                "status": "open",
                "round_added": 1,
                "text": "[P0] Close critical race condition in add() within src/app.py",
                "evidence": "src/app.py:42 — race observed under concurrent inputs",
            },
            {
                "id": "F2",
                "severity": "P1",
                "status": "fixed",
                "round_added": 1,
                "fixed_in_round": 2,
                "text": "[P1] Already closed item",
            },
        ]
        # Direct builder prompt check for scope_violation branch
        sv_prompt = self._capture_builder_prompt(
            revision_round=3,
            revision_feedback={
                "kind": "scope_violation",
                "round": 2,
                "reasons": ["Out-of-scope file edit blocked: NEVER modify [\"README.md\"]"],
                "out_of_scope_paths": ["README.md"],
                "approved_scope_paths": ["src/app.py"],
                "test_tail": "",
                "pinned_required_fixes": pinned,
            },
        )
        self.assertIn("[F1]", sv_prompt)
        self.assertIn("Close critical race condition in add()", sv_prompt)
        self.assertIn("src/app.py:42", sv_prompt)
        self.assertNotIn("[F2]", sv_prompt, "Already-fixed items should not clutter scope_violation checklist")

        opp = self._seed_cycle("scope")
        builder_prompts: list[str] = []
        builder_calls = {"n": 0}
        critic_calls = {"n": 0}

        def _fake_builder_chain(payload: dict, **kwargs) -> dict:
            builder_calls["n"] += 1
            builder_prompts.append(str(payload.get("prompt") or ""))
            wt = Path(payload["cwd"])
            if builder_calls["n"] == 1:
                (wt / "src" / "app.py").write_text("def add(a, b):\n    # r1\n    return a + b\n", encoding="utf-8")
            elif builder_calls["n"] == 2:
                # Trigger pure scope_violation by modifying an out-of-scope file
                (wt / "unrelated_outside_scope.txt").write_text("oops\n", encoding="utf-8")
            else:
                (wt / "src" / "app.py").write_text("def add(a, b):\n    # r3 fixed F1\n    return a + b\n", encoding="utf-8")
            return {"ok": True, "reply": "done", "usage": {"total_tokens": 100}}

        def _critic_chain(**kw) -> dict:
            critic_calls["n"] += 1
            if critic_calls["n"] == 1:
                return {
                    "ok": True,
                    "gateway": "codex_local",
                    "model": "gpt-6.3-astra",
                    "tokens_used": 50,
                    "parsed": {
                        "vote": "revise",
                        "confidence": 0.9,
                        "rationale": "Need F1 fixed.",
                        "required_fixes": ["[P1] Keep F1 criteria across scope violation (src/app.py:2)"],
                    },
                }
            return {
                "ok": True,
                "gateway": "codex_local",
                "model": "gpt-6.3-astra",
                "tokens_used": 50,
                "parsed": {
                    "vote": "approve",
                    "confidence": 0.98,
                    "rationale": "F1 fixed cleanly.",
                    "required_fixes": [],
                    "pinned_fixes_status": [{"id": "F1", "status": "fixed", "note": "ok"}],
                },
            }

        with mock.patch.object(cli_adapters, "execute_prompt", side_effect=_fake_builder_chain):
            res = self._run_cycle(opp, _critic_chain, rounds=3)
        self.assertEqual(len(builder_prompts), 3, f"Expected 3 builder rounds (r1 -> scope_viol -> r3): {res}")
        self.assertIn("FIX OUT-OF-SCOPE FILE VIOLATION", builder_prompts[2])
        self.assertIn("[F1]", builder_prompts[2])
        self.assertIn("Keep F1 criteria across scope violation", builder_prompts[2])
        self.assertIn("src/app.py:2", builder_prompts[2])

    def test_11_f3_empty_ledger_fallback_filters_p2_p3_and_deduplicates(self) -> None:
        # Reproduce revise vote with ONLY P2/P3 items: ledger, critic checklist, and builder checklist must ALL stay empty!
        p2_p3_votes = [{
            "role_key": "astra_adversarial_analyst",
            "model_name": "gpt-6.3-astra",
            "vote": "revise",
            "external_cli_reviewed": True,
            "rationale": "Only minor style polish noted.",
            "required_fixes": [
                "P2: optional helper rename for readability",
                "**P3**: add extra docstring comments",
            ],
        }]
        ledger: list[dict] = []
        _sync_pinned_required_fixes(ledger, votes=p2_p3_votes, round_num=1, include_new_findings=True)
        self.assertEqual(ledger, [])

        critic_prompt = self._capture_critic_prompt(
            revision_round=2,
            debate_history=[{"round": 1, "phase": "council_review", "passed": False, "votes": p2_p3_votes}],
            pinned_required_fixes=[],
        )
        self.assertNotIn("optional helper rename for readability", critic_prompt)
        self.assertNotIn("add extra docstring comments", critic_prompt)

        builder_p2p3_prompt = self._capture_builder_prompt(
            revision_round=2,
            revision_feedback={
                "kind": "council_critique",
                "round": 1,
                "critics": [{"model": "gpt-6.3-astra", "vote": "revise", "rationale": "Only minor style polish noted."}],
                "pinned_required_fixes": [],
                "required_fixes": [
                    "P2: optional helper rename for readability",
                    "**P3**: add extra docstring comments",
                ],
            },
        )
        self.assertNotIn("optional helper rename for readability", builder_p2p3_prompt)
        self.assertNotIn("add extra docstring comments", builder_p2p3_prompt)
        self.assertNotIn("Pinned Scope-Locked Required Fixes", builder_p2p3_prompt)

        # When raw required_fixes contains duplicate formatted P1 + P2 items and ledger is absent:
        # deduplicates into single canonical F1 with merged evidence and drops P2!
        builder_dedup_prompt = self._capture_builder_prompt(
            revision_round=2,
            revision_feedback={
                "kind": "council_critique",
                "round": 1,
                "critics": [{"model": "gpt-6.3-astra", "vote": "revise", "rationale": "Fix crash."}],
                "required_fixes": [
                    "**P1**: Guard null pointer in add() (src/app.py:12)",
                    "[P1] Guard null pointer in add()",
                    "P2: cosmetic formatting tweak",
                ],
            },
        )
        self.assertIn("[F1]", builder_dedup_prompt)
        self.assertIn("Guard null pointer in add()", builder_dedup_prompt)
        self.assertIn("Evidence: src/app.py:12", builder_dedup_prompt)
        self.assertNotIn("[F2]", builder_dedup_prompt)
        self.assertNotIn("cosmetic formatting tweak", builder_dedup_prompt)

    def test_12_f4_large_hunk_replacement_prioritizes_new_side_coordinates(self) -> None:
        # Valid unified diff replacing 300 lines: 300 '-' lines followed by 300 '+' lines
        old_lines = [
            f"-{'OLD_DELETED_LINE_150_SENTINEL = 0' if i == 150 else f'old_var_{i:03d} = ' + 'a' * 48}\n"
            for i in range(1, 301)
        ]
        new_lines = [
            f"+{'NEW_ADDED_LINE_150_SENTINEL = 150' if i == 150 else f'new_var_{i:03d} = ' + 'b' * 48}\n"
            for i in range(1, 301)
        ]
        replace_300_diff = (
            "diff --git a/src/app.py b/src/app.py\n"
            "index 1111111..2222222 100644\n"
            "--- a/src/app.py\n"
            "+++ b/src/app.py\n"
            "@@ -1,300 +1,300 @@\n"
            + "".join(old_lines)
            + "".join(new_lines)
        )
        self.assertGreater(len(replace_300_diff), DEFAULT_CRITIC_CLI_DIFF_CHARS)

        # Reference src/app.py:150 under 16000 budget MUST focus on +new line 150 (NOT deleted -old line 150)!
        pack_150, meta_150 = _format_critic_diff_pack(
            {"unified_diff": replace_300_diff},
            max_chars=DEFAULT_CRITIC_CLI_DIFF_CHARS,
            priority_refs=[{
                "id": "F1",
                "status": "open",
                "text": "[P1] Fix calculation at src/app.py:150",
                "evidence": "src/app.py:150",
            }],
        )
        self.assertTrue(meta_150["truncated"])
        self.assertLessEqual(len(pack_150), DEFAULT_CRITIC_CLI_DIFF_CHARS)
        self.assertIn("NEW_ADDED_LINE_150_SENTINEL = 150", pack_150)

        # Reference src/app.py:1 must target +new_var_001 (not mistakenly match new_ln==1 on a '-' line!)
        pack_1, _ = _format_critic_diff_pack(
            {"unified_diff": replace_300_diff},
            max_chars=DEFAULT_CRITIC_CLI_DIFF_CHARS,
            priority_refs=[{
                "id": "F1",
                "status": "open",
                "text": "[P1] Check new line 1 at src/app.py:1",
                "evidence": "src/app.py:1",
            }],
        )
        self.assertLessEqual(len(pack_1), DEFAULT_CRITIC_CLI_DIFF_CHARS)
        self.assertIn("+new_var_001 =", pack_1)

        # Pure deletion hunk (new_cnt=0) still falls back cleanly to old-side coordinate
        del_only_diff = (
            "diff --git a/src/app.py b/src/app.py\n"
            "index 1111111..2222222 100644\n"
            "--- a/src/app.py\n"
            "+++ b/src/app.py\n"
            "@@ -1,300 +1,0 @@\n"
            + "".join(old_lines)
        )
        pack_del, _ = _format_critic_diff_pack(
            {"unified_diff": del_only_diff},
            max_chars=DEFAULT_CRITIC_CLI_DIFF_CHARS,
            priority_refs=[{
                "id": "F1",
                "status": "open",
                "text": "[P1] Verify deleted guard at src/app.py:150",
                "evidence": "src/app.py:150",
            }],
        )
        self.assertLessEqual(len(pack_del), DEFAULT_CRITIC_CLI_DIFF_CHARS)
        self.assertIn("OLD_DELETED_LINE_150_SENTINEL = 0", pack_del)

    def _check_ambiguous(self, old, first, second, ambiguous):
        def section(path):
            return _build_large_multi_hunk_diff(path, num_hunks=12, target_hunk_index=6,
                                                target_sentinel=f"hit_{path}")[0]
        a = section(first)
        if old:
            a = a.replace(
                f"diff --git a/{first} b/{first}\nindex 1111111..2222222 100644\n--- a/{first}",
                f"diff --git a/{old} b/{first}\nrename from {old}\nrename to {first}\n--- a/{old}",
            )
        manifest = {"unified_diff": a + "\n" + section(second)}
        baseline, _ = _format_critic_diff_pack(manifest, max_chars=14000)
        for path in (ambiguous, first, second):
            packed, meta = _format_critic_diff_pack(
                manifest, max_chars=14000,
                priority_refs=[{"id": "F1", "status": "open", "text": f"Fix {path}:710"}],
            )
            if path == ambiguous:
                self.assertEqual(packed, baseline)
                self.assertEqual(meta["prioritized_files"], [])
            else:
                self.assertIn(f"hit_{path}", packed)
                self.assertEqual(meta["prioritized_files"], [path])

    def test_13_renames_and_ambiguous_suffixes(self):
        self._check_ambiguous("shared.py", "sub/shared.py", "pkg/shared.py", "shared.py")
        self._check_ambiguous("old/sub/shared.py", "a/sub/shared.py", "b/sub/shared.py", "sub/shared.py")
        self._check_ambiguous("legacy/shared.py", "core/new_name.py", "pkg/shared.py", "shared.py")

    def test_14_f6_severity_prefix_does_not_silently_truncate_text_and_pre_truncation_blocks_approval(self) -> None:
        # (a) Exact 800-char text WITHOUT leading `[P1]` + separate `severity="P1"` must NOT lose its last 5 chars
        tail_800 = "TAIL_EXACT_800"
        exact_800_text = ("x" * (_REQUIRED_FIX_TEXT_MAX_CHARS - len(tail_800))) + tail_800
        self.assertEqual(len(exact_800_text), _REQUIRED_FIX_TEXT_MAX_CHARS)
        rendered_800, meta_800 = _format_pinned_fixes_checklist(
            [{
                "id": "F1",
                "severity": "P1",
                "status": "open",
                "round_added": 1,
                "text": exact_800_text,
                "evidence": "src/app.py:42",
            }],
            max_chars=8000,
        )
        self.assertIn("[P1] ", rendered_800)
        self.assertIn(tail_800, rendered_800, "Prepending [P1] must NEVER slice off the end of 800-char text")
        self.assertEqual(meta_800["open_truncated_ids"], [])

        # (b) Over-canonical text (>800) or evidence (>400) MUST be recorded in open_truncated_ids even in Tier 1
        over_text_item = {
            "id": "F1",
            "severity": "P1",
            "status": "open",
            "round_added": 1,
            "text": "y" * (_REQUIRED_FIX_TEXT_MAX_CHARS + 15),
            "evidence": "src/app.py:10",
        }
        over_ev_item = {
            "id": "F2",
            "severity": "P0",
            "status": "open",
            "round_added": 1,
            "text": "[P0] Short text with oversized evidence",
            "evidence": "src/app.py:20 — " + ("z" * _FINDING_EVIDENCE_MAX_CHARS),
        }
        rendered_over, meta_over = _format_pinned_fixes_checklist(
            [over_text_item, over_ev_item],
            max_chars=8000,
        )
        self.assertEqual(meta_over["open_truncated_ids"], ["F1", "F2"])
        self.assertIn("BUDGET NOTICE", rendered_over)
        self._check_unverified([over_text_item, over_ev_item])

    def test_15_f7_checkpoint_restore_canonicalizes_legacy_remaining_fixes_and_preserves_valid_ledger(self) -> None:
        # (a) Empty pinned_required_fixes + P2/P3-only remaining_required_fixes -> returns [] (NO P2/P3 blockers!)
        p2p3_ckpt = {
            "cycle_id": "cyc_old_1",
            "pinned_required_fixes": [],
            "remaining_required_fixes": [
                "P2: optional helper rename",
                "**P3**: add extra docstring comments",
            ],
        }
        self.assertEqual(_restore_pinned_fixes_from_checkpoint(p2p3_ckpt), [])

        # Builder resumed Round-1 prompt must NOT recreate P2/P3 blockers either
        p2p3_opp = dict(self._sample_opp())
        p2p3_opp["resumed_checkpoint"] = {"applied": True, "mode": "clean", "checkpoint": p2p3_ckpt}
        p2p3_prompt = self._capture_builder_prompt(opportunity=p2p3_opp, revision_round=1)
        self.assertNotIn("optional helper rename", p2p3_prompt)
        self.assertNotIn("add extra docstring comments", p2p3_prompt)

        # (b) Legacy checkpoint without pinned_required_fixes deduplicates P1 and drops P2/P3
        legacy_mixed = _restore_pinned_fixes_from_checkpoint({
            "cycle_id": "cyc_old_2",
            "remaining_required_fixes": [
                "**P1**: Guard null crash in add() (src/app.py:19)",
                "[P1] Guard null crash in add()",
                "P2: cosmetic formatting polish",
            ],
        })
        self.assertEqual(len(legacy_mixed), 1)
        self.assertEqual(legacy_mixed[0]["id"], "F1")
        self.assertEqual(legacy_mixed[0]["severity"], "P1")
        self.assertEqual(legacy_mixed[0]["evidence"], "src/app.py:19")
        self.assertIn("Guard null crash in add()", legacy_mixed[0]["text"])

        # (c) Malformed/text-less pinned_required_fixes falls through to canonicalized remaining_required_fixes
        malformed_ledger = _restore_pinned_fixes_from_checkpoint({
            "cycle_id": "cyc_old_3",
            "pinned_required_fixes": [{"bad": "missing_text"}],
            "remaining_required_fixes": [
                "P3: nice-to-have cleanup",
                "[P0] Fix resource leak in worker (src/app.py:5)",
            ],
        })
        self.assertEqual(len(malformed_ledger), 1)
        self.assertEqual(malformed_ledger[0]["severity"], "P0")
        self.assertEqual(malformed_ledger[0]["evidence"], "src/app.py:5")

        # (d) Valid existing pinned_required_fixes ledger is preserved intact (ignoring remaining_required_fixes)
        existing_ledger = _restore_pinned_fixes_from_checkpoint({
            "cycle_id": "cyc_valid",
            "pinned_required_fixes": [
                {
                    "id": "F7",
                    "severity": "P1",
                    "status": "fixed",
                    "round_added": 2,
                    "fixed_in_round": 3,
                    "text": "[P1] Already verified fixed",
                },
                {
                    "id": "F9",
                    "severity": "P0",
                    "status": "open",
                    "round_added": 2,
                    "text": "[P0] Keep original ID and metadata",
                    "evidence": "src/app.py:88",
                },
            ],
            "remaining_required_fixes": ["P1: stale entry that must be ignored"],
        })
        self.assertEqual(len(existing_ledger), 2)
        self.assertEqual(existing_ledger[0]["id"], "F7")
        self.assertEqual(existing_ledger[0]["status"], "fixed")
        self.assertEqual(existing_ledger[0]["fixed_in_round"], 3)
        self.assertEqual(existing_ledger[1]["id"], "F9")
        self.assertEqual(existing_ledger[1]["evidence"], "src/app.py:88")


    def test_16_real_a_and_b_directories(self):
        self._check_ambiguous("old/sub/shared.py", "pkg/sub/shared.py", "b/sub/shared.py", "sub/shared.py")
        self._check_ambiguous(None, "a/sub/shared.py", "b/sub/shared.py", "sub/shared.py")
        self._check_ambiguous(None, "a/app.py", "app.py", "b/app.py")

    def test_legacy_severity_does_not_consume_criterion_budget(self):
        for n in (799, 800, 804, 805):
            with self.subTest(n=n):
                raw = "P1: " + "x" * (n - 13) + " HTTP 403"
                pending = _restore_pinned_fixes_from_checkpoint({"remaining_required_fixes": [raw]})
                self.assertTrue(pending[0]["text"].endswith("HTTP 403"))
                again = _restore_pinned_fixes_from_checkpoint({"pinned_required_fixes": pending})
                self.assertEqual(again, pending)
                prompt, meta = _format_pinned_fixes_checklist(again)
                if n <= 804:
                    self.assertIn("HTTP 403", prompt)
                    self.assertEqual(meta["open_truncated_ids"], [])
                else:
                    self.assertEqual(meta["open_truncated_ids"], ["F1"])
                    self._check_unverified(again)

    def test_resumed_ids_do_not_collide_with_new_findings(self):
        original = [{"id": "F2", "text": "previous criterion", "status": "open"}]
        items = _restore_pinned_fixes_from_checkpoint({"pinned_required_fixes": original})
        vote = {"external_cli_reviewed": True, "vote": "revise", "required_fixes": ["P1: new criterion"]}
        _sync_pinned_required_fixes(items, votes=[vote], round_num=2, include_new_findings=True)
        self.assertEqual([p["id"] for p in items], ["F2", "F3"])

    def test_oversize_patch_is_revised_before_review(self):
        opp = self._seed_cycle("shrink")
        prompts = []

        def builder(payload, **kwargs):
            prompts.append(payload["prompt"])
            count = 2501 if len(prompts) == 1 else 2500
            path = Path(payload["cwd"]) / "src/app.py"
            path.write_text("def add(a, b):\n    return a + b\n" + "# test\n" * count)
            return {"ok": True, "reply": "done"}

        critic = mock.Mock(return_value={
            "ok": True, "gateway": "codex_local", "model": "gpt-6.3-astra",
            "parsed": {"vote": "approve", "confidence": 0.98, "rationale": "ok", "required_fixes": []},
        })
        with mock.patch.object(cli_adapters, "execute_prompt", side_effect=builder):
            result = self._run_cycle(opp, critic, rounds=1)
        self.assertEqual(len(prompts), 2, result)
        self.assertIn("2501", prompts[1])
        self.assertIn("2500", prompts[1])
        critic.assert_called_once()
        self.assertEqual(critic.call_args.kwargs["diff_manifest"]["lines_changed_count"], 2500)

    def test_oversize_patch_exhaustion_keeps_checkpoint(self):
        opp = self._seed_cycle("oversized")
        critic = mock.Mock(side_effect=AssertionError("unexpected review"))

        def build(wt, *_):
            with (wt / "src/app.py").open("a") as f:
                f.write("# test\n" * 2501)
            return {"ok": True, "tokens_used": 10}

        result = self._run_cycle(opp, critic, rounds=0, executor_fn=build)
        critic.assert_not_called()
        self.assertEqual(result["outcome_class"], "NEEDS_REVISION", result)
        self.assertEqual(result["cycle"]["failure_reason"], "diff_too_large")
        meta = json.loads(Path(result["cycle"]["checkpoint_path"]).read_text())
        self.assertEqual(meta["lines_changed_count"], 2501)
        self.assertIn("2501", self._capture_builder_prompt(
            opportunity={**self._sample_opp(), "resumed_checkpoint": {"applied": True, "checkpoint": meta}},
            revision_round=1,
        ))

    def test_oversize_revision_preserves_prior_critic_requirements(self):
        opp = self._seed_cycle("pending")
        prompts = []

        def builder(payload, **kwargs):
            prompts.append(payload["prompt"])
            with (Path(payload["cwd"]) / "src/app.py").open("a") as f:
                f.write("# edit\n" * (1 if len(prompts) == 1 else 2500))
            return {"ok": True, "reply": "done"}

        critic = mock.Mock(return_value={
            "ok": True, "gateway": "codex_local", "model": "gpt-6.3-astra",
            "parsed": {"vote": "revise", "confidence": 0.97, "rationale": "missing test",
                       "required_fixes": ["P1: assert HTTP 403 (src/app.py:2)"]},
        })
        with mock.patch.object(cli_adapters, "execute_prompt", side_effect=builder):
            result = self._run_cycle(opp, critic, rounds=2)
        critic.assert_called_once()
        self.assertEqual(len(prompts), 3, result)
        self.assertIn("assert HTTP 403", prompts[2])
        self.assertIn("src/app.py:2", prompts[2])
        meta = json.loads(Path(result["cycle"]["checkpoint_path"]).read_text())
        self.assertIn("assert HTTP 403", meta["remaining_required_fixes"][0])
        self.assertEqual(meta["pinned_required_fixes"][0]["status"], "open")


if __name__ == "__main__":
    unittest.main()
