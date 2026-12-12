# Feature Map Standard

Every project under `projects/` must keep a feature map inside its own
`project-os/verification/` directory. The map is project-local source of truth
for **implemented features** (code-first) and for future agent evaluation /
repair loops: it tells humans and agents which behavior exists, which code owns
each flow node, which tests cover it, which benchmark product it targets, and
its current review state.

## Required Files

- `project-os/verification/README.md` — project instructions and map semantics.
- `project-os/verification/feature-index.json` — registry with `version: 1` and a
  `features` array.
- `project-os/verification/features/<id>.json` — one compact canonical spec per
  feature (zero orphan specs). Recommended human-readable fields rendered in the
  Feature Workbench: `title`, `description`, `capabilities[]`, `entryPoints[]`,
  and optional `flow[].label` (written consistently in English).
- `project-os/verification/reviews/<id>.review.json` *(optional, created on first
  review)* — living review state (`agentReview`, `humanReview`, append-only
  `history`). Separated from the spec so notes and scores evolve without
  polluting deterministic verification config.

## Code-First Development Workflow

1. **Build in code**: User chats with an Agent to implement a feature directly in
   code.
2. **Register in Feature Map**: In the same change, register the feature in
   `feature-index.json` and create `features/<id>.json` with honest `status`
   (`mapped` while backed by unit/integration contracts; `covered` only when an
   executable E2E verification suite is registered and passing).
3. **Link Benchmark *(recommended)***: When a feature mirrors an existing public
   product/website, attach a `benchmark` block in `features/<id>.json`:
   - `name`, `url` (http/https), `autoReview` (`true` enables **Agent Auto-Review
     without human pre-approval**; human intervenes only by exception),
   - `capturedAt` + `maxAgeDays` (default `90` — auto-flags stale captures),
   - `captures[]` (local reference screenshots under `project-os/verification/`),
   - `parityCriteria[]` (objective criteria to compare against),
   - `intentionalDeltas[]` (each **must** carry a non-empty `reason`; >50%
     divergence triggers a warning).
4. **Agent Auto-Review & 100-Point Rubric**:
   - **3 Hard Gates (must all pass before `agentReview.status = "passed"`)**:
     - **H1 Deterministic Pass**: declared test suite passes with zero skips/flakiness.
     - **H2 Security & Invariants**: ownership, auth, input validation, and data boundaries hold.
     - **H3 Source Integrity**: evidence matches current source fingerprint; repairs stay within `repairPaths`.
   - **5 Scoring Pillars (100 points total)**:
     - Functional Correctness (`35`)
     - Security & Invariants (`20`)
     - UX & Benchmark Parity (`20`)
     - Reliability & Recovery (`15`)
     - AI / Live Quality (`10`)
5. **Human Review by Exception (Feature Workbench)**:
   - Open the **Feature Workbench** in SoftwareFactory Dashboard via clean routes
     `/projects/<project>/feature-map` (or
     `/projects/<project>/feature-map/<feature-id>`) on `http://localhost:3456`
     or your configured custom domain (never commit the actual domain name into
     git-tracked docs; configure via `SF_DASHBOARD_ORIGIN` / reverse proxy) to
     inspect the visual Flow DAG, Benchmark parity, Agent score breakdown, and
     add targeted notes on a specific `feature`, `node`, or `scenario`.
   - Every status change, note, or override of an Agent review is appended to
     `review.history` as a learning signal.
   - Use **Copy Agent Review / Fix Prompt** in the Workbench to trigger a bounded
     Agent fix loop strictly within `repairPaths`.

## Enforced Invariants

Validated by `scripts/validate-feature-map.py` (factory-wide) and project-level
schema validators (reference implementation:
`projects/learning/language-extension/app/e2e/verification/feature-schema.mjs`):

1. **Zero orphan specs or review files**: every `features/*.json` and
   `reviews/*.review.json` must correspond to a registered ID in
   `feature-index.json`.
2. **Bounded `repairPaths`**: never allow workspace roots (`app/`, `project-os/`,
   `app/apps/<app>/src/app/api/`, `app/packages/<pkg>/src/`) or protected files
   (`*.test.*`, `*.spec.*`, `project-os/verification/**`,
   `app/e2e/verification/**`).
3. **Complete flow graph coverage**: unique node IDs, valid `next` edges, and
   100% of flow nodes referenced by at least one scenario.
4. **Benchmark integrity**: valid HTTP(S) URLs, existing capture files, and
   non-empty `reason` on every `intentionalDelta`.
5. **Hard-gate review integrity**: `agentReview.status: "passed"` is rejected
   unless `H1`, `H2`, and `H3` are all `true`; node/scenario note targets must
   exist in the feature spec.

## Verification Commands

- Project gate: `sf check <project>` (or `python3 scripts/validate-feature-map.py <project_dir>`)
- Factory audit: `sf scan`
- Reference project full check: `pnpm verify:feature --check-all` (inside `language-extension/app`)
