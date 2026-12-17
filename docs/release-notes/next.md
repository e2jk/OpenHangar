# Routine dependency updates merge on their own

**Maintenance**

- Dependency updates for cryptography, setuptools and WeasyPrint, which
  bump their major version on almost every release, and for certifi and
  pytz, whose major version is the year, now merge on their own once CI
  passes, like other routine updates. Other major updates are still
  reviewed by hand.
