# Setup — Template

> Replace this template with your project's actual setup instructions.

## Prerequisites

- [ ] External storage guard loaded (if applicable on host — verify with `sf storage`)
- [ ] Node.js / Python / other runtime
- [ ] Package manager (`pnpm` preferred; `npm` / `pip` / `bun`)
- [ ] Chrome (if using chrome profiles)
- [ ] Factory CLI: `source "$SF_ROOT/scripts/factory-cli.sh"`

## Quick Start

```bash
# 1. Enter project directory
cd "$SF_ROOT/projects/<category>/<project-name>"

# 2. Install dependencies
# npm install / pnpm install / pip install -r requirements.txt

# 3. Set up environment
# cp .env.example .env

# 4. Chrome profile (if needed — NEVER store inside project repo)
#    Use unified default profile (shared, port 9222):         sf chrome open
#    Or create dedicated profile:                             sf chrome create <project-name> --project projects/<cat>/<project-name>

# 5. Start development server
# npm run dev / python main.py
```

## Environment Variables

| Variable | Purpose | Source |
|----------|---------|--------|
| [VAR_NAME] | [What it does] | [Where to get it] |

## Shared Resources

```bash
# Use centralized unified Chrome profile (default: shared, port 9222) or create a dedicated one
sf chrome list
sf chrome path
# If this project needs isolated sessions/cron/extensions:
# sf chrome create <project-name> --project projects/<category>/<project-name>

# Check available shared libs (incl. shared/libs/chrome-manager/chrome_session.py)
ls ../../shared/libs/

# Check available skills
ls ../../shared/agent-config/skills/
```

## Development

[Development workflow specifics]

## Troubleshooting

[Common issues and solutions — also check knowledge-base/lessons-learned/]
