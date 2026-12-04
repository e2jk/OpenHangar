# Counter photos offered to check, local HTTPS on a Raspberry Pi

- With the logbook reader set up, the flight form now offers the value it
  reads on a counter photo, with a button to use it, instead of filling in
  the counter field: check it against the photo first.
- Raspberry Pi: an optional add-on serves OpenHangar over HTTPS on your own
  network, with no domain name and nothing exposed to the internet, so
  phones can install it as an app and read the logbook offline. Its
  certificate renews itself; each device needs a one-time certificate install.
- Pages that notify people (a snag reported, a booking cancelled, a crew
  invite) no longer wait for the mail server: the e-mails go out in the
  background, over one connection to it instead of one per recipient. The
  airworthiness page's EASA sync also runs in the background now, and its
  new documents appear on the page within a few minutes (#680).

- Logbook durations now round to the nearest tenth of an hour, with ties rounded up. This applies to manual entries, spreadsheets, GPS imports, and logbook-photo reviews. The aircraft minute-precision setting has been removed.

- Logbook durations round to the nearest tenth of an hour, with ties rounded up. The aircraft minute-precision setting has been removed.

**Maintenance**

- The companion logbook reader can now read a photo of an aircraft hour
  counter, for the flight form's counter photos (#641), with a small
  printed-digit recogniser of its own (trained on rendered fonts only):
  about half a second a photo, even before the handwriting model is
  downloaded.
