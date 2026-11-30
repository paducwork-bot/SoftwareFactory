#!/usr/bin/env bash
# ============================================================
# New Project Creator
# ============================================================
# Creates a new project with factory standards.
# Usage: ./new-project.sh <name> [--template <tpl>] [--category <cat>]
# ============================================================

SF_ROOT="${SF_ROOT:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)}"
source "$SF_ROOT/scripts/factory-cli.sh" 2>/dev/null

sf new "$@"
