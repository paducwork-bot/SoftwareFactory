#!/usr/bin/env python3
"""
Software Factory — Telegram MTProto & Multi-Bot Local MCP Server
================================================================
Zero-external-MCP-SDK stdio JSON-RPC 2.0 server (compatible with Antigravity,
OpenAI Codex, Claude Code, Gemini CLI, Cursor).

Uses Pyrogram (MTProto) from a WD_BLACK Python venv for full Telegram account
capabilities (dialogs, read/search messages, @BotFather automation, multi-bot
health checks) AND stdlib `urllib` for fast Bot API checks/sends.

Security & Stability:
  - Reads credentials from env OR directly from SoftwareFactory's
    `dashboard/data/tool-connectors-config.json` (chmod 600 on WD_BLACK), so
    secrets never need to be duplicated into ~/.codex/config.toml or other
    agent config files.
  - Never returns raw tokens, api_hash, or session strings in tool outputs.
  - Read-only by default: mutating actions (`tg_send_message`,
    `tg_create_bot_via_botfather`, `tg_configure_bot_via_botfather`) require
    `TELEGRAM_ALLOW_WRITE=true` in the active profile or environment.
  - Copies `.session` files into an isolated temp workspace before opening
    with Pyrogram so live project daemons (e.g. feedcontrolbot) never hit
    SQLite `database is locked`.
"""

from __future__ import annotations

import asyncio
import fcntl
import json
import os
import re
import shutil
import signal
import sqlite3
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable

SF_ROOT = Path(os.environ.get("SF_ROOT") or Path(__file__).resolve().parent.parent.parent)
CONFIG_PATH = Path(
    os.environ.get("SF_TOOL_CONNECTORS_CONFIG")
    or (SF_ROOT / "dashboard" / "data" / "tool-connectors-config.json")
)
WD_BLACK_TEMP = Path(os.environ.get("SF_STORAGE_VOLUME", "/Volumes/WD_BLACK")) / "System" / "Temp"
MASK_SENTINEL = "••••••••"

BOT_TOKEN_RE = re.compile(r"\b(\d{6,15}:[A-Za-z0-9_-]{30,80})\b")
BOT_USERNAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{4,31}$")
_BF_ERR_HINTS = (
    "sorry",
    "invalid",
    "error",
    "failed",
    "not found",
    "no bots",
    "don't have any bots",
    "too long",
    "incorrect",
    "too many",
    "limit",
    "can't",
    "cannot",
)
_BF_USERNAME_TAKEN_HINTS = (
    "already taken",
    "username is already",
    "choose something different",
    "try something different",
)


def _validate_bot_username(username: str) -> tuple[bool, str]:
    u = str(username or "").strip().lstrip("@")
    if not u:
        return False, "Username của bot không được để trống."
    if len(u) < 5 or len(u) > 32:
        return False, f"Username `{u}` phải dài từ 5 đến 32 ký tự."
    if not u.lower().endswith("bot"):
        return False, f"Telegram yêu cầu username của bot (`{u}`) phải kết thúc bằng `bot` (vd: sf_factory_agent_bot)."
    if not BOT_USERNAME_RE.fullmatch(u):
        return False, f"Username `{u}` chỉ được bắt đầu bằng chữ cái và chứa a-z, A-Z, 0-9 hoặc `_`."
    return True, u


def _build_candidate_usernames(
    primary: str,
    fallbacks: list[str] | None = None,
    *,
    auto_suffix: bool = True,
) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []

    def _add(raw: str) -> None:
        ok, clean = _validate_bot_username(raw)
        if ok and clean.lower() not in seen:
            seen.add(clean.lower())
            out.append(clean)

    _add(primary)
    for fb in (fallbacks or []):
        _add(str(fb or ""))

    if auto_suffix and out:
        base = out[0]
        stem = re.sub(r"_?bot$", "", base, flags=re.IGNORECASE).rstrip("_") or "sf_agent"
        import hashlib
        short_hash = hashlib.sha1(f"{base}:{int(time.time())}".encode("utf-8")).hexdigest()[:4]
        for suffix in ("_sf_bot", "_hq_bot", "_ops_bot", f"_{short_hash}_bot"):
            max_stem = 32 - len(suffix)
            cand = f"{stem[:max_stem].rstrip('_') or 'sf'}{suffix}"
            _add(cand)
    return out


def _is_botfather_username_taken(text: str) -> bool:
    low = str(text or "").lower()
    return any(h in low for h in _BF_USERNAME_TAKEN_HINTS)


def _is_botfather_error(text: str) -> bool:
    low = str(text or "").lower()
    return any(h in low for h in _BF_ERR_HINTS)


def _parse_commands_spec(raw: Any) -> list[dict[str, str]]:
    """Normalize BotFather command text or list of dicts into Bot API BotCommand objects."""
    cmds: list[dict[str, str]] = []
    if isinstance(raw, list):
        for item in raw:
            if not isinstance(item, dict):
                continue
            cmd = str(item.get("command") or "").strip().lstrip("/").lower()
            desc = str(item.get("description") or "").strip()
            if cmd and desc and re.fullmatch(r"[a-z0-9_]{1,32}", cmd):
                cmds.append({"command": cmd, "description": desc[:256]})
    elif isinstance(raw, str):
        for line in raw.splitlines():
            ln = line.strip()
            if not ln or "-" not in ln:
                continue
            left, right = ln.split("-", 1)
            cmd = left.strip().lstrip("/").lower()
            desc = right.strip()
            if cmd and desc and re.fullmatch(r"[a-z0-9_]{1,32}", cmd):
                cmds.append({"command": cmd, "description": desc[:256]})
    return cmds[:100]


def _configure_bot_via_bot_api(
    token: str,
    *,
    description: str = "",
    short_description: str = "",
    commands: Any = None,
) -> dict[str, Any]:
    """Configure bot metadata deterministically via official Telegram Bot API."""
    results: dict[str, Any] = {}
    if description.strip():
        r = _bot_api_call(token, "setMyDescription", {"description": description.strip()[:512]})
        results["description"] = {"ok": bool(r.get("ok")), "error": "" if r.get("ok") else str(r.get("description") or "")}
    if short_description.strip():
        r = _bot_api_call(token, "setMyShortDescription", {"short_description": short_description.strip()[:120]})
        results["short_description"] = {"ok": bool(r.get("ok")), "error": "" if r.get("ok") else str(r.get("description") or "")}
    parsed_cmds = _parse_commands_spec(commands)
    if parsed_cmds:
        r = _bot_api_call(token, "setMyCommands", {"commands": parsed_cmds})
        results["commands"] = {
            "ok": bool(r.get("ok")),
            "count": len(parsed_cmds),
            "error": "" if r.get("ok") else str(r.get("description") or ""),
        }
    return results


def _find_bot_token_by_username(bot_username: str) -> str:
    target = "@" + str(bot_username or "").strip().lstrip("@").lower()
    if target == "@":
        return ""
    cfg = _load_sf_config()
    tb = (cfg.get("connectors") or {}).get("telegram_bot") or {}
    for p in (tb.get("profiles") or []):
        if not isinstance(p, dict):
            continue
        ident = str(p.get("identity") or "").strip().lower()
        if ident == target:
            tok = str((p.get("env_overrides") or {}).get("TELEGRAM_BOT_TOKEN") or "").strip()
            if tok and tok != MASK_SENTINEL:
                return tok
    return ""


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


def _write_sf_config_unlocked(cfg: dict[str, Any]) -> None:
    CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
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


def _locked_update_sf_config(mutator: Callable[[dict[str, Any]], Any]) -> Any:
    """Hold LOCK_EX across load-modify-save of tool-connectors-config.json."""
    CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    lock_path = CONFIG_PATH.with_suffix(".lock")
    with open(lock_path, "a+") as lock_f:
        fcntl.flock(lock_f.fileno(), fcntl.LOCK_EX)
        try:
            cfg: dict[str, Any] = {"version": 1, "connectors": {}, "custom_connectors": {}}
            if CONFIG_PATH.is_file():
                try:
                    loaded = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
                    if isinstance(loaded, dict):
                        cfg = loaded
                        cfg.setdefault("connectors", {})
                except Exception:
                    pass
            res = mutator(cfg)
            _write_sf_config_unlocked(cfg)
            return res
        finally:
            try:
                fcntl.flock(lock_f.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass


def _resolve_profile_env(connector_id: str, profile_id: str = "") -> tuple[dict[str, str], dict[str, Any], bool]:
    """Resolve effective (env_overrides, profile_meta, resolved_from_config) for a connector/profile."""
    cfg = _load_sf_config()
    ccfg = (cfg.get("connectors") or {}).get(connector_id) or {}
    profiles = ccfg.get("profiles") if isinstance(ccfg.get("profiles"), list) else []

    chosen: dict[str, Any] = {}
    if profile_id:
        for p in profiles:
            if isinstance(p, dict) and (p.get("id") == profile_id or str(p.get("label") or "").lower() == profile_id.lower()):
                chosen = p
                break
    if not chosen and profiles:
        def_id = str(ccfg.get("default_profile_id") or "")
        for p in profiles:
            if isinstance(p, dict) and p.get("id") == def_id:
                chosen = p
                break
        if not chosen:
            for p in profiles:
                if isinstance(p, dict) and p.get("enabled", True):
                    chosen = p
                    break
        if not chosen and profiles and isinstance(profiles[0], dict):
            chosen = profiles[0]

    env_map: dict[str, str] = {}
    for k, v in (ccfg.get("env_overrides") or {}).items():
        if k and v and v != MASK_SENTINEL:
            env_map[str(k)] = str(v)
    for k, v in (chosen.get("env_overrides") or {}).items():
        if k and v and v != MASK_SENTINEL:
            env_map[str(k)] = str(v)

    from_config = bool(chosen or (ccfg.get("env_overrides") or {}))

    # Explicit process environment fallback only when no explicit profile_id was requested.
    # Never let host process TELEGRAM_ALLOW_WRITE override a profile resolved from tool-connectors-config.json.
    if not profile_id:
        fallback_keys = (
            "TELEGRAM_API_ID",
            "TELEGRAM_API_HASH",
            "TELEGRAM_SESSION_STRING",
            "TELEGRAM_SESSION_FILE",
            "TELEGRAM_BOT_TOKEN",
            "TELEGRAM_CHAT_ID",
        )
        for k in fallback_keys:
            if not env_map.get(k) and os.environ.get(k):
                env_map[k] = os.environ[k]
        if not from_config and os.environ.get("TELEGRAM_ALLOW_WRITE"):
            env_map["TELEGRAM_ALLOW_WRITE"] = os.environ["TELEGRAM_ALLOW_WRITE"]
    return env_map, chosen, from_config


def _is_write_allowed(env_map: dict[str, str], *, from_config: bool = True) -> bool:
    if from_config:
        raw = str(env_map.get("TELEGRAM_ALLOW_WRITE") or "").strip().lower()
    else:
        raw = str(env_map.get("TELEGRAM_ALLOW_WRITE") or os.environ.get("TELEGRAM_ALLOW_WRITE") or "").strip().lower()
    return raw in ("1", "true", "yes", "on")


def _redact_bot_secret(text: str, token: str = "") -> str:
    out = str(text or "")
    if token:
        out = out.replace(token, "[REDACTED_TOKEN]")
    out = BOT_TOKEN_RE.sub("[REDACTED_TOKEN]", out)
    out = re.sub(r"/bot[^/\s]+/", "/bot[REDACTED_TOKEN]/", out)
    return out


def _bot_api_call(token: str, method: str, params: dict[str, Any] | None = None, timeout: float = 10.0) -> dict[str, Any]:
    url = f"https://api.telegram.org/bot{token}/{method}"
    data = json.dumps(params).encode("utf-8") if params else None
    headers = {"Content-Type": "application/json"} if params else {}
    req = urllib.request.Request(url, data=data, headers=headers, method="POST" if params else "GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read(65536).decode("utf-8", errors="replace"))
    except urllib.error.HTTPError as exc:
        try:
            body = exc.read(4096).decode("utf-8", errors="replace")
            code = exc.code
        finally:
            try:
                exc.close()
            except Exception:
                pass
        try:
            parsed_err = json.loads(body)
            if isinstance(parsed_err, dict) and parsed_err.get("description"):
                parsed_err["description"] = _redact_bot_secret(str(parsed_err["description"]), token)
            return parsed_err
        except Exception:
            return {"ok": False, "error_code": code, "description": _redact_bot_secret(body or str(exc), token)}
    except Exception as exc:
        return {"ok": False, "description": _redact_bot_secret(str(exc), token)}


def _create_pyrogram_client(env_map: dict[str, str]) -> tuple[Any, str | None]:
    """Instantiate a Pyrogram Client from session_string, session_file snapshot, or bot_token."""
    try:
        from pyrogram import Client  # type: ignore
        import pyrogram.utils as pyrogram_utils  # type: ignore
    except ImportError as exc:
        raise RuntimeError(
            "Pyrogram chưa được cài trong Python interpreter này. "
            "Hãy cấu hình MCP command dùng Python `.venv` trên WD_BLACK có sẵn Pyrogram."
        ) from exc

    pyrogram_utils.MIN_CHANNEL_ID = min(pyrogram_utils.MIN_CHANNEL_ID, -100999999999999)

    raw_api_id = str(env_map.get("TELEGRAM_API_ID") or "").strip()
    api_hash = str(env_map.get("TELEGRAM_API_HASH") or "").strip()
    if not raw_api_id or not api_hash:
        raise RuntimeError("Thiếu TELEGRAM_API_ID hoặc TELEGRAM_API_HASH. Hãy cấu hình trong Tools & MCP -> Telegram Account (MTProto).")
    try:
        api_id = int(raw_api_id)
    except ValueError as exc:
        raise RuntimeError("TELEGRAM_API_ID phải là số nguyên (lấy tại my.telegram.org).") from exc

    session_string = str(env_map.get("TELEGRAM_SESSION_STRING") or "").strip()
    session_file = str(env_map.get("TELEGRAM_SESSION_FILE") or "").strip()
    bot_token = str(env_map.get("TELEGRAM_BOT_TOKEN") or "").strip()

    if session_string:
        client = Client(
            name="sf_mtproto_mem",
            api_id=api_id,
            api_hash=api_hash,
            session_string=session_string,
            in_memory=True,
            no_updates=True,
        )
        return client, None

    if session_file:
        src = Path(session_file).expanduser()
        if not src.is_file():
            raise RuntimeError(f"Không tìm thấy file session: {src}")
        if WD_BLACK_TEMP.is_dir():
            tmp_base = WD_BLACK_TEMP
        elif os.environ.get("SF_ALLOW_TEMP_FALLBACK") == "1":
            tmp_base = Path(tempfile.gettempdir())
        else:
            raise RuntimeError(f"WD_BLACK temp directory unavailable (fail-closed storage policy): {WD_BLACK_TEMP}")
        tmp_base.mkdir(parents=True, exist_ok=True)
        workdir = tempfile.mkdtemp(prefix="sf-tg-sess-", dir=str(tmp_base))
        try:
            os.chmod(workdir, 0o700)
        except OSError:
            pass
        snap = Path(workdir) / "session.session"
        fd = os.open(str(snap), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        os.close(fd)
        src_uri = f"file:{urllib.parse.quote(str(src.resolve()))}?mode=ro"
        try:
            with sqlite3.connect(src_uri, uri=True, timeout=5.0) as src_conn:
                with sqlite3.connect(str(snap), timeout=5.0) as dst_conn:
                    src_conn.backup(dst_conn)
        except Exception:
            shutil.rmtree(workdir, ignore_errors=True)
            raise
        try:
            os.chmod(snap, 0o600)
        except OSError:
            pass
        client = Client(
            name="session",
            api_id=api_id,
            api_hash=api_hash,
            workdir=workdir,
            no_updates=True,
        )
        return client, workdir

    if bot_token:
        client = Client(
            name="sf_mtproto_bot",
            api_id=api_id,
            api_hash=api_hash,
            bot_token=bot_token,
            in_memory=True,
            no_updates=True,
        )
        return client, None

    raise RuntimeError(
        "Chưa có TELEGRAM_SESSION_STRING hoặc TELEGRAM_SESSION_FILE. "
        "Hãy dùng nút 'Đăng nhập User Account (OTP)' trong Tools & MCP -> Telegram Account (MTProto)."
    )


_PYROGRAM_POOL: dict[str, dict[str, Any]] = {}
_PYROGRAM_IDLE_TTL = 300.0


def _cred_pool_key(env_map: dict[str, str]) -> str:
    import hashlib
    raw = "|".join([
        str(env_map.get("TELEGRAM_API_ID") or ""),
        str(env_map.get("TELEGRAM_API_HASH") or ""),
        str(env_map.get("TELEGRAM_SESSION_STRING") or ""),
        str(env_map.get("TELEGRAM_SESSION_FILE") or ""),
        str(env_map.get("TELEGRAM_BOT_TOKEN") or ""),
    ])
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


async def _close_pooled_entry(entry: dict[str, Any]) -> None:
    try:
        await entry["client"].stop()
    except Exception:
        pass
    if entry.get("tmp_workdir"):
        shutil.rmtree(entry["tmp_workdir"], ignore_errors=True)


async def _evict_stale_pyrogram_clients() -> None:
    now = time.monotonic()
    stale_keys = [k for k, v in _PYROGRAM_POOL.items() if (now - float(v.get("last_used") or 0)) > _PYROGRAM_IDLE_TTL]
    for k in stale_keys:
        entry = _PYROGRAM_POOL.pop(k, None)
        if entry:
            await _close_pooled_entry(entry)


async def _shutdown_pyrogram_pool() -> None:
    for k in list(_PYROGRAM_POOL.keys()):
        entry = _PYROGRAM_POOL.pop(k, None)
        if entry:
            await _close_pooled_entry(entry)


def _is_flood_wait(exc: Exception) -> bool:
    if type(exc).__name__ == "FloodWait":
        return True
    try:
        from pyrogram.errors import FloodWait  # type: ignore
        return isinstance(exc, FloodWait)
    except Exception:
        return False


def _is_retryable_transport_error(exc: Exception) -> bool:
    if _is_flood_wait(exc):
        return False
    if isinstance(exc, (ConnectionError, TimeoutError, OSError)):
        return True
    cname = type(exc).__name__
    if cname in ("ConnectionError", "TimeoutError", "InternalServerError", "ServiceUnavailable", "BadMsgNotification"):
        return True
    low = str(exc).lower()
    return any(tok in low for tok in ("not connected", "disconnected", "connection lost", "connection reset", "broken pipe", "transport"))


async def _start_pyrogram_client(env_map: dict[str, str]) -> dict[str, Any]:
    client, tmp_workdir = _create_pyrogram_client(env_map)
    try:
        await client.start()
    except Exception:
        try:
            await client.stop()
        except Exception:
            pass
        if tmp_workdir:
            shutil.rmtree(tmp_workdir, ignore_errors=True)
        raise
    return {"client": client, "tmp_workdir": tmp_workdir, "last_used": time.monotonic()}


async def _with_pyrogram(env_map: dict[str, str], coro_fn, *, allow_retry: bool = True):
    """Reuse a warm Pyrogram client per credential set (avoids 1-3s DC reconnect per tool call & FloodWait)."""
    await _evict_stale_pyrogram_clients()
    key = _cred_pool_key(env_map)
    entry = _PYROGRAM_POOL.get(key)
    if entry is None:
        entry = await _start_pyrogram_client(env_map)
        _PYROGRAM_POOL[key] = entry
    try:
        entry["last_used"] = time.monotonic()
        return await coro_fn(entry["client"])
    except Exception as exc:
        if _is_flood_wait(exc):
            raise
        if not _is_retryable_transport_error(exc):
            raise
        stale = _PYROGRAM_POOL.pop(key, None)
        if stale:
            await _close_pooled_entry(stale)
        if not allow_retry:
            raise
        # Idempotent read retry on transport/connection failure
        entry = await _start_pyrogram_client(env_map)
        _PYROGRAM_POOL[key] = entry
        try:
            return await coro_fn(entry["client"])
        except Exception:
            failed = _PYROGRAM_POOL.pop(key, None)
            if failed:
                await _close_pooled_entry(failed)
            raise


def _run_async(coro):
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    # Fallback when called synchronously from a thread with a running loop
    box: dict[str, Any] = {}
    def _runner():
        try:
            box["val"] = asyncio.run(coro)
        except BaseException as exc:
            box["err"] = exc
    t = threading.Thread(target=_runner)
    t.start()
    t.join()
    if "err" in box:
        raise box["err"]
    return box.get("val")


def _normalize_chat_id(raw: Any) -> int | str:
    s = str(raw or "").strip()
    if s.lstrip("-").isdigit():
        return int(s)
    return s


def _mask_phone(phone: str | None) -> str:
    if not phone:
        return ""
    digits = re.sub(r"\D+", "", str(phone))
    if len(digits) <= 4:
        return "***"
    return f"+{digits[:2]}•••••{digits[-3:]}"


# ── Tool Implementations ─────────────────────────────────────────────────

def _tool_list_profiles(_args: dict[str, Any]) -> dict[str, Any]:
    cfg = _load_sf_config()
    out: dict[str, list[dict[str, Any]]] = {"mtproto_accounts": [], "bots": []}
    for cid, bucket in (("telegram_mtproto", "mtproto_accounts"), ("telegram_bot", "bots")):
        ccfg = (cfg.get("connectors") or {}).get(cid) or {}
        def_id = str(ccfg.get("default_profile_id") or "")
        for p in (ccfg.get("profiles") or []):
            if not isinstance(p, dict):
                continue
            e = p.get("env_overrides") or {}
            out[bucket].append({
                "id": p.get("id", ""),
                "label": p.get("label", ""),
                "is_default": p.get("id") == def_id,
                "enabled": bool(p.get("enabled", True)),
                "account_type": p.get("account_type", "bot" if cid == "telegram_bot" else "unknown"),
                "identity": p.get("identity", ""),
                "scope": p.get("scope", "global"),
                "projects": p.get("projects") or [],
                "role": p.get("role", ""),
                "admin_user_id": p.get("admin_user_id", e.get("TELEGRAM_USER_ID", e.get("TELEGRAM_ADMIN_IDS", ""))),
                "has_session_string": bool(e.get("TELEGRAM_SESSION_STRING")),
                "has_session_file": bool(e.get("TELEGRAM_SESSION_FILE")),
                "has_bot_token": bool(e.get("TELEGRAM_BOT_TOKEN")),
                "allow_write": _is_write_allowed(e, from_config=True),
                "notes": p.get("notes", ""),
            })
    return {"ok": True, **out}


async def _tool_whoami(args: dict[str, Any]) -> dict[str, Any]:
    mode = str(args.get("mode") or "mtproto").strip().lower()
    profile_id = str(args.get("profile_id") or "").strip()

    if mode == "bot_api":
        env_map, prof, _ = _resolve_profile_env("telegram_bot", profile_id)
        tok = env_map.get("TELEGRAM_BOT_TOKEN") or ""
        if not tok:
            return {"ok": False, "error": "Missing TELEGRAM_BOT_TOKEN in selected telegram_bot profile"}
        res = await asyncio.to_thread(_bot_api_call, tok, "getMe")
        if not res.get("ok"):
            return {"ok": False, "error": _redact_bot_secret(str(res.get("description") or "getMe failed"), tok)}
        me = res.get("result") or {}
        return {
            "ok": True,
            "mode": "bot_api",
            "profile_id": prof.get("id") or "default",
            "id": me.get("id"),
            "username": me.get("username"),
            "first_name": me.get("first_name"),
            "is_bot": bool(me.get("is_bot", True)),
            "can_join_groups": me.get("can_join_groups"),
            "can_read_all_group_messages": me.get("can_read_all_group_messages"),
        }

    env_map, prof, from_cfg = _resolve_profile_env("telegram_mtproto", profile_id)

    async def _op(client):
        me = await client.get_me()
        return {
            "ok": True,
            "mode": "mtproto",
            "profile_id": prof.get("id") or "default",
            "id": me.id,
            "username": me.username or "",
            "first_name": me.first_name or "",
            "last_name": me.last_name or "",
            "is_bot": bool(me.is_bot),
            "phone": _mask_phone(getattr(me, "phone_number", None)),
            "can_use_botfather": not bool(me.is_bot),
            "allow_write": _is_write_allowed(env_map, from_config=from_cfg),
        }

    return await _with_pyrogram(env_map, _op, allow_retry=True)


async def _tool_list_chats(args: dict[str, Any]) -> dict[str, Any]:
    profile_id = str(args.get("profile_id") or "").strip()
    limit = max(1, min(100, int(args.get("limit") or 30)))
    query = str(args.get("query") or "").strip().lower()
    chat_type_filter = str(args.get("chat_type") or "").strip().lower()
    env_map, _, _ = _resolve_profile_env("telegram_mtproto", profile_id)

    async def _op(client):
        me = await client.get_me()
        if me.is_bot:
            return {
                "ok": False,
                "error": "Session hiện tại là Bot MTProto (is_bot=true) nên Telegram không cho phép gọi get_dialogs. "
                         "Hãy đăng nhập bằng User Account (SĐT + OTP) trong Tools & MCP -> Telegram Account (MTProto).",
            }
        items = []
        async for dialog in client.get_dialogs(limit=max(limit * 2, 60)):
            chat = dialog.chat
            ctype = str(getattr(chat.type, "value", chat.type) or "").lower()
            title = chat.title or " ".join(x for x in (chat.first_name, chat.last_name) if x) or (chat.username or str(chat.id))
            uname = chat.username or ""
            if chat_type_filter and chat_type_filter not in ctype:
                continue
            if query and query not in title.lower() and query not in uname.lower() and query not in str(chat.id):
                continue
            items.append({
                "chat_id": chat.id,
                "title": title,
                "username": uname,
                "type": ctype,
                "unread_count": dialog.unread_messages_count,
            })
            if len(items) >= limit:
                break
        return {"ok": True, "count": len(items), "chats": items}

    return await _with_pyrogram(env_map, _op, allow_retry=True)


async def _tool_get_chat_info(args: dict[str, Any]) -> dict[str, Any]:
    profile_id = str(args.get("profile_id") or "").strip()
    chat_id = _normalize_chat_id(args.get("chat_id"))
    if not str(chat_id):
        return {"ok": False, "error": "chat_id is required"}
    env_map, _, _ = _resolve_profile_env("telegram_mtproto", profile_id)

    async def _op(client):
        chat = await client.get_chat(chat_id)
        return {
            "ok": True,
            "chat_id": chat.id,
            "type": str(getattr(chat.type, "value", chat.type) or ""),
            "title": chat.title or " ".join(x for x in (chat.first_name, chat.last_name) if x),
            "username": chat.username or "",
            "members_count": getattr(chat, "members_count", None),
            "description": (getattr(chat, "description", None) or "")[:500],
            "is_verified": bool(getattr(chat, "is_verified", False)),
            "is_forum": bool(getattr(chat, "is_forum", False)),
        }

    return await _with_pyrogram(env_map, _op, allow_retry=True)


async def _tool_read_messages(args: dict[str, Any]) -> dict[str, Any]:
    profile_id = str(args.get("profile_id") or "").strip()
    chat_id = _normalize_chat_id(args.get("chat_id"))
    if not str(chat_id):
        return {"ok": False, "error": "chat_id is required"}
    limit = max(1, min(50, int(args.get("limit") or 15)))
    query = str(args.get("query") or "").strip()
    env_map, _, _ = _resolve_profile_env("telegram_mtproto", profile_id)

    async def _op(client):
        me = await client.get_me()
        if me.is_bot:
            return {
                "ok": False,
                "error": "Session hiện tại là Bot MTProto (is_bot=true) không thể đọc lịch sử chat. "
                         "Hãy đăng nhập User Account (SĐT + OTP) trong Tools & MCP.",
            }
        msgs = []
        iterator = (
            client.search_messages(chat_id, query=query, limit=limit)
            if query
            else client.get_chat_history(chat_id, limit=limit)
        )
        async for m in iterator:
            sender = ""
            if m.from_user:
                sender = m.from_user.username or m.from_user.first_name or str(m.from_user.id)
            elif m.sender_chat:
                sender = m.sender_chat.title or str(m.sender_chat.id)
            text = (m.text or m.caption or "").strip()
            # Never leak bot tokens accidentally in message history dumps
            text = BOT_TOKEN_RE.sub("[REDACTED_BOT_TOKEN]", text)
            msgs.append({
                "id": m.id,
                "date": str(m.date or ""),
                "sender": sender,
                "text": text[:1000],
                "has_media": bool(m.media),
            })
        return {"ok": True, "chat_id": chat_id, "count": len(msgs), "messages": msgs}

    return await _with_pyrogram(env_map, _op, allow_retry=True)


async def _tool_list_my_bots(args: dict[str, Any]) -> dict[str, Any]:
    profile_id = str(args.get("profile_id") or "").strip()
    env_map, _, from_cfg = _resolve_profile_env("telegram_mtproto", profile_id)
    if not _is_write_allowed(env_map, from_config=from_cfg):
        return {
            "ok": False,
            "error": (
                "Quyền ghi / gửi lệnh tới @BotFather đang TẮT (TELEGRAM_ALLOW_WRITE=false). "
                "Bật quyền ghi trong Tools & MCP -> Telegram Account (MTProto) nếu bạn thật sự muốn gọi /mybots."
            ),
        }

    async def _op(client):
        me = await client.get_me()
        if me.is_bot:
            return {
                "ok": False,
                "error": "Cần User Account (is_bot=false) để hỏi @BotFather danh sách bot. "
                         "Hãy đăng nhập User Account (OTP) trong Tools & MCP -> Telegram Account (MTProto).",
            }
        sent = await client.send_message("BotFather", "/mybots")
        await asyncio.sleep(1.8)
        reply = None
        async for m in client.get_chat_history("BotFather", limit=5):
            if m.id > sent.id and (m.from_user and m.from_user.is_bot):
                reply = m
                break
        if not reply:
            return {"ok": False, "error": "@BotFather không phản hồi kịp, thử lại sau vài giây."}

        bots: list[str] = []
        markup = getattr(reply, "reply_markup", None)
        if markup and getattr(markup, "inline_keyboard", None):
            for row in markup.inline_keyboard:
                for btn in row:
                    txt = str(getattr(btn, "text", "") or "").strip()
                    if txt.startswith("@") or txt.lower().endswith("bot"):
                        bots.append(txt)
        return {
            "ok": True,
            "count": len(bots),
            "bots": bots,
            "botfather_text": (reply.text or "")[:400],
        }

    return await _with_pyrogram(env_map, _op, allow_retry=True)


async def _ask_botfather(client, text: str, *, timeout: float = 10.0, poll_interval: float = 0.35):
    """Send a message to @BotFather and wait for its reply message."""
    sent = await client.send_message("BotFather", text)
    deadline = time.monotonic() + max(timeout, 2.0)
    while time.monotonic() < deadline:
        await asyncio.sleep(poll_interval)
        async for m in client.get_chat_history("BotFather", limit=5):
            if m.id > sent.id and (m.from_user and m.from_user.is_bot):
                return m
    return None


async def _tool_create_bot_via_botfather(args: dict[str, Any]) -> dict[str, Any]:
    profile_id = str(args.get("profile_id") or "").strip()
    bot_name = str(args.get("name") or "").strip()
    raw_username = str(args.get("username") or "").strip().lstrip("@")
    fallback_usernames = args.get("fallback_usernames") if isinstance(args.get("fallback_usernames"), list) else []
    auto_suffix = bool(args.get("auto_suffix", True))
    save_to_registry = bool(args.get("save_to_registry", True))
    project_slug = str(args.get("project") or "").strip()
    role = str(args.get("role") or "").strip()
    bot_profile_id = str(args.get("bot_profile_id") or "").strip()
    description = str(args.get("description") or "").strip()
    short_description = str(args.get("short_description") or args.get("about_text") or "").strip()
    commands_spec = args.get("commands")
    requested_admin_chat_id = str(args.get("admin_chat_id") or "").strip()
    start_bot_dm = bool(args.get("start_bot_dm", True))
    set_default = bool(args.get("set_default", False))
    allow_write_bot = bool(args.get("allow_write", role == "factory_agent"))

    if not bot_name or not raw_username:
        return {"ok": False, "error": "Cần cung cấp `name` và `username` (phải kết thúc bằng `bot`)."}

    ok_u, u_or_err = _validate_bot_username(raw_username)
    if not ok_u:
        return {"ok": False, "error": u_or_err}

    candidates = _build_candidate_usernames(u_or_err, [str(x) for x in fallback_usernames], auto_suffix=auto_suffix)

    env_map, _, from_cfg = _resolve_profile_env("telegram_mtproto", profile_id)
    if not _is_write_allowed(env_map, from_config=from_cfg):
        return {
            "ok": False,
            "error": "Quyền ghi / thao tác @BotFather đang TẮT (TELEGRAM_ALLOW_WRITE=false). "
                     "Hãy bật tuỳ chọn 'Cho phép Agent ghi & tạo bot qua @BotFather' trong Tools & MCP -> Telegram Account (MTProto).",
        }

    async def _op(client):
        me = await client.get_me()
        if me.is_bot:
            return {
                "ok": False,
                "error": "Session MTProto hiện tại là Bot (is_bot=true), Telegram không cho Bot nhắn @BotFather. "
                         "Hãy đăng nhập User Account (SĐT + OTP) trong Tools & MCP -> Telegram Account (MTProto) hoặc chạy scripts/telegram-mtproto-login.py.",
            }

        # Clear any leftover @BotFather state cleanly before starting /newbot
        try:
            await _ask_botfather(client, "/cancel", timeout=4.0, poll_interval=0.25)
        except Exception:
            pass

        in_dialog = False
        attempted: list[str] = []
        new_token = ""
        final_username = ""
        last_reply_text = ""

        try:
            r1 = await _ask_botfather(client, "/newbot", timeout=10.0)
            if not r1 or not (r1.text or "").strip():
                return {"ok": False, "error": "@BotFather không phản hồi lệnh /newbot."}
            r1_text = _redact_bot_secret(r1.text or "")
            if _is_botfather_error(r1_text):
                return {"ok": False, "error": "@BotFather từ chối lệnh /newbot.", "botfather_reply": r1_text[:500]}
            in_dialog = True

            r2 = await _ask_botfather(client, bot_name, timeout=10.0)
            if not r2 or not (r2.text or "").strip():
                return {"ok": False, "error": "@BotFather không phản hồi sau khi gửi tên bot."}
            r2_text = _redact_bot_secret(r2.text or "")
            if _is_botfather_error(r2_text):
                return {"ok": False, "error": "@BotFather không chấp nhận tên bot.", "botfather_reply": r2_text[:500]}

            for cand in candidates:
                attempted.append(cand)
                r3 = await _ask_botfather(client, cand, timeout=10.0)
                if not r3 or not (r3.text or "").strip():
                    return {
                        "ok": False,
                        "error": f"@BotFather không phản hồi sau khi gửi username @{cand}.",
                        "attempted_usernames": attempted,
                    }
                bf_text = r3.text or ""
                last_reply_text = _redact_bot_secret(bf_text)
                m_tok = BOT_TOKEN_RE.search(bf_text)
                if m_tok:
                    new_token = m_tok.group(1)
                    final_username = cand
                    in_dialog = False
                    break
                if _is_botfather_username_taken(bf_text):
                    # BotFather keeps waiting for another username in the same /newbot flow
                    continue
                return {
                    "ok": False,
                    "error": f"@BotFather từ chối username @{cand}.",
                    "attempted_usernames": attempted,
                    "botfather_reply": last_reply_text[:500],
                }
        finally:
            if in_dialog:
                try:
                    await _ask_botfather(client, "/cancel", timeout=4.0, poll_interval=0.25)
                except Exception:
                    pass

        if not new_token:
            return {
                "ok": False,
                "error": "@BotFather báo tất cả username đề xuất đều đã tồn tại.",
                "attempted_usernames": attempted,
                "botfather_reply": last_reply_text[:500],
            }

        # Verify via Bot API getMe & optionally apply description/about/commands deterministically
        me_bot = await asyncio.to_thread(_bot_api_call, new_token, "getMe")
        bot_info = me_bot.get("result") if me_bot.get("ok") else {}
        bot_id = bot_info.get("id")
        if bot_info.get("username"):
            final_username = str(bot_info["username"])

        api_setup = {}
        if description or short_description or commands_spec:
            api_setup = await asyncio.to_thread(
                _configure_bot_via_bot_api,
                new_token,
                description=description,
                short_description=short_description,
                commands=commands_spec,
            )

        # Auto-send /start from admin's MTProto account so the new bot can immediately DM the admin
        dm_bootstrapped = False
        dm_error = ""
        if start_bot_dm and final_username:
            try:
                await client.send_message(final_username, "/start")
                dm_bootstrapped = True
            except Exception as dm_exc:
                dm_error = _redact_bot_secret(str(dm_exc), new_token)[:200]

        resolved_admin_id = requested_admin_chat_id or str(me.id)
        saved_profile_id = ""
        if save_to_registry:
            pid = (
                re.sub(r"[^a-zA-Z0-9_-]+", "_", bot_profile_id.lower()).strip("_")
                if bot_profile_id
                else (re.sub(r"[^a-zA-Z0-9_-]+", "_", final_username.lower()).strip("_") or f"bot_{int(time.time())}")
            )
            env_overrides = {
                "TELEGRAM_BOT_TOKEN": new_token,
                "TELEGRAM_CHAT_ID": resolved_admin_id,
                "TELEGRAM_ADMIN_IDS": resolved_admin_id,
                "TELEGRAM_ALLOW_WRITE": "true" if allow_write_bot else "false",
            }
            profile_scope = "projects" if project_slug else "global"
            profile_projects = [project_slug] if project_slug else (["factory"] if role == "factory_agent" else [])

            def _mutate(cfg: dict[str, Any]) -> None:
                tb = cfg.setdefault("connectors", {}).setdefault("telegram_bot", {})
                tb["enabled"] = True
                profiles = tb.setdefault("profiles", [])
                profiles = [p for p in profiles if not (isinstance(p, dict) and p.get("id") == pid)]
                profiles.append({
                    "id": pid,
                    "label": bot_name,
                    "account_type": "bot",
                    "role": role,
                    "identity": f"@{final_username}",
                    "bot_id": bot_id,
                    "admin_user_id": resolved_admin_id,
                    "enabled": True,
                    "scope": profile_scope,
                    "projects": profile_projects,
                    "env_overrides": env_overrides,
                    "notes": f"Auto-created via @BotFather ({time.strftime('%Y-%m-%d %H:%M')}) · Admin ID: {resolved_admin_id}",
                })
                tb["profiles"] = profiles
                if set_default or not tb.get("default_profile_id"):
                    tb["default_profile_id"] = pid

            await asyncio.to_thread(_locked_update_sf_config, _mutate)
            saved_profile_id = pid

        return {
            "ok": True,
            "bot_name": bot_name,
            "bot_username": f"@{final_username}",
            "bot_id": bot_id,
            "admin_user_id": resolved_admin_id,
            "attempted_usernames": attempted,
            "saved_to_registry": save_to_registry,
            "profile_id": saved_profile_id,
            "allow_write": allow_write_bot,
            "dm_bootstrapped": dm_bootstrapped,
            "dm_error": dm_error,
            "bot_api_setup": api_setup,
            "token_masked": f"{new_token[:8]}••••••{new_token[-4:]}",
            "note": "Bot token đã được lưu an toàn (chmod 600) vào SoftwareFactory -> Tools & MCP -> Telegram Bot.",
        }

    return await _with_pyrogram(env_map, _op, allow_retry=False)


async def _tool_configure_bot_via_botfather(args: dict[str, Any]) -> dict[str, Any]:
    profile_id = str(args.get("profile_id") or "").strip()
    bot_username = "@" + str(args.get("bot_username") or "").strip().lstrip("@")
    action = str(args.get("action") or "").strip().lower()
    value = str(args.get("value") or "").strip()

    allowed_actions = {
        "setdescription": "/setdescription",
        "setabouttext": "/setabouttext",
        "setcommands": "/setcommands",
    }
    if action not in allowed_actions or bot_username == "@" or not value:
        return {"ok": False, "error": "Cần `bot_username`, `action` (setdescription|setabouttext|setcommands), và `value`."}

    env_map, _, from_cfg = _resolve_profile_env("telegram_mtproto", profile_id)
    if not _is_write_allowed(env_map, from_config=from_cfg):
        return {"ok": False, "error": "TELEGRAM_ALLOW_WRITE đang TẮT. Hãy bật trong Tools & MCP -> Telegram Account (MTProto)."}

    # Fast deterministic path: if the bot's token is already in SoftwareFactory's registry, use official Bot API directly!
    local_token = _find_bot_token_by_username(bot_username)
    if local_token:
        setup_res = await asyncio.to_thread(
            _configure_bot_via_bot_api,
            local_token,
            description=value if action == "setdescription" else "",
            short_description=value if action == "setabouttext" else "",
            commands=value if action == "setcommands" else None,
        )
        key_map = {"setdescription": "description", "setabouttext": "short_description", "setcommands": "commands"}
        entry = setup_res.get(key_map[action]) or {}
        if entry.get("ok"):
            return {
                "ok": True,
                "mode": "bot_api",
                "bot_username": bot_username,
                "action": action,
                "result": entry,
            }

    async def _op(client):
        me = await client.get_me()
        if me.is_bot:
            return {"ok": False, "error": "Cần User Account (is_bot=false) để cấu hình bot qua @BotFather."}

        try:
            await _ask_botfather(client, "/cancel", timeout=4.0, poll_interval=0.25)
        except Exception:
            pass

        in_dialog = False
        try:
            r1 = await _ask_botfather(client, allowed_actions[action], timeout=10.0)
            if not r1 or not (r1.text or "").strip():
                return {"ok": False, "error": f"@BotFather không phản hồi lệnh {allowed_actions[action]}"}
            r1_text = _redact_bot_secret(r1.text or "")
            if _is_botfather_error(r1_text):
                return {"ok": False, "error": "@BotFather từ chối lệnh cấu hình.", "botfather_reply": r1_text[:400]}
            in_dialog = True

            r2 = await _ask_botfather(client, bot_username, timeout=10.0)
            if not r2 or not (r2.text or "").strip():
                return {"ok": False, "error": f"@BotFather không phản hồi sau khi chọn {bot_username}"}
            r2_text = _redact_bot_secret(r2.text or "")
            if _is_botfather_error(r2_text):
                return {"ok": False, "error": f"@BotFather không chấp nhận bot {bot_username}.", "botfather_reply": r2_text[:400]}

            r3 = await _ask_botfather(client, value, timeout=10.0)
            if not r3 or not (r3.text or "").strip():
                return {"ok": False, "error": "@BotFather không phản hồi sau khi gửi giá trị cấu hình"}
            r3_text = _redact_bot_secret(r3.text or "")
            if _is_botfather_error(r3_text):
                return {"ok": False, "error": "@BotFather báo lỗi khi cập nhật cấu hình bot.", "botfather_reply": r3_text[:400]}
            in_dialog = False

            return {
                "ok": True,
                "mode": "botfather_mtproto",
                "bot_username": bot_username,
                "action": action,
                "botfather_reply": r3_text[:400],
            }
        finally:
            if in_dialog:
                try:
                    await _ask_botfather(client, "/cancel", timeout=4.0, poll_interval=0.25)
                except Exception:
                    pass

    return await _with_pyrogram(env_map, _op, allow_retry=False)


def _tool_check_bot_health(args: dict[str, Any]) -> dict[str, Any]:
    target_pid = str(args.get("profile_id") or "").strip()
    cfg = _load_sf_config()
    tb = (cfg.get("connectors") or {}).get("telegram_bot") or {}
    profiles = tb.get("profiles") if isinstance(tb.get("profiles"), list) else []

    candidates: list[tuple[str, str, str]] = []
    for p in profiles:
        if not isinstance(p, dict):
            continue
        pid = str(p.get("id") or "")
        if target_pid and pid != target_pid:
            continue
        tok = str((p.get("env_overrides") or {}).get("TELEGRAM_BOT_TOKEN") or "")
        if tok and tok != MASK_SENTINEL:
            candidates.append((pid, str(p.get("label") or pid), tok))

    if not candidates:
        top_tok = str((tb.get("env_overrides") or {}).get("TELEGRAM_BOT_TOKEN") or "")
        if top_tok and top_tok != MASK_SENTINEL:
            candidates.append(("default", "Default Telegram Bot", top_tok))

    if not candidates:
        return {"ok": False, "error": "Chưa có bot profile nào được cấu hình TELEGRAM_BOT_TOKEN."}

    results = []
    for pid, label, tok in candidates:
        me_res = _bot_api_call(tok, "getMe")
        wh_res = _bot_api_call(tok, "getWebhookInfo") if me_res.get("ok") else {}
        me = me_res.get("result") or {}
        wh = wh_res.get("result") or {}
        results.append({
            "profile_id": pid,
            "label": label,
            "healthy": bool(me_res.get("ok")),
            "bot_id": me.get("id"),
            "username": f"@{me['username']}" if me.get("username") else "",
            "webhook_url": wh.get("url") or "(polling / none)",
            "pending_update_count": wh.get("pending_update_count", 0),
            "last_error_message": wh.get("last_error_message") or "",
            "error": "" if me_res.get("ok") else (me_res.get("description") or "failed"),
        })
    return {"ok": True, "checked": len(results), "bots": results}


def _is_chat_allowed_for_write(env_map: dict[str, str], target_chat: str | int) -> tuple[bool, str]:
    raw_allow = str(
        env_map.get("TELEGRAM_ALLOWED_WRITE_CHATS")
        or os.environ.get("TELEGRAM_ALLOWED_WRITE_CHATS")
        or ""
    ).strip()
    if not raw_allow:
        return True, ""
    allowed = {
        tok.strip().lstrip("@").lower()
        for tok in re.split(r"[\s,;]+", raw_allow)
        if tok.strip()
    }
    if not allowed:
        return True, ""
    norm = str(target_chat or "").strip().lstrip("@").lower()
    if norm in allowed:
        return True, ""
    return False, f"chat_id `{target_chat}` không nằm trong danh sách được phép TELEGRAM_ALLOWED_WRITE_CHATS."


async def _tool_send_message_async(args: dict[str, Any]) -> dict[str, Any]:
    mode = str(args.get("mode") or "bot_api").strip().lower()
    profile_id = str(args.get("profile_id") or "").strip()
    chat_id = args.get("chat_id")
    text = str(args.get("text") or "").strip()
    thread_id = args.get("message_thread_id")

    if not text:
        return {"ok": False, "error": "text is required"}

    if mode == "bot_api":
        env_map, prof, from_cfg = _resolve_profile_env("telegram_bot", profile_id)
        if not _is_write_allowed(env_map, from_config=from_cfg):
            return {"ok": False, "error": "TELEGRAM_ALLOW_WRITE đang TẮT trên bot profile này. Bật quyền ghi trong Tools & MCP trước khi gửi tin nhắn."}
        tok = env_map.get("TELEGRAM_BOT_TOKEN") or ""
        target_chat = str(chat_id or env_map.get("TELEGRAM_CHAT_ID") or "").strip()
        if not tok or not target_chat:
            return {"ok": False, "error": "Thiếu TELEGRAM_BOT_TOKEN hoặc chat_id"}
        chat_ok, chat_err = _is_chat_allowed_for_write(env_map, target_chat)
        if not chat_ok:
            return {"ok": False, "error": chat_err}
        payload: dict[str, Any] = {"chat_id": target_chat, "text": text[:4000]}
        if thread_id:
            payload["message_thread_id"] = int(thread_id)
        res = await asyncio.to_thread(_bot_api_call, tok, "sendMessage", payload)
        if not res.get("ok"):
            return {"ok": False, "error": _redact_bot_secret(str(res.get("description") or "sendMessage failed"), tok)}
        return {"ok": True, "mode": "bot_api", "profile_id": prof.get("id") or "default", "message_id": (res.get("result") or {}).get("message_id")}

    env_map, prof, from_cfg = _resolve_profile_env("telegram_mtproto", profile_id)
    if not _is_write_allowed(env_map, from_config=from_cfg):
        return {"ok": False, "error": "TELEGRAM_ALLOW_WRITE đang TẮT. Hãy bật trong Tools & MCP -> Telegram Account (MTProto)."}
    target_chat_mt = _normalize_chat_id(chat_id)
    if not str(target_chat_mt):
        return {"ok": False, "error": "chat_id is required"}
    chat_ok, chat_err = _is_chat_allowed_for_write(env_map, target_chat_mt)
    if not chat_ok:
        return {"ok": False, "error": chat_err}

    async def _op(client):
        msg = await client.send_message(target_chat_mt, text[:4000])
        return {"ok": True, "mode": "mtproto", "profile_id": prof.get("id") or "default", "message_id": msg.id}

    return await _with_pyrogram(env_map, _op, allow_retry=False)


def _tool_send_message(args: dict[str, Any]) -> dict[str, Any]:
    return _run_async(_tool_send_message_async(args))


# ── MCP Tool Schema Registry ─────────────────────────────────────────────

TOOLS_SPEC: list[dict[str, Any]] = [
    {
        "name": "tg_list_profiles",
        "description": "List all Telegram MTProto user accounts and Telegram Bot profiles registered in SoftwareFactory (secret-free metadata).",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "tg_whoami",
        "description": "Verify identity (user/bot id, username, is_bot, BotFather capability) for a Telegram MTProto or Bot API profile.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "mode": {"type": "string", "enum": ["mtproto", "bot_api"], "default": "mtproto"},
                "profile_id": {"type": "string", "description": "Optional profile ID or label (defaults to active default profile)."},
            },
        },
    },
    {
        "name": "tg_list_chats",
        "description": "List or search Telegram chats, groups, channels, and bots on a connected MTProto User Account.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "profile_id": {"type": "string"},
                "query": {"type": "string", "description": "Filter by chat title, username, or ID."},
                "chat_type": {"type": "string", "description": "Optional filter: private, bot, group, supergroup, channel."},
                "limit": {"type": "integer", "default": 30},
            },
        },
    },
    {
        "name": "tg_get_chat_info",
        "description": "Inspect metadata of a Telegram chat/group/channel (title, username, members_count, description, is_forum).",
        "inputSchema": {
            "type": "object",
            "required": ["chat_id"],
            "properties": {
                "chat_id": {"type": "string", "description": "Numeric chat ID (e.g. -100...) or @username."},
                "profile_id": {"type": "string"},
            },
        },
    },
    {
        "name": "tg_read_messages",
        "description": "Read or search recent messages in a Telegram chat/group/channel/bot (requires MTProto User Account).",
        "inputSchema": {
            "type": "object",
            "required": ["chat_id"],
            "properties": {
                "chat_id": {"type": "string"},
                "query": {"type": "string", "description": "Optional search keyword."},
                "limit": {"type": "integer", "default": 15},
                "profile_id": {"type": "string"},
            },
        },
    },
    {
        "name": "tg_list_my_bots",
        "description": "Ask @BotFather (/mybots) using an authenticated MTProto User Account to list all Telegram bots owned by the account.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "profile_id": {"type": "string"},
            },
        },
    },
    {
        "name": "tg_create_bot_via_botfather",
        "description": "Automatically create a new Telegram bot via @BotFather (/newbot) with username fallback retry, optional Bot API commands/description setup, auto /start DM bootstrap, and secure registry save. Requires TELEGRAM_ALLOW_WRITE=true and an MTProto User Account.",
        "inputSchema": {
            "type": "object",
            "required": ["name", "username"],
            "properties": {
                "name": {"type": "string", "description": "Bot display name (e.g. 'SoftwareFactory Agent')."},
                "username": {"type": "string", "description": "Unique bot username ending with 'bot' (e.g. 'sf_factory_agent_bot')."},
                "fallback_usernames": {"type": "array", "items": {"type": "string"}, "description": "Optional fallback usernames if the primary username is taken."},
                "auto_suffix": {"type": "boolean", "default": True, "description": "Automatically try clean suffix variants if the requested username is taken."},
                "description": {"type": "string", "description": "Optional bot description applied via Bot API setMyDescription."},
                "short_description": {"type": "string", "description": "Optional bot about text applied via Bot API setMyShortDescription."},
                "commands": {"description": "Optional command list (BotFather text or array of {command, description})."},
                "admin_chat_id": {"type": "string", "description": "Optional admin Telegram user/chat ID (defaults to authenticated MTProto user's ID)."},
                "role": {"type": "string", "description": "Optional bot role (e.g. 'factory_agent')."},
                "bot_profile_id": {"type": "string", "description": "Optional profile ID to store under telegram_bot."},
                "allow_write": {"type": "boolean", "description": "Set TELEGRAM_ALLOW_WRITE on the newly saved bot profile."},
                "start_bot_dm": {"type": "boolean", "default": True, "description": "Send /start to the newly created bot from the admin User Account so it can immediately send DMs."},
                "set_default": {"type": "boolean", "default": False},
                "project": {"type": "string", "description": "Optional SoftwareFactory project slug to scope this bot to."},
                "save_to_registry": {"type": "boolean", "default": True},
                "profile_id": {"type": "string"},
            },
        },
    },
    {
        "name": "tg_configure_bot_via_botfather",
        "description": "Update an existing bot's description, about text, or command list via @BotFather. Requires TELEGRAM_ALLOW_WRITE=true.",
        "inputSchema": {
            "type": "object",
            "required": ["bot_username", "action", "value"],
            "properties": {
                "bot_username": {"type": "string", "description": "Target bot username (e.g. '@my_bot')."},
                "action": {"type": "string", "enum": ["setdescription", "setabouttext", "setcommands"]},
                "value": {"type": "string", "description": "New description, about text, or command list."},
                "profile_id": {"type": "string"},
            },
        },
    },
    {
        "name": "tg_check_bot_health",
        "description": "Check health (getMe + getWebhookInfo + pending updates + last webhook error) for one or all Telegram Bots registered in SoftwareFactory.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "profile_id": {"type": "string", "description": "Optional specific bot profile ID; omit to check all bots."},
            },
        },
    },
    {
        "name": "tg_send_message",
        "description": "Send a Telegram message via a registered Bot profile (bot_api) or MTProto account (mtproto). Requires TELEGRAM_ALLOW_WRITE=true.",
        "inputSchema": {
            "type": "object",
            "required": ["text"],
            "properties": {
                "mode": {"type": "string", "enum": ["bot_api", "mtproto"], "default": "bot_api"},
                "chat_id": {"type": "string", "description": "Target chat ID or @username (optional for bot_api if profile has TELEGRAM_CHAT_ID)."},
                "text": {"type": "string"},
                "message_thread_id": {"type": "integer"},
                "profile_id": {"type": "string"},
            },
        },
    },
]

TOOL_HANDLERS = {
    "tg_list_profiles": _tool_list_profiles,
    "tg_whoami": _tool_whoami,
    "tg_list_chats": _tool_list_chats,
    "tg_get_chat_info": _tool_get_chat_info,
    "tg_read_messages": _tool_read_messages,
    "tg_list_my_bots": _tool_list_my_bots,
    "tg_create_bot_via_botfather": _tool_create_bot_via_botfather,
    "tg_configure_bot_via_botfather": _tool_configure_bot_via_botfather,
    "tg_check_bot_health": _tool_check_bot_health,
    "tg_send_message": _tool_send_message_async,
}


# ── JSON-RPC 2.0 Stdio Server Loop ───────────────────────────────────────

async def _handle_request(req: dict[str, Any]) -> dict[str, Any] | None:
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
                    "name": "software-factory-telegram-mtproto",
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
            if asyncio.iscoroutinefunction(handler):
                res = await handler(targs)
            else:
                res = await asyncio.to_thread(handler, targs)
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
                    "content": [{"type": "text", "text": json.dumps({"ok": False, "error": _redact_bot_secret(str(exc))}, ensure_ascii=False)}],
                    "isError": True,
                },
            }

    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "error": {"code": -32601, "message": f"Method not found: {method}"},
    }


async def _serve_stdio_async() -> bool:
    """Serve MCP over newline-delimited JSON-RPC inside a single running asyncio loop.
    Returns True if terminated via signal, False on normal stdin EOF."""
    loop = asyncio.get_running_loop()
    stop_event = asyncio.Event()

    def _on_term(*_a) -> None:
        loop.call_soon_threadsafe(stop_event.set)

    try:
        loop.add_signal_handler(signal.SIGTERM, stop_event.set)
        loop.add_signal_handler(signal.SIGINT, stop_event.set)
    except (NotImplementedError, RuntimeError):
        try:
            signal.signal(signal.SIGTERM, _on_term)
        except Exception:
            pass

    terminated_by_signal = False
    try:
        while not stop_event.is_set():
            read_fut = loop.run_in_executor(None, sys.stdin.readline)
            stop_task = asyncio.create_task(stop_event.wait())
            done, _ = await asyncio.wait({read_fut, stop_task}, return_when=asyncio.FIRST_COMPLETED)
            if stop_task in done:
                terminated_by_signal = True
                break
            stop_task.cancel()
            try:
                await stop_task
            except asyncio.CancelledError:
                pass
            raw_line = read_fut.result()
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
            resp = await _handle_request(req)
            if resp is not None:
                sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
                sys.stdout.flush()
    finally:
        try:
            await _shutdown_pyrogram_pool()
        except Exception:
            pass
    return terminated_by_signal


def _serve_stdio() -> None:
    """Serve MCP over newline-delimited JSON-RPC (standard MCP stdio framing)."""
    terminated = _run_async(_serve_stdio_async())
    if terminated:
        sys.stdout.flush()
        sys.stderr.flush()
        os._exit(0)


if __name__ == "__main__":
    # Direct CLI subcommand helpers for dashboard probes & automated bot provisioning
    if len(sys.argv) >= 2 and sys.argv[1] == "--whoami":
        pid = sys.argv[2] if len(sys.argv) >= 3 else ""

        async def _run_whoami_cli() -> int:
            try:
                res = await _tool_whoami({"mode": "mtproto", "profile_id": pid})
                print(json.dumps(res, ensure_ascii=False))
                return 0
            except Exception as exc:
                print(json.dumps({"ok": False, "error": _redact_bot_secret(str(exc))}, ensure_ascii=False))
                return 1
            finally:
                try:
                    await _shutdown_pyrogram_pool()
                except Exception:
                    pass

        rc = _run_async(_run_whoami_cli())
        if rc != 0:
            sys.exit(rc)
    elif len(sys.argv) >= 2 and sys.argv[1] == "--create-bot":
        raw_stdin = sys.stdin.read() or "{}"
        try:
            payload = json.loads(raw_stdin)
            if not isinstance(payload, dict):
                raise ValueError("JSON object expected on stdin")
        except Exception as exc:
            print(json.dumps({"ok": False, "error": f"Invalid JSON input: {exc}"}, ensure_ascii=False))
            sys.exit(1)

        async def _run_create_bot_cli() -> int:
            try:
                res = await _tool_create_bot_via_botfather(payload)
                print(json.dumps(res, ensure_ascii=False))
                return 0 if res.get("ok") else 1
            except Exception as exc:
                print(json.dumps({"ok": False, "error": _redact_bot_secret(str(exc))}, ensure_ascii=False))
                return 1
            finally:
                try:
                    await _shutdown_pyrogram_pool()
                except Exception:
                    pass

        rc = _run_async(_run_create_bot_cli())
        if rc != 0:
            sys.exit(rc)
    elif len(sys.argv) >= 2 and sys.argv[1] == "--list-my-bots":
        pid = sys.argv[2] if len(sys.argv) >= 3 else ""

        async def _run_list_bots_cli() -> int:
            try:
                res = await _tool_list_my_bots({"profile_id": pid})
                print(json.dumps(res, ensure_ascii=False))
                return 0 if res.get("ok") else 1
            except Exception as exc:
                print(json.dumps({"ok": False, "error": _redact_bot_secret(str(exc))}, ensure_ascii=False))
                return 1
            finally:
                try:
                    await _shutdown_pyrogram_pool()
                except Exception:
                    pass

        rc = _run_async(_run_list_bots_cli())
        if rc != 0:
            sys.exit(rc)
    else:
        _serve_stdio()
