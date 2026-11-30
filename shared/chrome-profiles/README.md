# Shared Chrome Profiles

This directory stores reusable local Chrome profiles shared across automation and testing projects:

- `default/` — Primary profile with authenticated developer sessions
- `testing/` — Clean profile for manual/automated QA testing
- `automation/` — Headless-compatible profile for bots and scrapers

## Security Rule

**NEVER commit Chrome profile directories or files to Git.** They contain cookies, tokens, `Login Data`, IndexedDB, and live authenticated sessions. All profile contents are excluded by `.gitignore`.

Link a profile into any project via:
```bash
sf chrome use automation
```
