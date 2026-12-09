"""An uploaded PDF's type and validity dates read from its text (#650).

Synthetic documents only: made-up insurers, registrations and dates."""

import io
from datetime import date

import pytest
from models import DocCategory, DocType, Document  # pyright: ignore[reportMissingImports]
from services import document_detect as dd  # pyright: ignore[reportMissingImports]

from tests.test_documents import _add_aircraft, _create_user_and_tenant, _login


def _pdf(*lines: str) -> bytes:
    """A one-page PDF whose text layer holds these lines."""
    text = " ".join(
        f"({line.replace('(', '').replace(')', '')}) Tj 0 -14 Td" for line in lines
    )
    stream = f"BT /F1 11 Tf 50 750 Td {text} ET".encode("latin-1")
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        (
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] "
            b"/Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>"
        ),
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream",
    ]
    out = io.BytesIO(b"%PDF-1.4\n")
    offsets = []
    for number, body in enumerate(objects, start=1):
        offsets.append(out.tell())
        out.write(b"%d 0 obj\n" % number + body + b"\nendobj\n")
    xref = out.tell()
    out.write(b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1))
    for offset in offsets:
        out.write(b"%010d 00000 n \n" % offset)
    out.write(
        b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n"
        % (len(objects) + 1, xref)
    )
    return out.getvalue()


INSURANCE = _pdf(
    "Date : 04/11/2026",
    "INSURANCE CERTIFICATE",
    "Period From : 25/12/2026 To 24/03/2027",
    "Registration Marks: OO-QXA",
)


class TestSuggest:
    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            (
                "INSURANCE CERTIFICATE Period From : 25/12/2026 To  24/03/2027",
                (DocType.INSURANCE_CERT, date(2026, 12, 25), date(2027, 3, 24)),
            ),
            (
                "Attestation d’assurance du 25.12.26 au 24.03.27",
                (DocType.INSURANCE_CERT, date(2026, 12, 25), date(2027, 3, 24)),
            ),
            (
                "Verzekeringsattest geldig van 2026-12-25 tot 2027-03-24",
                (DocType.INSURANCE_CERT, date(2026, 12, 25), date(2027, 3, 24)),
            ),
            (
                "EASA Form 15b AIRWORTHINESS REVIEW CERTIFICATE Expiry date: 31/05/2027",
                (DocType.ARC, None, date(2027, 5, 31)),
            ),
            # A period backwards or a date that doesn't exist: not taken.
            (
                "Insurance certificate from 24/03/2027 to 25/12/2026",
                (DocType.INSURANCE_CERT, None, None),
            ),
            ("valid until 31/02/2027", (None, None, None)),
            ("Invoice 2026-118 dated 01/02/2026", (None, None, None)),
        ],
    )
    def test_type_and_dates(self, text, expected):
        found = dd.suggest(text)
        assert (found.doc_type, found.valid_from, found.valid_until) == expected

    def test_an_empty_suggestion_is_false(self):
        assert not dd.Suggestion()
        assert dd.Suggestion(valid_until=date(2027, 1, 1))


class TestPdfText:
    def test_reads_the_text_layer(self):
        found = dd.suggest_for_pdf(INSURANCE)
        assert found == dd.Suggestion(
            DocType.INSURANCE_CERT, date(2026, 12, 25), date(2027, 3, 24)
        )

    def test_a_damaged_file_or_one_without_text_gives_nothing(self):
        assert dd.pdf_text(b"%PDF-1.4 not really") == ""
        assert dd.suggest_for_pdf(b"not a pdf at all") == dd.Suggestion()
        assert dd.suggest_for_pdf(_pdf()) == dd.Suggestion()


def _upload(client, ac_id, filename, data, **fields):
    return client.post(
        f"/aircraft/{ac_id}/documents/upload",
        data={"file": (io.BytesIO(data), filename), **fields},
        content_type="multipart/form-data",
        follow_redirects=True,
    )


class TestUploadReadsThePdf:
    @pytest.fixture
    def aircraft(self, app, client, tmp_path):
        _uid, tid = _create_user_and_tenant(app)
        ac_id = _add_aircraft(app, tid)
        _login(app, client)
        app.config["UPLOAD_FOLDER"] = str(tmp_path)
        return ac_id

    def _doc(self, app):
        with app.app_context():
            doc = Document.query.order_by(Document.id.desc()).first()
            return doc.doc_type, doc.category, doc.valid_from, doc.valid_until

    def test_type_category_and_dates_are_filled_in(self, app, client, aircraft):
        rv = _upload(client, aircraft, "certificate.pdf", INSURANCE)
        assert "Read from the PDF: Insurance Certificate" in rv.text
        assert self._doc(app) == (
            DocType.INSURANCE_CERT,
            DocCategory.INSURANCE,
            date(2026, 12, 25),
            date(2027, 3, 24),
        )

    def test_what_the_user_chose_is_kept(self, app, client, aircraft):
        _upload(
            client,
            aircraft,
            "certificate.pdf",
            INSURANCE,
            doc_type=DocType.INSURANCE_CERT,
            valid_until="2027-04-30",
        )
        assert self._doc(app)[2:] == (date(2026, 12, 25), date(2027, 4, 30))

    def test_dates_of_another_type_of_document_are_not_taken(
        self, app, client, aircraft
    ):
        rv = _upload(client, aircraft, "c.pdf", INSURANCE, doc_type=DocType.ARC)
        assert "Read from the PDF" not in rv.text
        assert self._doc(app)[2:] == (None, None)

    def test_nothing_read_from_other_files(self, app, client, aircraft):
        rv = _upload(client, aircraft, "notes.txt", b"INSURANCE CERTIFICATE")
        assert "Read from the PDF" not in rv.text
        assert self._doc(app) == (None, None, None, None)


class TestCertificateUploadReadsItsDates:
    @pytest.fixture
    def aircraft(self, app, client, tmp_path):
        _uid, tid = _create_user_and_tenant(app)
        ac_id = _add_aircraft(app, tid)
        _login(app, client)
        app.config["UPLOAD_FOLDER"] = str(tmp_path)
        return ac_id

    def _post(self, client, ac_id, data, **fields):
        return client.post(
            f"/aircraft/{ac_id}/insurance-cert/upload",
            data={"file": (io.BytesIO(data), "cert.pdf"), **fields},
            content_type="multipart/form-data",
            follow_redirects=True,
        )

    def test_an_empty_expiry_date_is_read_from_the_pdf(self, app, client, aircraft):
        rv = self._post(client, aircraft, INSURANCE)
        assert "Read from the PDF" in rv.text
        with app.app_context():
            doc = Document.query.one()
            assert (doc.valid_from, doc.valid_until) == (
                date(2026, 12, 25),
                date(2027, 3, 24),
            )

    def test_without_a_date_given_or_read_it_says_to_set_one(
        self, app, client, aircraft
    ):
        rv = self._post(client, aircraft, _pdf("Some letter"))
        assert "No expiry date was given or could be read" in rv.text
        with app.app_context():
            assert Document.query.one().valid_until is None
