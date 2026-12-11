# Editing flights whose counters and times disagree; demo slots on demand

- Editing a flight: after a refused save, the form now shows exactly what
  was typed (an emptied field used to come back with its saved value). And
  counters that disagree with the clock times no longer block saving: the
  form explains which values disagree and saves after you confirm "Save
  anyway" (#866).
- Demo instances start with five visitor slots and add more when all are
  busy, up to a configurable limit. The regular wipe resets the pool (#649).
- Managed installations now connect the app to PostgreSQL with a limited
  login. Existing managed instances switch on their next one-click upgrade,
  after a backup, using the same web credentials. The PostgreSQL upgrade
  image recognizes the renamed bootstrap administrator (#857).
- For self-hosters using the supplied Traefik setup, connections opened during
  a restart can be reused after OpenHangar returns without HTTP 421 errors
  (#864).
