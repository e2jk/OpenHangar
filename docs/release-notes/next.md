# PostgreSQL 19 with an automatic upgrade; one table for both logbooks

- **PostgreSQL 19, kept up to date by OpenHangar.** The database now runs
  from its own Compose file, `openhangar-managed/openhangar.yml`, which
  `docker-compose.yml` includes and one-click upgrades (the nightly one
  included) keep up to date, so the database follows the PostgreSQL version
  each release supports, one version at a time. On such a change the
  instance is backed up first, a one-shot `openhangar-db-upgrade` service
  upgrades the database in place (`pg_upgrade`, a few seconds to minutes,
  as much free disk space as the database takes), and if the database
  doesn't start, the previous file is put back and it starts as before.
  Several instances in one compose file each get their own file. **Existing
  installs move to it once, by hand** (until then, a database pinned to
  `postgres:18-alpine` in `.env` stays on 18): see "The managed database" in
  docs/self-hosting.md (#845, #819).
- When the database has no account but the data folders already hold this
  instance's uploads or backups (most likely a database replaced by an
  empty one, for example after a PostgreSQL upgrade), the first-run setup
  is no longer offered to whoever reaches it first: a page explains what
  probably happened and how to restore a backup.
  `OPENHANGAR_ALLOW_SETUP_WITH_DATA=1` opens the setup deliberately.
- After a PostgreSQL upgrade, the instance admin is told the previous
  database is kept next to the new one (the bell and the Configuration
  page). Once a backup of the upgraded database has succeeded, it can be
  deleted from the Configuration page with one-click upgrades set up, or
  the page shows the command to run (#845).
- Restoring a backup is now all or nothing: the first error stops it and
  nothing is restored (it could leave a database restored in part). A
  backup from a newer PostgreSQL version restores into an older one when
  it can, with a warning.
- The aircraft logbook and the pilot logbook now share one table: the same
  look, columns drawn the same way, and in both a full view (EASA-style
  grouped columns, with departure and arrival places and times and a
  Remarks column) and a compact one that fits the screen. Dates read the
  same in both (e.g. 07 Dec 2026). The pilot logbook drops a duplicated
  Night column under Single Pilot (night time stays under Conditions).
- Add a private debrief from your flight log to capture what happened and
  what to practise next. Your latest unfinished goal appears when you log
  another flight (#673).
- Run a private pre-flight check from the pilot logbook or when opening a
  new flight form. It groups borderline factors for review. You can save the
  check privately, keep the records as they appeared at the time, and link
  it to your flight debrief (#842).
- Upgrading from the Configuration page: the page shows when it is taking
  the pre-upgrade backup, and stays on the progress screen until the new
  version answers. Open tabs no longer take the restart for a sign-out
  ("Your account session changed") or show the offline page (#856).

**Maintenance**

- The upgrade image (`ghcr.io/e2jk/openhangar-pg-upgrade`) is built and
  rehearsed in CI on every change: an 18 database upgraded with the same
  rows, a second run doing nothing, the old database still starting, and
  nothing done for a database still pinned to 18. CI now tests against
  PostgreSQL 19.
- One-click upgrades only let an image whose signature was checked in the
  same run write the database's Compose file (not after a failed download,
  nor with `OPENHANGAR_ALLOW_UNVERIFIED_UPGRADE=1`), and its generator runs
  in a locked-down container. Deleting the old database after an upgrade
  takes the running version from the database image, not from a file the
  database could change.
- The database upgrade image writes its note for the admin page without
  following a link left in the backups folder, which could have overwritten
  a database file (#858).
