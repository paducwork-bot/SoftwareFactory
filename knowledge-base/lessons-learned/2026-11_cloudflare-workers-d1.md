# Lesson: Cloudflare Workers + D1 — Gotchas & Best Practices

**Date:** 2026-11
**Source projects:** feedcontrolbot, tg-bots (Lbankbot)
**Category:** Infrastructure / Cloud

## Context

FeedControlBot chạy trên Cloudflare Workers + D1 database. Telegram bot webhook handled bởi Worker.

## Key Learnings

### 1. Worker Limitations
- **CPU time limit**: Workers có CPU time limit (10ms free, 30s paid) — không phù hợp cho heavy computation
- **Memory**: 128MB limit — không load lớn media vào memory
- **Request body size**: 100MB max — đừng route media qua Worker

### 2. D1 Best Practices
- **Migrations**: Giữ migrations trong `migrations/` folder, numbered sequentially (`0001_schema.sql`, `0002_...`)
- **Foreign keys**: D1 supports FK constraints — dùng để enforce data integrity
- **Index**: Tạo index cho columns hay query (`idx_sent_history_profile_url`, `idx_delivery_status_status`)
- **Không store binary**: D1 không phù hợp cho media/screenshots/large blobs

### 3. Telegram Bot + Worker Pattern
- Webhook secret verification (constant-time comparison)
- Admin-only command filtering (`ADMIN_USER_ID`)
- State machine cho multi-step flows (store state trong D1)
- Callback tokens cho inline buttons

### 4. Worker + Local Runner Pattern
- Worker = control plane (lightweight, edge, API)
- Local runner = data plane (heavy crawling, media processing)
- Communication qua internal API (`/api/targets`, `/api/sync`)
- Shared secret auth (`x-api-secret` header)

## Anti-Patterns
- ❌ Route media files through Worker (size + CPU limits)
- ❌ Store large blobs in D1
- ❌ Run heavy computation in Worker
- ❌ Use D1 for real-time analytics (latency)
- ❌ Trust user input without validation on Worker endpoints

## Impact
- feedcontrolbot architecture stable since launch
- Pattern reusable cho future bot projects
