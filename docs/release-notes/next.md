# Hours without meter readings, next maintenance action, faster pages

- Current aircraft engine and flight hours use the latest meter reading and
  include time logged after it without a reading. Aircraft settings also let
  owners carry lifetime hours forward after a meter replacement.
- The airworthiness tracker labels expiry, next review and compliance dates and shows them together when recorded.
- Each aircraft’s maintenance page highlights the next scheduled action, with overdue work first.
- A new weekly airworthiness digest email (on by default; Configuration →
  Notifications turns it off) gives owners and maintenance people every Monday one summary of
  pending or deferred items, ARCs expiring soon and open questions left unanswered.
- Pages open faster, most of all on phones: the map library (Leaflet) is now
  loaded only on pages that show a map, and the navigation script no longer
  holds up the page while it loads.
- With the logbook reader set up, a photo of the flight or engine counter on
  the flight form offers the value it reads, to check against the counter.
- The tracks animation of an aircraft or a pilot downloads much faster after
  a new flight: the GIF already drawn is extended with the new frames instead
  of being drawn again (about 0.5 s instead of 4 s for 88 flights). Each
  frame now shows the flight's number without the total.
- Raspberry Pi: an optional add-on serves OpenHangar over HTTPS on your own
  network, with no domain name and nothing exposed to the internet, so
  phones can install it as an app and read the logbook offline. Its
  certificate renews itself; each device needs a one-time certificate install.

**Maintenance**

- Dependency updates: librt 0.17.0, ossf/scorecard-action 2.6.0, ruff 0.17.6.
- The companion logbook reader can now read a photo of an aircraft hour
  counter, for the flight form's counter photos (#641), with a small
  printed-digit recogniser of its own (trained on rendered fonts only):
  about half a second a photo, even before the handwriting model is
  downloaded.
