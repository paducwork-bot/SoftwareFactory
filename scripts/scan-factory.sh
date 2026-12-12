#!/usr/bin/env bash
# ============================================================
# Factory Health Check & Scan Script
# ============================================================
# Delegates to the unified engine: scripts/factory_health.py
# Generates dashboard/data/projects-registry.json and
# dashboard/data/health-report.json with valid JSON and
# identical checks to `sf health` and `dashboard/server.py`.
# ============================================================

set -euo pipefail

SF_ROOT="${SF_ROOT:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)}"
export SF_ROOT

CYAN='\033[0;36m'
GREEN='\033[0;32m'
BOLD='\033[1m'
RESET='\033[0m'

MODE="${1:-all}"
case "$MODE" in
    registry|health|all) ;;
    *)
        echo "Usage: $0 [all|registry|health]" >&2
        exit 1
        ;;
esac

echo -e "${CYAN}Scanning factory (${MODE})...${RESET}"
python3 "$SF_ROOT/scripts/factory_health.py" scan "$MODE"
echo ""
echo -e "${GREEN}${BOLD}✅ Scan complete.${RESET}"
