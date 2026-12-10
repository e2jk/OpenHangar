"""
Shared seed helpers — fleet data used by both dev_seed and demo_seed.

Add richer data here as new phases are implemented; both seeds pick it up
automatically without any further changes.

Most hardcoded dates are expressed relative to _SEED_REF_DATE (the "today"
the data was designed around). At runtime, _shift() maps them to real dates
so the data always looks recent regardless of when the seed is executed.
"""

import hashlib
import json
import logging
import mimetypes
import os
import shutil
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, date, datetime, time, timedelta
from typing import Any

from models import (
    Aircraft,
    AircraftBookingSettings,
    AircraftGpsImportBatch,
    AircraftPhoto,
    AirworthinessDocStatus,
    AirworthinessDocType,
    AirworthinessDocument,
    AirworthinessDocumentStatus,
    BackupRecord,
    Component,
    ComponentType,
    CrewRole,
    DocType,
    Document,
    EASASourceNode,
    Expense,
    ExpenseType,
    Flight,
    GpsTrack,
    InstalledSTC,
    MaintenanceTrigger,
    OperatingModel,
    Passport,
    PassportAirfield,
    PassportArrivalExclusion,
    PassportParticipant,
    PassportSeries,
    PersonalMinimumsItem,
    PersonalMinimumsRevision,
    PersonalMinimumsSection,
    PersonalMinimumsStatus,
    PersonalMinimumsTag,
    PilotProfile,
    Reservation,
    ReservationStatus,
    ShareToken,
    Snag,
    Tenant,
    TenantProfile,
    TriggerType,
    WeightBalanceConfig,
    WeightBalanceEntry,
    WeightBalanceStation,
    db,
)

_log = logging.getLogger(__name__)

# Placeholder seed documents bundled in the repo
_SEED_DOCS_DIR = os.path.join(os.path.dirname(__file__), "dev_seed_docs")

# The calendar "today" assumed when writing the seed data.
# All dates are shifted at runtime so they stay relative to the actual date.
_SEED_REF_DATE = date(2026, 5, 9)


def seed_fleet(tenant_id: int) -> list:
    """
    Populate one tenant with the standard sample fleet.

    Called once by dev_seed and N times (once per slot) by demo_seed.
    Extend this function as each phase adds new data — both environments
    stay in sync automatically.
    """
    _s = date.today() - _SEED_REF_DATE  # date shift (timedelta)

    def _d(d: date) -> date:
        return d + _s

    def _dt(dt: datetime) -> datetime:
        return dt + _s

    # ── Aircraft 1: Cessna 172S — status OVERDUE ──────────────────────────────
    c172 = Aircraft(
        tenant_id=tenant_id,
        registration="OO-PNH",
        make="Cessna",
        model="172S Skyhawk",
        year=2004,
        insurance_expiry=_d(date(2027, 5, 9)),  # OK (~1 year)
        arc_expiry=_d(date(2026, 3, 15)),  # expired ~2 months ago — grounded via ARC
    )
    db.session.add(c172)
    db.session.flush()

    db.session.add(
        Component(
            aircraft_id=c172.id,
            type=ComponentType.ENGINE,
            make="Lycoming",
            model="IO-360-L2A",
            serial_number="L-23456-51A",
            time_at_install=312.0,
            installed_at=_d(date(2019, 6, 15)),
            extras={"tbo_hours": 2000},
        )
    )
    db.session.add(
        Component(
            aircraft_id=c172.id,
            type=ComponentType.PROPELLER,
            make="McCauley",
            model="1C160/DTM7557",
            serial_number="MC-880342",
            time_at_install=312.0,
            installed_at=_d(date(2019, 6, 15)),
            extras={"blade_count": 2, "diameter_in": 76},
        )
    )

    for (
        flight_date,
        dep,
        arr,
        hs,
        he,
        ts,
        te,
        pilot,
        notes,
        nature,
        dep_t,
        arr_t,
        ldg,
        copilot,
    ) in [
        (
            _d(date(2020, 3, 14)),
            "EBOS",
            "EBBR",
            312.0,
            313.5,
            1820.0,
            1821.3,
            "J. Vogel",
            "Smooth flight, VFR",
            "Local flight",
            time(9, 15),
            time(10, 45),
            1,
            None,
        ),
        (
            _d(date(2020, 5, 2)),
            "EBBR",
            "ELLX",
            313.5,
            315.2,
            1821.3,
            1822.8,
            "J. Vogel",
            None,
            "Navigation",
            time(13, 0),
            time(14, 42),
            1,
            None,
        ),
        (
            _d(date(2020, 7, 19)),
            "ELLX",
            "EDDM",
            315.2,
            318.7,
            1822.8,
            1826.0,
            "J. Vogel",
            "Cross-country, light turbulence over Vosges",
            "Cross-country",
            time(8, 30),
            time(12, 0),
            1,
            "M. Dupont",
        ),
        (
            _d(date(2020, 9, 5)),
            "EDDM",
            "EBOS",
            318.7,
            322.1,
            1826.0,
            1829.1,
            "M. Dupont",
            None,
            "Navigation",
            time(10, 0),
            time(13, 24),
            1,
            None,
        ),
        (
            _d(date(2021, 1, 12)),
            "EBOS",
            "EHAM",
            322.1,
            323.9,
            1829.1,
            1830.7,
            "J. Vogel",
            "IFR return, vectors to ILS 18R",
            "IFR practice",
            time(14, 45),
            time(16, 33),
            1,
            None,
        ),
        (
            _d(date(2021, 4, 3)),
            "EHAM",
            "EBKT",
            323.9,
            324.8,
            1830.7,
            1831.5,
            "J. Vogel",
            None,
            "Navigation",
            None,
            None,
            1,
            None,
        ),
        (
            _d(date(2021, 8, 27)),
            "EBKT",
            "LFQQ",
            324.8,
            325.6,
            1831.5,
            1832.2,
            "S. Martin",
            "Training flight, touch-and-go practice",
            "Training",
            time(10, 0),
            time(10, 48),
            6,
            None,
        ),
        (
            _d(date(2026, 5, 6)),
            "EBOS",
            "EHRD",
            325.6,
            327.1,
            1832.2,
            1833.5,
            "J. Vogel",
            "Local VFR to EHRD",
            "Navigation",
            time(9, 30),
            time(11, 0),
            1,
            None,
        ),
    ]:
        fe = Flight(
            aircraft_id=c172.id,
            date=flight_date,
            departure_icao=dep,
            arrival_icao=arr,
            flight_time_counter_start=hs,
            flight_time_counter_end=he,
            engine_time_counter_start=ts,
            engine_time_counter_end=te,
            flight_time=round(he - hs, 1),
            nature_of_flight=nature,
            departure_time=dep_t,
            arrival_time=arr_t,
            landing_count=ldg,
            notes=notes,
            pic_name=pilot,
            second_crew_name=copilot,
            second_crew_role=CrewRole.COPILOT if copilot else None,
        )
        db.session.add(fe)

    # OK — annual inspection
    db.session.add(
        MaintenanceTrigger(
            aircraft_id=c172.id,
            name="Annual inspection (ARC)",
            trigger_type=TriggerType.CALENDAR,
            due_date=_d(date(2026, 6, 15)),
            interval_days=365,
            notes="EASA Form 1 required",
        )
    )
    # DUE SOON — 50 h oil change (4.4 h remaining < 5.0 h warn threshold)
    db.session.add(
        MaintenanceTrigger(
            aircraft_id=c172.id,
            name="50 h oil & filter change",
            trigger_type=TriggerType.HOURS,
            due_engine_hours=330.0,
            interval_hours=50,
        )
    )
    # OVERDUE — transponder biennial check past due
    db.session.add(
        MaintenanceTrigger(
            aircraft_id=c172.id,
            name="Transponder biennial check",
            trigger_type=TriggerType.CALENDAR,
            due_date=_d(date(2025, 12, 1)),
            interval_days=730,
        )
    )

    # ── Aircraft 2: Piper PA-44 Seminole — status DUE SOON ────────────────────
    seminole = Aircraft(
        tenant_id=tenant_id,
        registration="OO-ABC",
        make="Piper",
        model="PA-44-180 Seminole",
        year=1998,
        insurance_expiry=_d(date(2026, 5, 23)),  # expiring soon (~2 weeks)
        arc_expiry=_d(date(2026, 6, 1)),  # expiring soon (~3 weeks)
    )
    db.session.add(seminole)
    db.session.flush()

    for position, model, serial in [
        ("left", "O-360-E1A6D", "L-54321-27A"),
        ("right", "LO-360-E1A6D", "L-54322-27A"),
    ]:
        db.session.add(
            Component(
                aircraft_id=seminole.id,
                type=ComponentType.ENGINE,
                position=position,
                make="Lycoming",
                model=model,
                serial_number=serial,
                time_at_install=780.0,
                installed_at=_d(date(2015, 3, 1)),
                extras={"tbo_hours": 2000},
            )
        )
    for position, serial in [("left", "P-11001"), ("right", "P-11002")]:
        db.session.add(
            Component(
                aircraft_id=seminole.id,
                type=ComponentType.PROPELLER,
                position=position,
                make="Hartzell",
                model="HC-C2YK-1BF",
                serial_number=serial,
                time_at_install=780.0,
                installed_at=_d(date(2015, 3, 1)),
                extras={"blade_count": 2, "variable_pitch": True},
            )
        )

    for flight_date, dep, arr, hs, he, ts, te, pilot, notes, nature, ldg in [
        (
            _d(date(2020, 4, 10)),
            "EBOS",
            "EHRD",
            780.0,
            781.4,
            780.0,
            781.2,
            "J. Vogel",
            "First flight after annual",
            "Air test",
            1,
        ),
        (
            _d(date(2020, 6, 22)),
            "EHRD",
            "EBBR",
            781.4,
            782.2,
            781.2,
            781.9,
            "J. Vogel",
            None,
            "Navigation",
            1,
        ),
        (
            _d(date(2020, 11, 15)),
            "EBBR",
            "ELLX",
            782.2,
            783.5,
            781.9,
            783.1,
            "M. Dupont",
            "Night rating exercise",
            "Night flight",
            1,
        ),
        (
            _d(date(2021, 2, 8)),
            "ELLX",
            "EBOS",
            783.5,
            784.8,
            783.1,
            784.3,
            "J. Vogel",
            None,
            "Navigation",
            1,
        ),
    ]:
        fe = Flight(
            aircraft_id=seminole.id,
            date=flight_date,
            departure_icao=dep,
            arrival_icao=arr,
            flight_time_counter_start=hs,
            flight_time_counter_end=he,
            engine_time_counter_start=ts,
            engine_time_counter_end=te,
            flight_time=round(he - hs, 1),
            nature_of_flight=nature,
            landing_count=ldg,
            notes=notes,
            pic_name=pilot,
        )
        db.session.add(fe)

    db.session.add(
        MaintenanceTrigger(
            aircraft_id=seminole.id,
            name="Annual inspection (ARC)",
            trigger_type=TriggerType.CALENDAR,
            due_date=_d(date(2027, 3, 1)),
            interval_days=365,
        )
    )
    db.session.add(
        MaintenanceTrigger(
            aircraft_id=seminole.id,
            name="Left engine 50 h oil change",
            trigger_type=TriggerType.HOURS,
            due_engine_hours=789.0,
            interval_hours=50,
        )
    )
    db.session.add(
        MaintenanceTrigger(
            aircraft_id=seminole.id,
            name="Right propeller 500 h inspection",
            trigger_type=TriggerType.HOURS,
            due_engine_hours=1280.0,
            interval_hours=500,
            notes="Hartzell SB HC-SB-61-253 compliance",
        )
    )

    # ── Aircraft 3: Robin DR-401 — status OK (green) ──────────────────────────
    robin = Aircraft(
        tenant_id=tenant_id,
        registration="OO-GRN",
        make="Robin",
        model="DR-401/155CDI",
        year=2020,
        insurance_expiry=_d(date(2026, 4, 17)),  # expired ~3 weeks ago
        arc_expiry=_d(date(2027, 3, 1)),  # OK (~10 months)
    )
    db.session.add(robin)
    db.session.flush()

    db.session.add(
        Component(
            aircraft_id=robin.id,
            type=ComponentType.ENGINE,
            make="Continental",
            model="CD-155",
            serial_number="CD155-20341",
            time_at_install=0.0,
            installed_at=_d(date(2020, 3, 12)),
            extras={"tbo_hours": 2400, "fuel_type": "Jet-A1", "displacement_cc": 1991},
        )
    )
    db.session.add(
        Component(
            aircraft_id=robin.id,
            type=ComponentType.PROPELLER,
            make="MT-Propeller",
            model="MTV-6-A-C/C190-59",
            serial_number="MTV6-20187",
            time_at_install=0.0,
            installed_at=_d(date(2020, 3, 12)),
            extras={
                "blade_count": 3,
                "diameter_cm": 190,
                "variable_pitch": True,
                "material": "laminated wood / composite",
                "tbo_hours": 2400,
            },
        )
    )
    for flight_date, dep, arr, hs, he, ts, te, pilot, notes, nature in [
        (
            _d(date(2023, 6, 5)),
            "EBGT",
            "EBOS",
            200.0,
            201.2,
            200.0,
            201.1,
            "J. Vogel",
            "Delivery flight from overhaul shop",
            "Ferry flight",
        ),
        (
            _d(date(2023, 9, 17)),
            "EBOS",
            "EBGT",
            201.2,
            202.0,
            201.1,
            201.8,
            "J. Vogel",
            None,
            "Local flight",
        ),
    ]:
        fe = Flight(
            aircraft_id=robin.id,
            date=flight_date,
            departure_icao=dep,
            arrival_icao=arr,
            flight_time_counter_start=hs,
            flight_time_counter_end=he,
            engine_time_counter_start=ts,
            engine_time_counter_end=te,
            flight_time=round(he - hs, 1),
            nature_of_flight=nature,
            landing_count=1,
            notes=notes,
            pic_name=pilot,
        )
        db.session.add(fe)
    db.session.add(
        MaintenanceTrigger(
            aircraft_id=robin.id,
            name="Annual inspection (ARC)",
            trigger_type=TriggerType.CALENDAR,
            due_date=_d(date(2027, 3, 12)),
            interval_days=365,
        )
    )
    db.session.add(
        MaintenanceTrigger(
            aircraft_id=robin.id,
            name="100 h engine inspection",
            trigger_type=TriggerType.HOURS,
            due_engine_hours=300.0,
            interval_hours=100,
            notes="Continental CD-155 mandatory 100 h check",
        )
    )

    # ── Phase 33: Airworthiness seed for Robin DR-401 155CDI ──────────────────
    # The DR-401 155CDI is registered as DR 400/140B and carries 3 EASA nodes.
    _seed_airworthiness(robin, _d)

    # ── Aircraft 4: Jodel DR-1050 — tach-only aircraft (no flight time counter) ─
    jodel = Aircraft(
        tenant_id=tenant_id,
        registration="OO-TCH",
        make="Jodel",
        model="DR-1050 Ambassadeur",
        year=1962,
        has_flight_counter=False,
        flight_counter_offset=0.0,
        insurance_expiry=_d(date(2026, 11, 5)),  # OK (~6 months)
    )
    db.session.add(jodel)
    db.session.flush()

    db.session.add(
        Component(
            aircraft_id=jodel.id,
            type=ComponentType.ENGINE,
            make="Continental",
            model="C90-14F",
            serial_number="C90-12345",
            time_at_install=1450.0,
            installed_at=_d(date(2010, 4, 1)),
            extras={"tbo_hours": 1800},
        )
    )
    for flight_date, dep, arr, ts, te, notes, nature in [
        (
            _d(date(2024, 3, 10)),
            "EBGT",
            "EBOS",
            1500.0,
            1501.2,
            "Spring flying",
            "Local flight",
        ),
        (_d(date(2024, 5, 18)), "EBOS", "EBGT", 1501.2, 1502.0, None, "Local flight"),
    ]:
        fe = Flight(
            aircraft_id=jodel.id,
            date=flight_date,
            departure_icao=dep,
            arrival_icao=arr,
            flight_time_counter_start=None,
            flight_time_counter_end=None,
            engine_time_counter_start=ts,
            engine_time_counter_end=te,
            flight_time=round((te - ts) - jodel.flight_counter_offset, 1),
            nature_of_flight=nature,
            landing_count=1,
            notes=notes,
            pic_name="J. Vogel",
        )
        db.session.add(fe)
    db.session.add(
        MaintenanceTrigger(
            aircraft_id=jodel.id,
            name="Annual inspection (ARC)",
            trigger_type=TriggerType.CALENDAR,
            due_date=_d(date(2026, 4, 1)),
            interval_days=365,
        )
    )
    db.session.add(
        MaintenanceTrigger(
            aircraft_id=jodel.id,
            name="100 h engine inspection",
            trigger_type=TriggerType.HOURS,
            due_engine_hours=1550.0,
            interval_hours=100,
            notes="Continental C90 mandatory 100 h check",
        )
    )

    # ── Phase 8: Expenses ─────────────────────────────────────────────────────

    # Cessna 172S — fuel, parts, insurance over the last year
    for exp_date, etype, desc, amount, currency, qty, unit in [
        (
            _d(date(2024, 1, 15)),
            ExpenseType.INSURANCE,
            "Annual hull & liability — Allianz",
            2840.00,
            "EUR",
            None,
            None,
        ),
        (
            _d(date(2024, 3, 2)),
            ExpenseType.PARTS,
            "50 h oil change — Aeroshell 15W-50",
            85.00,
            "EUR",
            None,
            None,
        ),
        (
            _d(date(2024, 3, 2)),
            ExpenseType.PARTS,
            "Oil filter Lycoming LW-13624",
            22.50,
            "EUR",
            None,
            None,
        ),
        (
            _d(date(2024, 5, 18)),
            ExpenseType.FUEL,
            "Shell 100LL at EBOS",
            186.00,
            "EUR",
            60.0,
            "L",
        ),
        (
            _d(date(2024, 7, 9)),
            ExpenseType.FUEL,
            "Shell 100LL at EBBR",
            155.00,
            "EUR",
            50.0,
            "L",
        ),
        (
            _d(date(2024, 9, 22)),
            ExpenseType.FUEL,
            "Total 100LL at EDDM",
            210.00,
            "EUR",
            65.0,
            "L",
        ),
        (
            _d(date(2024, 11, 5)),
            ExpenseType.PARTS,
            "Magneto inspection — Slick 4351",
            320.00,
            "EUR",
            None,
            None,
        ),
        (
            _d(date(2025, 1, 20)),
            ExpenseType.FUEL,
            "Q8 100LL at EBOS",
            162.00,
            "EUR",
            52.0,
            "L",
        ),
        (
            _d(date(2025, 3, 10)),
            ExpenseType.OTHER,
            "Landing fees EBBR (4× approach)",
            48.00,
            "EUR",
            None,
            None,
        ),
    ]:
        db.session.add(
            Expense(
                aircraft_id=c172.id,
                date=exp_date,
                expense_type=etype,
                description=desc,
                amount=amount,
                currency=currency,
                quantity=qty,
                unit=unit,
            )
        )

    # Piper Seminole — higher operating costs (twin)
    for exp_date, etype, desc, amount, currency, qty, unit in [
        (
            _d(date(2024, 1, 8)),
            ExpenseType.INSURANCE,
            "Annual hull & liability — AXA",
            5200.00,
            "EUR",
            None,
            None,
        ),
        (
            _d(date(2024, 2, 14)),
            ExpenseType.PARTS,
            "Left engine 50 h oil change",
            140.00,
            "EUR",
            None,
            None,
        ),
        (
            _d(date(2024, 2, 14)),
            ExpenseType.PARTS,
            "Right engine 50 h oil change",
            140.00,
            "EUR",
            None,
            None,
        ),
        (
            _d(date(2024, 4, 20)),
            ExpenseType.FUEL,
            "Total 100LL at EHRD",
            285.00,
            "EUR",
            90.0,
            "L",
        ),
        (
            _d(date(2024, 8, 31)),
            ExpenseType.FUEL,
            "Shell 100LL at EBBR",
            312.00,
            "EUR",
            98.0,
            "L",
        ),
        (
            _d(date(2024, 10, 3)),
            ExpenseType.PARTS,
            "Left propeller governor overhaul",
            1450.00,
            "EUR",
            None,
            None,
        ),
        (
            _d(date(2025, 2, 5)),
            ExpenseType.FUEL,
            "Q8 100LL at EBOS",
            290.00,
            "EUR",
            92.0,
            "L",
        ),
    ]:
        db.session.add(
            Expense(
                aircraft_id=seminole.id,
                date=exp_date,
                expense_type=etype,
                description=desc,
                amount=amount,
                currency=currency,
                quantity=qty,
                unit=unit,
            )
        )

    # Robin DR-401 — diesel, lower fuel cost per litre
    for exp_date, etype, desc, amount, currency, qty, unit in [
        (
            _d(date(2024, 1, 12)),
            ExpenseType.INSURANCE,
            "Annual hull & liability — Generali",
            1950.00,
            "EUR",
            None,
            None,
        ),
        (
            _d(date(2024, 3, 15)),
            ExpenseType.PARTS,
            "Annual inspection — EBGT MRO",
            880.00,
            "EUR",
            None,
            None,
        ),
        (
            _d(date(2024, 6, 5)),
            ExpenseType.FUEL,
            "Jet-A1 at EBGT",
            82.00,
            "EUR",
            60.0,
            "L",
        ),
        (
            _d(date(2024, 9, 17)),
            ExpenseType.FUEL,
            "Jet-A1 at EBOS",
            70.00,
            "EUR",
            52.0,
            "L",
        ),
        (
            _d(date(2025, 1, 30)),
            ExpenseType.OTHER,
            "Avionics software update — Garmin",
            240.00,
            "EUR",
            None,
            None,
        ),
    ]:
        db.session.add(
            Expense(
                aircraft_id=robin.id,
                date=exp_date,
                expense_type=etype,
                description=desc,
                amount=amount,
                currency=currency,
                quantity=qty,
                unit=unit,
            )
        )

    # ── Phase 9: Documents ────────────────────────────────────────────────────
    _seed_documents(c172, seminole, robin)

    # ── Phase 10: Backup records ──────────────────────────────────────────────
    _seed_backup_records(_dt)

    # ── Phase 11: Share tokens ────────────────────────────────────────────────
    # Tokens must be globally unique across all demo slots, so generate them
    # rather than using hardcoded strings.
    import secrets as _secrets

    def _unique_token():
        while True:
            t = _secrets.token_urlsafe(12)[:16]
            if not ShareToken.query.filter_by(
                token_digest=ShareToken.digest(t)
            ).first():
                return t

    db.session.add(
        ShareToken(aircraft_id=c172.id, token=_unique_token(), access_level="summary")
    )
    db.session.add(
        ShareToken(aircraft_id=seminole.id, token=_unique_token(), access_level="full")
    )

    # ── Phase 12: Snags ───────────────────────────────────────────────────────
    # OO-PNH: one grounding snag (simulates a grounded aircraft)
    db.session.add(
        Snag(
            aircraft_id=c172.id,
            title="Left main gear door does not latch securely",
            description="Door pops open during rollout. Possible broken latch mechanism. Observed on last 3 landings.",
            reporter="J. Vogel",
            is_grounding=True,
            reported_at=_dt(datetime(2026, 4, 10, 14, 32, 0, tzinfo=UTC)),
        )
    )
    # OO-ABC: one non-grounding cosmetic snag
    db.session.add(
        Snag(
            aircraft_id=seminole.id,
            title="Right cabin door seal leaking — wind noise above 100 kt",
            description="Seal visibly worn near upper hinge. Annoying but not safety-critical.",
            reporter="M. Dupont",
            is_grounding=False,
            reported_at=_dt(datetime(2026, 3, 25, 9, 15, 0, tzinfo=UTC)),
        )
    )
    # OO-GRN: no open snags (clean aircraft)

    # ── Aircraft photos ───────────────────────────────────────────────────────
    _seed_photos(c172, seminole, robin, jodel)

    # ── Phase 20: Mass & Balance ──────────────────────────────────────────────
    _seed_wb(c172, robin, jodel, _d)

    # ── Phase 30: GPS tracks ──────────────────────────────────────────────────
    _seed_gps_tracks(c172, seminole, robin, jodel, _d)

    return [c172, seminole, robin, jodel]


_SEED_UPLOAD_OVERRIDE: ContextVar[str | None] = ContextVar(
    "seed_upload_override", default=None
)


@contextmanager
def seed_upload_folder(path: str) -> Iterator[None]:
    """Stage bundle files for this seed without changing another request's config."""
    token = _SEED_UPLOAD_OVERRIDE.set(path)
    try:
        yield
    finally:
        _SEED_UPLOAD_OVERRIDE.reset(token)


def _seed_upload_path() -> str:
    from flask import current_app

    override = _SEED_UPLOAD_OVERRIDE.get()
    if override is not None:
        return override
    try:
        return str(current_app.config.get("UPLOAD_FOLDER", "/data/uploads"))
    except RuntimeError:
        return "/data/uploads"


def _copy_seed_doc(
    src_name: str, label: str, upload_folder: str
) -> tuple[str, str, int | None]:
    """Copy a seed doc to the upload folder, return (stored_name, mime_type, size_bytes)."""
    src = os.path.join(_SEED_DOCS_DIR, src_name)
    ext = os.path.splitext(src_name)[1]
    stored = f"doc_{label}_{uuid.uuid4().hex[:12]}{ext}"
    dest = os.path.join(upload_folder, stored)
    mime = mimetypes.guess_type(src_name)[0] or "text/plain"
    size = None
    if os.path.exists(src):
        try:
            os.makedirs(upload_folder, exist_ok=True)
            shutil.copy2(src, dest)
            size = os.path.getsize(dest)
        except OSError:
            _log.warning("Seed file copy failed for %s", src_name, exc_info=True)
    return stored, mime, size


def _seed_photos(
    c172: Aircraft,
    seminole: Aircraft,
    robin: Aircraft,
    jodel: Aircraft,
) -> None:
    """Copy bundled seed JPEGs into the upload folder and create AircraftPhoto rows."""
    upload_folder = _seed_upload_path()

    tenant_slug = c172.tenant.slug or "demo"

    # (aircraft, sort_order, source_filename)
    entries: list[tuple] = [
        (c172, 1, "oo-pnh-left-side.jpg"),
        (c172, 2, "oo-pnh-cockpit.jpg"),
    ]
    if seminole:
        entries += [
            (seminole, 1, "oo-abc-ramp.jpg"),
            (seminole, 2, "oo-abc-interior.jpg"),
        ]
    if robin:
        entries += [(robin, 1, "oo-grn-taxiing.jpg")]
    if jodel:
        entries += [(jodel, 1, "oo-tch-flying.jpg")]

    for ac, order, orig_name in entries:
        _seed_one_photo(ac, tenant_slug, order, orig_name, upload_folder)


def _seed_one_photo(
    ac: Aircraft, tenant_slug: str, order: int, orig_name: str, upload_folder: str
) -> None:
    """Copy one bundled seed JPEG into the upload folder and create its
    AircraftPhoto row. Shared by _seed_photos's per-tenant loop above and by
    seed_shared_ownership_tenant, whose one aircraft lives in a different
    tenant so it can't just be added to that loop's entries list."""
    src = os.path.join(_SEED_DOCS_DIR, orig_name)
    if not os.path.exists(src):
        return
    safe_reg = ac.registration.replace("/", "-").replace(" ", "-").upper()
    photo_dir = os.path.join(upload_folder, tenant_slug, safe_reg, "photos")
    try:
        os.makedirs(photo_dir, exist_ok=True)
        fname = f"{order:02d}-{uuid.uuid4().hex[:6]}.jpg"
        shutil.copy2(src, os.path.join(photo_dir, fname))
    except OSError as exc:
        _log.warning("Seed photo copy failed for %s: %s", orig_name, exc)
        return
    db.session.add(
        AircraftPhoto(
            aircraft_id=ac.id,
            filename=f"{tenant_slug}/{safe_reg}/photos/{fname}",
            original_filename=orig_name,
            sort_order=order,
        )
    )


def _seed_airworthiness(robin: Aircraft, _d) -> None:
    from datetime import date as _date

    db.session.flush()  # ensure components are persisted before querying

    engine_comp = next(
        (c for c in robin.components if c.type == ComponentType.ENGINE), None
    )
    prop_comp = next(
        (c for c in robin.components if c.type == ComponentType.PROPELLER), None
    )

    airframe_comp = Component(
        aircraft_id=robin.id,
        type=ComponentType.AIRFRAME,
        make="Robin",
        model="DR 400/140B",
        installed_at=_d(_date(2020, 3, 12)),
    )
    db.session.add(airframe_comp)
    db.session.flush()

    node_airframe = EASASourceNode(
        component_id=airframe_comp.id,
        tc_holder_node_id="10804",
        tc_holder_name="CEAPR",
        type_node_id="14407",
        type_name="DR 400",
        model_node_id="22941",
        model_name="DR 400/140 B",
    )
    node_engine = EASASourceNode(
        component_id=engine_comp.id,
        tc_holder_node_id="10806",
        tc_holder_name="Continental GmbH",
        type_node_id="14343",
        type_name="TAE125",
        model_node_id="22251",
        model_name="TAE 125-02-114",
    )
    node_prop = EASASourceNode(
        component_id=prop_comp.id,
        tc_holder_node_id="10856",
        tc_holder_name="MT-Propeller Entwicklungen GmbH",
        type_node_id="24711",
        type_name="MTV-6",
        model_node_id="24755",
        model_name="MTV-6-A",
    )
    db.session.add_all([node_airframe, node_engine, node_prop])
    db.session.flush()

    # 6 known ADs: 4 airframe, 1 engine, 1 propeller — mixed statuses for dev variety
    _ad_seed = [
        # (reference, node, status, compliance_date, notes)
        (
            "AD 2014-0002",
            node_airframe,
            AirworthinessDocStatus.COMPLIED,
            _d(_date(2020, 3, 12)),
            "Complied at installation",
        ),
        (
            "AD 2018-0017",
            node_airframe,
            AirworthinessDocStatus.COMPLIED,
            _d(_date(2020, 3, 12)),
            "Complied at installation",
        ),
        (
            "AD 2018-0018",
            node_airframe,
            AirworthinessDocStatus.COMPLIED,
            _d(_date(2020, 3, 12)),
            "Complied at installation",
        ),
        (
            "AD 2023-0048",
            node_airframe,
            AirworthinessDocStatus.PENDING_REVIEW,
            None,
            None,
        ),
        (
            "AD 2012-0116",
            node_engine,
            AirworthinessDocStatus.QUESTION,
            None,
            "Check with maintenance org whether this applies to TAE 125-02-114",
        ),
        (
            "AD 2006-0345R",
            node_prop,
            AirworthinessDocStatus.COMPLIED,
            _d(_date(2021, 6, 15)),
            None,
        ),
    ]
    for ref, node, status, comp_date, notes in _ad_seed:
        slug = ref.replace(" ", "_")
        doc = AirworthinessDocument(
            doc_type=AirworthinessDocType.AD,
            reference=ref,
            source_node_id=node.id,
            doc_url=f"https://ad.easa.europa.eu/ad/{slug}",
        )
        db.session.add(doc)
        db.session.flush()
        db.session.add(
            AirworthinessDocumentStatus(
                aircraft_id=robin.id,
                document_id=doc.id,
                status=status,
                notes=notes,
                compliance_date=comp_date,
            )
        )

    # ARC — annual airworthiness review certificate (manual entry, not synced)
    arc_doc = AirworthinessDocument(
        doc_type=AirworthinessDocType.ARC,
        reference="ARC 2026-03",
        title="Annual Review Certificate",
        component_id=airframe_comp.id,
        expiry_date=_d(_date(2027, 3, 12)),
    )
    db.session.add(arc_doc)
    db.session.flush()
    db.session.add(
        AirworthinessDocumentStatus(
            aircraft_id=robin.id,
            document_id=arc_doc.id,
            status=AirworthinessDocStatus.COMPLIED,
            compliance_date=_d(_date(2026, 3, 12)),
        )
    )

    # Installed STC for diesel engine conversion
    db.session.add(
        InstalledSTC(
            aircraft_id=robin.id,
            stc_number="EASA.A.S.01380",
            title="TAE 125-02-114 diesel engine installation",
            tc_holder="CEAPR",
            installation_date=_d(_date(2020, 3, 12)),
        )
    )


def _seed_documents(
    c172: Aircraft,
    seminole: Aircraft,
    robin: Aircraft,
) -> None:
    upload_folder = _seed_upload_path()

    # (source_file, title, is_sensitive, aircraft, component)
    seed_entries: list[tuple] = [
        ("oo-pnh_arc_2025.pdf", "Annual Review Certificate 2025", False, c172, None),
        ("oo-pnh_weight_balance.pdf", "Weight & Balance Sheet", False, c172, None),
        ("oo-pnh_insurance_2025.pdf", "Insurance Certificate 2025", True, c172, None),
    ]
    if seminole:
        seed_entries.append(
            (
                "oo-abc_arc_2026.pdf",
                "Annual Review Certificate 2026",
                False,
                seminole,
                None,
            )
        )
    if robin:
        seed_entries += [
            (
                "oo-grn_arc_2027.pdf",
                "Annual Review Certificate 2027",
                False,
                robin,
                None,
            ),
            (
                "oo-grn_engine_logbook.pdf",
                "Continental CD-155 Engine Logbook",
                False,
                robin,
                robin.components[0] if robin.components else None,
            ),
        ]

    for src_name, title, sensitive, aircraft, comp in seed_entries:
        label = f"comp{comp.id}" if comp else f"ac{aircraft.id}"
        stored, mime, size = _copy_seed_doc(src_name, label, upload_folder)
        is_insurance = title == "Insurance Certificate 2025"
        is_arc = title.startswith("Annual Review Certificate") and not comp
        doc_type = None
        valid_until = None
        if is_insurance:
            doc_type = DocType.INSURANCE_CERT
            valid_until = aircraft.insurance_expiry
        elif is_arc:
            doc_type = DocType.ARC
            valid_until = aircraft.arc_expiry
        db.session.add(
            Document(
                aircraft_id=aircraft.id,
                component_id=comp.id if comp else None,
                filename=stored,
                original_filename=src_name,
                mime_type=mime,
                size_bytes=size,
                title=title,
                doc_type=doc_type,
                valid_until=valid_until,
                is_sensitive=sensitive,
            )
        )


def _seed_backup_records(_dt) -> None:
    from flask import current_app  # pyright: ignore[reportMissingImports]

    try:
        backup_folder = current_app.config.get("BACKUP_FOLDER", "/data/backups")
    except RuntimeError:
        backup_folder = "/data/backups"

    if not os.path.isdir(backup_folder):
        return

    for fname in sorted(os.listdir(backup_folder)):
        if not fname.endswith((".zip.enc", ".zip")):
            continue
        path = os.path.join(backup_folder, fname)
        stat = os.stat(path)
        h = hashlib.sha256()
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(65536), b""):
                h.update(chunk)
        db.session.add(
            BackupRecord(
                filename=fname,
                path=path,
                size_bytes=stat.st_size,
                sha256=h.hexdigest(),
                created_at=datetime.fromtimestamp(stat.st_mtime, tz=UTC),
                status="ok",
            )
        )


def _seed_wb(
    c172: Aircraft,
    robin: Aircraft,
    jodel: Aircraft,
    _d,
) -> None:
    """Seed W&B configurations and sample calculations for OO-PNH, OO-GRN, and OO-TCH."""

    # ── OO-PNH (Cessna 172S Skyhawk, Avgas) ──────────────────────────────────
    # Arms from C172S POH (firewall datum), approximate values
    c172.fuel_type = "avgas"
    cfg_c172 = WeightBalanceConfig(
        aircraft_id=c172.id,
        empty_weight=760.0,
        empty_cg_arm=1.003,
        max_takeoff_weight=1111.0,
        forward_cg_limit=0.889,
        aft_cg_limit=1.219,
        fuel_unit="L",
        datum_note="Firewall",
    )
    db.session.add(cfg_c172)
    db.session.flush()

    # (label, arm, limit, is_fuel, position) — limit is capacity (L) for fuel, max_weight (kg) for non-fuel
    # Main wing tank + optional aux belly tank at a noticeably different arm.
    stations_c172 = [
        ("Pilot + Co-pilot", 1.016, 190.0, False, 0),
        ("Rear passengers", 1.854, 190.0, False, 1),
        ("Baggage area 1", 2.540, 54.4, False, 2),
        ("Fuel tank (main)", 1.219, 262.5, True, 3),  # 262.5 L main wing tank
        ("Fuel tank (aux)", 0.946, 60.0, True, 4),  # 60 L aux belly tank, more forward
    ]
    for label, arm, limit, is_fuel, pos in stations_c172:
        cap = limit if is_fuel else None
        st = WeightBalanceStation(
            config_id=cfg_c172.id,
            label=label,
            arm=arm,
            max_weight=None if is_fuel else limit,
            capacity=cap,
            is_fuel=is_fuel,
            position=pos,
        )
        db.session.add(st)
    db.session.flush()

    # Look up stations by position so we can reference their IDs
    c172_sts = {st.position: st for st in cfg_c172.stations}

    # Sample: pilot + copilot, main tank half-full, aux tank empty
    # station_weights stores: volume (L) for fuel stations, kg for non-fuel
    fuel_vol_main = 131.25  # L — main tank half full
    fuel_vol_aux = 0.0  # L — aux tank empty
    fuel_kg_main = fuel_vol_main * 0.72
    fuel_kg_aux = fuel_vol_aux * 0.72
    sw_normal = {
        str(c172_sts[0].id): 160.0,  # kg — pilot + copilot
        str(c172_sts[1].id): 0.0,  # kg — no rear pax
        str(c172_sts[2].id): 10.0,  # kg — small bag
        str(c172_sts[3].id): fuel_vol_main,  # L — main wing
        str(c172_sts[4].id): fuel_vol_aux,  # L — aux belly
    }
    ew, ea = 760.0, 1.003
    total_m = (
        ew * ea
        + 160.0 * 1.016
        + 0.0
        + 10.0 * 2.540
        + fuel_kg_main * 1.219
        + fuel_kg_aux * 0.946
    )
    total_w = ew + 160.0 + 0.0 + 10.0 + fuel_kg_main + fuel_kg_aux
    cg_normal = total_m / total_w
    db.session.add(
        WeightBalanceEntry(
            config_id=cfg_c172.id,
            date=_d(date(2026, 5, 6)),
            label="Pre-flight EBOS–EHRD",
            total_weight=round(total_w, 2),
            loaded_cg=round(cg_normal, 3),
            is_in_envelope=True,
            station_weights=sw_normal,
        )
    )

    # ── OO-GRN (Robin DR-401/155CDI, Jet-A1) ─────────────────────────────────
    robin.fuel_type = "jet_a1"
    cfg_robin = WeightBalanceConfig(
        aircraft_id=robin.id,
        empty_weight=650.0,
        empty_cg_arm=0.268,
        max_takeoff_weight=900.0,
        forward_cg_limit=0.180,
        aft_cg_limit=0.380,
        fuel_unit="L",
        datum_note="Nose tip",
    )
    db.session.add(cfg_robin)
    db.session.flush()

    stations_robin = [
        ("Pilot + Co-pilot", 0.300, 170.0, False, 0),
        ("Rear passengers", 0.830, 160.0, False, 1),
        ("Baggage", 1.250, 40.0, False, 2),
        ("Fuel tank", 0.400, 100.0, True, 3),  # 100 L sample load
    ]
    for label, arm, limit, is_fuel, pos in stations_robin:
        st = WeightBalanceStation(
            config_id=cfg_robin.id,
            label=label,
            arm=arm,
            max_weight=None if is_fuel else limit,
            capacity=160.0 if is_fuel else None,  # 160 L total usable capacity
            is_fuel=is_fuel,
            position=pos,
        )
        db.session.add(st)
    db.session.flush()

    robin_sts = {st.position: st for st in cfg_robin.stations}

    fuel_vol_robin = 100.0  # L
    fuel_kg_robin = fuel_vol_robin * 0.81  # jet_a1 density
    sw_robin = {
        str(robin_sts[0].id): 150.0,  # kg
        str(robin_sts[1].id): 0.0,  # kg
        str(robin_sts[2].id): 5.0,  # kg
        str(robin_sts[3].id): fuel_vol_robin,  # L
    }
    ew2, ea2 = 650.0, 0.268
    total_m2 = ew2 * ea2 + 150.0 * 0.300 + 0.0 + 5.0 * 1.250 + fuel_kg_robin * 0.400
    total_w2 = ew2 + 150.0 + 0.0 + 5.0 + fuel_kg_robin
    cg_robin = total_m2 / total_w2
    db.session.add(
        WeightBalanceEntry(
            config_id=cfg_robin.id,
            date=_d(date(2026, 5, 6)),
            label="Pre-flight EBGT–EBOS",
            total_weight=round(total_w2, 2),
            loaded_cg=round(cg_robin, 3),
            is_in_envelope=True,
            station_weights=sw_robin,
        )
    )

    # ── OO-TCH (Jodel DR-1050 Ambassadeur, Avgas) — polygon envelope ─────────
    # Classic 2-seat vintage aircraft; non-rectangular CG envelope (dogleg
    # forward limit) from the POH expressed originally in inches / lb.
    # Polygon vertices converted: 1 in = 0.0254 m, 1 lb = 0.453592 kg.
    # Original points (arm in, weight lb):
    #   (11.5, 1000), (11.5, 1200), (14, 1500), (21, 1500), (21, 1000)
    jodel.fuel_type = "avgas"
    jodel_poly = [
        [0.292, 453.6],  # fwd / light   (11.5 in / 1000 lb)
        [0.292, 544.3],  # fwd / medium  (11.5 in / 1200 lb) — dogleg knee
        [0.356, 680.4],  # fwd / heavy   (14 in  / 1500 lb)
        [0.533, 680.4],  # aft / heavy   (21 in  / 1500 lb)
        [0.533, 453.6],  # aft / light   (21 in  / 1000 lb)
    ]
    cfg_jodel = WeightBalanceConfig(
        aircraft_id=jodel.id,
        empty_weight=448.0,
        empty_cg_arm=0.393,
        # Scalar limits match polygon extremes (used as fallback display only)
        max_takeoff_weight=680.4,
        forward_cg_limit=0.292,
        aft_cg_limit=0.533,
        fuel_unit="L",
        datum_note="Nose tip",
        envelope_points=jodel_poly,
    )
    db.session.add(cfg_jodel)
    db.session.flush()

    stations_jodel = [
        ("Pilot + passenger", 0.348, 170.0, False, 0),
        ("Baggage", 0.850, 15.0, False, 1),
        ("Fuel tank", 0.405, 80.0, True, 2),  # 80 L usable
    ]
    for label, arm, limit, is_fuel, pos in stations_jodel:
        st = WeightBalanceStation(
            config_id=cfg_jodel.id,
            label=label,
            arm=arm,
            max_weight=None if is_fuel else limit,
            capacity=80.0 if is_fuel else None,
            is_fuel=is_fuel,
            position=pos,
        )
        db.session.add(st)
    db.session.flush()

    jodel_sts = {st.position: st for st in cfg_jodel.stations}

    # Sample: solo flight, 30 L fuel — weight 551.6 kg, CG 0.389 m (inside polygon)
    fuel_vol_jodel = 30.0  # L
    fuel_kg_jodel = fuel_vol_jodel * 0.72  # avgas
    sw_jodel = {
        str(jodel_sts[0].id): 80.0,  # kg — pilot only
        str(jodel_sts[1].id): 2.0,  # kg — light bag
        str(jodel_sts[2].id): fuel_vol_jodel,  # L
    }
    ew3, ea3 = 448.0, 0.393
    total_m3 = ew3 * ea3 + 80.0 * 0.348 + 2.0 * 0.850 + fuel_kg_jodel * 0.405
    total_w3 = ew3 + 80.0 + 2.0 + fuel_kg_jodel
    cg_jodel = total_m3 / total_w3
    db.session.add(
        WeightBalanceEntry(
            config_id=cfg_jodel.id,
            date=_d(date(2026, 5, 1)),
            label="Solo local — EBGT",
            total_weight=round(total_w3, 2),
            loaded_cg=round(cg_jodel, 3),
            is_in_envelope=True,
            station_weights=sw_jodel,
        )
    )


def _seed_gps_tracks(
    c172: Aircraft,
    seminole: Aircraft,
    robin: Aircraft,
    jodel: Aircraft,
    _d,
) -> None:
    """Load pre-processed GPS tracks from seed_tracks.json and attach to the fleet.

    30 tracks (all EBST home base, Belgium/France/England routes) are distributed
    across the 4 aircraft.  Each aircraft gets one AircraftGpsImportBatch plus
    individual Flight records with track_geojson, nature, notes and crew set.
    Dates are expressed relative to _SEED_REF_DATE so _d() shifts them at runtime.

    Track assignment  (indices into seed_tracks.json):
      OO-PNH C172      0–7   local + EBMO + EBNM training flights
      OO-ABC Seminole  8–14  EDRK / LFRG cross-countries + local
      OO-GRN Robin    15–22  local + England trip via LFAC/EGHO/EGSU/EGSC
      OO-TCH Jodel    23–29  England return + EBZW + EBAW cross-country
    """
    data_path = os.path.join(os.path.dirname(__file__), "data", "seed_tracks.json")
    if not os.path.exists(data_path):
        _log.warning("seed_tracks.json not found — GPS tracks not seeded")
        return

    with open(data_path, encoding="utf-8") as fh:
        tracks = json.load(fh)

    # Per-track metadata: (nature_of_flight, notes, pilot_name)
    # Aligned to the same order as the slices below.
    _slices_meta: list[tuple[Aircraft, list, list[tuple]]] = [
        (
            c172,
            tracks[0:8],
            [
                # EBST home-base training flights + short cross-countries
                ("Training", None, "P. Laurent"),
                ("Training", None, "S. Martin"),
                ("Training", None, "A. Claes"),
                ("Navigation", "Cross-country EBST–EBMO", "T. Bertrand"),
                ("Training", None, "P. Laurent"),
                ("Navigation", None, "S. Martin"),
                ("Navigation", "Solo cross-country EBST–EBNM", "A. Claes"),
                ("Navigation", None, "T. Bertrand"),
            ],
        ),
        (
            seminole,
            tracks[8:15],
            [
                # Germany + France cross-countries and local training
                ("Navigation", "Cross-country to Cochem-Winningen (EDRK)", "J. Vogel"),
                ("Navigation", None, "J. Vogel"),
                ("Navigation", "Cross-country to Deauville (LFRG)", "M. Dupont"),
                ("Navigation", None, "M. Dupont"),
                ("Training", None, "J. Vogel"),
                ("Training", None, "J. Vogel"),
                ("Training", None, "M. Dupont"),
            ],
        ),
        (
            robin,
            tracks[15:23],
            [
                # Local flights + England trip outbound leg
                ("Local flight", None, "J. Vogel"),
                ("Local flight", None, "J. Vogel"),
                ("Local flight", None, "J. Vogel"),
                ("Local flight", None, "J. Vogel"),
                ("Navigation", "Cross-country to Calais-Dunkirk (LFAC)", "J. Vogel"),
                ("Navigation", "Channel crossing — Thruxton (EGHO)", "J. Vogel"),
                ("Navigation", None, "J. Vogel"),
                ("Navigation", None, "J. Vogel"),
            ],
        ),
        (
            jodel,
            tracks[23:30],
            [
                # England return leg + local flights + EBAW cross-country
                ("Navigation", "Return leg Cambridge (EGSC)–Calais (LFAC)", "J. Vogel"),
                ("Navigation", None, "J. Vogel"),
                ("Local flight", None, "J. Vogel"),
                ("Local flight", None, "J. Vogel"),
                ("Local flight", None, "J. Vogel"),
                ("Local flight", None, "J. Vogel"),
                ("Navigation", "Cross-country to Ostend (EBAW)", "J. Vogel"),
            ],
        ),
    ]

    for aircraft, aircraft_tracks, meta in _slices_meta:
        if not aircraft_tracks:
            continue

        batch = AircraftGpsImportBatch(
            aircraft_id=aircraft.id,
            source_filenames=["garmin_g1000_logs.csv"],
            format_detected="garmin_csv",
            segments_found=len(aircraft_tracks),
            segments_imported=len(aircraft_tracks),
        )
        db.session.add(batch)
        db.session.flush()

        for t, (nature, notes, pilot) in zip(aircraft_tracks, meta):
            geojson = {
                "type": "Feature",
                "geometry": {"type": "LineString", "coordinates": t["coordinates"]},
                "properties": {},
            }
            gps_track = GpsTrack(
                source_filename="garmin_g1000_logs.csv",
                departure_icao=t["dep"] or None,
                arrival_icao=t["arr"] or None,
                geojson=geojson,
            )
            db.session.add(gps_track)
            db.session.flush()
            fe = Flight(
                aircraft_id=aircraft.id,
                date=_d(date.fromisoformat(t["seed_date"])),
                departure_icao=t["dep"] or None,
                arrival_icao=t["arr"] or None,
                flight_time=t["flight_time_h"] or None,
                landing_count=t["landing_count"] or None,
                source="gps_import",
                gps_import_batch_id=batch.id,
                gps_track_id=gps_track.id,
                nature_of_flight=nature,
                notes=notes,
                pic_name=pilot,
            )
            db.session.add(fe)


def seed_pilot_profiles(
    user_id: int,
    date_offset_days=0,  # int or callable() -> int, evaluated per logbook entry
    license_number: str = "BE.PPL(A).20341",
    fleet_tenant_id: int | None = None,
) -> None:
    """Create a pilot profile + ~200 h logbook for the dev/demo user (J. Vogel).

    Training (2017–2018) on PA-28 at EBCI/EBNM; post-PPL cross-countries
    and currency on C172S and PA-44 Seminole.

    date_offset_days shifts every logbook date forward so a second pilot's
    entries look slightly different without duplicating the data.  Pass a
    callable (e.g. ``lambda: random.randint(1, 4)``) to get a fresh random
    offset per entry.
    """
    _base = date.today() - _SEED_REF_DATE

    def _d(d: date) -> date:
        offset = date_offset_days() if callable(date_offset_days) else date_offset_days
        return d + _base + timedelta(days=offset)

    db.session.add(
        PilotProfile(
            user_id=user_id,
            license_number=license_number,
            medical_expiry=_d(date(2026, 6, 20)),  # ~42 days out → warning on dashboard
            sep_expiry=_d(date(2026, 9, 30)),
            first_solo_date=_d(date(2017, 5, 27)),
            ppl_issue_date=_d(date(2017, 11, 4)),
        )
    )
    db.session.flush()

    # Seed pilot documents (licence + medical scan placeholders)
    upload_folder = _seed_upload_path()

    for src_name, doc_title, dtype, valid in [
        ("pilot_license.pdf", "PPL(A) Licence", DocType.LICENSE, None),
        (
            "pilot_medical.pdf",
            "Class 2 Medical Certificate",
            DocType.MEDICAL,
            _d(date(2026, 6, 20)),
        ),
    ]:
        stored, mime, size = _copy_seed_doc(src_name, f"pilot{user_id}", upload_folder)
        db.session.add(
            Document(
                pilot_user_id=user_id,
                filename=stored,
                original_filename=src_name,
                mime_type=mime,
                size_bytes=size,
                title=doc_title,
                doc_type=dtype,
                valid_until=valid,
                is_sensitive=True,
            )
        )

    # Compact row: (date, ac_type, reg, dep, arr, h_se, h_me, fn,
    #               ldg_d, ldg_n, night, instr, pic_name, remark)
    # fn: "P"=PIC, "D"=dual; h_se/h_me: single-pilot SE or ME time
    ip = "P. Laurent"  # main PPL instructor
    ic = "M. Charlier"  # secondary instructor
    jk = "J. Vogel"

    # Maps aircraft_type strings (as they appear in seed rows and GPS entries)
    # to ICAO type designators. PA-28-161 and PA-28-181 both map to P28A,
    # demonstrating that variants of the same family share one currency bucket.
    # "Jodel DR-1050 Ambassadeur" is absent: utils.resolve_aircraft_type_icao
    # resolves it from the ICAO type data (Centre Est DR-1050 → DR10).
    _TYPE_TO_ICAO: dict[str, str] = {
        # Logbook row keys
        "PA-28-161 Warrior II": "P28A",
        "PA-28-181 Archer III": "P28A",
        "C172S Skyhawk": "C172",
        "PA-44 Seminole": "P44A",
        "Robin DR-401/155CDI": "DR40",
        # GPS entry keys: f"{ac.make} {ac.model}"
        "Cessna 172S Skyhawk": "C172",
        "Piper PA-44-180 Seminole": "P44A",
        # "Robin DR-401/155CDI" already covered above (same string in both contexts)
        # "Jodel DR-1050 Ambassadeur": resolved without an entry (see above)
    }

    rows = [
        # ── PPL training 2017 — PA-28-161 at EBCI/EBNM ───────────────────────
        # Circuits, stalls, PFL, pre-solo  (5 dual sessions)
        (
            _d(date(2017, 4, 8)),
            "PA-28-161 Warrior II",
            "OO-HAW",
            "EBCI",
            "EBCI",
            0.8,
            None,
            "D",
            6,
            0,
            None,
            None,
            ip,
            f"Intro — effects of controls, {ip}",
        ),
        (
            _d(date(2017, 4, 22)),
            "PA-28-161 Warrior II",
            "OO-HAW",
            "EBCI",
            "EBCI",
            0.9,
            None,
            "D",
            5,
            0,
            None,
            None,
            ip,
            f"Stalls, slow flight, PFL — {ip}",
        ),
        (
            _d(date(2017, 5, 13)),
            "PA-28-161 Warrior II",
            "OO-HAW",
            "EBCI",
            "EBCI",
            0.9,
            None,
            "D",
            4,
            0,
            None,
            None,
            ip,
            f"Circuits — pre-solo check — {ip}",
        ),
        (
            _d(date(2017, 5, 27)),
            "PA-28-161 Warrior II",
            "OO-HAW",
            "EBCI",
            "EBCI",
            0.5,
            None,
            "P",
            3,
            0,
            None,
            None,
            jk,
            "First solo!",
        ),
        # Navigation exercises dual + solo XC
        (
            _d(date(2017, 7, 1)),
            "PA-28-161 Warrior II",
            "OO-HAW",
            "EBCI",
            "EBNM",
            1.2,
            None,
            "D",
            1,
            0,
            None,
            None,
            ip,
            f"First nav EBCI-EBNM — {ip}",
        ),
        (
            _d(date(2017, 7, 8)),
            "PA-28-161 Warrior II",
            "OO-HAW",
            "EBNM",
            "EBCI",
            1.0,
            None,
            "D",
            1,
            0,
            None,
            None,
            ip,
            f"Return nav EBNM-EBCI — {ip}",
        ),
        (
            _d(date(2017, 8, 19)),
            "PA-28-161 Warrior II",
            "OO-HAW",
            "EBCI",
            "ELLX",
            1.8,
            None,
            "D",
            1,
            0,
            None,
            None,
            ip,
            f"Long nav EBCI-ELLX — {ip}",
        ),
        (
            _d(date(2017, 8, 26)),
            "PA-28-161 Warrior II",
            "OO-HAW",
            "ELLX",
            "EBCI",
            1.8,
            None,
            "D",
            1,
            0,
            None,
            None,
            ip,
            f"Return ELLX-EBCI — {ip}",
        ),
        (
            _d(date(2017, 9, 16)),
            "PA-28-161 Warrior II",
            "OO-HAW",
            "EBCI",
            "LFQQ",
            1.3,
            None,
            "D",
            1,
            0,
            None,
            None,
            ip,
            f"International nav EBCI-LFQQ — {ip}",
        ),
        (
            _d(date(2017, 9, 23)),
            "PA-28-161 Warrior II",
            "OO-HAW",
            "LFQQ",
            "EBCI",
            1.3,
            None,
            "D",
            1,
            0,
            None,
            None,
            ip,
            f"Return LFQQ-EBCI — {ip}",
        ),
        (
            _d(date(2017, 10, 7)),
            "PA-28-161 Warrior II",
            "OO-HAW",
            "EBCI",
            "EBNM",
            1.1,
            None,
            "P",
            1,
            0,
            None,
            None,
            jk,
            "First solo cross-country EBCI-EBNM",
        ),
        (
            _d(date(2017, 10, 14)),
            "PA-28-161 Warrior II",
            "OO-HAW",
            "EBNM",
            "EBCI",
            1.0,
            None,
            "P",
            1,
            0,
            None,
            None,
            jk,
            "Solo return EBNM-EBCI",
        ),
        # Skills test
        (
            _d(date(2017, 11, 4)),
            "PA-28-161 Warrior II",
            "OO-HAW",
            "EBCI",
            "EBCI",
            1.5,
            None,
            "P",
            1,
            0,
            None,
            None,
            jk,
            "PPL Skills Test — examiner R. Pieters — PASS",
        ),
        # ── Post-PPL 2017–2018 — building hours on PA-28-181 ─────────────────
        (
            _d(date(2017, 11, 25)),
            "PA-28-181 Archer III",
            "OO-TOM",
            "EBCI",
            "EHRD",
            1.5,
            None,
            "P",
            1,
            0,
            None,
            None,
            jk,
            "First post-PPL XC EBCI-EHRD",
        ),
        (
            _d(date(2017, 11, 25)),
            "PA-28-181 Archer III",
            "OO-TOM",
            "EHRD",
            "EBCI",
            1.4,
            None,
            "P",
            1,
            0,
            None,
            None,
            jk,
            "Return EHRD-EBCI",
        ),
        (
            _d(date(2018, 1, 27)),
            "PA-28-181 Archer III",
            "OO-TOM",
            "EBCI",
            "LFQQ",
            1.3,
            None,
            "P",
            1,
            0,
            None,
            None,
            jk,
            "EBCI-LFQQ",
        ),
        (
            _d(date(2018, 1, 27)),
            "PA-28-181 Archer III",
            "OO-TOM",
            "LFQQ",
            "EBCI",
            1.3,
            None,
            "P",
            1,
            0,
            None,
            None,
            jk,
            "Return LFQQ-EBCI",
        ),
        (
            _d(date(2018, 4, 7)),
            "PA-28-181 Archer III",
            "OO-TOM",
            "EBCI",
            "ELLX",
            1.8,
            None,
            "P",
            1,
            0,
            None,
            None,
            jk,
            "EBCI-ELLX",
        ),
        (
            _d(date(2018, 4, 7)),
            "PA-28-181 Archer III",
            "OO-TOM",
            "ELLX",
            "EBCI",
            1.8,
            None,
            "P",
            1,
            0,
            None,
            None,
            jk,
            "Return ELLX-EBCI",
        ),
        (
            _d(date(2018, 5, 5)),
            "PA-28-181 Archer III",
            "OO-TOM",
            "EBCI",
            "EBOS",
            1.5,
            None,
            "P",
            1,
            0,
            None,
            None,
            jk,
            "EBCI-EBOS",
        ),
        (
            _d(date(2018, 5, 5)),
            "PA-28-181 Archer III",
            "OO-TOM",
            "EBOS",
            "EBCI",
            1.5,
            None,
            "P",
            1,
            0,
            None,
            None,
            jk,
            "Return EBOS-EBCI",
        ),
        (
            _d(date(2018, 6, 16)),
            "PA-28-181 Archer III",
            "OO-TOM",
            "EBCI",
            "EDDM",
            4.5,
            None,
            "P",
            1,
            0,
            None,
            None,
            jk,
            "Long XC EBCI-EDDM",
        ),
        (
            _d(date(2018, 7, 7)),
            "PA-28-181 Archer III",
            "OO-TOM",
            "EDDM",
            "EHRD",
            3.5,
            None,
            "P",
            1,
            0,
            None,
            None,
            jk,
            "EDDM-EHRD",
        ),
        (
            _d(date(2018, 7, 14)),
            "PA-28-181 Archer III",
            "OO-TOM",
            "EHRD",
            "EBCI",
            1.5,
            None,
            "P",
            1,
            0,
            None,
            None,
            jk,
            "Return EHRD-EBCI",
        ),
        # ── Night rating 2018 ─────────────────────────────────────────────────
        (
            _d(date(2018, 9, 1)),
            "PA-28-161 Warrior II",
            "OO-HAW",
            "EBCI",
            "EBCI",
            1.2,
            None,
            "D",
            4,
            0,
            1.2,
            None,
            ip,
            f"Night rating — circuits — {ip}",
        ),
        (
            _d(date(2018, 9, 8)),
            "PA-28-161 Warrior II",
            "OO-HAW",
            "EBCI",
            "EBCI",
            1.0,
            None,
            "D",
            5,
            0,
            1.0,
            None,
            ip,
            f"Night circuits — {ip}",
        ),
        (
            _d(date(2018, 9, 15)),
            "PA-28-161 Warrior II",
            "OO-HAW",
            "EBCI",
            "EBCI",
            0.8,
            None,
            "P",
            3,
            0,
            0.8,
            None,
            jk,
            "Solo night circuits",
        ),
        (
            _d(date(2018, 9, 22)),
            "PA-28-161 Warrior II",
            "OO-HAW",
            "EBCI",
            "EBNM",
            1.3,
            None,
            "D",
            0,
            1,
            1.3,
            None,
            ip,
            f"Night nav EBCI-EBNM — {ip}",
        ),
        (
            _d(date(2018, 9, 29)),
            "PA-28-161 Warrior II",
            "OO-HAW",
            "EBNM",
            "EBCI",
            1.2,
            None,
            "P",
            0,
            1,
            1.2,
            None,
            jk,
            "Solo night return EBNM-EBCI",
        ),
        # ── Building hours 2019 ───────────────────────────────────────────────
        (
            _d(date(2019, 5, 4)),
            "PA-28-181 Archer III",
            "OO-TOM",
            "EBCI",
            "EDDM",
            4.5,
            None,
            "P",
            1,
            0,
            None,
            None,
            jk,
            "Long XC EBCI-EDDM",
        ),
        (
            _d(date(2019, 5, 11)),
            "PA-28-181 Archer III",
            "OO-TOM",
            "EDDM",
            "ELLX",
            2.5,
            None,
            "P",
            1,
            0,
            None,
            None,
            jk,
            "EDDM-ELLX",
        ),
        (
            _d(date(2019, 5, 11)),
            "PA-28-181 Archer III",
            "OO-TOM",
            "ELLX",
            "EBCI",
            1.8,
            None,
            "P",
            1,
            0,
            None,
            None,
            jk,
            "ELLX-EBCI",
        ),
        (
            _d(date(2019, 8, 3)),
            "PA-28-181 Archer III",
            "OO-TOM",
            "EBCI",
            "EHRD",
            1.5,
            None,
            "P",
            1,
            0,
            None,
            None,
            jk,
            "EBCI-EHRD",
        ),
        (
            _d(date(2019, 8, 3)),
            "PA-28-181 Archer III",
            "OO-TOM",
            "EHRD",
            "EDDM",
            3.2,
            None,
            "P",
            1,
            0,
            None,
            None,
            jk,
            "EHRD-EDDM",
        ),
        (
            _d(date(2019, 8, 10)),
            "PA-28-181 Archer III",
            "OO-TOM",
            "EDDM",
            "EBCI",
            4.3,
            None,
            "P",
            1,
            0,
            None,
            None,
            jk,
            "Return EDDM-EBCI",
        ),
        (
            _d(date(2019, 9, 7)),
            "PA-28-161 Warrior II",
            "OO-HAW",
            "EBCI",
            "EBCI",
            1.0,
            None,
            "D",
            3,
            0,
            None,
            1.0,
            ic,
            f"Instrument approach practice under foggles — {ic}",
        ),
        # ── C172S currency + cross-countries 2020–2021 (OO-PNH) ──────────────
        (
            _d(date(2020, 3, 14)),
            "C172S Skyhawk",
            "OO-PNH",
            "EBOS",
            "EBBR",
            1.5,
            None,
            "P",
            1,
            0,
            None,
            None,
            jk,
            "Local VFR EBOS-EBBR",
            time(10, 30),
            time(12, 0),
        ),
        (
            _d(date(2020, 5, 2)),
            "C172S Skyhawk",
            "OO-PNH",
            "EBBR",
            "ELLX",
            1.7,
            None,
            "P",
            1,
            0,
            None,
            None,
            jk,
            "Navigation EBBR-ELLX",
            time(9, 45),
            time(11, 27),
        ),
        (
            _d(date(2020, 7, 19)),
            "C172S Skyhawk",
            "OO-PNH",
            "ELLX",
            "EDDM",
            3.5,
            None,
            "P",
            1,
            0,
            None,
            None,
            jk,
            "ELLX-EDDM — light turbulence over Vosges",
            time(8, 0),
            time(11, 30),
        ),
        (
            _d(date(2020, 9, 5)),
            "C172S Skyhawk",
            "OO-PNH",
            "EDDM",
            "EBOS",
            3.4,
            None,
            "P",
            1,
            0,
            None,
            None,
            jk,
            "Return EDDM-EBOS",
            time(9, 0),
            time(12, 24),
        ),
        # ── PA-44 Seminole checkout + currency (OO-ABC) ───────────────────────
        (
            _d(date(2020, 4, 10)),
            "PA-44 Seminole",
            "OO-ABC",
            "EBOS",
            "EHRD",
            None,
            1.4,
            "D",
            1,
            0,
            None,
            None,
            ic,
            f"PA-44 checkout — {ic}",
            time(10, 0),
            time(11, 24),
        ),
        (
            _d(date(2020, 6, 22)),
            "PA-44 Seminole",
            "OO-ABC",
            "EHRD",
            "EBBR",
            None,
            0.8,
            "P",
            1,
            0,
            None,
            None,
            jk,
            "Twin currency EHRD-EBBR",
            time(14, 0),
            time(14, 48),
        ),
        (
            _d(date(2020, 11, 15)),
            "PA-44 Seminole",
            "OO-ABC",
            "EBBR",
            "ELLX",
            None,
            1.3,
            "P",
            0,
            1,
            1.3,
            None,
            jk,
            "Night flight on twin EBBR-ELLX",
            time(19, 0),
            time(20, 18),
        ),
        (
            _d(date(2021, 2, 8)),
            "PA-44 Seminole",
            "OO-ABC",
            "ELLX",
            "EBOS",
            None,
            1.3,
            "P",
            1,
            0,
            None,
            None,
            jk,
            "Return ELLX-EBOS",
            time(10, 30),
            time(11, 48),
        ),
        # ── Mixed fleet 2021–2024 ─────────────────────────────────────────────
        (
            _d(date(2021, 1, 12)),
            "C172S Skyhawk",
            "OO-PNH",
            "EBOS",
            "EHAM",
            1.8,
            None,
            "P",
            1,
            0,
            None,
            0.5,
            jk,
            "IFR practice — vectors to ILS 18R",
            time(9, 15),
            time(11, 3),
        ),
        (
            _d(date(2021, 5, 15)),
            "C172S Skyhawk",
            "OO-PNH",
            "EBOS",
            "EDDM",
            4.5,
            None,
            "P",
            1,
            0,
            None,
            None,
            jk,
            "Summer cross-country EBOS-EDDM",
            time(7, 30),
            time(12, 0),
        ),
        (
            _d(date(2021, 5, 22)),
            "C172S Skyhawk",
            "OO-PNH",
            "EDDM",
            "EBOS",
            4.3,
            None,
            "P",
            1,
            0,
            None,
            None,
            jk,
            "Return EDDM-EBOS",
            time(9, 0),
            time(13, 18),
        ),
        (
            _d(date(2022, 5, 14)),
            "PA-44 Seminole",
            "OO-ABC",
            "EBOS",
            "ELLX",
            None,
            1.7,
            "P",
            1,
            0,
            None,
            None,
            jk,
            "Twin XC EBOS-ELLX",
            time(9, 30),
            time(11, 12),
        ),
        (
            _d(date(2022, 5, 14)),
            "PA-44 Seminole",
            "OO-ABC",
            "ELLX",
            "EBOS",
            None,
            1.7,
            "P",
            1,
            0,
            None,
            None,
            jk,
            "Return ELLX-EBOS",
            time(14, 0),
            time(15, 42),
        ),
        (
            _d(date(2022, 7, 2)),
            "C172S Skyhawk",
            "OO-PNH",
            "EBOS",
            "EDDM",
            4.5,
            None,
            "P",
            1,
            0,
            None,
            None,
            jk,
            "Summer holiday EBOS-EDDM",
            time(7, 30),
            time(12, 0),
        ),
        (
            _d(date(2022, 7, 9)),
            "C172S Skyhawk",
            "OO-PNH",
            "EDDM",
            "EBOS",
            4.3,
            None,
            "P",
            1,
            0,
            None,
            None,
            jk,
            "Return EDDM-EBOS",
            time(9, 0),
            time(13, 18),
        ),
        (
            _d(date(2023, 6, 5)),
            "Robin DR-401/155CDI",
            "OO-GRN",
            "EBGT",
            "EBOS",
            1.2,
            None,
            "P",
            1,
            0,
            None,
            None,
            jk,
            "Delivery flight from overhaul shop",
            time(11, 0),
            time(12, 12),
        ),
        (
            _d(date(2023, 7, 15)),
            "C172S Skyhawk",
            "OO-PNH",
            "EBOS",
            "ELLX",
            1.8,
            None,
            "P",
            1,
            0,
            None,
            None,
            jk,
            "EBOS-ELLX-EHRD triangle pt.1",
            time(9, 0),
            time(10, 48),
        ),
        (
            _d(date(2023, 7, 15)),
            "C172S Skyhawk",
            "OO-PNH",
            "ELLX",
            "EHRD",
            1.7,
            None,
            "P",
            1,
            0,
            None,
            None,
            jk,
            "pt.2",
            time(12, 0),
            time(13, 42),
        ),
        (
            _d(date(2023, 7, 22)),
            "C172S Skyhawk",
            "OO-PNH",
            "EHRD",
            "EBOS",
            1.4,
            None,
            "P",
            1,
            0,
            None,
            None,
            jk,
            "Return EHRD-EBOS",
            time(10, 0),
            time(11, 24),
        ),
        (
            _d(date(2023, 9, 17)),
            "Robin DR-401/155CDI",
            "OO-GRN",
            "EBOS",
            "EBGT",
            0.8,
            None,
            "P",
            1,
            0,
            None,
            None,
            jk,
            "Local flight EBOS-EBGT",
            time(11, 30),
            time(12, 18),
        ),
        (
            _d(date(2024, 2, 10)),
            "C172S Skyhawk",
            "OO-PNH",
            "EBOS",
            "EBBR",
            1.5,
            None,
            "P",
            1,
            0,
            None,
            None,
            jk,
            "Local VFR flight",
            time(10, 0),
            time(11, 30),
        ),
        (
            _d(date(2024, 4, 20)),
            "C172S Skyhawk",
            "OO-PNH",
            "EBBR",
            "ELLX",
            1.7,
            None,
            "P",
            1,
            0,
            None,
            None,
            jk,
            "Cross-country to Luxembourg",
            time(9, 30),
            time(11, 12),
        ),
        (
            _d(date(2024, 7, 5)),
            "C172S Skyhawk",
            "OO-PNH",
            "ELLX",
            "EBOS",
            1.7,
            None,
            "P",
            0,
            1,
            0.8,
            None,
            jk,
            "Night return — partial night",
            time(18, 30),
            time(20, 12),
        ),
        # ── 2026: currency flights + most recent (3 days ago) ────────────────
        (
            _d(date(2026, 2, 15)),
            "C172S Skyhawk",
            "OO-PNH",
            "EBBR",
            "EBOS",
            1.4,
            None,
            "P",
            1,
            0,
            None,
            None,
            jk,
            "Currency EBBR-EBOS",
            time(10, 0),
            time(11, 24),
        ),
        (
            _d(date(2026, 2, 22)),
            "C172S Skyhawk",
            "OO-PNH",
            "EBOS",
            "EHRD",
            1.3,
            None,
            "P",
            1,
            0,
            None,
            None,
            jk,
            "Currency EBOS-EHRD",
            time(9, 30),
            time(10, 48),
        ),
        (
            _d(date(2026, 3, 1)),
            "C172S Skyhawk",
            "OO-PNH",
            "EHRD",
            "EBOS",
            1.5,
            None,
            "P",
            1,
            0,
            None,
            None,
            jk,
            "Currency return EHRD-EBOS",
            time(13, 0),
            time(14, 30),
        ),
        (
            _d(date(2026, 5, 6)),
            "C172S Skyhawk",
            "OO-PNH",
            "EBOS",
            "EHRD",
            1.5,
            None,
            "P",
            1,
            0,
            None,
            None,
            jk,
            "Local VFR EBOS-EHRD",
            time(10, 30),
            time(12, 0),
        ),
    ]

    for row in rows:
        (
            dt,
            ac_type,
            reg,
            dep,
            arr,
            h_se,
            h_me,
            fn,
            ldg_d,
            ldg_n,
            night,
            instr,
            pic_name,
            remark,
        ) = row[:14]
        dep_time = row[14] if len(row) > 14 else None
        arr_time = row[15] if len(row) > 15 else None
        hours = h_se if h_se is not None else h_me
        db.session.add(
            Flight(
                pic_user_id=user_id,
                date=dt,
                other_aircraft_type=ac_type,
                other_aircraft_type_icao=_TYPE_TO_ICAO.get(ac_type),
                other_aircraft_registration=reg,
                departure_icao=dep,
                arrival_icao=arr,
                departure_time=dep_time,
                arrival_time=arr_time,
                pic_name=pic_name,
                single_pilot_se=h_se,
                single_pilot_me=h_me,
                landings_day=ldg_d if ldg_d else None,
                landings_night=ldg_n if ldg_n else None,
                night_time=night,
                instrument_time=instr,
                function_pic=hours if fn == "P" else None,
                function_dual=hours if fn == "D" else None,
                notes=remark,
            )
        )

    # ── GPS-tracked flights: link this pilot's own logbook to them ────────────
    # Query Flight records where J. Vogel is named PIC (free text, from the
    # earlier airframe seeding) and a GPS track exists, scoped to the current
    # user's tenant to avoid cross-slot contamination in the demo environment
    # (which calls this function for every slot). Unified model: this
    # *updates the same row in place* (claiming pic_user_id) rather than
    # creating a second, linked PilotLogbookEntry row — user_id here is the
    # same person as the free-text "J. Vogel" pic_name.
    from models import Aircraft as _AC  # pyright: ignore[reportMissingImports]
    from models import TenantUser as _TU

    _tu = _TU.query.filter_by(user_id=user_id).first()
    # Use an explicit fleet_tenant_id when the user's own tenant has no aircraft
    # (e.g. a sole-pilot sub-tenant that shares GPS tracks with the fleet tenant).
    _gps_tenant_id = (
        fleet_tenant_id
        if fleet_tenant_id is not None
        else (_tu.tenant_id if _tu else None)
    )
    jk_gps_flights = (
        (
            Flight.query.join(_AC, _AC.id == Flight.aircraft_id)
            .filter(_AC.tenant_id == _gps_tenant_id)
            .filter(Flight.pic_name == "J. Vogel")
            .filter(Flight.gps_track_id.isnot(None))
            .order_by(Flight.date)
            .all()
        )
        if _gps_tenant_id
        else []
    )
    for fe in jk_gps_flights:
        ac = db.session.get(_AC, fe.aircraft_id)
        if ac is None:
            continue
        ft = float(fe.flight_time or 1.0)
        is_me = "Seminole" in (ac.model or "") or "PA-44" in (ac.model or "")
        fe.pic_user_id = user_id
        fe.single_pilot_se = ft if not is_me else None
        fe.single_pilot_me = ft if is_me else None
        fe.function_pic = ft
        fe.landings_day = fe.landing_count or 0


def seed_personal_minimums(user_id: int) -> None:
    """One superseded revision and one active revision, so the history /
    evolution feature is visible in demo/dev mode (docs/backlog.md "Pilots:
    personal minimums")."""
    _base = date.today() - _SEED_REF_DATE

    def _d(d: date) -> date:
        return d + _base

    old = PersonalMinimumsRevision(
        user_id=user_id,
        revision_number=1,
        status=PersonalMinimumsStatus.SUPERSEDED,
        published_on=_d(date(2025, 1, 15)),
        experience_hours=120.5,
        experience_note="VFR only",
    )
    db.session.add(old)
    db.session.flush()
    old_winds = PersonalMinimumsSection(revision_id=old.id, title="Winds", sort_order=0)
    db.session.add(old_winds)
    db.session.flush()
    db.session.add(
        PersonalMinimumsItem(
            section_id=old_winds.id,
            label="Max crosswind component",
            value="12 kt",
            sort_order=0,
        )
    )

    active = PersonalMinimumsRevision(
        user_id=user_id,
        revision_number=2,
        status=PersonalMinimumsStatus.ACTIVE,
        published_on=_d(date(2026, 3, 1)),
        experience_hours=205.0,
        experience_note="VFR only",
    )
    db.session.add(active)
    db.session.flush()

    winds = PersonalMinimumsSection(revision_id=active.id, title="Winds", sort_order=0)
    db.session.add(winds)
    db.session.flush()
    for i, (label, value) in enumerate(
        [
            ("Max surface wind", "20 kt"),
            ("Max wind / gust differential", "8 kt"),
            ("Max crosswind component", "15 kt"),
        ]
    ):
        db.session.add(
            PersonalMinimumsItem(
                section_id=winds.id, label=label, value=value, sort_order=i
            )
        )

    weather = PersonalMinimumsSection(
        revision_id=active.id, title="Weather", sort_order=1
    )
    db.session.add(weather)
    db.session.flush()
    for i, (label, value) in enumerate(
        [
            ("Minimum ceiling, day", "1500 ft"),
            ("Minimum visibility, day", "8 km"),
        ]
    ):
        db.session.add(
            PersonalMinimumsItem(
                section_id=weather.id, label=label, value=value, sort_order=i
            )
        )

    recency = PersonalMinimumsSection(
        revision_id=active.id, title="Recency commitments", sort_order=2
    )
    db.session.add(recency)
    db.session.flush()
    db.session.add(
        PersonalMinimumsItem(
            section_id=recency.id,
            label="Familiar airports only after (days without flying)",
            value="30 days",
            semantic_tag=PersonalMinimumsTag.MAX_DAYS_SINCE_LAST_FLIGHT,
            numeric_value=30,
            sort_order=0,
        )
    )


def seed_reservations(aircraft_list: list, user_ids: list[int]) -> None:
    """Seed ~2 weeks of reservations across the fleet.

    aircraft_list: list of Aircraft objects from seed_fleet()
    user_ids: list of user IDs to cycle through as pilots (at least one)
    """

    def _rdt(days: int, hour: int, minute: int = 0) -> datetime:
        """Return a UTC datetime that is `days` days from today at HH:MM."""
        d = date.today() + timedelta(days=days)
        return datetime(d.year, d.month, d.day, hour, minute, tzinfo=UTC)

    if not user_ids:
        return

    c172 = next((a for a in aircraft_list if a.registration == "OO-PNH"), None)
    seminole = next((a for a in aircraft_list if a.registration == "OO-ABC"), None)
    robin = next((a for a in aircraft_list if a.registration == "OO-GRN"), None)

    # Add booking settings on C172 and Seminole
    if c172:
        db.session.add(
            AircraftBookingSettings(
                aircraft_id=c172.id,
                min_booking_hours=1.0,
                max_booking_hours=8.0,
                hourly_rate=145.00,
            )
        )
    if seminole:
        db.session.add(
            AircraftBookingSettings(
                aircraft_id=seminole.id,
                min_booking_hours=1.5,
                hourly_rate=210.00,
            )
        )

    pilot1 = user_ids[0]
    pilot2 = user_ids[1] if len(user_ids) > 1 else user_ids[0]

    # (aircraft, start_dt, end_dt, pilot_user_id, status, notes)
    entries = []
    if c172:
        entries += [
            # Past confirmed reservations (already flown)
            (
                _rdt(-15, 9, 0),
                _rdt(-15, 11, 30),
                pilot1,
                ReservationStatus.CONFIRMED,
                "Local VFR training",
            ),
            (
                _rdt(-10, 14, 0),
                _rdt(-10, 16, 0),
                pilot2,
                ReservationStatus.CONFIRMED,
                "Cross-country to EHRD",
            ),
            (
                _rdt(-6, 10, 0),
                _rdt(-6, 12, 0),
                pilot1,
                ReservationStatus.CONFIRMED,
                None,
            ),
            # Past confirmed with a matching flight (flight was seeded in seed_fleet for this date)
            (
                _rdt(-3, 9, 0),
                _rdt(-3, 11, 30),
                pilot1,
                ReservationStatus.CONFIRMED,
                "Local VFR to EHRD",
            ),
            # Expired pending — submitted but never approved before the slot passed
            (
                _rdt(-20, 8, 0),
                _rdt(-20, 10, 0),
                pilot2,
                ReservationStatus.PENDING,
                "Navigation exercise (expired)",
            ),
            (
                _rdt(-13, 13, 0),
                _rdt(-13, 15, 0),
                pilot1,
                ReservationStatus.PENDING,
                "Solo cross-country (expired)",
            ),
            # Upcoming confirmed
            (
                _rdt(+1, 9, 0),
                _rdt(+1, 11, 0),
                pilot1,
                ReservationStatus.CONFIRMED,
                "PPL renewal flight",
            ),
            (
                _rdt(+4, 13, 0),
                _rdt(+4, 15, 30),
                pilot2,
                ReservationStatus.CONFIRMED,
                None,
            ),
            # Upcoming pending (awaiting owner approval)
            (
                _rdt(+8, 10, 0),
                _rdt(+8, 14, 0),
                pilot2,
                ReservationStatus.PENDING,
                "Weekend cross-country",
            ),
            (
                _rdt(+12, 9, 0),
                _rdt(+12, 11, 0),
                pilot1,
                ReservationStatus.PENDING,
                None,
            ),
        ]
        entries = [(c172, s, e, p, st, n) for s, e, p, st, n in entries]
    if seminole and not (robin and robin.registration == "OO-ABC"):
        entries += [
            (
                seminole,
                _rdt(-3, 8, 0),
                _rdt(-3, 10, 30),
                pilot1,
                ReservationStatus.CONFIRMED,
                "Multi-engine currency",
            ),
            (
                seminole,
                _rdt(+3, 13, 0),
                _rdt(+3, 15, 0),
                pilot2,
                ReservationStatus.PENDING,
                "IR approach practice",
            ),
        ]
    if robin:
        entries += [
            (
                robin,
                _rdt(-2, 10, 0),
                _rdt(-2, 12, 0),
                pilot1,
                ReservationStatus.CONFIRMED,
                None,
            ),
            (
                robin,
                _rdt(+7, 9, 0),
                _rdt(+7, 11, 30),
                pilot2,
                ReservationStatus.PENDING,
                "Scenic flight",
            ),
        ]

    for ac, start, end, pid, status, notes in entries:
        duration = (end - start).total_seconds() / 3600
        settings = ac.booking_settings
        rate = (
            float(settings.hourly_rate) if settings and settings.hourly_rate else None
        )
        cost = round(rate * duration, 2) if rate is not None else None
        db.session.add(
            Reservation(
                aircraft_id=ac.id,
                pilot_user_id=pid,
                start_dt=start,
                end_dt=end,
                status=status,
                notes=notes,
                hourly_rate=rate,
                estimated_cost=cost,
            )
        )


def seed_rental_cycle(
    tenant_id: int,
    aircraft_list: list,
    owner_user_id: int,
    renter_user_id: int,
    expired_renter_user_id: int,
) -> None:
    """Phase 37: renter authorizations (one active, one expired), one
    completed rental cycle (reservation → dispatch → finalized charge →
    partial payment), one draft charge awaiting review, and a maintenance
    downtime window next week.

    OO-PNH already carries an open grounding snag plus upcoming confirmed
    reservations from seed_reservations(), which also covers the "future
    confirmed reservation on a grounded aircraft" seed requirement.
    """
    from models import (
        BillingAccountKind,
        DispatchRecord,
        LedgerEntryType,
        MaintenanceDowntime,
        RateBasis,
        RateType,
        RentalCharge,
        RentalChargeStatus,
        RenterAuthorization,
        User,
    )
    from services.billing import BillingService

    c172 = next((a for a in aircraft_list if a.registration == "OO-PNH"), None)
    seminole = next((a for a in aircraft_list if a.registration == "OO-ABC"), None)
    if not c172 or not seminole:
        return

    profile = TenantProfile.query.filter_by(tenant_id=tenant_id).first()
    if profile is None:
        profile = TenantProfile(tenant_id=tenant_id, setup_complete=True)
        db.session.add(profile)
    profile.operating_model = OperatingModel.SOLE_OPERATOR
    profile.allows_rental = True

    if c172.booking_settings:
        c172.booking_settings.rate_basis = RateBasis.ENGINE_TIME
        c172.booking_settings.rate_type = RateType.WET

    def _rdt(days: int, hour: int, minute: int = 0) -> datetime:
        d = date.today() + timedelta(days=days)
        return datetime(d.year, d.month, d.day, hour, minute, tzinfo=UTC)

    # ── Renter authorizations ────────────────────────────────────────────────
    db.session.add(
        RenterAuthorization(
            tenant_id=tenant_id,
            renter_user_id=renter_user_id,
            aircraft_id=None,  # whole fleet
            authorized_by_id=owner_user_id,
            granted_on=_rdt(-200, 0).date(),
            expires_on=_rdt(165, 0).date(),
            checkout_flight_on=_rdt(-195, 0).date(),
            licence_seen_on=_rdt(-200, 0).date(),
            medical_valid_until=_rdt(165, 0).date(),
            notes="Licence + medical verified; checkout flight completed with P. Laurent.",
        )
    )
    db.session.add(
        RenterAuthorization(
            tenant_id=tenant_id,
            renter_user_id=expired_renter_user_id,
            aircraft_id=seminole.id,
            authorized_by_id=owner_user_id,
            granted_on=_rdt(-400, 0).date(),
            expires_on=_rdt(-35, 0).date(),
            checkout_flight_on=_rdt(-395, 0).date(),
            notes="Expired — renewal checkout flight not yet scheduled.",
        )
    )

    owner = db.session.get(User, owner_user_id)

    # ── Completed cycle: reservation → dispatch → finalized charge → payment ──
    r1 = Reservation(
        aircraft_id=c172.id,
        pilot_user_id=renter_user_id,
        start_dt=_rdt(-9, 9, 0),
        end_dt=_rdt(-9, 12, 0),
        status=ReservationStatus.CONFIRMED,
        notes="Weekend rental — local area",
        hourly_rate=145.0,
        estimated_cost=435.0,
    )
    db.session.add(r1)
    db.session.flush()
    d1 = DispatchRecord(
        reservation_id=r1.id,
        out_at=r1.start_dt,
        out_by_id=renter_user_id,
        out_engine_counter=340.0,
        out_flight_counter=190.0,
        out_walkaround_ok=True,
        out_snags_acknowledged=True,
        in_at=r1.end_dt,
        in_by_id=renter_user_id,
        in_engine_counter=343.0,
        in_flight_counter=192.8,
    )
    db.session.add(d1)
    charge1 = RentalCharge(
        reservation_id=r1.id,
        renter_user_id=renter_user_id,
        status=RentalChargeStatus.FINAL,
        billable_hours=3.0,
        hourly_rate=145.0,
        rate_type=RateType.WET,
        fuel_credit=0,
        adjustment=0,
        total=435.0,
        finalized_at=r1.end_dt + timedelta(hours=2),
        finalized_by_id=owner_user_id,
    )
    db.session.add(charge1)
    db.session.flush()
    account = BillingService.get_or_create_account(
        tenant_id, renter_user_id, BillingAccountKind.RENTER
    )
    db.session.flush()
    BillingService.post(
        account,
        LedgerEntryType.CHARGE,
        435.0,
        f"Rental charge — reservation #{r1.id}",
        r1.end_dt.date(),
        source_type="rental_charge",
        source_id=charge1.id,
        created_by=owner,
    )
    BillingService.post(
        account,
        LedgerEntryType.PAYMENT,
        -300.0,
        "Payment received — bank transfer",
        r1.end_dt.date() + timedelta(days=2),
        source_type="payment",
        created_by=owner,
    )

    # ── Draft charge awaiting review ─────────────────────────────────────────
    r2 = Reservation(
        aircraft_id=c172.id,
        pilot_user_id=renter_user_id,
        start_dt=_rdt(-4, 9, 0),
        end_dt=_rdt(-4, 11, 0),
        status=ReservationStatus.CONFIRMED,
        notes="Currency flight",
        hourly_rate=145.0,
        estimated_cost=290.0,
    )
    db.session.add(r2)
    db.session.flush()
    d2 = DispatchRecord(
        reservation_id=r2.id,
        out_at=r2.start_dt,
        out_by_id=renter_user_id,
        out_engine_counter=343.0,
        out_flight_counter=192.8,
        out_walkaround_ok=True,
        out_snags_acknowledged=True,
        in_at=r2.end_dt,
        in_by_id=renter_user_id,
        in_engine_counter=345.1,
        in_flight_counter=194.7,
    )
    db.session.add(d2)
    db.session.add(
        RentalCharge(
            reservation_id=r2.id,
            renter_user_id=renter_user_id,
            status=RentalChargeStatus.DRAFT,
            billable_hours=2.1,
            hourly_rate=145.0,
            rate_type=RateType.WET,
            fuel_credit=0,
            adjustment=0,
            total=304.5,
        )
    )

    # ── Maintenance downtime next week ───────────────────────────────────────
    db.session.add(
        MaintenanceDowntime(
            aircraft_id=seminole.id,
            start_dt=_rdt(6, 8, 0),
            end_dt=_rdt(8, 18, 0),
            reason="Avionics shop — transponder replacement",
            created_by_id=owner_user_id,
        )
    )


def seed_sole_pilot_tenant(
    tenant_id: int, user_id: int, fleet_tenant_id: int | None = None
) -> None:
    """Create a TenantProfile and pilot logbook for a sole-pilot demo user.

    The tenant has operating_model=SOLE_PILOT (logbook only, no fleet UI).
    fleet_tenant_id: if provided, GPS-tracked logbook entries are linked to
    flights from that tenant's fleet rather than the user's own tenant.
    """
    db.session.add(
        TenantProfile(
            tenant_id=tenant_id,
            operating_model=OperatingModel.SOLE_PILOT,
            planned_aircraft_count=0,
            allows_rental=False,
            setup_complete=True,
        )
    )
    seed_pilot_profiles(user_id, fleet_tenant_id=fleet_tenant_id)


def seed_sole_operator_fleet(tenant_id: int) -> list:
    """Seed a single-aircraft (C172) fleet for the sole-operator demo.

    Runs the full seed_fleet helper to get rich demo data, then removes the
    multi-aircraft entries so the tenant owns exactly one airplane (OO-PNH).
    GPS-track flights are re-assigned to J. Vogel so seed_pilot_profiles()
    (called after this) links them to the pilot logbook.
    """
    aircraft = seed_fleet(tenant_id)
    c172 = aircraft[0]
    for extra in aircraft[1:]:
        db.session.delete(extra)
    db.session.flush()

    for fe in Flight.query.filter_by(aircraft_id=c172.id).filter(
        Flight.gps_track_id.isnot(None)
    ):
        fe.pic_name = "J. Vogel"
    db.session.flush()

    return [c172]


def seed_sole_operator_tenant(tenant_id: int, user_id: int) -> None:
    """Create a TenantProfile, pilot logbook, and fleet for a sole-operator demo user.

    The tenant has operating_model=SOLE_OPERATOR (owner manages their own aircraft).
    """
    db.session.add(
        TenantProfile(
            tenant_id=tenant_id,
            operating_model=OperatingModel.SOLE_OPERATOR,
            planned_aircraft_count=1,
            allows_rental=False,
            setup_complete=True,
        )
    )
    seed_sole_operator_fleet(tenant_id)
    seed_pilot_profiles(user_id)


def _seed_co_owner_billing_data(tenant_id: int, ac, user_ids: list) -> None:
    """Shared by seed_shared_ownership_tenant (own aircraft) and
    seed_shared_ownership_on_existing_aircraft (dev-seed reuses an existing
    one): 50/30/20 % shares with buy-ins on `ac` (already has
    co_owner_hourly_rate/co_owner_billing_start, and one of the 39g reserve
    fund rates, set), one fixed expense, flights by two of the three owners,
    one payment, and one valuation snapshot — enough to explore the billing
    dashboard (including the reserve/overhaul fund balance), statements, and
    snapshots without any manual setup. `user_ids` must contain exactly 3
    ids (Alice/Bob/Carol, mirroring the spec's motivating use-case)."""
    from decimal import Decimal

    from models import (
        AircraftOwner,
        BillingAccountKind,
        CoOwnerValuationSnapshot,
        ExpenseCategory,
        LedgerEntryType,
        LogbookEntryType,
    )
    from services.billing import BillingService
    from services.co_owner_billing import run_co_owner_billing_pass

    alice_id, bob_id, carol_id = user_ids

    db.session.add_all(
        [
            AircraftOwner(
                aircraft_id=ac.id,
                user_id=alice_id,
                share_pct=Decimal("50.00"),
                buy_in_amount=Decimal("15000.00"),
            ),
            AircraftOwner(
                aircraft_id=ac.id,
                user_id=bob_id,
                share_pct=Decimal("30.00"),
                buy_in_amount=Decimal("9000.00"),
            ),
            AircraftOwner(
                aircraft_id=ac.id,
                user_id=carol_id,
                share_pct=Decimal("20.00"),
                buy_in_amount=Decimal("6000.00"),
            ),
        ]
    )

    db.session.add(
        Expense(
            aircraft_id=ac.id,
            date=date.today() - timedelta(days=60),
            expense_type=ExpenseType.INSURANCE,
            expense_category=ExpenseCategory.FIXED,
            amount=Decimal("1200.00"),
            description="Annual insurance premium",
        )
    )

    db.session.add_all(
        [
            Flight(
                aircraft_id=ac.id,
                date=date.today() - timedelta(days=30),
                departure_icao="EBAW",
                arrival_icao="EBKT",
                pic_user_id=alice_id,
                flight_time=Decimal("1.5"),
                entry_type=LogbookEntryType.FLIGHT,
            ),
            Flight(
                aircraft_id=ac.id,
                date=date.today() - timedelta(days=15),
                departure_icao="EBKT",
                arrival_icao="EBAW",
                pic_user_id=bob_id,
                flight_time=Decimal("1.2"),
                entry_type=LogbookEntryType.FLIGHT,
            ),
        ]
    )
    db.session.flush()

    run_co_owner_billing_pass(ac)
    db.session.flush()

    alice_account = BillingService.get_or_create_account(
        tenant_id, alice_id, BillingAccountKind.CO_OWNER, aircraft_id=ac.id
    )
    BillingService.post(
        alice_account,
        LedgerEntryType.PAYMENT,
        Decimal("-500.00"),
        "Payment — bank transfer",
        date.today() - timedelta(days=10),
        source_type="payment",
    )
    db.session.flush()

    snapshot_date = date.today() - timedelta(days=90)
    for user_id, share_pct in (
        (alice_id, Decimal("50.00")),
        (bob_id, Decimal("30.00")),
        (carol_id, Decimal("20.00")),
    ):
        account = BillingService.get_or_create_account(
            tenant_id, user_id, BillingAccountKind.CO_OWNER, aircraft_id=ac.id
        )
        balance = BillingService.balance(account, as_of=snapshot_date)
        db.session.add(
            CoOwnerValuationSnapshot(
                aircraft_id=ac.id,
                user_id=user_id,
                valuation_date=snapshot_date,
                share_pct=share_pct,
                capital_balance=-balance,
                note="Quarterly valuation",
            )
        )


def seed_shared_ownership_tenant(tenant_id: int, user_ids: list) -> None:
    """Phase 39: create a TenantProfile and a single shared aircraft with 3
    co-owners for a shared-ownership demo sub-tenant.

    The tenant has operating_model=SHARED_OWNERSHIP. See
    _seed_co_owner_billing_data for the co-ownership content itself.
    """
    from decimal import Decimal

    db.session.add(
        TenantProfile(
            tenant_id=tenant_id,
            operating_model=OperatingModel.SHARED_OWNERSHIP,
            planned_aircraft_count=1,
            allows_rental=False,
            setup_complete=True,
        )
    )

    ac = Aircraft(
        tenant_id=tenant_id,
        registration="OO-SH1",
        make="Cessna",
        model="172S",
        co_owner_hourly_rate=Decimal("120.00"),
        co_owner_billing_start=date.today() - timedelta(days=180),
        reserve_contribution_monthly=Decimal("50.00"),
    )
    db.session.add(ac)
    db.session.flush()

    _seed_co_owner_billing_data(tenant_id, ac, user_ids)

    upload_folder = _seed_upload_path()

    tenant = db.session.get(Tenant, tenant_id)
    _seed_one_photo(ac, tenant.slug or "demo", 1, "oo-sh1-left-side.jpg", upload_folder)


def seed_shared_ownership_on_existing_aircraft(
    tenant_id: int, ac, user_ids: list
) -> None:
    """Phase 39h: add shared ownership to an *existing* aircraft, without
    touching the tenant's operating model — used by dev_seed.py, whose main
    tenant otherwise has no TenantProfile at all (and must not gain a
    SHARED_OWNERSHIP one, which would change every other seeded page's
    behaviour). This relies entirely on the legacy-escape-hatch half of
    _shared_ownership_enabled() (AircraftOwner rows existing for this one
    aircraft), so Phase 39's UI/routes light up for this aircraft alone —
    every other dev-seed aircraft and page is untouched.
    """
    from decimal import Decimal

    ac.co_owner_hourly_rate = Decimal("110.00")
    ac.co_owner_billing_start = date.today() - timedelta(days=180)
    ac.reserve_contribution_hourly = Decimal("15.00")
    _seed_co_owner_billing_data(tenant_id, ac, user_ids)


# ── Airfield passports (Phase 41) ────────────────────────────────────────────

# Home airfields and cruise speeds (kt) for seed_fleet's four aircraft.
_PASSPORT_AIRCRAFT_HOMES = {
    "OO-PNH": ("EBCI", 115),
    "OO-ABC": ("EBAW", 160),
    "OO-GRN": ("EBNM", 125),
    "OO-TCH": ("EBST", 100),
}
_PASSPORT_PILOT_HOME = "EBCI"
# Curated Belgian passport targets. Use catalogue identifiers, including
# those whose airfield has no assigned ICAO code.
_DEMO_BELGIAN_AIRFIELDS = [
    "EBAW",
    "EBBR",
    "EBCI",
    "EBKT",
    "EBLG",
    "EBOS",
    "EBST",
    "EBZR",
    "EBGB",
    "EBBT",
    "EBGG",
    "EBIS",
    "EBKH",
    "EBMO",
    "EBNM",
    "EBSG",
    "EBSH",
    "EBSP",
    "EBTX",
    "EBTY",
    "EBZH",
    "EBZW",
    "EBCF",
    "EBTN",
    "EBHN",
    "EBLE",
    "EBDT",
    "EBBZ",
]
# A fictional voucher booklet: small fields around Belgium, so the seeded
# logbook arrival at EBKT and the manual visits below fall inside it.
_PASSPORT_BOOKLET_CODES = [
    "EBAM",
    "EBAW",
    "EBDT",
    "EBKH",
    "EBKT",
    "EBLE",
    "EBNM",
    "EBSG",
    "EBSH",
    "EBSP",
    "EBST",
    "EBTN",
    "EBZR",
    "EBZW",
]
# Every target here has a seeded logbook arrival: a completed passport.
_PASSPORT_TRAINING_CODES = ["EBCI", "EBKT", "EBNM", "EBOS"]
# Manual visits (no matching logbook flight): (code, days ago, note).
# All within the last 60 days, so they also fall inside the booklet edition.
_PASSPORT_MANUAL_VISITS = [
    ("EBSP", 45, "Lunch stop on a friend's aircraft. Grass runway, lovely views."),
    ("EBSH", 20, None),
    ("EBSG", 12, "Intermediate stop on a flight logged by the other pilot."),
]


def passport_booklet_year(today: date) -> int:
    """The booklet edition's year: that of the date 60 days ago. Early in
    January this is last year's edition, which already holds visits, rather
    than a new one that would only start to fill up weeks later."""
    return (today - timedelta(days=60)).year


# Public participant lists. Corrected ICAO identifiers are matched against
# the bundled catalogue (Ried-Kirchheim, Neumünster and Welzow).
_LANDE_GUTSCHEINHEFT_EDITIONS = {
    2025: (
        "https://flightcenter-hannover.de/wp-content/uploads/2024/11/Landegutscheinheft-2025.pdf",
        """
        EDAE EDAP EDAX EDAY EDAZ EDBA EDBI EDBJ EDBK EDBN EDBS EDCV
        EDCY EDEW EDFC EDFN EDFO EDFU EDFY EDGP EDHN EDKD EDKO EDKV
        EDLA EDLC EDLM EDMB EDMC EDMH EDMI EDNC EDNM EDOA EDOD EDOE
        EDOT EDOV EDPA EDPM EDQE EDQF EDQM EDQS EDQT EDQZ EDRA EDRH
        EDRM EDRO EDRW EDTP EDVA EDVE EDVH EDVI EDVR EDVU EDVW EDWF
        EDWH EDWK EDWM EDWQ EDXB EDXC EDXE EDXF EDXN EDXQ EKRD EKRS
        EKVJ ETND ETSI LOAB LOAN LOGO LOKH LOLK
        """,
    ),
    2026: (
        "https://landegut.de/en/products/lande-gutscheinheft-2026",
        """
        EDAP EDAV EDAX EDAY EDAZ EDBA EDBI EDBJ EDBK EDBS EDCV EDCY
        EDFD EDFM EDFN EDFY EDGA EDGB EDGP EDHN EDKD EDKO EDKZ EDLA
        EDLC EDLM EDMB EDMC EDMH EDMI EDNC EDNM EDNR EDNT EDOA EDOD
        EDOE EDOT EDPM EDQE EDQF EDQK EDQS EDQZ EDRA EDRH EDRM EDRO
        EDRS EDRW EDTP EDVA EDVE EDVH EDVI EDVR EDVU EDVW EDWF EDWH
        EDWK EDWM EDXB EDXC EDXE EDXF EDXL EDXN EDXQ EHTX EKRD EKRS
        ETHN ETND LOAB LOAN LOGO LOKF LOKH LOLK
        """,
    ),
    2027: (
        "https://www.siebert.aero/detail/index/sArticle/8528880/sCategory/17650170/number/90457.0012",
        """
        EDAE EDAP EDAV EDAX EDAY EDAZ EDBA EDBI EDBJ EDBK EDBN EDBS
        EDCV EDCY EDEB EDFD EDFM EDFN EDFY EDGB EDGP EDHN EDKD EDKO
        EDKZ EDLA EDLC EDMB EDMC EDMH EDMI EDNC EDNM EDNR EDOA EDOD
        EDOE EDOT EDPM EDQE EDQF EDQK EDQM EDRA EDRH EDRM EDRO EDRS
        EDRW EDTP EDVA EDVE EDVH EDVI EDVR EDVU EDVW EDWF EDWH EDWK
        EDWM EDWP EDXC EDXE EDXF EDXN EDXQ EHHO EHTX EKOD EKRD EKRS
        ETHN ETND LOAB LOAN LOGO LOKF LOKH LOLK
        """,
    ),
}


# Dates are intentionally fixed so the flights stay in their booklet editions.
_LANDE_GUTSCHEINHEFT_FLIGHTS = (
    (date(2025, 4, 12), "EBNM", "EDKV", "1.0"),
    (date(2025, 4, 12), "EDKV", "EDRA", "0.4"),
    (date(2025, 5, 17), "EBNM", "EDLM", "1.3"),
    (date(2025, 7, 19), "EBNM", "EDGP", "1.6"),
    (date(2025, 8, 23), "EBNM", "EDRO", "1.7"),
    (date(2025, 9, 13), "EBNM", "EDRA", "1.1"),
    (date(2026, 3, 14), "EBNM", "EDRW", "1.1"),
    (date(2026, 3, 14), "EDRW", "EDFY", "0.5"),
    (date(2026, 5, 9), "EBNM", "EDLC", "0.9"),
    (date(2026, 5, 9), "EDLC", "EDLM", "0.5"),
    (date(2026, 6, 20), "EBNM", "EHTX", "1.6"),
    (date(2026, 7, 11), "EBNM", "EDRO", "1.7"),
    (date(2026, 8, 15), "EBNM", "EDRW", "1.1"),
    (date(2026, 9, 12), "EBNM", "EDGP", "1.6"),
)


def seed_passports(
    tenant_id: int, user_id: int, aircraft: list, *, demo: bool = False
) -> None:
    """Airfield passports for the main seeded pilot, plus home airfields and
    cruise speeds for "Where next?".

    Stamps aren't stored: they're calculated live from the logbook that
    seed_pilot_profiles created, so call this after it. Three fictional passports with
    contrasting states: a lifetime one, partly visited, with a closed and a
    coordinate-less custom field; a dated booklet edition for the year of the
    date 60 days ago (so in early January it is last year's, never an empty
    new one); and a fully visited one. The real voucher booklet series uses
    fixed edition dates and fixed 2025 and 2026 flights.
    """
    from passports import catalogue as cat  # pyright: ignore[reportMissingImports]
    from passports import evidence  # pyright: ignore[reportMissingImports]
    from passports.management import (  # pyright: ignore[reportMissingImports]
        create_personal,
    )
    from werkzeug.datastructures import FileStorage

    by_ident = {row.ident: row for row in cat.load_catalogue()}
    fields: dict[str, Any] = {}

    def field(code: str) -> Any:
        if code not in fields:
            fields[code] = cat.materialise(tenant_id, by_ident[code])
        return fields[code]

    # Home airfields and cruise speeds.
    for ac in aircraft:
        home = _PASSPORT_AIRCRAFT_HOMES.get(ac.registration)
        if home:
            ac.home_airfield_id = field(home[0]).id
            ac.cruise_speed_knots = home[1]
    profile = PilotProfile.query.filter_by(user_id=user_id).first()
    if profile is not None:
        profile.home_airfield_id = field(_PASSPORT_PILOT_HOME).id

    def passport(metadata: dict, targets: list) -> tuple:
        p = create_personal(tenant_id, user_id, metadata)
        ordered = sorted(targets, key=lambda f: cat.effective_airfield(f)["name"])
        for order, target in enumerate(ordered):
            db.session.add(
                PassportAirfield(
                    tenant_id=tenant_id,
                    passport_id=p.id,
                    airfield_id=target.id,
                    display_order=order,
                )
            )
        db.session.flush()
        participant = PassportParticipant.query.filter_by(
            passport_id=p.id, user_id=user_id
        ).one()
        return p, participant

    def target_id(p: Any, code: str) -> int:
        return int(
            PassportAirfield.query.filter_by(
                passport_id=p.id, airfield_id=field(code).id
            )
            .one()
            .id
        )

    def visits(p: Any, participant: Any) -> None:
        for code, days_ago, note in _PASSPORT_MANUAL_VISITS:
            evidence.add_visit(
                p,
                participant,
                target_id(p, code),
                {
                    "visit_date": (date.today() - timedelta(days=days_ago)).isoformat(),
                    "note": note or "",
                },
            )

    # 1. Lifetime passport: Belgian airports and airfields (not heliports),
    # plus two custom fields — a closed one and one without coordinates.
    if demo:
        belgian = [field(code) for code in _DEMO_BELGIAN_AIRFIELDS]
    else:
        belgian = [
            field(row.ident)
            for row in by_ident.values()
            if row.country == "BE"
            and row.airfield_type
            in {"small_airport", "medium_airport", "large_airport"}
            and not row.is_closed
        ]
        closed = cat.create_custom(
            tenant_id, "Former grass strip (closed)", latitude=50.62, longitude=4.98
        )
        cat.correct_airfield(closed, {"is_closed": True})
        no_coordinates = cat.create_custom(
            tenant_id, "Farm strip (location to confirm)"
        )
        belgian.extend([closed, no_coordinates])
    lifetime, participant = passport(
        {
            "title": "Belgian airfields",
            "description": "A selection of Belgian airfields."
            if demo
            else "Every airport and airfield in Belgium.",
        },
        belgian,
    )
    visits(lifetime, participant)
    # The first EBCI arrival was a touch-and-go: set aside, so the stamp
    # comes from the next full-stop landing there.
    first_ebci = (
        Flight.query.filter(
            db.or_(
                Flight.pic_user_id == user_id, Flight.second_crew_user_id == user_id
            ),
            Flight.arrival_icao == "EBCI",
        )
        .order_by(Flight.date, Flight.id)
        .first()
    )
    if first_ebci is not None:
        db.session.add(
            PassportArrivalExclusion(
                participant_id=participant.id, flight_id=first_ebci.id
            )
        )
    photo_src = os.path.join(_SEED_DOCS_DIR, "oo-grn-taxiing.jpg")
    if os.path.exists(photo_src):
        with open(photo_src, "rb") as stream:
            filename = evidence.save_photo(
                FileStorage(stream=stream, filename="oo-grn-taxiing.jpg"),
                upload_folder=_seed_upload_path(),
            )
        evidence.replace_photo(
            lifetime, participant, target_id(lifetime, "EBSP"), filename
        )

    if demo:
        seed_lande_gutscheinheft(tenant_id, user_id)
        return

    # 2. Dated booklet edition, for the year of the date 60 days ago.
    year = passport_booklet_year(date.today())
    booklet, participant = passport(
        {
            "title": f"Landing voucher booklet {year}",
            "description": "A fictional voucher booklet edition.",
            "edition_label": str(year),
            "start_date": date(year, 1, 1),
            "end_date": date(year, 12, 31),
        },
        [field(code) for code in _PASSPORT_BOOKLET_CODES],
    )
    visits(booklet, participant)

    # 3. Fully visited: every target has a seeded logbook arrival.
    passport(
        {
            "title": "Training airfields",
            "description": "Where I learned to fly and built my first hours.",
        },
        [field(code) for code in _PASSPORT_TRAINING_CODES],
    )
    seed_lande_gutscheinheft(tenant_id, user_id)


def seed_lande_gutscheinheft(tenant_id: int, user_id: int) -> None:
    """Add the published editions and sample flights to a seeded account."""
    from decimal import Decimal

    from passports import catalogue as cat
    from passports import editions
    from passports.management import create_personal

    title = "Lande-Gutscheinheft"
    series = PassportSeries.query.filter_by(
        tenant_id=tenant_id, owner_user_id=user_id, title=title
    ).one_or_none()
    existing_editions = set()
    if series is not None:
        existing_editions = {
            edition.edition_label
            for edition in Passport.query.filter_by(series_id=series.id)
        }
    by_ident = {row.ident: row for row in cat.load_catalogue()}
    fields = {}
    for year, (source_url, codes) in _LANDE_GUTSCHEINHEFT_EDITIONS.items():
        if str(year) in existing_editions:
            continue
        edition = create_personal(
            tenant_id,
            user_id,
            {
                "title": f"{title} {year}",
                "edition_label": str(year),
                "start_date": date(year, 1, 1),
                "end_date": date(year, 12, 31),
                "source_url": source_url,
                "default_voucher_quantity": 3,
            },
        )
        series = editions.link(
            edition,
            user_id,
            series_id=series.id if series is not None else None,
            title=title,
        )
        for order, code in enumerate(codes.split()):
            if code not in fields:
                fields[code] = cat.materialise(tenant_id, by_ident[code])
            db.session.add(
                PassportAirfield(
                    tenant_id=tenant_id,
                    passport_id=edition.id,
                    airfield_id=fields[code].id,
                    display_order=order,
                )
            )

    existing_flights = {
        (flight.date, flight.departure_icao, flight.arrival_icao)
        for flight in Flight.query.filter_by(
            pic_user_id=user_id, other_aircraft_registration="D-EZZZ"
        )
    }
    for flown_on, departure, arrival, hours in _LANDE_GUTSCHEINHEFT_FLIGHTS:
        if (flown_on, departure, arrival) in existing_flights:
            continue
        duration = Decimal(hours)
        db.session.add(
            Flight(
                pic_user_id=user_id,
                date=flown_on,
                departure_icao=departure,
                arrival_icao=arrival,
                other_aircraft_registration="D-EZZZ",
                other_aircraft_type="Cessna 172",
                other_aircraft_type_icao="C172",
                flight_time=duration,
                function_pic=duration,
                single_pilot_se=duration,
                landing_count=1,
                landings_day=1,
            )
        )
    db.session.flush()


# Manual visits by the Personal-account friend of the seeded group, in the
# current edition: (code, days ago, note).
_PASSPORT_FRIEND_VISITS = [
    ("EBSP", 30, None),
    ("EBZW", 18, "Flew along with a friend — my first visit here."),
    ("EBKH", 9, None),
]


def seed_group_passport(
    tenant_id: int,
    owner_id: int,
    pilot_id: int | None,
    friend_email: str,
    password_hash: str,
) -> None:
    """A group passport with a mixed membership (Phase 41g).

    Two yearly editions of one group series: the owner and an optional
    second pilot earn stamps live from their seeded logbooks, and a
    Personal-account friend (no tenant role, no fleet access) records manual
    visits and shares a comment. No invitation is created, so no
    invitation link can appear in documentation or screenshots.
    Call after seed_pilot_profiles and seed_passports.
    """
    from models import PassportAirfieldComment
    from passports import catalogue as cat  # pyright: ignore[reportMissingImports]
    from passports import editions, evidence, groups  # pyright: ignore[reportMissingImports]
    from passports.management import (  # pyright: ignore[reportMissingImports]
        create_personal,
    )

    by_ident = {row.ident: row for row in cat.load_catalogue()}

    def field(code: str) -> Any:
        return cat.materialise(tenant_id, by_ident[code])

    friend_id = _seed_passport_friend(tenant_id, friend_email, password_hash)

    def consent(name: str) -> dict[str, str]:
        return {
            "series_title": "Flying friends",
            "display_name": name,
            "share_visits": "yes",
            "share_history": "yes",
        }

    this_year = passport_booklet_year(date.today())
    series = None
    editions_made = []
    for year in (this_year - 1, this_year):
        edition = create_personal(
            tenant_id,
            owner_id,
            {
                "title": f"Flying friends {year}",
                "description": "A fictional group booklet shared by friends.",
                "edition_label": str(year),
                "start_date": date(year, 1, 1),
                "end_date": date(year, 12, 31),
            },
        )
        for order, code in enumerate(_PASSPORT_BOOKLET_CODES):
            db.session.add(
                PassportAirfield(
                    tenant_id=tenant_id,
                    passport_id=edition.id,
                    airfield_id=field(code).id,
                    display_order=order,
                )
            )
        db.session.flush()
        if series is not None:
            editions.link(edition, owner_id, series_id=series.id)
        series = groups.enable(edition, owner_id, consent("Demo Owner"))
        editions_made.append(edition)

    current = editions_made[-1]
    members = [(friend_id, "Demo Passport Friend")]
    if pilot_id is not None:
        members.insert(0, (pilot_id, "Demo Pilot"))
    for user_id, name in members:
        db.session.add(
            PassportParticipant(
                passport_id=current.id,
                user_id=user_id,
                accepted_at=datetime.now(UTC),
                display_name=name,
            )
        )
        db.session.flush()
        groups.consent(current, user_id, consent(name))
    friend_participant = PassportParticipant.query.filter_by(
        passport_id=current.id, user_id=friend_id
    ).one()
    targets = {
        row.airfield_id: row.id
        for row in PassportAirfield.query.filter_by(passport_id=current.id)
    }
    for code, days_ago, note in _PASSPORT_FRIEND_VISITS:
        evidence.add_visit(
            current,
            friend_participant,
            targets[field(code).id],
            {
                "visit_date": max(
                    date(this_year, 1, 1), date.today() - timedelta(days=days_ago)
                ).isoformat(),
                "note": note or "",
            },
        )
    db.session.add(
        PassportAirfieldComment(
            tenant_id=tenant_id,
            series_id=series.id,
            airfield_id=field("EBZW").id,
            author_user_id=friend_id,
            author_display_name="Demo Passport Friend",
            category="nearby",
            body="The clubhouse terrace serves good pancakes on weekends.",
            created_at=datetime.now(UTC) - timedelta(days=17),
        )
    )
    db.session.flush()


def _seed_passport_friend(tenant_id: int, email: str, password_hash: str) -> int:
    from models import TenantUser, User

    friend = User(
        email=email,
        password_hash=password_hash,
        is_active=True,
        name="Demo Passport Friend",
    )
    db.session.add(friend)
    db.session.flush()
    db.session.add(
        TenantUser(
            user_id=friend.id, tenant_id=tenant_id, role=None, access_scope="personal"
        )
    )
    return int(friend.id)


def seed_demo_lande_group(
    tenant_id: int, owner_id: int, friend_email: str, password_hash: str
) -> None:
    """Share the demo voucher editions and give the friend distinct fixed visits."""
    from models import PassportAirfieldIdentity
    from passports import evidence, groups

    friend_id = _seed_passport_friend(tenant_id, friend_email, password_hash)
    series = PassportSeries.query.filter_by(
        tenant_id=tenant_id, owner_user_id=owner_id, title="Lande-Gutscheinheft"
    ).one()
    visits = {
        "2025": (date(2025, 6, 14), ("EDLM", "EDLA", "EDMB")),
        "2026": (date(2026, 6, 13), ("EDLM", "EDLA", "EDAX", "EDMB")),
    }
    sharing = {"share_visits": "yes", "share_history": "yes"}
    friend_name = "Demo Passport Friend"
    for edition in Passport.query.filter_by(series_id=series.id).order_by(
        Passport.start_date
    ):
        groups.enable(edition, owner_id, {**sharing, "display_name": "Demo Owner"})
        participant = PassportParticipant(
            passport_id=edition.id,
            user_id=friend_id,
            accepted_at=datetime.now(UTC),
            display_name=friend_name,
        )
        db.session.add(participant)
        db.session.flush()
        groups.consent(edition, friend_id, {**sharing, "display_name": friend_name})
        if edition.edition_label in visits:
            day, codes = visits[edition.edition_label]
            targets = (
                db.session.query(PassportAirfield.id)
                .join(PassportAirfieldIdentity)
                .filter(
                    PassportAirfield.passport_id == edition.id,
                    PassportAirfieldIdentity.ident.in_(codes),
                )
            )
            if day <= date.today():
                for (target_id,) in targets:
                    evidence.add_visit(
                        edition, participant, target_id, {"visit_date": day.isoformat()}
                    )


# Places in Belgium worth a flight, for the shared "Our places" collection
# (Phase 42g): (title, latitude, longitude, address, tags). Coordinates are
# public landmarks. The unlocated idea is seeded separately.
_OUR_PLACES = [
    (
        "Pairi Daiza",
        "50.5856",
        "3.8865",
        "Domaine de Cambron, Brugelette",
        ["Attraction", "Family"],
    ),
    (
        "Caves of Han",
        "50.1255",
        "5.1868",
        "Rue J. Lamotte 2, Han-sur-Lesse",
        ["Nature"],
    ),
    (
        "Bouillon Castle",
        "49.7936",
        "5.0647",
        "Esplanade Godefroy 1, Bouillon",
        ["Museum", "Viewpoint"],
    ),
    ("Bruges Markt", "51.2089", "3.2247", "Markt, Brugge", ["Town", "Restaurant"]),
]


def seed_places(
    tenant_id: int, owner_id: int, pilot_id: int | None, friend_email: str
) -> None:
    """A shared "Our places" collection (Phase 42g): the owner, the second
    pilot and the Personal-account friend all edit it; a few located places
    with tags and airfield links, a tag no place uses yet, an unlocated idea
    for Dinant, and a visit each by the owner and the friend. Call after
    creating the friend's account."""
    from datetime import date

    from models import PlaceTag, PlaceVisit, User
    from passports import catalogue as cat  # pyright: ignore[reportMissingImports]
    from places.airfields import add_link  # pyright: ignore[reportMissingImports]
    from places.collections import (  # pyright: ignore[reportMissingImports]
        create_collection,
        set_member,
    )
    from places.management import save_place  # pyright: ignore[reportMissingImports]

    friend = User.query.filter_by(email=friend_email).one()
    collection = create_collection(tenant_id, owner_id, "Our places")
    for member in (pilot_id, friend.id):
        if member is not None:
            set_member(tenant_id, owner_id, collection.id, member, can_edit=True)
    places = [
        save_place(
            tenant_id,
            owner_id,
            collection.id,
            {"title": title, "latitude": lat, "longitude": lon, "address": address},
            tags=tags,
        )
        for title, lat, lon, address, tags in _OUR_PLACES
    ]
    # A tag no place uses yet: collection settings shows it as "Unused",
    # deletable without confirmation.
    db.session.add(PlaceTag(collection_id=collection.id, name="Beach"))
    # Airfields to fly to each place from (42d), with how to get there;
    # Bouillon Castle has a pin but stays unlinked.
    by_ident = {row.ident: row for row in cat.load_catalogue()}
    for place, code, note in (
        (places[0], "EBCI", "Taxi, 25 minutes"),
        (places[1], "EBSH", "Taxi or bus"),
        (places[3], "EBOS", "Train from Ostend"),
    ):
        if code in by_ident:
            field = cat.materialise(tenant_id, by_ident[code])
            db.session.flush()
            add_link(tenant_id, owner_id, place.id, field.id, note=note)
    save_place(
        tenant_id,
        friend.id,
        collection.id,
        {"title": "Dinant"},
    )
    today = date.today()
    db.session.add_all(
        [
            PlaceVisit(
                place_id=places[0].id,
                user_id=owner_id,
                visit_date=today.replace(day=1),
                note="Flew in to the nearest field, then a taxi.",
            ),
            PlaceVisit(
                place_id=places[3].id,
                user_id=friend.id,
                visit_date=today.replace(day=1),
            ),
        ]
    )
    db.session.flush()
