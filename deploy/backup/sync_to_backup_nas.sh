#!/usr/bin/env bash
# Tier 2 Backup Sync: Primary Host (/srv/docs + optional SiYuan export) -> Secondary Backup NAS
#
# SAFETY DEFAULTS:
#   - DRY-RUN BY DEFAULT (DRY_RUN=1). Requires explicit `--apply` to transfer files.
#   - ZERO raw IPv4 literals or secrets; configure via SSH host aliases & environment variables.
#   - Broad NAS rsync 3.1.x compatibility: omits `--protect-args` and passes `--rsync-path=/usr/bin/rsync`.
#   - Never silently deletes without retention (`--backup --backup-dir=_deleted/YYMMDD`).

set -euo pipefail

DRY_RUN=1
SYNC_MODE="pull"
INCLUDE_SIYUAN=0

PRIMARY_HOST="${PRIMARY_HOST:-docs-primary}"
PRIMARY_USER="${PRIMARY_USER:-backup}"
BACKUP_HOST="${BACKUP_HOST:-docs-backup}"
BACKUP_USER="${BACKUP_USER:-backup}"
SSH_KEY="${SSH_KEY:-$HOME/.ssh/id_ed25519_docs_backup}"
RSYNC_BIN="${RSYNC_BIN:-/usr/bin/rsync}"

PRIMARY_DOCS_DIR="${PRIMARY_DOCS_DIR:-/srv/docs}"
BACKUP_DOCS_DIR="${BACKUP_DOCS_DIR:-/srv/backup/docs}"
PRIMARY_SIYUAN_EXPORT_DIR="${PRIMARY_SIYUAN_EXPORT_DIR:-/srv/backups/docs-hub/siyuan-export}"
BACKUP_SIYUAN_DIR="${BACKUP_SIYUAN_DIR:-/srv/backup/docs/_siyuan_export}"

usage() {
  cat <<'EOF'
Usage: sync_to_backup_nas.sh [options]

Options:
  --dry-run          Preview rsync changes without writing (default).
  --apply            Execute actual sync after verification.
  --mode pull|push   pull: run on backup host pulling from primary (default).
                     push: run on primary pushing to backup host.
  --include-siyuan   Also sync pre-exported SiYuan workspace archive directory.
  -h, --help         Show this help text.

Environment overrides (no raw IPv4 literals required):
  PRIMARY_HOST, PRIMARY_USER, BACKUP_HOST, BACKUP_USER, SSH_KEY,
  PRIMARY_DOCS_DIR, BACKUP_DOCS_DIR, PRIMARY_SIYUAN_EXPORT_DIR, BACKUP_SIYUAN_DIR
EOF
}

parse_args() {
  while (( $# > 0 )); do
    case "$1" in
      --dry-run)
        DRY_RUN=1
        ;;
      --apply)
        DRY_RUN=0
        ;;
      --mode)
        shift
        if (( $# == 0 )); then
          echo "ERROR: --mode requires 'pull' or 'push'" >&2
          exit 2
        fi
        SYNC_MODE="$1"
        ;;
      --include-siyuan)
        INCLUDE_SIYUAN=1
        ;;
      -h|--help)
        usage
        exit 0
        ;;
      *)
        echo "ERROR: Unknown option: $1" >&2
        usage >&2
        exit 2
        ;;
    esac
    shift
  done

  if [[ "$SYNC_MODE" != "pull" && "$SYNC_MODE" != "push" ]]; then
    echo "ERROR: Invalid --mode '$SYNC_MODE' (expected 'pull' or 'push')" >&2
    exit 2
  fi
}

build_ssh_cmd() {
  echo "ssh -i $SSH_KEY -o BatchMode=yes -o StrictHostKeyChecking=yes -o ConnectTimeout=15"
}

run_rsync_pair() {
  local src="$1"
  local dst="$2"
  local label="$3"
  local stamp
  stamp="$(date -u +%y%m%d)"

  local ssh_cmd
  ssh_cmd="$(build_ssh_cmd)"

  local -a args=(
    -avz
    --stats
    --itemize-changes
    --partial
    --rsync-path="$RSYNC_BIN"
    --exclude=".DS_Store"
    --exclude="._*"
    --exclude="#recycle/"
    --exclude="@eaDir/"
    --backup
    --backup-dir="_deleted/${stamp}"
    -e "$ssh_cmd"
  )

  if (( DRY_RUN == 1 )); then
    args+=(--dry-run)
    echo "[DRY-RUN] Syncing ${label}: ${src} -> ${dst}"
  else
    echo "[APPLY] Syncing ${label}: ${src} -> ${dst}"
  fi

  "$RSYNC_BIN" "${args[@]}" "${src}/" "${dst}/"
}

main() {
  parse_args "$@"

  if [[ ! -r "$SSH_KEY" ]]; then
    echo "ERROR: SSH key not readable at '$SSH_KEY'. Provision key before running." >&2
    exit 1
  fi

  local docs_src docs_dst siyuan_src siyuan_dst
  if [[ "$SYNC_MODE" == "pull" ]]; then
    docs_src="${PRIMARY_USER}@${PRIMARY_HOST}:${PRIMARY_DOCS_DIR}"
    docs_dst="${BACKUP_DOCS_DIR}"
    siyuan_src="${PRIMARY_USER}@${PRIMARY_HOST}:${PRIMARY_SIYUAN_EXPORT_DIR}"
    siyuan_dst="${BACKUP_SIYUAN_DIR}"
  else
    docs_src="${PRIMARY_DOCS_DIR}"
    docs_dst="${BACKUP_USER}@${BACKUP_HOST}:${BACKUP_DOCS_DIR}"
    siyuan_src="${PRIMARY_SIYUAN_EXPORT_DIR}"
    siyuan_dst="${BACKUP_USER}@${BACKUP_HOST}:${BACKUP_SIYUAN_DIR}"
  fi

  run_rsync_pair "$docs_src" "$docs_dst" "Track-A-Docs"

  if (( INCLUDE_SIYUAN == 1 )); then
    run_rsync_pair "$siyuan_src" "$siyuan_dst" "Track-B-SiYuan-Export"
  fi

  if (( DRY_RUN == 1 )); then
    echo "[DRY-RUN] Complete. Re-run with --apply after verifying output."
  else
    echo "[APPLY] Complete at $(date -u '+%Y-%m-%d %H:%M:%S UTC')."
  fi
}

main "$@"
