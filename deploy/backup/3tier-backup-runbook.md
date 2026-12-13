# 3-2-1 Backup Runbook for Docs Hub

Protect **Track A (pure `.md` + YAML + Git)** and gateway state across three independent tiers:

## Tier 1 — Primary Host Local Immutable Snapshot
- Schedule a nightly read-only (`0400`) tarball or filesystem snapshot (Btrfs/ZFS) of Track A Docs + `projects.json` + SHA256 manifest.
- Retain 30 daily + 12 weekly snapshots.
- Verify restore integrity monthly on a scratch directory.

## Tier 2 — Secondary Backup NAS (`rsync` over SSH)
- Use `sync_to_backup_nas.sh` (defaults to `--dry-run`, passes `--apply` once verified).
- Always configure via SSH host aliases (`PRIMARY_HOST`, `BACKUP_HOST`) — zero raw IPv4 literals.
- Retain deleted files via `--backup --backup-dir=_deleted/YYMMDD`.

## Tier 3 — Encrypted Offsite Cloud Copy
- Sync the secondary backup directory one-way with client-side encryption (e.g., `rclone crypt` or NAS Cloud Sync) to offsite object storage or Google Drive.
- Disable deletion propagation so ransomware or accidental local deletion never destroys offsite history.
- Store the encryption recovery key offline in your password manager (never inside Track A or Git).
