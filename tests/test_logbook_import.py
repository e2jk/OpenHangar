"""Tests for Phase 28: pilot logbook import (service layer + routes)."""

import io
import json
import os
import tempfile
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from typing import ClassVar

import pw_hash as _pw_hash  # pyright: ignore[reportMissingImports]
import pytest
from models import (  # pyright: ignore[reportMissingImports]
    Aircraft,
    CrewRole,
    Flight,
    LogbookImportBatch,
    LogbookImportMapping,
    Role,
    Tenant,
    TenantUser,
    User,
    db,
)
from pilots.logbook_import import (  # pyright: ignore[reportMissingImports]
    _EXCEL_PARSE_CACHE_SIZE,
    ParsedFile,
    _alias_mapping,
    _apply_group_labels,
    _assign_pilot_identity,
    _disambiguate,
    _excel_parse_cache,
    _fingerprint,
    _group_labels_from_map,
    _group_labels_heuristic,
    _is_subtotal_row,
    _kwargs_duration,
    _merge_label_map,
    _norm,
    _parse_excel,
    _parse_row_date,
    _score_candidate,
    execute_import,
    find_conflicting_rows,
    format_preview_cell,
    parse_date_value,
    parse_duration_value,
    parse_file,
    parse_time_value,
    plan_bulk_overwrites,
    preview_rows,
    propose_mapping,
    review_values_differ,
    type_hints,
)

# ── Fixtures ──────────────────────────────────────────────────────────────────


def _make_user(email="import@example.com"):
    user = User(
        email=email,
        password_hash=_pw_hash.hash("pw"),
        is_active=True,
    )
    db.session.add(user)
    db.session.flush()
    tenant = Tenant(name="Import Test Hangar")
    db.session.add(tenant)
    db.session.flush()
    db.session.add(TenantUser(user_id=user.id, tenant_id=tenant.id, role=Role.OWNER))
    db.session.commit()
    return user.id


def _login(client, uid):
    with client.session_transaction() as sess:
        sess["user_id"] = uid
        sess["pilot_access"] = True


def _make_parsed_file(cols: list[str], rows: list[list]) -> ParsedFile:
    return ParsedFile(
        norm_cols=cols,
        raw_cols=cols,
        header_row_index=0,
        data_rows=rows,
        fingerprint=_fingerprint(cols),
    )


# ── Service: normalisation & disambiguation ───────────────────────────────────


class TestNormalisation:
    def test_norm_strips_and_lowercases(self):
        assert _norm("  DATE dd/mm/yy  ") == "date dd/mm/yy"

    def test_norm_collapses_whitespace(self):
        assert _norm("AIRCRAFT  TYPE") == "aircraft type"

    def test_disambiguate_unique(self):
        assert _disambiguate(["a", "b", "c"]) == ["a", "b", "c"]

    def test_disambiguate_duplicates(self):
        result = _disambiguate(["time", "time", "night", "night"])
        assert result == ["time", "time_2", "night", "night_2"]

    def test_disambiguate_triple(self):
        result = _disambiguate(["x", "x", "x"])
        assert result == ["x", "x_2", "x_3"]

    def test_fingerprint_deterministic(self):
        cols = ["date", "from", "time", "time_2"]
        assert _fingerprint(cols) == _fingerprint(cols)

    def test_fingerprint_order_sensitive(self):
        assert _fingerprint(["a", "b"]) != _fingerprint(["b", "a"])


# ── Service: date / time / duration parsing ───────────────────────────────────


class TestParsers:
    def test_parse_date_datetime_object(self):
        from datetime import datetime

        assert parse_date_value(datetime(2024, 3, 15)) == date(2024, 3, 15)

    def test_parse_date_european(self):
        assert parse_date_value("15/03/24") == date(2024, 3, 15)
        assert parse_date_value("15/03/2024") == date(2024, 3, 15)

    def test_parse_date_iso(self):
        assert parse_date_value("2024-03-15") == date(2024, 3, 15)

    def test_parse_date_none_on_garbage(self):
        assert parse_date_value("not a date") is None
        assert parse_date_value(None) is None

    def test_parse_time_string(self):
        assert parse_time_value("09:30") == time(9, 30)
        assert parse_time_value("14:05") == time(14, 5)

    def test_parse_time_object(self):
        assert parse_time_value(time(8, 0)) == time(8, 0)

    def test_parse_time_none_on_garbage(self):
        assert parse_time_value("not:time") is None
        assert parse_time_value("") is None

    def test_parse_duration_time_object(self):
        assert parse_duration_value(time(0, 42)) == 0.7
        assert parse_duration_value(time(1, 24)) == 1.4

    def test_parse_duration_hhmm_string(self):
        assert parse_duration_value("1:24") == 1.4
        assert parse_duration_value("0:42") == 0.7

    def test_parse_duration_decimal_string(self):
        assert parse_duration_value("1.5") == 1.5

    def test_parse_duration_float(self):
        assert parse_duration_value(1.5) == 1.5

    def test_parse_duration_timedelta_as_hours(self):
        assert parse_duration_value(timedelta(hours=1, minutes=24)) == 1.4
        assert parse_duration_value(timedelta(minutes=42)) == 0.7
        assert parse_duration_value(timedelta(seconds=-1)) is None

    @pytest.mark.parametrize(
        ("value", "expected"),
        [
            ("1:15", 1.3),
            ("1:45", 1.8),
            ("49:15", 49.3),
            ("1.25", 1.3),
            (1.25, 1.3),
            (time(1, 15), 1.3),
            (time(1, 14, 59), 1.2),
            (datetime(1900, 1, 1, 1, 15), 1.3),
            (timedelta(hours=1, minutes=15), 1.3),
        ],
    )
    def test_parse_duration_rounds_half_up(self, value, expected: float) -> None:
        assert parse_duration_value(value) == expected

    def test_parse_duration_none_on_empty(self):
        assert parse_duration_value("") is None
        assert parse_duration_value(None) is None


# ── Service: header detection & file parsing ──────────────────────────────────


class TestFileParsing:
    def _make_csv(self, rows: list[list]) -> bytes:
        lines = [",".join(str(c) for c in row) for row in rows]
        return "\n".join(lines).encode()

    def test_simple_csv_header_at_row0(self):
        data = self._make_csv(
            [
                ["Date", "From", "To", "Type", "Reg", "PIC"],
                ["15/03/24", "EBNM", "EBAW", "C172", "OO-TST", "Smith"],
            ]
        )
        pf = parse_file(data, "log.csv")
        assert pf.header_row_index == 0
        assert "date" in pf.norm_cols
        assert len(pf.data_rows) == 1

    def test_two_row_header_easa_style(self):
        # Row 0: group headers (non-column names, mostly merged → treated as non-header)
        # Row 1: real column names
        data = self._make_csv(
            [
                ["DEPARTURE & ARRIVAL", "", "", "LANDINGS", "", "AIRCRAFT CATEGORY"],
                ["DATE dd/mm/yy", "FROM", "TO", "DAY", "NIGHT", "SE"],
                ["01/01/24", "EBNM", "EBAW", "1", "0", "0.5"],
            ]
        )
        pf = parse_file(data, "log.csv")
        # Group header row has only a few non-empty cells → may or may not pass threshold
        # The actual column row should be found by row 1 at latest
        assert pf.header_row_index <= 1
        assert any("date" in c for c in pf.norm_cols)

    def test_duplicate_time_columns_disambiguated(self):
        data = self._make_csv(
            [
                ["Date", "From", "Time", "To", "Time", "SE"],
                ["01/01/24", "EBNM", "09:00", "EBAW", "10:30", "1.5"],
            ]
        )
        pf = parse_file(data, "log.csv")
        assert "time" in pf.norm_cols
        assert "time_2" in pf.norm_cols

    def test_no_header_raises(self):
        data = b"1.0,2.0,3.0\n4.0,5.0,6.0\n"
        with pytest.raises(ValueError, match="header"):
            parse_file(data, "log.csv")

    def test_unsupported_extension_raises(self):
        with pytest.raises(ValueError, match="Unsupported"):
            parse_file(b"data", "log.flightlog")


# ── Service: subtotal row detection ──────────────────────────────────────────


class TestExcelParseCache:
    """parse_file caches Excel parses by content hash: the review step
    re-parses the same upload on every click."""

    @staticmethod
    def _xlsx(rows: list[list]) -> bytes:
        import openpyxl  # pyright: ignore[reportMissingImports]

        wb = openpyxl.Workbook()
        ws = wb.active
        ws.append(["Date", "From", "To", "SE"])
        for row in rows:
            ws.append(row)
        buf = io.BytesIO()
        wb.save(buf)
        return buf.getvalue()

    def test_same_content_parsed_once(self, app, monkeypatch):
        calls = []
        real = _parse_excel
        monkeypatch.setattr(
            "pilots.logbook_import._parse_excel",
            lambda d, f: calls.append(f) or real(d, f),
        )
        data = self._xlsx([["01/01/24", "EBAW", "EBNM", "1:00"]])
        with app.test_request_context():
            first = parse_file(data, "log.xlsx")
            second = parse_file(data, "log.xlsx")
            assert calls == ["log.xlsx"]
            assert second.data_rows == first.data_rows
            # Independent copies: mutating one never leaks into the cache.
            second.data_rows.clear()
            assert parse_file(data, "log.xlsx").data_rows == first.data_rows
            # Different content is parsed afresh.
            parse_file(self._xlsx([["02/01/24", "EBAW", "EBNM", "1:00"]]), "log.xlsx")
            assert len(calls) == 2

    def test_least_recently_used_entry_evicted(self, app):
        with app.test_request_context():
            files = [
                self._xlsx([[f"0{d}/01/24", "EBAW", "EBNM", "1:00"]])
                for d in range(1, _EXCEL_PARSE_CACHE_SIZE + 2)
            ]
            for data in files:
                parse_file(data, "log.xlsx")
        assert len(_excel_parse_cache) == _EXCEL_PARSE_CACHE_SIZE
        hashes = {key[0] for key in _excel_parse_cache}
        import hashlib

        assert hashlib.sha256(files[0]).hexdigest() not in hashes
        assert hashlib.sha256(files[-1]).hexdigest() in hashes


class TestSubtotalDetection:
    def test_timedelta_date_is_subtotal(self):
        row = [timedelta(hours=10), "EBNM", "EBAW"]
        assert _is_subtotal_row(row, date_col_idx=0)

    def test_none_date_is_subtotal(self):
        assert _is_subtotal_row([None, "x"], date_col_idx=0)

    def test_total_text_is_subtotal(self):
        assert _is_subtotal_row(["TOTAL", "x"], date_col_idx=0)
        assert _is_subtotal_row(["PAGE TOTAL", "x"], date_col_idx=0)

    def test_valid_date_not_subtotal(self):
        assert not _is_subtotal_row(["15/03/24", "x"], date_col_idx=0)

    def test_none_date_col_idx_never_subtotal(self):
        assert not _is_subtotal_row(["15/03/24", "x"], date_col_idx=None)


# ── Service: alias mapping ────────────────────────────────────────────────────


class TestAliasMapping:
    def test_from_maps_to_departure(self):
        m = _alias_mapping(["from"])
        assert m["from"] == "departure_place"

    def test_to_maps_to_arrival(self):
        m = _alias_mapping(["to"])
        assert m["to"] == "arrival_place"

    def test_time_maps_to_departure(self):
        m = _alias_mapping(["time"])
        assert m["time"] == "departure_time"

    def test_time_2_maps_to_arrival(self):
        m = _alias_mapping(["time_2"])
        assert m["time_2"] == "arrival_time"

    def test_se_maps_to_single_pilot_se(self):
        m = _alias_mapping(["se"])
        assert m["se"] == "single_pilot_se"

    def test_pic_maps_to_function_pic(self):
        m = _alias_mapping(["pic"])
        assert m["pic"] == "function_pic"

    def test_night_first_maps_to_landings_night(self):
        m = _alias_mapping(["day", "night"])
        assert m["day"] == "landings_day"
        assert m["night"] == "landings_night"

    def test_night_second_maps_to_night_time(self):
        m = _alias_mapping(["night", "night_2"])
        assert m["night_2"] == "night_time"

    def test_unknown_column_defaults_to_ignore(self):
        m = _alias_mapping(["no. istr. appr."])
        assert m["no. istr. appr."] == "ignore"

    def test_total_flight_time_maps_to_check(self):
        m = _alias_mapping(["total flight time"])
        assert m["total flight time"] == "total_flight_time_check"


# ── Service: mapping proposal (exact / fuzzy / alias) ────────────────────────


class TestMappingProposal:
    def _make_parsed(self, cols: list[str]) -> ParsedFile:
        return ParsedFile(
            norm_cols=cols,
            raw_cols=cols,
            header_row_index=0,
            data_rows=[],
            fingerprint=_fingerprint(cols),
        )

    def test_exact_match_uses_saved_mapping(self, app):
        cols = ["date", "from", "to", "se"]
        pf = self._make_parsed(cols)

        class FakeMapping:
            source_fingerprint = pf.fingerprint
            column_mapping = json.dumps(
                {
                    "date": "date",
                    "from": "departure_place",
                    "to": "arrival_place",
                    "se": "single_pilot_se",
                }
            )
            source_columns = json.dumps(cols)
            id = 99

        proposal = propose_mapping(pf, [FakeMapping()])
        assert proposal.match_type == "exact"
        assert proposal.mapping["from"] == "departure_place"

    def test_fuzzy_match_applied_above_threshold(self, app):
        saved_cols = ["date", "from", "to", "se", "me", "pic"]
        new_cols = ["date", "from", "to", "se", "me", "pic_name"]  # 5/6 overlap ≈ 83%

        pf = self._make_parsed(new_cols)

        class FakeMapping:
            source_fingerprint = "different_hash"
            column_mapping = json.dumps({c: "ignore" for c in saved_cols})
            source_columns = json.dumps(saved_cols)
            id = 1

        proposal = propose_mapping(pf, [FakeMapping()])
        assert proposal.match_type == "fuzzy"
        assert proposal.fuzzy_score >= 0.6

    def test_no_fuzzy_match_below_threshold(self, app):
        saved_cols = ["x", "y", "z"]
        new_cols = ["date", "from", "to", "se"]

        pf = self._make_parsed(new_cols)

        class FakeMapping:
            source_fingerprint = "different_hash"
            column_mapping = json.dumps({c: "ignore" for c in saved_cols})
            source_columns = json.dumps(saved_cols)
            id = 1

        proposal = propose_mapping(pf, [FakeMapping()])
        assert proposal.match_type == "alias"

    def test_no_saved_mappings_uses_alias(self, app):
        pf = self._make_parsed(["date", "from", "to"])
        proposal = propose_mapping(pf, [])
        assert proposal.match_type == "alias"
        assert proposal.mapping["from"] == "departure_place"


# ── Service: crew-identity assignment ──────────────────────────────────────────


class TestAssignPilotIdentity:
    def test_pic_time_sets_pic_user_id(self):
        kwargs = {"function_pic": 1.0}
        _assign_pilot_identity(kwargs, 42)
        assert kwargs["pic_user_id"] == 42
        assert "second_crew_user_id" not in kwargs

    def test_no_function_breakdown_defaults_to_pic_user_id(self):
        """Legacy imports with no 'Pilot function' column at all keep the
        original single-slot behaviour."""
        kwargs = {}
        _assign_pilot_identity(kwargs, 42)
        assert kwargs["pic_user_id"] == 42
        assert "second_crew_user_id" not in kwargs

    def test_dual_only_sets_second_crew_student(self):
        kwargs = {"function_dual": 1.0, "pic_name": "Instructor Smith"}
        _assign_pilot_identity(kwargs, 42)
        assert "pic_user_id" not in kwargs
        assert kwargs["second_crew_user_id"] == 42
        assert kwargs["second_crew_role"] == CrewRole.STUDENT
        # pic_name (the actual PIC's free-text name) is untouched by identity
        # assignment — it's the caller's responsibility, set before this runs.
        assert kwargs["pic_name"] == "Instructor Smith"

    def test_copilot_only_sets_second_crew_copilot(self):
        kwargs = {"function_copilot": 1.0}
        _assign_pilot_identity(kwargs, 42)
        assert "pic_user_id" not in kwargs
        assert kwargs["second_crew_user_id"] == 42
        assert kwargs["second_crew_role"] == CrewRole.COPILOT

    def test_pic_and_dual_both_present_favours_pic(self):
        kwargs = {"function_pic": 0.5, "function_dual": 0.5}
        _assign_pilot_identity(kwargs, 42)
        assert kwargs["pic_user_id"] == 42
        assert "second_crew_user_id" not in kwargs

    def test_instructor_time_defaults_to_pic_user_id(self):
        """Giving instruction — the instructor is normally the legal PIC."""
        kwargs = {"function_instructor": 1.0}
        _assign_pilot_identity(kwargs, 42)
        assert kwargs["pic_user_id"] == 42


# ── Service: execute_import ───────────────────────────────────────────────────


class TestExecuteImport:
    def _make_parsed(self, rows, cols=None) -> ParsedFile:
        if cols is None:
            cols = ["date", "from", "to", "se", "pic"]
        return ParsedFile(
            norm_cols=cols,
            raw_cols=cols,
            header_row_index=0,
            data_rows=rows,
            fingerprint=_fingerprint(cols),
        )

    def test_basic_import_creates_entries(self, app):
        with app.app_context():
            uid = _make_user("exec1@example.com")
            # Create a placeholder batch id by inserting a real batch
            from datetime import datetime

            batch = LogbookImportBatch(
                pilot_user_id=uid,
                source_filename="test.csv",
                imported_at=datetime.now(UTC),
            )
            db.session.add(batch)
            db.session.flush()
            bid = batch.id

            parsed = self._make_parsed(
                [
                    ["15/03/24", "EBNM", "EBAW", "0.5", "0.5"],
                    ["16/03/24", "EBAW", "EBNM", "0.8", "0.8"],
                ]
            )
            mapping = {
                "date": "date",
                "from": "departure_place",
                "to": "arrival_place",
                "se": "single_pilot_se",
                "pic": "function_pic",
            }
            result = execute_import(parsed, mapping, uid, bid)
            db.session.commit()

            assert result.imported == 2
            assert result.subtotals == 0
            assert result.skipped == []
            entries = Flight.query.filter_by(pic_user_id=uid, import_batch_id=bid).all()
            assert len(entries) == 2
            assert entries[0].source == "import"

    def test_import_maps_pic_name_and_remarks_columns(self, app):
        """pic_name/remarks are legitimate auto-detected CSV column targets
        (e.g. a "PIC name"/"Remarks" header) alongside the more commonly
        exercised place/duration ones."""
        with app.app_context():
            uid = _make_user("exec1b@example.com")
            from datetime import datetime

            batch = LogbookImportBatch(
                pilot_user_id=uid,
                source_filename="test.csv",
                imported_at=datetime.now(UTC),
            )
            db.session.add(batch)
            db.session.flush()
            bid = batch.id

            parsed = self._make_parsed(
                [["15/03/24", "EBNM", "EBAW", "0.5", "0.5", "J. Doe", "Solo flight"]],
                cols=["date", "from", "to", "se", "pic", "pic_col", "notes_col"],
            )
            mapping = {
                "date": "date",
                "from": "departure_place",
                "to": "arrival_place",
                "se": "single_pilot_se",
                "pic": "function_pic",
                "pic_col": "pic_name",
                "notes_col": "remarks",
            }
            result = execute_import(parsed, mapping, uid, bid)
            db.session.commit()

            assert result.imported == 1
            entry = Flight.query.filter_by(pic_user_id=uid, import_batch_id=bid).one()
            assert entry.pic_name == "J. Doe"
            assert entry.notes == "Solo flight"

    def test_dual_row_goes_to_second_crew_not_pic_user_id(self, app):
        """A row logged as dual received (student, not PIC): the importing
        pilot goes in the second_crew_* slot as student, pic_user_id stays
        unset, and the source file's free-text PIC name (the instructor)
        is kept as-is."""
        with app.app_context():
            uid = _make_user("exec_dual@example.com")
            from datetime import datetime

            batch = LogbookImportBatch(
                pilot_user_id=uid,
                source_filename="test.csv",
                imported_at=datetime.now(UTC),
            )
            db.session.add(batch)
            db.session.flush()
            bid = batch.id

            parsed = self._make_parsed(
                [["15/03/24", "EBNM", "EBAW", "0.5", "0.5", "Instructor Smith"]],
                cols=["date", "from", "to", "se", "dual", "pic_col"],
            )
            mapping = {
                "date": "date",
                "from": "departure_place",
                "to": "arrival_place",
                "se": "single_pilot_se",
                "dual": "function_dual",
                "pic_col": "pic_name",
            }
            result = execute_import(parsed, mapping, uid, bid)
            db.session.commit()

            assert result.imported == 1
            entry = Flight.query.filter_by(import_batch_id=bid).one()
            assert entry.pic_user_id is None
            assert entry.second_crew_user_id == uid
            assert entry.second_crew_role == CrewRole.STUDENT
            assert entry.pic_name == "Instructor Smith"

    def test_subtotal_rows_skipped(self, app):
        with app.app_context():
            uid = _make_user("exec2@example.com")
            from datetime import datetime

            batch = LogbookImportBatch(
                pilot_user_id=uid,
                source_filename="t.csv",
                imported_at=datetime.now(UTC),
            )
            db.session.add(batch)
            db.session.flush()

            parsed = self._make_parsed(
                [
                    ["15/03/24", "EBNM", "EBAW", "0.5", "0.5"],
                    [timedelta(hours=10), "subtotal", "", "10", "10"],  # subtotal row
                ]
            )
            mapping = {
                "date": "date",
                "from": "departure_place",
                "to": "arrival_place",
                "se": "single_pilot_se",
                "pic": "function_pic",
            }
            result = execute_import(parsed, mapping, uid, batch.id)
            db.session.commit()

            assert result.imported == 1
            assert result.subtotals == 1

    def test_unparseable_date_skipped(self, app):
        with app.app_context():
            uid = _make_user("exec3@example.com")
            from datetime import datetime

            batch = LogbookImportBatch(
                pilot_user_id=uid,
                source_filename="t.csv",
                imported_at=datetime.now(UTC),
            )
            db.session.add(batch)
            db.session.flush()

            parsed = self._make_parsed(
                [
                    ["not-a-date", "EBNM", "EBAW", "0.5", "0.5"],
                ]
            )
            mapping = {
                "date": "date",
                "from": "departure_place",
                "to": "arrival_place",
                "se": "single_pilot_se",
                "pic": "function_pic",
            }
            result = execute_import(parsed, mapping, uid, batch.id)
            db.session.commit()

            assert result.imported == 0
            assert len(result.skipped) == 1
            assert "unparseable date" in result.skipped[0][1]

    def test_opening_balance_creates_extra_entry(self, app):
        with app.app_context():
            uid = _make_user("exec4@example.com")
            from datetime import datetime

            batch = LogbookImportBatch(
                pilot_user_id=uid,
                source_filename="t.csv",
                imported_at=datetime.now(UTC),
            )
            db.session.add(batch)
            db.session.flush()

            parsed = self._make_parsed(
                [
                    ["15/03/24", "EBNM", "EBAW", "0.5", "0.5"],
                ]
            )
            mapping = {
                "date": "date",
                "from": "departure_place",
                "to": "arrival_place",
                "se": "single_pilot_se",
                "pic": "function_pic",
            }
            ob = {"single_pilot_se": 100.0, "function_pic": 100.0}
            result = execute_import(parsed, mapping, uid, batch.id, opening_balance=ob)
            db.session.commit()

            assert result.has_opening_balance
            entries = Flight.query.filter_by(
                pic_user_id=uid, import_batch_id=batch.id
            ).all()
            # 1 real + 1 opening balance
            assert len(entries) == 2
            ob_entry = next(
                e for e in entries if e.notes == "Opening balance (imported)"
            )
            assert ob_entry.date == date(2024, 3, 14)  # one day before 15/03/24
            assert float(ob_entry.single_pilot_se) == 100.0

    def test_duration_from_time_object(self, app):
        with app.app_context():
            uid = _make_user("exec5@example.com")
            from datetime import datetime

            batch = LogbookImportBatch(
                pilot_user_id=uid,
                source_filename="t.csv",
                imported_at=datetime.now(UTC),
            )
            db.session.add(batch)
            db.session.flush()

            parsed = self._make_parsed(
                [
                    [date(2024, 3, 15), "EBNM", "EBAW", time(0, 42), time(0, 42)],
                ]
            )
            mapping = {
                "date": "date",
                "from": "departure_place",
                "to": "arrival_place",
                "se": "single_pilot_se",
                "pic": "function_pic",
            }
            execute_import(parsed, mapping, uid, batch.id)
            db.session.commit()

            entry = Flight.query.filter_by(
                pic_user_id=uid, import_batch_id=batch.id
            ).first()
            assert entry is not None
            assert float(entry.single_pilot_se) == 0.7

    def test_aircraft_type_icao_resolved_on_import(self, app):
        """Importing a row with a known aircraft_type populates aircraft_type_icao."""
        from datetime import date as _date
        from datetime import datetime

        with app.app_context():
            uid = _make_user("exec_icao@example.com")
            batch = LogbookImportBatch(
                pilot_user_id=uid,
                source_filename="icao.csv",
                imported_at=datetime.now(UTC),
            )
            db.session.add(batch)
            db.session.flush()
            bid = batch.id

            parsed = self._make_parsed(
                [[_date(2024, 3, 15), "EBNM", "EBAW", "0.5", "0.5", "C172"]],
                cols=["date", "from", "to", "se", "pic", "type"],
            )
            mapping = {
                "date": "date",
                "from": "departure_place",
                "to": "arrival_place",
                "se": "single_pilot_se",
                "pic": "function_pic",
                "type": "aircraft_type",
            }
            execute_import(parsed, mapping, uid, bid)
            db.session.commit()

            entry = Flight.query.filter_by(pic_user_id=uid, import_batch_id=bid).first()
            assert entry is not None
            assert entry.other_aircraft_type == "C172"
            assert entry.other_aircraft_type_icao == "C172"

    def test_reimporting_same_file_skips_rows_as_duplicates(self, app):
        """Re-running the same import a second time must not double every row."""
        with app.app_context():
            uid = _make_user("exec_dup1@example.com")
            from datetime import datetime

            mapping = {
                "date": "date",
                "from": "departure_place",
                "to": "arrival_place",
                "se": "single_pilot_se",
                "pic": "function_pic",
            }
            rows = [
                ["15/03/24", "EBNM", "EBAW", "0.5", "0.5"],
                ["16/03/24", "EBAW", "EBNM", "0.8", "0.8"],
            ]

            batch1 = LogbookImportBatch(
                pilot_user_id=uid,
                source_filename="log.csv",
                imported_at=datetime.now(UTC),
            )
            db.session.add(batch1)
            db.session.flush()
            result1 = execute_import(self._make_parsed(rows), mapping, uid, batch1.id)
            db.session.commit()
            assert result1.imported == 2
            assert result1.duplicates == []

            batch2 = LogbookImportBatch(
                pilot_user_id=uid,
                source_filename="log.csv",
                imported_at=datetime.now(UTC),
            )
            db.session.add(batch2)
            db.session.flush()
            result2 = execute_import(self._make_parsed(rows), mapping, uid, batch2.id)
            db.session.commit()

            assert result2.imported == 0
            assert len(result2.duplicates) == 2
            assert Flight.query.filter_by(pic_user_id=uid).count() == 2

    def test_duplicate_detection_requires_full_key_match(self, app):
        """Same date but a different duration is a real second flight, not a dup.

        The key is deliberately built from date + aircraft + duration/landings
        rather than departure/arrival place & time: those route/time columns
        are sometimes mapped to "ignore" on an earlier import (see
        test_dedup_ignores_route_when_historically_unmapped below), so relying
        on them would silently break duplicate detection for real accounts.
        """
        with app.app_context():
            uid = _make_user("exec_dup2@example.com")
            from datetime import datetime

            mapping = {
                "date": "date",
                "from": "departure_place",
                "to": "arrival_place",
                "se": "single_pilot_se",
                "pic": "function_pic",
            }
            batch1 = LogbookImportBatch(
                pilot_user_id=uid,
                source_filename="a.csv",
                imported_at=datetime.now(UTC),
            )
            db.session.add(batch1)
            db.session.flush()
            execute_import(
                self._make_parsed([["15/03/24", "EBNM", "EBAW", "0.5", "0.5"]]),
                mapping,
                uid,
                batch1.id,
            )
            db.session.commit()

            batch2 = LogbookImportBatch(
                pilot_user_id=uid,
                source_filename="b.csv",
                imported_at=datetime.now(UTC),
            )
            db.session.add(batch2)
            db.session.flush()
            # Same date, different duration — a genuinely different flight.
            result2 = execute_import(
                self._make_parsed([["15/03/24", "EBNM", "EBAW", "0.9", "0.9"]]),
                mapping,
                uid,
                batch2.id,
            )
            db.session.commit()

            assert result2.imported == 1
            assert result2.duplicates == []
            assert Flight.query.filter_by(pic_user_id=uid).count() == 2

    def test_dedup_ignores_route_when_historically_unmapped(self, app):
        """A second import must still catch duplicates even when the first
        import never captured departure/arrival place & time (e.g. an old
        saved mapping that ignored those columns) — reproduces a real
        production case where relying on route/time for dedup silently
        failed."""
        with app.app_context():
            uid = _make_user("exec_dup_noroute@example.com")
            from datetime import datetime

            # First import: route columns mapped to "ignore", as an older
            # saved mapping might do — departure_place/time end up NULL.
            mapping_no_route = {
                "date": "date",
                "from": "ignore",
                "to": "ignore",
                "se": "single_pilot_se",
                "pic": "function_pic",
            }
            batch1 = LogbookImportBatch(
                pilot_user_id=uid,
                source_filename="a.csv",
                imported_at=datetime.now(UTC),
            )
            db.session.add(batch1)
            db.session.flush()
            execute_import(
                self._make_parsed([["15/03/24", "EBNM", "EBAW", "0.5", "0.5"]]),
                mapping_no_route,
                uid,
                batch1.id,
            )
            db.session.commit()
            entry = Flight.query.filter_by(pic_user_id=uid).one()
            assert entry.departure_icao is None

            # Second import: same file, now with route columns properly
            # mapped. Must still be recognised as a duplicate.
            mapping_with_route = {
                "date": "date",
                "from": "departure_place",
                "to": "arrival_place",
                "se": "single_pilot_se",
                "pic": "function_pic",
            }
            batch2 = LogbookImportBatch(
                pilot_user_id=uid,
                source_filename="a.csv",
                imported_at=datetime.now(UTC),
            )
            db.session.add(batch2)
            db.session.flush()
            result2 = execute_import(
                self._make_parsed([["15/03/24", "EBNM", "EBAW", "0.5", "0.5"]]),
                mapping_with_route,
                uid,
                batch2.id,
            )
            db.session.commit()

            assert result2.imported == 0
            assert len(result2.duplicates) == 1
            assert Flight.query.filter_by(pic_user_id=uid).count() == 1

    def _batch(self, uid):
        from datetime import datetime

        batch = LogbookImportBatch(
            pilot_user_id=uid,
            source_filename="log.csv",
            imported_at=datetime.now(UTC),
        )
        db.session.add(batch)
        db.session.flush()
        return batch.id

    _ROUTE_TIME_MAPPING: ClassVar[dict[str, str]] = {
        "date": "date",
        "from": "departure_place",
        "dep": "departure_time",
        "to": "arrival_place",
        "se": "single_pilot_se",
        "ldg": "landings_day",
    }
    _ROUTE_TIME_COLS: ClassVar[list[str]] = ["date", "from", "dep", "to", "se", "ldg"]

    def test_out_and_back_legs_with_same_figures_both_imported(self, app):
        """Two different flights on one day sharing duration and landings
        (an out-and-back pair of 0.5 h legs) are not duplicates of each
        other — reproduces a real logbook where one leg was silently dropped."""
        with app.app_context():
            uid = _make_user("exec_dup_outback@example.com")
            rows = [
                ["07/09/26", "EBNM", "07:54", "EBST", "0.5", "1"],
                ["07/09/26", "EBST", "08:30", "EBNM", "0.5", "1"],
            ]
            parsed = self._make_parsed(rows, cols=self._ROUTE_TIME_COLS)
            result = execute_import(
                parsed, self._ROUTE_TIME_MAPPING, uid, self._batch(uid)
            )
            db.session.commit()

            assert result.imported == 2
            assert result.duplicates == []

    def test_same_route_different_departure_time_not_duplicate(self, app):
        with app.app_context():
            uid = _make_user("exec_dup_twolocal@example.com")
            rows = [
                ["07/09/26", "EBAW", "10:00", "EBAW", "0.5", "1"],
                ["07/09/26", "EBAW", "14:00", "EBAW", "0.5", "1"],
            ]
            parsed = self._make_parsed(rows, cols=self._ROUTE_TIME_COLS)
            result = execute_import(
                parsed, self._ROUTE_TIME_MAPPING, uid, self._batch(uid)
            )
            db.session.commit()

            assert result.imported == 2

    def test_reimport_never_matches_another_flight_of_the_same_day(self, app):
        """A re-imported row whose figures happen to equal a *different*
        flight of that day (here: the morning leg, opposite direction) is not
        a duplicate of it — reproduces a real logbook where the afternoon leg
        was skipped as an "exact duplicate" of the morning one."""
        with app.app_context():
            uid = _make_user("exec_dup_wrongleg@example.com")
            first = [["21/06/26", "EBAW", "08:48", "EBNM", "0.6", "1"]]
            execute_import(
                self._make_parsed(first, cols=self._ROUTE_TIME_COLS),
                self._ROUTE_TIME_MAPPING,
                uid,
                self._batch(uid),
            )
            db.session.commit()

            second = [["21/06/26", "EBNM", "11:06", "EBAW", "0.6", "1"]]
            result = execute_import(
                self._make_parsed(second, cols=self._ROUTE_TIME_COLS),
                self._ROUTE_TIME_MAPPING,
                uid,
                self._batch(uid),
            )
            db.session.commit()

            assert result.imported == 1
            assert result.duplicates == []

    def test_reimport_matches_promoted_row_with_cleaned_places(self, app):
        """A row promoted to a managed aircraft has its places cleaned to
        4-char codes (link_entries_to_aircraft) — "EBAW (Antwerp)" becomes
        "EBAW". Re-importing the raw source row must still be a duplicate."""
        with app.app_context():
            uid = _make_user("exec_dup_cleaned@example.com")
            rows = [["21/06/26", "EBAW (Antwerp)", "08:48", "EBNM", "0.6", "1"]]
            execute_import(
                self._make_parsed(rows, cols=self._ROUTE_TIME_COLS),
                self._ROUTE_TIME_MAPPING,
                uid,
                self._batch(uid),
            )
            db.session.commit()
            entry = Flight.query.filter_by(pic_user_id=uid).one()
            entry.departure_icao = "EBAW"
            db.session.commit()

            result = execute_import(
                self._make_parsed(rows, cols=self._ROUTE_TIME_COLS),
                self._ROUTE_TIME_MAPPING,
                uid,
                self._batch(uid),
            )
            assert result.imported == 0
            assert len(result.duplicates) == 1

    def test_opening_balance_not_duplicated_on_second_import(self, app):
        with app.app_context():
            uid = _make_user("exec_dup_ob@example.com")
            from datetime import datetime

            mapping = {
                "date": "date",
                "from": "departure_place",
                "to": "arrival_place",
                "se": "single_pilot_se",
                "pic": "function_pic",
            }
            ob = {"single_pilot_se": 100.0, "function_pic": 100.0}
            row = ["15/03/24", "EBNM", "EBAW", "0.5", "0.5"]

            batch1 = LogbookImportBatch(
                pilot_user_id=uid,
                source_filename="a.csv",
                imported_at=datetime.now(UTC),
            )
            db.session.add(batch1)
            db.session.flush()
            result1 = execute_import(
                self._make_parsed([row]), mapping, uid, batch1.id, opening_balance=ob
            )
            db.session.commit()
            assert result1.has_opening_balance

            batch2 = LogbookImportBatch(
                pilot_user_id=uid,
                source_filename="a.csv",
                imported_at=datetime.now(UTC),
            )
            db.session.add(batch2)
            db.session.flush()
            result2 = execute_import(
                self._make_parsed([row]), mapping, uid, batch2.id, opening_balance=ob
            )
            db.session.commit()

            assert not result2.has_opening_balance
            assert any(r == 0 for r, _reason in result2.duplicates)
            ob_entries = Flight.query.filter_by(
                pic_user_id=uid, notes="Opening balance (imported)"
            ).count()
            assert ob_entries == 1


# ── Service: parse warnings & type hints ─────────────────────────────────────


class TestParseWarnings:
    def _make_batch(self, uid: int) -> int:
        from datetime import datetime

        from models import LogbookImportBatch, db

        batch = LogbookImportBatch(
            pilot_user_id=uid,
            source_filename="x.csv",
            imported_at=datetime.now(UTC),
            row_count=0,
            subtotal_count=0,
            skipped_count=0,
        )
        db.session.add(batch)
        db.session.flush()
        return batch.id

    def test_unparseable_duration_recorded(self, app):
        from datetime import date as _date

        with app.app_context():
            uid = _make_user("pw@example.com")
            bid = self._make_batch(uid)
            parsed = _make_parsed_file(
                ["date", "se"],
                [[_date(2024, 1, 1), "not a duration"]],
            )
            mapping = {"date": "date", "se": "single_pilot_se"}
            result = execute_import(parsed, mapping, uid, bid)
            assert len(result.parse_warnings) == 1
            row_num, _col, target, raw = result.parse_warnings[0]
            assert row_num == 1
            assert target == "single_pilot_se"
            assert "not a duration" in raw

    def test_empty_cell_not_warned(self, app):
        from datetime import date as _date

        with app.app_context():
            uid = _make_user("pw2@example.com")
            bid = self._make_batch(uid)
            parsed = _make_parsed_file(
                ["date", "se"],
                [[_date(2024, 1, 1), None]],
            )
            mapping = {"date": "date", "se": "single_pilot_se"}
            result = execute_import(parsed, mapping, uid, bid)
            assert result.parse_warnings == []

    def test_cross_country_imported_when_present(self, app):
        from datetime import date as _date

        with app.app_context():
            uid = _make_user("xc1@example.com")
            bid = self._make_batch(uid)
            parsed = _make_parsed_file(
                ["date", "se", "cross-country"],
                [[_date(2024, 3, 15), "1.0", "0.8"]],
            )
            mapping = {
                "date": "date",
                "se": "single_pilot_se",
                "cross-country": "cross_country",
            }
            result = execute_import(parsed, mapping, uid, bid)
            db.session.commit()
            assert result.imported == 1
            entry = Flight.query.filter_by(pic_user_id=uid).first()
            assert entry is not None
            assert float(entry.cross_country) == 0.8

    def test_cross_country_null_when_absent(self, app):
        from datetime import date as _date

        with app.app_context():
            uid = _make_user("xc2@example.com")
            bid = self._make_batch(uid)
            parsed = _make_parsed_file(
                ["date", "se"],
                [[_date(2024, 3, 15), "1.0"]],
            )
            mapping = {"date": "date", "se": "single_pilot_se"}
            execute_import(parsed, mapping, uid, bid)
            db.session.commit()
            entry = Flight.query.filter_by(pic_user_id=uid).first()
            assert entry is not None
            assert entry.cross_country is None

    def test_total_mismatch_warning_when_sum_differs(self, app):
        from datetime import date as _date

        with app.app_context():
            uid = _make_user("tot1@example.com")
            bid = self._make_batch(uid)
            parsed = _make_parsed_file(
                ["date", "se", "total flight time"],
                [[_date(2024, 3, 15), "0.5", "1.5"]],  # sum=0.5, total=1.5
            )
            mapping = {
                "date": "date",
                "se": "single_pilot_se",
                "total flight time": "total_flight_time_check",
            }
            result = execute_import(parsed, mapping, uid, bid)
            assert len(result.total_mismatch_warnings) == 1
            row_num, src, comp = result.total_mismatch_warnings[0]
            assert row_num == 1
            assert src == 1.5
            assert comp == 0.5

    def test_no_total_mismatch_when_sum_matches(self, app):
        from datetime import date as _date

        with app.app_context():
            uid = _make_user("tot2@example.com")
            bid = self._make_batch(uid)
            parsed = _make_parsed_file(
                ["date", "se", "total flight time"],
                [[_date(2024, 3, 15), "1.5", "1.5"]],
            )
            mapping = {
                "date": "date",
                "se": "single_pilot_se",
                "total flight time": "total_flight_time_check",
            }
            result = execute_import(parsed, mapping, uid, bid)
            assert result.total_mismatch_warnings == []


class TestBlankCellMarker:
    """ "[empty]" (a transcriber's explicit "left blank on paper") reads as a
    blank cell in the pilot import too, exactly as in the airframe import —
    e.g. the block times of a flight cancelled before takeoff."""

    def _make_batch(self, uid: int) -> int:
        from datetime import datetime

        batch = LogbookImportBatch(
            pilot_user_id=uid,
            source_filename="x.csv",
            imported_at=datetime.now(UTC),
            row_count=0,
            subtotal_count=0,
            skipped_count=0,
        )
        db.session.add(batch)
        db.session.flush()
        return batch.id

    _COLS: ClassVar[list[str]] = ["date", "from", "dep", "to", "arr", "pic", "se"]
    _MAPPING: ClassVar[dict[str, str]] = {
        "date": "date",
        "from": "departure_place",
        "dep": "departure_time",
        "to": "arrival_place",
        "arr": "arrival_time",
        "pic": "pic_name",
        "se": "single_pilot_se",
    }

    def test_marker_imported_as_blank_without_parse_warning(self, app):
        with app.app_context():
            uid = _make_user("blank@example.com")
            bid = self._make_batch(uid)
            parsed = _make_parsed_file(
                self._COLS,
                [
                    [
                        date(2026, 10, 24),
                        "EBAW",
                        "[empty]",
                        "EBAW",
                        "[EMPTY]",
                        " [empty] ",
                        "0:42",
                    ]
                ],
            )
            result = execute_import(parsed, self._MAPPING, uid, bid)
            assert result.imported == 1
            assert result.parse_warnings == []
            entry = Flight.query.filter_by(import_batch_id=bid).one()
            assert entry.departure_time is None
            assert entry.arrival_time is None
            assert entry.pic_name is None
            assert float(entry.single_pilot_se) == 0.7

    def test_marker_in_date_still_reported_as_unparseable(self, app):
        """Not silently dropped as a subtotal line: a row with real data but
        an "[empty]" date needs the user's attention."""
        with app.app_context():
            uid = _make_user("blankdate@example.com")
            bid = self._make_batch(uid)
            parsed = _make_parsed_file(
                self._COLS,
                [["[empty]", "EBAW", "10:00", "EBAW", "11:00", "Vogel", "1:00"]],
            )
            result = execute_import(parsed, self._MAPPING, uid, bid)
            assert result.imported == 0
            assert result.subtotals == 0
            assert result.skipped and "[empty]" in result.skipped[0][1]

    def test_marker_gives_no_type_hint(self):
        parsed = _make_parsed_file(
            ["date", "dep"],
            [["01/01/2024", "[empty]"], ["02/01/2024", "10:30"]],
        )
        assert type_hints(parsed, {"date": "date", "dep": "departure_time"}) == {}

    def test_marker_shown_blank_in_preview(self):
        parsed = _make_parsed_file(["date", "dep"], [[date(2024, 1, 1), "[empty]"]])
        rows = preview_rows(parsed, {"date": "date", "dep": "departure_time"})
        assert rows == [{"date": date(2024, 1, 1), "departure_time": None}]


class TestPreviewCellFormatting:
    """The mapping page's preview shows cells as the spreadsheet does, not
    as Python reprs — e.g. an Excel date cell is read back as a midnight
    datetime, which used to render as "2026-11-02 00:00:00"."""

    @pytest.mark.parametrize(
        ("val", "shown"),
        [
            (None, ""),
            (datetime(2026, 11, 2), "2026-11-02"),
            (datetime(2026, 11, 2, 9, 54), "2026-11-02 09:54"),
            (datetime(2026, 11, 2, 9, 54, 30), "2026-11-02 09:54:30"),
            (date(2026, 11, 2), "2026-11-02"),
            (time(18, 42), "18:42"),
            (time(18, 42, 5), "18:42:05"),
            (timedelta(hours=1, minutes=48), "1:48"),
            (timedelta(days=8, seconds=76680), "213:18"),
            (timedelta(minutes=-30), "-0:30"),
            ("02/11/26", "02/11/26"),
            (1972.8, "1972.8"),
            (3, "3"),
        ],
    )
    def test_formats(self, val, shown):
        assert format_preview_cell(val) == shown

    @pytest.mark.parametrize(
        ("target", "shown"),
        [
            ("single_pilot_se", "2:54"),  # a duration typed into a time cell
            ("function_pic", "2:54"),
            ("flight_time", "2:54"),  # airframe import
            ("departure_time", "02:54"),  # a real clock time
            (None, "02:54"),
        ],
    )
    def test_time_cell_shown_as_duration_when_mapped_to_one(self, target, shown):
        assert format_preview_cell(time(2, 54), target) == shown

    def test_mapping_page_preview_shows_plain_dates(self, app, client):
        import openpyxl  # pyright: ignore[reportMissingImports]

        with app.app_context():
            uid = _make_user("preview-dates@example.com")
        _login(client, uid)
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.append(["Date", "From", "Dep", "To", "Arr", "SE"])
        ws.append(
            [
                datetime(2026, 11, 2),
                "EGMC",
                time(9, 54),
                "EGHF",
                time(11, 12),
                time(1, 18),
            ]
        )
        buf = io.BytesIO()
        wb.save(buf)
        rv = client.post(
            "/pilot/logbook/import",
            data={"logbook_file": (io.BytesIO(buf.getvalue()), "log.xlsx")},
            content_type="multipart/form-data",
        )
        page = rv.data.decode()
        assert "<td>2026-11-02</td>" in page
        assert "<td>09:54</td>" in page
        assert "<td>1:18</td>" in page  # SE duration typed into a time cell
        assert "00:00:00" not in page


class TestReviewValuesDiffer:
    @pytest.mark.parametrize(
        ("old", "new", "places", "differ"),
        [
            (Decimal("1493.3"), 1493.3, 2, False),
            (Decimal("0.80"), 0.8, 1, False),
            (Decimal("0.6"), 0.8, 1, True),
            (2, 2.0, 2, False),
            (0, None, 2, True),
            (None, None, 2, False),
            (" EBAW", "EBAW ", 2, False),
            ("EBAW", "EBNM", 2, True),
            (date(2026, 1, 1), date(2026, 1, 1), 2, False),
        ],
    )
    def test_values(self, old, new, places, differ):
        assert review_values_differ(old, new, places) is differ


class TestTypeHints:
    def test_bad_duration_column_flagged(self):
        parsed = _make_parsed_file(
            ["date", "se"],
            [["01/01/2024", "Excellent"], ["02/01/2024", "Good"]],
        )
        hints = type_hints(parsed, {"date": "date", "se": "single_pilot_se"})
        assert "se" in hints
        assert "duration" in hints["se"]

    def test_valid_duration_column_no_hint(self):
        parsed = _make_parsed_file(
            ["date", "se"],
            [["01/01/2024", "1:30"], ["02/01/2024", "0:45"]],
        )
        hints = type_hints(parsed, {"date": "date", "se": "single_pilot_se"})
        assert "se" not in hints

    def test_empty_column_no_hint(self):
        parsed = _make_parsed_file(
            ["date", "se"],
            [["01/01/2024", None], ["02/01/2024", ""]],
        )
        hints = type_hints(parsed, {"date": "date", "se": "single_pilot_se"})
        assert "se" not in hints

    def test_ignored_column_no_hint(self):
        parsed = _make_parsed_file(["date", "notes"], [["01/01/2024", "free text"]])
        hints = type_hints(parsed, {"date": "date", "notes": "remarks"})
        assert "notes" not in hints

    def test_mapped_col_not_in_norm_cols_ignored(self):
        # mapping references a column that isn't in the ParsedFile — should be skipped
        parsed = _make_parsed_file(["date"], [["01/01/2024"]])
        hints = type_hints(parsed, {"date": "date", "ghost_col": "single_pilot_se"})
        assert "ghost_col" not in hints

    def test_nonempty_non_str_non_none_triggers_warning(self, app):
        # A non-str, non-None value (e.g. int) that fails to parse should be warned.
        # This exercises the _is_nonempty `return True` branch for non-str/non-None.
        from datetime import date as _date

        with app.app_context():
            from datetime import datetime

            uid = _make_user("isnonempty@example.com")
            from models import LogbookImportBatch, db

            batch = LogbookImportBatch(
                pilot_user_id=uid,
                source_filename="x.csv",
                imported_at=datetime.now(UTC),
                row_count=0,
                subtotal_count=0,
                skipped_count=0,
            )
            db.session.add(batch)
            db.session.flush()
            bid = batch.id

            # -999 is non-str, non-None, but parse_duration_value rejects negatives
            parsed = _make_parsed_file(
                ["date", "se"],
                [[_date(2024, 1, 1), -999]],
            )
            result = execute_import(
                parsed, {"date": "date", "se": "single_pilot_se"}, uid, bid
            )
            assert len(result.parse_warnings) == 1


# ── Route: import rollback ────────────────────────────────────────────────────


class TestImportRollback:
    def test_rollback_removes_entries(self, app, client):
        with app.app_context():
            uid = _make_user("rollback@example.com")
        _login(client, uid)

        with app.app_context():
            from datetime import datetime

            batch = LogbookImportBatch(
                pilot_user_id=uid,
                source_filename="rb.csv",
                imported_at=datetime.now(UTC),
                row_count=2,
            )
            db.session.add(batch)
            db.session.flush()
            for d in [date(2024, 1, 1), date(2024, 1, 2)]:
                db.session.add(
                    Flight(
                        pic_user_id=uid,
                        import_batch_id=batch.id,
                        source="import",
                        date=d,
                    )
                )
            db.session.commit()
            bid = batch.id

        rv = client.post(f"/pilot/logbook/import/{bid}/rollback")
        assert rv.status_code in (302, 200)

        with app.app_context():
            assert Flight.query.filter_by(import_batch_id=bid).count() == 0
            assert db.session.get(LogbookImportBatch, bid) is None

    def test_rollback_wrong_user_404(self, app, client):
        with app.app_context():
            uid = _make_user("rb2@example.com")
            other_uid = _make_user("other@example.com")
        _login(client, uid)

        with app.app_context():
            from datetime import datetime

            batch = LogbookImportBatch(
                pilot_user_id=other_uid,
                source_filename="rb.csv",
                imported_at=datetime.now(UTC),
            )
            db.session.add(batch)
            db.session.commit()
            bid = batch.id

        rv = client.post(f"/pilot/logbook/import/{bid}/rollback")
        assert rv.status_code == 404


# ── Route: import upload (GET) ────────────────────────────────────────────────


class TestImportUploadRoute:
    def test_get_shows_upload_form(self, app, client):
        with app.app_context():
            uid = _make_user("upload1@example.com")
        _login(client, uid)

        rv = client.get("/pilot/logbook/import")
        assert rv.status_code == 200
        assert b"logbook_file" in rv.data

    def test_post_no_file_returns_422(self, app, client):
        with app.app_context():
            uid = _make_user("upload2@example.com")
        _login(client, uid)

        rv = client.post("/pilot/logbook/import", data={})
        assert rv.status_code == 422

    def test_post_unsupported_extension_returns_422(self, app, client):
        with app.app_context():
            uid = _make_user("upload3@example.com")
        _login(client, uid)

        rv = client.post(
            "/pilot/logbook/import",
            data={"logbook_file": (io.BytesIO(b"data"), "log.flightlog")},
            content_type="multipart/form-data",
        )
        assert rv.status_code == 422

    def test_post_valid_csv_shows_mapping_page(self, app, client):
        with app.app_context():
            uid = _make_user("upload4@example.com")
        _login(client, uid)

        csv_data = b"Date,From,To,SE,PIC\n15/03/24,EBNM,EBAW,0.5,0.5\n"
        rv = client.post(
            "/pilot/logbook/import",
            data={"logbook_file": (io.BytesIO(csv_data), "log.csv")},
            content_type="multipart/form-data",
        )
        assert rv.status_code == 200
        assert b"mapping_" in rv.data  # mapping dropdowns present


# ── Service: additional parser edge cases ─────────────────────────────────────


class TestParserEdgeCases:
    def test_is_numeric_str_returns_true(self):
        from pilots.logbook_import import (
            _is_numeric_str,  # pyright: ignore[reportMissingImports]
        )

        assert _is_numeric_str("3.14")
        assert _is_numeric_str("42")
        assert not _is_numeric_str("abc")

    def test_parse_date_int_returns_none(self):
        assert parse_date_value(12345) is None

    def test_parse_date_empty_string_returns_none(self):
        assert parse_date_value("") is None

    def test_parse_date_date_object(self):
        assert parse_date_value(date(2024, 5, 1)) == date(2024, 5, 1)

    def test_parse_time_from_datetime(self):
        from datetime import datetime

        assert parse_time_value(datetime(2024, 1, 1, 9, 30)) == time(9, 30)

    def test_parse_time_non_string_non_datetime_returns_none(self):
        assert parse_time_value(12345) is None

    def test_parse_time_invalid_hhmm_values(self):
        # Values that match pattern but are invalid time (e.g. 99:99)
        assert parse_time_value("99:99") is None

    def test_parse_duration_from_datetime(self):
        from datetime import datetime

        dt = datetime(2024, 1, 1, 1, 24)
        assert parse_duration_value(dt) == 1.4

    def test_parse_duration_negative_float_returns_none(self):
        assert parse_duration_value(-1.0) is None

    def test_parse_duration_invalid_string_returns_none(self):
        assert parse_duration_value("not-a-number") is None

    def test_parse_duration_infinite_string_returns_none(self):
        # float("inf") parses without raising and passes a naive `>= 0`
        # sign check (inf is not negative), so this needed an explicit
        # isfinite() guard.
        assert parse_duration_value("inf") is None
        assert parse_duration_value("Infinity") is None

    def test_parse_duration_infinite_float_returns_none(self):
        assert parse_duration_value(float("inf")) is None

    def test_parse_duration_nan_string_returns_none(self):
        assert parse_duration_value("nan") is None

    def test_parse_int_value_float(self):
        from pilots.logbook_import import (
            parse_int_value,  # pyright: ignore[reportMissingImports]
        )

        assert parse_int_value(2.0) == 2
        assert parse_int_value(-1.0) is None

    def test_parse_int_value_str(self):
        from pilots.logbook_import import (
            parse_int_value,  # pyright: ignore[reportMissingImports]
        )

        assert parse_int_value("3") == 3
        assert parse_int_value("") is None
        assert parse_int_value("bad") is None

    def test_parse_int_value_overflow_string_returns_none(self):
        # float("1e400") overflows to inf, and int(inf) raises OverflowError
        # rather than ValueError — found by the fuzz_logbook_value_parsers
        # harness fuzzing an uploaded landings_day/landings_night cell.
        from pilots.logbook_import import (
            parse_int_value,  # pyright: ignore[reportMissingImports]
        )

        assert parse_int_value("1e400") is None
        assert parse_int_value("-1e400") is None

    def test_parse_int_value_overflow_float_returns_none(self):
        from pilots.logbook_import import (
            parse_int_value,  # pyright: ignore[reportMissingImports]
        )

        assert parse_int_value(float("inf")) is None

    def test_parse_int_value_negative_string_returns_none(self):
        # The string branch parsed "-2" via int(float("-2")) without the
        # negative-value guard the int/float branches already had — found by
        # the fuzz_logbook_value_parsers harness. A negative landings_day/
        # landings_night cell must be rejected like any other invalid value,
        # not silently stored as a negative count.
        from pilots.logbook_import import (
            parse_int_value,  # pyright: ignore[reportMissingImports]
        )

        assert parse_int_value("-2") is None
        assert parse_int_value("-2.5") is None

    def test_subtotal_date_idx_beyond_row_length(self):
        # date_col_idx is beyond the row length
        assert _is_subtotal_row(["x", "y"], date_col_idx=5)


class TestExcelParsing:
    def _make_xlsx(self, rows: list[list]) -> bytes:
        import openpyxl  # pyright: ignore[reportMissingImports]

        wb = openpyxl.Workbook()
        ws = wb.active
        for row in rows:
            ws.append(row)
        buf = io.BytesIO()
        wb.save(buf)
        buf.seek(0)
        return buf.read()

    def test_xlsx_parsed_correctly(self):
        data = self._make_xlsx(
            [
                ["Date", "From", "To", "SE", "PIC"],
                ["15/03/24", "EBNM", "EBAW", "0.5", "0.5"],
            ]
        )
        pf = parse_file(data, "log.xlsx")
        assert pf.header_row_index == 0
        assert "date" in pf.norm_cols
        assert len(pf.data_rows) == 1

    def test_invalid_xlsx_raises(self):
        with pytest.raises(ValueError, match="Could not open"):
            parse_file(b"not an xlsx file", "log.xlsx")


class TestPreviewRows:
    def _make_parsed(self, data_rows, cols=None) -> ParsedFile:
        if cols is None:
            cols = ["date", "from", "to", "se", "ignored_col"]
        return ParsedFile(
            norm_cols=cols,
            raw_cols=cols,
            header_row_index=0,
            data_rows=data_rows,
            fingerprint=_fingerprint(cols),
        )

    def test_preview_skips_subtotal_rows(self):
        rows = [
            [date(2024, 1, 1), "EBNM", "EBAW", "0.5", "x"],
            [timedelta(hours=10), "sub", "sub", "10", "x"],  # subtotal
            [date(2024, 1, 2), "EBAW", "EBNM", "0.8", "x"],
        ]
        mapping = {
            "date": "date",
            "from": "departure_place",
            "to": "arrival_place",
            "se": "single_pilot_se",
            "ignored_col": "ignore",
        }
        pf = self._make_parsed(rows)
        result = preview_rows(pf, mapping, n=5)
        assert len(result) == 2
        assert all("departure_place" in r for r in result)

    def test_preview_skips_ignored_cols(self):
        rows = [[date(2024, 1, 1), "EBNM", "EBAW", "0.5", "should_not_appear"]]
        mapping = {
            "date": "date",
            "from": "departure_place",
            "to": "arrival_place",
            "se": "single_pilot_se",
            "ignored_col": "ignore",
        }
        pf = self._make_parsed(rows)
        result = preview_rows(pf, mapping, n=5)
        assert len(result) == 1
        assert "ignored_col" not in result[0]

    def test_preview_handles_short_row(self):
        # Row is shorter than the number of columns
        rows = [[date(2024, 1, 1), "EBNM"]]  # missing cols 2-4
        mapping = {
            "date": "date",
            "from": "departure_place",
            "to": "arrival_place",
            "se": "single_pilot_se",
            "ignored_col": "ignore",
        }
        pf = self._make_parsed(rows)
        result = preview_rows(pf, mapping, n=5)
        assert len(result) == 1
        assert result[0]["arrival_place"] is None

    def test_preview_respects_n_limit(self):
        rows = [[date(2024, 1, i), "A", "B", "0.5", "x"] for i in range(1, 11)]
        mapping = {
            "date": "date",
            "from": "departure_place",
            "to": "arrival_place",
            "se": "single_pilot_se",
            "ignored_col": "ignore",
        }
        pf = self._make_parsed(rows)
        result = preview_rows(pf, mapping, n=3)
        assert len(result) == 3


class TestFuzzyMappingEdgeCases:
    def _make_parsed(self, cols: list[str]) -> ParsedFile:
        return ParsedFile(
            norm_cols=cols,
            raw_cols=cols,
            header_row_index=0,
            data_rows=[],
            fingerprint=_fingerprint(cols),
        )

    def test_empty_saved_columns_skipped(self, app):
        pf = self._make_parsed(["date", "from"])

        class FakeMapping:
            source_fingerprint = "other"
            column_mapping = json.dumps({"date": "date"})
            source_columns = json.dumps([])  # empty list — should be skipped
            id = 1

        proposal = propose_mapping(pf, [FakeMapping()])
        # Should fall back to alias since no valid saved cols
        assert proposal.match_type == "alias"


# ── Route: full execute flow ──────────────────────────────────────────────────


class TestImportExecuteRoute:
    """Integration tests for the upload → execute flow."""

    def _upload_csv(self, client, csv_bytes: bytes, filename: str = "log.csv"):
        return client.post(
            "/pilot/logbook/import",
            data={"logbook_file": (io.BytesIO(csv_bytes), filename)},
            content_type="multipart/form-data",
        )

    def _execute(self, client, extra_form: dict | None = None):
        form = {
            "mapping_date": "date",
            "mapping_from": "departure_place",
            "mapping_to": "arrival_place",
            "mapping_se": "single_pilot_se",
            "mapping_pic": "function_pic",
        }
        if extra_form:
            form.update(extra_form)
        return client.post("/pilot/logbook/import/execute", data=form)

    def test_execute_no_session_redirects(self, app, client):
        with app.app_context():
            uid = _make_user("ex_nosession@example.com")
        _login(client, uid)

        rv = client.post("/pilot/logbook/import/execute", data={})
        assert rv.status_code == 302
        assert "/import" in rv.headers["Location"]

    def test_execute_success_redirects_to_history(self, app, client):
        with app.app_context():
            uid = _make_user("ex_success@example.com")
        _login(client, uid)

        csv_data = b"Date,From,To,SE,PIC\n15/03/24,EBNM,EBAW,0.5,0.5\n16/03/24,EBAW,EBNM,0.8,0.8\n"
        rv1 = self._upload_csv(client, csv_data)
        assert rv1.status_code == 200

        rv2 = self._execute(client)
        assert rv2.status_code == 302
        assert "history" in rv2.headers["Location"]

        with app.app_context():
            count = Flight.query.filter_by(pic_user_id=uid).count()
            assert count == 2

    def test_execute_no_date_mapped_returns_422(self, app, client):
        with app.app_context():
            uid = _make_user("ex_nodate@example.com")
        _login(client, uid)

        csv_data = b"Date,From,To,SE,PIC\n15/03/24,EBNM,EBAW,0.5,0.5\n"
        self._upload_csv(client, csv_data)

        # Submit with date mapped to ignore
        rv = client.post(
            "/pilot/logbook/import/execute",
            data={
                "mapping_date": "ignore",
                "mapping_from": "departure_place",
                "mapping_to": "arrival_place",
                "mapping_se": "single_pilot_se",
                "mapping_pic": "function_pic",
            },
        )
        assert rv.status_code == 422

    def test_execute_with_opening_balance(self, app, client):
        with app.app_context():
            uid = _make_user("ex_ob@example.com")
        _login(client, uid)

        csv_data = b"Date,From,To,SE,PIC\n15/03/24,EBNM,EBAW,0.5,0.5\n"
        self._upload_csv(client, csv_data)

        rv = self._execute(
            client, {"ob_single_pilot_se": "50.0", "ob_function_pic": "50.0"}
        )
        assert rv.status_code == 302

        with app.app_context():
            entries = Flight.query.filter_by(pic_user_id=uid).all()
            # 1 real + 1 opening balance
            assert len(entries) == 2
            ob = next(e for e in entries if e.notes == "Opening balance (imported)")
            assert float(ob.single_pilot_se) == 50.0

    def test_execute_saves_mapping_for_second_import(self, app, client):
        with app.app_context():
            uid = _make_user("ex_remap@example.com")
        _login(client, uid)

        csv_data = b"Date,From,To,SE,PIC\n15/03/24,EBNM,EBAW,0.5,0.5\n"
        # First import
        self._upload_csv(client, csv_data)
        self._execute(client)

        # Second import — should recognise saved mapping (exact fingerprint)
        rv1 = self._upload_csv(client, csv_data)
        assert rv1.status_code == 200
        assert b"Recognised format" in rv1.data or b"recognised" in rv1.data.lower()

    def test_import_history_shows_batches(self, app, client):
        with app.app_context():
            uid = _make_user("history1@example.com")
        _login(client, uid)

        csv_data = b"Date,From,To,SE,PIC\n15/03/24,EBNM,EBAW,0.5,0.5\n"
        self._upload_csv(client, csv_data)
        self._execute(client)

        rv = client.get("/pilot/logbook/import/history")
        assert rv.status_code == 200
        assert b"log.csv" in rv.data

    def test_execute_opening_balance_with_no_entries(self, app, client):
        """Opening balance when all rows are subtotals/skipped uses today as anchor."""
        with app.app_context():
            uid = _make_user("ex_ob_empty@example.com")
        _login(client, uid)

        # CSV where every data row is a subtotal (TOTAL in date field)
        csv_data = b"Date,From,To,SE,PIC\nTOTAL,,, 10.0, 10.0\n"
        self._upload_csv(client, csv_data)

        rv = self._execute(client, {"ob_single_pilot_se": "10.0"})
        assert rv.status_code == 302

        with app.app_context():
            entries = Flight.query.filter_by(pic_user_id=uid).all()
            ob_entries = [e for e in entries if e.notes == "Opening balance (imported)"]
            assert len(ob_entries) == 1

    def test_execute_with_departure_and_landings_columns(self, app, client):
        """Cover departure_time (line 531) and landings_day (line 539) branches."""
        with app.app_context():
            uid = _make_user("ex_timelanding@example.com")
        _login(client, uid)

        csv_data = (
            b"Date,From,Time,To,Time,DAY,NIGHT\n15/03/24,EBNM,09:00,EBAW,10:30,1,0\n"
        )
        self._upload_csv(client, csv_data)

        rv = client.post(
            "/pilot/logbook/import/execute",
            data={
                "mapping_date": "date",
                "mapping_from": "departure_place",
                "mapping_time": "departure_time",
                "mapping_to": "arrival_place",
                "mapping_time_2": "arrival_time",
                "mapping_day": "landings_day",
                "mapping_night": "landings_night",
            },
        )
        assert rv.status_code == 302

        with app.app_context():
            e = Flight.query.filter_by(pic_user_id=uid).first()
            assert e is not None
            assert e.departure_time == time(9, 0)
            assert e.landings_day == 1

    def test_execute_with_skipped_rows_shows_warning(self, app, client):
        """Cover the skipped-rows flash (routes line ~645)."""
        with app.app_context():
            uid = _make_user("ex_skipped@example.com")
        _login(client, uid)

        csv_data = b"Date,From,To,SE,PIC\nbaddate,EBNM,EBAW,0.5,0.5\n15/03/24,EBNM,EBAW,0.5,0.5\n"
        self._upload_csv(client, csv_data)
        rv = self._execute(client)
        # Redirect to history
        assert rv.status_code == 302

        with app.app_context():
            batch = LogbookImportBatch.query.filter_by(pilot_user_id=uid).first()
            assert batch is not None
            assert batch.skipped_count == 1
            assert batch.row_count == 1

    def test_execute_reimport_all_duplicates_shows_neutral_message(self, app, client):
        """Re-uploading an unchanged file is a normal move (e.g. testing, or
        clicking import twice by accident) — the resulting 'nothing new' flash
        must read as a neutral success, not a warning/error."""
        with app.app_context():
            uid = _make_user("ex_reimport@example.com")
        _login(client, uid)

        csv_data = b"Date,From,To,SE,PIC\n15/03/24,EBNM,EBAW,0.5,0.5\n16/03/24,EBAW,EBNM,0.8,0.8\n"

        self._upload_csv(client, csv_data)
        rv1 = self._execute(client)
        assert rv1.status_code == 302

        self._upload_csv(client, csv_data)
        rv2 = self._execute(client)
        assert rv2.status_code == 302

        with client.session_transaction() as sess:
            flashes = sess.get("_flashes", [])
        assert not any(cat == "warning" for cat, _msg in flashes)
        success_messages = [msg for cat, msg in flashes if cat == "success"]
        assert any("nothing new was imported" in msg for msg in success_messages)

        with app.app_context():
            assert Flight.query.filter_by(pic_user_id=uid).count() == 2

    def test_execute_reimport_appends_only_new_rows(self, app, client):
        """The realistic workflow: re-upload after appending rows to the
        source spreadsheet — only the new rows should be imported, and the
        message should read as a normal success, mentioning both counts."""
        with app.app_context():
            uid = _make_user("ex_reimport_append@example.com")
        _login(client, uid)

        csv_data = b"Date,From,To,SE,PIC\n15/03/24,EBNM,EBAW,0.5,0.5\n"
        self._upload_csv(client, csv_data)
        assert self._execute(client).status_code == 302

        # Re-upload with one new row appended.
        csv_data_2 = b"Date,From,To,SE,PIC\n15/03/24,EBNM,EBAW,0.5,0.5\n16/03/24,EBAW,EBNM,0.9,0.9\n"
        self._upload_csv(client, csv_data_2)
        rv2 = self._execute(client)
        assert rv2.status_code == 302

        with client.session_transaction() as sess:
            flashes = sess.get("_flashes", [])
        assert not any(cat == "warning" for cat, _msg in flashes)
        success_messages = [msg for cat, msg in flashes if cat == "success"]
        assert any("one new entry imported" in msg for msg in success_messages)

        with app.app_context():
            assert Flight.query.filter_by(pic_user_id=uid).count() == 2

    def test_execute_reimport_more_than_5_duplicates_truncates_detail(
        self, app, client
    ):
        """Cover the '… and N more' truncation branch for duplicate rows."""
        with app.app_context():
            uid = _make_user("ex_reimport_many@example.com")
        _login(client, uid)

        rows = "\n".join(f"1{d}/03/24,EBNM,EBAW,0.5,0.5" for d in range(1, 8))  # 7 rows
        csv_data = f"Date,From,To,SE,PIC\n{rows}\n".encode()

        self._upload_csv(client, csv_data)
        assert self._execute(client).status_code == 302

        self._upload_csv(client, csv_data)
        rv2 = self._execute(client)
        assert rv2.status_code == 302

        with client.session_transaction() as sess:
            flashes = sess.get("_flashes", [])
        info_messages = [msg for cat, msg in flashes if cat == "info"]
        assert any("and 2 more" in msg for msg in info_messages)

    def test_execute_updates_existing_mapping(self, app, client):
        """Cover the 'update saved mapping' branch (routes line ~586-590)."""
        with app.app_context():
            uid = _make_user("ex_updatemap@example.com")
        _login(client, uid)

        csv_data = b"Date,From,To,SE,PIC\n15/03/24,EBNM,EBAW,0.5,0.5\n"
        # First import — creates LogbookImportMapping
        self._upload_csv(client, csv_data)
        self._execute(client)

        # Second import with same file — existing mapping updated
        self._upload_csv(client, csv_data)
        rv = self._execute(client)
        assert rv.status_code == 302

        with app.app_context():
            mappings = LogbookImportMapping.query.filter_by(pilot_user_id=uid).all()
            # Should reuse the same mapping record (not create two)
            assert len(mappings) == 1

    def test_execute_tmp_file_not_found_redirects(self, app, client):
        """Cover the 'tmp file not found' path (routes line ~526-528)."""
        with app.app_context():
            uid = _make_user("ex_notmp@example.com")
        _login(client, uid)

        # Manually set a session with a non-existent tmp_path
        with client.session_transaction() as sess:
            sess["logbook_import"] = {
                "uid": uid,
                "tmp_path": "/nonexistent/file.csv",
                "original_filename": "file.csv",
                "norm_cols": ["date", "from"],
                "raw_cols": ["Date", "From"],
                "fingerprint": "abc123",
            }

        rv = client.post(
            "/pilot/logbook/import/execute",
            data={"mapping_date": "date", "mapping_from": "departure_place"},
        )
        assert rv.status_code == 302
        assert "/import" in rv.headers["Location"]

    def test_execute_total_mismatch_warning_flash(self, app, client):
        """Cover routes.py total_mismatch_warnings flash block (lines 959-971)."""
        with app.app_context():
            uid = _make_user("tm_flash@example.com")
        _login(client, uid)

        # SE=0.5 but Total Flight Time=1.5 — mismatch triggers warning
        csv_data = (
            b"Date,From,To,SE,PIC,Total Flight Time\n15/03/24,EBNM,EBAW,0.5,0.5,1.5\n"
        )
        self._upload_csv(client, csv_data)
        rv = self._execute(
            client,
            extra_form={"mapping_total flight time": "total_flight_time_check"},
        )
        assert rv.status_code == 302

        with client.session_transaction() as sess:
            flashes = sess.get("_flashes", [])
        warning_messages = [msg for cat, msg in flashes if cat == "warning"]
        assert any("total flight time" in m.lower() for m in warning_messages)

    def test_execute_total_mismatch_warning_flash_n_gt_3(self, app, client):
        """Cover the n>3 ellipsis branch of total_mismatch_warnings (line 969-970)."""
        with app.app_context():
            uid = _make_user("tm_flash4@example.com")
        _login(client, uid)

        # Four rows where total (2.0) doesn't match SE (0.5)
        csv_data = (
            b"Date,From,To,SE,PIC,Total Flight Time\n"
            b"15/03/24,EBNM,EBAW,0.5,0.5,2.0\n"
            b"16/03/24,EBNM,EBAW,0.5,0.5,2.0\n"
            b"17/03/24,EBNM,EBAW,0.5,0.5,2.0\n"
            b"18/03/24,EBNM,EBAW,0.5,0.5,2.0\n"
        )
        self._upload_csv(client, csv_data)
        rv = self._execute(
            client,
            extra_form={"mapping_total flight time": "total_flight_time_check"},
        )
        assert rv.status_code == 302

        with client.session_transaction() as sess:
            flashes = sess.get("_flashes", [])
        warning_messages = [msg for cat, msg in flashes if cat == "warning"]
        assert any("+1" in m for m in warning_messages)

    def test_execute_parse_warnings_flash(self, app, client):
        """Cover routes.py parse_warnings flash block (lines 667-674), including n>3 branch."""
        with app.app_context():
            uid = _make_user("pw_flash@example.com")
        _login(client, uid)

        # Four rows with bad "se" values — triggers the n > 3 ellipsis branch
        csv_data = (
            b"Date,From,To,SE,PIC\n"
            b"15/03/24,EBNM,EBAW,bad1,0.5\n"
            b"16/03/24,EBNM,EBAW,bad2,0.5\n"
            b"17/03/24,EBNM,EBAW,bad3,0.5\n"
            b"18/03/24,EBNM,EBAW,bad4,0.5\n"
        )
        self._upload_csv(client, csv_data)

        rv = self._execute(client)
        assert rv.status_code == 302

        with client.session_transaction() as sess:
            flashes = sess.get("_flashes", [])
        warning_messages = [msg for cat, msg in flashes if cat == "warning"]
        assert any("could not be parsed" in m for m in warning_messages)
        assert any("+1" in m for m in warning_messages)


# ── Service: CSV edge cases ───────────────────────────────────────────────────


class TestCSVEdgeCases:
    def test_latin1_csv_decoded(self):
        """Cover the latin-1 fallback (line 234-235)."""
        # é and è are valid latin-1 but invalid UTF-8 — need ≥4 columns to pass header detection
        row = b"Date,From,To,SE,PIC\r\n15/03/24,\xe9l\xe8ve,EBAW,0.5,0.5\r\n"
        pf = parse_file(row, "log.csv")
        assert len(pf.data_rows) == 1
        assert "date" in pf.norm_cols

    def test_csv_sniffer_fallback(self):
        """Cover the csv.Sniffer fallback (lines 240-241) using mock."""
        import csv as _csv
        from unittest.mock import patch

        csv_data = b"Date,From,To,SE,PIC\n15/03/24,EBNM,EBAW,0.5,0.5\n"
        with patch.object(
            _csv.Sniffer, "sniff", side_effect=_csv.Error("cant determine")
        ):
            pf = parse_file(csv_data, "log.csv")
        assert "date" in pf.norm_cols

    def test_csv_error_from_reader_raises_value_error(self):
        # An embedded newline inside an unquoted field with a sniffed dialect
        # that doesn't expect it makes the stdlib csv reader itself raise
        # csv.Error — found by the fuzz_logbook_parse_file harness fuzzing
        # raw uploaded CSV bytes. Must surface as the documented ValueError,
        # not an unhandled 500.
        data = bytes.fromhex("3d000000000000000000000d000000")
        with pytest.raises(ValueError, match="Could not parse CSV file"):
            parse_file(data, "log.csv")


class TestParseIntEdgeCases:
    def test_negative_int_returns_none(self):
        from pilots.logbook_import import (
            parse_int_value,  # pyright: ignore[reportMissingImports]
        )

        assert parse_int_value(-1) is None

    def test_none_returns_none(self):
        from pilots.logbook_import import (
            parse_int_value,  # pyright: ignore[reportMissingImports]
        )

        assert parse_int_value(None) is None  # type: ignore[arg-type]


# ── Route: remaining edge cases ───────────────────────────────────────────────


class TestImportRouteEdgeCases:
    def test_upload_file_too_large_returns_422(self, app, client):
        """Cover file-too-large branch (routes line 465-466)."""
        with app.app_context():
            uid = _make_user("toolarge@example.com")
        _login(client, uid)

        big_data = b"x" * (11 * 1024 * 1024)  # 11 MB
        rv = client.post(
            "/pilot/logbook/import",
            data={"logbook_file": (io.BytesIO(big_data), "big.csv")},
            content_type="multipart/form-data",
        )
        assert rv.status_code == 422

    def test_upload_unparseable_csv_returns_422(self, app, client):
        """Cover parse_file ValueError in import_upload (routes line 470-472)."""
        with app.app_context():
            uid = _make_user("badcsv@example.com")
        _login(client, uid)

        # All-numeric rows → header detection fails → ValueError
        bad_csv = b"1.0,2.0,3.0,4.0,5.0\n6.0,7.0,8.0,9.0,10.0\n"
        rv = client.post(
            "/pilot/logbook/import",
            data={"logbook_file": (io.BytesIO(bad_csv), "bad.csv")},
            content_type="multipart/form-data",
        )
        assert rv.status_code == 422

    def test_upload_twice_cleans_previous_tmp(self, app, client):
        """Cover _cleanup_previous_tmp when a tmp file exists (routes line 431-436)."""
        with app.app_context():
            uid = _make_user("twoupload@example.com")
        _login(client, uid)

        csv_data = b"Date,From,To,SE,PIC\n15/03/24,EBNM,EBAW,0.5,0.5\n"
        # First upload — creates tmp file
        rv1 = client.post(
            "/pilot/logbook/import",
            data={"logbook_file": (io.BytesIO(csv_data), "log.csv")},
            content_type="multipart/form-data",
        )
        assert rv1.status_code == 200

        # Get the tmp path from session
        with client.session_transaction() as sess:
            first_tmp = sess.get("logbook_import", {}).get("tmp_path")
        assert first_tmp and os.path.isfile(first_tmp)

        # Second upload — should delete the first tmp
        rv2 = client.post(
            "/pilot/logbook/import",
            data={"logbook_file": (io.BytesIO(csv_data), "log2.csv")},
            content_type="multipart/form-data",
        )
        assert rv2.status_code == 200
        # Previous tmp should be gone
        assert not os.path.isfile(first_tmp)

    def test_cleanup_oserror_is_silenced(self, app, client):
        """Cover OSError branch in _cleanup_previous_tmp (routes lines 438-439)."""
        with app.app_context():
            uid = _make_user("cleanup_oserror@example.com")
        _login(client, uid)

        csv_data = b"Date,From,To,SE,PIC\n15/03/24,EBNM,EBAW,0.5,0.5\n"
        # First upload creates a tmp file in session
        rv1 = client.post(
            "/pilot/logbook/import",
            data={"logbook_file": (io.BytesIO(csv_data), "log.csv")},
            content_type="multipart/form-data",
        )
        assert rv1.status_code == 200

        # Second upload triggers cleanup; os.remove raises OSError — must not crash
        from unittest.mock import patch

        with patch("pilots.routes.os.remove", side_effect=OSError("locked")):
            rv2 = client.post(
                "/pilot/logbook/import",
                data={"logbook_file": (io.BytesIO(csv_data), "log2.csv")},
                content_type="multipart/form-data",
            )
        assert rv2.status_code == 200

    def test_execute_reparse_fails_on_no_date_mapped_redirects(self, app, client):
        """Cover lines 545-547: re-parse fails when no date mapped."""
        with app.app_context():
            uid = _make_user("reparse_fail@example.com")
        _login(client, uid)

        # Set session pointing to a file with invalid content (no header)
        with tempfile.NamedTemporaryFile(suffix=".csv", delete=False) as f:
            f.write(b"1.0,2.0,3.0,4.0,5.0\n6.0,7.0,8.0,9.0,10.0\n")
            tmp = f.name

        with client.session_transaction() as sess:
            sess["logbook_import"] = {
                "uid": uid,
                "tmp_path": tmp,
                "original_filename": "bad.csv",
                "norm_cols": ["date", "from"],
                "raw_cols": ["Date", "From"],
                "fingerprint": "abc",
            }

        # Submit with no date column → triggers re-parse → parse fails → redirect
        rv = client.post(
            "/pilot/logbook/import/execute",
            data={"mapping_date": "ignore", "mapping_from": "departure_place"},
        )
        assert rv.status_code == 302
        assert "/import" in rv.headers["Location"]

        if os.path.isfile(tmp):
            os.remove(tmp)

    def test_execute_main_reparse_fails_redirects(self, app, client):
        """Cover lines 577-580: re-parse fails in main execute path."""
        with app.app_context():
            uid = _make_user("main_reparse_fail@example.com")
        _login(client, uid)

        with tempfile.NamedTemporaryFile(suffix=".csv", delete=False) as f:
            f.write(b"1.0,2.0,3.0,4.0,5.0\n6.0,7.0,8.0,9.0,10.0\n")
            tmp = f.name

        with client.session_transaction() as sess:
            sess["logbook_import"] = {
                "uid": uid,
                "tmp_path": tmp,
                "original_filename": "bad.csv",
                "norm_cols": ["date", "from"],
                "raw_cols": ["Date", "From"],
                "fingerprint": "abc",
            }

        # Submit WITH date mapped → skips no-date validation → hits main reparse → fails
        rv = client.post(
            "/pilot/logbook/import/execute",
            data={"mapping_date": "date", "mapping_from": "departure_place"},
        )
        assert rv.status_code == 302
        assert "/import" in rv.headers["Location"]

        if os.path.isfile(tmp):
            os.remove(tmp)

    def test_execute_more_than_5_skipped_rows(self, app, client):
        """Cover the '… and X more' suffix (routes line 647)."""
        with app.app_context():
            uid = _make_user("manyskipped@example.com")
        _login(client, uid)

        # 6 rows with bad dates + 1 good row
        bad_rows = "\n".join(f"baddate{i},EBNM,EBAW,0.5,0.5" for i in range(6))
        csv_data = (
            f"Date,From,To,SE,PIC\n{bad_rows}\n15/03/24,EBNM,EBAW,0.5,0.5\n".encode()
        )

        client.post(
            "/pilot/logbook/import",
            data={"logbook_file": (io.BytesIO(csv_data), "log.csv")},
            content_type="multipart/form-data",
        )
        rv = client.post(
            "/pilot/logbook/import/execute",
            data={
                "mapping_date": "date",
                "mapping_from": "departure_place",
                "mapping_to": "arrival_place",
                "mapping_se": "single_pilot_se",
                "mapping_pic": "function_pic",
            },
        )
        assert rv.status_code == 302

        with app.app_context():
            batch = LogbookImportBatch.query.filter_by(pilot_user_id=uid).first()
            assert batch is not None
            assert batch.skipped_count == 6

    def test_execute_osremove_oserror_handled(self, app, client):
        """Cover OSError on os.remove(tmp_path) (routes line 630-631)."""
        from unittest.mock import patch

        with app.app_context():
            uid = _make_user("removeerr@example.com")
        _login(client, uid)

        csv_data = b"Date,From,To,SE,PIC\n15/03/24,EBNM,EBAW,0.5,0.5\n"
        client.post(
            "/pilot/logbook/import",
            data={"logbook_file": (io.BytesIO(csv_data), "log.csv")},
            content_type="multipart/form-data",
        )

        with patch("os.remove", side_effect=OSError("disk busy")):
            rv = client.post(
                "/pilot/logbook/import/execute",
                data={
                    "mapping_date": "date",
                    "mapping_from": "departure_place",
                    "mapping_to": "arrival_place",
                    "mapping_se": "single_pilot_se",
                    "mapping_pic": "function_pic",
                },
            )
        # Even with OSError on remove, import should succeed
        assert rv.status_code == 302
        assert "history" in rv.headers["Location"]


# ── Group-header detection ────────────────────────────────────────────────────


def _make_xlsx_with_merges(
    group_row: list[tuple[str, int]],  # [(label, span), ...]
    header_row: list[str],
    data_rows: list[list] | None = None,
) -> bytes:
    """Build an xlsx with a merged group-header row followed by a column-name row.

    *group_row* is a list of (label, span) pairs — each label occupies *span*
    consecutive columns; an empty label ("") writes no value but still advances
    the column pointer.
    """
    import openpyxl  # pyright: ignore[reportMissingImports]

    wb = openpyxl.Workbook()
    ws = wb.active

    # Write group row with merged cells
    col = 1
    for label, span in group_row:
        if label:
            ws.cell(row=1, column=col, value=label)
            if span > 1:
                ws.merge_cells(
                    start_row=1,
                    start_column=col,
                    end_row=1,
                    end_column=col + span - 1,
                )
        col += span

    # Write header row
    for j, name in enumerate(header_row, start=1):
        ws.cell(row=2, column=j, value=name)

    for row in data_rows or []:
        ws.append(row)

    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return buf.read()


class TestMergeLabelMap:
    @staticmethod
    def _map(ws):
        """Save the sheet as an .xlsx and read it back the way imports do:
        rows read-only, merged ranges from the sheet's XML."""
        import io

        import openpyxl  # pyright: ignore[reportMissingImports]
        from pilots.logbook_import import _merged_ranges, _read_rows

        buffer = io.BytesIO()
        ws.parent.save(buffer)
        data = buffer.getvalue()
        wb = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)
        rows = _read_rows(wb[ws.title])
        wb.close()
        return _merge_label_map(_merged_ranges(data, ws.title), rows)

    def _ws_with_merges(
        self, group_row: list[tuple[str, int]]
    ):  # returns openpyxl worksheet
        import openpyxl  # pyright: ignore[reportMissingImports]

        wb = openpyxl.Workbook()
        ws = wb.active
        col = 1
        for label, span in group_row:
            if label:
                ws.cell(row=1, column=col, value=label)
                if span > 1:
                    ws.merge_cells(
                        start_row=1,
                        start_column=col,
                        end_row=1,
                        end_column=col + span - 1,
                    )
            col += span
        return ws

    def test_single_merged_region(self):
        ws = self._ws_with_merges([("DEPARTURE & ARRIVAL", 4)])
        m = self._map(ws)
        assert m[(0, 0)] == "DEPARTURE & ARRIVAL"
        assert m[(0, 1)] == "DEPARTURE & ARRIVAL"
        assert m[(0, 2)] == "DEPARTURE & ARRIVAL"
        assert m[(0, 3)] == "DEPARTURE & ARRIVAL"
        assert (0, 4) not in m

    def test_two_disjoint_merged_regions(self):
        ws = self._ws_with_merges([("GROUP A", 2), ("GROUP B", 3)])
        m = self._map(ws)
        assert m[(0, 0)] == "GROUP A"
        assert m[(0, 1)] == "GROUP A"
        assert m[(0, 2)] == "GROUP B"
        assert m[(0, 3)] == "GROUP B"
        assert m[(0, 4)] == "GROUP B"

    def test_empty_label_merge_excluded(self):
        ws = self._ws_with_merges([("", 3), ("LANDINGS", 2)])
        m = self._map(ws)
        # Empty-label region excluded; only LANDINGS present (cols 3-4, 0-based)
        assert (0, 0) not in m
        assert (0, 1) not in m
        assert (0, 2) not in m
        assert m[(0, 3)] == "LANDINGS"
        assert m[(0, 4)] == "LANDINGS"

    def test_no_merged_cells_returns_empty(self):
        import openpyxl  # pyright: ignore[reportMissingImports]

        wb = openpyxl.Workbook()
        ws = wb.active
        ws["A1"] = "DATE"
        ws["B1"] = "FROM"
        m = self._map(ws)
        assert m == {}

    def test_merged_region_with_none_value_excluded(self):
        """Merged region whose top-left cell is None → skipped (line 295)."""
        import openpyxl  # pyright: ignore[reportMissingImports]

        wb = openpyxl.Workbook()
        ws = wb.active
        # A1:C1 merged but left empty (None value) → must be excluded
        ws.merge_cells("A1:C1")
        # D1:E1 merged with a label → must be included
        ws["D1"] = "LANDINGS"
        ws.merge_cells("D1:E1")

        m = self._map(ws)
        assert (0, 0) not in m
        assert (0, 1) not in m
        assert (0, 2) not in m
        assert m[(0, 3)] == "LANDINGS"
        assert m[(0, 4)] == "LANDINGS"


class TestGroupLabelsFromMap:
    def test_returns_labels_for_known_cols(self):
        m = {(1, 0): "GRP A", (1, 1): "GRP A", (1, 2): "GRP B"}
        labels = _group_labels_from_map(m, row_idx=1, width=4)
        assert labels == ["GRP A", "GRP A", "GRP B", ""]

    def test_empty_map_returns_all_empty(self):
        labels = _group_labels_from_map({}, row_idx=0, width=3)
        assert labels == ["", "", ""]

    def test_width_zero_returns_empty_list(self):
        assert _group_labels_from_map({(0, 0): "X"}, row_idx=0, width=0) == []


class TestGroupLabelsHeuristic:
    def test_sparse_row_forward_filled(self):
        row = ["DEPARTURE & ARRIVAL", None, None, None, "LANDINGS", None]
        labels = _group_labels_heuristic(row, width=6)
        assert labels == [
            "DEPARTURE & ARRIVAL",
            "DEPARTURE & ARRIVAL",
            "DEPARTURE & ARRIVAL",
            "DEPARTURE & ARRIVAL",
            "LANDINGS",
            "LANDINGS",
        ]

    def test_no_span_returns_none(self):
        # Every cell immediately follows the previous — no gap
        row = ["DATE", "FROM", "TO", "SE"]
        assert _group_labels_heuristic(row, width=4) is None

    def test_single_nonempty_returns_none(self):
        row = ["TITLE", None, None, None]
        assert _group_labels_heuristic(row, width=4) is None

    def test_empty_row_returns_none(self):
        assert _group_labels_heuristic([None, None, None], width=3) is None

    def test_width_wider_than_row_pads_with_last(self):
        row = ["GRP A", None, "GRP B"]
        labels = _group_labels_heuristic(row, width=5)
        assert labels is not None
        assert labels[0] == "GRP A"
        assert labels[2] == "GRP B"
        # Padding beyond row end continues last value
        assert labels[3] == "GRP B"
        assert labels[4] == "GRP B"

    def test_two_adjacent_values_not_a_span(self):
        # "A" at col 0 and "B" at col 1 — no gap, not a group row
        row = ["A", "B", None, None]
        assert _group_labels_heuristic(row, width=4) is None


class TestApplyGroupLabels:
    def test_prepends_label_to_col(self):
        result = _apply_group_labels(["GRP A", "GRP A", ""], ["FROM", "TIME", "DATE"])
        assert result == ["GRP A FROM", "GRP A TIME", "DATE"]

    def test_empty_label_leaves_col_unchanged(self):
        result = _apply_group_labels(["", "GRP"], ["DATE", "FROM"])
        assert result == ["DATE", "GRP FROM"]

    def test_empty_col_uses_label_only(self):
        result = _apply_group_labels(["GRP", ""], ["", "DATE"])
        assert result == ["GRP", "DATE"]

    def test_both_empty_produces_empty_string(self):
        result = _apply_group_labels([""], [""])
        assert result == [""]

    def test_group_labels_shorter_than_header(self):
        # Extra header columns beyond group_labels length get no prefix
        result = _apply_group_labels(["GRP"], ["FROM", "TIME", "TO"])
        assert result == ["GRP FROM", "TIME", "TO"]


class TestGroupHeaderExcelIntegration:
    """End-to-end: parse_file on an xlsx with merged group headers."""

    def test_easa_logbook_style_columns_resolved(self):
        data = _make_xlsx_with_merges(
            group_row=[
                ("DEPARTURE & ARRIVAL", 4),
                ("LANDINGS", 2),
                ("AIRCRAFT CATEGORY", 2),
            ],
            header_row=["FROM", "TIME", "TO", "TIME", "DAY", "NIGHT", "SE", "ME"],
            data_rows=[["EBNM", "09:00", "EBAW", "10:30", "1", "0", "0.5", "0.0"]],
        )
        pf = parse_file(data, "log.xlsx")
        assert pf.header_row_index == 1
        assert "departure & arrival from" in pf.norm_cols
        assert "departure & arrival time" in pf.norm_cols
        assert "departure & arrival time_2" in pf.norm_cols
        assert "departure & arrival to" in pf.norm_cols
        assert "landings day" in pf.norm_cols
        assert "landings night" in pf.norm_cols
        assert "aircraft category se" in pf.norm_cols
        assert "aircraft category me" in pf.norm_cols

    def test_no_group_row_parses_normally(self):
        import openpyxl  # pyright: ignore[reportMissingImports]

        wb = openpyxl.Workbook()
        ws = wb.active
        ws.append(["Date", "From", "To", "SE", "PIC"])
        ws.append(["15/03/24", "EBNM", "EBAW", "0.5", "Smith"])
        buf = io.BytesIO()
        wb.save(buf)
        buf.seek(0)

        pf = parse_file(buf.read(), "log.xlsx")
        assert pf.header_row_index == 0
        assert pf.norm_cols == ["date", "from", "to", "se", "pic"]
        assert len(pf.data_rows) == 1

    def test_group_row_all_empty_ignored(self):
        """A row of entirely empty merges above the header is treated as no group row."""
        data = _make_xlsx_with_merges(
            group_row=[("", 4)],
            header_row=["Date", "From", "To", "SE"],
            data_rows=[],
        )
        pf = parse_file(data, "log.xlsx")
        # Group labels all empty → no prepending
        assert pf.norm_cols == ["date", "from", "to", "se"]

    def test_duplicate_prefixed_columns_disambiguated(self):
        """Two TIME columns under the same group span → disambiguated as _2."""
        data = _make_xlsx_with_merges(
            group_row=[("DEPARTURE & ARRIVAL", 4)],
            header_row=["FROM", "TIME", "TO", "TIME"],
            data_rows=[],
        )
        pf = parse_file(data, "log.xlsx")
        assert "departure & arrival time" in pf.norm_cols
        assert "departure & arrival time_2" in pf.norm_cols

    def test_second_load_exception_falls_back_gracefully(self):
        """Exception in the second load_workbook call is silenced (lines 385-386)."""
        from unittest.mock import patch

        import openpyxl  # pyright: ignore[reportMissingImports]

        wb = openpyxl.Workbook()
        ws = wb.active
        ws.append(["Date", "From", "To", "SE", "PIC"])
        ws.append(["15/03/24", "EBNM", "EBAW", "0.5", "Smith"])
        buf = io.BytesIO()
        wb.save(buf)
        buf.seek(0)
        data = buf.read()

        call_count: list[int] = [0]
        real_load = openpyxl.load_workbook

        def fail_on_second(*args, **kwargs):
            call_count[0] += 1
            if call_count[0] == 2:
                raise RuntimeError("simulated second-load failure")
            return real_load(*args, **kwargs)

        with patch("pilots.logbook_import.openpyxl.load_workbook", fail_on_second):
            pf = parse_file(data, "log.xlsx")

        # Parsing still succeeds, just without group-label enrichment
        assert "date" in pf.norm_cols
        assert len(pf.data_rows) == 1

    def test_alias_mapping_resolves_group_prefixed_columns(self):
        from pilots.logbook_import import (
            _alias_mapping,  # pyright: ignore[reportMissingImports]
        )

        data = _make_xlsx_with_merges(
            group_row=[("DEPARTURE & ARRIVAL", 4), ("LANDINGS", 2)],
            header_row=["FROM", "TIME", "TO", "TIME", "DAY", "NIGHT"],
            data_rows=[],
        )
        pf = parse_file(data, "log.xlsx")
        mapping = _alias_mapping(pf.norm_cols)
        assert mapping["departure & arrival from"] == "departure_place"
        assert mapping["departure & arrival time"] == "departure_time"
        assert mapping["departure & arrival time_2"] == "arrival_time"
        assert mapping["departure & arrival to"] == "arrival_place"
        assert mapping["landings day"] == "landings_day"
        assert mapping["landings night"] == "landings_night"


class TestGroupHeaderCsvHeuristic:
    """CSV files use the forward-fill heuristic (no merge metadata)."""

    def _make_csv(self, rows: list[list]) -> bytes:
        lines = [",".join(str(c) if c is not None else "" for c in row) for row in rows]
        return "\n".join(lines).encode()

    def test_csv_sparse_group_row_applied(self):
        data = self._make_csv(
            [
                # Sparse row: values at cols 0 and 4 with gaps → qualifies as group row
                ["DEPARTURE & ARRIVAL", "", "", "", "LANDINGS", ""],
                ["FROM", "TIME", "TO", "TIME", "DAY", "NIGHT"],
                ["EBNM", "09:00", "EBAW", "10:30", "1", "0"],
            ]
        )
        pf = parse_file(data, "log.csv")
        assert pf.header_row_index == 1
        assert "departure & arrival from" in pf.norm_cols
        assert "landings day" in pf.norm_cols
        assert "landings night" in pf.norm_cols

    def test_csv_dense_group_row_not_applied(self):
        """A dense row (no gaps) is not treated as a group row."""
        data = self._make_csv(
            [
                ["DATE", "FROM", "TO", "SE", "PIC"],
                ["15/03/24", "EBNM", "EBAW", "0.5", "Smith"],
            ]
        )
        pf = parse_file(data, "log.csv")
        assert pf.header_row_index == 0
        # No group prepending — column names unchanged
        assert "date" in pf.norm_cols
        assert "from" in pf.norm_cols


class TestPickBestExcelSheet:
    """_pick_best_excel_sheet selects the right sheet in multi-sheet workbooks."""

    def _make_multisheet_xlsx(
        self,
        sheets: list[tuple[str, list[list]]],
        active_idx: int = 0,
    ) -> bytes:
        import openpyxl  # pyright: ignore[reportMissingImports]

        wb = openpyxl.Workbook()
        for i, (name, rows) in enumerate(sheets):
            if i == 0:
                ws = wb.active
                ws.title = name  # type: ignore[union-attr]
            else:
                ws = wb.create_sheet(name)
            for row in rows:
                ws.append(row)  # type: ignore[union-attr]
        wb.active = wb.worksheets[active_idx]
        buf = io.BytesIO()
        wb.save(buf)
        buf.seek(0)
        return buf.read()

    def test_preferred_name_wins_over_active_sheet(self):
        """Sheet named 'Logbook' is chosen even when 'Stats' is the active sheet."""
        data = self._make_multisheet_xlsx(
            sheets=[
                (
                    "Logbook",
                    [["Date", "From", "To", "SE"], ["15/03/24", "EBNM", "EBAW", "0.5"]],
                ),
                ("Stats", [["Total", "Day", "Night"], ["1:00", "0:30", "0:30"]]),
            ],
            active_idx=1,  # Stats is active
        )
        pf = parse_file(data, "log.xlsx")
        assert pf.header_row_index == 0
        assert "date" in pf.norm_cols
        assert "from" in pf.norm_cols
        assert len(pf.data_rows) == 1

    def test_preferred_name_case_insensitive(self):
        """Sheet named 'LOGBOOK' (upper-case) is still preferred."""
        data = self._make_multisheet_xlsx(
            sheets=[
                (
                    "LOGBOOK",
                    [["Date", "From", "To", "SE"], ["15/03/24", "EBNM", "EBAW", "0.5"]],
                ),
                ("Summary", [["Info"], ["x"]]),
            ],
            active_idx=1,
        )
        pf = parse_file(data, "log.xlsx")
        assert "date" in pf.norm_cols

    def test_score_fallback_picks_most_aliased_sheet(self):
        """When no preferred name, the sheet with more alias matches is chosen."""
        data = self._make_multisheet_xlsx(
            sheets=[
                ("Summary", [["Total", "Day", "Night"], ["1:00", "0:30", "0:30"]]),
                (
                    "Flights",
                    [
                        ["Date", "From", "To", "SE", "PIC"],
                        ["15/03/24", "EBNM", "EBAW", "0.5", "Smith"],
                    ],
                ),
            ],
            active_idx=0,  # Summary is active
        )
        pf = parse_file(data, "log.xlsx")
        # "Flights" matches preferred names list
        assert "date" in pf.norm_cols

    def test_single_sheet_workbook_unaffected(self):
        """A workbook with one sheet still works as before."""
        data = self._make_multisheet_xlsx(
            sheets=[
                (
                    "Sheet1",
                    [
                        ["Date", "From", "To", "SE", "PIC"],
                        ["15/03/24", "EBNM", "EBAW", "0.5", "Smith"],
                    ],
                )
            ],
        )
        pf = parse_file(data, "log.xlsx")
        assert "date" in pf.norm_cols
        assert len(pf.data_rows) == 1

    def test_merge_map_uses_correct_sheet(self):
        """The merge map is built from the selected sheet, not the active sheet.

        Workbook: 'Logbook' has merged group headers; 'Stats' is active and has none.
        After picking 'Logbook', group-prefixed column names must be present.
        """
        import openpyxl  # pyright: ignore[reportMissingImports]

        wb = openpyxl.Workbook()
        # Sheet 0: Logbook (with merged group header)
        ws_log = wb.active
        ws_log.title = "Logbook"  # type: ignore[union-attr]
        ws_log.append(["DEPARTURE & ARRIVAL", None, None, None])  # type: ignore[union-attr]
        ws_log.merge_cells("A1:D1")
        ws_log.append(["FROM", "TIME", "TO", "TIME"])  # type: ignore[union-attr]
        ws_log.append(["EBNM", "09:00", "EBAW", "10:30"])  # type: ignore[union-attr]
        # Sheet 1: Stats (active, no logbook columns)
        ws_stats = wb.create_sheet("Stats")
        ws_stats.append(["Total", "Day", "Night"])
        wb.active = wb.worksheets[1]
        buf = io.BytesIO()
        wb.save(buf)
        buf.seek(0)

        pf = parse_file(buf.read(), "log.xlsx")
        assert "departure & arrival from" in pf.norm_cols
        assert "departure & arrival time" in pf.norm_cols
        assert "departure & arrival to" in pf.norm_cols


# ── Import triggers aircraft log linking when managed aircraft matches ─────────


class TestImportExecuteAircraftLink:
    """Covers pilots/routes.py: db.session.commit() and flash when ac_created > 0."""

    def _upload_csv(self, client, csv_bytes: bytes):
        return client.post(
            "/pilot/logbook/import",
            data={"logbook_file": (io.BytesIO(csv_bytes), "log.csv")},
            content_type="multipart/form-data",
        )

    def _execute(self, client, extra: dict | None = None):
        form = {
            "mapping_date": "date",
            "mapping_from": "departure_place",
            "mapping_to": "arrival_place",
            "mapping_reg": "aircraft_registration",
            "mapping_se": "single_pilot_se",
            "mapping_pic": "function_pic",
        }
        if extra:
            form.update(extra)
        return client.post("/pilot/logbook/import/execute", data=form)

    def test_creates_flight_entry_and_flashes_info(self, app, client):
        with app.app_context():
            user = User(
                email="aclink_exec@example.com",
                password_hash=_pw_hash.hash("pw"),
                is_active=True,
            )
            db.session.add(user)
            db.session.flush()
            tenant = Tenant(name="AC Link Exec Hangar")
            db.session.add(tenant)
            db.session.flush()
            db.session.add(
                TenantUser(user_id=user.id, tenant_id=tenant.id, role=Role.OWNER)
            )
            ac = Aircraft(
                registration="OO-TST",
                tenant_id=tenant.id,
                make="Cessna",
                model="172S",
                flight_counter_offset=0.3,
            )
            db.session.add(ac)
            db.session.commit()
            uid = user.id
            ac_id = ac.id

        with client.session_transaction() as sess:
            sess["user_id"] = uid
            sess["pilot_access"] = True

        csv_data = b"Date,From,To,Reg,SE,PIC\n15/03/24,EBBR,EBOS,OO-TST,0.8,0.8\n"
        rv1 = self._upload_csv(client, csv_data)
        assert rv1.status_code == 200

        rv2 = self._execute(client)
        assert rv2.status_code == 302

        with app.app_context():
            flight = Flight.query.filter_by(aircraft_id=ac_id).first()
            assert flight is not None
            assert flight.source == "logbook_import"

        with client.session_transaction() as sess:
            flashes = sess.get("_flashes", [])
        info_msgs = [msg for cat, msg in flashes if cat == "info"]
        assert any("aircraft log entr" in m for m in info_msgs)

    def test_does_not_link_to_another_tenants_aircraft(self, app, client):
        """A registration collision with another tenant's aircraft must not
        create a Flight (and crew access) onto that other tenant's
        fleet — the match is scoped to the importing pilot's own tenant(s)."""
        with app.app_context():
            user = User(
                email="aclink_crosstenant@example.com",
                password_hash=_pw_hash.hash("pw"),
                is_active=True,
            )
            db.session.add(user)
            db.session.flush()
            own_tenant = Tenant(name="Own Hangar")
            db.session.add(own_tenant)
            db.session.flush()
            db.session.add(
                TenantUser(user_id=user.id, tenant_id=own_tenant.id, role=Role.OWNER)
            )
            other_tenant = Tenant(name="Other Hangar")
            db.session.add(other_tenant)
            db.session.flush()
            other_ac = Aircraft(
                registration="OO-TST",
                tenant_id=other_tenant.id,
                make="Cessna",
                model="172S",
                flight_counter_offset=0.3,
            )
            db.session.add(other_ac)
            db.session.commit()
            uid = user.id
            other_ac_id = other_ac.id

        with client.session_transaction() as sess:
            sess["user_id"] = uid
            sess["pilot_access"] = True

        csv_data = b"Date,From,To,Reg,SE,PIC\n15/03/24,EBBR,EBOS,OO-TST,0.8,0.8\n"
        rv1 = self._upload_csv(client, csv_data)
        assert rv1.status_code == 200

        rv2 = self._execute(client)
        assert rv2.status_code == 302

        with app.app_context():
            assert Flight.query.filter_by(aircraft_id=other_ac_id).first() is None
            entry = Flight.query.filter_by(pic_user_id=uid).first()
            assert entry is not None
            # Not promoted — stays a standalone row (aircraft_id NULL), never
            # linked to another tenant's aircraft.
            assert entry.aircraft_id is None


# ── Near-match conflict detection (possible corrections) ───────────────────────


class TestParseRowDate:
    def test_returns_none_when_no_date_mapped(self):
        assert _parse_row_date(["15/03/24"], {"col": "ignore"}, {"col": 0}) is None


class TestConflictScoring:
    def test_kwargs_duration_sums_components(self):
        kwargs = {"single_pilot_se": 0.5, "single_pilot_me": 0.3, "multi_pilot": None}
        assert _kwargs_duration(kwargs) == 0.8

    def test_kwargs_duration_none_when_all_missing(self):
        assert _kwargs_duration({}) is None

    def _entry(self, app, **kw):
        defaults: dict = {
            "pic_user_id": 1,
            "date": date(2024, 3, 15),
            "other_aircraft_registration": None,
            "departure_icao": None,
            "arrival_icao": None,
            "departure_time": None,
            "arrival_time": None,
            "single_pilot_se": None,
            "single_pilot_me": None,
            "multi_pilot": None,
            "landings_day": None,
            "landings_night": None,
        }
        defaults.update(kw)
        return Flight(**defaults)

    def test_score_full_match(self, app):
        with app.app_context():
            existing = self._entry(
                app,
                other_aircraft_registration="OO-ABC",
                departure_icao="EBNM",
                arrival_icao="EBAW",
                departure_time=time(9, 0),
                arrival_time=time(10, 0),
                single_pilot_se=1.0,
                landings_day=1,
                landings_night=0,
            )
            kwargs = {
                "other_aircraft_registration": "oo-abc",
                "departure_icao": "ebnm",
                "arrival_icao": "ebaw",
                "departure_time": time(9, 0),
                "arrival_time": time(10, 0),
                "single_pilot_se": 1.0,
                "landings_day": 1,
                "landings_night": 0,
            }
            assert _score_candidate(kwargs, existing) == 7

    def test_score_same_pair_graduated_tiers(self, app):
        """existing.departure_time set — scored against the new row's
        departure_time with a ring width of 1/3 of flight_counter_offset
        (6min at the 0.3h default, which this standalone row — no managed
        aircraft — falls back to). Matches pilots' actual logging precision
        (0.1h/6min increments): an ordinary rounding difference should land
        in the generous ring, not the stingy one a flat few-minutes
        tolerance would put it in."""
        with app.app_context():
            existing = self._entry(app, departure_time=time(9, 0))
            assert _score_candidate({"departure_time": time(9, 0)}, existing) == 1.0
            assert _score_candidate({"departure_time": time(9, 6)}, existing) == 0.75
            assert _score_candidate({"departure_time": time(9, 12)}, existing) == 0.5
            assert _score_candidate({"departure_time": time(9, 13)}, existing) == 0.0

    def test_score_cross_pair_fallback_against_airframe_placeholder(self, app):
        """existing.departure_time absent but existing.takeoff_time set (a
        row created by an airframe import, on a managed aircraft) — block-off
        is expected anywhere within the aircraft's own flight_counter_offset
        *before* takeoff_time, the mirror image of
        flights.airframe_import._score_airframe_candidate's fallback in the
        other direction."""
        with app.app_context():
            tenant = Tenant(name="Cross-pair Hangar")
            db.session.add(tenant)
            db.session.flush()
            ac = Aircraft(
                registration="OO-XPF",
                tenant_id=tenant.id,
                make="Cessna",
                model="172S",
                flight_counter_offset=0.3,
            )
            db.session.add(ac)
            db.session.flush()
            existing = self._entry(app, departure_time=None, takeoff_time=time(9, 18))
            # Relationship assignment (not the raw aircraft_id FK column) so
            # existing.aircraft resolves without needing to persist this
            # scoring-only fixture — matches how every sibling test here
            # builds a transient Flight and never commits it.
            existing.aircraft = ac

            # Window is takeoff_time(9:18) - 18min = 9:00 up to 9:18.
            assert _score_candidate({"departure_time": time(9, 0)}, existing) == 1.0
            assert _score_candidate({"departure_time": time(9, 12)}, existing) == 1.0
            assert _score_candidate({"departure_time": time(8, 54)}, existing) == 0.75
            assert _score_candidate({"departure_time": time(8, 48)}, existing) == 0.5
            assert _score_candidate({"departure_time": time(8, 47)}, existing) == 0.0

    def test_score_arrival_cross_pair_fallback_shifts_later(self, app):
        """Mirror of the departure/takeoff case above, on the arrival side:
        existing.arrival_time absent but existing.landing_time set — block-on
        is expected within flight_counter_offset *after* landing_time (wheels-
        down happens before block-on/engine-off, the opposite direction from
        departure/takeoff)."""
        with app.app_context():
            tenant = Tenant(name="Cross-pair Landing Hangar")
            db.session.add(tenant)
            db.session.flush()
            ac = Aircraft(
                registration="OO-XPG",
                tenant_id=tenant.id,
                make="Cessna",
                model="172S",
                flight_counter_offset=0.3,
            )
            db.session.add(ac)
            db.session.flush()
            existing = self._entry(app, arrival_time=None, landing_time=time(10, 0))
            existing.aircraft = ac

            # Window is landing_time(10:00) up to 10:00 + 18min = 10:18.
            assert _score_candidate({"arrival_time": time(10, 18)}, existing) == 1.0
            assert _score_candidate({"arrival_time": time(10, 6)}, existing) == 1.0
            assert _score_candidate({"arrival_time": time(10, 24)}, existing) == 0.75
            assert _score_candidate({"arrival_time": time(10, 30)}, existing) == 0.5
            assert _score_candidate({"arrival_time": time(10, 31)}, existing) == 0.0

    def test_score_cross_pair_fallback_needs_an_aircraft_for_the_offset(self, app):
        """A standalone existing row (no aircraft_id — e.g. a rental logged
        nowhere else) has no flight_counter_offset to fall back to, so the
        cross-pair comparison is skipped entirely rather than guessing one."""
        with app.app_context():
            existing = self._entry(
                app, aircraft_id=None, departure_time=None, takeoff_time=time(9, 18)
            )
            assert _score_candidate({"departure_time": time(9, 0)}, existing) == 0.0

    def test_score_missing_data_is_neutral_not_mismatch(self, app):
        """Registration + duration (within tolerance) + landings = 3, even
        though departure/arrival/times are absent on the existing side."""
        with app.app_context():
            existing = self._entry(
                app,
                other_aircraft_registration="OO-ABC",
                single_pilot_se=1.0,
                landings_day=1,
                landings_night=0,
            )
            kwargs = {
                "other_aircraft_registration": "OO-ABC",
                "single_pilot_se": 1.1,
                "landings_day": 1,
                "landings_night": 0,
            }
            assert _score_candidate(kwargs, existing) == 3

    def test_score_duration_outside_tolerance_not_counted(self, app):
        with app.app_context():
            existing = self._entry(
                app,
                other_aircraft_registration="OO-ABC",
                single_pilot_se=1.0,
                landings_day=1,
                landings_night=0,
            )
            kwargs = {
                "other_aircraft_registration": "OO-ABC",
                "single_pilot_se": 5.0,
                "landings_day": 1,
                "landings_night": 0,
            }
            # registration(1) + landings(1) = 2 — duration diff of 4.0h exceeds tolerance
            assert _score_candidate(kwargs, existing) == 2

    def test_score_mismatched_registration_not_counted(self, app):
        with app.app_context():
            existing = self._entry(app, other_aircraft_registration="OO-ABC")
            kwargs = {"other_aircraft_registration": "OO-XYZ"}
            assert _score_candidate(kwargs, existing) == 0

    def test_score_partial_landings_not_counted(self, app):
        """Landings only counts as a match when both day AND night are present
        and equal on both sides — a partial match on just one isn't enough."""
        with app.app_context():
            existing = self._entry(app, landings_day=1, landings_night=None)
            kwargs = {"landings_day": 1, "landings_night": 0}
            assert _score_candidate(kwargs, existing) == 0


class TestFindConflictingRows:
    def _mapping(self):
        return {
            "date": "date",
            "reg": "aircraft_registration",
            "se": "single_pilot_se",
            "day": "landings_day",
            "night": "landings_night",
        }

    def test_finds_near_match_row(self, app):
        with app.app_context():
            uid = _make_user("find_conflict1@example.com")
            existing = Flight(
                pic_user_id=uid,
                date=date(2024, 3, 15),
                other_aircraft_registration="OO-ABC",
                single_pilot_se=1.0,
                landings_day=1,
                landings_night=0,
            )
            db.session.add(existing)
            db.session.commit()

            parsed = _make_parsed_file(
                ["date", "reg", "se", "day", "night"],
                [["15/03/24", "OO-ABC", "1.1", "1", "0"]],
            )
            conflicts = find_conflicting_rows(parsed, self._mapping(), uid)
            assert len(conflicts) == 1
            assert conflicts[0].row_num == 1
            assert conflicts[0].candidates[0][1] == existing.id

    def test_excludes_exact_duplicates(self, app):
        with app.app_context():
            uid = _make_user("find_conflict2@example.com")
            existing = Flight(
                pic_user_id=uid,
                date=date(2024, 3, 15),
                other_aircraft_registration="OO-ABC",
                single_pilot_se=1.0,
                landings_day=1,
                landings_night=0,
            )
            db.session.add(existing)
            db.session.commit()

            parsed = _make_parsed_file(
                ["date", "reg", "se", "day", "night"],
                [["15/03/24", "OO-ABC", "1.0", "1", "0"]],  # identical
            )
            assert find_conflicting_rows(parsed, self._mapping(), uid) == []

    def test_excludes_low_score_rows(self, app):
        with app.app_context():
            uid = _make_user("find_conflict3@example.com")
            existing = Flight(
                pic_user_id=uid,
                date=date(2024, 3, 15),
                other_aircraft_registration="OO-ABC",
                single_pilot_se=1.0,
            )
            db.session.add(existing)
            db.session.commit()

            parsed = _make_parsed_file(
                ["date", "reg", "se", "day", "night"],
                [["15/03/24", "OO-XYZ", "5.0", "", ""]],
            )
            assert find_conflicting_rows(parsed, self._mapping(), uid) == []

    def test_ambiguous_multiple_candidates(self, app):
        with app.app_context():
            uid = _make_user("find_conflict4@example.com")
            # 1.0 and 1.9 are both within the 1.0h tolerance of a new-row
            # duration of 1.4 — genuinely ambiguous, and 1.4 doesn't equal
            # either existing value exactly so it isn't an exact duplicate.
            e1 = Flight(
                pic_user_id=uid,
                date=date(2024, 3, 15),
                other_aircraft_registration="OO-ABC",
                single_pilot_se=1.0,
                landings_day=1,
                landings_night=0,
            )
            e2 = Flight(
                pic_user_id=uid,
                date=date(2024, 3, 15),
                other_aircraft_registration="OO-ABC",
                single_pilot_se=1.9,
                landings_day=1,
                landings_night=0,
            )
            db.session.add_all([e1, e2])
            db.session.commit()

            parsed = _make_parsed_file(
                ["date", "reg", "se", "day", "night"],
                [["15/03/24", "OO-ABC", "1.4", "1", "0"]],
            )
            conflicts = find_conflicting_rows(parsed, self._mapping(), uid)
            assert len(conflicts) == 1
            ids = {cid for _score, cid in conflicts[0].candidates}
            assert ids == {e1.id, e2.id}

    def test_exclude_row_nums_param(self, app):
        with app.app_context():
            uid = _make_user("find_conflict5@example.com")
            existing = Flight(
                pic_user_id=uid,
                date=date(2024, 3, 15),
                other_aircraft_registration="OO-ABC",
                single_pilot_se=1.0,
                landings_day=1,
                landings_night=0,
            )
            db.session.add(existing)
            db.session.commit()

            parsed = _make_parsed_file(
                ["date", "reg", "se", "day", "night"],
                [["15/03/24", "OO-ABC", "1.1", "1", "0"]],
            )
            conflicts = find_conflicting_rows(
                parsed, self._mapping(), uid, exclude_row_nums={1}
            )
            assert conflicts == []

    def test_skips_subtotal_and_unparseable_date_rows(self, app):
        with app.app_context():
            uid = _make_user("find_conflict6@example.com")
            parsed = _make_parsed_file(
                ["date", "reg", "se", "day", "night"],
                [
                    ["not-a-date", "OO-ABC", "1.0", "1", "0"],
                    [timedelta(hours=10), "subtotal", "10", "", ""],
                ],
            )
            assert find_conflicting_rows(parsed, self._mapping(), uid) == []

    def test_finds_unclaimed_row_on_own_tenant_aircraft(self, app):
        """A hand-entered airframe-log row (no pic_user_id/second_crew_user_id
        at all — typically created before this pilot ever ran a logbook
        import) on a managed aircraft in the pilot's own tenant must still
        surface as a conflict candidate, not just rows already linked to
        this pilot — otherwise a personal-logbook import can never discover
        the real-world flight is already logged from the airframe side, and
        silently creates a duplicate Flight row instead."""
        with app.app_context():
            uid = _make_user("find_conflict_unclaimed1@example.com")
            tenant_id = TenantUser.query.filter_by(user_id=uid).one().tenant_id
            ac = Aircraft(
                registration="OO-TST",
                tenant_id=tenant_id,
                make="Cessna",
                model="172S",
                flight_counter_offset=0.3,
            )
            db.session.add(ac)
            db.session.flush()
            unclaimed = Flight(
                aircraft_id=ac.id,
                date=date(2024, 3, 15),
                single_pilot_se=0.8,
                landings_day=1,
                landings_night=0,
            )
            db.session.add(unclaimed)
            db.session.commit()

            parsed = _make_parsed_file(
                ["date", "reg", "se", "day", "night"],
                [["15/03/24", "OO-TST", "0.8", "1", "0"]],
            )
            conflicts = find_conflicting_rows(parsed, self._mapping(), uid)
            assert len(conflicts) == 1
            assert conflicts[0].candidates[0][1] == unclaimed.id

    def test_ignores_unclaimed_row_on_other_tenants_aircraft(self, app):
        """The same unclaimed-row candidacy must stay scoped to the
        importing pilot's own tenant(s) — an unclaimed row on an aircraft
        belonging to a tenant this pilot has no access to is not a
        plausible match, no matter how well the figures line up."""
        with app.app_context():
            uid = _make_user("find_conflict_unclaimed2@example.com")
            other_tenant = Tenant(name="Other Hangar")
            db.session.add(other_tenant)
            db.session.flush()
            other_ac = Aircraft(
                registration="OO-TST",
                tenant_id=other_tenant.id,
                make="Cessna",
                model="172S",
                flight_counter_offset=0.3,
            )
            db.session.add(other_ac)
            db.session.flush()
            unclaimed = Flight(
                aircraft_id=other_ac.id,
                date=date(2024, 3, 15),
                single_pilot_se=0.8,
                landings_day=1,
                landings_night=0,
            )
            db.session.add(unclaimed)
            db.session.commit()

            parsed = _make_parsed_file(
                ["date", "reg", "se", "day", "night"],
                [["15/03/24", "OO-TST", "0.8", "1", "0"]],
            )
            assert find_conflicting_rows(parsed, self._mapping(), uid) == []

    def test_ignores_already_claimed_row_on_own_tenant_aircraft(self, app):
        """A row already linked to a *different* pilot (e.g. another club
        member's flight on a shared aircraft) is not an 'unclaimed' row and
        must not be offered up as a candidate."""
        with app.app_context():
            uid = _make_user("find_conflict_unclaimed3@example.com")
            other_uid = _make_user("find_conflict_unclaimed3_other@example.com")
            tenant_id = TenantUser.query.filter_by(user_id=uid).one().tenant_id
            ac = Aircraft(
                registration="OO-TST",
                tenant_id=tenant_id,
                make="Cessna",
                model="172S",
                flight_counter_offset=0.3,
            )
            db.session.add(ac)
            db.session.flush()
            claimed = Flight(
                aircraft_id=ac.id,
                pic_user_id=other_uid,
                date=date(2024, 3, 15),
                single_pilot_se=0.8,
                landings_day=1,
                landings_night=0,
            )
            db.session.add(claimed)
            db.session.commit()

            parsed = _make_parsed_file(
                ["date", "reg", "se", "day", "night"],
                [["15/03/24", "OO-TST", "0.8", "1", "0"]],
            )
            assert find_conflicting_rows(parsed, self._mapping(), uid) == []


class TestImportReviewRoute:
    """Integration tests for the conflict-review step of the import wizard."""

    def _upload_csv(self, client, csv_bytes: bytes, filename: str = "log.csv"):
        return client.post(
            "/pilot/logbook/import",
            data={"logbook_file": (io.BytesIO(csv_bytes), filename)},
            content_type="multipart/form-data",
        )

    def _execute(self, client, extra_form: dict | None = None):
        form = {
            "mapping_date": "date",
            "mapping_reg": "aircraft_registration",
            "mapping_se": "single_pilot_se",
            "mapping_day": "landings_day",
            "mapping_night": "landings_night",
        }
        if extra_form:
            form.update(extra_form)
        return client.post("/pilot/logbook/import/execute", data=form)

    def _seed_near_match(self, uid: int) -> int:
        """A single existing entry that a re-upload with a slightly
        different duration will score >= 3 against (reg + landings + close
        duration)."""
        existing = Flight(
            pic_user_id=uid,
            date=date(2024, 3, 15),
            other_aircraft_registration="OO-ABC",
            single_pilot_se=1.0,
            landings_day=1,
            landings_night=0,
        )
        db.session.add(existing)
        db.session.commit()
        return existing.id

    def test_conflict_row_routes_to_review(self, app, client):
        with app.app_context():
            uid = _make_user("rv_route1@example.com")
            self._seed_near_match(uid)
        _login(client, uid)

        csv_data = b"Date,Reg,SE,Day,Night\n15/03/24,OO-ABC,1.4,1,0\n"
        self._upload_csv(client, csv_data)
        rv = self._execute(client)
        assert rv.status_code == 302
        assert "/review" in rv.headers["Location"]

    def test_review_get_no_session_redirects(self, app, client):
        with app.app_context():
            uid = _make_user("rv_route2@example.com")
        _login(client, uid)

        rv = client.get("/pilot/logbook/import/review")
        assert rv.status_code == 302
        assert "/import" in rv.headers["Location"]

    def test_resolve_no_session_redirects(self, app, client):
        with app.app_context():
            uid = _make_user("rv_route3@example.com")
        _login(client, uid)

        rv = client.post(
            "/pilot/logbook/import/review/resolve",
            data={"row_num": "1", "decision": "keep"},
        )
        assert rv.status_code == 302
        assert "/import" in rv.headers["Location"]

    def test_resolve_keep_leaves_existing_unchanged(self, app, client):
        with app.app_context():
            uid = _make_user("rv_route4@example.com")
            existing_id = self._seed_near_match(uid)
        _login(client, uid)

        csv_data = b"Date,Reg,SE,Day,Night\n15/03/24,OO-ABC,1.4,1,0\n"
        self._upload_csv(client, csv_data)
        self._execute(client)

        rv = client.post(
            "/pilot/logbook/import/review/resolve",
            data={"row_num": "1", "decision": "keep"},
        )
        assert rv.status_code == 302
        assert "history" in rv.headers["Location"]

        with app.app_context():
            entry = db.session.get(Flight, existing_id)
            assert float(entry.single_pilot_se) == 1.0
            assert Flight.query.filter_by(pic_user_id=uid).count() == 1

    def test_resolve_overwrite_updates_existing(self, app, client):
        with app.app_context():
            uid = _make_user("rv_route5@example.com")
            existing_id = self._seed_near_match(uid)
        _login(client, uid)

        csv_data = b"Date,Reg,SE,Day,Night\n15/03/24,OO-ABC,1.4,1,0\n"
        self._upload_csv(client, csv_data)
        self._execute(client)

        rv = client.post(
            "/pilot/logbook/import/review/resolve",
            data={"row_num": "1", "decision": f"overwrite:{existing_id}"},
        )
        assert rv.status_code == 302
        assert "history" in rv.headers["Location"]

        with app.app_context():
            entry = db.session.get(Flight, existing_id)
            assert float(entry.single_pilot_se) == 1.4
            # Untouched by the overwrite — stays outside the new batch's rollback.
            assert entry.import_batch_id is None
            assert Flight.query.filter_by(pic_user_id=uid).count() == 1

    def test_resolve_new_creates_separate_entry(self, app, client):
        with app.app_context():
            uid = _make_user("rv_route6@example.com")
            existing_id = self._seed_near_match(uid)
        _login(client, uid)

        csv_data = b"Date,Reg,SE,Day,Night\n15/03/24,OO-ABC,1.4,1,0\n"
        self._upload_csv(client, csv_data)
        self._execute(client)

        rv = client.post(
            "/pilot/logbook/import/review/resolve",
            data={"row_num": "1", "decision": "new"},
        )
        assert rv.status_code == 302
        assert "history" in rv.headers["Location"]

        with app.app_context():
            entry = db.session.get(Flight, existing_id)
            assert float(entry.single_pilot_se) == 1.0  # untouched
            assert Flight.query.filter_by(pic_user_id=uid).count() == 2
            batch = LogbookImportBatch.query.filter_by(pilot_user_id=uid).first()
            assert batch.row_count == 1

    def test_resolve_overwrite_claims_unclaimed_airframe_row(self, app, client):
        """Reproduces the reported bug end-to-end: a hand-entered
        airframe-log row with no pilot linked at all (created before this
        pilot ever ran a logbook import) must be discoverable as a conflict
        candidate, and choosing 'Overwrite' must actually claim it
        (pic_user_id set) — not just copy over duration/PIC-name fields
        while leaving the row unclaimed, which is what let a duplicate
        Flight row get created silently instead."""
        with app.app_context():
            uid = _make_user("rv_route_unclaimed@example.com")
            tenant_id = TenantUser.query.filter_by(user_id=uid).one().tenant_id
            ac = Aircraft(
                registration="OO-TST",
                tenant_id=tenant_id,
                make="Cessna",
                model="172S",
                flight_counter_offset=0.3,
            )
            db.session.add(ac)
            db.session.flush()
            unclaimed = Flight(
                aircraft_id=ac.id,
                date=date(2024, 3, 15),
                single_pilot_se=0.8,
                landings_day=1,
                landings_night=0,
            )
            db.session.add(unclaimed)
            db.session.commit()
            existing_id = unclaimed.id
            ac_id = ac.id
        _login(client, uid)

        csv_data = b"Date,Reg,SE,Day,Night,Captain\n15/03/24,OO-TST,0.8,1,0,Vogel\n"
        self._upload_csv(client, csv_data)
        rv1 = self._execute(client, extra_form={"mapping_captain": "pic_name"})
        assert rv1.status_code == 302
        assert "/review" in rv1.headers["Location"]

        rv2 = client.post(
            "/pilot/logbook/import/review/resolve",
            data={"row_num": "1", "decision": f"overwrite:{existing_id}"},
        )
        assert rv2.status_code == 302
        assert "history" in rv2.headers["Location"]

        with app.app_context():
            entry = db.session.get(Flight, existing_id)
            assert entry.pic_user_id == uid
            assert entry.second_crew_user_id is None
            assert entry.pic_name == "Vogel"
            assert entry.aircraft_id == ac_id
            # No duplicate row was created for this real flight.
            assert Flight.query.filter_by(aircraft_id=ac_id).count() == 1

    def test_resolve_new_decision_applies_dual_identity(self, app, client):
        """The 'new' decision path (import_review_resolve) also has to run
        rows through the same PIC/second_crew assignment as a fresh
        import — not just blindly set pic_user_id."""
        with app.app_context():
            uid = _make_user("rv_route_new_dual@example.com")
            existing_id = self._seed_near_match(uid)
        _login(client, uid)

        csv_data = b"Date,Reg,SE,Day,Night,Dual,Captain\n15/03/24,OO-ABC,1.4,1,0,1.4,Instructor Jones\n"
        self._upload_csv(client, csv_data)
        rv1 = self._execute(
            client,
            extra_form={"mapping_dual": "function_dual", "mapping_captain": "pic_name"},
        )
        assert rv1.status_code == 302
        assert "/review" in rv1.headers["Location"]

        rv2 = client.post(
            "/pilot/logbook/import/review/resolve",
            data={"row_num": "1", "decision": "new"},
        )
        assert rv2.status_code == 302

        with app.app_context():
            # The pre-existing near-match entry is untouched.
            existing = db.session.get(Flight, existing_id)
            assert existing.pic_user_id == uid
            new_entry = Flight.query.filter(
                Flight.id != existing_id, Flight.second_crew_user_id == uid
            ).one()
            assert new_entry.pic_user_id is None
            assert new_entry.second_crew_role == CrewRole.STUDENT
            assert new_entry.pic_name == "Instructor Jones"

    def test_resolve_invalid_row_num_format(self, app, client):
        with app.app_context():
            uid = _make_user("rv_route7@example.com")
            self._seed_near_match(uid)
        _login(client, uid)

        csv_data = b"Date,Reg,SE,Day,Night\n15/03/24,OO-ABC,1.4,1,0\n"
        self._upload_csv(client, csv_data)
        self._execute(client)

        rv = client.post(
            "/pilot/logbook/import/review/resolve",
            data={"row_num": "not-a-number", "decision": "keep"},
        )
        assert rv.status_code == 302
        assert "/review" in rv.headers["Location"]

    def test_resolve_unknown_row_num(self, app, client):
        with app.app_context():
            uid = _make_user("rv_route8@example.com")
            self._seed_near_match(uid)
        _login(client, uid)

        csv_data = b"Date,Reg,SE,Day,Night\n15/03/24,OO-ABC,1.4,1,0\n"
        self._upload_csv(client, csv_data)
        self._execute(client)

        rv = client.post(
            "/pilot/logbook/import/review/resolve",
            data={"row_num": "999", "decision": "keep"},
        )
        assert rv.status_code == 302
        assert "/review" in rv.headers["Location"]

    def test_resolve_already_resolved_row_num(self, app, client):
        with app.app_context():
            uid = _make_user("rv_route9@example.com")
            self._seed_near_match(uid)
        _login(client, uid)

        csv_data = b"Date,Reg,SE,Day,Night\n15/03/24,OO-ABC,1.4,1,0\n"
        self._upload_csv(client, csv_data)
        self._execute(client)

        # Resolving twice with a single-row conflict finalizes on the first
        # call (session/tmp file are gone), so the second POST hits the
        # "no session" guard rather than the "already resolved" one — cover
        # that guard directly with a two-row scenario instead.
        rv1 = client.post(
            "/pilot/logbook/import/review/resolve",
            data={"row_num": "1", "decision": "keep"},
        )
        assert rv1.status_code == 302
        rv2 = client.post(
            "/pilot/logbook/import/review/resolve",
            data={"row_num": "1", "decision": "keep"},
        )
        assert rv2.status_code == 302
        assert "/import" in rv2.headers["Location"]

    def test_resolve_already_resolved_row_num_mid_review(self, app, client):
        """Two conflicting rows: resolve the first, then resubmit it while
        the review is still in progress — hits the 'already resolved' guard
        specifically (session/tmp file still present)."""
        with app.app_context():
            uid = _make_user("rv_route10@example.com")
            self._seed_near_match(uid)
            e2 = Flight(
                pic_user_id=uid,
                date=date(2024, 4, 1),
                other_aircraft_registration="OO-XYZ",
                single_pilot_se=2.0,
                landings_day=2,
                landings_night=0,
            )
            db.session.add(e2)
            db.session.commit()
        _login(client, uid)

        csv_data = (
            b"Date,Reg,SE,Day,Night\n15/03/24,OO-ABC,1.4,1,0\n01/04/24,OO-XYZ,2.4,2,0\n"
        )
        self._upload_csv(client, csv_data)
        self._execute(client)

        rv1 = client.post(
            "/pilot/logbook/import/review/resolve",
            data={"row_num": "1", "decision": "keep"},
        )
        assert rv1.status_code == 302
        assert "/review" in rv1.headers["Location"]

        rv2 = client.post(
            "/pilot/logbook/import/review/resolve",
            data={"row_num": "1", "decision": "keep"},
        )
        assert rv2.status_code == 302
        assert "/review" in rv2.headers["Location"]

    def test_resolve_overwrite_invalid_candidate_id(self, app, client):
        with app.app_context():
            uid = _make_user("rv_route11@example.com")
            self._seed_near_match(uid)
        _login(client, uid)

        csv_data = b"Date,Reg,SE,Day,Night\n15/03/24,OO-ABC,1.4,1,0\n"
        self._upload_csv(client, csv_data)
        self._execute(client)

        rv = client.post(
            "/pilot/logbook/import/review/resolve",
            data={"row_num": "1", "decision": "overwrite:999999"},
        )
        assert rv.status_code == 302
        assert "/review" in rv.headers["Location"]

    def test_resolve_overwrite_non_numeric_candidate_id(self, app, client):
        with app.app_context():
            uid = _make_user("rv_route12@example.com")
            self._seed_near_match(uid)
        _login(client, uid)

        csv_data = b"Date,Reg,SE,Day,Night\n15/03/24,OO-ABC,1.4,1,0\n"
        self._upload_csv(client, csv_data)
        self._execute(client)

        rv = client.post(
            "/pilot/logbook/import/review/resolve",
            data={"row_num": "1", "decision": "overwrite:notanumber"},
        )
        assert rv.status_code == 302
        assert "/review" in rv.headers["Location"]

    def test_resolve_invalid_decision(self, app, client):
        with app.app_context():
            uid = _make_user("rv_route13@example.com")
            self._seed_near_match(uid)
        _login(client, uid)

        csv_data = b"Date,Reg,SE,Day,Night\n15/03/24,OO-ABC,1.4,1,0\n"
        self._upload_csv(client, csv_data)
        self._execute(client)

        rv = client.post(
            "/pilot/logbook/import/review/resolve",
            data={"row_num": "1", "decision": "bogus"},
        )
        assert rv.status_code == 302
        assert "/review" in rv.headers["Location"]

    def test_review_tmp_file_missing_redirects(self, app, client):
        with app.app_context():
            uid = _make_user("rv_route14@example.com")
            self._seed_near_match(uid)
        _login(client, uid)

        csv_data = b"Date,Reg,SE,Day,Night\n15/03/24,OO-ABC,1.4,1,0\n"
        self._upload_csv(client, csv_data)
        self._execute(client)

        with client.session_transaction() as sess:
            tmp_path = sess["logbook_import_review"]["tmp_path"]
        os.remove(tmp_path)

        rv = client.get("/pilot/logbook/import/review")
        assert rv.status_code == 302
        assert "/import" in rv.headers["Location"]

    def test_resolve_tmp_file_missing_redirects(self, app, client):
        with app.app_context():
            uid = _make_user("rv_route15@example.com")
            self._seed_near_match(uid)
        _login(client, uid)

        csv_data = b"Date,Reg,SE,Day,Night\n15/03/24,OO-ABC,1.4,1,0\n"
        self._upload_csv(client, csv_data)
        self._execute(client)

        with client.session_transaction() as sess:
            tmp_path = sess["logbook_import_review"]["tmp_path"]
        os.remove(tmp_path)

        rv = client.post(
            "/pilot/logbook/import/review/resolve",
            data={"row_num": "1", "decision": "keep"},
        )
        assert rv.status_code == 302
        assert "/import" in rv.headers["Location"]

    def test_review_get_finalizes_when_no_conflicts_remain(self, app, client):
        """Simulates the underlying entry vanishing between requests (e.g.
        deleted elsewhere) — the review GET must notice there's nothing left
        to review and finalize rather than rendering an empty page."""
        with app.app_context():
            uid = _make_user("rv_route16@example.com")
            existing_id = self._seed_near_match(uid)
        _login(client, uid)

        csv_data = b"Date,Reg,SE,Day,Night\n15/03/24,OO-ABC,1.4,1,0\n"
        self._upload_csv(client, csv_data)
        self._execute(client)

        with app.app_context():
            db.session.delete(db.session.get(Flight, existing_id))
            db.session.commit()

        rv = client.get("/pilot/logbook/import/review")
        assert rv.status_code == 302
        assert "history" in rv.headers["Location"]

    def test_execute_partial_conflict_and_duplicate_and_skipped(self, app, client):
        """Cover the duplicate/skipped flash branches inside import_execute's
        conflict-detected path (routes.py ~1403-1420)."""
        with app.app_context():
            uid = _make_user("rv_route17@example.com")
            self._seed_near_match(uid)
            dup = Flight(
                pic_user_id=uid,
                date=date(2024, 5, 1),
                other_aircraft_registration="OO-DUP",
                single_pilot_se=0.5,
            )
            db.session.add(dup)
            db.session.commit()
        _login(client, uid)

        csv_data = (
            b"Date,Reg,SE,Day,Night\n"
            b"15/03/24,OO-ABC,1.4,1,0\n"  # near-match conflict
            b"01/05/24,OO-DUP,0.5,,\n"  # exact duplicate
            b"baddate,OO-XXX,0.5,,\n"  # unparseable date -> skipped
        )
        self._upload_csv(client, csv_data)
        rv = self._execute(client)
        assert rv.status_code == 302
        assert "/review" in rv.headers["Location"]

        with client.session_transaction() as sess:
            flashes = sess.get("_flashes", [])
        info_messages = [msg for cat, msg in flashes if cat == "info"]
        warning_messages = [msg for cat, msg in flashes if cat == "warning"]
        assert any("already in your logbook" in msg for msg in info_messages)
        assert any("Skipped rows" in msg for msg in warning_messages)

    def test_finalize_runs_aircraft_link_pass(self, app, client):
        """A 'new' resolution that creates an aircraft-registration-bearing
        entry for a managed aircraft must trigger the aircraft-link pass in
        _finalize_import_review, same as the no-conflicts path does."""
        with app.app_context():
            uid = _make_user("rv_route18@example.com")
            tenant = (
                Tenant.query.join(TenantUser).filter(TenantUser.user_id == uid).first()
            )
            ac = Aircraft(
                registration="OO-ABC",
                tenant_id=tenant.id,
                make="Cessna",
                model="172",
            )
            db.session.add(ac)
            self._seed_near_match(uid)
            db.session.commit()
        _login(client, uid)

        csv_data = b"Date,Reg,SE,Day,Night\n15/03/24,OO-ABC,1.4,1,0\n"
        self._upload_csv(client, csv_data)
        self._execute(client)

        rv = client.post(
            "/pilot/logbook/import/review/resolve",
            data={"row_num": "1", "decision": "new"},
        )
        assert rv.status_code == 302

        with app.app_context():
            new_entry = (
                Flight.query.filter_by(pic_user_id=uid)
                .order_by(Flight.id.desc())
                .first()
            )
            # Aircraft-link pass promoted the standalone row in place —
            # aircraft_id now set (no separate linked row to point to).
            assert new_entry.aircraft_id is not None

    def test_review_get_renders_comparison_page(self, app, client):
        """Cover the normal render path of GET /pilot/logbook/import/review
        (routes.py candidate_ids/candidate_entries/rows block)."""
        with app.app_context():
            uid = _make_user("rv_route19@example.com")
            self._seed_near_match(uid)
        _login(client, uid)

        csv_data = b"Date,Reg,SE,Day,Night\n15/03/24,OO-ABC,1.4,1,0\n"
        self._upload_csv(client, csv_data)
        self._execute(client)

        rv = client.get("/pilot/logbook/import/review")
        assert rv.status_code == 200
        assert b"Review possible corrections" in rv.data
        assert b"row_num" in rv.data
        assert b"1.4" in rv.data

    def test_new_upload_cleans_up_pending_review_tmp_file(self, app, client):
        """Cover _cleanup_previous_tmp's review-session branch: starting a
        fresh upload must not leak an abandoned review's temp file."""
        with app.app_context():
            uid = _make_user("rv_route20@example.com")
            self._seed_near_match(uid)
        _login(client, uid)

        csv_data = b"Date,Reg,SE,Day,Night\n15/03/24,OO-ABC,1.4,1,0\n"
        self._upload_csv(client, csv_data)
        self._execute(client)

        with client.session_transaction() as sess:
            old_tmp_path = sess["logbook_import_review"]["tmp_path"]
        assert os.path.isfile(old_tmp_path)

        # Abandon the review, upload a different file entirely.
        rv = self._upload_csv(
            client, b"Date,Reg,SE,PIC\n16/03/24,OO-XYZ,0.5,0.5\n", "other.csv"
        )
        assert rv.status_code == 200
        assert not os.path.isfile(old_tmp_path)
        with client.session_transaction() as sess:
            assert "logbook_import_review" not in sess

    def test_new_upload_cleanup_review_tmp_oserror_handled(self, app, client):
        """Cover the OSError branch when cleaning up an abandoned review's
        temp file (routes.py _cleanup_previous_tmp, ~line 1156-1157)."""
        from unittest.mock import patch

        with app.app_context():
            uid = _make_user("rv_route25@example.com")
            self._seed_near_match(uid)
        _login(client, uid)

        csv_data = b"Date,Reg,SE,Day,Night\n15/03/24,OO-ABC,1.4,1,0\n"
        self._upload_csv(client, csv_data)
        self._execute(client)

        with patch("os.remove", side_effect=OSError("disk busy")):
            rv = self._upload_csv(
                client, b"Date,Reg,SE,PIC\n16/03/24,OO-XYZ,0.5,0.5\n", "other.csv"
            )
        assert rv.status_code == 200
        with client.session_transaction() as sess:
            assert "logbook_import_review" not in sess

    def test_execute_conflict_path_truncates_long_duplicate_and_skipped_lists(
        self, app, client
    ):
        """Cover the '… and N more' truncation branches inside the
        conflict-detected path of import_execute (routes.py ~1401, 1411)."""
        with app.app_context():
            uid = _make_user("rv_route21@example.com")
            self._seed_near_match(uid)
            for i in range(6):
                db.session.add(
                    Flight(
                        pic_user_id=uid,
                        date=date(2024, 6, 1 + i),
                        other_aircraft_registration="OO-DUP",
                        single_pilot_se=0.5,
                    )
                )
            db.session.commit()
        _login(client, uid)

        dup_rows = "\n".join(f"0{i + 1}/06/24,OO-DUP,0.5,," for i in range(6))
        bad_rows = "\n".join(f"baddate{i},OO-BAD,0.5,," for i in range(6))
        csv_data = (
            f"Date,Reg,SE,Day,Night\n15/03/24,OO-ABC,1.4,1,0\n{dup_rows}\n{bad_rows}\n"
        ).encode()
        self._upload_csv(client, csv_data)
        rv = self._execute(client)
        assert rv.status_code == 302
        assert "/review" in rv.headers["Location"]

        with client.session_transaction() as sess:
            flashes = sess.get("_flashes", [])
        info_messages = [msg for cat, msg in flashes if cat == "info"]
        warning_messages = [msg for cat, msg in flashes if cat == "warning"]
        assert any("and 1 more" in msg for msg in info_messages)
        assert any("and 1 more" in msg for msg in warning_messages)

    def test_finalize_osremove_oserror_handled(self, app, client):
        """Cover OSError on os.remove(tmp_path) in _finalize_import_review."""
        from unittest.mock import patch

        with app.app_context():
            uid = _make_user("rv_route22@example.com")
            self._seed_near_match(uid)
        _login(client, uid)

        csv_data = b"Date,Reg,SE,Day,Night\n15/03/24,OO-ABC,1.4,1,0\n"
        self._upload_csv(client, csv_data)
        self._execute(client)

        with patch("os.remove", side_effect=OSError("disk busy")):
            rv = client.post(
                "/pilot/logbook/import/review/resolve",
                data={"row_num": "1", "decision": "keep"},
            )
        assert rv.status_code == 302
        assert "history" in rv.headers["Location"]

    def test_review_get_reparse_fails_redirects(self, app, client):
        """Cover parse_file ValueError during GET /review (routes.py ~1625)."""
        with app.app_context():
            uid = _make_user("rv_route23@example.com")
        _login(client, uid)

        with tempfile.NamedTemporaryFile(suffix=".csv", delete=False) as f:
            f.write(b"1.0,2.0,3.0,4.0,5.0\n6.0,7.0,8.0,9.0,10.0\n")
            tmp = f.name

        with client.session_transaction() as sess:
            sess["logbook_import_review"] = {
                "uid": uid,
                "tmp_path": tmp,
                "original_filename": "bad.csv",
                "mapping": {"date": "date"},
                "batch_id": 1,
                "resolved": {},
            }

        rv = client.get("/pilot/logbook/import/review")
        assert rv.status_code == 302
        assert "/import" in rv.headers["Location"]

        if os.path.isfile(tmp):
            os.remove(tmp)

    def test_resolve_reparse_fails_redirects(self, app, client):
        """Cover parse_file ValueError during POST /review/resolve
        (routes.py ~1702)."""
        with app.app_context():
            uid = _make_user("rv_route24@example.com")
        _login(client, uid)

        with tempfile.NamedTemporaryFile(suffix=".csv", delete=False) as f:
            f.write(b"1.0,2.0,3.0,4.0,5.0\n6.0,7.0,8.0,9.0,10.0\n")
            tmp = f.name

        with client.session_transaction() as sess:
            sess["logbook_import_review"] = {
                "uid": uid,
                "tmp_path": tmp,
                "original_filename": "bad.csv",
                "mapping": {"date": "date"},
                "batch_id": 1,
                "resolved": {},
            }

        rv = client.post(
            "/pilot/logbook/import/review/resolve",
            data={"row_num": "1", "decision": "keep"},
        )
        assert rv.status_code == 302
        assert "/import" in rv.headers["Location"]

        if os.path.isfile(tmp):
            os.remove(tmp)


# ── Review: "decide all remaining rows at once" ──────────────────────────────


class TestPlanBulkOverwrites:
    class _Row:
        def __init__(self, row_num, *candidate_ids):
            self.row_num = row_num
            self.candidates = [(5.0 - i, cid) for i, cid in enumerate(candidate_ids)]

    def test_each_row_takes_its_best_match(self):
        a, b = self._Row(1, 10, 11), self._Row(2, 11, 10)
        planned, left = plan_bulk_overwrites([a, b], {})
        assert planned == [(a, 10), (b, 11)]
        assert left == []

    def test_best_match_already_taken_is_left_for_review(self):
        a, b, c = self._Row(1, 10), self._Row(2, 10, 12), self._Row(3, 11)
        # 11 was overwritten one by one earlier in this review.
        planned, left = plan_bulk_overwrites(
            [a, b, c], {"7": "overwrite:11", "8": "keep"}
        )
        assert planned == [(a, 10)]
        assert left == [b, c]


class TestImportReviewResolveAll:
    URL = "/pilot/logbook/import/review/resolve-all"

    def _start_review(self, app, client, email: str, csv_rows: str) -> tuple[int, int]:
        with app.app_context():
            uid = _make_user(email)
            existing = Flight(
                pic_user_id=uid,
                date=date(2024, 3, 15),
                other_aircraft_registration="OO-ABC",
                single_pilot_se=1.0,
                landings_day=1,
                landings_night=0,
            )
            db.session.add(existing)
            db.session.commit()
            existing_id = existing.id
        _login(client, uid)
        client.post(
            "/pilot/logbook/import",
            data={
                "logbook_file": (
                    io.BytesIO(("Date,Reg,SE,Day,Night\n" + csv_rows).encode()),
                    "log.csv",
                )
            },
            content_type="multipart/form-data",
        )
        rv = client.post(
            "/pilot/logbook/import/execute",
            data={
                "mapping_date": "date",
                "mapping_reg": "aircraft_registration",
                "mapping_se": "single_pilot_se",
                "mapping_day": "landings_day",
                "mapping_night": "landings_night",
            },
        )
        assert rv.headers["Location"].endswith("/pilot/logbook/import/review")
        return uid, existing_id

    def test_review_page_offers_bulk_actions_for_several_rows(self, app, client):
        self._start_review(
            app,
            client,
            "ra0@example.com",
            "15/03/24,OO-ABC,1.4,1,0\n15/03/24,OO-ABC,1.3,1,0\n",
        )
        page = client.get("/pilot/logbook/import/review").data.decode()
        assert page.count(f'action="{self.URL}"') == 2
        assert "Decide all 2 remaining rows at once" in page

    def test_overwrite_all_completes_review(self, app, client):
        uid, existing_id = self._start_review(
            app, client, "ra1@example.com", "15/03/24,OO-ABC,1.4,1,0\n"
        )
        rv = client.post(self.URL, data={"decision": "overwrite"})
        assert rv.headers["Location"].endswith("/pilot/logbook/import/history")
        with app.app_context():
            assert float(db.session.get(Flight, existing_id).single_pilot_se) == 1.4
            assert Flight.query.filter_by(pic_user_id=uid).count() == 1

    def test_overwrite_all_never_overwrites_one_flight_twice(self, app, client):
        _uid, existing_id = self._start_review(
            app,
            client,
            "ra2@example.com",
            "15/03/24,OO-ABC,1.4,1,0\n15/03/24,OO-ABC,1.3,1,0\n",
        )
        rv = client.post(self.URL, data={"decision": "overwrite"})
        assert rv.headers["Location"].endswith("/pilot/logbook/import/review")
        with client.session_transaction() as sess:
            flashes = [m for _c, m in sess.pop("_flashes", [])]
            assert sess["logbook_import_review"]["resolved"] == {
                "1": f"overwrite:{existing_id}"
            }
        assert any("already used by another row" in m for m in flashes)
        with app.app_context():
            assert float(db.session.get(Flight, existing_id).single_pilot_se) == 1.4
        page = client.get("/pilot/logbook/import/review").data.decode()
        assert page.count('name="row_num"') == 1

    def test_keep_all_leaves_logbook_unchanged(self, app, client):
        uid, existing_id = self._start_review(
            app,
            client,
            "ra3@example.com",
            "15/03/24,OO-ABC,1.4,1,0\n15/03/24,OO-ABC,1.3,1,0\n",
        )
        rv = client.post(self.URL, data={"decision": "keep"})
        assert rv.headers["Location"].endswith("/pilot/logbook/import/history")
        with app.app_context():
            assert float(db.session.get(Flight, existing_id).single_pilot_se) == 1.0
            assert Flight.query.filter_by(pic_user_id=uid).count() == 1

    def test_invalid_decision_rejected(self, app, client):
        self._start_review(app, client, "ra4@example.com", "15/03/24,OO-ABC,1.4,1,0\n")
        rv = client.post(self.URL, data={"decision": "new"})
        assert rv.headers["Location"].endswith("/pilot/logbook/import/review")

    def test_no_session_redirects_to_upload(self, app, client):
        with app.app_context():
            uid = _make_user("ra5@example.com")
        _login(client, uid)
        rv = client.post(self.URL, data={"decision": "keep"})
        assert rv.headers["Location"].endswith("/pilot/logbook/import")

    def test_tmp_file_missing_redirects_to_upload(self, app, client):
        self._start_review(app, client, "ra6@example.com", "15/03/24,OO-ABC,1.4,1,0\n")
        with client.session_transaction() as sess:
            os.remove(sess["logbook_import_review"]["tmp_path"])
        rv = client.post(self.URL, data={"decision": "keep"})
        assert rv.headers["Location"].endswith("/pilot/logbook/import")

    def test_unreadable_file_redirects_to_upload(self, app, client):
        self._start_review(app, client, "ra7@example.com", "15/03/24,OO-ABC,1.4,1,0\n")
        with client.session_transaction() as sess:
            state = sess["logbook_import_review"]
            state["original_filename"] = "log.pdf"
            sess["logbook_import_review"] = state
        rv = client.post(self.URL, data={"decision": "keep"})
        assert rv.headers["Location"].endswith("/pilot/logbook/import")


def test_a_large_opening_balance_is_spread_over_rows():
    """Totals of 1000 h or more don't fit one row (999.9 h per column): they
    are spread over several rows that add up exactly."""
    from decimal import Decimal

    from pilots.logbook_import import _opening_balance_rows

    rows = _opening_balance_rows(
        {"single_pilot_se": 1500.0, "function_pic": 1200.3, "night_time": None}
    )
    assert len(rows) == 2
    assert sum(r["single_pilot_se"] for r in rows) == Decimal("1500.0")
    assert sum(r["function_pic"] for r in rows) == Decimal("1200.3")
    assert all(r["single_pilot_se"] <= Decimal("999.9") for r in rows)
    assert all(r["night_time"] is None for r in rows)
    assert len(_opening_balance_rows({"function_pic": 12.5})) == 1
