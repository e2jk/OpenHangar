# One photo per logbook page in the archive, consistent logbook naming

- The logbook archive page now calls an aircraft's logbook "Aircraft
  logbook", like the other logbook pages. The airfields settings page in
  French and Dutch spells out microlight fields instead of using "ULM".
- Logbook archive: a page photographed again as it filled up now appears
  once in the logbook's PDF, from its latest photo, in the place of the
  first one (recognised by the same first flight and at least as many
  rows). The archive page says how many earlier photos were left out;
  nothing is deleted. The pages of an update with several spreads now come
  in their spread order.
- Logbook archive: with the logbook reader, the PDF now shows each page as
  the reader straightened it (cropped to the logbook, perspective
  corrected, upright) instead of the photo as taken. Photos read from now
  on get it, with the new reader image; photos read before keep their
  original photo.
- Logbook archive: those pages now look like flat scans. A page that
  bulges near the spine is flattened along its printed lines, the desk
  around it is cropped away, and a finger holding the page open at its
  edge is painted over with the paper around it. Each page of a two-page
  photo is cleaned on its own. What the reader reads is unchanged.

- Set the hangar time zone in Configuration. Booking times and daily
  expiry, overdue and currency checks follow the hangar’s local date.
  Existing bookings keep their stored times.

- The pilot logbook can calculate paper-page totals. Choose the page size
  or the first and last entries to see what to bring forward and carry forward.

- Record integrity now shows overlapping flights and discrepancies between the
  flight counter and recorded airborne time, with guidance for reviewing each.

**Maintenance**

- The local code-scanning check now also catches a module imported both
  ways (`import x` and `from x import y`) inside functions, as CodeQL does,
  and the few tests that did so were fixed.
