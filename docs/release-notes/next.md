# Record integrity, logbook PDF archive, multi-page logbook photos

- Data checks: a new **Record integrity** summary per aircraft, to show at
  a handoff or a sale: flights logged and their dates, flights with no
  counter reading, and every counter gap with the hours it represents —
  dismissed gaps stay listed, marked as acknowledged.
- Airfield passports suggest stops found in your GPS tracks: when a flight
  landed at a passport airfield between two legs (a full-stop landing on a
  flight logged as one entry), the airfield's page shows it with how long
  the aircraft stood there, its slowest speed and its distance. Confirm it
  to record the visit; touch-and-goes and recording gaps in flight are never
  suggested, and nothing counts until you confirm.

**Maintenance**

- Logbook reader: a non-numeric or out-of-range OPENHANGAR_READER_THREADS
  or OPENHANGAR_READER_PORT no longer stops the container from starting; it
  logs a warning and uses the default (or the nearest valid value).
