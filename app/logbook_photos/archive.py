"""The scanned copy of each paper logbook, as one PDF (#690).

A page listing the logbooks with photographed pages, and the PDF of each
(each page once, from its latest photo):
the signed-in pilot's own logbook (private to them), and the airframe
logbook of each aircraft they may access. Built from the logbook-photo
updates' photos (logbook_photos.routes), kept apart from them.
"""

from typing import Any

from flask import (
    Blueprint,
    abort,
    flash,
    make_response,
    redirect,
    render_template,
    session,
    url_for,
)
from flask.typing import ResponseReturnValue  # pyright: ignore[reportMissingImports]
from flask_babel import gettext as _
from models import Aircraft, LogbookPhoto, db  # pyright: ignore[reportMissingImports]
from services import logbook_archive  # pyright: ignore[reportMissingImports]
from utils import (  # pyright: ignore[reportMissingImports]
    accessible_aircraft,
    current_membership,
    login_required,
    require_pilot_access,
    user_can_access_aircraft,
)

from logbook_photos.routes import _folder  # pyright: ignore[reportMissingImports]

logbook_archive_bp = Blueprint("logbook_archive", __name__)


def _pdf_response(
    pages: list[LogbookPhoto], filename: str
) -> ResponseReturnValue | None:
    current, _replaced = logbook_archive.current_pages(pages)
    data = logbook_archive.build_pdf(_folder(), current)
    if data is None:
        return None
    response = make_response(data)
    response.mimetype = "application/pdf"
    response.headers["Content-Disposition"] = f'attachment; filename="{filename}"'
    response.headers["Cache-Control"] = "private, no-store"
    return response


@logbook_archive_bp.route("/logbook-photos/archive/")
@login_required
@require_pilot_access
def index() -> ResponseReturnValue:
    membership = current_membership()  # present: require_pilot_access checked it
    airframes: list[dict[str, Any]] = []
    for aircraft in accessible_aircraft(membership.tenant_id, include_archived=True):
        pages, replaced = logbook_archive.current_pages(
            logbook_archive.airframe_pages(membership.tenant_id, aircraft.id)
        )
        if pages:
            airframes.append(
                {"aircraft": aircraft, "pages": len(pages), "replaced": replaced}
            )
    pilot, pilot_replaced = logbook_archive.current_pages(
        logbook_archive.pilot_pages(membership.tenant_id, session["user_id"])
    )
    return render_template(
        "logbook_photos/archive.html",
        pilot_pages=len(pilot),
        pilot_replaced=pilot_replaced,
        airframes=airframes,
    )


@logbook_archive_bp.route("/logbook-photos/archive/pilot.pdf")
@login_required
@require_pilot_access
def pilot_pdf() -> ResponseReturnValue:
    membership = current_membership()
    pages = logbook_archive.pilot_pages(membership.tenant_id, session["user_id"])
    response = _pdf_response(pages, "pilot-logbook.pdf")
    if response is None:
        flash(_("No photographed page of this logbook to put in a PDF."), "warning")
        return redirect(url_for("logbook_archive.index"))
    return response


@logbook_archive_bp.route("/logbook-photos/archive/aircraft/<int:aircraft_id>.pdf")
@login_required
@require_pilot_access
def airframe_pdf(aircraft_id: int) -> ResponseReturnValue:
    membership = current_membership()
    aircraft = db.session.get(Aircraft, aircraft_id)
    if (
        aircraft is None
        or aircraft.tenant_id != membership.tenant_id
        or not user_can_access_aircraft(aircraft_id)
    ):
        return abort(404)
    pages = logbook_archive.airframe_pages(membership.tenant_id, aircraft_id)
    safe = "".join(c for c in aircraft.registration if c.isalnum() or c == "-")
    response = _pdf_response(pages, f"airframe-logbook-{safe or aircraft_id}.pdf")
    if response is None:
        flash(_("No photographed page of this logbook to put in a PDF."), "warning")
        return redirect(url_for("logbook_archive.index"))
    return response
