# Consistent logbook naming and clearer airfield wording

- The logbook archive page now calls an aircraft's logbook "Aircraft
  logbook", like the other logbook pages. The airfields settings page in
  French and Dutch spells out microlight fields instead of using "ULM".

**Maintenance**

- The local code-scanning check now also catches a module imported both
  ways (`import x` and `from x import y`) inside functions, as CodeQL does,
  and the few tests that did so were fixed.
