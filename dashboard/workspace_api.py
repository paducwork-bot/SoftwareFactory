#!/usr/bin/env python3
"""
SoftwareFactory — VS Code Workspace Backend API
===============================================
Provides strictly project-scoped filesystem, search, git, diagnostics, and
interactive command execution endpoints for the VS Code-like Workspace UI.

Security guarantees:
- Every path is resolved against a validated canonical project directory and
  verified with Path.relative_to() to prevent symlink / path traversal escapes.
- `.env*` files are readable/editable in the Workspace Editor (matching VS Code)
  while remaining excluded from global search; keys/certs/auth configs
  (*.pem, *.key, credentials, dashboard-auth.json) stay blocked everywhere.
- Terminal execution always anchors cwd inside the project root, preserves
  WD_BLACK environment variables, and enforces timeouts + output caps.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import signal
import stat
import subprocess
import threading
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
    "chrome-profiles",
}

BLOCKED_FILENAMES = {
    "tool-connectors-config.json",
    "ai-cli-config.json",
    "ai-cli-runs.json",
    "dashboard-auth.json",
    "web-qa-accounts.json",
    "credentials.json",
    "rclone.conf",
    "id_rsa",
    "id_ed25519",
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
    if name_l == ".env" or name_l.startswith(".env."):
        return "dotenv"
    if name_l == "dockerfile" or name_l.startswith("dockerfile."):
        return "dockerfile"
    if name_l == "makefile":
        return "makefile"
    if name_l in (".gitignore", ".dockerignore", ".eslintignore"):
        return "ignore"
    return LANGUAGE_BY_EXT.get(path.suffix.lower(), "plaintext")


def is_env_secret_name(name: str) -> bool:
    low = name.lower()
    return low.startswith(".env") and low not in (
        ".env.example",
        ".env.sample",
        ".env.template",
    )


def is_blocked_relative_path(rel_parts: tuple[str, ...], name: str) -> bool:
    if BLOCKED_PARTS.intersection(rel_parts):
        return True
    if any(str(part).startswith(".chrome-") for part in rel_parts):
        return True
    if name in BLOCKED_FILENAMES:
        return True
    if Path(name).suffix.lower() in BLOCKED_SUFFIXES:
        return True
    return False


def _strip_dot_slash(s: str) -> str:
    while s.startswith("./"):
        s = s[2:]
    return s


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
    clean = _strip_dot_slash(clean)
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


def _resolve_entry_nofollow(
    proj_dir: Path,
    rel_path: str,
    *,
    must_exist: bool = True,
) -> tuple[Path | None, str | None]:
    """Resolve parent dir strictly inside proj_dir without following a leaf symlink."""
    root = proj_dir.resolve()
    clean = str(rel_path or "").strip().replace("\\", "/")
    if clean.startswith("/"):
        return None, "Absolute paths are not allowed"
    if "\x00" in clean:
        return None, "Invalid path"
    clean = _strip_dot_slash(clean).strip("/")
    if not clean:
        return None, "Path is required"
    parts = [p for p in clean.split("/") if p]
    if any(p in ("..", ".") for p in parts):
        return None, "Path traversal denied"

    candidate = root.joinpath(*parts)
    try:
        parent = candidate.parent
        if must_exist:
            resolved_parent = parent.resolve(strict=True)
            resolved_parent.relative_to(root)
            target = resolved_parent / parts[-1]
            if not target.exists() and not target.is_symlink():
                return None, "Path not found"
        else:
            anc = parent
            while not anc.exists() and anc != root and anc != anc.parent:
                anc = anc.parent
            resolved_anc = anc.resolve(strict=True)
            resolved_anc.relative_to(root)
            resolved_parent = parent.resolve(strict=False)
            resolved_parent.relative_to(root)
            target = resolved_parent / parts[-1]
        rel = target.relative_to(root)
    except FileNotFoundError:
        return None, "Path not found"
    except (OSError, ValueError):
        return None, "Access denied"

    if rel.parts and is_blocked_relative_path(rel.parts, target.name):
        return None, "Access denied for protected file"
    return target, None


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
_RG_BIN = shutil.which("rg")
_GIT_STATUS_MAP_LOCK = threading.Lock()
_GIT_STATUS_MAP_CACHE: dict[str, tuple[float, dict[str, str], dict[str, str]]] = {}
_GIT_STATUS_MAP_TTL = 2.5


def _invalidate_git_status_cache(proj_dir: Path) -> None:
    key = str(proj_dir.resolve())
    with _GIT_STATUS_MAP_LOCK:
        _GIT_STATUS_MAP_CACHE.pop(key, None)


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


def _precompute_folder_git_map(git_map: dict[str, str]) -> dict[str, str]:
    """Build folder_rel -> 'M' | 'U' in O(G * depth) once instead of O(D * G) per-folder scans."""
    folder_map: dict[str, str] = {}
    for fpath, code in git_map.items():
        if "/" not in fpath:
            continue
        is_mod = code in ("M", "D", "R", "A")
        idx = fpath.rfind("/")
        while idx > 0:
            folder = fpath[:idx]
            prev = folder_map.get(folder)
            if is_mod:
                if prev == "M":
                    break
                folder_map[folder] = "M"
            elif prev is None and code == "U":
                folder_map[folder] = "U"
            idx = folder.rfind("/")
    return folder_map


def _git_status_map_with_folders(proj_dir: Path) -> tuple[dict[str, str], dict[str, str]]:
    """Return cached (file_git_map, folder_git_map) with 2.5s TTL so lazy folder expansion is instant."""
    if not (proj_dir / ".git").exists():
        return {}, {}
    key = str(proj_dir)
    now = __import__("time").monotonic()
    with _GIT_STATUS_MAP_LOCK:
        hit = _GIT_STATUS_MAP_CACHE.get(key)
        if hit and (now - hit[0]) < _GIT_STATUS_MAP_TTL:
            return hit[1], hit[2]
    rc, out, _ = _run_git(proj_dir, ["status", "--porcelain=v1", "-uall"], timeout=5)
    if rc != 0:
        return {}, {}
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
    fmap = _precompute_folder_git_map(mapping)
    with _GIT_STATUS_MAP_LOCK:
        _GIT_STATUS_MAP_CACHE[key] = (__import__("time").monotonic(), mapping, fmap)
        if len(_GIT_STATUS_MAP_CACHE) > 32:
            _GIT_STATUS_MAP_CACHE.pop(next(iter(_GIT_STATUS_MAP_CACHE)), None)
    return mapping, fmap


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
    root_str = str(root)
    root_prefix = root_str + os.sep
    git_map, folder_git_map = _git_status_map_with_folders(root)

    def _scan_dir(cur: Path, cur_depth: int) -> list[dict[str, Any]]:
        entries: list[dict[str, Any]] = []
        dirs: list[tuple[str, str]] = []
        files: list[tuple[str, str, os.DirEntry]] = []
        try:
            with os.scandir(cur) as it:
                for de in it:
                    name = de.name
                    if name == ".DS_Store" or name == ".git":
                        continue
                    if not include_hidden and name.startswith("."):
                        continue
                    try:
                        if de.is_symlink():
                            resolved_item = Path(de.path).resolve(strict=True)
                            rel_res = resolved_item.relative_to(root)
                            if rel_res.parts and is_blocked_relative_path(rel_res.parts, resolved_item.name):
                                continue
                            if resolved_item.is_dir():
                                continue
                            files.append((name, de.path, de))
                            continue
                        if de.is_dir(follow_symlinks=False):
                            dirs.append((name, de.path))
                        else:
                            files.append((name, de.path, de))
                    except (OSError, ValueError):
                        continue
        except OSError:
            return entries

        dirs.sort(key=lambda t: t[0].lower())
        files.sort(key=lambda t: t[0].lower())

        for dname, dpath in dirs:
            rel = dpath[len(root_prefix):].replace(os.sep, "/") if dpath.startswith(root_prefix) else Path(dpath).relative_to(root).as_posix()
            skipped = dname in SKIP_TREE_DIRS or dname.startswith(".chrome-")
            node: dict[str, Any] = {
                "name": dname,
                "path": rel,
                "kind": "dir",
                "ignored": skipped,
                "git": "" if skipped else folder_git_map.get(rel, ""),
                "has_children": True,
            }
            if not skipped and cur_depth < depth:
                children = _scan_dir(Path(dpath), cur_depth + 1)
                node["children"] = children
                node["has_children"] = len(children) > 0
                node["loaded"] = True
            else:
                node["loaded"] = False
            entries.append(node)

        for fname, fpath, de in files:
            rel = fpath[len(root_prefix):].replace(os.sep, "/") if fpath.startswith(root_prefix) else Path(fpath).relative_to(root).as_posix()
            blocked = is_blocked_relative_path(tuple(rel.split("/")), fname)
            try:
                st = de.stat(follow_symlinks=True)
                size = st.st_size
                mtime_ms = int(st.st_mtime * 1000)
            except OSError:
                size = 0
                mtime_ms = 0
            entries.append({
                "name": fname,
                "path": rel,
                "kind": "file",
                "size": size,
                "mtime_ms": mtime_ms,
                "language": detect_language(Path(fname)),
                "git": git_map.get(rel, ""),
                "protected": blocked,
                "sensitive": is_env_secret_name(fname),
            })
        return entries

    nodes = _scan_dir(target, 1)
    rel_out = "" if target == root else target.relative_to(root).as_posix()
    return {
        "ok": True,
        "path": rel_out,
        "root_path": str(root),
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
    try:
        st = target.stat()
    except OSError as exc:
        return {"ok": False, "error": str(exc)}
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

    try:
        with target.open("rb") as fh:
            raw = fh.read(MAX_READ_BYTES + 1)
    except OSError as exc:
        return {"ok": False, "error": str(exc)}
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
        "sensitive": is_env_secret_name(target.name),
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

    prev_mode: int | None = None
    if target.exists():
        try:
            prev_mode = stat.S_IMODE(target.stat().st_mode)
        except OSError:
            prev_mode = None

    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target.parent / f".{target.name}.sf-tmp-{os.getpid()}-{threading.get_ident()}"
    try:
        tmp_path.write_bytes(encoded)
        if prev_mode is not None:
            try:
                os.chmod(tmp_path, prev_mode)
            except OSError:
                pass
        os.replace(tmp_path, target)
    except OSError as exc:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        return {"ok": False, "error": str(exc)}

    st = target.stat()
    _invalidate_git_status_cache(proj_dir)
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

    _invalidate_git_status_cache(proj_dir)
    rel = target.relative_to(proj_dir.resolve()).as_posix()
    return {"ok": True, "path": rel, "kind": "dir" if target.is_dir() else "file"}


def workspace_rename_entry(proj_dir: Path, old_rel: str, new_rel: str) -> dict[str, Any]:
    src, err1 = _resolve_entry_nofollow(proj_dir, old_rel, must_exist=True)
    if err1 or src is None:
        return {"ok": False, "error": err1 or "Source not found"}
    dst, err2 = _resolve_entry_nofollow(proj_dir, new_rel, must_exist=False)
    if err2 or dst is None:
        return {"ok": False, "error": err2 or "Invalid destination"}
    if dst.exists() or dst.is_symlink():
        return {"ok": False, "error": "Destination already exists"}
    if src.is_dir() and not src.is_symlink():
        try:
            dst.resolve(strict=False).relative_to(src.resolve(strict=True))
            return {"ok": False, "error": "Cannot move folder into itself"}
        except ValueError:
            pass
    try:
        dst.parent.mkdir(parents=True, exist_ok=True)
        src.rename(dst)
    except OSError as exc:
        return {"ok": False, "error": str(exc)}
    _invalidate_git_status_cache(proj_dir)
    root = proj_dir.resolve()
    return {
        "ok": True,
        "old_path": old_rel,
        "new_path": dst.relative_to(root).as_posix(),
    }


def _next_copy_destination(target_dir: Path, base_name: str, *, is_dir: bool) -> Path | None:
    first = target_dir / base_name
    if not first.exists() and not first.is_symlink():
        return first
    if is_dir or base_name.startswith(".") or "." not in base_name:
        stem, suffix = base_name, ""
    else:
        p = Path(base_name)
        stem, suffix = p.stem, p.suffix
    for idx in range(1, 1000):
        cand_name = f"{stem} copy{suffix}" if idx == 1 else f"{stem} copy {idx}{suffix}"
        cand = target_dir / cand_name
        if not cand.exists() and not cand.is_symlink():
            return cand
    return None


def workspace_copy_entry(
    proj_dir: Path,
    src_rel: str,
    dst_rel: str = "",
    *,
    dest_dir: str = "",
) -> dict[str, Any]:
    root = proj_dir.resolve()
    src, err1 = _resolve_entry_nofollow(proj_dir, src_rel, must_exist=True)
    if err1 or src is None:
        return {"ok": False, "error": err1 or "Source not found"}
    if src == root:
        return {"ok": False, "error": "Cannot copy project root"}
    if src.is_symlink():
        try:
            resolved_src = src.resolve(strict=True)
            rel_res = resolved_src.relative_to(root)
        except (OSError, ValueError):
            return {"ok": False, "error": "Access denied"}
        if rel_res.parts and is_blocked_relative_path(rel_res.parts, resolved_src.name):
            return {"ok": False, "error": "Access denied for protected file"}

    is_dir = src.is_dir() and not src.is_symlink()

    if str(dst_rel or "").strip():
        dst, err2 = _resolve_entry_nofollow(proj_dir, dst_rel, must_exist=False)
        if err2 or dst is None:
            return {"ok": False, "error": err2 or "Invalid destination"}
        if dst.exists() or dst.is_symlink():
            return {"ok": False, "error": "Destination already exists"}
    else:
        target_dir, err_d = resolve_project_path(proj_dir, dest_dir, allow_root=True, must_exist=True)
        if err_d or target_dir is None or not target_dir.is_dir():
            return {"ok": False, "error": err_d or "Destination folder not found"}
        cand = _next_copy_destination(target_dir, src.name, is_dir=is_dir)
        if cand is None:
            return {"ok": False, "error": "Could not allocate unique copy name"}
        cand_rel = cand.relative_to(root).as_posix()
        dst, err2 = _resolve_entry_nofollow(proj_dir, cand_rel, must_exist=False)
        if err2 or dst is None:
            return {"ok": False, "error": err2 or "Invalid destination"}

    if is_dir:
        try:
            dst.resolve(strict=False).relative_to(src.resolve(strict=True))
            return {"ok": False, "error": "Cannot copy folder into itself"}
        except ValueError:
            pass
        max_copy_files = 2000
        seen = 0
        for dp, dnames, fnames in os.walk(src, followlinks=False):
            dnames[:] = [d for d in dnames if d not in BLOCKED_PARTS and not (Path(dp) / d).is_symlink()]
            seen += len(fnames)
            if seen > max_copy_files:
                return {"ok": False, "error": f"Folder too large to copy (> {max_copy_files} files)"}

        def _copy_ignore(cur_dir: str, names: list[str]) -> set[str]:
            ignored: set[str] = set()
            cur_p = Path(cur_dir)
            for nm in names:
                item = cur_p / nm
                if item.is_symlink():
                    ignored.add(nm)
                    continue
                try:
                    rel_parts = item.relative_to(root).parts
                except ValueError:
                    ignored.add(nm)
                    continue
                if is_blocked_relative_path(rel_parts, nm):
                    ignored.add(nm)
            return ignored

        try:
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copytree(src, dst, symlinks=False, ignore=_copy_ignore)
        except OSError as exc:
            return {"ok": False, "error": str(exc)}
    else:
        try:
            if src.stat().st_size > 50_000_000:
                return {"ok": False, "error": "File exceeds 50 MB copy limit"}
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
        except OSError as exc:
            return {"ok": False, "error": str(exc)}

    return {
        "ok": True,
        "old_path": src.relative_to(root).as_posix(),
        "new_path": dst.relative_to(root).as_posix(),
        "kind": "dir" if dst.is_dir() else "file",
    }


def workspace_delete_entry(proj_dir: Path, rel_path: str) -> dict[str, Any]:
    target, err = _resolve_entry_nofollow(proj_dir, rel_path, must_exist=True)
    if err or target is None:
        return {"ok": False, "error": err or "Path not found"}
    root = proj_dir.resolve()
    if target == root:
        return {"ok": False, "error": "Cannot delete project root"}
    try:
        if target.is_symlink():
            target.unlink()
        elif target.is_dir():
            shutil.rmtree(target)
        else:
            target.unlink()
    except OSError as exc:
        return {"ok": False, "error": str(exc)}
    _invalidate_git_status_cache(proj_dir)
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

    rg_bin = _RG_BIN
    if rg_bin:
        cmd = [
            rg_bin,
            "--json",
            "--max-filesize",
            "512K",
            "--max-count",
            "25",
        ]
        if not case_sensitive:
            cmd.append("--ignore-case")
        if not use_regex:
            cmd.append("--fixed-strings")
        if file_glob.strip():
            cmd.extend(["--glob", file_glob.strip()])
        # Security exclusions MUST come AFTER user file_glob so ripgrep never overrides them
        cmd.extend([
            "--glob", "!.git",
            "--glob", "!node_modules",
            "--glob", "!.next",
            "--glob", "!.venv",
            "--glob", "!.venv-*",
            "--glob", "!dist",
            "--glob", "!build",
            "--glob", "!.env*",
            "--glob", "!*.pem",
            "--glob", "!*.key",
            "--glob", "!*.p8",
            "--glob", "!*.p12",
            "--glob", "!*.pfx",
            "--glob", "!*.jks",
            "--glob", "!*.enc",
            "--glob", "!*.session",
            "--glob", "!*.keystore",
            "--glob", "!**/admin-data/**",
            "--glob", "!**/credentials/**",
            "--glob", "!**/Backups/**",
            "--glob", "!tool-connectors-config.json",
            "--glob", "!ai-cli-config.json",
            "--glob", "!ai-cli-runs.json",
            "--glob", "!dashboard-auth.json",
        ])
        cmd.extend(["--", q, "."])
        proc = None
        try:
            # Stream rg stdout and terminate immediately once limit is reached (avoids buffering MB of JSON!)
            proc = subprocess.Popen(
                cmd,
                cwd=str(root),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                errors="replace",
            )
            assert proc.stdout is not None
            deadline = __import__("time").monotonic() + 8.0
            for line in proc.stdout:
                if __import__("time").monotonic() > deadline:
                    truncated = True
                    break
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
                rel = _strip_dot_slash(raw_path)
                if (
                    not rel
                    or is_blocked_relative_path(tuple(rel.split("/")), Path(rel).name)
                    or is_env_secret_name(Path(rel).name)
                ):
                    continue
                full_cand = root / rel
                if full_cand.is_symlink():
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
        except OSError:
            pass
        finally:
            if proc is not None:
                try:
                    if proc.poll() is None:
                        proc.terminate()
                    proc.wait(timeout=1.0)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass
                if proc.stdout is not None:
                    try:
                        proc.stdout.close()
                    except Exception:
                        pass

    # Pure-Python fallback (os.scandir BFS + binary-ext skip + C-speed bytes prefilter before UTF-8 decode/regex)
    # BFS visits shallow code files before deep data/asset subtrees so limit hits finish in milliseconds.
    from collections import deque
    import fnmatch

    _BINARY_SKIP_EXTS = {
        ".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico", ".bmp", ".tiff", ".avif", ".svgz",
        ".pdf", ".zip", ".gz", ".tar", ".tgz", ".bz2", ".xz", ".7z", ".rar", ".crx", ".dmg", ".pkg",
        ".mp3", ".mp4", ".mov", ".m4a", ".m4v", ".wav", ".ogg", ".webm", ".flac", ".avi",
        ".woff", ".woff2", ".ttf", ".otf", ".eot",
        ".pyc", ".pyo", ".so", ".dylib", ".dll", ".exe", ".bin", ".wasm",
        ".sqlite", ".sqlite3", ".db", ".db-wal", ".db-shm",
    }

    glob_pat = file_glob.strip()
    ascii_needle: bytes | None = None
    if not use_regex and q.isascii():
        ascii_needle = q.encode("ascii") if case_sensitive else q.lower().encode("ascii")

    queue: deque[tuple[str, tuple[str, ...]]] = deque([(str(root), ())])
    while queue and not truncated:
        cur_dir, rel_parts = queue.popleft()
        subdirs: list[tuple[str, str, tuple[str, ...]]] = []
        files: list[tuple[str, os.DirEntry]] = []
        try:
            with os.scandir(cur_dir) as it:
                for de in it:
                    name = de.name
                    if de.is_symlink():
                        continue
                    try:
                        if de.is_dir(follow_symlinks=False):
                            if (
                                name not in SKIP_TREE_DIRS
                                and name not in BLOCKED_PARTS
                                and not name.startswith((".chrome-", ".venv", "venv-"))
                            ):
                                subdirs.append((name, de.path, rel_parts + (name,)))
                        elif de.is_file(follow_symlinks=False):
                            files.append((name, de))
                    except OSError:
                        continue
        except OSError:
            continue

        if subdirs:
            subdirs.sort(key=lambda x: x[0])
            for _nm, dpath, dparts in subdirs:
                queue.append((dpath, dparts))

        files.sort(key=lambda x: x[0])
        for fn, de in files:
            dot_idx = fn.rfind(".")
            if dot_idx > 0 and fn[dot_idx:].lower() in _BINARY_SKIP_EXTS:
                continue
            fparts = rel_parts + (fn,)
            if is_blocked_relative_path(fparts, fn) or is_env_secret_name(fn):
                continue
            rel = "/".join(fparts)
            if glob_pat and not (fnmatch.fnmatch(fn, glob_pat) or fnmatch.fnmatch(rel, glob_pat)):
                continue
            try:
                sz = de.stat(follow_symlinks=False).st_size
                if sz == 0 or sz > 512_000:
                    continue
                with open(de.path, "rb") as fh:
                    raw = fh.read(512_000)
            except OSError:
                continue
            if b"\x00" in raw[:1024]:
                continue
            if ascii_needle is not None:
                hay = raw if case_sensitive else raw.lower()
                if ascii_needle not in hay:
                    continue
                text = raw.decode("utf-8", errors="ignore")
            else:
                text = raw.decode("utf-8", errors="ignore")
                if not pattern.search(text):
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

    # Collapse 4 sequential git subprocesses into 2 parallel ones (status --porcelain=v1 --branch + log)
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=2) as pool:
        f_status = pool.submit(_run_git, root, ["status", "--porcelain=v1", "-b", "-uall"])
        f_log = pool.submit(_run_git, root, ["log", "-n", "25", "--pretty=format:%h%x1f%s%x1f%an%x1f%ar%x1f%aI"])
        rc_s, out_s, _ = f_status.result()
        rc_l, out_l, _ = f_log.result()

    branch = "HEAD"
    ahead = 0
    behind = 0
    changes: list[dict[str, Any]] = []
    if rc_s == 0:
        for line in out_s.splitlines():
            if line.startswith("## "):
                hdr = line[3:].strip()
                m_ab = re.search(r"\[(.*?)\]\s*$", hdr)
                if m_ab:
                    ab_txt = m_ab.group(1)
                    m_a = re.search(r"ahead\s+(\d+)", ab_txt)
                    m_b = re.search(r"behind\s+(\d+)", ab_txt)
                    if m_a:
                        ahead = int(m_a.group(1))
                    if m_b:
                        behind = int(m_b.group(1))
                    hdr = hdr[:m_ab.start()].strip()
                if hdr.startswith("No commits yet on "):
                    branch = hdr[len("No commits yet on "):].strip()
                elif "..." in hdr:
                    branch = hdr.split("...", 1)[0].strip()
                elif hdr.startswith("HEAD "):
                    branch = "HEAD"
                elif hdr:
                    branch = hdr.split()[0]
                continue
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
        # Only synthesize added diff if the file is genuinely untracked (not clean tracked)
        rc_ls, _, _ = _run_git(root, ["ls-files", "--error-unmatch", "--", rel])
        if rc_ls != 0:
            try:
                with target.open("rb") as fh:
                    raw_bytes = fh.read(200_000)
                if b"\x00" not in raw_bytes[:4096]:
                    text = raw_bytes.decode("utf-8", errors="replace")
                    lines = text.splitlines()
                    diff_lines = ["--- /dev/null", f"+++ b/{rel}", f"@@ -0,0 +1,{len(lines)} @@"]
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
                rel_cand = cand.relative_to(root)
            except ValueError:
                return {
                    "ok": True,
                    "exit_code": 1,
                    "stdout": "",
                    "stderr": f"cd: blocked — cannot leave project workspace ({root.name})\n",
                    "cwd": "" if cwd_path == root else cwd_path.relative_to(root).as_posix(),
                }
            if rel_cand.parts and is_blocked_relative_path(rel_cand.parts, cand.name):
                return {
                    "ok": True,
                    "exit_code": 1,
                    "stdout": "",
                    "stderr": f"cd: blocked — protected directory ({raw_arg})\n",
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

    # Enforce allowlisted WD_BLACK env (stripping all dashboard/Telegram/Gmail/API secrets) + Seatbelt sandbox (P1.3)
    import tempfile as _tempfile
    from control_plane.sandbox import (
        SandboxGateError,
        build_allowlisted_subprocess_env,
        wrap_cmd_in_seatbelt,
    )

    env = build_allowlisted_subprocess_env(os.environ)
    shell_cmd = cmd_str
    timeout_s = max(2, min(60, int(timeout or 25)))
    tmp_root = Path("/Volumes/WD_BLACK/System/Temp")
    sb_base = tmp_root if tmp_root.is_dir() else root.parent
    try:
        with _tempfile.TemporaryDirectory(dir=sb_base, prefix="sf_term_sb_") as sb_dir:
            env["TMPDIR"] = sb_dir
            wrapped_cmd, _ = wrap_cmd_in_seatbelt(
                ["/bin/zsh", "-c", shell_cmd],
                execution_cwd=root,
                scratch_dir=sb_dir,
                adapter_id="custom_cli",
                readonly_workspace=False,
                network_policy="adapter_only",
            )
            proc = subprocess.Popen(
                wrapped_cmd,
                cwd=str(cwd_path),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                errors="replace",
                env=env,
                start_new_session=True,
            )
            try:
                out_raw, err_raw = proc.communicate(timeout=timeout_s)
                stdout = (out_raw or "")[:MAX_TERM_OUTPUT_CHARS]
                stderr = (err_raw or "")[:MAX_TERM_OUTPUT_CHARS]
                return {
                    "ok": True,
                    "exit_code": proc.returncode,
                    "stdout": stdout,
                    "stderr": stderr,
                    "cwd": "" if cwd_path == root else cwd_path.relative_to(root).as_posix(),
                }
            except subprocess.TimeoutExpired:
                try:
                    pgid = os.getpgid(proc.pid)
                except OSError:
                    pgid = None
                try:
                    if pgid and pgid > 0:
                        os.killpg(pgid, signal.SIGTERM)
                    else:
                        proc.terminate()
                except OSError:
                    pass
                try:
                    out_t, err_t = proc.communicate(timeout=1.5)
                except subprocess.TimeoutExpired:
                    try:
                        if pgid and pgid > 0:
                            os.killpg(pgid, signal.SIGKILL)
                        else:
                            proc.kill()
                    except OSError:
                        pass
                    try:
                        out_t, err_t = proc.communicate(timeout=2.0)
                    except Exception:
                        out_t, err_t = "", ""
                        try:
                            proc.wait(timeout=1.0)
                        except Exception:
                            pass
                return {
                    "ok": True,
                    "exit_code": 124,
                    "stdout": (out_t or "")[:MAX_TERM_OUTPUT_CHARS],
                    "stderr": ((err_t or "") + f"\n[Timed out after {timeout_s}s]")[:MAX_TERM_OUTPUT_CHARS],
                    "cwd": "" if cwd_path == root else cwd_path.relative_to(root).as_posix(),
                    "timed_out": True,
                }
    except SandboxGateError as exc:
        return {"ok": False, "error": f"Workspace terminal blocked (sandbox unavailable): {exc}"}
    except OSError as exc:
        return {"ok": False, "error": str(exc)}
