# Backup and recovery

Autopsy keeps FalkorDB local and authoritative. Version 0.1.32 creates a full JSON
recovery snapshot after each successful memory mutation, including source episodes,
history, repository lineage, and stored metadata. A backup made before a write is
never treated as covering that write simply because it is recent.

Snapshots use unique names, compact JSON, atomic publication, durable file flushes,
and SHA-256 sidecars (`.json.sha256`). Existing backup files are never overwritten.
Legacy JSON backups remain supported. Search indexes and embeddings are derived
data and can be regenerated after recovery.

## How many backups are kept

From 0.1.39, Autopsy deletes old backups by itself so the folder cannot fill the
disk. After each new backup it keeps:

| What | How many |
| --- | --- |
| The newest | 5 |
| One per hour | last 6 hours that have a backup |
| One per day | last 14 days that have a backup |
| One per week | last 8 weeks that have a backup |
| One per month | last 6 months that have a backup |
| Made by you with `autopsy backup`, or by `repair-ids` | newest 10 |
| Made by `upgrade-memory` | the one from before the first change, for good |

One backup can fill several of these slots. On top of that, no backup older than
180 days is kept, and all of them together may use 2 GB. Over 2 GB, Autopsy first
drops the ones closest together in time.

These rules come first, whatever the age or size:

- The 3 newest restorable backups are never deleted.
- Every backup that is kept must pass the restore checks before anything is
  deleted. A backup that fails never replaces a good one. Checking takes a few
  seconds per write at most, so a large folder is cleaned up over several writes.
- If the newest backup is less than half the size of an earlier one, the 3 newest
  larger ones stay, in case memory was lost.
- Each memory graph is counted separately.

Autopsy only deletes files it named itself and whose sidecar still matches. It never
deletes files you renamed, files written with `--output` somewhere else, or iCloud
copies. To keep one backup forever, or everything in the folder, add an empty file:

```sh
touch <backup>.json.keep   # this backup
touch Backups/.keep        # the whole folder
```

```sh
autopsy backup --prune --dry-run   # show what would be deleted
autopsy backup --prune             # check everything and clean up now
autopsy backup --status            # shows the limits too
```

| Setting | Default | Meaning |
| --- | --- | --- |
| `AUTOPSY_BACKUP_MAX_TOTAL_MB` | `2048` | Size limit. `0` means no size limit. |
| `AUTOPSY_BACKUP_MAX_AGE_DAYS` | `180` | Age limit. `0` means no age limit. |
| `AUTOPSY_BACKUP_RETENTION` | on | `0` turns automatic deletion off. |
| `AUTOPSY_AUTO_BACKUP_MIN_INTERVAL_SECONDS` | `0` | Shortest time between automatic backups. `0` makes one after every write. |

## Enable iCloud Drive copies

```sh
autopsy backup --enable-icloud
autopsy backup --status
```

The default destination is `~/Library/Mobile Documents/com~apple~CloudDocs/Autopsy/Backups`.
iCloud Drive must already be available; Autopsy will not create a fake drive root.
For an existing custom destination within your iCloud Drive:

```sh
autopsy backup --enable-icloud --icloud-directory /path/to/iCloud/Autopsy/Backups
```

This opt-in is saved separately from agent instructions in Autopsy's
`Config/backup-settings.json`. Manual and automatic backups then create a verified
copy in the configured directory. Autopsy never mirrors the live database file.
Backups contain your private memory contents; the copies use your iCloud account.

The status distinguishes the latest copy attempt from the last successful copy.
`cloud_upload: unknown` means the local iCloud Drive copy was verified, but Apple's
server upload has not been confirmed. Offline access, exhausted storage, or disabled
iCloud syncing can delay upload. Local snapshots remain available when copying
fails, and the write response reports that recovery needs attention.

```sh
autopsy backup --retry-icloud
autopsy backup --retry-icloud --output /path/to/custom-backup.json
autopsy backup --disable-icloud
```

Retry copies the latest valid local snapshot without opening FalkorDB. Disabling
future copies preserves every existing local and iCloud file. iCloud copies are not
limited, because several computers can share one folder: delete old ones yourself. Keep each JSON file
with its `.sha256` sidecar when transferring a backup.

## Restore without losing the current graph

First make another backup of the current state, then validate the selected input:

```sh
autopsy backup
autopsy restore /path/to/backup.json --dry-run --include-operational
autopsy restore /path/to/backup.json --include-operational
autopsy health
autopsy benchmark --sample-size 5 --include-sync
```

The default merge preserves existing keys. Review the dry-run counts before
restoring. `--include-operational` restores source episodes, history, and repository
context as well as semantic memories. Use `--dry-run --offline` for file validation
without touching the runtime; it cannot calculate target-graph effects.

Use `--replace --yes` only when intentionally replacing matching keys. It does not
mean replacing the entire graph. Backup checksums detect accidental alteration,
not malicious replacement of both the file and checksum. No backup system can
guarantee against every loss scenario; keep independent recovery copies and test
restores periodically.
