"""
Software Factory — Unsandboxed Loopback MCP Tool Broker
=======================================================
Runs inside the Dashboard / Control Plane process (outside macOS Seatbelt) on
`127.0.0.1:<port>` (default `3459`, range `3459..3468`).

Sandboxed CLI agents (`codex_local`, `agy_local`, etc.) and HTTP API agents
(`custom_api_9router`) receive an ephemeral, per-run bearer token via
`SF_MCP_BROKER_TOKEN` and are granted outbound TCP access ONLY to this single
loopback port — while `dashboard/data/tool-connectors-config.json`,
`shared/credentials`, `rclone.conf`, and `Keychains` remain kernel-denied.

Security invariants:
  - Loopback-only bind (`127.0.0.1`) + strict client IP check.
  - Strict `Host` header allowlist (blocks DNS rebinding).
  - Strict rejection of any `Origin` header (blocks cross-origin browser CSRF).
  - In-memory ephemeral tokens stored as SHA-256 digests, verified with
    `hmac.compare_digest`, bounded TTL, and revoked when the run exits.
  - `readonly=True` tokens hide AND reject all mutating tools across Gmail,
    Google Workspace, and Telegram.
  - `sf_cloudflare_whoami` enforces `_STRICT_SCOPED_CLI_SECRET_KEYS` via
    `tool_connectors.get_enabled_tool_env(adapter_id=..., project_slug=...)`.
  - Redacts raw secret patterns and the caller's bearer token from every reply.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import queue
import re
import secrets
import shutil
import signal
import sqlite3
import subprocess
import sys
import threading
import time
from typing import Any
import urllib.error
import urllib.parse
import urllib.request

_DASHBOARD_DIR = str(Path(__file__).resolve().parent.parent)
_MCP_DIR = str(Path(__file__).resolve().parent.parent / "mcp_servers")
_SCRIPTS_DIR = str(Path(__file__).resolve().parent.parent.parent / "scripts")
for _p in (_DASHBOARD_DIR, _MCP_DIR, _SCRIPTS_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import gmail_mcp  # noqa: E402
import google_workspace_mcp  # noqa: E402
import tool_connectors  # noqa: E402

MCP_BROKER_DEFAULT_PORT = 3459
MCP_BROKER_PORTS = range(3459, 3469)
MAX_BODY_BYTES = 4 * 1024 * 1024

GMAIL_WRITE_TOOLS: frozenset[str] = frozenset({
    "gmail_send_email",
    "gmail_reply_email",
    "gmail_modify_labels",
    "gmail_trash_message",
    "gmail_create_draft",
})
TELEGRAM_READONLY_TOOLS: frozenset[str] = frozenset({
    "tg_whoami",
    "tg_list_accounts",
    "tg_list_chats",
    "tg_read_messages",
    "tg_search_messages",
    "tg_list_bots",
    "tg_check_bot_health",
    "tg_get_bot_info",
})

_BUILTIN_SPECS: list[dict[str, Any]] = [
    {
        "name": "sf_resource_run",
        "description": "Offline Factory operations. Pass JSON data, never paths or secrets. events: events with string id. har: log.entries. pixels: before and after RGBA hex. browser: static html and CSS selector. latency: times in ms or HAR. duplicates: source. contract: cases with expected and actual.",
        "inputSchema":{"type":"object","properties":{
            "operation":{"enum":["events","har","pixels","browser","latency","duplicates","contract"]},
            "data":{"type":"object"}},"required":["operation","data"],"additionalProperties":False},
    },
    {
        "name": "sf_broker_status",
        "description": "Report live readiness of SoftwareFactory's own credentials & CLIs (Docker, Chrome, Google OAuth, Gmail/Workspace scopes, rclone, wrangler/Cloudflare, Telegram, GitHub) without exposing secrets.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "sf_cloudflare_whoami",
        "description": "Verify Cloudflare API token scoped strictly to the current SoftwareFactory adapter + project (read-only; never exposes raw token).",
        "inputSchema": {"type": "object", "properties": {}},
    },
]

DOCKER_TOOLS_SPEC: list[dict[str, Any]] = [
    {
        "name": "sf_docker_status",
        "description": "Inspect Docker Desktop status, daemon readiness, running/total containers, WD_BLACK/DockerData mount verification, RAM headroom, and effective project Docker policy (read-only).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "force_refresh": {"type": "boolean", "description": "Bypass cached telemetry and probe live Docker status (default: false)."},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "sf_docker_start",
        "description": "Start Docker Desktop on demand via SoftwareFactory's guarded DockerEngineManager (verifies WD_BLACK/DockerData mount & RAM headroom; waits until daemon is ready). Allowed in Auto and Turbo modes.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "reason": {"type": "string", "description": "Short reason logged to docker-history.json."},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "sf_docker_stop",
        "description": "Gracefully stop idle Docker Desktop. Cannot stop running containers or override active leases. Allowed in Auto and Turbo modes.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "reason": {"type": "string", "description": "Short reason logged to docker-history.json."},
            },
            "additionalProperties": False,
        },
    },
]

CHROME_LIFECYCLE_TOOLS_SPEC: list[dict[str, Any]] = [
    {
        "name": "sf_chrome_status",
        "description": "Inspect SoftwareFactory shared Chrome profile: running state, CDP debug port, cdp_active, active_leases, and health warnings (read-only; never reads cookies or tokens).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "profile": {"type": "string", "description": "Only shared is available."},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "sf_chrome_open",
        "description": "Start or attach to the SoftwareFactory shared Chrome profile on :9222 using canonical WD_BLACK flags (--use-mock-keychain, loopback CDP) and wait until CDP is ready. Use chrome_new_page to navigate in a private tab.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "profile": {"type": "string", "description": "Only shared is available."},
            },
            "additionalProperties": False,
        },
    },
]

# Never grant newly installed DevTools operations implicitly. In particular, arbitrary
# scripts, request bodies, file uploads and browser-wide management stay unavailable.
_CHROME_BRIDGE_ALLOWED_TOOLS = frozenset({
    "click", "close_page", "drag", "emulate", "fill", "fill_form", "get_css_styles",
    "handle_dialog", "hover", "list_pages", "navigate_page", "new_page", "press_key",
    "resize_page", "select_page", "take_screenshot", "take_snapshot", "type_text", "wait_for",
})

_CHROME_SPECS_LOCK = threading.Lock()
_CHROME_SPECS_CACHE: tuple[float, list[dict[str, Any]]] = (0.0, [])
_CHROME_SPECS_TTL = 300.0
_CHROME_BRIDGE_IDLE_TTL = 180.0

_TG_SPECS_LOCK = threading.Lock()
_TG_SPECS_CACHE: tuple[float, list[dict[str, Any]]] = (0.0, [])
_TG_SPECS_TTL = 300.0

_DIRECT_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _hash_token(raw: str) -> str:
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _connector_enabled_for_caller(cfg: dict[str, Any], cid: str, caller: dict[str, Any]) -> bool:
    ccfg = (cfg.get("connectors") or {}).get(cid)
    if not isinstance(ccfg, dict):
        return False
    if ccfg.get("enabled") is not True:
        return False
    aid = str(caller.get("adapter_id") or "").strip()
    bound = ccfg.get("bound_adapters")
    if not aid or (bound is not None and (not isinstance(bound, list) or aid not in bound)):
        return False
    scope = str(ccfg.get("scope") or "global")
    if scope not in ("global", "projects"):
        return False
    if scope == "projects":
        projs = ccfg.get("projects") or []
        slug = str(caller.get("project_slug") or "").strip()
        if not isinstance(projs, list) or not slug or slug not in projs:
            return False
    return True


def _workspace_tool_allowed(cfg: dict[str, Any], caller: dict[str, Any], name: str) -> bool:
    return _connector_enabled_for_caller(cfg, "google_workspace", caller) or (
        (name.startswith("gws_drive_") or name in ("gws_list_accounts", "gws_whoami"))
        and _connector_enabled_for_caller(cfg, "google_drive", caller)
    )


def _is_write_tool(name: str) -> bool:
    if name in ("sf_broker_status", "sf_cloudflare_whoami", "sf_resource_run", "sf_docker_status", "sf_chrome_status"):
        return False
    if name in ("sf_docker_start", "sf_docker_stop", "sf_chrome_open", "sf_chrome_close"):
        return True
    if name.startswith("chrome_"):
        return True
    if name in GMAIL_WRITE_TOOLS:
        return True
    if name in google_workspace_mcp.WRITE_TOOL_NAMES:
        return True
    if name.startswith("tg_"):
        return name not in TELEGRAM_READONLY_TOOLS
    if name in gmail_mcp.TOOL_HANDLERS or name in google_workspace_mcp.TOOL_HANDLERS:
        return False
    return True  # fail closed on unknown tools


def _mode_allows_tool(caller: dict[str, Any], name: str) -> bool:
    if not _is_write_tool(name):
        return True
    mode = caller.get("execution_mode", "auto")
    if caller.get("readonly", True) is not False or mode not in ("auto", "turbo"):
        return False
    if name.startswith(("gmail_", "gws_", "tg_")):
        return mode == "turbo"
    return name in {"sf_docker_start", "sf_docker_stop", "sf_chrome_open"} or (
        name.startswith("chrome_") and name[7:] in _CHROME_BRIDGE_ALLOWED_TOOLS
    )


def _lookup_project_docker_policy_raw(project_slug: str) -> dict[str, Any] | None:
    slug = str(project_slug or "").strip()
    if not slug or slug == "factory":
        return None
    from .storage_guard import StorageGuardConfig
    db_path = StorageGuardConfig().db_path
    try:
        conn = sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True, timeout=1.0)
        try:
            row = conn.execute(
                """SELECT pp.env_network_policy_json FROM projects_ref p
                   LEFT JOIN project_policies pp ON p.project_id = pp.project_id
                   WHERE p.slug = ? LIMIT 1""",
                (slug,),
            ).fetchone()
        finally:
            conn.close()
        if not row:
            raise PermissionError("Không tìm thấy dự án để kiểm tra quyền Docker.")
        parsed = json.loads(row[0] if row[0] is not None else "{}")
        if not isinstance(parsed, dict) or ("docker" in parsed and not isinstance(parsed["docker"], dict)):
            raise ValueError("Invalid project Docker policy")
        return parsed.get("docker")
    except (sqlite3.Error, ValueError, TypeError) as exc:
        # Never use factory_full_access as a fallback when policy lookup fails.
        raise PermissionError("Không thể xác minh chính sách Docker của dự án.") from exc


def _shared_chrome_meta() -> dict[str, Any]:
    import chrome_profiles
    manifest = chrome_profiles.parse_chrome_profiles_manifest(tool_connectors.SF_ROOT)
    meta = (manifest.get("profiles") or {}).get("shared")
    if not isinstance(meta, dict) or meta.get("debug_port") != 9222 or meta.get("keychain_mode") != "mock":
        raise PermissionError("Chrome shared yêu cầu cổng 9222 và mock keychain.")
    return meta


def _get_docker_manager():
    from .docker_manager import DockerEngineManager
    return DockerEngineManager(sf_root=tool_connectors.SF_ROOT)


def resolve_chat_host_capabilities(
    adapter_id: str,
    project_slug: str = "",
    *,
    readonly: bool = False,
    execution_mode: str = "auto",
) -> dict[str, Any]:
    """Single source of truth for Docker & Chrome capabilities granted to a Chat turn.

    Auto can manage an idle Docker daemon via the broker. The raw daemon socket
    is equivalent to host privileges and requires Turbo plus project permission.
    """
    mode = str(execution_mode or "").strip().lower()
    if readonly or mode not in ("auto", "turbo"):
        return {
            "allow_docker_lifecycle": False,
            "allow_docker_socket": False,
            "allow_docker_cli": False,
            "allow_chrome_mcp": False,
            "chrome_cdp_ports": [],
            "docker_policy_access": "readonly_blocked",
        }
    caller = {"adapter_id": str(adapter_id or "").strip(), "project_slug": str(project_slug or "").strip()}
    try:
        with tool_connectors._LOCK:
            cfg = tool_connectors._load_config()
    except Exception:
        cfg = {}

    allow_docker = False
    docker_access = "disabled"
    if _connector_enabled_for_caller(cfg, "docker", caller):
        try:
            mgr = _get_docker_manager()
            raw_proj = _lookup_project_docker_policy_raw(project_slug)
            eff = mgr.effective_project_policy(raw_proj)
            docker_access = str(eff.get("access") or "disabled")
            allow_docker = docker_access == "agent_allowed"
        except Exception:
            allow_docker = False

    allow_chrome = False
    if _connector_enabled_for_caller(cfg, "chrome_devtools_mcp", caller):
        try:
            _shared_chrome_meta()
            allow_chrome = True
        except Exception:
            pass

    return {
        "allow_docker_lifecycle": allow_docker,
        "allow_docker_socket": allow_docker and mode == "turbo",
        "allow_docker_cli": allow_docker and mode == "turbo",
        "allow_chrome_mcp": allow_chrome,
        "chrome_cdp_ports": [],  # CLI and HTTP share the same scoped bridge.
        "docker_policy_access": docker_access,
    }


def _tool_docker_status(caller: dict[str, Any], targs: dict[str, Any]) -> dict[str, Any]:
    mgr = _get_docker_manager()
    slug = str(caller.get("project_slug") or "").strip()
    raw_proj = _lookup_project_docker_policy_raw(slug)
    eff_pol = mgr.effective_project_policy(raw_proj)
    st = mgr.status(force=bool(targs.get("force_refresh", False)))
    return {
        "ok": True,
        "installed": bool(st.get("installed")),
        "running": bool(st.get("running")),
        "daemon_ready": bool(st.get("daemon_ready")),
        "server_version": st.get("server_version") or "",
        "running_containers": int(st.get("running_containers") or 0),
        "total_containers": int(st.get("total_containers") or 0),
        "ram_mb": st.get("ram_mb"),
        "wd_black_mounted": bool((st.get("storage") or {}).get("wd_black_mounted", False)),
        "docker_data_on_wd_black": bool((st.get("storage") or {}).get("on_wd_black", False)),
        "active_leases": st.get("active_leases") or [],
        "project_slug": slug or "factory",
        "effective_project_policy": eff_pol,
        "global_policy": st.get("policy") or mgr.get_policy(),
    }


def _tool_docker_start(caller: dict[str, Any], targs: dict[str, Any]) -> dict[str, Any]:
    mgr = _get_docker_manager()
    slug = str(caller.get("project_slug") or "").strip()
    aid = str(caller.get("adapter_id") or "").strip()
    eff_pol = mgr.effective_project_policy(_lookup_project_docker_policy_raw(slug))
    if eff_pol.get("access") != "agent_allowed":
        return {
            "ok": False,
            "error": (
                f"Dự án `{slug or 'factory'}` chưa được cấp quyền bật Docker (`access={eff_pol.get('access')}`). "
                "Bật `factory_full_access` hoặc `agent_allowed` trong Tools Hub → Docker Engine."
            ),
        }
    reason = str(targs.get("reason") or f"chat:{aid or 'agent'}:{slug or 'factory'}").strip()[:140]
    res = mgr.start(reason=reason, actor="chat_agent")
    st = res.get("status") if isinstance(res.get("status"), dict) else {}
    return {
        "ok": bool(res.get("ok")),
        "already_running": bool(res.get("already_running")),
        "elapsed_seconds": res.get("elapsed_seconds"),
        "message": res.get("message") or "",
        "error": res.get("error") or "",
        "daemon_ready": bool(st.get("daemon_ready", res.get("ok"))),
        "running_containers": int(st.get("running_containers") or 0),
    }


def _tool_docker_stop(caller: dict[str, Any], targs: dict[str, Any]) -> dict[str, Any]:
    mgr = _get_docker_manager()
    slug = str(caller.get("project_slug") or "").strip()
    aid = str(caller.get("adapter_id") or "").strip()
    eff_pol = mgr.effective_project_policy(_lookup_project_docker_policy_raw(slug))
    if eff_pol.get("access") != "agent_allowed":
        return {
            "ok": False,
            "error": f"Dự án `{slug or 'factory'}` chưa được cấp quyền tắt Docker (`access={eff_pol.get('access')}`).",
        }
    reason = str(targs.get("reason") or f"chat:{aid or 'agent'}:{slug or 'factory'}").strip()[:140]
    if targs.get("force", False) is not False or targs.get("stop_containers", False) is not False:
        raise PermissionError("Chat chỉ được tắt Docker khi không có container hoặc lease đang chạy.")
    res = mgr.stop(
        stop_containers=False,
        force=False,
        reason=reason,
        actor="chat_agent",
    )
    return {
        "ok": bool(res.get("ok")),
        "already_stopped": bool(res.get("already_stopped")),
        "elapsed_seconds": res.get("elapsed_seconds"),
        "reclaimed_ram_mb": res.get("reclaimed_ram_mb"),
        "message": res.get("message") or "",
        "error": res.get("error") or "",
    }


def _sanitize_chrome_profile_summary(item: dict[str, Any]) -> dict[str, Any]:
    return {
        "name": str(item.get("name") or ""),
        "scope": str(item.get("scope") or ""),
        "security_zone": str(item.get("security_zone") or ""),
        "debug_port": item.get("debug_port"),
        "configured_debug_port": item.get("configured_debug_port", item.get("debug_port")),
        "live_debug_port": item.get("live_debug_port"),
        "cdp_ready_on_configured_port": bool(item.get("cdp_ready_on_configured_port")),
        "owner_classification": str(item.get("owner_classification") or ""),
        "running": bool(item.get("running")),
        "cdp_active": bool(item.get("cdp_active")),
        "active_leases": int(item.get("active_leases") or 0),
        "initialized": bool(item.get("initialized")),
        "valid_structure": bool(item.get("valid_structure")),
        "warnings": list(item.get("warnings") or []),
        "issues": list(item.get("issues") or []),
    }


def _tool_chrome_status(targs: dict[str, Any]) -> dict[str, Any]:
    import chrome_profiles  # noqa: PLC0415
    sf_root = tool_connectors.SF_ROOT
    if targs.get("profile", "shared") != "shared":
        raise PermissionError("Chat chỉ hỗ trợ Chrome shared.")
    info = chrome_profiles.inspect_profile(sf_root, "shared", _shared_chrome_meta(), include_size=False)
    summary = _sanitize_chrome_profile_summary(info)
    key, value = ("profile", summary) if "profile" in targs else ("profiles", [summary])
    return {"ok": True, "default_profile": "shared", key: value}


def _tool_chrome_open(targs: dict[str, Any]) -> dict[str, Any]:
    import chrome_profiles
    sf_root = tool_connectors.SF_ROOT
    if targs.get("profile", "shared") != "shared":
        raise PermissionError("Chat chỉ hỗ trợ Chrome shared.")
    _shared_chrome_meta()
    prof = "shared"
    if targs.get("url") not in (None, "", "about:blank") or targs.get("new_window"):
        raise PermissionError("Dùng chrome_new_page để mở URL trong tab riêng của phiên.")
    res = chrome_profiles.open_profile(
        sf_root,
        prof,
        url="about:blank",
        wait_ready=True,
        new_window_if_running=False,
        require_configured_port=True,
    )
    return {
        "ok": bool(res.get("ok")),
        "profile": res.get("profile"),
        "debug_port": res.get("debug_port"),
        "url": res.get("url"),
        "already_running": bool(res.get("already_running")),
        "target_id": res.get("target_id") or "",
        "opened_new_window": bool(res.get("opened_new_window")),
        "reused_existing_window": bool(res.get("reused_existing_window")),
    }


def _resolve_chrome_devtools_mcp_cmd(cfg: dict[str, Any]) -> tuple[list[str], int]:
    """Pin the bridge endpoint from factory.yaml + single canonical WD_BLACK binary resolver (no PATH fallback)."""
    import chrome_profiles  # noqa: PLC0415

    meta = _shared_chrome_meta()
    port = int(meta["debug_port"])
    ccfg = (cfg.get("connectors") or {}).get("chrome_devtools_mcp") or {}
    ov = ccfg.get("mcp_override") if isinstance(ccfg.get("mcp_override"), dict) else {}
    raw_override = str(ov.get("command") or "").strip()
    cmd_bin = ""
    if raw_override:
        try:
            cmd_bin = str(chrome_profiles.resolve_chrome_devtools_mcp_binary(override_path=raw_override))
        except RuntimeError:
            cmd_bin = ""
    if not cmd_bin:
        try:
            cmd_bin = str(chrome_profiles.resolve_chrome_devtools_mcp_binary())
        except RuntimeError:
            cmd_bin = ""
    args = ["--browserUrl", f"http://127.0.0.1:{port}", "--no-usage-statistics",
            "--no-javascript-evaluation", "--no-file-navigations", "--page-id-routing",
            "--experimental-structured-content"]
    return ([cmd_bin, *args] if cmd_bin else []), port


def _sanitize_chrome_artifact_path(raw_name: str, *, default_ext: str = ".png") -> Path:
    vol = Path(os.environ.get("SF_STORAGE_VOLUME", "/Volumes/WD_BLACK"))
    sys_dir = vol / "System"
    if not sys_dir.is_dir():
        raise RuntimeError(f"WD_BLACK storage volume is not mounted ({sys_dir}).")
    art_dir = (sys_dir / "Temp" / "sf-chrome-artifacts").resolve()
    art_dir.relative_to(sys_dir.resolve())
    art_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    base = re.sub(r"[^a-zA-Z0-9._-]+", "_", Path(str(raw_name or "capture")).name).lstrip(".")[:80]
    if not base:
        base = f"capture{default_ext}"
    if "." not in base:
        base += default_ext
    dest = (art_dir / f"{secrets.token_hex(12)}_{base}").resolve()
    dest.relative_to(art_dir)
    return dest


class _ChromeDevToolsBridge:
    """Managed persistent stdio MCP client for `chrome-devtools-mcp` hosted inside LocalMcpBroker.

    Gives HTTP API adapters and CLI clients isolated, per-turn Chrome control
    (`chrome_list_pages`, `chrome_new_page`, `chrome_navigate_page`, `chrome_take_snapshot`,
    `chrome_click`, `chrome_fill`, `chrome_close_page`, ...) while
    blocking host-file exfiltration (`upload_file`), confining artifact paths to WD_BLACK Temp,
    and tearing down cleanly on broker shutdown.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._proc: subprocess.Popen[str] | None = None
        self._reader_thread: threading.Thread | None = None
        self._resp_queue: queue.Queue[dict[str, Any] | None] = queue.Queue()
        self._req_id = 0
        self._cmd_sig: tuple[str, ...] = ()
        self._cdp_port = 9222
        self._last_used = 0.0
        self._active_contexts: set[str] = set()

    def _kill_proc_locked(self) -> None:
        proc = self._proc
        self._proc = None
        self._cmd_sig = ()
        self._active_contexts.clear()
        if proc is None:
            return
        try:
            if proc.stdin is not None:
                proc.stdin.close()
        except Exception:
            pass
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
            proc.wait(timeout=1.5)
        except subprocess.TimeoutExpired:
            try:
                if pgid and pgid > 0:
                    os.killpg(pgid, signal.SIGKILL)
                else:
                    proc.kill()
            except OSError:
                pass
            try:
                proc.wait(timeout=1.0)
            except Exception:
                pass

    def close(self) -> None:
        with self._lock:
            self._kill_proc_locked()

    def _ensure_started_locked(self, cfg: dict[str, Any]) -> None:
        argv, cdp_port = _resolve_chrome_devtools_mcp_cmd(cfg)
        if not argv:
            raise RuntimeError("`chrome-devtools-mcp` binary không tìm thấy trên WD_BLACK.")
        sig = tuple(argv)
        now = time.monotonic()
        if (
            self._proc is not None
            and self._proc.poll() is None
            and self._cmd_sig == sig
            and (self._active_contexts or (now - self._last_used) < _CHROME_BRIDGE_IDLE_TTL)
        ):
            return
        self._kill_proc_locked()
        env = tool_connectors._build_probe_env()
        self._resp_queue = queue.Queue()
        proc = subprocess.Popen(
            argv,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            errors="replace",
            bufsize=1,
            env=env,
            start_new_session=True,
        )
        self._proc = proc
        self._cmd_sig = sig
        self._cdp_port = cdp_port
        self._req_id = 0
        self._last_used = now

        q_ref = self._resp_queue

        def _drain_stdout() -> None:
            assert proc.stdout is not None
            try:
                for line in proc.stdout:
                    s = line.strip()
                    if not s:
                        continue
                    try:
                        obj = json.loads(s)
                        if isinstance(obj, dict):
                            q_ref.put(obj)
                    except json.JSONDecodeError:
                        continue
            except Exception:
                pass
            finally:
                q_ref.put(None)

        self._reader_thread = threading.Thread(target=_drain_stdout, daemon=True, name="ChromeDevToolsBridgeReader")
        self._reader_thread.start()

        # Perform MCP initialize handshake
        init_res = self._rpc_locked(
            "initialize",
            {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "software-factory-tool-broker", "version": "1.0.0"},
            },
            timeout=10.0,
        )
        if "error" in init_res:
            self._kill_proc_locked()
            raise RuntimeError(f"chrome-devtools-mcp initialize failed: {init_res['error']}")
        assert self._proc is not None and self._proc.stdin is not None
        self._proc.stdin.write(json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}}) + "\n")
        self._proc.stdin.flush()

    def _rpc_locked(self, method: str, params: dict[str, Any], *, timeout: float = 35.0) -> dict[str, Any]:
        if self._proc is None or self._proc.poll() is not None or self._proc.stdin is None:
            raise RuntimeError("chrome-devtools-mcp process is not running.")
        self._req_id += 1
        req_id = self._req_id
        payload = json.dumps({"jsonrpc": "2.0", "id": req_id, "method": method, "params": params}, ensure_ascii=False) + "\n"
        try:
            self._proc.stdin.write(payload)
            self._proc.stdin.flush()
        except OSError as exc:
            self._kill_proc_locked()
            raise RuntimeError(f"chrome-devtools-mcp write failed: {exc}") from exc

        deadline = time.monotonic() + timeout
        while True:
            rem = deadline - time.monotonic()
            if rem <= 0:
                self._kill_proc_locked()
                raise TimeoutError(f"chrome-devtools-mcp `{method}` timed out after {int(timeout)}s.")
            try:
                msg = self._resp_queue.get(timeout=min(rem, 1.0))
            except queue.Empty:
                if self._proc is None or self._proc.poll() is not None:
                    self._kill_proc_locked()
                    raise RuntimeError("chrome-devtools-mcp exited unexpectedly.")
                continue
            if msg is None:
                self._kill_proc_locked()
                raise RuntimeError("chrome-devtools-mcp closed stdout.")
            if msg.get("id") == req_id:
                self._last_used = time.monotonic()
                return msg

    def list_tools(self, cfg: dict[str, Any]) -> list[dict[str, Any]]:
        global _CHROME_SPECS_CACHE
        now = time.monotonic()
        with _CHROME_SPECS_LOCK:
            ts, cached = _CHROME_SPECS_CACHE
            if cached and (now - ts) < _CHROME_SPECS_TTL:
                return list(cached)
        with self._lock:
            try:
                self._ensure_started_locked(cfg)
                resp = self._rpc_locked("tools/list", {}, timeout=12.0)
            except Exception:
                return []
        raw_tools = ((resp.get("result") or {}).get("tools")) if isinstance(resp, dict) else None
        if not isinstance(raw_tools, list):
            return []
        out: list[dict[str, Any]] = []
        for t in raw_tools:
            if not isinstance(t, dict):
                continue
            orig_name = str(t.get("name") or "").strip()
            if not orig_name or orig_name not in _CHROME_BRIDGE_ALLOWED_TOOLS:
                continue
            if not re.fullmatch(r"[A-Za-z0-9_-]+", orig_name):
                continue
            out.append({
                "name": f"chrome_{orig_name}",
                "description": f"[Chrome shared] {str(t.get('description') or orig_name).strip()}",
                "inputSchema": t.get("inputSchema") if isinstance(t.get("inputSchema"), dict) else {"type": "object", "properties": {}},
            })
        with _CHROME_SPECS_LOCK:
            _CHROME_SPECS_CACHE = (time.monotonic(), out)
        return list(out)

    def _ensure_cdp_running(self, port: int) -> bool:
        """Ensure Chrome CDP is listening on `port`. Returns True if Chrome was newly started."""
        import chrome_profiles  # noqa: PLC0415
        _shared_chrome_meta()
        state = chrome_profiles.get_profile_cdp_state(tool_connectors.SF_ROOT, "shared")
        owner = state.get("owner_classification")
        if owner == "managed_port_mismatch":
            raise PermissionError(
                f"Chrome 'shared' đang chạy lệch cổng CDP :{state.get('live_debug_port')} "
                f"(chuẩn factory.yaml là :{port}, PID {state.get('listener_pid')}). "
                "Không tự gắn nhầm cổng — chờ tác vụ hiện tại kết thúc hoặc kiểm tra bằng `sf chrome status`."
            )
        if owner == "foreign_listener":
            raise PermissionError(
                f"Cổng CDP :{port} đang bị tiến trình lạ chiếm dụng. Kiểm tra bằng `sf chrome doctor`."
            )
        if owner == "unverified_launch":
            issues = ", ".join(state.get("launch_issues") or []) or "invalid_flags"
            raise PermissionError(f"Chrome 'shared' đang chạy sai cờ khởi chạy ({issues}).")
        if owner == "multiple_processes":
            raise PermissionError("Phát hiện nhiều tiến trình Chrome 'shared' chạy cùng lúc. Từ chối kết nối.")
        # open_profile verifies process ownership of the CDP listener and launch flags.
        result = chrome_profiles.open_profile(
            tool_connectors.SF_ROOT, "shared", url="about:blank",
            wait_ready=True, new_window_if_running=False, require_configured_port=True,
        )
        if not result.get("ok") or result.get("debug_port") != port:
            raise PermissionError("Không xác minh được CDP của Chrome shared.")
        return not result.get("already_running")

    @staticmethod
    def _context_pages(result: dict[str, Any], context: str) -> list[dict[str, Any]]:
        pages = (result.get("structuredContent") or {}).get("pages")
        if not isinstance(pages, list) or result.get("isError"):
            raise PermissionError("Không xác minh được tab của phiên Chrome.")
        return [{"id": page["id"], "url": page.get("url", ""), "selected": bool(page.get("selected"))}
                for page in pages if isinstance(page, dict) and type(page.get("id")) is int
                and page.get("isolatedContext") == context]

    def _list_context_pages_locked(self, context: str) -> list[dict[str, Any]]:
        response = self._rpc_locked("tools/call", {"name": "list_pages", "arguments": {}}, timeout=5)
        return self._context_pages(response.get("result") or {}, context)

    def release_context(self, context: str) -> None:
        with self._lock:
            if context not in self._active_contexts:
                return
            self._active_contexts.discard(context)
            if self._proc is None:
                return
            try:
                for page in self._list_context_pages_locked(context):
                    self._rpc_locked("tools/call", {"name": "close_page", "arguments": {"pageId": page["id"]}}, timeout=3)
            except Exception:
                pass  # Revocation must succeed even if the browser was already closed.

    def call_tool(self, cfg: dict[str, Any], prefixed_name: str, raw_args: dict[str, Any], *,
                  context: str = "", revoked: threading.Event | None = None, timeout: float = 40.0) -> dict[str, Any]:
        orig_name = prefixed_name[len("chrome_"):] if prefixed_name.startswith("chrome_") else prefixed_name
        if not orig_name or orig_name not in _CHROME_BRIDGE_ALLOWED_TOOLS:
            return {"ok": False, "error": f"Tool Chrome `{prefixed_name}` bị chặn theo chính sách bảo mật (không cho đọc/ghi tệp ngoài sandbox)."}
        if not re.fullmatch(r"[A-Za-z0-9_-]+", orig_name):
            return {"ok": False, "error": f"Tên tool Chrome không hợp lệ: `{prefixed_name}`."}

        if not context or (revoked is not None and revoked.is_set()):
            return {"ok": False, "error": "Thiếu phiên Chrome hoặc quyền đã hết hạn."}
        clean_args = dict(raw_args or {})
        if orig_name == "new_page":
            clean_args["isolatedContext"] = context
        elif orig_name != "list_pages" and type(clean_args.get("pageId")) is not int:
            return {"ok": False, "error": "Cần pageId từ chrome_new_page trong phiên này."}
        if "url" in clean_args:
            try:
                parsed = urllib.parse.urlsplit(str(clean_args["url"]))
                port = parsed.port
            except ValueError:
                return {"ok": False, "error": "URL Chrome không hợp lệ."}
            if port in MCP_BROKER_PORTS or port in (3456, 3457, 3458, 20128) or port in range(9220, 9240):
                return {"ok": False, "error": "Không cho điều hướng đến cổng quản trị."}
            if clean_args["url"] != "about:blank" and (
                parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username is not None
            ):
                return {"ok": False, "error": "URL Chrome chỉ hỗ trợ HTTP(S) hoặc about:blank."}
        if "initScript" in clean_args or "script" in clean_args:
            return {"ok": False, "error": "Không cho chạy script tùy ý qua Chrome bridge."}
        saved_artifacts: list[str] = []
        if "filePath" in clean_args and clean_args["filePath"]:
            ext = ".json" if "trace" in orig_name else (".txt" if "snapshot" in orig_name else ".png")
            safe_dest = _sanitize_chrome_artifact_path(str(clean_args["filePath"]), default_ext=ext)
            clean_args["filePath"] = str(safe_dest)
            saved_artifacts.append(str(safe_dest))

        _, cdp_port = _resolve_chrome_devtools_mcp_cmd(cfg)
        try:
            freshly_opened = self._ensure_cdp_running(cdp_port)
        except Exception as exc:
            return {"ok": False, "error": f"Không thể khởi chạy Chrome shared (:{cdp_port}): {exc}"}

        with self._lock:
            if revoked is not None and revoked.is_set():
                return {"ok": False, "error": "Quyền Chrome đã hết hạn."}
            if freshly_opened:
                self._kill_proc_locked()
            try:
                self._ensure_started_locked(cfg)
                if orig_name == "new_page":
                    self._active_contexts.add(context)
                elif orig_name != "list_pages":
                    if not any(p["id"] == clean_args["pageId"] for p in self._list_context_pages_locked(context)):
                        raise PermissionError("Tab không thuộc phiên này. Hãy dùng chrome_new_page.")
                resp = self._rpc_locked("tools/call", {"name": orig_name, "arguments": clean_args}, timeout=timeout)
                result = resp.get("result") or {}
                if "pages" in (result.get("structuredContent") or {}) or (
                    orig_name in {"list_pages", "new_page", "select_page", "close_page"} and not result.get("isError")
                ):
                    # The upstream text also contains URLs and titles from all other sessions.
                    pages = self._context_pages(result, context)
                    return {"ok": True, "tool": orig_name, "output": json.dumps({"pages": pages}, ensure_ascii=False)}

            except Exception as exc:
                return {"ok": False, "error": f"Chrome DevTools call `{orig_name}` failed: {exc}"}

        if "error" in resp:
            err_obj = resp["error"]
            msg = err_obj.get("message") if isinstance(err_obj, dict) else str(err_obj)
            if any(tok in str(msg).lower() for tok in ("econnrefused", "target closed", "session closed", "disconnected")):
                self.close()
            return {"ok": False, "tool": orig_name, "error": str(msg)}

        result = resp.get("result") if isinstance(resp.get("result"), dict) else {}
        is_err = bool(result.get("isError"))
        blocks = result.get("content") if isinstance(result.get("content"), list) else []
        texts: list[str] = []
        for blk in blocks:
            if not isinstance(blk, dict):
                continue
            btype = str(blk.get("type") or "")
            if btype == "text":
                txt = str(blk.get("text") or "")
                if txt:
                    texts.append(txt)
            elif btype == "image":
                mime = str(blk.get("mimeType") or "image/png")
                b64 = str(blk.get("data") or "")
                ext = ".jpg" if "jpeg" in mime or "jpg" in mime else (".webp" if "webp" in mime else ".png")
                if b64:
                    try:
                        raw_img = base64.b64decode(b64)
                        dest = _sanitize_chrome_artifact_path(f"{orig_name}{ext}", default_ext=ext)
                        dest.write_bytes(raw_img)
                        try:
                            os.chmod(dest, 0o600)
                        except OSError:
                            pass
                        saved_artifacts.append(str(dest))
                        texts.append(f"[Saved {mime} ({len(raw_img)} bytes) to {dest}]")
                    except Exception:
                        texts.append(f"[Image {mime}, {len(b64)} base64 chars]")
        out: dict[str, Any] = {
            "ok": not is_err,
            "tool": orig_name,
            "output": "\n".join(texts).strip(),
        }
        if saved_artifacts:
            out["saved_artifacts"] = saved_artifacts
        return out


def _load_telegram_specs() -> list[dict[str, Any]]:
    global _TG_SPECS_CACHE
    now = time.monotonic()
    with _TG_SPECS_LOCK:
        ts, cached = _TG_SPECS_CACHE
        if cached and (now - ts) < _TG_SPECS_TTL:
            return list(cached)
    script = tool_connectors.TG_MCP_SCRIPT
    if not script.is_file():
        return []
    py_bin = tool_connectors._resolve_pyrogram_python()
    env = dict(os.environ)
    env["SF_ROOT"] = str(tool_connectors.SF_ROOT)
    env["SF_TOOL_CONNECTORS_CONFIG"] = str(tool_connectors.CONFIG_PATH)
    try:
        proc = subprocess.run(
            [py_bin, str(script)],
            input=json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}) + "\n",
            capture_output=True,
            text=True,
            timeout=6.0,
            env=env,
        )
        for ln in proc.stdout.splitlines():
            ln = ln.strip()
            if not ln:
                continue
            obj = json.loads(ln)
            tools = ((obj.get("result") or {}).get("tools")) if isinstance(obj, dict) else None
            if isinstance(tools, list):
                clean = [t for t in tools if isinstance(t, dict) and str(t.get("name") or "").startswith("tg_")]
                with _TG_SPECS_LOCK:
                    _TG_SPECS_CACHE = (time.monotonic(), clean)
                return list(clean)
    except Exception:
        pass
    return []


def _call_telegram_tool(tname: str, targs: dict[str, Any], *, timeout: float = 25.0) -> dict[str, Any]:
    script = tool_connectors.TG_MCP_SCRIPT
    if not script.is_file():
        return {"ok": False, "error": "telegram_mtproto_mcp.py not found."}
    py_bin = tool_connectors._resolve_pyrogram_python()
    env = dict(os.environ)
    env["SF_ROOT"] = str(tool_connectors.SF_ROOT)
    env["SF_TOOL_CONNECTORS_CONFIG"] = str(tool_connectors.CONFIG_PATH)
    req_line = json.dumps({
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": tname, "arguments": targs},
    }, ensure_ascii=False) + "\n"
    try:
        proc = subprocess.run(
            [py_bin, str(script)],
            input=req_line,
            capture_output=True,
            text=True,
            timeout=timeout,
            env=env,
        )
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": f"Telegram tool `{tname}` timed out after {int(timeout)}s."}
    for ln in proc.stdout.splitlines():
        ln = ln.strip()
        if not ln:
            continue
        try:
            obj = json.loads(ln)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict) and "result" in obj:
            res = obj["result"]
            is_err = bool(res.get("isError"))
            content = res.get("content") or []
            txt = str(content[0].get("text") or "") if content and isinstance(content[0], dict) else ""
            try:
                parsed = json.loads(txt)
                if isinstance(parsed, dict):
                    return parsed
            except Exception:
                pass
            return {"ok": not is_err, "output": txt}
    err_tail = (proc.stderr or "").strip()[:400]
    return {"ok": False, "error": f"Telegram MCP call failed (rc={proc.returncode}): {err_tail}"}


def _tool_broker_status(caller: dict[str, Any], broker: "LocalMcpBroker") -> dict[str, Any]:
    with tool_connectors._LOCK:
        cfg = tool_connectors._load_config()
    path_str = tool_connectors._build_search_path()
    wd_rclone_cfg = tool_connectors.WD_BLACK_SYSTEM / "Environments/rclone/rclone.conf"
    home_rclone_cfg = tool_connectors.HOME_DIR / ".config/rclone/rclone.conf"
    rclone_cfg = str(wd_rclone_cfg) if wd_rclone_cfg.is_file() else (str(home_rclone_cfg) if home_rclone_cfg.is_file() else "")
    rclone_bin = shutil.which("rclone", path=path_str) or ""
    wrangler_bin = shutil.which("wrangler", path=path_str) or ""
    cf_bin = shutil.which("cf", path=path_str) or ""
    gh_bin = shutil.which("gh", path=path_str) or ""

    gm_ccfg = (cfg.get("connectors") or {}).get("gmail_mcp") or {}
    cid, csec = tool_connectors._resolve_gmail_oauth_client(cfg)
    gm_profiles = [p for p in (gm_ccfg.get("profiles") or []) if isinstance(p, dict)]
    local_google_accts = []
    google_visible = any(_connector_enabled_for_caller(cfg, cid, caller)
                         for cid in ("gmail_mcp", "google_workspace", "google_drive"))
    for p in gm_profiles if google_visible else []:
        pe = p.get("env_overrides") if isinstance(p.get("env_overrides"), dict) else {}
        has_rt = bool(str(pe.get("GMAIL_REFRESH_TOKEN") or "").strip() not in ("", tool_connectors.MASK_SENTINEL))
        if has_rt:
            local_google_accts.append({
                "email": str(p.get("identity") or pe.get("GMAIL_EMAIL") or ""),
                "allow_send": gmail_mcp._truthy(pe.get("GMAIL_ALLOW_SEND")),
                "allow_workspace_write": gmail_mcp._truthy(pe.get("GOOGLE_ALLOW_WORKSPACE_WRITE")),
                "capabilities": google_workspace_mcp.summarize_workspace_scopes(str(pe.get("GMAIL_SCOPES") or "")),
            })

    cf_ccfg = (cfg.get("connectors") or {}).get("cloudflare") or {}
    cf_env = cf_ccfg.get("env_overrides") if isinstance(cf_ccfg.get("env_overrides"), dict) else {}
    cf_has_tok = bool(str(cf_env.get("CLOUDFLARE_API_TOKEN") or "").strip() not in ("", tool_connectors.MASK_SENTINEL))
    cf_scope = str(cf_ccfg.get("scope") or "global")
    cf_projects = list(cf_ccfg.get("projects") or [])
    caller_cf_env = tool_connectors.get_enabled_tool_env(
        adapter_id=str(caller.get("adapter_id") or ""),
        project_slug=str(caller.get("project_slug") or ""),
    )

    supa_ccfg = (cfg.get("connectors") or {}).get("supabase") or {}

    return {
        "ok": True,
        "broker": {"url": broker.url, "port": broker.port},
        "caller": {
            "adapter_id": caller.get("adapter_id") or "",
            "project_slug": caller.get("project_slug") or "",
            "readonly": bool(caller.get("readonly", True)),
        },
        "google": {
            "oauth_app_configured": bool(cid and csec),
            "gmail_enabled": _connector_enabled_for_caller(cfg, "gmail_mcp", caller),
            "workspace_enabled": _connector_enabled_for_caller(cfg, "google_workspace", caller),
            "local_oauth_accounts": local_google_accts,
        },
        "google_drive_rclone": {
            "rclone_installed": bool(rclone_bin),
            "rclone_path": rclone_bin,
            "rclone_config_present": bool(rclone_cfg),
            "rclone_config_on_wd_black": bool(wd_rclone_cfg.is_file()),
        },
        "cloudflare": {
            "wrangler_installed": bool(wrangler_bin),
            "wrangler_path": wrangler_bin,
            "cf_installed": bool(cf_bin),
            "api_token_configured": cf_has_tok,
            "scope": cf_scope,
            "projects": cf_projects if _connector_enabled_for_caller(cfg, "cloudflare", caller) else [],
            "token_active_for_this_run": bool(caller_cf_env.get("CLOUDFLARE_API_TOKEN")),
            "wrangler_oauth_file_present": any(
                (tool_connectors.HOME_DIR / rel).is_file()
                for rel in (
                    "Library/Preferences/.wrangler/config/default.toml",
                    ".wrangler/config/default.toml",
                    ".config/.wrangler/config/default.toml",
                )
            ),
        },
        "telegram": {
            "mtproto_enabled": _connector_enabled_for_caller(cfg, "telegram_mtproto", caller),
            "bot_enabled": _connector_enabled_for_caller(cfg, "telegram_bot", caller),
        },
        "docker": {
            "connector_enabled": _connector_enabled_for_caller(cfg, "docker", caller),
            "docker_installed": bool(shutil.which("docker", path=path_str)),
        },
        "chrome": {
            "connector_enabled": _connector_enabled_for_caller(cfg, "chrome_devtools_mcp", caller),
            "devtools_mcp_ready": bool(_resolve_chrome_devtools_mcp_cmd(cfg)[0]),
        },
        "github": {"gh_installed": bool(gh_bin)},
        "supabase_anti_list": {"enabled_in_factory": bool(supa_ccfg.get("enabled", False))},
    }


def _tool_cloudflare_whoami(caller: dict[str, Any]) -> dict[str, Any]:
    aid = str(caller.get("adapter_id") or "").strip()
    slug = str(caller.get("project_slug") or "").strip()
    scoped_env = tool_connectors.get_enabled_tool_env(adapter_id=aid, project_slug=slug)
    tok = str(scoped_env.get("CLOUDFLARE_API_TOKEN") or scoped_env.get("CF_API_TOKEN") or "").strip()
    if not tok:
        with tool_connectors._LOCK:
            cfg = tool_connectors._load_config()
        cf_ccfg = (cfg.get("connectors") or {}).get("cloudflare") or {}
        cf_has_token_cfg = bool(
            str(((cf_ccfg.get("env_overrides") or {}).get("CLOUDFLARE_API_TOKEN")) or "").strip()
            not in ("", tool_connectors.MASK_SENTINEL)
        )
        if not cf_has_token_cfg and _connector_enabled_for_caller(cfg, "cloudflare", caller):
            wrangler_bin = shutil.which("wrangler", path=tool_connectors._build_search_path()) or ""
            if wrangler_bin:
                w_env = {**tool_connectors._build_probe_env(), "WRANGLER_HIDE_BANNER": "true"}
                rc_w, out_w, err_w = tool_connectors._run_quick_cmd([wrangler_bin, "whoami"], env=w_env, timeout=8.0)
                combined = (out_w or "") + "\n" + (err_w or "")
                if rc_w == 0 and "not authenticated" not in combined.lower():
                    email_line = next((ln.strip().lstrip("👋").strip() for ln in combined.splitlines() if "You are logged in" in ln), "")
                    acct_line = next((ln.strip() for ln in combined.splitlines() if "|" not in ln and "│" in ln and "Account ID" not in ln), "")
                    return {
                        "ok": True,
                        "auth_mode": "wrangler_oauth",
                        "summary": email_line or "Wrangler OAuth authenticated",
                        "account_row": acct_line,
                        "scoped_project": slug,
                        "scoped_adapter": aid,
                    }
        return {
            "ok": False,
            "error": (
                f"Không có Cloudflare auth được cấp cho adapter=`{aid or '*'}` project=`{slug or '*'}`. "
                "Kiểm tra thẻ Cloudflare trên Dashboard: cần `wrangler login` hoặc lưu Scoped `CLOUDFLARE_API_TOKEN` với `scope=projects` và `bound_adapters`."
            ),
        }
    req = urllib.request.Request(
        "https://api.cloudflare.com/client/v4/user/tokens/verify",
        headers={
            "Authorization": f"Bearer {tok}",
            "Accept": "application/json",
            "User-Agent": "SoftwareFactory-MCP-Broker/1.0",
        },
        method="GET",
    )
    try:
        with _DIRECT_OPENER.open(req, timeout=15.0) as resp:
            payload = json.loads(resp.read(65_536).decode("utf-8", errors="replace"))
    except urllib.error.HTTPError as exc:
        raw = exc.read(4096).decode("utf-8", errors="replace") if exc.fp else str(exc)
        return {"ok": False, "error": f"Cloudflare verify HTTP {exc.code}: {gmail_mcp._redact_secret(raw[:300], [tok])}"}
    except Exception as exc:
        return {"ok": False, "error": f"Cloudflare verify failed: {gmail_mcp._redact_secret(str(exc)[:300], [tok])}"}

    res = payload.get("result") if isinstance(payload, dict) else {}
    return {
        "ok": bool(payload.get("success")) if isinstance(payload, dict) else False,
        "token_status": str((res or {}).get("status") or ""),
        "token_id": str((res or {}).get("id") or ""),
        "account_id": str(scoped_env.get("CLOUDFLARE_ACCOUNT_ID") or ""),
        "scoped_project": slug,
        "scoped_adapter": aid,
    }


def _redact_payload(obj: Any, extra_secrets: list[str]) -> str:
    text = json.dumps(obj, ensure_ascii=False, indent=2)
    out = gmail_mcp._redact_secret(text, extra_secrets)
    import re as _re  # noqa: PLC0415
    return _re.sub(r"\bsfmb_[A-Za-z0-9_\-]{16,}\b", "[REDACTED]", out)


class LocalMcpBroker:
    """Thread-safe loopback-only MCP JSON-RPC 2.0 broker with ephemeral per-run bearer tokens."""

    def __init__(self, port: int = MCP_BROKER_DEFAULT_PORT) -> None:
        if type(port) is not int or port not in MCP_BROKER_PORTS:
            raise ValueError(f"MCP broker port must be an int in {MCP_BROKER_PORTS.start}..{MCP_BROKER_PORTS.stop - 1}")
        self.port = port
        self.url = f"http://127.0.0.1:{port}/mcp"
        self._allowed_hosts = frozenset({
            f"127.0.0.1:{port}",
            f"localhost:{port}",
            f"[::1]:{port}",
        })
        self._lock = threading.Lock()
        self._tokens: dict[str, dict[str, Any]] = {}
        self._httpd: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self._chrome_bridge = _ChromeDevToolsBridge()

    def _prune_tokens(self, now: float, *, all_tokens: bool = False) -> None:
        with self._lock:
            keys = [k for k, v in self._tokens.items() if all_tokens or v["expires_at"] <= now]
            expired = [self._tokens.pop(k) for k in keys]
            for meta in expired:
                meta["revoked"].set()
        # Never hold the broker token lock while waiting for a browser response.
        for meta in expired:
            self._chrome_bridge.release_context(meta["chrome_context"])

    def issue_token(
        self,
        *,
        adapter_id: str = "",
        project_slug: str = "",
        readonly: bool = True,
        execution_mode: str = "auto",
        ttl_seconds: float = 3600.0,
    ) -> str:
        raw = "sfmb_" + secrets.token_urlsafe(32)
        digest = _hash_token(raw)
        now = time.time()
        ttl = max(10.0, min(86_400.0, float(ttl_seconds)))
        self._prune_tokens(now)
        with self._lock:
            self._tokens[digest] = {
                "adapter_id": str(adapter_id or "").strip(),
                "project_slug": str(project_slug or "").strip(),
                "readonly": readonly is not False or execution_mode not in ("auto", "turbo"),
                "execution_mode": execution_mode,
                "chrome_context": "sf-" + secrets.token_hex(16),
                "revoked": threading.Event(),
                "created_at": now,
                "expires_at": now + ttl,
            }
        return raw

    def revoke_token(self, raw_token: str) -> None:
        if not raw_token:
            return
        digest = _hash_token(raw_token)
        with self._lock:
            meta = self._tokens.pop(digest, None)
            if meta:
                meta["revoked"].set()
        if meta:
            self._chrome_bridge.release_context(meta["chrome_context"])

    def verify_token(self, raw_token: str) -> dict[str, Any] | None:
        if not raw_token:
            return None
        cand = _hash_token(raw_token)
        now = time.time()
        self._prune_tokens(now)
        with self._lock:
            for stored_digest, meta in self._tokens.items():
                if hmac.compare_digest(stored_digest, cand):
                    return dict(meta)
        return None

    def active_token_count(self) -> int:
        self._prune_tokens(time.time())
        with self._lock:
            return len(self._tokens)

    def list_tools_for_caller(self, caller: dict[str, Any]) -> list[dict[str, Any]]:
        with tool_connectors._LOCK:
            cfg = tool_connectors._load_config()
        readonly = bool(caller.get("readonly", True))
        specs: list[dict[str, Any]] = list(_BUILTIN_SPECS)
        if _connector_enabled_for_caller(cfg, "docker", caller):
            specs.append(DOCKER_TOOLS_SPEC[0])
            if not readonly:
                try:
                    policy = _lookup_project_docker_policy_raw(caller.get("project_slug", ""))
                    if _get_docker_manager().effective_project_policy(policy).get("access") == "agent_allowed":
                        specs.extend(DOCKER_TOOLS_SPEC[1:])
                except Exception:
                    pass  # Keep status available to diagnose a missing policy.
        if _connector_enabled_for_caller(cfg, "chrome_devtools_mcp", caller):
            specs.extend(CHROME_LIFECYCLE_TOOLS_SPEC)
            if not readonly:
                specs.extend(self._chrome_bridge.list_tools(cfg))
        if _connector_enabled_for_caller(cfg, "gmail_mcp", caller):
            specs.extend(gmail_mcp.TOOLS_SPEC)
        specs.extend(t for t in google_workspace_mcp.TOOLS_SPEC if _workspace_tool_allowed(cfg, caller, t["name"]))
        if _connector_enabled_for_caller(cfg, "telegram_mtproto", caller):
            specs.extend(_load_telegram_specs())
        return [spec for spec in specs if _mode_allows_tool(caller, spec["name"])]

    def handle_jsonrpc(self, req: dict[str, Any], caller: dict[str, Any], *, raw_token: str = "") -> dict[str, Any] | None:
        req_id = req.get("id")
        method = str(req.get("method") or "")
        params = req.get("params") if isinstance(req.get("params"), dict) else {}

        if req_id is None or method.startswith("notifications/"):
            return None
        if method == "initialize":
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": str(params.get("protocolVersion") or "2024-11-05"),
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "software-factory-tool-broker", "version": "1.0.0"},
                },
            }
        if method == "ping":
            return {"jsonrpc": "2.0", "id": req_id, "result": {}}
        if method == "tools/list":
            return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": self.list_tools_for_caller(caller)}}
        if method == "tools/call":
            if caller.get("revoked") is not None and (
                caller["revoked"].is_set() or time.time() >= caller["expires_at"]
            ):
                return {"jsonrpc": "2.0", "id": req_id, "result": {
                    "content": [{"type": "text", "text": "Quyền phiên đã hết hạn."}], "isError": True,
                }}
            tname = str(params.get("name") or "").strip()
            targs = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
            extra_secrets = [raw_token] if raw_token else []
            if not _mode_allows_tool(caller, tname):
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": json.dumps({"ok": False, "error": f"Tool `{tname}` bị chặn theo quyền của phiên hiện tại."}, ensure_ascii=False)}],
                        "isError": True,
                    },
                }
            with tool_connectors._LOCK:
                cfg = tool_connectors._load_config()
            try:
                if tname == "sf_resource_run":
                    from .resource_supply import local_service, run
                    with local_service() as ri:
                        res = run(ri,targs.get("operation"),targs.get("data"),caller.get("project_slug") or "")
                elif tname == "sf_broker_status":
                    res = _tool_broker_status(caller, self)
                elif tname == "sf_cloudflare_whoami":
                    res = _tool_cloudflare_whoami(caller)
                elif tname in ("sf_docker_status", "sf_docker_start", "sf_docker_stop"):
                    if not _connector_enabled_for_caller(cfg, "docker", caller):
                        raise PermissionError("Connector `docker` đang tắt hoặc không áp dụng cho phiên này.")
                    if tname == "sf_docker_status":
                        res = _tool_docker_status(caller, targs)
                    elif tname == "sf_docker_start":
                        res = _tool_docker_start(caller, targs)
                    else:
                        res = _tool_docker_stop(caller, targs)
                elif tname in ("sf_chrome_status", "sf_chrome_open"):
                    if not _connector_enabled_for_caller(cfg, "chrome_devtools_mcp", caller):
                        raise PermissionError("Connector `chrome_devtools_mcp` đang tắt hoặc không áp dụng cho phiên này.")
                    if tname == "sf_chrome_status":
                        res = _tool_chrome_status(targs)
                    else:
                        res = _tool_chrome_open(targs)
                elif tname.startswith("chrome_"):
                    if not _connector_enabled_for_caller(cfg, "chrome_devtools_mcp", caller):
                        raise PermissionError("Connector `chrome_devtools_mcp` đang tắt hoặc không áp dụng cho phiên này.")
                    res = self._chrome_bridge.call_tool(
                        cfg, tname, targs, context=caller.get("chrome_context", ""), revoked=caller.get("revoked"),
                    )
                elif tname in gmail_mcp.TOOL_HANDLERS:
                    if not _connector_enabled_for_caller(cfg, "gmail_mcp", caller):
                        raise PermissionError("Connector `gmail_mcp` đang tắt hoặc không áp dụng cho phiên này.")
                    res = gmail_mcp.TOOL_HANDLERS[tname](targs)
                elif tname in google_workspace_mcp.TOOL_HANDLERS:
                    if not _workspace_tool_allowed(cfg, caller, tname):
                        raise PermissionError("Connector `google_workspace` đang tắt hoặc không áp dụng cho phiên này.")
                    res = google_workspace_mcp.TOOL_HANDLERS[tname](targs)
                elif tname.startswith("tg_"):
                    if not _connector_enabled_for_caller(cfg, "telegram_mtproto", caller):
                        raise PermissionError("Connector `telegram_mtproto` đang tắt hoặc không áp dụng cho phiên này.")
                    res = _call_telegram_tool(tname, targs)
                else:
                    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": f"Unknown tool: {tname}"}}
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": _redact_payload(res, extra_secrets)}],
                        "isError": not bool(res.get("ok", True)) if isinstance(res, dict) else False,
                    },
                }
            except Exception as exc:
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": _redact_payload({"ok": False, "error": str(exc)}, extra_secrets)}],
                        "isError": True,
                    },
                }
        return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": f"Method not found: {method}"}}

    def start(self) -> None:
        broker = self

        class _Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def _send_json(self, status: int, payload: dict[str, Any], *, extra_headers: dict[str, str] | None = None) -> None:
                body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Content-Type-Options", "nosniff")
                if extra_headers:
                    for k, v in extra_headers.items():
                        self.send_header(k, v)
                self.end_headers()
                try:
                    self.wfile.write(body)
                except (BrokenPipeError, ConnectionResetError, OSError):
                    pass

            def _check_origin_and_host(self) -> bool:
                peer = self.client_address[0] if self.client_address else ""
                if peer not in ("127.0.0.1", "::1"):
                    self._send_json(403, {"ok": False, "error": "Loopback clients only"})
                    return False
                host = (self.headers.get("Host") or "").strip().lower()
                if host not in broker._allowed_hosts:
                    self._send_json(421, {"ok": False, "error": "Invalid Host header"})
                    return False
                if self.headers.get("Origin") is not None:
                    self._send_json(403, {"ok": False, "error": "Cross-origin browser requests are forbidden"})
                    return False
                return True

            def _authenticate(self) -> tuple[dict[str, Any] | None, str]:
                auth = (self.headers.get("Authorization") or "").strip()
                if not auth.lower().startswith("bearer "):
                    self._send_json(401, {"ok": False, "error": "Bearer token required"})
                    return None, ""
                raw_tok = auth[7:].strip()
                caller = broker.verify_token(raw_tok)
                if caller is None:
                    self._send_json(401, {"ok": False, "error": "Invalid or expired broker token"})
                    return None, ""
                return caller, raw_tok

            def do_GET(self) -> None:
                if not self._check_origin_and_host():
                    return
                if self.path == "/health":
                    self._send_json(200, {
                        "ok": True,
                        "service": "software-factory-tool-broker",
                        "port": broker.port,
                        "active_tokens": broker.active_token_count(),
                    })
                    return
                if self.path == "/mcp":
                    self._send_json(405, {"ok": False, "error": "Use POST /mcp for JSON-RPC requests"})
                    return
                self._send_json(404, {"ok": False, "error": "Not found"})

            def do_DELETE(self) -> None:
                if not self._check_origin_and_host():
                    return
                if self.path == "/mcp":
                    caller, _ = self._authenticate()
                    if caller is None:
                        return
                    self._send_json(200, {"ok": True})
                    return
                self._send_json(404, {"ok": False, "error": "Not found"})

            def do_POST(self) -> None:
                if not self._check_origin_and_host():
                    return
                if self.path != "/mcp":
                    self._send_json(404, {"ok": False, "error": "Not found"})
                    return
                caller, raw_tok = self._authenticate()
                if caller is None:
                    return
                try:
                    length = int(self.headers.get("Content-Length") or "0")
                except ValueError:
                    self._send_json(400, {"ok": False, "error": "Invalid Content-Length"})
                    return
                if length < 0 or length > MAX_BODY_BYTES:
                    self._send_json(413, {"ok": False, "error": "Request body too large"})
                    return
                raw_body = self.rfile.read(length) if length > 0 else b""
                try:
                    req = json.loads(raw_body.decode("utf-8"))
                except Exception:
                    self._send_json(400, {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}})
                    return
                if not isinstance(req, dict):
                    self._send_json(400, {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid Request"}})
                    return
                resp = broker.handle_jsonrpc(req, caller, raw_token=raw_tok)
                if resp is None:
                    self.send_response(202)
                    self.send_header("Content-Length", "0")
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()
                    return
                extra: dict[str, str] = {}
                if req.get("method") == "initialize":
                    extra["Mcp-Session-Id"] = (self.headers.get("Mcp-Session-Id") or secrets.token_hex(16))[:64]
                self._send_json(200, resp, extra_headers=extra)

        class _ReusableHTTPServer(ThreadingHTTPServer):
            allow_reuse_address = True
            daemon_threads = True

        self._httpd = _ReusableHTTPServer(("127.0.0.1", self.port), _Handler)
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True, name="LocalMcpBroker")
        self._thread.start()

    def stop(self) -> None:
        self._prune_tokens(time.time(), all_tokens=True)
        try:
            self._chrome_bridge.close()
        except Exception:
            pass
        httpd = self._httpd
        self._httpd = None
        if httpd is not None:
            try:
                httpd.shutdown()
                httpd.server_close()
            except Exception:
                pass


_SINGLETON_LOCK = threading.Lock()
_RUNNING_BROKER: LocalMcpBroker | None = None


def start_broker(port: int | None = None) -> LocalMcpBroker:
    global _RUNNING_BROKER
    if port is None:
        try:
            port = int(os.environ.get("SF_MCP_BROKER_PORT") or MCP_BROKER_DEFAULT_PORT)
        except ValueError:
            port = MCP_BROKER_DEFAULT_PORT
    with _SINGLETON_LOCK:
        if _RUNNING_BROKER is not None:
            return _RUNNING_BROKER
        inst = LocalMcpBroker(port=port)
        inst.start()
        _RUNNING_BROKER = inst
        return inst


def stop_broker() -> None:
    global _RUNNING_BROKER
    with _SINGLETON_LOCK:
        inst = _RUNNING_BROKER
        _RUNNING_BROKER = None
    if inst is not None:
        inst.stop()


def get_running_broker() -> LocalMcpBroker | None:
    with _SINGLETON_LOCK:
        return _RUNNING_BROKER


def get_enabled_broker(adapter_id: str, project_slug: str) -> LocalMcpBroker | None:
    broker = get_running_broker()
    if broker is None:
        return None
    caller = {"adapter_id": adapter_id, "project_slug": project_slug}
    with tool_connectors._LOCK:
        cfg = tool_connectors._load_config()
    return broker if _connector_enabled_for_caller(cfg, "sf_tool_broker", caller) else None


def get_broker_status() -> dict[str, Any]:
    inst = get_running_broker()
    if inst is None:
        return {"running": False, "port": MCP_BROKER_DEFAULT_PORT, "url": f"http://127.0.0.1:{MCP_BROKER_DEFAULT_PORT}/mcp", "active_tokens": 0}
    return {
        "running": True,
        "port": inst.port,
        "url": inst.url,
        "active_tokens": inst.active_token_count(),
    }


def call_broker_http(url: str, token: str, method: str, params: dict[str, Any] | None = None, *, timeout: float = 40.0) -> tuple[bool, Any]:
    """Helper used by `http_agent_tools` to invoke the loopback MCP broker using a per-run token."""
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme != "http" or (parsed.hostname or "").lower() not in ("127.0.0.1", "localhost", "::1"):
        return False, "Broker URL must be loopback http://"
    body = json.dumps({
        "jsonrpc": "2.0",
        "id": 1,
        "method": method,
        "params": params or {},
    }, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        headers={
            "Content-Type": "application/json; charset=utf-8",
            "Accept": "application/json",
            "Authorization": f"Bearer {token}",
        },
        method="POST",
    )
    try:
        with _DIRECT_OPENER.open(req, timeout=timeout) as resp:
            data = json.loads(resp.read(8 * 1024 * 1024).decode("utf-8", errors="replace"))
    except urllib.error.HTTPError as exc:
        raw = exc.read(4096).decode("utf-8", errors="replace") if exc.fp else str(exc)
        return False, f"Broker HTTP {exc.code}: {gmail_mcp._redact_secret(raw[:300], [token])}"
    except Exception as exc:
        return False, f"Broker error: {gmail_mcp._redact_secret(str(exc)[:300], [token])}"
    if "error" in data:
        return False, str((data.get("error") or {}).get("message") or data["error"])
    return True, data.get("result")
