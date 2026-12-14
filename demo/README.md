# OpenHangar — Demo Deployment Guide

This folder contains everything needed to run the public demo instance of OpenHangar on a VPS.

## Prerequisites

- Docker and Docker Compose installed on the VPS
- Traefik already running with a `traefik-network` external network and a Let's Encrypt cert resolver
- A DNS A record pointing your demo hostname (e.g. `demo.openhangar.aero`) to the VPS IP

> **Note:** `refresh.sh` is bundled inside the Docker image. The host runs it
> through `openhangar-launcher.sh`, which verifies the image's signature and
> takes the script straight out of it, so each release's version is used and
> the host never runs a file the container wrote.

## First-time setup

### 1. Create your `.env` file

```bash
cp .env.example .env
```

Edit `.env` and fill in all values:

| Variable | Description |
|---|---|
| `OPENHANGAR_DEMO_HOSTNAME` | Public hostname, e.g. `demo.openhangar.aero` |
| `OPENHANGAR_DEMO_POSTGRES_DB` | PostgreSQL database name |
| `OPENHANGAR_DEMO_POSTGRES_USER` | PostgreSQL username |
| `OPENHANGAR_DEMO_POSTGRES_PASSWORD` | **Strong** password — not exposed publicly |
| `OPENHANGAR_DEMO_SECRET_KEY` | Flask secret key — min. 32 random characters |
| `OPENHANGAR_DEMO_SLOT_COUNT` | Slots created on startup and refresh (default: `5`) |
| `OPENHANGAR_DEMO_MAX_SLOTS` | Maximum total slots, including slots provisioned on demand (default: `20`) |

The countdown banner follows the schedule of the cron entry that runs
`refresh.sh` (below): there's nothing to set for it.

### 2. Start the stack

```bash
docker compose up -d
```

The first startup seeds the database automatically. Check logs with:

```bash
docker compose logs -f openhangar-demo-web
```

### 3. Set up the refresh cron job

Install the launcher once, next to `docker-compose.yml` (see
[one-click upgrades](../docs/self-hosting.md#one-click-upgrades-optional),
step 4, for verifying the image first; `cosign` must be installed):

```bash
docker run --rm --entrypoint cat ghcr.io/e2jk/openhangar:latest \
  /usr/local/bin/openhangar-launcher.sh > /opt/openhangar/openhangar-launcher.sh
chmod 755 /opt/openhangar/openhangar-launcher.sh
crontab -e
```

Add the following line (runs every 3 hours, offset by 7 minutes to avoid the `:00` spike):

```cron
7 */3 * * * /opt/openhangar/openhangar-launcher.sh refresh >> /var/log/openhangar-demo.log 2>&1
```

To verify cron is working, check the log after the first scheduled run:

```bash
tail -f /var/log/openhangar-demo.log
```

### 4. Set up log rotation

Create a logrotate config to cap the log at 1 MB and keep 16 compressed old copies (2 days):

```bash
sudo tee /etc/logrotate.d/openhangar-demo > /dev/null << 'EOF'
/var/log/openhangar-demo.log {
    size 1M
    rotate 16
    compress
    missingok
    notifempty
    copytruncate
}
EOF
```

`copytruncate` truncates the live file in place rather than moving it, so the cron append (`>>`) always writes to the right file. Logrotate runs daily by default via `/etc/cron.daily/logrotate`; no further setup is needed.

---

## What the refresh script does

Each time `refresh.sh` runs:

1. **Reads the reset schedule** from its own crontab entry (or `OPENHANGAR_DEMO_WIPE_CRON` in `.env`) and hands it to the container, which works out the next reset for the countdown banner. Nothing is written to `.env`.
2. **Recreates the app container** from the image the launcher has just pulled and verified, by its digest (`OPENHANGAR_VERIFIED_IMAGE`): the script refuses to run without it. In demo mode every start rebuilds the schema and reseeds all visitor slots, so this is the wipe.
3. **Waits for the container to be healthy** again (up to 10 minutes: the reseed takes a few minutes on a small server), and exits with an error if it isn't.
4. **Prunes dangling Docker images** (`docker image prune -f`) to reclaim disk space.

The script is idempotent — safe to run manually at any time:

```bash
/opt/openhangar/openhangar-launcher.sh refresh
```

---

## Always the current refresh script

`refresh.sh` is bundled inside the Docker image (under `/app/demo-scripts/`).
The launcher takes it from the image it has just pulled and verified, so each
run uses the version of the current release — nothing to download, and
nothing the container could have changed.

---

## Updating to a new release

New releases are published automatically to GHCR on every merge to `main`. The next scheduled cron run (within 3 hours) will pick up the new image automatically. To update immediately without waiting:

```bash
/opt/openhangar/openhangar-launcher.sh refresh
```

---

## Stopping the demo

```bash
docker compose down
```

To also remove the database volume:

```bash
docker compose down -v
```

---

## Troubleshooting

**Slots not being assigned** — check that the seed ran successfully:
```bash
docker exec openhangar-demo-web flask seed-demo
```

**Certificate not issued** — verify your DNS is pointing to the VPS and that the `letsencrypt` cert resolver name in `docker-compose.yml` matches the one configured in your Traefik instance.

**Container unhealthy** — check app logs:
```bash
docker logs openhangar-demo-web --tail 50
```
