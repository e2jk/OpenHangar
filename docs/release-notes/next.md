# Record integrity, logbook PDF archive, multi-page logbook photos

- Data checks: a new **Record integrity** summary per aircraft, to show at
  a handoff or a sale: flights logged and their dates, flights with no
  counter reading, and every counter gap with the hours it represents —
  dismissed gaps stay listed, marked as acknowledged.

**Maintenance**

- Logbook reader: a non-numeric or out-of-range OPENHANGAR_READER_THREADS
  or OPENHANGAR_READER_PORT no longer stops the container from starting; it
  logs a warning and uses the default (or the nearest valid value).
- The test suite runs about a quarter faster (3 min 15 s down to under
  2 min 30 s on three workers): after each test only the tables it wrote to
  are emptied, and a few slow tests seed, parse or build less.
