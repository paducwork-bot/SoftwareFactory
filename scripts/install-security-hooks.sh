#!/usr/bin/env bash
# Repo-scoped installer for SoftwareFactory Git Security Hooks (P3.3).
# NEVER sets `git config --global core.hooksPath` and preserves existing hooks as `<hook>.local`.
set -euo pipefail

SF_ROOT="${SF_ROOT:-/Volumes/WD_BLACK/Documents/SoftwareFactory}"
HOOK_SRC_DIR="$SF_ROOT/shared/git-hooks"

ACTIVE_REPOS=(
  "$SF_ROOT"
  "$SF_ROOT/projects/automation/feedcontrolbot"
  "$SF_ROOT/projects/products/onlydict"
  "$SF_ROOT/projects/products/bottradeforex-clone"
  "$SF_ROOT/projects/products/app-clone"
)

MODE="${1:---status}"

_discover_all_repos() {
  find "$SF_ROOT" -maxdepth 5 -name ".git" -not -path "*/node_modules/*" -not -path "*/Backups/*" 2>/dev/null | sort | sed 's|/\.git$||'
}

_install_repo() {
  local repo="$1"
  [[ -d "$repo/.git" ]] || { echo "⚠️  Not a git repo: $repo"; return 0; }
  mkdir -p "$repo/.git/hooks"
  for h in pre-commit pre-push; do
    local dst="$repo/.git/hooks/$h"
    local src="$HOOK_SRC_DIR/$h"
    if [[ -f "$dst" ]] && ! grep -q "SoftwareFactory Security Hook" "$dst" 2>/dev/null; then
      if [[ ! -e "$dst.local" ]]; then
        mv "$dst" "$dst.local"
        echo "  ↳ preserved existing hook -> ${dst}.local"
      fi
    fi
    cp "$src" "$dst"
    chmod 755 "$dst"
  done
  local rel="${repo#$SF_ROOT}"
  [[ -z "$rel" ]] && rel="(factory-root)"
  echo "  ✅ installed pre-commit & pre-push -> $rel"
}

_uninstall_repo() {
  local repo="$1"
  [[ -d "$repo/.git/hooks" ]] || return 0
  for h in pre-commit pre-push; do
    local dst="$repo/.git/hooks/$h"
    if [[ -f "$dst" ]] && grep -q "SoftwareFactory Security Hook" "$dst" 2>/dev/null; then
      rm -f "$dst"
      if [[ -f "$dst.local" ]]; then
        mv "$dst.local" "$dst"
      fi
    fi
  done
  local rel="${repo#$SF_ROOT}"
  [[ -z "$rel" ]] && rel="(factory-root)"
  echo "  ↩️  removed SoftwareFactory hooks -> $rel"
}

_status_all() {
  echo "SoftwareFactory Git Security Hooks Status:"
  while IFS= read -r repo; do
    [[ -z "$repo" ]] && continue
    local rel="${repo#$SF_ROOT}"
    [[ -z "$rel" ]] && rel="(factory-root)"
    local pc="none" pp="none"
    if [[ -f "$repo/.git/hooks/pre-commit" ]]; then
      grep -q "SoftwareFactory Security Hook" "$repo/.git/hooks/pre-commit" 2>/dev/null && pc="sf" || pc="custom"
    fi
    if [[ -f "$repo/.git/hooks/pre-push" ]]; then
      grep -q "SoftwareFactory Security Hook" "$repo/.git/hooks/pre-push" 2>/dev/null && pp="sf" || pp="custom"
    fi
    printf "  %-54s pre-commit=%-6s pre-push=%-6s\n" "$rel" "$pc" "$pp"
  done < <(_discover_all_repos)
}

case "$MODE" in
  --status)
    _status_all
    ;;
  --active)
    echo "Installing SoftwareFactory security hooks on Factory + 4 active projects..."
    for repo in "${ACTIVE_REPOS[@]}"; do
      _install_repo "$repo"
    done
    ;;
  --all)
    echo "Installing SoftwareFactory security hooks on all managed Git repos..."
    while IFS= read -r repo; do
      [[ -n "$repo" ]] && _install_repo "$repo"
    done < <(_discover_all_repos)
    ;;
  --uninstall)
    echo "Uninstalling SoftwareFactory security hooks (restoring any .local hooks)..."
    while IFS= read -r repo; do
      [[ -n "$repo" ]] && _uninstall_repo "$repo"
    done < <(_discover_all_repos)
    ;;
  *)
    echo "Usage: $0 [--status | --active | --all | --uninstall]" >&2
    exit 2
    ;;
esac
