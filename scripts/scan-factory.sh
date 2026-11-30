#!/usr/bin/env bash
# ============================================================
# Factory Health Check & Scan Script
# ============================================================
# Runs automated quality checks across the entire factory.
# All projects live in projects/<category>/<name> and archive/<quarter>/<name>.
# Active/paused status is read from factory.yaml (no active/ symlink dir).
# Called by: sf health, sf scan, sf check
# ============================================================

SF_ROOT="${SF_ROOT:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)}"
DASHBOARD_DATA="$SF_ROOT/dashboard/data"

RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[0;33m'
BLUE='\033[0;34m'
CYAN='\033[0;36m'
BOLD='\033[1m'
RESET='\033[0m'

# Helper: read project status from factory.yaml
get_yaml_status() {
    python3 - "$SF_ROOT/factory.yaml" "$1" <<'PY'
import re, sys
fy, target = sys.argv[1], sys.argv[2]
in_projects, cur = False, None
for line in open(fy, errors="ignore"):
    if line.startswith("projects:"):
        in_projects = True; continue
    if in_projects and line.strip() and not line.startswith(" ") and not line.startswith("#"):
        break
    if not in_projects:
        continue
    m = re.match(r"^  ([a-zA-Z0-9_-]+):\s*$", line)
    if m:
        cur = m.group(1); continue
    if cur == target:
        ms = re.match(r"^\s+status:\s*(.+)", line)
        if ms:
            print(ms.group(1).strip().strip('"\''))
            sys.exit(0)
print("paused")
PY
}

# ── Generate Projects Registry ─────────────────────────────
generate_registry() {
    echo -e "${CYAN}Generating projects registry...${RESET}"
    local registry="$DASHBOARD_DATA/projects-registry.json"

    cat > "$registry" << HEADER
{
  "generated_at": "$(date -u +"%Y-%m-%dT%H:%M:%SZ")",
  "factory_root": "$SF_ROOT",
  "projects": [
HEADER

    local first=true
    local total=0 active=0 paused=0 archived=0

    # Scan projects/<category>/<name>
    for cat_dir in "$SF_ROOT/projects"/*/; do
        [[ -d "$cat_dir" ]] || continue
        local category=$(basename "$cat_dir")
        for d in "$cat_dir"*/; do
            [[ -d "$d" ]] || continue
            local name=$(basename "$d")
            local real_path="${d%/}"
            local status=$(get_yaml_status "$name")
            local size=$(du -sh "$real_path" 2>/dev/null | cut -f1 | tr -d ' ')
            local has_pos=$([[ -d "$real_path/project-os" ]] && echo true || echo false)
            local has_feature_map=$([[ -f "$real_path/project-os/verification/feature-index.json" && -f "$real_path/project-os/verification/README.md" ]] && echo true || echo false)
            local has_git=$([[ -d "$real_path/.git" || -d "$real_path/app/.git" ]] && echo true || echo false)
            local has_tests=$(find "$real_path" -maxdepth 3 -not -path '*/node_modules/*' \( -name "*.test.*" -o -name "test_*" \) 2>/dev/null | head -1 | grep -q . && echo true || echo false)
            local last_mod=$(stat -f "%Sm" -t "%Y-%m-%dT%H:%M:%S" "$real_path" 2>/dev/null)

            [[ "$first" == "true" ]] && first=false || echo ',' >> "$registry"
            cat >> "$registry" << EOF
    {
      "name": "$name",
      "status": "$status",
      "category": "$category",
      "path": "$real_path",
      "size": "$size",
      "has_project_os": $has_pos,
      "has_feature_map": $has_feature_map,
      "has_git": $has_git,
      "has_tests": $has_tests,
      "last_modified": "$last_mod"
    }
EOF
            ((total++))
            if [[ "$status" == "active" ]]; then ((active++)); else ((paused++)); fi
        done
    done

    # Scan archive/<quarter>/<name>
    for q_dir in "$SF_ROOT/archive"/*/; do
        [[ -d "$q_dir" ]] || continue
        local quarter=$(basename "$q_dir")
        for d in "$q_dir"*/; do
            [[ -d "$d" ]] || continue
            local name=$(basename "$d")
            local real_path="${d%/}"
            local size=$(du -sh "$real_path" 2>/dev/null | cut -f1 | tr -d ' ')
            local has_pos=$([[ -d "$real_path/project-os" ]] && echo true || echo false)
            local has_feature_map=$([[ -f "$real_path/project-os/verification/feature-index.json" && -f "$real_path/project-os/verification/README.md" ]] && echo true || echo false)
            local last_mod=$(stat -f "%Sm" -t "%Y-%m-%dT%H:%M:%S" "$real_path" 2>/dev/null)

            [[ "$first" == "true" ]] && first=false || echo ',' >> "$registry"
            cat >> "$registry" << EOF
    {
      "name": "$name",
      "status": "archived",
      "category": "archive",
      "quarter": "$quarter",
      "path": "$real_path",
      "size": "$size",
      "has_project_os": $has_pos,
      "has_feature_map": $has_feature_map,
      "last_modified": "$last_mod"
    }
EOF
            ((total++)); ((archived++))
        done
    done

    cat >> "$registry" << EOF
  ],
  "summary": {
    "total": $total,
    "active": $active,
    "paused": $paused,
    "archived": $archived
  }
}
EOF
    echo -e "${GREEN}  ✓ Registry: $total projects ($active active, $paused paused, $archived archived)${RESET}"
}

# ── Generate Health Report ─────────────────────────────────
generate_health_report() {
    echo -e "${CYAN}Running health checks...${RESET}"
    local report="$DASHBOARD_DATA/health-report.json"

    local total_disk=$(du -sh "$SF_ROOT" 2>/dev/null | cut -f1 | tr -d ' ')
    local projects_disk=$(du -sh "$SF_ROOT/projects" 2>/dev/null | cut -f1 | tr -d ' ')
    local shared_disk=$(du -sh "$SF_ROOT/shared" 2>/dev/null | cut -f1 | tr -d ' ')

    # Count node_modules across projects & archive
    local nm_count=$(find "$SF_ROOT/projects" "$SF_ROOT/archive" -maxdepth 5 -name "node_modules" -type d 2>/dev/null | wc -l | tr -d ' ')

    # Count .env files across projects (excluding node_modules/.venv/.git)
    local env_count=$(find "$SF_ROOT/projects" -maxdepth 5 -name ".env" -not -path "*/node_modules/*" -not -path "*/.venv/*" 2>/dev/null | wc -l | tr -d ' ')

    # Count active projects without project-os
    local no_pos=0
    local no_feature_map=0
    for cat_dir in "$SF_ROOT/projects"/*/; do
        [[ -d "$cat_dir" ]] || continue
        for d in "$cat_dir"*/; do
            [[ -d "$d" ]] || continue
            local name=$(basename "$d")
            if [[ "$(get_yaml_status "$name")" == "active" ]]; then
                [[ ! -d "$d/project-os" ]] && ((no_pos++))
                [[ ! -f "$d/project-os/verification/feature-index.json" || ! -f "$d/project-os/verification/README.md" ]] && ((no_feature_map++))
            fi
        done
    done

    # Chrome profiles
    local profiles=$(find "$SF_ROOT/shared/chrome-profiles" -maxdepth 1 -type d 2>/dev/null | tail -n +2 | wc -l | tr -d ' ')

    # Knowledge base
    local lessons=$(find "$SF_ROOT/knowledge-base/lessons-learned" -name "*.md" 2>/dev/null | wc -l | tr -d ' ')
    local patterns=$(find "$SF_ROOT/knowledge-base/patterns" -name "*.md" 2>/dev/null | wc -l | tr -d ' ')

    # Sandbox TTL
    local sandbox_old=$(find "$SF_ROOT/sandbox" -mindepth 1 -maxdepth 1 -type d -mtime +30 2>/dev/null | wc -l | tr -d ' ')

    local offhost_backup=false
    local backup_state="${SF_BACKUP_STATE:-}"
    if [[ -z "$backup_state" ]]; then
        backup_state="$(find "$SF_ROOT/Backups" -maxdepth 3 -name 'last-success.json' 2>/dev/null | sort | head -n1)"
    fi
    if [[ -n "$backup_state" && -f "$backup_state" ]] && grep -q '"offhostReplicated"[[:space:]]*:[[:space:]]*true' "$backup_state"; then
        offhost_backup=true
    fi

    cat > "$report" << EOF
{
  "generated_at": "$(date -u +"%Y-%m-%dT%H:%M:%SZ")",
  "disk": {
    "total": "$total_disk",
    "projects": "$projects_disk",
    "shared": "$shared_disk"
  },
  "node_modules": {
    "count": $nm_count,
    "note": "node_modules directories found"
  },
  "env_files": {
    "count": $env_count,
    "note": ".env files (check for committed secrets)"
  },
  "quality": {
    "active_without_project_os": $no_pos,
    "active_without_feature_map": $no_feature_map,
    "chrome_profiles": $profiles,
    "lessons_learned": $lessons,
    "patterns_documented": $patterns,
    "sandbox_expired": $sandbox_old
  },
  "checks": [
    {"name": "factory.yaml exists", "pass": $([ -f "$SF_ROOT/factory.yaml" ] && echo true || echo false)},
    {"name": "shared/chrome-profiles exists", "pass": $([ -d "$SF_ROOT/shared/chrome-profiles" ] && echo true || echo false)},
    {"name": "shared/agent-config exists", "pass": $([ -d "$SF_ROOT/shared/agent-config" ] && echo true || echo false)},
    {"name": "dashboard exists", "pass": $([ -f "$SF_ROOT/dashboard/index.html" ] && echo true || echo false)},
    {"name": "standards complete", "pass": $([ $(ls "$SF_ROOT/standards/"*.md 2>/dev/null | wc -l) -ge 5 ] && echo true || echo false)},
    {"name": "knowledge-base populated", "pass": $([ $lessons -gt 0 ] && echo true || echo false)},
    {"name": "no expired sandbox items", "pass": $([ $sandbox_old -eq 0 ] && echo true || echo false)},
    {"name": "all active projects have project-os", "pass": $([ $no_pos -eq 0 ] && echo true || echo false)},
    {"name": "all active projects have feature map", "pass": $([ $no_feature_map -eq 0 ] && echo true || echo false)},
    {"name": "latest database backup replicated off-host", "pass": $offhost_backup}
  ]
}
EOF

    local check_pass=$(grep '"pass": true' "$report" | wc -l | tr -d ' ')
    local check_total=$(grep '"pass":' "$report" | wc -l | tr -d ' ')
    echo -e "${GREEN}  ✓ Health: $check_pass/$check_total checks passed${RESET}"
    echo -e "  Disk: $total_disk total | node_modules: $nm_count dirs | .env files: $env_count"
    echo -e "  KB: $lessons lessons, $patterns patterns"
}

# ── Main ───────────────────────────────────────────────────
mkdir -p "$DASHBOARD_DATA"

case "${1:-all}" in
    registry)   generate_registry ;;
    health)     generate_health_report ;;
    all)        generate_registry; echo ""; generate_health_report ;;
esac

echo ""
echo -e "${GREEN}${BOLD}✅ Scan complete. Data saved to: $DASHBOARD_DATA/${RESET}"
