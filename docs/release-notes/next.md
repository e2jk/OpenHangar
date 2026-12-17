# Clearer flight-grid headers, and calmer dependency updates

- **Flight grid headers in French and Dutch:** the counter columns' "Time"
  header is now *Temps* / *Tijd* rather than the word for a duration, and
  the group of clock times is *Heure* in French rather than *Heures*
  (hours).

**Maintenance**

- Dependency updates for cryptography, setuptools and WeasyPrint, which
  bump their major version on almost every release, and for certifi and
  pytz, whose major version is the year, now merge on their own once CI
  passes, like other routine updates. Other major updates are still
  reviewed by hand.
- A new test flags two different short labels given the same translation
  (the clash Weblate reports as a "reused translation"), before it is
  pushed.
