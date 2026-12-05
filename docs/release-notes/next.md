# Record integrity, logbook PDF archive, multi-page logbook photos

- Logbook archive: the photos of your paper logbooks' pages can now be
  downloaded as one PDF per logbook (your pilot logbook, and each
  aircraft's airframe logbook), in the order the pages were photographed.
  Open it from the logbook photos page.
- Data checks: a new **Record integrity** summary per aircraft, to show at
  a handoff or a sale: flights logged and their dates, flights with no
  counter reading, and every counter gap with the hours it represents —
  dismissed gaps stay listed, marked as acknowledged.

**Maintenance**

- Logbook reader: a non-numeric or out-of-range OPENHANGAR_READER_THREADS
  or OPENHANGAR_READER_PORT no longer stops the container from starting; it
  logs a warning and uses the default (or the nearest valid value).
