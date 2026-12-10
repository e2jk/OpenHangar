# First-run setup stays closed on an empty database next to existing data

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

**Maintenance**

- A PostgreSQL upgrade image (`ghcr.io/e2jk/openhangar-pg-upgrade`), built
  and rehearsed in CI: it upgrades OpenHangar's database from PostgreSQL 18
  to 19 in place, keeping the old one for rollback. Not used yet: the
  compose files switch to it together with PostgreSQL 19 (#845).
  It does nothing unless the database itself runs PostgreSQL 19, so an
  install still pinned to 18 in its `.env` is left as it is.
