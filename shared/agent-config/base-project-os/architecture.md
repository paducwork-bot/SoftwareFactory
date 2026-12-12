# Architecture — Template

> Replace this template with your project's actual architecture.

## System Architecture

```mermaid
flowchart LR
    Client["Client / Surface"] --> API["API / Control Plane"]
    API --> DB["Database / Storage"]
```

> Use inline `mermaid` blocks for system topology here (and in `specs/active/*.md`
> only for complex multi-stage pipelines, scoring models, or state machines).
> Keep folder trees in plain `txt`, skip diagrams for simple CRUD flows, and
> never place diagrams in always-read bootstrap files (`AGENTS.md`, `current-state.md`).

## Tech Stack

- Runtime: [e.g., Node.js, Python, Cloudflare Workers]
- Language: [e.g., TypeScript, Python]
- Framework: [e.g., Next.js, Hono, FastAPI]
- Database: [e.g., PostgreSQL, D1, SQLite]
- Package Manager: [e.g., pnpm, npm, pip]

## Folder Structure

```txt
root
├── app/              # Application code
├── project-os/       # Project documentation (inherits factory base)
├── tests/            # Test files
└── scripts/          # Automation scripts
```

## Module Boundaries

[Define what each module owns and should not own]

## Database Overview

[Tables, relationships, migrations]

## API Overview

[Endpoints, auth, contracts]

## Integration Map

[External services, APIs, dependencies]

## Architecture Rules

- [Project-specific architecture rules go here]
