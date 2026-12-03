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
  the flight form fills in the counter value, to check like a typed one.

**Maintenance**

- Dependency updates: librt 0.17.0, ossf/scorecard-action 2.6.0.
