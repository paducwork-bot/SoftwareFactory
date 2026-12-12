# Pattern: Telegram Bot Architecture

## Context

Dùng khi xây Telegram bot — admin commands, notifications, media delivery.

## Architecture (feedcontrolbot)

```
Telegram User/Admin
       ↓
POST /webhook (Cloudflare Worker)
       ↓
Admin auth check (ADMIN_USER_ID)
       ↓
Command routing → Inline callbacks
       ↓
D1 database (topics, links, history)
       ↓
Python Runner (local cron)
       ↓
Direct Telegram upload → Group forum topics
```

## Key Patterns

### 1. Webhook + Worker
- Cloudflare Worker receives webhook
- Webhook secret verification (constant-time)
- Admin-only command filtering

### 2. Admin Command Flow
- Private chat only
- State machine for multi-step commands (D1 Admin_State)
- Callback tokens for inline buttons (D1 Callback_Tokens)

### 3. Media Delivery
- Download locally → upload directly to Telegram
- Don't route media through Worker (size limits)
- Track delivery status (sent/failed) for retry

### 4. Deduplication
- video_id as dedup key
- Sent_History for successful sends only
- Delivery_Status for all attempts

### 5. Host-Layer Control Plane Agent (Long-Polling, Zero-Dep Stdlib)
- Dùng cho trợ lý nội bộ điều hành máy host / SoftwareFactory (`dashboard/control_plane/telegram_agent.py`) khi không cần public webhook trên edge.
- **Long-polling (`getUpdates`)** chạy daemon thread trong `dashboard/server.py`, tự clear webhook cũ (chỉ trên bot dedicated `role="factory_agent"`), lưu `last_update_id` + project đang chọn xuống WD_BLACK (`chmod 600`, atomic replace).
- **Bảo mật cứng**: chỉ nhận `chat.type == "private"` từ `admin_ids` whitelist (`chat.id == from.id`), redact toàn bộ secret/token trước khi gửi, tự chia nhỏ tin > 3850 ký tự, không bao giờ inject bot token vào env của AI CLI subprocess.
- **2 chiều**:
  - Push thông báo qua `TelegramExceptionNotifier` (tự resolve profile `factory_agent` từ `tool-connectors-config.json`, kèm inline buttons Approve/Reject cho `awaiting_approval`).
  - Nhận lệnh (`/status`, `/projects`, `/health`, `/runs`, `/findings`, `/approvals`, `/maintain`, `/review`, `/fix`, `/use`, `/cancel`) và tin nhắn thường (`/task`) đưa vào persistent conversation trên Control Plane rồi đẩy kết quả về Telegram.

### 6. Automated Bot Provisioning via MTProto (`@BotFather`)
- Cần **User Account MTProto** (`is_bot=false`, `TELEGRAM_ALLOW_WRITE=true`) — tách profile riêng với Bot MTProto.
- Với Pyrogram 2.x 2 bước OTP (`start` -> `verify` khác process): bắt buộc gọi `await client.storage.save()` sau `send_code()` và dùng `_connect_existing_auth_session()` khi verify để tránh `Client.load_session()` xoá `dc_id`/`auth_key` lúc `user_id is None`.
- Luồng `/newbot`: `/cancel` trước và trong `finally`, kiểm tra phản hồi từng bước, tự retry username dự phòng nếu trùng, dùng Bot API (`getMe`, `setMyCommands`, `setMyDescription`, `setMyShortDescription`) cho metadata, và tự gửi `/start` từ User Account để mở DM cho bot mới.

## Anti-Patterns

- ❌ Route large media through Workers (size limits)
- ❌ Store media in D1 database
- ❌ Accept admin commands from group chats
- ❌ Mix sent and failed records in dedup table
- ❌ Dùng Bot MTProto session (`is_bot=true`) để gọi `@BotFather` hoặc ghi đè profile Bot khi login OTP User Account
- ❌ Trỏ `TelegramExceptionNotifier` / Factory Agent dùng chung bot của dự án đang gắn webhook (như `feedcontrolbot`)

## Projects Using This

- **SoftwareFactory Control Plane**: Host-layer Telegram Agent (`telegram_agent.py`) + MTProto auto-provisioning (`telegram_mtproto_mcp.py`)
- **feedcontrolbot**: Full Cloudflare Worker + Python runner implementation
- **tg-bots/lbankbot**: Simpler Cloudflare Worker variant

## References

- `knowledge-base/lessons-learned/2026-12_telegram-mtproto-autocreate-and-factory-agent.md`
- `dashboard/control_plane/telegram_agent.py`
- `scripts/setup-sf-telegram-agent.py`
- feedcontrolbot project-os/architecture.md
