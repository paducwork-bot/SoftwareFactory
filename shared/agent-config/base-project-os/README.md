# Project OS — Base Template

> This is the **factory-standard** project-os template. All new projects inherit
> from this base. Project-specific overrides go in the project's own
> `project-os/` directory.

## Document Map

| File | Purpose | Read Budget |
|------|---------|-------------|
| `context.md` | Product scope, goals, personas, glossary | First |
| `architecture.md` | System design, tech stack, boundaries, data flow | On architecture questions |
| `engineering.md` | Coding standards, testing, CI, anti-patterns | Before writing code |
| `safety.md` | Security, secrets, destructive ops, privacy | Before deploy or sensitive changes |
| `setup.md` | Environment setup, dependencies, dev servers | On first setup |
| `current-state.md` | What's done, what's in progress, what's next | Start of each session |
| `verification/` | Feature registry, flow map and verification coverage | Before agent-loop work |
| `decisions/` | Architecture Decision Records | On design questions |
| `specs/` | Feature specifications | Before implementing features |

## Factory Integration

This project is part of the SoftwareFactory. Shared resources:

- **Chrome profiles**: `../../shared/chrome-profiles/`
- **Agent skills**: `../../shared/agent-config/skills/`
- **Prompt templates**: `../../shared/agent-config/prompts/`
- **Shared libs**: `../../shared/libs/`
- **Knowledge base**: `../../knowledge-base/`

## Agent Orientation

1. Read `current-state.md` for where things stand.
2. Read `context.md` for what this project does.
3. Read the relevant doc for your task (architecture, engineering, safety, setup).
4. Check `../../knowledge-base/` for relevant patterns and lessons.
5. Check `../../shared/agent-config/skills/` for reusable agent skills.
6. Read `verification/feature-index.json` before changing a feature; load only
   the selected feature spec and context card.
