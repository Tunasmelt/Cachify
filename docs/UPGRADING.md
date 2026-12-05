---
doc: UPGRADING
status: living
---

# Upgrading

Steps for upgrades that need more than pulling a new image. Release-by-release changes are in
[CHANGELOG.md](CHANGELOG.md).

## Postgres 17 to 19 (docker compose)

Applies when updating a compose deployment from a Cachify version whose `docker-compose.yml`
runs `postgres:17` (0.1.2 and earlier) to one that runs `postgres:19` (M6.16, ADR-039). The
new compose file mounts a new `postgres` volume, so without these steps the gateway starts on
an empty database; the old data is not touched and stays in `cachify_pgdata`.

A major version cannot read the previous one's data files, so the data is dumped from 17 and
restored into 19. Records are hashes, token counts and labels (no prompt text), and the
retention job keeps at most `PCG_RECORD_RETENTION_D` days of them (default 30), so the dump is
usually small. The gateway is stopped for the duration; clients cannot reach their providers
through it until step 6.

Rehearsed on 2026-12-05 with the pinned `postgres:17-alpine` (17.12) and `postgres:19-alpine`
(19.0) images: 120 requests with segments and bust events at migration 0010, restored with
matching counts and indexes, no schema drift against the gateway's models, writes and the
retention job working on 19, and the rollback in step 8 returning all 120 rows on 17.

### Why a new volume

From 18 on, the official image keeps its data in a version-specific directory,
`/var/lib/postgresql/19/docker`, and expects the volume mounted at `/var/lib/postgresql`.
Postgres 17 kept it in `/var/lib/postgresql/data`, which is where `docker-compose.yml` mounts
the `pgdata` volume today. So:

- Bumping only the image (as #52 does) leaves the volume at the old path. Postgres 19 then
  writes its data outside the named volume, to an anonymous one that is lost when the
  container is recreated.
- Mounting the existing `pgdata` volume at `/var/lib/postgresql` does not work either: the
  19 image finds the 17 data in it and exits at startup with an error pointing to
  docker-library/postgres#1259.

The upgrade therefore restores into a new volume, `postgres`, mounted at `/var/lib/postgresql`,
and leaves `pgdata` untouched as the way back. The compose change is:

```diff
   db:
-    image: postgres:17-alpine@sha256:...
+    image: postgres:19-alpine@sha256:...
     volumes:
-      - pgdata:/var/lib/postgresql/data
+      - postgres:/var/lib/postgresql
 volumes:
-  pgdata:
+  postgres:
```

Docker prefixes volumes with the compose project name, so on disk they are `cachify_pgdata`
(17) and `cachify_postgres` (19). Run every command below from the directory holding
`docker-compose.yml` and `.env`.

### Steps

1. **Stop the gateway and dump the database**, still on the old compose file:

   ```sh
   docker compose stop gateway
   docker compose exec -T db psql -U pcg -d pcg -tAc "select count(*) from requests"
   docker compose exec -T db pg_dump -U pcg -d pcg -Fc > cachify-pg17.dump
   head -c 5 cachify-pg17.dump    # prints PGDMP
   ```

   Note the request count. Keep the dump until step 9.

2. **Stop the stack without removing volumes.** Never add `-v` here: it would delete
   `cachify_pgdata`.

   ```sh
   docker compose down
   ```

3. **Switch to the new compose file**: update to the Cachify version whose `docker-compose.yml`
   uses `postgres:19` and the `postgres` volume (the release after 0.1.2).

4. **Start Postgres 19 alone.** It initializes an empty `pcg` database in the new volume:

   ```sh
   docker compose up -d db
   docker compose exec -T db pg_isready -U pcg -d pcg    # repeat until "accepting connections"
   ```

5. **Restore the dump and check it:**

   ```sh
   docker compose exec -T db pg_restore -U pcg -d pcg --no-owner --exit-on-error \
     --single-transaction < cachify-pg17.dump
   docker compose exec -T db psql -U pcg -d pcg -tAc "select count(*) from requests"
   docker compose exec -T db psql -U pcg -d pcg -tAc "select version_num from alembic_version"
   ```

   The count must match step 1. `--single-transaction` means a failed restore leaves the
   database empty rather than half-restored; fix the cause and run step 5 again.

6. **Start the gateway.** It runs any pending migrations at startup (ADR-003):

   ```sh
   docker compose up -d
   curl -fsS http://127.0.0.1:${PCG_PORT:-8080}/pcg/health
   ```

7. **Watch it for a while**: `/pcg/metrics` or the dashboard should show the restored history
   and new requests arriving.

8. **To roll back** before step 9: `docker compose down`, restore the old `docker-compose.yml`
   (`postgres:17`, `pgdata:/var/lib/postgresql/data`) and `docker compose up -d`. The old
   volume was never written to after step 1, so it comes back exactly as it was; records the
   gateway wrote on 19 are not carried back.

9. **Once you are sure**, delete the old volume and the dump. This cannot be undone:

   ```sh
   docker volume rm cachify_pgdata
   rm cachify-pg17.dump
   ```

### Not covered

- A Postgres you run yourself (not this compose file): the same dump and restore applies,
  with your own host, user and database names. `pg_upgrade` is an alternative there.
- Downtime-free upgrades. Records are diagnostic data, so a short stop of the gateway was
  judged acceptable; a deployment that cannot stop the gateway would need logical
  replication, which this project does not provide.
