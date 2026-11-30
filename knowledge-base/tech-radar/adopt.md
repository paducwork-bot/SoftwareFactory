# Tech Radar — Adopt

> Technologies đang dùng tốt, khuyến nghị tiếp tục sử dụng.

## Languages & Runtimes

| Technology | Used in | Notes |
|-----------|---------|-------|
| **TypeScript (strict)** | onlydict, feedcontrolbot, extensions | Strict mode, shared contracts |
| **Python 3.12+** | feedcontrolbot, chromecontroller | Type hints, Black/Ruff |
| **Node.js** | onlydict web/admin | Next.js runtime |

## Frameworks

| Technology | Used in | Notes |
|-----------|---------|-------|
| **Next.js (App Router)** | onlydict web + admin | Route handlers as API boundary |
| **Hono** | feedcontrolbot | Lightweight for Workers |
| **Plasmo** | language-extension, onlydict extension | Chrome extension framework |
| **Expo** | onlydict mobile | Managed workflow, CNG/prebuild |

## Infrastructure

| Technology | Used in | Notes |
|-----------|---------|-------|
| **Cloudflare Workers** | feedcontrolbot | Edge compute |
| **Cloudflare D1** | feedcontrolbot | Edge SQLite |
| **PostgreSQL** | onlydict | Application database |
| **Better Auth** | onlydict | Auth framework — excellent |

## Tools

| Technology | Used in | Notes |
|-----------|---------|-------|
| **pnpm** | onlydict, extensions | Package manager |
| **Turborepo** | onlydict | Monorepo orchestration |
| **Vitest** | onlydict | Test runner — unified |
| **Playwright** | chromecontroller | Browser automation |
| **GitHub Actions** | onlydict, feedcontrolbot | CI |

## Patterns

| Pattern | Used in | Notes |
|---------|---------|-------|
| **project-os documentation** | 3 projects | Agent-friendly docs — highly effective |
| **Repository pattern** | onlydict DB | User-scoped, ownership-enforced |
| **AppResponse envelope** | onlydict API | Typed discriminated union |
