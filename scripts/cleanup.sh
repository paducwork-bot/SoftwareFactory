#!/usr/bin/env bash
# ============================================================
# Cleanup Script — Remove unnecessary artifacts
# ============================================================

SF_ROOT="${SF_ROOT:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)}"

RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[0;33m'
CYAN='\033[0;36m'
BOLD='\033[1m'
RESET='\033[0m'

echo -e "${BOLD}${CYAN}🧹 Factory Cleanup${RESET}\n"

# Build exclusion patterns for active projects from factory.yaml
active_paths=()
if [[ -f "$SF_ROOT/factory.yaml" ]]; then
    while IFS= read -r rel_path; do
        rel_path="${rel_path%/}"
        [[ -n "$rel_path" ]] && active_paths+=(-not -path "*/${rel_path}/*")
    done < <(python3 - "$SF_ROOT/factory.yaml" <<'PY'
import re, sys
fy = sys.argv[1]
in_projects, cur_status, cur_path = False, None, None
def flush():
    if cur_status == "active" and cur_path:
        print(cur_path)
for line in open(fy, errors="ignore"):
    if line.startswith("projects:"):
        in_projects = True; continue
    if in_projects and line.strip() and not line.startswith(" ") and not line.startswith("#"):
        break
    if not in_projects:
        continue
    if re.match(r"^  [a-zA-Z0-9_-]+:\s*$", line):
        flush(); cur_status, cur_path = None, None; continue
    ms = re.match(r"^\s+status:\s*(.+)", line)
    if ms: cur_status = ms.group(1).strip().strip("\"'")
    mp = re.match(r"^\s+path:\s*(.+)", line)
    if mp: cur_path = mp.group(1).strip().strip("\"'")
flush()
PY
)
fi

# Helper to batch `du -sh` across matched directories in one fork
_print_du_list() {
    local dirs=("$@")
    [[ ${#dirs[@]} -eq 0 ]] && return 0
    du -sh -- "${dirs[@]}" 2>/dev/null | while IFS=$'\t' read -r size path; do
        echo -e "  ${YELLOW}${size}${RESET}\t${path}"
    done
}

# 1. Find duplicate node_modules (prune active node_modules BEFORE descending!)
echo -e "${BOLD}node_modules directories:${RESET}"
nm_dirs=()
while IFS= read -r d; do
    [[ -n "$d" ]] && nm_dirs+=("$d")
done < <(find "$SF_ROOT/projects" "$SF_ROOT/archive" "$SF_ROOT/sandbox" -maxdepth 5 \
    \( -name ".git" -o -name "data" -o -name "releases" -o -name ".venv*" -o -name "venv" -o -name ".pnpm-store" \) -prune -o \
    -type d -name "node_modules" -prune "${active_paths[@]}" -print 2>/dev/null)
_print_du_list "${nm_dirs[@]}"

echo ""

# 2. Find Python .venv / .venv-* directories (pruned walk)
echo -e "${BOLD}Python .venv directories:${RESET}"
venv_dirs=()
while IFS= read -r d; do
    [[ -n "$d" ]] && venv_dirs+=("$d")
done < <(find "$SF_ROOT/projects" "$SF_ROOT/archive" "$SF_ROOT/sandbox" -maxdepth 5 \
    \( -name ".git" -o -name "node_modules" -o -name "data" -o -name "releases" -o -name "chrome-profiles" \) -prune -o \
    -type d \( -name ".venv" -o -name ".venv-*" \) -prune -print 2>/dev/null)
_print_du_list "${venv_dirs[@]}"

echo ""

# 3. Find .next build directories (not in active)
echo -e "${BOLD}.next build directories:${RESET}"
next_dirs=()
while IFS= read -r d; do
    [[ -n "$d" ]] && next_dirs+=("$d")
done < <(find "$SF_ROOT/archive" "$SF_ROOT/sandbox" -maxdepth 5 \
    \( -name ".git" -o -name "node_modules" -o -name ".venv*" \) -prune -o \
    -type d -name ".next" -prune -print 2>/dev/null)
_print_du_list "${next_dirs[@]}"

echo ""

# 4. Sandbox TTL warnings
echo -e "${BOLD}Sandbox items older than 30 days:${RESET}"
find "$SF_ROOT/sandbox" -mindepth 1 -maxdepth 1 -type d -mtime +30 2>/dev/null | while IFS= read -r d; do
    echo -e "  ${RED}⚠ $(basename "$d")${RESET}"
done

echo ""

# 5. .DS_Store cleanup (pruned & depth-bounded: avoids walking 145GB node_modules/releases/chrome-profiles/data!)
ds_count=$(find "$SF_ROOT" -maxdepth 5 \
    \( -name ".git" -o -name "node_modules" -o -name ".venv*" -o -name "venv" -o -name "chrome-profiles" -o -name "releases" -o -name "data" -o -name ".pnpm-store" \) -prune -o \
    -name ".DS_Store" -print 2>/dev/null | wc -l | tr -d ' ')
echo -e "${BOLD}.DS_Store files:${RESET} $ds_count found"

echo ""
echo -e "${YELLOW}To clean node_modules from archived/paused projects:${RESET}"
echo "  sf cleanup --node-modules"
echo ""
echo -e "${YELLOW}To remove .DS_Store files:${RESET}"
echo "  find $SF_ROOT -name '.DS_Store' -delete"
