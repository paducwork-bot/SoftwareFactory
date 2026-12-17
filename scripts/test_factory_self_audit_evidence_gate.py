#!/usr/bin/env python3
"""Standalone regression tests for Phase-1 observe-only self-audit evidence validation."""

from __future__ import annotations

import json
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

SF_ROOT = Path(__file__).resolve().parent.parent
if str(SF_ROOT / "dashboard") not in sys.path:
    sys.path.insert(0, str(SF_ROOT / "dashboard"))

from control_plane import kaizen_proposals as proposals  # noqa: E402
from control_plane.factory_self_optimizer import (  # noqa: E402
    _filter_self_audit_factory_paths,
    filter_existing_factory_paths,
    is_multi_agent_self_audit_proposal,
    run_factory_multi_agent_self_audit,
    synthesize_factory_opportunities,
    validate_self_audit_proposal_evidence,
)


def _make_self_audit_opp(
    *,
    target_paths: list[str],
    raw_suggestion: dict[str, Any] | None = None,
    project_slug: str = "factory",
    category: str = "factory_kaizen_meta_upgrade",
    signal_source: str = "multi_agent_self_audit",
    title: str = "[Self-Audit P0] Grounded factory proposal",
) -> dict[str, Any]:
    ev: dict[str, Any] = {
        "opportunity_mode": "reliability_upgrade",
        "signal_source": signal_source,
        "priority": "P0",
    }
    if raw_suggestion is not None:
        ev["raw_suggestion"] = raw_suggestion
    return {
        "project_slug": project_slug,
        "axis": "energy",
        "playbook_key": "energy-architecture-hardener",
        "category": category,
        "title": title,
        "description": "Surgical self-audit fix.",
        "target_paths": target_paths,
        "evidence": ev,
    }


class TestFactorySelfAuditEvidenceGate(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="sf_self_audit_ev_")
        self._ext_tmp = tempfile.TemporaryDirectory(prefix="sf_self_audit_ext_")
        self.root = Path(self._tmp.name).resolve()
        self.ext_root = Path(self._ext_tmp.name).resolve()
        (self.root / "factory.example.yaml").write_text("factory:\n  name: SoftwareFactory\n", encoding="utf-8")
        (self.root / "dashboard" / "control_plane").mkdir(parents=True)
        (self.root / "dashboard" / "static").mkdir(parents=True)
        (self.root / "scripts").mkdir(parents=True)
        (self.root / "standards").mkdir(parents=True)
        (self.root / "tests").mkdir(parents=True)
        (self.root / "projects" / "demo").mkdir(parents=True)
        (self.root / "shared" / "credentials").mkdir(parents=True)

        (self.root / "dashboard" / "control_plane" / "alpha.py").write_text(
            "def real_worker_fn(x: int) -> int:\n"
            "    # ghost_comment_symbol\n"
            '    msg = "ghost_string_symbol"\n'
            "    return x + 1\n",
            encoding="utf-8",
        )
        (self.root / "dashboard" / "control_plane" / "beta.py").write_text(
            "def beta_helper() -> bool:\n    return True\n",
            encoding="utf-8",
        )
        (self.root / "dashboard" / "control_plane" / "gamma.py").write_text(
            "def gamma_helper() -> bool:\n    return True\n",
            encoding="utf-8",
        )
        (self.root / "dashboard" / "control_plane" / "delta.py").write_text(
            "def delta_helper() -> bool:\n    return True\n",
            encoding="utf-8",
        )
        (self.root / "dashboard" / "static" / "app.js").write_text(
            "export function renderPanel(state) { return state; }\n",
            encoding="utf-8",
        )
        (self.root / ".env").write_text("SECRET_TOKEN=not_real\n", encoding="utf-8")
        (self.root / "shared" / "credentials" / "token.json").write_text('{"k":"v"}\n', encoding="utf-8")
        (self.root / "dashboard" / "control_plane" / "cert.key").write_text("KEY=1\n", encoding="utf-8")
        (self.root / "scripts" / "test_fake_suite.py").write_text("def test_x():\n    pass\n", encoding="utf-8")
        (self.root / "standards" / "policy.md").write_text("# Policy\n", encoding="utf-8")
        (self.root / "tests" / "test_unit.py").write_text("def test_y():\n    pass\n", encoding="utf-8")
        (self.root / "projects" / "demo" / "app.py").write_text("def demo_fn():\n    return 1\n", encoding="utf-8")

        ext_file = self.ext_root / "outside_target.py"
        ext_file.write_text("def outside_fn():\n    return 0\n", encoding="utf-8")

        (self.root / "dashboard" / "control_plane" / "link_alpha.py").symlink_to("alpha.py")
        (self.root / "dashboard" / "control_plane" / "broken_link.py").symlink_to("does_not_exist.py")
        (self.root / "dashboard" / "control_plane" / "outside_link.py").symlink_to(ext_file)
        (self.root / "dashboard" / "symdir").symlink_to("control_plane")

    def tearDown(self) -> None:
        # Ensure any chmod-restricted paths inside tmp are restored before cleanup.
        for path in [self.root, *self.root.rglob("*")]:
            try:
                if not path.is_symlink():
                    mode = path.stat().st_mode
                    if stat.S_ISDIR(mode):
                        os.chmod(path, 0o700)
                    elif stat.S_ISREG(mode):
                        os.chmod(path, 0o600)
            except OSError:
                pass
        self._tmp.cleanup()
        self._ext_tmp.cleanup()

    def test_01_valid_evidence_py_js_and_end_to_end_self_audit_telemetry(self) -> None:
        opp_py = _make_self_audit_opp(
            target_paths=["dashboard/control_plane/alpha.py", "dashboard/control_plane/beta.py"],
            raw_suggestion={
                "source_path": "dashboard/control_plane/alpha.py",
                "symbol": "real_worker_fn",
                "rationale": "real_worker_fn returns x+1 when x is negative",
                "acceptance_check": "Call real_worker_fn(1) == 2 and assert guard for negative x",
            },
        )
        res_py = validate_self_audit_proposal_evidence(opp_py, self.root)
        self.assertEqual(res_py["status"], "valid", res_py)
        self.assertEqual(res_py["code"], "ok")
        self.assertEqual(res_py["reason"], "")
        self.assertEqual(res_py["missing_fields"], [])
        self.assertEqual(res_py["mode"], "observe_only")
        self.assertFalse(res_py["blocked"])
        self.assertEqual(res_py["files_read"], 1)

        opp_js = _make_self_audit_opp(
            target_paths=["dashboard/static/app.js"],
            raw_suggestion={
                "source_path": "dashboard/static/app.js",
                "symbol": "renderPanel",
                "rationale": "renderPanel crashes when state is null",
                "acceptance_check": "Verify renderPanel(null) returns empty fallback",
            },
        )
        res_js = validate_self_audit_proposal_evidence(opp_js, self.root)
        self.assertEqual(res_js["status"], "valid", res_js)
        self.assertEqual(res_js["files_read"], 1)

        # End-to-end through run_factory_multi_agent_self_audit:
        # - Prompts request EVIDENCE_FIELDS and ask synthesizer not to invent missing fields.
        # - target_paths with 4 files is NOT sliced to 1-2 files.
        # - category is NOT converted to critic_suggestion.
        # - observe_only records telemetry on valid, missing, and invalid proposals without dropping them.
        captured_prompts: dict[str, str] = {}

        def _fake_invoke(**kwargs: Any) -> dict[str, Any]:
            captured_prompts[kwargs["role_tag"]] = str(kwargs.get("prompt") or "")
            return {
                "ok": True,
                "tokens_used": 120,
                "raw": "",
                "error": "",
                "parsed": {
                    "summary": "Mixed grounded and ungrounded proposals.",
                    "proposals": [
                        {
                            "axis": "energy",
                            "category": "factory_kaizen_meta_upgrade",
                            "priority": "P0",
                            "title": "Validate real_worker_fn inputs across 4 files without slicing",
                            "description": "Ensure target_paths stays intact.",
                            "target_paths": [
                                "dashboard/control_plane/alpha.py",
                                "dashboard/control_plane/beta.py",
                                "dashboard/control_plane/gamma.py",
                                "dashboard/control_plane/delta.py",
                            ],
                            "source_path": "dashboard/control_plane/alpha.py",
                            "symbol": "real_worker_fn",
                            "rationale": "real_worker_fn lacks negative input handling",
                            "acceptance_check": "Unit test calls real_worker_fn(-1) and checks safe fallback",
                            "expected_gain_pct": 18,
                        },
                        {
                            "axis": "time",
                            "category": "factory_reliability_fix",
                            "priority": "P1",
                            "title": "Legacy proposal without structured evidence fields",
                            "description": "No source_path/symbol supplied yet.",
                            "target_paths": ["dashboard/control_plane/beta.py"],
                            "expected_gain_pct": 12,
                        },
                        {
                            "axis": "energy",
                            "category": "factory_error_and_qa_hardening",
                            "priority": "P1",
                            "title": "Proposal citing removed symbol in alpha module",
                            "description": "Symbol no longer exists.",
                            "target_paths": ["dashboard/control_plane/alpha.py"],
                            "source_path": "dashboard/control_plane/alpha.py",
                            "symbol": "nonexistent_removed_symbol",
                            "rationale": "nonexistent_removed_symbol caused stale failure",
                            "acceptance_check": "Verify nonexistent_removed_symbol returns empty",
                            "expected_gain_pct": 15,
                        },
                    ],
                },
            }

        sa_res = run_factory_multi_agent_self_audit(
            self.root,
            {"summary_counts": {"sessions_total": 3}},
            verified_gateways=[
                {"adapter_id": "codex_local", "production_enabled": 1},
                {"adapter_id": "agy_local", "production_enabled": 1},
            ],
            invoke_fn=_fake_invoke,
            write_log=True,
        )
        self.assertTrue(sa_res["ok"])
        self.assertIn("source_path", captured_prompts["self_audit_critic"])
        self.assertIn("acceptance_check", captured_prompts["self_audit_critic"])
        self.assertIn("without inventing missing evidence", captured_prompts["self_audit_synthesizer"])

        props = sa_res["proposals"]
        self.assertEqual(len(props), 3, "Phase 1 observe_only must not drop proposals")
        self.assertEqual(len(props[0]["target_paths"]), 4, "Must not slice target_paths to 1-2 files")
        self.assertEqual(props[0]["category"], "factory_kaizen_meta_upgrade")
        self.assertFalse(proposals.factory_suggestion(props[0]))
        self.assertEqual(props[0]["evidence"]["evidence_validation"]["status"], "valid")
        self.assertEqual(props[0]["evidence"]["raw_suggestion"]["symbol"], "real_worker_fn")

        # Proposal 2 had no evidence fields -> must NOT fabricate raw_suggestion.
        self.assertNotIn("raw_suggestion", props[1]["evidence"])
        self.assertEqual(props[1]["evidence"]["evidence_validation"]["status"], "evidence_missing")
        self.assertFalse(props[1]["evidence"]["evidence_validation"]["blocked"])

        # Proposal 3 had missing symbol -> marked evidence_invalid, observe_only keeps it visible.
        self.assertEqual(props[2]["evidence"]["evidence_validation"]["status"], "evidence_invalid")
        self.assertEqual(props[2]["evidence"]["evidence_validation"]["code"], "symbol_not_found")
        self.assertFalse(props[2]["evidence"]["evidence_validation"]["blocked"])

        summary = sa_res["evidence_validation"]
        self.assertEqual(summary["mode"], "observe_only")
        self.assertEqual(summary["total_checked"], 3)
        self.assertEqual(summary["valid"], 1)
        self.assertEqual(summary["evidence_missing"], 1)
        self.assertEqual(summary["evidence_invalid"], 1)
        self.assertEqual(summary["evidence_unverifiable"], 0)
        self.assertEqual(summary["files_read"], 2)

        log_text = (self.root / sa_res["log_path"]).read_text(encoding="utf-8")
        self.assertIn("Evidence Validation (observe_only)", log_text)
        self.assertIn("checked=3, valid=1, missing=1, invalid=1, unverifiable=0", log_text)

    def test_02_missing_fields_classified_as_evidence_missing(self) -> None:
        base_sug = {
            "source_path": "dashboard/control_plane/alpha.py",
            "symbol": "real_worker_fn",
            "rationale": "observed failure in real_worker_fn",
            "acceptance_check": "verify real_worker_fn handles zero input",
        }
        # Completely missing raw_suggestion
        res_none = validate_self_audit_proposal_evidence(
            _make_self_audit_opp(target_paths=["dashboard/control_plane/alpha.py"], raw_suggestion=None),
            self.root,
        )
        self.assertEqual(res_none["status"], "evidence_missing")
        self.assertEqual(
            res_none["missing_fields"],
            ["source_path", "symbol", "rationale", "acceptance_check"],
        )
        self.assertEqual(res_none["files_read"], 0)

        # Each individual missing or blank field
        for field in ("source_path", "symbol", "rationale", "acceptance_check"):
            for bad_val in (None, "", "   "):
                sug = dict(base_sug)
                if bad_val is None:
                    sug.pop(field)
                else:
                    sug[field] = bad_val
                with self.subTest(field=field, bad_val=bad_val):
                    res = validate_self_audit_proposal_evidence(
                        _make_self_audit_opp(
                            target_paths=["dashboard/control_plane/alpha.py"],
                            raw_suggestion=sug,
                        ),
                        self.root,
                    )
                    self.assertEqual(res["status"], "evidence_missing", res)
                    self.assertEqual(res["missing_fields"], [field])
                    self.assertEqual(res["files_read"], 0)

    def test_03_invalid_symbols_and_contract_violations_classified_as_evidence_invalid(self) -> None:
        base = {
            "source_path": "dashboard/control_plane/alpha.py",
            "symbol": "real_worker_fn",
            "rationale": "real_worker_fn fails on boundary input",
            "acceptance_check": "Regression test verifies real_worker_fn(0) == 1",
        }
        cases = [
            ({"symbol": "does_not_exist"}, "symbol_not_found", 1),
            ({"symbol": "ghost_comment_symbol"}, "symbol_not_found", 1),
            ({"symbol": "ghost_string_symbol"}, "symbol_not_found", 1),
            ({"symbol": "return"}, "invalid_symbol_identifier", 0),
            ({"symbol": "real_worker_fn()"}, "invalid_symbol_identifier", 0),
            ({"symbol": 123}, "invalid_field_type", 0),
            ({"acceptance_check": f"  {base['rationale']}  "}, "duplicate_rationale_and_acceptance", 0),
        ]
        for override, expected_code, expected_reads in cases:
            with self.subTest(override=override):
                opp = _make_self_audit_opp(
                    target_paths=["dashboard/control_plane/alpha.py"],
                    raw_suggestion={**base, **override},
                )
                res = validate_self_audit_proposal_evidence(opp, self.root)
                self.assertEqual(res["status"], "evidence_invalid", res)
                self.assertEqual(res["code"], expected_code, res)
                self.assertEqual(res["files_read"], expected_reads)

    def test_04_path_scope_symlink_sensitive_traversal_and_test_paths_rejected(self) -> None:
        # 1. Dedicated self-audit path filter rejects symlinks and absolute paths without altering shared filter.
        filtered_self_audit = _filter_self_audit_factory_paths(
            self.root,
            [
                "dashboard/control_plane/alpha.py",
                "dashboard/control_plane/link_alpha.py",
                "dashboard/control_plane/broken_link.py",
                "dashboard/control_plane/outside_link.py",
                "dashboard/symdir/alpha.py",
                "/etc/passwd",
                str(self.root / "dashboard/control_plane/alpha.py"),
                ".env",
                "scripts/test_fake_suite.py",
            ],
        )
        self.assertEqual(filtered_self_audit, ["dashboard/control_plane/alpha.py"])

        # 2. source_path outside target_paths
        opp_oos = _make_self_audit_opp(
            target_paths=["dashboard/control_plane/alpha.py"],
            raw_suggestion={
                "source_path": "dashboard/control_plane/beta.py",
                "symbol": "beta_helper",
                "rationale": "beta_helper returns wrong flag",
                "acceptance_check": "Verify beta_helper() returns False on invalid state",
            },
        )
        res_oos = validate_self_audit_proposal_evidence(opp_oos, self.root)
        self.assertEqual(res_oos["status"], "evidence_invalid")
        self.assertEqual(res_oos["code"], "source_path_out_of_scope")
        self.assertEqual(res_oos["files_read"], 0)

        # 3. Symlink, broken symlink, symlink parent dir, sensitive, traversal, absolute, test, non-factory, missing
        unsafe_cases = [
            ("dashboard/control_plane/link_alpha.py", "symlink_path"),
            ("dashboard/control_plane/broken_link.py", "symlink_path"),
            ("dashboard/symdir/alpha.py", "symlink_path"),
            (".env", "sensitive_path"),
            ("shared/credentials/token.json", "sensitive_path"),
            ("dashboard/control_plane/cert.key", "sensitive_path"),
            ("../outside.py", "path_traversal"),
            ("dashboard/../dashboard/control_plane/alpha.py", "path_traversal"),
            ("/etc/passwd", "non_relative_path"),
            (str(self.root / "dashboard/control_plane/alpha.py"), "non_relative_path"),
            ("scripts/test_fake_suite.py", "test_or_verification_path"),
            ("tests/test_unit.py", "test_or_verification_path"),
            ("projects/demo/app.py", "non_factory_path"),
            ("dashboard/control_plane/missing_file.py", "path_not_found"),
            ("dashboard/control_plane", "not_regular_file"),
        ]
        for bad_path, expected_code in unsafe_cases:
            with self.subTest(bad_path=bad_path):
                opp = _make_self_audit_opp(
                    target_paths=[bad_path],
                    raw_suggestion={
                        "source_path": bad_path,
                        "symbol": "real_worker_fn",
                        "rationale": "observed failure on unsafe path",
                        "acceptance_check": "check unsafe path is rejected",
                    },
                )
                res = validate_self_audit_proposal_evidence(opp, self.root)
                self.assertEqual(res["status"], "evidence_invalid", res)
                self.assertEqual(res["code"], expected_code, res)
                self.assertEqual(res["files_read"], 0)

    def test_04b_telemetry_producer_path_filter_parity_isolated_from_self_audit(self) -> None:
        """[F1] Preserve pre-change filter_existing_factory_paths behavior for non-self-audit telemetry producers."""
        fixture_paths = [
            "dashboard/control_plane/alpha.py",
            "./dashboard/control_plane/beta.py",
            r"..\dashboard\control_plane\alpha.py",
            r".\dashboard\control_plane\beta.py",
            r"dashboard\control_plane\gamma.py",
            "dashboard/control_plane/link_alpha.py",
            "dashboard/symdir/alpha.py",
            "dashboard/control_plane/outside_link.py",
            "dashboard/control_plane/broken_link.py",
            "../outside.py",
            "/etc/passwd",
            ".env",
            "scripts/test_fake_suite.py",
            "projects/demo/app.py",
            "standards/policy.md",
        ]
        # Pre-change baseline normalized via .lstrip("./").replace("\\", "/"):
        # - r"..\dashboard\control_plane\alpha.py" -> "/dashboard/control_plane/alpha.py" (rejected outside checkout)
        # - r".\dashboard\control_plane\beta.py" -> "/dashboard/control_plane/beta.py" (rejected outside checkout)
        # - r"dashboard\control_plane\gamma.py" -> "dashboard/control_plane/gamma.py" (accepted)
        # - internal symlinks resolving inside root remain accepted for telemetry; escapes/broken/sensitive/test/non-factory rejected.
        expected_telemetry_paths = [
            "dashboard/control_plane/alpha.py",
            "dashboard/control_plane/beta.py",
            "dashboard/control_plane/gamma.py",
            "dashboard/control_plane/link_alpha.py",
            "dashboard/symdir/alpha.py",
        ]
        self.assertEqual(
            filter_existing_factory_paths(self.root, fixture_paths),
            expected_telemetry_paths,
        )
        # Explicit standalone check that backslash-prefixed traversal does not get stripped into an in-repo path.
        self.assertEqual(
            filter_existing_factory_paths(
                self.root,
                [r"..\dashboard\control_plane\alpha.py", r".\dashboard\control_plane\beta.py"],
            ),
            [],
        )

        # Telemetry producer synthesize_factory_opportunities must keep identical target_paths parity on the same fixture
        # (including rejecting r"..\dashboard\control_plane\alpha.py" while keeping internal symlinks).
        telemetry_mentioned = [
            r"..\dashboard\control_plane\alpha.py",
            "./dashboard/control_plane/beta.py",
            "dashboard/control_plane/link_alpha.py",
            "dashboard/symdir/alpha.py",
        ]
        telemetry_digest = {
            "sessions": {
                "final_consensus_plans": [{"title": "Stabilize internal symlink module"}],
                "human_friction_messages": [{"snippet": "slow response"}, {"snippet": "timeout"}],
                "failed_or_interrupted_chat_jobs": [],
                "mentioned_factory_files": telemetry_mentioned,
            },
            "human_feedback": {
                "rejected_kaizen_branches": [],
                "mission_directives_and_reopens": [],
                "review_overrides_count": 0,
                "review_overrides_sample": [],
            },
            "errors": {
                "failed_runs_total": 0,
                "failed_runs_by_family": [],
                "timeout_groups": [],
                "open_findings_total": 0,
                "noisy_findings": [],
                "findings_by_category": [],
            },
            "kaizen_health": {},
            "website_missions": {},
        }
        synth_opps = synthesize_factory_opportunities(telemetry_digest, sf_root=self.root)
        session_opps = [o for o in synth_opps if o["category"] == "factory_session_feedback_upgrade"]
        self.assertEqual(len(session_opps), 1)
        self.assertEqual(
            session_opps[0]["target_paths"],
            [
                "dashboard/control_plane/beta.py",
                "dashboard/control_plane/link_alpha.py",
                "dashboard/symdir/alpha.py",
            ],
        )
        self.assertEqual(session_opps[0]["evidence"]["signal_source"], "factory_self_optimizer")
        self.assertNotIn("evidence_validation", session_opps[0]["evidence"])

        # By contrast, multi_agent_self_audit producer isolates the strict policy and drops symlinks/unsafe paths.
        def _fake_sa_invoke(**_kwargs: Any) -> dict[str, Any]:
            return {
                "ok": True,
                "tokens_used": 50,
                "raw": "",
                "error": "",
                "parsed": {
                    "summary": "Self-audit with mixed symlink and regular targets.",
                    "proposals": [
                        {
                            "axis": "energy",
                            "category": "factory_reliability_fix",
                            "priority": "P0",
                            "title": "Keep strict target filtering isolated to self-audit producer",
                            "description": "Only canonical non-symlink files should remain.",
                            "target_paths": fixture_paths,
                            "source_path": "dashboard/control_plane/alpha.py",
                            "symbol": "real_worker_fn",
                            "rationale": "real_worker_fn needs strict non-symlink verification",
                            "acceptance_check": "Verify self-audit drops symlinked target paths",
                            "expected_gain_pct": 15,
                        }
                    ],
                },
            }

        sa_res = run_factory_multi_agent_self_audit(
            self.root,
            {"summary_counts": {}},
            verified_gateways=[{"adapter_id": "agy_local", "production_enabled": 1}],
            invoke_fn=_fake_sa_invoke,
            write_log=False,
        )
        self.assertTrue(sa_res["ok"])
        self.assertEqual(len(sa_res["proposals"]), 1)
        self.assertEqual(
            sa_res["proposals"][0]["target_paths"],
            ["dashboard/control_plane/alpha.py", "dashboard/control_plane/beta.py"],
        )
        self.assertEqual(sa_res["proposals"][0]["evidence"]["evidence_validation"]["status"], "valid")

    def test_05_unreadable_checkout_unreadable_file_and_read_limit_are_unverifiable(self) -> None:
        valid_opp = _make_self_audit_opp(
            target_paths=["dashboard/control_plane/alpha.py"],
            raw_suggestion={
                "source_path": "dashboard/control_plane/alpha.py",
                "symbol": "real_worker_fn",
                "rationale": "real_worker_fn needs negative guard",
                "acceptance_check": "Assert real_worker_fn(-1) raises ValueError",
            },
        )

        # Missing / None checkout root -> evidence_unverifiable
        res_none = validate_self_audit_proposal_evidence(valid_opp, None)
        self.assertEqual(res_none["status"], "evidence_unverifiable")
        self.assertEqual(res_none["code"], "checkout_unavailable")
        self.assertEqual(res_none["files_read"], 0)

        res_missing_dir = validate_self_audit_proposal_evidence(valid_opp, self.root / "no_such_checkout")
        self.assertEqual(res_missing_dir["status"], "evidence_unverifiable")
        self.assertEqual(res_missing_dir["code"], "checkout_unavailable")
        self.assertEqual(res_missing_dir["files_read"], 0)

        # Read-size bound exceeded -> evidence_unverifiable (0 file reads)
        res_oversize = validate_self_audit_proposal_evidence(valid_opp, self.root, max_read_bytes=10)
        self.assertEqual(res_oversize["status"], "evidence_unverifiable")
        self.assertEqual(res_oversize["code"], "source_exceeds_read_limit")
        self.assertEqual(res_oversize["files_read"], 0)

        # Non-UTF-8 binary file -> evidence_unverifiable (not semantic evidence_invalid)
        bin_file = self.root / "dashboard" / "control_plane" / "binary_mod.py"
        bin_file.write_bytes(b"\xff\xfe\x00\x00def broken(): pass\n")
        opp_bin = _make_self_audit_opp(
            target_paths=["dashboard/control_plane/binary_mod.py"],
            raw_suggestion={
                "source_path": "dashboard/control_plane/binary_mod.py",
                "symbol": "broken",
                "rationale": "binary_mod cannot decode",
                "acceptance_check": "Verify binary_mod is classified unverifiable",
            },
        )
        res_bin = validate_self_audit_proposal_evidence(opp_bin, self.root)
        self.assertEqual(res_bin["status"], "evidence_unverifiable", res_bin)
        self.assertEqual(res_bin["code"], "source_unreadable_or_unparseable")

        # Unreadable source file & unreadable checkout directory (skip only if running as uid 0).
        if os.geteuid() != 0:
            alpha = self.root / "dashboard" / "control_plane" / "alpha.py"
            os.chmod(alpha, 0o000)
            try:
                res_unreadable_file = validate_self_audit_proposal_evidence(valid_opp, self.root)
                self.assertEqual(res_unreadable_file["status"], "evidence_unverifiable", res_unreadable_file)
                self.assertEqual(res_unreadable_file["code"], "source_unreadable")
                self.assertEqual(res_unreadable_file["files_read"], 0)
            finally:
                os.chmod(alpha, 0o600)

            locked_root = self.root / "locked_checkout"
            locked_root.mkdir()
            os.chmod(locked_root, 0o000)
            try:
                res_locked = validate_self_audit_proposal_evidence(valid_opp, locked_root)
                self.assertEqual(res_locked["status"], "evidence_unverifiable", res_locked)
                self.assertEqual(res_locked["code"], "checkout_unreadable")
                self.assertEqual(res_locked["files_read"], 0)
            finally:
                os.chmod(locked_root, 0o700)

    def test_05b_factory_checkout_verification_empty_unrelated_and_valid_missing_target(self) -> None:
        """[F2] Verify valid SoftwareFactory checkout before classifying missing targets as evidence_invalid."""
        missing_target_opp = _make_self_audit_opp(
            target_paths=["dashboard/control_plane/does_not_exist_target.py"],
            raw_suggestion={
                "source_path": "dashboard/control_plane/does_not_exist_target.py",
                "symbol": "missing_fn",
                "rationale": "missing_fn was cited in audit",
                "acceptance_check": "Verify missing target classification depends on valid Factory checkout",
            },
        )
        existing_target_opp = _make_self_audit_opp(
            target_paths=["dashboard/control_plane/alpha.py"],
            raw_suggestion={
                "source_path": "dashboard/control_plane/alpha.py",
                "symbol": "real_worker_fn",
                "rationale": "real_worker_fn needs validation",
                "acceptance_check": "Verify checkout root validation rejects non-Factory roots",
            },
        )

        # 1. Empty directory root -> evidence_unverifiable (NEVER evidence_invalid).
        empty_root = self.ext_root / "empty_checkout"
        empty_root.mkdir()
        for opp in (missing_target_opp, existing_target_opp):
            res_empty = validate_self_audit_proposal_evidence(opp, empty_root)
            self.assertEqual(res_empty["status"], "evidence_unverifiable", res_empty)
            self.assertEqual(res_empty["code"], "checkout_empty", res_empty)
            self.assertEqual(res_empty["files_read"], 0)

        # 2. Unrelated non-Factory directories -> evidence_unverifiable (NEVER evidence_invalid).
        unrelated_generic = self.ext_root / "unrelated_repo"
        (unrelated_generic / ".git").mkdir(parents=True)
        (unrelated_generic / "src").mkdir(parents=True)
        (unrelated_generic / "README.md").write_text("# Other Repo\n", encoding="utf-8")
        (unrelated_generic / "package.json").write_text('{"name":"other"}\n', encoding="utf-8")

        unrelated_dash_only = self.ext_root / "unrelated_dash_only"
        (unrelated_dash_only / "dashboard").mkdir(parents=True)
        (unrelated_dash_only / "dashboard" / "index.html").write_text("<h1>Other</h1>\n", encoding="utf-8")

        unrelated_manifest_only = self.ext_root / "unrelated_manifest_only"
        unrelated_manifest_only.mkdir()
        (unrelated_manifest_only / "factory.yaml").write_text("name: unrelated\n", encoding="utf-8")

        unrelated_symlink_manifest = self.ext_root / "unrelated_symlink_manifest"
        (unrelated_symlink_manifest / "dashboard" / "control_plane").mkdir(parents=True)
        (unrelated_symlink_manifest / "factory.example.yaml").symlink_to(self.root / "factory.example.yaml")

        for bad_root in (
            unrelated_generic,
            unrelated_dash_only,
            unrelated_manifest_only,
            unrelated_symlink_manifest,
        ):
            with self.subTest(bad_root=bad_root.name):
                res_unrel = validate_self_audit_proposal_evidence(missing_target_opp, bad_root)
                self.assertEqual(res_unrel["status"], "evidence_unverifiable", res_unrel)
                self.assertEqual(res_unrel["code"], "checkout_not_factory", res_unrel)
                self.assertEqual(res_unrel["files_read"], 0)

        # 3. Valid Factory checkout + genuinely missing target -> evidence_invalid (path_not_found).
        res_missing_in_valid = validate_self_audit_proposal_evidence(missing_target_opp, self.root)
        self.assertEqual(res_missing_in_valid["status"], "evidence_invalid", res_missing_in_valid)
        self.assertEqual(res_missing_in_valid["code"], "path_not_found", res_missing_in_valid)
        self.assertEqual(res_missing_in_valid["files_read"], 0)

        # 4. Valid Factory checkout with unreadable dashboard/control_plane -> evidence_unverifiable.
        if os.geteuid() != 0:
            cp_dir = self.root / "dashboard" / "control_plane"
            os.chmod(cp_dir, 0o000)
            try:
                res_unreadable_cp = validate_self_audit_proposal_evidence(missing_target_opp, self.root)
                self.assertEqual(res_unreadable_cp["status"], "evidence_unverifiable", res_unreadable_cp)
                self.assertEqual(res_unreadable_cp["code"], "checkout_unreadable", res_unreadable_cp)
                self.assertEqual(res_unreadable_cp["files_read"], 0)
            finally:
                os.chmod(cp_dir, 0o700)

    def test_06_provenance_isolation_telemetry_buckets_and_critic_suggestion_unchanged(self) -> None:
        # 1. Telemetry buckets from synthesize_factory_opportunities (including timeout_group) are NOT self-audit.
        digest = {
            "sessions": {
                "final_consensus_plans": [{"title": "Plan A"}],
                "human_friction_messages": [{"snippet": "slow build"}, {"snippet": "timeout"}],
                "failed_or_interrupted_chat_jobs": [],
                "mentioned_factory_files": [],
            },
            "human_feedback": {
                "rejected_kaizen_branches": [],
                "mission_directives_and_reopens": [],
                "review_overrides_count": 1,
                "review_overrides_sample": [],
            },
            "errors": {
                "failed_runs_total": 4,
                "failed_runs_by_family": [{"family": "http_provider_timeout", "count": 4}],
                "timeout_groups": [
                    {
                        "timeout_source": "http_provider_timeout",
                        "run_kind": "run",
                        "execution_profile": "review",
                        "adapter_id": "custom_api_9router",
                        "count": 3,
                        "sample": "read timed out",
                    }
                ],
                "open_findings_total": 6,
                "noisy_findings": [{"id": "f1"}],
                "findings_by_category": [],
            },
            "kaizen_health": {
                "discarded_or_failed_count": 6,
                "rolled_back_count": 0,
                "merged_count": 0,
                "true_rejected_count": 3,
                "needs_revision_count": 1,
                "multi_round_revision_count": 2,
                "wasted_discard_tokens": 600_000,
                "failure_buckets": [{"bucket": "astra_pre_reject", "count": 3}],
                "quality_success_rate_pct": 10.0,
            },
            "website_missions": {
                "model_failover_total": 10,
                "consensus_rejected_total": 4,
                "wall_cap_salvage_total": 1,
                "fast_gate_failed_total": 1,
                "model_failover_hotspots": [],
                "recurring_gaps": [],
                "unverified_obligations_by_category": [],
                "missions": [],
            },
        }
        synth_opps = synthesize_factory_opportunities(digest, sf_root=SF_ROOT)
        self.assertGreaterEqual(len(synth_opps), 5)
        timeout_opps = [o for o in synth_opps if "timeout_group" in (o.get("evidence") or {})]
        self.assertEqual(len(timeout_opps), 1)
        for o in synth_opps:
            self.assertEqual(o["evidence"]["signal_source"], "factory_self_optimizer")
            self.assertNotIn("evidence_validation", o["evidence"])
            self.assertFalse(is_multi_agent_self_audit_proposal(o))
            self.assertEqual(validate_self_audit_proposal_evidence(o, SF_ROOT)["status"], "not_applicable")
            self.assertFalse(proposals.factory_suggestion(o))
        # Confirm multi-file buckets were NOT hard-capped to 1-2 files.
        self.assertTrue(any(len(o["target_paths"]) >= 4 for o in synth_opps))

        # 2. Spoofed title without verified signal_source must NEVER match provenance.
        spoofed = _make_self_audit_opp(
            target_paths=["dashboard/control_plane/alpha.py"],
            signal_source="factory_self_optimizer",
            title="[Self-Audit P0] Spoofed title",
        )
        self.assertFalse(is_multi_agent_self_audit_proposal(spoofed))
        self.assertEqual(validate_self_audit_proposal_evidence(spoofed, self.root)["status"], "not_applicable")

        # 3. Non-factory project must NOT match provenance.
        other_proj = _make_self_audit_opp(
            target_paths=["dashboard/control_plane/alpha.py"],
            project_slug="demo-app",
            signal_source="multi_agent_self_audit",
        )
        self.assertFalse(is_multi_agent_self_audit_proposal(other_proj))
        self.assertEqual(validate_self_audit_proposal_evidence(other_proj, self.root)["status"], "not_applicable")

        # 4. Existing critic_suggestion contract and factory_suggestion() semantics remain untouched.
        critic_opp = {
            "project_slug": "factory",
            "category": "critic_suggestion",
            "title": "Existing critic suggestion",
            "target_paths": ["dashboard/control_plane/alpha.py"],
            "evidence": {
                "signal_source": "critic_suggestion",
                "raw_suggestion": {
                    "source_path": "dashboard/control_plane/alpha.py",
                    "symbol": "real_worker_fn",
                    "rationale": "observed bug in real_worker_fn",
                    "acceptance_check": "verify real_worker_fn(1) == 2",
                },
            },
        }
        self.assertTrue(proposals.factory_suggestion(critic_opp))
        self.assertFalse(is_multi_agent_self_audit_proposal(critic_opp))
        self.assertEqual(validate_self_audit_proposal_evidence(critic_opp, self.root)["status"], "not_applicable")
        self.assertEqual(
            proposals.evidence_error(critic_opp["evidence"]["raw_suggestion"], critic_opp["target_paths"], self.root),
            "",
        )

    def test_07_real_checkout_replay_and_kaizen_metrics(self) -> None:
        """Replay grounded + defective self-audit proposals on the real SoftwareFactory checkout and emit KAIZEN_METRICS."""
        grounded_cases = [
            _make_self_audit_opp(
                category="factory_kaizen_meta_upgrade",
                target_paths=["dashboard/control_plane/factory_self_optimizer.py"],
                raw_suggestion={
                    "source_path": "dashboard/control_plane/factory_self_optimizer.py",
                    "symbol": "run_factory_multi_agent_self_audit",
                    "rationale": "Self-audit previously emitted proposals without checkout-verified evidence telemetry",
                    "acceptance_check": "validate_self_audit_proposal_evidence classifies grounded proposals as valid",
                },
            ),
            _make_self_audit_opp(
                category="factory_error_and_qa_hardening",
                target_paths=[
                    "dashboard/control_plane/kaizen_proposals.py",
                    "dashboard/control_plane/factory_self_optimizer.py",
                ],
                raw_suggestion={
                    "source_path": "dashboard/control_plane/kaizen_proposals.py",
                    "symbol": "evidence_error",
                    "rationale": "evidence_error validates checkout symbols without category gating",
                    "acceptance_check": "Verify evidence_error confirms existing symbols and rejects missing ones",
                },
            ),
            _make_self_audit_opp(
                category="factory_reliability_fix",
                target_paths=["dashboard/control_plane/retention.py"],
                raw_suggestion={
                    "source_path": "dashboard/control_plane/retention.py",
                    "symbol": "RetentionManager",
                    "rationale": "RetentionManager worktree sweep must respect active execution leases",
                    "acceptance_check": "Verify RetentionManager skips worktrees held by active cycles",
                },
            ),
        ]
        defective_cases = [
            _make_self_audit_opp(
                target_paths=["dashboard/control_plane/factory_self_optimizer.py"],
                raw_suggestion=None,
            ),
            _make_self_audit_opp(
                target_paths=["dashboard/control_plane/factory_self_optimizer.py"],
                raw_suggestion={
                    "source_path": "dashboard/control_plane/factory_self_optimizer.py",
                    "symbol": "nonexistent_phantom_symbol_xyz",
                    "rationale": "phantom symbol failure",
                    "acceptance_check": "phantom check",
                },
            ),
            _make_self_audit_opp(
                target_paths=["dashboard/control_plane/factory_self_optimizer.py"],
                raw_suggestion={
                    "source_path": "dashboard/control_plane/kaizen_proposals.py",
                    "symbol": "evidence_error",
                    "rationale": "out of scope file cited",
                    "acceptance_check": "verify out of scope rejection",
                },
            ),
            _make_self_audit_opp(
                target_paths=[".env"],
                raw_suggestion={
                    "source_path": ".env",
                    "symbol": "SECRET",
                    "rationale": "sensitive file cited",
                    "acceptance_check": "verify sensitive path rejection",
                },
            ),
        ]

        grounded_results = [validate_self_audit_proposal_evidence(o, SF_ROOT) for o in grounded_cases]
        defective_results = [validate_self_audit_proposal_evidence(o, SF_ROOT) for o in defective_cases]
        unverifiable_res = validate_self_audit_proposal_evidence(grounded_cases[0], SF_ROOT / "_missing_checkout_dir")

        false_positives = sum(1 for r in grounded_results if r["status"] != "valid")
        self.assertEqual(false_positives, 0, grounded_results)
        self.assertEqual(defective_results[0]["status"], "evidence_missing")
        self.assertEqual(defective_results[1]["status"], "evidence_invalid")
        self.assertEqual(defective_results[2]["status"], "evidence_invalid")
        self.assertEqual(defective_results[3]["status"], "evidence_invalid")
        self.assertEqual(unverifiable_res["status"], "evidence_unverifiable")

        all_results = [*grounded_results, *defective_results, unverifiable_res]
        total_elapsed_ms = round(sum(float(r["elapsed_ms"]) for r in all_results), 3)
        total_files_read = sum(int(r["files_read"]) for r in all_results)
        metrics = {
            "replay.total_checked": len(all_results),
            "replay.grounded_total": len(grounded_results),
            "replay.grounded_valid": sum(1 for r in grounded_results if r["status"] == "valid"),
            "replay.false_positives": false_positives,
            "replay.evidence_missing": sum(1 for r in all_results if r["status"] == "evidence_missing"),
            "replay.evidence_invalid": sum(1 for r in all_results if r["status"] == "evidence_invalid"),
            "replay.evidence_unverifiable": sum(1 for r in all_results if r["status"] == "evidence_unverifiable"),
            "replay.files_read": total_files_read,
            "replay.total_elapsed_ms": total_elapsed_ms,
            "replay.avg_elapsed_ms": round(total_elapsed_ms / len(all_results), 3),
            "replay.observe_only_zero_blocked": all(r["blocked"] is False for r in all_results),
            "replay.zero_tokens_used": True,
        }
        print("KAIZEN_METRICS " + json.dumps(metrics, separators=(",", ":")))


if __name__ == "__main__":
    unittest.main()
