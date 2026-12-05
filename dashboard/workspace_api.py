#!/usr/bin/env python3
"""
SoftwareFactory — VS Code Workspace Backend API
===============================================
Provides strictly project-scoped filesystem, search, git, diagnostics, and
interactive command execution endpoints for the VS Code-like Workspace UI.

Security guarantees:
- Every path is resolved against a validated canonical project directory and
  verified with Path.relative_to() to prevent symlink / path traversal escapes.
- Secret files (.env*, *.pem, *.key, credentials, auth configs) are blocked
  from read/write/search.
- Terminal execution always anchors cwd inside the project root, preserves
  WD_BLACK environment variables, and enforces timeouts + output caps.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

SKIP_TREE_DIRS = {
    ".git",
    "node_modules",
    ".next",
    ".nuxt",
    ".svelte-kit",
    ".turbo",
    ".cache",
    ".venv",
    "venv",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    "dist",
    "build",
    "coverage",
    ".wrangler",
    ".pnpm",
    ".pnpm-store",
    "vendor",
    "target",
}

BLOCKED_PARTS = {
    ".git",
    "node_modules",
    ".pnpm",
    ".next",
    ".venv",
    "admin-data",
    "credentials",
    "Backups",
}

BLOCKED_FILENAMES = {
    "tool-connectors-config.json",
    "ai-cli-config.json",
    "ai-cli-runs.json",
    "dashboard-auth.json",
}

BLOCKED_SUFFIXES = {
    ".pem",
    ".key",
    ".p8",
    ".p12",
    ".pfx",
    ".jks",
    ".enc",
    ".session",
    ".keystore",
}

LANGUAGE_BY_EXT = {
    ".js": "javascript",
    ".mjs": "javascript",
    ".cjs": "javascript",
    ".jsx": "javascriptreact",
    ".ts": "typescript",
    ".tsx": "typescriptreact",
    ".py": "python",
    ".json": "json",
    ".jsonc": "jsonc",
    ".md": "markdown",
    ".mdx": "markdown",
    ".html": "html",
    ".htm": "html",
    ".css": "css",
    ".scss": "scss",
    ".less": "less",
    ".yaml": "yaml",
    ".yml": "yaml",
    ".toml": "toml",
    ".sh": "shellscript",
    ".bash": "shellscript",
    ".zsh": "shellscript",
    ".sql": "sql",
    ".rs": "rust",
    ".go": "go",
    ".java": "java",
    ".kt": "kotlin",
    ".swift": "swift",
    ".c": "c",
    ".h": "c",
    ".cpp": "cpp",
    ".hpp": "cpp",
    ".rb": "ruby",
    ".php": "php",
    ".xml": "xml",
    ".svg": "xml",
    ".dockerfile": "dockerfile",
    ".txt": "plaintext",
    ".ini": "ini",
    ".conf": "ini",
    ".gitignore": "ignore",
}

IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico", ".bmp"}

MAX_READ_BYTES = 1_500_000
MAX_SAVE_BYTES = 2_000_000
MAX_SEARCH_RESULTS = 200
MAX_TERM_OUTPUT_CHARS = 32_000


def detect_language(path: Path) -> str:
    name_l = path.name.lower()
    if name_l == "dockerfile" or name_l.startswith("dockerfile."):
        return "dockerfile"
    if name_l == "makefile":
        return "makefile"
    if name_l in (".gitignore", ".dockerignore", ".eslintignore"):
        return "ignore"
    return LANGUAGE_BY_EXT.get(path.suffix.lower(), "plaintext")


def is_blocked_relative_path(rel_parts: tuple[str, ...], name: str) -> bool:
    if BLOCKED_PARTS.intersection(rel_parts):
        return True
    if name.startswith(".env") and name not in (".env.example", ".env.sample", ".env.template"):
        return True
    if name in BLOCKED_FILENAMES:
        return True
    if Path(name).suffix.lower() in BLOCKED_SUFFIXES:
        return True
    return False


def resolve_project_path(
    proj_dir: Path,
    rel_path: str,
    *,
    allow_root: bool = False,
    must_exist: bool = True,
) -> tuple[Path | None, str | None]:
    """Resolve a relative path strictly inside proj_dir without escaping via symlinks or .."""
    root = proj_dir.resolve()
    clean = str(rel_path or "").strip().replace("\\", "/")
    if clean.startswith("/"):
        return None, "Absolute paths are not allowed"
    if "\x00" in clean:
        return None, "Invalid path"
    clean = clean.lstrip("./") if clean.startswith("./") else clean
    clean = clean.strip("/")

    if not clean:
        if allow_root:
            return root, None
        return None, "Path is required"

    parts = [p for p in clean.split("/") if p]
    if any(p in ("..", ".") for p in parts):
        return None, "Path traversal denied"

    candidate = root.joinpath(*parts)
    try:
        if must_exist:
            resolved = candidate.resolve(strict=True)
        else:
            # Resolve deepest existing ancestor to guard against symlinked parents
            parent = candidate.parent
            while not parent.exists() and parent != root and parent != parent.parent:
                parent = parent.parent
            resolved_parent = parent.resolve(strict=True)
            resolved_parent.relative_to(root)
            resolved = candidate.resolve(strict=False)
        rel = resolved.relative_to(root)
    except FileNotFoundError:
        return None, "Path not found"
    except (OSError, ValueError):
        return None, "Access denied"

    if rel.parts and is_blocked_relative_path(rel.parts, resolved.name):
        return None, "Access denied for protected file"
    return resolved, None


def _resolve_git_bin() -> str:
    for cand in (
        "/opt/homebrew/bin/git",
        "/Library/Developer/CommandLineTools/usr/bin/git",
        "/usr/local/bin/git",
    ):
        if os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand
    return shutil.which("git") or "git"


_GIT_BIN = _resolve_git_bin()


def _run_git(proj_dir: Path, args: list[str], timeout: int = 8) -> tuple[int, str, str]:
    try:
        proc = subprocess.run(
            [_GIT_BIN, *args],
            cwd=str(proj_dir),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout,
            env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
        )
        return proc.returncode, proc.stdout, proc.stderr
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError) as exc:
        return 1, "", str(exc)


def _git_status_map(proj_dir: Path) -> dict[str, str]:
    """Return map of rel_path -> compact git status code ('M', 'A', 'D', 'U', 'R')."""
    if not (proj_dir / ".git").exists():
        return {}
    rc, out, _ = _run_git(proj_dir, ["status", "--porcelain=v1", "-uall"], timeout=5)
    if rc != 0:
        return {}
    mapping: dict[str, str] = {}
    for line in out.splitlines():
        if len(line) < 4:
            continue
        xy = line[:2]
        fpath = line[3:].strip()
        if " -> " in fpath:
            fpath = fpath.split(" -> ", 1)[1].strip()
        fpath = fpath.strip('"')
        if xy == "??":
            code = "U"
        elif "D" in xy:
            code = "D"
        elif "A" in xy:
            code = "A"
        elif "R" in xy:
            code = "R"
        else:
            code = "M"
        mapping[fpath] = code
    return mapping


def _folder_git_indicator(folder_rel: str, git_map: dict[str, str]) -> str:
    if not git_map:
        return ""
    prefix = f"{folder_rel}/"
    has_u = False
    for k, v in git_map.items():
        if k.startswith(prefix):
            if v in ("M", "D", "R", "A"):
                return "M"
            if v == "U":
                has_u = True
    return "U" if has_u else ""


def workspace_tree(
    proj_dir: Path,
    rel_path: str = "",
    *,
    depth: int = 2,
    include_hidden: bool = True,
) -> dict[str, Any]:
    depth = max(1, min(4, int(depth or 2)))
    target, err = resolve_project_path(proj_dir, rel_path, allow_root=True, must_exist=True)
    if err or target is None:
        return {"ok": False, "error": err or "Invalid path"}
    if not target.is_dir():
        return {"ok": False, "error": "Not a directory"}

    root = proj_dir.resolve()
    git_map = _git_status_map(root)

    def _scan_dir(cur: Path, cur_depth: int) -> list[dict[str, Any]]:
        entries: list[dict[str, Any]] = []
        try:
            items = list(cur.iterdir())
        except OSError:
            return entries

        dirs: list[Path] = []
        files: list[Path] = []
        for item in items:
            name = item.name
            if name == ".DS_Store":
                continue
            if not include_hidden and name.startswith("."):
                continue
            if name == ".git":
                continue
            try:
                is_dir = item.is_dir()
            except OSError:
                continue
            if is_dir:
                dirs.append(item)
            else:
                files.append(item)

        dirs.sort(key=lambda p: p.name.lower())
        files.sort(key=lambda p: p.name.lower())

        for d in dirs:
            rel = d.relative_to(root).as_posix()
            skipped = d.name in SKIP_TREE_DIRS or d.name.startswith(".chrome-")
            node: dict[str, Any] = {
                "name": d.name,
                "path": rel,
                "kind": "dir",
                "ignored": skipped,
                "git": "" if skipped else _folder_git_indicator(rel, git_map),
                "has_children": True,
            }
            if not skipped and cur_depth < depth:
                children = _scan_dir(d, cur_depth + 1)
                node["children"] = children
                node["has_children"] = len(children) > 0
                node["loaded"] = True
            else:
                node["loaded"] = False
            entries.append(node)

        for f in files:
            rel = f.relative_to(root).as_posix()
            blocked = is_blocked_relative_path(f.relative_to(root).parts, f.name)
            try:
                st = f.stat()
                size = st.st_size
                mtime_ms = int(st.st_mtime * 1000)
            except OSError:
                size = 0
                mtime_ms = 0
            entries.append({
                "name": f.name,
                "path": rel,
                "kind": "file",
                "size": size,
                "mtime_ms": mtime_ms,
                "language": detect_language(f),
                "git": git_map.get(rel, ""),
                "protected": blocked,
            })
        return entries

    nodes = _scan_dir(target, 1)
    rel_out = "" if target == root else target.relative_to(root).as_posix()
    return {
        "ok": True,
        "path": rel_out,
        "entries": nodes,
    }


def workspace_read_file(proj_dir: Path, rel_path: str) -> dict[str, Any]:
    target, err = resolve_project_path(proj_dir, rel_path, allow_root=False, must_exist=True)
    if err or target is None:
        return {"ok": False, "error": err or "File not found"}
    if not target.is_file():
        return {"ok": False, "error": "Not a file"}

    root = proj_dir.resolve()
    rel = target.relative_to(root).as_posix()
    st = target.stat()
    size = st.st_size
    mtime_ms = int(st.st_mtime * 1000)
    suffix = target.suffix.lower()

    if suffix in IMAGE_SUFFIXES:
        return {
            "ok": True,
            "path": rel,
            "name": target.name,
            "size": size,
            "mtime_ms": mtime_ms,
            "language": "image",
            "binary": True,
            "readonly": True,
            "content": "",
            "message": f"Binary image file ({size:,} bytes)",
        }

    raw = target.read_bytes()
    sample = raw[:4096]
    if b"\x00" in sample:
        return {
            "ok": True,
            "path": rel,
            "name": target.name,
            "size": size,
            "mtime_ms": mtime_ms,
            "language": "binary",
            "binary": True,
            "readonly": True,
            "content": "",
            "message": f"Binary file ({size:,} bytes) cannot be displayed in text editor.",
        }

    truncated = len(raw) > MAX_READ_BYTES
    text = raw[:MAX_READ_BYTES].decode("utf-8", errors="replace")
    eol = "CRLF" if "\r\n" in text else "LF"
    line_count = text.count("\n") + 1 if text else 1

    return {
        "ok": True,
        "path": rel,
        "name": target.name,
        "content": text,
        "size": size,
        "mtime_ms": mtime_ms,
        "language": detect_language(target),
        "eol": eol,
        "encoding": "UTF-8",
        "line_count": line_count,
        "truncated": truncated,
        "binary": False,
        "readonly": truncated,
    }


def workspace_save_file(
    proj_dir: Path,
    rel_path: str,
    content: str,
    *,
    expected_mtime_ms: int | None = None,
) -> dict[str, Any]:
    target, err = resolve_project_path(proj_dir, rel_path, allow_root=False, must_exist=False)
    if err or target is None:
        return {"ok": False, "error": err or "Invalid path"}
    if target.is_dir():
        return {"ok": False, "error": "Target is a directory"}

    encoded = str(content if content is not None else "").encode("utf-8")
    if len(encoded) > MAX_SAVE_BYTES:
        return {"ok": False, "error": f"File exceeds {MAX_SAVE_BYTES // 1024} KiB write limit"}

    if expected_mtime_ms is not None and target.exists():
        cur_mtime = int(target.stat().st_mtime * 1000)
        if abs(cur_mtime - int(expected_mtime_ms)) > 1500:
            return {
                "ok": False,
                "conflict": True,
                "current_mtime_ms": cur_mtime,
                "error": "File changed on disk since opened. Reload or force save.",
            }

    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target.parent / f".{target.name}.sf-tmp-{os.getpid()}"
    try:
        tmp_path.write_bytes(encoded)
        os.replace(tmp_path, target)
    except OSError as exc:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        return {"ok": False, "error": str(exc)}

    st = target.stat()
    rel = target.relative_to(proj_dir.resolve()).as_posix()
    return {
        "ok": True,
        "path": rel,
        "size": st.st_size,
        "mtime_ms": int(st.st_mtime * 1000),
        "line_count": content.count("\n") + 1 if content else 1,
    }


def workspace_create_entry(
    proj_dir: Path,
    rel_path: str,
    *,
    kind: str = "file",
    content: str = "",
) -> dict[str, Any]:
    target, err = resolve_project_path(proj_dir, rel_path, allow_root=False, must_exist=False)
    if err or target is None:
        return {"ok": False, "error": err or "Invalid path"}
    if target.exists():
        return {"ok": False, "error": "File or folder already exists"}

    try:
        if kind == "folder" or kind == "dir":
            target.mkdir(parents=True, exist_ok=False)
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(str(content or ""), encoding="utf-8")
    except OSError as exc:
        return {"ok": False, "error": str(exc)}

    rel = target.relative_to(proj_dir.resolve()).as_posix()
    return {"ok": True, "path": rel, "kind": "dir" if target.is_dir() else "file"}


def workspace_rename_entry(proj_dir: Path, old_rel: str, new_rel: str) -> dict[str, Any]:
    src, err1 = resolve_project_path(proj_dir, old_rel, allow_root=False, must_exist=True)
    if err1 or src is None:
        return {"ok": False, "error": err1 or "Source not found"}
    dst, err2 = resolve_project_path(proj_dir, new_rel, allow_root=False, must_exist=False)
    if err2 or dst is None:
        return {"ok": False, "error": err2 or "Invalid destination"}
    if dst.exists():
        return {"ok": False, "error": "Destination already exists"}
    try:
        dst.parent.mkdir(parents=True, exist_ok=True)
        src.rename(dst)
    except OSError as exc:
        return {"ok": False, "error": str(exc)}
    root = proj_dir.resolve()
    return {
        "ok": True,
        "old_path": old_rel,
        "new_path": dst.relative_to(root).as_posix(),
    }


def workspace_delete_entry(proj_dir: Path, rel_path: str) -> dict[str, Any]:
    target, err = resolve_project_path(proj_dir, rel_path, allow_root=False, must_exist=True)
    if err or target is None:
        return {"ok": False, "error": err or "Path not found"}
    root = proj_dir.resolve()
    if target == root:
        return {"ok": False, "error": "Cannot delete project root"}
    try:
        if target.is_dir():
            shutil.rmtree(target)
        else:
            target.unlink()
    except OSError as exc:
        return {"ok": False, "error": str(exc)}
    return {"ok": True, "path": rel_path}


def workspace_search(
    proj_dir: Path,
    query: str,
    *,
    case_sensitive: bool = False,
    use_regex: bool = False,
    file_glob: str = "",
    limit: int = MAX_SEARCH_RESULTS,
) -> dict[str, Any]:
    q = str(query or "")
    if not q.strip():
        return {"ok": True, "query": q, "matches": [], "truncated": False, "files_matched": 0}
    limit = max(1, min(MAX_SEARCH_RESULTS, int(limit or MAX_SEARCH_RESULTS)))
    root = proj_dir.resolve()

    flags = 0 if case_sensitive else re.IGNORECASE
    try:
        pattern = re.compile(q if use_regex else re.escape(q), flags)
    except re.error as exc:
        return {"ok": False, "error": f"Invalid regex: {exc}"}

    matches: list[dict[str, Any]] = []
    truncated = False
    files_seen: set[str] = set()

    rg_bin = shutil.which("rg")
    if rg_bin:
        cmd = [
            rg_bin,
            "--json",
            "--max-filesize",
            "512K",
            "--max-count",
            "25",
            "--glob",
            "!.git",
            "--glob",
            "!node_modules",
            "--glob",
            "!.next",
            "--glob",
            "!.venv",
            "--glob",
            "!dist",
            "--glob",
            "!build",
            "--glob",
            "!.env*",
            "--glob",
            "!*.pem",
            "--glob",
            "!*.key",
        ]
        if not case_sensitive:
            cmd.append("--ignore-case")
        if not use_regex:
            cmd.append("--fixed-strings")
        if file_glob.strip():
            cmd.extend(["--glob", file_glob.strip()])
        cmd.extend(["--", q, "."])
        try:
            proc = subprocess.run(
                cmd,
                cwd=str(root),
                capture_output=True,
                text=True,
                timeout=8,
            )
            for line in proc.stdout.splitlines():
                if not line.startswith("{"):
                    continue
                try:
                    ev = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if ev.get("type") != "match":
                    continue
                data = ev.get("data") or {}
                raw_path = (data.get("path") or {}).get("text") or ""
                rel = raw_path.lstrip("./")
                if not rel or is_blocked_relative_path(tuple(rel.split("/")), Path(rel).name):
                    continue
                line_num = int(data.get("line_number") or 1)
                line_text = ((data.get("lines") or {}).get("text") or "").rstrip("\r\n")
                submatches = data.get("submatches") or []
                col = int(submatches[0].get("start", 0)) + 1 if submatches else 1
                files_seen.add(rel)
                matches.append({
                    "path": rel,
                    "line": line_num,
                    "col": col,
                    "text": line_text[:240],
                })
                if len(matches) >= limit:
                    truncated = True
                    break
            return {
                "ok": True,
                "query": q,
                "matches": matches,
                "files_matched": len(files_seen),
                "truncated": truncated,
            }
        except (subprocess.TimeoutExpired, OSError):
            pass

    # Pure-Python fallback
    import fnmatch

    glob_pat = file_glob.strip()
    for dp, dnames, fnames in os.walk(root):
        dnames[:] = sorted(d for d in dnames if d not in SKIP_TREE_DIRS and not d.startswith(".chrome-"))
        for fn in sorted(fnames):
            full = Path(dp) / fn
            rel = full.relative_to(root).as_posix()
            if is_blocked_relative_path(tuple(rel.split("/")), fn):
                continue
            if glob_pat and not (fnmatch.fnmatch(fn, glob_pat) or fnmatch.fnmatch(rel, glob_pat)):
                continue
            try:
                if full.stat().st_size > 512_000:
                    continue
                raw = full.read_bytes()
                if b"\x00" in raw[:1024]:
                    continue
                text = raw.decode("utf-8", errors="ignore")
            except OSError:
                continue
            file_hits = 0
            for idx, line_text in enumerate(text.splitlines(), start=1):
                m = pattern.search(line_text)
                if m:
                    files_seen.add(rel)
                    matches.append({
                        "path": rel,
                        "line": idx,
                        "col": m.start() + 1,
                        "text": line_text[:240],
                    })
                    file_hits += 1
                    if len(matches) >= limit:
                        truncated = True
                        break
                    if file_hits >= 25:
                        break
            if truncated:
                break
        if truncated:
            break

    return {
        "ok": True,
        "query": q,
        "matches": matches,
        "files_matched": len(files_seen),
        "truncated": truncated,
    }


def workspace_git_status(proj_dir: Path) -> dict[str, Any]:
    root = proj_dir.resolve()
    if not (root / ".git").exists():
        return {
            "ok": True,
            "is_git": False,
            "branch": "",
            "ahead": 0,
            "behind": 0,
            "changes": [],
            "commits": [],
        }

    rc_b, out_b, _ = _run_git(root, ["rev-parse", "--abbrev-ref", "HEAD"])
    branch = out_b.strip() if rc_b == 0 else "HEAD"

    ahead = 0
    behind = 0
    rc_ab, out_ab, _ = _run_git(root, ["rev-list", "--left-right", "--count", "HEAD...@{upstream}"])
    if rc_ab == 0 and out_ab.strip():
        parts = out_ab.strip().split()
        if len(parts) == 2:
            try:
                ahead = int(parts[0])
                behind = int(parts[1])
            except ValueError:
                pass

    rc_s, out_s, _ = _run_git(root, ["status", "--porcelain=v1", "-uall"])
    changes: list[dict[str, Any]] = []
    if rc_s == 0:
        for line in out_s.splitlines():
            if len(line) < 4:
                continue
            x, y = line[0], line[1]
            fpath = line[3:].strip()
            if " -> " in fpath:
                fpath = fpath.split(" -> ", 1)[1].strip()
            fpath = fpath.strip('"')
            if is_blocked_relative_path(tuple(fpath.split("/")), Path(fpath).name):
                continue
            code = "U" if (x == "?" and y == "?") else (y if y != " " else x)
            changes.append({
                "path": fpath,
                "code": code,
                "staged": x not in (" ", "?"),
                "unstaged": y != " ",
            })

    rc_l, out_l, _ = _run_git(
        root,
        ["log", "-n", "25", "--pretty=format:%h%x1f%s%x1f%an%x1f%ar%x1f%aI"],
    )
    commits: list[dict[str, Any]] = []
    if rc_l == 0:
        for line in out_l.splitlines():
            cols = line.split("\x1f")
            if len(cols) >= 5:
                commits.append({
                    "hash": cols[0],
                    "subject": cols[1],
                    "author": cols[2],
                    "relative": cols[3],
                    "iso": cols[4],
                })

    return {
        "ok": True,
        "is_git": True,
        "branch": branch,
        "ahead": ahead,
        "behind": behind,
        "changes": changes,
        "commits": commits,
    }


def workspace_git_file_log(proj_dir: Path, rel_path: str, limit: int = 15) -> dict[str, Any]:
    root = proj_dir.resolve()
    if not (root / ".git").exists():
        return {"ok": True, "commits": []}
    target, err = resolve_project_path(root, rel_path, allow_root=False, must_exist=False)
    if err or target is None:
        return {"ok": False, "error": err or "Invalid path"}
    rel = target.relative_to(root).as_posix()
    rc, out, _ = _run_git(
        root,
        ["log", f"-n{max(1, min(30, limit))}", "--pretty=format:%h%x1f%s%x1f%an%x1f%ar%x1f%aI", "--", rel],
    )
    commits: list[dict[str, Any]] = []
    if rc == 0:
        for line in out.splitlines():
            cols = line.split("\x1f")
            if len(cols) >= 5:
                commits.append({
                    "hash": cols[0],
                    "subject": cols[1],
                    "author": cols[2],
                    "relative": cols[3],
                    "iso": cols[4],
                })
    return {"ok": True, "path": rel, "commits": commits}


def workspace_git_diff(proj_dir: Path, rel_path: str) -> dict[str, Any]:
    root = proj_dir.resolve()
    if not (root / ".git").exists():
        return {"ok": False, "error": "Not a git repository"}
    target, err = resolve_project_path(root, rel_path, allow_root=False, must_exist=False)
    if err or target is None:
        return {"ok": False, "error": err or "Invalid path"}
    rel = target.relative_to(root).as_posix()

    rc, out, _ = _run_git(root, ["diff", "HEAD", "--", rel])
    if not out.strip() and target.is_file():
        # Possibly an untracked file — show synthetic added diff
        try:
            text = target.read_text(encoding="utf-8", errors="replace")[:200_000]
            lines = text.splitlines()
            diff_lines = [f"--- /dev/null", f"+++ b/{rel}", f"@@ -0,0 +1,{len(lines)} @@"]
            diff_lines.extend(f"+{ln}" for ln in lines[:1200])
            out = "\n".join(diff_lines)
        except OSError:
            out = ""
    return {
        "ok": True,
        "path": rel,
        "diff": out[:400_000],
    }


def workspace_terminal_exec(
    proj_dir: Path,
    command: str,
    *,
    rel_cwd: str = "",
    timeout: int = 25,
) -> dict[str, Any]:
    cmd_str = str(command or "").strip()
    if not cmd_str:
        return {"ok": False, "error": "Empty command"}
    if len(cmd_str) > 4000:
        return {"ok": False, "error": "Command too long"}

    root = proj_dir.resolve()
    cwd_path, err = resolve_project_path(root, rel_cwd, allow_root=True, must_exist=True)
    if err or cwd_path is None or not cwd_path.is_dir():
        cwd_path = root

    # Handle pure `cd <target>` commands cleanly while locking inside project root
    cd_match = re.match(r"^cd(?:\s+(.*))?$", cmd_str)
    if cd_match and not any(op in cmd_str for op in ("&&", "||", ";", "|", "\n")):
        raw_arg = (cd_match.group(1) or "").strip().strip('"').strip("'")
        if not raw_arg or raw_arg == "~":
            new_cwd = root
        else:
            cand = (cwd_path / raw_arg).resolve()
            try:
                cand.relative_to(root)
            except ValueError:
                return {
                    "ok": True,
                    "exit_code": 1,
                    "stdout": "",
                    "stderr": f"cd: blocked — cannot leave project workspace ({root.name})\n",
                    "cwd": "" if cwd_path == root else cwd_path.relative_to(root).as_posix(),
                }
            if not cand.is_dir():
                return {
                    "ok": True,
                    "exit_code": 1,
                    "stdout": "",
                    "stderr": f"cd: no such directory: {raw_arg}\n",
                    "cwd": "" if cwd_path == root else cwd_path.relative_to(root).as_posix(),
                }
            new_cwd = cand
        return {
            "ok": True,
            "exit_code": 0,
            "stdout": "",
            "stderr": "",
            "cwd": "" if new_cwd == root else new_cwd.relative_to(root).as_posix(),
        }

    # Preserve WD_BLACK environment if present
    env = dict(os.environ)
    wd_env_script = Path("/Volumes/WD_BLACK/System/Scripts/wd_black_env.sh")
    shell_cmd = cmd_str
    if wd_env_script.is_file():
        shell_cmd = f'source "{wd_env_script}" >/dev/null 2>&1 || true; {cmd_str}'

    timeout_s = max(2, min(60, int(timeout or 25)))
    try:
        proc = subprocess.run(
            ["/bin/zsh", "-c", shell_cmd],
            cwd=str(cwd_path),
            capture_output=True,
            text=True,
            timeout=timeout_s,
            env=env,
        )
        stdout = (proc.stdout or "")[:MAX_TERM_OUTPUT_CHARS]
        stderr = (proc.stderr or "")[:MAX_TERM_OUTPUT_CHARS]
        return {
            "ok": True,
            "exit_code": proc.returncode,
            "stdout": stdout,
            "stderr": stderr,
            "cwd": "" if cwd_path == root else cwd_path.relative_to(root).as_posix(),
        }
    except subprocess.TimeoutExpired as exc:
        out_t = (exc.stdout.decode("utf-8", errors="replace") if isinstance(exc.stdout, bytes) else (exc.stdout or ""))
        err_t = (exc.stderr.decode("utf-8", errors="replace") if isinstance(exc.stderr, bytes) else (exc.stderr or ""))
        return {
            "ok": True,
            "exit_code": 124,
            "stdout": out_t[:MAX_TERM_OUTPUT_CHARS],
            "stderr": (err_t + f"\n[Timed out after {timeout_s}s]")[:MAX_TERM_OUTPUT_CHARS],
            "cwd": "" if cwd_path == root else cwd_path.relative_to(root).as_posix(),
            "timed_out": True,
        }
    except OSError as exc:
        return {"ok": False, "error": str(exc)}
