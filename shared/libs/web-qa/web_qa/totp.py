#!/usr/bin/env python3
"""
Zero-Dependency RFC 6238 TOTP & Black-Box 2FA Setup DOM Inspector.
==================================================================
Supports standard authenticator-app TOTP codes (Google Authenticator, 1Password,
Bitwarden, Apple Passwords, Authy, etc.) using Python 3 stdlib only.

Security invariants:
  - Computes codes strictly offline from the caller/vault-supplied test account
    secret; NEVER sends secrets to external services and NEVER bypasses CAPTCHA
    or third-party/owner 2FA without an explicit test-account secret.
  - NEVER embeds raw TOTP secrets, `otpauth://` URIs, or generated OTP digits in
    exception messages or `to_safe_dict()` output.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import re
import struct
import time
from dataclasses import dataclass
from typing import Any, Callable
from urllib.parse import parse_qs, unquote, urlparse

SUPPORTED_TOTP_ALGORITHMS: dict[str, Any] = {
    "SHA1": hashlib.sha1,
    "SHA256": hashlib.sha256,
    "SHA512": hashlib.sha512,
}

_BASE32_STRICT_RE = re.compile(r"^[A-Z2-7]+$")
_OTPAUTH_URI_RE = re.compile(r"otpauth://totp/[^\s\"'<>]+", flags=re.IGNORECASE)
_BASE32_CANDIDATE_RE = re.compile(
    r"(?<![A-Za-z0-9])("
    r"[A-Z2-7]{16,128}=*"
    r"|[A-Z2-7]{4}(?:[ -][A-Z2-7]{4}){3,31}(?:[ -][A-Z2-7]{1,4})?=*"
    r")(?![A-Za-z0-9])"
)


@dataclass(frozen=True)
class TotpConfig:
    secret: str  # Normalized uppercase Base32 without spaces, hyphens, or trailing '='
    digits: int = 6
    period: int = 30
    algorithm: str = "SHA1"
    issuer: str = ""
    label: str = ""

    def formatted_secret(self, sep: str = " ") -> str:
        return sep.join(self.secret[i : i + 4] for i in range(0, len(self.secret), 4))

    def to_safe_dict(self) -> dict[str, Any]:
        return {
            "has_secret": True,
            "secret_length": len(self.secret),
            "digits": self.digits,
            "period": self.period,
            "algorithm": self.algorithm,
            "issuer": self.issuer,
        }


@dataclass(frozen=True)
class TotpCode:
    code: str
    counter: int
    remaining_seconds: float
    period: int
    digits: int
    algorithm: str


def normalize_totp_secret(raw: str) -> str:
    """Validate and normalize a Base32 TOTP secret (never echoes raw secret on error)."""
    cleaned = re.sub(r"[\s-]+", "", str(raw or "")).upper().rstrip("=")
    if len(cleaned) < 16 or len(cleaned) > 256:
        raise ValueError("Invalid TOTP secret length (expected 16-256 Base32 characters).")
    if not _BASE32_STRICT_RE.match(cleaned):
        raise ValueError("Invalid TOTP secret characters (expected Base32 A-Z, 2-7).")
    padded = cleaned + "=" * ((8 - len(cleaned) % 8) % 8)
    try:
        decoded = base64.b32decode(padded, casefold=True)
    except Exception as exc:
        raise ValueError("Invalid Base32 TOTP secret encoding.") from exc
    if len(decoded) < 10:
        raise ValueError("Decoded TOTP secret key is too short (expected >= 10 bytes).")
    return cleaned


def parse_totp_config(
    secret_or_uri: str | TotpConfig,
    *,
    digits: int | None = None,
    period: int | None = None,
    algorithm: str | None = None,
) -> TotpConfig:
    """Parse either a raw Base32 secret or an `otpauth://totp/...` URI into a TotpConfig."""
    if isinstance(secret_or_uri, TotpConfig):
        cfg = secret_or_uri
        eff_digits = cfg.digits if digits is None else int(digits)
        eff_period = cfg.period if period is None else int(period)
        eff_algo = (cfg.algorithm if algorithm is None else str(algorithm)).strip().upper()
        _validate_totp_params(eff_digits, eff_period, eff_algo)
        return TotpConfig(
            secret=cfg.secret,
            digits=eff_digits,
            period=eff_period,
            algorithm=eff_algo,
            issuer=cfg.issuer,
            label=cfg.label,
        )

    raw = str(secret_or_uri or "").strip()
    if not raw or raw == "<REDACTED>":
        raise ValueError("TOTP secret is missing or redacted.")

    eff_digits = 6
    eff_period = 30
    eff_algo = "SHA1"
    issuer = ""
    label = ""

    if raw.lower().startswith("otpauth://"):
        parsed = urlparse(raw)
        otp_type = (parsed.netloc or "").strip().lower()
        if otp_type != "totp":
            raise ValueError(f"Unsupported otpauth type {otp_type!r}; only 'totp' is supported.")
        params = parse_qs(parsed.query, keep_blank_values=False)
        raw_secret = (params.get("secret") or [""])[0]
        secret = normalize_totp_secret(raw_secret)
        if params.get("digits"):
            try:
                eff_digits = int(params["digits"][0])
            except ValueError as exc:
                raise ValueError("Invalid TOTP digits parameter in otpauth URI.") from exc
        if params.get("period"):
            try:
                eff_period = int(params["period"][0])
            except ValueError as exc:
                raise ValueError("Invalid TOTP period parameter in otpauth URI.") from exc
        if params.get("algorithm"):
            eff_algo = str(params["algorithm"][0]).strip().upper()
        if params.get("issuer"):
            issuer = str(params["issuer"][0]).strip()[:120]
        label = unquote((parsed.path or "").lstrip("/")).strip()[:160]
        if not issuer and ":" in label:
            issuer = label.split(":", 1)[0].strip()[:120]
    else:
        secret = normalize_totp_secret(raw)

    if digits is not None:
        eff_digits = int(digits)
    if period is not None:
        eff_period = int(period)
    if algorithm is not None:
        eff_algo = str(algorithm).strip().upper()

    _validate_totp_params(eff_digits, eff_period, eff_algo)
    return TotpConfig(
        secret=secret,
        digits=eff_digits,
        period=eff_period,
        algorithm=eff_algo,
        issuer=issuer,
        label=label,
    )


def _validate_totp_params(digits: int, period: int, algorithm: str) -> None:
    if digits not in (6, 7, 8):
        raise ValueError("TOTP digits must be 6, 7, or 8.")
    if period < 5 or period > 300:
        raise ValueError("TOTP period must be between 5 and 300 seconds.")
    if algorithm not in SUPPORTED_TOTP_ALGORITHMS:
        raise ValueError(f"Unsupported TOTP algorithm {algorithm!r}; expected SHA1, SHA256, or SHA512.")


def is_default_totp_config(cfg: TotpConfig) -> bool:
    return cfg.digits == 6 and cfg.period == 30 and cfg.algorithm == "SHA1"


def redaction_variants(secret_or_uri: str | None) -> list[str]:
    """Return string variants of a TOTP secret/URI to register for secret redaction."""
    raw = str(secret_or_uri or "").strip()
    if not raw or raw == "<REDACTED>":
        return []
    out: list[str] = []

    def _add(val: str) -> None:
        v = val.strip()
        if v and len(v) >= 8 and v not in out:
            out.append(v)

    _add(raw)
    try:
        cfg = parse_totp_config(raw)
        _add(cfg.secret)
        _add(cfg.secret.lower())
        _add(cfg.formatted_secret(" "))
        _add(cfg.formatted_secret("-"))
    except ValueError:
        pass
    return out


def generate_totp(
    secret_or_uri: str | TotpConfig,
    *,
    for_time: float | None = None,
    digits: int | None = None,
    period: int | None = None,
    algorithm: str | None = None,
) -> TotpCode:
    """Compute a standard RFC 6238 TOTP code for the given Unix timestamp (defaults to now)."""
    cfg = parse_totp_config(secret_or_uri, digits=digits, period=period, algorithm=algorithm)
    now = time.time() if for_time is None else float(for_time)
    padded = cfg.secret + "=" * ((8 - len(cfg.secret) % 8) % 8)
    key = base64.b32decode(padded, casefold=True)
    counter = int(now // cfg.period)
    remaining = cfg.period - (now % cfg.period)
    msg = struct.pack(">Q", counter)
    digest_fn = SUPPORTED_TOTP_ALGORITHMS[cfg.algorithm]
    digest = hmac.new(key, msg, digest_fn).digest()
    offset = digest[-1] & 0x0F
    code_int = (struct.unpack(">I", digest[offset : offset + 4])[0] & 0x7FFFFFFF) % (10 ** cfg.digits)
    return TotpCode(
        code=str(code_int).zfill(cfg.digits),
        counter=counter,
        remaining_seconds=remaining,
        period=cfg.period,
        digits=cfg.digits,
        algorithm=cfg.algorithm,
    )


def wait_and_generate_totp(
    secret_or_uri: str | TotpConfig,
    *,
    min_remaining_seconds: float = 6.0,
    exclude_counter: int | None = None,
    now_fn: Callable[[], float] | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    max_wait_seconds: float = 65.0,
) -> TotpCode:
    """Generate a TOTP code with enough remaining lifetime and optional fresh-step guard."""
    cfg = parse_totp_config(secret_or_uri)
    clock = time.time if now_fn is None else now_fn
    safe_min = max(0.5, min(float(min_remaining_seconds), cfg.period * 0.5))
    budget = max(0.0, float(max_wait_seconds))
    waited = 0.0
    last_res: TotpCode | None = None

    for _ in range(5):
        res = generate_totp(cfg, for_time=float(clock()))
        last_res = res
        step_ok = exclude_counter is None or res.counter > int(exclude_counter)
        time_ok = res.remaining_seconds >= safe_min
        if step_ok and time_ok:
            return res
        need_wait = max(0.25, res.remaining_seconds + 0.5)
        if waited + need_wait > budget:
            return res
        sleep_fn(need_wait)
        waited += need_wait

    assert last_res is not None
    return last_res


def extract_totp_secret_from_text(text: str) -> str | None:
    """Extract a valid `otpauth://totp/...` URI or manual Base32 secret from arbitrary text."""
    raw = str(text or "")
    if not raw.strip():
        return None

    for match in _OTPAUTH_URI_RE.finditer(raw):
        uri = match.group(0).rstrip(".,;)")
        try:
            parse_totp_config(uri)
            return uri
        except ValueError:
            continue

    for match in _BASE32_CANDIDATE_RE.finditer(raw):
        cand = match.group(1)
        try:
            norm = normalize_totp_secret(cand)
        except ValueError:
            continue
        # Reject plain uppercase words/constants (e.g. AUTHENTICATORAPP or OPEN YOUR APP!)
        if len(set(norm)) < 6:
            continue
        has_digit = any(ch in "234567" for ch in norm)
        if not has_digit and (" " in cand or len(norm) < 28):
            continue
        return norm

    return None


# Read-only DOM inspector for generic 2FA / Authenticator-app setup & security pages.
# Returns discovered triggers, QR/secret presence, and CSS selectors to blur before screenshots.
INSPECT_TOTP_SETUP_JS = r"""
(() => {
  const norm = (s) => String(s || '').replace(/\s+/g, ' ').trim();
  const lower = (s) => norm(s).toLowerCase();

  function cssEscape(id) {
    if (window.CSS && typeof window.CSS.escape === 'function') return window.CSS.escape(id);
    return String(id).replace(/[^a-zA-Z0-9_-]/g, '\\$&');
  }

  function isVisible(el) {
    if (!el || el.nodeType !== 1 || el.hidden) return false;
    const st = window.getComputedStyle(el);
    if (!st || st.display === 'none' || st.visibility === 'hidden' || parseFloat(st.opacity || '1') === 0) return false;
    const r = el.getBoundingClientRect();
    return r.width > 0 && r.height > 0;
  }

  function isInsideModal(el) {
    return Boolean(el && el.closest && el.closest('[role="dialog"], [aria-modal="true"], dialog[open]'));
  }

  function buildSelector(el) {
    if (!el || el.nodeType !== 1) return '';
    if (el.id) {
      const s = `#${cssEscape(el.id)}`;
      try { if (document.querySelectorAll(s).length === 1) return s; } catch (_) {}
    }
    const testId = el.getAttribute('data-testid');
    if (testId) {
      const s = `[data-testid="${testId.replace(/"/g, '\\"')}"]`;
      try { if (document.querySelectorAll(s).length === 1) return s; } catch (_) {}
    }
    const tag = el.tagName.toLowerCase();
    const aria = el.getAttribute('aria-label');
    if (aria && aria.length <= 80) {
      const s = `${tag}[aria-label="${aria.replace(/"/g, '\\"')}"]`;
      try { if (document.querySelectorAll(s).length === 1) return s; } catch (_) {}
    }
    const parts = [];
    let cur = el;
    for (let depth = 0; cur && cur.nodeType === 1 && depth < 6; depth++) {
      const t = cur.tagName.toLowerCase();
      if (cur.id) {
        parts.unshift(`#${cssEscape(cur.id)}`);
        break;
      }
      const parent = cur.parentElement;
      if (!parent) { parts.unshift(t); break; }
      const sibs = Array.from(parent.children).filter((c) => c.tagName === cur.tagName);
      parts.unshift(sibs.length > 1 ? `${t}:nth-of-type(${sibs.indexOf(cur) + 1})` : t);
      const joined = parts.join(' > ');
      try { if (document.querySelectorAll(joined).length === 1) return joined; } catch (_) {}
      cur = parent;
    }
    return parts.join(' > ');
  }

  const openModals = Array.from(document.querySelectorAll('[role="dialog"], [aria-modal="true"], dialog[open]')).filter(isVisible);
  const hasOpenModal = openModals.length > 0;
  const activeScope = hasOpenModal ? openModals[openModals.length - 1] : document.body;

  const RE_2FA_CONTEXT = /\b(2fa|two[- ]?factor|2[- ]?step|mfa|multi[- ]?factor|totp|authenticator(\s*app)?)\b|xác\s*thực\s*(hai|2|đa)\s*(lớp|yếu\s*tố|bước)|ứng\s*dụng\s*xác\s*thực/i;
  const RE_SETUP_BTN = /\b(set\s*up|setup|enable|activate|turn\s*on|add|configure|enroll)\b.*(2fa|two[- ]?factor|2[- ]?step|mfa|totp|authenticator)|(thiết\s*lập|bật|kích\s*hoạt|cài\s*đặt|thêm)\s*(xác\s*thực\s*(hai|2)\s*lớp|2fa|authenticator|ứng\s*dụng\s*xác\s*thực)/i;
  const RE_DISABLE_BTN = /\b(disable|turn\s*off|remove|deactivate)\b.*(2fa|two[- ]?factor|mfa|totp|authenticator)|(tắt|vô\s*hiệu|gỡ|hủy)\s*(xác\s*thực\s*(hai|2)\s*lớp|2fa|authenticator)/i;
  const RE_REVEAL_SECRET = /\b(can'?t\s*scan|enter\s*(code\s*|key\s*)?manually|manual\s*(entry|setup|key)|show\s*(secret|setup\s*key|key|code)|reveal\s*(secret|key)|trouble\s*scanning)\b|không\s*quét\s*được|nhập\s*(khóa|mã)\s*thủ\s*công|hiện\s*(khóa|mã)\s*bí\s*mật/i;
  const RE_SECURITY_NAV = /\b(security|two[- ]?factor|2fa|password|account\s*settings|settings|sign[- ]?in|authentication)\b|bảo\s*mật|cài\s*đặt|tài\s*khoản|xác\s*thực/i;
  const RE_SECRET_LABEL = /\b(base32|secret(\s*key)?|setup\s*key|manual(\s*key|\s*entry)?|totp|authenticator\s*key|recovery\s*key)\b|khóa\s*(base32|bí\s*mật|thiết\s*lập|thủ\s*công)|mã\s*thiết\s*lập/i;
  const RE_OTPAUTH = /otpauth:\/\/totp\/[^\s"'<>]+/i;
  const RE_B32_CLEAN = /^[A-Z2-7]{16,128}$/;

  const redactSelectors = [];
  const addRedact = (el) => {
    const sel = buildSelector(el);
    if (sel && !redactSelectors.includes(sel)) redactSelectors.push(sel);
  };

  // 1. Detect QR element inside active scope (prefer modal)
  let hasQr = false;
  let qrKind = '';
  const scopeText = norm(activeScope ? activeScope.innerText || activeScope.textContent : '');
  const scopeLooksLike2fa = RE_2FA_CONTEXT.test(scopeText) || /\bqr\b|quét\s*mã/i.test(scopeText);
  if (activeScope && scopeLooksLike2fa) {
    for (const img of Array.from(activeScope.querySelectorAll('img')).filter(isVisible)) {
      const alt = lower((img.getAttribute('alt') || '') + ' ' + (img.getAttribute('title') || '') + ' ' + (img.getAttribute('data-testid') || ''));
      const src = String(img.getAttribute('src') || '');
      const r = img.getBoundingClientRect();
      const squareish = r.width >= 90 && r.height >= 90 && Math.abs(r.width - r.height) <= Math.max(r.width, r.height) * 0.25;
      if (src.startsWith('data:image/') || /\bqr\b|totp|2fa|two[- ]?factor|authenticator|mã\s*qr/i.test(alt) || (hasOpenModal && squareish)) {
        hasQr = true;
        qrKind = 'img';
        addRedact(img);
        break;
      }
    }
    if (!hasQr) {
      for (const node of Array.from(activeScope.querySelectorAll('canvas, svg')).filter(isVisible)) {
        const r = node.getBoundingClientRect();
        const squareish = r.width >= 100 && r.height >= 100 && Math.abs(r.width - r.height) <= 24;
        if (!squareish) continue;
        const hint = lower((node.getAttribute('aria-label') || '') + ' ' + (node.getAttribute('role') || '') + ' ' + (node.getAttribute('data-testid') || ''));
        if (/\bqr\b|2fa|totp|authenticator/i.test(hint) || hasOpenModal) {
          hasQr = true;
          qrKind = node.tagName.toLowerCase();
          addRedact(node);
          break;
        }
      }
    }
  }

  // 2. Extract otpauth:// URI or manual Base32 secret from active scope (only when 2FA context is present)
  let otpauthUri = '';
  let manualSecret = '';
  if (activeScope && (scopeLooksLike2fa || hasQr)) {
    const uriAttrs = ['data-totp-uri', 'data-uri', 'data-otpauth', 'data-qr', 'href', 'value'];
    for (const el of Array.from(activeScope.querySelectorAll('*')).slice(0, 350)) {
      for (const attr of uriAttrs) {
        const v = attr === 'value' && 'value' in el ? String(el.value || '') : String(el.getAttribute(attr) || '');
        if (v && v.toLowerCase().includes('otpauth://totp/')) {
          const m = v.match(RE_OTPAUTH);
          if (m) { otpauthUri = m[0]; break; }
        }
      }
      if (otpauthUri) break;
    }
    if (!otpauthUri) {
      const m = scopeText.match(RE_OTPAUTH);
      if (m) otpauthUri = m[0];
    }

    const secretCandidates = [];
    const consider = (el, rawVal, score) => {
      const cleaned = String(rawVal || '').replace(/[\s-]+/g, '').toUpperCase().replace(/=+$/, '');
      if (!RE_B32_CLEAN.test(cleaned)) return;
      const distinct = new Set(cleaned.split('')).size;
      if (distinct < 6) return;
      if (!/[2-7]/.test(cleaned) && cleaned.length < 24) return;
      secretCandidates.push({ el, val: cleaned, score });
    };

    for (const el of Array.from(activeScope.querySelectorAll('[data-secret], [data-totp-secret], [data-testid*="secret" i], [data-testid*="totp" i], code, pre, kbd, input[readonly], input[type="text"], textarea[readonly]')).filter(isVisible)) {
      const ds = el.getAttribute('data-secret') || el.getAttribute('data-totp-secret');
      if (ds) consider(el, ds, 120);
      const tag = el.tagName.toLowerCase();
      const raw = (tag === 'input' || tag === 'textarea') ? (el.value || '') : (el.innerText || el.textContent || '');
      const testId = lower(el.getAttribute('data-testid') || '');
      const nearby = norm((el.parentElement && el.parentElement.parentElement ? el.parentElement.parentElement.innerText : '') || '').slice(0, 260);
      let sc = (tag === 'code' || tag === 'pre' || tag === 'kbd') ? 70 : 40;
      if (/secret|totp|2fa|base32/.test(testId)) sc += 35;
      if (RE_SECRET_LABEL.test(nearby)) sc += 25;
      if (raw && raw.trim().length <= 160) consider(el, raw, sc);
    }
    secretCandidates.sort((a, b) => b.score - a.score);
    if (secretCandidates.length > 0) {
      manualSecret = secretCandidates[0].val;
      addRedact(secretCandidates[0].el);
    }
  }

  // 3. Detect password prompt & OTP input in active scope
  const pwdInput = activeScope ? Array.from(activeScope.querySelectorAll('input[type="password"]')).filter(isVisible)[0] : null;
  const otpInput = activeScope ? Array.from(activeScope.querySelectorAll('input[autocomplete="one-time-code"], input[inputmode="numeric"]')).filter(isVisible)[0] : null;

  // 4. Detect 2FA setup / disable / reveal triggers & security nav links
  const setupTriggers = [];
  const disableTriggers = [];
  const revealTriggers = [];
  const securityLinks = [];

  for (const el of Array.from(document.querySelectorAll('button, a, [role="button"], [role="switch"], input[type="submit"], input[type="button"]')).filter(isVisible)) {
    if (el.disabled || el.getAttribute('aria-disabled') === 'true') continue;
    const txt = norm(el.innerText || el.textContent || el.value || '');
    const aria = norm(el.getAttribute('aria-label') || '');
    const title = norm(el.getAttribute('title') || '');
    const combined = `${txt} ${aria} ${title}`.trim();
    const sel = buildSelector(el);
    if (!sel) continue;
    const inModal = isInsideModal(el);
    const tag = el.tagName.toLowerCase();
    const role = lower(el.getAttribute('role') || '');
    const rowCtx = norm((el.closest && el.closest('section, li, tr, [class*="item"], [class*="row"], [class*="card"]') || el.parentElement || {}).innerText || '').slice(0, 240);
    const is2faRow = RE_2FA_CONTEXT.test(rowCtx);

    const item = { selector: sel, text: (txt || aria).slice(0, 80), tag, role, in_modal: inModal };

    if ((inModal || (!hasOpenModal && scopeLooksLike2fa)) && RE_REVEAL_SECRET.test(combined)) {
      revealTriggers.push(item);
      continue;
    }
    if (RE_DISABLE_BTN.test(combined) || (is2faRow && /\b(disable|turn\s*off|remove)\b|^tắt$/i.test(txt))) {
      disableTriggers.push(item);
      continue;
    }
    if (
      RE_SETUP_BTN.test(combined) ||
      (is2faRow && role !== 'switch' && /\b(set\s*up|setup|enable|activate|turn\s*on|configure|add)\b|^(thiết\s*lập|bật|cài\s*đặt)$/i.test(txt))
    ) {
      setupTriggers.push({ ...item, _score: (role === 'switch' ? 40 : 80) + (RE_SETUP_BTN.test(combined) ? 30 : 0) });
      continue;
    }
    if (is2faRow && role === 'switch' && el.getAttribute('aria-checked') === 'false' && /authenticator|2fa|two[- ]?factor|totp/i.test(combined + ' ' + rowCtx)) {
      setupTriggers.push({ ...item, _score: 35 });
      continue;
    }
    if (tag === 'a' && !inModal) {
      const href = el.getAttribute('href') || '';
      if (href && !href.startsWith('#') && !href.startsWith('javascript:') && RE_SECURITY_NAV.test(combined + ' ' + href)) {
        const sc = (/security|bảo\s*mật|2fa|two[- ]?factor/i.test(combined + ' ' + href) ? 100 : 50);
        securityLinks.push({ selector: sel, text: (txt || aria).slice(0, 80), href, in_modal: false, _score: sc });
      }
    }
  }
  setupTriggers.sort((a, b) => (b._score || 0) - (a._score || 0));
  setupTriggers.forEach((x) => delete x._score);
  securityLinks.sort((a, b) => (b._score || 0) - (a._score || 0));
  securityLinks.forEach((x) => delete x._score);

  // 5. Infer 2FA status on the page (outside active setup modal when possible)
  let status = 'unknown';
  if (!hasOpenModal) {
    const pageText = norm(document.body ? document.body.innerText : '');
    if (RE_2FA_CONTEXT.test(pageText)) {
      if (disableTriggers.length > 0) status = 'enabled';
      else if (setupTriggers.length > 0) status = 'disabled';
    }
  } else if (disableTriggers.some((t) => !t.in_modal)) {
    status = 'enabled';
  }

  return {
    url: window.location.href,
    has_open_modal: hasOpenModal,
    scope_looks_like_2fa: scopeLooksLike2fa,
    status,
    has_qr: hasQr,
    qr_kind: qrKind,
    has_password_prompt: Boolean(pwdInput),
    password_selector: pwdInput ? buildSelector(pwdInput) : '',
    has_otp_input: Boolean(otpInput),
    otpauth_uri: otpauthUri,
    manual_secret: manualSecret,
    setup_triggers: setupTriggers.slice(0, 6),
    disable_triggers: disableTriggers.slice(0, 6),
    reveal_secret_triggers: revealTriggers.slice(0, 4),
    security_links: securityLinks.slice(0, 10),
    redact_selectors: redactSelectors.slice(0, 12),
  };
})()
"""
