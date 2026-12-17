#!/usr/bin/env python3
"""
Black-Box URL Boundary Guard, Synthetic QA Account Generator & Local Vault.
===========================================================================
Guarantees:
  1. Strict URL-only entry: accepts ONLY http(s) URLs; rejects file://, chrome://,
     javascript:, and any filesystem path inside `<SF_ROOT>/projects/`.
  2. Local-only QA test account vault under `<SF_ROOT>/shared/credentials/web-qa-accounts.json`
     (gitignored, mode 0600, atomic replace).
  3. Zero credential leakage: helper functions redact passwords/tokens from logs & reports.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import string
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

ALLOWED_SCHEMES = frozenset({"http", "https"})
DEFAULT_SYNTHETIC_EMAIL_DOMAIN = "example.com"  # RFC 2606 reserved domain

_SENSITIVE_QUERY_KEYS = frozenset({
    "token",
    "access_token",
    "refresh_token",
    "id_token",
    "api_key",
    "apikey",
    "key",
    "secret",
    "password",
    "passwd",
    "pwd",
    "code",
    "auth",
    "signature",
    "sig",
    "session",
})

_SECRET_PATTERN = re.compile(
    r"(?i)(Bearer\s+[A-Za-z0-9._~+/-]+=*|"
    r"otpauth://(?:totp|hotp)/[^\s\"'<>]+|"
    r"(?:password|passwd|pwd|totp[_-]?secret|totp[_-]?uri|otp[_-]?secret|secret|token|api[_-]?key|authorization)[\"']?\s*[:=]\s*[\"']?[^\s\"',;}{]+)"
)


class BlackBoxBoundaryError(ValueError):
    """Raised when an operation attempts to violate URL-only black-box isolation."""


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def get_sf_root(override: str | Path | None = None) -> Path:
    if override:
        return Path(override).resolve()
    env_root = os.environ.get("SF_ROOT")
    if env_root:
        return Path(env_root).resolve()
    cur = Path(__file__).resolve().parent
    for _ in range(8):
        if (cur / "scripts" / "chrome_profiles.py").is_file() or (cur / "factory.yaml").is_file():
            return cur
        if cur.parent == cur:
            break
        cur = cur.parent
    return Path(__file__).resolve().parents[4]


def validate_target_url(raw_url: str) -> tuple[str, str, str]:
    """
    Validate and normalize a target website URL (HTTP/HTTPS only).

    Returns:
        (normalized_url, origin, site_slug)

    Raises:
        BlackBoxBoundaryError: if input is empty, non-HTTP(S), or looks like a local project path.
    """
    s = str(raw_url or "").strip()
    if not s:
        raise BlackBoxBoundaryError("Target website URL is required.")

    # Reject obvious filesystem paths or project directory paths immediately.
    if s.startswith(("/", "./", "../", "~")) or re.match(r"^projects/", s, flags=re.IGNORECASE):
        raise BlackBoxBoundaryError(
            f"Black-box QA flow accepts ONLY a live website URL, not a local project path: {s!r}"
        )

    if re.match(r"^:\d{1,5}(?:/.*)?$", s):
        s = f"http://127.0.0.1{s}"
    elif re.match(r"^(?:localhost|127\.0\.0\.1)(?::\d{1,5})?(?:/.*)?$", s, flags=re.IGNORECASE):
        s = f"http://{s}"
    elif "://" not in s:
        if re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*:", s):
            raise BlackBoxBoundaryError(f"Unsupported URL scheme in {s!r}; only http:// and https:// are allowed.")
        s = f"https://{s}"

    parsed = urlparse(s)
    scheme = (parsed.scheme or "").lower()
    if scheme not in ALLOWED_SCHEMES:
        raise BlackBoxBoundaryError(
            f"Unsupported URL scheme {scheme!r}; black-box QA allows only http:// and https://."
        )
    if not parsed.hostname:
        raise BlackBoxBoundaryError(f"Invalid target URL (missing hostname): {raw_url!r}")
    if parsed.username or parsed.password:
        raise BlackBoxBoundaryError("Do not embed credentials directly in the target URL; pass --email / --password.")

    host = parsed.hostname.lower()
    port = parsed.port
    default_port = 443 if scheme == "https" else 80
    netloc = host if (port is None or port == default_port) else f"{host}:{port}"
    path = parsed.path or "/"

    normalized = urlunparse((scheme, netloc, path, "", parsed.query, ""))
    origin = f"{scheme}://{netloc}"
    slug_raw = netloc.replace(":", "-")
    site_slug = re.sub(r"[^a-z0-9-]+", "-", slug_raw).strip("-") or "site"
    return normalized, origin, site_slug


def sanitize_url_for_log(raw_url: str) -> str:
    """Strip sensitive query parameters before logging a network URL."""
    if not raw_url:
        return ""
    try:
        p = urlparse(raw_url)
        if not p.query:
            return raw_url
        cleaned = []
        for k, v in parse_qsl(p.query, keep_blank_values=True):
            if k.lower() in _SENSITIVE_QUERY_KEYS:
                cleaned.append((k, "<REDACTED>"))
            else:
                cleaned.append((k, v))
        return urlunparse((p.scheme, p.netloc, p.path, p.params, urlencode(cleaned), ""))
    except Exception:
        return raw_url


def ensure_non_project_path(path: Path | str, sf_root: Path | None = None) -> Path:
    """Ensure a runtime/output/vault/scenario path NEVER points inside `<SF_ROOT>/projects/`."""
    root = get_sf_root(sf_root)
    resolved = Path(path).expanduser().resolve()
    projects_dir = (root / "projects").resolve()
    try:
        resolved.relative_to(projects_dir)
    except ValueError:
        return resolved
    raise BlackBoxBoundaryError(
        f"Black-box boundary violation: path {resolved} is inside {projects_dir}. "
        "This QA flow must NEVER read or write inside project source repositories."
    )


def _generate_strong_password(length: int = 16) -> str:
    """Generate a policy-compliant password (upper + lower + digit + symbol, shell/JSON-safe)."""
    length = max(12, int(length))
    upper = "ABCDEFGHJKLMNPQRSTUVWXYZ"
    lower = "abcdefghijkmnopqrstuvwxyz"
    digits = "23456789"
    symbols = "!@#%^&*"
    pool = upper + lower + digits + symbols
    chars = [
        secrets.choice(upper),
        secrets.choice(lower),
        secrets.choice(digits),
        secrets.choice(symbols),
    ]
    chars.extend(secrets.choice(pool) for _ in range(length - 4))
    # Fisher-Yates shuffle with secrets.randbelow
    for i in range(len(chars) - 1, 0, -1):
        j = secrets.randbelow(i + 1)
        chars[i], chars[j] = chars[j], chars[i]
    return "SfQa!" + "".join(chars[: max(8, length - 5)])


def generate_synthetic_account(
    origin: str,
    *,
    email: str | None = None,
    email_base: str | None = None,
    email_domain: str = DEFAULT_SYNTHETIC_EMAIL_DOMAIN,
    username: str | None = None,
    display_name: str | None = None,
    password: str | None = None,
) -> dict[str, Any]:
    """Generate realistic synthetic test credentials for automated black-box signup."""
    parsed = urlparse(origin)
    host = (parsed.hostname or "site").lower()
    short_host = re.sub(r"[^a-z0-9]+", "", host.split(".")[0])[:10] or "site"
    ts = datetime.now(timezone.utc).strftime("%y%m%d%H%M%S")
    rand4 = secrets.token_hex(2)
    tag = f"{short_host}{ts[-6:]}{rand4}"

    if email and email.strip():
        resolved_email = email.strip()
    elif email_base and "@" in email_base:
        local_part, _, domain_part = email_base.strip().partition("@")
        base_local = local_part.split("+", 1)[0]
        resolved_email = f"{base_local}+sfqa-{short_host}-{ts[-6:]}{rand4}@{domain_part}"
    else:
        dom = (email_domain or DEFAULT_SYNTHETIC_EMAIL_DOMAIN).strip().lstrip("@").lower()
        resolved_email = f"sfqa.{short_host}.{ts[-6:]}.{rand4}@{dom}"

    # Strictly alphanumeric (6-18 chars) so it passes sites forbidding underscores/special chars
    resolved_username = (username or f"sfqa{short_host[:6]}{rand4}{ts[-2:]}").strip()
    if not username:
        resolved_username = re.sub(r"[^a-zA-Z0-9]", "", resolved_username)[:18]
    else:
        resolved_username = re.sub(r"[^a-zA-Z0-9_.-]", "", resolved_username)[:28]

    resolved_display_name = (display_name or f"SF QA {short_host.capitalize()} {rand4.upper()}").strip()
    name_parts = resolved_display_name.split()
    first_name = name_parts[0] if name_parts else "SFQA"
    last_name = " ".join(name_parts[1:]) if len(name_parts) > 1 else f"Tester{rand4.upper()}"

    resolved_password = password if (password and password.strip()) else _generate_strong_password(16)

    return {
        "origin": origin,
        "email": resolved_email,
        "username": resolved_username,
        "display_name": resolved_display_name,
        "first_name": first_name,
        "last_name": last_name,
        "password": resolved_password,
        "synthetic": not bool(email),
        "created_at": utc_now_iso(),
        "status": "generated",
    }


def redact_text(text: str, secret_values: list[str] | tuple[str, ...] = ()) -> str:
    """Redact exact secret strings and common bearer/password/token patterns from text."""
    out = str(text or "")
    for val in secret_values:
        if val and len(val) >= 4:
            out = out.replace(val, "<REDACTED>")
    out = _SECRET_PATTERN.sub("<REDACTED>", out)
    return out


def redact_secrets_in_obj(obj: Any, secret_values: list[str] | tuple[str, ...] = ()) -> Any:
    """Deep-copy and redact any secret values or password fields inside a JSON-serializable object."""
    if isinstance(obj, str):
        return redact_text(obj, secret_values)
    if isinstance(obj, list):
        return [redact_secrets_in_obj(item, secret_values) for item in obj]
    if isinstance(obj, tuple):
        return [redact_secrets_in_obj(item, secret_values) for item in obj]
    if isinstance(obj, dict):
        cleaned: dict[str, Any] = {}
        for k, v in obj.items():
            key_lower = str(k).lower()
            if key_lower in (
                "password",
                "confirm_password",
                "passwd",
                "secret",
                "totp_secret",
                "totp_uri",
                "otp_secret",
                "otpauth_uri",
                "manual_secret",
                "backup_codes",
                "recovery_codes",
                "access_token",
                "refresh_token",
                "cookie",
                "authorization",
            ):
                cleaned[k] = "<REDACTED>" if v else v
            else:
                cleaned[k] = redact_secrets_in_obj(v, secret_values)
        return cleaned
    return obj


class AccountVault:
    """
    Gitignored local credential vault for synthetic QA test accounts.
    Stored at `<SF_ROOT>/shared/credentials/web-qa-accounts.json` with mode 0600.
    """

    def __init__(self, vault_path: Path | None = None, *, sf_root: Path | None = None):
        self.sf_root = get_sf_root(sf_root)
        default_path = self.sf_root / "shared" / "credentials" / "web-qa-accounts.json"
        self.path = ensure_non_project_path(vault_path or default_path, self.sf_root)

    def _load(self) -> dict[str, Any]:
        if not self.path.is_file():
            return {"version": 1, "accounts": {}}
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {"version": 1, "accounts": {}}
        if not isinstance(data, dict) or not isinstance(data.get("accounts"), dict):
            return {"version": 1, "accounts": {}}
        return data

    def _save(self, data: dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(data, indent=2, ensure_ascii=False).encode("utf-8") + b"\n"
        tmp_path = self.path.parent / f".{self.path.name}.tmp.{os.getpid()}.{time.time_ns()}"
        fd = os.open(str(tmp_path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(payload)
                fh.flush()
                os.fsync(fh.fileno())
            os.chmod(tmp_path, 0o600)
            os.replace(tmp_path, self.path)
            os.chmod(self.path, 0o600)
        except Exception:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
            raise

    @staticmethod
    def _sanitize_record(rec: dict[str, Any], *, include_secrets: bool) -> dict[str, Any]:
        out = dict(rec)
        raw_totp = str(rec.get("totp_secret") or rec.get("totp_uri") or "").strip()
        out["has_totp"] = bool(raw_totp and raw_totp != "<REDACTED>")
        if not include_secrets:
            if "password" in out:
                out["password"] = "<REDACTED>"
            for k in ("totp_secret", "totp_uri"):
                if out.get(k):
                    out[k] = "<REDACTED>"
        return out

    def save_account(self, origin: str, account: dict[str, Any]) -> dict[str, Any]:
        data = self._load()
        origin_key = origin.rstrip("/").lower()
        entries: list[dict[str, Any]] = list(data["accounts"].get(origin_key) or [])
        now = utc_now_iso()
        record: dict[str, Any] = {
            "origin": origin_key,
            "email": str(account.get("email") or "").strip(),
            "username": str(account.get("username") or "").strip(),
            "display_name": str(account.get("display_name") or "").strip(),
            "first_name": str(account.get("first_name") or "").strip(),
            "last_name": str(account.get("last_name") or "").strip(),
            "password": str(account.get("password") or ""),
            "synthetic": bool(account.get("synthetic", True)),
            "status": str(account.get("status") or "active"),
            "note": str(account.get("note") or ""),
            "created_at": str(account.get("created_at") or now),
            "updated_at": now,
            "last_verified_at": str(account.get("last_verified_at") or ""),
        }
        incoming_totp = account.get("totp_secret") if "totp_secret" in account else None
        if incoming_totp is not None:
            totp_str = str(incoming_totp).strip()
            if totp_str and totp_str != "<REDACTED>":
                record["totp_secret"] = totp_str
        for opt_key in ("totp_digits", "totp_period", "totp_algorithm"):
            if account.get(opt_key) is not None:
                record[opt_key] = account[opt_key]
        # Upsert by email (case-insensitive)
        email_lower = record["email"].lower()
        replaced = False
        for idx, existing in enumerate(entries):
            if str(existing.get("email") or "").lower() == email_lower and email_lower:
                record["created_at"] = str(existing.get("created_at") or record["created_at"])
                # Preserve existing TOTP config unless explicitly supplied or cleared
                if "totp_secret" not in account or str(account.get("totp_secret") or "").strip() == "<REDACTED>":
                    for keep_key in ("totp_secret", "totp_digits", "totp_period", "totp_algorithm"):
                        if existing.get(keep_key) is not None and keep_key not in record:
                            record[keep_key] = existing[keep_key]
                entries[idx] = record
                replaced = True
                break
        if not replaced:
            entries.append(record)
        data["accounts"][origin_key] = entries[-20:]  # Keep most recent 20 per origin
        self._save(data)
        return self._sanitize_record(record, include_secrets=False)

    def update_totp(
        self,
        origin: str,
        email: str,
        totp_secret: str | None,
        *,
        totp_digits: int | None = None,
        totp_period: int | None = None,
        totp_algorithm: str | None = None,
        create_if_missing: bool = False,
    ) -> bool:
        """Set or clear a saved account's TOTP secret/URI in the 0600 local vault."""
        data = self._load()
        origin_key = origin.rstrip("/").lower()
        entries: list[dict[str, Any]] = list(data["accounts"].get(origin_key) or [])
        email_clean = email.strip()
        email_lower = email_clean.lower()
        if not email_lower:
            return False
        now = utc_now_iso()
        cleaned_secret = str(totp_secret or "").strip()
        if cleaned_secret == "<REDACTED>":
            return False

        def _apply(entry: dict[str, Any]) -> None:
            if cleaned_secret:
                entry["totp_secret"] = cleaned_secret
                if totp_digits is not None:
                    entry["totp_digits"] = int(totp_digits)
                if totp_period is not None:
                    entry["totp_period"] = int(totp_period)
                if totp_algorithm is not None:
                    entry["totp_algorithm"] = str(totp_algorithm).strip().upper()
            else:
                for k in ("totp_secret", "totp_uri", "totp_digits", "totp_period", "totp_algorithm"):
                    entry.pop(k, None)
            entry["updated_at"] = now

        changed = False
        for entry in entries:
            if str(entry.get("email") or "").lower() == email_lower:
                _apply(entry)
                changed = True
                break
        if not changed and create_if_missing and cleaned_secret:
            new_entry: dict[str, Any] = {
                "origin": origin_key,
                "email": email_clean,
                "username": email_clean,
                "display_name": "",
                "first_name": "",
                "last_name": "",
                "password": "",
                "synthetic": False,
                "status": "active",
                "note": "totp_only",
                "created_at": now,
                "updated_at": now,
                "last_verified_at": "",
            }
            _apply(new_entry)
            entries.append(new_entry)
            changed = True
        if changed:
            data["accounts"][origin_key] = entries[-20:]
            self._save(data)
        return changed

    def update_status(
        self,
        origin: str,
        email: str,
        status: str,
        *,
        note: str | None = None,
        verified: bool = False,
    ) -> bool:
        data = self._load()
        origin_key = origin.rstrip("/").lower()
        entries: list[dict[str, Any]] = list(data["accounts"].get(origin_key) or [])
        email_lower = email.strip().lower()
        now = utc_now_iso()
        changed = False
        for entry in entries:
            if str(entry.get("email") or "").lower() == email_lower:
                entry["status"] = status
                entry["updated_at"] = now
                if note is not None:
                    entry["note"] = note
                if verified:
                    entry["last_verified_at"] = now
                changed = True
                break
        if changed:
            data["accounts"][origin_key] = entries
            self._save(data)
        return changed

    def get_latest_account(
        self,
        origin: str,
        *,
        include_secrets: bool = True,
        preferred_statuses: tuple[str, ...] = ("active", "created", "verified"),
    ) -> dict[str, Any] | None:
        data = self._load()
        origin_key = origin.rstrip("/").lower()
        entries: list[dict[str, Any]] = list(data["accounts"].get(origin_key) or [])
        if not entries:
            return None
        for entry in reversed(entries):
            if str(entry.get("status") or "") in preferred_statuses:
                return self._sanitize_record(entry, include_secrets=include_secrets)
        return self._sanitize_record(entries[-1], include_secrets=include_secrets)

    def list_accounts(
        self,
        origin: str | None = None,
        *,
        include_secrets: bool = False,
    ) -> list[dict[str, Any]]:
        data = self._load()
        accounts_map: dict[str, list[dict[str, Any]]] = data.get("accounts") or {}
        out: list[dict[str, Any]] = []
        if origin:
            origin_key = origin.rstrip("/").lower()
            for entry in accounts_map.get(origin_key, []):
                out.append(self._sanitize_record(entry, include_secrets=include_secrets))
            return out
        for orig in sorted(accounts_map.keys()):
            for entry in accounts_map.get(orig, []):
                out.append(self._sanitize_record(entry, include_secrets=include_secrets))
        return out

    def clear_origin(self, origin: str) -> int:
        data = self._load()
        origin_key = origin.rstrip("/").lower()
        removed = len(data["accounts"].get(origin_key) or [])
        if origin_key in data["accounts"]:
            del data["accounts"][origin_key]
            self._save(data)
        return removed
