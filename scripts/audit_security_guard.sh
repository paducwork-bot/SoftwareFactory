#!/usr/bin/env bash
# ============================================================
# SoftwareFactory & Mac mini M4 — Security Audit Guard (`sf security`)
# ============================================================
# Distinguishes strictly between:
#   PASS       - Verified and compliant
#   FAIL       - Confirmed security violation
#   WARN       - Residual risk requiring operator review
#   UNVERIFIED - Missing privileges/tooling/evidence (NEVER converted to PASS)
# ============================================================
set -uo pipefail

SF_ROOT="${SF_ROOT:-/Volumes/WD_BLACK/Documents/SoftwareFactory}"
AUTH_DIR="${SF_AUTH_DIR:-/Volumes/WD_BLACK/System/SoftwareFactory/auth}"
PORT="${SF_DASHBOARD_PORT:-3456}"
PREVIEW_PORT="${SF_PREVIEW_PORT:-3457}"
PREVIEW_ROUTER_PORT="${SF_PREVIEW_ROUTER_PORT:-3458}"

JSON_MODE=0
CHECK_REMOTE=0
STRICT_MODE=0

for arg in "$@"; do
  case "$arg" in
    --json) JSON_MODE=1 ;;
    --check-remote) CHECK_REMOTE=1 ;;
    --strict) STRICT_MODE=1 ;;
    -h|--help)
      cat <<'EOF'
Usage: sf security [--json] [--check-remote] [--strict]
  --json          Emit structured JSON report
  --check-remote  Also probe public Cloudflare admin domains for Access protection
  --strict        Exit non-zero on WARN or UNVERIFIED in addition to FAIL
EOF
      exit 0
      ;;
  esac
done

PASS_CNT=0
FAIL_CNT=0
WARN_CNT=0
UNVER_CNT=0
CHECKS_TSV="$(mktemp "${TMPDIR:-/Volumes/WD_BLACK/System/Temp}/sf-sec-audit.XXXXXX" 2>/dev/null || mktemp "/tmp/sf-sec-audit.XXXXXX")"
trap 'rm -f "$CHECKS_TSV"' EXIT

_record() {
  local cat="$1" status="$2" title="$3" detail="$4"
  detail="${detail//$'\n'/ }"
  detail="${detail//$'\t'/ }"
  case "$status" in
    PASS)       PASS_CNT=$((PASS_CNT + 1)) ;;
    FAIL)       FAIL_CNT=$((FAIL_CNT + 1)) ;;
    WARN)       WARN_CNT=$((WARN_CNT + 1)) ;;
    UNVERIFIED) UNVER_CNT=$((UNVER_CNT + 1)) ;;
  esac
  printf '%s\t%s\t%s\t%s\n' "$cat" "$status" "$title" "$detail" >> "$CHECKS_TSV"
  if [[ "$JSON_MODE" -eq 0 ]]; then
    local icon color reset='\033[0m'
    case "$status" in
      PASS)       icon="✓"; color='\033[0;32m' ;;
      FAIL)       icon="✗"; color='\033[0;31m' ;;
      WARN)       icon="⚠"; color='\033[0;33m' ;;
      UNVERIFIED) icon="?"; color='\033[0;36m' ;;
    esac
    printf "  ${color}[%-10s] %s${reset} %-44s %s\n" "$status" "$icon" "$title" "$detail"
  fi
}

_section() {
  if [[ "$JSON_MODE" -eq 0 ]]; then
    printf "\n\033[1m%s\033[0m\n" "$1"
  fi
}

_check_mode() {
  local cat="$1" path="$2" expected="$3" label="$4"
  if [[ ! -e "$path" ]]; then
    _record "$cat" "UNVERIFIED" "$label" "missing: $path"
    return
  fi
  local mode
  mode="$(stat -f '%Lp' "$path" 2>/dev/null || echo '')"
  if [[ -z "$mode" ]]; then
    _record "$cat" "UNVERIFIED" "$label" "unable to stat $path"
  elif [[ "$mode" == "$expected" || ( "$expected" == "600" && "$mode" == "400" ) ]]; then
    _record "$cat" "PASS" "$label" "mode=$mode"
  else
    _record "$cat" "FAIL" "$label" "mode=$mode (expected $expected) on $path"
  fi
}

if [[ "$JSON_MODE" -eq 0 ]]; then
  printf "\033[1m\033[0;36m🛡️  SoftwareFactory & Mac mini M4 — Security Audit Guard\033[0m\n"
  printf "    Root: %s\n" "$SF_ROOT"
fi

# ── 1. Network & macOS Host ───────────────────────────────────
_section "1. Network & macOS Host"
FW_BIN="/usr/libexec/ApplicationFirewall/socketfilterfw"
if [[ -x "$FW_BIN" ]]; then
  fw_state="$("$FW_BIN" --getglobalstate 2>&1 || true)"
  if echo "$fw_state" | grep -qiE "enabled|State = 1|State = 2"; then
    _record "network" "PASS" "macOS Application Firewall" "$fw_state"
  else
    _record "network" "FAIL" "macOS Application Firewall" "$fw_state"
  fi
  stealth_state="$("$FW_BIN" --getstealthmode 2>&1 || true)"
  if echo "$stealth_state" | grep -qiE "on|enabled"; then
    _record "network" "PASS" "Firewall Stealth Mode" "$stealth_state"
  else
    _record "network" "WARN" "Firewall Stealth Mode" "$stealth_state"
  fi
else
  _record "network" "UNVERIFIED" "macOS Application Firewall" "socketfilterfw not found"
fi

r9_listen="$(lsof -nP -iTCP:20128 -sTCP:LISTEN 2>/dev/null || true)"
if [[ -z "$r9_listen" ]]; then
  _record "network" "UNVERIFIED" "9router (:20128) listener" "not listening"
elif echo "$r9_listen" | grep -q "127.0.0.1:20128"; then
  _record "network" "PASS" "9router (:20128) loopback-only" "127.0.0.1:20128"
else
  _record "network" "FAIL" "9router (:20128) loopback-only" "exposed on non-loopback interface"
fi

pr_listen="$(lsof -nP -iTCP:"$PREVIEW_ROUTER_PORT" -sTCP:LISTEN 2>/dev/null || true)"
if [[ -z "$pr_listen" ]]; then
  _record "network" "UNVERIFIED" "Preview Router (:${PREVIEW_ROUTER_PORT}) listener" "not listening"
elif echo "$pr_listen" | tail -n +2 | grep -qvE "(127\.0\.0\.1|\[::1\]):${PREVIEW_ROUTER_PORT}"; then
  _record "network" "FAIL" "Preview Router (:${PREVIEW_ROUTER_PORT}) loopback-only" "exposed on non-loopback interface"
elif echo "$pr_listen" | grep -qE "(127\.0\.0\.1|\[::1\]):${PREVIEW_ROUTER_PORT}"; then
  _record "network" "PASS" "Preview Router (:${PREVIEW_ROUTER_PORT}) loopback-only" "127.0.0.1:${PREVIEW_ROUTER_PORT}"
else
  _record "network" "FAIL" "Preview Router (:${PREVIEW_ROUTER_PORT}) loopback-only" "exposed on non-loopback interface"
fi

smb_out="$(sharing -l 2>/dev/null || true)"
if [[ -z "$smb_out" ]]; then
  _record "network" "PASS" "SMB shares" "no SMB share points"
else
  if echo "$smb_out" | grep -q "/Volumes/WD_BLACK"; then
    _record "network" "FAIL" "SMB WD_BLACK share disabled" "/Volumes/WD_BLACK is exported via SMB!"
  else
    _record "network" "PASS" "SMB WD_BLACK share disabled" "WD_BLACK not shared"
  fi
  if echo "$smb_out" | grep -qiE "guest access:[[:space:]]*1"; then
    _record "network" "FAIL" "SMB guest access disabled" "guest access enabled on a share"
  else
    _record "network" "PASS" "SMB guest access disabled" "guest access=0 on all shares"
  fi
fi

if [[ -f "/etc/ssh/sshd_config.d/99-hardening.conf" ]]; then
  ssh_cfg="$(cat /etc/ssh/sshd_config.d/99-hardening.conf 2>/dev/null || true)"
  if echo "$ssh_cfg" | grep -qi "^PasswordAuthentication no" && echo "$ssh_cfg" | grep -qi "^PermitRootLogin no"; then
    if [[ "$(id -u)" -eq 0 ]]; then
      live_ssh="$(sshd -T 2>/dev/null | grep -iE "^(passwordauthentication|permitrootlogin) " | tr '\n' '; ')"
      _record "network" "PASS" "SSH key-only hardening" "99-hardening.conf + live: $live_ssh"
    else
      _record "network" "PASS" "SSH hardening config present" "99-hardening.conf verified (run with sudo to also check live sshd -T)"
    fi
  else
    _record "network" "FAIL" "SSH hardening config" "missing PasswordAuthentication no or PermitRootLogin no"
  fi
else
  _record "network" "WARN" "SSH hardening config" "/etc/ssh/sshd_config.d/99-hardening.conf not found"
fi

wild_listeners="$(lsof -nP -iTCP -sTCP:LISTEN 2>/dev/null | grep -E "\*:" | grep -vE "^(rapportd|ControlCe|sharingd|AirPlayXP)" || true)"
if [[ -z "$wild_listeners" ]]; then
  _record "network" "PASS" "No unexpected wildcard (*:port) listeners" "clean"
else
  first_w="$(echo "$wild_listeners" | head -n 3 | awk '{print $1":"$9}' | tr '\n' ' ')"
  _record "network" "WARN" "Wildcard (*:port) listeners detected" "$first_w"
fi

# ── 2. Disk Encryption ────────────────────────────────────────
_section "2. Disk Encryption"
fv_out="$(fdesetup status 2>&1 || true)"
if echo "$fv_out" | grep -qi "FileVault is On"; then
  _record "encryption" "PASS" "Internal SSD FileVault" "$fv_out"
elif echo "$fv_out" | grep -qi "FileVault is Off"; then
  _record "encryption" "WARN" "Internal SSD FileVault" "FileVault is Off (enable in System Settings -> Privacy & Security)"
else
  _record "encryption" "UNVERIFIED" "Internal SSD FileVault" "$fv_out"
fi

wd_enc="$(diskutil apfs list 2>/dev/null | awk '/Name:.*WD_BLACK/{f=1} f && /FileVault:/{print; exit}' || true)"
if echo "$wd_enc" | grep -qi "Yes"; then
  _record "encryption" "PASS" "WD_BLACK APFS encryption" "$wd_enc"
elif echo "$wd_enc" | grep -qi "No"; then
  _record "encryption" "WARN" "WD_BLACK APFS encryption" "WD_BLACK not encrypted (plan after off-host backup verified)"
else
  _record "encryption" "UNVERIFIED" "WD_BLACK APFS encryption" "unable to determine"
fi

# ── 3. Credential & Filesystem Permissions ────────────────────
_section "3. Credential & Filesystem Permissions"
_check_mode "perms" "$SF_ROOT/shared/credentials" "700" "shared/credentials dir"
_check_mode "perms" "$SF_ROOT/shared/credentials/dashboard-auth.json" "600" "dashboard-auth.json"
_check_mode "perms" "$SF_ROOT/shared/chrome-profiles" "700" "shared/chrome-profiles dir"
_check_mode "perms" "$SF_ROOT/dashboard/data" "700" "dashboard/data dir"
_check_mode "perms" "$AUTH_DIR" "700" "WD_BLACK auth state dir"
_check_mode "perms" "$HOME/.ssh" "700" "~/.ssh dir"
_check_mode "perms" "$HOME/.cloudflared" "700" "~/.cloudflared dir"
_check_mode "perms" "$SF_ROOT/projects/automation/tg-bots/.env" "600" "tg-bots/.env"
_check_mode "perms" "$HOME/Library/Application Support/OnlyDict/backups/application-backup.key" "600" "OnlyDict primary backup key"

dup_keys="$(find "$SF_ROOT/projects" -maxdepth 4 -name ".env.backup-key.local" -not -path "*/node_modules/*" 2>/dev/null || true)"
if [[ -z "$dup_keys" ]]; then
  _record "perms" "PASS" "No duplicate backup key on WD_BLACK" "clean"
else
  _record "perms" "FAIL" "Duplicate backup key inside projects/" "$dup_keys"
fi

# ── 4. Dashboard Authentication & Origin Isolation ────────────
_section "4. Dashboard Auth, Headers & Preview Isolation"
auth_json="$(python3 "$SF_ROOT/dashboard/auth_store.py" status --json 2>/dev/null || true)"
if echo "$auth_json" | grep -q '"auth_mode": "scrypt"'; then
  _record "auth" "PASS" "Dashboard password hashing" "scrypt (16-byte salt)"
elif echo "$auth_json" | grep -q '"auth_mode": "legacy_plaintext"'; then
  _record "auth" "FAIL" "Dashboard password hashing" "LEGACY PLAINTEXT — run 'sf auth bootstrap'"
else
  _record "auth" "FAIL" "Dashboard password hashing" "unconfigured or corrupt — run 'sf auth bootstrap'"
fi

api_code="$(curl -s -o /dev/null -w '%{http_code}' --max-time 2 "http://127.0.0.1:${PORT}/api/projects" 2>/dev/null || echo 000)"
if [[ "$api_code" == "401" ]]; then
  _record "auth" "PASS" "Dashboard API unauth rejected" "HTTP 401 on :$PORT/api/projects"
elif [[ "$api_code" == "000" ]]; then
  _record "auth" "UNVERIFIED" "Dashboard API unauth rejected" "Dashboard not listening on :$PORT"
else
  _record "auth" "FAIL" "Dashboard API unauth rejected" "expected 401, got HTTP $api_code"
fi

host_code="$(curl -s -o /dev/null -w '%{http_code}' --max-time 2 -H "Host: evil.rebind.test" "http://127.0.0.1:${PORT}/api/auth/status" 2>/dev/null || echo 000)"
if [[ "$host_code" == "421" ]]; then
  _record "auth" "PASS" "Host header DNS-rebinding guard" "HTTP 421 on disallowed Host"
elif [[ "$host_code" == "000" ]]; then
  _record "auth" "UNVERIFIED" "Host header DNS-rebinding guard" "Dashboard not listening"
else
  _record "auth" "FAIL" "Host header DNS-rebinding guard" "expected 421, got HTTP $host_code"
fi

hdrs="$(curl -sI --max-time 2 "http://127.0.0.1:${PORT}/login" 2>/dev/null || true)"
if [[ -z "$hdrs" ]]; then
  _record "auth" "UNVERIFIED" "Dashboard security headers" "Dashboard not listening"
elif echo "$hdrs" | grep -qi "^X-Frame-Options: DENY" && echo "$hdrs" | grep -qi "frame-ancestors 'none'"; then
  _record "auth" "PASS" "Dashboard security headers" "X-Frame-Options: DENY + CSP frame-ancestors 'none'"
else
  _record "auth" "FAIL" "Dashboard security headers" "missing X-Frame-Options or CSP frame-ancestors"
fi

prev_code="$(curl -s -o /dev/null -w '%{http_code}' --max-time 2 -H "Host: preview-3000.localhost:${PREVIEW_PORT}" "http://127.0.0.1:${PREVIEW_PORT}/" 2>/dev/null || echo 000)"
if [[ "$prev_code" == "403" ]]; then
  _record "auth" "PASS" "Isolated Preview (:3457) ticket gate" "HTTP 403 without HMAC ticket"
elif [[ "$prev_code" == "000" ]]; then
  _record "auth" "UNVERIFIED" "Isolated Preview (:3457) ticket gate" "Preview listener not running on :$PREVIEW_PORT"
else
  _record "auth" "FAIL" "Isolated Preview (:3457) ticket gate" "expected 403, got HTTP $prev_code"
fi

# ── 5. Kill-Switches, Sandbox & Cloudflare Policy ─────────────
_section "5. Kill-Switches, Sandbox & Cloudflare Policy"
if python3 -c "import sys; sys.path.insert(0, '$SF_ROOT/dashboard'); sys.path.insert(0, '$SF_ROOT/scripts'); from control_plane import mission_engine, github_scout; assert not mission_engine.MissionEngine._allow_public_tunnel_mutation(); assert github_scout.is_scout_exec_disabled()" 2>/dev/null; then
  _record "execution" "PASS" "P0 Kill-Switches default-locked" "tunnel_mutation=OFF, scout_exec=DISABLED"
else
  _record "execution" "FAIL" "P0 Kill-Switches default-locked" "one or both kill-switches are unlocked by default!"
fi

if [[ -x "/usr/bin/sandbox-exec" ]]; then
  _record "execution" "PASS" "macOS Seatbelt binary available" "/usr/bin/sandbox-exec"
else
  _record "execution" "FAIL" "macOS Seatbelt binary available" "missing /usr/bin/sandbox-exec"
fi

if python3 - "$SF_ROOT/dashboard/control_plane/verifier.py" "$SF_ROOT/dashboard/control_plane/kaizen_benchmark.py" <<'PY' 2>/dev/null
import ast, pathlib, sys
ver_src = pathlib.Path(sys.argv[1]).read_text(encoding="utf-8")
assert "SF_ALLOW_SANDBOX_DOCKER_SOCKET" in ver_src
kb_tree = ast.parse(pathlib.Path(sys.argv[2]).read_text(encoding="utf-8"))
for node in ast.walk(kb_tree):
    if isinstance(node, ast.Call):
        for kw in node.keywords:
            if kw.arg == "shell" and isinstance(kw.value, ast.Constant) and kw.value.value is True:
                sys.exit(1)
PY
then
  _record "execution" "PASS" "Docker socket opt-in & no shell=True" "verifier + kaizen_benchmark AST verified"
else
  _record "execution" "FAIL" "Docker socket opt-in & no shell=True" "check verifier.py / kaizen_benchmark.py"
fi

if [[ "$CHECK_REMOTE" -eq 1 ]]; then
  for dom in softwarefactory.mexxai.com api.mexxai.com admin-onlydict.mexxai.com admin.onlydict.com; do
    loc="$(curl -sI --max-time 5 "https://${dom}/" 2>/dev/null | grep -i "^location:" | head -n 1 || true)"
    if [[ -z "$loc" ]]; then
      _record "cloudflare" "UNVERIFIED" "Cloudflare Access: $dom" "no redirect header or unreachable"
    elif echo "$loc" | grep -qi "cloudflareaccess.com"; then
      _record "cloudflare" "PASS" "Cloudflare Access: $dom" "protected by Cloudflare Access"
    else
      _record "cloudflare" "WARN" "Cloudflare Access: $dom" "direct origin hit (no Cloudflare Access redirect yet)"
    fi
  done
else
  _record "cloudflare" "UNVERIFIED" "Cloudflare Access remote check" "pass --check-remote to probe public admin domains"
fi

# ── 6. Chrome Profiles & CDP ──────────────────────────────────
_section "6. Chrome Profiles & CDP Hygiene"
if python3 "$SF_ROOT/scripts/chrome_profiles.py" doctor >/dev/null 2>&1; then
  _record "chrome" "PASS" "Chrome profile doctor" "structure, locks & permissions OK"
else
  _record "chrome" "WARN" "Chrome profile doctor" "run 'sf chrome doctor' for details"
fi

if grep -q -- "--remote-allow-origins=\*" "$SF_ROOT/dashboard/preview_browser.py" "$SF_ROOT/scripts/chrome_profiles.py" 2>/dev/null; then
  _record "chrome" "FAIL" "No permissive Chrome CDP flags" "found --remote-allow-origins=*"
else
  _record "chrome" "PASS" "No permissive Chrome CDP flags" "loopback-only CDP enforced"
fi

# ── 7. DevSecOps Tools, Git Hooks & Kaizen Governance ─────────
_section "7. DevSecOps Tools, Git Hooks & Kaizen Governance"
SEC_TOOLS_BIN="/Volumes/WD_BLACK/System/Environments/security-tools/bin"
[[ -d "$SEC_TOOLS_BIN" ]] && export PATH="$SEC_TOOLS_BIN:$PATH"
for tool in gitleaks trivy pip-audit; do
  if command -v "$tool" >/dev/null 2>&1; then
    _record "devsecops" "PASS" "Security tool: $tool" "$(command -v "$tool")"
  else
    _record "devsecops" "WARN" "Security tool: $tool" "not installed yet (install via WD_BLACK-backed env)"
  fi
done

hook_missing=""
for r in "$SF_ROOT" "$SF_ROOT/projects/automation/feedcontrolbot" "$SF_ROOT/projects/products/onlydict" "$SF_ROOT/projects/products/bottradeforex-clone" "$SF_ROOT/projects/products/app-clone"; do
  if [[ -d "$r/.git" ]]; then
    if [[ ! -x "$r/.git/hooks/pre-commit" ]] || ! grep -q "SoftwareFactory Security Hook" "$r/.git/hooks/pre-commit" 2>/dev/null; then
      hook_missing="${hook_missing} $(basename "$r")"
    fi
  fi
done
if [[ -z "$hook_missing" ]]; then
  _record "devsecops" "PASS" "Git security hooks (Factory + 4 active)" "installed on all 5 core repos"
else
  _record "devsecops" "WARN" "Git security hooks (Factory + 4 active)" "not installed on:${hook_missing} (run scripts/install-security-hooks.sh --active)"
fi

kaizen_check="$(python3 - <<'PY' 2>/dev/null || echo "ERR"
import json, subprocess, sys
out = subprocess.check_output(["python3", "/Volumes/WD_BLACK/Documents/SoftwareFactory/scripts/sf_kaizen_cli.py", "status", "--json"], text=True)
data = json.loads(out)
bad = []
for r in data.get("profiles", []):
    if r["project_slug"] in ("factory", "onlydict", "language-extension", "bottradeforex-clone"):
        if r.get("merge_policy") != "auto_branch":
            bad.append(f"{r['project_slug']}={r.get('merge_policy')}")
print("OK" if not bad else "BAD:" + ",".join(bad))
PY
)"
if [[ "$kaizen_check" == "OK" ]]; then
  _record "governance" "PASS" "Kaizen merge_policy on sensitive repos" "auto_branch enforced (human review required)"
elif [[ "$kaizen_check" == BAD:* ]]; then
  _record "governance" "FAIL" "Kaizen merge_policy on sensitive repos" "$kaizen_check"
else
  _record "governance" "UNVERIFIED" "Kaizen merge_policy on sensitive repos" "unable to read factory.db"
fi

# ── Output Summary ────────────────────────────────────────────
if [[ "$JSON_MODE" -eq 1 ]]; then
  python3 - "$CHECKS_TSV" "$PASS_CNT" "$FAIL_CNT" "$WARN_CNT" "$UNVER_CNT" <<'PY'
import json, sys
tsv_path, p, f, w, u = sys.argv[1], int(sys.argv[2]), int(sys.argv[3]), int(sys.argv[4]), int(sys.argv[5])
checks = []
with open(tsv_path, encoding="utf-8") as fh:
    for line in fh:
        parts = line.rstrip("\n").split("\t")
        if len(parts) == 4:
            checks.append({"category": parts[0], "status": parts[1], "title": parts[2], "detail": parts[3]})
print(json.dumps({
    "ok": f == 0,
    "summary": {"PASS": p, "FAIL": f, "WARN": w, "UNVERIFIED": u},
    "checks": checks,
}, indent=2, ensure_ascii=False))
PY
else
  printf "\n\033[1mSummary:\033[0m \033[0;32m%d PASS\033[0m · \033[0;31m%d FAIL\033[0m · \033[0;33m%d WARN\033[0m · \033[0;36m%d UNVERIFIED\033[0m\n" \
    "$PASS_CNT" "$FAIL_CNT" "$WARN_CNT" "$UNVER_CNT"
fi

if [[ "$FAIL_CNT" -gt 0 ]]; then
  exit 1
fi
if [[ "$STRICT_MODE" -eq 1 && ( "$WARN_CNT" -gt 0 || "$UNVER_CNT" -gt 0 ) ]]; then
  exit 2
fi
exit 0
