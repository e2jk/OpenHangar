# PostgreSQL 19 with an automatic upgrade; one table for both logbooks

- **PostgreSQL 19.** The compose files now run PostgreSQL 19, and a new
  one-shot `openhangar-db-upgrade` service upgrades the existing
  PostgreSQL 18 database before the database starts (`pg_upgrade`, a few
  seconds to minutes; it needs as much free disk space as the database
  takes). The old database is kept next to the new one, so going back to
  the 18 image undoes it. **If your `.env` sets
  `OPENHANGAR_POSTGRES_IMAGE_TAG=postgres:18-alpine`** (as the example
  file did), nothing changes until you set it to `postgres:19-alpine` or
  remove the line. A setup of your own without that service must keep its
  database image on 18 or add it. See "PostgreSQL major upgrades" in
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

**Maintenance**

- The upgrade image (`ghcr.io/e2jk/openhangar-pg-upgrade`) is built and
  rehearsed in CI on every change: an 18 database upgraded with the same
  rows, a second run doing nothing, the old database still starting, and
  nothing done for a database still pinned to 18. CI now tests against
  PostgreSQL 19.
