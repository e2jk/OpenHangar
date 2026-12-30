# AGENTS.md — OpenHangar AI Agent Briefing

This file is for AI coding agents (Claude Code, Codex, Cursor, etc.). Read it in full
before making any change. It is the authoritative source on how to work in this repo.

---

## Purpose

**What this repo is:** OpenHangar is a self-hosted, open-source aviation management
platform — Flask/Python backend, PostgreSQL, Jinja2 + Bootstrap 5 + HTMX frontend,
Leaflet for maps. One instance = one organisation (single-tenant). Deployed via
Docker Compose, typically behind a Traefik reverse proxy in production. Published at
`ghcr.io/e2jk/openhangar:latest`.

It serves five operating models (chosen at first-run setup): `sole_pilot` (personal
logbook only), `sole_operator` (one owner, one or more aircraft), `shared_ownership`,
`flight_club`, `flight_school`. Features are gated by operating model and by user role
(ADMIN, OWNER, PILOT, MAINTENANCE, RENTER, VIEWER).

**Key features:** fleet management · maintenance triggers (calendar/hours) · flight
logging · pilot logbook (EASA FCL.050) · document management · cost tracking ·
encrypted AES-256-GCM backups · GPS import · airworthiness tracker ·
reservations/calendar · snag tracking · public share links · email notifications ·
TOTP 2FA · demo mode.

**What you are expected to do here:** Implement features, fix bugs, write tests, update
translations, and keep the codebase clean. You are NOT expected to push code, run
destructive git commands, or deploy. Propose commit messages; let the human commit.

---

## Quick start

```bash
# The app runs inside Docker. app/ is volume-mounted for live reload
# (Python/HTML changes take effect immediately, no rebuild needed).

# First-time setup (fresh clone):
python3 -m venv .venv
# Bootstrap pip itself to the hash-pinned, security-patched version (the
# venv's own bundled pip can lag behind and carry known CVEs — see
# requirements/pip-bootstrap.txt, the same pin used by docker/Dockerfile
# and CI):
.venv/bin/pip install --require-hashes -r requirements/pip-bootstrap.txt
# dev.txt -> ci.txt -> runtime.txt (each `-r`-includes the next), so this
# one command installs everything: runtime deps, plus lint/type-check/test
# tooling. Need runtime deps only, with nothing else? `pip install -r
# requirements/runtime.txt` on its own still works.
.venv/bin/pip install -r requirements/dev.txt

# Run all tests (from the repo root, using the project venv):
.venv/bin/pytest tests/ -q

# Run tests with coverage report (required before pushing):
bash scripts/run-tests-with-coverage.sh

# Run only e2e tests (needs --e2e flag and a live server):
.venv/bin/pytest tests/e2e/ --e2e --override-ini='addopts=' -v

# Lint / type-check / security (same tools CI runs):
.venv/bin/ruff check app/ tests/
.venv/bin/ruff format --check app/ tests/
.venv/bin/mypy app/
.venv/bin/bandit -c pyproject.toml -r app/ -ll -i

# Translations — update + compile after adding new _() strings:
bash scripts/update_i18n.sh          # extract → update → compile (run from project root)
.venv/bin/python scripts/check_translations.py   # validate completeness

# Validate Alembic migration chain:
.venv/bin/python scripts/check_migrations.py

# Install / refresh vendor frontend assets (Bootstrap, Leaflet, etc.):
python3 scripts/install_vendor_assets.py
```

---

## Repo map

```
app/
  init.py                 App factory, SUPPORTED_LOCALES, Babel setup, login helpers
  models.py               ALL SQLAlchemy models live in this one file
  utils.py                Shared decorators: @login_required, @require_role, @require_instance_admin
  extensions.py           Flask extension instances (db, babel, bcrypt, …)
  migrations/versions/    Alembic migration scripts
  translations/
    fr/LC_MESSAGES/messages.po
    nl/LC_MESSAGES/messages.po
    sv/LC_MESSAGES/messages.po
    de/LC_MESSAGES/messages.po
    es/LC_MESSAGES/messages.po
  static/
    js/                   Page-specific JS modules (one file per feature area)
    css/                  Stylesheets
    vendor/               Bootstrap, Leaflet, HTMX, etc. — NOT committed to git
  templates/
    base.html             Master layout; loads ALL JS and CSS unconditionally
    <blueprint>/          Per-blueprint Jinja2 templates
    partials/             Reusable partial templates

  <blueprint>/            Feature blueprints (routes.py + __init__.py each):
    aircraft · airworthiness · auth · config · demo · documents · expenses
    flights · hangar · maintenance · pilots · reservations · services
    share · snags · squawk · users

reader/                   Optional logbook-reader companion container (#695): its own
                          Dockerfile (Debian, onnxruntime), requirements, tests
                          (`cd reader && pytest`); published by .github/workflows/reader.yml
babel.cfg                 pybabel extraction config (project-root-relative paths)
docker/                   Production docker-compose.yml + .env.example
docs/
  implementation_plan.md  Phase-by-phase feature checklist — tick boxes when done
  backlog.md              Retired: the backlog is GitHub issues; maps old sections to issues
  development.md          Full dev setup guide
  dev-i18n.md             i18n workflow, adding a language
  translation-glossary.toml  Agreed word for each key term, per language
  user-guide.md           End-user guide (operating models, roles, feature walkthroughs)
  self-hosting.md         Deployment guide, environment variables, Docker Compose examples
  configuration.md        Full OPENHANGAR_* env var reference
pyproject.toml            Ruff + mypy config
pytest.ini                Test config (pythonpath = app, addopts = -n auto)
.coveragerc               Coverage config (source = app)
.githooks/pre-push        Hook: ruff, mypy, bandit, migrations, translations, coverage
scripts/
  update_i18n.sh          Full extract → update → compile cycle
  check_translations.py   Validates .po completeness (called by hook + CI)
  check_glossary.py       Lists translations that stray from the glossary
  check_weblate_pr.py     Decides if a Weblate pull request may merge by itself
  add_language.py         Starts the translation of a new language
  check_migrations.py     Validates Alembic migration chain
  run-tests-with-coverage.sh
  install_vendor_assets.py
  take_screenshots.py     Generates docs/screenshots/ via Playwright
  make_video.py           Makes the presentation video, per language (docs/video/README.md)
  weblate_check_report.py Reports strings flagged by Weblate quality checks (see docs/dev-i18n.md)
```

Weblate quality checks are also surfaced as Code Scanning alerts via
[e2jk/weblate-checks-action](https://github.com/e2jk/weblate-checks-action)
(external repo, originally developed here — see
`.github/workflows/weblate-i18n-scan.yml` and `docs/dev-i18n.md`).

---

## Working rules

### Python style
- Ruff is the linter and formatter. Config in `pyproject.toml`. No manual style debates —
  ruff is the authority.
- Type annotations required on all new functions. mypy is run in CI.
- All security-sensitive code gets a bandit review (runs in CI). Avoid `# nosec` unless
  genuinely necessary and commented with a reason.
- Numbers from the request: parse with the bounded parsers in `utils.py`, passed as
  `type=` (`request.args.get("page", 1, type=page_number)`, `type=db_id` for an id),
  never a bare `int()` / `type=int`: a huge number otherwise ends in a server error
  (PostgreSQL rejects ids beyond its INTEGER range). `<int:...>` URL segments are
  already capped (`DbIdConverter`).
  Numbers and text saved to the database are checked against their column (range,
  `String(n)` length) before every flush (`models.fits_column`); a form that checks
  its own fields with it keeps what was typed, anything else is refused by the
  `DoesNotFitColumn` handler.

- CodeQL (code scanning, on every PR) keeps raising the same few notes, so
  `tests/test_code_scanning_patterns.py` checks four of them locally: a
  module imported both `import x` and `from x import y`; an `except: pass`
  with no comment saying why; a bare `abort(...)` ending an `except` (CodeQL
  doesn't know `abort()` never returns — write `return abort(...)`); and
  code after a `with pytest.raises(...)` block ending in `raise` (CodeQL
  reads it as unreachable — raise from a helper called in the block). The
  security findings worth avoiding up front: pick a redirect target
  server-side (a known endpoint, or a page validated as this site's own),
  never a URL taken as-is from the form; store files only through the existing upload helpers,
  never a copy of their path code; never put `str(exc)` in a response; no
  nested or adjacent repeated quantifiers in a regex on user input.

### Naming conventions
- Blueprint directories and URL prefixes match (e.g. blueprint `aircraft` → `/aircraft/`).
- Test files describe the feature under test, never a phase number:
  `test_crew_and_easa_fields.py` ✓ — `test_phase16.py` ✗
- Alembic migration revision IDs must be genuinely random hex (12 chars). Generate with
  `python3 -c "import secrets; print(secrets.token_hex(6))"`. Never use sequential IDs.
- JS files: one per feature area, named after the feature (`aircraft_form.js`, not `form.js`).

### Schema changes
Every change to `app/models.py` that alters the database schema requires an accompanying
Alembic migration in `app/migrations/versions/`. Run `scripts/check_migrations.py` to
confirm the chain is valid.

### Translations
Every user-visible string must be wrapped in `_()` (Python) or `{{ _('…') }}` (Jinja).
After any change, run `bash scripts/update_i18n.sh` and translate the new entries in
all offered languages (`SUPPORTED_LOCALES`: `fr`, `nl`, `sv`, `de`, `es`) — never add `.po` entries by hand (see "Adding
new strings" below). The pre-push hook and CI both validate completeness — zero
untranslated or fuzzy strings are allowed. Use the words of
`docs/translation-glossary.toml`, and give a new concept an entry there;
`scripts/check_glossary.py` lists translations that stray. Adding a language:
`docs/dev-i18n.md`.

### New environment variables
Every new `OPENHANGAR_*` variable read via `os.environ` must be added to
`docs/configuration.md`: a row in the master variable list table, plus a
`###` subsection (allowed values/format, default, effect, use case) in the
relevant section. Grep the codebase for existing `os.environ.get("OPENHANGAR_...")`
calls before introducing a new variable — an existing one may already cover
the need (e.g. `OPENHANGAR_SW_ENABLED` already exists to force-enable the PWA
service worker in dev mode; see `docs/development.md`).

### Documentation maintenance
- `docs/implementation_plan.md`: tick `- [x]` and add ✅ to the phase heading when complete.
- The backlog is GitHub issues (`gh issue list`), not a file: `enhancement` = feature
  request, `bug`, `internal` = process/CI/tests/performance, plus an `area: …` label.
  A new idea or follow-up is a new issue. The commit that completes one says
  `Closes #N` in its body (a commit that does only part of it says so in a comment on
  the issue). `docs/backlog.md` only maps its former sections to issue numbers — don't
  add to it.
- The plan and the issues are live and actively edited between sessions — re-read the
  current version (`gh issue view N`) immediately before starting work that depends on
  them; don't implement from an earlier paraphrase in conversation, it may already be
  stale.

### Release notes
`docs/release-notes/next.md` is the hand-written summary of the release being
prepared — a few plain-language lines per change, user-visible ones first and
internal ones (CI, refactoring, dependencies worth a mention) under a short
**Maintenance** heading, so everything a release contains is mentioned.
Update it with each commit. It's only used when it changed in the shipped batch, so
an old summary is never reused; once a release is out, empty it to start the
next one (the published GitHub release keeps the text) — but **not** after a
`scripts/ship.sh --later` push merges (no release yet): keep adding to it, so
it covers everything since the previous release, including commits made on
GitHub (`scripts/ship.sh --upstream` lists them). Start it with a title line
`# <title>` (≤ 72 characters) naming what the release is mostly about — it
names the PR and the release, the nightly one included. See
`docs/release-notes/README.md`.

### No hardcoded personal or machine-specific paths
Tracked files (docs, this file, code comments, `.claude/` config) must never contain a
contributor's home directory, hostname, or other local-machine detail. Use generic
placeholders instead: `<project-root>`, `<your-dev-compose-directory>`,
`https://your-openhangar-instance/`, "the dev machine". Personal/machine-specific facts
belong in each contributor's own local, gitignored notes — never in anything committed.

### Git commits
Conventional commits format (`feat:`, `fix:`, `chore:`, `refactor:`, etc.). Do not add
AI-tool attribution trailers (e.g. "Co-Authored-By: <AI tool>") to commit messages or PR
descriptions — propose the message and let the human commit, per "Purpose" above.

### Shipping and PR reviews
From a parallel worktree (another agent's `git worktree`), `scripts/ship.sh
--later` ships in that worktree's own lane (`ship-later--<branch>`, its own PR);
lanes cannot ship a release straight away — that, and any security fix, goes
through the main worktree. `ship.sh` runs the browser tests (`tests/e2e`,
about 7 minutes, `SHIP_BROWSER_WORKERS` to change its 2 workers) before pushing and refuses to push if they fail; skip them
with `--no-browser-tests` only for a documented reason. See
`docs/development.md` (Landing changes on main).

When shipping has been authorised, monitor both CI and PR review comments. Green
checks and automatic merge do not mean every review finding has been addressed:
CodeQL notes and `COMMENTED` reviews can be non-blocking. Read all new review
comments when checks finish and check again after merge, including the main-branch
code-scanning result. Triage every finding; fix valid ones in atomic follow-up
commits and verify the follow-up merges and the finding is resolved. Do not mark
the increment done or leave known review findings behind when moving to another
implementation increment.

### A few things to keep in mind
- `app/static/vendor/` — managed by `install_vendor_assets.py`, not hand-edited.
- Existing Alembic migrations — never alter a committed migration; always add a new one.
- `app/translations/*.po` lines you did not add — do not hand-reformat or reorder entries.
  Running `scripts/update_i18n.sh` is fine even if it reflows the whole file (see
  "Adding new strings" below) — that's the sanctioned tool doing its job, not you
  editing lines you shouldn't.

---

## LLM-specific guidance

### JS architecture — the fundamental constraint

`base.html` sets `<body hx-boost="true">`. HTMX intercepts all link clicks and form
submissions, swaps only `<body>`, and fires `htmx:afterSettle` on completion.

HTMX is configured with `allowScriptTags: false`. **Inline `<script>` blocks in the
swapped body are silently never executed.** This is not a style preference — they
literally do not run after an hx-boost navigation.

**Rule: no `<script nonce>` blocks in any child template, ever.**

Only two templates may contain `<script nonce>`:
- `base.html` itself (CSRF injection, HTMX runtime config, anniversary confetti).
- `share/public.html` (standalone page, does not extend `base.html`).

### JS module pattern
Every page-specific JS file lives in `app/static/js/` and is loaded from `base.html`
unconditionally (the always-load list, after `wb_config.js`). Each file:

1. Wraps everything in an IIFE.
2. Guards on the root element: `if (!el || el.dataset.ohInited) return; el.dataset.ohInited = '1';`
3. Registers both `DOMContentLoaded` and `htmx:afterSettle` listeners so the module
   re-initializes after every hx-boost body swap.

```javascript
// Template for a new feature JS file:
(function () {
  function init() {
    var el = document.getElementById('my-root-element');
    if (!el || el.dataset.ohInited) return;
    el.dataset.ohInited = '1';
    // … feature logic …
  }
  document.addEventListener('DOMContentLoaded', init);
  document.addEventListener('htmx:afterSettle', init);
})();
```

**Map scripts (Leaflet) start through the loader.** Leaflet is not on every
page: `leaflet_loader.js` loads it (JS + CSS) for a page that has a map. A
script that draws a map registers `window.ohLeaflet.when('<map selector>', init)`
in place of `init` in its listeners — `init` then runs only on a page with that
element, once Leaflet is there. For a map drawn later (e.g. after a file is
chosen), wrap the drawing in `window.ohLeaflet(fn)`. Never call `L.` at the
top level of a script.

### Passing Jinja values to JS — data bridges, not inline scripts
- **Scalar values**: `data-*` attributes on the root element the JS already queries.
  ```html
  <div id="my-widget" data-aircraft-id="{{ aircraft.id }}">
  ```
- **Objects / arrays**: an escaped JSON `data-*` attribute on a normal element.
  With `allowScriptTags: false`, HTMX strips **all** script tags, including
  `type="application/json"`, from boosted responses. A data attribute survives.
  ```html
  <div id="my-data" data-payload="{{ my_dict | tojson | forceescape }}" hidden></div>
  ```
  Read it with `JSON.parse(el.dataset.payload)`. JSON script blocks are suitable
  only for standalone pages that never go through an HTMX body swap.
- **Translated row templates**: `<template id="row-tpl">` rendered by Jinja (translated
  labels baked in), cloned by JS with `tmpl.content.cloneNode(true)`.

### `hx-boost="false"` — required on these link types
| Link type | Reason |
|-----------|--------|
| Logout link | Full page reload needed to cleanly reset all browser state |
| Theme toggle / language switcher | Update `<html data-bs-theme>` / `<html lang>` — root attrs HTMX doesn't touch |
| `/health` status link | Returns JSON, not HTML |
| Binary download links (zip, GIF, etc.) | Non-HTML response |

### htmx's back-button cache
htmx keeps the last pages visited in the tab's sessionStorage, and that copy
outlives a sign-out (`offline_identity.js` drops it on a signed-out page or
another account). A page that shows other people's contact details (email
addresses) must stay out of it: put `{% set no_history_cache = true %}` right
after its `{% extends "base.html" %}`. `tests/functional/test_history_cache_privacy.py`
fails for a page that shows another user's address without it.

### Three questions to ask before finishing any template change
1. Does the change introduce a `<script nonce>` block? → Extract to a `.js` file in
   `app/static/js/`, add it to the always-load list in `base.html`, add `htmx:afterSettle` init.
2. Does any new link/button serve a non-HTML response or needs to clear session? → Add
   `hx-boost="false"`.
3. Do any Jinja values need to reach JS? → Use an escaped JSON `data-*` attribute.

### Role and operating-model gating
- Use the `@require_role(Role.PILOT, Role.ADMIN, …)` decorator (from `utils.py`) on routes.
- Gate template sections with `{% if current_user.role in [Role.ADMIN, …] %}`.
- Use `current_user.tenant.operating_model` to gate features by operating model.

Roles are defined in `app/models.py:Role`: `ADMIN · OWNER · PILOT · MAINTENANCE · RENTER · VIEWER`.

Two roles also set boolean flags on `User` that flow into the Jinja template context:
- `User.is_pilot = True` → template var `is_pilot` — gates pilot nav links and pages
- `User.is_maintenance = True` → template var `is_maint` — gates maintenance nav

Templates use `{% if is_pilot %}` / `{% if is_maint %}`, not a role check. New
pilot/maintenance features need both: the `@require_role` decorator on the route and
the `{% if is_pilot/is_maint %}` guard in the template.

### i18n in Python code
- Always wrap user-visible strings in `_()`. Import: `from flask_babel import gettext as _`.
- `_()` inside f-string expressions is NOT reliably extracted by pybabel. Assign first:
  ```python
  label = _("My string")
  html = Markup(f"<strong>{escape(label)}</strong>")
  ```
- Plurals: `ngettext("one item removed.", "%(n)s items removed.", count, n=count)`.
  Always give the singular its own `"one …"` text — never pass the same string as
  both singular and plural, even if English reads fine either way (e.g. a word that
  doesn't inflect, like "flagged"). See "Common pitfalls" below for why.

  The `.po` format for plurals requires three entries:
  ```po
  msgid "one item removed."
  msgid_plural "%(n)s items removed."
  msgstr[0] "…singular translation…"
  msgstr[1] "…plural translation…"
  ```

- `.mo` compiled files are **gitignored** — they are compiled at Docker build time and
  in CI. Never commit `.mo` files. If they are missing locally, run:
  ```bash
  .venv/bin/pybabel compile -f -d app/translations
  ```

**Adding new strings — always through the script, however few.** Never append
`msgid`/`msgstr` blocks to the `.po` files by hand:
1. Wrap the new strings in `_()` / `ngettext()`.
2. Run `bash scripts/update_i18n.sh` (from the project root). It adds each new
   string to every catalog with an empty `msgstr`, and drops strings the code no
   longer uses.
3. Fill in those empty `msgstr`s — edit the entries the script created, or use
   `scripts/add_translations.py <file.toml>`, which only fills empty ones.
4. Compile (`.venv/bin/pybabel compile -f -d app/translations`, or re-run the script)
   and check with `.venv/bin/python scripts/check_translations.py`.

Why not by hand, even for one string: a hand-added entry has no `#:` source
reference and no `#, python-format` flag. Without the reference, Weblate has no
location for the string — the nightly Weblate scan's Code Scanning upload rejects
any result without one, so a single flagged hand-added string fails it. Without
the flag, Weblate never runs its placeholder checks on that string. Unused strings
also pile up, and `messages.pot` goes stale.

**Formatting: always single-line (`--no-wrap`) msgstr, never wrapped.** The script
passes `--no-wrap`, so the `msgstr`s you fill in should match — one physical line per
`msgstr`, however long. Weblate's own PO writer wraps at ~79 columns, so a file last
touched by a Weblate sync will look wrapped; running the script on it then reflows
*every* entry back to single-line, producing a diff that's almost entirely line-noise.
That's expected — verify nothing was actually lost by comparing `msgid`/`msgstr` pairs
(e.g. via `polib`), not raw line counts. See `docs/dev-i18n.md` for details.

### French typography (applies to all `fr` msgstr entries)
Use U+202F NARROW NO-BREAK SPACE (not a regular space, not U+00A0) before `: ; ! ? »`
and after `«`, and between a number and its unit (`20 Mo`). Use the actual character,
not `&nbsp;`.

### Swedish typography (applies to all `sv` msgstr entries)
Quotes are ”…” (the same mark on both sides), a dash between phrases is a spaced en
dash (` – `), and headings and buttons take a capital on the first word only.

### German typography (applies to all `de` msgstr entries)
Address the user as *Sie*. Quotes are „…“, a dash between phrases is a spaced en
dash (` – `), an apostrophe is ’, and a space goes before `%` and before `…` when
it follows a whole word (`Wird geladen …`).

### Spanish typography (applies to all `es` msgstr entries)
Spanish as written in Spain, addressing the user as *tú*. Quotes are «…» without
inner spaces, a dash between phrases is a colon or a spaced en dash (` – `),
questions and exclamations open with `¿` and `¡`, and a space goes before `%`.

---

## Validation

### Required for every change
- **Tests**: 100% line coverage enforced. Every new code path needs a test.
  ```bash
  bash scripts/run-tests-with-coverage.sh
  ```
- **Translations**: zero untranslated or fuzzy strings.
  ```bash
  .venv/bin/python scripts/check_translations.py
  ```
- **Migrations**: if `models.py` changed, migration chain must be valid.
  ```bash
  .venv/bin/python scripts/check_migrations.py
  ```
- **Lint + types**: ruff + mypy must pass clean.

### CI pipeline
`.github/workflows/ci.yml` runs, in order: ruff → mypy → bandit → pip-audit →
translation completeness check → tests (with coverage) → coverage badge update → docs
Pages deploy. Same checks as above, run centrally — not a separate set of rules.
The dependency-vulnerability checks (pip-audit, OSV-Scanner, and the pre-push
hook's pip-audit) fail only on a vulnerability the change brings in: one already on
the baseline (the PR's base, the latest release, `origin/main`) is a warning and
stays open in the Security tab, so an advisory without a fix doesn't block
unrelated changes. Don't add `--ignore-vuln` to get past one.

### What "done" means
A change is done when all of the above pass AND:
- All UI-visible strings are translated in every offered language (`SUPPORTED_LOCALES`).
- `docs/implementation_plan.md` is updated if a plan phase was completed.
- The commit closes the GitHub issue it completes (`Closes #N` in its body).
- A commit message (conventional commits format) is ready for the human to run.

---

## Common pitfalls

### Inline scripts silently dropped after hx-boost navigation
If a page-specific JS feature works on first load but breaks after navigating away and
back: you have an inline script. Extract it to `app/static/js/` following the module
pattern above.

### pybabel extraction must run from project root
`babel.cfg` uses project-root-relative paths. Running pybabel from inside `app/` will
produce an empty `.pot` with no extracted strings.
```bash
# Must be run from the repo root, not from app/:
bash scripts/update_i18n.sh
```

### `_()` inside f-strings not extracted
```python
# WRONG — pybabel cannot see this:
flash(f"Aircraft {escape(_('deleted'))}")

# RIGHT:
msg = _("deleted")
flash(f"Aircraft {escape(msg)}")
```

### `%(name)s` in a Jinja `_()` string auto-interpolates immediately
gettext's `%(name)s` syntax is filled in by Jinja/Babel at render time. If a
placeholder is meant to be filled in later by JavaScript (not Jinja), use a plain
`{name}` token instead — `%(name)s` will already have been substituted (usually with
nothing, since no `name=` kwarg was passed) before the string ever reaches the client.

### Never let `ngettext()`'s singular and plural msgids end up identical
`ngettext("%(n)s flagged for review", "%(n)s flagged for review", count, n=count)`
is syntactically valid — gettext doesn't require the two strings to differ — but it's
a real bug whenever the English word doesn't happen to inflect by count. Always give
the singular form its own text, e.g. `ngettext("one flagged for review", "%(n)s
flagged for review", count, n=count)`, even when English itself reads fine either way.
Two reasons: (1) a language that *does* need to inflect (French `signalé`/`signalés`)
silently gets the same wrong text in both slots if the source msgid never prompts a
translator to distinguish them, and (2) a language that genuinely doesn't inflect
either (Dutch `gemarkeerd`) then produces byte-identical `msgstr[0]`/`msgstr[1]`,
which trips Weblate's "same plurals" quality check as a false positive indistinguishable
from a real missed translation. Giving English a distinct singular fixes both — this
is exactly how `scripts/weblate_check_report.py` surfaces this class of issue; see
also `tests/test_i18n.py::TestNoHandRolledPlurals`, which catches the related but
different `"item(s)"`-style shortcut instead of `ngettext()` altogether.

### Sequential Alembic revision IDs break reproducibility
IDs like `a1b2c3d4e5f6` or `000001` have historically caused merge conflicts and chain
validation failures. Always generate with `secrets.token_hex(6)`.

### Vendor assets not committed to git
`app/static/vendor/` is in `.gitignore`. After a fresh clone (or when
`requirements/package-lock.json` changes) run:
```bash
python3 scripts/install_vendor_assets.py
```
If vendor assets are missing, template rendering fails with 404s on static files.

### pre-push hook not installed
The hook is at `.githooks/pre-push` but git won't use it until configured:
```bash
git config core.hooksPath .githooks
```
CI runs the same checks — missing the hook just means you find out later.

### e2e tests need a live server and `--e2e` flag
The e2e suite (Playwright) is skipped by default. Run with:
```bash
.venv/bin/pytest tests/e2e/ --e2e --override-ini='addopts=' -v
```

### e2e actions wait for htmx; assertions don't
hx-boost changes the URL about 160 ms before the new page has settled, so a
test that clicks, waits for the URL and acts again can act on the page being
replaced (a lost click, an assertion passing on the old page). The e2e
conftest therefore makes every Playwright action (`click`, `fill`, `check`,
`select_option`, `press`, …) wait first until no htmx request is in flight and
no swap is still settling, in every browser context. Don't add your own waits
for that. `expect(...)` does not wait: when the next step is an assertion
whose text the page before the click may already show, use
`click_and_settle(page, locator)` so it checks the new page. Busy for over
8 s (e.g. a request an offline test leaves hanging) only warns and acts
anyway; `E2E_NO_HTMX_WAIT=1` turns the wait off for debugging.

### Dev container does not auto-apply new migrations
The dev Docker Compose setup volume-mounts `app/` for live reload, but that
only covers Python/template code — it does **not** re-run `alembic upgrade`
when a new migration is added. After adding a model change + migration,
restart the web container, otherwise affected pages 500 with
`UndefinedColumn` because the running process still has the old schema.

### Dev container crash-loops on first boot with a permissions error
The dev Docker Compose bind mounts (`data/uploads`, `data/backups`) must be owned by
uid 1000 — the image's `appuser`. If they're owned by another user (e.g. freshly
created by `docker compose` running as root), the container crash-loops on start.
`chown -R 1000:1000` the bind-mount directories on the host before first boot.

### Tests take ~49 minutes instead of ~34 seconds
An autouse fixture `_block_tile_fetches` in `conftest.py` mocks `urllib.request.urlopen`
to raise `OSError`, keeping GPS/map-tile and OpenAIP overlay tests fast. Tests that need
real network mocking already override this fixture explicitly — don't "fix" a test that
looks like it's skipping a real tile fetch; that's this fixture working as intended.

### Never reuse `_` as a Jinja throwaway variable name
`{% set _ = some_list.append(x) %}` is a common Jinja trick to call a
mutating list method (whose return value can't otherwise be used as an
expression), but assigning to `_` shadows the `_` gettext function for the
rest of that template's scope — every `_('...')` call after that point
silently returns `None` (not callable), which surfaces as a confusing
"'NoneType' object is not callable" error at the next `{{ _('...') }}` call,
possibly lines away from the actual cause. Use any other name (`_discard`,
`_ignored`) for this pattern.

### `sw.js` route-classification test is fragile to slashes in description text
`tests/functional/test_pwa.py::TestSWRRouteCoverage` parses the
`NOT_CACHED_PATTERNS`/`SWR_PATTERNS` blocks in `app/static/js/sw.js` with a
regex that extracts anything matching `/.../ ` from the *entire* block text —
including inside the plain-English description strings, not just the actual
JS regex literals. A description containing a slash-delimited path (e.g.
"same reasoning as /pilot/minimums/print") gets misparsed as an additional
bogus pattern, which can then spuriously match unrelated real routes and
fail the test in a confusing way ("routes matched both cached and
excluded"). When adding an entry to either array, describe other pages in
prose ("the personal-minimums print page"), never as a literal path.

### TOTP login form auto-submits on the 6th digit
`app/static/js/totp_autosubmit.js` calls `form.requestSubmit()` as soon as
all 6 digits are entered — the submit button is never clicked in practice.
Any Playwright/e2e automation that fills the TOTP field and then clicks
"submit" is racing the auto-submit; the click can land after the page has
already navigated. Fill the field and wait for navigation instead of
clicking submit.

### Screenshot generation workflow
`scripts/take_screenshots.py` drives a headless browser against
`docs/screenshots/manifest.yml`, one entry per screenshot (URL template,
viewport, optional setup steps). Some seeded views need query params to
show non-empty data — e.g. the cost dashboard is empty by default and needs
`?period=0` to render the seeded cost entries. When adding a new screenshot,
check whether the target page needs a similar param before assuming the
manifest entry is broken.

---

## Examples

### Adding a new feature to an existing blueprint
```
1. Add/modify model in app/models.py
2. Generate migration: python3 -c "import secrets; print(secrets.token_hex(6))"
   → create app/migrations/versions/<id>_description.py
3. Add route in app/<blueprint>/routes.py, gated with @require_role(…)
4. Add template in app/templates/<blueprint>/my_feature.html (no <script nonce>)
5. If JS is needed: create app/static/js/my_feature.js (IIFE + guard + afterSettle)
   and add <script nonce="…" src="…my_feature.js"> to the always-load list in base.html
6. Wrap all new UI strings in _(), add translations to every .po file
7. Write tests covering 100% of new lines
```

### Adding a new navigation link
```html
<!-- WRONG — hx-boost will try to swap the body with whatever this returns -->
<a href="/some/binary/download">Download</a>

<!-- RIGHT — binary/JSON/session-clearing links need hx-boost="false" -->
<a href="/some/binary/download" hx-boost="false">Download</a>

<!-- Normal HTML page link — no attribute needed, body-swap is correct -->
<a href="{{ url_for('aircraft.list') }}">Aircraft</a>
```

### Passing a translated dict to JS
```html
<!-- In template: survives hx-boost body swaps; no executable script -->
<div id="status-labels" data-labels="{{ {
  'active': _('Active'),
  'retired': _('Retired')
} | tojson | forceescape }}" hidden></div>
```
```javascript
// In app/static/js/my_feature.js
var dataEl = document.getElementById('status-labels');
if (dataEl && !dataEl.dataset.ohInited) {
  dataEl.dataset.ohInited = '1';
  var labels = JSON.parse(dataEl.dataset.labels);
}
```

### Bad edit example — what not to do
```html
<!-- WRONG: inline script in a child template — will not run after hx-boost navigation -->
{% block scripts %}
<script nonce="{{ csp_nonce() }}">
  document.getElementById('my-select').addEventListener('change', function() { … });
</script>
{% endblock %}
```

---

## Escalation / questions

**Ask the human before proceeding when:**
- A schema change is large or destructive (dropping columns, renaming tables).
- A new operating model or role needs to be introduced.
- You are about to push, force-push, or run `git reset --hard`.
- A dependency upgrade (Python package or vendor asset) has breaking changes.
- A change touches `app/translations/` .po files in a way that might corrupt existing entries.

**What to include in a handoff to a human:**
- Which files were modified and why.
- The proposed commit message (conventional commits format).
- Any untested edge cases or open questions.
- Whether translations need manual review for French typography.
- Whether `docs/implementation_plan.md` needs updating, and which issues it closes.
