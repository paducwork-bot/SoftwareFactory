"""MCP stdio/HTTP and Telegram Bot protocol probe helpers (extracted from dashboard/tool_connectors.py)."""

from __future__ import annotations

import json
import os
import re
import select
import signal
import subprocess
import time
import urllib.error
import urllib.request
from typing import Any

MASK_SENTINEL = "••••••••"


def _probe_stdio_mcp(command: str, args: list[str], env: dict[str, str], timeout: float = 8.0) -> tuple[str, str, str]:
    """Send a bounded JSON-RPC 2.0 `initialize` handshake to a stdio MCP server."""
    init_req = json.dumps({
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2024-11-05",
            "capabilities": {},
            "clientInfo": {"name": "software-factory", "version": "1.0.0"},
        },
    }) + "\n"

    proc: subprocess.Popen | None = None
    try:
        proc = subprocess.Popen(
            [command, *args],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
            start_new_session=True,
        )
        assert proc.stdin is not None and proc.stdout is not None
        proc.stdin.write(init_req)
        proc.stdin.flush()

        deadline = time.monotonic() + timeout
        buf_lines: list[str] = []
        while time.monotonic() < deadline:
            remaining = max(0.05, deadline - time.monotonic())
            rlist, _, _ = select.select([proc.stdout], [], [], min(0.3, remaining))
            if rlist:
                line = proc.stdout.readline()
                if not line:
                    break
                s = line.strip()
                if s:
                    buf_lines.append(s)
                    try:
                        msg = json.loads(s)
                        if isinstance(msg, dict) and (msg.get("id") == 1 or "result" in msg):
                            res = msg.get("result") or {}
                            sinfo = res.get("serverInfo") or {}
                            sname = sinfo.get("name") or command
                            sver = sinfo.get("version") or ""
                            return "pass", f"MCP handshake OK: {sname}" + (f" v{sver}" if sver else ""), ""
                    except json.JSONDecodeError:
                        pass
            if proc.poll() is not None:
                break

        stderr_out = ""
        if proc.stderr is not None:
            try:
                r_err, _, _ = select.select([proc.stderr], [], [], 0.05)
                if r_err or proc.poll() is not None:
                    stderr_out = (proc.stderr.read(4096) or "").strip()[:300]
            except Exception:
                pass
        if proc.poll() is None:
            return "warn", f"MCP process booted ({command}) but did not answer initialize within {timeout:.0f}s", stderr_out
        return "fail", f"MCP process exited ({proc.returncode})", stderr_out
    except OSError as exc:
        return "fail", f"Failed to spawn MCP command: {exc}", ""
    finally:
        if proc is not None:
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                if stream is not None:
                    try:
                        stream.close()
                    except Exception:
                        pass
            if proc.poll() is None:
                try:
                    os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
                except OSError:
                    try:
                        proc.terminate()
                    except OSError:
                        pass
                try:
                    proc.wait(timeout=1.5)
                except Exception:
                    try:
                        os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
                    except OSError:
                        try:
                            proc.kill()
                        except OSError:
                            pass
                    try:
                        proc.wait(timeout=1.0)
                    except Exception:
                        pass
            else:
                try:
                    proc.wait(timeout=0.5)
                except Exception:
                    pass


def _probe_http_mcp(url: str, headers: dict[str, str], timeout: float = 6.0) -> tuple[str, str, str]:
    """Perform a safe HTTP/MCP initialize probe against a remote MCP URL."""
    if not re.match(r"^https?://", url, re.IGNORECASE):
        return "fail", f"Invalid MCP URL: {url}", "URL must start with http:// or https://"

    payload = json.dumps({
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2024-11-05",
            "capabilities": {},
            "clientInfo": {"name": "software-factory", "version": "1.0.0"},
        },
    }).encode("utf-8")

    req_headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
        "User-Agent": "SoftwareFactory-MCP-Probe/1.0",
    }
    for k, v in (headers or {}).items():
        if k and v and v != MASK_SENTINEL:
            req_headers[str(k)] = str(v)

    req = urllib.request.Request(url, data=payload, headers=req_headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            code = getattr(resp, "status", 200)
            body = resp.read(2048).decode("utf-8", errors="replace")
            if '"serverInfo"' in body or '"protocolVersion"' in body:
                return "pass", f"Remote MCP handshake OK (HTTP {code})", ""
            return "pass", f"Remote MCP endpoint reachable (HTTP {code})", ""
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403):
            return (
                "warn",
                f"Endpoint reachable (HTTP {exc.code} Auth Required)",
                "Cần đăng nhập OAuth trong AGY/Codex hoặc cấu hình Authorization header / API token.",
            )
        if exc.code in (400, 405, 406):
            return "pass", f"Endpoint reachable (HTTP {exc.code})", "Server phản hồi (SSE/OAuth flow yêu cầu client handshake)."
        return "fail", f"Remote MCP returned HTTP {exc.code}", str(exc.reason or "")
    except Exception as exc:
        return "fail", f"Could not reach endpoint: {exc}", "Kiểm tra kết nối mạng hoặc URL MCP."


def _probe_telegram_bot_token(token: str, *, label: str = "Bot") -> tuple[str, str, str, dict[str, Any]]:
    """Run read-only getMe + getWebhookInfo for a Telegram Bot token."""
    try:
        req_me = urllib.request.Request(f"https://api.telegram.org/bot{token}/getMe", method="GET")
        with urllib.request.urlopen(req_me, timeout=6.0) as resp:
            me_data = json.loads(resp.read(4096).decode("utf-8", errors="replace"))
        if not me_data.get("ok"):
            return "fail", f"Bot `{label}`: {me_data.get('description') or 'getMe failed'}", "Kiểm tra lại TELEGRAM_BOT_TOKEN.", {}
        me = me_data.get("result") or {}
        uname = me.get("username") or ""
        wh_info: dict[str, Any] = {}
        try:
            req_wh = urllib.request.Request(f"https://api.telegram.org/bot{token}/getWebhookInfo", method="GET")
            with urllib.request.urlopen(req_wh, timeout=5.0) as wresp:
                wh_data = json.loads(wresp.read(4096).decode("utf-8", errors="replace"))
                if wh_data.get("ok"):
                    wh_info = wh_data.get("result") or {}
        except Exception:
            pass
        wh_url = wh_info.get("url") or "polling"
        pending = int(wh_info.get("pending_update_count") or 0)
        identity = f"@{uname}" if uname else f"bot:{me.get('id')}"
        msg = f"{label}: {identity} (id={me.get('id')}) · webhook={wh_url} · pending={pending}"
        hint = wh_info.get("last_error_message") or ""
        return "pass", msg, hint, {"identity": identity, "account_type": "bot", "bot_id": me.get("id"), "username": uname}
    except Exception as exc:
        return "fail", f"Bot `{label}` probe thất bại: {exc}", "Kiểm tra kết nối mạng hoặc token bot.", {}
