#!/usr/bin/env python3
"""Decide whether a pull request opened by Weblate may merge by itself.

    check_weblate_pr.py <before> <after> <changed-files>

<before> and <after> are folders holding the pull request's changed files as
they are on main and in the pull request; <changed-files> lists their paths,
one per line. Exit 0: only translations changed. Exit 1: something else did,
listed on stdout; the pull request then waits for a maintainer.

Run by .github/workflows/weblate-auto-merge.yml from main, never from the
pull request, whose files are only read. What a translation may contain
(placeholders, HTML tags) and completeness are checked by
check_translations.py in the pull request's own CI, which is required to merge.
"""

import collections
import pathlib
import re
import sys

import polib

_CATALOG = re.compile(r"app/translations/[A-Za-z_]+/LC_MESSAGES/messages\.po")
# Headers that change how a catalog is read; the others are only information.
_FIXED_HEADERS = ("Content-Type", "Content-Transfer-Encoding", "Plural-Forms")


def _sources(catalog: polib.POFile) -> collections.Counter[tuple[str | None, ...]]:
    return collections.Counter(
        (e.msgctxt, e.msgid, e.msgid_plural) for e in catalog if not e.obsolete
    )


def _header(catalog: polib.POFile, name: str) -> str | None:
    """A header, with the plural rule spelled one way: Weblate writes
    "plural=n > 1;" where Babel writes "plural=(n > 1);"."""
    value = catalog.metadata.get(name)
    if value is None or name != "Plural-Forms":
        return value
    value = "".join(value.split()).rstrip(";")
    return re.sub(r"plural=\(([^()]*)\)$", r"plural=\1", value)


def catalog_problems(before: str, after: str) -> list[str]:
    """What changed in a catalog (given as text) besides its translations."""
    try:
        old, new = polib.pofile(before), polib.pofile(after)
    except (OSError, ValueError):
        return ["can't be read as a translation catalog"]
    problems = []
    if _sources(old) != _sources(new):
        problems.append("the English strings changed")
    for header in _FIXED_HEADERS:
        if _header(old, header) != _header(new, header):
            problems.append(f"the {header} header changed")
    return problems


def problems(
    before: pathlib.Path, after: pathlib.Path, changed: list[str]
) -> list[str]:
    if not changed:
        return ["no changed file found"]
    found = []
    for name in changed:
        if not _CATALOG.fullmatch(name):
            found.append(f"{name}: not a translation catalog")
        elif not (before / name).is_file():
            found.append(f"{name}: a new language")
        elif not (after / name).is_file():
            found.append(f"{name}: deleted")
        else:
            found += [
                f"{name}: {problem}"
                for problem in catalog_problems(
                    (before / name).read_text(encoding="utf-8"),
                    (after / name).read_text(encoding="utf-8"),
                )
            ]
    return found


def main(args: list[str]) -> int:
    before, after, listing = map(pathlib.Path, args)
    changed = listing.read_text(encoding="utf-8").splitlines()
    found = problems(before, after, changed)
    for problem in found:
        print(f"- {problem}")
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
