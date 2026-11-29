# Improve GPS track playback and hangar performance

- Passport edition labels link to the full series. The demo features a
  curated Belgian passport and shared progress in the Lande-Gutscheinheft.
- Aircraft and pilot track animations and GIFs follow the current flight
  at a regional zoom, pause before switching regions, and finish with a view
  of the full flight history. The camera keeps its centre when nearby flights
  fit with a modest zoom adjustment and gives short local flights more
  surrounding context. Web playback pauses before drawing each track so
  visible map tiles have time to load. Off-white routes with a dark outline
  stand out against a subdued OpenAIP layer.
- The pilot GPS ZIP button appears when tracks are available.
- The airframe log can show flights oldest first, like the pilot log.
- Returning from a flight in either logbook restores the page, page size,
  filters, and sort order, and scrolls to the flight when it is still on that page.

## Maintenance

- Where next? loads the selected passports' visit evidence together.
- Public passport pages query arrivals for the edition’s airfields and dates.
- Map image generation cleans up expired tiles and limits the on-disk cache.
- Fleet pages preload components and snags and batch component-hour totals.
- Utilisation reports calculate period totals in the database.
