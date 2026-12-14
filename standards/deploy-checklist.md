# Deploy Checklist — Software Factory

## Pre-Deploy

### Code
- [ ] All tests pass (`sf check`)
- [ ] Code review completed (checklist signed off)
- [ ] No TODO/FIXME items for this release
- [ ] No `.env.local` or stray config overrides

### Environment
- [ ] Environment variables documented and set
- [ ] Secrets stored securely (not in code)
- [ ] Database migrations reviewed and tested locally
- [ ] No breaking schema changes without migration plan

### Documentation
- [ ] `current-state.md` updated
- [ ] Release notes written
- [ ] `releases/manifest.json` entry prepared

## Deploy

- [ ] Backup database before migration (if applicable)
- [ ] Run migrations
- [ ] Deploy new code
- [ ] Verify health check endpoint

## Post-Deploy

- [ ] Health check passes
- [ ] Core user flows work (manual smoke test)
- [ ] No error spikes in logs
- [ ] Performance baseline maintained
- [ ] Update `releases/manifest.json`
- [ ] Notify stakeholders

## Rollback Plan

- [ ] Rollback procedure documented
- [ ] Database rollback plan (if migration was applied)
- [ ] Previous working version identified
- [ ] Rollback tested in staging (if applicable)

## Lessons

- [ ] Any incidents or surprises → `knowledge-base/lessons-learned/`
- [ ] Any new patterns discovered → `knowledge-base/patterns/`

## Platform-Specific Standards

- **iOS App Store / TestFlight (Expo + EAS + Sign in with Apple):** Follow `standards/ios-app-store-release.md` before every mobile build or submission.
