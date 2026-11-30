#!/usr/bin/env bash
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ENV_FILE="${ROOT}/.env"
[[ -f "$ENV_FILE" ]] || { echo "Missing $ENV_FILE" >&2; exit 1; }
set -a; source "$ENV_FILE"; set +a
DATA_PATH="${UTOPIA_DATA_PATH:-/srv/utopia/data}"
DEST="${1:-}"
[[ -n "$DEST" ]] || { echo "Usage: $0 /path/on/a-different-disk/utopia-backups" >&2; exit 2; }
[[ -d "$DATA_PATH" ]] || { echo "Storage data path does not exist: $DATA_PATH" >&2; exit 1; }
mkdir -p "$DEST"
DATA_REAL="$(realpath "$DATA_PATH")"; DEST_REAL="$(realpath "$DEST")"
case "$DEST_REAL/" in "$DATA_REAL/"*) echo "Backup destination cannot be inside live data." >&2; exit 1;; esac
[[ "$(stat -c %d "$DATA_REAL")" != "$(stat -c %d "$DEST_REAL")" ]] || { echo "Backup destination must be on a different filesystem." >&2; exit 1; }
cd "$ROOT"
was_running=0
if docker compose -f compose.yml ps --status running --services | grep -qx utopia-storage; then was_running=1; fi
restart() { if [[ "$was_running" == 1 ]]; then docker compose -f compose.yml start utopia-storage >/dev/null; fi; }
trap restart EXIT
if [[ "$was_running" == 1 ]]; then docker compose -f compose.yml stop utopia-storage >/dev/null; fi
stamp="$(date -u +%Y%m%dT%H%M%SZ)"; archive="${DEST_REAL}/utopia-${stamp}.tar.gz"
tar -C "$(dirname "$DATA_REAL")" -czf "$archive" "$(basename "$DATA_REAL")"
sha256sum "$archive" > "${archive}.sha256"
printf 'Backup created: %s\n' "$archive"
awk '{print "SHA-256: " $1}' "${archive}.sha256"
