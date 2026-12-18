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

import base64
import contextlib
import fcntl
import hashlib
import hmac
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
import urllib.parse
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
    validate_stdio_command,
)

SF_ROOT = Path(os.environ.get("SF_ROOT") or Path(__file__).resolve().parent.parent)
WD_BLACK_SYSTEM = Path(os.environ.get("SF_STORAGE_VOLUME", "/Volumes/WD_BLACK")) / "System"
HOME_DIR = Path.home()
_INITIAL_HOME_DIR = HOME_DIR
_INITIAL_WD_BLACK_SYSTEM = WD_BLACK_SYSTEM

DATA_DIR = SF_ROOT / "dashboard" / "data"
CONFIG_PATH = DATA_DIR / "tool-connectors-config.json"
TG_MCP_SCRIPT = SF_ROOT / "dashboard" / "mcp_servers" / "telegram_mtproto_mcp.py"
TG_AUTH_HELPER_SCRIPT = SF_ROOT / "dashboard" / "mcp_servers" / "telegram_auth_helper.py"
GMAIL_MCP_SCRIPT = SF_ROOT / "dashboard" / "mcp_servers" / "gmail_mcp.py"
GWS_MCP_SCRIPT = SF_ROOT / "dashboard" / "mcp_servers" / "google_workspace_mcp.py"
MCP_BROKER_BRIDGE_SCRIPT = SF_ROOT / "dashboard" / "mcp_servers" / "mcp_broker_bridge.py"
MCP_BROKER_DEFAULT_PORT = 3459

_TG_AUTH_FLOWS_LOCK = threading.Lock()
_TG_AUTH_FLOWS: dict[str, dict[str, Any]] = {}
_TG_AUTH_FLOW_TTL_SECONDS = 600

_GMAIL_OAUTH_FLOWS_LOCK = threading.Lock()
_GMAIL_OAUTH_FLOWS: dict[str, dict[str, Any]] = {}
_GMAIL_OAUTH_FLOW_TTL_SECONDS = 600

GOOGLE_OAUTH_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_OAUTH_TOKEN_URL = "https://oauth2.googleapis.com/token"
GOOGLE_USERINFO_URL = "https://www.googleapis.com/oauth2/v2/userinfo"
GMAIL_PROFILE_API_URL = "https://gmail.googleapis.com/gmail/v1/users/me/profile"

GMAIL_OAUTH_SCOPES_FULL: list[str] = [
    "https://www.googleapis.com/auth/gmail.modify",
    "https://www.googleapis.com/auth/gmail.compose",
    "https://www.googleapis.com/auth/gmail.send",
    "https://www.googleapis.com/auth/userinfo.email",
    "https://www.googleapis.com/auth/userinfo.profile",
]
GMAIL_OAUTH_SCOPES_READONLY: list[str] = [
    "https://www.googleapis.com/auth/gmail.readonly",
    "https://www.googleapis.com/auth/userinfo.email",
    "https://www.googleapis.com/auth/userinfo.profile",
]
GOOGLE_WORKSPACE_OAUTH_SCOPES_FULL: list[str] = [
    "https://www.googleapis.com/auth/drive",
    "https://www.googleapis.com/auth/documents",
    "https://www.googleapis.com/auth/spreadsheets",
    "https://www.googleapis.com/auth/presentations",
    "https://www.googleapis.com/auth/calendar",
]
GOOGLE_WORKSPACE_OAUTH_SCOPES_READONLY: list[str] = [
    "https://www.googleapis.com/auth/drive.readonly",
    "https://www.googleapis.com/auth/documents.readonly",
    "https://www.googleapis.com/auth/spreadsheets.readonly",
    "https://www.googleapis.com/auth/presentations.readonly",
    "https://www.googleapis.com/auth/calendar.readonly",
]
GOOGLE_ALL_OAUTH_SCOPES_FULL: list[str] = list(dict.fromkeys(GMAIL_OAUTH_SCOPES_FULL + GOOGLE_WORKSPACE_OAUTH_SCOPES_FULL))
GOOGLE_ALL_OAUTH_SCOPES_READONLY: list[str] = list(dict.fromkeys(GMAIL_OAUTH_SCOPES_READONLY + GOOGLE_WORKSPACE_OAUTH_SCOPES_READONLY))


def _resolve_gmail_python() -> str:
    """Resolve a stable Python 3 interpreter for pure-stdlib gmail_mcp.py."""
    for cand in (
        os.environ.get("SF_GMAIL_PYTHON", "").strip(),
        "/opt/homebrew/bin/python3",
        sys.executable,
    ):
        if cand and Path(cand).is_file() and os.access(cand, os.X_OK):
            return cand
    return sys.executable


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
    str(WD_BLACK_SYSTEM / "Environments/rclone"),
    str(HOME_DIR / ".local/bin"),
    str(HOME_DIR / ".gemini/antigravity/bin"),
    str(HOME_DIR / ".gemini/antigravity/plugin_bin/gdrive"),
    str(HOME_DIR / ".gemini/antigravity/plugin_bin/gmail"),
    str(HOME_DIR / ".gemini/antigravity/plugin_bin/gdocs"),
    str(HOME_DIR / ".gemini/antigravity/plugin_bin/gsheets"),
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
        "config_path": str(HOME_DIR / ".gemini/config/mcp_config.json"),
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
        "id": "sf_tool_broker",
        "name": "SoftwareFactory Tool Broker (MCP)",
        "kind": "mcp",
        "category": "plugins",
        "icon_key": "plugin",
        "provider": "SoftwareFactory · Loopback Vault",
        "short_desc": "Local MCP broker (127.0.0.1:3459) giữ secret ngoài Seatbelt cho mọi agent",
        "description": "Chạy trực tiếp trong tiến trình Dashboard/Control Plane (ngoài Seatbelt) tại `http://127.0.0.1:3459/mcp`. Cấp bearer token tạm theo từng phiên (`SF_MCP_BROKER_TOKEN`) để Codex, Antigravity và 9Router gọi Gmail, Google Workspace (Drive/Docs/Sheets/Slides/Calendar), Telegram và Cloudflare status mà không bao giờ đọc được file secret thô.",
        "binaries": ["python3"],
        "mcp_server_key": "sf-tool-broker",
        "mcp_match_names": ["sf-tool-broker", "sf_tool_broker"],
        "plugin_match_names": [],
        "mcp": {
            "transport": "streamable-http",
            "url": f"http://127.0.0.1:{MCP_BROKER_DEFAULT_PORT}/mcp",
            "bearer_token_env_var": "SF_MCP_BROKER_TOKEN",
            "command": "",
            "args": [],
            "headers": {},
        },
        "env_keys": [],
        "auth_paths": [],
        "login_cmd": "",
        "auth_note": "Tự khởi động cùng SoftwareFactory Dashboard. Token theo phiên được `cli_adapters.py` tự cấp và thu hồi khi run kết thúc; không cần lưu secret vào config của agent.",
        "install_cmd": "",
        "probe_cmd": None,
        "capabilities": ["Zero-Secret Agent Access", "Shared Gmail + Workspace", "Seatbelt Single-Port Grant", "Read-Only Run Enforcement"],
        "docs_url": "",
    },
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
            str(HOME_DIR / "Library/Preferences/.wrangler/config/default.toml"),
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
        "env_keys": ["SF_RCLONE_REMOTE", "SF_BACKUP_DIR", "RCLONE_CONFIG", "GDRIVE_CREDENTIALS_PATH"],
        "auth_paths": [
            str(WD_BLACK_SYSTEM / "Environments/rclone/rclone.conf"),
            str(HOME_DIR / ".config/rclone/rclone.conf"),
            str(HOME_DIR / ".gemini/config/plugins/gdrive"),
        ],
        "login_cmd": "RCLONE_CONFIG=/Volumes/WD_BLACK/System/Environments/rclone/rclone.conf rclone config",
        "auth_note": "Để bản thân SoftwareFactory tự có quyền (backup DB mã hoá & agent Codex/9Router): kết nối Google OAuth chung (mức `Full Google`) ở thẻ Gmail/Google rồi bấm Xuất `rclone.conf` sang `WD_BLACK`, hoặc chạy `RCLONE_CONFIG=/Volumes/WD_BLACK/System/Environments/rclone/rclone.conf rclone config`.",
        "install_cmd": "brew install rclone",
        "probe_cmd": ["rclone", "listremotes"],
        "capabilities": ["Search & List Drive", "Upload / Export PDF & MD", "Permissions & Comments", "Encrypted Offsite Backup"],
        "docs_url": "https://rclone.org/drive/",
    },
    {
        "id": "gmail_mcp",
        "name": "Gmail (Multi-Account OAuth)",
        "kind": "mcp",
        "category": "comms",
        "icon_key": "gmail",
        "provider": "Google OAuth2 · Local MCP",
        "short_desc": "Kết nối nhiều tài khoản Gmail qua Google OAuth, tự đọc/tìm/soạn nháp & gửi mail qua MCP",
        "description": "Kết nối không giới hạn tài khoản Gmail trực tiếp bằng Google OAuth2 (PKCE) và cung cấp Local MCP Server cho Antigravity, Codex, Claude Code, Gemini CLI & Cursor — hỗ trợ chuyển tài khoản theo từng lệnh hoặc theo Project, tự làm mới token và bật/tắt quyền gửi mail cho từng tài khoản.",
        "binaries": ["gmail"],
        "mcp_server_key": "gmail-mcp",
        "mcp_match_names": ["gmail-mcp", "sf-gmail", "gmail_mcp"],
        "plugin_match_names": ["gmail"],
        "supports_gmail_oauth": True,
        "mcp": {
            "transport": "stdio",
            "url": "",
            "command": "",  # resolved dynamically via _resolve_gmail_python()
            "args": [str(GMAIL_MCP_SCRIPT)],
            "headers": {},
        },
        "env_keys": [
            "GOOGLE_CLIENT_ID",
            "GOOGLE_CLIENT_SECRET",
        ],
        "auth_paths": [
            str(HOME_DIR / ".gemini/config/plugins/gmail"),
        ],
        "login_cmd": "",
        "auth_note": "Đăng nhập 1-click Google OAuth trong tab Tài khoản (hỗ trợ nhiều Gmail cho Local MCP) hoặc dùng trực tiếp plugin `gmail` đã kết nối trong Antigravity.",
        "install_cmd": "",
        "probe_cmd": None,
        "capabilities": [
            "Multi-Account Google OAuth2",
            "Search & Read Emails / Threads",
            "Auto Send, Reply & Drafts",
            "Per-Account Send / Read-Only Gate",
            "Sync MCP to All AI CLIs",
        ],
        "docs_url": "https://console.cloud.google.com/apis/credentials",
    },
    {
        "id": "google_workspace",
        "name": "Google Workspace",
        "kind": "hybrid",
        "category": "storage",
        "icon_key": "gworkspace",
        "provider": "Google OAuth2 · Local MCP",
        "short_desc": "Google Drive, Docs, Sheets, Slides & Calendar via shared Local OAuth MCP",
        "description": "Bộ công cụ văn phòng Google (Drive, Docs, Sheets, Slides, Calendar) chạy qua Local MCP Server `google_workspace_mcp.py` (dùng chung 1 Google OAuth App & `refresh_token` với thẻ Gmail trong vault `chmod 600` trên WD_BLACK, phục vụ cả Antigravity, Codex, 9Router và script nền qua Tool Broker).",
        "binaries": ["gdocs", "gsheets", "gslides", "gcalendar", "gcal"],
        "mcp_server_key": "google-workspace",
        "mcp_match_names": ["google-workspace", "google_workspace", "gdocs", "gsheets", "gslides", "gcalendar", "gcal"],
        "plugin_match_names": ["gdocs", "gsheets", "gslides", "gcalendar", "gcal"],
        "mcp": {
            "transport": "stdio",
            "url": "",
            "command": "",  # resolved dynamically via _resolve_gmail_python()
            "args": [str(GWS_MCP_SCRIPT)],
            "headers": {},
        },
        "env_keys": ["GOOGLE_APPLICATION_CREDENTIALS", "GOOGLE_ALLOW_WORKSPACE_WRITE"],
        "auth_paths": [
            str(HOME_DIR / ".gemini/config/plugins/gdocs"),
            str(HOME_DIR / ".gemini/config/plugins/gsheets"),
            str(HOME_DIR / ".gemini/config/plugins/gslides"),
            str(HOME_DIR / ".gemini/config/plugins/gcalendar"),
        ],
        "login_cmd": "",
        "auth_note": "Dùng chung 1 Google OAuth App: mở thẻ Gmail (Multi-Account OAuth) → tab Tài khoản → lưu `client_secret_*.json` → đăng nhập với mức `Full Google (Gmail + Drive + Docs + Sheets + Slides + Calendar)`. Hoặc cài plugin riêng trong Antigravity (chỉ dùng được trong Antigravity).",
        "install_cmd": "",
        "probe_cmd": None,
        "capabilities": ["Google Drive List/Export", "Google Docs Read/Edit", "Google Sheets Read/Write", "Google Slides Read/Edit", "Google Calendar Read/Write"],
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
        "mcp_match_names": ["chrome-devtools", "chrome_devtools", "chrome-devtools-shared", "devtools"],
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
        "anti_list": True,
        "short_desc": "[Anti-List] Đã thay bằng Better Auth + PostgreSQL — không tự bật",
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
            "command": "",  # resolved dynamically via _resolve_pyrogram_python()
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
        "login_cmd": "",  # resolved dynamically via _resolve_pyrogram_python()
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
        "env_keys": ["TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID", "TELEGRAM_ADMIN_IDS", "TELEGRAM_ALLOW_WRITE"],
        "auth_paths": [],
        "login_cmd": "",
        "auth_note": "Tạo bot mới tự động qua tab Tài khoản (Telegram Account MTProto / @BotFather) hoặc dán `TELEGRAM_BOT_TOKEN` thủ công.",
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

def _remap_runtime_path(raw: str) -> str:
    s = str(raw or "")
    if HOME_DIR != _INITIAL_HOME_DIR:
        pref = str(_INITIAL_HOME_DIR)
        if s == pref or s.startswith(pref + "/"):
            return str(HOME_DIR) + s[len(pref):]
    if WD_BLACK_SYSTEM != _INITIAL_WD_BLACK_SYSTEM:
        pref_w = str(_INITIAL_WD_BLACK_SYSTEM)
        if s == pref_w or s.startswith(pref_w + "/"):
            return str(WD_BLACK_SYSTEM) + s[len(pref_w):]
    return s


def _build_search_path() -> str:
    existing = os.environ.get("PATH", "")
    parts = [_remap_runtime_path(p) for p in EXTRA_BIN_DIRS if p] + [p for p in existing.split(":") if p]
    seen: set[str] = set()
    out: list[str] = []
    for p in parts:
        if p not in seen:
            seen.add(p)
            out.append(p)
    return ":".join(out)


def _build_probe_env(env_overrides: dict[str, str] | None = None) -> dict[str, str]:
    env = dict(os.environ)
    for _secret_var in ("SF_DASHBOARD_PASSWORD", "SF_DASHBOARD_SESSION_SECRET"):
        env.pop(_secret_var, None)
    env["PATH"] = _build_search_path()
    env["NO_BROWSER"] = "1"
    env.setdefault("WRANGLER_HIDE_BANNER", "true")
    if WD_BLACK_SYSTEM.is_dir():
        env.setdefault("NPM_CONFIG_PREFIX", str(WD_BLACK_SYSTEM / "Environments/npm-global"))
        env.setdefault("NPM_CONFIG_CACHE", str(WD_BLACK_SYSTEM / "Caches/npm_cache"))
        env.setdefault("PLAYWRIGHT_BROWSERS_PATH", str(WD_BLACK_SYSTEM / "Caches/playwright"))
        rclone_wd = WD_BLACK_SYSTEM / "Environments/rclone/rclone.conf"
        if rclone_wd.is_file():
            env.setdefault("RCLONE_CONFIG", str(rclone_wd))
        tmp_dir = WD_BLACK_SYSTEM / "Temp"
        if tmp_dir.is_dir():
            env.setdefault("TMPDIR", str(tmp_dir))
    if env_overrides:
        for k, v in env_overrides.items():
            kc = str(k).strip()
            if kc in ("SF_DASHBOARD_PASSWORD", "SF_DASHBOARD_SESSION_SECRET"):
                continue
            if kc and v is not None and v != MASK_SENTINEL:
                env[kc] = str(v)
    return env


def _mask_text_secrets(text: str) -> str:
    s = str(text or "")
    if not s:
        return s
    s = _URL_CRED_RE.sub(r"\1" + MASK_SENTINEL + r"\3", s)
    s = re.sub(r"/bot[^/\s]+/", "/bot" + MASK_SENTINEL + "/", s)
    s = re.sub(r"\b(?:ya29|1//|GOCSPX-|sfmb_)[A-Za-z0-9._\-]{10,}\b", MASK_SENTINEL, s)
    return s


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
    """Merge incoming key-value map while preserving masked secrets (full or URL-embedded) and allowing explicit clears."""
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
        elif ks in prev and prev[ks] and vs == _mask_map({ks: prev[ks]}).get(ks):
            merged[ks] = prev[ks]
        elif vs:
            merged[ks] = vs
    return merged


def _write_file_0600(path: Path, data: str | bytes) -> None:
    """Create/overwrite file atomically via os.open(..., 0o600) so secrets are never world-readable."""
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        if isinstance(data, bytes):
            with os.fdopen(fd, "wb") as fh:
                fh.write(data)
        else:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(data)
    except Exception:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def _slugify_id(raw: str, prefix: str = "custom") -> str:
    clean = re.sub(r"[^a-zA-Z0-9_-]+", "_", (raw or "").strip().lower()).strip("_-")
    if not clean:
        clean = f"{prefix}_{int(time.time())}"
    if not clean[0].isalnum():
        clean = f"{prefix}_{clean}"
    return clean[:64]


def _load_config_unlocked() -> dict[str, Any]:
    if CONFIG_PATH.is_file():
        try:
            data = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                data.setdefault("version", 1)
                data.setdefault("connectors", {})
                data.setdefault("custom_connectors", {})
                return data
        except (OSError, json.JSONDecodeError):
            pass
    return {"version": 1, "connectors": {}, "custom_connectors": {}}


_CFG_READ_CACHE_LOCK = threading.Lock()
_CFG_READ_CACHE: dict[str, Any] = {"path": "", "mtime_ns": -1, "size": -1, "raw": ""}
_TG_ADMIN_CACHE_LOCK = threading.Lock()
_TG_ADMIN_CACHE: dict[str, Any] = {"ts": 0.0, "cfg_sig": None, "env_sig": None, "ids": []}


def _invalidate_config_read_cache() -> None:
    with _CFG_READ_CACHE_LOCK:
        _CFG_READ_CACHE["raw"] = ""
        _CFG_READ_CACHE["mtime_ns"] = -1
    with _TG_ADMIN_CACHE_LOCK:
        _TG_ADMIN_CACHE["ts"] = 0.0


def _save_config_unlocked(cfg: dict[str, Any]) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    tmp = CONFIG_PATH.with_suffix(f".json.tmp.{os.getpid()}.{threading.get_ident()}")
    _write_file_0600(tmp, json.dumps(cfg, ensure_ascii=False, indent=2) + "\n")
    os.replace(tmp, CONFIG_PATH)
    try:
        os.chmod(CONFIG_PATH, 0o600)
    except OSError:
        pass
    _invalidate_config_read_cache()


def _load_config() -> dict[str, Any]:
    try:
        st = CONFIG_PATH.stat()
    except OSError:
        return {"version": 1, "connectors": {}, "custom_connectors": {}}
    p_str = str(CONFIG_PATH)
    with _CFG_READ_CACHE_LOCK:
        if (
            _CFG_READ_CACHE["raw"]
            and _CFG_READ_CACHE["path"] == p_str
            and _CFG_READ_CACHE["mtime_ns"] == st.st_mtime_ns
            and _CFG_READ_CACHE["size"] == st.st_size
        ):
            return json.loads(_CFG_READ_CACHE["raw"])
    lock_path = CONFIG_PATH.with_suffix(".lock")
    lock_f = None
    try:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        lock_f = open(lock_path, "a+")
        fcntl.flock(lock_f.fileno(), fcntl.LOCK_SH)
        data = _load_config_unlocked()
        try:
            st2 = CONFIG_PATH.stat()
            raw = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
            with _CFG_READ_CACHE_LOCK:
                _CFG_READ_CACHE.update({
                    "path": p_str,
                    "mtime_ns": st2.st_mtime_ns,
                    "size": st2.st_size,
                    "raw": raw,
                })
        except OSError:
            pass
        return data
    except OSError:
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
_AGENT_SYNC_LOCKS_GUARD = threading.Lock()
_AGENT_SYNC_LOCKS: dict[str, threading.Lock] = {}


def _get_agent_sync_lock(target_key: str) -> threading.Lock:
    with _AGENT_SYNC_LOCKS_GUARD:
        lk = _AGENT_SYNC_LOCKS.get(target_key)
        if lk is None:
            lk = threading.Lock()
            _AGENT_SYNC_LOCKS[target_key] = lk
        return lk


def invalidate_connectors_cache() -> None:
    with _CONNECTORS_CACHE_LOCK:
        _CONNECTORS_CACHE.clear()


@contextlib.contextmanager
def _locked_config_tx():
    """Hold thread lock + POSIX flock(LOCK_EX) across load-modify-save of tool-connectors-config.json."""
    saved = False
    with _LOCK:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        lock_path = CONFIG_PATH.with_suffix(".lock")
        with open(lock_path, "a+") as lock_f:
            fcntl.flock(lock_f.fileno(), fcntl.LOCK_EX)
            try:
                cfg = _load_config_unlocked()

                def commit(new_cfg: dict[str, Any] | None = None) -> None:
                    nonlocal saved
                    _save_config_unlocked(cfg if new_cfg is None else new_cfg)
                    saved = True

                yield cfg, commit
            finally:
                try:
                    fcntl.flock(lock_f.fileno(), fcntl.LOCK_UN)
                except OSError:
                    pass
    if saved:
        invalidate_connectors_cache()


def _save_config(cfg: dict[str, Any]) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    lock_path = CONFIG_PATH.with_suffix(".lock")
    with open(lock_path, "a+") as lock_f:
        try:
            fcntl.flock(lock_f.fileno(), fcntl.LOCK_EX)
            _save_config_unlocked(cfg)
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
            "url": _mask_text_secrets(url),
            "command": cmd,
            "args": [_mask_text_secrets(a) for a in args_list],
            "headers": _mask_map(headers_map),
            "env_keys": sorted(str(k) for k in env_map.keys()),
        },
    }


def _discover_host_mcp_servers() -> list[dict[str, Any]]:
    """Read-only discovery of MCP servers across AGY, Codex, Claude, Gemini, Cursor."""
    found: list[dict[str, Any]] = []

    # 1. Antigravity mcp_config.json
    agy_mcp_path = HOME_DIR / ".gemini/config/mcp_config.json"
    agy_data = _safe_read_json(agy_mcp_path)
    if isinstance(agy_data, dict):
        servers = agy_data.get("mcpServers") or agy_data.get("servers") or {}
        if isinstance(servers, dict):
            for name, raw in servers.items():
                entry = _normalize_mcp_entry(str(name), raw, "agy_local", str(agy_mcp_path))
                if entry:
                    found.append(entry)

    # 1b. Antigravity lazy MCP directories (~/.gemini/antigravity-cli/mcp/<server>)
    agy_mcp_dir = HOME_DIR / ".gemini/antigravity-cli/mcp"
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


def _effective_mcp(
    spec: dict[str, Any],
    ccfg: dict[str, Any],
    matched_mcps: list[dict[str, Any]],
    *,
    mask_secrets: bool = True,
) -> dict[str, Any] | None:
    base = spec.get("mcp")
    override = ccfg.get("mcp_override")
    merged: dict[str, Any] | None = None
    if isinstance(base, dict):
        cmd_val = base.get("command", "")
        if spec.get("id") == "telegram_mtproto" and not cmd_val:
            cmd_val = _resolve_pyrogram_python()
        elif spec.get("id") in ("gmail_mcp", "google_workspace") and not cmd_val:
            cmd_val = _resolve_gmail_python()
        merged = {
            "transport": base.get("transport", "stdio"),
            "url": base.get("url", ""),
            "command": cmd_val,
            "args": list(base.get("args") or []),
            "headers": _mask_map(base.get("headers")) if mask_secrets else dict(base.get("headers") or {}),
        }
        if base.get("bearer_token_env_var"):
            merged["bearer_token_env_var"] = str(base["bearer_token_env_var"])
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
            "headers": _mask_map(ccfg.get("headers") or override.get("headers")) if mask_secrets else dict(ccfg.get("headers") or override.get("headers") or {}),
        }
    elif merged is not None and ccfg.get("headers"):
        merged["headers"] = _mask_map(ccfg.get("headers")) if mask_secrets else dict(ccfg.get("headers") or {})

    if merged is not None and mask_secrets:
        merged["url"] = _mask_text_secrets(merged.get("url", ""))
        merged["args"] = [_mask_text_secrets(a) for a in (merged.get("args") or [])]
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
            p = Path(_remap_runtime_path(ap)).expanduser()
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
            "role": str(p.get("role") or ""),
            "admin_user_id": str(p.get("admin_user_id") or pe.get("TELEGRAM_USER_ID") or pe.get("TELEGRAM_ADMIN_IDS") or ""),
            "enabled": bool(p.get("enabled", True)),
            "is_default": is_def,
            "scope": str(p.get("scope") or "global"),
            "projects": list(p.get("projects") or []),
            "notes": str(p.get("notes") or ""),
            "env_overrides": _mask_map(pe),
            "headers": _mask_map(ph),
            "has_session_string": bool(pe.get("TELEGRAM_SESSION_STRING")),
            "has_session_file": bool(pe.get("TELEGRAM_SESSION_FILE")),
            "has_refresh_token": bool(pe.get("GMAIL_REFRESH_TOKEN") and pe.get("GMAIL_REFRESH_TOKEN") != MASK_SENTINEL),
            "allow_write": str(pe.get("TELEGRAM_ALLOW_WRITE") or "").strip().lower() in ("1", "true", "yes", "on"),
            "allow_send": str(pe.get("GMAIL_ALLOW_SEND") or pe.get("GMAIL_ALLOW_WRITE") or "").strip().lower() in ("1", "true", "yes", "on"),
            "allow_workspace_write": str(pe.get("GOOGLE_ALLOW_WORKSPACE_WRITE") or "").strip().lower() in ("1", "true", "yes", "on"),
            "scopes": str(pe.get("GMAIL_SCOPES") or ""),
            "workspace_capabilities": _summarize_google_scopes(str(pe.get("GMAIL_SCOPES") or "")) if cid == "gmail_mcp" else {},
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
    elif spec.get("anti_list") or all_host_disabled:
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
        if cid == "telegram_mtproto":
            has_user_acct = any(p.get("enabled") and p.get("account_type") == "user" for p in profiles_out)
            if not has_user_acct:
                hint_bits.append("Bot session · cần User OTP để tạo bot")
            else:
                has_write_user = any(
                    p.get("enabled") and p.get("account_type") == "user" and p.get("allow_write")
                    for p in profiles_out
                )
                hint_bits.append("@BotFather ready" if has_write_user else "Read-Only")
        elif cid == "gmail_mcp":
            has_local = any(p.get("enabled") and p.get("has_refresh_token") for p in profiles_out)
            has_agy = any(p.get("enabled") and p.get("account_type") == "agy_plugin" for p in profiles_out)
            has_send_acct = any(p.get("enabled") and p.get("allow_send") for p in profiles_out)
            if has_local:
                hint_bits.append("Local MCP · Send ON" if has_send_acct else "Local MCP · Read-Only")
            elif has_agy:
                hint_bits.append("AGY OAuth Ready")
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

    login_cmd = spec.get("login_cmd") or ""
    if cid == "telegram_mtproto" and not login_cmd:
        login_cmd = f"{_resolve_pyrogram_python()} {SF_ROOT / 'scripts/telegram-mtproto-login.py'}"

    sanitized_last_test = last_test
    if isinstance(last_test, dict):
        sanitized_last_test = dict(last_test)
        if isinstance(last_test.get("checks"), list):
            sanitized_last_test["checks"] = [
                {
                    **ch,
                    "message": _mask_text_secrets(ch.get("message", "")),
                    "hint": _mask_text_secrets(ch.get("hint", "")),
                }
                if isinstance(ch, dict)
                else ch
                for ch in last_test["checks"]
            ]

    oauth_client_id = (
        str(env_overrides.get("GOOGLE_CLIENT_ID") or "").strip()
        or str(env_overrides.get("GOOGLE_OAUTH_CLIENT_ID") or "").strip()
        or str(os.environ.get("GOOGLE_CLIENT_ID") or "").strip()
        or str(os.environ.get("GOOGLE_OAUTH_CLIENT_ID") or "").strip()
    )
    oauth_client_secret = (
        str(env_overrides.get("GOOGLE_CLIENT_SECRET") or "").strip()
        or str(env_overrides.get("GOOGLE_OAUTH_CLIENT_SECRET") or "").strip()
        or str(os.environ.get("GOOGLE_CLIENT_SECRET") or "").strip()
        or str(os.environ.get("GOOGLE_OAUTH_CLIENT_SECRET") or "").strip()
    )
    oauth_app_configured = bool(
        oauth_client_id
        and oauth_client_id != MASK_SENTINEL
        and oauth_client_secret
        and oauth_client_secret != MASK_SENTINEL
    )

    return {
        "id": cid,
        "name": spec.get("name") or cid,
        "kind": kind,
        "category": spec.get("category") or "custom",
        "icon_key": spec.get("icon_key") or ("mcp" if kind == "mcp" else "plugin" if kind == "plugin" else "tool"),
        "provider": spec.get("provider") or (discovered_source or "Custom"),
        "short_desc": _mask_text_secrets(spec.get("short_desc") or spec.get("description") or ""),
        "description": _mask_text_secrets(spec.get("description") or spec.get("short_desc") or ""),
        "is_custom": is_custom,
        "is_discovered": is_discovered,
        "anti_list": bool(spec.get("anti_list", False)),
        "discovered_source": discovered_source,
        "supports_telegram_otp": bool(spec.get("supports_telegram_otp", False)),
        "supports_gmail_oauth": bool(spec.get("supports_gmail_oauth", False)),
        "oauth_app_configured": oauth_app_configured if spec.get("supports_gmail_oauth") else False,
        "oauth_client_id_preview": (
            (oauth_client_id[:16] + "…" + oauth_client_id[-24:])
            if (spec.get("supports_gmail_oauth") and len(oauth_client_id) > 44)
            else (oauth_client_id if spec.get("supports_gmail_oauth") else "")
        ),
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
        "login_cmd": login_cmd,
        "auth_note": spec.get("auth_note") or "",
        "install_cmd": spec.get("install_cmd") or "",
        "docs_url": spec.get("docs_url") or "",
        "capabilities": list(spec.get("capabilities") or []),
        "plugin_skills": plugin_skills,
        "mcp_tools": mcp_tools,
        "agent_bindings": agent_bindings,
        "profiles": profiles_out,
        "default_profile_id": default_profile_id,
        "profile_count": len(profiles_out),
        "last_test": sanitized_last_test,
        "config": {
            "enabled": enabled,
            "binary_override": bin_override,
            "env_overrides": _mask_map(env_overrides),
            "headers": _mask_map(ccfg.get("headers")),
            "scope": str(ccfg.get("scope") or "global"),
            "projects": list(ccfg.get("projects") or []),
            "bound_adapters": list(ccfg["bound_adapters"]) if "bound_adapters" in ccfg and isinstance(ccfg.get("bound_adapters"), list) else [a["id"] for a in TARGET_AGENTS],
            "notes": str(ccfg.get("notes") or ""),
        },
        "snippets": generate_all_snippets(
            server_key=spec.get("mcp_server_key") or _slugify_id(cid),
            mcp=mcp_cfg,
            env_keys=[] if cid in ("telegram_mtproto", "gmail_mcp", "google_workspace", "sf_tool_broker") else list(spec.get("env_keys") or []),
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

def _resolve_raw_mcp(cid: str, cfg: dict[str, Any], item: dict[str, Any]) -> dict[str, Any] | None:
    """Resolve unmasked MCP config (for internal probing or syncing to agent configs)."""
    ccfg = (cfg.get("connectors") or {}).get(cid) or {}
    spec = CATALOG_MAP.get(cid) or (cfg.get("custom_connectors") or {}).get(cid)
    if isinstance(spec, dict):
        raw = _effective_mcp(spec, ccfg, [], mask_secrets=False)
        if raw:
            return raw
    return item.get("mcp")


def save_connector_config(body: dict[str, Any]) -> dict[str, Any]:
    cid = str(body.get("connector_id") or body.get("id") or "").strip()
    if not cid:
        return {"ok": False, "error": "connector_id is required"}

    with _locked_config_tx() as (cfg, commit):
        connectors_cfg = cfg.setdefault("connectors", {})
        cur = dict(connectors_cfg.get(cid) or {})

        if "enabled" in body:
            cur["enabled"] = bool(body["enabled"])
        if "binary_override" in body:
            bo = str(body.get("binary_override") or "").strip()
            if bo:
                ok_cmd, err_cmd = validate_stdio_command(bo, [])
                if not ok_cmd:
                    return {"ok": False, "error": f"Invalid binary_override: {err_cmd}"}
            cur["binary_override"] = bo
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
            prev_mo = cur.get("mcp_override") if isinstance(cur.get("mcp_override"), dict) else {}
            prev_url = str(prev_mo.get("url") or "").strip()
            url = str(mo.get("url") or "").strip()
            if prev_url and url == _mask_text_secrets(prev_url):
                url = prev_url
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
            prev_args = [str(a) for a in (prev_mo.get("args") or [])]
            if prev_args and len(args) == len(prev_args):
                args = [
                    pa if a == _mask_text_secrets(pa) else a
                    for a, pa in zip(args, prev_args)
                ]
            transport = str(mo.get("transport") or ("streamable-http" if url else "stdio")).strip()
            if transport not in ("stdio", "streamable-http", "sse"):
                transport = "streamable-http" if url else "stdio"
            if url or cmd:
                if cmd:
                    ok_cmd, err_cmd = validate_stdio_command(cmd, args)
                    if not ok_cmd:
                        return {"ok": False, "error": f"Disallowed MCP command: {err_cmd}"}
                cur["mcp_override"] = {
                    "transport": transport,
                    "url": url,
                    "command": cmd,
                    "args": args,
                }
            else:
                cur.pop("mcp_override", None)

        connectors_cfg[cid] = cur
        commit(cfg)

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
            if cmd:
                ok_cmd, err_cmd = validate_stdio_command(cmd, args)
                if not ok_cmd:
                    return {"ok": False, "error": f"Disallowed MCP command: {err_cmd}"}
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

    with _locked_config_tx() as (cfg, commit):
        cfg.setdefault("custom_connectors", {})[cid] = spec
        ccfg = dict(cfg.setdefault("connectors", {}).get(cid) or {})
        ccfg["enabled"] = bool(body.get("enabled", True))
        if env_overrides_in:
            ccfg["env_overrides"] = _merge_secret_map(ccfg.get("env_overrides"), env_overrides_in)
        if headers_in:
            ccfg["headers"] = _merge_secret_map(ccfg.get("headers"), headers_in)
        cfg["connectors"][cid] = ccfg
        commit(cfg)

    return {"ok": True, "connector_id": cid, "connector": _find_connector(cid)}


def delete_custom_connector(connector_id: str) -> dict[str, Any]:
    cid = str(connector_id or "").strip()
    if not cid:
        return {"ok": False, "error": "connector_id is required"}
    with _locked_config_tx() as (cfg, commit):
        customs = cfg.get("custom_connectors") or {}
        if cid not in customs:
            return {"ok": False, "error": f"Custom connector not found: {cid}"}
        customs.pop(cid, None)
        (cfg.get("connectors") or {}).pop(cid, None)
        commit(cfg)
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
            "short_desc": _mask_text_secrets(url or f"{cmd} {' '.join(str(a) for a in (entry.get('args') or []))}".strip()),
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
        checks.append({
            "code": code,
            "level": level,
            "message": _mask_text_secrets(message),
            "hint": _mask_text_secrets(hint),
        })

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
    elif cid == "gmail_mcp":
        raw_profiles = [p for p in (ccfg.get("profiles") or []) if isinstance(p, dict) and p.get("enabled", True)]
        agy_profiles = [p for p in raw_profiles if str(p.get("account_type") or "") == "agy_plugin"]
        local_profiles = [p for p in raw_profiles if str(p.get("account_type") or "") != "agy_plugin"]
        if item.get("oauth_app_configured"):
            add_check("gmail_oauth_app", "info", f"Google OAuth App đã cấu hình ({item.get('oauth_client_id_preview') or 'ready'})")
        elif agy_profiles:
            add_check(
                "gmail_oauth_app_optional",
                "info",
                "Antigravity Gmail đang hoạt động · Chưa cấu hình Google OAuth App cục bộ (chỉ cần khi muốn thêm Gmail khác hoặc dùng Local MCP trên Codex/Claude).",
                "Mở tab Tài khoản để lưu client_secret_*.json nếu muốn dùng nhiều Gmail qua Local MCP.",
            )
        else:
            add_check(
                "gmail_oauth_app_missing",
                "warn",
                "Chưa cấu hình Google OAuth Client ID & Secret cho Gmail MCP",
                "Nhập Client ID / Client Secret (hoặc dán file client_secret_*.json) trong tab Tài khoản.",
            )
        if not raw_profiles:
            add_check(
                "gmail_no_accounts",
                "warn",
                "Chưa có tài khoản Gmail nào trong danh sách",
                "Bấm 'Kết nối tài khoản Gmail (Google OAuth)' trong tab Tài khoản để thêm 1 hoặc nhiều tài khoản.",
            )
        else:
            for p in raw_profiles[:6]:
                pid_g = str(p.get("id") or "")
                if str(p.get("account_type") or "") == "agy_plugin":
                    em_g = str(p.get("identity") or p.get("label") or pid_g)
                    has_plug = (HOME_DIR / ".gemini/config/plugins/gmail").exists()
                    add_check(
                        f"gmail_acct_{_slugify_id(pid_g)}",
                        "info" if has_plug else "warn",
                        f"Antigravity Gmail: {em_g} (OAuth do Antigravity quản lý)" if has_plug else f"Không thấy plugin gmail trên máy cho {em_g}",
                        "Hoạt động trực tiếp trong Antigravity. Bấm 'Nâng sang Local OAuth' để chia sẻ cho Codex/Claude MCP." if has_plug else "",
                    )
                elif live_probe:
                    st_g, msg_g, hint_g, _ = _probe_gmail_profile(profile_id=pid_g)
                    add_check(
                        f"gmail_acct_{_slugify_id(pid_g)}",
                        "info" if st_g == "pass" else ("warn" if st_g == "warn" else "error"),
                        msg_g,
                        hint_g,
                    )
                else:
                    add_check(
                        f"gmail_acct_{_slugify_id(pid_g)}",
                        "info",
                        f"Gmail account `{p.get('identity') or p.get('label') or pid_g}` đã cấu hình Local OAuth token",
                    )
    elif cid == "sf_tool_broker":
        broker_port = MCP_BROKER_DEFAULT_PORT
        try:
            broker_port = int(os.environ.get("SF_MCP_BROKER_PORT") or MCP_BROKER_DEFAULT_PORT)
        except ValueError:
            broker_port = MCP_BROKER_DEFAULT_PORT
        if MCP_BROKER_BRIDGE_SCRIPT.is_file():
            add_check("broker_bridge", "info", f"Stdio bridge sẵn sàng: {MCP_BROKER_BRIDGE_SCRIPT.name}")
        else:
            add_check("broker_bridge_missing", "error", "Không tìm thấy mcp_broker_bridge.py")
        if live_probe:
            health_url = f"http://127.0.0.1:{broker_port}/health"
            try:
                opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
                req = urllib.request.Request(health_url, headers={"Accept": "application/json"}, method="GET")
                with opener.open(req, timeout=2.5) as resp:
                    hdata = json.loads(resp.read(8192).decode("utf-8", errors="replace"))
                if hdata.get("ok"):
                    add_check(
                        "broker_live",
                        "info",
                        f"Loopback MCP Broker đang chạy tại http://127.0.0.1:{broker_port}/mcp (active tokens: {int(hdata.get('active_tokens') or 0)})",
                    )
                else:
                    add_check("broker_unhealthy", "warn", f"Broker trả trạng thái không hợp lệ tại {health_url}")
            except Exception as exc:
                add_check(
                    "broker_offline",
                    "warn",
                    f"Loopback MCP Broker chưa lắng nghe tại http://127.0.0.1:{broker_port} ({_mask_text_secrets(str(exc)[:120])})",
                    "Reload Dashboard (`bash scripts/safe-reload-dashboard.sh`) để khởi động MCP Broker.",
                )
        else:
            add_check("broker_url", "info", f"Broker endpoint: http://127.0.0.1:{broker_port}/mcp")
    elif cid == "google_workspace":
        gm_profs = _get_local_google_oauth_profiles(cfg)
        ws_profs = [p for p in gm_profs if any(p["capabilities"][k] != "none" for k in ("drive", "docs", "sheets", "slides", "calendar"))]
        if GWS_MCP_SCRIPT.is_file():
            add_check("gws_mcp_script", "info", f"Local MCP script sẵn sàng: {GWS_MCP_SCRIPT.name}")
        else:
            add_check("gws_mcp_missing", "error", "Không tìm thấy google_workspace_mcp.py")
        sa_path = str(raw_env.get("GOOGLE_APPLICATION_CREDENTIALS") or os.environ.get("GOOGLE_APPLICATION_CREDENTIALS") or "").strip()
        has_valid_sa = bool(sa_path and sa_path != MASK_SENTINEL and Path(sa_path).expanduser().is_file())
        if sa_path and sa_path != MASK_SENTINEL:
            if has_valid_sa:
                add_check("gws_sa_file", "info", f"Service Account JSON tồn tại: {Path(sa_path).name}")
            else:
                add_check("gws_sa_missing", "warn", f"GOOGLE_APPLICATION_CREDENTIALS trỏ tới file không tồn tại: {sa_path}")
        if ws_profs:
            for wp in ws_profs[:4]:
                caps_txt = ", ".join(f"{k}:{v}" for k, v in wp["capabilities"].items() if v != "none")
                add_check(
                    f"gws_oauth_{_slugify_id(wp['profile_id'])}",
                    "info",
                    f"Local Google OAuth: {wp['email']} ({caps_txt} · write={'ON' if wp['allow_workspace_write'] else 'OFF'})",
                )
            if live_probe and GWS_MCP_SCRIPT.is_file():
                py_bin = _resolve_gmail_python()
                gws_env = {**env, "SF_TOOL_CONNECTORS_CONFIG": str(CONFIG_PATH)}
                rc_w, out_w, err_w = _run_quick_cmd([py_bin, str(GWS_MCP_SCRIPT), "--whoami"], env=gws_env, timeout=8.0)
                if rc_w == 0 and out_w.strip():
                    try:
                        wj = json.loads(out_w.splitlines()[-1])
                        if wj.get("ok"):
                            cli_probe_passed = True
                            add_check("gws_whoami_ok", "info", f"Live Google Workspace verified: {wj.get('email') or 'ok'} via {wj.get('verified_via') or 'oauth'}")
                        else:
                            add_check("gws_whoami_warn", "warn", f"Google Workspace probe chưa đạt: {wj.get('error') or 'unknown'}")
                    except Exception:
                        add_check("gws_whoami_warn", "warn", f"Google Workspace probe trả dữ liệu không đọc được: {out_w[:120]}")
                else:
                    add_check("gws_whoami_warn", "warn", f"Google Workspace probe thất bại: {(out_w or err_w).strip()[:160]}")
        elif not has_valid_sa:
            add_check(
                "gws_no_factory_oauth",
                "warn",
                "Bản thân SoftwareFactory chưa có Google Workspace OAuth token (plugin Antigravity chỉ chạy trong Antigravity).",
                "Mở thẻ Gmail (Multi-Account OAuth) → tab Tài khoản → lưu Google OAuth App → đăng nhập với mức `Full Google` (Gmail + Drive + Docs + Sheets + Slides + Calendar).",
            )
    elif cid == "google_drive":
        rclone_bin = shutil.which("rclone", path=env.get("PATH", "")) or ""
        gdrive_bin = shutil.which("gdrive", path=env.get("PATH", "")) or ""
        if gdrive_bin:
            add_check("binary_gdrive", "info", f"Antigravity CLI: {gdrive_bin} (chỉ chạy OAuth bên trong Antigravity)")
        rclone_ready = False
        if rclone_bin:
            rver = _detect_binary_version(rclone_bin, env)
            add_check("binary_rclone", "info", f"CLI rclone: {rclone_bin}" + (f" (v{rver})" if rver else ""))
            rc_lr, out_lr, err_lr = _run_quick_cmd([rclone_bin, "listremotes"], env=env, timeout=6.0)
            remotes = [ln.strip() for ln in (out_lr or "").splitlines() if ln.strip().endswith(":")]
            if rc_lr == 0 and remotes:
                add_check("rclone_remotes", "info", f"rclone remotes ({env.get('RCLONE_CONFIG') or 'default'}): {', '.join(remotes[:6])}")
                if live_probe:
                    target_rem = str(raw_env.get("SF_RCLONE_REMOTE") or os.environ.get("SF_RCLONE_REMOTE") or remotes[0]).split(":")[0] + ":"
                    rc_ls, _out_ls, err_ls = _run_quick_cmd([rclone_bin, "lsd", target_rem, "--max-depth", "1"], env=env, timeout=8.0)
                    if rc_ls == 0:
                        rclone_ready = True
                        cli_probe_passed = True
                        add_check("rclone_live_ok", "info", f"Live rclone probe OK (`rclone lsd {target_rem}`)")
                    else:
                        add_check("rclone_live_warn", "warn", f"rclone chưa xác thực được remote `{target_rem}`: {(err_ls or _out_ls).strip()[:160]}", item.get("login_cmd") or "")
                else:
                    rclone_ready = True
            else:
                add_check(
                    "rclone_no_remote",
                    "warn",
                    "rclone đã cài nhưng chưa có remote nào (thiếu `/Volumes/WD_BLACK/System/Environments/rclone/rclone.conf`).",
                    "Kết nối Google OAuth (mức `Full Google`) rồi bấm 'Xuất rclone.conf' hoặc chạy `RCLONE_CONFIG=/Volumes/WD_BLACK/System/Environments/rclone/rclone.conf rclone config`.",
                )
        else:
            add_check("rclone_missing", "warn", "Chưa cài CLI `rclone` (cần cho backup DB mã hoá & xác minh Google Drive từ host).", "source /Volumes/WD_BLACK/System/Scripts/wd_black_env.sh && brew install rclone")
        drive_profs = [p for p in _get_local_google_oauth_profiles(cfg) if p["capabilities"]["drive"] != "none"]
        if drive_profs:
            add_check("gdrive_local_oauth", "info", "Local Google OAuth Drive scope sẵn sàng: " + ", ".join(f"{p['email']} ({p['capabilities']['drive']})" for p in drive_profs[:4]))
        elif not rclone_ready:
            add_check(
                "gdrive_no_factory_auth",
                "warn",
                "Bản thân SoftwareFactory chưa có quyền Google Drive độc lập (chỉ thấy plugin Antigravity).",
                "Kết nối Google OAuth chung (mức `Full Google`) ở thẻ Gmail hoặc cấu hình remote `rclone` trên `WD_BLACK`.",
            )
    elif item["binary_path"]:
        ver = _detect_binary_version(item["binary_path"], env)
        add_check("binary_ok", "info", f"Binary: {item['binary_path']}" + (f" (v{ver})" if ver else ""))
        probe_cmd = spec.get("probe_cmd") if spec else None
        if live_probe and probe_cmd:
            resolved_probe_bin = shutil.which(probe_cmd[0], path=env.get("PATH", ""))
            if resolved_probe_bin:
                code, out, err = _run_quick_cmd([resolved_probe_bin, *probe_cmd[1:]], env=env, timeout=6.0)
                combined_probe = (out or "") + "\n" + (err or "")
                first_line = combined_probe.splitlines()[0].strip()[:140] if combined_probe.strip() else ""
                not_auth_wrangler = cid == "cloudflare" and "not authenticated" in combined_probe.lower()
                if code == 0 and not not_auth_wrangler:
                    cli_probe_passed = True
                    # For multi-line auth outputs (like gh auth status / wrangler whoami), include account line if present
                    summary_line = first_line or "OK"
                    for ln in combined_probe.splitlines():
                        if "Logged in to" in ln or "You are logged in" in ln:
                            summary_line = ln.strip().lstrip("✓👋").strip()[:140]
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
    elif cid == "cloudflare":
        add_check(
            "cf_cli_missing",
            "warn",
            "Chưa tìm thấy CLI Cloudflare (`wrangler` / `cf`) trên PATH — không thể xác minh quyền thực tế.",
            item.get("install_cmd") or "source /Volumes/WD_BLACK/System/Scripts/wd_black_env.sh && npm install -g wrangler",
        )

    if cid == "cloudflare":
        cf_tok = str(raw_env.get("CLOUDFLARE_API_TOKEN") or raw_env.get("CF_API_TOKEN") or os.environ.get("CLOUDFLARE_API_TOKEN") or "").strip()
        if cf_tok and cf_tok != MASK_SENTINEL:
            cf_scope = str(ccfg.get("scope") or "global")
            cf_projs = ccfg.get("projects") or []
            if cf_scope != "projects" or not cf_projs:
                add_check(
                    "cf_scope_warn",
                    "warn",
                    "CLOUDFLARE_API_TOKEN đang để scope `global` — SoftwareFactory sẽ KHÔNG inject vào CLI agent (fail-closed).",
                    "Mở tab Cấu hình → đổi Phạm vi sang `Riêng theo Project` (vd: feedcontrolbot, tg-bots, system-sync) và chọn `bound_adapters`.",
                )
            if live_probe and not cli_probe_passed:
                try:
                    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
                    req = urllib.request.Request(
                        "https://api.cloudflare.com/client/v4/user/tokens/verify",
                        headers={"Authorization": f"Bearer {cf_tok}", "Accept": "application/json"},
                        method="GET",
                    )
                    with opener.open(req, timeout=8.0) as resp:
                        vdata = json.loads(resp.read(16_384).decode("utf-8", errors="replace"))
                    if vdata.get("success"):
                        cli_probe_passed = True
                        st_tok = str(((vdata.get("result") or {}).get("status")) or "active")
                        add_check("cf_token_verify_ok", "info", f"Cloudflare API Token verified (status: {st_tok})")
                    else:
                        add_check("cf_token_verify_warn", "warn", "Cloudflare API Token verify trả `success=false`")
                except Exception as exc:
                    add_check("cf_token_verify_warn", "warn", f"Cloudflare API Token verify thất bại: {_mask_text_secrets(str(exc)[:140])}")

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
    elif item["env_keys"] and not bound_agents and not env_is_optional and (item["installed"] or item["enabled"]):
        add_check(
            "env_optional",
            "warn",
            f"Chưa cấu hình env key ({', '.join(item['env_keys'])})",
            item.get("auth_note") or item.get("login_cmd") or "Nhập API key trong tab Cấu hình nếu server yêu cầu.",
        )

    # 4. MCP check (stdio or remote HTTP/SSE)
    mcp = None if cid in ("sf_tool_broker", "google_workspace") else _resolve_raw_mcp(cid, cfg, item)
    if mcp:
        url = str(mcp.get("url") or "").strip()
        cmd = str(mcp.get("command") or "").strip()
        args = list(mcp.get("args") or [])
        if url:
            if live_probe:
                st, msg, hint = _probe_http_mcp(url, raw_headers)
                # Remote OAuth MCPs already bound to an AI CLI (AGY/Codex/Claude) or backed by an authenticated CLI
                # naturally return HTTP 401 to unauthenticated raw probes because the host CLI manages OAuth tokens.
                if st == "warn" and cid == "cloudflare" and not cli_probe_passed:
                    add_check(
                        "mcp_http_unverified",
                        "warn",
                        f"Remote MCP endpoint reachable ({url}, yêu cầu OAuth/401) — nhưng chưa có `wrangler whoami` hoặc CLOUDFLARE_API_TOKEN hợp lệ cho bản thân SoftwareFactory.",
                        "Chạy `wrangler login` hoặc lưu Scoped `CLOUDFLARE_API_TOKEN` + đặt `scope=projects` ở tab Cấu hình.",
                    )
                elif st == "warn" and (bound_agents or (cli_probe_passed and bool(item["auth_files_found"]))):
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

    with _locked_config_tx() as (cfg_mut, commit):
        ccfg_mut = dict((cfg_mut.get("connectors") or {}).get(cid) or {})
        ccfg_mut["last_test"] = result
        cfg_mut.setdefault("connectors", {})[cid] = ccfg_mut
        commit(cfg_mut)

    return {"ok": True, "connector_id": cid, "result": result, "connector": _find_connector(cid)}


# ── Safe Sync to AI Agent Configs (AGY / Codex / Claude / Gemini / Cursor) ─

def _toml_bracket_delta(line: str) -> int:
    """Count net `[` - `]` outside quoted strings and `#` comments for TOML array tracking."""
    delta = 0
    in_double = False
    in_single = False
    escaped = False
    for ch in line:
        if escaped:
            escaped = False
            continue
        if in_double:
            if ch == "\\":
                escaped = True
            elif ch == '"':
                in_double = False
            continue
        if in_single:
            if ch == "'":
                in_single = False
            continue
        if ch == "#":
            break
        if ch == '"':
            in_double = True
        elif ch == "'":
            in_single = True
        elif ch == "[":
            delta += 1
        elif ch == "]":
            delta -= 1
    return delta


def _upsert_codex_toml_mcp(toml_text: str, server_key: str, entry: dict[str, Any] | None) -> str:
    """Safely add, replace, or remove `[mcp_servers.<server_key>]` in Codex config.toml."""
    safe_key = re.sub(r"[^a-zA-Z0-9_-]", "_", server_key).strip("_") or "custom"
    header_pat = re.compile(
        rf'^\s*\[mcp_servers\.{re.escape(safe_key)}(?:\.[A-Za-z0-9_.\-"\']+)?\]\s*(?:#.*)?$'
    )
    any_table_pat = re.compile(r'^\s*\[(?:\[)?\s*[A-Za-z0-9_.\-"\']+\s*(?:\])?\]\s*(?:#.*)?$')

    lines = toml_text.splitlines()
    kept: list[str] = []
    skipping = False
    array_depth = 0
    for line in lines:
        if array_depth == 0 and header_pat.match(line):
            skipping = True
            continue
        if skipping:
            if array_depth == 0 and any_table_pat.match(line):
                skipping = False
            else:
                array_depth = max(0, array_depth + _toml_bracket_delta(line))
                continue
        if not skipping:
            kept.append(line)

    # Trim trailing empty lines cleanly
    while kept and not kept[-1].strip():
        kept.pop()

    if entry is not None:
        block = ["", f"[mcp_servers.{safe_key}]"]
        if entry.get("url"):
            block.append(f'url = {json.dumps(entry["url"])}')
            if entry.get("bearer_token_env_var"):
                block.append(f'bearer_token_env_var = {json.dumps(str(entry["bearer_token_env_var"]))}')
        elif entry.get("command"):
            block.append(f'command = {json.dumps(entry["command"])}')
            args = entry.get("args") or []
            if args:
                block.append("args = [" + ", ".join(json.dumps(str(a)) for a in args) + "]")
        env_map = entry.get("env") or {}
        if env_map:
            block.append(f"[mcp_servers.{safe_key}.env]")
            for k, v in env_map.items():
                ks = str(k)
                k_toml = ks if re.fullmatch(r"[A-Za-z0-9_-]+", ks) else json.dumps(ks)
                block.append(f"{k_toml} = {json.dumps(str(v))}")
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

    with _LOCK:
        cfg = _load_config()
        ccfg = (cfg.get("connectors") or {}).get(cid) or {}
    mcp = _resolve_raw_mcp(cid, cfg, item)
    if action == "add" and not mcp:
        return {"ok": False, "error": f"Connector '{item['name']}' does not define an MCP server"}

    raw_env = ccfg.get("env_overrides") if isinstance(ccfg.get("env_overrides"), dict) else {}
    raw_headers = ccfg.get("headers") if isinstance(ccfg.get("headers"), dict) else {}

    agent_spec = TARGET_AGENT_MAP[target_agent]
    target_path = Path(agent_spec["config_path"])
    if target_agent == "agy_local" and target_path.is_symlink():
        # Atomic replacement of the link would silently move config onto the internal SSD.
        resolved = target_path.resolve()
        if resolved != WD_BLACK_SYSTEM / "Environments/antigravity/mcp_config.json":
            return {"ok": False, "error": "Unexpected Antigravity MCP config symlink target"}
        target_path = resolved
    server_key = item.get("mcp_server_key") or _slugify_id(cid)

    entry: dict[str, Any] | None = None
    if action == "add" and cid == "sf_tool_broker":
        broker_port = MCP_BROKER_DEFAULT_PORT
        try:
            broker_port = int(os.environ.get("SF_MCP_BROKER_PORT") or MCP_BROKER_DEFAULT_PORT)
        except ValueError:
            broker_port = MCP_BROKER_DEFAULT_PORT
        if agent_spec["format"] == "toml_codex":
            entry = {
                "url": f"http://127.0.0.1:{broker_port}/mcp",
                "bearer_token_env_var": "SF_MCP_BROKER_TOKEN",
            }
        else:
            entry = {
                "command": _resolve_gmail_python(),
                "args": [str(MCP_BROKER_BRIDGE_SCRIPT)],
            }
    elif action == "add" and mcp:
        entry = {}
        if mcp.get("url"):
            entry["url"] = mcp["url"]
            if mcp.get("bearer_token_env_var"):
                entry["bearer_token_env_var"] = str(mcp["bearer_token_env_var"])
            if agent_spec["format"] == "json_mcpServers":
                entry["type"] = "sse" if mcp.get("transport") == "sse" else "http"
                clean_h = {k: v for k, v in raw_headers.items() if k and v and v != MASK_SENTINEL}
                if clean_h:
                    entry["headers"] = clean_h
        elif mcp.get("command"):
            entry["command"] = mcp["command"]
            entry["args"] = list(mcp.get("args") or [])
            # telegram_mtproto, gmail_mcp & google_workspace read credentials directly from SoftwareFactory's chmod-600 vault on WD_BLACK
            if cid not in ("telegram_mtproto", "gmail_mcp", "google_workspace"):
                clean_e = {k: v for k, v in raw_env.items() if k and v and v != MASK_SENTINEL}
                if clean_e:
                    entry["env"] = clean_e
            else:
                entry["env"] = {"SF_ROOT": str(SF_ROOT)}

    target_lock = _get_agent_sync_lock(str(target_path))
    tmp_suffix = f".sf-tmp.{os.getpid()}.{threading.get_ident()}"
    try:
        with target_lock:
            target_path.parent.mkdir(parents=True, exist_ok=True)
            # Backup existing config before modifying (created directly with 0o600 mode)
            if target_path.is_file():
                bak_path = target_path.with_name(target_path.name + ".sf-bak")
                _write_file_0600(bak_path, target_path.read_bytes())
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
                tmp = target_path.with_name(target_path.name + tmp_suffix)
                _write_file_0600(tmp, json.dumps(cur_data, ensure_ascii=False, indent=2) + "\n")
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
                tmp = target_path.with_name(target_path.name + tmp_suffix)
                _write_file_0600(tmp, new_text)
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

    with _locked_config_tx() as (cfg, commit):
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
            "role": str(body.get("role") if "role" in body else (existing.get("role") or "")),
            "identity": str(body.get("identity") if "identity" in body else (existing.get("identity") or "")),
            "admin_user_id": str(body.get("admin_user_id") if "admin_user_id" in body else (existing.get("admin_user_id") or "")),
            "enabled": bool(body.get("enabled", existing.get("enabled", True))),
            "scope": scope,
            "projects": projects,
            "notes": str(body.get("notes") if "notes" in body else (existing.get("notes") or ""))[:600],
            "env_overrides": new_env,
            "headers": new_headers,
            "last_test": body.get("last_test") if isinstance(body.get("last_test"), dict) else existing.get("last_test"),
        }
        if "bot_id" in body or existing.get("bot_id"):
            updated_prof["bot_id"] = body.get("bot_id", existing.get("bot_id"))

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
        commit(cfg)

    return {"ok": True, "connector_id": cid, "profile_id": pid, "connector": _find_connector(cid)}


def delete_connector_profile(connector_id: str, profile_id: str) -> dict[str, Any]:
    cid = str(connector_id or "").strip()
    pid = str(profile_id or "").strip()
    if not cid or not pid:
        return {"ok": False, "error": "connector_id and profile_id are required"}

    with _locked_config_tx() as (cfg, commit):
        ccfg = dict((cfg.get("connectors") or {}).get(cid) or {})
        profiles = [p for p in (ccfg.get("profiles") or []) if isinstance(p, dict)]
        kept = [p for p in profiles if p.get("id") != pid]
        if len(kept) == len(profiles):
            return {"ok": False, "error": f"Profile not found: {pid}"}
        ccfg["profiles"] = kept
        if ccfg.get("default_profile_id") == pid:
            ccfg["default_profile_id"] = kept[0]["id"] if kept else ""
        cfg.setdefault("connectors", {})[cid] = ccfg
        commit(cfg)

    return {"ok": True, "connector_id": cid, "deleted_profile_id": pid, "connector": _find_connector(cid)}


def set_default_profile(connector_id: str, profile_id: str) -> dict[str, Any]:
    cid = str(connector_id or "").strip()
    pid = str(profile_id or "").strip()
    if not cid or not pid:
        return {"ok": False, "error": "connector_id and profile_id are required"}

    with _locked_config_tx() as (cfg, commit):
        ccfg = dict((cfg.get("connectors") or {}).get(cid) or {})
        profiles = [p for p in (ccfg.get("profiles") or []) if isinstance(p, dict)]
        if not any(p.get("id") == pid for p in profiles):
            return {"ok": False, "error": f"Profile not found: {pid}"}
        ccfg["default_profile_id"] = pid
        cfg.setdefault("connectors", {})[cid] = ccfg
        commit(cfg)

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
    elif cid == "gmail_mcp":
        if str(prof.get("account_type") or "") == "agy_plugin" and not (
            pe.get("GMAIL_REFRESH_TOKEN") and pe.get("GMAIL_REFRESH_TOKEN") != MASK_SENTINEL
        ):
            has_plug = (HOME_DIR / ".gemini/config/plugins/gmail").exists()
            em = str(prof.get("identity") or pe.get("GMAIL_EMAIL") or prof.get("label") or pid)
            if has_plug:
                st, msg, hint = (
                    "pass",
                    f"Antigravity Gmail Connected: {em} (quản lý bởi Antigravity Plugins)",
                    "Hoạt động ngay trong Antigravity Agent. Muốn dùng qua Local MCP (Codex / Claude Code), cấu hình OAuth App rồi bấm '↻ Nâng sang Local OAuth'.",
                )
            else:
                st, msg, hint = (
                    "warn",
                    f"Không tìm thấy plugin Antigravity `gmail` trên máy cho {em}",
                    "Cài lại plugin Gmail trong Antigravity hoặc kết nối bằng Google OAuth2 ở phía trên.",
                )
        else:
            st, msg, hint, meta = _probe_gmail_profile(profile_id=pid)
    elif cid == "google_drive" and str(prof.get("account_type") or "") == "agy_plugin":
        has_plug = (HOME_DIR / ".gemini/config/plugins/gdrive").exists()
        em = str(prof.get("identity") or prof.get("label") or pid)
        if has_plug:
            st, msg, hint = (
                "pass",
                f"Antigravity Google Drive Connected: {em} (quản lý bởi Antigravity Plugins)",
                "Hoạt động ngay trong Antigravity Agent (`gdrive` CLI).",
            )
        else:
            st, msg, hint = ("warn", f"Không tìm thấy plugin `gdrive` trên máy cho {em}", "Kiểm tra lại plugin Google Drive trong Antigravity.")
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
        "message": _mask_text_secrets(msg),
        "hint": _mask_text_secrets(hint),
    }

    with _locked_config_tx() as (cfg2, commit):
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
                "checks": [{
                    "code": "profile_test",
                    "level": "info" if st == "pass" else ("warn" if st == "warn" else "error"),
                    "message": result["message"],
                    "hint": result["hint"],
                }],
            }
        cfg2.setdefault("connectors", {})[cid] = ccfg2
        commit(cfg2)

    return {"ok": True, "connector_id": cid, "profile_id": pid, "result": result, "connector": _find_connector(cid)}


# ── In-Dashboard Telegram MTProto User Account OTP / 2FA Login Flow ──────

def _sweep_stale_tg_auth_dirs(tmp_base: Path, *, max_age_seconds: float = 1800.0) -> None:
    """Delete stale `tgauth_*` temp directories older than 30 min that are not active."""
    if not tmp_base.is_dir():
        return
    with _TG_AUTH_FLOWS_LOCK:
        active_dirs = {str(f.get("workdir") or "") for f in _TG_AUTH_FLOWS.values()}
    now_wall = time.time()
    try:
        for child in tmp_base.iterdir():
            if not child.is_dir() or not child.name.startswith("tgauth_"):
                continue
            if str(child) in active_dirs:
                continue
            try:
                if (now_wall - child.stat().st_mtime) > max_age_seconds:
                    shutil.rmtree(child, ignore_errors=True)
            except OSError:
                pass
    except OSError:
        pass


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
    raw_profile_id = str(body.get("profile_id") or "").strip()
    label = str(body.get("label") or "").strip()
    allow_write_pref = body.get("allow_write")
    create_new = bool(body.get("create_new")) or raw_profile_id == "__new_user__" or (not raw_profile_id and bool(label))
    profile_id = "" if raw_profile_id == "__new_user__" else raw_profile_id
    if not phone or not re.match(r"^\+?\d{7,16}$", phone.replace(" ", "").replace("-", "")):
        return {"ok": False, "error": "Vui lòng nhập số điện thoại quốc tế hợp lệ (vd: +84901234567)."}
    phone_clean = phone.replace(" ", "").replace("-", "")
    if not phone_clean.startswith("+"):
        phone_clean = "+" + phone_clean

    # Resolve API_ID + API_HASH from body OR target profile OR any existing telegram_mtproto profile
    api_id = str(body.get("api_id") or "").strip()
    api_hash = str(body.get("api_hash") or "").strip()
    existing_ids: set[str] = set()
    with _LOCK:
        cfg = _load_config()
        mt = (cfg.get("connectors") or {}).get("telegram_mtproto") or {}
        profs = [p for p in (mt.get("profiles") or []) if isinstance(p, dict)]
        existing_ids = {str(p.get("id") or "") for p in profs if p.get("id")}
        target = next((p for p in profs if p.get("id") == profile_id), None) if (profile_id and not create_new) else None
        cred_source = target
        if not cred_source and profs:
            def_id = mt.get("default_profile_id")
            cred_source = next((p for p in profs if p.get("id") == def_id), profs[0])
        for src_p in ([cred_source] if cred_source else []) + profs:
            pe = (src_p or {}).get("env_overrides") or {}
            if not api_id:
                api_id = str(pe.get("TELEGRAM_API_ID") or "").strip()
            if not api_hash or api_hash == MASK_SENTINEL:
                api_hash = str(pe.get("TELEGRAM_API_HASH") or "").strip()
            if api_id and api_hash and api_hash != MASK_SENTINEL:
                break
        if not api_id:
            api_id = str((mt.get("env_overrides") or {}).get("TELEGRAM_API_ID") or "").strip()
        if not api_hash or api_hash == MASK_SENTINEL:
            api_hash = str((mt.get("env_overrides") or {}).get("TELEGRAM_API_HASH") or "").strip()

    if not api_id or not api_hash:
        return {"ok": False, "error": "Thiếu TELEGRAM_API_ID hoặc TELEGRAM_API_HASH. Hãy cấu hình trước hoặc nhập kèm."}

    if not WD_BLACK_SYSTEM.is_dir():
        return {
            "ok": False,
            "error": f"WD_BLACK chưa được mount ({WD_BLACK_SYSTEM} không tồn tại). Từ chối lưu phiên đăng nhập tạm lên SSD nội bộ.",
        }
    tmp_base = WD_BLACK_SYSTEM / "Temp" / "sf-tg-auth"
    tmp_base.mkdir(parents=True, exist_ok=True)
    _sweep_stale_tg_auth_dirs(tmp_base)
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

    # Choose destination profile ID without clobbering existing bot profiles when create_new=True
    if create_new:
        base_pid = _slugify_id(label or "admin_user", prefix="tg_user")
        resolved_pid = base_pid
        suffix_idx = 2
        while resolved_pid in existing_ids:
            resolved_pid = f"{base_pid}_{suffix_idx}"
            suffix_idx += 1
        resolved_label = label or "Telegram Admin User"
    elif target is not None:
        resolved_pid = str(target.get("id") or profile_id)
        resolved_label = label or str(target.get("label") or "Telegram User Account")
    else:
        resolved_pid = profile_id or _slugify_id(label or "admin_user", prefix="tg_user")
        resolved_label = label or "Telegram Admin User"

    with _TG_AUTH_FLOWS_LOCK:
        _prune_expired_tg_flows_locked()
        _TG_AUTH_FLOWS[flow_id] = {
            "flow_id": flow_id,
            "lock": threading.Lock(),
            "created_mono": time.monotonic(),
            "workdir": workdir,
            "api_id": api_id,
            "api_hash": api_hash,
            "phone_number": phone_clean,
            "phone_code_hash": res["phone_code_hash"],
            "profile_id": resolved_pid,
            "label": resolved_label,
            "allow_write": bool(allow_write_pref) if allow_write_pref is not None else None,
            "needs_2fa": False,
        }

    return {
        "ok": True,
        "auth_flow_id": flow_id,
        "profile_id": resolved_pid,
        "code_type": res.get("code_type") or "APP",
        "message": f"Đã gửi mã OTP tới ứng dụng Telegram của số {phone_clean[:4]}••••{phone_clean[-3:]}.",
    }


def verify_telegram_mtproto_auth(body: dict[str, Any]) -> dict[str, Any]:
    """Step 2: Verify OTP (+ optional 2FA password), export session_string, save into WD_BLACK profile."""
    flow_id = str(body.get("auth_flow_id") or "").strip()
    code = str(body.get("code") or "").strip()
    password = str(body.get("password") or "")
    allow_write_override = body.get("allow_write")
    if not flow_id:
        return {"ok": False, "error": "auth_flow_id is required"}

    with _TG_AUTH_FLOWS_LOCK:
        _prune_expired_tg_flows_locked()
        flow = _TG_AUTH_FLOWS.get(flow_id)
        if not flow:
            return {"ok": False, "error": "Phiên đăng nhập OTP đã hết hạn. Vui lòng bấm Gửi OTP lại."}
        flow_lock = flow.get("lock")
        if not isinstance(flow_lock, threading.Lock):
            flow_lock = threading.Lock()
            flow["lock"] = flow_lock

    with flow_lock:
        with _TG_AUTH_FLOWS_LOCK:
            _prune_expired_tg_flows_locked()
            flow_cur = _TG_AUTH_FLOWS.get(flow_id)
            if not flow_cur:
                return {"ok": False, "error": "Phiên đăng nhập OTP đã hết hạn hoặc đã hoàn tất."}
            flow_copy = {k: v for k, v in flow_cur.items() if k != "lock"}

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
            return {
                "ok": False,
                "code_expired": bool(res.get("code_expired")),
                "error": res.get("error") or "Xác thực OTP thất bại.",
            }

        # Success! Clean up temp auth workdir immediately
        with _TG_AUTH_FLOWS_LOCK:
            popped = _TG_AUTH_FLOWS.pop(flow_id, None)
            if popped and popped.get("workdir"):
                shutil.rmtree(popped["workdir"], ignore_errors=True)

    user = res.get("user") or {}
    uname = user.get("username") or ""
    fname = user.get("first_name") or ""
    uid_str = str(user.get("id") or "").strip()
    identity = f"@{uname}" if uname else f"{fname or 'User'} ({uid_str})"
    pid = flow_copy["profile_id"]

    # Preserve existing profile env keys while upgrading cleanly to User Account session_string
    with _LOCK:
        cfg = _load_config()
        mt = (cfg.get("connectors") or {}).get("telegram_mtproto") or {}
        existing = next((p for p in (mt.get("profiles") or []) if isinstance(p, dict) and p.get("id") == pid), {})
    existing_env = dict(existing.get("env_overrides") or {})
    existing_env.pop("TELEGRAM_SESSION_FILE", None)  # avoid stale bot session file shadowing user session_string
    existing_env["TELEGRAM_API_ID"] = flow_copy["api_id"]
    existing_env["TELEGRAM_API_HASH"] = flow_copy["api_hash"]
    existing_env["TELEGRAM_SESSION_STRING"] = res["session_string"]
    if uid_str:
        existing_env["TELEGRAM_USER_ID"] = uid_str

    eff_allow_write = allow_write_override if allow_write_override is not None else flow_copy.get("allow_write")
    if eff_allow_write is not None:
        existing_env["TELEGRAM_ALLOW_WRITE"] = "true" if bool(eff_allow_write) else "false"
    elif "TELEGRAM_ALLOW_WRITE" not in existing_env:
        existing_env["TELEGRAM_ALLOW_WRITE"] = "false"

    write_on = str(existing_env.get("TELEGRAM_ALLOW_WRITE") or "").strip().lower() in ("1", "true", "yes", "on")
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    last_test_pass = {
        "status": "pass",
        "tested_at": now_str,
        "duration_ms": 0,
        "message": f"MTProto Connected (User Account): {identity} (id={uid_str}) · @BotFather ready",
        "hint": "Có thể tự tạo nhiều bot qua @BotFather, đọc/tìm kiếm group & channel." + (
            " (Write/BotFather ENABLED)" if write_on else " (Đang ở chế độ Read-Only)"
        ),
    }

    saved = save_connector_profile({
        "connector_id": "telegram_mtproto",
        "profile_id": pid,
        "label": flow_copy["label"] if flow_copy["label"] not in ("", "Telegram User Account", "Telegram Admin User") else identity,
        "account_type": "user",
        "identity": identity,
        "admin_user_id": uid_str,
        "enabled": True,
        "set_default": True,
        "env_overrides": existing_env,
        "last_test": last_test_pass,
        "notes": f"User Account MTProto ({identity}, id={uid_str}) — @BotFather ready",
    })
    return {
        "ok": True,
        "user": user,
        "identity": identity,
        "admin_user_id": uid_str,
        "allow_write": write_on,
        "profile_id": pid,
        "connector": saved.get("connector"),
    }


# ── SoftwareFactory Telegram Agent Defaults & Bot Provisioning ───────────

FACTORY_AGENT_DEFAULT_NAME = "SoftwareFactory Agent"
FACTORY_AGENT_DEFAULT_USERNAME = "sf_factory_agent_bot"
FACTORY_AGENT_DEFAULT_DESCRIPTION = (
    "Trợ lý điều hành SoftwareFactory trên Telegram — nhận thông báo hệ thống (health, findings, approvals, alerts) "
    "và giao nhiệm vụ trực tiếp cho Control Plane & AI Agents."
)
FACTORY_AGENT_DEFAULT_ABOUT = "SoftwareFactory Control Plane Agent — Notifications & Task Dispatch (Admin Only)"
FACTORY_AGENT_DEFAULT_COMMANDS: list[dict[str, str]] = [
    {"command": "start", "description": "Mở bảng điều khiển nhanh SoftwareFactory"},
    {"command": "status", "description": "Trạng thái Control Plane, RAM, WD_BLACK & active runs"},
    {"command": "projects", "description": "Danh sách dự án & chọn project đang làm việc"},
    {"command": "health", "description": "Kiểm tra health & quality gates G0-G4"},
    {"command": "runs", "description": "Xem các tác vụ & agent runs đang chạy / gần đây"},
    {"command": "findings", "description": "Xem danh sách findings đang mở"},
    {"command": "approvals", "description": "Xem & duyệt các bản sửa đang chờ approval"},
    {"command": "maintain", "description": "Chạy chu kỳ observe & maintenance ngay"},
    {"command": "task", "description": "Giao nhiệm vụ cho AI Agent (vd: /task kiểm tra lỗi...)"},
    {"command": "review", "description": "Chạy Agent Review cho 1 feature (/review <proj> <feat>)"},
    {"command": "fix", "description": "Giao Agent Fix cho 1 feature (/fix <proj> <feat> <mô tả>)"},
    {"command": "use", "description": "Đổi project mặc định khi chat (/use <project>)"},
    {"command": "cancel", "description": "Huỷ một job hoặc run đang chạy (/cancel <id>)"},
    {"command": "help", "description": "Hướng dẫn sử dụng tất cả lệnh"},
]


def _parse_admin_id_list(raw: Any) -> list[str]:
    if isinstance(raw, list):
        vals = [str(x).strip() for x in raw]
    else:
        vals = re.split(r"[\s,;]+", str(raw or "").strip())
    out: list[str] = []
    for v in vals:
        if v and re.fullmatch(r"-?\d{5,20}", v) and v not in out:
            out.append(v)
    return out


def resolve_factory_admin_tg_ids(*, _cfg: dict[str, Any] | None = None) -> list[str]:
    """Discover the configured SoftwareFactory admin Telegram User ID(s) across config and project envs."""
    env_sig = (
        os.environ.get("SF_TELEGRAM_ADMIN_IDS", ""),
        os.environ.get("SF_TELEGRAM_CHAT_ID", ""),
    )
    try:
        cst = CONFIG_PATH.stat()
        cfg_sig = (str(CONFIG_PATH), cst.st_mtime_ns, cst.st_size)
    except OSError:
        cfg_sig = (str(CONFIG_PATH), -1, -1)
    now = time.monotonic()
    with _TG_ADMIN_CACHE_LOCK:
        if (
            (now - _TG_ADMIN_CACHE["ts"]) < 30.0
            and _TG_ADMIN_CACHE["cfg_sig"] == cfg_sig
            and _TG_ADMIN_CACHE["env_sig"] == env_sig
        ):
            return list(_TG_ADMIN_CACHE["ids"])

    ids: list[str] = []

    def _add(val: Any) -> None:
        for item in _parse_admin_id_list(val):
            # Prefer positive Telegram user IDs for admin identity
            if not item.startswith("-") and item not in ids:
                ids.append(item)

    _add(env_sig[0])
    _add(env_sig[1])

    if _cfg is not None:
        cfg = _cfg
    else:
        with _LOCK:
            cfg = _load_config()
    connectors = cfg.get("connectors") or {}

    # 1. Factory agent bot profile (if configured)
    tb = connectors.get("telegram_bot") or {}
    for p in (tb.get("profiles") or []):
        if not isinstance(p, dict):
            continue
        if p.get("role") == "factory_agent" or p.get("id") == "softwarefactory_agent" or "factory" in (p.get("projects") or []):
            pe = p.get("env_overrides") or {}
            _add(p.get("admin_user_id"))
            _add(pe.get("TELEGRAM_ADMIN_IDS"))
            _add(pe.get("TELEGRAM_CHAT_ID"))

    # 2. Authenticated Telegram User Account MTProto profile
    mt = connectors.get("telegram_mtproto") or {}
    for p in (mt.get("profiles") or []):
        if not isinstance(p, dict):
            continue
        if p.get("account_type") == "user":
            pe = p.get("env_overrides") or {}
            _add(p.get("admin_user_id"))
            _add(pe.get("TELEGRAM_USER_ID"))

    # 3. Subproject .env / .dev.vars auto-scraping removed (P1.5 High #11):
    # Admin Telegram IDs MUST come strictly from explicit SF_TELEGRAM_ADMIN_IDS / SF_TELEGRAM_CHAT_ID
    # or the chmod-0600 central SoftwareFactory config (never from untrusted subproject workspaces).

    with _TG_ADMIN_CACHE_LOCK:
        _TG_ADMIN_CACHE.update({"ts": time.monotonic(), "cfg_sig": cfg_sig, "env_sig": env_sig, "ids": list(ids)})
    return ids


def resolve_factory_telegram_agent_config() -> dict[str, Any]:
    """Resolve runtime credentials & metadata for the dedicated SoftwareFactory Telegram Agent bot.
    Never hijacks project-specific bots like feedcontrolbot."""
    env_tok = str(os.environ.get("SF_TELEGRAM_BOT_TOKEN") or "").strip()
    env_chat = str(os.environ.get("SF_TELEGRAM_CHAT_ID") or "").strip()
    env_admins = _parse_admin_id_list(os.environ.get("SF_TELEGRAM_ADMIN_IDS") or env_chat)

    with _LOCK:
        cfg = _load_config()
    tb = (cfg.get("connectors") or {}).get("telegram_bot") or {}
    profiles = [p for p in (tb.get("profiles") or []) if isinstance(p, dict)]

    # Look strictly for dedicated factory agent bot profile
    chosen = None
    for p in profiles:
        if not p.get("enabled", True):
            continue
        if p.get("role") == "factory_agent" or p.get("id") in ("softwarefactory_agent", "sf_agent", "factory_agent"):
            chosen = p
            break
    if chosen is None:
        for p in profiles:
            if not p.get("enabled", True):
                continue
            projs = [str(x).lower() for x in (p.get("projects") or [])]
            if "factory" in projs or "softwarefactory" in projs:
                chosen = p
                break

    discovered_admins = resolve_factory_admin_tg_ids(_cfg=cfg)

    if chosen is not None:
        pe = chosen.get("env_overrides") or {}
        tok = str(pe.get("TELEGRAM_BOT_TOKEN") or "").strip()
        if tok == MASK_SENTINEL:
            tok = ""
        admins = _parse_admin_id_list(pe.get("TELEGRAM_ADMIN_IDS") or chosen.get("admin_user_id") or pe.get("TELEGRAM_CHAT_ID"))
        for aid in discovered_admins:
            if aid not in admins:
                admins.append(aid)
        chat_id = str(pe.get("TELEGRAM_CHAT_ID") or (admins[0] if admins else "")).strip()
        allow_write = str(pe.get("TELEGRAM_ALLOW_WRITE") or "true").strip().lower() in ("1", "true", "yes", "on")
        return {
            "configured": bool(tok and (admins or chat_id)),
            "source": "tool_connectors_profile",
            "profile_id": str(chosen.get("id") or ""),
            "label": str(chosen.get("label") or FACTORY_AGENT_DEFAULT_NAME),
            "username": str(chosen.get("identity") or ""),
            "bot_token": tok,
            "chat_id": chat_id,
            "admin_ids": admins or ([chat_id] if chat_id and not chat_id.startswith("-") else []),
            "allow_write": allow_write,
            "enabled": bool(chosen.get("enabled", True)) and bool(tb.get("enabled", True)),
        }

    admins = list(env_admins)
    for aid in discovered_admins:
        if aid not in admins:
            admins.append(aid)
    chat_id = env_chat or (admins[0] if admins else "")
    return {
        "configured": bool(env_tok and (admins or chat_id)),
        "source": "env" if env_tok else "unconfigured",
        "profile_id": "",
        "label": FACTORY_AGENT_DEFAULT_NAME,
        "username": "",
        "bot_token": env_tok,
        "chat_id": chat_id,
        "admin_ids": admins,
        "allow_write": True,
        "enabled": bool(env_tok),
    }


def get_telegram_auto_create_preflight() -> dict[str, Any]:
    """Check whether automated @BotFather creation is ready right now and report exact blockers."""
    with _LOCK:
        cfg = _load_config()
    mt = (cfg.get("connectors") or {}).get("telegram_mtproto") or {}
    profs = [p for p in (mt.get("profiles") or []) if isinstance(p, dict)]

    py_bin = _resolve_pyrogram_python()
    has_pyro = bool(list(Path(py_bin).parent.parent.glob("lib/python*/site-packages/pyrogram")))
    user_profs = [p for p in profs if p.get("enabled", True) and p.get("account_type") == "user"]
    writable_user_profs = [
        p for p in user_profs
        if str((p.get("env_overrides") or {}).get("TELEGRAM_ALLOW_WRITE") or "").strip().lower() in ("1", "true", "yes", "on")
    ]
    bot_profs = [p for p in profs if p.get("account_type") == "bot_mtproto"]
    admin_ids = resolve_factory_admin_tg_ids()
    agent_cfg = resolve_factory_telegram_agent_config()

    blockers: list[str] = []
    if not has_pyro:
        blockers.append("Chưa tìm thấy Pyrogram trong Python venv trên WD_BLACK.")
    if not user_profs:
        if bot_profs:
            ident = bot_profs[0].get("identity") or bot_profs[0].get("id")
            blockers.append(
                f"Session MTProto hiện tại ({ident}) là Bot session (is_bot=true), không thể nhắn @BotFather. "
                "Cần đăng nhập 1 lần bằng Telegram User Account (SĐT + OTP)."
            )
        else:
            blockers.append("Chưa có Telegram User Account (MTProto) nào được đăng nhập OTP.")
    elif not writable_user_profs:
        blockers.append("User Account MTProto đang ở chế độ Read-Only (TELEGRAM_ALLOW_WRITE=false).")

    return {
        "ok": True,
        "ready_for_botfather": len(blockers) == 0,
        "pyrogram_ready": has_pyro,
        "pyrogram_python": py_bin,
        "user_account_profiles": [
            {
                "id": p.get("id", ""),
                "label": p.get("label", ""),
                "identity": p.get("identity", ""),
                "allow_write": str((p.get("env_overrides") or {}).get("TELEGRAM_ALLOW_WRITE") or "").strip().lower() in ("1", "true", "yes", "on"),
            }
            for p in user_profs
        ],
        "has_only_bot_session": bool(bot_profs and not user_profs),
        "detected_admin_ids": admin_ids,
        "factory_agent_configured": bool(agent_cfg.get("configured")),
        "factory_agent_username": str(agent_cfg.get("username") or ""),
        "factory_agent_profile_id": str(agent_cfg.get("profile_id") or ""),
        "blockers": blockers,
    }


def create_telegram_bot_via_botfather(body: dict[str, Any]) -> dict[str, Any]:
    """Auto-create a Telegram bot via @BotFather using the authenticated MTProto User Account."""
    bootstrap_factory = bool(body.get("bootstrap_factory_agent", False))
    name = str(body.get("name") or (FACTORY_AGENT_DEFAULT_NAME if bootstrap_factory else "")).strip()
    username = str(body.get("username") or (FACTORY_AGENT_DEFAULT_USERNAME if bootstrap_factory else "")).strip().lstrip("@")
    profile_id = str(body.get("profile_id") or "").strip()

    if not name or not username:
        return {"ok": False, "error": "Cần cung cấp `name` và `username` (kết thúc bằng `bot`)."}

    preflight = get_telegram_auto_create_preflight()
    if not preflight["ready_for_botfather"]:
        return {
            "ok": False,
            "error": preflight["blockers"][0],
            "blockers": preflight["blockers"],
            "preflight": preflight,
        }

    # Pick writable user MTProto profile if caller didn't specify one
    if not profile_id:
        writable = [p for p in preflight["user_account_profiles"] if p.get("allow_write")]
        if writable:
            profile_id = str(writable[0]["id"])

    admin_ids = resolve_factory_admin_tg_ids()
    admin_chat_id = str(body.get("admin_chat_id") or (admin_ids[0] if admin_ids else "")).strip()

    payload: dict[str, Any] = {
        "profile_id": profile_id,
        "name": name,
        "username": username,
        "fallback_usernames": body.get("fallback_usernames") if isinstance(body.get("fallback_usernames"), list) else (
            ["softwarefactory_agent_bot", "sf_control_agent_bot", "paduc_sf_agent_bot"] if bootstrap_factory else []
        ),
        "auto_suffix": bool(body.get("auto_suffix", True)),
        "save_to_registry": bool(body.get("save_to_registry", True)),
        "project": str(body.get("project") or ("factory" if bootstrap_factory else "")).strip(),
        "role": str(body.get("role") or ("factory_agent" if bootstrap_factory else "")).strip(),
        "bot_profile_id": str(body.get("bot_profile_id") or ("softwarefactory_agent" if bootstrap_factory else "")).strip(),
        "description": str(body.get("description") or (FACTORY_AGENT_DEFAULT_DESCRIPTION if bootstrap_factory else "")).strip(),
        "short_description": str(body.get("short_description") or (FACTORY_AGENT_DEFAULT_ABOUT if bootstrap_factory else "")).strip(),
        "commands": body.get("commands") if "commands" in body else (FACTORY_AGENT_DEFAULT_COMMANDS if bootstrap_factory else None),
        "admin_chat_id": admin_chat_id,
        "allow_write": bool(body.get("allow_write", True if bootstrap_factory else False)),
        "start_bot_dm": bool(body.get("start_bot_dm", True)),
        "set_default": bool(body.get("set_default", False)),
    }

    py_bin = _resolve_pyrogram_python()
    if not TG_MCP_SCRIPT.is_file():
        return {"ok": False, "error": f"Không tìm thấy script MCP: {TG_MCP_SCRIPT}"}

    try:
        proc = subprocess.run(
            [py_bin, str(TG_MCP_SCRIPT), "--create-bot"],
            input=json.dumps(payload, ensure_ascii=False),
            capture_output=True,
            text=True,
            timeout=65.0,
            env=_build_probe_env({"SF_ROOT": str(SF_ROOT)}),
        )
        out = (proc.stdout or "").strip()
        res = json.loads(out.splitlines()[-1]) if out else {"ok": False, "error": (proc.stderr or f"exit {proc.returncode}").strip()[:300]}
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": "Quá thời gian chờ @BotFather phản hồi (65s). Thử lại sau vài giây."}
    except Exception as exc:
        return {"ok": False, "error": _mask_text_secrets(str(exc))}

    invalidate_connectors_cache()
    if res.get("ok"):
        res["connector"] = _find_connector("telegram_bot")
    return res


def register_factory_telegram_bot_by_token(body: dict[str, Any]) -> dict[str, Any]:
    """Configure an existing @BotFather token as the SoftwareFactory Telegram Agent bot (no MTProto OTP needed)."""
    token = str(body.get("bot_token") or body.get("TELEGRAM_BOT_TOKEN") or "").strip()
    if not token or ":" not in token:
        return {"ok": False, "error": "TELEGRAM_BOT_TOKEN không hợp lệ (định dạng: 123456789:ABC...)."}

    st, msg, hint, meta = _probe_telegram_bot_token(token, label=FACTORY_AGENT_DEFAULT_NAME)
    if st != "pass":
        return {"ok": False, "error": msg, "hint": hint}

    admin_ids = _parse_admin_id_list(body.get("admin_ids") or body.get("admin_chat_id")) or resolve_factory_admin_tg_ids()
    if not admin_ids:
        return {"ok": False, "error": "Chưa xác định được Telegram Admin User ID. Hãy truyền `admin_chat_id`."}
    primary_admin = admin_ids[0]

    # Configure bot metadata via Bot API directly
    def _call_bot_api(method: str, payload: dict[str, Any]) -> dict[str, Any]:
        req = urllib.request.Request(
            f"https://api.telegram.org/bot{token}/{method}",
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=8.0) as resp:
                return json.loads(resp.read(32768).decode("utf-8", errors="replace"))
        except Exception as exc:
            return {"ok": False, "description": _mask_text_secrets(str(exc))}

    api_setup = {
        "description": _call_bot_api("setMyDescription", {"description": FACTORY_AGENT_DEFAULT_DESCRIPTION}),
        "short_description": _call_bot_api("setMyShortDescription", {"short_description": FACTORY_AGENT_DEFAULT_ABOUT}),
        "commands": _call_bot_api("setMyCommands", {"commands": FACTORY_AGENT_DEFAULT_COMMANDS}),
    }

    identity = str(meta.get("identity") or "")
    label = str(body.get("label") or FACTORY_AGENT_DEFAULT_NAME).strip()
    saved = save_connector_profile({
        "connector_id": "telegram_bot",
        "profile_id": str(body.get("profile_id") or "softwarefactory_agent").strip(),
        "label": label,
        "account_type": "bot",
        "role": "factory_agent",
        "identity": identity,
        "bot_id": meta.get("bot_id"),
        "admin_user_id": primary_admin,
        "enabled": True,
        "scope": "global",
        "projects": ["factory"],
        "set_default": bool(body.get("set_default", False)),
        "env_overrides": {
            "TELEGRAM_BOT_TOKEN": token,
            "TELEGRAM_CHAT_ID": primary_admin,
            "TELEGRAM_ADMIN_IDS": ",".join(admin_ids),
            "TELEGRAM_ALLOW_WRITE": "true",
        },
        "last_test": {
            "status": "pass",
            "tested_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "duration_ms": 0,
            "message": msg,
            "hint": f"SoftwareFactory Agent sẵn sàng · Admin ID: {', '.join(admin_ids)}",
        },
        "notes": f"SoftwareFactory Telegram Agent · Admin IDs: {', '.join(admin_ids)}",
    })
    return {
        "ok": bool(saved.get("ok")),
        "profile_id": saved.get("profile_id"),
        "bot_username": identity,
        "admin_ids": admin_ids,
        "bot_api_setup": {k: {"ok": bool(v.get("ok"))} for k, v in api_setup.items()},
        "connector": saved.get("connector"),
    }


# ── Multi-Account Gmail OAuth2 Flow & Probes ─────────────────────────────

def _probe_gmail_profile(*, profile_id: str = "") -> tuple[str, str, str, dict[str, Any]]:
    """Run gmail_mcp.py --whoami to verify live OAuth token + Gmail API profile access."""
    py_bin = _resolve_gmail_python()
    if not GMAIL_MCP_SCRIPT.is_file():
        return "fail", f"Không tìm thấy Gmail MCP server script: {GMAIL_MCP_SCRIPT}", "", {}
    env = _build_probe_env({
        "SF_ROOT": str(SF_ROOT),
        "SF_TOOL_CONNECTORS_CONFIG": str(CONFIG_PATH),
    })
    cmd = [py_bin, str(GMAIL_MCP_SCRIPT), "--whoami"]
    if profile_id:
        cmd.append(profile_id)
    code, out, err = _run_quick_cmd(cmd, env=env, timeout=15.0)
    raw = (out or err).strip()
    try:
        data = json.loads(out.splitlines()[-1]) if out.strip() else {}
    except Exception:
        data = {}
    if code == 0 and data.get("ok"):
        email_addr = str(data.get("email") or "").strip()
        msg_cnt = data.get("messages_total")
        allow_send = bool(data.get("allow_send"))
        cnt_bit = f" · {msg_cnt:,} emails" if isinstance(msg_cnt, int) else ""
        mode_bit = "Send/Reply ON" if allow_send else "Read-Only"
        msg = f"Gmail Connected: {email_addr}{cnt_bit} ({mode_bit})"
        hint = (
            "Sẵn sàng tự đọc, tìm kiếm, soạn nháp, trả lời & gửi mail qua MCP."
            if allow_send
            else "Đang ở chế độ chỉ đọc + soạn nháp. Bật 'Cho phép gửi mail' trên thẻ tài khoản nếu muốn agent tự gửi/trả lời."
        )
        return "pass", msg, hint, {"identity": email_addr, "account_type": "gmail_oauth"}

    err_msg = _mask_text_secrets(str(data.get("error") or raw[:240] or f"exit {code}"))
    low = err_msg.lower()
    if "chưa có tài khoản" in low or "thiếu google_oauth" in low or "thiếu gmail_refresh_token" in low:
        return "warn", err_msg, "Mở tab Tài khoản để cấu hình Google OAuth App và bấm Đăng nhập Google OAuth.", {}
    return "fail", f"Gmail probe lỗi: {err_msg}", "Kiểm tra OAuth Client Secret / bấm 'OAuth lại' nếu token đã bị thu hồi.", {}


def _resolve_gmail_oauth_client(cfg: dict[str, Any]) -> tuple[str, str]:
    ccfg = (cfg.get("connectors") or {}).get("gmail_mcp") or {}
    env_map = ccfg.get("env_overrides") if isinstance(ccfg.get("env_overrides"), dict) else {}
    client_id = (
        str(env_map.get("GOOGLE_CLIENT_ID") or "").strip()
        or str(env_map.get("GOOGLE_OAUTH_CLIENT_ID") or "").strip()
        or str(os.environ.get("GOOGLE_CLIENT_ID") or "").strip()
        or str(os.environ.get("GOOGLE_OAUTH_CLIENT_ID") or "").strip()
    )
    client_secret = (
        str(env_map.get("GOOGLE_CLIENT_SECRET") or "").strip()
        or str(env_map.get("GOOGLE_OAUTH_CLIENT_SECRET") or "").strip()
        or str(os.environ.get("GOOGLE_CLIENT_SECRET") or "").strip()
        or str(os.environ.get("GOOGLE_OAUTH_CLIENT_SECRET") or "").strip()
    )
    if client_id == MASK_SENTINEL:
        client_id = ""
    if client_secret == MASK_SENTINEL:
        client_secret = ""
    return client_id, client_secret


def _prune_expired_gmail_flows_locked() -> None:
    now = time.time()
    expired = [k for k, v in _GMAIL_OAUTH_FLOWS.items() if now - float(v.get("created_at") or 0) > _GMAIL_OAUTH_FLOW_TTL_SECONDS]
    for k in expired:
        _GMAIL_OAUTH_FLOWS.pop(k, None)
    if len(_GMAIL_OAUTH_FLOWS) > 64:
        oldest = sorted(_GMAIL_OAUTH_FLOWS.items(), key=lambda kv: float(kv[1].get("created_at") or 0))
        for k, _ in oldest[:-32]:
            _GMAIL_OAUTH_FLOWS.pop(k, None)


def _extract_google_oauth_client_fields(body: dict[str, Any]) -> tuple[str, str, str]:
    """Parse Client ID & Secret from either direct fields or Google Cloud client_secret_*.json."""
    raw_json = body.get("credentials_json")
    client_id = str(body.get("client_id") or "").strip()
    client_secret = str(body.get("client_secret") or "").strip()
    if raw_json:
        try:
            parsed = json.loads(raw_json) if isinstance(raw_json, str) else raw_json
            if not isinstance(parsed, dict):
                return "", "", "JSON credentials phải là một object hợp lệ tải từ Google Cloud Console."
            inner = parsed.get("web") or parsed.get("installed") or parsed
            if not isinstance(inner, dict):
                return "", "", "Không tìm thấy block `web` hoặc `installed` trong file JSON."
            client_id = str(inner.get("client_id") or client_id).strip()
            client_secret = str(inner.get("client_secret") or client_secret).strip()
        except Exception as exc:
            return "", "", f"Không đọc được file JSON OAuth credentials: {exc}"
    return client_id, client_secret, ""


def save_gmail_oauth_app(body: dict[str, Any]) -> dict[str, Any]:
    """Save connector-level Google Cloud OAuth2 Client ID & Secret for multi-account Gmail."""
    client_id, client_secret, parse_err = _extract_google_oauth_client_fields(body)
    if parse_err:
        return {"ok": False, "error": parse_err}
    if any(ch in client_id for ch in ("\r", "\n", " ")) or any(ch in client_secret for ch in ("\r", "\n")):
        return {"ok": False, "error": "Client ID hoặc Client Secret chứa ký tự không hợp lệ."}

    with _locked_config_tx() as (cfg, commit):
        ccfg = dict(cfg.setdefault("connectors", {}).get("gmail_mcp") or {})
        existing_env = dict(ccfg.get("env_overrides") or {})
        prev_id = str(existing_env.get("GOOGLE_CLIENT_ID") or existing_env.get("GOOGLE_OAUTH_CLIENT_ID") or "").strip()
        prev_sec = str(existing_env.get("GOOGLE_CLIENT_SECRET") or existing_env.get("GOOGLE_OAUTH_CLIENT_SECRET") or "").strip()

        final_id = prev_id if (not client_id or client_id == MASK_SENTINEL) else client_id
        final_sec = prev_sec if (not client_secret or client_secret == MASK_SENTINEL) else client_secret
        if not final_id or not final_sec:
            return {
                "ok": False,
                "error": "Cần nhập đủ cả Google OAuth Client ID và Client Secret (hoặc dán nội dung file client_secret_*.json từ Google Cloud Console).",
            }
        existing_env["GOOGLE_CLIENT_ID"] = final_id
        existing_env["GOOGLE_CLIENT_SECRET"] = final_sec
        existing_env.pop("GOOGLE_OAUTH_CLIENT_ID", None)
        existing_env.pop("GOOGLE_OAUTH_CLIENT_SECRET", None)
        ccfg["env_overrides"] = existing_env
        ccfg["enabled"] = True
        cfg["connectors"]["gmail_mcp"] = ccfg
        commit(cfg)

    return {
        "ok": True,
        "connector_id": "gmail_mcp",
        "message": "Đã lưu cấu hình Google OAuth App (chmod 600 trên WD_BLACK).",
        "connector": _find_connector("gmail_mcp"),
    }


def _validate_gmail_redirect_uri(redirect_uri: str) -> tuple[bool, str]:
    raw = str(redirect_uri or "").strip()
    if not raw:
        return False, "redirect_uri is required"
    try:
        parsed = urllib.parse.urlparse(raw)
    except Exception:
        return False, "redirect_uri is malformed"
    if parsed.path != "/api/tools/gmail/oauth/callback" or parsed.query or parsed.fragment or parsed.username or parsed.password:
        return False, "redirect_uri must point strictly to /api/tools/gmail/oauth/callback"
    host = (parsed.hostname or "").lower()
    if parsed.scheme == "https":
        if not host:
            return False, "redirect_uri missing hostname"
        return True, raw
    if parsed.scheme == "http" and host in ("127.0.0.1", "localhost"):
        return True, raw
    return False, "redirect_uri must use https:// (or http://localhost / http://127.0.0.1)"


def start_gmail_oauth(
    body: dict[str, Any],
    *,
    redirect_uri: str,
    session_owner_id: str = "",
) -> dict[str, Any]:
    """Create a PKCE + CSRF-state Google OAuth2 authorization URL for adding or re-authorizing a Gmail account."""
    ok_uri, clean_uri = _validate_gmail_redirect_uri(redirect_uri)
    if not ok_uri:
        return {"ok": False, "error": clean_uri}

    with _LOCK:
        cfg = _load_config()
    client_id, client_secret = _resolve_gmail_oauth_client(cfg)
    if not client_id or not client_secret:
        return {
            "ok": False,
            "error": "Chưa cấu hình Google OAuth Client ID & Secret. Hãy lưu OAuth App trước khi bấm Đăng nhập Google.",
            "needs_oauth_app": True,
        }

    scopes_mode = str(body.get("scopes_mode") or "full").strip().lower()
    if scopes_mode not in ("full", "readonly", "workspace_full", "workspace_readonly"):
        scopes_mode = "full"
    if scopes_mode == "readonly":
        scopes = list(GMAIL_OAUTH_SCOPES_READONLY)
    elif scopes_mode == "workspace_readonly":
        scopes = list(GOOGLE_ALL_OAUTH_SCOPES_READONLY)
    elif scopes_mode == "workspace_full":
        scopes = list(GOOGLE_ALL_OAUTH_SCOPES_FULL)
    else:
        scopes = list(GMAIL_OAUTH_SCOPES_FULL)
    is_ro_mode = scopes_mode in ("readonly", "workspace_readonly")
    allow_send = False if is_ro_mode else bool(body.get("allow_send", True))
    allow_workspace_write = (
        False
        if scopes_mode in ("readonly", "workspace_readonly", "full")
        else bool(body.get("allow_workspace_write", True))
    )

    target_profile_id = str(body.get("target_profile_id") or body.get("profile_id") or "").strip()
    label = str(body.get("label") or "").strip()[:120]
    scope = str(body.get("scope") or "global").strip()
    if scope not in ("global", "projects"):
        scope = "global"
    raw_projs = body.get("projects") or []
    if isinstance(raw_projs, str):
        projects = [x.strip() for x in raw_projs.split(",") if x.strip()]
    elif isinstance(raw_projs, list):
        projects = [str(x).strip() for x in raw_projs if str(x).strip()]
    else:
        projects = []
    set_default = bool(body.get("set_default", False))

    login_hint = str(body.get("login_hint") or "").strip()
    if target_profile_id and not login_hint:
        ccfg = (cfg.get("connectors") or {}).get("gmail_mcp") or {}
        for p in (ccfg.get("profiles") or []):
            if isinstance(p, dict) and str(p.get("id") or "") == target_profile_id:
                login_hint = str(p.get("identity") or (p.get("env_overrides") or {}).get("GMAIL_EMAIL") or "").strip()
                break

    state = secrets.token_urlsafe(32)
    code_verifier = secrets.token_urlsafe(48)
    code_challenge = base64.urlsafe_b64encode(
        hashlib.sha256(code_verifier.encode("ascii")).digest()
    ).decode("ascii").rstrip("=")

    with _GMAIL_OAUTH_FLOWS_LOCK:
        _prune_expired_gmail_flows_locked()
        _GMAIL_OAUTH_FLOWS[state] = {
            "created_at": time.time(),
            "redirect_uri": clean_uri,
            "code_verifier": code_verifier,
            "scopes": scopes,
            "scopes_mode": scopes_mode,
            "allow_send": allow_send,
            "allow_workspace_write": allow_workspace_write,
            "target_profile_id": target_profile_id,
            "label": label,
            "scope": scope,
            "projects": projects,
            "set_default": set_default,
            "session_owner_id": str(session_owner_id or "").strip(),
        }

    qparams: dict[str, str] = {
        "client_id": client_id,
        "redirect_uri": clean_uri,
        "response_type": "code",
        "scope": " ".join(scopes),
        "access_type": "offline",
        "include_granted_scopes": "true",
        "prompt": "consent select_account",
        "state": state,
        "code_challenge": code_challenge,
        "code_challenge_method": "S256",
    }
    if login_hint:
        qparams["login_hint"] = login_hint

    auth_url = f"{GOOGLE_OAUTH_AUTH_URL}?{urllib.parse.urlencode(qparams)}"
    return {
        "ok": True,
        "auth_url": auth_url,
        "state": state,
        "redirect_uri": clean_uri,
        "expires_in": _GMAIL_OAUTH_FLOW_TTL_SECONDS,
    }


def _http_post_form_json(url: str, form_fields: dict[str, str], *, timeout: float = 15.0) -> tuple[bool, dict[str, Any], str]:
    body = urllib.parse.urlencode(form_fields).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        headers={
            "Content-Type": "application/x-www-form-urlencoded",
            "Accept": "application/json",
            "User-Agent": "SoftwareFactory-Gmail-OAuth/1.0",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
            return True, data if isinstance(data, dict) else {}, ""
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace") if exc.fp else str(exc)
        try:
            ej = json.loads(raw)
            msg = ej.get("error_description") or ej.get("error") or raw
        except Exception:
            msg = raw
        return False, {}, f"HTTP {exc.code}: {_mask_text_secrets(str(msg)[:240])}"
    except Exception as exc:
        return False, {}, _mask_text_secrets(str(exc)[:240])


def _http_get_bearer_json(url: str, access_token: str, *, timeout: float = 12.0) -> tuple[bool, dict[str, Any], str]:
    req = urllib.request.Request(
        url,
        headers={
            "Authorization": f"Bearer {access_token}",
            "Accept": "application/json",
            "User-Agent": "SoftwareFactory-Gmail-OAuth/1.0",
        },
        method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
            return True, data if isinstance(data, dict) else {}, ""
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace") if exc.fp else str(exc)
        return False, {}, f"HTTP {exc.code}: {_mask_text_secrets(raw[:220])}"
    except Exception as exc:
        return False, {}, _mask_text_secrets(str(exc)[:220])


def complete_gmail_oauth_callback(
    *,
    state: str,
    code: str = "",
    error: str = "",
    error_description: str = "",
    session_owner_id: str = "",
) -> dict[str, Any]:
    """Verify OAuth state, session binding, exchange authorization code with PKCE, fetch Gmail identity, and persist profile."""
    clean_state = str(state or "").strip()
    if not clean_state:
        return {"ok": False, "error": "Thiếu tham số `state` từ Google OAuth callback."}

    with _GMAIL_OAUTH_FLOWS_LOCK:
        _prune_expired_gmail_flows_locked()
        flow = _GMAIL_OAUTH_FLOWS.pop(clean_state, None)

    if not flow:
        return {
            "ok": False,
            "error": "Phiên Google OAuth không hợp lệ, đã dùng hoặc đã hết hạn (>10 phút). Hãy bấm Đăng nhập Google lại trên Dashboard.",
        }

    expected_owner = str(flow.get("session_owner_id") or "").strip()
    actual_owner = str(session_owner_id or "").strip()
    if expected_owner and actual_owner and not hmac.compare_digest(expected_owner, actual_owner):
        return {
            "ok": False,
            "error": "Phiên Google OAuth không khớp phiên đăng nhập Dashboard hiện tại. Hãy thử kết nối lại.",
        }

    if error:
        desc = str(error_description or error).strip()
        if error == "access_denied":
            return {"ok": False, "error": "Bạn đã huỷ cấp quyền trên trang Google OAuth."}
        return {"ok": False, "error": f"Google OAuth báo lỗi: {_mask_text_secrets(desc)}"}

    clean_code = str(code or "").strip()
    if not clean_code:
        return {"ok": False, "error": "Thiếu mã `code` trong phản hồi Google OAuth."}

    with _LOCK:
        cfg_snap = _load_config()
    client_id, client_secret = _resolve_gmail_oauth_client(cfg_snap)
    if not client_id or not client_secret:
        return {"ok": False, "error": "Thiếu cấu hình Google OAuth Client ID / Client Secret."}

    ok_tok, tok_data, tok_err = _http_post_form_json(
        GOOGLE_OAUTH_TOKEN_URL,
        {
            "code": clean_code,
            "client_id": client_id,
            "client_secret": client_secret,
            "redirect_uri": flow["redirect_uri"],
            "grant_type": "authorization_code",
            "code_verifier": flow["code_verifier"],
        },
    )
    if not ok_tok:
        return {"ok": False, "error": f"Đổi mã OAuth lấy token thất bại: {tok_err}"}

    access_token = str(tok_data.get("access_token") or "").strip()
    refresh_token = str(tok_data.get("refresh_token") or "").strip()
    if not access_token:
        return {"ok": False, "error": "Google OAuth không trả về access_token."}
    expires_in = int(tok_data.get("expires_in") or 3600)
    expires_at = int(time.time()) + max(60, expires_in)
    granted_scopes = str(tok_data.get("scope") or " ".join(flow.get("scopes") or [])).strip()

    # Fetch verified email identity from Google UserInfo & Gmail API profile
    email_addr = ""
    display_name = ""
    ok_ui, ui_data, _ui_err = _http_get_bearer_json(GOOGLE_USERINFO_URL, access_token)
    if ok_ui:
        email_addr = str(ui_data.get("email") or "").strip()
        display_name = str(ui_data.get("name") or "").strip()

    messages_total: int | None = None
    ok_gp, gp_data, gp_err = _http_get_bearer_json(GMAIL_PROFILE_API_URL, access_token)
    if ok_gp:
        if not email_addr:
            email_addr = str(gp_data.get("emailAddress") or "").strip()
        if isinstance(gp_data.get("messagesTotal"), int):
            messages_total = gp_data["messagesTotal"]

    if not email_addr:
        return {
            "ok": False,
            "error": f"Không đọc được địa chỉ Gmail sau khi đăng nhập ({gp_err or 'missing email'}). Hãy kiểm tra Gmail API đã được bật trong Google Cloud Console chưa.",
        }

    # Check if send/modify scope was actually granted
    has_send_scope = any(
        s in granted_scopes
        for s in (
            "https://www.googleapis.com/auth/gmail.send",
            "https://www.googleapis.com/auth/gmail.modify",
            "https://mail.google.com/",
        )
    )
    allow_send = bool(flow.get("allow_send")) and has_send_scope
    ws_caps = _summarize_google_scopes(granted_scopes)
    has_ws_any = any(ws_caps[k] != "none" for k in ("drive", "docs", "sheets", "slides", "calendar"))
    has_ws_write = any(ws_caps[k] == "write" for k in ("drive", "docs", "sheets", "slides", "calendar"))
    allow_workspace_write = bool(flow.get("allow_workspace_write")) and has_ws_write

    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    is_new = True
    saved_pid = ""
    saved_label = ""

    with _locked_config_tx() as (cfg, commit):
        ccfg = dict(cfg.setdefault("connectors", {}).get("gmail_mcp") or {})
        profiles = [p for p in (ccfg.get("profiles") or []) if isinstance(p, dict)]

        target_pid = str(flow.get("target_profile_id") or "").strip()
        existing_idx = -1
        if target_pid:
            for idx, p in enumerate(profiles):
                if str(p.get("id") or "") == target_pid:
                    existing_idx = idx
                    break
        if existing_idx < 0:
            for idx, p in enumerate(profiles):
                p_email = str(p.get("identity") or (p.get("env_overrides") or {}).get("GMAIL_EMAIL") or "").strip().lower()
                if p_email and p_email == email_addr.lower():
                    existing_idx = idx
                    break

        existing = dict(profiles[existing_idx]) if existing_idx >= 0 else {}
        is_new = existing_idx < 0

        if existing.get("id"):
            pid = str(existing["id"])
        else:
            base_slug = _slugify_id(email_addr.replace("@", "_"), prefix="gmail")
            used_ids = {str(p.get("id") or "") for p in profiles}
            pid = base_slug
            suffix = 2
            while pid in used_ids:
                pid = f"{base_slug}_{suffix}"
                suffix += 1

        prev_env = dict(existing.get("env_overrides") or {})
        final_refresh = refresh_token or str(prev_env.get("GMAIL_REFRESH_TOKEN") or "").strip()
        new_env = dict(prev_env)
        new_env["GMAIL_EMAIL"] = email_addr
        new_env["GMAIL_ACCESS_TOKEN"] = access_token
        new_env["GMAIL_TOKEN_EXPIRES_AT"] = str(expires_at)
        new_env["GMAIL_SCOPES"] = granted_scopes
        new_env["GMAIL_ALLOW_SEND"] = "true" if allow_send else "false"
        if has_ws_any:
            new_env["GOOGLE_ALLOW_WORKSPACE_WRITE"] = "true" if allow_workspace_write else "false"
        if final_refresh:
            new_env["GMAIL_REFRESH_TOKEN"] = final_refresh

        label = str(flow.get("label") or "").strip() or str(existing.get("label") or "").strip() or display_name or email_addr
        scope = str(flow.get("scope") or existing.get("scope") or "global")
        projects = list(flow.get("projects") or []) if flow.get("projects") else list(existing.get("projects") or [])

        cnt_bit = f" · {messages_total:,} emails" if isinstance(messages_total, int) else ""
        mode_bit = "Send/Reply ON" if allow_send else "Read-Only"
        last_test = {
            "status": "pass" if ok_gp else "warn",
            "tested_at": now_str,
            "duration_ms": 0,
            "message": (
                f"Gmail Connected: {email_addr}{cnt_bit} ({mode_bit})"
                if ok_gp
                else f"OAuth thành công cho {email_addr}, nhưng Gmail API báo: {gp_err}"
            ),
            "hint": (
                "Đủ refresh_token để tự gia hạn & dùng qua MCP."
                if final_refresh
                else "Chưa nhận được refresh_token mới (có thể cần OAuth lại nếu token hết hạn sau 1 giờ)."
            ),
        }

        updated_prof = {
            "id": pid,
            "label": label,
            "account_type": "gmail_oauth",
            "role": str(existing.get("role") or ""),
            "identity": email_addr,
            "admin_user_id": "",
            "enabled": True,
            "scope": scope,
            "projects": projects,
            "notes": str(existing.get("notes") or (f"Google OAuth2 ({display_name})" if display_name else "Google OAuth2")),
            "env_overrides": new_env,
            "headers": dict(existing.get("headers") or {}),
            "last_test": last_test,
        }

        if existing_idx >= 0:
            profiles[existing_idx] = updated_prof
        else:
            profiles.append(updated_prof)

        ccfg["profiles"] = profiles
        ccfg["enabled"] = True
        if flow.get("set_default") or not ccfg.get("default_profile_id"):
            ccfg["default_profile_id"] = pid
        if ok_gp:
            ccfg["last_test"] = {
                "status": "pass",
                "tested_at": now_str,
                "duration_ms": 0,
                "checks": [{
                    "code": "gmail_oauth_ok",
                    "level": "info",
                    "message": last_test["message"],
                    "hint": last_test["hint"],
                }],
            }
        cfg["connectors"]["gmail_mcp"] = ccfg
        if has_ws_any:
            ws_ccfg = dict(cfg["connectors"].get("google_workspace") or {})
            ws_ccfg["enabled"] = True
            caps_txt = ", ".join(f"{k}:{v}" for k, v in ws_caps.items() if v != "none")
            ws_ccfg["last_test"] = {
                "status": "pass",
                "tested_at": now_str,
                "duration_ms": 0,
                "checks": [{
                    "code": "gws_oauth_ok",
                    "level": "info",
                    "message": f"Google Workspace Connected via shared OAuth: {email_addr} ({caps_txt} · write={'ON' if allow_workspace_write else 'OFF'})",
                    "hint": "Dùng chung refresh_token trong SoftwareFactory Vault (qua Tool Broker MCP cho mọi agent).",
                }],
            }
            cfg["connectors"]["google_workspace"] = ws_ccfg
        commit(cfg)
        saved_pid = pid
        saved_label = label

    rclone_exported = False
    if ws_caps.get("drive", "none") != "none" and final_refresh and WD_BLACK_SYSTEM.is_dir():
        try:
            rc_exp = export_rclone_google_oauth_config({"profile_id": saved_pid, "remote_name": "gdrive"})
            rclone_exported = bool(rc_exp.get("ok"))
            if rclone_exported:
                with _locked_config_tx() as (cfg_gd, commit_gd):
                    gd_ccfg = dict(cfg_gd.setdefault("connectors", {}).get("google_drive") or {})
                    gd_ccfg["enabled"] = True
                    gd_ccfg["last_test"] = {
                        "status": "pass",
                        "tested_at": now_str,
                        "duration_ms": 0,
                        "checks": [{
                            "code": "rclone_auto_exported",
                            "level": "info",
                            "message": f"Đã tự xuất remote `gdrive:` ({email_addr}) sang {rc_exp.get('config_path')}",
                            "hint": "Sẵn sàng cho backup DB mã hoá (`scripts/backup-to-google-drive.sh`) và agent qua Tool Broker.",
                        }],
                    }
                    cfg_gd["connectors"]["google_drive"] = gd_ccfg
                    commit_gd(cfg_gd)
        except Exception:
            rclone_exported = False

    return {
        "ok": True,
        "profile_id": saved_pid,
        "email": email_addr,
        "label": saved_label,
        "allow_send": allow_send,
        "allow_workspace_write": allow_workspace_write,
        "workspace_scopes_granted": has_ws_any,
        "workspace_capabilities": ws_caps,
        "rclone_exported": rclone_exported,
        "is_new": is_new,
        "has_refresh_token": bool(final_refresh),
        "gmail_api_ok": ok_gp,
        "gmail_api_warning": "" if ok_gp else gp_err,
    }


def toggle_gmail_profile_send(body: dict[str, Any]) -> dict[str, Any]:
    """Toggle GMAIL_ALLOW_SEND on a specific Gmail profile without re-authorizing OAuth."""
    pid = str(body.get("profile_id") or "").strip()
    if not pid:
        return {"ok": False, "error": "profile_id is required"}
    allow_send = bool(body.get("allow_send", False))

    with _locked_config_tx() as (cfg, commit):
        ccfg = dict((cfg.get("connectors") or {}).get("gmail_mcp") or {})
        profiles = [dict(p) for p in (ccfg.get("profiles") or []) if isinstance(p, dict)]
        target = next((p for p in profiles if str(p.get("id") or "") == pid), None)
        if not target:
            return {"ok": False, "error": f"Gmail profile not found: {pid}"}
        if str(target.get("account_type") or "") == "agy_plugin":
            return {
                "ok": False,
                "error": "Quyền gửi của tài khoản Antigravity Plugin được Antigravity quản lý trực tiếp (hỏi xác nhận khi gửi). Bấm 'Nâng sang Local OAuth' nếu muốn điều khiển khoá/mở gửi cho Local MCP.",
            }
        pe = dict(target.get("env_overrides") or {})
        scopes = str(pe.get("GMAIL_SCOPES") or "")
        if allow_send and scopes and not any(
            s in scopes
            for s in (
                "https://www.googleapis.com/auth/gmail.send",
                "https://www.googleapis.com/auth/gmail.modify",
                "https://mail.google.com/",
            )
        ):
            return {
                "ok": False,
                "error": "Tài khoản này trước đó chỉ cấp quyền Read-Only. Hãy bấm 'OAuth lại' với chế độ Full (Đọc + Gửi).",
            }
        pe["GMAIL_ALLOW_SEND"] = "true" if allow_send else "false"
        target["env_overrides"] = pe
        ccfg["profiles"] = profiles
        cfg.setdefault("connectors", {})["gmail_mcp"] = ccfg
        commit(cfg)

    return {
        "ok": True,
        "profile_id": pid,
        "allow_send": allow_send,
        "connector": _find_connector("gmail_mcp"),
    }


def _summarize_google_scopes(scopes_raw: str) -> dict[str, str]:
    tokens = {s.strip() for s in str(scopes_raw or "").split() if s.strip()}

    def _lvl(w: set[str], r: set[str]) -> str:
        if tokens & w:
            return "write"
        if tokens & r:
            return "readonly"
        return "none"

    return {
        "gmail": _lvl(
            {
                "https://www.googleapis.com/auth/gmail.modify",
                "https://www.googleapis.com/auth/gmail.send",
                "https://www.googleapis.com/auth/gmail.compose",
                "https://mail.google.com/",
            },
            {"https://www.googleapis.com/auth/gmail.readonly"},
        ),
        "drive": _lvl(
            {"https://www.googleapis.com/auth/drive", "https://www.googleapis.com/auth/drive.file"},
            {"https://www.googleapis.com/auth/drive.readonly", "https://www.googleapis.com/auth/drive.metadata.readonly"},
        ),
        "docs": _lvl(
            {"https://www.googleapis.com/auth/documents"},
            {"https://www.googleapis.com/auth/documents.readonly"},
        ),
        "sheets": _lvl(
            {"https://www.googleapis.com/auth/spreadsheets"},
            {"https://www.googleapis.com/auth/spreadsheets.readonly"},
        ),
        "slides": _lvl(
            {"https://www.googleapis.com/auth/presentations"},
            {"https://www.googleapis.com/auth/presentations.readonly"},
        ),
        "calendar": _lvl(
            {"https://www.googleapis.com/auth/calendar", "https://www.googleapis.com/auth/calendar.events"},
            {"https://www.googleapis.com/auth/calendar.readonly", "https://www.googleapis.com/auth/calendar.events.readonly"},
        ),
    }


def _get_local_google_oauth_profiles(cfg: dict[str, Any]) -> list[dict[str, Any]]:
    ccfg = (cfg.get("connectors") or {}).get("gmail_mcp") or {}
    out: list[dict[str, Any]] = []
    for p in (ccfg.get("profiles") or []):
        if not isinstance(p, dict) or not p.get("id") or not p.get("enabled", True):
            continue
        pe = p.get("env_overrides") if isinstance(p.get("env_overrides"), dict) else {}
        rt = str(pe.get("GMAIL_REFRESH_TOKEN") or "").strip()
        at = str(pe.get("GMAIL_ACCESS_TOKEN") or "").strip()
        if rt in ("", MASK_SENTINEL) and at in ("", MASK_SENTINEL):
            continue
        scopes = str(pe.get("GMAIL_SCOPES") or "").strip()
        out.append({
            "profile_id": str(p["id"]),
            "email": str(p.get("identity") or pe.get("GMAIL_EMAIL") or p["id"]),
            "has_refresh_token": rt not in ("", MASK_SENTINEL),
            "allow_send": str(pe.get("GMAIL_ALLOW_SEND") or "").strip().lower() in ("1", "true", "yes", "on"),
            "allow_workspace_write": str(pe.get("GOOGLE_ALLOW_WORKSPACE_WRITE") or "").strip().lower() in ("1", "true", "yes", "on"),
            "capabilities": _summarize_google_scopes(scopes),
            "env_overrides": pe,
        })
    return out


def toggle_google_workspace_write(body: dict[str, Any]) -> dict[str, Any]:
    """Toggle GOOGLE_ALLOW_WORKSPACE_WRITE on a Google OAuth profile without re-authorizing."""
    pid = str(body.get("profile_id") or "").strip()
    if not pid:
        return {"ok": False, "error": "profile_id is required"}
    allow_write = bool(body.get("allow_write", False))
    with _locked_config_tx() as (cfg, commit):
        ccfg = dict((cfg.get("connectors") or {}).get("gmail_mcp") or {})
        profiles = [dict(p) for p in (ccfg.get("profiles") or []) if isinstance(p, dict)]
        target = next((p for p in profiles if str(p.get("id") or "") == pid), None)
        if not target:
            return {"ok": False, "error": f"Google profile not found: {pid}"}
        pe = dict(target.get("env_overrides") or {})
        caps = _summarize_google_scopes(str(pe.get("GMAIL_SCOPES") or ""))
        if allow_write and not any(caps[k] == "write" for k in ("drive", "docs", "sheets", "slides", "calendar")):
            return {"ok": False, "error": "Tài khoản này chưa được cấp quyền ghi Google Workspace. Hãy bấm '↻ OAuth lại' với mức `workspace_full`."}
        pe["GOOGLE_ALLOW_WORKSPACE_WRITE"] = "true" if allow_write else "false"
        target["env_overrides"] = pe
        ccfg["profiles"] = profiles
        cfg.setdefault("connectors", {})["gmail_mcp"] = ccfg
        commit(cfg)
    return {"ok": True, "profile_id": pid, "allow_workspace_write": allow_write, "connector": _find_connector("gmail_mcp")}


def export_rclone_google_oauth_config(body: dict[str, Any] | None = None) -> dict[str, Any]:
    """Write a chmod-0600 rclone.conf on WD_BLACK from a shared Google OAuth profile with Drive scope."""
    body = body if isinstance(body, dict) else {}
    remote_name = re.sub(r"[^a-zA-Z0-9_-]", "", str(body.get("remote_name") or "gdrive").strip()) or "gdrive"
    pid = str(body.get("profile_id") or "").strip()
    if not WD_BLACK_SYSTEM.is_dir():
        return {"ok": False, "error": f"WD_BLACK không được mount ({WD_BLACK_SYSTEM}); từ chối ghi rclone.conf lên SSD nội bộ."}

    with _LOCK:
        cfg = _load_config()
    client_id, client_secret = _resolve_gmail_oauth_client(cfg)
    if not client_id or not client_secret:
        return {"ok": False, "error": "Chưa cấu hình Google OAuth Client ID / Secret trong SoftwareFactory."}
    local_profs = _get_local_google_oauth_profiles(cfg)
    chosen = next((p for p in local_profs if pid and p["profile_id"] == pid), None)
    if chosen is None:
        chosen = next((p for p in local_profs if p["has_refresh_token"] and p["capabilities"]["drive"] != "none"), None)
    if chosen is None:
        return {"ok": False, "error": "Chưa có tài khoản Google OAuth cục bộ nào có `refresh_token` và scope Google Drive. Hãy đăng nhập với mức `Full Google` trước."}
    drive_lvl = chosen["capabilities"]["drive"]
    if drive_lvl == "none":
        return {"ok": False, "error": f"Tài khoản `{chosen['email']}` chưa có scope Google Drive."}
    pe = chosen["env_overrides"]
    refresh_token = str(pe.get("GMAIL_REFRESH_TOKEN") or "").strip()
    access_token = str(pe.get("GMAIL_ACCESS_TOKEN") or "").strip()
    if not refresh_token or refresh_token == MASK_SENTINEL:
        return {"ok": False, "error": f"Tài khoản `{chosen['email']}` thiếu `refresh_token`."}
    try:
        exp_ts = int(float(pe.get("GMAIL_TOKEN_EXPIRES_AT") or 0))
    except (TypeError, ValueError):
        exp_ts = 0
    if exp_ts <= 0:
        exp_ts = int(time.time()) + 300
    from datetime import timezone as _tz  # noqa: PLC0415
    expiry_iso = datetime.fromtimestamp(exp_ts, tz=_tz.utc).strftime("%Y-%m-%dT%H:%M:%S.000000Z")
    rclone_scope = "drive" if drive_lvl == "write" else "drive.readonly"
    tok_json = json.dumps({
        "access_token": access_token,
        "token_type": "Bearer",
        "refresh_token": refresh_token,
        "expiry": expiry_iso,
    }, separators=(",", ":"))

    target_path = WD_BLACK_SYSTEM / "Environments/rclone/rclone.conf"
    target_dir = target_path.parent
    target_dir.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(target_dir, 0o700)
    except OSError:
        pass

    # Preserve other remotes if rclone.conf already exists
    kept_lines: list[str] = []
    if target_path.is_file():
        skipping = False
        for ln in target_path.read_text(encoding="utf-8", errors="replace").splitlines():
            st = ln.strip()
            if st.startswith("[") and st.endswith("]"):
                skipping = (st[1:-1].strip() == remote_name)
                if skipping:
                    continue
            if not skipping:
                kept_lines.append(ln)
    while kept_lines and not kept_lines[-1].strip():
        kept_lines.pop()
    if kept_lines:
        kept_lines.append("")
    kept_lines.extend([
        f"[{remote_name}]",
        "type = drive",
        f"client_id = {client_id}",
        f"client_secret = {client_secret}",
        f"scope = {rclone_scope}",
        f"token = {tok_json}",
        "team_drive = ",
        "",
    ])
    tmp = target_path.with_name(f"rclone.conf.tmp.{os.getpid()}.{threading.get_ident()}")
    _write_file_0600(tmp, "\n".join(kept_lines))
    os.replace(tmp, target_path)
    try:
        os.chmod(target_path, 0o600)
    except OSError:
        pass

    invalidate_connectors_cache()
    return {
        "ok": True,
        "remote_name": remote_name,
        "config_path": str(target_path),
        "email": chosen["email"],
        "scope": rclone_scope,
    }


# ── Runtime Integration Helpers for AI CLI & ContextCompiler ─────────────

_BLOCKED_AI_CLI_TOOL_ENV_KEYS = frozenset({
    # Telegram MTProto / Bot secrets (High #5: MCP & Telegram Agent read from 0600 vault directly)
    "TELEGRAM_ALLOW_WRITE",
    "TELEGRAM_SESSION_STRING",
    "TELEGRAM_API_HASH",
    "TELEGRAM_API_ID",
    "TELEGRAM_BOT_TOKEN",
    "TELEGRAM_SESSION_FILE",
    # Gmail OAuth vault secrets
    "GOOGLE_CLIENT_SECRET",
    "GOOGLE_OAUTH_CLIENT_SECRET",
    "GMAIL_REFRESH_TOKEN",
    "GMAIL_ACCESS_TOKEN",
    "GMAIL_TOKEN_EXPIRES_AT",
    "GMAIL_ALLOW_SEND",
    "GOOGLE_ALLOW_WORKSPACE_WRITE",
})
# Cloudflare tokens may ONLY be injected when the connector is explicitly scoped to BOTH a bound adapter AND specific project(s)
_STRICT_SCOPED_CLI_SECRET_KEYS = frozenset({"CLOUDFLARE_API_TOKEN", "CF_API_TOKEN"})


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
        if "bound_adapters" in ccfg and isinstance(ccfg.get("bound_adapters"), list):
            bound = ccfg["bound_adapters"]
            if not bound or (adapter_id and adapter_id not in bound):
                continue
        scope = str(ccfg.get("scope") or "global")
        projects = ccfg.get("projects") or []
        # Fail closed: project-scoped connector must NOT inject secrets when projects is empty or project_slug doesn't match
        if scope == "projects" and (not projects or not project_slug or project_slug not in projects):
            continue
        is_strictly_scoped = (
            bool(adapter_id)
            and isinstance(ccfg.get("bound_adapters"), list)
            and adapter_id in ccfg.get("bound_adapters", [])
            and scope == "projects"
            and bool(project_slug and project_slug in projects)
        )
        env_map = ccfg.get("env_overrides")
        if isinstance(env_map, dict):
            for k, v in env_map.items():
                ks = str(k).strip()
                vs = str(v or "")
                # Never inject per-profile MCP vault secrets / write gates globally across CLI subprocesses (P1.5 High #5)
                if ks in _BLOCKED_AI_CLI_TOOL_ENV_KEYS:
                    continue
                if ks in _STRICT_SCOPED_CLI_SECRET_KEYS and not is_strictly_scoped:
                    continue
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
                    return False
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
                    if ks in _BLOCKED_AI_CLI_TOOL_ENV_KEYS:
                        continue
                    if ks in _STRICT_SCOPED_CLI_SECRET_KEYS and not is_strictly_scoped:
                        continue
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
        if cfg.get("scope") == "projects":
            projs = cfg.get("projects") or []
            if not project_slug or not projs or project_slug not in projs:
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
