# OpenHangar — Self-Hosting Guide

This guide covers everything you need to deploy and operate OpenHangar on
your own Docker host.

> **New to self-hosting?** The [Raspberry Pi guide](raspberry-pi.md) walks
> you through the entire process — from blank SD card to working installation
> — with every command spelled out and no decisions left to you. It also
> covers [HTTPS on your own network](raspberry-pi.md#local-https),
> with no domain name and nothing exposed to the internet.

---

## Prerequisites

- Docker and Docker Compose installed on the host. The reference stack uses
  Compose `include`, so it requires Docker Compose v2.20.0 or later.
- A PostgreSQL database (easiest: an `openhangar-db` service in the same Compose file).
- *(Optional)* A reverse proxy such as Traefik or nginx for HTTPS.

---

## Install with one command

OpenHangar's image carries its own installer. In an **empty** folder on the
Docker host:

```bash
mkdir openhangar && cd openhangar
docker run --rm -it --user "$(id -u):$(id -g)" -v "$PWD:/install" \
  -e DOCKER_GID="$(stat -c %g /var/run/docker.sock)" \
  ghcr.io/e2jk/openhangar:latest init
docker compose up -d
```

It asks two or three questions, then prints the setup link to open once
`openhangar-web` is healthy (`docker compose ps`). It offers two setups:

- **traefik**: a public site with its own name and HTTPS from Let's Encrypt,
  behind the bundled Traefik. First point the name at the server (an A or
  AAAA record), with ports 80 and 443 reachable from the internet. The
  installer says what the name resolves to now.
- **local**: plain HTTP, on this machine only (127.0.0.1, the default) or on
  your local network. Don't expose this one to the internet.

What it writes, all in the folder you ran it in:

- `docker-compose.yml`, the reference stack for that setup
  ([`docker/docker-compose.yml`](../docker/docker-compose.yml) or
  [`docker/docker-compose.local.yml`](../docker/docker-compose.local.yml)), and
  `openhangar-managed/openhangar.yml` ([the managed database](#the-managed-database)).
- `traefik/dynamic.yml` ([TLS configuration](#tls-configuration)), traefik setup only.
- `.env`, readable only by you, with a random database password, session key
  and **setup token**: the setup page opens only through the printed link, so
  nobody else can claim the new instance first.
- The data folders, `openhangar/data/`.

**Backups** are encrypted from day one. The installer creates an
[age](https://age-encryption.org) key pair, keeps only the public key
(`OPENHANGAR_BACKUP_RECIPIENT`), and shows the private key **once**: store it
in your password manager or anywhere off this server, because it's the only
way to restore a backup. To use a key pair of your own instead, pass
`--backup-recipient age1…`.

Each question has a flag, for a script or an AI agent: `--mode traefik
--hostname hangar.example.org --acme-email you@example.org`, or `--mode local
[--bind <address> --port <port> --lan-host <name>]`, and `--yes` for no
questions at all (it then fails on anything missing). `--help` lists them.
The `--user` part makes the files yours rather than root's. `DOCKER_GID`
passes the Docker socket's group as a number: the installer itself gets no
access to Docker, which is why you start the stack yourself.

For non-interactive automation, omit Docker's `-i` and `-t` flags and
pass `--yes`. To keep private values out of captured output, pass an
existing age public key with `--backup-recipient` and add
`--no-print-secrets`. The user can read the setup token privately from
`.env`. If you need the installer to generate a backup key, run it in a
private terminal. A non-interactive run prints the key once without
waiting for confirmation.

To check the image's signature before running it, see
[Image signature verification](#image-signature-verification).

**An existing install is never touched.** `init` refuses a folder that
already holds a `docker-compose.yml`, a `.env` or data. To check an install,
whether the installer wrote it or you did, run `doctor` in its folder. It
lists what differs from the reference setup and changes nothing:

```bash
docker run --rm --user "$(id -u):$(id -g)" -v "$PWD:/install:ro" \
  -e DOCKER_GID="$(stat -c %g /var/run/docker.sock)" \
  ghcr.io/e2jk/openhangar:latest doctor
```

It reports, among other things: a setting in `.env` that the compose file
never passes to the app, a placeholder or empty secret, a mounted file that's
missing (or that Docker replaced with a folder), a wrong Docker socket group,
and a public site with no setup token.

---

## Quick start

To set it up by hand instead of with the installer: the `docker/` folder
ships with ready-made example files for a production deployment behind a [Traefik](https://traefik.io/) reverse proxy:

| File | Purpose |
|---|---|
| [`docker/docker-compose.yml`](../docker/docker-compose.yml) | Production Compose stack (Traefik + PostgreSQL) |
| [`docker/openhangar-managed/openhangar.yml`](../docker/openhangar-managed/openhangar.yml) | The database, included by the Compose stack ([the managed database](#the-managed-database)) |
| [`docker/traefik/dynamic.yml`](../docker/traefik/dynamic.yml) | Traefik's TLS settings, mounted as a file |
| [`docker/.env.example`](../docker/.env.example) | All environment variables with documented defaults |

1. From the repository checkout, copy these files to your deployment
   directory before the first `docker compose up`. If the Traefik file is
   missing, Docker creates a directory at that path. If that already
   happened, remove the empty directory before copying the file.
   ```bash
   mkdir -p /your/deploy/path/traefik
   cp docker/traefik/dynamic.yml /your/deploy/path/traefik/
   cp docker/docker-compose.yml /your/deploy/path/
   cp -r docker/openhangar-managed /your/deploy/path/
   cp docker/.env.example /your/deploy/path/.env
   ```
2. Edit the deployment directory's `.env` and set `TRAEFIK_ACME_EMAIL`,
   `OPENHANGAR_HOSTNAME`, `OPENHANGAR_POSTGRES_PASSWORD`, and
   `OPENHANGAR_SECRET_KEY`. Point the hostname's DNS at the server and make
   ports 80 and 443 reachable for HTTPS. Set `SOCKET_PROXY_DOCKER_GID` to
   the number returned by this command on the Docker host:

   ```bash
   stat -Lc '%g' /var/run/docker.sock
   ```

   Generate an initial setup token with `openssl rand -hex 16` and set
   `OPENHANGAR_SETUP_TOKEN` before exposing the new instance. Keep the token
   private until you create the first account.

   For encrypted backups, set `OPENHANGAR_BACKUP_RECIPIENT` to an age
   public key and keep the private key off the server. Existing deployments
   can still use the legacy `OPENHANGAR_BACKUP_ENCRYPTION_KEY`. See the
   [backup guide](backup_restore.md) for key setup and recovery.

3. *(Optional but recommended)* Verify the published image is genuinely
   signed by this repository's CI before starting the stack — see
   ["Image signature verification"](#image-signature-verification) below
   for the command and what a failure means.
4. From the deployment directory, start the stack:
   ```bash
   docker compose up -d
   ```
   Use `docker compose ps` to check the web container's health. The
   in-container [readiness probe](#health-checks) checks database access.
   Avoid whole-stack `up --wait`: Compose can report a successful exit
   from the database role job as a startup failure.
5. Open `https://<OPENHANGAR_HOSTNAME>/setup?token=<the token>` and create
   the first account. With no setup token, whoever reaches the setup page
   first can become the instance admin. See the
   [configuration reference](configuration.md#openhangar_setup_token).

### Minimal setup (no reverse proxy)

Save this as `docker-compose.yml` to run locally without Traefik. Replace
both copies of `changeme` with the same random database password and set
a random session key (for example, generate each with `openssl rand -hex 32`).

```yaml
services:
  openhangar-db:
    image: postgres:19
    environment:
      POSTGRES_DB: openhangar
      POSTGRES_USER: openhangar
      POSTGRES_PASSWORD: changeme
    volumes:
      # PostgreSQL 18+ images: mount /var/lib/postgresql, not .../data
      - db_data:/var/lib/postgresql
    healthcheck:
      test: ["CMD-SHELL", "pg_isready -h 127.0.0.1 -U openhangar -d openhangar"]
      interval: 5s
      timeout: 3s
      retries: 12

  openhangar-web:
    image: ghcr.io/e2jk/openhangar:latest
    depends_on:
      openhangar-db:
        condition: service_healthy
    environment:
      OPENHANGAR_DATABASE_URL: postgresql://openhangar:changeme@openhangar-db/openhangar
      OPENHANGAR_ENV: production
      OPENHANGAR_SECRET_KEY: change-this-to-a-long-random-string
      # This minimal example publishes the app directly.
      OPENHANGAR_PROXY_HOPS: 0
      # OPENHANGAR_SESSION_COOKIE_SECURE: "false" # LAN-only HTTP testing
      # OPENHANGAR_TRUSTED_HOSTS: hangar.example.com,localhost,127.0.0.1
    volumes:
      - ./openhangar/data/uploads:/data/uploads
      - ./openhangar/data/backups:/data/backups
    ports:
      - "127.0.0.1:5000:5000"
    # The reference compose's hardening: read-only code, no privilege
    # escalation or capabilities, bounded processes, memory and logs.
    read_only: true
    tmpfs:
      - /tmp
    security_opt:
      - "no-new-privileges:true"
    cap_drop:
      - ALL
    pids_limit: 256
    mem_limit: 1g
    logging:
      driver: json-file
      options:
        max-size: "10m"
        max-file: "3"

volumes:
  db_data:
```

Create the bind-mount directories before starting. The web container
runs as uid and gid `1000`, so both folders must be writable by that user:

```bash
mkdir -p openhangar/data/uploads openhangar/data/backups
sudo chown 1000:1000 openhangar/data/uploads openhangar/data/backups
docker compose up -d
```

Open `http://localhost:5000/setup` on the Docker host. For production
access from other machines, use an HTTPS reverse proxy. If the proxy is on
another host or in a container, arrange network access to the app through
a private interface or shared network and configure the
[trusted proxy hops and hostnames](#forwarded-headers-and-host-validation).

For plain HTTP testing on a private LAN, bind port 5000 to a LAN address
and uncomment `OPENHANGAR_SESSION_COOKIE_SECURE` above. Otherwise a browser
accessing the app over HTTP from another machine won't send the secure
session cookie and setup or login can fail.

---

## Configuration

All settings are provided via environment variables. See the full
[configuration reference](configuration.md) for every available variable.

Key variables to set in production:

| Variable | Why |
|---|---|
| `OPENHANGAR_DATABASE_URL` | PostgreSQL connection string |
| `OPENHANGAR_SECRET_KEY` | Long random string — protects session cookies (`openssl rand -hex 32`) |
| `OPENHANGAR_BACKUP_RECIPIENT` | Preferred age public key for encrypting backups. Store the private key separately |
| `OPENHANGAR_BACKUP_ENCRYPTION_KEY` | Legacy symmetric backup key. Store it separately from the backups |
| `OPENHANGAR_RESTORE_ENCRYPTION_KEY` | *(optional)* Key used only when restoring — set this on a server whose backup key differs from the backup's origin (e.g. restoring a production backup onto a dev server); if unset the restore script prompts interactively |
| `OPENHANGAR_SMTP_HOST` | Required to enable email notifications (also set `OPENHANGAR_SMTP_FROM_ADDRESS`, `OPENHANGAR_SMTP_USER`, `OPENHANGAR_SMTP_PASSWORD`) |

---

## Map tiles

GPS flight tracks are rendered on **OpenStreetMap** by default — no account or
API key required.

For aviation-specific tiles (ICAO-style chart with airspaces, airways, and
airports), OpenHangar supports **OpenAIP**. When an OpenAIP key is configured,
the base map automatically switches to **CartoDB Positron** — a minimal
light-grey rendering of OSM data — so the aeronautical overlay is easy to read
without visual clutter.

![OpenAIP + CartoDB Positron (left) versus default OpenStreetMap (right)](screenshots/map_tiles.png)

*OpenAIP aeronautical overlay on CartoDB Positron (left) versus default OpenStreetMap (right)*

1. Register a free account at [openaip.net](https://www.openaip.net/user/api-clients) and
   generate an API key.
2. In OpenHangar, go to **Settings → Map tiles** and paste the key into the
   *OpenAIP API key* field.
3. Save — all flight-track maps will immediately switch to the CartoDB Positron
   base with the OpenAIP aeronautical overlay.

Removing the key reverts to plain OpenStreetMap.

Alternatively, set `OPENHANGAR_OPENAIP_API_KEY` in your `.env` file and the
container will write the key into the database automatically on every startup
(handy for automated / infrastructure-as-code deployments).

---

## Logbook photo reading (optional)

Pilots can photograph the latest pages of a paper airframe logbook and have
OpenHangar propose the flights written on them; a photo of an hour counter
on the flight form also gets its reading offered (about half a second, even
before the handwriting model is downloaded). The reading happens in a
separate container on your own server: no photo or logbook data is sent to
any outside service, and no API key is needed.

Add the reader to your `docker-compose.yml`, next to the web service:

```yaml
  reader:
    image: ghcr.io/e2jk/openhangar-reader:latest
    restart: unless-stopped
    volumes:
      - reader-models:/models   # the handwriting model, downloaded once
```

declare the volume (`volumes: { reader-models: {} }`), and point the web
container at it in `.env`:

```bash
OPENHANGAR_LOGBOOK_READER_URL=http://reader:8080
```

On its first start the reader downloads its model (about 250 MB, pinned and
checksum-verified); `docker compose ps` shows it healthy once it is ready.
Reading one page takes a few minutes of CPU, and the reader handles one
page at a time. Leave the
variable unset to turn the feature off: photos are then only stored. The
reader's own settings (CPU threads, port, model folder) are in
[Configuration → Logbook reader](configuration.md#logbook-reader).

---

## Backups

OpenHangar produces ZIP backups of the database dump and all uploaded
files — documents, photos, and the original GPS log files kept from every GPS
import (the database itself only stores a simplified track). Configure an
age recipient for encryption, or use a legacy symmetric key during migration.
Without either, archives are unencrypted. See the
[backup & restore guide](backup_restore.md) for setup, recovery and file formats.

**Scheduling and retention are built in** — set `OPENHANGAR_BACKUP_TIME` (and
optionally `OPENHANGAR_BACKUP_RETENTION`) in the reference stack's `.env`,
then apply the changes with `docker compose up -d openhangar-web`. The
container backs itself up daily and prunes old archives with no host-side
cron job required. See [built-in daily scheduling](backup_restore.md#built-in-daily-scheduling-recommended)
for the variables and the two retention schemes (simple count, or
grandfather-father-son).

Quick manual backup via CLI:

```bash
docker compose exec openhangar-web flask backup-now
```

### Offsite replication (3-2-1)

Backups land in `./openhangar/data/backups` — **on the same disk as the
database**. A disk failure or host-level ransomware attack destroys the live
data and every backup together. Since the archives are already
AES-256-GCM-encrypted, syncing them to a remote is safe even to an
untrusted/shared storage backend — only the ciphertext leaves the host.

[rclone](https://rclone.org/) supports dozens of backends (S3-compatible
object storage, Backblaze B2, a second server over SFTP, etc.) with the same
config. After `rclone config` sets up a remote named e.g. `offsite`:

**Option A — host cron job** (simplest; runs outside any container):

```bash
# /etc/cron.d/openhangar-offsite-backup — adjust paths for your deployment
15 3 * * * root rclone sync /path/to/openhangar/data/backups offsite:openhangar-backups --min-age 5m >> /var/log/openhangar-offsite-backup.log 2>&1
```

`--min-age 5m` skips a backup still being written when cron fires mid-write.
Time this after `OPENHANGAR_BACKUP_TIME` (and its typical run duration) so a
fresh backup is reliably synced the same day.

**Option B — sidecar container** (keeps the sync inside `docker compose`, no
host cron needed): uncomment the `offsite-backup` service already present
(commented out) at the bottom of `docker-compose.yml`, generate an
`rclone.conf` on the host with `rclone config`, and set `offsite` to
whatever remote name that config defines.

**The encryption key must survive independently of the host.** This is
already noted in [backup_restore.md](backup_restore.md#configuration) — worth
repeating here because it's the part of a 3-2-1 setup people most often skip:
store `OPENHANGAR_BACKUP_ENCRYPTION_KEY` in a password manager (or a
dedicated secrets manager) that isn't itself only backed up to the same
host. Offsite copies of an encrypted archive are worthless without the key
to decrypt them.

---

## Upgrades

OpenHangar checks for new releases daily and displays a notification in the
Settings page when an update is available.

To upgrade, pull the new image and restart the web container:

```bash
docker compose pull openhangar-web
docker compose up -d openhangar-web
```

The container runs `alembic upgrade head` automatically on startup to apply
any pending database migrations.

When there are migrations to apply to a database that holds data, the
container first makes a backup (as **Back up now** does) and migrates only
once it succeeded; if the backup fails, the container stops without
touching the database, and the previous image still works on it.

### The managed database

The database runs from its own Compose file, `openhangar-managed/<name>.yml`,
which `docker-compose.yml` includes:

```yaml
include:
  - openhangar-managed/openhangar.yml
```

It holds three services: `<name>-db` (PostgreSQL), `<name>-db-upgrade`
(which runs once before PostgreSQL starts), and `<name>-db-roles` (which
sets up the limited application login). OpenHangar keeps that file up to
date: with [one-click upgrades](#one-click-upgrades-optional) set up, each
upgrade (the nightly automatic one included) writes it again from the
release's own copy, so the database moves to the PostgreSQL version that
release supports. OpenHangar supports one PostgreSQL version at a time:
PostgreSQL 19 now. Upgrading by hand instead (`docker compose pull`), bring
the file up to date the same way after the pull:

```bash
f=openhangar-managed/openhangar.yml
docker run --rm -v "$PWD/openhangar-managed:/m:ro" \
  --entrypoint /usr/local/share/openhangar/managed-database/openhangar-database.sh \
  ghcr.io/e2jk/openhangar:latest render "/m/${f##*/}" > "$f.new" \
  && cp "$f" "$f.previous" && mv "$f.new" "$f"
```

(backup first, then `docker compose up -d`). Don't edit the file; the `.env` variables
`OPENHANGAR_POSTGRES_DB`, `_USER`, `_PASSWORD`, `_HOSTNAME` and
`OPENHANGAR_DB_MEM_LIMIT` still apply.

Its first line says which instance it belongs to:

```
# openhangar-managed-database: web=openhangar-web name=openhangar env=OPENHANGAR data=./openhangar/data/postgres backups=./openhangar/data/backups networks=backend
```

`web` is the instance's web service, `name` gives the services' names,
`env` the prefix of its `.env` variables, `data` and `backups` its folders
(relative to `docker-compose.yml`) and `networks` the networks (declared in
`docker-compose.yml`) its database joins.

**Several instances in one compose file** (for example a production and a
demo instance): one file each, each with its own name, `.env` prefix,
folders and network, all included by `docker-compose.yml`. One upgrade
brings them all to the same PostgreSQL version. Write a new one with the
release's own script, from the folder of `docker-compose.yml`:

```bash
mkdir -p openhangar-managed
docker run --rm --entrypoint /usr/local/share/openhangar/managed-database/openhangar-database.sh \
  ghcr.io/e2jk/openhangar:latest new web=demo-web name=demo env=DEMO \
  data=./demo/postgres backups=./demo/backups networks=demo-backend \
  > openhangar-managed/demo.yml
```

**When a release moves to a new PostgreSQL version**, the upgrade backs the
instance up first (`flask backup-now` in its web service), writes the new
file (keeping the previous one as `<name>.yml.previous`) and starts the
database. `<name>-db-upgrade` runs first:

- when the data folder holds the previous version's database and not yet
  the new one's, it upgrades it with `pg_upgrade`, copying: the old database
  is left as it was, next to the new one (a few seconds to minutes, and as
  much free disk space as the database takes; it refuses to start without
  it);
- otherwise (a new install, or already upgraded) it exits at once.

PostgreSQL 18 and later keep each version's database in its own folder
(`<postgres folder>/18/docker`, `<postgres folder>/19/docker`): a database
container simply moved to a new version would start on a new, empty
database, which is why the upgrade step is needed.

If the database doesn't start, the previous file goes back and the database
starts again as it was; the upgrade is reported as failed (the web service
still gets its new version). Afterwards, the instance admin sees a bell and
a **PostgreSQL was upgraded** section on the Configuration page. Once a
backup of the upgraded database has succeeded, the old database can be
deleted from there.

To go back by hand before deleting it: put `<name>.yml.previous` back as
`<name>.yml` and run `docker compose up -d`; the old database is still
there, as it was before the upgrade (changes made since are only in the new
one).

**Moving an existing install to the managed database:** take a backup,
write the file as above (with your own services' names, `.env` prefix,
folders and networks: for the reference setup, the values in the first line
shown above), remove your own `openhangar-db` service (and any
`OPENHANGAR_POSTGRES_IMAGE_TAG` from `.env`), add the `include:` and run
`docker compose up -d`. A database still on PostgreSQL 18 is upgraded on
that start.

**A database setup of your own** (like the minimal one above, or a password
from a file) can stay as it is, but it is then yours to keep on the
supported PostgreSQL version: add a service like `<name>-db-upgrade` from
[`docker/openhangar-managed/openhangar.yml`](../docker/openhangar-managed/openhangar.yml)
before moving its image to a new version.

**Restoring a backup on another server:** backups hold the database as SQL,
so they restore into the same PostgreSQL version or a newer one. Restoring
into an older version usually works too (the restore warns about it and
leaves out settings the older server doesn't know); if anything fails, the
restore stops and nothing is restored: restore on a server with the newer
PostgreSQL version instead.

### Use a limited PostgreSQL login

OpenHangar only needs a PostgreSQL login that owns its database, the
`public` schema and the application's objects. It does not need
`SUPERUSER`, `CREATEROLE`, `CREATEDB`, `REPLICATION` or `BYPASSRLS`.
The application can migrate, back up and restore its own schema as that
login. Before changing an existing database, take and verify a backup.

For a **managed database**, OpenHangar sets this up on first start or the
next one-click upgrade. The role job renames the installation superuser to
`openhangar_bootstrap_admin`, clears its password, and grants ownership to
the new limited login. The web service keeps its existing username and
password. The administration role is for local PostgreSQL maintenance from
inside the database container. Keep the PostgreSQL data directory and Docker
access private. The transition requires the managed image's local-socket
trust and password-authenticated network access. A cluster with incompatible
custom authentication stays on its previous configuration and reports the
failed upgrade.

For **your own PostgreSQL setup**, create a dedicated limited login using
your usual credential management. Have your administrator transfer ownership
of the OpenHangar database, its `public` schema and all OpenHangar objects
in that database, then point `OPENHANGAR_DATABASE_URL` (or its `_FILE`
equivalent) at that login and restart the web service. Use your existing
installation administrator for PostgreSQL upgrades and other cluster tasks.

#### Reverse the managed role change manually

A rollback to the previous managed Compose file normally works with the new
limited login. To restore the original superuser setup deliberately, stop the
web and role services, use the previous managed file, and connect from inside
the database container as `openhangar_bootstrap_admin` over the local socket
to the OpenHangar database. Verify the backup first. Substitute the configured
login and database names in this example. In psql, `\password` prompts for
the existing application password without placing it in shell arguments.

```sql
BEGIN;
CREATE ROLE openhangar_role_transition SUPERUSER NOLOGIN;
SET SESSION AUTHORIZATION openhangar_role_transition;
ALTER ROLE openhangar RENAME TO openhangar_limited_old;
ALTER ROLE openhangar_bootstrap_admin RENAME TO openhangar;
REASSIGN OWNED BY openhangar_limited_old TO openhangar;
\password openhangar
DROP ROLE openhangar_limited_old;
RESET SESSION AUTHORIZATION;
DROP ROLE openhangar_role_transition;
COMMIT;
```

Start the web service with the previous managed file and verify its health.
Keep the backup until you have verified the restored configuration.

### Image signature verification

Every image CI publishes to `ghcr.io/e2jk/openhangar` is signed (keyless,
via [Sigstore](https://www.sigstore.dev/)/cosign) and carries a
[SLSA](https://slsa.dev/) build-provenance attestation, both tied to this
repository's own `ci.yml` workflow publishing from a version-tag push,
from the `ship` or Renovate security-fix pull request that builds and
tests the exact image before it's published, or from a manual/automatic
`workflow_dispatch` rebuild of `main` (the daily release of routine
dependency updates, or the daily scan that rebuilds the published image to
pick up a newly fixed OS package CVE) — a
signature from anywhere else (a
fork, a different workflow, a compromised registry credential) will not
verify.

**One-click upgrades verify automatically.** The host's
`openhangar-launcher.sh` resolves the digest of the freshly pulled image
and runs `cosign verify` against it before it runs anything from it, and
`upgrade.sh` checks it again before recreating the container. If
verification fails, nothing is run and the currently running container is
left untouched. Without `cosign` on the host the launcher refuses to run
at all — install it (see below).

**Manual `docker compose pull` upgrades** (and the initial install — see
"Quick start" above) are not verified automatically; run this yourself
after pulling:

```bash
docker pull ghcr.io/e2jk/openhangar:latest
cosign verify \
  --certificate-oidc-issuer https://token.actions.githubusercontent.com \
  --certificate-identity-regexp '^https://github\.com/e2jk/OpenHangar/\.github/workflows/ci\.yml@refs/(pull/[0-9]+/merge|tags/v.*|heads/main)$' \
  ghcr.io/e2jk/openhangar:latest
```

A successful run prints the signing certificate details and exits `0`. Any
other outcome means the image was not built and signed by this
repository's own CI — do not run it; re-pull and re-check, and if it
persists, treat it as a possible supply-chain compromise.

**Installing cosign** on the host: see the
[official installation guide](https://docs.sigstore.dev/cosign/system_config/installation/),
or for a quick direct download on Linux:

```bash
curl -O -L "https://github.com/sigstore/cosign/releases/latest/download/cosign-linux-amd64"
sudo install -m 0755 cosign-linux-amd64 /usr/local/bin/cosign
rm cosign-linux-amd64
```

(Substitute `cosign-linux-arm64` on an arm64 host, e.g. a Raspberry Pi.)

### One-click upgrades (optional)

Administrators can trigger an upgrade directly from the **Config → System**
page without needing shell access to the host.  This feature requires a small
amount of one-time host-side setup.

**How it works:**

1. The admin clicks **Upgrade now** on the config page.
2. OpenHangar writes a trigger file to a shared volume directory.
3. A host-side cron job runs `openhangar-launcher.sh upgrade` every minute.
   When it finds the file, it pulls the image, verifies its signature, takes
   `upgrade.sh` out of that verified image and runs it, which executes
   `docker compose pull && docker compose up -d --force-recreate`.
4. The config page shows an "Upgrade in progress" banner and polls the
   `/config/upgrade-status` endpoint every 5 seconds.  Once the container
   comes back online the page reloads automatically.

**Setup:**

**Step 1 — Enable the upgrade volume mount** on both `openhangar-web`
and `openhangar-setup` in the reference `docker-compose.yml`:

```yaml
  - ./openhangar/data/upgrade:/data/upgrade
```

The setup job gives uid `1000` ownership of the new directory. For a
custom Compose file without the setup job, create the directory before
starting Docker and hand it to the app user:

```bash
mkdir -p openhangar/data/upgrade
sudo chown 1000:1000 openhangar/data/upgrade
```

The host user running the launcher also needs write access to this directory.

**Step 2 — Enable the feature** by adding the environment variable to the
`openhangar-web` service in `docker-compose.yml`:

```yaml
environment:
  - OPENHANGAR_UPGRADE_DIR=/data/upgrade
```

**Step 3 — Recreate the container** to apply the changes:

```bash
docker compose up -d openhangar-web
```

**Step 4 — Install the launcher** once, next to `docker-compose.yml` (never
inside `./openhangar/data/`, which the container can write to), after
verifying the image it comes from ([`cosign`](#image-signature-verification)
must be installed on the host):

```bash
cd /opt/openhangar &&
image=ghcr.io/e2jk/openhangar:latest
docker pull "$image" &&
digest="$(docker image inspect "$image" --format '{{index .RepoDigests 0}}')" &&
test -n "$digest" &&
cosign verify \
  --certificate-oidc-issuer https://token.actions.githubusercontent.com \
  --certificate-identity-regexp '^https://github\.com/e2jk/OpenHangar/\.github/workflows/ci\.yml@refs/(pull/[0-9]+/merge|tags/v.*|heads/main)$' \
  "$digest" &&
docker run --rm --entrypoint cat "$digest" \
  /usr/local/bin/openhangar-launcher.sh > openhangar-launcher.sh.new &&
chmod 755 openhangar-launcher.sh.new &&
mv openhangar-launcher.sh.new openhangar-launcher.sh
```

**Step 5 — Set up the cron job** on the Docker host:

```bash
# Run as the user that owns the Docker socket (typically your deploy user)
crontab -e
```

Add this line (adjust paths to match your deployment):

```
* * * * * /opt/openhangar/openhangar-launcher.sh upgrade >> /opt/openhangar/openhangar-upgrade-cron.log 2>&1
```

The launcher exits at once when no upgrade was asked for, so running it every
minute has negligible overhead. It looks for the upgrade folder next to
`.env`, at `./upgrade` or else `./openhangar/data/upgrade`; set
`OPENHANGAR_UPGRADE_HOST_DIR` in `.env` to its host path if yours is
elsewhere.

**Why a launcher.** The host runs the upgrade with Docker rights, so it must
never run a file the container can write: code running in a compromised
container could otherwise replace it and take over the host. The launcher
never does: it takes `upgrade.sh` from the image it has just verified, so
fixes to the upgrade script still reach you with every release, while the
launcher itself rarely changes. The container's only say is the trigger
file — at most it can ask for an upgrade to a genuine, signed image.

**Upgrading from the previous setup:** earlier versions published
`upgrade.sh` into the upgrade folder and the cron line copied and ran it.
Replace that cron line with the one above after installing the launcher
(steps 4 and 5). Until you do, the Settings page shows a reminder, and the
container no longer publishes the script (the old line keeps running the
last copy it made).

**Upgrade log** is written next to `.env` (`openhangar-upgrade.log`), with
a copy of its last lines in `./openhangar/data/upgrade/upgrade.log`.

**Automatic upgrades:** once one-click upgrades are set up as above
(`OPENHANGAR_UPGRADE_DIR` configured, volume mounted, cron job installed), set
[`OPENHANGAR_AUTO_UPGRADE=true`](configuration.md#openhangar_auto_upgrade)
to have OpenHangar trigger an upgrade itself, right after each successful
scheduled backup, whenever a newer version is published — no separate
schedule to configure. It reuses the exact same trigger file and host-side
cron job as the **Upgrade now** button, so nothing above needs to change.
This requires both `OPENHANGAR_UPGRADE_DIR` (set above) and
[`OPENHANGAR_BACKUP_TIME`](configuration.md#openhangar_backup_time) to be
set — the app refuses to start otherwise. Without `OPENHANGAR_UPGRADE_DIR`
there is no directory to write the trigger file into and no cron job
watching for it; without `OPENHANGAR_BACKUP_TIME` an automatic upgrade would
have no fresh backup to fall back on.

---

## Health checks

OpenHangar exposes two probes with deliberately different semantics:

| Endpoint | Checks | Visibility | Use |
|----------|--------|------------|-----|
| `GET /health` | The web worker is alive and routing (**no** database access) | Public | Liveness — a simple "is the process up?" ping |
| `GET /health/ready` | Liveness **plus** database connectivity (`SELECT 1`) | **In-container only** | Readiness — used by the Docker `HEALTHCHECK` |

`/health` never touches the database on purpose: a liveness probe must not fail
just because a dependency is down, otherwise an orchestrator could restart a
perfectly healthy web container during a database outage (which never helps).

`/health/ready` is what the built-in Docker `HEALTHCHECK` calls, so
`docker ps` reflects real database connectivity — when the database is
unreachable the container is reported `unhealthy` while the web process keeps
running. It is restricted to **loopback callers** (the in-container health
check): requests proxied in from the public internet receive a `404`, so the
endpoint is neither exposed nor usable to force database round-trips. If you
deploy behind your own reverse proxy, point its health checks at `/health` and
let the container-internal check own `/health/ready`.

---

## Logs

In production and demo mode OpenHangar runs under **gunicorn**. Two kinds of
logs are kept:

- **the app's warnings and errors** (a background job that failed, a
  security event): always in `docker logs`, and in
  `/data/logs/openhangar.log` when `/data/logs` is mounted;
- **the HTTP access log** (one line per request): in
  `/data/logs/openhangar-access.log` when `/data/logs` is mounted, else in
  `docker logs`.

```bash
docker compose logs -f openhangar-web
docker compose logs openhangar-web --since 1h
```

### Keeping logs across upgrades

`docker logs` belong to the container: they are lost whenever it is
recreated, which an upgrade does. The sample compose files mount a logs
folder so both logs survive:

```yaml
volumes:
  - ./openhangar/data/logs:/data/logs
```

The sample compose file's `openhangar-setup` service hands it to uid
`1000` on the first start, like the uploads and backups folders. If it
still isn't writable, the container starts anyway, logs to `docker logs`
only, and says at startup how to fix it
(`sudo chown 1000:1000 openhangar/data/logs`).

```bash
tail -f ./openhangar/data/logs/openhangar.log
tail -f ./openhangar/data/logs/openhangar-access.log
```

Both files are rotated: the app log at 5 MB and the access log at 10 MB,
keeping five older files of each (`openhangar.log.1` … `.5`). The folder is
owner-only (`0700`). With several web workers (`OPENHANGAR_WEB_WORKERS`) each
process rotates the files itself, so a few lines may land in the file just
rotated; the default single worker has no such overlap.

On a Linux host with systemd you can instead keep `docker logs` across
upgrades with Docker's `journald` logging driver (`logging: driver: journald`
on the service, then `journalctl CONTAINER_NAME=openhangar-web`). It isn't
the default because Docker Desktop and some NAS systems don't have it.

#### Secret-token redaction

A few links carry a secret in the URL path (password-reset, invitation, share
and showcase, reminder snooze and passport links).  OpenHangar's access logger
masks it, so the log records the endpoint that was hit without the token
itself:

```
"GET /share/[REDACTED] HTTP/1.1" 200
"GET /reset-password/[REDACTED] HTTP/1.1" 200
```

A reverse proxy in front of OpenHangar logs the URL as it is, token included.
The reference `docker/docker-compose.yml` turns Traefik's access log off for
that reason; if you turn a proxy access log on, treat that log as secret.

### Forwarding access logs to `docker logs`

If you prefer to receive HTTP access logs in the container log stream instead
of a file — for example when `docker logs` is your primary log collection
mechanism — set `OPENHANGAR_ACCESS_LOG=1` in the `environment:` section of
the `openhangar-web` service:

```yaml
# docker-compose.yml
services:
  openhangar-web:
    environment:
      - OPENHANGAR_ACCESS_LOG=1
```

```bash
docker compose up -d openhangar-web
```

When this flag is set the logs go to stdout **only** (no file is written),
avoiding double logging.

> **Note**: most deployments that use Traefik or nginx already capture HTTP
> access logs at the reverse-proxy level.  In that case, neither the file nor
> the stdout option is necessary.  Be aware that the secret-token redaction
> described above applies only to OpenHangar's own access log — if your reverse
> proxy logs request paths, configure equivalent masking there as well.

---

## Architecture overview

```
Browser
  └─ Reverse proxy (Traefik / nginx) — TLS termination
       └─ OpenHangar web container (Flask / gunicorn, port 5000)
            ├─ PostgreSQL container (or external managed DB)
            └─ Host-mounted volumes
                 ├─ /data/uploads  — uploaded documents, photos & original GPS logs
                 └─ /data/backups  — encrypted backup archives
```

- **Backend**: Flask serving server-rendered pages; gunicorn in production.
- **Database**: PostgreSQL (preferred). SQLite is used in the test suite only.
- **Authentication**: email + bcrypt password with optional TOTP 2FA.
- **File storage**: local filesystem inside the container, persisted via host-mounted volumes.
- **Background tasks**: a lightweight daemon thread (`sync-watcher`) scans the uploads folder every 60 s (configurable via `OPENHANGAR_SYNC_SCAN_INTERVAL`) and auto-imports documents that arrive via Syncthing (or another file-syncing tool). Backups run on-demand, on a built-in daily schedule (`OPENHANGAR_BACKUP_TIME`, with automatic retention pruning), or via an external host cron job calling `flask backup-now`.

### Traefik dashboard (opt-in)

The reference `docker-compose.yml` ships with the Traefik dashboard
**disabled by default** (`--api.dashboard=false`, no router for it) — it's
needless internet-facing attack surface for most deployments, even
basicauth-protected.

> **Upgrading from an older `docker-compose.yml`?** If you previously relied
> on the dashboard being reachable at `TRAEFIK_HOSTNAME`, it stops working
> after picking up this change — re-enable it explicitly (see below), it is
> not removed, just off by default now.

To re-enable it: in `docker-compose.yml`'s `traefik` service, set
`--api.dashboard=true` and uncomment the `traefik-dashboard` labels block;
in `.env`, uncomment `TRAEFIK_HOSTNAME` and `TRAEFIK_BASIC_AUTH` (generate
the latter with `echo $(htpasswd -nB admin) | sed -e s/\$/\$\$/g`).

### TLS configuration

Traefik's default TLS options are replaced by a hardened set defined in
`docker/traefik/dynamic.yml` (mounted read-only, loaded via
`--providers.file.filename`): minimum TLS 1.2, and the Mozilla
["intermediate"](https://ssl-config.mozilla.org/) cipher suites for 1.2
connections. Every HTTPS router gets it, with no `tls.options` label. TLS 1.3
needs no configuration — every cipher suite Go's `crypto/tls` supports for
1.3 is already considered safe.

Keep it as the *default* set rather than a named one that routers opt into:
a browser or monitor that connects while a router is missing (its container
being recreated, an upgrade, a reboot) gets the default settings, and once
the router is back Traefik refuses every request on that connection with
`421 Misdirected Request`, for as long as the client keeps it open.

**Installed before this change?** Your `dynamic.yml` defines the set as
`intermediate:` and your routers carry a
`traefik.http.routers.<name>.tls.options=intermediate@file` label. To switch
without an outage:

1. In `traefik/dynamic.yml`, add a copy of the `intermediate:` block named
   `default:` (keep both for now: a router naming a set that no longer
   exists stops working). Traefik reloads the file by itself if it watches
   it; otherwise `docker compose restart traefik`.
2. Remove every `tls.options=intermediate@file` label from
   `docker-compose.yml`, and run `docker compose up -d` to recreate the
   containers whose labels changed.
3. Delete the `intermediate:` block.

The Traefik image tag (`TRAEFIK_IMAGE_TAG`) is pinned to a minor (e.g.
`v3.7`), not left floating on `v3` — check the
[release notes](https://github.com/traefik/traefik/releases) before bumping
to a newer minor; patch releases within that minor are picked up
automatically on every `docker compose pull`.

**If you add or change a middleware or other router label yourself**:
Docker labels are baked into a container at creation time — recreating
Traefik alone is not enough. Every *app* container whose router references
the changed label needs `docker compose up -d <service>` (or a plain
`docker compose up -d`, which only recreates what actually changed) for
the new label to take effect; Traefik picks up the *definition* dynamically
from whichever container declares it, but a router's *own* label only
updates when that router's own container is recreated.

---

## Document storage & Syncthing/file syncing

### How documents are stored on disk

Every document uploaded through OpenHangar — whether via the web UI or discovered on disk — is stored in a **canonical path layout** inside `OPENHANGAR_UPLOAD_FOLDER`:

```
{tenant_slug}/{aircraft_reg}/{category}/YYYY-MM-DD - title.ext
```

Example:
```
example-hangar/OO-TUF/maintenance/2024-03-15 - Annual inspection.pdf
example-hangar/OO-TUF/insurance/2025-01-01 - Hull insurance.pdf
```

**Tenant slug** — the short identifier used as the top-level folder name. Set it in **Configuration → Tenants**: click the tenant name to open the edit form, then fill in the *Slug* field (e.g. `example-hangar`). The slug must be unique and URL-safe (lowercase letters, digits, hyphens). If no slug is set, the tenant folder is skipped by the background scan.

**Document categories** — the second-level folder name. Valid values:

| Folder name | Meaning |
|---|---|
| `maintenance` | Maintenance records, logbook endorsements |
| `insurance` | Hull and liability insurance certificates |
| `poh` | Pilot's Operating Handbook and AFM |
| `airworthiness` | ARC, airworthiness certificates, ADs |
| `logbook` | Aircraft technical logbook scans |
| `invoice` | Parts, maintenance, and fuel invoices |
| `other` | Anything that doesn't fit the categories above |
| `uncategorised` | Documents uploaded without a category |

**Aircraft registration** — the folder name is normalised to uppercase with hyphens and spaces stripped before matching (e.g. `oo-tuf`, `OO TUF`, and `OOTUF` all match aircraft registered as `OO-TUF`).

### Syncthing integration (optional)

OpenHangar is designed to work with [Syncthing](https://syncthing.net/) as a zero-configuration file-sync layer. Mount a Syncthing-shared directory as the `OPENHANGAR_UPLOAD_FOLDER` volume:

```yaml
volumes:
  - /path/to/syncthing/OpenHangar:/data/uploads
```

No Syncthing API integration is needed — Syncthing handles transport between peers, and OpenHangar reads whatever arrives on disk.

**Syncthing peer configuration:** disable *Receive Only* mode on the OpenHangar peer so it can both send and receive. Documents uploaded through the web UI are written to the canonical path and automatically picked up and propagated by Syncthing to other peers.

### Background scan and reconcile queue

A background thread scans `OPENHANGAR_UPLOAD_FOLDER` every **60 seconds** (configurable via `OPENHANGAR_SYNC_SCAN_INTERVAL`). For each file not yet tracked in the database:

- **Aircraft and category can both be resolved** → a `Document` row is created immediately (auto-import). No user action required.
- **Aircraft or category cannot be resolved** → the file is placed in the **reconcile queue** (`Documents → Reconcile`). The queue shows the detected filename, pre-filled title and date (parsed from the filename), and lets the user confirm or edit before importing.

You can also trigger a scan immediately from the **Documents → Reconcile** page with the *Scan for new files* button.

The scan is idempotent: a file already tracked in `documents` or already in the reconcile queue is silently skipped on subsequent passes.

### Deletion behaviour

- **Deleted via the OpenHangar UI** — the file is moved to a `_trash/` subfolder inside `OPENHANGAR_UPLOAD_FOLDER` rather than deleted outright. Syncthing propagates the move to other peers; the file is recoverable from `_trash/`.
- **Deleted on a peer (outside OpenHangar)** — Syncthing removes the file from disk. The `Document` row is preserved but the download link shows a broken-file warning. No automatic cleanup occurs.

### Limitations

- **Renaming a file on a peer** — Syncthing treats rename as delete + add. The original `Document` row becomes a broken link and a new reconcile entry is created for the renamed file. Always rename documents through the OpenHangar UI to keep the database consistent.
- **Pilot logbook attachments and aircraft photos** use a different storage path and are not auto-imported by the background scan.
- **Symbolic links are not followed.** A link inside the uploads folder is never scanned, imported, served, backed up, moved or deleted through, so a link (made by a peer or on the host) can never expose or overwrite a file outside the uploads folder. Copy files into the synced folder instead of linking them.

---

## Rate limiting & brute-force protection

OpenHangar uses **three complementary layers** to stop password brute-force attacks:

### Layer 1 — Reverse-proxy rate limiting (per IP)

The reference `docker-compose.yml` already wires Traefik in front of
OpenHangar. The snippet below adds a **second, higher-priority router** that
applies a strict rate limit to the `/login` endpoint. Add these labels to the
`openhangar-web` service in your `docker-compose.yml`:

```yaml
# Separate router with a strict rate-limit for the login endpoint.
# Traefik picks this router over the main one because its rule is more specific.
- "traefik.http.routers.openhangar-auth.rule=Host(`${OPENHANGAR_HOSTNAME}`) && Path(`/login`)"
- "traefik.http.routers.openhangar-auth.entrypoints=websecure"
- "traefik.http.routers.openhangar-auth.tls=true"
- "traefik.http.routers.openhangar-auth.tls.certresolver=letsencrypt"
- "traefik.http.routers.openhangar-auth.service=openhangar"
- "traefik.http.routers.openhangar-auth.middlewares=openhangar-auth-ratelimit,openhangar-compress"
- "traefik.http.middlewares.openhangar-auth-ratelimit.ratelimit.average=5"
- "traefik.http.middlewares.openhangar-auth-ratelimit.ratelimit.burst=10"
- "traefik.http.middlewares.openhangar-auth-ratelimit.ratelimit.period=1m"
```

These settings allow a burst of 10 requests to `/login`, then enforce a steady
rate of 5 per minute per source IP. These labels are already included in the
reference `docker/docker-compose.yml`.

> **nginx alternative:** add a `limit_req_zone` / `limit_req` block targeting
> the `/login` location. The principle is the same; consult the nginx
> documentation for syntax.

### Layer 2 — Application-level IP backoff (per IP)

In addition to the reverse-proxy limit, the application itself makes a client
address **wait** before it may try again, for longer after each consecutive
failure from that address:

| Consecutive failures from same IP | Wait before the next attempt |
|---|---|
| 1–2 | none |
| 3 | 2 seconds |
| 4 | 10 seconds |
| 5 | 30 seconds |
| 6 or more | 60 seconds |

An attempt made during the wait is refused at once (HTTP 429, with the number
of seconds left) without checking the password; nothing is held open while
waiting, so a burst of failures cannot tie up the server. The counter resets
after 15 minutes without failures from that address, or on a successful
login. Each wait is logged as `[SECURITY] auth.login.backoff` with the failure
count and delay, and each refused attempt as `auth.login.backoff_refused`.

### Layer 3 — Account lockout (per account)

After **10 consecutive failed attempts** on the same e-mail address, the account
is temporarily locked for **30 minutes**. The lock lifts automatically — no
administrator action is required. Both the lock and any subsequent blocked
attempt are logged as `[SECURITY] auth.login.account_locked` /
`auth.login.account_blocked`.

Layers 2 and 3 are stored in the database: every worker process shares them,
and they survive a restart. A two-factor authentication code is likewise
accepted only once, in any worker.

A locked user sees a clear message explaining when they can try again. The
30-minute window is enough to stop automated attacks while staying transparent
to a legitimate user who has genuinely forgotten their password.

---

## Multi-tenant deployments

A single OpenHangar installation can serve multiple completely independent organisations (tenants) from one database and one Docker container.  Each tenant has its own fleet, users, and data — tenants cannot see each other's information.

This is entirely optional.  If you only ever need one organisation, the multi-tenant UI never appears and the experience is identical to a single-tenant install.

### Instance admin

The very first user created during the setup wizard is automatically designated the **instance admin**.  The instance admin is a cross-tenant super-user: they provision new tenants and handle emergencies, but they do not need a seat inside every tenant.

The instance admin manages tenants from **Configuration → Tenants**:

![Tenant list](screenshots/config_tenants.png)

The tenant table shows each organisation's name, creation date, number of users, number of aircraft, and active/inactive status.  From this page the instance admin can:

- **Deactivate / reactivate** a tenant — deactivated tenants cannot log in; their data is preserved and can be restored at any time.
- **Reset the admin password** of any OWNER or ADMIN user within a tenant — generates a short-lived one-time token that is displayed on screen.  No email is required; relay the token to the tenant admin out-of-band (e.g. by phone or messaging).  The token forces a password change on first use and expires after 24 hours.

Settings that cover the whole instance are also the instance admin's alone, on
the **Configuration** page: **Backup** (the backup list and "Backup now" — a
backup holds every tenant's data), **Email** (the SMTP settings and the test
email), **Map tiles** (the OpenAIP API key every tenant's maps use), the
database and upload storage sizes, and the version check refresh. A tenant's
own admins and owners don't see these sections.  In the user list, only the
instance admin can change the instance admin's own access, and only an admin
can change another admin's.

### Provisioning a new tenant

Click **Add tenant** (or **Add a second tenant** from the Settings page if this is your first expansion) to open the create-tenant form:

![Create tenant form](screenshots/config_tenants_create.png)

Fill in the tenant name, the operating model, and the email address of the person who will be the tenant's OWNER.  OpenHangar creates the organisation and sends an invitation link — the new owner follows the link to set a password and gets full access to their own independent tenant.

### Existing installations

If you upgrade an existing single-tenant installation to a version that includes multi-tenant support, the Alembic migration automatically promotes the oldest OWNER or ADMIN user to instance admin.  No manual steps are required.

---

## Security alerting

OpenHangar fires real-time alerts for high-severity security events (account
lockouts, TOTP replay attacks, two-factor being disabled, privilege changes).
Three channels are available; each is enabled only when its env var is set.

### ntfy (recommended)

[ntfy](https://ntfy.sh) delivers push notifications to Android and iOS via a
simple HTTP POST.  The free hosted service requires no account for private topics.

```bash
# .env
OPENHANGAR_ALERT_NTFY_TOPIC_URL=https://ntfy.sh/your-private-topic-name
```

To avoid your topic being public, choose a long random name
(`openssl rand -hex 16` works well).

**Self-hosted ntfy** (alerts survive even if OpenHangar is down):

```yaml
# docker-compose.yml — add alongside the openhangar service
ntfy:
  image: binwiederhier/ntfy
  command: serve
  volumes:
    - ./ntfy/data:/var/lib/ntfy
  ports:
    - "8080:80"
  restart: unless-stopped
```

Then set `OPENHANGAR_ALERT_NTFY_TOPIC_URL=http://ntfy:80/your-topic` (using the
Docker service name as hostname).

**Auth-restricted self-hosted ntfy**: if your instance's
`auth-default-access` is not `allow` (topics aren't publicly writable by
default — a common, more locked-down setup), the plain topic URL above
isn't enough; also set `OPENHANGAR_ALERT_NTFY_TOKEN` to a token scoped to
that topic (`ntfy token add <user>` — no `--expires` flag means it never
expires — after granting that user write access; avoid reusing an admin
token). It's sent as
`Authorization: Bearer <token>`; see
[`OPENHANGAR_ALERT_NTFY_TOKEN`](configuration.md#openhangar_alert_ntfy_token)
for the full reference, including the `_FILE` variant.

### Email

Reuses the existing `OPENHANGAR_SMTP_*` env vars.  Set `OPENHANGAR_SMTP_HOST` (and friends) first,
then add:

```bash
OPENHANGAR_ALERT_EMAIL_TO=admin@example.com
```

### Webhook (Slack, Discord, custom)

```bash
OPENHANGAR_ALERT_WEBHOOK_URL=https://hooks.slack.com/services/...
```

The payload is `{"event": "<type>", "detail": "<formatted log line>"}`.

All three channels can be active simultaneously.  See the
[configuration reference](configuration.md#security-alerting) for the full
variable list and validation rules.

---

## Monitoring (Gatus)

If you run [Gatus](https://github.com/TwiN/gatus) to monitor this instance,
OpenHangar can show live uptime and response-time badges on the config page
(**System** section).

Set `OPENHANGAR_GATUS_ENDPOINT_URL` to the endpoint detail page URL — that is
sufficient for a publicly accessible Gatus instance.  If yours is behind HTTP
Basic Auth, also set `OPENHANGAR_GATUS_AUTH_HEADER`:

```bash
# Full URL to the endpoint detail page in Gatus (required)
OPENHANGAR_GATUS_ENDPOINT_URL=https://uptime.example.com/endpoints/openhangar_openhangar-production

# Base64-encoded "user:password" — only needed if Gatus is behind Basic Auth
# echo -n 'user:password' | base64
# OPENHANGAR_GATUS_AUTH_HEADER=dXNlcjpwYXNzd29yZA==
```

Badges are fetched server-side on each config page load; credentials never
reach the browser.  If `OPENHANGAR_GATUS_ENDPOINT_URL` is unset, or if Gatus
is unreachable, the monitoring section is simply hidden.

See [configuration reference](configuration.md#monitoring) for details.

---

## Security notes

- Set `OPENHANGAR_SECRET_KEY` to a long random string; never use the default in production.
- Set `OPENHANGAR_BACKUP_ENCRYPTION_KEY` and store it separately from the backup files (e.g. in a password manager). Without it a backup cannot be decrypted.
- Terminate TLS at the reverse proxy; do not expose port 5000 directly to the internet.
- The container runs as a non-root user (`appuser`).
- Users can enable TOTP 2FA from their profile page; enforce it by policy.
- Photos are cleaned when they're uploaded — aircraft photos (also shown on public
  showcase links), flight counter and fuel photos, photos shared from a phone and
  place photos: re-encoded as JPEG without EXIF metadata, so a phone's GPS
  position is never stored or published. Photos stored by versions before
  that keep theirs: list them with
  `docker compose exec web flask clean-photos`, then re-encode them with
  `flask clean-photos --apply` (the originals are deleted, or moved to
  `_trash/` with `--keep-originals`). HEIC and GIF photos can't be decoded
  and are listed for you to replace; new uploads take JPEG, PNG or WebP
  (iPhones convert to JPEG when uploading from a browser).
- `OPENHANGAR_ENV` defaults to `production`; never set it to `development` on an internet-facing host.
- Traefik never gets a raw Docker socket mount. A dedicated `socket-proxy`
  service (`wollomatic/socket-proxy`, digest-pinned) holds the **read-only**
  socket mount instead, on its own `internal: true` network shared only with
  Traefik, and allowlists just the handful of read-only endpoints Traefik's
  Docker provider needs (container list/inspect, events, version, ping) —
  every other request, including any state-changing method, gets a 403/405.
  A compromised Traefik (the one container directly exposed to the internet)
  can no longer reach the socket at all, let alone use it to take over the
  host.

  **Upgrading an existing installation**: pull the latest
  `docker/docker-compose.yml` and `docker/.env.example`, then add
  `SOCKET_PROXY_DOCKER_GID` to your `.env` — find your host's docker group ID
  with `getent group docker | cut -d: -f3` — before running
  `docker compose up -d`. No other values change; existing `TRAEFIK_*` and
  `OPENHANGAR_*` variables are unaffected.

- The internal network is split so Traefik has no route to the database:
  `frontend` (Traefik ↔ openhangar-web) and `backend` (`internal: true`,
  openhangar-web ↔ openhangar-db only) replace the single shared
  `traefik-network` — a compromised Traefik can no longer even resolve
  `openhangar-db`, let alone connect to port 5432. openhangar-web joins
  both, so SMTP/EASA-sync/ntfy/map-tile requests still reach the internet
  normally via `frontend`.

  **Upgrading an existing installation**: pull the latest
  `docker/docker-compose.yml`, then run `docker compose up -d` — no new
  `.env` variables needed. Compose recreates the affected containers
  cleanly on the new networks; expect a few seconds of downtime during the
  recreate, same as any other `docker compose up -d` after a
  `docker-compose.yml` change.

- Every service runs with `no-new-privileges`, an empty capability set
  re-adding only what it actually needs (`NET_BIND_SERVICE` for Traefik;
  `CHOWN`/`SETUID`/`SETGID`/`FOWNER`/`DAC_OVERRIDE` for Postgres; none for
  openhangar-web, which never needs anything beyond binding port 5000 as
  `appuser`), a `pids_limit`, a memory limit, and rotated JSON logs
  (`max-size: 10m`, `max-file: 3`, so container logs can't silently fill a
  small disk). openhangar-web's root filesystem is `read_only: true` (with
  a `tmpfs` `/tmp`) — its writes all target the `/data` bind mounts or
  `/tmp`, which stay writable; Traefik and Postgres aren't good read-only
  candidates and are left as-is. By default (no `/data/logs` volume
  mounted) HTTP access logs go to stdout — visible via `docker logs`, and
  covered by the rotation settings above — rather than an ephemeral file
  inside the container, same as before this change but now visible without
  `docker exec`ing in; mount `./openhangar/data/logs:/data/logs` for a
  persistent log file instead.

  **Upgrading an existing installation**: pull the latest
  `docker/docker-compose.yml`, then run `docker compose up -d` — the
  default memory limits (`OPENHANGAR_WEB_MEM_LIMIT`/`OPENHANGAR_DB_MEM_LIMIT`/
  `TRAEFIK_MEM_LIMIT`, `SOCKET_PROXY_MEM_LIMIT`) are generous (1g/1g/256m/64m)
  and shouldn't need touching on anything but a small host — lower them in
  `.env` on something like a Raspberry Pi if needed. No other values
  change.

---

## Hardening the host

The sections above cover the compose stack; this one covers the machine
underneath it. OpenHangar's audience is explicitly non-expert self-hosters,
so this is a short, copy-paste checklist rather than an exhaustive guide —
each item links to fuller documentation where one exists.

### Automatic security updates

Debian, Ubuntu, and Raspberry Pi OS all support `unattended-upgrades` for
hands-off security patching:

```bash
sudo apt install unattended-upgrades
sudo dpkg-reconfigure --priority=low unattended-upgrades
```

This patches the **host OS** only — it has nothing to do with keeping the
OpenHangar image itself current; see [Upgrades](#upgrades) above for that.

### Firewall

Only 80/443 (HTTP/HTTPS, for Traefik) and SSH need to be reachable from the
internet; everything else (the Postgres port, the socket-proxy, Traefik's
own metrics/ping port) is already kept off the `frontend` network by this
repo's `docker-compose.yml` and needs no host firewall rule of its own.

```bash
sudo ufw default deny incoming
sudo ufw allow 80/tcp
sudo ufw allow 443/tcp
sudo ufw allow from <trusted-network-or-ip> to any port 22
sudo ufw enable
```

**Docker bypasses `ufw` by default** — Docker manages its own `iptables`
rules for published ports (the `ports:` list in `docker-compose.yml`),
which take effect *before* `ufw`'s rules do, so a `ufw deny` alone will not
actually block a container's published port. Two documented mitigations:

- Restrict which host IP a port publishes to in `docker-compose.yml` (e.g.
  `127.0.0.1:5432:5432` instead of `5432:5432`) for anything that doesn't
  need to be reachable from outside the host at all — this repo's compose
  file already does this implicitly by not publishing the DB port.
- For ports that must stay open to specific source IPs only (rare for a
  typical OpenHangar deployment, where 80/443 are meant to be public), see
  Docker's own [documentation on the interaction with
  `iptables`/`ufw`](https://docs.docker.com/engine/network/packet-filtering-firewalls/)
  for the supported ways to make Docker respect host firewall rules.

### SSH: key-only authentication

Disable password authentication so a leaked or guessed password can't be
used to log in at all:

```bash
# /etc/ssh/sshd_config
PasswordAuthentication no
PermitRootLogin no
```

Then `sudo systemctl restart sshd` — **only after** confirming key-based
login already works in a second, still-open session, so a mistake here
doesn't lock you out.

### Disk-space monitoring

Backups, logs, and Docker images all accumulate on the same disk as the
database and can fill a small host silently. A minimal cron + ntfy check,
reusing the same [ntfy topic already configured for security
alerts](#security-alerting) if you have one:

```bash
# /etc/cron.d/openhangar-disk-space — adjust the threshold and path for your host
0 * * * * root df -h / | awk 'NR==2 && int($5) >= 85 {system("curl -s -d \"Host disk usage: " $5 "\" https://ntfy.sh/your-private-topic-name")}'
```

Also worth trimming proactively rather than only alerting on it:

- **Backups**: already bounded by [retention](backup_restore.md#retention-schemes)
  (`OPENHANGAR_BACKUP_RETENTION`/`OPENHANGAR_BACKUP_KEEP` and friends) once
  the built-in scheduler is in use — see also
  [offsite replication](#offsite-replication-3-2-1), which doesn't reduce
  local disk usage but means local retention can be set more aggressively
  since a copy survives elsewhere.
- **Logs**: container logs already rotate automatically — see the
  `max-size`/`max-file` settings under [Security notes](#security-notes).
- **Docker images**: old, no-longer-referenced image layers accumulate
  across upgrades; `docker image prune -f` reclaims them (the built-in
  one-click upgrade path already does this after every upgrade — see
  [One-click upgrades](#one-click-upgrades-optional)).

### Forwarded headers and host validation

The reference Traefik stack trusts one proxy hop and accepts only the configured
public hostname plus loopback healthcheck hosts. Keep the application port private
to the trusted proxy network; hop counting does not verify who sent a header.
The proxy must strip incoming untrusted forwarding values and generate its own.
For direct access without a proxy, set `OPENHANGAR_PROXY_HOPS=0`; configure
`OPENHANGAR_TRUSTED_HOSTS` with the names/IPs actually used. See the
[configuration reference](configuration.md#openhangar_proxy_hops) for custom chains.


### Public-key backups

On a trusted machine, run `age-keygen -o openhangar-backup.key`. Save two
secure copies of the private key in separate places. Losing every private
key for a backup makes it impossible to restore. Put only the printed
`age1…` public key in `OPENHANGAR_BACKUP_RECIPIENT`, or paste it into
Configuration → Backup. The instance admin can also generate a key there.
The generated private key is displayed once.

To restore in OpenHangar, pass your private key file with
`docker/restore.sh archive.zip.age --key-file=openhangar-backup.key`.
You can decrypt off-server with
`age --decrypt -i openhangar-backup.key -o archive.zip archive.zip.age`.
Keep older private keys when changing backup recipients.
