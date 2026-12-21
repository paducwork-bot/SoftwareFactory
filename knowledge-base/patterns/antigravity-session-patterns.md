# Antigravity Session Patterns & Two-Tier Kaizen Governance Catalog

> Curated from an exhaustive audit of **519 Antigravity chat sessions** (345 human sessions, 1,212 human turns across 6 active workspaces) and **324 live Kaizen cycles** in `factory.db`.
> Zero raw transcripts, PII, or credentials are stored here — only verified recurring engineering root causes and preventive guardrails.

## 1. Two-Tier Kaizen Governance Matrix

| Tier | Scope | Execution Path | Merge / Publication |
|---|---|---|---|
| **Tier 1 (`auto`)** | Bug fixes (`verified_bug`, `baseline_health_fix`, `regression_fix`), speed/latency optimizations (`eliminate_blocking_io_waterfalls`, `lazy_split_heavy_imports`, `api_get_caching_and_projection`, `sql_projection_and_indexing`), untangling/consolidating overlapping or duplicate logic (`logic_consolidation`, `overlapping_flow_merge`, `duplicate_code_consolidation`, `dead_exports`). | Runs autonomously in isolated Git worktrees on `WD_BLACK` with Seatbelt sandbox (`verifier_external` for external repos). | External repos ALWAYS stage a clean local `auto_branch` (`kaizen/*`). `factory` allows `auto_merge_main` ONLY for narrow bugfix/consolidation allowlist passing Pareto + Council + Post-Build Diff Risk Gate + H1. |
| **Tier 2 (`proposal`)** | New features (`feature_proposal`), adding fallbacks/failovers (`pattern_missing_fallback`), silent-drop hardening (`pattern_silent_drop`), Chrome lifecycle upgrades (`pattern_chrome_lifecycle`), mobile/UX parity (`pattern_mobile_parity`), cross-project pattern adoption (`cross_project_pattern_adoption`). | **Quarantined in `kaizen_proposals`** — burns **0 builder tokens** until an authenticated human operator explicitly clicks **Duyệt** (with optimistic version locking & committed-tree `evidence_digest` verification). | Even after human approval and verification, ALWAYS stages a clean `auto_branch` first (`approved_proposal_stages_branch_first`) before final merge into `main`. |

## 2. Top 10 Recurring Engineering Patterns (Do / Don't)

### P01 · Antigravity Session Blindness
- **Symptom**: ~90% of user feedback and rework happens in Antigravity sessions outside Dashboard DB, leaving Factory Self-Audit blind.
- **Do**: Run incremental aggregate-only `antigravity_miner` (`POST /api/knowledge/mine-sessions` or `sf kaizen mine-sessions`) updating numeric pattern counters in `knowledge_patterns`.
- **Don't**: Never persist raw user prompts, session snippets, or secrets into SQLite or knowledge-base markdown.

### P02 · Tangled / Overlapping Logic & Dual Entrypoints
- **Symptom**: Duplicate routes, dual UI/API paths, shadow `.env.local` files, or legacy domain leaks (`mexxai.com` leaking into unrelated projects) cause fixes on Path A to leave Path B broken.
- **Do**: Consolidate to a single canonical entrypoint (`logic_consolidation` — Tier 1 `auto`) and keep configuration centralized.
- **Don't**: Never patch one copy of duplicated logic without deleting or unifying its twin.

### P03 · Missing Fallback Chains & Quota / Timeout Stalls
- **Symptom**: Upstream HTTP 429/502, LLM quota exhaustion, or wall-cap timeouts stall entire pipelines when no fallback chain or cooldown exists.
- **Do**: Propose structured failover/timeout/cooldown wrappers (`pattern_missing_fallback` — Tier 2 `proposal` requiring approval) with explicit timeout bounds and tests.
- **Don't**: Never make unbounded external API/LLM calls without timeouts or structured error surfaces.

### P04 · Interaction Latency, Lag, IME Drops & Slow Queries
- **Symptom**: Vietnamese IME typing loss, swipe/video buffering lag, slow OCR (>5s), or Cloudflare D1/SQLite full-table scans.
- **Do**: Measure before/after using `knowledge-base/patterns/interaction-latency.md` (`sf pattern interaction-latency`), eliminate blocking I/O waterfalls, and add composite SQL indexes (`auto`).
- **Don't**: Never claim speed improvements without reproducible timing measurements.

### P05 · Chrome / CDP Profile Conflicts & Lifecycle Instability
- **Symptom**: Probing Zone 1 personal Chrome (`chrome://inspect/#remote-debugging`), spawning bare Chrome without `--use-mock-keychain`, or leaking tabs causes login loss and RAM spikes.
- **Do**: Use `sf-chrome-qa` MCP (`web-qa` Zone 3 on `WD_BLACK`), call `list_pages` first, open your own tab, and close only your own tab (`standards/chrome-profile-standard.md`).
- **Don't**: Never spawn unmanaged Chrome on internal SSD or touch Zone 1 personal Chrome.

### P06 · Stale Deploy, Unreloaded Server & Dirty Worktrees
- **Symptom**: Code is fixed on disk, but live server still runs old PID/commit, browser serves stale JS without `?v=` bump, or orphaned worktrees accumulate.
- **Do**: Verify `/api/health` (`build_sha`, `schema_version`, `pid`, `boot_id`), bump static `?v=` query strings when editing JS modules, prune dead worktrees, and reload cleanly via `scripts/safe-reload-dashboard.sh`.
- **Don't**: Never assume a file edit is live until `build_sha` and live UI match `HEAD`.

### P07 · Desktop vs Mobile / iOS UI & Gesture Parity Gaps
- **Symptom**: Mobile keyboard overlapping inputs, swipe/scroll gesture collisions, audio dropping on scrub, or dark-mode styles leaking into light previews.
- **Do**: Test both desktop and mobile viewports; propose parity fixes (`pattern_mobile_parity` — Tier 2 `proposal`).
- **Don't**: Never treat desktop-only pass as sufficient for responsive user-facing apps.

### P08 · Silent Partial Data Drops in Batch & Media Pipelines
- **Symptom**: Batch jobs exit 0 / "OK" while silently swallowing exceptions and dropping rows, classifications, emojis, subtitles, or audio tracks.
- **Do**: Track `processed_count` vs `failed_count`, log structured errors, and fail-closed or retry deterministically (`pattern_silent_drop` — Tier 2 `proposal`).
- **Don't**: Never write empty `except Exception: pass` or `catch (e) {}` inside data/media processing loops.

### P09 · Write-Only Knowledge Base
- **Symptom**: Lessons learned and blueprints sit unread on disk because `ContextCompiler` never injects them and `/api/knowledge` skipped nested directories (`github-blueprints/`, `apply-playbooks/`).
- **Do**: Keep `KnowledgeBaseIndex` recursive + symlink/secret-safe, inject strictly budgeted (`<= 1000` chars) untrusted-framed curated briefs with `kb_index_version` provenance into `ContextCompiler`, and maintain `knowledge-base/index.md`.
- **Don't**: Never inject raw session logs or uncurated untrusted text directly into agent prompts.

### P10 · Kaizen Token Waste on Discarded / Already-Resolved Cycles
- **Symptom**: Historical live data showed >52M tokens spent on discarded cycles (`astra_pre_reject`, `pareto_invariant_failed`, `empty_diff`, `council_revise_exhausted`).
- **Do**: Run 0-token target-existence and baseline preflights before invoking LLMs, quarantine unapproved feature/pattern ideas in `kaizen_proposals` (0 builder tokens), and verify committed-tree `evidence_digest` before claim.
- **Don't**: Never claim or build stale proposals whose target files changed since scan.
