# Lesson: Telegram MTProto Auto-Creation & SoftwareFactory Agent

**Date:** 2026-12-08
**Source projects:** SoftwareFactory Dashboard, Control Plane, Tools & MCP
**Category:** Automation / Telegram / Control Plane

## Context

SoftwareFactory supports automated Telegram bot provisioning via Pyrogram MTProto (`@BotFather`) and a host-layer **SoftwareFactory Telegram Agent** (`dashboard/control_plane/telegram_agent.py`) for system notifications and admin task dispatch.

During live end-to-end bring-up on macOS + Python 3.14 + Pyrogram `2.0.106`, several subtle bugs in two-step OTP login, `@BotFather` dialog automation, and Control Plane wiring surfaced and were fixed.

---

## Root Causes & Fixes

### 1. Pyrogram 2.x Two-Step OTP Always Failing with `PhoneCodeExpired` (DC Migration + `load_session` Wipe)

- **Symptom:** Entering a brand-new 5-digit OTP seconds after `send_code()` always returned `PhoneCodeExpired`.
- **Two stacked root causes in Pyrogram `2.0.106`:**
  1. `client.send_code(phone)` triggers `PhoneMigrate` (e.g., `DC2 -> DC5` for `+84` numbers) and updates `storage.dc_id` + `storage.auth_key` inside an **uncommitted** SQLite transaction. Calling `client.disconnect()` invokes `storage.close()` (`conn.close()`) **without** `storage.save()` (`conn.commit()`), silently rolling back `dc_id` and `auth_key`.
  2. Even after adding `await client.storage.save()`, the second subprocess (`verify`) called `client.connect()` → `client.load_session()`. Pyrogram's `load_session()` checks:
     ```python
     session_empty = any([test_mode is None, auth_key is None, user_id is None, is_bot is None])
     ```
     Because `user_id` is still `None` prior to `sign_in()`, `load_session()` unconditionally reset `dc_id=2` and generated a brand-new `auth_key`, breaking `phone_code_hash` binding on Telegram's server.
- **Fix (`dashboard/mcp_servers/telegram_auth_helper.py`):**
  - Call `await client.storage.save()` immediately after `send_code()` (and before returning `needs_2fa` or exporting `session_string`).
  - In `_do_verify()`, bypass `client.connect()` / `load_session()` via `_connect_existing_auth_session(client, api_id)`: open SQLite storage directly (`storage.open()`), read the saved `dc_id` + `auth_key` + `test_mode`, and start `Session(client, dc_id, auth_key, bool(test_mode))` directly.

### 2. Bot MTProto vs User Account MTProto & Profile Clobbering

- **Constraint:** Telegram strictly forbids bots (`is_bot=true`) from messaging other bots, including `@BotFather`. Existing project MTProto sessions (e.g. bot sessions used for 2GB+ media uploads) cannot create bots.
- **Bug fixed (`dashboard/tool_connectors.py`, `dashboard/static/tools-hub.js`, `scripts/telegram-mtproto-login.py`):**
  - Selecting "+ Create new user profile" previously sent `profile_id=""`, causing `start_telegram_mtproto_auth()` to fall back to the default profile ID and overwrite the existing bot MTProto profile.
  - Fixed by honoring `create_new=true` / `__new_user__` to borrow `TELEGRAM_API_ID` & `TELEGRAM_API_HASH` while creating a distinct user profile, removing stale `TELEGRAM_SESSION_FILE`, persisting `TELEGRAM_USER_ID`, and offering a 1-click "auto-create Factory Agent right after OTP" option + explicit `🔄 Resend OTP` button.

### 3. Fragile `@BotFather` Text Dialogs & Unbootstrapped New Bots

- **Improvements (`dashboard/mcp_servers/telegram_mtproto_mcp.py`):**
  - Always send `/cancel` before `/newbot` and inside `finally:` if an error aborts mid-dialog so `@BotFather` is never left stuck.
  - Validate every `@BotFather` step reply (`r1`, `r2`, `r3`) against error/limit messages.
  - Automatically retry candidate/suffix usernames inside the same `/newbot` dialog if the primary username is taken.
  - Apply bot metadata (`description`, `short_description`, `commands`) deterministically via official **Bot API** (`setMyDescription`, `setMyShortDescription`, `setMyCommands`) instead of multi-turn `@BotFather` text prompts.
  - Auto-send `/start` from the admin MTProto account to the newly created bot so the bot can immediately DM the admin without hitting `Forbidden: bot can't initiate conversation with a user`.

### 4. Dynamic Host-Layer Wiring & Test Isolation

- **Control Plane Notifier (`dashboard/control_plane/routines.py`):** `TelegramExceptionNotifier` now dynamically resolves credentials from the dedicated `factory_agent` profile in `tool-connectors-config.json` when env vars (`SF_TELEGRAM_BOT_TOKEN`/`SF_TELEGRAM_CHAT_ID`) are unset, while never hijacking project-scoped bots and preserving backward compatibility for explicit empty credentials in unit tests.
- **Test Isolation (`dashboard/mcp_servers/telegram_mtproto_mcp.py`, `scripts/test_tool_connectors.py`):** Support `SF_TOOL_CONNECTORS_CONFIG` env override so stdio MCP unit tests never leak into or read from live host `tool-connectors-config.json`.

---

## Rules Learned

1. **Two-step Pyrogram OTP must commit storage AND bypass `load_session()` on verify.** Never rely on `client.disconnect()` to commit SQLite or `client.connect()` to resume a pre-login session.
2. **Keep User Account MTProto profiles separate from Bot MTProto profiles.** Borrow `API_ID`/`API_HASH`, never overwrite a working project bot session.
3. **Prefer Bot API over `@BotFather` chat wherever an official method exists** (`setMyCommands`, `setMyDescription`, `setMyShortDescription`, `getMe`). Reserve `@BotFather` strictly for `/newbot` and `/mybots`.
4. **Enforce strict private-DM admin-only whitelisting** on host-layer control bots and redact every outbound message before sending.
5. **Isolate MCP subprocess tests** via `SF_TOOL_CONNECTORS_CONFIG` so live host write-enabled profiles never break read-only guard tests.

## Related Files

- `dashboard/mcp_servers/telegram_auth_helper.py`
- `dashboard/mcp_servers/telegram_mtproto_mcp.py`
- `dashboard/control_plane/telegram_agent.py`
- `dashboard/control_plane/routines.py`
- `dashboard/tool_connectors.py`
- `scripts/setup-sf-telegram-agent.py`
- `scripts/test_telegram_agent_and_autocreate.py`
- `knowledge-base/patterns/telegram-bot.md`
