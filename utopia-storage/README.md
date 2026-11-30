# Utopia Disk Storage Center

Utopia is Everything Hub's self-controlled, content-addressed object store. It
keeps large files on independent disks and stores only metadata, hashes,
versions, and replica locations in the dedicated PostgreSQL schema
`utopia_storage`. It is separate from Dog Tag Day data.

## Safety model

- Two independent physical filesystems are mandatory for writes. Two folders
  on one disk do not count as redundancy.
- Every object is SHA-256 addressed, written to both disks, flushed with
  `fsync`, and atomically renamed before its SQL metadata is committed.
- Object versions are retained. Delete requests are soft deletes; disk blocks
  are not automatically reclaimed.
- Reads verify the content hash and try the other replica if one copy is absent
  or corrupt.
- Database/API ports bind to loopback only. No public Postgres port is opened.
- Uploads default to a 100 MiB limit. Increase only after capacity and abuse
  controls are reviewed.
- Backups must be copied off-host and restores tested. RAID or two partitions
  on one physical device are not a backup.

## Hardware layout

Mount two independently failing disks on the host:

- `/srv/utopia/disk-a`
- `/srv/utopia/disk-b`

Create the mount directories with ownership for the unprivileged container user
(UID/GID 10002), then mount the disks and verify they report different device
IDs:

```sh
sudo install -d -m 0750 /srv/utopia/disk-a /srv/utopia/disk-b
# Mount the two physical disks at those paths, then:
sudo chown 10002:10002 /srv/utopia/disk-a /srv/utopia/disk-b
sudo chmod 0750 /srv/utopia/disk-a /srv/utopia/disk-b
stat -c '%d %n' /srv/utopia/disk-a /srv/utopia/disk-b
```

Both disks must be independently failing devices. The service reports total,
used, and free bytes for each disk and refuses new writes if either disk would
fall below the configurable 1 GiB free-space reserve
(`UTOPIA_MIN_FREE_BYTES`). A third, separately located destination is
required for off-host backups. Do not use a cloud volume or provider unless
its cost and ownership have been explicitly approved.

## Database setup

Utopia runs its own PostgreSQL 17 metadata database in a separate
`utopia-db` container and named volume. It does not depend on, replace, or
alter the `eh_quad` database. The object bytes live on the two independent
disk mounts; Utopia's metadata database stores hashes, versions, and replica
locations. The restricted `utopia_storage_api` role is created only inside
the Utopia metadata database and never receives superuser or RLS bypass.

## Start

1. Copy `database/.env.example` to `database/.env` on the private host and set unique
   random URL-safe secrets for the Utopia DB password and API token.
2. Mount two independent disks at the paths above.
3. From the repository root, run `bash utopia-storage/host-preflight.sh --deploy`. This verifies the two mounts resolve to separate physical disks, checks free-space reserves and ownership, validates the Compose configuration, and only then starts the stack. Compose starts the
   Everything Hub database/search stack separately from Utopia's own metadata
   database and replicated object-storage service.
4. Check `docker compose ps` and `curl -fsS http://127.0.0.1:58081/healthz`.
   Readiness stays false until both independent disks and PostgreSQL are ready.
5. Open the private control panel at `http://127.0.0.1:58081/control` and enter
   the storage API token to inspect disk capacity, redundancy, and object
   counts. The token is held only in the page's memory.
6. Upload using an authenticated PUT to
   `http://127.0.0.1:58081/v1/objects/{bucket}/{key}`.

Example:

```sh
curl -X PUT -H "Authorization: Bearer $UTOPIA_STORAGE_API_TOKEN" \
  -H "Content-Type: application/octet-stream" \
  --data-binary @sample.bin \
  http://127.0.0.1:58081/v1/objects/indexes/sample.bin
```

## Current boundary

This repository change builds the service, schema, and deployment wiring. It
does not provision physical disks, a server, DNS, or a public endpoint. The
current account has no DigitalOcean droplets, and no infrastructure is
created or billed by this change. Utopia is not live until it is deployed on a
host with two independent disks and passes the health and read/write tests.
