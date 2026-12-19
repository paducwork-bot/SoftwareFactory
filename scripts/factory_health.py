#!/usr/bin/env python3
"""
SoftwareFactory Unified Health, Quality Gates & Manifest Engine
================================================================
Single source of truth for:
  - factory.yaml parsing, drift detection, and project registration
  - Unified project scaffolding (used by both `sf new` and Dashboard API)
  - Feature map validation (matching scripts/validate-feature-map.py)
  - Git hygiene & committed-secrets auditing (no false positives on gitignored .env)
  - Quality Gates G0-G4 evaluation & transparent Project Health Score (0-100)
  - Factory-wide health checks & dashboard/data/ JSON generation

Zero external dependencies (Python 3 standard library only).
"""

from __future__ import annotations

import argparse
import functools
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

# ── Constants ──────────────────────────────────────────────

VALID_CATEGORIES = ("ai", "automation", "learning", "products", "tools")

TEMPLATE_ALIASES = {
    "nextjs-app": "web-app",
    "cloudflare-worker": "edge-service",
    "tg-bot": "edge-service",
    "python-automation": "python-engine",
    "chrome-extension": "browser-extension",
}

PRUNE_DIRS = {
    "node_modules",
    ".venv",
    "venv",
    ".git",
    ".next",
    ".turbo",
    ".plasmo",
    ".pnpm-store",
    ".playwright-cli",
    ".chrome-test-profile",
    ".chrome-feedcontrol-profile",
    ".chrome-profile-run",
    ".tmp",
    "dist",
    "build",
    "coverage",
    "__pycache__",
    "referral-source-code",
    "artifacts",
    "output",
    "data",
    ".wrangler",
    "target",
    ".pyrogram",
    ".mission-artifacts",
}

_SECRET_BYTE_NEEDLES = (
    b"PRIVATE KEY-----",
    b"sk-",
    b"sk-ant-",
    b"sk_live_",
    b"ghp_",
    b"github_pat_",
    b"AIza",
    b"ya29.",
    b"GOCSPX-",
    b"AKIA",
)

TEST_DIR_NAMES = {"tests", "test", "__tests__", "e2e", "spec"}
TEST_CONFIG_NAMES = {
    "vitest.config.ts",
    "vitest.config.js",
    "vitest.config.mjs",
    "jest.config.ts",
    "jest.config.js",
    "jest.config.cjs",
    "jest.config.mjs",
    "pytest.ini",
    "playwright.config.ts",
    "playwright.config.js",
}
LINT_CONFIG_PREFIXES = (
    "eslint.config.",
    ".eslintrc",
    "biome.json",
    ".prettierrc",
    "prettier.config.",
    "ruff.toml",
    ".ruff.toml",
    ".flake8",
)
DEPLOY_FILE_NAMES = {
    "wrangler.toml",
    "wrangler.json",
    "wrangler.jsonc",
    "Dockerfile",
    "docker-compose.yml",
    "docker-compose.yaml",
    "fly.toml",
    "vercel.json",
    "netlify.toml",
    "Procfile",
}

TRACKED_SECRET_FILE_RE = re.compile(
    r"(^|/)(\.env(\..+)?|\.dev\.vars|credentials\.json|rclone\.conf|"
    r"dashboard-auth\.json|tool-connectors-config\.json|ai-cli-config\.json|ai-cli-runs\.json|web-qa-accounts\.json|"
    r"application-backup\.key|id_rsa|id_ed25519|"
    r".*\.pem|.*\.key|.*\.p12|.*\.p8|.*\.pfx|.*\.jks|.*\.secret|.*\.session|.*\.keystore)$",
    re.IGNORECASE,
)
SAFE_EXAMPLE_RE = re.compile(r"\.(example|sample|template|dist)$", re.IGNORECASE)
LIVE_SECRET_VALUE_RE = re.compile(
    r"("
    r"-----BEGIN (?:RSA |EC |DSA |OPENSSH |PGP )?PRIVATE KEY-----|"
    r"\bsk-(?:proj-|ant-)?[A-Za-z0-9_-]{20,}\b|"
    r"\bsk_live_[A-Za-z0-9]{16,}\b|"
    r"\bghp_[A-Za-z0-9]{20,}\b|"
    r"\bgithub_pat_[A-Za-z0-9_]{20,}\b|"
    r"\bAIza[0-9A-Za-z_-]{35}\b|"
    r"\bya29\.[A-Za-z0-9._-]{20,}\b|"
    r"\bGOCSPX-[A-Za-z0-9._-]{12,}\b|"
    r"\bAKIA[0-9A-Z]{16}\b"
    r")"
)
DANGEROUS_EXEC_RE = re.compile(
    r"(subprocess\.(?:run|Popen|call|check_call|check_output)\([^)\n]*shell\s*=\s*True|"
    r"child_process\.exec\s*\(|"
    r"\bos\.system\s*\()"
)

TEMPLATE_PLACEHOLDERS = (
    "[Project Name]",
    "[One-liner description]",
    "[learning | automation | ai | tools | products]",
    "[System diagram",
    "[High-level overview",
)

BACKUP_MAX_AGE_HOURS = 36.0
ACTIVE_DOC_STALE_DAYS = 14
PAUSED_DOC_STALE_DAYS = 90
SANDBOX_DEFAULT_TTL_DAYS = 30

# ── Paths & Subprocess Helpers ─────────────────────────────


def get_sf_root(override: str | Path | None = None) -> Path:
    if override:
        return Path(override).resolve()
    env_root = os.environ.get("SF_ROOT")
    if env_root:
        return Path(env_root).resolve()
    return Path(__file__).resolve().parent.parent


@functools.lru_cache(maxsize=1)
def get_git_bin() -> str:
    """Prefer direct git binary to avoid slow macOS Xcode shim overhead."""
    for candidate in (
        "/opt/homebrew/bin/git",
        "/Library/Developer/CommandLineTools/usr/bin/git",
        "/usr/local/bin/git",
    ):
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return shutil.which("git") or "git"


def _fmt_kb_human(kb: int) -> str:
    if kb < 0:
        return "?"
    if kb < 1024:
        return f"{kb}K"
    mb = kb / 1024.0
    if mb < 1024.0:
        return f"{mb:.0f}M" if mb >= 10 else f"{mb:.1f}M"
    gb = mb / 1024.0
    return f"{gb:.0f}G" if gb >= 100 else f"{gb:.1f}G"


def _du_kb_fast(path: Path, timeout: float = 15.0) -> int:
    try:
        res = subprocess.run(
            ["du", "-sk", str(path)],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        if res.returncode == 0 and res.stdout.strip():
            return int(res.stdout.split()[0])
    except Exception:
        pass
    return -1


_DISK_SIZE_CACHE_LOCK = threading.Lock()
_DISK_SIZE_CACHE_MEM: dict[str, tuple[int, dict[str, dict[str, Any]]]] = {}


def _load_disk_size_cache(sf_root: Path) -> dict[str, dict[str, Any]]:
    cache_path = sf_root / "dashboard" / "data" / ".disk-size-cache.json"
    root_key = str(sf_root)
    try:
        if cache_path.is_file():
            mtime_ns = cache_path.stat().st_mtime_ns
            with _DISK_SIZE_CACHE_LOCK:
                cached = _DISK_SIZE_CACHE_MEM.get(root_key)
                if cached is not None and cached[0] == mtime_ns:
                    return dict(cached[1])
            data = json.loads(cache_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                with _DISK_SIZE_CACHE_LOCK:
                    _DISK_SIZE_CACHE_MEM[root_key] = (mtime_ns, dict(data))
                return data
    except Exception:
        pass
    return {}


def _save_disk_size_cache(sf_root: Path, cache: dict[str, dict[str, Any]]) -> None:
    cache_path = sf_root / "dashboard" / "data" / ".disk-size-cache.json"
    root_key = str(sf_root)
    try:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = cache_path.with_suffix(f".tmp.{os.getpid()}.{threading.get_ident()}")
        tmp.write_text(json.dumps(cache, separators=(",", ":")), encoding="utf-8")
        os.replace(tmp, cache_path)
        mtime_ns = cache_path.stat().st_mtime_ns
        with _DISK_SIZE_CACHE_LOCK:
            _DISK_SIZE_CACHE_MEM[root_key] = (mtime_ns, dict(cache))
    except Exception:
        pass


def _run_git(repo_dir: Path, args: list[str], timeout: float = 3.0) -> tuple[int, str, str]:
    git_bin = get_git_bin()
    try:
        res = subprocess.run(
            [git_bin, "-C", str(repo_dir), *args],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        return res.returncode, res.stdout, res.stderr
    except Exception as exc:
        return 1, "", str(exc)


def disk_size_human(path: Path, timeout: float = 5.0) -> str:
    try:
        res = subprocess.run(
            ["du", "-sh", str(path)],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        if res.returncode == 0 and res.stdout.strip():
            return res.stdout.split()[0]
    except Exception:
        pass
    return "?"


def disk_size_human_cached(sf_root: Path, path: Path, *, ttl: float = 300.0, timeout: float = 15.0) -> str:
    """Return human-readable disk size using the shared mtime-validated .disk-size-cache.json."""
    if not path.exists():
        return "?"
    cache = _load_disk_size_cache(sf_root)
    key = str(path)
    try:
        mtime_ns = path.stat().st_mtime_ns
    except OSError:
        mtime_ns = -1
    now_ts = time.time()
    hit = cache.get(key)
    if (
        isinstance(hit, dict)
        and hit.get("mtime_ns") == mtime_ns
        and isinstance(hit.get("kb"), int)
        and hit["kb"] >= 0
        and (now_ts - float(hit.get("ts", 0.0))) < ttl
    ):
        return _fmt_kb_human(int(hit["kb"]))
    kb = _du_kb_fast(path, timeout=timeout)
    if kb >= 0:
        cache[key] = {"mtime_ns": mtime_ns, "kb": kb, "ts": now_ts}
        _save_disk_size_cache(sf_root, cache)
        return _fmt_kb_human(kb)
    if isinstance(hit, dict) and isinstance(hit.get("kb"), int) and hit["kb"] >= 0:
        return _fmt_kb_human(int(hit["kb"]))
    return "?"


_EXTERNAL_ROOTS_CACHE_LOCK = threading.Lock()
_EXTERNAL_ROOTS_CACHE: dict[str, tuple[tuple[int, int, str], dict[str, Path]]] = {}
_FORBIDDEN_SYSTEM_ROOTS = (
    "/etc",
    "/System",
    "/Library",
    "/usr",
    "/bin",
    "/sbin",
    "/private/etc",
    "/private/var/db",
)
_FORBIDDEN_VOLUME_DIRS = ("System", "DockerData", ".pnpm-store", "tmp")


def load_project_ignore_dirs(project_dir: Path) -> set[str]:
    """Read optional root-level `.sfignore` directory names to skip during scans."""
    ign_path = project_dir / ".sfignore"
    if not ign_path.is_file():
        return set()
    ignored: set[str] = set()
    try:
        for raw in ign_path.read_text(encoding="utf-8", errors="ignore").splitlines():
            line = raw.strip().strip("/")
            if line and not line.startswith("#") and "/" not in line and "\\" not in line:
                ignored.add(line)
    except OSError:
        pass
    return ignored


def resolve_manifest_project_path(
    sf_root: Path,
    declared_path: str,
    *,
    require_exists: bool = True,
) -> tuple[Path | None, bool]:
    """Resolve a `factory.yaml` project `path` safely.

    Returns `(resolved_path, is_external)`.
    External paths must be explicitly declared as absolute non-symlink directories
    strictly outside `sf_root`, never an ancestor of `sf_root`, never inside `$HOME`
    or OS system roots, and staying inside `SF_STORAGE_VOLUME` (excluding internal
    volume dirs like `System/` and `DockerData/`) whenever `sf_root` is on it.
    """
    raw_str = str(declared_path or "").strip()
    if not raw_str or "\x00" in raw_str:
        return None, False

    raw_obj = Path(raw_str)
    if ".." in raw_obj.parts:
        return None, False

    sf_root_res = sf_root.resolve(strict=False)
    if not raw_obj.is_absolute():
        cand = sf_root / raw_obj
        try:
            if cand.is_symlink():
                return None, False
            resolved = cand.resolve(strict=require_exists)
        except OSError:
            return None, False
        if resolved == sf_root_res or not resolved.is_relative_to(sf_root_res):
            return None, False
        if require_exists and not resolved.is_dir():
            return None, False
        return resolved, False

    try:
        if raw_obj.is_symlink():
            return None, False
        resolved = raw_obj.resolve(strict=require_exists)
    except OSError:
        return None, False

    if require_exists and not resolved.is_dir():
        return None, False

    # Reject sf_root itself, anything inside sf_root, and any ancestor (e.g. `/` or `/Volumes/WD_BLACK/Documents`).
    if resolved == sf_root_res or resolved.is_relative_to(sf_root_res) or sf_root_res.is_relative_to(resolved):
        return None, False

    home_res = Path.home().resolve(strict=False)
    if resolved == home_res or resolved.is_relative_to(home_res):
        return None, False

    for sys_root_str in _FORBIDDEN_SYSTEM_ROOTS:
        sys_root = Path(sys_root_str).resolve(strict=False)
        if resolved == sys_root or resolved.is_relative_to(sys_root):
            return None, False

    vol_env = os.environ.get("SF_STORAGE_VOLUME", "/Volumes/WD_BLACK").strip() or "/Volumes/WD_BLACK"
    vol_root = Path(vol_env).resolve(strict=False)
    if sf_root_res.is_relative_to(vol_root):
        if resolved == vol_root or not resolved.is_relative_to(vol_root):
            return None, False
        for forbidden in _FORBIDDEN_VOLUME_DIRS:
            f_dir = vol_root / forbidden
            if resolved == f_dir or resolved.is_relative_to(f_dir):
                return None, False

    return resolved, True


def get_external_project_roots(sf_root: Path) -> dict[str, Path]:
    """Return `{slug: resolved_dir}` for all valid, existing external projects in `factory.yaml`."""
    fy = sf_root / "factory.yaml"
    if not fy.is_file():
        return {}
    try:
        st = fy.stat()
    except OSError:
        return {}
    vol_env = os.environ.get("SF_STORAGE_VOLUME", "/Volumes/WD_BLACK").strip() or "/Volumes/WD_BLACK"
    root_key = str(sf_root.resolve(strict=False))
    sig = (st.st_mtime_ns, st.st_size, vol_env)
    with _EXTERNAL_ROOTS_CACHE_LOCK:
        hit = _EXTERNAL_ROOTS_CACHE.get(root_key)
        if hit is not None and hit[0] == sig:
            return dict(hit[1])

    roots: dict[str, Path] = {}
    manifest_projects = parse_factory_manifest(sf_root).get("projects") or {}
    for slug, meta in manifest_projects.items():
        declared = str(meta.get("path") or "").strip()
        if not declared or not Path(declared).is_absolute():
            continue
        resolved, is_ext = resolve_manifest_project_path(sf_root, declared, require_exists=True)
        if resolved is not None and is_ext:
            roots[slug] = resolved

    with _EXTERNAL_ROOTS_CACHE_LOCK:
        _EXTERNAL_ROOTS_CACHE[root_key] = (sig, dict(roots))
    return roots


def resolve_registered_external_project(sf_root: Path, slug: str) -> Path | None:
    """Resolve an explicitly registered external project slug from `factory.yaml`."""
    if not slug or not re.fullmatch(r"[a-zA-Z0-9_-]+", slug):
        return None
    return get_external_project_roots(sf_root).get(slug)


def find_project_slug_for_path(sf_root: Path, target_path: Path) -> str:
    """Return the registered external project slug owning `target_path`, or empty string."""
    try:
        resolved = target_path.resolve(strict=False)
    except OSError:
        return ""
    for slug, ext_root in get_external_project_roots(sf_root).items():
        if resolved == ext_root or resolved.is_relative_to(ext_root):
            return slug
    return ""


def resolve_project_dir(sf_root: Path, target: str) -> Path | None:
    """Resolve a filesystem path or a project name in projects/, archive/, or external manifest entries."""
    p = Path(target)
    if p.is_dir():
        return p.resolve()
    rel = sf_root / target
    if rel.is_dir():
        return rel.resolve()

    projects_dir = sf_root / "projects"
    if projects_dir.is_dir():
        for cat_dir in sorted(projects_dir.iterdir()):
            if cat_dir.is_dir() and not cat_dir.name.startswith("."):
                cand = cat_dir / target
                if cand.is_dir():
                    return cand.resolve()

    archive_dir = sf_root / "archive"
    if archive_dir.is_dir():
        for q_dir in sorted(archive_dir.iterdir()):
            if q_dir.is_dir() and not q_dir.name.startswith("."):
                cand = q_dir / target
                if cand.is_dir():
                    return cand.resolve()

    ext = resolve_registered_external_project(sf_root, target)
    if ext is not None:
        return ext
    return None


# ── Manifest (factory.yaml) Parsing & Mutation ─────────────


def parse_factory_manifest(sf_root: Path) -> dict[str, Any]:
    """Parse projects, cleanup, and storage settings from factory.yaml without PyYAML."""
    fy = sf_root / "factory.yaml"
    manifest: dict[str, Any] = {
        "exists": fy.is_file(),
        "path": str(fy),
        "projects": {},
        "cleanup": {"sandbox_ttl_days": SANDBOX_DEFAULT_TTL_DAYS},
        "storage": {"internal_min_free_gb": 20, "wd_black_min_free_gb": 200},
    }
    if not fy.is_file():
        return manifest

    section = None
    cur_proj: str | None = None
    in_health_urls = False

    for raw_line in fy.read_text(encoding="utf-8", errors="ignore").splitlines():
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue

        # Top-level section
        if not raw_line.startswith(" "):
            section = stripped.rstrip(":")
            cur_proj = None
            in_health_urls = False
            continue

        if section == "projects":
            m_proj = re.match(r"^  ([a-zA-Z0-9_-]+):\s*$", raw_line)
            if m_proj:
                cur_proj = m_proj.group(1)
                in_health_urls = False
                manifest["projects"][cur_proj] = {
                    "display_name": "",
                    "category": "other",
                    "status": "paused",
                    "pinned": False,
                    "pin_order": 999,
                    "path": "",
                    "tech": [],
                    "description": "",
                    "repo": "",
                    "created": "",
                    "health_urls": [],
                }
                continue

            if cur_proj:
                entry = manifest["projects"][cur_proj]
                if in_health_urls:
                    m_item = re.match(r"^\s+-\s+(.+)", raw_line)
                    if m_item:
                        entry["health_urls"].append(m_item.group(1).strip().strip("\"'"))
                        continue
                    in_health_urls = False

                m_kv = re.match(r"^\s+([a-zA-Z0-9_]+):\s*(.*)$", raw_line)
                if m_kv:
                    key, val = m_kv.group(1), m_kv.group(2).strip()
                    if key == "tech":
                        m_list = re.match(r"^\[(.*)\]$", val)
                        if m_list:
                            entry["tech"] = [
                                t.strip().strip("\"'")
                                for t in m_list.group(1).split(",")
                                if t.strip()
                            ]
                    elif key == "health_urls":
                        if val.startswith("[") and val.endswith("]"):
                            entry["health_urls"] = [
                                u.strip().strip("\"'")
                                for u in val[1:-1].split(",")
                                if u.strip()
                            ]
                        else:
                            in_health_urls = True
                    elif key == "pinned":
                        if val and val[0] not in ("\"", "'") and " #" in val:
                            val = val.split(" #", 1)[0].rstrip()
                        entry["pinned"] = val.strip("\"'").lower() in ("true", "1", "yes")
                    elif key == "pin_order":
                        if val and val[0] not in ("\"", "'") and " #" in val:
                            val = val.split(" #", 1)[0].rstrip()
                        try:
                            entry["pin_order"] = int(val.strip("\"'"))
                        except ValueError:
                            entry["pin_order"] = 999
                    elif key in ("display_name", "category", "status", "path", "description", "repo", "created"):
                        if val and val[0] not in ("\"", "'") and " #" in val:
                            val = val.split(" #", 1)[0].rstrip()
                        entry[key] = val.strip("\"'")

        elif section == "cleanup":
            m_ttl = re.match(r"^\s+sandbox_ttl_days:\s*(\d+)", raw_line)
            if m_ttl:
                manifest["cleanup"]["sandbox_ttl_days"] = int(m_ttl.group(1))

        elif section == "storage":
            m_int = re.match(r"^\s+internal_min_free_gb:\s*(\d+)", raw_line)
            if m_int:
                manifest["storage"]["internal_min_free_gb"] = int(m_int.group(1))
            m_wd = re.match(r"^\s+(?:wd_black|external)_min_free_gb:\s*(\d+)", raw_line)
            if m_wd:
                manifest["storage"]["wd_black_min_free_gb"] = int(m_wd.group(1))

    return manifest


VALID_STATUSES = ("active", "paused", "archived", "sandbox")


def _atomic_write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp.{os.getpid()}.{id(content)}")
    try:
        tmp.write_text(content, encoding="utf-8")
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def _yaml_escape_scalar(val: str) -> str:
    return (
        str(val or "")
        .replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\r", " ")
        .replace("\n", " ")
    )


def register_project_in_manifest(
    sf_root: Path,
    name: str,
    category: str,
    status: str = "paused",
    rel_path: str | None = None,
    tech: list[str] | None = None,
    description: str = "",
    repo: str = "",
) -> dict[str, Any]:
    """Append a project entry under `projects:` in factory.yaml while preserving formatting."""
    fy = sf_root / "factory.yaml"
    if not fy.is_file():
        return {"ok": False, "registered": False, "reason": "factory.yaml not found"}
    if status not in VALID_STATUSES:
        return {"ok": False, "registered": False, "reason": f"invalid status: {status}"}

    existing = parse_factory_manifest(sf_root)["projects"]
    if name in existing:
        return {"ok": True, "registered": False, "reason": "already registered"}

    rel_path = (rel_path or f"projects/{category}/{name}").replace("\r", "").replace("\n", "")
    created = datetime.now().strftime("%Y-%m")
    clean_tech = [re.sub(r"[\r\n,\[\]]+", "", str(t)).strip() for t in (tech or []) if str(t).strip()]
    tech_str = ", ".join(clean_tech)
    desc_escaped = _yaml_escape_scalar(description)
    repo_escaped = _yaml_escape_scalar(repo)
    block = (
        f"\n  {name}:\n"
        f"    category: {category}\n"
        f"    status: {status}\n"
        f"    path: {rel_path}\n"
        f"    tech: [{tech_str}]\n"
        f'    description: "{desc_escaped}"\n'
        f'    repo: "{repo_escaped}"\n'
        f'    created: "{created}"\n'
    )

    lines = fy.read_text(encoding="utf-8").splitlines(keepends=True)
    in_projects = False
    insert_idx = len(lines)
    for idx, line in enumerate(lines):
        if line.startswith("projects:"):
            in_projects = True
            continue
        if in_projects and line.strip() and not line.startswith(" ") and not line.startswith("#"):
            insert_idx = idx
            break

    # Walk backwards over trailing blank/comment separator lines right before next section
    while insert_idx > 0 and (
        lines[insert_idx - 1].strip() == "" or lines[insert_idx - 1].startswith("#")
    ):
        insert_idx -= 1

    if not in_projects:
        lines.append("\nprojects:\n")
        insert_idx = len(lines)

    new_lines = lines[:insert_idx] + [block] + lines[insert_idx:]
    _atomic_write_text(fy, "".join(new_lines))
    return {"ok": True, "registered": True, "path": str(fy)}


def update_project_in_manifest(
    sf_root: Path,
    name: str,
    new_status: str = "",
    new_path: str = "",
) -> bool:
    """Update status and/or path for an existing project in factory.yaml."""
    fy = sf_root / "factory.yaml"
    if not fy.is_file():
        return False

    lines = fy.read_text(encoding="utf-8").splitlines(keepends=True)
    in_projects = False
    cur = None
    found = False
    out = []
    for line in lines:
        if line.startswith("projects:"):
            in_projects = True
        elif in_projects and line.strip() and not line.startswith(" ") and not line.startswith("#"):
            in_projects = False

        if in_projects:
            m = re.match(r"^  ([a-zA-Z0-9_-]+):\s*$", line)
            if m:
                cur = m.group(1)
                if cur == name:
                    found = True
            elif cur == name:
                if new_status and re.match(r"^\s+status:\s*", line):
                    line = f"    status: {new_status}\n"
                elif new_path and re.match(r"^\s+path:\s*", line):
                    line = f"    path: {new_path}\n"
        out.append(line)

    if not found:
        return False
    _atomic_write_text(fy, "".join(out))
    return True


def list_templates(sf_root: Path) -> list[dict[str, Any]]:
    """Discover available templates dynamically from shared/templates/*/template.json."""
    tpl_root = sf_root / "shared" / "templates"
    items: list[dict[str, Any]] = []
    if not tpl_root.is_dir():
        return items
    for d in sorted(tpl_root.iterdir()):
        if not d.is_dir() or d.name.startswith("."):
            continue
        meta_path = d / "template.json"
        meta: dict[str, Any] = {
            "id": d.name,
            "name": d.name,
            "tier": "phase-2",
            "runtime": "other",
            "description": "",
            "tech": [],
            "patterns": [],
        }
        if meta_path.is_file():
            try:
                loaded = json.loads(meta_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    meta.update(loaded)
                    meta["id"] = d.name
            except (OSError, json.JSONDecodeError):
                pass
        meta["path"] = str(d)
        items.append(meta)

    tier_order = {"phase-1": 0, "phase-2": 1}
    items.sort(key=lambda x: (tier_order.get(x.get("tier", ""), 9), x["id"]))
    return items


def scaffold_project(
    sf_root: Path,
    name: str,
    category: str = "tools",
    template: str = "",
    status: str = "paused",
    description: str = "",
    register: bool = True,
) -> dict[str, Any]:
    """Unified project scaffolder used by both `sf new` and Dashboard API."""
    name = name.strip()
    category = category.strip() or "tools"
    raw_template = template.strip()
    template = TEMPLATE_ALIASES.get(raw_template, raw_template)

    if not name:
        return {"ok": False, "error": "Project name is required"}
    if not re.match(r"^[a-z][a-z0-9-]*$", name):
        return {
            "ok": False,
            "error": "Name must be kebab-case starting with a lowercase letter (a-z, 0-9, -)",
        }
    if category not in VALID_CATEGORIES:
        return {
            "ok": False,
            "error": f"Invalid category '{category}'. Expected one of: {', '.join(VALID_CATEGORIES)}",
        }

    status = (status or "paused").strip()
    if status not in VALID_STATUSES:
        return {
            "ok": False,
            "error": f"Invalid status '{status}'. Expected one of: {', '.join(VALID_STATUSES)}",
        }

    project_dir = sf_root / "projects" / category / name
    if project_dir.exists():
        return {"ok": False, "error": f"Project already exists: {project_dir}"}

    applied_template = None
    template_tech: list[str] = []
    if template:
        tpl_root = (sf_root / "shared" / "templates").resolve()
        known_ids = {t["id"] for t in list_templates(sf_root)}
        if not re.fullmatch(r"[a-z0-9-]+", template) or template not in known_ids:
            available = ", ".join(sorted(known_ids))
            return {
                "ok": False,
                "error": f"Template not found: {raw_template}. Available: {available}",
            }
        tpl_dir = (tpl_root / template).resolve()
        if tpl_dir.parent != tpl_root or not tpl_dir.is_dir():
            available = ", ".join(sorted(known_ids))
            return {
                "ok": False,
                "error": f"Template not found: {raw_template}. Available: {available}",
            }
        meta_path = tpl_dir / "template.json"
        if meta_path.is_file():
            try:
                tmeta = json.loads(meta_path.read_text(encoding="utf-8"))
                template_tech = list(tmeta.get("tech", []))
            except (OSError, json.JSONDecodeError):
                pass
        project_dir.mkdir(parents=True, exist_ok=True)
        shutil.copytree(
            tpl_dir,
            project_dir,
            dirs_exist_ok=True,
            ignore=shutil.ignore_patterns(".gitkeep", "template.json", "__pycache__", "*.pyc", ".DS_Store"),
        )
        # Personalize starter manifest names/identifiers to prevent Worker & bundle ID collisions
        snake_name = name.replace("-", "_")
        compact_id = re.sub(r"[^a-z0-9]", "", name.lower()) or "app"
        replacements = [
            (f"{template}-starter", name),
            ("desktop_app_starter", snake_name),
            ("com.softwarefactory.desktopstarter", f"com.softwarefactory.{compact_id}"),
            ("Desktop App Starter", name),
            ("SoftwareFactory Extension Starter", name),
        ]
        for rel_manifest in (
            "package.json",
            "wrangler.jsonc",
            "pyproject.toml",
            "app.json",
            "wxt.config.ts",
            "src-tauri/tauri.conf.json",
            "src-tauri/Cargo.toml",
            "src-tauri/src/main.rs",
        ):
            mf = project_dir / rel_manifest
            if mf.is_file():
                try:
                    raw_txt = mf.read_text(encoding="utf-8")
                    upd = raw_txt
                    for old_tok, new_tok in replacements:
                        upd = upd.replace(old_tok, new_tok)
                    if upd != raw_txt:
                        mf.write_text(upd, encoding="utf-8")
                except OSError:
                    pass
        applied_template = template
    else:
        project_dir.mkdir(parents=True, exist_ok=True)

    # Initialize project-os from base-project-os (including verification/feature-index.json)
    pos_dir = project_dir / "project-os"
    for sub in ("decisions", "specs/active", "specs/planned", "verification/features"):
        (pos_dir / sub).mkdir(parents=True, exist_ok=True)

    base = sf_root / "shared" / "agent-config" / "base-project-os"
    today = datetime.now().strftime("%Y-%m-%d")
    if base.is_dir():
        for md_file in base.glob("*.md"):
            content = md_file.read_text(encoding="utf-8", errors="ignore")
            if md_file.name == "context.md":
                content = content.replace("[Project Name]", name)
                content = content.replace("[learning | automation | ai | tools | products]", category)
                if description:
                    content = content.replace("[One-liner description]", description)
            elif md_file.name == "current-state.md":
                content = re.sub(r"Updated:\s*\[.*?\]", f"Updated: {today}", content)
            (pos_dir / md_file.name).write_text(content, encoding="utf-8")

        ver_src = base / "verification"
        for ver_file in ("README.md", "feature-index.json"):
            src = ver_src / ver_file
            dst = pos_dir / "verification" / ver_file
            if src.is_file() and not dst.exists():
                shutil.copy2(src, dst)

    readme = project_dir / "README.md"
    if not readme.exists():
        desc_line = description or "[One-liner description]"
        readme.write_text(
            f"# {name}\n\n"
            f"> {desc_line}\n\n"
            f"## Quick Start\n\n"
            f"```bash\n"
            f"cd {project_dir}\n"
            f"```\n\n"
            f"## Factory\n\n"
            f"Part of SoftwareFactory. Category: `{category}`.\n",
            encoding="utf-8",
        )

    gitignore = project_dir / ".gitignore"
    if not gitignore.exists():
        gitignore.write_text(
            "node_modules/\n.env\n.env.local\n.dev.vars\n*.pyc\n__pycache__/\n"
            ".venv/\ndist/\nbuild/\n.next/\n.turbo/\n.output/\n.wxt/\ntarget/\n.chrome-profile\n",
            encoding="utf-8",
        )

    reg_result = {"ok": True, "registered": False}
    if register and (sf_root / "factory.yaml").is_file():
        reg_result = register_project_in_manifest(
            sf_root=sf_root,
            name=name,
            category=category,
            status=status,
            rel_path=f"projects/{category}/{name}",
            tech=template_tech,
            description=description,
        )

    return {
        "ok": True,
        "name": name,
        "category": category,
        "template": applied_template,
        "path": str(project_dir),
        "registered_in_manifest": bool(reg_result.get("registered")),
    }


# ── Feature Map Inspection ─────────────────────────────────


def inspect_feature_map(project_dir: Path) -> dict[str, Any]:
    """Validate project-os/verification/feature-index.json matching validate-feature-map.py."""
    verification = project_dir / "project-os" / "verification"
    index_path = verification / "feature-index.json"
    readme_path = verification / "README.md"

    result: dict[str, Any] = {
        "exists": index_path.is_file() and readme_path.is_file(),
        "valid": False,
        "total_features": 0,
        "mapped": 0,
        "covered": 0,
        "error": None,
    }
    if not result["exists"]:
        result["error"] = "README.md or feature-index.json is missing"
        return result

    try:
        index = json.loads(index_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        result["error"] = f"invalid index: {exc}"
        return result

    if index.get("version") != 1 or not isinstance(index.get("features"), list):
        result["error"] = "index requires version 1 and a features array"
        return result

    ids: set[str] = set()
    mapped = 0
    covered = 0

    for entry in index["features"]:
        if not isinstance(entry, dict):
            result["error"] = "feature registry entry must be an object"
            return result
        feature_id = entry.get("id")
        status = entry.get("status")
        spec_ref = entry.get("spec")
        if not isinstance(feature_id, str) or feature_id in ids:
            result["error"] = "feature IDs must be unique strings"
            return result
        ids.add(feature_id)
        if status not in {"mapped", "covered"}:
            result["error"] = f"{feature_id}: status must be mapped or covered"
            return result
        if not isinstance(spec_ref, str) or not spec_ref.startswith("features/") or ".." in Path(spec_ref).parts:
            result["error"] = f"{feature_id}: invalid spec path"
            return result
        spec_path = (verification / spec_ref).resolve()
        try:
            spec_path.relative_to(verification.resolve())
        except ValueError:
            result["error"] = f"{feature_id}: invalid spec path"
            return result
        if not spec_path.is_file():
            result["error"] = f"{feature_id}: spec is missing"
            return result
        try:
            spec = json.loads(spec_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            result["error"] = f"{feature_id}: invalid spec: {exc}"
            return result
        if not isinstance(spec, dict):
            result["error"] = f"{feature_id}: spec must be a JSON object"
            return result
        if spec.get("id") != feature_id or spec.get("status") != status:
            result["error"] = f"{feature_id}: registry/spec identity or status mismatch"
            return result
        for field in ("context", "flow", "scenarios", "coverage", "repairPaths"):
            if field not in spec:
                result["error"] = f"{feature_id}: missing {field}"
                return result

        proj_root_resolved = project_dir.resolve()

        def _safe_proj_rel(raw_p: Any) -> Path | None:
            if not isinstance(raw_p, str) or not raw_p.strip():
                return None
            p_obj = Path(raw_p)
            if p_obj.is_absolute() or ".." in p_obj.parts:
                return None
            try:
                resolved = (proj_root_resolved / p_obj).resolve()
                resolved.relative_to(proj_root_resolved)
                return resolved
            except (OSError, ValueError):
                return None

        ctx_p = _safe_proj_rel(spec["context"])
        if ctx_p is None or not ctx_p.is_file():
            result["error"] = f"{feature_id}: context path is missing"
            return result
        if not isinstance(spec["flow"], list) or not isinstance(spec["coverage"], list) or not isinstance(spec["repairPaths"], list) or not isinstance(spec["scenarios"], list):
            result["error"] = f"{feature_id}: flow, scenarios, coverage, and repairPaths must be arrays"
            return result
        for node in spec["flow"]:
            if not isinstance(node, dict) or not isinstance(node.get("path"), str):
                result["error"] = f"{feature_id}: invalid flow entry"
                return result
            np = _safe_proj_rel(node["path"])
            if np is None or not np.exists():
                result["error"] = f"{feature_id}: flow path is missing: {node['path']}"
                return result
        for cov in spec["coverage"]:
            if not isinstance(cov, dict) or not isinstance(cov.get("path"), str):
                result["error"] = f"{feature_id}: invalid coverage entry"
                return result
            cp_path = _safe_proj_rel(cov["path"])
            if cp_path is None or not cp_path.exists():
                result["error"] = f"{feature_id}: coverage path is missing: {cov['path']}"
                return result
        for rpath in spec["repairPaths"]:
            rp = _safe_proj_rel(rpath)
            if rp is None or not rp.exists():
                result["error"] = f"{feature_id}: repair path is missing: {rpath}"
                return result
        if status == "covered" and not isinstance(spec.get("test"), str):
            result["error"] = f"{feature_id}: covered feature needs a test path"
            return result
        if isinstance(spec.get("test"), str):
            tp = _safe_proj_rel(spec["test"])
            if tp is None or not tp.exists():
                result["error"] = f"{feature_id}: test path is missing"
                return result

        if status == "covered":
            covered += 1
        else:
            mapped += 1

    result["valid"] = True
    result["total_features"] = len(ids)
    result["mapped"] = mapped
    result["covered"] = covered
    return result


# ── Git, Secrets, Docs, Tests & Lint Inspection ────────────


def inspect_git_and_secrets(project_dir: Path) -> dict[str, Any]:
    """Inspect git hygiene and scan ONLY git-tracked files for committed secrets."""
    repo_dir: Path | None = None
    if (project_dir / ".git").exists():
        repo_dir = project_dir
    elif (project_dir / "app" / ".git").exists():
        repo_dir = project_dir / "app"

    info: dict[str, Any] = {
        "has_git": repo_dir is not None,
        "repo_dir": str(repo_dir) if repo_dir else None,
        "branch": None,
        "last_commit_date": None,
        "last_commit_age_days": None,
        "dirty_count": 0,
        "secret_findings": [],
        "no_secrets_committed": True,
        "stray_env_local": [],
    }

    # Check stray .env.local at root or app/ (postmortem 2026-11-25)
    for rel in (".env.local", "app/.env.local"):
        if (project_dir / rel).is_file():
            info["stray_env_local"].append(rel)

    if repo_dir is None:
        # Without git, flag only raw private key files in root/depth-2 (never .env)
        for p in project_dir.glob("*"):
            if p.is_file() and p.suffix.lower() in {".pem", ".key", ".p12", ".p8"}:
                info["secret_findings"].append(f"untracked key file: {p.name}")
        info["no_secrets_committed"] = len(info["secret_findings"]) == 0
        return info

    # Fast direct .git/HEAD read (0.02ms vs spawning `git rev-parse`)
    head_file = repo_dir / ".git" / "HEAD"
    if head_file.is_file():
        try:
            head_txt = head_file.read_text(encoding="utf-8", errors="ignore").strip()
            if head_txt.startswith("ref: refs/heads/"):
                info["branch"] = head_txt[len("ref: refs/heads/"):]
            elif head_txt:
                info["branch"] = "HEAD"
        except OSError:
            pass
    if not info["branch"]:
        rc, out, _ = _run_git(repo_dir, ["rev-parse", "--abbrev-ref", "HEAD"])
        if rc == 0 and out.strip():
            info["branch"] = out.strip()

    rc, out, _ = _run_git(repo_dir, ["log", "-1", "--format=%ct %cs"])
    if rc == 0 and out.strip():
        parts = out.strip().split(" ", 1)
        try:
            ts = int(parts[0])
            info["last_commit_date"] = parts[1] if len(parts) > 1 else None
            info["last_commit_age_days"] = max(0, int((time.time() - ts) // 86400))
        except ValueError:
            pass

    rc, out, _ = _run_git(repo_dir, ["status", "--porcelain"])
    if rc == 0:
        dirty_lines = [ln for ln in out.splitlines() if ln.strip()]
        info["dirty_count"] = len(dirty_lines)

    # Scan ONLY tracked files via `git ls-files` (zero false positives on gitignored .env!)
    rc, out, _ = _run_git(repo_dir, ["ls-files"])
    if rc == 0:
        for rel_file in out.splitlines():
            rel_file = rel_file.strip()
            if not rel_file or SAFE_EXAMPLE_RE.search(rel_file):
                continue
            if TRACKED_SECRET_FILE_RE.search(rel_file):
                info["secret_findings"].append(f"tracked secret file: {rel_file}")
                if len(info["secret_findings"]) >= 5:
                    break
                continue

            # Content scan for tracked small config files with C-level bytes literal prefilter (~60x faster)
            lower = rel_file.lower()
            if (
                lower.endswith((".json", ".toml", ".yaml", ".yml", ".env"))
                and not lower.endswith(
                    (
                        "package.json",
                        "package-lock.json",
                        "pnpm-lock.yaml",
                        "skills-lock.json",
                        "tsconfig.json",
                        "feature-index.json",
                    )
                )
                and "node_modules/" not in lower
            ):
                full_p = repo_dir / rel_file
                try:
                    st = full_p.stat()
                    if st.st_size <= 256 * 1024 and st.st_size > 0:
                        raw = full_p.read_bytes()
                        if any(needle in raw for needle in _SECRET_BYTE_NEEDLES):
                            text = raw.decode("utf-8", errors="ignore")
                            if LIVE_SECRET_VALUE_RE.search(text):
                                info["secret_findings"].append(f"secret token pattern in tracked {rel_file}")
                                if len(info["secret_findings"]) >= 5:
                                    break
                except OSError:
                    pass

    info["no_secrets_committed"] = len(info["secret_findings"]) == 0
    # P3.3: Lightweight security signals for G2/G3 (dangerous exec patterns & repo pre-commit hook)
    dangerous_exec_files: list[str] = []
    if rc == 0:
        for rel_file in out.splitlines():
            rel_file = rel_file.strip()
            low = rel_file.lower()
            if not low.endswith((".py", ".js", ".mjs", ".cjs", ".ts", ".tsx")):
                continue
            base = low.rsplit("/", 1)[-1]
            if base.startswith("test_") or ".test." in base or ".spec." in base or "node_modules/" in low:
                continue
            full_p = repo_dir / rel_file
            try:
                st = full_p.stat()
                if 0 < st.st_size <= 256 * 1024:
                    raw = full_p.read_bytes()
                    if b"shell=" in raw or b"os.system(" in raw or b"child_process.exec(" in raw:
                        if DANGEROUS_EXEC_RE.search(raw.decode("utf-8", errors="ignore")):
                            dangerous_exec_files.append(rel_file)
                            if len(dangerous_exec_files) >= 5:
                                break
            except OSError:
                pass
    info["dangerous_exec_files"] = dangerous_exec_files
    hook_path = repo_dir / ".git" / "hooks" / "pre-commit"
    info["has_security_hook"] = (
        hook_path.is_file()
        and os.access(hook_path, os.X_OK)
        and "SoftwareFactory Security Hook" in hook_path.read_text(encoding="utf-8", errors="ignore")
    )
    return info


def _is_doc_filled(path: Path) -> bool:
    if not path.is_file():
        return False
    text = path.read_text(encoding="utf-8", errors="ignore").strip()
    if len(text) < 40:
        return False
    for placeholder in TEMPLATE_PLACEHOLDERS:
        if placeholder in text:
            return False
    return True


def inspect_docs(project_dir: Path) -> dict[str, Any]:
    pos_dir = project_dir / "project-os"
    cs_path = pos_dir / "current-state.md"
    cs_date: str | None = None
    cs_age_days: int | None = None

    if cs_path.is_file():
        text = cs_path.read_text(encoding="utf-8", errors="ignore")
        # Prefer explicit `Updated: YYYY-MM-DD` header (more honest than filesystem copy mtime)
        m_date = re.search(r"(?:^|\n)\s*(?:\*\*?)?Updated(?:\*\*?)?:\s*(\d{4}-\d{2}-\d{2})", text)
        if m_date:
            cs_date = m_date.group(1)
            try:
                dt = datetime.strptime(cs_date, "%Y-%m-%d").replace(tzinfo=timezone.utc)
                now = datetime.now(timezone.utc)
                cs_age_days = max(0, (now - dt).days)
            except ValueError:
                pass
        if cs_age_days is None:
            try:
                mtime = cs_path.stat().st_mtime
                cs_date = datetime.fromtimestamp(mtime).strftime("%Y-%m-%d")
                cs_age_days = max(0, int((time.time() - mtime) // 86400))
            except OSError:
                pass

    return {
        "has_project_os": pos_dir.is_dir(),
        "has_project_os_readme": (pos_dir / "README.md").is_file(),
        "context_filled": _is_doc_filled(pos_dir / "context.md"),
        "architecture_filled": _is_doc_filled(pos_dir / "architecture.md"),
        "setup_filled": _is_doc_filled(pos_dir / "setup.md"),
        "engineering_filled": _is_doc_filled(pos_dir / "engineering.md"),
        "current_state_exists": cs_path.is_file(),
        "current_state_date": cs_date,
        "doc_age_days": cs_age_days,
    }


def inspect_engineering_signals(project_dir: Path) -> dict[str, Any]:
    """Single pruned walk (depth <= 4) detecting tests, linting, deploy configs, and .pnpm-store leaks."""
    has_tests = False
    has_linting = False
    has_deploy_config = False
    has_local_pnpm_store = False

    if (project_dir / ".github" / "workflows").is_dir():
        has_deploy_config = True

    root_ignore_dirs = load_project_ignore_dirs(project_dir)
    base_depth = len(project_dir.parts)
    for root, dnames, fnames in os.walk(project_dir):
        rel_depth = len(Path(root).parts) - base_depth
        if rel_depth == 0 and root_ignore_dirs:
            dnames[:] = [d for d in dnames if d not in root_ignore_dirs]
        # Check child names even at the boundary, without opening depth-four directories.
        for d in dnames:
            if d.lower() in TEST_DIR_NAMES:
                has_tests = True
            if d == ".pnpm-store":
                has_local_pnpm_store = True

        if rel_depth >= 3:
            dnames.clear()
        else:
            dnames[:] = [
                d for d in dnames
                if d not in PRUNE_DIRS and not d.startswith((".git", ".venv", "venv-", ".chrome-", ".wrangler"))
            ]

        for fname in fnames:
            if has_tests and has_linting and has_deploy_config:
                break  # Only directory names can reveal a remaining .pnpm-store.
            lower = fname.lower()
            if not has_tests:
                if (
                    lower in TEST_CONFIG_NAMES
                    or ".test." in lower
                    or ".spec." in lower
                    or (lower.startswith("test_") and lower.endswith(".py"))
                    or lower.endswith(("_test.py", "_test.go"))
                ):
                    has_tests = True

            if not has_linting:
                if (
                    lower == "tsconfig.json"
                    or lower.startswith(LINT_CONFIG_PREFIXES)
                ):
                    has_linting = True
                elif lower == "pyproject.toml":
                    try:
                        txt = (Path(root) / fname).read_text(encoding="utf-8", errors="ignore")
                        if any(k in txt for k in ("[tool.ruff", "[tool.black", "[tool.mypy", "[tool.pytest")):
                            has_linting = True
                    except OSError:
                        pass

            if not has_deploy_config and fname in DEPLOY_FILE_NAMES:
                has_deploy_config = True

        if has_tests and has_linting and has_deploy_config and has_local_pnpm_store:
            break

    return {
        "has_tests": has_tests,
        "has_linting": has_linting,
        "has_deploy_config": has_deploy_config,
        "has_local_pnpm_store": has_local_pnpm_store,
    }


# ── Quality Gates (G0-G4) & Project Health Score ───────────


def evaluate_project(
    sf_root: Path,
    project_dir: Path,
    manifest_projects: dict[str, Any] | None = None,
    category_hint: str = "",
    status_override: str = "",
    include_disk: bool = True,
    project_name: str = "",
) -> dict[str, Any]:
    """Evaluate a single project across Quality Gates G0-G4 and compute its 0-100 Health Score."""
    if manifest_projects is None:
        manifest_projects = parse_factory_manifest(sf_root)["projects"]

    real = project_dir.resolve()
    is_external = not real.is_relative_to(sf_root.resolve(strict=False))
    name = project_name.strip()
    if not name and is_external:
        for slug, ext_root in get_external_project_roots(sf_root).items():
            if ext_root == real:
                name = slug
                break
    if not name:
        name = real.name
    fm = manifest_projects.get(name)
    registered = fm is not None
    status = status_override or (fm.get("status") if fm else "paused") or "paused"
    category = (fm.get("category") if fm else "") or category_hint or real.parent.name
    description = (fm.get("description") if fm else "") or ""
    display_name = (fm.get("display_name") if fm else "") or name
    pinned = bool(fm.get("pinned", False)) if fm else False
    pin_order = int(fm.get("pin_order", 999)) if (fm and pinned) else 999

    docs = inspect_docs(real)
    fmap = inspect_feature_map(real)
    git_info = inspect_git_and_secrets(real)
    eng = inspect_engineering_signals(real)

    if not description:
        ctx = real / "project-os" / "context.md"
        if ctx.is_file():
            for line in ctx.read_text(encoding="utf-8", errors="ignore").splitlines():
                if "one-liner" in line.lower():
                    val = line.split(":", 1)[-1].strip()
                    if val and not val.startswith("["):
                        description = val
                        break

    naming_ok = bool(re.match(r"^[a-z][a-z0-9-]*$", name))
    has_readme = (real / "README.md").is_file()
    has_gitignore = (real / ".gitignore").is_file()

    # Release manifest check (for G4)
    release_manifest_path = sf_root / "releases" / name / "manifest.json"
    has_release_manifest = False
    if release_manifest_path.is_file():
        try:
            json.loads(release_manifest_path.read_text(encoding="utf-8"))
            has_release_manifest = True
        except (OSError, json.JSONDecodeError):
            has_release_manifest = False

    # Freshness threshold depends on lifecycle status
    stale_limit = ACTIVE_DOC_STALE_DAYS if status == "active" else PAUSED_DOC_STALE_DAYS
    doc_age = docs["doc_age_days"]
    doc_fresh = doc_age is not None and doc_age <= stale_limit
    doc_stale = doc_age is None or doc_age > stale_limit

    # Build Quality Gates G0-G4
    def mk(cid: str, label: str, passed: bool, severity: str = "error", detail: str = "") -> dict[str, Any]:
        return {
            "id": cid,
            "label": label,
            "pass": bool(passed),
            "severity": severity,
            "detail": detail,
        }

    g0_checks = [
        mk("has_project_os", "project-os/ directory exists", docs["has_project_os"]),
        mk("has_project_os_readme", "project-os/README.md exists", docs["has_project_os_readme"]),
        mk("context_filled", "project-os/context.md filled", docs["context_filled"], severity="warn"),
        mk("architecture_filled", "project-os/architecture.md filled", docs["architecture_filled"], severity="warn"),
        mk("has_readme", "Root README.md exists", has_readme),
        mk("naming_convention", f"Naming convention kebab-case ({name})", naming_ok, severity="warn"),
        mk("registered_in_manifest", "Registered in factory.yaml", registered, severity="warn"),
        mk(
            "feature_map_valid",
            "Feature map contract valid",
            fmap["valid"],
            detail=fmap["error"] or f"{fmap['total_features']} feature(s)",
        ),
    ]

    g1_checks = [
        mk("has_tests", "Test suite / test files detected", eng["has_tests"]),
        mk("has_linting", "Linting / typecheck config detected", eng["has_linting"], severity="warn"),
        mk("has_gitignore", ".gitignore exists", has_gitignore),
        mk("setup_filled", "project-os/setup.md filled", docs["setup_filled"], severity="warn"),
        mk("engineering_filled", "project-os/engineering.md filled", docs["engineering_filled"], severity="warn"),
    ]

    g2_checks = [
        mk(
            "no_secrets_committed",
            "No secrets committed in Git",
            git_info["no_secrets_committed"],
            detail="; ".join(git_info["secret_findings"]) if git_info["secret_findings"] else "clean",
        ),
        mk(
            "no_dangerous_exec_patterns",
            "No dangerous shell=True / os.system / exec patterns",
            len(git_info.get("dangerous_exec_files") or []) == 0,
            severity="warn",
            detail=", ".join(git_info.get("dangerous_exec_files") or []) if git_info.get("dangerous_exec_files") else "clean",
        ),
        mk(
            "security_hooks_installed",
            "SoftwareFactory Git security hook installed",
            bool(git_info.get("has_security_hook")),
            severity="warn",
            detail="pre-commit active" if git_info.get("has_security_hook") else "run scripts/install-security-hooks.sh",
        ),
        mk(
            "current_state_fresh",
            f"current-state.md fresh (<= {stale_limit}d)",
            doc_fresh,
            severity="warn",
            detail=f"Updated {docs['current_state_date']} ({doc_age}d ago)" if docs["current_state_date"] else "missing",
        ),
        mk(
            "feature_map_populated",
            "Feature map has >= 1 mapped feature",
            fmap["valid"] and fmap["total_features"] >= 1,
            severity="warn",
            detail=f"{fmap['mapped']} mapped, {fmap['covered']} covered",
        ),
    ]

    g3_checks = [
        mk("g2_secrets_clean", "G2 secret & review gate clean", git_info["no_secrets_committed"]),
        mk(
            "no_stray_env_local",
            "No stray .env.local override",
            len(git_info["stray_env_local"]) == 0,
            severity="warn",
            detail=", ".join(git_info["stray_env_local"]) if git_info["stray_env_local"] else "none",
        ),
        mk("has_deploy_config", "Deploy config / CI workflow present", eng["has_deploy_config"], severity="warn"),
        mk(
            "security_hardening_baseline",
            "Security hardening baseline (.gitignore + no dangerous exec)",
            has_gitignore and len(git_info.get("dangerous_exec_files") or []) == 0,
            severity="warn",
            detail="ok" if (has_gitignore and not git_info.get("dangerous_exec_files")) else "check .gitignore / dangerous exec patterns",
        ),
    ]

    g4_checks = [
        mk("has_release_manifest", "Release logged in releases/<project>/manifest.json", has_release_manifest, severity="warn"),
        mk(
            "post_deploy_state_fresh",
            f"current-state.md updated (<= {stale_limit}d)",
            doc_fresh,
            severity="warn",
            detail=f"{doc_age}d ago" if doc_age is not None else "missing",
        ),
    ]

    def summarize_gate(title: str, checks: list[dict[str, Any]]) -> dict[str, Any]:
        passed = sum(1 for c in checks if c["pass"])
        return {
            "name": title,
            "passed": passed,
            "total": len(checks),
            "ok": passed == len(checks),
            "checks": checks,
        }

    gates = {
        "G0": summarize_gate("G0: Project Init", g0_checks),
        "G1": summarize_gate("G1: Development Ready", g1_checks),
        "G2": summarize_gate("G2: Code Review", g2_checks),
        "G3": summarize_gate("G3: Deploy Ready", g3_checks),
        "G4": summarize_gate("G4: Post-Deploy", g4_checks),
    }

    # Transparent 0-100 Project Health Score
    score = 0
    # 1. project-os & core docs (20 pts)
    if docs["has_project_os"]:
        score += 10
    if docs["context_filled"]:
        score += 5
    if docs["architecture_filled"]:
        score += 5

    # 2. Feature map depth (20 pts)
    if fmap["valid"]:
        score += 8
        if fmap["covered"] >= 1:
            score += 12
        elif fmap["total_features"] >= 1:
            score += 10

    # 3. Doc freshness (15 pts)
    if doc_age is not None:
        if doc_age <= stale_limit:
            score += 15
        elif doc_age <= stale_limit * 2:
            score += 8

    # 4. Tests & linting (15 pts)
    if eng["has_tests"]:
        score += 10
    if eng["has_linting"]:
        score += 5

    # 5. Git hygiene (15 pts)
    if git_info["has_git"]:
        score += 8
        if git_info["dirty_count"] == 0:
            score += 7
        elif git_info["dirty_count"] <= 5:
            score += 4
        else:
            score += 1

    # 6. Security & manifest hygiene (15 pts)
    if git_info["no_secrets_committed"]:
        score += 10
    if registered and not eng["has_local_pnpm_store"]:
        score += 5
    elif registered or not eng["has_local_pnpm_store"]:
        score += 2

    # Actionable issues list
    issues: list[dict[str, str]] = []
    if not git_info["no_secrets_committed"]:
        issues.append({"severity": "critical", "msg": f"Committed secrets: {', '.join(git_info['secret_findings'])}"})
    if not docs["has_project_os"]:
        issues.append({"severity": "critical" if status == "active" else "warn", "msg": "Missing project-os/"})
    if not fmap["valid"]:
        issues.append({"severity": "critical" if status == "active" else "warn", "msg": f"Invalid feature map: {fmap['error']}"})
    elif fmap["total_features"] == 0 and status == "active":
        issues.append({"severity": "warn", "msg": "Feature map is empty (0 features mapped)"})
    if doc_stale and status != "archived":
        age_str = f"{doc_age}d old" if doc_age is not None else "missing"
        issues.append({"severity": "warn", "msg": f"current-state.md stale ({age_str}, limit {stale_limit}d)"})
    if not registered and status != "archived":
        issues.append({"severity": "warn", "msg": "Not registered in factory.yaml"})
    if eng["has_local_pnpm_store"]:
        issues.append({"severity": "warn", "msg": "Project-local .pnpm-store detected (should use /Volumes/WD_BLACK/.pnpm-store)"})
    if git_info["stray_env_local"]:
        issues.append({"severity": "warn", "msg": f"Stray {', '.join(git_info['stray_env_local'])} override present"})
    if not eng["has_tests"] and status == "active":
        issues.append({"severity": "warn", "msg": "No test files or test config detected"})
    if git_info["dirty_count"] > 10 and status == "active":
        issues.append({"severity": "warn", "msg": f"{git_info['dirty_count']} uncommitted git changes"})

    has_critical = any(i["severity"] == "critical" for i in issues)
    has_warn = any(i["severity"] == "warn" for i in issues)
    if has_critical or (status == "active" and score < 50):
        health_status = "critical"
    elif has_warn or (status == "active" and score < 80):
        health_status = "warning"
    else:
        health_status = "healthy"
        if status == "paused" and score < 80:
            missing_parts = []
            if not git_info["has_git"]:
                missing_parts.append("git")
            if not eng["has_tests"]:
                missing_parts.append("tests")
            if not eng["has_linting"]:
                missing_parts.append("linting")
            if fmap["total_features"] == 0:
                missing_parts.append("feature map")
            if not docs["context_filled"] or not docs["architecture_filled"]:
                missing_parts.append("docs")
            if missing_parts:
                issues.append({"severity": "info", "msg": f"Paused (missing: {', '.join(missing_parts)})"})

    try:
        last_mod = datetime.fromtimestamp(real.stat().st_mtime).strftime("%Y-%m-%d %H:%M")
    except OSError:
        last_mod = "?"

    return {
        "name": name,
        "display_name": display_name,
        "status": status,
        "category": category,
        "pinned": pinned,
        "pin_order": pin_order,
        "path": str(real),
        "external": is_external,
        "description": description,
        "tech": list(fm.get("tech", [])) if fm else [],
        "registered": registered,
        "size": disk_size_human_cached(sf_root, real) if include_disk else None,
        "last_modified": last_mod,
        "has_project_os": docs["has_project_os"],
        "has_feature_map": fmap["valid"],
        "feature_map": fmap,
        "has_git": git_info["has_git"],
        "git_branch": git_info["branch"],
        "git_dirty": git_info["dirty_count"],
        "last_commit_date": git_info["last_commit_date"],
        "last_commit_age_days": git_info["last_commit_age_days"],
        "no_secrets_committed": git_info["no_secrets_committed"],
        "has_tests": eng["has_tests"],
        "has_linting": eng["has_linting"],
        "has_deploy_config": eng["has_deploy_config"],
        "has_local_pnpm_store": eng["has_local_pnpm_store"],
        "current_state_date": docs["current_state_date"],
        "doc_age_days": doc_age,
        "doc_stale": doc_stale,
        "health_score": score,
        "health_status": health_status,
        "gates": gates,
        "gates_summary": {k: {"passed": v["passed"], "total": v["total"], "ok": v["ok"]} for k, v in gates.items()},
        "issues": issues,
    }


# ── Backup & Factory-Wide Health Evaluation ────────────────


def inspect_backup_status(sf_root: Path) -> dict[str, Any]:
    """Check both offhostReplicated AND freshness (<= 36h) of latest backup metadata."""
    backup_env = os.environ.get("SF_BACKUP_STATE")
    backup_state: Path | None = None
    if backup_env:
        backup_state = Path(backup_env)
    elif (sf_root / "Backups").is_dir():
        candidates = sorted(sf_root.glob("Backups/*/application/last-success.json"))
        if not candidates:
            candidates = sorted(sf_root.glob("Backups/**/last-success.json"))
        backup_state = candidates[0] if candidates else None

    result: dict[str, Any] = {
        "found": bool(backup_state and backup_state.is_file()),
        "path": str(backup_state) if backup_state else None,
        "last_success": None,
        "age_hours": None,
        "fresh": False,
        "offhost_replicated": False,
        "offhost_verified_at": None,
        "ok": False,
        "detail": "No backup state file found (Backups/*/application/last-success.json)",
    }
    if not result["found"] or backup_state is None:
        return result

    try:
        data = json.loads(backup_state.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        result["detail"] = f"Invalid backup metadata JSON: {exc}"
        return result

    last_success = data.get("lastSuccess")
    offhost_replicated = bool(data.get("offhostReplicated"))
    offhost_verified_at = data.get("offhostVerifiedAt")
    result["last_success"] = last_success
    result["offhost_replicated"] = offhost_replicated
    result["offhost_verified_at"] = offhost_verified_at

    age_hours: float | None = None
    if isinstance(last_success, str):
        try:
            ts = datetime.fromisoformat(last_success.replace("Z", "+00:00"))
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=timezone.utc)
            age_hours = round((datetime.now(timezone.utc) - ts).total_seconds() / 3600.0, 1)
            result["age_hours"] = max(0.0, age_hours)
            result["fresh"] = age_hours <= BACKUP_MAX_AGE_HOURS
        except (ValueError, TypeError):
            pass

    reasons = []
    if not offhost_replicated or not offhost_verified_at:
        reasons.append("offhostReplicated is false/unverified")
    if not result["fresh"]:
        if age_hours is None:
            reasons.append("lastSuccess timestamp missing/invalid")
        else:
            reasons.append(f"last backup is {age_hours}h old (> {int(BACKUP_MAX_AGE_HOURS)}h)")

    result["ok"] = len(reasons) == 0
    if result["ok"]:
        result["detail"] = f"Verified off-host ({age_hours}h ago)"
    else:
        result["detail"] = "; ".join(reasons)
    return result


def evaluate_factory_health(
    sf_root: Path,
    storage_summary: dict[str, Any] | None = None,
    watcher_running: bool | None = None,
    include_disk: bool = True,
) -> dict[str, Any]:
    """Single source of truth for factory-wide projects registry, manifest drift, and health checks."""
    manifest = parse_factory_manifest(sf_root)
    manifest_projects = manifest["projects"]
    sandbox_ttl = manifest["cleanup"]["sandbox_ttl_days"]

    projects: list[dict[str, Any]] = []
    disk_project_names: set[str] = set()
    disk_project_relpaths: dict[str, str] = {}

    # Collect canonical projects/<category>/<name>, archive/<quarter>/<name>, and external manifest targets
    eval_specs: list[tuple[Path, str, str, str | None, str]] = []

    projects_dir = sf_root / "projects"
    if projects_dir.is_dir():
        for cat_dir in sorted(projects_dir.iterdir()):
            if not cat_dir.is_dir() or cat_dir.name.startswith("."):
                continue
            for d in sorted(cat_dir.iterdir()):
                if not d.is_dir() or d.name.startswith("."):
                    continue
                if d.name in disk_project_names:
                    continue
                disk_project_names.add(d.name)
                disk_project_relpaths[d.name] = f"projects/{cat_dir.name}/{d.name}"
                eval_specs.append((d, cat_dir.name, "", None, d.name))

    archive_dir = sf_root / "archive"
    if archive_dir.is_dir():
        for q_dir in sorted(archive_dir.iterdir()):
            if not q_dir.is_dir() or q_dir.name.startswith("."):
                continue
            for d in sorted(q_dir.iterdir()):
                if not d.is_dir() or d.name.startswith("."):
                    continue
                if d.name in disk_project_names:
                    continue
                disk_project_names.add(d.name)
                disk_project_relpaths[d.name] = f"archive/{q_dir.name}/{d.name}"
                eval_specs.append((d, "archive", "archived", q_dir.name, d.name))

    for m_name, m_entry in sorted(manifest_projects.items()):
        if m_name in disk_project_names:
            continue
        declared_path = str(m_entry.get("path") or "").strip()
        if not declared_path or not Path(declared_path).is_absolute():
            continue
        ext_dir, is_ext = resolve_manifest_project_path(sf_root, declared_path, require_exists=True)
        if ext_dir is not None and is_ext:
            disk_project_names.add(m_name)
            disk_project_relpaths[m_name] = str(ext_dir)
            eval_specs.append(
                (ext_dir, str(m_entry.get("category") or "other"), str(m_entry.get("status") or ""), None, m_name)
            )

    def _eval_one(spec: tuple[Path, str, str, str | None, str]) -> dict[str, Any]:
        d, cat_hint, status_ov, quarter, p_name = spec
        entry = evaluate_project(
            sf_root,
            d,
            manifest_projects=manifest_projects,
            category_hint=cat_hint,
            status_override=status_ov,
            include_disk=False,
            project_name=p_name,
        )
        if quarter:
            entry["quarter"] = quarter
        return entry

    if len(eval_specs) > 1:
        with ThreadPoolExecutor(max_workers=min(8, len(eval_specs))) as pool:
            projects = list(pool.map(_eval_one, eval_specs))
    else:
        projects = [_eval_one(s) for s in eval_specs]

    # Sort: pinned first (by pin_order), then active -> paused -> archived, then name
    order = {"active": 0, "paused": 1, "archived": 2}
    projects.sort(
        key=lambda p: (
            0 if p.get("pinned") else 1,
            int(p.get("pin_order", 999)),
            order.get(p["status"], 9),
            p["name"],
        )
    )

    # Manifest drift analysis
    phantom: list[dict[str, str]] = []
    path_mismatch: list[dict[str, str]] = []
    for m_name, m_entry in manifest_projects.items():
        declared_path = m_entry.get("path", "")
        if m_name not in disk_project_names:
            phantom.append(
                {
                    "name": m_name,
                    "status": m_entry.get("status", ""),
                    "declared_path": declared_path,
                }
            )
        elif declared_path:
            actual_path = disk_project_relpaths.get(m_name, "")
            norm_declared = (
                str(Path(declared_path).resolve(strict=False))
                if Path(declared_path).is_absolute()
                else declared_path
            )
            if actual_path != declared_path and actual_path != norm_declared:
                path_mismatch.append(
                    {
                        "name": m_name,
                        "declared_path": declared_path,
                        "actual_path": actual_path,
                    }
                )

    unregistered = [
        {"name": p["name"], "path": disk_project_relpaths.get(p["name"], p["path"])}
        for p in projects
        if not p["registered"] and p["status"] != "archived"
    ]

    manifest_drift = {
        "phantom": phantom,
        "unregistered": unregistered,
        "path_mismatch": path_mismatch,
    }

    # Sandbox TTL
    sandbox_dir = sf_root / "sandbox"
    expired_sandbox: list[str] = []
    if sandbox_dir.is_dir():
        for d in sorted(sandbox_dir.iterdir()):
            if d.is_dir() and not d.name.startswith("."):
                try:
                    if (time.time() - d.stat().st_mtime) > sandbox_ttl * 86400:
                        expired_sandbox.append(d.name)
                except OSError:
                    pass

    # Active project rollups
    active_projects = [p for p in projects if p["status"] == "active"]
    paused_projects = [p for p in projects if p["status"] == "paused"]
    archived_projects = [p for p in projects if p["status"] == "archived"]

    active_missing_pos = [p["name"] for p in active_projects if not p["has_project_os"]]
    active_invalid_fmap = [p["name"] for p in active_projects if not p["has_feature_map"]]
    active_empty_fmap = [
        p["name"] for p in active_projects if p["has_feature_map"] and p["feature_map"]["total_features"] == 0
    ]
    active_stale_docs = [p["name"] for p in active_projects if p["doc_stale"]]
    active_secret_leaks = [p["name"] for p in active_projects if not p["no_secrets_committed"]]
    local_pnpm_projects = [p["name"] for p in projects if p["has_local_pnpm_store"] and p["status"] != "archived"]

    # Fast pruned .env & node_modules counts
    env_count = 0
    nm_count = 0
    for scan_root in (sf_root / "projects", sf_root / "archive"):
        if not scan_root.is_dir():
            continue
        base_depth = len(scan_root.parts)
        for dp, dnames, fnames in os.walk(scan_root):
            rel_depth = len(Path(dp).parts) - base_depth
            if "node_modules" in dnames:
                nm_count += 1
            if scan_root.name == "projects" and ".env" in fnames:
                env_count += 1
            if rel_depth >= 5:
                dnames[:] = []
                continue
            dnames[:] = [
                x for x in dnames
                if x not in ("node_modules", ".venv", "venv", ".git", ".next", "dist", ".pnpm-store", "data", ".wrangler", "target", "artifacts", "output")
                and not x.startswith((".venv", "venv-", ".chrome-"))
            ]

    # Knowledge base & chrome profiles counts
    lessons_count = len(list((sf_root / "knowledge-base/lessons-learned").glob("*.md"))) if (sf_root / "knowledge-base/lessons-learned").is_dir() else 0
    patterns_count = len(list((sf_root / "knowledge-base/patterns").glob("*.md"))) if (sf_root / "knowledge-base/patterns").is_dir() else 0
    standards_count = len(list((sf_root / "standards").glob("*.md"))) if (sf_root / "standards").is_dir() else 0
    chrome_profiles_count = (
        len([d for d in (sf_root / "shared/chrome-profiles").iterdir() if d.is_dir() and not d.name.startswith(".")])
        if (sf_root / "shared/chrome-profiles").is_dir()
        else 0
    )
    stray_chrome_profiles: list[str] = []
    try:
        import chrome_profiles as _cp_mod

        stray_chrome_profiles = _cp_mod.find_stray_project_profiles(sf_root)
    except Exception:
        stray_chrome_profiles = []

    backup = inspect_backup_status(sf_root)

    checks: list[dict[str, Any]] = []

    def add_check(name: str, passed: bool, severity: str = "error", detail: str = "") -> None:
        checks.append(
            {
                "name": name,
                "pass": bool(passed),
                "severity": severity,
                "detail": detail,
            }
        )

    # Core framework checks
    add_check("factory.yaml exists", manifest["exists"])
    add_check("shared/chrome-profiles exists", (sf_root / "shared/chrome-profiles").is_dir())
    add_check(
        "Zero stray project-local Chrome profiles",
        len(stray_chrome_profiles) == 0,
        severity="warn",
        detail=", ".join(stray_chrome_profiles) if stray_chrome_profiles else "all profiles centralized in shared/chrome-profiles/",
    )
    add_check("shared/agent-config exists", (sf_root / "shared/agent-config").is_dir())
    add_check("dashboard exists", (sf_root / "dashboard/index.html").is_file())
    add_check("standards complete (>= 5 docs)", standards_count >= 5, detail=f"{standards_count} standards")
    add_check("knowledge-base populated", lessons_count > 0, detail=f"{lessons_count} lessons, {patterns_count} patterns")

    if watcher_running is not None:
        add_check("resource auto-watcher active", bool(watcher_running), severity="warn")

    # Manifest integrity checks
    add_check(
        "Zero phantom projects in factory.yaml",
        len(phantom) == 0,
        detail=", ".join(x["name"] for x in phantom) if phantom else "all declared paths exist",
    )
    add_check(
        "All workspace projects registered in factory.yaml",
        len(unregistered) == 0,
        severity="warn",
        detail=", ".join(x["name"] for x in unregistered) if unregistered else "all registered",
    )

    # Active project real health checks
    add_check(
        "All active projects have project-os",
        len(active_missing_pos) == 0,
        detail=", ".join(active_missing_pos) if active_missing_pos else f"{len(active_projects)}/{len(active_projects)} ok",
    )
    add_check(
        "All active projects have valid feature map",
        len(active_invalid_fmap) == 0,
        detail=", ".join(active_invalid_fmap) if active_invalid_fmap else f"{len(active_projects)}/{len(active_projects)} valid",
    )
    add_check(
        "All active projects have populated feature maps (>= 1 feature)",
        len(active_empty_fmap) == 0,
        severity="warn",
        detail=f"empty: {', '.join(active_empty_fmap)}" if active_empty_fmap else "all populated",
    )
    add_check(
        f"All active projects have fresh current-state.md (<= {ACTIVE_DOC_STALE_DAYS}d)",
        len(active_stale_docs) == 0,
        severity="warn",
        detail=f"stale: {', '.join(active_stale_docs)}" if active_stale_docs else "all fresh",
    )
    add_check(
        "No committed secrets in active projects",
        len(active_secret_leaks) == 0,
        detail=f"detected in: {', '.join(active_secret_leaks)}" if active_secret_leaks else "clean",
    )

    # Hygiene & sandbox checks
    add_check(
        f"No expired sandbox items (> {sandbox_ttl}d)",
        len(expired_sandbox) == 0,
        severity="warn",
        detail=", ".join(expired_sandbox) if expired_sandbox else "clean",
    )
    add_check(
        "No project-local .pnpm-store leaks",
        len(local_pnpm_projects) == 0,
        severity="warn",
        detail=f"found in: {', '.join(local_pnpm_projects)}" if local_pnpm_projects else "clean",
    )

    # Storage guard checks (when provided by Dashboard or host)
    if storage_summary:
        vols = storage_summary.get("volumes", {})
        guard_sum = storage_summary.get("guard", {}).get("summary", {})
        min_int = manifest["storage"]["internal_min_free_gb"]
        int_avail = vols.get("internal", {}).get("avail_gb") or 0
        leaks_count = guard_sum.get("leaks_count", 0)
        add_check("WD_BLACK mounted (/Volumes/WD_BLACK)", bool(vols.get("wd_black", {}).get("mounted")))
        add_check(
            f"Internal SSD free >= {min_int} GiB",
            int_avail >= min_int,
            detail=f"{int_avail} GiB available",
        )
        add_check(
            "Zero dev storage leaks on internal SSD",
            leaks_count == 0,
            detail=f"{leaks_count} leak(s)" if leaks_count else "0 leaks",
        )

    # Off-host backup check (both replicated AND fresh!)
    add_check(
        f"Latest database backup replicated off-host & fresh (<= {int(BACKUP_MAX_AGE_HOURS)}h)",
        backup["ok"],
        detail=backup["detail"],
    )

    passed_count = sum(1 for c in checks if c["pass"])
    failed_errors = sum(1 for c in checks if not c["pass"] and c["severity"] == "error")
    failed_warnings = sum(1 for c in checks if not c["pass"] and c["severity"] == "warn")

    avg_active_score = (
        round(sum(p["health_score"] for p in active_projects) / len(active_projects), 1)
        if active_projects
        else 0.0
    )

    disk_info = {}
    if include_disk:
        # Non-overlapping leaf du -sk + mtime cache (eliminates 3x redundant stat'ing of 145GB projects/ & 60s timeout!)
        disk_cache = _load_disk_size_cache(sf_root)
        cache_dirty = False
        cache_mu = threading.Lock()
        now_ts = time.time()

        def _measure_cached_kb(target: Path, *, immutable_ttl: float = 86400.0, active_ttl: float = 300.0) -> int:
            nonlocal cache_dirty
            if not target.exists():
                return 0
            key = str(target)
            try:
                mtime_ns = target.stat().st_mtime_ns
            except OSError:
                mtime_ns = -1
            rel_s = ""
            try:
                rel_s = str(target.relative_to(sf_root))
            except ValueError:
                pass
            is_immut = rel_s.startswith(("releases/", "archive/", "Backups")) or rel_s in ("releases", "archive", "Backups")
            ttl = immutable_ttl if is_immut else active_ttl
            with cache_mu:
                hit = disk_cache.get(key)
            if (
                isinstance(hit, dict)
                and hit.get("mtime_ns") == mtime_ns
                and isinstance(hit.get("kb"), int)
                and hit["kb"] >= 0
                and (now_ts - float(hit.get("ts", 0.0))) < ttl
            ):
                return int(hit["kb"])
            kb = _du_kb_fast(target, timeout=25.0)
            if kb >= 0:
                with cache_mu:
                    disk_cache[key] = {"mtime_ns": mtime_ns, "kb": kb, "ts": now_ts}
                    cache_dirty = True
            elif isinstance(hit, dict) and isinstance(hit.get("kb"), int):
                return int(hit["kb"])
            return kb

        # Measure each project once, shared once, and other non-overlapping top-level dirs once, then sum!
        # Expand `releases/` into leaf release snapshots so 50+ immutable releases measure in parallel without timing out.
        other_targets: list[Path] = []
        for child in sf_root.iterdir():
            if child.name in ("projects", "shared") or child.name.startswith(".DS_Store"):
                continue
            if child.name == "releases" and child.is_dir():
                for rel_app in child.iterdir():
                    if rel_app.is_dir():
                        sub_items = [x for x in rel_app.iterdir() if not x.name.startswith(".DS_Store")]
                        if len(sub_items) >= 2:
                            other_targets.extend(sub_items)
                        else:
                            other_targets.append(rel_app)
                    elif not rel_app.name.startswith(".DS_Store"):
                        other_targets.append(rel_app)
            else:
                other_targets.append(child)

        shared_dir = sf_root / "shared"

        with ThreadPoolExecutor(max_workers=8) as pool:
            proj_futs = [(p, pool.submit(_measure_cached_kb, Path(p["path"]))) for p in projects]
            shared_fut = pool.submit(_measure_cached_kb, shared_dir) if shared_dir.is_dir() else None
            other_futs = [pool.submit(_measure_cached_kb, child) for child in other_targets]

            projects_kb = 0
            external_proj_kb = 0
            archive_proj_kb = 0
            for p, fut in proj_futs:
                kb = fut.result()
                p["size"] = _fmt_kb_human(kb)
                if kb > 0:
                    if p.get("external"):
                        external_proj_kb += kb
                    elif p.get("status") == "archived":
                        archive_proj_kb += kb
                    else:
                        projects_kb += kb
            shared_kb = shared_fut.result() if shared_fut is not None else 0
            other_kb = sum(max(0, f.result()) for f in other_futs)

        total_kb = max(0, projects_kb) + max(0, shared_kb) + max(0, other_kb)
        disk_info = {
            "total": _fmt_kb_human(total_kb),
            "projects": _fmt_kb_human(projects_kb),
            "shared": _fmt_kb_human(shared_kb) if shared_dir.is_dir() else "0B",
        }
        if external_proj_kb > 0 or any(p.get("external") for p in projects):
            disk_info["external_projects"] = _fmt_kb_human(external_proj_kb)
        if cache_dirty:
            _save_disk_size_cache(sf_root, disk_cache)

    return {
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "factory_root": str(sf_root),
        "checks": checks,
        "passed": passed_count,
        "total": len(checks),
        "failed_errors": failed_errors,
        "failed_warnings": failed_warnings,
        "disk": disk_info,
        "node_modules": {"count": nm_count, "note": "node_modules directories found"},
        "env_files": {"count": env_count, "note": "local .env files (gitignored check runs via git ls-files)"},
        "quality": {
            "active_without_project_os": len(active_missing_pos),
            "active_without_feature_map": len(active_invalid_fmap),
            "active_empty_feature_map": len(active_empty_fmap),
            "active_stale_docs": len(active_stale_docs),
            "chrome_profiles": chrome_profiles_count,
            "lessons_learned": lessons_count,
            "patterns_documented": patterns_count,
            "sandbox_expired": len(expired_sandbox),
            "local_pnpm_stores": len(local_pnpm_projects),
        },
        "manifest_drift": manifest_drift,
        "backup": backup,
        "expired_sandbox": expired_sandbox,
        "active_missing_pos": active_missing_pos,
        "active_missing_feature_map": active_invalid_fmap,
        "active_empty_feature_map": active_empty_fmap,
        "active_stale_docs": active_stale_docs,
        "projects": projects,
        "summary": {
            "total": len(projects),
            "active": len(active_projects),
            "paused": len(paused_projects),
            "archived": len(archived_projects),
            "avg_active_health_score": avg_active_score,
            "active_healthy": sum(1 for p in active_projects if p["health_status"] == "healthy"),
            "active_warning": sum(1 for p in active_projects if p["health_status"] == "warning"),
            "active_critical": sum(1 for p in active_projects if p["health_status"] == "critical"),
            "total_features_mapped": sum(p["feature_map"]["mapped"] for p in projects),
            "total_features_covered": sum(p["feature_map"]["covered"] for p in projects),
        },
    }


def write_scan_snapshots(sf_root: Path, mode: str = "all") -> dict[str, Any]:
    """Generate dashboard/data/projects-registry.json and health-report.json atomically."""
    data_dir = sf_root / "dashboard" / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    report = evaluate_factory_health(sf_root, include_disk=True)

    if mode in ("all", "registry"):
        registry_payload = {
            "generated_at": report["generated_at"],
            "factory_root": report["factory_root"],
            "projects": report["projects"],
            "manifest_drift": report["manifest_drift"],
            "summary": report["summary"],
        }
        _atomic_write_text(
            data_dir / "projects-registry.json",
            json.dumps(registry_payload, ensure_ascii=False, indent=2) + "\n",
        )

    if mode in ("all", "health"):
        health_payload = {
            k: v for k, v in report.items() if k != "projects"
        }
        health_payload["project_health"] = [
            {
                "name": p["name"],
                "status": p["status"],
                "category": p["category"],
                "health_score": p["health_score"],
                "health_status": p["health_status"],
                "feature_count": p["feature_map"]["total_features"],
                "doc_age_days": p["doc_age_days"],
                "git_dirty": p["git_dirty"],
                "gates_summary": p["gates_summary"],
                "issues": p["issues"],
            }
            for p in report["projects"]
            if p["status"] != "archived"
        ]
        _atomic_write_text(
            data_dir / "health-report.json",
            json.dumps(health_payload, ensure_ascii=False, indent=2) + "\n",
        )

    return report


# ── CLI Output Formatting ──────────────────────────────────

RED = "\033[0;31m"
GREEN = "\033[0;32m"
YELLOW = "\033[0;33m"
CYAN = "\033[0;36m"
PURPLE = "\033[0;35m"
BOLD = "\033[1m"
DIM = "\033[2m"
RESET = "\033[0m"


def _status_badge(st: str) -> str:
    if st == "healthy":
        return f"{GREEN}● healthy{RESET}"
    if st == "warning":
        return f"{YELLOW}▲ warning{RESET}"
    return f"{RED}✖ critical{RESET}"


def _cmd_health(args: argparse.Namespace) -> int:
    sf_root = get_sf_root(args.root)
    report = evaluate_factory_health(sf_root, include_disk=not args.fast)
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0 if report["failed_errors"] == 0 else 1

    s = report["summary"]
    print(f"{BOLD}{CYAN}🏭 Factory Health Check{RESET}\n")
    print(
        f"  Projects: {GREEN}{s['active']} active{RESET} · "
        f"{YELLOW}{s['paused']} paused{RESET} · "
        f"{PURPLE}{s['archived']} archived{RESET} (total {s['total']})"
    )
    print(
        f"  Active Avg Health: {BOLD}{s['avg_active_health_score']}/100{RESET} "
        f"({GREEN}{s['active_healthy']} healthy{RESET}, "
        f"{YELLOW}{s['active_warning']} warning{RESET}, "
        f"{RED}{s['active_critical']} critical{RESET})"
    )
    print(
        f"  Checks: {GREEN}{report['passed']}/{report['total']} passed{RESET} "
        f"({RED}{report['failed_errors']} errors{RESET}, {YELLOW}{report['failed_warnings']} warnings{RESET})\n"
    )

    print(f"{BOLD}Factory Checks:{RESET}")
    for c in report["checks"]:
        if c["pass"]:
            icon = f"{GREEN}✓{RESET}"
        elif c["severity"] == "warn":
            icon = f"{YELLOW}⚠{RESET}"
        else:
            icon = f"{RED}✗{RESET}"
        detail = f" {DIM}({c['detail']}){RESET}" if c.get("detail") else ""
        print(f"  {icon} {c['name']}{detail}")

    active = [p for p in report["projects"] if p["status"] == "active"]
    if active:
        print(f"\n{BOLD}Active Projects Health:{RESET}")
        for p in active:
            fm = p["feature_map"]
            doc_str = f"{p['doc_age_days']}d" if p["doc_age_days"] is not None else "missing"
            git_str = f"dirty:{p['git_dirty']}" if p["has_git"] else "no-git"
            print(
                f"  {p['name']:<22} {p['health_score']:>3}/100  {_status_badge(p['health_status']):<20} "
                f"features={fm['total_features']}  doc={doc_str}  {git_str}"
            )
            for issue in p["issues"]:
                col = RED if issue["severity"] == "critical" else YELLOW
                print(f"      {col}- {issue['msg']}{RESET}")

    drift = report["manifest_drift"]
    if drift["phantom"] or drift["unregistered"] or drift["path_mismatch"]:
        print(f"\n{BOLD}{YELLOW}Manifest Drift (factory.yaml):{RESET}")
        for item in drift["phantom"]:
            print(f"  {RED}✗ Phantom:{RESET} {item['name']} ({item['declared_path']} missing on disk)")
        for item in drift["unregistered"]:
            print(f"  {YELLOW}⚠ Unregistered:{RESET} {item['name']} ({item['path']})")
        for item in drift["path_mismatch"]:
            print(f"  {YELLOW}⚠ Path mismatch:{RESET} {item['name']} (yaml={item['declared_path']} vs disk={item['actual_path']})")

    return 0 if report["failed_errors"] == 0 else 1


def _cmd_check(args: argparse.Namespace) -> int:
    sf_root = get_sf_root(args.root)
    target = args.project or "."
    project_dir = resolve_project_dir(sf_root, target)
    if project_dir is None:
        print(f"{RED}Project/path not found: {target}{RESET}", file=sys.stderr)
        return 1

    res = evaluate_project(sf_root, project_dir, include_disk=False)
    gate_arg = (args.gate or "all").upper()
    if gate_arg == "LINT":
        # Structural lint: G0 + .gitignore + committed-secrets check (no false positives on local .env)
        lint_checks = list(res["gates"]["G0"]["checks"])
        lint_checks.extend(c for c in res["gates"]["G1"]["checks"] if c["id"] == "has_gitignore")
        lint_checks.extend(c for c in res["gates"]["G2"]["checks"] if c["id"] == "no_secrets_committed")
        res["gates"]["LINT"] = {
            "name": "Structural & Secret Lint",
            "passed": sum(1 for c in lint_checks if c["pass"]),
            "total": len(lint_checks),
            "ok": all(c["pass"] for c in lint_checks),
            "checks": lint_checks,
        }
        selected_gates = ["LINT"]
    elif gate_arg == "ALL":
        selected_gates = ["G0", "G1", "G2", "G3", "G4"]
    else:
        selected_gates = [gate_arg]
    for g in selected_gates:
        if g not in res["gates"]:
            print(f"{RED}Unknown gate: {g}. Choose G0, G1, G2, G3, G4, lint, or all.{RESET}", file=sys.stderr)
            return 1

    if args.json:
        out = dict(res)
        out["selected_gates"] = {g: res["gates"][g] for g in selected_gates}
        print(json.dumps(out, ensure_ascii=False, indent=2))
    else:
        print(f"{BOLD}{CYAN}🏗️ Quality Gate Check: {res['name']}{RESET} ({res['status']} | {res['category']})")
        print(f"   Health Score: {BOLD}{res['health_score']}/100{RESET}  {_status_badge(res['health_status'])}")
        print(f"   Path: {res['path']}\n")

        total_pass = 0
        total_fail = 0
        error_fail = 0
        for g in selected_gates:
            gate = res["gates"][g]
            g_col = GREEN if gate["ok"] else YELLOW
            print(f"  {BOLD}{gate['name']}{RESET} {g_col}({gate['passed']}/{gate['total']}){RESET}")
            for c in gate["checks"]:
                if c["pass"]:
                    icon = f"{GREEN}✓{RESET}"
                    total_pass += 1
                else:
                    total_fail += 1
                    if c["severity"] == "error":
                        icon = f"{RED}✗{RESET}"
                        error_fail += 1
                    else:
                        icon = f"{YELLOW}⚠{RESET}"
                det = f" {DIM}({c['detail']}){RESET}" if c.get("detail") else ""
                print(f"    {icon} {c['label']}{det}")
            print()

        print(f"  Result: {GREEN}{total_pass} passed{RESET}, {RED}{total_fail} failed{RESET} ({error_fail} blocking)")
        return 0 if error_fail == 0 else 1

    blocking = sum(
        1
        for g in selected_gates
        for c in res["gates"][g]["checks"]
        if not c["pass"] and c["severity"] == "error"
    )
    return 0 if blocking == 0 else 1


def _cmd_status(args: argparse.Namespace) -> int:
    sf_root = get_sf_root(args.root)
    target = args.project or Path.cwd().name
    project_dir = resolve_project_dir(sf_root, target)
    if project_dir is None:
        print(f"{RED}Project not found: {target}{RESET}", file=sys.stderr)
        return 1

    res = evaluate_project(sf_root, project_dir, include_disk=True)
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    fm = res["feature_map"]
    print(f"{BOLD}{CYAN}📋 {res['name']}{RESET}")
    print(f"   Status: {res['status']} | Category: {res['category']} | Registered: {'yes' if res['registered'] else 'NO'}")
    print(f"   Health: {BOLD}{res['health_score']}/100{RESET} ({_status_badge(res['health_status'])})")
    print(f"   Path:   {res['path']}")
    print(f"   Disk:   {res['size']}")
    age_str = f"{res['doc_age_days']}d ago" if res["doc_age_days"] is not None else "unknown"
    print(f"   project-os:  {'✓' if res['has_project_os'] else '✗ Missing'} (current-state: {res['current_state_date'] or 'missing'}, {age_str})")
    print(f"   feature map: {'✓' if fm['valid'] else '✗'} ({fm['mapped']} mapped, {fm['covered']} covered)")
    if res["has_git"]:
        print(f"   Git:         branch={res['git_branch']} | dirty={res['git_dirty']} | last_commit={res['last_commit_date']}")
    else:
        print("   Git:         no repository")
    gate_str = "  ".join(
        f"{k}:{v['passed']}/{v['total']}" for k, v in res["gates_summary"].items()
    )
    print(f"   Gates:       {gate_str}")
    if res["issues"]:
        print(f"\n   {BOLD}Issues:{RESET}")
        for issue in res["issues"]:
            col = RED if issue["severity"] == "critical" else YELLOW
            print(f"     {col}- {issue['msg']}{RESET}")
    return 0


def _cmd_metrics(args: argparse.Namespace) -> int:
    sf_root = get_sf_root(args.root)
    report = evaluate_factory_health(sf_root, include_disk=bool(getattr(args, "disk", False)))
    disk = report["disk"]
    if not disk:
        # Reuse cached disk breakdown from latest snapshot if available
        snap = sf_root / "dashboard/data/health-report.json"
        if snap.is_file():
            try:
                disk = json.loads(snap.read_text(encoding="utf-8")).get("disk", {})
            except (OSError, json.JSONDecodeError):
                disk = {}
    if args.json:
        print(json.dumps({"summary": report["summary"], "disk": disk, "quality": report["quality"]}, indent=2))
        return 0

    s = report["summary"]
    q = report["quality"]
    d = disk
    print(f"{BOLD}{CYAN}📊 SoftwareFactory Metrics Summary{RESET}\n")
    print(f"  Projects:       {s['total']} total ({s['active']} active, {s['paused']} paused, {s['archived']} archived)")
    print(f"  Active Health:  {s['avg_active_health_score']}/100 avg ({s['active_healthy']} healthy, {s['active_warning']} warning, {s['active_critical']} critical)")
    print(f"  Feature Maps:   {s['total_features_mapped']} mapped · {s['total_features_covered']} covered")
    print(f"  Factory Checks: {report['passed']}/{report['total']} passed ({report['failed_errors']} errors, {report['failed_warnings']} warnings)")
    print(f"  Disk Footprint: total={d.get('total', '(run sf scan)')} | projects={d.get('projects', '?')} | shared={d.get('shared', '?')}")
    print(f"  Knowledge Base: {q['lessons_learned']} lessons | {q['patterns_documented']} patterns | {q['chrome_profiles']} chrome profiles")
    print(f"  Backup Status:  {'✓ ' if report['backup']['ok'] else '✗ '}{report['backup']['detail']}")
    return 0


def _cmd_scan(args: argparse.Namespace) -> int:
    sf_root = get_sf_root(args.root)
    report = write_scan_snapshots(sf_root, mode=args.mode)
    s = report["summary"]
    print(f"{GREEN}  ✓ Registry: {s['total']} projects ({s['active']} active, {s['paused']} paused, {s['archived']} archived){RESET}")
    print(f"{GREEN}  ✓ Health:   {report['passed']}/{report['total']} checks passed (avg active score: {s['avg_active_health_score']}/100){RESET}")
    print(f"  Disk: {report['disk'].get('total', '?')} total | node_modules: {report['node_modules']['count']} dirs | .env files: {report['env_files']['count']}")
    print(f"  Data saved to: {sf_root / 'dashboard' / 'data'}/")
    return 0


def _cmd_new_project(args: argparse.Namespace) -> int:
    sf_root = get_sf_root(args.root)
    res = scaffold_project(
        sf_root=sf_root,
        name=args.name,
        category=args.category,
        template=args.template or "",
        status=args.status,
        description=args.description or "",
        register=not args.no_register,
    )
    if args.json:
        print(json.dumps(res, ensure_ascii=False))
        return 0 if res["ok"] else 1
    if not res["ok"]:
        print(f"{RED}Error: {res['error']}{RESET}", file=sys.stderr)
        return 1
    print(f"{GREEN}{BOLD}✅ Project created: {res['path']}{RESET}")
    if res.get("template"):
        print(f"{GREEN}  ✓ Template '{res['template']}' applied{RESET}")
    print(f"{GREEN}  ✓ project-os + verification/feature-index.json initialized{RESET}")
    if res.get("registered_in_manifest"):
        print(f"{GREEN}  ✓ Registered in factory.yaml{RESET}")
    return 0


def _cmd_register(args: argparse.Namespace) -> int:
    sf_root = get_sf_root(args.root)
    res = register_project_in_manifest(
        sf_root=sf_root,
        name=args.name,
        category=args.category,
        status=args.status,
        rel_path=args.path,
        description=args.description or "",
    )
    if args.json:
        print(json.dumps(res, ensure_ascii=False))
    return 0 if res["ok"] else 1


def _cmd_resolve_path(args: argparse.Namespace) -> int:
    sf_root = get_sf_root(args.root)
    p = resolve_project_dir(sf_root, args.project)
    if p is None:
        return 1
    print(str(p))
    return 0


def _cmd_templates(args: argparse.Namespace) -> int:
    sf_root = get_sf_root(args.root)
    templates = list_templates(sf_root)
    if args.json:
        print(json.dumps(templates, ensure_ascii=False, indent=2))
        return 0
    print(f"{BOLD}{CYAN}🧩 SoftwareFactory Templates ({len(templates)}){RESET}\n")
    for tier, label in (("phase-1", "Phase 1 — Core Active"), ("phase-2", "Phase 2 — Ready to Use")):
        group = [t for t in templates if t.get("tier") == tier]
        if not group:
            continue
        print(f"  {BOLD}{label}:{RESET}")
        for t in group:
            print(f"    {GREEN}●{RESET} {t['id']:<20} {t.get('name', '')}")
            if t.get("description"):
                print(f"      {DIM}{t['description']}{RESET}")
        print()
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="SoftwareFactory unified health & quality gate engine")
    parser.add_argument("--root", default=None, help="Override SF_ROOT path")
    sub = parser.add_subparsers(dest="command", required=True)

    p_health = sub.add_parser("health", help="Run factory-wide health check")
    p_health.add_argument("--json", action="store_true")
    p_health.add_argument("--fast", action="store_true", help="Skip du disk calculations")
    p_health.set_defaults(func=_cmd_health)

    p_check = sub.add_parser("check", help="Run quality gates G0-G4 for a project")
    p_check.add_argument("project", nargs="?", default=".")
    p_check.add_argument("--gate", default="all", help="G0, G1, G2, G3, G4, or all")
    p_check.add_argument("--json", action="store_true")
    p_check.set_defaults(func=_cmd_check)

    p_status = sub.add_parser("status", help="Show detailed project health & git status")
    p_status.add_argument("project", nargs="?", default="")
    p_status.add_argument("--json", action="store_true")
    p_status.set_defaults(func=_cmd_status)

    p_metrics = sub.add_parser("metrics", help="Show concise factory metrics summary")
    p_metrics.add_argument("--json", action="store_true")
    p_metrics.add_argument("--disk", action="store_true", help="Recompute live disk sizes via du")
    p_metrics.set_defaults(func=_cmd_metrics)

    p_scan = sub.add_parser("scan", help="Write projects-registry.json & health-report.json")
    p_scan.add_argument("mode", nargs="?", default="all", choices=["all", "registry", "health"])
    p_scan.set_defaults(func=_cmd_scan)

    p_new = sub.add_parser("new-project", help="Scaffold a compliant project and register in factory.yaml")
    p_new.add_argument("name")
    p_new.add_argument("--category", "-c", default="tools")
    p_new.add_argument("--template", "-t", default="")
    p_new.add_argument("--status", default="paused")
    p_new.add_argument("--description", "-d", default="")
    p_new.add_argument("--no-register", action="store_true")
    p_new.add_argument("--json", action="store_true")
    p_new.set_defaults(func=_cmd_new_project)

    p_reg = sub.add_parser("register-project", help="Register an existing project in factory.yaml")
    p_reg.add_argument("name")
    p_reg.add_argument("--category", "-c", required=True)
    p_reg.add_argument("--status", default="paused")
    p_reg.add_argument("--path", default=None)
    p_reg.add_argument("--description", "-d", default="")
    p_reg.add_argument("--json", action="store_true")
    p_reg.set_defaults(func=_cmd_register)

    p_res = sub.add_parser("resolve-path", help="Print resolved path for a project slug or path")
    p_res.add_argument("project")
    p_res.set_defaults(func=_cmd_resolve_path)

    p_tpl = sub.add_parser("templates", help="List available starter templates")
    p_tpl.add_argument("--json", action="store_true")
    p_tpl.set_defaults(func=_cmd_templates)

    args = parser.parse_args()
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
