# Postmortem: Chrome Login Session Loss in `feedcontrolbot`

**Date:** 2026-11-30
**Severity:** 🟡 Medium
**Duration:** 6 days (2026-11-24 14:58 → 2026-11-30 13:59)
**Project:** `projects/automation/feedcontrolbot` (compared against `projects/learning/language-extension`)
**Author:** Bé (with Anh Đức)

## Summary

`feedcontrolbot` repeatedly lost Google/TikTok/Douyin login sessions in its dedicated Chrome profile (`.chrome-feedcontrol-profile`), causing 26/26 TikTok targets in the daily run to fail with `tiktok_profile_requires_login_or_verification`. Investigation against `language-extension` (whose `.chrome-test-profile` stayed healthy) revealed two compounding defects: inconsistent `--use-mock-keychain` launch flags across entrypoints (causing macOS `OSCrypt` key mismatch `v10` vs `v11`) and abrupt Chrome process termination (`SIGTERM`/`SIGKILL` including Network Service helper PIDs) that prevented `SQLitePersistentCookieStore` from flushing cookies to disk.

## Timeline

| Time | Event |
|------|-------|
| 2026-11-22 19:01 | User signed in to Google in `.chrome-feedcontrol-profile`; `Default/Web Data` (`token_service`) stored refresh token with `v10`. |
| 2026-11-24 06:00 | Daily run on Chrome 157 completed with `0` token decryption errors. |
| 2026-11-24 14:58 | Chrome updated to `158.0.8127.38` and profile was opened with mismatched keychain flags. `gaia_cookie` was cleared, account entered `signin_pending`, and `Default/Cookies` was overwritten with 10 guest TikTok cookies encrypted with `v11`. |
| 2026-11-25 → 11-30 | 100% of runner launches emitted `Failed to decrypt token for service AccountId-...`. `Default/Cookies` mtime stayed frozen at `2026-11-24 14:58:45` despite hundreds of crawls; 358 orphaned `.com.google.Chrome.*` atomic-write temp files and stale `SingletonLock` accumulated. |
| 2026-11-30 13:38 | Detection & forensic comparison against `language-extension/.chrome-test-profile`. |
| 2026-11-30 13:59 | Unified Chrome launch/shutdown in `feedcrawler/chrome.py`, updated all callers, added canonical `bin/open-chrome-profile.sh`, backed up corrupted profile, added unit tests (121/121 passing), and documented rules in `AGENTS.md` and `knowledge-base/`. |

## Root Cause

1. **Inconsistent Keychain flags across launch entrypoints (`--use-mock-keychain` mismatch):**
   - `feedcrawler/chrome.py` and `tools/dashboard_server.py` launched Chrome with `--use-mock-keychain` and `--profile-directory=Default`.
   - `tests/debug_open_chrome.py` and `tools/debug_by_chrome.py` launched the same profile **without** `--use-mock-keychain` and without `--profile-directory=Default`.
   - Opening the same macOS Chrome profile sometimes with mock keychain and sometimes with real macOS Keychain (`Chrome Safe Storage`) switches the `OSCrypt` encryption key, making existing cookies/OAuth tokens undecryptable (`Failed to decrypt token for service`) and dropping sessions.
2. **Abrupt shutdown (`SIGTERM` / `SIGKILL`) without CDP `Browser.close`:**
   - `direct_api.py` spawned a new Chrome per URL, kept it open ~8–10 seconds, then sent `SIGTERM` → `SIGKILL` after 5s. Chromium's `SQLitePersistentCookieStore` flushes on a ~30s timer or graceful exit, so `Default/Cookies` never flushed and 358 `.com.google.Chrome.*` temp files + stale `SingletonLock` were left behind.
   - `tools/dashboard_server.py`'s **Close Profile** button matched all `ps` rows containing `--user-data-dir=` — including `--type=utility` (Network Service / Storage Service) and `--type=renderer` helpers — and sent `SIGTERM` to every PID simultaneously, killing Network Service before cookie flush.
3. **Spawn-per-job collision with interactive Chrome & `launchd`:**
   - `com.feedcontrolbot.account-pools` polls every 30s on the same `original` profile without checking for an already-open Chrome DevTools session, whereas `language-extension` runs a single long-lived Chrome instance via `open-chrome-test-profile.sh` and attaches over CDP without ever killing Chrome.

## Impact

- 6 days of degraded/failing daily TikTok crawls (culminating in 26/26 failures on 2026-11-30).
- Corrupted/mismatched encryption state in `.chrome-feedcontrol-profile` requiring backup and fresh login.
- No permanent data loss (corrupted profile backed up to `/Volumes/WD_BLACK/System/Temp/chrome-feedcontrol-profile-bak-20261130`).

## Resolution

- Centralized canonical Chrome launch flags in `feedcrawler/chrome.py` (`build_chrome_args()` always sets `--user-data-dir`, `--profile-directory=Default`, `--remote-debugging-address=127.0.0.1`, `--remote-debugging-port`, `--use-mock-keychain`, `--no-first-run`, `--no-default-browser-check`).
- Implemented graceful shutdown (`terminate_browser_process()` & `close_chrome_profile()`): send CDP `Browser.close` first and wait up to 15s; fall back to `SIGTERM` on **main browser PID only** (filtering out `--type=*` helpers); `SIGKILL` only as last resort; clean stale `SingletonLock` only when no main Chrome process is alive.
- Updated `direct_api.py` (`BrowserSession`) to detect an already-running Chrome on the profile (`find_running_chrome_devtools()`), attach via CDP (`Target.createTarget` / `Target.closeTarget`), and leave the user's browser running.
- Unified `dashboard_server.py`, `debug_open_chrome.py`, `debug_by_chrome.py`, `instagram_posts.py`, `instagram_stories.py`, and added canonical manual script `app/feedcrawler-runner/bin/open-chrome-profile.sh`.
- Added 9 unit tests in `tests/test_chrome.py` (121/121 total passing) and codified rules in `feedcontrolbot/AGENTS.md` and `project-os/{setup,safety,operations}.md`.

## Lessons Learned

1. **One profile = one keychain mode forever:** Never mix `--use-mock-keychain` and real macOS Keychain on the same `--user-data-dir`. Every script, dashboard button, debug helper, and manual launch command must share one canonical argument builder / launcher script.
2. **Never kill Chrome helper processes (`--type=*`):** Always close Chrome gracefully via CDP `Browser.close` (or `Cmd+Q`), and if falling back to `SIGTERM`, target **only** the main browser PID (command line without `--type=`). Killing Network Service directly prevents SQLite cookie flushes.
3. **Prefer long-lived Chrome + CDP tab attach over spawn/kill per task:** Reusing an already-open Chrome via CDP (`Target.createTarget` → work → `Target.closeTarget`) eliminates restart overhead, lock races, and cookie flush loss.
4. **Watch for early forensic signals:** `Failed to decrypt token for service` in Chrome stderr, frozen `Default/Cookies` mtime, orphaned `.com.google.Chrome.*` files, or stale `SingletonLock` immediately indicate keychain mismatch or unclean shutdown.

## Action Items

- [x] Unify all `feedcontrolbot` Chrome launch/shutdown paths in `feedcrawler/chrome.py`
- [x] Add canonical manual launcher `app/feedcrawler-runner/bin/open-chrome-profile.sh`
- [x] Add mandatory Chrome profile rules to `feedcontrolbot/AGENTS.md` and `project-os/{setup,safety,operations}.md`
- [x] Record pattern & lessons in `knowledge-base/patterns/chrome-automation.md` and `knowledge-base/lessons-learned/2026-11_chrome-profile-management.md`
- [ ] Re-login once in clean `.chrome-feedcontrol-profile` via `./bin/open-chrome-profile.sh` and verify zero `Failed to decrypt token` errors on next daily run

## Could This Happen in Other Projects?

- **`language-extension`:** Already follows the canonical pattern (`project-os/scripts/open-chrome-test-profile.sh` with `--use-mock-keychain` + `--profile-directory=Default`, long-lived browser, CDP attach via `connectOverCDP`, zero crash artifacts).
- **`chromecontroller` / future automation projects:** Any macOS project launching Chrome with `--user-data-dir` (especially under `launchd` / Prefect) must adopt the canonical launch & graceful shutdown pattern in `knowledge-base/patterns/chrome-automation.md`.
