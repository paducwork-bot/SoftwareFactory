# 🏭 SoftwareFactory

A structured **Personal & AI-Agent Engineering Operating System** for managing multiple software projects, reusable standards, shared templates, quality gates, a local Resource Intelligence engine, and a zero-dependency web dashboard.

> **Repository Scope:** This public repository contains **only the SoftwareFactory framework & structure** (CLI, dashboard, standards, base `project-os` template, knowledge base, and directory layout). Actual project repositories under `projects/`, releases, archives, backups, credentials, and browser profiles are intentionally excluded via `.gitignore`.

---

## Key Capabilities

- **Canonical Multi-Project Layout** — Organize all projects under `projects/<category>/<name>` (`ai`, `automation`, `learning`, `products`, `tools`) with lifecycle status (`active`, `paused`, `archived`, `sandbox`) tracked centrally in `factory.yaml`.
- **`sf` Factory CLI** ([scripts/factory-cli.sh](scripts/factory-cli.sh)) — Create compliant projects (`sf new`), switch workspaces (`sf cd`), manage lifecycles (`sf activate`, `sf pause`, `sf archive`), run structural lint & quality gates (`sf lint`, `sf check`, `sf health`), and search the knowledge base (`sf learn`, `sf pattern`).
- **Zero-Dependency Web Dashboard** ([dashboard/server.py](dashboard/server.py) + [dashboard/index.html](dashboard/index.html)) — Built purely on Python's standard library (`ThreadingHTTPServer`), featuring project registry overview, health checks, storage guard telemetry, and an interactive **Resource Intelligence** matrix with head-to-head comparisons.
- **Base `project-os` System** ([shared/agent-config/base-project-os/](shared/agent-config/base-project-os/)) — Standardized agent-readable project memory (`context.md`, `architecture.md`, `current-state.md`, `engineering.md`, `safety.md`, `setup.md`, and structured `verification/feature-index.json`).
- **Quality Gates (G0–G4)** ([standards/quality-gates.md](standards/quality-gates.md)) — Progressive verification from project initialization (`G0`) through development (`G1`), code review (`G2`), deploy readiness (`G3`), and post-deploy operations (`G4`).
- **Resource Intelligence** ([shared/resource-registry/README.md](shared/resource-registry/README.md)) — Automatically discovers high-leverage non-library resources (AI agent skills, frameworks, tools, cloud services, reference repos), enriches metrics via GitHub/npm/PyPI APIs, and supports bounded source-only evaluation trials.
- **Knowledge Base** ([knowledge-base/index.md](knowledge-base/index.md)) — Reusable engineering patterns, postmortems, lessons learned, and tech radar.

---

## Directory Structure

```text
SoftwareFactory/
├── AGENTS.md                         # AI agent & storage guardrail rules (GEMINI.md symlink)
├── factory.example.yaml              # Factory manifest template (copy -> factory.yaml)
├── projects/                         # Canonical project workspace (contents gitignored)
│   ├── ai/
│   ├── automation/
│   ├── learning/
│   ├── products/
│   └── tools/
├── dashboard/                        # Zero-dependency local Web Dashboard (port 3456)
│   ├── index.html
│   ├── server.py
│   ├── adapters/                     # AI CLI output parsers & direct HTTP provider engine
│   ├── connectors/                   # MCP stdio/HTTP/Telegram probe runners
│   ├── control_plane/                # Persistent control plane, governance, sandbox & orchestration
│   ├── mcp_servers/                  # Built-in MCP servers (e.g. Telegram MTProto)
│   ├── routes/                       # Modular HTTP/SSE route handlers (chat, control plane, projects)
│   ├── static/                       # Frontend ES modules & stylesheets
│   ├── data/                         # Auto-generated runtime JSONs (gitignored)
│   └── scripts/
├── scripts/                          # Factory CLI, scanners, validators, & trial runners
│   ├── factory-cli.sh                # `sf` shell command (Bash & Zsh compatible)
│   ├── factory_health.py             # Unified health, G0–G4 gates, manifest & scaffolder engine
│   ├── new-project.sh                # Project scaffolder wrapper
│   ├── scan-factory.sh               # Registry & health JSON generator (delegates to factory_health.py)
│   ├── scan-resources.py             # Read-only resource auto-discovery
│   ├── enrich-registry.py            # Concurrent GitHub/npm/PyPI metric enrichment
│   ├── prepare-agent-skill-trial.py  # Bounded, source-only agent skill evaluator
│   ├── validate-feature-map.py       # project-os feature map validator
│   ├── web_qa_flow.py                # URL-only Black-Box Chrome Auto Login/Signup/Explore CLI (`sf webqa`)
│   ├── cleanup.sh                    # Artifact & node_modules audit
│   ├── backup-to-google-drive.sh     # Encrypted off-host backup replication (rclone)
│   ├── test_agent_skill_trial.py     # Unit tests for agent skill trial runner
│   └── test_factory_health.py        # Unit tests for unified health & quality gate engine
├── shared/
│   ├── agent-config/
│   │   ├── base-project-os/          # Canonical project-os starter template
│   │   ├── prompts/
│   │   └── skills/
│   ├── chrome-profiles/              # Local shared browser profiles (contents gitignored)
│   ├── credentials/                  # Local secrets vault (contents gitignored)
│   ├── libs/                         # Shared internal libraries
│   ├── resource-registry/            # Resource Intelligence schema, pilot config & docs
│   └── templates/                    # Project starter templates
├── standards/                        # Factory-wide engineering & operations standards
├── knowledge-base/                   # Lessons learned, patterns, postmortems, tech radar
├── assessments/                      # Project assessment reports (contents gitignored)
├── releases/                         # Release snapshots (contents gitignored)
├── archive/                          # Archived projects by quarter (contents gitignored)
└── sandbox/                          # Short-lived experiments (TTL 30 days, gitignored)
```

---

## Quick Start

### 1. Clone & Initialize Local Config

```bash
git clone https://github.com/paducwork-bot/SoftwareFactory.git
cd SoftwareFactory

# Create your local manifest & resource registry from templates
cp factory.example.yaml factory.yaml
cp shared/resource-registry/registry.example.json shared/resource-registry/registry.json
```

### 2. Enable the `sf` CLI (Bash or Zsh)

```bash
# Load in current shell (auto-detects SF_ROOT)
source ./scripts/factory-cli.sh

# Optional: persist in ~/.zshrc or ~/.bashrc
echo 'source "/path/to/SoftwareFactory/scripts/factory-cli.sh"' >> ~/.zshrc
```

Verify the CLI:

```bash
sf help
sf tree
sf health
```

### 3. Create Your First Project

```bash
sf templates
sf new my-app --category products --template web-app
sf check my-app --gate G0
```

This scaffolds `projects/products/my-app` with `project-os/` (including `verification/feature-index.json`), `README.md`, and `.gitignore`, and automatically registers it in your local `factory.yaml`.

### 4. Launch the Web Dashboard

```bash
python3 dashboard/server.py
```

Open [http://localhost:3456](http://localhost:3456) to inspect projects, run quality/health checks, monitor storage, and manage the Resource Registry.

---

## Essential `sf` Commands

| Command | Description |
|---|---|
| `sf templates [--json]` | List all 7 starter templates (Phase 1 & Phase 2) |
| `sf new <name> [-c <cat>] [-t <tpl>]` | Scaffold a new project with `project-os` & standards |
| `sf list [--active\|--paused\|--archived\|--all]` | List projects filtered by lifecycle status |
| `sf status [<project>]` | Show git, disk, `project-os`, and feature-map status |
| `sf activate <project>` / `sf pause <project>` | Update project status in `factory.yaml` |
| `sf archive <project>` | Move project into `archive/<YYYY-Q#>/` |
| `sf config init` / `sf config sync` | Initialize or diff `project-os/` against base template |
| `sf lint [<project>]` / `sf check [<project>] [--gate G0..G4\|all]` | Run structural/secret lint or full G0–G4 quality gate checks |
| `sf scan [all\|registry\|health]` | Regenerate `dashboard/data/` registry and health reports |
| `sf health [--json]` | Print unified factory-wide & active-project health summary |
| `sf learn [<keyword>]` / `sf pattern <name>` | Search knowledge base or inspect/create a pattern |
| `sf chrome list\|status\|path\|open\|close\|create\|doctor` | Manage centralized Chrome profiles (`shared` + per-project dedicated profiles) |
| `sf webqa discover\|signup\|login\|explore\|run <url>` | Run 100% URL-only Black-Box Chrome auto-register, auto-login (+ Google OAuth / Gmail OTP) & UI QA flow |
| `sf webqa gmail-status\|gmail-setup\|mail-check\|accounts` | Manage Gmail OAuth profile setup, OTP reader & redacted local test-account vault |
| `sf dashboard` | Start `dashboard/server.py` (if needed) & open `http://127.0.0.1:3456` |

---

## Configuration & Environment Variables

All scripts automatically resolve `SF_ROOT` relative to their location and support optional overrides:

| Variable | Default | Purpose |
|---|---|---|
| `SF_ROOT` | Auto-detected repo root | Override SoftwareFactory root path |
| `SF_DASHBOARD_BIND` | `127.0.0.1` | Bind host for `dashboard/server.py` |
| `SF_OWN_GITHUB_OWNERS` | *(empty)* | Comma-separated GitHub users/orgs excluded from 3rd-party reference discovery |
| `SF_STORAGE_VOLUME` | `/Volumes/WD_BLACK` | Optional external SSD volume for Storage Guard telemetry |
| `SF_STORAGE_GUARD_SCRIPT` | `/Volumes/WD_BLACK/System/Scripts/audit_storage_guard.sh` | Custom host storage audit script for `sf storage` |
| `SF_BACKUP_DIR` | *(required for backup)* | Local directory containing encrypted `*.dump.enc` dumps |
| `SF_RCLONE_REMOTE` | *(required for backup)* | Destination `rclone` remote for `scripts/backup-to-google-drive.sh` |
| `GITHUB_TOKEN` | *(falls back to `gh auth token`)* | Higher rate limit for `scripts/enrich-registry.py` |

---

## Verification & Tests

Run syntax checks and unit tests before opening a PR:

```bash
python3 -m py_compile dashboard/server.py scripts/*.py
bash -n scripts/*.sh
python3 -m unittest discover -s scripts -p 'test_*.py' -v
```

---

## Security & Privacy Boundaries

By design, `.gitignore` blocks all non-structural, sensitive, and runtime paths:
- `projects/*` (keeps only the 5 empty category directories)
- `shared/chrome-profiles/*` and `shared/credentials/*`
- `factory.yaml`, `dashboard/data/*`, `shared/resource-registry/registry.json`, `shared/resource-registry/evaluations/*`
- `releases/*`, `archive/*`, `assessments/*`, `sandbox/*`, `Backups/`, `public/`
- `.env`, `.env.*`, `.dev.vars`, `*.pem`, `*.key`, `credentials.json`, `rclone.conf`

See [shared/agent-config/base-project-os/safety.md](shared/agent-config/base-project-os/safety.md) and [standards/storage-and-resources.md](standards/storage-and-resources.md) for detailed operational guardrails.

---

## License

MIT License — see [LICENSE](LICENSE).
