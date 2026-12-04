# Counter photos offered to check, local HTTPS on a Raspberry Pi

- Counter photos on the flight form: the logbook reader now reads aircraft
  hour counters, with a small printed-digit recogniser of its own (about
  half a second a photo, even before its handwriting model is downloaded).
  The form offers the value it reads, with a button to use it, instead of
  filling in the counter field: check it against the photo first.
- Logbook photos: one update can now hold several spreads of the same
  logbook (up to four), read in order, each continuing where the previous
  one ends (counters, dates), and reviewed together. A spread photographed
  twice is only proposed once.
- Raspberry Pi: an optional add-on serves OpenHangar over HTTPS on your own
  network, with no domain name and nothing exposed to the internet, so
  phones can install it as an app and read the logbook offline. Its
  certificate renews itself; each device needs a one-time certificate install.
- Pages that notify people (a snag reported, a booking cancelled, a crew
  invite) no longer wait for the mail server: the e-mails go out in the
  background, over one connection to it instead of one per recipient. The
  airworthiness page's EASA sync also runs in the background now, and its
  new documents appear on the page within a few minutes.
- Logbook durations now round to the nearest tenth of an hour, with ties
  rounded up, in manual entries, spreadsheets, GPS imports and logbook-photo
  reviews. The aircraft minute-precision setting has been removed.
- A weekly data checks digest (on by default; Configuration → Notifications
  turns it off) tells owners and admins on Mondays how many new differences
  the daily data checks found between logged flights and their GPS tracks
  or counters, per aircraft and kind. Differences already reported aren't
  sent again.
- Data checks: a new **Record integrity** summary per aircraft, to show at
  a handoff or a sale: flights logged and their dates, flights with no
  counter reading, and every counter gap with the hours it represents —
  dismissed gaps stay listed, marked as acknowledged.
- Pilots now see the data checks on their own flights at the top of their
  logbook (a different airfield, date or times than the GPS track, landings
  differing from the aircraft log), standalone logbook flights included,
  and can use the GPS value or dismiss each one.
- Data checks now also cover flights from airfields not in the airfield list
  (private strips): a flight's GPS track should start where the aircraft's
  previous flight ended, under the same airfield name.
- A hangar can add its own airfields (Configuration → Airfields: a private
  strip, a microlight field, with its code, name and position). GPS imports
  then name them, and data checks measure flights to them like those to a
  listed airfield.
- GPS imports now count touch-and-goes as landings, and the data checks
  flag a flight whose logged landings differ from those its GPS track
  shows. The GPS import review already shows each segment's landings, and
  the matched flight's logged count when it differs. A touchdown is measured against the airfield's published
  elevation (or, off the airfield list, where the recording also stood on
  the ground) and must roll level along the runway, so a go-around isn't
  counted; tracks imported earlier aren't compared.
- Data checks refresh in the background and show the last completed results
  while a new check runs.
- When reimporting a removed GPS file, you can choose which aircraft or
  pilot logbook to review it in.
- Before confirming a GPS import, you can split a recording at a UTC time
  and link the two halves to separate flights. Each half can be removed and
  restored separately.
- While reviewing a GPS import, you can undo an individual GPS link and
  choose a match again. The flight and any crew edits stay in the logbook.
- GPS import: remarks typed on the review no longer replace the notes of a
  flight already in the log, and a GPS file's recorder is now kept on new
  flights' tracks too.

**Maintenance**

- The demo data, tests and docs now use made-up names and registrations
  throughout.
- The aircraft and logbook GPS imports are now one import with two
  starting points: they share their upload page, review page and the way a
  segment is imported. The aircraft import's unused "other aircraft" mode
  is gone (the logbook import covers other aircraft).
- The fleet reservations test uses current booking dates so it stays valid
  as the calendar advances.
- Logbook reader: a non-numeric or out-of-range OPENHANGAR_READER_THREADS
  or OPENHANGAR_READER_PORT no longer stops the container from starting; it
  logs a warning and uses the default (or the nearest valid value).
