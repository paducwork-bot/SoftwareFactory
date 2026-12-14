#!/usr/bin/env python3
"""Standalone regression tests for on-demand self-audit digest tracemalloc peak benchmark."""

from __future__ import annotations

import ast
import copy
import json
import shutil
import subprocess
import sys
import tempfile
import tracemalloc
import unittest
from pathlib import Path
from typing import Any

SF_ROOT = Path(__file__).resolve().parent.parent
WD_BLACK_TEMP = Path("/Volumes/WD_BLACK/System/Temp")
sys.path.insert(0, str(SF_ROOT / "dashboard"))

from control_plane.kaizen_benchmark import (  # noqa: E402
    DIGEST_PEAK_DEFAULT_BUDGETS,
    DIGEST_PEAK_MIN_SAMPLES,
    DIGEST_PEAK_REQUIRED_SOURCES,
    build_digest_peak_fixtures,
    compare_digest_peak_allocations,
    compute_3d_scores,
    measure_digest_peak_allocation,
    run_3d_benchmark,
)
from control_plane.kaizen_pareto import evaluate_pareto_ratchet  # noqa: E402


def _make_wd_tempdir(prefix: str) -> Path:
    assert WD_BLACK_TEMP.is_dir(), f"WD_BLACK temp directory must be mounted: {WD_BLACK_TEMP}"
    return Path(tempfile.mkdtemp(prefix=prefix, dir=str(WD_BLACK_TEMP)))


def _write_fake_checkout(root: Path, module_source: str) -> Path:
    cp_dir = root / "dashboard" / "control_plane"
    cp_dir.mkdir(parents=True, exist_ok=True)
    (cp_dir / "__init__.py").write_text("", encoding="utf-8")
    (cp_dir / "factory_self_optimizer.py").write_text(module_source, encoding="utf-8")
    return root


_VALID_SYNTH_BASE_SRC = """
import json

SOURCES = ("sessions", "human_feedback", "errors", "kaizen_health", "website_missions")

def _pack_self_audit_digest_json(signal_digest, *, max_chars=9500):
    # Extra temporary allocations to simulate higher peak memory while returning identical valid JSON.
    _bloat = [f"pad-{i}-" + ("x" * 160) for i in range(180)]
    _ = len(_bloat)
    out = {
        "generated_at": signal_digest.get("generated_at", ""),
        "lookback_days": signal_digest.get("lookback_days", 0),
        "summary_counts": dict(signal_digest.get("summary_counts", {})),
    }
    for src in SOURCES:
        raw_src = signal_digest.get(src, {})
        src_out = {}
        om_by_field = {}
        om_total = 0
        for k, v in raw_src.items():
            if isinstance(v, list):
                kept = v[:1] if max_chars < 20000 else v[:2]
                src_out[k] = kept
                om = len(v) - len(kept)
                if om > 0:
                    om_by_field[k] = om
                    om_total += om
            else:
                src_out[k] = v
        src_out["omitted_count"] = om_total
        if om_by_field:
            src_out["omitted_by_field"] = om_by_field
        out[src] = src_out
    return json.dumps(out, ensure_ascii=False, separators=(",", ":"))
"""

_VALID_SYNTH_CAND_SRC = _VALID_SYNTH_BASE_SRC.replace(
    '    _bloat = [f"pad-{i}-" + ("x" * 160) for i in range(180)]\n    _ = len(_bloat)\n',
    "",
)


class TestKaizenDigestPeakBenchmark(unittest.TestCase):
    def test_01_fixture_structure_and_determinism(self) -> None:
        f1 = build_digest_peak_fixtures()
        f2 = build_digest_peak_fixtures()
        self.assertEqual(set(f1.keys()), {"small", "over_budget"})
        self.assertEqual(
            json.dumps(f1, sort_keys=False, ensure_ascii=False, separators=(",", ":")),
            json.dumps(f2, sort_keys=False, ensure_ascii=False, separators=(",", ":")),
        )
        self.assertEqual(
            json.dumps(f1, sort_keys=True, ensure_ascii=False),
            json.dumps(f2, sort_keys=True, ensure_ascii=False),
        )
        for name, fx in f1.items():
            self.assertIn("generated_at", fx)
            self.assertIn("lookback_days", fx)
            self.assertIsInstance(fx.get("summary_counts"), dict)
            for src in DIGEST_PEAK_REQUIRED_SOURCES:
                self.assertIn(src, fx, f"missing source {src} in {name}")
                list_items = sum(len(v) for v in fx[src].values() if isinstance(v, list))
                if name == "over_budget":
                    self.assertEqual(list_items, 100, f"expected 100 items in {src}")
                else:
                    self.assertGreater(list_items, 0)
        over_raw_len = len(json.dumps(f1["over_budget"], ensure_ascii=False, separators=(",", ":")))
        small_raw_len = len(json.dumps(f1["small"], ensure_ascii=False, separators=(",", ":")))
        self.assertGreater(over_raw_len, max(DIGEST_PEAK_DEFAULT_BUDGETS))
        self.assertLess(small_raw_len, min(DIGEST_PEAK_DEFAULT_BUDGETS))

    def test_02_aa_same_checkout_identical_workload_and_no_gain_beyond_noise(self) -> None:
        self.assertFalse(tracemalloc.is_tracing())
        res = compare_digest_peak_allocations(
            SF_ROOT,
            SF_ROOT,
            budgets=DIGEST_PEAK_DEFAULT_BUDGETS,
            samples=DIGEST_PEAK_MIN_SAMPLES,
        )
        self.assertFalse(tracemalloc.is_tracing())
        self.assertTrue(res["comparable"], res["incomparable_reasons"])
        self.assertEqual(res["status"], "comparable")
        self.assertTrue(res["diagnostic_only"])
        self.assertEqual(res["measurement_kind"], "python_tracemalloc_peak_bytes")
        self.assertEqual(res["comparable_cases_count"], 4)
        self.assertEqual(res["total_cases_count"], 4)
        self.assertEqual(set(res["by_budget"].keys()), {"9500", "48000"})

        expected_mod = (SF_ROOT / "dashboard" / "control_plane" / "factory_self_optimizer.py").resolve()
        for side_key in ("baseline", "candidate"):
            side = res[side_key]
            self.assertTrue(side["ok"])
            self.assertTrue(side["module_path_verified"])
            self.assertEqual(Path(side["module_path"]).resolve(), expected_mod)

        for key in ("small@9500", "small@48000", "over_budget@9500", "over_budget@48000"):
            case = res["cases"][key]
            self.assertTrue(case["comparable"], f"{key}: {case['incomparable_reasons']}")
            self.assertEqual(case["baseline_samples_count"], 7)
            self.assertEqual(case["candidate_samples_count"], 7)
            self.assertGreater(case["baseline_peak_bytes_median"], 0)
            self.assertGreater(case["candidate_peak_bytes_median"], 0)
            self.assertTrue(case["output_exact_text_match"])
            self.assertEqual(
                res["baseline"]["cases"][key]["workload_fingerprint"],
                res["candidate"]["cases"][key]["workload_fingerprint"],
            )
            self.assertEqual(
                res["baseline"]["cases"][key]["output_canonical_sha256"],
                res["candidate"]["cases"][key]["output_canonical_sha256"],
            )
            self.assertFalse(case["exceeds_noise"], f"A/A must not claim gain beyond noise: {case}")
            self.assertEqual(case["signal_status"], "no_change_within_noise")
            if key.startswith("small@"):
                self.assertEqual(case["omitted_total"], 0)
            else:
                self.assertGreater(case["omitted_total"], 0)

    def test_03_ab_c9f578f_vs_head_real_git_worktree(self) -> None:
        chk = subprocess.run(
            ["git", "-C", str(SF_ROOT), "cat-file", "-e", "c9f578f^{commit}"],
            capture_output=True,
            text=True,
        )
        if chk.returncode != 0:
            self.skipTest("Commit c9f578f not available in current git clone")

        tmp_base = _make_wd_tempdir("sf-digest-peak-c9f578f-")
        try:
            subprocess.run(
                ["git", "-C", str(SF_ROOT), "worktree", "add", "--detach", str(tmp_base), "c9f578f"],
                check=True,
                capture_output=True,
                text=True,
            )
            ab = compare_digest_peak_allocations(
                tmp_base,
                SF_ROOT,
                budgets=(9500, 48000),
                samples=7,
            )
            self.assertFalse(tracemalloc.is_tracing())
            self.assertTrue(ab["comparable"], ab["incomparable_reasons"])
            self.assertTrue(ab["baseline"]["module_path_verified"])
            self.assertTrue(ab["candidate"]["module_path_verified"])
            self.assertTrue(Path(ab["baseline"]["module_path"]).resolve().is_relative_to(tmp_base.resolve()))
            self.assertTrue(Path(ab["candidate"]["module_path"]).resolve().is_relative_to(SF_ROOT.resolve()))
            self.assertNotEqual(ab["baseline"]["module_path"], ab["candidate"]["module_path"])

            for budget_str in ("9500", "48000"):
                self.assertIn(budget_str, ab["by_budget"])
                for fx_name in ("small", "over_budget"):
                    case = ab["by_budget"][budget_str][fx_name]
                    self.assertTrue(case["comparable"])
                    self.assertGreater(case["baseline_peak_bytes_median"], 0)
                    self.assertGreater(case["candidate_peak_bytes_median"], 0)
                    self.assertGreaterEqual(case["baseline_peak_bytes_spread"], 0)
                    self.assertGreaterEqual(case["candidate_peak_bytes_spread"], 0)
                    self.assertIsNotNone(case["baseline_peak_bytes_iqr"])
                    self.assertIsNotNone(case["candidate_peak_bytes_iqr"])
                    self.assertIsNotNone(case["delta_bytes"])
                    self.assertIsNotNone(case["delta_pct"])
                    self.assertIsNotNone(case["savings_pct"])
                    # Does NOT require 10% gain as a pass condition; verifies real observed direction on 3c2b4cf.
                    self.assertLess(case["candidate_peak_bytes_median"], case["baseline_peak_bytes_median"])
                    self.assertGreater(case["savings_bytes"], 0)
                    self.assertEqual(case["baseline_samples_count"], 7)
                    self.assertEqual(case["candidate_samples_count"], 7)
                    c_key = f"{fx_name}@{budget_str}"
                    self.assertTrue(ab["baseline"]["cases"][c_key]["input_immutable"])
                    self.assertTrue(ab["candidate"]["cases"][c_key]["input_immutable"])
                    self.assertEqual(
                        ab["baseline"]["cases"][c_key]["output_canonical_sha256"],
                        ab["candidate"]["cases"][c_key]["output_canonical_sha256"],
                    )
        finally:
            subprocess.run(
                ["git", "-C", str(SF_ROOT), "worktree", "remove", "--force", str(tmp_base)],
                capture_output=True,
                text=True,
            )
            shutil.rmtree(tmp_base, ignore_errors=True)

    def test_04_synthetic_ab_and_validation_rejection_guards(self) -> None:
        tmp_root = _make_wd_tempdir("sf-digest-peak-synth-")
        try:
            fx = {"small": build_digest_peak_fixtures()["small"]}
            base_dir = _write_fake_checkout(tmp_root / "base", _VALID_SYNTH_BASE_SRC)
            cand_dir = _write_fake_checkout(tmp_root / "cand", _VALID_SYNTH_CAND_SRC)

            # 1) Valid synthetic A/B with measurable peak reduction and identical JSON
            ab = compare_digest_peak_allocations(base_dir, cand_dir, budgets=(9500,), samples=7, fixtures=fx)
            self.assertTrue(ab["comparable"], ab["incomparable_reasons"])
            case = ab["cases"]["small@9500"]
            self.assertGreater(case["savings_bytes"], 10000)
            self.assertTrue(case["exceeds_noise"])
            self.assertEqual(case["signal_status"], "reduced_beyond_noise")

            # 2) Input mutation rejected
            mut_src = _VALID_SYNTH_CAND_SRC.replace(
                "    out = {",
                '    signal_digest["summary_counts"]["mutated"] = True\n    out = {',
            )
            mut_dir = _write_fake_checkout(tmp_root / "mut", mut_src)
            mut_res = compare_digest_peak_allocations(base_dir, mut_dir, budgets=(9500,), samples=7, fixtures=fx)
            self.assertFalse(mut_res["comparable"])
            self.assertFalse(mut_res["candidate"]["cases"]["small@9500"]["validations"]["input_immutable"])
            self.assertIsNone(mut_res["cases"]["small@9500"]["delta_bytes"])

            # 2b) In-place dict key-order mutation rejected even when canonical JSON is unchanged
            reorder_src = _VALID_SYNTH_CAND_SRC.replace(
                "    out = {",
                (
                    '    sc = signal_digest["summary_counts"]\n'
                    '    first_k = next(iter(sc))\n'
                    '    sc[first_k] = sc.pop(first_k)\n'
                    '    out = {'
                ),
            )
            reorder_dir = _write_fake_checkout(tmp_root / "reorder_mut", reorder_src)
            reorder_res = compare_digest_peak_allocations(base_dir, reorder_dir, budgets=(9500,), samples=7, fixtures=fx)
            self.assertFalse(reorder_res["comparable"])
            self.assertFalse(reorder_res["candidate"]["ok"])
            self.assertFalse(reorder_res["candidate"]["cases"]["small@9500"]["validations"]["input_immutable"])
            self.assertIn("input_mutated", reorder_res["candidate"]["cases"]["small@9500"]["errors"])
            self.assertIsNone(reorder_res["cases"]["small@9500"]["delta_bytes"])

            # 3) Inconsistent omitted_count rejected
            bad_om_src = _VALID_SYNTH_CAND_SRC.replace(
                'src_out["omitted_count"] = om_total',
                'src_out["omitted_count"] = om_total + 99',
            )
            bad_om_dir = _write_fake_checkout(tmp_root / "bad_om", bad_om_src)
            bad_om_res = measure_digest_peak_allocation(bad_om_dir, budgets=(9500,), samples=7, fixtures=fx)
            self.assertFalse(bad_om_res["ok"])
            self.assertFalse(bad_om_res["cases"]["small@9500"]["validations"]["omitted_counts_consistent"])

            # 4) Missing source rejected
            drop_src = _VALID_SYNTH_CAND_SRC.replace(
                '    return json.dumps(out, ensure_ascii=False, separators=(",", ":"))',
                '    out.pop("sessions", None)\n    return json.dumps(out, ensure_ascii=False, separators=(",", ":"))',
            )
            drop_dir = _write_fake_checkout(tmp_root / "drop_src", drop_src)
            drop_res = measure_digest_peak_allocation(drop_dir, budgets=(9500,), samples=7, fixtures=fx)
            self.assertFalse(drop_res["ok"])
            self.assertFalse(drop_res["cases"]["small@9500"]["validations"]["has_all_5_sources"])

            # 5) Non-equivalent valid JSON output rejected at compare time
            diff_src = _VALID_SYNTH_CAND_SRC.replace(
                '"lookback_days": signal_digest.get("lookback_days", 0),',
                '"lookback_days": 999,',
            )
            diff_dir = _write_fake_checkout(tmp_root / "diff_out", diff_src)
            diff_cmp = compare_digest_peak_allocations(base_dir, diff_dir, budgets=(9500,), samples=7, fixtures=fx)
            self.assertTrue(diff_cmp["candidate"]["ok"])
            self.assertFalse(diff_cmp["comparable"])
            self.assertIn("output_mismatch", diff_cmp["incomparable_reasons"])
            self.assertIsNone(diff_cmp["cases"]["small@9500"]["delta_pct"])

            # 6) Subprocess failure / syntax error never coerces peak to 0
            broken_dir = _write_fake_checkout(tmp_root / "broken", "def _pack_self_audit_digest_json(:\n")
            broken_res = compare_digest_peak_allocations(base_dir, broken_dir, budgets=(9500,), samples=7, fixtures=fx)
            self.assertFalse(broken_res["comparable"])
            self.assertFalse(broken_res["candidate"]["ok"])
            self.assertEqual(broken_res["candidate"]["cases"], {})
            self.assertIsNone(broken_res["cases"]["small@9500"]["candidate_peak_bytes_median"])
            self.assertIsNone(broken_res["cases"]["small@9500"]["delta_bytes"])
        finally:
            shutil.rmtree(tmp_root, ignore_errors=True)

    def test_05_incomparable_missing_baseline_mismatched_fixture_samples_and_python(self) -> None:
        fx = {"small": build_digest_peak_fixtures()["small"]}
        cand_rep = measure_digest_peak_allocation(SF_ROOT, budgets=(9500,), samples=7, fixtures=fx)
        self.assertTrue(cand_rep["ok"])

        # Missing baseline
        no_base = compare_digest_peak_allocations(None, None, baseline_report=None, candidate_report=cand_rep)
        self.assertFalse(no_base["comparable"])
        self.assertIn("missing_baseline", no_base["incomparable_reasons"])
        self.assertIsNone(no_base["cases"]["small@9500"]["baseline_peak_bytes_median"])
        self.assertIsNone(no_base["cases"]["small@9500"]["delta_bytes"])

        # Different fixture content under same fixture name
        alt_fx = copy.deepcopy(fx)
        alt_fx["small"]["lookback_days"] = 30
        base_alt = measure_digest_peak_allocation(SF_ROOT, budgets=(9500,), samples=7, fixtures=alt_fx)
        self.assertTrue(base_alt["ok"])
        diff_fx_cmp = compare_digest_peak_allocations(baseline_report=base_alt, candidate_report=cand_rep)
        self.assertFalse(diff_fx_cmp["comparable"])
        self.assertIn("fixture_mismatch", diff_fx_cmp["incomparable_reasons"])
        self.assertIn("workload_fingerprint_mismatch", diff_fx_cmp["incomparable_reasons"])
        self.assertIsNone(diff_fx_cmp["cases"]["small@9500"]["delta_pct"])

        # Different dict key order (sort_keys=True round-trip vs original fixture) on same checkout
        # must NEVER be marked comparable or report phantom savings beyond noise.
        full_orig = build_digest_peak_fixtures()
        full_sorted = json.loads(json.dumps(full_orig, sort_keys=True, ensure_ascii=False))
        sorted_base_rep = measure_digest_peak_allocation(
            SF_ROOT, budgets=DIGEST_PEAK_DEFAULT_BUDGETS, samples=DIGEST_PEAK_MIN_SAMPLES, fixtures=full_sorted
        )
        orig_cand_rep = measure_digest_peak_allocation(
            SF_ROOT, budgets=DIGEST_PEAK_DEFAULT_BUDGETS, samples=DIGEST_PEAK_MIN_SAMPLES, fixtures=full_orig
        )
        self.assertTrue(sorted_base_rep["ok"])
        self.assertTrue(orig_cand_rep["ok"])
        key_order_cmp = compare_digest_peak_allocations(
            baseline_report=sorted_base_rep, candidate_report=orig_cand_rep
        )
        self.assertFalse(key_order_cmp["comparable"])
        self.assertEqual(key_order_cmp["status"], "incomparable")
        self.assertEqual(key_order_cmp["comparable_cases_count"], 0)
        self.assertIn("fixture_mismatch", key_order_cmp["incomparable_reasons"])
        self.assertIn("workload_fingerprint_mismatch", key_order_cmp["incomparable_reasons"])
        for case_key in ("small@9500", "small@48000", "over_budget@9500", "over_budget@48000"):
            case = key_order_cmp["cases"][case_key]
            self.assertFalse(case["comparable"])
            self.assertEqual(case["status"], "incomparable")
            self.assertEqual(case["signal_status"], "incomparable")
            self.assertIsNone(case["delta_bytes"])
            self.assertIsNone(case["delta_pct"])
            self.assertIsNone(case["savings_pct"])
            self.assertIsNone(case["exceeds_noise"])
            self.assertIn("fixture_mismatch", case["incomparable_reasons"])
            self.assertIn("workload_fingerprint_mismatch", case["incomparable_reasons"])

        # Different Python version
        py_mismatch = copy.deepcopy(cand_rep)
        py_mismatch["python_version"] = "3.11.0"
        py_mismatch["cases"]["small@9500"]["python_version"] = "3.11.0"
        py_cmp = compare_digest_peak_allocations(baseline_report=py_mismatch, candidate_report=cand_rep)
        self.assertFalse(py_cmp["comparable"])
        self.assertTrue(any(r.startswith("python_version_mismatch") for r in py_cmp["incomparable_reasons"]))
        self.assertIsNone(py_cmp["cases"]["small@9500"]["delta_bytes"])

        # Insufficient samples (< 7), even when caller attempts min_samples=2
        few_rep = measure_digest_peak_allocation(SF_ROOT, budgets=(9500,), samples=3, min_samples=2, fixtures=fx)
        self.assertFalse(few_rep["ok"])
        self.assertFalse(few_rep["cases"]["small@9500"]["validations"]["sufficient_samples"])
        few_cmp = compare_digest_peak_allocations(
            baseline_report=few_rep, candidate_report=cand_rep, min_samples=2
        )
        self.assertFalse(few_cmp["comparable"])
        self.assertTrue(any("insufficient_samples" in r for r in few_cmp["incomparable_reasons"]))
        self.assertIsNone(few_cmp["cases"]["small@9500"]["delta_bytes"])

        # Zero peak bytes tampered into report must never be accepted
        zero_rep = copy.deepcopy(cand_rep)
        zero_rep["cases"]["small@9500"]["peak_bytes_median"] = 0
        zero_rep["cases"]["small@9500"]["peak_bytes_samples"] = [0] * 7
        zero_cmp = compare_digest_peak_allocations(baseline_report=zero_rep, candidate_report=cand_rep)
        self.assertFalse(zero_cmp["comparable"])
        self.assertIn("baseline_invalid_peak_bytes", zero_cmp["incomparable_reasons"])
        self.assertIsNone(zero_cmp["cases"]["small@9500"]["delta_bytes"])

    def test_06_default_benchmark_pareto_and_circular_import_invariants(self) -> None:
        # 1) Verify kaizen_benchmark.py has no module-level import of factory_self_optimizer
        kb_src = (SF_ROOT / "dashboard" / "control_plane" / "kaizen_benchmark.py").read_text(encoding="utf-8")
        tree = ast.parse(kb_src)
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    self.assertNotIn("factory_self_optimizer", alias.name)
            elif isinstance(node, ast.ImportFrom):
                self.assertNotIn("factory_self_optimizer", node.module or "")

        # 2) Default run_3d_benchmark does not start tracemalloc and does not inject digest peak metrics
        tmp_proj = _make_wd_tempdir("sf-digest-peak-3d-")
        try:
            (tmp_proj / "app.py").write_text("def hello(name: str) -> str:\n    return f'hi {name}'\n", encoding="utf-8")
            self.assertFalse(tracemalloc.is_tracing())
            rep = run_3d_benchmark(tmp_proj, project_slug="tiny_test", run_checks=False)
            self.assertFalse(tracemalloc.is_tracing())
            self.assertTrue(rep["ok"])
            metrics: dict[str, Any] = rep["metrics"]
            details: dict[str, Any] = rep["details"]
            for container in (metrics, details):
                for k in container:
                    self.assertNotIn("digest_peak", k)
                    self.assertNotIn("tracemalloc", k)
            self.assertIsNone(metrics["test_ms"])

            # 3) 3D scores and Pareto verdict remain completely unchanged
            scores = compute_3d_scores(metrics, baseline=metrics)
            self.assertEqual(scores, {
                "space_score": 100.0,
                "time_score": 100.0,
                "energy_score": 100.0,
                "composite_score": 100.0,
            })
            pareto_snap = {**metrics, "test_status": "passed", "test_passed": 5, "test_failed": 0}
            verdict_3d = evaluate_pareto_ratchet(
                baseline=pareto_snap,
                candidate=pareto_snap,
                target_axis="space",
            )
            self.assertFalse(verdict_3d["accepted"])
            self.assertEqual(verdict_3d["target_gain_pct"], 0.0)
            self.assertEqual(verdict_3d["axis_gains_pct"]["space"], 0.0)
            verdict_rel = evaluate_pareto_ratchet(
                baseline=pareto_snap,
                candidate=pareto_snap,
                target_axis="space",
                opportunity_mode="reliability_upgrade",
            )
            self.assertTrue(verdict_rel["accepted"])
            self.assertEqual(verdict_rel["verdict"], "reliability_verified")
            self.assertEqual(verdict_rel["target_gain_pct"], 0.0)
        finally:
            shutil.rmtree(tmp_proj, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
