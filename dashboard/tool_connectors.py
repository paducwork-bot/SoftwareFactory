#!/usr/bin/env python3
"""
Software Factory — Tools, Plugins & MCP Connector Engine ("Công cụ Tay Chân")
=============================================================================
Unified connector registry, host discovery, live connection tester, MCP JSON
importer, and multi-agent sync engine (Antigravity, Codex, Claude Code,
Gemini CLI, Cursor).

Design principles:
  1. Zero external dependencies (Python standard library only, incl. tomllib).
  2. Strict WD_BLACK persistence: `dashboard/data/tool-connectors-config.json`
     (chmod 0o600, gitignored). Never writes caches/secrets to internal SSD.
  3. Never exposes secret tokens/keys/headers in API responses (masked via `••••••••`).
  4. Real read-only host discovery across AGY, Codex, Claude, Gemini, Cursor,
     CLI binaries (`wrangler`, `cf`, `gh`, `rclone`, `gdrive`, `docker`, etc.),
     and local skill directories.
  5. Safe, explicit sync to agent configs with automatic `.sf-bak` backups.
"""

from __future__ import annotations

import fcntl
import json
import os
import re
import secrets
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Any

_DASHBOARD_DIR = str(Path(__file__).resolve().parent)
if _DASHBOARD_DIR not in sys.path:
    sys.path.insert(0, _DASHBOARD_DIR)

from connectors.mcp_probe import (  # noqa: E402, F401
    _probe_http_mcp,
    _probe_stdio_mcp,
    _probe_telegram_bot_token,
)

SF_ROOT = Path(os.environ.get("SF_ROOT") or Path(__file__).resolve().parent.parent)
WD_BLACK_SYSTEM = Path(os.environ.get("SF_STORAGE_VOLUME", "/Volumes/WD_BLACK")) / "System"
HOME_DIR = Path.home()

DATA_DIR = SF_ROOT / "dashboard" / "data"
CONFIG_PATH = DATA_DIR / "tool-connectors-config.json"
TG_MCP_SCRIPT = SF_ROOT / "dashboard" / "mcp_servers" / "telegram_mtproto_mcp.py"
TG_AUTH_HELPER_SCRIPT = SF_ROOT / "dashboard" / "mcp_servers" / "telegram_auth_helper.py"

_TG_AUTH_FLOWS_LOCK = threading.Lock()
_TG_AUTH_FLOWS: dict[str, dict[str, Any]] = {}
_TG_AUTH_FLOW_TTL_SECONDS = 600


def _resolve_pyrogram_python() -> str:
    """Resolve a WD_BLACK Python interpreter that has Pyrogram installed (or fallback to sys.executable)."""
    candidates = [
        os.environ.get("SF_TELEGRAM_PYTHON", "").strip(),
        str(SF_ROOT / "projects/automation/feedcontrolbot/app/feedcrawler-runner/.venv/bin/python"),
        str(WD_BLACK_SYSTEM / "Environments/sf-mcp-venv/bin/python"),
        str(WD_BLACK_SYSTEM / "Environments/factory_env/bin/python"),
    ]
    for cand in candidates:
        if not cand:
            continue
        p = Path(cand)
        if p.is_file() and os.access(p, os.X_OK):
            site_pkgs = list(p.parent.parent.glob("lib/python*/site-packages/pyrogram"))
            if site_pkgs:
                return str(p)
    return sys.executable

_LOCK = threading.Lock()
SECRET_KEY_RE = re.compile(
    r"(KEY|TOKEN|SECRET|PASSWORD|PASS|AUTH|COOKIE|BEARER|CREDENTIAL|PRIVATE|HASH|SESSION|DATABASE_URL|DSN|CONN_STR|CONNECTION_STRING)",
    re.IGNORECASE,
)
_URL_CRED_RE = re.compile(r"([a-zA-Z][a-zA-Z0-9+.-]*://[^:/\s@]+:)([^@\s/]+)(@)")
MASK_SENTINEL = "••••••••"

EXTRA_BIN_DIRS = [
    str(WD_BLACK_SYSTEM / "Environments/npm-global/bin"),
    str(WD_BLACK_SYSTEM / "Environments/pnpm"),
    str(WD_BLACK_SYSTEM / "Environments/bun/bin"),
    str(WD_BLACK_SYSTEM / "Environments/uv-tools/bin"),
    str(WD_BLACK_SYSTEM / "Environments/pipx/bin"),
    str(WD_BLACK_SYSTEM / "Environments/cargo/bin"),
    str(WD_BLACK_SYSTEM / "Environments/go/bin"),
    str(HOME_DIR / ".local/bin"),
    str(HOME_DIR / ".gemini/antigravity/bin"),
    str(HOME_DIR / ".gemini/config/plugins/gdrive/bin"),
    "/opt/homebrew/bin",
    "/opt/homebrew/sbin",
    "/usr/local/bin",
]

TARGET_AGENTS: list[dict[str, Any]] = [
    {
        "id": "agy_local",
        "label": "Antigravity",
        "short": "AGY",
        "config_path": str(HOME_DIR / ".gemini/antigravity/mcp_config.json"),
        "format": "json_mcpServers",
    },
    {
        "id": "codex_local",
        "label": "OpenAI Codex",
        "short": "Codex",
        "config_path": str(HOME_DIR / ".codex/config.toml"),
        "format": "toml_codex",
    },
    {
        "id": "claude_local",
        "label": "Claude Code",
        "short": "Claude",
        "config_path": str(HOME_DIR / ".claude.json"),
        "format": "json_mcpServers",
    },
    {
        "id": "gemini_local",
        "label": "Gemini CLI",
        "short": "Gemini",
        "config_path": str(HOME_DIR / ".gemini/settings.json"),
        "format": "json_mcpServers",
    },
    {
        "id": "cursor_local",
        "label": "Cursor",
        "short": "Cursor",
        "config_path": str(HOME_DIR / ".cursor/mcp.json"),
        "format": "json_mcpServers",
    },
]
TARGET_AGENT_MAP = {a["id"]: a for a in TARGET_AGENTS}

CATEGORIES: list[dict[str, str]] = [
    {"id": "all", "label": "Tất cả"},
    {"id": "cloud", "label": "Cloud & Infra"},
    {"id": "storage", "label": "Drive & Storage"},
    {"id": "code", "label": "Code & Git"},
    {"id": "browser", "label": "Browser & QA"},
    {"id": "database", "label": "Databases"},
    {"id": "comms", "label": "Design & Comms"},
    {"id": "knowledge", "label": "Docs & Search"},
    {"id": "plugins", "label": "Plugins & Skills"},
    {"id": "custom", "label": "Custom"},
]

# ── Built-in Curated Catalog (AGY Marketplace + Codex Connectors style) ──

CONNECTOR_CATALOG: list[dict[str, Any]] = [
    {
        "id": "cloudflare",
        "name": "Cloudflare",
        "kind": "hybrid",
        "category": "cloud",
        "icon_key": "cloudflare",
        "provider": "Cloudflare",
        "short_desc": "Workers, D1, R2, KV, DNS, Pages & Observability via CLI + MCP",
        "description": "Kết nối toàn diện Cloudflare cho agent: triển khai & debug Workers (`wrangler` / `cf`), truy vấn D1/R2/KV, quản lý DNS/Tunnel và đọc docs qua Cloudflare MCP.",
        "binaries": ["wrangler", "cf"],
        "mcp_server_key": "cloudflare",
        "mcp_match_names": ["cloudflare", "cloudflare_cloudflare", "cf"],
        "plugin_match_names": ["cloudflare"],
        "mcp": {
            "transport": "streamable-http",
            "url": "https://mcp.cloudflare.com/mcp",
            "command": "",
            "args": [],
            "headers": {},
        },
        "env_keys": ["CLOUDFLARE_API_TOKEN", "CLOUDFLARE_ACCOUNT_ID"],
        "auth_paths": [
            str(HOME_DIR / ".wrangler/config/default.toml"),
            str(HOME_DIR / ".config/.wrangler/config/default.toml"),
            str(HOME_DIR / ".cf"),
        ],
        "login_cmd": "wrangler login",
        "install_cmd": "source /Volumes/WD_BLACK/System/Scripts/wd_black_env.sh && npm install -g wrangler",
        "probe_cmd": ["wrangler", "whoami"],
        "capabilities": ["Workers Deploy & Logs", "D1 / R2 / KV Storage", "DNS & Zones", "Cloudflare MCP Docs & API"],
        "docs_url": "https://developers.cloudflare.com/agents/model-context-protocol/",
    },
    {
        "id": "google_drive",
        "name": "Google Drive",
        "kind": "hybrid",
        "category": "storage",
        "icon_key": "gdrive",
        "provider": "Google Workspace",
        "short_desc": "Browse, upload, export Drive files & encrypted offsite backup",
        "description": "Kết nối Google Drive qua AGY `gdrive` plugin, `rclone` remote (backup DB mã hoá trong `scripts/backup-to-google-drive.sh`) hoặc Google Drive MCP.",
        "binaries": ["gdrive", "rclone"],
        "mcp_server_key": "gdrive",
        "mcp_match_names": ["gdrive", "google-drive", "google_drive"],
        "plugin_match_names": ["gdrive"],
        "mcp": {
            "transport": "stdio",
            "url": "",
            "command": "npx",
            "args": ["-y", "@modelcontextprotocol/server-gdrive"],
            "headers": {},
        },
        "env_keys": ["SF_RCLONE_REMOTE", "SF_BACKUP_DIR", "GDRIVE_CREDENTIALS_PATH"],
        "auth_paths": [
            str(HOME_DIR / ".config/rclone/rclone.conf"),
            str(HOME_DIR / ".gemini/config/plugins/gdrive"),
        ],
        "login_cmd": "rclone config  # hoặc kết nối Google OAuth trong Antigravity Plugins",
        "install_cmd": "brew install rclone",
        "probe_cmd": ["rclone", "listremotes"],
        "capabilities": ["Search & List Drive", "Upload / Export PDF & MD", "Permissions & Comments", "Encrypted Offsite Backup"],
        "docs_url": "https://rclone.org/drive/",
    },
    {
        "id": "google_workspace",
        "name": "Google Workspace",
        "kind": "plugin",
        "category": "storage",
        "icon_key": "gworkspace",
        "provider": "Google",
        "short_desc": "Google Docs, Sheets, Slides, Gmail & Calendar connectors",
        "description": "Bộ công cụ văn phòng Google (Docs, Sheets, Slides, Gmail, Calendar) cho phép agent đọc/ghi tài liệu, bảng tính và lịch làm việc.",
        "binaries": ["gdocs", "gsheets", "gslides", "gmail", "gcal"],
        "mcp_server_key": "google-workspace",
        "mcp_match_names": ["google-workspace", "gdocs", "gsheets", "gmail", "gcal"],
        "plugin_match_names": ["gdocs", "gsheets", "gslides", "gmail", "gcal"],
        "mcp": None,
        "env_keys": ["GOOGLE_APPLICATION_CREDENTIALS"],
        "auth_paths": [
            str(HOME_DIR / ".gemini/config/plugins/gdocs"),
            str(HOME_DIR / ".gemini/config/plugins/gsheets"),
        ],
        "login_cmd": "Kết nối Google Workspace plugin trong Antigravity hoặc OAuth CLI",
        "install_cmd": "",
        "probe_cmd": None,
        "capabilities": ["Google Docs Read/Draft", "Google Sheets Read/Write", "Google Slides Export", "Calendar & Gmail"],
        "docs_url": "https://developers.google.com/workspace",
    },
    {
        "id": "github",
        "name": "GitHub",
        "kind": "hybrid",
        "category": "code",
        "icon_key": "github",
        "provider": "GitHub",
        "short_desc": "Repos, Pull Requests, Issues, Actions & Code Search",
        "description": "Kết nối GitHub CLI (`gh`) và GitHub MCP để agent tạo PR, review code, đọc Actions logs, quản lý Issues và làm giàu Resource Registry.",
        "binaries": ["gh"],
        "mcp_server_key": "github",
        "mcp_match_names": ["github", "github-mcp"],
        "plugin_match_names": ["github"],
        "mcp": {
            "transport": "streamable-http",
            "url": "https://api.githubcopilot.com/mcp/",
            "command": "",
            "args": [],
            "headers": {},
        },
        "env_keys": ["GITHUB_TOKEN", "GH_TOKEN"],
        "auth_paths": [
            str(HOME_DIR / ".config/gh/hosts.yml"),
        ],
        "login_cmd": "gh auth login",
        "install_cmd": "brew install gh",
        "probe_cmd": ["gh", "auth", "status"],
        "capabilities": ["PR & Review Automation", "Issues & Releases", "GitHub Actions Logs", "Repo & Code Search"],
        "docs_url": "https://github.com/github/github-mcp-server",
    },
    {
        "id": "chrome_devtools_mcp",
        "name": "Chrome DevTools MCP",
        "kind": "mcp",
        "category": "browser",
        "icon_key": "chrome",
        "provider": "Chrome DevTools",
        "short_desc": "DOM inspection, Console/Network capture, Screenshots & CWV",
        "description": "Cho phép agent điều khiển và debug trình duyệt Chrome thật qua Chrome DevTools Protocol — dùng chung với `shared/chrome-profiles/` trên WD_BLACK.",
        "binaries": ["npx"],
        "mcp_server_key": "chrome-devtools",
        "mcp_match_names": ["chrome-devtools", "chrome_devtools", "devtools"],
        "plugin_match_names": ["chrome-devtools-plugin", "chrome-devtools"],
        "mcp": {
            "transport": "stdio",
            "url": "",
            "command": "npx",
            "args": ["-y", "chrome-devtools-mcp@latest"],
            "headers": {},
        },
        "env_keys": [],
        "auth_paths": [],
        "login_cmd": "",
        "install_cmd": "source /Volumes/WD_BLACK/System/Scripts/wd_black_env.sh && npx -y chrome-devtools-mcp@latest --help",
        "probe_cmd": None,
        "capabilities": ["Live DOM & CSS Inspect", "Console & Network Logs", "Visual Screenshots", "Performance / CWV Trace"],
        "docs_url": "https://github.com/ChromeDevTools/chrome-devtools-mcp",
    },
    {
        "id": "playwright_mcp",
        "name": "Playwright MCP",
        "kind": "mcp",
        "category": "browser",
        "icon_key": "playwright",
        "provider": "Microsoft",
        "short_desc": "Structured browser automation & E2E verification",
        "description": "Tự động hoá trình duyệt bằng Accessibility Tree nhẹ & chính xác cho E2E test, chụp ảnh bằng chứng Verification (lưu cache browser trên WD_BLACK).",
        "binaries": ["npx", "playwright"],
        "mcp_server_key": "playwright",
        "mcp_match_names": ["playwright", "playwright-mcp"],
        "plugin_match_names": ["playwright"],
        "mcp": {
            "transport": "stdio",
            "url": "",
            "command": "npx",
            "args": ["-y", "@playwright/mcp@latest"],
            "headers": {},
        },
        "env_keys": ["PLAYWRIGHT_BROWSERS_PATH"],
        "auth_paths": [],
        "login_cmd": "",
        "install_cmd": "source /Volumes/WD_BLACK/System/Scripts/wd_black_env.sh && npx -y @playwright/mcp@latest --help",
        "probe_cmd": None,
        "capabilities": ["Click / Fill / Navigate", "Accessibility Snapshots", "E2E Smoke Flows", "Multi-tab Verification"],
        "docs_url": "https://github.com/microsoft/playwright-mcp",
    },
    {
        "id": "docker",
        "name": "Docker Engine",
        "kind": "cli_tool",
        "category": "cloud",
        "icon_key": "docker",
        "provider": "Docker",
        "short_desc": "Containers, Compose services & local build pipelines",
        "description": "Quản lý container, Docker Compose và image build (dữ liệu VM/image định tuyến sang `/Volumes/WD_BLACK/DockerData`).",
        "binaries": ["docker"],
        "mcp_server_key": "docker",
        "mcp_match_names": ["docker"],
        "plugin_match_names": ["docker"],
        "mcp": None,
        "env_keys": ["DOCKER_HOST"],
        "auth_paths": [
            str(HOME_DIR / ".docker/config.json"),
        ],
        "login_cmd": "docker login",
        "install_cmd": "brew install --cask docker",
        "probe_cmd": ["docker", "info", "--format", "{{.ServerVersion}}"],
        "capabilities": ["Container Logs & Exec", "Docker Compose Stacks", "Image Build & Inspect", "WD_BLACK Storage Aware"],
        "docs_url": "https://docs.docker.com/reference/cli/docker/",
    },
    {
        "id": "postgres_sqlite",
        "name": "PostgreSQL & SQLite",
        "kind": "hybrid",
        "category": "database",
        "icon_key": "database",
        "provider": "SQL Databases",
        "short_desc": "Schema inspection, read-only SQL queries & migration checks",
        "description": "Kết nối PostgreSQL (`psql` + Postgres MCP) và SQLite (`sqlite3`) để agent tra cứu schema, kiểm tra dữ liệu và xác minh migration an toàn.",
        "binaries": ["psql", "sqlite3"],
        "mcp_server_key": "postgres",
        "mcp_match_names": ["postgres", "postgresql", "sqlite"],
        "plugin_match_names": [],
        "mcp": {
            "transport": "stdio",
            "url": "",
            "command": "npx",
            "args": ["-y", "@modelcontextprotocol/server-postgres"],
            "headers": {},
        },
        "env_keys": ["DATABASE_URL"],
        "auth_paths": [
            str(HOME_DIR / ".pgpass"),
        ],
        "login_cmd": "",
        "install_cmd": "brew install libpq sqlite",
        "probe_cmd": ["sqlite3", "--version"],
        "capabilities": ["Schema Introspection", "Read-Only SQL Query", "Index & Plan Explain", "Local SQLite & PG"],
        "docs_url": "https://github.com/modelcontextprotocol/servers",
    },
    {
        "id": "supabase",
        "name": "Supabase",
        "kind": "hybrid",
        "category": "database",
        "icon_key": "supabase",
        "provider": "Supabase",
        "short_desc": "Postgres DB, Auth, RLS policies, Storage & Edge Functions",
        "description": "Kết nối Supabase CLI và Supabase MCP để agent quản lý migration, kiểm tra RLS policy, đọc logs và gọi Management API.",
        "binaries": ["supabase"],
        "mcp_server_key": "supabase",
        "mcp_match_names": ["supabase"],
        "plugin_match_names": ["supabase"],
        "mcp": {
            "transport": "streamable-http",
            "url": "https://mcp.supabase.com/mcp",
            "command": "",
            "args": [],
            "headers": {},
        },
        "env_keys": ["SUPABASE_ACCESS_TOKEN", "SUPABASE_PROJECT_REF"],
        "auth_paths": [
            str(HOME_DIR / ".supabase/access-token"),
            str(HOME_DIR / ".supabase"),
        ],
        "login_cmd": "supabase login",
        "install_cmd": "brew install supabase/tap/supabase",
        "probe_cmd": ["supabase", "--version"],
        "capabilities": ["SQL & Migrations", "RLS Policy Audit", "Edge Functions", "Auth & Storage"],
        "docs_url": "https://supabase.com/docs/guides/getting-started/mcp",
    },
    {
        "id": "vercel",
        "name": "Vercel",
        "kind": "hybrid",
        "category": "cloud",
        "icon_key": "vercel",
        "provider": "Vercel",
        "short_desc": "Frontend deployments, Preview URLs, Logs & Env Vars",
        "description": "Kết nối Vercel CLI và Vercel MCP để theo dõi build logs, kiểm tra preview deployment và đồng bộ biến môi trường.",
        "binaries": ["vercel"],
        "mcp_server_key": "vercel",
        "mcp_match_names": ["vercel"],
        "plugin_match_names": ["vercel"],
        "mcp": {
            "transport": "streamable-http",
            "url": "https://mcp.vercel.com",
            "command": "",
            "args": [],
            "headers": {},
        },
        "env_keys": ["VERCEL_TOKEN", "VERCEL_ORG_ID"],
        "auth_paths": [
            str(HOME_DIR / "Library/Application Support/com.vercel.cli/auth.json"),
            str(HOME_DIR / ".local/share/com.vercel.cli/auth.json"),
        ],
        "login_cmd": "vercel login",
        "install_cmd": "source /Volumes/WD_BLACK/System/Scripts/wd_black_env.sh && npm install -g vercel",
        "probe_cmd": ["vercel", "whoami"],
        "capabilities": ["Deployment Status", "Build & Runtime Logs", "Preview Inspection", "Project Env Vars"],
        "docs_url": "https://vercel.com/docs/mcp/vercel-mcp",
    },
    {
        "id": "filesystem_mcp",
        "name": "Filesystem MCP",
        "kind": "mcp",
        "category": "storage",
        "icon_key": "folder",
        "provider": "MCP Reference",
        "short_desc": "Scoped workspace file access for MCP-native clients",
        "description": "Cung cấp quyền đọc/tìm kiếm/chỉnh sửa file có giới hạn thư mục (mặc định khoá trong `/Volumes/WD_BLACK/Documents/SoftwareFactory`).",
        "binaries": ["npx"],
        "mcp_server_key": "filesystem",
        "mcp_match_names": ["filesystem", "fs"],
        "plugin_match_names": [],
        "mcp": {
            "transport": "stdio",
            "url": "",
            "command": "npx",
            "args": ["-y", "@modelcontextprotocol/server-filesystem", str(SF_ROOT)],
            "headers": {},
        },
        "env_keys": [],
        "auth_paths": [],
        "login_cmd": "",
        "install_cmd": "",
        "probe_cmd": None,
        "capabilities": ["Scoped Directory Tree", "Read / Search Files", "Safe Workspace Guard"],
        "docs_url": "https://github.com/modelcontextprotocol/servers/tree/main/src/filesystem",
    },
    {
        "id": "context7_mcp",
        "name": "Context7 Docs",
        "kind": "mcp",
        "category": "knowledge",
        "icon_key": "docs",
        "provider": "Upstash",
        "short_desc": "Live, version-accurate library & framework docs for agents",
        "description": "Tra cứu tài liệu API mới nhất theo đúng phiên bản thư viện (Next.js, Hono, Cloudflare Workers, React, Tailwind...) tránh hallucination.",
        "binaries": ["npx"],
        "mcp_server_key": "context7",
        "mcp_match_names": ["context7"],
        "plugin_match_names": ["context7"],
        "mcp": {
            "transport": "stdio",
            "url": "",
            "command": "npx",
            "args": ["-y", "@upstash/context7-mcp"],
            "headers": {},
        },
        "env_keys": ["CONTEXT7_API_KEY"],
        "env_optional": True,
        "auth_paths": [],
        "login_cmd": "",
        "install_cmd": "",
        "probe_cmd": None,
        "capabilities": ["Resolve Library IDs", "Fetch Latest Code Snippets", "Version-Pinned API Docs"],
        "docs_url": "https://github.com/upstash/context7",
    },
    {
        "id": "figma_mcp",
        "name": "Figma",
        "kind": "mcp",
        "category": "comms",
        "icon_key": "figma",
        "provider": "Figma",
        "short_desc": "Design frames, tokens, components & Code Connect",
        "description": "Đọc trực tiếp layout, spacing, color tokens và component tree từ Figma để agent dựng UI sát thiết kế.",
        "binaries": [],
        "mcp_server_key": "figma",
        "mcp_match_names": ["figma", "figma-desktop"],
        "plugin_match_names": ["figma"],
        "mcp": {
            "transport": "streamable-http",
            "url": "https://mcp.figma.com/mcp",
            "command": "",
            "args": [],
            "headers": {},
        },
        "env_keys": ["FIGMA_API_KEY"],
        "auth_paths": [],
        "login_cmd": "",
        "install_cmd": "",
        "probe_cmd": None,
        "capabilities": ["Frame & Layer Tree", "Design Tokens & Variables", "Code Connect Mapping", "Node Screenshots"],
        "docs_url": "https://help.figma.com/hc/en-us/articles/32132100833559",
    },
    {
        "id": "notion_mcp",
        "name": "Notion",
        "kind": "mcp",
        "category": "knowledge",
        "icon_key": "notion",
        "provider": "Notion",
        "short_desc": "Search specs, product docs & knowledge databases",
        "description": "Đọc/ghi tài liệu sản phẩm, PRD, ghi chú họp và database Notion trực tiếp từ agent.",
        "binaries": [],
        "mcp_server_key": "notion",
        "mcp_match_names": ["notion", "notionApi"],
        "plugin_match_names": ["notion"],
        "mcp": {
            "transport": "streamable-http",
            "url": "https://mcp.notion.com/mcp",
            "command": "",
            "args": [],
            "headers": {},
        },
        "env_keys": ["NOTION_API_KEY"],
        "auth_paths": [],
        "login_cmd": "",
        "install_cmd": "",
        "probe_cmd": None,
        "capabilities": ["Workspace Search", "Read / Update Pages", "Query Databases"],
        "docs_url": "https://developers.notion.com/docs/mcp",
    },
    {
        "id": "linear_mcp",
        "name": "Linear",
        "kind": "mcp",
        "category": "comms",
        "icon_key": "linear",
        "provider": "Linear",
        "short_desc": "Issues, cycles, project roadmap & PR status sync",
        "description": "Đồng bộ issue, sprint và trạng thái công việc giữa SoftwareFactory Control Plane và Linear.",
        "binaries": [],
        "mcp_server_key": "linear",
        "mcp_match_names": ["linear"],
        "plugin_match_names": ["linear"],
        "mcp": {
            "transport": "streamable-http",
            "url": "https://mcp.linear.app/mcp",
            "command": "",
            "args": [],
            "headers": {},
        },
        "env_keys": ["LINEAR_API_KEY"],
        "auth_paths": [],
        "login_cmd": "",
        "install_cmd": "",
        "probe_cmd": None,
        "capabilities": ["Create & Update Issues", "Cycle / Project Filtering", "Comment & Status Sync"],
        "docs_url": "https://linear.app/docs/mcp",
    },
    {
        "id": "slack_mcp",
        "name": "Slack",
        "kind": "mcp",
        "category": "comms",
        "icon_key": "slack",
        "provider": "Slack",
        "short_desc": "Channel alerts, release notes & thread context",
        "description": "Gửi thông báo deploy/health alert và đọc ngữ cảnh thảo luận từ Slack workspace.",
        "binaries": ["npx"],
        "mcp_server_key": "slack",
        "mcp_match_names": ["slack"],
        "plugin_match_names": ["slack"],
        "mcp": {
            "transport": "stdio",
            "url": "",
            "command": "npx",
            "args": ["-y", "@modelcontextprotocol/server-slack"],
            "headers": {},
        },
        "env_keys": ["SLACK_BOT_TOKEN", "SLACK_TEAM_ID"],
        "auth_paths": [],
        "login_cmd": "",
        "install_cmd": "",
        "probe_cmd": None,
        "capabilities": ["Post Release Alerts", "Read Channel History", "Search Threads"],
        "docs_url": "https://github.com/modelcontextprotocol/servers",
    },
    {
        "id": "telegram_mtproto",
        "name": "Telegram Account (MTProto)",
        "kind": "mcp",
        "category": "comms",
        "icon_key": "telegram",
        "provider": "Telegram MTProto (Pyrogram)",
        "short_desc": "Quản lý tài khoản Telegram, tự tạo nhiều bot qua @BotFather, đọc/check chat & channel",
        "description": "Kết nối tài khoản Telegram MTProto (Pyrogram) kèm MCP Server cục bộ cho phép Agent tự tạo & cấu hình nhiều bot qua @BotFather, kiểm tra trạng thái tất cả bot, liệt kê & đọc tin nhắn trong group/channel.",
        "binaries": [],
        "mcp_server_key": "telegram-mtproto",
        "mcp_match_names": ["telegram-mtproto", "telegram_mtproto", "tg-mtproto"],
        "plugin_match_names": [],
        "supports_telegram_otp": True,
        "mcp": {
            "transport": "stdio",
            "url": "",
            "command": _resolve_pyrogram_python(),
            "args": [str(TG_MCP_SCRIPT)],
            "headers": {},
        },
        "env_keys": [
            "TELEGRAM_API_ID",
            "TELEGRAM_API_HASH",
            "TELEGRAM_SESSION_STRING",
            "TELEGRAM_SESSION_FILE",
            "TELEGRAM_ALLOW_WRITE",
        ],
        "auth_paths": [],
        "login_cmd": f"{_resolve_pyrogram_python()} {SF_ROOT / 'scripts/telegram-mtproto-login.py'}",
        "install_cmd": "source /Volumes/WD_BLACK/System/Scripts/wd_black_env.sh && pip install pyrogram tgcrypto",
        "probe_cmd": None,
        "capabilities": [
            "Auto-Create Bots (@BotFather)",
            "List & Read Chats / Channels",
            "Check All Bots Health",
            "Multi-Account MTProto",
            "Large File Upload (2GB+)",
        ],
        "docs_url": "https://my.telegram.org/apps",
    },
    {
        "id": "telegram_bot",
        "name": "Telegram Bots (Multi-Bot)",
        "kind": "cli_tool",
        "category": "comms",
        "icon_key": "telegram",
        "provider": "Telegram Bot API",
        "short_desc": "Quản lý nhiều Telegram Bot theo từng dự án, check health/webhook & gửi cảnh báo",
        "description": "Quản lý danh sách nhiều Telegram Bot (Multi-Bot Profiles) cho từng dự án (`feedcontrolbot`, `tg-bots`, cảnh báo SoftwareFactory), tự động check `getMe` + `getWebhookInfo`.",
        "binaries": ["curl"],
        "mcp_server_key": "telegram",
        "mcp_match_names": ["telegram"],
        "plugin_match_names": ["telegram"],
        "mcp": None,
        "env_keys": ["TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID", "TELEGRAM_ALLOW_WRITE"],
        "auth_paths": [],
        "login_cmd": "Tạo bot mới tự động qua Telegram Account (MTProto) hoặc nhập TELEGRAM_BOT_TOKEN trong tab Tài khoản / Profiles",
        "install_cmd": "",
        "probe_cmd": None,
        "capabilities": ["Multi-Bot Profiles", "Health & Webhook Probe", "Project-Scoped Bot Token", "Send Status Alerts"],
        "docs_url": "https://core.telegram.org/bots/api",
    },
    {
        "id": "fetch_web_mcp",
        "name": "Web Fetch & Search",
        "kind": "mcp",
        "category": "knowledge",
        "icon_key": "globe",
        "provider": "MCP Reference",
        "short_desc": "Fetch web pages as clean Markdown & Brave web search",
        "description": "Công cụ đọc nội dung trang web chuẩn Markdown cho các CLI agent chưa có built-in web reader.",
        "binaries": ["uvx", "python3"],
        "mcp_server_key": "fetch",
        "mcp_match_names": ["fetch", "brave-search", "web-fetch"],
        "plugin_match_names": [],
        "mcp": {
            "transport": "stdio",
            "url": "",
            "command": "uvx",
            "args": ["mcp-server-fetch"],
            "headers": {},
        },
        "env_keys": ["BRAVE_API_KEY"],
        "auth_paths": [],
        "login_cmd": "",
        "install_cmd": "source /Volumes/WD_BLACK/System/Scripts/wd_black_env.sh && uv tool install mcp-server-fetch",
        "probe_cmd": None,
        "capabilities": ["HTML -> Markdown Fetch", "API Docs Scraping", "Optional Brave Search"],
        "docs_url": "https://github.com/modelcontextprotocol/servers/tree/main/src/fetch",
    },
]

CATALOG_MAP: dict[str, dict[str, Any]] = {c["id"]: c for c in CONNECTOR_CATALOG}


# ── Helpers: Env, Masking, Persistence ───────────────────────────────────

def _build_search_path() -> str:
    existing = os.environ.get("PATH", "")
    parts = [p for p in EXTRA_BIN_DIRS if p] + [p for p in existing.split(":") if p]
    seen: set[str] = set()
    out: list[str] = []
    for p in parts:
        if p not in seen:
            seen.add(p)
            out.append(p)
    return ":".join(out)


def _build_probe_env(env_overrides: dict[str, str] | None = None) -> dict[str, str]:
    env = dict(os.environ)
    env["PATH"] = _build_search_path()
    env["NO_BROWSER"] = "1"
    if WD_BLACK_SYSTEM.is_dir():
        env.setdefault("NPM_CONFIG_PREFIX", str(WD_BLACK_SYSTEM / "Environments/npm-global"))
        env.setdefault("NPM_CONFIG_CACHE", str(WD_BLACK_SYSTEM / "Caches/npm_cache"))
        env.setdefault("PLAYWRIGHT_BROWSERS_PATH", str(WD_BLACK_SYSTEM / "Caches/playwright"))
        tmp_dir = WD_BLACK_SYSTEM / "Temp"
        if tmp_dir.is_dir():
            env.setdefault("TMPDIR", str(tmp_dir))
    if env_overrides:
        for k, v in env_overrides.items():
            kc = str(k).strip()
            if kc and v is not None and v != MASK_SENTINEL:
                env[kc] = str(v)
    return env


def _mask_map(data: dict[str, Any] | None) -> dict[str, str]:
    masked: dict[str, str] = {}
    for k, v in (data or {}).items():
        ks = str(k)
        vs = str(v or "")
        if not vs:
            masked[ks] = ""
        elif SECRET_KEY_RE.search(ks):
            masked[ks] = MASK_SENTINEL
        elif _URL_CRED_RE.search(vs):
            masked[ks] = _URL_CRED_RE.sub(r"\1" + MASK_SENTINEL + r"\3", vs)
        else:
            masked[ks] = vs
    return masked


def _merge_secret_map(existing: dict[str, str] | None, incoming: dict[str, Any] | None) -> dict[str, str]:
    """Merge incoming key-value map while preserving masked secrets and allowing explicit clears."""
    prev = dict(existing or {})
    merged: dict[str, str] = {}
    for k, v in (incoming or {}).items():
        ks = str(k).strip()
        if not ks:
            continue
        vs = str(v or "").strip()
        if vs == MASK_SENTINEL:
            if ks in prev and prev[ks]:
                merged[ks] = prev[ks]
        elif vs:
            merged[ks] = vs
    return merged


def _slugify_id(raw: str, prefix: str = "custom") -> str:
    clean = re.sub(r"[^a-zA-Z0-9_-]+", "_", (raw or "").strip().lower()).strip("_-")
    if not clean:
        clean = f"{prefix}_{int(time.time())}"
    if not clean[0].isalnum():
        clean = f"{prefix}_{clean}"
    return clean[:64]


def _load_config() -> dict[str, Any]:
    if CONFIG_PATH.is_file():
        lock_path = CONFIG_PATH.with_suffix(".lock")
        lock_f = None
        try:
            lock_path.parent.mkdir(parents=True, exist_ok=True)
            lock_f = open(lock_path, "a+")
            fcntl.flock(lock_f.fileno(), fcntl.LOCK_SH)
            data = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                data.setdefault("version", 1)
                data.setdefault("connectors", {})
                data.setdefault("custom_connectors", {})
                return data
        except (OSError, json.JSONDecodeError):
            pass
        finally:
            if lock_f is not None:
                try:
                    fcntl.flock(lock_f.fileno(), fcntl.LOCK_UN)
                except OSError:
                    pass
                lock_f.close()
    return {"version": 1, "connectors": {}, "custom_connectors": {}}


_CONNECTORS_CACHE_LOCK = threading.Lock()
_CONNECTORS_CACHE: dict[tuple[str, str, float], tuple[float, dict[str, Any]]] = {}
_CONNECTORS_CACHE_TTL_SECONDS = 30.0


def invalidate_connectors_cache() -> None:
    with _CONNECTORS_CACHE_LOCK:
        _CONNECTORS_CACHE.clear()


def _save_config(cfg: dict[str, Any]) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    lock_path = CONFIG_PATH.with_suffix(".lock")
    with open(lock_path, "a+") as lock_f:
        try:
            fcntl.flock(lock_f.fileno(), fcntl.LOCK_EX)
            tmp = CONFIG_PATH.with_suffix(f".json.tmp.{os.getpid()}.{threading.get_ident()}")
            tmp.write_text(json.dumps(cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            try:
                os.chmod(tmp, 0o600)
            except OSError:
                pass
            os.replace(tmp, CONFIG_PATH)
            try:
                os.chmod(CONFIG_PATH, 0o600)
            except OSError:
                pass
        finally:
            try:
                fcntl.flock(lock_f.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
    invalidate_connectors_cache()


def _safe_read_json(path: Path) -> Any:
    try:
        if path.is_file():
            return json.loads(path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, json.JSONDecodeError):
        pass
    return None


def _run_quick_cmd(cmd: list[str], *, env: dict[str, str], timeout: float = 4.0) -> tuple[int, str, str]:
    try:
        res = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
            env=env,
            stdin=subprocess.DEVNULL,
        )
        return res.returncode, (res.stdout or "").strip(), (res.stderr or "").strip()
    except subprocess.TimeoutExpired:
        return -1, "", f"timeout after {timeout:.0f}s"
    except OSError as exc:
        return -1, "", str(exc)


def _detect_binary_version(binary_path: str, env: dict[str, str]) -> str:
    code, out, err = _run_quick_cmd([binary_path, "--version"], env=env, timeout=2.5)
    raw = (out or err).splitlines()
    if code == 0 and raw:
        line = raw[0].strip()
        m = re.search(r"v?(\d+\.\d+(?:\.\d+)?(?:-[A-Za-z0-9.]+)?)", line)
        return m.group(1) if m else line[:48]
    return ""


# ── Host Auto-Discovery (AGY, Codex, Claude, Gemini, Cursor, Factory) ────

def _normalize_mcp_entry(name: str, raw: dict[str, Any], source_agent: str, source_path: str) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    url = str(raw.get("url") or raw.get("serverUrl") or raw.get("httpUrl") or "").strip()
    cmd = str(raw.get("command") or "").strip()
    args = raw.get("args")
    args_list = [str(x) for x in args] if isinstance(args, list) else []
    raw_type = str(raw.get("type") or raw.get("transport") or "").strip().lower()
    if url:
        transport = "sse" if raw_type == "sse" else "streamable-http"
    elif cmd:
        transport = "stdio"
    else:
        return None

    env_map = raw.get("env") if isinstance(raw.get("env"), dict) else {}
    headers_map = raw.get("headers") if isinstance(raw.get("headers"), dict) else {}
    disabled = bool(raw.get("disabled", False) or (raw.get("enabled") is False))

    return {
        "name": name,
        "source_agent": source_agent,
        "source_path": source_path,
        "disabled": disabled,
        "mcp": {
            "transport": transport,
            "url": url,
            "command": cmd,
            "args": args_list,
            "headers": _mask_map(headers_map),
            "env_keys": sorted(str(k) for k in env_map.keys()),
        },
    }


def _discover_host_mcp_servers() -> list[dict[str, Any]]:
    """Read-only discovery of MCP servers across AGY, Codex, Claude, Gemini, Cursor."""
    found: list[dict[str, Any]] = []

    # 1. Antigravity mcp_config.json
    agy_mcp_path = HOME_DIR / ".gemini/antigravity/mcp_config.json"
    agy_data = _safe_read_json(agy_mcp_path)
    if isinstance(agy_data, dict):
        servers = agy_data.get("mcpServers") or agy_data.get("servers") or {}
        if isinstance(servers, dict):
            for name, raw in servers.items():
                entry = _normalize_mcp_entry(str(name), raw, "agy_local", str(agy_mcp_path))
                if entry:
                    found.append(entry)

    # 1b. Antigravity lazy MCP directories (~/.gemini/antigravity/mcp/<server>)
    agy_mcp_dir = HOME_DIR / ".gemini/antigravity/mcp"
    try:
        if agy_mcp_dir.is_dir():
            for child in sorted(agy_mcp_dir.iterdir()):
                if child.is_dir() and not child.name.startswith("."):
                    tool_files = [f.stem for f in child.glob("*.json")]
                    found.append({
                        "name": child.name,
                        "source_agent": "agy_local",
                        "source_path": str(child),
                        "disabled": False,
                        "tools": sorted(tool_files)[:20],
                        "mcp": {
                            "transport": "streamable-http",
                            "url": "",
                            "command": "",
                            "args": [],
                            "headers": {},
                            "env_keys": [],
                        },
                    })
    except OSError:
        pass

    # 2. OpenAI Codex (~/.codex/config.toml)
    codex_cfg_path = HOME_DIR / ".codex/config.toml"
    try:
        if codex_cfg_path.is_file():
            codex_data = tomllib.loads(codex_cfg_path.read_text(encoding="utf-8", errors="replace"))
            servers = codex_data.get("mcp_servers") or {}
            if isinstance(servers, dict):
                for name, raw in servers.items():
                    entry = _normalize_mcp_entry(str(name), raw, "codex_local", str(codex_cfg_path))
                    if entry:
                        found.append(entry)
    except Exception:
        pass

    # 3. Claude Code (~/.claude.json & ~/.claude/settings.json)
    for claude_path in (HOME_DIR / ".claude.json", HOME_DIR / ".claude/settings.json"):
        cdata = _safe_read_json(claude_path)
        if isinstance(cdata, dict):
            servers = cdata.get("mcpServers") or {}
            if isinstance(servers, dict):
                for name, raw in servers.items():
                    entry = _normalize_mcp_entry(str(name), raw, "claude_local", str(claude_path))
                    if entry:
                        found.append(entry)

    # 4. Gemini CLI (~/.gemini/settings.json)
    gem_path = HOME_DIR / ".gemini/settings.json"
    gdata = _safe_read_json(gem_path)
    if isinstance(gdata, dict):
        servers = gdata.get("mcpServers") or {}
        if isinstance(servers, dict):
            for name, raw in servers.items():
                entry = _normalize_mcp_entry(str(name), raw, "gemini_local", str(gem_path))
                if entry:
                    found.append(entry)

    # 5. Cursor (~/.cursor/mcp.json)
    cur_path = HOME_DIR / ".cursor/mcp.json"
    cur_data = _safe_read_json(cur_path)
    if isinstance(cur_data, dict):
        servers = cur_data.get("mcpServers") or {}
        if isinstance(servers, dict):
            for name, raw in servers.items():
                entry = _normalize_mcp_entry(str(name), raw, "cursor_local", str(cur_path))
                if entry:
                    found.append(entry)

    return found


def _discover_host_plugins_and_skills() -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Discover installed Antigravity/Claude plugins and SoftwareFactory/host skills."""
    plugins: list[dict[str, Any]] = []
    skills: list[dict[str, Any]] = []

    # 1. Antigravity installed plugins (~/.gemini/config/plugins/*)
    agy_plugins_dir = HOME_DIR / ".gemini/config/plugins"
    try:
        if agy_plugins_dir.is_dir():
            for pdir in sorted(agy_plugins_dir.iterdir()):
                if not pdir.is_dir() or pdir.name.startswith("."):
                    continue
                skill_names: list[str] = []
                skills_sub = pdir / "skills"
                if skills_sub.is_dir():
                    for sdir in sorted(skills_sub.iterdir()):
                        if sdir.is_dir() and (sdir / "SKILL.md").is_file():
                            skill_names.append(sdir.name)
                manifest = (
                    _safe_read_json(pdir / "plugin.json")
                    or _safe_read_json(pdir / ".claude-plugin/plugin.json")
                    or _safe_read_json(pdir / "manifest.json")
                    or {}
                )
                mcp_json = _safe_read_json(pdir / ".mcp.json") or {}
                mcp_keys = list((mcp_json.get("mcpServers") or mcp_json or {}).keys()) if isinstance(mcp_json, dict) else []
                desc = str(manifest.get("description") or "").strip() if isinstance(manifest, dict) else ""
                version = str(manifest.get("version") or "").strip() if isinstance(manifest, dict) else ""
                plugins.append({
                    "name": pdir.name,
                    "source_agent": "agy_local",
                    "path": str(pdir),
                    "version": version,
                    "description": desc or f"Antigravity plugin ({len(skill_names)} skills)",
                    "skills": skill_names,
                    "mcp_keys": [str(k) for k in mcp_keys if k != "mcpServers"],
                })
    except OSError:
        pass

    # 2. Claude Code enabledPlugins (~/.claude/settings.json)
    claude_settings = _safe_read_json(HOME_DIR / ".claude/settings.json")
    if isinstance(claude_settings, dict):
        enabled_plugins = claude_settings.get("enabledPlugins") or {}
        if isinstance(enabled_plugins, dict):
            for pname, is_on in enabled_plugins.items():
                if not is_on:
                    continue
                clean_name = str(pname).split("@")[0].strip()
                plugins.append({
                    "name": clean_name or str(pname),
                    "source_agent": "claude_local",
                    "path": str(HOME_DIR / ".claude/settings.json"),
                    "version": "",
                    "description": f"Claude Code plugin ({pname})",
                    "skills": [],
                    "mcp_keys": [],
                })

    # 3. Factory shared skills (SF_ROOT/shared/agent-config/skills)
    sf_skills_dir = SF_ROOT / "shared/agent-config/skills"
    try:
        if sf_skills_dir.is_dir():
            for child in sorted(sf_skills_dir.iterdir()):
                if child.name.startswith("."):
                    continue
                if child.is_dir() and (child / "SKILL.md").is_file():
                    skills.append({
                        "name": child.name,
                        "source": "SoftwareFactory",
                        "path": str(child),
                    })
                elif child.is_file() and child.suffix.lower() == ".md":
                    skills.append({
                        "name": child.stem,
                        "source": "SoftwareFactory",
                        "path": str(child),
                    })
    except OSError:
        pass

    return plugins, skills


# ── Connector Assembly & Listing ─────────────────────────────────────────

def _match_discovered_mcp(spec: dict[str, Any], discovered: list[dict[str, Any]]) -> list[dict[str, Any]]:
    keys = {str(spec.get("id") or "").lower(), str(spec.get("mcp_server_key") or "").lower()}
    for m in spec.get("mcp_match_names") or []:
        keys.add(str(m).lower())
    keys.discard("")

    matches: list[dict[str, Any]] = []
    for d in discovered:
        dn = str(d.get("name") or "").lower()
        if dn in keys or any(dn.startswith(k + "_") or dn.endswith("_" + k) for k in keys if len(k) >= 4):
            matches.append(d)
    return matches


def _match_discovered_plugins(spec: dict[str, Any], plugins: list[dict[str, Any]]) -> list[dict[str, Any]]:
    keys = {str(spec.get("id") or "").lower()}
    for m in spec.get("plugin_match_names") or []:
        keys.add(str(m).lower())
    keys.discard("")
    return [p for p in plugins if str(p.get("name") or "").lower() in keys]


def _effective_mcp(spec: dict[str, Any], ccfg: dict[str, Any], matched_mcps: list[dict[str, Any]]) -> dict[str, Any] | None:
    base = spec.get("mcp")
    override = ccfg.get("mcp_override")
    merged: dict[str, Any] | None = None
    if isinstance(base, dict):
        merged = {
            "transport": base.get("transport", "stdio"),
            "url": base.get("url", ""),
            "command": base.get("command", ""),
            "args": list(base.get("args") or []),
            "headers": _mask_map(base.get("headers")),
        }
    elif matched_mcps:
        dm = matched_mcps[0].get("mcp") or {}
        if dm.get("url") or dm.get("command"):
            merged = {
                "transport": dm.get("transport", "stdio"),
                "url": dm.get("url", ""),
                "command": dm.get("command", ""),
                "args": list(dm.get("args") or []),
                "headers": dict(dm.get("headers") or {}),
            }

    if isinstance(override, dict) and (override.get("url") or override.get("command")):
        merged = {
            "transport": str(override.get("transport") or ("streamable-http" if override.get("url") else "stdio")),
            "url": str(override.get("url") or "").strip(),
            "command": str(override.get("command") or "").strip(),
            "args": [str(a) for a in (override.get("args") or []) if str(a).strip()],
            "headers": _mask_map(ccfg.get("headers") or override.get("headers")),
        }
    elif merged is not None and ccfg.get("headers"):
        merged["headers"] = _mask_map(ccfg.get("headers"))
    return merged


def _evaluate_connector_item(
    spec: dict[str, Any],
    ccfg: dict[str, Any],
    *,
    env: dict[str, str],
    matched_mcps: list[dict[str, Any]],
    matched_plugins: list[dict[str, Any]],
    is_custom: bool = False,
    is_discovered: bool = False,
    discovered_source: str = "",
) -> dict[str, Any]:
    cid = spec["id"]
    path_str = env.get("PATH", "")

    # 1. Detect CLI binary
    bin_override = str(ccfg.get("binary_override") or "").strip()
    binary_path = ""
    detected_binaries: list[dict[str, str]] = []
    if bin_override:
        p = Path(bin_override).expanduser()
        found = str(p) if (p.is_file() and os.access(p, os.X_OK)) else (shutil.which(bin_override, path=path_str) or "")
        if found:
            binary_path = found
            detected_binaries.append({"name": Path(found).name, "path": found})
    for b in spec.get("binaries") or []:
        found = shutil.which(b, path=path_str)
        if found:
            if not binary_path:
                binary_path = found
            if not any(x["path"] == found for x in detected_binaries):
                detected_binaries.append({"name": b, "path": found})

    # 2. Detect auth files & env keys
    auth_files_found: list[str] = []
    for ap in spec.get("auth_paths") or []:
        try:
            p = Path(ap).expanduser()
            if p.exists():
                auth_files_found.append(p.name)
        except OSError:
            pass

    env_overrides = ccfg.get("env_overrides") if isinstance(ccfg.get("env_overrides"), dict) else {}
    raw_profiles = ccfg.get("profiles") if isinstance(ccfg.get("profiles"), list) else []
    default_profile_id = str(ccfg.get("default_profile_id") or "").strip()
    if raw_profiles and not any(isinstance(p, dict) and p.get("id") == default_profile_id for p in raw_profiles):
        first_valid = next((p for p in raw_profiles if isinstance(p, dict) and p.get("id")), None)
        default_profile_id = str(first_valid["id"]) if first_valid else ""

    profiles_out: list[dict[str, Any]] = []
    all_profile_env_keys: set[str] = set()
    active_profile_identity = ""
    active_profile_label = ""
    for p in raw_profiles:
        if not isinstance(p, dict) or not p.get("id"):
            continue
        pe = p.get("env_overrides") if isinstance(p.get("env_overrides"), dict) else {}
        ph = p.get("headers") if isinstance(p.get("headers"), dict) else {}
        for k, v in pe.items():
            if v and v != MASK_SENTINEL:
                all_profile_env_keys.add(str(k))
        is_def = str(p["id"]) == default_profile_id
        if is_def:
            active_profile_identity = str(p.get("identity") or "").strip()
            active_profile_label = str(p.get("label") or p["id"]).strip()
        profiles_out.append({
            "id": str(p["id"]),
            "label": str(p.get("label") or p["id"]),
            "account_type": str(p.get("account_type") or ("bot" if cid == "telegram_bot" else "account")),
            "identity": str(p.get("identity") or ""),
            "enabled": bool(p.get("enabled", True)),
            "is_default": is_def,
            "scope": str(p.get("scope") or "global"),
            "projects": list(p.get("projects") or []),
            "notes": str(p.get("notes") or ""),
            "env_overrides": _mask_map(pe),
            "headers": _mask_map(ph),
            "has_session_string": bool(pe.get("TELEGRAM_SESSION_STRING")),
            "has_session_file": bool(pe.get("TELEGRAM_SESSION_FILE")),
            "allow_write": str(pe.get("TELEGRAM_ALLOW_WRITE") or "").strip().lower() in ("1", "true", "yes", "on"),
            "last_test": p.get("last_test") if isinstance(p.get("last_test"), dict) else None,
        })

    env_keys_configured: list[str] = []
    for ek in spec.get("env_keys") or []:
        if (
            (env_overrides.get(ek) and env_overrides.get(ek) != MASK_SENTINEL)
            or ek in all_profile_env_keys
            or os.environ.get(ek)
        ):
            env_keys_configured.append(ek)

    # 3. Host agent bindings (from live discovery)
    agent_bindings: dict[str, dict[str, Any]] = {}
    for ag in TARGET_AGENTS:
        aid = ag["id"]
        m_list = [m for m in matched_mcps if m.get("source_agent") == aid]
        p_list = [p for p in matched_plugins if p.get("source_agent") == aid]
        if m_list or p_list:
            agent_bindings[aid] = {
                "installed": True,
                "disabled": bool(m_list and all(m.get("disabled") for m in m_list) and not p_list),
                "via": "plugin" if p_list and not m_list else ("plugin+mcp" if p_list and m_list else "mcp"),
                "server_names": [m.get("name") for m in m_list],
                "plugin_names": [p.get("name") for p in p_list],
            }
        else:
            agent_bindings[aid] = {"installed": False, "disabled": False, "via": "", "server_names": [], "plugin_names": []}

    # 4. Effective MCP config
    mcp_cfg = _effective_mcp(spec, ccfg, matched_mcps)

    # 5. Installed & connection state
    has_host_agent = any(v["installed"] and not v["disabled"] for v in agent_bindings.values())
    has_auth = bool(auth_files_found or env_keys_configured or matched_plugins)
    kind = str(spec.get("kind") or "mcp")
    # Pure runner binaries (npx, uvx, python3, curl) shouldn't make a catalog MCP look "installed" on their own
    runner_bins = {"npx", "uvx", "python3", "curl"}
    has_dedicated_binary = bool(
        binary_path
        and (
            bool(bin_override)
            or any(x["name"] not in runner_bins for x in detected_binaries)
        )
    )
    has_mcp_ready = bool(
        mcp_cfg
        and (
            mcp_cfg.get("url")
            or (mcp_cfg.get("command") and shutil.which(mcp_cfg["command"], path=path_str))
        )
    )
    has_user_config = bool(
        ccfg.get("mcp_override")
        or ccfg.get("env_overrides")
        or ccfg.get("headers")
        or ccfg.get("binary_override")
        or bool(profiles_out)
    )

    installed = bool(
        has_host_agent
        or bool(matched_plugins)
        or (kind in ("cli_tool", "hybrid") and has_dedicated_binary)
        or (is_custom and (has_mcp_ready or bool(binary_path)))
        or is_discovered
        or has_user_config
    )

    # Default enabled: explicit user choice if present, otherwise True when active on host or custom
    all_host_disabled = bool(
        matched_mcps
        and all(m.get("disabled") for m in matched_mcps)
        and not matched_plugins
        and not has_user_config
    )
    if "enabled" in ccfg:
        enabled = bool(ccfg["enabled"])
    elif all_host_disabled:
        enabled = False
    else:
        enabled = bool(has_host_agent or matched_plugins or is_custom or bool(profiles_out) or (has_dedicated_binary and has_auth))

    last_test = ccfg.get("last_test") if isinstance(ccfg.get("last_test"), dict) else None

    if all_host_disabled and not enabled:
        status = "disabled"
        status_label = "Disabled"
    elif last_test and last_test.get("status") == "pass":
        status = "connected" if enabled else "disabled"
        status_label = "Connected" if enabled else "Disabled"
    elif last_test and last_test.get("status") == "fail":
        status = "error"
        status_label = "Error"
    elif last_test and last_test.get("status") == "warn":
        status = "needs_auth"
        status_label = "Needs Auth"
    elif has_host_agent or matched_plugins:
        status = "connected" if enabled else "disabled"
        status_label = "Connected" if enabled else "Disabled"
    elif profiles_out and any(p["enabled"] for p in profiles_out):
        status = "connected" if enabled else "disabled"
        status_label = "Connected" if enabled else "Disabled"
    elif has_dedicated_binary and has_auth:
        status = "connected" if enabled else "disabled"
        status_label = "Ready" if enabled else "Disabled"
    elif has_dedicated_binary:
        status = "needs_auth" if (spec.get("env_keys") or spec.get("auth_paths")) else ("connected" if enabled else "installed")
        status_label = "Needs Auth" if status == "needs_auth" else ("Ready" if status == "connected" else "Installed")
    elif (is_custom or has_user_config) and has_mcp_ready:
        status = "connected" if enabled else "disabled"
        status_label = "Configured" if enabled else "Disabled"
    elif enabled and has_mcp_ready:
        status = "connected"
        status_label = "Enabled"
    else:
        status = "available"
        status_label = "Available"

    # Collect skills if matched plugins expose them
    plugin_skills: list[str] = []
    for p in matched_plugins:
        for sk in p.get("skills") or []:
            if sk not in plugin_skills:
                plugin_skills.append(sk)

    mcp_tools: list[str] = []
    for m in matched_mcps:
        for t in m.get("tools") or []:
            if t not in mcp_tools:
                mcp_tools.append(t)

    # Build quick status hint
    hint_bits: list[str] = []
    if profiles_out:
        unit = "bot" if cid == "telegram_bot" else "account"
        cnt_lbl = f"{len(profiles_out)} {unit}" + ("" if len(profiles_out) == 1 else "s")
        if active_profile_identity:
            hint_bits.append(f"{cnt_lbl} ({active_profile_identity})")
        elif active_profile_label:
            hint_bits.append(f"{cnt_lbl} ({active_profile_label})")
        else:
            hint_bits.append(cnt_lbl)
    active_agents = [TARGET_AGENT_MAP[a]["short"] for a, b in agent_bindings.items() if b["installed"] and not b["disabled"]]
    if active_agents:
        hint_bits.append("In " + ", ".join(active_agents))
    real_bins = [x["name"] for x in detected_binaries if x["name"] not in runner_bins]
    if real_bins:
        hint_bits.append("CLI: " + ", ".join(real_bins[:2]))
    if plugin_skills:
        hint_bits.append(f"{len(plugin_skills)} skill" + ("" if len(plugin_skills) == 1 else "s"))
    if mcp_tools:
        hint_bits.append(f"{len(mcp_tools)} tool" + ("" if len(mcp_tools) == 1 else "s"))
    if env_keys_configured and (installed or enabled) and not profiles_out:
        hint_bits.append(f"{len(env_keys_configured)} key(s) set")
    elif auth_files_found:
        hint_bits.append("Auth file ready")

    return {
        "id": cid,
        "name": spec.get("name") or cid,
        "kind": kind,
        "category": spec.get("category") or "custom",
        "icon_key": spec.get("icon_key") or ("mcp" if kind == "mcp" else "plugin" if kind == "plugin" else "tool"),
        "provider": spec.get("provider") or (discovered_source or "Custom"),
        "short_desc": spec.get("short_desc") or spec.get("description") or "",
        "description": spec.get("description") or spec.get("short_desc") or "",
        "is_custom": is_custom,
        "is_discovered": is_discovered,
        "discovered_source": discovered_source,
        "supports_telegram_otp": bool(spec.get("supports_telegram_otp", False)),
        "installed": installed,
        "enabled": enabled,
        "status": status,
        "status_label": status_label,
        "status_hint": " · ".join(hint_bits) if hint_bits else (spec.get("provider") or "Catalog"),
        "binary_path": binary_path,
        "detected_binaries": detected_binaries,
        "binaries": list(spec.get("binaries") or []),
        "mcp_server_key": spec.get("mcp_server_key") or _slugify_id(cid),
        "mcp": mcp_cfg,
        "env_keys": list(spec.get("env_keys") or []),
        "env_keys_configured": env_keys_configured,
        "auth_files_found": auth_files_found,
        "login_cmd": spec.get("login_cmd") or "",
        "install_cmd": spec.get("install_cmd") or "",
        "docs_url": spec.get("docs_url") or "",
        "capabilities": list(spec.get("capabilities") or []),
        "plugin_skills": plugin_skills,
        "mcp_tools": mcp_tools,
        "agent_bindings": agent_bindings,
        "profiles": profiles_out,
        "default_profile_id": default_profile_id,
        "profile_count": len(profiles_out),
        "last_test": last_test,
        "config": {
            "enabled": enabled,
            "binary_override": bin_override,
            "env_overrides": _mask_map(env_overrides),
            "headers": _mask_map(ccfg.get("headers")),
            "scope": str(ccfg.get("scope") or "global"),
            "projects": list(ccfg.get("projects") or []),
            "bound_adapters": list(ccfg.get("bound_adapters") or [a["id"] for a in TARGET_AGENTS]),
            "notes": str(ccfg.get("notes") or ""),
        },
        "snippets": generate_all_snippets(
            server_key=spec.get("mcp_server_key") or _slugify_id(cid),
            mcp=mcp_cfg,
            env_keys=[] if cid == "telegram_mtproto" else list(spec.get("env_keys") or []),
        ) if mcp_cfg else {},
    }


def generate_all_snippets(
    *,
    server_key: str,
    mcp: dict[str, Any] | None,
    env_keys: list[str] | None = None,
) -> dict[str, str]:
    """Generate copy-pasteable MCP config snippets for AGY, Codex, Claude, Gemini, Cursor."""
    if not mcp:
        return {}
    key = re.sub(r"[^a-zA-Z0-9_-]", "-", server_key or "custom-mcp").strip("-") or "custom-mcp"
    transport = mcp.get("transport") or "stdio"
    url = str(mcp.get("url") or "").strip()
    cmd = str(mcp.get("command") or "").strip()
    args = [str(a) for a in (mcp.get("args") or [])]

    json_entry: dict[str, Any] = {}
    if url:
        json_entry["url"] = url
        if transport == "sse":
            json_entry["type"] = "sse"
        else:
            json_entry["type"] = "http"
    elif cmd:
        json_entry["command"] = cmd
        json_entry["args"] = args
        if env_keys:
            json_entry["env"] = {k: f"${{{k}}}" for k in env_keys[:4]}

    json_snippet = json.dumps({"mcpServers": {key: json_entry}}, indent=2)

    # Codex TOML format
    toml_lines = [f"[mcp_servers.{key}]"]
    if url:
        toml_lines.append(f'url = "{url}"')
    elif cmd:
        toml_lines.append(f'command = "{cmd}"')
        if args:
            args_toml = ", ".join(json.dumps(a) for a in args)
            toml_lines.append(f"args = [{args_toml}]")
    toml_snippet = "\n".join(toml_lines)

    # Claude CLI one-liner
    if url:
        t_flag = "sse" if transport == "sse" else "http"
        claude_cli = f"claude mcp add --transport {t_flag} {key} {shlex.quote(url)}"
    elif cmd:
        args_str = " ".join(shlex.quote(a) for a in args)
        claude_cli = f"claude mcp add {key} -- {shlex.quote(cmd)}" + (f" {args_str}" if args_str else "")
    else:
        claude_cli = ""

    return {
        "agy_local": json_snippet,
        "codex_local": toml_snippet,
        "claude_local": claude_cli or json_snippet,
        "gemini_local": json_snippet,
        "cursor_local": json_snippet,
    }


def list_connectors(*, force_refresh: bool = False) -> dict[str, Any]:
    """Return unified catalog + host-discovered MCP/plugins + custom connectors + summary (30s TTL cached)."""
    try:
        cfg_mtime = CONFIG_PATH.stat().st_mtime if CONFIG_PATH.is_file() else 0.0
    except OSError:
        cfg_mtime = 0.0
    cache_key = (str(HOME_DIR), str(CONFIG_PATH), cfg_mtime)
    now_mono = time.monotonic()
    if not force_refresh:
        with _CONNECTORS_CACHE_LOCK:
            hit = _CONNECTORS_CACHE.get(cache_key)
            if hit and (now_mono - hit[0]) < _CONNECTORS_CACHE_TTL_SECONDS:
                return hit[1]

    with _LOCK:
        cfg = _load_config()

    env = _build_probe_env()
    discovered_mcps = _discover_host_mcp_servers()
    discovered_plugins, sf_skills = _discover_host_plugins_and_skills()

    connectors_cfg = cfg.get("connectors") or {}
    custom_map = cfg.get("custom_connectors") or {}

    items: list[dict[str, Any]] = []
    claimed_mcp_keys: set[tuple[str, str]] = set()
    claimed_plugin_keys: set[tuple[str, str]] = set()

    # 1. Built-in curated catalog
    for spec in CONNECTOR_CATALOG:
        matched_m = _match_discovered_mcp(spec, discovered_mcps)
        matched_p = _match_discovered_plugins(spec, discovered_plugins)
        for m in matched_m:
            claimed_mcp_keys.add((m["source_agent"], m["name"].lower()))
        for p in matched_p:
            claimed_plugin_keys.add((p["source_agent"], p["name"].lower()))

        ccfg = connectors_cfg.get(spec["id"]) or {}
        items.append(
            _evaluate_connector_item(
                spec,
                ccfg,
                env=env,
                matched_mcps=matched_m,
                matched_plugins=matched_p,
            )
        )

    # 2. User-added custom connectors
    for cid, cspec in sorted(custom_map.items()):
        if not isinstance(cspec, dict):
            continue
        spec_norm = dict(cspec)
        spec_norm["id"] = cid
        matched_m = _match_discovered_mcp(spec_norm, discovered_mcps)
        for m in matched_m:
            claimed_mcp_keys.add((m["source_agent"], m["name"].lower()))
        ccfg = connectors_cfg.get(cid) or {}
        items.append(
            _evaluate_connector_item(
                spec_norm,
                ccfg,
                env=env,
                matched_mcps=matched_m,
                matched_plugins=[],
                is_custom=True,
            )
        )

    # 3. Unclaimed host-discovered MCP servers (group by normalized server name)
    unclaimed_mcps_by_name: dict[str, list[dict[str, Any]]] = {}
    for m in discovered_mcps:
        key = (m["source_agent"], m["name"].lower())
        if key in claimed_mcp_keys:
            continue
        norm = m["name"].lower()
        unclaimed_mcps_by_name.setdefault(norm, []).append(m)

    for norm_name, group in sorted(unclaimed_mcps_by_name.items()):
        first = group[0]
        cid = f"host_mcp_{_slugify_id(norm_name)}"
        agents_str = ", ".join(sorted({TARGET_AGENT_MAP[g["source_agent"]]["short"] for g in group if g["source_agent"] in TARGET_AGENT_MAP}))
        mcp_info = first.get("mcp") or {}
        endpoint_desc = mcp_info.get("url") or (
            f"{mcp_info.get('command', '')} {' '.join(mcp_info.get('args') or [])}".strip()
        )
        spec = {
            "id": cid,
            "name": first["name"],
            "kind": "mcp",
            "category": "custom",
            "icon_key": "mcp",
            "provider": f"Detected in {agents_str}",
            "short_desc": endpoint_desc or f"MCP server detected in {agents_str}",
            "description": f"MCP server tự động phát hiện từ cấu hình host ({agents_str})." + (f" Endpoint: `{endpoint_desc}`" if endpoint_desc else ""),
            "binaries": [],
            "mcp_server_key": first["name"],
            "mcp": mcp_info if (mcp_info.get("url") or mcp_info.get("command")) else None,
            "env_keys": list(mcp_info.get("env_keys") or []),
            "capabilities": [f"Tool: {t}" for t in (first.get("tools") or [])[:8]] or ["Host-configured MCP Server"],
        }
        ccfg = connectors_cfg.get(cid) or {}
        items.append(
            _evaluate_connector_item(
                spec,
                ccfg,
                env=env,
                matched_mcps=group,
                matched_plugins=[],
                is_discovered=True,
                discovered_source=agents_str,
            )
        )

    # 4. Unclaimed host-discovered Plugins (e.g., agent-skills, custom plugins)
    unclaimed_plugins_by_name: dict[str, list[dict[str, Any]]] = {}
    for p in discovered_plugins:
        key = (p["source_agent"], p["name"].lower())
        if key in claimed_plugin_keys:
            continue
        unclaimed_plugins_by_name.setdefault(p["name"].lower(), []).append(p)

    for norm_name, group in sorted(unclaimed_plugins_by_name.items()):
        first = group[0]
        cid = f"host_plugin_{_slugify_id(norm_name)}"
        agents_str = ", ".join(sorted({TARGET_AGENT_MAP[g["source_agent"]]["short"] for g in group if g["source_agent"] in TARGET_AGENT_MAP}))
        sk_list = first.get("skills") or []
        spec = {
            "id": cid,
            "name": first["name"],
            "kind": "plugin",
            "category": "plugins",
            "icon_key": "plugin",
            "provider": f"{agents_str} Plugin",
            "short_desc": first.get("description") or f"Plugin installed in {agents_str}",
            "description": f"Plugin đã cài trên host ({agents_str}) tại `{first.get('path', '')}`.",
            "binaries": [],
            "mcp_server_key": first["name"],
            "mcp": None,
            "env_keys": [],
            "capabilities": [f"Skill: {s}" for s in sk_list[:10]] or ["Installed Agent Plugin"],
        }
        ccfg = connectors_cfg.get(cid) or {}
        items.append(
            _evaluate_connector_item(
                spec,
                ccfg,
                env=env,
                matched_mcps=[],
                matched_plugins=group,
                is_discovered=True,
                discovered_source=agents_str,
            )
        )

    # Sort: connected/enabled first, then installed/needs_auth, then available; alphabetical inside tier
    rank_map = {"connected": 0, "error": 1, "needs_auth": 2, "disabled": 3, "installed": 4, "available": 5}
    items.sort(key=lambda x: (rank_map.get(x["status"], 9), 0 if x["enabled"] else 1, x["name"].lower()))

    # Compute summary
    connected_count = sum(1 for x in items if x["status"] == "connected" and x["enabled"])
    installed_count = sum(1 for x in items if x["installed"])
    mcp_count = sum(1 for x in items if x["kind"] in ("mcp", "hybrid") and x["mcp"])
    plugin_count = sum(1 for x in items if x["kind"] == "plugin" or x["plugin_skills"])
    cli_count = sum(1 for x in items if x["kind"] in ("cli_tool", "hybrid"))

    agent_summary = []
    for ag in TARGET_AGENTS:
        aid = ag["id"]
        cfg_exists = Path(ag["config_path"]).exists()
        bound_cnt = sum(1 for x in items if x["agent_bindings"].get(aid, {}).get("installed"))
        agent_summary.append({
            **ag,
            "config_exists": cfg_exists,
            "connector_count": bound_cnt,
        })

    result = {
        "ok": True,
        "host": socket.gethostname(),
        "config_path": str(CONFIG_PATH),
        "categories": CATEGORIES,
        "target_agents": agent_summary,
        "factory_skills": sf_skills,
        "connectors": items,
        "summary": {
            "total": len(items),
            "connected": connected_count,
            "installed": installed_count,
            "enabled": sum(1 for x in items if x["enabled"]),
            "mcp_count": mcp_count,
            "plugin_count": plugin_count,
            "cli_count": cli_count,
            "factory_skills_count": len(sf_skills),
        },
    }
    with _CONNECTORS_CACHE_LOCK:
        if len(_CONNECTORS_CACHE) > 8:
            _CONNECTORS_CACHE.clear()
        _CONNECTORS_CACHE[cache_key] = (now_mono, result)
    return result


def _find_connector(cid: str) -> dict[str, Any] | None:
    listing = list_connectors()
    for item in listing["connectors"]:
        if item["id"] == cid:
            return item
    return None


# ── Mutations: Configure, Toggle, Custom CRUD, Import MCP JSON ───────────

def save_connector_config(body: dict[str, Any]) -> dict[str, Any]:
    cid = str(body.get("connector_id") or body.get("id") or "").strip()
    if not cid:
        return {"ok": False, "error": "connector_id is required"}

    with _LOCK:
        cfg = _load_config()
        connectors_cfg = cfg.setdefault("connectors", {})
        cur = dict(connectors_cfg.get(cid) or {})

        if "enabled" in body:
            cur["enabled"] = bool(body["enabled"])
        if "binary_override" in body:
            cur["binary_override"] = str(body.get("binary_override") or "").strip()
        if "scope" in body:
            sc = str(body.get("scope") or "global").strip()
            cur["scope"] = sc if sc in ("global", "projects") else "global"
        if "projects" in body and isinstance(body["projects"], list):
            cur["projects"] = [str(p).strip() for p in body["projects"] if str(p).strip()]
        if "bound_adapters" in body and isinstance(body["bound_adapters"], list):
            valid_a = {a["id"] for a in TARGET_AGENTS}
            cur["bound_adapters"] = [str(a) for a in body["bound_adapters"] if str(a) in valid_a]
        if "notes" in body:
            cur["notes"] = str(body.get("notes") or "")[:1000]
        if "env_overrides" in body and isinstance(body["env_overrides"], dict):
            cur["env_overrides"] = _merge_secret_map(cur.get("env_overrides"), body["env_overrides"])
        if "headers" in body and isinstance(body["headers"], dict):
            cur["headers"] = _merge_secret_map(cur.get("headers"), body["headers"])
        if "mcp_override" in body and isinstance(body["mcp_override"], dict):
            mo = body["mcp_override"]
            url = str(mo.get("url") or "").strip()
            cmd = str(mo.get("command") or "").strip()
            raw_args = mo.get("args")
            if isinstance(raw_args, str):
                try:
                    args = shlex.split(raw_args)
                except ValueError:
                    args = [a for a in raw_args.split() if a]
            elif isinstance(raw_args, list):
                args = [str(a).strip() for a in raw_args if str(a).strip()]
            else:
                args = []
            transport = str(mo.get("transport") or ("streamable-http" if url else "stdio")).strip()
            if transport not in ("stdio", "streamable-http", "sse"):
                transport = "streamable-http" if url else "stdio"
            if url or cmd:
                cur["mcp_override"] = {
                    "transport": transport,
                    "url": url,
                    "command": cmd,
                    "args": args,
                }
            else:
                cur.pop("mcp_override", None)

        connectors_cfg[cid] = cur
        _save_config(cfg)

    updated = _find_connector(cid)
    return {"ok": True, "connector_id": cid, "connector": updated}


def create_custom_connector(body: dict[str, Any]) -> dict[str, Any]:
    name = str(body.get("name") or "").strip()
    if not name:
        return {"ok": False, "error": "Connector name is required"}

    kind = str(body.get("kind") or "mcp").strip().lower()
    if kind not in ("mcp", "cli_tool", "plugin", "skill", "hybrid"):
        kind = "mcp"

    category = str(body.get("category") or "custom").strip().lower()
    valid_cats = {c["id"] for c in CATEGORIES} - {"all"}
    if category not in valid_cats:
        category = "custom"

    raw_id = str(body.get("id") or "").strip()
    cid = _slugify_id(raw_id or name, prefix="custom")
    if cid in CATALOG_MAP:
        cid = f"custom_{cid}"

    mcp_in = body.get("mcp") if isinstance(body.get("mcp"), dict) else None
    mcp_obj: dict[str, Any] | None = None
    if mcp_in or kind in ("mcp", "hybrid"):
        m = mcp_in or {}
        url = str(m.get("url") or body.get("url") or "").strip()
        cmd = str(m.get("command") or body.get("command") or "").strip()
        raw_args = m.get("args") if "args" in m else body.get("args")
        if isinstance(raw_args, str):
            try:
                args = shlex.split(raw_args)
            except ValueError:
                args = [x for x in raw_args.split() if x]
        elif isinstance(raw_args, list):
            args = [str(x).strip() for x in raw_args if str(x).strip()]
        else:
            args = []
        transport = str(m.get("transport") or body.get("transport") or ("streamable-http" if url else "stdio")).strip()
        if transport not in ("stdio", "streamable-http", "sse"):
            transport = "streamable-http" if url else "stdio"
        if url or cmd:
            mcp_obj = {
                "transport": transport,
                "url": url,
                "command": cmd,
                "args": args,
                "headers": {},
            }

    raw_bins = body.get("binaries")
    if isinstance(raw_bins, str):
        binaries = [b.strip() for b in raw_bins.split(",") if b.strip()]
    elif isinstance(raw_bins, list):
        binaries = [str(b).strip() for b in raw_bins if str(b).strip()]
    else:
        binaries = []

    raw_env_keys = body.get("env_keys")
    if isinstance(raw_env_keys, str):
        env_keys = [k.strip() for k in raw_env_keys.split(",") if k.strip()]
    elif isinstance(raw_env_keys, list):
        env_keys = [str(k).strip() for k in raw_env_keys if str(k).strip()]
    else:
        env_keys = []

    env_overrides_in = body.get("env_overrides") if isinstance(body.get("env_overrides"), dict) else {}
    for k in env_overrides_in.keys():
        ks = str(k).strip()
        if ks and ks not in env_keys:
            env_keys.append(ks)

    headers_in = body.get("headers") if isinstance(body.get("headers"), dict) else {}

    raw_caps = body.get("capabilities")
    if isinstance(raw_caps, str):
        caps = [c.strip() for c in raw_caps.split(",") if c.strip()]
    elif isinstance(raw_caps, list):
        caps = [str(c).strip() for c in raw_caps if str(c).strip()]
    else:
        caps = []

    if kind == "mcp" and not mcp_obj:
        return {"ok": False, "error": "MCP server requires either a command (stdio) or URL (http/sse)"}

    spec = {
        "id": cid,
        "name": name,
        "kind": kind,
        "category": category,
        "icon_key": str(body.get("icon_key") or ("mcp" if kind == "mcp" else "plugin" if kind == "plugin" else "tool")),
        "provider": str(body.get("provider") or "Custom").strip(),
        "short_desc": str(body.get("short_desc") or body.get("description") or "").strip()[:180],
        "description": str(body.get("description") or body.get("short_desc") or "").strip()[:1000],
        "binaries": binaries,
        "mcp_server_key": _slugify_id(str(body.get("mcp_server_key") or name)),
        "mcp": mcp_obj,
        "env_keys": env_keys,
        "login_cmd": str(body.get("login_cmd") or "").strip(),
        "install_cmd": str(body.get("install_cmd") or "").strip(),
        "docs_url": str(body.get("docs_url") or "").strip(),
        "capabilities": caps or (["Custom MCP Server"] if kind == "mcp" else ["Custom Tool"]),
        "created_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }

    with _LOCK:
        cfg = _load_config()
        cfg.setdefault("custom_connectors", {})[cid] = spec
        ccfg = dict(cfg.setdefault("connectors", {}).get(cid) or {})
        ccfg["enabled"] = bool(body.get("enabled", True))
        if env_overrides_in:
            ccfg["env_overrides"] = _merge_secret_map(ccfg.get("env_overrides"), env_overrides_in)
        if headers_in:
            ccfg["headers"] = _merge_secret_map(ccfg.get("headers"), headers_in)
        cfg["connectors"][cid] = ccfg
        _save_config(cfg)

    return {"ok": True, "connector_id": cid, "connector": _find_connector(cid)}


def delete_custom_connector(connector_id: str) -> dict[str, Any]:
    cid = str(connector_id or "").strip()
    if not cid:
        return {"ok": False, "error": "connector_id is required"}
    with _LOCK:
        cfg = _load_config()
        customs = cfg.get("custom_connectors") or {}
        if cid not in customs:
            return {"ok": False, "error": f"Custom connector not found: {cid}"}
        customs.pop(cid, None)
        (cfg.get("connectors") or {}).pop(cid, None)
        _save_config(cfg)
    return {"ok": True, "deleted": cid}


def import_mcp_json(body: dict[str, Any]) -> dict[str, Any]:
    """Import one or more MCP servers from standard Claude/AGY/Cursor mcpServers JSON."""
    raw = body.get("json_text")
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError as exc:
            return {"ok": False, "error": f"Invalid JSON: {exc}"}
    elif isinstance(raw, dict):
        parsed = raw
    else:
        return {"ok": False, "error": "json_text is required"}

    if not isinstance(parsed, dict):
        return {"ok": False, "error": "JSON must be an object"}

    servers = parsed.get("mcpServers") if isinstance(parsed.get("mcpServers"), dict) else parsed
    if not isinstance(servers, dict) or not servers:
        return {"ok": False, "error": "No MCP servers found in JSON"}

    imported: list[str] = []
    errors: list[str] = []
    for name, entry in servers.items():
        if not isinstance(entry, dict):
            errors.append(f"{name}: expected object")
            continue
        url = str(entry.get("url") or entry.get("serverUrl") or entry.get("httpUrl") or "").strip()
        cmd = str(entry.get("command") or "").strip()
        if not url and not cmd:
            errors.append(f"{name}: missing command or url")
            continue
        env_map = entry.get("env") if isinstance(entry.get("env"), dict) else {}
        headers_map = entry.get("headers") if isinstance(entry.get("headers"), dict) else {}
        res = create_custom_connector({
            "name": str(name),
            "kind": "mcp",
            "category": "custom",
            "provider": "Imported MCP",
            "short_desc": url or f"{cmd} {' '.join(str(a) for a in (entry.get('args') or []))}".strip(),
            "mcp_server_key": str(name),
            "mcp": {
                "transport": str(entry.get("type") or entry.get("transport") or ("streamable-http" if url else "stdio")),
                "url": url,
                "command": cmd,
                "args": entry.get("args") or [],
            },
            "env_keys": list(env_map.keys()),
            "env_overrides": env_map,
            "headers": headers_map,
            "enabled": not bool(entry.get("disabled", False)),
        })
        if res.get("ok"):
            imported.append(res["connector_id"])
        else:
            errors.append(f"{name}: {res.get('error')}")

    if not imported:
        return {"ok": False, "error": "; ".join(errors) or "No valid MCP entries imported"}
    return {"ok": True, "imported": imported, "count": len(imported), "errors": errors}


# ── Live Connection Tester (CLI / MCP stdio / MCP HTTP / Plugin) ─────────
# `_probe_stdio_mcp` and `_probe_http_mcp` are maintained in `connectors/mcp_probe.py`
# and re-exported at the top of this facade for backward compatibility.


def test_connector(body: dict[str, Any]) -> dict[str, Any]:
    """Run preflight + optional live probe for a connector and persist last_test."""
    cid = str(body.get("connector_id") or body.get("id") or "").strip()
    live_probe = bool(body.get("live_probe", True))
    if not cid:
        return {"ok": False, "error": "connector_id is required"}

    item = _find_connector(cid)
    if not item:
        return {"ok": False, "error": f"Unknown connector: {cid}"}

    with _LOCK:
        cfg = _load_config()
        ccfg = dict((cfg.get("connectors") or {}).get(cid) or {})

    raw_env = ccfg.get("env_overrides") if isinstance(ccfg.get("env_overrides"), dict) else {}
    raw_headers = ccfg.get("headers") if isinstance(ccfg.get("headers"), dict) else {}
    env = _build_probe_env(raw_env)

    t0 = time.monotonic()
    checks: list[dict[str, str]] = []
    has_error = False
    has_warn = False

    def add_check(code: str, level: str, message: str, hint: str = "") -> None:
        nonlocal has_error, has_warn
        if level == "error":
            has_error = True
        elif level == "warn":
            has_warn = True
        checks.append({"code": code, "level": level, "message": message, "hint": hint})

    # 1. CLI binary + version + safe read-only auth probe
    spec = CATALOG_MAP.get(cid)
    cli_probe_passed = False
    if cid == "telegram_bot":
        raw_profiles = ccfg.get("profiles") if isinstance(ccfg.get("profiles"), list) else []
        bot_targets: list[tuple[str, str]] = []
        for p in raw_profiles:
            if isinstance(p, dict) and p.get("enabled", True):
                t = str((p.get("env_overrides") or {}).get("TELEGRAM_BOT_TOKEN") or "")
                if t and t != MASK_SENTINEL:
                    bot_targets.append((str(p.get("label") or p.get("id")), t))
        if not bot_targets:
            top_tok = raw_env.get("TELEGRAM_BOT_TOKEN") or os.environ.get("TELEGRAM_BOT_TOKEN") or ""
            if top_tok and top_tok != MASK_SENTINEL:
                bot_targets.append(("Default Bot", top_tok))
        if not bot_targets:
            add_check("telegram_missing", "warn", "Chưa có Bot profile nào được cấu hình TELEGRAM_BOT_TOKEN", "Thêm bot trong tab Tài khoản / Profiles hoặc tạo tự động qua Telegram Account (MTProto).")
        else:
            for blabel, tok in bot_targets[:8]:
                if live_probe:
                    st_b, msg_b, hint_b, _ = _probe_telegram_bot_token(tok, label=blabel)
                    add_check(f"tg_bot_{_slugify_id(blabel)}", "info" if st_b == "pass" else "error", msg_b, hint_b)
                else:
                    add_check(f"tg_bot_{_slugify_id(blabel)}", "info", f"Bot `{blabel}` đã cấu hình TELEGRAM_BOT_TOKEN")
    elif cid == "telegram_mtproto":
        py_bin = _resolve_pyrogram_python()
        has_pyro = bool(list(Path(py_bin).parent.parent.glob("lib/python*/site-packages/pyrogram")))
        if has_pyro:
            add_check("pyrogram_runtime", "info", f"Pyrogram runtime sẵn sàng trên WD_BLACK: {py_bin}")
        else:
            add_check("pyrogram_missing", "error", "Không tìm thấy Pyrogram trong Python venv trên WD_BLACK", "Cài pyrogram vào venv trên WD_BLACK.")
        if live_probe and has_pyro:
            st_m, msg_m, hint_m, _ = _probe_telegram_mtproto_profile(profile_id=str(ccfg.get("default_profile_id") or ""))
            add_check("tg_mtproto_whoami", "info" if st_m == "pass" else ("warn" if st_m == "warn" else "error"), msg_m, hint_m)
    elif item["binary_path"]:
        ver = _detect_binary_version(item["binary_path"], env)
        add_check("binary_ok", "info", f"Binary: {item['binary_path']}" + (f" (v{ver})" if ver else ""))
        probe_cmd = spec.get("probe_cmd") if spec else None
        if live_probe and probe_cmd:
            resolved_probe_bin = shutil.which(probe_cmd[0], path=env.get("PATH", ""))
            if resolved_probe_bin:
                code, out, err = _run_quick_cmd([resolved_probe_bin, *probe_cmd[1:]], env=env, timeout=6.0)
                first_line = (out or err).splitlines()[0].strip()[:140] if (out or err).strip() else ""
                if code == 0:
                    cli_probe_passed = True
                    # For multi-line auth outputs (like gh auth status), include account line if present
                    summary_line = first_line or "OK"
                    for ln in (out or err).splitlines():
                        if "Logged in to" in ln:
                            summary_line = ln.strip().lstrip("✓").strip()[:140]
                            break
                    add_check("cli_probe_ok", "info", f"CLI Probe (`{' '.join(probe_cmd)}`): {summary_line}")
                else:
                    add_check(
                        "cli_probe_warn",
                        "warn",
                        f"CLI Probe chưa xác thực (`{' '.join(probe_cmd)}`): {first_line or f'exit {code}'}",
                        item.get("login_cmd") or "Chạy lệnh đăng nhập CLI hoặc cấu hình API token.",
                    )
    elif item["kind"] == "cli_tool":
        add_check(
            "binary_missing",
            "error",
            f"Không tìm thấy CLI binary ({', '.join(item['binaries']) or 'custom'}) trên PATH",
            item.get("install_cmd") or "Cài CLI vào WD_BLACK hoặc chỉ định Binary Override.",
        )

    # 2. Host agent & plugin bindings
    bound_agents = [TARGET_AGENT_MAP[a]["label"] for a, b in item["agent_bindings"].items() if b["installed"] and not b["disabled"]]
    if bound_agents:
        add_check("host_agents", "info", f"Đã gắn trên AI CLI: {', '.join(bound_agents)}")
    if item["plugin_skills"]:
        add_check("plugin_skills", "info", f"Plugin skills sẵn sàng ({len(item['plugin_skills'])}): {', '.join(item['plugin_skills'][:6])}")

    # 3. Auth / env visibility
    env_is_optional = bool(spec.get("env_optional", False)) if spec else False
    if item["env_keys_configured"]:
        add_check("env_ready", "info", f"Configured env keys: {', '.join(item['env_keys_configured'])}")
    elif item["auth_files_found"]:
        add_check("auth_files", "info", f"Host auth files: {', '.join(item['auth_files_found'])}")
    elif item["env_keys"] and not bound_agents and not env_is_optional:
        add_check(
            "env_optional",
            "warn",
            f"Chưa cấu hình env key ({', '.join(item['env_keys'])})",
            item.get("login_cmd") or "Nhập API key trong Config & Auth nếu server yêu cầu.",
        )

    # 4. MCP check (stdio or remote HTTP/SSE)
    mcp = item.get("mcp")
    if mcp:
        url = str(mcp.get("url") or "").strip()
        cmd = str(mcp.get("command") or "").strip()
        args = list(mcp.get("args") or [])
        if url:
            if live_probe:
                st, msg, hint = _probe_http_mcp(url, raw_headers)
                # Remote OAuth MCPs already bound to an AI CLI (AGY/Codex/Claude) or backed by an authenticated CLI
                # naturally return HTTP 401 to unauthenticated raw probes because the host CLI manages OAuth tokens.
                if st == "warn" and (bound_agents or (cli_probe_passed and bool(item["auth_files_found"]))):
                    oauth_owner = ", ".join(bound_agents) if bound_agents else "Host CLI"
                    add_check(
                        "mcp_http_oauth",
                        "info",
                        f"Remote MCP endpoint reachable ({url}) · OAuth/Auth được quản lý bởi {oauth_owner}",
                    )
                else:
                    add_check("mcp_http", "info" if st == "pass" else ("warn" if st == "warn" else "error"), msg, hint)
            else:
                add_check("mcp_url", "info", f"MCP endpoint configured: {url}")
        elif cmd:
            cmd_path = shutil.which(cmd, path=env.get("PATH", ""))
            if not cmd_path:
                add_check("mcp_cmd_missing", "error", f"MCP command `{cmd}` không tìm thấy trên PATH")
            else:
                add_check("mcp_cmd_found", "info", f"MCP command ready: {cmd_path} {' '.join(args)}")
                if live_probe and cmd not in ("npx", "uvx"):
                    # Only auto-spawn local installed binaries; npx/uvx may download packages on first run
                    st, msg, hint = _probe_stdio_mcp(cmd_path, args, env)
                    add_check("mcp_stdio_probe", "info" if st == "pass" else ("warn" if st == "warn" else "error"), msg, hint)
                elif live_probe and cmd in ("npx", "uvx"):
                    add_check("mcp_stdio_ready", "info", f"Runner `{cmd}` sẵn sàng (không tự tải package khi probe để bảo vệ storage & tốc độ).")

    if not checks:
        add_check("catalog_only", "warn", "Connector đang ở trạng thái Catalog — chưa cài đặt hoặc cấu hình.")

    duration_ms = int((time.monotonic() - t0) * 1000)
    status = "fail" if has_error else ("warn" if has_warn else "pass")
    result = {
        "status": status,
        "tested_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "duration_ms": duration_ms,
        "checks": checks,
    }

    with _LOCK:
        cfg = _load_config()
        ccfg_mut = dict((cfg.get("connectors") or {}).get(cid) or {})
        ccfg_mut["last_test"] = result
        cfg.setdefault("connectors", {})[cid] = ccfg_mut
        _save_config(cfg)

    return {"ok": True, "connector_id": cid, "result": result, "connector": _find_connector(cid)}


# ── Safe Sync to AI Agent Configs (AGY / Codex / Claude / Gemini / Cursor) ─

def _upsert_codex_toml_mcp(toml_text: str, server_key: str, entry: dict[str, Any] | None) -> str:
    """Safely add, replace, or remove `[mcp_servers.<server_key>]` in Codex config.toml."""
    safe_key = re.sub(r"[^a-zA-Z0-9_-]", "_", server_key).strip("_") or "custom"
    header_pat = re.compile(rf"^\s*\[mcp_servers\.{re.escape(safe_key)}(?:\.[^\]]+)?\]\s*$")
    any_table_pat = re.compile(r"^\s*\[.+\]\s*$")

    lines = toml_text.splitlines()
    kept: list[str] = []
    skipping = False
    for line in lines:
        if header_pat.match(line):
            skipping = True
            continue
        if skipping and any_table_pat.match(line):
            skipping = False
        if not skipping:
            kept.append(line)

    # Trim trailing empty lines cleanly
    while kept and not kept[-1].strip():
        kept.pop()

    if entry is not None:
        block = ["", f"[mcp_servers.{safe_key}]"]
        if entry.get("url"):
            block.append(f'url = {json.dumps(entry["url"])}')
        elif entry.get("command"):
            block.append(f'command = {json.dumps(entry["command"])}')
            args = entry.get("args") or []
            if args:
                block.append("args = [" + ", ".join(json.dumps(str(a)) for a in args) + "]")
        env_map = entry.get("env") or {}
        if env_map:
            block.append(f"[mcp_servers.{safe_key}.env]")
            for k, v in env_map.items():
                block.append(f"{k} = {json.dumps(str(v))}")
        kept.extend(block)

    return "\n".join(kept).lstrip("\n") + "\n"


def sync_connector_to_agent(body: dict[str, Any]) -> dict[str, Any]:
    """Explicitly sync (add or remove) an MCP connector to a target AI CLI config file."""
    cid = str(body.get("connector_id") or "").strip()
    target_agent = str(body.get("target_agent") or "").strip()
    action = str(body.get("action") or "add").strip().lower()
    if cid == "" or target_agent not in TARGET_AGENT_MAP:
        return {"ok": False, "error": "Valid connector_id and target_agent are required"}
    if action not in ("add", "remove"):
        return {"ok": False, "error": "action must be 'add' or 'remove'"}

    item = _find_connector(cid)
    if not item:
        return {"ok": False, "error": f"Unknown connector: {cid}"}
    mcp = item.get("mcp")
    if action == "add" and not mcp:
        return {"ok": False, "error": f"Connector '{item['name']}' does not define an MCP server"}

    with _LOCK:
        cfg = _load_config()
        ccfg = (cfg.get("connectors") or {}).get(cid) or {}
    raw_env = ccfg.get("env_overrides") if isinstance(ccfg.get("env_overrides"), dict) else {}
    raw_headers = ccfg.get("headers") if isinstance(ccfg.get("headers"), dict) else {}

    agent_spec = TARGET_AGENT_MAP[target_agent]
    target_path = Path(agent_spec["config_path"])
    server_key = item.get("mcp_server_key") or _slugify_id(cid)

    entry: dict[str, Any] | None = None
    if action == "add" and mcp:
        entry = {}
        if mcp.get("url"):
            entry["url"] = mcp["url"]
            if agent_spec["format"] == "json_mcpServers":
                entry["type"] = "sse" if mcp.get("transport") == "sse" else "http"
                clean_h = {k: v for k, v in raw_headers.items() if k and v and v != MASK_SENTINEL}
                if clean_h:
                    entry["headers"] = clean_h
        elif mcp.get("command"):
            entry["command"] = mcp["command"]
            entry["args"] = list(mcp.get("args") or [])
            # telegram_mtproto MCP reads credentials directly from SoftwareFactory's chmod-600 vault on WD_BLACK
            if cid != "telegram_mtproto":
                clean_e = {k: v for k, v in raw_env.items() if k and v and v != MASK_SENTINEL}
                if clean_e:
                    entry["env"] = clean_e
            else:
                entry["env"] = {"SF_ROOT": str(SF_ROOT)}

    try:
        target_path.parent.mkdir(parents=True, exist_ok=True)
        # Backup existing config before modifying (preserve restrictive 0o600 mode)
        if target_path.is_file():
            bak_path = target_path.with_name(target_path.name + ".sf-bak")
            shutil.copy2(target_path, bak_path)
            try:
                os.chmod(bak_path, 0o600)
            except OSError:
                pass

        if agent_spec["format"] == "json_mcpServers":
            cur_data: dict[str, Any] = {}
            if target_path.is_file():
                loaded = _safe_read_json(target_path)
                if isinstance(loaded, dict):
                    cur_data = loaded
            servers = cur_data.get("mcpServers")
            if not isinstance(servers, dict):
                servers = {}
                cur_data["mcpServers"] = servers
            if action == "add" and entry is not None:
                servers[server_key] = entry
            else:
                servers.pop(server_key, None)
            tmp = target_path.with_suffix(target_path.suffix + f".sf-tmp.{os.getpid()}")
            tmp.write_text(json.dumps(cur_data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            try:
                os.chmod(tmp, 0o600)
            except OSError:
                pass
            os.replace(tmp, target_path)
            try:
                os.chmod(target_path, 0o600)
            except OSError:
                pass

        elif agent_spec["format"] == "toml_codex":
            cur_text = target_path.read_text(encoding="utf-8") if target_path.is_file() else ""
            new_text = _upsert_codex_toml_mcp(cur_text, server_key, entry if action == "add" else None)
            # Validate generated TOML parses cleanly before replacing
            tomllib.loads(new_text)
            tmp = target_path.with_suffix(target_path.suffix + f".sf-tmp.{os.getpid()}")
            tmp.write_text(new_text, encoding="utf-8")
            try:
                os.chmod(tmp, 0o600)
            except OSError:
                pass
            os.replace(tmp, target_path)
            try:
                os.chmod(target_path, 0o600)
            except OSError:
                pass
    except OSError as exc:
        return {"ok": False, "error": f"Failed to write {target_path}: {exc}"}
    except Exception as exc:
        return {"ok": False, "error": f"Sync error: {exc}"}

    invalidate_connectors_cache()
    return {
        "ok": True,
        "action": action,
        "target_agent": target_agent,
        "server_key": server_key,
        "config_path": str(target_path),
        "connector": _find_connector(cid),
    }


# ── Multi-Profile / Multi-Account Management & Telegram Probes ───────────
# `_probe_telegram_bot_token` is maintained in `connectors/mcp_probe.py`
# and re-exported at the top of this facade for backward compatibility.


def _probe_telegram_mtproto_profile(*, profile_id: str = "") -> tuple[str, str, str, dict[str, Any]]:
    """Run telegram_mtproto_mcp.py --whoami via WD_BLACK Pyrogram venv."""
    py_bin = _resolve_pyrogram_python()
    if not TG_MCP_SCRIPT.is_file():
        return "fail", f"Không tìm thấy MCP server script: {TG_MCP_SCRIPT}", "", {}
    env = _build_probe_env({"SF_ROOT": str(SF_ROOT)})
    cmd = [py_bin, str(TG_MCP_SCRIPT), "--whoami"]
    if profile_id:
        cmd.append(profile_id)
    code, out, err = _run_quick_cmd(cmd, env=env, timeout=15.0)
    raw = (out or err).strip()
    try:
        data = json.loads(out.splitlines()[-1]) if out.strip() else {}
    except Exception:
        data = {}
    if code == 0 and data.get("ok"):
        is_bot = bool(data.get("is_bot"))
        uname = data.get("username") or ""
        fname = data.get("first_name") or ""
        uid = data.get("id")
        identity = f"@{uname}" if uname else f"{fname or 'Account'} ({uid})"
        acct_type = "bot_mtproto" if is_bot else "user"
        if is_bot:
            msg = f"MTProto Connected (Bot session): {identity} (id={uid})"
            hint = "Session hiện tại là Bot MTProto (gửi file lớn/MTProto OK). Để tự tạo bot qua @BotFather & đọc toàn bộ chat/channel, hãy bấm 'Đăng nhập User Account (OTP)'."
            return "pass", msg, hint, {"identity": identity, "account_type": acct_type, "user_id": uid}
        msg = f"MTProto Connected (User Account): {identity} (id={uid}) · @BotFather ready"
        hint = "Có thể tự tạo nhiều bot qua @BotFather, đọc/tìm kiếm group & channel." + (" (Đang ở chế độ Read-Only)" if not data.get("allow_write") else " (Write/BotFather ENABLED)")
        return "pass", msg, hint, {"identity": identity, "account_type": acct_type, "user_id": uid}
    err_msg = data.get("error") or raw[:240] or f"exit {code}"
    if "Chưa có TELEGRAM_SESSION" in err_msg or "Thiếu TELEGRAM_API_ID" in err_msg:
        return "warn", err_msg, "Dùng wizard Đăng nhập User Account (OTP) trong tab Tài khoản / Profiles.", {}
    return "fail", f"MTProto probe lỗi: {err_msg}", "Kiểm tra API_ID, API_HASH và session.", {}


def save_connector_profile(body: dict[str, Any]) -> dict[str, Any]:
    """Create or update a named account/bot profile inside ANY connector."""
    cid = str(body.get("connector_id") or "").strip()
    if not cid:
        return {"ok": False, "error": "connector_id is required"}

    label = str(body.get("label") or "").strip()
    raw_pid = str(body.get("profile_id") or body.get("id") or "").strip()
    if not label and not raw_pid:
        return {"ok": False, "error": "Profile label is required"}
    pid = _slugify_id(raw_pid or label, prefix="prof")

    with _LOCK:
        cfg = _load_config()
        ccfg = dict(cfg.setdefault("connectors", {}).get(cid) or {})
        profiles = list(ccfg.get("profiles") or [])
        existing = next((p for p in profiles if isinstance(p, dict) and p.get("id") == pid), {})

        new_env = _merge_secret_map(existing.get("env_overrides"), body.get("env_overrides")) if "env_overrides" in body else dict(existing.get("env_overrides") or {})
        new_headers = _merge_secret_map(existing.get("headers"), body.get("headers")) if "headers" in body else dict(existing.get("headers") or {})

        scope = str(body.get("scope") or existing.get("scope") or "global").strip()
        if scope not in ("global", "projects"):
            scope = "global"
        raw_projs = body.get("projects") if "projects" in body else existing.get("projects") or []
        if isinstance(raw_projs, str):
            projects = [x.strip() for x in raw_projs.split(",") if x.strip()]
        elif isinstance(raw_projs, list):
            projects = [str(x).strip() for x in raw_projs if str(x).strip()]
        else:
            projects = []

        updated_prof = {
            "id": pid,
            "label": label or str(existing.get("label") or pid),
            "account_type": str(body.get("account_type") or existing.get("account_type") or ("bot" if cid == "telegram_bot" else "account")),
            "identity": str(body.get("identity") if "identity" in body else (existing.get("identity") or "")),
            "enabled": bool(body.get("enabled", existing.get("enabled", True))),
            "scope": scope,
            "projects": projects,
            "notes": str(body.get("notes") if "notes" in body else (existing.get("notes") or ""))[:600],
            "env_overrides": new_env,
            "headers": new_headers,
            "last_test": existing.get("last_test"),
        }

        replaced = False
        for i, p in enumerate(profiles):
            if isinstance(p, dict) and p.get("id") == pid:
                profiles[i] = updated_prof
                replaced = True
                break
        if not replaced:
            profiles.append(updated_prof)

        ccfg["profiles"] = profiles
        ccfg["enabled"] = True
        if body.get("set_default") or not ccfg.get("default_profile_id"):
            ccfg["default_profile_id"] = pid
        cfg["connectors"][cid] = ccfg
        _save_config(cfg)

    return {"ok": True, "connector_id": cid, "profile_id": pid, "connector": _find_connector(cid)}


def delete_connector_profile(connector_id: str, profile_id: str) -> dict[str, Any]:
    cid = str(connector_id or "").strip()
    pid = str(profile_id or "").strip()
    if not cid or not pid:
        return {"ok": False, "error": "connector_id and profile_id are required"}

    with _LOCK:
        cfg = _load_config()
        ccfg = dict((cfg.get("connectors") or {}).get(cid) or {})
        profiles = [p for p in (ccfg.get("profiles") or []) if isinstance(p, dict)]
        kept = [p for p in profiles if p.get("id") != pid]
        if len(kept) == len(profiles):
            return {"ok": False, "error": f"Profile not found: {pid}"}
        ccfg["profiles"] = kept
        if ccfg.get("default_profile_id") == pid:
            ccfg["default_profile_id"] = kept[0]["id"] if kept else ""
        cfg.setdefault("connectors", {})[cid] = ccfg
        _save_config(cfg)

    return {"ok": True, "connector_id": cid, "deleted_profile_id": pid, "connector": _find_connector(cid)}


def set_default_profile(connector_id: str, profile_id: str) -> dict[str, Any]:
    cid = str(connector_id or "").strip()
    pid = str(profile_id or "").strip()
    if not cid or not pid:
        return {"ok": False, "error": "connector_id and profile_id are required"}

    with _LOCK:
        cfg = _load_config()
        ccfg = dict((cfg.get("connectors") or {}).get(cid) or {})
        profiles = [p for p in (ccfg.get("profiles") or []) if isinstance(p, dict)]
        if not any(p.get("id") == pid for p in profiles):
            return {"ok": False, "error": f"Profile not found: {pid}"}
        ccfg["default_profile_id"] = pid
        cfg.setdefault("connectors", {})[cid] = ccfg
        _save_config(cfg)

    return {"ok": True, "connector_id": cid, "default_profile_id": pid, "connector": _find_connector(cid)}


def test_connector_profile(body: dict[str, Any]) -> dict[str, Any]:
    """Run a live test against a specific profile inside a connector and persist its identity & last_test."""
    cid = str(body.get("connector_id") or "").strip()
    pid = str(body.get("profile_id") or "").strip()
    if not cid or not pid:
        return {"ok": False, "error": "connector_id and profile_id are required"}

    with _LOCK:
        cfg = _load_config()
        ccfg = dict((cfg.get("connectors") or {}).get(cid) or {})
        profiles = [p for p in (ccfg.get("profiles") or []) if isinstance(p, dict)]
        prof = next((p for p in profiles if p.get("id") == pid), None)
    if not prof:
        return {"ok": False, "error": f"Profile not found: {pid}"}

    pe = prof.get("env_overrides") if isinstance(prof.get("env_overrides"), dict) else {}
    t0 = time.monotonic()
    meta: dict[str, Any] = {}
    if cid == "telegram_bot":
        tok = str(pe.get("TELEGRAM_BOT_TOKEN") or "").strip()
        if not tok or tok == MASK_SENTINEL:
            st, msg, hint = "warn", "Chưa nhập TELEGRAM_BOT_TOKEN cho bot này", "Mở sửa profile và nhập token từ @BotFather."
        else:
            st, msg, hint, meta = _probe_telegram_bot_token(tok, label=str(prof.get("label") or pid))
    elif cid == "telegram_mtproto":
        st, msg, hint, meta = _probe_telegram_mtproto_profile(profile_id=pid)
    else:
        set_keys = [k for k, v in pe.items() if v and v != MASK_SENTINEL]
        if set_keys:
            st, msg, hint = "pass", f"Profile `{prof.get('label')}` sẵn sàng ({len(set_keys)} env keys configured)", ""
        else:
            st, msg, hint = "warn", f"Profile `{prof.get('label')}` chưa có biến môi trường nào", "Nhập API key / token cho profile."

    result = {
        "status": st,
        "tested_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "duration_ms": int((time.monotonic() - t0) * 1000),
        "message": msg,
        "hint": hint,
    }

    with _LOCK:
        cfg2 = _load_config()
        ccfg2 = dict((cfg2.get("connectors") or {}).get(cid) or {})
        profs2 = list(ccfg2.get("profiles") or [])
        for p in profs2:
            if isinstance(p, dict) and p.get("id") == pid:
                p["last_test"] = result
                if meta.get("identity"):
                    p["identity"] = meta["identity"]
                if meta.get("account_type"):
                    p["account_type"] = meta["account_type"]
                break
        ccfg2["profiles"] = profs2
        if ccfg2.get("default_profile_id") == pid:
            ccfg2["last_test"] = {
                "status": st,
                "tested_at": result["tested_at"],
                "duration_ms": result["duration_ms"],
                "checks": [{"code": "profile_test", "level": "info" if st == "pass" else ("warn" if st == "warn" else "error"), "message": msg, "hint": hint}],
            }
        cfg2.setdefault("connectors", {})[cid] = ccfg2
        _save_config(cfg2)

    return {"ok": True, "connector_id": cid, "profile_id": pid, "result": result, "connector": _find_connector(cid)}


# ── In-Dashboard Telegram MTProto User Account OTP / 2FA Login Flow ──────

def _prune_expired_tg_flows_locked() -> None:
    now = time.monotonic()
    expired = [fid for fid, f in _TG_AUTH_FLOWS.items() if now - float(f.get("created_mono") or 0) > _TG_AUTH_FLOW_TTL_SECONDS]
    for fid in expired:
        flow = _TG_AUTH_FLOWS.pop(fid, None)
        if flow and flow.get("workdir"):
            shutil.rmtree(flow["workdir"], ignore_errors=True)


def _run_tg_auth_helper(mode: str, payload: dict[str, Any], timeout: float = 25.0) -> dict[str, Any]:
    py_bin = _resolve_pyrogram_python()
    if not TG_AUTH_HELPER_SCRIPT.is_file():
        return {"ok": False, "error": f"Auth helper script not found: {TG_AUTH_HELPER_SCRIPT}"}
    try:
        proc = subprocess.run(
            [py_bin, str(TG_AUTH_HELPER_SCRIPT), mode],
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            timeout=timeout,
            env=_build_probe_env(),
        )
        out = (proc.stdout or "").strip()
        if out:
            return json.loads(out.splitlines()[-1])
        return {"ok": False, "error": (proc.stderr or f"exit {proc.returncode}").strip()[:300]}
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": "Telegram MTProto auth timeout — kiểm tra kết nối mạng."}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def start_telegram_mtproto_auth(body: dict[str, Any]) -> dict[str, Any]:
    """Step 1: Send Telegram OTP code to phone_number using profile's API_ID + API_HASH."""
    phone = str(body.get("phone_number") or "").strip()
    profile_id = str(body.get("profile_id") or "").strip()
    label = str(body.get("label") or "").strip()
    if not phone or not re.match(r"^\+?\d{7,16}$", phone.replace(" ", "").replace("-", "")):
        return {"ok": False, "error": "Vui lòng nhập số điện thoại quốc tế hợp lệ (vd: +84901234567)."}
    phone_clean = phone.replace(" ", "").replace("-", "")
    if not phone_clean.startswith("+"):
        phone_clean = "+" + phone_clean

    # Resolve API_ID + API_HASH from body OR target profile OR default telegram_mtproto profile
    api_id = str(body.get("api_id") or "").strip()
    api_hash = str(body.get("api_hash") or "").strip()
    with _LOCK:
        cfg = _load_config()
        mt = (cfg.get("connectors") or {}).get("telegram_mtproto") or {}
        profs = [p for p in (mt.get("profiles") or []) if isinstance(p, dict)]
        target = next((p for p in profs if p.get("id") == profile_id), None) if profile_id else None
        if not target and profs:
            def_id = mt.get("default_profile_id")
            target = next((p for p in profs if p.get("id") == def_id), profs[0])
        if target:
            pe = target.get("env_overrides") or {}
            if not api_id:
                api_id = str(pe.get("TELEGRAM_API_ID") or "").strip()
            if not api_hash or api_hash == MASK_SENTINEL:
                api_hash = str(pe.get("TELEGRAM_API_HASH") or "").strip()
        if not api_id:
            api_id = str((mt.get("env_overrides") or {}).get("TELEGRAM_API_ID") or "").strip()
        if not api_hash or api_hash == MASK_SENTINEL:
            api_hash = str((mt.get("env_overrides") or {}).get("TELEGRAM_API_HASH") or "").strip()

    if not api_id or not api_hash:
        return {"ok": False, "error": "Thiếu TELEGRAM_API_ID hoặc TELEGRAM_API_HASH. Hãy cấu hình trước hoặc nhập kèm."}

    tmp_base = (WD_BLACK_SYSTEM / "Temp" / "sf-tg-auth") if WD_BLACK_SYSTEM.is_dir() else Path(tempfile.gettempdir()) / "sf-tg-auth"
    tmp_base.mkdir(parents=True, exist_ok=True)
    flow_id = f"tgauth_{secrets.token_hex(8)}"
    workdir = str(tmp_base / flow_id)

    res = _run_tg_auth_helper("start", {
        "api_id": api_id,
        "api_hash": api_hash,
        "phone_number": phone_clean,
        "workdir": workdir,
    })
    if not res.get("ok"):
        shutil.rmtree(workdir, ignore_errors=True)
        return {"ok": False, "error": res.get("error") or "Không gửi được mã OTP Telegram."}

    with _TG_AUTH_FLOWS_LOCK:
        _prune_expired_tg_flows_locked()
        _TG_AUTH_FLOWS[flow_id] = {
            "flow_id": flow_id,
            "created_mono": time.monotonic(),
            "workdir": workdir,
            "api_id": api_id,
            "api_hash": api_hash,
            "phone_number": phone_clean,
            "phone_code_hash": res["phone_code_hash"],
            "profile_id": profile_id or (target.get("id") if target else _slugify_id(label or "telegram_user")),
            "label": label or (target.get("label") if target else "Telegram User Account"),
            "needs_2fa": False,
        }

    return {
        "ok": True,
        "auth_flow_id": flow_id,
        "code_type": res.get("code_type") or "APP",
        "message": f"Đã gửi mã OTP tới ứng dụng Telegram của số {phone_clean[:4]}••••{phone_clean[-3:]}.",
    }


def verify_telegram_mtproto_auth(body: dict[str, Any]) -> dict[str, Any]:
    """Step 2: Verify OTP (+ optional 2FA password), export session_string, save into WD_BLACK profile."""
    flow_id = str(body.get("auth_flow_id") or "").strip()
    code = str(body.get("code") or "").strip()
    password = str(body.get("password") or "")
    if not flow_id:
        return {"ok": False, "error": "auth_flow_id is required"}

    with _TG_AUTH_FLOWS_LOCK:
        _prune_expired_tg_flows_locked()
        flow = _TG_AUTH_FLOWS.get(flow_id)
        if not flow:
            return {"ok": False, "error": "Phiên đăng nhập OTP đã hết hạn. Vui lòng bấm Gửi OTP lại."}
        flow_copy = dict(flow)

    res = _run_tg_auth_helper("verify", {
        "api_id": flow_copy["api_id"],
        "api_hash": flow_copy["api_hash"],
        "phone_number": flow_copy["phone_number"],
        "phone_code_hash": flow_copy["phone_code_hash"],
        "code": code,
        "password": password,
        "password_step_only": bool(flow_copy.get("needs_2fa")),
        "workdir": flow_copy["workdir"],
    })

    if res.get("needs_2fa"):
        with _TG_AUTH_FLOWS_LOCK:
            if flow_id in _TG_AUTH_FLOWS:
                _TG_AUTH_FLOWS[flow_id]["needs_2fa"] = True
        return {
            "ok": False,
            "needs_2fa": True,
            "auth_flow_id": flow_id,
            "hint": res.get("hint") or "",
            "error": res.get("error") or "Cần nhập mật khẩu 2FA.",
        }

    if not res.get("ok"):
        return {"ok": False, "error": res.get("error") or "Xác thực OTP thất bại."}

    # Success! Clean up temp auth workdir immediately
    with _TG_AUTH_FLOWS_LOCK:
        popped = _TG_AUTH_FLOWS.pop(flow_id, None)
        if popped and popped.get("workdir"):
            shutil.rmtree(popped["workdir"], ignore_errors=True)

    user = res.get("user") or {}
    uname = user.get("username") or ""
    fname = user.get("first_name") or ""
    identity = f"@{uname}" if uname else f"{fname or 'User'} ({user.get('id')})"
    pid = flow_copy["profile_id"]

    # Preserve existing profile env keys (like TELEGRAM_ALLOW_WRITE) while upgrading to user session_string
    with _LOCK:
        cfg = _load_config()
        mt = (cfg.get("connectors") or {}).get("telegram_mtproto") or {}
        existing = next((p for p in (mt.get("profiles") or []) if isinstance(p, dict) and p.get("id") == pid), {})
    existing_env = dict(existing.get("env_overrides") or {})
    existing_env["TELEGRAM_API_ID"] = flow_copy["api_id"]
    existing_env["TELEGRAM_API_HASH"] = flow_copy["api_hash"]
    existing_env["TELEGRAM_SESSION_STRING"] = res["session_string"]

    saved = save_connector_profile({
        "connector_id": "telegram_mtproto",
        "profile_id": pid,
        "label": flow_copy["label"],
        "account_type": "user",
        "identity": identity,
        "enabled": True,
        "set_default": True,
        "env_overrides": existing_env,
        "notes": existing.get("notes") or f"User Account MTProto ({identity}) — @BotFather ready",
    })
    return {
        "ok": True,
        "user": user,
        "identity": identity,
        "profile_id": pid,
        "connector": saved.get("connector"),
    }


# ── Runtime Integration Helpers for AI CLI & ContextCompiler ─────────────

def get_enabled_tool_env(*, adapter_id: str = "", project_slug: str = "") -> dict[str, str]:
    """Return configured env overrides from enabled connectors + matching profile scoped to adapter/project."""
    with _LOCK:
        cfg = _load_config()
    out: dict[str, str] = {}
    connectors_cfg = cfg.get("connectors") or {}
    for _cid, ccfg in connectors_cfg.items():
        if not isinstance(ccfg, dict):
            continue
        if not ccfg.get("enabled", False):
            continue
        bound = ccfg.get("bound_adapters")
        if adapter_id and isinstance(bound, list) and bound and adapter_id not in bound:
            continue
        scope = str(ccfg.get("scope") or "global")
        projects = ccfg.get("projects") or []
        # Fail closed: project-scoped connector must NOT inject secrets into unscoped or mismatched runs
        if scope == "projects" and projects and (not project_slug or project_slug not in projects):
            continue
        env_map = ccfg.get("env_overrides")
        if isinstance(env_map, dict):
            for k, v in env_map.items():
                ks = str(k).strip()
                vs = str(v or "")
                if ks and vs and vs != MASK_SENTINEL:
                    out[ks] = vs

        # Overlay matching enabled profile (project-specific match wins over default profile; fail-closed on project scope)
        profiles = [p for p in (ccfg.get("profiles") or []) if isinstance(p, dict) and p.get("enabled", True)]
        if profiles:
            def _profile_matches_project(p: dict[str, Any]) -> bool:
                if p.get("scope") != "projects":
                    return True
                p_projs = p.get("projects") or []
                if not p_projs:
                    return True
                return bool(project_slug and project_slug in p_projs)

            chosen = None
            if project_slug:
                for p in profiles:
                    if p.get("scope") == "projects" and project_slug in (p.get("projects") or []):
                        chosen = p
                        break
            if not chosen:
                def_id = str(ccfg.get("default_profile_id") or "")
                for p in profiles:
                    if p.get("id") == def_id and _profile_matches_project(p):
                        chosen = p
                        break
            if not chosen:
                for p in profiles:
                    if _profile_matches_project(p):
                        chosen = p
                        break
            if chosen and isinstance(chosen.get("env_overrides"), dict):
                for k, v in chosen["env_overrides"].items():
                    ks = str(k).strip()
                    vs = str(v or "")
                    if ks and vs and vs != MASK_SENTINEL:
                        out[ks] = vs
    return out


def build_active_tools_context(*, project_slug: str = "", max_chars: int = 900) -> str:
    """Build a compact, secret-free summary of active Factory Tools & MCP for agent prompts."""
    try:
        data = list_connectors()
    except Exception:
        return ""

    lines: list[str] = []
    for c in data.get("connectors") or []:
        if not c.get("enabled") or c.get("status") not in ("connected", "needs_auth"):
            continue
        cfg = c.get("config") or {}
        if cfg.get("scope") == "projects" and project_slug:
            projs = cfg.get("projects") or []
            if projs and project_slug not in projs:
                continue
        kind = c.get("kind") or "tool"
        hint = c.get("status_hint") or ""
        caps = ", ".join((c.get("capabilities") or [])[:3])
        line = f"- **{c['name']}** (`{kind}` · {c['status_label']}" + (f" · {hint}" if hint else "") + ")" + (f": {caps}" if caps else "")
        lines.append(line)

    if not lines:
        return ""
    text = "\n".join(lines)
    if len(text) > max_chars:
        text = text[:max_chars].rsplit("\n", 1)[0] + "\n- …"
    return text
