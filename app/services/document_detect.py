"""Suggest an uploaded PDF's document type and validity dates (#650).

An insurer's certificate or an ARC is usually a PDF with a text layer: its
text names what it is ("INSURANCE CERTIFICATE", "Airworthiness Review
Certificate") and the period it covers ("Period From : 25/12/2026 To
24/03/2027", "du … au …", "valid until …"). Reading the first pages is
enough to fill in what the user would otherwise type; they check it.

Text only: a scan without a text layer gives nothing, and the document is
saved as uploaded. Nothing here raises on a bad file.
"""

import io
import re
from dataclasses import dataclass
from datetime import date

from models import DocType  # pyright: ignore[reportMissingImports]

_MAX_PAGES = 3  # the title and the period are on the first page
_MAX_TEXT = 20_000  # characters looked at, whatever the PDF holds

# What each document type says it is, in the languages logbooks and
# insurers in the hangars' countries use (lower case, single spaces).
_TYPE_WORDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    (
        DocType.ARC,
        (
            "airworthiness review certificate",
            "certificat d'examen de navigabilité",
            "certificat d’examen de navigabilité",
            "bewijs van herbeoordeling van de luchtwaardigheid",
            "easa form 15",
        ),
    ),
    (
        DocType.INSURANCE_CERT,
        (
            "insurance certificate",
            "certificate of insurance",
            "attestation d'assurance",
            "attestation d’assurance",
            "certificat d'assurance",
            "certificat d’assurance",
            "verzekeringsattest",
            "verzekeringsbewijs",
            "verzekeringscertificaat",
        ),
    ),
)

# A date as written on such documents: 25/12/2026, 25.12.26, 25-12-2026 or
# 2026-12-25. Fixed-width digit groups only (no nested or adjacent
# unbounded quantifiers on uploaded text).
_DATE = r"(\d{1,2}[/.-]\d{1,2}[/.-]\d{2}(?:\d{2})?|\d{4}-\d{2}-\d{2})"
# "From … To …" in a period, after the text's whitespace is collapsed.
_PERIOD = re.compile(
    rf"\b(?:from|du|van|vanaf|valid from|valable du):? {_DATE} "
    rf"(?:to|au|tot|until|jusqu'au|jusqu’au|t/m|-|–):? {_DATE}",
    re.IGNORECASE,
)
# An end date alone (an ARC gives the date it expires).
_UNTIL = re.compile(
    rf"\b(?:valid until|expiry date|expires on|expiry|date d'expiration|"
    rf"date d’expiration|valable jusqu'au|valable jusqu’au|geldig tot|"
    rf"vervaldatum):? {_DATE}",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class Suggestion:
    """What the text says, each part None when it doesn't say it."""

    doc_type: str | None = None
    valid_from: date | None = None
    valid_until: date | None = None

    def __bool__(self) -> bool:
        return any((self.doc_type, self.valid_from, self.valid_until))


def pdf_text(data: bytes) -> str:
    """The text of a PDF's first pages, whitespace collapsed; "" when it has
    none or can't be read."""
    from pypdf import PdfReader
    from pypdf.errors import PyPdfError

    try:
        reader = PdfReader(io.BytesIO(data))
        parts = [page.extract_text() or "" for page in list(reader.pages)[:_MAX_PAGES]]
    except (PyPdfError, ValueError, TypeError, KeyError, OSError):
        return ""
    return _normalise(" ".join(parts))


def _normalise(text: str) -> str:
    text = " ".join(text.split())[:_MAX_TEXT]
    return text.replace(" :", ":")


def _parse_date(value: str) -> date | None:
    """dd/mm/yy(yy) as written in Europe, or ISO yyyy-mm-dd."""
    parts = re.split(r"[/.-]", value)
    try:
        if len(parts[0]) == 4:
            year, month, day = (int(p) for p in parts)
        else:
            day, month, year = (int(p) for p in parts)
            if year < 100:
                year += 2000
        return date(year, month, day)
    except ValueError:
        return None


def suggest(text: str) -> Suggestion:
    """The document type and validity dates a document's text gives."""
    text = _normalise(text)
    lower = text.lower()
    doc_type = next(
        (kind for kind, words in _TYPE_WORDS if any(w in lower for w in words)),
        None,
    )
    valid_from = valid_until = None
    period = _PERIOD.search(text)
    if period:
        start, end = _parse_date(period.group(1)), _parse_date(period.group(2))
        if start and end and start <= end:
            valid_from, valid_until = start, end
    if valid_until is None and (until := _UNTIL.search(text)):
        valid_until = _parse_date(until.group(1))
    return Suggestion(doc_type, valid_from, valid_until)


def suggest_for_pdf(data: bytes) -> Suggestion:
    """suggest() for a PDF file's bytes; nothing for one without text."""
    text = pdf_text(data)
    return suggest(text) if text else Suggestion()
