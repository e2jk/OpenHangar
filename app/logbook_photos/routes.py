"""Pending logbook updates from photographed paper logbooks (#689, #694).

The upload form (airframe and/or pilot logbook, one or more spreads of a
left and an optional right page each, #725), the list of pending updates and discarding one. With the
logbook reader enabled, the airframe photos are read in the background and
the proposed rows shown (#695); the full review screen (#696) comes next.
"""

import io
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from flask import (
    Blueprint,
    abort,
    current_app,
    flash,
    make_response,
    redirect,
    render_template,
    request,
    send_from_directory,
    session,
    url_for,
)
from flask.typing import ResponseReturnValue  # pyright: ignore[reportMissingImports]
from flask_babel import gettext as _
from flights import grid  # pyright: ignore[reportMissingImports]
from models import (  # pyright: ignore[reportMissingImports]
    Flight,
    LogbookPhoto,
    LogbookPhotoUpdate,
    LogbookPhotoUpdateStatus,
    db,
)
from PIL import Image
from services import (  # pyright: ignore[reportMissingImports]
    images,
    logbook_photo_retention,
    logbook_reader,
)
from utils import (  # pyright: ignore[reportMissingImports]
    accessible_aircraft,
    current_membership,
    db_id,
    login_required,
    require_pilot_access,
    user_can_access_aircraft,
)

from logbook_photos import grid_view, review  # pyright: ignore[reportMissingImports]

logbook_photos_bp = Blueprint("logbook_photos", __name__)

# Logbook pages keep more pixels than other photos: the handwriting must stay readable.
_MAX_SIDE = 4096
BOOKS = ("airframe", "pilot")
SLOTS = ("left", "right")
# Spreads of each logbook one update can hold (#725), read in order.
SPREADS = 4


def _field(book: str, slot: str, spread: int) -> str:
    """A photo's form field: "airframe_left" for the first spread,
    "airframe_left_2" for the second, and so on."""
    return f"{book}_{slot}" if spread == 1 else f"{book}_{slot}_{spread}"


def _folder() -> Path:
    return (
        Path(current_app.config.get("UPLOAD_FOLDER", "/data/uploads"))
        / "logbook-photos"
    )


def _photos(update: LogbookPhotoUpdate) -> list[LogbookPhoto]:
    photos: list[LogbookPhoto] = (
        LogbookPhoto.query.filter_by(update_id=update.id)
        .order_by(LogbookPhoto.id)
        .all()
    )
    return photos


@logbook_photos_bp.app_template_global()
def pending_photo_updates() -> int:
    """How many pending logbook-photo updates the signed-in user has: a
    template function, so it only costs a query on the pages that show it."""
    membership = current_membership()
    if membership is None:
        return 0
    count: int = LogbookPhotoUpdate.query.filter_by(
        tenant_id=membership.tenant_id,
        created_by_user_id=session.get("user_id"),
        status=LogbookPhotoUpdateStatus.PENDING,
    ).count()
    return count


def _start_reading(update: LogbookPhotoUpdate) -> None:
    """Queue the reading of the photos (both logbooks together), when the
    reader is enabled."""
    books = {p.book for p in _photos(update)}
    if logbook_reader.reader_url() is None or not (
        "pilot" in books or ("airframe" in books and update.aircraft_id is not None)
    ):
        return
    update.reading_status = logbook_reader.ReadingStatus.QUEUED
    update.reading_error = None
    db.session.commit()
    logbook_reader.start(update.id)


def _own_update(update_id: int) -> LogbookPhotoUpdate:
    """A pending update of the signed-in user in this hangar, or 404."""
    membership = current_membership()
    update = db.session.get(LogbookPhotoUpdate, update_id)
    if (
        update is None
        or membership is None
        or update.tenant_id != membership.tenant_id
        or update.created_by_user_id != session.get("user_id")
    ):
        abort(404)
    return update


@logbook_photos_bp.route("/logbook-photos/")
@login_required
@require_pilot_access
def pending() -> ResponseReturnValue:
    # require_pilot_access already refused anyone without a membership here.
    membership = current_membership()
    updates = (
        LogbookPhotoUpdate.query.filter_by(
            tenant_id=membership.tenant_id,
            created_by_user_id=session.get("user_id"),
            status=LogbookPhotoUpdateStatus.PENDING,
        )
        .order_by(LogbookPhotoUpdate.created_at.desc())
        .all()
    )
    return render_template("logbook_photos/pending.html", updates=updates)


def _new_page(aircraft: list[Any]) -> str:
    return render_template(
        "logbook_photos/new.html", aircraft=aircraft, spreads=range(2, SPREADS + 1)
    )


@logbook_photos_bp.route("/logbook-photos/new", methods=["GET", "POST"])
@login_required
@require_pilot_access
def new() -> ResponseReturnValue:
    membership = current_membership()  # present: see pending()
    aircraft = accessible_aircraft(membership.tenant_id).all()
    if request.method == "GET":
        return _new_page(aircraft)

    aircraft_id = request.form.get("aircraft_id", type=db_id)
    chosen: dict[tuple[str, int, str], Any] = {}
    for book in BOOKS:
        spread = 0  # spreads left empty are skipped: the next one moves up
        for n in range(1, SPREADS + 1):
            files = {slot: request.files.get(_field(book, slot, n)) for slot in SLOTS}
            picked = {
                slot: f for slot, f in files.items() if f is not None and f.filename
            }
            if picked:
                spread += 1
                for slot, upload in picked.items():
                    chosen[(book, spread, slot)] = upload
    if not chosen:
        flash(_("Add at least one photo of a logbook page."), "warning")
        return _new_page(aircraft), 400
    if any(book == "airframe" for book, _n, _slot in chosen) and (
        aircraft_id is None or not user_can_access_aircraft(aircraft_id)
    ):
        flash(_("Choose the aircraft whose logbook you photographed."), "warning")
        return _new_page(aircraft), 400

    stored: list[tuple[str, int, str, str]] = []
    try:
        for (book, spread, slot), upload in chosen.items():
            data = images.clean_photo(upload, max_side=_MAX_SIDE)
            # A lone photo of a spread holds the whole spread: keep it as "left".
            alone = sum(1 for b, n, _s in chosen if (b, n) == (book, spread)) == 1
            stored.append(
                (
                    book,
                    spread,
                    "left" if alone else slot,
                    images.store(_folder(), data),
                )
            )
    except images.PhotoError as exc:
        for *_key, name in stored:
            (_folder() / name).unlink(missing_ok=True)
        flash(str(exc), "warning")
        return _new_page(aircraft), 400

    update = LogbookPhotoUpdate(
        tenant_id=membership.tenant_id,
        created_by_user_id=session["user_id"],
        aircraft_id=aircraft_id
        if any(b == "airframe" for b, *_rest in stored)
        else None,
    )
    db.session.add(update)
    db.session.flush()
    for b, n, s, name in stored:
        db.session.add(
            LogbookPhoto(update_id=update.id, book=b, spread=n, slot=s, filename=name)
        )
    db.session.commit()
    _start_reading(update)
    flash(_("Photos saved. Review them when you're ready, on any device."), "success")
    return redirect(url_for("logbook_photos.detail", update_id=update.id))


def _result(update: LogbookPhotoUpdate) -> dict[str, Any]:
    """The stored reading (both books), empty while not read."""
    if update.reading_status != logbook_reader.ReadingStatus.DONE:
        return {}
    return review.normalise(json.loads(update.reading_result or "[]"))


def _snippets(update: LogbookPhotoUpdate) -> list[str]:
    result = _result(update)
    return [
        r["snippet"]
        for book in ("airframe", "pilot")
        for r in result.get(book) or []
        if r.get("snippet")
    ]


def _last_recorded(update: LogbookPhotoUpdate) -> dict[str, Any]:
    """Where OpenHangar's logbooks stop, for the books photographed: the
    aircraft's last flight with counters, the pilot's last flight."""
    books = {p.book for p in _photos(update)}
    last: dict[str, Any] = {}
    if "airframe" in books and update.aircraft_id is not None:
        last["airframe"] = (
            Flight.query.filter(
                Flight.aircraft_id == update.aircraft_id,
                Flight.flight_time_counter_end.isnot(None),
            )
            .order_by(Flight.date.desc(), Flight.id.desc())
            .first()
        )
    if "pilot" in books:
        uid = update.created_by_user_id
        last["pilot"] = (
            Flight.query.filter(
                db.or_(Flight.pic_user_id == uid, Flight.second_crew_user_id == uid)
            )
            .order_by(Flight.date.desc(), Flight.id.desc())
            .first()
        )
    return last


def _review_page(
    update: LogbookPhotoUpdate,
    groups: dict[str, dict[str, list[review.Row]]] | None,
    form: Any = None,
    errors: dict[str, str] | None = None,
    status: int = 200,
) -> ResponseReturnValue:
    result = _result(update)
    return (
        render_template(
            "logbook_photos/detail.html",
            update=update,
            groups=groups,
            book_errors=result.get("errors") or {},
            corners_ignored=result.get("corners_ignored") or [],
            last_recorded=_last_recorded(update) if groups is not None else {},
            form=form or {},
            errors=errors or {},
            labels=review.labels(),
            columns=review.COLUMNS,
            pilot_extra=review.PILOT_EXTRA,
            reader_enabled=logbook_reader.reader_url() is not None,
            originals_kept_until=logbook_photo_retention.kept_until(update),
        ),
        status,
    )


@logbook_photos_bp.route("/logbook-photos/<int:update_id>")
@login_required
@require_pilot_access
def detail(update_id: int) -> ResponseReturnValue:
    update = _own_update(update_id)
    done = update.reading_status == logbook_reader.ReadingStatus.DONE
    groups = review.build(_result(update), update.aircraft_id) if done else None
    return _review_page(update, groups)


def _can_save(update: LogbookPhotoUpdate, result: dict[str, Any]) -> bool:
    """A reading to review and save: read, not saved yet, and (for an
    airframe logbook) on an aircraft the user can still log flights on."""
    return bool(result) and (
        update.status == LogbookPhotoUpdateStatus.PENDING
        and not (
            result.get("airframe")
            and (
                update.aircraft_id is None
                or not user_can_access_aircraft(update.aircraft_id)
            )
        )
    )


@logbook_photos_bp.route("/logbook-photos/<int:update_id>/save", methods=["POST"])
@login_required
@require_pilot_access
def save(update_id: int) -> ResponseReturnValue:
    update = _own_update(update_id)
    result = _result(update)
    if not _can_save(update, result):
        return redirect(url_for("logbook_photos.detail", update_id=update.id))
    groups = review.build(result, update.aircraft_id)
    outcome, changes = review.save(
        groups, request.form, update.aircraft_id, session["user_id"]
    )
    if outcome.errors:
        flash(_("Some values need a correction: nothing was saved."), "warning")
        return _review_page(update, groups, request.form, outcome.errors, 400)
    for flight in outcome.created:
        flight.logbook_photo_update_id = update.id  # the pages stay with it
        db.session.add(flight)
    review.apply(changes, session["user_id"])
    update.status = LogbookPhotoUpdateStatus.SAVED
    update.saved_at = datetime.now(UTC)  # its originals go some months later
    db.session.commit()
    flash(
        _(
            "Flights added: %(added)s. Recorded flights completed: %(completed)s.",
            added=len(outcome.created),
            completed=outcome.completed,
        ),
        "success",
    )
    if update.aircraft_id is not None and result.get("airframe"):
        return redirect(url_for("flights.list_flights", aircraft_id=update.aircraft_id))
    return redirect(url_for("pilots.logbook"))


# ── The same reading in the several-flights grid (#885) ─────────────────────


def _grid_page(
    update: LogbookPhotoUpdate,
    groups: dict[str, dict[str, list[review.Row]]],
    lines: list[dict[str, str]],
    metas: list[grid_view.Meta],
    form: Any = None,
    errors: dict[str, str] | None = None,
    status: int = 200,
) -> ResponseReturnValue:
    from flights.routes import grid_context  # pyright: ignore[reportMissingImports]

    fleet = accessible_aircraft(update.tenant_id).all()
    # One empty line after what was read, for a flight the photos missed.
    if not lines or grid.used(lines[-1]) or metas[-1].key:
        lines = [*lines, {}]
        metas = [*metas, grid_view.Meta()]
    return (
        render_template(
            "logbook_photos/grid.html",
            update=update,
            metas=metas,
            form=form or {},
            **grid_context(fleet, lines, errors or {}),
        ),
        status,
    )


@logbook_photos_bp.route("/logbook-photos/<int:update_id>/grid")
@login_required
@require_pilot_access
def grid_page(update_id: int) -> ResponseReturnValue:
    update = _own_update(update_id)
    result = _result(update)
    if not _can_save(update, result):
        return redirect(url_for("logbook_photos.detail", update_id=update.id))
    groups = review.build(result, update.aircraft_id)
    registration = update.aircraft.registration if update.aircraft else ""
    lines, metas = grid_view.build(groups, registration, session["user_id"])
    return _grid_page(update, groups, lines, metas)


@logbook_photos_bp.route("/logbook-photos/<int:update_id>/grid", methods=["POST"])
@login_required
@require_pilot_access
def grid_save(update_id: int) -> ResponseReturnValue:
    from flights.routes import (  # pyright: ignore[reportMissingImports]
        _get_counter_hint,
        apply_pilot_identity,
    )

    update = _own_update(update_id)
    result = _result(update)
    if not _can_save(update, result):
        return redirect(url_for("logbook_photos.detail", update_id=update.id))
    uid = session["user_id"]
    groups = review.build(result, update.aircraft_id)
    fleet = accessible_aircraft(update.tenant_id).all()
    saved = grid_view.save(
        request.form,
        groups,
        {grid.registration_key(ac.registration): ac for ac in fleet},
        _get_counter_hint,
        uid,
    )
    if saved.out.errors:
        db.session.rollback()  # completions of recorded flights included
        flash(_("Some values need a correction: nothing was saved."), "warning")
        metas = grid_view.metas_for(request.form, saved.lines, groups, uid)
        return _grid_page(
            update, groups, saved.lines, metas, request.form, saved.out.errors, 400
        )
    for flight, aircraft, role in saved.out.created:
        flight.source = "import"
        flight.logbook_photo_update_id = update.id  # the pages stay with it
        db.session.add(flight)
        if role != "none":
            apply_pilot_identity(flight, aircraft, uid, role)
    update.status = LogbookPhotoUpdateStatus.SAVED
    update.saved_at = datetime.now(UTC)  # its originals go some months later
    db.session.commit()
    flash(
        _(
            "Flights added: %(added)s. Recorded flights completed: %(completed)s.",
            added=len(saved.out.created),
            completed=len(saved.completed),
        ),
        "success",
    )
    if update.aircraft_id is not None and result.get("airframe"):
        return redirect(url_for("flights.list_flights", aircraft_id=update.aircraft_id))
    return redirect(url_for("pilots.logbook"))


@logbook_photos_bp.route(
    "/logbook-photos/<int:update_id>/<string:book>/rows/<int:row>.jpg"
)
@login_required
@require_pilot_access
def strip(update_id: int, book: str, row: int) -> ResponseReturnValue:
    """A whole row as photographed (shown under its grid line)."""
    update = _own_update(update_id)
    rows = _result(update).get(book) if book in ("airframe", "pilot") else None
    match = next((r for r in rows or [] if r.get("row") == row), None)
    if match is None or not match.get("snippet"):
        abort(404)
    if not (_folder() / match["snippet"]).is_file():
        abort(404)
    response = send_from_directory(_folder(), match["snippet"], mimetype="image/jpeg")
    response.headers["Cache-Control"] = "private, max-age=3600"
    return response


@logbook_photos_bp.route(
    "/logbook-photos/<int:update_id>/<string:book>/rows/<int:row>/<string:column>.jpg"
)
@login_required
@require_pilot_access
def cell(update_id: int, book: str, row: int, column: str) -> ResponseReturnValue:
    """One cell of a row as photographed, cut from the row's strip."""
    update = _own_update(update_id)
    rows = _result(update).get(book) if book in ("airframe", "pilot") else None
    match = next((r for r in rows or [] if r.get("row") == row), None)
    span = (match or {}).get("columns", {}).get(column)
    if match is None or not match.get("snippet") or span is None:
        abort(404)
    path = _folder() / match["snippet"]
    if not path.is_file():
        abort(404)
    with Image.open(path) as strip:
        x0, x1 = (max(0, min(int(x), strip.width)) for x in span)
        if x1 <= x0:
            abort(404)
        buffer = io.BytesIO()
        strip.crop((x0, 0, x1, strip.height)).convert("RGB").save(
            buffer, "JPEG", quality=85
        )
    response = make_response(buffer.getvalue())
    response.mimetype = "image/jpeg"
    response.headers["Cache-Control"] = "private, max-age=3600"
    return response


# ── Page corners placed by hand (#888) ──────────────────────────────────────


def _default_corners(pages: int) -> list[list[list[float]]]:
    """Where the handles start: a little inside the photo's edges, split
    in the middle for a spread in one photo."""
    if pages == 1:
        return [[[0.08, 0.08], [0.92, 0.08], [0.92, 0.92], [0.08, 0.92]]]
    return [
        [[0.05, 0.08], [0.5, 0.08], [0.5, 0.92], [0.05, 0.92]],
        [[0.5, 0.08], [0.95, 0.08], [0.95, 0.92], [0.5, 0.92]],
    ]


def _parse_corners(text: str | None, pages: int) -> list[list[list[float]]]:
    """The corners sent by the editor: *pages* sets of four points on the
    photo, each a fraction of its width and height. ValueError otherwise."""
    corners = json.loads(text or "")
    if not isinstance(corners, list) or len(corners) != pages:
        raise ValueError("corners for every page")
    out = []
    for quad in corners:
        if not isinstance(quad, list) or len(quad) != 4:
            raise ValueError("four corners per page")
        points = []
        for point in quad:
            if not isinstance(point, list) or len(point) != 2:
                raise ValueError("a corner is two numbers")
            x, y = (float(v) for v in point)
            if not (0 <= x <= 1 and 0 <= y <= 1):
                raise ValueError("a corner off the photo")
            points.append([round(x, 4), round(y, 4)])
        out.append(points)
    return out


@logbook_photos_bp.route(
    "/logbook-photos/<int:update_id>/<string:book>/spreads/<int:spread>/corners",
    methods=["GET", "POST"],
)
@login_required
@require_pilot_access
def corners(update_id: int, book: str, spread: int) -> ResponseReturnValue:
    """Place the corners of the pages of one logbook's spread on its photos
    (one photo: both pages; two photos: one page each), then read again."""
    update = _own_update(update_id)
    photos = sorted(
        (p for p in _photos(update) if p.book == book and p.spread == spread),
        key=lambda p: p.slot != "left",
    )
    if not photos:
        abort(404)
    if update.status != LogbookPhotoUpdateStatus.PENDING:
        return redirect(url_for("logbook_photos.detail", update_id=update.id))
    pages = 2 if len(photos) == 1 else 1
    if request.method == "POST":
        if request.form.get("action") == "clear":
            for photo in photos:
                photo.corners = None
        else:
            try:
                placed = [
                    _parse_corners(request.form.get(f"corners_{p.id}"), pages)
                    for p in photos
                ]
            except (TypeError, ValueError):
                flash(_("The corners could not be read: place them again."), "warning")
                return redirect(
                    url_for(
                        "logbook_photos.corners",
                        update_id=update.id,
                        book=book,
                        spread=spread,
                    )
                )
            for photo, quads in zip(photos, placed, strict=True):
                photo.corners = quads
        db.session.commit()
        if logbook_reader.reader_url() is not None:
            _start_reading(update)
        return redirect(url_for("logbook_photos.detail", update_id=update.id))
    return render_template(
        "logbook_photos/corners.html",
        update=update,
        book=book,
        spread=spread,
        photos=photos,
        pages=pages,
        placed={p.id: p.corners or _default_corners(pages) for p in photos},
        reader_enabled=logbook_reader.reader_url() is not None,
    )


@logbook_photos_bp.route("/logbook-photos/<int:update_id>/read", methods=["POST"])
@login_required
@require_pilot_access
def read_again(update_id: int) -> ResponseReturnValue:
    update = _own_update(update_id)
    if update.reading_status != logbook_reader.ReadingStatus.QUEUED:
        _start_reading(update)
    return redirect(url_for("logbook_photos.detail", update_id=update.id))


@logbook_photos_bp.route("/logbook-photos/<int:update_id>/photos/<int:photo_id>")
@login_required
@require_pilot_access
def photo(update_id: int, photo_id: int) -> ResponseReturnValue:
    update = _own_update(update_id)
    match = next((p for p in _photos(update) if p.id == photo_id), None)
    if match is None:
        abort(404)
    # Once the original is gone (#890), the page straightened from it.
    name = match.page_filename if match.original_trashed_at else match.filename
    if not name:
        abort(404)
    response = send_from_directory(_folder(), name, mimetype="image/jpeg")
    response.headers["Cache-Control"] = "private, max-age=3600"
    return response


@logbook_photos_bp.route("/logbook-photos/<int:update_id>/discard", methods=["POST"])
@login_required
@require_pilot_access
def discard(update_id: int) -> ResponseReturnValue:
    update = _own_update(update_id)
    names = [p.filename for p in _photos(update)]
    names += [p.page_filename for p in _photos(update) if p.page_filename]
    names += _snippets(update)
    db.session.delete(update)
    db.session.commit()
    for name in names:
        (_folder() / name).unlink(missing_ok=True)
    flash(_("Logbook photos discarded."), "success")
    return redirect(url_for("logbook_photos.pending"))
