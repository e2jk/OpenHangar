"""
Share blueprint — public read-only aircraft status pages via token.
"""

import io
import secrets
from datetime import UTC, date, datetime, time
from typing import Any

from flask import (
    Blueprint,
    Response,
    abort,
    flash,
    make_response,
    redirect,
    render_template,
    request,
    url_for,
)  # pyright: ignore[reportMissingImports]
from flask.typing import ResponseReturnValue  # pyright: ignore[reportMissingImports]
from flask_babel import gettext as _
from models import (
    Aircraft,
    AircraftPhoto,
    Document,
    ExpenseType,
    Flight,
    MaintenanceTrigger,
    Role,
    ShareToken,
    db,
)  # pyright: ignore[reportMissingImports]
from utils import (  # pyright: ignore[reportMissingImports]
    absolute_url,
    attachment_disposition,
    current_membership,  # pyright: ignore[reportMissingImports]
    login_required,
    require_role,
)

share_bp = Blueprint("share", __name__)

_OWNER_ROLES = (Role.ADMIN, Role.OWNER)


@share_bp.after_request
def _private_share_response(response: Response) -> Response:
    """Every bearer-link response must reach authorization on its next visit.

    File contents can stay unchanged while their token is revoked, so neither
    immutable caching nor a fresh max-age is safe. This also covers rejected
    tokens and authenticated QR responses; static assets use another blueprint.
    """
    response.headers["Cache-Control"] = "no-store, private"
    return response


def _shared_documents(ac: Aircraft) -> Any:
    """The documents a "full" link shows: not sensitive, not receipts."""
    return Document.query.filter_by(aircraft_id=ac.id, is_sensitive=False).filter(
        Document.expense_id.is_(None)  # receipts: owners only
    )


@share_bp.route("/share/<token>/documents/<int:doc_id>")
def shared_document(token: str, doc_id: int) -> ResponseReturnValue:
    """A document listed on a "full" link, opened through that link: the
    list used to point to the signed-in upload route, so every public viewer
    landed on the login page."""
    st = ShareToken.query.filter_by(
        token_digest=ShareToken.digest(token), access_level="full"
    ).first()
    if not st or not st.opens_publicly:
        abort(404)
    doc = _shared_documents(st.aircraft).filter(Document.id == doc_id).first()
    if doc is None:
        abort(404)
    from flights.routes import send_upload  # pyright: ignore[reportMissingImports]

    response = send_upload(doc.filename)
    response.headers["X-Robots-Tag"] = "noindex, nofollow"
    return response


def _generate_token() -> str:
    """Return a unique 16-character URL-safe token (96 bits of entropy)."""
    while True:
        candidate = secrets.token_urlsafe(12)  # 12 bytes: 16 characters
        if not ShareToken.query.filter_by(
            token_digest=ShareToken.digest(candidate)
        ).first():
            return candidate


def _get_aircraft_or_403(aircraft_id: int) -> Aircraft:
    """Fetch an aircraft belonging to the logged-in user's tenant, or 403."""
    from utils import login_required  # noqa: F401 — guard already applied by decorator

    tu = current_membership()
    if not tu:
        # Unreachable: require_role refuses a user without a membership first.
        abort(403)  # pragma: no cover
    ac = db.session.get(Aircraft, aircraft_id)
    if not ac or ac.tenant_id != tu.tenant_id:
        abort(404)
    return ac


# ── Token management (owner-facing) ──────────────────────────────────────────


@share_bp.route("/aircraft/<aircraft_ref:aircraft_id>/share/create", methods=["POST"])
@login_required
@require_role(*_OWNER_ROLES)
def create_token(aircraft_id: int) -> ResponseReturnValue:
    ac = _get_aircraft_or_403(aircraft_id)
    access_level = request.form.get("access_level", "summary")
    if access_level not in ("summary", "full", "showcase"):
        access_level = "summary"
    raw_expiry = request.form.get("expires_on", "")
    try:
        expires_on = date.fromisoformat(raw_expiry) if raw_expiry else None
        if expires_on is not None and expires_on < datetime.now(UTC).date():
            raise ValueError
    except ValueError:
        flash(_("Choose today or a future expiry date."), "danger")
        return redirect(
            url_for("aircraft.detail", aircraft_id=ac.id, _anchor="share-links-section")
        )

    token = _generate_token()
    share = ShareToken(
        aircraft_id=ac.id,
        token=token,
        access_level=access_level,
        expires_at=datetime.combine(expires_on, time.max, UTC) if expires_on else None,
    )
    db.session.add(share)
    db.session.commit()
    return render_template(
        "share/created.html",
        aircraft=ac,
        share_url=_share_url(ac, share, token),
        token_id=share.id,
        raw_token=token,
    )


def _share_url(aircraft: Aircraft, share: ShareToken, token: str) -> str:
    endpoint = (
        "share.showcase_view"
        if share.access_level == "showcase"
        else "share.public_view"
    )
    return absolute_url(
        endpoint,
        token=token,
        registration=aircraft.registration.replace("/", "-").replace(" ", "-"),
    )


@share_bp.route(
    "/aircraft/<aircraft_ref:aircraft_id>/share/<int:token_id>/revoke", methods=["POST"]
)
@login_required
@require_role(*_OWNER_ROLES)
def revoke_token(aircraft_id: int, token_id: int) -> ResponseReturnValue:
    ac = _get_aircraft_or_403(aircraft_id)
    st = db.session.get(ShareToken, token_id)
    if not st or st.aircraft_id != ac.id:
        abort(404)
    st.revoked_at = datetime.now(UTC)
    db.session.commit()
    return redirect(url_for("aircraft.detail", aircraft_id=aircraft_id))


@share_bp.route(
    "/aircraft/<aircraft_ref:aircraft_id>/share/<int:token_id>/qr", methods=["POST"]
)
@login_required
@require_role(*_OWNER_ROLES)
def token_qr(aircraft_id: int, token_id: int) -> ResponseReturnValue:
    ac = _get_aircraft_or_403(aircraft_id)
    st = db.session.get(ShareToken, token_id)
    token = request.form.get("key", "")
    if (
        not st
        or st.aircraft_id != ac.id
        or not st.opens_publicly
        or st.token_digest != ShareToken.digest(token)
    ):
        abort(404)

    import qrcode  # pyright: ignore[reportMissingImports]

    share_url = _share_url(ac, st, token)
    qr = qrcode.QRCode(
        error_correction=qrcode.constants.ERROR_CORRECT_M, box_size=8, border=4
    )
    qr.add_data(share_url)
    qr.make(fit=True)
    img = qr.make_image(fill_color="black", back_color="white")

    buf = io.BytesIO()
    img.save(buf, format="PNG")
    buf.seek(0)

    resp = make_response(buf.read())
    resp.headers["Content-Type"] = "image/png"
    resp.headers["Content-Disposition"] = attachment_disposition(f"share_{token}.png")
    return resp


# ── Public view ───────────────────────────────────────────────────────────────


@share_bp.route("/share/<token>")
@share_bp.route("/share/<registration>/<token>")
def public_view(token: str, registration: str | None = None) -> ResponseReturnValue:
    # `registration` is a cosmetic prefix only (so an owner can tell at a
    # glance which aircraft a link is for) — the token remains the sole
    # lookup/authorization key, so a stale or mismatched registration in
    # the URL (e.g. after a re-registration) is simply ignored rather than
    # validated.
    st = ShareToken.query.filter_by(token_digest=ShareToken.digest(token)).first()
    if not st or not st.opens_publicly or st.access_level == "showcase":
        abort(404)

    ac = st.aircraft
    hobbs = ac.total_engine_hours
    landings = ac.total_landings
    flight_hours = ac.total_flight_hours
    triggers = MaintenanceTrigger.query.filter_by(aircraft_id=ac.id).all()
    maintenance_summary = [
        (
            t,
            t.status(
                current_engine_hours=hobbs,
                current_landings=landings,
                current_flight_hours=flight_hours,
            ),
        )
        for t in triggers
    ]

    overdue = [(t, s) for t, s in maintenance_summary if s == "overdue"]
    due_soon = [(t, s) for t, s in maintenance_summary if s == "due_soon"]

    recent_flights = None
    recent_documents = None
    if st.access_level == "full":
        recent_flights = (
            Flight.query.filter_by(aircraft_id=ac.id)
            .order_by(Flight.date.desc(), Flight.id.desc())
            .limit(5)
            .all()
        )
        recent_documents = (
            _shared_documents(ac).order_by(Document.uploaded_at.desc()).limit(10).all()
        )

    resp = make_response(
        render_template(
            "share/public.html",
            aircraft=ac,
            token=st,
            raw_token=token,
            hobbs=hobbs,
            flight_hours=flight_hours,
            maintenance_summary=maintenance_summary,
            overdue=overdue,
            due_soon=due_soon,
            recent_flights=recent_flights,
            recent_documents=recent_documents,
            expense_type_labels=ExpenseType.LABELS,
        )
    )
    resp.headers["X-Robots-Tag"] = "noindex, nofollow"
    return resp


# ── Public showcase view (backlog: "brag page") ─────────────────────────────
#
# A third, lighter share tier, deliberately separate from public_view above:
# photos and high-level type info only — never flight logs, maintenance
# status, costs, documents, or pilot names. Looking the token up scoped to
# access_level == "showcase" (rather than reusing public_view's any-active-
# token lookup) keeps the tiers from leaking into each other: a showcase
# token can't be used to pull up the operational public_view page, and a
# summary/full token can't be used to pull up this one.


@share_bp.route("/showcase/<token>")
@share_bp.route("/showcase/<registration>/<token>")
def showcase_view(token: str, registration: str | None = None) -> ResponseReturnValue:
    st = ShareToken.query.filter_by(
        token_digest=ShareToken.digest(token), access_level="showcase"
    ).first()
    if not st or not st.opens_publicly:
        abort(404)

    resp = make_response(
        render_template("share/showcase.html", aircraft=st.aircraft, raw_token=token)
    )
    resp.headers["X-Robots-Tag"] = "noindex, nofollow"
    return resp


@share_bp.route("/showcase/<token>/photos/<int:photo_id>/img")
def showcase_photo(token: str, photo_id: int) -> ResponseReturnValue:

    from flask import current_app  # pyright: ignore[reportMissingImports]
    from services.safe_paths import send_inside

    st = ShareToken.query.filter_by(
        token_digest=ShareToken.digest(token), access_level="showcase"
    ).first()
    if not st or not st.opens_publicly:
        abort(404)
    photo = db.session.get(AircraftPhoto, photo_id)
    if not photo or photo.aircraft_id != st.aircraft_id:
        abort(404)

    folder = current_app.config.get("UPLOAD_FOLDER", "/data/uploads")
    # Authorize above before Werkzeug handles any conditional file request.
    response = send_inside(folder, photo.filename, max_age=None)
    response.headers["X-Robots-Tag"] = "noindex, nofollow"
    return response
