# Utopia Disk Storage Center

Utopia is Everything Hub's provider-independent, two-disk object vault. It is deliberately independent of PostgreSQL: object bytes and metadata are stored and replicated on two distinct physical filesystems. It does not depend on eh_quad or PostgreSQL to accept uploads, retrieve objects, or report readiness.

## Safety model
- Two independently mounted physical filesystems are mandatory. Two folders or partitions on one physical device do not count.
- Every object is SHA-256 addressed, written to both disks, flushed with fsync, and atomically renamed.
- Metadata is stored in a local SQLite catalog on EACH disk; metadata writes are mirrored to both disks before success is returned.
- Reads verify hashes and try the other replica if one copy is absent or corrupt.
- Versions are retained. Deletes are soft deletes; disk blocks are not automatically reclaimed.
- API and database/search ports bind to loopback only. No public storage port is exposed.
- Uploads default to 100 MiB. Increase only after capacity and abuse controls are reviewed.
- A third separately located destination is required for off-host backups.

## Hardware layout
Mount two independent disks at /srv/utopia/disk-a and /srv/utopia/disk-b.
Utopia resolves each mount through Linux sysfs to its underlying block-device identity. Separate folders or partitions on the same physical disk do not qualify; unknown or virtual backing devices fail closed. If the underlying devices are not provably distinct, Utopia refuses writes. Keep at least 1 GiB free on each disk by default. Do not format a disk containing existing data.

## Start
1. Prepare the two mounts and create directories owned by UID/GID 10002.
2. Set UTOPIA_STORAGE_API_TOKEN in the private database/.env file to a unique random value of at least 32 characters. Set reserve and object-size limits if needed.
3. From the repository root, run bash utopia-storage/host-preflight.sh --deploy. This verifies mount points, distinct physical disk ancestry, ownership, free-space reserve, and Compose configuration before deployment.
4. Verify docker compose ps utopia-storage and curl -fsS http://127.0.0.1:58081/healthz.
5. Open the private control panel at http://127.0.0.1:58081/control. Enter the token to inspect disk health, capacity, object counts, and redundancy; the page keeps the token in memory only.
6. Keep the API private. Remote access must use a separately authenticated private gateway. Never expose it directly to the internet.

Utopia has no dependency on the failing managed PostgreSQL service. Its object bytes and authoritative metadata are mirrored to SQLite catalogs on the two storage disks.

## API
PUT /v1/objects/{bucket}/{key} with Authorization: Bearer TOKEN and a request body stores a new immutable content version. GET returns the latest active version; HEAD returns metadata. DELETE is a soft delete only. /v1/stats reports stored objects. /healthz reports readiness and disk topology without exposing object names.

## Backups and recovery
Run bash utopia-storage/backup.sh /path/on/a-third-disk to stop writes and create a checksummed archive of both disk mounts. The destination must be on a third filesystem, separate from both object disks. Keep an encrypted off-site copy and test restoration. Two disks in one host protect against a single disk failure, not theft, fire, host loss, or site outage. RAID alone is not a backup.

## Integration status
The software and two-disk architecture are committed to the repository and covered by CI. Physical disks and a host have not been provisioned or mounted from this chat; therefore the live service is not yet deployed. No paid cloud server was created. Utopia does not replace the eh_quad relational search engine; it gives Everything Hub a storage layer that remains available when PostgreSQL fails.
