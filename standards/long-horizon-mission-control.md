# Spec: Long-Horizon Autonomous Mission Control (Phase 8)

## Objective

Redesign SoftwareFactory's `/control-plane` into a **Long-Horizon Autonomous Mission Control Center** harmoniously blended with the existing host telemetry strip (`Canonical DB WD_BLACK`, `Resource Governor`, `Sandbox Gate AC-26`) and live **Active Runs ("Đang chạy hiện tại")** monitor.

Missions are multi-day (up to 7+ days / 168h) autonomous multi-agent loops organized around pluggable **Playbook Keys**.

### Playbook Key #1: `website-reverse-engineer`
Given a target website URL (e.g., TikTok, IELTS League, SaaS apps), autonomously produce a **commercializable, multi-user full-stack web application** under `projects/products/<slug>` with:
- **Zero calls to the target site's real APIs** (100% clean-room self-built backend, multi-user auth, database schema, realtime/business logic, synthetic & local WD_BLACK media/seed data).
- **Target Parity >= 99%** on both **functionality** and **user experience (UX/UI + responsive Desktop 1440px & Mobile 390px + state persistence)** compared directly against the real website's captured baseline.
- **Evidence-driven reverse engineering** powered by **morluto/rea** (`rea-agents` CLI/MCP: CDP inspection, script/bundle analysis, HAR/scenario capture, stateful `environment-build`, **Reconstruction Obligation Ledger**, and **Reconstruction Coverage**) combined with **perfectclone** (static asset/CSS/font snapshot after resolving inner iframes) and **dittu** (rendered DOM component extraction & pixel-diff verification).
- **Dynamic Self-Organizing AI Company**: CLI/HTTP adapters (`codex_local`, `agy_local`, etc.) act strictly as **Model Gateways**. Each mission dynamically spawns its own organization (**CEO → Team Lead → RE/REA Analyst → Backend/DB Architect → Frontend Builder → Dynamic Domain Specialists → Independent QA/E2E → UX/Visual Parity Critic → Clean-Room Security Auditor**).
- **Autonomous Consensus Quorum (>80%)**: Phase transitions, sprint acceptance, and final 99% release gates are voted on by the independent agent council. Weighted approval **> 80%** auto-approves without human intervention.
- **Zero-Human Blackbox Auto-Login, Auto-Onboarding & Smart Preflight**: Before entering the multi-day loop (and automatically again in `discovery_rea` for client-side SPA login walls or expired tabs), Mission Control integrates `shared/libs/web-qa` (`BlackBoxWebQAFlow` in `ensure_auth` mode) over the designated SoftwareFactory Chrome Profile (`web-qa` by default for generic sites, or domain-pinned profiles like `feedcontrolbot`). It automatically reuses active Chrome sessions, logs in from the `0600` credential vault, auto-registers synthetic accounts using Gmail plus-addressing + multi-tier Gmail OTP/magic-link extraction (including `sf-gmail-oauth`), or completes Google/Gmail OAuth (`Continue with Google`), then automatically detects and completes multi-step post-login/post-signup **onboarding wizards** (workspace/org setup, website URL, dropdowns/ARIA comboboxes, radios, choice cards, terms checkboxes, optional invite/connect skip, free-tier selection), verifies F5 reload persistence, and keeps the authenticated Chrome tab open (`keep_open=True`) for immediate `REA` CDP attachment. Blocking resource requests are ONLY surfaced when a genuine human-only gate (CAPTCHA / Turnstile / Google 2FA / mandatory credit-card paywall / unconfigured Gmail) appears — **never bypassed**.

## Tech Stack & Managed Toolchain (WD_BLACK Only)

- **Control Plane Backend**: Python 3 standard library (`ThreadingHTTPServer` + SQLite WAL on `/Volumes/WD_BLACK/System/SoftwareFactory/factory.db`).
- **Control Plane Frontend**: Zero-build ES modules (`dashboard/static/control-plane-pages.js`, `dashboard/static/mission-control.js`, `dashboard/static/mission-control.css`, `dashboard/index.html`).
- **Managed External Toolchain on `/Volumes/WD_BLACK/System/Tools/`**:
  - `rea-run.sh` → `rea-agents@7.0.0` running on `/Volumes/WD_BLACK/System/Environments/node24/bin/node`
  - `perfectclone-run.sh` → `eshaangulati123/perfectclone` in `/Volumes/WD_BLACK/System/Tools/perfectclone/.venv`
  - `dittu-run.sh` → `Manish-Tamang/dittu` in `/Volumes/WD_BLACK/System/Tools/dittu`
  - Playwright Chromium cache → `/Volumes/WD_BLACK/System/Caches/playwright`

## Commands

```bash
# Syntax & full unit test suite
python3 -m py_compile dashboard/server.py dashboard/control_plane/*.py dashboard/routes/*.py scripts/*.py
python3 -m unittest discover -s scripts -p 'test_*.py' -v

# Mission Control focused tests
python3 -m unittest scripts/test_mission_control.py -v

# Storage leak verification (must report 0 leaks on internal SSD)
/Volumes/WD_BLACK/System/Scripts/audit_storage_guard.sh

# Dashboard server
python3 dashboard/server.py
```

## Project Structure

```text
dashboard/control_plane/
├── migrations/009_phase8_long_horizon_missions.sql  # 7 mission tables + indexes
├── mission_blackbox_auth.py                         # Blackbox Auto-Login adapter (web_qa ensure_auth, 0600 vault hygiene, CDP tab check)
├── mission_playbooks.py                             # Pluggable Playbook registry + Key #1 Website RE + Preflight
├── mission_engine.py                                # Persistent Mission Loop Engine, Org Generator, >80% Consensus Council
├── runtime.py                                       # Mounts MissionEngine + background scheduler
dashboard/routes/
├── control_plane.py                                 # /api/missions/* HTTP routes (incl. /blackbox-login) + CSRF protection
dashboard/static/
├── mission-control.css                              # Dedicated styling for Mission Control + Mixed CP layout
├── mission-control.js                               # Mission launcher, Org Chart, Consensus Council, Obligation Ledger, Preflight cards
├── control-plane-pages.js                           # Mixed Control Plane page (3 core cards + Mission KPI + Mission Control + Live Active Runs + collapsible Ops)
scripts/
├── test_mission_control.py                          # Comprehensive unit, loop, consensus, clean-room, and HTTP API tests
```

## Mission Lifecycle State Machine

```text
draft -> preflight -> [awaiting_resources <-> preflight] -> org_provisioning -> running
running <-> paused
running -> consensus_review -> running (next improvement iteration) | completed (>=99% parity + clean-room + >80% consensus)
running -> awaiting_resources (hard blocker: expired session / CAPTCHA / repeated stall)
any -> cancelled | failed
```

### Continuous Loop Phases (Key #1: `website-reverse-engineer`)
1. `preflight`: Resolve redirects/iframes, probe auth wall & media requirements, inventory `WD_BLACK` local assets, check `blackbox_login` / `rea` / `perfectclone` / `dittu` readiness, automatically execute **Blackbox Auto-Login** (`ensure_auth` on Chrome CDP with `keep_open=True`) when auth is needed so `chrome_login` is marked `auto_satisfied`, and create blocking resource requests only on genuine human-only gates (CAPTCHA / 2FA).
2. `discovery_rea`: Ensure a live (authenticated or public) Chrome CDP tab is open via Blackbox Auto-Login (catching client-side SPA login walls missed by passive HTTP probe and recovering closed tabs), write sanitized `.mission-artifacts/blackbox-auth-summary.json`, run `rea` CDP inspection / script export / bundle analysis / HAR capture + `perfectclone` static reference + `dittu` DOM extraction + populate `mission_obligations` ledger (merging live Blackbox discovered routes).
3. `org_bootstrap`: Spawn CEO over verified Model Gateway → CEO analyzes target complexity and spawns tailored AI Org Chart (`team_lead`, `rea_analyst`, `backend_architect`, `frontend_builder`, dynamic domain specialists, independent `qa_e2e_engineer`, `ux_parity_critic`, `cleanroom_security_auditor`) with cross-gateway diversity where available.
4. `architecture_spec`: Produce clean-room multi-user architecture spec + DB schema + synthetic seed data plan + screen/flow map (`map.md`, `flows.mmd`) → Council votes (>80% required to lock spec).
5. `build_loop` ↔ `verify_compare` ↔ `consensus_gate` (repeats continuously across hours/days):
   - CEO selects highest-leverage uncovered obligations & parity gaps for Iteration `N`.
   - Engineering roles execute bounded tasks in `projects/products/<slug>` via verified Model Gateways (visible live in Active Runs).
   - Independent Verification Suite runs: TypeScript/build/model tests + Playwright E2E (1440px & 390px + multi-user flows) + Visual/UX Diff vs real site baseline + REA Coverage evaluation + **Clean-Room Zero-Origin-API Scanner**.
   - **Consensus Council (>80% weighted quorum)** votes on Iteration `N`.
     - If `> 80%` approve and `overall_parity_pct >= 99.0` and `clean_room_verified`: advance to `release_ready` → `completed`.
     - If `> 80%` approve and parity `< 99.0`: accept iteration checkpoint, auto-commit milestone, feed remaining gaps into Iteration `N+1`.
     - If `<= 80%`: capture dissenting findings as mandatory P0 rework items for Iteration `N+1`.

## Boundaries

- **Always:** Enforce `WD_BLACK` storage guard; respect Mac mini M4 24GB RAM via `ResourceGovernor` (sequential heavy agent/browser execution); redact secrets; enforce CSRF + auth on all mutating HTTP endpoints; scan built code for zero target-origin API calls.
- **Ask / Surface Preflight Blocker:** When target website requires authenticated Chrome profile login, CAPTCHA/human verification, or genuinely ungeneratable proprietary assets not found on `WD_BLACK`.
- **Never:** Install tools/caches/projects onto internal SSD; bypass CAPTCHAs or anti-bot protections; emit target-site API calls or hotlinks in generated applications; break existing Control Plane API contracts or unit tests.

## Success Criteria

1. `rea`, `perfectclone`, and `dittu` installed and verified strictly on `/Volumes/WD_BLACK/System/Tools/`.
2. Migration `009_phase8_long_horizon_missions.sql` applies cleanly and idempotently on existing `factory.db`.
3. Creating a mission with a target URL runs real Preflight recon (resolving iframes/auth/WD_BLACK assets), dynamically generates an AI Org Chart bound to verified Model Gateways, executes bounded loop iterations with REA + Clean-Room scanning + >80% Consensus Council voting, and surfaces live activity inside `/api/runs/active`.
4. `/control-plane` cleanly mixes the 3 core telemetry cards + Mission KPI card + Mission Command Center + Live Active Runs + collapsible History & System Ops.
5. All existing unit tests + new `scripts/test_mission_control.py` pass 100%, and `audit_storage_guard.sh` reports 0 leaks.
