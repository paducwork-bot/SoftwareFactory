#!/usr/bin/env python3
"""In-memory diagnostic verification matrix for kaizen_benchmark._parse_test_counts and timeout handling.

Covers without spawning real subprocesses, network calls, or filesystem writes:
  - Pytest same-line multi-failure summaries (`2 failed, 3 passed, 1 error`, xfail/xpass)
  - Multi-line summaries (`0 failed\\n2 errors` with rc=0, split passed/failed/errors)
  - Repeated identical summaries vs distinct multi-block summaries
  - Conflicting metadata (rc=0 with failures, rc!=0 with passing text, conflicting counts, mixed formats)
  - Traceback and log noise isolation (no blind regex summing over logs)
  - Mocked subprocess.TimeoutExpired with bytes, str, and None stdout/stderr preserving rc=124 infra semantics
"""

from __future__ import annotations

import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

SF_ROOT = Path(__file__).resolve().parent.parent
DASHBOARD_DIR = str(SF_ROOT / "dashboard")
if DASHBOARD_DIR not in sys.path:
    sys.path.insert(0, DASHBOARD_DIR)

from control_plane.kaizen_benchmark import _parse_test_counts, _run_timed_cmd  # noqa: E402


class TestKaizenBenchmarkDiagnostics(unittest.TestCase):
    """Pure in-memory matrix for parser edge cases and timeout invariants."""

    def test_01_pytest_same_line_and_multiline_failures(self) -> None:
        cases = [
            (
                "same_line_failed_passed_error_rc1",
                "2 failed, 3 passed, 1 error",
                1,
                (3, 3),
            ),
            (
                "same_line_failed_passed_error_rc0_conflict",
                "2 failed, 3 passed, 1 error",
                0,
                (3, 3),
            ),
            (
                "same_line_decorated_error_before_failed",
                "==== 1 error, 2 failed, 3 passed, 1 skipped, 2 warnings in 0.45s ====",
                1,
                (3, 3),
            ),
            (
                "same_line_xfailed_xpassed_not_counted_as_failed_or_passed",
                "==== 3 passed, 2 xfailed, 1 xpassed in 0.30s ====",
                0,
                (3, 0),
            ),
            (
                "multiline_zero_failed_and_two_errors_rc0",
                "0 failed\n2 errors",
                0,
                (0, 2),
            ),
            (
                "multiline_passed_zero_failed_two_errors_rc0",
                "3 passed\n0 failed\n2 errors",
                0,
                (3, 2),
            ),
            (
                "multiline_failed_and_errors_rc1",
                "1 failed\n2 errors",
                1,
                (0, 3),
            ),
            (
                "multiline_collection_interrupted_and_summary",
                (
                    "!!!!!!!!!!!!!!!!!!!! Interrupted: 1 error during collection !!!!!!!!!!!!!!!!!!!!\n"
                    "=============================== 1 error in 0.15s ==============================="
                ),
                2,
                (0, 1),
            ),
        ]
        for label, output, rc, expected in cases:
            with self.subTest(case=label):
                self.assertEqual(_parse_test_counts(output, rc), expected)

    def test_02_pytest_traceback_noise_and_repeated_summaries(self) -> None:
        cases = [
            (
                "traceback_noise_before_passing_summary",
                (
                    "Traceback (most recent call last):\n"
                    '  File "test_app.py", line 14, in test_parse\n'
                    '    assert msg == "2 failed, 1 error"\n'
                    "AssertionError: expected 0 failed, got 3 errors\n"
                    "=================== 5 passed in 0.08s ==================="
                ),
                0,
                (5, 0),
            ),
            (
                "traceback_noise_before_failing_summary",
                (
                    "Traceback (most recent call last):\n"
                    '  File "test_app.py", line 14, in test_parse\n'
                    '    assert msg == "0 errors"\n'
                    "AssertionError: expected 9 passed but saw 4 errors\n"
                    "=================== 1 failed, 4 passed in 0.12s ==================="
                ),
                1,
                (4, 1),
            ),
            (
                "traceback_only_without_summary_does_not_fabricate_passes",
                (
                    "Traceback (most recent call last):\n"
                    '  File "test_app.py", line 14, in test_parse\n'
                    '    assert msg == "2 passed"\n'
                    "AssertionError: assert '0 passed' == '2 passed'\n"
                ),
                1,
                (0, 1),
            ),
            (
                "repeated_identical_pytest_summary_not_double_counted",
                (
                    "=== 2 failed, 3 passed, 1 error in 0.42s ===\n"
                    "=== 2 failed, 3 passed, 1 error in 0.42s ==="
                ),
                1,
                (3, 3),
            ),
            (
                "earlier_pass_then_later_fail_uses_final_summary",
                (
                    "=== 5 passed in 0.10s ===\n"
                    "=== 1 failed, 4 passed in 0.20s ==="
                ),
                1,
                (4, 1),
            ),
            (
                "earlier_fail_then_later_pass_rc0_preserves_failure",
                (
                    "=== 2 failed, 3 passed in 0.10s ===\n"
                    "=== 5 passed in 0.20s ==="
                ),
                0,
                (5, 2),
            ),
        ]
        for label, output, rc, expected in cases:
            with self.subTest(case=label):
                self.assertEqual(_parse_test_counts(output, rc), expected)

    def test_03_unittest_multiline_traceback_repeated_and_conflicts(self) -> None:
        cases = [
            (
                "unittest_failures_and_errors_same_line_rc1",
                "Ran 5 tests in 0.012s\n\nFAILED (failures=2, errors=1)",
                1,
                (2, 3),
            ),
            (
                "unittest_zero_failures_two_errors_rc0_conflict",
                "Ran 5 tests in 0.012s\n\nFAILED (failures=0, errors=2)",
                0,
                (3, 2),
            ),
            (
                "unittest_bare_failed_rc0_conflict",
                "Ran 5 tests in 0.012s\n\nFAILED",
                0,
                (4, 1),
            ),
            (
                "unittest_unexpected_successes_rc0_conflict",
                "Ran 5 tests in 0.012s\n\nFAILED (unexpected successes=1)",
                0,
                (4, 1),
            ),
            (
                "unittest_expected_failures_on_ok_not_counted_as_failure",
                "Ran 5 tests in 0.012s\n\nOK (skipped=1, expected failures=2)",
                0,
                (5, 0),
            ),
            (
                "unittest_expected_failures_alongside_real_failure",
                "Ran 5 tests in 0.012s\n\nFAILED (failures=1, expected failures=2)",
                1,
                (4, 1),
            ),
            (
                "unittest_traceback_mentions_failures_before_ok",
                (
                    "AssertionError: expected failures=2, errors=1\n"
                    "----------------------------------------------------------------------\n"
                    "Ran 5 tests in 0.005s\n\n"
                    "OK"
                ),
                0,
                (5, 0),
            ),
            (
                "unittest_traceback_mentions_failures_before_real_failed",
                (
                    "AssertionError: expected failures=2\n"
                    "----------------------------------------------------------------------\n"
                    "Ran 5 tests in 0.005s\n\n"
                    "FAILED (failures=1)"
                ),
                1,
                (4, 1),
            ),
            (
                "unittest_repeated_identical_summary_not_double_counted",
                (
                    "Ran 5 tests in 0.01s\n\nFAILED (failures=1, errors=1)\n"
                    "Ran 5 tests in 0.01s\n\nFAILED (failures=1, errors=1)"
                ),
                1,
                (3, 2),
            ),
            (
                "unittest_earlier_ok_then_later_failed_uses_latest_ran",
                (
                    "Ran 2 tests in 0.01s\n\nOK\n"
                    "Ran 5 tests in 0.02s\n\nFAILED (failures=1, errors=2)"
                ),
                1,
                (2, 3),
            ),
            (
                "unittest_earlier_failed_then_later_ok_rc0_preserves_failure",
                (
                    "Ran 5 tests in 0.01s\n\nFAILED (failures=2)\n"
                    "Ran 5 tests in 0.02s\n\nOK"
                ),
                0,
                (3, 2),
            ),
            (
                "unittest_errors_exceed_ran_clamps_passed_to_zero",
                "Ran 2 tests in 0.01s\n\nFAILED (failures=2, errors=1)",
                1,
                (0, 3),
            ),
        ]
        for label, output, rc, expected in cases:
            with self.subTest(case=label):
                self.assertEqual(_parse_test_counts(output, rc), expected)

    def test_04_tap_multiline_repeated_and_conflicting_metadata(self) -> None:
        cases = [
            (
                "tap_spec_glyph_pass_and_fail",
                "ℹ tests 5\nℹ pass 3\nℹ fail 2",
                1,
                (3, 2),
            ),
            (
                "tap_multiline_zero_fail_then_nonzero_fail_rc0",
                "# tests 5\n# pass 3\n# fail 0\n# fail 2",
                0,
                (3, 2),
            ),
            (
                "tap_earlier_pass_block_then_later_fail_block",
                "# tests 10\n# pass 10\n# fail 0\n# tests 10\n# pass 8\n# fail 2",
                1,
                (8, 2),
            ),
            (
                "tap_earlier_fail_block_then_later_pass_block_rc0",
                "# tests 10\n# pass 8\n# fail 2\n# tests 10\n# pass 10\n# fail 0",
                0,
                (10, 2),
            ),
            (
                "tap_repeated_identical_summary_not_double_counted",
                "# tests 5\n# pass 3\n# fail 2\n# tests 5\n# pass 3\n# fail 2",
                1,
                (3, 2),
            ),
            (
                "tap_conflicting_pass_equals_tests_with_nonzero_fail_rc0",
                "# tests 5\n# pass 5\n# fail 2",
                0,
                (5, 2),
            ),
            (
                "tap_cancelled_counts_as_failure_even_with_rc0",
                "# tests 5\n# pass 4\n# fail 0\n# cancelled 1",
                0,
                (4, 1),
            ),
            (
                "mixed_earlier_tap_pass_overridden_by_later_unittest_fail",
                "# pass 10\n# fail 0\nRan 5 tests in 0.01s\n\nFAILED (failures=2)",
                0,
                (3, 2),
            ),
            (
                "mixed_earlier_tap_fail_preserved_when_later_unittest_ok_rc0",
                "# tests 5\n# pass 3\n# fail 2\nRan 5 tests in 0.01s\n\nOK",
                0,
                (3, 2),
            ),
            (
                "mixed_earlier_unittest_fail_preserved_when_later_tap_pass_rc0",
                "Ran 5 tests in 0.01s\n\nFAILED (failures=2)\n# tests 5\n# pass 5\n# fail 0",
                0,
                (3, 2),
            ),
            (
                "mixed_earlier_pytest_fail_preserved_when_later_unittest_ok_rc0",
                "==== 2 failed, 3 passed, 1 error in 0.15s ====\nRan 5 tests in 0.01s\n\nOK",
                0,
                (3, 3),
            ),
            (
                "mixed_earlier_unittest_ok_then_later_pytest_fail_rc1",
                "Ran 5 tests in 0.01s\n\nOK\n==== 2 failed, 3 passed in 0.15s ====",
                1,
                (3, 2),
            ),
            (
                "mixed_earlier_vitest_fail_preserved_when_later_unittest_ok_rc0",
                " Test Files  1 failed (1)\n      Tests  2 failed | 8 passed (10)\nRan 5 tests in 0.01s\n\nOK",
                0,
                (8, 2),
            ),
            (
                "mixed_earlier_unittest_ok_then_later_vitest_fail_rc1",
                "Ran 5 tests in 0.01s\n\nOK\n Test Files  1 failed (1)\n      Tests  2 failed | 8 passed (10)",
                1,
                (8, 2),
            ),
            (
                "mixed_both_formats_fail_keeps_largest_failure_without_summing",
                "# tests 5\n# pass 2\n# fail 3\nRan 5 tests in 0.01s\n\nFAILED (failures=1)",
                1,
                (2, 3),
            ),
            (
                "mixed_both_formats_pass_uses_latest_summary",
                "# tests 5\n# pass 5\n# fail 0\nRan 8 tests in 0.01s\n\nOK",
                0,
                (8, 0),
            ),
        ]
        for label, output, rc, expected in cases:
            with self.subTest(case=label):
                self.assertEqual(_parse_test_counts(output, rc), expected)

    def test_05_returncode_0_1_124_127_and_no_fake_passes_on_infra_codes(self) -> None:
        success_samples = (
            ("tap", "# tests 10\n# pass 10\n# fail 0"),
            ("vitest", " Test Files  1 passed (1)\n      Tests  10 passed (10)"),
            ("pytest", "==== 10 passed in 1.0s ===="),
            ("unittest", "Ran 10 tests in 0.5s\n\nOK"),
        )
        for fmt, output in success_samples:
            with self.subTest(fmt=fmt, rc=0):
                self.assertEqual(_parse_test_counts(output, 0), (10, 0))
            with self.subTest(fmt=fmt, rc=1):
                _, failed = _parse_test_counts(output, 1)
                self.assertGreaterEqual(failed, 1)
            for infra_rc in (124, 127):
                with self.subTest(fmt=fmt, rc=infra_rc):
                    passed, failed = _parse_test_counts(output, infra_rc)
                    self.assertEqual(passed, 0, f"rc={infra_rc} must not report fake passed tests")
                    self.assertGreaterEqual(failed, 1)

        with self.subTest(case="empty_output_rc0"):
            self.assertEqual(_parse_test_counts("", 0), (1, 0))
        for rc in (1, 124, 127):
            with self.subTest(case="empty_output", rc=rc):
                self.assertEqual(_parse_test_counts("", rc), (0, 1))

    def test_06_run_timed_cmd_timeout_expired_payload_variants(self) -> None:
        variants = [
            (
                "bytes_partial_success_and_traceback",
                b"==== 10 passed in 0.4s ====\n",
                b"Traceback (most recent call last):\nAssertionError: partial\n",
            ),
            (
                "str_partial_tap_and_stderr",
                "# tests 10\n# pass 10\n# fail 0\n",
                "Traceback (most recent call last):\nAssertionError: partial\n",
            ),
            (
                "none_stdout_and_stderr",
                None,
                None,
            ),
            (
                "mixed_bytes_and_none",
                b"Ran 10 tests in 0.1s\n\nOK\n",
                None,
            ),
        ]
        for label, out_val, err_val in variants:
            with self.subTest(variant=label):
                exc = subprocess.TimeoutExpired(
                    cmd=["python3", "-m", "unittest"],
                    timeout=30,
                    output=out_val,
                    stderr=err_val,
                )
                with mock.patch("control_plane.kaizen_benchmark.subprocess.run", side_effect=exc):
                    res = _run_timed_cmd(["python3", "-m", "unittest"], SF_ROOT, timeout=30)

                self.assertFalse(res["ok"])
                self.assertEqual(res["returncode"], 124)
                self.assertIsInstance(res["elapsed_ms"], float)
                self.assertEqual(res["output"], "Timed out after 30s")
                self.assertNotIn("Traceback (most recent call last):", res["output"])
                self.assertNotIn("AssertionError", res["output"])
                self.assertEqual(_parse_test_counts(res["output"], res["returncode"]), (0, 1))

    def test_07_vitest_summaries_test_files_and_traceback_isolation(self) -> None:
        cases = [
            (
                "vitest_passing_summary_ignores_test_files",
                " Test Files  2 passed (2)\n      Tests  10 passed (10)\n   Start at  12:00:00\n   Duration  0.42s",
                0,
                (10, 0),
            ),
            (
                "vitest_single_space_passing_summary",
                "Tests 10 passed (10)",
                0,
                (10, 0),
            ),
            (
                "vitest_failed_and_passed_pipe_summary_rc1",
                " Test Files  1 failed | 1 passed (2)\n      Tests  2 failed | 8 passed (10)\n   Duration  0.51s",
                1,
                (8, 2),
            ),
            (
                "vitest_failed_and_passed_rc0_conflict",
                "Tests 2 failed | 8 passed (10)",
                0,
                (8, 2),
            ),
            (
                "vitest_failed_passed_skipped_todo",
                "      Tests  1 failed | 7 passed | 2 skipped | 1 todo (11)",
                1,
                (7, 1),
            ),
            (
                "vitest_unhandled_errors_line_after_tests_rc0",
                " Test Files  1 passed (1)\n      Tests  10 passed (10)\n     Errors  2 errors\n   Duration  0.30s",
                0,
                (10, 2),
            ),
            (
                "vitest_ansi_colored_summary",
                (
                    "\x1b[2m      Tests \x1b[22m "
                    "\x1b[1m\x1b[31m2 failed\x1b[39m\x1b[22m"
                    "\x1b[2m | \x1b[22m"
                    "\x1b[1m\x1b[32m8 passed\x1b[39m\x1b[22m"
                    "\x1b[90m (10)\x1b[39m"
                ),
                1,
                (8, 2),
            ),
            (
                "vitest_test_files_only_rc0_does_not_count_files_as_tests",
                " Test Files  4 passed (4)\n   Duration  0.20s",
                0,
                (1, 0),
            ),
            (
                "vitest_test_files_only_failed_rc1",
                " Test Files  2 failed (2)\n   Duration  0.20s",
                1,
                (0, 1),
            ),
            (
                "vitest_traceback_and_diff_noise_ignored",
                (
                    "FAIL src/app.test.ts > parser\n"
                    'AssertionError: expected "Tests 10 passed (10)" to equal "Tests 2 failed | 8 passed (10)"\n'
                    "  - Tests 10 passed (10)\n"
                    "  + Tests 2 failed | 8 passed (10)\n"
                    "  at src/app.test.ts:14:9\n"
                    " Test Files  1 failed (1)\n"
                    "      Tests  1 failed | 9 passed (10)"
                ),
                1,
                (9, 1),
            ),
            (
                "vitest_traceback_only_without_summary_does_not_fabricate_passes",
                (
                    'AssertionError: expected "Tests 10 passed (10)"\n'
                    "  at src/app.test.ts:14:9\n"
                    " Test Files  1 failed (1)"
                ),
                1,
                (0, 1),
            ),
            (
                "vitest_repeated_identical_summary_not_double_counted",
                "      Tests  2 failed | 8 passed (10)\n      Tests  2 failed | 8 passed (10)",
                1,
                (8, 2),
            ),
            (
                "vitest_earlier_fail_then_later_pass_rc0_preserves_failure",
                "      Tests  2 failed | 8 passed (10)\n      Tests  10 passed (10)",
                0,
                (8, 2),
            ),
        ]
        for label, output, rc, expected in cases:
            with self.subTest(case=label):
                self.assertEqual(_parse_test_counts(output, rc), expected)


if __name__ == "__main__":
    unittest.main()
