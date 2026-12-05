# Public-key backups

- Backups can use age public keys so the server can create backups without
  holding the key that restores them. Set a public key in Configuration.
  Legacy AES-GCM backup support is due to end about one month after this
  release (tracked in #764). Keep an image from this release if you need
  to restore older archives after that transition.

**Maintenance**

- Backups stream the database dump into the archive, reducing memory use.
- Stabilized the GPS landing-count data-check test.
