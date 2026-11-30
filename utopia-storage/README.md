# Utopia Disk Storage Center
A self-hosted, immutable object store for Everything Hub. It is separate from the managed PostgreSQL control database and stores objects by SHA-256 digest. Identical uploads deduplicate. Docker binds the API to loopback only.

## MVP features
- Authenticated upload, download and statistics.
- SHA-256 addressing; atomic writes and fsync before acknowledgement.
- SQLite metadata using WAL and FULL synchronous durability.
- Immutable objects; no delete or overwrite API.
- 256 MiB default upload ceiling, configurable by environment.
- Persistent named volume; non-root container; read-only root filesystem; dropped capabilities.
- Health endpoint reveals readiness only.

This is a single-node storage service, not yet a replicated cluster. A Docker volume is persistence, not a backup. Do not describe the Mirror layer as complete until an independently located second copy and restore test exist.

## Deploy on a host you control
Requirements: Linux, Docker Engine, Compose plugin, and a dedicated mounted data disk.
1. Copy this directory to that host.
2. Create a private .env containing UTOPIA_STORAGE_TOKEN with a unique random value of at least 32 characters. Optionally set UTOPIA_MAX_OBJECT_BYTES.
3. Check disk and mount capacity with df -h. Keep the data volume on a dedicated disk if possible.
4. Run docker compose up -d --build, then docker compose ps.
5. Verify curl -fsS http://127.0.0.1:58100/healthz.

Never commit .env or expose the token in browser code. Put an authenticated gateway in front for remote access; never expose this API or PostgreSQL directly to the internet.

## API
Upload: curl -fsS -H "Authorization: Bearer $UTOPIA_STORAGE_TOKEN" -H "Content-Type: application/octet-stream" --data-binary @FILE http://127.0.0.1:58100/v1/objects
Download by returned digest: curl -fsS -H "Authorization: Bearer $UTOPIA_STORAGE_TOKEN" http://127.0.0.1:58100/v1/objects/SHA256 -o restored.bin
Stats: curl -fsS -H "Authorization: Bearer $UTOPIA_STORAGE_TOKEN" http://127.0.0.1:58100/v1/stats

## Safety and next stage
The service never accepts client paths, validates object IDs, rejects oversized bodies, and never overwrites existing objects. It has no delete endpoint. Back up both /data/objects and /data/metadata.sqlite3 consistently; use SQLite's backup API for metadata, copy immutable objects, keep backups off-host and test restore.

Next: deploy on an owned host with a dedicated disk; test upload/download/hash; add a second off-host replica and restore drills; add an eh_quad adapter storing object IDs, sizes, media types and rights status. Object bytes stay in Utopia. Only then route crawler artifacts or approved media to it.

Utopia is not yet deployed or connected to production Everything Hub. It does not replace eh_quad relational search. It is the controlled storage foundation, with public search fallback remaining independent.
