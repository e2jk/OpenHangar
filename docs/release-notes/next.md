# Record integrity, logbook PDF archive, multi-page logbook photos

- Data checks: a new **Record integrity** summary per aircraft, to show at
  a handoff or a sale: flights logged and their dates, flights with no
  counter reading, and every counter gap with the hours it represents —
  dismissed gaps stay listed, marked as acknowledged.

**Maintenance**

- Logbook reader: a non-numeric or out-of-range OPENHANGAR_READER_THREADS
  or OPENHANGAR_READER_PORT no longer stops the container from starting; it
  logs a warning and uses the default (or the nearest valid value).
- Removed a few pieces of code nothing used any more (an unused photo
  folder helper, a demo activity check, a cover-photo property and a
  template macro) and their tests.
