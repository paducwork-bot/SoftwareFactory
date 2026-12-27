#!/usr/bin/env python3
"""
Resource Auto-Tracker v3 (Focused Non-Library Edition)
======================================================
Scans ALL canonical Software Factory projects (read-only) to automatically
discover, track, and score high-leverage NON-LIBRARY resources:
  - agent-skill : Installed AI agent skill repos & plugins (~/.gemini/config/plugins, .claude/skills, .agents)
  - tool        : Workflow, browser, build, testing, deploy tools (gstack, cloakbrowser, patchright, playwright, wrangler, turborepo, biomejs, vitest, dyad...)
  - framework   : Core architectural frameworks (plasmo, nextjs, hono, fastapi, expo, tailwindcss)
  - service     : Cloud & platform services (cloudflare-d1, supabase)
  - reference   : Third-party GitHub repos cloned into projects / referral dirs (auto-discovered via .git/config)
  - template    : Reusable project starters

Generic npm/pip libraries (lodash, zod, axios, clsx, etc.) are intentionally EXCLUDED —
AI coding agents already know and recommend standard libraries natively.

Usage:
  python3 scripts/scan-resources.py           # Full scan (~3-5s)
  python3 scripts/scan-resources.py --quick   # Skip git & import deep scan
"""

import functools
import json
import os
import re
import shutil
import subprocess
import sys
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

from resource_drift import parse_semver_tuple, recompute_resource_drift
from resource_scoring import AUTO_WEIGHTS, compute_combined_score, resource_role_for_type


@functools.lru_cache(maxsize=1)
def _get_git_bin() -> str:
    """Prefer direct CLT/Homebrew git binary to avoid 6.4s macOS /usr/bin/git Xcode shim stall."""
    for candidate in (
        "/opt/homebrew/bin/git",
        "/Library/Developer/CommandLineTools/usr/bin/git",
        "/usr/local/bin/git",
    ):
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return shutil.which("git") or "git"

SF_ROOT = Path(os.environ.get("SF_ROOT") or Path(__file__).resolve().parent.parent)
_SCRIPTS_DIR = str(Path(__file__).resolve().parent)
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)
_DASHBOARD_DIR = str(SF_ROOT / "dashboard")
if _DASHBOARD_DIR not in sys.path:
    sys.path.insert(0, _DASHBOARD_DIR)
import factory_health as _factory_health  # noqa: E402
try:
    from control_plane.project_labs import read_lab_registry_fd_safe as _read_lab_registry_fd_safe
except Exception:
    _read_lab_registry_fd_safe = None
REGISTRY = SF_ROOT / "shared/resource-registry/registry.json"

# User's own GitHub org/username(s) — comma-separated via SF_OWN_GITHUB_OWNERS env var
# Excluded from third-party reference auto-discovery
OWN_GITHUB_OWNERS = {
    owner.strip().lower()
    for owner in os.environ.get("SF_OWN_GITHUB_OWNERS", "").split(",")
    if owner.strip()
}

# Allowed resource types (libraries intentionally excluded!)
ALLOWED_TYPES = {"agent-skill", "blueprint", "framework", "tool", "service", "template", "reference"}

# Commodity / baseline stack items (auto-tracked in background for drift/CVE, hidden from main High-Leverage table by default)
BASELINE_COMMODITY_IDS = {
    "nextjs",
    "tailwindcss",
    "playwright",
    "turborepo",
    "vitest",
    "biomejs",
    "wrangler",
    "hono-framework",
    "fastapi",
    "expo",
    "plasmo-framework",
    "supabase",
    "cloudflare-d1",
}

# Directories to NEVER descend into for dependency/import scanning
SKIP_DIRS = {
    "node_modules", ".venv", "venv", "env", "__pycache__", ".git", ".next",
    "dist", "build", ".turbo", ".plasmo", ".expo", ".cache", "coverage",
    "out", ".output", "releases", "referral-source-code", "referral",
    "chrome-profiles", ".chrome-profile", "backups", "admin-data", ".pytest_cache",
    ".mypy_cache", ".ruff_cache", "site-packages", "eggs", ".eggs",
    ".pnpm-store", "data", ".tmp", ".wrangler", ".playwright-cli",
    "logs", "target", "artifacts", "output", ".pyrogram",
}

_CLONE_WALK_SKIP = {
    "node_modules", ".venv", "venv", "env", "__pycache__", ".next",
    "dist", "build", ".turbo", "releases", "chrome-profiles",
    ".pnpm-store", "data", ".tmp", ".wrangler", ".playwright-cli",
    "logs", "target", "artifacts", "output", ".pyrogram",
    ".plasmo", ".expo", ".cache", "coverage", "out", ".output",
    "backups", "admin-data", "site-packages",
}

_JS_IMPORT_RE = re.compile(
    r"""(?:from\s+['"]([^'"./][^'"]*)['"]|require\(\s*['"]([^'"./][^'"]*)['"]\s*\)|import\(\s*['"]([^'"./][^'"]*)['"]\s*\)|import\s+['"]([^'"./][^'"]*)['"])"""
)
_PY_IMPORT_RE = re.compile(r"""^\s*(?:import|from)\s+([a-zA-Z_][a-zA-Z0-9_]*)""", re.MULTILINE)
_GIT_PKG_RE = re.compile(r'^[+-]\s*"([^"]+)"\s*:\s*"(?:\^|~|[0-9*]|workspace:|latest|>=)')
_GIT_REQ_RE = re.compile(r'^[+-]\s*([A-Za-z0-9_.\-]+)(?:\[[^\]]+\])?\s*(?:[=<>!~]=|===|$)')
_JS_EXTS = {".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs"}
_PY_EXTS = {".py"}
_MANIFEST_NAMES = {"package.json", "pyproject.toml", "wrangler.toml", "wrangler.jsonc", "wrangler.json", "turbo.json", "biome.json", "biome.jsonc"}


def _is_pruned_dir(name: str, skip_set: set[str]) -> bool:
    return (
        name in skip_set
        or name.startswith((".venv", "venv-", ".next", ".chrome-", ".wrangler"))
    )

# Only track these curated high-leverage packages from manifests/imports (NO generic libraries!)
TRACKED_PACKAGES = {
    # Frameworks
    "plasmo": "plasmo-framework",
    "@plasmo/storage": "plasmo-framework",
    "next": "nextjs",
    "hono": "hono-framework",
    "fastapi": "fastapi",
    "uvicorn": "fastapi",
    "expo": "expo",
    "tailwindcss": "tailwindcss",
    # Tools
    "playwright": "playwright",
    "@playwright/test": "playwright",
    "playwright-core": "playwright",
    "cloakbrowser": "cloakbrowser",
    "patchright": "patchright",
    "wrangler": "wrangler",
    "turbo": "turborepo",
    "@biomejs/biome": "biomejs",
    "vitest": "vitest",
    # Services
    "@supabase/supabase-js": "supabase",
    "@supabase/ssr": "supabase",
}

# Canonical primary package names whose version represents the framework/tool itself
# (so auxiliary plugins like @tailwindcss/typography or expo-font never shadow tailwindcss/expo)
PRIMARY_PACKAGES = {
    "plasmo",
    "next",
    "hono",
    "fastapi",
    "expo",
    "tailwindcss",
    "playwright",
    "@playwright/test",
    "cloakbrowser",
    "patchright",
    "wrangler",
    "turbo",
    "@biomejs/biome",
    "vitest",
    "@supabase/supabase-js",
}

# Seed metadata for tracked non-library resources that may be auto-discovered
AUTO_SEED_META = {
    "nextjs": {
        "name": "Next.js",
        "type": "framework",
        "source": "github",
        "url": "https://github.com/vercel/next.js",
        "author": "vercel",
        "language": "TypeScript",
        "description": "Fullstack React framework for web applications (App Router, SSR, API routes)",
        "tags": ["framework", "react", "fullstack", "web"],
        "install_method": "npx create-next-app@latest",
        "alternatives": ["hono-framework", "fastapi"],
    },
    "dyad": {
        "name": "Dyad (AI App Builder)",
        "type": "tool",
        "source": "github",
        "url": "https://github.com/dyad-sh/dyad",
        "author": "dyad-sh",
        "language": "TypeScript",
        "description": "Local, open-source AI app builder (Electron + React + AI SDK)",
        "tags": ["ai-builder", "tool", "electron", "local-ai"],
        "install_method": "git clone https://github.com/dyad-sh/dyad",
        "alternatives": ["gstack"],
    },
    "cloudflare-skills": {
        "name": "Cloudflare Official Agent Skills",
        "type": "agent-skill",
        "source": "github",
        "url": "https://github.com/cloudflare/skills",
        "author": "cloudflare",
        "language": "Markdown",
        "description": "Official Cloudflare AI agent skills plugin (Workers, Durable Objects, D1, R2, Agents SDK, Wrangler, Turnstile)",
        "tags": ["agent-skills", "cloudflare", "workers", "antigravity", "installed"],
        "install_method": "Antigravity Plugin: cloudflare",
        "alternatives": ["addyosmani-agent-skills", "anthropics-skills", "mattpocock-skills"],
    },
}

# Known third-party git repos that map to a specific tool ID rather than generic 'reference'
REPO_TO_TOOL_ID = {
    "cloakhq/cloakbrowser": "cloakbrowser",
    "dyad-sh/dyad": "dyad",
    "garrytan/gstack": "gstack",
    "kaliiiiiiiiii-vinyzu/patchright": "patchright",
    "addyosmani/agent-skills": "addyosmani-agent-skills",
    "cloudflare/skills": "cloudflare-skills",
    "anthropics/skills": "anthropics-skills",
    "mattpocock/skills": "mattpocock-skills",
    "leonxlnx/taste-skill": "leonxlnx-taste-skill",
    "sickn33/agentic-awesome-skills": "sickn33-agentic-awesome-skills",
    "shilpgohil/brain-dmit-analysis": "brain-dmit-analysis",
}

# CLI/config/plugin/reference resources where 0 code imports is completely normal
NON_IMPORT_RESOURCES = {
    "turborepo", "wrangler", "biomejs", "tailwindcss", "vitest", "playwright",
    "gstack", "cloudflare-d1", "plasmo-framework", "expo", "nextjs", "dyad",
    "addyosmani-agent-skills", "cloudflare-skills", "anthropics-skills",
    "mattpocock-skills", "leonxlnx-taste-skill", "sickn33-agentic-awesome-skills",
}

# Fixes for earlier hand-curated typos
CURATED_FIXES = {
    "plasmo-framework": {
        "url": "https://github.com/PlasmoHQ/plasmo",
        "author": "PlasmoHQ",
    },
    "patchright": {
        "url": "https://github.com/Kaliiiiiiiiii-Vinyzu/patchright",
        "author": "Kaliiiiiiiiii-Vinyzu",
    },
    "gstack": {
        "name": "gstack (Garry Tan)",
        "url": "https://github.com/garrytan/gstack",
        "source": "github",
        "author": "garrytan",
        "description": "Garry Tan's Claude Code workflow suite — headless browser QA, benchmark/security audits, dev notes (.gstack directory)",
        "tags": ["devtools", "claude-code", "browse", "qa", "ai-agent"],
    },
}

DEFAULT_ALTERNATIVES = {
    "addyosmani-agent-skills": ["cloudflare-skills", "anthropics-skills", "mattpocock-skills", "leonxlnx-taste-skill", "sickn33-agentic-awesome-skills"],
    "cloudflare-skills": ["addyosmani-agent-skills", "anthropics-skills"],
    "anthropics-skills": ["addyosmani-agent-skills", "mattpocock-skills", "leonxlnx-taste-skill"],
    "mattpocock-skills": ["addyosmani-agent-skills", "anthropics-skills", "leonxlnx-taste-skill"],
    "leonxlnx-taste-skill": ["addyosmani-agent-skills", "anthropics-skills", "mattpocock-skills"],
    "sickn33-agentic-awesome-skills": ["addyosmani-agent-skills", "anthropics-skills", "mattpocock-skills"],
    "playwright": ["cloakbrowser", "patchright"],
    "cloakbrowser": ["patchright", "playwright"],
    "patchright": ["cloakbrowser", "playwright"],
    "hono-framework": ["fastapi", "nextjs"],
    "fastapi": ["hono-framework"],
    "nextjs": ["hono-framework", "expo"],
    "cloudflare-d1": ["supabase"],
    "supabase": ["cloudflare-d1"],
    "gstack": ["dyad"],
    "ref-kiss-translator": ["ref-ext-saladict", "ref-easysubs"],
    "ref-ext-saladict": ["ref-kiss-translator", "ref-easysubs"],
    "ref-easysubs": ["ref-kiss-translator", "ref-ext-saladict"],
    "ref-ecdict": ["ref-english-wordnet", "ref-wordfreq"],
    "ref-english-wordnet": ["ref-ecdict", "ref-wordfreq"],
    "ref-douyin-tiktok-download-api": ["ref-youtube-dl"],
    "ref-youtube-dl": ["ref-douyin-tiktok-download-api"],
}


def parse_github_remote(remote: str) -> tuple[str | None, str | None]:
    cleaned = remote.replace("git+", "").replace("git://", "https://").strip().rstrip("/")
    m = re.search(r"github\.com[:/]([^/\s]+)/([^/\s#?]+)", cleaned)
    if not m:
        return None, None
    owner, repo = m.group(1), m.group(2)
    if repo.endswith(".git"):
        repo = repo[:-4]
    return owner, repo


def _parse_factory_statuses() -> dict[str, str]:
    """Read project status (active|paused|archived) from factory.yaml without pyyaml."""
    fy = SF_ROOT / "factory.yaml"
    statuses: dict[str, str] = {}
    if not fy.exists():
        return statuses
    in_projects = False
    cur = None
    for line in fy.read_text(errors="ignore").splitlines():
        if line.startswith("projects:"):
            in_projects = True
            continue
        if in_projects and line and not line.startswith(" ") and not line.startswith("#"):
            in_projects = False
            continue
        if not in_projects:
            continue
        m_proj = re.match(r"^  ([a-zA-Z0-9_-]+):\s*$", line)
        if m_proj:
            cur = m_proj.group(1)
            continue
        if cur:
            m_st = re.match(r"^\s+status:\s*(.+)", line)
            if m_st:
                statuses[cur] = m_st.group(1).strip().strip('"\'')
    return statuses


def find_canonical_projects() -> list[dict]:
    """Canonical non-overlapping projects from projects/*/* and archive/*/* (status via factory.yaml)."""
    by_real_path = {}
    yaml_statuses = _parse_factory_statuses()

    def register(name: str, path: Path, status: str, category: str):
        try:
            real = path.resolve()
        except Exception:
            return
        if not real.is_dir():
            return
        key = str(real)
        priority = {"active": 3, "paused": 2, "archived": 1}
        if key not in by_real_path or priority.get(status, 0) > priority.get(by_real_path[key]["status"], 0):
            by_real_path[key] = {"name": name, "path": real, "status": status, "category": category}

    projects_dir = SF_ROOT / "projects"
    if projects_dir.exists():
        for cat in sorted(projects_dir.iterdir()):
            if not cat.is_dir() or cat.name.startswith("."):
                continue
            for d in sorted(cat.iterdir()):
                if d.is_dir() and not d.name.startswith("."):
                    st = yaml_statuses.get(d.name, "paused")
                    register(d.name, d, st, cat.name)

    archive_dir = SF_ROOT / "archive"
    if archive_dir.exists():
        for q in sorted(archive_dir.iterdir()):
            if not q.is_dir() or q.name.startswith("."):
                continue
            for d in sorted(q.iterdir()):
                if d.is_dir() and not d.name.startswith("."):
                    register(d.name, d, "archived", "archive")

    manifest_projects = _factory_health.parse_factory_manifest(SF_ROOT).get("projects") or {}
    for slug, ext_path in sorted(_factory_health.get_external_project_roots(SF_ROOT).items()):
        meta = manifest_projects.get(slug) or {}
        st = str(meta.get("status") or yaml_statuses.get(slug, "paused"))
        cat = str(meta.get("category") or "external")
        register(slug, ext_path, st, cat)

    projects = sorted(by_real_path.values(), key=lambda x: len(str(x["path"])))
    non_nested = []
    for p in projects:
        p_str = str(p["path"])
        if any(p_str.startswith(str(parent["path"]) + os.sep) for parent in non_nested):
            continue
        non_nested.append(p)
    return sorted(non_nested, key=lambda x: x["name"])


def scan_cloned_third_party_repos(project_path: Path) -> list[dict]:
    """Find any third-party GitHub repos cloned inside a project (including referral dirs)."""
    found = []
    root_str = str(project_path)
    root_prefix = root_str + os.sep

    def _inspect_git_dir(dir_path: str) -> None:
        cfg_path = os.path.join(dir_path, ".git", "config")
        if not os.path.isfile(cfg_path):
            return
        try:
            with open(cfg_path, "r", encoding="utf-8", errors="ignore") as fh:
                cfg_txt = fh.read(32_768)
        except OSError:
            return
        m = re.search(r"url\s*=\s*(.+)", cfg_txt)
        if not m:
            return
        owner, repo = parse_github_remote(m.group(1))
        if owner and repo and owner.lower() not in OWN_GITHUB_OWNERS:
            slug = f"{owner.lower()}/{repo.lower()}"
            rel = dir_path[len(root_prefix):] if dir_path.startswith(root_prefix) else dir_path
            is_referral = "referral" in rel.lower()
            if slug in REPO_TO_TOOL_ID:
                rid = REPO_TO_TOOL_ID[slug]
                if rid == "brain-dmit-analysis":
                    rtype = "reference"
                elif rid in (
                    "addyosmani-agent-skills",
                    "anthropics-skills",
                    "mattpocock-skills",
                    "leonxlnx-taste-skill",
                    "sickn33-agentic-awesome-skills",
                ):
                    rtype = "agent-skill"
                else:
                    rtype = "tool"
            else:
                rid = "ref-" + re.sub(r"[^a-z0-9-]+", "-", repo.lower()).strip("-")
                rtype = "reference"
            found.append({
                "id": rid,
                "type": rtype,
                "name": repo,
                "owner": owner,
                "url": f"https://github.com/{owner}/{repo}",
                "rel_path": rel,
                "is_referral": is_referral,
            })

    root_ignore = _factory_health.load_project_ignore_dirs(project_path)

    def _walk_clones(cur_path: str, is_root: bool) -> None:
        try:
            with os.scandir(cur_path) as it:
                subdirs: list[str] = []
                has_git = False
                for de in it:
                    name = de.name
                    if name == ".git":
                        has_git = True
                        continue
                    try:
                        if de.is_dir(follow_symlinks=False) and not _is_pruned_dir(name, _CLONE_WALK_SKIP) and not (is_root and name in root_ignore):
                            subdirs.append(de.path)
                    except OSError:
                        continue
        except OSError:
            return
        if not is_root and has_git:
            _inspect_git_dir(cur_path)
            return  # don't descend inside a nested git repo
        for sd in subdirs:
            _walk_clones(sd, False)

    _walk_clones(root_str, True)
    return found


def _normalize_skill_source(raw_source: str) -> tuple[str, str] | tuple[None, None]:
    """Normalize a GitHub skill source (`owner/repo`, URL, or subpath) safely without shell calls."""
    s = str(raw_source or "").strip()
    if not s:
        return None, None
    gh = re.search(r"github\.com[:/]([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)", s, re.IGNORECASE)
    if gh:
        owner, repo = gh.group(1), gh.group(2)
    else:
        parts = [p for p in s.split("/") if p]
        if len(parts) < 2:
            return None, None
        owner, repo = parts[0], parts[1]
    if repo.endswith(".git"):
        repo = repo[:-4]
    if not re.fullmatch(r"[A-Za-z0-9_.-]+", owner) or not re.fullmatch(r"[A-Za-z0-9_.-]+", repo):
        return None, None
    return owner, repo


def scan_project_skills_lock(project_path: Path) -> dict:
    """Detect project-scoped agent-skill bundles declared in `skills-lock.json` AND verified on disk."""
    detected: dict = {}
    root_resolved = project_path.resolve()
    candidate_dirs = [project_path]
    if (project_path / "app").is_dir() and not (project_path / "app").is_symlink():
        candidate_dirs.append(project_path / "app")

    by_cid: dict[str, dict] = {}
    for base_dir in candidate_dirs:
        lock_file = base_dir / "skills-lock.json"
        if not lock_file.is_file() or lock_file.is_symlink():
            continue
        try:
            if lock_file.stat().st_size > 512 * 1024:
                continue
            payload = json.loads(lock_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        skills_map = payload.get("skills") if isinstance(payload, dict) else None
        if not isinstance(skills_map, dict):
            continue
        try:
            rel_lock = lock_file.relative_to(project_path).as_posix()
        except ValueError:
            rel_lock = "skills-lock.json"

        for skill_name, meta in skills_map.items():
            if not isinstance(skill_name, str) or not isinstance(meta, dict):
                continue
            if not re.fullmatch(r"[A-Za-z0-9_.-]+", skill_name):
                continue
            owner, repo = _normalize_skill_source(str(meta.get("source") or ""))
            if not owner or not repo:
                continue
            # Require actual on-disk SKILL.md inside .agents/skills or .claude/skills (not a stale lockfile!)
            installed_on_disk = False
            for skills_sub in (".agents", ".claude"):
                skill_md = base_dir / skills_sub / "skills" / skill_name / "SKILL.md"
                if skill_md.is_file() and not skill_md.is_symlink():
                    try:
                        if skill_md.resolve().is_relative_to(root_resolved):
                            installed_on_disk = True
                            break
                    except OSError:
                        pass
            if not installed_on_disk:
                continue

            slug_low = f"{owner.lower()}/{repo.lower()}"
            cid = REPO_TO_TOOL_ID.get(slug_low)
            if not cid:
                if owner.lower() in OWN_GITHUB_OWNERS:
                    continue
                cid = re.sub(r"[^a-z0-9-]+", "-", f"{owner.lower()}-{repo.lower()}").strip("-")[:48]
            if not cid:
                continue

            bucket = by_cid.setdefault(cid, {
                "owner": owner,
                "repo": repo,
                "skills": set(),
                "commits": set(),
                "rel_lock": rel_lock,
            })
            bucket["skills"].add(skill_name)
            commit = str(meta.get("commit") or "").strip()
            if re.fullmatch(r"[0-9a-fA-F]{7,40}", commit):
                bucket["commits"].add(commit.lower())

    for cid, b in by_cid.items():
        verified_cnt = len(b["skills"])
        if verified_cnt == 0:
            continue
        commit_suffix = f"@{next(iter(b['commits']))[:8]}" if len(b["commits"]) == 1 else ""
        detected[cid] = {
            "version": f"{verified_cnt} skills{commit_suffix}",
            "dev_only": False,
            "found_in": b["rel_lock"],
            "purpose": f"Project-scoped skills ({verified_cnt} verified in {b['rel_lock']})",
            "notes": f"Verified SKILL.md on disk ({verified_cnt} skills); source={b['owner']}/{b['repo']}",
            "depth": max(3, verified_cnt),
            "repo_meta": {
                "id": cid,
                "type": "agent-skill",
                "name": b["repo"],
                "owner": b["owner"],
                "url": f"https://github.com/{b['owner']}/{b['repo']}",
                "rel_path": b["rel_lock"],
                "is_referral": False,
            },
        }
    return detected


def scan_project_non_library(project_path: Path, quick: bool = False) -> dict:
    """
    Scan a single canonical project in a single pruned os.scandir pass for:
      - tracked frameworks / tools / services in manifests
      - real file imports for tracked tools / frameworks / services
      - tool config footprints (.gstack, wrangler/D1, turbo, biome)
      - cloned third-party GitHub repos (tools & references)
    """
    detected = {}        # rid -> {version, dev_only, found_in, purpose, notes, _ver_rank}
    import_files = Counter()
    pyproj_res = [
        (cid, raw_pkg, re.compile(rf'["\']({re.escape(raw_pkg)}(?:\[[^\]]+\])?\s*(?:[>=<!~^][^"\']*)?)["\']', re.IGNORECASE))
        for raw_pkg, cid in TRACKED_PACKAGES.items()
    ]

    def _record_detected(
        cid: str,
        *,
        version: str,
        dev_only: bool,
        found_in: str,
        purpose: str,
        notes: str,
        ver_rank: int,
        depth: int = 0,
        repo_meta: dict | None = None,
    ) -> None:
        prev = detected.get(cid)
        if prev is None:
            entry = {
                "version": version,
                "dev_only": dev_only,
                "found_in": found_in,
                "purpose": purpose,
                "notes": notes,
                "_ver_rank": ver_rank,
            }
            if depth:
                entry["depth"] = depth
            if repo_meta:
                entry["repo_meta"] = repo_meta
            detected[cid] = entry
            return
        if not dev_only:
            prev["dev_only"] = False
        if depth > prev.get("depth", 0):
            prev["depth"] = depth
        if repo_meta and not prev.get("repo_meta"):
            prev["repo_meta"] = repo_meta
        if ver_rank > prev.get("_ver_rank", 0):
            prev["version"] = version
            prev["found_in"] = found_in
            prev["purpose"] = purpose
            prev["notes"] = notes
            prev["_ver_rank"] = ver_rank

    # 1. Discover cloned third-party GitHub repos (fast pruned scandir)
    cloned_repos = scan_cloned_third_party_repos(project_path)
    cloned_abs_dirs: set[str] = set()
    for cr in cloned_repos:
        cloned_abs_dirs.add(str(project_path / cr["rel_path"]))
        detected[cr["id"]] = {
            "version": "cloned repo",
            "dev_only": False,
            "found_in": cr["rel_path"],
            "purpose": f"{'Reference repo' if cr['is_referral'] else 'Cloned repo'}: {cr['rel_path']}",
            "notes": f"GitHub: {cr['url']}",
            "depth": 8 if not cr["is_referral"] else 5,
            "repo_meta": cr,
        }

    # 1b. Project-scoped agent-skill bundles verified via skills-lock.json + on-disk SKILL.md
    for scid, sinfo in scan_project_skills_lock(project_path).items():
        if scid not in detected:
            detected[scid] = sinfo

    # 2. Pruned os.scandir walk for manifests, footprints, and source imports (zero extra stat/Path allocs)
    root_str = str(project_path)
    root_prefix = root_str + os.sep
    root_ignore = _factory_health.load_project_ignore_dirs(project_path)

    def _walk_src(cur_path: str) -> None:
        try:
            with os.scandir(cur_path) as it:
                subdirs: list[str] = []
                file_entries: list[os.DirEntry] = []
                for de in it:
                    name = de.name
                    try:
                        if de.is_dir(follow_symlinks=False):
                            if name == ".gstack":
                                gd = Path(de.path)
                                artifacts = [x.name for x in gd.iterdir() if not x.name.startswith(".")]
                                rel_gd = de.path[len(root_prefix):] if de.path.startswith(root_prefix) else name
                                detected["gstack"] = {
                                    "version": f"{len(artifacts)} artifacts",
                                    "dev_only": False,
                                    "found_in": rel_gd,
                                    "purpose": f".gstack workspace ({len(artifacts)} audit/report artifacts)",
                                    "notes": ", ".join(sorted(artifacts)[:6]),
                                    "depth": max(3, len(artifacts) * 3),
                                }
                                continue
                            if de.path in cloned_abs_dirs:
                                continue
                            if cur_path == root_str and name in root_ignore:
                                continue
                            if not _is_pruned_dir(name, SKIP_DIRS):
                                subdirs.append(de.path)
                        elif de.is_file(follow_symlinks=False):
                            file_entries.append(de)
                    except OSError:
                        continue
        except OSError:
            return

        rel_dir = cur_path[len(root_prefix):] if cur_path.startswith(root_prefix) else ""
        for de in file_entries:
            fname = de.name
            is_req = fname.startswith("requirements") and fname.endswith(".txt")
            is_manifest = fname in _MANIFEST_NAMES or is_req
            dot_idx = fname.rfind(".")
            ext = fname[dot_idx:].lower() if dot_idx != -1 else ""
            is_code = (not quick) and (ext in _JS_EXTS or ext in _PY_EXTS)
            if not is_manifest and not is_code:
                continue

            rel_file = f"{rel_dir}/{fname}" if rel_dir else fname
            fpath_str = de.path

            if fname == "package.json":
                try:
                    with open(fpath_str, "r", encoding="utf-8", errors="ignore") as fh:
                        pkg_data = json.load(fh)
                    for section in ("dependencies", "devDependencies"):
                        is_dev = section == "devDependencies"
                        for raw_name, ver in pkg_data.get(section, {}).items():
                            cid = TRACKED_PACKAGES.get(raw_name)
                            if not cid and raw_name.startswith("expo-"):
                                cid = "expo"
                            if not cid and raw_name.startswith("@tailwindcss/"):
                                cid = "tailwindcss"
                            if not cid and raw_name.startswith("@hono/"):
                                cid = "hono-framework"
                            if not cid and raw_name.startswith("@plasmo/"):
                                cid = "plasmo-framework"
                            if not cid and raw_name.startswith("@playwright/"):
                                cid = "playwright"
                            if not cid and raw_name.startswith("@vitest/"):
                                cid = "vitest"
                            if not cid:
                                continue
                            ver_str = str(ver)
                            has_semver = parse_semver_tuple(ver_str) is not None
                            if raw_name in PRIMARY_PACKAGES and has_semver:
                                rank = 4
                            elif raw_name in PRIMARY_PACKAGES:
                                rank = 3
                            elif has_semver:
                                rank = 2
                            else:
                                rank = 1
                            _record_detected(
                                cid,
                                version=ver_str,
                                dev_only=is_dev,
                                found_in=rel_file,
                                purpose=f"Used in {rel_file}",
                                notes=f"Version: {ver_str}",
                                ver_rank=rank,
                            )
                except Exception:
                    pass

            elif is_req:
                try:
                    with open(fpath_str, "r", encoding="utf-8", errors="ignore") as fh:
                        for line in fh:
                            line = line.strip()
                            if not line or line.startswith("#") or line.startswith("-"):
                                continue
                            raw = re.split(r"[>=<!\[;\s]", line)[0].strip().lower()
                            cid = TRACKED_PACKAGES.get(raw)
                            if cid:
                                has_semver = parse_semver_tuple(line) is not None
                                rank = 4 if (raw in PRIMARY_PACKAGES and has_semver) else (2 if has_semver else 1)
                                _record_detected(
                                    cid,
                                    version=line,
                                    dev_only=False,
                                    found_in=rel_file,
                                    purpose=f"Used in {rel_file}",
                                    notes=line,
                                    ver_rank=rank,
                                )
                except Exception:
                    pass

            elif fname == "pyproject.toml":
                try:
                    with open(fpath_str, "r", encoding="utf-8", errors="ignore") as fh:
                        content = fh.read(256_000)
                    for cid, raw_pkg, pat in pyproj_res:
                        m_py = pat.search(content)
                        if m_py:
                            spec = m_py.group(1).strip()
                            has_semver = parse_semver_tuple(spec) is not None
                            rank = 4 if (raw_pkg in PRIMARY_PACKAGES and has_semver) else (2 if has_semver else 1)
                            _record_detected(
                                cid,
                                version=spec if has_semver else "pyproject.toml",
                                dev_only=False,
                                found_in=rel_file,
                                purpose=f"Used in {rel_file}",
                                notes=spec or "pyproject.toml",
                                ver_rank=rank,
                            )
                except Exception:
                    pass

            elif fname in ("wrangler.toml", "wrangler.jsonc", "wrangler.json"):
                _record_detected(
                    "wrangler",
                    version="configured",
                    dev_only=False,
                    found_in=rel_file,
                    purpose=f"Cloudflare Workers config ({rel_file})",
                    notes="Wrangler deployment config",
                    ver_rank=1,
                    depth=8,
                )
                try:
                    with open(fpath_str, "r", encoding="utf-8", errors="ignore") as fh:
                        txt = fh.read(128_000)
                    if "d1_databases" in txt:
                        _record_detected(
                            "cloudflare-d1",
                            version="D1 binding",
                            dev_only=False,
                            found_in=rel_file,
                            purpose=f"Cloudflare D1 database in {rel_file}",
                            notes="d1_databases binding active",
                            ver_rank=1,
                            depth=10,
                        )
                except Exception:
                    pass

            elif fname == "turbo.json":
                _record_detected(
                    "turborepo",
                    version="configured",
                    dev_only=False,
                    found_in=rel_file,
                    purpose=f"Monorepo pipeline ({rel_file})",
                    notes="turbo.json",
                    ver_rank=1,
                    depth=8,
                )

            elif fname in ("biome.json", "biome.jsonc"):
                _record_detected(
                    "biomejs",
                    version="configured",
                    dev_only=False,
                    found_in=rel_file,
                    purpose=f"Biome config ({rel_file})",
                    notes="biome.json",
                    ver_rank=1,
                    depth=8,
                )

            if is_code:
                try:
                    if de.stat(follow_symlinks=False).st_size > 512_000:
                        continue
                    with open(fpath_str, "r", encoding="utf-8", errors="ignore") as fh:
                        text = fh.read()
                except Exception:
                    continue

                seen = set()
                if ext in _JS_EXTS:
                    for m in _JS_IMPORT_RE.finditer(text):
                        spec = next((g for g in m.groups() if g), None)
                        if not spec:
                            continue
                        parts = spec.split("/")
                        pkg = f"{parts[0]}/{parts[1]}" if spec.startswith("@") and len(parts) >= 2 else parts[0]
                        cid = TRACKED_PACKAGES.get(pkg)
                        if not cid and pkg.startswith("expo-"):
                            cid = "expo"
                        if not cid and pkg.startswith("@plasmo/"):
                            cid = "plasmo-framework"
                        if cid:
                            seen.add(cid)
                else:
                    for m in _PY_IMPORT_RE.finditer(text):
                        mod = m.group(1).lower()
                        cid = TRACKED_PACKAGES.get(mod)
                        if cid:
                            seen.add(cid)
                            if cid not in detected:
                                detected[cid] = {
                                    "version": "imported",
                                    "dev_only": False,
                                    "found_in": rel_file,
                                    "purpose": f"Imported in {rel_file}",
                                    "notes": "Direct Python import",
                                }
                for cid in seen:
                    import_files[cid] += 1

        for sd in subdirs:
            _walk_src(sd)

    _walk_src(root_str)
    return {"detected": detected, "imports": import_files}


def analyze_project_git(project_path: Path, tracked_ids: set[str]) -> dict:
    """Fast single-pass git longevity, fix commits, and removed-dep churn detection."""
    res = {"repo_age_days": 0, "dep_ages": {}, "fix_commits": Counter(), "removed_deps": set()}
    git_roots = []
    if (project_path / ".git").exists():
        git_roots.append(project_path)
    else:
        for child in project_path.iterdir():
            if child.is_dir() and child.name not in SKIP_DIRS and (child / ".git").exists():
                git_roots.append(child)
    if not git_roots:
        return res

    now = datetime.now(timezone.utc)
    fix_kw = ("fix", "bug", "broken", "workaround", "revert", "patch", "hotfix", "crash")
    git_bin = _get_git_bin()
    tracked_patterns = [
        (tid, tok, re.compile(rf"\b{re.escape(tok)}\b"))
        for tid in tracked_ids
        for tok in (tid.replace("-framework", "").replace("ref-", ""),)
        if len(tok) >= 4
    ]

    for gr in git_roots[:2]:
        try:
            proc = subprocess.run(
                [git_bin, "log", "--format=%aI\t%s", "-n", "500"],
                cwd=str(gr), capture_output=True, text=True, timeout=10,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                lines = proc.stdout.strip().splitlines()
                oldest_ts = lines[-1].split("\t")[0]
                try:
                    dt = datetime.fromisoformat(oldest_ts.replace("Z", "+00:00"))
                    res["repo_age_days"] = max(res["repo_age_days"], max(1, (now - dt).days))
                except Exception:
                    pass
                for line in lines:
                    parts = line.split("\t", 1)
                    if len(parts) < 2:
                        continue
                    subj = parts[1].lower()
                    if not any(k in subj for k in fix_kw):
                        continue
                    for tid, tok, pat in tracked_patterns:
                        if tok in subj and pat.search(subj):
                            res["fix_commits"][tid] += 1
        except Exception:
            pass

        try:
            proc = subprocess.run(
                [git_bin, "log", "--format=COMMIT_DATE:%aI", "-p", "-n", "60", "--", "*package.json", "*requirements*.txt"],
                cwd=str(gr), capture_output=True, text=True, timeout=10,
            )
            if proc.returncode == 0 and proc.stdout:
                cur_dt = None
                pkg_re = _GIT_PKG_RE
                req_re = _GIT_REQ_RE
                in_req_file = False
                seen_added, seen_removed = {}, set()
                for line in proc.stdout.splitlines():
                    if line.startswith("COMMIT_DATE:"):
                        try:
                            cur_dt = datetime.fromisoformat(line[12:].strip().replace("Z", "+00:00"))
                        except Exception:
                            cur_dt = None
                        continue
                    if line.startswith("diff --git "):
                        in_req_file = "requirements" in line.lower()
                        continue
                    if line.startswith(("+++", "---")):
                        continue
                    if not cur_dt:
                        continue
                    m = req_re.match(line) if in_req_file else pkg_re.match(line)
                    if not m:
                        continue
                    pkg_key = m.group(1).lower() if in_req_file else m.group(1)
                    cid = TRACKED_PACKAGES.get(pkg_key) or TRACKED_PACKAGES.get(m.group(1))
                    if not cid:
                        continue
                    if line.startswith("+"):
                        if cid not in seen_added or cur_dt < seen_added[cid]:
                            seen_added[cid] = cur_dt
                    elif line.startswith("-"):
                        seen_removed.add(cid)
                for cid, dt in seen_added.items():
                    res["dep_ages"][cid] = max(res["dep_ages"].get(cid, 0), max(1, (now - dt).days))
                for cid in seen_removed:
                    if cid not in tracked_ids:
                        res["removed_deps"].add(cid)
        except Exception:
            pass

    return res


def check_build_health(project_path: Path) -> bool:
    for f in ("pnpm-lock.yaml", "package-lock.json", "yarn.lock", "uv.lock"):
        if (project_path / f).exists() or (project_path / "app" / f).exists():
            return True
    for d in (".venv", "venv", "node_modules", "app/node_modules", "dist", "build", ".next", ".git"):
        if (project_path / d).exists():
            return True
    return False


def scan_installed_agent_skills() -> dict:
    """Detect ALL locally installed AI agent skill plugins across Antigravity / Claude / Cursor (dynamic via .git/config)."""
    detected = {}
    plugin_roots = [
        Path.home() / ".gemini" / "config" / "plugins",
        Path.home() / ".claude" / "skills",
        Path.home() / ".agents" / "skills",
    ]
    for root in plugin_roots:
        if not root.exists():
            continue
        for entry in sorted(root.iterdir()):
            if not entry.is_dir() or entry.name.startswith("."):
                continue
            git_cfg = entry / ".git" / "config"
            remote = ""
            raw_remote = ""
            if git_cfg.is_file():
                m = re.search(r"url\s*=\s*(.+)", git_cfg.read_text(errors="ignore"))
                if m:
                    raw_remote = m.group(1).strip()
                    remote = raw_remote.lower()
            skills_dir = entry / "skills"
            skill_count = len([x for x in skills_dir.iterdir() if x.is_dir()]) if skills_dir.is_dir() else (
                1 if (entry / "SKILL.md").is_file() else 0
            )
            if skill_count == 0 and not remote:
                continue

            owner, repo = parse_github_remote(raw_remote) if raw_remote else (None, None)
            rid = None
            if "addyosmani/agent-skills" in remote or entry.name == "agent-skills":
                rid = "addyosmani-agent-skills"
            elif "cloudflare" in entry.name.lower() or "cloudflare/skills" in remote:
                rid = "cloudflare-skills"
            elif "anthropics/skills" in remote:
                rid = "anthropics-skills"
            elif "mattpocock/skills" in remote:
                rid = "mattpocock-skills"
            elif "taste-skill" in remote:
                rid = "leonxlnx-taste-skill"
            elif "agentic-awesome-skills" in remote:
                rid = "sickn33-agentic-awesome-skills"
            elif owner and repo and owner.lower() not in OWN_GITHUB_OWNERS:
                rid = re.sub(r"[^a-z0-9-]+", "-", f"{owner.lower()}-{repo.lower()}").strip("-")[:48]

            if rid:
                repo_meta = None
                if owner and repo:
                    repo_meta = {
                        "id": rid,
                        "type": "agent-skill",
                        "name": repo,
                        "owner": owner,
                        "url": f"https://github.com/{owner}/{repo}",
                        "rel_path": str(entry),
                        "is_referral": False,
                    }
                detected[rid] = {
                    "project": "antigravity-global",
                    "version": f"{skill_count} skills installed",
                    "found_in": str(entry),
                    "purpose": f"Active Antigravity plugin ({skill_count} skills)",
                    "notes": f"Installed at {entry}",
                    "depth": max(5, skill_count * 2),
                    "repo_meta": repo_meta,
                }
    return detected


def scan_wd_black_system_tools() -> dict:
    """Detect installed runnable tools & wrappers under /Volumes/WD_BLACK/System/Tools."""
    detected: dict = {}
    tools_root = Path(os.environ.get("SF_TOOLS_DIR") or "/Volumes/WD_BLACK/System/Tools")
    if not tools_root.is_dir():
        return detected

    known_wrappers = {
        "rea-run.sh": ("morluto", "rea", "morluto-rea"),
        "dittu-run.sh": ("Manish-Tamang", "dittu", "manish-tamang-dittu"),
        "perfectclone-run.sh": ("eshaangulati123", "perfectclone", "eshaangulati123-perfectclone"),
    }

    for entry in sorted(tools_root.iterdir()):
        if entry.name.startswith("."):
            continue
        owner = None
        repo = None
        rid = None
        if entry.is_dir():
            git_cfg = entry / ".git" / "config"
            if git_cfg.is_file():
                m = re.search(r"url\s*=\s*(.+)", git_cfg.read_text(errors="ignore"))
                if m:
                    owner, repo = parse_github_remote(m.group(1).strip())
            if owner and repo:
                slug = f"{owner.lower()}/{repo.lower()}"
                rid = REPO_TO_TOOL_ID.get(slug) or re.sub(r"[^a-z0-9-]+", "-", f"{owner.lower()}-{repo.lower()}").strip("-")[:48]
        elif entry.is_file() and entry.name.endswith("-run.sh"):
            if entry.name in known_wrappers:
                owner, repo, rid = known_wrappers[entry.name]
            else:
                try:
                    txt = entry.read_text(encoding="utf-8", errors="ignore")[:2048]
                    # Only trust an explicit GitHub remote or our generated wrapper header.
                    header = re.search(
                        r"(?m)^# SoftwareFactory Slot Champion wrapper \([\w.-]+: ([\w.-]+)/([\w.-]+)\)$", txt
                    )
                    owner, repo = header.groups() if header else parse_github_remote(txt)
                    if owner and repo:
                        rid = re.sub(r"[^a-z0-9-]+", "-", f"{owner.lower()}-{repo.lower()}").strip("-")[:48]
                except OSError:
                    pass

        if rid and owner and repo:
            wrapper = tools_root / f"{repo.lower()}-run.sh"
            install_hint = str(wrapper if wrapper.is_file() else entry)
            detected[rid] = {
                "project": "factory-toolchain",
                "version": "installed tool",
                "found_in": install_hint,
                "purpose": f"Installed WD_BLACK Factory Tool: {install_hint}",
                "notes": f"GitHub: https://github.com/{owner}/{repo}",
                "depth": 10,
                "repo_meta": {
                    "id": rid,
                    "type": "tool",
                    "name": repo,
                    "owner": owner,
                    "url": f"https://github.com/{owner}/{repo}",
                    "rel_path": install_hint,
                    "is_referral": False,
                },
            }
    return detected


def calc_experience_from_signals(dep_id: str, rtype: str, signals: dict) -> tuple[float | None, dict]:
    """Calculate Auto-Experience Score (0-10) with transparent weighted breakdown.

    Reference repos (`type == 'reference'`) are scored strictly on reference relevance
    (usage spread, depth, longevity) without inheriting parent project build_health / production_role.
    """
    spread = signals.get("usage_spread", 0)
    removed_count = len(signals.get("removed_from", []))
    if spread == 0 and removed_count == 0:
        return None, {}

    breakdown = {}
    weights = {}

    if rtype == "reference":
        s_spread = 9.0 if spread >= 3 else (7.5 if spread == 2 else 5.8)
        breakdown["usage_spread"] = s_spread
        weights["usage_spread"] = 0.40

        total_imports = signals.get("total_imports", 0)
        s_depth = 8.0 if total_imports >= 15 else (6.8 if total_imports >= 8 else 5.8)
        breakdown["import_depth"] = s_depth
        weights["import_depth"] = 0.35

        max_age = signals.get("max_age_days", 0)
        if max_age > 0:
            s_age = 8.5 if max_age >= 180 else (7.5 if max_age >= 90 else (6.5 if max_age >= 30 else 5.5))
            breakdown["longevity"] = s_age
            weights["longevity"] = 0.25

        total_w = sum(weights.values())
        score = sum(breakdown[k] * weights[k] for k in weights) / total_w
        return round(min(7.5, score), 1), breakdown

    # 1. Usage spread (25%)
    if spread >= 4: s_spread = 10.0
    elif spread == 3: s_spread = 8.8
    elif spread == 2: s_spread = 7.5
    elif spread == 1: s_spread = 6.0 if rtype in ("agent-skill", "reference") else 5.5
    else: s_spread = 2.0
    breakdown["usage_spread"] = s_spread
    weights["usage_spread"] = 0.25

    # 2. Usage / Import depth (25%)
    total_imports = signals.get("total_imports", 0)
    is_non_import = dep_id in NON_IMPORT_RESOURCES or rtype in ("agent-skill", "reference", "template") or signals.get("always_dev_dep", False)
    if total_imports >= 40: s_imp = 10.0
    elif total_imports >= 15: s_imp = 9.0
    elif total_imports >= 5: s_imp = 7.8
    elif total_imports >= 1: s_imp = 6.2
    else: s_imp = 7.0 if is_non_import else 4.0
    breakdown["import_depth"] = s_imp
    weights["import_depth"] = 0.25

    # 3. Longevity (15% — only if git age measured)
    max_age = signals.get("max_age_days", 0)
    if max_age > 0:
        if max_age >= 180: s_age = 10.0
        elif max_age >= 90: s_age = 9.0
        elif max_age >= 30: s_age = 7.5
        elif max_age >= 7: s_age = 6.0
        else: s_age = 5.0
        breakdown["longevity"] = s_age
        weights["longevity"] = 0.15

    # 4. Stability (15%)
    bug_density = signals.get("bug_density", 0.0)
    s_stab = round(max(1.0, 10.0 - min(5.0, bug_density * 2.0) - min(6.0, removed_count * 3.0)), 1)
    breakdown["stability"] = s_stab
    weights["stability"] = 0.15

    # 5. Build health (10%)
    health_rate = signals.get("build_health_rate", 0.0)
    breakdown["build_health"] = round(3.0 + 7.0 * health_rate, 1)
    weights["build_health"] = 0.10

    # 6. Production role (10%)
    breakdown["production_role"] = 7.0 if signals.get("always_dev_dep", False) else 9.0
    weights["production_role"] = 0.10

    total_w = sum(weights.values())
    score = sum(breakdown[k] * weights[k] for k in weights) / total_w
    return round(score, 1), breakdown


def scan_all(quick: bool = False) -> tuple[dict, list[dict]]:
    print("🔍 Scanning canonical projects for non-library resources (skills, tools, frameworks, services, refs)...\n")
    projects = find_canonical_projects()
    print(f"   Found {len(projects)} canonical non-overlapping projects\n")

    all_res = defaultdict(lambda: {
        "projects": [],
        "project_names": set(),
        "total_imports": 0,
        "total_fix_commits": 0,
        "max_age_days": 0,
        "removed_from": set(),
        "build_healthy_count": 0,
        "build_total_count": 0,
        "always_dev_dep": True,
        "versions": set(),
        "repo_meta": None,
    })

    def _scan_one_project(proj: dict) -> tuple[dict, dict, bool, dict, list[dict]]:
        ppath = proj["path"]
        scanned = scan_project_non_library(ppath, quick=quick)
        detected = scanned["detected"]
        healthy = check_build_health(ppath)
        git_info = {"repo_age_days": 0, "dep_ages": {}, "fix_commits": Counter(), "removed_deps": set()}
        if not quick and detected:
            git_info = analyze_project_git(ppath, set(detected.keys()))
        lab_entries: list[dict] = []
        if _read_lab_registry_fd_safe is not None:
            try:
                parsed_labs, _, lab_status = _read_lab_registry_fd_safe(ppath)
                if lab_status == "ok" and isinstance(parsed_labs, dict):
                    for entry in parsed_labs.get("candidates") or []:
                        if entry.get("canonical_repo") and str(entry.get("lab_status") or "").lower() in ("adopted", "testing"):
                            lab_entries.append({
                                "project": proj["name"],
                                "lab_slug": entry["lab_slug"],
                                "canonical_repo": entry["canonical_repo"],
                                "lab_status": entry["lab_status"],
                                "pinned_sha": entry.get("pinned_sha") or "",
                                "category": entry.get("category") or "",
                            })
            except Exception:
                lab_entries = []
        return proj, scanned, healthy, git_info, lab_entries

    with ThreadPoolExecutor(max_workers=min(6, max(1, len(projects)))) as pool:
        scan_results = list(pool.map(_scan_one_project, projects))

    lab_tracked_by_repo: dict[str, list[dict]] = defaultdict(list)
    for proj, scanned, healthy, git_info, lab_entries in scan_results:
        pname = proj["name"]
        ppath = proj["path"]
        detected = scanned["detected"]
        imports = scanned["imports"]
        for le in lab_entries:
            lab_tracked_by_repo[str(le["canonical_repo"]).lower()].append(le)

        for cid, info in detected.items():
            d = all_res[cid]
            if pname not in d["project_names"]:
                d["project_names"].add(pname)
                d["projects"].append({
                    "project": pname,
                    "path": str(ppath),
                    "version": info["version"],
                    "dev_only": info["dev_only"],
                    "found_in": info["found_in"],
                    "purpose": info.get("purpose", f"Auto-detected: {info['found_in']}"),
                    "notes": info.get("notes", ""),
                })
                d["build_total_count"] += 1
                if healthy:
                    d["build_healthy_count"] += 1
            d["versions"].add(info["version"])
            if not info["dev_only"]:
                d["always_dev_dep"] = False
            if info.get("repo_meta") and not d["repo_meta"]:
                d["repo_meta"] = info["repo_meta"]
            d["total_imports"] += imports.get(cid, 0) + info.get("depth", 0)
            dep_age = git_info["dep_ages"].get(cid, git_info["repo_age_days"])
            d["max_age_days"] = max(d["max_age_days"], dep_age)
            d["total_fix_commits"] += git_info["fix_commits"].get(cid, 0)

        for rem_cid in git_info["removed_deps"]:
            all_res[rem_cid]["removed_from"].add(pname)

        print(f"  📁 {pname:22s} [{proj['status']:8s}] → {len(detected)} tracked resources")

    # Installed AI Agent Skills plugins (all global plugins dynamically)
    skills = scan_installed_agent_skills()
    for cid, sinfo in skills.items():
        d = all_res[cid]
        if sinfo["project"] not in d["project_names"]:
            d["project_names"].add(sinfo["project"])
            d["projects"].append({
                "project": sinfo["project"],
                "path": sinfo["found_in"],
                "version": sinfo["version"],
                "dev_only": False,
                "found_in": sinfo["found_in"],
                "purpose": sinfo["purpose"],
                "notes": sinfo["notes"],
            })
            d["build_total_count"] += 1
            d["build_healthy_count"] += 1
        d["always_dev_dep"] = False
        d["total_imports"] += sinfo["depth"]
        d["versions"].add(sinfo["version"])
        if sinfo.get("repo_meta") and not d["repo_meta"]:
            d["repo_meta"] = sinfo["repo_meta"]

    # Installed WD_BLACK Factory Toolchain tools (/Volumes/WD_BLACK/System/Tools)
    sys_tools = scan_wd_black_system_tools()
    for cid, tinfo in sys_tools.items():
        d = all_res[cid]
        if tinfo["project"] not in d["project_names"]:
            d["project_names"].add(tinfo["project"])
            d["projects"].append({
                "project": tinfo["project"],
                "path": tinfo["found_in"],
                "version": tinfo["version"],
                "dev_only": False,
                "found_in": tinfo["found_in"],
                "purpose": tinfo["purpose"],
                "notes": tinfo["notes"],
            })
            d["build_total_count"] += 1
            d["build_healthy_count"] += 1
        d["always_dev_dep"] = False
        d["total_imports"] += tinfo["depth"]
        d["versions"].add(tinfo["version"])
        if tinfo.get("repo_meta") and not d["repo_meta"]:
            d["repo_meta"] = tinfo["repo_meta"]

    print(f"\n📊 Discovered {len(all_res)} active non-library resources across {len(projects)} projects + plugins + WD_BLACK tools (project_lab links: {len(lab_tracked_by_repo)})")
    return dict(all_res), projects, dict(lab_tracked_by_repo)


def update_registry(all_res: dict, projects: list[dict], quick: bool = False, lab_tracked_by_repo: dict[str, list[dict]] | None = None):
    if not REGISTRY.exists():
        print("❌ Registry not found")
        return

    data = json.loads(REGISTRY.read_text())
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M")
    today_str = datetime.now().strftime("%Y-%m-%d")

    kept = []
    existing_by_id = {}
    removed_libraries = 0

    data.setdefault("scoring", {})["auto_weights"] = AUTO_WEIGHTS
    statuses = {p["name"]: p.get("status") for p in projects}
    for r in data.get("resources", []):
        # Drop ALL libraries and unwanted auto-discovered clutter!
        if r.get("type") not in ALLOWED_TYPES:
            removed_libraries += 1
            continue
        if "auto-discovered" in r.get("tags", []) and not r.get("curated") and r["id"] not in all_res and (
                r.get("verdict_source") not in ("manual","trial") and not r.get("applied_gates")):
            removed_libraries += 1
            continue
        if "auto-discovered" not in r.get("tags", []):
            r["curated"] = True

        if r["id"] in CURATED_FIXES:
            for k, v in CURATED_FIXES[r["id"]].items():
                r[k] = v

        if r["id"] in DEFAULT_ALTERNATIVES and not r.get("alternatives"):
            r["alternatives"] = DEFAULT_ALTERNATIVES[r["id"]]

        # Clean old auto-generated usage lines before refreshing
        r["resource_role"] = resource_role_for_type(r.get("type"))
        if r.get("leverage_tier_source") != "manual":
            r["leverage_tier"] = "baseline" if r["id"] in BASELINE_COMMODITY_IDS else "high_leverage"
            r["leverage_tier_source"] = "auto"
        r["usage"] = [
            u for u in r.get("usage", [])
            if not str(u.get("purpose", "")).startswith(("Auto-detected:", "Used in ", "Reference repo:", "Cloned repo:", ".gstack workspace", "Active Antigravity plugin", "Project-scoped skills (", "Installed WD_BLACK Factory Tool:", "Cloudflare ", "Monorepo pipeline", "Biome config", "Imported in "))
        ]
        if not quick and r["id"] not in all_res and r.get("verdict_source")=="auto" and r.get("verdict") in ("essential","effective"):
            r["prior_verdict"] = r["verdict"]
            r["verdict"] = "not_tested"
            r["evidence_status"] = "missing_current_usage"
        if not quick and r["id"] not in all_res and r.get("auto_experience"):
            r["auto_experience"] = {}
            recompute_resource_drift(r)
            r["combined_score"] = compute_combined_score(r)

        kept.append(r)
        existing_by_id[r["id"]] = r

    updated = 0
    added = 0

    for cid, sig in all_res.items():
        usage_spread = len(sig["projects"])
        removed_list = sorted(sig["removed_from"])
        if usage_spread == 0 and cid not in existing_by_id:
            continue

        # Determine resource type for scoring
        if cid in existing_by_id:
            rtype = existing_by_id[cid].get("type", "tool")
        elif cid in AUTO_SEED_META:
            rtype = AUTO_SEED_META[cid]["type"]
        elif sig.get("repo_meta"):
            rtype = sig["repo_meta"]["type"]
        else:
            rtype = "tool"

        prev_ae = (existing_by_id[cid].get("auto_experience") or {}) if cid in existing_by_id else {}
        total_imports = sig["total_imports"]
        max_age_days = sig["max_age_days"]
        total_fix_commits = sig["total_fix_commits"]
        if quick and prev_ae:
            if total_imports == 0 and prev_ae.get("total_imports"):
                total_imports = int(prev_ae["total_imports"])
            if max_age_days == 0 and prev_ae.get("max_age_days"):
                max_age_days = int(prev_ae["max_age_days"])
            if total_fix_commits == 0 and prev_ae.get("fix_commits"):
                total_fix_commits = int(prev_ae["fix_commits"])
            if not removed_list and prev_ae.get("removed_from"):
                removed_list = list(prev_ae["removed_from"])

        bug_density = round(total_fix_commits / max(usage_spread, 1), 2)
        health_rate = round(sig["build_healthy_count"] / max(sig["build_total_count"], 1), 2) if sig["build_total_count"] else 0.0

        project_versions = {
            p["project"]: str(p["version"])
            for p in sorted(sig["projects"], key=lambda x: x["project"])
            if p.get("project") and p.get("version")
        }
        auto_experience = {
            "usage_spread": usage_spread,
            "total_imports": total_imports,
            "max_age_days": max_age_days,
            "bug_density": bug_density,
            "fix_commits": total_fix_commits,
            "removed_from": removed_list,
            "build_health_rate": health_rate,
            "always_dev_dep": sig["always_dev_dep"],
            "projects_list": sorted(p["project"] for p in sig["projects"]),
            "versions_used": sorted(sig["versions"])[:12],
            "project_versions": project_versions,
            "active_projects": sorted(p["project"] for p in sig["projects"] if statuses.get(p["project"])=="active"),
        }
        exp_score, exp_breakdown = calc_experience_from_signals(cid, rtype, auto_experience)
        auto_experience["experience_score"] = exp_score
        auto_experience["score_breakdown"] = exp_breakdown
        auto_experience["scanned_at"] = now_str

        verdict = "not_tested"
        if removed_list and usage_spread == 0:
            verdict = "replaced"
        elif exp_score is not None:
            if rtype != "reference" and exp_score >= 7.8 and (usage_spread >= 2 or rtype == "agent-skill"):
                verdict = "essential"
            else:
                verdict = "effective" if exp_score >= 5.8 else ("partial" if exp_score >= 4.0 else "ineffective")

        if cid in existing_by_id:
            r = existing_by_id[cid]
            r["auto_experience"] = auto_experience
            r.pop("evidence_status",None)
            existing_projects = {u["project"] for u in r.get("usage", [])}
            for p in sig["projects"]:
                if p["project"] not in existing_projects:
                    r.setdefault("usage", []).append({
                        "project": p["project"],
                        "date": today_str,
                        "purpose": p["purpose"],
                        "outcome": "effective",
                        "notes": p["notes"],
                    })

            if r.get("verdict_source") not in ("manual", "trial"):
                r["verdict"] = verdict
                r["verdict_source"] = "auto"

            r["resource_role"] = resource_role_for_type(rtype)
            if r.get("leverage_tier_source") != "manual":
                r["leverage_tier"] = "baseline" if cid in BASELINE_COMMODITY_IDS else "high_leverage"
                r["leverage_tier_source"] = "auto"
            recompute_resource_drift(r)
            r["combined_score"] = compute_combined_score(r)
            updated += 1
        else:
            # Create brand-new focused non-library resource
            if cid in AUTO_SEED_META:
                m = AUTO_SEED_META[cid]
                name = m["name"]
                url = m["url"]
                author = m["author"]
                desc = m["description"]
                lang = m["language"]
                tags = list(m["tags"])
                install = m["install_method"]
                alts = list(m.get("alternatives", []))
                curated = True
            elif sig.get("repo_meta"):
                rm = sig["repo_meta"]
                name = f"{rm['owner']}/{rm['name']}"
                url = rm["url"]
                author = rm["owner"]
                if rtype == "tool" and "factory-toolchain" in auto_experience["projects_list"]:
                    desc = f"Auto-discovered WD_BLACK Factory Tool ({rm['rel_path']})"
                    tags = ["factory-toolchain", "wd-black-tool", "auto-discovered"]
                    install = rm["rel_path"]
                elif rtype == "agent-skill":
                    desc = f"Auto-discovered AI Agent Skill plugin ({rm['owner']}/{rm['name']})"
                    tags = ["agent-skills", "installed", "auto-discovered"]
                    install = rm["rel_path"]
                else:
                    desc = f"Reference GitHub repo used in {', '.join(auto_experience['projects_list'])}"
                    tags = ["github-ref", "auto-discovered"]
                    install = f"git clone {rm['url']}"
                lang = ""
                alts = DEFAULT_ALTERNATIVES.get(cid, [])
                curated = True
            else:
                continue

            new_r = {
                "id": cid,
                "type": rtype,
                "resource_role": resource_role_for_type(rtype),
                "leverage_tier": "baseline" if cid in BASELINE_COMMODITY_IDS else "high_leverage",
                "leverage_tier_source": "auto",
                "source": "github",
                "url": url,
                "name": name,
                "author": author,
                "description": desc,
                "stars": 0,
                "language": lang,
                "tags": tags,
                "added_date": today_str,
                "last_checked": today_str,
                "install_method": install,
                "usage": [{
                    "project": p["project"],
                    "date": today_str,
                    "purpose": p["purpose"],
                    "outcome": "effective",
                    "notes": p["notes"],
                } for p in sig["projects"]],
                "recommended_for": [],
                "verdict": verdict,
                "verdict_source": "auto",
                "alternatives": alts,
                "lessons": "",
                "curated": curated,
                "auto_metrics": {"fetched_at": None, "data": {}, "auto_score": None, "score_breakdown": {}},
                "experience": {},
                "auto_experience": auto_experience,
                "combined_score": None,
            }
            new_r["combined_score"] = compute_combined_score(new_r)
            kept.append(new_r)
            existing_by_id[cid] = new_r
            added += 1

    lab_map = lab_tracked_by_repo or {}
    for r in kept:
        owner_repo = parse_github_remote(str(r.get("url") or ""))
        rkey = f"{owner_repo[0].lower()}/{owner_repo[1].lower()}" if (owner_repo[0] and owner_repo[1]) else ""
        if rkey and rkey in lab_map:
            r["lab_tracked"] = lab_map[rkey]
        else:
            r.pop("lab_tracked", None)

    data["resources"] = kept
    data["last_scan"] = {
        "date": now_str,
        "projects_scanned": len(projects),
        "project_names": [p["name"] for p in projects],
        "deps_found": len(all_res),
        "updated": updated,
        "added": added,
        "pruned_libraries": removed_libraries,
        "lab_tracked_repos": len(lab_map),
        "mode": "quick" if quick else "full",
    }
    data["last_updated"] = today_str
    tmp_reg = REGISTRY.with_name(f".{REGISTRY.name}.tmp.{os.getpid()}")
    try:
        tmp_reg.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp_reg, REGISTRY)
    finally:
        if tmp_reg.exists():
            try:
                tmp_reg.unlink()
            except OSError:
                pass

    by_type = Counter(r["type"] for r in kept)
    print(f"\n✅ Focused Registry updated (libraries excluded!):")
    print(f"   Removed libraries/noise : {removed_libraries}")
    print(f"   Updated                 : {updated}")
    print(f"   Added (skills/refs/etc) : {added}")
    print(f"   Total high-signal items : {len(kept)}  {dict(by_type)}")


def main():
    quick = "--quick" in sys.argv
    print("🏭 Resource Auto-Tracker v3 (Non-Library Focused)")
    print(f"   Mode    : {'Quick' if quick else 'Full (manifests + imports + git + cloned repos + plugins)'}")
    print(f"   Registry: {REGISTRY}\n")

    all_res, projects, lab_tracked_by_repo = scan_all(quick=quick)
    update_registry(all_res, projects, quick=quick, lab_tracked_by_repo=lab_tracked_by_repo)


if __name__ == "__main__":
    main()
