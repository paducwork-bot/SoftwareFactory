# SoftwareFactory — Mandatory Agent & Resource Rules (WD_BLACK Only)

These rules apply to **every AI agent, script, and developer** operating inside `/Volumes/WD_BLACK/Documents/SoftwareFactory` and on this Mac mini M4 host.

## 1. Strict Storage Policy — WD_BLACK Only

The internal SSD is small (256GB / ~228Gi usable) and **MUST NOT** store project libraries, package caches, browser binaries, ML models, virtual environments, datasets, or build artifacts.

- **Single source of truth for environment variables**:
  ```bash
  source /Volumes/WD_BLACK/System/Scripts/wd_black_env.sh
  ```
- **Mount check**: Before installing any library, runtime, model, or browser, verify `/Volumes/WD_BLACK/System` is mounted. If not mounted, **STOP** — never fall back to `/Users/sever`.
- **Case-sensitive filesystem**: `/Volumes/WD_BLACK` is **APFS (Case-sensitive)**. Always use exact casing:
  - `/Volumes/WD_BLACK` (NEVER `WD_Black`)
  - `/Volumes/WD_BLACK/System` (NEVER `system`)
  - `/Volumes/WD_BLACK/Memorry` (existing runbook folder)
  - `/Volumes/WD_BLACK/Documents/SoftwareFactory`

## 2. Mandatory Install & Cache Destinations

Every tool MUST write exclusively to `/Volumes/WD_BLACK`:

| Tool / Resource | Required Location on WD_BLACK |
|---|---|
| `npm` global packages | `/Volumes/WD_BLACK/System/Environments/npm-global` (`NPM_CONFIG_PREFIX`) |
| `npm` cache | `/Volumes/WD_BLACK/System/Caches/npm_cache` (`NPM_CONFIG_CACHE`) |
| `pnpm` store / cache / global | `/Volumes/WD_BLACK/.pnpm-store`, `/Volumes/WD_BLACK/System/Caches/pnpm`, `/Volumes/WD_BLACK/System/Environments/pnpm` |
| `bun` global / cache | `/Volumes/WD_BLACK/System/Environments/bun`, `/Volumes/WD_BLACK/System/Caches/bun` |
| `yarn` / `corepack` cache | `/Volumes/WD_BLACK/System/Caches/yarn`, `/Volumes/WD_BLACK/System/Caches/corepack` |
| `pip` / `uv` / `pipx` | `/Volumes/WD_BLACK/System/Caches/{pip_cache,uv}`, `/Volumes/WD_BLACK/System/Environments/{pipx,uv-python,uv-tools}` |
| Python virtualenvs (`.venv`) | Inside the project directory on `WD_BLACK` or `/Volumes/WD_BLACK/System/Environments/` |
| `Homebrew` cache / logs / temp | `/Volumes/WD_BLACK/System/Caches/Homebrew`, `/Volumes/WD_BLACK/System/Logs/Homebrew`, `/Volumes/WD_BLACK/System/Temp/homebrew` |
| `Playwright` / `Puppeteer` / `Cypress` | `/Volumes/WD_BLACK/System/Caches/{playwright,puppeteer,cypress}` |
| ML models (`HuggingFace`, `PyTorch`, `Ollama`) | `/Volumes/WD_BLACK/System/Caches/{huggingface,torch,ollama}` |
| `node-gyp` / `TypeScript` / `Expo` / `CloakBrowser` | `/Volumes/WD_BLACK/System/Caches/{node-gyp,typescript,expo,cloakbrowser}` |
| `Cargo` / `Rustup` / `Go` / `Gradle` / `Android` | `/Volumes/WD_BLACK/System/Environments/{cargo,rustup,go}`, `/Volumes/WD_BLACK/System/Caches/{go-mod,go-build,gradle,android}` |
| Temporary files (`TMPDIR`) | `/Volumes/WD_BLACK/System/Temp` |
| Docker data | `/Volumes/WD_BLACK/DockerData` |
| Chrome automation profiles | `/Volumes/WD_BLACK/Documents/SoftwareFactory/shared/chrome-profiles` or `/Volumes/WD_BLACK/System/Chrome_Profiles` |
| Job logs / PM2 / Wrangler | `/Volumes/WD_BLACK/System/Logs/` |

## 3. Prohibited Actions on Internal SSD

NEVER do any of the following on `/Users/sever` or `/opt/homebrew`:
- NEVER install global npm packages into `/opt/homebrew` (verify `npm prefix -g` points to `/Volumes/WD_BLACK/System/Environments/npm-global`).
- NEVER run `pip install --user` (writes to `~/.local`) or create project `.venv` under `/Users/sever`.
- NEVER download Playwright/Chromium/CloakBrowser binaries, HuggingFace/Ollama models, datasets, media outputs, or archives onto the internal SSD.
- NEVER create duplicate folders by mistyping case on `WD_BLACK`.

## 4. Only Approved Internal SSD Exception

Per `/Volumes/WD_BLACK/Memorry/prefect.md`, ONLY the lightweight **Prefect `launchd` control-plane** remains on internal SSD because macOS `launchd` rejects `/Volumes/WD_BLACK` with `Operation not permitted`:
- `/Users/sever/System/Environments/prefect_env`
- `/Users/sever/System/Temp/prefect_home`
- `/Users/sever/System/Logs/prefect`
- `/Users/sever/System/Scripts`
- `/Users/sever/System/Prefect/flows/<small_runtime_copy>`

## 5. Verification & Hardware Guardrails

- **Audit leaks anytime**: Run `sf storage` or `/Volumes/WD_BLACK/System/Scripts/audit_storage_guard.sh`.
- **Alert thresholds**: Internal SSD free `< 20GB` or `WD_BLACK` free `< 200GB`.
- **RAM ceiling**: 24GB unified memory — avoid running heavy Chrome automation, video rendering, and Docker builds concurrently (see `/Volumes/WD_BLACK/Memorry/mac4infor.md`).
- **Full standard**: See `standards/storage-and-resources.md`.

## 6. Auto-Select SoftwareFactory Resources & Blueprints

Before building new tooling, skills, workflows, or installing unfamiliar libraries, **automatically check** the compact verified index:
- **AI Tooling Index (live runtime projection)**: `/Volumes/WD_BLACK/System/SoftwareFactory/runtime-docs/AI_TOOLING_INDEX.md` (Active Capability Slot Champions, High-Leverage Gems, Active Project Labs, Architectural Blueprints, and strict Anti-List; `shared/resource-registry/AI_TOOLING_INDEX.md` is a static pointer stub).
- **Idea Watchlist (future projects)**: `/Volumes/WD_BLACK/System/SoftwareFactory/runtime-docs/github-watchlist.md`.
- **GitHub Resource CLI (for Video Factory & cross-project sessions)**:
  - `sf resources screen <repo...> [--project content-factory]` — remote 0-disk pre-audit with `license_triage` + Apple Silicon M4 `host_fit`
  - `sf resources goal "<query>" [--project content-factory]` — VI/EN goal search across Champions, Project Labs, Watchlist, and GitHub
  - `sf resources labs --project content-factory [--sync]` — inspect `configs/lab-registry.json` candidates and pinned-SHA drift
  - `sf resources --bootstrap` — regenerate runtime docs deterministically from SQLite if missing
- For slow-network UI performance work, see [Interaction latency](knowledge-base/patterns/interaction-latency.md) (`sf pattern interaction-latency`) for reproducible typing, scrolling and before/after measurements.
- Prefer matching Champions / proven Gems / Blueprints before reinventing; NEVER install anything in the Anti-List; keep all installs/caches strictly on `/Volumes/WD_BLACK`.

## 7. Chrome Control Permission & Protocol — `sf-chrome-qa` (Zone 3) / `chrome-devtools` MCP Only

When any AI agent needs to open, inspect, or interact with a live Chrome browser inside SoftwareFactory (localhost app previews, web QA, provider setup, OAuth dashboards):

- **Use `sf-chrome-qa` MCP first (global Antigravity plugin across all `.git` repos)**: Call `sf-chrome-qa` tools (`list_pages`, `new_page`, `select_page`, `navigate_page`, `take_snapshot`, `take_screenshot`, `click`, `fill`, `close_page`, etc.), which connect via `scripts/sf_chrome_mcp_launcher.py` to the isolated **Zone 3 Throwaway QA** profile (`web-qa` on `WD_BLACK`, port dynamically resolved from `factory.yaml`, loopback `127.0.0.1`, `--use-mock-keychain`).
- **Zone 2 `shared` (`:9222`)**: Reserve for Dashboard broker (`sf-tool-broker`) and tasks explicitly requiring pre-authenticated SoftwareFactory bot/OAuth sessions (always check `sf chrome cdp-state shared` first).
- **Do NOT target macOS personal Chrome (Zone 1)**: Never rely on the generic `browser` subagent when it looks for `/Users/sever/Library/Application Support/Google/Chrome/DevToolsActivePort`, and NEVER ask the user to enable `chrome://inspect/#remote-debugging` on personal Chrome.
- **Startup if closed**: If `sf-chrome-qa` cannot reach `web-qa`, launch via `sf chrome open web-qa --wait-ready` (never spawn bare Chrome without `--user-data-dir` on `WD_BLACK` and `--use-mock-keychain`).
- **Tab hygiene & boundaries** (routing guide, not a security boundary):
  - Call `list_pages` first; open your own tab (`new_page`) or reuse `about:blank`, NEVER overwrite or close unrelated user/project tabs, and close ONLY the tab(s) you opened (`close_page`) when pausing or finishing.
  - NEVER read, print, or copy cookies, `Login Data`, OAuth tokens, passwords, or App Secrets; NEVER sign Zone 1 personal accounts (primary Gmail, GitHub admin, Cloudflare, banking) into `web-qa` or `shared`.
  - ALWAYS pause and hand control back to the user for login, password re-entry, 2FA, SMS OTP, CAPTCHA, Business Verification, or legal/billing confirmations.
- **Full standard**: See `standards/chrome-profile-standard.md`.

