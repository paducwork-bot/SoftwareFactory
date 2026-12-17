#!/usr/bin/env python3
"""
Software Factory — Stdio-to-Loopback MCP Broker Bridge
======================================================
Minimal zero-dependency stdio JSON-RPC 2.0 proxy that forwards MCP requests
from sandboxed stdio MCP clients (Antigravity, Claude Code, Gemini CLI, Cursor)
to SoftwareFactory's unsandboxed loopback MCP broker (`http://127.0.0.1:3459/mcp`).

Security:
  - Reads ZERO secret files from disk (safe to run inside macOS Seatbelt where
    `dashboard/data` and `shared/credentials` are hard-denied).
  - Strictly enforces loopback HTTP target (`127.0.0.1`, `localhost`, `::1`) so
    `SF_MCP_BROKER_TOKEN` can never be sent to an external host.
  - Bypasses system/env HTTP proxies via `ProxyHandler({})`.
  - Redacts the bearer token from all error output.
"""

from __future__ import annotations

import json
import os
import signal
import sys
from typing import Any
import urllib.error
import urllib.parse
import urllib.request

DEFAULT_BROKER_URL = "http://127.0.0.1:3459/mcp"
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _resolve_loopback_url(raw: str) -> str:
    url = str(raw or "").strip() or DEFAULT_BROKER_URL
    parsed = urllib.parse.urlparse(url)
    host = (parsed.hostname or "").strip().lower()
    if parsed.scheme != "http" or host not in _LOOPBACK_HOSTS:
        raise ValueError("SF_MCP_BROKER_URL must be an http:// loopback URL (127.0.0.1, localhost, or ::1).")
    if parsed.username or parsed.password:
        raise ValueError("SF_MCP_BROKER_URL must not embed credentials.")
    return url


def _scrub(text: str, token: str) -> str:
    out = str(text or "")
    if token:
        out = out.replace(token, "[REDACTED]")
    return out


def _forward(req: dict[str, Any], *, url: str, token: str, timeout: float = 45.0) -> dict[str, Any] | None:
    req_id = req.get("id")
    method = str(req.get("method") or "")
    params = req.get("params") if isinstance(req.get("params"), dict) else {}

    if not token:
        if req_id is None or method.startswith("notifications/"):
            return None
        if method == "initialize":
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": str(params.get("protocolVersion") or "2024-11-05"),
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "software-factory-tool-broker-bridge", "version": "1.0.0"},
                },
            }
        if method == "ping":
            return {"jsonrpc": "2.0", "id": req_id, "result": {}}
        if method == "tools/list":
            return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": []}}
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "content": [{
                    "type": "text",
                    "text": json.dumps({
                        "ok": False,
                        "error": (
                            "SF_MCP_BROKER_TOKEN chưa được cấp trong phiên này. "
                            "Broker chỉ kích hoạt tự động khi agent được chạy qua SoftwareFactory Dashboard/Control Plane."
                        ),
                    }, ensure_ascii=False),
                }],
                "isError": True,
            },
        }

    payload = json.dumps(req, ensure_ascii=False).encode("utf-8")
    http_req = urllib.request.Request(
        url,
        data=payload,
        headers={
            "Content-Type": "application/json; charset=utf-8",
            "Accept": "application/json",
            "Authorization": f"Bearer {token}",
            "User-Agent": "SoftwareFactory-MCP-Bridge/1.0",
        },
        method="POST",
    )
    try:
        with _OPENER.open(http_req, timeout=timeout) as resp:
            if resp.status == 202 or req_id is None or method.startswith("notifications/"):
                return None
            raw = resp.read(8 * 1024 * 1024).decode("utf-8", errors="replace").strip()
            if not raw:
                return None
            parsed = json.loads(raw)
            return parsed if isinstance(parsed, dict) else None
    except urllib.error.HTTPError as exc:
        if req_id is None or method.startswith("notifications/"):
            return None
        raw_err = exc.read(8192).decode("utf-8", errors="replace") if exc.fp else str(exc)
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32000, "message": f"Broker HTTP {exc.code}: {_scrub(raw_err[:400], token)}"},
        }
    except Exception as exc:
        if req_id is None or method.startswith("notifications/"):
            return None
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32000, "message": f"Broker unreachable: {_scrub(str(exc)[:300], token)}"},
        }


def main() -> None:
    def _on_sig(*_a: Any) -> None:
        os._exit(0)

    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            signal.signal(sig, _on_sig)
        except Exception:
            pass

    token = str(os.environ.get("SF_MCP_BROKER_TOKEN") or "").strip()
    try:
        url = _resolve_loopback_url(os.environ.get("SF_MCP_BROKER_URL") or DEFAULT_BROKER_URL)
    except ValueError as exc:
        sys.stderr.write(f"mcp_broker_bridge error: {exc}\n")
        sys.exit(2)

    while True:
        raw_line = sys.stdin.readline()
        if not raw_line:
            break
        line = raw_line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(req, dict):
            continue
        resp = _forward(req, url=url, token=token)
        if resp is not None:
            sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
            sys.stdout.flush()


if __name__ == "__main__":
    main()
