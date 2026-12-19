"""Built-in Agentic Workspace Tool Runtime for Direct HTTP AI API Providers.

Gives EVERY HTTP/REST AI provider (OpenAI-compatible / 9Router / OpenRouter / DeepSeek /
Groq / xAI / Ollama, Anthropic Messages API, and Google Gemini REST API) full local
workspace parity with `agy_local` and `codex_local` inside Dashboard Chat, Planning Group
Chat, and Playground:

  Read-only tools (enabled in `review`, `auto`, and `turbo` modes):
    - `list_dir`        : inspect directory structure inside workspace
    - `find_files`      : glob/pattern file discovery with exclude support
    - `grep_search`     : fast text/regex search (`rg` with pure-Python fallback)
    - `read_file`       : line-numbered bounded file reader
    - `workspace_stats` : deterministic LOC & file-count breakdown + read-only git status/diff stat

  Mutating / execution tools (enabled ONLY in `auto` and `turbo` modes):
    - `edit_file`       : exact targeted string replacement with unified diff output
    - `write_file`      : create or overwrite files inside workspace
    - `run_command`     : cancellable process-group command runner with WD_BLACK env & safety guardrails

Security invariants:
  - Strict workspace `cwd` containment (rejects `..` traversal and symlink escapes).
  - Never reads or writes sensitive secret files (`.env*`, `*.pem`, `*.key`, `credentials.json`, etc.).
  - Never modifies `.git/` internals.
  - Redacts secret tokens in all tool outputs before sending back to remote/local APIs.
  - Strictly enforces read-only mode: mutating tools are neither advertised nor executable when `readonly=True`.
"""

from __future__ import annotations

import difflib
import fnmatch
import json
import os
import posixpath
import re
import shutil
import signal
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Callable

from .execution_mode import normalize_execution_mode

try:
    from control_plane.path_policy import is_sensitive_path as _cp_is_sensitive_path
except Exception:
    _cp_is_sensitive_path = None  # type: ignore[assignment]

_FALLBACK_SENSITIVE_RE = re.compile(
    r"(^|/)(\.env(\..+)?|\.dev\.vars|credentials\.json|rclone\.conf|\.npmrc|\.pypirc|\.netrc|"
    r"id_rsa(\.pub)?|id_ed25519(\.pub)?|.*\.pem|.*\.key|.*\.p12|.*\.p8|.*\.pfx|.*\.jks|.*\.secret|.*\.session)$",
    re.IGNORECASE,
)
_FALLBACK_SAFE_EXAMPLE_RE = re.compile(r"\.(example|sample|template|dist)$", re.IGNORECASE)

_SECRET_REDACT_RE = re.compile(
    r"(-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----|"
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----|"
    r"sk-[A-Za-z0-9_\-]{12,}|"
    r"AIza[0-9A-Za-z_\-]{20,}|"
    r"ya29\.[0-9A-Za-z._\-]{20,}|"
    r"1//[0-9A-Za-z._\-]{20,}|"
    r"GOCSPX-[0-9A-Za-z_\-]{12,}|"
    r"sfmb_[0-9A-Za-z_\-]{16,}|"
    r"gh[pousr]_[A-Za-z0-9]{16,}|"
    r"github_pat_[A-Za-z0-9_]{20,}|"
    r"AKIA[0-9A-Z]{16}|"
    r"\b\d{8,10}:[A-Za-z0-9_\-]{35}\b|"
    r"Bearer\s+[A-Za-z0-9._\-]{16,})",
    re.IGNORECASE,
)

DEFAULT_SKIP_DIRS: frozenset[str] = frozenset({
    ".git",
    "node_modules",
    "__pycache__",
    ".venv",
    "venv",
    ".next",
    "dist",
    "build",
    ".nuxt",
    ".svelte-kit",
    ".turbo",
    ".cache",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    "coverage",
    ".DS_Store",
})

_BINARY_EXTS: frozenset[str] = frozenset({
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico", ".bmp", ".tiff", ".avif",
    ".pdf", ".zip", ".tar", ".gz", ".bz2", ".xz", ".7z", ".rar", ".dmg", ".pkg",
    ".mp3", ".mp4", ".mov", ".avi", ".mkv", ".wav", ".flac", ".ogg",
    ".woff", ".woff2", ".ttf", ".otf", ".eot",
    ".pyc", ".pyo", ".so", ".dylib", ".dll", ".exe", ".bin", ".o", ".a", ".wasm",
    ".sqlite", ".sqlite3", ".db", ".db-wal", ".db-shm", ".sqlite-wal", ".sqlite-shm",
})

_ALWAYS_BLOCKED_CMD_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?:^|[;&|]\s*)rm\s+-[a-zA-Z]*r[a-zA-Z]*f[a-zA-Z]*\s+(?:/\s*$|/\s|/\*|~(?:/|\s|$)|\$HOME(?:/|\s|$)|/Users(?:/|\s|$)|/Volumes/WD_BLACK\s*$)", re.I),
    re.compile(r"(?:^|[;&|]\s*)rm\s+-[a-zA-Z]*f[a-zA-Z]*r[a-zA-Z]*\s+(?:/\s*$|/\s|/\*|~(?:/|\s|$)|\$HOME(?:/|\s|$)|/Users(?:/|\s|$)|/Volumes/WD_BLACK\s*$)", re.I),
    re.compile(r"\b(?:mkfs(?:\.[a-z0-9]+)?|diskutil\s+erase\w*|shutdown|reboot|halt|poweroff)\b", re.I),
    re.compile(r":\(\)\s*\{\s*:\s*\|\s*:\s*&\s*\}\s*;\s*:"),
    re.compile(r"\bdd\s+[^\n]*\bof=/dev/", re.I),
)

_AUTO_BLOCKED_CMD_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?:^|[;&|]\s*)sudo\b", re.I),
    re.compile(r"\bgit\s+reset\s+--hard\b", re.I),
    re.compile(r"\bgit\s+push\b[^\n]*(?:--force|-f\b)", re.I),
    re.compile(r"\bgit\s+clean\b[^\n]*-[a-zA-Z]*f", re.I),
)

MAX_TOOL_OUTPUT_CHARS = 24_000
MAX_READ_LINES = 400
MAX_READ_FILE_BYTES = 2 * 1024 * 1024
MAX_CMD_OUTPUT_CHARS = 16_000
MAX_CMD_TIMEOUT_SECONDS = 240.0

READONLY_TOOL_NAMES: frozenset[str] = frozenset({
    "list_dir",
    "find_files",
    "grep_search",
    "read_file",
    "workspace_stats",
})
WRITE_TOOL_NAMES: frozenset[str] = frozenset({
    "edit_file",
    "write_file",
    "run_command",
})


def _strip_dot_slash(p: str) -> str:
    s = str(p or "")
    while s.startswith("./"):
        s = s[2:]
    return s


def is_sensitive_workspace_path(rel_posix: str) -> bool:
    norm = _strip_dot_slash(rel_posix)
    if not norm:
        return False
    if _cp_is_sensitive_path is not None:
        try:
            return bool(_cp_is_sensitive_path(norm))
        except Exception:
            pass
    if _FALLBACK_SAFE_EXAMPLE_RE.search(norm):
        return False
    return bool(_FALLBACK_SENSITIVE_RE.search(norm))


def redact_tool_output(text: str, extra_secrets: tuple[str, ...] = ()) -> str:
    out = str(text or "")
    for sec in extra_secrets:
        if sec and len(sec) >= 6:
            out = out.replace(sec, "[REDACTED]")
    out = _SECRET_REDACT_RE.sub("[REDACTED]", out)
    return out


def _cap_output(text: str, limit: int = MAX_TOOL_OUTPUT_CHARS) -> str:
    if len(text) <= limit:
        return text
    head = int(limit * 0.75)
    tail = limit - head - 80
    omitted = len(text) - head - max(0, tail)
    if tail > 200:
        return f"{text[:head]}\n\n... [truncated {omitted} chars] ...\n\n{text[-tail:]}"
    return f"{text[:limit - 40]}\n... [truncated {len(text) - (limit - 40)} chars]"


def _normalize_exclude_patterns(raw: Any) -> list[str]:
    if not raw:
        return []
    if isinstance(raw, str):
        items = [s.strip() for s in raw.split(",") if s.strip()]
    elif isinstance(raw, (list, tuple)):
        items = [str(x).strip() for x in raw if str(x).strip()]
    else:
        return []
    out: list[str] = []
    for it in items:
        clean = it.replace("\\", "/").strip()
        while clean.startswith("./"):
            clean = clean[2:]
        clean = clean.rstrip("/")
        if clean:
            out.append(clean)
    return out


def _is_excluded_rel(rel_posix: str, exclude_patterns: list[str]) -> bool:
    if not exclude_patterns:
        return False
    norm = _strip_dot_slash(rel_posix)
    parts = norm.split("/") if norm else []
    for pat in exclude_patterns:
        p = pat[:-3] if pat.endswith("/**") else pat
        p = p.rstrip("/")
        if not p:
            continue
        if "*" in p or "?" in p or "[" in p:
            if fnmatch.fnmatch(norm, p) or fnmatch.fnmatch(norm, p + "/*"):
                return True
            if parts and fnmatch.fnmatch(parts[-1], p):
                return True
        else:
            if norm == p or norm.startswith(p + "/"):
                return True
    return False


def _resolve_workspace_path(
    root: Path,
    raw_path: str | None,
    *,
    allow_missing: bool = False,
    for_write: bool = False,
) -> tuple[Path | None, str, str]:
    """Resolve `raw_path` strictly inside `root`. Returns `(abs_path, rel_posix, error)`."""
    root_res = root.resolve()
    raw = str(raw_path or ".").strip()
    if not raw:
        raw = "."
    if "\x00" in raw:
        return None, "", "Đường dẫn không hợp lệ (chứa null byte)."

    p_in = Path(raw)
    candidate = p_in if p_in.is_absolute() else (root_res / p_in)

    # Check lexical containment first for non-symlink paths, then realpath containment.
    if allow_missing:
        # Walk up to nearest existing ancestor to verify symlink target stays inside root.
        check = candidate
        while not check.exists() and check != check.parent:
            check = check.parent
        try:
            anc_res = check.resolve()
            anc_res.relative_to(root_res)
        except ValueError:
            return None, "", f"Truy cập bị từ chối: đường dẫn `{raw}` nằm ngoài workspace `{root_res}`."
        try:
            rel_tail = candidate.relative_to(check)
            resolved = (anc_res / rel_tail).resolve() if candidate.exists() else Path(os.path.normpath(str(anc_res / rel_tail)))
            resolved.relative_to(root_res)
        except ValueError:
            return None, "", f"Truy cập bị từ chối: đường dẫn `{raw}` thoát ra ngoài workspace."
    else:
        try:
            resolved = candidate.resolve()
            resolved.relative_to(root_res)
        except ValueError:
            return None, "", f"Truy cập bị từ chối: đường dẫn `{raw}` nằm ngoài workspace `{root_res}`."

    try:
        rel_posix = resolved.relative_to(root_res).as_posix()
    except ValueError:
        return None, "", f"Truy cập bị từ chối: đường dẫn `{raw}` nằm ngoài workspace."
    if rel_posix == ".":
        rel_posix = ""

    if rel_posix and is_sensitive_workspace_path(rel_posix):
        return None, rel_posix, f"Truy cập bị chặn bởi chính sách bảo mật: `{rel_posix}` là tệp nhạy cảm (secret/key/.env)."
    if for_write and (rel_posix == ".git" or rel_posix.startswith(".git/")):
        return None, rel_posix, "Không được phép ghi trực tiếp vào thư mục nội bộ `.git/`."

    return resolved, rel_posix, ""


# ── Canonical Tool Catalog (Protocol-Agnostic JSON Schema) ────────────────────

_TOOL_CATALOG: list[dict[str, Any]] = [
    {
        "name": "list_dir",
        "readonly": True,
        "description": (
            "List directories and files inside the workspace (skips heavy noise dirs like .git, node_modules, __pycache__). "
            "Use this to inspect repository layout before reading specific files."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "Relative path inside the workspace (default: '.').",
                },
                "max_depth": {
                    "type": "integer",
                    "description": "Directory recursion depth from 1 to 4 (default: 2).",
                },
                "max_entries": {
                    "type": "integer",
                    "description": "Maximum entries to return (default: 120, max: 300).",
                },
            },
            "required": [],
        },
    },
    {
        "name": "find_files",
        "readonly": True,
        "description": (
            "Find files inside the workspace matching a glob pattern (e.g. '*.py', '*chat*.js', '*.sql') "
            "with optional excluded subpaths (e.g. ['projects', 'releases'])."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "pattern": {
                    "type": "string",
                    "description": "Filename or relative-path glob pattern (default: '*').",
                },
                "path": {
                    "type": "string",
                    "description": "Subdirectory to search inside (default: '.').",
                },
                "exclude_paths": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Relative directory prefixes to exclude (e.g. ['projects', 'archive']).",
                },
                "max_results": {
                    "type": "integer",
                    "description": "Maximum matching files to return (default: 120, max: 300).",
                },
            },
            "required": [],
        },
    },
    {
        "name": "grep_search",
        "readonly": True,
        "description": (
            "Search for a text string or regular expression across workspace source files. "
            "Returns file paths, line numbers, and matching lines."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Text or regex pattern to search for.",
                },
                "path": {
                    "type": "string",
                    "description": "Relative directory or file path to search in (default: '.').",
                },
                "file_glob": {
                    "type": "string",
                    "description": "Optional filename glob filter (e.g. '*.py', '*.js').",
                },
                "is_regex": {
                    "type": "boolean",
                    "description": "Treat query as a regular expression (default: false).",
                },
                "case_sensitive": {
                    "type": "boolean",
                    "description": "Case-sensitive search (default: false).",
                },
                "exclude_paths": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Relative directory prefixes to skip (e.g. ['projects']).",
                },
                "max_matches": {
                    "type": "integer",
                    "description": "Maximum matches to return (default: 80, max: 200).",
                },
            },
            "required": ["query"],
        },
    },
    {
        "name": "read_file",
        "readonly": True,
        "description": (
            "Read a text file inside the workspace with 1-based line numbers. "
            "Use start_line and end_line to read targeted sections of large files."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "Relative path of the file inside the workspace.",
                },
                "start_line": {
                    "type": "integer",
                    "description": "1-based starting line number (default: 1).",
                },
                "end_line": {
                    "type": "integer",
                    "description": "1-based inclusive ending line number (default: start_line + 249, max 400 lines per call).",
                },
            },
            "required": ["path"],
        },
    },
    {
        "name": "workspace_stats",
        "readonly": True,
        "description": (
            "Compute accurate file counts, line counts (LOC) by module/directory and extension, "
            "largest files, and optional read-only git status/diff summary. "
            "Supports excluding subtrees such as ['projects', 'releases', 'archive']."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "Relative directory to measure (default: '.').",
                },
                "exclude_paths": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Relative directory prefixes to exclude (e.g. ['projects', 'releases', 'archive']).",
                },
                "include_git": {
                    "type": "boolean",
                    "description": "Include read-only git branch, dirty count, and diff stat (default: true).",
                },
                "max_depth": {
                    "type": "integer",
                    "description": "Subdirectory grouping depth 1..3 (default: 2).",
                },
            },
            "required": [],
        },
    },
    {
        "name": "edit_file",
        "readonly": False,
        "description": (
            "Edit an existing workspace file by replacing exact `old_text` with `new_text`. "
            "Always read the file first so `old_text` matches verbatim including indentation."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "Relative path of the existing file to edit.",
                },
                "old_text": {
                    "type": "string",
                    "description": "Exact verbatim substring to replace.",
                },
                "new_text": {
                    "type": "string",
                    "description": "Replacement text (empty string deletes old_text).",
                },
                "replace_all": {
                    "type": "boolean",
                    "description": "Replace every occurrence if true; otherwise requires unique match (default: false).",
                },
            },
            "required": ["path", "old_text", "new_text"],
        },
    },
    {
        "name": "write_file",
        "readonly": False,
        "description": (
            "Create a new file (or overwrite an existing file when overwrite=true) inside the workspace."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "Relative path of the file inside the workspace.",
                },
                "content": {
                    "type": "string",
                    "description": "Full text content to write.",
                },
                "overwrite": {
                    "type": "boolean",
                    "description": "Must be true to overwrite an existing file (default: false).",
                },
            },
            "required": ["path", "content"],
        },
    },
    {
        "name": "run_command",
        "readonly": False,
        "description": (
            "Execute a shell command inside the workspace directory (e.g. package updates, unit tests, linters, git diff, build checks). "
            "WD_BLACK package caches/stores (NPM_CONFIG_CACHE, PNPM_STORE_DIR, PIP_CACHE_DIR, UV_CACHE_DIR, TMPDIR) are already pre-configured and writable; no need to run `source wd_black_env.sh`. "
            "Prefer read_file/grep_search/find_files/workspace_stats for pure file inspection."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "command": {
                    "type": "string",
                    "description": "Shell command line to run.",
                },
                "cwd_rel": {
                    "type": "string",
                    "description": "Optional subdirectory relative to workspace root (default: '.').",
                },
                "timeout_seconds": {
                    "type": "integer",
                    "description": "Command timeout in seconds (default: 30 in auto, 90 in turbo; max: 240).",
                },
            },
            "required": ["command"],
        },
    },
]


_BROKER_TOOL_CATALOG: list[dict[str, Any]] = [
    {
        "name": "sf_tools_list",
        "readonly": True,
        "description": "List external & host tools currently available via SoftwareFactory's local Tool Broker (Docker Desktop status/start/stop, Chrome profile open/close/status & live Chrome DevTools browser control, Gmail, Google Drive/Docs/Sheets/Slides/Calendar, Telegram, Cloudflare). Pass optional `filter` (e.g. 'chrome', 'docker', 'gmail') for full parameter schemas.",
        "parameters": {
            "type": "object",
            "properties": {
                "filter": {"type": "string", "description": "Optional case-insensitive substring filter on tool name or description (e.g. 'chrome', 'docker', 'chrome_navigate_page')."},
            },
            "required": [],
        },
    },
    {
        "name": "sf_tool_call",
        "readonly": True,  # broker token enforces read-only vs write per tool name
        "description": "Invoke a tool exposed by SoftwareFactory's local Tool Broker (call `sf_tools_list` first to see exact names and input schemas, e.g. `sf_docker_status`, `sf_docker_start`, `sf_docker_stop`, `sf_chrome_status`, `sf_chrome_open`, `chrome_list_pages`, `chrome_new_page`, `chrome_navigate_page`, `chrome_take_snapshot`, `chrome_click`, `chrome_fill`, `chrome_close_page`, `gws_drive_list`, `gmail_search_messages`). Never returns raw credentials.",
        "parameters": {
            "type": "object",
            "properties": {
                "tool_name": {"type": "string", "description": "Exact MCP tool name from `sf_tools_list` (e.g. `sf_docker_start`, `sf_chrome_open`, `chrome_list_pages`, `chrome_navigate_page`, `sf_broker_status`)."},
                "arguments": {"type": "object", "description": "JSON object of arguments matching the tool's inputSchema."},
            },
            "required": ["tool_name"],
        },
    },
]


def get_allowed_tool_specs(
    *,
    readonly: bool = False,
    execution_mode: str = "auto",
    broker_enabled: bool = False,
) -> list[dict[str, Any]]:
    is_ro = normalize_execution_mode(execution_mode, readonly=readonly) == "review"
    base = [t for t in _TOOL_CATALOG if t["readonly"]] if is_ro else list(_TOOL_CATALOG)
    if broker_enabled:
        base.extend(_BROKER_TOOL_CATALOG)
    return base


def build_tools_for_protocol(
    protocol: str,
    *,
    readonly: bool = False,
    execution_mode: str = "auto",
    broker_enabled: bool = False,
) -> list[dict[str, Any]]:
    """Serialize allowed workspace tools into OpenAI, Anthropic, or Gemini wire format."""
    specs = get_allowed_tool_specs(readonly=readonly, execution_mode=execution_mode, broker_enabled=broker_enabled)
    proto = str(protocol or "openai").strip().lower()
    if proto == "anthropic":
        return [
            {
                "name": t["name"],
                "description": t["description"],
                "input_schema": t["parameters"],
            }
            for t in specs
        ]
    if proto == "gemini":
        return [
            {
                "functionDeclarations": [
                    {
                        "name": t["name"],
                        "description": t["description"],
                        "parameters": t["parameters"],
                    }
                    for t in specs
                ]
            }
        ]
    # OpenAI-compatible
    return [
        {
            "type": "function",
            "function": {
                "name": t["name"],
                "description": t["description"],
                "parameters": t["parameters"],
            },
        }
        for t in specs
    ]


def build_tool_system_instruction(
    cwd: str | Path,
    *,
    readonly: bool = False,
    execution_mode: str = "auto",
    broker_enabled: bool = False,
    allow_docker_socket: bool = False,
    allow_chrome_mcp: bool = False,
) -> str:
    mode_norm = normalize_execution_mode(execution_mode, readonly=readonly) or "auto"
    is_ro = mode_norm == "review"
    root_str = str(Path(cwd).resolve())
    if is_ro:
        perm_line = (
            "Active Mode: Request Review (READ-ONLY). You have direct read-only workspace tools "
            "(`list_dir`, `find_files`, `grep_search`, `read_file`, `workspace_stats`). "
            "Do NOT attempt to modify files or run mutating commands."
        )
    elif mode_norm == "turbo":
        perm_line = (
            "Active Mode: Turbo (Full Auto). You have full workspace tools "
            "(`list_dir`, `find_files`, `grep_search`, `read_file`, `workspace_stats`, "
            "`edit_file`, `write_file`, `run_command`) to inspect, implement, and verify changes end-to-end."
        )
    else:
        perm_line = (
            "Active Mode: Auto (Workspace). You have workspace tools "
            "(`list_dir`, `find_files`, `grep_search`, `read_file`, `workspace_stats`, "
            "`edit_file`, `write_file`, `run_command`). System-level destructive commands (`sudo`, `git reset --hard`, `git push --force`) remain Turbo-only."
        )
    extra_lines: list[str] = []
    if mode_norm == "turbo" and allow_docker_socket:
        extra_lines.append(
            "- Docker Engine is ENABLED in this mode: you can run `docker` / `docker compose` commands directly via `run_command`."
        )
    if broker_enabled:
        if is_ro:
            extra_lines.append(
                "- SoftwareFactory Tool Broker is ENABLED (read-only): call `sf_tools_list` and `sf_tool_call` for read-only inspection (`sf_docker_status`, `sf_chrome_status`, Gmail/Drive/Telegram/Cloudflare reads)."
            )
        else:
            chrome_hint = (
                " Only use the managed Chrome `shared` profile via MCP (`sf_chrome_status`, `sf_chrome_open`) and live browser tools "
                "(start with `chrome_list_pages`, then `chrome_new_page`. Pass its pageId on each subsequent call including `chrome_navigate_page`, `chrome_take_snapshot` and `chrome_close_page`. Close only your own tab and pause for login/2FA/CAPTCHA)."
                if allow_chrome_mcp
                else ""
            )
            extra_lines.append(
                "- SoftwareFactory Tool Broker is ENABLED: call `sf_tools_list` to discover available Docker, Chrome, Gmail, Google Drive/Docs/Sheets/Slides/Calendar, Telegram, and Cloudflare tools, then invoke them with `sf_tool_call`. Docker lifecycle (`sf_docker_status`, `sf_docker_start`, `sf_docker_stop`) requires a listed tool."
                + chrome_hint
            )
    return (
        f"## Local Workspace Tools (Enabled)\n"
        f"- Workspace Root: `{root_str}`\n"
        f"- {perm_line}\n"
        f"- IMPORTANT: You DO have real filesystem access through these tools. "
        f"When asked to audit, inspect, count LOC, debug, or edit code, CALL the tools directly to read real files "
        f"and cite real file paths/line numbers/evidence instead of guessing or claiming you lack filesystem access.\n"
        f"- For repository-wide LOC or module audits, start with `workspace_stats` (using `exclude_paths` if the user excludes subprojects like `['projects']`) "
        f"and then drill into key files with `grep_search` and `read_file`."
        + ("\n" + "\n".join(extra_lines) if extra_lines else "")
    )


def format_tool_progress_labels(name: str, args: dict[str, Any], *, state: str) -> tuple[str, str]:
    """Return `(label, detail)` matching Antigravity / Codex Dashboard tool chip style."""
    is_run = state == "running"
    is_err = state == "error"

    if name == "read_file":
        raw_p = str(args.get("path") or "").strip()
        short = Path(raw_p).name if raw_p else ""
        verb = "Đang đọc" if is_run else ("Lỗi đọc" if is_err else "Đã đọc")
        sl = args.get("start_line")
        el = args.get("end_line")
        rng = f" (L{sl}-{el})" if sl and el else ""
        lbl = f"{verb}: {short[:56]}{rng}" if short else f"{verb} tệp..."
        return lbl, raw_p[-120:]

    if name == "list_dir":
        raw_p = str(args.get("path") or ".").strip()
        verb = "Đang liệt kê" if is_run else ("Lỗi liệt kê" if is_err else "Đã liệt kê")
        return f"{verb}: {raw_p[:60]}", raw_p[-120:]

    if name == "find_files":
        pat = str(args.get("pattern") or "*").strip()
        sub = str(args.get("path") or ".").strip()
        verb = "Đang tìm tệp" if is_run else ("Lỗi tìm tệp" if is_err else "Đã tìm tệp")
        detail = f"{sub}/{pat}" if sub not in ("", ".") else pat
        return f"{verb}: {pat[:56]}", detail[-120:]

    if name == "grep_search":
        q = str(args.get("query") or "").strip()[:56]
        verb = "Đang tìm kiếm" if is_run else ("Lỗi tìm kiếm" if is_err else "Đã tìm xong")
        return (f"{verb}: {q}" if q else verb), q

    if name == "workspace_stats":
        sub = str(args.get("path") or ".").strip()
        verb = "Đang thống kê mã nguồn" if is_run else ("Lỗi thống kê" if is_err else "Đã thống kê mã nguồn")
        return f"{verb}: {sub[:50]}", sub[-120:]

    if name == "edit_file":
        raw_p = str(args.get("path") or "").strip()
        short = Path(raw_p).name if raw_p else ""
        verb = "Đang sửa tệp" if is_run else ("Lỗi sửa tệp" if is_err else "Đã sửa tệp")
        return (f"{verb}: {short[:56]}" if short else f"{verb}..."), raw_p[-120:]

    if name == "write_file":
        raw_p = str(args.get("path") or "").strip()
        short = Path(raw_p).name if raw_p else ""
        verb = "Đang ghi tệp" if is_run else ("Lỗi ghi tệp" if is_err else "Đã ghi tệp")
        return (f"{verb}: {short[:56]}" if short else f"{verb}..."), raw_p[-120:]

    if name == "run_command":
        cmd = str(args.get("command") or "").replace("\n", " ").strip()[:68]
        verb = "Đang chạy lệnh" if is_run else ("Lỗi chạy lệnh" if is_err else "Vừa chạy xong")
        return (f"{verb}: {cmd}" if cmd else verb), cmd

    if name == "sf_tools_list":
        verb = "Đang liệt kê công cụ Broker" if is_run else ("Lỗi Broker" if is_err else "Đã liệt kê công cụ Broker")
        return verb, "sf-tool-broker"

    if name == "sf_tool_call":
        target = str(args.get("tool_name") or "").strip()
        if target.startswith("sf_docker_"):
            verb = "Đang gọi Docker" if is_run else ("Lỗi Docker" if is_err else "Đã xong Docker")
            return f"{verb}: {target[len('sf_docker_'):]}", target
        if target.startswith("sf_chrome_"):
            verb = "Đang gọi Chrome" if is_run else ("Lỗi Chrome" if is_err else "Đã xong Chrome")
            return f"{verb}: {target[len('sf_chrome_'):]}", target
        if target.startswith("chrome_"):
            verb = "Đang điều khiển Chrome" if is_run else ("Lỗi Chrome" if is_err else "Đã xong Chrome")
            return f"{verb}: {target[len('chrome_'):]}", target
        verb = "Đang gọi Broker" if is_run else ("Lỗi Broker" if is_err else "Đã xong Broker")
        return (f"{verb}: {target[:52]}" if target else verb), target

    verb = "Đang dùng tool" if is_run else ("Lỗi tool" if is_err else "Đã xong tool")
    return f"{verb}: {name}", ""


# ── Individual Tool Implementations ───────────────────────────────────────────

def _tool_list_dir(root: Path, args: dict[str, Any]) -> tuple[bool, str]:
    target, rel_posix, err = _resolve_workspace_path(root, args.get("path", "."))
    if err or target is None:
        return False, err
    if not target.exists():
        return False, f"Không tìm thấy đường dẫn `{rel_posix or '.'}`."
    if not target.is_dir():
        return False, f"`{rel_posix}` không phải là thư mục."

    try:
        max_depth = max(1, min(4, int(args.get("max_depth") or 2)))
    except (TypeError, ValueError):
        max_depth = 2
    try:
        max_entries = max(10, min(300, int(args.get("max_entries") or 120)))
    except (TypeError, ValueError):
        max_entries = 120

    lines: list[str] = [f"Directory listing for `{rel_posix or '.'}` (max_depth={max_depth}):"]
    count = 0
    truncated = False

    def _walk(cur: Path, depth: int) -> None:
        nonlocal count, truncated
        if count >= max_entries:
            truncated = True
            return
        try:
            entries = sorted(cur.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower()))
        except OSError as exc:
            lines.append(f"{'  ' * (depth - 1)}[unreadable: {exc}]")
            return
        for entry in entries:
            if count >= max_entries:
                truncated = True
                return
            name = entry.name
            if name in DEFAULT_SKIP_DIRS:
                continue
            try:
                erel = entry.resolve().relative_to(root.resolve()).as_posix()
            except ValueError:
                continue
            if is_sensitive_workspace_path(erel):
                continue
            indent = "  " * (depth - 1)
            if entry.is_dir() and not entry.is_symlink():
                lines.append(f"{indent}[dir]  {name}/")
                count += 1
                if depth < max_depth:
                    _walk(entry, depth + 1)
            else:
                try:
                    sz = entry.stat().st_size
                except OSError:
                    sz = 0
                lines.append(f"{indent}[file] {name} ({sz} B)")
                count += 1

    _walk(target, 1)
    if truncated:
        lines.append(f"... (truncated at {max_entries} entries; narrow `path` or reduce `max_depth`)")
    return True, "\n".join(lines)


def _tool_find_files(root: Path, args: dict[str, Any]) -> tuple[bool, str]:
    target, rel_posix, err = _resolve_workspace_path(root, args.get("path", "."))
    if err or target is None:
        return False, err
    if not target.exists():
        return False, f"Không tìm thấy thư mục `{rel_posix or '.'}`."
    if not target.is_dir():
        return False, f"`{rel_posix}` không phải là thư mục."

    pat = str(args.get("pattern") or "*").strip() or "*"
    excludes = _normalize_exclude_patterns(args.get("exclude_paths"))
    try:
        max_results = max(10, min(300, int(args.get("max_results") or 120)))
    except (TypeError, ValueError):
        max_results = 120

    root_res = root.resolve()
    matches: list[str] = []
    truncated = False
    has_glob = any(ch in pat for ch in ("*", "?", "["))
    pat_low = pat.lower()

    for dirpath, dirnames, filenames in os.walk(target, followlinks=False):
        dp = Path(dirpath)
        kept_dirs: list[str] = []
        for dn in sorted(dirnames):
            if dn in DEFAULT_SKIP_DIRS:
                continue
            sub_abs = dp / dn
            try:
                sub_rel = sub_abs.relative_to(root_res).as_posix()
            except ValueError:
                continue
            if _is_excluded_rel(sub_rel, excludes):
                continue
            kept_dirs.append(dn)
        dirnames[:] = kept_dirs

        for fn in sorted(filenames):
            fp = dp / fn
            if fp.is_symlink():
                try:
                    fp.resolve().relative_to(root_res)
                except ValueError:
                    continue
            try:
                frel = fp.relative_to(root_res).as_posix()
            except ValueError:
                continue
            if is_sensitive_workspace_path(frel) or _is_excluded_rel(frel, excludes):
                continue
            matched = (
                fnmatch.fnmatch(fn, pat) or fnmatch.fnmatch(frel, pat)
                if has_glob
                else (pat_low in fn.lower() or pat_low in frel.lower())
            )
            if matched:
                matches.append(frel)
                if len(matches) >= max_results:
                    truncated = True
                    break
        if truncated:
            break

    if not matches:
        return True, f"No files matched pattern `{pat}` under `{rel_posix or '.'}`."
    header = f"Found {len(matches)}{'+' if truncated else ''} files matching `{pat}` under `{rel_posix or '.'}`:"
    body = "\n".join(matches)
    if truncated:
        body += f"\n... (truncated at {max_results} results)"
    return True, f"{header}\n{body}"


def _tool_grep_search(
    root: Path,
    args: dict[str, Any],
    *,
    cancel_event: threading.Event | None = None,
    extra_secrets: tuple[str, ...] = (),
) -> tuple[bool, str]:
    query = str(args.get("query") or "").strip()
    if not query:
        return False, "Tham số `query` không được để trống."
    target, rel_posix, err = _resolve_workspace_path(root, args.get("path", "."))
    if err or target is None:
        return False, err
    if not target.exists():
        return False, f"Không tìm thấy đường dẫn `{rel_posix or '.'}`."

    file_glob = str(args.get("file_glob") or "").strip()
    is_regex = bool(args.get("is_regex", False))
    case_sensitive = bool(args.get("case_sensitive", False))
    excludes = _normalize_exclude_patterns(args.get("exclude_paths"))
    try:
        max_matches = max(10, min(200, int(args.get("max_matches") or 80)))
    except (TypeError, ValueError):
        max_matches = 80

    root_res = root.resolve()
    flags = 0 if case_sensitive else re.IGNORECASE
    try:
        pattern = re.compile(query if is_regex else re.escape(query), flags)
    except re.error as exc:
        return False, f"Biểu thức regex không hợp lệ: {exc}"

    rg_bin = shutil.which("rg")
    if rg_bin and target.is_dir():
        cmd = [rg_bin, "--line-number", "--no-heading", "--color", "never", "--max-filesize", "1M"]
        if not case_sensitive:
            cmd.append("--ignore-case")
        if not is_regex:
            cmd.append("--fixed-strings")
        if file_glob:
            cmd += ["--glob", file_glob]
        for sd in sorted(DEFAULT_SKIP_DIRS):
            cmd += ["--glob", f"!{sd}/**", "--glob", f"!{sd}"]
        for ex in excludes:
            p = ex[:-3] if ex.endswith("/**") else ex
            cmd += ["--glob", f"!{p}", "--glob", f"!{p}/**"]
        cmd += ["--", query, str(target)]
        try:
            proc = subprocess.run(
                cmd,
                cwd=str(root_res),
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=20,
            )
            if proc.returncode in (0, 1):
                out_lines: list[str] = []
                truncated = False
                for raw_ln in (proc.stdout or "").splitlines():
                    # Format: <abs_or_rel>:<line>:<content>
                    parts = raw_ln.split(":", 2)
                    if len(parts) < 3:
                        continue
                    fp_raw, lno, text_snip = parts
                    try:
                        frel = Path(fp_raw).resolve().relative_to(root_res).as_posix()
                    except ValueError:
                        continue
                    if is_sensitive_workspace_path(frel) or _is_excluded_rel(frel, excludes):
                        continue
                    out_lines.append(f"{frel}:{lno}: {text_snip[:240]}")
                    if len(out_lines) >= max_matches:
                        truncated = True
                        break
                if not out_lines:
                    return True, f"No matches for `{query}` under `{rel_posix or '.'}`."
                res_txt = f"Matches for `{query}` ({len(out_lines)}{'+' if truncated else ''}):\n" + "\n".join(out_lines)
                if truncated:
                    res_txt += f"\n... (truncated at {max_matches} matches)"
                return True, _cap_output(redact_tool_output(res_txt, extra_secrets))
        except Exception:
            pass  # Fall through cleanly to pure-Python grep

    # Pure-Python fallback (also handles single-file targets cleanly)
    files_to_scan: list[Path] = []
    if target.is_file():
        files_to_scan.append(target)
    else:
        for dirpath, dirnames, filenames in os.walk(target, followlinks=False):
            if cancel_event is not None and cancel_event.is_set():
                return False, "Đã dừng theo yêu cầu người dùng."
            dp = Path(dirpath)
            dirnames[:] = [
                dn for dn in sorted(dirnames)
                if dn not in DEFAULT_SKIP_DIRS
                and not _is_excluded_rel((dp / dn).relative_to(root_res).as_posix(), excludes)
            ]
            for fn in sorted(filenames):
                if file_glob and not fnmatch.fnmatch(fn, file_glob):
                    continue
                fp = dp / fn
                if fp.is_symlink():
                    try:
                        fp.resolve().relative_to(root_res)
                    except ValueError:
                        continue
                if fp.suffix.lower() in _BINARY_EXTS:
                    continue
                frel = fp.relative_to(root_res).as_posix()
                if is_sensitive_workspace_path(frel) or _is_excluded_rel(frel, excludes):
                    continue
                files_to_scan.append(fp)

    matches_out: list[str] = []
    truncated = False
    for fp in files_to_scan:
        if cancel_event is not None and cancel_event.is_set():
            return False, "Đã dừng theo yêu cầu người dùng."
        try:
            if fp.stat().st_size > 1024 * 1024:
                continue
            raw_bytes = fp.read_bytes()
        except OSError:
            continue
        if b"\x00" in raw_bytes[:2048]:
            continue
        text = raw_bytes.decode("utf-8", errors="replace")
        frel = fp.relative_to(root_res).as_posix()
        for idx, line in enumerate(text.splitlines(), start=1):
            if pattern.search(line):
                matches_out.append(f"{frel}:{idx}: {line[:240]}")
                if len(matches_out) >= max_matches:
                    truncated = True
                    break
        if truncated:
            break

    if not matches_out:
        return True, f"No matches for `{query}` under `{rel_posix or '.'}`."
    res_txt = f"Matches for `{query}` ({len(matches_out)}{'+' if truncated else ''}):\n" + "\n".join(matches_out)
    if truncated:
        res_txt += f"\n... (truncated at {max_matches} matches)"
    return True, _cap_output(redact_tool_output(res_txt, extra_secrets))


def _tool_read_file(
    root: Path,
    args: dict[str, Any],
    *,
    extra_secrets: tuple[str, ...] = (),
) -> tuple[bool, str]:
    raw_p = str(args.get("path") or "").strip()
    if not raw_p:
        return False, "Tham số `path` không được để trống."
    target, rel_posix, err = _resolve_workspace_path(root, raw_p)
    if err or target is None:
        return False, err
    if not target.exists():
        return False, f"Không tìm thấy tệp `{rel_posix}`."
    if target.is_dir():
        return False, f"`{rel_posix}` là thư mục — hãy dùng `list_dir`."
    if target.suffix.lower() in _BINARY_EXTS:
        return False, f"`{rel_posix}` là tệp nhị phân ({target.suffix}), không thể đọc dạng văn bản."

    try:
        sz = target.stat().st_size
    except OSError as exc:
        return False, f"Không thể đọc thông tin tệp `{rel_posix}`: {exc}"
    if sz > MAX_READ_FILE_BYTES:
        return False, f"Tệp `{rel_posix}` quá lớn ({sz} bytes > {MAX_READ_FILE_BYTES} bytes); hãy dùng `grep_search`."

    try:
        raw_bytes = target.read_bytes()
    except OSError as exc:
        return False, f"Không thể đọc tệp `{rel_posix}`: {exc}"
    if b"\x00" in raw_bytes[:2048]:
        return False, f"`{rel_posix}` chứa dữ liệu nhị phân."

    all_lines = raw_bytes.decode("utf-8", errors="replace").splitlines()
    total_lines = len(all_lines)

    try:
        start_line = max(1, int(args.get("start_line") or 1))
    except (TypeError, ValueError):
        start_line = 1
    try:
        req_end = int(args.get("end_line") or (start_line + 249))
    except (TypeError, ValueError):
        req_end = start_line + 249
    end_line = min(total_lines, max(start_line, min(req_end, start_line + MAX_READ_LINES - 1)))

    if total_lines == 0:
        return True, f"File `{rel_posix}` is empty (0 lines)."
    if start_line > total_lines:
        return True, f"File `{rel_posix}` has only {total_lines} lines (requested start_line={start_line})."

    numbered = [f"{ln}: {all_lines[ln - 1]}" for ln in range(start_line, end_line + 1)]
    header = f"File: `{rel_posix}` (showing lines {start_line}-{end_line} of {total_lines}):"
    out = header + "\n" + "\n".join(numbered)
    if end_line < total_lines:
        out += f"\n... ({total_lines - end_line} more lines; call read_file with start_line={end_line + 1})"
    return True, _cap_output(redact_tool_output(out, extra_secrets))


def _tool_workspace_stats(
    root: Path,
    args: dict[str, Any],
    *,
    cancel_event: threading.Event | None = None,
    extra_secrets: tuple[str, ...] = (),
) -> tuple[bool, str]:
    target, rel_posix, err = _resolve_workspace_path(root, args.get("path", "."))
    if err or target is None:
        return False, err
    if not target.exists() or not target.is_dir():
        return False, f"Không tìm thấy thư mục `{rel_posix or '.'}`."

    excludes = _normalize_exclude_patterns(args.get("exclude_paths"))
    include_git = bool(args.get("include_git", True))
    try:
        max_depth = max(1, min(3, int(args.get("max_depth") or 2)))
    except (TypeError, ValueError):
        max_depth = 2

    root_res = root.resolve()
    by_dir: dict[str, list[int]] = {}  # dir -> [files, lines]
    by_ext: dict[str, list[int]] = {}  # ext -> [files, lines]
    largest: list[tuple[int, str]] = []
    total_files = 0
    total_lines = 0
    max_files_scan = 8000
    hit_cap = False

    for dirpath, dirnames, filenames in os.walk(target, followlinks=False):
        if cancel_event is not None and cancel_event.is_set():
            return False, "Đã dừng theo yêu cầu người dùng."
        dp = Path(dirpath)
        dirnames[:] = [
            dn for dn in sorted(dirnames)
            if dn not in DEFAULT_SKIP_DIRS
            and not _is_excluded_rel((dp / dn).relative_to(root_res).as_posix(), excludes)
        ]
        for fn in filenames:
            fp = dp / fn
            if fp.is_symlink():
                try:
                    fp.resolve().relative_to(root_res)
                except ValueError:
                    continue
            ext = fp.suffix.lower() or "(no ext)"
            if ext in _BINARY_EXTS:
                continue
            try:
                frel = fp.relative_to(root_res).as_posix()
                trel = fp.relative_to(target).as_posix()
            except ValueError:
                continue
            if is_sensitive_workspace_path(frel) or _is_excluded_rel(frel, excludes):
                continue
            try:
                st = fp.stat()
                if st.st_size > 2 * 1024 * 1024:
                    continue
                raw = fp.read_bytes()
            except OSError:
                continue
            if b"\x00" in raw[:1024]:
                continue
            n_lines = raw.count(b"\n") + (1 if raw and not raw.endswith(b"\n") else 0)
            total_files += 1
            total_lines += n_lines

            parts = trel.split("/")
            bucket = "/".join(parts[:-1][:max_depth]) if len(parts) > 1 else "(root)"
            d_acc = by_dir.setdefault(bucket, [0, 0])
            d_acc[0] += 1
            d_acc[1] += n_lines

            e_acc = by_ext.setdefault(ext, [0, 0])
            e_acc[0] += 1
            e_acc[1] += n_lines

            largest.append((n_lines, frel))
            if total_files >= max_files_scan:
                hit_cap = True
                break
        if hit_cap:
            break

    largest.sort(key=lambda x: x[0], reverse=True)
    top_dirs = sorted(by_dir.items(), key=lambda kv: kv[1][1], reverse=True)[:35]
    top_exts = sorted(by_ext.items(), key=lambda kv: kv[1][1], reverse=True)[:15]

    lines_out: list[str] = [
        f"Workspace Stats for `{rel_posix or '.'}` (excluded={excludes or []}):",
        f"- Total text files: {total_files}{'+' if hit_cap else ''}",
        f"- Total lines (LOC): {total_lines:,}",
        "",
        "### By Directory (top by LOC)",
    ]
    for dname, (fc, lc) in top_dirs:
        lines_out.append(f"- `{dname}`: {lc:,} lines ({fc} files)")

    lines_out.append("")
    lines_out.append("### By Extension")
    for ename, (fc, lc) in top_exts:
        lines_out.append(f"- `{ename}`: {lc:,} lines ({fc} files)")

    lines_out.append("")
    lines_out.append("### Largest Files (top 20)")
    for lc, frel in largest[:20]:
        lines_out.append(f"- `{frel}`: {lc:,} lines")

    if include_git and (root_res / ".git").exists():
        git_bin = shutil.which("git")
        if git_bin:
            try:
                env = dict(os.environ)
                env.setdefault("TMPDIR", "/Volumes/WD_BLACK/System/Temp" if Path("/Volumes/WD_BLACK/System/Temp").is_dir() else "/tmp")
                br = subprocess.run([git_bin, "-C", str(root_res), "rev-parse", "--abbrev-ref", "HEAD"], capture_output=True, text=True, timeout=5, env=env)
                st_proc = subprocess.run([git_bin, "-C", str(root_res), "status", "--short"], capture_output=True, text=True, timeout=8, env=env)
                status_lines = [ln for ln in (st_proc.stdout or "").splitlines() if ln.strip()]
                lines_out.append("")
                lines_out.append("### Git Summary (read-only)")
                lines_out.append(f"- Branch: `{(br.stdout or '').strip() or 'unknown'}`")
                lines_out.append(f"- Uncommitted changes: {len(status_lines)}")
                if status_lines:
                    lines_out.append("```text\n" + "\n".join(status_lines[:40]) + ("\n..." if len(status_lines) > 40 else "") + "\n```")
            except Exception:
                pass

    return True, _cap_output(redact_tool_output("\n".join(lines_out), extra_secrets))


def _tool_edit_file(root: Path, args: dict[str, Any]) -> tuple[bool, str]:
    raw_p = str(args.get("path") or "").strip()
    if not raw_p:
        return False, "Tham số `path` không được để trống."
    target, rel_posix, err = _resolve_workspace_path(root, raw_p, for_write=True)
    if err or target is None:
        return False, err
    if not target.exists() or not target.is_file():
        return False, f"Không tìm thấy tệp `{rel_posix}` để chỉnh sửa."

    old_text = args.get("old_text")
    new_text = args.get("new_text")
    if not isinstance(old_text, str) or not old_text:
        return False, "Tham số `old_text` phải là chuỗi không rỗng."
    if not isinstance(new_text, str):
        return False, "Tham số `new_text` phải là chuỗi."
    replace_all = bool(args.get("replace_all", False))

    try:
        original = target.read_text(encoding="utf-8")
    except Exception as exc:
        return False, f"Không thể đọc tệp `{rel_posix}`: {exc}"

    occurrences = original.count(old_text)
    if occurrences == 0:
        return False, f"Không tìm thấy `old_text` trong `{rel_posix}`. Hãy dùng `read_file` để kiểm tra đúng nội dung hiện tại."
    if occurrences > 1 and not replace_all:
        return False, f"`old_text` xuất hiện {occurrences} lần trong `{rel_posix}`. Hãy thêm ngữ cảnh xung quanh để định vị duy nhất hoặc đặt `replace_all=true`."

    updated = original.replace(old_text, new_text) if replace_all else original.replace(old_text, new_text, 1)
    try:
        target.write_text(updated, encoding="utf-8")
    except OSError as exc:
        return False, f"Không thể ghi tệp `{rel_posix}`: {exc}"

    diff_lines = list(
        difflib.unified_diff(
            original.splitlines(),
            updated.splitlines(),
            fromfile=f"a/{rel_posix}",
            tofile=f"b/{rel_posix}",
            lineterm="",
            n=2,
        )
    )
    diff_preview = "\n".join(diff_lines[:80])
    if len(diff_lines) > 80:
        diff_preview += f"\n... ({len(diff_lines) - 80} more diff lines)"
    return True, f"Edited `{rel_posix}` ({occurrences if replace_all else 1} replacement(s)).\n```diff\n{diff_preview}\n```"


def _tool_write_file(root: Path, args: dict[str, Any]) -> tuple[bool, str]:
    raw_p = str(args.get("path") or "").strip()
    if not raw_p:
        return False, "Tham số `path` không được để trống."
    content = args.get("content")
    if not isinstance(content, str):
        return False, "Tham số `content` phải là chuỗi."
    overwrite = bool(args.get("overwrite", False))

    target, rel_posix, err = _resolve_workspace_path(root, raw_p, allow_missing=True, for_write=True)
    if err or target is None:
        return False, err
    if target.exists() and target.is_dir():
        return False, f"`{rel_posix}` là một thư mục."
    if target.exists() and not overwrite:
        return False, f"Tệp `{rel_posix}` đã tồn tại. Dùng `edit_file` hoặc truyền `overwrite=true`."

    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    except OSError as exc:
        return False, f"Không thể ghi tệp `{rel_posix}`: {exc}"

    n_lines = len(content.splitlines())
    return True, f"Wrote `{rel_posix}` ({len(content.encode('utf-8'))} bytes, {n_lines} lines)."


def _terminate_proc_group(proc: subprocess.Popen[Any], grace_seconds: float = 2.0) -> None:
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
        proc.wait(timeout=1.5)
    except Exception:
        pass


def _tool_run_command(
    root: Path,
    args: dict[str, Any],
    *,
    execution_mode: str = "auto",
    tool_env: dict[str, str] | None = None,
    cancel_event: threading.Event | None = None,
    extra_secrets: tuple[str, ...] = (),
    allow_docker_socket: bool = False,
    chrome_cdp_ports: list[int] | tuple[int, ...] | None = None,
) -> tuple[bool, str]:
    cmd = str(args.get("command") or "").strip()
    if not cmd:
        return False, "Tham số `command` không được để trống."

    for pat in _ALWAYS_BLOCKED_CMD_PATTERNS:
        if pat.search(cmd):
            return False, "Lệnh bị chặn vì có nguy cơ phá hủy hệ thống nghiêm trọng."

    mode_norm = normalize_execution_mode(execution_mode) or "auto"
    if mode_norm == "review":
        return False, "Không được chạy lệnh ở chế độ chỉ đọc."
    allow_docker_socket = bool(allow_docker_socket) and mode_norm == "turbo"
    if mode_norm != "turbo":
        for pat in _AUTO_BLOCKED_CMD_PATTERNS:
            if pat.search(cmd):
                return False, "Lệnh bị chặn ở chế độ Auto (yêu cầu chuyển chế độ Turbo hoặc xin xác nhận người dùng)."

    cwd_rel = str(args.get("cwd_rel") or ".").strip() or "."
    cwd_path, rel_posix, err = _resolve_workspace_path(root, cwd_rel)
    if err or cwd_path is None:
        return False, err
    if not cwd_path.is_dir():
        return False, f"Thư mục làm việc `{rel_posix or '.'}` không tồn tại."

    default_timeout = 90.0 if mode_norm == "turbo" else 30.0
    try:
        timeout_s = max(2.0, min(MAX_CMD_TIMEOUT_SECONDS, float(args.get("timeout_seconds") or default_timeout)))
    except (TypeError, ValueError):
        timeout_s = default_timeout

    # P1.3: Allowlisted subprocess env + Seatbelt kernel isolation (fail-closed)
    import tempfile
    from control_plane.sandbox import (
        SandboxGateError,
        build_allowlisted_subprocess_env,
        wrap_cmd_in_seatbelt,
    )

    if str(os.environ.get("SF_HTTP_AGENT_REQUIRE_SHELL_APPROVAL") or "").strip().lower() in ("1", "true", "yes"):
        if not bool(args.get("approved", False)):
            return False, "Lệnh `run_command` yêu cầu phê duyệt tường minh (approved=true) theo chính sách bảo mật."

    base_source = tool_env if isinstance(tool_env, dict) and tool_env else os.environ
    extra_cmd_env: dict[str, str] = {}
    if allow_docker_socket:
        dh = str(base_source.get("DOCKER_HOST") or os.environ.get("DOCKER_HOST") or "").strip()
        if not dh:
            cand_sock = Path.home() / ".docker" / "run" / "docker.sock"
            if cand_sock.exists():
                dh = f"unix://{cand_sock}"
        if dh:
            extra_cmd_env["DOCKER_HOST"] = dh
    env = build_allowlisted_subprocess_env(base_source, extra_env=extra_cmd_env or None)
    env.setdefault("PYTHONUNBUFFERED", "1")
    # Also collect secret env values from host/tool_env so redact_tool_output scrubs them if echoed
    dynamic_secrets = list(extra_secrets)
    for sk, sv in os.environ.items():
        if sv and len(sv) >= 8 and any(tok in sk.upper() for tok in ("SECRET", "TOKEN", "PASSWORD", "API_KEY", "SESSION_STRING")):
            dynamic_secrets.append(sv)
    redaction_secrets = tuple(dynamic_secrets)

    shell_bin = "/bin/zsh" if Path("/bin/zsh").exists() else "/bin/sh"
    tmp_root = Path("/Volumes/WD_BLACK/System/Temp")
    sb_base = tmp_root if tmp_root.is_dir() else root.parent
    try:
        sb_td = tempfile.TemporaryDirectory(dir=sb_base, prefix="sf_agent_cmd_")
    except OSError as exc:
        return False, f"Không thể khởi tạo thư mục sandbox tạm: {exc}"

    try:
        env["TMPDIR"] = sb_td.name
        env.setdefault("XDG_CACHE_HOME", str(Path(sb_td.name) / "xdg-cache"))
        env.setdefault("XDG_STATE_HOME", str(Path(sb_td.name) / "xdg-state"))
        try:
            wrapped_cmd, _ = wrap_cmd_in_seatbelt(
                [shell_bin, "-c", cmd],
                execution_cwd=root,
                scratch_dir=sb_td.name,
                adapter_id="custom_cli",
                readonly_workspace=False,
                network_policy="adapter_only",
                allow_docker_socket=bool(allow_docker_socket),
                chrome_cdp_ports=None,  # HTTP agents use brokered browser tools, never raw CDP.
            )
        except SandboxGateError as exc:
            return False, f"Lệnh bị chặn vì sandbox không khả dụng (fail-closed): {exc}"

        try:
            proc = subprocess.Popen(
                wrapped_cmd,
                cwd=str(cwd_path),
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                errors="replace",
                start_new_session=True,
            )
        except OSError as exc:
            return False, f"Không thể khởi chạy lệnh: {exc}"

        out_buf: list[str] = []
        err_buf: list[str] = []

        def _drain(stream: Any, target_list: list[str]) -> None:
            if stream is None:
                return
            total = 0
            cap = MAX_CMD_OUTPUT_CHARS * 2
            try:
                for chunk in iter(lambda: stream.read(4096), ""):
                    if total < cap:
                        target_list.append(chunk[: cap - total])
                        total += len(chunk)
            except Exception:
                pass
            finally:
                try:
                    stream.close()
                except Exception:
                    pass

        t_out = threading.Thread(target=_drain, args=(proc.stdout, out_buf), daemon=True)
        t_err = threading.Thread(target=_drain, args=(proc.stderr, err_buf), daemon=True)
        t_out.start()
        t_err.start()

        started = time.monotonic()
        timed_out = False
        cancelled = False
        while proc.poll() is None:
            if cancel_event is not None and cancel_event.is_set():
                cancelled = True
                _terminate_proc_group(proc)
                break
            if (time.monotonic() - started) >= timeout_s:
                timed_out = True
                _terminate_proc_group(proc)
                break
            time.sleep(0.08)

        t_out.join(timeout=1.5)
        t_err.join(timeout=1.5)

        stdout_txt = redact_tool_output("".join(out_buf).strip(), redaction_secrets)
        stderr_txt = redact_tool_output("".join(err_buf).strip(), redaction_secrets)
        rc = proc.returncode if proc.returncode is not None else -1

        if cancelled:
            return False, "Lệnh đã dừng theo yêu cầu người dùng."
        parts: list[str] = [f"Command `{cmd}` exited with code {rc}" + (f" (TIMED OUT after {int(timeout_s)}s)" if timed_out else "")]
        if stdout_txt:
            parts.append(f"STDOUT:\n{_cap_output(stdout_txt, MAX_CMD_OUTPUT_CHARS)}")
        if stderr_txt:
            parts.append(f"STDERR:\n{_cap_output(stderr_txt, MAX_CMD_OUTPUT_CHARS // 2)}")
        ok = (not timed_out) and rc == 0
        return ok, _cap_output("\n\n".join(parts), MAX_TOOL_OUTPUT_CHARS)
    finally:
        try:
            sb_td.cleanup()
        except Exception:
            pass


# ── Unified Dispatcher ────────────────────────────────────────────────────────

def execute_workspace_tool(
    name: str,
    arguments: dict[str, Any] | str | None,
    *,
    cwd: str | Path,
    readonly: bool = False,
    execution_mode: str = "auto",
    tool_env: dict[str, str] | None = None,
    cancel_event: threading.Event | None = None,
    extra_secrets: tuple[str, ...] = (),
    broker_url: str = "",
    broker_token: str = "",
    allow_docker_socket: bool = False,
    chrome_cdp_ports: list[int] | tuple[int, ...] | None = None,
) -> tuple[bool, str, dict[str, Any]]:
    """Execute one workspace tool safely. Returns `(ok, result_text, parsed_args)`."""
    tname = str(name or "").strip()
    if isinstance(arguments, str):
        raw_s = arguments.strip()
        if not raw_s:
            args: dict[str, Any] = {}
        else:
            try:
                loaded = json.loads(raw_s)
                args = loaded if isinstance(loaded, dict) else {}
            except json.JSONDecodeError as exc:
                return False, f"Tham số JSON cho tool `{tname}` không hợp lệ: {exc}", {}
    elif isinstance(arguments, dict):
        args = arguments
    else:
        args = {}

    is_ro = normalize_execution_mode(execution_mode, readonly=readonly) == "review"
    if is_ro and tname in WRITE_TOOL_NAMES:
        return False, f"Tool `{tname}` bị cấm ở chế độ Request Review (chỉ đọc).", args

    root = Path(cwd).resolve()
    if not root.is_dir():
        return False, f"Workspace `{root}` không tồn tại.", args

    if tname == "list_dir":
        ok, out = _tool_list_dir(root, args)
        return ok, out, args
    if tname == "find_files":
        ok, out = _tool_find_files(root, args)
        return ok, out, args
    if tname == "grep_search":
        ok, out = _tool_grep_search(root, args, cancel_event=cancel_event, extra_secrets=extra_secrets)
        return ok, out, args
    if tname == "read_file":
        ok, out = _tool_read_file(root, args, extra_secrets=extra_secrets)
        return ok, out, args
    if tname == "workspace_stats":
        ok, out = _tool_workspace_stats(root, args, cancel_event=cancel_event, extra_secrets=extra_secrets)
        return ok, out, args
    if tname == "edit_file":
        ok, out = _tool_edit_file(root, args)
        return ok, out, args
    if tname == "write_file":
        ok, out = _tool_write_file(root, args)
        return ok, out, args
    if tname == "run_command":
        ok, out = _tool_run_command(
            root,
            args,
            execution_mode=execution_mode,
            tool_env=tool_env,
            cancel_event=cancel_event,
            extra_secrets=extra_secrets,
            allow_docker_socket=bool(allow_docker_socket) and not is_ro,
        )
        return ok, out, args

    if tname in ("sf_tools_list", "sf_tool_call"):
        if not broker_url or not broker_token:
            return False, "SoftwareFactory Tool Broker chưa được kích hoạt trong phiên này.", args
        from control_plane.mcp_broker import call_broker_http  # noqa: PLC0415
        scrub_secrets = tuple(s for s in (*extra_secrets, broker_token) if s)
        if tname == "sf_tools_list":
            ok_b, res_b = call_broker_http(broker_url, broker_token, "tools/list", {})
            if not ok_b:
                return False, redact_tool_output(str(res_b), scrub_secrets), args
            tools = [t for t in ((res_b.get("tools") or []) if isinstance(res_b, dict) else []) if isinstance(t, dict)]
            filt = str(args.get("filter") or "").strip().lower()
            if filt:
                tools = [
                    t for t in tools
                    if filt in str(t.get("name") or "").lower() or filt in str(t.get("description") or "").lower()
                ]
            summary = [
                {"name": t.get("name"), "description": t.get("description"), "inputSchema": t.get("inputSchema")}
                for t in tools
            ]
            full_json = redact_tool_output(
                json.dumps({"ok": True, "count": len(summary), "tools": summary}, ensure_ascii=False, separators=(",", ":")),
                scrub_secrets,
            )
            if len(full_json) <= MAX_TOOL_OUTPUT_CHARS:
                return True, full_json, args
            compact_tools: list[dict[str, Any]] = []
            for t in tools:
                schema = t.get("inputSchema") if isinstance(t.get("inputSchema"), dict) else {}
                props = schema.get("properties") if isinstance(schema.get("properties"), dict) else {}
                req_fields = [str(r) for r in (schema.get("required") or []) if str(r)]
                params_brief: dict[str, Any] = {}
                for pk, pv in props.items():
                    if isinstance(pv, dict):
                        if pv.get("enum"):
                            params_brief[pk] = {"enum": pv["enum"]}
                        else:
                            params_brief[pk] = str(pv.get("type") or "any")
                    else:
                        params_brief[pk] = "any"
                desc_line = str(t.get("description") or "").strip().splitlines()[0][:80]
                entry: dict[str, Any] = {"name": t.get("name"), "description": desc_line}
                if params_brief:
                    entry["params"] = params_brief
                if req_fields:
                    entry["required"] = req_fields
                compact_tools.append(entry)
            compact_json = redact_tool_output(
                json.dumps(
                    {
                        "ok": True,
                        "count": len(compact_tools),
                        "compact": True,
                        "hint": "Call sf_tools_list with filter='<prefix_or_name>' for full JSON schemas.",
                        "tools": compact_tools,
                    },
                    ensure_ascii=False,
                    separators=(",", ":"),
                ),
                scrub_secrets,
            )
            return True, _cap_output(compact_json, MAX_TOOL_OUTPUT_CHARS), args
        target_name = str(args.get("tool_name") or "").strip()
        target_args = args.get("arguments") if isinstance(args.get("arguments"), dict) else {}
        if not target_name:
            return False, "Tham số `tool_name` không được để trống.", args
        ok_b, res_b = call_broker_http(broker_url, broker_token, "tools/call", {"name": target_name, "arguments": target_args})
        if not ok_b:
            return False, redact_tool_output(str(res_b), scrub_secrets), args
        is_err = bool(res_b.get("isError")) if isinstance(res_b, dict) else False
        content = (res_b.get("content") or []) if isinstance(res_b, dict) else []
        txt = str(content[0].get("text") or "") if content and isinstance(content[0], dict) else json.dumps(res_b, ensure_ascii=False)
        return (not is_err), _cap_output(redact_tool_output(txt, scrub_secrets), MAX_TOOL_OUTPUT_CHARS), args

    return False, f"Tool không tồn tại: `{tname}`.", args
