# OpenHangar in Swedish, German and Spanish

- OpenHangar is now also available in **Swedish**: pick *Svenska* in the
  language menu. Thanks to Daniel Nylander (@yeager), who asked for
  it and corrected it on
  [Weblate](https://hosted.weblate.org/engage/openhangar/), where more
  corrections are welcome.
- OpenHangar is now also available in **German** (*Deutsch*) and **Spanish**
  (*Español*). No native speaker has reviewed them yet: corrections are welcome on
  [Weblate](https://hosted.weblate.org/engage/openhangar/).
- French and Dutch now use the same word for the same thing throughout. Among
  the corrections: organisations were sometimes called renters, and in Dutch
  the pilot logbook was in places called an aircraft logbook.
- "Last 12 months" on the expenses, co-owner billing and renter account pages
  now covers 12 full months; it left out the first five days. The shorter and
  longer periods there are now counted in calendar months too.
- The hint on the settings page about turning on email is now one sentence in
  every language, instead of being put together from pieces.

**Maintenance**

- Adding a language is now a documented path with its own tools: a glossary of
  the key terms in every language, a script that starts a translation, and tests
  that list what a language still lacks before users can select it. A
  translation in progress no longer blocks other changes.
- Translations that lose or alter a placeholder or an HTML tag now fail the
  checks.
- Corrections made on Weblate now arrive as a pull request, which merges by
  itself when it changes nothing but translations.
- The README shows how many people have contributed.
- Fixed a test failure that came and went: the request limit stayed on in tests.
- Updated dependencies: pypdf (which reads and writes PDF files), PyYAML,
  urllib3, filelock, platformdirs and the CodeQL action.
