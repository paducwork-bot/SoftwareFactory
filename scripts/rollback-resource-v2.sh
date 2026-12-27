#!/usr/bin/env bash
# Tested Pre-v2 Rollback Runbook for GitHub Resource Intelligence v2.
# Safely restores a pre-v2 commit WITHOUT blind `git clean -fdx`, preventing untracked
# overwrite collisions and suppressing pre-v2 scheduled projection writers during rollback.
#
# Usage:
#   scripts/rollback-resource-v2.sh <pre-v2-sha> [--no-reload] [--repo-root <path>]
set -euo pipefail

if [[ $# -lt 1 ]]; then
  echo "Usage: $0 <pre-v2-sha> [--no-reload] [--repo-root <path>]" >&2
  exit 2
fi

TARGET_SHA="$1"
shift

NO_RELOAD=0
REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
BACKUP_BASE="${SF_ROLLBACK_BACKUP_DIR:-/Volumes/WD_BLACK/System/Temp}"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --no-reload) NO_RELOAD=1; shift ;;
    --repo-root) REPO_ROOT="$2"; shift 2 ;;
    *) echo "Unknown arg: $1" >&2; exit 2 ;;
  esac
done

if [[ ! "$TARGET_SHA" =~ ^[0-9a-f]{7,40}$ ]]; then
  echo "❌ Invalid target commit SHA: $TARGET_SHA" >&2
  exit 2
fi

if ! git -C "$REPO_ROOT" rev-parse --verify "${TARGET_SHA}^{commit}" >/dev/null 2>&1; then
  echo "❌ Commit not found in ${REPO_ROOT}: ${TARGET_SHA}" >&2
  exit 1
fi

# Exact allowlist of the 3 projection paths that changed between tracked (pre-v2) and stub/runtime-docs (v2).
# NEVER use blind `git clean -fdx`!
ALLOWLIST_PATHS=(
  "shared/resource-registry/AI_TOOLING_INDEX.md"
  "knowledge-base/tech-radar/github-watchlist.md"
  "knowledge-base/tech-radar/multi-source-digest.md"
)

TS="$(date -u +%Y%m%dT%H%M%SZ)"
BACKUP_DIR="${BACKUP_BASE}/rollback-resource-v2-${TS}"

# Step 1: Move any untracked/ignored stray files at the exact 3 allowlisted paths out of the worktree
# before checkout so git checkout never fails with untracked overwrite collisions.
for rel in "${ALLOWLIST_PATHS[@]}"; do
  full="${REPO_ROOT}/${rel}"
  if [[ -e "$full" || -L "$full" ]]; then
    if ! git -C "$REPO_ROOT" ls-files --error-unmatch "$rel" >/dev/null 2>&1; then
      mkdir -p "${BACKUP_DIR}/$(dirname "$rel")"
      mv "$full" "${BACKUP_DIR}/${rel}"
      echo "↪ Moved untracked projection ${rel} -> ${BACKUP_DIR}/${rel}"
    fi
  fi
done

# Step 2: Require clean worktree (excluding only any already-moved untracked projections)
PRE_DIRTY="$(git -C "$REPO_ROOT" status --porcelain)"
if [[ -n "$PRE_DIRTY" ]]; then
  echo "❌ Refusing rollback on dirty worktree:" >&2
  printf '%s\n' "$PRE_DIRTY" >&2
  exit 1
fi

# Step 3: Checkout pre-v2 commit cleanly
git -C "$REPO_ROOT" checkout "$TARGET_SHA"

# Step 4: Verify clean worktree immediately after checkout
POST_CHECKOUT_DIRTY="$(git -C "$REPO_ROOT" status --porcelain)"
if [[ -n "$POST_CHECKOUT_DIRTY" ]]; then
  echo "❌ Worktree is dirty immediately after checkout:" >&2
  printf '%s\n' "$POST_CHECKOUT_DIRTY" >&2
  exit 1
fi

# Step 5: Reload with pre-v2 background maintenance writer suppressed (9999999s) unless --no-reload
if [[ "$NO_RELOAD" -eq 0 ]]; then
  if [[ -x "${REPO_ROOT}/scripts/safe-reload-dashboard.sh" ]]; then
    SF_MAINTENANCE_INTERVAL_SECONDS=9999999 bash "${REPO_ROOT}/scripts/safe-reload-dashboard.sh"
  fi
  POST_RELOAD_DIRTY="$(git -C "$REPO_ROOT" status --porcelain)"
  if [[ -n "$POST_RELOAD_DIRTY" ]]; then
    echo "❌ Legacy writer dirtied worktree after reload:" >&2
    printf '%s\n' "$POST_RELOAD_DIRTY" >&2
    exit 1
  fi
fi

echo "✅ Rollback to ${TARGET_SHA} completed cleanly (worktree clean; backup=${BACKUP_DIR})."
