# Logs kept across upgrades

- Logs that survive upgrades: when a logs folder is mounted at `/data/logs`
  (the sample compose files now do), the app's warnings and errors go to
  `openhangar.log` there, next to the access log, and both are rotated (the
  access log used to grow without end). `docker logs` loses everything when
  the container is recreated, which an upgrade does. On an existing
  install, add the mount (`./openhangar/data/logs:/data/logs`) and create
  the folder owned by uid 1000. A mounted folder the app can't write to is
  now reported at startup instead of stopping the container.
- Self-hosting guide: the install steps create the folders the sample
  compose file mounts (`openhangar/data/…`), logs included.
