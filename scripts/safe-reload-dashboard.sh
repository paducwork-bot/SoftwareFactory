#!/usr/bin/env bash
# Safe Timed Deploy / Graceful Reload for SoftwareFactory Dashboard & Control Plane.
# Waits until no active agent/mission/preview child processes are mid-turn (unless --force),
# verifies Python & JS syntax before stopping the old process, restarts on WD_BLACK logs,
# and confirms the HTTP listener is healthy.
set -euo pipefail

SF_ROOT="${SF_ROOT:-/Volumes/WD_BLACK/Documents/SoftwareFactory}"
PORT="${SF_DASHBOARD_PORT:-3456}"
MAX_WAIT="${SF_RELOAD_MAX_WAIT_SECONDS:-600}"
FORCE=0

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

OLD_PIDS=$(pgrep -f "Python.*dashboard/server\.py|python.*dashboard/server\.py" || true)
BARRIER_FILE="/Volumes/WD_BLACK/System/Temp/sf-deploy-barrier.json"
WROTE_BARRIER=0

cleanup_barrier_on_abort() {
  if [[ "$WROTE_BARRIER" -eq 1 && -f "$BARRIER_FILE" ]]; then
    python3 - "$BARRIER_FILE" <<'PY' >/dev/null 2>&1 || true
import json, sys, os
from datetime import datetime, timezone
p = sys.argv[1]
try:
    cur = json.loads(open(p).read())
    if cur.get("requested_by") == "safe_reload_cli":
        cur["status"] = "idle"
        cur["updated_at"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        tmp = p + ".tmp"
        open(tmp, "w").write(json.dumps(cur, indent=2))
        os.replace(tmp, p)
except Exception:
    pass
PY
  fi
}

if [[ -n "$OLD_PIDS" && "$FORCE" -eq 0 ]]; then
  # Broadcast Factory-wide deploy drain barrier so Kaizen, Missions, Chat & Scout finish current turns & stop starting new ones!
  if [[ ! -f "$BARRIER_FILE" ]] || ! grep -q '"status": *"draining"\|"status": *"deploying"' "$BARRIER_FILE" 2>/dev/null; then
    python3 - "$BARRIER_FILE" "$SF_ROOT" <<'PY' >/dev/null 2>&1 || true
import json, sys, os, subprocess
from datetime import datetime, timezone
p, root = sys.argv[1], sys.argv[2]
sha = ""
try:
    sha = subprocess.check_output(["git", "-C", root, "rev-parse", "HEAD"], text=True, timeout=5).strip()
except Exception:
    pass
now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
os.makedirs(os.path.dirname(p), exist_ok=True)
payload = {
    # The CLI owns this local restart. The scheduler must only wait, never
    # claim the barrier and trigger a second deploy or a Git push.
    "status": "deploying",
    "target_sha": sha,
    "sync_target": "local",
    "requested_by": "safe_reload_cli",
    "reason": "Coordinated graceful deploy via safe-reload-dashboard.sh",
    "parties_notified": ["kaizen_director", "mission_engine", "github_scout", "chat_jobs"],
    "requested_at": now,
    "updated_at": now,
}
tmp = p + ".tmp"
open(tmp, "w").write(json.dumps(payload, indent=2))
os.replace(tmp, p)
PY
    WROTE_BARRIER=1
    trap cleanup_barrier_on_abort EXIT INT TERM
    echo "🚦 Đã báo tín hiệu hẹn Deploy tới toàn bộ các bên (Kaizen / Missions / Chat / Scout) — đợi hoàn thành các lượt đang chạy..."
  fi
  START_TS=$(date +%s)
  IDLE_STREAK=0
  FACTORY_DB="${SF_FACTORY_DB:-/Volumes/WD_BLACK/System/SoftwareFactory/factory.db}"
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

LAUNCHD_LABEL="com.softwarefactory.dashboard"
UID_NUM=$(id -u)
HAS_LAUNCHD=0
if launchctl print "gui/${UID_NUM}/${LAUNCHD_LABEL}" >/dev/null 2>&1; then
  HAS_LAUNCHD=1
fi

if [[ "$HAS_LAUNCHD" -eq 1 ]]; then
  echo "🔄 Reloading launchd service ${LAUNCHD_LABEL} (gui/${UID_NUM})..."
  launchctl kickstart -k "gui/${UID_NUM}/${LAUNCHD_LABEL}"
else
  if [[ -n "$OLD_PIDS" ]]; then
    echo "🔄 Gracefully stopping existing dashboard server (PID: $OLD_PIDS)..."
    for pid in $OLD_PIDS; do
      kill -TERM "$pid" 2>/dev/null || true
    done
    for _ in 1 2 3 4 5 6 7 8 9 10; do
      STILL=$(pgrep -f "Python.*dashboard/server\.py|python.*dashboard/server\.py" || true)
      [[ -z "$STILL" ]] && break
      sleep 1
    done
    STILL=$(pgrep -f "Python.*dashboard/server\.py|python.*dashboard/server\.py" || true)
    if [[ -n "$STILL" ]]; then
      echo "⚠️ Force stopping unresponsive PID(s): $STILL"
      kill -KILL $STILL 2>/dev/null || true
      sleep 1
    fi
  fi

  LOG_DIR="/Volumes/WD_BLACK/System/Logs"
  mkdir -p "$LOG_DIR"
  LOG_FILE="$LOG_DIR/sf-dashboard.log"

  echo "🚀 Starting SoftwareFactory Dashboard on http://127.0.0.1:${PORT} (log: ${LOG_FILE})..."
  nohup env SF_ROOT="$SF_ROOT" SF_DASHBOARD_PORT="$PORT" python3 -u "$SF_ROOT/dashboard/server.py" >> "$LOG_FILE" 2>&1 &
fi

for _ in 1 2 3 4 5 6 7 8 9 10; do
  HTTP_CODE=$(curl -s -o /dev/null -w "%{http_code}" --max-time 2 "http://127.0.0.1:${PORT}/api/health" || echo "000")
  if [[ "$HTTP_CODE" == "200" || "$HTTP_CODE" == "401" ]]; then
    LIVE_PID=$(lsof -nP -iTCP:"$PORT" -sTCP:LISTEN -t 2>/dev/null | head -n 1 || true)
    if [[ -z "$LIVE_PID" ]] || grep -qx "$LIVE_PID" <<< "$OLD_PIDS" ||
       ! ps -p "$LIVE_PID" -o command= | grep -q 'dashboard/server\.py'; then
      sleep 1
      continue
    fi
    WROTE_BARRIER=0
    trap - EXIT INT TERM
    echo "✅ SoftwareFactory Dashboard deployed & listening (PID: ${LIVE_PID}, HTTP ${HTTP_CODE})"
    exit 0
  fi
  sleep 1
done

echo "❌ Dashboard did not become ready on port ${PORT}. Check /Volumes/WD_BLACK/System/Logs/sf-dashboard.log." >&2
exit 1
