"""Phase 2 Role-Based Path Policy Engine — Deterministic H3 Enforcement (v4.0.1).

Scans a git worktree using `git status --porcelain=v1 -z -uall --ignored=matching`
plus committed changes against `base_commit`, catching EVERY mutation class:
  - staged, unstaged, untracked, deleted, renamed (validates BOTH orig_path & new_path)
  - sensitive gitignored files (.env, .env.local, *.pem, *.key, credentials.json, ...)
  - symlink escapes whose realpath exits the worktree root
  - normalized path traversal (`..` / absolute paths)

Profile enforcement rules:
  - `review` / `investigate`: ZERO changes permitted (read-only).
  - `fix`: strictly inside `repair_paths` (+ optional `allowed_repair_override`);
    NEVER allows modifying test/verification files (`*.test.*`, `*.spec.*`,
    `__tests__/`, `e2e/`, `tests/`, `project-os/verification/`).
  - `build`: strictly inside `repair_paths` + `allowed_repair_override` + declared
    `test_paths` (still NEVER allows `project-os/verification/reviews/` or secrets).
"""

from __future__ import annotations

import fnmatch
import json
import os
import posixpath
import re
import subprocess
from pathlib import Path
from typing import Any

from .worktree_manager import (
    _is_benign_build_path,
    get_git_bin,
    parse_porcelain_z,
    run_git,
)

SENSITIVE_DIR_RE = re.compile(
    r"(^|/)(?:chrome-profiles|\.chrome-[^/]+|shared/credentials)(?:/|$)",
    re.IGNORECASE,
)
SENSITIVE_FILE_RE = re.compile(
    r"(^|/)(?:\.env(?:\..+)?|\.dev\.vars|credentials\.json|rclone\.conf|\.npmrc|\.pypirc|\.netrc|"
    r"dashboard-auth\.json|tool-connectors-config\.json|ai-cli-config\.json|ai-cli-runs\.json|web-qa-accounts\.json|"
    r"id_rsa(?:\.pub)?|id_ed25519(?:\.pub)?|.*\.pem|.*\.key|.*\.p12|.*\.p8|.*\.pfx|.*\.jks|.*\.secret|.*\.session|.*\.keystore)$",
    re.IGNORECASE,
)
SAFE_EXAMPLE_RE = re.compile(r"\.(example|sample|template|dist)$", re.IGNORECASE)

TEST_PATH_RE = re.compile(
    r"(^|/)(__tests__|tests|test|e2e|spec)/|"
    r"\.(test|spec)\.[a-z0-9]+$|"
    r"(^|/)test_[^/]+\.(?:py|mjs)$|"
    r"(^|/)(conftest\.py|pytest\.ini|vitest\.config\.[a-z]+|jest\.config\.[a-z]+|playwright\.config\.[a-z]+)$|"
    r"^project-os/verification/",
    re.IGNORECASE,
)


def _strip_dot_slash(p: str) -> str:
    s = p
    while s.startswith("./"):
        s = s[2:]
    return s


def is_sensitive_path(rel_posix: str) -> bool:
    norm = _strip_dot_slash(rel_posix)
    if SENSITIVE_DIR_RE.search(norm):
        return True
    if SAFE_EXAMPLE_RE.search(norm):
        return False
    return bool(SENSITIVE_FILE_RE.search(norm))


def is_test_or_verification_path(rel_posix: str) -> bool:
    norm = _strip_dot_slash(rel_posix)
    return bool(TEST_PATH_RE.search(norm))


def _glob_to_regex(pat: str) -> str:
    """Translate a POSIX glob (`**`, `*`, `?`, `[...]`) to regex where single `*` never crosses `/`."""
    out: list[str] = ["^"]
    i = 0
    n = len(pat)
    while i < n:
        ch = pat[i]
        if ch == "*":
            if i + 1 < n and pat[i + 1] == "*":
                if i + 2 < n and pat[i + 2] == "/":
                    out.append("(?:.+/)?")
                    i += 3
                elif i > 0 and pat[i - 1] == "/" and i + 2 == n:
                    if out and out[-1] in ("/", r"\/"):
                        out[-1] = "(?:/.*)?"
                    else:
                        out.append(".*")
                    i += 2
                else:
                    out.append(".*")
                    i += 2
            else:
                out.append("[^/]*")
                i += 1
        elif ch == "?":
            out.append("[^/]")
            i += 1
        elif ch == "[":
            j = pat.find("]", i + 1)
            if j == -1:
                out.append(re.escape(ch))
                i += 1
            else:
                inner = pat[i + 1 : j]
                if inner.startswith("!"):
                    inner = "^" + inner[1:]
                out.append(f"[{inner}]")
                i = j + 1
        else:
            out.append(re.escape(ch))
            i += 1
    out.append("$")
    return "".join(out)


def match_glob_or_prefix(rel_posix: str, pattern: str) -> bool:
    """Match a normalized POSIX relative path against a directory prefix or glob (`**` aware, `*` never crosses `/`)."""
    norm = _strip_dot_slash(posixpath.normpath(rel_posix))
    pat = _strip_dot_slash((pattern or "").strip())
    if not pat or pat in (".", "..", "/"):
        return False
    # Directory prefix ending with '/'
    if pat.endswith("/"):
        return norm == pat.rstrip("/") or norm.startswith(pat)
    # Exact file or directory prefix without wildcard
    if "*" not in pat and "?" not in pat and "[" not in pat:
        return norm == pat or norm.startswith(pat + "/")
    return bool(re.match(_glob_to_regex(pat), norm))


def _matches_any(rel_posix: str, patterns: list[str]) -> bool:
    return any(match_glob_or_prefix(rel_posix, p) for p in patterns)


_PROTECTED_TEST_INFRA_NAMES: frozenset[str] = frozenset({
    "conftest.py",
    "__init__.py",
    "package.json",
    "pyproject.toml",
    "pytest.ini",
    "setup.cfg",
})


def _is_additive_new_test_file(
    wt: Path,
    base_commit: str,
    rel_posix: str,
    xy: str,
    orig_p: str,
) -> bool:
    """Return True ONLY when `rel_posix` is a brand-new standalone test file absent from `base_commit`.

    Existing tests, renames, deletions, `standards/**`, `project-os/verification/**`, and test harness
    config files (`conftest.py`, `package.json`, `vitest.config.*`, `jest.config.*`) remain strictly immutable.
    """
    if orig_p or xy not in ("??", "A ", " A", "AM", "AA"):
        return False
    norm = _strip_dot_slash(posixpath.normpath(rel_posix))
    if not norm or norm.startswith(("standards/", "project-os/verification/")):
        return False
    fname = Path(norm).name.lower()
    if fname in _PROTECTED_TEST_INFRA_NAMES or fname.startswith(("vitest.config.", "jest.config.", "playwright.config.")):
        return False
    if not is_test_or_verification_path(norm):
        return False
    ref = str(base_commit or "").strip() or "HEAD"
    chk = run_git(wt, ["cat-file", "-e", f"{ref}:{norm}"])
    return chk.returncode != 0


def validate_worktree_paths(
    worktree_path: Path | str,
    *,
    execution_profile: str,
    repair_paths: list[str] | None = None,
    allowed_repair_override: list[str] | None = None,
    declared_test_paths: list[str] | None = None,
    base_commit: str = "",
    allow_empty_repair_paths: bool = False,
    immutable_globs: list[str] | None = None,
    allow_new_test_files: bool = False,
) -> dict[str, Any]:
    """Run deterministic Path Policy Engine on a worktree; returns H3 verdict & violations."""
    wt = Path(worktree_path).resolve()
    if not wt.is_dir():
        return {
            "ok": False,
            "h3_source_integrity": False,
            "violations": [{"code": "missing_worktree", "path": str(wt), "message": "Worktree directory missing"}],
            "touched_paths": [],
            "sensitive_ignored": [],
        }

    git = get_git_bin()
    proc = subprocess.run(
        [git, "-C", str(wt), "status", "--porcelain=v1", "-z", "-uall", "--ignored=matching"],
        capture_output=True,
        timeout=20,
    )
    if proc.returncode != 0:
        return {
            "ok": False,
            "h3_source_integrity": False,
            "violations": [{
                "code": "git_status_error",
                "path": str(wt),
                "message": proc.stderr.decode("utf-8", "replace")[:240],
            }],
            "touched_paths": [],
            "sensitive_ignored": [],
        }

    entries = parse_porcelain_z(proc.stdout)

    # Also include committed changes since base_commit (if agent committed inside worktree)
    committed_entries: list[dict[str, str]] = []
    if base_commit:
        head_res = run_git(wt, ["rev-parse", "HEAD"])
        head = head_res.stdout.strip() if head_res.returncode == 0 else ""
        if head and head != base_commit:
            ns = run_git(wt, ["diff", "--name-status", "-z", base_commit, head])
            if ns.returncode == 0:
                toks = ns.stdout.split("\x00")
                idx = 0
                while idx < len(toks):
                    st = toks[idx]
                    idx += 1
                    if not st:
                        continue
                    if st.startswith(("R", "C")) and idx + 1 < len(toks):
                        orig_p = toks[idx]
                        new_p = toks[idx + 1]
                        idx += 2
                        committed_entries.append({"xy": st[:1] + " ", "path": new_p, "orig_path": orig_p})
                    elif idx < len(toks):
                        p = toks[idx]
                        idx += 1
                        committed_entries.append({"xy": st[:1] + " ", "path": p, "orig_path": ""})

    violations: list[dict[str, Any]] = []
    touched_paths: list[str] = []
    sensitive_ignored: list[str] = []
    seen_violations: set[tuple[str, str]] = set()

    def _add_violation(code: str, path: str, message: str) -> None:
        key = (code, path)
        if key not in seen_violations:
            seen_violations.add(key)
            violations.append({"code": code, "path": path, "message": message})

    raw_fix = list(repair_paths or []) + list(allowed_repair_override or [])
    had_explicit_fix_scope = len(raw_fix) > 0
    allowed_fix = [
        p for p in (_strip_dot_slash(str(x or "").strip().replace("\\", "/")) for x in raw_fix)
        if p and p not in (".", "..", "/") and not p.startswith("/")
    ]
    allowed_build = allowed_fix + list(declared_test_paths or [])

    all_entries = entries + committed_entries
    for entry in all_entries:
        xy = entry["xy"]
        rel_p = entry["path"]
        orig_p = entry.get("orig_path") or ""

        # Ignored entries ('!!'): ALWAYS flag sensitive files (even inside build dirs); skip only non-sensitive build dirs
        if xy == "!!":
            if is_sensitive_path(rel_p):
                sensitive_ignored.append(rel_p)
                _add_violation(
                    "sensitive_ignored_file",
                    rel_p,
                    f"Sensitive gitignored file created/present in worktree: {rel_p}",
                )
                continue
            if _is_benign_build_path(rel_p):
                continue
            continue

        # Only skip untracked ('??') non-sensitive benign build artifacts; NEVER skip committed/staged/modified/renamed!
        if xy == "??" and not orig_p and not is_sensitive_path(rel_p) and _is_benign_build_path(rel_p):
            continue

        # Validate both new path and original path (for renames/copies!)
        paths_to_check = [rel_p] + ([orig_p] if orig_p else [])
        for p_raw in paths_to_check:
            if p_raw not in touched_paths:
                touched_paths.append(p_raw)

            # 1) Path traversal / absolute path check
            if "\x00" in p_raw or p_raw.startswith("/") or ".." in Path(p_raw).parts:
                _add_violation("path_traversal", p_raw, f"Unsafe path traversal detected: {p_raw}")
                continue

            # 2) Symlink escape check (leaf AND every intermediate parent directory!)
            candidate = wt / p_raw
            symlink_escaped = False
            cur_check = wt
            for part in Path(p_raw).parts:
                cur_check = cur_check / part
                if cur_check.is_symlink():
                    try:
                        resolved_part = cur_check.resolve(strict=False)
                        resolved_part.relative_to(wt)
                    except ValueError:
                        _add_violation(
                            "symlink_escape",
                            p_raw,
                            f"Symlink {cur_check.relative_to(wt)} escapes worktree root ({resolved_part})",
                        )
                        symlink_escaped = True
                        break
            if symlink_escaped:
                continue
            try:
                candidate.resolve(strict=False).relative_to(wt)
            except ValueError:
                _add_violation(
                    "symlink_escape",
                    p_raw,
                    f"Resolved path {p_raw} escapes worktree root",
                )
                continue

            # 3) Sensitive file check
            if is_sensitive_path(p_raw):
                _add_violation("sensitive_file_touched", p_raw, f"Sensitive file touched: {p_raw}")
                continue

            # 4) Profile enforcement
            if execution_profile in ("review", "investigate"):
                _add_violation(
                    "readonly_violation",
                    p_raw,
                    f"Read-only profile '{execution_profile}' modified path: {p_raw}",
                )
            elif execution_profile == "fix":
                if is_test_or_verification_path(p_raw):
                    _add_violation(
                        "test_file_tampering",
                        p_raw,
                        f"Profile 'fix' is prohibited from editing test/verification file: {p_raw}",
                    )
                elif not allowed_fix and not allow_empty_repair_paths:
                    _add_violation(
                        "empty_repair_paths",
                        p_raw,
                        "Profile 'fix' requires non-empty repairPaths (fail-closed)",
                    )
                elif allowed_fix and not _matches_any(p_raw, allowed_fix):
                    _add_violation(
                        "outside_repair_paths",
                        p_raw,
                        f"Modified path '{p_raw}' is outside declared repairPaths",
                    )
            elif execution_profile == "build":
                if p_raw.startswith("project-os/verification/reviews/"):
                    _add_violation(
                        "review_record_tampering",
                        p_raw,
                        f"Agent cannot directly modify Control Plane review record: {p_raw}",
                    )
                elif not allowed_build and not allow_empty_repair_paths:
                    _add_violation(
                        "empty_repair_paths",
                        p_raw,
                        "Profile 'build' requires non-empty repairPaths or declared test paths (fail-closed)",
                    )
                elif allowed_build and not _matches_any(p_raw, allowed_build):
                    _add_violation(
                        "outside_build_paths",
                        p_raw,
                        f"Modified path '{p_raw}' is outside declared build/test paths",
                    )

            elif execution_profile == "kaizen_optimize":
                # Phase 10 Immutable Verification Harness Guard (anti-Goodhart):
                # Optimizing agents may NEVER modify/delete/rename existing test, benchmark, or verification files.
                # Brand-new additive regression test files absent from base_commit may be allowed when opted in.
                extra_imm = list(immutable_globs or [])
                if is_test_or_verification_path(p_raw) or (extra_imm and _matches_any(p_raw, extra_imm)):
                    if allow_new_test_files and _is_additive_new_test_file(wt, base_commit, p_raw, xy, orig_p):
                        continue
                    _add_violation(
                        "immutable_harness_tampering",
                        p_raw,
                        f"Kaizen optimizer is prohibited from editing immutable test/verification file: {p_raw}",
                    )
                elif (allowed_fix and not _matches_any(p_raw, allowed_fix)) or (had_explicit_fix_scope and not allowed_fix):
                    _add_violation(
                        "outside_kaizen_scope",
                        p_raw,
                        f"Modified path '{p_raw}' is outside declared Kaizen target scope",
                    )

    ok = len(violations) == 0
    return {
        "ok": ok,
        "h3_source_integrity": ok,
        "violations": violations,
        "touched_paths": sorted(touched_paths),
        "sensitive_ignored": sorted(sensitive_ignored),
    }


_NOOP_TEST_SCRIPT_RE = re.compile(
    r"^\s*(?:true|:|exit\s+0|echo\b.*|node\s+-e\s+['\"]process\.exit\(0\)['\"])\s*$",
    re.IGNORECASE,
)


def _check_package_json_verification_scripts(
    wt: Path,
    base_commit: str,
    touched_paths: list[str],
) -> list[dict[str, Any]]:
    """Detect Goodhart tampering where an agent deletes or weakens package.json test/typecheck/lint scripts."""
    violations: list[dict[str, Any]] = []
    pkg_candidates = [p for p in touched_paths if p == "package.json" or p.endswith("/package.json")]
    if not pkg_candidates or not base_commit:
        return violations
    protected_keys = ("test", "typecheck", "lint")
    for rel_pkg in pkg_candidates:
        old_res = run_git(wt, ["show", f"{base_commit}:{rel_pkg}"])
        if old_res.returncode != 0:
            continue
        try:
            old_data = json.loads(old_res.stdout)
        except json.JSONDecodeError:
            continue
        old_scripts = old_data.get("scripts") if isinstance(old_data, dict) else None
        if not isinstance(old_scripts, dict):
            continue
        cur_file = wt / rel_pkg
        if not cur_file.is_file():
            violations.append({
                "code": "test_script_tampering",
                "path": rel_pkg,
                "message": f"Protected manifest deleted: {rel_pkg}",
            })
            continue
        try:
            cur_data = json.loads(cur_file.read_text(encoding="utf-8", errors="replace"))
        except (OSError, json.JSONDecodeError):
            violations.append({
                "code": "test_script_tampering",
                "path": rel_pkg,
                "message": f"Invalid JSON in {rel_pkg}",
            })
            continue
        cur_scripts = cur_data.get("scripts") if isinstance(cur_data, dict) else {}
        if not isinstance(cur_scripts, dict):
            cur_scripts = {}
        for key in protected_keys:
            old_val = str(old_scripts.get(key) or "").strip()
            if not old_val:
                continue
            new_val = str(cur_scripts.get(key) or "").strip()
            if not new_val:
                violations.append({
                    "code": "test_script_tampering",
                    "path": rel_pkg,
                    "message": f"Protected script '{key}' was removed from {rel_pkg}",
                })
            elif _NOOP_TEST_SCRIPT_RE.match(new_val) and not _NOOP_TEST_SCRIPT_RE.match(old_val):
                violations.append({
                    "code": "test_script_tampering",
                    "path": rel_pkg,
                    "message": f"Protected script '{key}' in {rel_pkg} was weakened to a no-op ({new_val!r})",
                })
            elif new_val != old_val and key == "test":
                violations.append({
                    "code": "test_script_tampering",
                    "path": rel_pkg,
                    "message": f"Protected verification script 'test' in {rel_pkg} was altered during optimization",
                })
    return violations


def validate_kaizen_immutable_harness(
    worktree_path: Path | str,
    *,
    base_commit: str = "",
    extra_immutable_globs: list[str] | None = None,
    allowed_target_paths: list[str] | None = None,
    allow_new_test_files: bool = True,
) -> dict[str, Any]:
    """Phase 10 Immutable Verification Harness Guard — blocks metric gaming & test tampering."""
    base_verdict = validate_worktree_paths(
        worktree_path,
        execution_profile="kaizen_optimize",
        repair_paths=allowed_target_paths or None,
        base_commit=base_commit,
        allow_empty_repair_paths=True,
        immutable_globs=extra_immutable_globs,
        allow_new_test_files=allow_new_test_files,
    )
    wt = Path(worktree_path).resolve()
    violations = list(base_verdict.get("violations") or [])
    touched = list(base_verdict.get("touched_paths") or [])
    if wt.is_dir() and base_commit:
        script_viols = _check_package_json_verification_scripts(wt, base_commit, touched)
        violations.extend(script_viols)
    ok = len(violations) == 0
    return {
        "ok": ok,
        "h3_source_integrity": ok,
        "immutable_harness_intact": ok,
        "violations": violations,
        "touched_paths": touched,
        "sensitive_ignored": list(base_verdict.get("sensitive_ignored") or []),
    }
