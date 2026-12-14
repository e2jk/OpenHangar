# Log several flights at once

- **Log several flights at once:** a compact, spreadsheet-like grid (on a
  large screen) to type in a run of flights, one per line, with the columns
  of the airframe and pilot logbooks. The date, registration, pilot, next departure
  and counters carry down from one line to the next. With a start counter,
  both times give the end counter, and both counters give the end time
  (values worked out are in italics; typed ones are never changed). Times
  that disagree with the counters turn red, and missing values only warn.
  Airfields are suggested as you type, dates have a calendar, fuel left can
  be a fraction like 3/8, and each flight can have a one-line note. Find it
  on "Log a flight" and next to "Update from photos" (#885).
- **Logbook photos in the grid:** what was read from logbook photos can
  also be shown in that grid, one line per paper line with the photo of
  the line underneath, to check and correct it in a layout close to the
  paper logbook. Recorded flights are locked; only the values they lack
  can be added. The review page stays as it is: **Show as a grid** and
  **Show as the review page** switch between the two.
- **Place the page corners by hand:** when the logbook reader can't find
  the page in a photo, drag four handles onto the corners of each page
  (eight on a photo of a whole spread) instead of retaking it. A magnifier
  helps place them, a preview shows the page straightened, and the photos
  are read again from them. It needs the logbook reader image of this
  release; an older one says it ignored the corners (#888).
- **Original logbook photos are no longer kept for ever:** once the page
  in a photo has been straightened and its flights saved, the photo as
  taken is kept for 6 months (`OPENHANGAR_LOGBOOK_PHOTO_KEEP_MONTHS`, 0
  keeps it for ever), then goes to the trash and is deleted a month later.
  The straightened page stays in the logbook archive (#890).
- The airfield suggestions no longer open under a field you have already
  left when the answer comes in late.
- **The demo's reset countdown follows its cron schedule:** the demo works
  out its next reset from the crontab entry that resets it, whatever the
  schedule, and the reset script no longer rewrites `.env` every time
  (#893).

**Maintenance**

- A test that sometimes failed at random ("bad parameter or other API
  misuse" from SQLite) is fixed: while testing, the data checks the
  Configuration page starts now run in the request rather than in a
  background thread that shared the tests' database connection.
- Unused code flagged by code scanning removed from the several-flights
  grid.
- The browser test of the logbook-photo grid now checks that each line's
  photo strip really loads (it had been saved in the wrong folder).
- The page-corners editor sends you back to itself by an address built
  on the server, not the one the request came with (code scanning).
- Unused variables flagged by code scanning removed from a logbook-photo
  test.
