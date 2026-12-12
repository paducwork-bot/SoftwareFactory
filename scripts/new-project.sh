#!/usr/bin/env bash
# ============================================================
# New Project Creator
# ============================================================
# Creates a new project with factory standards.
# Usage: ./new-project.sh <name> [--template <tpl>] [--category <cat>]
# ============================================================

set -euo pipefail

SF_ROOT="${SF_ROOT:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)}"
SF_CLI_QUIET=1 source "$SF_ROOT/scripts/factory-cli.sh"

sf new "$@"
