# Utopia Disk Storage Center

Utopia is Everything Hub's provider-independent, content-addressed object vault. Raw objects live on a dedicated disk; a small SQLite metadata catalog lives beside them. It is separate from PostgreSQL so a database outage cannot erase or disable the public crawler index.

## Built components

- SHA-256-addressed immutable objects (PUT /v1/objects/<sha256>).
- Atomic file writes, fsync, and hash verification on upload and download.
- Idempotent duplicate uploads; corrupted existing objects fail closed.
- Metadata (hash, size, content type, timestamp) in local SQLite WAL mode.
- Bearer-token authentication; unauthenticated health check reveals no storage details.
- Loopback-only host binding by default; no public listing, anonymous access, or delete endpoint.
- Non-root container, read-only container filesystem, dropped Linux capabilities, resource limits, and persistent bind-mounted data.
- Offline backup script stops writes for a consistent archive and requires a destination on a different filesystem.

## Deploy on a machine Everything Hub controls

A persistent machine and dedicated disk are required. The software is free; hardware, electricity, connectivity, and hosted compute are not automatically free. No cloud server or paid service is provisioned by this repository.

1. Mount a dedicated filesystem at /srv/utopia and verify it with lsblk -f, findmnt /srv/utopia, and df -h /srv/utopia. Do not proceed if the mount is absent or is the OS root disk.
2. Create /srv/utopia/data owned by UID/GID 10001 with restrictive permissions.
3. Copy .env.example to .env, generate a random UTOPIA_API_TOKEN of at least 32 characters, and protect .env with chmod 600.
4. Build and start with docker compose -f compose.yml up -d --build.
5. Verify curl -fsS http://127.0.0.1:59000/healthz and docker compose -f compose.yml ps.
6. Keep the API private. Connect applications over the same host or a private authenticated network; do not expose port 59000 directly to the internet.
7. Back up to a physically or administratively separate disk with bash backup.sh /path/on/backup-disk. Keep another encrypted off-site copy and test restoration.

## API

Set TOKEN from the private .env. The object key is its lowercase SHA-256 digest.

    TOKEN='your-secret-token'
    FILE='example.bin'
    HASH="$(sha256sum "$FILE" | awk '{print $1}')"
    curl -fsS -X PUT -H "Authorization: Bearer ${TOKEN}" -H 'Content-Type: application/octet-stream' --data-binary "@${FILE}" "http://127.0.0.1:59000/v1/objects/${HASH}"
    curl -fsS -H "Authorization: Bearer ${TOKEN}" "http://127.0.0.1:59000/v1/objects/${HASH}" -o restored.bin

## Reliability limits

The first build is a single-node storage vault, not a redundant datacenter. A single disk or host failure can interrupt service. A second physically separate replica, independent backup media, off-site copy, UPS, disk-health monitoring, and tested restore procedure are mandatory before storing the only copy of critical data. RAID alone is not a backup. The API deliberately has no delete endpoint and no automatic cleanup policy.

UTOPIA_MAX_OBJECT_BYTES limits each upload, not total disk use. Monitor free space externally and alert before 20% remains. Never run cleanup against object storage without a verified backup and explicit retention policy.

## Integration status

This service is built and testable but is not deployed, connected to Everything Hub search, or holding production data. The existing eh_quad database remains separate. First integration must be additive: write new immutable blobs to Utopia, retain source/index manifests in the crawler repository, then shadow-test reads. No database cutover or bulk migration occurs automatically.
