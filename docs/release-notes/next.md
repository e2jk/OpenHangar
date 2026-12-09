# Documents read their own type and dates; logs kept across upgrades

- Aircraft logbook: the flight a data check links to is highlighted in a
  theme-aware amber with a bar on its left, readable in dark mode too (its
  text disappeared on the light yellow).
- Uploading an insurance certificate or an ARC as a PDF fills in its type
  and validity dates from the document's own text ("Insurance
  certificate", "Period From … To …", "du … au …", an ARC's expiry date),
  when they're left empty; the message after the upload says what was
  read. The certificate upload on the aircraft page no longer requires the
  expiry date: left empty, it is read from the PDF.
- Logs that survive upgrades: when a logs folder is mounted at `/data/logs`
  (the sample compose files now do), the app's warnings and errors go to
  `openhangar.log` there, next to the access log, and both are rotated (the
  access log used to grow without end). `docker logs` loses everything when
  the container is recreated, which an upgrade does. On an existing
  install, add the mount (`./openhangar/data/logs:/data/logs`) and create
  the folder owned by uid 1000. A mounted folder the app can't write to is
  now reported at startup instead of stopping the container.
- New installs start without a manual `chown`: the sample compose files'
  one-shot setup service hands the data folders (uploads, backups, logs)
  to the app's user when Docker created them as root, with no other right
  than changing owners. A folder that still isn't writable stops the start
  with a message naming it and the exact command to fix it (logs: the app
  starts anyway).
- Self-hosting guide: the install steps create the folders the sample
  compose file mounts (`openhangar/data/…`), logs included.
