"""MCP stdio/HTTP and Telegram Bot protocol probe helpers (extracted from dashboard/tool_connectors.py)."""

from __future__ import annotations

import ipaddress
import json
import os
import re
import select
import signal
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

MASK_SENTINEL = "••••••••"
_BOT_TOKEN_RE = re.compile(r"\b\d{6,15}:[A-Za-z0-9_-]{20,80}\b")
_BLOCKED_METADATA_HOSTS = {"169.254.169.254", "metadata.google.internal"}


def _redact_tg_secret(text: str, token: str = "") -> str:
    out = str(text or "")
    if token:
        out = out.replace(token, "[REDACTED]")
    out = _BOT_TOKEN_RE.sub("[REDACTED]", out)
    out = re.sub(r"/bot[^/\s]+/", "/bot[REDACTED]/", out)
    return out


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def _reject(self, req, fp, code, msg, headers):
        raise urllib.error.HTTPError(
            req.full_url,
            code,
            f"Redirects are disabled for MCP probe ({msg})",
            headers,
            fp,
        )

    http_error_301 = _reject
    http_error_302 = _reject
    http_error_303 = _reject
    http_error_307 = _reject
    http_error_308 = _reject


def _terminate_and_reap(proc: subprocess.Popen[bytes]) -> None:
    if proc.stdin is not None:
        try:
            proc.stdin.close()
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


def _probe_stdio_mcp(command: str, args: list[str], env: dict[str, str], timeout: float = 8.0) -> tuple[str, str, str]:
    """Send a bounded JSON-RPC 2.0 `initialize` handshake to a stdio MCP server."""
    init_req = (
        json.dumps({
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "software-factory", "version": "1.0.0"},
            },
        })
        + "\n"
    ).encode("utf-8")

    proc: subprocess.Popen[bytes] | None = None
    stderr_buf = bytearray()
    max_stderr_keep = 4096
    reaped = False

    def _drain_fd_nonblocking(fd: int, dest: bytearray, cap: int | None = None) -> bool:
        """Read available chunks from fd. Returns False on EOF, True otherwise."""
        while True:
            try:
                chunk = os.read(fd, 4096)
            except BlockingIOError:
                return True
            except OSError:
                return False
            if not chunk:
                return False
            if cap is None:
                dest.extend(chunk)
            elif len(dest) < cap:
                dest.extend(chunk[: cap - len(dest)])
        return True

    try:
        proc = subprocess.Popen(
            [command, *args],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            bufsize=0,
            env=env,
            start_new_session=True,
        )
        assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None
        out_fd = proc.stdout.fileno()
        err_fd = proc.stderr.fileno()
        os.set_blocking(out_fd, False)
        os.set_blocking(err_fd, False)

        try:
            proc.stdin.write(init_req)
            proc.stdin.flush()
        except (BrokenPipeError, OSError):
            pass

        deadline = time.monotonic() + timeout
        stdout_buf = bytearray()
        out_open = True
        err_open = True

        while time.monotonic() < deadline and (out_open or err_open):
            watch_fds: list[int] = []
            if out_open:
                watch_fds.append(out_fd)
            if err_open:
                watch_fds.append(err_fd)
            if not watch_fds:
                break

            remaining = max(0.02, deadline - time.monotonic())
            rlist, _, _ = select.select(watch_fds, [], [], min(0.25, remaining))

            if err_open and err_fd in rlist:
                err_open = _drain_fd_nonblocking(err_fd, stderr_buf, cap=max_stderr_keep)

            if out_open and out_fd in rlist:
                out_open = _drain_fd_nonblocking(out_fd, stdout_buf, cap=None)
                # Keep stdout_buf bounded if server emits garbage without newlines
                if len(stdout_buf) > 1024 * 1024 and b"\n" not in stdout_buf:
                    stdout_buf = stdout_buf[-65536:]

                while b"\n" in stdout_buf:
                    raw_line, _, rest = stdout_buf.partition(b"\n")
                    stdout_buf = bytearray(rest)
                    s = raw_line.decode("utf-8", errors="replace").strip()
                    if not s:
                        continue
                    try:
                        msg = json.loads(s)
                    except json.JSONDecodeError:
                        continue
                    if isinstance(msg, dict) and (msg.get("id") == 1 or "result" in msg or "error" in msg):
                        if "error" in msg and msg.get("error") is not None:
                            err_obj = msg.get("error")
                            err_detail = (
                                str(err_obj.get("message") or err_obj)
                                if isinstance(err_obj, dict)
                                else str(err_obj)
                            )[:240]
                            return (
                                "fail",
                                f"MCP initialize error: {err_detail}",
                                stderr_buf.decode("utf-8", errors="replace").strip()[:300],
                            )
                        res = msg.get("result")
                        if not isinstance(res, dict):
                            return (
                                "fail",
                                "MCP initialize returned invalid result payload",
                                stderr_buf.decode("utf-8", errors="replace").strip()[:300],
                            )
                        sinfo = res.get("serverInfo") if isinstance(res.get("serverInfo"), dict) else {}
                        sname = sinfo.get("name") or command
                        sver = sinfo.get("version") or ""
                        return "pass", f"MCP handshake OK: {sname}" + (f" v{sver}" if sver else ""), ""

            if not out_open and proc.poll() is not None:
                break

        # Also check any trailing non-newline-terminated JSON line on EOF
        if stdout_buf:
            s = stdout_buf.decode("utf-8", errors="replace").strip()
            if s:
                try:
                    msg = json.loads(s)
                    if isinstance(msg, dict) and (msg.get("id") == 1 or "result" in msg or "error" in msg):
                        if "error" in msg and msg.get("error") is not None:
                            err_obj = msg.get("error")
                            err_detail = (
                                str(err_obj.get("message") or err_obj)
                                if isinstance(err_obj, dict)
                                else str(err_obj)
                            )[:240]
                            return (
                                "fail",
                                f"MCP initialize error: {err_detail}",
                                stderr_buf.decode("utf-8", errors="replace").strip()[:300],
                            )
                        res = msg.get("result")
                        if isinstance(res, dict):
                            sinfo = res.get("serverInfo") if isinstance(res.get("serverInfo"), dict) else {}
                            sname = sinfo.get("name") or command
                            sver = sinfo.get("version") or ""
                            return "pass", f"MCP handshake OK: {sname}" + (f" v{sver}" if sver else ""), ""
                except json.JSONDecodeError:
                    pass

        was_running = proc.poll() is None
        rc = proc.returncode
        # Kill/reap process BEFORE reading any remaining stderr to prevent deadlock
        _terminate_and_reap(proc)
        reaped = True
        if err_open:
            _drain_fd_nonblocking(err_fd, stderr_buf, cap=max_stderr_keep)
        stderr_out = stderr_buf.decode("utf-8", errors="replace").strip()[:300]
        if was_running:
            return "warn", f"MCP process booted ({command}) but did not answer initialize within {timeout:.0f}s", stderr_out
        return "fail", f"MCP process exited ({rc})", stderr_out
    except OSError as exc:
        return "fail", f"Failed to spawn MCP command: {exc}", ""
    finally:
        if proc is not None:
            if not reaped:
                _terminate_and_reap(proc)
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                if stream is not None:
                    try:
                        stream.close()
                    except Exception:
                        pass


def _probe_http_mcp(url: str, headers: dict[str, str], timeout: float = 6.0) -> tuple[str, str, str]:
    """Perform a safe HTTP/MCP initialize probe against a remote MCP URL."""
    if not re.match(r"^https?://", url, re.IGNORECASE):
        return "fail", f"Invalid MCP URL: {url}", "URL must start with http:// or https://"

    parsed = urllib.parse.urlparse(url)
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host:
        return "fail", "Invalid MCP URL: missing host", "URL must include a valid hostname"
    if host in _BLOCKED_METADATA_HOSTS:
        return "fail", f"Blocked cloud metadata host ({host})", "MCP URL không được trỏ tới địa chỉ metadata nội bộ."
    try:
        ip_obj = ipaddress.ip_address(host)
        mapped = getattr(ip_obj, "ipv4_mapped", None)
        if ip_obj.is_link_local or (mapped is not None and mapped.is_link_local):
            return "fail", f"Blocked link-local/metadata host ({host})", "MCP URL không được trỏ tới địa chỉ link-local."
    except ValueError:
        pass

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
    opener = urllib.request.build_opener(_NoRedirectHandler())
    try:
        with opener.open(req, timeout=timeout) as resp:
            code = getattr(resp, "status", 200)
            ctype = str(resp.headers.get("Content-Type") or "").lower()
            if "text/event-stream" in ctype:
                lines: list[str] = []
                total_bytes = 0
                saw_data = False
                for _ in range(64):
                    raw_line = resp.readline(4096)
                    if not raw_line:
                        break
                    total_bytes += len(raw_line)
                    decoded = raw_line.decode("utf-8", errors="replace")
                    lines.append(decoded)
                    if '"serverInfo"' in decoded or '"protocolVersion"' in decoded:
                        break
                    if decoded.startswith("data:"):
                        saw_data = True
                    if saw_data and decoded in ("\n", "\r\n"):
                        break
                    if total_bytes >= 8192:
                        break
                body = "".join(lines)
            else:
                body = resp.read(2048).decode("utf-8", errors="replace")
            if '"serverInfo"' in body or '"protocolVersion"' in body:
                return "pass", f"Remote MCP handshake OK (HTTP {code})", ""
            return "pass", f"Remote MCP endpoint reachable (HTTP {code})", ""
    except urllib.error.HTTPError as exc:
        try:
            code = int(exc.code)
            reason = str(exc.reason or "")
        finally:
            try:
                exc.close()
            except Exception:
                pass
        if code in (401, 403):
            return (
                "warn",
                f"Endpoint reachable (HTTP {code} Auth Required)",
                "Cần đăng nhập OAuth trong AGY/Codex hoặc cấu hình Authorization header / API token.",
            )
        if code in (400, 405, 406):
            return "pass", f"Endpoint reachable (HTTP {code})", "Server phản hồi (SSE/OAuth flow yêu cầu client handshake)."
        return "fail", f"Remote MCP returned HTTP {code}", reason
    except Exception as exc:
        return "fail", f"Could not reach endpoint: {exc}", "Kiểm tra kết nối mạng hoặc URL MCP."


def _probe_telegram_bot_token(token: str, *, label: str = "Bot") -> tuple[str, str, str, dict[str, Any]]:
    """Run read-only getMe + getWebhookInfo for a Telegram Bot token."""
    try:
        req_me = urllib.request.Request(f"https://api.telegram.org/bot{token}/getMe", method="GET")
        with urllib.request.urlopen(req_me, timeout=6.0) as resp:
            me_data = json.loads(resp.read(4096).decode("utf-8", errors="replace"))
        if not me_data.get("ok"):
            desc = _redact_tg_secret(str(me_data.get("description") or "getMe failed"), token)
            return "fail", f"Bot `{label}`: {desc}", "Kiểm tra lại TELEGRAM_BOT_TOKEN.", {}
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
        wh_url = _redact_tg_secret(str(wh_info.get("url") or "polling"), token)
        pending = int(wh_info.get("pending_update_count") or 0)
        identity = f"@{uname}" if uname else f"bot:{me.get('id')}"
        msg = f"{label}: {identity} (id={me.get('id')}) · webhook={wh_url} · pending={pending}"
        hint = _redact_tg_secret(str(wh_info.get("last_error_message") or ""), token)
        return "pass", msg, hint, {"identity": identity, "account_type": "bot", "bot_id": me.get("id"), "username": uname}
    except urllib.error.HTTPError as exc:
        err_str = _redact_tg_secret(str(exc), token)
        try:
            exc.close()
        except Exception:
            pass
        return "fail", f"Bot `{label}` probe thất bại: {err_str}", "Kiểm tra kết nối mạng hoặc token bot.", {}
    except Exception as exc:
        return "fail", f"Bot `{label}` probe thất bại: {_redact_tg_secret(str(exc), token)}", "Kiểm tra kết nối mạng hoặc token bot.", {}
