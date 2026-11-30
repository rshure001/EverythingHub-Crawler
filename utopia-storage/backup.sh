#!/usr/bin/env bash
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ENV_FILE="${UTOPIA_ENV_FILE:-${ROOT}/database/.env}"
COMPOSE_FILE="${UTOPIA_COMPOSE_FILE:-${ROOT}/database/docker-compose.yml}"
DISK_A="${UTOPIA_DISK_A:-/srv/utopia/disk-a}"
DISK_B="${UTOPIA_DISK_B:-/srv/utopia/disk-b}"
DEST="${1:-}"
[[ -f "$ENV_FILE" ]] || { echo "Missing private env file: $ENV_FILE" >&2; exit 1; }
[[ -n "$DEST" ]] || { echo "Usage: $0 /path/on-a-third-disk/utopia-backups" >&2; exit 2; }
for mount in "$DISK_A" "$DISK_B"; do
  findmnt --mountpoint "$mount" >/dev/null 2>&1 || { echo "Not a mounted filesystem: $mount" >&2; exit 1; }
done
mkdir -p "$DEST"
DEST_REAL="$(realpath "$DEST")"
A_DEV="$(stat -c '%d' "$DISK_A")"
B_DEV="$(stat -c '%d' "$DISK_B")"
DEST_DEV="$(stat -c '%d' "$DEST_REAL")"
[[ "$A_DEV" != "$B_DEV" ]] || { echo "Object disks are not independent." >&2; exit 1; }
[[ "$DEST_DEV" != "$A_DEV" && "$DEST_DEV" != "$B_DEV" ]] || { echo "Backup destination must be on a third filesystem." >&2; exit 1; }
was_running=0
if docker compose --env-file "$ENV_FILE" -f "$COMPOSE_FILE" ps --status running --services | grep -qx utopia-storage; then was_running=1; fi
restart() { if [[ "$was_running" == 1 ]]; then docker compose --env-file "$ENV_FILE" -f "$COMPOSE_FILE" start utopia-storage >/dev/null; fi; }
trap restart EXIT
if [[ "$was_running" == 1 ]]; then docker compose --env-file "$ENV_FILE" -f "$COMPOSE_FILE" stop utopia-storage >/dev/null; fi
stamp="$(date -u +%Y%m%dT%H%M%SZ)"
archive="${DEST_REAL}/utopia-${stamp}.tar.gz"
tar -C /srv/utopia -czf "$archive" disk-a disk-b
sha256sum "$archive" > "${archive}.sha256"
echo "Backup created: $archive"
awk '{print "SHA-256: " $1}' "${archive}.sha256"
