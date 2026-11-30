# Projects Workspace

This directory hosts individual project repositories organized by canonical category:

```text
projects/
├── ai/           # AI/ML experiments and agent systems
├── automation/   # Bots, scrapers, and browser automation
├── learning/     # Study, prototypes, and R&D projects
├── products/     # Shipped production applications
└── tools/        # Internal tools and developer utilities
```

## Policy

- Actual project contents inside `projects/<category>/<name>` are **excluded via `.gitignore`** so each project maintains its own independent Git history and privacy boundary.
- Create a new compliant project using:
  ```bash
  sf new <project-name> --category <category> --template <template>
  ```
- Register the project in your local `factory.yaml` (copied from `factory.example.yaml`).
