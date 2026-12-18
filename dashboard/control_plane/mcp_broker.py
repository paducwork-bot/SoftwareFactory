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

import hashlib
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import secrets
import shutil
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
for _p in (_DASHBOARD_DIR, _MCP_DIR):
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
        "description": "Report live readiness of SoftwareFactory's own credentials & CLIs (Google OAuth, Gmail/Workspace scopes, rclone, wrangler/Cloudflare, Telegram, GitHub) without exposing secrets.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "sf_cloudflare_whoami",
        "description": "Verify Cloudflare API token scoped strictly to the current SoftwareFactory adapter + project (read-only; never exposes raw token).",
        "inputSchema": {"type": "object", "properties": {}},
    },
]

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
    if not bool(ccfg.get("enabled", False)):
        return False
    aid = str(caller.get("adapter_id") or "").strip()
    bound = ccfg.get("bound_adapters")
    if isinstance(bound, list) and aid:
        if not bound or (aid not in bound):
            return False
    scope = str(ccfg.get("scope") or "global")
    if scope == "projects":
        projs = ccfg.get("projects") or []
        slug = str(caller.get("project_slug") or "").strip()
        if not projs or not slug or slug not in projs:
            return False
    return True


def _is_write_tool(name: str) -> bool:
    if name in ("sf_broker_status", "sf_cloudflare_whoami", "sf_resource_run"):
        return False
    if name in GMAIL_WRITE_TOOLS:
        return True
    if name in google_workspace_mcp.WRITE_TOOL_NAMES:
        return True
    if name.startswith("tg_"):
        return name not in TELEGRAM_READONLY_TOOLS
    if name.startswith("gmail_") or name.startswith("gws_"):
        return False
    return True  # fail closed on unknown tools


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
    for p in gm_profiles:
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
            "projects": cf_projects,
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

    def _prune_locked(self, now: float) -> None:
        expired = [k for k, v in self._tokens.items() if float(v.get("expires_at") or 0) <= now]
        for k in expired:
            self._tokens.pop(k, None)

    def issue_token(
        self,
        *,
        adapter_id: str = "",
        project_slug: str = "",
        readonly: bool = True,
        ttl_seconds: float = 3600.0,
    ) -> str:
        raw = "sfmb_" + secrets.token_urlsafe(32)
        digest = _hash_token(raw)
        now = time.time()
        ttl = max(10.0, min(86_400.0, float(ttl_seconds)))
        with self._lock:
            self._prune_locked(now)
            self._tokens[digest] = {
                "adapter_id": str(adapter_id or "").strip(),
                "project_slug": str(project_slug or "").strip(),
                "readonly": bool(readonly),
                "created_at": now,
                "expires_at": now + ttl,
            }
        return raw

    def revoke_token(self, raw_token: str) -> None:
        if not raw_token:
            return
        digest = _hash_token(raw_token)
        with self._lock:
            self._tokens.pop(digest, None)

    def verify_token(self, raw_token: str) -> dict[str, Any] | None:
        if not raw_token:
            return None
        cand = _hash_token(raw_token)
        now = time.time()
        with self._lock:
            self._prune_locked(now)
            for stored_digest, meta in self._tokens.items():
                if hmac.compare_digest(stored_digest, cand):
                    return dict(meta)
        return None

    def active_token_count(self) -> int:
        with self._lock:
            self._prune_locked(time.time())
            return len(self._tokens)

    def list_tools_for_caller(self, caller: dict[str, Any]) -> list[dict[str, Any]]:
        with tool_connectors._LOCK:
            cfg = tool_connectors._load_config()
        readonly = bool(caller.get("readonly", True))
        specs: list[dict[str, Any]] = list(_BUILTIN_SPECS)
        if _connector_enabled_for_caller(cfg, "gmail_mcp", caller):
            specs.extend(gmail_mcp.TOOLS_SPEC)
        if _connector_enabled_for_caller(cfg, "google_workspace", caller) or _connector_enabled_for_caller(cfg, "google_drive", caller):
            specs.extend(google_workspace_mcp.TOOLS_SPEC)
        if _connector_enabled_for_caller(cfg, "telegram_mtproto", caller):
            specs.extend(_load_telegram_specs())
        if readonly:
            specs = [t for t in specs if not _is_write_tool(str(t.get("name") or ""))]
        return specs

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
            tname = str(params.get("name") or "").strip()
            targs = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
            extra_secrets = [raw_token] if raw_token else []
            if bool(caller.get("readonly", True)) and _is_write_tool(tname):
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": json.dumps({"ok": False, "error": f"Tool `{tname}` bị chặn vì phiên này ở chế độ chỉ đọc (readonly)."}, ensure_ascii=False)}],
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
                elif tname in gmail_mcp.TOOL_HANDLERS:
                    if not _connector_enabled_for_caller(cfg, "gmail_mcp", caller):
                        raise PermissionError("Connector `gmail_mcp` đang tắt hoặc không áp dụng cho phiên này.")
                    res = gmail_mcp.TOOL_HANDLERS[tname](targs)
                elif tname in google_workspace_mcp.TOOL_HANDLERS:
                    if not (_connector_enabled_for_caller(cfg, "google_workspace", caller) or _connector_enabled_for_caller(cfg, "google_drive", caller)):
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
        httpd = self._httpd
        self._httpd = None
        if httpd is not None:
            try:
                httpd.shutdown()
                httpd.server_close()
            except Exception:
                pass
        with self._lock:
            self._tokens.clear()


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
