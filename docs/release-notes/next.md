# Photograph paper logbooks to update OpenHangar

- First step towards updating logbooks from photos: on the pilot logbook and
  an aircraft's airframe logbook, "Update from photos" stores photos of the
  latest pages (one photo of the open logbook, or the left and right pages
  separately), for both logbooks at once if you like. They wait as a pending
  update you can open later on any device (linked from both logbooks while
  any are waiting). The user guide has a new section, "Updating logbooks
  from photos".
- Optional reading of those photos: with the new companion container
  `openhangar-reader` running on your own server (no API key, no photo leaves
  it) and `OPENHANGAR_LOGBOOK_READER_URL` set, the photos
  are read in the background (only an `http://` or `https://` address is
  used; anything else is ignored, with a warning in the log). Photos taken
  at an angle, on a dark table with part of the page in shade, or on a
  light floor are read too; one the reader can't be sure of (a stripe of
  sunlight across the page, say) asks for a new photo rather than guessing.
  See "Logbook photo reading" in the self-hosting guide.
- Reviewing what was read, starting from where your logbooks in OpenHangar
  stop (the aircraft's last flight with counters, your last flight), laid
  out like the paper page: each value under
  the photo of its own cell, hard-to-read ones highlighted. New flights are
  added (counters continuing from the row above); flights already recorded
  are completed with values they lack, and a value the photo reads
  differently is shown but never overwrites a recorded one. Each row can be
  left out, and nothing is saved until you confirm. Flights saved this way
  link back to the photos they came from.
- The pilot logbook (EASA "Pilots Log Book") is read too, and both
  logbooks of an update are read together so each corrects the other: a
  flight in both is linked, its date and airfields settled on both photos,
  and saved as one flight (the counters from the airframe logbook, your
  block and function times from yours, with you as its pilot). Flights in
  only one book stay on their own: another pilot's only in the airframe
  logbook, one on another aircraft only in yours (saved like an imported
  logbook entry). Your logbook can also complete recorded flights with your
  times. Page photos may be taken separately, left and right.

- A printable **hangar sheet** per aircraft (Maintenance → Hangar sheet):
  one page with its open snags (grounding ones first) and the maintenance
  overdue or due soon, with boxes to tick and lines for notes — to print
  and take to the aircraft.
- **Share** buttons, on phones and other devices that can share: a flight
  (its route, date and time, with its track image), an aircraft, and the
  animated flight tracks (yours, or an aircraft's) through the device's
  share sheet — messaging, mail, AirDrop.

**Maintenance**

- Browser tests keep a trace and a screenshot of every failing test's own
  browser, to diagnose intermittent failures; CI keeps them for both of its
  browser-test jobs.
- The logbook reader's column and row placement became sturdier (for the
  airframe logbook too).
- The logbook reader image (`ghcr.io/e2jk/openhangar-reader`, amd64 and
  arm64) is tested and published by its own CI workflow. Its numpy and
  protobuf dependencies (permissive licenses) are accepted one by one in the
  license check, with the reasoning in THIRD_PARTY_LICENSES.md.
- A reservations test that began failing once its fixed date was in the past
  now uses tomorrow's date.
- Dependency updates: cachecontrol 0.15.0, filelock 4.2.11, SQLAlchemy 2.1.9.
