import json
import logging
import math
import os
import uuid as _uuid_mod
from collections.abc import Callable
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from typing import Any, cast

from flask import (  # pyright: ignore[reportMissingImports]
    Blueprint,
    abort,
    current_app,
    flash,
    redirect,
    render_template,
    request,
    session,
    url_for,
)
from flask.typing import ResponseReturnValue  # pyright: ignore[reportMissingImports]
from flask_babel import gettext as _  # pyright: ignore[reportMissingImports]
from flask_babel import ngettext
from flights.crew_removal import (  # pyright: ignore[reportMissingImports]
    delete_flight_row,
    detach_from_aircraft,
    flash_kept_in_pilot_logbooks,
    remove_from_aircraft_log,
)
from models import (
    FUEL_DENSITY,
    GAL_TO_L,
    Aircraft,
    AircraftFuelTank,
    AircraftGpsImportBatch,
    AircraftOwner,
    AircraftPhoto,
    AirworthinessDocumentStatus,
    AppSetting,
    Component,
    ComponentType,
    DocType,
    Document,
    Expense,
    ExpenseType,
    Flight,
    GpsTrack,
    MaintenanceTrigger,
    OperatingModel,
    Reservation,
    ReservationStatus,
    Role,
    Snag,
    Tenant,
    TenantProfile,
    TenantUser,
    User,
    WeightBalanceConfig,
    WeightBalanceEntry,
    WeightBalanceStation,
    db,
    fits_column,
)  # pyright: ignore[reportMissingImports]
from services.gps_archive import (  # pyright: ignore[reportMissingImports]
    GpsArchiveFull,
    archive_gps_file,
    archive_relpath,
    pilot_archive_parts,
    sources_for_window,
)
from services.gps_link import (  # pyright: ignore[reportMissingImports]
    NEARBY_TAXI_WINDOW,
    adds_to_track,
    block_match,
    continuation_candidates,
    ground_run_target,
    link_track,
    mark_new_review_track,
    nearby_flights,
    review_part_index,
)
from services.gps_removal import (  # pyright: ignore[reportMissingImports]
    TRASH_DAYS,
    remove_batch_parts,
    remove_whole_track,
)
from services.track_overview import (  # pyright: ignore[reportMissingImports]
    in_flight_order,
    overview_geojson,
)
from services.upload_layout import (  # pyright: ignore[reportMissingImports]
    GPS_ARCHIVE_DIRNAME,
    GPS_IMPORT_TMP_DIRNAME,
)
from sqlalchemy.orm import selectinload  # pyright: ignore[reportMissingImports]
from utils import (
    accessible_aircraft,
    activity,
    attachment_disposition,
    compute_aircraft_statuses,
    current_membership,
    current_user_role,
    get_aircraft_type_engine_info,
    login_required,
    months_back,
    require_role,
    user_can_access_aircraft,
)  # pyright: ignore[reportMissingImports]
from werkzeug.utils import secure_filename  # pyright: ignore[reportMissingImports]

from aircraft.co_owner_form_parsing import (  # pyright: ignore[reportMissingImports]
    parse_owners_form,
    parse_reserve_fields,
)
from aircraft.gps_import import (  # pyright: ignore[reportMissingImports]
    InvalidReviewCut,
    apply_review_cuts,
    detect_segments,
    is_gps_upload_name,
    logged_flight_windows,
    merge_and_sort,
    merge_segments_logged_as_one,
    parse_gps_file,
    segment_times,
)

aircraft_bp = Blueprint("aircraft", __name__, url_prefix="/aircraft")
log = logging.getLogger(__name__)

_OWNER_ROLES = (Role.ADMIN, Role.OWNER)
_PILOT_ROLES = (Role.ADMIN, Role.OWNER, Role.PILOT)


def _tenant_id() -> int:
    """Return the tenant ID for the currently logged-in user."""
    tu = current_membership()
    if not tu:
        abort(403)
    return int(tu.tenant_id)


def _get_aircraft_or_404(aircraft_id: int) -> Aircraft:
    """Fetch an aircraft that belongs to the current tenant and is accessible to the user."""
    ac = db.session.get(Aircraft, aircraft_id)
    if (
        not ac
        or ac.tenant_id != _tenant_id()
        or not user_can_access_aircraft(aircraft_id)
    ):
        abort(404)
    return ac


def _get_tenant_aircraft_or_404(aircraft_id: int) -> Aircraft:
    """Like _get_aircraft_or_404 but without the operational
    user_can_access_aircraft gate — for self-service co-owner routes
    (my_share/my_share_statement_csv) where the AircraftOwner row checked
    right after this call is the real authorization boundary. A co-owner may
    have no operational role on the aircraft at all (e.g. a silent investor
    with no UserAircraftAccess grant) and must still be able to view their
    own share."""
    ac = db.session.get(Aircraft, aircraft_id)
    if not ac or ac.tenant_id != _tenant_id():
        abort(404)
    return ac


def _shared_ownership_enabled(tenant_id: int, aircraft_id: int) -> bool:
    """True when the tenant runs the shared_ownership operating model, OR
    when this aircraft already has AircraftOwner rows (legacy data after a
    model switch — the pages must stay reachable so an admin can view
    accounts and clear the owner set; without rows they 404, keeping zero
    trace on instances that never used the feature)."""
    profile = TenantProfile.query.filter_by(tenant_id=tenant_id).first()
    if profile and profile.operating_model == OperatingModel.SHARED_OWNERSHIP:
        return True
    return bool(
        db.session.query(
            AircraftOwner.query.filter_by(aircraft_id=aircraft_id).exists()
        ).scalar()
    )


def _registration_taken(
    registration: str, tenant_id: int, exclude_aircraft_id: int | None = None
) -> bool:
    """True if another aircraft in this tenant already has this registration —
    compared the same way AircraftRefConverter (utils.py) sanitizes for its
    URL slot ('/' and ' ' -> '-', case-insensitive), so two registrations
    that only differ that way don't end up silently sharing a URL."""
    needle = registration.replace("/", "-").replace(" ", "-").upper()
    query = Aircraft.query.filter(
        Aircraft.tenant_id == tenant_id,
        db.func.upper(
            db.func.replace(db.func.replace(Aircraft.registration, "/", "-"), " ", "-")
        )
        == needle,
    )
    if exclude_aircraft_id is not None:
        query = query.filter(Aircraft.id != exclude_aircraft_id)
    return query.first() is not None


def _get_component_or_404(aircraft: Aircraft, component_id: int) -> Component:
    comp = db.session.get(Component, component_id)
    if not comp or comp.aircraft_id != aircraft.id:
        abort(404)
    return comp


# ── Aircraft list ─────────────────────────────────────────────────────────────


@aircraft_bp.route("/")
@login_required
def list_aircraft() -> ResponseReturnValue:
    from models import TenantProfile

    if not request.args.get("list"):
        tp = TenantProfile.query.filter_by(tenant_id=_tenant_id()).first()
        if tp and tp.planned_aircraft_count == 1:
            aircraft_list = accessible_aircraft(_tenant_id()).all()
            if len(aircraft_list) == 1:
                return redirect(
                    url_for("aircraft.detail", aircraft_id=aircraft_list[0].id)
                )

    show_archived = request.args.get("archived") == "1"
    all_accessible = accessible_aircraft(
        _tenant_id(), include_archived=True, preload_status=True
    ).all()
    archived_count = sum(1 for ac in all_accessible if ac.is_archived)
    aircraft = (
        all_accessible
        if show_archived
        else [ac for ac in all_accessible if not ac.is_archived]
    )
    aircraft_ids = [ac.id for ac in aircraft]
    hobbs_by_id = Aircraft.engine_hours_by_id(aircraft_ids)
    landings_by_id = Aircraft.landings_by_id(aircraft_ids)
    flight_hours_by_id = Aircraft.flight_hours_by_id(aircraft_ids)
    triggers = (
        (
            MaintenanceTrigger.query.filter(
                MaintenanceTrigger.aircraft_id.in_(aircraft_ids)
            ).all()
        )
        if aircraft_ids
        else []
    )
    aircraft_status = compute_aircraft_statuses(
        aircraft, triggers, hobbs_by_id, landings_by_id, flight_hours_by_id
    )
    wb_configured_ids = {ac.id for ac in aircraft if ac.wb_config is not None}
    cover_photos = (
        {
            p.aircraft_id: p
            for p in AircraftPhoto.query.filter(
                AircraftPhoto.aircraft_id.in_(aircraft_ids),
                AircraftPhoto.sort_order == 1,
            ).all()
        }
        if aircraft_ids
        else {}
    )
    return render_template(
        "aircraft/list.html",
        aircraft=aircraft,
        aircraft_status=aircraft_status,
        wb_configured_ids=wb_configured_ids,
        cover_photos=cover_photos,
        show_archived=show_archived,
        archived_count=archived_count,
    )


# ── Add aircraft ──────────────────────────────────────────────────────────────


@aircraft_bp.route("/new", methods=["GET", "POST"])
@login_required
@require_role(*_OWNER_ROLES)
def new_aircraft() -> ResponseReturnValue:
    if request.method == "POST":
        return _save_aircraft(None)
    return render_template("aircraft/aircraft_form.html", aircraft=None)


# ── Aircraft detail ───────────────────────────────────────────────────────────


@aircraft_bp.route("/<aircraft_ref:aircraft_id>")
@login_required
def detail(aircraft_id: int) -> ResponseReturnValue:
    from models import Flight, MaintenanceTrigger

    ac = _get_aircraft_or_404(aircraft_id)
    components_by_type: dict[Any, list[Any]] = {}
    for comp in sorted(ac.components, key=lambda c: (c.type, c.position or "")):
        components_by_type.setdefault(comp.type, []).append(comp)
    recent_flights = (
        Flight.query.filter_by(aircraft_id=ac.id)
        .order_by(
            Flight.date.desc(),
            Flight.departure_time.desc().nullslast(),
            Flight.id.desc(),
        )
        .limit(3)
        .all()
    )
    current_hobbs = ac.total_engine_hours
    current_landings = ac.total_landings
    current_flight_hours = ac.total_flight_hours
    triggers = MaintenanceTrigger.query.filter_by(aircraft_id=ac.id).all()
    maintenance_summary = [
        (
            t,
            t.status(
                current_engine_hours=current_hobbs,
                current_landings=current_landings,
                current_flight_hours=current_flight_hours,
            ),
        )
        for t in triggers
    ]
    recent_expenses = (
        Expense.query.filter_by(aircraft_id=ac.id)
        .order_by(Expense.date.desc(), Expense.id.desc())
        .limit(3)
        .all()
    )
    # The latest refuels of any kind — on a flight or standalone — with
    # their cost, as on the fuel log page (refuels/fuel_log.py).
    from datetime import date as _date

    from refuels.fuel_log import (  # pyright: ignore[reportMissingImports]
        build_fuel_log,
        current_fuel_on_board,
    )

    recent_refuels = build_fuel_log(ac.id, None, _date.today())[:3]
    fuel_on_board = current_fuel_on_board(ac)
    from documents.routes import (  # pyright: ignore[reportMissingImports]
        visible_documents,
    )

    role_docs = visible_documents(
        Document.query.filter_by(aircraft_id=ac.id), current_user_role()
    )
    recent_documents = (
        role_docs.filter_by(is_sensitive=False)
        .order_by(Document.uploaded_at.desc())
        .limit(3)
        .all()
    )
    document_count = role_docs.count()
    from datetime import date as _cert_date

    from documents.routes import (  # pyright: ignore[reportMissingImports]
        active_document_for,
        effective_coverage_until,
    )

    active_insurance_cert = active_document_for(ac.id, DocType.INSURANCE_CERT)
    active_arc_cert = active_document_for(ac.id, DocType.ARC)
    # Chain-aware "actually covered until" -- accounts for a renewal already
    # on file (e.g. next quarter's cert uploaded a month ahead), unlike the
    # raw insurance_expiry/arc_expiry cache fields, which only reflect the
    # currently-active document's own expiry. Falls back to the cache field
    # itself when there's no backing Document (e.g. dev/demo seed data) --
    # see the matching fallback in services.notification_service.
    insurance_covered_until = (
        effective_coverage_until(ac.id, DocType.INSURANCE_CERT) or ac.insurance_expiry
    )
    arc_covered_until = effective_coverage_until(ac.id, DocType.ARC) or ac.arc_expiry
    # Status badges use the chain-aware date too, so a renewal already on
    # file also stops the compliance section itself claiming "expiring
    # soon" -- not just the (separate) notification email.
    insurance_display_status = Aircraft._expiry_status(insurance_covered_until)
    arc_display_status = Aircraft._expiry_status(arc_covered_until)
    upcoming_insurance_cert = (
        Document.query.filter(
            Document.aircraft_id == ac.id,
            Document.doc_type == DocType.INSURANCE_CERT,
            Document.component_id.is_(None),
            Document.valid_from > _cert_date.today(),
        )
        .order_by(Document.valid_from.asc())
        .first()
    )
    upcoming_arc_cert = (
        Document.query.filter(
            Document.aircraft_id == ac.id,
            Document.doc_type == DocType.ARC,
            Document.component_id.is_(None),
            Document.valid_from > _cert_date.today(),
        )
        .order_by(Document.valid_from.asc())
        .first()
    )
    open_snags = (
        Snag.query.filter_by(aircraft_id=ac.id, resolved_at=None)
        .order_by(Snag.is_grounding.desc(), Snag.reported_at.desc())
        .all()
    )
    wb_cfg = ac.wb_config
    last_wb_entry = None
    if wb_cfg:
        last_wb_entry = (
            WeightBalanceEntry.query.filter_by(config_id=wb_cfg.id)
            .order_by(WeightBalanceEntry.date.desc(), WeightBalanceEntry.id.desc())
            .first()
        )
    from datetime import datetime

    now = datetime.now(UTC)
    upcoming_reservations = (
        Reservation.query.filter(
            Reservation.aircraft_id == ac.id,
            Reservation.status.in_(
                [ReservationStatus.CONFIRMED, ReservationStatus.PENDING]
            ),
            Reservation.end_dt >= now,
        )
        .order_by(Reservation.start_dt)
        .limit(5)
        .all()
    )
    suggest_components = session.pop(f"suggest_components_{ac.id}", None)
    photos = (
        AircraftPhoto.query.filter_by(aircraft_id=ac.id)
        .order_by(AircraftPhoto.sort_order)
        .all()
    )
    aw_statuses = AirworthinessDocumentStatus.query.filter_by(aircraft_id=ac.id).all()
    aw_counts: dict[str, int] = {}
    for _st in aw_statuses:
        aw_counts[_st.status] = aw_counts.get(_st.status, 0) + 1
    aw_counts["total"] = len(aw_statuses)
    _gps_entries = (
        Flight.query.filter_by(aircraft_id=ac.id)
        .filter(Flight.gps_track_id.isnot(None))
        .options(selectinload(Flight.gps_track))  # type: ignore[arg-type]
        .order_by(Flight.date.asc())
        .all()
    )
    track_rows = [
        {
            "date": str(e.date),
            "dep": e.departure_icao or "",
            "arr": e.arrival_icao or "",
            "time_str": f"{e.flight_time} h" if e.flight_time is not None else "",
            "view_url": url_for(
                "aircraft.flight_detail",
                aircraft_id=aircraft_id,
                flight_id=e.id,
            ),
            "geojson": overview_geojson(e.gps_track),
        }
        for e in in_flight_order(_gps_entries)
    ]
    _tile = db.session.get(AppSetting, "openaip_api_key")
    openaip_key = _tile.value if _tile and _tile.value else None
    from services.component_limits import (
        aircraft_limit_infos,  # pyright: ignore[reportMissingImports]
    )

    component_limit_by_id = {
        info["component"].id: info for info in aircraft_limit_infos(ac)
    }
    from datetime import date as _today_date

    shared_ownership_enabled = _shared_ownership_enabled(ac.tenant_id, ac.id)
    is_current_user_co_owner = any(
        o.user_id == session["user_id"] for o in list(ac.owners)
    )
    counter_gaps: list[Any] = []
    if current_user_role() in (Role.ADMIN, Role.OWNER):
        from services.data_checks import (  # pyright: ignore[reportMissingImports]
            open_counter_gaps,
        )

        counter_gaps = open_counter_gaps(ac.id)

    return render_template(
        "aircraft/detail.html",
        aircraft=ac,
        components_by_type=components_by_type,
        component_limit_by_id=component_limit_by_id,
        today_date=_today_date.today(),
        component_types=ComponentType,
        recent_flights=recent_flights,
        suggest_components=suggest_components,
        maintenance_summary=maintenance_summary,
        recent_expenses=recent_expenses,
        expense_type_labels=ExpenseType.LABELS,
        recent_refuels=recent_refuels,
        fuel_on_board=fuel_on_board,
        recent_documents=recent_documents,
        document_count=document_count,
        active_insurance_cert=active_insurance_cert,
        active_arc_cert=active_arc_cert,
        upcoming_insurance_cert=upcoming_insurance_cert,
        upcoming_arc_cert=upcoming_arc_cert,
        insurance_covered_until=insurance_covered_until,
        arc_covered_until=arc_covered_until,
        insurance_display_status=insurance_display_status,
        arc_display_status=arc_display_status,
        open_snags=open_snags,
        wb_config=wb_cfg,
        last_wb_entry=last_wb_entry,
        upcoming_reservations=upcoming_reservations,
        ReservationStatus=ReservationStatus,
        photos=photos,
        aw_counts=aw_counts,
        track_rows=track_rows,
        openaip_key=openaip_key,
        shared_ownership_enabled=shared_ownership_enabled,
        owners=ac.owners if shared_ownership_enabled else [],
        is_current_user_co_owner=is_current_user_co_owner,
        counter_gaps=counter_gaps,
    )


# ── Edit aircraft ─────────────────────────────────────────────────────────────


@aircraft_bp.route("/<aircraft_ref:aircraft_id>/edit", methods=["GET", "POST"])
@login_required
@require_role(*_OWNER_ROLES)
def edit_aircraft(aircraft_id: int) -> ResponseReturnValue:
    ac = _get_aircraft_or_404(aircraft_id)
    if request.method == "POST":
        return _save_aircraft(ac)
    from passports.discovery import home_value

    return render_template(
        "aircraft/aircraft_form.html",
        aircraft=ac,
        home_airfield_value=home_value(ac, _tenant_id()),
    )


def _save_aircraft(ac: Aircraft | None) -> ResponseReturnValue:
    is_new = ac is None
    icao_type = request.form.get("aircraft_type_icao", "").strip().upper()
    registration = request.form.get("registration", "").strip().upper()
    make = request.form.get("make", "").strip()
    model = request.form.get("model", "").strip()
    year_raw = request.form.get("year", "").strip()
    has_flight_counter = bool(request.form.get("has_flight_counter"))
    flight_counter_offset_raw = request.form.get("flight_counter_offset", "0.3").strip()
    fuel_flow_raw = request.form.get("fuel_flow", "").strip()
    fuel_type = request.form.get("fuel_type", "avgas").strip()
    if fuel_type not in ("avgas", "ul91", "mogas", "jet_a1"):
        fuel_type = "avgas"
    refuel_timing = request.form.get("refuel_timing")
    if refuel_timing not in ("before", "after"):
        refuel_timing = None
    reserve_hourly_rate_raw = request.form.get("reserve_hourly_rate", "").strip()
    oil_warning_lph_raw = request.form.get("oil_warning_lph", "").strip()
    showcase_blurb = request.form.get("showcase_blurb", "").strip() or None
    from passports.discovery import home_value, positive, resolve_home, store_home
    from passports.management import BuilderError

    errors = []
    home = None
    cruise = ac.cruise_speed_knots if ac else None
    try:
        if "home_airfield" in request.form:
            home = resolve_home(_tenant_id(), request.form["home_airfield"])
        if "cruise_speed_knots" in request.form:
            cruise = positive(request.form["cruise_speed_knots"], _("cruise speed"))
    except BuilderError as exc:
        errors.append(str(exc))
    if not registration:
        errors.append(_("Registration is required."))
    elif _registration_taken(
        registration, _tenant_id(), exclude_aircraft_id=ac.id if ac else None
    ):
        errors.append(
            _(
                "%(reg)s is already used by another aircraft in this hangar "
                "(registrations that only differ by spaces or slashes still "
                "count as the same, since they'd otherwise share a URL).",
                reg=registration,
            )
        )
    if not make:
        errors.append(_("Manufacturer is required."))
    if not model:
        errors.append(_("Model is required."))
    year = None
    if year_raw:
        try:
            year = int(year_raw)
            if not (1900 <= year <= 2100):
                raise ValueError
        except ValueError:
            errors.append(_("Year must be a valid 4-digit year."))

    flight_counter_offset = 0.3
    if flight_counter_offset_raw:
        try:
            flight_counter_offset = float(flight_counter_offset_raw)
            if flight_counter_offset < 0:
                raise ValueError
        except ValueError:
            errors.append(_("Flight counter offset must be a non-negative number."))

    fuel_flow = None
    if fuel_flow_raw:
        try:
            fuel_flow = float(fuel_flow_raw)
            if fuel_flow < 0:
                raise ValueError
        except ValueError:
            errors.append(_("Fuel consumption must be a non-negative number."))

    reserve_hourly_rate = None
    if reserve_hourly_rate_raw:
        try:
            reserve_hourly_rate = float(reserve_hourly_rate_raw)
            if reserve_hourly_rate < 0:
                raise ValueError
        except ValueError:
            errors.append(_("Overhaul reserve accrual must be a non-negative number."))

    oil_warning_lph = None
    if oil_warning_lph_raw:
        try:
            oil_warning_lph = float(oil_warning_lph_raw)
            if oil_warning_lph < 0:
                raise ValueError
        except ValueError:
            errors.append(
                _("Oil consumption warning threshold must be a non-negative number.")
            )

    # Fuel tanks (see AircraftFuelTank docstring). Same "replace all rows"
    # pattern as the W&B stations form: blank-name rows are silently
    # dropped, a non-positive/invalid capacity is an error.
    tank_names = request.form.getlist("tank_name[]")
    tank_capacities_raw = request.form.getlist("tank_capacity[]")
    tanks_data: list[tuple[str, float]] = []
    for i, tname in enumerate(tank_names):
        tname = tname.strip()
        if not tname:
            continue
        try:
            tcap = float(tank_capacities_raw[i])
            if tcap <= 0:
                raise ValueError
        except (ValueError, IndexError):
            errors.append(_("Fuel tank capacity must be a positive number."))
            continue
        tanks_data.append((tname, tcap))

    meter_offsets: dict[str, Decimal | None] = {}
    for field in ("engine_meter_offset", "flight_meter_offset"):
        if field not in request.form:
            continue  # older clients and forms leave the saved adjustment alone
        raw_offset = request.form[field].strip()
        try:
            offset = Decimal(raw_offset) if raw_offset else None
        except InvalidOperation:
            errors.append(
                _("Meter offsets must be numbers within the supported range.")
            )
            continue
        if not fits_column(Aircraft.__table__.c[field], offset):
            errors.append(
                _("Meter offsets must be numbers within the supported range.")
            )
        else:
            meter_offsets[field] = offset

    if errors:
        for msg in errors:
            flash(msg, "danger")
        return render_template(
            "aircraft/aircraft_form.html",
            aircraft=ac,
            home_airfield_value=home_value(ac, _tenant_id()),
        )

    if ac is None:
        ac = Aircraft(tenant_id=_tenant_id())
        db.session.add(ac)

    ac.cruise_speed_knots = cruise
    ac.registration = registration
    ac.make = make
    ac.model = model
    ac.year = year
    ac.has_flight_counter = has_flight_counter
    ac.flight_counter_offset = flight_counter_offset
    for field, offset in meter_offsets.items():
        setattr(ac, field, offset)
    ac.fuel_flow = fuel_flow
    ac.fuel_type = fuel_type
    ac.refuel_timing = refuel_timing
    ac.reserve_hourly_rate = reserve_hourly_rate
    ac.oil_warning_lph = oil_warning_lph
    ac.showcase_blurb = showcase_blurb
    if "home_airfield" in request.form:
        ac.home_airfield_id = store_home(home, _tenant_id())
    db.session.commit()

    # Replace fuel tanks (same "delete all, recreate" strategy as W&B stations)
    for t in list(ac.fuel_tanks):
        db.session.delete(t)
    for i, (tname, tcap) in enumerate(tanks_data):
        db.session.add(
            AircraftFuelTank(
                aircraft_id=ac.id, name=tname, capacity_liters=tcap, sort_order=i
            )
        )
    db.session.commit()

    if is_new:
        activity("aircraft.created", registration=ac.registration, aircraft_id=ac.id)
    else:
        activity("aircraft.updated", registration=ac.registration, aircraft_id=ac.id)

    if is_new and icao_type:
        engine_info = get_aircraft_type_engine_info(icao_type)
        if engine_info:
            ec, et = engine_info
            if et == "Piston" and not ac.components:
                session[f"suggest_components_{ac.id}"] = {"engine_count": ec}

    flash(_("%(reg)s saved.", reg=ac.registration), "success")
    return redirect(url_for("aircraft.detail", aircraft_id=ac.id))


# ── Shared ownership (Phase 39a) ──────────────────────────────────────────────


@aircraft_bp.route("/<aircraft_ref:aircraft_id>/owners", methods=["GET", "POST"])
@login_required
@require_role(*_OWNER_ROLES)
def manage_owners(aircraft_id: int) -> ResponseReturnValue:
    ac = _get_aircraft_or_404(aircraft_id)
    if not _shared_ownership_enabled(ac.tenant_id, ac.id):
        abort(404)

    # Only full members of this organisation can co-own its aircraft; never a
    # Personal-account friend or a user of another organisation.
    tenant_users = (
        User.query.join(TenantUser, TenantUser.user_id == User.id)
        .filter(
            TenantUser.tenant_id == ac.tenant_id,
            TenantUser.access_scope == "full",
            User.is_active.is_(True),
        )
        .order_by(User.name)
        .all()
    )

    if request.method == "POST":
        from datetime import date as _date

        rows, billing_start, hourly_rate, errors = parse_owners_form(request.form)
        reserve_hourly, reserve_monthly, reserve_errors = parse_reserve_fields(
            request.form
        )
        errors = errors + reserve_errors
        eligible = {user.id for user in tenant_users}
        if any(row["user_id"] not in eligible for row in rows):
            errors.append(_("Invalid owner selection."))

        if errors:
            for msg in errors:
                flash(msg, "danger")
            return render_template(
                "aircraft/manage_owners.html",
                aircraft=ac,
                tenant_users=tenant_users,
            )

        submitted_user_ids = {r["user_id"] for r in rows}
        existing_by_user = {o.user_id: o for o in list(ac.owners)}
        is_first_save = not existing_by_user

        for uid, existing in existing_by_user.items():
            if uid not in submitted_user_ids:
                db.session.delete(existing)

        for row in rows:
            existing = existing_by_user.get(row["user_id"])
            if existing is not None:
                existing.share_pct = row["share_pct"]
                existing.buy_in_amount = row["buy_in_amount"]
            else:
                db.session.add(
                    AircraftOwner(
                        aircraft_id=ac.id,
                        user_id=row["user_id"],
                        share_pct=row["share_pct"],
                        buy_in_amount=row["buy_in_amount"],
                    )
                )

        ac.co_owner_hourly_rate = hourly_rate
        ac.reserve_contribution_hourly = reserve_hourly
        ac.reserve_contribution_monthly = reserve_monthly
        if billing_start is not None:
            ac.co_owner_billing_start = billing_start
        elif is_first_save and rows and ac.co_owner_billing_start is None:
            ac.co_owner_billing_start = _date.today()
        db.session.commit()

        flash(_("Ownership updated."), "success")
        return redirect(url_for("aircraft.detail", aircraft_id=ac.id))

    return render_template(
        "aircraft/manage_owners.html",
        aircraft=ac,
        tenant_users=tenant_users,
    )


def _co_owner_billing_period(period_months_raw: str | None) -> tuple[Any, Any]:
    from datetime import date as _date
    from datetime import timedelta as _timedelta

    try:
        period_months = months_back(period_months_raw or "12") or 12  # 0: default
    except ValueError:
        period_months = 12
    end = _date.today()
    start = end - _timedelta(days=period_months * 30)
    return start, end


@aircraft_bp.route("/<aircraft_ref:aircraft_id>/owners/billing")
@login_required
@require_role(*_OWNER_ROLES)
def owners_billing(aircraft_id: int) -> ResponseReturnValue:
    from itertools import groupby

    from models import (
        BillingAccountKind,
        CoOwnerValuationSnapshot,
        LedgerEntryType,
        LogbookEntryType,
        TenantProfile,
    )
    from services.billing import BillingService
    from services.co_owner_billing import (
        overdue_since,
        reserve_fund_balance,
        run_co_owner_billing_pass,
    )

    ac = _get_aircraft_or_404(aircraft_id)
    if not _shared_ownership_enabled(ac.tenant_id, ac.id):
        abort(404)

    run_co_owner_billing_pass(ac)
    db.session.commit()

    profile = TenantProfile.query.filter_by(tenant_id=ac.tenant_id).first()
    overdue_days = profile.co_owner_overdue_days if profile else 30

    start, end = _co_owner_billing_period(request.args.get("period"))

    from datetime import date as _date

    from models import LedgerEntry

    today = _date.today()
    owners = list(ac.owners)
    rows = []
    for owner in owners:
        account = BillingService.get_or_create_account(
            ac.tenant_id, owner.user_id, BillingAccountKind.CO_OWNER, aircraft_id=ac.id
        )
        statement = BillingService.statement(account, start, end)
        already_reversed_ids = {
            row[0]
            for row in db.session.query(LedgerEntry.reverses_id)
            .filter(
                LedgerEntry.account_id == account.id,
                LedgerEntry.reverses_id.isnot(None),
            )
            .all()
        }

        hours = Decimal(0)
        fixed_liability = Decimal(0)
        operating_liability = Decimal(0)
        reserve_liability = Decimal(0)
        payments = Decimal(0)
        for line in statement.lines:
            entry = line.entry
            if entry.source_type == "flight_usage":
                operating_liability += Decimal(entry.amount)
                flight = db.session.get(Flight, entry.source_id)
                if flight is not None and flight.flight_time is not None:
                    hours += Decimal(flight.flight_time)
            elif entry.source_type == "expense_share":
                fixed_liability += Decimal(entry.amount)
            elif entry.source_type == "reserve_contribution":
                reserve_liability += Decimal(entry.amount)
            elif entry.entry_type == LedgerEntryType.PAYMENT:
                payments += -Decimal(entry.amount)

        lines = []
        for line in reversed(statement.lines):
            entry = line.entry
            can_reverse = (
                entry.entry_type == LedgerEntryType.PAYMENT
                and entry.reverses_id is None
                and entry.id not in already_reversed_ids
            )
            lines.append({"line": line, "can_reverse": can_reverse})

        since = overdue_since(account)
        rows.append(
            {
                "owner": owner,
                "hours": hours,
                "fixed_liability": fixed_liability,
                "operating_liability": operating_liability,
                "reserve_liability": reserve_liability,
                "payments": payments,
                "capital_balance": -BillingService.balance(account),
                "overdue_since": since,
                "overdue_flagged": since is not None
                and (today - since).days > overdue_days,
                "lines": lines,
            }
        )

    owner_user_ids = {o.user_id for o in owners}
    unattributed_flights: list[Any] = []
    if ac.co_owner_billing_start is not None:
        unattributed_flights = [
            f
            for f in Flight.query.filter(
                Flight.aircraft_id == ac.id,
                Flight.entry_type == LogbookEntryType.FLIGHT,
                Flight.date >= ac.co_owner_billing_start,
                Flight.flight_time.isnot(None),
                Flight.flight_time > 0,
            ).all()
            if f.pic_user_id not in owner_user_ids
        ]
    unattributed_hours = sum(
        (Decimal(f.flight_time) for f in unattributed_flights), Decimal(0)
    )

    snapshots = (
        CoOwnerValuationSnapshot.query.filter_by(aircraft_id=ac.id)
        .order_by(
            CoOwnerValuationSnapshot.valuation_date.desc(),
            CoOwnerValuationSnapshot.id.desc(),
        )
        .all()
    )
    snapshot_groups = [
        (valuation_date, list(items))
        for valuation_date, items in groupby(snapshots, key=lambda s: s.valuation_date)
    ]

    return render_template(
        "aircraft/owners_billing.html",
        aircraft=ac,
        rows=rows,
        period=request.args.get("period") or "12",
        snapshot_groups=snapshot_groups,
        unattributed_flights=unattributed_flights,
        unattributed_hours=unattributed_hours,
        today=today.isoformat(),
        reserve_fund_balance=reserve_fund_balance(ac),
    )


def _get_current_owner_or_404(aircraft: Aircraft, user_id: int) -> AircraftOwner:
    owner = AircraftOwner.query.filter_by(
        aircraft_id=aircraft.id, user_id=user_id
    ).first()
    if owner is None:
        abort(404)
    return cast(AircraftOwner, owner)


@aircraft_bp.route(
    "/<aircraft_ref:aircraft_id>/owners/<int:user_id>/payment", methods=["POST"]
)
@login_required
@require_role(*_OWNER_ROLES)
def owner_record_payment(aircraft_id: int, user_id: int) -> ResponseReturnValue:
    from datetime import date as _date_cls

    from models import BillingAccountKind, LedgerEntryType
    from services.billing import BillingService

    ac = _get_aircraft_or_404(aircraft_id)
    if not _shared_ownership_enabled(ac.tenant_id, ac.id):
        abort(404)
    _get_current_owner_or_404(ac, user_id)

    amount_raw = request.form.get("amount", "").strip()
    date_raw = request.form.get("date", "").strip()
    note = request.form.get("note", "").strip() or None

    errors = []
    try:
        amount = float(amount_raw)
        if amount <= 0:
            errors.append(_("Payment amount must be positive."))
    except ValueError:
        amount = 0.0
        errors.append(_("Invalid payment amount."))
    try:
        payment_date = (
            _date_cls.fromisoformat(date_raw) if date_raw else _date_cls.today()
        )
    except ValueError:
        payment_date = _date_cls.today()
        errors.append(_("Invalid payment date."))

    if errors:
        for msg in errors:
            flash(msg, "danger")
        return redirect(url_for("aircraft.owners_billing", aircraft_id=ac.id))

    account = BillingService.get_or_create_account(
        ac.tenant_id, user_id, BillingAccountKind.CO_OWNER, aircraft_id=ac.id
    )
    recorder = db.session.get(User, session["user_id"])
    description = str(_("Payment — %(note)s", note=note)) if note else str(_("Payment"))
    BillingService.post(
        account,
        LedgerEntryType.PAYMENT,
        -amount,
        description,
        payment_date,
        source_type="payment",
        created_by=recorder,
    )
    db.session.commit()
    flash(_("Payment recorded."), "success")
    return redirect(url_for("aircraft.owners_billing", aircraft_id=ac.id))


@aircraft_bp.route(
    "/<aircraft_ref:aircraft_id>/owners/<int:user_id>/entries/<int:entry_id>/reverse",
    methods=["POST"],
)
@login_required
@require_role(*_OWNER_ROLES)
def owner_reverse_entry(
    aircraft_id: int, user_id: int, entry_id: int
) -> ResponseReturnValue:
    from models import BillingAccountKind, LedgerEntry
    from services.billing import BillingService

    ac = _get_aircraft_or_404(aircraft_id)
    if not _shared_ownership_enabled(ac.tenant_id, ac.id):
        abort(404)
    _get_current_owner_or_404(ac, user_id)

    account = BillingService.get_or_create_account(
        ac.tenant_id, user_id, BillingAccountKind.CO_OWNER, aircraft_id=ac.id
    )
    entry = db.session.get(LedgerEntry, entry_id)
    if entry is None or entry.account_id != account.id:
        abort(404)

    recorder = db.session.get(User, session["user_id"])
    try:
        BillingService.reverse(entry, recorder, str(_("Payment reversed")))
        db.session.commit()
        flash(_("Entry reversed."), "success")
    except ValueError as exc:
        flash(str(exc), "danger")
    return redirect(url_for("aircraft.owners_billing", aircraft_id=ac.id))


@aircraft_bp.route("/<aircraft_ref:aircraft_id>/owners/valuation", methods=["POST"])
@login_required
@require_role(*_OWNER_ROLES)
def record_valuation_snapshot(aircraft_id: int) -> ResponseReturnValue:
    from datetime import date as _date_cls

    from models import BillingAccountKind, CoOwnerValuationSnapshot
    from services.billing import BillingService
    from services.co_owner_billing import run_co_owner_billing_pass

    ac = _get_aircraft_or_404(aircraft_id)
    if not _shared_ownership_enabled(ac.tenant_id, ac.id):
        abort(404)

    date_raw = request.form.get("date", "").strip()
    note = request.form.get("note", "").strip() or None
    try:
        valuation_date = (
            _date_cls.fromisoformat(date_raw) if date_raw else _date_cls.today()
        )
    except ValueError:
        valuation_date = _date_cls.today()

    run_co_owner_billing_pass(ac)
    db.session.commit()

    recorder = db.session.get(User, session["user_id"])
    for owner in list(ac.owners):
        account = BillingService.get_or_create_account(
            ac.tenant_id, owner.user_id, BillingAccountKind.CO_OWNER, aircraft_id=ac.id
        )
        balance = BillingService.balance(account, as_of=valuation_date)
        db.session.add(
            CoOwnerValuationSnapshot(
                aircraft_id=ac.id,
                user_id=owner.user_id,
                valuation_date=valuation_date,
                share_pct=owner.share_pct,
                capital_balance=-balance,
                note=note,
                created_by_id=recorder.id if recorder else None,
            )
        )
    db.session.commit()
    flash(_("Valuation snapshot recorded."), "success")
    return redirect(url_for("aircraft.owners_billing", aircraft_id=ac.id))


@aircraft_bp.route("/<aircraft_ref:aircraft_id>/owners/<int:user_id>/account")
@login_required
@require_role(*_OWNER_ROLES)
def owner_account(aircraft_id: int, user_id: int) -> ResponseReturnValue:
    from models import BillingAccountKind
    from services.billing import BillingService

    ac = _get_aircraft_or_404(aircraft_id)
    if not _shared_ownership_enabled(ac.tenant_id, ac.id):
        abort(404)
    owner = _get_current_owner_or_404(ac, user_id)

    account = BillingService.get_or_create_account(
        ac.tenant_id, user_id, BillingAccountKind.CO_OWNER, aircraft_id=ac.id
    )
    db.session.commit()
    start, end = _co_owner_billing_period(request.args.get("period"))
    statement = BillingService.statement(account, start, end)

    return render_template(
        "aircraft/owner_account.html",
        aircraft=ac,
        owner=owner,
        account=account,
        statement=statement,
        balance=BillingService.balance(account),
        is_owner_view=True,
        csv_url=url_for(
            "aircraft.owner_statement_csv", aircraft_id=ac.id, user_id=user_id
        ),
    )


@aircraft_bp.route(
    "/<aircraft_ref:aircraft_id>/owners/<int:user_id>/account/statement.csv"
)
@login_required
@require_role(*_OWNER_ROLES)
def owner_statement_csv(aircraft_id: int, user_id: int) -> ResponseReturnValue:
    from flask import Response
    from models import BillingAccountKind
    from services.billing import BillingService

    ac = _get_aircraft_or_404(aircraft_id)
    if not _shared_ownership_enabled(ac.tenant_id, ac.id):
        abort(404)
    _get_current_owner_or_404(ac, user_id)

    account = BillingService.get_or_create_account(
        ac.tenant_id, user_id, BillingAccountKind.CO_OWNER, aircraft_id=ac.id
    )
    db.session.commit()
    start, end = _co_owner_billing_period(request.args.get("period"))
    statement = BillingService.statement(account, start, end)
    exporter = db.session.get(User, session["user_id"])
    csv_text = BillingService.statement_csv(statement, exported_by=exporter)
    filename = (
        f"co_owner_statement_{ac.registration}_{user_id}_"
        f"{start.isoformat()}_{end.isoformat()}.csv"
    )
    return Response(
        csv_text,
        mimetype="text/csv",
        headers={"Content-Disposition": attachment_disposition(filename)},
    )


@aircraft_bp.route("/<aircraft_ref:aircraft_id>/my-share")
@login_required
def my_share(aircraft_id: int) -> ResponseReturnValue:
    from models import BillingAccountKind
    from services.billing import BillingService

    ac = _get_tenant_aircraft_or_404(aircraft_id)
    uid = session["user_id"]
    owner = AircraftOwner.query.filter_by(aircraft_id=ac.id, user_id=uid).first()
    if owner is None:
        abort(404)

    account = BillingService.get_or_create_account(
        ac.tenant_id, uid, BillingAccountKind.CO_OWNER, aircraft_id=ac.id
    )
    db.session.commit()
    start, end = _co_owner_billing_period(request.args.get("period"))
    statement = BillingService.statement(account, start, end)

    return render_template(
        "aircraft/owner_account.html",
        aircraft=ac,
        owner=owner,
        account=account,
        statement=statement,
        balance=BillingService.balance(account),
        is_owner_view=False,
        csv_url=url_for("aircraft.my_share_statement_csv", aircraft_id=ac.id),
    )


@aircraft_bp.route("/<aircraft_ref:aircraft_id>/my-share/statement.csv")
@login_required
def my_share_statement_csv(aircraft_id: int) -> ResponseReturnValue:
    from flask import Response
    from models import BillingAccountKind
    from services.billing import BillingService

    ac = _get_tenant_aircraft_or_404(aircraft_id)
    uid = session["user_id"]
    owner = AircraftOwner.query.filter_by(aircraft_id=ac.id, user_id=uid).first()
    if owner is None:
        abort(404)

    account = BillingService.get_or_create_account(
        ac.tenant_id, uid, BillingAccountKind.CO_OWNER, aircraft_id=ac.id
    )
    db.session.commit()
    start, end = _co_owner_billing_period(request.args.get("period"))
    statement = BillingService.statement(account, start, end)
    exporter = db.session.get(User, uid)
    csv_text = BillingService.statement_csv(statement, exported_by=exporter)
    filename = f"my_share_statement_{ac.registration}_{start.isoformat()}_{end.isoformat()}.csv"
    return Response(
        csv_text,
        mimetype="text/csv",
        headers={"Content-Disposition": attachment_disposition(filename)},
    )


# ── Delete aircraft ───────────────────────────────────────────────────────────


@aircraft_bp.route("/<aircraft_ref:aircraft_id>/archive", methods=["POST"])
@login_required
@require_role(*_OWNER_ROLES)
def archive_aircraft(aircraft_id: int) -> ResponseReturnValue:
    from datetime import datetime

    ac = _get_aircraft_or_404(aircraft_id)
    if not ac.is_archived:
        ac.archived_at = datetime.now(UTC)
        db.session.commit()
        activity("aircraft.archived", registration=ac.registration, aircraft_id=ac.id)
    flash(
        _(
            "%(reg)s has been archived — its history stays available, but it no "
            "longer appears in the active fleet.",
            reg=ac.registration,
        ),
        "success",
    )
    return redirect(url_for("aircraft.detail", aircraft_id=ac.id))


@aircraft_bp.route("/<aircraft_ref:aircraft_id>/unarchive", methods=["POST"])
@login_required
@require_role(*_OWNER_ROLES)
def unarchive_aircraft(aircraft_id: int) -> ResponseReturnValue:
    ac = _get_aircraft_or_404(aircraft_id)
    if ac.is_archived:
        ac.archived_at = None
        db.session.commit()
        activity("aircraft.unarchived", registration=ac.registration, aircraft_id=ac.id)
    flash(_("%(reg)s is back in the active fleet.", reg=ac.registration), "success")
    return redirect(url_for("aircraft.detail", aircraft_id=ac.id))


@aircraft_bp.route("/<aircraft_ref:aircraft_id>/delete", methods=["POST"])
@login_required
@require_role(*_OWNER_ROLES)
def delete_aircraft(aircraft_id: int) -> ResponseReturnValue:
    ac = _get_aircraft_or_404(aircraft_id)
    reg = ac.registration
    activity("aircraft.deleted", registration=reg, aircraft_id=aircraft_id)
    # Pilot hours outlive the aircraft: every flight linked to a pilot account
    # (the owner's own included) is detached and kept as an "other aircraft"
    # flight; only flights nobody has in their logbook are deleted with it.
    kept = 0
    for fe in Flight.query.filter_by(aircraft_id=ac.id).all():
        if fe.pic_user_id is not None or fe.second_crew_user_id is not None:
            detach_from_aircraft(fe)
            kept += 1
        else:
            # Its GPS track's files go to the trash with it.
            delete_flight_row(fe, session.get("user_id"))
    db.session.flush()
    # The detached rows must not be swept up by Aircraft.flights'
    # delete-orphan cascade if that collection was already loaded.
    db.session.expire(ac, ["flights"])
    db.session.delete(ac)
    db.session.commit()
    flash(_("%(reg)s and all its components have been deleted.", reg=reg), "success")
    flash_kept_in_pilot_logbooks(kept)
    return redirect(url_for("aircraft.list_aircraft"))


# ── Quick-add components from ICAO type suggestion ────────────────────────────


@aircraft_bp.route("/<aircraft_ref:aircraft_id>/quick-add-components", methods=["POST"])
@login_required
@require_role(*_OWNER_ROLES)
def quick_add_components(aircraft_id: int) -> ResponseReturnValue:
    ac = _get_aircraft_or_404(aircraft_id)
    try:
        engine_count = max(1, min(int(request.form.get("engine_count", "1")), 4))
    except ValueError:
        engine_count = 1
    for i in range(engine_count):
        position = str(i + 1) if engine_count > 1 else None
        db.session.add(
            Component(
                aircraft_id=ac.id,
                type=ComponentType.ENGINE,
                position=position,
                make="",
                model="",
            )
        )
        db.session.add(
            Component(
                aircraft_id=ac.id,
                type=ComponentType.PROPELLER,
                position=position,
                make="",
                model="",
            )
        )
    db.session.commit()
    activity(
        "component.quick_added",
        aircraft_id=aircraft_id,
        engine_count=engine_count,
    )
    flash(
        ngettext(
            "Engine and propeller added — fill in the details when ready.",
            "%(n)s engines and propellers added — fill in the details when ready.",
            engine_count,
            n=engine_count,
        ),
        "success",
    )
    return redirect(url_for("aircraft.detail", aircraft_id=ac.id))


# ── Add component ─────────────────────────────────────────────────────────────


@aircraft_bp.route(
    "/<aircraft_ref:aircraft_id>/components/new", methods=["GET", "POST"]
)
@login_required
@require_role(*_OWNER_ROLES)
def new_component(aircraft_id: int) -> ResponseReturnValue:
    ac = _get_aircraft_or_404(aircraft_id)
    if request.method == "POST":
        return _save_component(ac, None)
    return render_template(
        "aircraft/component_form.html",
        aircraft=ac,
        component=None,
        component_types=ComponentType,
    )


# ── Edit component ────────────────────────────────────────────────────────────


@aircraft_bp.route(
    "/<aircraft_ref:aircraft_id>/components/<int:component_id>/edit",
    methods=["GET", "POST"],
)
@login_required
@require_role(*_OWNER_ROLES)
def edit_component(aircraft_id: int, component_id: int) -> ResponseReturnValue:
    ac = _get_aircraft_or_404(aircraft_id)
    comp = _get_component_or_404(ac, component_id)
    if request.method == "POST":
        return _save_component(ac, comp)
    return render_template(
        "aircraft/component_form.html",
        aircraft=ac,
        component=comp,
        component_types=ComponentType,
    )


def _save_component(ac: Aircraft, comp: Component | None) -> ResponseReturnValue:
    from datetime import date as _date

    type_ = request.form.get("type", "").strip()
    position = request.form.get("position", "").strip() or None
    make = request.form.get("make", "").strip()
    model = request.form.get("model", "").strip()
    serial = request.form.get("serial_number", "").strip() or None
    time_raw = request.form.get("time_at_install", "").strip()
    installed_raw = request.form.get("installed_at", "").strip()
    removed_raw = request.form.get("removed_at", "").strip()
    tbo_raw = request.form.get("tbo_hours", "").strip()
    life_limit_raw = request.form.get("life_limit_date", "").strip()
    overhauled_at_raw = request.form.get("overhauled_at_hours", "").strip()
    overhauled_on_raw = request.form.get("overhauled_on", "").strip()

    errors = []
    if not type_:
        errors.append(_("Component type is required."))
    if not make:
        errors.append(_("Manufacturer is required."))
    if not model:
        errors.append(_("Model is required."))

    time_at_install = None
    if time_raw:
        try:
            time_at_install = float(time_raw)
            if time_at_install < 0:
                raise ValueError
        except ValueError:
            errors.append(_("Time at install must be a positive number."))

    tbo_hours = None
    if tbo_raw:
        try:
            tbo_hours = float(tbo_raw)
            if tbo_hours <= 0:
                raise ValueError
        except ValueError:
            errors.append(_("TBO must be a positive number of hours."))

    overhauled_at_hours = None
    if overhauled_at_raw:
        try:
            overhauled_at_hours = float(overhauled_at_raw)
            if overhauled_at_hours < 0:
                raise ValueError
        except ValueError:
            errors.append(_("Last overhaul hours must be a non-negative number."))

    def _parse_date(raw: str, label: str) -> Any:
        if not raw:
            return None
        try:
            return _date.fromisoformat(raw)
        except ValueError:
            errors.append(
                _("%(label)s must be a valid date (YYYY-MM-DD).", label=label)
            )
            return None

    installed_at = _parse_date(installed_raw, "Install date")
    removed_at = _parse_date(removed_raw, "Removal date")
    life_limit_date = _parse_date(life_limit_raw, "Calendar life limit")
    overhauled_on = _parse_date(overhauled_on_raw, "Last overhaul date")

    if errors:
        for msg in errors:
            flash(msg, "danger")
        return render_template(
            "aircraft/component_form.html",
            aircraft=ac,
            component=comp,
            component_types=ComponentType,
        )

    _comp_is_new = comp is None
    if comp is None:
        comp = Component(aircraft_id=ac.id)
        db.session.add(comp)

    comp.type = type_
    comp.position = position
    comp.make = make
    comp.model = model
    comp.serial_number = serial
    comp.time_at_install = time_at_install
    comp.installed_at = installed_at
    comp.removed_at = removed_at
    comp.tbo_hours = tbo_hours
    comp.life_limit_date = life_limit_date
    comp.overhauled_at_hours = overhauled_at_hours
    comp.overhauled_on = overhauled_on
    db.session.commit()

    if _comp_is_new:
        activity(
            "component.added", type=comp.type, component_id=comp.id, aircraft_id=ac.id
        )
    else:
        activity(
            "component.updated", type=comp.type, component_id=comp.id, aircraft_id=ac.id
        )

    flash(_("%(make)s %(model)s saved.", make=comp.make, model=comp.model), "success")
    return redirect(url_for("aircraft.detail", aircraft_id=ac.id))


# ── Delete component ──────────────────────────────────────────────────────────


@aircraft_bp.route(
    "/<aircraft_ref:aircraft_id>/components/<int:component_id>/delete", methods=["POST"]
)
@login_required
@require_role(*_OWNER_ROLES)
def delete_component(aircraft_id: int, component_id: int) -> ResponseReturnValue:
    ac = _get_aircraft_or_404(aircraft_id)
    comp = _get_component_or_404(ac, component_id)
    label = f"{comp.make} {comp.model}"
    activity(
        "component.deleted",
        type=comp.type,
        component_id=component_id,
        aircraft_id=aircraft_id,
    )
    db.session.delete(comp)
    db.session.commit()
    flash(_("%(label)s removed.", label=label), "success")
    return redirect(url_for("aircraft.detail", aircraft_id=ac.id))


# ── Mass & Balance: helpers ───────────────────────────────────────────────────


def _point_in_polygon(cg: float, weight: float, points: Any) -> bool:
    """Ray-casting point-in-polygon test. points: list of [arm, weight] pairs.

    Returns False (outside) for malformed point data rather than raising —
    envelope_points is a DB-stored JSON field with no enforced schema, so a
    corrupted or malformed entry should degrade to "envelope check
    unavailable" (the conservative, fail-safe answer for a W&B calculation),
    not crash the entry page with an unhandled 500. Non-finite coordinates
    (e.g. "Infinity"/"NaN" — accepted by float() but not a valid arm/weight
    value) are rejected the same way.
    """
    try:
        coords = [(float(p[0]), float(p[1])) for p in points]
    except (IndexError, ValueError, TypeError):
        return False
    if any(not (math.isfinite(x) and math.isfinite(y)) for x, y in coords):
        return False
    n = len(coords)
    inside = False
    j = n - 1
    for i in range(n):
        xi, yi = coords[i]
        xj, yj = coords[j]
        if ((yi > weight) != (yj > weight)) and (
            cg < (xj - xi) * (weight - yi) / (yj - yi) + xi
        ):
            inside = not inside
        j = i
    return inside


# ── Mass & Balance: config ────────────────────────────────────────────────────


@aircraft_bp.route("/<aircraft_ref:aircraft_id>/wb/config", methods=["GET", "POST"])
@login_required
@require_role(*_OWNER_ROLES)
def wb_config(aircraft_id: int) -> ResponseReturnValue:
    ac = _get_aircraft_or_404(aircraft_id)
    cfg: WeightBalanceConfig | None = ac.wb_config  # type: ignore[assignment]

    if request.method == "POST":
        errors = []

        def _f(name: str) -> float | None:
            try:
                v = float(request.form.get(name, "").strip())
                if v < 0:
                    raise ValueError
                return v
            except ValueError:
                errors.append(_("%(field)s must be a positive number.", field=name))
                return None

        empty_weight = _f("empty_weight")
        empty_cg_arm = _f("empty_cg_arm")
        max_takeoff_weight = _f("max_takeoff_weight")
        forward_cg_limit = _f("forward_cg_limit")
        aft_cg_limit = _f("aft_cg_limit")
        datum_note = request.form.get("datum_note", "").strip() or None

        fuel_unit = request.form.get("fuel_unit", "L").strip()
        if fuel_unit not in ("L", "gal"):
            fuel_unit = "L"

        # Stations: label[], arm[], station_limit[] (capacity for fuel, max_weight for non-fuel), is_fuel[]
        labels = request.form.getlist("station_label[]")
        arms = request.form.getlist("station_arm[]")
        limits = request.form.getlist("station_limit[]")
        is_fuels = request.form.getlist(
            "station_is_fuel[]"
        )  # index values of checked boxes

        if not labels or all(lbl.strip() == "" for lbl in labels):
            errors.append(_("At least one loading station is required."))

        if errors:
            for msg in errors:
                flash(msg, "danger")
            return render_template("aircraft/wb_config.html", aircraft=ac, config=cfg)

        if cfg is None:
            cfg = WeightBalanceConfig(aircraft_id=ac.id)
            db.session.add(cfg)

        # Optional envelope polygon: env_arm[], env_weight[]
        env_arms = request.form.getlist("env_arm[]")
        env_weights = request.form.getlist("env_weight[]")
        envelope_points = []
        for arm_s, w_s in zip(env_arms, env_weights):
            try:
                a = float(arm_s.strip())
                w = float(w_s.strip())
                if a >= 0 and w >= 0:
                    envelope_points.append([round(a, 4), round(w, 2)])
            except (ValueError, AttributeError):
                continue

        cfg.empty_weight = empty_weight
        cfg.empty_cg_arm = empty_cg_arm
        cfg.max_takeoff_weight = max_takeoff_weight
        cfg.forward_cg_limit = forward_cg_limit
        cfg.aft_cg_limit = aft_cg_limit
        cfg.fuel_unit = fuel_unit
        cfg.datum_note = datum_note
        cfg.envelope_points = envelope_points if len(envelope_points) >= 3 else None

        # Replace stations
        for s in list(cfg.stations):
            db.session.delete(s)
        db.session.flush()

        for i, label in enumerate(labels):
            label = label.strip()
            if not label:
                continue
            try:
                arm = float(arms[i])
            except (ValueError, IndexError):
                continue
            limit_val = None
            try:
                lim_raw = limits[i].strip()
                if lim_raw:
                    limit_val = float(lim_raw)
            except (ValueError, IndexError):
                limit_val = None
            is_fuel = str(i) in is_fuels
            db.session.add(
                WeightBalanceStation(
                    config_id=cfg.id,
                    label=label,
                    arm=arm,
                    max_weight=None if is_fuel else limit_val,
                    capacity=limit_val if is_fuel else None,
                    is_fuel=is_fuel,
                    position=i,
                )
            )

        db.session.commit()
        flash(_("W&B configuration saved."), "success")
        return redirect(url_for("aircraft.detail", aircraft_id=ac.id))

    return render_template("aircraft/wb_config.html", aircraft=ac, config=cfg)


# ── Mass & Balance: entry list ────────────────────────────────────────────────


@aircraft_bp.route("/<aircraft_ref:aircraft_id>/wb/")
@login_required
def wb_list(aircraft_id: int) -> ResponseReturnValue:
    ac = _get_aircraft_or_404(aircraft_id)
    if not ac.wb_config:
        flash(_("Configure W&B envelope first."), "warning")
        return redirect(url_for("aircraft.wb_config", aircraft_id=ac.id))
    entries = (
        WeightBalanceEntry.query.filter_by(config_id=ac.wb_config.id)
        .order_by(WeightBalanceEntry.date.desc(), WeightBalanceEntry.id.desc())
        .all()
    )
    return render_template(
        "aircraft/wb_list.html", aircraft=ac, config=ac.wb_config, entries=entries
    )


# ── Mass & Balance: new / edit entry ─────────────────────────────────────────


def _check_wb_entry_owner(entry: WeightBalanceEntry) -> None:
    """Another pilot's calculation is changed only by its author or an owner
    (or admin); one made before authors were recorded stays open to all."""
    if (
        entry.created_by_user_id is not None
        and entry.created_by_user_id != session.get("user_id")
        and current_user_role() not in (Role.ADMIN, Role.OWNER)
    ):
        abort(403)


@aircraft_bp.route("/<aircraft_ref:aircraft_id>/wb/new", methods=["GET", "POST"])
@aircraft_bp.route(
    "/<aircraft_ref:aircraft_id>/wb/<int:entry_id>/edit", methods=["GET", "POST"]
)
@login_required
@require_role(*_PILOT_ROLES)
def wb_entry(aircraft_id: int, entry_id: int | None = None) -> ResponseReturnValue:
    ac = _get_aircraft_or_404(aircraft_id)
    if not ac.wb_config:
        flash(_("Configure W&B envelope first."), "warning")
        return redirect(url_for("aircraft.wb_config", aircraft_id=ac.id))
    cfg = ac.wb_config

    entry = None
    if entry_id is not None:
        entry = db.session.get(WeightBalanceEntry, entry_id)
        if not entry or entry.config_id != cfg.id:
            abort(404)
        _check_wb_entry_owner(entry)

    if request.method == "POST":
        from datetime import date as _date

        errors = []
        date_raw = request.form.get("date", "").strip()
        label = request.form.get("label", "").strip() or None
        try:
            entry_date = _date.fromisoformat(date_raw)
        except ValueError:
            errors.append(_("A valid date is required."))
            entry_date = None

        # Per-station values: fuel stations store volume (L/gal), non-fuel store kg
        station_weights = {}
        for st in cfg.stations:
            if st.is_fuel:
                raw = request.form.get(f"volume_{st.id}", "").strip()
                try:
                    vol = float(raw) if raw else 0.0
                    if vol < 0:
                        raise ValueError
                    if st.capacity is not None and vol > float(st.capacity):
                        errors.append(
                            _(
                                "Volume for %(station)s exceeds tank capacity.",
                                station=st.label,
                            )
                        )
                    station_weights[str(st.id)] = vol
                except ValueError:
                    errors.append(
                        _(
                            "Volume for %(station)s must be a non-negative number.",
                            station=st.label,
                        )
                    )
            else:
                raw = request.form.get(f"weight_{st.id}", "").strip()
                try:
                    w = float(raw) if raw else 0.0
                    if w < 0:
                        raise ValueError
                    station_weights[str(st.id)] = w
                except ValueError:
                    errors.append(
                        _(
                            "Weight for %(station)s must be a non-negative number.",
                            station=st.label,
                        )
                    )

        # CG computation — fuel stations: convert volume → kg
        empty_w = float(cfg.empty_weight)
        empty_arm = float(cfg.empty_cg_arm)
        total_moment = empty_w * empty_arm
        total_weight = empty_w
        fuel_density = FUEL_DENSITY.get(ac.fuel_type, 0.72)
        gal_factor = GAL_TO_L if cfg.fuel_unit == "gal" else 1.0
        for st in cfg.stations:
            val = station_weights.get(str(st.id), 0.0)
            w_kg = val * fuel_density * gal_factor if st.is_fuel else val
            total_weight += w_kg
            total_moment += w_kg * float(st.arm)
        loaded_cg = total_moment / total_weight if total_weight else 0.0

        if cfg.envelope_points and len(cfg.envelope_points) >= 3:
            in_env = _point_in_polygon(loaded_cg, total_weight, cfg.envelope_points)
        else:
            mtow = float(cfg.max_takeoff_weight)
            fwd = float(cfg.forward_cg_limit)
            aft = float(cfg.aft_cg_limit)
            in_env = total_weight <= mtow and fwd <= loaded_cg <= aft

        if errors:
            for msg in errors:
                flash(msg, "danger")
            return render_template(
                "aircraft/wb_entry.html",
                aircraft=ac,
                config=cfg,
                entry=entry,
                fuel_density=FUEL_DENSITY,
            )

        if entry is None:
            entry = WeightBalanceEntry(
                config_id=cfg.id, created_by_user_id=session.get("user_id")
            )
            db.session.add(entry)

        entry.date = entry_date
        entry.label = label
        entry.total_weight = round(total_weight, 2)
        entry.loaded_cg = round(loaded_cg, 2)
        entry.is_in_envelope = in_env
        entry.station_weights = station_weights
        db.session.commit()
        flash(_("W&B calculation saved."), "success")
        return redirect(url_for("aircraft.wb_list", aircraft_id=ac.id))

    return render_template(
        "aircraft/wb_entry.html",
        aircraft=ac,
        config=cfg,
        entry=entry,
        fuel_density=FUEL_DENSITY,
    )


# ── Mass & Balance: delete entry ──────────────────────────────────────────────


@aircraft_bp.route(
    "/<aircraft_ref:aircraft_id>/wb/<int:entry_id>/delete", methods=["POST"]
)
@login_required
@require_role(*_PILOT_ROLES)
def wb_entry_delete(aircraft_id: int, entry_id: int) -> ResponseReturnValue:
    ac = _get_aircraft_or_404(aircraft_id)
    if not ac.wb_config:
        abort(404)
    entry = db.session.get(WeightBalanceEntry, entry_id)
    if not entry or entry.config_id != ac.wb_config.id:
        abort(404)
    _check_wb_entry_owner(entry)
    db.session.delete(entry)
    db.session.commit()
    flash(_("W&B calculation deleted."), "success")
    return redirect(url_for("aircraft.wb_list", aircraft_id=ac.id))


# ── Phase 30: GPS Log Import ──────────────────────────────────────────────────

_GPS_MAX_BYTES = 20 * 1024 * 1024  # 20 MB per file


def _gps_archive_dir(ac: Aircraft, other_aircraft: bool) -> str:
    """Where this upload's original files are kept (services.gps_archive):
    with the aircraft's own files, or — for an upload recorded on an
    aircraft not managed here — in the uploading pilot's own archive."""
    from documents.routes import (  # pyright: ignore[reportMissingImports]
        _ensure_tenant_slug,
        _safe_join,
    )

    folder = current_app.config.get("UPLOAD_FOLDER", "/data/uploads")
    if other_aircraft:
        return _safe_join(folder, *pilot_archive_parts(int(session["user_id"])))
    tenant = db.session.get(Tenant, ac.tenant_id)
    assert tenant is not None, "every aircraft belongs to a tenant"
    slug = _ensure_tenant_slug(tenant)
    db.session.commit()  # a freshly generated slug must outlive this request
    safe_reg = ac.registration.replace("/", "-").replace(" ", "-").upper()
    return _safe_join(folder, slug, safe_reg, GPS_ARCHIVE_DIRNAME)


def _matched_gps_spans(segs: list[dict[str, Any]]) -> dict[int, tuple[Any, Any]]:
    """{flight id: (earliest block-off, latest block-on)} of the flights
    this import's flying segments are matched to (ambiguous ones aside)."""
    from datetime import datetime as _dt

    spans: dict[int, tuple[Any, Any]] = {}
    for s in segs:
        if s.get("matched_flight_id") and not s.get("is_ground_only"):
            if s.get("matched_ambiguous"):
                continue
            off = _dt.fromisoformat(s["block_off_utc"])
            on = _dt.fromisoformat(s["block_on_utc"])
            prev = spans.get(s["matched_flight_id"])
            spans[s["matched_flight_id"]] = (
                (min(prev[0], off), max(prev[1], on)) if prev else (off, on)
            )
    return spans


def _clear_best_match(
    candidates: list[Any], fields: dict[str, Any], scorer: Any
) -> bool:
    """Whether the best-ranked candidate is unambiguously the GPS segment's
    flight: the only candidate, or scoring strictly higher than the next."""
    if len(candidates) == 1:
        return True
    return bool(scorer(fields, candidates[0]) > scorer(fields, candidates[1]))


def _upload_folder() -> str:
    return str(current_app.config.get("UPLOAD_FOLDER", "/data/uploads"))


def _track_span(parsed: Any) -> dict[str, str | None]:
    """The time span a parsed GPS file covers, as ISO strings."""
    times = [p.utc_dt for p in parsed.trackpoints]
    return {
        "t_start": min(times).isoformat() if times else None,
        "t_end": max(times).isoformat() if times else None,
    }


def _gps_tmp_dir() -> str:
    """Return (and create if needed) the tmp directory for GPS uploads."""
    upload_folder = current_app.config.get("UPLOAD_FOLDER", "/data/uploads")
    d = os.path.join(upload_folder, GPS_IMPORT_TMP_DIRNAME)
    os.makedirs(d, exist_ok=True)
    return d


def _segment_to_dict(seg: Any, idx: int) -> dict[str, Any]:
    """Serialise a FlightSegment for template rendering (includes track_geojson)."""
    return {
        "idx": idx,
        "block_off_utc": seg.block_off_utc.isoformat(),
        "block_on_utc": seg.block_on_utc.isoformat(),
        "takeoff_utc": seg.takeoff_utc.isoformat() if seg.takeoff_utc else None,
        "landing_utc": seg.landing_utc.isoformat() if seg.landing_utc else None,
        "departure_icao": seg.departure_icao or "",
        "arrival_icao": seg.arrival_icao or "",
        "flight_time_raw_h": seg.flight_time_raw_h,
        "flight_time_rounded_h": seg.flight_time_rounded_h,
        "landing_count": seg.landing_count,
        "is_ground_only": seg.is_ground_only,
        "airborne_raw_h": seg.airborne_raw_h,
        "track_geojson": seg.track_geojson,
    }


def _same_name(a: str | None, b: str | None) -> bool:
    return bool(a and b and a.strip().casefold() == b.strip().casefold())


def _my_slot(fe: Flight, uid: int) -> str | None:
    """ "pic" / "dual" when *uid* is already on flight *fe*, else None."""
    if fe.pic_user_id == uid:
        return "pic"
    if fe.second_crew_user_id == uid:
        return "dual"
    return None


def _role_applies(fe: Flight, uid: int, pilot_role: str) -> bool:
    """Whether a GPS import may put *uid* on existing flight *fe* in
    *pilot_role*: the logbook names the crew, GPS data doesn't — so only
    when that crew slot is free (or already carries the user's own name),
    and never when the user is on the flight already."""
    if pilot_role not in ("pic", "dual") or _my_slot(fe, uid):
        return False
    user = db.session.get(User, uid)
    name = user.display_name if user else None
    if pilot_role == "pic":
        user_id, logged_name = fe.pic_user_id, fe.pic_name
    else:
        user_id, logged_name = fe.second_crew_user_id, fe.second_crew_name
    return user_id is None and (not logged_name or _same_name(logged_name, name))


def _logged_pic(fe: Flight) -> str | None:
    if fe.pic_user_id:
        user = db.session.get(User, fe.pic_user_id)
        if user:
            return str(user.display_name)
    return fe.pic_name or None


def _confirmed_outcomes(
    confirmed: dict[str, Any], segments: list[dict[str, Any]]
) -> dict[str, tuple[str, str]]:
    """For the review page, what each confirmed segment became, by segment
    index: ("linked" | "taxi" | "new", "#id — date dep → arr") — the flight
    it was linked to (as a taxi part), or the flight it created."""
    outcomes: dict[str, tuple[str, str]] = {}
    for idx, value in (confirmed or {}).items():
        if not isinstance(value, int) or isinstance(value, bool) or not value:
            continue  # skipped, or nothing created
        fe = db.session.get(Flight, value)
        if fe is None:
            continue
        seg = segments[int(idx)] if idx.isdigit() and int(idx) < len(segments) else {}
        if seg.get("matched_flight_id") == value:
            kind = "taxi" if seg.get("matched_ground_role") == "taxi" else "linked"
        else:
            kind = "new"
        outcomes[idx] = (
            kind,
            f"#{fe.id} — {fe.date} {fe.departure_icao or ''} → {fe.arrival_icao or ''}",
        )
    return outcomes


def _default_pilot_role(segments: list[dict[str, Any]], other_aircraft: bool) -> str:
    """The review page's preselected role: PIC when a segment would create a
    new flight or the user already flies a matched one as PIC, dual when
    as dual, otherwise "Not flying" — matched flights already name their
    crew, e.g. an aircraft's flights from before its current owner."""
    if other_aircraft:
        return "pic"
    if any(
        not s.get("matched_flight_id") and not s.get("is_ground_only") for s in segments
    ):
        return "pic"
    slots = {s.get("matched_my_slot") for s in segments}
    for role in ("pic", "dual"):
        if role in slots:
            return role
    return "none"


def _linked_pilot_entries(flight_id: int, exclude_user_id: int) -> list[dict[str, Any]]:
    """Return metadata about the *other* crew member (if any) on this Flight
    row, for the GPS-track-replacement notice shown before an upload
    overwrites the shared airframe/GPS data.

    Unified model note: there's only one gps_track_id now, shared by both
    crew slots — the old per-pilot "preserve their own track if they already
    have one" policy doesn't apply any more (there's nothing to preserve
    separately); this is now purely informational — surfacing that another
    named pilot is also linked to this flight and will see the replaced
    track too.
    """
    fe = db.session.get(Flight, flight_id)
    assert fe is not None, "caller passes a Flight id it just queried"
    other_user_id = None
    if fe.pic_user_id and fe.pic_user_id != exclude_user_id:
        other_user_id = fe.pic_user_id
    elif fe.second_crew_user_id and fe.second_crew_user_id != exclude_user_id:
        other_user_id = fe.second_crew_user_id
    if other_user_id is None:
        return []
    user = db.session.get(User, other_user_id)
    return [
        {
            "user_id": other_user_id,
            "display_name": user.display_name if user else f"user #{other_user_id}",
            "has_existing_track": fe.gps_track_id is not None,
        }
    ]


def _gps_candidate_str(fe: Any) -> str:
    """One-line summary of an existing Flight row for a GPS-import match
    picker — includes whatever the row already has recorded (times,
    duration) so a human can tell it apart from a similar-looking flight
    without needing to open it first."""
    s = f"#{fe.id} — {fe.date} {fe.departure_icao} → {fe.arrival_icao}"
    if fe.departure_time and fe.arrival_time:
        s += (
            f" ({fe.departure_time.strftime('%H:%M')}"
            f"–{fe.arrival_time.strftime('%H:%M')})"
        )
    if fe.total_flight_time is not None:
        s += f", {fe.total_flight_time:.1f} h"
    return s


def _gps_candidate_dict(fe: Any) -> dict[str, Any]:
    """Serialise one match candidate for the review template/session."""
    return {
        "id": fe.id,
        "str": _gps_candidate_str(fe),
        "aircraft_id": fe.aircraft_id,
        # The managed aircraft's, or the one recorded with a flight on
        # another aircraft; empty when none is known.
        "aircraft_reg": fe.display_registration or "",
        "has_existing_track": fe.gps_track_id is not None,
    }


def _load_segment_geojson(seg: dict[str, Any]) -> Any:
    """Read the GeoJSON dict back from the tmp file written by _segment_for_session."""
    path = seg.get("geojson_path")
    if not path or not os.path.exists(path):
        return None
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


# The per-file and per-segment lists of a GPS import grow with the number
# of files/flights in one upload — a season of Garmin data logs easily
# makes 20+ segments, past Flask's ~4 KB cookie-session limit (browsers
# then silently drop the cookie and the next step reports the session as
# expired). They live in a server-side JSON file instead; the signed
# session only keeps its path.
_GPS_STATE_SPILL_KEYS = ("files", "segments", "cuts", "undo")


def _gps_state_load(key: str = "gps_import") -> dict[str, Any] | None:
    """The current GPS import state, with its spilled lists merged back in.
    None when there's no import in progress, or its state file is gone.
    *key*: the session key — "gps_import" for an aircraft's GPS import,
    "pilot_gps_import" for a pilot's."""
    state = session.get(key)
    if not state or "spill_path" not in state:
        return state
    try:
        with open(state["spill_path"], encoding="utf-8") as fh:
            spilled = json.load(fh)
    except (OSError, ValueError):
        return None
    return {**state, **spilled}


def _gps_state_save(state: dict[str, Any], key: str = "gps_import") -> None:
    spilled = {k: state[k] for k in _GPS_STATE_SPILL_KEYS if k in state}
    slim = {k: v for k, v in state.items() if k not in _GPS_STATE_SPILL_KEYS}
    path = slim.get("spill_path") or os.path.join(
        _gps_tmp_dir(), f"state_{_uuid_mod.uuid4().hex}.json"
    )
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(spilled, fh)
    slim["spill_path"] = path
    session[key] = slim
    session.modified = True


def _segment_for_session(seg_dict: dict[str, Any], tmp_dir: str) -> dict[str, Any]:
    """Return a copy of seg_dict safe for cookie-session storage.

    track_geojson can be hundreds of KB — too large for Flask's 4 KB cookie
    limit.  We spill it to a tmp file and store the path instead.
    """
    s = {k: v for k, v in seg_dict.items() if k != "track_geojson"}
    geojson = seg_dict.get("track_geojson")
    if geojson is not None:
        fname = f"seg_{seg_dict['idx']}_{_uuid_mod.uuid4().hex}.geojson"
        path = os.path.join(tmp_dir, fname)
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(geojson, fh)
        s["geojson_path"] = path
    return s


@aircraft_bp.route("/<aircraft_ref:aircraft_id>/gps-import", methods=["GET", "POST"])
@login_required
@require_role(*_PILOT_ROLES)
def gps_import_upload(aircraft_id: int) -> ResponseReturnValue:
    ac = _get_aircraft_or_404(aircraft_id)

    if request.method == "GET":
        return render_template("aircraft/gps_import_upload.html", aircraft=ac)

    files = request.files.getlist("gps_files")
    if not files or all(f.filename == "" for f in files):
        flash(_("Please select at least one GPS log file."), "warning")
        return render_template("aircraft/gps_import_upload.html", aircraft=ac)

    tmp_dir = _gps_tmp_dir()
    archive_dir = _gps_archive_dir(ac, request.form.get("other_aircraft") == "1")
    parsed_meta: list[dict[str, Any]] = []
    errors: list[str] = []
    skipped_empty = 0
    formats: list[str] = []

    for f in files:
        if not f.filename:
            continue
        if not is_gps_upload_name(f.filename):
            errors.append(
                _(
                    "%(fn)s: unsupported file type (use .gpx, .kml or .csv — SkyDemon's .gpx.bin exports work too).",
                    fn=f.filename,
                )
            )
            continue

        data = f.read(_GPS_MAX_BYTES + 1)
        if len(data) > _GPS_MAX_BYTES:
            errors.append(_("%(fn)s: file too large (20 MB limit).", fn=f.filename))
            continue

        # Kept whatever the parser makes of it — see services.gps_archive.
        try:
            archive_path = archive_relpath(
                archive_gps_file(data, f.filename, archive_dir), _upload_folder()
            )
        except GpsArchiveFull as exc:
            errors.append(str(exc))
            continue
        meta = gps_file_meta(data, f.filename, archive_path, tmp_dir)
        if isinstance(meta, str):
            errors.append(meta)
            continue
        if meta is None:
            skipped_empty += 1
            continue
        parsed_meta.append(meta)
        formats.append(meta["format"])

    if errors:
        for e in errors:
            flash(e, "danger")
    if skipped_empty:
        flash(
            ngettext(
                "one file skipped — no movement detected.",
                "%(n)s files skipped — no movement detected.",
                skipped_empty,
                n=skipped_empty,
            ),
            "info",
        )

    if not parsed_meta:
        flash(_("No valid GPS files to import."), "warning")
        return render_template("aircraft/gps_import_upload.html", aircraft=ac)

    other_aircraft = request.form.get("other_aircraft") == "1"
    other_ac_make_model = request.form.get("other_ac_make_model", "").strip()
    other_ac_reg = request.form.get("other_ac_reg", "").strip().upper()

    _gps_state_save(
        {
            "user_id": session["user_id"],
            "aircraft_id": aircraft_id,
            "files": parsed_meta,
            "skipped_empty": skipped_empty,
            "other_aircraft": other_aircraft,
            "other_ac_make_model": other_ac_make_model,
            "other_ac_reg": other_ac_reg,
        }
    )
    return redirect(url_for("aircraft.gps_import_review", aircraft_id=aircraft_id))


def gps_file_meta(
    data: bytes, filename: str, archive_path: str | None, tmp_dir: str
) -> dict[str, Any] | str | None:
    """One GPS file of an import, as the import's state keeps it: a copy in
    *tmp_dir* for the review, and what was read from it. A message when it
    can't be read, None when it holds no movement. Shared by the aircraft
    and pilot uploads and by "Import again" on a removed GPS file."""
    try:
        parsed = parse_gps_file(data, filename)
    except ValueError as exc:
        return str(_("%(fn)s: %(err)s", fn=filename, err=str(exc)))
    if parsed.classification == "empty":
        return None
    tmp_path = os.path.join(
        tmp_dir, f"{_uuid_mod.uuid4().hex}_{secure_filename(filename)}"
    )
    with open(tmp_path, "wb") as fh:
        fh.write(data)
    return {
        "tmp_path": tmp_path,
        "original_filename": filename,
        "format": parsed.format,
        "classification": parsed.classification,
        "trkpt_count": len(parsed.trackpoints),
        "hint_dep": parsed.hint_departure_icao,
        "hint_arr": parsed.hint_arrival_icao,
        "device_id": getattr(parsed, "device_id", None),
        # Which kept file each imported flight comes from — see
        # services.gps_archive.sources_for_window.
        "archive_path": archive_path,
        **_track_span(parsed),
    }


def _analyse_gps_review(
    ac: Any, aircraft_id: int, state: dict[str, Any]
) -> list[dict[str, Any]] | ResponseReturnValue:
    """Analyse an upload for the review page: parse its files, find the
    flight segments and match each against the logbook. Run once per
    upload (gps_import_review keeps the result in the import's state): a
    skip or a confirmation then only reloads it. Returns the segments, or a
    redirect when a file can't be read any more."""
    file_metas = state["files"]

    # Re-parse each tmp file and build combined trackpoint list
    from aircraft.gps_import import (
        ParsedGpsFile,  # pyright: ignore[reportMissingImports]
    )

    all_parsed: list[ParsedGpsFile] = []
    for meta in file_metas:
        try:
            with open(meta["tmp_path"], "rb") as fh:
                data = fh.read()
            parsed = parse_gps_file(data, meta["original_filename"])
            parsed.hint_departure_icao = meta.get("hint_dep")
            parsed.hint_arrival_icao = meta.get("hint_arr")
            all_parsed.append(parsed)
        except (OSError, ValueError):
            flash(
                _(
                    "Could not read %(fn)s — please upload again.",
                    fn=meta["original_filename"],
                ),
                "warning",
            )
            return redirect(
                url_for("aircraft.gps_import_upload", aircraft_id=aircraft_id)
            )

    merged = merge_and_sort(all_parsed)

    # Collect ICAO hints from all files
    hint_dep = next(
        (p.hint_departure_icao for p in all_parsed if p.hint_departure_icao), None
    )
    hint_arr = next(
        (p.hint_arrival_icao for p in all_parsed if p.hint_arrival_icao), None
    )

    segments = detect_segments(
        merged,
        hint_dep=hint_dep,
        hint_arr=hint_arr,
    )
    seg_dates = {seg.block_off_utc.date() for seg in segments}
    segments = merge_segments_logged_as_one(
        segments,
        merged,
        logged_flight_windows(
            Flight.query.filter(
                Flight.aircraft_id == aircraft_id, Flight.date.in_(seg_dates)
            ).all()
        ),
    )

    segments = apply_review_cuts(segments, state.get("cuts", []))

    # Build full dicts (with track_geojson) for template rendering.
    # Spill GeoJSON to tmp files for the session — track_geojson can be
    # hundreds of KB and silently overflows Flask's 4 KB cookie session.
    full_segs = [_segment_to_dict(seg, i) for i, seg in enumerate(segments)]

    # Duplicate detection: find existing Flight records that overlap each segment.
    from datetime import datetime as _dt
    from datetime import timedelta as _td
    from functools import partial

    from flights.airframe_import import _CANDIDATE_MIN_SCORE

    from aircraft.gps_import import (
        _score_gps_candidate,
        near_date_range,
        rank_near_date_candidates,
        score_gps_candidates,
    )

    _BLOCK_TOLERANCE = _td(minutes=15)
    scorer = partial(_score_gps_candidate, offset_hours=float(ac.flight_counter_offset))
    unmatched: list[tuple[dict[str, Any], dict[str, Any], Any]] = []

    for seg in full_segs:
        block_off = _dt.fromisoformat(seg["block_off_utc"])
        block_on = _dt.fromisoformat(seg["block_on_utc"])
        matched = next(
            (
                f
                for f in Flight.query.filter(
                    Flight.aircraft_id == aircraft_id,
                    Flight.block_off_utc.isnot(None),
                    Flight.block_on_utc.isnot(None),
                    Flight.block_off_utc < block_on + _BLOCK_TOLERANCE,
                    Flight.block_on_utc > block_off - _BLOCK_TOLERANCE,
                ).all()
                if block_match(
                    f, block_off, block_on, seg["departure_icao"], seg["arrival_icao"]
                )
            ),
            None,
        )
        seg["matched_ambiguous"] = False
        seg["matched_candidates"] = []
        if matched:
            seg["matched_flight_id"] = matched.id
            seg["matched_flight_str"] = (
                f"#{matched.id} — {matched.date} "
                f"{matched.departure_icao} → {matched.arrival_icao}"
            )
            seg["matched_has_existing_track"] = matched.gps_track_id is not None
            seg["linked_pilot_entries"] = _linked_pilot_entries(
                matched.id, int(session["user_id"])
            )
            continue

        # No exact GPS-block overlap — fall back to a fuzzy date/route/
        # duration/landings match against this aircraft's flights that
        # don't yet have real GPS block data (typically logged manually
        # or imported from a CSV, airframe or pilot logbook — see
        # docs/backlog.md's GPS-vs-CSV reconciliation note). _score_gps_candidate
        # reuses the airframe-import review's non-time signals, with its own
        # wider time-of-day matching (see its docstring).
        # takeoff_time/landing_time here just labels *which* GPS-observed
        # instant this is (block-off vs block-on) — _score_gps_candidate
        # itself compares each against whichever of the existing row's
        # departure_time/takeoff_time (or landing_time/arrival_time) is set.
        fields = {
            "departure_icao": seg["departure_icao"],
            "arrival_icao": seg["arrival_icao"],
            "takeoff_time": block_off.time(),
            "landing_time": block_on.time(),
            "flight_time": seg["flight_time_rounded_h"],
            "landing_count": seg["landing_count"],
        }
        # Only rows with no real GPS block data yet — a flight that
        # already has its own track is a different real flight (e.g. two
        # short hops the same day on the same route), not the one this
        # exact-match check above already ruled out.
        same_day = Flight.query.filter(
            Flight.aircraft_id == aircraft_id,
            Flight.date == block_off.date(),
            Flight.block_off_utc.is_(None),
        ).all()
        candidates = score_gps_candidates(
            fields, same_day, scorer, _CANDIDATE_MIN_SCORE
        )
        seg["matched_near_date"] = False
        if candidates and _clear_best_match(candidates, fields, scorer):
            # A logbook records times to 0.1 h, a GPS log to the second: a
            # few minutes apart is the same flight, not a doubt. One
            # candidate — or one clearly ahead of the rest — is the match.
            best = candidates[0]
            seg["matched_flight_id"] = best.id
            seg["matched_flight_str"] = (
                f"#{best.id} — {best.date} {best.departure_icao} → {best.arrival_icao}"
            )
            seg["matched_has_existing_track"] = best.gps_track_id is not None
            seg["linked_pilot_entries"] = _linked_pilot_entries(
                best.id, int(session["user_id"])
            )
        elif candidates:
            seg["matched_flight_id"] = candidates[0].id
            seg["matched_flight_str"] = None
            seg["matched_has_existing_track"] = False
            seg["linked_pilot_entries"] = []
            seg["matched_ambiguous"] = True
            seg["matched_candidates"] = [_gps_candidate_dict(c) for c in candidates]
        else:
            seg["matched_flight_id"] = None
            seg["matched_flight_str"] = None
            seg["matched_has_existing_track"] = False
            seg["linked_pilot_entries"] = []
            if not seg["is_ground_only"]:
                unmatched.append((seg, fields, block_off.date()))

    # Nothing on the GPS date: a flight on the same route logged a day or
    # two off may carry a date typo — offered for an explicit choice, never
    # matched on its own, and not one another segment already matches.
    claimed = {s["matched_flight_id"] for s in full_segs if s["matched_flight_id"]}
    for seg, fields, gps_date in unmatched:
        first_day, last_day = near_date_range(gps_date)
        near = rank_near_date_candidates(
            fields,
            gps_date,
            Flight.query.filter(
                Flight.aircraft_id == aircraft_id,
                Flight.date.between(first_day, last_day),
                Flight.block_off_utc.is_(None),
                Flight.id.notin_(claimed),
            ).all(),
            scorer,
            _CANDIDATE_MIN_SCORE,
        )
        if near:
            seg["matched_flight_id"] = near[0].id
            seg["matched_ambiguous"] = True
            seg["matched_near_date"] = True
            seg["matched_candidates"] = [_gps_candidate_dict(c) for c in near]

    # Still nothing: another part of a flight that already has a track (a
    # later file of it uploaded on its own), or of one another segment of
    # this import matched (the recording stopped and restarted in flight) —
    # see services.gps_link.

    batch_spans = _matched_gps_spans(full_segs)
    for seg, _fields, gps_date in unmatched:
        if seg["matched_flight_id"]:
            continue
        off = _dt.fromisoformat(seg["block_off_utc"])
        on = _dt.fromisoformat(seg["block_on_utc"])
        parts = continuation_candidates(
            Flight.query.filter(
                Flight.aircraft_id == aircraft_id,
                Flight.date == gps_date,
            ).all(),
            off,
            on,
            seg["departure_icao"],
            seg["arrival_icao"],
            batch_spans,
        )
        if parts:
            seg["matched_flight_id"] = parts[0].id
            seg["matched_flight_str"] = (
                f"#{parts[0].id} — {parts[0].date} "
                f"{parts[0].departure_icao} → {parts[0].arrival_icao}"
            )
            seg["linked_pilot_entries"] = _linked_pilot_entries(
                parts[0].id, int(session["user_id"])
            )
            if len(parts) > 1:
                seg["matched_ambiguous"] = True
                seg["matched_candidates"] = [_gps_candidate_dict(c) for c in parts]

    # Ground-only recordings (engine on, never airborne): a logged ground
    # entry's track, or the taxi before/after a flight that day at that
    # airfield (to the fuel station, customs…) — services.gps_link.
    gps_spans = _matched_gps_spans(full_segs)
    claimed = set(gps_spans)
    for seg in full_segs:
        seg["matched_ground_role"] = ""
        seg["matched_ground_when"] = ""
        seg["ground_candidates"] = []
    # Longest first: of several ground runs that day, the longest is a
    # logged ground entry's own recording (e.g. an aborted takeoff run), the
    # others the taxi before or after it.
    for seg in sorted(
        full_segs,
        key=lambda s: (
            _dt.fromisoformat(s["block_off_utc"]) - _dt.fromisoformat(s["block_on_utc"])
        ),
    ):
        if not seg["is_ground_only"]:
            continue
        seg["matched_flight_id"] = None
        seg["matched_flight_str"] = None
        seg["matched_ambiguous"] = False
        seg["matched_candidates"] = []
        seg["linked_pilot_entries"] = []
        if state.get("other_aircraft"):
            continue
        off = _dt.fromisoformat(seg["block_off_utc"])
        on = _dt.fromisoformat(seg["block_on_utc"])
        day_flights = (
            Flight.query.filter(
                Flight.aircraft_id == aircraft_id, Flight.date == off.date()
            )
            .order_by(Flight.departure_time, Flight.id)
            .all()
        )
        target = ground_run_target(
            off, on, seg["departure_icao"], day_flights, gps_spans, claimed
        )
        if target is None:
            # Too far from any flight to be linked on its own, but a flight
            # that day at the same airfield may still be the one (a long wait
            # at the fuel station before taxiing back): offered to choose.
            seg["ground_candidates"] = [
                {
                    "id": f.id,
                    "str": f"#{f.id} — {f.date} {f.departure_icao} → {f.arrival_icao}",
                    "when": when,
                    "gap_min": round(gap.total_seconds() / 60),
                }
                for gap, f, when in nearby_flights(
                    off,
                    on,
                    seg["departure_icao"],
                    day_flights,
                    gps_spans,
                    NEARBY_TAXI_WINDOW,
                )
            ]
            continue
        flight, role, when = target
        if role == "entry":
            claimed.add(flight.id)
            gps_spans[flight.id] = (off, _dt.fromisoformat(seg["block_on_utc"]))
        seg["matched_flight_id"] = flight.id
        seg["matched_flight_str"] = (
            f"#{flight.id} — {flight.date} "
            f"{flight.departure_icao} → {flight.arrival_icao}"
        )
        seg["matched_ground_role"] = role
        seg["matched_ground_when"] = when

    return full_segs


def _gps_review_choice(segment: dict[str, Any]) -> dict[str, Any]:
    return {
        key: segment.get(key, default)
        for key, default in (
            ("matched_flight_id", None),
            ("matched_ground_role", ""),
            ("matched_ground_when", ""),
        )
    }


def _remember_review_link(
    state: dict[str, Any],
    index: int,
    flight: Flight | None,
    confirmation: str,
    original_choice: dict[str, Any],
) -> None:
    if (
        flight is not None
        and flight.gps_track_id is not None
        and review_part_index(
            db.session.get(GpsTrack, flight.gps_track_id), confirmation
        )
        is not None
    ):
        state.setdefault("undo", {})[str(index)] = {
            "flight_id": flight.id,
            "confirmation": confirmation,
            "choice": original_choice,
        }


def _undo_gps_review_link(
    state: dict[str, Any], review_url: str, key: str = "gps_import"
) -> ResponseReturnValue:
    from services.gps_removal import unlink_review_part

    _require_current_gps_review(state, request.form.get("split_revision", "0"))
    index = request.form.get("seg_idx", type=int)
    link = state.get("undo", {}).get(str(index))
    if index is None or link is None:
        abort(404)
    if request.form.get("confirmation") != link["confirmation"]:
        abort(409)
    flight = db.session.get(Flight, link["flight_id"])
    if flight is None or not unlink_review_part(flight, link["confirmation"]):
        abort(409)
    if batch_id := state.get("batch_id"):
        batch = db.session.get(AircraftGpsImportBatch, batch_id)
        if batch is not None:
            batch.segments_imported = max(0, (batch.segments_imported or 0) - 1)
    db.session.commit()
    state["segments"][index].update(link["choice"])
    del state["confirmed_segments"][str(index)]
    del state["undo"][str(index)]
    _gps_state_save(state, key)
    flash(_("GPS link undone. The flight is still in the logbook."), "success")
    return redirect(review_url)


@aircraft_bp.route("/<aircraft_ref:aircraft_id>/gps-import/undo", methods=["POST"])
@login_required
@require_role(*_PILOT_ROLES)
def gps_import_undo(aircraft_id: int) -> ResponseReturnValue:
    _get_aircraft_or_404(aircraft_id)
    state = _gps_state_load()
    if not state or state.get("aircraft_id") != aircraft_id:
        abort(404)
    return _undo_gps_review_link(
        state, url_for("aircraft.gps_import_review", aircraft_id=aircraft_id)
    )


def _require_current_gps_review(state: dict[str, Any], submitted: str) -> None:
    """Reject a form opened before a split changed the segment indices."""
    if submitted != str(len(state.get("cuts", []))):
        abort(409)


def _split_gps_review(
    state: dict[str, Any],
    analyse: Callable[[dict[str, Any]], list[dict[str, Any]] | ResponseReturnValue],
    review_url: str,
    key: str = "gps_import",
) -> ResponseReturnValue:
    _require_current_gps_review(state, request.form.get("split_revision", "0"))
    if not state.get("analysed") or state.get("confirmed_segments"):
        abort(400)
    index = request.form.get("segment", type=int)
    segments = state["segments"]
    if index is None or not 0 <= index < len(segments):
        abort(400)
    segment = segments[index]
    try:
        cut = datetime.fromisoformat(request.form.get("cut", "")).replace(tzinfo=UTC)
        start = datetime.fromisoformat(segment["block_off_utc"])
        end = datetime.fromisoformat(segment["block_on_utc"])
        if not start < cut < end:
            raise InvalidReviewCut
        candidate = {**state, "cuts": [*state.get("cuts", []), cut.isoformat()]}
    except ValueError:
        candidate = None
    try:
        if candidate is None:
            raise InvalidReviewCut
        analysed = analyse(candidate)
    except InvalidReviewCut:
        flash(
            _("Choose a UTC time inside the recording with GPS points on both sides."),
            "warning",
        )
        return redirect(review_url)
    if not isinstance(analysed, list):
        return analysed
    tmp_dir = _gps_tmp_dir()
    candidate["segments"] = [_segment_for_session(seg, tmp_dir) for seg in analysed]
    _gps_state_save(candidate, key)
    _gps_cleanup({"segments": segments})
    return redirect(review_url)


@aircraft_bp.route("/<aircraft_ref:aircraft_id>/gps-import/split", methods=["POST"])
@login_required
@require_role(*_PILOT_ROLES)
def gps_import_split(aircraft_id: int) -> ResponseReturnValue:
    aircraft = _get_aircraft_or_404(aircraft_id)
    state = _gps_state_load()
    if not state or state.get("aircraft_id") != aircraft_id:
        abort(404)
    return _split_gps_review(
        state,
        lambda candidate: _analyse_gps_review(aircraft, aircraft_id, candidate),
        url_for("aircraft.gps_import_review", aircraft_id=aircraft_id),
    )


@aircraft_bp.route("/<aircraft_ref:aircraft_id>/gps-import/review", methods=["GET"])
@login_required
@require_role(*_PILOT_ROLES)
def gps_import_review(aircraft_id: int) -> ResponseReturnValue:
    ac = _get_aircraft_or_404(aircraft_id)
    state = _gps_state_load()
    if not state or state.get("aircraft_id") != aircraft_id:
        flash(_("Session expired — please upload your GPS files again."), "warning")
        return redirect(url_for("aircraft.gps_import_upload", aircraft_id=aircraft_id))

    from datetime import datetime as _dt

    if state.get("analysed"):
        # Already analysed: the segments as kept (with each one's choices),
        # their tracks read back from the files they were spilled to.
        full_segs = [
            {**seg, "track_geojson": _load_segment_geojson(seg)}
            for seg in state["segments"]
        ]
    else:
        analysed = _analyse_gps_review(ac, aircraft_id, state)
        if not isinstance(analysed, list):
            return analysed
        full_segs = analysed

    # Refreshed on every load: a confirmation may have given a matched
    # flight its track, or changed its crew.
    for seg in full_segs:
        matched_flight = (
            db.session.get(Flight, seg["matched_flight_id"])
            if seg["matched_flight_id"]
            else None
        )
        seg["matched_has_existing_track"] = bool(
            matched_flight and matched_flight.gps_track_id
        )
        seg["matched_adds_to_track"] = bool(
            matched_flight
            and adds_to_track(
                matched_flight,
                _dt.fromisoformat(seg["block_off_utc"]),
                _dt.fromisoformat(seg["block_on_utc"]),
            )
        )
        seg["matched_pic"] = _logged_pic(matched_flight) if matched_flight else None
        seg["matched_my_slot"] = (
            _my_slot(matched_flight, int(session["user_id"]))
            if matched_flight
            else None
        )
        seg["data_check_hints"] = (
            _data_check_hints(matched_flight, seg)
            if matched_flight
            and not seg.get("matched_ambiguous")
            and not seg.get("is_ground_only")
            else []
        )

    if state.get("analysed"):
        for kept, seg in zip(state["segments"], full_segs, strict=True):
            kept.update({k: v for k, v in seg.items() if k != "track_geojson"})
    else:
        tmp_dir = _gps_tmp_dir()
        state["segments"] = [_segment_for_session(s, tmp_dir) for s in full_segs]
        state["analysed"] = True
    _gps_state_save(state)

    # Get OpenAIP API key for map tiles
    tile_setting = db.session.get(AppSetting, "openaip_api_key")
    openaip_key = tile_setting.value if tile_setting and tile_setting.value else None

    return render_template(
        "gps/import_review.html",
        ctx="aircraft",
        aircraft=ac,
        upload_url=url_for("aircraft.gps_import_upload", aircraft_id=ac.id),
        confirm_all_url=url_for("aircraft.gps_import_confirm_all", aircraft_id=ac.id),
        confirm_one_url=url_for("aircraft.gps_import_confirm_one", aircraft_id=ac.id),
        split_url=url_for("aircraft.gps_import_split", aircraft_id=ac.id),
        undo_url=url_for("aircraft.gps_import_undo", aircraft_id=ac.id),
        segments=full_segs,
        skipped_empty=state.get("skipped_empty", 0),
        openaip_key=openaip_key,
        other_aircraft=state.get("other_aircraft", False),
        other_ac_make_model=state.get("other_ac_make_model", ""),
        other_ac_reg=state.get("other_ac_reg", ""),
        undo_segments=state.get("undo", {}),
        split_revision=len(state.get("cuts", [])),
        confirmed_segments=state.get("confirmed_segments", {}),
        confirmed_outcomes=_confirmed_outcomes(
            state.get("confirmed_segments", {}), full_segs
        ),
        default_role=_default_pilot_role(
            full_segs, bool(state.get("other_aircraft", False))
        ),
    )


def _data_check_hints(flight: Any, seg: dict[str, Any]) -> list[dict[str, Any]]:
    """The Data checks (services.data_checks.check_flight) between *flight*
    and the segment about to be linked to it, so the review page can say
    "Logbook: EDBK · GPS: EDRK" before it is — and offer the correction
    (opt-in, one by one; "Accept all best matches" never applies it)."""
    from datetime import datetime as _dt
    from types import SimpleNamespace

    from services.data_checks import (  # pyright: ignore[reportMissingImports]
        check_flight,
    )

    from aircraft.gps_import import _load_airports

    geojson = seg.get("track_geojson") or _load_segment_geojson(seg)
    if not geojson:
        return []
    track = SimpleNamespace(
        geojson=geojson,
        block_off_utc=_dt.fromisoformat(seg["block_off_utc"]),
        block_on_utc=_dt.fromisoformat(seg["block_on_utc"]),
    )
    return [
        {
            "key": f.key,
            "kind": f.kind,
            "logged": f.logged,
            "gps": f.gps,
            "suggestion": f.suggestion,
        }
        for f in check_flight(flight, track, _load_airports())
    ]


def _gps_import_create_segment(
    ac: Any,
    aircraft_id: int,
    seg: dict[str, Any],
    seg_idx: int,
    pilot_role: str,
    dep_icao: str,
    arr_icao: str,
    nature: str | None,
    remarks: str | None,
    batch: Any,
    file_metas: list[dict[str, Any]],
    linked_ids: list[int],
    pilot_display_name: str,
    other_aircraft: bool,
    other_ac_make_model: str,
    other_ac_reg: str,
    batch_device_id: str | None,
    confirmation: str | None = None,
) -> tuple[Any, list[int]]:
    """Create Flight + optionally PilotLogbookEntry for one GPS segment.

    Returns (entry_or_None, updated_linked_ids).
    """
    from datetime import datetime as _dt

    create_pilot_entries = pilot_role in ("pic", "dual")
    uid = int(session["user_id"])

    block_off = _dt.fromisoformat(seg["block_off_utc"])
    block_on = _dt.fromisoformat(seg["block_on_utc"])
    dep_time = block_off.time().replace(tzinfo=None)
    arr_time = block_on.time().replace(tzinfo=None)
    times = segment_times(seg)

    entry = None
    gps_track: GpsTrack | None = None

    if not other_aircraft:
        matched_id = seg.get("matched_flight_id")
        if matched_id:
            existing = db.session.get(Flight, matched_id)
            if existing and existing.aircraft_id == aircraft_id:
                # The recorded flight is authoritative (it's the paper
                # logbook): GPS only fills times it lacks, never changes
                # its times or date — see services.gps_link. A taxi before
                # or after the flight fills nothing: it isn't the flight.
                taxi = seg.get("matched_ground_role") == "taxi"
                if existing.engine_time is None and not taxi:
                    existing.engine_time = times.block_time
                if existing.flight_time is None and not taxi:
                    existing.flight_time = times.airborne_time
                gps_track = link_track(
                    existing,
                    geojson=_load_segment_geojson(seg),
                    files=sources_for_window(file_metas, block_off, block_on),
                    block_off=block_off,
                    block_on=block_on,
                    source_filename=file_metas[0]["original_filename"]
                    if len(file_metas) == 1
                    else None,
                    device_id=batch_device_id,
                    departure_icao=dep_icao,
                    arrival_icao=arr_icao,
                    taxi=taxi,
                    batch_id=batch.id,
                    confirmation=confirmation,
                )
                linked_ids.append(existing.id)
                # The logbook names the crew: the user's role is only added
                # to a free slot, never over the pilot logged on it.
                create_pilot_entries = create_pilot_entries and _role_applies(
                    existing, uid, pilot_role
                )
                # Unified model: this Flight row already covers both crew
                # slots, so setting gps_track_id above already applies to
                # whichever other pilot occupies the other slot too — no
                # separate per-pilot row left to update.
                db.session.flush()
                entry = existing
            else:
                matched_id = None

        if not matched_id:
            gps_track = GpsTrack(
                source_files=sources_for_window(file_metas, block_off, block_on)
                or None,
                source_filename=file_metas[0]["original_filename"]
                if len(file_metas) == 1
                else None,
                block_off_utc=block_off,
                block_on_utc=block_on,
                departure_icao=dep_icao,
                arrival_icao=arr_icao,
                geojson=_load_segment_geojson(seg),
            )
            db.session.add(gps_track)
            db.session.flush()
            entry = Flight(
                aircraft_id=aircraft_id,
                date=block_off.date(),
                departure_icao=dep_icao,
                arrival_icao=arr_icao,
                departure_time=dep_time,
                arrival_time=arr_time,
                takeoff_time=times.takeoff_time,
                landing_time=times.landing_time,
                flight_time=times.airborne_time,
                engine_time=times.block_time,
                landing_count=seg.get("landing_count") or 0,
                nature_of_flight=nature,
                source="gps_import",
                gps_import_batch_id=batch.id,
                block_off_utc=block_off,
                block_on_utc=block_on,
                gps_track_id=gps_track.id,
            )
            db.session.add(entry)
            db.session.flush()
            if confirmation:
                mark_new_review_track(gps_track, confirmation)

    if create_pilot_entries:
        from flights.routes import apply_pilot_identity

        if entry is None:
            # Other/external aircraft — standalone row (no airframe side).
            if gps_track is None:
                gps_track = GpsTrack(
                    source_files=sources_for_window(file_metas, block_off, block_on)
                    or None,
                    source_filename=file_metas[0]["original_filename"]
                    if len(file_metas) == 1
                    else None,
                    device_id=batch_device_id,
                    block_off_utc=block_off,
                    block_on_utc=block_on,
                    departure_icao=dep_icao,
                    arrival_icao=arr_icao,
                    geojson=_load_segment_geojson(seg),
                )
                db.session.add(gps_track)
                db.session.flush()
            entry = Flight(
                date=block_off.date(),
                other_aircraft_type=other_ac_make_model or None,
                other_aircraft_registration=other_ac_reg or None,
                departure_icao=dep_icao,
                departure_time=dep_time,
                arrival_icao=arr_icao,
                arrival_time=arr_time,
                source="gps_import",
                gps_import_batch_id=batch.id,
                gps_track_id=gps_track.id,
            )
            db.session.add(entry)
            db.session.flush()
            if confirmation:
                mark_new_review_track(gps_track, confirmation)

        # The pilot's figures come from the block time (see
        # flights.routes.pilot_time) — recorded as engine_time unless the
        # flight already has one (e.g. from its engine counters). A matched
        # flight's own airborne flight_time is never replaced by it.
        if entry.engine_time is None:
            entry.engine_time = times.block_time
        if entry.flight_time is None:
            entry.flight_time = times.airborne_time
        # GPS-derived landing count has no day/night split — treat them all
        # as day landings, same simplification the old standalone pilot
        # entry made.
        if not entry.landings_day:
            entry.landings_day = seg.get("landing_count") or 0
        if remarks:
            entry.notes = remarks
        entry_ac: Aircraft | None = None if other_aircraft else ac
        apply_pilot_identity(entry, entry_ac, uid, pilot_role)

    return entry, linked_ids


def _gps_cleanup(state: dict[str, Any]) -> None:
    """Delete tmp GPS and GeoJSON files (and the spilled state file) of a
    gps_import session state."""
    spill_path = state.get("spill_path")
    if spill_path:
        try:
            os.unlink(spill_path)
        except OSError as exc:
            current_app.logger.debug("cleanup GPS state file: %s", exc)
    for meta in state.get("files", []):
        try:
            os.unlink(meta["tmp_path"])
        except OSError as exc:
            current_app.logger.debug("cleanup GPS tmp file: %s", exc)
    for seg in state.get("segments", []):
        gj_path = seg.get("geojson_path")
        if gj_path:
            try:
                os.unlink(gj_path)
            except OSError as exc:
                current_app.logger.debug("cleanup GPS geojson tmp: %s", exc)


def _gps_confirm_segment(
    ac: Any,
    aircraft_id: int,
    state: dict[str, Any],
    seg_idx: int,
    *,
    pilot_role: str,
    dep_override: str | None,
    arr_override: str | None,
    nature: str | None,
    remarks: str | None,
    confirmation: str | None = None,
) -> tuple[Any, str]:
    """Import one GPS segment of the review (onto its matched flight, or as
    a new one) and record it as confirmed in *state*. Shared by the
    one-by-one confirmation and "accept all best matches". Returns
    (flight or None, the pilot role actually applied)."""
    segments_data: list[dict[str, Any]] = state["segments"]
    seg = segments_data[seg_idx]
    confirmed = state.get("confirmed_segments", {})
    other_aircraft: bool = state.get("other_aircraft", False)
    other_ac_make_model: str = state.get("other_ac_make_model", "")
    other_ac_reg: str = state.get("other_ac_reg", "")

    if other_aircraft and pilot_role == "none":
        pilot_role = "pic"

    _pilot_user = db.session.get(User, int(session["user_id"]))
    pilot_display_name = _pilot_user.display_name if _pilot_user else ""
    file_metas = state["files"]

    dep_icao = (dep_override or seg["departure_icao"] or "").strip().upper()[:4]
    arr_icao = (arr_override or seg["arrival_icao"] or "").strip().upper()[:4]
    if not dep_icao:
        dep_icao = "????"
    if not arr_icao:
        arr_icao = "????"

    batch_device_id: str | None = next(
        (m.get("device_id") for m in file_metas if m.get("device_id")), None
    )

    # Get or create the shared batch record for this session
    batch_id = state.get("batch_id")
    batch: AircraftGpsImportBatch | None = (
        db.session.get(AircraftGpsImportBatch, batch_id) if batch_id else None
    )
    if batch is None:
        formats = {m["format"] for m in file_metas}
        format_label = formats.pop() if len(formats) == 1 else "mixed"
        batch = AircraftGpsImportBatch(
            aircraft_id=aircraft_id,
            pilot_user_id=int(session["user_id"]) if pilot_role != "none" else None,
            source_filenames=[m["original_filename"] for m in file_metas],
            format_detected=format_label,
            segments_found=len(segments_data),
            linked_flight_entry_ids=[],
            pilot_role=pilot_role,
            other_aircraft_make_model=other_ac_make_model or None,
            other_aircraft_registration=other_ac_reg or None,
        )
        db.session.add(batch)
        db.session.flush()
        state["batch_id"] = batch.id

    linked_ids: list[int] = list(batch.linked_flight_entry_ids or [])

    entry, linked_ids = _gps_import_create_segment(
        ac=ac,
        aircraft_id=aircraft_id,
        seg=seg,
        seg_idx=seg_idx,
        pilot_role=pilot_role,
        dep_icao=dep_icao,
        arr_icao=arr_icao,
        nature=nature,
        remarks=remarks,
        batch=batch,
        file_metas=file_metas,
        linked_ids=linked_ids,
        pilot_display_name=pilot_display_name,
        other_aircraft=other_aircraft,
        other_ac_make_model=other_ac_make_model,
        other_ac_reg=other_ac_reg,
        batch_device_id=batch_device_id,
        confirmation=confirmation,
    )

    batch.linked_flight_entry_ids = linked_ids
    batch.segments_imported = (batch.segments_imported or 0) + 1
    db.session.commit()

    confirmed[str(seg_idx)] = entry.id if entry else 0
    state["confirmed_segments"] = confirmed
    _gps_state_save(state)
    return entry, pilot_role


@aircraft_bp.route(
    "/<aircraft_ref:aircraft_id>/gps-import/confirm-one", methods=["POST"]
)
@login_required
@require_role(*_PILOT_ROLES)
def gps_import_confirm_one(aircraft_id: int) -> ResponseReturnValue:
    """Confirm a single GPS segment as-is and redirect back to the review page."""
    ac = _get_aircraft_or_404(aircraft_id)
    state = _gps_state_load()
    if not state or state.get("aircraft_id") != aircraft_id:
        flash(_("Session expired — please upload your GPS files again."), "warning")
        return redirect(url_for("aircraft.gps_import_upload", aircraft_id=aircraft_id))

    _require_current_gps_review(state, request.form.get("split_revision", "0"))
    segments_data: list[dict[str, Any]] = state.get("segments", [])
    if not segments_data:
        flash(_("No segments to import."), "warning")
        return redirect(url_for("aircraft.gps_import_upload", aircraft_id=aircraft_id))

    try:
        seg_idx = int(request.form.get("seg_idx", ""))
    except (ValueError, TypeError):
        flash(_("Invalid segment index."), "danger")
        return redirect(url_for("aircraft.gps_import_review", aircraft_id=aircraft_id))

    if seg_idx < 0 or seg_idx >= len(segments_data):
        flash(_("Invalid segment index."), "danger")
        return redirect(url_for("aircraft.gps_import_review", aircraft_id=aircraft_id))

    confirmed = state.get("confirmed_segments", {})
    if str(seg_idx) in confirmed:
        flash(_("This segment has already been confirmed."), "info")
        return redirect(url_for("aircraft.gps_import_review", aircraft_id=aircraft_id))

    pilot_role = request.form.get("pilot_role", "none")

    if request.form.get("skip") == "1":
        confirmed[str(seg_idx)] = "skip"
        state["confirmed_segments"] = confirmed
        _gps_state_save(state)

        all_handled = len(confirmed) == len(segments_data)
        if all_handled:
            _gps_cleanup(state)
            session.pop("gps_import", None)
            imported = sum(1 for v in confirmed.values() if v != "skip")
            skipped_count = len(segments_data) - imported
            if imported > 0:
                flash(
                    ngettext(
                        "one flight imported successfully.",
                        "%(n)s flights imported successfully.",
                        imported,
                        n=imported,
                    ),
                    "success",
                )
            flash(
                ngettext(
                    "one segment skipped.",
                    "%(n)s segments skipped.",
                    skipped_count,
                    n=skipped_count,
                ),
                "info",
            )
            if pilot_role not in ("pic", "dual", "none"):
                pilot_role = "none"
            if imported > 0 and pilot_role in ("pic", "dual"):
                return redirect(url_for("pilots.logbook"))
            return redirect(url_for("flights.list_flights", aircraft_id=aircraft_id))

        flash(_("Segment skipped."), "info")
        return redirect(url_for("aircraft.gps_import_review", aircraft_id=aircraft_id))

    seg = segments_data[seg_idx]
    original_choice = _gps_review_choice(seg)
    confirmation = _uuid_mod.uuid4().hex

    if seg.get("ground_candidates"):
        # A ground run near (but not within the taxi window of) flights
        # that day: the one picked takes it as a taxi part; "none of these"
        # leaves it a ground entry of its own.
        picked = request.form.get("ground_flight_id", "")
        chosen = next(
            (c for c in seg["ground_candidates"] if str(c["id"]) == picked), None
        )
        seg["matched_flight_id"] = chosen["id"] if chosen else None
        seg["matched_ground_role"] = "taxi" if chosen else ""
        seg["matched_ground_when"] = chosen["when"] if chosen else ""

    if seg.get("matched_ambiguous"):
        # A fuzzy (non-exact) match picker was rendered — respect the
        # human's explicit choice instead of always taking the top-scored
        # candidate, including "none of these" (submitted as "").
        picked = request.form.get("matched_flight_id", "")
        seg["matched_flight_id"] = int(picked) if picked.strip().isdigit() else None

    _entry, pilot_role = _gps_confirm_segment(
        ac,
        aircraft_id,
        state,
        seg_idx,
        pilot_role=pilot_role,
        dep_override=request.form.get("dep_icao"),
        arr_override=request.form.get("arr_icao"),
        nature=(request.form.get("nature") or "").strip()[:100] or None,
        remarks=(request.form.get("remarks") or "").strip() or None,
        confirmation=confirmation,
    )
    fixes = request.form.getlist("data_check_fix")
    if fixes and _entry is not None and seg.get("matched_flight_id") == _entry.id:
        # The corrections ticked on the card, now that the flight has its
        # track: each checked again against it, like on the Data checks page.
        from services.data_checks import (  # pyright: ignore[reportMissingImports]
            apply_suggestion,
            find,
        )

        for key in fixes:
            finding = find(_entry, key)
            if finding is not None:
                apply_suggestion(_entry, finding)
        db.session.commit()
    _remember_review_link(state, seg_idx, _entry, confirmation, original_choice)
    _gps_state_save(state)
    confirmed = state["confirmed_segments"]

    all_confirmed = len(confirmed) == len(segments_data)

    if all_confirmed:
        _gps_cleanup(state)
        session.pop("gps_import", None)
        total = sum(1 for v in confirmed.values() if v != "skip")
        flash(
            ngettext(
                "one flight imported successfully.",
                "%(n)s flights imported successfully.",
                total,
                n=total,
            ),
            "success",
        )
        skipped_count = len(confirmed) - total
        if skipped_count:
            flash(
                ngettext(
                    "one segment skipped.",
                    "%(n)s segments skipped.",
                    skipped_count,
                    n=skipped_count,
                ),
                "info",
            )
        if pilot_role in ("pic", "dual"):
            return redirect(url_for("pilots.logbook"))
        return redirect(url_for("flights.list_flights", aircraft_id=aircraft_id))

    flash(_("Flight confirmed."), "success")
    return redirect(url_for("aircraft.gps_import_review", aircraft_id=aircraft_id))


@aircraft_bp.route(
    "/<aircraft_ref:aircraft_id>/gps-import/confirm-all", methods=["POST"]
)
@login_required
@require_role(*_PILOT_ROLES)
def gps_import_confirm_all(aircraft_id: int) -> ResponseReturnValue:
    """Confirm every segment still on the review page that has a matching
    flight — the best candidate where several were offered — as is,
    flights first, then the ground runs that go with them (a logged ground
    entry, or a taxi before/after a flight). Other ground-only segments are
    skipped; segments without any match (they'd become new flights) are
    left for a decision one by one."""
    ac = _get_aircraft_or_404(aircraft_id)
    state = _gps_state_load()
    if not state or state.get("aircraft_id") != aircraft_id:
        flash(_("Session expired — please upload your GPS files again."), "warning")
        return redirect(url_for("aircraft.gps_import_upload", aircraft_id=aircraft_id))

    _require_current_gps_review(state, request.form.get("split_revision", "0"))
    if state.pop("undo", None):
        _gps_state_save(state)
    segments_data: list[dict[str, Any]] = state.get("segments", [])
    accepted = 0
    # Flights first, then the ground runs that go with them.
    order = sorted(
        range(len(segments_data)),
        key=lambda k: bool(segments_data[k].get("is_ground_only")),
    )
    for seg_idx in order:
        seg = segments_data[seg_idx]
        confirmed = state.setdefault("confirmed_segments", {})
        if str(seg_idx) in confirmed:
            continue
        if seg.get("is_ground_only") and not seg.get("matched_ground_role"):
            confirmed[str(seg_idx)] = "skip"
            _gps_state_save(state)
            continue
        if not seg.get("matched_flight_id"):
            continue
        _gps_confirm_segment(
            ac,
            aircraft_id,
            state,
            seg_idx,
            pilot_role="none",
            dep_override=None,
            arr_override=None,
            nature=None,
            remarks=None,
        )
        accepted += 1

    confirmed = state.get("confirmed_segments", {})
    flash(
        ngettext(
            "One flight linked to its GPS track.",
            "%(n)d flights linked to their GPS tracks.",
            accepted,
            n=accepted,
        ),
        "success",
    )
    if len(confirmed) == len(segments_data):
        _gps_cleanup(state)
        session.pop("gps_import", None)
        return redirect(url_for("flights.list_flights", aircraft_id=aircraft_id))
    return redirect(url_for("aircraft.gps_import_review", aircraft_id=aircraft_id))


@aircraft_bp.route(
    "/<aircraft_ref:aircraft_id>/gps-import/prefill-segment/<int:seg_idx>",
    methods=["GET"],
)
@login_required
@require_role(*_PILOT_ROLES)
def gps_import_prefill_segment(aircraft_id: int, seg_idx: int) -> ResponseReturnValue:
    """Store a batch segment as gps_prefill then redirect to /flights/new."""
    import json as _json
    from datetime import datetime as _dt

    _get_aircraft_or_404(aircraft_id)
    state = _gps_state_load()
    if not state or state.get("aircraft_id") != aircraft_id:
        flash(_("Session expired — please upload your GPS files again."), "warning")
        return redirect(url_for("aircraft.gps_import_upload", aircraft_id=aircraft_id))

    _require_current_gps_review(state, request.args.get("split_revision", "0"))
    segments_data: list[dict[str, Any]] = state.get("segments", [])
    if seg_idx < 0 or seg_idx >= len(segments_data):
        flash(_("Invalid segment index."), "danger")
        return redirect(url_for("aircraft.gps_import_review", aircraft_id=aircraft_id))

    seg = segments_data[seg_idx]
    block_off = _dt.fromisoformat(seg["block_off_utc"])
    block_on = _dt.fromisoformat(seg["block_on_utc"])
    file_metas = state.get("files", [])
    single_filename = file_metas[0]["original_filename"] if len(file_metas) == 1 else ""
    geojson_data = _load_segment_geojson(seg)
    geojson_str = _json.dumps(geojson_data) if geojson_data else ""

    session["gps_prefill"] = {
        "filename": single_filename,
        "date": block_off.date().isoformat(),
        "departure_icao": seg.get("departure_icao") or "",
        "arrival_icao": seg.get("arrival_icao") or "",
        "departure_time": block_off.strftime("%H:%M"),
        "arrival_time": block_on.strftime("%H:%M"),
        "flight_time_h": str(seg.get("flight_time_rounded_h") or 0),
        "block_off_utc": block_off.isoformat(),
        "block_on_utc": block_on.isoformat(),
        "geojson": geojson_str,
        "landing_count": seg.get("landing_count") or 0,
    }
    session.modified = True

    return redirect(
        url_for(
            "flights.log_flight",
            aircraft_id=aircraft_id,
            gps_review_return=aircraft_id,
            gps_seg=seg_idx,
        )
    )


@aircraft_bp.route("/<aircraft_ref:aircraft_id>/gps-logs.zip")
@login_required
def download_gps_logs(aircraft_id: int) -> ResponseReturnValue:
    """Every original GPS file kept for this aircraft, as one zip: its own
    archive folder plus the files its flights' tracks link to (e.g. ones
    attached from a pilot's flight form, kept in that pilot's folder)."""
    from services.gps_archive import (  # pyright: ignore[reportMissingImports]
        iter_archive_files,
        send_archive_zip,
    )

    ac = _get_aircraft_or_404(aircraft_id)
    folder = _upload_folder()
    files = iter_archive_files(
        folder, archive_relpath(_gps_archive_dir(ac, False), folder)
    )
    files += [
        f
        for t in GpsTrack.query.join(Flight, Flight.gps_track_id == GpsTrack.id)
        .filter(Flight.aircraft_id == ac.id, GpsTrack.source_files.isnot(None))
        .all()
        for f in t.source_files or []
    ]
    safe_reg = ac.registration.replace("/", "-").replace(" ", "-").upper()
    response = send_archive_zip(folder, files, f"{safe_reg}-gps-logs.zip")
    if response is None:
        flash(_("No original GPS files are kept for this aircraft yet."), "info")
        return redirect(url_for("aircraft.gps_import_history", aircraft_id=ac.id))
    return response


@aircraft_bp.route("/<aircraft_ref:aircraft_id>/gps-import/history", methods=["GET"])
@login_required
@require_role(*_PILOT_ROLES)
def gps_import_history(aircraft_id: int) -> ResponseReturnValue:
    ac = _get_aircraft_or_404(aircraft_id)
    batches = (
        AircraftGpsImportBatch.query.filter_by(aircraft_id=aircraft_id)
        .order_by(AircraftGpsImportBatch.imported_at.desc())
        .all()
    )
    return render_template(
        "aircraft/gps_import_history.html", aircraft=ac, batches=batches
    )


@aircraft_bp.route(
    "/<aircraft_ref:aircraft_id>/gps-import/<int:batch_id>/rollback", methods=["POST"]
)
@login_required
@require_role(*_OWNER_ROLES)
def gps_import_rollback(aircraft_id: int, batch_id: int) -> ResponseReturnValue:
    _get_aircraft_or_404(aircraft_id)
    batch = db.session.get(AircraftGpsImportBatch, batch_id)
    if not batch or batch.aircraft_id != aircraft_id:
        abort(404)

    # Flights created by this batch — delete them entirely. Unified model:
    # this already covers what used to be a separate PilotLogbookEntry
    # deletion pass (gps_batch_id and gps_import_batch_id were merged into
    # one column on the unified row). A flight another pilot has in their
    # logbook is detached from the aircraft instead of deleted
    # (flights/crew_removal.py).
    actor_id = session.get("user_id")
    removal_args = {
        "tenant_id": _tenant_id(),
        "user_id": actor_id,
        "upload_folder": current_app.config.get("UPLOAD_FOLDER", "/data/uploads"),
        "reason": "import_undone",
    }
    kept = 0
    for fe in Flight.query.filter_by(gps_import_batch_id=batch.id).all():
        if not fe.other_linked_user_ids(actor_id):
            # Deleted below: its track's files go to the trash with it.
            for removal in remove_whole_track(fe, **removal_args):
                removal.flight_id = None
        kept += not remove_from_aircraft_log(fe, actor_id)

    # Flights that were pre-existing but got a GPS track linked: only the
    # parts this batch added come off their track (services.gps_removal).
    linked_ids = batch.linked_flight_entry_ids or []
    for fe in Flight.query.filter(Flight.id.in_(linked_ids)).all():
        remove_batch_parts(fe, batch.id, **removal_args)

    db.session.delete(batch)
    db.session.commit()
    flash(
        ngettext(
            "Import undone: the flights it created are deleted and the GPS "
            "tracks it added removed. Their files are kept for one day in the "
            "removed GPS files.",
            "Import undone: the flights it created are deleted and the GPS "
            "tracks it added removed. Their files are kept for %(n)s days in "
            "the removed GPS files.",
            TRASH_DAYS,
            n=TRASH_DAYS,
        ),
        "success",
    )
    flash_kept_in_pilot_logbooks(kept)
    return redirect(url_for("aircraft.gps_import_history", aircraft_id=aircraft_id))


@aircraft_bp.route(
    "/<aircraft_ref:aircraft_id>/flights/<int:flight_id>", methods=["GET"]
)
@login_required
@require_role(*_PILOT_ROLES)
def flight_detail(aircraft_id: int, flight_id: int) -> ResponseReturnValue:
    ac = _get_aircraft_or_404(aircraft_id)
    entry = db.session.get(Flight, flight_id)
    if not entry or entry.aircraft_id != aircraft_id:
        abort(404)

    # Unified model: every pilot-log field now lives on `entry` itself — no
    # separate PilotLogbookEntry to fetch.
    tile_setting = db.session.get(AppSetting, "openaip_api_key")
    openaip_key = tile_setting.value if tile_setting and tile_setting.value else None

    from flights.routes import gps_file_context

    return render_template(
        "aircraft/flight_detail.html",
        aircraft=ac,
        entry=entry,
        pilot_entry=None,
        openaip_key=openaip_key,
        **gps_file_context(entry),
    )


@aircraft_bp.route("/<aircraft_ref:aircraft_id>/tracks", methods=["GET"])
@login_required
@require_role(*_PILOT_ROLES)
def flight_tracks(aircraft_id: int) -> ResponseReturnValue:
    from flask import url_for as _url_for

    ac = _get_aircraft_or_404(aircraft_id)
    entries_with_tracks = (
        Flight.query.filter_by(aircraft_id=aircraft_id)
        .filter(Flight.gps_track_id.isnot(None))
        .options(selectinload(Flight.gps_track))  # type: ignore[arg-type]
        .order_by(Flight.date.asc())
        .all()
    )
    track_rows = [
        {
            "date": str(e.date),
            "dep": e.departure_icao,
            "arr": e.arrival_icao,
            "time_str": f"{e.flight_time} h" if e.flight_time is not None else "",
            "view_url": _url_for(
                "aircraft.flight_detail",
                aircraft_id=aircraft_id,
                flight_id=e.id,
            ),
            "geojson": overview_geojson(e.gps_track),
        }
        for e in in_flight_order(entries_with_tracks)
    ]

    tile_setting = db.session.get(AppSetting, "openaip_api_key")
    openaip_key = tile_setting.value if tile_setting and tile_setting.value else None

    return render_template(
        "aircraft/flight_tracks.html",
        aircraft=ac,
        track_rows=track_rows,
        openaip_key=openaip_key,
    )


@aircraft_bp.route("/<aircraft_ref:aircraft_id>/tracks/animation.gif")
@login_required
@require_role(*_PILOT_ROLES)
def flight_tracks_gif(aircraft_id: int) -> ResponseReturnValue:
    from services.track_camera import camera_for_rows
    from services.tracks_gif_cache import (  # pyright: ignore[reportMissingImports]
        cached_gif,
    )
    from utils import (  # pyright: ignore[reportMissingImports]
        render_tracks_gif,
        sort_tracks_oldest_first,
    )

    ac = _get_aircraft_or_404(aircraft_id)
    entries = (
        Flight.query.filter_by(aircraft_id=aircraft_id)
        .filter(Flight.gps_track_id.isnot(None))
        .options(selectinload(Flight.gps_track))  # type: ignore[arg-type]
        .all()
    )
    track_rows = sort_tracks_oldest_first(
        [
            {
                "date": str(e.date),
                "dep": e.departure_icao or "",
                "arr": e.arrival_icao or "",
                "geojson": overview_geojson(e.gps_track),
            }
            for e in in_flight_order(entries)
        ]
    )
    tile_s = db.session.get(AppSetting, "openaip_api_key")
    portrait = request.args.get("orientation") == "portrait"
    hires = request.args.get("quality") == "hires"
    base_w, base_h = (480, 800) if portrait else (800, 480)
    mul = 2 if hires else 1
    canvas_w, canvas_h = base_w * mul, base_h * mul
    openaip_key = tile_s.value if tile_s and tile_s.value else None
    owner = f"aircraft-{ac.id}"
    refresh = request.args.get("refresh") == "1"
    gif_bytes = cached_gif(
        current_app.config.get("UPLOAD_FOLDER", "/data/uploads"),
        owner,
        f"{'portrait' if portrait else 'landscape'}-{'hires' if hires else 'std'}",
        track_rows,
        {"openaip_key": openaip_key},
        refresh=refresh,
        render=lambda resume: render_tracks_gif(
            track_rows,
            _openaip_key=openaip_key,
            canvas_w=canvas_w,
            canvas_h=canvas_h,
            high_res=hires,
            camera=camera_for_rows(track_rows, owner, refresh=refresh),
            resume=resume,
        ),
    )
    orient_sfx = "-portrait" if portrait else ""
    qual_sfx = "-hires" if hires else ""
    suffix = orient_sfx + qual_sfx
    filename = f"{ac.registration.lower().replace('-', '')}_tracks{suffix}.gif"
    from flask import Response  # pyright: ignore[reportMissingImports]

    return Response(
        gif_bytes,
        mimetype="image/gif",
        headers={"Content-Disposition": attachment_disposition(filename)},
    )


# ── Aircraft photos ───────────────────────────────────────────────────────────

# Photos are cleaned and re-encoded as JPEG (services.images): no HEIC decoder.
_PHOTO_EXTS = {".jpg", ".jpeg", ".png", ".webp"}


def _photo_folder(app: Any, tenant_slug: str, safe_reg: str) -> str:
    folder = app.config.get("UPLOAD_FOLDER", "/data/uploads")
    return os.path.join(folder, tenant_slug, safe_reg, "photos")


_PHOTO_THUMB_MAX_SIZE = (
    800  # px, long edge — see thumb_path_for()/_generate_photo_thumbnail
)


def thumb_path_for(relpath: str) -> str:
    """Map a photo's stored relpath to its thumbnail's -- same directory's
    thumbs/ subfolder, always .jpg regardless of the original's format.
    A pure path computation (no filesystem access) so both the upload
    path and serve_photo_thumb derive the same location from one place."""
    photo_dir, fname = os.path.split(relpath)
    base = os.path.splitext(fname)[0]
    return os.path.join(photo_dir, "thumbs", base + ".jpg").replace("\\", "/")


def _generate_photo_thumbnail(original_path: str, thumb_path: str) -> None:
    """Best-effort resized-JPEG thumbnail next to an already-saved photo.

    Every failure (corrupt upload, exotic format Pillow can't decode, disk
    error) is swallowed: serve_photo_thumb falls back to the full original
    whenever no thumbnail file exists, so a thumbnail-generation problem
    degrades to "not optimized yet" rather than blocking the upload or
    breaking the photo's display.
    """
    try:
        from PIL import (  # pyright: ignore[reportMissingImports]
            Image,
            ImageOps,
        )

        with Image.open(original_path) as img_file:
            upright = ImageOps.exif_transpose(img_file) or img_file
            rgb = upright if upright.mode in ("RGB", "L") else upright.convert("RGB")
            rgb.thumbnail(
                (_PHOTO_THUMB_MAX_SIZE, _PHOTO_THUMB_MAX_SIZE),
                Image.Resampling.LANCZOS,
            )
            os.makedirs(os.path.dirname(thumb_path), exist_ok=True)
            rgb.save(thumb_path, "JPEG", quality=85, optimize=True)
    except Exception:
        log.warning(
            "Photo thumbnail generation failed for %s", original_path, exc_info=True
        )


def _save_photo_file(
    file: Any,
    tenant_slug: str,
    safe_reg: str,
    sort_order: int,
) -> tuple[str, str]:
    """Save a cleaned photo (services.images: orientation applied, JPEG
    without EXIF/GPS) to the canonical path; return (relpath,
    original_filename). Raises services.images.PhotoError for an invalid one."""
    from services.images import clean_photo

    original = secure_filename(file.filename or "photo.jpg")
    data = clean_photo(file)
    short_id = _uuid_mod.uuid4().hex[:6]
    fname = f"{sort_order:02d}-{short_id}.jpg"
    folder = current_app.config.get("UPLOAD_FOLDER", "/data/uploads")
    dest_dir = os.path.join(folder, tenant_slug, safe_reg, "photos")
    os.makedirs(dest_dir, exist_ok=True)
    dest_path = os.path.join(dest_dir, fname)
    with open(dest_path, "wb") as fh:
        fh.write(data)
    relpath = os.path.join(tenant_slug, safe_reg, "photos", fname).replace("\\", "/")
    _generate_photo_thumbnail(dest_path, os.path.join(folder, thumb_path_for(relpath)))
    return relpath, original


def _trash_one_file(folder: str, relpath: str) -> None:
    src = os.path.join(folder, relpath)
    if not os.path.exists(src):
        return
    try:
        trash_dir = os.path.join(folder, "_trash")
        os.makedirs(trash_dir, exist_ok=True)
        base = os.path.basename(relpath)
        dest = os.path.join(trash_dir, base)
        if os.path.exists(dest):
            stem, ext = os.path.splitext(base)
            dest = os.path.join(trash_dir, f"{stem}_{_uuid_mod.uuid4().hex[:6]}{ext}")
        os.rename(src, dest)
    except OSError:
        current_app.logger.debug("Could not trash photo: %s", relpath)


def _trash_photo_file(filename: str) -> None:
    """Move a photo file, and its thumbnail if one exists, to _trash/ (same
    pattern as document deletion)."""
    folder = current_app.config.get("UPLOAD_FOLDER", "/data/uploads")
    _trash_one_file(folder, filename)
    _trash_one_file(folder, thumb_path_for(filename))


def _renumber_photos(photos: list[Any], tenant_slug: str, safe_reg: str) -> None:
    """Assign sort_order 1..N, renaming files on disk to keep the numeric prefix."""
    folder = current_app.config.get("UPLOAD_FOLDER", "/data/uploads")
    for new_order, photo in enumerate(photos, start=1):
        if photo.sort_order != new_order:
            old_full = os.path.join(folder, photo.filename)
            old_fname = os.path.basename(photo.filename)
            suffix = old_fname[
                2:
            ]  # strip old "NN" prefix (e.g. "01-abc.jpg" → "-abc.jpg")
            new_fname = f"{new_order:02d}{suffix}"
            new_full = os.path.join(folder, tenant_slug, safe_reg, "photos", new_fname)
            if os.path.exists(old_full):
                try:
                    os.rename(old_full, new_full)
                except OSError:
                    current_app.logger.debug(
                        "Could not renumber photo: %s", photo.filename
                    )
                    new_fname = old_fname  # keep old name if rename fails
            new_rel = f"{tenant_slug}/{safe_reg}/photos/{new_fname}"
            # Keep the thumbnail's name in sync so it's still found by
            # thumb_path_for(new filename) after the rename above — without
            # this, every reordered photo would silently fall back to
            # serving its full-size original until next re-uploaded.
            old_thumb_full = os.path.join(folder, thumb_path_for(photo.filename))
            new_thumb_full = os.path.join(folder, thumb_path_for(new_rel))
            if new_fname != old_fname and os.path.exists(old_thumb_full):
                try:
                    os.makedirs(os.path.dirname(new_thumb_full), exist_ok=True)
                    os.rename(old_thumb_full, new_thumb_full)
                except OSError:
                    current_app.logger.debug(
                        "Could not renumber photo thumbnail: %s", photo.filename
                    )
            photo.filename = new_rel
            photo.sort_order = new_order


@aircraft_bp.route("/<aircraft_ref:aircraft_id>/photos/upload", methods=["POST"])
@login_required
@require_role(*_OWNER_ROLES)
def upload_photo(aircraft_id: int) -> ResponseReturnValue:
    from documents.routes import (  # pyright: ignore[reportMissingImports]
        _ensure_tenant_slug,
        _get_tenant,
    )
    from services.images import PhotoError

    ac = _get_aircraft_or_404(aircraft_id)
    tenant = _get_tenant()

    files = request.files.getlist("photos")
    if not files or all(f.filename == "" for f in files):
        flash(_("No files selected."), "warning")
        return redirect(url_for("aircraft.detail", aircraft_id=ac.id))

    tenant_slug = _ensure_tenant_slug(tenant)
    safe_reg = ac.registration.replace("/", "-").replace(" ", "-").upper()
    next_order = (
        db.session.query(db.func.max(AircraftPhoto.sort_order))
        .filter_by(aircraft_id=ac.id)
        .scalar()
        or 0
    ) + 1

    uploaded = 0
    for f in files:
        if not f.filename:
            continue
        ext = os.path.splitext(secure_filename(f.filename))[1].lower()
        if ext not in _PHOTO_EXTS:
            flash(
                _(
                    "%(name)s: unsupported format (use JPEG, PNG or WEBP).",
                    name=f.filename,
                ),
                "warning",
            )
            continue
        try:
            relpath, original = _save_photo_file(f, tenant_slug, safe_reg, next_order)
        except PhotoError as exc:
            flash(_("%(name)s: %(error)s", name=f.filename, error=exc), "warning")
            continue
        photo = AircraftPhoto(
            aircraft_id=ac.id,
            filename=relpath,
            original_filename=original,
            sort_order=next_order,
            uploaded_by_user_id=session.get("user_id"),
        )
        db.session.add(photo)
        next_order += 1
        uploaded += 1

    if uploaded:
        db.session.commit()
        flash(
            ngettext(
                "one photo uploaded.", "%(n)s photos uploaded.", uploaded, n=uploaded
            ),
            "success",
        )
    return redirect(url_for("aircraft.detail", aircraft_id=ac.id))


@aircraft_bp.route("/<aircraft_ref:aircraft_id>/photos/<int:photo_id>/img")
@login_required
def serve_photo(aircraft_id: int, photo_id: int) -> ResponseReturnValue:
    from services.safe_paths import send_inside

    ac = _get_aircraft_or_404(aircraft_id)
    photo = db.session.get(AircraftPhoto, photo_id)
    if not photo or photo.aircraft_id != ac.id:
        abort(404)
    folder = current_app.config.get("UPLOAD_FOLDER", "/data/uploads")
    # An unchanged photo can become inaccessible after logout or a grant is
    # revoked, so it is never served from cache without asking: the browser
    # revalidates (ETag), and every revisit passes the authorization checks
    # above before Werkzeug can answer 304. See init._REVALIDATED_PRIVATE_ENDPOINTS.
    response = send_inside(folder, photo.filename, max_age=None)
    response.headers["Cache-Control"] = "private, no-cache"
    return response


@aircraft_bp.route("/<aircraft_ref:aircraft_id>/photos/<int:photo_id>/thumb")
@login_required
def serve_photo_thumb(aircraft_id: int, photo_id: int) -> ResponseReturnValue:
    """Resized-JPEG version of serve_photo for the small display contexts
    (dashboard fleet row, single-aircraft cover, photo gallery grid) that
    never need the full original — see _generate_photo_thumbnail. Falls
    back to serving the original when no thumbnail file exists yet (a
    photo uploaded before this existed, or thumbnail generation failed at
    upload time), so every photo still displays either way."""
    from services.safe_paths import resolve_inside, send_inside

    ac = _get_aircraft_or_404(aircraft_id)
    photo = db.session.get(AircraftPhoto, photo_id)
    if not photo or photo.aircraft_id != ac.id:
        abort(404)
    folder = current_app.config.get("UPLOAD_FOLDER", "/data/uploads")
    thumb_relpath = thumb_path_for(photo.filename)
    thumb = resolve_inside(folder, thumb_relpath)
    if thumb is None or not os.path.isfile(thumb):
        thumb_relpath = photo.filename
    response = send_inside(folder, thumb_relpath, max_age=None)
    response.headers["Cache-Control"] = "private, no-cache"  # as serve_photo
    return response


@aircraft_bp.route(
    "/<aircraft_ref:aircraft_id>/photos/<int:photo_id>/delete", methods=["POST"]
)
@login_required
@require_role(*_OWNER_ROLES)
def delete_photo(aircraft_id: int, photo_id: int) -> ResponseReturnValue:
    from documents.routes import _get_tenant  # pyright: ignore[reportMissingImports]

    ac = _get_aircraft_or_404(aircraft_id)
    photo = db.session.get(AircraftPhoto, photo_id)
    if not photo or photo.aircraft_id != ac.id:
        abort(404)

    _trash_photo_file(photo.filename)
    db.session.delete(photo)
    db.session.flush()

    # Renumber remaining photos
    remaining = (
        AircraftPhoto.query.filter_by(aircraft_id=ac.id)
        .order_by(AircraftPhoto.sort_order)
        .all()
    )
    tenant = _get_tenant()
    tenant_slug = tenant.slug or ""
    safe_reg = ac.registration.replace("/", "-").replace(" ", "-").upper()
    _renumber_photos(remaining, tenant_slug, safe_reg)
    db.session.commit()
    flash(_("Photo deleted."), "success")
    return redirect(url_for("aircraft.detail", aircraft_id=ac.id))


@aircraft_bp.route("/<aircraft_ref:aircraft_id>/photos/reorder", methods=["POST"])
@login_required
@require_role(*_OWNER_ROLES)
def reorder_photos(aircraft_id: int) -> ResponseReturnValue:
    from documents.routes import _get_tenant  # pyright: ignore[reportMissingImports]

    ac = _get_aircraft_or_404(aircraft_id)

    ordered_ids: list[int] = []
    try:
        ordered_ids = [int(i) for i in request.form.getlist("photo_order[]")]
    except (ValueError, TypeError):
        return abort(400)

    photos_by_id = {
        p.id: p for p in AircraftPhoto.query.filter_by(aircraft_id=ac.id).all()
    }
    if set(ordered_ids) != set(photos_by_id):
        abort(400)

    ordered_photos = [photos_by_id[pid] for pid in ordered_ids]
    tenant = _get_tenant()
    tenant_slug = tenant.slug or ""
    safe_reg = ac.registration.replace("/", "-").replace(" ", "-").upper()
    _renumber_photos(ordered_photos, tenant_slug, safe_reg)
    db.session.commit()
    return "", 204
