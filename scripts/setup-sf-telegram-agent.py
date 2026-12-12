#!/usr/bin/env python3
"""
SoftwareFactory Telegram Agent — One-Command Auto-Provisioner
=============================================================
End-to-end setup for the SoftwareFactory Telegram Agent (notifications + task dispatch):
  1. Preflight check (`--check`): verifies WD_BLACK mount, Pyrogram venv, MTProto User Account,
     and auto-detected Admin Telegram ID (e.g. 5006934207).
  2. Auto-create via @BotFather (default): if no MTProto User Account exists yet, runs 1-step
     OTP/2FA login into a dedicated `admin-user` profile (preserving existing bot sessions),
     then calls @BotFather /newbot (with automatic username fallback), configures commands &
     description via Bot API, sends /start from the admin account, saves securely (chmod 600),
     and sends a live welcome notification to the admin.
  3. Direct token mode (`--token <BOT_TOKEN>`): registers an existing @BotFather token directly.

Usage:
  python3 scripts/setup-sf-telegram-agent.py --check
  python3 scripts/setup-sf-telegram-agent.py [--name "SoftwareFactory Agent"] [--username sf_factory_agent_bot]
  python3 scripts/setup-sf-telegram-agent.py --auto-only
  python3 scripts/setup-sf-telegram-agent.py --token "123456789:ABC..."
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import urllib.request
from pathlib import Path

SF_ROOT = Path(os.environ.get("SF_ROOT") or Path(__file__).resolve().parent.parent)
if str(SF_ROOT / "dashboard") not in sys.path:
    sys.path.insert(0, str(SF_ROOT / "dashboard"))

import tool_connectors as tc  # noqa: E402


def _send_welcome(bot_token: str, admin_chat_id: str, bot_username: str) -> dict:
    payload = {
        "chat_id": admin_chat_id,
        "text": (
            f"🏭 SoftwareFactory Agent ({bot_username}) đã sẵn sàng!\n\n"
            f"• Admin được xác thực: {admin_chat_id}\n"
            "• Vai trò: Thông báo trạng thái/cảnh báo Control Plane & nhận giao nhiệm vụ trực tiếp.\n"
            "• Gửi /start hoặc /status để mở bảng điều khiển nhanh, hoặc nhắn trực tiếp để giao nhiệm vụ."
        ),
        "disable_web_page_preview": True,
    }
    req = urllib.request.Request(
        f"https://api.telegram.org/bot{bot_token}/sendMessage",
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=10.0) as resp:
            return json.loads(resp.read(32768).decode("utf-8", errors="replace"))
    except Exception as exc:
        return {"ok": False, "description": tc._mask_text_secrets(str(exc))}


def _try_enable_user_write(profile_id: str) -> None:
    cfg = tc._load_config()
    mt = (cfg.get("connectors") or {}).get("telegram_mtproto") or {}
    prof = next((p for p in (mt.get("profiles") or []) if isinstance(p, dict) and p.get("id") == profile_id), None)
    if not prof:
        return
    env_cur = dict(prof.get("env_overrides") or {})
    env_cur["TELEGRAM_ALLOW_WRITE"] = "true"
    tc.save_connector_profile({
        "connector_id": "telegram_mtproto",
        "profile_id": profile_id,
        "label": prof.get("label") or profile_id,
        "account_type": "user",
        "env_overrides": env_cur,
    })


def main() -> int:
    parser = argparse.ArgumentParser(description="Provision SoftwareFactory Telegram Agent (Bot + Control Plane wiring)")
    parser.add_argument("--check", action="store_true", help="Run preflight check only and print JSON")
    parser.add_argument("--auto-only", action="store_true", help="Non-interactive mode; fail fast if User OTP login is required")
    parser.add_argument("--name", default=tc.FACTORY_AGENT_DEFAULT_NAME, help="Bot display name")
    parser.add_argument("--username", default=tc.FACTORY_AGENT_DEFAULT_USERNAME, help="Preferred bot username ending with 'bot'")
    parser.add_argument("--admin-id", default="", help="Override admin Telegram User ID (auto-detected if omitted)")
    parser.add_argument("--token", default="", help="Register an existing @BotFather token directly without MTProto OTP")
    parser.add_argument("--no-welcome", action="store_true", help="Skip sending initial welcome message to admin")
    args = parser.parse_args()

    preflight = tc.get_telegram_auto_create_preflight()
    if args.check:
        print(json.dumps(preflight, ensure_ascii=False, indent=2))
        return 0 if preflight["ready_for_botfather"] or preflight["factory_agent_configured"] else 2

    admin_ids = tc._parse_admin_id_list(args.admin_id) or preflight.get("detected_admin_ids") or []
    admin_id = admin_ids[0] if admin_ids else ""

    # Path A: Direct BotFather token registration
    if args.token.strip():
        res = tc.register_factory_telegram_bot_by_token({
            "bot_token": args.token.strip(),
            "label": args.name,
            "admin_chat_id": admin_id,
            "admin_ids": admin_ids,
        })
        if not res.get("ok"):
            print(f"❌ Đăng ký token thất bại: {res.get('error')}")
            return 1
        print(f"✅ Đã đăng ký SoftwareFactory Agent: {res.get('bot_username')} (profile: {res.get('profile_id')})")
        print(f"   Admin ID(s): {', '.join(res.get('admin_ids') or [])}")
        if not args.no_welcome:
            cfg = tc.resolve_factory_telegram_agent_config()
            if cfg.get("bot_token") and cfg.get("chat_id"):
                wres = _send_welcome(cfg["bot_token"], cfg["chat_id"], res.get("bot_username") or "bot")
                if wres.get("ok"):
                    print(f"📨 Đã gửi tin nhắn chào mừng tới Admin ({cfg['chat_id']}).")
                else:
                    print(
                        f"⚠️ Chưa gửi được tin nhắn chào mừng ({wres.get('description')}). "
                        f"Hãy mở Telegram, tìm {res.get('bot_username')} và bấm /start 1 lần."
                    )
        print("👉 Khởi động lại Dashboard (`launchctl kickstart -k gui/$(id -u)/com.softwarefactory.dashboard`) để bật polling ngay.")
        return 0

    # Path B: Automated @BotFather creation via MTProto User Account
    if not preflight["ready_for_botfather"]:
        # If a user profile exists but only TELEGRAM_ALLOW_WRITE is false, offer/enable cleanly
        user_profs = preflight.get("user_account_profiles") or []
        if user_profs and not any(p.get("allow_write") for p in user_profs):
            if args.auto_only:
                print(json.dumps({"ok": False, "error": preflight["blockers"][0], "preflight": preflight}, ensure_ascii=False, indent=2))
                return 2
            pid = user_profs[0]["id"]
            ans = input(f"User profile `{pid}` đang ở chế độ Read-Only. Bật TELEGRAM_ALLOW_WRITE=true để tạo bot? [Y/n]: ").strip().lower()
            if ans not in ("", "y", "yes", "1"):
                print("❌ Đã huỷ.")
                return 1
            _try_enable_user_write(pid)
            preflight = tc.get_telegram_auto_create_preflight()
        elif not user_profs:
            if args.auto_only or not sys.stdin.isatty():
                print(json.dumps({"ok": False, "error": preflight["blockers"][0], "preflight": preflight}, ensure_ascii=False, indent=2))
                return 2
            print("ℹ️  Chưa có Telegram User Account MTProto (hiện mới có Bot session).")
            print("   Sẽ mở bước đăng nhập OTP 1 lần vào profile `admin-user` (giữ nguyên profile Bot cũ)...")
            py_bin = preflight["pyrogram_python"]
            login_script = SF_ROOT / "scripts" / "telegram-mtproto-login.py"
            rc = subprocess.call([py_bin, str(login_script), "--profile", "admin-user", "--allow-write"])
            if rc != 0:
                print("❌ Đăng nhập OTP chưa hoàn tất.")
                return rc
            preflight = tc.get_telegram_auto_create_preflight()

    if not preflight["ready_for_botfather"]:
        print(f"❌ Preflight chưa sẵn sàng: {'; '.join(preflight['blockers'])}")
        return 1

    print(f"🤖 Đang tự động tạo bot `{args.name}` (@{args.username}) qua @BotFather...")
    res = tc.create_telegram_bot_via_botfather({
        "name": args.name,
        "username": args.username,
        "admin_chat_id": admin_id,
        "bootstrap_factory_agent": True,
    })
    if not res.get("ok"):
        print(f"❌ Tạo bot thất bại: {res.get('error')}")
        if res.get("botfather_reply"):
            print(f"   @BotFather reply: {res['botfather_reply']}")
        return 1

    print(f"✅ Tạo bot thành công: {res.get('bot_username')} (profile: {res.get('profile_id')})")
    print(f"   Admin ID: {res.get('admin_user_id')} · DM /start bootstrapped: {res.get('dm_bootstrapped')}")
    if not args.no_welcome:
        cfg = tc.resolve_factory_telegram_agent_config()
        if cfg.get("bot_token") and cfg.get("chat_id"):
            wres = _send_welcome(cfg["bot_token"], cfg["chat_id"], res.get("bot_username") or "bot")
            if wres.get("ok"):
                print(f"📨 Đã gửi tin nhắn chào mừng tới Admin ({cfg['chat_id']}).")
            else:
                print(f"⚠️ Chưa gửi được tin nhắn chào mừng: {wres.get('description')}")

    print("👉 Reload Dashboard (`launchctl kickstart -k gui/$(id -u)/com.softwarefactory.dashboard`) hoặc gọi POST /api/telegram-agent/reload để kích hoạt polling ngay.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
