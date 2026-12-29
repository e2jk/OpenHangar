#!/usr/bin/env python3
"""
Verify all .po catalogs are complete: no untranslated or fuzzy entries, and
no translation that lost or altered a placeholder or an HTML tag.

A language still being translated (a catalog whose code isn't in
SUPPORTED_LOCALES, see i18n_locales.py) only has its progress reported: its
missing strings don't fail the check. A broken placeholder or tag always does.

Simulates what update_i18n.sh does (extract + update with identical flags)
on a temporary copy of each .po file, so the working tree is never modified.
Called by both the pre-push hook and CI to guarantee identical behaviour.

Exit 0 — all catalogs are clean.
Exit 1 — problems found; details printed to stdout.
"""

import pathlib
import re
import shutil
import subprocess
import sys
import tempfile

import polib  # type: ignore[import-untyped]
from i18n_locales import catalog_languages, supported_locales

REPO = pathlib.Path(__file__).resolve().parent.parent
PYBABEL = str(REPO / ".venv/bin/pybabel")
TRANSLATIONS = REPO / "app/translations"
BABEL_CFG = str(REPO / "babel.cfg")


# %(name)s (filled in by gettext), {name} (filled in by JavaScript) and
# __NAME__ (replaced by a script).
_PLACEHOLDER = re.compile(r"%\(\w+\)[-+ #0]*[\d.]*[a-z]|\{\w+\}|__[A-Z]+__")


def placeholder_problems(entry: polib.POEntry) -> list[str]:
    """What is wrong with the placeholders of a translated entry."""

    def names(text: str) -> set[str]:
        return set(_PLACEHOLDER.findall(text))

    if not entry.msgid_plural:
        forms = {"": (entry.msgstr, names(entry.msgid), names(entry.msgid))}
    else:
        # A plural form may say the count in words ("one flight"), so only
        # the placeholders both source forms share are required.
        required = names(entry.msgid) & names(entry.msgid_plural)
        allowed = names(entry.msgid) | names(entry.msgid_plural)
        forms = {
            f" (plural form {i})": (text, required, allowed)
            for i, text in entry.msgstr_plural.items()
        }
    problems = []
    for where, (text, required, allowed) in forms.items():
        if not text:
            continue
        if missing := required - names(text):
            problems.append(f"missing {', '.join(sorted(missing))}{where}")
        if unknown := names(text) - allowed:
            problems.append(f"unknown {', '.join(sorted(unknown))}{where}")
    return problems


# An HTML tag with its attributes: some strings are shown as HTML, so a
# translation may only contain the tags of its source, unchanged.
_TAG = re.compile(r"<[^<>]*>")


def markup_problems(entry: polib.POEntry) -> list[str]:
    """How the HTML of a translated entry differs from its source's."""

    def markup(text: str) -> tuple[list[str], int, int]:
        # The brackets are counted too: a browser also reads an unclosed tag.
        return sorted(_TAG.findall(text)), text.count("<"), text.count(">")

    if not entry.msgid_plural:
        forms = {"": (entry.msgstr, [entry.msgid])}
    else:
        forms = {
            f" (plural form {i})": (text, [entry.msgid, entry.msgid_plural])
            for i, text in entry.msgstr_plural.items()
        }
    return [
        f"HTML tags differ from the source{where}"
        for where, (text, sources) in forms.items()
        if text and markup(text) not in [markup(source) for source in sources]
    ]


def _color(text: str, code: str) -> str:
    """Wrap text in an ANSI colour code, but only when writing to a real
    terminal — a CI log or piped/redirected output gets plain text."""
    return f"\033[{code}m{text}\033[0m" if sys.stdout.isatty() else text


def main() -> int:
    with tempfile.NamedTemporaryFile(suffix=".pot", delete=False) as f:
        pot = pathlib.Path(f.name)

    try:
        subprocess.run(
            [
                PYBABEL,
                "extract",
                "--no-wrap",
                "-F",
                BABEL_CFG,
                "-k",
                "_l",
                "-o",
                str(pot),
                str(REPO),
            ],
            check=True,
            capture_output=True,
        )

        fail = False
        offered = supported_locales()
        for lang in catalog_languages(TRANSLATIONS):
            po_src = TRANSLATIONS / lang / "LC_MESSAGES/messages.po"

            with tempfile.TemporaryDirectory() as tmp:
                po_tmp = pathlib.Path(tmp, lang, "LC_MESSAGES", "messages.po")
                po_tmp.parent.mkdir(parents=True)
                shutil.copy(po_src, po_tmp)
                subprocess.run(
                    [
                        PYBABEL,
                        "update",
                        "--no-wrap",
                        "--ignore-obsolete",
                        "--ignore-pot-creation-date",
                        "--no-fuzzy-matching",
                        "-i",
                        str(pot),
                        "-d",
                        tmp,
                        "-l",
                        lang,
                    ],
                    check=True,
                    capture_output=True,
                )
                po_obj = polib.pofile(str(po_tmp))
                untranslated = po_obj.untranslated_entries()
                fuzzy = po_obj.fuzzy_entries()

            broken = [
                (e, problem)
                for e in po_obj
                if not e.obsolete
                for problem in placeholder_problems(e) + markup_problems(e)
            ]
            if broken:
                print(
                    _color(
                        f"[translations] ERROR: {len(broken)} {lang} placeholder"
                        " or HTML problem(s) — copy them exactly from the source.",
                        "31",
                    )
                )
                for e, problem in broken[:10]:
                    print(f"  {e.msgid!r}: {problem}")
                fail = True

            if lang not in offered:
                print(
                    f"[translations] {lang}: in progress, {po_obj.percent_translated()}%"
                    f" translated ({len(untranslated)} missing, {len(fuzzy)} to review)"
                    " — not offered to users yet, so not blocking."
                )
                continue

            if untranslated:
                print(
                    _color(
                        f"[translations] ERROR: {len(untranslated)} untranslated {lang} string(s)"
                        " — translate and commit messages.po before pushing.",
                        "31",
                    )
                )
                for e in untranslated[:10]:
                    print(f"  {e.msgid!r}")
                fail = True

            if fuzzy:
                print(
                    _color(
                        f"[translations] ERROR: {len(fuzzy)} fuzzy {lang} string(s)"
                        " — review, translate, and remove #, fuzzy markers before pushing.",
                        "31",
                    )
                )
                for e in fuzzy[:10]:
                    print(f"  {e.msgid!r}")
                fail = True

        if fail:
            return 1
        print(_color("[translations] OK — every offered language is complete.", "32"))
        return 0

    finally:
        pot.unlink(missing_ok=True)


if __name__ == "__main__":
    sys.exit(main())
