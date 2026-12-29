"""Which languages the app offers, and which are still being translated.

SUPPORTED_LOCALES (app/init.py) is the only switch. A catalog under
app/translations/ whose code isn't in it is a translation in progress: users
can't select it, and its missing strings don't block anything.
"""

import ast
import pathlib
import re

REPO = pathlib.Path(__file__).resolve().parent.parent
TRANSLATIONS = REPO / "app" / "translations"
SOURCE_LOCALE = "en"


def supported_locales() -> list[str]:
    """SUPPORTED_LOCALES, read without importing the app and its dependencies."""
    source = (REPO / "app" / "init.py").read_text(encoding="utf-8")
    match = re.search(
        r"^SUPPORTED_LOCALES\s*=\s*(\[.*?\])", source, re.MULTILINE | re.DOTALL
    )
    if not match:
        raise RuntimeError("Could not find SUPPORTED_LOCALES in app/init.py")
    return list(ast.literal_eval(match.group(1)))


def catalog_path(lang: str, root: pathlib.Path = TRANSLATIONS) -> pathlib.Path:
    return root / lang / "LC_MESSAGES" / "messages.po"


def catalog_languages(root: pathlib.Path = TRANSLATIONS) -> list[str]:
    """Every language with a catalog, offered to users or not."""
    return sorted(p.name for p in root.iterdir() if catalog_path(p.name, root).exists())
