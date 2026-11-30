# Feature Map Standard

Every project under `projects/` must keep a feature map inside its own
`project-os/verification/` directory. The map is project-local source of truth
for future agent loops: it tells an agent which behavior exists, which code owns
the flow, which tests cover it, and whether executable verification is ready.

## Required Files

- `project-os/verification/README.md` — project instructions and map semantics.
- `project-os/verification/feature-index.json` — registry with `version: 1` and a
  `features` array.
- `project-os/verification/features/` — one compact JSON spec per feature.

Each feature spec should include an ID, owner, context card, status (`mapped` or
`covered`), flow nodes, scenarios, coverage paths, and bounded repair paths.
Use `mapped` while inventorying a project. Promote to `covered` only when an
executable verification suite is registered and passing. A map must describe
existing coverage honestly; it must not claim that a missing E2E suite exists.

## Lifecycle Rules

Create the scaffold at G0 with `sf new` or `sf config init`. Update the map in
the same change that adds or materially changes a feature. Agents read the index
first, then the selected feature spec and context card. Agent loops may repair a
`covered` feature only within its declared repair paths; `mapped` features are
inventory and planning inputs until their executable suite is added.

Run `sf check <project>` before entering development and `sf scan` to audit all
projects. Missing or invalid feature maps fail the project quality gate.
