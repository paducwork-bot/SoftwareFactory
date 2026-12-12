#!/usr/bin/env python3
"""
3-Tier Gmail Verification Code (OTP) & Activation Link Fetcher
==============================================================
Enables fully automated signup/login email verification using a real Gmail inbox
(especially with Gmail plus-addressing: `user+sfqa-<site>-<ts>@gmail.com`) without
ever touching project source code.

Supported Mail Sources (`--mail-source`):
  1. `gmail-cli`    — Uses installed Antigravity `gmail` Go CLI (`gmail readonly read --json`
                      & `gmail readonly sendas --json`). Fastest, zero extra browser overhead.
  2. `imap`         — Uses Python stdlib `imaplib.IMAP4_SSL("imap.gmail.com", 993)` when
                      configured via env (`SF_WEBQA_IMAP_EMAIL` + `SF_WEBQA_IMAP_APP_PASSWORD`)
                      or gitignored `0600` config (`shared/credentials/web-qa-mail.json`).
  3. `chrome-gmail` — Uses a temporary Chrome CDP tab on `https://mail.google.com/mail/u/0/#search/...`
                      in an already signed-in Chrome profile (works standalone in any terminal!).
  4. `auto`         — Automatically picks the first working backend (`gmail-cli` -> `imap` -> `chrome-gmail`).

Security & Privacy:
  - Strictly read-only: NEVER sends, deletes, trashes, or modifies emails.
  - Filters strictly by recipient address (`To:`) and message arrival timestamp (`since_epoch`)
    so it never reads unrelated personal messages or stale verification codes.
  - Never logs full email bodies; only returns extracted OTP/verification URL + redacted metadata.
"""

from __future__ import annotations

import base64
import email
import email.header
import email.utils
import html as html_lib
import imaplib
import json
import os
import re
import shutil
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable
from urllib.parse import quote, urlparse

from .account_vault import ensure_non_project_path, get_sf_root, sanitize_url_for_log

_STYLE_SCRIPT_RE = re.compile(r"(?is)<(script|style|head|title)[^>]*>.*?</\1>")
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_HREF_RE = re.compile(r"""href\s*=\s*(?:"([^"]+)"|'([^']+)'|([^\s"'<>]+))""", re.IGNORECASE)
_PLAIN_URL_RE = re.compile(r"https?://[^\s<>\"'\)\]]+", re.IGNORECASE)

# Bilingual EN + VI OTP context patterns (high precision first)
_OTP_CONTEXT_PATTERNS = (
    re.compile(
        r"(?i)(?:verification\s*code|verify\s*code|security\s*code|login\s*code|confirmation\s*code|"
        r"passcode|one[- ]time\s*(?:code|password|passcode|pin)|otp(?:\s*code)?|"
        r"mã\s*xác\s*(?:thực|minh|nhận)|mã\s*otp|mã\s*kích\s*hoạt|mã\s*đăng\s*nhập)"
        r"[^\n\r]{0,42}?(?<!\d)([0-9]{3}[- ][0-9]{3}|[0-9]{4,8})(?!\d)"
    ),
    re.compile(
        r"(?i)(?:code\s*(?:is|:)|enter(?:\s+this)?\s*code|use(?:\s+this)?\s*code|your\s*code|"
        r"mã\s*của\s*bạn(?:\s*là)?|nhập\s*mã)"
        r"[^\n\r]{0,32}?(?<!\d)([0-9]{3}[- ][0-9]{3}|[0-9]{4,8}|[A-Z0-9]{6,8})(?!\w)"
    ),
    # Code placed directly on its own line (common in transactional emails)
    re.compile(r"(?m)^\s*([0-9]{3}[- ][0-9]{3}|[0-9]{6})\s*$"),
    re.compile(r"(?m)^\s*([0-9]{4,8})\s*$"),
)

_VERIFY_URL_POSITIVE_RE = re.compile(
    r"(?i)(verify|confirm|activate|activation|magic|callback|auth|token=|oobcode=|action_link|"
    r"validate|complete-signup|email-verify|xac-minh|xac-thuc|kich-hoat|signin|signup)"
)
_VERIFY_URL_EXCLUDE_RE = re.compile(
    r"(?i)(unsubscribe|optout|privacy|terms|policy|support|help|mailto:|tel:|"
    r"facebook\.com|twitter\.com|x\.com|instagram\.com|linkedin\.com|youtube\.com|tiktok\.com|"
    r"fonts\.googleapis\.com|w3\.org|schemas\.|gravatar\.com|"
    r"\.(?:png|jpe?g|gif|svg|webp|ico|css|js|woff2?|ttf)(?:\?|$))"
)

# Read-only JS run inside a temporary Chrome Gmail tab to extract the newest matching email
CHROME_GMAIL_SEARCH_EXTRACT_JS = r"""
(() => {
  const url = window.location.href || '';
  if (/accounts\.google\.com/i.test(url)) {
    return { status: 'not_signed_in', url };
  }
  const rows = Array.from(document.querySelectorAll('tr.zA')).filter((tr) => {
    const r = tr.getBoundingClientRect();
    return r.width > 0 && r.height > 0;
  });
  const items = rows.slice(0, 5).map((tr, idx) => {
    const subjEl = tr.querySelector('.bog, .y6 span');
    const snipEl = tr.querySelector('.y2');
    const fromEl = tr.querySelector('.yX .yW span[email], .yX .yW span');
    const dateEl = tr.querySelector('.xW span[title], .xW span');
    return {
      index: idx,
      subject: String(subjEl ? (subjEl.innerText || subjEl.textContent) : '').trim(),
      snippet: String(snipEl ? (snipEl.innerText || snipEl.textContent) : '').trim(),
      from: String(fromEl ? (fromEl.getAttribute('email') || fromEl.innerText || '') : '').trim(),
      date_title: String(dateEl ? (dateEl.getAttribute('title') || dateEl.innerText || '') : '').trim(),
    };
  });
  return { status: 'ready', url, row_count: rows.length, items };
})()
"""

CHROME_GMAIL_CLICK_FIRST_ROW_JS = r"""
(() => {
  const rows = Array.from(document.querySelectorAll('tr.zA')).filter((tr) => {
    const r = tr.getBoundingClientRect();
    return r.width > 0 && r.height > 0;
  });
  if (!rows.length) return { ok: false };
  rows[0].click();
  return { ok: true };
})()
"""

CHROME_GMAIL_READ_OPEN_MESSAGE_JS = r"""
(() => {
  const subj = document.querySelector('h2.hP');
  const bodies = Array.from(document.querySelectorAll('div.a3s.aiL, div.a3s'));
  if (!bodies.length) return { ready: false };
  // Read the last (newest) message in the thread
  const lastBody = bodies[bodies.length - 1];
  const links = Array.from(lastBody.querySelectorAll('a[href]')).map((a) => ({
    href: a.getAttribute('href') || '',
    text: String(a.innerText || a.textContent || '').replace(/\s+/g, ' ').trim().slice(0, 100),
  }));
  const fromEl = document.querySelector('.gD[email], .gD');
  const toEls = Array.from(document.querySelectorAll('.g2[email], span[email]'));
  const dateEl = document.querySelector('.g3[title], .g3');
  return {
    ready: true,
    subject: String(subj ? (subj.innerText || subj.textContent) : '').trim(),
    from: String(fromEl ? (fromEl.getAttribute('email') || fromEl.innerText || '') : '').trim(),
    to: toEls.map((el) => el.getAttribute('email') || el.innerText || '').filter(Boolean).join(', '),
    date: String(dateEl ? (dateEl.getAttribute('title') || dateEl.innerText || '') : '').trim(),
    body_text: String(lastBody.innerText || lastBody.textContent || ''),
    body_html: String(lastBody.innerHTML || ''),
    links: links.slice(0, 40),
  };
})()
"""


@dataclass
class VerificationArtifact:
    found: bool = False
    source: str = ""
    message_id: str = ""
    subject: str = ""
    sender: str = ""
    recipient: str = ""
    received_epoch: float = 0.0
    otp_code: str = ""
    verify_url: str = ""
    candidate_codes: list[str] = field(default_factory=list)
    candidate_urls: list[str] = field(default_factory=list)
    error: str = ""

    def to_safe_dict(self) -> dict[str, Any]:
        return {
            "found": self.found,
            "source": self.source,
            "message_id": self.message_id,
            "subject": self.subject[:160],
            "sender": self.sender[:160],
            "recipient": self.recipient[:160],
            "received_epoch": self.received_epoch,
            "has_otp_code": bool(self.otp_code),
            "otp_length": len(self.otp_code) if self.otp_code else 0,
            "has_verify_url": bool(self.verify_url),
            "verify_url_sanitized": sanitize_url_for_log(self.verify_url) if self.verify_url else "",
            "error": self.error,
        }


def load_mail_config(sf_root: Path | None = None) -> dict[str, Any]:
    """Load optional gitignored mail config (`shared/credentials/web-qa-mail.json`)."""
    root = get_sf_root(sf_root)
    cfg_path = ensure_non_project_path(root / "shared" / "credentials" / "web-qa-mail.json", root)
    if not cfg_path.is_file():
        return {}
    try:
        data = json.loads(cfg_path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_mail_config(updates: dict[str, Any], sf_root: Path | None = None) -> Path:
    """Atomically save mail QA config with mode 0600 (gitignored)."""
    root = get_sf_root(sf_root)
    cfg_path = ensure_non_project_path(root / "shared" / "credentials" / "web-qa-mail.json", root)
    cur = load_mail_config(root)
    cur.update({k: v for k, v in updates.items() if v is not None})
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(cur, indent=2, ensure_ascii=False).encode("utf-8") + b"\n"
    tmp = cfg_path.parent / f".{cfg_path.name}.tmp.{os.getpid()}.{time.time_ns()}"
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, cfg_path)
        os.chmod(cfg_path, 0o600)
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return cfg_path


def _html_to_clean_text(raw_html: str) -> str:
    if not raw_html:
        return ""
    cleaned = _STYLE_SCRIPT_RE.sub(" ", raw_html)
    cleaned = re.sub(r"(?i)<(?:br|p|div|tr|li|h[1-6])[^>]*>", "\n", cleaned)
    cleaned = _HTML_TAG_RE.sub(" ", cleaned)
    cleaned = html_lib.unescape(cleaned)
    cleaned = re.sub(r"[ \t]+", " ", cleaned)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned.strip()


def _extract_links_from_html_and_text(body_html: str, body_text: str) -> list[str]:
    urls: list[str] = []
    seen: set[str] = set()

    def _add(u: str) -> None:
        clean = html_lib.unescape(str(u or "").strip()).rstrip(".,;)>]}")
        if not clean.startswith(("http://", "https://")):
            return
        if clean not in seen:
            seen.add(clean)
            urls.append(clean)

    if body_html:
        for m in _HREF_RE.finditer(body_html):
            _add(m.group(1) or m.group(2) or m.group(3) or "")
    if body_text:
        for m in _PLAIN_URL_RE.finditer(body_text):
            _add(m.group(0))
    return urls


def extract_verification_from_email(
    *,
    subject: str = "",
    body_text: str = "",
    body_html: str = "",
    site_host: str = "",
    extra_links: list[str] | None = None,
) -> tuple[str, str, list[str], list[str]]:
    """
    Extract the highest-confidence OTP code and verification/magic link from an email.

    Returns:
        (best_otp_code, best_verify_url, all_candidate_codes, all_candidate_urls)
    """
    combined_text = "\n".join(
        p for p in [subject.strip(), body_text.strip(), _html_to_clean_text(body_html)] if p
    )

    # 1. Extract OTP candidates (avoid years 1990..2035 & obviously noisy numbers)
    candidate_codes: list[str] = []
    seen_codes: set[str] = set()
    for pat in _OTP_CONTEXT_PATTERNS:
        for m in pat.finditer(combined_text):
            raw_code = str(m.group(1) or "").strip()
            normalized = re.sub(r"[\s-]+", "", raw_code)
            if not normalized or len(normalized) < 4 or len(normalized) > 8:
                continue
            # Reject likely calendar years (e.g. 2024..2035) when length is 4
            if len(normalized) == 4 and normalized.isdigit() and 1990 <= int(normalized) <= 2039:
                continue
            # Require at least one digit for alphanumeric codes (avoids plain words like VERIFY)
            if not any(ch.isdigit() for ch in normalized):
                continue
            if normalized not in seen_codes:
                seen_codes.add(normalized)
                candidate_codes.append(normalized)

    # 2. Extract and rank verification / confirmation / magic links
    raw_links = _extract_links_from_html_and_text(body_html, body_text)
    if extra_links:
        for u in extra_links:
            if u and u not in raw_links and str(u).startswith(("http://", "https://")):
                raw_links.append(str(u))

    target_root = ""
    if site_host:
        parts = [p for p in site_host.lower().split(".") if p]
        target_root = ".".join(parts[-2:]) if len(parts) >= 2 else site_host.lower()

    scored_urls: list[tuple[int, str]] = []
    for u in raw_links:
        if _VERIFY_URL_EXCLUDE_RE.search(u):
            continue
        parsed = urlparse(u)
        host = (parsed.hostname or "").lower()
        score = 0
        if target_root and (host == target_root or host.endswith("." + target_root)):
            score += 60
        if _VERIFY_URL_POSITIVE_RE.search(u):
            score += 50
        if parsed.query and re.search(r"(?i)(token|code|key|hash|oob|ticket|sig)=", parsed.query):
            score += 35
        # Avoid bare homepage links (no path or path=='/' with no query)
        if (parsed.path in ("", "/")) and not parsed.query:
            score -= 40
        if score >= 45:
            scored_urls.append((score, u))

    scored_urls.sort(key=lambda pair: pair[0], reverse=True)
    candidate_urls = [u for _, u in scored_urls[:10]]
    best_otp = candidate_codes[0] if candidate_codes else ""
    best_url = candidate_urls[0] if candidate_urls else ""
    return best_otp, best_url, candidate_codes[:8], candidate_urls


def _decode_b64url(raw: str) -> str:
    if not raw:
        return ""
    padded = raw + "=" * (-len(raw) % 4)
    try:
        return base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8", errors="replace")
    except Exception:
        return ""


def _walk_gmail_api_payload(payload: dict[str, Any]) -> tuple[str, str]:
    """Recursively extract (text/plain, text/html) from a Gmail REST API Message payload."""
    plain_parts: list[str] = []
    html_parts: list[str] = []

    def _visit(part: dict[str, Any]) -> None:
        if not isinstance(part, dict):
            return
        mime = str(part.get("mimeType") or "").lower()
        body = part.get("body") or {}
        data = str(body.get("data") or "")
        if data:
            decoded = _decode_b64url(data)
            if mime == "text/plain":
                plain_parts.append(decoded)
            elif mime == "text/html":
                html_parts.append(decoded)
            elif not plain_parts and not html_parts:
                plain_parts.append(decoded)
        for sub in part.get("parts") or []:
            _visit(sub)

    _visit(payload)
    return "\n".join(plain_parts), "\n".join(html_parts)


def _gmail_header(headers: list[dict[str, Any]], name: str) -> str:
    target = name.lower()
    for h in headers or []:
        if isinstance(h, dict) and str(h.get("name") or "").lower() == target:
            return str(h.get("value") or "")
    return ""


def detect_gmail_cli_account(gmail_account: str | None = None, timeout: float = 8.0) -> dict[str, Any]:
    """Check if bare `gmail` plugin CLI is available & return signed-in primary email."""
    bin_path = shutil.which("gmail")
    if not bin_path:
        return {"available": False, "email": "", "reason": "gmail_cli_not_on_path"}
    env = dict(os.environ)
    if gmail_account:
        env["AGY_ACCOUNT"] = gmail_account.strip()
    try:
        res = subprocess.run(
            ["gmail", "readonly", "sendas", "--json"],
            capture_output=True,
            text=True,
            timeout=timeout,
            env=env,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return {"available": False, "email": "", "reason": str(exc)}
    if res.returncode != 0:
        err = (res.stderr or res.stdout or "").strip()[:240]
        return {"available": False, "email": "", "reason": err or f"exit_{res.returncode}"}
    try:
        rows = json.loads(res.stdout or "[]")
    except ValueError:
        return {"available": True, "email": "", "reason": "invalid_json"}
    primary = ""
    if isinstance(rows, list):
        for r in rows:
            if isinstance(r, dict) and r.get("isPrimary") and r.get("sendAsEmail"):
                primary = str(r["sendAsEmail"]).strip()
                break
        if not primary and rows and isinstance(rows[0], dict):
            primary = str(rows[0].get("sendAsEmail") or "").strip()
    return {"available": True, "email": primary, "binary": bin_path}


def _build_search_queries(recipient_email: str, site_host: str) -> list[str]:
    queries: list[str] = []
    if recipient_email:
        queries.append(f"to:{recipient_email} newer_than:1d")
    if site_host:
        parts = [p for p in site_host.lower().split(".") if p]
        root = ".".join(parts[-2:]) if len(parts) >= 2 else site_host.lower()
        brand = parts[-2] if len(parts) >= 2 else site_host.lower()
        queries.append(f"({root} OR {brand}) newer_than:1d")
    queries.append("(verify OR verification OR OTP OR confirm OR code OR \"xác minh\" OR \"mã xác\") newer_than:1d")
    return queries


def _poll_gmail_cli_once(
    *,
    recipient_email: str,
    site_host: str,
    since_epoch: float,
    gmail_account: str | None = None,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> VerificationArtifact | None:
    env = dict(os.environ)
    if gmail_account:
        env["AGY_ACCOUNT"] = gmail_account.strip()

    recip_lower = recipient_email.strip().lower()
    base_recip = ""
    if "@" in recip_lower:
        loc, _, dom = recip_lower.partition("@")
        base_recip = f"{loc.split('+', 1)[0]}@{dom}"

    for query in _build_search_queries(recipient_email, site_host):
        try:
            res = runner(
                ["gmail", "readonly", "read", query, "--max", "5", "--json"],
                capture_output=True,
                text=True,
                timeout=15.0,
                env=env,
            )
        except (OSError, subprocess.SubprocessError):
            return None
        if res.returncode != 0:
            return None
        try:
            messages = json.loads(res.stdout or "[]")
        except ValueError:
            continue
        if not isinstance(messages, list) or not messages:
            continue

        # Sort newest first by internalDate
        messages.sort(key=lambda m: int(m.get("internalDate") or 0) if isinstance(m, dict) else 0, reverse=True)
        for msg in messages:
            if not isinstance(msg, dict):
                continue
            internal_ms = int(msg.get("internalDate") or 0)
            msg_epoch = internal_ms / 1000.0 if internal_ms else 0.0
            if since_epoch > 0 and msg_epoch > 0 and msg_epoch < (since_epoch - 45.0):
                continue

            payload = msg.get("payload") or {}
            headers = payload.get("headers") or []
            subject = _gmail_header(headers, "Subject")
            sender = _gmail_header(headers, "From")
            to_hdr = _gmail_header(headers, "To")
            delivered_to = _gmail_header(headers, "Delivered-To")
            orig_to = _gmail_header(headers, "X-Original-To")
            all_to = f"{to_hdr} {delivered_to} {orig_to}".lower()

            # If searching with plus-addressed email, strongly prefer exact recipient match
            if "+" in recip_lower and recip_lower not in all_to and query.startswith("to:"):
                continue
            if recip_lower and recip_lower not in all_to and base_recip and base_recip not in all_to:
                continue

            plain, html_body = _walk_gmail_api_payload(payload)
            if not plain and not html_body:
                plain = str(msg.get("snippet") or "")

            otp, vurl, codes, urls = extract_verification_from_email(
                subject=subject,
                body_text=plain,
                body_html=html_body,
                site_host=site_host,
            )
            if otp or vurl:
                return VerificationArtifact(
                    found=True,
                    source="gmail-cli",
                    message_id=str(msg.get("id") or ""),
                    subject=subject,
                    sender=sender,
                    recipient=to_hdr or delivered_to or recipient_email,
                    received_epoch=msg_epoch,
                    otp_code=otp,
                    verify_url=vurl,
                    candidate_codes=codes,
                    candidate_urls=urls,
                )
    return None


def _decode_mime_header(raw: str) -> str:
    if not raw:
        return ""
    parts = []
    for text, enc in email.header.decode_header(raw):
        if isinstance(text, bytes):
            parts.append(text.decode(enc or "utf-8", errors="replace"))
        else:
            parts.append(str(text))
    return "".join(parts)


def _poll_imap_once(
    *,
    recipient_email: str,
    site_host: str,
    since_epoch: float,
    imap_email: str,
    imap_password: str,
    imap_host: str = "imap.gmail.com",
    imap_port: int = 993,
) -> VerificationArtifact | None:
    if not imap_email or not imap_password:
        return None
    recip_lower = recipient_email.strip().lower()
    conn: imaplib.IMAP4_SSL | None = None
    try:
        conn = imaplib.IMAP4_SSL(imap_host, int(imap_port))
        conn.login(imap_email, imap_password)
        conn.select("INBOX", readonly=True)
        # Fetch newest 15 UIDs in INBOX
        typ, data = conn.search(None, "ALL")
        if typ != "OK" or not data or not data[0]:
            return None
        ids = data[0].split()[-15:]
        for msg_num in reversed(ids):
            typ2, fetched = conn.fetch(msg_num, "(RFC822)")
            if typ2 != "OK" or not fetched or not isinstance(fetched[0], tuple):
                continue
            raw_bytes = fetched[0][1]
            parsed = email.message_from_bytes(raw_bytes)
            date_hdr = parsed.get("Date", "")
            msg_epoch = 0.0
            try:
                dt = email.utils.parsedate_to_datetime(date_hdr)
                if dt is not None:
                    msg_epoch = dt.timestamp()
            except Exception:
                pass
            if since_epoch > 0 and msg_epoch > 0 and msg_epoch < (since_epoch - 60.0):
                continue

            to_all = " ".join(
                str(parsed.get(h, "") or "") for h in ("To", "Delivered-To", "X-Original-To")
            ).lower()
            if recip_lower and recip_lower not in to_all:
                continue

            subject = _decode_mime_header(str(parsed.get("Subject", "")))
            sender = _decode_mime_header(str(parsed.get("From", "")))
            plain_parts: list[str] = []
            html_parts: list[str] = []
            if parsed.is_multipart():
                for part in parsed.walk():
                    ctype = (part.get_content_type() or "").lower()
                    if ctype not in ("text/plain", "text/html"):
                        continue
                    payload = part.get_payload(decode=True)
                    if not payload:
                        continue
                    charset = part.get_content_charset() or "utf-8"
                    txt = payload.decode(charset, errors="replace")
                    if ctype == "text/plain":
                        plain_parts.append(txt)
                    else:
                        html_parts.append(txt)
            else:
                payload = parsed.get_payload(decode=True)
                if payload:
                    txt = payload.decode(parsed.get_content_charset() or "utf-8", errors="replace")
                    if (parsed.get_content_type() or "").lower() == "text/html":
                        html_parts.append(txt)
                    else:
                        plain_parts.append(txt)

            otp, vurl, codes, urls = extract_verification_from_email(
                subject=subject,
                body_text="\n".join(plain_parts),
                body_html="\n".join(html_parts),
                site_host=site_host,
            )
            if otp or vurl:
                return VerificationArtifact(
                    found=True,
                    source="imap",
                    message_id=str(parsed.get("Message-ID") or msg_num.decode("ascii", errors="ignore")),
                    subject=subject,
                    sender=sender,
                    recipient=str(parsed.get("To") or recipient_email),
                    received_epoch=msg_epoch,
                    otp_code=otp,
                    verify_url=vurl,
                    candidate_codes=codes,
                    candidate_urls=urls,
                )
    except Exception:
        return None
    finally:
        if conn is not None:
            try:
                conn.logout()
            except Exception:
                pass
    return None


def _poll_chrome_gmail_once(
    *,
    driver: Any,
    recipient_email: str,
    site_host: str,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> VerificationArtifact | None:
    """Read newest matching verification email via a temporary Chrome CDP tab on mail.google.com."""
    if driver is None or not hasattr(driver, "open_auxiliary_tab"):
        return None

    queries = _build_search_queries(recipient_email, site_host)
    primary_query = queries[0]
    search_url = f"https://mail.google.com/mail/u/0/#search/{quote(primary_query, safe='')}"

    try:
        with driver.open_auxiliary_tab(search_url) as gmail_tab:
            gmail_tab.wait_ready(timeout=12.0)
            sleep_fn(1.5)
            probe = gmail_tab.eval_js(CHROME_GMAIL_SEARCH_EXTRACT_JS)
            if not isinstance(probe, dict) or probe.get("status") != "ready":
                return None

            if int(probe.get("row_count") or 0) == 0 and len(queries) > 1:
                fallback_url = f"https://mail.google.com/mail/u/0/#search/{quote(queries[1], safe='')}"
                gmail_tab.goto(fallback_url)
                sleep_fn(1.5)
                probe = gmail_tab.eval_js(CHROME_GMAIL_SEARCH_EXTRACT_JS)
                if not isinstance(probe, dict) or int(probe.get("row_count") or 0) == 0:
                    return None

            clicked = gmail_tab.eval_js(CHROME_GMAIL_CLICK_FIRST_ROW_JS)
            if not isinstance(clicked, dict) or not clicked.get("ok"):
                return None
            sleep_fn(1.2)
            msg_data = gmail_tab.eval_js(CHROME_GMAIL_READ_OPEN_MESSAGE_JS)
            if not isinstance(msg_data, dict) or not msg_data.get("ready"):
                return None

            links = [
                str(l.get("href") or "")
                for l in (msg_data.get("links") or [])
                if isinstance(l, dict) and l.get("href")
            ]
            otp, vurl, codes, urls = extract_verification_from_email(
                subject=str(msg_data.get("subject") or ""),
                body_text=str(msg_data.get("body_text") or ""),
                body_html=str(msg_data.get("body_html") or ""),
                site_host=site_host,
                extra_links=links,
            )
            if otp or vurl:
                return VerificationArtifact(
                    found=True,
                    source="chrome-gmail",
                    subject=str(msg_data.get("subject") or ""),
                    sender=str(msg_data.get("from") or ""),
                    recipient=str(msg_data.get("to") or recipient_email),
                    received_epoch=time.time(),
                    otp_code=otp,
                    verify_url=vurl,
                    candidate_codes=codes,
                    candidate_urls=urls,
                )
    except Exception:
        return None
    return None


def _detect_sf_gmail_connector(sf_root: Path, gmail_account: str | None = None) -> dict[str, Any]:
    """Read non-secret account email & local OAuth2 availability from SoftwareFactory's gmail_mcp config."""
    cfg_path = Path(sf_root).resolve() / "dashboard" / "data" / "tool-connectors-config.json"
    if not cfg_path.is_file():
        return {"configured": False, "oauth_ready": False, "email": ""}
    try:
        raw = json.loads(cfg_path.read_text(encoding="utf-8"))
        ccfg = ((raw.get("connectors") or {}).get("gmail_mcp")) if isinstance(raw, dict) else None
        if not isinstance(ccfg, dict):
            return {"configured": False, "oauth_ready": False, "email": ""}
        profiles = [p for p in (ccfg.get("profiles") or []) if isinstance(p, dict) and bool(p.get("enabled", True))]
        if not profiles:
            return {"configured": False, "oauth_ready": False, "email": ""}
        default_id = str(ccfg.get("default_profile_id") or "")
        want = str(gmail_account or "").strip().lower()

        def _prof_email(p: dict[str, Any]) -> str:
            pe = p.get("env_overrides") if isinstance(p.get("env_overrides"), dict) else {}
            return str(p.get("identity") or pe.get("GMAIL_EMAIL") or "").strip()

        def _has_local_oauth(p: dict[str, Any]) -> bool:
            pe = p.get("env_overrides") if isinstance(p.get("env_overrides"), dict) else {}
            rt = str(pe.get("GMAIL_REFRESH_TOKEN") or "").strip()
            at = str(pe.get("GMAIL_ACCESS_TOKEN") or "").strip()
            return bool((rt and rt != "••••••••") or (at and at != "••••••••"))

        chosen = None
        if want:
            for p in profiles:
                if want in {str(p.get("id") or "").lower(), _prof_email(p).lower(), str(p.get("label") or "").lower()}:
                    chosen = p
                    break
        if chosen is None and default_id:
            chosen = next((p for p in profiles if str(p.get("id") or "") == default_id), None)
        if chosen is None:
            chosen = next((p for p in profiles if _has_local_oauth(p)), None) or profiles[0]
        em = _prof_email(chosen)
        return {
            "configured": bool(em),
            "oauth_ready": _has_local_oauth(chosen),
            "email": em,
            "profile_id": str(chosen.get("id") or ""),
        }
    except Exception:
        return {"configured": False, "oauth_ready": False, "email": ""}


def _poll_sf_gmail_oauth_once(
    *,
    sf_root: Path,
    recipient_email: str,
    site_host: str,
    since_epoch: float,
    gmail_account: str | None = None,
) -> VerificationArtifact | None:
    """Read-only verification email poller using SoftwareFactory's local OAuth2 gmail_mcp module."""
    info = _detect_sf_gmail_connector(sf_root, gmail_account)
    if not info.get("oauth_ready"):
        return None
    mcp_dir = Path(sf_root).resolve() / "dashboard" / "mcp_servers"
    if not (mcp_dir / "gmail_mcp.py").is_file():
        return None
    import sys

    if str(mcp_dir) not in sys.path:
        sys.path.insert(0, str(mcp_dir))
    try:
        import gmail_mcp as gm  # type: ignore[import-not-found]
    except Exception:
        return None

    recip_lower = recipient_email.strip().lower()
    base_recip = ""
    if "@" in recip_lower:
        loc, _, dom = recip_lower.partition("@")
        base_recip = f"{loc.split('+', 1)[0]}@{dom}"

    acct_arg = gmail_account or info.get("email") or info.get("profile_id") or ""
    for query in _build_search_queries(recipient_email, site_host):
        try:
            ctx = gm._resolve_account_context(acct_arg)
            listing = gm._gmail_api_call(ctx, "GET", "/messages", query=[("maxResults", "5"), ("q", query)])
        except Exception:
            return None
        raw_msgs = listing.get("messages") or []
        if not isinstance(raw_msgs, list) or not raw_msgs:
            continue
        for item in raw_msgs[:5]:
            mid = str((item or {}).get("id") or "")
            if not mid:
                continue
            try:
                msg = gm._gmail_api_call(ctx, "GET", f"/messages/{quote(mid, safe='')}", query={"format": "full"})
            except Exception:
                continue
            internal_ms = int(msg.get("internalDate") or 0)
            msg_epoch = internal_ms / 1000.0 if internal_ms else 0.0
            if since_epoch > 0 and msg_epoch > 0 and msg_epoch < (since_epoch - 45.0):
                continue
            payload = msg.get("payload") or {}
            headers = payload.get("headers") or []
            subject = _gmail_header(headers, "Subject")
            sender = _gmail_header(headers, "From")
            to_hdr = _gmail_header(headers, "To")
            delivered_to = _gmail_header(headers, "Delivered-To")
            orig_to = _gmail_header(headers, "X-Original-To")
            all_to = f"{to_hdr} {delivered_to} {orig_to}".lower()
            if "+" in recip_lower and recip_lower not in all_to and query.startswith("to:"):
                continue
            if recip_lower and recip_lower not in all_to and base_recip and base_recip not in all_to:
                continue
            plain, html_body = _walk_gmail_api_payload(payload)
            if not plain and not html_body:
                plain = str(msg.get("snippet") or "")
            otp, vurl, codes, urls = extract_verification_from_email(
                subject=subject,
                body_text=plain,
                body_html=html_body,
                site_host=site_host,
            )
            if otp or vurl:
                return VerificationArtifact(
                    found=True,
                    source="sf-gmail-oauth",
                    message_id=mid,
                    subject=subject,
                    sender=sender,
                    recipient=to_hdr or delivered_to or recipient_email,
                    received_epoch=msg_epoch,
                    otp_code=otp,
                    verify_url=vurl,
                    candidate_codes=codes,
                    candidate_urls=urls,
                )
    return None


class GmailVerificationFetcher:
    """High-level poller coordinating `sf-gmail-oauth`, `gmail-cli`, `imap`, and `chrome-gmail` backends."""

    def __init__(
        self,
        *,
        mail_source: str = "auto",
        gmail_account: str | None = None,
        sf_root: Path | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
        log_fn: Callable[[str], None] | None = None,
    ):
        self.sf_root = get_sf_root(sf_root)
        self.mail_source = (mail_source or "auto").strip().lower()
        self.gmail_account = gmail_account.strip() if gmail_account else None
        self._sleep = sleep_fn
        self._log = log_fn or (lambda _: None)
        self._mail_cfg = load_mail_config(self.sf_root)

    def resolve_default_email_base(self) -> str:
        """Resolve Gmail base address for plus-addressing without requiring manual typing every run."""
        env_base = os.environ.get("SF_WEBQA_EMAIL_BASE", "").strip()
        if env_base and "@" in env_base:
            return env_base
        if self.gmail_account and "@" in self.gmail_account:
            return self.gmail_account
        cfg_email = str(self._mail_cfg.get("gmail_email") or self._mail_cfg.get("imap_email") or "").strip()
        if cfg_email and "@" in cfg_email:
            return cfg_email
        sf_gm = _detect_sf_gmail_connector(self.sf_root, self.gmail_account)
        if sf_gm.get("email") and "@" in str(sf_gm["email"]):
            return str(sf_gm["email"])
        cli_info = detect_gmail_cli_account(self.gmail_account)
        if cli_info.get("available") and cli_info.get("email"):
            return str(cli_info["email"])
        return ""

    def get_capabilities(self) -> dict[str, Any]:
        cli_info = detect_gmail_cli_account(self.gmail_account)
        sf_gm = _detect_sf_gmail_connector(self.sf_root, self.gmail_account)
        imap_email = os.environ.get("SF_WEBQA_IMAP_EMAIL") or str(self._mail_cfg.get("imap_email") or "")
        imap_pwd = os.environ.get("SF_WEBQA_IMAP_APP_PASSWORD") or str(self._mail_cfg.get("imap_app_password") or "")
        return {
            "mail_source": self.mail_source,
            "default_email_base": self.resolve_default_email_base(),
            "sf_gmail_oauth": {
                "configured": bool(sf_gm.get("configured")),
                "oauth_ready": bool(sf_gm.get("oauth_ready")),
                "email": sf_gm.get("email", ""),
            },
            "gmail_cli": {
                "available": bool(cli_info.get("available")),
                "email": cli_info.get("email", ""),
            },
            "imap": {
                "configured": bool(imap_email and imap_pwd),
                "email": imap_email if (imap_email and imap_pwd) else "",
            },
            "chrome_gmail": {
                "supported": True,
                "saved_profile": str(self._mail_cfg.get("chrome_gmail_profile") or ""),
            },
        }

    def _ordered_backends(self) -> list[str]:
        if self.mail_source in ("sf-gmail-oauth", "gmail-cli", "imap", "chrome-gmail"):
            return [self.mail_source]
        return ["sf-gmail-oauth", "gmail-cli", "imap", "chrome-gmail"]

    def poll_once(
        self,
        *,
        recipient_email: str,
        site_host: str = "",
        since_epoch: float = 0.0,
        driver: Any = None,
    ) -> VerificationArtifact | None:
        imap_email = os.environ.get("SF_WEBQA_IMAP_EMAIL") or str(self._mail_cfg.get("imap_email") or "")
        imap_pwd = os.environ.get("SF_WEBQA_IMAP_APP_PASSWORD") or str(self._mail_cfg.get("imap_app_password") or "")
        imap_host = os.environ.get("SF_WEBQA_IMAP_HOST") or str(self._mail_cfg.get("imap_host") or "imap.gmail.com")

        for backend in self._ordered_backends():
            if backend == "sf-gmail-oauth":
                art = _poll_sf_gmail_oauth_once(
                    sf_root=self.sf_root,
                    recipient_email=recipient_email,
                    site_host=site_host,
                    since_epoch=since_epoch,
                    gmail_account=self.gmail_account,
                )
                if art and art.found:
                    return art
            elif backend == "gmail-cli":
                if shutil.which("gmail"):
                    art = _poll_gmail_cli_once(
                        recipient_email=recipient_email,
                        site_host=site_host,
                        since_epoch=since_epoch,
                        gmail_account=self.gmail_account,
                    )
                    if art and art.found:
                        return art
            elif backend == "imap":
                if imap_email and imap_pwd:
                    art = _poll_imap_once(
                        recipient_email=recipient_email,
                        site_host=site_host,
                        since_epoch=since_epoch,
                        imap_email=imap_email,
                        imap_password=imap_pwd,
                        imap_host=imap_host,
                    )
                    if art and art.found:
                        return art
            elif backend == "chrome-gmail":
                if driver is not None:
                    art = _poll_chrome_gmail_once(
                        driver=driver,
                        recipient_email=recipient_email,
                        site_host=site_host,
                        sleep_fn=self._sleep,
                    )
                    if art and art.found:
                        return art
        return None

    def wait_for_verification_email(
        self,
        *,
        recipient_email: str,
        site_host: str = "",
        since_epoch: float = 0.0,
        timeout: float = 90.0,
        poll_interval: float = 4.0,
        driver: Any = None,
    ) -> VerificationArtifact:
        """Poll Gmail until an OTP code or verification link arrives (or timeout)."""
        deadline = time.monotonic() + max(1.0, float(timeout))
        attempt = 0
        while True:
            attempt += 1
            art = self.poll_once(
                recipient_email=recipient_email,
                site_host=site_host,
                since_epoch=since_epoch,
                driver=driver,
            )
            if art and art.found:
                return art
            if time.monotonic() >= deadline:
                return VerificationArtifact(
                    found=False,
                    source=",".join(self._ordered_backends()),
                    recipient=recipient_email,
                    error=f"No verification email/OTP arrived for {recipient_email} within {int(timeout)}s ({attempt} polls).",
                )
            self._log(
                f"[mail] Waiting for verification email to {recipient_email} "
                f"(attempt {attempt}, backends={self._ordered_backends()})..."
            )
            self._sleep(max(0.5, float(poll_interval)))
