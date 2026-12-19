#!/usr/bin/env python3
"""
Software Factory — Local AI CLI Adapter Engine (Paperclip-style)
================================================================
Bridges the Software Factory Dashboard to local terminal AI CLIs
(Antigravity `agy`, Gemini CLI `gemini`, Claude Code `claude`,
OpenAI Codex `codex`, OpenCode `opencode`, Cursor Agent `agent`,
Ollama `ollama`, or any custom CLI command).

Design modeled after paperclipai/paperclip local adapters:
  1. Discover / Detect host CLIs, paths, versions, auth readiness & models
  2. testEnvironment() preflight checks + live Hello Probe ("PONG")
  3. execute() structured non-interactive invocation with JSON/stream-json
     output parsing, session ID extraction, latency & usage metrics
  4. Config & run history persisted exclusively on WD_BLACK (dashboard/data/)
"""

from __future__ import annotations

import collections
import json
import os
import queue
import re
import select
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
try:
    import tomllib
except ImportError:  # pragma: no cover
    tomllib = None
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

_DASHBOARD_DIR = str(Path(__file__).resolve().parent)
if _DASHBOARD_DIR not in sys.path:
    sys.path.insert(0, _DASHBOARD_DIR)

from adapters.execution_mode import normalize_execution_mode  # noqa: E402
from adapters.http_provider import (  # noqa: E402, F401
    SUPPORTED_PROTOCOLS,
    discover_models as discover_http_models,
    execute_http_prompt,
    is_local_base_url,
    normalize_protocol,
    validate_base_url,
)
from adapters.parsing import (  # noqa: E402, F401
    _extract_progress_event,
    _extract_text_from_obj,
    _extract_usage_from_obj,
    _format_agy_tool_progress,
    _format_timeout_error,
    _is_startup_stderr_noise,
    extract_permission_denial_info,
    parse_cli_output,
)

SF_ROOT = Path(os.environ.get("SF_ROOT") or Path(__file__).resolve().parent.parent)
WD_BLACK_SYSTEM = Path(os.environ.get("SF_STORAGE_VOLUME", "/Volumes/WD_BLACK")) / "System"
HOME_DIR = Path.home()

DATA_DIR = SF_ROOT / "dashboard" / "data"
CONFIG_PATH = DATA_DIR / "ai-cli-config.json"
RUNS_PATH = DATA_DIR / "ai-cli-runs.json"

_LOCK = threading.Lock()
MAX_RUN_HISTORY = 30
MAX_OUTPUT_CHARS = 120_000
MIN_TIMEOUT_SECONDS = 10
MAX_TIMEOUT_SECONDS = 3600         # Configurable inactivity/stall timeout (10s - 1h)
DEFAULT_MAX_WALL_SECONDS = 28800   # 8 hours continuous active runtime ceiling
MAX_WALL_SECONDS = 86400           # 24 hours absolute ceiling (0 = unlimited via env)
MAX_STDOUT_CAPTURE_BYTES = 8 * 1024 * 1024  # 8 MiB bounded capture (head + rolling tail)
MAX_STDERR_CAPTURE_BYTES = 512 * 1024       # 512 KiB bounded rolling tail capture
SECRET_KEY_RE = re.compile(
    r"(KEY|TOKEN|SECRET|PASSWORD|PASS|AUTH|COOKIE|BEARER|CREDENTIAL|PRIVATE|HASH|SESSION|DATABASE_URL|DSN)",
    re.IGNORECASE,
)
_URL_CRED_RE = re.compile(r"([a-zA-Z][a-zA-Z0-9+.-]*://[^:/\s@]+:)([^@\s/]+)(@)")
_CUSTOM_CLI_PLACEHOLDER_RE = re.compile(r"\{(prompt|model|cwd)\}")
MASK_SENTINEL = "••••••••"
SYNTHETIC_SESSION_PREFIXES: tuple[str, ...] = ("sess_", "plan_")
_DEFAULT_MODEL_SENTINEL = "(default)"
CODEX_ASTRA_MODEL = (
    os.environ.get("SF_CODEX_DEFAULT_MODEL", "gpt-6.3-astra").strip() or "gpt-6.3-astra"
)
CODEX_API_ASTRA_MODEL = (
    CODEX_ASTRA_MODEL if CODEX_ASTRA_MODEL.lower().startswith("cx/") else f"cx/{CODEX_ASTRA_MODEL}"
)


_FATAL_QUOTA_ERROR_PHRASES: tuple[str, ...] = (
    "your workspace is out of credits",
    "insufficient_quota",
    "exceeded your current quota",
    "credit balance is too low",
    "usage limit reached",
)

_CODEX_FB_QUOTA_TOKENS: tuple[str, ...] = (
    "quota",
    "rate limit",
    "rate_limit",
    "too many requests",
    "insufficient_quota",
    "resource_exhausted",
    "usage limit",
    "limit reached",
    "exhausted",
    "credit",
    "billing",
    "overloaded",
    "capacity",
    "service unavailable",
)
_CODEX_FB_QUOTA_STATUS_RE = re.compile(
    r"(?:http|status|error|code|failed)[^\n]{0,20}\b(?:429|503|529)\b|\b429\s+too\s+many",
    re.IGNORECASE,
)
_CODEX_FB_AUTH_TOKENS: tuple[str, ...] = (
    "unauthorized",
    "invalid_api_key",
    "invalid api key",
    "authentication required",
    "login required",
    "not authenticated",
    "expired token",
    "verify your account",
    "account verification",
)
_CODEX_FB_AUTH_STATUS_RE = re.compile(
    r"(?:http|status|error|code|failed|error_code)[^\n]{0,20}\b(?:401|403)\b",
    re.IGNORECASE,
)
_CODEX_FB_MODEL_UNSUPPORTED_TOKENS: tuple[str, ...] = (
    "model is not supported",
    "unsupported model",
    "not supported when using codex",
)
_CODEX_FB_PERM_TOKENS: tuple[str, ...] = (
    "no output produced",
    "auto-denied",
    "permission that headless",
)
_CODEX_FB_BINARY_UNAVAILABLE_TOKENS: tuple[str, ...] = (
    "cli binary không tìm thấy",
    "binary not found",
    "failed to spawn cli process",
)
_CODEX_FB_TIMEOUT_TOKENS: tuple[str, ...] = (
    "timed out",
    "timeout",
    "deadline",
    "wall-clock",
)
_CODEX_MCP_NOISE_RE = re.compile(r"(?:codex_mcp_startup|rmcp::transport::worker)", re.IGNORECASE)


def _detect_fatal_quota_line(line: str, *, is_stderr: bool = False) -> str:
    """Detect unambiguous provider out-of-credits / quota-exhausted lines so CLI calls fail fast without waiting."""
    raw = str(line or "").strip()
    if not raw:
        return ""
    low = raw.lower()
    if not any(p in low for p in _FATAL_QUOTA_ERROR_PHRASES):
        return ""
    if is_stderr:
        return raw[:240]
    # On stdout, only trigger on structured CLI error/turn.failed frames (never normal code/diff output)
    if raw.startswith("{") and any(tok in low for tok in ('"type":"error"', '"type": "error"', '"type":"turn.failed"', '"type": "turn.failed"')):
        try:
            obj = json.loads(raw)
            if isinstance(obj, dict):
                err_obj = obj.get("error")
                if isinstance(err_obj, dict) and err_obj.get("message"):
                    return str(err_obj["message"])[:240]
                if obj.get("message"):
                    return str(obj["message"])[:240]
        except Exception:
            pass
        return raw[:240]
    return ""


def _mask_url_creds(text: str) -> str:
    return _URL_CRED_RE.sub(r"\1" + MASK_SENTINEL + r"\3", text)


def _safe_int(val: Any, default: int) -> int:
    if val is None or isinstance(val, bool):
        return default
    try:
        s = str(val).strip()
        return int(s) if s else default
    except (TypeError, ValueError):
        return default


def _safe_float(val: Any, default: float | None) -> float | None:
    if val is None or isinstance(val, bool):
        return default
    try:
        s = str(val).strip()
        return float(s) if s else default
    except (TypeError, ValueError):
        return default


def _sanitize_cli_session_id(session_id: str | None) -> str:
    """Return `session_id` only if it is a real external CLI session ID.
    Never forward SoftwareFactory synthetic placeholders (`sess_*`, `plan_*`) or flag-like values to CLI flags."""
    sid = str(session_id or "").strip()
    if not sid or sid.startswith(SYNTHETIC_SESSION_PREFIXES) or sid.startswith("-"):
        return ""
    return sid


def _sanitize_model_name(model: str | None) -> str:
    """Strip SoftwareFactory's `(default)` display placeholder across all adapters."""
    m = str(model or "").strip()
    if not m or m.lower() == _DEFAULT_MODEL_SENTINEL:
        return ""
    return m


def _sanitize_agy_model(model: str | None) -> str:
    """Strip SoftwareFactory's `(default)` display placeholder for `agy_local` execution."""
    return _sanitize_model_name(model)


_AGY_SESSION_FLAGS: tuple[str, ...] = ("--conversation", "--resume", "-r")
_CODEX_BLOCKED_DEVTOOLS_SERVERS: tuple[str, ...] = (
    "chrome-devtools",
    "chrome-devtools-shared",
    "chrome_devtools",
)
_HEADLESS_PERM_JETSKI_RE = re.compile(
    r"jetski:\s*no\s+output\s+produced[^\n]*(?:auto-denied|headless\s+mode\s+cannot\s+prompt|permission)",
    re.IGNORECASE,
)
_HEADLESS_PERM_GENERIC_RE = re.compile(
    r"(?:permission\s+that\s+headless\s+mode\s+cannot\s+prompt"
    r"|headless\s+mode\s+cannot\s+prompt"
    r"|requires\s+permission\s+in\s+headless)",
    re.IGNORECASE,
)
_CODEX_MCP_CONFIG_ERR_RE = re.compile(
    r"in\s+[`\"']?mcp_servers\.([A-Za-z0-9_.-]+)[`\"']?",
    re.IGNORECASE,
)
_INVALID_MODEL_SELECTION_RE = re.compile(r"invalid\s+model\s+selection", re.IGNORECASE)


def _extract_error_haystack(run_or_error: dict[str, Any] | str, stderr_text: str = "") -> str:
    if isinstance(run_or_error, dict):
        parts = [
            str(run_or_error.get("error") or ""),
            str(stderr_text or run_or_error.get("raw_stderr") or ""),
        ]
        perm = run_or_error.get("permission_denied")
        if isinstance(perm, dict) and perm.get("raw_message"):
            parts.append(str(perm.get("raw_message") or ""))
        return "\n".join(p for p in parts if p)
    return "\n".join(p for p in (str(run_or_error or ""), str(stderr_text or "")) if p)


def is_headless_permission_denied_error(run_or_error: dict[str, Any] | str, stderr_text: str = "") -> bool:
    """Deterministically detect headless tool permission auto-denials (e.g. jetski read_file auto-denied)."""
    if isinstance(run_or_error, dict):
        if str(run_or_error.get("error_family") or "").strip().lower() == "headless_permission_denied":
            return True
    haystack = _extract_error_haystack(run_or_error, stderr_text)
    if not haystack:
        return False
    if _HEADLESS_PERM_JETSKI_RE.search(haystack) or _HEADLESS_PERM_GENERIC_RE.search(haystack):
        return True
    low = haystack.lower()
    return ("auto-denied" in low) and ("permission" in low or "permissions.allow" in low)


def extract_codex_mcp_config_error_server(run_or_error: dict[str, Any] | str, stderr_text: str = "") -> str:
    """Extract the offending `mcp_servers.<name>` entry from a Codex TOML/config parse failure."""
    haystack = _extract_error_haystack(run_or_error, stderr_text)
    if not haystack:
        return ""
    m = _CODEX_MCP_CONFIG_ERR_RE.search(haystack)
    return str(m.group(1)).strip() if m else ""


def classify_cli_error_family(run_or_error: dict[str, Any] | str, stderr_text: str = "") -> str:
    """Deterministically classify recurring CLI error families without mutating error_kind contracts."""
    if is_headless_permission_denied_error(run_or_error, stderr_text):
        return "headless_permission_denied"
    haystack = _extract_error_haystack(run_or_error, stderr_text)
    if _INVALID_MODEL_SELECTION_RE.search(haystack):
        return "invalid_model_selection"
    if extract_codex_mcp_config_error_server(run_or_error, stderr_text):
        return "codex_mcp_config_error"
    return ""


def _read_codex_declared_mcp_servers(env: dict[str, str]) -> set[str]:
    """Read-only inspection of CODEX_HOME/config.toml to find validly declared `mcp_servers` tables."""
    if tomllib is None:
        return set()
    home = Path(env.get("CODEX_HOME") or HOME_DIR / ".codex")
    cfg_path = home / "config.toml"
    try:
        raw = cfg_path.read_text(encoding="utf-8", errors="replace")
        parsed = tomllib.loads(raw)
    except (OSError, ValueError):
        return set()
    servers = parsed.get("mcp_servers")
    if not isinstance(servers, dict):
        return set()
    declared: set[str] = set()
    for name, entry in servers.items():
        if isinstance(name, str) and isinstance(entry, dict):
            if str(entry.get("command") or "").strip() or str(entry.get("url") or "").strip():
                declared.add(name)
    return declared


def _build_codex_mcp_overrides(
    cli_broker_port: int | None,
    *,
    devtools_servers: tuple[str, ...] | list[str] = _CODEX_BLOCKED_DEVTOOLS_SERVERS,
    include_broker: bool = True,
) -> list[str]:
    overrides: list[str] = []
    if include_broker and cli_broker_port is not None:
        overrides.extend([
            "-c", f'mcp_servers.sf-tool-broker.url="http://127.0.0.1:{cli_broker_port}/mcp"',
            "-c", 'mcp_servers.sf-tool-broker.bearer_token_env_var="SF_MCP_BROKER_TOKEN"',
        ])
    for name in devtools_servers:
        clean_name = str(name or "").strip()
        if clean_name:
            overrides.extend(["-c", f"mcp_servers.{clean_name}.enabled=false"])
    return overrides


def _format_codex_mcp_config_error(offending_server: str, raw_error: str) -> str:
    base = str(raw_error or "").strip()
    marker = f"in `mcp_servers.{offending_server}`"
    if marker not in base:
        base = f"{base} ({marker})".strip()
    return (
        f"Codex MCP config error {marker}: kiểm tra bảng [mcp_servers.{offending_server}] "
        f"trong config.toml thiếu transport hợp lệ (command/url) ({base[:240]})."
    )[:600]


def _sanitize_agy_effort(effort: str | None) -> str:
    """Return `effort` only if it is a non-empty, non-placeholder, non-flag value."""
    val = str(effort or "").strip()
    if not val or val.lower() == _DEFAULT_MODEL_SENTINEL or val.startswith("-"):
        return ""
    return val


def _strip_agy_session_flags(args: list[str]) -> list[str]:
    """Strip `--conversation` / `--resume` / `-r` (split or `=` form, before `--`) from `agy_local` args."""
    cleaned: list[str] = []
    i = 0
    n = len(args)
    while i < n:
        arg = args[i]
        if arg == "--":
            cleaned.extend(args[i:])
            break
        if arg in _AGY_SESSION_FLAGS:
            if i + 1 < n and args[i + 1] != "--" and not args[i + 1].startswith("-"):
                i += 2
            else:
                i += 1
            continue
        key, sep, _ = arg.partition("=")
        if sep and key in _AGY_SESSION_FLAGS:
            i += 1
            continue
        cleaned.append(arg)
        i += 1
    return cleaned


def _parse_agy_extra_args(extra_args: list[str]) -> tuple[list[str], str]:
    """Parse and sanitize `--model`, `--effort`, and session flags (before `--`) from `agy_local`
    extra_args without mutating saved user config. Returns `(cleaned_args, extra_model)`.

    Handles:
    - `--model` / `--model=...`: strips sentinel `(default)` (case-insensitive), empty/whitespace,
      or dangling flag; extracts last valid model as `extra_model`
    - `--effort` / `--effort=...`: drops empty/whitespace, sentinel `(default)`, flag-like, or
      dangling flag; preserves valid non-empty effort values
    - `--conversation` / `--resume` / `-r` (split or `=`): reuses `_sanitize_cli_session_id` to
      drop synthetic (`plan_*`, `sess_*`), empty, flag-like, or dangling values while preserving
      real external session IDs
    - tokens at/after `--` -> preserved verbatim and never parsed as flags"""
    cleaned: list[str] = []
    extra_model = ""
    i = 0
    n = len(extra_args)
    while i < n:
        arg = extra_args[i]
        if arg == "--":
            cleaned.extend(extra_args[i:])
            break
        if arg == "--model":
            if i + 1 >= n:
                i += 1
                continue
            val = extra_args[i + 1]
            if val == "--" or val.startswith("-"):
                i += 1
                continue
            candidate = _sanitize_agy_model(val)
            if candidate:
                extra_model = candidate
            i += 2
            continue
        if arg.startswith("--model="):
            val = arg.split("=", 1)[1]
            candidate = _sanitize_agy_model(val)
            if candidate:
                extra_model = candidate
            i += 1
            continue
        if arg == "--effort":
            if i + 1 >= n:
                i += 1
                continue
            val = extra_args[i + 1]
            if val == "--" or val.startswith("-"):
                i += 1
                continue
            effort = _sanitize_agy_effort(val)
            if effort:
                cleaned.extend(["--effort", effort])
            i += 2
            continue
        if arg.startswith("--effort="):
            effort = _sanitize_agy_effort(arg.split("=", 1)[1])
            if effort:
                cleaned.append(f"--effort={effort}")
            i += 1
            continue
        if arg in _AGY_SESSION_FLAGS:
            if i + 1 >= n:
                i += 1
                continue
            val = extra_args[i + 1]
            if val == "--" or val.startswith("-"):
                i += 1
                continue
            sid = _sanitize_cli_session_id(val)
            if sid:
                cleaned.extend([arg, sid])
            i += 2
            continue
        key, sep, val = arg.partition("=")
        if sep and key in _AGY_SESSION_FLAGS:
            sid = _sanitize_cli_session_id(val)
            if sid:
                cleaned.append(f"{key}={sid}")
            i += 1
            continue
        cleaned.append(arg)
        i += 1
    return cleaned, extra_model


def _resolve_agy_model_and_extra_args(
    request_model: str | None = "",
    adapter_cfg: dict[str, Any] | None = None,
    spec_default_model: str | None = "",
    *,
    strict_extra_args: bool = False,
) -> tuple[str, list[str]]:
    """Resolve the single effective execution model and sanitized `extra_args` for `agy_local`.

    Precedence (dropping `(default)` sentinel / empty / missing values at every level):
      request_model -> adapter_cfg.extra_args (--model) -> adapter_cfg.default_model -> spec_default_model -> ""
    Strips `--model` flags (before `--`) from `extra_args` so callers emit at most one
    canonical `--model` flag and argv, persistent pool key, and metadata fallback stay aligned."""
    cfg = adapter_cfg if isinstance(adapter_cfg, dict) else {}
    extra_raw = str(cfg.get("extra_args") or "").strip()
    if extra_raw:
        try:
            raw_args = shlex.split(extra_raw)
        except ValueError as exc:
            if strict_extra_args:
                raise ValueError(f"Invalid extra_args syntax: {exc}") from exc
            raw_args = []
    else:
        raw_args = []
    cleaned_extra, extra_model = _parse_agy_extra_args(raw_args)
    for candidate in (request_model, extra_model, cfg.get("default_model"), spec_default_model):
        cleaned = _sanitize_agy_model(candidate)
        if cleaned:
            return cleaned, cleaned_extra
    return "", cleaned_extra


def _resolve_agy_execution_model(
    request_model: str | None = "",
    adapter_cfg: dict[str, Any] | None = None,
    spec_default_model: str | None = "",
) -> str:
    """Resolve the single effective execution model for `agy_local`."""
    effective_model, _ = _resolve_agy_model_and_extra_args(
        request_model,
        adapter_cfg,
        spec_default_model,
        strict_extra_args=False,
    )
    return effective_model

# Extra PATH search directories (WD_BLACK environments first, then standard host paths)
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
    "/opt/homebrew/bin",
    "/opt/homebrew/sbin",
    "/usr/local/bin",
]

# ── Adapter Catalog (Paperclip-style adapter registry) ───────

ADAPTER_SPECS: list[dict[str, Any]] = [
    {
        "id": "agy_local",
        "kind": "cli",
        "label": "Antigravity CLI",
        "icon": "AG",
        "brand_svg": "/assets/brands/antigravity.svg",
        "binaries": ["agy"],
        "provider": "Google Antigravity",
        "short_desc": "Antigravity CLI sign-in or Gemini API key",
        "description": "Antigravity terminal CLI — hỗ trợ headless -p, JSON/stream-json output, conversation resume và ACP.",
        "default_model": "",
        "suggested_models": ["gemini-4-neon-high", "gemini-4-neon-medium", "gemini-4-carbon-high", "gemini-4-hydrogen-high"],
        "primary_env_key": "GEMINI_API_KEY",
        "env_keys": ["GEMINI_API_KEY", "GOOGLE_API_KEY"],
        "base_url_env_key": "",
        "auth_paths": [
            str(HOME_DIR / ".gemini/antigravity"),
            str(HOME_DIR / ".gemini/antigravity-cli"),
        ],
        "login_cmd": "agy",
        "supports_resume": True,
        "supports_json": True,
        "install_cmd": "agy install",
        "docs_url": "https://antigravity.google",
    },
    {
        "id": "gemini_local",
        "kind": "cli",
        "label": "Gemini CLI",
        "icon": "GM",
        "brand_svg": "/assets/brands/gemini-color.svg",
        "binaries": ["gemini"],
        "provider": "Google",
        "short_desc": "Google account OAuth or Gemini API key",
        "description": "Google Gemini CLI (@google/gemini-cli) — headless -p với --output-format json & session resume.",
        "default_model": "",
        "suggested_models": ["gemini-2.5-pro", "gemini-2.5-flash", "gemini-2.5-flash-lite"],
        "primary_env_key": "GEMINI_API_KEY",
        "env_keys": ["GEMINI_API_KEY", "GOOGLE_API_KEY"],
        "base_url_env_key": "GOOGLE_GEMINI_BASE_URL",
        "auth_paths": [
            str(HOME_DIR / ".gemini/oauth_creds.json"),
            str(HOME_DIR / ".gemini/google_accounts.json"),
            str(HOME_DIR / ".gemini/settings.json"),
        ],
        "login_cmd": "gemini",
        "supports_resume": True,
        "supports_json": True,
        "install_cmd": "source /Volumes/WD_BLACK/System/Scripts/wd_black_env.sh && npm install -g @google/gemini-cli",
        "docs_url": "https://github.com/google-gemini/gemini-cli",
    },
    {
        "id": "claude_local",
        "kind": "cli",
        "label": "Claude Code",
        "icon": "CC",
        "brand_svg": "/assets/brands/claude-color.svg",
        "binaries": ["claude"],
        "provider": "Anthropic",
        "short_desc": "Claude subscription or Anthropic API key",
        "description": "Anthropic Claude Code CLI — headless -p + --output-format json, hỗ trợ --resume, plan mode & ANTHROPIC_BASE_URL.",
        "default_model": "",
        "suggested_models": ["sonnet", "opus", "haiku"],
        "primary_env_key": "ANTHROPIC_API_KEY",
        "env_keys": ["ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"],
        "base_url_env_key": "ANTHROPIC_BASE_URL",
        "auth_paths": [
            str(HOME_DIR / ".claude/.credentials.json"),
            str(HOME_DIR / ".claude.json"),
            str(HOME_DIR / ".claude"),
        ],
        "login_cmd": "claude login",
        "supports_resume": True,
        "supports_json": True,
        "install_cmd": "source /Volumes/WD_BLACK/System/Scripts/wd_black_env.sh && npm install -g @anthropic-ai/claude-code",
        "docs_url": "https://docs.anthropic.com/en/docs/claude-code",
    },
    {
        "id": "codex_local",
        "kind": "cli",
        "label": "OpenAI Codex",
        "icon": "CX",
        "brand_svg": "/assets/brands/codex-color.svg",
        "binaries": ["codex"],
        "provider": "OpenAI",
        "short_desc": "ChatGPT subscription or OpenAI API key",
        "description": "OpenAI Codex CLI — chạy non-interactive qua `codex exec --json` với sandbox & workspace scoping.",
        "default_model": "gpt-6.3-astra",
        "suggested_models": ["gpt-6.3-astra", "gpt-6.2-astra", "gpt-6.2-sol", "gpt-6-astra", "gpt-6.1-sol", "gpt-6-sol", "gpt-6-luna"],
        "primary_env_key": "OPENAI_API_KEY",
        "env_keys": ["OPENAI_API_KEY", "CODEX_API_KEY"],
        "base_url_env_key": "OPENAI_BASE_URL",
        "auth_paths": [
            str(HOME_DIR / ".codex/auth.json"),
            str(HOME_DIR / ".codex/config.toml"),
        ],
        "login_cmd": "codex login",
        "supports_resume": True,
        "supports_json": True,
        "install_cmd": "source /Volumes/WD_BLACK/System/Scripts/wd_black_env.sh && npm install -g @openai/codex",
        "docs_url": "https://github.com/openai/codex",
    },
    {
        "id": "opencode_local",
        "kind": "cli",
        "label": "OpenCode",
        "icon": "OC",
        "brand_svg": "/assets/brands/opencode-logo-dark-square.svg",
        "binaries": ["opencode"],
        "provider": "Multi-provider",
        "short_desc": "Multi-provider terminal coding agent",
        "description": "OpenCode CLI — hỗ trợ nhiều provider (Anthropic, OpenAI, Gemini, OpenRouter) qua `opencode run --format json`.",
        "default_model": "",
        "suggested_models": ["anthropic/claude-sonnet-4-5", "openai/gpt-5", "google/gemini-2.5-pro"],
        "primary_env_key": "OPENROUTER_API_KEY",
        "env_keys": ["OPENROUTER_API_KEY", "ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GEMINI_API_KEY"],
        "base_url_env_key": "",
        "auth_paths": [
            str(HOME_DIR / ".local/share/opencode/auth.json"),
            str(HOME_DIR / ".config/opencode"),
        ],
        "login_cmd": "opencode auth login",
        "supports_resume": False,
        "supports_json": True,
        "install_cmd": "source /Volumes/WD_BLACK/System/Scripts/wd_black_env.sh && npm install -g opencode-ai",
        "docs_url": "https://github.com/anomalyco/opencode",
    },
    {
        "id": "cursor_local",
        "kind": "cli",
        "label": "Cursor Agent",
        "icon": "CU",
        "brand_svg": "/assets/brands/cursor-dark.svg",
        "binaries": ["agent", "cursor-agent"],
        "provider": "Cursor",
        "short_desc": "Cursor account or Cursor API key",
        "description": "Cursor Agent CLI (`agent` / `cursor-agent`) — headless -p + --output-format json.",
        "default_model": "",
        "suggested_models": ["auto", "sonnet-4", "gpt-5"],
        "primary_env_key": "CURSOR_API_KEY",
        "env_keys": ["CURSOR_API_KEY"],
        "base_url_env_key": "",
        "auth_paths": [
            str(HOME_DIR / ".cursor"),
        ],
        "login_cmd": "agent login",
        "supports_resume": False,
        "supports_json": True,
        "install_cmd": "curl https://cursor.com/install -fsS | bash",
        "docs_url": "https://docs.cursor.com/cli",
    },
    {
        "id": "ollama_local",
        "kind": "cli",
        "label": "Ollama",
        "icon": "OL",
        "brand_svg": "",
        "binaries": ["ollama"],
        "provider": "Local / Offline",
        "short_desc": "Local model server on WD_BLACK",
        "description": "Chạy model local qua Ollama (`ollama run <model>`) — lưu weights tại `/Volumes/WD_BLACK/System/Caches/ollama`.",
        "default_model": "",
        "suggested_models": ["qwen2.5-coder:7b", "llama3.2", "deepseek-r1:8b"],
        "primary_env_key": "OLLAMA_HOST",
        "env_keys": ["OLLAMA_HOST"],
        "base_url_env_key": "OLLAMA_HOST",
        "auth_paths": [],
        "login_cmd": "ollama serve",
        "supports_resume": False,
        "supports_json": False,
        "install_cmd": "brew install ollama  # export OLLAMA_MODELS=/Volumes/WD_BLACK/System/Caches/ollama",
        "docs_url": "https://ollama.com",
    },
    {
        "id": "custom_cli",
        "kind": "cli",
        "label": "Custom CLI",
        "icon": "SH",
        "brand_svg": "",
        "binaries": [],
        "provider": "Custom Process",
        "short_desc": "Any terminal CLI with {prompt} template",
        "description": "Kết nối bất kỳ CLI hoặc script local nào bằng template lệnh (vd: `llm -m {model} {prompt}`).",
        "default_model": "",
        "suggested_models": [],
        "primary_env_key": "",
        "env_keys": [],
        "base_url_env_key": "",
        "auth_paths": [],
        "login_cmd": "",
        "supports_resume": False,
        "supports_json": False,
        "install_cmd": "",
        "docs_url": "",
    },
    # ── Built-in Direct AI API Providers (API Key / HTTP REST, no local CLI needed) ──
    {
        "id": "openai_api",
        "kind": "api",
        "protocol": "openai",
        "base_url": "https://api.openai.com/v1",
        "label": "OpenAI API",
        "icon": "OA",
        "brand_svg": "/assets/brands/codex-color.svg",
        "binaries": [],
        "provider": "OpenAI",
        "short_desc": "Gắn OPENAI_API_KEY (GPT-4.1, GPT-4o, o3, o4-mini)",
        "description": "Kết nối trực tiếp OpenAI REST API bằng API key — không cần cài CLI trên máy, hỗ trợ streaming & tự lấy danh sách model.",
        "default_model": "gpt-4.1-mini",
        "suggested_models": ["gpt-4.1", "gpt-4.1-mini", "gpt-4o", "o4-mini", "o3"],
        "primary_env_key": "OPENAI_API_KEY",
        "env_keys": ["OPENAI_API_KEY"],
        "auth_paths": [],
        "login_cmd": "",
        "supports_resume": False,
        "supports_json": True,
        "install_cmd": "",
        "docs_url": "https://platform.openai.com/api-keys",
    },
    {
        "id": "anthropic_api",
        "kind": "api",
        "protocol": "anthropic",
        "base_url": "https://api.anthropic.com/v1",
        "label": "Anthropic API",
        "icon": "AN",
        "brand_svg": "/assets/brands/claude-color.svg",
        "binaries": [],
        "provider": "Anthropic",
        "short_desc": "Gắn ANTHROPIC_API_KEY (Claude Sonnet / Opus / Haiku)",
        "description": "Kết nối trực tiếp Anthropic Messages API bằng API key — hỗ trợ streaming, thinking & thống kê token.",
        "default_model": "claude-sonnet-4-5",
        "suggested_models": ["claude-sonnet-4-5", "claude-opus-4-1", "claude-3-7-sonnet-latest", "claude-3-5-haiku-latest"],
        "primary_env_key": "ANTHROPIC_API_KEY",
        "env_keys": ["ANTHROPIC_API_KEY"],
        "auth_paths": [],
        "login_cmd": "",
        "supports_resume": False,
        "supports_json": True,
        "install_cmd": "",
        "docs_url": "https://console.anthropic.com/settings/keys",
    },
    {
        "id": "gemini_api",
        "kind": "api",
        "protocol": "gemini",
        "base_url": "https://generativelanguage.googleapis.com/v1beta",
        "label": "Google Gemini API",
        "icon": "GA",
        "brand_svg": "/assets/brands/gemini-color.svg",
        "binaries": [],
        "provider": "Google AI Studio",
        "short_desc": "Gắn GEMINI_API_KEY (Gemini 2.5 Pro / Flash)",
        "description": "Kết nối trực tiếp Google AI Studio / Gemini REST API bằng API key — không cần OAuth CLI.",
        "default_model": "gemini-2.5-flash",
        "suggested_models": ["gemini-2.5-pro", "gemini-2.5-flash", "gemini-2.5-flash-lite"],
        "primary_env_key": "GEMINI_API_KEY",
        "env_keys": ["GEMINI_API_KEY", "GOOGLE_API_KEY"],
        "auth_paths": [],
        "login_cmd": "",
        "supports_resume": False,
        "supports_json": True,
        "install_cmd": "",
        "docs_url": "https://aistudio.google.com/apikey",
    },
    {
        "id": "openrouter_api",
        "kind": "api",
        "protocol": "openai",
        "base_url": "https://openrouter.ai/api/v1",
        "label": "OpenRouter",
        "icon": "OR",
        "brand_svg": "",
        "binaries": [],
        "provider": "OpenRouter (Multi-AI)",
        "short_desc": "1 API key dùng 200+ model (Claude, GPT, DeepSeek, Qwen…)",
        "description": "Kết nối OpenRouter gateway — dùng 1 key duy nhất để gọi hầu hết mọi model AI (Claude, GPT, Gemini, DeepSeek, Llama, Qwen).",
        "default_model": "anthropic/claude-sonnet-4.5",
        "suggested_models": [
            "anthropic/claude-sonnet-4.5",
            "openai/gpt-4.1",
            "google/gemini-2.5-pro",
            "deepseek/deepseek-r1",
            "qwen/qwen3-coder",
        ],
        "primary_env_key": "OPENROUTER_API_KEY",
        "env_keys": ["OPENROUTER_API_KEY"],
        "auth_paths": [],
        "login_cmd": "",
        "supports_resume": False,
        "supports_json": True,
        "install_cmd": "",
        "docs_url": "https://openrouter.ai/keys",
    },
    {
        "id": "deepseek_api",
        "kind": "api",
        "protocol": "openai",
        "base_url": "https://api.deepseek.com/v1",
        "label": "DeepSeek API",
        "icon": "DS",
        "brand_svg": "",
        "binaries": [],
        "provider": "DeepSeek",
        "short_desc": "Gắn DEEPSEEK_API_KEY (DeepSeek V3 / R1 Reasoner)",
        "description": "Kết nối trực tiếp DeepSeek API — hỗ trợ deepseek-chat & deepseek-reasoner (streaming reasoning).",
        "default_model": "deepseek-chat",
        "suggested_models": ["deepseek-chat", "deepseek-reasoner"],
        "primary_env_key": "DEEPSEEK_API_KEY",
        "env_keys": ["DEEPSEEK_API_KEY"],
        "auth_paths": [],
        "login_cmd": "",
        "supports_resume": False,
        "supports_json": True,
        "install_cmd": "",
        "docs_url": "https://platform.deepseek.com/api_keys",
    },
    {
        "id": "groq_api",
        "kind": "api",
        "protocol": "openai",
        "base_url": "https://api.groq.com/openai/v1",
        "label": "Groq API",
        "icon": "GQ",
        "brand_svg": "",
        "binaries": [],
        "provider": "Groq",
        "short_desc": "Gắn GROQ_API_KEY (Llama 3.3, Qwen, DeepSeek siêu nhanh)",
        "description": "Kết nối Groq Cloud API siêu tốc độ cho các model open-weight (Llama, Qwen, DeepSeek).",
        "default_model": "llama-3.3-70b-versatile",
        "suggested_models": ["llama-3.3-70b-versatile", "qwen-qwq-32b", "deepseek-r1-distill-llama-70b"],
        "primary_env_key": "GROQ_API_KEY",
        "env_keys": ["GROQ_API_KEY"],
        "auth_paths": [],
        "login_cmd": "",
        "supports_resume": False,
        "supports_json": True,
        "install_cmd": "",
        "docs_url": "https://console.groq.com/keys",
    },
    {
        "id": "xai_api",
        "kind": "api",
        "protocol": "openai",
        "base_url": "https://api.x.ai/v1",
        "label": "xAI (Grok)",
        "icon": "XA",
        "brand_svg": "",
        "binaries": [],
        "provider": "xAI",
        "short_desc": "Gắn XAI_API_KEY (Grok 3 / Grok 3 Mini)",
        "description": "Kết nối trực tiếp xAI API (Grok) bằng API key qua chuẩn OpenAI-compatible.",
        "default_model": "grok-3-mini",
        "suggested_models": ["grok-3", "grok-3-mini"],
        "primary_env_key": "XAI_API_KEY",
        "env_keys": ["XAI_API_KEY"],
        "auth_paths": [],
        "login_cmd": "",
        "supports_resume": False,
        "supports_json": True,
        "install_cmd": "",
        "docs_url": "https://console.x.ai",
    },
]

# Quick presets for the "+ Add AI / API Key" modal (built-in or custom OpenAI/Anthropic/Gemini/Local/CLI)
API_PROVIDER_PRESETS: list[dict[str, Any]] = [
    {
        "id": "openai_compat",
        "label": "OpenAI-Compatible (Custom / Proxy)",
        "provider": "Custom API",
        "kind": "api",
        "protocol": "openai",
        "base_url": "https://api.openai.com/v1",
        "default_model": "gpt-4.1-mini",
        "key_placeholder": "sk-...",
        "docs_url": "",
        "hint": "Dùng cho LiteLLM, NewAPI, OneAPI, Cloudflare AI Gateway, vLLM, hoặc bất kỳ proxy OpenAI-compatible nào.",
    },
    {
        "id": "anthropic_compat",
        "label": "Anthropic-Compatible API",
        "provider": "Anthropic Proxy",
        "kind": "api",
        "protocol": "anthropic",
        "base_url": "https://api.anthropic.com/v1",
        "default_model": "claude-sonnet-4-5",
        "key_placeholder": "sk-ant-...",
        "docs_url": "https://docs.anthropic.com",
        "hint": "Kết nối Claude API hoặc endpoint tương thích Anthropic Messages (/v1/messages).",
    },
    {
        "id": "gemini_compat",
        "label": "Google Gemini REST API",
        "provider": "Google Gemini",
        "kind": "api",
        "protocol": "gemini",
        "base_url": "https://generativelanguage.googleapis.com/v1beta",
        "default_model": "gemini-2.5-flash",
        "key_placeholder": "AIza...",
        "docs_url": "https://aistudio.google.com/apikey",
        "hint": "Kết nối Google AI Studio hoặc proxy tương thích Gemini generateContent.",
    },
    {
        "id": "mistral",
        "label": "Mistral AI",
        "provider": "Mistral",
        "kind": "api",
        "protocol": "openai",
        "base_url": "https://api.mistral.ai/v1",
        "default_model": "mistral-large-latest",
        "key_placeholder": "Mistral API key",
        "docs_url": "https://console.mistral.ai/api-keys",
        "hint": "Codestral, Mistral Large, Devstral qua OpenAI-compatible API.",
    },
    {
        "id": "moonshot",
        "label": "Moonshot / Kimi",
        "provider": "Moonshot AI",
        "kind": "api",
        "protocol": "openai",
        "base_url": "https://api.moonshot.ai/v1",
        "default_model": "kimi-k2-0711-preview",
        "key_placeholder": "sk-...",
        "docs_url": "https://platform.moonshot.ai",
        "hint": "Kimi K2 & Moonshot models (có thể đổi sang api.moonshot.cn nếu dùng key CN).",
    },
    {
        "id": "zhipu",
        "label": "Zhipu / GLM (Z.AI)",
        "provider": "Zhipu AI",
        "kind": "api",
        "protocol": "openai",
        "base_url": "https://api.z.ai/api/paas/v4",
        "default_model": "glm-4.5",
        "key_placeholder": "Zhipu / Z.AI API key",
        "docs_url": "https://open.bigmodel.cn",
        "hint": "GLM-4.5 / GLM-4-Plus (có thể đổi sang open.bigmodel.cn/api/paas/v4).",
    },
    {
        "id": "qwen",
        "label": "Qwen / Alibaba DashScope",
        "provider": "Alibaba Cloud",
        "kind": "api",
        "protocol": "openai",
        "base_url": "https://dashscope-intl.aliyuncs.com/compatible-mode/v1",
        "default_model": "qwen3-coder-plus",
        "key_placeholder": "sk-...",
        "docs_url": "https://dashscope.console.aliyun.com",
        "hint": "Qwen3 Coder / Qwen Max qua DashScope OpenAI-compatible.",
    },
    {
        "id": "together",
        "label": "Together AI",
        "provider": "Together",
        "kind": "api",
        "protocol": "openai",
        "base_url": "https://api.together.xyz/v1",
        "default_model": "meta-llama/Llama-3.3-70B-Instruct-Turbo",
        "key_placeholder": "Together API key",
        "docs_url": "https://api.together.ai/settings/api-keys",
        "hint": "Open-weight models host trên Together AI.",
    },
    {
        "id": "perplexity",
        "label": "Perplexity (Sonar)",
        "provider": "Perplexity",
        "kind": "api",
        "protocol": "openai",
        "base_url": "https://api.perplexity.ai",
        "default_model": "sonar-pro",
        "key_placeholder": "pplx-...",
        "docs_url": "https://www.perplexity.ai/settings/api",
        "hint": "Sonar & Sonar Pro có tìm kiếm web trực tiếp.",
    },
    {
        "id": "lmstudio",
        "label": "LM Studio (Local Server)",
        "provider": "Local / LM Studio",
        "kind": "api",
        "protocol": "openai",
        "base_url": "http://127.0.0.1:1234/v1",
        "default_model": "local-model",
        "key_placeholder": "(Không bắt buộc cho local)",
        "docs_url": "https://lmstudio.ai/docs/api",
        "hint": "Kết nối LM Studio local server trên Mac (API key để trống được).",
    },
    {
        "id": "ollama_openai",
        "label": "Ollama OpenAI API (Local)",
        "provider": "Local / Ollama",
        "kind": "api",
        "protocol": "openai",
        "base_url": "http://127.0.0.1:11434/v1",
        "default_model": "qwen2.5-coder:7b",
        "key_placeholder": "(Không bắt buộc cho local)",
        "docs_url": "https://ollama.com",
        "hint": "Gọi Ollama qua HTTP `/v1/chat/completions` có streaming & tự fetch model.",
    },
    {
        "id": "custom_local_cli",
        "label": "Custom Local CLI (aider / qwen / llm / script…)",
        "provider": "Local CLI",
        "kind": "cli",
        "protocol": "",
        "base_url": "",
        "default_model": "",
        "command_template": "llm -m {model} {prompt}",
        "key_placeholder": "API key (tuỳ chọn)",
        "docs_url": "",
        "hint": "Gắn thêm bất kỳ AI CLI nào trên máy bằng command template `{prompt}`, `{model}`, `{cwd}`.",
    },
]

ADAPTER_MAP: dict[str, dict[str, Any]] = {a["id"]: a for a in ADAPTER_SPECS}


# ── Env & Persistence Helpers ────────────────────────────────

_BLOCKED_CLI_ENV_KEYS: frozenset[str] = frozenset({
    "SF_MCP_BROKER_TOKEN",
    "SF_MCP_BROKER_URL",
    "SF_DASHBOARD_PASSWORD",
    "SF_DASHBOARD_SESSION_SECRET",
    "SF_PREVIEW_SIGNING_SECRET",
    "TELEGRAM_SESSION_STRING",
    "TELEGRAM_API_HASH",
    "TELEGRAM_API_ID",
    "TELEGRAM_BOT_TOKEN",
    "TELEGRAM_SESSION_FILE",
    "GMAIL_REFRESH_TOKEN",
    "GMAIL_CLIENT_SECRET",
    "GMAIL_ACCESS_TOKEN",
})


def _build_env(
    env_overrides: dict[str, str] | None = None,
    adapter_id: str = "",
    cwd: Path | str | None = None,
) -> dict[str, str]:
    env = dict(os.environ)
    for _secret_var in _BLOCKED_CLI_ENV_KEYS:
        env.pop(_secret_var, None)
    existing_path = env.get("PATH", "")
    parts = [p for p in EXTRA_BIN_DIRS if p] + [p for p in existing_path.split(":") if p]
    seen: set[str] = set()
    deduped = []
    for p in parts:
        if p not in seen:
            seen.add(p)
            deduped.append(p)
    env["PATH"] = ":".join(deduped)

    # Paperclip headless CLI env hygiene
    term = (env.get("TERM") or "").strip().lower()
    if not term or term in ("dumb", "vt100"):
        env["TERM"] = "xterm-256color"
    env.setdefault("COLORTERM", "truecolor")
    env["NO_BROWSER"] = "1"
    env.pop("NO_COLOR", None)
    if adapter_id == "gemini_local":
        env.setdefault("GEMINI_CLI_TRUST_WORKSPACE", "true")
    elif adapter_id == "claude_local":
        env.pop("CLAUDECODE", None)

    # Enforce WD_BLACK cache destinations if mounted
    if WD_BLACK_SYSTEM.is_dir():
        env.setdefault("NPM_CONFIG_PREFIX", str(WD_BLACK_SYSTEM / "Environments/npm-global"))
        env.setdefault("NPM_CONFIG_CACHE", str(WD_BLACK_SYSTEM / "Caches/npm_cache"))
        env.setdefault("OLLAMA_MODELS", str(WD_BLACK_SYSTEM / "Caches/ollama"))
        tmp_dir = WD_BLACK_SYSTEM / "Temp"
        if tmp_dir.is_dir():
            env.setdefault("TMPDIR", str(tmp_dir))

    # Isolate worktree CLI subprocesses from launchd's live repo SF_ROOT
    if cwd is not None:
        try:
            rcwd = Path(cwd).resolve()
            if (rcwd / "dashboard" / "server.py").is_file():
                env["SF_ROOT"] = str(rcwd)
            else:
                env.pop("SF_ROOT", None)
        except OSError:
            env.pop("SF_ROOT", None)

    if env_overrides:
        for k, v in env_overrides.items():
            k_clean = str(k).strip()
            if k_clean in _BLOCKED_CLI_ENV_KEYS:
                continue
            if k_clean and v is not None and v != MASK_SENTINEL:
                env[k_clean] = str(v)
    return env


_CONFIG_CACHE_LOCK = threading.Lock()
_CONFIG_CACHE: dict[str, Any] = {"path": "", "mtime_ns": -1, "size": -1, "data": None}
_RUNS_CACHE_LOCK = threading.Lock()
_RUNS_CACHE: dict[str, Any] = {"path": "", "mtime_ns": -1, "size": -1, "data": None}
_WHICH_CACHE_LOCK = threading.Lock()
_WHICH_CACHE: dict[tuple[str, str], tuple[float, str | None]] = {}
_WHICH_CACHE_TTL = 30.0
_OLLAMA_CACHE_LOCK = threading.Lock()
_OLLAMA_CACHE: dict[str, tuple[float, bool, list[str]]] = {}
_OLLAMA_CACHE_TTL = 20.0
_LIST_ADAPTERS_CACHE_LOCK = threading.Lock()
_LIST_ADAPTERS_CACHE: dict[str, Any] = {
    "ts": 0.0,
    "cfg_sig": None,
    "runs_sig": None,
    "path_env": "",
    "base_payload": None,
}
_LIST_ADAPTERS_CACHE_TTL = 15.0


def _invalidate_adapters_cache() -> None:
    with _LIST_ADAPTERS_CACHE_LOCK:
        _LIST_ADAPTERS_CACHE["base_payload"] = None
        _LIST_ADAPTERS_CACHE["ts"] = 0.0


def _cached_which(binary: str, path_str: str | None) -> str | None:
    key = (binary, path_str or "")
    now = time.monotonic()
    with _WHICH_CACHE_LOCK:
        hit = _WHICH_CACHE.get(key)
        if hit and (now - hit[0]) < _WHICH_CACHE_TTL:
            return hit[1]
    found = shutil.which(binary, path=path_str)
    with _WHICH_CACHE_LOCK:
        _WHICH_CACHE[key] = (now, found)
        if len(_WHICH_CACHE) > 256:
            _WHICH_CACHE.clear()
    return found


def _load_config() -> dict[str, Any]:
    try:
        st = CONFIG_PATH.stat()
    except OSError:
        return {"default_adapter": "", "adapters": {}, "custom_adapters": []}
    p_str = str(CONFIG_PATH)
    with _CONFIG_CACHE_LOCK:
        if (
            _CONFIG_CACHE["data"] is not None
            and _CONFIG_CACHE["path"] == p_str
            and _CONFIG_CACHE["mtime_ns"] == st.st_mtime_ns
            and _CONFIG_CACHE["size"] == st.st_size
        ):
            return json.loads(_CONFIG_CACHE["raw"])
    try:
        raw = CONFIG_PATH.read_text(encoding="utf-8")
        data = json.loads(raw)
        if isinstance(data, dict):
            data.setdefault("adapters", {})
            data.setdefault("default_adapter", "")
            if not isinstance(data.get("custom_adapters"), list):
                data["custom_adapters"] = []
            norm_raw = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
            with _CONFIG_CACHE_LOCK:
                _CONFIG_CACHE.update({
                    "path": p_str,
                    "mtime_ns": st.st_mtime_ns,
                    "size": st.st_size,
                    "data": True,
                    "raw": norm_raw,
                })
            return data
    except Exception:
        pass
    return {"default_adapter": "", "adapters": {}, "custom_adapters": []}


def _normalize_custom_spec(raw: dict[str, Any]) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    aid = str(raw.get("id") or "").strip()
    if not aid or aid in ADAPTER_MAP:
        return None
    kind = "api" if str(raw.get("kind") or "api").strip().lower() == "api" else "cli"
    label = str(raw.get("label") or aid).strip()[:80]
    provider = str(raw.get("provider") or ("Custom API" if kind == "api" else "Custom CLI")).strip()[:60]
    icon = str(raw.get("icon") or (label[:2].upper() if len(label) >= 2 else "AI")).strip()[:3].upper()
    protocol = normalize_protocol(raw.get("protocol")) if kind == "api" else ""
    base_url = str(raw.get("base_url") or "").strip().rstrip("/") if kind == "api" else ""
    primary_env_key = str(raw.get("primary_env_key") or "").strip()
    env_keys_raw = raw.get("env_keys") if isinstance(raw.get("env_keys"), list) else []
    env_keys = [str(k).strip() for k in env_keys_raw if str(k).strip()]
    if primary_env_key and primary_env_key not in env_keys:
        env_keys.insert(0, primary_env_key)
    default_model = _sanitize_model_name(raw.get("default_model"))
    suggested_raw = raw.get("suggested_models") if isinstance(raw.get("suggested_models"), list) else []
    suggested_models = [m for m in (_sanitize_model_name(x) for x in suggested_raw) if m]
    if default_model and default_model not in suggested_models:
        suggested_models.insert(0, default_model)
    return {
        "id": aid,
        "kind": kind,
        "custom": True,
        "protocol": protocol,
        "base_url": base_url,
        "label": label,
        "icon": icon,
        "brand_svg": str(raw.get("brand_svg") or "").strip(),
        "binaries": [str(b).strip() for b in (raw.get("binaries") or []) if str(b).strip()],
        "provider": provider,
        "short_desc": str(raw.get("short_desc") or (f"{protocol.upper()} API · {base_url}" if kind == "api" else "Custom local AI CLI")).strip(),
        "description": str(raw.get("description") or (f"Custom {protocol} HTTP AI connection ({base_url})" if kind == "api" else "Custom local CLI adapter")).strip(),
        "default_model": default_model,
        "suggested_models": suggested_models,
        "primary_env_key": primary_env_key,
        "env_keys": env_keys,
        "base_url_env_key": str(raw.get("base_url_env_key") or "").strip(),
        "auth_paths": [],
        "login_cmd": "",
        "supports_resume": False,
        "supports_json": kind == "api",
        "install_cmd": "",
        "docs_url": str(raw.get("docs_url") or "").strip(),
    }


def get_all_adapter_specs(cfg: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """Return built-in CLI/API adapters plus all user-created custom adapters."""
    loaded = cfg if cfg is not None else _load_config()
    specs: list[dict[str, Any]] = [dict(s, kind=s.get("kind", "cli"), custom=False) for s in ADAPTER_SPECS]
    seen = {s["id"] for s in specs}
    for raw in (loaded.get("custom_adapters") or []):
        norm = _normalize_custom_spec(raw)
        if norm and norm["id"] not in seen:
            seen.add(norm["id"])
            specs.append(norm)
    return specs


def get_adapter_spec(adapter_id: str, cfg: dict[str, Any] | None = None) -> dict[str, Any] | None:
    aid = str(adapter_id or "").strip()
    if not aid:
        return None
    if aid in ADAPTER_MAP:
        s = ADAPTER_MAP[aid]
        return dict(s, kind=s.get("kind", "cli"), custom=False)
    loaded = cfg if cfg is not None else _load_config()
    for raw in (loaded.get("custom_adapters") or []):
        if isinstance(raw, dict) and str(raw.get("id") or "").strip() == aid:
            return _normalize_custom_spec(raw)
    return None


def _resolve_api_credentials(
    spec: dict[str, Any],
    adapter_cfg: dict[str, Any],
    env: dict[str, str],
) -> tuple[str, str, str, str]:
    """Return `(protocol, base_url, api_key, key_source)` for a `kind=='api'` adapter."""
    protocol = normalize_protocol(adapter_cfg.get("protocol") or spec.get("protocol") or "openai")
    base_url = str(adapter_cfg.get("base_url") or spec.get("base_url") or "").strip().rstrip("/")
    cfg_key = str(adapter_cfg.get("api_key") or "").strip()
    if cfg_key and cfg_key != MASK_SENTINEL:
        return protocol, base_url, cfg_key, "config"
    # Check env_overrides and host env for spec env_keys
    env_overrides = adapter_cfg.get("env_overrides") or {}
    for k in spec.get("env_keys", []):
        ov = str(env_overrides.get(k) or "").strip()
        if ov and ov != MASK_SENTINEL:
            return protocol, base_url, ov, "config"
    for k in spec.get("env_keys", []):
        ev = str(env.get(k) or "").strip()
        if ev and ev != MASK_SENTINEL:
            return protocol, base_url, ev, "env"
    if base_url and is_local_base_url(base_url):
        return protocol, base_url, "", "local"
    return protocol, base_url, "", ""


def _atomic_write_secret_text(target_path: Path, text: str) -> None:
    target_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = target_path.with_suffix(f".json.tmp.{os.getpid()}.{threading.get_ident()}")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, target_path)
    try:
        os.chmod(target_path, 0o600)
    except OSError:
        pass


def _save_config(cfg: dict[str, Any]) -> None:
    _atomic_write_secret_text(CONFIG_PATH, json.dumps(cfg, ensure_ascii=False, indent=2))
    with _CONFIG_CACHE_LOCK:
        _CONFIG_CACHE["data"] = None
    _invalidate_adapters_cache()


def _load_runs() -> list[dict[str, Any]]:
    try:
        st = RUNS_PATH.stat()
    except OSError:
        return []
    p_str = str(RUNS_PATH)
    with _RUNS_CACHE_LOCK:
        if (
            _RUNS_CACHE["data"] is not None
            and _RUNS_CACHE["path"] == p_str
            and _RUNS_CACHE["mtime_ns"] == st.st_mtime_ns
            and _RUNS_CACHE["size"] == st.st_size
        ):
            return list(_RUNS_CACHE["data"])
    try:
        data = json.loads(RUNS_PATH.read_text(encoding="utf-8"))
        if isinstance(data, list):
            trimmed = data[:MAX_RUN_HISTORY]
            with _RUNS_CACHE_LOCK:
                _RUNS_CACHE.update({
                    "path": p_str,
                    "mtime_ns": st.st_mtime_ns,
                    "size": st.st_size,
                    "data": trimmed,
                })
            return list(trimmed)
    except Exception:
        pass
    return []


_RUN_HISTORY_SECRET_RES = (
    re.compile(r"(sfmb_[A-Za-z0-9_-]{16,}|sk-[A-Za-z0-9_\-]{12,}|AIza[0-9A-Za-z_\-]{20,}|gh[pousr]_[A-Za-z0-9]{16,}|Bearer\s+[A-Za-z0-9._\-]{16,})", re.IGNORECASE),
    re.compile(r"\b(?:ya29\.[A-Za-z0-9._\-]{16,}|1//[A-Za-z0-9._\-]{16,}|GOCSPX-[A-Za-z0-9._\-]{10,})\b"),
    re.compile(r"\b\d{6,15}:[A-Za-z0-9_-]{25,80}\b"),
    re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]{0,4096}?-----END [A-Z0-9 ]*PRIVATE KEY-----"),
)


def _redact_run_text(text: Any) -> Any:
    if not isinstance(text, str) or not text:
        return text
    out = text
    for pat in _RUN_HISTORY_SECRET_RES:
        out = pat.sub("[REDACTED]", out)
    return out


def _sanitize_run_entry_for_disk(entry: dict[str, Any]) -> dict[str, Any]:
    clean = dict(entry)
    for field in ("reply", "raw_stdout", "raw_stderr", "error", "command_preview", "prompt"):
        if field in clean and isinstance(clean[field], str):
            clean[field] = _redact_run_text(clean[field])
    if isinstance(clean.get("reply"), str):
        clean["reply"] = _truncate_head_tail(clean["reply"], MAX_OUTPUT_CHARS)
    return clean


def _validate_cli_executable(binary_or_cmd: str, args: list[str] | None = None) -> tuple[bool, str]:
    try:
        from connectors.mcp_probe import validate_stdio_command  # noqa: PLC0415
    except ImportError:  # pragma: no cover
        from .connectors.mcp_probe import validate_stdio_command  # type: ignore[no-redef]
    return validate_stdio_command(binary_or_cmd, args or [])


def _append_run(entry: dict[str, Any]) -> None:
    sanitized = _sanitize_run_entry_for_disk(entry)
    with _LOCK:
        runs = _load_runs()
        runs.insert(0, sanitized)
        runs = runs[:MAX_RUN_HISTORY]
        serialized = json.dumps(runs, ensure_ascii=False, separators=(",", ":"))
        try:
            _atomic_write_secret_text(RUNS_PATH, serialized)
            try:
                os.chmod(RUNS_PATH, 0o600)
            except OSError:
                pass
            st = RUNS_PATH.stat()
            with _RUNS_CACHE_LOCK:
                _RUNS_CACHE.update({
                    "path": str(RUNS_PATH),
                    "mtime_ns": st.st_mtime_ns,
                    "size": st.st_size,
                    "data": list(runs),
                })
        except OSError as exc:
            with _RUNS_CACHE_LOCK:
                _RUNS_CACHE["data"] = None
            try:
                print(
                    f"[cli_adapters] warning: failed to persist run history ({RUNS_PATH}): {exc}",
                    file=sys.stderr,
                )
            except Exception:
                pass
    _invalidate_adapters_cache()


def _mask_env_dict(env_overrides: dict[str, str] | None) -> dict[str, str]:
    masked: dict[str, str] = {}
    for k, v in (env_overrides or {}).items():
        vs = str(v or "")
        if SECRET_KEY_RE.search(k) and vs:
            masked[k] = MASK_SENTINEL
        elif _URL_CRED_RE.search(vs):
            masked[k] = _mask_url_creds(vs)
        else:
            masked[k] = vs
    return masked


def _mask_headers_dict(headers: dict[str, str] | None) -> dict[str, str]:
    masked: dict[str, str] = {}
    for k, v in (headers or {}).items():
        vs = str(v or "")
        if SECRET_KEY_RE.search(k) and vs:
            masked[k] = MASK_SENTINEL
        elif _URL_CRED_RE.search(vs):
            masked[k] = _mask_url_creds(vs)
        else:
            masked[k] = vs
    return masked


def _resolve_binary(spec: dict[str, Any], adapter_cfg: dict[str, Any], env: dict[str, str]) -> str | None:
    if spec.get("kind") == "api":
        return None

    override = (adapter_cfg.get("binary_override") or "").strip()
    if override:
        ok_bin, _ = _validate_cli_executable(override, [])
        if not ok_bin:
            return None
        p = Path(override).expanduser()
        if p.is_file() and os.access(p, os.X_OK):
            return str(p)
        found = _cached_which(override, env.get("PATH"))
        if found:
            ok_found, _ = _validate_cli_executable(found, [])
            if ok_found:
                return found

    if spec["id"] == "custom_cli" or (spec.get("custom") and spec.get("kind") == "cli"):
        tpl = (adapter_cfg.get("command_template") or "").strip()
        if tpl:
            try:
                toks = shlex.split(tpl)
                if toks:
                    p = Path(toks[0]).expanduser()
                    if p.is_file() and os.access(p, os.X_OK):
                        return str(p)
                    return _cached_which(toks[0], env.get("PATH"))
            except ValueError:
                return None
        return None

    for name in spec.get("binaries", []):
        found = _cached_which(name, env.get("PATH"))
        if found:
            return found
    return None


_VERSION_CACHE_TTL_SECONDS = 300.0
_VERSION_CACHE_LOCK = threading.Lock()
_VERSION_CACHE: dict[tuple[str, float], tuple[float, str, str]] = {}


def _probe_version(binary_path: str, env: dict[str, str]) -> tuple[str, str]:
    """Return (version_text, warning_text), cached for 5m per (binary_path, mtime)."""
    try:
        mtime = os.path.getmtime(binary_path)
    except OSError:
        mtime = 0.0
    cache_key = (binary_path, mtime)
    now_mono = time.monotonic()
    with _VERSION_CACHE_LOCK:
        cached = _VERSION_CACHE.get(cache_key)
        if cached and (now_mono - cached[0]) < _VERSION_CACHE_TTL_SECONDS:
            return cached[1], cached[2]

    try:
        res = subprocess.run(
            [binary_path, "--version"],
            capture_output=True,
            text=True,
            timeout=4,
            env=env,
        )
        strip_ansi = lambda s: re.sub(r"\x1b\[[0-9;]*[a-zA-Z]", "", s or "").strip()
        out = strip_ansi(res.stdout)
        err = strip_ansi(res.stderr)
        combined = out or err
        first_line = ""
        for line in combined.splitlines():
            clean = line.strip()
            low = clean.lower()
            if not clean or low.startswith(("error", "please fix", "warning", "failed")):
                continue
            first_line = clean[:80]
            break
        if res.returncode == 0 and first_line:
            result = (first_line, "")
        else:
            warn_msg = (err or out).splitlines()[0][:180] if (err or out) else f"exit code {res.returncode}"
            result = (first_line if res.returncode == 0 else "", warn_msg)
    except subprocess.TimeoutExpired:
        result = ("", "Timeout while reading --version")
    except Exception as exc:
        result = ("", str(exc)[:180])

    with _VERSION_CACHE_LOCK:
        _VERSION_CACHE[cache_key] = (now_mono, result[0], result[1])
    return result


def _check_ollama_daemon(env: dict[str, str]) -> tuple[bool, list[str]]:
    import ssrf_policy

    host = (env.get("OLLAMA_HOST") or "http://127.0.0.1:11434").rstrip("/")
    if not host.startswith("http"):
        host = f"http://{host}"
    now = time.monotonic()
    with _OLLAMA_CACHE_LOCK:
        hit = _OLLAMA_CACHE.get(host)
        if hit and (now - hit[0]) < _OLLAMA_CACHE_TTL:
            return hit[1], list(hit[2])
    result: tuple[bool, list[str]] = (False, [])
    try:
        target_url = f"{host}/api/tags"
        req = urllib.request.Request(target_url)
        with ssrf_policy.open_safe_url(
            req,
            timeout=0.6,
            allow_loopback=True,
            max_redirects=0,
            block_reserved_ports=True,
        ) as resp:
            data = json.loads(resp.read(2 * 1024 * 1024).decode("utf-8", errors="replace"))
            models = [m.get("name", "") for m in data.get("models", []) if m.get("name")]
            result = (True, models)
    except urllib.error.HTTPError as exc:
        try:
            exc.close()
        except Exception:
            pass
    except Exception:
        pass
    with _OLLAMA_CACHE_LOCK:
        _OLLAMA_CACHE[host] = (time.monotonic(), result[0], result[1])
    return result[0], list(result[1])


def _check_auth(
    spec: dict[str, Any],
    env: dict[str, str],
    acfg: dict[str, Any] | None = None,
) -> tuple[str, str, str]:
    """Inspect auth readiness without exposing secrets. Returns (status, billing_type, details)."""
    aid = spec["id"]
    if spec.get("kind") == "api":
        proto, base_url, api_key, key_source = _resolve_api_credentials(spec, acfg or {}, env)
        if not base_url:
            return "missing", "unconfigured", "Thiếu Base URL"
        if key_source == "config":
            return "ready", "api", f"API key đã gắn ({proto.upper()} · {base_url})"
        if key_source == "env":
            key_name = next((k for k in spec.get("env_keys", []) if env.get(k)), "ENV")
            return "ready", "api", f"API key từ env ({key_name})"
        if key_source == "local":
            return "ready", "local", f"Local HTTP endpoint ({base_url})"
        hint_key = spec.get("primary_env_key") or "API Key"
        return "missing", "unconfigured", f"Chưa gắn API key ({hint_key})"

    if aid == "ollama_local":
        up, models = _check_ollama_daemon(env)
        if up:
            return "ready", "local", f"Ollama daemon active ({len(models)} models)"
        return "missing", "local", "Ollama daemon not running (`ollama serve`)"

    if aid == "custom_cli" or (spec.get("custom") and spec.get("kind") == "cli"):
        env_sources = [k for k in spec.get("env_keys", []) if env.get(k)]
        if env_sources:
            return "ready", "api", f"API key ({', '.join(env_sources[:2])})"
        return "unknown", "custom", "Managed by custom CLI command"

    env_sources: list[str] = []
    for key in spec.get("env_keys", []):
        if env.get(key):
            env_sources.append(key)

    local_sources: list[str] = []
    for raw_path in spec.get("auth_paths", []):
        p = Path(raw_path).expanduser()
        try:
            if p.exists():
                local_sources.append(p.name)
        except PermissionError:
            local_sources.append(f"{p.name} (host)")

    if env_sources:
        return "ready", "api", f"API key ({', '.join(env_sources[:2])})"
    if local_sources:
        return "ready", "subscription", f"CLI login ({', '.join(local_sources[:2])})"

    hints = " / ".join(spec.get("env_keys", [])) or "local login"
    return "missing", "unconfigured", f"No CLI session or API key ({hints})"


def _factory_health_mod():
    scripts_dir = str(Path(__file__).resolve().parent.parent / "scripts")
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    import factory_health as _fh  # noqa: PLC0415
    return _fh


def _validate_cwd(raw_cwd: str | None) -> Path:
    if not raw_cwd:
        return SF_ROOT
    candidate = Path(raw_cwd)
    if not candidate.is_absolute():
        candidate = SF_ROOT / candidate
    resolved = candidate.resolve()
    vol_root = Path(os.environ.get("SF_STORAGE_VOLUME", "/Volumes/WD_BLACK"))
    ext_roots = list(_factory_health_mod().get_external_project_roots(SF_ROOT).values())
    allowed_roots = [
        SF_ROOT.resolve(),
        (vol_root / "System" / "Temp" / "sf-worktrees").resolve(),
        (vol_root / "System" / "Temp" / "sf-review-snapshots").resolve(),
        *ext_roots,
    ]
    inside_allowed = False
    for root in allowed_roots:
        try:
            resolved.relative_to(root)
            inside_allowed = True
            break
        except ValueError:
            continue
    if not inside_allowed:
        raise ValueError(f"Working directory must be inside {SF_ROOT} or approved WD_BLACK worktrees")
    if not resolved.is_dir():
        raise ValueError(f"Directory does not exist: {resolved}")
    return resolved


# ── Command Builder & Structured Output Parser ───────────────

_AGY_REVIEW_READONLY_SETTINGS = json.dumps(
    {
        "permissions": {
            "allow": [
                "read_file",
                "grep_search",
                "find_by_name",
                "list_dir",
                "view_file",
                "view_file_outline",
                "view_code_item",
            ]
        }
    },
    separators=(",", ":"),
)


def _cli_sandbox_disabled() -> bool:
    return str(os.environ.get("SF_DISABLE_CLI_SANDBOX") or "").strip().lower() in ("1", "true", "yes")


def _native_codex_provider(cfg: dict[str, Any], model: str) -> bool:
    """Use the signed-in ChatGPT account for native Astra when Seatbelt blocks 9Router."""
    from control_plane.sandbox import codex_uses_blocked_local_router

    env = {**os.environ, **(cfg.get("env_overrides") or {})}
    if model != CODEX_ASTRA_MODEL or not codex_uses_blocked_local_router(env):
        return False
    home = Path(env.get("CODEX_HOME") or HOME_DIR / ".codex")
    try:
        return json.loads((home / "auth.json").read_text()).get("auth_mode") == "chatgpt"
    except (OSError, ValueError, AttributeError):
        return False


def _mode_args(adapter_id: str, args: list[str], mode: str) -> list[str]:
    """An explicit chat mode owns permission and session flags, including on resume."""
    if not mode:
        return args
    if adapter_id in ("claude_local", "gemini_local"):
        # Consume split and equals forms. Older settings may include broad
        # grants or a resume target that no longer matches this chat turn.
        valued = {"--resume", "-r", "--model", "-m"}
        flags = {"--continue", "-c"}
        if adapter_id == "claude_local":
            valued.update({"--permission-mode", "--allowedTools", "--allowed-tools"})
            flags.update({"--dangerously-skip-permissions", "--allow-dangerously-skip-permissions"})
            if mode == "review":
                valued.add("--settings")
        else:
            valued.update({"--approval-mode", "--allowed-tools"})
            flags.update({"--yolo", "-y"})
        cleaned = []
        it = iter(args)
        for arg in it:
            key, sep, _ = arg.partition("=")
            if key in valued:
                if not sep:
                    next(it, None)
            elif key not in flags:
                cleaned.append(arg)
        return cleaned
    if adapter_id not in ("agy_local", "codex_local"):
        return args
    agy = adapter_id == "agy_local"
    valued = ({"--mode", "--settings", "--conversation", "--resume", "-r"} if agy
              else {"--sandbox", "-s", "--ask-for-approval", "-a", "--model", "-m"})
    if agy and mode != "review":
        valued.discard("--settings")  # Preserve configured restrictions outside the fixed read-only policy.
    flags = ({"--dangerously-skip-permissions", "--continue", "-c", "--disable-slash-commands"} if agy else {
        "--dangerously-bypass-approvals-and-sandbox", "--full-auto", "--approve-for-me", "--ephemeral",
    })
    cleaned = []
    it = iter(args)
    for arg in it:
        key, sep, _ = arg.partition("=")
        if arg == "--":
            cleaned.extend([arg, *it])
            break
        if key in valued:
            if not sep:
                next(it, None)
        elif key in flags or (not agy and arg.startswith(("-s", "-a", "-m"))):
            continue
        elif not agy and (key == "--config" or arg.startswith("-c")):
            if arg.startswith("-c") and len(arg) > 2:
                value = arg[2:].removeprefix("=")
            else:
                value = arg.split("=", 1)[1] if sep else next(it, "")
            config_key = value.partition("=")[0].strip().split(".", 1)[0].strip("\"'")
            if config_key not in ("sandbox_mode", "sandbox_workspace_write", "approval_policy", "model_provider", "model", "mcp_servers"):
                cleaned.extend(["-c", value])
        else:
            cleaned.append(arg)
    return cleaned


def _agy_mode_flags(mode: str, cfg: dict[str, Any], args: list[str]) -> list[str]:
    # AGY ignores --mode when --disable-slash-commands is present.
    if mode == "review":
        return ["--mode", "plan", "--settings", _AGY_REVIEW_READONLY_SETTINGS]
    if mode == "auto":
        return ["--mode", "auto"]
    if mode == "turbo":
        return ["--dangerously-skip-permissions"]
    if cfg.get("mode") and not any(a == "--mode" or a.startswith("--mode=") for a in args):
        return ["--mode", str(cfg["mode"])]
    return []


def _agy_git_read_rules(cwd: str) -> list[str]:
    """Grant exact read-only Git metadata, including audited hook text, never hook execution or config."""
    if not cwd:
        return []
    git = Path(cwd) / ".git"
    head = git / "HEAD"
    # AGY treats wildcards and parentheses in paths as permission syntax.
    if not git.is_absolute() or re.search(r"[(){}*?\[\]\\\x00-\x1f]", str(git)):
        return []
    rules = []
    try:
        if head.resolve(strict=True) != head or not head.is_file() or head.stat().st_nlink != 1:
            return []
        rules.append(f"read_file({head})")
        with head.open("rb") as f:
            line = f.read(1024)
        match = re.fullmatch(rb"ref: (refs/heads/[a-zA-Z0-9_./-]+)\r?\n?", line)
        if match:
            ref = git / match[1].decode("ascii")
            if (".." not in ref.parts and ref.resolve(strict=True) == ref
                    and ref.is_file() and ref.stat().st_nlink == 1):
                rules.append(f"read_file({ref})")
        # AGY inspects the repository security hook as metadata. Permit only the
        # exact regular file under this workspace. The sandbox still denies writes.
        for hook_name in ("pre-commit", "pre-push"):
            hook = git / "hooks" / hook_name
            if (hook.is_file() and not hook.is_symlink() and hook.stat().st_nlink == 1
                    and hook.resolve(strict=True) == hook):
                rules.append(f"read_file({hook})")
    except (OSError, RuntimeError):
        pass  # An unborn or packed branch has no loose ref.
    return rules


# Explicit allowlist: installing a new MCP tool must not auto-approve it.
_AGY_CHROME_AUTO_TOOLS = (
    "list_pages", "new_page", "select_page", "navigate_page", "close_page",
    "click", "drag", "fill", "fill_form", "hover", "press_key", "type_text",
    "take_screenshot", "take_snapshot", "wait_for", "resize_page",
)


def _resolve_chat_host_capabilities_safe(
    adapter_id: str,
    project_slug: str,
    *,
    readonly: bool,
    execution_mode: str,
    probe_mode: bool = False,
    verify_port: int | None = None,
) -> dict[str, Any]:
    empty = {
        "allow_docker_socket": False,
        "allow_docker_cli": False,
        "allow_chrome_mcp": False,
        "chrome_cdp_ports": [],
        "docker_policy_access": "disabled",
    }
    if probe_mode or readonly or verify_port is not None:
        return empty
    try:
        from control_plane import mcp_broker as _mb  # noqa: PLC0415
        return _mb.resolve_chat_host_capabilities(
            adapter_id,
            project_slug,
            readonly=readonly,
            execution_mode=execution_mode,
        )
    except Exception:
        return empty


def _agy_chat_broker_permissions(
    cmd: list[str],
    broker: Any,
    project_slug: str,
    mode: str,
    *,
    cwd: str = "",
    allow_docker_lifecycle: bool = False,
    allow_chrome: bool = False,
) -> None:
    """Merge local read grants with scoped MCP reads + optional Auto-mode Docker/Chrome grants."""
    if mode not in ("review", "auto"):
        return
    if mode == "auto" and any(a == "--settings" or a.startswith("--settings=") for a in cmd):
        return  # Keep operator-supplied restrictions intact.
    rules = _agy_git_read_rules(cwd) if mode == "auto" else []
    if broker is not None:
        caller = {"adapter_id": "agy_local", "project_slug": project_slug, "readonly": True}
        try:
            names = [str(spec["name"]) for spec in broker.list_tools_for_caller(caller)]
        except Exception:
            names = []
        rules.extend(f"mcp(sf-tool-broker/{name})" for name in names if re.fullmatch(r"[A-Za-z0-9_-]+", name))
    if mode == "auto" and broker is not None and (allow_chrome or allow_docker_lifecycle):
        allowed = set()
        if allow_docker_lifecycle:
            allowed.update(("sf_docker_start", "sf_docker_stop"))
        if allow_chrome:
            allowed.add("sf_chrome_open")
            allowed.update(f"chrome_{tool}" for tool in _AGY_CHROME_AUTO_TOOLS)
        try:
            advertised = broker.list_tools_for_caller({**caller, "readonly": False, "execution_mode": mode})
            available = {str(spec["name"]) for spec in advertised}
        except Exception:
            available = set()
        rules.extend(f"mcp(sf-tool-broker/{name})" for name in sorted(allowed & available))
    if not rules:
        return
    if mode == "review":
        idx = cmd.index("--settings") + 1
        settings = json.loads(_AGY_REVIEW_READONLY_SETTINGS)
        settings["permissions"]["allow"].extend(rules)
        cmd[idx] = json.dumps(settings, separators=(",", ":"))
    else:
        cmd.extend(["--settings", json.dumps({"permissions": {"allow": rules}}, separators=(",", ":"))])


def _chat_attachment_dirs(conv_key: str) -> list[str]:
    # Planning participants use "<conversation>:<slot>". Never grant another
    # conversation or a symlink target based on text pasted into a prompt.
    cid = conv_key.partition(":")[0]
    if not re.fullmatch(r"conv_[0-9]+_[a-f0-9]{8}", cid):
        return []
    path = WD_BLACK_SYSTEM / "Temp" / "sf-review-snapshots" / "chat-attachments" / cid
    return [str(path)] if path.resolve() == path else []


def _agy_frame(prompt: str) -> str:
    return json.dumps({"event": "user", "message": {"content": prompt}}, ensure_ascii=False) + "\n"


def build_command(
    adapter_id: str,
    binary_path: str,
    prompt: str,
    *,
    model: str = "",
    cwd: str = "",
    session_id: str = "",
    timeout_seconds: int = 90,
    adapter_cfg: dict[str, Any] | None = None,
    probe_mode: bool = False,
    readonly: bool = False,
    execution_mode: str = "",
) -> list[str]:
    cfg = adapter_cfg or {}
    if adapter_id == "agy_local":
        use_model, extra_args = _resolve_agy_model_and_extra_args(
            model,
            cfg,
            strict_extra_args=True,
        )
    else:
        extra_raw = (cfg.get("extra_args") or "").strip()
        try:
            extra_args = shlex.split(extra_raw) if extra_raw else []
        except ValueError as exc:
            raise ValueError(f"Invalid extra_args syntax: {exc}") from exc
        use_model = _sanitize_model_name(model) or _sanitize_model_name(cfg.get("default_model"))
    if use_model.startswith("-"):
        raise ValueError("Invalid model name: must not start with '-'")
    session_id = _sanitize_cli_session_id(session_id)
    eff_mode = normalize_execution_mode(execution_mode, readonly=readonly, probe_mode=probe_mode)
    is_ro = probe_mode or readonly or eff_mode == "review"
    extra_args = _mode_args(adapter_id, extra_args, eff_mode)
    if is_ro and extra_args:
        # Never allow extra_args to smuggle permission-bypass flags into read-only/review mode (P1.3)
        _RO_STRIP_FLAGS = {
            "--dangerously-skip-permissions",
            "--dangerously-bypass-approvals-and-sandbox",
            "--yolo",
            "-y",
        }
        extra_args = [
            a for a in extra_args
            if a not in _RO_STRIP_FLAGS and not a.startswith("--approval-mode=yolo")
        ]

    if adapter_id == "agy_local":
        cmd = [binary_path, "-p", prompt]
        has_output_fmt = any(a == "--output-format" or a.startswith("--output-format=") for a in extra_args)
        has_print_timeout = any(a == "--print-timeout" or a.startswith("--print-timeout=") for a in extra_args)
        if not has_output_fmt:
            # Use stream-json so live progress events (init, tool calls, text deltas, result)
            # stream immediately instead of staying silent until process exit.
            cmd += ["--output-format", "stream-json"]
        if not has_print_timeout:
            # Give agy's internal print-timeout +15s headroom so the Python/shim watchdog
            # owns termination cleanly at timeout_seconds without racing SIGTERM.
            cmd += ["--print-timeout", f"{int(timeout_seconds) + 15}s"]
        if use_model:
            cmd += ["--model", use_model]
        if session_id:
            extra_args = _strip_agy_session_flags(extra_args)
            cmd += ["--conversation", session_id]
        if probe_mode:
            cmd += ["--disable-slash-commands"]
        elif is_ro and not execution_mode:
            # Non-chat metadata evaluators process untrusted text without
            # interactive slash-command or skill expansion.
            cmd += ["--disable-slash-commands", "--settings", _AGY_REVIEW_READONLY_SETTINGS]
        else:
            cmd += _agy_mode_flags(eff_mode, cfg, extra_args)
        return cmd + extra_args

    if adapter_id == "gemini_local":
        cmd = [binary_path, "-p", prompt, "--output-format", "json"]
        if use_model:
            cmd += ["-m", use_model]
        if session_id:
            cmd += ["--resume", session_id]
        if is_ro:
            cmd += ["--approval-mode", "plan"]
        elif eff_mode == "turbo":
            cmd += ["--yolo"]
        return cmd + extra_args

    if adapter_id == "claude_local":
        cmd = [binary_path, "-p", prompt, "--output-format", "json"]
        if use_model:
            cmd += ["--model", use_model]
        if session_id:
            cmd += ["--resume", session_id]
        has_perm = any(a == "--permission-mode" or a.startswith("--permission-mode=") for a in extra_args)
        has_skip = "--dangerously-skip-permissions" in extra_args
        if is_ro:
            if not has_perm and not has_skip:
                cmd += ["--permission-mode", "plan"]
        elif eff_mode == "turbo":
            if not has_skip:
                cmd += ["--dangerously-skip-permissions"]
        elif eff_mode == "auto":
            if not has_perm and not has_skip:
                cmd += ["--permission-mode", "acceptEdits"]
        return cmd + extra_args

    if adapter_id == "codex_local":
        cmd = [binary_path, "exec", "--json"]
        use_model = use_model or CODEX_ASTRA_MODEL
        if _native_codex_provider(cfg, use_model):
            cmd += ["-c", 'model_provider="openai"']
        cmd += ["-m", use_model]
        if cwd:
            cmd += ["-C", cwd]
        has_sandbox = any(a in ("--sandbox", "-s") or a.startswith("--sandbox=") for a in extra_args)
        has_bypass = "--dangerously-bypass-approvals-and-sandbox" in extra_args
        if is_ro:
            if not has_sandbox and not has_bypass:
                cmd += ["--sandbox", "read-only"]
        elif eff_mode == "turbo":
            if not has_bypass:
                cmd += ["--dangerously-bypass-approvals-and-sandbox"]
        elif eff_mode == "auto":
            if not has_sandbox and not has_bypass:
                cmd += ["--sandbox", "workspace-write"]
        if "--skip-git-repo-check" not in extra_args and (is_ro or (cwd and not (Path(cwd) / ".git").exists())):
            cmd += ["--skip-git-repo-check"]
        if session_id:
            # -C and --sandbox belong to exec, before its resume subcommand.
            if "--" in extra_args:
                raise ValueError("Unexpected positional arguments for Codex resume")
            return cmd + extra_args + ["resume", session_id, "--", prompt]
        sep = [] if "--" in extra_args else ["--"]
        return cmd + extra_args + sep + [prompt]

    if adapter_id == "opencode_local":
        cmd = [binary_path, "run", "--format", "json"]
        if use_model:
            cmd += ["-m", use_model]
        sep = [] if "--" in extra_args else ["--"]
        return cmd + extra_args + sep + [prompt]

    if adapter_id == "cursor_local":
        cmd = [binary_path, "-p", prompt, "--output-format", "json"]
        if use_model:
            cmd += ["--model", use_model]
        return cmd + extra_args

    if adapter_id == "ollama_local":
        chosen = use_model or "llama3.2"
        return [binary_path, "run", chosen, prompt] + extra_args

    if adapter_id == "custom_cli" or adapter_id.startswith("custom_cli_"):
        tpl = (cfg.get("command_template") or "").strip()
        if not tpl:
            raise ValueError("Custom CLI chưa cấu hình Command Template (vd: `llm -m {model} {prompt}`)")
        try:
            tokens = shlex.split(tpl)
        except ValueError as exc:
            raise ValueError(f"Command Template không hợp lệ: {exc}") from exc
        if not tokens:
            raise ValueError("Command Template trống")
        cmd = []
        has_prompt_placeholder = False
        replacements = {"prompt": prompt, "model": use_model, "cwd": cwd}
        for tok in tokens:
            if "{prompt}" in tok:
                has_prompt_placeholder = True
            tok = _CUSTOM_CLI_PLACEHOLDER_RE.sub(lambda m: replacements[m.group(1)], tok)
            cmd.append(tok)
        cmd[0] = binary_path
        if not has_prompt_placeholder:
            cmd.append(prompt)
        return cmd + extra_args

    raise ValueError(f"Unknown adapter: {adapter_id}")


_PREVIEW_SECRET_RE = re.compile(
    r"(sfmb_[A-Za-z0-9_-]{16,}|sk-[A-Za-z0-9_\-]{12,}|AIza[0-9A-Za-z_\-]{20,}|gh[pousr]_[A-Za-z0-9]{16,}|Bearer\s+[A-Za-z0-9._\-]{16,})",
    re.IGNORECASE,
)


def format_command_preview(cmd: list[str], *, max_arg_chars: int = 120, max_total_chars: int = 480) -> str:
    """Build a compact, redacted CLI preview (never dumps 35KB prompts into ai-cli-runs.json)."""
    parts: list[str] = []
    for c in cmd:
        s = str(c)
        if len(s) > max_arg_chars:
            snippet = s[:64].replace("\n", " ").strip()
            s = f"{snippet}... <{len(s)} chars>"
        s = _PREVIEW_SECRET_RE.sub("[REDACTED]", s)
        s = _mask_url_creds(s)
        parts.append(shlex.quote(s))
    joined = " ".join(parts)
    if len(joined) > max_total_chars:
        return joined[: max_total_chars - 16] + " ... [truncated]"
    return joined


# Structured output & usage parsers are maintained in `adapters/parsing.py`
# and re-exported at the top of this facade for backward compatibility.


# ── Public API Functions (called by dashboard/server.py) ─────

def list_workspaces() -> list[dict[str, str]]:
    """Return Factory root + all existing project directories for cwd selector."""
    items = [{"id": "__root__", "label": "🏭 SoftwareFactory (Root)", "path": str(SF_ROOT)}]
    projects_dir = SF_ROOT / "projects"
    if projects_dir.is_dir():
        for cat in sorted(projects_dir.iterdir()):
            if not cat.is_dir() or cat.name.startswith("."):
                continue
            for proj in sorted(cat.iterdir()):
                if proj.is_dir() and not proj.name.startswith("."):
                    items.append({
                        "id": proj.name,
                        "label": f"📁 {cat.name}/{proj.name}",
                        "path": str(proj),
                    })
    for slug, ext_path in sorted(_factory_health_mod().get_external_project_roots(SF_ROOT).items()):
        items.append({
            "id": slug,
            "label": f"📁 external/{slug}",
            "path": str(ext_path),
        })
    return items


_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_MODEL_CACHE_TTL_SECONDS = 600
_MODEL_CACHE_LOCK = threading.Lock()
_MODEL_CACHE: dict[str, dict[str, Any]] = {}


def _strip_ansi_line(raw: str) -> str:
    no_ansi = _ANSI_ESCAPE_RE.sub("", raw or "")
    # Terminal spinners write "\r...text"; keep final visible segment
    if "\r" in no_ansi:
        no_ansi = no_ansi.split("\r")[-1]
    return no_ansi.strip()


def _discover_agy_models(binary_path: str, env: dict[str, str]) -> tuple[list[dict[str, Any]], str]:
    """Query `agy models` live from Antigravity CLI."""
    try:
        proc = subprocess.run(
            [binary_path, "models"],
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=15,
        )
        if proc.returncode != 0:
            return [], ""
        items: list[dict[str, Any]] = []
        seen: set[str] = set()
        for raw_line in (proc.stdout or "").splitlines():
            line = _strip_ansi_line(raw_line)
            if not line or line.lower().startswith("fetching ") or line.lower().startswith("available "):
                continue
            m = re.match(r"^([a-zA-Z0-9._:/-]+)\s{2,}(.+)$", line)
            if m:
                mid = m.group(1).strip()
                label = m.group(2).strip()
            else:
                parts = line.split()
                if not parts or not re.match(r"^[a-zA-Z0-9._:/-]+$", parts[0]):
                    continue
                mid = parts[0].strip()
                label = " ".join(parts[1:]).strip() or mid
            if mid and mid not in seen:
                seen.add(mid)
                items.append({"id": mid, "label": label, "source": "cli_live", "is_default": False})
        cli_default = items[0]["id"] if items else ""
        return items, cli_default
    except Exception:
        return [], ""


def _read_codex_config_models() -> tuple[str, list[dict[str, Any]]]:
    """Read default model from ~/.codex/config.toml and custom profile models from ~/.codex/*.config.toml."""
    codex_dir = HOME_DIR / ".codex"
    default_model = ""
    profile_items: list[dict[str, Any]] = []
    seen_ids: set[str] = set()

    cfg_path = codex_dir / "config.toml"
    if cfg_path.is_file():
        try:
            for line in cfg_path.read_text(encoding="utf-8", errors="replace").splitlines():
                stripped = line.strip()
                if stripped.startswith("["):
                    break  # stop at first TOML section (top-level model only)
                m = re.match(r'^model\s*=\s*"([^"]+)"', stripped)
                if m:
                    default_model = m.group(1).strip()
                    break
        except OSError:
            pass

    if codex_dir.is_dir():
        try:
            for pfile in sorted(codex_dir.glob("*.config.toml")):
                pname = pfile.name.replace(".config.toml", "")
                for line in pfile.read_text(encoding="utf-8", errors="replace").splitlines():
                    m = re.match(r'^model\s*=\s*"([^"]+)"', line.strip())
                    if m:
                        mid = m.group(1).strip()
                        if mid and mid not in seen_ids:
                            seen_ids.add(mid)
                            profile_items.append({
                                "id": mid,
                                "label": f"{mid} (profile: {pname})",
                                "source": "cli_profile",
                                "is_default": False,
                            })
                        break
        except OSError:
            pass

    return default_model, profile_items


def _discover_codex_models(binary_path: str, env: dict[str, str]) -> tuple[list[dict[str, Any]], str]:
    """Query `codex debug models` live JSON catalog + ~/.codex/config.toml default & profiles."""
    cli_default, profile_items = _read_codex_config_models()
    items: list[dict[str, Any]] = []
    seen: set[str] = set()

    try:
        proc = subprocess.run(
            [binary_path, "debug", "models"],
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=10,
        )
        if proc.returncode == 0 and (proc.stdout or "").strip():
            data = json.loads(proc.stdout)
            raw_models = data if isinstance(data, list) else (data.get("models") or data.get("data") or [])
            for entry in raw_models:
                if not isinstance(entry, dict):
                    continue
                if str(entry.get("visibility") or "").lower() == "hide":
                    continue
                slug = str(entry.get("slug") or entry.get("id") or "").strip()
                if not slug or slug in seen:
                    continue
                seen.add(slug)
                label = str(entry.get("display_name") or slug).strip()
                items.append({
                    "id": slug,
                    "label": label,
                    "source": "cli_live",
                    "is_default": bool(cli_default and slug == cli_default),
                })
    except Exception:
        pass

    # Prefer native Astra 6.3 default when ~/.codex/config.toml has no default or a legacy cx/* profile
    if (not cli_default or cli_default.lower().startswith("cx/")) and CODEX_ASTRA_MODEL in seen:
        cli_default = CODEX_ASTRA_MODEL

    # Ensure configured default model is included and marked default
    if cli_default:
        if cli_default not in seen:
            seen.add(cli_default)
            items.insert(0, {
                "id": cli_default,
                "label": cli_default,
                "source": "cli_config",
                "is_default": True,
            })
        else:
            for it in items:
                if it["id"] == cli_default:
                    it["is_default"] = True

    # Append custom profile models (e.g. cx/gpt-6.1-sol) if distinct
    for pi in profile_items:
        if pi["id"] not in seen:
            seen.add(pi["id"])
            items.append(pi)

    return items, cli_default


def _discover_opencode_models(binary_path: str, env: dict[str, str]) -> tuple[list[dict[str, Any]], str]:
    try:
        proc = subprocess.run(
            [binary_path, "models"],
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=8,
        )
        if proc.returncode != 0:
            return [], ""
        items: list[dict[str, Any]] = []
        seen: set[str] = set()
        for raw_line in (proc.stdout or "").splitlines():
            line = _strip_ansi_line(raw_line)
            if not line or "/" not in line:
                continue
            mid = line.split()[0].strip()
            if mid and mid not in seen:
                seen.add(mid)
                items.append({"id": mid, "label": mid, "source": "cli_live", "is_default": False})
        return items[:60], ""
    except Exception:
        return [], ""


def _discover_adapter_models(
    spec: dict[str, Any],
    binary_path: str | None,
    env: dict[str, str],
    acfg: dict[str, Any],
    *,
    force_refresh: bool = False,
) -> dict[str, Any]:
    """Return {items, models, cli_default_model, source, synced_at} with TTL caching + disk persistence."""
    aid = spec["id"]
    now_mono = time.monotonic()

    # 1. Fast in-memory TTL cache
    if not force_refresh:
        with _MODEL_CACHE_LOCK:
            cached = _MODEL_CACHE.get(aid)
        if cached and (now_mono - cached.get("_ts", 0.0)) < _MODEL_CACHE_TTL_SECONDS:
            return cached

    # 2. Disk-persisted CLI/API model cache (instant cold-start; refreshed explicitly or when empty)
    is_api = spec.get("kind") == "api"
    disk_cache = acfg.get("models_cache") if isinstance(acfg.get("models_cache"), dict) else None
    if not force_refresh and (binary_path or is_api) and disk_cache and disk_cache.get("items"):
        res = {
            "items": disk_cache["items"],
            "models": [it["id"] for it in disk_cache["items"] if isinstance(it, dict) and it.get("id")],
            "cli_default_model": str(disk_cache.get("cli_default_model") or spec.get("default_model") or ""),
            "source": "api_cache" if is_api else "cli_cache",
            "synced_at": str(disk_cache.get("synced_at") or ""),
            "_ts": now_mono,
        }
        with _MODEL_CACHE_LOCK:
            _MODEL_CACHE[aid] = res
        return res

    # 3. Live discovery from installed CLI or configured HTTP API (API live fetch only on explicit refresh)
    live_items: list[dict[str, Any]] = []
    cli_default = str(spec.get("default_model") or "")
    if is_api and force_refresh:
        proto, base_url, api_key, key_source = _resolve_api_credentials(spec, acfg, env)
        if base_url and (api_key or key_source == "local"):
            live_items, _ = discover_http_models(
                protocol=proto,
                base_url=base_url,
                api_key=api_key,
                extra_headers=acfg.get("extra_headers"),
                timeout_seconds=10.0,
            )
    elif binary_path:
        if aid == "agy_local":
            live_items, cli_default = _discover_agy_models(binary_path, env)
        elif aid == "codex_local":
            live_items, cli_default = _discover_codex_models(binary_path, env)
        elif aid == "ollama_local":
            _, ollama_models = _check_ollama_daemon(env)
            live_items = [{"id": m, "label": m, "source": "cli_live", "is_default": False} for m in ollama_models]
        elif aid == "opencode_local":
            live_items, cli_default = _discover_opencode_models(binary_path, env)

    if live_items:
        synced_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        res = {
            "items": live_items,
            "models": [it["id"] for it in live_items],
            "cli_default_model": cli_default or (live_items[0]["id"] if live_items else ""),
            "source": "api_live" if is_api else "cli_live",
            "synced_at": synced_at,
            "_ts": now_mono,
        }
        with _MODEL_CACHE_LOCK:
            _MODEL_CACHE[aid] = res
        try:
            with _LOCK:
                cfg = _load_config()
                entry = cfg.setdefault("adapters", {}).setdefault(aid, {})
                entry["models_cache"] = {
                    "items": live_items,
                    "cli_default_model": res["cli_default_model"],
                    "synced_at": synced_at,
                }
                _save_config(cfg)
        except Exception:
            pass
        return res

    # 4. If refresh failed but we have disk cache, retain disk cache instead of downgrading
    if disk_cache and disk_cache.get("items"):
        res = {
            "items": disk_cache["items"],
            "models": [it["id"] for it in disk_cache["items"] if isinstance(it, dict) and it.get("id")],
            "cli_default_model": str(disk_cache.get("cli_default_model") or spec.get("default_model") or ""),
            "source": "api_cache" if is_api else "cli_cache",
            "synced_at": str(disk_cache.get("synced_at") or ""),
            "_ts": now_mono,
        }
        with _MODEL_CACHE_LOCK:
            _MODEL_CACHE[aid] = res
        return res

    # 5. Static fallback from ADAPTER_SPECS
    fb = [
        {"id": m, "label": m, "source": "fallback", "is_default": bool(m == spec.get("default_model"))}
        for m in spec.get("suggested_models", [])
    ]
    res = {
        "items": fb,
        "models": [it["id"] for it in fb],
        "cli_default_model": str(spec.get("default_model") or ""),
        "source": "fallback",
        "synced_at": "",
        "_ts": now_mono,
    }
    with _MODEL_CACHE_LOCK:
        _MODEL_CACHE[aid] = res
    return res


def list_adapters(*, refresh_models: bool = False, include_runs: bool = True) -> dict[str, Any]:
    """Discover all local AI CLIs, direct HTTP AI API providers, and user custom connections."""
    try:
        cst = CONFIG_PATH.stat()
        cfg_sig = (str(CONFIG_PATH), cst.st_mtime_ns, cst.st_size)
    except OSError:
        cfg_sig = (str(CONFIG_PATH), -1, -1)
    path_env = os.environ.get("PATH", "")

    if not refresh_models:
        now = time.monotonic()
        with _LIST_ADAPTERS_CACHE_LOCK:
            base = _LIST_ADAPTERS_CACHE.get("base_payload")
            if (
                base is not None
                and _LIST_ADAPTERS_CACHE.get("cfg_sig") == cfg_sig
                and _LIST_ADAPTERS_CACHE.get("path_env") == path_env
                and (now - _LIST_ADAPTERS_CACHE.get("ts", 0.0)) < _LIST_ADAPTERS_CACHE_TTL
            ):
                runs = _load_runs()[:20] if include_runs else []
                return {**base, "recent_runs": runs}

    cfg = _load_config()
    runs = _load_runs() if include_runs else []

    default_adapter = cfg.get("default_adapter", "")
    specs = get_all_adapter_specs(cfg)

    # Pre-resolve binaries & env once; run cold --version probes in parallel
    prepared: list[tuple[dict[str, Any], dict[str, Any], dict[str, str], str | None]] = []
    probe_targets: list[tuple[str, str, dict[str, str]]] = []
    for spec in specs:
        aid = spec["id"]
        acfg = cfg.get("adapters", {}).get(aid, {})
        env = _build_env(acfg.get("env_overrides"), adapter_id=aid)
        binary_path = _resolve_binary(spec, acfg, env)
        prepared.append((spec, acfg, env, binary_path))
        if spec.get("kind", "cli") != "api" and binary_path and aid != "custom_cli" and not spec.get("custom"):
            probe_targets.append((aid, binary_path, env))

    version_map: dict[str, tuple[str, str]] = {}
    if len(probe_targets) > 1:
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=min(6, len(probe_targets))) as pool:
            futs = {aid: pool.submit(_probe_version, bp, env) for aid, bp, env in probe_targets}
            for aid, fut in futs.items():
                try:
                    version_map[aid] = fut.result()
                except Exception as exc:
                    version_map[aid] = ("", str(exc)[:180])
    elif len(probe_targets) == 1:
        aid, bp, env = probe_targets[0]
        version_map[aid] = _probe_version(bp, env)

    adapters_out: list[dict[str, Any]] = []
    installed_ids: list[str] = []
    cli_installed_count = 0
    api_configured_count = 0

    for spec, acfg, env, binary_path in prepared:
        aid = spec["id"]
        kind = spec.get("kind", "cli")
        is_api = kind == "api"

        version = ""
        version_warn = ""
        protocol = ""
        base_url = ""
        api_key_source = ""
        has_api_key = False

        if is_api:
            protocol, base_url, api_key, api_key_source = _resolve_api_credentials(spec, acfg, env)
            has_api_key = bool(api_key)
            installed = bool(base_url and (has_api_key or api_key_source == "local"))
            if installed:
                installed_ids.append(aid)
                api_configured_count += 1
        else:
            installed = bool(binary_path)
            if installed and binary_path:
                installed_ids.append(aid)
                cli_installed_count += 1
                if aid in version_map:
                    version, version_warn = version_map[aid]

        auth_status, billing_type, auth_details = _check_auth(spec, env, acfg=acfg)
        model_info = _discover_adapter_models(
            spec,
            binary_path if (installed and not is_api) else None,
            env,
            acfg,
            force_refresh=refresh_models,
        )
        models = list(model_info.get("models") or [])
        model_items = list(model_info.get("items") or [])

        saved_env = acfg.get("env_overrides") or {}
        env_key_status = [
            {
                "key": k,
                "has_saved": bool(saved_env.get(k)),
                "has_host_env": bool(os.environ.get(k)),
            }
            for k in spec.get("env_keys", [])
        ]

        last_test = acfg.get("last_test")
        if not installed:
            conn_state = "not_installed"
        elif last_test and last_test.get("status") == "pass":
            conn_state = "connected"
        elif last_test and last_test.get("status") == "warn":
            conn_state = "warn"
        elif last_test and last_test.get("status") == "fail":
            conn_state = "failed"
        else:
            conn_state = "installed"

        has_saved_api_key = bool((acfg.get("api_key") or "").strip())
        if not has_saved_api_key and is_api:
            for k in spec.get("env_keys", []):
                if (saved_env.get(k) or "").strip():
                    has_saved_api_key = True
                    break

        adapters_out.append({
            "id": aid,
            "kind": kind,
            "custom": bool(spec.get("custom", False)),
            "protocol": protocol,
            "base_url": base_url,
            "default_base_url": spec.get("base_url", ""),
            "base_url_env_key": spec.get("base_url_env_key", ""),
            "label": spec["label"],
            "icon": spec["icon"],
            "brand_svg": spec.get("brand_svg", ""),
            "provider": spec["provider"],
            "short_desc": spec.get("short_desc", ""),
            "description": spec["description"],
            "binaries": spec["binaries"],
            "primary_env_key": spec.get("primary_env_key", ""),
            "env_keys": list(spec.get("env_keys") or []),
            "env_key_status": env_key_status,
            "has_api_key": has_api_key,
            "api_key_source": api_key_source,
            "login_cmd": spec.get("login_cmd", ""),
            "installed": installed,
            "binary_path": binary_path or "",
            "version": version,
            "version_warning": version_warn,
            "auth_status": auth_status,
            "billing_type": billing_type,
            "auth_details": auth_details,
            "connection_state": conn_state,
            "available_models": models,
            "available_model_items": model_items,
            "cli_default_model": model_info.get("cli_default_model", "") or spec.get("default_model", ""),
            "models_source": model_info.get("source", "fallback"),
            "models_synced_at": model_info.get("synced_at", ""),
            "supports_resume": spec["supports_resume"],
            "supports_json": spec["supports_json"],
            "install_cmd": spec["install_cmd"],
            "docs_url": spec["docs_url"],
            "last_test": last_test,
            "config": {
                "binary_override": acfg.get("binary_override", ""),
                "default_model": acfg.get("default_model", ""),
                "extra_args": acfg.get("extra_args", ""),
                "timeout_seconds": _safe_int(acfg.get("timeout_seconds"), 90),
                "mode": acfg.get("mode", ""),
                "command_template": acfg.get("command_template", ""),
                "env_overrides": _mask_env_dict(acfg.get("env_overrides")),
                "protocol": acfg.get("protocol") or spec.get("protocol", ""),
                "base_url": acfg.get("base_url", ""),
                "api_key": MASK_SENTINEL if has_saved_api_key else "",
                "system_prompt": acfg.get("system_prompt", ""),
                "extra_headers": _mask_headers_dict(acfg.get("extra_headers")),
                "max_tokens": acfg.get("max_tokens"),
                "temperature": acfg.get("temperature"),
            },
        })

    if not default_adapter or default_adapter not in installed_ids:
        default_adapter = installed_ids[0] if installed_ids else "gemini_local"

    base_payload = {
        "ok": True,
        "default_adapter": default_adapter,
        "summary": {
            "total": len(adapters_out),
            "installed": len(installed_ids),
            "cli_installed": cli_installed_count,
            "api_configured": api_configured_count,
            "connected": sum(1 for a in adapters_out if a["connection_state"] == "connected"),
            "host": socket.gethostname(),
        },
        "adapters": adapters_out,
        "api_presets": API_PROVIDER_PRESETS,
        "workspaces": list_workspaces(),
    }
    with _LIST_ADAPTERS_CACHE_LOCK:
        _LIST_ADAPTERS_CACHE.update({
            "ts": time.monotonic(),
            "cfg_sig": cfg_sig,
            "path_env": path_env,
            "base_payload": base_payload,
        })
    return {
        **base_payload,
        "recent_runs": runs[:20] if include_runs else [],
    }


def _slugify_adapter_id(prefix: str, raw_name: str, existing_ids: set[str]) -> str:
    base = re.sub(r"[^a-z0-9]+", "_", str(raw_name or "").strip().lower()).strip("_")[:28]
    if not base:
        base = "ai"
    cand = f"{prefix}_{base}"
    if cand not in existing_ids:
        return cand
    i = 2
    while f"{cand}_{i}" in existing_ids:
        i += 1
    return f"{cand}_{i}"


def _parse_headers_input(raw: Any, prev_headers: dict[str, str] | None = None) -> dict[str, str]:
    prev = prev_headers or {}
    out: dict[str, str] = {}
    items: list[tuple[str, str]] = []
    if isinstance(raw, dict):
        items = [(str(k).strip(), str(v or "").strip()) for k, v in raw.items()]
    elif isinstance(raw, str):
        for line in raw.splitlines():
            s = line.strip()
            if not s or s.startswith("#"):
                continue
            sep = ":" if ":" in s else ("=" if "=" in s else "")
            if not sep:
                continue
            k, v = s.split(sep, 1)
            items.append((k.strip(), v.strip()))
    for k, v in items:
        if not k:
            continue
        if k in prev and (v == MASK_SENTINEL or v == _mask_url_creds(str(prev[k]))):
            out[k] = prev[k]
        elif v:
            out[k] = v
    return out


def create_custom_adapter(body: dict[str, Any]) -> dict[str, Any]:
    """Create a user-defined AI connection (direct HTTP API provider or custom local CLI)."""
    label = str(body.get("label") or body.get("name") or "").strip()
    if not label:
        return {"ok": False, "error": "Vui lòng nhập tên kết nối AI (vd: DeepSeek Proxy, LM Studio, Kimi K2)"}

    kind = "cli" if str(body.get("kind") or "api").strip().lower() == "cli" else "api"
    provider = str(body.get("provider") or ("Custom API" if kind == "api" else "Custom CLI")).strip()[:60]
    default_model = _sanitize_model_name(body.get("default_model"))
    docs_url = str(body.get("docs_url") or "").strip()

    with _LOCK:
        cfg = _load_config()
        existing_ids = {s["id"] for s in get_all_adapter_specs(cfg)}
        requested_id = str(body.get("id") or "").strip().lower()
        if requested_id and re.match(r"^[a-z0-9][a-z0-9_-]{1,40}$", requested_id) and requested_id not in existing_ids:
            aid = requested_id
        else:
            aid = _slugify_adapter_id("custom_api" if kind == "api" else "custom_cli", label, existing_ids)

        if default_model.startswith("-"):
            return {"ok": False, "error": "Invalid default_model: must not start with '-'"}
        acfg: dict[str, Any] = {
            "default_model": default_model,
            "timeout_seconds": max(MIN_TIMEOUT_SECONDS, min(MAX_TIMEOUT_SECONDS, _safe_int(body.get("timeout_seconds"), 90))),
        }

        if kind == "api":
            protocol = normalize_protocol(body.get("protocol") or "openai")
            try:
                base_url = validate_base_url(body.get("base_url"))
            except ValueError as exc:
                return {"ok": False, "error": str(exc)}

            api_key = str(body.get("api_key") or "").strip()
            env_key_name = str(body.get("primary_env_key") or "").strip()
            extra_headers = _parse_headers_input(body.get("extra_headers"))

            custom_spec = {
                "id": aid,
                "kind": "api",
                "custom": True,
                "protocol": protocol,
                "base_url": base_url,
                "label": label[:80],
                "icon": str(body.get("icon") or label[:2]).strip()[:3].upper() or "AI",
                "provider": provider,
                "short_desc": f"{protocol.upper()} API · {base_url}",
                "description": str(body.get("description") or f"Kết nối {protocol.upper()} HTTP AI ({base_url})").strip(),
                "default_model": default_model,
                "suggested_models": [default_model] if default_model else [],
                "primary_env_key": env_key_name or "API_KEY",
                "env_keys": [env_key_name] if env_key_name else [],
                "docs_url": docs_url,
            }
            acfg["protocol"] = protocol
            acfg["base_url"] = base_url
            if api_key and api_key != MASK_SENTINEL:
                acfg["api_key"] = api_key
            if extra_headers:
                acfg["extra_headers"] = extra_headers
            if body.get("system_prompt"):
                acfg["system_prompt"] = str(body.get("system_prompt") or "").strip()
        else:
            tpl = str(body.get("command_template") or "").strip()
            if not tpl:
                return {"ok": False, "error": "Vui lòng nhập Command Template (vd: `llm -m {model} {prompt}`)"}
            try:
                tpl_tokens = shlex.split(tpl)
            except ValueError as exc:
                return {"ok": False, "error": f"Command Template không hợp lệ: {exc}"}
            if not tpl_tokens:
                return {"ok": False, "error": "Command Template trống"}
            ok_tpl, err_tpl = _validate_cli_executable(tpl_tokens[0], tpl_tokens[1:])
            if not ok_tpl:
                return {"ok": False, "error": f"Command Template bị chặn: {err_tpl}"}

            env_key_name = str(body.get("primary_env_key") or "").strip()
            api_key = str(body.get("api_key") or "").strip()
            env_overrides: dict[str, str] = {}
            if isinstance(body.get("env_overrides"), dict):
                for k, v in body["env_overrides"].items():
                    kk, vv = str(k).strip(), str(v or "").strip()
                    if kk and vv and vv != MASK_SENTINEL:
                        env_overrides[kk] = vv
            if env_key_name and api_key and api_key != MASK_SENTINEL:
                env_overrides[env_key_name] = api_key

            custom_spec = {
                "id": aid,
                "kind": "cli",
                "custom": True,
                "label": label[:80],
                "icon": str(body.get("icon") or label[:2]).strip()[:3].upper() or "SH",
                "provider": provider,
                "short_desc": f"Custom CLI · {tpl[:48]}",
                "description": str(body.get("description") or f"Custom local CLI: {tpl}").strip(),
                "default_model": default_model,
                "suggested_models": [default_model] if default_model else [],
                "primary_env_key": env_key_name,
                "env_keys": [env_key_name] if env_key_name else [],
                "docs_url": docs_url,
            }
            acfg["command_template"] = tpl
            if body.get("binary_override"):
                bo = str(body.get("binary_override") or "").strip()
                ok_bo, err_bo = _validate_cli_executable(bo, [])
                if not ok_bo:
                    return {"ok": False, "error": f"Invalid binary_override: {err_bo}"}
                acfg["binary_override"] = bo
            if body.get("extra_args"):
                raw_extra = str(body.get("extra_args") or "").strip()
                try:
                    shlex.split(raw_extra)
                except ValueError as exc:
                    return {"ok": False, "error": f"Invalid extra_args syntax: {exc}"}
                acfg["extra_args"] = raw_extra
            if env_overrides:
                acfg["env_overrides"] = env_overrides

        cfg.setdefault("custom_adapters", []).append(custom_spec)
        cfg.setdefault("adapters", {})[aid] = acfg
        _save_config(cfg)
    with _MODEL_CACHE_LOCK:
        _MODEL_CACHE.pop(aid, None)

    return {"ok": True, "adapter_id": aid, "adapter": custom_spec}


def delete_custom_adapter(adapter_id: str) -> dict[str, Any]:
    aid = str(adapter_id or "").strip()
    if not aid:
        return {"ok": False, "error": "adapter_id is required"}
    if aid in ADAPTER_MAP:
        return {"ok": False, "error": f"Không thể xoá adapter mặc định ({aid})"}

    with _LOCK:
        cfg = _load_config()
        customs = cfg.get("custom_adapters") or []
        kept = [c for c in customs if not (isinstance(c, dict) and str(c.get("id") or "").strip() == aid)]
        if len(kept) == len(customs):
            return {"ok": False, "error": f"Custom adapter not found: {aid}"}
        cfg["custom_adapters"] = kept
        cfg.get("adapters", {}).pop(aid, None)
        if cfg.get("default_adapter") == aid:
            cfg["default_adapter"] = ""
        _save_config(cfg)
    with _MODEL_CACHE_LOCK:
        _MODEL_CACHE.pop(aid, None)

    return {"ok": True, "adapter_id": aid}


def fetch_adapter_models(body: dict[str, Any]) -> dict[str, Any]:
    """Fetch live model list for a single adapter (API `/models` or CLI model discovery)."""
    aid = str(body.get("adapter_id") or "").strip()
    with _LOCK:
        cfg = _load_config()
        spec = get_adapter_spec(aid, cfg) if aid else None
        acfg = dict(cfg.get("adapters", {}).get(aid, {})) if aid else {}

    # Allow previewing `/models` directly inside the Add Connection modal before saving
    if spec is None and body.get("base_url"):
        proto = normalize_protocol(body.get("protocol") or "openai")
        api_key = str(body.get("api_key") or "").strip()
        extra_headers = _parse_headers_input(body.get("extra_headers"))
        items, err = discover_http_models(
            protocol=proto,
            base_url=str(body.get("base_url") or ""),
            api_key=api_key,
            extra_headers=extra_headers,
            timeout_seconds=12.0,
        )
        if err and not items:
            return {"ok": False, "error": err, "models": [], "items": []}
        return {"ok": True, "models": [it["id"] for it in items], "items": items, "count": len(items)}

    if spec is None:
        return {"ok": False, "error": f"Unknown adapter: {aid}"}

    env = _build_env(acfg.get("env_overrides"), adapter_id=aid)
    if spec.get("kind") == "api":
        proto, base_url, api_key, key_source = _resolve_api_credentials(spec, acfg, env)
        if body.get("protocol"):
            proto = normalize_protocol(body.get("protocol"))
        if body.get("base_url"):
            base_url = str(body.get("base_url")).strip().rstrip("/")
        inline_key = str(body.get("api_key") or "").strip()
        if inline_key and inline_key != MASK_SENTINEL:
            api_key = inline_key
        extra_headers = acfg.get("extra_headers")
        if "extra_headers" in body:
            extra_headers = _parse_headers_input(body.get("extra_headers"), acfg.get("extra_headers"))

        items, err = discover_http_models(
            protocol=proto,
            base_url=base_url,
            api_key=api_key,
            extra_headers=extra_headers,
            timeout_seconds=12.0,
        )
        if err and not items:
            return {"ok": False, "adapter_id": aid, "error": err, "models": [], "items": []}
        synced_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        cache_entry = {
            "items": items,
            "models": [it["id"] for it in items],
            "cli_default_model": acfg.get("default_model") or spec.get("default_model") or (items[0]["id"] if items else ""),
            "source": "api_live",
            "synced_at": synced_at,
            "_ts": time.monotonic(),
        }
        with _MODEL_CACHE_LOCK:
            _MODEL_CACHE[aid] = cache_entry
        try:
            with _LOCK:
                c2 = _load_config()
                entry = c2.setdefault("adapters", {}).setdefault(aid, {})
                entry["models_cache"] = {
                    "items": items,
                    "cli_default_model": cache_entry["cli_default_model"],
                    "synced_at": synced_at,
                }
                _save_config(c2)
        except Exception:
            pass
        return {"ok": True, "adapter_id": aid, "models": [it["id"] for it in items], "items": items, "count": len(items)}

    binary_path = _resolve_binary(spec, acfg, env)
    info = _discover_adapter_models(spec, binary_path, env, acfg, force_refresh=True)
    return {
        "ok": True,
        "adapter_id": aid,
        "models": info.get("models") or [],
        "items": info.get("items") or [],
        "count": len(info.get("models") or []),
    }


def save_adapter_config(body: dict[str, Any]) -> dict[str, Any]:
    aid = (body.get("adapter_id") or "").strip()

    with _LOCK:
        cfg = _load_config()
        spec = get_adapter_spec(aid, cfg)
        if spec is None:
            return {"ok": False, "error": f"Unknown adapter: {aid}"}

        existing = cfg.setdefault("adapters", {}).get(aid, {})

        if "binary_override" in body:
            bo = str(body.get("binary_override") or "").strip()
            if bo:
                ok_bo, err_bo = _validate_cli_executable(bo, [])
                if not ok_bo:
                    return {"ok": False, "error": f"Invalid binary_override: {err_bo}"}
            existing["binary_override"] = bo
        if "default_model" in body:
            dm = _sanitize_model_name(body.get("default_model"))
            if dm.startswith("-"):
                return {"ok": False, "error": "Invalid default_model: must not start with '-'"}
            existing["default_model"] = dm
        if "extra_args" in body:
            raw_extra = str(body.get("extra_args") or "").strip()
            try:
                shlex.split(raw_extra)
            except ValueError as exc:
                return {"ok": False, "error": f"Invalid extra_args syntax: {exc}"}
            existing["extra_args"] = raw_extra
        if "timeout_seconds" in body:
            try:
                t = int(body.get("timeout_seconds") or 90)
                existing["timeout_seconds"] = max(MIN_TIMEOUT_SECONDS, min(MAX_TIMEOUT_SECONDS, t))
            except (TypeError, ValueError):
                return {"ok": False, "error": f"timeout_seconds must be an integer ({MIN_TIMEOUT_SECONDS}–{MAX_TIMEOUT_SECONDS})"}
        if "mode" in body:
            existing["mode"] = str(body.get("mode") or "").strip()
        if "command_template" in body:
            tpl = str(body.get("command_template") or "").strip()
            if tpl:
                try:
                    tpl_tokens = shlex.split(tpl)
                except ValueError as exc:
                    return {"ok": False, "error": f"Invalid command_template syntax: {exc}"}
                if tpl_tokens:
                    ok_tpl, err_tpl = _validate_cli_executable(tpl_tokens[0], tpl_tokens[1:])
                    if not ok_tpl:
                        return {"ok": False, "error": f"Disallowed command_template: {err_tpl}"}
            existing["command_template"] = tpl
        if "protocol" in body and spec.get("kind") == "api":
            existing["protocol"] = normalize_protocol(body.get("protocol"))
        if "base_url" in body and spec.get("kind") == "api":
            raw_url = str(body.get("base_url") or "").strip()
            if raw_url:
                try:
                    existing["base_url"] = validate_base_url(raw_url)
                except ValueError as exc:
                    return {"ok": False, "error": str(exc)}
            else:
                existing["base_url"] = ""
        if body.get("clear_api_key"):
            existing.pop("api_key", None)
            if isinstance(existing.get("env_overrides"), dict):
                for k in spec.get("env_keys", []):
                    existing["env_overrides"].pop(k, None)
        elif "api_key" in body:
            raw_key = str(body.get("api_key") or "").strip()
            if raw_key == MASK_SENTINEL:
                pass  # preserve existing stored secret
            elif raw_key:
                existing["api_key"] = raw_key
            else:
                existing.pop("api_key", None)
        if "system_prompt" in body:
            existing["system_prompt"] = str(body.get("system_prompt") or "").strip()
        if "extra_headers" in body:
            existing["extra_headers"] = _parse_headers_input(body.get("extra_headers"), existing.get("extra_headers"))
        if "max_tokens" in body:
            raw_mt = body.get("max_tokens")
            if raw_mt in (None, ""):
                existing.pop("max_tokens", None)
            else:
                try:
                    existing["max_tokens"] = max(64, min(262144, int(raw_mt)))
                except (TypeError, ValueError):
                    return {"ok": False, "error": "max_tokens must be an integer"}
        if "temperature" in body:
            raw_temp = body.get("temperature")
            if raw_temp in (None, ""):
                existing.pop("temperature", None)
            else:
                try:
                    existing["temperature"] = max(0.0, min(2.0, float(raw_temp)))
                except (TypeError, ValueError):
                    return {"ok": False, "error": "temperature must be a number (0–2)"}
        if "env_overrides" in body and isinstance(body["env_overrides"], dict):
            prev_env = existing.get("env_overrides") or {}
            merged: dict[str, str] = {}
            for k, v in body["env_overrides"].items():
                k_clean = str(k).strip()
                if not k_clean:
                    continue
                v_str = str(v or "")
                if k_clean in prev_env and (v_str == MASK_SENTINEL or v_str == _mask_url_creds(str(prev_env[k_clean]))):
                    merged[k_clean] = prev_env[k_clean]
                elif v_str:
                    merged[k_clean] = v_str
            existing["env_overrides"] = merged

        # Allow updating label/provider/base_url on user custom adapters
        if spec.get("custom"):
            for cspec in (cfg.get("custom_adapters") or []):
                if isinstance(cspec, dict) and str(cspec.get("id") or "").strip() == aid:
                    if body.get("label"):
                        cspec["label"] = str(body["label"]).strip()[:80]
                    if body.get("provider"):
                        cspec["provider"] = str(body["provider"]).strip()[:60]
                    if "protocol" in body and spec.get("kind") == "api":
                        cspec["protocol"] = existing.get("protocol") or cspec.get("protocol", "openai")
                    if "base_url" in body and spec.get("kind") == "api" and existing.get("base_url"):
                        cspec["base_url"] = existing["base_url"]
                        cspec["short_desc"] = f"{str(cspec.get('protocol', 'openai')).upper()} API · {existing['base_url']}"
                    if "default_model" in body:
                        cspec["default_model"] = existing.get("default_model", "")
                    break

        cfg["adapters"][aid] = existing
        if body.get("set_as_default"):
            cfg["default_adapter"] = aid
        _save_config(cfg)
        default_adapter_out = cfg.get("default_adapter", "")

    with _MODEL_CACHE_LOCK:
        _MODEL_CACHE.pop(aid, None)
    if aid == "agy_local":
        _AGY_POOL.shutdown()

    return {"ok": True, "adapter_id": aid, "default_adapter": default_adapter_out}


def test_environment(body: dict[str, Any]) -> dict[str, Any]:
    """
    Paperclip-style `testEnvironment()` preflight + optional live Hello Probe.
    Supports both local CLI adapters and direct HTTP AI API providers.
    """
    aid = (body.get("adapter_id") or "").strip()
    run_probe = bool(body.get("run_probe", True))
    model = _sanitize_model_name(body.get("model"))
    timeout_seconds = max(10, min(180, _safe_int(body.get("timeout_seconds"), 45)))

    with _LOCK:
        cfg = _load_config()
        spec = get_adapter_spec(aid, cfg)
        if spec is None:
            return {"ok": False, "error": f"Unknown adapter: {aid}"}
        acfg = cfg.get("adapters", {}).get(aid, {})

    env = _build_env(acfg.get("env_overrides"), adapter_id=aid)
    checks: list[dict[str, Any]] = []

    if spec.get("kind") == "api":
        proto, base_url, api_key, key_source = _resolve_api_credentials(spec, acfg, env)
        try:
            clean_url = validate_base_url(base_url)
            checks.append({
                "code": "endpoint_ok",
                "level": "info",
                "message": f"Endpoint ({proto.upper()}): {clean_url}",
                "hint": "",
            })
        except ValueError as exc:
            checks.append({
                "code": "endpoint_invalid",
                "level": "error",
                "message": str(exc),
                "hint": "Kiểm tra lại Base URL trong tab Connection & Auth.",
            })
            return _record_test_result(aid, "fail", checks, None)

        if api_key:
            src_label = "đã lưu trong Dashboard" if key_source == "config" else "từ biến môi trường host"
            checks.append({
                "code": "auth_ready",
                "level": "info",
                "message": f"API Key: sẵn sàng ({src_label})",
                "hint": "",
            })
        elif key_source == "local":
            checks.append({
                "code": "auth_local",
                "level": "info",
                "message": "Local HTTP server — không yêu cầu API key",
                "hint": "",
            })
        else:
            checks.append({
                "code": "auth_missing",
                "level": "error",
                "message": f"Chưa gắn API Key ({spec.get('primary_env_key') or 'API Key'}).",
                "hint": "Mở tab Connection & Auth để dán API key rồi bấm Save.",
            })
            return _record_test_result(aid, "fail", checks, None)

        chosen_model = (
            model
            or _sanitize_model_name(acfg.get("default_model"))
            or _sanitize_model_name(spec.get("default_model"))
        )
        if chosen_model.startswith("-"):
            checks.append({
                "code": "model_invalid",
                "level": "error",
                "message": "Invalid model name: must not start with '-'",
                "hint": "Chọn hoặc nhập tên model hợp lệ (không bắt đầu bằng dấu '-').",
            })
            return _record_test_result(aid, "fail", checks, None)
        if chosen_model:
            checks.append({
                "code": "model_ok",
                "level": "info",
                "message": f"Model: {chosen_model}",
                "hint": "",
            })
        else:
            checks.append({
                "code": "model_missing",
                "level": "warn",
                "message": "Chưa chọn Default Model.",
                "hint": "Bấm Fetch Models hoặc nhập tên model trước khi gửi prompt.",
            })

        probe_run = None
        if run_probe:
            probe_run = execute_prompt({
                "adapter_id": aid,
                "prompt": "Reply with exactly one word: PONG",
                "model": chosen_model,
                "timeout_seconds": timeout_seconds,
                "_probe_mode": True,
            })
            if probe_run.get("ok"):
                reply_preview = (probe_run.get("reply") or "").strip().replace("\n", " ")[:120]
                checks.append({
                    "code": "hello_probe_ok",
                    "level": "info",
                    "message": f"Live Probe OK ({probe_run.get('duration_ms')}ms): {reply_preview or '(empty reply)'}",
                    "hint": "",
                })
                overall_status = "pass"
            else:
                err_msg = probe_run.get("error") or "HTTP API probe failed"
                checks.append({
                    "code": "hello_probe_failed",
                    "level": "error",
                    "message": f"Live Probe failed: {err_msg}",
                    "hint": "Kiểm tra lại API Key, Base URL và tên Model trong tab Connection & Auth.",
                })
                overall_status = "fail"
        else:
            # Preflight: attempt lightweight /models check
            m_items, m_err = discover_http_models(
                protocol=proto,
                base_url=clean_url,
                api_key=api_key,
                extra_headers=acfg.get("extra_headers"),
                timeout_seconds=8.0,
            )
            if m_items:
                checks.append({
                    "code": "models_ok",
                    "level": "info",
                    "message": f"Đã kết nối /models ({len(m_items)} model khả dụng)",
                    "hint": "",
                })
                overall_status = "pass" if chosen_model else "warn"
            else:
                checks.append({
                    "code": "models_warn",
                    "level": "warn",
                    "message": f"Không lấy được /models ({m_err or 'endpoint không hỗ trợ /models'})",
                    "hint": "Một số proxy không bật /models; hãy bấm Run test để kiểm tra trực tiếp bằng PONG.",
                })
                overall_status = "warn"
        return _record_test_result(aid, overall_status, checks, probe_run)

    # 1. Binary check (Local CLI)
    binary_path = _resolve_binary(spec, acfg, env)
    if not binary_path:
        checks.append({
            "code": "binary_missing",
            "level": "error",
            "message": f"Không tìm thấy binary ({', '.join(spec['binaries']) or 'custom'}) trong PATH.",
            "hint": spec.get("install_cmd") or "Cài đặt CLI hoặc điền Binary Override trong Config.",
        })
        result = _record_test_result(aid, "fail", checks, None)
        return result

    version, version_warn = _probe_version(binary_path, env)
    checks.append({
        "code": "binary_found",
        "level": "warn" if version_warn else "info",
        "message": f"Binary: {binary_path}" + (f" ({version})" if version else ""),
        "hint": version_warn or "",
    })

    # 2. CWD check
    try:
        cwd_path = _validate_cwd(body.get("cwd"))
        checks.append({"code": "cwd_ok", "level": "info", "message": f"Workspace: {cwd_path}", "hint": ""})
    except ValueError as exc:
        checks.append({"code": "cwd_invalid", "level": "error", "message": str(exc), "hint": ""})
        return _record_test_result(aid, "fail", checks, None)

    # 3. Auth check
    auth_status, billing_type, auth_details = _check_auth(spec, env, acfg=acfg)
    checks.append({
        "code": f"auth_{auth_status}",
        "level": "info" if auth_status == "ready" else "warn",
        "message": f"Auth ({billing_type}): {auth_details}",
        "hint": "" if auth_status == "ready" else "Đăng nhập CLI trên terminal hoặc cấu hình API Key trong tab Connection & Auth.",
    })

    chosen_cli_model = (
        _resolve_agy_execution_model(model, acfg, spec.get("default_model"))
        if aid == "agy_local"
        else (
            model
            or _sanitize_model_name(acfg.get("default_model"))
            or _sanitize_model_name(spec.get("default_model"))
        )
    )
    if chosen_cli_model.startswith("-"):
        checks.append({
            "code": "model_invalid",
            "level": "error",
            "message": "Invalid model name: must not start with '-'",
            "hint": "Chọn hoặc nhập tên model hợp lệ (không bắt đầu bằng dấu '-').",
        })
        return _record_test_result(aid, "fail", checks, None)

    # 4. Live Hello Probe
    probe_run = None
    overall_status = "pass"
    if run_probe:
        probe_run = execute_prompt({
            "adapter_id": aid,
            "prompt": "Reply with exactly one word: PONG",
            "model": model,
            "cwd": str(cwd_path),
            "timeout_seconds": timeout_seconds,
            "_probe_mode": True,
        })
        if probe_run.get("ok"):
            reply_preview = (probe_run.get("reply") or "").strip().replace("\n", " ")[:120]
            checks.append({
                "code": "hello_probe_ok",
                "level": "info",
                "message": f"Live Probe OK ({probe_run.get('duration_ms')}ms): {reply_preview or '(empty reply)'}",
                "hint": "",
            })
            overall_status = "pass"
        else:
            err_msg = probe_run.get("error") or (probe_run.get("raw_stderr") or "")[:220] or f"Exit code {probe_run.get('exit_code')}"
            checks.append({
                "code": "hello_probe_failed",
                "level": "error",
                "message": f"Live Probe failed: {err_msg}",
                "hint": "Kiểm tra đăng nhập CLI trên terminal hoặc xem Raw Stderr bên dưới.",
            })
            overall_status = "fail"
    else:
        overall_status = "warn" if auth_status != "ready" or version_warn else "pass"

    return _record_test_result(aid, overall_status, checks, probe_run)


def _record_test_result(
    aid: str,
    status: str,
    checks: list[dict[str, Any]],
    probe_run: dict[str, Any] | None,
) -> dict[str, Any]:
    tested_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    summary = {
        "status": status,
        "tested_at": tested_at,
        "duration_ms": probe_run.get("duration_ms") if probe_run else None,
        "checks": checks,
    }
    with _LOCK:
        cfg = _load_config()
        acfg = cfg.setdefault("adapters", {}).setdefault(aid, {})
        acfg["last_test"] = summary
        _save_config(cfg)

    return {
        "ok": status != "fail",
        "adapter_id": aid,
        "status": status,
        "tested_at": tested_at,
        "checks": checks,
        "probe": probe_run,
    }


def _truncate_head_tail(text: str, limit: int = 20_000) -> str:
    if len(text) <= limit:
        return text
    head = int(limit * 0.4)
    tail = limit - head - 40
    return f"{text[:head]}\n\n... [truncated {len(text) - limit} chars] ...\n\n{text[-tail:]}"


def resolve_effective_timeout(
    adapter_id: str,
    *,
    default_seconds: int = 240,
    min_seconds: int = MIN_TIMEOUT_SECONDS,
    max_seconds: int = MAX_TIMEOUT_SECONDS,
) -> int:
    """Resolve effective timeout for chat/planning turns, respecting higher user config."""
    configured = 0
    if adapter_id:
        with _LOCK:
            cfg = _load_config()
            acfg = cfg.get("adapters", {}).get(adapter_id, {})
        try:
            configured = int(acfg.get("timeout_seconds") or 0)
        except (TypeError, ValueError):
            configured = 0
    chosen = max(int(default_seconds), configured)
    return max(int(min_seconds), min(int(max_seconds), chosen))


class _BoundedStreamCapture:
    """Memory-bounded line capture preserving header lines + rolling tail bytes.

    Prevents unbounded RAM growth during 3-6+ hour streaming runs while preserving
    initial protocol headers (`init`/`thread.started`) and final `result`/`agent_message`.
    """

    def __init__(self, *, max_bytes: int = MAX_STDOUT_CAPTURE_BYTES, keep_head_lines: int = 16) -> None:
        self.max_bytes = max(1024, int(max_bytes))
        self.keep_head_lines = max(0, int(keep_head_lines))
        self._lock = threading.Lock()
        self._head: list[str] = []
        self._tail: collections.deque[str] = collections.deque()
        self._tail_bytes = 0
        self.line_count = 0
        self.truncated = False

    def append(self, line: str) -> None:
        with self._lock:
            self.line_count += 1
            if len(self._head) < self.keep_head_lines:
                self._head.append(line)
                return
            b = len(line.encode("utf-8", errors="replace"))
            self._tail.append(line)
            self._tail_bytes += b
            while self._tail and self._tail_bytes > self.max_bytes and len(self._tail) > 1:
                dropped = self._tail.popleft()
                self._tail_bytes -= len(dropped.encode("utf-8", errors="replace"))
                self.truncated = True

    def getvalue(self) -> str:
        with self._lock:
            if not self._tail:
                return "".join(self._head)
            return "".join(self._head) + "".join(self._tail)

    def __bool__(self) -> bool:
        with self._lock:
            return self.line_count > 0


def _resolve_default_max_wall_seconds() -> float | None:
    """Return default max total runtime ceiling (8h), or None if unlimited (SF_CLI_MAX_WALL_SECONDS=0)."""
    raw = os.environ.get("SF_CLI_MAX_WALL_SECONDS", "").strip()
    if raw:
        try:
            val = float(raw)
            if val <= 0:
                return None
            return min(float(MAX_WALL_SECONDS), max(60.0, val))
        except ValueError:
            pass
    return float(DEFAULT_MAX_WALL_SECONDS)


def _compute_timeout_bounds(
    timeout_seconds: float,
    *,
    probe_mode: bool = False,
    max_wall_seconds: float | None = None,
) -> tuple[float, float | None]:
    """Return (idle_timeout_seconds, max_wall_seconds) for activity-aware execution.

    Probes and short timeouts (<= 60s) use a strict wall-clock limit unless an explicit
    max_wall_seconds is supplied. Longer interactive/coding turns treat timeout_seconds
    as the inactivity/stall timeout and allow actively working sessions to run up to
    DEFAULT_MAX_WALL_SECONDS (8 hours, configurable via SF_CLI_MAX_WALL_SECONDS, 0=unlimited).
    """
    try:
        idle = max(0.05, float(timeout_seconds))
    except (TypeError, ValueError):
        idle = 90.0
    if max_wall_seconds is not None:
        try:
            mw = float(max_wall_seconds)
        except (TypeError, ValueError):
            mw = None
        if mw is not None:
            if mw <= 0:
                return idle, None
            return idle, max(idle, min(float(MAX_WALL_SECONDS), mw))
    if probe_mode or idle <= 60.0:
        return idle, idle
    default_wall = _resolve_default_max_wall_seconds()
    if default_wall is None:
        return idle, None
    return idle, max(idle, default_wall)


def _parse_ps_cputime(raw: str) -> float:
    """Parse BSD/macOS `ps` cputime (`MM:SS.cc`, `HH:MM:SS`, `D-HH:MM:SS`) into seconds."""
    s = raw.strip()
    if not s:
        return 0.0
    days = 0.0
    if "-" in s:
        d_part, s = s.split("-", 1)
        try:
            days = float(d_part)
        except ValueError:
            return 0.0
    parts = s.split(":")
    try:
        if len(parts) == 2:
            return days * 86400.0 + float(parts[0]) * 60.0 + float(parts[1])
        if len(parts) == 3:
            return days * 86400.0 + float(parts[0]) * 3600.0 + float(parts[1]) * 60.0 + float(parts[2])
        if len(parts) == 1:
            return days * 86400.0 + float(parts[0])
    except ValueError:
        return 0.0
    return 0.0


def _probe_process_group_liveness(pgid: int) -> tuple[int, float] | None:
    """Inspect process group `pgid` and return (alive_process_count, total_cpu_seconds).

    Returns None when process inspection is unavailable (e.g. restricted sandbox or exited).
    """
    if pgid <= 0:
        return None
    try:
        res = subprocess.run(
            ["/bin/ps", "-o", "pid=,cputime=", "-g", str(int(pgid))],
            capture_output=True,
            text=True,
            timeout=2,
        )
        if res.returncode != 0:
            return None
        count = 0
        total_cpu = 0.0
        for line in res.stdout.splitlines():
            cols = line.strip().split(None, 1)
            if len(cols) != 2:
                continue
            try:
                int(cols[0])
            except ValueError:
                continue
            count += 1
            total_cpu += _parse_ps_cputime(cols[1])
        return (count, total_cpu) if count > 0 else None
    except Exception:
        return None


# Progress/stderr/timeout helpers are maintained in `adapters/parsing.py`
# and re-exported at the top of this facade for backward compatibility.


# ── Persistent Warm Antigravity CLI Session Pool (P1-A) ──────────────────
# Uses `agy --input-format stream-json --output-format stream-json` so multi-turn
# conversations keep ONE warmed process alive instead of cold-booting per turn!

_AGY_PERSISTENT_MAX_WORKERS = 4
_AGY_PERSISTENT_IDLE_TTL = 300.0


class _WarmAgyWorker:
    def __init__(
        self,
        key: tuple[str, str, str, str],
        cmd: list[str],
        cwd: str,
        env: dict[str, str],
        *,
        broker_token: str = "",
        broker_revoke: Callable[[str], None] | None = None,
        host_caps: dict[str, Any] | None = None,
    ) -> None:
        self.key = key
        self.cmd = cmd
        self.cwd = cwd
        self.env = env
        self._broker_token = broker_token
        self._broker_revoke = broker_revoke
        self.lock = threading.Lock()
        self._stderr_lock = threading.Lock()
        self.last_used = time.monotonic()
        self.session_id = ""
        self.stderr_buf: collections.deque[tuple[int, str]] = collections.deque(maxlen=400)
        self.stderr_seq = 0
        self.stderr_last_activity = 0.0
        self.stdout_queue: queue.Queue[str | None] = queue.Queue()
        # A persistent process must have the same workspace boundary as a one-shot run.
        from control_plane.sandbox import wrap_cmd_in_seatbelt
        self._scratch = tempfile.TemporaryDirectory(dir=WD_BLACK_SYSTEM / "Temp", prefix="sf_agy_")
        try:
            env = {**env, "TMPDIR": self._scratch.name}
            extra_read = [str(Path(cmd[0]).resolve().parent), *_chat_attachment_dirs(key[0])]
            broker_port = None
            if broker_token:
                from urllib.parse import urlsplit
                broker_port = urlsplit(env["SF_MCP_BROKER_URL"]).port
                extra_read.append(str(SF_ROOT / "dashboard/mcp_servers/mcp_broker_bridge.py"))
            is_ro_worker = key[3] == "review"
            w_caps = host_caps or {}
            wrapped, _ = wrap_cmd_in_seatbelt(
                cmd, execution_cwd=cwd, scratch_dir=self._scratch.name, adapter_id="agy_local",
                readonly_workspace=is_ro_worker, network_policy="adapter_only",
                extra_read_paths=extra_read,
                allow_docker_socket=bool(w_caps.get("allow_docker_socket")),
                broker_port=broker_port,
                chrome_cdp_ports=None,  # The broker owns all Chrome connections.
            )
            self.proc = subprocess.Popen(
                wrapped, cwd=cwd, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.PIPE, text=True, errors="replace", bufsize=1, start_new_session=True,
            )
        except Exception:
            self._scratch.cleanup()
            raise
        self._stdout_thread = threading.Thread(target=self._drain_stdout, daemon=True)
        self._stdout_thread.start()
        self._stderr_thread = threading.Thread(target=self._drain_stderr, daemon=True)
        self._stderr_thread.start()

    def _drain_stdout(self) -> None:
        if not self.proc.stdout:
            self.stdout_queue.put(None)
            return
        try:
            for line in self.proc.stdout:
                self.stdout_queue.put(line)
        except Exception:
            pass
        finally:
            self.stdout_queue.put(None)

    def _drain_stderr(self) -> None:
        if not self.proc.stderr:
            return
        try:
            for line in self.proc.stderr:
                now_t = time.monotonic()
                is_noise = _is_startup_stderr_noise(line)
                with self._stderr_lock:
                    self.stderr_seq += 1
                    self.stderr_buf.append((self.stderr_seq, line))
                    if not is_noise:
                        self.stderr_last_activity = now_t
        except Exception:
            pass

    def is_alive(self) -> bool:
        return self.proc.poll() is None and self.proc.stdin is not None and self.proc.stdout is not None

    def close(self) -> None:
        if self._broker_token and self._broker_revoke is not None:
            try:
                self._broker_revoke(self._broker_token)
            except Exception:
                pass
            self._broker_token = ""
        if self.proc.stdin is not None:
            try:
                self.proc.stdin.close()
            except Exception:
                pass
        # Give AGY a chance to close its MCP clients normally after stdin EOF.
        try:
            self.proc.wait(timeout=0.6)
        except subprocess.TimeoutExpired:
            _terminate_proc_group(self.proc, grace_seconds=1.5)
        for t in (self._stdout_thread, self._stderr_thread):
            try:
                if t.is_alive():
                    t.join(timeout=1.0)
            except Exception:
                pass
        if self.proc.stdout is not None and not self._stdout_thread.is_alive():
            try:
                self.proc.stdout.close()
            except Exception:
                pass
        if self.proc.stderr is not None and not self._stderr_thread.is_alive():
            try:
                self.proc.stderr.close()
            except Exception:
                pass
        self._scratch.cleanup()


def _record_cli_tool_event(
    buf: list[dict[str, str]],
    idx_map: dict[str, int],
    te: dict[str, Any],
) -> None:
    """Record a compact stream-JSON tool_event while preserving `resource_id` on completed calls."""
    tid = str(te.get("id") or "")
    state = str(te.get("state") or "done")[:16]
    compact: dict[str, str] = {
        "id": tid,
        "name": str(te.get("name") or "tool")[:48],
        "state": state,
        "label": str(te.get("label") or te.get("name") or "tool")[:120],
        "detail": str(te.get("detail") or "")[:140],
    }
    rid = str(te.get("resource_id") or "").strip()
    if rid and state == "done":
        compact["resource_id"] = rid[:120]
    if tid and tid in idx_map:
        pos = idx_map[tid]
        if "resource_id" not in compact and state == "done" and buf[pos].get("resource_id"):
            compact["resource_id"] = buf[pos]["resource_id"]
        buf[pos] = compact
        return
    if tid:
        idx_map[tid] = len(buf)
    buf.append(compact)


def _trim_cli_tool_events(buf: list[dict[str, str]], *, max_recent: int = 30, max_attributed: int = 30) -> list[dict[str, str]]:
    """Keep the most recent tool events plus any earlier `done` events carrying `resource_id`."""
    if len(buf) <= max_recent:
        return list(buf)
    tail_start = len(buf) - max_recent
    earlier_attr: list[dict[str, str]] = []
    seen_rids: set[str] = set()
    for ev in buf[:tail_start]:
        rid = ev.get("resource_id")
        if rid and ev.get("state") == "done" and rid not in seen_rids:
            seen_rids.add(rid)
            earlier_attr.append(ev)
            if len(earlier_attr) >= max_attributed:
                break
    return earlier_attr + buf[tail_start:]


class PersistentAgySessionPool:
    """Thread-safe LRU pool of warm `agy --input-format stream-json` processes."""

    def __init__(self, max_workers: int = _AGY_PERSISTENT_MAX_WORKERS, idle_ttl: float = _AGY_PERSISTENT_IDLE_TTL) -> None:
        self._lock = threading.Lock()
        self._workers: dict[tuple[str, str, str, str], _WarmAgyWorker] = {}
        self._max_workers = max_workers
        self._idle_ttl = idle_ttl
        self._reaper_stop = threading.Event()
        self._reaper_thread: threading.Thread | None = None

    def _ensure_reaper_started(self) -> None:
        if self._reaper_thread is not None and self._reaper_thread.is_alive():
            return
        self._reaper_stop.clear()

        def _reaper_loop() -> None:
            interval = max(15.0, min(60.0, self._idle_ttl / 2.0))
            while not self._reaper_stop.wait(interval):
                with self._lock:
                    if not self._workers:
                        continue
                    evicted = self._evict_locked()
                for w in evicted:
                    try:
                        w.close()
                    except Exception:
                        pass

        t = threading.Thread(target=_reaper_loop, daemon=True, name="AgyPoolIdleReaper")
        t.start()
        self._reaper_thread = t

    def _evict_locked(self) -> list[_WarmAgyWorker]:
        now = time.monotonic()
        evicted: list[_WarmAgyWorker] = []
        dead_keys = [
            k for k, w in self._workers.items()
            if (not w.is_alive() and not w.lock.locked())
            or ((now - w.last_used) > self._idle_ttl and not w.lock.locked())
        ]
        for k in dead_keys:
            w = self._workers.pop(k, None)
            if w is not None:
                evicted.append(w)
        while len(self._workers) >= self._max_workers:
            idle_candidates = [(w.last_used, k) for k, w in self._workers.items() if not w.lock.locked()]
            if not idle_candidates:
                break
            idle_candidates.sort()
            _, oldest_k = idle_candidates[0]
            w = self._workers.pop(oldest_k, None)
            if w is not None:
                evicted.append(w)
        return evicted

    def build_persistent_cmd(
        self,
        binary_path: str,
        *,
        model: str = "",
        session_id: str = "",
        readonly: bool = False,
        execution_mode: str = "",
        adapter_cfg: dict[str, Any] | None = None,
    ) -> list[str]:
        cfg = adapter_cfg or {}
        clean_model, extra_args = _resolve_agy_model_and_extra_args(
            model,
            cfg,
            strict_extra_args=False,
        )
        if clean_model.startswith("-"):
            raise ValueError("Invalid model name: must not start with '-'")
        eff_mode = normalize_execution_mode(execution_mode, readonly=readonly)
        extra_args = _mode_args("agy_local", extra_args, eff_mode)
        cmd = [binary_path, "--input-format", "stream-json", "--output-format", "stream-json"]
        session_id = _sanitize_cli_session_id(session_id)
        if clean_model:
            cmd += ["--model", clean_model]
        if session_id:
            extra_args = _strip_agy_session_flags(extra_args)
            cmd += ["--conversation", session_id]
        return cmd + _agy_mode_flags(eff_mode, cfg, extra_args) + extra_args

    def execute_turn(
        self,
        *,
        conv_key: str,
        project_slug: str = "",
        binary_path: str,
        prompt: str,
        cwd: str,
        env: dict[str, str],
        model: str = "",
        session_id: str = "",
        readonly: bool = False,
        execution_mode: str = "",
        timeout_seconds: float = 300,
        max_wall_seconds: float | None = None,
        adapter_cfg: dict[str, Any] | None = None,
        cancel_event: threading.Event | None = None,
        on_progress: Callable[[dict[str, Any]], None] | None = None,
    ) -> dict[str, Any] | None:
        """Send one turn over stdin NDJSON to a warm `agy` process.
        Returns run dict on completion/cancel/timeout, or None to trigger one-shot fallback."""
        eff_mode = normalize_execution_mode(execution_mode, readonly=readonly) or "auto"
        session_id = _sanitize_cli_session_id(session_id)
        resolved_model = _resolve_agy_execution_model(model, adapter_cfg)
        if resolved_model.startswith("-"):
            return None
        key = (conv_key, cwd, resolved_model, eff_mode)
        # Seatbelt grants are immutable after spawn. Recheck each turn before
        # letting a cached worker keep access to a revoked Docker/Chrome connector.
        w_caps = _resolve_chat_host_capabilities_safe(
            "agy_local", project_slug, readonly=(eff_mode == "review"), execution_mode=eff_mode,
        ) if project_slug else {}
        scope = (project_slug, w_caps)
        to_close: list[_WarmAgyWorker] = []
        worker: _WarmAgyWorker | None = None
        busy_fallback = False

        with self._lock:
            to_close.extend(self._evict_locked())
            # A process for a different mode/model can retain an old copy of
            # the same on-disk AGY session. Never reuse it after switching back.
            if session_id:
                for old_key, old in list(self._workers.items()):
                    if old_key != key and old_key[0] == conv_key and not old.lock.locked():
                        to_close.append(self._workers.pop(old_key))
            worker = self._workers.get(key)
            if worker is not None and (
                worker.permission_scope != scope
                or (session_id and worker.session_id and worker.session_id != session_id)
            ):
                if worker.lock.locked():
                    busy_fallback = True
                    worker = None
                else:
                    self._workers.pop(key, None)
                    to_close.append(worker)
                    worker = None
            if not busy_fallback and (worker is None or not worker.is_alive()):
                if worker is not None and not worker.lock.locked():
                    self._workers.pop(key, None)
                    to_close.append(worker)
                    worker = None
                elif worker is not None:
                    busy_fallback = True
                    worker = None
            if not busy_fallback and worker is None:
                w_broker_tok = ""
                w_broker_revoke = None
                try:
                    cmd = self.build_persistent_cmd(
                        binary_path,
                        model=resolved_model,
                        session_id=session_id,
                        readonly=readonly,
                        execution_mode=eff_mode,
                        adapter_cfg=adapter_cfg,
                    )
                    w_env = dict(env)
                    _brk = None
                    if not w_env.get("SF_MCP_BROKER_TOKEN"):
                        try:
                            from control_plane import mcp_broker as _mb  # noqa: PLC0415
                            _brk = _mb.get_enabled_broker("agy_local", project_slug)
                            if _brk is not None:
                                w_broker_tok = _brk.issue_token(
                                    adapter_id="agy_local",
                                    project_slug=project_slug,
                                    readonly=(eff_mode == "review"),
                                    execution_mode=eff_mode,
                                    ttl_seconds=max(3600.0, float(max_wall_seconds or MAX_WALL_SECONDS)),
                                )
                                w_broker_revoke = _brk.revoke_token
                                w_env["SF_MCP_BROKER_URL"] = _brk.url
                                w_env["SF_MCP_BROKER_TOKEN"] = w_broker_tok
                        except Exception:
                            pass
                    _agy_chat_broker_permissions(
                        cmd,
                        _brk if w_broker_tok else None,
                        project_slug,
                        eff_mode,
                        cwd=cwd,
                        allow_docker_lifecycle=bool(w_caps.get("allow_docker_lifecycle")),
                        allow_chrome=bool(w_caps.get("allow_chrome_mcp")),
                    )
                    broker_args = (
                        {"broker_token": w_broker_tok, "broker_revoke": w_broker_revoke}
                        if w_broker_tok else {}
                    )
                    if w_caps:
                        broker_args["host_caps"] = w_caps
                    worker = _WarmAgyWorker(key, cmd, cwd, w_env, **broker_args)
                    worker.permission_scope = scope
                    self._workers[key] = worker
                    self._ensure_reaper_started()
                except Exception:
                    if w_broker_tok and w_broker_revoke is not None:
                        try:
                            w_broker_revoke(w_broker_tok)
                        except Exception:
                            pass
                    worker = None

        for stale_w in to_close:
            stale_w.close()

        if busy_fallback or worker is None:
            return None

        if not worker.lock.acquire(blocking=False):
            return None

        should_evict = False
        try:
            if not worker.is_alive():
                should_evict = True
                return None

            started = time.monotonic()
            idle_timeout, max_wall = _compute_timeout_bounds(
                timeout_seconds, probe_mode=False, max_wall_seconds=max_wall_seconds
            )
            last_activity = started
            saw_output = False
            timeout_reason = ""
            last_liveness_probe = started
            last_pg_cpu: float | None = None
            child_io_grace_start: float | None = None
            last_heartbeat_emit = 0.0
            stdout_capture = _BoundedStreamCapture(max_bytes=MAX_STDOUT_CAPTURE_BYTES, keep_head_lines=16)
            with worker._stderr_lock:
                stderr_start_seq = worker.stderr_seq
            timed_out = False
            cancelled = False
            stream_tool_events: list[dict[str, str]] = []
            stream_tool_idx: dict[str, int] = {}
            saw_result = False
            last_stage = ""
            broken_pipe = False

            try:
                assert worker.proc.stdin is not None and worker.proc.stdout is not None
                worker.proc.stdin.write(_agy_frame(prompt))
                worker.proc.stdin.flush()

                while True:
                    if cancel_event is not None and cancel_event.is_set():
                        cancelled = True
                        break
                    now_m = time.monotonic()
                    with worker._stderr_lock:
                        err_act = worker.stderr_last_activity
                    if err_act > last_activity:
                        last_activity = err_act
                        saw_output = True
                    idle_elapsed = now_m - last_activity
                    wall_elapsed = now_m - started

                    if max_wall is not None and wall_elapsed >= max_wall:
                        timed_out = True
                        timeout_reason = "wall"
                        break

                    effective_idle_limit = idle_timeout
                    liveness_check_after = min(idle_timeout * 0.5, 30.0)
                    liveness_interval = min(15.0, max(0.2, idle_timeout * 0.25))
                    if (max_wall is None or max_wall > idle_timeout) and idle_elapsed >= liveness_check_after:
                        if (now_m - last_liveness_probe) >= liveness_interval:
                            pg = _probe_process_group_liveness(worker.proc.pid)
                            last_liveness_probe = now_m
                            if pg is not None:
                                proc_count, total_cpu = pg
                                if last_pg_cpu is not None and (total_cpu - last_pg_cpu) >= 0.05:
                                    last_activity = now_m
                                    idle_elapsed = 0.0
                                    saw_output = True
                                    child_io_grace_start = None
                                    if on_progress is not None and (now_m - last_heartbeat_emit) >= 30.0 and wall_elapsed >= 30.0:
                                        last_heartbeat_emit = now_m
                                        try:
                                            on_progress({"stage": "Đang chạy tác vụ nền (tiến trình CLI vẫn đang hoạt động)...", "step": False})
                                        except Exception:
                                            pass
                                elif proc_count > 1:
                                    if child_io_grace_start is None:
                                        child_io_grace_start = now_m
                                    if (now_m - child_io_grace_start) < idle_timeout:
                                        effective_idle_limit = idle_timeout * 2.0
                                else:
                                    child_io_grace_start = None
                                last_pg_cpu = total_cpu
                        elif child_io_grace_start is not None and (now_m - child_io_grace_start) < idle_timeout:
                            effective_idle_limit = idle_timeout * 2.0

                    idle_rem = (last_activity + effective_idle_limit) - now_m
                    wall_rem = ((started + max_wall) - now_m) if max_wall is not None else idle_rem
                    remaining = min(idle_rem, wall_rem)
                    if remaining <= 0:
                        timed_out = True
                        if max_wall is not None and wall_rem <= 0 and idle_rem > 0:
                            timeout_reason = "wall"
                        elif saw_output and (max_wall is None or max_wall > idle_timeout):
                            timeout_reason = "idle"
                        else:
                            timeout_reason = "silent"
                        break
                    try:
                        line = worker.stdout_queue.get(timeout=min(0.08, remaining))
                    except queue.Empty:
                        if worker.proc.poll() is not None and worker.stdout_queue.empty():
                            broken_pipe = True
                            break
                        continue
                    if line is None:
                        broken_pipe = True
                        break
                    stdout_capture.append(line)
                    if line.strip():
                        last_activity = time.monotonic()
                        saw_output = True
                        child_io_grace_start = None
                    want_progress = on_progress is not None or "step_update" in line
                    if want_progress:
                        prog = _extract_progress_event("agy_local", line)
                        if prog:
                            te_raw = prog.get("tool_event")
                            if isinstance(te_raw, dict):
                                _record_cli_tool_event(stream_tool_events, stream_tool_idx, te_raw)
                            if on_progress is not None:
                                stage_val = str(prog.get("stage") or "")
                                has_rich = bool(
                                    prog.get("text_delta")
                                    or prog.get("thought_delta")
                                    or te_raw
                                    or prog.get("step")
                                    or prog.get("preview")
                                )
                                if has_rich or stage_val != last_stage:
                                    last_stage = stage_val
                                    try:
                                        on_progress(prog)
                                    except Exception:
                                        pass
                    # Detect end-of-turn `{"event": "result", ...}` frame
                    stripped = line.strip()
                    if stripped.startswith("{"):
                        try:
                            ev = json.loads(stripped)
                            if isinstance(ev, dict) and str(ev.get("event") or "").lower() == "result":
                                saw_result = True
                                break
                        except json.JSONDecodeError:
                            pass
            except (BrokenPipeError, OSError):
                broken_pipe = True

            if cancelled or timed_out or broken_pipe or not saw_result:
                should_evict = True

            if broken_pipe and not stdout_capture and not cancelled and not timed_out:
                # Startup/protocol failure before emitting anything -> cleanly fall back to one-shot `agy -p`
                return None

            duration_ms = int((time.monotonic() - started) * 1000)
            stdout_text = stdout_capture.getvalue()
            with worker._stderr_lock:
                stderr_text = "".join(ln for sq, ln in worker.stderr_buf if sq > stderr_start_seq)
            parsed = parse_cli_output("agy_local", stdout_text, stderr_text)
            if parsed.get("session_id") and not parsed.get("error"):
                worker.session_id = parsed["session_id"]

            ok = (not timed_out) and (not cancelled) and saw_result and not parsed.get("error")
            if parsed.get("error"):
                # Evict errored warm worker (e.g., stale `--conversation` not found) so it is never reused
                should_evict = True

            err_msg = ""
            if cancelled:
                err_msg = "Đã dừng theo yêu cầu người dùng"
            elif timed_out:
                err_msg = _format_timeout_error(timeout_reason, idle_timeout, max_wall, duration_ms / 1000.0)
            elif parsed.get("error"):
                err_msg = str(parsed["error"])[:600]
            elif not saw_result:
                err_msg = (stderr_text.strip().splitlines()[-1] if stderr_text.strip() else "Warm session disconnected before result")[:600]

            run_res = {
                "id": f"run-{int(time.time() * 1000)}",
                "timestamp": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "adapter_id": "agy_local",
                "adapter_label": ADAPTER_MAP["agy_local"]["label"],
                "is_probe": False,
                "persistent_session": True,
                "ok": ok,
                "exit_code": 0 if ok else (-15 if (cancelled or timed_out) else 1),
                "timed_out": timed_out,
                "cancelled": cancelled,
                "duration_ms": duration_ms,
                "model": parsed.get("model_used") or resolved_model or "(default)",
                "cwd": cwd,
                "prompt": prompt[:500],
                "reply": parsed.get("reply") or "",
                "session_id": parsed.get("session_id") or worker.session_id or session_id,
                "usage": parsed.get("usage") or {},
                "parsed_format": parsed.get("parsed_format", "stream-json"),
                "command_preview": format_command_preview(worker.cmd),
                "error": err_msg,
                "raw_stdout": _truncate_head_tail(stdout_text, 20_000),
                "raw_stderr": _truncate_head_tail(stderr_text, 20_000),
            }
            if stream_tool_events:
                run_res["tool_events"] = _trim_cli_tool_events(stream_tool_events)
            perm_info = parsed.get("permission_denied") or (
                extract_permission_denial_info(run_res) if not ok else None
            )
            if perm_info:
                run_res["permission_denied"] = perm_info
                if not ok:
                    run_res["error_kind"] = "permission_denied"
            if not ok and not timed_out and not cancelled:
                err_fam = classify_cli_error_family(run_res)
                if err_fam:
                    run_res["error_family"] = err_fam
            return run_res
        finally:
            worker.last_used = time.monotonic()
            if should_evict:
                with self._lock:
                    if self._workers.get(key) is worker:
                        self._workers.pop(key, None)
                worker.close()
            worker.lock.release()

    def close_conversation(self, conv_key: str) -> None:
        to_close: list[_WarmAgyWorker] = []
        with self._lock:
            keys = [k for k in self._workers if k[0] == conv_key]
            for k in keys:
                w = self._workers.pop(k, None)
                if w is not None:
                    to_close.append(w)
        for w in to_close:
            w.close()

    def shutdown(self) -> None:
        with self._lock:
            to_close = list(self._workers.values())
            self._workers.clear()
        for w in to_close:
            w.close()


_AGY_POOL = PersistentAgySessionPool()


def shutdown_persistent_sessions() -> None:
    _AGY_POOL.shutdown()


def compact_agy_conversation(session_id: str) -> dict[str, Any]:
    """Run `agy conversations compact` for a saved native Antigravity session."""
    sid = _sanitize_cli_session_id(session_id)
    if not sid or sid.startswith("-"):
        return {"ok": False, "error": "Không có native Antigravity conversation ID hợp lệ để compact"}
    with _LOCK:
        cfg = _load_config()
        acfg = cfg.get("adapters", {}).get("agy_local", {})
    env = _build_env(acfg.get("env_overrides"), adapter_id="agy_local")
    binary_path = _resolve_binary(ADAPTER_MAP["agy_local"], acfg, env)
    if not binary_path:
        return {"ok": False, "error": "Không tìm thấy binary `agy`"}
    try:
        res = subprocess.run(
            [binary_path, "conversations", "compact", sid],
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=30,
        )
        out = ((res.stdout or "") + "\n" + (res.stderr or "")).strip()[:600]
        return {"ok": res.returncode == 0, "output": out, "exit_code": res.returncode}
    except Exception as exc:
        return {"ok": False, "error": str(exc)[:240]}


def _terminate_proc_group(proc: subprocess.Popen[Any], grace_seconds: float = 3.0) -> None:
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
        proc.wait(timeout=max(0.2, grace_seconds))
        return
    except subprocess.TimeoutExpired:
        pass
    try:
        if pgid and pgid > 0:
            os.killpg(pgid, signal.SIGKILL)
        else:
            proc.kill()
    except OSError:
        pass
    try:
        proc.wait(timeout=2)
    except Exception:
        pass


def execute_prompt(
    body: dict[str, Any],
    *,
    verify_port: int | None = None,
    cancel_event: threading.Event | None = None,
    on_progress: Callable[[dict[str, Any]], None] | None = None,
    concurrency_governor: Any = None,
    slot_owner_id: str = "",
) -> dict[str, Any]:
    """
    Paperclip-style `execute()` — spawns the local CLI non-interactively,
    captures stdout/stderr safely (streaming line-by-line for progress & cancel),
    parses full structured JSON/stream-json output BEFORE truncating logs,
    and records the run in history.

    When `concurrency_governor` is provided, acquires a unified ResourceGovernor slot
    around execution so direct CLI calls obey the host RAM concurrency cap.
    """
    if concurrency_governor is not None:
        with concurrency_governor.slot_context(
            "cli_adapter",
            slot_owner_id or f"cli-{int(time.time() * 1000)}-{threading.get_ident()}",
            metadata={"adapter_id": str(body.get("adapter_id") or "")},
        ):
            return _execute_prompt_core(
                body,
                verify_port=verify_port,
                cancel_event=cancel_event,
                on_progress=on_progress,
            )
    return _execute_prompt_core(
        body,
        verify_port=verify_port,
        cancel_event=cancel_event,
        on_progress=on_progress,
    )


def _execute_prompt_core(
    body: dict[str, Any],
    *,
    verify_port: int | None = None,
    cancel_event: threading.Event | None = None,
    on_progress: Callable[[dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    aid = (body.get("adapter_id") or "").strip()
    prompt = (body.get("prompt") or "").strip()
    if not prompt:
        return {"ok": False, "error": "Prompt is required"}

    with _LOCK:
        cfg = _load_config()
        spec = get_adapter_spec(aid, cfg)
        if spec is None:
            return {"ok": False, "error": f"Unknown adapter: {aid}"}
        acfg = cfg.get("adapters", {}).get(aid, {})

    probe_mode = bool(body.get("_probe_mode", False))
    readonly_mode = bool(body.get("readonly", False))
    raw_exec_mode = str(body.get("execution_mode") or "").strip()
    eff_exec_mode = normalize_execution_mode(raw_exec_mode, readonly=readonly_mode, probe_mode=probe_mode)

    try:
        cwd_path = _validate_cwd(body.get("cwd"))
    except ValueError as exc:
        return {"ok": False, "adapter_id": aid, "error": str(exc)}

    # ── Direct HTTP AI API Provider Execution Path ──
    if spec.get("kind") == "api":
        chosen_model = (
            _sanitize_model_name(body.get("model"))
            or _sanitize_model_name(acfg.get("default_model"))
            or _sanitize_model_name(spec.get("default_model"))
        )
        if chosen_model.startswith("-"):
            return {"ok": False, "adapter_id": aid, "error": "Invalid model name: must not start with '-'"}
        env = _build_env(acfg.get("env_overrides"), adapter_id=aid)
        proto, base_url, api_key, _ = _resolve_api_credentials(spec, acfg, env)
        default_timeout = _safe_int(acfg.get("timeout_seconds"), 90)
        req_timeout = _safe_float(body.get("timeout_seconds"), float(default_timeout))
        if req_timeout is None:
            req_timeout = float(default_timeout)
        timeout_seconds = max(float(MIN_TIMEOUT_SECONDS), min(float(MAX_TIMEOUT_SECONDS), req_timeout))

        http_enable_tools = bool(body.get("enable_tools", False)) and not probe_mode
        http_proj = str(body.get("project_slug") or "").strip()
        if not http_proj:
            try:
                _hp = cwd_path.resolve().relative_to((SF_ROOT / "projects").resolve()).parts
                if len(_hp) >= 2:
                    http_proj = _hp[1]
            except ValueError:
                http_proj = _factory_health_mod().find_project_slug_for_path(SF_ROOT, cwd_path)
        http_broker_url = ""
        http_broker_tok = ""
        http_broker_revoke = None
        http_is_ro = readonly_mode or (eff_exec_mode == "review")
        http_caps = _resolve_chat_host_capabilities_safe(
            aid,
            http_proj or ("factory" if cwd_path == SF_ROOT.resolve() else ""),
            readonly=http_is_ro,
            execution_mode=eff_exec_mode,
            probe_mode=probe_mode,
        )
        if http_enable_tools:
            if http_caps.get("allow_docker_socket"):
                try:
                    import tool_connectors as _tc  # noqa: PLC0415
                    _http_tool_env = _tc.get_enabled_tool_env(adapter_id=aid, project_slug=http_proj)
                    if _http_tool_env.get("DOCKER_HOST") and not env.get("DOCKER_HOST"):
                        env["DOCKER_HOST"] = str(_http_tool_env["DOCKER_HOST"])
                except Exception:
                    pass
            try:
                from control_plane import mcp_broker as _mb  # noqa: PLC0415
                _brk = _mb.get_enabled_broker(aid, http_proj)
                if _brk is not None:
                    http_broker_tok = _brk.issue_token(
                        adapter_id=aid,
                        project_slug=http_proj,
                        readonly=http_is_ro,
                        execution_mode=eff_exec_mode,
                        ttl_seconds=max(300.0, timeout_seconds + 180.0),
                    )
                    http_broker_url = _brk.url
                    http_broker_revoke = _brk.revoke_token
            except Exception:
                http_broker_url = ""
                http_broker_tok = ""
        try:
            http_res = execute_http_prompt(
                protocol=proto,
                base_url=base_url,
                api_key=api_key,
                model=chosen_model,
                prompt=prompt,
                system_prompt=str(body.get("system_prompt") or acfg.get("system_prompt") or "").strip(),
                temperature=acfg.get("temperature"),
                max_tokens=acfg.get("max_tokens"),
                extra_headers=acfg.get("extra_headers"),
                timeout_seconds=timeout_seconds,
                stream=not probe_mode,
                cancel_event=cancel_event,
                on_progress=on_progress,
                cwd=cwd_path if http_enable_tools else None,
                enable_tools=http_enable_tools,
                readonly=http_is_ro,
                execution_mode=eff_exec_mode,
                max_tool_rounds=body.get("max_tool_rounds"),
                tool_env=env,
                broker_url=http_broker_url,
                broker_token=http_broker_tok,
                allow_docker_socket=bool(http_caps.get("allow_docker_socket")),
                allow_chrome_mcp=bool(http_caps.get("allow_chrome_mcp")),
            )
        finally:
            if http_broker_tok and http_broker_revoke is not None:
                try:
                    http_broker_revoke(http_broker_tok)
                except Exception:
                    pass
        run_record = {
            "id": f"run-{int(time.time() * 1000)}",
            "timestamp": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "adapter_id": aid,
            "adapter_label": spec["label"],
            "is_probe": probe_mode,
            "ok": bool(http_res.get("ok")),
            "exit_code": int(http_res.get("exit_code", 1)),
            "timed_out": bool(http_res.get("timed_out")),
            "cancelled": bool(http_res.get("cancelled")),
            "duration_ms": int(http_res.get("duration_ms") or 0),
            "model": http_res.get("model") or chosen_model or "(default)",
            "cwd": str(cwd_path),
            "prompt": prompt[:500],
            "reply": http_res.get("reply") or "",
            "session_id": "",
            "usage": http_res.get("usage") or {},
            "parsed_format": http_res.get("parsed_format", f"http-{proto}"),
            "command_preview": http_res.get("command_preview", f"POST {base_url}"),
            "error": http_res.get("error", ""),
            "raw_stdout": _truncate_head_tail(http_res.get("raw_stdout") or "", 20_000),
            "raw_stderr": _truncate_head_tail(http_res.get("raw_stderr") or "", 20_000),
        }
        if http_res.get("tool_events"):
            run_record["tool_events"] = list(http_res["tool_events"])[-30:]
            run_record["tool_rounds"] = int(http_res.get("tool_rounds") or 0)
        _append_run(run_record)
        return run_record

    if aid == "agy_local":
        model = _resolve_agy_execution_model(body.get("model"), acfg, spec.get("default_model"))
    else:
        model = (
            _sanitize_model_name(body.get("model"))
            or _sanitize_model_name(acfg.get("default_model"))
            or _sanitize_model_name(spec.get("default_model"))
        )
    if model.startswith("-"):
        return {"ok": False, "adapter_id": aid, "error": "Invalid model name: must not start with '-'"}

    project_slug = str(body.get("project_slug") or "").strip()
    if not project_slug and cwd_path == SF_ROOT.resolve():
        project_slug = "factory"
    if not project_slug:
        try:
            rel_parts = cwd_path.resolve().relative_to((SF_ROOT / "projects").resolve()).parts
            if len(rel_parts) >= 2:
                project_slug = rel_parts[1]
        except ValueError:
            project_slug = _factory_health_mod().find_project_slug_for_path(SF_ROOT, cwd_path)

    tool_env: dict[str, str] = {}
    if not probe_mode:
        try:
            import tool_connectors as _tc  # noqa: PLC0415
            tool_env = _tc.get_enabled_tool_env(adapter_id=aid, project_slug=project_slug)
        except Exception:
            tool_env = {}
    merged_overrides = {**tool_env, **(acfg.get("env_overrides") or {})}
    env = _build_env(merged_overrides, adapter_id=aid, cwd=cwd_path)
    binary_path = _resolve_binary(spec, acfg, env)
    if not binary_path:
        return {
            "ok": False,
            "adapter_id": aid,
            "error": f"CLI binary không tìm thấy trên máy ({', '.join(spec['binaries']) or 'custom'}).",
        }

    session_id = _sanitize_cli_session_id(body.get("session_id"))
    conv_key = str(body.get("conversation_id") or "").strip()
    default_timeout = _safe_int(acfg.get("timeout_seconds"), 90)
    req_timeout = _safe_float(body.get("timeout_seconds"), float(default_timeout))
    if req_timeout is None:
        req_timeout = float(default_timeout)
    timeout_seconds = max(float(MIN_TIMEOUT_SECONDS), min(float(MAX_TIMEOUT_SECONDS), req_timeout))
    req_max_wall = _safe_float(body.get("max_wall_seconds"), None)
    idle_timeout, max_wall = _compute_timeout_bounds(
        timeout_seconds,
        probe_mode=probe_mode,
        max_wall_seconds=req_max_wall,
    )

    # Fast path (P1-A): reuse warm persistent `agy --input-format stream-json` process for chat/planning threads!
    extra_raw = (acfg.get("extra_args") or "").strip()
    allow_persistent = (
        aid == "agy_local"
        and verify_port is None
        and bool(conv_key)
        and not probe_mode
        and os.environ.get("SF_AGY_PERSISTENT_SESSIONS", "1") != "0"
        and not _cli_sandbox_disabled()
        and "--output-format" not in extra_raw
        and "--input-format" not in extra_raw
    )
    if allow_persistent:
        # Reconstructed chat context must start clean. A previous worker may
        # still contain an older turn from before a model or permission switch.
        if not session_id:
            _AGY_POOL.close_conversation(conv_key)
        warm_rec = _AGY_POOL.execute_turn(
            conv_key=conv_key,
            project_slug=project_slug,
            binary_path=binary_path,
            prompt=prompt,
            cwd=str(cwd_path),
            env=env,
            model=model,
            session_id=session_id,
            readonly=readonly_mode,
            execution_mode=eff_exec_mode,
            timeout_seconds=idle_timeout,
            max_wall_seconds=max_wall,
            adapter_cfg=acfg,
            cancel_event=cancel_event,
            on_progress=on_progress,
        )
        if warm_rec is not None:
            _append_run(warm_rec)
            return warm_rec

    try:
        cmd_timeout = int(round(max_wall)) if max_wall is not None else MAX_WALL_SECONDS
        cmd = build_command(
            aid,
            binary_path,
            prompt,
            model=model,
            cwd=str(cwd_path),
            session_id=session_id,
            timeout_seconds=cmd_timeout,
            adapter_cfg=acfg,
            probe_mode=probe_mode,
            readonly=readonly_mode,
            execution_mode=eff_exec_mode,
        )
    except ValueError as exc:
        return {"ok": False, "adapter_id": aid, "error": str(exc)}

    # Keep chat prompts out of argv (Darwin ARG_MAX includes the environment).
    stdin_payload = None
    if conv_key or len(prompt.encode("utf-8")) >= 64 * 1024:
        if aid == "codex_local":
            cmd[-1] = "-"
            stdin_payload = prompt
            for directory in _chat_attachment_dirs(conv_key):
                for name in dict.fromkeys(re.findall(r"(?m)^\[Attached file: (.+?)\]$", prompt)):
                    img = Path(name)
                    if (img.parent == Path(directory) and img.suffix.lower() in (".png", ".jpg", ".jpeg", ".webp")
                            and not img.is_symlink() and img.is_file()):
                        cmd[2:2] = ["--image", str(img)]
        elif aid == "agy_local" and "--output-format" not in extra_raw and "--input-format" not in extra_raw:
            cmd[1:3] = ["--input-format", "stream-json"]
            stdin_payload = _agy_frame(prompt)
    cmd_preview = format_command_preview(cmd)
    started = time.monotonic()
    activity_state = {"last": started, "saw_output": False}
    last_liveness_probe = started
    last_pg_cpu: float | None = None
    child_io_grace_start: float | None = None
    last_heartbeat_emit = 0.0
    timed_out = False
    timeout_reason = ""
    cancelled = False
    quota_abort_state = {"reason": ""}
    stdout_capture = _BoundedStreamCapture(max_bytes=MAX_STDOUT_CAPTURE_BYTES, keep_head_lines=16)
    stderr_capture = _BoundedStreamCapture(max_bytes=MAX_STDERR_CAPTURE_BYTES, keep_head_lines=4)
    exit_code = -1

    sb_scratch_td: tempfile.TemporaryDirectory | None = None
    spawn_cmd = cmd
    # The mission Critic needs shell tools but must not write to the workspace.
    # This grant is internal only. Never take it from a request body or prompt.
    is_effective_readonly = bool(readonly_mode or eff_exec_mode == "review" or verify_port is not None)
    sandbox_disabled = _cli_sandbox_disabled()
    if conv_key and sandbox_disabled and not probe_mode:
        return {"ok": False, "adapter_id": aid, "error": "Chat CLI cần Seatbelt để giới hạn quyền truy cập máy."}
    if verify_port is not None and (probe_mode or sandbox_disabled):
        return {"ok": False, "adapter_id": aid, "error": "Live mission review requires Seatbelt"}
    _NATIVE_READONLY_ADAPTERS = frozenset({"agy_local", "claude_local", "codex_local"})
    if not probe_mode and is_effective_readonly and sandbox_disabled and aid not in _NATIVE_READONLY_ADAPTERS:
        return {
            "ok": False,
            "adapter_id": aid,
            "error": (
                f"Read-only/review execution refused for '{aid}': adapter lacks native read-only flags "
                "and Seatbelt sandbox is disabled (P1.5 Medium #15)."
            ),
            "command_preview": cmd_preview,
            "duration_ms": 0,
        }
    cli_broker_token = ""
    cli_broker_revoke = None
    cli_broker_port: int | None = None
    if not probe_mode and verify_port is None:
        try:
            from control_plane import mcp_broker as _mb  # noqa: PLC0415
            _brk = _mb.get_enabled_broker(aid, project_slug)
            if _brk is not None:
                cli_broker_token = _brk.issue_token(
                    adapter_id=aid,
                    project_slug=project_slug,
                    readonly=is_effective_readonly,
                    execution_mode=eff_exec_mode,
                    ttl_seconds=max(300.0, float(max_wall or timeout_seconds) + 180.0),
                )
                cli_broker_revoke = _brk.revoke_token
                cli_broker_port = _brk.port
                env["SF_MCP_BROKER_URL"] = _brk.url
                env["SF_MCP_BROKER_TOKEN"] = cli_broker_token
        except Exception:
            cli_broker_token = ""
            cli_broker_port = None

    cli_caps = _resolve_chat_host_capabilities_safe(
        aid,
        project_slug,
        readonly=is_effective_readonly,
        execution_mode=eff_exec_mode,
        probe_mode=probe_mode,
        verify_port=verify_port,
    )

    if aid == "agy_local" and conv_key and not probe_mode and verify_port is None:
        _agy_chat_broker_permissions(
            cmd,
            _brk if cli_broker_token else None,
            project_slug,
            eff_exec_mode,
            cwd=str(cwd_path),
            allow_docker_lifecycle=bool(cli_caps.get("allow_docker_lifecycle")),
            allow_chrome=bool(cli_caps.get("allow_chrome_mcp")),
        )
        cmd_preview = format_command_preview(cmd)

    base_codex_cmd: list[str] | None = None
    cx_mcp_overrides: list[str] = []
    wrap_seatbelt_fn: Callable[..., tuple[list[str], Any]] | None = None
    extra_read_dirs: list[str] = []
    if not probe_mode and not sandbox_disabled:
        try:
            from control_plane.sandbox import SandboxGateError, codex_uses_blocked_local_router, wrap_cmd_in_seatbelt

            if aid == "codex_local":
                base_codex_cmd = list(cmd)
                # Override only this invocation (broker port + disable native DevTools).
                cx_mcp_overrides = _build_codex_mcp_overrides(
                    cli_broker_port,
                    devtools_servers=_CODEX_BLOCKED_DEVTOOLS_SERVERS,
                    include_broker=True,
                )
                cmd[2:2] = cx_mcp_overrides
            if aid == "codex_local" and codex_uses_blocked_local_router(env) and not _native_codex_provider(acfg, model):
                if cli_broker_token and cli_broker_revoke:
                    cli_broker_revoke(cli_broker_token)
                return {
                    "ok": False, "adapter_id": aid, "error_kind": "blocked_local_router",
                    "error": "Seatbelt chặn Codex CLI kết nối tới 9Router nội bộ (localhost:20128).",
                    "duration_ms": 0,
                }

            sb_base = (WD_BLACK_SYSTEM / "Temp") if (WD_BLACK_SYSTEM / "Temp").is_dir() else cwd_path.parent
            sb_scratch_td = tempfile.TemporaryDirectory(dir=sb_base, prefix=f"sf_cli_sb_{aid}_")
            env["TMPDIR"] = sb_scratch_td.name
            if verify_port is not None:
                env["PLAYWRIGHT_BROWSERS_PATH"] = str(WD_BLACK_SYSTEM / "Caches/playwright")
            extra_read_dirs = _chat_attachment_dirs(conv_key) if aid in ("agy_local", "codex_local") else []
            try:
                extra_read_dirs.append(str(Path(binary_path).resolve().parent))
            except OSError:
                pass
            if cli_broker_port is not None:
                extra_read_dirs.append(str(SF_ROOT / "dashboard" / "mcp_servers" / "mcp_broker_bridge.py"))
            wrap_seatbelt_fn = wrap_cmd_in_seatbelt
            spawn_cmd, _ = wrap_cmd_in_seatbelt(
                cmd,
                execution_cwd=cwd_path,
                scratch_dir=sb_scratch_td.name,
                adapter_id=aid,
                readonly_workspace=is_effective_readonly,
                allow_docker_socket=bool(cli_caps.get("allow_docker_socket")),
                verify_port=verify_port,
                broker_port=cli_broker_port,
                chrome_cdp_ports=None,
                network_policy="adapter_only",
                extra_read_paths=extra_read_dirs,
            )
        except SandboxGateError as sb_exc:
            if cli_broker_token and cli_broker_revoke is not None:
                try:
                    cli_broker_revoke(cli_broker_token)
                except Exception:
                    pass
                cli_broker_token = ""
            if sb_scratch_td is not None:
                sb_scratch_td.cleanup()
            return {
                "ok": False,
                "adapter_id": aid,
                "error": f"CLI execution blocked (Seatbelt sandbox unavailable): {sb_exc}",
                "command_preview": cmd_preview,
                "duration_ms": 0,
            }

    prompt_file = None
    mcp_config_retry_count = 0
    stream_tool_events: list[dict[str, str]] = []
    stream_tool_idx: dict[str, int] = {}
    try:
        if stdin_payload is not None:
            # A seekable anonymous file avoids blocking cancellation on a full pipe.
            prompt_file = tempfile.TemporaryFile(dir=WD_BLACK_SYSTEM / "Temp")
            prompt_file.write(stdin_payload.encode("utf-8"))
            prompt_file.seek(0)

        for _attempt in range(2):
            if _attempt > 0:
                if prompt_file is not None:
                    prompt_file.seek(0)
                stdout_capture = _BoundedStreamCapture(max_bytes=MAX_STDOUT_CAPTURE_BYTES, keep_head_lines=16)
                stderr_capture = _BoundedStreamCapture(max_bytes=MAX_STDERR_CAPTURE_BYTES, keep_head_lines=4)
                stream_tool_events = []
                stream_tool_idx = {}
                activity_state = {"last": time.monotonic(), "saw_output": False}
                last_liveness_probe = activity_state["last"]
                last_pg_cpu = None
                child_io_grace_start = None
                quota_abort_state = {"reason": ""}
                timed_out = False
                timeout_reason = ""
                cancelled = False
                exit_code = -1

            proc = subprocess.Popen(
                spawn_cmd,
                cwd=str(cwd_path),
                env=env,
                stdin=prompt_file if prompt_file is not None else subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                errors="replace",
                bufsize=1,
                start_new_session=True,
            )

            def _drain_stdout() -> None:
                assert proc.stdout is not None
                last_stage = ""
                try:
                    for line in proc.stdout:
                        stdout_capture.append(line)
                        if line.strip():
                            activity_state["last"] = time.monotonic()
                            activity_state["saw_output"] = True
                            if not quota_abort_state["reason"]:
                                q_msg = _detect_fatal_quota_line(line, is_stderr=False)
                                if q_msg:
                                    quota_abort_state["reason"] = q_msg
                        want_progress = on_progress is not None or (
                            aid in ("agy_local", "codex_local")
                            and any(k in line for k in ("step_update", "command_execution", "file_change", "mcp_tool_call"))
                        )
                        if want_progress:
                            prog = _extract_progress_event(aid, line)
                            if prog:
                                te_raw = prog.get("tool_event")
                                if isinstance(te_raw, dict):
                                    _record_cli_tool_event(stream_tool_events, stream_tool_idx, te_raw)
                                if on_progress is not None:
                                    stage_val = str(prog.get("stage") or "")
                                    has_rich = bool(
                                        prog.get("text_delta")
                                        or prog.get("thought_delta")
                                        or te_raw
                                        or prog.get("step")
                                        or prog.get("preview")
                                    )
                                    if not has_rich and stage_val == last_stage:
                                        continue
                                    last_stage = stage_val
                                    try:
                                        on_progress(prog)
                                    except Exception:
                                        pass
                except Exception:
                    pass

            def _drain_stderr() -> None:
                assert proc.stderr is not None
                try:
                    for line in proc.stderr:
                        stderr_capture.append(line)
                        if not _is_startup_stderr_noise(line):
                            activity_state["last"] = time.monotonic()
                            activity_state["saw_output"] = True
                            if not quota_abort_state["reason"]:
                                q_msg = _detect_fatal_quota_line(line, is_stderr=True)
                                if q_msg:
                                    quota_abort_state["reason"] = q_msg
                except Exception:
                    pass

            t_out = threading.Thread(target=_drain_stdout, daemon=True)
            t_err = threading.Thread(target=_drain_stderr, daemon=True)
            t_out.start()
            t_err.start()

            while True:
                rc = proc.poll()
                if rc is not None:
                    exit_code = int(rc)
                    break
                if quota_abort_state["reason"]:
                    _terminate_proc_group(proc, grace_seconds=1.5)
                    exit_code = 1
                    break
                if cancel_event is not None and cancel_event.is_set():
                    cancelled = True
                    _terminate_proc_group(proc, grace_seconds=3.0)
                    exit_code = -15
                    break
                now_m = time.monotonic()
                idle_elapsed = now_m - activity_state["last"]
                wall_elapsed = now_m - started

                if max_wall is not None and wall_elapsed >= max_wall:
                    timed_out = True
                    timeout_reason = "wall"
                    _terminate_proc_group(proc, grace_seconds=3.0)
                    exit_code = -15
                    break

                effective_idle_limit = idle_timeout
                liveness_check_after = min(idle_timeout * 0.5, 30.0)
                liveness_interval = min(15.0, max(0.2, idle_timeout * 0.25))
                if (max_wall is None or max_wall > idle_timeout) and idle_elapsed >= liveness_check_after:
                    if (now_m - last_liveness_probe) >= liveness_interval:
                        pg = _probe_process_group_liveness(proc.pid)
                        last_liveness_probe = now_m
                        if pg is not None:
                            proc_count, total_cpu = pg
                            if last_pg_cpu is not None and (total_cpu - last_pg_cpu) >= 0.05:
                                activity_state["last"] = now_m
                                activity_state["saw_output"] = True
                                idle_elapsed = 0.0
                                child_io_grace_start = None
                                if on_progress is not None and (now_m - last_heartbeat_emit) >= 30.0 and wall_elapsed >= 30.0:
                                    last_heartbeat_emit = now_m
                                    try:
                                        on_progress({"stage": "Đang chạy tác vụ nền (tiến trình CLI vẫn đang hoạt động)...", "step": False})
                                    except Exception:
                                        pass
                            elif proc_count > 1:
                                if child_io_grace_start is None:
                                    child_io_grace_start = now_m
                                if (now_m - child_io_grace_start) < idle_timeout:
                                    effective_idle_limit = idle_timeout * 2.0
                            else:
                                child_io_grace_start = None
                            last_pg_cpu = total_cpu
                    elif child_io_grace_start is not None and (now_m - child_io_grace_start) < idle_timeout:
                        effective_idle_limit = idle_timeout * 2.0

                if idle_elapsed >= effective_idle_limit:
                    timed_out = True
                    if activity_state["saw_output"] and (max_wall is None or max_wall > idle_timeout):
                        timeout_reason = "idle"
                    else:
                        timeout_reason = "silent"
                    _terminate_proc_group(proc, grace_seconds=3.0)
                    exit_code = -15
                    break
                time.sleep(0.08)

            t_out.join(timeout=2.0)
            t_err.join(timeout=2.0)
            try:
                if proc.stdout and not t_out.is_alive():
                    proc.stdout.close()
            except Exception:
                pass
            try:
                if proc.stderr and not t_err.is_alive():
                    proc.stderr.close()
            except Exception:
                pass

            # Single budget-gated recovery for Codex startup MCP config parse failure
            # (e.g. `-c mcp_servers.chrome-devtools-shared.enabled=false` when absent from config.toml).
            if (
                _attempt == 0
                and aid == "codex_local"
                and base_codex_cmd is not None
                and wrap_seatbelt_fn is not None
                and sb_scratch_td is not None
                and not timed_out
                and not cancelled
                and not quota_abort_state["reason"]
                and exit_code != 0
                and not stdout_capture.getvalue().strip()
                and not stream_tool_events
            ):
                offending_mcp = extract_codex_mcp_config_error_server(stderr_capture.getvalue())
                elapsed_now = time.monotonic() - started
                rem_budget = (max_wall - elapsed_now) if max_wall is not None else (idle_timeout - elapsed_now)
                if offending_mcp and rem_budget > 1.0:
                    declared_mcps = _read_codex_declared_mcp_servers(env)
                    retry_devtools = tuple(
                        s for s in _CODEX_BLOCKED_DEVTOOLS_SERVERS
                        if s in declared_mcps and s != offending_mcp
                    )
                    retry_include_broker = offending_mcp != "sf-tool-broker"
                    retry_overrides = _build_codex_mcp_overrides(
                        cli_broker_port,
                        devtools_servers=retry_devtools,
                        include_broker=retry_include_broker,
                    )
                    if retry_overrides != cx_mcp_overrides:
                        retry_cmd = list(base_codex_cmd)
                        retry_cmd[2:2] = retry_overrides
                        try:
                            spawn_cmd, _ = wrap_seatbelt_fn(
                                retry_cmd,
                                execution_cwd=cwd_path,
                                scratch_dir=sb_scratch_td.name,
                                adapter_id=aid,
                                readonly_workspace=is_effective_readonly,
                                allow_docker_socket=bool(cli_caps.get("allow_docker_socket")),
                                verify_port=verify_port,
                                broker_port=cli_broker_port,
                                chrome_cdp_ports=None,
                                network_policy="adapter_only",
                                extra_read_paths=extra_read_dirs,
                            )
                            cmd = retry_cmd
                            cmd_preview = format_command_preview(cmd)
                            cx_mcp_overrides = retry_overrides
                            mcp_config_retry_count = 1
                            continue
                        except Exception:
                            pass
            break
    except Exception as exc:
        duration_ms = int((time.monotonic() - started) * 1000)
        return {
            "ok": False,
            "adapter_id": aid,
            "error": f"Failed to spawn CLI process: {exc}",
            "command_preview": cmd_preview,
            "duration_ms": duration_ms,
        }
    finally:
        if prompt_file is not None:
            prompt_file.close()
        if cli_broker_token and cli_broker_revoke is not None:
            try:
                cli_broker_revoke(cli_broker_token)
            except Exception:
                pass
        if sb_scratch_td is not None:
            try:
                sb_scratch_td.cleanup()
            except Exception:
                pass

    duration_ms = int((time.monotonic() - started) * 1000)
    stdout_text = stdout_capture.getvalue()
    stderr_text = stderr_capture.getvalue()

    # Parse the COMPLETE stdout/stderr before capping raw previews!
    parsed = parse_cli_output(aid, stdout_text, stderr_text)
    parsed_err = str(parsed.get("error") or "").strip()
    quota_fast_err = str(quota_abort_state.get("reason") or "").strip()
    ok = (not timed_out) and (not cancelled) and (not quota_fast_err) and (exit_code == 0) and (not parsed_err)

    error_msg = ""
    if cancelled:
        error_msg = "Đã dừng theo yêu cầu người dùng"
    elif quota_fast_err:
        error_msg = quota_fast_err[:600]
    elif timed_out:
        error_msg = _format_timeout_error(timeout_reason, idle_timeout, max_wall, duration_ms / 1000.0)
    elif exit_code != 0:
        if parsed_err:
            error_msg = parsed_err[:600]
        elif stderr_text.strip():
            err_snippet = stderr_text.strip().splitlines()
            error_msg = err_snippet[-1][:600]
        else:
            err_snippet = stdout_text.strip().splitlines()
            error_msg = (err_snippet[-1] if err_snippet else f"Exited with code {exit_code}")[:600]
    elif parsed_err:
        error_msg = parsed_err[:600]

    run_record = {
        "id": f"run-{int(time.time() * 1000)}",
        "timestamp": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "adapter_id": aid,
        "adapter_label": spec["label"],
        "is_probe": probe_mode,
        "ok": ok,
        "exit_code": exit_code,
        "timed_out": timed_out,
        "cancelled": cancelled,
        "duration_ms": duration_ms,
        "model": parsed.get("model_used") or model or "(default)",
        "cwd": str(cwd_path),
        "prompt": prompt[:500],
        "reply": parsed.get("reply") or "",
        "session_id": parsed.get("session_id") or session_id,
        "usage": parsed.get("usage") or {},
        "parsed_format": parsed.get("parsed_format", "text"),
        "command_preview": cmd_preview,
        "error": error_msg,
        "raw_stdout": _truncate_head_tail(stdout_text, 20_000),
        "raw_stderr": _truncate_head_tail(stderr_text, 20_000),
    }
    if stream_tool_events:
        run_record["tool_events"] = _trim_cli_tool_events(stream_tool_events)
    if mcp_config_retry_count > 0:
        run_record["mcp_config_retry_count"] = mcp_config_retry_count
    perm_info = parsed.get("permission_denied") or (
        extract_permission_denial_info(run_record) if not ok else None
    )
    if perm_info:
        run_record["permission_denied"] = perm_info
        if not ok:
            run_record["error_kind"] = "permission_denied"
    if not ok and not timed_out and not cancelled:
        err_fam = classify_cli_error_family(run_record)
        if err_fam:
            run_record["error_family"] = err_fam
            if err_fam == "codex_mcp_config_error" and aid == "codex_local":
                offending_mcp_final = extract_codex_mcp_config_error_server(run_record)
                run_record["error_kind"] = "mcp_config_error"
                run_record["error"] = _format_codex_mcp_config_error(offending_mcp_final, error_msg)

    _append_run(run_record)
    return run_record


# ── Unified Codex CLI -> API CLI (Astra 6.3) Fallback Engine ────────────────


def _collect_adapter_model_pool(
    adapter_id: str,
    available_models: list[str] | None = None,
    cfg: dict[str, Any] | None = None,
) -> list[str]:
    """Return deduplicated model IDs from explicit list + saved adapter config/cache/spec."""
    pool: list[str] = []
    seen: set[str] = set()

    def _add(m: Any) -> None:
        ms = _sanitize_model_name(m)
        if ms and ms not in seen:
            seen.add(ms)
            pool.append(ms)

    for m in available_models or ():
        _add(m)

    if not pool:
        try:
            loaded = cfg if isinstance(cfg, dict) else _load_config()
            acfg = (loaded.get("adapters") or {}).get(adapter_id) or {}
            _add(acfg.get("default_model"))
            mcache = acfg.get("models_cache") if isinstance(acfg.get("models_cache"), dict) else {}
            _add(mcache.get("cli_default_model"))
            for it in mcache.get("items") or ():
                if isinstance(it, dict):
                    _add(it.get("id"))
            spec = get_adapter_spec(adapter_id, loaded)
            if isinstance(spec, dict) and (spec.get("custom") or adapter_id == "codex_local"):
                _add(spec.get("default_model"))
                for sm in spec.get("suggested_models") or ():
                    _add(sm)
        except Exception:
            pass
    return pool


def is_codex_proxy_api_adapter(
    adapter_id: str,
    cfg: dict[str, Any] | None = None,
) -> bool:
    """Return True if `adapter_id` is an HTTP API gateway capable of serving Codex / Astra 6.3."""
    aid = str(adapter_id or "").strip()
    low = aid.lower()
    if not low or low == "codex_local":
        return False
    if low == "custom_api_9router" or ("9router" in low and (low.startswith("custom_api_") or low.endswith("_api"))):
        return True
    try:
        loaded = cfg if isinstance(cfg, dict) else _load_config()
        spec = get_adapter_spec(aid, loaded)
        if not isinstance(spec, dict) or str(spec.get("kind") or "").lower() != "api":
            return False
        if "9router" in low or "codex" in low:
            return True
        meta_blob = f"{spec.get('label', '')} {spec.get('provider', '')} {spec.get('description', '')}".lower()
        if "9router" in meta_blob or "6.3-astra" in meta_blob:
            return True
        acfg = (loaded.get("adapters") or {}).get(aid) or {}
        pool = _collect_adapter_model_pool(aid, cfg=loaded)
        if any("6.3-astra" in m.lower() for m in pool):
            return True
        if "6.3-astra" in str(acfg.get("default_model") or "").lower():
            return True
    except Exception:
        pass
    return False


def resolve_astra_model_for_adapter(
    adapter_id: str,
    available_models: list[str] | None = None,
    cfg: dict[str, Any] | None = None,
) -> str:
    """Resolve the canonical Astra 6.3 model ID for `codex_local` or any Codex-compatible API adapter.

    - `codex_local` -> `gpt-6.3-astra` (or `SF_CODEX_DEFAULT_MODEL`)
    - `custom_api_9router` / `*9router*` -> `cx/gpt-6.3-astra` (or `gpt-6.3-astra` if exposed bare)
    - Other `custom_api_*` / `*_api` -> `cx/gpt-6.3-astra` / `gpt-6.3-astra` when present in config/cache,
      otherwise adapter's non-review default (or `""` if unconfigured).
    """
    aid = str(adapter_id or "").strip()
    low = aid.lower()
    if not aid:
        return ""

    if aid == "codex_local":
        pool = [m for m in (available_models or ()) if _sanitize_model_name(m)]
        native = [m for m in pool if not m.lower().startswith("cx/")]
        search_pool = native or pool
        if search_pool:
            for target in (CODEX_ASTRA_MODEL, "gpt-6.3-astra"):
                if target in search_pool:
                    return target
            a63 = next((m for m in search_pool if "6.3-astra" in m.lower()), "")
            if a63:
                return a63
            astra = next((m for m in search_pool if "astra" in m.lower()), "")
            if astra:
                return astra
            return search_pool[0]
        return CODEX_ASTRA_MODEL

    is_9router = low == "custom_api_9router" or "9router" in low
    pool = _collect_adapter_model_pool(aid, available_models=available_models, cfg=cfg)
    if pool:
        non_review = [
            m for m in pool
            if "auto-review" not in m.lower() and not m.lower().endswith("-review")
        ]
        search_pool = non_review or pool
        for target in (
            CODEX_API_ASTRA_MODEL,
            "cx/gpt-6.3-astra",
            CODEX_ASTRA_MODEL,
            "gpt-6.3-astra",
        ):
            if target and target in search_pool:
                return target
        # Prefer base 6.3-astra variant over [1m] long-context alias when both exist
        a63_base = next(
            (m for m in search_pool if "6.3-astra" in m.lower() and "[1m]" not in m.lower()),
            "",
        )
        if a63_base:
            return a63_base
        a63_any = next((m for m in search_pool if "6.3-astra" in m.lower()), "")
        if a63_any:
            return a63_any
        for target in ("cx/gpt-6.2-astra", "gpt-6.2-astra"):
            if target in search_pool:
                return target
        if is_9router and available_models is None:
            return CODEX_API_ASTRA_MODEL
        return search_pool[0]

    if is_9router:
        return CODEX_API_ASTRA_MODEL
    return ""


def find_codex_api_fallback_adapters(
    verified_adapter_ids: list[str] | set[str] | tuple[str, ...] | None = None,
    cfg: dict[str, Any] | None = None,
) -> list[tuple[str, str]]:
    """Return ordered `[(api_adapter_id, astra_6_3_model_id)]` fallback candidates for `codex_local`.

    Priority:
      1. `custom_api_9router` (`cx/gpt-6.3-astra`)
      2. Other `*9router*` HTTP API adapters
      3. Other `custom_api_*` adapters exposing Astra 6.3 / Codex models
      4. Other `custom_api_*` HTTP API adapters
      5. `openai_api` (only when configured & verified / tested)

    When `verified_adapter_ids` is provided (Control Plane AC-18 mode), ONLY adapters present
    in `verified_adapter_ids` are returned. When `verified_adapter_ids` is None (AI CLI
    Playground standalone mode), requires valid credentials and either Codex proxy match or
    a passing `last_test`.
    """
    loaded = cfg if isinstance(cfg, dict) else _load_config()
    specs = get_all_adapter_specs(loaded)
    spec_map = {str(s.get("id") or ""): s for s in specs if isinstance(s, dict) and s.get("id")}
    adapters_cfg = loaded.get("adapters") if isinstance(loaded.get("adapters"), dict) else {}

    verified_set: set[str] | None = (
        {str(x).strip() for x in verified_adapter_ids if str(x).strip()}
        if verified_adapter_ids is not None
        else None
    )

    candidate_ids: list[str] = []
    if verified_set is not None:
        for aid in sorted(verified_set):
            if aid == "codex_local":
                continue
            sp = spec_map.get(aid)
            is_api = (
                (isinstance(sp, dict) and str(sp.get("kind") or "").lower() == "api")
                or aid.startswith("custom_api_")
                or aid.endswith("_api")
            )
            if is_api:
                candidate_ids.append(aid)
    else:
        for aid, sp in spec_map.items():
            if aid == "codex_local" or str(sp.get("kind") or "").lower() != "api":
                continue
            acfg = adapters_cfg.get(aid) if isinstance(adapters_cfg.get(aid), dict) else {}
            env = _build_env(acfg.get("env_overrides"), adapter_id=aid)
            _, base_url, api_key, key_source = _resolve_api_credentials(sp, acfg, env)
            if not base_url or (not api_key and key_source != "local"):
                continue
            last_ok = str((acfg.get("last_test") or {}).get("status") or "").lower() == "pass"
            if last_ok or is_codex_proxy_api_adapter(aid, loaded):
                candidate_ids.append(aid)

    def _rank(aid: str) -> tuple[int, str]:
        low = aid.lower()
        if low == "custom_api_9router":
            return (0, low)
        if "9router" in low:
            return (1, low)
        if low.startswith("custom_api_") and is_codex_proxy_api_adapter(aid, loaded):
            return (2, low)
        if is_codex_proxy_api_adapter(aid, loaded):
            return (3, low)
        if low.startswith("custom_api_"):
            return (4, low)
        if low == "openai_api":
            return (5, low)
        return (6, low)

    candidate_ids.sort(key=_rank)
    out: list[tuple[str, str]] = []
    seen: set[str] = set()
    for aid in candidate_ids:
        if aid in seen:
            continue
        # Only include Codex-compatible APIs (9router, custom_api_*, or APIs exposing Astra 6.3 / OpenAI)
        low = aid.lower()
        if not (
            low.startswith("custom_api_")
            or is_codex_proxy_api_adapter(aid, loaded)
            or low == "openai_api"
        ):
            continue
        seen.add(aid)
        mdl = resolve_astra_model_for_adapter(aid, cfg=loaded)
        out.append((aid, mdl))
    return out


def classify_codex_fallback_error(
    run_or_error: dict[str, Any] | str,
    stderr_text: str = "",
    *,
    fallback_on_timeout: bool = False,
) -> tuple[bool, str]:
    """Classify whether a `codex_local` failure should trigger immediate API CLI fallback."""
    if isinstance(run_or_error, dict):
        if run_or_error.get("cancelled"):
            return False, "cancelled"
        if run_or_error.get("permission_denied") or run_or_error.get("error_kind") == "permission_denied":
            return False, "permission_denied"
        if run_or_error.get("error_kind") == "blocked_local_router":
            return True, "permission_denied"
        err_text = str(run_or_error.get("error") or "")
        stderr_combined = str(stderr_text or run_or_error.get("raw_stderr") or "")
        timed_out = bool(run_or_error.get("timed_out"))
    else:
        err_text = str(run_or_error or "")
        stderr_combined = str(stderr_text or "")
        timed_out = False

    err_low = err_text.lower()
    combined = f"{err_text}\n{stderr_combined}".lower()
    if any(tok in combined for tok in _CODEX_FB_BINARY_UNAVAILABLE_TOKENS):
        return True, "binary_unavailable"
    if any(tok in combined for tok in _CODEX_FB_QUOTA_TOKENS) or _CODEX_FB_QUOTA_STATUS_RE.search(combined):
        return True, "quota_exhausted"
    if any(tok in combined for tok in _CODEX_FB_MODEL_UNSUPPORTED_TOKENS):
        return True, "model_unsupported"
    if timed_out or any(tok in err_low for tok in _CODEX_FB_TIMEOUT_TOKENS):
        return bool(fallback_on_timeout), "timeout"
    clean_err = "\n".join(ln for ln in err_text.splitlines() if not _CODEX_MCP_NOISE_RE.search(ln)).lower()
    clean_stderr = "\n".join(ln for ln in stderr_combined.splitlines() if not _CODEX_MCP_NOISE_RE.search(ln)).lower()
    clean_comb = f"{clean_err}\n{clean_stderr}"
    if any(tok in clean_comb for tok in _CODEX_FB_AUTH_TOKENS) or _CODEX_FB_AUTH_STATUS_RE.search(clean_comb):
        return True, "auth_error"
    # Codex sometimes exits before emitting its first JSON event under Seatbelt.
    # Never replay an already-started turn for a tool-level EPERM.
    if err_low.strip() == "error: operation not permitted (os error 1)" and (
        not isinstance(run_or_error, dict) or not (run_or_error.get("raw_stdout") or run_or_error.get("reply"))
    ):
        return True, "permission_denied"
    if any(tok in combined for tok in _CODEX_FB_PERM_TOKENS):
        return True, "permission_denied"
    return False, "other"


def execute_prompt_with_codex_api_fallback(
    body: dict[str, Any],
    *,
    verified_adapter_ids: list[str] | set[str] | tuple[str, ...] | None = None,
    allow_api_fallback: bool = True,
    allow_write_fallback: bool = False,
    fallback_on_timeout: bool = False,
    skip_codex_cli: bool = False,
    skip_reason: str = "",
    http_prompt: str | Callable[[], str] | None = None,
    http_context_note: str = "",
    cancel_event: threading.Event | None = None,
    on_progress: Callable[[dict[str, Any]], None] | None = None,
    concurrency_governor: Any = None,
    slot_owner_id: str = "",
) -> dict[str, Any]:
    """Execute `body` via `execute_prompt()`, automatically falling back `codex_local` -> API CLI (Astra 6.3).

    Safety invariants:
      - Never falls back when `_probe_mode=True` (adapter health probes must test the exact target).
      - Never falls back when `allow_api_fallback=False`.
      - Never falls back on user cancellation.
      - Enforces `readonly=True` on fallback unless `allow_write_fallback=True` (agentic HTTP workspace tools).
      - Always uses the canonical Astra 6.3 model (`gpt-6.3-astra` on `codex_local`, `cx/gpt-6.3-astra` on 9Router).
    """
    req = dict(body or {})
    aid = str(req.get("adapter_id") or "").strip()
    probe_mode = bool(req.get("_probe_mode", False))

    if aid != "codex_local" or probe_mode or not allow_api_fallback:
        return execute_prompt(
            req,
            cancel_event=cancel_event,
            on_progress=on_progress,
            concurrency_governor=concurrency_governor,
            slot_owner_id=slot_owner_id,
        )

    # Normalize blank or legacy cx/* Codex CLI model to Astra 6.3
    raw_model = _sanitize_model_name(req.get("model"))
    if not raw_model or raw_model.lower().startswith("cx/"):
        req["model"] = CODEX_ASTRA_MODEL
    primary_model = str(req.get("model") or CODEX_ASTRA_MODEL).strip()

    fallbacks = find_codex_api_fallback_adapters(verified_adapter_ids=verified_adapter_ids)
    primary_run: dict[str, Any] | None = None
    failover_reason = ""
    failover_kind = ""

    if skip_codex_cli and fallbacks:
        failover_reason = str(skip_reason or "codex_local đang trong thời gian cooldown quota")[:240]
        failover_kind = "quota_exhausted"
    else:
        primary_run = execute_prompt(
            req,
            cancel_event=cancel_event,
            on_progress=on_progress,
            concurrency_governor=concurrency_governor,
            slot_owner_id=slot_owner_id,
        )
        if primary_run.get("ok") or primary_run.get("cancelled") or (cancel_event is not None and cancel_event.is_set()):
            return primary_run
        should_fb, fb_kind = classify_codex_fallback_error(
            primary_run,
            fallback_on_timeout=fallback_on_timeout,
        )
        if not should_fb or not fallbacks or (allow_write_fallback and primary_run.get("tool_events")):
            return primary_run
        failover_kind = fb_kind
        failover_reason = str(primary_run.get("error") or primary_run.get("raw_stderr") or fb_kind)[:240]

    last_res: dict[str, Any] = primary_run or {
        "ok": False,
        "adapter_id": "codex_local",
        "model": primary_model,
        "error": failover_reason or "Codex CLI unavailable",
    }
    if callable(http_prompt):
        http_prompt = http_prompt()
    base_http_prompt = str(http_prompt if http_prompt is not None else req.get("prompt") or "").strip()
    if http_context_note and base_http_prompt and http_context_note not in base_http_prompt:
        base_http_prompt = f"{http_context_note.strip()}\n\n{base_http_prompt}"

    for fb_aid, fb_model in fallbacks:
        if cancel_event is not None and cancel_event.is_set():
            break
        eff_fb_model = fb_model or resolve_astra_model_for_adapter(fb_aid)
        if on_progress is not None:
            try:
                on_progress({
                    "stage": f"↪ codex_local ({failover_kind or 'fallback'}) → chuyển sang {fb_aid} ({eff_fb_model or 'Astra 6.3'})...",
                    "adapter_id": fb_aid,
                    "model": eff_fb_model,
                    "step": False,
                })
            except Exception:
                pass
        fb_req = dict(req)
        fb_req["adapter_id"] = fb_aid
        fb_req["model"] = eff_fb_model
        fb_req["prompt"] = base_http_prompt
        fb_req["session_id"] = ""
        fb_mode = normalize_execution_mode(
            req.get("execution_mode"), readonly=not allow_write_fallback or bool(req.get("readonly"))
        ) or "auto"
        fb_req["readonly"] = fb_mode == "review"
        fb_req["execution_mode"] = fb_mode
        if "enable_tools" in req:
            fb_req["enable_tools"] = bool(req.get("enable_tools"))
        fb_run = execute_prompt(
            fb_req,
            cancel_event=cancel_event,
            on_progress=on_progress,
            concurrency_governor=concurrency_governor,
            slot_owner_id=f"{slot_owner_id}:fb:{fb_aid}" if slot_owner_id else "",
        )
        fb_run["failover_from"] = f"codex_local/{primary_model}"
        fb_run["failover_reason"] = failover_reason
        fb_run["failover_kind"] = failover_kind
        last_res = fb_run
        if fb_run.get("ok") or fb_run.get("cancelled") or (not fb_req["readonly"] and fb_run.get("tool_events")):
            return fb_run
        fb_retry, _ = classify_codex_fallback_error(fb_run, fallback_on_timeout=fallback_on_timeout)
        if not fb_retry:
            return fb_run

    return last_res
