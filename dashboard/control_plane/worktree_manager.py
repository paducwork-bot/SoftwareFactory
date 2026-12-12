"""Phase 2 Isolated Git Worktree Manager & Immutable Diff Hash Manifest (v4.0.1).

Invariants:
  - Every write execution (`fix` / `build`) runs inside a dedicated `git worktree`
    under `/Volumes/WD_BLACK/System/Temp/sf-worktrees/<project_id>/<run_id>/`.
  - Protected by `StorageGuard` (Volume Identity + 2-tier disk headroom).
  - Strict **No-Remote-Git Contract**: NEVER invokes `git push` or mutates remotes.
  - Supports offline pnpm dependency bootstrap via `/Volumes/WD_BLACK/.pnpm-store`
    (APFS hardlinks, near-zero extra disk).
  - Computes an immutable SHA-256 `diff_hash` over staged, unstaged, untracked,
    deleted, and renamed files so any post-verification or post-approval mutation
    is guaranteed to be detected (AC-22).
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any

from .contracts import DiskHeadroomMode
from .storage_guard import StorageGuard

MAX_UNIFIED_DIFF_BYTES = 256 * 1024
PNPM_STORE_DIR = "/Volumes/WD_BLACK/.pnpm-store"

IGNORED_BUILD_PREFIXES = (
    "node_modules/",
    ".next/",
    ".turbo/",
    "__pycache__/",
    ".pytest_cache/",
    ".venv/",
    "venv/",
    "dist/",
    "build/",
    "coverage/",
)


def get_git_bin() -> str:
    for cand in (
        "/opt/homebrew/bin/git",
        "/Library/Developer/CommandLineTools/usr/bin/git",
        "/usr/local/bin/git",
    ):
        if os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand
    return shutil.which("git") or "git"


def run_git(repo_dir: Path | str, args: list[str], *, timeout: float = 30.0) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [get_git_bin(), "-C", str(repo_dir), *args],
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def resolve_git_root(project_dir: Path) -> Path:
    if (project_dir / ".git").exists():
        return project_dir
    if (project_dir / "app" / ".git").exists():
        return project_dir / "app"
    raise ValueError(f"No git repository found at {project_dir}")


def _sanitize_branch_segment(raw: str) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9._-]+", "-", (raw or "work").strip()).strip("-.")
    return cleaned[:40] or "work"


def _is_benign_build_path(rel_posix: str) -> bool:
    norm = rel_posix
    while norm.startswith("./"):
        norm = norm[2:]
    for pref in IGNORED_BUILD_PREFIXES:
        if norm == pref.rstrip("/") or norm.startswith(pref) or f"/{pref}" in f"/{norm}":
            return True
    return False


def parse_porcelain_z(raw: bytes) -> list[dict[str, str]]:
    """Parse `git status --porcelain=v1 -z -uall --ignored=matching` entries accurately."""
    entries: list[dict[str, str]] = []
    tokens = raw.split(b"\x00")
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        i += 1
        if not tok:
            continue
        decoded = tok.decode("utf-8", errors="surrogateescape")
        if len(decoded) < 4:
            continue
        xy = decoded[:2]
        path = decoded[3:]
        orig_path = ""
        # In porcelain v1 -z, renames/copies (R or C in X or Y) emit a second NUL token for orig_path
        if "R" in xy or "C" in xy:
            if i < len(tokens):
                orig_path = tokens[i].decode("utf-8", errors="surrogateescape")
                i += 1
        entries.append({"xy": xy, "path": path, "orig_path": orig_path})
    return entries


def compute_worktree_diff_manifest(
    worktree_path: Path | str,
    *,
    base_commit: str = "",
) -> dict[str, Any]:
    """Compute immutable SHA-256 `diff_hash`, changed file stats, and capped unified diff."""
    wt = Path(worktree_path)
    if not wt.is_dir():
        raise FileNotFoundError(f"Worktree directory not found: {wt}")

    git = get_git_bin()
    head_res = run_git(wt, ["rev-parse", "HEAD"])
    head_commit = head_res.stdout.strip() if head_res.returncode == 0 else ""

    status_proc = subprocess.run(
        [git, "-C", str(wt), "status", "--porcelain=v1", "-z", "-uall"],
        capture_output=True,
        timeout=20,
    )
    if status_proc.returncode != 0:
        raise RuntimeError(f"git status failed in {wt}: {status_proc.stderr.decode('utf-8', 'replace')[:240]}")

    raw_entries = parse_porcelain_z(status_proc.stdout)

    # Also capture committed changes between base_commit and HEAD using -z (safe for non-ASCII & renames)
    committed_files: dict[str, tuple[str, str]] = {}
    if base_commit and head_commit and base_commit != head_commit:
        ns_proc = subprocess.run(
            [git, "-C", str(wt), "diff", "--name-status", "-z", base_commit, head_commit],
            capture_output=True,
            timeout=20,
        )
        if ns_proc.returncode == 0:
            toks = ns_proc.stdout.split(b"\x00")
            idx = 0
            while idx < len(toks):
                st_b = toks[idx]
                idx += 1
                if not st_b:
                    continue
                st = st_b.decode("utf-8", errors="surrogateescape").strip()
                if st.startswith(("R", "C")) and idx + 1 < len(toks):
                    orig_p = toks[idx].decode("utf-8", errors="surrogateescape")
                    new_p = toks[idx + 1].decode("utf-8", errors="surrogateescape")
                    idx += 2
                    committed_files[new_p] = (st, orig_p)
                elif idx < len(toks):
                    p = toks[idx].decode("utf-8", errors="surrogateescape")
                    idx += 1
                    committed_files[p] = (st, "")

    # Numstat for unstaged + staged + committed vs base using -z (handles non-ASCII & renames accurately)
    numstat: dict[str, tuple[int, int]] = {}
    diff_refs: list[list[str]] = [["diff", "--numstat", "-z"], ["diff", "--cached", "--numstat", "-z"]]
    if base_commit and head_commit and base_commit != head_commit:
        diff_refs.append(["diff", "--numstat", "-z", base_commit, head_commit])

    for args in diff_refs:
        ns_proc = subprocess.run(
            [git, "-C", str(wt), *args],
            capture_output=True,
            timeout=20,
        )
        if ns_proc.returncode == 0:
            toks = ns_proc.stdout.split(b"\x00")
            idx = 0
            while idx < len(toks):
                tok = toks[idx]
                idx += 1
                if not tok:
                    continue
                decoded = tok.decode("utf-8", errors="surrogateescape")
                parts = decoded.split("\t", 2)
                if len(parts) < 3:
                    continue
                add_s, del_s, fpath = parts[0], parts[1], parts[2]
                if fpath == "":
                    # Rename/copy in --numstat -z: <add>\t<del>\t\0<orig_path>\0<new_path>\0
                    if idx + 1 < len(toks):
                        _orig_p = toks[idx].decode("utf-8", errors="surrogateescape")
                        fpath = toks[idx + 1].decode("utf-8", errors="surrogateescape")
                        idx += 2
                    else:
                        continue
                a = int(add_s) if add_s.isdigit() else 0
                d = int(del_s) if del_s.isdigit() else 0
                prev_a, prev_d = numstat.get(fpath, (0, 0))
                numstat[fpath] = (max(prev_a, a), max(prev_d, d))

    from .path_policy import is_sensitive_path

    changed_map: dict[str, dict[str, Any]] = {}
    for p, (st, orig_p) in committed_files.items():
        # NEVER skip committed changes (even under build dirs!)
        a, d = numstat.get(p, (0, 0))
        changed_map[p] = {
            "path": p,
            "orig_path": orig_p,
            "status": f"committed:{st}",
            "lines_added": a,
            "lines_deleted": d,
        }

    for entry in raw_entries:
        p = entry["path"]
        xy = entry["xy"]
        orig_p = entry["orig_path"]
        # Only skip untracked ('??') non-sensitive benign build artifacts!
        if xy == "??" and not orig_p and not is_sensitive_path(p) and _is_benign_build_path(p):
            continue
        a, d = numstat.get(p, (0, 0))
        if xy == "??":
            fp = wt / p
            if fp.is_file() and not fp.is_symlink():
                try:
                    a = len(fp.read_text(encoding="utf-8", errors="replace").splitlines())
                except OSError:
                    pass
        changed_map[p] = {
            "path": p,
            "orig_path": orig_p,
            "status": xy.strip() or "M",
            "lines_added": a,
            "lines_deleted": d,
        }

    changed_files = [changed_map[k] for k in sorted(changed_map.keys())]

    # Deterministic SHA-256 over base_commit + head_commit + every changed file's status & actual bytes
    hasher = hashlib.sha256()
    hasher.update(f"base:{base_commit}\nhead:{head_commit}\n".encode("utf-8"))
    for item in changed_files:
        p = item["path"]
        hasher.update(f"entry:{item['status']}|{item['orig_path']}|{p}\0".encode("utf-8"))
        fp = wt / p
        if fp.is_symlink():
            hasher.update(b"symlink:")
            hasher.update(os.readlink(fp).encode("utf-8", errors="surrogateescape"))
        elif fp.is_file():
            hasher.update(b"file:")
            hasher.update(fp.read_bytes())
        else:
            hasher.update(b"deleted")
        hasher.update(b"\0")

    diff_hash = hasher.hexdigest()

    # Build capped unified diff for review UI
    diff_parts: list[str] = []
    if base_commit and head_commit and base_commit != head_commit:
        d0 = run_git(wt, ["diff", base_commit, "HEAD"])
        if d0.returncode == 0 and d0.stdout:
            diff_parts.append(d0.stdout)
    d1 = run_git(wt, ["diff", "HEAD"])
    if d1.returncode == 0 and d1.stdout:
        diff_parts.append(d1.stdout)
    for item in changed_files:
        if item["status"] == "??":
            fp = wt / item["path"]
            if fp.is_file() and not fp.is_symlink():
                try:
                    txt = fp.read_text(encoding="utf-8", errors="replace")[:8192]
                    diff_parts.append(f"--- /dev/null\n+++ b/{item['path']}\n" + "\n".join(f"+{ln}" for ln in txt.splitlines()) + "\n")
                except OSError:
                    pass
    unified_diff = "\n".join(diff_parts)
    truncated = len(unified_diff.encode("utf-8")) > MAX_UNIFIED_DIFF_BYTES
    if truncated:
        unified_diff = unified_diff[:MAX_UNIFIED_DIFF_BYTES]

    total_lines = sum(int(f["lines_added"]) + int(f["lines_deleted"]) for f in changed_files)
    return {
        "diff_hash": diff_hash,
        "base_commit": base_commit or head_commit,
        "head_commit": head_commit,
        "changed_files": changed_files,
        "files_changed_count": len(changed_files),
        "lines_changed_count": total_lines,
        "unified_diff": unified_diff,
        "diff_truncated": truncated,
    }


class WorktreeManager:
    """Manages isolated git worktrees on verified WD_BLACK storage."""

    def __init__(self, storage_guard: StorageGuard) -> None:
        self.guard = storage_guard

    def create_worktree(
        self,
        *,
        project_dir: Path | str,
        project_id: str,
        feature_id: str | None,
        run_id: str,
        base_ref: str = "HEAD",
        bootstrap_pnpm: bool = False,
    ) -> dict[str, Any]:
        self.guard.assert_disk_headroom(DiskHeadroomMode.NEW_RUN)
        git_root = resolve_git_root(Path(project_dir))
        head_res = run_git(git_root, ["rev-parse", base_ref])
        if head_res.returncode != 0:
            raise RuntimeError(f"git rev-parse {base_ref} failed: {head_res.stderr.strip()}")
        base_commit = head_res.stdout.strip()

        short_id = run_id.split("_")[-1][:8] if "_" in run_id else run_id[-8:]
        feat_slug = _sanitize_branch_segment(feature_id or "project")
        branch_name = f"sf/{feat_slug}-{short_id}"

        wt_dir = self.guard.config.worktrees_dir / project_id / run_id
        self.guard.assert_volume_identity(wt_dir, require_writable=True)
        wt_dir.parent.mkdir(parents=True, exist_ok=True)

        add_res = run_git(
            git_root,
            ["worktree", "add", "-b", branch_name, str(wt_dir), base_commit],
            timeout=60.0,
        )
        if add_res.returncode != 0:
            raise RuntimeError(f"git worktree add failed: {add_res.stderr.strip()}")

        pnpm_bootstrapped = False
        if bootstrap_pnpm:
            pnpm_bootstrapped = self._try_offline_pnpm_bootstrap(wt_dir)

        return {
            "worktree_path": str(wt_dir),
            "worktree_branch": branch_name,
            "base_git_commit": base_commit,
            "git_root": str(git_root),
            "pnpm_bootstrapped": pnpm_bootstrapped,
        }

    def _try_offline_pnpm_bootstrap(self, wt_dir: Path) -> bool:
        pnpm_bin = shutil.which("pnpm") or "/Volumes/WD_BLACK/System/Environments/npm-global/bin/pnpm"
        if not os.path.isfile(pnpm_bin) or not os.path.isdir(PNPM_STORE_DIR):
            return False
        target = None
        if (wt_dir / "pnpm-lock.yaml").is_file():
            target = wt_dir
        elif (wt_dir / "app" / "pnpm-lock.yaml").is_file():
            target = wt_dir / "app"
        if target is None:
            return False
        env = dict(os.environ)
        env["PNPM_STORE_DIR"] = PNPM_STORE_DIR
        res = subprocess.run(
            [pnpm_bin, "install", "--offline", "--prefer-offline", "--store-dir", PNPM_STORE_DIR],
            cwd=str(target),
            env=env,
            capture_output=True,
            text=True,
            timeout=120,
        )
        return res.returncode == 0

    def remove_worktree(
        self,
        *,
        project_dir: Path | str,
        worktree_path: Path | str,
        branch_name: str | None = None,
        delete_branch: bool = False,
    ) -> bool:
        """Remove a worktree cleanly (uses FINALIZE_OR_CLEANUP headroom tier)."""
        self.guard.assert_disk_headroom(DiskHeadroomMode.FINALIZE_OR_CLEANUP)
        wt = Path(worktree_path)
        self.guard.assert_volume_identity(wt, require_writable=True)

        git_root: Path | None = None
        try:
            git_root = resolve_git_root(Path(project_dir))
        except ValueError:
            git_root = None

        if git_root is not None:
            run_git(git_root, ["worktree", "remove", "--force", str(wt)], timeout=30.0)
            run_git(git_root, ["worktree", "prune"], timeout=15.0)

        if wt.exists():
            shutil.rmtree(wt, ignore_errors=True)

        if delete_branch and branch_name and git_root is not None:
            run_git(git_root, ["branch", "-D", branch_name], timeout=10.0)

        return not wt.exists()

    def sweep_orphan_worktrees(
        self,
        *,
        active_worktree_paths: set[str],
        only_project_ids: set[str] | None = None,
        skip_project_ids: set[str] | None = None,
        min_age_seconds: float = 600.0,
    ) -> list[str]:
        """Remove orphaned worktree directories under `worktrees_dir` not tied to active runs."""
        self.guard.assert_disk_headroom(DiskHeadroomMode.FINALIZE_OR_CLEANUP)
        root = self.guard.config.worktrees_dir
        if not root.is_dir():
            return []
        active_norm = {str(Path(p).resolve()) for p in active_worktree_paths if p}
        removed: list[str] = []
        pruned_git_roots: set[Path] = set()
        now_ts = time.time()
        min_age = max(0.0, float(min_age_seconds))
        for proj_dir in sorted(root.iterdir()):
            if not proj_dir.is_dir():
                continue
            if only_project_ids is not None and proj_dir.name not in only_project_ids:
                continue
            if skip_project_ids and proj_dir.name in skip_project_ids:
                continue
            for wt_dir in sorted(proj_dir.iterdir()):
                if not wt_dir.is_dir():
                    continue
                resolved = str(wt_dir.resolve())
                if resolved in active_norm:
                    continue
                if min_age > 0:
                    try:
                        if (now_ts - wt_dir.stat().st_mtime) < min_age:
                            continue
                    except OSError:
                        continue
                self.guard.assert_volume_identity(wt_dir, require_writable=True)
                # Discover owning repo & temporary `sf/*` branch BEFORE deleting dir so git metadata doesn't leak
                git_file = wt_dir / ".git"
                parent_repo: Path | None = None
                orphan_branch = ""
                if git_file.is_file():
                    try:
                        txt = git_file.read_text(encoding="utf-8", errors="ignore").strip()
                        if txt.startswith("gitdir:"):
                            gd = Path(txt.split(":", 1)[1].strip())
                            if not gd.is_absolute():
                                gd = (wt_dir / gd).resolve()
                            # <repo>/.git/worktrees/<name> -> <repo>
                            if gd.parent.name == "worktrees" and gd.parent.parent.name == ".git":
                                parent_repo = gd.parent.parent.parent
                        br_res = run_git(wt_dir, ["symbolic-ref", "--short", "HEAD"], timeout=5.0)
                        if br_res.returncode == 0 and br_res.stdout.strip().startswith("sf/"):
                            orphan_branch = br_res.stdout.strip()
                    except OSError:
                        pass
                shutil.rmtree(wt_dir, ignore_errors=True)
                if parent_repo is not None and parent_repo.is_dir():
                    pruned_git_roots.add(parent_repo)
                    if orphan_branch:
                        run_git(parent_repo, ["worktree", "prune"], timeout=10.0)
                        run_git(parent_repo, ["branch", "-D", orphan_branch], timeout=10.0)
                removed.append(resolved)
        for repo_root in pruned_git_roots:
            run_git(repo_root, ["worktree", "prune"], timeout=15.0)
        return removed
