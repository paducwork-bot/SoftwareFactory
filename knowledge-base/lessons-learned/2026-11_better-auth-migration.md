# Lesson: Better Auth Migration — From Supabase

**Date:** 2026-11
**Source projects:** onlydict
**Category:** Auth / Migration

## Context

OnlyDict migrated from Supabase Auth to self-hosted Better Auth + PostgreSQL (ADR-0008). This was the biggest architectural change in the project.

## Why Migrate

1. **Control**: Full control over auth behavior, session management
2. **Cost**: Self-hosted PostgreSQL cheaper at scale
3. **Flexibility**: Custom PKCE bridge for Chrome extension, custom rate limiting
4. **Data ownership**: All data on own infrastructure

## What Went Well

1. **Incremental migration**: New auth system built alongside old, then cutover
2. **Defense-in-depth**: Multi-layer security (cookie hardening, DB constraints, role separation)
3. **PKCE auth bridge**: Secure extension ↔ web auth flow
4. **Credential isolation**: Each surface (web, extension, mobile) has appropriate token storage

## What Was Painful

1. **Supabase cleanup**: Retiring shared API keys required careful coordination
2. **Session migration**: Users needed to re-login
3. **Multi-surface testing**: Web + extension + mobile all needed auth verification
4. **Password policy inconsistency**: Admin user creation had weaker policy (6 chars) vs Better Auth (12 chars)

## Lessons

1. **Plan the cutover carefully** — document which keys/services need retirement
2. **Test all surfaces** — auth changes affect web + extension + mobile + admin simultaneously
3. **Keep password policy consistent** — one standard across all entry points
4. **Rate limiting needs IP header config** — `AUTH_TRUSTED_IP_HEADER` must match reverse proxy
5. **Cookie security is non-negotiable** — HttpOnly + SameSite=Lax + Secure from day 1
6. **Role separation in DB** — migrator role ≠ runtime role, always

## Reusable Pattern

The Better Auth + PKCE bridge pattern is documented in:
- `knowledge-base/patterns/auth-flow.md`
- Extractable as `shared/templates/nextjs-app/` auth setup
