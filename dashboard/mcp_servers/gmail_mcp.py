#!/usr/bin/env python3
"""
Software Factory — Multi-Account Gmail OAuth2 Local MCP Server
==============================================================
Zero-external-dependency stdio JSON-RPC 2.0 MCP server (Python stdlib only),
compatible with Antigravity, OpenAI Codex, Claude Code, Gemini CLI, and Cursor.

Capabilities:
  - Multi-account Gmail management (switch account per call via `account`,
    matching profile ID, email address, or label; defaults to default profile).
  - Automatic OAuth2 access_token refresh via Google `oauth2.googleapis.com/token`
    with atomic, flock-protected `chmod 0600` persistence back to SoftwareFactory's
    `dashboard/data/tool-connectors-config.json` on WD_BLACK.
  - Full read/search/thread/labels/drafts + gated send/reply/modify/trash tools.

Security:
  - Reads OAuth credentials & tokens directly from SoftwareFactory's `chmod 600`
    vault on WD_BLACK (never duplicates secrets into ~/.codex/config.toml or
    other agent config files).
  - Never exposes access_token, refresh_token, or client_secret in outputs/logs.
  - Outbound sending / mutation (`gmail_send_email`, `gmail_reply_email`,
    `gmail_modify_labels`, `gmail_trash_message`) requires `GMAIL_ALLOW_SEND=true`
    on the target profile (or env); `gmail_create_draft` works for safe human review.
"""

from __future__ import annotations

import base64
from concurrent.futures import ThreadPoolExecutor
import email.header
from email.message import EmailMessage
import email.utils
import fcntl
import html as html_lib
import json
import mimetypes
import os
from pathlib import Path
import re
import signal
import sys
import threading
import time
from typing import Any
import urllib.error
import urllib.parse
import urllib.request

SF_ROOT = Path(os.environ.get("SF_ROOT") or Path(__file__).resolve().parent.parent.parent)
CONFIG_PATH = Path(
    os.environ.get("SF_TOOL_CONNECTORS_CONFIG")
    or (SF_ROOT / "dashboard" / "data" / "tool-connectors-config.json")
)
MASK_SENTINEL = "••••••••"

GMAIL_API_BASE = "https://gmail.googleapis.com/gmail/v1/users/me"
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
GOOGLE_USERINFO_URL = "https://www.googleapis.com/oauth2/v2/userinfo"
MAX_ATTACHMENT_TOTAL_BYTES = 20 * 1024 * 1024  # 20 MB raw (< 25 MB base64 Gmail cap)
_BLOCKED_ATTACHMENT_PARTS = frozenset({
    ".ssh", ".cloudflared", ".gnupg", ".aws", ".kube", "credentials", "chrome-profiles", "Backups",
})
_BLOCKED_ATTACHMENT_NAMES = frozenset({
    "dashboard-auth.json",
    "tool-connectors-config.json",
    "ai-cli-config.json",
    "ai-cli-runs.json",
    "web-qa-accounts.json",
    "credentials.json",
    "rclone.conf",
    "id_rsa",
    "id_ed25519",
})
_BLOCKED_ATTACHMENT_SUFFIXES = frozenset({
    ".pem", ".key", ".p8", ".p12", ".pfx", ".jks", ".session", ".enc", ".keystore",
})


def _get_attachment_staging_root() -> Path:
    raw = (os.environ.get("GMAIL_ATTACHMENT_ROOT") or "").strip()
    if raw:
        return Path(raw).expanduser().resolve()
    return (SF_ROOT / "shared" / "mail-attachments").resolve()


def _validate_attachment_path(raw_path: str) -> Path:
    """Strictly confine Gmail attachments to `shared/mail-attachments/` and reject sensitive files (P1.5 High #6)."""
    s = str(raw_path or "").strip()
    if not s or "\x00" in s:
        raise ValueError("Đường dẫn tệp đính kèm không hợp lệ.")
    staging_root = _get_attachment_staging_root()
    cand = Path(s).expanduser()
    if not cand.is_absolute():
        cand = staging_root / cand
    try:
        resolved = cand.resolve(strict=True)
    except OSError as exc:
        raise ValueError(f"Không tìm thấy tệp đính kèm trong thư mục staging: {raw_path}") from exc
    try:
        rel = resolved.relative_to(staging_root)
    except ValueError as exc:
        raise PermissionError(
            f"Từ chối đính kèm tệp ngoài thư mục staging được phép ({staging_root}). "
            "Hãy copy tệp cần gửi vào `shared/mail-attachments/` trước."
        ) from exc
    if not resolved.is_file():
        raise ValueError(f"Tệp đính kèm không phải regular file: {raw_path}")
    for part in rel.parts:
        low_p = part.lower()
        if part.startswith(".") or low_p in _BLOCKED_ATTACHMENT_PARTS or low_p.startswith(".chrome-"):
            raise PermissionError(f"Từ chối đính kèm đường dẫn nhạy cảm / tệp ẩn: {part}")
    name_l = resolved.name.lower()
    if (
        name_l in _BLOCKED_ATTACHMENT_NAMES
        or name_l == ".env"
        or name_l.startswith(".env.")
        or resolved.suffix.lower() in _BLOCKED_ATTACHMENT_SUFFIXES
    ):
        raise PermissionError(f"Từ chối đính kèm tệp nhạy cảm: {resolved.name}")
    return resolved

_SECRET_PATTERNS = [
    re.compile(r"Bearer\s+[A-Za-z0-9._\-/+=]+", re.IGNORECASE),
    re.compile(r"\bya29\.[A-Za-z0-9._\-]{16,}\b"),
    re.compile(r"\b1//[A-Za-z0-9._\-]{16,}\b"),
    re.compile(r"\bGOCSPX-[A-Za-z0-9._\-]{10,}\b"),
]


def _redact_secret(text: str, extra_secrets: list[str] | None = None) -> str:
    out = str(text or "")
    if not out:
        return out
    for sec in (extra_secrets or []):
        s = str(sec or "").strip()
        if len(s) >= 6:
            out = out.replace(s, "[REDACTED]")
    for pat in _SECRET_PATTERNS:
        out = pat.sub("[REDACTED]", out)
    return out


def _truthy(val: Any) -> bool:
    return str(val or "").strip().lower() in ("1", "true", "yes", "on")


def _sanitize_header_value(val: str, field_name: str) -> str:
    s = str(val or "").strip()
    if "\r" in s or "\n" in s:
        raise ValueError(f"Header `{field_name}` contains forbidden newline characters.")
    return s


def _decode_mime_header(raw: str) -> str:
    if not raw:
        return ""
    try:
        parts = email.header.decode_header(raw)
        out: list[str] = []
        for chunk, enc in parts:
            if isinstance(chunk, bytes):
                out.append(chunk.decode(enc or "utf-8", errors="replace"))
            else:
                out.append(str(chunk))
        return "".join(out)
    except Exception:
        return str(raw)


def _b64url_decode(data: str) -> bytes:
    if not data:
        return b""
    pad = "=" * ((4 - len(data) % 4) % 4)
    return base64.urlsafe_b64decode((data + pad).encode("ascii"))


def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _html_to_text(raw_html: str) -> str:
    if not raw_html:
        return ""
    txt = re.sub(r"(?is)<(script|style|head|noscript)\b[^>]*>.*?</\1>", " ", raw_html)
    txt = re.sub(r"(?i)<br\s*/?>", "\n", txt)
    txt = re.sub(r"(?i)</(p|div|h[1-6]|li|tr|blockquote|section|article)>", "\n", txt)
    txt = re.sub(r"(?i)<li\b[^>]*>", "• ", txt)
    txt = re.sub(r"(?s)<[^>]+>", " ", txt)
    txt = html_lib.unescape(txt)
    lines = [re.sub(r"[ \t\f\v]+", " ", ln).strip() for ln in txt.splitlines()]
    cleaned: list[str] = []
    blank_run = 0
    for ln in lines:
        if not ln:
            blank_run += 1
            if blank_run <= 1:
                cleaned.append("")
        else:
            blank_run = 0
            cleaned.append(ln)
    return "\n".join(cleaned).strip()


# ── Vault Load / Atomic Persistence (WD_BLACK chmod 600) ──────────────────

def _load_sf_config() -> dict[str, Any]:
    if CONFIG_PATH.is_file():
        lock_path = CONFIG_PATH.with_suffix(".lock")
        lock_f = None
        try:
            lock_path.parent.mkdir(parents=True, exist_ok=True)
            lock_f = open(lock_path, "a+")
            fcntl.flock(lock_f.fileno(), fcntl.LOCK_SH)
            data = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except Exception:
            pass
        finally:
            if lock_f is not None:
                try:
                    fcntl.flock(lock_f.fileno(), fcntl.LOCK_UN)
                except OSError:
                    pass
                lock_f.close()
    return {"connectors": {}}


def _persist_refreshed_tokens(
    profile_id: str,
    *,
    access_token: str,
    expires_at: int,
    refresh_token: str = "",
) -> None:
    if not profile_id or not CONFIG_PATH.parent.exists():
        return
    lock_path = CONFIG_PATH.with_suffix(".lock")
    lock_f = None
    try:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        lock_f = open(lock_path, "a+")
        fcntl.flock(lock_f.fileno(), fcntl.LOCK_EX)
        cfg: dict[str, Any] = {"version": 1, "connectors": {}, "custom_connectors": []}
        if CONFIG_PATH.is_file():
            loaded = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                cfg = loaded
        ccfg = (cfg.get("connectors") or {}).get("gmail_mcp")
        if not isinstance(ccfg, dict):
            return
        profs = ccfg.get("profiles")
        if not isinstance(profs, list):
            return
        changed = False
        for p in profs:
            if isinstance(p, dict) and str(p.get("id") or "") == profile_id:
                pe = p.setdefault("env_overrides", {})
                if isinstance(pe, dict):
                    pe["GMAIL_ACCESS_TOKEN"] = access_token
                    pe["GMAIL_TOKEN_EXPIRES_AT"] = str(int(expires_at))
                    if refresh_token:
                        pe["GMAIL_REFRESH_TOKEN"] = refresh_token
                    changed = True
                break
        if not changed:
            return
        tmp = CONFIG_PATH.with_suffix(f".json.tmp.{os.getpid()}.{threading.get_ident()}")
        fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(json.dumps(cfg, ensure_ascii=False, indent=2) + "\n")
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
        os.replace(tmp, CONFIG_PATH)
        try:
            os.chmod(CONFIG_PATH, 0o600)
        except OSError:
            pass
    except Exception:
        # Never break an active Gmail API call if persistence fails
        pass
    finally:
        if lock_f is not None:
            try:
                fcntl.flock(lock_f.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
            lock_f.close()


# ── Multi-Account Resolution & OAuth2 Token Refresh ───────────────────────

def _get_gmail_connector_cfg() -> tuple[dict[str, Any], list[dict[str, Any]], str]:
    cfg = _load_sf_config()
    ccfg = (cfg.get("connectors") or {}).get("gmail_mcp")
    if not isinstance(ccfg, dict):
        ccfg = {}
    profiles = [p for p in (ccfg.get("profiles") or []) if isinstance(p, dict) and p.get("id")]
    default_id = str(ccfg.get("default_profile_id") or "").strip()
    if profiles and not any(str(p.get("id")) == default_id for p in profiles):
        default_id = str(profiles[0].get("id") or "")
    return ccfg, profiles, default_id


def _resolve_oauth_client(ccfg: dict[str, Any], pe: dict[str, Any]) -> tuple[str, str]:
    top_env = ccfg.get("env_overrides") if isinstance(ccfg.get("env_overrides"), dict) else {}
    cid = (
        str(pe.get("GOOGLE_CLIENT_ID") or "").strip()
        or str(pe.get("GOOGLE_OAUTH_CLIENT_ID") or "").strip()
        or str(top_env.get("GOOGLE_CLIENT_ID") or "").strip()
        or str(top_env.get("GOOGLE_OAUTH_CLIENT_ID") or "").strip()
        or str(os.environ.get("GOOGLE_CLIENT_ID") or "").strip()
        or str(os.environ.get("GOOGLE_OAUTH_CLIENT_ID") or "").strip()
    )
    csec = (
        str(pe.get("GOOGLE_CLIENT_SECRET") or "").strip()
        or str(pe.get("GOOGLE_OAUTH_CLIENT_SECRET") or "").strip()
        or str(top_env.get("GOOGLE_CLIENT_SECRET") or "").strip()
        or str(top_env.get("GOOGLE_OAUTH_CLIENT_SECRET") or "").strip()
        or str(os.environ.get("GOOGLE_CLIENT_SECRET") or "").strip()
        or str(os.environ.get("GOOGLE_OAUTH_CLIENT_SECRET") or "").strip()
    )
    if cid == MASK_SENTINEL:
        cid = ""
    if csec == MASK_SENTINEL:
        csec = ""
    return cid, csec


def _resolve_account_context(account: str = "") -> dict[str, Any]:
    """Resolve a Gmail profile (by id, email, or label) or env fallback."""
    ccfg, profiles, default_id = _get_gmail_connector_cfg()
    target = str(account or "").strip().lower()

    chosen: dict[str, Any] | None = None
    if target:
        for p in profiles:
            pe = p.get("env_overrides") if isinstance(p.get("env_overrides"), dict) else {}
            candidates = {
                str(p.get("id") or "").strip().lower(),
                str(p.get("identity") or "").strip().lower(),
                str(p.get("label") or "").strip().lower(),
                str(pe.get("GMAIL_EMAIL") or "").strip().lower(),
            }
            candidates.discard("")
            if target in candidates:
                chosen = p
                break
        if chosen is None:
            avail = [
                f"{p.get('id')} ({p.get('identity') or p.get('label')})"
                for p in profiles
            ]
            raise ValueError(
                f"Không tìm thấy tài khoản Gmail `{account}`."
                + (f" Các tài khoản hiện có: {', '.join(avail)}" if avail else " Chưa có tài khoản Gmail nào được kết nối.")
            )
        if not bool(chosen.get("enabled", True)):
            raise ValueError(f"Tài khoản Gmail `{chosen.get('identity') or chosen.get('id')}` đang bị tắt (disabled).")
    else:
        enabled_profs = [p for p in profiles if bool(p.get("enabled", True))]

        def _has_local_token(p: dict[str, Any]) -> bool:
            pe0 = p.get("env_overrides") if isinstance(p.get("env_overrides"), dict) else {}
            rt = str(pe0.get("GMAIL_REFRESH_TOKEN") or "").strip()
            at = str(pe0.get("GMAIL_ACCESS_TOKEN") or "").strip()
            return bool((rt and rt != MASK_SENTINEL) or (at and at != MASK_SENTINEL))

        local_profs = [p for p in enabled_profs if _has_local_token(p)]
        if default_id:
            cand = next((p for p in enabled_profs if str(p.get("id")) == default_id), None)
            if cand is not None and (_has_local_token(cand) or not local_profs):
                chosen = cand
        if chosen is None and local_profs:
            chosen = local_profs[0]
        if chosen is None and enabled_profs:
            chosen = enabled_profs[0]

    if chosen is not None:
        pe = dict(chosen.get("env_overrides") or {}) if isinstance(chosen.get("env_overrides"), dict) else {}
        acct_type = str(chosen.get("account_type") or "gmail_oauth")
        client_id, client_secret = _resolve_oauth_client(ccfg, pe)
        access_token = str(pe.get("GMAIL_ACCESS_TOKEN") or "").strip()
        refresh_token = str(pe.get("GMAIL_REFRESH_TOKEN") or "").strip()
        if access_token == MASK_SENTINEL:
            access_token = ""
        if refresh_token == MASK_SENTINEL:
            refresh_token = ""
        if acct_type == "agy_plugin" and not access_token and not refresh_token:
            em = str(chosen.get("identity") or pe.get("GMAIL_EMAIL") or chosen.get("id") or "")
            raise ValueError(
                f"Tài khoản `{em}` đang dùng OAuth nội bộ của Antigravity (chạy được trong Antigravity qua CLI `gmail`). "
                "Để gọi qua Local MCP (Codex / Claude Code / Cursor), hãy lưu Google OAuth App và bấm "
                "'Nâng sang Local OAuth' cho tài khoản này trong Dashboard → Tools & MCP → Gmail."
            )
        try:
            expires_at = int(float(pe.get("GMAIL_TOKEN_EXPIRES_AT") or 0))
        except (TypeError, ValueError):
            expires_at = 0
        scopes = str(pe.get("GMAIL_SCOPES") or "").strip()
        allow_send = _truthy(pe.get("GMAIL_ALLOW_SEND")) or _truthy(pe.get("GMAIL_ALLOW_WRITE"))
        return {
            "profile_id": str(chosen.get("id") or ""),
            "label": str(chosen.get("label") or chosen.get("id") or ""),
            "email": str(chosen.get("identity") or pe.get("GMAIL_EMAIL") or "").strip(),
            "account_type": acct_type,
            "client_id": client_id,
            "client_secret": client_secret,
            "access_token": access_token,
            "refresh_token": refresh_token,
            "expires_at": expires_at,
            "scopes": scopes,
            "allow_send": allow_send,
            "allow_draft_attachments": _truthy(pe.get("GMAIL_ALLOW_DRAFT_ATTACHMENTS")),
            "is_default": str(chosen.get("id") or "") == default_id,
        }

    # Standalone environment variable fallback
    env_access = str(os.environ.get("GMAIL_ACCESS_TOKEN") or "").strip()
    env_refresh = str(os.environ.get("GMAIL_REFRESH_TOKEN") or "").strip()
    if env_access or env_refresh:
        client_id, client_secret = _resolve_oauth_client(ccfg, {})
        try:
            expires_at = int(float(os.environ.get("GMAIL_TOKEN_EXPIRES_AT") or 0))
        except (TypeError, ValueError):
            expires_at = 0
        return {
            "profile_id": "",
            "label": "Environment Gmail",
            "email": str(os.environ.get("GMAIL_EMAIL") or "").strip(),
            "client_id": client_id,
            "client_secret": client_secret,
            "access_token": env_access,
            "refresh_token": env_refresh,
            "expires_at": expires_at,
            "scopes": str(os.environ.get("GMAIL_SCOPES") or "").strip(),
            "allow_send": _truthy(os.environ.get("GMAIL_ALLOW_SEND")),
            "allow_draft_attachments": _truthy(os.environ.get("GMAIL_ALLOW_DRAFT_ATTACHMENTS")),
            "is_default": True,
        }

    raise ValueError(
        "Chưa có tài khoản Gmail nào được kết nối trong SoftwareFactory. "
        "Mở Dashboard → Tools & MCP → Gmail (Multi-Account OAuth) → Kết nối tài khoản Gmail (Google OAuth)."
    )


def _refresh_access_token(ctx: dict[str, Any], *, timeout: float = 15.0) -> str:
    refresh_token = ctx.get("refresh_token") or ""
    client_id = ctx.get("client_id") or ""
    client_secret = ctx.get("client_secret") or ""
    secrets_to_hide = [refresh_token, client_secret, ctx.get("access_token") or ""]
    if not refresh_token:
        raise ValueError(
            "Thiếu GMAIL_REFRESH_TOKEN cho tài khoản này. "
            "Hãy bấm 'OAuth lại' trong Dashboard → Tools & MCP → Gmail để cấp lại token."
        )
    if not client_id or not client_secret:
        raise ValueError(
            "Thiếu GOOGLE_OAUTH_CLIENT_ID hoặc GOOGLE_OAUTH_CLIENT_SECRET để làm mới OAuth token. "
            "Cấu hình Google OAuth App trong Dashboard → Tools & MCP → Gmail."
        )

    body = urllib.parse.urlencode({
        "client_id": client_id,
        "client_secret": client_secret,
        "refresh_token": refresh_token,
        "grant_type": "refresh_token",
    }).encode("utf-8")
    req = urllib.request.Request(
        GOOGLE_TOKEN_URL,
        data=body,
        headers={
            "Content-Type": "application/x-www-form-urlencoded",
            "Accept": "application/json",
            "User-Agent": "SoftwareFactory-Gmail-MCP/1.0",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            payload = json.loads(resp.read().decode("utf-8", errors="replace"))
    except urllib.error.HTTPError as exc:
        raw_err = exc.read().decode("utf-8", errors="replace") if exc.fp else str(exc)
        try:
            ej = json.loads(raw_err)
            msg = ej.get("error_description") or ej.get("error") or raw_err
        except Exception:
            msg = raw_err
        raise RuntimeError(
            f"Google OAuth refresh thất bại (HTTP {exc.code}): {_redact_secret(str(msg), secrets_to_hide)}"
        ) from None
    except Exception as exc:
        raise RuntimeError(f"Không kết nối được Google OAuth: {_redact_secret(str(exc), secrets_to_hide)}") from None

    new_access = str(payload.get("access_token") or "").strip()
    if not new_access:
        raise RuntimeError("Google OAuth không trả về access_token mới.")
    expires_in = int(payload.get("expires_in") or 3600)
    expires_at = int(time.time()) + max(60, expires_in)
    new_refresh = str(payload.get("refresh_token") or "").strip()

    ctx["access_token"] = new_access
    ctx["expires_at"] = expires_at
    if new_refresh:
        ctx["refresh_token"] = new_refresh

    _persist_refreshed_tokens(
        ctx.get("profile_id") or "",
        access_token=new_access,
        expires_at=expires_at,
        refresh_token=new_refresh,
    )
    return new_access


def _ensure_access_token(ctx: dict[str, Any], *, force_refresh: bool = False) -> str:
    now = int(time.time())
    tok = str(ctx.get("access_token") or "").strip()
    exp = int(ctx.get("expires_at") or 0)
    if not force_refresh and tok and (exp == 0 or exp > now + 90):
        return tok
    if ctx.get("refresh_token"):
        return _refresh_access_token(ctx)
    if tok:
        return tok
    raise ValueError("Tài khoản Gmail chưa có OAuth token hợp lệ. Hãy đăng nhập lại qua Google OAuth.")


def _gmail_api_call(
    ctx: dict[str, Any],
    method: str,
    path: str,
    *,
    query: dict[str, Any] | list[tuple[str, str]] | None = None,
    json_body: dict[str, Any] | None = None,
    timeout: float = 20.0,
) -> dict[str, Any]:
    url = GMAIL_API_BASE + path
    if query:
        qs = urllib.parse.urlencode(query, doseq=True)
        url = f"{url}?{qs}"

    for attempt in range(2):
        token = _ensure_access_token(ctx, force_refresh=(attempt == 1))
        secrets_to_hide = [token, ctx.get("refresh_token") or "", ctx.get("client_secret") or ""]
        headers = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/json",
            "User-Agent": "SoftwareFactory-Gmail-MCP/1.0",
        }
        data: bytes | None = None
        if json_body is not None:
            data = json.dumps(json_body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json; charset=utf-8"

        req = urllib.request.Request(url, data=data, headers=headers, method=method.upper())
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                return json.loads(raw) if raw.strip() else {}
        except urllib.error.HTTPError as exc:
            if exc.code == 401 and attempt == 0 and ctx.get("refresh_token"):
                continue
            raw_err = exc.read().decode("utf-8", errors="replace") if exc.fp else str(exc)
            err_msg = raw_err
            try:
                ej = json.loads(raw_err)
                if isinstance(ej.get("error"), dict):
                    err_msg = ej["error"].get("message") or raw_err
                elif ej.get("error"):
                    err_msg = str(ej.get("error"))
            except Exception:
                pass
            if exc.code == 403 and "insufficient" in err_msg.lower():
                raise RuntimeError(
                    f"Tài khoản Gmail chưa được cấp đủ quyền (HTTP 403): {_redact_secret(err_msg, secrets_to_hide)}. "
                    "Hãy bấm 'OAuth lại' với chế độ Full (Đọc + Gửi + Nhãn) trong Dashboard."
                ) from None
            raise RuntimeError(
                f"Gmail API lỗi HTTP {exc.code}: {_redact_secret(err_msg, secrets_to_hide)}"
            ) from None
        except Exception as exc:
            raise RuntimeError(f"Lỗi kết nối Gmail API: {_redact_secret(str(exc), secrets_to_hide)}") from None
    raise RuntimeError("Gmail API authentication failed after token refresh retry.")


# ── MIME Parsing & Composition Helpers ────────────────────────────────────

def _headers_dict(payload: dict[str, Any]) -> dict[str, str]:
    out: dict[str, str] = {}
    for h in (payload.get("headers") or []):
        if isinstance(h, dict) and h.get("name"):
            key = str(h["name"]).lower()
            val = _decode_mime_header(str(h.get("value") or ""))
            if key not in out:
                out[key] = val
    return out


def _extract_body_and_attachments(payload: dict[str, Any]) -> tuple[str, str, list[dict[str, Any]]]:
    plain_chunks: list[str] = []
    html_chunks: list[str] = []
    attachments: list[dict[str, Any]] = []

    def _walk(part: dict[str, Any]) -> None:
        if not isinstance(part, dict):
            return
        mime = str(part.get("mimeType") or "").lower()
        filename = str(part.get("filename") or "").strip()
        body = part.get("body") if isinstance(part.get("body"), dict) else {}
        att_id = str(body.get("attachmentId") or "").strip()
        data = str(body.get("data") or "").strip()
        size = int(body.get("size") or 0)

        if filename or att_id:
            attachments.append({
                "filename": filename or "(unnamed)",
                "mime_type": mime,
                "size": size,
                "attachment_id": att_id,
            })

        if data and not filename:
            try:
                decoded = _b64url_decode(data).decode("utf-8", errors="replace")
            except Exception:
                decoded = ""
            if mime == "text/plain":
                plain_chunks.append(decoded)
            elif mime == "text/html":
                html_chunks.append(decoded)
            elif not mime.startswith("multipart/") and not plain_chunks and not html_chunks:
                plain_chunks.append(decoded)

        for sub in (part.get("parts") or []):
            _walk(sub)

    _walk(payload)
    plain = "\n".join(c for c in plain_chunks if c).strip()
    html_text = "\n".join(c for c in html_chunks if c).strip()
    return plain, html_text, attachments


def _format_message_full(msg: dict[str, Any], *, max_body_chars: int = 12000) -> dict[str, Any]:
    payload = msg.get("payload") if isinstance(msg.get("payload"), dict) else {}
    hdrs = _headers_dict(payload)
    plain, html_raw, attachments = _extract_body_and_attachments(payload)
    body_text = plain if plain else _html_to_text(html_raw)
    truncated = False
    if max_body_chars > 0 and len(body_text) > max_body_chars:
        body_text = body_text[:max_body_chars] + "\n… [truncated]"
        truncated = True
    labels = list(msg.get("labelIds") or [])
    return {
        "id": str(msg.get("id") or ""),
        "thread_id": str(msg.get("threadId") or ""),
        "from": hdrs.get("from", ""),
        "to": hdrs.get("to", ""),
        "cc": hdrs.get("cc", ""),
        "subject": hdrs.get("subject", "(no subject)"),
        "date": hdrs.get("date", ""),
        "message_id_header": hdrs.get("message-id", ""),
        "references": hdrs.get("references", ""),
        "label_ids": labels,
        "is_unread": "UNREAD" in labels,
        "snippet": str(msg.get("snippet") or ""),
        "body": body_text,
        "body_truncated": truncated,
        "attachments": attachments,
    }


def _build_raw_mime(
    *,
    to: str,
    subject: str,
    body: str,
    cc: str = "",
    bcc: str = "",
    is_html: bool = False,
    in_reply_to: str = "",
    references: str = "",
    attachment_paths: list[str] | None = None,
) -> str:
    to_clean = _sanitize_header_value(to, "to")
    if not to_clean:
        raise ValueError("Trường `to` (email người nhận) không được để trống.")
    subj_clean = _sanitize_header_value(subject, "subject")

    msg = EmailMessage()
    msg["To"] = to_clean
    if cc.strip():
        msg["Cc"] = _sanitize_header_value(cc, "cc")
    if bcc.strip():
        msg["Bcc"] = _sanitize_header_value(bcc, "bcc")
    msg["Subject"] = subj_clean
    if in_reply_to.strip():
        msg["In-Reply-To"] = _sanitize_header_value(in_reply_to, "in_reply_to")
    if references.strip():
        msg["References"] = _sanitize_header_value(references, "references")

    body_str = str(body or "")
    if is_html:
        plain_fallback = _html_to_text(body_str) or "(HTML email)"
        msg.set_content(plain_fallback, subtype="plain", charset="utf-8")
        msg.add_alternative(body_str, subtype="html", charset="utf-8")
    else:
        msg.set_content(body_str, subtype="plain", charset="utf-8")

    total_bytes = 0
    for raw_p in (attachment_paths or []):
        p = _validate_attachment_path(str(raw_p))
        st_size = p.stat().st_size
        if st_size > MAX_ATTACHMENT_TOTAL_BYTES:
            raise ValueError("Tổng dung lượng tệp đính kèm vượt quá giới hạn 20MB.")
        data = p.read_bytes()
        total_bytes += len(data)
        if total_bytes > MAX_ATTACHMENT_TOTAL_BYTES:
            raise ValueError("Tổng dung lượng tệp đính kèm vượt quá giới hạn 20MB.")
        ctype, _ = mimetypes.guess_type(str(p))
        if not ctype or "/" not in ctype:
            maintype, subtype = "application", "octet-stream"
        else:
            maintype, subtype = ctype.split("/", 1)
        msg.add_attachment(data, maintype=maintype, subtype=subtype, filename=p.name)

    return _b64url_encode(msg.as_bytes())


def _require_send_enabled(ctx: dict[str, Any], action_name: str) -> None:
    if not ctx.get("allow_send"):
        acct = ctx.get("email") or ctx.get("profile_id") or "default"
        raise PermissionError(
            f"Hành động `{action_name}` đang bị khoá (Read-Only) trên tài khoản `{acct}`. "
            "Hãy bật `Cho phép gửi / chỉnh sửa mail (GMAIL_ALLOW_SEND=true)` cho profile này "
            "trong SoftwareFactory Dashboard → Tools & MCP → Gmail (Multi-Account OAuth)."
        )


# ── MCP Tool Implementations ──────────────────────────────────────────────

def _tool_list_accounts(_args: dict[str, Any]) -> dict[str, Any]:
    ccfg, profiles, default_id = _get_gmail_connector_cfg()
    top_env = ccfg.get("env_overrides") if isinstance(ccfg.get("env_overrides"), dict) else {}
    has_oauth_app = bool(
        (
            (top_env.get("GOOGLE_CLIENT_ID") or top_env.get("GOOGLE_OAUTH_CLIENT_ID"))
            and (top_env.get("GOOGLE_CLIENT_SECRET") or top_env.get("GOOGLE_OAUTH_CLIENT_SECRET"))
        )
        or (
            (os.environ.get("GOOGLE_CLIENT_ID") or os.environ.get("GOOGLE_OAUTH_CLIENT_ID"))
            and (os.environ.get("GOOGLE_CLIENT_SECRET") or os.environ.get("GOOGLE_OAUTH_CLIENT_SECRET"))
        )
    )
    items: list[dict[str, Any]] = []
    for p in profiles:
        pe = p.get("env_overrides") if isinstance(p.get("env_overrides"), dict) else {}
        has_rt = bool(pe.get("GMAIL_REFRESH_TOKEN") and pe.get("GMAIL_REFRESH_TOKEN") != MASK_SENTINEL)
        has_at = bool(pe.get("GMAIL_ACCESS_TOKEN") and pe.get("GMAIL_ACCESS_TOKEN") != MASK_SENTINEL)
        acct_type = str(p.get("account_type") or ("gmail_oauth" if (has_rt or has_at) else "agy_plugin"))
        items.append({
            "profile_id": str(p.get("id") or ""),
            "label": str(p.get("label") or p.get("id") or ""),
            "email": str(p.get("identity") or pe.get("GMAIL_EMAIL") or ""),
            "account_type": acct_type,
            "auth_source": "antigravity_plugin" if (acct_type == "agy_plugin" and not has_rt and not has_at) else "local_oauth",
            "mcp_ready": bool(has_rt or has_at),
            "enabled": bool(p.get("enabled", True)),
            "is_default": str(p.get("id") or "") == default_id,
            "scope": str(p.get("scope") or "global"),
            "projects": list(p.get("projects") or []),
            "allow_send": _truthy(pe.get("GMAIL_ALLOW_SEND")) or _truthy(pe.get("GMAIL_ALLOW_WRITE")),
            "has_refresh_token": has_rt,
            "scopes": str(pe.get("GMAIL_SCOPES") or ""),
        })
    return {
        "ok": True,
        "oauth_app_configured": has_oauth_app,
        "default_profile_id": default_id,
        "count": len(items),
        "accounts": items,
    }


def _tool_whoami(args: dict[str, Any]) -> dict[str, Any]:
    ctx = _resolve_account_context(str(args.get("account") or args.get("profile_id") or ""))
    prof = _gmail_api_call(ctx, "GET", "/profile")
    return {
        "ok": True,
        "profile_id": ctx["profile_id"],
        "label": ctx["label"],
        "email": str(prof.get("emailAddress") or ctx["email"]),
        "messages_total": prof.get("messagesTotal"),
        "threads_total": prof.get("threadsTotal"),
        "history_id": prof.get("historyId"),
        "allow_send": ctx["allow_send"],
        "scopes": ctx["scopes"],
    }


def _tool_search_messages(args: dict[str, Any]) -> dict[str, Any]:
    ctx = _resolve_account_context(str(args.get("account") or args.get("profile_id") or ""))
    q = str(args.get("query") or args.get("q") or "").strip()
    try:
        max_results = max(1, min(30, int(args.get("max_results") or 10)))
    except (TypeError, ValueError):
        max_results = 10
    params: list[tuple[str, str]] = [("maxResults", str(max_results))]
    if q:
        params.append(("q", q))
    for lid in (args.get("label_ids") or []):
        s = str(lid or "").strip()
        if s:
            params.append(("labelIds", s))
    if args.get("include_spam_trash"):
        params.append(("includeSpamTrash", "true"))
    if args.get("page_token"):
        params.append(("pageToken", str(args["page_token"]).strip()))

    listing = _gmail_api_call(ctx, "GET", "/messages", query=params)
    raw_msgs = listing.get("messages") or []
    # Ensure access token is fresh before concurrent metadata fetches
    if raw_msgs:
        _ensure_access_token(ctx)

    def _fetch_meta(m_id: str) -> dict[str, Any]:
        meta = _gmail_api_call(
            ctx,
            "GET",
            f"/messages/{urllib.parse.quote(m_id, safe='')}",
            query=[
                ("format", "metadata"),
                ("metadataHeaders", "From"),
                ("metadataHeaders", "To"),
                ("metadataHeaders", "Subject"),
                ("metadataHeaders", "Date"),
            ],
        )
        hdrs = _headers_dict(meta.get("payload") if isinstance(meta.get("payload"), dict) else {})
        labels = list(meta.get("labelIds") or [])
        return {
            "id": str(meta.get("id") or m_id),
            "thread_id": str(meta.get("threadId") or ""),
            "from": hdrs.get("from", ""),
            "to": hdrs.get("to", ""),
            "subject": hdrs.get("subject", "(no subject)"),
            "date": hdrs.get("date", ""),
            "snippet": str(meta.get("snippet") or ""),
            "label_ids": labels,
            "is_unread": "UNREAD" in labels,
        }

    ids = [str(m.get("id") or "") for m in raw_msgs if isinstance(m, dict) and m.get("id")]
    items: list[dict[str, Any]] = []
    if ids:
        with ThreadPoolExecutor(max_workers=min(4, len(ids))) as pool:
            items = list(pool.map(_fetch_meta, ids))

    return {
        "ok": True,
        "account": ctx["email"] or ctx["profile_id"],
        "query": q,
        "count": len(items),
        "result_size_estimate": listing.get("resultSizeEstimate", len(items)),
        "next_page_token": listing.get("nextPageToken") or "",
        "messages": items,
    }


def _tool_read_message(args: dict[str, Any]) -> dict[str, Any]:
    ctx = _resolve_account_context(str(args.get("account") or args.get("profile_id") or ""))
    msg_id = str(args.get("message_id") or "").strip()
    if not msg_id:
        raise ValueError("`message_id` là bắt buộc.")
    try:
        max_chars = max(500, min(50000, int(args.get("max_body_chars") or 12000)))
    except (TypeError, ValueError):
        max_chars = 12000
    msg = _gmail_api_call(
        ctx,
        "GET",
        f"/messages/{urllib.parse.quote(msg_id, safe='')}",
        query={"format": "full"},
    )
    return {
        "ok": True,
        "account": ctx["email"] or ctx["profile_id"],
        "message": _format_message_full(msg, max_body_chars=max_chars),
    }


def _tool_read_thread(args: dict[str, Any]) -> dict[str, Any]:
    ctx = _resolve_account_context(str(args.get("account") or args.get("profile_id") or ""))
    thread_id = str(args.get("thread_id") or "").strip()
    if not thread_id:
        raise ValueError("`thread_id` là bắt buộc.")
    try:
        max_chars = max(500, min(30000, int(args.get("max_body_chars") or 6000)))
    except (TypeError, ValueError):
        max_chars = 6000
    thread = _gmail_api_call(
        ctx,
        "GET",
        f"/threads/{urllib.parse.quote(thread_id, safe='')}",
        query={"format": "full"},
    )
    msgs = [
        _format_message_full(m, max_body_chars=max_chars)
        for m in (thread.get("messages") or [])
        if isinstance(m, dict)
    ]
    return {
        "ok": True,
        "account": ctx["email"] or ctx["profile_id"],
        "thread_id": str(thread.get("id") or thread_id),
        "count": len(msgs),
        "messages": msgs,
    }


def _tool_list_labels(args: dict[str, Any]) -> dict[str, Any]:
    ctx = _resolve_account_context(str(args.get("account") or args.get("profile_id") or ""))
    res = _gmail_api_call(ctx, "GET", "/labels")
    labels = [
        {
            "id": str(lb.get("id") or ""),
            "name": str(lb.get("name") or ""),
            "type": str(lb.get("type") or ""),
        }
        for lb in (res.get("labels") or [])
        if isinstance(lb, dict)
    ]
    return {
        "ok": True,
        "account": ctx["email"] or ctx["profile_id"],
        "count": len(labels),
        "labels": labels,
    }


def _tool_list_drafts(args: dict[str, Any]) -> dict[str, Any]:
    ctx = _resolve_account_context(str(args.get("account") or args.get("profile_id") or ""))
    try:
        max_results = max(1, min(30, int(args.get("max_results") or 10)))
    except (TypeError, ValueError):
        max_results = 10
    res = _gmail_api_call(ctx, "GET", "/drafts", query={"maxResults": str(max_results)})
    raw_drafts = res.get("drafts") or []
    if raw_drafts:
        _ensure_access_token(ctx)

    def _fetch_draft(d_id: str) -> dict[str, Any]:
        d = _gmail_api_call(
            ctx,
            "GET",
            f"/drafts/{urllib.parse.quote(d_id, safe='')}",
            query={"format": "metadata"},
        )
        m = d.get("message") if isinstance(d.get("message"), dict) else {}
        hdrs = _headers_dict(m.get("payload") if isinstance(m.get("payload"), dict) else {})
        return {
            "draft_id": str(d.get("id") or d_id),
            "message_id": str(m.get("id") or ""),
            "thread_id": str(m.get("threadId") or ""),
            "to": hdrs.get("to", ""),
            "subject": hdrs.get("subject", "(no subject)"),
            "snippet": str(m.get("snippet") or ""),
        }

    dids = [str(d.get("id") or "") for d in raw_drafts if isinstance(d, dict) and d.get("id")]
    items: list[dict[str, Any]] = []
    if dids:
        with ThreadPoolExecutor(max_workers=min(4, len(dids))) as pool:
            items = list(pool.map(_fetch_draft, dids))

    return {
        "ok": True,
        "account": ctx["email"] or ctx["profile_id"],
        "count": len(items),
        "drafts": items,
    }


def _tool_create_draft(args: dict[str, Any]) -> dict[str, Any]:
    ctx = _resolve_account_context(str(args.get("account") or args.get("profile_id") or ""))
    raw_atts = args.get("attachment_paths") if isinstance(args.get("attachment_paths"), list) else None
    if raw_atts:
        allow_draft_att = bool(ctx.get("allow_draft_attachments")) or _truthy(
            os.environ.get("GMAIL_ALLOW_DRAFT_ATTACHMENTS")
        )
        if not allow_draft_att:
            raise PermissionError(
                "Đính kèm tệp qua `gmail_create_draft` đang bị khoá mặc định để chống rò rỉ tệp cục bộ (P1.5). "
                "Đặt `GMAIL_ALLOW_DRAFT_ATTACHMENTS=true` và chỉ dùng tệp trong `shared/mail-attachments/` nếu thật sự cần."
            )
    raw_mime = _build_raw_mime(
        to=str(args.get("to") or ""),
        subject=str(args.get("subject") or ""),
        body=str(args.get("body") or ""),
        cc=str(args.get("cc") or ""),
        bcc=str(args.get("bcc") or ""),
        is_html=bool(args.get("html")),
        attachment_paths=raw_atts,
    )
    msg_obj: dict[str, Any] = {"raw": raw_mime}
    if args.get("thread_id"):
        msg_obj["threadId"] = str(args["thread_id"]).strip()
    created = _gmail_api_call(ctx, "POST", "/drafts", json_body={"message": msg_obj})
    return {
        "ok": True,
        "account": ctx["email"] or ctx["profile_id"],
        "draft_id": str(created.get("id") or ""),
        "message_id": str((created.get("message") or {}).get("id") or ""),
        "thread_id": str((created.get("message") or {}).get("threadId") or ""),
    }


def _tool_send_email(args: dict[str, Any]) -> dict[str, Any]:
    ctx = _resolve_account_context(str(args.get("account") or args.get("profile_id") or ""))
    _require_send_enabled(ctx, "gmail_send_email")
    raw_mime = _build_raw_mime(
        to=str(args.get("to") or ""),
        subject=str(args.get("subject") or ""),
        body=str(args.get("body") or ""),
        cc=str(args.get("cc") or ""),
        bcc=str(args.get("bcc") or ""),
        is_html=bool(args.get("html")),
        attachment_paths=args.get("attachment_paths") if isinstance(args.get("attachment_paths"), list) else None,
    )
    sent = _gmail_api_call(ctx, "POST", "/messages/send", json_body={"raw": raw_mime})
    return {
        "ok": True,
        "account": ctx["email"] or ctx["profile_id"],
        "message_id": str(sent.get("id") or ""),
        "thread_id": str(sent.get("threadId") or ""),
        "label_ids": list(sent.get("labelIds") or []),
    }


def _tool_reply_email(args: dict[str, Any]) -> dict[str, Any]:
    ctx = _resolve_account_context(str(args.get("account") or args.get("profile_id") or ""))
    _require_send_enabled(ctx, "gmail_reply_email")
    orig_id = str(args.get("message_id") or "").strip()
    if not orig_id:
        raise ValueError("`message_id` của email gốc là bắt buộc.")
    orig = _gmail_api_call(
        ctx,
        "GET",
        f"/messages/{urllib.parse.quote(orig_id, safe='')}",
        query=[
            ("format", "metadata"),
            ("metadataHeaders", "From"),
            ("metadataHeaders", "Reply-To"),
            ("metadataHeaders", "To"),
            ("metadataHeaders", "Cc"),
            ("metadataHeaders", "Subject"),
            ("metadataHeaders", "Message-ID"),
            ("metadataHeaders", "References"),
        ],
    )
    hdrs = _headers_dict(orig.get("payload") if isinstance(orig.get("payload"), dict) else {})
    thread_id = str(orig.get("threadId") or "")

    to_val = str(args.get("to") or "").strip()
    if not to_val:
        to_val = hdrs.get("reply-to") or hdrs.get("from") or ""
    cc_val = str(args.get("cc") or "").strip()
    if args.get("reply_all") and not cc_val:
        my_email = (ctx.get("email") or "").lower()
        to_addrs = email.utils.getaddresses([hdrs.get("to", ""), hdrs.get("cc", "")])
        cc_list: list[str] = []
        seen = {a.lower() for _, a in email.utils.getaddresses([to_val]) if a}
        if my_email:
            seen.add(my_email)
        for name, addr in to_addrs:
            al = addr.strip().lower()
            if al and al not in seen:
                seen.add(al)
                cc_list.append(email.utils.formataddr((name, addr)) if name else addr)
        cc_val = ", ".join(cc_list)

    orig_subj = hdrs.get("subject", "")
    subj = orig_subj if orig_subj.lower().startswith("re:") else f"Re: {orig_subj}".strip()
    orig_msg_id = hdrs.get("message-id", "")
    refs = " ".join(x for x in [hdrs.get("references", ""), orig_msg_id] if x).strip()

    raw_mime = _build_raw_mime(
        to=to_val,
        subject=subj,
        body=str(args.get("body") or ""),
        cc=cc_val,
        is_html=bool(args.get("html")),
        in_reply_to=orig_msg_id,
        references=refs,
        attachment_paths=args.get("attachment_paths") if isinstance(args.get("attachment_paths"), list) else None,
    )
    payload: dict[str, Any] = {"raw": raw_mime}
    if thread_id:
        payload["threadId"] = thread_id
    sent = _gmail_api_call(ctx, "POST", "/messages/send", json_body=payload)
    return {
        "ok": True,
        "account": ctx["email"] or ctx["profile_id"],
        "replied_to": orig_id,
        "to": to_val,
        "cc": cc_val,
        "subject": subj,
        "message_id": str(sent.get("id") or ""),
        "thread_id": str(sent.get("threadId") or thread_id),
    }


def _tool_modify_labels(args: dict[str, Any]) -> dict[str, Any]:
    ctx = _resolve_account_context(str(args.get("account") or args.get("profile_id") or ""))
    _require_send_enabled(ctx, "gmail_modify_labels")
    raw_ids = args.get("message_ids")
    if isinstance(raw_ids, str):
        ids = [x.strip() for x in raw_ids.split(",") if x.strip()]
    elif isinstance(raw_ids, list):
        ids = [str(x).strip() for x in raw_ids if str(x).strip()]
    else:
        ids = []
    if not ids:
        raise ValueError("`message_ids` phải chứa ít nhất 1 message ID.")
    add_labels = [str(x).strip() for x in (args.get("add_labels") or []) if str(x).strip()]
    remove_labels = [str(x).strip() for x in (args.get("remove_labels") or []) if str(x).strip()]
    if not add_labels and not remove_labels:
        raise ValueError("Cần chỉ định ít nhất `add_labels` hoặc `remove_labels`.")

    if len(ids) == 1:
        res = _gmail_api_call(
            ctx,
            "POST",
            f"/messages/{urllib.parse.quote(ids[0], safe='')}/modify",
            json_body={"addLabelIds": add_labels, "removeLabelIds": remove_labels},
        )
        return {
            "ok": True,
            "account": ctx["email"] or ctx["profile_id"],
            "modified_count": 1,
            "message_id": ids[0],
            "label_ids": list(res.get("labelIds") or []),
        }

    _gmail_api_call(
        ctx,
        "POST",
        "/messages/batchModify",
        json_body={"ids": ids[:100], "addLabelIds": add_labels, "removeLabelIds": remove_labels},
    )
    return {
        "ok": True,
        "account": ctx["email"] or ctx["profile_id"],
        "modified_count": len(ids[:100]),
        "add_labels": add_labels,
        "remove_labels": remove_labels,
    }


def _tool_trash_message(args: dict[str, Any]) -> dict[str, Any]:
    ctx = _resolve_account_context(str(args.get("account") or args.get("profile_id") or ""))
    _require_send_enabled(ctx, "gmail_trash_message")
    msg_id = str(args.get("message_id") or "").strip()
    if not msg_id:
        raise ValueError("`message_id` là bắt buộc.")
    res = _gmail_api_call(ctx, "POST", f"/messages/{urllib.parse.quote(msg_id, safe='')}/trash")
    return {
        "ok": True,
        "account": ctx["email"] or ctx["profile_id"],
        "trashed_message_id": str(res.get("id") or msg_id),
        "label_ids": list(res.get("labelIds") or []),
    }


# ── MCP Tool Specs ────────────────────────────────────────────────────────

_ACCOUNT_PROP = {
    "type": "string",
    "description": "Optional Gmail account selector (profile_id, email address, or label). Omit to use the default Gmail account.",
}

TOOLS_SPEC: list[dict[str, Any]] = [
    {
        "name": "gmail_list_accounts",
        "description": "List all Gmail accounts connected via OAuth in SoftwareFactory (profile_id, email, label, default status, project scope, allow_send flag).",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "gmail_whoami",
        "description": "Verify live Gmail OAuth connection and return profile info (email, message count, thread count, allow_send) for an account.",
        "inputSchema": {"type": "object", "properties": {"account": _ACCOUNT_PROP}},
    },
    {
        "name": "gmail_search_messages",
        "description": "Search Gmail messages using Gmail search syntax (e.g. 'is:unread', 'from:alice@example.com', 'newer_than:2d'). Supports multi-account selection.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Gmail search query string (optional; empty returns recent messages)."},
                "max_results": {"type": "integer", "default": 10, "minimum": 1, "maximum": 30},
                "label_ids": {"type": "array", "items": {"type": "string"}, "description": "Optional label IDs filter (e.g. ['INBOX', 'UNREAD'])."},
                "include_spam_trash": {"type": "boolean", "default": False},
                "page_token": {"type": "string"},
                "account": _ACCOUNT_PROP,
            },
        },
    },
    {
        "name": "gmail_read_message",
        "description": "Read a full Gmail message by message_id, returning decoded headers, clean text body, labels, and attachment metadata.",
        "inputSchema": {
            "type": "object",
            "required": ["message_id"],
            "properties": {
                "message_id": {"type": "string"},
                "max_body_chars": {"type": "integer", "default": 12000},
                "account": _ACCOUNT_PROP,
            },
        },
    },
    {
        "name": "gmail_read_thread",
        "description": "Read an entire Gmail thread (all messages chronologically) by thread_id.",
        "inputSchema": {
            "type": "object",
            "required": ["thread_id"],
            "properties": {
                "thread_id": {"type": "string"},
                "max_body_chars": {"type": "integer", "default": 6000},
                "account": _ACCOUNT_PROP,
            },
        },
    },
    {
        "name": "gmail_list_labels",
        "description": "List all system and custom Gmail labels for a connected Gmail account.",
        "inputSchema": {"type": "object", "properties": {"account": _ACCOUNT_PROP}},
    },
    {
        "name": "gmail_list_drafts",
        "description": "List existing Gmail drafts for a connected Gmail account.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "max_results": {"type": "integer", "default": 10, "minimum": 1, "maximum": 30},
                "account": _ACCOUNT_PROP,
            },
        },
    },
    {
        "name": "gmail_create_draft",
        "description": "Create a Gmail draft (safe: does not send externally). Supports plain text, HTML, CC/BCC, and file attachments.",
        "inputSchema": {
            "type": "object",
            "required": ["to", "subject", "body"],
            "properties": {
                "to": {"type": "string"},
                "subject": {"type": "string"},
                "body": {"type": "string"},
                "cc": {"type": "string"},
                "bcc": {"type": "string"},
                "html": {"type": "boolean", "default": False},
                "thread_id": {"type": "string"},
                "attachment_paths": {"type": "array", "items": {"type": "string"}},
                "account": _ACCOUNT_PROP,
            },
        },
    },
    {
        "name": "gmail_send_email",
        "description": "Send an email from a connected Gmail account. Requires GMAIL_ALLOW_SEND=true on that account profile.",
        "inputSchema": {
            "type": "object",
            "required": ["to", "subject", "body"],
            "properties": {
                "to": {"type": "string"},
                "subject": {"type": "string"},
                "body": {"type": "string"},
                "cc": {"type": "string"},
                "bcc": {"type": "string"},
                "html": {"type": "boolean", "default": False},
                "attachment_paths": {"type": "array", "items": {"type": "string"}},
                "account": _ACCOUNT_PROP,
            },
        },
    },
    {
        "name": "gmail_reply_email",
        "description": "Reply (or reply-all) to an existing Gmail message while preserving thread headers. Requires GMAIL_ALLOW_SEND=true on that account profile.",
        "inputSchema": {
            "type": "object",
            "required": ["message_id", "body"],
            "properties": {
                "message_id": {"type": "string"},
                "body": {"type": "string"},
                "reply_all": {"type": "boolean", "default": False},
                "to": {"type": "string", "description": "Optional recipient override."},
                "cc": {"type": "string", "description": "Optional CC override."},
                "html": {"type": "boolean", "default": False},
                "attachment_paths": {"type": "array", "items": {"type": "string"}},
                "account": _ACCOUNT_PROP,
            },
        },
    },
    {
        "name": "gmail_modify_labels",
        "description": "Add or remove Gmail labels on one or more messages (e.g. remove 'UNREAD' to mark read, remove 'INBOX' to archive). Requires GMAIL_ALLOW_SEND=true.",
        "inputSchema": {
            "type": "object",
            "required": ["message_ids"],
            "properties": {
                "message_ids": {"type": "array", "items": {"type": "string"}},
                "add_labels": {"type": "array", "items": {"type": "string"}},
                "remove_labels": {"type": "array", "items": {"type": "string"}},
                "account": _ACCOUNT_PROP,
            },
        },
    },
    {
        "name": "gmail_trash_message",
        "description": "Move a Gmail message to Trash. Requires GMAIL_ALLOW_SEND=true on that account profile.",
        "inputSchema": {
            "type": "object",
            "required": ["message_id"],
            "properties": {
                "message_id": {"type": "string"},
                "account": _ACCOUNT_PROP,
            },
        },
    },
]

TOOL_HANDLERS = {
    "gmail_list_accounts": _tool_list_accounts,
    "gmail_whoami": _tool_whoami,
    "gmail_search_messages": _tool_search_messages,
    "gmail_read_message": _tool_read_message,
    "gmail_read_thread": _tool_read_thread,
    "gmail_list_labels": _tool_list_labels,
    "gmail_list_drafts": _tool_list_drafts,
    "gmail_create_draft": _tool_create_draft,
    "gmail_send_email": _tool_send_email,
    "gmail_reply_email": _tool_reply_email,
    "gmail_modify_labels": _tool_modify_labels,
    "gmail_trash_message": _tool_trash_message,
}


# ── JSON-RPC 2.0 Stdio Server Loop ───────────────────────────────────────

def _handle_request(req: dict[str, Any]) -> dict[str, Any] | None:
    req_id = req.get("id")
    method = str(req.get("method") or "")
    params = req.get("params") if isinstance(req.get("params"), dict) else {}

    if method == "notifications/initialized" or req_id is None:
        return None

    if method == "initialize":
        proto = str(params.get("protocolVersion") or "2024-11-05")
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": proto,
                "capabilities": {"tools": {}},
                "serverInfo": {
                    "name": "software-factory-gmail-mcp",
                    "version": "1.0.0",
                },
            },
        }

    if method == "ping":
        return {"jsonrpc": "2.0", "id": req_id, "result": {}}

    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS_SPEC}}

    if method == "tools/call":
        tname = str(params.get("name") or "")
        targs = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
        handler = TOOL_HANDLERS.get(tname)
        if not handler:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32601, "message": f"Unknown tool: {tname}"},
            }
        try:
            res = handler(targs)
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": json.dumps(res, ensure_ascii=False, indent=2)}],
                    "isError": not bool(res.get("ok", True)),
                },
            }
        except Exception as exc:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": json.dumps({"ok": False, "error": _redact_secret(str(exc))}, ensure_ascii=False)}],
                    "isError": True,
                },
            }

    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "error": {"code": -32601, "message": f"Method not found: {method}"},
    }


def _serve_stdio() -> None:
    def _on_sig(*_a: Any) -> None:
        try:
            sys.stdout.flush()
            sys.stderr.flush()
        except Exception:
            pass
        os._exit(0)

    try:
        signal.signal(signal.SIGTERM, _on_sig)
        signal.signal(signal.SIGINT, _on_sig)
    except Exception:
        pass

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
        resp = _handle_request(req)
        if resp is not None:
            sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
            sys.stdout.flush()


if __name__ == "__main__":
    if len(sys.argv) >= 2 and sys.argv[1] == "--whoami":
        acct = sys.argv[2] if len(sys.argv) >= 3 else ""
        try:
            res = _tool_whoami({"account": acct})
            print(json.dumps(res, ensure_ascii=False))
            sys.exit(0)
        except Exception as exc:
            print(json.dumps({"ok": False, "error": _redact_secret(str(exc))}, ensure_ascii=False))
            sys.exit(1)
    elif len(sys.argv) >= 2 and sys.argv[1] == "--list-accounts":
        try:
            res = _tool_list_accounts({})
            print(json.dumps(res, ensure_ascii=False))
            sys.exit(0)
        except Exception as exc:
            print(json.dumps({"ok": False, "error": _redact_secret(str(exc))}, ensure_ascii=False))
            sys.exit(1)
    else:
        _serve_stdio()
