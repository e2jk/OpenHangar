# A landing logged before its takeoff is flagged on that flight

- Data checks: a flight whose landing is logged before its takeoff (a
  typo, such as 10:57–10:47) is no longer read as a 23-hour flight past
  midnight that "overlaps" the next day's flight. A landing before the
  takeoff counts as past midnight only when that makes a flight of at most
  12 hours; otherwise the flight gets its own "Landing before takeoff"
  finding, and is left out of the overlap check until it is corrected.
  Real flights past midnight are still checked as before.
