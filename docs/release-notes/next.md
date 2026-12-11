# Backups of a database built without migrations

- A backup no longer fails on a database without Alembic's version table
  (the demo's): reading that table failed, and on PostgreSQL that aborted
  the transaction the backup was then recorded in. It also blocked the
  demo's database move on a one-click upgrade.
