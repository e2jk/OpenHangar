# Record integrity, logbook PDF archive, GPS stop suggestions

- Logbook photos: one update can now hold several spreads of the same
  logbook (up to four), read in order, each continuing where the previous
  one ends (counters, dates), and reviewed together. A spread photographed
  twice is only proposed once.
- Data checks: a new **Record integrity** summary per aircraft, to show at
  a handoff or a sale: flights logged and their dates, flights with no
  counter reading, and every counter gap with the hours it represents —
  dismissed gaps stay listed, marked as acknowledged.
- Logbook archive: the photos of your paper logbooks' pages can now be
  downloaded as one PDF per logbook (your pilot logbook, and each
  aircraft's airframe logbook), in the order the pages were photographed.
  Open it from the logbook photos page.
- Airfield passports suggest stops found in your GPS tracks: when a flight
  landed at a passport airfield between two legs (a full-stop landing on a
  flight logged as one entry), the airfield's page shows it with how long
  the aircraft stood there, its slowest speed and its distance. Confirm it
  to record the visit; touch-and-goes and recording gaps in flight are never
  suggested, and nothing counts until you confirm.
- The GPS import review shows the landings each segment's track counts
  (touch-and-goes included), and the matched flight's logged landings when
  they differ.
- Touch-and-goes counted from GPS tracks must now roll level along the
  runway, so a go-around or a low pass isn't counted as a landing.
- The fleet's **All flights** log now shows 20 flights a page (10, 20, 50,
  100 or All, like an aircraft's logbook), with the entry count and hours
  total still covering every flight: on a long history it loads several
  times faster.
- Pages with many links to an aircraft (flight logs, GPS tracks) build
  them faster: each aircraft is looked up once per page, not per link.

**Maintenance**

- The demo data, tests and docs now use made-up names and registrations
  throughout.
- Logbook reader: a non-numeric or out-of-range OPENHANGAR_READER_THREADS
  or OPENHANGAR_READER_PORT no longer stops the container from starting; it
  logs a warning and uses the default (or the nearest valid value).
- Documentation refreshed: a GPS import walkthrough in the user guide, and
  the logbook reader's and host scripts' settings in the configuration
  reference.
- Removed a few pieces of code nothing used any more (an unused photo
  folder helper, a demo activity check, a cover-photo property and a
  template macro) and their tests.
- The test suite runs about a quarter faster: after each test only the
  tables it wrote to are emptied, and a few slow tests seed, parse or build
  less.
