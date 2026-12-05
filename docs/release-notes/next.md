# Public-key backups, faster pages, Record integrity print page

- Backups can use age public keys so the server can create backups without
  holding the key that restores them. Create a key in Configuration or paste
  a public key generated elsewhere.
  Legacy AES-GCM backup support is due to end about one month after this
  release (tracked in #764). Keep an image from this release if you need
  to restore older archives after that transition.
- Manual backups run in the background and show their status on the settings page.
- Restore encrypts its safety snapshot of existing uploads when age
  recipients are configured.
- The fleet's **All flights** log now shows 20 flights a page (10, 20, 50,
  100 or All, like an aircraft's logbook), with the entry count and hours
  total still covering every flight: on a long history it loads several
  times faster.
- Data checks: each aircraft's **Record integrity** summary now has a
  **Print** page (or save as PDF) with the hangar's name, the date and what
  the figures mean. A counter gap not looked at yet is now marked **To
  review** (French and Dutch showed a verb, "open", there).
- Airfield passports: a GPS stop suggestion can now be dismissed with
  **Not a stop**; it then no longer shows in any of your passports.
- AD and SB items can be linked to an installed component. The item keeps
  the recorded serial number if that component is later replaced or removed.
- GPS track maps: the flight animation can be saved as a video with
  **Export WebM video** (up to 1280 × 720, in browsers that can record
  WebM, such as Chrome, Edge and Firefox).

**Maintenance**

- Backups stream the database dump into the archive, reducing memory use.
- Stabilized the GPS landing-count data-check test.
- User guide: the Configuration section now says which pages
  administrators and owners see, and which only administrators see.
- Faster pages with track maps (dashboard, aircraft page, track maps): each
  GPS track now stores the box its map line covers, so the map's camera
  no longer walks every track's points on each visit. The aircraft page
  also reuses the data checks' saved counter gaps and reads only its
  latest refuels, every page's navigation makes fewer database queries,
  and the notification settings page reads all its settings at once.
- Pages with many links to an aircraft (flight logs, GPS tracks) build
  them faster: each aircraft is looked up once per page, not per link.
- Removed an unused pilot logbook form parser (left over from before the
  logbook merge) and pointed its fuzz test at the parser in use.
