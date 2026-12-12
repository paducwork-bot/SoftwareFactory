#!/usr/bin/env python3
"""
Interactive CLI helper to log in a Telegram User Account (MTProto) via OTP/2FA
and save TELEGRAM_SESSION_STRING securely into SoftwareFactory's Tools & MCP config
on WD_BLACK (chmod 600).

Usage:
  /Volumes/WD_BLACK/Documents/SoftwareFactory/projects/automation/feedcontrolbot/app/feedcrawler-runner/.venv/bin/python \
      scripts/telegram-mtproto-login.py [--profile feedcontrolbot-mtproto] [--label "My Telegram"]
"""

from __future__ import annotations

import argparse
import asyncio
import getpass
import sys
from pathlib import Path

# Python 3.14 compatibility shim for Pyrogram 2.x
try:
    asyncio.get_event_loop()
except RuntimeError:
    asyncio.set_event_loop(asyncio.new_event_loop())

SF_ROOT = Path(__file__).resolve().parent.parent
if str(SF_ROOT / "dashboard") not in sys.path:
    sys.path.insert(0, str(SF_ROOT / "dashboard"))

import tool_connectors as tc  # noqa: E402


async def _interactive_login(api_id: int, api_hash: str) -> tuple[str, dict]:
    from pyrogram import Client  # type: ignore
    from pyrogram.errors import SessionPasswordNeeded  # type: ignore

    phone = input("Số điện thoại Telegram (định dạng quốc tế, vd +84901234567): ").strip()
    client = Client(name="sf_cli_login", api_id=api_id, api_hash=api_hash, in_memory=True, no_updates=True)
    await client.connect()
    try:
        sent = await client.send_code(phone)
        code = input("Nhập mã OTP nhận được trong app Telegram: ").strip().replace(" ", "").replace("-", "")
        try:
            await client.sign_in(phone, sent.phone_code_hash, code)
        except SessionPasswordNeeded:
            hint = ""
            try:
                hint = await client.get_password_hint() or ""
            except Exception:
                pass
            pw = getpass.getpass(f"Nhập mật khẩu 2FA (gợi ý: {hint or 'không có'}): ")
            await client.check_password(pw)
        me = await client.get_me()
        sess = await client.export_session_string()
        return sess, {
            "id": me.id,
            "username": me.username or "",
            "first_name": me.first_name or "",
            "last_name": me.last_name or "",
        }
    finally:
        await client.disconnect()


def main() -> None:
    parser = argparse.ArgumentParser(description="Login Telegram User Account for SoftwareFactory Tools & MCP")
    parser.add_argument("--profile", default="admin-user", help="Target profile ID in telegram_mtproto (default: admin-user, preserves feedcontrolbot-mtproto)")
    parser.add_argument("--label", default="", help="Display label for the profile")
    parser.add_argument("--allow-write", action="store_true", help="Enable TELEGRAM_ALLOW_WRITE=true immediately for @BotFather automation")
    parser.add_argument("--read-only", action="store_true", help="Force TELEGRAM_ALLOW_WRITE=false")
    args = parser.parse_args()

    cfg = tc._load_config()
    mt = (cfg.get("connectors") or {}).get("telegram_mtproto") or {}
    profs = [p for p in (mt.get("profiles") or []) if isinstance(p, dict)]
    existing = next((p for p in profs if p.get("id") == args.profile), {})
    env_cur = dict(existing.get("env_overrides") or {})

    # Borrow TELEGRAM_API_ID / TELEGRAM_API_HASH from any existing telegram_mtproto profile if missing
    raw_id = str(env_cur.get("TELEGRAM_API_ID") or "").strip()
    api_hash = str(env_cur.get("TELEGRAM_API_HASH") or "").strip()
    for p in profs:
        pe = p.get("env_overrides") or {}
        if not raw_id and pe.get("TELEGRAM_API_ID"):
            raw_id = str(pe["TELEGRAM_API_ID"]).strip()
        if not api_hash and pe.get("TELEGRAM_API_HASH"):
            api_hash = str(pe["TELEGRAM_API_HASH"]).strip()
    raw_id = raw_id or input("TELEGRAM_API_ID (từ my.telegram.org): ").strip()
    api_hash = api_hash or getpass.getpass("TELEGRAM_API_HASH: ").strip()

    sess_str, user = asyncio.get_event_loop().run_until_complete(_interactive_login(int(raw_id), api_hash))
    uid_str = str(user.get("id") or "").strip()
    identity = f"@{user['username']}" if user.get("username") else f"{user.get('first_name', 'User')} ({uid_str})"

    if args.read_only:
        allow_write = False
    elif args.allow_write:
        allow_write = True
    else:
        ans = input("Bật quyền ghi & tự tạo bot qua @BotFather (TELEGRAM_ALLOW_WRITE=true)? [Y/n]: ").strip().lower()
        allow_write = ans in ("", "y", "yes", "1")

    env_cur.pop("TELEGRAM_SESSION_FILE", None)
    env_cur["TELEGRAM_API_ID"] = raw_id
    env_cur["TELEGRAM_API_HASH"] = api_hash
    env_cur["TELEGRAM_SESSION_STRING"] = sess_str
    if uid_str:
        env_cur["TELEGRAM_USER_ID"] = uid_str
    env_cur["TELEGRAM_ALLOW_WRITE"] = "true" if allow_write else "false"

    res = tc.save_connector_profile({
        "connector_id": "telegram_mtproto",
        "profile_id": args.profile,
        "label": args.label or existing.get("label") or identity,
        "account_type": "user",
        "identity": identity,
        "admin_user_id": uid_str,
        "enabled": True,
        "set_default": True,
        "env_overrides": env_cur,
        "notes": f"Authenticated Telegram User Account ({identity}, id={uid_str}) — @BotFather ready",
    })
    if res.get("ok"):
        print(f"✅ Đã đăng nhập thành công User Account: {identity} (id={uid_str}, profile: {args.profile})")
        print(f"   TELEGRAM_ALLOW_WRITE={'true' if allow_write else 'false'} · Session string đã lưu an toàn (chmod 600) trên WD_BLACK.")
    else:
        print(f"❌ Lỗi lưu cấu hình: {res.get('error')}")
        sys.exit(1)


if __name__ == "__main__":
    main()
