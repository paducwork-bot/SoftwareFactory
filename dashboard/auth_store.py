#!/usr/bin/env python3
"""SoftwareFactory Dashboard authentication store & local bootstrap CLI (P1.4).

Provides:
- scrypt password hashing & constant-time verification (16-byte random salt)
- Server-side session `jti` revocation persistence (outside workspace, 0700/0600)
- Scoped Bearer token store for CLI / Prefect / Daemons (SHA-256 hashed on disk)
- Local `sf auth bootstrap | status | token ...` CLI with zero secret logging
"""

from __future__ import annotations

import argparse
import getpass
import hashlib
import hmac
import json
import os
import secrets
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

SF_ROOT = Path(os.environ.get("SF_ROOT", str(Path(__file__).resolve().parent.parent)))
DEFAULT_AUTH_CONFIG_PATH = SF_ROOT / "shared/credentials/dashboard-auth.json"
AUTH_UNCONFIGURED_SENTINEL = "__SF_AUTH_UNCONFIGURED__"

SCRYPT_N = 16384
SCRYPT_R = 8
SCRYPT_P = 1
SCRYPT_DKLEN = 32
SCRYPT_SALT_BYTES = 16
MIN_BOOTSTRAP_PASSWORD_LEN = 12

VALID_TOKEN_SCOPES = frozenset({"health", "read", "control_plane", "deploy", "admin"})

_STORE_LOCK = threading.Lock()
_REVOKED_CACHE: dict[str, Any] = {"path": "", "mtime_ns": -1, "size": -1, "entries": {}}
_TOKENS_CACHE: dict[str, Any] = {"path": "", "mtime_ns": -1, "size": -1, "tokens": []}


def get_auth_state_dir(override: Path | str | None = None) -> Path:
    if override is not None:
        return Path(override)
    env_dir = (os.environ.get("SF_AUTH_DIR") or "").strip()
    if env_dir:
        return Path(env_dir)
    vol = Path(os.environ.get("SF_STORAGE_VOLUME", "/Volumes/WD_BLACK"))
    return vol / "System/SoftwareFactory/auth"


def get_auth_config_path(override: Path | str | None = None) -> Path:
    if override is not None:
        return Path(override)
    env_p = (os.environ.get("SF_DASHBOARD_AUTH_CONFIG") or "").strip()
    if env_p:
        return Path(env_p)
    return DEFAULT_AUTH_CONFIG_PATH


def _ensure_secure_dir(path: Path) -> None:
    path_str = str(path)
    if path_str.startswith("/Volumes/WD_BLACK/") and not Path("/Volumes/WD_BLACK/System").is_dir():
        raise RuntimeError(
            "Storage guard: /Volumes/WD_BLACK/System is not mounted — refusing to write auth state."
        )
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass


def _atomic_write_secret_json(path: Path, payload: dict[str, Any]) -> None:
    _ensure_secure_dir(path.parent)
    data = (json.dumps(payload, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
    tmp = path.with_name(f".{path.name}.tmp.{os.getpid()}.{secrets.token_hex(4)}")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass
        os.replace(tmp, path)
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_iso_ts(val: str | None) -> float | None:
    if not val:
        return None
    s = str(val).strip()
    if not s:
        return None
    try:
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        return datetime.fromisoformat(s).timestamp()
    except ValueError:
        return None


# ── Password Hashing (scrypt) ──────────────────────────────


def is_scrypt_hash(value: str | None) -> bool:
    if not isinstance(value, str) or not value.startswith("scrypt$"):
        return False
    return len(value.split("$")) == 6


def hash_password_scrypt(
    password: str,
    *,
    n: int = SCRYPT_N,
    r: int = SCRYPT_R,
    p: int = SCRYPT_P,
    salt: bytes | None = None,
) -> str:
    if not isinstance(password, str) or not password:
        raise ValueError("Password must be a non-empty string")
    raw_salt = salt if salt is not None else secrets.token_bytes(SCRYPT_SALT_BYTES)
    if len(raw_salt) < SCRYPT_SALT_BYTES:
        raise ValueError(f"scrypt salt must be at least {SCRYPT_SALT_BYTES} bytes")
    dk = hashlib.scrypt(
        password.encode("utf-8"),
        salt=raw_salt,
        n=int(n),
        r=int(r),
        p=int(p),
        maxmem=64 * 1024 * 1024,
        dklen=SCRYPT_DKLEN,
    )
    return f"scrypt${int(n)}${int(r)}${int(p)}${raw_salt.hex()}${dk.hex()}"


def verify_password(supplied: str, stored_credential: str) -> bool:
    if not isinstance(supplied, str) or not supplied:
        return False
    if not isinstance(stored_credential, str) or not stored_credential:
        return False
    if stored_credential == AUTH_UNCONFIGURED_SENTINEL:
        return False
    if is_scrypt_hash(stored_credential):
        parts = stored_credential.split("$")
        try:
            n = int(parts[1])
            r = int(parts[2])
            p = int(parts[3])
            salt = bytes.fromhex(parts[4])
            expected = bytes.fromhex(parts[5])
        except (ValueError, IndexError):
            return False
        if not (1024 <= n <= (1 << 20) and 1 <= r <= 32 and 1 <= p <= 8):
            return False
        if len(salt) < 16 or len(expected) < 16:
            return False
        try:
            actual = hashlib.scrypt(
                supplied.encode("utf-8"),
                salt=salt,
                n=n,
                r=r,
                p=p,
                maxmem=128 * 1024 * 1024,
                dklen=len(expected),
            )
        except ValueError:
            return False
        return hmac.compare_digest(actual, expected)
    return hmac.compare_digest(supplied, stored_credential)


# ── Session jti Revocation Store ───────────────────────────


def _revoked_file(state_dir: Path | str | None = None) -> Path:
    return get_auth_state_dir(state_dir) / "revoked_jti.json"


def _load_revoked_map_locked(path: Path) -> dict[str, int]:
    p_str = str(path)
    if not path.is_file():
        if _REVOKED_CACHE["path"] != p_str:
            _REVOKED_CACHE.update({"path": p_str, "mtime_ns": -1, "size": -1, "entries": {}})
        return dict(_REVOKED_CACHE["entries"])
    try:
        st = path.stat()
        if (
            _REVOKED_CACHE["path"] == p_str
            and _REVOKED_CACHE["mtime_ns"] == st.st_mtime_ns
            and _REVOKED_CACHE["size"] == st.st_size
        ):
            return dict(_REVOKED_CACHE["entries"])
        raw = json.loads(path.read_text(encoding="utf-8"))
        entries_raw = raw.get("revoked", {}) if isinstance(raw, dict) else {}
        entries: dict[str, int] = {}
        if isinstance(entries_raw, dict):
            for k, v in entries_raw.items():
                if isinstance(k, str) and k:
                    try:
                        entries[k] = int(v)
                    except (TypeError, ValueError):
                        continue
        _REVOKED_CACHE.update({
            "path": p_str,
            "mtime_ns": st.st_mtime_ns,
            "size": st.st_size,
            "entries": entries,
        })
        return dict(entries)
    except (OSError, json.JSONDecodeError, ValueError):
        return dict(_REVOKED_CACHE["entries"]) if _REVOKED_CACHE["path"] == p_str else {}


def revoke_jti(jti: str, exp: int, *, state_dir: Path | str | None = None) -> None:
    clean_jti = str(jti or "").strip()
    if not clean_jti:
        return
    now = int(time.time())
    exp_ts = max(now + 60, int(exp or (now + 3600)))
    path = _revoked_file(state_dir)
    with _STORE_LOCK:
        entries = _load_revoked_map_locked(path)
        entries = {k: v for k, v in entries.items() if v >= now}
        entries[clean_jti] = exp_ts
        if len(entries) > 4096:
            # Keep entries with latest expiration
            entries = dict(sorted(entries.items(), key=lambda kv: kv[1], reverse=True)[:4096])
        try:
            _atomic_write_secret_json(path, {"version": 1, "updated_at": _utc_now_iso(), "revoked": entries})
            st = path.stat()
            _REVOKED_CACHE.update({
                "path": str(path),
                "mtime_ns": st.st_mtime_ns,
                "size": st.st_size,
                "entries": entries,
            })
        except OSError:
            # Still hold in memory so logout takes effect immediately in-process
            _REVOKED_CACHE.update({
                "path": str(path),
                "mtime_ns": -1,
                "size": -1,
                "entries": entries,
            })


def is_jti_revoked(jti: str, *, state_dir: Path | str | None = None) -> bool:
    clean_jti = str(jti or "").strip()
    if not clean_jti:
        return False
    path = _revoked_file(state_dir)
    now = int(time.time())
    with _STORE_LOCK:
        entries = _load_revoked_map_locked(path)
        exp = entries.get(clean_jti)
        return exp is not None and exp >= now


def clear_auth_store_caches() -> None:
    with _STORE_LOCK:
        _REVOKED_CACHE.update({"path": "", "mtime_ns": -1, "size": -1, "entries": {}})
        _TOKENS_CACHE.update({"path": "", "mtime_ns": -1, "size": -1, "tokens": []})


# ── Scoped Bearer Token Store ──────────────────────────────


def _tokens_file(state_dir: Path | str | None = None) -> Path:
    return get_auth_state_dir(state_dir) / "tokens.json"


def _load_tokens_locked(path: Path) -> list[dict[str, Any]]:
    p_str = str(path)
    if not path.is_file():
        if _TOKENS_CACHE["path"] != p_str:
            _TOKENS_CACHE.update({"path": p_str, "mtime_ns": -1, "size": -1, "tokens": []})
        return list(_TOKENS_CACHE["tokens"])
    try:
        st = path.stat()
        if (
            _TOKENS_CACHE["path"] == p_str
            and _TOKENS_CACHE["mtime_ns"] == st.st_mtime_ns
            and _TOKENS_CACHE["size"] == st.st_size
        ):
            return list(_TOKENS_CACHE["tokens"])
        raw = json.loads(path.read_text(encoding="utf-8"))
        toks = raw.get("tokens", []) if isinstance(raw, dict) else []
        clean = [t for t in toks if isinstance(t, dict) and t.get("token_hash")]
        _TOKENS_CACHE.update({
            "path": p_str,
            "mtime_ns": st.st_mtime_ns,
            "size": st.st_size,
            "tokens": clean,
        })
        return list(clean)
    except (OSError, json.JSONDecodeError, ValueError):
        return []


def mint_bearer_token(
    name: str,
    *,
    consumer: str = "cli",
    scopes: list[str] | tuple[str, ...] = ("health",),
    ttl_days: int | None = 90,
    state_dir: Path | str | None = None,
) -> tuple[str, dict[str, Any]]:
    clean_name = str(name or "").strip()
    if not clean_name or len(clean_name) > 80:
        raise ValueError("Token name must be 1..80 characters")
    clean_consumer = str(consumer or "cli").strip()[:40] or "cli"
    norm_scopes = sorted({str(s).strip().lower() for s in scopes if str(s).strip()})
    if not norm_scopes:
        raise ValueError("At least one token scope is required")
    invalid = [s for s in norm_scopes if s not in VALID_TOKEN_SCOPES]
    if invalid:
        raise ValueError(f"Unsupported token scope(s): {', '.join(invalid)}. Valid: {', '.join(sorted(VALID_TOKEN_SCOPES))}")

    tok_id = "tok_" + secrets.token_hex(4)
    secret_part = secrets.token_hex(24)
    raw_token = f"sf_tok_{tok_id}_{secret_part}"
    tok_hash = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()
    now_dt = datetime.now(timezone.utc)
    expires_at = None
    if ttl_days is not None and int(ttl_days) > 0:
        expires_at = (now_dt + timedelta(days=int(ttl_days))).strftime("%Y-%m-%dT%H:%M:%SZ")

    record = {
        "id": tok_id,
        "name": clean_name,
        "consumer": clean_consumer,
        "scopes": norm_scopes,
        "token_hash": tok_hash,
        "created_at": now_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "expires_at": expires_at,
        "revoked_at": None,
    }
    path = _tokens_file(state_dir)
    with _STORE_LOCK:
        tokens = _load_tokens_locked(path)
        tokens.append(record)
        _atomic_write_secret_json(path, {"version": 1, "updated_at": _utc_now_iso(), "tokens": tokens})
        st = path.stat()
        _TOKENS_CACHE.update({
            "path": str(path),
            "mtime_ns": st.st_mtime_ns,
            "size": st.st_size,
            "tokens": tokens,
        })
    public_meta = {k: v for k, v in record.items() if k != "token_hash"}
    return raw_token, public_meta


def verify_bearer_token(raw_token: str, *, state_dir: Path | str | None = None) -> dict[str, Any] | None:
    tok = str(raw_token or "").strip()
    if not tok.startswith("sf_tok_") or len(tok) < 32:
        return None
    cand_hash = hashlib.sha256(tok.encode("utf-8")).hexdigest()
    now = time.time()
    path = _tokens_file(state_dir)
    with _STORE_LOCK:
        tokens = _load_tokens_locked(path)
    matched: dict[str, Any] | None = None
    for item in tokens:
        stored_hash = str(item.get("token_hash") or "")
        if stored_hash and hmac.compare_digest(cand_hash, stored_hash):
            matched = item
            break
    if not matched:
        return None
    if matched.get("revoked_at"):
        return None
    exp_ts = _parse_iso_ts(matched.get("expires_at"))
    if exp_ts is not None and exp_ts < now:
        return None
    scopes = frozenset(
        str(s).strip().lower()
        for s in (matched.get("scopes") or [])
        if str(s).strip().lower() in VALID_TOKEN_SCOPES
    )
    if not scopes:
        return None
    return {
        "id": str(matched.get("id") or ""),
        "name": str(matched.get("name") or ""),
        "consumer": str(matched.get("consumer") or "cli"),
        "scopes": scopes,
    }


def revoke_bearer_token(identifier: str, *, state_dir: Path | str | None = None) -> dict[str, Any] | None:
    target = str(identifier or "").strip()
    if not target:
        return None
    path = _tokens_file(state_dir)
    with _STORE_LOCK:
        tokens = _load_tokens_locked(path)
        updated: dict[str, Any] | None = None
        for item in tokens:
            if item.get("id") == target or item.get("name") == target:
                if not item.get("revoked_at"):
                    item["revoked_at"] = _utc_now_iso()
                updated = {k: v for k, v in item.items() if k != "token_hash"}
                break
        if updated is not None:
            _atomic_write_secret_json(path, {"version": 1, "updated_at": _utc_now_iso(), "tokens": tokens})
            st = path.stat()
            _TOKENS_CACHE.update({
                "path": str(path),
                "mtime_ns": st.st_mtime_ns,
                "size": st.st_size,
                "tokens": tokens,
            })
        return updated


def list_bearer_tokens(*, state_dir: Path | str | None = None) -> list[dict[str, Any]]:
    path = _tokens_file(state_dir)
    with _STORE_LOCK:
        tokens = _load_tokens_locked(path)
    now = time.time()
    out: list[dict[str, Any]] = []
    for item in tokens:
        exp_ts = _parse_iso_ts(item.get("expires_at"))
        status = "revoked" if item.get("revoked_at") else ("expired" if (exp_ts is not None and exp_ts < now) else "active")
        out.append({
            "id": item.get("id"),
            "name": item.get("name"),
            "consumer": item.get("consumer"),
            "scopes": item.get("scopes", []),
            "created_at": item.get("created_at"),
            "expires_at": item.get("expires_at"),
            "revoked_at": item.get("revoked_at"),
            "status": status,
        })
    return out


def bearer_scope_allows(scopes: set[str] | frozenset[str], method: str, path: str) -> tuple[bool, str]:
    m = (method or "GET").upper()
    p = (path or "").split("?", 1)[0]
    if "admin" in scopes:
        return True, ""

    is_read = m in ("GET", "HEAD")
    health_paths = {
        "/api/health",
        "/api/auth/status",
        "/api/storage/summary",
        "/api/control-plane/status",
    }
    if is_read and p in health_paths:
        if scopes & {"health", "read", "control_plane", "deploy"}:
            return True, ""
        return False, "health"

    if is_read and p.startswith("/api/"):
        if "read" in scopes:
            return True, ""
        if "control_plane" in scopes and (
            p.startswith("/api/control-plane/")
            or p.startswith("/api/runs")
            or p.startswith("/api/missions")
            or p.startswith("/api/kaizen")
            or p.startswith("/api/findings")
            or p.startswith("/api/kpi")
            or p in ("/api/dashboard/summary", "/api/projects")
        ):
            return True, ""
        return False, "read"

    if m == "POST":
        if p.startswith("/api/control-plane/deploy") or (
            p.startswith("/api/missions/") and "/deploy" in p
        ):
            if scopes & {"deploy", "control_plane"}:
                return True, ""
            return False, "deploy"
        if (
            p.startswith("/api/control-plane/")
            or p.startswith("/api/runs")
            or p.startswith("/api/missions")
            or p.startswith("/api/kaizen")
            or p.startswith("/api/findings")
        ):
            if "control_plane" in scopes:
                return True, ""
            return False, "control_plane"

    return False, "admin"


# ── Bootstrap & Migration ──────────────────────────────────


def bootstrap_dashboard_auth(
    *,
    password: str | None = None,
    migrate_existing: bool = False,
    generate: bool = False,
    allow_short: bool = False,
    auth_config_path: Path | str | None = None,
    state_dir: Path | str | None = None,
) -> dict[str, Any]:
    cfg_path = get_auth_config_path(auth_config_path)
    s_dir = get_auth_state_dir(state_dir)
    _ensure_secure_dir(s_dir)

    existing: dict[str, Any] = {}
    if cfg_path.is_file():
        try:
            loaded = json.loads(cfg_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                existing = loaded
        except (OSError, json.JSONDecodeError):
            existing = {}

    generated_password: str | None = None
    warning: str = ""
    raw_pw = password

    if migrate_existing:
        legacy_pw = str(existing.get("password") or "")
        if legacy_pw:
            raw_pw = legacy_pw
            if len(raw_pw) < MIN_BOOTSTRAP_PASSWORD_LEN:
                warning = (
                    f"Migrated existing password ({len(raw_pw)} chars) to scrypt, "
                    f"but it is shorter than {MIN_BOOTSTRAP_PASSWORD_LEN} chars — rotate it with `sf auth bootstrap`!"
                )
        elif is_scrypt_hash(existing.get("password_hash")):
            # Rotate session_secret & ensure permissions/auth_dir are clean
            new_secret = secrets.token_hex(32)
            payload = {
                "password_hash": existing["password_hash"],
                "session_secret": new_secret,
                "hash_alg": "scrypt",
                "migrated_at": _utc_now_iso(),
            }
            _atomic_write_secret_json(cfg_path, payload)
            return {
                "ok": True,
                "action": "already_scrypt_rotated_secret",
                "config_path": str(cfg_path),
                "auth_state_dir": str(s_dir),
                "sessions_invalidated": True,
                "warning": "",
            }
        else:
            raise ValueError("No existing plaintext password found to migrate. Run `sf auth bootstrap` to set one.")
    elif generate:
        generated_password = secrets.token_urlsafe(18)
        raw_pw = generated_password
    else:
        if not raw_pw:
            raise ValueError("Password is required")
        if not allow_short and len(raw_pw) < MIN_BOOTSTRAP_PASSWORD_LEN:
            raise ValueError(
                f"Password must be at least {MIN_BOOTSTRAP_PASSWORD_LEN} characters (got {len(raw_pw)})"
            )

    pw_hash = hash_password_scrypt(str(raw_pw))
    new_secret = secrets.token_hex(32)
    payload = {
        "password_hash": pw_hash,
        "session_secret": new_secret,
        "hash_alg": "scrypt",
        "updated_at": _utc_now_iso(),
    }
    _atomic_write_secret_json(cfg_path, payload)
    result: dict[str, Any] = {
        "ok": True,
        "action": "migrated_to_scrypt" if migrate_existing else ("generated" if generate else "bootstrapped"),
        "config_path": str(cfg_path),
        "auth_state_dir": str(s_dir),
        "sessions_invalidated": True,
        "warning": warning,
    }
    if generated_password is not None:
        result["generated_password"] = generated_password
    return result


def inspect_auth_status(
    *,
    auth_config_path: Path | str | None = None,
    state_dir: Path | str | None = None,
) -> dict[str, Any]:
    cfg_path = get_auth_config_path(auth_config_path)
    s_dir = get_auth_state_dir(state_dir)
    status: dict[str, Any] = {
        "config_path": str(cfg_path),
        "config_exists": cfg_path.is_file(),
        "config_mode": None,
        "auth_mode": "unconfigured",
        "has_plaintext_password": False,
        "has_scrypt_hash": False,
        "has_session_secret": False,
        "auth_state_dir": str(s_dir),
        "auth_state_dir_exists": s_dir.is_dir(),
        "tokens_active": 0,
        "tokens_revoked": 0,
    }
    if cfg_path.is_file():
        try:
            st = cfg_path.stat()
            status["config_mode"] = oct(st.st_mode & 0o777)
            cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
            if isinstance(cfg, dict):
                has_scrypt = is_scrypt_hash(cfg.get("password_hash"))
                has_plain = bool(str(cfg.get("password") or ""))
                status["has_scrypt_hash"] = has_scrypt
                status["has_plaintext_password"] = has_plain
                status["has_session_secret"] = bool(str(cfg.get("session_secret") or ""))
                if has_scrypt and not has_plain:
                    status["auth_mode"] = "scrypt"
                elif has_scrypt and has_plain:
                    status["auth_mode"] = "scrypt_with_legacy_plaintext"
                elif has_plain:
                    status["auth_mode"] = "legacy_plaintext"
                else:
                    status["auth_mode"] = "unconfigured"
            else:
                status["auth_mode"] = "corrupt"
        except (OSError, json.JSONDecodeError):
            status["auth_mode"] = "corrupt"

    toks = list_bearer_tokens(state_dir=s_dir)
    status["tokens_active"] = sum(1 for t in toks if t["status"] == "active")
    status["tokens_revoked"] = sum(1 for t in toks if t["status"] == "revoked")
    return status


# ── Local CLI ──────────────────────────────────────────────


def _cli_main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="sf auth", description="SoftwareFactory Dashboard Authentication CLI")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_boot = sub.add_parser("bootstrap", help="Set/rotate Dashboard scrypt password & invalidate old sessions")
    p_boot.add_argument("--migrate-existing", action="store_true", help="Migrate existing plaintext password to scrypt in-place")
    p_boot.add_argument("--generate", action="store_true", help="Generate a strong random password")
    p_boot.add_argument("--password-stdin", action="store_true", help="Read password from stdin (no echo)")
    p_boot.add_argument("--out-file", default="", help="Optional 0600 file path to write generated password")

    p_stat = sub.add_parser("status", help="Inspect Dashboard authentication configuration (redacted)")
    p_stat.add_argument("--json", action="store_true", dest="as_json")

    p_tok = sub.add_parser("token", help="Manage scoped Bearer tokens for CLI/Prefect/Daemons")
    tok_sub = p_tok.add_subparsers(dest="token_cmd", required=True)

    pt_create = tok_sub.add_parser("create", help="Mint a scoped Bearer token")
    pt_create.add_argument("--name", required=True)
    pt_create.add_argument("--consumer", default="cli")
    pt_create.add_argument("--scopes", required=True, help="Comma-separated scopes: health,read,control_plane,deploy,admin")
    pt_create.add_argument("--ttl-days", type=int, default=90)
    pt_create.add_argument("--out-file", default="", help="Write raw token to a 0600 file instead of stdout")

    pt_list = tok_sub.add_parser("list", help="List scoped Bearer tokens")
    pt_list.add_argument("--json", action="store_true", dest="as_json")

    pt_rev = tok_sub.add_parser("revoke", help="Revoke a Bearer token by id or name")
    pt_rev.add_argument("identifier")

    args = parser.parse_args(argv)

    if args.cmd == "status":
        st = inspect_auth_status()
        if args.as_json:
            print(json.dumps(st, indent=2, ensure_ascii=False))
        else:
            print(f"Auth config:    {st['config_path']} (exists={st['config_exists']}, mode={st['config_mode']})")
            print(f"Auth mode:      {st['auth_mode']}")
            print(f"Auth state dir: {st['auth_state_dir']} (exists={st['auth_state_dir_exists']})")
            print(f"Bearer tokens:  active={st['tokens_active']}, revoked={st['tokens_revoked']}")
        return 0 if st["auth_mode"] == "scrypt" else 1

    if args.cmd == "bootstrap":
        pw: str | None = None
        if not args.migrate_existing and not args.generate:
            if args.password_stdin:
                pw = sys.stdin.readline().rstrip("\r\n")
            else:
                pw = getpass.getpass("New SoftwareFactory Dashboard password (>=12 chars): ")
                pw2 = getpass.getpass("Confirm password: ")
                if pw != pw2:
                    print("Error: Passwords do not match.", file=sys.stderr)
                    return 2
        try:
            res = bootstrap_dashboard_auth(
                password=pw,
                migrate_existing=bool(args.migrate_existing),
                generate=bool(args.generate),
            )
        except Exception as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 1
        gen_pw = res.pop("generated_password", None)
        print(f"✅ Dashboard auth {res['action']} -> {res['config_path']} (mode 0600)")
        print(f"   Auth state dir: {res['auth_state_dir']} (mode 0700)")
        print("   All previous browser sessions invalidated.")
        if res.get("warning"):
            print(f"⚠️  {res['warning']}", file=sys.stderr)
        if gen_pw:
            if args.out_file:
                out_p = Path(args.out_file)
                _ensure_secure_dir(out_p.parent)
                fd = os.open(str(out_p), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    fh.write(gen_pw + "\n")
                print(f"   Generated password written to {out_p} (mode 0600)")
            elif sys.stdout.isatty():
                print(f"   Generated password (shown ONCE, save in password manager): {gen_pw}")
            else:
                print("   Generated password suppressed (non-TTY stdout; pass --out-file to capture).", file=sys.stderr)
        return 0

    if args.cmd == "token":
        if args.token_cmd == "create":
            scopes = [s.strip() for s in args.scopes.split(",") if s.strip()]
            try:
                raw_tok, meta = mint_bearer_token(
                    args.name,
                    consumer=args.consumer,
                    scopes=scopes,
                    ttl_days=args.ttl_days,
                )
            except Exception as exc:
                print(f"Error: {exc}", file=sys.stderr)
                return 1
            print(f"✅ Minted token {meta['id']} ({meta['name']}, consumer={meta['consumer']}, scopes={','.join(meta['scopes'])})")
            if args.out_file:
                out_p = Path(args.out_file)
                _ensure_secure_dir(out_p.parent)
                fd = os.open(str(out_p), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    fh.write(raw_tok + "\n")
                print(f"   Token written to {out_p} (mode 0600)")
            else:
                print(f"   Token (shown ONCE): {raw_tok}")
            return 0
        if args.token_cmd == "list":
            toks = list_bearer_tokens()
            if args.as_json:
                print(json.dumps({"ok": True, "tokens": toks}, indent=2, ensure_ascii=False))
            else:
                if not toks:
                    print("No scoped Bearer tokens configured.")
                for t in toks:
                    print(
                        f"  {t['id']}  {t['status']:8s}  consumer={t['consumer']}  "
                        f"scopes={','.join(t['scopes'])}  name={t['name']}  expires={t['expires_at'] or 'never'}"
                    )
            return 0
        if args.token_cmd == "revoke":
            rev = revoke_bearer_token(args.identifier)
            if not rev:
                print(f"Token not found: {args.identifier}", file=sys.stderr)
                return 1
            print(f"✅ Revoked token {rev['id']} ({rev['name']})")
            return 0

    return 2


if __name__ == "__main__":
    raise SystemExit(_cli_main())
