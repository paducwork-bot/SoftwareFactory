# Pattern: Cloudflare Worker Architecture

## Context

Dùng khi xây ứng dụng serverless trên Cloudflare Workers — API, bot, edge compute.

## Architecture Template

```
Client/Webhook
     ↓
Cloudflare Worker (Hono / vanilla)
     ↓
D1 Database (SQLite at edge)
     ↓
Optional: Local runner for heavy tasks
```

## Stack

| Component | Technology | Notes |
|-----------|-----------|-------|
| Runtime | Cloudflare Workers | V8 isolate, edge compute |
| Framework | Hono | Lightweight, Workers-native |
| Database | Cloudflare D1 | SQLite at edge, free tier generous |
| Storage | R2 | Object storage (if needed) |
| Config | wrangler.toml | Dev + deploy config |
| Dev | wrangler dev | Local development |

## Project Template Structure

```
project/
├── src/
│   └── index.ts         # Worker entry point
├── migrations/
│   ├── 0001_schema.sql
│   └── 0002_*.sql
├── wrangler.toml
├── tsconfig.json
├── package.json
└── project-os/          # Factory standard
```

## Key Patterns

### 1. Auth on Worker
```typescript
// Internal API auth
const secret = request.headers.get('x-api-secret');
if (!secret || secret !== env.INTERNAL_API_SECRET) {
  return new Response('Unauthorized', { status: 401 });
}
```

### 2. D1 Migrations
```sql
-- migrations/0001_schema.sql
CREATE TABLE IF NOT EXISTS items (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  name TEXT NOT NULL,
  created_at TEXT DEFAULT (datetime('now'))
);
CREATE INDEX idx_items_name ON items(name);
```

### 3. Webhook Verification
```typescript
const secretHeader = request.headers.get('X-Secret-Token');
// Use constant-time comparison
const encoder = new TextEncoder();
const a = encoder.encode(secretHeader);
const b = encoder.encode(env.WEBHOOK_SECRET);
if (a.length !== b.length) return unauthorized();
// crypto.subtle.timingSafeEqual not available, use manual comparison
```

## Limitations to Know

- CPU time: 10ms (free) / 30s (paid)
- Memory: 128MB
- Request body: 100MB
- D1: SQLite limitations (no RETURNING in older versions)
- No persistent connections (stateless)

## Projects Using This

- **feedcontrolbot**: Full Worker + D1 + Telegram bot
- **tg-bots/lbankbot**: Simpler Worker bot

## References

- `knowledge-base/lessons-learned/2026-11_cloudflare-workers-d1.md`
- `knowledge-base/patterns/telegram-bot.md`
