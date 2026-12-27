"""FD-Hardened Read-Only Project Lab Registry Bridge (`configs/lab-registry.json`).

Reads project-scoped lab manifests (starting with `content-factory` -> `/Volumes/WD_BLACK/Documents/VideoContent`)
strictly from server-allowlisted active projects via step-by-step `O_NOFOLLOW` descriptor opens,
validates strict schema invariants, reconciles removed/renamed slugs, and persists isolated
`project_lab_entries` + `resource_provenance` rows WITHOUT ever mutating existing global
`github_candidates` execution policies or modifying the target project's filesystem.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
from pathlib import Path
from typing import Any

from .contracts import new_id, utc_now_iso
from .resource_policy import PROJECT_SLUG_RE, is_valid_sha40, sanitize_untrusted_markdown

MAX_LAB_REGISTRY_BYTES = 512 * 1024
MAX_LAB_CANDIDATES = 200
_LAB_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,79}$")
_LAB_CATEGORY_RE = re.compile(r"^[a-z0-9][a-z0-9._/-]{0,79}$")
_ALLOWED_LAB_STATUSES: frozenset[str] = frozenset({
    "blocked_by_sandbox_gate",
    "queued",
    "testing",
    "adopted",
    "hold",
    "rejected",
})
_GITHUB_URL_RE = re.compile(r"^https://github\.com/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)(?:\.git)?/?$")
_LOCAL_ARCHIVE_PREFIX = "local-archive://"


def _open_dir_nofollow(parent_fd: int | None, name: str) -> int:
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    if parent_fd is None:
        return os.open(name, flags)
    return os.open(name, flags, dir_fd=parent_fd)


def read_lab_registry_fd_safe(
    project_root: Path,
    *,
    expected_volume_root: Path | None = None,
) -> tuple[dict[str, Any] | None, str, str]:
    """Read `<project_root>/configs/lab-registry.json` via `O_NOFOLLOW` descriptor traversal.

    Returns `(parsed_dict_or_None, sha256_hex, status_code)`.
    Status codes: `ok`, `not_present`, `symlink_rejected`, `device_mismatch`,
    `oversized`, `invalid_json`, `invalid_schema`.
    """
    root_path = Path(project_root)
    if not root_path.is_absolute():
        return None, "", "invalid_root"
    expected_dev: int | None = None
    if expected_volume_root is not None:
        try:
            expected_dev = os.stat(str(expected_volume_root)).st_dev
        except OSError:
            return None, "", "volume_unverified"

    root_fd = cfg_fd = file_fd = -1
    try:
        try:
            root_fd = _open_dir_nofollow(None, str(root_path))
        except OSError:
            return None, "", "not_present"
        root_st = os.fstat(root_fd)
        if expected_dev is not None and root_st.st_dev != expected_dev:
            return None, "", "device_mismatch"

        try:
            cfg_fd = _open_dir_nofollow(root_fd, "configs")
        except FileNotFoundError:
            return None, "", "not_present"
        except OSError:
            return None, "", "symlink_rejected"
        cfg_st = os.fstat(cfg_fd)
        if cfg_st.st_dev != root_st.st_dev:
            return None, "", "device_mismatch"

        try:
            file_fd = os.open(
                "lab-registry.json",
                os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0),
                dir_fd=cfg_fd,
            )
        except FileNotFoundError:
            return None, "", "not_present"
        except OSError:
            return None, "", "symlink_rejected"

        fst = os.fstat(file_fd)
        if not stat.S_ISREG(fst.st_mode):
            return None, "", "symlink_rejected"
        if fst.st_dev != root_st.st_dev:
            return None, "", "device_mismatch"
        if fst.st_size > MAX_LAB_REGISTRY_BYTES:
            return None, "", "oversized"

        chunks: list[bytes] = []
        total = 0
        while True:
            blk = os.read(file_fd, 65536)
            if not blk:
                break
            total += len(blk)
            if total > MAX_LAB_REGISTRY_BYTES:
                return None, "", "oversized"
            chunks.append(blk)
        raw = b"".join(chunks)
    finally:
        for fd in (file_fd, cfg_fd, root_fd):
            if fd >= 0:
                try:
                    os.close(fd)
                except OSError:
                    pass

    digest = hashlib.sha256(raw).hexdigest()
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None, digest, "invalid_json"

    if not isinstance(data, dict) or data.get("version") != 1:
        return None, digest, "invalid_schema"
    cands = data.get("candidates")
    if not isinstance(cands, list) or len(cands) > MAX_LAB_CANDIDATES:
        return None, digest, "invalid_schema"

    seen_slugs: set[str] = set()
    validated: list[dict[str, Any]] = []
    for item in cands:
        if not isinstance(item, dict):
            return None, digest, "invalid_schema"
        slug = str(item.get("slug") or "").strip().lower()
        cat = str(item.get("category") or "").strip().lower()
        st_val = str(item.get("status") or "").strip().lower()
        if not _LAB_SLUG_RE.fullmatch(slug) or slug in seen_slugs:
            return None, digest, "invalid_schema"
        if not _LAB_CATEGORY_RE.fullmatch(cat) or st_val not in _ALLOWED_LAB_STATUSES:
            return None, digest, "invalid_schema"
        seen_slugs.add(slug)

        repo_url = str(item.get("repo_url") or "").strip()
        canonical_repo = ""
        git_pin_status = "unpinned_or_package_pin"
        pinned_sha = ""
        pinned_digest: dict[str, Any] = {}

        if repo_url.startswith(_LOCAL_ARCHIVE_PREFIX):
            git_pin_status = "local_archive"
        else:
            m = _GITHUB_URL_RE.fullmatch(repo_url)
            if not m:
                return None, digest, "invalid_schema"
            owner, repo = m.group(1), m.group(2)
            if owner in (".", "..") or repo in (".", ".."):
                return None, digest, "invalid_schema"
            canonical_repo = f"{owner}/{repo}"
            repo_url = f"https://github.com/{canonical_repo}"

        # Extract immutable Git commit SHA if explicitly declared
        raw_sha = str(item.get("pinned_sha") or item.get("git_sha") or "").strip().lower()
        if not raw_sha and isinstance(item.get("pinned_runtime"), dict):
            raw_sha = str(item["pinned_runtime"].get("git_sha") or item["pinned_runtime"].get("repo_sha") or "").strip().lower()
        if is_valid_sha40(raw_sha):
            pinned_sha = raw_sha
            git_pin_status = "verified_sha"

        # Extract non-Git immutable digests (package/HF/archive pins) separately from Git SHA
        if isinstance(item.get("pinned_runtime"), dict):
            pr = item["pinned_runtime"]
            pinned_digest = {
                "kind": "pinned_runtime",
                "packages": pr.get("packages") if isinstance(pr.get("packages"), dict) else {},
                "hf_model_id": str(pr.get("hf_model_id") or "")[:120],
                "hf_revision": str(pr.get("hf_revision") or "")[:64],
                "snapshot_sha256": str(pr.get("snapshot_sha256") or "")[:64],
                "site_packages_sha256": str(pr.get("site_packages_sha256") or "")[:64],
                "verified_license_spdx": str(pr.get("verified_license_spdx") or "")[:64],
            }
        elif isinstance(item.get("audited_package_pin"), dict):
            ap = item["audited_package_pin"]
            pinned_digest = {
                "kind": "audited_package_pin",
                "algorithm": str(ap.get("algorithm") or "sha256")[:16],
                "pinned_at": str(ap.get("pinned_at") or "")[:32],
                "file_count": len(ap.get("pinned_files") or {}) if isinstance(ap.get("pinned_files"), dict) else 0,
                "tree_count": len(ap.get("pinned_trees") or {}) if isinstance(ap.get("pinned_trees"), dict) else 0,
            }

        validated.append({
            "lab_slug": slug,
            "category": cat,
            "lab_status": st_val,
            "execution_mode": sanitize_untrusted_markdown(item.get("execution_mode") or "", max_len=64),
            "license_declared": sanitize_untrusted_markdown(item.get("license") or "", max_len=180),
            "repo_url": repo_url,
            "docs_url": str(item.get("docs_url") or "")[:240],
            "canonical_repo": canonical_repo,
            "pinned_sha": pinned_sha,
            "git_pin_status": git_pin_status,
            "pinned_digest": pinned_digest,
            "notes_sanitized": sanitize_untrusted_markdown(item.get("notes") or "", max_len=280),
        })

    return {"version": 1, "updated": str(data.get("updated") or ""), "candidates": validated}, digest, "ok"


def resolve_registered_active_projects(db: Any, sf_root: Path) -> list[dict[str, Any]]:
    """Return active non-factory registered projects with canonical filesystem roots."""
    out: list[dict[str, Any]] = []
    with db.connection() as conn:
        rows = conn.execute(
            "SELECT slug, status, canonical_path FROM projects_ref WHERE status = 'active' ORDER BY slug ASC"
        ).fetchall()
    for r in rows:
        slug = str(r["slug"] or "").strip()
        if not slug or slug == "factory" or not PROJECT_SLUG_RE.fullmatch(slug):
            continue
        raw_p = str(r["canonical_path"] or "").strip()
        if not raw_p:
            continue
        p = Path(raw_p)
        if not p.is_absolute():
            p = (Path(sf_root) / p).resolve()
        out.append({"slug": slug, "path": p})
    return out


def sync_project_labs(
    db: Any,
    guard: Any,
    sf_root: Path,
    *,
    project_slug: str = "",
) -> dict[str, Any]:
    """Read-only sync of `configs/lab-registry.json` across active projects (or one authorized project).

    Guarantees:
      - Never mutates existing `github_candidates` `track`, `slot_key`, or `execution_policy`.
      - Only inserts brand-new GitHub repos via `INSERT OR IGNORE` with `execution_policy='metadata_only'`.
      - Reconciles removed/renamed lab slugs by setting `lab_status='removed_from_manifest'` and `removed_at`.
    """
    projects = resolve_registered_active_projects(db, sf_root)
    if project_slug:
        slug_clean = str(project_slug).strip()
        if not PROJECT_SLUG_RE.fullmatch(slug_clean) or slug_clean == "factory":
            raise ValueError(f"Invalid project_slug: {project_slug!r}")
        projects = [p for p in projects if p["slug"] == slug_clean]
        if not projects:
            raise PermissionError(f"Project '{slug_clean}' is not an active registered project")

    vol_root = getattr(getattr(guard, "config", None), "volume_root", None)
    now = utc_now_iso()
    synced_projects: list[dict[str, Any]] = []
    errors: list[dict[str, str]] = []
    total_entries = 0
    total_removed = 0

    for proj in projects:
        pslug = proj["slug"]
        proot = proj["path"]
        parsed, src_sha, status = read_lab_registry_fd_safe(proot, expected_volume_root=vol_root)
        if status == "not_present":
            continue
        if status != "ok" or parsed is None:
            errors.append({"project": pslug, "error": status})
            continue

        cands = parsed["candidates"]
        active_slugs = {c["lab_slug"] for c in cands}
        with db.transaction() as conn:
            for c in cands:
                conn.execute(
                    """
                    INSERT INTO project_lab_entries (
                        project_slug, lab_slug, canonical_repo, github_id, repo_url, docs_url,
                        pinned_sha, git_pin_status, pinned_digest_json, category, lab_status,
                        execution_mode, license_declared, notes_sanitized, source_sha256,
                        synced_at, removed_at
                    ) VALUES (?, ?, ?, NULL, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)
                    ON CONFLICT(project_slug, lab_slug) DO UPDATE SET
                        canonical_repo = excluded.canonical_repo,
                        repo_url = excluded.repo_url,
                        docs_url = excluded.docs_url,
                        pinned_sha = excluded.pinned_sha,
                        git_pin_status = excluded.git_pin_status,
                        pinned_digest_json = excluded.pinned_digest_json,
                        category = excluded.category,
                        lab_status = excluded.lab_status,
                        execution_mode = excluded.execution_mode,
                        license_declared = excluded.license_declared,
                        notes_sanitized = excluded.notes_sanitized,
                        source_sha256 = excluded.source_sha256,
                        synced_at = excluded.synced_at,
                        removed_at = NULL
                    """,
                    (
                        pslug,
                        c["lab_slug"],
                        c["canonical_repo"],
                        c["repo_url"],
                        c["docs_url"],
                        c["pinned_sha"],
                        c["git_pin_status"],
                        json.dumps(c["pinned_digest"], ensure_ascii=False, sort_keys=True),
                        c["category"],
                        c["lab_status"],
                        c["execution_mode"],
                        c["license_declared"],
                        c["notes_sanitized"],
                        src_sha,
                        now,
                    ),
                )
                if c["canonical_repo"]:
                    repo_low = c["canonical_repo"].lower()
                    conn.execute(
                        """
                        INSERT INTO resource_provenance (
                            repo, source_kind, project_slug, source_ref, first_seen_at, last_seen_at
                        ) VALUES (?, 'project_lab', ?, ?, ?, ?)
                        ON CONFLICT(repo, source_kind, project_slug, source_ref) DO UPDATE SET
                            last_seen_at = excluded.last_seen_at
                        """,
                        (repo_low, pslug, c["lab_slug"], now, now),
                    )
                    # Insert brand-new GitHub repos strictly as metadata_only watchlist;
                    # NEVER touch existing global `github_candidates` track/slot_key/execution_policy!
                    existing_cand = conn.execute(
                        "SELECT 1 FROM github_candidates WHERE repo_full_name = ? COLLATE NOCASE",
                        (c["canonical_repo"],),
                    ).fetchone()
                    if existing_cand is None:
                        conn.execute(
                            """
                            INSERT OR IGNORE INTO github_candidates (
                                id, repo_full_name, repo_url, track, slot_key, status,
                                description, why_useful, future_trigger, triage_reason,
                                execution_policy, domain_tags_json,
                                last_seen_at, created_at, updated_at
                            ) VALUES (?, ?, ?, 'idea_watchlist', '', 'watchlisted', ?, ?, ?, ?, 'metadata_only', ?, ?, ?, ?)
                            """,
                            (
                                new_id("gcand"),
                                c["canonical_repo"],
                                c["repo_url"],
                                c["notes_sanitized"][:240],
                                f"Project lab ({pslug}:{c['lab_slug']}, {c['category']})",
                                f"Managed inside {pslug}/configs/lab-registry.json (metadata_only)",
                                f"project_lab:{pslug}:{c['lab_status']}",
                                json.dumps(sorted({c["category"], f"project:{pslug}"})),
                                now,
                                now,
                                now,
                            ),
                        )

            # Reconcile removed/renamed slugs inside this project without deleting audit history
            existing_rows = conn.execute(
                "SELECT lab_slug FROM project_lab_entries WHERE project_slug = ? AND removed_at IS NULL",
                (pslug,),
            ).fetchall()
            removed_here = 0
            for er in existing_rows:
                if er["lab_slug"] not in active_slugs:
                    conn.execute(
                        """
                        UPDATE project_lab_entries
                           SET lab_status = 'removed_from_manifest', removed_at = ?, synced_at = ?
                         WHERE project_slug = ? AND lab_slug = ?
                        """,
                        (now, now, pslug, er["lab_slug"]),
                    )
                    removed_here += 1

        total_entries += len(cands)
        total_removed += removed_here
        synced_projects.append({
            "project_slug": pslug,
            "entries": len(cands),
            "removed": removed_here,
            "source_sha256": src_sha[:16],
        })

    return {
        "ok": not errors,
        "synced_projects": synced_projects,
        "total_entries": total_entries,
        "total_removed": total_removed,
        "errors": errors,
    }


def list_project_labs(
    db: Any,
    *,
    project_slug: str = "",
    status: str = "",
    include_removed: bool = False,
    limit: int = 100,
    offset: int = 0,
) -> dict[str, Any]:
    """Return bounded, server-filtered project lab entries enriched with revision review & drift state."""
    lim = max(1, min(200, int(limit)))
    off = max(0, int(offset))
    clauses: list[str] = []
    params: list[Any] = []
    if project_slug:
        pslug = str(project_slug).strip()
        if not PROJECT_SLUG_RE.fullmatch(pslug):
            raise ValueError(f"Invalid project_slug: {project_slug!r}")
        clauses.append("l.project_slug = ?")
        params.append(pslug)
    if status:
        clauses.append("l.lab_status = ?")
        params.append(str(status).strip().lower())
    if not include_removed:
        clauses.append("l.removed_at IS NULL")
    where = ("WHERE " + " AND ".join(clauses)) if clauses else ""

    with db.connection() as conn:
        total = int(
            conn.execute(f"SELECT COUNT(*) FROM project_lab_entries l {where}", params).fetchone()[0]
        )
        rows = conn.execute(
            f"""
            SELECT
                l.*,
                r.sha AS head_sha,
                r.decision AS head_decision,
                r.checked_at AS head_checked_at,
                r.evidence_json AS head_evidence_json,
                pr.sha AS pinned_reviewed_sha,
                pr.decision AS pinned_decision,
                pr.policy_state AS pinned_policy_state,
                pr.checked_at AS pinned_checked_at,
                pr.license_triage_json AS pinned_license_triage_json,
                pr.host_fit_json AS pinned_host_fit_json,
                c.stars,
                c.pushed_at AS candidate_pushed_at,
                c.execution_policy
            FROM project_lab_entries l
            LEFT JOIN resource_reviews r
              ON l.canonical_repo != '' AND r.repo = l.canonical_repo COLLATE NOCASE
            LEFT JOIN resource_review_revisions pr
              ON l.canonical_repo != '' AND l.pinned_sha != ''
             AND pr.repo = l.canonical_repo COLLATE NOCASE AND pr.sha = l.pinned_sha
            LEFT JOIN github_candidates c
              ON l.canonical_repo != '' AND c.repo_full_name = l.canonical_repo COLLATE NOCASE
            {where}
            ORDER BY l.project_slug ASC,
                     CASE l.lab_status
                         WHEN 'adopted' THEN 0
                         WHEN 'testing' THEN 1
                         WHEN 'queued' THEN 2
                         WHEN 'blocked_by_sandbox_gate' THEN 3
                         WHEN 'hold' THEN 4
                         WHEN 'rejected' THEN 5
                         ELSE 6
                     END ASC,
                     l.lab_slug ASC
            LIMIT ? OFFSET ?
            """,
            [*params, lim, off],
        ).fetchall()

    items: list[dict[str, Any]] = []
    for r in rows:
        d = dict(r)
        head_ev = _safe_load_json(d.pop("head_evidence_json", "{}"), {})
        pin_lic = _safe_load_json(d.pop("pinned_license_triage_json", "{}"), {})
        pin_host = _safe_load_json(d.pop("pinned_host_fit_json", "{}"), {})
        pinned_digest = _safe_load_json(d.pop("pinned_digest_json", "{}"), {})

        head_sha = str(d.get("head_sha") or "")
        pinned_sha = str(d.get("pinned_sha") or "")
        git_pin_status = str(d.get("git_pin_status") or "unpinned_or_package_pin")
        if git_pin_status == "local_archive":
            pin_drift = "local_archive"
        elif not pinned_sha:
            pin_drift = "unpinned_or_package_pin"
        elif head_sha and head_sha == pinned_sha:
            pin_drift = "aligned"
        elif head_sha:
            pin_drift = "behind_head"
        else:
            pin_drift = "unscreened_head"

        items.append({
            "project_slug": d["project_slug"],
            "lab_slug": d["lab_slug"],
            "canonical_repo": d["canonical_repo"],
            "repo_url": d["repo_url"],
            "docs_url": d["docs_url"],
            "category": d["category"],
            "lab_status": d["lab_status"],
            "execution_mode": d["execution_mode"],
            "execution_policy": "metadata_only",
            "license_declared": d["license_declared"],
            "notes": d["notes_sanitized"],
            "pinned_sha": pinned_sha,
            "git_pin_status": git_pin_status,
            "pin_drift_status": pin_drift,
            "pinned_digest": pinned_digest,
            "head_sha": head_sha,
            "head_decision": d.get("head_decision") or "",
            "head_checked_at": d.get("head_checked_at") or "",
            "pinned_reviewed": bool(d.get("pinned_reviewed_sha")),
            "pinned_decision": d.get("pinned_decision") or "",
            "pinned_policy_state": d.get("pinned_policy_state") or "",
            "license_triage": pin_lic or (head_ev.get("license_triage") if isinstance(head_ev, dict) else {}) or {},
            "host_fit": pin_host or (head_ev.get("host_fit") if isinstance(head_ev, dict) else {}) or {},
            "stars": d.get("stars"),
            "synced_at": d["synced_at"],
            "removed_at": d["removed_at"],
        })

    return {"ok": True, "total": total, "limit": lim, "offset": off, "items": items}


def _safe_load_json(raw: Any, default: Any) -> Any:
    if isinstance(raw, type(default)):
        return raw
    if not raw:
        return default
    try:
        parsed = json.loads(str(raw))
        return parsed if isinstance(parsed, type(default)) else default
    except (TypeError, ValueError):
        return default
