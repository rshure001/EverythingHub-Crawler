# Run Everything Hub's own PostgreSQL database

This stack runs two independent PostgreSQL 17 databases:
Everything Hub's own `eh_quad` database for search/catalog intelligence, and
Utopia's separate metadata database for disk-object hashes, versions, and
replica locations. Utopia's database outage cannot directly take down the
`eh_quad` database, and vice versa. Dog Tag Day data is not part of this stack.

## First initialization

1. Install Docker Engine and the Docker Compose plugin on a private host.
2. Copy `database/.env.example` to `database/.env` and set unique long random secrets for the
   database administrator, search API, Utopia storage DB login, and Utopia
   API token. Keep database passwords URL-safe. Never commit .env.
3. Create mount points owned by the unprivileged Utopia container UID/GID
   10002, mount two independently failing physical disks, and verify their
   device IDs differ:

```sh
sudo install -d -m 0750 /srv/utopia/disk-a /srv/utopia/disk-b
# Mount the physical disks, then grant the container UID access:
sudo chown 10002:10002 /srv/utopia/disk-a /srv/utopia/disk-b
sudo chmod 0750 /srv/utopia/disk-a /srv/utopia/disk-b
stat -c '%d %n' /srv/utopia/disk-a /srv/utopia/disk-b
```

   The API reports per-disk total/used/free capacity and blocks writes that
   would leave less than the 1 GiB default reserve. Override with
   UTOPIA_MIN_FREE_BYTES only after setting an intentional capacity policy.
4. From the repository root, run:

```sh
bash utopia-storage/host-preflight.sh --deploy
docker compose --env-file database/.env -f database/docker-compose.yml ps
docker compose --env-file database/.env -f database/docker-compose.yml logs --tail=50 everythinghub-db
docker compose --env-file database/.env -f database/docker-compose.yml logs --tail=50 everythinghub-search
docker compose --env-file database/.env -f database/docker-compose.yml logs --tail=50 utopia-storage
```

On a brand-new Everything Hub named volume, PostgreSQL initialization scripts
run in order:
1. init/000_roles.sql creates trusted service and restricted search roles.
2. 002_eh_quad_schema.sql creates the page index, search RPC and crawler state.
3. 003_eh_quad_intelligence.sql creates intelligence and feedback tables.
4. 004_eh_quad_feedback_cursor.sql adds the monotonic feedback cursor.
5. 005_eh_quad_catalogs.sql creates catalog metadata and records.
6. init/050_search_role.sh configures the read-only search API role and RLS.

On Utopia's separate `utopia_pgdata` volume, its own initialization creates
the restricted `utopia_storage_api` login and then applies
`utopia-storage/009_utopia_storage.sql` to create the `utopia_storage`
schema and policies. The legacy 001_everythinghub_core.sql is intentionally
not mounted.

## Services and security

- Everything Hub PostgreSQL is bound only to 127.0.0.1:55432.
- Utopia metadata PostgreSQL has no published host port; only the private
  Compose network can reach it.
- Search API is bound only to 127.0.0.1:58080.
- Utopia object API is bound only to 127.0.0.1:58081.
- Search connects to the Everything Hub database as eh_search_api; Utopia
  connects to its own metadata database as utopia_storage_api. Neither API
  role is a database administrator or has RLS bypass.
- Utopia writes SHA-256-addressed objects to both disks, fsyncs and atomically
  renames each replica, then commits versioned metadata. It refuses writes if
  two independent filesystem devices are not present.
- Object deletion is soft-delete only. No automatic garbage collection runs.
- Keep all ports private. Never expose PostgreSQL directly to the internet.

## Utopia quick test

```sh
curl -fsS http://127.0.0.1:58081/healthz
curl -X PUT -H "Authorization: Bearer $UTOPIA_STORAGE_API_TOKEN" \
  -H "Content-Type: application/octet-stream" --data-binary @sample.bin \
  http://127.0.0.1:58081/v1/objects/indexes/sample.bin
curl -H "Authorization: Bearer $UTOPIA_STORAGE_API_TOKEN" \
  http://127.0.0.1:58081/v1/objects/indexes/sample.bin -o restored.bin
sha256sum sample.bin restored.bin
```

## Backups

Create a compressed logical backup:
```sh
docker compose exec -T everythinghub-db pg_dump -U everythinghub -d everythinghub -Fc > everythinghub-$(date -u +%Y%m%dT%H%M%SZ).dump
docker compose exec -T utopia-db pg_dump -U utopia_admin -d utopia -Fc > utopia-metadata-$(date -u +%Y%m%dT%H%M%SZ).dump
```
Back up both Utopia object-disk contents and the separate Utopia metadata
database to a third, independently located destination. Keep the Everything
Hub `eh_quad` backup separate. Two local object replicas are not an off-host
backup. Test restores of the databases and object files together. Do not
delete either named PostgreSQL volume or either storage disk.

## Existing volumes and safe upgrades

PostgreSQL initialization scripts run only when the data directory is empty.
For an existing volume, take and verify a backup, create the restricted
utopia_storage_api role, and apply utopia-storage/009_utopia_storage.sql
manually as the database owner. Do not run docker compose down -v or reset
existing data. Keep managed and self-hosted databases separate until a
controlled shadow test and explicit cutover approval.

## Current boundary

This repository contains the Utopia service, schema, tests, and Compose
wiring. It does not provision physical disks, a server, DNS, or a public
endpoint. The storage center is not live until deployed on a host with two
independent disks and its read/write/hash checks pass.
