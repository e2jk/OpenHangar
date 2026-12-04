# Record integrity, logbook PDF archive, multi-page logbook photos

- Data checks: a new **Record integrity** summary per aircraft, to show at
  a handoff or a sale: flights logged and their dates, flights with no
  counter reading, and every counter gap with the hours it represents —
  dismissed gaps stay listed, marked as acknowledged.

**Maintenance**

- Logbook reader: a non-numeric or out-of-range OPENHANGAR_READER_THREADS
  or OPENHANGAR_READER_PORT no longer stops the container from starting; it
  logs a warning and uses the default (or the nearest valid value).
- Documentation refreshed: a GPS import walkthrough in the user guide, and
  the logbook reader's and host scripts' settings in the configuration
  reference.
