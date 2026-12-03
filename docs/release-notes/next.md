# Keep signed-in pages out of browser history storage

- Back navigation fetches pages again so signed-in HTML stays out of browser
  session storage.

**Maintenance**

- Authenticated security scans avoid proxy port collisions and rate-limit
  interference. The amd64 publishing job retries a failed registry login once.
