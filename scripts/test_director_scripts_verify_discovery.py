#!/usr/bin/env python3
"""Standalone regression tests for `_detect_default_verify_command` `scripts/test_*.py` discovery.

Verifies:
  1. Projects with only `scripts/test_*.py` containing a `unittest.TestCase` are detected and run via
     `python3 -m unittest discover -s scripts -p 'test_*.py'`.
  2. A failing `unittest.TestCase` in `scripts/test_example.py` fails verification (non-zero returncode,
     1 test executed) instead of silently passing as "No verify_command configured".
  3. A passing `unittest.TestCase` in `scripts/test_example.py` runs 1 test and returns 0.
  4. Existing priority rules (explicit `verify_command`, `package.json` scripts, `tests/test_*.py`)
     remain unchanged.
  5. Pytest-only fixtures, `unittest.mock`-only fixtures, empty `TestCase` classes, string/comment
     mentions, empty directories, and non-`test_*.py` scripts do not trigger false-positive unittest
     discovery or attempt to install/invoke pytest.
  6. Subpackages under `scripts/` (directories containing `__init__.py`) fail closed so recursive
     `unittest discover` never imports out-of-scope packages or collects nested tests, while
     non-package subdirectories (e.g. `scripts/__pycache__`, `scripts/fixtures`) still allow
     flat `scripts/test_*.py` discovery without recursing.
  7. Factory default profile keeps its explicit `verify_command` untouched.
  8. Emits a `KAIZEN_METRICS` JSON line measuring detection latency and fixture verification runtime.
"""

from __future__ import annotations

import json
import statistics
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

SF_ROOT = Path(__file__).resolve().parent.parent
for _p in (str(SF_ROOT / "dashboard"), str(SF_ROOT / "scripts")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from control_plane.autonomous_director import (  # noqa: E402
    DEFAULT_PILOT_PROFILES,
    FactoryMetaDirector,
    _detect_default_verify_command,
)
from control_plane.kaizen_benchmark import (  # noqa: E402
    _parse_safe_verify_steps,
    _parse_test_counts,
    _run_timed_cmd,
)
from control_plane.storage_guard import wd_temp_root  # noqa: E402

EXPECTED_SCRIPTS_CMD = "python3 -m unittest discover -s scripts -p 'test_*.py'"


def _cannot_nest_seatbelt() -> bool:
    """Detect an outer macOS Seatbelt sandbox where nested sandbox-exec fails with EPERM."""
    try:
        probe = subprocess.run(
            ["/usr/bin/sandbox-exec", "-p", "(version 1)(allow default)", "/usr/bin/true"],
            capture_output=True,
            timeout=5,
        )
    except OSError:
        return False
    return probe.returncode != 0 and b"sandbox_apply: Operation not permitted" in probe.stderr


def _make_wd_tempdir(prefix: str = "sf_scripts_verify_") -> tempfile.TemporaryDirectory[str]:
    """Create a temp dir on WD_BLACK, falling back to worktree root under strict sandboxes."""
    candidates = [wd_temp_root(), SF_ROOT]
    last_err: Exception | None = None
    for base in candidates:
        try:
            if base.is_dir():
                return tempfile.TemporaryDirectory(prefix=prefix, dir=str(base))
        except OSError as exc:
            last_err = exc
    raise RuntimeError(f"Unable to create WD_BLACK temp dir: {last_err}")


def _write_file(root: Path, rel_path: str, content: str) -> Path:
    target = root / rel_path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    return target


class TestDirectorScriptsVerifyDiscovery(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = _make_wd_tempdir()
        self.root = Path(self._tmp.name)
        if _cannot_nest_seatbelt():
            # Inherit outer sandbox strictly for generated fixture projects inside self.root.
            sb_root = self.root / "_sb_scratch"
            sb_root.mkdir(parents=True, exist_ok=True)

            def fixture_command(argv, *, execution_cwd, scratch_dir, **kwargs):
                self.assertTrue(Path(execution_cwd).resolve().is_relative_to(self.root.resolve()))
                return argv, Path(scratch_dir)

            self.enterContext(mock.patch("control_plane.sandbox.wrap_cmd_in_seatbelt", fixture_command))
            self.enterContext(mock.patch("control_plane.kaizen_benchmark.wd_temp_root", lambda: sb_root))

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _new_fixture(self, name: str) -> Path:
        d = self.root / name
        d.mkdir(parents=True, exist_ok=True)
        return d

    def test_failing_scripts_unittest_detected_and_fails_verification(self) -> None:
        proj = self._new_fixture("failing_scripts_unittest")
        _write_file(
            proj,
            "scripts/test_example.py",
            (
                "import unittest\n\n"
                "class ExampleFailingTest(unittest.TestCase):\n"
                "    def test_expected_failure(self):\n"
                "        self.assertEqual(1, 2)\n"
            ),
        )

        cmd = _detect_default_verify_command(proj)
        self.assertEqual(cmd, EXPECTED_SCRIPTS_CMD)
        steps, parse_err = _parse_safe_verify_steps(cmd)
        self.assertEqual(parse_err, "")
        self.assertEqual(steps, [["python3", "-m", "unittest", "discover", "-s", "scripts", "-p", "test_*.py"]])

        res = _run_timed_cmd(cmd, proj, timeout=30, shell=True)
        self.assertFalse(res["ok"])
        self.assertNotEqual(res["returncode"], 0)
        passed, failed = _parse_test_counts(str(res.get("output") or ""), int(res["returncode"]))
        self.assertEqual(passed, 0)
        self.assertEqual(failed, 1)

        # Also verify the `_run_post_merge_h1_checks` path does not silently pass when profile has no verify_command.
        director = object.__new__(FactoryMetaDirector)
        main_res = director._run_post_merge_h1_checks(proj, "unconfigured-proj", {"verify_command": ""}, [])
        self.assertFalse(main_res["ok"])
        self.assertNotEqual(main_res["returncode"], 0)
        self.assertNotIn("No verify_command configured", str(main_res.get("output") or ""))

    def test_passing_scripts_unittest_detected_and_runs_one_test(self) -> None:
        proj = self._new_fixture("passing_scripts_unittest")
        _write_file(
            proj,
            "scripts/test_example.py",
            (
                "import unittest\n\n"
                "class ExamplePassingTest(unittest.TestCase):\n"
                "    def test_expected_pass(self):\n"
                "        self.assertEqual(2 + 2, 4)\n"
            ),
        )

        cmd = _detect_default_verify_command(proj)
        self.assertEqual(cmd, EXPECTED_SCRIPTS_CMD)
        steps, parse_err = _parse_safe_verify_steps(cmd)
        self.assertEqual(parse_err, "")
        self.assertEqual(steps, [["python3", "-m", "unittest", "discover", "-s", "scripts", "-p", "test_*.py"]])

        res = _run_timed_cmd(cmd, proj, timeout=30, shell=True)
        self.assertTrue(res["ok"], res.get("output"))
        self.assertEqual(res["returncode"], 0)
        passed, failed = _parse_test_counts(str(res.get("output") or ""), int(res["returncode"]))
        self.assertEqual(passed, 1)
        self.assertEqual(failed, 0)

    def test_from_unittest_import_testcase_and_local_subclass_detected(self) -> None:
        proj = self._new_fixture("subclass_unittest")
        _write_file(
            proj,
            "scripts/test_sub.py",
            (
                "from unittest import TestCase as BaseTC\n\n"
                "class HelperBase(BaseTC):\n"
                "    value = 42\n\n"
                "class ConcreteTest(HelperBase):\n"
                "    def test_value(self):\n"
                "        self.assertEqual(self.value, 42)\n"
            ),
        )

        self.assertEqual(_detect_default_verify_command(proj), EXPECTED_SCRIPTS_CMD)

    def test_priority_preserved_for_explicit_verify_npm_and_tests_dir(self) -> None:
        # 1. Explicit factory profile verify_command untouched
        factory_profile = DEFAULT_PILOT_PROFILES.get("factory") or {}
        self.assertEqual(
            factory_profile.get("verify_command"),
            "python3 -m unittest scripts/test_autonomous_kaizen.py scripts/test_github_scout_arena.py",
        )

        # 2. Explicit profile verify_command takes precedence in _run_post_merge_h1_checks
        explicit_proj = self._new_fixture("explicit_override")
        _write_file(
            explicit_proj,
            "scripts/test_example.py",
            "import unittest\nclass T(unittest.TestCase):\n    def test_fail(self):\n        self.fail('boom')\n",
        )
        director = object.__new__(FactoryMetaDirector)
        explicit_res = director._run_post_merge_h1_checks(
            explicit_proj,
            "custom-proj",
            {"verify_command": "python3 -c 'print(\"explicit-ok\")'"},
            [],
        )
        self.assertTrue(explicit_res["ok"])
        self.assertEqual(explicit_res["returncode"], 0)
        self.assertIn("explicit-ok", str(explicit_res.get("output") or ""))

        # 3. package.json scripts take priority over both tests/ and scripts/
        npm_proj = self._new_fixture("npm_priority")
        _write_file(
            npm_proj,
            "package.json",
            json.dumps({"name": "demo", "scripts": {"typecheck": "tsc --noEmit", "test": "vitest run"}}),
        )
        _write_file(npm_proj, "tests/test_a.py", "import unittest\nclass A(unittest.TestCase):\n    def test_a(self): pass\n")
        _write_file(npm_proj, "scripts/test_b.py", "import unittest\nclass B(unittest.TestCase):\n    def test_b(self): pass\n")
        self.assertEqual(_detect_default_verify_command(npm_proj), "npm run typecheck && npm test")

        # 4. package.json without test/typecheck falls through to scripts/ unittest
        npm_no_test_proj = self._new_fixture("npm_no_test_scripts")
        _write_file(
            npm_no_test_proj,
            "package.json",
            json.dumps({"name": "demo", "scripts": {"dev": "vite"}}),
        )
        _write_file(
            npm_no_test_proj,
            "scripts/test_b.py",
            "import unittest\nclass B(unittest.TestCase):\n    def test_b(self):\n        self.assertTrue(True)\n",
        )
        self.assertEqual(_detect_default_verify_command(npm_no_test_proj), EXPECTED_SCRIPTS_CMD)

        # 5. tests/test_*.py takes priority over scripts/test_*.py
        tests_proj = self._new_fixture("tests_dir_priority")
        _write_file(tests_proj, "tests/test_unit.py", "import unittest\nclass U(unittest.TestCase):\n    def test_u(self): pass\n")
        _write_file(tests_proj, "scripts/test_script.py", "import unittest\nclass S(unittest.TestCase):\n    def test_s(self): pass\n")
        self.assertEqual(_detect_default_verify_command(tests_proj), "python3 -m unittest discover -s tests")

        # 6. Empty tests/ dir (no test_*.py) falls through to scripts/test_*.py
        empty_tests_proj = self._new_fixture("empty_tests_dir")
        (empty_tests_proj / "tests").mkdir(parents=True, exist_ok=True)
        _write_file(
            empty_tests_proj,
            "scripts/test_script.py",
            "import unittest\nclass S(unittest.TestCase):\n    def test_s(self):\n        self.assertTrue(True)\n",
        )
        self.assertEqual(_detect_default_verify_command(empty_tests_proj), EXPECTED_SCRIPTS_CMD)

    def test_pytest_only_empty_and_non_unittest_fixtures_return_empty(self) -> None:
        cases = {
            "empty_project": None,
            "empty_scripts_dir": ("scripts/.keep", ""),
            "pytest_bare_fn": (
                "scripts/test_pytest_bare.py",
                "def test_something():\n    assert False\n",
            ),
            "pytest_explicit_import": (
                "scripts/test_pytest_import.py",
                "import pytest\n\nclass TestSuite:\n    def test_fail(self):\n        assert 1 == 2\n",
            ),
            "pytest_with_unittest_mock": (
                "scripts/test_pytest_mock.py",
                "from unittest import mock\n\ndef test_uses_mock():\n    assert mock.MagicMock() is not None\n",
            ),
            "unused_unittest_import_pytest_fn": (
                "scripts/test_unused_import.py",
                "import unittest\n\ndef test_only_pytest_function():\n    assert False\n",
            ),
            "empty_testcase_no_methods": (
                "scripts/test_empty_case.py",
                "import unittest\n\nclass EmptyCase(unittest.TestCase):\n    pass\n",
            ),
            "string_and_comment_mention_only": (
                "scripts/test_comment_only.py",
                "# unittest.TestCase\nDOC = '''import unittest\\nclass X(unittest.TestCase):\\n    def test_a(self): pass'''\ndef test_fn():\n    assert True\n",
            ),
            "non_matching_filename": (
                "scripts/helper_checks.py",
                "import unittest\nclass Check(unittest.TestCase):\n    def test_ok(self):\n        self.assertTrue(True)\n",
            ),
            "nested_in_function_not_discoverable": (
                "scripts/test_nested.py",
                "import unittest\ndef factory():\n    class Inner(unittest.TestCase):\n        def test_inner(self): pass\n",
            ),
            "syntax_error_file": (
                "scripts/test_broken.py",
                "import unittest\nclass Broken(unittest.TestCase):\n    def test_x(self)\n",
            ),
            "invalid_module_name_with_hyphen": (
                "scripts/test_bad-name.py",
                "import unittest\nclass BadName(unittest.TestCase):\n    def test_x(self):\n        self.assertEqual(1, 2)\n",
            ),
        }

        for name, spec in cases.items():
            with self.subTest(case=name):
                proj = self._new_fixture(name)
                if spec is not None:
                    _write_file(proj, spec[0], spec[1])
                self.assertEqual(_detect_default_verify_command(proj), "")

    def test_detection_does_not_execute_project_code(self) -> None:
        proj = self._new_fixture("no_code_execution")
        marker = proj / "EXECUTED_MARKER"
        _write_file(
            proj,
            "scripts/test_side_effect.py",
            (
                "import pathlib, unittest\n"
                f"pathlib.Path({str(marker)!r}).write_text('ran')\n\n"
                "class SideEffectTest(unittest.TestCase):\n"
                "    def test_ok(self):\n"
                "        self.assertTrue(True)\n"
            ),
        )

        cmd = _detect_default_verify_command(proj)
        self.assertEqual(cmd, EXPECTED_SCRIPTS_CMD)
        steps, parse_err = _parse_safe_verify_steps(cmd)
        self.assertEqual(parse_err, "")
        self.assertEqual(steps, [["python3", "-m", "unittest", "discover", "-s", "scripts", "-p", "test_*.py"]])
        self.assertFalse(marker.exists(), "Static detection must never import or execute project code")

    def test_subpackage_in_scripts_skips_fallback_without_executing_or_collecting_nested(self) -> None:
        proj = self._new_fixture("scripts_with_subpackage")
        init_marker = proj / "SUBPACKAGE_INIT_EXECUTED"
        nested_marker = proj / "NESTED_TEST_EXECUTED"
        _write_file(
            proj,
            "scripts/test_example.py",
            (
                "import unittest\n\n"
                "class FlatExampleTest(unittest.TestCase):\n"
                "    def test_ok(self):\n"
                "        self.assertEqual(1, 1)\n"
            ),
        )
        _write_file(
            proj,
            "scripts/tools/__init__.py",
            f"import pathlib\npathlib.Path({str(init_marker)!r}).write_text('imported')\n",
        )
        _write_file(
            proj,
            "scripts/tools/test_nested.py",
            (
                "import pathlib, unittest\n"
                f"pathlib.Path({str(nested_marker)!r}).write_text('imported')\n\n"
                "class NestedFailingTest(unittest.TestCase):\n"
                "    def test_nested_must_not_run(self):\n"
                "        self.fail('nested subpackage test must not be collected')\n"
            ),
        )

        # Unsafe for recursive `unittest discover -s scripts`: must skip fallback cleanly.
        cmd = _detect_default_verify_command(proj)
        self.assertEqual(cmd, "")
        self.assertFalse(init_marker.exists(), "Detection must not import scripts/tools/__init__.py")
        self.assertFalse(nested_marker.exists(), "Detection must not import scripts/tools/test_nested.py")

        # End-to-end verification path must neither execute the subpackage nor collect nested tests.
        director = object.__new__(FactoryMetaDirector)
        h1_res = director._run_post_merge_h1_checks(proj, "subpkg-proj", {"verify_command": ""}, [])
        self.assertFalse(init_marker.exists(), "Subpackage __init__.py must never execute during verification")
        self.assertFalse(nested_marker.exists(), "Nested test_nested.py must never be collected or executed")
        self.assertIn("No verify_command configured", str(h1_res.get("output") or ""))

        # Symlinked subpackage directory must also fail closed.
        sym_proj = self._new_fixture("scripts_with_symlink_subpackage")
        sym_target = self._new_fixture("external_pkg_target")
        sym_marker = sym_proj / "SYMLINK_SUBPKG_EXECUTED"
        _write_file(
            sym_target,
            "__init__.py",
            f"import pathlib\npathlib.Path({str(sym_marker)!r}).write_text('imported')\n",
        )
        _write_file(
            sym_target,
            "test_nested.py",
            "import unittest\nclass T(unittest.TestCase):\n    def test_fail(self): self.fail('boom')\n",
        )
        _write_file(
            sym_proj,
            "scripts/test_example.py",
            "import unittest\nclass Flat(unittest.TestCase):\n    def test_ok(self): self.assertTrue(True)\n",
        )
        (sym_proj / "scripts" / "tools_link").symlink_to(sym_target, target_is_directory=True)
        self.assertEqual(_detect_default_verify_command(sym_proj), "")
        self.assertFalse(sym_marker.exists())

    def test_non_package_subdir_in_scripts_still_discovers_flat_tests_without_recursing(self) -> None:
        proj = self._new_fixture("scripts_with_non_package_subdir")
        nested_marker = proj / "NON_PKG_NESTED_EXECUTED"
        deep_init_marker = proj / "DEEP_PKG_INIT_EXECUTED"
        _write_file(
            proj,
            "scripts/test_example.py",
            (
                "import unittest\n\n"
                "class FlatWithFixturesDirTest(unittest.TestCase):\n"
                "    def test_ok(self):\n"
                "        self.assertEqual(2 + 2, 4)\n"
            ),
        )
        # Non-package subdirectories (no __init__.py) such as __pycache__ or fixtures/
        # are never imported or traversed by `unittest discover -s scripts`.
        _write_file(proj, "scripts/__pycache__/placeholder.pyc", "")
        _write_file(proj, "scripts/fixtures/helper.py", "raise RuntimeError('must never run')\n")
        _write_file(
            proj,
            "scripts/fixtures/test_nested.py",
            (
                "import pathlib, unittest\n"
                f"pathlib.Path({str(nested_marker)!r}).write_text('ran')\n"
                "class Nested(unittest.TestCase):\n"
                "    def test_fail(self): self.fail('must not be collected')\n"
            ),
        )
        _write_file(
            proj,
            "scripts/fixtures/deep_pkg/__init__.py",
            f"import pathlib\npathlib.Path({str(deep_init_marker)!r}).write_text('ran')\n",
        )

        cmd = _detect_default_verify_command(proj)
        self.assertEqual(cmd, EXPECTED_SCRIPTS_CMD)

        res = _run_timed_cmd(cmd, proj, timeout=30, shell=True)
        self.assertTrue(res["ok"], res.get("output"))
        self.assertEqual(res["returncode"], 0)
        passed, failed = _parse_test_counts(str(res.get("output") or ""), int(res["returncode"]))
        self.assertEqual(passed, 1)
        self.assertEqual(failed, 0)
        self.assertFalse(nested_marker.exists())
        self.assertFalse(deep_init_marker.exists())

    def test_mixed_scripts_with_unittest_and_metrics_measurement(self) -> None:
        proj = self._new_fixture("mixed_scripts")
        _write_file(
            proj,
            "scripts/test_passing_unit.py",
            "import unittest\nclass UnitOk(unittest.TestCase):\n    def test_ok(self):\n        self.assertEqual(1, 1)\n",
        )
        _write_file(
            proj,
            "scripts/non_test_tool.py",
            "raise RuntimeError('must never be imported by verify discovery')\n",
        )

        # Measure bounded static detection latency separately from verification command execution.
        detect_samples_ms: list[float] = []
        detected_cmd = ""
        for _ in range(25):
            t0 = time.perf_counter()
            detected_cmd = _detect_default_verify_command(proj)
            detect_samples_ms.append((time.perf_counter() - t0) * 1000.0)
        self.assertEqual(detected_cmd, EXPECTED_SCRIPTS_CMD)

        t_verify_0 = time.perf_counter()
        verify_res = _run_timed_cmd(detected_cmd, proj, timeout=30, shell=True)
        verify_ms = (time.perf_counter() - t_verify_0) * 1000.0
        self.assertTrue(verify_res["ok"], verify_res.get("output"))
        passed, failed = _parse_test_counts(str(verify_res.get("output") or ""), int(verify_res["returncode"]))
        self.assertEqual(passed, 1)
        self.assertEqual(failed, 0)

        # Measure failing fixture detection + execution as well.
        fail_proj = self._new_fixture("metrics_fail_fixture")
        _write_file(
            fail_proj,
            "scripts/test_example.py",
            "import unittest\nclass FailCase(unittest.TestCase):\n    def test_fail(self):\n        self.assertEqual(1, 2)\n",
        )
        fail_cmd = _detect_default_verify_command(fail_proj)
        t_fail_0 = time.perf_counter()
        fail_res = _run_timed_cmd(fail_cmd, fail_proj, timeout=30, shell=True)
        fail_verify_ms = (time.perf_counter() - t_fail_0) * 1000.0
        fail_passed, fail_failed = _parse_test_counts(str(fail_res.get("output") or ""), int(fail_res["returncode"]))

        metrics = {
            "detect.median_ms": round(statistics.median(detect_samples_ms), 3),
            "detect.max_ms": round(max(detect_samples_ms), 3),
            "detect.matched_scripts_unittest": detected_cmd == EXPECTED_SCRIPTS_CMD,
            "verify_pass.elapsed_ms": round(verify_ms, 2),
            "verify_pass.ok": bool(verify_res["ok"]),
            "verify_pass.tests_passed": int(passed),
            "verify_fail.elapsed_ms": round(fail_verify_ms, 2),
            "verify_fail.caught_regression": (not bool(fail_res["ok"])) and fail_res["returncode"] != 0,
            "verify_fail.tests_failed": int(fail_failed),
            "verify_fail.tests_passed": int(fail_passed),
        }
        print("KAIZEN_METRICS " + json.dumps(metrics, sort_keys=True))


if __name__ == "__main__":
    unittest.main()
