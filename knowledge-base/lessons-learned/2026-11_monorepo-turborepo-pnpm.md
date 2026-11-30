# Lesson: Monorepo Management with Turborepo + pnpm

**Date:** 2026-11
**Source projects:** onlydict (language-extension)
**Category:** Build Systems / DevEx

## Context

OnlyDict là monorepo với 4 apps (web, admin, extension, mobile) + 2 shared packages, managed bởi Turborepo v2 + pnpm 9.

## Key Learnings

### 1. Turborepo Task Config
```json
{
  "tasks": {
    "build": {
      "dependsOn": ["^build"],    // Build deps first
      "env": ["NEXT_PUBLIC_*"],   // Track env in cache key
      "outputs": [".next/**"]      // Cache outputs
    }
  }
}
```
- `dependsOn: ["^build"]` cho topological builds — quan trọng!
- `env` tracking — thay đổi env var invalidates cache
- **Gotcha**: `passThroughEnv` vs `env` — `passThroughEnv` KHÔNG hash vào cache key

### 2. pnpm Workspace
- Single lockfile tại root — tránh drift
- `pnpm.overrides` để patch security vulnerabilities trong transitive deps
- Workspace protocol `workspace:*` cho local packages

### 3. Shared Package Pattern
```
packages/shared/ → Types, contracts, pure helpers (no runtime deps)
packages/db/     → Server-only DB layer (never import from client)
```
- **Golden rule**: Client apps NEVER import `packages/db`
- Shared types enable type-safe contracts across 4 surfaces

### 4. TypeScript Config Strategy
```
tsconfig.base.json  → strict: true, shared settings
apps/web/tsconfig.json → extends base + app-specific
packages/db/tsconfig.json → extends base, NO "DOM" lib
```
- **Gotcha**: Base config có `"lib": ["DOM"]` — server packages get DOM globals unless overridden

### 5. Avoid These
- ❌ Import app internals across apps
- ❌ `any` types in shared contracts
- ❌ Single `.env.example` for all apps (split per-app)
- ❌ Missing `dependsOn` on `typecheck` and `test` tasks

## Impact
- 4-app monorepo builds in <2min with cache hits
- Type-safe API contracts prevent runtime contract mismatches
- Single lockfile prevents dependency drift
