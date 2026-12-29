"""What a pull request from Weblate may change to merge without a review."""

import importlib
from pathlib import Path

import pytest  # pyright: ignore[reportMissingImports]

_REPO = Path(__file__).resolve().parents[1]
_SV = "app/translations/sv/LC_MESSAGES/messages.po"
_HEADER = (
    'msgid ""\nmsgstr ""\n'
    '"Content-Type: text/plain; charset=utf-8\\n"\n'
    '"Plural-Forms: nplurals=2; plural=(n != 1);\\n"\n'
    '"Last-Translator: {translator}\\n"\n\n'
)
_BEFORE = (
    _HEADER.format(translator="A")
    + 'msgid "Aircraft type"\nmsgstr "Typ"\n\n'
    + 'msgid "one flight"\nmsgid_plural "%(n)s flights"\n'
    + 'msgstr[0] "en flygning"\nmsgstr[1] "%(n)s flygningar"\n'
)


@pytest.fixture
def check(monkeypatch):
    monkeypatch.syspath_prepend(str(_REPO / "scripts"))
    return importlib.import_module("check_weblate_pr")


@pytest.fixture
def run(check, tmp_path, capsys):
    """Run the script on {path: (text before, text after)}; None: no file."""

    def _run(files):
        for name, texts in files.items():
            for side, text in zip(("before", "after"), texts, strict=True):
                if text is not None:
                    path = tmp_path / side / name
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_text(text, encoding="utf-8")
        listing = tmp_path / "changed.txt"
        listing.write_text("".join(f"{name}\n" for name in files), encoding="utf-8")
        code = check.main(
            [str(tmp_path / "before"), str(tmp_path / "after"), str(listing)]
        )
        return code, capsys.readouterr().out

    return _run


class TestWeblatePullRequest:
    def test_translations_alone_may_merge(self, run):
        after = _BEFORE.replace('"Typ"', '"Flygplanstyp"').replace(
            "Last-Translator: A", "Last-Translator: B"
        )
        assert run({_SV: (_BEFORE, after)}) == (0, "")

    def test_the_plural_rule_as_weblate_spells_it(self, run):
        after = _BEFORE.replace("plural=(n != 1);", "plural=n != 1;")
        assert after != _BEFORE
        assert run({_SV: (_BEFORE, after)}) == (0, "")

    @pytest.mark.parametrize(
        ("old", "new", "problem"),
        [
            ('msgid "Aircraft type"', 'msgid "Type"', "the English strings changed"),
            (
                'msgid "Aircraft type"\nmsgstr "Typ"\n',
                "",
                "the English strings changed",
            ),
            ("%(n)s flights", "%(n)s trips", "the English strings changed"),
            ("(n != 1)", "0", "the Plural-Forms header changed"),
            ("(n != 1)", "n > 1", "the Plural-Forms header changed"),
            ("nplurals=2", "nplurals=3", "the Plural-Forms header changed"),
            ("utf-8", "latin-1", "the Content-Type header changed"),
            ('msgstr "Typ"', "Typ", "can't be read as a translation catalog"),
        ],
    )
    def test_other_changes_in_a_catalog_wait(self, run, old, new, problem):
        assert old in _BEFORE
        code, out = run({_SV: (_BEFORE, _BEFORE.replace(old, new))})
        assert code == 1
        assert f"{_SV}: {problem}" in out

    @pytest.mark.parametrize(
        ("path", "texts", "problem"),
        [
            ("app/init.py", ("a", "b"), "not a translation catalog"),
            (".github/workflows/ci.yml", ("a", "b"), "not a translation catalog"),
            (f"x/{_SV}", (_BEFORE, _BEFORE), "not a translation catalog"),
            (_SV.replace("sv", "de"), (None, _BEFORE), "a new language"),
            (_SV.replace("sv", "nl"), (_BEFORE, None), "deleted"),
        ],
    )
    def test_any_other_file_waits(self, run, path, texts, problem):
        code, out = run({_SV: (_BEFORE, _BEFORE), path: texts})
        assert (code, out) == (1, f"- {path}: {problem}\n")

    def test_no_changed_file_waits(self, run):
        assert run({})[0] == 1
