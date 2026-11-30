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

## Restore drill

At least monthly, copy one remote dump to a temporary WD_BLACK directory, verify its SHA-256 against the metadata, and perform a test restore in an isolated database. Do not restore over production during a drill.
