# Developer Guide — Internationalisation (i18n) & Weblate

OpenHangar uses [Flask-Babel](https://python-babel.github.io/flask-babel/) for
internationalisation. [Weblate](https://weblate.org) is the recommended tool for
managing translations collaboratively without requiring translators to touch Git
directly.

---

## How it works

```
Source code  →  pybabel extract  →  messages.pot  →  Weblate
                                                         ↓
git ← pybabel update ← messages.po (per language) ← translator
                ↓
         pybabel compile (Docker build / CI)
                ↓
           messages.mo  (runtime, not committed)
```

Only `.po` files are committed to the repository. `.pot` and `.mo` are generated
automatically (gitignored).

---

## Setting up a Weblate component

1. **Host**: use [hosted.weblate.org](https://hosted.weblate.org/engage/openhangar/) (free for
   open-source) or a self-hosted instance.
2. **Create project** → **Add component** with these settings:

   | Field | Value |
   |---|---|
   | File format | `GNU Gettext PO file` |
   | Source file mask | `app/translations/*/LC_MESSAGES/messages.po` |
   | Monolingual base language | *(leave empty — bilingual PO)* |
   | Template file | *(leave empty)* |
   | Source language | English |
   | Version control | GitHub (via Weblate GitHub app) |
   | Repository | your GitHub URL |
   | Branch | `main` |
   | File format parameters | No line wrapping (same as `scripts/update_i18n.sh`; wrapped files conflict) |
   | Push on commit | on |
   | Create merge requests (*Version control* tab) | on; otherwise Weblate pushes to `main` itself, which GitHub refuses, and locks the component |
   | Merge pull requests automatically (same tab) | off: `weblate-auto-merge.yml` does it, after its checks |

   For the GitHub app: in the Weblate *workspace* holding the project,
   **Operations → Code-hosting connections → Connect GitHub account**, and give
   it access to this repository only. An existing component is switched over
   with **Migrate to GitHub App** on the same page.

## How Weblate's edits reach `main`

Weblate collects edits for up to 24 hours, then opens a pull request (or adds
to the open one) from a `weblate-…` branch. It merges by itself, and goes out
with the next daily release, when it changes nothing but translations:

| Checked | Where |
|---|---|
| Opened by Weblate's app, from a branch of this repository | `.github/workflows/weblate-auto-merge.yml` |
| Only catalogs that already exist changed, with the same English strings | `scripts/check_weblate_pr.py`, run from `main` |
| Placeholders and HTML tags match the source, nothing missing | `scripts/check_translations.py`, in the required CI |

Otherwise a comment on the pull request says why, and it waits for a
maintainer. Nobody reads the wording before it merges: these checks catch
broken or unsafe translations, not poor ones.

**Before running `scripts/update_i18n.sh`** on a branch, let Weblate's open pull
request merge first and start from the latest `main`: both sides changing the
same catalog can conflict, and Weblate then locks the component. To solve that,
bring the missing translations into `main`, check that none is left out, and
use **Operations → Repository maintenance → Discard local changes** on Weblate.

---

## Adding a new language

A language goes through two states:

- **In progress**: its catalog exists in `app/translations/`, but its code isn't
  in `SUPPORTED_LOCALES` (`app/init.py`). Users can't select it, and missing
  strings block neither CI nor a push; `scripts/check_translations.py` only
  reports how far it is. A broken placeholder or HTML tag does fail, in any state.
- **Offered**: its code is in `SUPPORTED_LOCALES`. Users can select it, and
  from then on every string must be translated, in every change.

`SUPPORTED_LOCALES` is the only switch. The steps, for any language:

1. **Create the catalog**: `.venv/bin/python scripts/add_language.py <code>`.
   It refuses what the app can't handle (an unknown code, a language written
   right to left, which the layout doesn't support yet).
2. **Agree on the key terms first**: give every term in
   [`translation-glossary.toml`](translation-glossary.toml) a word in the new
   language (see [The glossary](#the-glossary)). Do this before translating
   anything: the words decided here are in most of the strings.
3. **Commit** the catalog and the glossary. Weblate finds the new catalog on its
   next sync, and people can translate there from then on.
4. **Translate**, on Weblate or locally, then check:
   ```bash
   .venv/bin/python scripts/check_translations.py      # progress, placeholders
   .venv/bin/python scripts/check_glossary.py <code>   # strays from the glossary
   ```
5. **Offer it**: add the code to `SUPPORTED_LOCALES` and the menu entry printed
   by `add_language.py` to `LOCALE_META`, then run
   `tests/test_language_support.py`. It fails for everything still missing:
   the locale data kept in the Docker image, the glossary, the languages named
   in the README and the user guide, the strings of the localised browsing test.
   Add the language to `tests/test_locale_formatting.py` too, to the
   presentation video's narration ([`video/README.md`](video/README.md)), and to
   `docs/release-notes/next.md`.

   Two short English labels that share one translation fail
   `tests/test_i18n.py`: usually one of them needs another word. When the
   language really has a single word (Swedish *flygfält*, airfield and
   airfields), add the pair to `_ALLOWED_SHARED_SHORT_TRANSLATIONS`.

6. **Go through Weblate's checks** once the language is on `main` and Weblate has
   read it: run the "Weblate translation quality scan" workflow and look at its
   alerts (see [Reviewing Weblate's quality-check flags](#reviewing-weblates-quality-check-flags)).
   Reword what can be reworded; dismiss on Weblate what is right as it is.

Quotes on the loading page (`app/quotes.py`) are optional: a language without
its own shows the English ones.

### The glossary

[`translation-glossary.toml`](translation-glossary.toml) holds the agreed word
for each key concept, in every language, with what the term means here and what
it is easily mistaken for. An aircraft's logbook and a pilot's logbook, a tenant
and a renter, a pilot's *currency* and a payment's *currency* are different
things, and translating one string at a time mixes them up.

- Translating a string: use the glossary's word.
- A new concept in the app: add a term, with a word in every offered language
  (a test requires it).
- Changing a word: change it in the glossary **and** in the translations;
  `check_glossary.py` lists the ones left behind.

`check_glossary.py` is advice, not a gate: a good translation sometimes leaves a
term out, so expect a few entries that are fine as they are. To give Weblate's
translators the same terms, upload them to the project's glossary there:

```bash
.venv/bin/python scripts/check_glossary.py sv --csv sv.csv
```

---

## Developer workflow (keeping translations up to date)

After wrapping new strings in `_()` in templates or route files:

```bash
# 1. Extract, update, and compile in one step
bash scripts/update_i18n.sh

# 2. Translate the new empty msgstr entries (or let Weblate do it)

# 3. Commit the updated .po files
git add app/translations/
git commit -m "i18n: update translation catalogs"
```

The script always runs from the repository root regardless of where it is
called from, so there is no risk of accidentally passing `app/` as the input
directory (which would silently drop all Jinja2 template strings). It also
passes `--no-wrap`, `--ignore-obsolete`, and `--ignore-pot-creation-date` so
the output is stable and idempotent between runs.

The CI pipeline (`ci.yml`) **hard-fails** if any offered language has untranslated
strings — the build will not pass until every `msgstr` is filled in. A
pre-push hook can catch this locally before the push reaches CI; see
[development.md](development.md#git-hooks).

---

## Formatting: single-line (`--no-wrap`) is the project standard

`scripts/update_i18n.sh` always passes `--no-wrap`, so every entry it writes
is a single physical line, however long. Weblate's own PO writer does not —
it wraps at ~79 columns. Because both tools maintain the same `.po` files,
a locale that was last touched by a Weblate push and then updated locally
will show a **huge diff that's pure reformatting**, every unchanged entry
flipping from wrapped to single-line. That's expected, not a sign anything
went wrong — before assuming content was lost, diff on `msgid`/`msgstr`
pairs rather than raw lines, e.g.:

```python
import polib

before = polib.pofile("path/to/old.po")
after = polib.pofile("path/to/new.po")
# compare {e.msgid: e.msgstr for e in before} against the same for `after`
```

When you fill in the `msgstr` of a new entry the script created, write it
as a single line too — matching the script's own output keeps the next run
from reformatting it.

---

## Local compilation (outside Docker)

The compiled `.mo` files are generated at Docker image build time and are not
committed to the repository. For local development outside Docker:

```bash
pybabel compile -d app/translations
```

Run this after pulling changes that update `.po` files.

---

## Reviewing Weblate's quality-check flags

Weblate runs automated [quality checks](https://docs.weblate.org/en/latest/user/checks.html)
on every translated string (consistency, format-string mismatches, XML tag
mismatches, duplicated content, etc.). Some are false positives that are fine to
dismiss on Weblate (e.g. "Unchanged translation" when a word is genuinely
identical in both languages, like *Production*/*Production* in French); others
point at real problems worth fixing in the source strings or the `.po` files
directly.

`scripts/weblate_check_report.py` pulls every flagged string for each locale in
`SUPPORTED_LOCALES` (`app/init.py`, so new languages need no script change) —
including English: it's the source language, but Weblate still flags checks
against it (e.g. two distinct English strings both translated the same way
elsewhere shows up as a "Reused translation" flag on the English source unit
too, not just on its translations). Writes a Markdown report grouped by
language and check type — source string, current translation, the check's own
note, source locations, and a direct Weblate edit link:

```bash
python3 scripts/weblate_check_report.py
# → writes weblate_checks_report.md (gitignored) at the repo root,
#   plus a weblate_checks_report.json cache next to it (used by --recheck)
```

Strings that share a translation but whose English source differs only by
capitalization (e.g. `Aircraft Type` / `Aircraft type`, both → *Vliegtuigtype*
in Dutch) get pulled into their own "Case-variant duplicates" section per
language instead of being buried in the generic "Reused translation" list —
that pattern is almost always the same string accidentally duplicated, worth
consolidating into one.

No Weblate login is required (the project is public), but an API token raises
the rate limit from 100 anonymous requests/day to 5000/hour — create one at
<https://hosted.weblate.org/accounts/profile/#api> if running this often.
Pass it via `WEBLATE_API_TOKEN` (env var), `--token`, or a
`WEBLATE_API_TOKEN=...` line in a `.env` file at the repo root — `.env` is
already gitignored, and the script reads it itself (no extra setup needed).
The REST API only says *that* a string fails a check, not which one, so the
script finds that out by searching the flagged strings again per check name
(`check:reused`, `check:same`, …, the list `CHECKS` in the script), most likely
first, stopping once every flagged string is accounted for — a couple of
requests per language. (It used to read each string's public translate page
instead, but Weblate now guards those with a proof-of-work bot challenge: HTTP
403 `pow_required`.) A check missing from `CHECKS` shows as "Unknown check" —
add its name there.

The resulting report is plain Markdown — read it directly, or hand it to an AI
coding assistant to triage: which "Reused translation" flags indicate two
distinct English strings that should be factored into one, and which
duplicated/consistency flags point at an actual bug in a `.po` file (e.g. a
`msgstr` that was accidentally duplicated/concatenated with itself).

### Rechecking after a local fix, without re-querying Weblate

Once you've started fixing what the report found — merging a case-variant
duplicate, editing a `.po` file directly — those changes aren't on Weblate yet;
it only sees them after they're pushed and it syncs. Running the script again
at that point would just re-show the same stale results. Instead:

```bash
python3 scripts/weblate_check_report.py --recheck
```

This skips Weblate entirely and re-derives the report from the last cached run
(`weblate_checks_report.json`) by checking each previously-flagged string
against the *current* local files: the committed `.po` of a translation, or a fresh
`pybabel extract` for English (which has no `.po` file of its own — it's the
source language). Anything no longer present with the same content is dropped
as already fixed; the rest is reported exactly as before. Requires having run
the script at least once without `--recheck` first.

### Automated scan in CI (Code Scanning)

The same flagged strings also show up automatically in **Security → Code
Scanning**, under the `weblate-i18n` category: `.github/workflows/weblate-i18n-scan.yml`
runs daily (and on manual `workflow_dispatch`) using
[e2jk/weblate-checks-action](https://github.com/e2jk/weblate-checks-action)
(a self-contained, project-agnostic action — fetch-from-Weblate +
convert-to-SARIF — originally developed here, later split into its own
repository; see its README there). Format/markup checks
that mean a translation is actually malformed at render time (`Python
format`, `XML markup`, `Mismatching line breaks`, ...) show up as
`warning`; everything else (`Reused translation`, `Unchanged translation`,
...) as `note`, so they never outrank real security findings in the same
list. The scan is informational only and never fails the build. It needs a
`WEBLATE_API_TOKEN` repository secret to run reliably: this workflow's own
API usage is tiny (one request per language), but GitHub-hosted runners
share a rotating pool of egress IPs across unrelated CI jobs worldwide, and
Weblate's 100-requests/day anonymous quota is keyed by IP — so it can
already be spent by someone else's workflow before this one runs. See
[issue #659](https://github.com/e2jk/OpenHangar/issues/659) for that setup step.
