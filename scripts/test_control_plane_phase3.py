#!/usr/bin/env python3
"""Phase 3 Checkpoint Test Suite — Sandbox AC-26, Persistent Chat AC-13/AC-14, Context, Retention AC-19 & KPIs.

Covers:
  - AC-26: Unattended Proactive Repair hard-blocked unless ExecutionSandbox is enabled AND verified
    (even when project_policies.autonomy_repair == 1); SBPL writable-worktree cross-adapter & network deny rules
  - AC-13: Single persistent Conversation holds lightweight Q&A + multiple linked Work Items & Runs
  - AC-14: Mid-conversation CLI adapter switch preserves 100% chat_messages, records separate
    conversation_adapter_sessions, and reconstructs budgeted context via ContextCompiler
  - AC-19: Layered Storage Retention deletes expired raw stdout/stderr logs, nulls expired prompt text
    (keeping sha256 + provenance), rolls up & prunes old resource_snapshots, sweeps orphan worktrees —
    while preserving 100% of runs, run_events, verification_results, approvals, feature_deliveries, and chat
  - Context Compiler: strict token budgeting & benchmark against Phase 1 pilot baseline (223,221 tokens)
  - 3 North-Star KPIs: strict merged & post_merge_verified=1 filtering, exported exclusion, zero double-counting
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

SF_ROOT = Path(__file__).resolve().parent.parent
for _p in (str(SF_ROOT / "dashboard"), str(SF_ROOT / "scripts")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from test_control_plane_cp1 import _make_test_guard  # noqa: E402
from test_control_plane_phase2 import _init_sample_git_project, _wait_terminal  # noqa: E402
from control_plane.approval_service import ApprovalService  # noqa: E402
from control_plane.chat_service import ChatService  # noqa: E402
from control_plane.context_compiler import ContextCompiler, PHASE1_PILOT_BASELINE_TOKENS  # noqa: E402
from control_plane.contracts import (  # noqa: E402
    ExecutionProfile,
    ExecutionStatus,
    SandboxGateError,
    VerificationStatus,
)
from control_plane.db import ControlPlaneDB  # noqa: E402
from control_plane.governance_store import GovernanceStore  # noqa: E402
from control_plane.kpi import KPIEngine  # noqa: E402
from control_plane.resource_governor import ResourceGovernor  # noqa: E402
from control_plane.retention import RetentionManager  # noqa: E402
from control_plane.run_manager import RunManager  # noqa: E402
from control_plane.sandbox import SandboxGate, build_sbpl_profile  # noqa: E402
from control_plane.verifier import FixRunner  # noqa: E402
from control_plane.worktree_manager import WorktreeManager  # noqa: E402


class TestPhase3SandboxChatContextRetentionKPI(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="sf_phase3_")
        self.vol = Path(self._tmp.name) / "WD_BLACK"
        self.vol.mkdir()
        self.guard = _make_test_guard(self.vol)
        self.db = ControlPlaneDB(self.guard)
        self.db.initialize()
        self.gov = GovernanceStore(self.db)
        self.wt = WorktreeManager(self.guard)
        self.compiler = ContextCompiler()
        self.chat = ChatService(self.db, self.gov, self.compiler)
        self.retention = RetentionManager(self.db, self.guard, self.gov, self.wt)
        self.kpi = KPIEngine(self.db)
        self.governor = ResourceGovernor(
            self.db,
            self.guard,
            host_probe=lambda: {
                "ram_available_mb": 12000,
                "swap_used_mb": 0,
                "cpu_load_1m": 1.0,
                "wd_black_free_gb": 500.0,
                "heavy_workloads": [],
            },
        )
        # Register 2 verified adapters for AC-14 switching tests
        self.db.upsert_adapter_capability(
            "codex_local",
            cli_version="0.159.2",
            binary_path="/opt/homebrew/bin/codex",
            supports_streaming=True,
            supports_cancellation=True,
            supports_native_resume=True,
            supports_readonly=True,
            supports_structured_out=True,
            supports_usage_metrics=True,
            verification_status="verified",
            production_enabled=True,
        )
        self.db.upsert_adapter_capability(
            "claude_local",
            cli_version="2.0.0",
            binary_path="/opt/homebrew/bin/claude",
            supports_streaming=True,
            supports_cancellation=True,
            supports_native_resume=False,
            supports_readonly=True,
            supports_structured_out=True,
            supports_usage_metrics=True,
            verification_status="verified",
            production_enabled=True,
        )

        self.proj_dir = self.vol / "projects" / "products" / "gamma"
        self.head = _init_sample_git_project(self.proj_dir)
        with self.db.transaction() as conn:
            conn.execute(
                """
                INSERT INTO projects_ref(project_id, slug, display_name, canonical_path, status, updated_at)
                VALUES ('proj_gamma', 'gamma', 'gamma', ?, 'active', '2026-12-01T00:00:00Z')
                """,
                (str(self.proj_dir),),
            )

        self.approval = ApprovalService(self.db, self.guard, self.gov, self.wt)
        self.rm = RunManager(
            self.db,
            self.guard,
            self.governor,
            on_run_finished=self._on_finished,
            poll_interval_seconds=0.05,
        )
        self.gate = SandboxGate(
            enabled=True,
            volume_root=self.vol,
            verifier_fn=lambda **_kw: {"ok": True, "checks": [{"name": "mock_canary", "pass": True}]},
        )
        self.fixer = FixRunner(
            self.db,
            self.guard,
            self.rm,
            self.gov,
            self.wt,
            sf_root=SF_ROOT,
            use_sandbox=False,
            sandbox_gate_check=self.gate.assert_unattended_repair_allowed,
            approval_router=self.approval.route_after_verification,
        )

    def _on_finished(self, run_id: str) -> None:
        self.fixer.finalize_fix_run(run_id)

    def tearDown(self) -> None:
        self.rm.shutdown()
        self.db.close_all_connections()
        self._tmp.cleanup()

    def test_ac26_hard_sandbox_gate_and_phase3_sbpl_isolation(self) -> None:
        # 1) Verify SBPL profile for writable worktree denies live repo, factory.db, cross-adapter creds & outbound net
        wt_path = self.vol / "System" / "Temp" / "sf-worktrees" / "proj_gamma" / "run_1"
        scratch_path = self.vol / "System" / "Temp" / "sf-review-snapshots" / "run_1_scratch"
        sbpl = build_sbpl_profile(
            adapter_id="codex_local",
            execution_cwd=wt_path,
            run_scratch_dir=scratch_path,
            volume_root=self.vol,
            readonly_workspace=False,
            network_policy="deny_all",
            live_repo_root=self.proj_dir,
        )
        self.assertIn("(deny network-outbound)", sbpl)
        self.assertIn(str(self.proj_dir.resolve()), sbpl)
        self.assertIn(".claude", sbpl)
        self.assertIn(".gemini", sbpl)
        self.assertIn("Keychains", sbpl)
        self.assertIn("System/SoftwareFactory", sbpl)

        # 2) Even if project_policy has autonomy_repair = 1, UNVERIFIED SandboxGate MUST HARD-BLOCK unattended repair!
        self.gov.update_project_policy("proj_gamma", {"autonomy_repair": 1})
        self.assertFalse(self.gate.verified)

        def noop_fix(wt: Path, _a: int, _i: str) -> list[str]:
            return [
                sys.executable,
                "-c",
                f"from pathlib import Path; Path({str(wt / 'src/feat_a/calc.py')!r}).write_text('def add(a, b):\\n    return a + b\\n')",
            ]

        for surf in ("schedule", "event"):
            with self.assertRaises(SandboxGateError):
                self.fixer.start_feature_fix(
                    project_slug="gamma",
                    feature_id="feat.a",
                    instructions="Unattended repair",
                    origin_surface=surf,
                    test_command=[sys.executable, "tests/test_feat_a.py"],
                    custom_cmd_builder=noop_fix,
                )

        # 3) Human-triggered repair ('feature') is STILL allowed while unattended is blocked
        human_run = self.fixer.start_feature_fix(
            project_slug="gamma",
            feature_id="feat.a",
            instructions="Human triggered repair",
            origin_surface="feature",
            test_command=[sys.executable, "tests/test_feat_a.py"],
            custom_cmd_builder=noop_fix,
        )
        _wait_terminal(self.db, human_run["id"])
        self.assertEqual(self.db.get_run(human_run["id"])["verification_status"], VerificationStatus.PASSED.value)
        self.approval.decide_approval(run_id=human_run["id"], action="discard", actor="human")

        # 4) Once SandboxGate passes empirical verification, unattended repair is unblocked for autonomy_repair=1
        rep = self.gate.verify()
        self.assertTrue(rep["ok"])
        self.assertTrue(self.gate.status()["unattended_repair_gate_open"])

        proactive_run = self.fixer.start_feature_fix(
            project_slug="gamma",
            feature_id="feat.a",
            instructions="Proactive sandbox-gated repair",
            origin_surface="schedule",
            test_command=[sys.executable, "tests/test_feat_a.py"],
            custom_cmd_builder=noop_fix,
        )
        _wait_terminal(self.db, proactive_run["id"])
        self.assertEqual(self.db.get_run(proactive_run["id"])["verification_status"], VerificationStatus.PASSED.value)

        # 5) If SandboxGate is disabled, even if verified was flipped, it MUST block again!
        disabled_gate = SandboxGate(enabled=False, volume_root=self.vol)
        disabled_gate.verify()
        self.assertFalse(disabled_gate.verified)
        with self.assertRaises(SandboxGateError):
            disabled_gate.assert_unattended_repair_allowed({"autonomy_repair": 1})

    def test_ac13_and_ac14_persistent_conversation_multi_work_items_and_cli_switch(self) -> None:
        conv = self.chat.create_conversation(
            project_id="proj_gamma",
            feature_id="feat.a",
            title="Stabilize feat.a",
        )
        cid = conv["id"]

        # Turn 1: Lightweight Q&A on codex_local -> ZERO work_items created!
        seen_handoffs: list[dict] = []

        def fake_qa(ctx: dict) -> dict:
            seen_handoffs.append(ctx)
            return {
                "reply": f"Explained feat.a via {ctx['adapter_id']} ({ctx['context_mode']})",
                "native_session_id": f"native_{ctx['adapter_id']}_001",
            }

        t1 = self.chat.send_message(
            conversation_id=cid,
            content="Why does calc.py subtract instead of add?",
            mode="qa",
            adapter_override="codex_local",
            qa_responder=fake_qa,
        )
        self.assertEqual(t1["route_mode"], "qa")
        self.assertIsNone(t1["work_item"])
        self.assertEqual(t1["adapter_id"], "codex_local")

        # Turn 2: Same adapter (codex_local, supports_native_resume=1) -> uses native_resume!
        t2 = self.chat.send_message(
            conversation_id=cid,
            content="Which test covers calc.py?",
            mode="qa",
            adapter_override="codex_local",
            qa_responder=fake_qa,
        )
        self.assertEqual(t2["context_mode"], "native_resume")
        self.assertEqual(t2["adapter_session"]["native_session_id"], "native_codex_local_001")

        # Turn 3 (AC-13): Create Work Item #1 + Run #1 inside the same conversation!
        def make_exec(ctx: dict) -> dict:
            seen_handoffs.append(ctx)
            wi = self.db.create_work_item(
                project_id="proj_gamma",
                feature_id=ctx["feature_id"],
                execution_profile=ctx["execution_profile"],
                title=ctx["content"][:80],
                origin_surface="chat",
                conversation_id=ctx["conversation_id"],
            )
            run = self.db.create_run(
                work_item_id=wi["id"],
                project_id="proj_gamma",
                feature_id=ctx["feature_id"],
                execution_profile=ctx["execution_profile"],
                adapter_id=ctx["adapter_id"],
                repo_root=str(self.proj_dir),
                execution_cwd=str(self.proj_dir),
                log_dir=str(self.guard.config.runs_log_dir / "chat_mock"),
            )
            return {"work_item": wi, "run": run, "reply": f"Started {wi['id']} on {ctx['adapter_id']}"}

        t3 = self.chat.send_message(
            conversation_id=cid,
            content="Fix the subtraction bug in calc.py",
            mode="work_item",
            adapter_override="codex_local",
            work_item_executor=make_exec,
        )
        self.assertEqual(t3["route_mode"], "work_item")
        self.assertIsNotNone(t3["work_item"])
        self.assertEqual(t3["work_item"]["conversation_id"], cid)

        # Turn 4 (AC-14): Switch CLI mid-conversation to claude_local + create Work Item #2!
        t4 = self.chat.send_message(
            conversation_id=cid,
            content="Run review feature feat.a after the fix",
            mode="work_item",
            adapter_override="claude_local",
            execution_profile="review",
            work_item_executor=make_exec,
        )
        self.assertTrue(t4["switched_adapter"])
        self.assertEqual(t4["adapter_id"], "claude_local")
        self.assertEqual(t4["context_mode"], "context_compiler_reconstructed")
        # Reconstructed context MUST carry prior conversation turns!
        reconstructed_prompt = seen_handoffs[-1]["compiled_context"]["prompt_context"]
        self.assertIn("Why does calc.py subtract instead of add?", reconstructed_prompt)
        self.assertIn("Fix the subtraction bug in calc.py", reconstructed_prompt)

        # Inspect full conversation: 100% history preserved, 2 adapter sessions, 2 Work Items, 2 Runs!
        detail = self.chat.get_conversation_detail(cid)
        self.assertEqual(detail["conversation"]["active_adapter"], "claude_local")
        self.assertEqual(len(detail["adapter_sessions"]), 2)
        self.assertEqual({s["adapter_id"] for s in detail["adapter_sessions"]}, {"codex_local", "claude_local"})
        self.assertEqual(len(detail["work_items"]), 2)
        self.assertEqual(len(detail["runs"]), 2)
        human_msgs = [m["content"] for m in detail["messages"] if m["sender"] == "human"]
        self.assertEqual(len(human_msgs), 4)

    def test_ac19_layered_retention_cleans_disposable_and_preserves_audit_and_chat(self) -> None:
        now = datetime(2026, 12, 1, 12, 0, 0, tzinfo=timezone.utc)
        old_35d = (now - timedelta(days=35)).strftime("%Y-%m-%dT%H:%M:%S.000000Z")
        old_20d = (now - timedelta(days=20)).strftime("%Y-%m-%dT%H:%M:%S.000000Z")
        recent_2d = (now - timedelta(days=2)).strftime("%Y-%m-%dT%H:%M:%S.000000Z")

        # Create Conversation + Messages (MUST survive retention 100%)
        conv = self.chat.create_conversation(project_id="proj_gamma", feature_id="feat.a")
        self.chat.append_message(conversation_id=conv["id"], sender="human", content="Keep forever")

        # Create Delivery + Work Item + Old Run (35d ago) + Recent Run (2d ago)
        deliv = self.gov.create_feature_delivery(project_id="proj_gamma", feature_id="feat.a")
        wi = self.db.create_work_item(
            project_id="proj_gamma",
            feature_id="feat.a",
            execution_profile="fix",
            title="Old fix",
            delivery_id=deliv["id"],
            conversation_id=conv["id"],
        )

        old_log_dir = self.guard.config.runs_log_dir / "run_old_35d"
        old_log_dir.mkdir(parents=True, exist_ok=True)
        (old_log_dir / "stdout.log").write_text("OLD RAW STDOUT " * 500, encoding="utf-8")
        (old_log_dir / "stderr.log").write_text("OLD RAW STDERR " * 200, encoding="utf-8")
        (old_log_dir / "exit.json").write_text('{"exit_code":0}', encoding="utf-8")

        recent_log_dir = self.guard.config.runs_log_dir / "run_recent_2d"
        recent_log_dir.mkdir(parents=True, exist_ok=True)
        (recent_log_dir / "stdout.log").write_text("RECENT RAW STDOUT", encoding="utf-8")

        r_old = self.db.create_run(
            work_item_id=wi["id"],
            project_id="proj_gamma",
            feature_id="feat.a",
            execution_profile="fix",
            adapter_id="codex_local",
            repo_root=str(self.proj_dir),
            execution_cwd=str(self.proj_dir),
            log_dir=str(old_log_dir),
        )
        self.db.transition_run_execution(r_old["id"], ExecutionStatus.CLAIMED.value)
        self.db.transition_run_execution(r_old["id"], ExecutionStatus.STARTING.value)
        self.db.transition_run_execution(r_old["id"], ExecutionStatus.RUNNING.value)
        self.db.transition_run_execution(r_old["id"], ExecutionStatus.SUCCEEDED.value, fields={"finished_at": old_35d})
        self.db.save_replay_snapshot(
            run_id=r_old["id"],
            rendered_prompt_redacted="SENSITIVE_EXPIRING_PROMPT_TEXT",
            prompt_sha256="sha_keep_forever_123",
            injected_context_refs=[{"kind": "feature_spec", "path": "feat.a.json"}],
            command_preview_redacted="codex exec",
            adapter_capabilities={"adapter_id": "codex_local"},
            standards_hash="std_keep_forever",
            project_os_digest="os_keep_forever",
        )
        # Backdate prompt_expires_at to 5 days ago
        with self.db.transaction() as conn:
            conn.execute(
                "UPDATE run_replay_snapshots SET prompt_expires_at = ? WHERE run_id = ?",
                (old_20d, r_old["id"]),
            )
            conn.execute("UPDATE runs SET created_at = ?, finished_at = ? WHERE id = ?", (old_35d, old_35d, r_old["id"]))

        verif = self.db.record_verification_result(
            run_id=r_old["id"],
            h1_deterministic=True,
            h2_security=True,
            h3_source_integrity=True,
            score=100.0,
            pillars={},
            violations=[],
            summary="Passed",
            findings=[],
            verification_status="passed",
            diff_hash="dh_keep_forever",
        )
        self.gov.record_approval(
            run_id=r_old["id"],
            work_item_id=wi["id"],
            verification_result_id=verif["id"],
            action="approve_merge",
            actor="human",
            diff_hash="dh_keep_forever",
            base_commit="abc",
            head_commit="def",
        )

        # Recent run (must KEEP stdout.log!)
        r_rec = self.db.create_run(
            work_item_id=wi["id"],
            project_id="proj_gamma",
            feature_id="feat.a",
            execution_profile="fix",
            adapter_id="codex_local",
            repo_root=str(self.proj_dir),
            execution_cwd=str(self.proj_dir),
            log_dir=str(recent_log_dir),
        )
        self.db.transition_run_execution(r_rec["id"], ExecutionStatus.CLAIMED.value)
        self.db.transition_run_execution(r_rec["id"], ExecutionStatus.STARTING.value)
        self.db.transition_run_execution(r_rec["id"], ExecutionStatus.RUNNING.value)
        self.db.transition_run_execution(r_rec["id"], ExecutionStatus.SUCCEEDED.value, fields={"finished_at": recent_2d})

        # Old resource_snapshots (>14d) -> must roll up to resource_daily_aggregates & prune raw rows
        with self.db.transaction() as conn:
            conn.execute(
                """
                INSERT INTO resource_snapshots(
                    captured_at, ram_available_mb, ram_pressure_level,
                    swap_used_mb, cpu_load_1m, wd_black_free_gb,
                    active_agent_runs, heavy_workloads_json, admitted_concurrency
                ) VALUES (?, 9000, 'normal', 100, 1.5, 1700.0, 1, '[]', 2)
                """,
                (old_20d,),
            )

        # Orphan worktree dir -> must be cleaned up
        orphan_wt = self.guard.config.worktrees_dir / "proj_gamma" / "orphan_wt_999"
        orphan_wt.mkdir(parents=True, exist_ok=True)
        (orphan_wt / "junk.txt").write_text("stale", encoding="utf-8")

        # Execute Layered Retention
        report = self.retention.run_retention(now_iso=now.strftime("%Y-%m-%dT%H:%M:%S.000000Z"))
        self.assertTrue(report["ok"])
        self.assertEqual(report["deleted_log_files_count"], 2)
        self.assertFalse((old_log_dir / "stdout.log").exists())
        self.assertFalse((old_log_dir / "stderr.log").exists())
        self.assertTrue((recent_log_dir / "stdout.log").exists())
        self.assertEqual(report["expired_prompts_nulled"], 1)
        self.assertEqual(report["pruned_resource_snapshots"], 1)
        self.assertFalse(orphan_wt.exists())

        # Verify 100% preservation of durable audit, provenance, aggregates, approvals, deliveries & chat!
        old_det = self.db.get_run_detail(r_old["id"])
        self.assertIsNone(old_det["replay"]["rendered_prompt_redacted"])
        self.assertEqual(old_det["replay"]["prompt_sha256"], "sha_keep_forever_123")
        self.assertEqual(old_det["replay"]["standards_hash"], "std_keep_forever")
        self.assertEqual(len(old_det["verifications"]), 1)
        self.assertGreaterEqual(len(old_det["events"]), 1)
        self.assertEqual(len(self.gov.list_approvals(r_old["id"])), 1)
        self.assertEqual(report["preserved_audit_counts"]["feature_deliveries"], 1)
        self.assertEqual(report["preserved_audit_counts"]["conversations"], 1)
        self.assertEqual(report["preserved_audit_counts"]["chat_messages"], 1)
        self.assertGreaterEqual(report["preserved_audit_counts"]["resource_daily_aggregates"], 1)

    def test_context_compiler_budget_and_pilot_benchmark(self) -> None:
        # Run against real language-extension/chat.response if present on disk, plus our synthetic project
        le_dir = SF_ROOT / "projects" / "learning" / "language-extension"
        target_dir = le_dir if (le_dir / "project-os/verification/features/chat.response.json").is_file() else self.proj_dir
        target_slug = "language-extension" if target_dir == le_dir else "gamma"
        target_feat = "chat.response" if target_dir == le_dir else "feat.a"

        compiled = self.compiler.compile_context(
            project_dir=target_dir,
            project_slug=target_slug,
            feature_id=target_feat,
            execution_profile="review",
            token_budget=4000,
        )
        self.assertTrue(compiled["within_budget"], compiled)
        self.assertLessEqual(compiled["context_tokens_est"], 4064)
        self.assertGreater(len(compiled["injected_context_refs"]), 0)
        bench = self.compiler.benchmark_vs_baseline(compiled, baseline_tokens=PHASE1_PILOT_BASELINE_TOKENS)
        self.assertGreater(bench["reduction_pct"], 95.0)

    def test_north_star_kpis_exact_formula_and_exported_exclusion(self) -> None:
        # Delivery 1: MERGED + POST_MERGE_VERIFIED (2 work items, 3 runs -> total cost $0.30, 3000 tok, 1 human interv, 120s TTVO)
        d1 = self.gov.create_feature_delivery(project_id="proj_gamma", feature_id="feat.a")
        with self.db.transaction() as conn:
            conn.execute("UPDATE feature_deliveries SET created_at = '2026-12-01T10:00:00.000000Z' WHERE id = ?", (d1["id"],))
        wi1a = self.db.create_work_item(project_id="proj_gamma", feature_id="feat.a", execution_profile="fix", title="d1-a", delivery_id=d1["id"])
        wi1b = self.db.create_work_item(project_id="proj_gamma", feature_id="feat.a", execution_profile="fix", title="d1-b", delivery_id=d1["id"])
        self.gov.increment_human_interventions(wi1a["id"], delta=1)
        for wi_x, cost, toks in ((wi1a, 0.10, 1000), (wi1a, 0.05, 500), (wi1b, 0.15, 1500)):
            r = self.db.create_run(
                work_item_id=wi_x["id"], project_id="proj_gamma", feature_id="feat.a",
                execution_profile="fix", adapter_id="codex_local",
                repo_root=str(self.proj_dir), execution_cwd=str(self.proj_dir), log_dir=str(self.guard.config.runs_log_dir),
            )
            self.db.transition_run_execution(r["id"], ExecutionStatus.CLAIMED.value)
            self.db.transition_run_execution(r["id"], ExecutionStatus.STARTING.value)
            self.db.transition_run_execution(r["id"], ExecutionStatus.RUNNING.value)
            self.db.transition_run_execution(r["id"], ExecutionStatus.SUCCEEDED.value, fields={"cost_usd": cost, "total_tokens": toks})
        v1 = self.db.record_verification_result(
            run_id=r["id"], h1_deterministic=True, h2_security=True, h3_source_integrity=True,
            score=100.0, pillars={}, violations=[], summary="pm1", findings=[], verification_status="passed",
        )
        self.gov.mark_delivery_merged(
            d1["id"],
            post_merge_verified=True,
            post_merge_verification_result_id=v1["id"],
            merged_at="2026-12-01T10:01:30.000000Z",
            post_merge_verified_at="2026-12-01T10:02:00.000000Z",  # 120s from created_at!
        )

        # Delivery 2: MERGED + POST_MERGE_VERIFIED (1 work item, 1 run -> $0.10, 1000 tok, 0 human interv, 60s TTVO)
        d2 = self.gov.create_feature_delivery(project_id="proj_gamma", feature_id="feat.b")
        with self.db.transaction() as conn:
            conn.execute("UPDATE feature_deliveries SET created_at = '2026-12-01T11:00:00.000000Z' WHERE id = ?", (d2["id"],))
        wi2 = self.db.create_work_item(project_id="proj_gamma", feature_id="feat.b", execution_profile="fix", title="d2", delivery_id=d2["id"])
        r2 = self.db.create_run(
            work_item_id=wi2["id"], project_id="proj_gamma", feature_id="feat.b",
            execution_profile="fix", adapter_id="codex_local",
            repo_root=str(self.proj_dir), execution_cwd=str(self.proj_dir), log_dir=str(self.guard.config.runs_log_dir),
        )
        self.db.transition_run_execution(r2["id"], ExecutionStatus.CLAIMED.value)
        self.db.transition_run_execution(r2["id"], ExecutionStatus.STARTING.value)
        self.db.transition_run_execution(r2["id"], ExecutionStatus.RUNNING.value)
        self.db.transition_run_execution(r2["id"], ExecutionStatus.SUCCEEDED.value, fields={"cost_usd": 0.10, "total_tokens": 1000})
        v2 = self.db.record_verification_result(
            run_id=r2["id"], h1_deterministic=True, h2_security=True, h3_source_integrity=True,
            score=100.0, pillars={}, violations=[], summary="pm2", findings=[], verification_status="passed",
        )
        self.gov.mark_delivery_merged(
            d2["id"],
            post_merge_verified=True,
            post_merge_verification_result_id=v2["id"],
            merged_at="2026-12-01T11:00:45.000000Z",
            post_merge_verified_at="2026-12-01T11:01:00.000000Z",  # 60s from created_at!
        )

        # Delivery 3: EXPORTED branch (high cost $9.99, 5 human interventions) -> MUST BE EXCLUDED from Verified KPIs!
        d3 = self.gov.create_feature_delivery(project_id="proj_gamma", feature_id="feat.a")
        wi3 = self.db.create_work_item(project_id="proj_gamma", feature_id="feat.a", execution_profile="fix", title="d3-exp", delivery_id=d3["id"])
        self.gov.increment_human_interventions(wi3["id"], delta=5)
        r3 = self.db.create_run(
            work_item_id=wi3["id"], project_id="proj_gamma", feature_id="feat.a",
            execution_profile="fix", adapter_id="codex_local",
            repo_root=str(self.proj_dir), execution_cwd=str(self.proj_dir), log_dir=str(self.guard.config.runs_log_dir),
        )
        self.db.transition_run_execution(r3["id"], ExecutionStatus.CLAIMED.value)
        self.db.transition_run_execution(r3["id"], ExecutionStatus.STARTING.value)
        self.db.transition_run_execution(r3["id"], ExecutionStatus.RUNNING.value)
        self.db.transition_run_execution(r3["id"], ExecutionStatus.SUCCEEDED.value, fields={"cost_usd": 9.99, "total_tokens": 99999})
        self.gov.mark_delivery_exported(d3["id"])

        summary = self.kpi.compute_summary(project_id="proj_gamma")
        ns = summary["north_star_kpis"]
        self.assertEqual(ns["verified_merged_features"], 2)
        self.assertAlmostEqual(ns["cost_per_verified_feature_usd"], 0.20, places=5)       # ($0.30 + $0.10) / 2
        self.assertAlmostEqual(ns["tokens_per_verified_feature"], 2000.0, places=1)        # (3000 + 1000) / 2
        self.assertAlmostEqual(ns["time_to_verified_output_seconds"], 90.0, places=2)      # (120 + 60) / 2
        self.assertAlmostEqual(ns["human_interventions_per_completed_feature"], 0.5, places=3)  # (1 + 0) / 2
        self.assertEqual(summary["totals"]["delivery_status_counts"]["exported"], 1)


if __name__ == "__main__":
    unittest.main()
