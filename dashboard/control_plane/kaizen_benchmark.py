"""Phase 10A Zero-Token 3D Benchmark Engine & Static Opportunity Scanner (Space · Time · Energy).

Measures every SoftwareFactory project deterministically using ONLY Python 3 stdlib
(zero LLM tokens consumed for observation, telemetry, and opportunity discovery):

  1. Space (Trục 1 — Dung lượng):
     - Source files count, total lines, effective LOC, oversized files (>350 LOC)
     - 6-line normalized duplicate code cluster estimation
     - Unreferenced export candidates (TS/JS/Python)
     - Declared dependencies & unused dependency candidates
     - Built asset footprint (`.next/static`, `dist/`, `build/static` JS & CSS KB)

  2. Time (Trục 2 — Thời gian & Tốc độ):
     - Fast symbol-index generation (`project-os/symbol-index.json`) & indexing ms
     - Static performance hotspot scanner (sync I/O in routes, sequential await loops,
       `SELECT *`, eager heavy chart/editor imports, uncached GET routes)
     - Real wall-clock `typecheck_ms`, `test_ms`, `lint_ms`, optional `build_ms`
     - Optional HTTP median TTFB / P95 latency probe against local or live URL

  3. Energy (Trục 3 — Năng lượng, Token & Chất lượng):
     - ContextCompiler token footprint estimate (`context_tokens_est`)
     - Lint error count, type error count, test passed/failed counts
     - Test-to-source file ratio, oversized-module LLM context drag
     - Historical `cache_hit_rate`, `first_pass_rate`, and `tokens_per_improvement` from `factory.db`
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import statistics
import subprocess
import sys
import time
import urllib.error
import urllib.request
from collections import defaultdict
from pathlib import Path
from typing import Any

from .context_compiler import ContextCompiler, estimate_tokens
from .contracts import utc_now_iso
from .storage_guard import wd_temp_root
from .kaizen_pareto import comparable_duplicate_baseline
from .path_policy import is_sensitive_path, is_test_or_verification_path
from .worktree_manager import get_git_bin, resolve_git_root, run_git

_SOURCE_EXTS = frozenset({
    ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs",
    ".py", ".css", ".scss", ".html", ".astro", ".vue", ".svelte",
})
_CODE_EXTS = frozenset({".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".py"})
_JS_TS_EXTS = frozenset({".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs"})

_SKIP_DIRS = frozenset({
    ".git", "node_modules", ".next", ".turbo", ".plasmo", ".tmp", "dist", "build", "coverage",
    "__pycache__", ".venv", "venv", ".mission-artifacts", "project-os",
    "data", "public", ".cache", ".pytest_cache", ".mypy_cache", ".ruff_cache",
    ".idea", ".vscode", ".worktrees", "out", "Backups", "chrome-profiles", "credentials",
    "referral", "referrals", "referral-source-code",
})

_FACTORY_TOP_SKIP_DIRS = frozenset({
    "projects", "archive", "releases", "assessments", "sandbox", "public", "Backups",
})

_FACTORY_REL_SKIP_PREFIXES = (
    "dashboard/data/",
    "shared/chrome-profiles/",
    "shared/credentials/",
    "shared/resource-registry/evaluations/",
)

# Framework-reserved export names that are invoked implicitly by Next.js / bundlers
_FRAMEWORK_EXPORTS = frozenset({
    "default", "GET", "POST", "PUT", "DELETE", "PATCH", "HEAD", "OPTIONS",
    "metadata", "generateMetadata", "viewport", "generateViewport",
    "dynamic", "revalidate", "runtime", "preferredRegion", "maxDuration",
    "fetchCache", "dynamicParams", "generateStaticParams", "config",
    "middleware", "register", "onRequestError", "instrumentation",
    "reportWebVitals", "getServerSideProps", "getStaticProps", "getStaticPaths",
})

_TS_EXPORT_RE = re.compile(
    r"^\s*export\s+(?:declare\s+)?(?:async\s+)?(?:function|const|let|var|class|interface|type|enum)\s+([A-Za-z_][A-Za-z0-9_]*)\b"
)
_PY_DEF_RE = re.compile(r"^(?:async\s+)?(?:def|class)\s+([A-Za-z_][A-Za-z0-9_]*)\b")
_IMPORT_LINE_RE = re.compile(r"^\s*(?:import\b|from\b|export\s+\*|require\(|//|#|/\*|\*|\*/)")

_SYNC_IO_RE = re.compile(
    r"\b(?:readFileSync|writeFileSync|appendFileSync|readdirSync|statSync|existsSync|execSync|execFileSync|spawnSync)\s*\("
)
_SELECT_STAR_RE = re.compile(r"\bSELECT\s+\*\s+FROM\b", re.IGNORECASE)
_HEAVY_LIB_IMPORT_RE = re.compile(
    r"""^\s*import\s+(?!type\b)[^;\n]*\bfrom\s+['"](lightweight-charts|monaco-editor|recharts|chart\.js|echarts|three|xlsx|pdfjs-dist|lodash)['"]""",
    re.MULTILINE,
)
_AWAIT_IN_LOOP_RE = re.compile(
    r"\bfor\s*\([^)\n]{1,120}\)\s*\{[^}]{0,320}\bawait\b",
    re.DOTALL,
)

# Standard Node (TAP `#` or spec `ℹ`) / Python test output parsers
_TAP_TESTS_RE = re.compile(r"^(?:#|ℹ)\s+tests\s+(\d+)\s*$", re.MULTILINE)
_TAP_PASS_RE = re.compile(r"^(?:#|ℹ)\s+pass\s+(\d+)\s*$", re.MULTILINE)
_TAP_FAIL_RE = re.compile(r"^(?:#|ℹ)\s+fail\s+(\d+)\s*$", re.MULTILINE)
_TAP_SUMMARY_LINE_RE = re.compile(r"^(?:#|ℹ)\s+(tests|pass|fail|cancelled)\s+(\d+)\s*$")
_PY_RAN_RE = re.compile(r"Ran\s+(\d+)\s+tests?\s+in\s+", re.IGNORECASE)
_PY_RAN_LINE_RE = re.compile(r"^Ran\s+(\d+)\s+tests?\s+in\s+", re.IGNORECASE)
_PY_STATUS_LINE_RE = re.compile(r"^(OK|FAILED)(?:\s*\(([^)]*)\))?\s*$")
_PY_FAIL_ERR_RE = re.compile(r"(?:failures|errors)=(\d+)", re.IGNORECASE)
_PYTEST_PASS_RE = re.compile(r"(\d+)\s+passed", re.IGNORECASE)
_PYTEST_FAIL_RE = re.compile(r"(\d+)\s+(?:failed|errors?)", re.IGNORECASE)
_PYTEST_TOKEN_SRC = (
    r"\d+\s+(?:passed|failed|errors?|skipped|deselected|xfailed|xpassed|warnings?|reruns?)"
    r"(?:\s+during\s+collection)?"
)
_PYTEST_SUMMARY_LINE_RE = re.compile(
    rf"^[=\-\!\s]*(?:Interrupted:\s*)?(?P<body>{_PYTEST_TOKEN_SRC}(?:\s*,\s*{_PYTEST_TOKEN_SRC})*)"
    r"(?:\s+in\s+\d+(?:\.\d+)?(?:\s*(?:ms|s|sec|secs|seconds?))?(?:\s*\([^)]*\))?)?[\s=\-\!\.]*$",
    re.IGNORECASE,
)
_PYTEST_TOKEN_RE = re.compile(r"\b(\d+)\s+(passed|failed|errors?)\b", re.IGNORECASE)
_PYTEST_NO_TESTS_RE = re.compile(r"\b(?:no\s+tests\s+ran|collected\s+0\s+items)\b", re.IGNORECASE)
_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_VITEST_TOKEN_SRC = r"\d+\s+(?:passed|failed|errors?|skipped|todo|cancelled)"
_VITEST_SUMMARY_LINE_RE = re.compile(
    rf"^\s*Tests\s+(?P<body>{_VITEST_TOKEN_SRC}(?:\s*\|\s*{_VITEST_TOKEN_SRC})*)(?:\s*\(\d+\))?\s*$",
    re.IGNORECASE,
)
_VITEST_TOKEN_RE = re.compile(r"\b(\d+)\s+(passed|failed|errors?|cancelled)\b", re.IGNORECASE)
_VITEST_ERRORS_LINE_RE = re.compile(r"^\s*Errors\s+(\d+)\s+errors?\s*$", re.IGNORECASE)
_TSC_ERR_RE = re.compile(r"error\s+TS\d+:")
_ESLINT_SUMMARY_RE = re.compile(r"\(\s*(\d+)\s+errors?\s*,\s*\d+\s+warnings?\s*\)", re.IGNORECASE)
_ESLINT_ERR_RE = re.compile(r"(?<![:\w])(\d+)\s+errors?\b(?!\s*:)", re.IGNORECASE)
_ESLINT_LINE_ERR_RE = re.compile(r"^\s*\d+:\d+\s+error\b", re.IGNORECASE | re.MULTILINE)

_NOOP_SEGMENT_RE = re.compile(
    r"^\s*(?:"
    r"(?:/(?:usr/)?bin/)?true"
    r"|:"
    r"|exit(?:\s+0)?"
    r"|(?:echo|printf)(?:\s+[^&;|`$<>]*)?"
    r"|node\s+(?:-e|--eval)\s+['\"]\s*(?:process\.exit\(\s*0?\s*\)\s*;?|return\s*;?)?\s*['\"]"
    r"|python3?\s+-c\s+['\"]\s*(?:pass|exit\(\s*0?\s*\)|(?:import\s+sys\s*;\s*)?sys\.exit\(\s*0?\s*\))\s*;?\s*['\"]"
    r")\s*$",
    re.IGNORECASE,
)

_INFRA_EXIT_CODES = frozenset({124, 127})


def _fingerprint(*parts: str) -> str:
    raw = "|".join(str(p or "").strip() for p in parts)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


def _wd_black_env(cwd: Path | None = None) -> dict[str, str]:
    """Build allowlisted subprocess environment strictly adhering to WD_BLACK storage & secret policy.

    When executing inside a worktree (`cwd`), isolates `SF_ROOT` so launchd's live repo
    `SF_ROOT` NEVER shadows the worktree's own `dashboard/` / `control_plane/` imports.
    """
    from .sandbox import build_allowlisted_subprocess_env

    env = build_allowlisted_subprocess_env(os.environ)
    if cwd is not None:
        try:
            rcwd = cwd.resolve()
            if (rcwd / "dashboard" / "server.py").is_file():
                env["SF_ROOT"] = str(rcwd)
            else:
                env.pop("SF_ROOT", None)
        except OSError:
            env.pop("SF_ROOT", None)
    return env


def _git_ignored_rel_paths(git_root: Path, rel_paths: list[str]) -> set[str]:
    """Return subset of `rel_paths` ignored by `.gitignore` in a single fast `git check-ignore` call."""
    if not rel_paths:
        return set()
    try:
        proc = subprocess.run(
            [get_git_bin(), "-C", str(git_root), "check-ignore", "--stdin", "-z"],
            input=b"\x00".join(os.fsencode(p) for p in rel_paths) + b"\x00",
            capture_output=True,
            timeout=15,
        )
        if proc.returncode in (0, 1) and proc.stdout:
            return {os.fsdecode(raw) for raw in proc.stdout.split(b"\x00") if raw}
    except Exception:
        pass
    return set()


def _iter_project_files(
    project_dir: Path,
    *,
    project_slug: str = "",
    git_root: Path | None = None,
) -> tuple[list[Path], list[Path]]:
    """Return (source_files, test_files) under project_dir, skipping build/vendor dirs, gitignored & sub-projects."""
    source_files: list[Path] = []
    test_files: list[Path] = []
    root = project_dir.resolve()
    is_factory_root = (
        str(project_slug or "").strip().lower() == "factory"
        or ((root / "factory.example.yaml").is_file() and (root / "dashboard").is_dir())
    )
    candidates: list[tuple[Path, str]] = []
    for dirpath, dirnames, filenames in os.walk(root):
        cur = Path(dirpath)
        at_root = cur == root
        dirnames[:] = sorted(
            d for d in dirnames
            if d not in _SKIP_DIRS
            and not d.startswith(".worktree")
            and not (is_factory_root and at_root and d in _FACTORY_TOP_SKIP_DIRS)
        )
        for fname in sorted(filenames):
            fp = cur / fname
            if fp.is_symlink():
                continue
            try:
                rel = fp.relative_to(root).as_posix()
            except ValueError:
                continue
            if is_factory_root and rel.startswith(_FACTORY_REL_SKIP_PREFIXES):
                continue
            if is_sensitive_path(rel):
                continue
            if fp.suffix.lower() not in _SOURCE_EXTS:
                continue
            candidates.append((fp, rel))

    ignored_rels: set[str] = set()
    if git_root is not None and candidates:
        try:
            groot = Path(git_root).resolve()
            if groot == root:
                ignored_rels = _git_ignored_rel_paths(groot, [rel for _, rel in candidates])
            else:
                rel_to_git: list[str] = []
                map_git_to_proj: dict[str, str] = {}
                for fp, rel in candidates:
                    try:
                        g_rel = fp.relative_to(groot).as_posix()
                        rel_to_git.append(g_rel)
                        map_git_to_proj[g_rel] = rel
                    except ValueError:
                        continue
                for g_ign in _git_ignored_rel_paths(groot, rel_to_git):
                    if g_ign in map_git_to_proj:
                        ignored_rels.add(map_git_to_proj[g_ign])
        except Exception:
            ignored_rels = set()

    for fp, rel in candidates:
        if rel in ignored_rels:
            continue
        if is_test_or_verification_path(rel):
            test_files.append(fp)
        else:
            source_files.append(fp)
    return source_files, test_files


def _count_effective_loc(lines: list[str], suffix: str) -> int:
    in_block = False
    eff = 0
    is_py = suffix == ".py"
    for raw in lines:
        s = raw.strip()
        if not s:
            continue
        if is_py:
            if s.startswith("#"):
                continue
            eff += 1
            continue
        if in_block:
            if "*/" in s:
                in_block = False
            continue
        if s.startswith("/*"):
            if "*/" not in s:
                in_block = True
            continue
        if s.startswith("//") or s.startswith("*"):
            continue
        eff += 1
    return eff


def _normalize_dup_line(line: str) -> str:
    s = re.sub(r"\s+", " ", line.strip())
    if len(s) < 14:
        return ""
    if _IMPORT_LINE_RE.match(s):
        return ""
    if s in ("{", "}", "});", "];", ");", "return null;", "return;", "break;", "continue;"):
        return ""
    return s


def _measure_built_bundles(project_dir: Path) -> dict[str, float]:
    """Measure compiled JS/CSS bundle sizes from `.next/static`, `dist/`, or `build/static` if present."""
    candidates = [
        project_dir / ".next" / "static",
        project_dir / "dist" / "assets",
        project_dir / "dist",
        project_dir / "build" / "static",
    ]
    js_bytes = 0
    css_bytes = 0
    other_bytes = 0
    bundle_root_found = ""
    for cand in candidates:
        if not cand.is_dir():
            continue
        bundle_root_found = cand.relative_to(project_dir).as_posix()
        for dp, dns, fns in os.walk(cand):
            dns[:] = [d for d in dns if d not in ("node_modules", ".git")]
            for fn in fns:
                fp = Path(dp) / fn
                if fp.is_symlink():
                    continue
                try:
                    sz = fp.stat().st_size
                except OSError:
                    continue
                ext = fp.suffix.lower()
                if ext in (".js", ".mjs", ".cjs"):
                    js_bytes += sz
                elif ext == ".css":
                    css_bytes += sz
                elif ext in (".woff", ".woff2", ".svg", ".wasm"):
                    other_bytes += sz
        break
    total = js_bytes + css_bytes + other_bytes
    return {
        "bundle_root": bundle_root_found,
        "bundle_size_kb": round(total / 1024.0, 2),
        "client_js_kb": round(js_bytes / 1024.0, 2),
        "css_kb": round(css_bytes / 1024.0, 2),
    }


def _scan_dependencies(project_dir: Path, all_code_blob: str) -> dict[str, Any]:
    """Count declared dependencies and flag obvious unused runtime deps."""
    pkg_path = project_dir / "package.json"
    deps: dict[str, str] = {}
    dev_deps: dict[str, str] = {}
    if pkg_path.is_file():
        try:
            data = json.loads(pkg_path.read_text(encoding="utf-8", errors="replace"))
            if isinstance(data.get("dependencies"), dict):
                deps = {str(k): str(v) for k, v in data["dependencies"].items()}
            if isinstance(data.get("devDependencies"), dict):
                dev_deps = {str(k): str(v) for k, v in data["devDependencies"].items()}
        except (OSError, json.JSONDecodeError):
            pass

    implicit_runtime = frozenset({"react", "react-dom", "next", "tailwindcss", "postcss", "autoprefixer"})
    unused_deps: list[str] = []
    for name in sorted(deps.keys()):
        if name in implicit_runtime:
            continue
        if name not in all_code_blob:
            unused_deps.append(name)

    return {
        "dependency_count": len(deps),
        "dev_dependency_count": len(dev_deps),
        "unused_dependency_candidates": unused_deps,
    }


def _bounded_stdio(stdout: str | None, stderr: str | None, *, max_chars: int = 4000) -> str:
    """Combine stdout and stderr tails within `max_chars` without letting verbose stderr evict stdout summaries."""
    out_s = (stdout or "").strip()
    err_s = (stderr or "").strip()
    if out_s and err_s:
        if len(out_s) + 1 + len(err_s) <= max_chars:
            return f"{out_s}\n{err_s}"
        half = max(1, (max_chars - 1) // 2)
        out_budget = half + max(0, half - len(err_s))
        err_budget = half + max(0, half - len(out_s))
        return f"{out_s[-out_budget:]}\n{err_s[-err_budget:]}"
    return (out_s or err_s)[-max_chars:]


def _is_noop_test_command(cmd: str) -> bool:
    """Return True if a shell command/script is empty or a trivial no-op that cannot execute real tests."""
    s = str(cmd or "").strip()
    if not s:
        return True
    if _NOOP_SEGMENT_RE.match(s):
        return True
    if "||" in s or "|" in s or "`" in s or "$(" in s:
        return False
    parts = [p.strip() for p in re.split(r"&&|;", s)]
    non_empty = [p for p in parts if p]
    return (not non_empty) or all(bool(_NOOP_SEGMENT_RE.match(p)) for p in non_empty)


def _parse_tap_counts(lines: list[str]) -> tuple[int, int, int] | None:
    blocks: list[dict[str, int]] = []
    cur: dict[str, int] = {}
    last_idx = -1
    for idx, line in enumerate(lines):
        m = _TAP_SUMMARY_LINE_RE.match(line)
        if not m:
            continue
        key = m.group(1)
        val = int(m.group(2))
        if cur and (key == "tests" or key in cur):
            blocks.append(cur)
            cur = {}
        cur[key] = val
        last_idx = idx
    if cur:
        blocks.append(cur)
    blocks = [b for b in blocks if any(k in b for k in ("pass", "fail", "cancelled"))]
    if not blocks:
        return None
    passed = 0
    for b in reversed(blocks):
        if "pass" in b:
            passed = b["pass"]
            break
    failed = max(b.get("fail", 0) + b.get("cancelled", 0) for b in blocks)
    return passed, failed, last_idx


def _parse_unittest_counts(lines: list[str]) -> tuple[int, int, int, int] | None:
    blocks: list[tuple[int, int, int]] = []
    n_lines = len(lines)
    for idx, line in enumerate(lines):
        m_ran = _PY_RAN_LINE_RE.match(line)
        if not m_ran:
            continue
        ran = int(m_ran.group(1))
        end_idx = idx
        block_failed = 0
        for j in range(idx + 1, min(n_lines, idx + 4)):
            s = lines[j].strip()
            if not s:
                continue
            m_st = _PY_STATUS_LINE_RE.match(s)
            if m_st:
                end_idx = j
                if m_st.group(1) == "FAILED":
                    parsed_fail = 0
                    for part in (m_st.group(2) or "").split(","):
                        if "=" not in part:
                            continue
                        k_raw, v_raw = part.split("=", 1)
                        k_norm = " ".join(k_raw.strip().lower().split())
                        if k_norm in ("failures", "errors", "unexpected successes"):
                            v_txt = v_raw.strip()
                            if v_txt.isdigit():
                                parsed_fail += int(v_txt)
                    block_failed = max(1, parsed_fail)
            break
        blocks.append((ran, block_failed, end_idx))
    if not blocks:
        return None
    last_ran, _, last_idx = blocks[-1]
    failed = max(b[1] for b in blocks)
    passed = max(0, last_ran - failed)
    return passed, failed, last_idx, last_ran


def _parse_vitest_counts(lines: list[str]) -> tuple[int, int, int] | None:
    blocks: list[tuple[int, int, int]] = []
    n_lines = len(lines)
    for idx, line in enumerate(lines):
        m = _VITEST_SUMMARY_LINE_RE.match(line)
        if not m:
            continue
        passed = 0
        failed = 0
        has_count = False
        for num_s, kind in _VITEST_TOKEN_RE.findall(m.group("body")):
            has_count = True
            if kind.lower() == "passed":
                passed += int(num_s)
            else:
                failed += int(num_s)
        end_idx = idx
        for j in range(idx + 1, min(n_lines, idx + 3)):
            s = lines[j].strip()
            if not s:
                continue
            m_err = _VITEST_ERRORS_LINE_RE.match(s)
            if m_err:
                failed += int(m_err.group(1))
                has_count = True
                end_idx = j
            break
        if has_count:
            blocks.append((passed, failed, end_idx))
    if not blocks:
        return None
    return max(blocks, key=lambda b: (b[1], b[2]))


def _parse_pytest_counts(lines: list[str]) -> tuple[int, int, int] | None:
    blocks: list[dict[str, int]] = []
    cur: dict[str, int] = {}
    last_idx = -1
    for idx, raw_line in enumerate(lines):
        line = raw_line.strip()
        if not line:
            continue
        m = _PYTEST_SUMMARY_LINE_RE.match(line)
        if not m:
            if cur:
                blocks.append(cur)
                cur = {}
            continue
        tokens = _PYTEST_TOKEN_RE.findall(m.group("body"))
        if not tokens:
            if cur:
                blocks.append(cur)
                cur = {}
            continue
        line_counts: dict[str, int] = {}
        for num_s, kind in tokens:
            k = "error" if kind.lower().startswith("error") else kind.lower()
            line_counts[k] = line_counts.get(k, 0) + int(num_s)
        if cur and any(k in cur for k in line_counts):
            blocks.append(cur)
            cur = line_counts
        else:
            cur.update(line_counts)
        last_idx = idx
    if cur:
        blocks.append(cur)
    if not blocks:
        return None
    passed = blocks[-1].get("passed", 0)
    failed = max(b.get("failed", 0) + b.get("error", 0) for b in blocks)
    return passed, failed, last_idx


def _parse_test_counts(output: str, returncode: int) -> tuple[int, int]:
    """Extract (passed, failed) test counts from Node TAP, Vitest, Pytest, or Python unittest output."""
    text = output or ""
    if "\x1b" in text:
        text = _ANSI_ESCAPE_RE.sub("", text)
    lines = text.splitlines()
    low = text.lower()
    candidates: list[tuple[int, int, int, int, str]] = []
    if "#" in text or "ℹ" in text:
        tap_res = _parse_tap_counts(lines)
        if tap_res is not None:
            candidates.append((tap_res[2], tap_res[0], tap_res[1], 0, "tap"))
    if "ran " in low:
        ut_res = _parse_unittest_counts(lines)
        if ut_res is not None:
            candidates.append((ut_res[2], ut_res[0], ut_res[1], ut_res[3], "unittest"))
    if "tests" in low and ("passed" in low or "failed" in low or "error" in low or "cancelled" in low):
        vt_res = _parse_vitest_counts(lines)
        if vt_res is not None:
            candidates.append((vt_res[2], vt_res[0], vt_res[1], 0, "vitest"))
    if "passed" in low or "failed" in low or "error" in low:
        pt_res = _parse_pytest_counts(lines)
        if pt_res is not None:
            candidates.append((pt_res[2], pt_res[0], pt_res[1], 0, "pytest"))

    if candidates:
        _, passed, failed, ran, fmt = max(candidates, key=lambda c: (c[2], c[0]))
        if returncode in (124, 127):
            return 0, max(failed, 1)
        if failed == 0 and returncode != 0:
            if fmt == "unittest":
                failed = max(1, ran)
                passed = max(0, ran - failed)
            else:
                failed = 1
        return passed, failed

    if _PYTEST_NO_TESTS_RE.search(text):
        return (0, 0) if returncode == 0 else (0, 1)

    return (1, 0) if returncode == 0 else (0, 1)


_ALLOWED_VERIFY_BINARIES: frozenset[str] = frozenset({
    "python", "python3", "pytest", "ruff", "mypy", "flake8",
    "node", "npm", "pnpm", "npx", "yarn", "bun", "tsc", "eslint", "vitest", "jest",
    "go", "cargo", "swift", "xcodebuild", "bash", "sh",
})
_UNSAFE_SHELL_METACHAR_RE = re.compile(r"(?:[;|\n\r<>`]|(?:\$\()|(?:\|\|)|(?:^|\s)&(?:\s|$))")


def _parse_safe_verify_steps(cmd: list[str] | str) -> tuple[list[list[str]], str]:
    """Parse a verify command (including safe `&&` chains) into allowlisted argv steps without `shell=True`."""
    import shlex

    if isinstance(cmd, (list, tuple)):
        argv = [str(p) for p in cmd if p is not None and str(p) != ""]
        if not argv:
            return [], "Empty command"
        exe = Path(argv[0]).name.lower()
        if exe not in _ALLOWED_VERIFY_BINARIES and not exe.startswith("python3."):
            return [], f"Disallowed verification executable: {argv[0]}"
        return [argv], ""

    raw = str(cmd or "").strip()
    if not raw:
        return [], "Empty command"
    if _UNSAFE_SHELL_METACHAR_RE.search(raw):
        return [], "Unsafe shell metacharacters rejected in verification command (use explicit commands or `&&` only)"
    segments = [seg.strip() for seg in raw.split("&&") if seg.strip()]
    if not segments:
        return [], "Empty command"
    steps: list[list[str]] = []
    for seg in segments:
        try:
            argv = shlex.split(seg)
        except ValueError as exc:
            return [], f"Invalid command syntax: {exc}"
        if not argv:
            continue
        exe = Path(argv[0]).name.lower()
        if exe in ("bash", "sh") and "-n" not in argv:
            return [], f"Shell execution `{argv[0]}` is restricted to syntax checks (`-n`)"
        if exe not in _ALLOWED_VERIFY_BINARIES and not exe.startswith("python3."):
            return [], f"Disallowed verification executable: {argv[0]}"
        steps.append(argv)
    return steps, ""


def _run_timed_cmd(
    cmd: list[str] | str,
    cwd: Path,
    *,
    timeout: int = 120,
    shell: bool = False,
    external_sandbox: bool = False,
) -> dict[str, Any]:
    """Execute benchmark/verify command strictly with `shell=False` inside Seatbelt sandbox (fail-closed)."""
    import tempfile as _tempfile
    from .sandbox import SandboxGateError, run_in_external_verifier_sandbox, wrap_cmd_in_seatbelt

    t0 = time.monotonic()
    steps, parse_err = _parse_safe_verify_steps(cmd)
    if parse_err or not steps:
        return {
            "ok": False,
            "returncode": 126,
            "infra_error": True,
            "elapsed_ms": round((time.monotonic() - t0) * 1000.0, 1),
            "output": parse_err or "Empty command",
        }

    env = _wd_black_env(cwd=cwd)
    sb_base = wd_temp_root()
    outputs: list[str] = []
    deadline = t0 + max(1, int(timeout))
    try:
        with _tempfile.TemporaryDirectory(dir=sb_base, prefix="sf_kb_sb_") as sb_dir:
            # Never read personal Git configuration or create caches in the host home.
            env.update(
                TMPDIR=sb_dir, XDG_CONFIG_HOME=sb_dir, GIT_CONFIG_GLOBAL="/dev/null",
                GIT_CONFIG_NOSYSTEM="1", PYTHONDONTWRITEBYTECODE="1",
            )
            for argv in steps:
                remaining = max(1.0, deadline - time.monotonic())
                if external_sandbox:
                    ext_res = run_in_external_verifier_sandbox(
                        argv,
                        cwd=cwd,
                        scratch_dir=sb_dir,
                        timeout_seconds=remaining,
                        disable_git_dir=True,
                    )
                    step_out = _bounded_stdio(ext_res.get("stdout"), ext_res.get("stderr"), max_chars=4000)
                    if step_out:
                        outputs.append(step_out)
                    if ext_res.get("timed_out"):
                        return {
                            "ok": False,
                            "returncode": 124,
                            "infra_error": True,
                            "elapsed_ms": round((time.monotonic() - t0) * 1000.0, 1),
                            "output": f"Timed out after {timeout}s",
                        }
                    rc = int(ext_res.get("returncode") or 0)
                    if rc != 0:
                        return {
                            "ok": False,
                            "returncode": rc,
                            "infra_error": rc in _INFRA_EXIT_CODES,
                            "elapsed_ms": round((time.monotonic() - t0) * 1000.0, 1),
                            "output": "\n".join(outputs)[-4000:],
                        }
                    continue
                wrapped, _ = wrap_cmd_in_seatbelt(
                    argv,
                    execution_cwd=cwd,
                    scratch_dir=sb_dir,
                    adapter_id="custom_cli",
                    readonly_workspace=False,
                    network_policy="deny_all",
                )
                proc = subprocess.run(
                    wrapped,
                    cwd=str(cwd),
                    shell=False,
                    capture_output=True,
                    text=True,
                    timeout=remaining,
                    env=env,
                )
                step_out = _bounded_stdio(proc.stdout, proc.stderr, max_chars=4000)
                if step_out:
                    outputs.append(step_out)
                if proc.returncode != 0:
                    elapsed_ms = round((time.monotonic() - t0) * 1000.0, 1)
                    return {
                        "ok": False,
                        "returncode": proc.returncode,
                        "infra_error": proc.returncode in _INFRA_EXIT_CODES,
                        "elapsed_ms": elapsed_ms,
                        "output": "\n".join(outputs)[-4000:],
                    }
        elapsed_ms = round((time.monotonic() - t0) * 1000.0, 1)
        return {
            "ok": True,
            "returncode": 0,
            "infra_error": False,
            "elapsed_ms": elapsed_ms,
            "output": "\n".join(outputs)[-4000:],
        }
    except SandboxGateError as exc:
        elapsed_ms = round((time.monotonic() - t0) * 1000.0, 1)
        return {
            "ok": False,
            "returncode": 126,
            "infra_error": True,
            "elapsed_ms": elapsed_ms,
            "output": f"Benchmark blocked (sandbox unavailable): {exc}",
        }
    except subprocess.TimeoutExpired:
        elapsed_ms = round((time.monotonic() - t0) * 1000.0, 1)
        return {
            "ok": False,
            "returncode": 124,
            "infra_error": True,
            "elapsed_ms": elapsed_ms,
            "output": f"Timed out after {timeout}s",
        }
    except OSError as exc:
        elapsed_ms = round((time.monotonic() - t0) * 1000.0, 1)
        return {
            "ok": False,
            "returncode": 127,
            "infra_error": True,
            "elapsed_ms": elapsed_ms,
            "output": f"Command error: {exc}",
        }


def _probe_http_latency(url: str, *, samples: int = 5, timeout: float = 4.0) -> dict[str, Any]:
    if not url or not url.startswith(("http://", "https://")):
        return {"probed": False, "http_ttfb_ms": None, "http_p95_ms": None, "status_code": None, "error": ""}
    try:
        import ssrf_policy  # type: ignore[import-not-found]
    except ImportError:  # pragma: no cover
        from .. import ssrf_policy  # type: ignore[no-redef]
    parsed = urllib.parse.urlparse(url)
    is_loopback = (parsed.hostname or "").lower() in ("127.0.0.1", "localhost", "::1")
    try:
        ssrf_policy.validate_outbound_url(
            url,
            allow_loopback=is_loopback,
            resolve_dns=True,
            block_reserved_ports=True,
        )
    except ValueError as exc:
        return {"probed": False, "http_ttfb_ms": None, "http_p95_ms": None, "status_code": None, "error": str(exc)[:200]}
    timings_ms: list[float] = []
    status_code: int | None = None
    last_err = ""
    for _ in range(max(1, min(10, samples))):
        req = urllib.request.Request(url, headers={"User-Agent": "SoftwareFactory-KaizenBench/1.0"})
        t0 = time.monotonic()
        try:
            with ssrf_policy.open_safe_url(
                req,
                timeout=timeout,
                allow_loopback=is_loopback,
                max_redirects=2,
                block_reserved_ports=True,
            ) as resp:
                resp.read(65536)
                status_code = int(getattr(resp, "status", 200))
                timings_ms.append(round((time.monotonic() - t0) * 1000.0, 2))
        except (urllib.error.URLError, ValueError, TimeoutError, OSError) as exc:
            last_err = str(exc)[:200]
            break
    if not timings_ms:
        return {"probed": False, "http_ttfb_ms": None, "http_p95_ms": None, "status_code": status_code, "error": last_err}
    srt = sorted(timings_ms)
    med = round(statistics.median(srt), 2)
    p95_idx = min(len(srt) - 1, max(0, int(round(0.95 * (len(srt) - 1)))))
    return {
        "probed": True,
        "http_ttfb_ms": med,
        "http_p95_ms": srt[p95_idx],
        "samples_ms": srt,
        "status_code": status_code,
        "error": "",
    }


def compute_3d_scores(
    metrics: dict[str, Any],
    baseline: dict[str, Any] | None = None,
    axes_weights: dict[str, float] | None = None,
) -> dict[str, float]:
    """Compute normalized Space, Time, Energy, and Composite scores (100.0 = baseline, higher = better)."""
    w = {"space": 1.0, "time": 1.0, "energy": 1.0, **(axes_weights or {})}

    def _ratio_gain(base_val: float | None, cur_val: float | None, *, lower_is_better: bool = True) -> float | None:
        if base_val is None or cur_val is None or base_val <= 0:
            return None
        if lower_is_better:
            return (base_val - cur_val) / base_val
        return (cur_val - base_val) / base_val

    if not baseline:
        # Absolute baseline starts at 100.0, penalized lightly only for active errors
        base_energy = 100.0 - min(40.0, float(metrics.get("test_failed") or 0) * 15.0 + float(metrics.get("type_errors") or 0) * 2.0 + float(metrics.get("lint_errors") or 0) * 0.5)
        space_s = 100.0
        time_s = 100.0
        energy_s = round(max(10.0, base_energy), 2)
    else:
        # Space gains (lower LOC, bundle, duplicates, dead exports, deps => higher score)
        space_components = [
            (0.45, _ratio_gain(baseline.get("effective_loc"), metrics.get("effective_loc"))),
            (0.25, _ratio_gain(baseline.get("bundle_size_kb"), metrics.get("bundle_size_kb"))),
            (0.15, _ratio_gain(comparable_duplicate_baseline(baseline, metrics), metrics.get("duplicate_lines_est"))),
            (0.10, _ratio_gain(baseline.get("dead_export_candidates"), metrics.get("dead_export_candidates"))),
            (0.05, _ratio_gain(baseline.get("dependency_count"), metrics.get("dependency_count"))),
        ]
        s_num, s_den = 0.0, 0.0
        for weight, g in space_components:
            if g is not None:
                s_num += weight * g
                s_den += weight
        space_s = round(100.0 * (1.0 + (s_num / s_den if s_den > 0 else 0.0)), 2)

        # Time gains (lower HTTP p95/ttfb, test_ms, typecheck_ms, build_ms, perf hotspots => higher score)
        time_components = [
            (0.35, _ratio_gain(baseline.get("http_p95_ms"), metrics.get("http_p95_ms"))),
            (0.20, _ratio_gain(baseline.get("http_ttfb_ms"), metrics.get("http_ttfb_ms"))),
            (0.20, _ratio_gain(baseline.get("test_ms"), metrics.get("test_ms"))),
            (0.15, _ratio_gain(baseline.get("typecheck_ms"), metrics.get("typecheck_ms"))),
            (0.10, _ratio_gain(baseline.get("perf_hotspots_count"), metrics.get("perf_hotspots_count"))),
        ]
        t_num, t_den = 0.0, 0.0
        for weight, g in time_components:
            if g is not None:
                t_num += weight * g
                t_den += weight
        time_s = round(100.0 * (1.0 + (t_num / t_den if t_den > 0 else 0.0)), 2)

        # Energy gains (lower context tokens, lint/type errors, higher cache hit & first pass)
        energy_components = [
            (0.45, _ratio_gain(baseline.get("context_tokens_est"), metrics.get("context_tokens_est"))),
            (0.25, _ratio_gain(baseline.get("lint_errors"), metrics.get("lint_errors"))),
            (0.15, _ratio_gain(baseline.get("type_errors"), metrics.get("type_errors"))),
            (0.15, _ratio_gain(baseline.get("cache_hit_rate"), metrics.get("cache_hit_rate"), lower_is_better=False)),
        ]
        e_num, e_den = 0.0, 0.0
        for weight, g in energy_components:
            if g is not None:
                e_num += weight * g
                e_den += weight
        energy_s = round(100.0 * (1.0 + (e_num / e_den if e_den > 0 else 0.0)), 2)
        if int(metrics.get("test_failed") or 0) > 0:
            energy_s = round(max(0.0, energy_s - 40.0), 2)

    w_sum = max(0.01, float(w["space"]) + float(w["time"]) + float(w["energy"]))
    comp = round(
        (space_s * float(w["space"]) + time_s * float(w["time"]) + energy_s * float(w["energy"])) / w_sum,
        2,
    )
    return {
        "space_score": space_s,
        "time_score": time_s,
        "energy_score": energy_s,
        "composite_score": comp,
    }


def run_3d_benchmark(
    project_dir: Path | str,
    *,
    project_slug: str = "",
    run_checks: bool = True,
    run_lint: bool = False,
    run_build: bool = False,
    benchmark_url: str = "",
    verify_command: str = "",
    write_symbol_index: bool = False,
    timeout_seconds: int = 120,
    db: Any = None,
    baseline_metrics: dict[str, Any] | None = None,
    axes_weights: dict[str, float] | None = None,
) -> dict[str, Any]:
    """Execute a deterministic zero-token 3D benchmark (Space · Time · Energy) on a project directory."""
    pdir = Path(project_dir).resolve()
    if not pdir.is_dir():
        raise FileNotFoundError(f"Project directory not found: {pdir}")

    slug = project_slug or pdir.name
    t_sym0 = time.monotonic()

    # Git metadata
    git_sha = ""
    branch = ""
    git_root: Path | None = None
    try:
        git_root = resolve_git_root(pdir)
    except ValueError:
        git_root = None
    if git_root is not None:
        r_sha = run_git(git_root, ["rev-parse", "HEAD"])
        if r_sha.returncode == 0:
            git_sha = r_sha.stdout.strip()
        r_br = run_git(git_root, ["rev-parse", "--abbrev-ref", "HEAD"])
        if r_br.returncode == 0:
            branch = r_br.stdout.strip()

    source_files, test_files = _iter_project_files(pdir, project_slug=slug, git_root=git_root)

    total_lines = 0
    effective_loc = 0
    file_stats: list[dict[str, Any]] = []
    symbol_index: dict[str, dict[str, Any]] = {}
    exported_symbols: list[tuple[str, str]] = []  # (rel_path, symbol_name)
    all_texts: dict[str, str] = {}
    dup_windows: dict[str, list[tuple[str, str]]] = defaultdict(list)
    dup_lines_est = 0
    perf_hotspots: list[dict[str, Any]] = []

    for fp in source_files:
        rel = fp.relative_to(pdir).as_posix()
        try:
            text = fp.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        all_texts[rel] = text
        lines = text.splitlines()
        n_lines = len(lines)
        eff = _count_effective_loc(lines, fp.suffix.lower())
        total_lines += n_lines
        effective_loc += eff
        file_stats.append({"path": rel, "effective_loc": eff, "total_lines": n_lines})

        # Extract symbols & exports for both symbol-index (Time) and dead-export scan (Space)
        syms: list[str] = []
        if fp.suffix.lower() in _JS_TS_EXTS:
            for ln in lines:
                m = _TS_EXPORT_RE.match(ln)
                if m:
                    sym = m.group(1)
                    syms.append(sym)
                    if sym not in _FRAMEWORK_EXPORTS and not rel.endswith(".d.ts"):
                        exported_symbols.append((rel, sym))
        elif fp.suffix.lower() == ".py":
            for ln in lines:
                m = _PY_DEF_RE.match(ln)
                if m:
                    sym = m.group(1)
                    syms.append(sym)
                    if not sym.startswith("_"):
                        exported_symbols.append((rel, sym))

        symbol_index[rel] = {"effective_loc": eff, "symbols": syms[:40]}

        # Duplicate 6-line normalized window hashing
        if fp.suffix.lower() in _CODE_EXTS and eff >= 6:
            norm_lines: list[tuple[int, str]] = []
            for idx, raw_ln in enumerate(lines, start=1):
                nl = _normalize_dup_line(raw_ln)
                if nl:
                    norm_lines.append((idx, nl))
            repeated_lines: set[int] = set()
            win = 6
            for i in range(0, max(0, len(norm_lines) - win + 1), 1):
                chunk = norm_lines[i : i + win]
                sig = hashlib.sha1("\n".join(x[1] for x in chunk).encode("utf-8")).hexdigest()[:16]
                # Keep the first occurrence as reference. Overlapping matches in
                # this file only count each normalized source line once.
                matches = dup_windows[sig]
                if matches:
                    repeated_lines.update(line_no for line_no, _ in chunk)
                matches.append((rel, chunk[0][1][:100]))
            dup_lines_est += len(repeated_lines)

        # Static Performance Hotspot detection (0-token)
        if fp.suffix.lower() in _CODE_EXTS:
            is_api_route = "/api/" in f"/{rel}" or rel.endswith(("route.ts", "route.js", "server.py"))
            if is_api_route and _SYNC_IO_RE.search(text):
                matches = sorted(set(_SYNC_IO_RE.findall(text)))
                perf_hotspots.append({
                    "kind": "sync_io_in_route",
                    "path": rel,
                    "detail": f"Blocking sync I/O in server route: {', '.join(m.rstrip('(') for m in matches[:4])}",
                })
            if _SELECT_STAR_RE.search(text):
                cnt = len(_SELECT_STAR_RE.findall(text))
                perf_hotspots.append({
                    "kind": "select_star_sql",
                    "path": rel,
                    "detail": f"{cnt} SELECT * query(ies) fetching unprojected columns",
                })
            is_client_static_ui = rel.startswith("dashboard/static/") or "/static/" in f"/{rel}"
            if _AWAIT_IN_LOOP_RE.search(text) and not is_client_static_ui:
                perf_hotspots.append({
                    "kind": "await_in_loop",
                    "path": rel,
                    "detail": "Sequential await inside loop (potential async waterfall; batch or Promise.all)",
                })
            m_heavy = _HEAVY_LIB_IMPORT_RE.search(text)
            if m_heavy and "next/dynamic" not in text and "React.lazy" not in text and "dynamic(" not in text:
                perf_hotspots.append({
                    "kind": "heavy_eager_import",
                    "path": rel,
                    "detail": f"Eager static import of heavy package '{m_heavy.group(1)}' without lazy/dynamic splitting",
                })
            if (rel.endswith("route.ts") or rel.endswith("route.js")) and "export async function GET" in text:
                low_text = text.lower()
                has_cache_or_wrapper = any(
                    tok in low_text
                    for tok in (
                        "cache-control",
                        "revalidate",
                        "etag",
                        "text/event-stream",
                        "jsonprivateok",
                        "jsoncached",
                        "nostore",
                        "cachecontrol",
                    )
                )
                if not has_cache_or_wrapper:
                    perf_hotspots.append({
                        "kind": "uncached_get_route",
                        "path": rel,
                        "detail": "GET API route has no Cache-Control/ETag/revalidate directive",
                    })

    # Include test files in cross-reference corpus so tested exports are NOT flagged dead
    for tfp in test_files:
        rel = tfp.relative_to(pdir).as_posix()
        try:
            all_texts[rel] = tfp.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue

    combined_corpus = "\n".join(all_texts.values())

    # Dead export scan (only when total symbols manageable; fast word-count lookup)
    word_counts: dict[str, int] = defaultdict(int)
    for tok in re.findall(r"\b[A-Za-z_][A-Za-z0-9_]{2,}\b", combined_corpus):
        word_counts[tok] += 1

    dead_exports: list[dict[str, str]] = []
    seen_dead: set[tuple[str, str]] = set()
    for rel, sym in exported_symbols:
        if len(sym) < 3:
            continue
        if word_counts.get(sym, 0) <= 1 and (rel, sym) not in seen_dead:
            seen_dead.add((rel, sym))
            dead_exports.append({"path": rel, "symbol": sym})

    # Duplicate clusters
    dup_clusters: list[dict[str, Any]] = []
    for sig, locs in dup_windows.items():
        if len(locs) >= 2:
            dup_clusters.append({
                "signature": sig,
                "occurrences": len(locs),
                "files": sorted({path for path, _ in locs})[:5],
                "sample": locs[0][1],
            })
    dup_clusters.sort(key=lambda c: c["occurrences"], reverse=True)

    symbol_index_ms = round((time.monotonic() - t_sym0) * 1000.0, 2)
    symbol_index_written = ""
    if write_symbol_index and (pdir / "project-os").is_dir():
        sym_path = pdir / "project-os" / "symbol-index.json"
        payload = {
            "version": 1,
            "generated_at": utc_now_iso(),
            "git_sha": git_sha,
            "source_files_count": len(source_files),
            "effective_loc": effective_loc,
            "files": symbol_index,
        }
        try:
            sym_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            symbol_index_written = "project-os/symbol-index.json"
        except OSError:
            pass

    bundle_info = _measure_built_bundles(pdir)
    dep_info = _scan_dependencies(pdir, combined_corpus)
    file_stats.sort(key=lambda x: x["effective_loc"], reverse=True)
    oversized_files = [f for f in file_stats if f["effective_loc"] > 350]

    # Context token estimate (Energy metric) via ContextCompiler
    compiler = ContextCompiler()
    try:
        compiled = compiler.compile_context(
            project_dir=pdir,
            project_slug=slug,
            execution_profile="review",
            token_budget=12000,
        )
        base_ctx_tokens = int(compiled.get("context_tokens_est") or compiled.get("total_tokens") or 0)
    except Exception:
        base_ctx_tokens = 0
    # Add full source token drag so shrinking bloated files directly lowers context_tokens_est!
    source_tokens_est = estimate_tokens("\n".join(all_texts.get(f["path"], "") for f in file_stats[:25]))
    context_tokens_est = base_ctx_tokens + source_tokens_est

    # Optional deterministic checks (typecheck, test, lint, build)
    typecheck_ms: float | None = None
    test_ms: float | None = None
    lint_ms: float | None = None
    build_ms: float | None = None
    type_errors = 0
    lint_errors = 0
    test_passed = 0
    test_failed = 0
    test_status = "skipped"
    test_returncode: int | None = None
    typecheck_status = "skipped"
    typecheck_returncode: int | None = None
    lint_status = "skipped"
    lint_returncode: int | None = None
    build_status = "skipped"
    build_returncode: int | None = None
    checks_detail: dict[str, Any] = {
        "test": {"ok": None, "status": "skipped", "returncode": None, "infra_error": False, "passed": 0, "failed": 0},
        "typecheck": {"ok": None, "status": "skipped", "returncode": None, "infra_error": False, "errors": 0},
        "lint": {"ok": None, "status": "skipped", "returncode": None, "infra_error": False, "errors": 0},
        "build": {"ok": None, "status": "skipped", "returncode": None, "infra_error": False},
    }
    verify_output_tail = ""
    test_output_tail = ""
    typecheck_output_tail = ""
    lint_output_tail = ""

    if run_checks:
        pkg_file = pdir / "package.json"
        pkg_scripts: dict[str, str] = {}
        pkg_parse_error = ""
        if pkg_file.is_file():
            try:
                pkg_raw = json.loads(pkg_file.read_text(encoding="utf-8", errors="replace"))
                if isinstance(pkg_raw, dict):
                    raw_scripts = pkg_raw.get("scripts")
                    if isinstance(raw_scripts, dict):
                        for k, v in raw_scripts.items():
                            if v is None:
                                continue
                            if not isinstance(v, str):
                                pkg_parse_error = f"Invalid package.json: script '{k}' must be a string"
                                break
                            stripped_script = v.strip()
                            if stripped_script:
                                pkg_scripts[str(k)] = stripped_script
                    elif raw_scripts is not None:
                        pkg_parse_error = "Invalid package.json: 'scripts' is not a JSON object"
                else:
                    pkg_parse_error = "Invalid package.json: root is not a JSON object"
            except (OSError, json.JSONDecodeError) as exc:
                pkg_parse_error = f"Invalid package.json: {exc}"

        verify_cmd = str(verify_command or "").strip()
        if verify_cmd:
            if _is_noop_test_command(verify_cmd):
                test_status = "unavailable"
                noop_msg = f"No-op verify_command rejected (no test evidence): {verify_cmd}"
                verify_output_tail = noop_msg[:2400]
                test_output_tail = noop_msg[:2400]
                checks_detail["verify_command"] = {
                    "ok": False,
                    "status": "unavailable",
                    "returncode": None,
                    "infra_error": False,
                    "elapsed_ms": 0.0,
                    "passed": 0,
                    "failed": 0,
                    "summary": noop_msg[:600],
                }
                checks_detail["test"] = {
                    "ok": False,
                    "status": "unavailable",
                    "returncode": None,
                    "infra_error": False,
                    "elapsed_ms": 0.0,
                    "passed": 0,
                    "failed": 0,
                    "via": "verify_command",
                    "summary": noop_msg[:600],
                }
            else:
                vres = _run_timed_cmd(
                    verify_cmd, pdir, timeout=timeout_seconds, shell=False,
                    external_sandbox=(project_slug != "factory"),
                )
                test_ms = vres["elapsed_ms"]
                v_output = vres["output"]
                v_clean = _ANSI_ESCAPE_RE.sub("", v_output) if "\x1b" in v_output else v_output
                tp, tf = _parse_test_counts(v_clean, vres["returncode"])
                test_passed, test_failed = tp, tf
                type_errors = len(_TSC_ERR_RE.findall(v_clean))
                del v_clean
                test_returncode = vres["returncode"]
                test_infra = bool(vres.get("infra_error")) or (test_returncode in _INFRA_EXIT_CODES)
                test_ok = test_returncode == 0 and test_failed == 0 and test_passed > 0
                if test_ok:
                    test_status = "passed"
                elif test_returncode == 0 and test_failed == 0 and test_passed == 0:
                    test_status = "unavailable"
                else:
                    test_status = "failed"
                no_tests_note = "No tests executed (0 passed, 0 failed)"
                verify_output_tail = (vres["output"][-2400:] or no_tests_note) if not test_ok else vres["output"][-600:]
                v_summary = vres["output"][-600:] or (no_tests_note if not test_ok else "")
                checks_detail["verify_command"] = {
                    "ok": test_ok,
                    "status": test_status,
                    "returncode": test_returncode,
                    "infra_error": test_infra,
                    "elapsed_ms": vres["elapsed_ms"],
                    "passed": test_passed,
                    "failed": test_failed,
                    "summary": v_summary,
                }
                checks_detail["test"] = {
                    "ok": test_ok,
                    "status": test_status,
                    "returncode": test_returncode,
                    "infra_error": test_infra,
                    "elapsed_ms": vres["elapsed_ms"],
                    "passed": test_passed,
                    "failed": test_failed,
                    "via": "verify_command",
                    **({"summary": v_summary} if not test_ok and v_summary else {}),
                }
        elif pkg_parse_error:
            test_status = "unavailable"
            typecheck_status = "unavailable"
            test_output_tail = pkg_parse_error[:2400]
            checks_detail["test"] = {
                "ok": False,
                "status": "unavailable",
                "returncode": None,
                "infra_error": False,
                "passed": 0,
                "failed": 0,
                "summary": pkg_parse_error[:600],
            }
            checks_detail["typecheck"] = {
                "ok": False,
                "status": "unavailable",
                "returncode": None,
                "infra_error": False,
                "errors": 0,
                "summary": pkg_parse_error[:600],
            }
            if run_lint:
                lint_status = "unavailable"
                checks_detail["lint"] = {
                    "ok": False,
                    "status": "unavailable",
                    "returncode": None,
                    "infra_error": False,
                    "errors": 0,
                    "summary": pkg_parse_error[:600],
                }
            if run_build:
                build_status = "unavailable"
                checks_detail["build"] = {
                    "ok": False,
                    "status": "unavailable",
                    "returncode": None,
                    "infra_error": False,
                    "summary": pkg_parse_error[:600],
                }
        else:
            if "typecheck" in pkg_scripts:
                r_tc = _run_timed_cmd(["npm", "run", "typecheck"], pdir, timeout=timeout_seconds, external_sandbox=(project_slug != "factory"))
                typecheck_ms = r_tc["elapsed_ms"]
                tc_clean = _ANSI_ESCAPE_RE.sub("", r_tc["output"])
                type_errors = len(_TSC_ERR_RE.findall(tc_clean))
                if not r_tc["ok"] and type_errors == 0:
                    type_errors = 1
                typecheck_returncode = r_tc["returncode"]
                tc_infra = bool(r_tc.get("infra_error")) or (typecheck_returncode in _INFRA_EXIT_CODES)
                tc_ok = typecheck_returncode == 0 and type_errors == 0
                typecheck_status = "passed" if tc_ok else "failed"
                if not tc_ok:
                    typecheck_output_tail = r_tc["output"][-2400:]
                checks_detail["typecheck"] = {
                    "ok": tc_ok,
                    "status": typecheck_status,
                    "returncode": typecheck_returncode,
                    "infra_error": tc_infra,
                    "elapsed_ms": r_tc["elapsed_ms"],
                    "errors": type_errors,
                    **({"summary": r_tc["output"][-600:]} if not tc_ok and r_tc["output"] else {}),
                }
            else:
                typecheck_status = "unavailable"
                checks_detail["typecheck"] = {
                    "ok": None,
                    "status": "unavailable",
                    "returncode": None,
                    "infra_error": False,
                    "errors": 0,
                }

            if "test" in pkg_scripts:
                if _is_noop_test_command(pkg_scripts["test"]):
                    test_status = "unavailable"
                    noop_msg = f"No-op package.json test script rejected (no test evidence): {pkg_scripts['test']}"
                    test_output_tail = noop_msg[:2400]
                    checks_detail["test"] = {
                        "ok": False,
                        "status": "unavailable",
                        "returncode": None,
                        "infra_error": False,
                        "passed": 0,
                        "failed": 0,
                        "summary": noop_msg[:600],
                    }
                else:
                    r_t = _run_timed_cmd(["npm", "test"], pdir, timeout=timeout_seconds, external_sandbox=(project_slug != "factory"))
                    test_ms = r_t["elapsed_ms"]
                    test_passed, test_failed = _parse_test_counts(r_t["output"], r_t["returncode"])
                    test_returncode = r_t["returncode"]
                    t_infra = bool(r_t.get("infra_error")) or (test_returncode in _INFRA_EXIT_CODES)
                    t_ok = test_returncode == 0 and test_failed == 0 and test_passed > 0
                    if t_ok:
                        test_status = "passed"
                    elif test_returncode == 0 and test_failed == 0 and test_passed == 0:
                        test_status = "unavailable"
                    else:
                        test_status = "failed"
                    no_tests_note = "No tests executed (0 passed, 0 failed)"
                    if not t_ok:
                        test_output_tail = r_t["output"][-2400:] or no_tests_note
                    t_summary = r_t["output"][-600:] or no_tests_note
                    checks_detail["test"] = {
                        "ok": t_ok,
                        "status": test_status,
                        "returncode": test_returncode,
                        "infra_error": t_infra,
                        "elapsed_ms": r_t["elapsed_ms"],
                        "passed": test_passed,
                        "failed": test_failed,
                        **({"summary": t_summary} if not t_ok else {}),
                    }
            elif test_files and any(f.suffix == ".py" for f in test_files):
                r_t = _run_timed_cmd(["python3", "-m", "unittest", "discover", "-s", "tests"], pdir, timeout=timeout_seconds, external_sandbox=(project_slug != "factory"))
                test_ms = r_t["elapsed_ms"]
                test_passed, test_failed = _parse_test_counts(r_t["output"], r_t["returncode"])
                test_returncode = r_t["returncode"]
                t_infra = bool(r_t.get("infra_error")) or (test_returncode in _INFRA_EXIT_CODES)
                t_ok = test_returncode == 0 and test_failed == 0 and test_passed > 0
                if t_ok:
                    test_status = "passed"
                elif test_returncode == 0 and test_failed == 0 and test_passed == 0:
                    test_status = "unavailable"
                else:
                    test_status = "failed"
                no_tests_note = "No tests executed (0 passed, 0 failed)"
                if not t_ok:
                    test_output_tail = r_t["output"][-2400:] or no_tests_note
                t_summary = r_t["output"][-600:] or no_tests_note
                checks_detail["test"] = {
                    "ok": t_ok,
                    "status": test_status,
                    "returncode": test_returncode,
                    "infra_error": t_infra,
                    "elapsed_ms": r_t["elapsed_ms"],
                    "passed": test_passed,
                    "failed": test_failed,
                    **({"summary": t_summary} if not t_ok else {}),
                }
            else:
                test_status = "unavailable"
                checks_detail["test"] = {
                    "ok": False,
                    "status": "unavailable",
                    "returncode": None,
                    "infra_error": False,
                    "passed": 0,
                    "failed": 0,
                    "summary": "No test runner configured (missing verify_command, package.json test script, or Python tests)",
                }

            if run_lint:
                if "lint" in pkg_scripts:
                    r_l = _run_timed_cmd(["npm", "run", "lint"], pdir, timeout=timeout_seconds, external_sandbox=(project_slug != "factory"))
                    lint_ms = r_l["elapsed_ms"]
                    lint_clean = _ANSI_ESCAPE_RE.sub("", r_l["output"])
                    le_summary = [int(x) for x in _ESLINT_SUMMARY_RE.findall(lint_clean)]
                    if le_summary:
                        lint_errors = sum(le_summary)
                    else:
                        le_counts = [int(x) for x in _ESLINT_ERR_RE.findall(lint_clean)]
                        if le_counts:
                            lint_errors = sum(le_counts)
                        else:
                            line_errs = len(_ESLINT_LINE_ERR_RE.findall(lint_clean))
                            lint_errors = line_errs if line_errs > 0 else (0 if r_l["ok"] else 1)
                    if not r_l["ok"] and lint_errors == 0:
                        lint_errors = 1
                    lint_returncode = r_l["returncode"]
                    l_infra = bool(r_l.get("infra_error")) or (lint_returncode in _INFRA_EXIT_CODES)
                    l_ok = lint_returncode == 0 and lint_errors == 0
                    lint_status = "passed" if l_ok else "failed"
                    if not l_ok:
                        lint_output_tail = r_l["output"][-2400:]
                    checks_detail["lint"] = {
                        "ok": l_ok,
                        "status": lint_status,
                        "returncode": lint_returncode,
                        "infra_error": l_infra,
                        "elapsed_ms": r_l["elapsed_ms"],
                        "errors": lint_errors,
                        **({"summary": r_l["output"][-600:]} if not l_ok and r_l["output"] else {}),
                    }
                else:
                    lint_status = "unavailable"
                    checks_detail["lint"] = {
                        "ok": None,
                        "status": "unavailable",
                        "returncode": None,
                        "infra_error": False,
                        "errors": 0,
                    }

            if run_build:
                if "build" in pkg_scripts:
                    r_b = _run_timed_cmd(["npm", "run", "build"], pdir, timeout=max(180, timeout_seconds), external_sandbox=(project_slug != "factory"))
                    build_ms = r_b["elapsed_ms"]
                    build_returncode = r_b["returncode"]
                    b_infra = bool(r_b.get("infra_error")) or (build_returncode in _INFRA_EXIT_CODES)
                    b_ok = build_returncode == 0
                    build_status = "passed" if b_ok else "failed"
                    checks_detail["build"] = {
                        "ok": b_ok,
                        "status": build_status,
                        "returncode": build_returncode,
                        "infra_error": b_infra,
                        "elapsed_ms": r_b["elapsed_ms"],
                        **({"summary": r_b["output"][-600:]} if not b_ok and r_b["output"] else {}),
                    }
                    if b_ok:
                        bundle_info = _measure_built_bundles(pdir)
                else:
                    build_status = "unavailable"
                    checks_detail["build"] = {
                        "ok": None,
                        "status": "unavailable",
                        "returncode": None,
                        "infra_error": False,
                    }

    infra_error = any(
        bool(c.get("infra_error")) or (c.get("returncode") in _INFRA_EXIT_CODES)
        for c in checks_detail.values()
        if isinstance(c, dict)
    )

    http_probe = _probe_http_latency(benchmark_url) if benchmark_url else {
        "probed": False, "http_ttfb_ms": None, "http_p95_ms": None, "status_code": None, "error": "",
    }

    # Historical Energy KPIs from ControlPlaneDB if available
    cache_hit_rate: float | None = None
    first_pass_rate: float | None = None
    tokens_per_improvement: float | None = None
    if db is not None:
        try:
            pref = db.get_project_by_slug(slug)
            if pref:
                with db.connection() as conn:
                    row = conn.execute(
                        """
                        SELECT COUNT(*) AS cnt,
                               SUM(CASE WHEN execution_status = 'succeeded' THEN 1 ELSE 0 END) AS ok_cnt,
                               COALESCE(SUM(COALESCE(input_tokens, 0)), 0) AS in_tok,
                               COALESCE(SUM(COALESCE(cached_input_tokens, 0)), 0) AS c_tok
                          FROM runs
                         WHERE project_id = ?
                        """,
                        (pref["project_id"],),
                    ).fetchone()
                    if row and int(row["cnt"] or 0) > 0:
                        first_pass_rate = round(int(row["ok_cnt"] or 0) / int(row["cnt"]), 4)
                        in_t = int(row["in_tok"] or 0)
                        c_t = int(row["c_tok"] or 0)
                        if in_t > 0:
                            cache_hit_rate = round(min(1.0, c_t / (in_t + c_t if c_t > in_t else in_t)), 4)
                    krow = conn.execute(
                        """
                        SELECT COUNT(*) AS merged_cnt, COALESCE(SUM(tokens_used), 0) AS tok_sum
                          FROM kaizen_cycles
                         WHERE project_slug = ? AND status = 'merged'
                        """,
                        (slug,),
                    ).fetchone()
                    if krow and int(krow["merged_cnt"] or 0) > 0:
                        tokens_per_improvement = round(int(krow["tok_sum"] or 0) / int(krow["merged_cnt"]), 1)
        except Exception:
            pass

    flat_metrics: dict[str, Any] = {
        "project_slug": slug,
        "git_sha": git_sha,
        "branch": branch,
        "measured_at": utc_now_iso(),
        # Space
        "source_files_count": len(source_files),
        "total_lines": total_lines,
        "effective_loc": effective_loc,
        "duplicate_lines_est": dup_lines_est,
        "duplicate_lines_version": 2,
        "dead_export_candidates": len(dead_exports),
        "dependency_count": dep_info["dependency_count"],
        "dev_dependency_count": dep_info["dev_dependency_count"],
        "bundle_size_kb": bundle_info["bundle_size_kb"],
        "client_js_kb": bundle_info["client_js_kb"],
        "css_kb": bundle_info["css_kb"],
        # Time
        "typecheck_ms": typecheck_ms,
        "test_ms": test_ms,
        "lint_ms": lint_ms,
        "build_ms": build_ms,
        "http_ttfb_ms": http_probe["http_ttfb_ms"],
        "http_p95_ms": http_probe["http_p95_ms"],
        "symbol_index_ms": symbol_index_ms,
        "perf_hotspots_count": len(perf_hotspots),
        # Energy
        "lint_errors": lint_errors,
        "type_errors": type_errors,
        "test_passed": test_passed,
        "test_failed": test_failed,
        "test_status": test_status,
        "test_returncode": test_returncode,
        "typecheck_status": typecheck_status,
        "typecheck_returncode": typecheck_returncode,
        "lint_status": lint_status,
        "lint_returncode": lint_returncode,
        "build_status": build_status,
        "build_returncode": build_returncode,
        "infra_error": infra_error,
        "context_tokens_est": context_tokens_est,
        "tokens_per_improvement": tokens_per_improvement,
        "cache_hit_rate": cache_hit_rate,
        "first_pass_rate": first_pass_rate,
        "test_files_count": len(test_files),
        "oversized_files_count": len(oversized_files),
    }

    scores = compute_3d_scores(flat_metrics, baseline=baseline_metrics, axes_weights=axes_weights)
    flat_metrics.update(scores)

    return {
        "ok": True,
        "metrics": flat_metrics,
        "details": {
            "duplicate_lines_version": flat_metrics["duplicate_lines_version"],
            "largest_files": file_stats[:10],
            "oversized_files": oversized_files[:10],
            "dead_exports": dead_exports[:25],
            "duplicate_clusters": dup_clusters[:10],
            "unused_dependencies": dep_info["unused_dependency_candidates"][:15],
            "bundle_root": bundle_info["bundle_root"],
            "perf_hotspots": perf_hotspots[:25],
            "checks": checks_detail,
            "infra_error": infra_error,
            "verify_output_tail": verify_output_tail,
            "test_output_tail": test_output_tail,
            "typecheck_output_tail": typecheck_output_tail,
            "lint_output_tail": lint_output_tail,
            "http_probe": http_probe,
            "symbol_index_written": symbol_index_written,
        },
    }


def discover_opportunities(
    benchmark_report: dict[str, Any],
    *,
    project_slug: str,
    axes_weights: dict[str, float] | None = None,
) -> list[dict[str, Any]]:
    """Convert raw 3D benchmark evidence into ranked, deduplicated Space/Time/Energy opportunities."""
    m = benchmark_report.get("metrics") or {}
    d = benchmark_report.get("details") or {}
    w = {"space": 1.0, "time": 1.0, "energy": 1.0, **(axes_weights or {})}
    opportunities: list[dict[str, Any]] = []

    def _add(
        *,
        axis: str,
        playbook_key: str,
        category: str,
        title: str,
        description: str,
        target_paths: list[str],
        evidence: dict[str, Any],
        expected_gain_pct: float,
        estimated_tokens: int,
        fp_key: str,
    ) -> None:
        tok_k = max(1.0, estimated_tokens / 1000.0)
        axis_w = max(0.1, float(w.get(axis, 1.0)))
        roi = round((expected_gain_pct * axis_w) / tok_k, 3)
        opportunities.append({
            "project_slug": project_slug,
            "axis": axis,
            "playbook_key": playbook_key,
            "category": category,
            "title": title,
            "description": description,
            "target_paths": target_paths[:10],
            "evidence": evidence,
            "expected_gain_pct": round(expected_gain_pct, 2),
            "estimated_tokens": int(estimated_tokens),
            "roi_score": roi,
            "fingerprint": _fingerprint(project_slug, axis, category, fp_key),
        })

    # ── Axis 1: SPACE (subtractive-code-surgeon) ──────────────────────────────
    dead_exports = d.get("dead_exports") or []
    if dead_exports:
        by_file: dict[str, list[str]] = defaultdict(list)
        for item in dead_exports:
            by_file[item["path"]].append(item["symbol"])
        top_files = sorted(by_file.items(), key=lambda kv: len(kv[1]), reverse=True)[:4]
        _add(
            axis="space",
            playbook_key="subtractive-code-surgeon",
            category="dead_exports",
            title=f"Prune {len(dead_exports)} unreferenced export(s) across {len(by_file)} file(s)",
            description=(
                "Remove dead exported functions/types/constants that have zero cross-file references "
                "while preserving 100% of external API contracts and test invariants."
            ),
            target_paths=[f for f, _ in top_files],
            evidence={"count": len(dead_exports), "top_files": {f: syms[:8] for f, syms in top_files}},
            expected_gain_pct=min(25.0, max(4.0, len(dead_exports) * 1.4)),
            estimated_tokens=12000,
            fp_key="dead_exports_batch",
        )

    dup_clusters = d.get("duplicate_clusters") or []
    if int(m.get("duplicate_lines_est") or 0) >= 18 and dup_clusters:
        top_dup_files: list[str] = []
        for cl in dup_clusters[:4]:
            for f in cl.get("files") or []:
                if f not in top_dup_files:
                    top_dup_files.append(f)
        eff_loc = max(1, int(m.get("effective_loc") or 1))
        gain = min(30.0, max(5.0, (int(m["duplicate_lines_est"]) / eff_loc) * 180.0))
        # High-overlap multi-file clusters indicate tangled/overlapping logic flows (P02 auto-consolidation)
        multi_file_clusters = [cl for cl in dup_clusters[:5] if len(cl.get("files") or []) >= 2]
        if multi_file_clusters and len(top_dup_files) >= 2:
            _add(
                axis="space",
                playbook_key="subtractive-code-surgeon",
                category="logic_consolidation",
                title=f"Consolidate overlapping logic (~{m['duplicate_lines_est']} lines) across {len(top_dup_files)} module(s)",
                description=(
                    "Untangle and merge overlapping/duplicated logic flows shared across multiple modules "
                    "into one canonical implementation so bug fixes apply everywhere consistently."
                ),
                target_paths=top_dup_files[:6],
                evidence={"duplicate_lines_est": m["duplicate_lines_est"], "clusters": multi_file_clusters[:5]},
                expected_gain_pct=gain,
                estimated_tokens=18000,
                fp_key="logic_consolidation:" + ",".join(sorted(top_dup_files[:3])),
            )
        else:
            _add(
                axis="space",
                playbook_key="subtractive-code-surgeon",
                category="duplicate_code_consolidation",
                title=f"Consolidate ~{m['duplicate_lines_est']} duplicate lines into shared helpers",
                description=(
                    "Extract repeated code blocks detected across source modules into compact, zero-overhead "
                    "shared utilities to shrink LOC and maintenance surface."
                ),
                target_paths=top_dup_files[:6],
                evidence={"duplicate_lines_est": m["duplicate_lines_est"], "clusters": dup_clusters[:5]},
                expected_gain_pct=gain,
                estimated_tokens=18000,
                fp_key="duplicate_consolidation",
            )

    unused_deps = d.get("unused_dependencies") or []
    if unused_deps:
        _add(
            axis="space",
            playbook_key="subtractive-code-surgeon",
            category="unused_dependencies",
            title=f"Audit & strip {len(unused_deps)} potentially unused runtime package(s)",
            description="Verify whether runtime dependencies in package.json are genuinely referenced and remove bloat.",
            target_paths=["package.json"],
            evidence={"unused_dependencies": unused_deps},
            expected_gain_pct=min(20.0, 5.0 + len(unused_deps) * 3.0),
            estimated_tokens=9000,
            fp_key="unused_deps:" + ",".join(unused_deps[:5]),
        )

    # ── Axis 2: TIME (turbo-speed-optimizer) ──────────────────────────────────
    hotspots = d.get("perf_hotspots") or []
    hs_by_kind: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for h in hotspots:
        hs_by_kind[h["kind"]].append(h)

    if hs_by_kind.get("heavy_eager_import"):
        items = hs_by_kind["heavy_eager_import"]
        _add(
            axis="time",
            playbook_key="turbo-speed-optimizer",
            category="lazy_split_heavy_imports",
            title=f"Code-split {len(items)} eager heavy client package import(s)",
            description=(
                "Convert eager heavy chart/visualization imports into lazy/dynamic chunks so initial "
                "route hydration and FCP/LCP drop dramatically."
            ),
            target_paths=sorted({i["path"] for i in items}),
            evidence={"hotspots": items[:8], "client_js_kb": m.get("client_js_kb")},
            expected_gain_pct=22.0,
            estimated_tokens=16000,
            fp_key="heavy_eager_imports",
        )

    if hs_by_kind.get("sync_io_in_route") or hs_by_kind.get("await_in_loop"):
        items = hs_by_kind.get("sync_io_in_route", []) + hs_by_kind.get("await_in_loop", [])
        _add(
            axis="time",
            playbook_key="turbo-speed-optimizer",
            category="eliminate_blocking_io_waterfalls",
            title=f"Eliminate {len(items)} blocking sync I/O / async-loop waterfall(s)",
            description="Replace blocking sync filesystem/exec calls and sequential await loops with parallel async or cached reads.",
            target_paths=sorted({i["path"] for i in items}),
            evidence={"hotspots": items[:8]},
            expected_gain_pct=18.0,
            estimated_tokens=15000,
            fp_key="blocking_io_waterfalls",
        )

    if hs_by_kind.get("uncached_get_route"):
        items = hs_by_kind["uncached_get_route"]
        _add(
            axis="time",
            playbook_key="turbo-speed-optimizer",
            category="api_get_caching_and_projection",
            title=f"Add cache/ETag headers & lean payloads to {len(items)} GET route(s)",
            description=(
                "Add appropriate Cache-Control / stale-while-revalidate / in-memory memoization to read-only "
                "GET routes to slash TTFB and P95 latency."
            ),
            target_paths=sorted({i["path"] for i in items})[:6],
            evidence={"hotspots": items[:10]},
            expected_gain_pct=20.0,
            estimated_tokens=14000,
            fp_key="uncached_get_routes",
        )

    if hs_by_kind.get("select_star_sql"):
        items = hs_by_kind["select_star_sql"]
        _add(
            axis="time",
            playbook_key="turbo-speed-optimizer",
            category="sql_projection_and_indexing",
            title=f"Replace SELECT * & optimize SQL queries in {len(items)} module(s)",
            description="Project only needed columns and add missing composite SQLite/SQL indexes for hot paths.",
            target_paths=sorted({i["path"] for i in items}),
            evidence={"hotspots": items[:8]},
            expected_gain_pct=14.0,
            estimated_tokens=13000,
            fp_key="sql_select_star",
        )

    # ── Axis 3: ENERGY (energy-architecture-hardener) ─────────────────────────
    oversized = d.get("oversized_files") or []
    oversized_total = int(m.get("oversized_files_count") or len(oversized))
    if oversized:
        top_big = oversized[:3]
        _add(
            axis="energy",
            playbook_key="energy-architecture-hardener",
            category="modularize_oversized_files",
            title=f"Decompose {oversized_total} oversized file(s) (>350 LOC) to cut LLM context tokens",
            description=(
                "Split monolithic modules into cohesive, cleanly typed sub-modules so future AI agents "
                "read 50–70% fewer tokens per task with lower edit-error risk."
            ),
            target_paths=[x["path"] for x in top_big],
            evidence={"oversized_files_count": oversized_total, "oversized_files": oversized[:6], "context_tokens_est": m.get("context_tokens_est")},
            expected_gain_pct=min(30.0, 8.0 + oversized_total * 2.0),
            estimated_tokens=20000,
            fp_key="oversized:" + top_big[0]["path"],
        )

    if int(m.get("lint_errors") or 0) > 0 or int(m.get("type_errors") or 0) > 0:
        _add(
            axis="energy",
            playbook_key="energy-architecture-hardener",
            category="zero_lint_type_hygiene",
            title=f"Eliminate {m.get('type_errors', 0)} type error(s) & {m.get('lint_errors', 0)} lint issue(s)",
            description="Bring static type/lint error count to zero so future autonomous passes achieve higher first-pass rate.",
            target_paths=[],
            evidence={"type_errors": m.get("type_errors"), "lint_errors": m.get("lint_errors")},
            expected_gain_pct=15.0,
            estimated_tokens=11000,
            fp_key="lint_type_zero",
        )

    opportunities.sort(key=lambda o: float(o["roi_score"]), reverse=True)
    return opportunities


# ── On-Demand Diagnostic Benchmark: Self-Audit Digest Peak Allocation ─────────
# Strictly separate from `run_3d_benchmark`, 3D scores, and `kaizen_pareto.py`.
# Runs an isolated `python -I -B` subprocess per checkout so `tracemalloc` never
# runs in the shared Director process and never creates a circular import.

DIGEST_PEAK_DEFAULT_BUDGETS: tuple[int, ...] = (9500, 48000)
DIGEST_PEAK_MIN_SAMPLES: int = 7
DIGEST_PEAK_DEFAULT_WARMUP: int = 2
DIGEST_PEAK_REQUIRED_SOURCES: tuple[str, ...] = (
    "sessions",
    "human_feedback",
    "errors",
    "kaizen_health",
    "website_missions",
)
DIGEST_PEAK_TARGET_SYMBOL = "control_plane.factory_self_optimizer._pack_self_audit_digest_json"
DIGEST_PEAK_SCHEMA_VERSION = 1

_DIGEST_PEAK_REQUIRED_VALIDATIONS: tuple[str, ...] = (
    "valid_json",
    "within_budget",
    "input_immutable",
    "has_all_5_sources",
    "has_summary_counts",
    "omitted_counts_consistent",
    "deterministic_output",
    "positive_peak_bytes",
    "sufficient_samples",
)

_DIGEST_PEAK_WORKER_SCRIPT = r"""
import copy, gc, hashlib, importlib, json, platform, statistics, sys, tracemalloc
from pathlib import Path

_REAL_STDOUT = sys.stdout
sys.stdout = sys.stderr

REQUIRED_SOURCES = ("sessions", "human_feedback", "errors", "kaizen_health", "website_missions")
TARGET_SYMBOL = "control_plane.factory_self_optimizer._pack_self_audit_digest_json"


def _exact(obj):
    return json.dumps(obj, sort_keys=False, ensure_ascii=False, separators=(",", ":"))


def _canon(obj):
    return json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def _sha256(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _fp(*parts):
    return _sha256("|".join(str(p or "").strip() for p in parts))[:24]


def _num_stat(val):
    return int(val) if float(val).is_integer() else round(float(val), 2)


def _validate(raw_fixture, out_text, max_chars):
    checks = {
        "valid_json": False,
        "within_budget": False,
        "has_all_5_sources": False,
        "has_summary_counts": False,
        "omitted_counts_consistent": False,
    }
    errors, parsed, omitted_by_src, kept_total, omitted_total = [], None, {}, 0, 0
    if not isinstance(out_text, str):
        return checks, ["output_not_str"], None, 0, 0, {}
    checks["within_budget"] = len(out_text) <= max_chars
    if not checks["within_budget"]:
        errors.append(f"output_exceeds_budget:{len(out_text)}>{max_chars}")
    try:
        parsed = json.loads(out_text)
    except Exception as exc:
        errors.append(f"invalid_json:{exc}")
        return checks, errors, None, 0, 0, {}
    if not isinstance(parsed, dict):
        errors.append("parsed_json_not_dict")
        return checks, errors, None, 0, 0, {}
    checks["valid_json"] = True
    checks["has_summary_counts"] = (
        isinstance(parsed.get("summary_counts"), dict)
        and "generated_at" in parsed
        and "lookback_days" in parsed
    )
    if not checks["has_summary_counts"]:
        errors.append("missing_summary_counts_or_metadata")
    checks["has_all_5_sources"] = all(isinstance(parsed.get(s), dict) for s in REQUIRED_SOURCES)
    if not checks["has_all_5_sources"]:
        errors.append("missing_sources:" + ",".join(s for s in REQUIRED_SOURCES if not isinstance(parsed.get(s), dict)))
        return checks, errors, parsed, 0, 0, {}

    omitted_ok = True
    for src in REQUIRED_SOURCES:
        raw_src = raw_fixture.get(src) if isinstance(raw_fixture.get(src), dict) else {}
        out_src = parsed[src]
        om_cnt = out_src.get("omitted_count")
        if not isinstance(om_cnt, int) or isinstance(om_cnt, bool) or om_cnt < 0:
            omitted_ok = False
            errors.append(f"invalid_omitted_count:{src}")
            continue
        in_lists = {
            str(k): len(v)
            for k, v in raw_src.items()
            if str(k) not in ("omitted_count", "omitted_by_field") and isinstance(v, list)
        }
        src_kept, exp_obf = 0, {}
        for fname, in_len in in_lists.items():
            if fname in out_src:
                val = out_src[fname]
                if not isinstance(val, list) or len(val) > in_len:
                    omitted_ok = False
                    errors.append(f"invalid_output_list:{src}.{fname}")
                    continue
                kept_f = len(val)
            else:
                kept_f = 0
            src_kept += kept_f
            if in_len - kept_f > 0:
                exp_obf[fname] = in_len - kept_f
        if src_kept + om_cnt != sum(in_lists.values()):
            omitted_ok = False
            errors.append(f"omitted_count_mismatch:{src}")
        if "omitted_by_field" in out_src:
            obf = out_src["omitted_by_field"]
            valid_obf = (
                isinstance(obf, dict)
                and all(isinstance(v, int) and not isinstance(v, bool) and v > 0 for v in obf.values())
                and sum(obf.values()) == om_cnt
                and obf == exp_obf
            )
            if not valid_obf:
                omitted_ok = False
                errors.append(f"omitted_by_field_mismatch:{src}")
        omitted_by_src[src] = om_cnt
        kept_total += src_kept
        omitted_total += om_cnt
    checks["omitted_counts_consistent"] = omitted_ok
    return checks, errors, parsed, kept_total, omitted_total, omitted_by_src


def main():
    py_ver = platform.python_version()
    try:
        payload = json.loads(sys.stdin.read())
    except Exception as exc:
        _REAL_STDOUT.write(json.dumps({"ok": False, "python_version": py_ver, "errors": [f"invalid_stdin:{exc}"]}))
        return

    checkout_dir = Path(payload["checkout_dir"]).resolve()
    expected_mod = (checkout_dir / "dashboard" / "control_plane" / "factory_self_optimizer.py").resolve()
    resp = {
        "ok": False,
        "python_version": py_ver,
        "python_executable": sys.executable,
        "checkout_dir": str(checkout_dir),
        "module_path": "",
        "module_path_verified": False,
        "cases": {},
        "errors": [],
    }
    if not expected_mod.is_file():
        resp["errors"].append(f"target_module_missing:{expected_mod}")
        _REAL_STDOUT.write(json.dumps(resp))
        return

    sys.path.insert(0, str((checkout_dir / "dashboard").resolve()))
    try:
        mod = importlib.import_module("control_plane.factory_self_optimizer")
    except Exception as exc:
        resp["errors"].append(f"import_failed:{type(exc).__name__}:{exc}")
        _REAL_STDOUT.write(json.dumps(resp))
        return

    actual_raw = getattr(mod, "__file__", "") or ""
    actual_mod = Path(actual_raw).resolve() if actual_raw else Path("")
    resp["module_path"] = str(actual_mod)
    if actual_mod != expected_mod or not actual_mod.is_relative_to(checkout_dir):
        resp["errors"].append(f"module_path_mismatch:expected={expected_mod},actual={actual_mod}")
        _REAL_STDOUT.write(json.dumps(resp))
        return

    pack_fn = getattr(mod, "_pack_self_audit_digest_json", None)
    if not callable(pack_fn):
        resp["errors"].append("missing_symbol:_pack_self_audit_digest_json")
        _REAL_STDOUT.write(json.dumps(resp))
        return

    resp["module_path_verified"] = True
    budgets = [int(b) for b in payload["budgets"]]
    samples = int(payload["samples"])
    warmup = max(1, int(payload["warmup"]))
    min_samples = int(payload["min_samples"])
    all_ok = True

    for fixture_name, raw_fixture in payload["fixtures"].items():
        fixture_sha = _sha256(_exact(raw_fixture))
        for max_chars in budgets:
            case_key = f"{fixture_name}@{max_chars}"
            workload_fp = _fp("digest_peak_v1", TARGET_SYMBOL, fixture_name, fixture_sha, str(max_chars), py_ver)
            fixture = copy.deepcopy(raw_fixture)  # initialized outside tracemalloc
            case_errors, peak_samples, ref_output, deterministic = [], [], None, True

            try:
                for _ in range(warmup):  # warm-up outside tracemalloc
                    out = pack_fn(fixture, max_chars=max_chars)
                    if ref_output is None:
                        ref_output = out
                    elif out != ref_output:
                        deterministic = False
                    del out
            except Exception as exc:
                case_errors.append(f"warmup_exception:{type(exc).__name__}:{exc}")

            if not case_errors:
                for _ in range(max(0, samples)):
                    gc.collect()
                    tracemalloc.start()
                    try:
                        out = pack_fn(fixture, max_chars=max_chars)
                        _, peak_b = tracemalloc.get_traced_memory()
                    except Exception as exc:
                        case_errors.append(f"measure_exception:{type(exc).__name__}:{exc}")
                        break
                    finally:
                        tracemalloc.stop()
                    if ref_output is None:
                        ref_output = out
                    elif out != ref_output:
                        deterministic = False
                    peak_samples.append(int(peak_b))
                    del out

            input_immutable = _sha256(_exact(fixture)) == fixture_sha
            if not input_immutable:
                case_errors.append("input_mutated")
            v_checks, v_errors, parsed, kept_total, omitted_total, omitted_by_src = _validate(
                raw_fixture, ref_output, max_chars
            )
            case_errors.extend(v_errors)

            positive_peak = bool(peak_samples) and all(isinstance(p, int) and p > 0 for p in peak_samples)
            if not positive_peak:
                case_errors.append("non_positive_or_missing_peak_bytes")
            sufficient = len(peak_samples) >= min_samples
            if not sufficient:
                case_errors.append(f"insufficient_samples:got={len(peak_samples)},min={min_samples}")
            if not deterministic:
                case_errors.append("non_deterministic_output")

            validations = {
                **v_checks,
                "input_immutable": input_immutable,
                "deterministic_output": deterministic,
                "positive_peak_bytes": positive_peak,
                "sufficient_samples": sufficient,
            }
            if positive_peak:
                srt = sorted(peak_samples)
                med_val = _num_stat(statistics.median(srt))
                pk_min, pk_max = srt[0], srt[-1]
                pk_spread = pk_max - pk_min
                qs = statistics.quantiles(srt, n=4, method="inclusive") if len(srt) >= 2 else (0, 0, 0)
                pk_iqr = _num_stat(qs[2] - qs[0]) if len(srt) >= 2 else 0
            else:
                med_val = pk_min = pk_max = pk_spread = pk_iqr = None

            case_ok = all(validations.values()) and not case_errors
            if not case_ok:
                all_ok = False
            resp["cases"][case_key] = {
                "ok": case_ok,
                "fixture_name": fixture_name,
                "max_chars": max_chars,
                "fixture_sha256": fixture_sha,
                "workload_fingerprint": workload_fp,
                "python_version": py_ver,
                "samples_count": len(peak_samples),
                "peak_bytes_samples": peak_samples if positive_peak else [],
                "peak_bytes_median": med_val,
                "peak_bytes_min": pk_min,
                "peak_bytes_max": pk_max,
                "peak_bytes_spread": pk_spread,
                "peak_bytes_iqr": pk_iqr,
                "output_chars": len(ref_output) if isinstance(ref_output, str) else None,
                "output_sha256": _sha256(ref_output) if isinstance(ref_output, str) else "",
                "output_canonical_sha256": _sha256(_canon(parsed)) if parsed is not None else "",
                "input_immutable": input_immutable,
                "validations": validations,
                "kept_total": kept_total if parsed is not None else None,
                "omitted_total": omitted_total if parsed is not None else None,
                "omitted_by_source": omitted_by_src if parsed is not None else {},
                "errors": case_errors,
            }

    resp["ok"] = bool(resp["cases"]) and all_ok and not resp["errors"]
    _REAL_STDOUT.write(json.dumps(resp, ensure_ascii=False))


if __name__ == "__main__":
    main()
"""


def build_digest_peak_fixtures() -> dict[str, dict[str, Any]]:
    """Return deterministic small and over-budget (5 sources × 100 items) fixtures for digest peak measurement."""
    source_specs: tuple[tuple[str, tuple[tuple[str, int], ...]], ...] = (
        ("website_missions", (("model_failover_hotspots", 50), ("recurring_gaps", 50))),
        ("errors", (("failed_runs_by_family", 50), ("timeout_groups", 50))),
        ("kaizen_health", (("sample_rejection_reasons", 100),)),
        ("human_feedback", (("rejected_kaizen_branches", 50), ("mission_directives_and_reopens", 50))),
        ("sessions", (("failed_or_interrupted_chat_jobs", 50), ("final_consensus_plans", 50))),
    )
    unicode_pad = (
        "Đo peak allocation của self-audit digest bằng tracemalloc trên cùng fixture cố định "
        "với chuỗi Unicode dài tiếng Việt và ký hiệu kỹ thuật — "
        + ("bộ_nhớ_đỉnh_meta_kaizen_không_nhầm_với_LOC_" * 6)
    )

    small: dict[str, Any] = {
        "generated_at": "2026-12-14T00:00:00Z",
        "lookback_days": 7,
        "summary_counts": {src: 2 for src, _ in source_specs},
    }
    over_budget: dict[str, Any] = {
        "generated_at": "2026-12-14T00:00:00Z",
        "lookback_days": 7,
        "summary_counts": {src: 100 for src, _ in source_specs},
    }
    for src, field_counts in source_specs:
        first_field = field_counts[0][0]
        small[src] = {
            "total_count": 2,
            first_field: [
                {"id": f"{src}-s-{i}", "note": f"Fixture nhỏ nguồn {src} #{i}", "step": i}
                for i in range(2)
            ],
        }
        over_src: dict[str, Any] = {"total_count": 100}
        for fname, count in field_counts:
            over_src[fname] = [
                {
                    "id": f"{src}-{fname[:6]}-{i:03d}",
                    "detail": f"[{src}:{fname}:{i:03d}] {unicode_pad}",
                    "meta": {"idx": i, "bucket": i % 5, "tags": [src, f"t{i % 4}"]},
                }
                for i in range(count)
            ]
        over_budget[src] = over_src

    return {"small": small, "over_budget": over_budget}


def _is_valid_positive_number(val: Any) -> bool:
    return isinstance(val, (int, float)) and not isinstance(val, bool) and val > 0


def measure_digest_peak_allocation(
    project_dir: Path | str,
    *,
    budgets: tuple[int, ...] | list[int] = DIGEST_PEAK_DEFAULT_BUDGETS,
    samples: int = DIGEST_PEAK_MIN_SAMPLES,
    warmup: int = DIGEST_PEAK_DEFAULT_WARMUP,
    fixtures: dict[str, dict[str, Any]] | None = None,
    python_executable: str | None = None,
    timeout_seconds: int = 60,
    min_samples: int = DIGEST_PEAK_MIN_SAMPLES,
) -> dict[str, Any]:
    """Measure Python tracemalloc peak allocation of `_pack_self_audit_digest_json` in an isolated subprocess."""
    py_exe = str(python_executable or sys.executable)
    effective_min = max(DIGEST_PEAK_MIN_SAMPLES, int(min_samples))
    req_samples = int(samples)
    req_warmup = max(1, int(warmup))
    measured_at = utc_now_iso()

    def _err(checkout_str: str, errors: list[str], *, git_sha: str = "") -> dict[str, Any]:
        return {
            "ok": False,
            "status": "error",
            "schema_version": DIGEST_PEAK_SCHEMA_VERSION,
            "measurement_kind": "python_tracemalloc_peak_bytes",
            "diagnostic_only": True,
            "target_symbol": DIGEST_PEAK_TARGET_SYMBOL,
            "checkout_dir": checkout_str,
            "git_sha": git_sha,
            "module_path": "",
            "module_path_verified": False,
            "python_executable": py_exe,
            "python_version": "",
            "warmup_runs": req_warmup,
            "requested_samples": req_samples,
            "min_samples": effective_min,
            "cases": {},
            "errors": errors,
            "measured_at": measured_at,
        }

    try:
        pdir = Path(project_dir).resolve()
    except OSError as exc:
        return _err(str(project_dir), [f"invalid_checkout_dir:{exc}"])
    if not pdir.is_dir():
        return _err(str(pdir), [f"checkout_dir_not_found:{pdir}"])

    clean_budgets: list[int] = []
    for raw_b in budgets:
        if isinstance(raw_b, bool) or not isinstance(raw_b, int) or raw_b <= 0:
            return _err(str(pdir), [f"invalid_budget:{raw_b!r}"])
        if raw_b not in clean_budgets:
            clean_budgets.append(raw_b)
    if not clean_budgets:
        return _err(str(pdir), ["empty_budgets"])

    active_fixtures = build_digest_peak_fixtures() if fixtures is None else fixtures
    if (
        not isinstance(active_fixtures, dict)
        or not active_fixtures
        or not all(isinstance(k, str) and k.strip() and isinstance(v, dict) for k, v in active_fixtures.items())
    ):
        return _err(str(pdir), ["invalid_or_empty_fixtures"])

    git_sha = ""
    try:
        r_sha = run_git(resolve_git_root(pdir), ["rev-parse", "HEAD"], timeout=10.0)
        if r_sha.returncode == 0:
            git_sha = r_sha.stdout.strip()
    except Exception:
        git_sha = ""

    try:
        payload_json = json.dumps(
            {
                "checkout_dir": str(pdir),
                "budgets": clean_budgets,
                "samples": req_samples,
                "warmup": req_warmup,
                "min_samples": effective_min,
                "fixtures": active_fixtures,
            },
            sort_keys=False,
            ensure_ascii=False,
            separators=(",", ":"),
        )
    except (TypeError, ValueError) as exc:
        return _err(str(pdir), [f"unserializable_fixtures:{exc}"], git_sha=git_sha)

    env = _wd_black_env(cwd=pdir)
    env.pop("PYTHONPATH", None)
    try:
        proc = subprocess.run(
            [py_exe, "-I", "-B", "-c", _DIGEST_PEAK_WORKER_SCRIPT],
            cwd=str(pdir),
            input=payload_json,
            capture_output=True,
            text=True,
            timeout=max(5, int(timeout_seconds)),
            env=env,
        )
    except subprocess.TimeoutExpired:
        return _err(str(pdir), [f"subprocess_timeout:{timeout_seconds}s"], git_sha=git_sha)
    except OSError as exc:
        return _err(str(pdir), [f"subprocess_os_error:{exc}"], git_sha=git_sha)

    if proc.returncode != 0:
        tail = _bounded_stdio(proc.stdout, proc.stderr, max_chars=800)
        return _err(str(pdir), [f"subprocess_failed:rc={proc.returncode}:{tail}"], git_sha=git_sha)

    try:
        worker_out = json.loads(proc.stdout or "")
    except json.JSONDecodeError as exc:
        tail = _bounded_stdio(proc.stdout, proc.stderr, max_chars=800)
        return _err(str(pdir), [f"worker_invalid_json:{exc}:{tail}"], git_sha=git_sha)
    if not isinstance(worker_out, dict):
        return _err(str(pdir), ["worker_output_not_dict"], git_sha=git_sha)

    expected_mod = (pdir / "dashboard" / "control_plane" / "factory_self_optimizer.py").resolve()
    raw_mod_path = str(worker_out.get("module_path") or "")
    errors = list(worker_out.get("errors") or [])
    mod_verified = bool(worker_out.get("module_path_verified"))
    try:
        resolved_mod = Path(raw_mod_path).resolve() if raw_mod_path else Path("")
        if not raw_mod_path or resolved_mod != expected_mod or not resolved_mod.is_relative_to(pdir):
            mod_verified = False
            if raw_mod_path:
                errors.append(f"parent_module_path_mismatch:expected={expected_mod},actual={resolved_mod}")
    except OSError as exc:
        mod_verified = False
        errors.append(f"parent_module_path_error:{exc}")

    cases = worker_out.get("cases") if isinstance(worker_out.get("cases"), dict) else {}
    ok = bool(worker_out.get("ok")) and mod_verified and not errors and bool(cases)
    return {
        "ok": ok,
        "status": "ok" if ok else "error",
        "schema_version": DIGEST_PEAK_SCHEMA_VERSION,
        "measurement_kind": "python_tracemalloc_peak_bytes",
        "diagnostic_only": True,
        "target_symbol": DIGEST_PEAK_TARGET_SYMBOL,
        "checkout_dir": str(pdir),
        "git_sha": git_sha,
        "module_path": raw_mod_path,
        "module_path_verified": mod_verified,
        "python_executable": str(worker_out.get("python_executable") or py_exe),
        "python_version": str(worker_out.get("python_version") or ""),
        "warmup_runs": req_warmup,
        "requested_samples": req_samples,
        "min_samples": effective_min,
        "cases": cases,
        "errors": errors,
        "measured_at": measured_at,
    }


def compare_digest_peak_allocations(
    baseline_dir: Path | str | None = None,
    candidate_dir: Path | str | None = None,
    *,
    baseline_report: dict[str, Any] | None = None,
    candidate_report: dict[str, Any] | None = None,
    budgets: tuple[int, ...] | list[int] = DIGEST_PEAK_DEFAULT_BUDGETS,
    samples: int = DIGEST_PEAK_MIN_SAMPLES,
    warmup: int = DIGEST_PEAK_DEFAULT_WARMUP,
    fixtures: dict[str, dict[str, Any]] | None = None,
    python_executable: str | None = None,
    timeout_seconds: int = 60,
    min_samples: int = DIGEST_PEAK_MIN_SAMPLES,
) -> dict[str, Any]:
    """Compare isolated tracemalloc peak allocations between baseline and candidate checkouts.

    Reports percentage deltas only when baseline and candidate share the same Python version,
    budget, fixture/workload fingerprint, sufficient samples (>= 7), valid verified outputs, and
    equivalent canonical JSON. Missing sides, mismatches, or errors return `comparable=False`
    without substituting 0 for peak bytes.
    """
    effective_min = max(DIGEST_PEAK_MIN_SAMPLES, int(min_samples))
    top_reasons: list[str] = []

    def _resolve_side(report: dict[str, Any] | None, path: Path | str | None, label: str) -> dict[str, Any] | None:
        if report is not None:
            return report
        if path is None:
            top_reasons.append(f"missing_{label}")
            return None
        return measure_digest_peak_allocation(
            path,
            budgets=budgets,
            samples=samples,
            warmup=warmup,
            fixtures=fixtures,
            python_executable=python_executable,
            timeout_seconds=timeout_seconds,
            min_samples=effective_min,
        )

    base = _resolve_side(baseline_report, baseline_dir, "baseline")
    cand = _resolve_side(candidate_report, candidate_dir, "candidate")

    for label, side in (("baseline", base), ("candidate", cand)):
        if not isinstance(side, dict):
            if f"missing_{label}" not in top_reasons:
                top_reasons.append(f"invalid_{label}_report")
            continue
        if not side.get("ok"):
            top_reasons.append(f"{label}_measurement_failed")
        if not side.get("module_path_verified"):
            top_reasons.append(f"{label}_module_unverified")

    if isinstance(base, dict) and isinstance(cand, dict):
        base_py, cand_py = str(base.get("python_version") or ""), str(cand.get("python_version") or "")
        if not base_py or not cand_py or base_py != cand_py:
            top_reasons.append(f"python_version_mismatch:{base_py}!={cand_py}")
        if base.get("target_symbol") != cand.get("target_symbol"):
            top_reasons.append("target_symbol_mismatch")

    base_cases = base.get("cases") if isinstance(base, dict) and isinstance(base.get("cases"), dict) else {}
    cand_cases = cand.get("cases") if isinstance(cand, dict) and isinstance(cand.get("cases"), dict) else {}
    all_keys = sorted(set(base_cases) | set(cand_cases))
    if not all_keys:
        top_reasons.append("no_cases_measured")

    compared_cases: dict[str, dict[str, Any]] = {}
    by_budget: dict[str, dict[str, Any]] = {}
    comparable_count = 0

    for key in all_keys:
        bc = base_cases.get(key) if isinstance(base_cases.get(key), dict) else None
        cc = cand_cases.get(key) if isinstance(cand_cases.get(key), dict) else None
        reasons = list(top_reasons)
        if bc is None:
            reasons.append("missing_baseline_case")
        if cc is None:
            reasons.append("missing_candidate_case")

        fixture_name = str((cc or bc or {}).get("fixture_name") or key.split("@", 1)[0])
        budget_val = (cc or bc or {}).get("max_chars")

        if bc is not None and cc is not None:
            for lbl, case in (("baseline", bc), ("candidate", cc)):
                if not case.get("ok"):
                    reasons.append(f"{lbl}_case_failed")
                vals = case.get("validations") if isinstance(case.get("validations"), dict) else {}
                for vname in _DIGEST_PEAK_REQUIRED_VALIDATIONS:
                    if vals.get(vname) is not True:
                        reasons.append(f"{lbl}_validation_failed:{vname}")
                samps = case.get("peak_bytes_samples") if isinstance(case.get("peak_bytes_samples"), list) else []
                if int(case.get("samples_count") or 0) < effective_min or len(samps) < effective_min:
                    reasons.append(f"{lbl}_insufficient_samples:<{effective_min}")
                if not _is_valid_positive_number(case.get("peak_bytes_median")) or not all(
                    _is_valid_positive_number(x) for x in samps
                ):
                    reasons.append(f"{lbl}_invalid_peak_bytes")

            if bc.get("max_chars") != cc.get("max_chars"):
                reasons.append(f"budget_mismatch:{bc.get('max_chars')}!={cc.get('max_chars')}")
            if bc.get("python_version") != cc.get("python_version"):
                reasons.append(f"case_python_version_mismatch:{bc.get('python_version')}!={cc.get('python_version')}")
            if not bc.get("fixture_sha256") or bc.get("fixture_sha256") != cc.get("fixture_sha256"):
                reasons.append("fixture_mismatch")
            if not bc.get("workload_fingerprint") or bc.get("workload_fingerprint") != cc.get("workload_fingerprint"):
                reasons.append("workload_fingerprint_mismatch")
            if (
                not bc.get("output_canonical_sha256")
                or bc.get("output_canonical_sha256") != cc.get("output_canonical_sha256")
                or bc.get("output_chars") != cc.get("output_chars")
            ):
                reasons.append("output_mismatch")

        dedup_reasons = list(dict.fromkeys(reasons))
        entry: dict[str, Any] = {
            "comparable": False,
            "status": "incomparable",
            "incomparable_reasons": dedup_reasons,
            "fixture_name": fixture_name,
            "max_chars": budget_val,
            "workload_fingerprint": (cc or bc or {}).get("workload_fingerprint", ""),
            "output_sha256": (cc or bc or {}).get("output_sha256", ""),
            "output_canonical_sha256": (cc or bc or {}).get("output_canonical_sha256", ""),
            "output_exact_text_match": bool(
                bc and cc and bc.get("output_sha256") and bc.get("output_sha256") == cc.get("output_sha256")
            ),
            "output_chars": (cc or bc or {}).get("output_chars"),
            "baseline_peak_bytes_median": bc.get("peak_bytes_median") if bc else None,
            "baseline_peak_bytes_min": bc.get("peak_bytes_min") if bc else None,
            "baseline_peak_bytes_max": bc.get("peak_bytes_max") if bc else None,
            "baseline_peak_bytes_spread": bc.get("peak_bytes_spread") if bc else None,
            "baseline_peak_bytes_iqr": bc.get("peak_bytes_iqr") if bc else None,
            "baseline_samples_count": bc.get("samples_count") if bc else 0,
            "candidate_peak_bytes_median": cc.get("peak_bytes_median") if cc else None,
            "candidate_peak_bytes_min": cc.get("peak_bytes_min") if cc else None,
            "candidate_peak_bytes_max": cc.get("peak_bytes_max") if cc else None,
            "candidate_peak_bytes_spread": cc.get("peak_bytes_spread") if cc else None,
            "candidate_peak_bytes_iqr": cc.get("peak_bytes_iqr") if cc else None,
            "candidate_samples_count": cc.get("samples_count") if cc else 0,
            "delta_bytes": None,
            "savings_bytes": None,
            "delta_pct": None,
            "savings_pct": None,
            "noise_band_bytes": None,
            "exceeds_noise": None,
            "signal_status": "incomparable",
            "kept_total": (cc or bc or {}).get("kept_total"),
            "omitted_total": (cc or bc or {}).get("omitted_total"),
        }
        if not dedup_reasons and bc is not None and cc is not None:
            b_med, c_med = float(bc["peak_bytes_median"]), float(cc["peak_bytes_median"])
            b_spread, c_spread = int(bc.get("peak_bytes_spread") or 0), int(cc.get("peak_bytes_spread") or 0)
            delta_b = round(c_med - b_med, 2)
            savings_b = round(b_med - c_med, 2)
            noise_band = max(b_spread, c_spread)
            exceeds_noise = abs(delta_b) > noise_band
            signal_status = (
                "no_change_within_noise"
                if not exceeds_noise
                else ("reduced_beyond_noise" if savings_b > 0 else "increased_beyond_noise")
            )
            comparable_count += 1
            entry.update({
                "comparable": True,
                "status": "comparable",
                "incomparable_reasons": [],
                "delta_bytes": delta_b,
                "savings_bytes": savings_b,
                "delta_pct": round(((c_med - b_med) / b_med) * 100.0, 4),
                "savings_pct": round(((b_med - c_med) / b_med) * 100.0, 4),
                "noise_band_bytes": noise_band,
                "exceeds_noise": exceeds_noise,
                "signal_status": signal_status,
            })

        compared_cases[key] = entry
        if budget_val is not None:
            by_budget.setdefault(str(budget_val), {})[fixture_name] = entry

    all_reasons = list(dict.fromkeys(
        top_reasons + [r for c in compared_cases.values() for r in (c.get("incomparable_reasons") or [])]
    ))
    overall_ok = not top_reasons and bool(compared_cases) and comparable_count == len(compared_cases)
    return {
        "comparable": overall_ok,
        "status": "comparable" if overall_ok else "incomparable",
        "schema_version": DIGEST_PEAK_SCHEMA_VERSION,
        "measurement_kind": "python_tracemalloc_peak_bytes",
        "diagnostic_only": True,
        "target_symbol": DIGEST_PEAK_TARGET_SYMBOL,
        "min_samples": effective_min,
        "comparable_cases_count": comparable_count,
        "total_cases_count": len(compared_cases),
        "incomparable_reasons": [] if overall_ok else all_reasons,
        "cases": compared_cases,
        "by_budget": by_budget,
        "baseline": base,
        "candidate": cand,
        "notes": [
            "Measures Python tracemalloc peak allocations in isolated subprocesses; excludes total RSS/native memory.",
            "Diagnostic evidence only; does not alter run_3d_benchmark, 3D scores, test_ms, Energy, or kaizen_pareto verdicts.",
        ],
    }
