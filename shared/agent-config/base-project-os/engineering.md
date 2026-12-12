# Engineering — Factory Base Standards

> These are factory-wide engineering standards. Project-specific overrides
> and additions go in the project's own `project-os/engineering.md`.

## Coding Standards

### General

- Write clear, readable code. Prefer explicit over clever.
- Use consistent formatting — follow the project's formatter config.
- Keep functions focused. One function, one responsibility.
- Document non-obvious decisions with inline comments.
- Use meaningful variable and function names.

### TypeScript

- Use TypeScript strict mode.
- Use ES module syntax.
- Prefer `const` over `let`. Never use `var`.
- Use type annotations for function signatures and exports.
- Avoid `any` — use `unknown` with type guards when needed.

### Python

- Target Python 3.12+.
- Use type hints for function signatures.
- Use `from __future__ import annotations` for forward references.
- Follow Black/Ruff formatting when configured.
- Keep stdlib imports before third-party imports.

### Documentation

- Keep docs factual and scoped to current behavior.
- Do not include secret values.
- Mark missing details as `Unknown / Not currently defined`.
- Prefer canonical Project OS files over duplicate local summaries.
- Use inline `mermaid` diagrams in `architecture.md` for system topology, and in `specs/active/*.md` only for complex multi-stage pipelines, scoring models, or state machines.
- Do not create standalone diagram folders, do not add diagrams for simple CRUD flows, and never place diagrams in always-read bootstrap files (`AGENTS.md`, `current-state.md`); update or delete diagrams whenever behavior drifts.

## Testing Rules

- Write tests for new functionality.
- Run existing tests before committing.
- Do not make tests depend on live external services.
- Do not include secrets in test files.
- Keep test data minimal and deterministic.

## Anti-Patterns

- Do not change public behavior while claiming to only reorganize files.
- Do not add new features during refactors.
- Do not add dependencies without documenting them.
- Do not move files without updating imports, paths, and docs.
- Do not place secrets in documentation, tests, or committed config.
- Do not mix unrelated changes in a single commit.

## Definition of Done

- Implementation is complete and scoped to the request.
- Tests pass (or failures are documented clearly).
- API/schema/path changes are reflected in project-os docs.
- No real secret values are committed.
- `current-state.md` is updated for major completed work.

## Documentation Update Rules

- Update `context.md` for scope, goals, features, personas, and glossary.
- Update `architecture.md` for system, API, database, or integration changes.
- Update `engineering.md` for coding, testing, and process rules.
- Update `setup.md` for environment, dependency, or deployment changes.
- Update `safety.md` for security, secret, or destructive-operation rules.
- Update `current-state.md` after major work is completed.
- Prefer editing canonical files instead of creating new one-off docs.

## Factory Resources

Before writing new utilities, check:

1. `../../shared/libs/` — shared libraries
2. `../../shared/agent-config/skills/` — agent skills
3. `../../knowledge-base/patterns/` — proven patterns
4. Other projects in the factory — maybe someone solved this already
