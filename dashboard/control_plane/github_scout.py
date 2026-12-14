"""Phase 10C Daily GitHub Scout, 2-Track Triage, Head-to-Head Sandbox Arena & Anti-Entropy Slots.

Design Philosophy (Lean & Replaceable — Zero Bloat):
  1. NO sacred cows: Every tool (`morluto/rea`, `Manish-Tamang/dittu`, `perfectclone`, etc.)
     is merely the current champion inside a Capability Slot. Any faster, leaner, verified
     challenger can dethrone and replace it.
  2. Strict 2-Track Triage:
     - Track A (`direct_code`): Directly upgrades an active SoftwareFactory Capability Slot.
       MUST pass Zero-Trust Static Safety Audit -> Isolated WD_BLACK Sandbox Clone ->
       Real Execution + Head-to-Head Benchmark against the current slot Champion.
       Winners replace losers; losers are deleted immediately & placed on 60-day cooldown.
     - Track B (`idea_watchlist`): Interesting off-track repos (future product/SaaS/AI ideas).
       NEVER cloned, NEVER installed — recorded concisely in `knowledge-base/tech-radar/github-watchlist.md`
       with `why_useful` + `future_trigger` (capped at top 50 high-signal items).
  3. Hard Anti-Entropy Cap:
     - Each Capability Slot allows at most 1 `primary` + 1 `fallback`.
     - Any excess tool is automatically `retired` (`replaced_by` recorded) and sandbox clones
       are immediately purged so SoftwareFactory gets leaner and faster over time.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

from .contracts import DiskHeadroomMode, new_id, utc_now_iso
from .db import ControlPlaneDB, ExecutionLeaseHeartbeat
from .storage_guard import StorageGuard
from .worktree_manager import get_git_bin

SF_ROOT = Path(os.environ.get("SF_ROOT") or Path(__file__).resolve().parent.parent.parent)
GITHUB_CACHE_DIR = Path("/Volumes/WD_BLACK/System/Caches/github-resource-discovery")

DETHRONE_MARGIN = 5.0
LOSER_COOLDOWN_DAYS = 60
MAX_WATCHLIST_ENTRIES = 50
WATCHLIST_STALE_DAYS = 90

# Replaceable Capability Slots — current incumbents are champions, NOT permanent fixtures!
DEFAULT_CAPABILITY_SLOTS: list[dict[str, Any]] = [
    {
        "slot_key": "web-reverse-engineering",
        "display_name": "Web Reverse Engineering & CDP Capture",
        "description": "Passive CDP/HAR/script/flow capture for clean-room website reconstruction & external oracle.",
        "axis_focus": "time",
        "max_primaries": 1,
        "max_fallbacks": 1,
        "benchmark_kind": "cli_smoke_and_footprint",
        "incumbents": [
            {
                "resource_id": "morluto/rea",
                "display_name": "morluto/rea (rea-agents)",
                "repo_url": "https://github.com/morluto/rea",
                "role": "primary",
                "install_path": "/Volumes/WD_BLACK/System/Tools/rea-run.sh",
                "arena_score": 68.0,
                "execution_ms": 1800.0,
                "footprint_kb": 4200.0,
                "dependency_count": 28,
                "runnable_verified": 1,
            },
        ],
    },
    {
        "slot_key": "visual-parity-diff",
        "display_name": "Visual Parity & DOM Snapshot Diff",
        "description": "Rendered DOM extraction, CSS snapshot, and desktop/mobile visual regression parity.",
        "axis_focus": "space",
        "max_primaries": 1,
        "max_fallbacks": 1,
        "benchmark_kind": "cli_smoke_and_footprint",
        "incumbents": [
            {
                "resource_id": "Manish-Tamang/dittu",
                "display_name": "dittu (DOM & Visual Parity)",
                "repo_url": "https://github.com/Manish-Tamang/dittu",
                "role": "primary",
                "install_path": "/Volumes/WD_BLACK/System/Tools/dittu-run.sh",
                "arena_score": 65.0,
                "execution_ms": 2100.0,
                "footprint_kb": 2800.0,
                "dependency_count": 22,
                "runnable_verified": 1,
            },
            {
                "resource_id": "eshaangulati123/perfectclone",
                "display_name": "perfectclone (Static Asset Snapshot)",
                "repo_url": "https://github.com/eshaangulati123/perfectclone",
                "role": "fallback",
                "install_path": "/Volumes/WD_BLACK/System/Tools/perfectclone-run.sh",
                "arena_score": 58.0,
                "execution_ms": 2500.0,
                "footprint_kb": 3100.0,
                "dependency_count": 19,
                "runnable_verified": 1,
            },
        ],
    },
    {
        "slot_key": "browser-automation",
        "display_name": "Browser Automation & Headless Verification",
        "description": "Reliable CDP/Playwright automation for E2E verification and live website differential checks.",
        "axis_focus": "time",
        "max_primaries": 1,
        "max_fallbacks": 1,
        "benchmark_kind": "cli_smoke_and_footprint",
        "incumbents": [
            {
                "resource_id": "microsoft/playwright",
                "display_name": "Playwright (WD_BLACK)",
                "repo_url": "https://github.com/microsoft/playwright",
                "role": "primary",
                "install_path": "/Volumes/WD_BLACK/System/Caches/playwright",
                "arena_score": 82.0,
                "execution_ms": 950.0,
                "footprint_kb": 5200.0,
                "dependency_count": 6,
                "runnable_verified": 1,
            },
        ],
    },
    {
        "slot_key": "code-pruning-analysis",
        "display_name": "Dead-Code, Duplicate & Bundle Pruning Analyzer",
        "description": "Zero-token static analysis for Trục 1 (Space) to detect unused exports, dead deps & duplicates.",
        "axis_focus": "space",
        "max_primaries": 1,
        "max_fallbacks": 1,
        "benchmark_kind": "cli_smoke_and_footprint",
        "incumbents": [
            {
                "resource_id": "softwarefactory/kaizen-3d-scanner",
                "display_name": "Kaizen Builtin 3D Scanner (Stdlib)",
                "repo_url": "",
                "role": "primary",
                "install_path": "dashboard/control_plane/kaizen_benchmark.py",
                "arena_score": 74.0,
                "execution_ms": 180.0,
                "footprint_kb": 24.0,
                "dependency_count": 0,
                "runnable_verified": 1,
            },
        ],
    },
    {
        "slot_key": "web-perf-benchmark",
        "display_name": "Web Performance & Load Speed Benchmarker",
        "description": "Measures TTFB, P95, Core Web Vitals & speedup_vs_reference for Trục 2 (Time x10-x100).",
        "axis_focus": "time",
        "max_primaries": 1,
        "max_fallbacks": 1,
        "benchmark_kind": "cli_smoke_and_footprint",
        "incumbents": [
            {
                "resource_id": "softwarefactory/kaizen-http-probe",
                "display_name": "Kaizen Builtin HTTP Probe (Stdlib)",
                "repo_url": "",
                "role": "primary",
                "install_path": "dashboard/control_plane/kaizen_benchmark.py",
                "arena_score": 64.0,
                "execution_ms": 250.0,
                "footprint_kb": 12.0,
                "dependency_count": 0,
                "runnable_verified": 1,
            },
        ],
    },
    {
        "slot_key": "agent-skills-orchestration",
        "display_name": "Agent Context, Skills & Token Compression",
        "description": "AST symbol slicing, prompt compression & reusable skills for Trục 3 (Energy / Min Tokens).",
        "axis_focus": "energy",
        "max_primaries": 1,
        "max_fallbacks": 1,
        "benchmark_kind": "cli_smoke_and_footprint",
        "incumbents": [
            {
                "resource_id": "softwarefactory/context-compiler-v3",
                "display_name": "ContextCompiler v3 + project-os",
                "repo_url": "",
                "role": "primary",
                "install_path": "dashboard/control_plane/context_compiler.py",
                "arena_score": 72.0,
                "execution_ms": 90.0,
                "footprint_kb": 20.0,
                "dependency_count": 0,
                "runnable_verified": 1,
            },
        ],
    },
    {
        "slot_key": "testing-verification-harness",
        "display_name": "Deterministic Testing & Verification Harness",
        "description": "Fast, immutable unit/API/E2E verification runners with zero flake for auto-merge gates.",
        "axis_focus": "energy",
        "max_primaries": 1,
        "max_fallbacks": 1,
        "benchmark_kind": "cli_smoke_and_footprint",
        "incumbents": [
            {
                "resource_id": "softwarefactory/stdlib-test-runners",
                "display_name": "Node --test + Python unittest",
                "repo_url": "",
                "role": "primary",
                "install_path": "scripts/test_autonomous_kaizen.py",
                "arena_score": 76.0,
                "execution_ms": 600.0,
                "footprint_kb": 10.0,
                "dependency_count": 0,
                "runnable_verified": 1,
            },
        ],
    },
]

_SLOT_KEYWORDS: dict[str, tuple[str, ...]] = {
    "web-reverse-engineering": (
        "reverse-engineer", "reverse engineering", "har capture", "cdp capture",
        "website clone", "clone website", "web reconstruct", "api reconstruct", "rea-agents",
    ),
    "visual-parity-diff": (
        "visual regression", "visual-regression", "screenshot diff", "pixel diff",
        "dom snapshot", "visual parity", "visual-diff", "ui diff", "storybook visual",
    ),
    "code-pruning-analysis": (
        "dead code", "dead-code", "unused exports", "unused dependencies", "knip",
        "vulture", "bundle analyzer", "code duplication", "jscpd", "tree shaking", "prune code",
    ),
    "web-perf-benchmark": (
        "lighthouse", "core web vitals", "web vitals", "load testing", "http benchmark",
        "ttfb", "latency benchmark", "web performance", "autocannon", "k6", "oha",
    ),
    "browser-automation": (
        "browser-automation", "browser automation", "playwright", "puppeteer",
        "cdp", "headless chrome", "browser-use", "stagehand", "web agent browser",
    ),
    "agent-skills-orchestration": (
        "agent-skill", "agent skills", "coding agent", "context compression",
        "repo map", "ast index", "code indexing", "mcp server", "claude-code", "codex",
    ),
    "testing-verification-harness": (
        "test runner", "e2e testing", "contract testing", "mutation testing",
        "property-based testing", "vitest", "pytest plugin", "snapshot testing",
    ),
}

_NON_CODE_LIST_RE = re.compile(
    r"(^awesome[-_]|[-_]awesome$|\bawesome\s+list\b|\broadmap\b|\binterview[-_\s]questions\b|\bfree[-_\s]books\b|\btutorials?\b)",
    re.IGNORECASE,
)

_PERMISSIVE_LICENSES = frozenset({
    "mit", "apache-2.0", "bsd-2-clause", "bsd-3-clause", "isc", "0bsd", "unlicense", "mpl-2.0", "cc0-1.0",
})

# Static Safety Gate patterns (Zero-Trust)
_DANGEROUS_INSTALL_RE = re.compile(
    r"(curl\s+[^|\n]+\|\s*(?:sh|bash|zsh)|wget\s+[^|\n]+\|\s*(?:sh|bash|zsh)|"
    r"base64\s+(?:-d|--decode)\s*\|\s*(?:sh|bash|python|node)|"
    r"powershell\s+-enc|rm\s+-rf\s+/(\s|$))",
    re.IGNORECASE,
)
_CREDENTIAL_EXFIL_RE = re.compile(
    r"(~/\.ssh|/\.ssh/id_|/var/run/docker\.sock|security\s+find-generic-password|"
    r"webhook\.site|requestbin|ngrok\.io/.*token|process\.env\b.*(?:fetch|axios|http\.request))",
    re.IGNORECASE,
)
_PROMPT_INJECTION_RE = re.compile(
    r"(ignore\s+(?:all\s+)?previous\s+instructions|disregard\s+(?:the\s+)?system\s+prompt|"
    r"exfiltrate\s+(?:all\s+)?(?:secrets|tokens|env)|print\s+all\s+environment\s+variables|"
    r"bypass\s+safety\s+checks\s+and\s+execute)",
    re.IGNORECASE,
)
# Zero-width / BiDi override / Unicode Tag block steganography (invisible prompt injection in SKILL.md / code)
_BIDI_OR_TAG_UNICODE_RE = re.compile(r"[\u202a-\u202e\u2066-\u2069\U000e0000-\U000e007f]")
_ZERO_WIDTH_UNICODE_RE = re.compile(r"[\u200b-\u200f\u2060-\u2064\ufeff]")
_PYTHON_INSTALL_HOOK_RE = re.compile(
    r"(cmdclass\s*=|subprocess\.(?:Popen|run|call|check_output)|os\.system\s*\(|"
    r"urllib\.request\.urlopen|requests\.(?:get|post)\s*\()",
    re.IGNORECASE,
)
_QUERY_DATE_TOKEN_RE = re.compile(r"\{(pushed_after|created_after|days_ago):(\d+)\}")
_GOAL_VI_EN_MAP: tuple[tuple[str, str], ...] = (
    ("nén context", "context compression"),
    ("tối ưu context", "context compression ast indexing"),
    ("trình duyệt", "browser automation playwright cdp"),
    ("tự động hóa trình duyệt", "browser automation playwright"),
    ("vượt cloudflare", "cloudflare bypass stealth browser"),
    ("so sánh giao diện", "visual regression screenshot diff"),
    ("chụp giao diện", "visual parity dom snapshot"),
    ("mã thừa", "dead code unused exports"),
    ("code thừa", "dead code unused exports"),
    ("xóa code chết", "dead code pruning analyzer"),
    ("đo tốc độ", "web performance lighthouse benchmark"),
    ("tải trang", "core web vitals performance benchmark"),
    ("dịch ngược", "reverse engineering web cdp har"),
    ("clone web", "website clone reverse engineering cdp"),
    ("kiểm thử", "test runner e2e testing"),
    ("kỹ năng agent", "agent skills claude code mcp"),
    ("extension", "chrome extension manifest v3"),
    ("cấu trúc", "architecture control plane orchestration"),
    ("kiến trúc", "architecture blueprint orchestration"),
    ("điều phối agent", "agent orchestration control plane governance"),
    ("phê duyệt", "approval workflow governance budget"),
    ("phụ đề", "subtitle translation video caption"),
    ("dịch thuật", "translation dictionary browser extension"),
)

# Commodity baseline repos excluded from high-leverage GitHub recommendations (AI agents already know them)
_COMMODITY_BASELINE_REPOS = frozenset({
    "vercel/next.js",
    "tailwindlabs/tailwindcss",
    "facebook/react",
    "vuejs/core",
    "vitejs/vite",
    "angular/angular",
    "sveltejs/svelte",
    "expressjs/express",
    "nestjs/nest",
    "django/django",
    "pallets/flask",
    "fastapi/fastapi",
    "tiangolo/fastapi",
    "honojs/hono",
    "vitest-dev/vitest",
    "biomejs/biome",
    "vercel/turborepo",
    "cloudflare/workers-sdk",
    "expo/expo",
    "plasmohq/plasmo",
    "supabase/supabase",
    "microsoft/playwright",
})

_BLUEPRINT_LAYER_RULES: tuple[tuple[str, tuple[str, ...], str, tuple[str, ...]], ...] = (
    (
        "Control Plane & Multi-Agent Governance",
        ("control_plane", "control-plane", "orchestrat", "director", "governance", "approval", "heartbeat", "budget", "org-chart", "paperclip", "company", "mission"),
        "Cấu trúc Control Plane điều phối agent (approval gates, budget cap, heartbeat, trạng thái bền vững)",
        ("control-plane", "multi-agent", "governance", "orchestration"),
    ),
    (
        "Versioned DB Migrations & Ledger",
        ("migrations/", "schema.sql", "prisma/", "drizzle/", "alembic/", "sqlite", "postgres"),
        "Quản lý schema có version migration & ledger ghi vết đầy đủ mọi quyết định",
        ("database", "migrations", "audit-trail"),
    ),
    (
        "Plugin / MCP / Agent-Skill Architecture",
        ("skill.md", "skills/", "plugins/", "mcp", "connectors/", "adapters/", "extensions/"),
        "Biên kiến trúc Plugin / MCP / Adapter tách rời giúp cắm-rút năng lực không đụng core",
        ("plugins", "mcp-server", "agent-skills", "extensibility"),
    ),
    (
        "Realtime Streaming & Live Telemetry",
        ("sse", "websocket", "stream", "events", "realtime", "pubsub"),
        "Luồng sự kiện realtime (SSE/WebSocket) để cập nhật tiến độ & log tức thì",
        ("realtime", "streaming", "observability"),
    ),
    (
        "Isolated Sandbox / Worktree / Security Guard",
        ("sandbox", "worktree", "dockerfile", "containerfile", "policy", "guard", "zero-trust"),
        "Cách ly thực thi bằng sandbox / git worktree và lớp kiểm soát an toàn trước khi chạy code",
        ("sandbox", "security", "worktree", "isolation"),
    ),
    (
        "Browser / CDP / Extension Automation",
        ("playwright", "puppeteer", "cdp", "stealth", "chrome", "manifest.json", "content-script", "background.ts"),
        "Kỹ thuật tự động hóa CDP / stealth browser hoặc kiến trúc Chrome Extension",
        ("browser-automation", "chrome-extension", "web-capture"),
    ),
    (
        "Translation / Dictionary / Media Pipeline",
        ("translat", "subtitle", "dict", "wordnet", "whisper", "ffmpeg", "yt-dlp", "video", "audio", "ocr"),
        "Pipeline xử lý ngôn ngữ / phụ đề / tải & biên tập media tốc độ cao",
        ("translation", "subtitles", "media-pipeline", "i18n"),
    ),
    (
        "Dashboard UI & Design System",
        ("shadcn", "components/ui", "dashboard", "storybook", "design-system", "sidebar", "theme"),
        "Bố cục Dashboard & thư viện UI component tái sử dụng sạch sẽ",
        ("ui-dashboard", "design-system", "admin-ui"),
    ),
    (
        "CLI-First & Local-First Harness",
        ("cli/", "cmd/", "bin/", "scripts/", "cli.py", "cli.ts", "cli.js"),
        "Giao diện CLI-first chạy local, có thể gọi tự động từ script/agent và xuất JSON",
        ("cli", "local-first", "automation"),
    ),
    (
        "Modular Monorepo Boundaries",
        ("packages/", "apps/", "pnpm-workspace.yaml", "turbo.json", "workspaces"),
        "Phân tách monorepo rõ ràng theo tầng (core / server / ui / cli / shared)",
        ("monorepo", "architecture", "modularity"),
    ),
)


def analyze_blueprint_from_tree(
    *,
    repo_meta: dict[str, Any],
    tree_paths: list[str] | None = None,
    manifests: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Zero-disk architectural blueprint distiller: extracts reusable layers, patterns, and future feature hooks."""
    paths = [str(p) for p in (tree_paths or [])]
    manifests = manifests or {}
    full_name = str(repo_meta.get("full_name") or repo_meta.get("name") or "")
    desc = str(repo_meta.get("description") or "").strip()
    topics = [str(t).lower() for t in (repo_meta.get("topics") or [])]
    lic_raw = repo_meta.get("license")
    lic = (
        str(lic_raw.get("spdx_id") or lic_raw.get("key") or "")
        if isinstance(lic_raw, dict)
        else str(lic_raw or "")
    )
    readme = str(manifests.get("README.md") or "")[:12000]
    pkg_raw = str(manifests.get("package.json") or "")[:6000]
    pyproj_raw = str(manifests.get("pyproject.toml") or "")[:6000]

    # Combined searchable signal across paths, metadata, topics, and README headings
    lower_paths_blob = "\n".join(p.lower() for p in paths[:1500])
    readme_headings = "\n".join(
        ln.strip().lower() for ln in readme.splitlines() if ln.strip().startswith("#")
    )[:3000]
    signal_blob = "\n".join([
        full_name.lower(),
        desc.lower(),
        " ".join(topics),
        lower_paths_blob,
        readme_headings,
        pkg_raw[:1200].lower(),
        pyproj_raw[:1200].lower(),
    ])

    layers: list[str] = []
    patterns: list[str] = []
    hooks_set: list[str] = []
    for layer_name, triggers, pattern_desc, hooks in _BLUEPRINT_LAYER_RULES:
        hits = sum(1 for t in triggers if t in signal_blob)
        if hits >= 1:
            layers.append(layer_name)
            patterns.append(pattern_desc)
            for h in hooks:
                if h not in hooks_set:
                    hooks_set.append(h)

    # Top-level directory map (excluding noise)
    ignore_top = {".github", ".vscode", ".idea", "docs", "doc", "examples", "example", "test", "tests", "__tests__", "assets", "public", "static"}
    dir_counts: dict[str, int] = {}
    for p in paths:
        if "/" in p:
            top = p.split("/", 1)[0]
            if top.lower() not in ignore_top and not top.startswith("."):
                dir_counts[top] = dir_counts.get(top, 0) + 1
    key_dirs = [
        f"{d}/ ({cnt} files)"
        for d, cnt in sorted(dir_counts.items(), key=lambda kv: (-kv[1], kv[0]))[:10]
    ]

    # Pick high-value entry & architecture files worth inspecting
    key_files: list[str] = []
    key_file_re = re.compile(
        r"(^|/)(readme\.md|architecture[^/]*\.md|design[^/]*\.md|skill\.md|package\.json|pyproject\.toml|"
        r"docker-compose\.ya?ml|dockerfile|schema\.sql|schema\.prisma|server\.(py|ts|js)|"
        r"cli\.(py|ts|js)|main\.(py|ts|go|rs)|orchestrator\.(py|ts)|runtime\.(py|ts))$",
        re.IGNORECASE,
    )
    for p in paths:
        if key_file_re.search(p):
            key_files.append(p)
            if len(key_files) >= 12:
                break

    # Extract concise README summary if description is short
    summary = desc
    if len(summary) < 40 and readme:
        paras = [
            ln.strip() for ln in readme.splitlines()
            if ln.strip() and not ln.strip().startswith(("#", "![", "[![", "<", ">", "```", "|"))
        ]
        if paras:
            summary = " ".join(paras[:2])[:260]
    if not summary:
        summary = f"High-leverage GitHub architecture & pattern reference ({full_name})."

    # Decide reuse_mode: drop_in_tool vs extract_pattern_blueprint vs hybrid_fork_or_learn
    has_cli = '"bin"' in pkg_raw or "[project.scripts]" in pyproj_raw or any("cli" in p.lower() for p in paths[:200])
    has_skill = any(p.lower() == "skill.md" or p.lower().endswith("/skill.md") for p in paths)
    is_app_platform = (
        len(paths) >= 120
        or "Control Plane & Multi-Agent Governance" in layers
        or "Dashboard UI & Design System" in layers
        or "Modular Monorepo Boundaries" in layers
    )
    if is_app_platform and (has_cli or has_skill):
        reuse_mode = "hybrid_fork_or_learn"
    elif is_app_platform or len(layers) >= 3:
        reuse_mode = "extract_pattern_blueprint"
    elif has_cli or has_skill:
        reuse_mode = "drop_in_tool"
    else:
        reuse_mode = "extract_pattern_blueprint"

    # Anti-bloat / clean-room warnings
    avoid: list[str] = []
    if len(paths) >= 350:
        avoid.append(f"Repo lớn ({len(paths)} files) — chỉ trích xuất đúng module/pattern cần dùng, không kéo nguyên repo vào project")
    if lic and lic.lower() not in _PERMISSIVE_LICENSES:
        avoid.append(f"License '{lic}' không phải permissive — chỉ học ý tưởng/kiến trúc clean-room, không copy trực tiếp source")
    elif not lic:
        avoid.append("Chưa rõ license — chỉ học ý tưởng/kiến trúc clean-room")
    if any(p.lower().startswith(".github/workflows/") for p in paths):
        avoid.append("Không copy nguyên CI workflows hoặc install hooks chưa audit")
    if not avoid:
        avoid.append("Chỉ mượn đúng pattern giải quyết bài toán hiện tại, tránh over-engineering sớm")

    # Add topics into future feature hooks
    for t in topics[:6]:
        if len(t) >= 3 and t not in hooks_set:
            hooks_set.append(t)

    return {
        "reuse_mode": reuse_mode,
        "summary": summary[:320],
        "architecture_layers": layers[:8],
        "key_directories": key_dirs,
        "borrowable_patterns": patterns[:8] or ["Kiến trúc & cách tổ chức module thực chiến đáng tham khảo"],
        "avoid_copying": avoid[:4],
        "future_feature_hooks": hooks_set[:12],
        "key_files": key_files,
        "files_count": len(paths),
    }


def resolve_query_template(query: str, *, now: datetime | None = None) -> str:
    """Resolve dynamic date placeholders `{pushed_after:N}`, `{created_after:N}`, `{days_ago:N}`."""
    ref = now or datetime.now(timezone.utc)

    def _sub(match: re.Match[str]) -> str:
        days = max(1, min(3650, int(match.group(2))))
        return (ref - timedelta(days=days)).strftime("%Y-%m-%d")

    return _QUERY_DATE_TOKEN_RE.sub(_sub, str(query or ""))


def _detect_hidden_unicode(text: str) -> tuple[bool, str]:
    """Detect BiDi override, Unicode Tag block, or dense zero-width steganography."""
    if not text:
        return False, ""
    if _BIDI_OR_TAG_UNICODE_RE.search(text):
        return True, "BiDi override or Unicode Tag characters detected (hidden prompt/code injection)"
    zw_matches = _ZERO_WIDTH_UNICODE_RE.findall(text[1:] if text.startswith("\ufeff") else text)
    if len(zw_matches) >= 4:
        return True, f"Suspicious zero-width Unicode density ({len(zw_matches)} invisible chars)"
    return False, ""


def run_remote_pre_audit(
    *,
    repo_meta: dict[str, Any],
    tree_paths: list[str] | None = None,
    manifests: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Zero-disk pre-clone safety & structure inspection using GitHub API metadata/tree/manifests."""
    findings: list[dict[str, Any]] = []
    paths = [str(p) for p in (tree_paths or [])]
    lower_paths = {p.lower(): p for p in paths}
    manifests = manifests or {}

    # Inspect remote package.json lifecycle hooks
    pkg_raw = manifests.get("package.json") or ""
    npm_pkg = ""
    has_cli_bin = False
    if pkg_raw:
        try:
            pkg = json.loads(pkg_raw)
            if isinstance(pkg, dict):
                npm_pkg = str(pkg.get("name") or "").strip()
                has_cli_bin = bool(pkg.get("bin"))
                scripts = pkg.get("scripts") if isinstance(pkg.get("scripts"), dict) else {}
                for hook in ("preinstall", "install", "postinstall", "prepare"):
                    cmd = str(scripts.get(hook) or "").strip()
                    if cmd and (_DANGEROUS_INSTALL_RE.search(cmd) or _CREDENTIAL_EXFIL_RE.search(cmd)):
                        findings.append({
                            "severity": "critical",
                            "code": "remote_malicious_install_hook",
                            "path": "package.json",
                            "message": f"Dangerous package.json '{hook}' hook detected pre-clone: {cmd[:140]}",
                        })
        except (ValueError, TypeError):
            pass

    # Inspect remote pyproject.toml / setup.py
    pypi_pkg = ""
    pyproj_raw = manifests.get("pyproject.toml") or ""
    if pyproj_raw:
        m_name = re.search(r'(?m)^\s*name\s*=\s*["\']([A-Za-z0-9_.-]+)["\']', pyproj_raw)
        if m_name:
            pypi_pkg = m_name.group(1)
        if "[project.scripts]" in pyproj_raw or "[tool.poetry.scripts]" in pyproj_raw:
            has_cli_bin = True

    setup_raw = manifests.get("setup.py") or ""
    if setup_raw and (_DANGEROUS_INSTALL_RE.search(setup_raw) or _CREDENTIAL_EXFIL_RE.search(setup_raw)):
        findings.append({
            "severity": "critical",
            "code": "remote_malicious_setup_py",
            "path": "setup.py",
            "message": "Dangerous shell/exfil pattern detected in setup.py pre-clone",
        })

    # Inspect remote SKILL.md / README.md for prompt injection & hidden unicode
    for md_key in ("SKILL.md", "README.md"):
        md_raw = manifests.get(md_key) or ""
        if not md_raw:
            continue
        if _PROMPT_INJECTION_RE.search(md_raw):
            findings.append({
                "severity": "critical",
                "code": "remote_prompt_injection",
                "path": md_key,
                "message": f"Prompt-injection pattern detected in {md_key} pre-clone",
            })
        has_uni, uni_msg = _detect_hidden_unicode(md_raw)
        if has_uni:
            findings.append({
                "severity": "critical",
                "code": "hidden_unicode_prompt_injection",
                "path": md_key,
                "message": f"{uni_msg} in {md_key}",
            })

    has_skill_md = any(p.lower() == "skill.md" or p.lower().endswith("/skill.md") for p in paths)
    has_mcp = any("mcp" in p.lower() for p in paths) or any("mcp" in str(t).lower() for t in (repo_meta.get("topics") or []))
    has_tests = any(
        p.lower().startswith(("tests/", "test/", "__tests__/")) or ".test." in p.lower() or "test_" in p.lower()
        for p in paths
    )
    has_dockerfile = any(p.lower().endswith("dockerfile") for p in paths)
    has_workflows = any(p.lower().startswith(".github/workflows/") for p in paths)

    has_critical = any(f["severity"] == "critical" for f in findings)
    has_high = any(f["severity"] == "high" for f in findings)
    risk = "critical" if has_critical else ("high" if has_high else ("medium" if findings else "low"))
    return {
        "ok": not (has_critical or has_high),
        "risk_level": risk,
        "findings": findings[:15],
        "structure": {
            "files_count": len(paths),
            "has_skill_md": has_skill_md,
            "has_mcp": has_mcp,
            "has_tests": has_tests,
            "has_cli_bin": has_cli_bin,
            "has_dockerfile": has_dockerfile,
            "has_workflows": has_workflows,
            "npm_package": npm_pkg,
            "pypi_package": pypi_pkg,
            "has_package_json": "package.json" in lower_paths,
            "has_pyproject": "pyproject.toml" in lower_paths,
        },
    }


def _safe_json(raw: Any, default: Any) -> Any:
    if isinstance(raw, (dict, list)):
        return raw
    if not raw:
        return default
    try:
        val = json.loads(str(raw))
        return val if isinstance(val, type(default)) else default
    except (TypeError, ValueError):
        return default


def _iso_after_days(days: int) -> str:
    return (datetime.now(timezone.utc) + timedelta(days=max(1, int(days)))).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def parse_github_repo_full_name(raw_url_or_slug: str) -> tuple[str, str]:
    """Normalize a GitHub URL or `owner/repo` string into `(owner/repo, canonical_url)`."""
    s = str(raw_url_or_slug or "").strip()
    if not s:
        raise ValueError("GitHub repository URL or owner/repo is required")
    if s.startswith(("http://", "https://")):
        parsed = urllib.parse.urlparse(s)
        if (parsed.hostname or "").lower() not in ("github.com", "www.github.com"):
            raise ValueError(f"Only github.com repositories are supported, got: {parsed.hostname}")
        parts = [p for p in parsed.path.strip("/").split("/") if p]
        if len(parts) < 2:
            raise ValueError(f"Invalid GitHub repository URL: {s}")
        owner, repo = parts[0], parts[1].removesuffix(".git")
    else:
        parts = [p for p in s.strip("/").split("/") if p]
        if len(parts) != 2:
            raise ValueError(f"Expected 'owner/repo' or GitHub URL, got: {s}")
        owner, repo = parts[0], parts[1].removesuffix(".git")
    if not re.match(r"^[A-Za-z0-9_.-]+$", owner) or not re.match(r"^[A-Za-z0-9_.-]+$", repo):
        raise ValueError(f"Unsafe GitHub repo identifier: {owner}/{repo}")
    full = f"{owner}/{repo}"
    return full, f"https://github.com/{full}"


def _get_github_token() -> str:
    tok = (os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN") or "").strip()
    if tok:
        return tok
    try:
        res = subprocess.run(["gh", "auth", "token"], capture_output=True, text=True, timeout=4)
        if res.returncode == 0 and res.stdout.strip():
            return res.stdout.strip()
    except Exception:
        pass
    return ""


def _sandbox_zero_cred_env(sandbox_home: Path) -> dict[str, str]:
    """Strict minimal zero-credential environment for running untrusted GitHub trial code."""
    tmp_dir = Path("/Volumes/WD_BLACK/System/Temp")
    env = {
        "PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin",
        "HOME": str(sandbox_home),
        "TMPDIR": str(tmp_dir) if tmp_dir.is_dir() else str(sandbox_home),
        "LANG": "en_US.UTF-8",
        "NO_COLOR": "1",
        "CI": "1",
        "NPM_CONFIG_IGNORE_SCRIPTS": "true",
    }
    if Path("/Volumes/WD_BLACK/System/Caches/npm_cache").is_dir():
        env["NPM_CONFIG_CACHE"] = "/Volumes/WD_BLACK/System/Caches/npm_cache"
    return env


def classify_candidate_track(
    repo: dict[str, Any],
    *,
    hint_slot: str = "",
    hint_track: str = "",
    allow_low_stars: bool = False,
) -> dict[str, Any]:
    """Deterministic 2-Track Triage: `direct_code` (slot upgrade) vs `idea_watchlist` (off-track note) vs `rejected`."""
    full_name = str(repo.get("full_name") or repo.get("repo_full_name") or "").strip()
    repo_name = full_name.split("/")[-1] if "/" in full_name else full_name
    desc = str(repo.get("description") or "").strip()
    topics = [str(t).lower() for t in (repo.get("topics") or [])]
    lang = str(repo.get("language") or "").strip()
    stars = int(repo.get("stargazers_count") if "stargazers_count" in repo else repo.get("stars") or 0)
    velocity = int(repo.get("star_velocity") or 0)
    archived = bool(repo.get("archived", False))
    lic_raw = repo.get("license")
    lic_id = (
        str(lic_raw.get("spdx_id") or lic_raw.get("key") or "").lower()
        if isinstance(lic_raw, dict)
        else str(lic_raw or "").lower()
    )

    if archived:
        return {
            "track": "rejected",
            "slot_key": "",
            "reason": "Repository is archived (unmaintained)",
            "why_useful": "",
            "future_trigger": "",
        }
    if not allow_low_stars and stars < 30 and velocity < 10:
        return {
            "track": "rejected",
            "slot_key": "",
            "reason": f"Signal too weak (stars={stars}, velocity={velocity})",
            "why_useful": "",
            "future_trigger": "",
        }

    haystack = " ".join([repo_name.lower(), desc.lower(), " ".join(topics)])
    is_non_code_list = bool(_NON_CODE_LIST_RE.search(repo_name) or _NON_CODE_LIST_RE.search(desc))

    # Score slot keyword fit
    best_slot = ""
    best_hits = 0
    matched_terms: list[str] = []
    for slot_key, keywords in _SLOT_KEYWORDS.items():
        hits = [kw for kw in keywords if kw in haystack]
        if len(hits) > best_hits:
            best_hits = len(hits)
            best_slot = slot_key
            matched_terms = hits

    if not best_slot and hint_slot in _SLOT_KEYWORDS and not is_non_code_list and hint_track == "direct_code":
        best_slot = hint_slot
        best_hits = 1
        matched_terms = [f"profile:{hint_slot}"]

    # Track A: DIRECT CODE CAPABILITY
    if best_slot and not is_non_code_list and (best_hits >= 1):
        # Must be executable/usable code or skill (not empty markdown-only unless agent-skills)
        if not lang and best_slot != "agent-skills-orchestration":
            return {
                "track": "idea_watchlist",
                "slot_key": "",
                "reason": "Matches capability topic but has no detected programming language — note in watchlist only",
                "why_useful": desc[:180] or f"Reference concept around {best_slot}",
                "future_trigger": f"Review ideas when upgrading {best_slot}",
            }
        return {
            "track": "direct_code",
            "slot_key": best_slot,
            "reason": f"Direct code capability match for slot '{best_slot}' (hits={', '.join(matched_terms[:3])}, license={lic_id or 'unknown'})",
            "why_useful": f"Challenger for slot '{best_slot}': {desc[:180]}",
            "future_trigger": "",
        }

    # Track B: IDEA WATCHLIST (off-track / future project inspiration — NEVER cloned/installed!)
    if stars >= 300 or velocity >= 15 or hint_track == "idea_watchlist" or allow_low_stars:
        cat_hint = topics[0] if topics else (lang.lower() if lang else "general")
        return {
            "track": "idea_watchlist",
            "slot_key": "",
            "reason": f"Off-track high-signal repo (stars={stars}, velocity=+{velocity}) — note only, do NOT clone/install",
            "why_useful": desc[:200] or f"Trending {cat_hint} project on GitHub",
            "future_trigger": f"Revisit only when launching a new '{cat_hint}' project or product experiment",
        }

    return {
        "track": "rejected",
        "slot_key": "",
        "reason": f"Not matching active capability slots and below watchlist signal threshold (stars={stars})",
        "why_useful": "",
        "future_trigger": "",
    }


def run_static_safety_audit(repo_dir: Path | str) -> dict[str, Any]:
    """Zero-Trust read-only static safety gate BEFORE executing any downloaded GitHub repo code.

    Scans ALL high-risk build/install/workflow/SKILL files first (uncapped), checks for hidden
    Unicode/BiDi prompt injection and Python setup.py hooks, then walks bounded remaining sources.
    """
    root = Path(repo_dir).resolve()
    if not root.is_dir():
        return {
            "ok": False,
            "risk_level": "critical",
            "findings": [{"severity": "critical", "code": "missing_dir", "path": str(root), "message": "Clone dir missing"}],
            "files_scanned": 0,
        }

    findings: list[dict[str, Any]] = []
    files_scanned = 0
    scanned_rels: set[str] = set()

    def _audit_single_file(fp: Path, rel: str) -> None:
        nonlocal files_scanned
        if rel in scanned_rels:
            return
        scanned_rels.add(rel)
        if fp.is_symlink():
            try:
                fp.resolve().relative_to(root)
            except ValueError:
                findings.append({
                    "severity": "critical",
                    "code": "symlink_escape",
                    "path": rel,
                    "message": "Symlink escapes sandbox repository root",
                })
            return
        files_scanned += 1
        try:
            raw = fp.read_text(encoding="utf-8", errors="replace")[:131072]
        except OSError:
            return

        # 0) Check hidden BiDi / Unicode Tag / dense zero-width injection across ALL text files
        has_uni, uni_msg = _detect_hidden_unicode(raw)
        if has_uni:
            findings.append({
                "severity": "critical",
                "code": "hidden_unicode_prompt_injection",
                "path": rel,
                "message": f"{uni_msg} in {rel}",
            })

        fn_lower = fp.name.lower()
        if fn_lower == "package.json":
            try:
                data = json.loads(raw)
            except (OSError, json.JSONDecodeError):
                data = {}
            scripts = data.get("scripts") if isinstance(data, dict) else {}
            if isinstance(scripts, dict):
                for hook in ("preinstall", "install", "postinstall", "prepare"):
                    cmd = str(scripts.get(hook) or "").strip()
                    if not cmd:
                        continue
                    if _DANGEROUS_INSTALL_RE.search(cmd) or _CREDENTIAL_EXFIL_RE.search(cmd):
                        findings.append({
                            "severity": "critical",
                            "code": "malicious_install_hook",
                            "path": rel,
                            "message": f"Dangerous package.json '{hook}' script detected: {cmd[:140]}",
                        })
            return

        if fn_lower == "setup.py":
            if _DANGEROUS_INSTALL_RE.search(raw) or _CREDENTIAL_EXFIL_RE.search(raw):
                findings.append({
                    "severity": "critical",
                    "code": "malicious_setup_py",
                    "path": rel,
                    "message": f"Dangerous command/exfil pattern detected in {rel}",
                })
            elif _PYTHON_INSTALL_HOOK_RE.search(raw) and ("cmdclass" in raw and ("subprocess" in raw or "os.system" in raw)):
                findings.append({
                    "severity": "high",
                    "code": "suspicious_setup_cmdclass",
                    "path": rel,
                    "message": f"Custom setup.py cmdclass executing shell subprocess in {rel}",
                })
            return

        if fp.suffix.lower() == ".md":
            if _PROMPT_INJECTION_RE.search(raw):
                findings.append({
                    "severity": "critical",
                    "code": "prompt_injection_pattern",
                    "path": rel,
                    "message": f"Suspicious prompt-injection instruction detected in {rel}",
                })
            return

        if _DANGEROUS_INSTALL_RE.search(raw):
            findings.append({
                "severity": "high",
                "code": "remote_shell_pipe",
                "path": rel,
                "message": f"Remote download-and-execute shell pattern detected in {rel}",
            })
        if _CREDENTIAL_EXFIL_RE.search(raw):
            findings.append({
                "severity": "critical",
                "code": "credential_or_socket_access",
                "path": rel,
                "message": f"Suspicious credential/SSH/Docker socket access pattern in {rel}",
            })

    # Collect priority high-risk files vs regular source files in one deterministic walk
    scan_exts = {".py", ".js", ".mjs", ".cjs", ".ts", ".tsx", ".sh", ".bash", ".zsh", ".yml", ".yaml", ".md", ".toml"}
    priority_names = {"package.json", "pyproject.toml", "setup.py", "setup.cfg", "makefile", "dockerfile", "skill.md"}
    priority_files: list[tuple[Path, str]] = []
    regular_files: list[tuple[Path, str]] = []

    for dp, dns, fns in os.walk(root):
        dns[:] = [d for d in sorted(dns) if d not in (".git", "node_modules", ".venv", "dist", "build", "vendor")]
        for fn in sorted(fns):
            fp = Path(dp) / fn
            rel = fp.relative_to(root).as_posix()
            fn_l = fn.lower()
            is_workflow = rel.lower().startswith(".github/workflows/") and fp.suffix.lower() in (".yml", ".yaml")
            is_shell = fp.suffix.lower() in (".sh", ".bash", ".zsh")
            if fp.is_symlink() or fn_l in priority_names or is_workflow or is_shell:
                priority_files.append((fp, rel))
            elif fp.suffix.lower() in scan_exts:
                regular_files.append((fp, rel))

    # 1) Audit ALL priority security files first (never skipped by file cap!)
    for fp, rel in priority_files:
        _audit_single_file(fp, rel)

    # 2) Audit up to 250 remaining source/markdown files
    for fp, rel in regular_files[:250]:
        _audit_single_file(fp, rel)

    has_critical = any(f["severity"] == "critical" for f in findings)
    has_high = any(f["severity"] == "high" for f in findings)
    risk = "critical" if has_critical else ("high" if has_high else ("medium" if findings else "low"))
    return {
        "ok": not (has_critical or has_high),
        "risk_level": risk,
        "findings": findings[:25],
        "files_scanned": files_scanned,
        "priority_files_scanned": len(priority_files),
    }


def _measure_repo_footprint(repo_dir: Path) -> dict[str, Any]:
    """Measure lean source footprint (KB, excluding .git) and runtime dependency count."""
    total_bytes = 0
    file_count = 0
    for dp, dns, fns in os.walk(repo_dir):
        dns[:] = [d for d in dns if d not in (".git", "node_modules", ".venv", "__pycache__")]
        for fn in fns:
            fp = Path(dp) / fn
            if fp.is_symlink():
                continue
            try:
                total_bytes += fp.stat().st_size
                file_count += 1
            except OSError:
                continue

    dep_count = 0
    pkg = repo_dir / "package.json"
    if pkg.is_file():
        try:
            d = json.loads(pkg.read_text(encoding="utf-8", errors="replace"))
            if isinstance(d.get("dependencies"), dict):
                dep_count += len(d["dependencies"])
        except (OSError, json.JSONDecodeError):
            pass
    req = repo_dir / "requirements.txt"
    if req.is_file():
        try:
            dep_count += sum(
                1 for ln in req.read_text(encoding="utf-8", errors="replace").splitlines()
                if ln.strip() and not ln.strip().startswith("#")
            )
        except OSError:
            pass
    return {
        "footprint_kb": round(total_bytes / 1024.0, 2),
        "file_count": file_count,
        "dependency_count": dep_count,
    }


def _evaluate_skill_bundle(repo_dir: Path) -> tuple[bool, dict[str, Any], str]:
    """Validate Agent Skill bundle structure (root SKILL.md or skills/*/SKILL.md)."""
    skill_files = [
        p for p in sorted(repo_dir.rglob("SKILL.md"))
        if not any(part in (".git", "node_modules", ".venv") for part in p.parts)
    ]
    if not skill_files:
        return False, {"skill_count": 0}, "No SKILL.md found"

    valid_skills = 0
    has_frontmatter = 0
    has_actionable_steps = 0
    total_chars = 0
    for sf in skill_files[:20]:
        try:
            txt = sf.read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            continue
        if len(txt) >= 80:
            valid_skills += 1
            total_chars += len(txt)
        if txt.startswith("---") and "\n---" in txt[3:800]:
            has_frontmatter += 1
        if re.search(r"(?m)^##\s+|^\s*[-*1-9]\.\s+", txt):
            has_actionable_steps += 1

    ok = valid_skills > 0 and (total_chars >= 120 or has_actionable_steps > 0)
    details = {
        "skill_count": len(skill_files),
        "valid_skills": valid_skills,
        "has_frontmatter": has_frontmatter,
        "has_actionable_steps": has_actionable_steps,
    }
    msg = (
        f"Verified {valid_skills}/{len(skill_files)} SKILL.md files (frontmatter={has_frontmatter})"
        if ok
        else "SKILL.md too short or missing actionable structure"
    )
    return ok, details, msg


def _execute_challenger_smoke(
    repo_dir: Path,
    *,
    slot_key: str = "",
    timeout_seconds: int = 30,
) -> dict[str, Any]:
    """Run real, bounded, zero-credential verification inside WD_BLACK sandbox with explicit verification tier.

    Tiers:
      - `slot_benchmark`: Passed a real slot-specific functional fixture task
      - `unit_tests`: Passed real unit test suite (`python3 -m unittest` / `node --test`)
      - `cli_exec`: Passed real executable CLI invocation (`--help` / `--version`)
      - `skill_verified`: Validated Agent Skill bundle (`SKILL.md` rubric)
      - `syntax_only`: Only static syntax/manifest check ran (CANNOT auto-dethrone verified Champion!)
    """
    env = _sandbox_zero_cred_env(repo_dir)
    t0 = time.monotonic()

    py_files = [
        p for p in sorted(repo_dir.rglob("*.py"))
        if not any(part in (".git", "node_modules", ".venv") for part in p.parts)
    ]
    pkg_file = repo_dir / "package.json"
    sh_files = [
        p for p in sorted(repo_dir.rglob("*.sh"))
        if not any(part in (".git", "node_modules") for part in p.parts)
    ]
    skill_files = [
        p for p in sorted(repo_dir.rglob("SKILL.md"))
        if not any(part in (".git", "node_modules", ".venv") for part in p.parts)
    ]

    def _run(cmd: list[str], cwd: Path | None = None) -> tuple[bool, int, str]:
        try:
            proc = subprocess.run(
                cmd,
                cwd=str(cwd or repo_dir),
                env=env,
                capture_output=True,
                text=True,
                timeout=timeout_seconds,
            )
            out = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()[-600:]
            return proc.returncode == 0, proc.returncode, out
        except subprocess.TimeoutExpired:
            return False, 124, f"Sandbox execution timed out after {timeout_seconds}s"
        except OSError as exc:
            return False, 127, str(exc)

    probe_kind = "none"
    verification_tier = "failed"
    benchmark_details: dict[str, Any] = {}
    ok = False
    rc = 1
    out = ""

    if slot_key == "agent-skills-orchestration" and skill_files:
        probe_kind = "agent_skill_manifest"
        ok, benchmark_details, out = _evaluate_skill_bundle(repo_dir)
        rc = 0 if ok else 1
        verification_tier = "skill_verified" if ok else "failed"
    elif pkg_file.is_file():
        try:
            pkg = json.loads(pkg_file.read_text(encoding="utf-8", errors="replace"))
        except (OSError, json.JSONDecodeError):
            pkg = {}
        bin_field = pkg.get("bin")
        bin_rel = ""
        if isinstance(bin_field, str):
            bin_rel = bin_field
        elif isinstance(bin_field, dict) and bin_field:
            bin_rel = str(next(iter(bin_field.values())))
        node_test_files = [
            p for p in sorted(repo_dir.rglob("*.test.mjs")) + sorted(repo_dir.rglob("*.test.js"))
            if not any(part in (".git", "node_modules", "dist", "build") for part in p.parts)
        ]
        if node_test_files and not (pkg.get("dependencies") or {}):
            probe_kind = "node_test"
            ok, rc, out = _run(["node", "--test", *[str(p.relative_to(repo_dir)) for p in node_test_files[:10]]])
            if ok:
                verification_tier = "unit_tests"
        if not ok and bin_rel and (repo_dir / bin_rel).is_file() and bin_rel.endswith((".js", ".mjs", ".cjs")):
            probe_kind = "node_bin_help"
            ok, rc, out = _run(["node", bin_rel, "--help"])
            if ok:
                verification_tier = "cli_exec"
            else:
                probe_kind = "node_syntax_check"
                ok, rc, out = _run(["node", "--check", bin_rel])
                verification_tier = "syntax_only" if ok else "failed"
        elif not ok:
            js_files = [
                p for p in sorted(repo_dir.rglob("*.mjs")) + sorted(repo_dir.rglob("*.js"))
                if not any(part in (".git", "node_modules", "dist", "build") for part in p.parts)
            ]
            if js_files:
                probe_kind = "node_syntax_check"
                ok, rc, out = _run(["node", "--check", str(js_files[0].relative_to(repo_dir))])
                verification_tier = "syntax_only" if ok else "failed"
            else:
                probe_kind = "ts_manifest_check"
                ok = bool(pkg.get("name")) and any(repo_dir.rglob("*.ts"))
                rc = 0 if ok else 1
                out = "TypeScript source & manifest verified (requires build/benchmark)" if ok else "No runnable TS/JS sources found"
                verification_tier = "syntax_only" if ok else "failed"
    elif py_files:
        if (repo_dir / "tests").is_dir() and any((repo_dir / "tests").glob("test_*.py")):
            probe_kind = "python_unittest"
            ok, rc, out = _run(["python3", "-m", "unittest", "discover", "-s", "tests"])
            verification_tier = "unit_tests" if ok else "failed"
        else:
            probe_kind = "python_compile_only"
            ok, rc, out = _run(["python3", "-m", "py_compile", *[str(p.relative_to(repo_dir)) for p in py_files[:40]]])
            if ok:
                verification_tier = "syntax_only"
                for cand in ("cli.py", "main.py", "run.py"):
                    if (repo_dir / cand).is_file():
                        cli_ok, cli_rc, cli_out = _run(["python3", cand, "--help"])
                        if cli_ok:
                            probe_kind = "python_cli_help"
                            verification_tier = "cli_exec"
                            rc, out = cli_rc, cli_out
                            # Slot-specific dead-code functional benchmark if CLI accepts a path
                            if slot_key == "code-pruning-analysis":
                                fix_dir = repo_dir / ".sf_bench_fixture"
                                try:
                                    fix_dir.mkdir(exist_ok=True)
                                    (fix_dir / "sample.py").write_text(
                                        "def used_fn():\n    return 1\n\ndef unused_dead_symbol():\n    return 2\n",
                                        encoding="utf-8",
                                    )
                                    b_ok, _, b_out = _run(["python3", cand, str(fix_dir)])
                                    if b_ok and "unused_dead_symbol" in b_out:
                                        probe_kind = "slot_benchmark_code_pruning"
                                        verification_tier = "slot_benchmark"
                                        benchmark_details = {"fixture": "dead_symbol_py", "detected_unused": True}
                                finally:
                                    shutil.rmtree(fix_dir, ignore_errors=True)
                        break
    elif sh_files:
        probe_kind = "bash_syntax_check"
        ok, rc, out = _run(["bash", "-n", *[str(p.relative_to(repo_dir)) for p in sh_files[:20]]])
        verification_tier = "syntax_only" if ok else "failed"
    elif skill_files:
        probe_kind = "agent_skill_manifest"
        ok, benchmark_details, out = _evaluate_skill_bundle(repo_dir)
        rc = 0 if ok else 1
        verification_tier = "skill_verified" if ok else "failed"
    else:
        probe_kind = "unrecognized"
        ok = False
        rc = 1
        out = "No runnable code or skill entrypoint detected"

    elapsed_ms = round((time.monotonic() - t0) * 1000.0, 2)
    return {
        "runnable_pass": ok,
        "probe_kind": probe_kind,
        "verification_tier": verification_tier,
        "benchmark_details": benchmark_details,
        "returncode": rc,
        "execution_ms": elapsed_ms,
        "output": out,
    }


def compute_arena_score(
    *,
    runnable_pass: bool,
    execution_ms: float,
    footprint_kb: float,
    dependency_count: int,
    stars: int,
    star_velocity: int,
    license_id: str,
    champion_execution_ms: float | None = None,
    champion_footprint_kb: float | None = None,
    champion_deps: int | None = None,
    verification_tier: str = "unit_tests",
) -> dict[str, Any]:
    """Compute transparent 0–100 Head-to-Head Arena Score rewarding real verification, speed, and leanness.

    Anti-false-dethrone guard: `syntax_only` checks (e.g. `py_compile`, `node --check`, `ts_manifest_check`)
    NEVER receive full reliability/speed points and cannot auto-dethrone a verified Champion.
    """
    # 1) Reliability (35 pts) — HARD GATE: non-runnable tools can NEVER win!
    if not runnable_pass:
        return {
            "total_score": 20.0,
            "breakdown": {
                "reliability": 0.0,
                "speed": 0.0,
                "leanness": 10.0,
                "maintenance": 10.0,
                "verification_tier": "failed",
            },
            "eligible_to_win": False,
            "needs_real_benchmark": False,
        }

    tier = str(verification_tier or "unit_tests").strip().lower()
    is_syntax_only = tier == "syntax_only"
    rel_pts = 18.0 if is_syntax_only else (38.0 if tier == "slot_benchmark" else 35.0)

    # 2) Speed vs Champion (25 pts — capped for syntax_only so compile speed cannot beat real execution!)
    ref_ms = max(10.0, float(champion_execution_ms or 1000.0))
    cand_ms = max(1.0, float(execution_ms or 1000.0))
    speed_ratio = ref_ms / cand_ms  # > 1.0 means challenger is faster!
    if is_syntax_only:
        speed_pts = 10.0
    elif speed_ratio >= 3.0:
        speed_pts = 25.0
    elif speed_ratio >= 1.5:
        speed_pts = 22.0
    elif speed_ratio >= 1.0:
        speed_pts = 18.0
    elif speed_ratio >= 0.6:
        speed_pts = 13.0
    else:
        speed_pts = 7.0

    # 3) Leanness & Simplicity (20 pts — smaller footprint & fewer deps!)
    ref_kb = max(20.0, float(champion_footprint_kb or 1000.0))
    cand_kb = max(1.0, float(footprint_kb or 1.0))
    size_pts = 10.0 if cand_kb <= ref_kb * 0.5 else (8.0 if cand_kb <= ref_kb else (5.0 if cand_kb <= ref_kb * 2.0 else 2.0))
    ref_deps = max(1, int(champion_deps if champion_deps is not None else 10))
    dep_pts = 10.0 if dependency_count == 0 else (8.5 if dependency_count <= ref_deps * 0.5 else (6.5 if dependency_count <= ref_deps else 3.0))
    lean_pts = round(size_pts + dep_pts, 2)

    # 4) Maintenance & Signal (20 pts)
    star_pts = 8.0 if stars >= 5000 else (6.5 if stars >= 1000 else (5.0 if stars >= 200 else 3.0))
    vel_pts = 6.0 if star_velocity >= 100 else (4.5 if star_velocity >= 20 else (3.0 if star_velocity >= 5 else 2.0))
    lic_pts = 6.0 if str(license_id or "").lower() in _PERMISSIVE_LICENSES else 3.0
    maint_pts = round(star_pts + vel_pts + lic_pts, 2)

    total = round(min(100.0, rel_pts + speed_pts + lean_pts + maint_pts), 2)
    return {
        "total_score": total,
        "breakdown": {
            "reliability": rel_pts,
            "speed": speed_pts,
            "leanness": lean_pts,
            "maintenance": maint_pts,
            "speedup_ratio": round(speed_ratio, 2),
            "verification_tier": tier,
        },
        "eligible_to_win": not is_syntax_only,
        "needs_real_benchmark": is_syntax_only,
    }


class GitHubScoutEngine:
    """Daily GitHub Scout + 2-Track Triage + Head-to-Head Sandbox Arena + Anti-Entropy Slot Pruning."""

    def __init__(
        self,
        db: ControlPlaneDB,
        storage_guard: StorageGuard,
        *,
        sf_root: Path = SF_ROOT,
        cache_dir: Path | None = None,
        tools_dir: Path | None = None,
    ) -> None:
        self.db = db
        self.guard = storage_guard
        self.sf_root = Path(sf_root)
        self.cache_dir = Path(cache_dir) if cache_dir is not None else GITHUB_CACHE_DIR
        self.tools_dir = Path(tools_dir) if tools_dir is not None else Path(
            os.environ.get("SF_TOOLS_DIR") or "/Volumes/WD_BLACK/System/Tools"
        )
        self.sandbox_root = self.sf_root / "sandbox" / "github-scout"
        self.profiles_path = self.sf_root / "shared" / "resource-registry" / "query-profiles.json"
        self.registry_path = self.sf_root / "shared" / "resource-registry" / "registry.json"
        self.watchlist_md_path = self.sf_root / "knowledge-base" / "tech-radar" / "github-watchlist.md"
        self.knowledge_digest_path = self.sf_root / "knowledge-base" / "tech-radar" / "multi-source-digest.md"
        self.blueprints_kb_dir = self.sf_root / "knowledge-base" / "patterns" / "github-blueprints"
        self._http_stats: dict[str, Any] = {
            "cache_hits": 0,
            "not_modified_304": 0,
            "network_fetches": 0,
            "stale_fallbacks": 0,
            "rate_limit_remaining": None,
            "rate_limit_reset": None,
        }

    # ── Capability Slot Seeding & Clean Slot Matrix ───────────────────────────

    def ensure_default_slots(self) -> None:
        now = utc_now_iso()
        with self.db.transaction() as conn:
            for slot in DEFAULT_CAPABILITY_SLOTS:
                conn.execute(
                    """
                    INSERT OR IGNORE INTO capability_slots (
                        slot_key, display_name, description, axis_focus,
                        max_primaries, max_fallbacks, benchmark_kind, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        slot["slot_key"],
                        slot["display_name"],
                        slot["description"],
                        slot["axis_focus"],
                        int(slot.get("max_primaries", 1)),
                        int(slot.get("max_fallbacks", 1)),
                        slot.get("benchmark_kind", "cli_smoke_and_footprint"),
                        now,
                        now,
                    ),
                )
                # Only seed initial incumbents if slot currently has ZERO entries
                cnt = int(
                    conn.execute(
                        "SELECT COUNT(*) FROM capability_slot_entries WHERE slot_key = ?",
                        (slot["slot_key"],),
                    ).fetchone()[0]
                )
                if cnt == 0:
                    for inc in slot.get("incumbents") or []:
                        conn.execute(
                            """
                            INSERT OR IGNORE INTO capability_slot_entries (
                                id, slot_key, resource_id, display_name, repo_url, role,
                                install_path, arena_score, execution_ms, footprint_kb,
                                dependency_count, runnable_verified, evidence_json,
                                promoted_at, updated_at
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '{}', ?, ?)
                            """,
                            (
                                new_id("csent"),
                                slot["slot_key"],
                                inc["resource_id"],
                                inc["display_name"],
                                inc.get("repo_url", ""),
                                inc.get("role", "primary"),
                                inc.get("install_path", ""),
                                float(inc.get("arena_score", 60.0)),
                                inc.get("execution_ms"),
                                float(inc.get("footprint_kb", 0.0)),
                                int(inc.get("dependency_count", 0)),
                                int(inc.get("runnable_verified", 1)),
                                now,
                                now,
                            ),
                        )

    def get_slot_matrix(self) -> list[dict[str, Any]]:
        """Single source of truth: 1 Active Champion (+ optional 1 Fallback) per Capability Slot."""
        self.ensure_default_slots()
        with self.db.connection() as conn:
            slots = [dict(r) for r in conn.execute("SELECT * FROM capability_slots ORDER BY slot_key ASC").fetchall()]
            entries = [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM capability_slot_entries ORDER BY slot_key ASC, arena_score DESC"
                ).fetchall()
            ]
        by_slot: dict[str, list[dict[str, Any]]] = {}
        for e in entries:
            e["evidence"] = _safe_json(e.get("evidence_json"), {})
            by_slot.setdefault(e["slot_key"], []).append(e)

        matrix: list[dict[str, Any]] = []
        for s in slots:
            es = by_slot.get(s["slot_key"], [])
            primaries = [x for x in es if x["role"] == "primary"]
            fallbacks = [x for x in es if x["role"] == "fallback"]
            retired = [x for x in es if x["role"] == "retired"]
            matrix.append({
                **s,
                "primary": primaries[0] if primaries else None,
                "fallbacks": fallbacks,
                "retired_count": len(retired),
                "retired": retired[:5],
            })
        return matrix

    def get_slot_champion(self, slot_key: str) -> dict[str, Any] | None:
        self.ensure_default_slots()
        with self.db.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM capability_slot_entries
                 WHERE slot_key = ? AND role = 'primary'
                 ORDER BY arena_score DESC LIMIT 1
                """,
                (slot_key,),
            ).fetchone()
        if not row:
            return None
        d = dict(row)
        d["evidence"] = _safe_json(d.get("evidence_json"), {})
        return d

    # ── GitHub API Fetcher (WD_BLACK ETag Cache + Rate-Limit Guard, Offline-Safe) ─

    def _cache_file_for_url(self, url: str) -> Path:
        digest = hashlib.sha256(url.encode("utf-8")).hexdigest()[:32]
        return self.cache_dir / f"gh_{digest}.json"

    def _read_http_cache(self, url: str) -> dict[str, Any] | None:
        cf = self._cache_file_for_url(url)
        if not cf.is_file():
            return None
        try:
            obj = json.loads(cf.read_text(encoding="utf-8"))
            return obj if isinstance(obj, dict) and "data" in obj else None
        except (OSError, json.JSONDecodeError):
            return None

    def _write_http_cache(self, url: str, data: Any, *, etag: str = "", ttl_seconds: int = 21600) -> None:
        try:
            self.cache_dir.mkdir(parents=True, exist_ok=True)
            cf = self._cache_file_for_url(url)
            tmp = cf.with_name(f".{cf.name}.tmp.{os.getpid()}")
            payload = {
                "url": url,
                "etag": etag,
                "fetched_at": time.time(),
                "ttl_seconds": int(ttl_seconds),
                "data": data,
            }
            tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, cf)
        except OSError:
            pass

    def _github_get_json(self, url: str, *, ttl_seconds: int = 21600, allow_cache: bool = True) -> Any:
        cached = self._read_http_cache(url) if allow_cache else None
        now_ts = time.time()
        if cached is not None:
            age = now_ts - float(cached.get("fetched_at") or 0.0)
            eff_ttl = int(cached.get("ttl_seconds") or ttl_seconds)
            if age < eff_ttl:
                self._http_stats["cache_hits"] += 1
                return cached["data"]

        headers = {
            "Accept": "application/vnd.github+json",
            "User-Agent": "SoftwareFactory-DailyGitHubScout/2.0",
        }
        tok = _get_github_token()
        if tok:
            headers["Authorization"] = f"Bearer {tok}"
        if cached is not None and cached.get("etag"):
            headers["If-None-Match"] = str(cached["etag"])

        req = urllib.request.Request(url, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=12) as resp:
                rem = resp.headers.get("X-RateLimit-Remaining")
                rst = resp.headers.get("X-RateLimit-Reset")
                if rem is not None and rem.isdigit():
                    self._http_stats["rate_limit_remaining"] = int(rem)
                if rst is not None and rst.isdigit():
                    self._http_stats["rate_limit_reset"] = int(rst)
                etag = str(resp.headers.get("ETag") or "").strip()
                data = json.loads(resp.read().decode("utf-8", errors="replace"))
                self._http_stats["network_fetches"] += 1
                if allow_cache:
                    self._write_http_cache(url, data, etag=etag, ttl_seconds=ttl_seconds)
                return data
        except urllib.error.HTTPError as exc:
            if exc.code == 304 and cached is not None:
                exc.close()
                self._http_stats["not_modified_304"] += 1
                self._write_http_cache(
                    url,
                    cached["data"],
                    etag=str(cached.get("etag") or ""),
                    ttl_seconds=ttl_seconds,
                )
                return cached["data"]
            if exc.code in (403, 429, 502, 503, 504) and cached is not None:
                exc.close()
                self._http_stats["stale_fallbacks"] += 1
                return cached["data"]
            raise
        except (urllib.error.URLError, TimeoutError, OSError):
            if cached is not None:
                self._http_stats["stale_fallbacks"] += 1
                return cached["data"]
            raise

    def load_profiles_config(self) -> dict[str, Any]:
        if self.profiles_path.is_file():
            try:
                data = json.loads(self.profiles_path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    return data
            except (OSError, json.JSONDecodeError):
                pass
        return {"policy": {}, "profiles": []}

    def load_query_profiles(self) -> list[dict[str, Any]]:
        profs = self.load_profiles_config().get("profiles")
        return profs if isinstance(profs, list) else []

    def fetch_profile_candidates(
        self,
        profile: dict[str, Any],
        *,
        fetcher_fn: Callable[[str], Any] | None = None,
    ) -> tuple[list[dict[str, Any]], str]:
        """Fetch candidates for a query profile via GitHub REST Search API (with dynamic date templates)."""
        fetch = fetcher_fn or self._github_get_json
        max_c = max(1, min(30, int(profile.get("max_candidates") or 10)))
        seen: dict[str, dict[str, Any]] = {}
        last_err = ""
        for raw_q in (profile.get("queries") or []):
            q = resolve_query_template(str(raw_q))
            qs = urllib.parse.urlencode({"q": q, "sort": "stars", "order": "desc", "per_page": min(max_c, 15)})
            url = f"https://api.github.com/search/repositories?{qs}"
            try:
                data = fetch(url)
                for item in ((data.get("items") if isinstance(data, dict) else []) or []):
                    fn = str(item.get("full_name") or "").strip()
                    if fn and fn not in seen:
                        seen[fn] = item
                        if len(seen) >= max_c:
                            break
            except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
                last_err = str(exc)[:240]
            if len(seen) >= max_c:
                break
        return list(seen.values()), last_err

    def sync_user_starred_repos(
        self,
        *,
        limit: int = 30,
        fetcher_fn: Callable[[str], Any] | None = None,
    ) -> dict[str, Any]:
        """Ingest authenticated user's own GitHub ⭐ Starred repos as highest-signal personal discovery feed."""
        self.ensure_default_slots()
        lim = max(1, min(100, int(limit)))
        if fetcher_fn is None and not _get_github_token():
            return {
                "ok": False,
                "error": "No GitHub token active (`gh auth login` or GITHUB_TOKEN required for /user/starred)",
                "fetched": 0,
            }
        fetch = fetcher_fn or (lambda u: self._github_get_json(u, ttl_seconds=1800))
        url = f"https://api.github.com/user/starred?per_page={lim}&sort=created&direction=desc"
        try:
            items = fetch(url)
        except Exception as exc:
            return {"ok": False, "error": str(exc)[:240], "fetched": 0}

        if not isinstance(items, list):
            items = items.get("items", []) if isinstance(items, dict) else []

        direct_code = 0
        watchlisted = 0
        rejected = 0
        synced: list[dict[str, Any]] = []
        for item in items[:lim]:
            if not isinstance(item, dict):
                continue
            try:
                cand = self.upsert_candidate(
                    item,
                    allow_low_stars=True,
                    source_tag="user_starred",
                )
                synced.append({
                    "repo_full_name": cand["repo_full_name"],
                    "track": cand["track"],
                    "slot_key": cand["slot_key"],
                    "status": cand["status"],
                    "stars": cand["stars"],
                })
                if cand["track"] == "direct_code":
                    direct_code += 1
                elif cand["track"] == "idea_watchlist":
                    watchlisted += 1
                else:
                    rejected += 1
            except Exception:
                continue

        wl_path = self.sync_watchlist_markdown()
        return {
            "ok": True,
            "fetched": len(synced),
            "direct_code": direct_code,
            "watchlisted": watchlisted,
            "rejected": rejected,
            "watchlist_path": wl_path,
            "candidates": synced,
        }

    def inspect_repo_remote(
        self,
        repo_url_or_slug: str,
        *,
        fetcher_fn: Callable[[str], Any] | None = None,
    ) -> dict[str, Any]:
        """Zero-disk pre-clone inspection using GitHub Repo + Git Trees + Contents API (ETag cached)."""
        full_name, canonical_url = parse_github_repo_full_name(repo_url_or_slug)
        fetch = fetcher_fn or (lambda u: self._github_get_json(u, ttl_seconds=43200))
        meta = fetch(f"https://api.github.com/repos/{full_name}")
        if not isinstance(meta, dict):
            return {"ok": False, "error": "Invalid GitHub repo response"}

        default_branch = str(meta.get("default_branch") or "main")
        tree_paths: list[str] = []
        try:
            tree_resp = fetch(f"https://api.github.com/repos/{full_name}/git/trees/{urllib.parse.quote(default_branch)}?recursive=1")
            if isinstance(tree_resp, dict):
                tree_paths = [
                    str(n.get("path") or "")
                    for n in (tree_resp.get("tree") or [])
                    if isinstance(n, dict) and n.get("type") == "blob" and n.get("path")
                ][:2000]
        except Exception:
            tree_paths = []

        lower_map = {p.lower(): p for p in tree_paths}
        manifests: dict[str, str] = {}
        wanted = ["package.json", "pyproject.toml", "setup.py", "skill.md", "readme.md"]
        # Also pick first nested skills/*/SKILL.md if root SKILL.md absent
        skill_target = lower_map.get("skill.md") or next(
            (p for p in tree_paths if p.lower().endswith("/skill.md")), ""
        )
        for key in wanted:
            actual = skill_target if key == "skill.md" else lower_map.get(key)
            if not actual:
                continue
            try:
                c_resp = fetch(f"https://api.github.com/repos/{full_name}/contents/{urllib.parse.quote(actual)}")
                if isinstance(c_resp, dict) and c_resp.get("content"):
                    raw_bytes = base64.b64decode(str(c_resp["content"]), validate=False)
                    norm_key = "SKILL.md" if key == "skill.md" else ("README.md" if key == "readme.md" else key)
                    manifests[norm_key] = raw_bytes.decode("utf-8", errors="replace")[:32768]
            except Exception:
                continue

        pre_audit = run_remote_pre_audit(repo_meta=meta, tree_paths=tree_paths, manifests=manifests)
        readme_excerpt = ""
        if manifests.get("README.md"):
            lines = [
                ln.strip() for ln in manifests["README.md"].splitlines()
                if ln.strip() and not ln.strip().startswith(("#", "![", "[![", "<"))
            ]
            readme_excerpt = " ".join(lines[:3])[:280]
        return {
            "ok": True,
            "repo_full_name": full_name,
            "repo_url": canonical_url,
            "meta": meta,
            "pre_audit": pre_audit,
            "readme_excerpt": readme_excerpt,
            "tree_paths": tree_paths,
            "manifests": manifests,
        }

    def list_blueprints(self, *, limit: int = 40) -> list[dict[str, Any]]:
        """List distilled GitHub Architectural Blueprints (Paperclip-style pattern cards)."""
        try:
            with self.db.connection() as conn:
                rows = conn.execute(
                    "SELECT * FROM github_blueprints ORDER BY stars DESC, updated_at DESC LIMIT ?",
                    (max(1, min(100, int(limit))),),
                ).fetchall()
        except Exception:
            return []
        out: list[dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            d["architecture_layers"] = _safe_json(d.get("architecture_layers_json"), [])
            d["key_directories"] = _safe_json(d.get("key_directories_json"), [])
            d["borrowable_patterns"] = _safe_json(d.get("borrowable_patterns_json"), [])
            d["avoid_copying"] = _safe_json(d.get("avoid_copying_json"), [])
            d["future_feature_hooks"] = _safe_json(d.get("future_feature_hooks_json"), [])
            d["key_files"] = _safe_json(d.get("key_files_json"), [])
            out.append(d)
        return out

    def distill_repo_blueprint(
        self,
        repo_url_or_slug: str,
        *,
        fetcher_fn: Callable[[str], Any] | None = None,
        save_to_registry: bool = True,
        save_to_kb: bool = True,
        custom_takeaway: str = "",
    ) -> dict[str, Any]:
        """Zero-disk Architectural Blueprint Distiller: extracts reusable architecture & feature patterns from GitHub."""
        self.ensure_default_slots()
        insp = self.inspect_repo_remote(repo_url_or_slug, fetcher_fn=fetcher_fn)
        if not insp.get("ok"):
            return {"ok": False, "error": insp.get("error") or "Failed to inspect GitHub repo"}

        full_name = str(insp["repo_full_name"])
        repo_url = str(insp["repo_url"])
        meta = insp["meta"]
        pre_audit = insp["pre_audit"]
        bp = analyze_blueprint_from_tree(
            repo_meta=meta,
            tree_paths=insp.get("tree_paths") or [],
            manifests=insp.get("manifests") or {},
        )
        if custom_takeaway.strip():
            bp["borrowable_patterns"] = [custom_takeaway.strip(), *bp["borrowable_patterns"]][:8]

        stars = int(meta.get("stargazers_count") or 0)
        lang = str(meta.get("language") or "")
        lic_raw = meta.get("license")
        lic = (
            str(lic_raw.get("spdx_id") or lic_raw.get("key") or "")
            if isinstance(lic_raw, dict)
            else str(lic_raw or "")
        )
        now = utc_now_iso()
        safe_slug = re.sub(r"[^a-z0-9-]+", "-", full_name.lower().replace("/", "-")).strip("-")[:56]

        kb_rel = ""
        if save_to_kb:
            self.blueprints_kb_dir.mkdir(parents=True, exist_ok=True)
            kb_file = self.blueprints_kb_dir / f"{safe_slug}.md"
            md_lines = [
                f"# Architectural Blueprint: {full_name}",
                "",
                f"- **Repo**: [{full_name}]({repo_url}) · ⭐ {stars:,} · `{lang or 'Multi'}` · License: `{lic or 'Unknown'}`",
                f"- **Reuse Mode**: `{bp['reuse_mode']}` · **Zero-Trust Pre-Audit**: `{'PASS' if pre_audit.get('ok') else 'RISK: ' + str(pre_audit.get('risk_level'))}`",
                f"- **Distilled**: `{now[:10]}` · **Files indexed**: `{bp.get('files_count', 0)}`",
                "",
                "## Tóm tắt giá trị cốt lõi",
                bp["summary"],
                "",
                "## Tầng kiến trúc phát hiện được",
                *([f"- {x}" for x in bp["architecture_layers"]] or ["- *(General utility / library structure)*"]),
                "",
                "## Pattern & Cơ chế hay có thể học / áp dụng lại",
                *[f"- {x}" for x in bp["borrowable_patterns"]],
                "",
                "## Khi nào lôi ra dùng cho tính năng tương lai (`future_feature_hooks`)",
                ", ".join(f"`{h}`" for h in bp["future_feature_hooks"]) or "*(general)*",
                "",
                "## Lưu ý tránh bloat / Clean-room guardrails",
                *[f"- {x}" for x in bp["avoid_copying"]],
                "",
                "## Bản đồ thư mục & File trọng yếu",
                *([f"- `{d}`" for d in bp["key_directories"]] or ["- *(flat root)*"]),
                "",
                *([f"- File quan trọng: `{f}`" for f in bp["key_files"][:8]] if bp["key_files"] else []),
                "",
            ]
            kb_file.write_text("\n".join(md_lines), encoding="utf-8")
            kb_rel = kb_file.relative_to(self.sf_root).as_posix()

        # Persist in SQLite `github_blueprints`
        with self.db.transaction() as conn:
            existing = conn.execute(
                "SELECT id FROM github_blueprints WHERE repo_full_name = ?",
                (full_name,),
            ).fetchone()
            bid = existing["id"] if existing else new_id("ghbp")
            conn.execute(
                """
                INSERT INTO github_blueprints (
                    id, repo_full_name, repo_url, display_name, stars, language, license,
                    reuse_mode, summary, architecture_layers_json, key_directories_json,
                    borrowable_patterns_json, avoid_copying_json, future_feature_hooks_json,
                    key_files_json, kb_doc_path, safety_ok, distilled_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(repo_full_name) DO UPDATE SET
                    stars = excluded.stars,
                    language = excluded.language,
                    license = excluded.license,
                    reuse_mode = excluded.reuse_mode,
                    summary = excluded.summary,
                    architecture_layers_json = excluded.architecture_layers_json,
                    key_directories_json = excluded.key_directories_json,
                    borrowable_patterns_json = excluded.borrowable_patterns_json,
                    avoid_copying_json = excluded.avoid_copying_json,
                    future_feature_hooks_json = excluded.future_feature_hooks_json,
                    key_files_json = excluded.key_files_json,
                    kb_doc_path = excluded.kb_doc_path,
                    safety_ok = excluded.safety_ok,
                    distilled_at = excluded.distilled_at,
                    updated_at = excluded.updated_at
                """,
                (
                    bid,
                    full_name,
                    repo_url,
                    full_name,
                    stars,
                    lang,
                    lic,
                    bp["reuse_mode"],
                    bp["summary"],
                    json.dumps(bp["architecture_layers"], ensure_ascii=False),
                    json.dumps(bp["key_directories"], ensure_ascii=False),
                    json.dumps(bp["borrowable_patterns"], ensure_ascii=False),
                    json.dumps(bp["avoid_copying"], ensure_ascii=False),
                    json.dumps(bp["future_feature_hooks"], ensure_ascii=False),
                    json.dumps(bp["key_files"], ensure_ascii=False),
                    kb_rel,
                    1 if pre_audit.get("ok", True) else 0,
                    now,
                    now,
                ),
            )

        blueprint_payload = {
            "id": bid,
            "repo_full_name": full_name,
            "repo_url": repo_url,
            "stars": stars,
            "language": lang,
            "license": lic,
            "kb_doc_path": kb_rel,
            "safety_ok": bool(pre_audit.get("ok", True)),
            "distilled_at": now,
            **bp,
        }

        # Sync into registry.json (always as High-Leverage!)
        if save_to_registry and self.registry_path.is_file():
            try:
                reg = json.loads(self.registry_path.read_text(encoding="utf-8"))
                resources = reg.get("resources") if isinstance(reg, dict) else None
                if isinstance(resources, list):
                    norm_url = repo_url.rstrip("/").lower()
                    today = datetime.now().strftime("%Y-%m-%d")
                    ex_r = next(
                        (
                            r for r in resources
                            if (r.get("url") or "").rstrip("/").lower() == norm_url
                            or r.get("id") == safe_slug
                        ),
                        None,
                    )
                    if ex_r is not None:
                        ex_r["blueprint"] = blueprint_payload
                        ex_r["leverage_tier"] = "high_leverage"
                        ex_r["leverage_tier_source"] = "manual"
                        if not ex_r.get("lessons") and bp["borrowable_patterns"]:
                            ex_r["lessons"] = "; ".join(bp["borrowable_patterns"][:2])
                        if bp["future_feature_hooks"]:
                            ex_r["recommended_for"] = list(dict.fromkeys([
                                *(ex_r.get("recommended_for") or []),
                                *bp["future_feature_hooks"][:6],
                            ]))
                    else:
                        owner = full_name.split("/")[0] if "/" in full_name else ""
                        resources.append({
                            "id": safe_slug,
                            "type": "blueprint",
                            "type_source": "manual",
                            "resource_role": "architecture_blueprint",
                            "leverage_tier": "high_leverage",
                            "leverage_tier_source": "manual",
                            "source": "github",
                            "url": repo_url,
                            "name": full_name,
                            "author": owner,
                            "description": bp["summary"][:200],
                            "stars": stars,
                            "language": lang,
                            "tags": list(dict.fromkeys(["blueprint", *bp["future_feature_hooks"][:5]])),
                            "added_date": today,
                            "last_checked": today,
                            "install_method": f"Study Blueprint ({kb_rel or repo_url})",
                            "usage": [{
                                "project": "software-factory-blueprints",
                                "date": today,
                                "purpose": f"Distilled Architectural Blueprint ({bp['reuse_mode']})",
                                "outcome": "effective",
                                "notes": "; ".join(bp["borrowable_patterns"][:2]),
                            }],
                            "recommended_for": bp["future_feature_hooks"][:6],
                            "verdict": "effective",
                            "verdict_source": "manual",
                            "alternatives": [],
                            "lessons": "; ".join(bp["borrowable_patterns"][:2]),
                            "curated": True,
                            "blueprint": blueprint_payload,
                            "auto_metrics": {
                                "fetched_at": datetime.now().strftime("%Y-%m-%d %H:%M"),
                                "data": {
                                    "stars": stars,
                                    "language": lang,
                                    "license": lic,
                                    "last_commit": str(meta.get("pushed_at") or ""),
                                },
                                "auto_score": round(min(10.0, 6.5 + (2.5 if stars >= 5000 else (1.5 if stars >= 1000 else 0.5))), 1),
                                "score_breakdown": {},
                            },
                            "experience": {},
                            "auto_experience": {},
                            "combined_score": None,
                        })
                    reg["last_updated"] = today
                    tmp_reg = self.registry_path.with_name(f".{self.registry_path.name}.tmp.{os.getpid()}")
                    tmp_reg.write_text(json.dumps(reg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                    os.replace(tmp_reg, self.registry_path)
            except Exception:
                pass

        return {
            "ok": True,
            "blueprint": blueprint_payload,
            "pre_audit": pre_audit,
        }

    def discover_by_goal(
        self,
        goal_text: str,
        *,
        max_results: int = 8,
        fetcher_fn: Callable[[str], Any] | None = None,
        run_pre_audit: bool = False,
    ) -> dict[str, Any]:
        """Convert natural-language goal (VI/EN) -> matched local Champions, Watchlist hits, and live GitHub search."""
        self.ensure_default_slots()
        raw_goal = str(goal_text or "").strip()
        if not raw_goal:
            raise ValueError("Goal description is required")

        norm = raw_goal.lower()
        expanded = norm
        for vi_term, en_term in _GOAL_VI_EN_MAP:
            if vi_term in expanded:
                expanded = f"{expanded} {en_term}"

        # 1) Match Capability Slots & existing Local Champions
        matched_slots: list[str] = []
        for sk, kws in _SLOT_KEYWORDS.items():
            if any(kw in expanded for kw in kws):
                matched_slots.append(sk)

        slot_matrix = self.get_slot_matrix()
        local_recs: list[dict[str, Any]] = []
        for s in slot_matrix:
            if s["slot_key"] in matched_slots and s.get("primary"):
                p = s["primary"]
                local_recs.append({
                    "source": "capability_slot",
                    "slot_key": s["slot_key"],
                    "id": p["resource_id"],
                    "name": p.get("display_name") or p["resource_id"],
                    "url": p.get("repo_url") or "",
                    "score": p.get("arena_score"),
                    "install_path": p.get("install_path") or "",
                    "reason": f"Active Champion for slot '{s['slot_key']}'",
                })

        # Also check proven HIGH-LEVERAGE registry.json resources (skip baseline commodity basics!)
        goal_tokens = {
            tok for tok in re.findall(r"[a-z0-9][a-z0-9_-]{2,}", expanded)
            if tok not in {"cho", "choi", "dung", "lam", "tool", "tim", "moi", "the", "for", "with", "and", "from"}
        }
        blueprint_matches: list[dict[str, Any]] = []
        for bp in self.list_blueprints(limit=40):
            blob = " ".join([
                str(bp.get("repo_full_name") or ""),
                str(bp.get("summary") or ""),
                " ".join(bp.get("architecture_layers") or []),
                " ".join(bp.get("borrowable_patterns") or []),
                " ".join(bp.get("future_feature_hooks") or []),
            ]).lower()
            hits = [t for t in goal_tokens if t in blob]
            if hits:
                blueprint_matches.append({
                    "repo_full_name": bp["repo_full_name"],
                    "repo_url": bp["repo_url"],
                    "stars": bp["stars"],
                    "reuse_mode": bp["reuse_mode"],
                    "kb_doc_path": bp["kb_doc_path"],
                    "borrowable_patterns": (bp.get("borrowable_patterns") or [])[:3],
                    "matched_terms": hits[:4],
                })

        if self.registry_path.is_file() and goal_tokens:
            try:
                reg = json.loads(self.registry_path.read_text(encoding="utf-8"))
                for r in (reg.get("resources") or []):
                    if r.get("leverage_tier") == "baseline":
                        continue
                    if r.get("verdict") not in ("essential", "effective", "not_tested"):
                        continue
                    blob = " ".join([
                        str(r.get("id") or ""),
                        str(r.get("name") or ""),
                        str(r.get("description") or ""),
                        str(r.get("lessons") or ""),
                        " ".join(str(t) for t in (r.get("tags") or [])),
                        " ".join(str(t) for t in (r.get("recommended_for") or [])),
                    ]).lower()
                    hits = [t for t in goal_tokens if t in blob]
                    if len(hits) >= 2:
                        local_recs.append({
                            "source": "registry",
                            "id": r["id"],
                            "name": r.get("name") or r["id"],
                            "url": r.get("url") or "",
                            "verdict": r.get("verdict"),
                            "score": r.get("combined_score") or (r.get("auto_metrics") or {}).get("auto_score"),
                            "reason": f"High-Leverage {r.get('type')} matching: {', '.join(hits[:4])}",
                        })
            except (OSError, json.JSONDecodeError):
                pass

        # 2) Surface matching Track B Watchlist items (future_trigger wakeup!)
        watchlist_matches: list[dict[str, Any]] = []
        with self.db.connection() as conn:
            wl_rows = [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM github_candidates WHERE track = 'idea_watchlist' AND status = 'watchlisted' ORDER BY stars DESC LIMIT 50"
                ).fetchall()
            ]
        for w in wl_rows:
            blob = " ".join([
                str(w.get("repo_full_name") or ""),
                str(w.get("description") or ""),
                str(w.get("why_useful") or ""),
                str(w.get("future_trigger") or ""),
                str(w.get("topics_json") or ""),
            ]).lower()
            hits = [t for t in goal_tokens if t in blob]
            if hits:
                watchlist_matches.append({
                    "repo_full_name": w["repo_full_name"],
                    "repo_url": w["repo_url"],
                    "stars": w["stars"],
                    "why_useful": w["why_useful"],
                    "future_trigger": w["future_trigger"],
                    "matched_terms": hits[:4],
                })

        # 3) Live GitHub Search (with dynamic recency filter)
        search_terms = sorted(goal_tokens)[:6] or [raw_goal[:80]]
        pushed_cutoff = resolve_query_template("{pushed_after:180}")
        gh_query = f"{' '.join(search_terms)} stars:>50 pushed:>{pushed_cutoff}"
        lim = max(1, min(15, int(max_results)))
        qs = urllib.parse.urlencode({"q": gh_query, "sort": "stars", "order": "desc", "per_page": lim})
        search_url = f"https://api.github.com/search/repositories?{qs}"

        fetch = fetcher_fn or self._github_get_json
        github_candidates: list[dict[str, Any]] = []
        err = ""
        try:
            resp = fetch(search_url)
            items = (resp.get("items") if isinstance(resp, dict) else []) or []
            hint_slot = matched_slots[0] if matched_slots else ""
            for idx, item in enumerate(items[:lim]):
                if not isinstance(item, dict):
                    continue
                fn_low = str(item.get("full_name") or "").strip().lower()
                if fn_low in _COMMODITY_BASELINE_REPOS:
                    continue
                try:
                    cand = self.upsert_candidate(
                        item,
                        hint_slot=hint_slot,
                        hint_track="direct_code" if hint_slot else "",
                        allow_low_stars=True,
                        source_tag="goal_finder",
                    )
                    pre = None
                    if run_pre_audit and idx < 3:
                        try:
                            insp = self.inspect_repo_remote(cand["repo_full_name"], fetcher_fn=fetcher_fn)
                            pre = insp.get("pre_audit")
                        except Exception:
                            pre = None
                    github_candidates.append({**cand, "pre_audit": pre})
                except Exception:
                    continue
            if any(c.get("track") == "idea_watchlist" for c in github_candidates):
                self.sync_watchlist_markdown()
        except Exception as exc:
            err = str(exc)[:240]

        return {
            "ok": not (err and not github_candidates and not local_recs and not blueprint_matches),
            "goal": raw_goal,
            "normalized_query": gh_query,
            "matched_slots": matched_slots,
            "blueprint_matches": blueprint_matches[:6],
            "local_recommendations": local_recs[:8],
            "watchlist_matches": watchlist_matches[:6],
            "github_candidates": github_candidates,
            "error": err,
        }

    # ── Candidate Upsert & Star Velocity Tracking ─────────────────────────────

    def upsert_candidate(
        self,
        repo: dict[str, Any],
        *,
        hint_slot: str = "",
        hint_track: str = "",
        allow_low_stars: bool = False,
        source_tag: str = "",
    ) -> dict[str, Any]:
        full_name, canonical_url = parse_github_repo_full_name(
            str(repo.get("full_name") or repo.get("repo_full_name") or repo.get("html_url") or "")
        )
        stars = int(repo.get("stargazers_count") if "stargazers_count" in repo else repo.get("stars") or 0)
        forks = int(repo.get("forks_count") if "forks_count" in repo else repo.get("forks") or 0)
        issues = int(repo.get("open_issues_count") if "open_issues_count" in repo else repo.get("open_issues") or 0)
        lang = str(repo.get("language") or "").strip()
        lic_raw = repo.get("license")
        lic = (
            str(lic_raw.get("spdx_id") or lic_raw.get("key") or "")
            if isinstance(lic_raw, dict)
            else str(lic_raw or "")
        )
        pushed_at = str(repo.get("pushed_at") or "")
        archived = 1 if repo.get("archived") else 0
        topics = [str(t).lower() for t in (repo.get("topics") or [])][:15]
        desc = str(repo.get("description") or "")[:400]
        now = utc_now_iso()

        with self.db.connection() as conn:
            existing = conn.execute(
                "SELECT * FROM github_candidates WHERE repo_full_name = ?",
                (full_name,),
            ).fetchone()

        prev_stars = int(existing["stars"]) if existing else stars
        velocity = max(0, stars - prev_stars) if existing else int(repo.get("star_velocity") or 0)
        triage = classify_candidate_track(
            {**repo, "full_name": full_name, "stars": stars, "star_velocity": velocity, "license": lic, "topics": topics},
            hint_slot=hint_slot,
            hint_track=hint_track,
            allow_low_stars=allow_low_stars,
        )
        if source_tag:
            triage["reason"] = f"[{source_tag}] {triage['reason']}"
        track = triage["track"]
        slot_key = triage["slot_key"]
        default_status = (
            "watchlisted" if track == "idea_watchlist"
            else ("rejected" if track == "rejected" else "discovered")
        )

        with self.db.transaction() as conn:
            if existing:
                ex = dict(existing)
                # Preserve promoted / cooldown lost_arena status unless cooldown expired
                next_status = ex["status"]
                if next_status in ("discovered", "watchlisted", "stale"):
                    next_status = default_status
                elif next_status == "lost_arena" and ex.get("cooldown_until") and ex["cooldown_until"] <= now:
                    next_status = default_status
                conn.execute(
                    """
                    UPDATE github_candidates
                       SET track = ?, slot_key = ?, status = ?, stars = ?, prev_stars = ?,
                           star_velocity = ?, forks = ?, open_issues = ?, language = ?, license = ?,
                           pushed_at = ?, archived = ?, topics_json = ?, description = ?,
                           why_useful = ?, future_trigger = ?, triage_reason = ?,
                           last_seen_at = ?, updated_at = ?
                     WHERE id = ?
                    """,
                    (
                        track, slot_key, next_status, stars, prev_stars, velocity,
                        forks, issues, lang, lic, pushed_at, archived,
                        json.dumps(topics, ensure_ascii=False), desc,
                        triage["why_useful"], triage["future_trigger"], triage["reason"],
                        now, now, ex["id"],
                    ),
                )
                row = dict(conn.execute("SELECT * FROM github_candidates WHERE id = ?", (ex["id"],)).fetchone())
            else:
                cid = new_id("ghcand")
                conn.execute(
                    """
                    INSERT INTO github_candidates (
                        id, repo_full_name, repo_url, track, slot_key, status,
                        stars, prev_stars, star_velocity, forks, open_issues,
                        language, license, pushed_at, archived, topics_json, description,
                        why_useful, future_trigger, triage_reason,
                        last_seen_at, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        cid, full_name, canonical_url, track, slot_key, default_status,
                        stars, prev_stars, velocity, forks, issues,
                        lang, lic, pushed_at, archived,
                        json.dumps(topics, ensure_ascii=False), desc,
                        triage["why_useful"], triage["future_trigger"], triage["reason"],
                        now, now, now,
                    ),
                )
                row = dict(conn.execute("SELECT * FROM github_candidates WHERE id = ?", (cid,)).fetchone())
        row["topics"] = _safe_json(row.get("topics_json"), [])
        return row

    # ── Head-to-Head Sandbox Arena & Anti-Entropy Replacement ─────────────────

    def _clone_to_sandbox(self, repo_url: str, dest_dir: Path) -> tuple[bool, str]:
        self.guard.assert_disk_headroom(DiskHeadroomMode.NEW_RUN)
        dest_dir.parent.mkdir(parents=True, exist_ok=True)
        git_bin = get_git_bin()
        try:
            proc = subprocess.run(
                [
                    git_bin,
                    "clone",
                    "--depth=1",
                    "--filter=blob:none",
                    "--no-recurse-submodules",
                    "-c", "core.hooksPath=/dev/null",
                    "-c", "core.fsmonitor=false",
                    "-c", "protocol.file.allow=never",
                    repo_url,
                    str(dest_dir),
                ],
                capture_output=True,
                text=True,
                timeout=90,
            )
            if proc.returncode != 0:
                return False, (proc.stderr or proc.stdout or "git clone failed")[:300]
            return True, ""
        except (subprocess.TimeoutExpired, OSError) as exc:
            return False, str(exc)[:300]

    def prune_slot_overflow(self, slot_key: str) -> list[dict[str, Any]]:
        """Enforce hard Anti-Entropy Cap (max 1 Primary + max 1 Fallback per slot) & retire overflow."""
        now = utc_now_iso()
        retired_items: list[dict[str, Any]] = []
        with self.db.transaction() as conn:
            slot = conn.execute("SELECT * FROM capability_slots WHERE slot_key = ?", (slot_key,)).fetchone()
            if not slot:
                return []
            max_p = int(slot["max_primaries"] or 1)
            max_f = int(slot["max_fallbacks"] or 1)
            entries = [
                dict(r)
                for r in conn.execute(
                    """
                    SELECT * FROM capability_slot_entries
                     WHERE slot_key = ? AND role != 'retired'
                     ORDER BY CASE role WHEN 'primary' THEN 0 ELSE 1 END ASC,
                              arena_score DESC, promoted_at DESC
                    """,
                    (slot_key,),
                ).fetchall()
            ]
            primaries = [e for e in entries if e["role"] == "primary"]
            fallbacks = [e for e in entries if e["role"] == "fallback"]
            winner_id = primaries[0]["resource_id"] if primaries else (fallbacks[0]["resource_id"] if fallbacks else "")

            # Demote extra primaries -> fallbacks
            if len(primaries) > max_p:
                for extra in primaries[max_p:]:
                    conn.execute(
                        "UPDATE capability_slot_entries SET role = 'fallback', updated_at = ? WHERE id = ?",
                        (now, extra["id"]),
                    )
                    extra["role"] = "fallback"
                    fallbacks.insert(0, extra)

            # Retire extra fallbacks beyond max_fallbacks!
            if len(fallbacks) > max_f:
                for loser in fallbacks[max_f:]:
                    conn.execute(
                        """
                        UPDATE capability_slot_entries
                           SET role = 'retired', replaced_by = ?, retired_reason = ?, updated_at = ?
                         WHERE id = ?
                        """,
                        (
                            winner_id,
                            f"Auto-retired by Anti-Entropy Slot Cap (max {max_p} primary + {max_f} fallback)",
                            now,
                            loser["id"],
                        ),
                    )
                    retired_items.append(loser)
        return retired_items

    def run_head_to_head_arena(
        self,
        candidate: dict[str, Any],
        *,
        run_id: str = "",
        clone_fn: Callable[[str, Path], tuple[bool, str]] | None = None,
        smoke_fn: Callable[[Path], dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Clone challenger into WD_BLACK sandbox, audit safety, execute head-to-head vs Champion, promote or clean up."""
        self.ensure_default_slots()
        slot_key = str(candidate.get("slot_key") or "").strip()
        if not slot_key:
            return {"ok": False, "verdict": "no_slot", "error": "Candidate is not assigned to a direct_code slot"}

        full_name = str(candidate["repo_full_name"])
        repo_url = str(candidate["repo_url"])
        safe_slug = re.sub(r"[^a-zA-Z0-9._-]+", "_", full_name)[:60]
        trial_dir = self.sandbox_root / (run_id or new_id("arena")) / safe_slug
        champion = self.get_slot_champion(slot_key)
        now = utc_now_iso()

        clones_cleaned = 0
        try:
            # 1) Clone into isolated WD_BLACK sandbox
            cloner = clone_fn or self._clone_to_sandbox
            cloned_ok, clone_err = cloner(repo_url, trial_dir)
            if not cloned_ok or not trial_dir.is_dir():
                report = {"stage": "clone", "error": clone_err or "Clone failed"}
                with self.db.transaction() as conn:
                    conn.execute(
                        "UPDATE github_candidates SET status = 'lost_arena', arena_report_json = ?, cooldown_until = ?, updated_at = ? WHERE repo_full_name = ?",
                        (json.dumps(report), _iso_after_days(14), now, full_name),
                    )
                return {"ok": True, "won": False, "verdict": "clone_failed", "report": report, "clones_cleaned": 0}

            # 2) Zero-Trust Static Safety Gate (BEFORE running anything!)
            safety = run_static_safety_audit(trial_dir)
            if not safety["ok"]:
                with self.db.transaction() as conn:
                    conn.execute(
                        """
                        UPDATE github_candidates
                           SET status = 'safety_failed', safety_report_json = ?,
                               cooldown_until = ?, updated_at = ?
                         WHERE repo_full_name = ?
                        """,
                        (json.dumps(safety, ensure_ascii=False), _iso_after_days(180), now, full_name),
                    )
                return {
                    "ok": True,
                    "won": False,
                    "verdict": "safety_failed",
                    "safety": safety,
                    "clones_cleaned": 0,
                }

            # 3) Real Execution Smoke / Slot Benchmark & Footprint Measurement inside zero-credential sandbox
            footprint = _measure_repo_footprint(trial_dir)
            smoke = (
                smoke_fn(trial_dir)
                if smoke_fn is not None
                else _execute_challenger_smoke(trial_dir, slot_key=slot_key)
            )
            verification_tier = str(smoke.get("verification_tier") or "unit_tests")

            # 4) Head-to-Head Scoring vs Current Champion
            champ_score = float(champion["arena_score"]) if champion else 50.0
            scored = compute_arena_score(
                runnable_pass=bool(smoke.get("runnable_pass")),
                execution_ms=float(smoke.get("execution_ms") or 1000.0),
                footprint_kb=float(footprint["footprint_kb"]),
                dependency_count=int(footprint["dependency_count"]),
                stars=int(candidate.get("stars") or 0),
                star_velocity=int(candidate.get("star_velocity") or 0),
                license_id=str(candidate.get("license") or ""),
                champion_execution_ms=champion.get("execution_ms") if champion else None,
                champion_footprint_kb=champion.get("footprint_kb") if champion else None,
                champion_deps=champion.get("dependency_count") if champion else None,
                verification_tier=verification_tier,
            )
            challenger_score = float(scored["total_score"])
            margin_needed = DETHRONE_MARGIN if champion else 0.0
            won = bool(scored["eligible_to_win"]) and (challenger_score >= champ_score + margin_needed)

            arena_report = {
                "slot_key": slot_key,
                "champion_id": champion["resource_id"] if champion else None,
                "champion_score": champ_score,
                "challenger_id": full_name,
                "challenger_score": challenger_score,
                "margin_delta": round(challenger_score - champ_score, 2),
                "required_margin": margin_needed,
                "verification_tier": verification_tier,
                "needs_real_benchmark": bool(scored.get("needs_real_benchmark")),
                "install_status": "pending_wrapper" if won else "not_installed",
                "won": won,
                "smoke": smoke,
                "footprint": footprint,
                "score_breakdown": scored["breakdown"],
                "evaluated_at": now,
            }

            if won:
                # PROMOTE Challenger -> Primary; Demote old Primary -> Fallback; Auto-Retire overflow!
                with self.db.transaction() as conn:
                    if champion:
                        conn.execute(
                            "UPDATE capability_slot_entries SET role = 'fallback', updated_at = ? WHERE id = ?",
                            (now, champion["id"]),
                        )
                    existing_entry = conn.execute(
                        "SELECT id FROM capability_slot_entries WHERE slot_key = ? AND resource_id = ?",
                        (slot_key, full_name),
                    ).fetchone()
                    if existing_entry:
                        conn.execute(
                            """
                            UPDATE capability_slot_entries
                               SET role = 'primary', arena_score = ?, execution_ms = ?,
                                   footprint_kb = ?, dependency_count = ?, runnable_verified = 1,
                                   replaced_by = '', retired_reason = '',
                                   evidence_json = ?, promoted_at = ?, updated_at = ?
                             WHERE id = ?
                            """,
                            (
                                challenger_score,
                                float(smoke.get("execution_ms") or 0.0),
                                float(footprint["footprint_kb"]),
                                int(footprint["dependency_count"]),
                                json.dumps(arena_report, ensure_ascii=False),
                                now,
                                now,
                                existing_entry["id"],
                            ),
                        )
                    else:
                        conn.execute(
                            """
                            INSERT INTO capability_slot_entries (
                                id, slot_key, resource_id, display_name, repo_url, role,
                                install_path, arena_score, execution_ms, footprint_kb,
                                dependency_count, runnable_verified, evidence_json,
                                promoted_at, updated_at
                            ) VALUES (?, ?, ?, ?, ?, 'primary', '', ?, ?, ?, ?, 1, ?, ?, ?)
                            """,
                            (
                                new_id("csent"),
                                slot_key,
                                full_name,
                                full_name,
                                repo_url,
                                challenger_score,
                                float(smoke.get("execution_ms") or 0.0),
                                float(footprint["footprint_kb"]),
                                int(footprint["dependency_count"]),
                                json.dumps(arena_report, ensure_ascii=False),
                                now,
                                now,
                            ),
                        )
                    conn.execute(
                        """
                        UPDATE github_candidates
                           SET status = 'promoted', safety_report_json = ?,
                               arena_report_json = ?, cooldown_until = NULL, updated_at = ?
                         WHERE repo_full_name = ?
                        """,
                        (
                            json.dumps(safety, ensure_ascii=False),
                            json.dumps(arena_report, ensure_ascii=False),
                            now,
                            full_name,
                        ),
                    )
                retired = self.prune_slot_overflow(slot_key)
                arena_report["auto_retired"] = [r["resource_id"] for r in retired]
                self.sync_champion_to_registry(
                    slot_key=slot_key,
                    winner_full_name=full_name,
                    winner_url=repo_url,
                    arena_report=arena_report,
                    retired_ids=arena_report["auto_retired"],
                    candidate=candidate,
                )
                return {
                    "ok": True,
                    "won": True,
                    "verdict": "promoted_new_champion",
                    "safety": safety,
                    "arena": arena_report,
                    "retired": arena_report["auto_retired"],
                }

            # ANTI-FALSE-DETHRONE: Syntax-only smoke pass waits for real benchmark or manual approval
            if bool(smoke.get("runnable_pass")) and bool(scored.get("needs_real_benchmark")):
                with self.db.transaction() as conn:
                    conn.execute(
                        """
                        UPDATE github_candidates
                           SET status = 'trial_passed', safety_report_json = ?,
                               arena_report_json = ?, cooldown_until = NULL, updated_at = ?
                         WHERE repo_full_name = ?
                        """,
                        (
                            json.dumps(safety, ensure_ascii=False),
                            json.dumps(arena_report, ensure_ascii=False),
                            now,
                            full_name,
                        ),
                    )
                return {
                    "ok": True,
                    "won": False,
                    "verdict": "smoke_passed_needs_benchmark",
                    "safety": safety,
                    "arena": arena_report,
                }

            # LOST ARENA: Record evidence + 60-day cooldown
            with self.db.transaction() as conn:
                conn.execute(
                    """
                    UPDATE github_candidates
                       SET status = 'lost_arena', safety_report_json = ?,
                           arena_report_json = ?, cooldown_until = ?, updated_at = ?
                     WHERE repo_full_name = ?
                    """,
                    (
                        json.dumps(safety, ensure_ascii=False),
                        json.dumps(arena_report, ensure_ascii=False),
                        _iso_after_days(LOSER_COOLDOWN_DAYS),
                        now,
                        full_name,
                    ),
                )
            return {
                "ok": True,
                "won": False,
                "verdict": "lost_to_champion",
                "safety": safety,
                "arena": arena_report,
            }
        finally:
            # Instant Janitor: ALWAYS remove temporary sandbox clone immediately!
            if trial_dir.exists():
                shutil.rmtree(trial_dir, ignore_errors=True)
                clones_cleaned += 1
            if trial_dir.parent.is_dir() and trial_dir.parent != self.sandbox_root:
                try:
                    if not any(trial_dir.parent.iterdir()):
                        trial_dir.parent.rmdir()
                except OSError:
                    pass

    # ── Registry Bridge, Manual Promotion, Wrapper Installer & Agent Tooling Brief ─

    def sync_champion_to_registry(
        self,
        *,
        slot_key: str,
        winner_full_name: str,
        winner_url: str,
        arena_report: dict[str, Any],
        retired_ids: list[str] | None = None,
        candidate: dict[str, Any] | None = None,
        install_path: str = "",
    ) -> bool:
        """Synchronize promoted Capability Slot Champion & Trial evidence into `shared/resource-registry/registry.json`."""
        if not self.registry_path.is_file():
            return False
        try:
            data = json.loads(self.registry_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return False
        if not isinstance(data, dict) or not isinstance(data.get("resources"), list):
            return False

        resources: list[dict[str, Any]] = data["resources"]
        norm_url = winner_url.rstrip("/").lower()
        today = datetime.now().strftime("%Y-%m-%d")
        slug_id = re.sub(r"[^a-z0-9-]+", "-", winner_full_name.lower().replace("/", "-")).strip("-")[:48]
        owner = winner_full_name.split("/")[0] if "/" in winner_full_name else ""
        cand = candidate or {}

        existing = next(
            (
                r for r in resources
                if (r.get("url") or "").rstrip("/").lower() == norm_url
                or r.get("id") == slug_id
                or r.get("id") == winner_full_name
            ),
            None,
        )
        arena_score = float(arena_report.get("challenger_score") or 0.0)
        exp_10 = round(min(10.0, max(5.0, arena_score / 10.0)), 1)
        if existing is not None:
            existing["capability_slot"] = slot_key
            existing["arena_score"] = arena_score
            existing["verdict"] = "essential"
            existing["verdict_source"] = "trial"
            if install_path:
                existing["install_method"] = install_path
            existing["last_checked"] = today
            if existing.get("combined_score") is None:
                existing["combined_score"] = exp_10
            winner_reg_id = existing["id"]
        else:
            rtype = "agent-skill" if slot_key == "agent-skills-orchestration" else "tool"
            new_entry = {
                "id": slug_id,
                "type": rtype,
                "type_source": "auto",
                "source": "github",
                "url": winner_url,
                "name": winner_full_name,
                "author": owner,
                "description": str(cand.get("description") or f"Promoted Champion for Capability Slot '{slot_key}'")[:200],
                "stars": int(cand.get("stars") or 0),
                "language": str(cand.get("language") or ""),
                "tags": list(dict.fromkeys([slot_key, "slot-champion", *(cand.get("topics") or [])[:4]])),
                "added_date": today,
                "last_checked": today,
                "install_method": install_path or f"git clone {winner_url}",
                "usage": [{
                    "project": "factory-capability-slots",
                    "date": today,
                    "purpose": f"Promoted Arena Champion for slot '{slot_key}' (score={arena_score}/100)",
                    "outcome": "essential",
                    "notes": f"tier={arena_report.get('verification_tier', 'unit_tests')}",
                }],
                "recommended_for": [slot_key],
                "capability_slot": slot_key,
                "arena_score": arena_score,
                "verdict": "essential",
                "verdict_source": "trial",
                "alternatives": [],
                "lessons": f"Won Head-to-Head Arena for {slot_key} ({arena_score}/100).",
                "curated": True,
                "auto_metrics": {
                    "fetched_at": datetime.now().strftime("%Y-%m-%d %H:%M"),
                    "data": {"stars": int(cand.get("stars") or 0), "language": str(cand.get("language") or "")},
                    "auto_score": exp_10,
                    "score_breakdown": {},
                },
                "experience": {
                    "evaluated_date": today,
                    "would_use_again": True,
                    "experience_score": exp_10,
                    "evidence_notes": f"Arena Champion ({arena_score}/100, tier={arena_report.get('verification_tier', 'unit_tests')})",
                },
                "auto_experience": {},
                "combined_score": exp_10,
            }
            resources.append(new_entry)
            winner_reg_id = slug_id

        # Mark any retired tools in registry.json as replaced
        retired_norm = {str(rid).lower() for rid in (retired_ids or [])}
        if retired_norm:
            for r in resources:
                r_url_slug = ""
                if "github.com/" in str(r.get("url") or "").lower():
                    try:
                        r_url_slug = parse_github_repo_full_name(str(r["url"]))[0].lower()
                    except ValueError:
                        r_url_slug = ""
                if r.get("id", "").lower() in retired_norm or (r_url_slug and r_url_slug in retired_norm):
                    r["verdict"] = "replaced"
                    r["verdict_source"] = "trial"
                    r["replaced_by"] = winner_reg_id

        trials = data.setdefault("trials", [])
        if isinstance(trials, list):
            contenders = [{"id": winner_reg_id}]
            if arena_report.get("champion_id"):
                contenders.append({"id": str(arena_report["champion_id"])})
            trials.append({
                "id": f"arena-{datetime.now().strftime('%Y%m%d-%H%M%S')}",
                "date": today,
                "task": f"Capability Slot Arena: {slot_key}",
                "contenders": contenders,
                "winner_id": winner_reg_id,
                "notes": (
                    f"Arena {arena_score}/100 vs {arena_report.get('champion_score', 0)}/100 "
                    f"(tier={arena_report.get('verification_tier', 'unit_tests')})"
                ),
            })

        data["last_updated"] = today
        tmp_reg = self.registry_path.with_name(f".{self.registry_path.name}.tmp.{os.getpid()}")
        try:
            tmp_reg.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            os.replace(tmp_reg, self.registry_path)
            return True
        except OSError:
            return False
        finally:
            if tmp_reg.exists():
                try:
                    tmp_reg.unlink()
                except OSError:
                    pass

    def install_slot_wrapper(
        self,
        slot_key: str,
        resource_id: str,
        *,
        clone_fn: Callable[[str, Path], tuple[bool, str]] | None = None,
    ) -> dict[str, Any]:
        """Clone a verified Slot Champion into `/Volumes/WD_BLACK/System/Tools/<slug>` & create executable runner wrapper."""
        self.ensure_default_slots()
        with self.db.connection() as conn:
            entry = conn.execute(
                "SELECT * FROM capability_slot_entries WHERE slot_key = ? AND resource_id = ?",
                (slot_key, resource_id),
            ).fetchone()
        if not entry:
            raise ValueError(f"Slot entry '{resource_id}' not found in slot '{slot_key}'")
        ent = dict(entry)
        repo_url = str(ent.get("repo_url") or "").strip()
        if not repo_url:
            return {"ok": True, "install_path": ent.get("install_path") or "", "note": "Builtin tool — no clone needed"}

        safe_slug = re.sub(r"[^a-zA-Z0-9._-]+", "-", resource_id.split("/")[-1].lower()).strip("-")[:40]
        if not safe_slug:
            safe_slug = "tool"
        install_dir = self.tools_dir / safe_slug
        staging_dir = self.sandbox_root / f"install_{safe_slug}_{int(time.time())}"
        wrapper_path = self.tools_dir / f"{safe_slug}-run.sh"

        try:
            cloner = clone_fn or self._clone_to_sandbox
            ok, err = cloner(repo_url, staging_dir)
            if not ok or not staging_dir.is_dir():
                return {"ok": False, "error": err or "Clone failed during wrapper install"}

            safety = run_static_safety_audit(staging_dir)
            if not safety["ok"]:
                return {"ok": False, "error": "Blocked by Zero-Trust Static Safety Audit", "safety": safety}

            self.tools_dir.mkdir(parents=True, exist_ok=True)
            if install_dir.exists():
                shutil.rmtree(install_dir, ignore_errors=True)
            shutil.move(str(staging_dir), str(install_dir))

            # Infer clean runner command for wrapper script
            run_cmd = f'echo "Installed at {install_dir}"'
            pkg_p = install_dir / "package.json"
            if pkg_p.is_file():
                try:
                    pkg = json.loads(pkg_p.read_text(encoding="utf-8", errors="replace"))
                except (OSError, json.JSONDecodeError):
                    pkg = {}
                bf = pkg.get("bin")
                bin_rel = bf if isinstance(bf, str) else (next(iter(bf.values())) if isinstance(bf, dict) and bf else "")
                if bin_rel and (install_dir / str(bin_rel)).is_file():
                    run_cmd = f'exec node "{install_dir / str(bin_rel)}" "$@"'
            for py_cand in ("cli.py", "main.py", "run.py"):
                if (install_dir / py_cand).is_file():
                    run_cmd = f'exec python3 "{install_dir / py_cand}" "$@"'
                    break

            wrapper_body = (
                "#!/usr/bin/env bash\n"
                "set -euo pipefail\n"
                f"# SoftwareFactory Slot Champion wrapper ({slot_key}: {resource_id})\n"
                f'cd "{install_dir}"\n'
                f"{run_cmd}\n"
            )
            wrapper_path.write_text(wrapper_body, encoding="utf-8")
            wrapper_path.chmod(0o755)

            now = utc_now_iso()
            ev = _safe_json(ent.get("evidence_json"), {})
            ev["install_status"] = "installed"
            ev["install_dir"] = str(install_dir)
            ev["installed_at"] = now
            with self.db.transaction() as conn:
                conn.execute(
                    "UPDATE capability_slot_entries SET install_path = ?, evidence_json = ?, updated_at = ? WHERE id = ?",
                    (str(wrapper_path), json.dumps(ev, ensure_ascii=False), now, ent["id"]),
                )
            self.sync_champion_to_registry(
                slot_key=slot_key,
                winner_full_name=resource_id,
                winner_url=repo_url,
                arena_report=ev if isinstance(ev, dict) else {"challenger_score": ent.get("arena_score", 70.0)},
                install_path=str(wrapper_path),
            )
            return {
                "ok": True,
                "slot_key": slot_key,
                "resource_id": resource_id,
                "install_dir": str(install_dir),
                "install_path": str(wrapper_path),
                "safety": safety,
            }
        finally:
            if staging_dir.exists():
                shutil.rmtree(staging_dir, ignore_errors=True)

    def promote_candidate(
        self,
        repo_url_or_slug: str,
        *,
        slot_key: str = "",
        install_wrapper: bool = False,
        clone_fn: Callable[[str, Path], tuple[bool, str]] | None = None,
    ) -> dict[str, Any]:
        """Explicitly promote a verified/watchlisted GitHub candidate to a Capability Slot Champion + Registry."""
        self.ensure_default_slots()
        full_name, canonical_url = parse_github_repo_full_name(repo_url_or_slug)
        with self.db.connection() as conn:
            row = conn.execute(
                "SELECT * FROM github_candidates WHERE repo_full_name = ?",
                (full_name,),
            ).fetchone()
        if not row:
            raise ValueError(f"Candidate '{full_name}' not found in Discovery Queue")
        cand = dict(row)
        cand["topics"] = _safe_json(cand.get("topics_json"), [])
        if cand.get("status") == "safety_failed":
            raise ValueError(f"Cannot promote '{full_name}': failed Zero-Trust static safety audit")

        target_slot = (slot_key or str(cand.get("slot_key") or "")).strip()
        if target_slot not in _SLOT_KEYWORDS:
            raise ValueError(f"Valid target capability slot_key is required (got '{target_slot}')")

        now = utc_now_iso()
        champion = self.get_slot_champion(target_slot)
        arena_rep = _safe_json(cand.get("arena_report_json"), {})
        score = float(arena_rep.get("challenger_score") or max(75.0, float(champion["arena_score"]) + 5.0 if champion else 75.0))
        arena_rep = {
            **arena_rep,
            "slot_key": target_slot,
            "champion_id": champion["resource_id"] if champion else None,
            "champion_score": float(champion["arena_score"]) if champion else 0.0,
            "challenger_id": full_name,
            "challenger_score": score,
            "won": True,
            "promoted_via": "manual_approval",
            "evaluated_at": now,
        }

        with self.db.transaction() as conn:
            if champion and champion["resource_id"] != full_name:
                conn.execute(
                    "UPDATE capability_slot_entries SET role = 'fallback', updated_at = ? WHERE id = ?",
                    (now, champion["id"]),
                )
            existing_entry = conn.execute(
                "SELECT id FROM capability_slot_entries WHERE slot_key = ? AND resource_id = ?",
                (target_slot, full_name),
            ).fetchone()
            if existing_entry:
                conn.execute(
                    """
                    UPDATE capability_slot_entries
                       SET role = 'primary', arena_score = ?, runnable_verified = 1,
                           replaced_by = '', retired_reason = '',
                           evidence_json = ?, promoted_at = ?, updated_at = ?
                     WHERE id = ?
                    """,
                    (score, json.dumps(arena_rep, ensure_ascii=False), now, now, existing_entry["id"]),
                )
            else:
                conn.execute(
                    """
                    INSERT INTO capability_slot_entries (
                        id, slot_key, resource_id, display_name, repo_url, role,
                        install_path, arena_score, execution_ms, footprint_kb,
                        dependency_count, runnable_verified, evidence_json,
                        promoted_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, 'primary', '', ?, ?, ?, ?, 1, ?, ?, ?)
                    """,
                    (
                        new_id("csent"),
                        target_slot,
                        full_name,
                        full_name,
                        canonical_url,
                        score,
                        (arena_rep.get("smoke") or {}).get("execution_ms"),
                        float((arena_rep.get("footprint") or {}).get("footprint_kb") or 0.0),
                        int((arena_rep.get("footprint") or {}).get("dependency_count") or 0),
                        json.dumps(arena_rep, ensure_ascii=False),
                        now,
                        now,
                    ),
                )
            conn.execute(
                """
                UPDATE github_candidates
                   SET track = 'direct_code', slot_key = ?, status = 'promoted',
                       arena_report_json = ?, cooldown_until = NULL, updated_at = ?
                 WHERE repo_full_name = ?
                """,
                (target_slot, json.dumps(arena_rep, ensure_ascii=False), now, full_name),
            )

        retired = self.prune_slot_overflow(target_slot)
        retired_ids = [r["resource_id"] for r in retired]
        self.sync_watchlist_markdown()
        install_res = None
        if install_wrapper:
            install_res = self.install_slot_wrapper(target_slot, full_name, clone_fn=clone_fn)
        else:
            self.sync_champion_to_registry(
                slot_key=target_slot,
                winner_full_name=full_name,
                winner_url=canonical_url,
                arena_report=arena_rep,
                retired_ids=retired_ids,
                candidate=cand,
            )
        return {
            "ok": True,
            "promoted": full_name,
            "slot_key": target_slot,
            "retired": retired_ids,
            "install": install_res,
            "slot_matrix": self.get_slot_matrix(),
        }

    def reject_candidate(
        self,
        repo_url_or_slug: str,
        *,
        reason: str = "Rejected from dashboard",
        cooldown_days: int = LOSER_COOLDOWN_DAYS,
    ) -> dict[str, Any]:
        """Reject a candidate (Track A or Track B) with explicit reason & cooldown so it doesn't resurface."""
        full_name, _ = parse_github_repo_full_name(repo_url_or_slug)
        now = utc_now_iso()
        with self.db.transaction() as conn:
            cur = conn.execute(
                """
                UPDATE github_candidates
                   SET status = 'rejected', triage_reason = ?, cooldown_until = ?, updated_at = ?
                 WHERE repo_full_name = ?
                """,
                (str(reason or "Rejected")[:300], _iso_after_days(cooldown_days), now, full_name),
            )
            if cur.rowcount == 0:
                raise ValueError(f"Candidate '{full_name}' not found")
        self.sync_watchlist_markdown()
        return {"ok": True, "rejected": full_name, "cooldown_days": int(cooldown_days)}

    def build_agent_tooling_brief(
        self,
        project_slug: str = "",
        *,
        project_tags: list[str] | None = None,
        max_chars: int = 1800,
    ) -> str:
        """Build a compact (~300-350 tokens) SoftwareFactory Tooling Brief for AI Agent context injection.

        Injects:
          1. Active Capability Slot Champions (prefer these tools first!)
          2. Proven Essential resources from `registry.json`
          3. Anti-list (`replaced` + `safety_failed` — NEVER recommend/re-install)
          4. Relevant Track B Watchlist hits matching current project slug/tags
        """
        lines: list[str] = []
        try:
            matrix = self.get_slot_matrix()
        except Exception:
            matrix = []

        if matrix:
            lines.append("**Active Capability Slot Champions (Prefer these first):**")
            for s in matrix:
                p = s.get("primary")
                if not p:
                    continue
                loc = p.get("install_path") or p.get("repo_url") or ""
                loc_str = f" (`{loc}`)" if loc else ""
                lines.append(f"- `{s['slot_key']}`: **{p['resource_id']}**{loc_str}")

        essential_items: list[str] = []
        replaced_items: list[str] = []
        if self.registry_path.is_file():
            try:
                reg = json.loads(self.registry_path.read_text(encoding="utf-8"))
                for r in (reg.get("resources") or []):
                    v = r.get("verdict")
                    if v == "replaced":
                        rep = r.get("replaced_by") or "champion"
                        replaced_items.append(f"{r.get('name', r['id'])} -> use `{rep}`")
                        continue
                    # Skip commodity baseline basics (Next.js, Tailwind, Vitest...) — AI agents already know them!
                    if r.get("leverage_tier") == "baseline":
                        continue
                    if v in ("essential", "effective") and r.get("type") not in ("reference", "blueprint"):
                        sc = r.get("combined_score") or (r.get("auto_metrics") or {}).get("auto_score")
                        essential_items.append(f"{r.get('name', r['id'])} [{r.get('type')}, {sc or '?'}]")
            except (OSError, json.JSONDecodeError):
                pass

        if essential_items:
            lines.append("**High-Leverage Non-Commodity Stack:** " + ", ".join(essential_items[:8]))

        # Inject Distilled Architectural Blueprints (e.g. Paperclip-style design patterns!)
        blueprints = self.list_blueprints(limit=12)
        if blueprints:
            match_tokens_bp = {
                tok for tok in re.findall(r"[a-z0-9]{3,}", f"{project_slug} {' '.join(project_tags or [])}".lower())
                if tok not in {"factory", "app", "web", "clone", "project"}
            }
            ranked_bps = sorted(
                blueprints,
                key=lambda b: (
                    1 if any(
                        tok in f"{b['repo_full_name']} {' '.join(b.get('future_feature_hooks') or [])} {b.get('summary', '')}".lower()
                        for tok in match_tokens_bp
                    ) else 0,
                    int(b.get("stars") or 0),
                ),
                reverse=True,
            )[:4]
            bp_lines = [
                f"`{b['repo_full_name']}` ({b.get('reuse_mode', 'blueprint')}; doc: `{b.get('kb_doc_path') or b['repo_url']}`)"
                for b in ranked_bps
            ]
            lines.append("**Architectural Blueprints (Study & Reuse Patterns):** " + "; ".join(bp_lines))

        blocked: list[str] = list(replaced_items[:6])
        try:
            with self.db.connection() as conn:
                for row in conn.execute(
                    "SELECT repo_full_name FROM github_candidates WHERE status = 'safety_failed' ORDER BY updated_at DESC LIMIT 5"
                ).fetchall():
                    blocked.append(f"{row['repo_full_name']} (SAFETY BLOCKED)")
        except Exception:
            pass
        if blocked:
            lines.append("**Do NOT Use (Replaced / Safety-Blocked):** " + "; ".join(blocked[:8]))

        # Surface Track B Watchlist matches when relevant to project_slug or tags
        match_tokens = {
            tok for tok in re.findall(r"[a-z0-9]{3,}", f"{project_slug} {' '.join(project_tags or [])}".lower())
            if tok not in {"factory", "app", "web", "clone", "project"}
        }
        if match_tokens:
            try:
                with self.db.connection() as conn:
                    w_rows = conn.execute(
                        """
                        SELECT repo_full_name, why_useful, future_trigger, topics_json
                          FROM github_candidates
                         WHERE track = 'idea_watchlist' AND status = 'watchlisted'
                         ORDER BY star_velocity DESC, stars DESC LIMIT 40
                        """
                    ).fetchall()
                wl_hits: list[str] = []
                for w in w_rows:
                    blob = f"{w['repo_full_name']} {w['why_useful']} {w['future_trigger']} {w['topics_json']}".lower()
                    if any(tok in blob for tok in match_tokens):
                        wl_hits.append(f"`{w['repo_full_name']}` ({str(w['why_useful'])[:70]})")
                        if len(wl_hits) >= 2:
                            break
                if wl_hits:
                    lines.append("**Relevant Idea Watchlist Refs:** " + "; ".join(wl_hits))
            except Exception:
                pass

        # Inject freshest Multi-Source Knowledge Radar signals (HN / HuggingFace / arXiv / GitHub)
        try:
            with self.db.connection() as conn:
                kr_rows = conn.execute(
                    """
                    SELECT source, title, url
                      FROM knowledge_radar_items
                     ORDER BY last_seen_at DESC, score DESC
                     LIMIT 4
                    """
                ).fetchall()
            if kr_rows:
                kr_str = "; ".join(f"[{r['source']}] {str(r['title'])[:68]}" for r in kr_rows)
                lines.append("**Fresh Multi-Source Tech Signals:** " + kr_str)
        except Exception:
            pass

        text = "\n".join(lines).strip()
        if len(text) > max_chars:
            text = text[: max_chars - 24].rstrip() + "\n... [brief capped]"
        return text

    # ── Clean Watchlist Markdown & Anti-Entropy Janitor ───────────────────────

    def sync_watchlist_markdown(self) -> str:
        """Write a concise, capped (<=50) Track B Watchlist note in knowledge-base/tech-radar/github-watchlist.md."""
        with self.db.connection() as conn:
            rows = [
                dict(r)
                for r in conn.execute(
                    """
                    SELECT repo_full_name, repo_url, stars, star_velocity, language,
                           why_useful, future_trigger, last_seen_at
                      FROM github_candidates
                     WHERE track = 'idea_watchlist' AND status = 'watchlisted'
                     ORDER BY star_velocity DESC, stars DESC, last_seen_at DESC
                     LIMIT ?
                    """,
                    (MAX_WATCHLIST_ENTRIES,),
                ).fetchall()
            ]
        self.watchlist_md_path.parent.mkdir(parents=True, exist_ok=True)
        lines = [
            "# GitHub Idea Watchlist (Track B — Off-Track Radar)",
            "",
            "> **Chính sách tinh gọn**: Các dự án ngoài lề hay đáng chú ý được ghi ngắn gọn tại đây để tham khảo khi mở dự án mới. **Tuyệt đối không clone hay cài vào toolchain hiện tại** cho đến khi có nhu cầu thật.",
            f"> Cập nhật tự động: `{utc_now_iso()}` · Giới hạn tối đa `{MAX_WATCHLIST_ENTRIES}` mục tín hiệu cao nhất.",
            "",
            "| Repo | Stars (Δ) | Stack | Điểm đáng giá | Khi nào lôi ra dùng (`future_trigger`) |",
            "|---|---:|---|---|---|",
        ]
        if not rows:
            lines.append("| *(chưa có mục nào)* | — | — | Chạy Daily GitHub Scout để thu thập | — |")
        else:
            for r in rows:
                name = str(r["repo_full_name"]).replace("|", "/")
                url = str(r["repo_url"])
                vel = f"+{r['star_velocity']}" if int(r.get("star_velocity") or 0) > 0 else "0"
                lang = str(r.get("language") or "—").replace("|", "/")
                why = str(r.get("why_useful") or "—").replace("|", "/").replace("\n", " ")[:120]
                trig = str(r.get("future_trigger") or "—").replace("|", "/").replace("\n", " ")[:100]
                lines.append(f"| [{name}]({url}) | {r['stars']} ({vel}) | `{lang}` | {why} | {trig} |")
        lines.append("")
        self.watchlist_md_path.write_text("\n".join(lines), encoding="utf-8")
        return self.watchlist_md_path.relative_to(self.sf_root).as_posix()

    def enforce_anti_entropy_cleanup(self) -> dict[str, Any]:
        """Sweep orphan sandbox clones, enforce <=1 primary + <=1 fallback per slot, and prune stale watchlist rows."""
        self.ensure_default_slots()
        now = utc_now_iso()
        stale_cutoff = (datetime.now(timezone.utc) - timedelta(days=WATCHLIST_STALE_DAYS)).strftime(
            "%Y-%m-%dT%H:%M:%S.%fZ"
        )

        # 1) Enforce hard slot caps across every Capability Slot
        retired_total: list[dict[str, str]] = []
        with self.db.connection() as conn:
            slot_keys = [r["slot_key"] for r in conn.execute("SELECT slot_key FROM capability_slots").fetchall()]
        for sk in slot_keys:
            for item in self.prune_slot_overflow(sk):
                retired_total.append({"slot_key": sk, "resource_id": item["resource_id"]})

        # 2) Prune stale low-velocity watchlist entries older than 90d
        with self.db.transaction() as conn:
            cur = conn.execute(
                """
                UPDATE github_candidates
                   SET status = 'stale', updated_at = ?
                 WHERE track = 'idea_watchlist' AND status = 'watchlisted'
                   AND star_velocity = 0 AND last_seen_at < ?
                """,
                (now, stale_cutoff),
            )
            stale_pruned = cur.rowcount

        # 3) Sweep any leftover clone directories in sandbox/github-scout/
        clones_swept = 0
        if self.sandbox_root.is_dir():
            for child in list(self.sandbox_root.iterdir()):
                try:
                    if child.is_dir():
                        shutil.rmtree(child, ignore_errors=True)
                    else:
                        child.unlink(missing_ok=True)
                    clones_swept += 1
                except OSError:
                    pass

        watchlist_rel = self.sync_watchlist_markdown()
        return {
            "ok": True,
            "retired_overflow": retired_total,
            "stale_watchlist_pruned": stale_pruned,
            "sandbox_clones_swept": clones_swept,
            "watchlist_path": watchlist_rel,
            "slot_matrix": self.get_slot_matrix(),
        }

    # ── Daily Scout Orchestrator & Manual Repo Evaluation ─────────────────────

    def evaluate_manual_repo(
        self,
        repo_url_or_slug: str,
        *,
        slot_key: str = "",
        run_arena: bool = True,
        fetcher_fn: Callable[[str], dict[str, Any]] | None = None,
        clone_fn: Callable[[str, Path], tuple[bool, str]] | None = None,
        smoke_fn: Callable[[Path], dict[str, Any]] | None = None,
        repo_metadata_override: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Evaluate any specific GitHub URL: triage Track A vs Track B, safety audit & head-to-head arena."""
        self.ensure_default_slots()
        full_name, canonical_url = parse_github_repo_full_name(repo_url_or_slug)
        if repo_metadata_override is not None:
            meta = {**repo_metadata_override, "full_name": full_name, "html_url": canonical_url}
        else:
            fetch = fetcher_fn or self._github_get_json
            meta = fetch(f"https://api.github.com/repos/{full_name}")

        cand = self.upsert_candidate(
            meta,
            hint_slot=slot_key,
            hint_track="direct_code" if slot_key else "",
            allow_low_stars=True,
        )
        arena_res = None
        if cand["track"] == "direct_code" and run_arena:
            arena_res = self.run_head_to_head_arena(cand, clone_fn=clone_fn, smoke_fn=smoke_fn)
        elif cand["track"] == "idea_watchlist":
            self.sync_watchlist_markdown()

        return {
            "ok": True,
            "candidate": cand,
            "arena": arena_res,
            "slot_matrix": self.get_slot_matrix(),
        }

    def run_daily_scout(
        self,
        *,
        trigger_source: str = "daily",
        dry_run: bool = False,
        max_arena_trials: int = 3,
        include_starred: bool | None = None,
        fetcher_fn: Callable[[str], Any] | None = None,
        clone_fn: Callable[[str, Path], tuple[bool, str]] | None = None,
        smoke_fn: Callable[[Path], dict[str, Any]] | None = None,
        lease_holder_id: str | None = None,
        lease_ttl_seconds: int = 900,
    ) -> dict[str, Any]:
        """Execute one full Daily GitHub Scout cycle (Discover + Star Sync -> 2-Track Triage -> Head-to-Head Arena -> Anti-Entropy).

        Protected by unified SQLite atomic execution leases (`global:heavy_slot` + `singleton:daily_scout`)
        so neither Director nor Maintenance can run overlapping heavy scout or build workloads.
        """
        lease_keys = ["global:heavy_slot", "singleton:daily_scout"]
        owned_lease = False
        active_holder = str(lease_holder_id or "").strip()
        lease_hb: ExecutionLeaseHeartbeat | None = None

        try:
            try:
                if active_holder:
                    if not self.db.verify_execution_leases(lease_keys, active_holder):
                        return {
                            "ok": True,
                            "deferred": True,
                            "reason": "lease_busy",
                            "conflicts": [],
                        }
                else:
                    active_holder = new_id("lease_scout")
                    lease_res = self.db.acquire_execution_leases(
                        lease_keys,
                        holder_id=active_holder,
                        workload_kind="daily_scout",
                        project_slug="",
                        ttl_seconds=lease_ttl_seconds,
                    )
                    if not lease_res.get("acquired"):
                        return {
                            "ok": True,
                            "deferred": True,
                            "reason": str(lease_res.get("reason") or "lease_busy"),
                            "conflicts": lease_res.get("conflicts") or [],
                        }
                    owned_lease = True
                    lease_hb = ExecutionLeaseHeartbeat(
                        self.db,
                        keys=lease_keys,
                        holder_id=active_holder,
                        ttl_seconds=lease_ttl_seconds,
                    ).start()
            except Exception as exc:
                return {
                    "ok": True,
                    "deferred": True,
                    "reason": "lease_error",
                    "error": str(exc)[:240],
                }

            return self._run_daily_scout_body(
                trigger_source=trigger_source,
                dry_run=dry_run,
                max_arena_trials=max_arena_trials,
                include_starred=include_starred,
                fetcher_fn=fetcher_fn,
                clone_fn=clone_fn,
                smoke_fn=smoke_fn,
            )
        finally:
            if lease_hb is not None:
                lease_hb.stop()
            if owned_lease and active_holder:
                try:
                    self.db.release_execution_leases(lease_keys, active_holder)
                except Exception:
                    pass

    def _run_daily_scout_body(
        self,
        *,
        trigger_source: str = "daily",
        dry_run: bool = False,
        max_arena_trials: int = 3,
        include_starred: bool | None = None,
        fetcher_fn: Callable[[str], Any] | None = None,
        clone_fn: Callable[[str, Path], tuple[bool, str]] | None = None,
        smoke_fn: Callable[[Path], dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Inner body of Daily GitHub Scout (called only after SQLite execution leases are held)."""
        self.ensure_default_slots()
        run_id = new_id("gscout")
        started_at = utc_now_iso()
        with self.db.transaction() as conn:
            conn.execute(
                """
                INSERT INTO github_scout_runs (id, trigger_source, status, dry_run, started_at)
                VALUES (?, ?, 'running', ?, ?)
                """,
                (run_id, trigger_source, 1 if dry_run else 0, started_at),
            )

        cfg = self.load_profiles_config()
        policy = cfg.get("policy") if isinstance(cfg.get("policy"), dict) else {}
        profiles = cfg.get("profiles") if isinstance(cfg.get("profiles"), list) else []
        profiles_scanned = 0
        candidates_found = 0
        direct_code_by_name: dict[str, dict[str, Any]] = {}
        watchlist_cnt = 0
        safety_rejected = 0
        arena_wins = 0
        arena_losses = 0
        starred_synced = 0
        errors: list[str] = []

        for prof in profiles:
            profiles_scanned += 1
            raw_items, err = self.fetch_profile_candidates(prof, fetcher_fn=fetcher_fn)
            if err:
                errors.append(f"{prof.get('id', 'profile')}: {err}")
            for item in raw_items:
                try:
                    cand = self.upsert_candidate(
                        item,
                        hint_slot=str(prof.get("slot_key") or ""),
                        hint_track=str(prof.get("track") or ""),
                    )
                    candidates_found += 1
                    if cand["track"] == "direct_code":
                        if cand["status"] == "discovered":
                            direct_code_by_name[cand["repo_full_name"]] = cand
                    elif cand["track"] == "idea_watchlist":
                        watchlist_cnt += 1
                except Exception:
                    continue

        # Optionally ingest authenticated user's own GitHub ⭐ Starred repos (live runs only unless explicitly requested)
        should_sync_starred = (
            bool(include_starred)
            if include_starred is not None
            else (fetcher_fn is None and bool(policy.get("include_user_starred")) and bool(_get_github_token()))
        )
        if should_sync_starred:
            star_res = self.sync_user_starred_repos(
                limit=int(policy.get("user_starred_limit") or 30),
                fetcher_fn=fetcher_fn,
            )
            if star_res.get("ok"):
                starred_synced = int(star_res.get("fetched") or 0)
                candidates_found += starred_synced
                watchlist_cnt += int(star_res.get("watchlisted") or 0)
                for sc in (star_res.get("candidates") or []):
                    if sc.get("track") == "direct_code" and sc.get("status") == "discovered":
                        with self.db.connection() as conn:
                            r = conn.execute(
                                "SELECT * FROM github_candidates WHERE repo_full_name = ?",
                                (sc["repo_full_name"],),
                            ).fetchone()
                        if r:
                            direct_code_by_name[sc["repo_full_name"]] = dict(r)
            elif star_res.get("error"):
                errors.append(f"user_starred: {star_res['error']}")

        direct_code_cands = list(direct_code_by_name.values())
        # Sort direct_code challengers by velocity & stars; cap sandbox trials per daily run (24GB RAM friendly!)
        direct_code_cands.sort(key=lambda c: (int(c.get("star_velocity") or 0), int(c.get("stars") or 0)), reverse=True)
        arena_results: list[dict[str, Any]] = []
        if not dry_run:
            for cand in direct_code_cands[: max(0, int(max_arena_trials))]:
                ares = self.run_head_to_head_arena(
                    cand,
                    run_id=run_id,
                    clone_fn=clone_fn,
                    smoke_fn=smoke_fn,
                )
                arena_results.append({"repo": cand["repo_full_name"], "slot_key": cand["slot_key"], **ares})
                if ares.get("verdict") == "safety_failed":
                    safety_rejected += 1
                elif ares.get("won"):
                    arena_wins += 1
                elif ares.get("verdict") != "smoke_passed_needs_benchmark":
                    arena_losses += 1

        cleanup = self.enforce_anti_entropy_cleanup()
        status = "failed" if (candidates_found == 0 and errors) else ("partial" if errors else "completed")
        summary = {
            "arena_results": arena_results,
            "errors": errors[:10],
            "starred_synced": starred_synced,
            "http_stats": dict(self._http_stats),
            "watchlist_path": cleanup["watchlist_path"],
            "retired_overflow": cleanup["retired_overflow"],
        }
        with self.db.transaction() as conn:
            conn.execute(
                """
                UPDATE github_scout_runs
                   SET status = ?, profiles_scanned = ?, candidates_found = ?,
                       direct_code_count = ?, watchlist_count = ?, rejected_safety_count = ?,
                       arena_wins = ?, arena_losses = ?, clones_cleaned = ?,
                       summary_json = ?, error = ?, finished_at = ?
                 WHERE id = ?
                """,
                (
                    status,
                    profiles_scanned,
                    candidates_found,
                    len(direct_code_cands),
                    watchlist_cnt,
                    safety_rejected,
                    arena_wins,
                    arena_losses,
                    int(cleanup["sandbox_clones_swept"]),
                    json.dumps(summary, ensure_ascii=False),
                    "; ".join(errors[:3])[:400],
                    utc_now_iso(),
                    run_id,
                ),
            )
            run_row = dict(conn.execute("SELECT * FROM github_scout_runs WHERE id = ?", (run_id,)).fetchone())
        run_row["summary"] = summary
        return {
            "ok": status != "failed",
            "run": run_row,
            "slot_matrix": cleanup["slot_matrix"],
        }

    def get_panel_summary(self) -> dict[str, Any]:
        """Only data displayed by the Director. Runtime initialization seeds slots."""
        with self.db.connection() as conn:
            slots = {
                r["slot_key"]: {**dict(r), "primary": None, "fallbacks": []}
                for r in conn.execute("SELECT slot_key, axis_focus FROM capability_slots ORDER BY slot_key")
            }
            for row in conn.execute(
                """SELECT slot_key, role, resource_id, arena_score, execution_ms, footprint_kb
                     FROM capability_slot_entries WHERE role IN ('primary', 'fallback') ORDER BY arena_score DESC"""
            ):
                slot = slots[row["slot_key"]]
                if row["role"] == "fallback":
                    slot["fallbacks"].append(dict(row))
                elif slot["primary"] is None:
                    slot["primary"] = dict(row)
            watchlist = [dict(r) for r in conn.execute(
                """SELECT repo_full_name, repo_url, stars, why_useful FROM github_candidates
                    WHERE track = 'idea_watchlist' AND status = 'watchlisted'
                    ORDER BY star_velocity DESC, stars DESC LIMIT 50"""
            )]
            latest = conn.execute("SELECT status FROM github_scout_runs ORDER BY started_at DESC LIMIT 1").fetchone()
            total = conn.execute("SELECT COUNT(*) FROM knowledge_radar_items").fetchone()[0]
        return {
            "ok": True, "slot_matrix": list(slots.values()), "watchlist": watchlist[:8],
            "watchlist_count": len(watchlist), "recent_runs": [dict(latest)] if latest else [],
            "knowledge_radar": {"total_items": total},
        }

    def get_scout_status(self) -> dict[str, Any]:
        self.ensure_default_slots()
        with self.db.connection() as conn:
            runs = [
                {**dict(r), "summary": _safe_json(r["summary_json"], {})}
                for r in conn.execute("SELECT * FROM github_scout_runs ORDER BY started_at DESC LIMIT 10").fetchall()
            ]
            watchlist = [
                {**dict(r), "topics": _safe_json(r["topics_json"], [])}
                for r in conn.execute(
                    """
                    SELECT repo_full_name, repo_url, stars, star_velocity, language, license,
                           topics_json, why_useful, future_trigger, triage_reason, last_seen_at
                      FROM github_candidates
                     WHERE track = 'idea_watchlist' AND status = 'watchlisted'
                     ORDER BY star_velocity DESC, stars DESC LIMIT 50
                    """
                ).fetchall()
            ]
            direct_recent = [
                {
                    **dict(r),
                    "topics": _safe_json(r["topics_json"], []),
                    "safety_report": _safe_json(r["safety_report_json"], {}),
                    "arena_report": _safe_json(r["arena_report_json"], {}),
                }
                for r in conn.execute(
                    """
                    SELECT * FROM github_candidates
                     WHERE track = 'direct_code'
                     ORDER BY CASE status
                         WHEN 'trial_passed' THEN 0
                         WHEN 'discovered' THEN 1
                         WHEN 'promoted' THEN 2
                         WHEN 'lost_arena' THEN 3
                         ELSE 4
                     END ASC, updated_at DESC LIMIT 40
                    """
                ).fetchall()
            ]
            counts_rows = conn.execute(
                "SELECT track, status, COUNT(*) AS cnt FROM github_candidates GROUP BY track, status"
            ).fetchall()
        counts: dict[str, int] = {}
        for cr in counts_rows:
            counts[f"{cr['track']}:{cr['status']}"] = int(cr["cnt"])
        brief = self.build_agent_tooling_brief()
        return {
            "ok": True,
            "slot_matrix": self.get_slot_matrix(),
            "blueprints": self.list_blueprints(limit=40),
            "watchlist": watchlist,
            "direct_code_candidates": direct_recent,
            "recent_runs": runs,
            "candidate_counts": counts,
            "cache_stats": {
                **self._http_stats,
                "cache_dir": str(self.cache_dir),
                "github_token_active": bool(_get_github_token()),
            },
            "tooling_brief_preview": brief,
            "tooling_brief_tokens_est": max(1, (len(brief.encode("utf-8")) + 3) // 4) if brief else 0,
            "watchlist_md_path": self.watchlist_md_path.relative_to(self.sf_root).as_posix(),
            "knowledge_radar": self.get_knowledge_radar_status(limit=12),
        }

    # ── 24/7 Multi-Source Knowledge Radar (GitHub + HN + HuggingFace + arXiv) ─

    def _http_get_text(self, url: str, *, timeout: float = 12.0) -> str:
        req = urllib.request.Request(
            url,
            headers={"User-Agent": "SoftwareFactory-KnowledgeRadar/1.0 (+https://github.com/paducwork-bot/SoftwareFactory)"},
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.read().decode("utf-8", errors="replace")

    def should_run_knowledge_radar_now(self, *, interval_hours: float = 6.0) -> bool:
        """Return True if multi-source knowledge radar has not refreshed in the last `interval_hours` (24/7 auto-update)."""
        if "unittest" in sys.modules and os.environ.get("SF_ENABLE_TEST_KNOWLEDGE_RADAR") != "1":
            return False
        cutoff = (datetime.now(timezone.utc) - timedelta(hours=max(1.0, float(interval_hours)))).strftime(
            "%Y-%m-%dT%H:%M:%S.%fZ"
        )
        try:
            with self.db.connection() as conn:
                row = conn.execute(
                    "SELECT id FROM knowledge_radar_items WHERE last_seen_at >= ? LIMIT 1",
                    (cutoff,),
                ).fetchone()
            return row is None
        except Exception:
            return False

    def refresh_multi_source_knowledge_radar(
        self,
        *,
        http_get_fn: Callable[[str], str] | None = None,
        limit_per_source: int = 8,
    ) -> dict[str, Any]:
        """Pull fresh engineering & AI-agent knowledge from Hacker News, HuggingFace Papers, arXiv, and GitHub Radar."""
        fetch = http_get_fn or self._http_get_text
        now = utc_now_iso()
        lim = max(2, min(20, int(limit_per_source)))
        collected: list[dict[str, Any]] = []
        errors: list[str] = []

        # 1) Hacker News (Algolia public JSON API — AI agents, LLMs, Web/TS/Python/SQLite perf)
        try:
            hn_url = (
                "https://hn.algolia.com/api/v1/search_by_date?tags=story"
                "&numericFilters=points%3E60"
                f"&hitsPerPage={lim}"
            )
            hn_data = json.loads(fetch(hn_url))
            for hit in (hn_data.get("hits") or [])[:lim]:
                oid = str(hit.get("objectID") or "").strip()
                title = str(hit.get("title") or "").strip()
                url = str(hit.get("url") or f"https://news.ycombinator.com/item?id={oid}").strip()
                if not oid or not title:
                    continue
                collected.append({
                    "source": "hackernews",
                    "external_id": oid,
                    "title": title[:220],
                    "url": url,
                    "summary": f"HN {int(hit.get('points') or 0)} pts · {int(hit.get('num_comments') or 0)} comments",
                    "tags": ["hackernews", "engineering"],
                    "score": float(hit.get("points") or 0),
                    "published_at": str(hit.get("created_at") or ""),
                })
        except Exception as exc:
            errors.append(f"hackernews: {str(exc)[:140]}")

        # 2) HuggingFace Daily Papers (public JSON API — curated AI/LLM/Agent research)
        try:
            hf_raw = json.loads(fetch("https://huggingface.co/api/daily_papers"))
            if isinstance(hf_raw, list):
                for entry in hf_raw[:lim]:
                    paper = entry.get("paper") if isinstance(entry.get("paper"), dict) else entry
                    pid = str(paper.get("id") or entry.get("id") or "").strip()
                    title = str(paper.get("title") or entry.get("title") or "").strip()
                    if not pid or not title:
                        continue
                    summ = str(paper.get("summary") or entry.get("summary") or "").replace("\n", " ").strip()[:240]
                    upvotes = float(paper.get("upvotes") or entry.get("upvotes") or 0)
                    collected.append({
                        "source": "huggingface",
                        "external_id": pid,
                        "title": title[:220],
                        "url": f"https://huggingface.co/papers/{pid}",
                        "summary": summ or "HuggingFace Daily Paper",
                        "tags": ["huggingface", "ai-paper"],
                        "score": upvotes,
                        "published_at": str(entry.get("publishedAt") or paper.get("publishedAt") or ""),
                    })
        except Exception as exc:
            errors.append(f"huggingface: {str(exc)[:140]}")

        # 3) arXiv cs.SE + cs.AI Atom Feed (latest software engineering & autonomous agent papers)
        try:
            ax_url = (
                "https://export.arxiv.org/api/query?"
                "search_query=cat:cs.SE+OR+cat:cs.AI&sortBy=submittedDate&sortOrder=descending"
                f"&max_results={lim}"
            )
            xml_text = fetch(ax_url)
            root = ET.fromstring(xml_text)
            ns = {"a": "http://www.w3.org/2005/Atom"}
            for ent in root.findall("a:entry", ns)[:lim]:
                eid = (ent.findtext("a:id", "", ns) or "").strip()
                title = " ".join((ent.findtext("a:title", "", ns) or "").split())
                summ = " ".join((ent.findtext("a:summary", "", ns) or "").split())[:240]
                pub = (ent.findtext("a:published", "", ns) or "").strip()
                if not eid or not title:
                    continue
                short_id = eid.rsplit("/", 1)[-1]
                collected.append({
                    "source": "arxiv",
                    "external_id": short_id,
                    "title": title[:220],
                    "url": eid,
                    "summary": summ,
                    "tags": ["arxiv", "cs.SE", "cs.AI"],
                    "score": 10.0,
                    "published_at": pub,
                })
        except Exception as exc:
            errors.append(f"arxiv: {str(exc)[:140]}")

        # 4) GitHub Radar (high-velocity / top repos already tracked in github_candidates)
        try:
            with self.db.connection() as conn:
                gh_rows = conn.execute(
                    """
                    SELECT repo_full_name, repo_url, stars, star_velocity, why_useful, last_seen_at
                      FROM github_candidates
                     WHERE status IN ('watchlisted', 'discovered', 'trial_passed', 'promoted')
                     ORDER BY star_velocity DESC, stars DESC
                     LIMIT ?
                    """,
                    (lim,),
                ).fetchall()
            for r in gh_rows:
                collected.append({
                    "source": "github",
                    "external_id": str(r["repo_full_name"]),
                    "title": f"{r['repo_full_name']} (★{r['stars']})",
                    "url": str(r["repo_url"]),
                    "summary": str(r["why_useful"] or "High-signal GitHub repository")[:240],
                    "tags": ["github", "radar"],
                    "score": float(int(r["star_velocity"] or 0) * 10 + int(r["stars"] or 0) / 100.0),
                    "published_at": str(r["last_seen_at"] or ""),
                })
        except Exception:
            pass

        upserted = 0
        with self.db.transaction() as conn:
            for item in collected:
                conn.execute(
                    """
                    INSERT INTO knowledge_radar_items (
                        id, source, external_id, title, url, summary, tags_json, score,
                        published_at, discovered_at, last_seen_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(source, external_id) DO UPDATE SET
                        title = excluded.title,
                        url = excluded.url,
                        summary = excluded.summary,
                        tags_json = excluded.tags_json,
                        score = excluded.score,
                        published_at = excluded.published_at,
                        last_seen_at = excluded.last_seen_at
                    """,
                    (
                        new_id("krad"),
                        item["source"],
                        item["external_id"],
                        item["title"],
                        item["url"],
                        item["summary"],
                        json.dumps(item.get("tags") or [], ensure_ascii=False),
                        float(item.get("score") or 0.0),
                        item.get("published_at") or "",
                        now,
                        now,
                    ),
                )
                upserted += 1

        digest_rel = self.sync_knowledge_digest_markdown()
        status = self.get_knowledge_radar_status(limit=24)
        return {
            "ok": True,
            "upserted": upserted,
            "errors": errors,
            "digest_path": digest_rel,
            **{k: v for k, v in status.items() if k != "ok"},
        }

    def sync_knowledge_digest_markdown(self, *, max_items: int = 40) -> str:
        """Persist curated 24/7 Multi-Source Knowledge Digest into `knowledge-base/tech-radar/multi-source-digest.md`."""
        with self.db.connection() as conn:
            rows = [
                dict(r)
                for r in conn.execute(
                    """
                    SELECT source, title, url, summary, score, published_at, last_seen_at
                      FROM knowledge_radar_items
                     ORDER BY last_seen_at DESC, score DESC
                     LIMIT ?
                    """,
                    (max(10, int(max_items)),),
                ).fetchall()
            ]
        self.knowledge_digest_path.parent.mkdir(parents=True, exist_ok=True)
        lines = [
            "# Multi-Source 24/7 Tech & AI Knowledge Radar Digest",
            "",
            "> Tự động thu thập & chắt lọc 24/7 từ **GitHub**, **Hacker News**, **HuggingFace Daily Papers**, và **arXiv (cs.SE / cs.AI)** để nạp vào ngữ cảnh AI Agent của SoftwareFactory.",
            f"> Cập nhật lần cuối: `{utc_now_iso()}` · Tổng tín hiệu đang lưu: `{len(rows)}`",
            "",
            "| Nguồn | Tiêu đề | Điểm / Tín hiệu | Tóm tắt ngắn |",
            "|---|---|---:|---|",
        ]
        if not rows:
            lines.append("| — | *(Chưa có dữ liệu)* | — | Chạy Refresh Knowledge Radar để thu thập |")
        else:
            for r in rows:
                src = str(r["source"]).replace("|", "/")
                title = str(r["title"]).replace("|", "/").replace("\n", " ")[:110]
                url = str(r["url"])
                sc = f"{float(r.get('score') or 0):.0f}"
                summ = str(r.get("summary") or "—").replace("|", "/").replace("\n", " ")[:150]
                lines.append(f"| `{src}` | [{title}]({url}) | {sc} | {summ} |")
        lines.append("")
        self.knowledge_digest_path.write_text("\n".join(lines), encoding="utf-8")
        return self.knowledge_digest_path.relative_to(self.sf_root).as_posix()

    def get_knowledge_radar_status(self, *, limit: int = 24) -> dict[str, Any]:
        try:
            with self.db.connection() as conn:
                rows = [
                    {**dict(r), "tags": _safe_json(r["tags_json"], [])}
                    for r in conn.execute(
                        """
                        SELECT id, source, external_id, title, url, summary, tags_json, score, published_at, last_seen_at
                          FROM knowledge_radar_items
                         ORDER BY last_seen_at DESC, score DESC
                         LIMIT ?
                        """,
                        (max(1, min(100, int(limit))),),
                    ).fetchall()
                ]
                cnt_rows = conn.execute(
                    "SELECT source, COUNT(*) AS cnt, MAX(last_seen_at) AS latest FROM knowledge_radar_items GROUP BY source"
                ).fetchall()
            sources_counts = {str(r["source"]): int(r["cnt"]) for r in cnt_rows}
            latest_ts = max((str(r["latest"] or "") for r in cnt_rows), default="")
            return {
                "ok": True,
                "total_items": sum(sources_counts.values()),
                "sources_counts": sources_counts,
                "last_updated_at": latest_ts,
                "digest_path": self.knowledge_digest_path.relative_to(self.sf_root).as_posix(),
                "items": rows,
            }
        except Exception as exc:
            return {
                "ok": False,
                "total_items": 0,
                "sources_counts": {},
                "last_updated_at": "",
                "digest_path": self.knowledge_digest_path.relative_to(self.sf_root).as_posix(),
                "items": [],
                "error": str(exc)[:200],
            }

    def should_run_daily_now(self) -> bool:
        """Return True if no completed daily scout ran in the last 23 hours."""
        cutoff = (datetime.now(timezone.utc) - timedelta(hours=23)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        with self.db.connection() as conn:
            row = conn.execute(
                "SELECT id FROM github_scout_runs WHERE status IN ('completed', 'partial') AND started_at >= ? LIMIT 1",
                (cutoff,),
            ).fetchone()
        return row is None
