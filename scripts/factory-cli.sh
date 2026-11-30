#!/usr/bin/env bash
# ============================================================
# Software Factory CLI — sf command
# ============================================================
# Source this file to enable the `sf` command:
#   source /path/to/SoftwareFactory/scripts/factory-cli.sh
#
# Or add to ~/.zshrc:
#   source /path/to/SoftwareFactory/scripts/factory-cli.sh
# ============================================================

if [[ -z "${SF_ROOT:-}" ]]; then
    if [[ -n "${BASH_SOURCE[0]:-}" ]]; then
        SF_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
    elif [[ -n "${ZSH_VERSION:-}" ]]; then
        eval '_sf_src="${(%):-%x}"'
        SF_ROOT="$(cd "$(dirname "$_sf_src")/.." && pwd)"
        unset _sf_src
    else
        SF_ROOT="$(pwd)"
    fi
fi
export SF_ROOT
export SF_SHARED="$SF_ROOT/shared"
export SF_PROJECTS="$SF_ROOT/projects"
export SF_RELEASES="$SF_ROOT/releases"
export SF_ARCHIVE="$SF_ROOT/archive"
export SF_SANDBOX="$SF_ROOT/sandbox"
export SF_KB="$SF_ROOT/knowledge-base"
export SF_STANDARDS="$SF_ROOT/standards"
export SF_DASHBOARD="$SF_ROOT/dashboard"

# Colors
_sf_red='\033[0;31m'
_sf_green='\033[0;32m'
_sf_yellow='\033[0;33m'
_sf_blue='\033[0;34m'
_sf_purple='\033[0;35m'
_sf_cyan='\033[0;36m'
_sf_bold='\033[1m'
_sf_reset='\033[0m'

# ── Main Command ───────────────────────────────────────────
sf() {
    local cmd="${1:-help}"
    shift 2>/dev/null

    case "$cmd" in
        # Project Management
        new)              _sf_new "$@" ;;
        list|ls)          _sf_list "$@" ;;
        status|st)        _sf_status "$@" ;;
        activate)         _sf_activate "$@" ;;
        pause|deactivate) _sf_pause "$@" ;;
        archive)          _sf_archive "$@" ;;
        find)             _sf_find "$@" ;;

        # Shared Resources
        chrome)     _sf_chrome "$@" ;;
        config)     _sf_config "$@" ;;

        # Quality & Health
        lint)       _sf_lint "$@" ;;
        check)      _sf_check "$@" ;;
        health)     _sf_health "$@" ;;
        storage)    _sf_storage "$@" ;;
        backup)     _sf_backup "$@" ;;
        scan)       _sf_scan "$@" ;;
        assess)     _sf_assess "$@" ;;

        # Dashboard
        dashboard|dash) _sf_dashboard "$@" ;;
        metrics)    _sf_metrics "$@" ;;

        # Knowledge
        learn)      _sf_learn "$@" ;;
        pattern)    _sf_pattern "$@" ;;

        # Utilities
        cleanup)    _sf_cleanup "$@" ;;
        tree)       _sf_tree "$@" ;;
        cd)         _sf_cd "$@" ;;

        help|--help|-h) _sf_help ;;
        *)          echo -e "${_sf_red}Unknown command: $cmd${_sf_reset}"; _sf_help ;;
    esac
}

# ── Help ───────────────────────────────────────────────────
_sf_help() {
    echo -e "${_sf_bold}${_sf_cyan}🏭 Software Factory CLI${_sf_reset}"
    echo ""
    echo -e "${_sf_bold}Project Management:${_sf_reset}"
    echo "  sf new <name> [--template <tpl>] [--category <cat>]  Create new project"
    echo "  sf list [--active|--paused|--archived|--all]         List projects"
    echo "  sf status [<project>]                                Show project status"
    echo "  sf activate <project>                                Set project status to active"
    echo "  sf pause <project>                                   Set project status to paused"
    echo "  sf archive <project>                                 Move project to archive/"
    echo "  sf find <keyword>                                    Search across factory"
    echo "  sf cd <project>                                      Change to project dir"
    echo ""
    echo -e "${_sf_bold}Shared Resources:${_sf_reset}"
    echo "  sf chrome list                                       List chrome profiles"
    echo "  sf chrome use <profile>                              Link chrome profile"
    echo "  sf config init                                       Init project-os from base"
    echo "  sf config sync                                       Sync project-os with base"
    echo ""
    echo -e "${_sf_bold}Quality & Health:${_sf_reset}"
    echo "  sf lint [<project>]                                  Lint project structure"
    echo "  sf check [<project>]                                 Quality gate check"
    echo "  sf health                                            Factory health check"
    echo "  sf storage [--detail]                                Audit WD_BLACK storage guard & internal leaks"
    echo "  sf backup                                             Replicate latest encrypted backup off-host"
    echo "  sf scan                                              Full scan, update registry"
    echo "  sf assess <project>                                  Open assessment template"
    echo ""
    echo -e "${_sf_bold}Dashboard:${_sf_reset}"
    echo "  sf dashboard                                         Open dashboard"
    echo "  sf metrics                                           Show metrics summary"
    echo ""
    echo -e "${_sf_bold}Knowledge:${_sf_reset}"
    echo "  sf learn <keyword>                                   Search knowledge base"
    echo "  sf pattern <name>                                    View/create pattern"
    echo ""
    echo -e "${_sf_bold}Utilities:${_sf_reset}"
    echo "  sf cleanup [--node-modules|--sandbox]                Cleanup tasks"
    echo "  sf tree [<depth>]                                    Show factory tree"
}

# ── Project Management ─────────────────────────────────────

_sf_init_feature_map() {
    local project_dir="$1"
    local source="$SF_SHARED/agent-config/base-project-os/verification"
    mkdir -p "$project_dir/project-os/verification/features"
    if [[ ! -f "$project_dir/project-os/verification/README.md" ]]; then
        cp "$source/README.md" "$project_dir/project-os/verification/README.md"
    fi
    if [[ ! -f "$project_dir/project-os/verification/feature-index.json" ]]; then
        cp "$source/feature-index.json" "$project_dir/project-os/verification/feature-index.json"
    fi
}

_sf_new() {
    local name=""
    local template=""
    local category="tools"

    while [[ $# -gt 0 ]]; do
        case "$1" in
            --template|-t) template="$2"; shift 2 ;;
            --category|-c) category="$2"; shift 2 ;;
            *) name="$1"; shift ;;
        esac
    done

    if [[ -z "$name" ]]; then
        echo -e "${_sf_red}Usage: sf new <name> [--template <tpl>] [--category <cat>]${_sf_reset}"
        echo "Templates: $(ls "$SF_SHARED/templates/" 2>/dev/null | tr '\n' ' ')"
        echo "Categories: learning automation ai tools products"
        return 1
    fi

    local project_dir="$SF_PROJECTS/$category/$name"

    if [[ -d "$project_dir" ]]; then
        echo -e "${_sf_red}Project already exists: $project_dir${_sf_reset}"
        return 1
    fi

    echo -e "${_sf_cyan}Creating project: $name (category: $category)${_sf_reset}"

    # Create project directory
    mkdir -p "$project_dir"

    # Copy template if specified
    if [[ -n "$template" && -d "$SF_SHARED/templates/$template" ]]; then
        cp -r "$SF_SHARED/templates/$template/"* "$project_dir/" 2>/dev/null
        echo -e "${_sf_green}  ✓ Template '$template' applied${_sf_reset}"
    fi

    # Init project-os from base
    mkdir -p "$project_dir/project-os/decisions" "$project_dir/project-os/specs/active" "$project_dir/project-os/specs/planned"
    cp "$SF_SHARED/agent-config/base-project-os/"*.md "$project_dir/project-os/" 2>/dev/null
    _sf_init_feature_map "$project_dir"
    echo -e "${_sf_green}  ✓ project-os initialized from base template${_sf_reset}"

    # Create README
    if [[ ! -f "$project_dir/README.md" ]]; then
        cat > "$project_dir/README.md" << EOF
# $name

> [One-liner description]

## Quick Start

\`\`\`bash
# Setup instructions
\`\`\`

## Factory

Part of [SoftwareFactory]($SF_ROOT). Category: \`$category\`.
EOF
        echo -e "${_sf_green}  ✓ README.md created${_sf_reset}"
    fi

    # Create .gitignore
    cat > "$project_dir/.gitignore" << 'EOF'
node_modules/
.env
.env.local
.dev.vars
*.pyc
__pycache__/
.venv/
dist/
build/
.next/
.turbo/
.chrome-profile
EOF
    echo -e "${_sf_green}  ✓ .gitignore created${_sf_reset}"

    echo -e "${_sf_green}${_sf_bold}✅ Project created: $project_dir${_sf_reset}"
    echo -e "${_sf_yellow}Next steps:${_sf_reset}"
    echo "  1. cd $project_dir"
    echo "  2. Edit project-os/context.md"
    echo "  3. Edit project-os/architecture.md"
    echo "  4. sf chrome use <profile>  (if needed)"
    echo "  5. Register in factory.yaml"
}

_sf_yaml_status() {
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

_sf_yaml_update_project() {
    python3 - "$SF_ROOT/factory.yaml" "$1" "$2" "$3" <<'PY'
import re, sys
fy, target, new_status, new_path = sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4]
lines = open(fy, encoding="utf-8").read().splitlines(keepends=True)
in_projects, cur, found = False, None, False
out = []
for line in lines:
    if line.startswith("projects:"):
        in_projects = True
    elif in_projects and line.strip() and not line.startswith(" ") and not line.startswith("#"):
        in_projects = False
    if in_projects:
        m = re.match(r"^  ([a-zA-Z0-9_-]+):\s*$", line)
        if m:
            cur = m.group(1)
            if cur == target:
                found = True
        elif cur == target:
            if new_status and re.match(r"^\s+status:\s*", line):
                line = f"    status: {new_status}\n"
            elif new_path and re.match(r"^\s+path:\s*", line):
                line = f"    path: {new_path}\n"
    out.append(line)
if not found:
    sys.exit(2)
open(fy, "w", encoding="utf-8").writelines(out)
PY
}

_sf_find_project_dir() {
    local project="$1"
    for base in "$SF_PROJECTS"/*/ "$SF_ARCHIVE"/*/; do
        if [[ -d "${base}${project}" ]]; then
            echo "${base}${project}"
            return 0
        fi
    done
    return 1
}

_sf_list() {
    local filter="${1:---all}"
    echo -e "${_sf_bold}${_sf_cyan}🏭 Software Factory — Projects${_sf_reset}\n"

    if [[ "$filter" == "--active" || "$filter" == "--all" ]]; then
        echo -e "${_sf_green}${_sf_bold}Active:${_sf_reset}"
        if [[ -d "$SF_PROJECTS" ]]; then
            for cat_dir in "$SF_PROJECTS"/*/; do
                [[ -d "$cat_dir" ]] || continue
                local cat=$(basename "$cat_dir")
                for d in "$cat_dir"*/; do
                    [[ -d "$d" ]] || continue
                    local name=$(basename "$d")
                    [[ "$(_sf_yaml_status "$name")" == "active" ]] || continue
                    printf "  ${_sf_green}●${_sf_reset} %-25s [%s]\n" "$name" "$cat"
                done
            done
        fi
        echo ""
    fi

    if [[ "$filter" == "--paused" || "$filter" == "--all" ]]; then
        echo -e "${_sf_yellow}${_sf_bold}Paused:${_sf_reset}"
        if [[ -d "$SF_PROJECTS" ]]; then
            for cat_dir in "$SF_PROJECTS"/*/; do
                [[ -d "$cat_dir" ]] || continue
                local cat=$(basename "$cat_dir")
                for d in "$cat_dir"*/; do
                    [[ -d "$d" ]] || continue
                    local name=$(basename "$d")
                    [[ "$(_sf_yaml_status "$name")" == "active" ]] && continue
                    printf "  ${_sf_yellow}○${_sf_reset} %-25s [%s]\n" "$name" "$cat"
                done
            done
        fi
        echo ""
    fi

    if [[ "$filter" == "--archived" || "$filter" == "--all" ]]; then
        echo -e "${_sf_purple}${_sf_bold}Archived:${_sf_reset}"
        if [[ -d "$SF_ARCHIVE" ]]; then
            find "$SF_ARCHIVE" -mindepth 2 -maxdepth 2 -type d | sort | while read d; do
                local name=$(basename "$d")
                local quarter=$(basename "$(dirname "$d")")
                printf "  ${_sf_purple}◌${_sf_reset} %-25s [%s]\n" "$name" "$quarter"
            done
        fi
    fi
}

_sf_status() {
    local project="${1:-$(basename "$(pwd)")}"
    local project_dir=$(_sf_find_project_dir "$project")

    if [[ -z "$project_dir" ]]; then
        echo -e "${_sf_red}Project not found: $project${_sf_reset}"
        return 1
    fi

    local status=$(_sf_yaml_status "$project")
    local cat=$(basename "$(dirname "$project_dir")")

    echo -e "${_sf_bold}${_sf_cyan}📋 $project${_sf_reset}"
    echo -e "   Status: $status | Category: $cat"
    echo -e "   Path: $project_dir"

    # Check project-os
    if [[ -d "$project_dir/project-os" ]]; then
        echo -e "   project-os: ${_sf_green}✓${_sf_reset}"
        if [[ -f "$project_dir/project-os/current-state.md" ]]; then
            local last_update=$(stat -f "%Sm" -t "%Y-%m-%d" "$project_dir/project-os/current-state.md" 2>/dev/null)
            echo -e "   Last update: $last_update"
        fi
    else
        echo -e "   project-os: ${_sf_red}✗ Missing${_sf_reset}"
    fi

    if [[ -f "$project_dir/project-os/verification/feature-index.json" && -f "$project_dir/project-os/verification/README.md" ]]; then
        echo -e "   feature map: ${_sf_green}✓${_sf_reset}"
    else
        echo -e "   feature map: ${_sf_red}✗ Missing${_sf_reset}"
    fi

    # Check chrome profile
    if [[ -L "$project_dir/.chrome-profile" ]]; then
        local profile_target=$(readlink "$project_dir/.chrome-profile")
        echo -e "   Chrome profile: ${_sf_green}✓ → $profile_target${_sf_reset}"
    fi

    # Disk usage
    local size=$(du -sh "$project_dir" 2>/dev/null | cut -f1)
    echo -e "   Disk: $size"

    # Git status
    if [[ -d "$project_dir/.git" ]]; then
        local branch=$(cd "$project_dir" && git branch --show-current 2>/dev/null)
        local changes=$(cd "$project_dir" && git status --porcelain 2>/dev/null | wc -l | tr -d ' ')
        echo -e "   Git: branch=$branch, uncommitted=$changes"
    fi
}

_sf_activate() {
    local project="$1"
    if [[ -z "$project" ]]; then
        echo -e "${_sf_red}Usage: sf activate <project>${_sf_reset}"
        return 1
    fi

    local found=""
    for d in "$SF_PROJECTS"/*/"$project"; do
        [[ -d "$d" ]] && found="$d" && break
    done

    if [[ -z "$found" ]]; then
        echo -e "${_sf_red}Project not found in projects/<category>/: $project${_sf_reset}"
        return 1
    fi

    local rel_path="${found#$SF_ROOT/}"
    if _sf_yaml_update_project "$project" "active" "$rel_path"; then
        echo -e "${_sf_green}✅ Activated: $project (status: active in factory.yaml, path stays $rel_path)${_sf_reset}"
    else
        echo -e "${_sf_yellow}⚠ Project '$project' not yet registered in factory.yaml. Add it under projects: with status: active.${_sf_reset}"
        return 1
    fi
}

_sf_pause() {
    local project="$1"
    if [[ -z "$project" ]]; then
        echo -e "${_sf_red}Usage: sf pause <project>${_sf_reset}"
        return 1
    fi

    if _sf_yaml_update_project "$project" "paused" ""; then
        echo -e "${_sf_yellow}⏸ Paused: $project (status: paused in factory.yaml)${_sf_reset}"
    else
        echo -e "${_sf_red}Project not found in factory.yaml: $project${_sf_reset}"
        return 1
    fi
}

_sf_archive() {
    local project="$1"
    local quarter=$(date +"%Y-Q$(( ($(date +%-m) - 1) / 3 + 1 ))")

    if [[ -z "$project" ]]; then
        echo -e "${_sf_red}Usage: sf archive <project>${_sf_reset}"
        return 1
    fi

    local found=""
    for d in "$SF_PROJECTS"/*/"$project"; do
        [[ -d "$d" ]] && found="$d" && break
    done

    if [[ -z "$found" ]]; then
        echo -e "${_sf_red}Project not found in projects/<category>/: $project${_sf_reset}"
        return 1
    fi

    local dst="$SF_ARCHIVE/$quarter/$project"
    if [[ -e "$dst" ]]; then
        echo -e "${_sf_red}Archive destination already exists: $dst${_sf_reset}"
        return 1
    fi

    mkdir -p "$SF_ARCHIVE/$quarter"
    mv "$found" "$dst"
    _sf_yaml_update_project "$project" "archived" "archive/$quarter/$project" 2>/dev/null || true
    echo -e "${_sf_green}✅ Archived: $project → archive/$quarter/$project${_sf_reset}"
    echo -e "${_sf_yellow}⚠ Remember to:${_sf_reset}"
    echo "  1. sf learn — extract lessons learned"
    echo "  2. sf cleanup --node-modules — remove archived node_modules"
}

_sf_find() {
    local keyword="$1"
    if [[ -z "$keyword" ]]; then
        echo -e "${_sf_red}Usage: sf find <keyword>${_sf_reset}"
        return 1
    fi
    echo -e "${_sf_cyan}Searching factory for: $keyword${_sf_reset}\n"
    grep -rl "$keyword" "$SF_ROOT"/{factory.yaml,shared,knowledge-base,standards} 2>/dev/null | head -20
}

_sf_cd() {
    local project="$1"
    if [[ -z "$project" ]]; then
        cd "$SF_ROOT" || return
        return
    fi

    local target=$(_sf_find_project_dir "$project")
    if [[ -n "$target" && -d "$target" ]]; then
        cd "$target" || return
        echo -e "${_sf_green}→ $(pwd)${_sf_reset}"
        return
    fi

    echo -e "${_sf_red}Project not found: $project${_sf_reset}"
}

# ── Chrome Profiles ────────────────────────────────────────

_sf_chrome() {
    local subcmd="${1:-list}"
    shift 2>/dev/null

    case "$subcmd" in
        list|ls)
            echo -e "${_sf_bold}${_sf_cyan}Chrome Profiles:${_sf_reset}\n"
            for d in "$SF_SHARED/chrome-profiles"/*/; do
                [[ -d "$d" ]] || continue
                local name=$(basename "$d")
                local size=$(du -sh "$d" 2>/dev/null | cut -f1)
                printf "  ${_sf_green}●${_sf_reset} %-20s %s\n" "$name" "($size)"
            done
            ;;
        use)
            local profile="$1"
            if [[ -z "$profile" ]]; then
                echo -e "${_sf_red}Usage: sf chrome use <profile>${_sf_reset}"
                _sf_chrome list
                return 1
            fi
            local profile_path="$SF_SHARED/chrome-profiles/$profile"
            if [[ ! -d "$profile_path" ]]; then
                echo -e "${_sf_red}Profile not found: $profile${_sf_reset}"
                _sf_chrome list
                return 1
            fi
            ln -sfn "$profile_path" "$(pwd)/.chrome-profile"
            echo -e "${_sf_green}✅ Linked: .chrome-profile → $profile_path${_sf_reset}"
            ;;
        *)
            echo -e "${_sf_red}Usage: sf chrome [list|use <profile>]${_sf_reset}"
            ;;
    esac
}

# ── Config ─────────────────────────────────────────────────

_sf_config() {
    local subcmd="${1:-help}"
    shift 2>/dev/null

    case "$subcmd" in
        init)
            if [[ -d "project-os" ]]; then
                echo -e "${_sf_yellow}project-os/ already exists. Use 'sf config sync' to update.${_sf_reset}"
                return 1
            fi
            mkdir -p "project-os/decisions" "project-os/specs/active" "project-os/specs/planned"
            cp "$SF_SHARED/agent-config/base-project-os/"*.md "project-os/"
            _sf_init_feature_map "$(pwd)"
            echo -e "${_sf_green}✅ project-os initialized from base template${_sf_reset}"
            echo -e "${_sf_yellow}Edit context.md and architecture.md for your project.${_sf_reset}"
            ;;
        sync)
            if [[ ! -d "project-os" ]]; then
                echo -e "${_sf_red}No project-os/ found. Run 'sf config init' first.${_sf_reset}"
                return 1
            fi
            _sf_init_feature_map "$(pwd)"
            echo -e "${_sf_cyan}Checking for base template updates...${_sf_reset}"
            diff -rq "$SF_SHARED/agent-config/base-project-os/" "project-os/" 2>/dev/null | grep "Only in $SF_SHARED"
            echo -e "${_sf_yellow}Review diffs above and manually merge changes.${_sf_reset}"
            ;;
        *)
            echo "Usage: sf config [init|sync]"
            ;;
    esac
}

# ── Quality ────────────────────────────────────────────────

_sf_lint() {
    local project_dir="${1:-.}"
    # Accept either a filesystem path or a registered project name.
    if [[ "$project_dir" != /* && ! -d "$project_dir" ]]; then
        local resolved=$(_sf_find_project_dir "$project_dir" 2>/dev/null || true)
        if [[ -n "$resolved" ]]; then
            project_dir="$resolved"
        else
            echo -e "${_sf_red}Project/path not found: $project_dir${_sf_reset}"
            return 1
        fi
    fi
    echo -e "${_sf_bold}${_sf_cyan}🔍 Lint: $project_dir${_sf_reset}\n"
    local pass=0 fail=0

    # Check project-os
    if [[ -d "$project_dir/project-os" ]]; then
        echo -e "  ${_sf_green}✓${_sf_reset} project-os/ exists"; ((pass++))
    else
        echo -e "  ${_sf_red}✗${_sf_reset} project-os/ missing"; ((fail++))
    fi

    if python3 "$SF_ROOT/scripts/validate-feature-map.py" "$project_dir" >/dev/null 2>&1; then
        echo -e "  ${_sf_green}✓${_sf_reset} Feature map valid"; ((pass++))
    else
        echo -e "  ${_sf_red}✗${_sf_reset} Feature map missing"; ((fail++))
    fi

    # Check README
    if [[ -f "$project_dir/README.md" ]]; then
        echo -e "  ${_sf_green}✓${_sf_reset} README.md exists"; ((pass++))
    else
        echo -e "  ${_sf_red}✗${_sf_reset} README.md missing"; ((fail++))
    fi

    # Check .gitignore
    if [[ -f "$project_dir/.gitignore" ]]; then
        echo -e "  ${_sf_green}✓${_sf_reset} .gitignore exists"; ((pass++))
    else
        echo -e "  ${_sf_red}✗${_sf_reset} .gitignore missing"; ((fail++))
    fi

    # Check naming
    local name=$(basename "$project_dir")
    if echo "$name" | grep -qE '^[a-z][a-z0-9-]*$'; then
        echo -e "  ${_sf_green}✓${_sf_reset} Naming convention OK: $name"; ((pass++))
    else
        echo -e "  ${_sf_yellow}⚠${_sf_reset} Naming: '$name' — should be kebab-case"; ((fail++))
    fi

    # Check for committed secrets
    local secret_hit=1
    while IFS= read -r -d '' config_file; do
        if grep -qE "(PRIVATE_KEY|SECRET|PASSWORD|sk-[a-zA-Z0-9])" "$config_file" 2>/dev/null; then
            secret_hit=0
            break
        fi
    done < <(find "$project_dir" -maxdepth 2 -type f \( -name '*.env' -o -name '*.json' \) \
        -not -path '*/admin-data/*' -not -path '*/.env.example' -print0 2>/dev/null)
    if [[ "$secret_hit" -eq 0 ]]; then
        echo -e "  ${_sf_red}✗${_sf_reset} Possible secrets detected!"; ((fail++))
    else
        echo -e "  ${_sf_green}✓${_sf_reset} No obvious secrets in root configs"; ((pass++))
    fi

    echo ""
    echo -e "  Result: ${_sf_green}$pass passed${_sf_reset}, ${_sf_red}$fail failed${_sf_reset}"
}

_sf_check() {
    echo -e "${_sf_bold}${_sf_cyan}🏗️ Quality Gate Check${_sf_reset}\n"
    _sf_lint "${1:-.}"
}

_sf_health() {
    echo -e "${_sf_bold}${_sf_cyan}🏭 Factory Health Check${_sf_reset}\n"

    # Count projects (status from factory.yaml)
    local active=0 paused=0
    for cat_dir in "$SF_PROJECTS"/*/; do
        [[ -d "$cat_dir" ]] || continue
        for d in "$cat_dir"*/; do
            [[ -d "$d" ]] || continue
            local name=$(basename "$d")
            if [[ "$(_sf_yaml_status "$name")" == "active" ]]; then ((active++)); else ((paused++)); fi
        done
    done
    local archived=$(find "$SF_ARCHIVE" -mindepth 2 -maxdepth 2 -type d 2>/dev/null | wc -l | tr -d ' ')
    local sandboxed=$(find "$SF_SANDBOX" -mindepth 1 -maxdepth 1 -type d 2>/dev/null | wc -l | tr -d ' ')

    echo -e "  ${_sf_green}Active:${_sf_reset}    $active"
    echo -e "  ${_sf_yellow}Paused:${_sf_reset}    $paused"
    echo -e "  ${_sf_purple}Archived:${_sf_reset}  $archived"
    echo -e "  ${_sf_cyan}Sandbox:${_sf_reset}   $sandboxed"
    echo ""

    # Disk usage
    echo -e "${_sf_bold}Disk Usage:${_sf_reset}"
    du -sh "$SF_ROOT"/*/ 2>/dev/null | sort -rh | head -10
    echo ""

    # Chrome profiles
    echo -e "${_sf_bold}Chrome Profiles:${_sf_reset}"
    _sf_chrome list

    # Sandbox TTL warnings
    if [[ -d "$SF_SANDBOX" ]]; then
        echo -e "\n${_sf_bold}Sandbox TTL Warnings:${_sf_reset}"
        find "$SF_SANDBOX" -maxdepth 1 -type d -mtime +30 2>/dev/null | while read d; do
            echo -e "  ${_sf_yellow}⚠ $(basename "$d") — older than 30 days${_sf_reset}"
        done
    fi

    # Knowledge base stats
    local lessons=$(find "$SF_KB/lessons-learned" -name "*.md" 2>/dev/null | wc -l | tr -d ' ')
    local patterns=$(find "$SF_KB/patterns" -name "*.md" 2>/dev/null | wc -l | tr -d ' ')
    echo -e "\n${_sf_bold}Knowledge Base:${_sf_reset}"
    echo "  Lessons: $lessons | Patterns: $patterns"

    # Storage guard summary
    echo -e "\n${_sf_bold}Storage Free Space:${_sf_reset}"
    local storage_vol="${SF_STORAGE_VOLUME:-/Volumes/WD_BLACK}"
    if [[ -d "$storage_vol" ]]; then
        df -h / "$storage_vol" 2>/dev/null | awk 'NR==1 || NR==2 || NR==3 {printf "  %-20s %6s avail (%s used)\n", $9, $4, $5}'
    else
        df -h / 2>/dev/null | awk 'NR==1 || NR==2 {printf "  %-20s %6s avail (%s used)\n", $9, $4, $5}'
    fi
    echo "  Run 'sf storage --detail' for full internal SSD leak audit."
}

_sf_storage() {
    local guard_script="${SF_STORAGE_GUARD_SCRIPT:-/Volumes/WD_BLACK/System/Scripts/audit_storage_guard.sh}"
    if [[ -x "$guard_script" ]]; then
        "$guard_script" "$@"
    elif [[ -f "$guard_script" ]]; then
        bash "$guard_script" "$@"
    else
        echo -e "${_sf_red}Storage guard script missing: $guard_script${_sf_reset}"
        return 1
    fi
}

_sf_backup() {
    local script="$SF_ROOT/scripts/backup-to-google-drive.sh"
    if [[ ! -x "$script" ]]; then
        echo -e "${_sf_red}Backup replication script missing or not executable: $script${_sf_reset}"
        return 1
    fi
    "$script" "$@"
}

_sf_scan() {
    echo -e "${_sf_cyan}Scanning factory...${_sf_reset}"
    bash "$SF_ROOT/scripts/scan-factory.sh" all
}

_sf_assess() {
    local project="$1"
    if [[ -z "$project" ]]; then
        echo -e "${_sf_red}Usage: sf assess <project>${_sf_reset}"
        return 1
    fi
    echo -e "${_sf_cyan}Assessment template: $SF_STANDARDS/assessment-template.md${_sf_reset}"
    echo -e "${_sf_yellow}Copy and customize for: $project${_sf_reset}"
    local date=$(date +"%Y-%m-%d")
    local target="$SF_ROOT/assessments/${date}_${project}_assessment-v1.md"
    mkdir -p "$SF_ROOT/assessments"
    if [[ ! -f "$target" ]]; then
        sed "s/\[PROJECT_NAME\]/$project/g; s/\[YYYY-MM-DD\]/$date/g" "$SF_STANDARDS/assessment-template.md" > "$target"
        echo -e "${_sf_green}✅ Created: $target${_sf_reset}"
    else
        echo -e "${_sf_yellow}Already exists: $target${_sf_reset}"
    fi
}

# ── Dashboard ──────────────────────────────────────────────

_sf_dashboard() {
    echo -e "${_sf_cyan}Opening dashboard...${_sf_reset}"
    if [[ -f "$SF_DASHBOARD/index.html" ]]; then
        open "$SF_DASHBOARD/index.html"
    else
        echo -e "${_sf_yellow}Dashboard not built yet. Run: sf scan${_sf_reset}"
    fi
}

_sf_metrics() {
    echo -e "${_sf_bold}${_sf_cyan}📊 Factory Metrics${_sf_reset}\n"
    _sf_health
}

# ── Knowledge ──────────────────────────────────────────────

_sf_learn() {
    local keyword="$1"
    if [[ -z "$keyword" ]]; then
        echo -e "${_sf_bold}${_sf_cyan}📚 Knowledge Base${_sf_reset}\n"
        echo -e "${_sf_bold}Lessons Learned:${_sf_reset}"
        ls "$SF_KB/lessons-learned/" 2>/dev/null
        echo -e "\n${_sf_bold}Patterns:${_sf_reset}"
        ls "$SF_KB/patterns/" 2>/dev/null
        echo -e "\n${_sf_bold}Tech Radar:${_sf_reset}"
        ls "$SF_KB/tech-radar/" 2>/dev/null
        return
    fi

    echo -e "${_sf_cyan}Searching knowledge base for: $keyword${_sf_reset}\n"
    grep -rl -i "$keyword" "$SF_KB/" 2>/dev/null | while read f; do
        echo -e "  ${_sf_green}●${_sf_reset} $f"
        grep -i "$keyword" "$f" | head -3 | sed 's/^/    /'
        echo ""
    done
}

_sf_pattern() {
    local name="$1"
    if [[ -z "$name" ]]; then
        echo -e "${_sf_red}Usage: sf pattern <name>${_sf_reset}"
        ls "$SF_KB/patterns/" 2>/dev/null
        return 1
    fi

    local file="$SF_KB/patterns/$name.md"
    if [[ -f "$file" ]]; then
        cat "$file"
    else
        echo -e "${_sf_yellow}Pattern not found. Create it? (y/n)${_sf_reset}"
        read -r answer
        if [[ "$answer" == "y" ]]; then
            cat > "$file" << EOF
# Pattern: $name

## Context
[When to use this pattern]

## Problem
[What problem it solves]

## Solution
[The pattern/approach]

## Examples
[Code examples or references]

## Projects Using This
- [Project list]

## References
- [Links, docs, knowledge-base entries]
EOF
            echo -e "${_sf_green}✅ Pattern created: $file${_sf_reset}"
        fi
    fi
}

# ── Utilities ──────────────────────────────────────────────

_sf_cleanup() {
    local target="${1:---help}"
    case "$target" in
        --node-modules)
            echo -e "${_sf_yellow}Finding node_modules in archived/sandbox projects...${_sf_reset}"
            find "$SF_ARCHIVE" "$SF_SANDBOX" -name "node_modules" -type d 2>/dev/null | while read d; do
                local size=$(du -sh "$d" 2>/dev/null | cut -f1)
                echo "  $d ($size)"
            done
            echo -e "\n${_sf_yellow}Delete all? (y/n)${_sf_reset}"
            read -r answer
            if [[ "$answer" == "y" ]]; then
                find "$SF_ARCHIVE" "$SF_SANDBOX" -name "node_modules" -type d -exec rm -rf {} + 2>/dev/null
                echo -e "${_sf_green}✅ Cleaned up${_sf_reset}"
            fi
            ;;
        --sandbox)
            echo -e "${_sf_yellow}Sandbox items older than 30 days:${_sf_reset}"
            find "$SF_SANDBOX" -maxdepth 1 -type d -mtime +30 2>/dev/null | while read d; do
                echo "  $(basename "$d")"
            done
            ;;
        *)
            echo "Usage: sf cleanup [--node-modules|--sandbox]"
            ;;
    esac
}

_sf_tree() {
    local depth="${1:-2}"
    echo -e "${_sf_bold}${_sf_cyan}🏭 Software Factory${_sf_reset}\n"
    if command -v tree &>/dev/null; then
        tree -L "$depth" -d --noreport "$SF_ROOT" -I 'node_modules|.git|.venv|__pycache__|.next|.turbo|.pnpm-store'
    else
        find "$SF_ROOT" -maxdepth "$depth" -type d \
            -not -path '*/node_modules/*' \
            -not -path '*/.git/*' \
            -not -path '*/.venv/*' \
            -not -path '*/__pycache__/*' \
            | sed "s|$SF_ROOT/||" | sort
    fi
}

# ── Tab Completion ─────────────────────────────────────────
_sf_completions() {
    local cmds="new list ls status st activate pause deactivate archive find chrome config lint check health storage backup scan assess dashboard dash metrics learn pattern cleanup tree cd help"
    COMPREPLY=($(compgen -W "$cmds" -- "${COMP_WORDS[1]}"))
}

if [[ -n "$ZSH_VERSION" ]]; then
    # zsh completion
    compctl -k "(new list ls status st activate pause deactivate archive find chrome config lint check health storage backup scan assess dashboard dash metrics learn pattern cleanup tree cd help)" sf
elif [[ -n "$BASH_VERSION" ]]; then
    complete -F _sf_completions sf
fi

echo -e "${_sf_green}🏭 Software Factory CLI loaded. Type 'sf help' for commands.${_sf_reset}"
