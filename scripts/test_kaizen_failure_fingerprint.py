#!/usr/bin/env python3
"""Standalone regression tests for observe-only Kaizen failure fingerprinting & shadow replay."""

from __future__ import annotations

import json
import sqlite3
import statistics
import sys
import time
import tracemalloc
import unittest
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

SF_ROOT = Path(__file__).resolve().parent.parent
if str(SF_ROOT / "dashboard") not in sys.path:
    sys.path.insert(0, str(SF_ROOT / "dashboard"))

from control_plane.factory_self_optimizer import (  # noqa: E402
    _DIGEST_EXCLUDED_FIELDS,
    _extract_cycle_shadow_record,
    _pack_self_audit_digest_json,
    analyze_kaizen_failure_fingerprint_shadow,
    build_kaizen_context_key,
    build_kaizen_failure_signature,
    collect_factory_self_signals,
)
from control_plane.kaizen_benchmark import _fingerprint  # noqa: E402
from control_plane.kaizen_pareto import evaluate_pareto_ratchet  # noqa: E402


class _FullSchemaInMemoryDB:
    """In-memory SQLite DB matching production kaizen_* tables with a SQL query counter."""

    def __init__(self) -> None:
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row
        self.query_count = 0
        self.conn.executescript(
            """
            CREATE TABLE kaizen_profiles (
                project_slug TEXT PRIMARY KEY,
                verify_command TEXT NOT NULL DEFAULT ''
            );
            CREATE TABLE kaizen_snapshots (
                id TEXT PRIMARY KEY,
                project_slug TEXT NOT NULL,
                git_sha TEXT NOT NULL DEFAULT '',
                test_failed INTEGER NOT NULL DEFAULT 0,
                metrics_json TEXT NOT NULL DEFAULT '{}'
            );
            CREATE TABLE kaizen_opportunities (
                id TEXT PRIMARY KEY,
                project_slug TEXT NOT NULL,
                category TEXT NOT NULL DEFAULT '',
                target_paths_json TEXT NOT NULL DEFAULT '[]',
                evidence_json TEXT NOT NULL DEFAULT '{}',
                fingerprint TEXT NOT NULL DEFAULT '',
                root_cause_key TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'open',
                cooldown_until TEXT,
                attempt_count INTEGER NOT NULL DEFAULT 0,
                resolution_kind TEXT NOT NULL DEFAULT ''
            );
            CREATE TABLE kaizen_cycles (
                id TEXT PRIMARY KEY,
                project_slug TEXT NOT NULL,
                opportunity_id TEXT,
                axis TEXT NOT NULL DEFAULT 'energy',
                playbook_key TEXT NOT NULL DEFAULT '',
                merge_policy TEXT NOT NULL DEFAULT 'auto_merge_main',
                status TEXT NOT NULL DEFAULT 'discarded',
                outcome_class TEXT NOT NULL DEFAULT '',
                failure_reason TEXT NOT NULL DEFAULT '',
                approval_status TEXT NOT NULL DEFAULT '',
                base_sha TEXT NOT NULL DEFAULT '',
                baseline_snapshot_id TEXT NOT NULL DEFAULT '',
                candidate_snapshot_id TEXT NOT NULL DEFAULT '',
                builder_model TEXT NOT NULL DEFAULT '',
                resumed_from_cycle_id TEXT NOT NULL DEFAULT '',
                tokens_used ANY,
                summary TEXT NOT NULL DEFAULT '',
                rollback_reason TEXT NOT NULL DEFAULT '',
                immutable_guard_json TEXT NOT NULL DEFAULT '{}',
                council_verdict_json TEXT NOT NULL DEFAULT '{}',
                pareto_verdict_json TEXT NOT NULL DEFAULT '{}',
                started_at TEXT NOT NULL DEFAULT '',
                finished_at TEXT,
                created_at TEXT NOT NULL
            );
            """
        )

    def close(self) -> None:
        self.conn.close()

    @contextmanager
    def connection(self):
        outer = self

        class _CountingConn:
            def execute(self, sql: str, params: Any = ()):
                outer.query_count += 1
                return outer.conn.execute(sql, params)

        yield _CountingConn()

    def seed_profile(self, project_slug: str, verify_command: str) -> None:
        self.conn.execute(
            "INSERT OR REPLACE INTO kaizen_profiles (project_slug, verify_command) VALUES (?, ?)",
            (project_slug, verify_command),
        )

    def seed_snapshot(
        self,
        snap_id: str,
        *,
        project_slug: str = "factory",
        git_sha: str = "",
        test_failed: int = 0,
        metrics: dict[str, Any] | None = None,
    ) -> None:
        self.conn.execute(
            "INSERT INTO kaizen_snapshots (id, project_slug, git_sha, test_failed, metrics_json) VALUES (?, ?, ?, ?, ?)",
            (snap_id, project_slug, git_sha, test_failed, json.dumps(metrics or {}, ensure_ascii=False)),
        )

    def seed_opportunity(
        self,
        opp_id: str,
        *,
        project_slug: str = "factory",
        category: str = "factory_kaizen_meta_upgrade",
        target_paths: list[str] | None = None,
        evidence: dict[str, Any] | None = None,
        fingerprint: str = "",
        root_cause_key: str = "",
        status: str = "open",
        cooldown_until: str | None = None,
        attempt_count: int = 0,
    ) -> None:
        self.conn.execute(
            """
            INSERT INTO kaizen_opportunities (
                id, project_slug, category, target_paths_json, evidence_json,
                fingerprint, root_cause_key, status, cooldown_until, attempt_count
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                opp_id,
                project_slug,
                category,
                json.dumps(target_paths or [], ensure_ascii=False),
                json.dumps(evidence or {}, ensure_ascii=False),
                fingerprint,
                root_cause_key,
                status,
                cooldown_until,
                attempt_count,
            ),
        )

    def seed_cycle(
        self,
        cid: str,
        *,
        project_slug: str = "factory",
        opportunity_id: str = "",
        axis: str = "energy",
        playbook_key: str = "energy-architecture-hardener",
        merge_policy: str = "auto_merge_main",
        status: str = "discarded",
        outcome_class: str = "REJECTED",
        failure_reason: str = "candidate_tests_failed",
        approval_status: str = "",
        base_sha: str = "",
        baseline_snapshot_id: str = "",
        candidate_snapshot_id: str = "",
        builder_model: str = "agy_local/gemini-4-neon-high",
        tokens_used: Any = 0,
        summary: str = "",
        immutable_guard: dict[str, Any] | None = None,
        council_verdict: dict[str, Any] | None = None,
        pareto_verdict: dict[str, Any] | None = None,
        started_at: str = "",
        finished_at: str | None = None,
        created_at: str = "",
    ) -> None:
        ts = created_at or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        self.conn.execute(
            """
            INSERT INTO kaizen_cycles (
                id, project_slug, opportunity_id, axis, playbook_key, merge_policy,
                status, outcome_class, failure_reason, approval_status, base_sha,
                baseline_snapshot_id, candidate_snapshot_id, builder_model, tokens_used,
                summary, immutable_guard_json, council_verdict_json, pareto_verdict_json,
                started_at, finished_at, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                cid,
                project_slug,
                opportunity_id,
                axis,
                playbook_key,
                merge_policy,
                status,
                outcome_class,
                failure_reason,
                approval_status,
                base_sha,
                baseline_snapshot_id,
                candidate_snapshot_id,
                builder_model,
                tokens_used,
                summary,
                json.dumps(immutable_guard or {}, ensure_ascii=False),
                json.dumps(council_verdict or {}, ensure_ascii=False),
                json.dumps(pareto_verdict or {}, ensure_ascii=False),
                started_at or ts,
                finished_at or ts,
                ts,
            ),
        )


def _ts(base: datetime, minutes: int) -> str:
    return (base + timedelta(minutes=minutes)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _make_replay_cycle(
    t0: datetime,
    cid: str,
    *,
    start_m: int,
    finish_m: int,
    opp_id: str,
    base_sha: str = "sha_base_1",
    strategy: str = "strat_A",
    outcome: str = "REJECTED",
    status: str = "discarded",
    reason: str = "candidate_tests_failed",
    tests: list[str] | None = None,
    tokens: Any = 50000,
    pre_tokens: int = 5000,
    root_cause_key: str = "",
    is_flaky: bool = False,
) -> dict[str, Any]:
    return {
        "id": cid,
        "project_slug": "factory",
        "opportunity_id": opp_id,
        "root_cause_key": root_cause_key,
        "category": "factory_kaizen_meta_upgrade",
        "evidence": {"signal_source": "multi_agent_self_audit", "opportunity_mode": "reliability_upgrade"},
        "baseline_commit": base_sha,
        "harness_version": "hv1",
        "benchmark_env": {"python_version": "3.14.4", "verify_command": "python3 -m unittest scripts/test_a.py"},
        "proposal_scope": ["dashboard/control_plane/factory_self_optimizer.py"],
        "fix_strategy": strategy,
        "outcome_class": outcome,
        "status": status,
        "failure_reason": reason,
        "failed_test_ids": tests,
        "tokens_used": tokens,
        "pre_critique_tokens": pre_tokens,
        "is_flaky": is_flaky,
        "started_at": _ts(t0, start_m),
        "finished_at": _ts(t0, finish_m),
        "created_at": _ts(t0, start_m),
    }


def _seed_integration_db(db: _FullSchemaInMemoryDB, now: datetime) -> None:
    db.seed_profile("factory", "python3 -m unittest scripts/test_a.py")
    db.seed_profile("other-app", "npm test")

    db.seed_opportunity(
        "opp_dup_1",
        target_paths=["dashboard/control_plane/factory_self_optimizer.py"],
        evidence={
            "signal_source": "multi_agent_self_audit",
            "opportunity_mode": "reliability_upgrade",
            "harness_version": "hv1",
            "fix_strategy": "strat_repeat",
            "benchmark_env": {"python_version": "3.14.4", "os_name": "darwin"},
        },
    )
    db.seed_opportunity(
        "opp_dup_2",
        target_paths=["dashboard/control_plane/factory_self_optimizer.py"],
        evidence={
            "signal_source": "multi_agent_self_audit",
            "opportunity_mode": "reliability_upgrade",
            "harness_version": "hv1",
            "fix_strategy": "strat_repeat",
            "benchmark_env": {"python_version": "3.14.4", "os_name": "darwin"},
        },
    )
    db.seed_opportunity(
        "opp_alt_strat",
        target_paths=["dashboard/control_plane/factory_self_optimizer.py"],
        evidence={
            "signal_source": "multi_agent_self_audit",
            "opportunity_mode": "reliability_upgrade",
            "harness_version": "hv1",
            "fix_strategy": "strat_alternative",
            "benchmark_env": {"python_version": "3.14.4", "os_name": "darwin"},
        },
    )
    db.seed_snapshot(
        "snap_fail_2",
        git_sha="base_sha_a",
        test_failed=2,
        metrics={
            "verify_output_tail": (
                "FAIL: test_alpha (scripts.test_a.TestA.test_alpha)\n"
                "FAIL: test_beta (scripts.test_a.TestA.test_beta)\n"
            ),
            "checks": {"test": {"via": "verify_command", "failed": 2}},
        },
    )
    db.seed_snapshot(
        "snap_pass",
        git_sha="base_sha_a",
        test_failed=0,
        metrics={"checks": {"test": {"via": "verify_command", "failed": 0}}},
    )

    db.seed_cycle(
        "kcyc_sample_1",
        opportunity_id="opp_dup_1",
        base_sha="base_sha_a",
        candidate_snapshot_id="snap_fail_2",
        status="discarded",
        outcome_class="REJECTED",
        failure_reason="candidate_tests_failed",
        tokens_used=506858,
        council_verdict={"pre_critique": {"tokens_used": 26858}},
        started_at=_ts(now, -120),
        finished_at=_ts(now, -110),
        created_at=_ts(now, -120),
    )
    db.seed_cycle(
        "kcyc_sample_2",
        opportunity_id="opp_dup_2",
        base_sha="base_sha_a",
        candidate_snapshot_id="snap_fail_2",
        status="discarded",
        outcome_class="REJECTED",
        failure_reason="candidate_tests_failed",
        tokens_used=506859,
        council_verdict={"pre_critique": {"tokens_used": 26859}},
        started_at=_ts(now, -100),
        finished_at=_ts(now, -90),
        created_at=_ts(now, -100),
    )
    db.seed_cycle(
        "kcyc_alt_ok",
        opportunity_id="opp_alt_strat",
        base_sha="base_sha_a",
        candidate_snapshot_id="snap_pass",
        status="merged",
        outcome_class="MERGED",
        failure_reason="",
        tokens_used=42000,
        council_verdict={"pre_critique": {"tokens_used": 5000}},
        started_at=_ts(now, -80),
        finished_at=_ts(now, -70),
        created_at=_ts(now, -80),
    )
    noise = [
        ("kcyc_gw", "failed", "GATEWAY_UNAVAILABLE", "pre_critic_unavailable", 15000),
        ("kcyc_to", "failed", "INFRA_ERROR", "builder_timeout", 22000),
        ("kcyc_ed", "discarded", "REJECTED", "empty_diff", 18000),
        ("kcyc_hv", "discarded", "REJECTED", "immutable_harness_violation", 19000),
        ("kcyc_badtok", "discarded", "REJECTED", "council_rejected", -10),
    ]
    for idx, (cid, st, oc, fr, tok) in enumerate(noise, start=1):
        db.seed_cycle(
            cid,
            opportunity_id="opp_dup_1",
            base_sha="base_sha_a",
            status=st,
            outcome_class=oc,
            failure_reason=fr,
            tokens_used=tok,
            started_at=_ts(now, -60 + idx * 5),
            finished_at=_ts(now, -58 + idx * 5),
            created_at=_ts(now, -60 + idx * 5),
        )
    db.seed_cycle(
        "kcyc_other_1",
        project_slug="other-app",
        status="discarded",
        outcome_class="REJECTED",
        failure_reason="candidate_tests_failed",
        tokens_used=30000,
        created_at=_ts(now, -10),
    )


class TestKaizenFailureFingerprint(unittest.TestCase):
    BASE_ENV: dict[str, str] = {
        "python_version": "3.14.4",
        "os_name": "darwin",
        "verify_command": "python3 -m unittest scripts/test_a.py",
        "opportunity_mode": "reliability_upgrade",
    }

    def test_01_context_key_canonical_dedup_and_env_sanitization(self) -> None:
        ctx_a = build_kaizen_context_key(
            project_slug="factory",
            baseline_commit="abc1234",
            harness_version="harness-v1",
            benchmark_env=self.BASE_ENV,
            proposal_scope=["dashboard/control_plane/b.py", "./dashboard/control_plane/a.py", "dashboard/control_plane/a.py"],
            fix_strategy="strategy_alpha",
        )
        synthetic_api_val = "sk-proj-" + ("0" * 16) + "testonly"
        ctx_b = build_kaizen_context_key(
            project_slug="factory",
            baseline_commit="abc1234",
            harness_version="harness-v1",
            benchmark_env={
                **self.BASE_ENV,
                "OPENAI_API_KEY": synthetic_api_val,
                "TMPDIR": "/Volumes/WD_BLACK/System/Temp/sf_cli_sb_xyz999",
                "HOME": "/Users/sever",
                "raw_log": "full stdout dump",
            },
            proposal_scope=["dashboard/control_plane/a.py", "dashboard/control_plane/b.py"],
            fix_strategy="strategy_alpha",
        )
        self.assertTrue(ctx_a["complete"])
        self.assertEqual(ctx_a["status"], "complete")
        self.assertTrue(ctx_a["context_key"].startswith("ctx:v1:"))
        self.assertEqual(ctx_a["context_key"], ctx_b["context_key"])
        self.assertEqual(ctx_a["normalized_scope"], ["dashboard/control_plane/a.py", "dashboard/control_plane/b.py"])
        serialized_env = json.dumps(ctx_b["sanitized_env"])
        for forbidden in ("sk-proj-", "OPENAI_API_KEY", "TMPDIR", "/Users/sever", "raw_log", "sf_cli_sb_"):
            self.assertNotIn(forbidden, serialized_env)

    def test_02_context_key_volatile_path_normalization_and_delimiter_isolation(self) -> None:
        ctx_wt1 = build_kaizen_context_key(
            project_slug="factory",
            baseline_commit="abc1234",
            harness_version="harness-v1",
            benchmark_env={
                "verify_command": "python3 /Volumes/WD_BLACK/System/Temp/sf-worktrees/factory/kcyc_1/scripts/test_a.py",
            },
            proposal_scope=["dashboard/control_plane/a.py"],
            fix_strategy="strategy_alpha",
        )
        ctx_wt2 = build_kaizen_context_key(
            project_slug="factory",
            baseline_commit="abc1234",
            harness_version="harness-v1",
            benchmark_env={
                "verify_command": "python3 /Volumes/WD_BLACK/System/Temp/sf-worktrees/factory/kcyc_2/scripts/test_a.py",
            },
            proposal_scope=["dashboard/control_plane/a.py"],
            fix_strategy="strategy_alpha",
        )
        self.assertEqual(ctx_wt1["context_key"], ctx_wt2["context_key"])
        self.assertNotIn("kcyc_1", ctx_wt1["sanitized_env"]["verify_command"])

        # Raw _fingerprint joins with `|` (collides); canonical context key MUST NOT collide.
        self.assertEqual(_fingerprint("a|b", "c"), _fingerprint("a", "b|c"))
        delim_1 = build_kaizen_context_key(
            project_slug="factory",
            baseline_commit="a|b",
            harness_version="c",
            benchmark_env=self.BASE_ENV,
            proposal_scope=["dashboard/control_plane/a.py"],
            fix_strategy="s1",
        )
        delim_2 = build_kaizen_context_key(
            project_slug="factory",
            baseline_commit="a",
            harness_version="b|c",
            benchmark_env=self.BASE_ENV,
            proposal_scope=["dashboard/control_plane/a.py"],
            fix_strategy="s1",
        )
        self.assertNotEqual(delim_1["context_key"], delim_2["context_key"])

    def test_03_context_key_case_preservation_and_identity_sensitivity(self) -> None:
        ctx_a = build_kaizen_context_key(
            project_slug="factory",
            baseline_commit="abc1234",
            harness_version="harness-v1",
            benchmark_env=self.BASE_ENV,
            proposal_scope=["dashboard/control_plane/a.py", "dashboard/control_plane/b.py"],
            fix_strategy="strategy_alpha",
        )
        ctx_upper_path = build_kaizen_context_key(
            project_slug="factory",
            baseline_commit="abc1234",
            harness_version="harness-v1",
            benchmark_env=self.BASE_ENV,
            proposal_scope=["dashboard/Control_Plane/a.py", "dashboard/control_plane/b.py"],
            fix_strategy="strategy_alpha",
        )
        ctx_diff_base = build_kaizen_context_key(
            project_slug="factory",
            baseline_commit="def5678",
            harness_version="harness-v1",
            benchmark_env=self.BASE_ENV,
            proposal_scope=["dashboard/control_plane/a.py", "dashboard/control_plane/b.py"],
            fix_strategy="strategy_alpha",
        )
        ctx_diff_harness = build_kaizen_context_key(
            project_slug="factory",
            baseline_commit="abc1234",
            harness_version="harness-v2",
            benchmark_env=self.BASE_ENV,
            proposal_scope=["dashboard/control_plane/a.py", "dashboard/control_plane/b.py"],
            fix_strategy="strategy_alpha",
        )
        ctx_diff_env = build_kaizen_context_key(
            project_slug="factory",
            baseline_commit="abc1234",
            harness_version="harness-v1",
            benchmark_env={**self.BASE_ENV, "python_version": "3.12.0"},
            proposal_scope=["dashboard/control_plane/a.py", "dashboard/control_plane/b.py"],
            fix_strategy="strategy_alpha",
        )
        ctx_diff_strat = build_kaizen_context_key(
            project_slug="factory",
            baseline_commit="abc1234",
            harness_version="harness-v1",
            benchmark_env=self.BASE_ENV,
            proposal_scope=["dashboard/control_plane/a.py", "dashboard/control_plane/b.py"],
            fix_strategy="strategy_beta",
        )
        keys = {
            ctx_a["context_key"],
            ctx_upper_path["context_key"],
            ctx_diff_base["context_key"],
            ctx_diff_harness["context_key"],
            ctx_diff_env["context_key"],
            ctx_diff_strat["context_key"],
        }
        self.assertEqual(len(keys), 6)

    def test_04_context_key_missing_metadata_pre_post_separation_and_project_scope(self) -> None:
        ctx_missing = build_kaizen_context_key(
            project_slug="factory",
            baseline_commit=None,
            harness_version="harness-v1",
            benchmark_env=self.BASE_ENV,
            proposal_scope=["dashboard/control_plane/a.py"],
            fix_strategy="strategy_alpha",
        )
        ctx_lit_missing = build_kaizen_context_key(
            project_slug="factory",
            baseline_commit="missing",
            harness_version="harness-v1",
            benchmark_env=self.BASE_ENV,
            proposal_scope=["dashboard/control_plane/a.py"],
            fix_strategy="strategy_alpha",
        )
        self.assertFalse(ctx_missing["complete"])
        self.assertEqual(ctx_missing["status"], "partial")
        self.assertIn("baseline_commit", ctx_missing["missing_fields"])
        self.assertTrue(ctx_lit_missing["complete"])
        self.assertNotEqual(ctx_missing["context_key"], ctx_lit_missing["context_key"])

        # Post-execution candidate_metrics & immutable_guard MUST NOT leak into pre-execution context_key
        base_row = {
            "id": "cyc_pre",
            "project_slug": "factory",
            "base_sha": "sha_1",
            "opp_target_paths_json": '["dashboard/control_plane/factory_self_optimizer.py"]',
            "opp_evidence_json": json.dumps({"harness_version": "hv1", "fix_strategy": "s1", "benchmark_env": self.BASE_ENV}),
            "created_at": "2026-12-10T00:00:00.000000Z",
        }
        post_row = {
            **base_row,
            "immutable_guard": {"harness_version": "hv_post_leak"},
            "candidate_metrics": {
                "harness_version": "hv_post_leak",
                "benchmark_env": {"python_version": "9.9.9"},
                "checks": {"test": {"via": "candidate_post_only"}},
            },
        }
        rec_pre = _extract_cycle_shadow_record(base_row)
        rec_post = _extract_cycle_shadow_record(post_row)
        self.assertEqual(rec_pre["context"]["context_key"], rec_post["context"]["context_key"])

        ctx_other = build_kaizen_context_key(
            project_slug="other-app",
            baseline_commit="abc1234",
            harness_version="harness-v1",
            benchmark_env=self.BASE_ENV,
            proposal_scope=["src/index.ts"],
            fix_strategy="strategy_alpha",
        )
        self.assertFalse(ctx_other["applicable"])
        self.assertEqual(ctx_other["status"], "not_applicable")
        self.assertEqual(ctx_other["context_key"], "")

    def test_05_failure_signature_order_dupes_delimiters_casing_and_tail_parse(self) -> None:
        s1 = build_kaizen_failure_signature(
            outcome_class="REJECTED",
            failure_reason="candidate_tests_failed",
            failed_test_ids=["scripts.test_a.TestA.test_02", "scripts.test_a.TestA.test_01"],
        )
        s2 = build_kaizen_failure_signature(
            outcome_class="REJECTED",
            failure_reason="pareto_invariant_failed",
            failed_test_ids=[
                "scripts.test_a.TestA.test_01",
                "scripts.test_a.TestA.test_02",
                "scripts.test_a.TestA.test_01",
            ],
        )
        self.assertTrue(s1["eligible"])
        self.assertEqual(s1["failure_class"], "deterministic_test_regression")
        self.assertTrue(s1["failure_signature"].startswith("fail:v1:"))
        self.assertEqual(s1["failure_signature"], s2["failure_signature"])

        sd1 = build_kaizen_failure_signature(
            outcome_class="REJECTED",
            failure_reason="candidate_tests_failed",
            failed_test_ids=["pkg/a|b::test_1", "c"],
        )
        sd2 = build_kaizen_failure_signature(
            outcome_class="REJECTED",
            failure_reason="candidate_tests_failed",
            failed_test_ids=["pkg/a", "b::test_1|c"],
        )
        self.assertTrue(sd1["eligible"] and sd2["eligible"])
        self.assertNotEqual(sd1["failure_signature"], sd2["failure_signature"])

        sc1 = build_kaizen_failure_signature(
            outcome_class="REJECTED",
            failure_reason="candidate_tests_failed",
            failed_test_ids=["scripts.test_a.TestFoo.testBar"],
        )
        sc2 = build_kaizen_failure_signature(
            outcome_class="REJECTED",
            failure_reason="candidate_tests_failed",
            failed_test_ids=["scripts.test_a.testfoo.testbar"],
        )
        self.assertNotEqual(sc1["failure_signature"], sc2["failure_signature"])

        s_parsed_tail = build_kaizen_failure_signature(
            outcome_class="REJECTED",
            failure_reason="candidate_tests_failed",
            output_tail=(
                "FAIL: test_02 (scripts.test_a.TestA.test_02)\n"
                "ERROR: test_01 (scripts.test_a.TestA.test_01)\n"
            ),
            expected_failed_count=2,
        )
        self.assertTrue(s_parsed_tail["eligible"])
        self.assertEqual(s_parsed_tail["failure_signature"], s1["failure_signature"])

        # Parameterized unittest subTest & pytest bracketed params MUST remain distinct
        sp_u1 = build_kaizen_failure_signature(
            outcome_class="REJECTED",
            failure_reason="candidate_tests_failed",
            output_tail="FAIL: test_param (scripts.test_a.TestA.test_param) (case='alpha')\n",
            expected_failed_count=1,
        )
        sp_u2 = build_kaizen_failure_signature(
            outcome_class="REJECTED",
            failure_reason="candidate_tests_failed",
            output_tail="FAIL: test_param (scripts.test_a.TestA.test_param) (case='beta 2')\n",
            expected_failed_count=1,
        )
        self.assertTrue(sp_u1["eligible"] and sp_u2["eligible"])
        self.assertNotEqual(sp_u1["failure_signature"], sp_u2["failure_signature"])

        sp_p1 = build_kaizen_failure_signature(
            outcome_class="REJECTED",
            failure_reason="candidate_tests_failed",
            output_tail="FAILED tests/test_a.py::test_x[case 1 - alpha] - AssertionError: bad\n",
            expected_failed_count=1,
        )
        sp_p2 = build_kaizen_failure_signature(
            outcome_class="REJECTED",
            failure_reason="candidate_tests_failed",
            output_tail="FAILED tests/test_a.py::test_x[case 2 - beta] - AssertionError: bad\n",
            expected_failed_count=1,
        )
        self.assertTrue(sp_p1["eligible"] and sp_p2["eligible"])
        self.assertNotEqual(sp_p1["failure_signature"], sp_p2["failure_signature"])

    def test_06_failure_signature_rejects_count_only_and_truncated_ids(self) -> None:
        s_count_only = build_kaizen_failure_signature(
            outcome_class="REJECTED",
            failure_reason="candidate_tests_failed",
            failed_test_ids=None,
            expected_failed_count=21,
        )
        self.assertFalse(s_count_only["eligible"])
        self.assertEqual(s_count_only["failure_class"], "incomplete_data")
        self.assertEqual(s_count_only["failure_signature"], "")

        s_truncated_tail = build_kaizen_failure_signature(
            outcome_class="REJECTED",
            failure_reason="candidate_tests_failed",
            output_tail="FAIL: test_01 (scripts.test_a.TestA.test_01)\n",
            expected_failed_count=21,
        )
        self.assertFalse(s_truncated_tail["eligible"])
        self.assertEqual(s_truncated_tail["failure_class"], "incomplete_data")

        s_flag_trunc = build_kaizen_failure_signature(
            outcome_class="REJECTED",
            failure_reason="candidate_tests_failed",
            failed_test_ids=["scripts.test_a.TestA.test_01"],
            test_ids_truncated=True,
        )
        self.assertFalse(s_flag_trunc["eligible"])
        self.assertEqual(s_flag_trunc["failure_class"], "incomplete_data")

    def test_07_failure_signature_excludes_gateway_timeout_infra_flaky_and_non_test(self) -> None:
        excluded_cases = [
            (
                "gateway_pre_critic",
                dict(outcome_class="GATEWAY_UNAVAILABLE", failure_reason="pre_critic_unavailable", failed_test_ids=["T.a"]),
                "gateway_unavailable",
            ),
            (
                "timeout_reason",
                dict(outcome_class="INFRA_ERROR", failure_reason="builder_timeout", failed_test_ids=["T.a"]),
                "timeout",
            ),
            (
                "timeout_rc124",
                dict(
                    outcome_class="REJECTED",
                    failure_reason="candidate_tests_failed",
                    failed_test_ids=["T.a"],
                    candidate_metrics={"checks": {"verify_command": {"returncode": 124}}},
                ),
                "timeout",
            ),
            (
                "cmd_not_found_rc127",
                dict(
                    outcome_class="REJECTED",
                    failure_reason="candidate_tests_failed",
                    failed_test_ids=["T.a"],
                    pareto_verdict={"verdict": "infra_error", "reasons": ["exit code 127: command not found"]},
                ),
                "command_not_found",
            ),
            (
                "empty_diff",
                dict(outcome_class="REJECTED", failure_reason="empty_diff", failed_test_ids=["T.a"]),
                "empty_diff",
            ),
            (
                "harness_violation",
                dict(
                    outcome_class="REJECTED",
                    failure_reason="immutable_harness_violation",
                    immutable_guard={"ok": False},
                    failed_test_ids=["T.a"],
                ),
                "harness_violation",
            ),
            (
                "baseline_failed_outcome",
                dict(outcome_class="BASELINE_FAILED", failure_reason="baseline_preflight_failed", failed_test_ids=["T.a"]),
                "baseline_failure",
            ),
            (
                "baseline_preexisting_test_failed",
                dict(
                    outcome_class="REJECTED",
                    failure_reason="candidate_tests_failed",
                    failed_test_ids=["T.a"],
                    baseline_test_failed=2,
                ),
                "baseline_failure",
            ),
            (
                "infra_error_pareto",
                dict(
                    outcome_class="INFRA_ERROR",
                    failure_reason="verify_infra_error",
                    pareto_verdict={"verdict": "infra_error", "infra_error": True},
                    failed_test_ids=["T.a"],
                ),
                "infra_error",
            ),
            (
                "flaky_test",
                dict(
                    outcome_class="REJECTED",
                    failure_reason="candidate_tests_failed",
                    is_flaky=True,
                    failed_test_ids=["T.a"],
                ),
                "flaky_or_non_deterministic",
            ),
            (
                "council_rejected_non_test",
                dict(outcome_class="REJECTED", failure_reason="council_rejected", failed_test_ids=["T.a"]),
                "non_test_rejection",
            ),
            (
                "unknown_non_empty_reason",
                dict(outcome_class="REJECTED", failure_reason="unlisted_custom_reason", failed_test_ids=["T.a"]),
                "incomplete_data",
            ),
            (
                "non_failure_merged",
                dict(outcome_class="MERGED", status="merged", failure_reason="", failed_test_ids=["T.a"]),
                "non_failure",
            ),
        ]
        for label, kwargs, expected_cls in excluded_cases:
            with self.subTest(case=label):
                res = build_kaizen_failure_signature(**kwargs)
                self.assertFalse(res["eligible"], res)
                self.assertEqual(res["failure_class"], expected_cls, res)
                self.assertEqual(res["failure_signature"], "")

    def test_08_chronological_replay_strict_causality_and_suppression_dedup(self) -> None:
        t0 = datetime(2026, 12, 10, 0, 0, tzinfo=timezone.utc)
        cohort_clean = [
            # c1 fails at T=0..10 (deterministic)
            _make_replay_cycle(t0, "c1", start_m=0, finish_m=10, opp_id="opp_1", tests=["T.a", "T.b"], tokens=100000, pre_tokens=10000),
            # c2 starts at T=5 (CONCURRENT with c1 before T=10) -> MUST NOT match c1
            _make_replay_cycle(t0, "c2_concurrent", start_m=5, finish_m=15, opp_id="opp_2", tests=["T.a", "T.b"], tokens=90000, pre_tokens=10000),
            # c3 starts at T=20 on SAME opp_1 -> matched, ALREADY covered by existing suppression
            _make_replay_cycle(t0, "c3_same_opp", start_m=20, finish_m=25, opp_id="opp_1", tests=["T.a", "T.b"], tokens=80000, pre_tokens=10000),
            # c4 starts at T=30 on NEW opp_3 with SAME context & SAME failure -> NET-NEW repeat (70k after block)
            _make_replay_cycle(t0, "c4_net_new", start_m=30, finish_m=35, opp_id="opp_3", tests=["T.b", "T.a"], tokens=80000, pre_tokens=10000),
            # c5 starts at T=40 with DIFFERENT strategy -> MUST NOT match
            _make_replay_cycle(t0, "c5_diff_strat", start_m=40, finish_m=45, opp_id="opp_4", strategy="strat_B", tests=["T.a", "T.b"], tokens=60000, pre_tokens=5000),
            # c6 gateway error + invalid tokens -> MUST NOT poison deterministic history for c6b
            _make_replay_cycle(t0, "c6_gw_bad_tok", start_m=50, finish_m=55, opp_id="opp_5", strategy="strat_gw", outcome="GATEWAY_UNAVAILABLE", status="failed", reason="pre_critic_unavailable", tokens=-99, pre_tokens=0),
            _make_replay_cycle(t0, "c6b_after_gw", start_m=56, finish_m=58, opp_id="opp_5b", strategy="strat_gw", outcome="MERGED", status="merged", reason="", tests=[], tokens=30000, pre_tokens=3000),
            # c7 flaky + missing tokens -> MUST NOT poison deterministic history for c7b
            _make_replay_cycle(t0, "c7_flaky_null_tok", start_m=60, finish_m=65, opp_id="opp_6", strategy="strat_flaky", tests=["T.a"], tokens=None, pre_tokens=0, is_flaky=True),
            _make_replay_cycle(t0, "c7b_after_flaky", start_m=66, finish_m=68, opp_id="opp_6b", strategy="strat_flaky", outcome="MERGED", status="merged", reason="", tests=[], tokens=25000, pre_tokens=2000),
        ]
        rep = analyze_kaizen_failure_fingerprint_shadow(list(reversed(cohort_clean)), verification_cost_tokens=15000)
        self.assertEqual(rep["mode"], "observe_only")
        self.assertFalse(rep["blocked"])
        self.assertEqual(rep["status"], "evaluated")
        self.assertEqual(rep["token_quality"]["invalid_token_cycles"], 1)
        self.assertEqual(rep["token_quality"]["missing_token_cycles"], 1)
        self.assertEqual(rep["failure_classification_counts"]["gateway_unavailable"], 1)
        self.assertEqual(rep["failure_classification_counts"]["flaky_or_non_deterministic"], 1)
        self.assertEqual(rep["failure_classification_counts"]["deterministic_test_regression"], 5)

        r = rep["replay"]
        self.assertTrue(r["chronological_strict"])
        self.assertEqual(r["shadow_matched_cycles"], 2)
        self.assertEqual(r["already_covered_by_existing_suppression"], 1)
        self.assertEqual(r["net_new_shadow_matches"], 1)
        self.assertEqual(r["evidence_backed_repeat_failures"], 2)
        self.assertEqual(r["net_new_evidence_backed_repeats"], 1)
        self.assertEqual(r["success_after_similar_failure_count"], 0)
        self.assertEqual(r["tokens_after_block_point_net_new_repeats"], 70000)
        self.assertEqual(r["pre_block_tokens_excluded_net_new_repeats"], 10000)
        self.assertEqual(r["unknown_token_matched_cycles"], 0)
        self.assertEqual(r["verification_overhead_tokens_est"], 15000)
        self.assertEqual(r["net_avoidable_tokens_est"], 55000)
        self.assertTrue(rep["suppression_readiness"]["eligible_for_future_enforcement"])
        self.assertFalse(rep["suppression_readiness"]["vetoed"])

        # Mixed ISO formats (Z vs .500000Z vs +07:00), unfinished cycle (finished_at=None), mutable opp_cooldown_until, & unknown tokens
        c_unfin = _make_replay_cycle(t0, "c_unfin", start_m=0, finish_m=1, opp_id="opp_u1", strategy="strat_iso", tests=["T.a"], tokens=40000, pre_tokens=0)
        c_unfin["finished_at"] = None
        c_z = _make_replay_cycle(t0, "c_z", start_m=1, finish_m=2, opp_id="opp_u2", strategy="strat_iso", tests=["T.a"], tokens=40000, pre_tokens=0)
        c_z["started_at"] = "2026-12-10T00:01:00Z"
        c_z["finished_at"] = "2026-12-10T00:01:00.200000Z"
        c_z["opp_cooldown_until"] = "2026-12-11T00:00:00Z"  # mutable future table value MUST NOT leak
        c_tz = _make_replay_cycle(t0, "c_tz", start_m=2, finish_m=3, opp_id="opp_u3", strategy="strat_iso", tests=["T.a"], tokens=None, pre_tokens=0)
        c_tz["started_at"] = "2026-12-10T07:01:00.500000+07:00"  # 00:01:00.500000Z > c_z.finished_at
        c_tz["finished_at"] = "2026-12-10T07:02:00+07:00"
        rep_iso = analyze_kaizen_failure_fingerprint_shadow([c_tz, c_unfin, c_z], verification_cost_tokens=5000)
        self.assertEqual(rep_iso["replay"]["net_new_shadow_matches"], 1)
        self.assertEqual(rep_iso["replay"]["already_covered_by_existing_suppression"], 0)
        self.assertEqual(rep_iso["replay"]["unknown_token_matched_cycles"], 1)
        self.assertEqual(rep_iso["replay"]["unknown_token_net_new_repeats"], 1)

    def test_09_chronological_replay_vetoes_costly_verification_and_false_block_success(self) -> None:
        t0 = datetime(2026, 12, 10, 0, 0, tzinfo=timezone.utc)
        cohort_base = [
            _make_replay_cycle(t0, "c1", start_m=0, finish_m=10, opp_id="opp_1", tests=["T.a", "T.b"], tokens=100000, pre_tokens=10000),
            _make_replay_cycle(t0, "c2_net_new", start_m=20, finish_m=25, opp_id="opp_2", tests=["T.b", "T.a"], tokens=80000, pre_tokens=10000),
        ]

        rep_costly = analyze_kaizen_failure_fingerprint_shadow(cohort_base, verification_cost_tokens=80000)
        self.assertTrue(rep_costly["suppression_readiness"]["vetoed"])
        self.assertIn("verification_cost_exceeds_savings", rep_costly["suppression_readiness"]["veto_reasons"])
        self.assertLess(rep_costly["replay"]["net_avoidable_tokens_est"], 0)

        cohort_false_block = [
            *cohort_base,
            _make_replay_cycle(
                t0,
                "c3_known_success",
                start_m=30,
                finish_m=35,
                opp_id="opp_3",
                outcome="MERGED",
                status="merged",
                reason="",
                tests=[],
                tokens=40000,
                pre_tokens=5000,
            ),
        ]
        rep_veto = analyze_kaizen_failure_fingerprint_shadow(cohort_false_block, verification_cost_tokens=1000)
        self.assertEqual(rep_veto["replay"]["success_after_similar_failure_count"], 1)
        self.assertGreater(rep_veto["replay"]["success_rate_after_similar_failure_pct"], 0.0)
        self.assertTrue(rep_veto["suppression_readiness"]["vetoed"])
        self.assertFalse(rep_veto["suppression_readiness"]["eligible_for_future_enforcement"])
        self.assertIn("false_block_known_success", rep_veto["suppression_readiness"]["veto_reasons"])

    def test_10_chronological_replay_stops_at_coverage_when_identity_incomplete(self) -> None:
        t0 = datetime(2026, 12, 10, 0, 0, tzinfo=timezone.utc)
        cohort_partial = [
            {
                "id": "partial_1",
                "project_slug": "factory",
                "base_sha": "sha_1",
                "status": "discarded",
                "outcome_class": "REJECTED",
                "failure_reason": "candidate_tests_failed",
                "tokens_used": 500000,
                "created_at": _ts(t0, 1),
            }
        ]
        rep_partial = analyze_kaizen_failure_fingerprint_shadow(cohort_partial)
        self.assertEqual(rep_partial["status"], "coverage_only_insufficient_identity")
        self.assertEqual(rep_partial["field_coverage"]["harness_version"]["present"], 0)
        self.assertEqual(rep_partial["field_coverage"]["failed_test_ids"]["present"], 0)
        self.assertTrue(rep_partial["suppression_readiness"]["vetoed"])
        self.assertIn("insufficient_identity_coverage", rep_partial["suppression_readiness"]["veto_reasons"])

    def test_11_integration_observe_only_no_outcome_or_pareto_mutation_and_isolation(self) -> None:
        db = _FullSchemaInMemoryDB()
        try:
            now = datetime.now(timezone.utc)
            _seed_integration_db(db, now)

            pareto_base = {"test_passed": 20, "test_failed": 0, "effective_loc": 1000, "test_ms": 1000.0}
            pareto_cand = {"test_passed": 18, "test_failed": 2, "effective_loc": 1000, "test_ms": 1000.0, "test_status": "failed", "test_returncode": 1}
            pv_before = evaluate_pareto_ratchet(pareto_base, pareto_cand, target_axis="energy", opportunity_mode="reliability_upgrade")

            digest_factory = collect_factory_self_signals(db, SF_ROOT, lookback_days=14, kaizen_project_slug="factory")
            pv_after = evaluate_pareto_ratchet(pareto_base, pareto_cand, target_axis="energy", opportunity_mode="reliability_upgrade")
            self.assertEqual(pv_before, pv_after)

            kh = digest_factory["kaizen_health"]
            sh = kh["failure_fingerprint_shadow"]
            self.assertEqual(sh["mode"], "observe_only")
            self.assertFalse(sh["blocked"])
            self.assertEqual(sh["status"], "evaluated")
            self.assertEqual(sh["cohort_cycles"], 8)
            self.assertEqual(sh["replay"]["net_new_evidence_backed_repeats"], 1)
            self.assertEqual(sh["replay"]["tokens_after_block_point_net_new_repeats"], 480000)
            self.assertEqual(sh["replay"]["success_after_similar_failure_count"], 0)
            self.assertEqual(sh["token_quality"]["invalid_token_cycles"], 1)
            self.assertIn("failure_fingerprint_shadow", _DIGEST_EXCLUDED_FIELDS["kaizen_health"])

            packed = _pack_self_audit_digest_json(digest_factory, max_chars=9500)
            legacy_without_shadow = {
                **digest_factory,
                "kaizen_health": {k: v for k, v in kh.items() if k != "failure_fingerprint_shadow"},
            }
            packed_legacy = _pack_self_audit_digest_json(legacy_without_shadow, max_chars=9500)
            self.assertEqual(packed, packed_legacy)
            self.assertNotIn("failure_fingerprint_shadow", packed)

            digest_other = collect_factory_self_signals(db, SF_ROOT, lookback_days=14, kaizen_project_slug="other-app")
            sh_other = digest_other["kaizen_health"]["failure_fingerprint_shadow"]
            self.assertEqual(sh_other["status"], "not_applicable")
            self.assertFalse(sh_other["blocked"])
        finally:
            db.close()

    def test_12_shadow_latency_memory_and_kaizen_metrics(self) -> None:
        db = _FullSchemaInMemoryDB()
        try:
            now = datetime.now(timezone.utc)
            _seed_integration_db(db, now)

            pareto_base = {"test_passed": 20, "test_failed": 0, "effective_loc": 1000, "test_ms": 1000.0}
            pareto_cand = {"test_passed": 18, "test_failed": 2, "effective_loc": 1000, "test_ms": 1000.0, "test_status": "failed", "test_returncode": 1}
            pv_before = evaluate_pareto_ratchet(pareto_base, pareto_cand, target_axis="energy", opportunity_mode="reliability_upgrade")

            db.query_count = 0
            digest_factory = collect_factory_self_signals(db, SF_ROOT, lookback_days=14, kaizen_project_slug="factory")
            sql_queries_full = db.query_count

            pv_after = evaluate_pareto_ratchet(pareto_base, pareto_cand, target_axis="energy", opportunity_mode="reliability_upgrade")
            kh = digest_factory["kaizen_health"]
            sh = kh["failure_fingerprint_shadow"]
            packed = _pack_self_audit_digest_json(digest_factory, max_chars=9500)
            packed_legacy = _pack_self_audit_digest_json(
                {**digest_factory, "kaizen_health": {k: v for k, v in kh.items() if k != "failure_fingerprint_shadow"}},
                max_chars=9500,
            )
            sh_other = collect_factory_self_signals(db, SF_ROOT, lookback_days=14, kaizen_project_slug="other-app")["kaizen_health"]["failure_fingerprint_shadow"]

            with db.connection() as conn:
                rows_sample = conn.execute(
                    """
                    SELECT kc.*, ko.category AS opp_category, ko.target_paths_json AS opp_target_paths_json,
                           ko.evidence_json AS opp_evidence_json, ko.fingerprint AS opp_fingerprint,
                           ko.root_cause_key AS opp_root_cause_key, ko.status AS opp_status,
                           ko.cooldown_until AS opp_cooldown_until, ko.attempt_count AS opp_attempt_count,
                           ks_cand.test_failed AS candidate_test_failed, ks_cand.metrics_json AS candidate_metrics_json,
                           kp.verify_command AS profile_verify_command
                      FROM kaizen_cycles kc
                      LEFT JOIN kaizen_opportunities ko ON ko.id = kc.opportunity_id
                      LEFT JOIN kaizen_snapshots ks_cand ON ks_cand.id = kc.candidate_snapshot_id
                      LEFT JOIN kaizen_profiles kp ON kp.project_slug = kc.project_slug
                     WHERE kc.project_slug = 'factory'
                    """
                ).fetchall()
            bench_rows = [dict(rows_sample[i % len(rows_sample)]) for i in range(50)]
            for i, br in enumerate(bench_rows):
                br["id"] = f"bench_{i:02d}"
                br["started_at"] = _ts(now, -200 + i * 2)
                br["finished_at"] = _ts(now, -199 + i * 2)
                br["created_at"] = br["started_at"]

            wall_ms: list[float] = []
            peak_bytes: list[int] = []
            for _ in range(9):
                tracemalloc.start()
                t_start = time.perf_counter()
                analyze_kaizen_failure_fingerprint_shadow(bench_rows, project_slug="factory")
                dt_ms = (time.perf_counter() - t_start) * 1000.0
                _, pk = tracemalloc.get_traced_memory()
                tracemalloc.stop()
                wall_ms.append(dt_ms)
                peak_bytes.append(pk)

            self.assertLess(statistics.median(wall_ms), 50.0)
            shadow_report_bytes = len(json.dumps(sh, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
            metrics = {
                "shadow.observe_only": sh["mode"] == "observe_only" and sh["blocked"] is False,
                "shadow.pareto_parity": pv_before == pv_after,
                "shadow.packed_digest_delta_chars": len(packed) - len(packed_legacy),
                "shadow.non_factory_isolated": sh_other["status"] == "not_applicable",
                "shadow.sql_queries_full_schema": int(sql_queries_full),
                "shadow.cohort_cycles": int(sh["cohort_cycles"]),
                "shadow.complete_context_pct": float(sh["field_coverage"]["complete_context_pct"]),
                "shadow.dup_context_groups": int(sh["replay"]["duplicate_context_groups"]),
                "shadow.dup_fsig_groups": int(sh["replay"]["duplicate_failure_signature_groups"]),
                "shadow.net_new_repeats": int(sh["replay"]["net_new_evidence_backed_repeats"]),
                "shadow.tokens_after_block_net": int(sh["replay"]["tokens_after_block_point_net_new_repeats"]),
                "shadow.false_block_successes": int(sh["replay"]["success_after_similar_failure_count"]),
                "shadow.report_json_bytes": int(shadow_report_bytes),
                "shadow.bench50_wall_ms_median": round(statistics.median(wall_ms), 3),
                "shadow.bench50_peak_bytes_median": int(statistics.median(peak_bytes)),
            }
            print("KAIZEN_METRICS " + json.dumps(metrics, ensure_ascii=False, separators=(",", ":")))
        finally:
            db.close()


if __name__ == "__main__":
    unittest.main()
