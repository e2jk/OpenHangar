# Improve logbooks, aircraft costs, and sharing

- The airframe log can show flights oldest first, like the pilot log.
- Both logbooks restore the page, page size, filters, and sort order when
  returning from a flight. They scroll to the flight if it is still on that page.
- Overlap warnings in Data Checks link to both flights.
- Flight expenses stay out of the aircraft’s wet rate after deleting the flight.
- Expense totals and the aircraft cost dashboard report each currency separately.
  Automatic booking rates use costs recorded in EUR.
- Aircraft share links can expire on a chosen date. Save new links when you
  create them. Links already shared keep working.
- People joining through a link-only invitation verify their email before
  OpenHangar creates the account.
- Filter Data Checks by issue type and dismiss only the selected type in bulk.
- Data Checks flags flights that may have been logged in local time. Review the
  flight before changing its date or times.
- Data Checks flags landing-count discrepancies between the pilot and airframe logs.

## Maintenance and testing

- Update pyotp to 2.12.0. Its tighter type information needed small import
  changes in the two-factor sign-in code, and it now refuses secrets shorter
  than 112 bits: the development seed's admin uses a new 160-bit TOTP key
  (`JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP`), so re-add it to your authenticator
  and re-seed development databases. Real accounts already use 160-bit keys.
- The backlog moved from `docs/backlog.md` to GitHub issues, labelled by kind
  and feature area.
- Shipping several batches at once no longer loses one of their pull requests.
- Browser tests wait for the flight page to load before checking logbook return navigation.
- Passport browser tests wait for each page to finish loading before using it,
  which removes two intermittent failures.
- Navigation uses fewer database queries to check for passport access and renter ledgers.
- Pilot statistics group flights in the database before calculating distances.
- The aircraft cost dashboard adds up expenses, flight hours and oil in the
  database instead of loading every expense; results are unchanged.
- Every browser-test action now waits for the page to finish updating first,
  the cause of most intermittent browser-test failures.
- Pull requests from this repository that fall behind main are now rebased
  automatically, not only dependency updates.
- A dependency update that someone added a fix to is rebased without losing
  that fix.
- Pull requests shipped to be released later no longer have "[later]" in
  their title, so it no longer shows in the release notes.
