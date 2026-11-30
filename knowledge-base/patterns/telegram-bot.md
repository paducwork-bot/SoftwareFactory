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

## Anti-Patterns

- ❌ Route large media through Workers (size limits)
- ❌ Store media in D1 database
- ❌ Accept admin commands from group chats
- ❌ Mix sent and failed records in dedup table

## Projects Using This

- **feedcontrolbot**: Full implementation
- **tg-bots/lbankbot**: Simpler variant

## References

- feedcontrolbot project-os/architecture.md
