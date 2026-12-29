"""Everything a language offered to users needs, and the scripts that add one.

Each test names what is still missing after adding a code to
SUPPORTED_LOCALES, so a new language can't ship half supported.
"""

import csv
import importlib
import re
from pathlib import Path

import polib  # pyright: ignore[reportMissingImports]
import pytest  # pyright: ignore[reportMissingImports]
from init import (  # pyright: ignore[reportMissingImports]
    LOCALE_META,
    SUPPORTED_LOCALES,
)
from models import User  # pyright: ignore[reportMissingImports]

from tests.functional.test_journey_localised import _STRINGS

_REPO = Path(__file__).resolve().parents[1]
_TRANSLATED = [code for code in SUPPORTED_LOCALES if code != "en"]


@pytest.fixture
def script(monkeypatch):
    """Import a module of scripts/ by name, as when run from there."""
    monkeypatch.syspath_prepend(str(_REPO / "scripts"))
    return importlib.import_module


class TestOfferedLanguages:
    def test_language_menu_lists_exactly_the_supported_locales(self):
        assert list(LOCALE_META) == SUPPORTED_LOCALES
        for code, meta in LOCALE_META.items():
            assert set(meta) == {"flag", "abbr", "native", "english"}, code
            assert all(meta.values()), code

    def test_scripts_read_the_same_list(self, script):
        assert script("i18n_locales").supported_locales() == SUPPORTED_LOCALES

    @pytest.mark.parametrize("code", _TRANSLATED)
    def test_has_a_catalog(self, script, code):
        assert script("i18n_locales").catalog_path(code).exists()

    @pytest.mark.parametrize("code", SUPPORTED_LOCALES)
    def test_docker_image_keeps_its_locale_data(self, code):
        """Pruned data only fails in the image: dates and numbers would raise."""
        dockerfile = (_REPO / "docker" / "Dockerfile").read_text(encoding="utf-8")
        kept = re.findall(r"! -name '([^']+)'", dockerfile)
        assert {f"{code}.dat", f"{code}_*.dat"} <= set(kept)

    @pytest.mark.parametrize("doc", ["README.md", "docs/user-guide.md"])
    def test_docs_name_it(self, doc):
        line = next(
            line
            for line in (_REPO / doc).read_text(encoding="utf-8").splitlines()
            if "**Multi-language**" in line
        )
        missing = [
            m["english"] for m in LOCALE_META.values() if m["english"] not in line
        ]
        assert missing == []

    def test_fits_the_user_column(self):
        limit = User.__table__.c.language.type.length
        assert all(len(code) <= limit for code in SUPPORTED_LOCALES)

    def test_localised_journey_covers_it(self):
        assert sorted(_STRINGS) == sorted(_TRANSLATED)

    @pytest.mark.parametrize("code", _TRANSLATED)
    def test_glossary_covers_it(self, script, code):
        glossary = script("check_glossary")
        assert glossary.missing_words(glossary.load_terms(), code) == []

    def test_can_be_selected(self, client):
        for code in SUPPORTED_LOCALES:
            client.get(f"/set-language/{code}")
            page = client.get("/login", follow_redirects=True)
            assert f'<html lang="{code}"' in page.text


class TestAddLanguageScript:
    @pytest.mark.parametrize(
        ("code", "problem"),
        [
            ("it", None),
            ("pt_BR", None),
            ("fr", "already exists"),
            ("xx", "not a language code"),
            ("not a code", "not a language code"),
            ("pt-BR", "not a language code"),
            ("ar", "right to left"),
            ("zh_Hans_CN", "longer than"),
        ],
    )
    def test_problem_with(self, script, code, problem):
        found = script("add_language").problem_with(code)
        assert found is None if problem is None else problem in found

    def test_max_code_length_is_the_column_length(self, script):
        length = User.__table__.c.language.type.length
        assert script("add_language").MAX_CODE_LENGTH == length

    @pytest.mark.parametrize("code", ["fr", "nl", "sv", "de", "es"])
    def test_menu_entry_matches_the_ones_in_use(self, script, code):
        line = script("add_language").locale_meta_line(code)
        meta = LOCALE_META[code]
        for value in meta.values():
            assert f'"{value}"' in line

    def test_menu_entry_uses_the_code_s_own_region(self, script):
        line = script("add_language").locale_meta_line("pt_BR")
        assert "🇧🇷" in line and '"abbr": "PT"' in line

    def test_main_runs_the_wrapper_then_init(self, script, monkeypatch, capsys):
        module = script("add_language")
        commands = []
        monkeypatch.setattr(
            module.subprocess, "run", lambda cmd, check: commands.append(cmd)
        )
        assert module.main(["it"]) == 0
        assert commands[0][-1].endswith("update_i18n.sh")
        assert commands[1][1] == "init" and commands[1][-1] == "it"
        assert "Italian" in capsys.readouterr().out

        assert module.main(["fr"]) == 1
        assert len(commands) == 2


class TestCheckTranslationsScript:
    @pytest.mark.parametrize(
        ("source", "translation", "problems"),
        [
            ("%(n)s of {max}", "{max} / %(n)s", []),
            ("Hello %(name)s", "Hej", ["missing %(name)s"]),
            (
                "Hello %(name)s",
                "Hej %(namn)s",
                ["missing %(name)s", "unknown %(namn)s"],
            ),
            ("%(got).1f h", "%(got)s h", ["missing %(got).1f", "unknown %(got)s"]),
            ("at {time}", "kl. {tid}", ["missing {time}", "unknown {tid}"]),
            ("x __DENSITY__", "x", ["missing __DENSITY__"]),
            ("100%% sure", "100%% säker", []),
            ("untranslated %(n)s", "", []),
        ],
    )
    def test_placeholders(self, script, source, translation, problems):
        entry = polib.POEntry(msgid=source, msgstr=translation)
        assert script("check_translations").placeholder_problems(entry) == problems

    def test_plural_may_leave_the_count_out(self, script):
        check = script("check_translations").placeholder_problems
        entry = polib.POEntry(
            msgid="one flight on %(reg)s",
            msgid_plural="%(n)s flights on %(reg)s",
            msgstr_plural={0: "en flygning med %(reg)s", 1: "%(n)s flygningar"},
        )
        assert check(entry) == ["missing %(reg)s (plural form 1)"]

    @pytest.mark.parametrize(("offered", "code"), [(["en"], 0), (["en", "sv"], 1)])
    def test_only_an_offered_language_must_be_complete(
        self, script, monkeypatch, tmp_path, capsys, offered, code
    ):
        self._catalog(tmp_path, 'msgid "Aircraft type"\nmsgstr ""\n')
        assert self._run(script, monkeypatch, tmp_path, offered) == code
        out = capsys.readouterr().out
        assert ("in progress" in out) == (code == 0)

    def test_broken_placeholder_fails_even_in_progress(
        self, script, monkeypatch, tmp_path, capsys
    ):
        self._catalog(tmp_path, 'msgid "%(reg)s saved."\nmsgstr "Sparat."\n')
        assert self._run(script, monkeypatch, tmp_path, ["en"]) == 1
        assert "missing %(reg)s" in capsys.readouterr().out

    @staticmethod
    def _catalog(root, entries):
        path = root / "sv" / "LC_MESSAGES" / "messages.po"
        path.parent.mkdir(parents=True)
        path.write_text(
            'msgid ""\nmsgstr ""\n"Content-Type: text/plain; charset=utf-8\\n"\n\n'
            + entries,
            encoding="utf-8",
        )

    @staticmethod
    def _run(script, monkeypatch, root, offered):
        """main() on a small catalog, without the real extraction."""
        module = script("check_translations")
        monkeypatch.setattr(module, "TRANSLATIONS", root)
        monkeypatch.setattr(module, "supported_locales", lambda: offered)
        monkeypatch.setattr(module.subprocess, "run", lambda *a, **k: None)
        return module.main()


class TestMarkup:
    @pytest.mark.parametrize(
        ("source", "translation", "ok"),
        [
            ("Open <strong>Config</strong>", "Öppna <strong>Konfig</strong>", True),
            ("Fuel < 20 L", "Bränsle < 20 L", True),
            ("Save", "Spara", True),
            ("untranslated <b>x</b>", "", True),
            ("Save", 'Spara <a href="https://example.com">här</a>', False),
            ("Save", "Spara <img src=x onerror=alert(1)", False),
            ("Open <strong>Config</strong>", "Öppna Konfig", False),
            ('<a href="/a">x</a>', '<a href="/b">x</a>', False),
            ("<b>x</b>", '<b onclick="y()">x</b>', False),
        ],
    )
    def test_html_must_match_the_source(self, script, source, translation, ok):
        problems = script("check_translations").markup_problems
        assert problems(polib.POEntry(msgid=source, msgstr=translation)) == (
            [] if ok else ["HTML tags differ from the source"]
        )
        plural = polib.POEntry(
            msgid=source,
            msgid_plural=source,
            msgstr_plural={0: source, 1: translation},
        )
        assert problems(plural) == (
            [] if ok else ["HTML tags differ from the source (plural form 1)"]
        )


_TERMS = [
    {"en": ["snag"], "meaning": "defect", "sv": ["anmärkning"]},
    {"en": ["grounding snag"], "meaning": "forbids", "sv": ["flygstoppande"]},
    {"en": ["reservation", "booking"], "meaning": "booked", "sv": ["bokning"]},
]


class TestGlossaryScript:
    def test_longest_name_wins_and_plurals_count(self, script):
        used = script("check_glossary").terms_used
        assert used(_TERMS, "Open Snags") == [_TERMS[0]]
        assert used(_TERMS, "Grounding snag reported") == [_TERMS[1]]
        assert used(_TERMS, "Snagging, pre-booking") == []
        assert used(_TERMS, "%(snag)s {snag} snag@example.com") == []

    def test_deviations(self, script):
        catalog = polib.POFile()
        catalog.append(polib.POEntry(msgid="Snags", msgstr="Anmärkningar"))
        catalog.append(polib.POEntry(msgid="New booking", msgstr="Ny reservation"))
        catalog.append(polib.POEntry(msgid="Snag", msgstr=""))
        catalog.append(polib.POEntry(msgid="Old snag", msgstr="Fel", obsolete=True))
        found = script("check_glossary").deviations(_TERMS, "sv", catalog)
        assert [source for _term, source, _translation in found] == ["New booking"]

    def test_missing_word_fails(self, script, monkeypatch, capsys):
        module = script("check_glossary")
        assert module.main(["sv"]) == 0
        assert module.main(["xx"]) == 1
        assert "xx: no agreed word for: aircraft logbook" in capsys.readouterr().out

    def test_csv_for_weblate(self, script, tmp_path):
        path = tmp_path / "sv.csv"
        assert script("check_glossary").main(["sv", "--csv", str(path)]) == 0
        with path.open(encoding="utf-8", newline="") as f:
            rows = {row["source"]: row["target"] for row in csv.DictReader(f)}
        assert rows["pilot logbook"] == "flygdagbok"
        assert rows["booking"] == rows["reservation"] == "bokning"

    def test_names_are_unique(self, script):
        names = [n for t in script("check_glossary").load_terms() for n in t["en"]]
        assert len(names) == len(set(names))
