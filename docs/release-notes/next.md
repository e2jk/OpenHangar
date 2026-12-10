# Logbook days in time order; data checks say when they're done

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

**Maintenance**

- The app factory imports `logging` and `sys` once, at the top of the file,
  instead of again inside functions (CodeQL "module is imported more than
  once" notes).
