---
name: blackbox-web-qa
description: Run URL-only black-box Chrome QA flows (discover, auto-signup, auto-login, reload persistence, and safe UI exploration) against any live or local project website without inspecting or touching project source code.
---

# Black-Box Chrome Web QA Skill (`sf webqa`)

Use this skill whenever the user wants to test a project website on Google Chrome (discover UI/auth flows, create a test account, log in automatically, operate/explore screens, and verify runtime health) **purely from the website link**, treating the app strictly as a black box.

## Strict Isolation Rules

1. **NEVER read, grep, or inspect `<SF_ROOT>/projects/*`** during discovery, account creation, login, or exploration. Gather 100% of information from the live rendered website via Chrome CDP.
2. **NEVER bypass CAPTCHA, Turnstile, hCaptcha, reCAPTCHA, or anti-bot challenges.** If detected, stop cleanly (`BLOCKED`) or use `--interactive` so the user solves it in Chrome.
3. **Use centralized `WD_BLACK` Chrome profiles** (`web-qa` port `9226` by default, or `--fresh-context` when running against `shared` / `language-extension` so personal sessions are never logged out).
4. **Never log or commit test passwords or auth cookies.** All synthetic test accounts live in the gitignored `0600` vault `shared/credentials/web-qa-accounts.json`.

## Standard Workflow

### Step 1: Verify dedicated QA Chrome profile & Gmail readiness
```bash
python3 /Volumes/WD_BLACK/Documents/SoftwareFactory/scripts/web_qa_flow.py init-profile
python3 /Volumes/WD_BLACK/Documents/SoftwareFactory/scripts/web_qa_flow.py gmail-status --check-chrome
# If Chrome profile is not yet signed into Gmail (needed for Google OAuth or chrome-gmail):
python3 /Volumes/WD_BLACK/Documents/SoftwareFactory/scripts/web_qa_flow.py gmail-setup --profile web-qa
```

### Step 2: URL-Only Reconnaissance (`discover`)
```bash
python3 /Volumes/WD_BLACK/Documents/SoftwareFactory/scripts/web_qa_flow.py discover <TARGET_URL>
```
Inspect the generated `assessments/web-qa/<site-slug>/<run-id>/blueprint.json` and `report.md` to confirm discovered auth entry points, form fields, OAuth/CAPTCHA gates, and nav routes.

### Step 3: Account Creation (+ Auto Gmail OTP/Link) / Google OAuth Login / Full Test
- **Create a new test account using Gmail plus-addressing & auto-fetch OTP/verification link from Gmail**:
  ```bash
  python3 /Volumes/WD_BLACK/Documents/SoftwareFactory/scripts/web_qa_flow.py signup <TARGET_URL> --mail-source auto
  ```
- **Log in via Gmail / Google OAuth (`Continue with Google`) on Chrome**:
  ```bash
  python3 /Volumes/WD_BLACK/Documents/SoftwareFactory/scripts/web_qa_flow.py run <TARGET_URL> --via-google --verify-roundtrip
  ```
- **Run full end-to-end black-box QA (discover -> signup/login -> F5 reload -> safe explore -> logout/relogin)**:
  ```bash
  python3 /Volumes/WD_BLACK/Documents/SoftwareFactory/scripts/web_qa_flow.py run <TARGET_URL> --signup-new --verify-roundtrip
  ```
- **If CAPTCHA or manual Google 2FA appears**:
  ```bash
  python3 /Volumes/WD_BLACK/Documents/SoftwareFactory/scripts/web_qa_flow.py run <TARGET_URL> --interactive --keep-open
  ```

### Step 4: Review Evidence Bundle
Always summarize results from `assessments/web-qa/<site-slug>/latest-report.json` (`verdict`, auth transition, reload persistence, pages explored, console/JS/HTTP errors, blockers, and screenshot paths).
