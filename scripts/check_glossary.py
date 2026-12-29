#!/usr/bin/env python3
"""
Compare translations with the agreed words in docs/translation-glossary.toml.

Lists every string whose English uses a glossary term but whose translation
uses none of the agreed words. Advisory: a good translation may leave a term
out or rephrase it, so read the list instead of forcing the word in. The exit
code is 1 only when the glossary itself lacks a word for the language.

Usage:
    .venv/bin/python scripts/check_glossary.py            # every catalog
    .venv/bin/python scripts/check_glossary.py sv
    .venv/bin/python scripts/check_glossary.py sv --csv sv.csv
        (the terms as CSV, to upload to Weblate's glossary)
"""

import argparse
import csv
import pathlib
import re
import sys
import tomllib
from typing import Any

import polib  # type: ignore[import-untyped]
from i18n_locales import REPO, catalog_languages, catalog_path

# Not words to translate: %(owner)s, {owner}, owner@example.com.
_NOT_TEXT = re.compile(r"%\(\w+\)|\{\w+\}|\S+@\S+")

GLOSSARY = REPO / "docs" / "translation-glossary.toml"
Term = dict[str, Any]


def load_terms(path: pathlib.Path = GLOSSARY) -> list[Term]:
    return list(tomllib.loads(path.read_text(encoding="utf-8"))["term"])


def missing_words(terms: list[Term], lang: str) -> list[str]:
    """The terms without an agreed word in this language."""
    return [term["en"][0] for term in terms if not term.get(lang)]


def terms_used(terms: list[Term], text: str) -> list[Term]:
    """The terms in an English text; the longest name wins, so "grounding
    snag" isn't counted as "snag" too."""
    names = sorted(
        ((name, term) for term in terms for name in term["en"]),
        key=lambda pair: -len(pair[0]),
    )
    text = _NOT_TEXT.sub("\0", text)
    used: list[Term] = []
    for name, term in names:
        text, count = re.subn(
            rf"(?<![\w-]){re.escape(name)}(?:s|es)?(?![\w-])",
            "\0",
            text,
            flags=re.IGNORECASE,
        )
        if count and term not in used:
            used.append(term)
    return used


def deviations(
    terms: list[Term], lang: str, catalog: polib.POFile
) -> list[tuple[Term, str, str]]:
    """(term, English, translation) where no agreed word is used."""
    found = []
    for entry in catalog:
        if entry.obsolete:
            continue
        source = entry.msgid_plural or entry.msgid
        translation = " / ".join(entry.msgstr_plural.values()) or entry.msgstr
        if not translation:
            continue
        for term in terms_used(terms, source):
            words = term.get(lang, [])
            if words and not any(w.casefold() in translation.casefold() for w in words):
                found.append((term, source, translation))
    return found


def write_csv(terms: list[Term], lang: str, path: pathlib.Path) -> None:
    with path.open("w", encoding="utf-8", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(["source", "target", "explanation"])
        for term in terms:
            if term.get(lang):
                for name in term["en"]:
                    writer.writerow([name, term[lang][0], term["meaning"]])


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.strip().splitlines()[0])
    parser.add_argument("lang", nargs="?", help="only this language")
    parser.add_argument("--csv", type=pathlib.Path, help="write the terms to this file")
    args = parser.parse_args(argv)
    if args.csv and not args.lang:
        parser.error("--csv needs a language")

    terms = load_terms()
    status = 0
    for lang in [args.lang] if args.lang else catalog_languages():
        if missing := missing_words(terms, lang):
            print(f"[glossary] {lang}: no agreed word for: {', '.join(missing)}")
            status = 1
        if catalog_path(lang).exists():
            catalog = polib.pofile(str(catalog_path(lang)))
            found = deviations(terms, lang, catalog)
            print(f"[glossary] {lang}: {len(found)} translation(s) to look at.")
            for term, source, translation in found:
                print(f"  {term['en'][0]} → {term[lang][0]}")
                print(f"    {source!r}\n    {translation!r}")
    if args.csv:
        write_csv(terms, args.lang, args.csv)
        print(f"[glossary] {len(terms)} terms written to {args.csv}")
    return status


if __name__ == "__main__":
    sys.exit(main())
