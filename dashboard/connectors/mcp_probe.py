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

try:
    import ssrf_policy  # type: ignore[import-not-found]
except ImportError:  # pragma: no cover
    from .. import ssrf_policy  # type: ignore[no-redef]

MASK_SENTINEL = "••••••••"
_BOT_TOKEN_RE = re.compile(r"\b\d{6,15}:[A-Za-z0-9_-]{20,80}\b")
_BLOCKED_METADATA_HOSTS = {"169.254.169.254", "metadata.google.internal"}

_BLOCKED_EXEC_BASENAMES = frozenset({
    "sh", "bash", "zsh", "dash", "csh", "tcsh", "ksh", "fish",
    "osascript", "eval", "exec", "env", "sudo", "su", "launchctl", "open",
    "curl", "wget", "nc", "ncat", "socat", "telnet", "ssh", "scp", "sftp",
    "perl", "ruby", "php", "lua", "awk", "sed", "expect",
    "rm", "mv", "cp", "chmod", "chown", "dd", "kill", "pkill", "killall",
})
_INTERPRETER_RE = re.compile(r"^(?:python(?:\d+(?:\.\d+)?)?|node|nodejs|deno|bun)$", re.IGNORECASE)
_INLINE_EVAL_FLAGS = frozenset({
    "-c", "-e", "--eval", "-p", "--print", "--input-type", "-m", "--import", "--require", "-r",
})
_ALLOWED_EXEC_DIR_PREFIXES = (
    "/opt/homebrew/bin/",
    "/opt/homebrew/opt/",
    "/opt/homebrew/Cellar/",
    "/usr/local/bin/",
    "/usr/bin/",
    "/bin/",
    "/Volumes/WD_BLACK/System/Environments/",
    "/Volumes/WD_BLACK/Documents/SoftwareFactory/",
    "/Library/Frameworks/Python.framework/",
    "/Applications/",
)


def validate_stdio_command(command: str, args: list[str] | None = None) -> tuple[bool, str]:
    """Validate an MCP stdio / custom tool executable against command injection (P1.5 High #10).

    Blocks raw shells, arbitrary network/system utilities, inline code-evaluation flags
    (`python -c`, `node -e`), and binaries outside trusted directories unless
    `SF_ALLOW_CUSTOM_EXECUTABLES=1` is explicitly set.
    """
    cmd = str(command or "").strip()
    if not cmd:
        return False, "Command is required"
    if any(ch in cmd for ch in ("\x00", "\n", "\r", ";", "|", "&", "`", "$")):
        return False, "Command contains forbidden control or shell metacharacters"
    if (os.environ.get("SF_ALLOW_CUSTOM_EXECUTABLES") or "0").strip() == "1":
        return True, ""

    arg_list = [str(a) for a in (args or [])]
    if any("\x00" in a or "\n" in a or "\r" in a for a in arg_list):
        return False, "Command arguments contain forbidden control characters"

    base = os.path.basename(cmd).lower()
    if not base or base in _BLOCKED_EXEC_BASENAMES:
        return False, f"Disallowed executable '{base or cmd}' (set SF_ALLOW_CUSTOM_EXECUTABLES=1 to override)"

    if "/" in cmd or "\\" in cmd:
        if "\\" in cmd or ".." in cmd.split("/"):
            return False, "Command path must not contain backslashes or '..'"
        resolved = os.path.realpath(os.path.expanduser(cmd))
        home_allowed = (
            os.path.realpath(os.path.expanduser("~/.local/bin")) + "/",
            os.path.realpath(os.path.expanduser("~/bin")) + "/",
        )
        allowed_prefixes = _ALLOWED_EXEC_DIR_PREFIXES + home_allowed
        if not any(resolved.startswith(pref) for pref in allowed_prefixes):
            return False, f"Executable path '{cmd}' is outside allowed binary directories"
        res_base = os.path.basename(resolved).lower()
        if res_base in _BLOCKED_EXEC_BASENAMES:
            return False, f"Resolved executable '{res_base}' is disallowed"
        base = res_base

    if _INTERPRETER_RE.match(base):
        for a in arg_list:
            low_a = a.strip().lower()
            if low_a in _INLINE_EVAL_FLAGS or any(
                low_a.startswith(flag + "=") for flag in ("--eval", "--print", "--import", "--require")
            ):
                return False, f"Inline interpreter flag '{a}' is blocked for '{base}'"

    return True, ""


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
    cmd_ok, cmd_err = validate_stdio_command(command, args)
    if not cmd_ok:
        return "error", f"Blocked stdio MCP executable: {cmd_err}", ""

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
    """Perform a safe HTTP/MCP initialize probe against a remote MCP URL (with DNS/IP/redirect SSRF checks)."""
    if not re.match(r"^https?://", url, re.IGNORECASE):
        return "fail", f"Invalid MCP URL: {url}", "URL must start with http:// or https://"

    try:
        ssrf_policy.validate_outbound_url(
            url,
            allow_loopback=False,
            resolve_dns=True,
            block_reserved_ports=True,
        )
    except ValueError as exc:
        return "fail", f"Blocked MCP URL: {exc}", "MCP URL vi phạm chính sách chống SSRF (không cho phép IP nội bộ/loopback/metadata)."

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
