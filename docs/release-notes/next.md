# Photograph paper logbooks to update OpenHangar

- First step towards updating logbooks from photos: on the pilot logbook and
  an aircraft's airframe logbook, "Update from photos" stores photos of the
  latest pages (one photo of the open logbook, or the left and right pages
  separately), for both logbooks at once if you like. They wait as a pending
  update you can open later on any device.
- Optional reading of those photos: with the new companion container
  `openhangar-reader` running on your own server (no API key, no photo leaves
  it) and `OPENHANGAR_LOGBOOK_READER_URL` set, photos of an airframe logbook
  are read in the background. Rows already in OpenHangar are recognised; the
  new flights are listed with their date, pilot, airfields, times, counters
  and landings, with hard-to-read values marked. Adding them to the logbook
  from a review screen, and reading the pilot logbook, come next. See
  "Logbook photo reading" in the self-hosting guide.

**Maintenance**

- The logbook reader image (`ghcr.io/e2jk/openhangar-reader`, amd64 and
  arm64) is tested and published by its own CI workflow. Its numpy and
  protobuf dependencies (permissive licenses) are accepted one by one in the
  license check, with the reasoning in THIRD_PARTY_LICENSES.md.
- A reservations test that began failing once its fixed date was in the past
  now uses tomorrow's date.
