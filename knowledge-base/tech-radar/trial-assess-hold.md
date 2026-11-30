# Tech Radar — Trial

> Technologies đang thử nghiệm, có tiềm năng nhưng chưa đủ evidence.

| Technology | Trial in | Potential | Notes |
|-----------|----------|-----------|-------|
| **Kysely / pgTyped** | — | Type-safe SQL | Có thể thay thế raw pg queries |
| **Expo Router** | onlydict mobile | Navigation | Thay custom navigation hiện tại |
| **pnpm catalog** | — | Version alignment | Centralized dependency versions |

---

# Tech Radar — Assess

> Technologies đang đánh giá, chưa thử trong project.

| Technology | Interest | Notes |
|-----------|----------|-------|
| **Drizzle ORM** | Medium | Alternative to raw SQL, type-safe |
| **tRPC** | Medium | Type-safe API layer |
| **Cloudflare Durable Objects** | Medium | Stateful edge compute |
| **React Native New Arch** | High | Already enabled in Expo 58 |

---

# Tech Radar — Hold

> Technologies đã đánh giá và quyết định KHÔNG dùng.

| Technology | Reason | Date |
|-----------|--------|------|
| **Supabase** | Migrated to self-hosted Better Auth + PostgreSQL (ADR-0008) | 2026-11 |
| **Yomitan runtime code** | GPL-3.0 incompatible with commercial product | 2026 |
