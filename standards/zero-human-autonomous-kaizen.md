# Spec: Zero-Human Autonomous Kaizen Loop (Phase 10)

## Objective

Evolve SoftwareFactory from human-initiated missions into a **Zero-Human, Continuously Self-Optimizing Engineering Factory** running an unbounded Kaizen loop (`Observe → Prioritize → Spawn → Execute in Worktree → Immutable Verify → Pareto Ratchet + >80% Council → Auto-Merge/Rollback → Distill & Janitor`) across all active projects while strictly honoring Mac mini M4 24GB RAM and `WD_BLACK`-only storage guardrails.

---

## 1. Three-Axis Fitness Functions (Space · Time · Energy)

Every active project registered in `factory.yaml` is evaluated continuously along three orthogonal axes:

1. **Space (`subtractive-code-surgeon`) — Dung lượng & Độ gọn:**
   - Metrics: `effective_loc`, `source_files_count`, `duplicate_lines_est`, `dead_export_candidates`, `dependency_count`, `bundle_size_kb`, `client_js_kb`, `css_kb`.
   - Goal: Aggressively eliminate dead code, redundant abstractions, unused exports/CSS, and bloated dependencies (targeting 30–50%+ reduction where possible) with **zero loss of features or UX**.
2. **Time (`turbo-speed-optimizer`) — Tốc độ sản phẩm & Tốc độ phát triển:**
   - Metrics: `http_ttfb_ms`, `http_p95_ms`, `typecheck_ms`, `test_ms`, `build_ms`, `symbol_index_ms`, static performance hotspots (waterfall `await` loops, synchronous I/O in routes, `SELECT *` / unindexed queries, uncached read endpoints).
   - Goal: Drive orders-of-magnitude product speedup (10x–100x over bloated baselines) while keeping agent analysis/fix latency minimal via pre-indexed `project-os/symbol-index.json`.
3. **Energy (`energy-architecture-hardener`) — Năng lượng, Token & Độ sạch kiến trúc:**
   - Metrics: `context_tokens_est`, `lint_errors`, `type_errors`, `test_passed`, `test_failed`, `first_pass_rate`, `cache_hit_rate`, `tokens_per_improvement`.
   - Goal: Maximize output quality per token via Zero-Token-First static tools, AST/symbol context slicing, strict linting/typing, and reusable verification kits (`shared/test-kits/`).

---

## 2. Full Zero-Human Merge Policy & Five Anti-Runaway Guardrails

The opt-in policy `merge_policy = "auto_merge_main"` publishes verified changes to local `main`. The following safeguards apply.

1. **Immutable Verification Harness Guard (`path_policy.py`):**
   - Optimizing agents are hard-blocked from modifying, deleting, renaming, or skipping files under `tests/`, `__tests__/`, `e2e/`, `*.test.*`, `*.spec.*`, `project-os/verification/`, or project-declared `immutable_test_globs`.
   - Any weakening or deletion of the `"test"` / `"typecheck"` scripts in `package.json` triggers an automatic `test_script_tampering` rejection.
2. **3D Pareto Frontier Ratchet (`kaizen_pareto.py`):**
   - Prevents oscillation (e.g., speed pass adding cache code vs. space pass deleting it) and diminishing-returns churn.
   - A candidate is accepted **only if**:
     - `immutable_guard.ok == True`
     - `test_failed == 0` and `test_passed >= baseline.test_passed`
     - `type_errors <= baseline.type_errors`
     - Target axis improves by `>= min_improvement_pct`
     - Non-target axes do not regress beyond configured `tolerances` (`max_space_regression_pct`, `max_time_regression_pct`, `max_energy_regression_pct`).
3. **Asymmetric Multi-CLI Adversarial Council (`agy_local` Executes · External CLIs Critique `> 80%`):**
   - **Primary Execution Engine (`agy_local`)**: All code-writing and optimization execution roles (`code_surgeon`, `turbo_perf_engineer`, `architect_hardener`, `backend_architect`, `frontend_builder`) always prefer `agy_local` to minimize token cost.
   - **Plug-and-Play External Critics (`claude_local`, `deepseek_api`, `codex_local`, etc.)**: Any additional CLI/API provider verified in SoftwareFactory is automatically assigned strictly to **READ-ONLY review, critique, and adversarial voting** — invoked **ONLY AFTER** the candidate passes 0-token Immutable Harness + 3D Pareto Ratchet (compact diff pack, zero wasted tokens on failing candidates).
   - **Critique Feedback Loop**: Concrete `next_optimization_suggestions` returned by external critics are automatically ingested into `kaizen_opportunities` so `agy_local` implements them in subsequent cycles.
   - **Full Director Autonomy**: `FactoryMetaDirector.tick_once()` runs the entire cycle (active project discovery, 3D observation, daily GitHub scout + arena + anti-entropy pruning, optimization, review, auto-merge/rollback, distillation) automatically without human CLI commands.
4. **H1 verification before publication**
   - The Director builds the integration commit in a temporary WD_BLACK checkout. It runs syntax checks and the configured verification there. A failed check records `rolled_back` and discards the integration checkout. Live files, staged changes and branch pointers stay intact.
   - Only a successful check permits a local fast-forward. The Director rechecks the expected HEAD, branch, changed paths, project lease, cancellation and deployment state. A conflicting edit or branch change defers the opportunity for another heartbeat.
5. **Resource, Storage & Daily Energy Budget Governance:**
   - Every cycle checks `ResourceGovernor` (24GB RAM headroom, heavy Chrome/Docker/FFmpeg workloads), `StorageGuard` (`WD_BLACK` only — zero leaks on internal SSD), Global Kill-Switch (`kaizen_director_state.enabled`), and `daily_token_cap` / `max_cycles_per_day`.
   - Temporary git worktrees are always destroyed immediately after merge, discard, or rollback (**Instant Janitor**).

---

## 3. Architecture & File Layout

```text
dashboard/control_plane/
├── migrations/011_phase10_autonomous_kaizen.sql   # 5 Kaizen tables + indexes
├── path_policy.py                                 # Immutable Verification Harness Guard
├── kaizen_benchmark.py                            # Zero-Token 3D Benchmark Engine + Opportunity Scanner
├── kaizen_pareto.py                               # 3D Pareto Ratchet Gate evaluator
├── mission_playbooks.py                           # Playbooks Key #2/#3/#4 + Kaizen dynamic org generator
├── autonomous_director.py                         # FactoryMetaDirector + Infinite Loop Scheduler + Auto-Distiller
├── runtime.py                                     # Mounts `runtime.kaizen` + lifecycle hooks
dashboard/routes/
├── control_plane.py                               # `/api/kaizen/*` REST routes (Auth + CSRF)
dashboard/static/
├── kaizen-control.js                              # Autonomous Kaizen UI panel on `/control-plane`
├── control-plane-pages.js                         # Integrates Kaizen panel & status KPI
scripts/
├── benchmark_3d.py                                # CLI runner for zero-token 3D project benchmarks
├── test_autonomous_kaizen.py                      # Comprehensive Phase 10A/10B unit & integration tests
```

---

## 4. Pilot Configuration (`bottradeforex-clone`)

- **Project**: `projects/products/bottradeforex-clone` (Next.js 15 + TypeScript + SQLite)
- **Reference Oracle URL**: `https://trade.mexxai.com`
- **Merge Policy**: `auto_branch` by default, disabled until enrolled
- **Verify Command**: `npm run typecheck && npm test`
- **Immutable Globs**: `["tests/**", "project-os/verification/**"]`

---

## 5. Commands & Verification

```bash
# Run zero-token 3D benchmark + opportunity discovery on pilot project
python3 scripts/benchmark_3d.py --project bottradeforex-clone

# Run one bounded Meta-Director heartbeat tick (CLI / Prefect bridge)
python3 -m control_plane.autonomous_director --tick

# Run Phase 10 test suite
python3 -m unittest scripts/test_autonomous_kaizen.py -v

# Run full SoftwareFactory regression suite
python3 -m unittest discover -s scripts -p 'test_*.py' -v

# Verify zero internal SSD storage leaks
/Volumes/WD_BLACK/System/Scripts/audit_storage_guard.sh
```

---

## 6. Replaceable Capability Slots, Daily GitHub Scout & Anti-Entropy Policy (Phase 10C)

SoftwareFactory enforces a strict **Zero-Bloat / Anti-Entropy Principle**:
- **No permanent hardcoded tools**: Initial suggestions like `morluto/rea`, `Manish-Tamang/dittu`, and `perfectclone` are ONLY replaceable incumbent champions inside `capability_slots`. Any faster, leaner, verified challenger that beats an incumbent head-to-head replaces it automatically.
- **2-Track Daily GitHub Triage** (`dashboard/control_plane/github_scout.py` + `shared/resource-registry/query-profiles.json`):
  - **Track A (`direct_code`)**: Directly upgrades an active Capability Slot → mandatory Zero-Trust Static Safety Audit → isolated `WD_BLACK` shallow clone → **real zero-credential execution + head-to-head Arena vs. current Champion** (`DETHRONE_MARGIN = +5.0`, `runnable_pass == True` mandatory) → winner becomes `primary`, losers deleted immediately with 60-day cooldown.
  - **Track B (`idea_watchlist`)**: Interesting off-track projects → **NEVER cloned or installed**; recorded concisely in `knowledge-base/tech-radar/github-watchlist.md` (capped at top 50, auto-pruned after 90 days if stale) with `why_useful` and `future_trigger`.
- **Hard Slot Cap**: Every Capability Slot allows **at most 1 `primary` + 1 `fallback`**. Overflow is automatically retired (`replaced_by` recorded) and sandbox clones are swept immediately (`scripts/discover-github.py --prune`).

## 7. Next Evolution (Phase 10D)

- **Phase 10D**: External Website Differential Oracle (using whichever champion currently holds `web-reverse-engineering` & `visual-parity-diff` slots to benchmark functional/UX parity & `speedup_vs_reference`) + `shared/test-kits/` reusable verification library.

---

## 8. Factory-First 24/7 Self-Optimization & Unlimited Director Budget (Phase 14)

- **Factory-First Focus Policy (`focus_mode = "factory_first"` default; also supports `factory_only` and `all_projects`)**:
  - The 24/7 Meta-Director prioritizes optimizing **SoftwareFactory (`factory`) itself first** before spending autonomous cycles on downstream projects.
  - Non-`factory` projects are NOT auto-enrolled for autonomous Kaizen loops under `factory_first` / `factory_only`; instead, their sessions, errors, findings, and website-rebuild missions act as telemetry inputs to harden Factory's own pipelines (web-app build & website-rebuild-by-link flow, error-checking & project-optimization flow, and core Control Plane reliability).
- **Unlimited Director Token & Cycle Budget**:
  - `daily_token_cap = 0` and `max_cycles_per_day = 0` represent **unlimited** Director execution (no artificial daily token ceiling; explicit positive caps remain supported if ever configured). Safety remains enforced via physical RAM admission (`> 4 GB` / `> 4096 MB` free = all tasks run uncapped, ignoring inactive macOS Swap & background Chrome automation; `<= 4 GB` blocks new runs as `critical`), WD_BLACK disk headroom, SQLite execution leases, Immutable Verification Harness Guard, GPT-6.3-Astra adversarial critique, and the configured merge policy.
- **Multi-Source Signal Mining & Multi-Agent Self-Audit (`factory_self_optimizer.py`)**:
  - Zero-token signal mining across `conversations` / `chat_messages` / `chat_jobs`, human feedback (rejected Kaizen branches, mission directives/reopens, review overrides), operational errors (`runs`, `findings`, `kaizen_cycles`), and website-rebuild missions (`missions`, `mission_events`, `mission_iterations`, `mission_obligations`).
  - Periodic READ-ONLY Multi-Agent Self-Audit (Critic `gpt-6.3-astra` + Pragmatist/Architect synthesis) queues proposals in `kaizen_opportunities` (`GET /api/kaizen/signals`, `POST /api/kaizen/self-audit`).

### Proactive workflow reviews

Run `sf kaizen workflows` for a read-only preview of the next eligible reviews, exclusions and coverage. The System tab shows completed review attempts and the number of new opportunities in the last review. Migration 032 adds one row per reviewed workflow. A valid empty response counts as a review. Provider failures do not advance the rotation.

The existing self-audit scheduler reviews one workflow per eligible pass. It checks every six hours, or after an hour when there are no open Factory self-optimization opportunities. The backlog, capacity, budget and pause controls still apply. Automatic integration uses committed sources and excludes files under active edits. A review needs at least two available source files in its workflow.

- The initial rotation covers Mission, Chrome, chat, resource admission, verification, Kaizen and GitHub Scout. New requests in Factory dashboard chat and affected Mission iterations help order unreviewed workflows. Requests in external chat clients are outside this input. After the first pass, reviews more than a day old go first, oldest first. Activity continues without new messages.
- The planner reads up to 80 human messages in Factory conversations and 500 Mission warnings or errors from the last 14 days by default. Repeated events of the same kind in one iteration count once. A denied automation slot counts as resource contention, even if the message mentions Chrome.
- A proposal needs an in-scope file, an existing identifier, a cause and a distinct acceptance case. A reviewer can return an empty list. The Director checks duplicates and requires an independent review before execution. It uses the existing isolated build and merge policy.
- Add one standalone offline `scripts/test_*.py` under 64 KiB to reproduce the agreed case. Kaizen runs the same file on the base commit and candidate with a 60-second budget per run. The base must fail an assertion and the candidate must pass the same number of tests. Import errors, skips, timeouts or changes to the patch during verification cannot establish a gain. The Council receives the results and checks the agreed behavior. Chrome cases use fake CDP and disposable state.
- Future reviews receive up to five related results. Only a merged change with a successful post-merge H1 check supplies a verified commit. Rejections and pending branches help avoid repeat attempts. See the [Harness² reference](../knowledge-base/patterns/github-blueprints/google-research-harness2.md) for the design source.

### Factory chat and automatic optimization

The existing Factory installation uses `factory_only` and the persisted Factory profile. Fresh profiles default to `auto_branch`. Inspect or change only the Factory policy with the CLI.

```bash
source /Volumes/WD_BLACK/System/Scripts/wd_black_env.sh
python3 scripts/sf_kaizen_cli.py status
python3 scripts/sf_kaizen_cli.py budget factory --merge-policy auto_merge_main --allow-auto-merge-sensitive
# Return to approval for future changes
python3 scripts/sf_kaizen_cli.py budget factory --merge-policy auto_branch
```

- Codex and AGY can keep using the current checkout. With Factory auto-merge enabled, observation, baseline checks, audit, optimization and H1 use temporary checkouts of committed code. The scheduler skips paths with uncommitted work, including staged changes and new files. Scheduled audits can seek other work when the queue is blocked.
- If the current branch changes or Git is busy, automatic publication waits. A disjoint commit made before integration is included in H1 only if the reviewed patch stays identical. Any change to HEAD during H1 requires another attempt. The scheduler retries without consuming an opportunity attempt.
- Successful cycles update local `main` and append to `/Volumes/WD_BLACK/System/Logs/sf-runs/kaizen/kaizen-auto-log.md`. Automatic self-audit leaves the tracked log alone. Chat and Mission telemetry still informs proposals. Push, deploy and service reload remain separate operator actions. Existing exported branches keep their approval status.
- With `auto_branch`, live development files can still form an ephemeral overlay in the worktree. Approval cherry-picks only the verified optimization. `shadow_report` publishes no changes.

## 9. Scheduling and dashboard reads

The scheduler and workers share the same selection rules. Each worker checks eligibility again in a SQLite write transaction before claiming a task. Migration 019 adds indexes for retry history and token totals. Migration 020 stores the cutoff for each Factory batch across restarts.

- The baseline gate still runs first. Within an eligible batch the scheduler ranks critical verified issues P0, other verified bugs P1, Factory self-improvement P2 and ordinary trials P3. Severity, the most recent completed cycle, evidence and ROI break ties. A running claim is excluded from its own retry history.
- Independent paths may fill spare slots across priority tiers. A P0 or P1 blocked by a worker reserves its other paths for this pass. A reservation, dirty checkout or exported branch never creates a second reservation. The batch cutoff persists across restarts. Independent new work may run when all current tasks are blocked solely by external locks and no current worker is running.
- Workers may run concurrently on separate paths. A task without a declared path runs alone on its project. Repeated discovery preserves running workers' paths and leaves rejected proposals retired.
- Migration 021 preserves operator pauses when late Mission results update a checkpoint. Resume and feedback reopen clear the pause timestamp and reset the stall counter. Cancelled missions stay cancelled when workers return.
- Pending workers reserve capacity until they acquire an active slot or exit. Deferred starts wait for the normal heartbeat. Daily counters reset at the UTC date change.
- The dashboard reads `GET /api/kaizen/panel` for summaries and `GET /api/kaizen/cycles/<id>` for a selected cycle. The full status, project and Scout endpoints remain available. Monitoring pauses while the tab is hidden and stops when leaving Control Plane.

### Evidence, rollout and rollback

Migration 031 groups related causes across projects and keeps each repair local to its finding and target path. Repeated observations retain a signature history. Missing evidence stays pending. A review older than a touched file becomes stale. A fresh observer scan must clear the review after repair. For npm and pnpm advisories, post-merge verification checks the linked project, unchanged evidence and every recorded lock against the patched versions. Product fixes still require the project repair policy, path allowlist, budget and sandbox. Factory bug fixes use reliability checks with the existing mandatory gates.

- `SF_BUG_FIRST=active` is the default. Use `shadow` to compare both orders while claiming the legacy selection, or `canary` with `SF_BUG_FIRST_PROJECTS=factory` for a comma-separated project list. Use `disabled` to restore the old ordering and tier barriers.
- Set `SF_FINDING_BRIDGE=0` to suspend reconciliation and Factory bug claims. Existing observer and project repair policies still apply. Set `SF_DIRECTOR_REFLECTION=disabled` to stop new hypotheses and their claims. Both retain history.
- Reflection considers at most 200 completed Factory cycles from 14 days, excludes its own cycles and requires repeated recent signals within 48 hours. It submits one hypothesis at a time. Comparisons require a merge and enough later cycles in the same category to match the baseline sample size.
- Resource reports cover 30 days. Reading a blueprint is a reference. Direct adoption needs execution evidence. A verified task alone cannot establish the tool's benefit. Feedback ranking defaults to `SF_RESOURCE_FEEDBACK_SHADOW_MODE=1`. Set it to `0` only after validating attribution. Explicit rejection penalties require `SF_RESOURCE_PRUNING=active` and two distinct tasks with the same reason in the same context. Later use clears the penalty. Leave pruning unset to disable it.
- Apply environment changes to the Dashboard service and reload with `bash scripts/safe-reload-dashboard.sh --wait=90`. Reload preserves the operator pause. Inspect `python3 scripts/sf_kaizen_cli.py feedback`. Record a reviewed decision with `python3 scripts/sf_kaizen_cli.py evaluate TASK RUN RESOURCE DECISION --reason "evidence"`. Supported decisions are `trial`, `applied`, `benefit`, `failed` and `rejected`.

### Diagnosing an active Director with a waiting queue

- Check the latest heartbeat and its `blocked_opportunities` on the Factory panel. The queue total covers every open Factory task. The preview includes up to 30 running and open rows. Targets locked by live edits, pending exports, or active workers remain protected.
- In overlay mode a failed Git snapshot stops execution before contacting a builder. Check the dashboard error log for `overlay_snapshot_failed` and inspect the pre-commit hook with redaction enabled. The scheduler restores the previous attempt count and cycle reference.
- A successful observation on the same revision refreshes the six-hour schedule independently of Pareto promotion. Failed observations retry after five minutes. Each new worktree still requires a passing baseline before execution.
- On macOS, benchmark tests inherit the private WD_BLACK scratch directory. Generated test projects run inside the existing offline sandbox because Seatbelt rejects nesting. Run the same suites directly on the host as well to exercise the individual sandbox profiles.
- When Codex uses a loopback router on port 20128, the CLI sandbox blocks that connection. Live reviews use the verified fallback list, normally the 9Router API. Changing the Codex provider takes effect on the next review without writing a shared quota cooldown.
- If a reviewer cannot verify the premise, compare the reported lines against the current worktree. Pre-review and builder prompts include numbered excerpts around cited ranges and identifiers within their existing context budgets. Legacy titles without a symbol rely on keyword matches. Rejected proposals stay retired.
- For a measurable acceptance check, a new standalone Python test can print `KAIZEN_METRICS` followed by a flat JSON object on one line. Successful runs include numeric and boolean measurements in the critic receipt. Reviewers check the method in the diff before accepting results.

### Director and Long-Horizon coordination

- SQLite checks project leases and parallel Director slots together. A Mission and a Director cycle can run on different projects. On the same project, either one waits until the other releases its lease. Preflight, manual login and reopening a mission for feedback reserve the project until the operation finishes.
- In `all_projects`, the Director automatically enrolls completed website missions. It leaves Git initialization to the cycle that holds the slot. Startup recovery skips projects with a live Director lease.
- One Director tick shares its signal digest with self-audit and baseline observation. A separate SQLite lease limits self-audit to one caller across the dashboard, CLI and scheduler.
- The Mission scheduler reads retry times from `next_eligible_at`. Explicit resume or feedback reopen clears the retry time and renews an expired deadline for the configured `horizon_hours`. An unexpired deadline stays in force. When the iteration limit has been reached, both actions default to 40 more iterations, up to the existing ceiling of 1,000. Feedback cannot bypass preflight, pending resource requests or a cancellation.
- Major Director changes require an explicit approval from each mandatory reviewer. A missing or malformed Mission vote defers the decision. On a build iteration, the next attempt reuses valid votes for that iteration. A failed architecture request stays in the design phase.
- Coordinated deploy waits for synchronous Mission cycles, background workers and active SQLite leases. The Mission panel discards late responses after a selection change or navigation.

Run `python3 -m unittest discover -s scripts -p 'test_*.py'` for backend coverage and `node --test scripts/test_sf_api.mjs scripts/test_mission_control_ui.mjs` for dashboard cache and Mission panel behavior.
