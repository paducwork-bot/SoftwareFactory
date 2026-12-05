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

SENSITIVE_FILE_RE = re.compile(
    r"(^|/)(\.env(\..+)?|\.dev\.vars|credentials\.json|rclone\.conf|\.npmrc|\.pypirc|\.netrc|"
    r"id_rsa(\.pub)?|id_ed25519(\.pub)?|.*\.pem|.*\.key|.*\.p12|.*\.p8|.*\.pfx|.*\.jks|.*\.secret|.*\.session)$",
    re.IGNORECASE,
)
SAFE_EXAMPLE_RE = re.compile(r"\.(example|sample|template|dist)$", re.IGNORECASE)

TEST_PATH_RE = re.compile(
    r"(^|/)(__tests__|tests|test|e2e|spec)/|"
    r"\.(test|spec)\.[a-z0-9]+$|"
    r"(^|/)test_[^/]+\.py$|"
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
    if SAFE_EXAMPLE_RE.search(norm):
        return False
    return bool(SENSITIVE_FILE_RE.search(norm))


def is_test_or_verification_path(rel_posix: str) -> bool:
    norm = _strip_dot_slash(rel_posix)
    return bool(TEST_PATH_RE.search(norm))


def match_glob_or_prefix(rel_posix: str, pattern: str) -> bool:
    """Match a normalized POSIX relative path against a directory prefix or glob (`**` aware)."""
    norm = _strip_dot_slash(posixpath.normpath(rel_posix))
    pat = _strip_dot_slash((pattern or "").strip())
    if not pat:
        return False
    # Directory prefix ending with '/'
    if pat.endswith("/"):
        return norm == pat.rstrip("/") or norm.startswith(pat)
    # Exact file or directory prefix without wildcard
    if "*" not in pat and "?" not in pat and "[" not in pat:
        return norm == pat or norm.startswith(pat + "/")
    # Glob with '**' support
    if "**" in pat:
        regex_str = re.escape(pat)
        regex_str = regex_str.replace(r"\*\*/", "(?:.+/)?")
        regex_str = regex_str.replace(r"/\*\*", "(?:/.*)?")
        regex_str = regex_str.replace(r"\*\*", ".*")
        regex_str = regex_str.replace(r"\*", "[^/]*")
        regex_str = regex_str.replace(r"\?", "[^/]")
        return bool(re.match(f"^{regex_str}$", norm))
    return fnmatch.fnmatchcase(norm, pat)


def _matches_any(rel_posix: str, patterns: list[str]) -> bool:
    return any(match_glob_or_prefix(rel_posix, p) for p in patterns)


def validate_worktree_paths(
    worktree_path: Path | str,
    *,
    execution_profile: str,
    repair_paths: list[str] | None = None,
    allowed_repair_override: list[str] | None = None,
    declared_test_paths: list[str] | None = None,
    base_commit: str = "",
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

    allowed_fix = list(repair_paths or []) + list(allowed_repair_override or [])
    allowed_build = allowed_fix + list(declared_test_paths or [])

    all_entries = entries + committed_entries
    for entry in all_entries:
        xy = entry["xy"]
        rel_p = entry["path"]
        orig_p = entry.get("orig_path") or ""

        # Ignored entries ('!!'): ignore benign build/dep artifacts, FLAG sensitive ignored files!
        if xy == "!!":
            if _is_benign_build_path(rel_p):
                continue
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
                elif allowed_build and not _matches_any(p_raw, allowed_build):
                    _add_violation(
                        "outside_build_paths",
                        p_raw,
                        f"Modified path '{p_raw}' is outside declared build/test paths",
                    )

    ok = len(violations) == 0
    return {
        "ok": ok,
        "h3_source_integrity": ok,
        "violations": violations,
        "touched_paths": sorted(touched_paths),
        "sensitive_ignored": sorted(sensitive_ignored),
    }
