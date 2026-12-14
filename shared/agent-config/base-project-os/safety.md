# Safety — Factory Base Standards

> These are factory-wide safety standards. Project-specific overrides
> and additions go in the project's own `project-os/safety.md`.

## Production Safety

- All resources referenced in development repos must be development resources.
- Do not place real user data, live credentials, or production infrastructure
  details in repositories.
- Production deployment/rollback procedures belong in separate secured docs.

## Secret Management

- Never commit `.env`, `.dev.vars`, session files, tokens, API keys, or
  real credentials.
- Document secret **names** only, not values.
- Use placeholder values in example files.
- If a secret appears in logs or docs, stop and report before cleanup.

## Chrome Profile Safety

- All Chrome profiles live centrally under `shared/chrome-profiles/` (unified default shared profile `shared` on port `9222`, or dedicated per-project profiles via `sf chrome create <name>`). Never create Chrome profile directories inside a project repo.
- Follow `standards/chrome-profile-standard.md`: always launch with `--profile-directory=Default` + `--use-mock-keychain`, attach via CDP when already running, wait cookie-flush settle delay before graceful CDP `Browser.close` (never kill `--type=*` helpers), and enforce jittered pacing/circuit-breaker via `shared/libs/chrome-manager/chrome_session.py`.
- Do not commit Chrome profiles to git.
- Do not inspect or print cookies, tokens, `Login Data`, or session data.
- Safe checks: existence, timestamps, sizes, crash temp count, tab titles/URLs, visible UI state.
- Do not delete/reset/replace profiles unless explicitly asked.

## Database Safety

- Use only development databases during development.
- Review migrations before applying to any remote database.
- Do not run destructive database operations unless explicitly requested.
- Keep backups before schema changes.

## Deployment Approval

- Local typecheck, format, lint, and unit tests: run freely.
- Remote deployments: require explicit user intent.
- Do not deploy to production from development branches.
- Do not set webhooks to non-development URLs unless explicitly requested.

## Destructive Operation Restrictions

- Never run `git reset --hard`, broad delete, or database wipe unless
  explicitly requested.
- Do not delete user-created files unless the task specifically requires it.
- Prefer narrow file edits over broad rewrites.
- Preserve existing behavior when reorganizing.

## Shared Resource Safety

- Do not modify shared chrome profiles without checking which projects use them.
- Do not modify base project-os templates without reviewing impact on all projects.
- Do not delete shared libraries without checking for dependents.
- Document breaking changes in `knowledge-base/lessons-learned/`.

## Storage & Resource Guard (WD_BLACK Only)

- All project code, dependencies (`node_modules`, `.venv`), package caches, browser binaries, ML models, datasets, and temp files MUST reside on `/Volumes/WD_BLACK` — NEVER on the internal 256GB SSD.
- Verify `/Volumes/WD_BLACK/System/Scripts/wd_black_env.sh` is active before installing packages (`sf storage`).
- Respect exact casing on `/Volumes/WD_BLACK` (Case-sensitive APFS).
- Never install global packages to `/opt/homebrew` or run `pip install --user` to `~/.local`.
- Only the lightweight Prefect `launchd` control-plane is permitted on internal SSD (see `/Volumes/WD_BLACK/Memorry/prefect.md`).
