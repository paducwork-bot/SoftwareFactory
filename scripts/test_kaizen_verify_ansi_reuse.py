#!/usr/bin/env python3
"""Standalone regression and benchmark tests for verify_command ANSI normalization reuse."""

from __future__ import annotations

import inspect
import json
import os
import statistics
import sys
import tempfile
import time
import tracemalloc
import unittest
from pathlib import Path
from unittest import mock

SF_ROOT = Path(__file__).resolve().parent.parent
if str(SF_ROOT) not in sys.path:
    sys.path.insert(0, str(SF_ROOT))

from dashboard.control_plane import kaizen_benchmark as kb  # noqa: E402
from dashboard.control_plane.storage_guard import wd_temp_root  # noqa: E402


class _CountingRegex:
    """Transparent proxy around a compiled regex that counts `.sub()` invocations."""

    def __init__(self, inner) -> None:
        self._inner = inner
        self.sub_calls = 0

    def sub(self, repl, string, count: int = 0):
        self.sub_calls += 1
        return self._inner.sub(repl, string, count=count)

    def __getattr__(self, name: str):
        return getattr(self._inner, name)


def _temp_parent_on_wd_black() -> Path:
    root = wd_temp_root()
    if root.is_dir() and os.access(root, os.W_OK):
        return root
    return SF_ROOT


def _head_verify_postprocess(output: str, returncode: int) -> tuple[int, int, int]:
    """Reference HEAD behavior before ANSI reuse: strips ANSI in _parse_test_counts and again for tsc."""
    tp, tf = kb._parse_test_counts(output, returncode)
    te = len(kb._TSC_ERR_RE.findall(kb._ANSI_ESCAPE_RE.sub("", output)))
    return tp, tf, te


def _candidate_verify_postprocess(output: str, returncode: int) -> tuple[int, int, int]:
    """Candidate verify_command post-processing: strip ANSI once when ESC is present and reuse."""
    v_clean = kb._ANSI_ESCAPE_RE.sub("", output) if "\x1b" in output else output
    tp, tf = kb._parse_test_counts(v_clean, returncode)
    te = len(kb._TSC_ERR_RE.findall(v_clean))
    del v_clean
    return tp, tf, te


def _make_representative_logs() -> dict[str, tuple[str, int]]:
    ansi_line = "\x1b[32m✓\x1b[0m \x1b[90msrc/components/panel.test.ts\x1b[0m \x1b[36m(12ms)\x1b[0m"
    ansi_4k = ("\n".join(ansi_line for _ in range(55)) + "\n\x1b[32mTests  55 passed (55)\x1b[0m\n")[-4000:]
    mixed_ts_4k = (
        "\n".join(
            f"\x1b[96msrc/mod_{i}.ts\x1b[0m:\x1b[93m{i + 10}\x1b[0m:\x1b[93m5\x1b[0m - "
            f"\x1b[91merror\x1b[0m \x1b[90mTS2322:\x1b[0m Type 'string' is not assignable."
            if i % 5 == 0
            else f"\x1b[32m✓\x1b[0m \x1b[90mtest/spec_{i}.test.ts\x1b[0m \x1b[36m({i}ms)\x1b[0m"
            for i in range(40)
        )
        + "\n\x1b[31mTests  1 failed | 39 passed (40)\x1b[0m\n"
    )[-4000:]
    plain_4k = (
        "\n".join(f"test_case_{i} ... ok" for i in range(120))
        + "\n----------------------------------------------------------------------\n"
        + "Ran 120 tests in 0.412s\n\nOK\n"
    )[-4000:]
    return {
        "ansi_4k": (ansi_4k, 0),
        "mixed_ts_4k": (mixed_ts_4k, 1),
        "plain_4k": (plain_4k, 0),
    }


def _interleaved_postprocess_bench(
    output: str,
    returncode: int,
    *,
    rounds: int = 40,
    iters_per_round: int = 120,
) -> dict[str, float | bool]:
    head_us: list[float] = []
    cand_us: list[float] = []
    parity_ok = True
    for r in range(rounds):
        order = ("head", "cand") if r % 2 == 0 else ("cand", "head")
        for kind in order:
            t0 = time.perf_counter_ns()
            if kind == "head":
                last_h = None
                for _ in range(iters_per_round):
                    last_h = _head_verify_postprocess(output, returncode)
            else:
                last_c = None
                for _ in range(iters_per_round):
                    last_c = _candidate_verify_postprocess(output, returncode)
            dt_us = (time.perf_counter_ns() - t0) / 1000.0 / iters_per_round
            (head_us if kind == "head" else cand_us).append(dt_us)
        if last_h != last_c:
            parity_ok = False
    head_med = statistics.median(head_us)
    cand_med = statistics.median(cand_us)
    head_iqr = statistics.quantiles(head_us, n=4)[2] - statistics.quantiles(head_us, n=4)[0]
    cand_iqr = statistics.quantiles(cand_us, n=4)[2] - statistics.quantiles(cand_us, n=4)[0]
    gain_pct = ((head_med - cand_med) / head_med * 100.0) if head_med > 0 else 0.0
    return {
        "head_med_us": round(head_med, 3),
        "cand_med_us": round(cand_med, 3),
        "head_iqr_us": round(head_iqr, 3),
        "cand_iqr_us": round(cand_iqr, 3),
        "gain_pct": round(gain_pct, 2),
        "equal": parity_ok,
    }


def _measure_peak_bytes(fn, output: str, returncode: int) -> int:
    tracemalloc.start()
    try:
        fn(output, returncode)
        _, peak = tracemalloc.get_traced_memory()
        return int(peak)
    finally:
        tracemalloc.stop()


class TestKaizenVerifyAnsiReuse(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(
            prefix="sf_verify_ansi_",
            dir=_temp_parent_on_wd_black(),
        )
        self.project_dir = Path(self._tmp.name)
        (self.project_dir / "app.py").write_text("def hello():\n    return 1\n", encoding="utf-8")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _run_verify_branch(self, output: str, returncode: int, *, infra_error: bool = False):
        counter = _CountingRegex(kb._ANSI_ESCAPE_RE)
        fake_vres = {
            "ok": returncode == 0,
            "returncode": returncode,
            "infra_error": infra_error,
            "elapsed_ms": 12.5,
            "output": output,
        }
        with (
            mock.patch.object(kb, "_run_timed_cmd", return_value=fake_vres),
            mock.patch.object(kb, "_ANSI_ESCAPE_RE", counter),
        ):
            report = kb.run_3d_benchmark(
                self.project_dir,
                verify_command="python3 -m unittest",
                run_checks=True,
            )
        return report, counter.sub_calls

    def test_agreed_ansi_case_reduces_sub_calls_from_two_to_one(self) -> None:
        raw_output = "\u001b[32m2 passed in 0.10s\u001b[0m\n"

        # Confirm HEAD baseline invokes _ANSI_ESCAPE_RE.sub twice on the agreed ANSI input.
        head_counter = _CountingRegex(kb._ANSI_ESCAPE_RE)
        with mock.patch.object(kb, "_ANSI_ESCAPE_RE", head_counter):
            head_tp, head_tf, head_te = _head_verify_postprocess(raw_output, 0)
        self.assertEqual(head_counter.sub_calls, 2)
        self.assertEqual((head_tp, head_tf, head_te), (2, 0, 0))

        # Verify modified verify_command branch invokes _ANSI_ESCAPE_RE.sub exactly once.
        report, cand_calls = self._run_verify_branch(raw_output, 0)
        m = report["metrics"]
        checks = report["details"]["checks"]
        self.assertEqual(cand_calls, 1)
        self.assertEqual(m["test_passed"], 2)
        self.assertEqual(m["test_failed"], 0)
        self.assertEqual(m["type_errors"], 0)
        self.assertEqual(m["test_status"], "passed")
        self.assertTrue(checks["test"]["ok"])
        self.assertEqual(checks["test"]["status"], "passed")
        self.assertEqual(checks["verify_command"]["status"], "passed")
        self.assertEqual(report["details"]["verify_output_tail"], raw_output)
        self.assertEqual(checks["verify_command"]["summary"], raw_output)

    def test_parse_test_counts_signature_and_direct_caller_behavior_preserved(self) -> None:
        sig = inspect.signature(kb._parse_test_counts)
        self.assertEqual(list(sig.parameters.keys()), ["output", "returncode"])
        self.assertEqual(kb._parse_test_counts("\u001b[32m2 passed in 0.10s\u001b[0m\n", 0), (2, 0))
        self.assertEqual(kb._parse_test_counts("Ran 3 tests in 0.01s\n\nOK\n", 0), (3, 0))

    def test_differential_parity_across_formats_and_edge_cases(self) -> None:
        cases = [
            ("tap_ansi", "\x1b[32m# tests 5\n# pass 5\n# fail 0\x1b[0m\n", 0, False, 1),
            ("tap_plain_fail", "ℹ tests 4\nℹ pass 3\nℹ fail 1\n", 1, False, 0),
            ("unittest_plain", "......\nRan 6 tests in 0.012s\n\nOK\n", 0, False, 0),
            ("unittest_fail", "..F.\nRan 4 tests in 0.020s\n\nFAILED (failures=1)\n", 1, False, 0),
            ("vitest_ansi", "\x1b[32mTests  12 passed (12)\x1b[0m\n", 0, False, 1),
            (
                "mixed_tsc_ansi",
                "\x1b[96msrc/a.ts\x1b[0m:1:1 - \x1b[91merror\x1b[0m \x1b[90mTS2322:\x1b[0m bad type\n"
                "\x1b[96msrc/b.ts\x1b[0m:2:1 - \x1b[91merror\x1b[0m \x1b[90mTS2345:\x1b[0m bad arg\n"
                "\x1b[31m1 failed, 4 passed in 0.42s\x1b[0m\n",
                1,
                False,
                1,
            ),
            (
                "conflicting_summaries",
                "\x1b[31m1 failed, 2 passed in 0.10s\x1b[0m\n"
                "\x1b[32mTests  3 passed (3)\x1b[0m\n"
                "Ran 3 tests in 0.05s\nOK\n",
                0,
                False,
                1,
            ),
            ("empty_ok", "", 0, False, 0),
            ("empty_fail", "", 1, False, 0),
            ("pytest_no_tests", "\x1b[33mcollected 0 items\nno tests ran in 0.01s\x1b[0m\n", 0, False, 1),
            ("infra_124", "\x1b[31mTimed out\x1b[0m\n", 124, True, 1),
            ("nonzero_no_summary", "\x1b[31mSegmentation fault\x1b[0m\n", 1, False, 1),
        ]
        no_tests_note = "No tests executed (0 passed, 0 failed)"
        for name, out, rc, infra, expected_calls in cases:
            with self.subTest(case=name):
                exp_tp, exp_tf, exp_te = _head_verify_postprocess(out, rc)
                exp_ok = rc == 0 and exp_tf == 0 and exp_tp > 0
                if exp_ok:
                    exp_status = "passed"
                elif rc == 0 and exp_tf == 0 and exp_tp == 0:
                    exp_status = "unavailable"
                else:
                    exp_status = "failed"
                exp_tail = (out[-2400:] or no_tests_note) if not exp_ok else out[-600:]
                exp_summary = out[-600:] or (no_tests_note if not exp_ok else "")

                report, calls = self._run_verify_branch(out, rc, infra_error=infra)
                m = report["metrics"]
                checks = report["details"]["checks"]

                self.assertEqual(calls, expected_calls)
                self.assertEqual(m["test_passed"], exp_tp)
                self.assertEqual(m["test_failed"], exp_tf)
                self.assertEqual(m["type_errors"], exp_te)
                self.assertEqual(m["test_status"], exp_status)
                self.assertEqual(m["test_returncode"], rc)
                self.assertEqual(m["infra_error"], infra or (rc in (124, 127)))
                self.assertEqual(report["details"]["verify_output_tail"], exp_tail)
                self.assertEqual(checks["verify_command"]["ok"], exp_ok)
                self.assertEqual(checks["verify_command"]["status"], exp_status)
                self.assertEqual(checks["verify_command"]["summary"], exp_summary)
                self.assertEqual(checks["test"]["ok"], exp_ok)
                self.assertEqual(checks["test"]["status"], exp_status)
                self.assertEqual(checks["test"]["via"], "verify_command")
                self.assertEqual(checks["test"]["passed"], exp_tp)
                self.assertEqual(checks["test"]["failed"], exp_tf)

    def test_interleaved_postprocess_benchmark_and_peak_memory(self) -> None:
        logs = _make_representative_logs()
        ansi_stats = _interleaved_postprocess_bench(*logs["ansi_4k"], rounds=40, iters_per_round=120)
        mixed_stats = _interleaved_postprocess_bench(*logs["mixed_ts_4k"], rounds=40, iters_per_round=120)
        plain_stats = _interleaved_postprocess_bench(*logs["plain_4k"], rounds=40, iters_per_round=120)

        self.assertTrue(ansi_stats["equal"])
        self.assertTrue(mixed_stats["equal"])
        self.assertTrue(plain_stats["equal"])

        # Post-processing speedup on ANSI logs must exceed measurement noise (IQR).
        ansi_delta = float(ansi_stats["head_med_us"]) - float(ansi_stats["cand_med_us"])
        mixed_delta = float(mixed_stats["head_med_us"]) - float(mixed_stats["cand_med_us"])
        self.assertGreater(ansi_delta, max(float(ansi_stats["head_iqr_us"]), float(ansi_stats["cand_iqr_us"])))
        self.assertGreater(mixed_delta, max(float(mixed_stats["head_iqr_us"]), float(mixed_stats["cand_iqr_us"])))

        # Verify peak memory does not grow meaningfully when reusing cleaned output.
        ansi_head_peak = _measure_peak_bytes(_head_verify_postprocess, *logs["ansi_4k"])
        ansi_cand_peak = _measure_peak_bytes(_candidate_verify_postprocess, *logs["ansi_4k"])
        mixed_head_peak = _measure_peak_bytes(_head_verify_postprocess, *logs["mixed_ts_4k"])
        mixed_cand_peak = _measure_peak_bytes(_candidate_verify_postprocess, *logs["mixed_ts_4k"])
        self.assertLessEqual(ansi_cand_peak, ansi_head_peak + 4096)
        self.assertLessEqual(mixed_cand_peak, mixed_head_peak + 4096)

        # Verify actual run_3d_benchmark verify_command path call counts, parity, and wall-clock stability.
        ansi_rep, ansi_calls = self._run_verify_branch(*logs["ansi_4k"])
        mixed_rep, mixed_calls = self._run_verify_branch(*logs["mixed_ts_4k"])
        plain_rep, plain_calls = self._run_verify_branch(*logs["plain_4k"])
        self.assertEqual(ansi_calls, 1)
        self.assertEqual(mixed_calls, 1)
        self.assertEqual(plain_calls, 0)
        for rep, (out, rc) in (
            (ansi_rep, logs["ansi_4k"]),
            (mixed_rep, logs["mixed_ts_4k"]),
            (plain_rep, logs["plain_4k"]),
        ):
            exp_tp, exp_tf, exp_te = _head_verify_postprocess(out, rc)
            self.assertEqual(
                (rep["metrics"]["test_passed"], rep["metrics"]["test_failed"], rep["metrics"]["type_errors"]),
                (exp_tp, exp_tf, exp_te),
            )

        fake_vres = {
            "ok": True,
            "returncode": 0,
            "infra_error": False,
            "elapsed_ms": 12.5,
            "output": logs["ansi_4k"][0],
        }
        e2e_ms: list[float] = []
        with mock.patch.object(kb, "_run_timed_cmd", return_value=fake_vres):
            for _ in range(30):
                t0 = time.perf_counter_ns()
                kb.run_3d_benchmark(
                    self.project_dir,
                    verify_command="python3 -m unittest",
                    run_checks=True,
                )
                e2e_ms.append((time.perf_counter_ns() - t0) / 1e6)

        metrics_payload = {
            "ansi_4k.head_med_us": ansi_stats["head_med_us"],
            "ansi_4k.cand_med_us": ansi_stats["cand_med_us"],
            "ansi_4k.gain_pct": ansi_stats["gain_pct"],
            "ansi_4k.equal": ansi_stats["equal"],
            "mixed_ts_4k.head_med_us": mixed_stats["head_med_us"],
            "mixed_ts_4k.cand_med_us": mixed_stats["cand_med_us"],
            "mixed_ts_4k.gain_pct": mixed_stats["gain_pct"],
            "mixed_ts_4k.equal": mixed_stats["equal"],
            "plain_4k.head_med_us": plain_stats["head_med_us"],
            "plain_4k.cand_med_us": plain_stats["cand_med_us"],
            "plain_4k.gain_pct": plain_stats["gain_pct"],
            "plain_4k.equal": plain_stats["equal"],
            "ansi_4k.head_peak_bytes": ansi_head_peak,
            "ansi_4k.cand_peak_bytes": ansi_cand_peak,
            "mixed_ts_4k.head_peak_bytes": mixed_head_peak,
            "mixed_ts_4k.cand_peak_bytes": mixed_cand_peak,
            "ansi_4k.sub_calls": ansi_calls,
            "mixed_ts_4k.sub_calls": mixed_calls,
            "plain_4k.sub_calls": plain_calls,
            "e2e_mock.med_ms": round(statistics.median(e2e_ms), 3),
        }
        print("KAIZEN_METRICS " + json.dumps(metrics_payload, sort_keys=True))


if __name__ == "__main__":
    unittest.main()
