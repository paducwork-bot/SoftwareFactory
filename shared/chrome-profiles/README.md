# Centralized Chrome Profiles (SoftwareFactory Managed)

All persistent Chrome user-data directories for SoftwareFactory projects live exclusively in this directory — **never inside individual project repositories**.

Full policy, session preservation, open/close lifecycle, and delay rules: see [`standards/chrome-profile-standard.md`](../../standards/chrome-profile-standard.md) and [`shared/libs/chrome-manager/`](../libs/chrome-manager/README.md).

## Managed Profiles

Declared in `factory.yaml` under `shared.chrome_profiles.profiles`:

| Profile | Scope | Project | Debug Port | Keychain Mode | Purpose |
|---|---|---|---|---|---|
| `shared/` | `shared` (default) | All projects (`*`) | `9222` | `mock` | Unified shared Chrome profile for all SoftwareFactory projects + FeedControlBot (social sessions, Gmail/OAuth, QA) |
| `web-qa/` | `dedicated` (standby) | Standby | `9226` | `mock` | Optional isolated black-box Web QA profile (pass `--profile web-qa` when full isolation is needed) |

## Creating a Dedicated Profile for a New Project

All projects default to the unified `shared` profile (`:9222`) via `sf chrome open` or `ManagedChromeSession()`. When a project explicitly needs isolated persistent login sessions or custom extensions:

```bash
sf chrome create <project-name> \
  --project projects/<category>/<project-name> \
  --description "Dedicated Chrome profile for <project-name>" \
  --write-launcher projects/<category>/<project-name>/bin/open-chrome-profile.sh
```

Otherwise, reuse the unified default profile (`shared`, port `9222`) via `sf chrome open` or `ManagedChromeSession()`.

## Mandatory Session & Delay Rules

1. **Centralized only**: Never store Chrome profile folders or symlinks inside project repos.
2. **Never commit or inspect secrets**: All profile directories are gitignored. Inspect metadata only (never cookies, tokens, or `Login Data`).
3. **One profile = one keychain mode forever**: Always launch with `--profile-directory=Default` and `--use-mock-keychain` on macOS.
4. **Attach-first & graceful shutdown**: If Chrome is already open, attach via CDP temporary tabs (`Target.createTarget` / `Target.closeTarget`) and leave it open. If script-owned, wait `cookie_flush_settle_seconds` (`3.0s`), close via CDP `Browser.close` (`15s`) → fallback `SIGTERM` main PID only (`10s`, never `--type=*` helpers), and respect `restart_cooldown_seconds` (`2.5s`) before reopening.
5. **Pacing & circuit breaker**: Use jittered delays (`1.5–3.5s` per request, `3–7s` per target), batch chunk pauses (`20–30s` every 20 targets), cross-process `ProfileLock`, and stop immediately on 3 consecutive risk/rate-limit/login failures (`shared/libs/chrome-manager/chrome_session.py`).
6. **AI Agent MCP Control (`chrome-devtools-shared`)**: AI agents MUST control Chrome via the `chrome-devtools-shared` MCP server (attached to `shared` on `127.0.0.1:9222`), NEVER via macOS default personal Chrome (`/Users/sever/Library/Application Support/Google/Chrome/DevToolsActivePort`). Open/reuse only your own tab, close only your tab via `close_page`, and always pause for the user on login/2FA/SMS OTP/CAPTCHA/legal confirmations.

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
