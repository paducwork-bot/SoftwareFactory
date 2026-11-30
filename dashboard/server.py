#!/usr/bin/env python3
"""
Software Factory Dashboard — API Server v2
==========================================
Zero-dependency multi-threaded Python server powering the Software Factory Web Dashboard.
Includes a background read-only Auto-Watcher that detects dependency/git changes across
all canonical projects and automatically re-evaluates resources.

Run:  python3 dashboard/server.py
Open: http://localhost:3456
"""

import json
import os
import re
import shutil
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

SF_ROOT = Path(os.environ.get("SF_ROOT") or Path(__file__).resolve().parent.parent)
WD_BLACK_ROOT = Path(os.environ.get("SF_STORAGE_VOLUME", "/Volumes/WD_BLACK"))
WD_BLACK_SYSTEM = WD_BLACK_ROOT / "System"
HOME_DIR = Path.home()
REGISTRY_PATH = SF_ROOT / "shared/resource-registry/registry.json"
STORAGE_HISTORY_PATH = SF_ROOT / "dashboard/data/storage-history.json"
PORT = 3456
BIND_HOST = os.environ.get("SF_DASHBOARD_BIND", "127.0.0.1")
MAX_POST_BYTES = 256 * 1024

# Concurrency guard for registry mutations / scans / enrichments
REGISTRY_LOCK = threading.Lock()
STORAGE_LOCK = threading.Lock()
STORAGE_CACHE = {"data": None, "fetched_at": 0.0}
STORAGE_CACHE_TTL = 300  # seconds

GUARDED_SYMLINK_PATHS = [
    ("Playwright Browsers", str(HOME_DIR / "Library/Caches/ms-playwright"), "browser"),
    ("pnpm Home & Store", str(HOME_DIR / "Library/pnpm"), "pkg"),
    ("pnpm Metadata Cache", str(HOME_DIR / "Library/Caches/pnpm"), "cache"),
    ("npm Cache (~/.npm)", str(HOME_DIR / ".npm"), "cache"),
    ("Bun Install (~/.bun)", str(HOME_DIR / ".bun"), "pkg"),
    ("Bun Cache", str(HOME_DIR / "Library/Caches/bun"), "cache"),
    ("HuggingFace Models", str(HOME_DIR / ".cache/huggingface"), "ai"),
    ("Expo Cache (~/.expo)", str(HOME_DIR / ".expo"), "cache"),
    ("CloakBrowser Runtime", str(HOME_DIR / ".cloakbrowser"), "browser"),
    ("node-gyp Headers", str(HOME_DIR / "Library/Caches/node-gyp"), "cache"),
    ("TypeScript Cache", str(HOME_DIR / "Library/Caches/typescript"), "cache"),
    ("VS Code Data", str(HOME_DIR / "Library/Application Support/Code"), "ide"),
    ("VS Code Extensions", str(HOME_DIR / ".vscode/extensions"), "ide"),
    ("VS Code Server", str(HOME_DIR / ".vscode-server"), "ide"),
    ("gstack", str(HOME_DIR / ".gstack"), "tool"),
    ("Codex Sessions", str(HOME_DIR / ".codex/sessions"), "app"),
    ("Downloads Folder", str(HOME_DIR / "Downloads"), "user"),
]

WATCHER_STATE = {
    "running": False,
    "interval_seconds": 60,
    "last_check": None,
    "last_auto_scan": None,
    "auto_scans_count": 0,
    "scanning_now": False,
    "enriching_now": False,
    "last_error": None,
}

# Pre-defined comparison groups for 1-click head-to-head views in Dashboard
COMPARE_PRESETS = [
    {
        "id": "agent-skills",
        "label": "🤖 Agent Skills",
        "ids": [
            "addyosmani-agent-skills",
            "cloudflare-skills",
            "anthropics-skills",
            "mattpocock-skills",
            "leonxlnx-taste-skill",
            "sickn33-agentic-awesome-skills",
        ],
    },
    {
        "id": "browser-automation",
        "label": "🌐 Browser Automation",
        "ids": ["playwright", "cloakbrowser", "patchright"],
    },
    {
        "id": "frameworks",
        "label": "🏗️ Frameworks",
        "ids": ["plasmo-framework", "nextjs", "hono-framework", "fastapi", "expo"],
    },
    {
        "id": "devtools",
        "label": "🔧 Dev & Workflow Tools",
        "ids": ["gstack", "dyad", "wrangler", "turborepo", "biomejs", "vitest"],
    },
    {
        "id": "services",
        "label": "☁️ Cloud Services",
        "ids": ["cloudflare-d1", "supabase"],
    },
    {
        "id": "ref-translation",
        "label": "📖 Translation / Dict Refs",
        "ids": ["ref-kiss-translator", "ref-ext-saladict", "ref-easysubs", "ref-ecdict"],
    },
    {
        "id": "ref-video",
        "label": "📖 Video Download Refs",
        "ids": ["ref-douyin-tiktok-download-api", "ref-youtube-dl"],
    },
]


# ── Helpers ────────────────────────────────────────────────

_DISK_SIZE_CACHE = {}  # path -> (timestamp, size_str)

def _refresh_disk_size_bg(key: str):
    try:
        result = subprocess.run(["du", "-sh", key], capture_output=True, text=True, timeout=60)
        if result.stdout:
            _DISK_SIZE_CACHE[key] = (time.time(), result.stdout.split()[0])
    except Exception:
        pass


def disk_size(path: Path, async_if_slow: bool = False) -> str:
    key = str(path)
    now = time.time()
    cached = _DISK_SIZE_CACHE.get(key)
    if cached and (now - cached[0]) < 300:
        return cached[1]
    if async_if_slow:
        threading.Thread(target=_refresh_disk_size_bg, args=(key,), daemon=True).start()
        return cached[1] if cached else "~61G (updating)"
    try:
        result = subprocess.run(
            ["du", "-sh", key], capture_output=True, text=True, timeout=5
        )
        val = result.stdout.split()[0] if result.stdout else "?"
        _DISK_SIZE_CACHE[key] = (now, val)
        return val
    except Exception:
        threading.Thread(target=_refresh_disk_size_bg, args=(key,), daemon=True).start()
        return cached[1] if cached else "…"


def last_modified(path: Path) -> str:
    try:
        ts = path.stat().st_mtime
        return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M")
    except Exception:
        return "?"


def resolve_link(path: Path) -> Path:
    try:
        return path.resolve()
    except Exception:
        return path


def parse_factory_projects_meta() -> dict:
    """Parse project category/tech/description from factory.yaml without pyyaml."""
    fy = SF_ROOT / "factory.yaml"
    meta = {}
    if not fy.exists():
        return meta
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
            meta[cur] = {"tech": [], "category": "other", "description": "", "status": ""}
            continue
        if cur:
            m_cat = re.match(r"^\s+category:\s*(.+)", line)
            if m_cat:
                meta[cur]["category"] = m_cat.group(1).strip().strip('"\'')
            m_st = re.match(r"^\s+status:\s*(.+)", line)
            if m_st:
                meta[cur]["status"] = m_st.group(1).strip().strip('"\'')
            m_desc = re.match(r"^\s+description:\s*(.+)", line)
            if m_desc:
                meta[cur]["description"] = m_desc.group(1).strip().strip('"\'')
            m_tech = re.match(r"^\s+tech:\s*\[([^\]]*)\]", line)
            if m_tech:
                items = [t.strip().strip('"\'') for t in m_tech.group(1).split(",") if t.strip()]
                meta[cur]["tech"] = items
    return meta


def load_registry_data() -> dict:
    if not REGISTRY_PATH.exists():
        return {"resources": [], "trials": []}
    return json.loads(REGISTRY_PATH.read_text())


def compute_combined_score(r: dict):
    """Consistent 2-layer combined score: Auto Metrics (40%) + Experience (60%)."""
    auto_score = r.get("auto_metrics", {}).get("auto_score")
    ae_score = r.get("auto_experience", {}).get("experience_score")
    man_score = r.get("experience", {}).get("experience_score")

    if man_score is not None and ae_score is not None:
        exp_layer = round(man_score * 0.55 + ae_score * 0.45, 1)
    elif man_score is not None:
        exp_layer = man_score
    elif ae_score is not None:
        exp_layer = ae_score
    else:
        exp_layer = None

    if auto_score is not None and exp_layer is not None:
        return round(auto_score * 0.4 + exp_layer * 0.6, 1)
    if exp_layer is not None:
        return round(exp_layer, 1)
    return None


def _get_display_score(r: dict) -> float:
    cs = r.get("combined_score")
    if cs is not None:
        return float(cs)
    ae = r.get("auto_experience") or {}
    if ae.get("experience_score") is not None:
        return float(ae["experience_score"])
    am = r.get("auto_metrics") or {}
    if am.get("auto_score") is not None:
        return float(am["auto_score"])
    return 0.0


def _is_significant(r: dict) -> bool:
    """Significant = hand-curated OR used in >= 2 canonical projects OR manually evaluated."""
    if r.get("curated"):
        return True
    ae = r.get("auto_experience") or {}
    if ae.get("usage_spread", 0) >= 2:
        return True
    if r.get("experience", {}).get("experience_score") is not None:
        return True
    if "auto-discovered" not in r.get("tags", []):
        return True
    return False


# ── Background Auto-Watcher (Read-Only) ────────────────────

def _compute_projects_fingerprint() -> str:
    """Fast read-only fingerprint of project manifests & git HEADs (~20ms)."""
    sig_parts = []
    seen = set()
    for base in [SF_ROOT / "projects", SF_ROOT / "archive"]:
        if not base.exists():
            continue
        candidates = []
        for sub in base.iterdir():
            if sub.is_dir() and not sub.name.startswith("."):
                candidates.extend(sub.iterdir())
        for d in sorted(candidates):
            if not (d.is_dir() or d.is_symlink()):
                continue
            real = resolve_link(d)
            rkey = str(real)
            if rkey in seen or not real.is_dir():
                continue
            seen.add(rkey)
            for rel in (
                "package.json", "app/package.json", "requirements.txt", "pyproject.toml",
                "wrangler.toml", "turbo.json", "biome.json", ".git/HEAD", ".git/index",
                "app/.git/HEAD", ".gstack",
            ):
                p = real / rel
                try:
                    if p.exists():
                        st = p.stat()
                        sig_parts.append(f"{rkey}/{rel}:{int(st.st_mtime)}")
                except Exception:
                    pass
    return "|".join(sorted(sig_parts))


def _auto_watcher_loop():
    WATCHER_STATE["running"] = True
    last_fp = None
    while True:
        try:
            WATCHER_STATE["last_check"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            fp = _compute_projects_fingerprint()
            if last_fp is not None and fp != last_fp:
                # Project manifest or git commit changed -> auto re-scan!
                print("  🔄 [Auto-Watcher] Detected project changes, running automatic resource scan...")
                res = api_rescan(mode="full")
                if res.get("ok"):
                    WATCHER_STATE["last_auto_scan"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                    WATCHER_STATE["auto_scans_count"] += 1
                    WATCHER_STATE["last_error"] = None
                else:
                    WATCHER_STATE["last_error"] = res.get("error")
            last_fp = fp
        except Exception as e:
            WATCHER_STATE["last_error"] = str(e)
        time.sleep(WATCHER_STATE["interval_seconds"])


def start_auto_watcher():
    threading.Thread(target=_refresh_disk_size_bg, args=(str(SF_ROOT),), daemon=True).start()
    t = threading.Thread(target=_auto_watcher_loop, daemon=True, name="ResourceAutoWatcher")
    t.start()


# ── API Functions ──────────────────────────────────────────

def api_projects():
    projects = []
    fmeta = parse_factory_projects_meta()

    # Map project -> top detected resources from registry for richer tech tags
    reg = load_registry_data()
    proj_detected_tech = {}
    for r in reg.get("resources", []):
        ae = r.get("auto_experience") or {}
        for pname in ae.get("projects_list", []):
            proj_detected_tech.setdefault(pname, []).append(r["id"])

    def build_entry(name, d, default_status, category_hint=""):
        real = resolve_link(d)
        has_pos = (real / "project-os").is_dir()
        has_git = (real / ".git").exists() or (real / "app" / ".git").exists()
        has_tests = False
        if real.exists():
            for test_dir in ("tests", "test", "__tests__", "app/tests"):
                if (real / test_dir).is_dir():
                    has_tests = True
                    break
        context_file = real / "project-os" / "context.md"
        fm = fmeta.get(name, {})
        description = fm.get("description", "")
        status = fm.get("status") or default_status
        if context_file.exists():
            for line in context_file.read_text(errors="ignore").splitlines():
                if not description and "one-liner" in line.lower():
                    val = line.split(":", 1)[-1].strip()
                    if val and not val.startswith("["):
                        description = val

        tech = list(fm.get("tech", []))
        for t in proj_detected_tech.get(name, []):
            if t in (
                "nextjs", "react", "typescript", "tailwindcss", "plasmo-framework",
                "hono-framework", "fastapi", "playwright", "cloakbrowser", "vitest",
                "wrangler", "cloudflare-d1", "zod", "radix-ui", "supabase", "expo",
                "better-auth", "turborepo", "biomejs", "pg", "vite", "drizzle-orm",
            ) and t not in tech:
                tech.append(t)

        return {
            "name": name,
            "status": status,
            "category": fm.get("category") or category_hint or "other",
            "path": str(real),
            "size": disk_size(real),
            "has_project_os": has_pos,
            "has_git": has_git,
            "has_tests": has_tests,
            "last_modified": last_modified(real),
            "description": description,
            "tech": tech[:12],
        }

    # Scan projects/<category>/<name> (canonical real directories; active/paused from factory.yaml)
    projects_dir = SF_ROOT / "projects"
    if projects_dir.exists():
        for cat_dir in sorted(projects_dir.iterdir()):
            if not cat_dir.is_dir() or cat_dir.name.startswith("."):
                continue
            for d in sorted(cat_dir.iterdir()):
                if not d.is_dir() or d.name.startswith("."):
                    continue
                if any(p["name"] == d.name for p in projects):
                    continue
                projects.append(build_entry(d.name, d, "paused", cat_dir.name))

    # Scan archive/<quarter>/<name>
    archive_dir = SF_ROOT / "archive"
    if archive_dir.exists():
        for quarter in sorted(archive_dir.iterdir()):
            if not quarter.is_dir() or quarter.name.startswith("."):
                continue
            for d in sorted(quarter.iterdir()):
                if not d.is_dir() or d.name.startswith("."):
                    continue
                if any(p["name"] == d.name for p in projects):
                    continue
                entry = build_entry(d.name, d, "archived", "archive")
                entry["status"] = "archived"
                entry["quarter"] = quarter.name
                projects.append(entry)

    order = {"active": 0, "paused": 1, "archived": 2}
    projects.sort(key=lambda p: (order.get(p["status"], 9), p["name"]))
    return projects


def api_health():
    checks = []

    def check(name, condition):
        checks.append({"name": name, "pass": condition})

    check("factory.yaml exists", (SF_ROOT / "factory.yaml").exists())
    check("shared/chrome-profiles exists", (SF_ROOT / "shared/chrome-profiles").is_dir())
    check("shared/agent-config exists", (SF_ROOT / "shared/agent-config").is_dir())
    check("dashboard exists", (SF_ROOT / "dashboard/index.html").exists())
    check("standards complete", len(list((SF_ROOT / "standards").glob("*.md"))) >= 5)
    check(
        "knowledge-base populated",
        len(list((SF_ROOT / "knowledge-base/lessons-learned").glob("*.md"))) > 0,
    )
    check("resource auto-watcher active", WATCHER_STATE["running"])

    sandbox = SF_ROOT / "sandbox"
    expired = []
    if sandbox.exists():
        for d in sandbox.iterdir():
            if d.is_dir() and (time.time() - d.stat().st_mtime) > 30 * 86400:
                expired.append(d.name)
    check("no expired sandbox items", len(expired) == 0)

    active_missing_pos = []
    active_missing_feature_map = []
    fmeta = parse_factory_projects_meta()
    projects_dir = SF_ROOT / "projects"
    if projects_dir.exists():
        for cat_dir in sorted(projects_dir.iterdir()):
            if not cat_dir.is_dir() or cat_dir.name.startswith("."):
                continue
            for d in sorted(cat_dir.iterdir()):
                if not d.is_dir() or d.name.startswith("."):
                    continue
                if fmeta.get(d.name, {}).get("status") == "active":
                    if not (d / "project-os").is_dir():
                        active_missing_pos.append(d.name)
                    if not (d / "project-os" / "verification" / "feature-index.json").is_file() or not (
                        d / "project-os" / "verification" / "README.md"
                    ).is_file():
                        active_missing_feature_map.append(d.name)
    check("all active projects have project-os", len(active_missing_pos) == 0)
    check("all active projects have feature map", len(active_missing_feature_map) == 0)

    # Storage guard checks
    storage_summary = api_storage_summary()
    vols = storage_summary.get("volumes", {})
    guard_sum = storage_summary.get("guard", {}).get("summary", {})
    check("WD_BLACK mounted (/Volumes/WD_BLACK)", bool(vols.get("wd_black", {}).get("mounted")))
    check("Internal SSD free >= 20 GiB", (vols.get("internal", {}).get("avail_gb") or 0) >= 20)
    check("Zero dev storage leaks on internal SSD", guard_sum.get("leaks_count", 0) == 0)

    backup_env = os.environ.get("SF_BACKUP_STATE")
    backup_state = Path(backup_env) if backup_env else (
        next(iter(sorted(SF_ROOT.glob("Backups/*/application/last-success.json"))), None)
        if (SF_ROOT / "Backups").exists()
        else None
    )
    backup_ok = False
    if backup_state and backup_state.exists():
        try:
            backup = json.loads(backup_state.read_text())
            backup_ok = bool(backup.get("offhostReplicated")) and bool(backup.get("offhostVerifiedAt"))
        except (OSError, json.JSONDecodeError):
            backup_ok = False
    check("Latest database backup replicated off-host", backup_ok)

    # Fast pruned .env count (never enters node_modules)
    env_count = 0
    proj_root = SF_ROOT / "projects"
    if proj_root.exists():
        for dp, dnames, fnames in os.walk(proj_root):
            dnames[:] = [x for x in dnames if x not in ("node_modules", ".venv", "venv", ".git", ".next", "dist")]
            if ".env" in fnames:
                env_count += 1

    return {
        "checks": checks,
        "passed": sum(1 for c in checks if c["pass"]),
        "total": len(checks),
        "disk_total": disk_size(SF_ROOT, async_if_slow=True),
        "env_files": env_count,
        "expired_sandbox": expired,
        "active_missing_pos": active_missing_pos,
        "active_missing_feature_map": active_missing_feature_map,
    }


def api_knowledge():
    kb = SF_ROOT / "knowledge-base"
    result = {"lessons": [], "patterns": [], "tech_radar": [], "postmortems": []}

    for category, folder in [
        ("lessons", "lessons-learned"),
        ("patterns", "patterns"),
        ("tech_radar", "tech-radar"),
        ("postmortems", "postmortems"),
    ]:
        folder_path = kb / folder
        if not folder_path.exists():
            continue
        for f in sorted(folder_path.glob("*.md")):
            content = f.read_text(errors="ignore")
            title = f.stem
            for line in content.splitlines():
                if line.startswith("# "):
                    title = line[2:].strip()
                    break
            result[category].append({
                "file": f.name,
                "title": title,
                "path": str(f),
                "size": len(content),
                "preview": content[:500],
            })

    return result


def api_chrome_profiles():
    profiles = []
    profiles_dir = SF_ROOT / "shared/chrome-profiles"
    if not profiles_dir.exists():
        return profiles
    for d in sorted(profiles_dir.iterdir()):
        if not d.is_dir():
            continue
        file_count = sum(len(fs) for _, _, fs in os.walk(d))
        profiles.append({
            "name": d.name,
            "size": disk_size(d),
            "files": file_count,
        })
    return profiles


def api_releases():
    releases_dir = SF_ROOT / "releases"
    result = {}
    if not releases_dir.exists():
        return result
    for project_dir in sorted(releases_dir.iterdir()):
        if not project_dir.is_dir():
            continue
        manifest = project_dir / "manifest.json"
        if manifest.exists():
            try:
                result[project_dir.name] = json.loads(manifest.read_text())
            except Exception:
                result[project_dir.name] = {"error": "invalid manifest"}
    return result


def api_standards():
    standards_dir = SF_ROOT / "standards"
    result = []
    if not standards_dir.exists():
        return result
    for f in sorted(standards_dir.glob("*.md")):
        content = f.read_text(errors="ignore")
        title = f.stem.replace("-", " ").title()
        for line in content.splitlines():
            if line.startswith("# "):
                title = line[2:].strip()
                break
        result.append({
            "file": f.name,
            "title": title,
            "path": str(f),
            "preview": content[:300],
        })
    return result


def api_new_project(data: dict):
    name = data.get("name", "").strip()
    category = data.get("category", "tools")
    template = data.get("template", "")

    if not name:
        return {"ok": False, "error": "Project name is required"}
    if not all(c.isalnum() or c == "-" for c in name):
        return {"ok": False, "error": "Name must be kebab-case (letters, numbers, hyphens)"}

    project_dir = SF_ROOT / "projects" / category / name
    if project_dir.exists():
        return {"ok": False, "error": f"Project already exists: {project_dir}"}

    project_dir.mkdir(parents=True, exist_ok=True)
    if template:
        tpl_dir = SF_ROOT / "shared/templates" / template
        if tpl_dir.exists():
            shutil.copytree(tpl_dir, project_dir, dirs_exist_ok=True)

    pos_dir = project_dir / "project-os"
    pos_dir.mkdir(exist_ok=True)
    for sub in ["decisions", "specs/active", "specs/planned"]:
        (pos_dir / sub).mkdir(parents=True, exist_ok=True)
    base = SF_ROOT / "shared/agent-config/base-project-os"
    if base.exists():
        for f in base.glob("*.md"):
            content = f.read_text()
            if f.name == "context.md":
                content = content.replace("[Project Name]", name)
                content = content.replace("[learning | automation | ai | tools | products]", category)
            (pos_dir / f.name).write_text(content)

    readme = project_dir / "README.md"
    if not readme.exists():
        readme.write_text(f"# {name}\n\n> [Description]\n\n## Quick Start\n\n```bash\ncd {project_dir}\n```\n")

    gitignore = project_dir / ".gitignore"
    if not gitignore.exists():
        gitignore.write_text(
            "node_modules/\n.env\n.env.local\n.dev.vars\n*.pyc\n__pycache__/\n.venv/\ndist/\nbuild/\n.next/\n.turbo/\n.chrome-profile\n"
        )

    return {"ok": True, "path": str(project_dir), "name": name, "category": category}


def api_resources(params: dict = None):
    data = load_registry_data()
    all_resources = data.get("resources", [])

    significant_only = True
    sort_by = "score"
    search = ""
    rtype = verdict = tag = scored = ""

    if params:
        rtype = params.get("type", [""])[0]
        verdict = params.get("verdict", [""])[0]
        tag = params.get("tag", [""])[0]
        scored = params.get("scored", [""])[0]
        sig = params.get("significant", ["significant"])[0]
        search = params.get("q", [""])[0].lower().strip()
        sort_by = params.get("sort", ["score"])[0]
        significant_only = sig != "all"

    # Base pool matching significant toggle (used for accurate filter pill counts!)
    base_pool = [r for r in all_resources if _is_significant(r)] if significant_only else list(all_resources)

    if search:
        base_pool = [
            r for r in base_pool
            if search in r.get("name", "").lower()
            or search in r.get("id", "").lower()
            or search in r.get("description", "").lower()
            or any(search in t.lower() for t in r.get("tags", []))
            or any(search in p.lower() for p in r.get("auto_experience", {}).get("projects_list", []))
        ]

    # Pill counts match the base_pool (respecting Significant toggle + search!)
    view_types = {}
    view_verdicts = {}
    for r in base_pool:
        t = r.get("type", "other")
        view_types[t] = view_types.get(t, 0) + 1
        v = r.get("verdict", "not_tested")
        view_verdicts[v] = view_verdicts.get(v, 0) + 1

    # Apply secondary filters
    resources = list(base_pool)
    if rtype:
        resources = [r for r in resources if r.get("type") == rtype]
    if verdict:
        resources = [r for r in resources if r.get("verdict") == verdict]
    if tag:
        resources = [r for r in resources if tag in r.get("tags", [])]
    if scored == "auto":
        resources = [r for r in resources if r.get("auto_metrics", {}).get("auto_score") is not None]
    elif scored == "experience":
        resources = [r for r in resources if r.get("auto_experience", {}).get("experience_score") is not None]
    elif scored == "both":
        resources = [
            r for r in resources
            if r.get("auto_metrics", {}).get("auto_score") is not None
            and r.get("auto_experience", {}).get("experience_score") is not None
        ]

    # Global stats across all resources
    has_auto = sum(1 for r in all_resources if r.get("auto_metrics", {}).get("auto_score") is not None)
    has_auto_exp = sum(1 for r in all_resources if r.get("auto_experience", {}).get("experience_score") is not None)
    has_manual_exp = sum(1 for r in all_resources if r.get("experience", {}).get("experience_score") is not None)
    significant_count = sum(1 for r in all_resources if _is_significant(r))

    # Sorting
    if sort_by == "auto_exp":
        resources.sort(key=lambda r: -(r.get("auto_experience", {}).get("experience_score") or 0))
    elif sort_by == "auto":
        resources.sort(key=lambda r: -(r.get("auto_metrics", {}).get("auto_score") or 0))
    elif sort_by == "spread":
        resources.sort(key=lambda r: -(r.get("auto_experience", {}).get("usage_spread") or 0))
    elif sort_by == "imports":
        resources.sort(key=lambda r: -(r.get("auto_experience", {}).get("total_imports") or 0))
    elif sort_by == "stars":
        resources.sort(key=lambda r: -(r.get("auto_metrics", {}).get("data", {}).get("stars") or r.get("stars") or 0))
    elif sort_by == "name":
        resources.sort(key=lambda r: r.get("name", "").lower())
    else:
        # Default: Battle-tested (has experience/combined) first, then score, spread, stars
        resources.sort(
            key=lambda r: (
                0 if (r.get("combined_score") is not None or r.get("auto_experience", {}).get("experience_score") is not None) else 1,
                -_get_display_score(r),
                -(r.get("auto_experience", {}).get("usage_spread") or 0),
                -(r.get("auto_metrics", {}).get("data", {}).get("stars") or 0),
            )
        )

    # Filter presets to IDs that actually exist in registry
    existing_ids = {r["id"] for r in all_resources}
    presets = [
        {**p, "ids": [i for i in p["ids"] if i in existing_ids]}
        for p in COMPARE_PRESETS
    ]
    presets = [p for p in presets if len(p["ids"]) >= 2]

    return {
        "resources": resources,
        "meta": {
            "total": len(all_resources),
            "significant_count": significant_count,
            "filtered": len(resources),
            "types": view_types,
            "verdicts": view_verdicts,
            "has_auto_score": has_auto,
            "has_auto_experience": has_auto_exp,
            "has_experience_score": has_manual_exp,
            "last_enriched": data.get("last_enriched"),
            "last_scan": data.get("last_scan"),
            "watcher": dict(WATCHER_STATE),
        },
        "presets": presets,
        "trials": data.get("trials", []),
    }


def api_resource_add(body: dict):
    url = body.get("url", "").strip()
    name = body.get("name", "").strip()
    rtype = body.get("type", "tool")
    auto_enrich = body.get("auto_enrich", True)

    if not url or not name:
        return {"ok": False, "error": "url and name are required"}

    rid = body.get("id", "").strip()
    if not rid:
        rid = re.sub(r"[^a-z0-9-]+", "-", name.lower()).strip("-")[:40]

    with REGISTRY_LOCK:
        data = load_registry_data()
        if any(r["id"] == rid for r in data.get("resources", [])):
            return {"ok": False, "error": f"Resource '{rid}' already exists"}

        source = "github" if "github.com" in url else ("npm" if "npmjs.com" in url else ("pypi" if "pypi.org" in url else body.get("source", "other")))
        resource = {
            "id": rid,
            "type": rtype,
            "source": source,
            "url": url,
            "name": name,
            "author": body.get("author", ""),
            "description": body.get("description", ""),
            "stars": 0,
            "language": body.get("language", ""),
            "tags": body.get("tags", []),
            "added_date": datetime.now().strftime("%Y-%m-%d"),
            "last_checked": datetime.now().strftime("%Y-%m-%d"),
            "install_method": body.get("install_method", ""),
            "usage": [],
            "recommended_for": body.get("recommended_for", []),
            "verdict": "not_tested",
            "verdict_source": "auto",
            "alternatives": body.get("alternatives", []),
            "lessons": "",
            "curated": True,
            "auto_metrics": {"fetched_at": None, "data": {}, "auto_score": None, "score_breakdown": {}},
            "experience": {},
            "auto_experience": {},
            "combined_score": None,
        }
        data["resources"].append(resource)
        data["last_updated"] = datetime.now().strftime("%Y-%m-%d")
        REGISTRY_PATH.write_text(json.dumps(data, ensure_ascii=False, indent=2))

    # Immediately enrich if requested!
    if auto_enrich:
        api_enrich(resource_id=rid)
        data = load_registry_data()
        resource = next((r for r in data.get("resources", []) if r["id"] == rid), resource)

    return {"ok": True, "resource": resource}


def api_resource_rate(body: dict):
    """Update manual evidence-based experience rating (supplements auto-experience)."""
    rid = body.get("id", "").strip()
    if not rid:
        return {"ok": False, "error": "Resource id is required"}

    with REGISTRY_LOCK:
        data = load_registry_data()
        resource = next((r for r in data.get("resources", []) if r["id"] == rid), None)
        if not resource:
            return {"ok": False, "error": f"Resource '{rid}' not found"}

        exp = body.get("experience", {})
        if exp:
            resource["experience"] = {
                "setup_time_minutes": exp.get("setup_time_minutes"),
                "integration_loc": exp.get("integration_loc"),
                "bugs_hit": exp.get("bugs_hit"),
                "docs_lookup_ratio": exp.get("docs_lookup_ratio"),
                "would_use_again": exp.get("would_use_again"),
                "evidence_notes": exp.get("evidence_notes", ""),
                "evaluated_date": datetime.now().strftime("%Y-%m-%d"),
                "experience_score": None,
            }
            scores = []
            st = exp.get("setup_time_minutes")
            if st is not None:
                scores.append(10 if st <= 5 else 8 if st <= 15 else 6 if st <= 30 else 4 if st <= 60 else 2)
            loc = exp.get("integration_loc")
            if loc is not None:
                scores.append(10 if loc <= 10 else 8 if loc <= 50 else 6 if loc <= 100 else 4 if loc <= 300 else 2)
            bugs = exp.get("bugs_hit")
            if bugs is not None:
                scores.append(10 if bugs == 0 else 7 if bugs <= 2 else 4 if bugs <= 5 else 2)
            dlr = exp.get("docs_lookup_ratio")
            if dlr is not None:
                scores.append(10 if dlr <= 0.1 else 7 if dlr <= 0.3 else 5 if dlr <= 0.5 else 3)
            wua = exp.get("would_use_again")
            if wua is not None:
                scores.append(10 if wua else 2)

            if scores:
                resource["experience"]["experience_score"] = round(sum(scores) / len(scores), 1)

            resource["combined_score"] = compute_combined_score(resource)

        if "verdict" in body and body["verdict"]:
            resource["verdict"] = body["verdict"]
            resource["verdict_source"] = "manual"
        if "lessons" in body:
            resource["lessons"] = body["lessons"]
        if "usage" in body:
            resource.setdefault("usage", []).append(body["usage"])

        data["last_updated"] = datetime.now().strftime("%Y-%m-%d")
        REGISTRY_PATH.write_text(json.dumps(data, ensure_ascii=False, indent=2))
        return {"ok": True, "resource": resource}


def api_resource_trial(body: dict):
    """Record a head-to-head trial following the Trial Protocol."""
    with REGISTRY_LOCK:
        data = load_registry_data()
        trial = {
            "id": f"trial-{datetime.now().strftime('%Y%m%d-%H%M%S')}",
            "date": datetime.now().strftime("%Y-%m-%d"),
            "task": body.get("task", ""),
            "contenders": body.get("contenders", []),
            "winner_id": body.get("winner_id"),
            "notes": body.get("notes", ""),
        }
        data.setdefault("trials", []).append(trial)

        if trial["winner_id"]:
            winner_name = next(
                (r["name"] for r in data["resources"] if r["id"] == trial["winner_id"]),
                trial["winner_id"],
            )
            for r in data["resources"]:
                if r["id"] == trial["winner_id"]:
                    r["verdict"] = "essential"
                    r["verdict_source"] = "trial"
            for c in trial["contenders"]:
                cid = c.get("id")
                if cid and cid != trial["winner_id"]:
                    for r in data["resources"]:
                        if r["id"] == cid:
                            r["verdict"] = "replaced"
                            r["verdict_source"] = "trial"
                            r["replaced_by"] = trial["winner_id"]
                            if not r.get("lessons"):
                                r["lessons"] = f"Replaced by {winner_name} after trial: {trial['task']}"

        data["last_updated"] = datetime.now().strftime("%Y-%m-%d")
        REGISTRY_PATH.write_text(json.dumps(data, ensure_ascii=False, indent=2))
        return {"ok": True, "trial": trial}


def api_resource_compare(params: dict):
    data = load_registry_data()
    ids = [i.strip() for i in params.get("ids", [""])[0].split(",") if i.strip()]
    id_order = {i: idx for idx, i in enumerate(ids)}
    resources = [r for r in data.get("resources", []) if r["id"] in id_order]
    resources.sort(key=lambda r: id_order[r["id"]])
    trials = [
        t for t in data.get("trials", [])
        if any(c.get("id") in id_order for c in t.get("contenders", []))
    ]
    return {"resources": resources, "trials": trials}


def api_rescan(mode: str = "full"):
    """Trigger scan-resources.py safely."""
    scan_script = SF_ROOT / "scripts" / "scan-resources.py"
    if not scan_script.exists():
        return {"ok": False, "error": "scan-resources.py not found"}
    if not REGISTRY_LOCK.acquire(timeout=5):
        return {"ok": False, "error": "Another scan or enrich is already running"}
    WATCHER_STATE["scanning_now"] = True
    try:
        cmd = ["python3", str(scan_script)]
        if mode == "quick":
            cmd.append("--quick")
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=180, cwd=str(SF_ROOT))
        scan_info = load_registry_data().get("last_scan", {})
        return {
            "ok": result.returncode == 0,
            "mode": mode,
            "scan_info": scan_info,
            "output": result.stdout[-600:] if result.stdout else "",
            "errors": result.stderr[-300:] if result.stderr else "",
        }
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": "Scan timed out (180s)"}
    except Exception as e:
        return {"ok": False, "error": str(e)}
    finally:
        WATCHER_STATE["scanning_now"] = False
        REGISTRY_LOCK.release()


def api_enrich(resource_id: str = "", enrich_all: bool = False):
    """Trigger enrich-registry.py (GitHub + npm + PyPI) from Dashboard."""
    enrich_script = SF_ROOT / "scripts" / "enrich-registry.py"
    if not enrich_script.exists():
        return {"ok": False, "error": "enrich-registry.py not found"}
    if not REGISTRY_LOCK.acquire(timeout=5):
        return {"ok": False, "error": "Another scan or enrich is already running"}
    WATCHER_STATE["enriching_now"] = True
    try:
        cmd = ["python3", str(enrich_script)]
        if resource_id:
            cmd.extend(["--id", resource_id])
        elif enrich_all:
            cmd.append("--all")
        timeout = 30 if resource_id else 240
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, cwd=str(SF_ROOT))
        reg = load_registry_data()
        return {
            "ok": result.returncode == 0,
            "resource_id": resource_id or None,
            "last_enriched": reg.get("last_enriched"),
            "output": result.stdout[-600:] if result.stdout else "",
            "errors": result.stderr[-300:] if result.stderr else "",
        }
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": "Enrichment timed out"}
    except Exception as e:
        return {"ok": False, "error": str(e)}
    finally:
        WATCHER_STATE["enriching_now"] = False
        REGISTRY_LOCK.release()


def api_top_resources(params: dict = None):
    data = load_registry_data()
    significant = [r for r in data.get("resources", []) if _is_significant(r)]
    significant.sort(
        key=lambda r: (
            -_get_display_score(r),
            -(r.get("auto_experience", {}).get("usage_spread") or 0),
        )
    )
    limit = int(params.get("limit", ["10"])[0]) if params else 10
    return significant[:limit]


def api_read_file(path: str):
    p = Path(path)
    if not p.is_absolute():
        p = SF_ROOT / p
    if not p.exists():
        return {"ok": False, "error": "File not found"}
    try:
        resolved = p.resolve(strict=True)
        resolved.relative_to(SF_ROOT.resolve())
    except (OSError, ValueError):
        return {"ok": False, "error": "Access denied"}
    # Dashboard file previews must never expose credentials, backups, or dependencies.
    blocked_parts = {".git", "node_modules", ".pnpm", ".next", ".venv", "admin-data"}
    if blocked_parts.intersection(resolved.parts) or resolved.name.startswith(".env"):
        return {"ok": False, "error": "Access denied"}
    if resolved.suffix in {".pem", ".key", ".p8", ".enc"}:
        return {"ok": False, "error": "Access denied"}
    try:
        return {"ok": True, "content": resolved.read_text(errors="ignore"), "path": str(resolved)}
    except Exception as e:
        return {"ok": False, "error": str(e)}


# ── Storage Guard & Resource Tracker ───────────────────────

def _fmt_kb(kb: int) -> str:
    if kb < 0:
        return "?"
    gb = kb / (1024 * 1024)
    if gb >= 1024:
        return f"{gb / 1024:.2f} TiB"
    if gb >= 10:
        return f"{gb:.1f} GiB"
    if gb >= 1:
        return f"{gb:.2f} GiB"
    mb = kb / 1024
    if mb >= 1:
        return f"{mb:.0f} MiB"
    return f"{kb} KiB"


def _du_kb(path: Path, timeout: int = 12) -> int:
    try:
        res = subprocess.run(
            ["du", "-sk", str(path)],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        if res.returncode == 0 and res.stdout:
            return int(res.stdout.split()[0])
    except Exception:
        pass
    return -1


def _df_volume(mount_path: str, threshold_gb: int) -> dict:
    mounted = Path(mount_path).exists()
    if mount_path == "/Volumes/WD_BLACK":
        mounted = (WD_BLACK_SYSTEM).is_dir()
    if not mounted:
        return {
            "mount": mount_path,
            "mounted": False,
            "total_gb": 0,
            "avail_gb": 0,
            "used_gb": 0,
            "used_pct": 0,
            "threshold_gb": threshold_gb,
            "status": "critical",
        }
    try:
        res = subprocess.run(["df", "-k", mount_path], capture_output=True, text=True, timeout=5)
        lines = res.stdout.strip().splitlines()
        if len(lines) >= 2:
            parts = lines[1].split()
            total_kb = int(parts[1])
            df_used_kb = int(parts[2])
            avail_kb = int(parts[3])
            total_gb = round(total_kb / (1024 * 1024), 1)
            avail_gb = round(avail_kb / (1024 * 1024), 1)
            # On macOS APFS shared containers, (total - avail) matches Finder/real space consumed
            effective_used_gb = round(max(0.0, total_gb - avail_gb), 1)
            effective_used_pct = round((effective_used_gb / total_gb) * 100, 1) if total_gb > 0 else 0
            status = "ok"
            if avail_gb < threshold_gb:
                status = "critical"
            elif mount_path == "/" and avail_gb < 50:
                status = "warn"
            elif mount_path != "/" and avail_gb < threshold_gb * 1.5:
                status = "warn"
            return {
                "mount": mount_path,
                "mounted": True,
                "device": parts[0],
                "total_gb": total_gb,
                "avail_gb": avail_gb,
                "used_gb": effective_used_gb,
                "df_used_gb": round(df_used_kb / (1024 * 1024), 1),
                "used_pct": effective_used_pct,
                "threshold_gb": threshold_gb,
                "status": status,
                "filesystem": "APFS (Case-sensitive)" if mount_path == "/Volumes/WD_BLACK" else "APFS",
            }
    except Exception:
        pass
    return {
        "mount": mount_path,
        "mounted": mounted,
        "total_gb": 0,
        "avail_gb": 0,
        "used_gb": 0,
        "used_pct": 0,
        "threshold_gb": threshold_gb,
        "status": "warn",
    }


def _check_storage_tools() -> list:
    tools = []

    def run_cmd(cmd, timeout=5):
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
            if r.returncode == 0:
                return r.stdout.strip().splitlines()[-1].strip() if r.stdout.strip() else ""
        except Exception:
            pass
        return ""

    def add_tool(name, value, expected_prefix="/Volumes/WD_BLACK/", source="live"):
        ok = bool(value) and value.startswith(expected_prefix)
        tools.append({
            "name": name,
            "value": value or "(unset)",
            "ok": ok,
            "status": "ok" if ok else "leak",
            "source": source,
        })

    # Live package manager configs (checked directly via native configs, no shell dependency)
    npm_prefix = run_cmd(["npm", "prefix", "-g"])
    npm_cache = run_cmd(["npm", "config", "get", "cache"])
    pnpm_store = run_cmd(["pnpm", "store", "path"])
    pip_cache = run_cmd(["pip3", "config", "get", "global.cache-dir"])
    add_tool("npm global prefix", npm_prefix, source="~/.npmrc")
    add_tool("npm cache", npm_cache, source="~/.npmrc")
    add_tool("pnpm store", pnpm_store, source="pnpm rc")
    add_tool("pip cache", pip_cache, source="~/.config/pip/pip.conf")

    # Bun config (~/.bunfig.toml)
    bunfig = HOME_DIR / ".bunfig.toml"
    bun_val = ""
    if bunfig.exists():
        m = re.search(r'dir\s*=\s*"([^"]+)"', bunfig.read_text(errors="ignore"))
        if m:
            bun_val = m.group(1)
    add_tool("bun cache & global", bun_val, source="~/.bunfig.toml")

    # Docker DataFolder
    docker_cfg = HOME_DIR / "Library/Group Containers/group.com.docker/settings-store.json"
    docker_val = ""
    if docker_cfg.exists():
        try:
            docker_val = json.loads(docker_cfg.read_text()).get("DataFolder", "")
        except Exception:
            pass
    add_tool("Docker DataFolder", docker_val, source="Docker settings")

    # Shell env guard (~/.zshrc -> wd_black_env.sh)
    env_script = WD_BLACK_SYSTEM / "Scripts/wd_black_env.sh"
    zshrc = HOME_DIR / ".zshrc"
    zsh_ok = env_script.exists() and zshrc.exists() and "wd_black_env.sh" in zshrc.read_text(errors="ignore")
    tools.append({
        "name": "Shell Guard (~/.zshrc)",
        "value": str(env_script) if zsh_ok else "Not wired in ~/.zshrc",
        "ok": zsh_ok,
        "status": "ok" if zsh_ok else "leak",
        "source": "~/.zshrc",
    })

    # AI Agent Rules (AGENTS.md + GEMINI.md)
    agents_ok = (SF_ROOT / "AGENTS.md").exists() and (SF_ROOT / "GEMINI.md").exists()
    tools.append({
        "name": "AI Agent Rules (AGENTS.md / GEMINI.md)",
        "value": str(SF_ROOT / "AGENTS.md") if agents_ok else "Missing",
        "ok": agents_ok,
        "status": "ok" if agents_ok else "warn",
        "source": "SoftwareFactory",
    })

    return tools


def _check_guarded_symlinks() -> list:
    items = []
    for label, path_str, category in GUARDED_SYMLINK_PATHS:
        p = Path(path_str)
        if p.is_symlink():
            target = os.readlink(p)
            if target.startswith("/Volumes/WD_BLACK/"):
                items.append({
                    "name": label,
                    "path": path_str,
                    "target": target,
                    "category": category,
                    "status": "ok",
                    "note": "Protected symlink → WD_BLACK",
                })
            else:
                # Check if mountpoint is still /Volumes/WD_BLACK (e.g. legacy WD_Black casing)
                mount_pt = ""
                try:
                    r = subprocess.run(["df", "-P", path_str + "/"], capture_output=True, text=True, timeout=3)
                    lines = r.stdout.strip().splitlines()
                    if len(lines) >= 2:
                        mount_pt = lines[1].split()[-1]
                except Exception:
                    pass
                if mount_pt == "/Volumes/WD_BLACK":
                    items.append({
                        "name": label,
                        "path": path_str,
                        "target": target,
                        "category": category,
                        "status": "warn",
                        "note": "Mounted on WD_BLACK (legacy casing)",
                    })
                else:
                    items.append({
                        "name": label,
                        "path": path_str,
                        "target": target,
                        "category": category,
                        "status": "leak",
                        "note": "Symlink points outside WD_BLACK",
                    })
        elif p.exists():
            kb = _du_kb(p, timeout=8)
            items.append({
                "name": label,
                "path": path_str,
                "target": "(real directory on internal SSD)",
                "category": category,
                "status": "leak",
                "size_kb": kb,
                "size_human": _fmt_kb(kb),
                "note": f"LEAK: real folder on internal SSD ({_fmt_kb(kb)})",
            })
        else:
            items.append({
                "name": label,
                "path": path_str,
                "target": "(not present)",
                "category": category,
                "status": "missing",
                "note": "Not created yet",
            })
    return items


def _scan_wd_black_breakdown() -> dict:
    zones_spec = [
        ("SoftwareFactory", WD_BLACK_ROOT / "Documents/SoftwareFactory", "workspace", 45),
        ("MovedFromInternal", WD_BLACK_SYSTEM / "MovedFromInternal", "offloaded", 20),
        ("System Caches", WD_BLACK_SYSTEM / "Caches", "cache", 20),
        ("Environments", WD_BLACK_SYSTEM / "Environments", "env", 20),
        ("pnpm Store", WD_BLACK_ROOT / ".pnpm-store", "pkg", 20),
        ("Chrome Profiles", WD_BLACK_SYSTEM / "Chrome_Profiles", "browser", 15),
        ("Downloads", WD_BLACK_ROOT / "Downloads", "user", 15),
        ("Temp", WD_BLACK_SYSTEM / "Temp", "temp", 15),
        ("Docker Data", WD_BLACK_ROOT / "DockerData", "docker", 15),
        ("Logs", WD_BLACK_SYSTEM / "Logs", "logs", 10),
    ]

    def measure_zone(spec):
        name, path, cat, to = spec
        if not path.exists():
            return None
        kb = _du_kb(path, timeout=to)
        return {
            "name": name,
            "path": str(path),
            "category": cat,
            "size_kb": max(0, kb),
            "size_human": _fmt_kb(kb),
        }

    detail_specs = []
    for group_label, parent in [("Cache", WD_BLACK_SYSTEM / "Caches"), ("Env", WD_BLACK_SYSTEM / "Environments")]:
        if not parent.is_dir():
            continue
        for child in sorted(parent.iterdir()):
            if child.name.startswith(".") or child.is_symlink():
                continue
            detail_specs.append((group_label, child))

    def measure_detail(spec):
        group_label, child = spec
        kb = _du_kb(child, timeout=15)
        if kb >= 1024:  # >= 1 MiB
            return {
                "name": child.name,
                "group": group_label,
                "path": str(child),
                "size_kb": kb,
                "size_human": _fmt_kb(kb),
            }
        return None

    with ThreadPoolExecutor(max_workers=6) as pool:
        zone_results = list(pool.map(measure_zone, zones_spec))
        detail_results = list(pool.map(measure_detail, detail_specs))

    zones = [z for z in zone_results if z is not None]
    zones.sort(key=lambda x: -x["size_kb"])
    sub_items = [d for d in detail_results if d is not None]
    sub_items.sort(key=lambda x: -x["size_kb"])
    return {"zones": zones, "details": sub_items}


def _scan_internal_heavy(min_mb: int = 150) -> list:
    min_kb = min_mb * 1024
    notes_map = {
        "Claude": "vm_bundles (~10 GiB) + Cache — offloaded manually if desired",
        "CoreSimulator": "Xcode iOS Simulator devices (xcrun simctl erase all to trim)",
        "com.openai.codex": "Codex Sparkle updater cache (quit Codex before clearing)",
        "codex-runtimes": "Codex local runtime cache (active while Codex runs)",
        "Codex": "Codex browser/app cache",
        "com.microsoft.VSCode.ShipIt": "VS Code auto-update cache (quit VS Code to clear)",
        "com.google.antigravity": "Antigravity app cache",
        "Antigravity": "Antigravity app state",
        "Google": "Google Chrome local profile/app support",
        "homebrew": "Apple Silicon core binaries (Homebrew cache is on WD_BLACK)",
        ".codex": "Codex CLI packages & history (~/.codex/sessions already on WD_BLACK)",
        ".gemini": "Antigravity / Gemini local state & artifacts",
        ".local": "Local CLI binaries (agy)",
        ".docker": "Docker CLI plugins & config (VM disk is on WD_BLACK)",
    }

    scan_roots = [
        (HOME_DIR / "Library/Application Support", "App Data"),
        (HOME_DIR / "Library/Caches", "App Cache"),
        (HOME_DIR / "Library/Developer", "Xcode / Dev"),
        (HOME_DIR / ".cache", "CLI Cache"),
    ]
    candidates = []
    seen_paths = set()
    for root, cat in scan_roots:
        if not root.is_dir():
            continue
        for child in root.iterdir():
            if child.is_symlink():
                continue
            sp = str(child)
            if sp in seen_paths:
                continue
            seen_paths.add(sp)
            candidates.append((child, cat))

    extra_dirs = [
        (Path("/opt/homebrew"), "System Binaries"),
        (HOME_DIR / ".codex", "AI Tool"),
        (HOME_DIR / ".gemini", "AI Tool"),
        (HOME_DIR / ".local", "CLI Binaries"),
        (HOME_DIR / ".docker", "Dev Tool"),
    ]
    for path, cat in extra_dirs:
        if not path.exists() or path.is_symlink():
            continue
        sp = str(path)
        if sp in seen_paths:
            continue
        seen_paths.add(sp)
        candidates.append((path, cat))

    def measure_candidate(item):
        path, cat = item
        kb = _du_kb(path, timeout=15)
        if kb >= min_kb:
            return {
                "name": path.name,
                "path": str(path),
                "category": cat,
                "size_kb": kb,
                "size_human": _fmt_kb(kb),
                "note": notes_map.get(path.name, ""),
            }
        return None

    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(measure_candidate, candidates))

    found = [r for r in results if r is not None]
    found.sort(key=lambda x: -x["size_kb"])
    return found


def _load_and_record_storage_history(volumes: dict, guard_summary: dict) -> list:
    history = []
    if STORAGE_HISTORY_PATH.exists():
        try:
            history = json.loads(STORAGE_HISTORY_PATH.read_text())
        except Exception:
            history = []

    now_str = datetime.now().strftime("%Y-%m-%d %H:%M")
    entry = {
        "timestamp": now_str,
        "internal_avail_gb": volumes["internal"].get("avail_gb", 0),
        "internal_used_pct": volumes["internal"].get("used_pct", 0),
        "wd_avail_gb": volumes["wd_black"].get("avail_gb", 0),
        "wd_used_gb": volumes["wd_black"].get("used_gb", 0),
        "leaks_count": guard_summary.get("leaks_count", 0),
        "passed": guard_summary.get("passed", 0),
        "total": guard_summary.get("total", 0),
    }

    should_append = True
    if history:
        last = history[-1]
        same_metrics = (
            last.get("internal_avail_gb") == entry["internal_avail_gb"]
            and last.get("wd_used_gb") == entry["wd_used_gb"]
            and last.get("leaks_count") == entry["leaks_count"]
        )
        if same_metrics and last.get("timestamp", "")[:13] == now_str[:13]:
            should_append = False

    if should_append:
        history.append(entry)
        history = history[-60:]
        try:
            STORAGE_HISTORY_PATH.parent.mkdir(parents=True, exist_ok=True)
            STORAGE_HISTORY_PATH.write_text(json.dumps(history, ensure_ascii=False, indent=2))
        except Exception:
            pass
    return history


def _build_guard_payload() -> dict:
    tools = _check_storage_tools()
    symlinks = _check_guarded_symlinks()
    all_checks = tools + symlinks
    passed = sum(1 for x in all_checks if x["status"] == "ok")
    warnings = sum(1 for x in all_checks if x["status"] in ("warn", "missing"))
    leaks = [x for x in all_checks if x["status"] == "leak"]
    overall = "leak_detected" if leaks else ("warning" if warnings else "protected")
    return {
        "tools": tools,
        "symlinks": symlinks,
        "summary": {
            "passed": passed,
            "warnings": warnings,
            "leaks_count": len(leaks),
            "total": len(all_checks),
            "overall_status": overall,
        },
    }


def api_storage_summary() -> dict:
    """Fast (<150ms) storage status for Dashboard home strip, health check, and sidebar badge."""
    volumes = {
        "internal": _df_volume("/", 20),
        "wd_black": _df_volume("/Volumes/WD_BLACK", 200),
    }
    guard = _build_guard_payload()
    sys_dir = HOME_DIR / "System"
    sys_kb = _du_kb(sys_dir, timeout=4) if sys_dir.exists() else 0
    return {
        "volumes": volumes,
        "guard": guard,
        "internal_exception": {
            "path": str(sys_dir),
            "size_kb": max(0, sys_kb),
            "size_human": _fmt_kb(sys_kb),
            "reason": "macOS launchd control-plane (SystemSync)",
        },
        "scanned_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }


def api_storage(force_refresh: bool = False) -> dict:
    """Full storage guard & breakdown tracker with 5-minute TTL cache."""
    now = time.time()
    with STORAGE_LOCK:
        if not force_refresh and STORAGE_CACHE["data"] and (now - STORAGE_CACHE["fetched_at"]) < STORAGE_CACHE_TTL:
            cached = dict(STORAGE_CACHE["data"])
            cached["cached"] = True
            return cached

        volumes = {
            "internal": _df_volume("/", 20),
            "wd_black": _df_volume("/Volumes/WD_BLACK", 200),
        }
        guard = _build_guard_payload()

        sys_dir = HOME_DIR / "System"
        sys_children = []
        sys_kb = 0
        if sys_dir.is_dir():
            sys_kb = max(0, _du_kb(sys_dir, timeout=5))
            for child in sorted(sys_dir.iterdir()):
                if child.name.startswith("."):
                    continue
                ckb = _du_kb(child, timeout=5)
                if ckb > 0:
                    sys_children.append({
                        "name": child.name,
                        "path": str(child),
                        "size_kb": ckb,
                        "size_human": _fmt_kb(ckb),
                    })

        wd_breakdown = _scan_wd_black_breakdown()
        internal_heavy = _scan_internal_heavy(min_mb=150)
        history = _load_and_record_storage_history(volumes, guard["summary"])

        payload = {
            "volumes": volumes,
            "guard": guard,
            "internal_exception": {
                "path": str(sys_dir),
                "size_kb": sys_kb,
                "size_human": _fmt_kb(sys_kb),
                "reason": "macOS launchd rejects external volumes (Operation not permitted)",
                "children": sys_children,
            },
            "wd_black_breakdown": wd_breakdown,
            "internal_heavy": internal_heavy,
            "history": history,
            "standard_doc": str(SF_ROOT / "standards/storage-and-resources.md"),
            "agent_rules_doc": str(SF_ROOT / "AGENTS.md"),
            "scanned_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "cached": False,
        }
        STORAGE_CACHE["data"] = payload
        STORAGE_CACHE["fetched_at"] = now
        return payload


# ── HTTP Handler ───────────────────────────────────────────

class DashboardHandler(SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(SF_ROOT / "dashboard"), **kwargs)

    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path
        params = parse_qs(parsed.query)

        if path == "/api/projects":
            self._json_response(api_projects())
        elif path == "/api/health":
            self._json_response(api_health())
        elif path == "/api/storage":
            force = params.get("refresh", ["0"])[0] in ("1", "true", "yes")
            self._json_response(api_storage(force_refresh=force))
        elif path == "/api/storage/summary":
            self._json_response(api_storage_summary())
        elif path == "/api/knowledge":
            self._json_response(api_knowledge())
        elif path == "/api/chrome-profiles":
            self._json_response(api_chrome_profiles())
        elif path == "/api/releases":
            self._json_response(api_releases())
        elif path == "/api/standards":
            self._json_response(api_standards())
        elif path == "/api/resources":
            self._json_response(api_resources(params))
        elif path == "/api/resources/compare":
            self._json_response(api_resource_compare(params))
        elif path == "/api/resources/top":
            self._json_response(api_top_resources(params))
        elif path == "/api/read-file":
            file_path = params.get("path", [""])[0]
            self._json_response(api_read_file(file_path))
        else:
            super().do_GET()

    def do_POST(self):
        parsed = urlparse(self.path)
        try:
            length = int(self.headers.get("Content-Length", 0))
        except ValueError:
            self._json_response({"ok": False, "error": "Invalid Content-Length"}, status=400)
            return
        if length > MAX_POST_BYTES:
            self._json_response({"ok": False, "error": "Request body too large"}, status=413)
            return
        try:
            body = json.loads(self.rfile.read(length)) if length else {}
        except (json.JSONDecodeError, UnicodeDecodeError):
            self._json_response({"ok": False, "error": "Invalid JSON"}, status=400)
            return
        if parsed.path == "/api/projects/new":
            self._json_response(api_new_project(body))
        elif parsed.path == "/api/resources/add":
            self._json_response(api_resource_add(body))
        elif parsed.path == "/api/resources/rate":
            self._json_response(api_resource_rate(body))
        elif parsed.path == "/api/resources/trial":
            self._json_response(api_resource_trial(body))
        elif parsed.path == "/api/resources/rescan":
            self._json_response(api_rescan(body.get("mode", "full")))
        elif parsed.path == "/api/resources/enrich":
            self._json_response(api_enrich(body.get("id", ""), bool(body.get("all", False))))
        elif parsed.path == "/api/storage/refresh":
            self._json_response(api_storage(force_refresh=True))
        else:
            self.send_error(404)

    def _json_response(self, data, status=200):
        body = json.dumps(data, ensure_ascii=False, default=str).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        origin = self.headers.get("Origin")
        if origin in {f"http://127.0.0.1:{PORT}", f"http://localhost:{PORT}"}:
            self.send_header("Access-Control-Allow-Origin", origin)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format, *args):
        if "/api/" in str(args[0]):
            print(f"  API: {args[0]}")


# ── Main ───────────────────────────────────────────────────

if __name__ == "__main__":
    start_auto_watcher()
    threading.Thread(target=lambda: api_storage(force_refresh=True), daemon=True, name="StoragePrewarm").start()
    print("🏭 Software Factory Dashboard v2")
    print(f"   http://{BIND_HOST}:{PORT}")
    print(f"   Root: {SF_ROOT}")
    print(f"   Auto-Watcher: active (every {WATCHER_STATE['interval_seconds']}s, read-only)")
    print("   Press Ctrl+C to stop\n")
    ThreadingHTTPServer.allow_reuse_address = True
    server = ThreadingHTTPServer((BIND_HOST, PORT), DashboardHandler)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n👋 Dashboard stopped")
        server.server_close()
