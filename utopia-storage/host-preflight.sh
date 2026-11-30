#!/usr/bin/env bash
# Verify Utopia is mounted on two genuinely separate physical disks before deployment.
set -euo pipefail

DISK_A="${UTOPIA_DISK_A:-/srv/utopia/disk-a}"
DISK_B="${UTOPIA_DISK_B:-/srv/utopia/disk-b}"
MIN_FREE_BYTES="${UTOPIA_MIN_FREE_BYTES:-1073741824}"
ENV_FILE="${UTOPIA_ENV_FILE:-database/.env}"
COMPOSE_FILE="${UTOPIA_COMPOSE_FILE:-database/docker-compose.yml}"

usage() {
  cat <<'EOF'
Utopia host preflight

  ./utopia-storage/host-preflight.sh           Check host and disk readiness
  ./utopia-storage/host-preflight.sh --deploy  Check, then start the private Compose stack

Required:
  Docker Engine + Docker Compose, findmnt, lsblk, df, stat
  Two separately mounted physical disks at:
    /srv/utopia/disk-a
    /srv/utopia/disk-b
  A private database/.env with unique non-placeholder secrets.

Optional environment:
  UTOPIA_DISK_A, UTOPIA_DISK_B, UTOPIA_MIN_FREE_BYTES, UTOPIA_ENV_FILE
EOF
}

if [[ "${1:-}" == "--help" || "${1:-}" == "-h" ]]; then usage; exit 0; fi
if [[ $# -gt 1 || ( $# -eq 1 && "$1" != "--deploy" ) ]]; then usage >&2; exit 2; fi

for command in findmnt lsblk df stat docker; do
  command -v "$command" >/dev/null 2>&1 || { echo "BLOCKED: required command missing: $command" >&2; exit 1; }
done

[[ "$MIN_FREE_BYTES" =~ ^[0-9]+$ ]] || { echo "BLOCKED: UTOPIA_MIN_FREE_BYTES must be an integer" >&2; exit 1; }
[[ -f "$ENV_FILE" ]] || { echo "BLOCKED: private env file not found: $ENV_FILE" >&2; exit 1; }

for variable in EH_DB_PASSWORD EH_SEARCH_DB_PASSWORD EH_SEARCH_API_TOKEN UTOPIA_META_DB_PASSWORD UTOPIA_STORAGE_DB_PASSWORD UTOPIA_STORAGE_API_TOKEN; do
  if ! grep -Eq "^\${variable}=.{24,}$" "$ENV_FILE" || grep -Eq "^\${variable}=.*replace-with" "$ENV_FILE"; then
    echo "BLOCKED: $variable is missing, too short, or still a placeholder in $ENV_FILE" >&2
    exit 1
  fi
done

physical_disks() {
  local mount="$1" source
  findmnt --mountpoint "$mount" >/dev/null 2>&1 || {
    echo "BLOCKED: $mount is not an exact mount point" >&2
    return 1
  }
  source="$(findmnt -n -o SOURCE --mountpoint "$mount")"
  lsblk -s -n -p -o TYPE,PATH "$source" | awk '$1 == "disk" {print $2}' | sort -u
}

[[ -d "$DISK_A" && -d "$DISK_B" ]] || { echo "BLOCKED: both disk mount directories must exist" >&2; exit 1; }
mapfile -t A_DEVICES < <(physical_disks "$DISK_A")
mapfile -t B_DEVICES < <(physical_disks "$DISK_B")
(( ${#A_DEVICES[@]} > 0 && ${#B_DEVICES[@]} > 0 )) || {
  echo "BLOCKED: could not identify physical disk ancestry for both mounts" >&2
  exit 1
}

if comm -12 <(printf '%s\n' "${A_DEVICES[@]}" | sort -u) <(printf '%s\n' "${B_DEVICES[@]}" | sort -u) | grep -q .; then
  echo "BLOCKED: disk-a and disk-b share a physical disk; two partitions are not redundancy" >&2
  exit 1
fi

for mount in "$DISK_A" "$DISK_B"; do
  free_bytes="$(df -B1 --output=avail "$mount" | tail -n 1 | tr -d ' ')"
  owner="$(stat -c '%u:%g' "$mount")"
  [[ "$free_bytes" =~ ^[0-9]+$ ]] && (( free_bytes >= MIN_FREE_BYTES )) || {
    echo "BLOCKED: $mount has less than $MIN_FREE_BYTES free bytes" >&2
    exit 1
  }
  [[ "$owner" == "10002:10002" ]] || {
    echo "BLOCKED: $mount must be owned by UID:GID 10002:10002 (found $owner)" >&2
    exit 1
  }
  printf 'PASS %s: %s bytes free; owner %s\n' "$mount" "$free_bytes" "$owner"
done

printf 'PASS disk-a physical devices: %s\n' "${A_DEVICES[*]}"
printf 'PASS disk-b physical devices: %s\n' "${B_DEVICES[*]}"
echo "PASS: two separate physical-disk failure domains verified."

docker compose --env-file "$ENV_FILE" -f "$COMPOSE_FILE" config -q
echo "PASS: Docker Compose configuration is valid."

if [[ "${1:-}" == "--deploy" ]]; then
  docker compose --env-file "$ENV_FILE" -f "$COMPOSE_FILE" up -d --build
  echo "Deployment requested. Verify Utopia at http://127.0.0.1:58081/healthz."
else
  echo "Preflight only. Re-run with --deploy to start the private stack."
fi
