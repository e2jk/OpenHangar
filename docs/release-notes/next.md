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

## Maintenance and testing

- Browser tests wait for the flight page to load before checking logbook return navigation.
- Pilot statistics group flights in the database before calculating distances.
