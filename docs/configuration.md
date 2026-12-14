# OpenHangar — Configuration Reference

All configuration is done via environment variables, typically in your
`docker-compose.yml` or a `.env` file alongside it.

Every variable that OpenHangar reads starts with `OPENHANGAR_`.

A few additional variables (`OPENHANGAR_HOSTNAME`, `OPENHANGAR_IMAGE`,
`OPENHANGAR_POSTGRES_*`, `OPENHANGAR_WEB_MEM_LIMIT`, `OPENHANGAR_DB_MEM_LIMIT`,
`TRAEFIK_*`) are consumed by the reference `docker-compose.yml` itself rather
than by the application — those are documented inline in
[`docker/.env.example`](../docker/.env.example) (the memory limits in
[Self-hosting](self-hosting.md)).

---

## Master variable list

| Variable | Required | Default | Section |
|---|---|---|---|
| [`OPENHANGAR_DATABASE_URL`](#openhangar_database_url) | Yes | — | [Database](#database) |
| [`OPENHANGAR_SECRET_KEY`](#openhangar_secret_key) | Yes | — | [Core](#core) |
| [`OPENHANGAR_ENV`](#openhangar_env) | No | `production` | [Core](#core) |
| [`OPENHANGAR_E2E_SEED`](#openhangar_e2e_seed) | No | *(disabled)* | [Core](#core) |
| [`OPENHANGAR_SW_ENABLED`](#openhangar_sw_enabled) | No | `false` (in dev) | [Core](#core) |
| [`OPENHANGAR_INSTANT_PAGES`](#openhangar_instant_pages) | No | `true` | [Core](#core) |
| [`OPENHANGAR_PROXY_HOPS`](#openhangar_proxy_hops) | No | `1` | [Core](#core) |
| [`OPENHANGAR_TRUSTED_HOSTS`](#openhangar_trusted_hosts) | No | *(unrestricted)* | [Core](#core) |
| [`OPENHANGAR_RATELIMIT_ENABLED`](#openhangar_ratelimit_enabled) | No | `true` | [Core](#core) |
| [`OPENHANGAR_SESSION_LIFETIME_DAYS`](#openhangar_session_lifetime_days) | No | `30` | [Core](#core) |
| [`OPENHANGAR_SESSION_COOKIE_SECURE`](#openhangar_session_cookie_secure) | No | `true` | [Core](#core) |
| [`OPENHANGAR_WEB_WORKERS`](#openhangar_web_workers) | No | `1` | [Core](#core) |
| [`OPENHANGAR_WEB_THREADS`](#openhangar_web_threads) | No | `4` | [Core](#core) |
| [`OPENHANGAR_ACCESS_LOG`](#openhangar_access_log) | No | *(log file in `/data/logs/`)* | [Core](#core) |
| [`OPENHANGAR_UPGRADE_DIR`](#openhangar_upgrade_dir) | No | *(one-click upgrades disabled)* | [Core](#core) |
| [`OPENHANGAR_ALLOW_UNVERIFIED_UPGRADE`](#openhangar_allow_unverified_upgrade) | No | *(unset: refused)* | [Core](#core) |
| [`OPENHANGAR_SKIP_BACKGROUND_THREADS`](#openhangar_skip_background_threads) | No | *(unset)* | [Core](#core) |
| [`OPENHANGAR_VERSION`](#openhangar_version) | No | *(set by the Docker image)* | [Core](#core) |
| [`OPENHANGAR_DB_HOST`](#openhangar_db_host) | No | `db` | [Database](#database) |
| [`OPENHANGAR_UPLOAD_FOLDER`](#openhangar_upload_folder) | No | `/data/uploads` | [Storage](#storage) |
| [`OPENHANGAR_BACKUP_FOLDER`](#openhangar_backup_folder) | No | `/data/backups` | [Storage](#storage) |
| [`OPENHANGAR_BACKUP_RECIPIENT`](#openhangar_backup_recipient) | No | *(from backup settings)* | [Storage](#storage) |
| [`OPENHANGAR_BACKUP_ENCRYPTION_KEY`](#openhangar_backup_encryption_key) | No | *(unencrypted)* | [Storage](#storage) |
| [`OPENHANGAR_BACKUP_TIME`](#openhangar_backup_time) | No | *(disabled)* | [Storage](#storage) |
| [`OPENHANGAR_BACKUP_RETENTION`](#openhangar_backup_retention) | No | `simple` | [Storage](#storage) |
| [`OPENHANGAR_BACKUP_KEEP`](#openhangar_backup_keep) | No | `30` | [Storage](#storage) |
| [`OPENHANGAR_BACKUP_KEEP_DAYS`](#openhangar_backup_keep_days) | No | `7` | [Storage](#storage) |
| [`OPENHANGAR_BACKUP_KEEP_WEEKS`](#openhangar_backup_keep_weeks) | No | `4` | [Storage](#storage) |
| [`OPENHANGAR_BACKUP_KEEP_MONTHS`](#openhangar_backup_keep_months) | No | `12` | [Storage](#storage) |
| [`OPENHANGAR_AUTO_UPGRADE`](#openhangar_auto_upgrade) | No | `false` | [Storage](#storage) |
| [`OPENHANGAR_RESTORE_ENCRYPTION_KEY`](#openhangar_restore_encryption_key) | No | *(interactive prompt)* | [Storage](#storage) |
| [`OPENHANGAR_MAX_UPLOAD_BYTES`](#openhangar_max_upload_bytes) | No | `52428800` | [Storage](#storage) |
| [`OPENHANGAR_SYNC_SCAN_INTERVAL`](#openhangar_sync_scan_interval) | No | `60` | [Storage](#storage) |
| [`OPENHANGAR_SMTP_HOST`](#openhangar_smtp_host) | No | — | [Email](#email) |
| [`OPENHANGAR_SMTP_PORT`](#openhangar_smtp_port) | No | `587` | [Email](#email) |
| [`OPENHANGAR_SMTP_USER`](#openhangar_smtp_user) | No | — | [Email](#email) |
| [`OPENHANGAR_SMTP_PASSWORD`](#openhangar_smtp_password) | No | — | [Email](#email) |
| [`OPENHANGAR_SMTP_USE_TLS`](#openhangar_smtp_use_tls) | No | `true` | [Email](#email) |
| [`OPENHANGAR_SMTP_FROM_ADDRESS`](#openhangar_smtp_from_address) | No | — | [Email](#email) |
| [`OPENHANGAR_SMTP_FROM_NAME`](#openhangar_smtp_from_name) | No | `OpenHangar` | [Email](#email) |
| [`OPENHANGAR_NOTIFICATION_TIME`](#openhangar_notification_time) | No | `07:00` | [Email](#email) |
| [`OPENHANGAR_EMAIL_SUBJECT_PREFIX`](#openhangar_email_subject_prefix) | No | `true` | [Email](#email) |
| [`OPENHANGAR_ALERT_NTFY_TOPIC_URL`](#openhangar_alert_ntfy_topic_url) | No | — | [Security alerting](#security-alerting) |
| [`OPENHANGAR_ALERT_NTFY_TOKEN`](#openhangar_alert_ntfy_token) | No | — | [Security alerting](#security-alerting) |
| [`OPENHANGAR_ALERT_EMAIL_TO`](#openhangar_alert_email_to) | No | — | [Security alerting](#security-alerting) |
| [`OPENHANGAR_ALERT_WEBHOOK_URL`](#openhangar_alert_webhook_url) | No | — | [Security alerting](#security-alerting) |
| [`OPENHANGAR_OPENAIP_API_KEY`](#openhangar_openaip_api_key) | No | — | [Maps](#maps) |
| [`OPENHANGAR_GEOCODER_URL`](#openhangar_geocoder_url) | No | `https://nominatim.openstreetmap.org` | [Maps](#maps) |
| [`OPENHANGAR_LOGBOOK_READER_URL`](#openhangar_logbook_reader_url) | No | *(off)* | [Logbook reader](#logbook-reader) |
| [`OPENHANGAR_LOGBOOK_PHOTO_KEEP_MONTHS`](#openhangar_logbook_photo_keep_months) | No | `6` | [Logbook reader](#logbook-reader) |
| [`OPENHANGAR_READER_THREADS`](#openhangar_reader_threads) | No | *(number of CPUs)* | [Logbook reader](#logbook-reader) |
| [`OPENHANGAR_READER_PORT`](#openhangar_reader_port) | No | `8080` | [Logbook reader](#logbook-reader) |
| [`OPENHANGAR_READER_MODEL_DIR`](#openhangar_reader_model_dir) | No | `/models` | [Logbook reader](#logbook-reader) |
| [`OPENHANGAR_AIRWORTHINESS_EASA_SYNC_HOUR`](#openhangar_airworthiness_easa_sync_hour) | No | *(random 1–5)* | [Airworthiness](#airworthiness) |
| [`OPENHANGAR_GATUS_ENDPOINT_URL`](#openhangar_gatus_endpoint_url) | No | — | [Monitoring](#monitoring) |
| [`OPENHANGAR_GATUS_AUTH_HEADER`](#openhangar_gatus_auth_header) | No | — | [Monitoring](#monitoring) |
| [`OPENHANGAR_DEMO_WIPE_CRON`](#openhangar_demo_wipe_cron) | No | *(from the crontab)* | [Demo mode](#demo-mode) |
| [`OPENHANGAR_DEMO_NEXT_WIPE_UTC`](#openhangar_demo_next_wipe_utc) | No | — | [Demo mode](#demo-mode) |
| [`OPENHANGAR_DEMO_SLOT_COUNT`](#openhangar_demo_slot_count) | No | `5` | [Demo mode](#demo-mode) |
| [`OPENHANGAR_DEMO_MAX_SLOTS`](#openhangar_demo_max_slots) | No | `20` | [Demo mode](#demo-mode) |
| [`OPENHANGAR_DEMO_BUSY_WINDOW_MINUTES`](#openhangar_demo_busy_window_minutes) | No | `60` | [Demo mode](#demo-mode) |
| [`OPENHANGAR_INSTANCE_URL`](#openhangar_instance_url) | No | — | [Core](#core) |
| [`OPENHANGAR_SETUP_TOKEN`](#openhangar_setup_token) | No | — | [Core](#core) |
| [`OPENHANGAR_ALLOW_SETUP_WITH_DATA`](#openhangar_allow_setup_with_data) | No | — | [Core](#core) |
| [`OPENHANGAR_REPO_URL`](#openhangar_repo_url) | No | GitHub URL | [Core](#core) |
| [`OPENHANGAR_UPGRADE_HOST_DIR`](#openhangar_upgrade_host_dir) | No | *(auto-detected)* | [Host scripts](#host-scripts) |
| [`OPENHANGAR_SERVICE`](#openhangar_service) | No | *(auto-detected)* | [Host scripts](#host-scripts) |
| [`OPENHANGAR_WEB_CONTAINER`](#openhangar_web_container) | No | `openhangar-web` | [Host scripts](#host-scripts) |

---

## Secrets from files

Seven variables carry a secret value: `OPENHANGAR_SECRET_KEY`,
`OPENHANGAR_BACKUP_ENCRYPTION_KEY`, `OPENHANGAR_DATABASE_URL` (embeds the DB
password), `OPENHANGAR_SMTP_PASSWORD`, `OPENHANGAR_OPENAIP_API_KEY`,
`OPENHANGAR_GATUS_AUTH_HEADER`, and `OPENHANGAR_ALERT_NTFY_TOKEN`. Set as a
plain environment variable, a secret's value is visible to anyone who can
run `docker inspect` on the container or read `/proc/<pid>/environ` on the
host.

Each of these seven also accepts an `_FILE`-suffixed variant —
`OPENHANGAR_SECRET_KEY_FILE`, `OPENHANGAR_BACKUP_ENCRYPTION_KEY_FILE`, and so
on — set to a path readable inside the container; its (whitespace-stripped)
contents are used as the value instead. This is the standard Docker/Compose
"secrets from files" pattern and works without Swarm via a compose
`secrets:` block (see the commented example in
[`docker/.env.example`](../docker/.env.example) and
[`docker-compose.yml`](../docker/docker-compose.yml)) or any other
bind-mounted file. Setting both the plain variable and its `_FILE` variant
for the same secret is an error and fails startup immediately. Plain
environment variables keep working unchanged — this is entirely opt-in.

The Postgres image's own `POSTGRES_PASSWORD_FILE` (unrelated to
`OPENHANGAR_DATABASE_URL_FILE`, and native to the `postgres` image rather
than something OpenHangar implements) is a separate, complementary knob for
the database container's own secret — see the example referenced above.

---

## Core

### `OPENHANGAR_SESSION_LIFETIME_DAYS`

How long a logged-in session remains valid, in days. This is an absolute maximum
from login; ordinary activity does not extend the server-side login record. Logging
out or changing account security can invalidate a login earlier.

- **Default**: `30`
- **Example**: `OPENHANGAR_SESSION_LIFETIME_DAYS=90`

Increase this if users (especially PWA users on mobile) find themselves logged
out too frequently. The session cookie is `HttpOnly`, `Secure` (unless
[disabled](#openhangar_session_cookie_secure)), and `SameSite=Lax`; with TOTP
enforced, a longer lifetime is a reasonable trade-off against the
re-authentication burden.

### `OPENHANGAR_SESSION_COOKIE_SECURE`

Whether the session cookie carries the `Secure` attribute.

- **Allowed values**: `false`, `0` or `no` to disable; anything else
  (including a typo) keeps it enabled.
- **Default**: `true`
- **Effect**: browsers only send a `Secure` cookie back over HTTPS (or to
  `localhost`). If you reach OpenHangar over plain `http://` on another
  hostname or IP, the browser drops the session cookie. CSRF validation then
  fails, and the setup wizard or login page just reloads (HTTP 400).
- **Use case**: set to `false` only for a LAN-only install reached over plain
  HTTP, such as the [Raspberry Pi setup](raspberry-pi.md), whose compose
  file already sets it. Leave it at the default for any install served over
  HTTPS, and never disable it on an internet-facing instance: without
  HTTPS, anyone on the network path can read session cookies anyway.

### `OPENHANGAR_SECRET_KEY`

Flask session signing key. Protects session cookies and CSRF tokens.

- **Required**: yes — startup fails if absent or a known placeholder
- **Minimum length**: 32 characters
- **Generate with**: `openssl rand -hex 32`
- **Never reuse** across instances; rotate by restarting the container
- Also accepts `OPENHANGAR_SECRET_KEY_FILE` — see [Secrets from files](#secrets-from-files)

### `OPENHANGAR_ENV`

Application environment. Controls debug output, seed data loading, and email
suppression.

- **Allowed values**: `production`, `development`, `test`, `demo`
- **Default**: `production` — the only value for a real instance.
- `development`: runs Flask's own server with the interactive debugger, and
  loads the development seed (accounts with published passwords) into an
  empty database. Never on an internet-facing host.
- `test`: shows full error tracebacks on error pages. For the test suite only.
- `demo`: **erases the whole database and loads the demo seed on every
  container start.** For the public demo only, on its own database. To
  protect a real instance set to `demo` by mistake, the container refuses to
  start (and changes nothing) when the database holds accounts but no demo
  slots; set `production` again, or give demo mode its own empty database.

### `OPENHANGAR_E2E_SEED`

Add the synthetic fixtures used by browser tests when creating a fresh
**development** seed. This includes future-dated flights reserved for deletion
and fixed, non-secret test invitation/reset tokens.

- **Allowed values:** `1` enables it; any other value leaves it disabled.
- **Default:** disabled.
- **Effect:** only applies when the development seed is first created with
  `OPENHANGAR_ENV=development`; it does not modify an existing database.
- **Use case:** disposable local or CI browser-test instances. Leave unset for
  ordinary development and never enable development seeding in production.

### `OPENHANGAR_SW_ENABLED`

Force-enable the PWA service worker even when running in debug/development mode.

- **Default**: unset — the service worker is automatically disabled when
  `OPENHANGAR_ENV=development` (or `FLASK_ENV=development`) to prevent stale
  cached HTML masking template changes during development.
- **Set to** `true`, `1`, or `yes` to register the service worker anyway.
- **Production**: this variable has no effect — the service worker is always
  active in production.
- **Use case**: testing stale-while-revalidate caching, HTMX prefetch behaviour,
  or offline fallback without switching to a production build.

> **Tip**: while testing with the service worker active, enable
> *Update on reload* in Chrome DevTools → Application → Service Workers to
> force fresh HTML on every reload without having to unregister the SW manually.

### `OPENHANGAR_INSTANT_PAGES`

Whether browsers may show a page from the copy saved on the device at once,
before the server answers (instant screens), for as long as the login is valid.

- **Default**: `true` — saved pages show instantly and are refreshed in the
  background; any save marks them out of date so the next visit fetches them
  again.
- **Set to** `false`, `0` or `no` to turn it off for the whole instance: every
  page then comes from the server first, and saved copies are only used when
  there is no connection. Each device follows the change at its next server
  answer; no browser setting is involved.
- **Shown** read-only on the admin Settings page (Configuration → Settings,
  "Instant screens from saved pages").
- **Use case**: turn it off if users report screens that stay out of date, as
  a workaround until the cause is fixed. Requires a restart of the web
  container to take effect, like every environment variable.

### `OPENHANGAR_RATELIMIT_ENABLED`

Enable or disable request rate limiting (login attempts, and a 200-requests-
per-minute default applied to every route).

- **Allowed values**: `true`, `1`, `yes` to enable (default); anything else
  disables all rate limiting.
- **Default**: `true`
- **Use case**: disable in automated environments that legitimately generate
  high request volume against a single instance in a short time — e.g. a
  browser-driven end-to-end test suite that re-navigates the same
  HTMX-prefetched routes across dozens of test cases. Never disable on an
  internet-facing production instance.

### `OPENHANGAR_PROXY_HOPS`

Number of trusted forwarding values, counted from the right, in each of
`X-Forwarded-For`, `X-Forwarded-Proto` and `X-Forwarded-Host`.

- **Allowed values**: non-negative integer; `0` disables forwarding-header trust.
- **Default**: `1`, retaining existing single-Traefik deployment behavior.
- **Direct access**: set `0` for a published application port or a LAN/Pi deployment
  without a reverse proxy. Forwarding headers then cannot change caller identity,
  protocol or generated URLs.
- **Proxy access**: only the trusted proxy may reach the application port. Keep
  that port off public/LAN interfaces; the reference Traefik compose uses internal
  Docker networks and does not publish it. The proxy must discard untrusted incoming
  forwarding headers and write/normalize the header values itself. Hop counting
  does not authenticate the proxy or make a directly exposed application safe.
- **Several proxies**: use a count matching the actual trusted values in all three
  headers. Normalize those headers at the final trusted boundary if their chains
  differ; do not increase this value to accommodate untrusted incoming values.
- `Forwarded`, `X-Forwarded-Port` and `X-Forwarded-Prefix` are not trusted by this
  setting. The loopback-only readiness probe rejects forwarded requests.

### `OPENHANGAR_TRUSTED_HOSTS`

Comma-separated accepted request hostnames/IP addresses, passed to Flask's
`TRUSTED_HOSTS`. This constrains the origin used for request-generated invite,
password-reset and share URLs as well as ordinary requests.

- **Default**: unset or blank, retaining unrestricted hosts for existing custom
  deployments. Set an explicit list for production.
- **Example**: `hangar.example.com,localhost,127.0.0.1`.
- Hostnames are exact matches; a leading dot (`.example.com`) explicitly allows
  that domain and its subdomains. Ports are not an authorization boundary in
  Flask's host matching. Do not use URL schemes, paths or `*` wildcards.
- Behind a trusted proxy this checks the effective forwarded host; direct mode
  checks the original `Host` header. Untrusted hosts return HTTP 400 before a
  route can generate a link. This is separate from proxy hop configuration.
- Include `localhost` (and `127.0.0.1` if used) so in-container healthchecks work.
  The standard Traefik compose sets this list from `OPENHANGAR_HOSTNAME` plus those
  loopback hosts. On a Pi include every actual LAN hostname/IP used by devices.

### `OPENHANGAR_INSTANCE_URL`

Public URL of this OpenHangar instance. When set, it is included in the footer
of outgoing emails so recipients know which instance sent the message, and
every absolute link the app writes (in e-mails, invitations, password-reset
and passport links) starts with it, whatever host a request named. Set it in
production: without it those links take their host from the request (its
`Host` / `X-Forwarded-Host` header, see `OPENHANGAR_TRUSTED_HOSTS`), and a
client who can choose that header could make an e-mail point to another site.

- **Default**: unset — emails show a generic "this OpenHangar instance" phrase,
  and links use the request's host
- **Example**: `https://hangar.example.com`
- Must be a fully qualified URL (including `https://`).
- Typically derived from `OPENHANGAR_HOSTNAME` in the compose file:
  `OPENHANGAR_INSTANCE_URL=https://${OPENHANGAR_HOSTNAME}`

### `OPENHANGAR_ALLOW_SETUP_WITH_DATA`

The first-run setup stays closed while the database has no account but the
data folders already hold this instance's uploads or backups. That usually
means the database was replaced by a new, empty one, for example after a
PostgreSQL upgrade that didn't carry the old data over. Setting up a new
instance there would start from nothing, and anyone reaching `/setup` first
would own it. The page shown instead says how to restore a backup.

- **Default**: unset — setup is closed in that situation
- **Allowed values**: `1`, `true` or `yes` to open the setup anyway
- **Use case**: deliberately starting a new instance on folders that keep an
  older instance's files; restoring a backup (`docker/restore.sh`) doesn't
  need it

### `OPENHANGAR_SETUP_TOKEN`

A secret the first-run setup wizard asks for. Until the first account exists,
whoever reaches `/setup` first creates it and becomes the instance admin; a
new public hostname shows up in certificate-transparency logs within minutes,
and scanners visit it. With this set, the wizard opens only from
`https://your-openhangar-instance/setup?token=<the token>`; any other visit
gets a "setup link required" page.

- **Default**: unset — the wizard is open to the first visitor (fine when the
  instance is not reachable from the internet until it is set up)
- **Format**: any string; generate one with `openssl rand -hex 16`
- **Effect**: checked once per browser session, and ignored once an account
  exists, so it can stay in `.env` or be removed after setup

### `OPENHANGAR_REPO_URL`

Public repository URL shown in the footer and update-check notifications.

- **Default**: `https://github.com/e2jk/OpenHangar`
- Override only if you fork and self-host a renamed instance.

### `OPENHANGAR_WEB_WORKERS`

Number of gunicorn worker processes serving the application.

- **Default**: `1`
- **Example**: `OPENHANGAR_WEB_WORKERS=4`
- Each worker is a separate OS process holding its own full copy of the
  application in memory.
- Sign-in protection is shared by all workers and survives a restart: failed
  sign-in counts, the per-address backoff, account locks and already-used
  authenticator codes are stored in the database.
- The per-route request limits (Flask-Limiter, e.g. `20 per minute` on the
  sign-in form) and the response cache (Flask-Caching) are kept in memory per
  process: with several workers, each counts on its own (a `20 per minute`
  limit becomes roughly `20 × workers` per minute) and cache misses multiply.
  They are a coarse first line; the database-backed sign-in protection above
  does not depend on them.
- Raising this above `1` gives true multi-core parallelism and process-level
  fault isolation — useful for a larger, busier installation.

### `OPENHANGAR_WEB_THREADS`

Number of threads per gunicorn worker.

- **Default**: `4`
- **Example**: `OPENHANGAR_WEB_THREADS=8`
- Any value above `1` switches gunicorn to the `gthread` worker class.
  Threads keep a worker serving other requests while one request is busy with
  a slow operation (GIF/PNG track rendering, GPS file parsing, backup ZIP
  creation) — and, unlike separate worker processes, threads share memory
  correctly, which is why the default is one worker with several threads
  rather than several workers.

### `OPENHANGAR_ACCESS_LOG`

Where HTTP access logs are written.

- **Default**: unset — access logs go to `/data/logs/openhangar-access.log`
  (rotated) when `/data/logs` is mounted and writable, else to stdout
  (`docker logs`).
- **Set to** `1` to send access logs to stdout (`docker logs`) instead;
  no file is written in that mode.
- Secret URL tokens (share and showcase links, password resets, invitations,
  reminder snooze links, passport links) are redacted in either mode. A
  reverse proxy's own access log doesn't redact them: the reference
  `docker/docker-compose.yml` therefore leaves Traefik's access log off.
- See [Logs](self-hosting.md#logs) for
  volume-mount and log-rotation guidance.

### `OPENHANGAR_UPGRADE_DIR`

Container path of the shared directory used by the one-click upgrade feature.

- **Default**: unset — one-click upgrades are disabled (the **Upgrade now**
  button does not appear on the config page).
- **Example**: `OPENHANGAR_UPGRADE_DIR=/data/upgrade`
- Requires a matching volume mount and a host-side cron job — see
  [One-click upgrades](self-hosting.md#one-click-upgrades-optional) for the
  full setup. The cron job runs `openhangar-launcher.sh upgrade`, which looks
  for this folder's host side at `./upgrade` or `./openhangar/data/upgrade`
  next to `.env`;
  if yours is elsewhere, set `OPENHANGAR_UPGRADE_HOST_DIR` to its host path in
  `.env` (read by the launcher on the host, not by the container).

### `OPENHANGAR_ALLOW_UNVERIFIED_UPGRADE`

Read by `upgrade.sh` on the host, from `.env`. A one-click upgrade checks
the new image's cosign signature first and stops if it cannot: cosign is
missing, or the image has no registry digest (a locally built one).

- **Allowed values**: `1` to upgrade anyway, without verification.
- **Default**: unset — such an upgrade is refused and the running container
  is left as it is (it used to go ahead with only a warning).
- **Use case**: a test instance running a locally built image. Install
  cosign instead on any instance holding real data.

### `OPENHANGAR_SKIP_BACKGROUND_THREADS`

Set to any non-empty value to skip starting the background threads (backup
scheduler, notification scheduler, EASA airworthiness sync, upload-folder
sync watcher).

- **Default**: unset — background threads start normally in the web server
  (gunicorn, `python init.py`, `flask run`).
- One-off `flask` commands (`backup-now`, `restore-backup`, `shell`, …) never
  start them, whether or not this is set. Set it for other scripts that create
  the app where the schedulers are unwanted; not needed in normal operation.

### `OPENHANGAR_VERSION`

The application version shown in the UI footer and used by the update check.

- Set automatically by the Docker image at build time — do not set manually.

---

## Database

### `OPENHANGAR_DATABASE_URL`

PostgreSQL connection string.

- **Required**: yes in production
- **Format**: `postgresql://user:password@host:port/dbname`
- SQLite (`sqlite:///:memory:`) is accepted in `development` and `test` environments only.
- Startup validation rejects non-PostgreSQL schemes in `production` and `demo` modes.
- Also accepts `OPENHANGAR_DATABASE_URL_FILE` — see [Secrets from files](#secrets-from-files).
  `docker/wait-for-postgres.py` (the container's own startup wait) honours it too.

### `OPENHANGAR_DB_HOST`

Hostname the container entrypoint pings while waiting for PostgreSQL to accept
connections before starting the app.

- **Default**: `db`
- Set this if your database service has a different Compose service name
  (the reference `docker-compose.yml` sets it for you).
- This only affects the startup wait — the actual connection always uses
  [`OPENHANGAR_DATABASE_URL`](#openhangar_database_url).

---

## Storage

### `OPENHANGAR_UPLOAD_FOLDER`

Host path inside the container where uploaded documents and photos are stored.

- **Default**: `/data/uploads`
- Mount a host directory or a Syncthing-shared directory here — see the
  [Document storage & Syncthing/file syncing](self-hosting.md#document-storage--syncthing-file-syncing) guide.

### `OPENHANGAR_BACKUP_FOLDER`

Host path inside the container where encrypted backup archives are written.

- **Default**: `/data/backups`
- Mount a host directory so backups survive container restarts.

### `OPENHANGAR_BACKUP_RECIPIENT`

One or more native age X25519 public keys (`age1…`), separated by commas,
spaces or newlines. Backups are written as `.zip.age`. Any corresponding
private key can decrypt them. The environment value, or a value supplied
via `OPENHANGAR_BACKUP_RECIPIENT_FILE`, takes precedence over the public
keys saved in Configuration → Backup. Keep the private keys off the server.

### `OPENHANGAR_BACKUP_ENCRYPTION_KEY`

Legacy AES-256-GCM passphrase used during the migration window when no age recipient is configured. See [#764](https://github.com/e2jk/OpenHangar/issues/764) for retirement.

- **Default**: unset — backups are stored unencrypted
- Whitespace-only values are rejected at startup, and so is any value
  containing "change" — the example values in `docker/.env.example` and the
  Raspberry Pi compose file are published, so they would protect nothing.
- **Store the key separately from the backup files** (e.g. in a password manager).
  Without it a backup cannot be decrypted.
- **Generate with**: `openssl rand -hex 32`
- This key is **only used when creating backups**, never for restoration.
  See [`OPENHANGAR_RESTORE_ENCRYPTION_KEY`](#openhangar_restore_encryption_key).
- Also accepts `OPENHANGAR_BACKUP_ENCRYPTION_KEY_FILE` — see [Secrets from files](#secrets-from-files)

### `OPENHANGAR_BACKUP_TIME`

Time of day (24-hour `HH:MM`, **UTC**) at which the built-in scheduler runs a
daily backup.

- **Default**: unset — no scheduled backups (on-demand and `flask backup-now`
  still work)
- **Example**: `OPENHANGAR_BACKUP_TIME=02:30`
- Only one gunicorn worker performs the backup per day (advisory-lock guard).
- After every successful scheduled backup, retention prunes old archives —
  see [`OPENHANGAR_BACKUP_RETENTION`](#openhangar_backup_retention).
- The Configuration page shows the schedule and warns when the last
  successful backup is older than 2 days while scheduling is enabled.

### `OPENHANGAR_BACKUP_RETENTION`

Which retention scheme prunes the backup folder after a successful scheduled
backup.

- **Allowed values**: `simple`, `gfs`
- **Default**: `simple`
- `simple` keeps the newest [`OPENHANGAR_BACKUP_KEEP`](#openhangar_backup_keep)
  backups and deletes the rest.
- `gfs` (grandfather-father-son) keeps **every** backup for
  [`OPENHANGAR_BACKUP_KEEP_DAYS`](#openhangar_backup_keep_days) days, then the
  newest backup per week for
  [`OPENHANGAR_BACKUP_KEEP_WEEKS`](#openhangar_backup_keep_weeks) weeks, then
  the newest per month for
  [`OPENHANGAR_BACKUP_KEEP_MONTHS`](#openhangar_backup_keep_months) months,
  then the newest per year forever. With the defaults that is: 7 daily,
  4 weekly, 12 monthly, one per year thereafter.
- Weeks/months/years are counted as **distinct periods that have backups**
  (like restic's `--keep-weekly`), so gaps in the schedule never shrink the
  retained history.
- Whatever the scheme, pruning only runs after a **successful** scheduled
  backup — a broken backup pipeline never deletes the archives you still
  have. Backups triggered manually or via `flask backup-now` do not prune.

### `OPENHANGAR_BACKUP_KEEP`

How many successful backups to keep when the `simple` retention scheme
prunes the backup folder. Ignored under `gfs`.

- **Default**: `30`
- Must be a positive integer.

### `OPENHANGAR_BACKUP_KEEP_DAYS`

`gfs` scheme only: how many days of history keep **all** backups.

- **Default**: `7`
- Must be a positive integer.

### `OPENHANGAR_BACKUP_KEEP_WEEKS`

`gfs` scheme only: after the daily window, keep the newest backup per week
for this many weeks.

- **Default**: `4` (roughly one month)
- Must be a positive integer.

### `OPENHANGAR_BACKUP_KEEP_MONTHS`

`gfs` scheme only: after the weekly tier, keep the newest backup per month
for this many months. Older backups are thinned to one per year, kept
forever.

- **Default**: `12`
- Must be a positive integer.

### `OPENHANGAR_AUTO_UPGRADE`

Automatically trigger a one-click upgrade right after each successful
scheduled backup, when a newer version is published.

- **Default**: `false`
- **Example**: `OPENHANGAR_AUTO_UPGRADE=true`
- Runs on the exact same schedule as
  [`OPENHANGAR_BACKUP_TIME`](#openhangar_backup_time) — there is no separate
  time to configure. After every successful nightly backup, OpenHangar checks
  the published version list and writes the same upgrade-trigger file the
  **Upgrade now** button writes, only if a newer version exists and no
  upgrade is already in progress.
- **Requires both `OPENHANGAR_BACKUP_TIME` and
  [`OPENHANGAR_UPGRADE_DIR`](#openhangar_upgrade_dir) to be set.** An
  automatic upgrade must never run without a fresh backup to fall back on —
  the app refuses to start if `OPENHANGAR_AUTO_UPGRADE` is enabled without
  both configured.
- See [One-click upgrades](self-hosting.md#one-click-upgrades-optional) for
  the host-side cron setup that actually performs the upgrade once the
  trigger file is written.

### `OPENHANGAR_RESTORE_ENCRYPTION_KEY`

Passphrase used **only when restoring** an encrypted backup. Never used for creating backups.

- **Default**: unset — the restore script prompts interactively for the key
- Whitespace-only values are rejected at startup.
- Set this when the backup originates from a different environment (e.g. restoring a
  production backup on a development server whose `OPENHANGAR_BACKUP_ENCRYPTION_KEY`
  differs from production's). This prevents accidentally attempting decryption with
  the wrong key.
- On a single-environment setup where backup and restore keys are the same, you can
  point both variables at the same value in `.env`:
  ```ini
  OPENHANGAR_BACKUP_ENCRYPTION_KEY=my-secret
  OPENHANGAR_RESTORE_ENCRYPTION_KEY=my-secret  # optional; omit to be prompted
  ```

### `OPENHANGAR_MAX_UPLOAD_BYTES`

Maximum file size accepted for uploads (GPS files, photos, documents). Flask
returns HTTP 413 if exceeded.

- **Default**: `52428800` (50 MB)
- Must be a positive integer (bytes). No suffixes like `50MB`.

### `OPENHANGAR_SYNC_SCAN_INTERVAL`

How often (in seconds) the background watcher scans `OPENHANGAR_UPLOAD_FOLDER`
for new files that arrived via Syncthing or manual copy.

- **Default**: `60`
- Must be a positive integer.

---

## Email {#email}

Outbound email is used for transactional messages such as welcome emails,
maintenance alerts, and airworthiness notifications.

All settings are read at send time — no database row is involved. To apply a
change, update your `.env` / `docker-compose.yml` and restart the container.

The Configuration page (`/config/`) shows the current status of each variable
(password masked; unset variables clearly marked).

Email is **disabled** when `OPENHANGAR_SMTP_HOST` or `OPENHANGAR_SMTP_FROM_ADDRESS`
is unset, or when `OPENHANGAR_ENV=demo`.

> **Note — Sent folder:** OpenHangar submits mail via SMTP and does not save a
> copy to the sender's Sent folder. If you want outgoing messages to appear
> there, configure your mail server to do so (e.g. a Sieve "fileinto" rule, or
> a per-mailbox "copy to Sent" setting if your server supports it).

### `OPENHANGAR_SMTP_HOST`

SMTP server hostname.

- **Required** to enable email
- Example: `smtp.gmail.com`, `mail.example.com`

### `OPENHANGAR_SMTP_PORT`

SMTP server port.

- **Default**: `587`
- Use `587` for STARTTLS (recommended), `465` for implicit TLS, `25` for plain SMTP.
- Must be an integer between 1 and 65535.

### `OPENHANGAR_SMTP_USER`

SMTP login username. Leave unset for unauthenticated relays.

### `OPENHANGAR_SMTP_PASSWORD`

SMTP login password.

- Also accepts `OPENHANGAR_SMTP_PASSWORD_FILE` — see [Secrets from files](#secrets-from-files)

### `OPENHANGAR_SMTP_USE_TLS`

Whether to use TLS: implicit TLS on port `465`, STARTTLS on any other port.

- **Default**: `true`
- Set to `false` for plain SMTP (not recommended in production).
- With TLS on, the mail server's certificate and host name are verified
  against the container's trusted certificate authorities. A relay whose
  certificate comes from your own authority (or is self-signed) is refused
  until you trust it: mount the CA certificate into the container and set
  Python's standard `SSL_CERT_FILE` variable to its path.
- Security alert e-mails ([`OPENHANGAR_ALERT_EMAIL_TO`](#openhangar_alert_email_to))
  use the same connection settings.

### `OPENHANGAR_SMTP_FROM_ADDRESS`

The `From` address for all outgoing email.

- **Required** to enable email
- Example: `no-reply@example.com`

### `OPENHANGAR_SMTP_FROM_NAME`

Display name shown alongside the `From` address.

- **Default**: `OpenHangar`

### `OPENHANGAR_NOTIFICATION_TIME`

Time of day (UTC) at which daily maintenance-due notifications are sent.

- **Default**: `07:00`
- Format: `HH:MM` (24-hour UTC). Example: `07:30`

### `OPENHANGAR_EMAIL_SUBJECT_PREFIX`

Prefix every outgoing email's subject with a small-airplane emoji (`🛩️`), so
OpenHangar's notifications (expiring airworthiness, insurance, maintenance,
etc.) are easy to spot in a crowded inbox.

- **Allowed values**:
  - `true`, `1`, `yes` (default) — use the default `🛩️` emoji.
  - `false`, `0`, `no` — disable the prefix entirely.
  - Any other short value (max 16 characters, emoji or plain text) — used
    verbatim as a custom prefix instead of the default emoji, e.g.
    `OPENHANGAR_EMAIL_SUBJECT_PREFIX=🚁` or `OPENHANGAR_EMAIL_SUBJECT_PREFIX=[Club]`.
  - A whitespace-only value, or one longer than 16 characters, fails startup
    validation.
- **Default**: `true` (`🛩️`)
- Applies to every email OpenHangar sends (notifications, the welcome email,
  and the Configuration page's test email) — it is applied once, in
  `send_email()`, not per notification type.
- **Use case**: set to `false` if you'd rather keep a plain, emoji-free
  subject line, or to a different emoji to match your fleet or club branding.

### Example `.env` snippet

```dotenv
OPENHANGAR_SMTP_HOST=smtp.gmail.com
OPENHANGAR_SMTP_PORT=587
OPENHANGAR_SMTP_USER=your-account@gmail.com
OPENHANGAR_SMTP_PASSWORD=your-app-password
OPENHANGAR_SMTP_USE_TLS=true
OPENHANGAR_SMTP_FROM_ADDRESS=your-account@gmail.com
OPENHANGAR_SMTP_FROM_NAME=OpenHangar
```

> **Gmail note:** Use an [App Password](https://support.google.com/accounts/answer/185833)
> rather than your account password.  App Passwords require 2-Step Verification to be enabled.

---

## Security alerting

When a high-severity security event occurs (account lockout, TOTP replay attack,
privilege change), OpenHangar can push a real-time alert via up to three channels.
Each channel is independently enabled by setting its env var; unset vars silently
disable that channel. A 60-second debounce per event type prevents alert storms.

**Escalated events that trigger an alert:**
- `auth.login.account_locked` / `auth.login.account_blocked` — active brute force
- `auth.totp.replay` — targeted session attack
- `auth.totp.locked` — five wrong authenticator codes for one user: someone
  may hold the password and be guessing the second factor (the codes are
  then refused for 30 minutes)
- `auth.totp.disabled` — two-factor authentication turned off on an account
- `users.role.changed` / `users.access.revoked` — post-authentication privilege change
- `backup.verification_failed` — a backup that could not be verified

### `OPENHANGAR_ALERT_NTFY_TOPIC_URL`

ntfy topic URL for push notifications.

- Example: `https://ntfy.sh/your-private-topic`
- Works with the free hosted service or a self-hosted ntfy instance.
- Must start with `http://` or `https://`.
- Choose a long random topic name to keep it private (`openssl rand -hex 16`).

### `OPENHANGAR_ALERT_NTFY_TOKEN`

ntfy access token, sent as `Authorization: Bearer <token>`.

- **Optional** — only needed for a self-hosted ntfy instance whose
  `auth-default-access` is not `allow` (i.e. topics aren't publicly
  writable by default). The free `ntfy.sh` service and an `allow`-default
  self-hosted instance don't need this — an unguessable topic name is
  enough.
- Generate a token scoped to just the alert topic (e.g. `ntfy token add
  <user>` — no `--expires` flag means it never expires — after granting
  that user write access to the topic) rather than reusing an admin token.
- Also accepts `OPENHANGAR_ALERT_NTFY_TOKEN_FILE` — see [Secrets from files](#secrets-from-files)

### `OPENHANGAR_ALERT_EMAIL_TO`

Recipient address for security alert emails.

- Example: `admin@example.com`
- Requires `OPENHANGAR_SMTP_HOST` and `OPENHANGAR_SMTP_FROM_ADDRESS` to also be set.
- Startup validation rejects this setting if SMTP is not configured.

### `OPENHANGAR_ALERT_WEBHOOK_URL`

HTTP(S) endpoint that receives a JSON POST `{"event": "...", "detail": "..."}`.

- Covers Slack/Discord incoming webhooks and custom receivers.
- Must start with `http://` or `https://`.

All three channels can be active simultaneously. See
[self-hosting.md](self-hosting.md#security-alerting) for setup examples.

---

## Maps

### `OPENHANGAR_OPENAIP_API_KEY`

[OpenAIP](https://www.openaip.net/) API key for aviation map tiles (airspaces,
airways, airports).

- When set, the container writes the key into the database on startup, overwriting
  any value previously saved via the UI.
- Removing the variable leaves the stored key untouched.
- Also accepts `OPENHANGAR_OPENAIP_API_KEY_FILE` — see [Secrets from files](#secrets-from-files)

### `OPENHANGAR_GEOCODER_URL`

Address and place-name search (for example when adding a place): the base URL
of a Nominatim-compatible geocoder.

- **Default:** `https://nominatim.openstreetmap.org`, the public OpenStreetMap
  service, used within its
  [usage policy](https://operations.osmfoundation.org/policies/nominatim/):
  searches only when someone presses Search (never while typing), at most one
  request per second for the whole instance (shared by all workers), an
  identifying User-Agent, repeated searches answered from an in-memory cache,
  and the "© OpenStreetMap contributors" attribution next to the results.
- **Another server:** set the base URL of your own or a commercial
  Nominatim-compatible service (`http://` or `https://`, without `/search`),
  for example `http://nominatim.internal:8080`.
- **Disable:** set it to an empty value. Address search then says it is turned
  off; placing the pin on the map and typing coordinates keep working.
- Searches go from the OpenHangar server, never from the browser: users' IP
  addresses are not sent to the geocoder. The search text is never logged or
  stored on disk.

---

## Logbook reader

### `OPENHANGAR_LOGBOOK_READER_URL`

Reading photos of paper airframe logbooks and proposing the flights they
contain. The reading runs in a separate, optional container
(`ghcr.io/e2jk/openhangar-reader`), on your own server: no photo leaves it.
See [Self-hosting → Logbook photo reading](self-hosting.md#logbook-photo-reading-optional).

- **Default:** unset — photos of logbook pages are only stored, for review by
  hand.
- **Format:** the reader's base URL as the web container sees it, for example
  `http://reader:8080` (without `/read`). Only `http://` and `https://` URLs
  are used; anything else is ignored, with a warning in the log.
- **Effect:** after photos of an airframe logbook are uploaded, they are sent
  to the reader in the background, with the aircraft's recent recorded
  flights, usual airfields and pilots, so it can cross-check what it reads.
  Reading a page takes a few minutes on a typical server CPU. The proposed
  rows appear on the pending update's page; values that were hard to read
  are marked. A photo of an hour counter attached on the flight form is read
  too (in about half a second): the form offers the value, to use after
  checking it against the photo.
- **The reader container** downloads its handwriting model (about 250 MB, a
  pinned version checked against its SHA-256) on first start into its
  `/models` volume, and only then reports ready. It needs no API key and
  makes no other outside connection.

### `OPENHANGAR_LOGBOOK_PHOTO_KEEP_MONTHS`

How long the original logbook photos are kept once their flights are saved.

- **Default:** `6` (months).
- **Format:** a whole number of months; `0` keeps the originals for ever.
  Anything else is ignored, with a warning in the log (the default is used).
- **Effect:** each logbook photo is kept twice: as taken, and as the page
  the reader straightened from it (what the logbook archive shows). The
  original is what allows placing the page corners by hand when the
  straightening went wrong, so it is kept while the update is pending and
  for this many months after its flights are saved. The daily job then
  moves it to the trash (`_trash/` in the uploads folder), and deletes it
  from there 30 days later. A photo the reader couldn't straighten keeps
  its original: it is the only image of that page. Until it goes, the
  update's page says when.
- **Use case:** a longer time to be able to fix a straightened page long
  after; `0` to keep every photo as taken; a shorter time to save disk
  space and backup size.

The three variables below are read by the reader container itself (set them
on the `reader` service, not on the web one). The defaults suit most setups.

### `OPENHANGAR_READER_THREADS`

How many CPU threads the reader uses to read one photo.

- **Default:** the number of CPUs the container sees.
- **Use case:** lower it on a small server that also runs the web container,
  so a reading doesn't slow pages down; it then takes longer.

### `OPENHANGAR_READER_PORT`

Port the reader listens on inside its container.

- **Default:** `8080`. Change `OPENHANGAR_LOGBOOK_READER_URL` to match.

### `OPENHANGAR_READER_MODEL_DIR`

Folder, inside the reader container, where the handwriting model is
downloaded and kept.

- **Default:** `/models` — mount a volume there so the model is downloaded
  only once.

---

## Airworthiness

### `OPENHANGAR_AIRWORTHINESS_EASA_SYNC_HOUR`

Hour (UTC, 0–23) at which the daily EASA airworthiness sync runs (ADs, SIBs).

- **Default**: a random hour between 01:00 and 05:00 UTC chosen at startup, so
  that different instances do not all hit the EASA servers at the same time.
- Example: `3` (runs at 03:00 UTC)
- Only active in `production` mode.

---

## Monitoring

When `OPENHANGAR_GATUS_ENDPOINT_URL` is set, the **System** section of the
config page displays four live SVG badges fetched from your Gatus instance:
uptime over 24 h and 30 d, and response time over 24 h and 30 d.  The fetch
is done server-side, so credentials never reach the browser.

### `OPENHANGAR_GATUS_ENDPOINT_URL`

Full URL to the Gatus endpoint detail page for this OpenHangar instance.
Setting this variable is sufficient to enable the monitoring section.

- Example: `https://uptime.example.com/endpoints/openhangar_openhangar-production`
- The URL must contain `/endpoints/` so OpenHangar can split it into a base URL
  and an endpoint key.  The key follows Gatus's `<GROUP>_<ENDPOINT-NAME>`
  convention (spaces and special characters replaced by hyphens).

### `OPENHANGAR_GATUS_AUTH_HEADER`

Base64-encoded `user:password` string used in the `Authorization: Basic …`
header when fetching badges from a password-protected Gatus instance.

- Encode with: `echo -n 'user:password' | base64`
- **Optional** — leave unset if your Gatus instance is publicly accessible.
- Also accepts `OPENHANGAR_GATUS_AUTH_HEADER_FILE` — see [Secrets from files](#secrets-from-files)

### Example `.env` snippet

```bash
OPENHANGAR_GATUS_ENDPOINT_URL=https://uptime.example.com/endpoints/openhangar_openhangar-production
# Only needed if Gatus is behind HTTP Basic Auth:
# OPENHANGAR_GATUS_AUTH_HEADER=dXNlcjpwYXNzd29yZA==
```

---

## Host scripts

Read from `.env` by the host-side scripts (`openhangar-launcher.sh`,
`upgrade.sh`, `restore.sh`), not by the container. Each one finds the right
value on its own in the reference setup; set them only when it guesses wrong,
for instance with several OpenHangar instances on one host or renamed
services. (See also
[`OPENHANGAR_ALLOW_UNVERIFIED_UPGRADE`](#openhangar_allow_unverified_upgrade).)

The launcher also passes `OPENHANGAR_SCRIPT_DIR` and
`OPENHANGAR_VERIFIED_IMAGE` to the scripts it runs: they are set for each run,
never in `.env`.

### `OPENHANGAR_UPGRADE_HOST_DIR`

Host path of the folder mounted at
[`OPENHANGAR_UPGRADE_DIR`](#openhangar_upgrade_dir) for one-click upgrades.

- **Default:** unset — the launcher looks for `./upgrade` or
  `./openhangar/data/upgrade` next to `.env`.
- **Use case:** the upgrade folder lives somewhere else on the host.

### `OPENHANGAR_SERVICE`

Compose service name of the web container that `upgrade.sh` recreates.

- **Default:** unset — the service whose mount is the upgrade folder, or
  `openhangar-web` if none is found.
- **Use case:** the detection picks the wrong service, e.g. two instances
  sharing one folder layout.

### `OPENHANGAR_WEB_CONTAINER`

Name of the web container that `restore.sh` restores into.

- **Default:** `openhangar-web`. On a demo setup, `OPENHANGAR_DEMO_WEB_CONTAINER`
  is used when this is unset, and `OPENHANGAR_DEMO_IMAGE` stands in for
  `OPENHANGAR_IMAGE`.
- **Use case:** the web container has another name in your compose file.

---

## Demo mode

These variables are only meaningful when `OPENHANGAR_ENV=demo`.

### `OPENHANGAR_DEMO_WIPE_CRON`

The demo's reset schedule, as the first five fields of a cron line. The
countdown banner shows the next reset worked out from it.

- **Default:** `demo/refresh.sh` reads it from the crontab entry that runs it
  and hands it to the container, so you normally don't set it. Set it in
  `.env` only when that entry isn't in the user's crontab (e.g. a `cron.d`
  file).
- **Format:** minute and hour fields as cron takes them (numbers, lists,
  ranges, `*/N`); the day fields must be `*`. Example: `7 */3 * * *`. Read
  as UTC: the server's cron should run on UTC (`refresh.sh` warns when it
  doesn't). Anything else is ignored, with a warning in the log, and the
  banner shows no time.
- **Effect:** the next reset is the first time the schedule matches after
  the container started (each reset recreates it), so a restart between
  resets doesn't change it. Cron's own rules apply: `*/5` in the hour field
  is 00, 05, 10, 15 and 20 every day.

### `OPENHANGAR_DEMO_NEXT_WIPE_UTC`

ISO-8601 datetime of the next scheduled demo wipe, the older way of showing
it. Used only when `OPENHANGAR_DEMO_WIPE_CRON` is not set.

- `demo/refresh.sh` writes it into `.env` ("now + 3 hours") only when it
  finds no reset schedule; when it does, it removes this line.
- Example: `2024-06-01T09:07:00Z`

### `OPENHANGAR_DEMO_SLOT_COUNT`

Number of isolated visitor slots provisioned on startup and after each refresh.

- **Default**: `5`
- Must be a positive integer. Values above `OPENHANGAR_DEMO_MAX_SLOTS` are reduced to that cap.

### `OPENHANGAR_DEMO_MAX_SLOTS`

Maximum total number of demo slots, including the base pool. If all existing
slots are busy, a visitor gets a newly seeded slot until this limit is reached.
Additional visitors then see the demo-full page. The next refresh removes the
overflow and recreates the base pool.

- **Default**: `20`
- Accepts positive integers up to `100`. Larger values are capped at `100`.
- Invalid or non-positive values use the default. Lowering the cap takes full
  effect at the next refresh if the instance already has more slots.


### `OPENHANGAR_DEMO_BUSY_WINDOW_MINUTES`

How long (in minutes) a demo slot is considered "active" after its last use,
for the purpose of the "demo is busy" check.

- **Default**: `60`
- Must be a positive integer.
