import contextlib
import decimal
import hashlib
import json as _json
import mimetypes
import os
import uuid
from datetime import (
    UTC,
)
from datetime import (
    date as _date,
)
from datetime import (
    datetime as _datetime,
)
from datetime import (
    time as _time,
)
from datetime import (
    timedelta as _timedelta,
)
from typing import Any

from extensions import _rate_limiting_disabled  # pyright: ignore[reportMissingImports]
from extensions import limiter as _limiter
from flask import (  # pyright: ignore[reportMissingImports]
    Blueprint,
    Response,
    abort,
    current_app,
    flash,
    jsonify,
    redirect,
    render_template,
    request,
    session,
    url_for,
)
from flask.typing import ResponseReturnValue  # pyright: ignore[reportMissingImports]
from flask_babel import gettext as _  # pyright: ignore[reportMissingImports]
from flask_babel import ngettext  # pyright: ignore[reportMissingImports]
from models import (
    Aircraft,
    AppSetting,
    Component,
    CorrectionStatus,
    CrewInviteKind,
    CrewInviteStatus,
    CrewRole,
    CrewSlot,
    Document,
    Flight,
    FlightCorrectionSuggestion,
    FlightCrewInvite,
    GpsFileRemoval,
    GpsTrack,
    Reservation,
    ReservationStatus,
    Role,
    User,
    db,
)  # pyright: ignore[reportMissingImports]
from pilots.personal_minimums import (  # pyright: ignore[reportMissingImports]
    get_active_revision,
    recency_breaches,
)
from pwa import pending  # pyright: ignore[reportMissingImports]
from services.authorization import (  # pyright: ignore[reportMissingImports]
    AuthorizationService,
)
from services.upload_layout import (  # pyright: ignore[reportMissingImports]
    IMPORT_TMP_DIRNAME,
)
from sqlalchemy import case, func, or_  # pyright: ignore[reportMissingImports]
from utils import (
    SHOW_ALL_LIMIT,
    accessible_aircraft,
    activity,
    attachment_disposition,
    capped_rows,
    current_membership,
    current_user_role,
    db_id,
    list_index,
    login_required,
    require_pilot_access,
    require_role,
    tenant_pilots,
    user_can_access_aircraft,
)  # pyright: ignore[reportMissingImports]
from werkzeug.utils import secure_filename

from flights import grid  # pyright: ignore[reportMissingImports]
from flights.crew_invites import (  # pyright: ignore[reportMissingImports]
    accept_invite,
    claim_option,
    create_claim,
    decline_invite,
    notify_claim_answered,
    notify_claim_created,
    notify_invite_answered,
    notify_invites,
    own_slot,
    pending_invites_for_flight,
    requested_invites,
    sync_crew_invites,
)
from flights.crew_removal import (  # pyright: ignore[reportMissingImports]
    delete_flight_row,
    flash_kept_in_pilot_logbooks,
    remove_from_aircraft_log,
    unlink_user,
)
from flights.form_parsing import (  # pyright: ignore[reportMissingImports]
    apply_flight_fields,
    flight_is_lenient,
    parse_flight_fields,
)
from flights.list_view import (  # pyright: ignore[reportMissingImports]
    DEFAULT_PAGE_SIZE,
    PAGE_SIZES,
    logbook_context,
    logbook_order,
    logbook_pagination,
    logbook_return_url,
    logbook_sort_columns,
)
from flights.shared_flight import (  # pyright: ignore[reportMissingImports]
    FIELD_SPECS,
    apply_personal_fields,
    apply_suggestion,
    build_suggestion,
    can_edit_shared,
    current_values,
    field_label,
    notify_shared_changes,
    notify_suggestion_created,
    notify_suggestion_rejected,
    pending_suggestions_by,
    personal_function_hours,
    protect_other_pilots,
    reject_suggestion,
    restore_other_pilots,
    shared_editor_ids,
    shared_snapshot,
    suggestable_fields,
)

flights_bp = Blueprint("flights", __name__)

# Counter/fuel photos are cleaned and re-encoded as JPEG (services.images):
# GIF and HEIC can't be decoded without extra dependencies, so they're refused.
_ALLOWED_PHOTO_EXTS = {".jpg", ".jpeg", ".png", ".webp"}
_FUEL_UNITS = ["L", "gal"]
_NATURE_SUGGESTIONS = [
    "Local flight",
    "Navigation",
    "Cross-country",
    "Training",
    "IFR practice",
    "Night flight",
    "Touch-and-go",
    "Ferry flight",
    "Air test",
    "Sightseeing",
]

_HOUR_MILESTONES = [100, 500, 1000, 2000, 5000]


def _skipped_rows_summary(result: Any) -> list[str]:
    """The sentences of a logbook import summary (airframe or pilot) about
    rows left out — only those with something to report, each pluralised
    on its own count."""
    parts = []
    if result.subtotals:
        parts.append(
            ngettext(
                "One subtotal row skipped.",
                "%(n)d subtotal rows skipped.",
                result.subtotals,
                n=result.subtotals,
            )
        )
    if result.skipped:
        parts.append(
            ngettext(
                "One row could not be parsed.",
                "%(n)d rows could not be parsed.",
                len(result.skipped),
                n=len(result.skipped),
            )
        )
    return parts


def _openaip_key() -> str | None:
    s = db.session.get(AppSetting, "openaip_api_key")
    return s.value if s and s.value else None


def _tenant_id() -> int:
    tu = current_membership()
    if not tu:
        abort(403)
    return int(tu.tenant_id)


def _check_flight_hour_milestone(fe: Flight) -> None:
    """Set a one-shot session flag when total fleet hours cross a milestone."""
    this_flight = float(fe.flight_time or 0)
    if this_flight <= 0:
        return
    tid = _tenant_id()
    aircraft_ids = [a.id for a in accessible_aircraft(tid).all()]
    new_total = float(
        db.session.query(func.sum(Flight.flight_time))
        .filter(Flight.aircraft_id.in_(aircraft_ids))
        .scalar()
        or 0
    )
    old_total = new_total - this_flight
    for milestone in _HOUR_MILESTONES:
        if old_total < milestone <= new_total:
            session["milestone_hours"] = milestone
            flash(
                _(
                    "🎉 You just crossed %(hours)s flight hours!",
                    hours=milestone,
                ),
                "info",
            )
            break


def _get_aircraft_or_404(aircraft_id: int) -> Aircraft:
    ac = db.session.get(Aircraft, aircraft_id)
    if (
        not ac
        or ac.tenant_id != _tenant_id()
        or not user_can_access_aircraft(aircraft_id)
    ):
        abort(404)
    return ac


def _get_flight_or_404(flight_id: int) -> Flight:
    """Fetch a Flight row the signed-in user may open.

    A flight on a managed aircraft needs that aircraft in this tenant and
    either a grant on it or a seat on the flight (a pilot who lost the grant
    still reaches their own flight). A standalone row (aircraft_id NULL, no
    tenant to check) is open to its pic/second-crew occupant only."""
    fe = db.session.get(Flight, flight_id)
    if not fe:
        abort(404)
    uid = session.get("user_id")
    on_board = uid is not None and uid in (fe.pic_user_id, fe.second_crew_user_id)
    if fe.aircraft_id is not None:
        ac = db.session.get(Aircraft, fe.aircraft_id)
        if not ac or ac.tenant_id != _tenant_id():
            abort(404)
        if not on_board and not user_can_access_aircraft(ac.id):
            abort(404)
    elif not on_board:
        abort(404)
    return fe


# Photo fields of a flight (form field = Flight column) → file name label.
_PHOTO_SLOTS: dict[str, str] = {
    "flight_counter_photo": "flight",
    "engine_counter_photo": "engine",
    "fuel_photo": "fuel",
    "flight_counter_photo_preflight": "flight_preflight",
    "engine_counter_photo_preflight": "engine_preflight",
}


def _save_upload(file: Any, flight_id: int, label: str) -> str | None:
    """Store a counter/fuel photo cleaned (services.images): orientation
    applied, re-encoded as JPEG without EXIF/GPS or other metadata. A file of
    another type, or one that isn't a valid photo, is refused with a message
    and None is returned."""
    from services.images import PhotoError, clean_photo

    # secure_filename() raises TypeError on None — file.filename is None
    # (not just "") when a multipart part omits the filename= attribute.
    name = file.filename or ""
    ext = os.path.splitext(secure_filename(name))[1].lower()
    try:
        if ext not in _ALLOWED_PHOTO_EXTS:
            raise PhotoError(_("Upload a JPEG, PNG or WebP photo."))
        data = clean_photo(file)
    except PhotoError as exc:
        flash(_("%(name)s: %(error)s", name=name, error=exc), "warning")
        return None
    stored = f"flight_{flight_id}_{label}_{uuid.uuid4().hex[:8]}.jpg"
    folder = current_app.config.get("UPLOAD_FOLDER", "/data/uploads")
    os.makedirs(folder, exist_ok=True)
    with open(os.path.join(folder, stored), "wb") as fh:
        fh.write(data)
    return stored


@flights_bp.route("/flights/photo-hints", methods=["POST"])
@login_required
@require_pilot_access
@_limiter.limit("60 per minute", exempt_when=_rate_limiting_disabled)
def photo_hints() -> ResponseReturnValue:
    """What a chosen counter/fuel photo suggests for the form — when it was
    taken (UTC) and the airfield it was taken at — read and discarded, never
    stored (services.photo_hints). The form offers them; nothing is filled in
    by itself."""
    from services.images import MAX_PHOTO_BYTES
    from services.photo_hints import read_hints

    upload = request.files.get("photo")
    if upload is None or not upload.filename:
        abort(400)
    offset = request.form.get("offset", type=int)
    if offset is not None and not -14 * 60 <= offset <= 14 * 60:
        offset = None
    data = upload.stream.read(MAX_PHOTO_BYTES + 1)
    hints = read_hints(data, upload.filename, offset)
    counter = _read_counter_photo(data, upload.filename)
    if counter is not None:
        hints["counter"] = counter
    response = jsonify(hints)
    response.headers["Cache-Control"] = "private, no-store"
    return response


# A counter photo's slot on the flight form: (counter, the field it fills).
_COUNTER_PHOTO_FIELDS = {
    "flight_counter_photo": ("flight", "flight_time_counter_end"),
    "engine_counter_photo": ("engine", "engine_time_counter_end"),
    "flight_counter_photo_preflight": ("flight", "flight_time_counter_start"),
    "engine_counter_photo_preflight": ("engine", "engine_time_counter_start"),
}


def _read_counter_photo(data: bytes, filename: str) -> dict[str, Any] | None:
    """What a counter photo reads (#641), by the optional logbook reader:
    {"field", "value"}, or None (not a counter photo, no reader, an aircraft
    the user can't log for, or nothing read). The aircraft's last recorded
    reading, or the start value already typed for an after-flight photo,
    tells the reader what to expect."""
    import io

    from services import logbook_reader
    from services.images import PhotoError, clean_photo
    from werkzeug.datastructures import FileStorage

    slot = _COUNTER_PHOTO_FIELDS.get(request.form.get("slot", ""))
    aircraft_id = request.form.get("aircraft_id", type=db_id)
    if slot is None or aircraft_id is None or logbook_reader.reader_url() is None:
        return None
    if not user_can_access_aircraft(aircraft_id):
        return None
    kind, field = slot
    previous = request.form.get("previous", type=float)
    if previous is None or not 0 <= previous < 10_000_000:
        previous = logbook_reader.last_counter(aircraft_id, kind)
    try:
        jpeg = clean_photo(FileStorage(io.BytesIO(data), filename))
    except PhotoError:
        return None
    value = logbook_reader.read_counter(jpeg, kind, previous)
    return None if value is None else {"field": field, "value": value}


def _delete_upload(filename: str | None) -> None:
    if not filename:
        return
    folder = current_app.config.get("UPLOAD_FOLDER", "/data/uploads")
    try:
        os.remove(os.path.join(folder, filename))
    except OSError:
        current_app.logger.debug(
            "Could not delete upload %s (already absent?)", filename
        )


def _nature_suggestions(aircraft_id: int) -> list[str]:
    used = [
        row[0]
        for row in db.session.query(Flight.nature_of_flight)
        .filter_by(aircraft_id=aircraft_id)
        .filter(Flight.nature_of_flight.isnot(None))
        .distinct()
        .all()
    ]
    return _NATURE_SUGGESTIONS + [n for n in used if n not in _NATURE_SUGGESTIONS]


def _archive_flight_form_upload(data: bytes, filename: str) -> str:
    """Keep a flight form's GPS upload in the current user's own archive;
    returns the stored file's name (unique within that folder)."""
    from services.gps_archive import (  # pyright: ignore[reportMissingImports]
        archive_gps_file,
        pilot_archive_parts,
    )

    folder = current_app.config.get("UPLOAD_FOLDER", "/data/uploads")
    dest = os.path.join(folder, *pilot_archive_parts(int(session["user_id"])))
    return os.path.basename(archive_gps_file(data, filename, dest))


def _gps_source_file(archive_name: str | None) -> str | None:
    """The kept file a flight form's GPS track links to: *archive_name*
    (from the form) only if it's a file in the current user's own archive."""
    from services.gps_archive import (  # pyright: ignore[reportMissingImports]
        resolve_pilot_archive_name,
    )

    return resolve_pilot_archive_name(
        current_app.config.get("UPLOAD_FOLDER", "/data/uploads"),
        int(session["user_id"]),
        archive_name,
    )


_GPS_UPLOAD_MAX_BYTES = 20 * 1024 * 1024


def _parse_gps_upload(file: Any) -> dict[str, Any] | None:
    """Parse a single GPS file. Returns autofill dict or None."""
    try:
        from aircraft.gps_import import (  # pyright: ignore[reportMissingImports]
            detect_segments,
            is_gps_upload_name,
            merge_and_sort,
            parse_gps_file,
        )
    except ImportError:
        return None
    filename = secure_filename(file.filename or "")
    if not is_gps_upload_name(filename):
        return None
    # The same per-file cap as the aircraft and pilot GPS imports: the GPX
    # and KML readers build the whole document in memory, roughly 15 times
    # the file's size, so a larger file is neither parsed nor archived.
    data = file.read(_GPS_UPLOAD_MAX_BYTES + 1)
    if len(data) > _GPS_UPLOAD_MAX_BYTES:
        return None
    # Kept whatever the parser makes of it (services.gps_archive), in the
    # uploader's own archive — no aircraft is known yet at this point; the
    # flight links to it on save (see _gps_source_file).
    from services.gps_archive import (  # pyright: ignore[reportMissingImports]
        GpsArchiveFull,
    )

    try:
        archive_name = _archive_flight_form_upload(data, filename)
    except GpsArchiveFull:
        return None
    try:
        parsed = parse_gps_file(data, filename)
        all_points = merge_and_sort([parsed])
        segments = detect_segments(all_points)
    except Exception:  # noqa: BLE001 -- untrusted uploaded GPS file, many possible parse failures
        return None
    if not segments:
        return None
    seg = segments[0]
    return {
        "filename": filename,
        "archive_name": archive_name,
        "device_id": parsed.device_id,
        "block_off_utc": seg.block_off_utc,
        "block_on_utc": seg.block_on_utc,
        "date": seg.block_off_utc.date(),
        "departure_icao": seg.departure_icao or seg.hint_departure_icao or "",
        "arrival_icao": seg.arrival_icao or seg.hint_arrival_icao or "",
        "departure_time": seg.block_off_utc.time(),
        "arrival_time": seg.block_on_utc.time(),
        "flight_time_h": seg.flight_time_rounded_h,
        "geojson": seg.track_geojson,
        "landing_count": seg.landing_count,
        "ground_only": seg.is_ground_only,
    }


def _overlap(
    takeoff: _time | None,
    landing: _time | None,
    other_takeoff: _time | None,
    other_landing: _time | None,
) -> bool:
    """False only when both time ranges are known, within one day, and
    don't overlap; any missing time keeps the flights possibly the same."""
    if takeoff is None or landing is None:
        return True
    if other_takeoff is None or other_landing is None:
        return True
    if takeoff >= landing or other_takeoff >= other_landing:
        return True  # across midnight, or a zero-length range: not ruled out
    return takeoff < other_landing and landing > other_takeoff


def _first_same_flight(
    query: Any, takeoff: _time | None, landing: _time | None
) -> Flight | None:
    """The first flight of `query` that may be the same flight as one
    taking off and landing at these times (see _overlap)."""
    candidates: list[Flight] = query.order_by(Flight.id).all()
    for flight in candidates:
        if _overlap(takeoff, landing, flight.takeoff_time, flight.landing_time):
            return flight
    return None


def _find_duplicate_flight(
    aircraft_id: int | None,
    pilot_user_id: int,
    date: _date,
    dep_icao: str,
    arr_icao: str,
    block_off: _datetime | None,
    block_on: _datetime | None,
    exclude_flight_id: int | None = None,
    takeoff: _time | None = None,
    landing: _time | None = None,
) -> dict[str, Any] | None:
    """Return info about a matching Flight row, or None.

    Without block times, a flight on the same day and route is a possible
    duplicate, unless both flights have takeoff and landing times that
    don't overlap: two local flights from the same field on one day
    (circuits, a trial lesson) are two flights.

    Unified model note: a pilot's own standalone entry and an aircraft-log
    entry are the same table now, so there's only one id space to exclude —
    the old separate ``exclude_pilot_entry_id`` parameter is gone, since
    "my own linked entry for this flight" and "this flight" are the same
    row and the same id.
    """
    if aircraft_id and block_off and block_on:
        q = Flight.query.filter(
            Flight.aircraft_id == aircraft_id,
            Flight.block_off_utc.isnot(None),
            Flight.block_on_utc.isnot(None),
            Flight.block_off_utc < block_on,
            Flight.block_on_utc > block_off,
        )
        if exclude_flight_id:
            q = q.filter(Flight.id != exclude_flight_id)
        existing = q.first()
        if existing:
            return {"type": "flight", "entry": existing}

    if aircraft_id and not block_off:
        q2 = Flight.query.filter_by(
            aircraft_id=aircraft_id,
            date=date,
            departure_icao=dep_icao,
            arrival_icao=arr_icao,
        )
        if exclude_flight_id:
            q2 = q2.filter(Flight.id != exclude_flight_id)
        existing2 = _first_same_flight(q2, takeoff, landing)
        if existing2:
            return {"type": "flight", "entry": existing2}

    q3 = Flight.query.filter(
        or_(
            Flight.pic_user_id == pilot_user_id,
            Flight.second_crew_user_id == pilot_user_id,
        ),
        Flight.date == date,
        Flight.departure_icao == dep_icao,
        Flight.arrival_icao == arr_icao,
    )
    if exclude_flight_id:
        q3 = q3.filter(Flight.id != exclude_flight_id)
    existing3 = _first_same_flight(q3, takeoff, landing)
    if existing3:
        return {"type": "pilot", "entry": existing3}

    return None


def _get_counter_hint(aircraft_id: int) -> dict[str, float | None]:
    last = (
        Flight.query.filter_by(aircraft_id=aircraft_id)
        .filter(
            db.or_(
                Flight.flight_time_counter_end.isnot(None),
                Flight.engine_time_counter_end.isnot(None),
            )
        )
        .order_by(
            Flight.date.desc(),
            Flight.departure_time.desc().nullslast(),
            Flight.id.desc(),
        )
        .first()
    )
    if not last:
        return {"flight": None, "engine": None}
    return {
        "flight": float(last.flight_time_counter_end)
        if last.flight_time_counter_end is not None
        else None,
        "engine": float(last.engine_time_counter_end)
        if last.engine_time_counter_end is not None
        else None,
    }


# Phase 37d: how far outside a reservation's booked window a flight may
# still fall and be auto-linked to it — absorbs early departures / late
# returns. A constant, not a per-tenant setting, per the spec.
_RESERVATION_LINK_BEFORE = _timedelta(hours=2)
_RESERVATION_LINK_AFTER = _timedelta(hours=6)


def _find_covering_reservation(
    aircraft_id: int, pilot_user_id: int, anchor: _datetime
) -> Reservation | None:
    """A CONFIRMED reservation for this pilot on this aircraft whose booked
    window (± tolerance) contains *anchor* — never linked across pilots."""
    candidates: list[Reservation] = Reservation.query.filter_by(
        aircraft_id=aircraft_id,
        pilot_user_id=pilot_user_id,
        status=ReservationStatus.CONFIRMED,
    ).all()
    for r in candidates:
        # SQLite returns naive datetimes even for DateTime(timezone=True)
        # columns; PostgreSQL returns timezone-aware. Normalize the compare.
        cmp_anchor = (
            anchor.replace(tzinfo=None) if r.start_dt.tzinfo is None else anchor
        )
        if (
            r.start_dt - _RESERVATION_LINK_BEFORE
            <= cmp_anchor
            <= r.end_dt + _RESERVATION_LINK_AFTER
        ):
            return r
    return None


def _ac_category(ac: Aircraft) -> str:
    return getattr(ac, "category", "SEP") or "SEP"


def pilot_time(fe: Flight) -> Any:
    """The duration that goes into the pilot logbook's EASA figures.

    EASA FCL.050 flight time is block-to-block — the engine-side track
    (`engine_time`: engine counters, else departure/arrival clock times) —
    not the airborne segment `flight_time` measures for the airframe log.
    Filling in an aircraft's flight counters must never shrink the pilot's
    own logged time to the airborne figure. `flight_time` is only the
    fallback when nothing engine-side is known (e.g. a GPS import, which
    stores its block-to-block duration there).
    """
    return fe.engine_time if fe.engine_time is not None else fe.flight_time


def apply_pilot_identity(
    fe: Flight,
    ac: Aircraft | None,
    uid: int,
    pilot_role: str,
) -> None:
    """Resolve the current user's own EASA figures onto whichever crew slot
    matches their `pilot_role` ("pic" -> `pic_user_id`, "dual" ->
    `second_crew_user_id`), and (re)compute the single_pilot_se/me split
    from the flight's pilot time (see `pilot_time`) and `ac`'s category.

    Call only when `pilot_role` is "pic" or "dual". The caller is
    responsible for assigning `fe`'s other shared EASA fields (night_time,
    instrument_time, landings_day/night, multi_pilot) from the submitted
    form values first — those aren't tied to identity resolution, unlike
    the fields here.

    `ac` is None for the "other aircraft" case (no fleet aircraft to derive
    a category from) — treated as single-engine, matching the old inline
    no-fleet-aircraft branch's behaviour.

    Two pilots logging the same real flight must never end up with
    different figures for it — that was a bug in the pre-refactor
    two-table design, not a feature; this unified row makes it structurally
    impossible, since there's only one set of EASA figures per flight.
    """
    ft_decimal = pilot_time(fe)
    cat = _ac_category(ac) if ac is not None else "SEP"
    fe.single_pilot_se = ft_decimal if cat in ("SEP", "SET", "") else None
    fe.single_pilot_me = ft_decimal if cat in ("MEP", "MET") else None

    _u = db.session.get(User, uid)
    display_name = _u.display_name if _u else ""

    if pilot_role == "pic":
        fe.pic_user_id = uid
        if not fe.pic_name:
            fe.pic_name = display_name
        fe.function_pic = ft_decimal
        # The other slot's hours are the other pilot's own: never cleared
        # when someone else holds that slot (a GPS import joining a flight).
        if fe.second_crew_user_id in (None, uid):
            fe.function_dual = None
    else:  # "dual"
        fe.second_crew_user_id = uid
        if not fe.second_crew_name:
            fe.second_crew_name = display_name
        if not fe.second_crew_role:
            fe.second_crew_role = CrewRole.STUDENT
        fe.function_dual = ft_decimal
        if fe.pic_user_id in (None, uid):
            fe.function_pic = None


# ── Serve uploads ─────────────────────────────────────────────────────────────


@flights_bp.route("/uploads/<path:filename>")
@login_required
def serve_upload(filename: str) -> ResponseReturnValue:
    # Verify the requesting user may see this file before serving it.
    doc = Document.query.filter_by(filename=filename).first()
    if doc is not None:
        from documents.routes import (  # pyright: ignore[reportMissingImports]
            may_see_document,
        )

        if doc.renter_authorization_id is not None:
            # A signed rental agreement: the hangar's owners and admins, or
            # the renter it is for (it used to be stored but never servable).
            ra = doc.renter_authorization
            if ra.tenant_id != _tenant_id() or (
                current_user_role() not in (Role.ADMIN, Role.OWNER)
                and ra.renter_user_id != session["user_id"]
            ):
                abort(404)
        elif doc.pilot_user_id is None and not may_see_document(
            doc, current_user_role()
        ):
            abort(404)
        elif doc.aircraft_id is not None:
            # Covers aircraft docs and component docs (which always carry aircraft_id too).
            _get_aircraft_or_404(
                doc.aircraft_id
            )  # aborts 404 if wrong tenant/no access
        elif doc.flight_entry_id is not None:
            _get_flight_or_404(doc.flight_entry_id)
        elif doc.pilot_user_id is not None:
            if doc.pilot_user_id != session["user_id"]:
                abort(404)
        else:
            abort(404)
    else:
        # Counter and fuel photos are stored directly on Flight (not via Document).
        fe = Flight.query.filter(
            or_(
                Flight.flight_counter_photo == filename,
                Flight.engine_counter_photo == filename,
                Flight.fuel_photo == filename,
                Flight.flight_counter_photo_preflight == filename,
                Flight.engine_counter_photo_preflight == filename,
            )
        ).first()
        if fe is None:
            abort(404)
        _get_flight_or_404(fe.id)
    return send_upload(filename)


def send_upload(filename: str) -> Response:
    """Send a stored upload; the caller has checked who may see it."""
    from services.safe_paths import send_inside

    folder = current_app.config.get("UPLOAD_FOLDER", "/data/uploads")
    # Shown in the browser only for types that cannot run script on this
    # site; anything else (an HTML or SVG file synced in, say) downloads.
    mimetype = mimetypes.guess_type(filename)[0] or "application/octet-stream"
    return send_inside(
        folder,
        filename,
        mimetype=mimetype,
        as_attachment=mimetype not in _INLINE_UPLOAD_TYPES,
    )


_INLINE_UPLOAD_TYPES = frozenset(
    {
        "application/pdf",
        "image/gif",
        "image/jpeg",
        "image/png",
        "image/webp",
        "text/plain",
    }
)


# ── Fleet logbook ─────────────────────────────────────────────────────────────


@flights_bp.route("/flights")
@login_required
def fleet_flights() -> ResponseReturnValue:
    """The fleet's flight log, a page at a time: a fleet with a long history
    has thousands of flights, and rendering them all took seconds."""
    tid = _tenant_id()
    aircraft_list = accessible_aircraft(tid, include_archived=True).all()
    aircraft_map = {ac.id: ac for ac in aircraft_list}
    aircraft_ids = list(aircraft_map)
    page, per_page = logbook_pagination()
    query = Flight.query.filter(Flight.aircraft_id.in_(aircraft_ids)).order_by(
        *logbook_sort_columns("desc")
    )
    show_all_truncated = False
    pagination = None
    if per_page is None:
        flights, show_all_truncated = capped_rows(query)
        total_count = query.count() if show_all_truncated else len(flights)
    else:
        pagination = query.paginate(page=page, per_page=per_page, error_out=False)
        flights = pagination.items
        total_count = pagination.total or 0
    return render_template(
        "flights/fleet.html",
        flights=flights,
        aircraft_map=aircraft_map,
        pagination=pagination,
        per_page="all" if per_page is None else str(per_page),  # validated
        valid_per_page=PAGE_SIZES,
        show_all_truncated=show_all_truncated,
        show_all_limit=SHOW_ALL_LIMIT,
        total_count=total_count,
        total_hours=_flights_total_hours(*aircraft_ids),
    )


# ── Airframe logbook ──────────────────────────────────────────────────────────


def _flights_total_hours(*aircraft_ids: int) -> float:
    """Sum of flight_time (falling back to the flight-counter delta when
    flight_time itself is unset) across ALL of this aircraft's flights --
    computed in SQL so the footer total in flights/list.html stays correct
    once that list is paginated, instead of only summing the current page."""
    duration = func.coalesce(
        Flight.flight_time,
        case(
            (
                Flight.flight_time_counter_end.isnot(None)
                & Flight.flight_time_counter_start.isnot(None),
                Flight.flight_time_counter_end - Flight.flight_time_counter_start,
            ),
            else_=0,
        ),
    )
    total = (
        db.session.query(func.sum(duration))
        .filter(Flight.aircraft_id.in_(aircraft_ids))
        .scalar()
    )
    return float(total) if total is not None else 0.0


# An aircraft logbook list's view (page, page size), remembered so that
# going from the list to a flight and back — the edit form's cancel, or
# after saving or deleting the flight — returns to the same page of the
# list instead of the first one (like pilots.routes' logbook view).
_FLIGHTS_VIEW_SESSION_KEY = "aircraft_flights_view"


def _remember_flights_view(
    aircraft_id: int,
    page: int,
    order: str,
    per_page: str,
    filters: dict[str, str] | None = None,
) -> None:
    view: dict[str, Any] = dict(filters or {})
    if page > 1:
        view["page"] = page
    if order == "asc":
        view["order"] = order
    if per_page != str(DEFAULT_PAGE_SIZE):
        view["per_page"] = per_page
    session[_FLIGHTS_VIEW_SESSION_KEY] = {"aircraft_id": aircraft_id, **view}


def flights_list_url(aircraft_id: int) -> str:
    """URL of the aircraft's logbook list as last viewed — that view only
    applies to the aircraft it was recorded for."""
    view = dict(session.get(_FLIGHTS_VIEW_SESSION_KEY) or {})
    if view.pop("aircraft_id", None) != aircraft_id:
        view = {}
    return url_for("flights.list_flights", aircraft_id=aircraft_id, **view)


@flights_bp.app_context_processor
def _inject_flights_list_url() -> dict[str, Any]:
    return {
        "flights_list_url": flights_list_url,
        "logbook_context": logbook_context,
        "logbook_return_url": logbook_return_url,
    }


@flights_bp.route("/aircraft/<aircraft_ref:aircraft_id>/flights")
@login_required
def list_flights(aircraft_id: int) -> ResponseReturnValue:
    ac = _get_aircraft_or_404(aircraft_id)
    order = logbook_order()
    page, per_page = logbook_pagination()
    show_all = per_page is None

    from flights.list_filters import (  # pyright: ignore[reportMissingImports]
        AIRCRAFT_CREW_CHOICES,
        apply_filters,
        parse_filters,
    )

    filters = parse_filters(request.args, AIRCRAFT_CREW_CHOICES)
    query = apply_filters(
        Flight.query.filter_by(aircraft_id=ac.id), filters, int(session["user_id"])
    ).order_by(*logbook_sort_columns(order))
    # A link to one flight (e.g. from the data checks) opens the page it is
    # on, where the row is highlighted and scrolled to.
    focus_id = request.args.get("flight_row", type=db_id)
    if focus_id and per_page and "page" not in request.args:
        ids = [fid for (fid,) in query.with_entities(Flight.id).all()]
        if focus_id in ids:
            page = ids.index(focus_id) // per_page + 1
    # "All" is never remembered: the next visit opens on the usual page size.
    _remember_flights_view(
        ac.id, page, order, str(per_page or DEFAULT_PAGE_SIZE), filters
    )
    show_all_truncated = False
    if show_all:
        flights, show_all_truncated = capped_rows(query)
        pagination = None
        total_count = query.count() if show_all_truncated else len(flights)
    else:
        pagination = query.paginate(page=page, per_page=per_page, error_out=False)
        flights = pagination.items
        total_count = pagination.total

    milestone_hours = session.pop("milestone_hours", None)
    return render_template(
        "flights/list.html",
        order=order,
        aircraft=ac,
        flights=flights,
        pagination=pagination,
        per_page="all" if show_all else str(per_page),  # validated, never raw
        show_all_truncated=show_all_truncated,
        show_all_limit=SHOW_ALL_LIMIT,
        valid_per_page=PAGE_SIZES,
        total_count=total_count,
        total_hours=_flights_total_hours(ac.id),
        milestone_hours=milestone_hours,
        filters=filters,
        focus_id=focus_id,
    )


# ── Component logbook ─────────────────────────────────────────────────────────


@flights_bp.route(
    "/aircraft/<aircraft_ref:aircraft_id>/components/<int:component_id>/logbook"
)
@login_required
def component_logbook(aircraft_id: int, component_id: int) -> ResponseReturnValue:
    ac = _get_aircraft_or_404(aircraft_id)
    comp = db.session.get(Component, component_id)
    if not comp or comp.aircraft_id != ac.id:
        abort(404)

    query = Flight.query.filter_by(aircraft_id=ac.id)
    if comp.installed_at:
        query = query.filter(Flight.date >= comp.installed_at)
    if comp.removed_at:
        query = query.filter(Flight.date <= comp.removed_at)

    flights_asc = query.order_by(
        Flight.date.asc(),
        Flight.departure_time.asc().nullslast(),
        Flight.id.asc(),
    ).all()

    base = float(comp.time_at_install or 0)
    cumulative = base
    flights_with_hours = []
    for f in flights_asc:
        # Engine/propeller TBO tracking is engine-hours based — mirrors
        # services/component_limits.py::component_hours().
        if f.engine_time is not None:
            cumulative += float(f.engine_time)
        elif (
            f.engine_time_counter_end is not None
            and f.engine_time_counter_start is not None
        ):
            cumulative += float(f.engine_time_counter_end) - float(
                f.engine_time_counter_start
            )
        flights_with_hours.append((f, cumulative))

    flights_with_hours.reverse()

    # TBO from the dedicated column (legacy data may still carry it in extras);
    # a recorded overhaul resets the reference point.
    tbo_hours = (
        float(comp.tbo_hours)
        if comp.tbo_hours is not None
        else (comp.extras or {}).get("tbo_hours")
    )
    since_overhaul = cumulative - float(comp.overhauled_at_hours or 0)
    tbo_remaining = (tbo_hours - since_overhaul) if tbo_hours else None

    return render_template(
        "flights/logbook_component.html",
        aircraft=ac,
        component=comp,
        flights_with_hours=flights_with_hours,
        total_component_hours=cumulative,
        since_overhaul=since_overhaul,
        tbo_hours=tbo_hours,
        tbo_remaining=tbo_remaining,
    )


# ── Several flights at once (#885) ─────────────────────────────────────────────


def grid_context(
    fleet: list[Aircraft],
    lines: list[dict[str, str]],
    errors: dict[str, str],
) -> dict[str, Any]:
    """What the several-flights grid needs (also the logbook-photo grid
    view's)."""
    user = db.session.get(User, int(session["user_id"]))
    return {
        "columns": grid.COLUMNS,
        "labels": grid.labels(),
        "short_labels": grid.short_labels(),
        "groups": grid.groups(),
        "separators": grid.separators(),
        "lines": lines,
        "errors": errors,
        "aircraft_data": {
            grid.registration_key(ac.registration): {
                "registration": ac.registration,
                "capacity": grid.fuel_capacity(ac),
                **_get_counter_hint(ac.id),
            }
            for ac in fleet
        },
        "own_name": user.display_name if user else "",
        "max_lines": grid.MAX_LINES,
        "notes_max": grid.NOTES_MAX,
    }


def _grid_page(
    fleet: list[Aircraft],
    lines: list[dict[str, str]],
    errors: dict[str, str],
    status: int = 200,
) -> ResponseReturnValue:
    rows = max(
        5, max((i for i, line in enumerate(lines) if grid.used(line)), default=-1) + 2
    )
    lines = lines + [{} for _i in range(rows - len(lines))]
    return (
        render_template(
            "flights/grid.html", **grid_context(fleet, lines[:rows], errors)
        ),
        status,
    )


@flights_bp.route("/flights/grid", methods=["GET", "POST"])
@login_required
@require_pilot_access
def flight_grid() -> ResponseReturnValue:
    tid = _tenant_id()
    uid = int(session["user_id"])
    fleet = accessible_aircraft(tid).all()
    if request.method == "POST":
        outcome, lines = grid.save(
            request.form,
            {grid.registration_key(ac.registration): ac for ac in fleet},
            _get_counter_hint,
        )
        if outcome.errors:
            flash(_("Some values need a correction: nothing was saved."), "warning")
            return _grid_page(fleet, lines, outcome.errors, 400)
        if not outcome.created:
            flash(_("No flight to save: the grid is empty."), "warning")
            return _grid_page(fleet, lines, {}, 400)
        for fe, ac, role in outcome.created:
            db.session.add(fe)
            if role != "none":
                apply_pilot_identity(fe, ac, uid, role)
        db.session.commit()
        for fe, ac, _role in outcome.created:
            if ac is not None:
                activity(
                    "flight.logged",
                    flight_id=fe.id,
                    aircraft_id=ac.id,
                    dep=fe.departure_icao,
                    arr=fe.arrival_icao,
                    date=str(fe.date),
                )
        flash(
            ngettext(
                "One flight saved.",
                "%(n)s flights saved.",
                len(outcome.created),
                n=len(outcome.created),
            ),
            "success",
        )
        aircraft_ids = {ac.id for _fe, ac, _r in outcome.created if ac is not None}
        if len(aircraft_ids) == 1 and all(ac for _fe, ac, _r in outcome.created):
            return redirect(
                url_for("flights.list_flights", aircraft_id=aircraft_ids.pop())
            )
        if any(role != "none" for _fe, _ac, role in outcome.created):
            return redirect(url_for("pilots.logbook"))
        return redirect(url_for("flights.fleet_flights"))

    first: dict[str, str] = {"role": "pic"}
    user = db.session.get(User, uid)
    if user is not None:
        first["pilot"] = user.display_name
    preselect_id = request.args.get("aircraft_id", type=db_id)
    aircraft = next((a for a in fleet if a.id == preselect_id), None)
    if aircraft is None and len(fleet) == 1:
        aircraft = fleet[0]
    if aircraft is not None:
        first["registration"] = aircraft.registration
        hint = _get_counter_hint(aircraft.id)
        for counter in ("flight", "engine"):
            if hint[counter] is not None:
                first[f"{counter}_start"] = f"{hint[counter]:.1f}"
    return _grid_page(fleet, [first], {})


# ── Unified log / edit flight ─────────────────────────────────────────────────


@flights_bp.route("/flights/new", methods=["GET", "POST"])
@login_required
@require_pilot_access
def log_flight() -> ResponseReturnValue:
    tid = _tenant_id()
    managed_aircraft = accessible_aircraft(tid).all()
    uid = int(session["user_id"])
    preselect_id = request.args.get("aircraft_id", type=db_id)

    if request.method == "POST":
        return _handle_log_flight_post(managed_aircraft, uid, fe=None)

    gps_prefill = session.pop("gps_prefill", None)
    gps_review_return_aircraft_id = request.args.get("gps_review_return", type=db_id)
    gps_review_return_seg_idx = request.args.get("gps_seg", type=list_index)
    _u = db.session.get(User, uid)
    pilot_name_hint = _u.display_name if _u else ""
    nature_suggestions = _NATURE_SUGGESTIONS
    aircraft: Aircraft | None = None
    if preselect_id:
        aircraft = next((a for a in managed_aircraft if a.id == preselect_id), None)
        if aircraft:
            nature_suggestions = _nature_suggestions(aircraft.id)
    counter_hint = _get_counter_hint(aircraft.id) if aircraft else None
    covering_reservation = (
        _find_covering_reservation(aircraft.id, uid, _datetime.now(UTC))
        if aircraft
        else None
    )

    active_minimums = get_active_revision(uid)
    minimums_breaches = (
        recency_breaches(active_minimums, uid) if active_minimums else []
    )

    return render_template(
        "flights/flight_form.html",
        flight=None,
        pilot_entry=None,
        aircraft=aircraft,
        managed_aircraft=managed_aircraft,
        preselect_aircraft_id=preselect_id,
        gps_prefill=gps_prefill,
        nature_suggestions=nature_suggestions,
        pilot_name_hint=pilot_name_hint,
        crew_pilots=tenant_pilots(tid),
        crew_pending_invites={},
        crew_roles=CrewRole,
        fuel_units=_FUEL_UNITS,
        duplicate=None,
        counter_hint=counter_hint,
        openaip_key=_openaip_key(),
        today_date=_date.today().isoformat(),
        gps_review_return_aircraft_id=gps_review_return_aircraft_id,
        gps_review_return_seg_idx=gps_review_return_seg_idx,
        covering_reservation=covering_reservation,
        active_minimums=active_minimums,
        minimums_breaches=minimums_breaches,
        shared_file=pending.current("flight_photo"),
    )


@flights_bp.route("/flights/<int:flight_id>/edit", methods=["GET", "POST"])
@login_required
@require_pilot_access
def edit_flight(flight_id: int) -> ResponseReturnValue:
    tid = _tenant_id()
    managed_aircraft = accessible_aircraft(tid, include_archived=True).all()
    uid = int(session["user_id"])
    fe = _get_flight_or_404(flight_id)

    # A pilot who confirmed someone else's flight edits only their own part
    # of it and suggests corrections to the rest (flights/shared_flight.py).
    if not can_edit_shared(fe, uid, current_user_role()):
        return redirect(
            url_for("flights.crew_entry", flight_id=fe.id, **logbook_context())
        )

    if request.method == "POST":
        return _handle_log_flight_post(managed_aircraft, uid, fe=fe)

    gps_prefill = session.pop("gps_prefill", None)
    # Unified model: every pilot-log field now lives on `fe` itself — no
    # separate PilotLogbookEntry to fetch.
    aircraft = db.session.get(Aircraft, fe.aircraft_id) if fe.aircraft_id else None
    counter_hint = _get_counter_hint(fe.aircraft_id) if fe.aircraft_id else None

    return render_template(
        "flights/flight_form.html",
        shared_file=None,
        flight=fe,
        pilot_entry=None,
        aircraft=aircraft,
        managed_aircraft=managed_aircraft,
        preselect_aircraft_id=fe.aircraft_id,
        gps_prefill=gps_prefill,
        nature_suggestions=_nature_suggestions(fe.aircraft_id),
        pilot_name_hint=None,
        crew_pilots=tenant_pilots(tid),
        crew_pending_invites=pending_invites_for_flight(fe),
        crew_locked_slots=_crew_locked_slots(fe, uid),
        crew_roles=CrewRole,
        fuel_units=_FUEL_UNITS,
        duplicate=None,
        counter_hint=counter_hint,
        openaip_key=_openaip_key(),
        gps_review_return_aircraft_id=None,
        gps_review_return_seg_idx=None,
        covering_reservation=None,
        active_minimums=None,
        minimums_breaches=[],
    )


@flights_bp.app_template_global("correction_field_label")
def correction_field_label(field: str) -> str:
    return field_label(field)


def _crew_locked_slots(fe: Flight, uid: int | None) -> dict[str, str]:
    """Slots linked to another pilot's account → that pilot's name. The
    flight form shows their name/role read-only: only they change them."""
    locked: dict[str, str] = {}
    for slot, occupant in (
        (CrewSlot.PIC, fe.pic_user_id),
        (CrewSlot.SECOND, fe.second_crew_user_id),
    ):
        if occupant is not None and occupant != uid:
            user = db.session.get(User, occupant)
            locked[slot] = user.display_name if user else "—"
    return locked


# ── My part of a shared flight ───────────────────────────────────────────────


@flights_bp.route("/flights/<int:flight_id>/my-part", methods=["GET", "POST"])
@login_required
@require_pilot_access
def crew_entry(flight_id: int) -> ResponseReturnValue:
    """A linked pilot's own name, role, function time and remark on a flight,
    plus (when they don't own its shared fields) suggesting corrections."""
    uid = int(session["user_id"])
    fe = db.session.get(Flight, flight_id)
    slot = fe.slot_for(uid) if fe else None
    if fe is None or slot is None:
        abort(404)
    can_edit = can_edit_shared(fe, uid, current_user_role())
    form_values = current_values(fe)

    if request.method == "POST":
        action = request.form.get("action")
        # flask.abort() always raises — the `else` branch below never falls
        # through — but static analysis doesn't know that, so this is
        # initialized unconditionally rather than relying on it.
        errors: list[str] = []
        if action == "personal":
            errors = apply_personal_fields(fe, slot, request.form)
            if not errors:
                db.session.commit()
                flash(_("Your part of this flight was saved."), "success")
                return redirect(
                    logbook_return_url(fe.id, fe.aircraft_id)
                    or url_for("flights.crew_entry", flight_id=fe.id)
                )
        elif action == "suggest" and not can_edit:
            changes, errors = build_suggestion(fe, request.form)
            form_values.update(
                {k: request.form.get(k, "") for k in suggestable_fields(fe)}
            )
            if not errors and not changes:
                errors = [_("Nothing to suggest — the values are unchanged.")]
            if not errors:
                suggestion = FlightCorrectionSuggestion(
                    flight_id=fe.id, suggested_by_user_id=uid, changes=changes
                )
                db.session.add(suggestion)
                db.session.commit()
                notify_suggestion_created(suggestion)
                flash(
                    _(
                        "Correction sent. It is applied once the pilot who logged "
                        "this flight accepts it."
                    ),
                    "success",
                )
                return redirect(
                    url_for("flights.crew_entry", flight_id=fe.id, **logbook_context())
                )
        else:
            abort(400)
        for msg in errors:
            flash(msg, "danger")

    logger_ids = shared_editor_ids(fe) - {uid}
    logger = db.session.get(User, min(logger_ids)) if logger_ids else None
    return render_template(
        "flights/crew_entry.html",
        flight=fe,
        slot=slot,
        can_edit_shared=can_edit,
        logger=logger,
        function_hours=personal_function_hours(fe, slot),
        crew_roles=CrewRole,
        suggestable=suggestable_fields(fe),
        field_specs=FIELD_SPECS,
        form_values=form_values,
        my_suggestions=pending_suggestions_by(uid, fe),
        field_label=field_label,
    )


def _get_reviewable_suggestion_or_404(suggestion_id: int) -> FlightCorrectionSuggestion:
    uid = session.get("user_id")
    suggestion = db.session.get(FlightCorrectionSuggestion, suggestion_id)
    if suggestion is None:
        abort(404)
    fe = db.session.get(Flight, suggestion.flight_id)
    assert fe is not None, "flight_id is a non-null CASCADE foreign key"
    if uid == suggestion.suggested_by_user_id or uid not in shared_editor_ids(fe):
        abort(404)
    return suggestion


def _correction_redirect() -> ResponseReturnValue:
    """Fixed allow-list, like _crew_invite_redirect."""
    if request.form.get("next") == "dashboard":
        return redirect(url_for("index") + "#flight-corrections")
    return redirect(url_for("pilots.logbook") + "#flight-corrections")


@flights_bp.route("/flights/corrections/<int:suggestion_id>/accept", methods=["POST"])
@login_required
@require_pilot_access
def accept_correction(suggestion_id: int) -> ResponseReturnValue:
    suggestion = _get_reviewable_suggestion_or_404(suggestion_id)
    if suggestion.status != CorrectionStatus.PENDING:
        flash(_("This correction has already been handled."), "warning")
        return _correction_redirect()
    uid = int(session["user_id"])
    before = apply_suggestion(suggestion, uid)
    db.session.commit()
    fe = db.session.get(Flight, suggestion.flight_id)
    assert fe is not None, "flight_id is a non-null CASCADE foreign key"
    notify_shared_changes(fe, uid, before)
    flash(_("Correction applied to the flight."), "success")
    return _correction_redirect()


@flights_bp.route("/flights/corrections/<int:suggestion_id>/reject", methods=["POST"])
@login_required
@require_pilot_access
def reject_correction(suggestion_id: int) -> ResponseReturnValue:
    suggestion = _get_reviewable_suggestion_or_404(suggestion_id)
    if suggestion.status != CorrectionStatus.PENDING:
        flash(_("This correction has already been handled."), "warning")
        return _correction_redirect()
    reject_suggestion(suggestion)
    db.session.commit()
    notify_suggestion_rejected(suggestion, int(session["user_id"]))
    flash(_("Correction rejected."), "info")
    return _correction_redirect()


def _get_own_pending_invite_or_404(invite_id: int) -> FlightCrewInvite:
    invite = db.session.get(FlightCrewInvite, invite_id)
    if (
        not invite
        or invite.kind != CrewInviteKind.INVITE
        or invite.invited_user_id != session.get("user_id")
    ):
        abort(404)
    return invite


def _get_reviewable_claim_or_404(claim_id: int) -> FlightCrewInvite:
    claim = db.session.get(FlightCrewInvite, claim_id)
    if claim is None or claim.kind != CrewInviteKind.CLAIM:
        abort(404)
    fe = db.session.get(Flight, claim.flight_id)
    assert fe is not None, "flight_id is a non-null CASCADE foreign key"
    if session.get("user_id") not in shared_editor_ids(fe):
        abort(404)
    return claim


def _claim_redirect() -> ResponseReturnValue:
    """Fixed allow-list, like _crew_invite_redirect."""
    if request.form.get("next") == "dashboard":
        return redirect(url_for("index") + "#crew-claims")
    return redirect(url_for("pilots.logbook") + "#crew-claims")


@flights_bp.route("/flights/crew-claims/<int:claim_id>/approve", methods=["POST"])
@login_required
@require_pilot_access
def approve_crew_claim(claim_id: int) -> ResponseReturnValue:
    claim = _get_reviewable_claim_or_404(claim_id)
    if claim.status != CrewInviteStatus.PENDING:
        flash(_("This request has already been handled."), "warning")
        return _claim_redirect()
    claimant = db.session.get(User, claim.invited_user_id)
    assert claimant is not None, "invited_user_id is a non-null CASCADE foreign key"
    accepted = accept_invite(claim, claimant)
    db.session.commit()
    if accepted:
        notify_claim_answered(claim, accepted=True, actor_id=int(session["user_id"]))
        flash(
            _("%(name)s was added to the flight.", name=claimant.display_name),
            "success",
        )
    else:
        flash(
            _("That crew position has already been filled — nothing to approve."),
            "warning",
        )
    return _claim_redirect()


@flights_bp.route("/flights/crew-claims/<int:claim_id>/decline", methods=["POST"])
@login_required
@require_pilot_access
def decline_crew_claim(claim_id: int) -> ResponseReturnValue:
    claim = _get_reviewable_claim_or_404(claim_id)
    if claim.status != CrewInviteStatus.PENDING:
        flash(_("This request has already been handled."), "warning")
        return _claim_redirect()
    decline_invite(claim)
    db.session.commit()
    notify_claim_answered(claim, accepted=False, actor_id=int(session["user_id"]))
    flash(_("Request declined."), "info")
    return _claim_redirect()


def _crew_invite_redirect() -> ResponseReturnValue:
    """Back to where the Confirm/Decline button was clicked — a fixed
    allow-list, so the `next` field can never become an open redirect."""
    if request.form.get("next") == "dashboard":
        return redirect(url_for("index") + "#crew-invites")
    return redirect(url_for("pilots.logbook") + "#crew-invites")


@flights_bp.route("/flights/crew-invites/<int:invite_id>/accept", methods=["POST"])
@login_required
@require_pilot_access
def accept_crew_invite(invite_id: int) -> ResponseReturnValue:
    invite = _get_own_pending_invite_or_404(invite_id)
    if invite.status != CrewInviteStatus.PENDING:
        flash(_("This flight invitation is no longer open."), "warning")
        return _crew_invite_redirect()
    user = db.session.get(User, invite.invited_user_id)
    assert user is not None, "invited_user_id is a non-null CASCADE foreign key"
    accepted = accept_invite(invite, user)
    db.session.commit()
    if accepted:
        notify_invite_answered(invite, accepted=True)
        flash(_("Flight confirmed — it's now in your pilot logbook."), "success")
    else:
        flash(
            _("This flight's crew slot has already been filled — nothing to confirm."),
            "warning",
        )
    return _crew_invite_redirect()


@flights_bp.route("/flights/crew-invites/<int:invite_id>/decline", methods=["POST"])
@login_required
@require_pilot_access
def decline_crew_invite(invite_id: int) -> ResponseReturnValue:
    invite = _get_own_pending_invite_or_404(invite_id)
    if invite.status != CrewInviteStatus.PENDING:
        flash(_("This flight invitation is no longer open."), "warning")
        return _crew_invite_redirect()
    decline_invite(invite)
    db.session.commit()
    notify_invite_answered(invite, accepted=False)
    flash(_("Flight invitation declined."), "info")
    return _crew_invite_redirect()


@flights_bp.route("/flights/<int:flight_id>/track/image.png")
@login_required
@require_pilot_access
def flight_track_image(flight_id: int) -> ResponseReturnValue:
    """Return a static PNG of the flight's GPS track."""
    from utils import (
        generate_single_track_image,  # pyright: ignore[reportMissingImports]
    )

    fe = _get_flight_or_404(flight_id)
    track = fe.gps_track
    if not track or not track.geojson:
        abort(404)

    hires = request.args.get("quality") == "hires"
    portrait = request.args.get("orientation") == "portrait"
    is_default = not hires and not portrait

    if is_default and track.cached_png:
        png_bytes = bytes(track.cached_png)
    else:
        tile_s = db.session.get(AppSetting, "openaip_api_key")
        base_w, base_h = (480, 800) if portrait else (800, 480)
        mul = 2 if hires else 1
        canvas_w, canvas_h = base_w * mul, base_h * mul

        png_bytes = generate_single_track_image(
            track.geojson,
            date=str(fe.date),
            dep=fe.departure_icao or "",
            arr=fe.arrival_icao or "",
            _openaip_key=tile_s.value if tile_s and tile_s.value else None,
            canvas_w=canvas_w,
            canvas_h=canvas_h,
            high_res=hires,
        )
        if is_default:
            track.cached_png = png_bytes  # type: ignore[attr-defined]
            db.session.commit()
    orient_sfx = "-portrait" if portrait else ""
    qual_sfx = "-hires" if hires else ""
    suffix = orient_sfx + qual_sfx
    filename = f"flight_{flight_id}_track{suffix}.png"
    return _track_image_response(png_bytes, "image/png", filename)


def _track_image_response(
    data: bytes, mimetype: str, filename: str
) -> ResponseReturnValue:
    """A track image, checked again on each visit: the track can change
    (files combined or removed) under the same URL, and the image was
    cached for a year, publicly, under an ETag that never changed."""
    response = Response(
        data,
        mimetype=mimetype,
        headers={
            "Content-Disposition": attachment_disposition(filename),
            "Cache-Control": "private, no-cache",
        },
    )
    response.set_etag(hashlib.sha256(data).hexdigest()[:32])
    return response.make_conditional(request)


@flights_bp.route("/flights/<int:flight_id>/track/animation.gif")
@login_required
@require_pilot_access
def flight_track_gif(flight_id: int) -> ResponseReturnValue:
    """Return an animated GIF of the flight's GPS track drawn progressively."""
    from utils import generate_single_track_gif  # pyright: ignore[reportMissingImports]

    fe = _get_flight_or_404(flight_id)
    track = fe.gps_track
    if not track or not track.geojson:
        abort(404)

    hires = request.args.get("quality") == "hires"
    portrait = request.args.get("orientation") == "portrait"
    is_default = not hires and not portrait

    if is_default and track.cached_gif:
        gif_bytes = bytes(track.cached_gif)
    else:
        tile_s = db.session.get(AppSetting, "openaip_api_key")
        base_w, base_h = (480, 800) if portrait else (800, 480)
        mul = 2 if hires else 1
        canvas_w, canvas_h = base_w * mul, base_h * mul

        gif_bytes = generate_single_track_gif(
            track.geojson,
            date=str(fe.date),
            dep=fe.departure_icao or "",
            arr=fe.arrival_icao or "",
            _openaip_key=tile_s.value if tile_s and tile_s.value else None,
            canvas_w=canvas_w,
            canvas_h=canvas_h,
            high_res=hires,
        )
        if is_default:
            track.cached_gif = gif_bytes  # type: ignore[attr-defined]
            db.session.commit()
    orient_sfx = "-portrait" if portrait else ""
    qual_sfx = "-hires" if hires else ""
    suffix = orient_sfx + qual_sfx
    filename = f"flight_{flight_id}_track{suffix}.gif"
    return _track_image_response(gif_bytes, "image/gif", filename)


@flights_bp.route("/flights/registration-lookup")
@login_required
@require_pilot_access
def registration_lookup() -> ResponseReturnValue:
    """AJAX endpoint: return aircraft type for a previously logged registration.

    Sources (in priority order):
    1. Current user's own logbook entries (most recent first).
    2. Any user in the same tenant (shared pool within the organisation).
    Sources 3 (cross-tenant) and 4 (external registry) are intentionally omitted.

    Matching is normalised: case-insensitive, ignoring dashes and spaces.
    """
    q = request.args.get("q", "").strip()
    if not q:
        return jsonify({"result": None})

    def _norm(s: str) -> str:
        return s.upper().replace("-", "").replace(" ", "")

    q_norm = _norm(q)
    uid = int(session["user_id"])
    tid = _tenant_id()

    # Only "other aircraft" (unmanaged) rows carry a free-text registration —
    # a managed aircraft's type is already known via its own Aircraft record.
    # Source 1: current user's own history (either crew slot)
    user_entries = (
        Flight.query.filter(Flight.aircraft_id.is_(None))
        .filter(or_(Flight.pic_user_id == uid, Flight.second_crew_user_id == uid))
        .filter(Flight.other_aircraft_registration.isnot(None))
        .order_by(
            Flight.date.desc(),
            Flight.departure_time.desc().nullslast(),
            Flight.id.desc(),
        )
        .all()
    )
    for e in user_entries:
        if (
            _norm(e.other_aircraft_registration or "") == q_norm
            and e.other_aircraft_type
        ):
            return jsonify(
                {
                    "result": {
                        "aircraft_type": e.other_aircraft_type,
                        "aircraft_type_icao": e.other_aircraft_type_icao or "",
                    }
                }
            )

    # Source 2: any user in the same tenant
    from models import TenantUser as _TU  # pyright: ignore[reportMissingImports]

    tenant_user_ids = db.session.query(_TU.user_id).filter(_TU.tenant_id == tid)
    tenant_entries = (
        Flight.query.filter(Flight.aircraft_id.is_(None))
        .filter(
            or_(
                Flight.pic_user_id.in_(tenant_user_ids),
                Flight.second_crew_user_id.in_(tenant_user_ids),
            )
        )
        .filter(Flight.other_aircraft_registration.isnot(None))
        .filter(Flight.other_aircraft_type.isnot(None))
        .order_by(
            Flight.date.desc(),
            Flight.departure_time.desc().nullslast(),
            Flight.id.desc(),
        )
        .all()
    )
    for e in tenant_entries:
        if _norm(e.other_aircraft_registration or "") == q_norm:
            return jsonify(
                {
                    "result": {
                        "aircraft_type": e.other_aircraft_type,
                        "aircraft_type_icao": e.other_aircraft_type_icao or "",
                    }
                }
            )

    return jsonify({"result": None})


@flights_bp.route("/flights/<int:flight_id>/gps-file/<int:index>")
@login_required
def download_gps_file(flight_id: int, index: int) -> ResponseReturnValue:
    """One of the original GPS files a flight's track was extracted from
    (kept by services.gps_archive) — usually one, several when the log was
    split over files. For the flight's own pilots, and anyone who can see
    the aircraft it was flown on."""
    from services.gps_archive import (  # pyright: ignore[reportMissingImports]
        send_archived_file,
    )

    fe = db.session.get(Flight, flight_id)
    if fe is None or not _can_view_flight(fe):
        abort(404)
    files = (fe.gps_track.source_files if fe.gps_track else None) or []
    if not 0 <= index < len(files):
        abort(404)
    return send_archived_file(
        current_app.config.get("UPLOAD_FOLDER", "/data/uploads"), files[index]
    )


def _can_view_flight(fe: Flight) -> bool:
    uid = session.get("user_id")
    if uid is not None and uid in (fe.pic_user_id, fe.second_crew_user_id):
        return True
    if fe.aircraft_id is None:
        return False
    ac = db.session.get(Aircraft, fe.aircraft_id)
    return (
        ac is not None
        and ac.tenant_id == _tenant_id()
        and user_can_access_aircraft(ac.id)
    )


_PILOT_ACCESS_ROLES = (
    Role.ADMIN,
    Role.OWNER,
    Role.PILOT,
    Role.STUDENT,
    Role.INSTRUCTOR,
)


def gps_editable(fe: Flight) -> bool:
    """Whether the current user may take GPS files off *fe* — whoever may
    edit the flight (the flight form can replace its track too)."""
    uid = session.get("user_id")
    role = current_user_role()
    if role not in _PILOT_ACCESS_ROLES:
        membership = current_membership()
        if not (membership and membership.is_pilot):
            return False
    return can_edit_shared(fe, uid, role)


def gps_file_context(fe: Flight) -> dict[str, Any]:
    """What a flight page needs to list its GPS files
    (partials/_entry_detail_map.html)."""
    from services.gps_removal import (  # pyright: ignore[reportMissingImports]
        TRASH_DAYS,
        listed_parts,
    )

    return {
        "gps_parts": listed_parts(fe.gps_track),
        "gps_editable": gps_editable(fe),
        "gps_trash_days": TRASH_DAYS,
    }


def _flight_page(fe: Flight, back: str | None = None) -> str:
    """The flight's page to return to: the pilot logbook entry when asked
    for (*back* "pilot") and the user is on the flight, else the aircraft's
    flight page when they can see it, else the logbook entry. Built here,
    never taken from the request — no open redirect."""
    uid = session.get("user_id")
    on_flight = uid is not None and uid in (fe.pic_user_id, fe.second_crew_user_id)
    if back == "pilot" and on_flight:
        return url_for("pilots.view_entry", entry_id=fe.id)
    if fe.aircraft_id is not None and user_can_access_aircraft(fe.aircraft_id):
        return url_for(
            "aircraft.flight_detail", aircraft_id=fe.aircraft_id, flight_id=fe.id
        )
    return url_for("pilots.view_entry", entry_id=fe.id)


@flights_bp.route(
    "/flights/<int:flight_id>/gps-part/<int:index>/remove", methods=["POST"]
)
@login_required
@require_pilot_access
def remove_gps_part(flight_id: int, index: int) -> ResponseReturnValue:
    """Take one GPS file (its part of the track) off a flight; the file goes
    to the trash for a week (services.gps_removal)."""
    from services.gps_removal import (  # pyright: ignore[reportMissingImports]
        TRASH_DAYS,
        listed_parts,
        remove_part,
    )

    fe = _get_flight_or_404(flight_id)
    if not gps_editable(fe):
        abort(403)
    back = _flight_page(fe, request.form.get("back"))
    parts = listed_parts(fe.gps_track)
    if not 0 <= index < len(parts) or parts[index]["key"] != request.form.get(
        "part_key"
    ):
        flash(
            _(
                "The flight's GPS track changed meanwhile, so nothing was removed. "
                "Check it and try again."
            ),
            "warning",
        )
        return redirect(back)
    remove_part(
        fe,
        index,
        tenant_id=_tenant_id(),
        user_id=session.get("user_id"),
        upload_folder=current_app.config.get("UPLOAD_FOLDER", "/data/uploads"),
    )
    db.session.commit()
    flash(
        ngettext(
            "GPS file removed from the flight. It's kept for one day in the "
            "removed GPS files, where you can restore it.",
            "GPS file removed from the flight. It's kept for %(n)s days in the "
            "removed GPS files, where you can restore it.",
            TRASH_DAYS,
            n=TRASH_DAYS,
        ),
        "success",
    )
    return redirect(back)


@flights_bp.route("/flights/removed-gps-files")
@login_required
@require_pilot_access
def removed_gps_files() -> ResponseReturnValue:
    """GPS files taken off flights: restorable for a week, then a record.
    Your own removals — every one for an admin."""
    from aircraft.routes import _PILOT_ROLES
    from services.gps_removal import (  # pyright: ignore[reportMissingImports]
        TRASH_DAYS,
        purge_date,
        restorable,
    )

    query = GpsFileRemoval.query.filter_by(tenant_id=_tenant_id())
    if current_user_role() != Role.ADMIN:
        query = query.filter_by(removed_by_user_id=session.get("user_id"))
    removals = query.order_by(GpsFileRemoval.removed_at.desc()).limit(200).all()
    destinations = (
        accessible_aircraft(_tenant_id()).all()
        if current_user_role() in _PILOT_ROLES
        else []
    )
    return render_template(
        "flights/removed_gps_files.html",
        removals=removals,
        destinations=destinations,
        can_import_to_logbook=bool(session.get("pilot_access")),
        restorable=restorable,
        purge_date=purge_date,
        trash_days=TRASH_DAYS,
    )


@flights_bp.route(
    "/flights/removed-gps-files/<int:removal_id>/restore", methods=["POST"]
)
@login_required
@require_pilot_access
def restore_gps_file(removal_id: int) -> ResponseReturnValue:
    from services.gps_removal import (  # pyright: ignore[reportMissingImports]
        restorable,
        restore,
    )

    removal = db.session.get(GpsFileRemoval, removal_id)
    if (
        removal is None
        or removal.tenant_id != _tenant_id()
        or (
            current_user_role() != Role.ADMIN
            and removal.removed_by_user_id != session.get("user_id")
        )
    ):
        abort(404)
    if not restorable(removal):
        flash(_("This GPS file can no longer be restored."), "warning")
        return redirect(url_for("flights.removed_gps_files"))
    fe = restore(removal, current_app.config.get("UPLOAD_FOLDER", "/data/uploads"))
    db.session.commit()
    if fe is not None and removal.part and removal.part.get("coords"):
        flash(_("GPS file restored, and its track is back on the flight."), "success")
    else:
        flash(
            _(
                "GPS file restored to the archive. Its flight no longer exists, "
                "so import it again to link it to a flight."
            ),
            "success",
        )
    return redirect(url_for("flights.removed_gps_files"))


def _reimport_target(relpath: str) -> tuple[str, Any] | None:
    """Which GPS import a kept file goes back through, from where it is
    kept (services.gps_archive): ("aircraft", the aircraft) for an
    aircraft's folder the user may import GPS files to, ("pilot", None) for
    the user's own folder; None for anyone else's."""
    from aircraft.routes import _PILOT_ROLES  # pyright: ignore[reportMissingImports]
    from models import Tenant  # pyright: ignore[reportMissingImports]
    from services.gps_archive import (  # pyright: ignore[reportMissingImports]
        pilot_archive_parts,
    )
    from services.upload_layout import (  # pyright: ignore[reportMissingImports]
        GPS_ARCHIVE_DIRNAME,
    )

    parts = relpath.split("/")
    if (
        len(parts) > 3
        and tuple(parts[:3]) == pilot_archive_parts(int(session["user_id"]))
        and session.get("pilot_access")
    ):
        return "pilot", None
    if len(parts) < 4 or parts[2] != GPS_ARCHIVE_DIRNAME:
        return None
    tenant = db.session.get(Tenant, _tenant_id())
    if (
        tenant is None
        or tenant.slug != parts[0]
        or current_user_role() not in _PILOT_ROLES
    ):
        return None
    for ac in Aircraft.query.filter_by(tenant_id=tenant.id).all():
        safe_reg = ac.registration.replace("/", "-").replace(" ", "-").upper()
        if safe_reg == parts[1] and user_can_access_aircraft(ac.id):
            return "aircraft", ac
    return None


def _selected_reimport_target() -> tuple[str, Aircraft | None] | None:
    """Resolve a destination selected by the user without changing archive ownership."""
    from aircraft.routes import _PILOT_ROLES

    destination = request.form.get("destination", "")
    if not destination:
        return None
    if destination == "pilot":
        if not session.get("pilot_access"):
            abort(404)
        return "pilot", None
    aircraft_id = request.form.get("destination", type=db_id)
    if aircraft_id is None or current_user_role() not in _PILOT_ROLES:
        abort(404)
    aircraft = accessible_aircraft(_tenant_id()).filter_by(id=aircraft_id).first()
    if aircraft is None:
        abort(404)
    return "aircraft", aircraft


@flights_bp.route(
    "/flights/removed-gps-files/<int:removal_id>/reimport", methods=["POST"]
)
@login_required
@require_pilot_access
def reimport_gps_file(removal_id: int) -> ResponseReturnValue:
    """Put a removed GPS file back in the archive and send it through the
    GPS import's review again — to link it to the right flight."""
    from aircraft.routes import (  # pyright: ignore[reportMissingImports]
        _gps_state_save,
        _gps_tmp_dir,
        gps_file_meta,
    )
    from services.gps_removal import (  # pyright: ignore[reportMissingImports]
        _abs,
        restorable,
        restore_files,
    )

    removal = db.session.get(GpsFileRemoval, removal_id)
    if (
        removal is None
        or removal.tenant_id != _tenant_id()
        or (
            current_user_role() != Role.ADMIN
            and removal.removed_by_user_id != session.get("user_id")
        )
    ):
        abort(404)
    if not restorable(removal):
        flash(_("This GPS file can no longer be restored."), "warning")
        return redirect(url_for("flights.removed_gps_files"))
    folder = current_app.config.get("UPLOAD_FOLDER", "/data/uploads")
    target = _selected_reimport_target()
    if target is not None and (
        not removal.files
        or any(_reimport_target(entry["path"]) is None for entry in removal.files)
    ):
        abort(404)
    paths = restore_files(removal, folder)
    db.session.commit()
    if target is None and paths:
        target = _reimport_target(paths[0])
    metas = []
    if target is not None:
        tmp_dir = _gps_tmp_dir()
        for rel in paths:
            path = _abs(folder, rel)
            if not os.path.isfile(path):
                continue
            with open(path, "rb") as fh:
                meta = gps_file_meta(fh.read(), os.path.basename(rel), rel, tmp_dir)
            if isinstance(meta, dict):
                metas.append(meta)
    if target is None or not metas:
        flash(
            _(
                "GPS file restored to the archive, but it can't be imported again "
                "from here — upload it on the GPS import page."
            ),
            "warning",
        )
        return redirect(url_for("flights.removed_gps_files"))
    kind, ac = target
    if kind == "aircraft":
        assert ac is not None
        _gps_state_save(
            {
                "user_id": session["user_id"],
                "aircraft_id": ac.id,
                "files": metas,
                "skipped_empty": 0,
                "other_aircraft": False,
                "other_ac_make_model": "",
                "other_ac_reg": "",
            }
        )
        destination = url_for("aircraft.gps_import_review", aircraft_id=ac.id)
    else:
        _gps_state_save(
            {"user_id": session["user_id"], "files": metas, "skipped_empty": 0},
            "pilot_gps_import",
        )
        destination = url_for("pilots.pilot_gps_import_review")
    flash(
        _("GPS file back in the archive: choose below the flight to link it to."),
        "info",
    )
    return redirect(destination)


@flights_bp.route("/flights/parse-gps", methods=["POST"])
@_limiter.limit("30 per minute", exempt_when=_rate_limiting_disabled)
@login_required
@require_pilot_access
def parse_gps_api() -> ResponseReturnValue:
    """AJAX endpoint: parse a GPS upload, check for duplicates, return JSON."""
    gps_file = request.files.get("gps_file")
    if not gps_file or not gps_file.filename:
        return jsonify(
            {
                "success": False,
                "error": str(
                    _("Could not parse GPS file. Fill in the fields manually.")
                ),
            }
        )
    gps_data = _parse_gps_upload(gps_file)
    if not gps_data:
        return jsonify(
            {
                "success": False,
                "error": str(
                    _("Could not parse GPS file. Fill in the fields manually.")
                ),
            }
        )
    return jsonify(
        {
            "success": True,
            "message": str(
                _(
                    "GPS file parsed: %(filename)s — fields pre-filled below. Review and save.",
                    filename=gps_data["filename"],
                )
            ),
            "data": {
                "filename": gps_data["filename"],
                "archive_name": gps_data["archive_name"],
                "date": gps_data["date"].isoformat(),
                "departure_icao": gps_data["departure_icao"],
                "arrival_icao": gps_data["arrival_icao"],
                "departure_time": gps_data["departure_time"].strftime("%H:%M")
                if gps_data["departure_time"]
                else "",
                "arrival_time": gps_data["arrival_time"].strftime("%H:%M")
                if gps_data["arrival_time"]
                else "",
                "flight_time_h": str(gps_data["flight_time_h"]),
                "block_off_utc": gps_data["block_off_utc"].isoformat()
                if gps_data["block_off_utc"]
                else "",
                "block_on_utc": gps_data["block_on_utc"].isoformat()
                if gps_data["block_on_utc"]
                else "",
                "geojson": _json.dumps(gps_data["geojson"])
                if gps_data["geojson"]
                else "",
                "landing_count": gps_data["landing_count"] or 0,
                "device_id": gps_data["device_id"] or "",
                "ground_only": bool(gps_data["ground_only"]),
            },
            "duplicate": _check_gps_duplicate(gps_data),
            "suggested_aircraft_id": _suggested_aircraft_for_device(
                gps_data["device_id"]
            ),
        }
    )


def _suggested_aircraft_for_device(device_id: str | None) -> int | None:
    """Return the aircraft_id most recently used with this device_id, or None."""
    if not device_id:
        return None
    # Only among the aircraft this user may open: another hangar's (or an
    # ungranted one's) use of the same GPS device stays unseen.
    allowed = [ac.id for ac in accessible_aircraft(_tenant_id())]
    row = (
        db.session.query(Flight.aircraft_id)
        .join(GpsTrack, Flight.gps_track_id == GpsTrack.id)
        .filter(GpsTrack.device_id == device_id, Flight.aircraft_id.in_(allowed))
        .order_by(
            Flight.date.desc(),
            Flight.departure_time.desc().nullslast(),
            Flight.id.desc(),
        )
        .first()
    )
    return int(row[0]) if row else None


def _check_gps_duplicate(gps_data: dict[str, Any]) -> dict[str, Any] | None:
    """Return a duplicate summary dict if a matching entry exists, else None."""
    uid = int(session.get("user_id", 0))
    aircraft_id = request.form.get("aircraft_id", type=db_id)
    if aircraft_id is not None:
        ac = db.session.get(Aircraft, aircraft_id)
        if (
            not ac
            or ac.tenant_id != _tenant_id()
            or not user_can_access_aircraft(ac.id)
        ):
            aircraft_id = None
    dup = _find_duplicate_flight(
        aircraft_id=aircraft_id,
        pilot_user_id=uid,
        date=gps_data["date"],
        dep_icao=gps_data["departure_icao"],
        arr_icao=gps_data["arrival_icao"],
        block_off=gps_data["block_off_utc"],
        block_on=gps_data["block_on_utc"],
    )
    if not dup:
        return None
    entry = dup["entry"]
    return {
        "type": dup["type"],
        "date": str(gps_data["date"]),
        "dep": gps_data["departure_icao"],
        "arr": gps_data["arrival_icao"],
        "entry_id": entry.id,
    }


def _handle_log_flight_post(
    managed_aircraft: list[Aircraft],
    uid: int,
    fe: Flight | None,
) -> ResponseReturnValue:
    f = request.form
    gps_file = request.files.get("gps_file")

    # ── GPS parse step ─────────────────────────────────────────────────────────
    if request.form.get("action") == "parse_gps" and gps_file and gps_file.filename:
        gps_data = _parse_gps_upload(gps_file)
        if gps_data:
            session["gps_prefill"] = {
                "filename": gps_data["filename"],
                "archive_name": gps_data["archive_name"],
                "date": gps_data["date"].isoformat(),
                "departure_icao": gps_data["departure_icao"],
                "arrival_icao": gps_data["arrival_icao"],
                "departure_time": gps_data["departure_time"].strftime("%H:%M")
                if gps_data["departure_time"]
                else "",
                "arrival_time": gps_data["arrival_time"].strftime("%H:%M")
                if gps_data["arrival_time"]
                else "",
                "flight_time_h": str(gps_data["flight_time_h"]),
                "block_off_utc": gps_data["block_off_utc"].isoformat(),
                "block_on_utc": gps_data["block_on_utc"].isoformat(),
                "geojson": _json.dumps(gps_data["geojson"])
                if gps_data["geojson"]
                else "",
                "landing_count": gps_data["landing_count"],
            }
            flash(_("GPS file parsed — fields pre-filled. Review and save."), "info")
        else:
            flash(
                _("Could not parse GPS file. Fill in the fields manually."), "warning"
            )
        if fe:
            return redirect(url_for("flights.edit_flight", flight_id=fe.id))
        aircraft_id = f.get("aircraft_id", type=db_id)
        qs: dict[str, Any] = {"aircraft_id": aircraft_id} if aircraft_id else {}
        return redirect(url_for("flights.log_flight", **qs))

    # ── Determine aircraft ─────────────────────────────────────────────────────
    other_aircraft = f.get("other_aircraft") == "1"
    aircraft_id_raw = f.get("aircraft_id", type=db_id)
    # When editing an existing flight, fall back to the flight's own aircraft_id
    # so the `if ac:` block is entered even when aircraft_id is absent from the form.
    if aircraft_id_raw is None and fe is not None:
        aircraft_id_raw = fe.aircraft_id
    ac: Aircraft | None = None
    if not other_aircraft and aircraft_id_raw:
        ac = next((a for a in managed_aircraft if a.id == aircraft_id_raw), None)
        if ac is None and fe is not None and aircraft_id_raw == fe.aircraft_id:
            # The flight's own aircraft, no longer in this pilot's grants (a
            # crew member whose access was removed): keep it there rather
            # than silently moving the flight off that aircraft's log.
            # _get_flight_or_404 already checked it belongs to this tenant.
            ac = db.session.get(Aircraft, fe.aircraft_id)
        on_board_own_aircraft = (
            fe is not None
            and ac is not None
            and ac.id == fe.aircraft_id
            and uid in (fe.pic_user_id, fe.second_crew_user_id)
        )
        if (
            ac is not None
            and not on_board_own_aircraft
            and not AuthorizationService.can(uid, "log_flight", ac.id)
        ):
            # Logging, editing or moving a flight on an aircraft needs its
            # write_logbook permission — except re-saving a flight you are
            # on, on its own aircraft (shared-flight rules govern that).
            abort(403)

    other_ac_make_model = f.get("other_ac_make_model", "").strip()
    other_ac_reg = f.get("other_ac_reg", "").strip().upper()

    # ── Parse common fields ────────────────────────────────────────────────────
    pilot_role = f.get("pilot_role", "none").strip()
    if pilot_role not in ("pic", "dual", "none"):
        pilot_role = "none"

    # Pilot-log fields
    night_time_raw = f.get("night_time", "").strip()
    instrument_time_raw = f.get("instrument_time", "").strip()
    landings_day_raw = f.get("landings_day", "").strip()
    landings_night_raw = f.get("landings_night", "").strip()
    multi_pilot_raw = f.get("multi_pilot", "").strip()

    def _parse_dec(raw: str) -> decimal.Decimal | None:
        if not raw:
            return None
        try:
            v = decimal.Decimal(raw)
            return v if v >= 0 else None
        except decimal.InvalidOperation:
            return None

    night_time = _parse_dec(night_time_raw)
    instrument_time = _parse_dec(instrument_time_raw)
    multi_pilot = _parse_dec(multi_pilot_raw)
    landings_day: int | None = (
        int(landings_day_raw) if landings_day_raw.isdigit() else None
    )
    landings_night: int | None = (
        int(landings_night_raw) if landings_night_raw.isdigit() else None
    )

    # GPS hidden fields (carried from parse step or re-render)
    gps_filename = f.get("gps_filename", "").strip() or None
    gps_source_file = _gps_source_file(f.get("gps_archive", "").strip() or None)
    gps_device_id = f.get("gps_device_id", "").strip() or None
    gps_block_off_raw = f.get("gps_block_off_utc", "").strip()
    gps_block_on_raw = f.get("gps_block_on_utc", "").strip()
    gps_geojson_raw = f.get("gps_geojson", "").strip()

    duplicate_action = f.get("duplicate_action", "").strip()

    errors = []

    if not fe and not ac and not other_aircraft:
        errors.append(_("Please select an aircraft."))

    if other_aircraft and pilot_role not in ("pic", "dual"):
        errors.append(_("Pilot role is required for other aircraft flights."))
    if (
        other_aircraft
        and pilot_role in ("pic", "dual")
        and not f.get("crew_name_0", "").strip()
    ):
        errors.append(_("Pilot name is required."))
    if other_aircraft and not other_ac_make_model:
        errors.append(
            _("Aircraft type (make/model) is required for other aircraft flights.")
        )
    if other_aircraft and not other_ac_reg:
        errors.append(
            _("Aircraft registration is required for other aircraft flights.")
        )
    # The slot this pilot picks for themselves must not already belong to the
    # other pilot who confirmed this flight.
    requested_slot = own_slot(pilot_role)
    if fe is not None and requested_slot is not None:
        occupant = (
            fe.pic_user_id if requested_slot == CrewSlot.PIC else fe.second_crew_user_id
        )
        if occupant is not None and occupant != uid:
            occupant_user = db.session.get(User, occupant)
            errors.append(
                _(
                    "That crew position is already confirmed by %(name)s — pick "
                    "your own role on this flight.",
                    name=occupant_user.display_name if occupant_user else "—",
                )
            )

    # The aircraft-log `landing_count` is derived from the pilot-log day/night
    # split (there is no separate `landing_count` form field); when neither is
    # given, an existing value is preserved rather than cleared — mirrored here
    # by injecting the resolved value into the field map handed to
    # parse_flight_fields, which always assigns it unconditionally.
    if landings_day is not None or landings_night is not None:
        landing_count_for_fe: int | None = (landings_day or 0) + (landings_night or 0)
    else:
        landing_count_for_fe = fe.landing_count if fe else None
    field_map = dict(f)
    field_map["landing_count"] = (
        str(landing_count_for_fe) if landing_count_for_fe is not None else ""
    )
    values, field_errors = parse_flight_fields(
        field_map,
        ac,
        strict=not flight_is_lenient(fe),
        allow_mismatch=f.get("confirm_mismatch") == "1",
    )
    errors.extend(field_errors)

    flight_date = values["date"]
    dep = values["departure_icao"]
    arr = values["arrival_icao"]
    departure_time = values["departure_time"]

    gps_block_off: _datetime | None = None
    gps_block_on: _datetime | None = None
    if gps_block_off_raw:
        with contextlib.suppress(
            ValueError
        ):  # malformed hidden field — treat as absent
            gps_block_off = _datetime.fromisoformat(gps_block_off_raw)
    if gps_block_on_raw:
        with contextlib.suppress(
            ValueError
        ):  # malformed hidden field — treat as absent
            gps_block_on = _datetime.fromisoformat(gps_block_on_raw)

    gps_geojson: Any = None
    if gps_geojson_raw:
        with contextlib.suppress(
            Exception
        ):  # malformed hidden field — GPS track simply not applied
            gps_geojson = _json.loads(gps_geojson_raw)

    if errors:
        for msg in errors:
            flash(msg, "danger")
        return _render_form(managed_aircraft, fe, None, aircraft_id_raw, None)

    # ── Duplicate detection (first pass) ──────────────────────────────────────
    if not duplicate_action and flight_date and dep and arr:
        dup = _find_duplicate_flight(
            aircraft_id=ac.id if ac else None,
            pilot_user_id=uid,
            date=flight_date,
            dep_icao=dep,
            arr_icao=arr,
            block_off=gps_block_off,
            block_on=gps_block_on,
            exclude_flight_id=fe.id if fe else None,
            takeoff=values["takeoff_time"],
            landing=values["landing_time"],
        )
        if dup:
            # Someone else already logged this flight: offer to ask them to
            # add this pilot to it, instead of logging a duplicate.
            dup["claim"] = (
                claim_option(dup["entry"], uid, pilot_role) if fe is None else None
            )
            return _render_form(managed_aircraft, fe, None, aircraft_id_raw, dup)

    # ── Claim path: ask to be added to the already-logged flight ──────────────
    if duplicate_action == "claim" and fe is None and flight_date:
        dup = _find_duplicate_flight(
            aircraft_id=ac.id if ac else None,
            pilot_user_id=uid,
            date=flight_date,
            dep_icao=dep,
            arr_icao=arr,
            block_off=gps_block_off,
            block_on=gps_block_on,
            takeoff=values["takeoff_time"],
            landing=values["landing_time"],
        )
        option = claim_option(dup["entry"], uid, pilot_role) if dup else None
        if dup is None or option is None or option["already_requested"]:
            flash(
                _("Could not send the request — this flight can't be claimed."),
                "warning",
            )
            return redirect(url_for("pilots.logbook"))
        claim = create_claim(dup["entry"], uid, option["slot"], f.get("crew_role_1"))
        db.session.commit()
        notify_claim_created(claim)
        flash(
            _(
                "Request sent to %(names)s. The flight appears in your logbook "
                "once they approve it.",
                names=option["approver_names"],
            ),
            "success",
        )
        return redirect(url_for("pilots.logbook"))

    # ── GPS-attach-only path ───────────────────────────────────────────────────
    if duplicate_action == "link_gps" and flight_date:
        dup = _find_duplicate_flight(
            aircraft_id=ac.id if ac else None,
            pilot_user_id=uid,
            date=flight_date,
            dep_icao=dep,
            arr_icao=arr,
            block_off=gps_block_off,
            block_on=gps_block_on,
            exclude_flight_id=fe.id if fe else None,
            takeoff=values["takeoff_time"],
            landing=values["landing_time"],
        )
        if dup and (gps_geojson or gps_filename):
            link_track = GpsTrack(
                source_filename=gps_filename,
                source_files=[gps_source_file] if gps_source_file else None,
                device_id=gps_device_id,
                block_off_utc=gps_block_off,
                block_on_utc=gps_block_on,
                departure_icao=dep,
                arrival_icao=arr,
                geojson=gps_geojson,
            )
            db.session.add(link_track)
            db.session.flush()
            entry = dup["entry"]
            entry.gps_track_id = link_track.id
            db.session.commit()
            flash(_("GPS track linked to the existing flight entry."), "success")
        else:
            flash(_("Could not link GPS track — no matching entry found."), "warning")
        return redirect(url_for("pilots.logbook"))

    # ── Build GpsTrack if GPS data is present ─────────────────────────────────
    create_pilot = pilot_role in ("pic", "dual")

    gps_track: GpsTrack | None = None
    # A file uploaded on an existing flight is added to its track
    # (services.gps_link.link_track, after the flight's own fields below):
    # the flight's recorded data stays as entered — GPS data never replaces
    # it. Without a new upload, the track the form echoes back is left alone.
    add_to_existing = fe is not None and bool(gps_filename or gps_source_file)
    if (gps_geojson or gps_filename) and fe is None:
        gps_track = GpsTrack(
            source_filename=gps_filename,
            source_files=[gps_source_file] if gps_source_file else None,
            device_id=gps_device_id,
            block_off_utc=gps_block_off,
            block_on_utc=gps_block_on,
            departure_icao=dep,
            arrival_icao=arr,
            geojson=gps_geojson,
        )
        db.session.add(gps_track)
        db.session.flush()

    # ── Unified flight row ─────────────────────────────────────────────────────
    # A Flight row now always exists, whether or not the aircraft is managed
    # here — the old "other aircraft" path built a standalone PilotLogbookEntry
    # instead of a FlightEntry; that distinction no longer exists in the
    # unified schema, only aircraft_id being NULL vs set.
    _fe_is_new = fe is None
    return_url = logbook_return_url(fe.id, fe.aircraft_id) if fe else None
    shared_before: dict[str, str] | None = None
    if fe is None:
        fe = Flight(aircraft_id=ac.id if ac else None, created_by_user_id=uid)
        db.session.add(fe)
        other_pilots: dict[str, Any] = {"total": None, "slots": {}}
    else:
        # Editing a flight another pilot has in their logbook: never touch
        # their name/role/function hours/remark, and tell them what changed.
        shared_before = shared_snapshot(fe)
        other_pilots = protect_other_pilots(fe, uid)
        fe.aircraft_id = ac.id if ac else None

    if ac:
        fe.other_aircraft_type = None
        fe.other_aircraft_type_icao = None
        fe.other_aircraft_registration = None
    else:
        fe.other_aircraft_type = other_ac_make_model or None
        fe.other_aircraft_type_icao = f.get("aircraft_type_icao", "").strip() or None
        fe.other_aircraft_registration = other_ac_reg or None

    apply_flight_fields(fe, values)

    if gps_track:
        fe.gps_track_id = gps_track.id
        if gps_block_off:
            fe.block_off_utc = gps_block_off
        if gps_block_on:
            fe.block_on_utc = gps_block_on
    if add_to_existing and gps_geojson:
        from services.gps_link import (  # pyright: ignore[reportMissingImports]
            link_track as _add_to_track,
        )

        _add_to_track(
            fe,
            geojson=gps_geojson,
            files=[gps_source_file] if gps_source_file else [],
            block_off=gps_block_off,
            block_on=gps_block_on,
            source_filename=gps_filename,
            device_id=gps_device_id,
            departure_icao=dep,
            arrival_icao=arr,
            taxi=f.get("gps_ground_only") == "1",
        )

    used_shared_photo = False
    if ac:
        if _fe_is_new and flight_date is not None:
            anchor = _datetime.combine(
                flight_date, departure_time or _time(12, 0), tzinfo=UTC
            )
            covering = _find_covering_reservation(ac.id, uid, anchor)
            fe.reservation_id = covering.id if covering else None

        db.session.flush()

        for photo_field, label in _PHOTO_SLOTS.items():
            photo_file = request.files.get(photo_field)
            if photo_file and photo_file.filename:
                stored = _save_upload(photo_file, fe.id, label)
                if stored:
                    _delete_upload(getattr(fe, photo_field))
                    setattr(fe, photo_field, stored)

        # A photo shared from another app to this new flight (pwa.pending),
        # in the slot the pilot chose — unless they uploaded one there.
        shared_photo = pending.submitted("flight_photo") if _fe_is_new else None
        slot = request.form.get("shared_photo_slot", "")
        if shared_photo is not None and slot in _PHOTO_SLOTS and not getattr(fe, slot):
            with shared_photo.upload() as photo_file:
                stored = _save_upload(photo_file, fe.id, _PHOTO_SLOTS[slot])
            if stored:
                setattr(fe, slot, stored)
                used_shared_photo = True

    # ── Pilot log figures ──────────────────────────────────────────────────────
    if create_pilot:
        fe.night_time = night_time
        fe.instrument_time = instrument_time
        fe.landings_day = landings_day if landings_day is not None else 0
        fe.landings_night = landings_night
        fe.multi_pilot = multi_pilot
        apply_pilot_identity(fe, ac, uid, pilot_role)
    else:
        # pilot_role == "none": this user isn't tracking a personal logbook
        # entry for this flight. If they previously occupied a slot on this
        # same flight (editing), un-claim just their identity + function
        # figures — the shared EASA figures (night_time etc.) stay, since
        # they describe the flight itself and another crew member may still
        # depend on them.
        unlink_user(fe, uid)

    restore_other_pilots(fe, other_pilots)

    # ── Crew invites (a tenant pilot picked in a crew name field) ──────────────
    tid = _tenant_id()
    db.session.flush()
    new_invites = sync_crew_invites(fe, uid, requested_invites(f, uid, tid, pilot_role))

    db.session.commit()
    if used_shared_photo:
        pending.discard()
    notify_invites(new_invites, tid)
    if shared_before is not None:
        notify_shared_changes(fe, uid, shared_before)

    if ac:
        event_name = "flight.logged" if _fe_is_new else "flight.updated"
        activity(
            event_name,
            flight_id=fe.id,
            aircraft_id=ac.id,
            dep=dep,
            arr=arr,
            date=str(flight_date),
        )
        _check_flight_hour_milestone(fe)

        flash(
            _(
                "Flight %(dep)s→%(arr)s on %(date)s saved.",
                dep=dep,
                arr=arr,
                date=flight_date,
            ),
            "success",
        )
        return_ac_id = f.get("gps_review_return_aircraft_id", type=db_id)
        return_seg_idx = f.get("gps_review_return_seg_idx", type=list_index)
        if return_ac_id is not None:
            gps_state = session.get("gps_import", {})
            if (
                gps_state.get("aircraft_id") == return_ac_id
                and return_seg_idx is not None
            ):
                confirmed = gps_state.get("confirmed_segments", {})
                confirmed[str(return_seg_idx)] = fe.id
                gps_state["confirmed_segments"] = confirmed
                session["gps_import"] = gps_state
                session.modified = True
            return redirect(
                url_for("aircraft.gps_import_review", aircraft_id=return_ac_id)
            )
        if _fe_is_new:
            # A new flight appears on the first page.
            return redirect(url_for("flights.list_flights", aircraft_id=ac.id))
        return redirect(return_url or flights_list_url(ac.id))

    flash(
        _(
            "Flight %(dep)s→%(arr)s on %(date)s saved to your pilot logbook.",
            dep=dep,
            arr=arr,
            date=flight_date,
        ),
        "success",
    )
    return redirect(return_url or url_for("pilots.logbook"))


def _render_form(
    managed_aircraft: list[Aircraft],
    flight: Flight | None,
    pilot_entry: None,
    preselect_id: int | None,
    duplicate: dict[str, Any] | None,
) -> ResponseReturnValue:
    """`pilot_entry` is always None now — kept as a parameter only so every
    call site doesn't need touching; every pilot-log field lives on `flight`
    itself in the unified model."""
    nature_suggestions = _NATURE_SUGGESTIONS
    aircraft: Aircraft | None = None
    if preselect_id:
        aircraft = next((a for a in managed_aircraft if a.id == preselect_id), None)
        if aircraft:
            nature_suggestions = _nature_suggestions(aircraft.id)
    counter_hint = _get_counter_hint(aircraft.id) if aircraft else None
    return render_template(
        "flights/flight_form.html",
        flight=flight,
        pilot_entry=pilot_entry,
        aircraft=aircraft,
        managed_aircraft=managed_aircraft,
        preselect_aircraft_id=preselect_id,
        gps_prefill=None,
        nature_suggestions=nature_suggestions,
        pilot_name_hint=None,
        crew_pilots=tenant_pilots(_tenant_id()),
        crew_pending_invites=pending_invites_for_flight(flight) if flight else {},
        crew_locked_slots=_crew_locked_slots(flight, session.get("user_id"))
        if flight
        else {},
        crew_roles=CrewRole,
        fuel_units=_FUEL_UNITS,
        duplicate=duplicate,
        counter_hint=counter_hint,
        openaip_key=_openaip_key(),
        gps_review_return_aircraft_id=None,
        gps_review_return_seg_idx=None,
        covering_reservation=None,
        active_minimums=None,
        minimums_breaches=[],
        shared_file=pending.current("flight_photo") if flight is None else None,
    )


# ── Delete flight ─────────────────────────────────────────────────────────────


@flights_bp.route(
    "/aircraft/<aircraft_ref:aircraft_id>/flights/<int:flight_id>/delete",
    methods=["POST"],
)
@login_required
@require_pilot_access
def delete_flight(aircraft_id: int, flight_id: int) -> ResponseReturnValue:
    ac = _get_aircraft_or_404(aircraft_id)
    fe = db.session.get(Flight, flight_id)
    if not fe or fe.aircraft_id != ac.id:
        abort(404)
    uid = session.get("user_id")
    if current_user_role() not in (Role.ADMIN, Role.OWNER) and uid not in (
        fe.pic_user_id,
        fe.second_crew_user_id,
        fe.created_by_user_id,
    ):
        # Another pilot's flight: only its crew, whoever logged it, or an
        # owner may remove it from the aircraft log.
        abort(403)
    label = f"{fe.departure_icao}→{fe.arrival_icao} on {fe.date}"
    # Linked to another pilot's logbook: take it off this aircraft's log but
    # keep it for them as an "other aircraft" flight (flights/crew_removal.py).
    if fe.other_linked_user_ids(session.get("user_id")):
        remove_from_aircraft_log(fe, session.get("user_id"))
        db.session.commit()
        activity(
            "flight.detached", flight_id=flight_id, aircraft_id=aircraft_id, label=label
        )
        flash(
            _(
                "Flight %(label)s removed from the aircraft log. It stays in the "
                "pilot logbook of the crew linked to it.",
                label=label,
            ),
            "success",
        )
        return redirect(flights_list_url(ac.id))

    activity(
        "flight.deleted", flight_id=flight_id, aircraft_id=aircraft_id, label=label
    )
    _delete_upload(fe.flight_counter_photo)
    _delete_upload(fe.engine_counter_photo)
    _delete_upload(fe.flight_counter_photo_preflight)
    _delete_upload(fe.engine_counter_photo_preflight)
    delete_flight_row(fe, session.get("user_id"))
    db.session.commit()
    flash(_("Flight %(label)s deleted.", label=label), "success")
    return redirect(flights_list_url(ac.id))


# ── Bulk airframe logbook import (CSV / Excel) ────────────────────────────────

_AIRFRAME_IMPORT_SESSION_KEY = "airframe_import"
_AIRFRAME_IMPORT_REVIEW_SESSION_KEY = "airframe_import_review"
_AIRFRAME_IMPORT_EXTS = {".csv", ".xlsx", ".xls"}
_AIRFRAME_IMPORT_MAX_BYTES = 10 * 1024 * 1024  # 10 MB


def _airframe_tmp_dir() -> str:
    folder = current_app.config.get("UPLOAD_FOLDER", "/data/uploads")
    d = os.path.join(folder, IMPORT_TMP_DIRNAME)
    os.makedirs(d, exist_ok=True)
    return d


def _airframe_cleanup_tmp() -> None:
    """Delete any leftover temp import file, including one left behind by
    an abandoned conflict-review (started a fresh upload instead of
    finishing it)."""
    meta = session.get(_AIRFRAME_IMPORT_SESSION_KEY)
    if meta:
        tmp = meta.get("tmp_path")
        if tmp and os.path.isfile(tmp):
            with contextlib.suppress(OSError):
                os.remove(tmp)
    session.pop(_AIRFRAME_IMPORT_SESSION_KEY, None)

    review_state = session.get(_AIRFRAME_IMPORT_REVIEW_SESSION_KEY)
    if review_state:
        tmp = review_state.get("tmp_path")
        if tmp and os.path.isfile(tmp):
            with contextlib.suppress(OSError):
                os.remove(tmp)
    session.pop(_AIRFRAME_IMPORT_REVIEW_SESSION_KEY, None)


def _render_airframe_map(
    ac: Aircraft,
    parsed: Any,
    mapping: dict[str, str],
    match_type: str,
    filename: str,
    is_historical: bool = False,
) -> str:
    from pilots.logbook_import import (  # pyright: ignore[reportMissingImports]
        _norm,
        preview_rows,
    )

    from flights.airframe_import import (  # pyright: ignore[reportMissingImports]
        AIRFRAME_TARGET_FIELDS,
        airframe_type_hints,
    )

    return render_template(
        "flights/airframe_import_map.html",
        aircraft=ac,
        norm_cols=parsed.norm_cols,
        raw_cols=parsed.raw_cols,
        base_norm_cols=[_norm(r) for r in parsed.raw_cols],
        mapping=mapping,
        match_type=match_type,
        target_fields=AIRFRAME_TARGET_FIELDS,
        is_historical=is_historical,
        preview=preview_rows(parsed, mapping, n=5),
        filename=filename,
        type_hints=airframe_type_hints(parsed, mapping),
    )


@flights_bp.route(
    "/aircraft/<aircraft_ref:aircraft_id>/flights/import", methods=["GET", "POST"]
)
@login_required
@require_role(Role.ADMIN, Role.OWNER)
def airframe_import_upload(aircraft_id: int) -> ResponseReturnValue:
    from models import (  # pyright: ignore[reportMissingImports]
        AirframeImportBatch,
        AirframeImportMapping,
    )
    from pilots.logbook_import import (
        parse_file,  # pyright: ignore[reportMissingImports]
    )

    from flights.airframe_import import (
        propose_airframe_mapping,  # pyright: ignore[reportMissingImports]
    )

    ac = _get_aircraft_or_404(aircraft_id)
    batches = (
        AirframeImportBatch.query.filter_by(aircraft_id=ac.id)
        .order_by(AirframeImportBatch.imported_at.desc())
        .all()
    )

    if request.method == "GET":
        return render_template(
            "flights/airframe_import_upload.html", aircraft=ac, batches=batches
        )

    uploaded = request.files.get("logbook_file")
    if not uploaded or not uploaded.filename:
        flash(_("Please select a file to upload."), "danger")
        return render_template(
            "flights/airframe_import_upload.html", aircraft=ac, batches=batches
        ), 422

    ext = os.path.splitext(uploaded.filename)[1].lower()
    if ext not in _AIRFRAME_IMPORT_EXTS:
        flash(_("Unsupported format. Please upload a .csv or .xlsx file."), "danger")
        return render_template(
            "flights/airframe_import_upload.html", aircraft=ac, batches=batches
        ), 422

    data = uploaded.read()
    if len(data) > _AIRFRAME_IMPORT_MAX_BYTES:
        flash(_("File too large (maximum 10 MB)."), "danger")
        return render_template(
            "flights/airframe_import_upload.html", aircraft=ac, batches=batches
        ), 422

    try:
        parsed = parse_file(data, uploaded.filename)
    except ValueError as exc:
        flash(str(exc), "danger")
        return render_template(
            "flights/airframe_import_upload.html", aircraft=ac, batches=batches
        ), 422

    _airframe_cleanup_tmp()
    safe_base = secure_filename(uploaded.filename) or "upload"
    tmp_path = os.path.join(
        _airframe_tmp_dir(), f"airframe_{ac.id}_{uuid.uuid4().hex}_{safe_base}"
    )
    with open(tmp_path, "wb") as fh:
        fh.write(data)

    session[_AIRFRAME_IMPORT_SESSION_KEY] = {
        "aircraft_id": ac.id,
        "tmp_path": tmp_path,
        "original_filename": uploaded.filename,
        "norm_cols": parsed.norm_cols,
        "fingerprint": parsed.fingerprint,
    }

    saved = AirframeImportMapping.query.filter_by(tenant_id=ac.tenant_id).all()
    mapping, match_type = propose_airframe_mapping(parsed, saved)
    return _render_airframe_map(ac, parsed, mapping, match_type, uploaded.filename)


@flights_bp.route(
    "/aircraft/<aircraft_ref:aircraft_id>/flights/import/execute", methods=["POST"]
)
@login_required
@require_role(Role.ADMIN, Role.OWNER)
def airframe_import_execute(aircraft_id: int) -> ResponseReturnValue:
    from models import (  # pyright: ignore[reportMissingImports]
        AirframeImportBatch,
        AirframeImportMapping,
    )
    from pilots.logbook_import import (  # pyright: ignore[reportMissingImports]
        parse_duration_value,
        parse_file,
    )

    from flights.airframe_import import (  # pyright: ignore[reportMissingImports]
        AIRFRAME_TARGET_FIELDS,
        aircraft_tank_capacity_l,
        execute_airframe_import,
        find_conflicting_airframe_rows,
        merge_airframe_into_existing,
        split_airframe_auto_merges,
    )

    ac = _get_aircraft_or_404(aircraft_id)
    meta = session.get(_AIRFRAME_IMPORT_SESSION_KEY)
    if not meta or meta.get("aircraft_id") != ac.id:
        flash(_("Import session expired. Please upload the file again."), "warning")
        return redirect(url_for("flights.airframe_import_upload", aircraft_id=ac.id))

    tmp_path: str = meta["tmp_path"]
    original_filename: str = meta["original_filename"]
    norm_cols: list[str] = meta["norm_cols"]
    fingerprint: str = meta["fingerprint"]

    if not os.path.isfile(tmp_path):
        flash(_("Temporary file not found. Please upload the file again."), "warning")
        session.pop(_AIRFRAME_IMPORT_SESSION_KEY, None)
        return redirect(url_for("flights.airframe_import_upload", aircraft_id=ac.id))

    mapping: dict[str, str] = {}
    for col in norm_cols:
        val = request.form.get(f"mapping_{col}", "ignore").strip()
        mapping[col] = val if val in AIRFRAME_TARGET_FIELDS else "ignore"

    is_historical = bool(request.form.get("is_historical"))

    with open(tmp_path, "rb") as fh:
        data = fh.read()
    try:
        parsed = parse_file(data, original_filename)
    except ValueError as exc:
        flash(str(exc), "danger")
        _airframe_cleanup_tmp()
        return redirect(url_for("flights.airframe_import_upload", aircraft_id=ac.id))

    if "date" not in mapping.values():
        flash(_("You must map at least one column to 'Date'."), "danger")
        return _render_airframe_map(
            ac,
            parsed,
            mapping,
            "alias",
            original_filename,
            is_historical,
        ), 422

    opening_counters = {
        "flight": parse_duration_value(
            request.form.get("ob_flight_counter", "").strip()
        )
        if request.form.get("ob_flight_counter", "").strip()
        else None,
        "engine": parse_duration_value(
            request.form.get("ob_engine_counter", "").strip()
        )
        if request.form.get("ob_engine_counter", "").strip()
        else None,
    }

    mapping_record = None
    for m in AirframeImportMapping.query.filter_by(tenant_id=ac.tenant_id).all():
        if m.source_fingerprint == fingerprint:
            m.column_mapping = _json.dumps(mapping)
            mapping_record = m
            break
    if mapping_record is None:
        mapping_record = AirframeImportMapping(
            tenant_id=ac.tenant_id,
            source_fingerprint=fingerprint,
            column_mapping=_json.dumps(mapping),
            source_columns=_json.dumps(norm_cols),
            created_at=_datetime.now(UTC),
        )
        db.session.add(mapping_record)
    db.session.flush()

    batch = AirframeImportBatch(
        aircraft_id=ac.id,
        mapping_id=mapping_record.id,
        source_filename=original_filename,
        imported_at=_datetime.now(UTC),
        is_historical=is_historical,
    )
    db.session.add(batch)
    db.session.flush()

    resolved_opening_counters = (
        opening_counters
        if any(v is not None for v in opening_counters.values())
        else None
    )

    # Rows that look like they might be an edited version of an existing
    # flight (score >= _CANDIDATE_MIN_SCORE) need a human decision, not a
    # guess — carve them out of this pass and route them through the
    # interactive review step below instead of silently importing or
    # skipping them.
    all_conflicts = find_conflicting_airframe_rows(parsed, mapping, ac.id)
    # A row whose only match is the same flight logged from the pilot side
    # (e.g. a personal-logbook import) just completes it — merged straight
    # away, no decision needed.
    auto_merges, conflicts = split_airframe_auto_merges(all_conflicts, ac)
    for auto_conflict, existing_id in auto_merges:
        merge_airframe_into_existing(
            db.session.get(Flight, existing_id),
            auto_conflict.fields,
            auto_conflict.crew_name,
            fill_only=True,
        )

    result = execute_airframe_import(
        parsed=parsed,
        mapping=mapping,
        aircraft=ac,
        batch_id=batch.id,
        opening_counters=resolved_opening_counters,
        skip_row_nums={c.row_num for c in all_conflicts},
    )
    batch.row_count = result.imported
    batch.subtotal_count = result.subtotals
    batch.skipped_count = len(result.skipped)
    batch.warning_count = len(result.continuity_warnings)
    batch.has_opening_counters = result.has_opening_counters
    db.session.commit()

    if result.fuel_filled:
        flash(
            ngettext(
                "Fuel figures were added to one flight already in the log.",
                "Fuel figures were added to %(n)d flights already in the log.",
                result.fuel_filled,
                n=result.fuel_filled,
            ),
            "info",
        )
    if result.parse_warnings:
        # Same message as the pilot logbook import (pilots/routes.py).
        n_warn = len(result.parse_warnings)
        examples = "; ".join(
            f"row {r}, {target}: {raw}"
            for r, _col, target, raw in result.parse_warnings[:3]
        )
        if n_warn > 3:
            examples += f" … +{n_warn - 3}"
        flash(
            ngettext(
                "One cell value could not be parsed and was imported as blank: %(examples)s",
                "%(n)d cell values could not be parsed and were imported as blank: %(examples)s",
                n_warn,
                n=n_warn,
                examples=examples,
            ),
            "warning",
        )
    if "fuel_remaining_by_tank" in mapping.values() and not ac.fuel_tanks:
        flash(
            _(
                "Fuel left per tank was not imported: this aircraft has no fuel "
                "tanks configured. Add its tanks on the aircraft's edit page, in "
                "the same order as in the log, then import the file again."
            ),
            "warning",
        )
    if "fuel_remaining_fraction" in mapping.values() and not aircraft_tank_capacity_l(
        ac
    ):
        flash(
            _(
                "Fuel left was not imported: this aircraft has no fuel tank "
                "capacity configured to convert it into litres. Add its tanks "
                "on the aircraft's edit page, then import the file again."
            ),
            "warning",
        )

    if auto_merges:
        flash(
            ngettext(
                "One row matched a flight already in a pilot logbook and was "
                "merged into it.",
                "%(n)d rows matched a flight already in a pilot logbook and "
                "were merged into it.",
                len(auto_merges),
                n=len(auto_merges),
            ),
            "info",
        )

    if conflicts:
        # Defer activity logging and tmp-file cleanup until every conflict
        # is resolved — _finalize_airframe_import_review does both, covering
        # entries added during review as well as the ones just committed.
        session[_AIRFRAME_IMPORT_REVIEW_SESSION_KEY] = {
            "aircraft_id": ac.id,
            "tmp_path": tmp_path,
            "original_filename": original_filename,
            "mapping": mapping,
            "batch_id": batch.id,
            "resolved": {},
            "auto_merged": [c.row_num for c, _eid in auto_merges],
        }
        session.pop(_AIRFRAME_IMPORT_SESSION_KEY, None)
        session.modified = True

        flash(
            _(
                "%(imported)d flights imported so far. %(n)d rows look like "
                "they might already be in this aircraft's log with "
                "different data — please review them below.",
                imported=result.imported,
                n=len(conflicts),
            ),
            "info",
        )
        if result.duplicates:
            detail = "; ".join(
                f"row {r}: {reason}" for r, reason in result.duplicates[:5]
            )
            if len(result.duplicates) > 5:
                detail += f" … and {len(result.duplicates) - 5} more"
            flash(
                _(
                    "Rows already in this aircraft's log, skipped: %(detail)s",
                    detail=detail,
                ),
                "info",
            )
        if result.skipped:
            detail = "; ".join(f"row {r}: {reason}" for r, reason in result.skipped[:5])
            if len(result.skipped) > 5:
                detail += f" … and {len(result.skipped) - 5} more"
            flash(_("Skipped rows: %(detail)s", detail=detail), "warning")

        return redirect(url_for("flights.airframe_import_review", aircraft_id=ac.id))

    activity(
        "flights.airframe_import",
        aircraft_id=ac.id,
        batch_id=batch.id,
        imported=result.imported,
    )
    _airframe_cleanup_tmp()

    # Duplicates are a normal, expected outcome — e.g. re-uploading a
    # spreadsheet after appending a few new flights — not an error, so these
    # messages stay in the "success"/"info" register rather than "warning".
    if result.imported == 0 and result.duplicates:
        flash(
            _(
                "All flights in this file were already in this aircraft's "
                "log — nothing new was imported."
            ),
            "success",
        )
    else:
        n_dup = len(result.duplicates)
        if result.duplicates:
            parts = [
                ngettext(
                    "Import complete: one new flight imported.",
                    "Import complete: %(n)d new flights imported.",
                    result.imported,
                    n=result.imported,
                ),
                ngettext(
                    "One row was already in this aircraft's log and was skipped.",
                    "%(n)d rows were already in this aircraft's log and were skipped.",
                    n_dup,
                    n=n_dup,
                ),
            ]
        elif result.imported:
            parts = [
                ngettext(
                    "Import complete: one flight imported.",
                    "Import complete: %(n)d flights imported.",
                    result.imported,
                    n=result.imported,
                )
            ]
        else:
            parts = [_("Import complete: no flights imported.")]
        flash(" ".join(parts + _skipped_rows_summary(result)), "success")
    if result.duplicates:
        detail = "; ".join(f"row {r}: {reason}" for r, reason in result.duplicates[:5])
        if len(result.duplicates) > 5:
            detail += f" … and {len(result.duplicates) - 5} more"
        flash(
            _(
                "Rows already in this aircraft's log, skipped: %(detail)s",
                detail=detail,
            ),
            "info",
        )
    if result.continuity_warnings:
        detail = "; ".join(
            _(
                "row %(row)d: %(kind)s counter starts at %(got).1f but the previous "
                "entry ended at %(prev).1f",
                row=row,
                kind=kind,
                got=got,
                prev=prev,
            )
            for row, kind, prev, got in result.continuity_warnings[:5]
        )
        if len(result.continuity_warnings) > 5:
            detail += _(" … and %(n)d more", n=len(result.continuity_warnings) - 5)
        flash(_("Counter continuity warnings: %(detail)s", detail=detail), "warning")
    if result.skipped:
        detail = "; ".join(f"row {r}: {reason}" for r, reason in result.skipped[:5])
        if len(result.skipped) > 5:
            detail += f" … and {len(result.skipped) - 5} more"
        flash(_("Skipped rows: %(detail)s", detail=detail), "warning")

    return redirect(url_for("flights.list_flights", aircraft_id=ac.id))


def _airframe_review_excluded_rows(state: dict[str, Any]) -> set[int]:
    """Rows the review step no longer offers: already resolved, or merged
    automatically when the import ran."""
    return {int(k) for k in state.get("resolved", {})} | set(
        state.get("auto_merged", [])
    )


def _finalize_airframe_import_review(
    ac: Aircraft, state: dict[str, Any]
) -> ResponseReturnValue:
    """Common tail once every conflict row from a review has a decision:
    activity log, tmp-file/session cleanup, summary flash, redirect — the
    same shape as the no-conflicts tail of airframe_import_execute above."""
    from models import AirframeImportBatch  # pyright: ignore[reportMissingImports]

    batch_id: int = state["batch_id"]
    tmp_path: str = state["tmp_path"]
    batch = db.session.get(AirframeImportBatch, batch_id)

    activity(
        "flights.airframe_import",
        aircraft_id=ac.id,
        batch_id=batch_id,
        imported=batch.row_count if batch else 0,
    )

    with contextlib.suppress(OSError):
        os.remove(tmp_path)
    session.pop(_AIRFRAME_IMPORT_REVIEW_SESSION_KEY, None)

    resolved: dict[str, str] = state.get("resolved", {})
    kept = sum(1 for d in resolved.values() if d == "keep")
    overwritten = sum(1 for d in resolved.values() if d.startswith("overwrite:"))
    added_new = sum(1 for d in resolved.values() if d == "new")

    flash(
        _(
            "Review complete: %(overwritten)d flights updated, %(new)d "
            "imported as new, %(kept)d left unchanged.",
            overwritten=overwritten,
            new=added_new,
            kept=kept,
        ),
        "success",
    )

    return redirect(url_for("flights.list_flights", aircraft_id=ac.id))


@flights_bp.route("/aircraft/<aircraft_ref:aircraft_id>/flights/import/review")
@login_required
@require_role(Role.ADMIN, Role.OWNER)
def airframe_import_review(aircraft_id: int) -> ResponseReturnValue:
    from pilots.logbook_import import (
        parse_file,  # pyright: ignore[reportMissingImports]
    )

    from flights.airframe_import import (
        find_conflicting_airframe_rows,  # pyright: ignore[reportMissingImports]
    )

    ac = _get_aircraft_or_404(aircraft_id)
    state = session.get(_AIRFRAME_IMPORT_REVIEW_SESSION_KEY)
    if not state or state.get("aircraft_id") != ac.id:
        flash(_("Import session expired. Please upload the file again."), "warning")
        return redirect(url_for("flights.airframe_import_upload", aircraft_id=ac.id))

    tmp_path: str = state["tmp_path"]
    if not os.path.isfile(tmp_path):
        flash(_("Temporary file not found. Please upload the file again."), "warning")
        session.pop(_AIRFRAME_IMPORT_REVIEW_SESSION_KEY, None)
        return redirect(url_for("flights.airframe_import_upload", aircraft_id=ac.id))

    mapping: dict[str, str] = state["mapping"]
    resolved: dict[str, str] = state.get("resolved", {})

    with open(tmp_path, "rb") as fh:
        data = fh.read()
    try:
        parsed = parse_file(data, state["original_filename"])
    except ValueError:
        session.pop(_AIRFRAME_IMPORT_REVIEW_SESSION_KEY, None)
        return redirect(url_for("flights.airframe_import_upload", aircraft_id=ac.id))

    exclude_row_nums = _airframe_review_excluded_rows(state)
    conflicts = find_conflicting_airframe_rows(
        parsed, mapping, ac.id, exclude_row_nums=exclude_row_nums
    )

    if not conflicts:
        return _finalize_airframe_import_review(ac, state)

    candidate_ids = {cid for c in conflicts for _score, cid in c.candidates}
    candidate_entries: dict[int, Flight] = (
        {e.id: e for e in Flight.query.filter(Flight.id.in_(candidate_ids))}
        if candidate_ids
        else {}
    )

    rows = [
        {
            "row_num": c.row_num,
            "fields": c.fields,
            "crew_name": c.crew_name,
            "candidates": [
                {"id": cid, "score": score, "entry": candidate_entries.get(cid)}
                for score, cid in c.candidates
            ],
        }
        for c in conflicts
    ]

    return render_template(
        "flights/airframe_import_review.html",
        aircraft=ac,
        rows=rows,
        resolved_count=len(resolved),
        total_count=len(resolved) + len(conflicts),
    )


@flights_bp.route(
    "/aircraft/<aircraft_ref:aircraft_id>/flights/import/review/resolve",
    methods=["POST"],
)
@login_required
@require_role(Role.ADMIN, Role.OWNER)
def airframe_import_review_resolve(aircraft_id: int) -> ResponseReturnValue:
    from pilots.logbook_import import (
        parse_file,  # pyright: ignore[reportMissingImports]
    )

    from flights.airframe_import import (  # pyright: ignore[reportMissingImports]
        AirframeConflictRow,
        _fields_to_flight_entry_kwargs,
        find_conflicting_airframe_rows,
        merge_airframe_into_existing,
    )

    ac = _get_aircraft_or_404(aircraft_id)
    state = session.get(_AIRFRAME_IMPORT_REVIEW_SESSION_KEY)
    if not state or state.get("aircraft_id") != ac.id:
        flash(_("Import session expired. Please upload the file again."), "warning")
        return redirect(url_for("flights.airframe_import_upload", aircraft_id=ac.id))

    tmp_path: str = state["tmp_path"]
    mapping: dict[str, str] = state["mapping"]
    resolved: dict[str, str] = state.get("resolved", {})

    try:
        row_num = int(request.form.get("row_num", ""))
    except (ValueError, TypeError):
        flash(_("Invalid row number."), "danger")
        return redirect(url_for("flights.airframe_import_review", aircraft_id=ac.id))

    if str(row_num) in resolved:
        flash(_("This row has already been resolved."), "info")
        return redirect(url_for("flights.airframe_import_review", aircraft_id=ac.id))

    if not os.path.isfile(tmp_path):
        flash(_("Temporary file not found. Please upload the file again."), "warning")
        session.pop(_AIRFRAME_IMPORT_REVIEW_SESSION_KEY, None)
        return redirect(url_for("flights.airframe_import_upload", aircraft_id=ac.id))

    with open(tmp_path, "rb") as fh:
        data = fh.read()
    try:
        parsed = parse_file(data, state["original_filename"])
    except ValueError:
        session.pop(_AIRFRAME_IMPORT_REVIEW_SESSION_KEY, None)
        return redirect(url_for("flights.airframe_import_upload", aircraft_id=ac.id))

    exclude_row_nums = _airframe_review_excluded_rows(state)
    conflicts = find_conflicting_airframe_rows(
        parsed, mapping, ac.id, exclude_row_nums=exclude_row_nums
    )
    conflict: AirframeConflictRow | None = next(
        (c for c in conflicts if c.row_num == row_num), None
    )
    if conflict is None:
        flash(_("Invalid row number."), "danger")
        return redirect(url_for("flights.airframe_import_review", aircraft_id=ac.id))

    decision = request.form.get("decision", "")
    candidate_ids = {cid for _score, cid in conflict.candidates}

    if decision == "keep":
        pass  # the freshly-parsed row is discarded; the existing entry is untouched
    elif decision.startswith("overwrite:"):
        try:
            existing_id = int(decision.split(":", 1)[1])
        except ValueError:
            existing_id = -1
        if existing_id not in candidate_ids:
            flash(_("Invalid selection."), "danger")
            return redirect(
                url_for("flights.airframe_import_review", aircraft_id=ac.id)
            )
        existing = Flight.query.filter_by(id=existing_id, aircraft_id=ac.id).first()
        if existing is None:
            # candidate_ids just came from a live query for this aircraft in
            # the same request — only a concurrent delete reaches this.
            abort(404)  # pragma: no cover
        # Replace with the row's values — see merge_airframe_into_existing
        # for what's deliberately left alone. id and
        # airframe_import_batch_id are never touched, so this entry stays
        # outside the *current* batch's rollback (it wasn't created by it).
        merge_airframe_into_existing(
            existing, conflict.fields, conflict.crew_name, fill_only=False
        )
        db.session.commit()
    elif decision == "new":
        from models import AirframeImportBatch  # pyright: ignore[reportMissingImports]

        batch_id: int = state["batch_id"]
        fe = Flight(
            aircraft_id=ac.id,
            airframe_import_batch_id=batch_id,
            source="import",
            pic_name=conflict.crew_name,
            **_fields_to_flight_entry_kwargs(conflict.fields),
        )
        db.session.add(fe)
        db.session.flush()
        batch = db.session.get(AirframeImportBatch, batch_id)
        if batch is not None:
            batch.row_count += 1
        else:
            current_app.logger.debug(  # pragma: no cover — batch was just created
                "airframe_import_review_resolve: batch %s vanished before resolve",
                batch_id,
            )
        db.session.commit()
    else:
        flash(_("Invalid decision."), "danger")
        return redirect(url_for("flights.airframe_import_review", aircraft_id=ac.id))

    resolved[str(row_num)] = decision
    state["resolved"] = resolved
    session[_AIRFRAME_IMPORT_REVIEW_SESSION_KEY] = state
    session.modified = True

    remaining = find_conflicting_airframe_rows(
        parsed, mapping, ac.id, exclude_row_nums=_airframe_review_excluded_rows(state)
    )
    if not remaining:
        return _finalize_airframe_import_review(ac, state)

    return redirect(url_for("flights.airframe_import_review", aircraft_id=ac.id))


@flights_bp.route(
    "/aircraft/<aircraft_ref:aircraft_id>/flights/import/review/resolve-all",
    methods=["POST"],
)
@login_required
@require_role(Role.ADMIN, Role.OWNER)
def airframe_import_review_resolve_all(aircraft_id: int) -> ResponseReturnValue:
    """Apply one decision to every row still on the review page: overwrite
    each with its best match (see plan_bulk_overwrites), or keep the
    aircraft's log as it is for all of them. Rows already decided one by
    one are untouched — they're no longer on the page."""
    from pilots.logbook_import import (  # pyright: ignore[reportMissingImports]
        parse_file,
        plan_bulk_overwrites,
    )

    from flights.airframe_import import (  # pyright: ignore[reportMissingImports]
        AirframeConflictRow,
        find_conflicting_airframe_rows,
        merge_airframe_into_existing,
    )

    ac = _get_aircraft_or_404(aircraft_id)
    review_url = url_for("flights.airframe_import_review", aircraft_id=ac.id)
    upload_url = url_for("flights.airframe_import_upload", aircraft_id=ac.id)
    state = session.get(_AIRFRAME_IMPORT_REVIEW_SESSION_KEY)
    if not state or state.get("aircraft_id") != ac.id:
        flash(_("Import session expired. Please upload the file again."), "warning")
        return redirect(upload_url)

    decision = request.form.get("decision", "")
    if decision not in ("overwrite", "keep"):
        flash(_("Invalid decision."), "danger")
        return redirect(review_url)

    tmp_path: str = state["tmp_path"]
    if not os.path.isfile(tmp_path):
        flash(_("Temporary file not found. Please upload the file again."), "warning")
        session.pop(_AIRFRAME_IMPORT_REVIEW_SESSION_KEY, None)
        return redirect(upload_url)

    with open(tmp_path, "rb") as fh:
        data = fh.read()
    try:
        parsed = parse_file(data, state["original_filename"])
    except ValueError:
        session.pop(_AIRFRAME_IMPORT_REVIEW_SESSION_KEY, None)
        return redirect(upload_url)

    mapping: dict[str, str] = state["mapping"]
    resolved: dict[str, str] = state.get("resolved", {})
    conflicts = find_conflicting_airframe_rows(
        parsed, mapping, ac.id, exclude_row_nums=_airframe_review_excluded_rows(state)
    )

    if decision == "keep":
        for conflict in conflicts:
            resolved[str(conflict.row_num)] = "keep"
        left: list[AirframeConflictRow] = []
    else:
        planned, left = plan_bulk_overwrites(conflicts, resolved)
        for conflict, existing_id in planned:
            existing = Flight.query.filter_by(id=existing_id, aircraft_id=ac.id).first()
            if existing is None:
                # Candidates come from a live query for this aircraft in this
                # same request — only a concurrent delete reaches this.
                abort(404)  # pragma: no cover
            # Same as the per-row "overwrite" (see airframe_import_review_resolve).
            merge_airframe_into_existing(
                existing, conflict.fields, conflict.crew_name, fill_only=False
            )
            resolved[str(conflict.row_num)] = f"overwrite:{existing_id}"
        db.session.commit()

    state["resolved"] = resolved
    session[_AIRFRAME_IMPORT_REVIEW_SESSION_KEY] = state
    session.modified = True

    if left:
        flash(
            ngettext(
                "One row's best match was already used by another row — please "
                "decide on it below.",
                "%(n)d rows' best matches were already used by other rows — "
                "please decide on them below.",
                len(left),
                n=len(left),
            ),
            "warning",
        )

    remaining = find_conflicting_airframe_rows(
        parsed, mapping, ac.id, exclude_row_nums=_airframe_review_excluded_rows(state)
    )
    if not remaining:
        return _finalize_airframe_import_review(ac, state)
    return redirect(review_url)


@flights_bp.route(
    "/aircraft/<aircraft_ref:aircraft_id>/flights/import/<int:batch_id>/rollback",
    methods=["POST"],
)
@login_required
@require_role(Role.ADMIN, Role.OWNER)
def airframe_import_rollback(aircraft_id: int, batch_id: int) -> ResponseReturnValue:
    from models import AirframeImportBatch  # pyright: ignore[reportMissingImports]

    ac = _get_aircraft_or_404(aircraft_id)
    batch = db.session.get(AirframeImportBatch, batch_id)
    if not batch or batch.aircraft_id != ac.id:
        abort(404)

    actor_id = session.get("user_id")
    entries = Flight.query.filter_by(airframe_import_batch_id=batch.id).all()
    # Rows a pilot has since confirmed in their logbook are detached instead
    # of deleted, so undoing the import never removes pilot hours.
    kept = sum(not remove_from_aircraft_log(fe, actor_id) for fe in entries)
    db.session.delete(batch)
    db.session.commit()

    flash(
        _(
            "Import deleted: %(n)d flight entries removed.",
            n=len(entries) - kept,
        ),
        "success",
    )
    flash_kept_in_pilot_logbooks(kept)
    return redirect(url_for("flights.airframe_import_upload", aircraft_id=ac.id))


@flights_bp.route(
    "/aircraft/<aircraft_ref:aircraft_id>/flights/import/<int:batch_id>/toggle-historical",
    methods=["POST"],
)
@login_required
@require_role(Role.ADMIN, Role.OWNER)
def airframe_import_toggle_historical(
    aircraft_id: int, batch_id: int
) -> ResponseReturnValue:
    from models import AirframeImportBatch  # pyright: ignore[reportMissingImports]

    ac = _get_aircraft_or_404(aircraft_id)
    batch = db.session.get(AirframeImportBatch, batch_id)
    if not batch or batch.aircraft_id != ac.id:
        abort(404)

    batch.is_historical = not batch.is_historical
    db.session.commit()

    if batch.is_historical:
        flash(
            _(
                "Import marked as historical: edits to its flights will no "
                "longer be blocked by validation on old, imprecise values."
            ),
            "success",
        )
    else:
        flash(
            _(
                "Import no longer marked as historical: edits to its "
                "flights are now subject to the normal validation rules."
            ),
            "success",
        )
    return redirect(url_for("flights.airframe_import_upload", aircraft_id=ac.id))
