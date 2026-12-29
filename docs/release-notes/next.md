# OpenHangar in Swedish

- OpenHangar is now also available in **Swedish**: pick *Svenska* in the
  language menu. It hasn't been reviewed by a Swedish speaker yet; corrections
  are welcome on [Weblate](https://hosted.weblate.org/engage/openhangar/).
- French and Dutch now use the same word for the same thing throughout. Among
  the corrections: organisations were sometimes called renters, and in Dutch
  the pilot logbook was in places called an aircraft logbook.
- "Last 12 months" on the expenses, co-owner billing and renter account pages
  now covers 12 full months; it left out the first five days.

**Maintenance**

- Adding a language is now a documented path with its own tools: a glossary of
  the key terms in every language, a script that starts a translation, and tests
  that list what a language still lacks before users can select it. A
  translation in progress no longer blocks other changes.
- Translations that lose or alter a placeholder now fail the checks.
- A vulnerability found in a dependency that is already in use no longer
  blocks every other change until a fix is out: the dependency checks now
  fail only on a vulnerability a change brings in, and list the known ones
  as warnings (they stay open in the Security tab). Today's Pillow advisory,
  which has no fixed release yet, had stopped all dependency updates.
