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

# 4. Link shared chrome profile (if needed)
# sf chrome use <profile-name>

# 5. Start development server
# npm run dev / python main.py
```

## Environment Variables

| Variable | Purpose | Source |
|----------|---------|--------|
| [VAR_NAME] | [What it does] | [Where to get it] |

## Shared Resources

```bash
# Link chrome profile
sf chrome use automation

# Check available shared libs
ls ../../shared/libs/

# Check available skills
ls ../../shared/agent-config/skills/
```

## Development

[Development workflow specifics]

## Troubleshooting

[Common issues and solutions — also check knowledge-base/lessons-learned/]
