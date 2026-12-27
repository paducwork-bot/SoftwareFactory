#!/usr/bin/env bash
# Safe Timed Deploy / Graceful Reload for SoftwareFactory Dashboard & Control Plane.
# Validates authoritative LaunchAgent plist configuration (or canonical non-launchd paths),
# checks clean committed worktree & DB regular-file existence BEFORE creating barriers or stopping,
# acquires a verified deploy barrier & kernel flock mutex, drains active work safely, enforces
# full post-stop DB/WAL/SHM quiescence, restarts cleanly, and verifies authenticated /api/healthz.
set -euo pipefail

# Clear any inherited export attribute on internal secret/transaction shell variables so they NEVER leak into child env!
unset BARRIER_OWNER_TOKEN BARRIER_TX_ID HZ_TOK

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BOOTSTRAP_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"

# Capture raw caller overrides BEFORE applying defaults so launchd plist validation can fail closed on mismatches.
REQ_SF_ROOT="${SF_ROOT:-}"
REQ_PORT="${SF_DASHBOARD_PORT:-}"
REQ_FACTORY_DB="${SF_FACTORY_DB:-}"
REQ_HEALTHZ_TOKEN_FILE="${SF_HEALTHZ_TOKEN_FILE:-}"
REQ_BARRIER_FILE="${SF_DEPLOY_BARRIER_FILE:-}"

MAX_WAIT="${SF_RELOAD_MAX_WAIT_SECONDS:-600}"
RELOAD_LOCK_FILE="${SF_RELOAD_LOCK_FILE:-/Volumes/WD_BLACK/System/Temp/sf-dashboard-reload.lock}"
LAUNCHD_LABEL="${SF_LAUNCHD_LABEL:-com.softwarefactory.dashboard}"
LAUNCHD_PLIST="${SF_LAUNCHD_PLIST:-${HOME}/Library/LaunchAgents/${LAUNCHD_LABEL}.plist}"
FORCE=0
SKIP_SYNTAX="${SF_RELOAD_SKIP_SYNTAX:-0}"

for arg in "$@"; do
  case "$arg" in
    --force) FORCE=1 ;;
    --wait=*) MAX_WAIT="${arg#--wait=}" ;;
  esac
done

if [[ ! -d "/Volumes/WD_BLACK/System" ]]; then
  echo "❌ /Volumes/WD_BLACK/System is not mounted — refusing to start/write logs on internal SSD." >&2
  exit 1
fi

if [[ -f "/Volumes/WD_BLACK/System/Scripts/wd_black_env.sh" ]]; then
  # shellcheck source=/dev/null
  source /Volumes/WD_BLACK/System/Scripts/wd_black_env.sh
fi

# Acquire kernel-backed advisory flock on FD 9 (automatically released by kernel even on SIGKILL;
# zero stale-PID files, zero PID reuse, zero rm -rf races).
mkdir -p "$(dirname "$RELOAD_LOCK_FILE")"
exec 9>>"$RELOAD_LOCK_FILE"
if ! python3 -B -c "import fcntl, sys
try:
    fcntl.flock(9, fcntl.LOCK_EX | fcntl.LOCK_NB)
except BlockingIOError:
    sys.exit(1)
"; then
  echo "❌ Another Dashboard reload is already in progress (kernel flock held on ${RELOAD_LOCK_FILE})." >&2
  exit 1
fi

UID_NUM=$(id -u)
# Fail-closed launchd detection: NEVER silently fall back to direct mode if an active plist exists!
if ! HAS_LAUNCHD=$(python3 -B - "$BOOTSTRAP_ROOT" "$LAUNCHD_LABEL" "$LAUNCHD_PLIST" "$UID_NUM" <<'PY' 2>&1
import sys
boot_root, label, plist_p, uid_s = sys.argv[1:5]
sys.path[:0] = [boot_root + "/scripts", boot_root + "/dashboard"]
from dashboard_reload_guard import detect_launchd_service_state
st = detect_launchd_service_state(label=label, plist_path=plist_p, uid=int(uid_s))
print("1" if st["has_launchd"] else "0")
PY
); then
  echo "❌ Refusing reload: fail-closed launchd state detection failed: ${HAS_LAUNCHD}" >&2
  exec 9>&- 2>/dev/null || true
  exit 1
fi

# Resolve and validate authoritative service configuration BEFORE barrier creation, draining, or bootout!
# Single canonical resolver for SF_ROOT, PORT, FACTORY_DB, HEALTHZ_TOKEN_FILE, BARRIER_FILE, and executable,
# including parent-directory atomic-replace preflight for BOTH token and barrier paths.
if ! CONFIG_LINES=$(python3 -B - "$BOOTSTRAP_ROOT" "$HAS_LAUNCHD" "$LAUNCHD_PLIST" "$LAUNCHD_LABEL" "$REQ_SF_ROOT" "$REQ_PORT" "$REQ_FACTORY_DB" "$REQ_HEALTHZ_TOKEN_FILE" "$REQ_BARRIER_FILE" <<'PY' 2>&1
import sys
boot_root, has_ld, plist_p, label, r_root, r_port, r_db, r_tok, r_bar = sys.argv[1:10]
sys.path[:0] = [boot_root + "/scripts", boot_root + "/dashboard"]
from dashboard_reload_guard import resolve_launchd_service_config
cfg = resolve_launchd_service_config(
    has_launchd=(has_ld == "1"),
    plist_path=plist_p,
    expected_label=label,
    req_root=r_root,
    req_port=r_port,
    req_db=r_db,
    req_token=r_tok,
    req_barrier=r_bar,
)
print(cfg["sf_root"])
print(cfg["port"])
print(cfg["factory_db"])
print(cfg["healthz_token_file"])
print(cfg["barrier_file"])
PY
); then
  echo "❌ Refusing reload: authoritative service configuration check failed: ${CONFIG_LINES}" >&2
  exec 9>&- 2>/dev/null || true
  exit 1
fi

SF_ROOT=$(printf '%s\n' "$CONFIG_LINES" | sed -n '1p')
PORT=$(printf '%s\n' "$CONFIG_LINES" | sed -n '2p')
FACTORY_DB=$(printf '%s\n' "$CONFIG_LINES" | sed -n '3p')
HEALTHZ_TOKEN_FILE=$(printf '%s\n' "$CONFIG_LINES" | sed -n '4p')
BARRIER_FILE=$(printf '%s\n' "$CONFIG_LINES" | sed -n '5p')

if [[ -z "$SF_ROOT" || -z "$PORT" || -z "$FACTORY_DB" || -z "$HEALTHZ_TOKEN_FILE" || -z "$BARRIER_FILE" ]]; then
  echo "❌ Refusing reload: incomplete authoritative service configuration." >&2
  exec 9>&- 2>/dev/null || true
  exit 1
fi

echo "🔍 Clean committed worktree & authoritative DB pre-check..."
if [[ ! -f "$FACTORY_DB" ]]; then
  echo "❌ Refusing reload: FACTORY_DB missing or not a regular file at ${FACTORY_DB}." >&2
  exec 9>&- 2>/dev/null || true
  exit 1
fi
DIRTY_WT=$(git -C "$SF_ROOT" status --porcelain 2>&1) || {
  echo "❌ Cannot inspect git status in ${SF_ROOT}." >&2
  exec 9>&- 2>/dev/null || true
  exit 1
}
if [[ -n "$DIRTY_WT" ]]; then
  echo "❌ Refusing live reload from dirty git worktree (commit or clean first so build_sha matches running code):" >&2
  printf '%s\n' "$DIRTY_WT" | head -n 20 >&2
  exec 9>&- 2>/dev/null || true
  exit 1
fi
EXPECTED_SHA=$(git -C "$SF_ROOT" rev-parse HEAD 2>/dev/null || true)
if [[ -z "$EXPECTED_SHA" ]]; then
  echo "❌ Cannot determine expected git HEAD SHA in ${SF_ROOT}." >&2
  exec 9>&- 2>/dev/null || true
  exit 1
fi

if [[ "$SKIP_SYNTAX" != "1" ]]; then
  echo "🔍 Pre-deploy syntax verification..."
  python3 -m py_compile \
    "$SF_ROOT/dashboard/server.py" \
    "$SF_ROOT/dashboard/auth_store.py" \
    "$SF_ROOT/dashboard/ssrf_policy.py" \
    "$SF_ROOT/scripts/dashboard_reload_guard.py" \
    "$SF_ROOT/scripts/resource_scoring.py" \
    "$SF_ROOT/scripts/chrome_profiles.py" \
    "$SF_ROOT/shared/libs/chrome-manager/chrome_session.py" \
    "$SF_ROOT/shared/libs/web-qa/web_qa/cdp_driver.py" \
    "$SF_ROOT/dashboard/preview_browser.py" \
    "$SF_ROOT/dashboard/preview_router_store.py" \
    "$SF_ROOT/dashboard/workspace_api.py" \
    "$SF_ROOT/dashboard/tool_connectors.py" \
    "$SF_ROOT/dashboard/cli_adapters.py" \
    "$SF_ROOT/dashboard/mcp_servers/gmail_mcp.py" \
    "$SF_ROOT/dashboard/mcp_servers/google_workspace_mcp.py" \
    "$SF_ROOT/dashboard/mcp_servers/mcp_broker_bridge.py" \
    "$SF_ROOT/dashboard/control_plane/mcp_broker.py" \
    "$SF_ROOT/dashboard/adapters/http_agent_tools.py" \
    "$SF_ROOT/dashboard/adapters/http_provider.py" \
    "$SF_ROOT/dashboard/adapters/parsing.py" \
    "$SF_ROOT/dashboard/control_plane/resource_governor.py" \
    "$SF_ROOT/dashboard/control_plane/orchestrator.py" \
    "$SF_ROOT/dashboard/control_plane/retention.py" \
    "$SF_ROOT/dashboard/control_plane/routines.py" \
    "$SF_ROOT/dashboard/control_plane/autonomous_director.py" \
    "$SF_ROOT/dashboard/control_plane/deploy_coordinator.py" \
    "$SF_ROOT/dashboard/control_plane/docker_manager.py" \
    "$SF_ROOT/dashboard/control_plane/factory_self_optimizer.py" \
    "$SF_ROOT/dashboard/control_plane/kaizen_benchmark.py" \
    "$SF_ROOT/dashboard/control_plane/kaizen_pareto.py" \
    "$SF_ROOT/dashboard/control_plane/kaizen_workflows.py" \
    "$SF_ROOT/dashboard/control_plane/kaizen_proposals.py" \
    "$SF_ROOT/dashboard/control_plane/kaizen_governance.py" \
    "$SF_ROOT/dashboard/control_plane/knowledge_engine.py" \
    "$SF_ROOT/dashboard/control_plane/antigravity_miner.py" \
    "$SF_ROOT/scripts/sf_db_maintenance.py" \
    "$SF_ROOT/scripts/sf_kaizen_cli.py" \
    "$SF_ROOT/dashboard/control_plane/resource_policy.py" \
    "$SF_ROOT/dashboard/control_plane/project_labs.py" \
    "$SF_ROOT/dashboard/control_plane/github_scout.py" \
    "$SF_ROOT/dashboard/control_plane/resource_intelligence.py" \
    "$SF_ROOT/dashboard/control_plane/resource_components.py" \
    "$SF_ROOT/dashboard/control_plane/resource_actions.py" \
    "$SF_ROOT/dashboard/control_plane/resource_supply.py" \
    "$SF_ROOT/dashboard/control_plane/resource_trials.py" \
    "$SF_ROOT/dashboard/control_plane/resource_feedback.py" \
    "$SF_ROOT/dashboard/control_plane/mission_backend.py" \
    "$SF_ROOT/dashboard/control_plane/backend_competition.py" \
    "$SF_ROOT/dashboard/control_plane/backend_service.py" \
    "$SF_ROOT/dashboard/control_plane/backend_adapter.py" \
    "$SF_ROOT/dashboard/control_plane/backend_docker.py" \
    "$SF_ROOT/dashboard/control_plane/backend_sandbox.py" \
    "$SF_ROOT/dashboard/control_plane/mission_checks.py" \
    "$SF_ROOT/dashboard/control_plane/mission_pacing.py" \
    "$SF_ROOT/dashboard/control_plane/mission_engine.py" \
    "$SF_ROOT/dashboard/control_plane/mission_playbooks.py" \
    "$SF_ROOT/dashboard/control_plane/runtime.py" \
    "$SF_ROOT/dashboard/control_plane/telegram_agent.py" \
    "$SF_ROOT/dashboard/routes/control_plane.py"
  if command -v node >/dev/null 2>&1; then
    node --check "$SF_ROOT/dashboard/preview_router.mjs"
    node --check "$SF_ROOT/dashboard/static/mission-control.js"
    node --check "$SF_ROOT/dashboard/control_plane/resource_actions.mjs"
    node --check "$SF_ROOT/dashboard/static/resource-catalog.js"
    node --check "$SF_ROOT/dashboard/static/resource-intelligence.js"
    node --check "$SF_ROOT/dashboard/static/kaizen-control.js"
    node --check "$SF_ROOT/dashboard/static/control-plane-pages.js"
    node --check "$SF_ROOT/dashboard/static/agent-chat.js"
    node --check "$SF_ROOT/dashboard/static/tools-hub.js"
  fi
fi

# Snapshot verified Dashboard server PIDs + microsecond kernel start signatures BEFORE barrier/drain/bootout!
# Under launchd: fails closed if launchd is loaded without a verified server PID (unless --force AND state=="not running").
if ! OLD_TARGETS_JSON=$(python3 -B - "$SF_ROOT" "$HAS_LAUNCHD" "$LAUNCHD_LABEL" "$LAUNCHD_PLIST" "$FORCE" "$UID_NUM" <<'PY' 2>&1
import json, sys
sf_root, has_ld, label, plist_p, force_s, uid_s = sys.argv[1:7]
sys.path[:0] = [sf_root + "/scripts", sf_root + "/dashboard"]
from dashboard_reload_guard import snapshot_dashboard_server_targets
targets = snapshot_dashboard_server_targets(
    sf_root=sf_root,
    has_launchd=(has_ld == "1"),
    launchd_label=label,
    plist_path=plist_p,
    allow_stopped_cold_start=(force_s == "1"),
    uid=int(uid_s),
)
print(json.dumps(targets))
PY
); then
  echo "❌ Refusing reload: failed to verify Dashboard server PID identity before barrier/drain/stop: ${OLD_TARGETS_JSON}" >&2
  exec 9>&- 2>/dev/null || true
  exit 1
fi

OLD_PIDS=$(python3 -B - "$OLD_TARGETS_JSON" <<'PY'
import json, sys
targets = json.loads(sys.argv[1] or "[]")
print(" ".join(str(t["pid"]) for t in targets))
PY
)
unset BARRIER_TX_ID BARRIER_OWNER_TOKEN
BARRIER_TX_ID=""
BARRIER_OWNER_TOKEN=""
STOP_ATTEMPTED=0
DEPLOY_VERIFIED=0
LAST_RELOAD_ERROR=""

signal_verified_targets() {
  local sig_name="$1"
  python3 -B - "$SF_ROOT" "$OLD_TARGETS_JSON" "$sig_name" "$UID_NUM" <<'PY'
import json, signal, sys
sf_root, targets_raw, sig_name, uid_s = sys.argv[1:5]
sys.path[:0] = [sf_root + "/scripts", sf_root + "/dashboard"]
from dashboard_reload_guard import signal_verified_dashboard_targets
sig_num = signal.SIGKILL if sig_name == "KILL" else signal.SIGTERM
targets = json.loads(targets_raw or "[]")
signal_verified_dashboard_targets(targets, sf_root=sf_root, sig=sig_num, uid=int(uid_s))
PY
}

any_verified_target_alive() {
  python3 -B - "$SF_ROOT" "$OLD_TARGETS_JSON" "$UID_NUM" <<'PY'
import json, sys
sf_root, targets_raw, uid_s = sys.argv[1:4]
sys.path[:0] = [sf_root + "/scripts", sf_root + "/dashboard"]
from dashboard_reload_guard import is_dashboard_target_alive
targets = json.loads(targets_raw or "[]")
alive = [
    str(t["pid"])
    for t in targets
    if is_dashboard_target_alive(int(t["pid"]), str(t["start_sig"]), sf_root=sf_root, uid=int(uid_s))
]
if alive:
    print(" ".join(alive))
PY
}

cleanup_on_exit() {
  if [[ "$DEPLOY_VERIFIED" -eq 0 && -n "$BARRIER_TX_ID" && -n "$BARRIER_OWNER_TOKEN" ]]; then
    local old_alive=""
    old_alive=$(any_verified_target_alive || true)
    # Pass owner_token strictly over anonymous kernel pipe (bash builtin `printf` -> stdin), NEVER in argv, env, or temp file!
    printf '%s' "$BARRIER_OWNER_TOKEN" | python3 -B -c '
import sys
sf_root, barrier_p, tx_id, stop_att, old_alive, err_msg = sys.argv[1:7]
owner_tok = sys.stdin.read().strip()
sys.path[:0] = [sf_root + "/scripts", sf_root + "/dashboard"]
from dashboard_reload_guard import abort_or_fail_deploy_barrier
abort_or_fail_deploy_barrier(
    barrier_p,
    tx_id=tx_id,
    owner_token=owner_tok,
    stop_attempted=(stop_att == "1"),
    old_server_still_alive=bool(old_alive.strip()),
    error=err_msg,
)
' "$SF_ROOT" "$BARRIER_FILE" "$BARRIER_TX_ID" "$STOP_ATTEMPTED" "$old_alive" "${LAST_RELOAD_ERROR:-reload_failed_or_interrupted}" >/dev/null 2>&1 || true
  fi
  exec 9>&- 2>/dev/null || true
}
trap cleanup_on_exit EXIT
trap 'LAST_RELOAD_ERROR="interrupted_sigint"; exit 130' INT
trap 'LAST_RELOAD_ERROR="terminated_sigterm"; exit 143' TERM

if [[ -n "$OLD_PIDS" && "$FORCE" -eq 0 ]]; then
  # Broadcast or adopt verifier-gated Factory-wide deploy barrier with unique tx_id & owner_token!
  if ! BARRIER_LINES=$(python3 -B - "$SF_ROOT" "$BARRIER_FILE" "$EXPECTED_SHA" <<'PY' 2>&1
import sys
sf_root, barrier_p, sha = sys.argv[1:4]
sys.path[:0] = [sf_root + "/scripts", sf_root + "/dashboard"]
from dashboard_reload_guard import acquire_or_validate_deploy_barrier
res = acquire_or_validate_deploy_barrier(barrier_p, target_sha=sha)
print("adopted" if res.get("adopted") else "wrote")
print(res["tx_id"])
print(res["owner_token"])
PY
  ); then
    echo "❌ Refusing reload: failed to create & verify deploy barrier at ${BARRIER_FILE}: ${BARRIER_LINES}" >&2
    exit 1
  fi
  BARRIER_MODE=$(printf '%s\n' "$BARRIER_LINES" | sed -n '1p')
  BARRIER_TX_ID=$(printf '%s\n' "$BARRIER_LINES" | sed -n '2p')
  BARRIER_OWNER_TOKEN=$(printf '%s\n' "$BARRIER_LINES" | sed -n '3p')
  if [[ -z "$BARRIER_TX_ID" || -z "$BARRIER_OWNER_TOKEN" ]]; then
    echo "❌ Refusing reload: incomplete barrier transaction identity returned." >&2
    exit 1
  fi
  if [[ "$BARRIER_MODE" == "wrote" ]]; then
    echo "🚦 Đã báo tín hiệu hẹn Deploy tới toàn bộ các bên (tx=${BARRIER_TX_ID}) — đợi hoàn thành các lượt đang chạy..."
  else
    echo "🚦 Đã xác thực & nhận bàn giao deploy barrier từ DeployCoordinator (tx=${BARRIER_TX_ID}, sha=${EXPECTED_SHA:0:12}) — đợi chốt xong..."
  fi
  START_TS=$(date +%s)
  IDLE_STREAK=0
  while true; do
    BUSY=""
    for pid in $OLD_PIDS; do
      # launchctl kickstart -k would interrupt a preview before Browser.close can flush it.
      if pgrep -P "$pid" -f -- '--user-data-dir=/Volumes/WD_BLACK/System/(Chrome_Profiles|Temp)/sf-preview-' >/dev/null; then
        BUSY="Chrome preview active"
        break
      fi
      # The shared Chrome MCP is a long-lived dashboard child, not an active
      # user turn. Ignore it while still draining real agent/build processes.
      CHILDREN=""
      for child_pid in $(pgrep -P "$pid" 2>/dev/null || true); do
        child_comm=$(ps -o comm= -p "$child_pid" 2>/dev/null | tr -d ' ' || true)
        [[ "$child_comm" == "chrome-devtools-mcp" ]] && continue
        if printf '%s' "$child_comm" | grep -Eiq "agy|codex|claude|next|playwright|node|git|pytest"; then
          CHILDREN+="${child_pid} ${child_comm};"
        fi
      done
      if [[ -n "$CHILDREN" ]]; then
        BUSY="child_procs: $(echo "$CHILDREN" | tr '\n' '; ')"
        break
      fi
    done
    if [[ -z "$BUSY" ]]; then
      DB_BUSY=$(python3 -B - "$FACTORY_DB" "$SF_ROOT" "$OLD_PIDS" <<'PY' || echo "cannot verify active work"
import sqlite3, sys
p, root, pids = sys.argv[1:]
sys.path[:0] = [root+"/scripts",root+"/dashboard"]
from dashboard_reload_guard import blocking_leases
try:
    conn = sqlite3.connect(f"file:{p}?mode=ro", uri=True, timeout=2.0)
    parts = []
    kc = conn.execute("SELECT COUNT(*) FROM kaizen_cycles WHERE status = 'running'").fetchone()[0]
    if kc > 0:
        parts.append(f"kaizen_cycles={kc}")
    cj = conn.execute("SELECT COUNT(*) FROM chat_jobs WHERE status IN ('running', 'cancelling')").fetchone()[0]
    if cj > 0:
        parts.append(f"chat_jobs={cj}")
    el = blocking_leases(conn, {int(pid) for pid in pids.split()}, root)
    if el > 0:
        parts.append(f"factory_execution_leases={el}")
    runs = conn.execute("SELECT COUNT(*) FROM runs WHERE execution_status IN ('claimed','starting','running')").fetchone()[0]
    if runs:
        parts.append(f"runs={runs}")
    if parts:
        print(", ".join(parts))
except sqlite3.Error as exc:
    print(f"database check unavailable ({type(exc).__name__})")
PY
)
      if [[ -n "$DB_BUSY" ]]; then
        BUSY="db_active: $DB_BUSY"
      fi
    fi
    if [[ -z "$BUSY" ]]; then
      FD_CHECK_OUT=$(python3 -B - "$FACTORY_DB" "$SF_ROOT" "$OLD_PIDS" <<'PY'
import sys
db_path, sf_root, old_pids_raw = sys.argv[1:4]
sys.path[:0] = [sf_root + "/scripts", sf_root + "/dashboard"]
from dashboard_reload_guard import inspect_db_open_pids
excl = {int(x) for x in old_pids_raw.split() if x.isdigit()}
holders = inspect_db_open_pids(db_path, exclude_pids=excl)
if holders:
    print(" ".join(str(p) for p in holders))
PY
      ) && FD_CHECK_RC=0 || FD_CHECK_RC=$?
      if [[ "$FD_CHECK_RC" -ne 0 ]]; then
        echo "❌ Fail-closed DB FD inspection failed: ${FD_CHECK_OUT}" >&2
        exit 1
      fi
      if [[ -n "$FD_CHECK_OUT" ]]; then
        BUSY="external_db_fds: ${FD_CHECK_OUT}"
      fi
    fi
    if [[ -z "$BUSY" ]]; then
      IDLE_STREAK=$((IDLE_STREAK + 1))
      # Require 2 consecutive idle checks (2s) so Builder->Critic transitions never race a reload
      if [[ "$IDLE_STREAK" -ge 2 ]]; then
        break
      fi
    else
      IDLE_STREAK=0
    fi
    NOW_TS=$(date +%s)
    ELAPSED=$((NOW_TS - START_TS))
    if [[ "$ELAPSED" -ge "$MAX_WAIT" ]]; then
      LAST_RELOAD_ERROR="drain_timeout"
      echo "⚠️ Timeout (${MAX_WAIT}s) waiting for active jobs to finish. Re-run with --force to reload immediately." >&2
      echo "$BUSY" >&2
      exit 2
    fi
    if (( ELAPSED % 15 == 0 )); then
      echo "⏳ Đang chờ các vòng đang chạy chốt xong trước khi cùng Deploy (${ELAPSED}s/${MAX_WAIT}s) [${BUSY}]..."
    fi
    sleep 1
  done
  # Keep abort cleanup armed until the replacement listener is healthy.
fi

wait_for_full_db_quiescence() {
  local wait_sec="${1:-15}"
  if [[ ! -f "$FACTORY_DB" ]]; then
    echo "❌ Fail-closed DB quiescence check failed: FACTORY_DB missing at ${FACTORY_DB}." >&2
    return 1
  fi
  local i
  for ((i=1; i<=wait_sec; i++)); do
    local alive
    alive=$(any_verified_target_alive || true)
    if [[ -n "$alive" ]]; then
      sleep 1
      continue
    fi
    local holders_out holders_rc
    holders_out=$(python3 -B - "$FACTORY_DB" "$SF_ROOT" <<'PY'
import sys
db_path, sf_root = sys.argv[1:3]
sys.path[:0] = [sf_root + "/scripts", sf_root + "/dashboard"]
from dashboard_reload_guard import inspect_db_open_pids, probe_maint_lock_free
if not probe_maint_lock_free(db_path):
    print("maint_lock_busy")
    sys.exit(0)
holders = inspect_db_open_pids(db_path, exclude_pids=None)
if holders:
    print(" ".join(str(p) for p in holders))
PY
    ) && holders_rc=0 || holders_rc=$?
    if [[ "$holders_rc" -ne 0 ]]; then
      echo "❌ Fail-closed post-stop DB FD inspection failed: ${holders_out}" >&2
      return 1
    fi
    if [[ -n "$holders_out" ]]; then
      sleep 1
      continue
    fi
    return 0
  done
  echo "❌ Timeout waiting for old PIDs (${OLD_PIDS:-none}) and DB/WAL/SHM file descriptors to close." >&2
  return 1
}

QUIESCE_WAIT="${SF_RELOAD_QUIESCE_SECONDS:-15}"
if [[ "$HAS_LAUNCHD" -eq 1 ]]; then
  echo "🔄 Stopping launchd service ${LAUNCHD_LABEL} for clean DB quiescence..."
  STOP_ATTEMPTED=1
  launchctl bootout "gui/${UID_NUM}/${LAUNCHD_LABEL}" 2>/dev/null || true
  if ! wait_for_full_db_quiescence "$QUIESCE_WAIT"; then
    LAST_RELOAD_ERROR="db_quiescence_timeout_after_bootout"
    echo "⚠️ Re-bootstrapping ${LAUNCHD_LABEL} after quiescence failure..." >&2
    if ! launchctl bootstrap "gui/${UID_NUM}" "$LAUNCHD_PLIST" 2>/dev/null; then
      sleep 1
      if ! launchctl bootstrap "gui/${UID_NUM}" "$LAUNCHD_PLIST"; then
        LAST_RELOAD_ERROR="recovery_bootstrap_failed_after_quiescence_timeout"
        echo "❌ CRITICAL: Recovery bootstrap FAILED after quiescence timeout; service ${LAUNCHD_LABEL} is STOPPED." >&2
        exit 1
      fi
    fi
    if ! launchctl print "gui/${UID_NUM}/${LAUNCHD_LABEL}" >/dev/null 2>&1; then
      LAST_RELOAD_ERROR="recovery_bootstrap_unverified_after_quiescence_timeout"
      echo "❌ CRITICAL: Recovery bootstrap completed but launchctl print failed; service ${LAUNCHD_LABEL} state unverified." >&2
      exit 1
    fi
    echo "ℹ️ Recovery bootstrap verified (${LAUNCHD_LABEL} reloaded); aborting deploy due to DB quiescence failure (barrier preserved in failed state for operator review)." >&2
    exit 1
  fi
  echo "🚀 Bootstrapping launchd service ${LAUNCHD_LABEL} (gui/${UID_NUM})..."
  if ! launchctl bootstrap "gui/${UID_NUM}" "$LAUNCHD_PLIST" 2>/dev/null; then
    sleep 1
    if ! launchctl bootstrap "gui/${UID_NUM}" "$LAUNCHD_PLIST"; then
      LAST_RELOAD_ERROR="launchctl_bootstrap_failed_after_bootout"
      echo "❌ CRITICAL: launchctl bootstrap failed for ${LAUNCHD_LABEL} after bootout; service may be stopped. Inspect ${LAUNCHD_PLIST}." >&2
      exit 1
    fi
  fi
else
  if [[ -n "$OLD_PIDS" ]]; then
    echo "🔄 Gracefully stopping existing dashboard server (PID: $OLD_PIDS)..."
    STOP_ATTEMPTED=1
    if ! SIG_ERR=$(signal_verified_targets TERM 2>&1); then
      LAST_RELOAD_ERROR="sigterm_refused_pid_identity_change"
      echo "❌ Refusing SIGTERM due to PID identity change/reuse: ${SIG_ERR}" >&2
      exit 1
    fi
    for _ in 1 2 3 4 5 6 7 8 9 10; do
      STILL=$(any_verified_target_alive || true)
      [[ -z "$STILL" ]] && break
      sleep 1
    done
    STILL=$(any_verified_target_alive || true)
    if [[ -n "$STILL" ]]; then
      echo "⚠️ Force stopping unresponsive verified PID(s): $STILL"
      if ! SIG_ERR=$(signal_verified_targets KILL 2>&1); then
        LAST_RELOAD_ERROR="sigkill_refused_pid_identity_change"
        echo "❌ Refusing SIGKILL due to PID identity change/reuse: ${SIG_ERR}" >&2
        exit 1
      fi
      sleep 1
    fi
  fi
  if ! wait_for_full_db_quiescence "$QUIESCE_WAIT"; then
    LAST_RELOAD_ERROR="db_quiescence_timeout_direct"
    exit 1
  fi

  LOG_FILE="${SF_DASHBOARD_LOG_FILE:-/Volumes/WD_BLACK/System/Logs/sf-dashboard.log}"
  mkdir -p "$(dirname "$LOG_FILE")"

  echo "🚀 Starting SoftwareFactory Dashboard on http://127.0.0.1:${PORT} (log: ${LOG_FILE})..."
  nohup env \
    SF_ROOT="$SF_ROOT" \
    SF_DASHBOARD_PORT="$PORT" \
    SF_FACTORY_DB="$FACTORY_DB" \
    SF_DB_PATH="$FACTORY_DB" \
    SF_HEALTHZ_TOKEN_FILE="$HEALTHZ_TOKEN_FILE" \
    SF_DEPLOY_BARRIER_FILE="$BARRIER_FILE" \
    python3 -u "$SF_ROOT/dashboard/server.py" >> "$LOG_FILE" 2>&1 9>&- &
fi

for _ in 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16 17 18 19 20; do
  LIVE_PID=$(/usr/sbin/lsof -nP -iTCP:"$PORT" -sTCP:LISTEN -t 2>/dev/null | head -n 1 || true)
  if [[ -z "$LIVE_PID" ]] || grep -qx "$LIVE_PID" <<< "$OLD_PIDS"; then
    sleep 1
    continue
  fi
  if ! LIVE_START_SIG=$(python3 -B - "$SF_ROOT" "$LIVE_PID" "$UID_NUM" <<'PY' 2>/dev/null
import sys
sf_root, pid_s, uid_s = sys.argv[1:4]
sys.path[:0] = [sf_root + "/scripts", sf_root + "/dashboard"]
from control_plane.run_shim import get_process_start_sig
from dashboard_reload_guard import verify_dashboard_server_pid
pid = int(pid_s)
if not verify_dashboard_server_pid(pid, sf_root=sf_root, uid=int(uid_s)):
    sys.exit(1)
sig = get_process_start_sig(pid)
if not sig:
    sys.exit(1)
print(sig)
PY
  ); then
    sleep 1
    continue
  fi
  HZ_TOK=""
  if [[ -f "$HEALTHZ_TOKEN_FILE" ]]; then
    TOK_LINE=$(cat "$HEALTHZ_TOKEN_FILE" 2>/dev/null || true)
    if [[ "$TOK_LINE" == "${LIVE_PID}:"* ]]; then
      HZ_TOK="${TOK_LINE#*:}"
    fi
  fi
  if [[ -z "$HZ_TOK" ]]; then
    sleep 1
    continue
  fi
  HEALTH_BODY=$(curl -s --max-time 2 -H "X-SF-Healthz-Token: ${HZ_TOK}" -w "\n%{http_code}" "http://127.0.0.1:${PORT}/api/healthz" || printf '\n000')
  HTTP_CODE=$(printf '%s' "$HEALTH_BODY" | tail -n 1)
  HEALTH_JSON=$(printf '%s' "$HEALTH_BODY" | sed '$d')
  if [[ "$HTTP_CODE" == "000" ]]; then
    sleep 1
    continue
  fi
  VERIFY_OUT=$(python3 -B - "$FACTORY_DB" "$SF_ROOT" "$HTTP_CODE" "$EXPECTED_SHA" "$LIVE_PID" "$HEALTH_JSON" <<'PY'
import sys
db_path, sf_root, http_code, expected_sha, live_pid, health_raw = sys.argv[1:7]
sys.path[:0] = [sf_root + "/scripts", sf_root + "/dashboard"]
from dashboard_reload_guard import verify_post_reload_health
res = verify_post_reload_health(
    int(http_code),
    health_raw,
    expected_sha=expected_sha,
    live_pid=int(live_pid),
    db_path=db_path,
)
if res.get("ok"):
    print(f"OK sha={res['build_sha'][:12]} schema={res['schema_version']} epoch={res['schema_epoch']} integrity={res['integrity']}")
    sys.exit(0)
print(res.get("error") or "verification failed")
sys.exit(2 if res.get("retryable") else 1)
PY
  ) && VERIFY_RC=0 || VERIFY_RC=$?
  if [[ "$VERIFY_RC" -eq 2 ]]; then
    sleep 1
    continue
  fi
  if [[ "$VERIFY_RC" -ne 0 ]]; then
    LAST_RELOAD_ERROR="post_reload_healthz_failed:${VERIFY_OUT}"
    echo "❌ CRITICAL: Post-reload fail-closed verification failed (PID=${LIVE_PID:-none}, service=${LAUNCHD_LABEL} may be running unhealthy): ${VERIFY_OUT}" >&2
    echo "   Inspect: launchctl print gui/${UID_NUM}/${LAUNCHD_LABEL} and /Volumes/WD_BLACK/System/Logs/sf-dashboard.log" >&2
    exit 1
  fi
  if [[ -n "$BARRIER_TX_ID" && -n "$BARRIER_OWNER_TOKEN" ]]; then
    # Pass owner_token strictly over anonymous kernel pipe (bash builtin `printf` -> stdin), NEVER in argv, env, or temp file!
    if ! REL_ERR=$(printf '%s' "$BARRIER_OWNER_TOKEN" | python3 -B -c '
import sys
sf_root, barrier_p, tx_id, sha, pid_s, start_sig, uid_s = sys.argv[1:8]
owner_tok = sys.stdin.read().strip()
sys.path[:0] = [sf_root + "/scripts", sf_root + "/dashboard"]
from dashboard_reload_guard import release_deploy_barrier
release_deploy_barrier(
    barrier_p,
    tx_id=tx_id,
    owner_token=owner_tok,
    deployed_sha=sha,
    live_pid=int(pid_s),
    live_start_sig=start_sig,
    sf_root=sf_root,
    uid=int(uid_s),
)
' "$SF_ROOT" "$BARRIER_FILE" "$BARRIER_TX_ID" "$EXPECTED_SHA" "$LIVE_PID" "$LIVE_START_SIG" "$UID_NUM" 2>&1); then
      LAST_RELOAD_ERROR="barrier_release_failed:${REL_ERR}"
      echo "❌ CRITICAL: Dashboard passed /api/healthz (PID=${LIVE_PID}) but barrier release failed: ${REL_ERR}" >&2
      exit 1
    fi
  fi
  DEPLOY_VERIFIED=1
  echo "✅ SoftwareFactory Dashboard deployed & verified (PID: ${LIVE_PID}, HTTP 200, ${VERIFY_OUT})"
  exit 0
done

LAST_RELOAD_ERROR="post_reload_healthz_timeout"
echo "❌ CRITICAL: Dashboard did not pass fail-closed /api/healthz verification on port ${PORT} (last_pid=${LIVE_PID:-none}, service=${LAUNCHD_LABEL} may be unhealthy/starting). Check /Volumes/WD_BLACK/System/Logs/sf-dashboard.log." >&2
exit 1
