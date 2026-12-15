#!/usr/bin/env python3
"""Standalone regression tests & matched benchmark for `_git_ignored_rel_paths` in `kaizen_benchmark.py`.

Verifies that `_git_ignored_rel_paths` uses NUL-delimited bytes (`git check-ignore --stdin -z`)
with `os.fsencode` / `os.fsdecode` so filenames with leading spaces, newlines, tabs, quotes,
and Unicode are preserved verbatim without breaking tracked-file semantics, nested projects,
batching, error handling, or typical-path parity/performance.
"""

from __future__ import annotations

import json
import os
import statistics
import subprocess
import sys
import tempfile
import time
import tracemalloc
import unittest
from pathlib import Path
from unittest import mock

SF_ROOT = Path(__file__).resolve().parent.parent
for _p in (str(SF_ROOT / "dashboard"), str(SF_ROOT / "scripts")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from control_plane import kaizen_benchmark as kb  # noqa: E402
from control_plane.storage_guard import wd_temp_root  # noqa: E402
from control_plane.worktree_manager import get_git_bin  # noqa: E402


def _legacy_git_ignored_rel_paths(git_root: Path, rel_paths: list[str]) -> set[str]:
    """Exact pre-fix newline + strip() implementation for matched before/after comparison."""
    if not rel_paths:
        return set()
    try:
        proc = subprocess.run(
            [get_git_bin(), "-C", str(git_root), "check-ignore", "--stdin"],
            input="\n".join(rel_paths) + "\n",
            capture_output=True,
            text=True,
            timeout=15,
        )
        if proc.returncode in (0, 1) and proc.stdout:
            return {ln.strip() for ln in proc.stdout.splitlines() if ln.strip()}
    except Exception:
        pass
    return set()


def _percentile(values: list[float], pct: float) -> float:
    ordered = sorted(values)
    if not ordered:
        return 0.0
    idx = min(len(ordered) - 1, max(0, int(round((pct / 100.0) * (len(ordered) - 1)))))
    return ordered[idx]


def _measure_peak_bytes(fn, *args) -> int:
    tracemalloc.start()
    try:
        fn(*args)
        _, peak = tracemalloc.get_traced_memory()
        return int(peak)
    finally:
        tracemalloc.stop()


class TestKaizenGitIgnoredPaths(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(
            prefix="sf_kaizen_git_ignore_",
            dir=wd_temp_root(),
        )
        self.root = Path(self._tmp.name)
        self.xdg_dir = self.root / "xdg_empty"
        self.xdg_dir.mkdir(parents=True, exist_ok=True)
        self._env_patch = mock.patch.dict(
            os.environ,
            {
                "GIT_CONFIG_GLOBAL": "/dev/null",
                "GIT_CONFIG_NOSYSTEM": "1",
                "XDG_CONFIG_HOME": str(self.xdg_dir),
            },
            clear=False,
        )
        self._env_patch.start()
        self.git = get_git_bin()

    def tearDown(self) -> None:
        self._env_patch.stop()
        self._tmp.cleanup()

    def _init_repo(self, name: str) -> Path:
        repo = self.root / name
        repo.mkdir(parents=True, exist_ok=True)
        subprocess.run([self.git, "-C", str(repo), "init", "-q"], check=True)
        subprocess.run([self.git, "-C", str(repo), "config", "user.email", "test@example.com"], check=True)
        subprocess.run([self.git, "-C", str(repo), "config", "user.name", "Test"], check=True)
        return repo

    def _write_file(self, base: Path, rel: str, content: str = "x = 1\n") -> Path:
        fp = base / rel
        fp.parent.mkdir(parents=True, exist_ok=True)
        fp.write_text(content, encoding="utf-8")
        return fp

    def test_01_leading_space_collision_preserved(self) -> None:
        """Ignoring ` foo.py` must ignore ` foo.py` and keep `foo.py`."""
        repo = self._init_repo("leading_space")
        (repo / ".gitignore").write_text("/ foo.py\n", encoding="utf-8")
        self._write_file(repo, " foo.py")
        self._write_file(repo, "foo.py")

        ignored = kb._git_ignored_rel_paths(repo, [" foo.py", "foo.py"])
        self.assertEqual(ignored, {" foo.py"})

        sources, tests = kb._iter_project_files(repo, git_root=repo)
        src_rels = sorted(p.relative_to(repo.resolve()).as_posix() for p in sources)
        self.assertEqual(src_rels, ["foo.py"])
        self.assertEqual(tests, [])

    def test_02_special_characters_and_nested_project(self) -> None:
        """Paths with newline, tab, double quotes, Unicode, and nested project mappings are exact."""
        repo = self._init_repo("special_chars")
        (repo / ".gitignore").write_text(
            "/ foo.py\n"
            "/line1?line2.py\n"
            "/cr?name.py\n"
            "/tab\tname.py\n"
            "/quote\"name.py\n"
            "/tiếng_việt.py\n"
            "/subproj/ nested_space.py\n"
            "/subproj/nested_tiếng_việt.py\n"
            "/subproj/nested_quote\"file.py\n",
            encoding="utf-8",
        )

        ignored_root_files = [
            " foo.py",
            "line1\nline2.py",
            "cr\rname.py",
            "tab\tname.py",
            'quote"name.py',
            "tiếng_việt.py",
        ]
        kept_root_files = [
            "foo.py",
            "kept_café.py",
            "test_kept.py",
        ]
        ignored_sub_files = [
            "subproj/ nested_space.py",
            "subproj/nested_tiếng_việt.py",
            'subproj/nested_quote"file.py',
        ]
        kept_sub_files = [
            "subproj/nested_space.py",
            "subproj/kept_sub.py",
            "subproj/test_sub.py",
        ]

        all_files = ignored_root_files + kept_root_files + ignored_sub_files + kept_sub_files
        for rel in all_files:
            self._write_file(repo, rel)

        ignored = kb._git_ignored_rel_paths(repo, all_files)
        self.assertEqual(ignored, set(ignored_root_files + ignored_sub_files))

        root_sources, root_tests = kb._iter_project_files(repo, git_root=repo)
        root_src_rels = {p.relative_to(repo.resolve()).as_posix() for p in root_sources}
        root_test_rels = {p.relative_to(repo.resolve()).as_posix() for p in root_tests}
        self.assertEqual(
            root_src_rels,
            {"foo.py", "kept_café.py", "subproj/nested_space.py", "subproj/kept_sub.py"},
        )
        self.assertEqual(root_test_rels, {"test_kept.py", "subproj/test_sub.py"})

        sub = repo / "subproj"
        sub_sources, sub_tests = kb._iter_project_files(sub, git_root=repo)
        sub_src_rels = {p.relative_to(sub.resolve()).as_posix() for p in sub_sources}
        sub_test_rels = {p.relative_to(sub.resolve()).as_posix() for p in sub_tests}
        self.assertEqual(sub_src_rels, {"nested_space.py", "kept_sub.py"})
        self.assertEqual(sub_test_rels, {"test_sub.py"})

    def test_03_tracked_file_matching_gitignore_kept(self) -> None:
        """Tracked files matching `.gitignore` keep default Git semantics (not ignored)."""
        repo = self._init_repo("tracked_semantics")
        (repo / ".gitignore").write_text("/tracked_ign.py\n/untracked_ign.py\n", encoding="utf-8")
        self._write_file(repo, "tracked_ign.py")
        self._write_file(repo, "untracked_ign.py")
        self._write_file(repo, "normal.py")

        subprocess.run([self.git, "-C", str(repo), "add", "-f", "tracked_ign.py"], check=True)
        subprocess.run([self.git, "-C", str(repo), "commit", "-q", "-m", "track ignored file"], check=True)

        ignored = kb._git_ignored_rel_paths(repo, ["tracked_ign.py", "untracked_ign.py", "normal.py"])
        self.assertEqual(ignored, {"untracked_ign.py"})

        sources, _ = kb._iter_project_files(repo, git_root=repo)
        src_rels = {p.relative_to(repo.resolve()).as_posix() for p in sources}
        self.assertEqual(src_rels, {"tracked_ign.py", "normal.py"})

    def test_04_empty_batch_subprocess_policy_and_error_handling(self) -> None:
        """Verify empty input skips subprocess, non-empty runs once with -z/timeout=15, and errors return set()."""
        repo = self._init_repo("policy_and_errors")
        (repo / ".gitignore").write_text("/ignored.py\n", encoding="utf-8")
        self._write_file(repo, "ignored.py")
        self._write_file(repo, "kept.py")

        real_run = subprocess.run

        with mock.patch.object(kb.subprocess, "run", wraps=real_run) as spy_empty:
            self.assertEqual(kb._git_ignored_rel_paths(repo, []), set())
            self.assertEqual(spy_empty.call_count, 0)

        with mock.patch.object(kb.subprocess, "run", wraps=real_run) as spy_batch:
            res = kb._git_ignored_rel_paths(repo, ["ignored.py", "kept.py"])
            self.assertEqual(res, {"ignored.py"})
            self.assertEqual(spy_batch.call_count, 1)
            cmd = spy_batch.call_args.args[0]
            kwargs = spy_batch.call_args.kwargs
            self.assertIn("check-ignore", cmd)
            self.assertIn("--stdin", cmd)
            self.assertIn("-z", cmd)
            self.assertNotIn("--no-index", cmd)
            self.assertEqual(kwargs.get("timeout"), 15)
            self.assertIsInstance(kwargs.get("input"), bytes)

        # Return code 1 (none ignored) -> empty set
        self.assertEqual(kb._git_ignored_rel_paths(repo, ["kept.py"]), set())

        # Non-git dir (git rc=128) -> empty set
        non_git = self.root / "not_a_git_repo"
        non_git.mkdir(parents=True, exist_ok=True)
        self.assertEqual(kb._git_ignored_rel_paths(non_git, ["kept.py"]), set())

        # Mocked rc=128 with stdout -> empty set
        fake_128 = subprocess.CompletedProcess(args=["git"], returncode=128, stdout=b"ignored.py\x00", stderr=b"fatal")
        with mock.patch.object(kb.subprocess, "run", return_value=fake_128):
            self.assertEqual(kb._git_ignored_rel_paths(repo, ["ignored.py"]), set())

        # TimeoutExpired -> empty set
        with mock.patch.object(
            kb.subprocess,
            "run",
            side_effect=subprocess.TimeoutExpired(cmd=["git"], timeout=15),
        ):
            self.assertEqual(kb._git_ignored_rel_paths(repo, ["ignored.py"]), set())

        # OSError -> empty set
        with mock.patch.object(kb.subprocess, "run", side_effect=OSError("git missing")):
            self.assertEqual(kb._git_ignored_rel_paths(repo, ["ignored.py"]), set())

    def test_05_typical_parity_and_matched_benchmark(self) -> None:
        """Compare legacy vs NUL protocol on identical typical repo and emit KAIZEN_METRICS."""
        repo = self._init_repo("typical_bench")
        (repo / ".gitignore").write_text("generated/*.py\n*.tmp.py\n", encoding="utf-8")

        rel_paths: list[str] = []
        expected_sources: set[str] = set()
        expected_tests: set[str] = set()
        expected_ignored: set[str] = set()

        for i in range(60):
            rel = f"src/mod_{i:02d}.py"
            self._write_file(repo, rel)
            rel_paths.append(rel)
            expected_sources.add(rel)

        for i in range(15):
            rel = f"tests/test_mod_{i:02d}.py"
            self._write_file(repo, rel)
            rel_paths.append(rel)
            expected_tests.add(rel)

        for i in range(25):
            rel = f"generated/gen_{i:02d}.py"
            self._write_file(repo, rel)
            rel_paths.append(rel)
            expected_ignored.add(rel)

        # Output parity on typical fixture
        legacy_ign = _legacy_git_ignored_rel_paths(repo, rel_paths)
        cand_ign = kb._git_ignored_rel_paths(repo, rel_paths)
        self.assertEqual(cand_ign, expected_ignored)
        self.assertEqual(cand_ign, legacy_ign)

        cand_src, cand_tst = kb._iter_project_files(repo, git_root=repo)
        cand_src_rels = {p.relative_to(repo.resolve()).as_posix() for p in cand_src}
        cand_tst_rels = {p.relative_to(repo.resolve()).as_posix() for p in cand_tst}
        self.assertEqual(cand_src_rels, expected_sources)
        self.assertEqual(cand_tst_rels, expected_tests)

        # Verify subprocess count parity (1 call per batch)
        real_run = subprocess.run
        with mock.patch.object(kb.subprocess, "run", wraps=real_run) as spy_cand:
            kb._git_ignored_rel_paths(repo, rel_paths)
            cand_sub_calls = spy_cand.call_count
        self.assertEqual(cand_sub_calls, 1)

        # Warmup both implementations
        for _ in range(3):
            _legacy_git_ignored_rel_paths(repo, rel_paths)
            kb._git_ignored_rel_paths(repo, rel_paths)

        # Interleaved matched benchmark (25 iterations each)
        legacy_ms: list[float] = []
        cand_ms: list[float] = []
        for idx in range(25):
            if idx % 2 == 0:
                t0 = time.perf_counter_ns()
                out_l = _legacy_git_ignored_rel_paths(repo, rel_paths)
                legacy_ms.append((time.perf_counter_ns() - t0) / 1e6)

                t1 = time.perf_counter_ns()
                out_c = kb._git_ignored_rel_paths(repo, rel_paths)
                cand_ms.append((time.perf_counter_ns() - t1) / 1e6)
            else:
                t1 = time.perf_counter_ns()
                out_c = kb._git_ignored_rel_paths(repo, rel_paths)
                cand_ms.append((time.perf_counter_ns() - t1) / 1e6)

                t0 = time.perf_counter_ns()
                out_l = _legacy_git_ignored_rel_paths(repo, rel_paths)
                legacy_ms.append((time.perf_counter_ns() - t0) / 1e6)
            self.assertEqual(out_c, out_l)

        legacy_peak_bytes = _measure_peak_bytes(_legacy_git_ignored_rel_paths, repo, rel_paths)
        cand_peak_bytes = _measure_peak_bytes(kb._git_ignored_rel_paths, repo, rel_paths)

        legacy_med = statistics.median(legacy_ms)
        cand_med = statistics.median(cand_ms)
        legacy_p95 = _percentile(legacy_ms, 95.0)
        cand_p95 = _percentile(cand_ms, 95.0)
        delta_pct = ((legacy_med - cand_med) / legacy_med * 100.0) if legacy_med > 0 else 0.0

        metrics = {
            "typical.equal": cand_ign == legacy_ign and cand_src_rels == expected_sources and cand_tst_rels == expected_tests,
            "typical.batch_size": len(rel_paths),
            "typical.sub_calls": cand_sub_calls,
            "typical.legacy_med_ms": round(legacy_med, 3),
            "typical.cand_med_ms": round(cand_med, 3),
            "typical.legacy_p95_ms": round(legacy_p95, 3),
            "typical.cand_p95_ms": round(cand_p95, 3),
            "typical.time_gain_pct": round(delta_pct, 2),
            "typical.legacy_peak_bytes": legacy_peak_bytes,
            "typical.cand_peak_bytes": cand_peak_bytes,
        }
        print("KAIZEN_METRICS " + json.dumps(metrics, sort_keys=True))


if __name__ == "__main__":
    unittest.main()
