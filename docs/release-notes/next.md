# Logbook days in time order; data checks say when they're done

- Logbooks: a compact view that fits the screen, the default below 1200 px
  wide: a one-line-per-flight table (cards on a phone), with the full
  table above that width. The "Compact view" switch still remembers your
  choice, for both logbooks and across pages.
- Editing a flight whose new times or route match another entry now says
  that this flight would overlap another one, that saving keeps it as the
  same flight, links to the other flight, and offers "Save anyway" (it
  used to read "Possible duplicate" and "Create anyway").
- Logbooks: within a day, flights are sorted by the time shown (block off,
  or the takeoff when there is none, as in most airframe logbooks), then
  by flight counter where times are missing or equal. Flights with only
  takeoff and landing times used to follow the order they were entered.
- Data checks: while a check runs in the background, the page now finds
  out when it is done. Within about a second it reloads itself; later, the
  banner says the checks are done, with a link to show the new results.
- Data checks: the text at the top of the page is one sentence now, with
  how the checks work in a collapsed list.
- Data checks: opening the Configuration page starts a check in the
  background when flights changed since the last one, so the Data checks
  page is usually up to date by the time it is opened.
- After an upgrade, a tab opened before it loads its next page in full
  instead of swapping only the page body, so the new styles and scripts
  apply without a forced reload.
- The app's version is no longer visible to visitors: stylesheet and script
  links, the offline cache and the page now carry a short code that changes
  with each upgrade instead of the version number (a hash of the version
  and a random value of this instance). The admin Configuration page still
  shows the version.

- On desktop Chrome and Edge, the installed app can open GPS logs, PDFs,
  logbook spreadsheets, and logbook photos in their existing upload forms.

**Maintenance**

- The app image moves to Alpine 3.25 and PostgreSQL 19 client tools
  (`pg_dump`, `psql`), which also back up and restore today's PostgreSQL 18
  databases: the first step towards a transparent PostgreSQL 19 upgrade
  (#845). `age` goes from 1.3.2 to 1.4.0.
- The app factory imports `logging` and `sys` once, at the top of the file,
  instead of again inside functions (CodeQL "module is imported more than
  once" notes).
