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

### 4. iOS App Store / TestFlight Deploy (Expo + EAS)

```
Verify live prod web (Apple Sign In, AASA, /privacy, /terms, /support, DELETE /api/account)
  → Pre-build gate (vitest, typecheck, expo export, introspect entitlements, metadata-audit.py)
  → `cd app/apps/mobile && eas build --platform ios --profile production --auto-submit`
  → TestFlight Internal Testing on real iPhone → Manual App Store Connect Submit for Review
```

**Pros:** Managed Apple signing certs/profiles on EAS cloud, auto-incremented build numbers, zero local CocoaPods drift, safe TestFlight staging before App Review
**Cons:** First run requires interactive Apple ID + 2FA; web-OAuth Apple Sign In requires explicit `ios.entitlements["com.apple.developer.applesignin"] = ["Default"]` in `app.json`

See `standards/ios-app-store-release.md` for the full 6-phase playbook and `knowledge-base/lessons-learned/2026-12_ios-app-store-eas-and-apple-signin.md` for deployment pitfalls.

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
