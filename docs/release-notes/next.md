# First-run setup stays closed on an empty database next to existing data

- When the database has no account but the data folders already hold this
  instance's uploads or backups (most likely a database replaced by an
  empty one, for example after a PostgreSQL upgrade), the first-run setup
  is no longer offered to whoever reaches it first: a page explains what
  probably happened and how to restore a backup.
  `OPENHANGAR_ALLOW_SETUP_WITH_DATA=1` opens the setup deliberately.

**Maintenance**

- A PostgreSQL upgrade image (`ghcr.io/e2jk/openhangar-pg-upgrade`), built
  and rehearsed in CI: it upgrades OpenHangar's database from PostgreSQL 18
  to 19 in place, keeping the old one for rollback. Not used yet: the
  compose files switch to it together with PostgreSQL 19 (#845).
