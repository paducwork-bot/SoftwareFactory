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

Website missions start with 100 iterations by default. At the end of a batch, the scheduler pauses. Each explicit continuation at the limit adds 100 iterations, including beyond 1,000. Resuming early or finishing a pending verification or vote keeps the existing allowance. Existing missions retain their saved limits, and explicit API overrides remain available. Deadline, token, resource and progress checks still apply.

### Continuous Loop Phases (Key #1: `website-reverse-engineer`)
1. `preflight`: Resolve redirects/iframes, probe auth wall & media requirements, inventory `WD_BLACK` local assets, check `blackbox_login` / `rea` / `perfectclone` / `dittu` readiness, automatically execute **Blackbox Auto-Login** (`ensure_auth` on Chrome CDP with `keep_open=True`) when auth is needed so `chrome_login` is marked `auto_satisfied`, and create blocking resource requests only on genuine human-only gates (CAPTCHA / 2FA).
2. `discovery_rea`: Ensure a live (authenticated or public) Chrome CDP tab is open via Blackbox Auto-Login (catching client-side SPA login walls missed by passive HTTP probe and recovering closed tabs), write sanitized `.mission-artifacts/blackbox-auth-summary.json`, run `rea` CDP inspection / script export / bundle analysis / HAR capture + `perfectclone` static reference + `dittu` DOM extraction + populate `mission_obligations` ledger (merging live Blackbox discovered routes).
3. `org_bootstrap`: Spawn CEO over verified Model Gateway → CEO analyzes target complexity and spawns tailored AI Org Chart (`team_lead`, `rea_analyst`, `backend_architect`, `frontend_builder`, dynamic domain specialists, independent `qa_e2e_engineer`, `ux_parity_critic`, `cleanroom_security_auditor`) with cross-gateway diversity where available.
4. `architecture_spec`: Run [backend discovery and evaluation](#backend-reuse-in-website-missions) before the vote. Produce clean-room multi-user architecture spec + DB schema + synthetic seed data plan + screen/flow map (`map.md`, `flows.mmd`) → Council votes (>80% required to lock spec).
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


## Backend reuse in website missions

Under **Mission Control → Tùy chọn nâng cao → Backend**, choose automatic discovery, prefer reuse, or build from scratch. The API accepts the following fields in `config`.

```json
{
  "backend_strategy": "auto",
  "repository_discovery": {
    "enabled": true,
    "prefer_internal_registry": true,
    "search_github": true,
    "docker_trials": true,
    "evaluate_updates": false,
    "early_stop": true,
    "budget_seconds": 300,
    "max_candidates": 10,
    "sandbox_top_candidates": 3,
    "allow_multi_repo": true
  }
}
```

- `auto` uses the domain detected at preflight, observed capabilities and up to two public capability terms chosen by the CEO. Generic content sites with fewer than two detected capabilities and no matching CEO terms skip discovery. `reuse` also searches for simple sites. `custom`, `enabled: false` and `acceptance_spec.requires_backend: false` disable discovery.
- Discovery and evaluation are checkpoints inside `architecture_spec`. The existing phase schema and build loop remain compatible. Mission events record discovery, evaluation and the decision. The Mission overview shows results from `summary.backend_reuse`. Spec retries reuse the persisted decision. A new organization bootstrap clears it.
- Previously integrated modules from completed missions take priority when domain and search terms match. The registry uses the existing mission database. The Scout also checks its local candidates and excludes rejected, inactive and watchlist-only repos. Turning off GitHub Search still allows inspection of public GitHub commits from the registry. Use `custom` to disable all repository access.
- GitHub receives search terms from a fixed vocabulary. Candidate inspection uses immutable Git commits and checks blob hashes, license metadata at the chosen commit, the license file, install hooks, selected code, and references to the target origin. Supported licenses are MIT, ISC, BSD-2-Clause, BSD-3-Clause and Apache-2.0. The checks are conservative filters. They cannot establish the license of every line in an upstream repository.
- The module trial runner uses the managed Node 24 binary on WD_BLACK, macOS Seatbelt and Node permissions. It only exercises JS/TS exports with JSON arguments or Fetch handlers accepting a Request and returning a JSON Response. Up to eight source files can participate through sibling imports. No server, external database, package install or upstream script is started. Tests run in disposable directories with synthetic input, no network and no host credentials. Unsupported candidates fall back to custom implementation.
- Each contract covers an actual obligation and requires two to six distinct test cases. The parent process compares expected output. A failed trial excludes the candidate. Points cover behavior (35), customization (20), integration (15), maintenance (15), measured runtime (10), documentation and tests (5). A score of at least 85 with two independent exports covering different obligations, including an HTTP API contract, qualifies a module as an API foundation. A score of 70 or above otherwise qualifies it as a module. Scores from 50 to 69 allow design reference only. Missing evidence defaults to custom work.
- Before the vote, selected files are inert copies in `.mission-artifacts/backend-reuse/`. After approval the engine checks SHA-256 hashes and provisions `src/vendor/<folder>/` with licenses and notices. Existing divergent directories are preserved. The Builder writes the adapter and business tests outside vendor. Static verification checks hashes, ES imports and call sites. The ordinary typecheck, unit, E2E, clean-room and release gates still apply. Static evidence alone does not establish runtime coverage.
- If integration fails, remove the unused vendor module and put its exact repo name and a specific reason on one line of `project-os/backend-fallback.md`. Only integrated entries on completed missions qualify for the next Mission's registry.

### Competition and resource limits

The plan lives in `summary.backend_reuse`. Its `capabilities` map assigns one owner per API, user flow or multi-user obligation and labels uncovered work `custom`. Missions without applicable obligations skip discovery. Discovery requests at most 25 results per public term, inspects at most ten repositories and admits up to three candidates to sequential trials. The time budget limits admission of new trials and bounds each Docker trial. In-flight GitHub and agent calls retain their own timeouts. A new trial is never started after the budget expires.

The first applicable proposal sets the workload for an obligation before execution. Competitors of the same kind receive the same inputs and expected outputs. Docker candidates may translate routes if they preserve the method sequence and target. A caller can append synthetic boundary cases through `config.acceptance_spec.backend_cases` keyed by obligation. The contract-design prompt omits these cases. The verifier compares outputs outside candidate code. The combined suite must fit the existing case limits. Keep all acceptance fixtures synthetic and free of credentials.

A single planning run shares results across byte-identical modules with identical imports, suffix, export and test suite. Identical service trees and contracts run once. Early stopping for a different service requires an up-to-date pin, at least three successful integrations and no fallbacks, a fresh passing browser check, a rank of at least 90 and a lower estimated integration cost on the same scope. Disable `early_stop` to include unproven competitors even when a strong incumbent has passed.

The base score and hard gates determine eligibility. A second score uses domain weights for behavior, customization, integration, elapsed trial time, sampled memory, maintenance and documentation. Unmeasured memory is excluded. The planner compares up to seven subsets for three candidates. It prefers broader verified coverage, then ranks quality against effort, repository count and size. Overlapping obligations, duplicated public endpoints, multiple foundations or competing revisions of the same repo cannot share a plan. Automatic mode declines combinations that exceed estimated build effort. Explicit reuse mode can surface those for Council review. Infeasible strategies do not receive fabricated scores.

Only the winning code is staged. The best qualified substitute for the same scope and kind is recorded by repo and SHA. Failed trials automatically leave other passing options eligible. A change after Council approval needs a new vote. After provisioning, only an unchanged, byte-verified staging duplicate is removed. The application tree and any staging folder containing extra files remain intact. No extra source mirror or periodic worker is required.

### Docker service trials

**Mission Control → Tùy chọn nâng cao → Thử API trong Docker** enables service trials. Existing project governance takes precedence. A new Mission without a registered project gets verification-only access. Docker Manager can start Desktop for it when factory_full_access is enabled. With backend discovery and Docker trials enabled, applicable Missions first exercise a local FastAPI service with PostgreSQL write and readback. The result in `summary.docker_probe` describes infrastructure only. The agent CLI receives no raw socket. See [project resources](project-resources.md) for opt-in AI verification and resource audits. The runtime holds a Docker lease during execution and releases it on success, mismatch, timeout and cancellation. Disabling service trials leaves the module runner available.

The Factory generates Compose configuration on stdin. It uses local image IDs, a unique project and an isolated loopback network with no published ports. PostgreSQL 17 and Redis 7 start only when detected. The probe runs independently. Each trial has CPU, memory, PID and time limits. Cleanup removes only the current trial's containers and volumes. Compose files, Dockerfiles and install scripts from upstream are never run.

| Runtime | Supported entry | Dependency policy |
| --- | --- | --- |
| Node | Direct JS/TS file from a root package | npm lock v2/v3 and SHA-512 checks. Networked installation receives regenerated metadata only and lifecycle scripts are disabled. |
| Python 3.12 | FastAPI `app` in `main.py`, `app.py`, `app/main.py`, `src/main.py` or Django `manage.py` | Fixed image with Uvicorn, Redis and psycopg. No per-repository pip installs. |
| Go 1.25 | `main.go`, `cmd/api/main.go`, `cmd/server/main.go` | Single entry file compiled offline. No external module downloads, CGO or toolchain updates. |
| Java 21 | `Main.java` or `Server.java` | Single source launch with the JDK. No Maven or Gradle builds. |

Each tree is limited to 225 selected application files and 8 MiB of source. Other dependencies, unavailable images or a failed check make a candidate ineligible. The runner checks the local Docker Desktop context and the active WD_BLACK disk. The Python image build recipe is in `scripts/fixtures/mission-runtime/Dockerfile`. Its package versions match the installed image. A rebuild produces a new ID. Review image IDs in `backend_docker.py` and rerun the integration suite before adopting a replacement.

### Adapter, migration and integration evidence

- The architect proposes 2–8 synthetic JSON cases per API obligation. The first candidate path maps to the observed `target_path` when available. Other paths retain their tested names. Optional `fields` maps public names to service names, for example `{"productName":"title"}`. Adapters apply it recursively to request objects and invert it on responses, rejecting collisions. The generated server adapter allows only exact method/path pairs, drops incoming credentials and refuses redirects. It takes the service origin from `SF_BACKEND_<id>_URL`. Dynamic identifiers, application authentication and complex data transformations require project code and business tests.
- PostgreSQL introspection identifies unique same-name matches. The optional contract field `"schema": {"orders.note":"text"}` proposes nullable columns on existing tables in the public schema. The runner accepts a closed set of identifiers and types. It records foreign keys, checks column types, tests transaction scripts in a temporary database, then compares the restored schema and row digests for affected tables. No SQL is applied to a project database. Review before applying anywhere else. Rolling back a new column after data has been written to it would delete that data.
- After Council approval the engine provisions the snapshot in `services/<folder>/`. The `.sf/` subdirectory contains the adapter, TypeScript declaration, synthetic contract and optional `up.sql` and `down.sql`. The Builder imports and calls `callBackend(method, path, body)` from a server file under `src/`.
- Candidate trials drive a Factory-owned sample form through Playwright in the isolated probe. The form uses an intercepted local browser request, the actual generated adapter and a real HTTP service. The probe never renders remote HTML. The integration gate validates hashes and the server call site, then replays the contract in fresh containers. An intermediate build may reuse a successful replay for 15 minutes within the same Mission and policy, provided the pin, source hashes, generated adapter, caller, runtime command, images and probe match. A cached result requires fresh replay before a release vote. Failure blocks release. This tests the adapter through HTTP to the backend. The application's own public route, browser behavior and production deployment still require project-specific E2E evidence. No persistent service is started.
- The Mission overview reports elapsed time, measured contract-generation tokens when supplied, integration checks, tested obligations and memory samples. Memory samples are taken after the requests and exclude the probe. They do not represent peak use.

### Auto-Select, Kaizen and upstream revisions

The Scout queries Auto-Select with public task terms. Only matched effective or essential code resources with a canonical GitHub URL and no tooling slot can enter the trial queue. Scout rejections, Track B, the anti-list and archived projects remain excluded. A recommendation grants no execution rights. The existing `resource_auto_selections` log records a `mission_backend` selection after technical evaluation. Council approval and actual integration are separate events.

Migration 027 derives the registry from completed Mission summaries. It retains the latest successfully integrated pin per repository and archetype. Resources displays a separate Backend Registry tab. The Kaizen system panel aggregates completed missions once each. The AI tooling index includes up to eight approved pins at its next sync. A successful integration adds one priority point and an explicit fallback subtracts two, bounded to ±3. A ranking adjustment requires three outcomes. After six successful uses, the historical mean trial time is compared with the next measurement. This affects priority among qualified candidates only. Licenses, safety, functional thresholds and Council review remain mandatory.

During a six-hour knowledge radar cycle Kaizen checks metadata for up to five least recently checked repositories. A changed head triggers a review indicator. The default stays pinned. Enable `evaluate_updates` in a new Mission to put the observed head through normal assessment and approval. The stable pin gets the first slot. When both versions qualify on the same scope, a challenger needs at least two additional ranking points without increasing integration effort. A failed update cannot rewrite an existing project or replace the historical pin.

The effort comparison is an uncalibrated planning heuristic. For N tested obligations, R distinct HTTP method/path pairs, D optional data services and F provisioned files per selection, the build estimate is `4N + 2R + 3D`. The integration estimate is `2N + R + 2D + floor((F-1)/25) + floor(source_bytes/524288)`, plus one point per additional repo. Lower points suggest less work. These numbers cover tested scope only. They do not establish time, cost or token savings.

Run the focused tests from SoftwareFactory on the Mac host.

```bash
source /Volumes/WD_BLACK/System/Scripts/wd_black_env.sh
python3 -m unittest discover -s scripts -p 'test_mission_backend.py' -v
SF_TEST_MISSION_DOCKER=1 python3 -m unittest discover -s scripts -p 'test_mission_docker.py' -v
SF_TEST_MISSION_DOCKER=1 python3 -m unittest discover -s scripts -p 'test_mission_backend_registry.py' -v
node --test scripts/test_mission_control_ui.mjs
python3 scripts/benchmark_mission_backend.py
python3 scripts/benchmark_mission_backend.py --compare
```

The comparison command runs six synthetic domains in three modes. It grades a prewritten correct function, an intentionally flawed single incumbent tested on public cases, and two candidates tested with an additional boundary case. The fixture measures selection and verification time and process CPU time. It does not measure application authoring, power consumption, model usage, or production success rates. The live Docker matrix is a separate test.

### Backend discovery and evidence after a website scan

New website Missions merge the authenticated navigation with the recorded REA routes. The engine checks for conversational AI, site audits, analytics ingestion, social OAuth and automation. It reads bounded script samples for supporting signals and stores only fixed identifiers in `summary.backend_flows`. Scheduling can introduce a smaller duration parsing requirement. Explicit `acceptance_spec.requires_backend=false` disables this detection. A completed Mission with an old scan and no plan returns to architecture review on explicit reopen when it has matching signals and agents.

At architecture review the search uses up to seven public terms from the detected flows, CEO suggestions and domain defaults. The planner combines internal history, fixed public references and GitHub results. A transient search failure without any trial or selected module may defer once for 60 seconds. These queries omit the source site's name, URL, cookies, API paths and captured payloads. A reference is checked for public status, revision and matching license metadata. It supplies a design suggestion only. Code candidates still require all existing checks, trial, council review and packaging with notices. The engine verifies the approved integration in subsequent rounds. A small module can satisfy its own task only.

#### Backend priority and repeated failures

When there are open backend flows the engine assigns the backend architect first. It uses the latest round's combined smoke, database and critic evidence in `checks.flow_passed`. The initial order is chat, website audit, analytics, automation and social OAuth. After two measured failures on a flow, the planner gives another pending flow priority, then proposes an alternative integration. Up to three additional SDK or service references can come from GitHub search within the existing candidate limit. Topic matches alone are insufficient. The planner checks the revision and license before surfacing each suggestion. Importing code still requires the separate safety and contract checks.

After four measured attempts on each remaining flow, the engine pauses before spending another builder turn. Check integration permissions and provider configuration before resuming. Loopback errors and infrastructure faults use the existing verification recovery path. The timeline shows the selected flow, strategy, successful AI calls and provider usage when available.

#### Testing a backend flow

For the current Next.js and SQLite test runtime, add a `missionSmoke` definition to `project-os/verification/feature-index.json`. Pick the application's actual table and column. Here is a tracking example.

```json
{
  "missionSmoke": {
    "script": "verify.py",
    "sqliteEnv": "APP_DB_PATH",
    "flowReadback": {"tracking": "analytics_events.campaign"}
  }
}
```

The smoke script receives the port as its first argument. Read `json.loads(os.environ["SF_MISSION_CHALLENGES"])` for fresh markers keyed by flow. Send each marker as ordinary synthetic data through the corresponding local API, then test success, failure, tenant isolation and readback. For scheduling, use the completed worker's result. Do not write markers directly to the database or to a special table. Avoid recording tokens, customer data or prompt text in evidence.

The engine reads the designated column of a real table from its temporary SQLite database after smoke success. Only booleans are saved in `checks.backend_flows`. Missing mappings, stale markers, views and symlinks fail the check. The independent critic must also record a passing `interaction_results` entry for each identifier. Chat requires at least two successful Factory responses. Enable `project_ai` for projects that require chat. Without an authorized session a chat flow cannot pass. Only the app server receives session credentials. The smoke script sees `SF_MISSION_CHAT=1` when a grant is present. For site audits and automation, `SF_MISSION_AUDIT_ORIGIN` provides a temporary local HTTP fixture with `/complete/<marker>` and `/minimal` paths. The fixture never contacts the captured website. A failed flow returns to the ledger as a gap. G5 checks these measurements again at consensus.

A persisted marker shows that a write occurred. It does not establish the accuracy of an audit, authenticity of a provider callback, or the business result of an external action. Test those separately with accounts approved for the purpose. PostgreSQL service trials are separate from this application's SQLite readback. An app exclusively using another store needs a trusted readback adapter before it can pass these flow checks.

#### Replay a saved scan

After loading the environment and Factory CLI, run `sf repos app-clone --ai --save`. This command uses the latest saved website scan, GitHub Scout and temporary storage. It runs no Docker services from third-party repositories. With `--ai`, supported duration modules receive one AI-generated synthetic contract using only public symbols. The sandbox runs that contract, a withheld input and the isolated schedule handler. With `--save`, the separate report under `assessments/mission-replays/` appears for completed Missions without a plan. It is never used as architecture approval, product integration evidence, or shared ranking history.
