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
        ai)         python3 -B "$SF_ROOT/scripts/sf_project_ai.py" "$@" ;;
        repos)      python3 -B "$SF_ROOT/scripts/sf_mission_replay.py" "$@" ;;
        resources)  python3 -B "$SF_ROOT/scripts/sf_resources.py" "$@" ;;
        docker)     _sf_docker "$@" ;;
        webqa)      _sf_webqa "$@" ;;
        config)     _sf_config "$@" ;;
        templates)  _sf_templates "$@" ;;

        # Quality & Health
        lint)       _sf_lint "$@" ;;
        check)      _sf_check "$@" ;;
        health)     _sf_health "$@" ;;
        security|sec) _sf_security "$@" ;;
        storage)    _sf_storage "$@" ;;
        backup)     _sf_backup "$@" ;;
        scan)       _sf_scan "$@" ;;
        assess)     _sf_assess "$@" ;;

        # Dashboard
        dashboard|dash) _sf_dashboard "$@" ;;
        auth)       _sf_auth "$@" ;;
        kaizen)     _sf_kaizen "$@" ;;
        reload)     bash "$SF_ROOT/scripts/safe-reload-dashboard.sh" "$@" ;;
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
    echo "  sf templates [--json]                                List all starter templates (Phase 1 & Phase 2)"
    echo "  sf chrome list [--json]                              List centralized chrome profiles (shared + dedicated)"
    echo "  sf chrome status [<profile>] [--json]                Inspect chrome profile metadata, crash temps & status"
    echo "  sf chrome path [<profile>]                           Print canonical path (defaults to factory default_profile)"
    echo "  sf chrome open [<profile>] [<url>] [--new-window|--no-new-window] [--wait-ready] Open profile (or separate window if running)"
    echo "  sf chrome close [<profile>] [--settle-seconds <n>]   Gracefully close chrome profile (settle + CDP)"
    echo "  sf chrome create <name> [--project <p>] [--port <n>] Create & register dedicated profile with unique port"
    echo "  sf chrome routes / route <project> / route-set <p> <pr> View or save Project -> Chrome profile routes"
    echo "  sf chrome doctor [--json]                            Run session-hygiene & stray-profile verification"
    echo "  sf ai test <project> | run <project> -- <command>    Private AI session for a local backend"
    echo "  sf repos <project> [--ai] [--save]                  Replay GitHub selection from a saved Mission scan"
    echo "  sf resources supply|bench                           Verified operations, queues and benchmarks"
    echo "  sf resources run OPERATION < input.json             Run an offline operation with automatic fallback"
    echo "  sf resources find QUERY [--json]                       Find reviewed patterns locally"
    echo "  sf resources review [OWNER/REPO] [--refresh] [--json]   Inspect queue or pinned review"
    echo "  sf resources backfill [--limit N]                    Review queued repositories once"
    echo "  sf resources [--project SLUG] [--probe] [--json]    Audit grants, runtime evidence and redistribution"
    echo "  sf docker status|start|stop [--json]                 Manage Docker Desktop lifecycle (WD_BLACK + RAM guarded)"
    echo "  sf webqa discover|signup|login|explore|run <url>     URL-only black-box Chrome QA flow (zero project access)"
    echo "  sf webqa gmail-status|gmail-setup|mail-check         Gmail OAuth setup & automatic OTP/verification-link reader"
    echo "  sf webqa accounts list|clear / init-profile          Manage synthetic QA accounts & dedicated QA profile"
    echo "  sf config init                                       Init project-os from base"
    echo "  sf config sync                                       Sync project-os with base"
    echo ""
    echo -e "${_sf_bold}Quality & Health:${_sf_reset}"
    echo "  sf lint [<project>]                                  Lint project structure & committed secrets"
    echo "  sf check [<project>] [--gate G0..G4|all] [--json]    Quality gate check (G0–G4)"
    echo "  sf health [--json]                                   Unified factory health check"
    echo "  sf security [--json] [--check-remote] [--strict]     5-layer security audit guard (PASS/FAIL/WARN/UNVERIFIED)"
    echo "  sf storage [--detail]                                Audit WD_BLACK storage guard & internal leaks"
    echo "  sf backup                                            Replicate latest encrypted backup off-host"
    echo "  sf scan [all|registry|health]                        Full scan, update dashboard/data/ JSONs"
    echo "  sf assess <project>                                  Open assessment template"
    echo ""
    echo -e "${_sf_bold}Dashboard:${_sf_reset}"
    echo "  sf dashboard                                         Start (if needed) & open http://127.0.0.1:3456"
    echo "  sf auth bootstrap|status|token ...                   Manage scrypt auth & scoped Bearer tokens"
    echo "  sf kaizen status|budget <project> ...                View/set Kaizen merge policy & optional token/cycle caps"
    echo "  sf kaizen workflows                                 Preview workflow reviews and exclusions (read-only)"
    echo "  sf reload [--force]                                  Safe timed reload when active mission/agent turns finish"
    echo "  sf metrics [--json]                                  Show factory metrics summary"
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
    local description=""
    local status="paused"

    while [[ $# -gt 0 ]]; do
        case "$1" in
            --template|-t)
                [[ $# -ge 2 ]] || { echo -e "${_sf_red}Missing value for $1${_sf_reset}" >&2; return 1; }
                template="$2"; shift 2 ;;
            --category|-c)
                [[ $# -ge 2 ]] || { echo -e "${_sf_red}Missing value for $1${_sf_reset}" >&2; return 1; }
                category="$2"; shift 2 ;;
            --description|-d)
                [[ $# -ge 2 ]] || { echo -e "${_sf_red}Missing value for $1${_sf_reset}" >&2; return 1; }
                description="$2"; shift 2 ;;
            --status|-s)
                [[ $# -ge 2 ]] || { echo -e "${_sf_red}Missing value for $1${_sf_reset}" >&2; return 1; }
                status="$2"; shift 2 ;;
            *) name="$1"; shift ;;
        esac
    done

    if [[ -z "$name" ]]; then
        echo -e "${_sf_red}Usage: sf new <name> [--template <tpl>] [--category <cat>] [--description <desc>]${_sf_reset}"
        echo "Categories: learning automation ai tools products"
        echo ""
        SF_ROOT="$SF_ROOT" python3 "$SF_ROOT/scripts/factory_health.py" templates
        return 1
    fi

    local args=("new-project" "$name" "--category" "$category" "--status" "$status")
    [[ -n "$template" ]] && args+=("--template" "$template")
    [[ -n "$description" ]] && args+=("--description" "$description")

    SF_ROOT="$SF_ROOT" python3 "$SF_ROOT/scripts/factory_health.py" "${args[@]}" || return 1

    local project_dir="$SF_PROJECTS/$category/$name"
    echo -e "${_sf_yellow}Next steps:${_sf_reset}"
    echo "  1. cd $project_dir"
    echo "  2. Edit project-os/context.md & project-os/architecture.md"
    echo "  3. sf check $name --gate G0"
    echo "  4. sf chrome use <profile>  (if needed)"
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
import os, re, sys
from pathlib import Path
fy, target, new_status, new_path = Path(sys.argv[1]), sys.argv[2], sys.argv[3], sys.argv[4]
lines = fy.read_text(encoding="utf-8").splitlines(keepends=True)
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
tmp = fy.with_suffix(fy.suffix + f".tmp.{os.getpid()}")
tmp.write_text("".join(out), encoding="utf-8")
os.replace(tmp, fy)
PY
}

_sf_find_project_dir() {
    [[ -n "${ZSH_VERSION:-}" ]] && setopt local_options null_glob
    local project="$1"
    for base in "$SF_PROJECTS"/*/ "$SF_ARCHIVE"/*/; do
        if [[ -d "${base}${project}" ]]; then
            echo "${base}${project}"
            return 0
        fi
    done
    local ext_path
    ext_path="$(SF_ROOT="$SF_ROOT" python3 -B "$SF_ROOT/scripts/factory_health.py" resolve-path "$project" 2>/dev/null || true)"
    if [[ -n "$ext_path" && -d "$ext_path" ]]; then
        echo "$ext_path"
        return 0
    fi
    return 1
}

_sf_list() {
    [[ -n "${ZSH_VERSION:-}" ]] && setopt local_options null_glob
    local filter="${1:---all}"
    echo -e "${_sf_bold}${_sf_cyan}🏭 Software Factory — Projects${_sf_reset}\n"
    # Single-pass awk + pure shell expansion (eliminates 2*N python3 spawns -> ~40x faster)
    local _status_map=""
    if [[ -f "$SF_ROOT/factory.yaml" ]]; then
        _status_map="$(awk '
            function flush() {
                if (cur != "") print cur "|" st "|" cat "|" pth
            }
            /^projects:/ { in_p=1; next }
            in_p && /^[^ #]/ { flush(); cur=""; exit }
            in_p && /^  [a-zA-Z0-9_-]+:[[:space:]]*$/ {
                flush()
                cur=$1; sub(/:$/, "", cur); st="paused"; cat="other"; pth=""; next
            }
            in_p && cur != "" && /^[[:space:]]+(status|category|path):[[:space:]]*/ {
                line=$0; sub(/^[[:space:]]+/, "", line)
                k=line; sub(/:.*/, "", k)
                val=line; sub(/^[^:]+:[[:space:]]*/, "", val)
                if (substr(val,1,1) != "\"" && substr(val,1,1) != "\047") sub(/[[:space:]]*#.*/, "", val)
                gsub(/^["\047[:space:]]+|["\047[:space:]]+$/, "", val)
                if (k == "status") st=val
                else if (k == "category") cat=val
                else if (k == "path") pth=val
            }
            END { if (in_p) flush() }
        ' "$SF_ROOT/factory.yaml")"
    fi
    local _act_lines=() _pau_lines=()
    if [[ -d "$SF_PROJECTS" ]]; then
        for cat_dir in "$SF_PROJECTS"/*/; do
            [[ -d "$cat_dir" ]] || continue
            local cat="${cat_dir%/}"; cat="${cat##*/}"
            for d in "$cat_dir"*/; do
                [[ -d "$d" ]] || continue
                local name="${d%/}"; name="${name##*/}"
                if [[ $'\n'"${_status_map}"$'\n' == *$'\n'"${name}|active|"* ]]; then
                    _act_lines+=("$(printf "  ${_sf_green}●${_sf_reset} %-25s [%s]" "$name" "$cat")")
                else
                    _pau_lines+=("$(printf "  ${_sf_yellow}○${_sf_reset} %-25s [%s]" "$name" "$cat")")
                fi
            done
        done
    fi
    if [[ -n "$_status_map" ]]; then
        while IFS='|' read -r _ename _est _ecat _epth; do
            [[ -n "$_ename" && "$_epth" == /* && "$_epth" != "$SF_ROOT"/* && -d "$_epth" ]] || continue
            if [[ "$_est" == "active" ]]; then
                _act_lines+=("$(printf "  ${_sf_green}●${_sf_reset} %-25s [%s · external] → %s" "$_ename" "$_ecat" "$_epth")")
            elif [[ "$_est" != "archived" ]]; then
                _pau_lines+=("$(printf "  ${_sf_yellow}○${_sf_reset} %-25s [%s · external] → %s" "$_ename" "$_ecat" "$_epth")")
            fi
        done <<< "$_status_map"
    fi

    if [[ "$filter" == "--active" || "$filter" == "--all" ]]; then
        echo -e "${_sf_green}${_sf_bold}Active:${_sf_reset}"
        for line in "${_act_lines[@]}"; do
            echo -e "$line"
        done
        echo ""
    fi

    if [[ "$filter" == "--paused" || "$filter" == "--all" ]]; then
        echo -e "${_sf_yellow}${_sf_bold}Paused:${_sf_reset}"
        for line in "${_pau_lines[@]}"; do
            echo -e "$line"
        done
        echo ""
    fi

    if [[ "$filter" == "--archived" || "$filter" == "--all" ]]; then
        echo -e "${_sf_purple}${_sf_bold}Archived:${_sf_reset}"
        if [[ -d "$SF_ARCHIVE" ]]; then
            for q_dir in "$SF_ARCHIVE"/*/; do
                [[ -d "$q_dir" ]] || continue
                local quarter="${q_dir%/}"; quarter="${quarter##*/}"
                for d in "$q_dir"*/; do
                    [[ -d "$d" ]] || continue
                    local name="${d%/}"; name="${name##*/}"
                    printf "  ${_sf_purple}◌${_sf_reset} %-25s [%s]\n" "$name" "$quarter"
                done
            done
        fi
    fi
}

_sf_status() {
    local project="${1:-$(basename "$(pwd)")}"
    shift 2>/dev/null || true
    SF_ROOT="$SF_ROOT" python3 "$SF_ROOT/scripts/factory_health.py" status "$project" "$@"
}

_sf_activate() {
    [[ -n "${ZSH_VERSION:-}" ]] && setopt local_options null_glob
    local project="${1:-}"
    if [[ -z "$project" ]]; then
        echo -e "${_sf_red}Usage: sf activate <project>${_sf_reset}"
        return 1
    fi

    local found=""
    local is_external=0
    for d in "$SF_PROJECTS"/*/"$project"; do
        [[ -d "$d" ]] && found="$d" && break
    done
    if [[ -z "$found" ]]; then
        found="$(_sf_find_project_dir "$project" || true)"
        if [[ -n "$found" && "$found" != "$SF_PROJECTS"/* && "$found" != "$SF_ARCHIVE"/* ]]; then
            is_external=1
        elif [[ "$found" == "$SF_ARCHIVE"/* ]]; then
            found=""
        fi
    fi

    if [[ -z "$found" ]]; then
        echo -e "${_sf_red}Project not found in projects/<category>/ or external factory.yaml entries: $project${_sf_reset}"
        return 1
    fi

    if [[ "$is_external" -eq 1 ]]; then
        if _sf_yaml_update_project "$project" "active" ""; then
            echo -e "${_sf_green}✅ Activated external project: $project (status: active, path stays $found)${_sf_reset}"
        else
            echo -e "${_sf_yellow}⚠ External project '$project' not found in factory.yaml.${_sf_reset}"
            return 1
        fi
        return 0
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
    local project="${1:-}"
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
    [[ -n "${ZSH_VERSION:-}" ]] && setopt local_options null_glob
    local project="${1:-}"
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
        local ext_found
        ext_found="$(_sf_find_project_dir "$project" || true)"
        if [[ -n "$ext_found" && "$ext_found" != "$SF_PROJECTS"/* && "$ext_found" != "$SF_ARCHIVE"/* ]]; then
            echo -e "${_sf_yellow}⚠ Refusing to move external project '$project' ($ext_found) into archive/.${_sf_reset}"
            echo "  Use 'sf pause $project' or set 'status: archived' in factory.yaml manually."
            return 1
        fi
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
    if command -v rg &>/dev/null; then
        rg -l --fixed-strings --glob '!**/chrome-profiles/**' --glob '!**/.git/**' --glob '!**/node_modules/**' -- "$keyword" "$SF_ROOT"/{factory.yaml,shared,knowledge-base,standards} 2>/dev/null | head -20
    else
        grep -rlI --exclude-dir=chrome-profiles --exclude-dir=.git --exclude-dir=node_modules -- "$keyword" "$SF_ROOT"/{factory.yaml,shared,knowledge-base,standards} 2>/dev/null | head -20
    fi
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

_sf_templates() {
    SF_ROOT="$SF_ROOT" python3 "$SF_ROOT/scripts/factory_health.py" templates "$@"
}

# ── Docker Desktop Lifecycle ───────────────────────────────

_sf_docker() {
    local subcmd="${1:-status}"
    shift 2>/dev/null || true
    case "$subcmd" in
        status|start|stop)
            SF_ROOT="$SF_ROOT" python3 "$SF_ROOT/dashboard/control_plane/docker_manager.py" "$subcmd" "$@"
            ;;
        *)
            echo "Usage: sf docker status|start|stop [--json] [--force-ram] [--stop-containers]"
            return 1
            ;;
    esac
}

# ── Chrome Profiles ────────────────────────────────────────

_sf_chrome() {
    [[ -n "${ZSH_VERSION:-}" ]] && setopt local_options null_glob
    local subcmd="${1:-list}"
    shift 2>/dev/null || true

    case "$subcmd" in
        list|ls|status|path|open|close|repair|create|route|routes|route-set|verify|doctor)
            SF_ROOT="$SF_ROOT" python3 "$SF_ROOT/scripts/chrome_profiles.py" "$subcmd" "$@"
            ;;
        use)
            local profile="${1:-}"
            local profile_path
            if [[ -n "$profile" ]]; then
                profile_path="$(SF_ROOT="$SF_ROOT" python3 "$SF_ROOT/scripts/chrome_profiles.py" path "$profile")" || return 1
            else
                profile_path="$(SF_ROOT="$SF_ROOT" python3 "$SF_ROOT/scripts/chrome_profiles.py" path)" || return 1
                profile="$(basename "$profile_path")"
            fi
            if [[ ! -d "$profile_path" ]]; then
                echo -e "${_sf_red}Profile not found: $profile ($profile_path)${_sf_reset}"
                echo -e "${_sf_yellow}Tip: create a dedicated profile via: sf chrome create $profile --project projects/<cat>/<name>${_sf_reset}"
                SF_ROOT="$SF_ROOT" python3 "$SF_ROOT/scripts/chrome_profiles.py" list
                return 1
            fi
            echo -e "${_sf_yellow}ℹ Centralized policy: point CHROME_PROFILE_DIR directly to the canonical path instead of creating project-local symlinks.${_sf_reset}"
            echo -e "${_sf_green}Canonical path:${_sf_reset} $profile_path"
            ;;
        *)
            echo -e "${_sf_red}Usage: sf chrome [list|status|path|open|close|repair|create|doctor|verify] ...${_sf_reset}"
            return 1
            ;;
    esac
}

# ── Black-Box Chrome Web QA Flow ───────────────────────────

_sf_webqa() {
    local subcmd="${1:-}"
    if [[ -z "$subcmd" || "$subcmd" == "help" || "$subcmd" == "--help" || "$subcmd" == "-h" ]]; then
        SF_ROOT="$SF_ROOT" python3 "$SF_ROOT/scripts/web_qa_flow.py" --help
        return 0
    fi
    SF_ROOT="$SF_ROOT" python3 "$SF_ROOT/scripts/web_qa_flow.py" "$@"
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
            diff -rq "$SF_SHARED/agent-config/base-project-os/" "project-os/" 2>/dev/null | grep -E "Only in $SF_SHARED|differ" || true
            echo -e "${_sf_yellow}Review diffs above and manually merge changes.${_sf_reset}"
            ;;
        *)
            echo "Usage: sf config [init|sync]"
            ;;
    esac
}

# ── Quality ────────────────────────────────────────────────

_sf_lint() {
    local target="."
    local extra=()
    while [[ $# -gt 0 ]]; do
        case "$1" in
            --json) extra+=("--json"); shift ;;
            *) target="$1"; shift ;;
        esac
    done
    SF_ROOT="$SF_ROOT" python3 "$SF_ROOT/scripts/factory_health.py" check "$target" --gate lint "${extra[@]}"
}

_sf_check() {
    local target="."
    local gate="all"
    local extra=()
    while [[ $# -gt 0 ]]; do
        case "$1" in
            --gate|-g)
                [[ $# -ge 2 ]] || { echo -e "${_sf_red}Missing value for $1${_sf_reset}" >&2; return 1; }
                gate="$2"; shift 2 ;;
            --json) extra+=("--json"); shift ;;
            *) target="$1"; shift ;;
        esac
    done
    SF_ROOT="$SF_ROOT" python3 "$SF_ROOT/scripts/factory_health.py" check "$target" --gate "$gate" "${extra[@]}"
}

_sf_health() {
    local rc=0
    if [[ "${1:-}" == "--json" ]]; then
        SF_ROOT="$SF_ROOT" python3 "$SF_ROOT/scripts/factory_health.py" health --fast --json
        return $?
    fi

    SF_ROOT="$SF_ROOT" python3 "$SF_ROOT/scripts/factory_health.py" health --fast || rc=$?

    # Storage guard quick summary
    echo -e "\n${_sf_bold}Storage Free Space:${_sf_reset}"
    local storage_vol="${SF_STORAGE_VOLUME:-/Volumes/WD_BLACK}"
    python3 - "/" "$storage_vol" <<'PY'
import os, shutil, sys
for p in sys.argv[1:]:
    if not os.path.isdir(p):
        continue
    u = shutil.disk_usage(p)
    avail_gb = u.free / (1024 ** 3)
    pct = (u.used / u.total * 100.0) if u.total else 0.0
    print(f"  {p:<24s} {avail_gb:6.1f} GiB avail ({pct:.0f}% used)")
PY
    echo "  Run 'sf storage --detail' for full internal SSD leak audit."
    return $rc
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

_sf_security() {
    local sec_script="$SF_ROOT/scripts/audit_security_guard.sh"
    if [[ -x "$sec_script" ]]; then
        SF_ROOT="$SF_ROOT" "$sec_script" "$@"
    elif [[ -f "$sec_script" ]]; then
        SF_ROOT="$SF_ROOT" bash "$sec_script" "$@"
    else
        echo -e "${_sf_red}Security guard script missing: $sec_script${_sf_reset}"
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
    bash "$SF_ROOT/scripts/scan-factory.sh" "${1:-all}"
}

_sf_assess() {
    local project="${1:-}"
    if [[ -z "$project" ]]; then
        echo -e "${_sf_red}Usage: sf assess <project>${_sf_reset}"
        return 1
    fi
    local tpl="$SF_STANDARDS/assessment-template.md"
    if [[ ! -f "$tpl" ]]; then
        echo -e "${_sf_red}Assessment template not found: $tpl${_sf_reset}"
        return 1
    fi
    echo -e "${_sf_cyan}Assessment template: $tpl${_sf_reset}"
    echo -e "${_sf_yellow}Copy and customize for: $project${_sf_reset}"
    local date=$(date +"%Y-%m-%d")
    local safe_project="${project//\//_}"
    local target="$SF_ROOT/assessments/${date}_${safe_project}_assessment-v1.md"
    mkdir -p "$SF_ROOT/assessments"
    if [[ ! -f "$target" ]]; then
        python3 - "$tpl" "$target" "$project" "$date" <<'PY'
import sys
from pathlib import Path
src, dst, proj, dt = sys.argv[1:]
text = Path(src).read_text(encoding="utf-8")
text = text.replace("[PROJECT_NAME]", proj).replace("[YYYY-MM-DD]", dt)
Path(dst).write_text(text, encoding="utf-8")
PY
        echo -e "${_sf_green}✅ Created: $target${_sf_reset}"
    else
        echo -e "${_sf_yellow}Already exists: $target${_sf_reset}"
    fi
}

# ── Dashboard ──────────────────────────────────────────────

_sf_dashboard() {
    local host="${SF_DASHBOARD_BIND:-127.0.0.1}"
    local port="${SF_DASHBOARD_PORT:-}"
    if [[ -z "$port" && -f "$SF_ROOT/factory.yaml" ]]; then
        port="$(python3 - "$SF_ROOT/factory.yaml" <<'PY'
import re, sys
in_dash = False
for line in open(sys.argv[1], errors="ignore"):
    if line.startswith("dashboard:"):
        in_dash = True; continue
    if in_dash and line.strip() and not line.startswith(" ") and not line.startswith("#"):
        break
    if in_dash:
        m = re.match(r"^\s+port:\s*(\d+)", line)
        if m:
            print(m.group(1)); break
PY
)"
    fi
    port="${port:-3456}"
    local url="http://${host}:${port}"

    if [[ ! -f "$SF_DASHBOARD/server.py" ]]; then
        echo -e "${_sf_red}Dashboard server not found: $SF_DASHBOARD/server.py${_sf_reset}"
        return 1
    fi

    # Start dashboard server in background if port is not listening yet
    if ! python3 -c "import socket,sys; s=socket.create_connection((sys.argv[1], int(sys.argv[2])), timeout=0.5); s.close()" "$host" "$port" 2>/dev/null; then
        local storage_vol="${SF_STORAGE_VOLUME:-/Volumes/WD_BLACK}"
        local log_dir="${SF_DASHBOARD_LOG_DIR:-${storage_vol}/System/Logs}"
        if [[ ! -d "$log_dir" ]]; then
            if [[ -d "${storage_vol}/System" ]]; then
                mkdir -p "$log_dir"
            else
                echo -e "${_sf_red}Storage volume not mounted (${storage_vol}/System); refusing to write dashboard logs onto internal SSD.${_sf_reset}" >&2
                return 1
            fi
        fi
        local log_file="${log_dir}/sf-dashboard.log"
        echo -e "${_sf_cyan}Starting dashboard server on ${url} (log: ${log_file})...${_sf_reset}"
        nohup env SF_ROOT="$SF_ROOT" SF_DASHBOARD_PORT="$port" python3 "$SF_DASHBOARD/server.py" > "$log_file" 2>&1 &
        python3 - "$host" "$port" <<'PY' 2>/dev/null || true
import socket, sys, time
h, p = sys.argv[1], int(sys.argv[2])
deadline = time.monotonic() + 3.0
while time.monotonic() < deadline:
    try:
        with socket.create_connection((h, p), timeout=0.2):
            break
    except OSError:
        time.sleep(0.1)
PY
    fi

    echo -e "${_sf_green}Opening ${url}${_sf_reset}"
    if command -v open &>/dev/null; then
        open "$url"
    elif command -v xdg-open &>/dev/null; then
        xdg-open "$url"
    else
        echo "Open in browser: $url"
    fi
}

_sf_metrics() {
    SF_ROOT="$SF_ROOT" python3 "$SF_ROOT/scripts/factory_health.py" metrics "$@"
}

_sf_auth() {
    local subcmd="${1:-status}"
    if [[ "$subcmd" == "help" || "$subcmd" == "--help" || "$subcmd" == "-h" ]]; then
        SF_ROOT="$SF_ROOT" python3 "$SF_ROOT/dashboard/auth_store.py" --help
        return 0
    fi
    SF_ROOT="$SF_ROOT" python3 "$SF_ROOT/dashboard/auth_store.py" "$@"
}

_sf_kaizen() {
    local subcmd="${1:-status}"
    if [[ "$subcmd" == "help" || "$subcmd" == "--help" || "$subcmd" == "-h" ]]; then
        SF_ROOT="$SF_ROOT" python3 "$SF_ROOT/scripts/sf_kaizen_cli.py" --help
        return 0
    fi
    SF_ROOT="$SF_ROOT" python3 "$SF_ROOT/scripts/sf_kaizen_cli.py" "$@"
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
    grep -rl -i "$keyword" "$SF_KB/" 2>/dev/null | while IFS= read -r f; do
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
            find "$SF_ARCHIVE" "$SF_SANDBOX" -type d -name "node_modules" -prune -print 2>/dev/null | while IFS= read -r d; do
                local size=$(du -sh "$d" 2>/dev/null | cut -f1)
                echo "  $d ($size)"
            done
            echo -e "\n${_sf_yellow}Delete all? (y/n)${_sf_reset}"
            read -r answer
            if [[ "$answer" == "y" ]]; then
                find "$SF_ARCHIVE" "$SF_SANDBOX" -type d -name "node_modules" -prune -exec rm -rf {} + 2>/dev/null
                echo -e "${_sf_green}✅ Cleaned up${_sf_reset}"
            fi
            ;;
        --sandbox)
            echo -e "${_sf_yellow}Sandbox items older than 30 days:${_sf_reset}"
            find "$SF_SANDBOX" -mindepth 1 -maxdepth 1 -type d -mtime +30 2>/dev/null | while IFS= read -r d; do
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
    local cmds="new list ls status st activate pause deactivate archive find templates chrome docker ai resources repos webqa config lint check health security sec storage backup scan assess dashboard dash auth kaizen reload metrics learn pattern cleanup tree cd help"
    COMPREPLY=($(compgen -W "$cmds" -- "${COMP_WORDS[1]}"))
}

if [[ -n "$ZSH_VERSION" ]]; then
    # zsh completion
    compctl -k "(new list ls status st activate pause deactivate archive find templates chrome docker ai resources repos webqa config lint check health security sec storage backup scan assess dashboard dash auth kaizen reload metrics learn pattern cleanup tree cd help)" sf
elif [[ -n "$BASH_VERSION" ]]; then
    complete -F _sf_completions sf
fi

if [[ "${SF_CLI_QUIET:-0}" != "1" ]]; then
    echo -e "${_sf_green}🏭 Software Factory CLI loaded. Type 'sf help' for commands.${_sf_reset}"
fi
