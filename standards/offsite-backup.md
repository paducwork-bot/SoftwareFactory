# Off-site Backup

SoftwareFactory keeps encrypted database dumps locally and replicates the latest dump to Google Drive through `rclone`.

## One-time setup

1. Install `rclone` on WD_BLACK only.
2. Set `RCLONE_CONFIG=/Volumes/WD_BLACK/System/Environments/rclone/rclone.conf` and run `rclone config`, then create a remote named `gdrive` using Google Drive OAuth. Keep the config on WD_BLACK because it contains OAuth credentials.
3. Test access:

```bash
rclone lsd gdrive:
```

## Run a backup

```bash
source /Volumes/WD_BLACK/System/Scripts/wd_black_env.sh
export SF_RCLONE_REMOTE='gdrive:SoftwareFactory/backups/onlydict/application'
/Volumes/WD_BLACK/Documents/SoftwareFactory/scripts/backup-to-google-drive.sh
```

The script uploads the latest `*.dump.enc`, downloads it back for byte-for-byte verification, then updates `Backups/onlydict/application/last-success.json`. It never marks `offhostReplicated` as true before verification succeeds.

## Restore drill (P2.2)

At least monthly — and **always before rotating or relocating the backup key** — run the read-only restore verification drill on WD_BLACK (never restores over production):

```bash
bash /Volumes/WD_BLACK/Documents/SoftwareFactory/scripts/verify-onlydict-backup-restore.sh
```

This verifies:
1. Archive SHA-256 matches `Backups/onlydict/application/last-success.json`.
2. AES-256-GCM decryption & authentication tag pass cleanly.
3. PostgreSQL custom-format archive TOC (`pg_restore --list`) parses intact, then wipes the temporary decrypted dump on exit.

## Backup Key Separation Policy (P2.2)

Never leave the backup decryption key solely inside a Git workspace or only on the same drive that holds `Backups/onlydict/application/*.dump.enc`:

1. **Verify restore first** using `scripts/verify-onlydict-backup-restore.sh`.
2. **Store an offline recovery copy** of the 64-hex-char key (`~/Library/Application Support/OnlyDict/backups/application-backup.key`) in your password manager (Apple Passwords / 1Password) or offline medium **before** rotating or deleting any copy.
3. **Keep backup keys off `WD_BLACK` & out of project repos:** the live scheduled backup reads `~/Library/Application Support/OnlyDict/backups/application-backup.key` (`0600` in `0700` dir on the internal encrypted SSD, separate from `WD_BLACK`). Never keep duplicate `.env.backup-key.local` files inside `projects/` on `WD_BLACK`.
4. **Target upgrade (asymmetric encryption):** migrate backup encryption to `age` so the Mac mini only keeps a public key (`age1...`) for automated 03:15 encryption, while the private decryption key lives exclusively off-host.
