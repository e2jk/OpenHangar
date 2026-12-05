# Public-key backups

- Backups can use age public keys so the server can create backups without
  holding the key that restores them. Create a key in Configuration or paste
  a public key generated elsewhere.
  Legacy AES-GCM backup support is due to end about one month after this
  release (tracked in #764). Keep an image from this release if you need
  to restore older archives after that transition.

**Maintenance**

- Backups stream the database dump into the archive, reducing memory use.
- Stabilized the GPS landing-count data-check test.
- Faster pages with track maps (dashboard, aircraft page, track maps): each
  GPS track now stores the box its map line covers, so the map's camera
  no longer walks every track's points on each visit. The aircraft page
  also reuses the data checks' saved counter gaps and reads only its
  latest refuels, every page's navigation makes fewer database queries,
  and the notification settings page reads all its settings at once.
