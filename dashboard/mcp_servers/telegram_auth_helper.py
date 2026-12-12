#!/usr/bin/env python3
"""
Two-step Pyrogram User Account OTP/2FA login helper for SoftwareFactory Dashboard.
Called as a short-lived subprocess via a WD_BLACK Python venv that has Pyrogram.

Modes (reads JSON payload from stdin, prints JSON result to stdout):
  - start:  {api_id, api_hash, phone_number, workdir}
            -> sends Telegram OTP code, keeps temporary session in workdir
            -> returns {ok, phone_code_hash, code_type}
  - verify: {api_id, api_hash, phone_number, phone_code_hash, code, password?, workdir}
            -> completes sign_in (and optional 2FA check_password), exports session_string
            -> returns {ok, session_string, user: {id, username, first_name, last_name, is_bot, phone}}
               OR {ok: false, needs_2fa: true, hint: "..."} if cloud password is required.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path
from typing import Any

# Python 3.14 compatibility shim for Pyrogram 2.x
try:
    asyncio.get_event_loop()
except RuntimeError:
    asyncio.set_event_loop(asyncio.new_event_loop())


async def _do_start(payload: dict[str, Any]) -> dict[str, Any]:
    from pyrogram import Client  # type: ignore

    api_id = int(payload["api_id"])
    api_hash = str(payload["api_hash"]).strip()
    phone = str(payload["phone_number"]).strip()
    workdir = str(payload["workdir"])
    Path(workdir).mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(workdir, 0o700)
    except OSError:
        pass

    client = Client(name="auth_flow", api_id=api_id, api_hash=api_hash, workdir=workdir, no_updates=True)
    await client.connect()
    try:
        sent = await client.send_code(phone)
        # CRITICAL: Pyrogram's client.disconnect() closes SQLite WITHOUT calling storage.save() (conn.commit()).
        # When send_code() triggers PhoneMigrate (e.g. DC2 -> DC5 for +84), omitting storage.save() rolls back
        # the migrated dc_id & auth_key, causing sign_in() in the verify subprocess to ALWAYS fail with PhoneCodeExpired!
        await client.storage.save()
        dc_id = None
        try:
            dc_id = await client.storage.dc_id()
        except Exception:
            pass
        return {
            "ok": True,
            "phone_code_hash": sent.phone_code_hash,
            "code_type": str(getattr(sent.type, "name", sent.type) or "APP"),
            "dc_id": dc_id,
        }
    finally:
        try:
            await client.disconnect()
        except Exception:
            pass


async def _connect_existing_auth_session(client, api_id: int) -> None:
    """Connect Pyrogram using the saved dc_id + auth_key from `_do_start` WITHOUT calling
    `client.load_session()` — because Pyrogram's `load_session()` treats `user_id is None`
    as an empty session and wipes `dc_id` back to 2 with a brand-new auth_key, causing
    `auth.SignIn` to always fail with `PhoneCodeExpired`."""
    from pyrogram.session import Session  # type: ignore

    await client.storage.open()
    dc_id = await client.storage.dc_id()
    auth_key = await client.storage.auth_key()
    test_mode = await client.storage.test_mode()
    if dc_id is None or not auth_key:
        raise RuntimeError(
            "Phiên đăng nhập tạm thiếu dc_id/auth_key. Vui lòng bấm '🔄 Gửi lại mã OTP'."
        )
    if not await client.storage.api_id():
        await client.storage.api_id(api_id)
    client.session = Session(client, int(dc_id), auth_key, bool(test_mode))
    await client.session.start()
    client.is_connected = True


async def _do_verify(payload: dict[str, Any]) -> dict[str, Any]:
    from pyrogram import Client  # type: ignore
    from pyrogram.errors import SessionPasswordNeeded, PasswordHashInvalid, PhoneCodeInvalid, PhoneCodeExpired  # type: ignore

    api_id = int(payload["api_id"])
    api_hash = str(payload["api_hash"]).strip()
    phone = str(payload["phone_number"]).strip()
    phone_code_hash = str(payload["phone_code_hash"]).strip()
    code = str(payload.get("code") or "").strip().replace(" ", "").replace("-", "")
    password = str(payload.get("password") or "")
    workdir = str(payload["workdir"])

    client = Client(name="auth_flow", api_id=api_id, api_hash=api_hash, workdir=workdir, no_updates=True)
    await _connect_existing_auth_session(client, api_id)
    try:
        already_needs_pw = bool(payload.get("password_step_only"))
        if not already_needs_pw:
            try:
                await client.sign_in(phone, phone_code_hash, code)
            except SessionPasswordNeeded:
                if not password:
                    hint = ""
                    try:
                        hint = await client.get_password_hint() or ""
                    except Exception:
                        pass
                    try:
                        await client.storage.save()
                    except Exception:
                        pass
                    return {
                        "ok": False,
                        "needs_2fa": True,
                        "hint": hint,
                        "error": "Tài khoản bật xác thực 2 bước (2FA Cloud Password). Hãy nhập mật khẩu 2FA rồi bấm Xác nhận lại.",
                    }
                try:
                    await client.check_password(password)
                except PasswordHashInvalid:
                    return {
                        "ok": False,
                        "needs_2fa": True,
                        "error": "Mật khẩu 2FA không đúng, vui lòng thử lại.",
                    }
            except PhoneCodeInvalid:
                return {"ok": False, "error": "Mã OTP không đúng. Vui lòng kiểm tra lại tin nhắn từ Telegram."}
            except PhoneCodeExpired:
                return {
                    "ok": False,
                    "code_expired": True,
                    "error": "Mã OTP đã hết hạn. Vui lòng bấm 'Gửi lại mã OTP' để nhận mã mới.",
                }
        else:
            if not password:
                return {"ok": False, "needs_2fa": True, "error": "Vui lòng nhập mật khẩu 2FA."}
            try:
                await client.check_password(password)
            except PasswordHashInvalid:
                return {"ok": False, "needs_2fa": True, "error": "Mật khẩu 2FA không đúng, vui lòng thử lại."}

        await client.storage.save()
        me = await client.get_me()
        session_string = await client.export_session_string()
        return {
            "ok": True,
            "session_string": session_string,
            "user": {
                "id": me.id,
                "username": me.username or "",
                "first_name": me.first_name or "",
                "last_name": me.last_name or "",
                "is_bot": bool(me.is_bot),
            },
        }
    finally:
        try:
            await client.disconnect()
        except Exception:
            pass


def main() -> None:
    os.umask(0o077)
    if len(sys.argv) < 2 or sys.argv[1] not in ("start", "verify"):
        print(json.dumps({"ok": False, "error": "Usage: telegram_auth_helper.py <start|verify>"}))
        sys.exit(1)

    mode = sys.argv[1]
    try:
        payload = json.loads(sys.stdin.read() or "{}")
    except json.JSONDecodeError as exc:
        print(json.dumps({"ok": False, "error": f"Invalid JSON input: {exc}"}))
        sys.exit(1)

    loop = asyncio.get_event_loop()
    try:
        res = loop.run_until_complete(_do_start(payload) if mode == "start" else _do_verify(payload))
    except Exception as exc:
        res = {"ok": False, "error": str(exc)}
    print(json.dumps(res, ensure_ascii=False))


if __name__ == "__main__":
    main()
