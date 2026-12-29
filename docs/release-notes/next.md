# OpenHangar in Swedish and German

- OpenHangar is now also available in **Swedish**: pick *Svenska* in the
  language menu. Thanks to Daniel Nylander (@yeager), who asked for
  it and corrected it on
  [Weblate](https://hosted.weblate.org/engage/openhangar/), where more
  corrections are welcome.
- OpenHangar is now also available in **German** (*Deutsch*). No native speaker
  has reviewed it yet: corrections are welcome on
  [Weblate](https://hosted.weblate.org/engage/openhangar/).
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
- Translations that lose or alter a placeholder or an HTML tag now fail the
  checks.
- Corrections made on Weblate now arrive as a pull request, which merges by
  itself when it changes nothing but translations.
