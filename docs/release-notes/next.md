# Faster fleet flight log, Record integrity print page

- The fleet's **All flights** log now shows 20 flights a page (10, 20, 50,
  100 or All, like an aircraft's logbook), with the entry count and hours
  total still covering every flight: on a long history it loads several
  times faster.
- Pages with many links to an aircraft (flight logs, GPS tracks) build
  them faster: each aircraft is looked up once per page, not per link.
