# Centralized Chrome Profiles (SoftwareFactory Managed)

All persistent Chrome user-data directories for SoftwareFactory projects live exclusively in this directory — **never inside individual project repositories**.

Full policy, session preservation, open/close lifecycle, and delay rules: see [`standards/chrome-profile-standard.md`](../../standards/chrome-profile-standard.md) and [`shared/libs/chrome-manager/`](../libs/chrome-manager/README.md).

## Managed Profiles

Declared in `factory.yaml` under `shared.chrome_profiles.profiles`:

| Profile | Scope | Project | Debug Port | Keychain Mode | Purpose |
|---|---|---|---|---|---|
| `shared/` | `shared` (default) | All other projects (`*`) | `9220` | `mock` | Shared Chrome profile for general QA, testing, and ad-hoc browser tasks |
| `feedcontrolbot/` | `dedicated` | `projects/automation/feedcontrolbot` | `9222` | `mock` | FeedControlBot persistent social media crawling sessions |
| `language-extension/` | `dedicated` | `projects/learning/language-extension` | `9224` | `mock` | OnlyDict web + Manifest V3 extension QA & Playwright CDP verification |

## Creating a Dedicated Profile for a New Project

When a project needs isolated persistent login sessions, runs scheduled background jobs (`launchd`/cron), or loads custom unpacked extensions:

```bash
sf chrome create <project-name> \
  --project projects/<category>/<project-name> \
  --description "Dedicated Chrome profile for <project-name>" \
  --write-launcher projects/<category>/<project-name>/bin/open-chrome-profile.sh
```

Otherwise, reuse the shared profile (`shared`, port `9220`) via `sf chrome open shared` or `ManagedChromeSession("shared")`.

## Mandatory Session & Delay Rules

1. **Centralized only**: Never store Chrome profile folders or symlinks inside project repos.
2. **Never commit or inspect secrets**: All profile directories are gitignored. Inspect metadata only (never cookies, tokens, or `Login Data`).
3. **One profile = one keychain mode forever**: Always launch with `--profile-directory=Default` and `--use-mock-keychain` on macOS.
4. **Attach-first & graceful shutdown**: If Chrome is already open, attach via CDP temporary tabs (`Target.createTarget` / `Target.closeTarget`) and leave it open. If script-owned, wait `cookie_flush_settle_seconds` (`3.0s`), close via CDP `Browser.close` (`15s`) → fallback `SIGTERM` main PID only (`10s`, never `--type=*` helpers), and respect `restart_cooldown_seconds` (`2.5s`) before reopening.
5. **Pacing & circuit breaker**: Use jittered delays (`1.5–3.5s` per request, `3–7s` per target), batch chunk pauses (`20–30s` every 20 targets), cross-process `ProfileLock`, and stop immediately on 3 consecutive risk/rate-limit/login failures (`shared/libs/chrome-manager/chrome_session.py`).

## CLI Commands

```bash
sf chrome list                          # List shared & dedicated profiles with port, keychain, size, status
sf chrome status [profile]              # Inspect metadata, crash temp files, lock & CDP state
sf chrome path [profile]                # Print canonical path (defaults to `shared`)
sf chrome open [profile] [start_url]    # Open Chrome with canonical flags (defaults to `shared`)
sf chrome close [profile]               # Gracefully close Chrome (settle + CDP Browser.close + main PID fallback)
sf chrome create <name> [...]           # Create & register a new dedicated profile with unique CDP port
sf chrome doctor                        # Run session-hygiene & stray-profile verification
```
