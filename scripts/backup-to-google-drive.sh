#!/usr/bin/env bash
set -euo pipefail

# Upload the latest encrypted database dump to Google Drive through rclone.
# The dump is already encrypted locally; this script never uploads plaintext DB data.

SF_ROOT="${SF_ROOT:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)}"
BACKUP_DIR="${SF_BACKUP_DIR:-}"
REMOTE="${SF_RCLONE_REMOTE:-}"
STORAGE_VOL="${SF_STORAGE_VOLUME:-/Volumes/WD_BLACK}"
if [[ -z "${RCLONE_CONFIG:-}" && -d "$STORAGE_VOL/System" ]]; then
    export RCLONE_CONFIG="$STORAGE_VOL/System/Environments/rclone/rclone.conf"
fi

fail() { echo "ERROR: $*" >&2; exit 1; }

if [[ "$SF_ROOT" == "$STORAGE_VOL"* ]]; then
    [[ -d "$STORAGE_VOL/System" ]] || fail "Storage volume is not mounted: $STORAGE_VOL"
fi
command -v rclone >/dev/null 2>&1 || fail "rclone is required; install rclone and configure a Google Drive remote"
[[ -z "${RCLONE_CONFIG:-}" || -f "$RCLONE_CONFIG" ]] || fail "rclone config not found: $RCLONE_CONFIG"
[[ -n "$BACKUP_DIR" ]] || fail "SF_BACKUP_DIR is not set (example: \$SF_ROOT/Backups/<project>/application)"
[[ -n "$REMOTE" ]] || fail "SF_RCLONE_REMOTE is not set (example: gdrive:SoftwareFactory/backups/<project>/application)"
[[ -d "$BACKUP_DIR" ]] || fail "Backup directory does not exist: $BACKUP_DIR"
STATE_FILE="$BACKUP_DIR/last-success.json"

latest="$(find "$BACKUP_DIR" -maxdepth 1 -type f -name '*.dump.enc' -print0 | xargs -0 -n1 basename | sort | tail -n1)"
[[ -n "$latest" ]] || fail "No encrypted dump found in $BACKUP_DIR"
local_file="$BACKUP_DIR/$latest"

echo "Uploading $latest to $REMOTE"
rclone copyto "$local_file" "$REMOTE/$latest" --immutable

[[ -d "$STORAGE_VOL/System" ]] || fail "Storage volume is not mounted: $STORAGE_VOL (refusing internal SSD temp write)"
TEMP_ROOT="$STORAGE_VOL/System/Temp"
mkdir -p "$TEMP_ROOT"
tmp_dir="$(mktemp -d "$TEMP_ROOT/sf-drive-check.XXXXXX")"
trap 'rm -rf "$tmp_dir"' EXIT
tmp_verify="$tmp_dir/verify.dump.enc"
rclone copyto "$REMOTE/$latest" "$tmp_verify" --immutable
cmp -s "$local_file" "$tmp_verify" || fail "Remote verification failed: downloaded copy differs"

sha256="$(shasum -a 256 "$local_file" | awk '{print $1}')"
python3 - "$STATE_FILE" "$latest" "$sha256" "$REMOTE/$latest" <<'PY'
import json, sys
from datetime import datetime, timezone
from pathlib import Path

state_path, archive, sha256, remote_path = sys.argv[1:]
path = Path(state_path)
data = json.loads(path.read_text()) if path.exists() else {}
data.update({
    "archive": archive,
    "sha256": sha256,
    "offhostReplicated": True,
    "offhostProvider": "google-drive",
    "offhostPath": remote_path,
    "offhostVerifiedAt": datetime.now(timezone.utc).isoformat(),
})
tmp = path.with_suffix(path.suffix + ".tmp")
tmp.write_text(json.dumps(data, ensure_ascii=False, separators=(",", ":")) + "\n")
tmp.replace(path)
PY

echo "Verified off-host backup: $REMOTE/$latest"
