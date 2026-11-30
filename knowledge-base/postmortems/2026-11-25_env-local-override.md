# Lesson: .env.local Override Incident

**Date:** 2026-11-25
**Source projects:** onlydict
**Category:** Operations / Incident

## What Happened

A `.env.local` file left over from manual staging caused web login to return 403. The file overrode `.env` settings silently, misconfiguring the auth callback URL.

## Root Cause

Next.js loads `.env.local` → `.env` with priority. A forgotten staging `.env.local` had wrong `BETTER_AUTH_URL`, causing auth redirects to fail silently.

## Impact

- Users could not login via web
- Duration: detected and fixed quickly once root cause identified

## Fix

Deleted stray `.env.local`. Added check to deploy procedure.

## Lessons

1. **Never leave .env.local in production** — add to deploy checklist
2. **Validate env on startup** — check critical URLs are reachable
3. **Document env loading order** — Next.js: `.env.local` > `.env.production` > `.env`
4. **Add sf deploy-check** — automated check for stray config files

## Prevention

Added to `standards/deploy-checklist.md`:
- [ ] No `.env.local` or stray config overrides

This incident is documented in:
- `onlydict/project-os/deploy-runbook.md` (Lines ~604-609)
- `knowledge-base/postmortems/2026-11-25_env-local-override.md`
