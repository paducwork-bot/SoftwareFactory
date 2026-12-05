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
import threading
import time
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

_DASHBOARD_DIR = str(Path(__file__).resolve().parent)
if _DASHBOARD_DIR not in sys.path:
    sys.path.insert(0, _DASHBOARD_DIR)

from adapters.parsing import (  # noqa: E402, F401
    _extract_progress_event,
    _extract_text_from_obj,
    _extract_usage_from_obj,
    _format_agy_tool_progress,
    _format_timeout_error,
    _is_startup_stderr_noise,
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
SECRET_KEY_RE = re.compile(r"(KEY|TOKEN|SECRET|PASSWORD|AUTH|COOKIE)", re.IGNORECASE)
MASK_SENTINEL = "••••••••"
SYNTHETIC_SESSION_PREFIXES: tuple[str, ...] = ("sess_", "plan_")


def _sanitize_cli_session_id(session_id: str | None) -> str:
    """Return `session_id` only if it is a real external CLI session ID.
    Never forward SoftwareFactory synthetic placeholders (`sess_*`, `plan_*`) to CLI flags."""
    sid = str(session_id or "").strip()
    if not sid or sid.startswith(SYNTHETIC_SESSION_PREFIXES):
        return ""
    return sid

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
        "label": "Claude Code",
        "icon": "CC",
        "brand_svg": "/assets/brands/claude-color.svg",
        "binaries": ["claude"],
        "provider": "Anthropic",
        "short_desc": "Claude subscription or Anthropic API key",
        "description": "Anthropic Claude Code CLI — headless -p + --output-format json, hỗ trợ --resume & plan mode.",
        "default_model": "",
        "suggested_models": ["sonnet", "opus", "haiku"],
        "primary_env_key": "ANTHROPIC_API_KEY",
        "env_keys": ["ANTHROPIC_API_KEY"],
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
        "label": "OpenAI Codex",
        "icon": "CX",
        "brand_svg": "/assets/brands/codex-color.svg",
        "binaries": ["codex"],
        "provider": "OpenAI",
        "short_desc": "ChatGPT subscription or OpenAI API key",
        "description": "OpenAI Codex CLI — chạy non-interactive qua `codex exec --json` với sandbox & workspace scoping.",
        "default_model": "",
        "suggested_models": ["gpt-6-astra", "gpt-6.1-sol", "gpt-6-sol", "gpt-6-luna", "gpt-5.6-sol", "gpt-5.5"],
        "primary_env_key": "OPENAI_API_KEY",
        "env_keys": ["OPENAI_API_KEY", "CODEX_API_KEY"],
        "auth_paths": [
            str(HOME_DIR / ".codex/auth.json"),
            str(HOME_DIR / ".codex/config.toml"),
        ],
        "login_cmd": "codex login",
        "supports_resume": False,
        "supports_json": True,
        "install_cmd": "source /Volumes/WD_BLACK/System/Scripts/wd_black_env.sh && npm install -g @openai/codex",
        "docs_url": "https://github.com/openai/codex",
    },
    {
        "id": "opencode_local",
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
        "env_keys": ["ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GEMINI_API_KEY", "OPENROUTER_API_KEY"],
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
        "auth_paths": [],
        "login_cmd": "ollama serve",
        "supports_resume": False,
        "supports_json": False,
        "install_cmd": "brew install ollama  # export OLLAMA_MODELS=/Volumes/WD_BLACK/System/Caches/ollama",
        "docs_url": "https://ollama.com",
    },
    {
        "id": "custom_cli",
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
        "auth_paths": [],
        "login_cmd": "",
        "supports_resume": False,
        "supports_json": False,
        "install_cmd": "",
        "docs_url": "",
    },
]

ADAPTER_MAP: dict[str, dict[str, Any]] = {a["id"]: a for a in ADAPTER_SPECS}


# ── Env & Persistence Helpers ────────────────────────────────

def _build_env(env_overrides: dict[str, str] | None = None, adapter_id: str = "") -> dict[str, str]:
    env = dict(os.environ)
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

    if env_overrides:
        for k, v in env_overrides.items():
            k_clean = str(k).strip()
            if k_clean and v is not None and v != MASK_SENTINEL:
                env[k_clean] = str(v)
    return env


def _load_config() -> dict[str, Any]:
    if CONFIG_PATH.is_file():
        try:
            data = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                data.setdefault("adapters", {})
                data.setdefault("default_adapter", "")
                return data
        except Exception:
            pass
    return {"default_adapter": "", "adapters": {}}


def _save_config(cfg: dict[str, Any]) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    tmp = CONFIG_PATH.with_suffix(f".json.tmp.{os.getpid()}.{threading.get_ident()}")
    tmp.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, CONFIG_PATH)
    try:
        os.chmod(CONFIG_PATH, 0o600)
    except OSError:
        pass


def _load_runs() -> list[dict[str, Any]]:
    if RUNS_PATH.is_file():
        try:
            data = json.loads(RUNS_PATH.read_text(encoding="utf-8"))
            if isinstance(data, list):
                return data[:MAX_RUN_HISTORY]
        except Exception:
            pass
    return []


def _append_run(entry: dict[str, Any]) -> None:
    with _LOCK:
        runs = _load_runs()
        runs.insert(0, entry)
        runs = runs[:MAX_RUN_HISTORY]
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        tmp = RUNS_PATH.with_suffix(f".json.tmp.{os.getpid()}.{threading.get_ident()}")
        tmp.write_text(json.dumps(runs, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, RUNS_PATH)


def _mask_env_dict(env_overrides: dict[str, str] | None) -> dict[str, str]:
    masked: dict[str, str] = {}
    for k, v in (env_overrides or {}).items():
        if SECRET_KEY_RE.search(k) and v:
            masked[k] = MASK_SENTINEL
        else:
            masked[k] = str(v)
    return masked


def _resolve_binary(spec: dict[str, Any], adapter_cfg: dict[str, Any], env: dict[str, str]) -> str | None:
    override = (adapter_cfg.get("binary_override") or "").strip()
    if override:
        p = Path(override).expanduser()
        if p.is_file() and os.access(p, os.X_OK):
            return str(p)
        found = shutil.which(override, path=env.get("PATH"))
        if found:
            return found

    if spec["id"] == "custom_cli":
        tpl = (adapter_cfg.get("command_template") or "").strip()
        if tpl:
            try:
                toks = shlex.split(tpl)
                if toks:
                    p = Path(toks[0]).expanduser()
                    if p.is_file() and os.access(p, os.X_OK):
                        return str(p)
                    return shutil.which(toks[0], path=env.get("PATH"))
            except ValueError:
                return None
        return None

    for name in spec.get("binaries", []):
        found = shutil.which(name, path=env.get("PATH"))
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
    host = (env.get("OLLAMA_HOST") or "http://127.0.0.1:11434").rstrip("/")
    if not host.startswith("http"):
        host = f"http://{host}"
    try:
        req = urllib.request.Request(f"{host}/api/tags")
        with urllib.request.urlopen(req, timeout=1.5) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
            models = [m.get("name", "") for m in data.get("models", []) if m.get("name")]
            return True, models
    except Exception:
        return False, []


def _check_auth(spec: dict[str, Any], env: dict[str, str]) -> tuple[str, str, str]:
    """Inspect auth readiness without exposing secrets. Returns (status, billing_type, details)."""
    aid = spec["id"]
    if aid == "ollama_local":
        up, models = _check_ollama_daemon(env)
        if up:
            return "ready", "local", f"Ollama daemon active ({len(models)} models)"
        return "missing", "local", "Ollama daemon not running (`ollama serve`)"

    if aid == "custom_cli":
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


def _validate_cwd(raw_cwd: str | None) -> Path:
    if not raw_cwd:
        return SF_ROOT
    candidate = Path(raw_cwd)
    if not candidate.is_absolute():
        candidate = SF_ROOT / candidate
    resolved = candidate.resolve()
    root_resolved = SF_ROOT.resolve()
    try:
        resolved.relative_to(root_resolved)
    except ValueError:
        raise ValueError(f"Working directory must be inside {SF_ROOT}")
    if not resolved.is_dir():
        raise ValueError(f"Directory does not exist: {resolved}")
    return resolved


# ── Command Builder & Structured Output Parser ───────────────

def normalize_execution_mode(
    raw_mode: str | None = "",
    *,
    readonly: bool = False,
    probe_mode: bool = False,
) -> str:
    """Normalize chat execution mode into ('', 'review', 'auto', 'turbo').

    Returns '' only when caller omitted both execution_mode and readonly/probe flags.
    """
    if probe_mode or readonly:
        return "review"
    m = str(raw_mode or "").strip().lower()
    if not m:
        return ""
    if m in ("review", "request_review", "request-review", "readonly", "read-only", "qa", "plan"):
        return "review"
    if m in ("turbo", "full_auto", "full-auto", "yolo", "danger"):
        return "turbo"
    return "auto"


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
    extra_raw = (cfg.get("extra_args") or "").strip()
    extra_args = shlex.split(extra_raw) if extra_raw else []
    use_model = (model or cfg.get("default_model") or "").strip()
    session_id = _sanitize_cli_session_id(session_id)
    eff_mode = normalize_execution_mode(execution_mode, readonly=readonly, probe_mode=probe_mode)
    is_ro = probe_mode or readonly or eff_mode == "review"

    if adapter_id == "agy_local":
        cmd = [binary_path, "-p", prompt]
        has_output_fmt = any(a == "--output-format" or a.startswith("--output-format=") for a in extra_args)
        has_print_timeout = any(a == "--print-timeout" or a.startswith("--print-timeout=") for a in extra_args)
        has_mode_flag = any(a == "--mode" or a.startswith("--mode=") for a in extra_args)
        has_skip_perm = "--dangerously-skip-permissions" in extra_args
        has_disable_slash = "--disable-slash-commands" in extra_args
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
            cmd += ["--conversation", session_id]
        if probe_mode:
            if not has_disable_slash:
                cmd += ["--disable-slash-commands"]
        elif eff_mode == "review":
            # Request Review / Read-only: keep default read tools without triggering interactive
            # `agy --mode plan` approval workflow; disable slash expansion in print mode.
            if not has_disable_slash:
                cmd += ["--disable-slash-commands"]
        elif eff_mode == "turbo":
            if not has_disable_slash:
                cmd += ["--disable-slash-commands"]
            if not has_skip_perm:
                cmd += ["--dangerously-skip-permissions"]
        elif eff_mode == "auto":
            if not has_disable_slash:
                cmd += ["--disable-slash-commands"]
            if not has_mode_flag and not has_skip_perm:
                cmd += ["--mode", str(cfg.get("mode") or "auto")]
        elif cfg.get("mode") and not has_mode_flag:
            cmd += ["--mode", str(cfg["mode"])]
        return cmd + extra_args

    if adapter_id == "gemini_local":
        cmd = [binary_path, "-p", prompt, "--output-format", "json"]
        if use_model:
            cmd += ["-m", use_model]
        if session_id:
            cmd += ["--resume", session_id]
        has_yolo = any(a in ("-y", "--yolo", "--approval-mode") or a.startswith("--approval-mode=") for a in extra_args)
        if eff_mode == "turbo" and not has_yolo:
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
        if use_model:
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
        return cmd + extra_args + [prompt]

    if adapter_id == "opencode_local":
        cmd = [binary_path, "run", "--format", "json"]
        if use_model:
            cmd += ["-m", use_model]
        return cmd + extra_args + [prompt]

    if adapter_id == "cursor_local":
        cmd = [binary_path, "-p", prompt, "--output-format", "json"]
        if use_model:
            cmd += ["--model", use_model]
        return cmd + extra_args

    if adapter_id == "ollama_local":
        chosen = use_model or "llama3.2"
        return [binary_path, "run", chosen, prompt] + extra_args

    if adapter_id == "custom_cli":
        tpl = (cfg.get("command_template") or "").strip()
        if not tpl:
            raise ValueError("Custom CLI chưa cấu hình Command Template (vd: `llm -m {model} {prompt}`)")
        tokens = shlex.split(tpl)
        if not tokens:
            raise ValueError("Command Template trống")
        cmd = []
        has_prompt_placeholder = False
        for tok in tokens:
            if "{prompt}" in tok:
                has_prompt_placeholder = True
                tok = tok.replace("{prompt}", prompt)
            if "{model}" in tok:
                tok = tok.replace("{model}", use_model)
            if "{cwd}" in tok:
                tok = tok.replace("{cwd}", cwd)
            cmd.append(tok)
        cmd[0] = binary_path
        if not has_prompt_placeholder:
            cmd.append(prompt)
        return cmd + extra_args

    raise ValueError(f"Unknown adapter: {adapter_id}")


_PREVIEW_SECRET_RE = re.compile(
    r"(sk-[A-Za-z0-9_\-]{12,}|AIza[0-9A-Za-z_\-]{20,}|gh[pousr]_[A-Za-z0-9]{16,}|Bearer\s+[A-Za-z0-9._\-]{16,})",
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
    return items


_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_MODEL_CACHE_TTL_SECONDS = 600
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
    if not force_refresh and aid in _MODEL_CACHE:
        cached = _MODEL_CACHE[aid]
        if (now_mono - cached.get("_ts", 0.0)) < _MODEL_CACHE_TTL_SECONDS:
            return cached

    # 2. Disk-persisted CLI model cache (instant cold-start; refreshed explicitly or when empty)
    disk_cache = acfg.get("models_cache") if isinstance(acfg.get("models_cache"), dict) else None
    if not force_refresh and binary_path and disk_cache and disk_cache.get("items"):
        res = {
            "items": disk_cache["items"],
            "models": [it["id"] for it in disk_cache["items"] if isinstance(it, dict) and it.get("id")],
            "cli_default_model": str(disk_cache.get("cli_default_model") or ""),
            "source": "cli_cache",
            "synced_at": str(disk_cache.get("synced_at") or ""),
            "_ts": now_mono,
        }
        _MODEL_CACHE[aid] = res
        return res

    # 3. Live discovery from installed CLI
    live_items: list[dict[str, Any]] = []
    cli_default = ""
    if binary_path:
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
            "cli_default_model": cli_default,
            "source": "cli_live",
            "synced_at": synced_at,
            "_ts": now_mono,
        }
        _MODEL_CACHE[aid] = res
        try:
            with _LOCK:
                cfg = _load_config()
                entry = cfg.setdefault("adapters", {}).setdefault(aid, {})
                entry["models_cache"] = {
                    "items": live_items,
                    "cli_default_model": cli_default,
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
            "cli_default_model": str(disk_cache.get("cli_default_model") or ""),
            "source": "cli_cache",
            "synced_at": str(disk_cache.get("synced_at") or ""),
            "_ts": now_mono,
        }
        _MODEL_CACHE[aid] = res
        return res

    # 5. Static fallback from ADAPTER_SPECS
    fb = [
        {"id": m, "label": m, "source": "fallback", "is_default": False}
        for m in spec.get("suggested_models", [])
    ]
    res = {
        "items": fb,
        "models": [it["id"] for it in fb],
        "cli_default_model": "",
        "source": "fallback",
        "synced_at": "",
        "_ts": now_mono,
    }
    _MODEL_CACHE[aid] = res
    return res


def list_adapters(*, refresh_models: bool = False) -> dict[str, Any]:
    """Discover all local AI CLIs, their status, auth readiness, live models, config, and recent runs."""
    with _LOCK:
        cfg = _load_config()
        runs = _load_runs()

    default_adapter = cfg.get("default_adapter", "")
    adapters_out: list[dict[str, Any]] = []
    installed_ids: list[str] = []

    for spec in ADAPTER_SPECS:
        aid = spec["id"]
        acfg = cfg.get("adapters", {}).get(aid, {})
        env = _build_env(acfg.get("env_overrides"), adapter_id=aid)
        binary_path = _resolve_binary(spec, acfg, env)
        installed = bool(binary_path)

        version = ""
        version_warn = ""
        if installed and binary_path:
            installed_ids.append(aid)
            if aid != "custom_cli":
                version, version_warn = _probe_version(binary_path, env)

        auth_status, billing_type, auth_details = _check_auth(spec, env)
        model_info = _discover_adapter_models(
            spec,
            binary_path if installed else None,
            env,
            acfg,
            force_refresh=refresh_models,
        )
        models = list(model_info.get("models") or [])
        model_items = list(model_info.get("items") or [])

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

        adapters_out.append({
            "id": aid,
            "label": spec["label"],
            "icon": spec["icon"],
            "brand_svg": spec.get("brand_svg", ""),
            "provider": spec["provider"],
            "short_desc": spec.get("short_desc", ""),
            "description": spec["description"],
            "binaries": spec["binaries"],
            "primary_env_key": spec.get("primary_env_key", ""),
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
            "cli_default_model": model_info.get("cli_default_model", ""),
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
                "timeout_seconds": int(acfg.get("timeout_seconds") or 90),
                "mode": acfg.get("mode", ""),
                "command_template": acfg.get("command_template", ""),
                "env_overrides": _mask_env_dict(acfg.get("env_overrides")),
            },
        })

    if not default_adapter or default_adapter not in installed_ids:
        default_adapter = installed_ids[0] if installed_ids else "gemini_local"

    return {
        "ok": True,
        "default_adapter": default_adapter,
        "summary": {
            "total": len(adapters_out),
            "installed": len(installed_ids),
            "connected": sum(1 for a in adapters_out if a["connection_state"] == "connected"),
            "host": socket.gethostname(),
        },
        "adapters": adapters_out,
        "workspaces": list_workspaces(),
        "recent_runs": runs[:20],
    }


def save_adapter_config(body: dict[str, Any]) -> dict[str, Any]:
    aid = (body.get("adapter_id") or "").strip()
    if aid not in ADAPTER_MAP:
        return {"ok": False, "error": f"Unknown adapter: {aid}"}

    with _LOCK:
        cfg = _load_config()
        existing = cfg.setdefault("adapters", {}).get(aid, {})

        if "binary_override" in body:
            existing["binary_override"] = str(body.get("binary_override") or "").strip()
        if "default_model" in body:
            existing["default_model"] = str(body.get("default_model") or "").strip()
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
                    shlex.split(tpl)
                except ValueError as exc:
                    return {"ok": False, "error": f"Invalid command_template syntax: {exc}"}
            existing["command_template"] = tpl
        if "env_overrides" in body and isinstance(body["env_overrides"], dict):
            prev_env = existing.get("env_overrides") or {}
            merged: dict[str, str] = {}
            for k, v in body["env_overrides"].items():
                k_clean = str(k).strip()
                if not k_clean:
                    continue
                v_str = str(v or "")
                if v_str == MASK_SENTINEL and k_clean in prev_env:
                    merged[k_clean] = prev_env[k_clean]
                elif v_str:
                    merged[k_clean] = v_str
            existing["env_overrides"] = merged

        cfg["adapters"][aid] = existing
        if body.get("set_as_default"):
            cfg["default_adapter"] = aid
        _save_config(cfg)

    return {"ok": True, "adapter_id": aid, "default_adapter": cfg.get("default_adapter", "")}


def test_environment(body: dict[str, Any]) -> dict[str, Any]:
    """
    Paperclip-style `testEnvironment()` preflight + optional live Hello Probe.
    Checks: binary -> cwd -> auth -> live prompt ("Reply with exactly: PONG").
    """
    aid = (body.get("adapter_id") or "").strip()
    if aid not in ADAPTER_MAP:
        return {"ok": False, "error": f"Unknown adapter: {aid}"}

    spec = ADAPTER_MAP[aid]
    run_probe = bool(body.get("run_probe", True))
    model = (body.get("model") or "").strip()
    timeout_seconds = max(10, min(180, int(body.get("timeout_seconds") or 45)))

    with _LOCK:
        cfg = _load_config()
        acfg = cfg.get("adapters", {}).get(aid, {})

    env = _build_env(acfg.get("env_overrides"), adapter_id=aid)
    checks: list[dict[str, Any]] = []

    # 1. Binary check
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
    auth_status, billing_type, auth_details = _check_auth(spec, env)
    checks.append({
        "code": f"auth_{auth_status}",
        "level": "info" if auth_status == "ready" else "warn",
        "message": f"Auth ({billing_type}): {auth_details}",
        "hint": "" if auth_status == "ready" else "Đăng nhập CLI trên terminal hoặc cấu hình API Key trong tab Connection & Auth.",
    })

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
        self._head: list[str] = []
        self._tail: collections.deque[str] = collections.deque()
        self._tail_bytes = 0
        self.line_count = 0
        self.truncated = False

    def append(self, line: str) -> None:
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
        if not self._tail:
            return "".join(self._head)
        return "".join(self._head) + "".join(self._tail)

    def __bool__(self) -> bool:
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
    idle = max(0.05, float(timeout_seconds))
    if max_wall_seconds is not None:
        if float(max_wall_seconds) <= 0:
            return idle, None
        return idle, max(idle, min(float(MAX_WALL_SECONDS), float(max_wall_seconds)))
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
    def __init__(self, key: tuple[str, str, str, bool], cmd: list[str], cwd: str, env: dict[str, str]) -> None:
        self.key = key
        self.cmd = cmd
        self.cwd = cwd
        self.env = env
        self.lock = threading.Lock()
        self.last_used = time.monotonic()
        self.session_id = ""
        self.stderr_buf: collections.deque[tuple[int, str]] = collections.deque(maxlen=400)
        self.stderr_seq = 0
        self.stderr_last_activity = 0.0
        self.stdout_queue: queue.Queue[str | None] = queue.Queue()
        self.proc = subprocess.Popen(
            cmd,
            cwd=cwd,
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            errors="replace",
            bufsize=1,
            start_new_session=True,
        )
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
                self.stderr_seq += 1
                self.stderr_buf.append((self.stderr_seq, line))
                if not _is_startup_stderr_noise(line):
                    self.stderr_last_activity = time.monotonic()
        except Exception:
            pass

    def is_alive(self) -> bool:
        return self.proc.poll() is None and self.proc.stdin is not None and self.proc.stdout is not None

    def close(self) -> None:
        for s in (self.proc.stdin, self.proc.stdout, self.proc.stderr):
            if s is not None:
                try:
                    s.close()
                except Exception:
                    pass
        if self.proc.poll() is None:
            _terminate_proc_group(self.proc, grace_seconds=1.5)


class PersistentAgySessionPool:
    """Thread-safe LRU pool of warm `agy --input-format stream-json` processes."""

    def __init__(self, max_workers: int = _AGY_PERSISTENT_MAX_WORKERS, idle_ttl: float = _AGY_PERSISTENT_IDLE_TTL) -> None:
        self._lock = threading.Lock()
        self._workers: dict[tuple[str, str, str, str], _WarmAgyWorker] = {}
        self._max_workers = max_workers
        self._idle_ttl = idle_ttl

    def _evict_locked(self) -> None:
        now = time.monotonic()
        dead_keys = [
            k for k, w in self._workers.items()
            if (not w.is_alive()) or ((now - w.last_used) > self._idle_ttl and not w.lock.locked())
        ]
        for k in dead_keys:
            w = self._workers.pop(k, None)
            if w is not None:
                w.close()
        while len(self._workers) >= self._max_workers:
            idle_candidates = [(w.last_used, k) for k, w in self._workers.items() if not w.lock.locked()]
            if not idle_candidates:
                break
            idle_candidates.sort()
            _, oldest_k = idle_candidates[0]
            w = self._workers.pop(oldest_k, None)
            if w is not None:
                w.close()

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
        extra_raw = (cfg.get("extra_args") or "").strip()
        extra_args = shlex.split(extra_raw) if extra_raw else []
        eff_mode = normalize_execution_mode(execution_mode, readonly=readonly)
        has_mode_flag = any(a == "--mode" or a.startswith("--mode=") for a in extra_args)
        has_skip_perm = "--dangerously-skip-permissions" in extra_args
        has_disable_slash = "--disable-slash-commands" in extra_args
        cmd = [binary_path, "--input-format", "stream-json", "--output-format", "stream-json"]
        session_id = _sanitize_cli_session_id(session_id)
        if model:
            cmd += ["--model", model]
        if session_id:
            cmd += ["--conversation", session_id]
        if eff_mode == "review":
            if not has_disable_slash:
                cmd += ["--disable-slash-commands"]
        elif eff_mode == "turbo":
            if not has_disable_slash:
                cmd += ["--disable-slash-commands"]
            if not has_skip_perm:
                cmd += ["--dangerously-skip-permissions"]
        elif eff_mode == "auto":
            if not has_disable_slash:
                cmd += ["--disable-slash-commands"]
            if not has_mode_flag and not has_skip_perm:
                cmd += ["--mode", str(cfg.get("mode") or "auto")]
        elif cfg.get("mode") and not has_mode_flag:
            cmd += ["--mode", str(cfg["mode"])]
        return cmd + extra_args

    def execute_turn(
        self,
        *,
        conv_key: str,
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
        key = (conv_key, cwd, model, eff_mode)
        with self._lock:
            self._evict_locked()
            worker = self._workers.get(key)
            # If caller requested a different explicit session_id than the warm worker holds, recycle it
            if worker is not None and session_id and worker.session_id and worker.session_id != session_id:
                self._workers.pop(key, None)
                worker.close()
                worker = None
            if worker is None or not worker.is_alive():
                cmd = self.build_persistent_cmd(
                    binary_path,
                    model=model,
                    session_id=session_id,
                    readonly=readonly,
                    execution_mode=eff_mode,
                    adapter_cfg=adapter_cfg,
                )
                try:
                    worker = _WarmAgyWorker(key, cmd, cwd, env)
                except Exception:
                    return None
                self._workers[key] = worker

        if not worker.lock.acquire(blocking=False):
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
        stderr_start_seq = worker.stderr_seq
        timed_out = False
        cancelled = False
        saw_result = False
        last_stage = ""
        broken_pipe = False

        try:
            assert worker.proc.stdin is not None and worker.proc.stdout is not None
            frame = json.dumps({"event": "user", "message": {"content": prompt}}, ensure_ascii=False) + "\n"
            worker.proc.stdin.write(frame)
            worker.proc.stdin.flush()

            while True:
                if cancel_event is not None and cancel_event.is_set():
                    cancelled = True
                    break
                now_m = time.monotonic()
                if worker.stderr_last_activity > last_activity:
                    last_activity = worker.stderr_last_activity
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
                if on_progress is not None:
                    prog = _extract_progress_event("agy_local", line)
                    if prog:
                        stage_val = str(prog.get("stage") or "")
                        has_rich = bool(
                            prog.get("text_delta")
                            or prog.get("thought_delta")
                            or prog.get("tool_event")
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
        finally:
            worker.last_used = time.monotonic()
            if cancelled or timed_out or broken_pipe or not saw_result:
                with self._lock:
                    if self._workers.get(key) is worker:
                        self._workers.pop(key, None)
                worker.close()
            worker.lock.release()

        if broken_pipe and not stdout_capture and not cancelled and not timed_out:
            # Startup/protocol failure before emitting anything -> cleanly fall back to one-shot `agy -p`
            return None

        duration_ms = int((time.monotonic() - started) * 1000)
        stdout_text = stdout_capture.getvalue()
        stderr_text = "".join(ln for sq, ln in list(worker.stderr_buf) if sq > stderr_start_seq)
        parsed = parse_cli_output("agy_local", stdout_text, stderr_text)
        if parsed.get("session_id") and not parsed.get("error"):
            worker.session_id = parsed["session_id"]

        ok = (not timed_out) and (not cancelled) and saw_result and not parsed.get("error")
        if parsed.get("error"):
            # Evict errored warm worker (e.g., stale `--conversation` not found) so it is never reused
            with self._lock:
                if self._workers.get(key) is worker:
                    self._workers.pop(key, None)
            worker.close()
        err_msg = ""
        if cancelled:
            err_msg = "Đã dừng theo yêu cầu người dùng"
        elif timed_out:
            err_msg = _format_timeout_error(timeout_reason, idle_timeout, max_wall, duration_ms / 1000.0)
        elif parsed.get("error"):
            err_msg = str(parsed["error"])[:260]
        elif not saw_result:
            err_msg = (stderr_text.strip().splitlines()[-1] if stderr_text.strip() else "Warm session disconnected before result")[:260]

        return {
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
            "model": parsed.get("model_used") or model or "(default)",
            "cwd": cwd,
            "prompt": prompt[:500],
            "reply": (parsed.get("reply") or "")[:MAX_OUTPUT_CHARS],
            "session_id": parsed.get("session_id") or session_id,
            "usage": parsed.get("usage") or {},
            "parsed_format": parsed.get("parsed_format", "stream-json"),
            "command_preview": format_command_preview(worker.cmd),
            "error": err_msg,
            "raw_stdout": _truncate_head_tail(stdout_text, 20_000),
            "raw_stderr": _truncate_head_tail(stderr_text, 20_000),
        }

    def close_conversation(self, conv_key: str) -> None:
        with self._lock:
            to_close = [k for k in self._workers if k[0] == conv_key]
            for k in to_close:
                w = self._workers.pop(k, None)
                if w is not None:
                    w.close()

    def shutdown(self) -> None:
        with self._lock:
            for w in list(self._workers.values()):
                w.close()
            self._workers.clear()


_AGY_POOL = PersistentAgySessionPool()


def shutdown_persistent_sessions() -> None:
    _AGY_POOL.shutdown()


def compact_agy_conversation(session_id: str) -> dict[str, Any]:
    """Run `agy conversations compact` for a saved native Antigravity session."""
    sid = _sanitize_cli_session_id(session_id)
    if not sid:
        return {"ok": False, "error": "Không có native Antigravity conversation ID để compact"}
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
    deadline = time.monotonic() + max(0.2, grace_seconds)
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            return
        time.sleep(0.05)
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
                cancel_event=cancel_event,
                on_progress=on_progress,
            )
    return _execute_prompt_core(
        body,
        cancel_event=cancel_event,
        on_progress=on_progress,
    )


def _execute_prompt_core(
    body: dict[str, Any],
    *,
    cancel_event: threading.Event | None = None,
    on_progress: Callable[[dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    aid = (body.get("adapter_id") or "").strip()
    prompt = (body.get("prompt") or "").strip()
    if aid not in ADAPTER_MAP:
        return {"ok": False, "error": f"Unknown adapter: {aid}"}
    if not prompt:
        return {"ok": False, "error": "Prompt is required"}

    spec = ADAPTER_MAP[aid]
    probe_mode = bool(body.get("_probe_mode", False))
    readonly_mode = bool(body.get("readonly", False))
    raw_exec_mode = str(body.get("execution_mode") or "").strip()
    eff_exec_mode = normalize_execution_mode(raw_exec_mode, readonly=readonly_mode, probe_mode=probe_mode)

    with _LOCK:
        cfg = _load_config()
        acfg = cfg.get("adapters", {}).get(aid, {})

    try:
        cwd_path = _validate_cwd(body.get("cwd"))
    except ValueError as exc:
        return {"ok": False, "adapter_id": aid, "error": str(exc)}

    project_slug = str(body.get("project_slug") or "").strip()
    if not project_slug:
        try:
            rel_parts = cwd_path.resolve().relative_to((SF_ROOT / "projects").resolve()).parts
            if len(rel_parts) >= 2:
                project_slug = rel_parts[1]
        except ValueError:
            project_slug = ""

    tool_env: dict[str, str] = {}
    if not probe_mode:
        try:
            import tool_connectors as _tc  # noqa: PLC0415
            tool_env = _tc.get_enabled_tool_env(adapter_id=aid, project_slug=project_slug)
        except Exception:
            tool_env = {}
    merged_overrides = {**tool_env, **(acfg.get("env_overrides") or {})}
    env = _build_env(merged_overrides, adapter_id=aid)
    binary_path = _resolve_binary(spec, acfg, env)
    if not binary_path:
        return {
            "ok": False,
            "adapter_id": aid,
            "error": f"CLI binary không tìm thấy trên máy ({', '.join(spec['binaries']) or 'custom'}).",
        }

    model = (body.get("model") or acfg.get("default_model") or "").strip()
    session_id = _sanitize_cli_session_id(body.get("session_id"))
    conv_key = str(body.get("conversation_id") or "").strip()
    default_timeout = int(acfg.get("timeout_seconds") or 90)
    raw_req_timeout = body.get("timeout_seconds")
    req_timeout = float(raw_req_timeout) if raw_req_timeout is not None and str(raw_req_timeout).strip() != "" else float(default_timeout)
    timeout_seconds = max(float(MIN_TIMEOUT_SECONDS), min(float(MAX_TIMEOUT_SECONDS), req_timeout))
    raw_max_wall = body.get("max_wall_seconds")
    req_max_wall = float(raw_max_wall) if raw_max_wall is not None and str(raw_max_wall).strip() != "" else None
    idle_timeout, max_wall = _compute_timeout_bounds(
        timeout_seconds,
        probe_mode=probe_mode,
        max_wall_seconds=req_max_wall,
    )

    # Fast path (P1-A): reuse warm persistent `agy --input-format stream-json` process for chat/planning threads!
    extra_raw = (acfg.get("extra_args") or "").strip()
    allow_persistent = (
        aid == "agy_local"
        and bool(conv_key)
        and not probe_mode
        and os.environ.get("SF_AGY_PERSISTENT_SESSIONS", "1") != "0"
        and "--output-format" not in extra_raw
        and "--input-format" not in extra_raw
    )
    if allow_persistent:
        warm_rec = _AGY_POOL.execute_turn(
            conv_key=conv_key,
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
    stdout_capture = _BoundedStreamCapture(max_bytes=MAX_STDOUT_CAPTURE_BYTES, keep_head_lines=16)
    stderr_capture = _BoundedStreamCapture(max_bytes=MAX_STDERR_CAPTURE_BYTES, keep_head_lines=4)
    exit_code = -1

    try:
        proc = subprocess.Popen(
            cmd,
            cwd=str(cwd_path),
            env=env,
            stdin=subprocess.DEVNULL,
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
                    if on_progress is not None:
                        prog = _extract_progress_event(aid, line)
                        if prog:
                            stage_val = str(prog.get("stage") or "")
                            has_rich = bool(
                                prog.get("text_delta")
                                or prog.get("thought_delta")
                                or prog.get("tool_event")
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
            if proc.stdout:
                proc.stdout.close()
            if proc.stderr:
                proc.stderr.close()
        except Exception:
            pass
    except Exception as exc:
        duration_ms = int((time.monotonic() - started) * 1000)
        return {
            "ok": False,
            "adapter_id": aid,
            "error": f"Failed to spawn CLI process: {exc}",
            "command_preview": cmd_preview,
            "duration_ms": duration_ms,
        }

    duration_ms = int((time.monotonic() - started) * 1000)
    stdout_text = stdout_capture.getvalue()
    stderr_text = stderr_capture.getvalue()

    # Parse the COMPLETE stdout/stderr before capping raw previews!
    parsed = parse_cli_output(aid, stdout_text, stderr_text)
    ok = (not timed_out) and (not cancelled) and (exit_code == 0)

    error_msg = ""
    if cancelled:
        error_msg = "Đã dừng theo yêu cầu người dùng"
    elif timed_out:
        error_msg = _format_timeout_error(timeout_reason, idle_timeout, max_wall, duration_ms / 1000.0)
    elif exit_code != 0:
        parsed_err = str(parsed.get("error") or "").strip()
        if stderr_text.strip():
            err_snippet = stderr_text.strip().splitlines()
            error_msg = err_snippet[-1][:260]
        elif parsed_err:
            error_msg = parsed_err[:260]
        else:
            err_snippet = stdout_text.strip().splitlines()
            error_msg = (err_snippet[-1] if err_snippet else f"Exited with code {exit_code}")[:260]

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
        "reply": (parsed.get("reply") or "")[:MAX_OUTPUT_CHARS],
        "session_id": parsed.get("session_id") or session_id,
        "usage": parsed.get("usage") or {},
        "parsed_format": parsed.get("parsed_format", "text"),
        "command_preview": cmd_preview,
        "error": error_msg,
        "raw_stdout": _truncate_head_tail(stdout_text, 20_000),
        "raw_stderr": _truncate_head_tail(stderr_text, 20_000),
    }

    _append_run(run_record)
    return run_record
