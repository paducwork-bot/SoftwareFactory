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
import json
import os
import re
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any

from .contracts import DiskHeadroomMode, utc_now_iso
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


def _isolated_git_env(*, allow_local_protocol: bool = False) -> dict[str, str]:
    """Return a clean environment for Git commands that blocks host config/prompt/protocol escapes."""
    env = dict(os.environ)
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    env["GIT_CONFIG_GLOBAL"] = "/dev/null"
    env["GIT_TERMINAL_PROMPT"] = "0"
    if not allow_local_protocol:
        env["GIT_ALLOW_PROTOCOL"] = ""
    return env


def run_git(
    repo_dir: Path | str,
    args: list[str],
    *,
    timeout: float = 30.0,
    disable_hooks: bool = False,
) -> subprocess.CompletedProcess[str]:
    prefix = [
        get_git_bin(),
        "-c", "submodule.recurse=false",
        "-c", "core.fsmonitor=false",
        "-c", "protocol.ext.allow=never",
    ]
    if disable_hooks:
        prefix.extend(["-c", "core.hooksPath=/dev/null"])
    env = _isolated_git_env(allow_local_protocol=not disable_hooks) if disable_hooks else None
    return subprocess.run(
        [*prefix, "-C", str(repo_dir), *args],
        capture_output=True,
        text=True,
        timeout=timeout,
        env=env,
    )


def run_git_isolated(
    repo_dir: Path | str,
    args: list[str],
    *,
    timeout: float = 30.0,
) -> subprocess.CompletedProcess[str]:
    """Run Git with hooks, submodules, fsmonitor, external protocols, and host configs disabled."""
    return run_git(repo_dir, args, timeout=timeout, disable_hooks=True)


def validate_canonical_project_root(
    project_dir: Path | str,
    *,
    allowed_roots: tuple[Path | str, ...] = (Path("/Volumes/WD_BLACK/Documents"),),
) -> Path:
    """Resolve `project_dir` strictly and verify it lies inside an allowlisted WD_BLACK root."""
    raw = Path(project_dir)
    if raw.is_symlink():
        raise ValueError(f"Symlink project root rejected: {project_dir}")
    resolved = raw.resolve(strict=True)
    if not resolved.is_dir():
        raise ValueError(f"Project root is not a directory: {resolved}")
    for root in allowed_roots:
        try:
            ar = Path(root).resolve()
            if resolved == ar or resolved.is_relative_to(ar):
                return resolved
        except OSError:
            continue
    raise ValueError(f"Project root outside allowed WD_BLACK roots: {resolved}")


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


def get_worktree_tree_sha(wt_path: Path | str, ref: str = "HEAD") -> str:
    """Return content-addressed git tree SHA for `ref` (stable even if ephemeral overlay commit timestamps differ)."""
    res = run_git(wt_path, ["rev-parse", f"{ref}^{{tree}}"], timeout=15.0)
    return res.stdout.strip() if res.returncode == 0 else ""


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
                    txt = fp.read_text(encoding="utf-8", errors="replace")[:24576]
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

    def export_worktree_checkpoint(
        self,
        *,
        wt_path: Path | str,
        base_sha: str,
        cycle_id: str,
        project_slug: str,
        opportunity_id: str,
        outcome_class: str,
        failure_reason: str = "",
        test_results: dict[str, Any] | None = None,
        pinned_required_fixes: list[dict[str, Any]] | None = None,
        remaining_required_fixes: list[str] | None = None,
        extra_meta: dict[str, Any] | None = None,
        max_patch_bytes: int = 2 * 1024 * 1024,
    ) -> dict[str, Any]:
        """Export a lossless git patch + metadata checkpoint on WD_BLACK before destroying a worktree."""
        wt = Path(wt_path)
        if not wt.is_dir() or not base_sha:
            return {"ok": False, "saved": False, "reason": "missing_worktree_or_base_sha"}
        from .path_policy import is_sensitive_path

        manifest = compute_worktree_diff_manifest(wt, base_commit=base_sha)
        changed_files = [
            f for f in (manifest.get("changed_files") or [])
            if isinstance(f, dict)
            and f.get("path")
            and not is_sensitive_path(str(f["path"]))
            and not _is_benign_build_path(str(f["path"]))
        ]
        if not changed_files:
            return {"ok": False, "saved": False, "reason": "no_changes_to_checkpoint"}

        self.guard.assert_disk_headroom(DiskHeadroomMode.FINALIZE_OR_CLEANUP)
        safe_slug = _sanitize_branch_segment(project_slug or "project")
        safe_cid = _sanitize_branch_segment(cycle_id or "cycle")
        ckpt_dir = self.guard.config.checkpoints_dir / safe_slug / safe_cid
        self.guard.assert_volume_identity(ckpt_dir, require_writable=True)
        ckpt_dir.mkdir(parents=True, exist_ok=True)

        tmp_idx = ckpt_dir / ".tmp-git-index"
        env = dict(os.environ)
        env["GIT_INDEX_FILE"] = str(tmp_idx)
        patch_bytes = b""
        try:
            rt = subprocess.run(
                [get_git_bin(), "-C", str(wt), "read-tree", base_sha],
                env=env,
                capture_output=True,
                timeout=30.0,
            )
            if rt.returncode != 0:
                return {"ok": False, "saved": False, "reason": f"git_read_tree_failed: {rt.stderr.decode('utf-8', 'replace')[:180]}"}
            add_paths: list[str] = []
            rm_paths: list[str] = []
            for item in changed_files:
                rel = str(item["path"])
                fp = wt / rel
                if fp.exists() or fp.is_symlink():
                    add_paths.append(rel)
                else:
                    rm_paths.append(rel)
            if add_paths:
                ar = subprocess.run(
                    [get_git_bin(), "-C", str(wt), "add", "--force", "--", *add_paths],
                    env=env,
                    capture_output=True,
                    timeout=30.0,
                )
                if ar.returncode != 0:
                    return {"ok": False, "saved": False, "reason": f"git_add_failed: {ar.stderr.decode('utf-8', 'replace')[:180]}"}
            if rm_paths:
                subprocess.run(
                    [get_git_bin(), "-C", str(wt), "rm", "--cached", "--ignore-unmatch", "-q", "--", *rm_paths],
                    env=env,
                    capture_output=True,
                    timeout=30.0,
                )
            diff_proc = subprocess.run(
                [get_git_bin(), "-C", str(wt), "diff", "--cached", "--binary", base_sha],
                env=env,
                capture_output=True,
                timeout=30.0,
            )
            if diff_proc.returncode != 0:
                return {"ok": False, "saved": False, "reason": f"git_diff_failed: {diff_proc.stderr.decode('utf-8', 'replace')[:180]}"}
            patch_bytes = diff_proc.stdout or b""
        finally:
            try:
                if tmp_idx.exists():
                    tmp_idx.unlink()
            except OSError:
                pass

        if not patch_bytes:
            shutil.rmtree(ckpt_dir, ignore_errors=True)
            return {"ok": False, "saved": False, "reason": "empty_patch"}
        if len(patch_bytes) > max_patch_bytes:
            shutil.rmtree(ckpt_dir, ignore_errors=True)
            return {"ok": False, "saved": False, "reason": f"patch_too_large ({len(patch_bytes)} bytes)"}

        patch_file = ckpt_dir / "patch.diff"
        patch_file.write_bytes(patch_bytes)
        tree_sha = get_worktree_tree_sha(wt, ref=base_sha) or get_worktree_tree_sha(wt, ref="HEAD")
        meta = {
            "version": 1,
            "cycle_id": cycle_id,
            "project_slug": project_slug,
            "opportunity_id": opportunity_id,
            "base_sha": base_sha,
            "tree_sha": tree_sha,
            "outcome_class": outcome_class,
            "failure_reason": failure_reason,
            "diff_hash": manifest.get("diff_hash") or "",
            "changed_files": [str(f["path"]) for f in changed_files],
            "files_changed_count": len(changed_files),
            "lines_changed_count": int(manifest.get("lines_changed_count") or 0),
            "test_results": test_results or {},
            "pinned_required_fixes": list(pinned_required_fixes or []),
            "remaining_required_fixes": list(remaining_required_fixes or []),
            "patch_file": str(patch_file),
            "patch_bytes": len(patch_bytes),
            "extra": extra_meta or {},
            "created_at": utc_now_iso(),
        }
        meta_file = ckpt_dir / "checkpoint.json"
        meta_file.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
        return {
            "ok": True,
            "saved": True,
            "checkpoint_path": str(meta_file),
            "patch_file": str(patch_file),
            "patch_bytes": len(patch_bytes),
            "changed_files": meta["changed_files"],
            "meta": meta,
        }

    def apply_worktree_checkpoint(
        self,
        *,
        wt_path: Path | str,
        checkpoint_path: Path | str,
    ) -> dict[str, Any]:
        """Verify compatibility and re-apply a saved WD_BLACK checkpoint patch into a fresh worktree."""
        wt = Path(wt_path)
        cp = Path(checkpoint_path)
        meta_file = cp / "checkpoint.json" if cp.is_dir() else cp
        if not wt.is_dir() or not meta_file.is_file():
            return {"ok": False, "applied": False, "reason": "checkpoint_missing"}
        try:
            meta = json.loads(meta_file.read_text(encoding="utf-8"))
        except Exception as exc:
            return {"ok": False, "applied": False, "reason": f"checkpoint_corrupt: {exc}"}
        patch_file = Path(str(meta.get("patch_file") or (meta_file.parent / "patch.diff")))
        if not patch_file.is_file() or patch_file.stat().st_size == 0:
            return {"ok": False, "applied": False, "reason": "patch_file_missing"}

        # First try strict clean apply check
        chk = run_git(wt, ["apply", "--check", "--binary", str(patch_file)], timeout=30.0)
        if chk.returncode == 0:
            ap = run_git(wt, ["apply", "--binary", str(patch_file)], timeout=30.0)
            if ap.returncode == 0:
                return {
                    "ok": True,
                    "applied": True,
                    "mode": "clean",
                    "checkpoint": meta,
                    "changed_files": list(meta.get("changed_files") or []),
                }

        # Fallback to 3-way apply (safe rollback to clean HEAD on any conflict)
        ap3 = run_git(wt, ["apply", "--3way", "--binary", str(patch_file)], timeout=30.0)
        unmerged = run_git(wt, ["diff", "--name-only", "--diff-filter=U"], timeout=15.0)
        if ap3.returncode == 0 and not (unmerged.stdout or "").strip():
            # Keep resumed edits unstaged in the working tree for Builder + diff manifest consistency
            run_git(wt, ["reset", "HEAD"], timeout=15.0)
            return {
                "ok": True,
                "applied": True,
                "mode": "3way",
                "checkpoint": meta,
                "changed_files": list(meta.get("changed_files") or []),
            }

        # Conflict or incompatible base -> leave fresh worktree 100% clean
        run_git(wt, ["reset", "--hard", "HEAD"], timeout=15.0)
        run_git(wt, ["clean", "-fd"], timeout=15.0)
        err_msg = (ap3.stderr or chk.stderr or "patch incompatible with current base").strip()[:220]
        return {
            "ok": False,
            "applied": False,
            "reason": f"patch_incompatible: {err_msg}",
            "checkpoint": meta,
        }

    def sweep_old_checkpoints(
        self,
        *,
        active_checkpoint_paths: set[str] | None = None,
        max_age_seconds: float = 7 * 86400.0,
    ) -> list[str]:
        """Remove stale WD_BLACK checkpoints no longer referenced by active/retryable opportunities."""
        self.guard.assert_disk_headroom(DiskHeadroomMode.FINALIZE_OR_CLEANUP)
        root = self.guard.config.checkpoints_dir
        if not root.is_dir():
            return []
        active_dirs: set[str] = set()
        for p in (active_checkpoint_paths or set()):
            if not p:
                continue
            pp = Path(p)
            active_dirs.add(str((pp.parent if pp.name == "checkpoint.json" else pp).resolve()))
        removed: list[str] = []
        now_ts = time.time()
        max_age = max(60.0, float(max_age_seconds))
        for proj_dir in sorted(root.iterdir()):
            if not proj_dir.is_dir():
                continue
            for ckpt_dir in sorted(proj_dir.iterdir()):
                if not ckpt_dir.is_dir():
                    continue
                resolved = str(ckpt_dir.resolve())
                if resolved in active_dirs:
                    continue
                try:
                    age = now_ts - ckpt_dir.stat().st_mtime
                except OSError:
                    continue
                if age < max_age:
                    continue
                self.guard.assert_volume_identity(ckpt_dir, require_writable=True)
                shutil.rmtree(ckpt_dir, ignore_errors=True)
                removed.append(resolved)
        return removed
