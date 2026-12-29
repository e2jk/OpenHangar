#!/usr/bin/env python3
"""
Start the translation of a new language.

Creates app/translations/<code>/LC_MESSAGES/messages.po with every source
string, untranslated. The language stays "in progress" (not selectable, not
blocking CI) until its code is added to SUPPORTED_LOCALES in app/init.py; the
printed steps, and docs/dev-i18n.md, say what that takes.

Usage:
    .venv/bin/python scripts/add_language.py sv
"""

import argparse
import subprocess
import sys

from babel import Locale, UnknownLocaleError
from babel.core import get_global
from i18n_locales import REPO, TRANSLATIONS, catalog_path

# User.language is a String(8) column.
MAX_CODE_LENGTH = 8


def problem_with(code: str) -> str | None:
    """Why this language can't be added, or None."""
    try:
        locale = Locale.parse(code)
    except (ValueError, UnknownLocaleError):
        return f"{code!r} is not a language code Babel knows (e.g. sv, pt_BR)."
    if str(locale) != code:
        return f"Write the code as {str(locale)!r}, not {code!r}."
    if len(code) > MAX_CODE_LENGTH:
        return f"{code!r} is longer than the User.language column allows."
    if locale.text_direction == "rtl":
        return (
            f"{locale.english_name} is written right to left, which the page "
            "layout doesn't support yet (<html dir>, Bootstrap's RTL stylesheet)."
        )
    if catalog_path(code).exists():
        return f"{catalog_path(code).relative_to(REPO)} already exists."
    return None


def locale_meta_line(code: str) -> str:
    """The LOCALE_META entry to paste in app/init.py."""
    locale = Locale.parse(code)
    likely = get_global("likely_subtags").get(code, "")
    territory = locale.territory or likely.rpartition("_")[2]
    flag = "".join(chr(0x1F1E6 + ord(c) - ord("A")) for c in territory)
    native = locale.get_display_name(code) or code
    native = native[0].upper() + native[1:]
    return (
        f'"{code}": {{"flag": "{flag}", "abbr": "{locale.language.upper()}", '
        f'"native": "{native}", "english": "{locale.english_name}"}},'
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.strip().splitlines()[0])
    parser.add_argument("code", help="language code, e.g. sv or pt_BR")
    code = parser.parse_args(argv).code

    if problem := problem_with(code):
        print(f"ERROR: {problem}", file=sys.stderr)
        return 1

    # The one sanctioned way to extract: also refreshes messages.pot, which
    # the new catalog is made from.
    subprocess.run(["bash", str(REPO / "scripts" / "update_i18n.sh")], check=True)
    subprocess.run(
        [
            str(REPO / ".venv" / "bin" / "pybabel"),
            "init",
            "--no-wrap",
            "-i",
            str(TRANSLATIONS / "messages.pot"),
            "-d",
            str(TRANSLATIONS),
            "-l",
            code,
        ],
        check=True,
    )
    print(
        f"""
Created {catalog_path(code).relative_to(REPO)} (in progress: not selectable yet).

Next (details: docs/dev-i18n.md, "Adding a new language"):
 1. Agree on the key terms: give every term in docs/translation-glossary.toml
    a {code!r} entry. Do this before translating.
 2. Commit the catalog and the glossary; Weblate finds the catalog by itself.
 3. Translate, then check:
      .venv/bin/python scripts/check_translations.py
      .venv/bin/python scripts/check_glossary.py {code}
 4. To offer it to users, add {code!r} to SUPPORTED_LOCALES in app/init.py and
    to LOCALE_META:
      {locale_meta_line(code)}
    then run tests/test_language_support.py: it lists what is still missing."""
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
