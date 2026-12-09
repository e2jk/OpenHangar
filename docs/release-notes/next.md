# Data checks run again; app errors reach the logs

- Data checks: the checks running in the background (since they stopped
  slowing the page down) never completed on PostgreSQL, so the page kept
  saying the checks were running and showed old results. They now run
  and their results refresh: open the Data checks page once to start one.
- Warnings and errors logged by the app now appear in the container log
  (`docker logs`). They were silently dropped, which is how the failing
  data checks went unnoticed.

**Maintenance**

- A database advisory-lock id outside PostgreSQL's 64-bit range is now
  refused on every database, so the tests (run on SQLite) catch it; a
  test runs a tenant's data checks on PostgreSQL.
