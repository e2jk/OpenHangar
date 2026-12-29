"""Tests for Phase 19/19b: i18n infrastructure — language switcher, locale selector,
locale-aware date formatting, and translation completeness."""

import os
import re
from datetime import date

import polib  # pyright: ignore[reportMissingImports]
import pw_hash as _pw_hash  # pyright: ignore[reportMissingImports]
import pytest  # pyright: ignore[reportMissingImports]
from init import SUPPORTED_LOCALES  # pyright: ignore[reportMissingImports]
from models import (  # pyright: ignore[reportMissingImports]
    Flight,
    PilotProfile,
    Role,
    Tenant,
    TenantUser,
    User,
    db,
)

# ── Helpers ───────────────────────────────────────────────────────────────────


def _create_user(app, email="i18n@example.com", language="en"):
    with app.app_context():
        tenant = Tenant(name="i18n Hangar")
        db.session.add(tenant)
        db.session.flush()
        user = User(
            email=email,
            password_hash=_pw_hash.hash("pw"),
            is_active=True,
            language=language,
        )
        db.session.add(user)
        db.session.flush()
        db.session.add(
            TenantUser(user_id=user.id, tenant_id=tenant.id, role=Role.OWNER)
        )
        db.session.commit()
        return user.id


def _login(app, client, email="i18n@example.com"):
    with app.app_context():
        uid = User.query.filter_by(email=email).first().id
    with client.session_transaction() as sess:
        sess["user_id"] = uid
    return uid


def _add_logbook_entry(app, uid, entry_date):
    with app.app_context():
        db.session.add(
            Flight(
                pic_user_id=uid,
                date=entry_date,
                single_pilot_se=1.5,
                function_pic=1.5,
                landings_day=1,
            )
        )
        db.session.commit()


# ── Language switcher ─────────────────────────────────────────────────────────


class TestLanguageSwitcher:
    def test_set_language_saves_to_db(self, app, client):
        uid = _create_user(app, language="en")
        _login(app, client)
        resp = client.get("/set-language/fr", follow_redirects=True)
        assert resp.status_code == 200
        with app.app_context():
            user = db.session.get(User, uid)
            assert user.language == "fr"

    def test_set_language_switches_back_to_en(self, app, client):
        uid = _create_user(app, language="fr")
        _login(app, client)
        client.get("/set-language/en", follow_redirects=True)
        with app.app_context():
            user = db.session.get(User, uid)
            assert user.language == "en"

    def test_set_language_rejects_unknown_locale(self, app, client):
        _create_user(app)
        _login(app, client)
        resp = client.get("/set-language/xx")
        assert resp.status_code == 400

    def test_set_language_valid_next_redirects_to_path(self, app, client):
        # A safe relative ?next= path is honoured.
        _create_user(app)
        _login(app, client)
        resp = client.get("/set-language/fr?next=/aircraft", follow_redirects=False)
        assert resp.status_code == 302
        assert resp.headers["Location"] == "/aircraft"

    def test_set_language_preserves_query_string_in_next(self, app, client):
        # ?next= with a query string (e.g. aircraft list with context) is preserved.
        _create_user(app)
        _login(app, client)
        resp = client.get(
            "/set-language/fr?next=/aircraft/?next=log_flight", follow_redirects=False
        )
        assert resp.status_code == 302
        assert resp.headers["Location"] == "/aircraft/?next=log_flight"

    def test_set_language_rejects_external_next(self, app, client):
        # Absolute URL in ?next= → falls back to "/".
        _create_user(app)
        _login(app, client)
        resp = client.get(
            "/set-language/fr?next=http://evil.com/steal", follow_redirects=False
        )
        assert resp.status_code == 302
        assert resp.headers["Location"] == "/"

    def test_set_language_rejects_protocol_relative_next(self, app, client):
        # //evil.com/steal → path starts with "//" → falls back to "/".
        _create_user(app)
        _login(app, client)
        resp = client.get(
            "/set-language/fr?next=//evil.com/steal", follow_redirects=False
        )
        assert resp.status_code == 302
        assert resp.headers["Location"] == "/"

    def test_set_language_empty_next_redirects_to_root(self, app, client):
        # No ?next= → falls back to "/".
        _create_user(app)
        _login(app, client)
        resp = client.get("/set-language/fr", follow_redirects=False)
        assert resp.status_code == 302
        assert resp.headers["Location"] == "/"

    def test_set_language_unauthenticated_does_not_crash(self, app, client):
        resp = client.get("/set-language/fr", follow_redirects=True)
        assert resp.status_code == 200

    def test_set_language_stale_user_id_saves_to_session(self, app, client):
        # Simulate a stale user_id in the session (e.g. DB wiped between logins)
        # but no matching user in DB — language should fall back to session storage.
        with client.session_transaction() as sess:
            sess["user_id"] = 99999  # non-existent user
        resp = client.get("/set-language/fr", follow_redirects=True)
        assert resp.status_code == 200
        with client.session_transaction() as sess:
            assert sess.get("language") == "fr"

    def test_language_persists_across_requests(self, app, client):
        uid = _create_user(app, language="en")
        _login(app, client)
        client.get("/set-language/fr", follow_redirects=False)
        with app.app_context():
            user = db.session.get(User, uid)
            assert user.language == "fr"
        # Confirm it persists to a second DB read
        with app.app_context():
            user2 = db.session.get(User, uid)
            assert user2.language == "fr"


# ── Locale selector ───────────────────────────────────────────────────────────


class TestLocaleSelector:
    def test_user_language_preference_applied(self, app, client):
        # User with language='fr' → logbook dates in French
        uid = _create_user(app, email="fr@example.com", language="fr")
        _login(app, client, "fr@example.com")
        # Add an entry with a date whose French month name is unambiguous (mai, juin…)
        _add_logbook_entry(app, uid, date(2026, 5, 6))
        with app.app_context():
            db.session.add(PilotProfile(user_id=uid))
            db.session.commit()
        resp = client.get("/pilot/logbook")
        assert resp.status_code == 200
        assert b"mai" in resp.data.lower()  # French: "6 mai 2026"

    def test_english_locale_default(self, app, client):
        uid = _create_user(app, email="en@example.com", language="en")
        _login(app, client, "en@example.com")
        _add_logbook_entry(app, uid, date(2026, 5, 6))
        with app.app_context():
            db.session.add(PilotProfile(user_id=uid))
            db.session.commit()
        resp = client.get("/pilot/logbook")
        assert resp.status_code == 200
        assert b"May" in resp.data  # English: "06 May 2026"

    def test_get_locale_outside_request_context_returns_en(self, app):
        from flask_babel import get_locale  # pyright: ignore[reportMissingImports]

        with app.app_context():
            assert str(get_locale()) == "en"

    def test_accept_language_fallback_for_unauthenticated(self, app, client):
        resp = client.get("/", headers={"Accept-Language": "fr,en;q=0.9"})
        # Dashboard redirects to welcome or landing for unauthenticated users
        # but the request is processed with the fr locale
        assert resp.status_code in (200, 302)
        # Verify the html lang attribute is set by checking the context:
        # visit any page and check lang attribute if 200
        resp2 = client.get(
            "/", headers={"Accept-Language": "fr"}, follow_redirects=True
        )
        assert b'lang="fr"' in resp2.data

    def test_language_switcher_ui_present_when_logged_in(self, app, client):
        _create_user(app, email="sw@example.com")
        _login(app, client, "sw@example.com")
        resp = client.get("/")
        assert resp.status_code == 200
        assert b"set-language/en" in resp.data
        assert b"set-language/fr" in resp.data


# ── Locale-aware date formatting ──────────────────────────────────────────────


class TestDateFormatting:
    def _logbook_with_may_entry(self, app, client, email, language):
        uid = _create_user(app, email=email, language=language)
        _login(app, client, email)
        _add_logbook_entry(app, uid, date(2026, 5, 6))
        with app.app_context():
            db.session.add(PilotProfile(user_id=uid))
            db.session.commit()
        return client.get("/pilot/logbook")

    def test_format_date_english_month_name(self, app, client):
        resp = self._logbook_with_may_entry(app, client, "date_en@example.com", "en")
        assert b"May" in resp.data

    def test_format_date_french_month_name(self, app, client):
        resp = self._logbook_with_may_entry(app, client, "date_fr@example.com", "fr")
        assert b"mai" in resp.data.lower()

    def test_format_date_year_present(self, app, client):
        resp = self._logbook_with_may_entry(app, client, "date_yr@example.com", "en")
        assert b"2026" in resp.data

    def test_html_lang_attribute_set_en(self, app, client):
        _create_user(app, email="hlang_en@example.com", language="en")
        _login(app, client, "hlang_en@example.com")
        resp = client.get("/")
        assert b'lang="en"' in resp.data

    def test_html_lang_attribute_set_fr(self, app, client):
        _create_user(app, email="hlang_fr@example.com", language="fr")
        _login(app, client, "hlang_fr@example.com")
        resp = client.get("/")
        assert b'lang="fr"' in resp.data


# ── Translation completeness ───────────────────────────────────────────────────

_TRANSLATIONS_DIR = os.path.join(os.path.dirname(__file__), "../app/translations")


def _po_files():
    """Return (lang, path) for every committed .po file."""
    results = []
    for lang in os.listdir(_TRANSLATIONS_DIR):
        path = os.path.join(_TRANSLATIONS_DIR, lang, "LC_MESSAGES", "messages.po")
        if os.path.isfile(path):
            results.append((lang, path))
    return sorted(results)


def _offered_po_files():
    """The catalogs users can select: a translation in progress may be
    incomplete (scripts/check_translations.py reports how far it is)."""
    return [(lang, path) for lang, path in _po_files() if lang in SUPPORTED_LOCALES]


class TestTranslationCompleteness:
    @pytest.mark.parametrize("lang,po_path", _offered_po_files())
    def test_no_untranslated_entries(self, lang, po_path):
        po = polib.pofile(po_path)
        bad = po.untranslated_entries()
        assert bad == [], (
            f"{len(bad)} untranslated {lang} strings — translate them and commit messages.po:\n"
            + "\n".join(f"  {e.msgid!r}" for e in bad[:10])
        )

    @pytest.mark.parametrize("lang,po_path", _offered_po_files())
    def test_no_fuzzy_entries(self, lang, po_path):
        po = polib.pofile(po_path)
        bad = po.fuzzy_entries()
        assert bad == [], (
            f"{len(bad)} fuzzy {lang} entries — review and remove #, fuzzy markers:\n"
            + "\n".join(f"  {e.msgid!r}" for e in bad[:10])
        )

    @pytest.mark.parametrize("lang,po_path", _offered_po_files())
    def test_no_multiline_msgstr_without_continuation(self, lang, po_path):
        """Guard against msgstr '' lines not followed by a continuation.

        A valid multiline translation opens with ``msgstr ""`` and continues
        on the next line with ``"content..."``.  When restoration scripts write
        a one-line value for an entry that was previously stored as multiline,
        the continuation can accidentally get dropped, leaving a bare
        ``msgstr ""`` that looks non-empty to polib (because the *old*
        continuation is gone) but is actually untranslated.  This raw-text
        check catches that before polib's parser has a chance to mask it.
        """
        with open(po_path, encoding="utf-8") as f:
            lines = f.readlines()

        bad = []
        for i, line in enumerate(lines):
            if line.strip() != 'msgstr ""':
                continue
            # Find the next non-blank line after this msgstr ""
            j = i + 1
            while j < len(lines) and lines[j].strip() == "":
                j += 1
            if j < len(lines) and lines[j].strip().startswith('"'):
                continue  # valid multiline opener — continuation present
            # Standalone msgstr "" — only the PO header (msgid "") is allowed
            msgid_line = ""
            for k in range(i - 1, max(i - 10, -1), -1):
                if lines[k].startswith("msgid "):
                    msgid_line = lines[k].strip()
                    break
            if msgid_line != 'msgid ""':
                bad.append(
                    f"  line {i + 1}: standalone empty msgstr (no continuation) for {msgid_line!r}"
                )

        assert bad == [], (
            f'{len(bad)} {lang} entries have msgstr "" with no continuation — '
            "translation may have been dropped by a restore script:\n"
            + "\n".join(bad[:10])
        )


# ── Hand-rolled plural shortcuts ──────────────────────────────────────────────

# Source strings that legitimately contain a literal "(s)" and are NOT a
# missed ngettext(): verbatim field labels copied from an official regulatory
# form (EASA Part-ML AMP declaration, AMC2 ML.A.302), not text driven by a
# runtime count.
_ALLOWED_PAREN_S_MSGIDS = frozenset(
    {
        "Registration(s)",
        "Serial no(s)",
    }
)


class TestNoHandRolledPlurals:
    def test_no_unapproved_parenthetical_s_in_source_strings(self):
        # A "(s)" suffix (e.g. "item(s)") bakes a single fixed string that
        # can't be correctly pluralized in languages where the accompanying
        # word must actually change with count (French "signalé"/"signalés",
        # etc.) — it silently renders wrong instead of failing loudly. Use
        # ngettext() with distinct singular/plural forms instead. Any msgid
        # here is checked once since English source text is identical across
        # every locale's .po file.
        _lang, po_path = _po_files()[0]
        po = polib.pofile(po_path)
        offenders = [
            e.msgid
            for e in po
            if ("(s)" in e.msgid or ("(s)" in (e.msgid_plural or "")))
            and e.msgid not in _ALLOWED_PAREN_S_MSGIDS
        ]
        assert offenders == [], (
            f'{len(offenders)} source string(s) use a hand-rolled "(s)" plural '
            "shortcut instead of ngettext() — use flask_babel.ngettext with "
            "distinct singular/plural forms, or add a documented exception to "
            "_ALLOWED_PAREN_S_MSGIDS in tests/test_i18n.py if it's genuinely "
            "fixed text (e.g. a verbatim regulatory form label):\n"
            + "\n".join(f"  {m!r}" for m in offenders[:10])
        )


# ── ngettext() singular form must be its own "one X" text ────────────────────

# dashboard.html's stat tiles show the count in a separate `.stat-value`
# div above the word label — the label itself never embeds "%(n)s" or a
# number (see e.g. the neighbouring "Maintenance alert"/"Maintenance
# alerts" tile, which needs no exception since that word happens to
# inflect in English). "Aircraft" is the one tile where the English word
# doesn't change with count, so its singular/plural msgids end up
# identical — correct for this pattern, not the "one X" bug this test
# looks for. Forcing "one Aircraft" here would read as a redundant
# "1 / one Aircraft" next to the separately-shown digit.
_ALLOWED_PLACEHOLDER_SINGULAR_MSGIDS: frozenset[str] = frozenset({"Aircraft"})


class TestNgettextSingularForm:
    def test_singular_form_does_not_reuse_count_placeholder(self):
        # AGENTS.md: an ngettext() singular form must always be its own
        # "one X" (or "a X", etc.) text, never a reuse of the "%(n)s" count
        # placeholder in the singular slot — even when the English word
        # inflects fine either way (e.g. "flight"/"flights"). Reusing it
        # renders "1 X" instead of "one X" for the count-1 case, and worse:
        # a language that needs to inflect the accompanying word (French
        # signalé/signalés) or genuinely doesn't (Dutch gemarkeerd) either
        # silently gets the wrong text in both slots or trips Weblate's
        # "same plurals" check as a false positive indistinguishable from a
        # real missed translation. The other half of that same pitfall —
        # singular and plural msgids ending up byte-identical — is caught
        # here too. Every ngettext() call site shows up as one .po entry
        # with msgid_plural set (that's how Babel extracts a plural call),
        # so scanning the catalog covers every call site without re-parsing
        # source files. English source text is identical across every
        # locale's .po file, so this only needs checking once.
        _lang, po_path = _po_files()[0]
        po = polib.pofile(po_path)
        offenders = [
            e.msgid
            for e in po
            if e.msgid_plural
            and (e.msgid == e.msgid_plural or "%(n)s" in e.msgid)
            and e.msgid not in _ALLOWED_PLACEHOLDER_SINGULAR_MSGIDS
        ]
        assert offenders == [], (
            f"{len(offenders)} ngettext() singular form(s) reuse the %(n)s "
            "count placeholder (or are identical to the plural form) "
            'instead of their own "one X" wording — e.g. '
            "ngettext('one item removed.', '%(n)s items removed.', ...) "
            "not ngettext('%(n)s item removed.', '%(n)s items removed.', "
            "...). See AGENTS.md's i18n section:\n"
            + "\n".join(f"  {m!r}" for m in offenders[:10])
        )


# ── Near-duplicate source strings (article-only difference) ──────────────────

_ARTICLE_RE = re.compile(r"\b(?:a|an|the)\b")
_WS_RE = re.compile(r"\s+")


def _strip_articles(msgid: str) -> str:
    """Normalize by removing standalone a/an/the (case-sensitive — a Title
    Case vs. sentence-case pair, e.g. a heading vs. a button label, is a
    common and legitimate English UI convention, not a duplicate; an
    accidental "the" is a much narrower, much more reliable signal)."""
    return _WS_RE.sub(" ", _ARTICLE_RE.sub("", msgid)).strip()


# Genuinely different UI contexts (a heading vs. a terse button label) that
# happen to normalize the same — not the same string duplicated by accident.
_ALLOWED_ARTICLE_ONLY_DUPLICATE_GROUPS: frozenset[frozenset[str]] = frozenset(
    {
        frozenset({"Record a payment", "Record payment"}),
    }
)


class TestNoArticleOnlyDuplicateStrings:
    def test_no_unapproved_article_only_duplicates(self):
        # Two source strings identical except for a stray "a"/"an"/"the" are
        # almost always the same label duplicated by accident (e.g.
        # "Declaration by the owner" vs. "Declaration by owner" for the same
        # block 7 option) rather than two deliberately different strings —
        # translators then translate both identically, which is exactly what
        # trips Weblate's "reused translation" check. Caught here before it
        # ever reaches Weblate. English source text is identical across every
        # locale's .po file, so this only needs checking once.
        _lang, po_path = _po_files()[0]
        po = polib.pofile(po_path)
        groups: dict[str, set[str]] = {}
        for e in po:
            if not e.msgid:
                continue
            groups.setdefault(_strip_articles(e.msgid), set()).add(e.msgid)

        offenders = [
            sorted(msgids)
            for msgids in groups.values()
            if len(msgids) > 1
            and frozenset(msgids) not in _ALLOWED_ARTICLE_ONLY_DUPLICATE_GROUPS
        ]
        assert offenders == [], (
            f"{len(offenders)} group(s) of source strings differ only by a "
            'stray "a"/"an"/"the" — likely the same label duplicated by '
            "accident. Use identical wording in both places, or add a "
            "documented exception to _ALLOWED_ARTICLE_ONLY_DUPLICATE_GROUPS "
            "in tests/test_i18n.py if these genuinely need to stay distinct "
            "(e.g. a heading vs. a terse button label):\n"
            + "\n".join(f"  {msgids!r}" for msgids in offenders[:10])
        )


_SHORT_STRING_MAX_WORDS = 4

# Short source strings that may share one translation in a locale, each with
# the reason. A group is the source strings sharing it, per locale.
_ALLOWED_SHARED_SHORT_TRANSLATIONS: frozenset[tuple[str, frozenset[str]]] = frozenset(
    {
        # "History" (a tab) and "Historical" (a past record's badge) are
        # both "Historique" in French; nothing else reads well.
        ("fr", frozenset({"History", "Historical"})),
        # Excel tab-name keywords (pgettext "excel tab name" in
        # app/pilots/logbook_import.py): synonyms matched against a sheet's
        # name, never shown, so sharing a translation is the point.
        ("fr", frozenset({"flight log", "logbook"})),
        ("fr", frozenset({"journal", "log"})),
        ("nl", frozenset({"flight log", "logbook"})),
        # Nouns that are the same in the singular and the plural in Swedish.
        ("sv", frozenset({"Airfield", "Airfields"})),
        ("sv", frozenset({"Document", "Documents"})),
        ("sv", frozenset({"Renter", "Renters"})),
        # The same in German: nouns, and the verb and its participle.
        ("de", frozenset({"Propeller", "Propellers"})),
        ("de", frozenset({"Renter", "Renters"})),
        ("de", frozenset({"Counter", "Counters"})),
        ("de", frozenset({"Clear filter", "Clear filters"})),
        ("de", frozenset({"Revoke", "Revoked"})),
    }
)


class TestShortStringsKeepDistinctTranslations:
    @pytest.mark.parametrize("lang,po_path", _offered_po_files())
    def test_no_short_strings_share_a_translation(self, lang, po_path):
        # Two different short labels translated the same (e.g. "Time" and
        # "Duration" both "Durée") are usually one of them translated for the
        # wrong meaning, and trip Weblate's "reused translation" check once
        # pushed. Long sentences are left to Weblate; strings that differ
        # only in capitals are the same label, not a clash.
        po = polib.pofile(po_path)
        groups: dict[tuple[str | None, str], set[str]] = {}
        for e in po:
            if e.obsolete or e.msgid_plural or not e.msgstr:
                continue
            if len(e.msgid.split()) > _SHORT_STRING_MAX_WORDS:
                continue
            groups.setdefault((e.msgctxt, e.msgstr), set()).add(e.msgid)

        offenders = [
            (msgstr, sorted(msgids))
            for (_ctx, msgstr), msgids in groups.items()
            if len({m.casefold() for m in msgids}) > 1
            and (lang, frozenset(msgids)) not in _ALLOWED_SHARED_SHORT_TRANSLATIONS
        ]
        assert offenders == [], (
            f"{len(offenders)} {lang} translation(s) shared by different short "
            "source strings — give each its own word, or add a documented "
            "exception to _ALLOWED_SHARED_SHORT_TRANSLATIONS in "
            "tests/test_i18n.py if they truly mean the same:\n"
            + "\n".join(f"  {s!r} ← {m!r}" for s, m in offenders[:10])
        )


# ── Theme switcher ────────────────────────────────────────────────────────────


class TestThemeSwitcher:
    def test_set_theme_saves_to_db(self, app, client):
        uid = _create_user(app)
        _login(app, client)
        resp = client.get("/set-theme/dark", follow_redirects=True)
        assert resp.status_code == 200
        with app.app_context():
            user = db.session.get(User, uid)
            assert user.theme == "dark"

    def test_set_theme_light_saves_to_db(self, app, client):
        uid = _create_user(app)
        _login(app, client)
        client.get("/set-theme/dark")
        client.get("/set-theme/light")
        with app.app_context():
            user = db.session.get(User, uid)
            assert user.theme == "light"

    def test_set_theme_system_clears_db_column(self, app, client):
        uid = _create_user(app)
        _login(app, client)
        client.get("/set-theme/dark")
        client.get("/set-theme/system")
        with app.app_context():
            user = db.session.get(User, uid)
            assert user.theme is None

    def test_set_theme_rejects_invalid_value(self, app, client):
        _create_user(app)
        _login(app, client)
        resp = client.get("/set-theme/solarized")
        assert resp.status_code == 400

    def test_set_theme_valid_next_redirects(self, app, client):
        _create_user(app)
        _login(app, client)
        resp = client.get("/set-theme/dark?next=/pilot/logbook", follow_redirects=False)
        assert resp.status_code == 302
        assert resp.headers["Location"] == "/pilot/logbook"

    def test_set_theme_rejects_external_next(self, app, client):
        _create_user(app)
        _login(app, client)
        resp = client.get(
            "/set-theme/dark?next=http://evil.com/steal", follow_redirects=False
        )
        assert resp.status_code == 302
        assert resp.headers["Location"] == "/"

    def test_set_theme_unauthenticated_saves_to_session(self, app, client):
        resp = client.get("/set-theme/dark", follow_redirects=True)
        assert resp.status_code == 200
        with client.session_transaction() as sess:
            assert sess.get("theme") == "dark"

    def test_set_theme_stale_user_id_saves_to_session(self, app, client):
        with client.session_transaction() as sess:
            sess["user_id"] = 99999
        client.get("/set-theme/dark")
        with client.session_transaction() as sess:
            assert sess.get("theme") == "dark"


# ── Native form-validation messages (setCustomValidity translations) ──────────
# No browser localizes built-in constraint-validation messages (e.g. "Please
# fill out this field") from the page's <html lang> — they use the browser's
# own UI language instead. ui.js overrides them via setCustomValidity() using
# strings from base.html's window._oh_validation_i18n bridge.


class TestNativeValidationMessages:
    def test_ui_js_overrides_native_validation_messages(self):
        from pathlib import Path

        content = (
            Path(__file__).parent.parent / "app" / "static" / "js" / "ui.js"
        ).read_text()
        assert "addEventListener('invalid', function (e) {" in content
        assert "}, true);" in content  # capture phase — 'invalid' doesn't bubble
        assert "setCustomValidity" in content
        assert "_oh_validation_i18n" in content

    def test_validation_strings_rendered_in_french(self, app, client):
        _create_user(app, language="fr")
        _login(app, client)
        resp = client.get("/")
        assert resp.status_code == 200
        assert "Veuillez renseigner ce champ." in resp.text
        # tojson ASCII-escapes non-ASCII characters (e.g. è), so pick an
        # accented-free string for a plain substring check.
        assert "Veuillez cocher cette case pour continuer." in resp.text

    def test_validation_strings_rendered_in_dutch(self, app, client):
        _create_user(app, email="i18n-nl@example.com", language="nl")
        _login(app, client, email="i18n-nl@example.com")
        resp = client.get("/")
        assert resp.status_code == 200
        assert "Vul dit veld in." in resp.text
        assert "De waarde moet {max} of lager zijn." in resp.text

    def test_validation_strings_default_to_english(self, app, client):
        _create_user(app, email="i18n-en@example.com", language="en")
        _login(app, client, email="i18n-en@example.com")
        resp = client.get("/")
        assert resp.status_code == 200
        assert "Please fill out this field." in resp.text
