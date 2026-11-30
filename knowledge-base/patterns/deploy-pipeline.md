# Pattern: Deploy Pipeline

## Context

Dùng khi cần deploy dự án — từ local dev đến production.

## Patterns đã chứng minh

### 1. Mac Mini + Manual Deploy (onlydict)

```
Local dev → git push → SSH to Mac mini → Copy release dir → launchctl restart
```

**Pros:** Simple, full control
**Cons:** Manual, SPOF, no rollback automation

**Improvements needed:**
- Deploy script tracked in repo
- Automated env validation
- Health check post-deploy
- Off-host backup

### 2. Cloudflare Workers Deploy (feedcontrolbot)

```
Local dev → wrangler deploy → Live on edge
```

**Pros:** Zero-infrastructure, instant rollback, edge performance
**Cons:** CPU/memory limits, D1 limitations

### 3. Chrome Web Store Deploy (language-extension, onlydict extension)

```
Build → build-chrome-store.mjs → Strip localhost origins → Zip → Upload to CWS
```

**Pros:** Standard distribution
**Cons:** Review times, manual upload

## Deploy Checklist (Factory Standard)

See `standards/deploy-checklist.md` for the full checklist.

Key items:
1. No `.env.local` stray files
2. Database backup before migration
3. Health check endpoint exists
4. Rollback plan documented
5. Release logged in `releases/manifest.json`

## Anti-Patterns

- ❌ Deploy without backup
- ❌ Skip health check after deploy
- ❌ Manual deploy without checklist
- ❌ Deploy on Friday evening
- ❌ Mix multiple feature deploys (deploy one thing at a time)

## Incident Reference

- `knowledge-base/postmortems/2026-11-25_env-local-override.md` — `.env.local` override broke auth

## Projects Using This

- **onlydict**: Mac Mini manual deploy
- **feedcontrolbot**: Wrangler deploy to CF Workers
- **language-extension**: Chrome Web Store + Mac Mini
