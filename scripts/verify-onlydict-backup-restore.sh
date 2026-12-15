#!/usr/bin/env bash
# Read-only verification drill for OnlyDict encrypted PostgreSQL backups (P2.2).
# - Verifies SHA-256 against Backups/onlydict/application/last-success.json
# - Decrypts AES-256-GCM archive into an isolated 0700 temp dir on WD_BLACK
# - Verifies PostgreSQL custom-format archive TOC via `pg_restore --list`
# - NEVER touches production DB and NEVER prints the backup key or DB data
set -euo pipefail

SF_ROOT="${SF_ROOT:-/Volumes/WD_BLACK/Documents/SoftwareFactory}"
BACKUP_DIR="${APP_BACKUP_DIRECTORY:-$SF_ROOT/Backups/onlydict/application}"
KEY_FILE="${APP_BACKUP_KEY_FILE:-}"
if [[ -z "$KEY_FILE" ]]; then
  if [[ -f "$HOME/Library/Application Support/OnlyDict/backups/application-backup.key" ]]; then
    KEY_FILE="$HOME/Library/Application Support/OnlyDict/backups/application-backup.key"
  elif [[ -f "/Volumes/WD_BLACK/System/SoftwareFactory/auth/onlydict-backup.key" ]]; then
    KEY_FILE="/Volumes/WD_BLACK/System/SoftwareFactory/auth/onlydict-backup.key"
  else
    KEY_FILE="$SF_ROOT/projects/learning/language-extension/app/.env.backup-key.local"
  fi
fi

if [[ ! -d "/Volumes/WD_BLACK/System" ]]; then
  echo "❌ /Volumes/WD_BLACK/System is not mounted — aborting." >&2
  exit 1
fi

STATUS_FILE="$BACKUP_DIR/last-success.json"
if [[ ! -f "$STATUS_FILE" ]]; then
  echo "❌ Missing backup status file: $STATUS_FILE" >&2
  exit 1
fi

if [[ ! -f "$KEY_FILE" ]]; then
  echo "❌ Missing backup key file: $KEY_FILE" >&2
  exit 1
fi

KEY_MODE="$(stat -f '%Lp' "$KEY_FILE" 2>/dev/null || echo '???')"
if [[ "$KEY_MODE" != "600" && "$KEY_MODE" != "400" ]]; then
  echo "❌ Refusing key file with loose permissions ($KEY_MODE): $KEY_FILE" >&2
  exit 1
fi

ARCHIVE_NAME="$(node -e 'const d = JSON.parse(require("node:fs").readFileSync(process.argv[1],"utf8")); console.log(d.archive || "");' "$STATUS_FILE")"
EXPECTED_SHA="$(node -e 'const d = JSON.parse(require("node:fs").readFileSync(process.argv[1],"utf8")); console.log(d.sha256 || "");' "$STATUS_FILE")"
ARCHIVE_PATH="${1:-$BACKUP_DIR/$ARCHIVE_NAME}"

if [[ ! -f "$ARCHIVE_PATH" ]]; then
  echo "❌ Backup archive not found: $ARCHIVE_PATH" >&2
  exit 1
fi

ACTUAL_SHA="$(shasum -a 256 "$ARCHIVE_PATH" | awk '{print $1}')"
if [[ -n "$EXPECTED_SHA" && "$ARCHIVE_PATH" == "$BACKUP_DIR/$ARCHIVE_NAME" ]]; then
  if [[ "$ACTUAL_SHA" != "$EXPECTED_SHA" ]]; then
    echo "❌ SHA-256 mismatch for $ARCHIVE_NAME!" >&2
    exit 1
  fi
  echo "✅ SHA-256 verified against last-success.json ($ARCHIVE_NAME)"
else
  echo "ℹ️  Archive SHA-256: $ACTUAL_SHA"
fi

TMP_ROOT="/Volumes/WD_BLACK/System/Temp"
mkdir -p "$TMP_ROOT"
WORK_DIR="$(mktemp -d "$TMP_ROOT/sf-restore-drill.XXXXXX")"
chmod 700 "$WORK_DIR"
trap 'rm -rf "$WORK_DIR"' EXIT

OUT_DUMP="$WORK_DIR/verified.dump"
node - "$ARCHIVE_PATH" "$KEY_FILE" "$OUT_DUMP" <<'NODE'
const crypto = require("node:crypto");
const fs = require("node:fs");

const [src, keyPath, dst] = process.argv.slice(2);
const magic = Buffer.from("ONLYDICT-BACKUP-1\n");
const ivLen = 12;
const tagLen = 16;

const hex = fs.readFileSync(keyPath, "utf8").trim();
if (!/^[a-f0-9]{64}$/i.test(hex)) {
  console.error("Invalid backup key format");
  process.exit(2);
}
const key = Buffer.from(hex, "hex");
try {
  const buf = fs.readFileSync(src);
  if (buf.length <= magic.length + ivLen + tagLen) {
    throw new Error("Encrypted backup too small");
  }
  const header = buf.subarray(0, magic.length + ivLen);
  if (!header.subarray(0, magic.length).equals(magic)) {
    throw new Error("Invalid backup header magic");
  }
  const iv = header.subarray(magic.length);
  const tag = buf.subarray(buf.length - tagLen);
  const ciphertext = buf.subarray(header.length, buf.length - tagLen);
  const decipher = crypto.createDecipheriv("aes-256-gcm", key, iv);
  decipher.setAAD(header);
  decipher.setAuthTag(tag);
  const plain = Buffer.concat([decipher.update(ciphertext), decipher.final()]);
  fs.writeFileSync(dst, plain, { mode: 0o600 });
  console.log(`✅ AES-256-GCM decrypt & auth tag verified (${plain.length} bytes)`);
} finally {
  key.fill(0);
}
NODE

PG_RESTORE_BIN="${PG_RESTORE_BIN:-$(command -v pg_restore || echo /opt/homebrew/opt/postgresql@16/bin/pg_restore)}"
if [[ ! -x "$PG_RESTORE_BIN" ]]; then
  echo "⚠️  pg_restore not found; verifying PGDMP header signature instead..."
  head -c 5 "$OUT_DUMP" | grep -q "PGDMP"
  echo "✅ PostgreSQL custom archive header (PGDMP) verified!"
  exit 0
fi

TOC_COUNT="$("$PG_RESTORE_BIN" --list "$OUT_DUMP" | grep -vE '^(;|$)' | wc -l | tr -d ' ')"
TABLE_COUNT="$("$PG_RESTORE_BIN" --list "$OUT_DUMP" | grep -c ' TABLE DATA ' || true)"
echo "✅ pg_restore --list succeeded: ${TOC_COUNT} TOC entries (${TABLE_COUNT} tables with data)"
echo "✅ Read-only restore drill PASSED (temporary decrypted dump wiped on exit)"
