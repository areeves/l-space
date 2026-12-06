# Deploying l-space

How to run l-space in Docker, on Postgres, behind HTTPS, how to check a deployment, and how to
back it up. The short version is in the [README](../README.md); this is the full reference.
For settings, accounts and the API see [REFERENCE.md](REFERENCE.md).

## Running it

```bash
# Docker (app + Ollama, SQLite in the l-space-data volume)
make up
make pull-model      # one-time model download

# Docker on Postgres: an opt-in overlay adds a Postgres 16 service and points the app at it
export POSTGRES_PASSWORD=$(openssl rand -hex 24)   # letters and digits: it goes into a URL
make up-postgres
```


`compose.postgres.yaml` keeps the database off the host's network (no published port; only the
app reaches it), stores it in the named volume `postgres-data`, makes the app wait for the
database's healthcheck, and sets `L_SPACE_DATABASE_URL` for the app. The schema is migrated on
start, as on SQLite. The database must be UTF-8 (the service is created that way; a SQL_ASCII
database fails at connect). Moving an existing SQLite library across is not automatic: import
the CSV again into the new database. Switching back to plain `make up` uses SQLite again; the
two databases are separate.

**The images.** `docker compose` builds the `runtime` image: the app and the Postgres driver,
run as a non-root user (`lspace`, uid 10001) with one worker, a healthcheck on `/health`, and no
tests, evals, sample data or dev tools. `docker build --target dev -t l-space-dev .` builds the
other one, with all of those, for `docker run --rm l-space-dev pytest`. Both install the exact
dependency versions in `constraints.txt` (CI does too), so a rebuild is the same software;
`make lock` rewrites the file (Python 3.12, a clean environment) when `pyproject.toml`
changes, and pulling in newer versions is a deliberate commit. Ollama is pinned to the version
in `compose.yaml`.

**Moving to the volume.** Because the app is no longer root, SQLite now lives in the named
volume `l-space-data` instead of the `./data` folder (a folder owned by you is not writable by
it). To keep an existing library, copy it across once, before the first `make up`:

```bash
docker compose run --rm --no-deps -T app sh -c 'cat > /app/data/l-space.db' < data/l-space.db
```

(The file goes in on standard input rather than as a mounted folder, so it also works where Docker
runs on another side of a boundary from your shell, such as the Windows `docker.exe` from WSL.)

**HTTPS.** `make up` serves plain HTTP on port 8000: the development mode, for your own machine.
For anything reachable by others, `make up-proxy` (`compose.proxy.yaml`) puts Caddy in front:

```bash
L_SPACE_DOMAIN=books.example.com make up-proxy     # DNS must point here; ports 80 and 443 open
```

Caddy gets and renews a Let's Encrypt certificate itself and redirects HTTP to HTTPS (without
`L_SPACE_DOMAIN` it serves `https://localhost` with a certificate from its own CA, which browsers
warn about). The app's port is no longer published, so Caddy is the only way in; that is what
makes it safe for the overlay to set `L_SPACE_TRUST_X_FORWARDED_FOR=true` (it is on nowhere
else), because Caddy replaces the header with the one address it saw. The app only answers to
`L_SPACE_DOMAIN` (`L_SPACE_ALLOWED_HOSTS`). Once HTTPS works, also set `L_SPACE_HSTS_SECONDS`
(for example `31536000`; browsers then refuse plain HTTP for that long). Combine with Postgres by
listing both overlays: `docker compose -f compose.yaml -f compose.postgres.yaml -f
compose.proxy.yaml up --build`. The proxy waits up to five minutes for a model answer, longer
than the app's own gate.

## Checking a deployment

`make smoke` (`scripts/smoke.sh`) builds the real stack under its own compose project (so it
never touches your volumes), waits for the healthcheck, creates an account in the container,
and then uses it from the outside with curl: login, import, paging, the security headers, a
clean 503 from `/ask` with no model, a non-root container, Ollama's port closed, a restart,
and a backup and restore round trip; then it tears everything down and exits non-zero if any
check failed. `make smoke MODE=postgres` and `MODE=proxy` run the same checks through the
Postgres and Caddy overlays; `WITH_MODEL=1 make smoke` also pulls the model and asks a real
question (slow). Port 8000 must be free (stop your own stack first).

## Backups

The database holds every account, password hash and library, so back it up and **practise a
restore**. Do not copy a SQLite file while the app runs (the copy can be torn mid-write), and
do not back up by copying the volume's directory. The backup is a file with password and session
hashes in it: keep it private (`chmod 600`) and off shared storage.

**SQLite.** `l-space backup NEW_FILE` writes a consistent snapshot through SQLite (`VACUUM
INTO`), safe while the app runs (it takes only a read lock, so an import in progress is not
included until it commits). It never overwrites a file, writes under a temporary name, checks the
copy with SQLite's integrity check, makes it readable by its owner only, and only then gives it
its final name; it neither migrates nor creates anything. Locally:

```bash
l-space backup backups/l-space-$(date +%F).db
```

In Docker the database is in the `l-space-data` volume, so snapshot inside the container (not
into the volume, which is the thing being protected) and stream the file out:

```bash
docker compose exec -T app l-space backup /tmp/backup.db
docker compose exec -T app cat /tmp/backup.db > "l-space-$(date +%F).db"
docker compose exec -T app rm /tmp/backup.db
```

(`docker compose cp` works on a plain Linux or macOS install, but fails with the Windows
`docker.exe` run from WSL, which reads `/tmp/...` as `C:\tmp\...`; streaming works everywhere.)

To restore: stop the app, put the file in place as the app's user, start it. The app checks the
schema on start (migrating an older backup forward):

```bash
docker compose stop app
docker compose run --rm --no-deps -T app sh -c 'cat > /app/data/l-space.db' < l-space-2026-12-04.db
docker compose start app
```

**Postgres.** `l-space backup` refuses and points here; use `pg_dump` in the database
container (add `export COMPOSE_PATH_SEPARATOR=: COMPOSE_FILE=compose.yaml:compose.postgres.yaml` first, so compose sees
the `db` service):

```bash
docker compose exec -T db pg_dump -U l_space -Fc l_space > "l-space-$(date +%F).dump"
```

To restore, stop the app, load the dump over the database (`--clean --if-exists` drops what is
there first), start the app:

```bash
docker compose stop app
docker compose exec -T db pg_restore -U l_space --no-owner --clean --if-exists -d l_space \
    < l-space-2026-12-04.dump
docker compose start app
```

Nothing else needs a backup: the model volume is re-downloadable (`make pull-model`) and the
caches and rate-limit counters live in memory. How often is up to you; a cron job running the
commands above is enough. A backup you have never restored is a hope, not a backup.

