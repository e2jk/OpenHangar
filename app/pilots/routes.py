import contextlib
import json
import logging
import math
import os
import uuid
from datetime import (
    UTC,
)
from datetime import (
    datetime as _datetime,
)
from datetime import (
    timedelta as _td,
)
from hashlib import sha256
from typing import Any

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
from flights.crew_invites import (  # pyright: ignore[reportMissingImports]
    pending_claims_to_review,
    pending_invites_for_user,
)
from flights.crew_removal import (  # pyright: ignore[reportMissingImports]
    delete_flight_row,
    remove_flight_for_user,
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
    can_edit_shared,
    notify_shared_changes,
    pending_suggestions_to_review,
    protect_other_pilots,
    restore_other_pilots,
    shared_snapshot,
)
from itsdangerous import BadSignature, URLSafeTimedSerializer
from models import (  # pyright: ignore[reportMissingImports]
    Aircraft,
    CrewRole,
    DocType,
    Document,
    Flight,
    FlightDebrief,
    FstdType,
    GpsTrack,
    LogbookEntryType,
    LogbookImportBatch,
    LogbookImportMapping,
    PersonalMinimumsItem,
    PersonalMinimumsRevision,
    PersonalMinimumsSection,
    PersonalMinimumsStatus,
    PersonalMinimumsTag,
    PilotPreflightCheck,
    PilotProfile,
    Reservation,
    ReservationStatus,
    TenantUser,
    db,
)
from services import document_lifecycle as lc  # pyright: ignore[reportMissingImports]
from services.gps_archive import (  # pyright: ignore[reportMissingImports]
    resolve_pilot_archive_name,
)
from services.hangar_time import hangar_today
from services.track_overview import (  # pyright: ignore[reportMissingImports]
    in_flight_order,
    overview_geojson,
)
from services.upload_layout import (  # pyright: ignore[reportMissingImports]
    IMPORT_TMP_DIRNAME,
)
from sqlalchemy import and_, case, func, or_, tuple_  # pyright: ignore[reportMissingImports]
from sqlalchemy.orm import selectinload
from sqlalchemy.sql import ColumnElement  # pyright: ignore[reportMissingImports]
from utils import (  # pyright: ignore[reportMissingImports]
    SHOW_ALL_LIMIT,
    accessible_aircraft,
    activity,
    capped_rows,
    current_user_role,
    db_id,
    int_in,
    login_required,
    require_pilot_access,
    tenant_pilot_names,
    user_can_access_aircraft,
)
from werkzeug.utils import secure_filename  # pyright: ignore[reportMissingImports]

from pilots.form_parsing import (  # pyright: ignore[reportMissingImports]
    _parse_date,
    apply_pilot_fields,
    parse_pilot_fields,
)
from pilots.logbook_import import (  # pyright: ignore[reportMissingImports]
    OPENING_BALANCE_NOTE,
    TARGET_FIELDS,
    ConflictRow,
    _assign_pilot_identity,
    _norm,
    execute_import,
    find_conflicting_rows,
    link_entries_to_aircraft,
    merge_into_existing,
    parse_duration_value,
    parse_file,
    plan_bulk_overwrites,
    preview_rows,
    propose_mapping,
    split_auto_merges,
    type_hints,
)
from pilots.personal_minimums import (  # pyright: ignore[reportMissingImports]
    STARTERS,
    get_active_revision,
    recency_breaches,
)

log = logging.getLogger(__name__)

pilots_bp = Blueprint("pilots", __name__)


def _current_user_id() -> int:
    return int(session["user_id"])


def _openaip_key() -> str | None:
    from models import AppSetting  # pyright: ignore[reportMissingImports]

    s = db.session.get(AppSetting, "openaip_api_key")
    return s.value if s and s.value else None


def _get_or_create_profile(user_id: int) -> PilotProfile:
    profile: PilotProfile | None = PilotProfile.query.filter_by(user_id=user_id).first()
    if not profile:
        profile = PilotProfile(user_id=user_id)
        db.session.add(profile)
        db.session.flush()
    return profile


def _my_entries_query(uid: int):  # type: ignore[no-untyped-def]
    """Base query for `Flight` rows this pilot occupies (either identity
    slot) — the "my logbook" query, used throughout this module."""
    from sqlalchemy import or_  # pyright: ignore[reportMissingImports]

    return Flight.query.filter(
        or_(Flight.pic_user_id == uid, Flight.second_crew_user_id == uid)
    )


def _check_logbook_milestone(entry: Flight, uid: int) -> None:
    """Set one-shot session flags when a logbook milestone is crossed."""
    from sqlalchemy import or_  # pyright: ignore[reportMissingImports]

    mine = or_(Flight.pic_user_id == uid, Flight.second_crew_user_id == uid)
    total = Flight.query.filter(mine).count()
    if total == 100:
        session["logbook_milestone"] = "100flights"
        flash(_("🎉 100th logbook entry — congratulations!"), "success")
        return

    night = float(entry.night_time or 0)
    if night > 0:
        prev_night = (
            db.session.query(func.count(Flight.id))
            .filter(mine, Flight.id != entry.id, Flight.night_time > 0)
            .scalar()
            or 0
        )
        if prev_night == 0:
            session["logbook_milestone"] = "first_night"
            flash(_("🌙 First night flight logged — well done!"), "success")
            return

    dep = (entry.departure_icao or "").strip().upper()
    arr = (entry.arrival_icao or "").strip().upper()
    if dep and arr and dep != arr:
        prev_xc = (
            db.session.query(func.count(Flight.id))
            .filter(
                mine,
                Flight.id != entry.id,
                Flight.departure_icao.isnot(None),
                Flight.arrival_icao.isnot(None),
                Flight.departure_icao != Flight.arrival_icao,
            )
            .scalar()
            or 0
        )
        if prev_xc == 0:
            session["logbook_milestone"] = "first_xc"
            flash(
                _("✈️ First cross-country flight logged — congratulations!"), "success"
            )


# ── Profile ───────────────────────────────────────────────────────────────────


@pilots_bp.route("/pilot/profile", methods=["GET", "POST"])
@login_required
@require_pilot_access
def profile() -> ResponseReturnValue:
    uid = _current_user_id()
    p = _get_or_create_profile(uid)
    from passports.discovery import home_value, resolve_home, store_home
    from passports.management import BuilderError
    from utils import current_membership

    membership = current_membership()
    assert membership is not None
    tenant_id = membership.tenant_id

    if request.method == "POST":
        errors = []
        home = None
        if "home_airfield" in request.form:
            try:
                home = resolve_home(tenant_id, request.form["home_airfield"])
            except BuilderError as exc:
                errors.append(str(exc))

        p.license_number = request.form.get("license_number", "").strip() or None

        # Once a medical certificate is uploaded, its document drives the
        # date (services.document_lifecycle) and the field is read-only.
        if not _medical_from_documents(uid):
            medical_str = request.form.get("medical_expiry", "")
            medical, err = _parse_date(medical_str, "Medical expiry")
            if err:
                errors.append(err)
            else:
                p.medical_expiry = medical

        sep_str = request.form.get("sep_expiry", "")
        sep, err = _parse_date(sep_str, "SEP expiry")
        if err:
            errors.append(err)
        else:
            p.sep_expiry = sep

        solo_str = request.form.get("first_solo_date", "")
        solo, err = _parse_date(solo_str, _("First solo date"))
        if err:
            errors.append(err)
        else:
            p.first_solo_date = solo

        ppl_str = request.form.get("ppl_issue_date", "")
        ppl, err = _parse_date(ppl_str, _("PPL issue date"))
        if err:
            errors.append(err)
        else:
            p.ppl_issue_date = ppl

        if errors:
            for e in errors:
                flash(e, "danger")
            return (
                render_template(
                    "pilots/profile.html",
                    profile=p,
                    home_airfield_value=home_value(p, tenant_id),
                    pilot_docs=[],
                    currency=None,
                    **_pilot_doc_context(uid),
                ),
                422,
            )

        if "home_airfield" in request.form:
            p.home_airfield_id = store_home(home, tenant_id)
        db.session.commit()
        flash(_("Profile saved."), "success")
        return redirect(url_for("pilots.profile"))

    from pilots.currency import (  # pyright: ignore[reportMissingImports]
        currency_summary,
        flown_history,
        recent_flights,
    )

    # Only the recent flights, plus one grouped query of the types ever
    # flown: the recency's cost doesn't grow with the logbook.
    currency = currency_summary(p, recent_flights(uid), history=flown_history(uid))

    pilot_docs = (
        Document.query.filter_by(pilot_user_id=uid)
        .order_by(Document.uploaded_at.desc())
        .all()
    )
    return render_template(
        "pilots/profile.html",
        profile=p,
        home_airfield_value=home_value(p, tenant_id),
        pilot_docs=pilot_docs,
        currency=currency,
        **_pilot_doc_context(uid),
    )


def _medical_from_documents(uid: int) -> bool:
    """A medical certificate document drives the profile's medical expiry:
    one in force with an expiry date (the one document_lifecycle.refresh
    copies). Otherwise — none uploaded, only a renewal not started yet, or
    one without a date — the field stays the pilot's to fill in."""
    current = lc.active(lc.Owner(pilot_user_id=uid), DocType.MEDICAL)
    return current is not None and current.valid_until is not None


def _pilot_doc_context(uid: int) -> dict[str, Any]:
    """For the profile's documents list: each medical/licence document's
    state (in force, upcoming, superseded), and how far each type is
    covered through renewals on file — the "expires soon" badge only shows
    on the one in force, and not while a renewal already covers the gap."""
    owner = lc.Owner(pilot_user_id=uid)
    doc_states: dict[int, str] = {}
    covered_until: dict[str, Any] = {}
    for doc_type in lc.PILOT_FIELDS:
        doc_states.update(lc.states(owner, doc_type))
        covered_until[doc_type] = lc.coverage_until(owner, doc_type)
    return {
        "doc_states": doc_states,
        "covered_until": covered_until,
        "medical_from_documents": _medical_from_documents(uid),
        "today": hangar_today(),
    }


# ── Personal minimums ─────────────────────────────────────────────────────────


def _active_minimums_revision(uid: int) -> PersonalMinimumsRevision | None:
    return get_active_revision(uid)


def _draft_minimums_revision(uid: int) -> PersonalMinimumsRevision | None:
    revision: PersonalMinimumsRevision | None = (
        PersonalMinimumsRevision.query.filter_by(
            user_id=uid, status=PersonalMinimumsStatus.DRAFT
        ).first()
    )
    return revision


def _get_own_revision_or_404(revision_id: int, uid: int) -> PersonalMinimumsRevision:
    revision = db.session.get(PersonalMinimumsRevision, revision_id)
    if revision is None or revision.user_id != uid:
        abort(404)
    return revision


def _get_own_draft_section_or_404(section_id: int, uid: int) -> PersonalMinimumsSection:
    section = db.session.get(PersonalMinimumsSection, section_id)
    if (
        section is None
        or section.revision.user_id != uid
        or section.revision.status != PersonalMinimumsStatus.DRAFT
    ):
        abort(404)
    return section


def _get_own_draft_item_or_404(item_id: int, uid: int) -> PersonalMinimumsItem:
    item = db.session.get(PersonalMinimumsItem, item_id)
    if (
        item is None
        or item.section.revision.user_id != uid
        or item.section.revision.status != PersonalMinimumsStatus.DRAFT
    ):
        abort(404)
    return item


def _flew_or_reserved_today(uid: int) -> bool:
    today = hangar_today()
    if _my_entries_query(uid).filter(Flight.date == today).first():
        return True
    reservation = Reservation.query.filter(
        Reservation.pilot_user_id == uid,
        Reservation.status.in_(
            [ReservationStatus.PENDING, ReservationStatus.CONFIRMED]
        ),
        db.func.date(Reservation.start_dt) <= today,
        db.func.date(Reservation.end_dt) >= today,
    ).first()
    return reservation is not None


@pilots_bp.route("/pilot/minimums")
@login_required
@require_pilot_access
def minimums_view() -> ResponseReturnValue:
    uid = _current_user_id()
    active = _active_minimums_revision(uid)
    if active is not None:
        return render_template(
            "pilots/minimums_view.html", revision=active, is_own_draft=False
        )
    if _draft_minimums_revision(uid) is not None:
        return redirect(url_for("pilots.minimums_edit"))
    return render_template("pilots/minimums_start.html")


@pilots_bp.route("/pilot/minimums/create", methods=["POST"])
@login_required
@require_pilot_access
def minimums_create() -> ResponseReturnValue:
    uid = _current_user_id()
    if _draft_minimums_revision(uid) is not None:
        flash(_("You already have a draft in progress."), "warning")
        return redirect(url_for("pilots.minimums_edit"))
    starter = request.form.get("starter", "blank")
    if starter not in ("blank", "light", "full"):
        starter = "blank"
    next_number = (
        db.session.query(db.func.max(PersonalMinimumsRevision.revision_number))
        .filter_by(user_id=uid)
        .scalar()
        or 0
    ) + 1
    revision = PersonalMinimumsRevision(
        user_id=uid,
        revision_number=next_number,
        status=PersonalMinimumsStatus.DRAFT,
    )
    db.session.add(revision)
    db.session.flush()
    if starter in STARTERS:
        for s_order, (title, items) in enumerate(STARTERS[starter]):
            section = PersonalMinimumsSection(
                revision_id=revision.id, title=str(title), sort_order=s_order
            )
            db.session.add(section)
            db.session.flush()
            for i_order, (label, tag) in enumerate(items):
                db.session.add(
                    PersonalMinimumsItem(
                        section_id=section.id,
                        label=str(label),
                        value="",
                        semantic_tag=tag,
                        sort_order=i_order,
                    )
                )
    db.session.commit()
    flash(_("Draft created."), "success")
    return redirect(url_for("pilots.minimums_edit"))


@pilots_bp.route("/pilot/minimums/history")
@login_required
@require_pilot_access
def minimums_history() -> ResponseReturnValue:
    uid = _current_user_id()
    revisions = (
        PersonalMinimumsRevision.query.filter_by(user_id=uid)
        .order_by(PersonalMinimumsRevision.revision_number.desc())
        .all()
    )
    return render_template("pilots/minimums_history.html", revisions=revisions)


@pilots_bp.route("/pilot/minimums/revision/<int:revision_id>")
@login_required
@require_pilot_access
def minimums_revision_detail(revision_id: int) -> ResponseReturnValue:
    uid = _current_user_id()
    revision = _get_own_revision_or_404(revision_id, uid)
    return render_template(
        "pilots/minimums_view.html",
        revision=revision,
        is_own_draft=(revision.status == PersonalMinimumsStatus.DRAFT),
    )


@pilots_bp.route("/pilot/minimums/revise", methods=["POST"])
@login_required
@require_pilot_access
def minimums_revise() -> ResponseReturnValue:
    uid = _current_user_id()
    active = _active_minimums_revision(uid)
    if active is None:
        flash(_("No active revision to revise yet."), "danger")
        return redirect(url_for("pilots.minimums_view"))
    if _draft_minimums_revision(uid) is not None:
        flash(_("You already have a draft in progress."), "warning")
        return redirect(url_for("pilots.minimums_edit"))
    next_number = (
        db.session.query(db.func.max(PersonalMinimumsRevision.revision_number))
        .filter_by(user_id=uid)
        .scalar()
        or 0
    ) + 1
    draft = PersonalMinimumsRevision(
        user_id=uid,
        revision_number=next_number,
        status=PersonalMinimumsStatus.DRAFT,
    )
    db.session.add(draft)
    db.session.flush()
    for section in active.sections:  # type: ignore[attr-defined]
        new_section = PersonalMinimumsSection(
            revision_id=draft.id, title=section.title, sort_order=section.sort_order
        )
        db.session.add(new_section)
        db.session.flush()
        for item in section.items:
            db.session.add(
                PersonalMinimumsItem(
                    section_id=new_section.id,
                    label=item.label,
                    value=item.value,
                    semantic_tag=item.semantic_tag,
                    numeric_value=item.numeric_value,
                    sort_order=item.sort_order,
                )
            )
    db.session.commit()
    flash(_("Draft created from your active revision."), "success")
    return redirect(url_for("pilots.minimums_edit"))


@pilots_bp.route("/pilot/minimums/edit")
@login_required
@require_pilot_access
def minimums_edit() -> ResponseReturnValue:
    uid = _current_user_id()
    draft = _draft_minimums_revision(uid)
    if draft is None:
        return redirect(url_for("pilots.minimums_view"))
    return render_template(
        "pilots/minimums_edit.html", revision=draft, tags=PersonalMinimumsTag
    )


def _validate_tag_and_numeric(
    tag_raw: str, numeric_raw: str
) -> tuple[str | None, float | None, str | None]:
    """Return (tag_or_None, numeric_value_or_None, error_or_None)."""
    tag = tag_raw or None
    if tag and tag not in PersonalMinimumsTag.ALL:
        return None, None, str(_("Unrecognized tag."))
    if tag:
        try:
            numeric_value = float(numeric_raw)
            if not math.isfinite(numeric_value):
                raise ValueError
        except ValueError:
            return None, None, str(_("This tag requires a numeric value."))
        return tag, numeric_value, None
    return None, None, None


@pilots_bp.route("/pilot/minimums/section/add", methods=["POST"])
@login_required
@require_pilot_access
def minimums_section_add() -> ResponseReturnValue:
    uid = _current_user_id()
    draft = _draft_minimums_revision(uid)
    if draft is None:
        abort(404)
    title = request.form.get("title", "").strip()
    if not title:
        flash(_("Section title is required."), "danger")
        return redirect(url_for("pilots.minimums_edit"))
    max_order = (
        db.session.query(db.func.max(PersonalMinimumsSection.sort_order))
        .filter_by(revision_id=draft.id)
        .scalar()
    )
    next_order = 0 if max_order is None else max_order + 1
    db.session.add(
        PersonalMinimumsSection(
            revision_id=draft.id, title=title, sort_order=next_order
        )
    )
    db.session.commit()
    flash(_("Section added."), "success")
    return redirect(url_for("pilots.minimums_edit"))


@pilots_bp.route("/pilot/minimums/section/<int:section_id>/edit", methods=["POST"])
@login_required
@require_pilot_access
def minimums_section_edit(section_id: int) -> ResponseReturnValue:
    uid = _current_user_id()
    section = _get_own_draft_section_or_404(section_id, uid)
    title = request.form.get("title", "").strip()
    if not title:
        flash(_("Section title is required."), "danger")
        return redirect(url_for("pilots.minimums_edit"))
    section.title = title
    db.session.commit()
    flash(_("Section updated."), "success")
    return redirect(url_for("pilots.minimums_edit"))


@pilots_bp.route("/pilot/minimums/section/<int:section_id>/delete", methods=["POST"])
@login_required
@require_pilot_access
def minimums_section_delete(section_id: int) -> ResponseReturnValue:
    uid = _current_user_id()
    section = _get_own_draft_section_or_404(section_id, uid)
    db.session.delete(section)
    db.session.commit()
    flash(_("Section removed."), "success")
    return redirect(url_for("pilots.minimums_edit"))


def _move_sort_order(
    model: Any, obj: Any, scope_field: str, scope_value: int, direction: str
) -> None:
    """Swap obj.sort_order with its neighbour within the given scope."""
    siblings = (
        model.query.filter_by(**{scope_field: scope_value})
        .order_by(model.sort_order)
        .all()
    )
    idx = next(i for i, s in enumerate(siblings) if s.id == obj.id)
    neighbour_idx = idx - 1 if direction == "up" else idx + 1
    if neighbour_idx < 0 or neighbour_idx >= len(siblings):
        return
    neighbour = siblings[neighbour_idx]
    obj.sort_order, neighbour.sort_order = neighbour.sort_order, obj.sort_order


@pilots_bp.route("/pilot/minimums/section/<int:section_id>/move-up", methods=["POST"])
@login_required
@require_pilot_access
def minimums_section_move_up(section_id: int) -> ResponseReturnValue:
    uid = _current_user_id()
    section = _get_own_draft_section_or_404(section_id, uid)
    _move_sort_order(
        PersonalMinimumsSection, section, "revision_id", section.revision_id, "up"
    )
    db.session.commit()
    return redirect(url_for("pilots.minimums_edit"))


@pilots_bp.route("/pilot/minimums/section/<int:section_id>/move-down", methods=["POST"])
@login_required
@require_pilot_access
def minimums_section_move_down(section_id: int) -> ResponseReturnValue:
    uid = _current_user_id()
    section = _get_own_draft_section_or_404(section_id, uid)
    _move_sort_order(
        PersonalMinimumsSection, section, "revision_id", section.revision_id, "down"
    )
    db.session.commit()
    return redirect(url_for("pilots.minimums_edit"))


@pilots_bp.route("/pilot/minimums/item/add", methods=["POST"])
@login_required
@require_pilot_access
def minimums_item_add() -> ResponseReturnValue:
    uid = _current_user_id()
    section_id = request.form.get("section_id", type=db_id)
    section = _get_own_draft_section_or_404(section_id, uid) if section_id else None
    if section is None:
        abort(404)
    label = request.form.get("label", "").strip()
    value = request.form.get("value", "").strip()
    tag_raw = request.form.get("tag", "").strip()
    numeric_raw = request.form.get("numeric_value", "").strip()
    if not label:
        flash(_("Item label is required."), "danger")
        return redirect(url_for("pilots.minimums_edit"))
    tag, numeric_value, error = _validate_tag_and_numeric(tag_raw, numeric_raw)
    if error:
        flash(error, "danger")
        return redirect(url_for("pilots.minimums_edit"))
    max_order = (
        db.session.query(db.func.max(PersonalMinimumsItem.sort_order))
        .filter_by(section_id=section.id)
        .scalar()
    )
    next_order = 0 if max_order is None else max_order + 1
    db.session.add(
        PersonalMinimumsItem(
            section_id=section.id,
            label=label,
            value=value or None,
            semantic_tag=tag,
            numeric_value=numeric_value,
            sort_order=next_order,
        )
    )
    db.session.commit()
    flash(_("Item added."), "success")
    return redirect(url_for("pilots.minimums_edit"))


@pilots_bp.route("/pilot/minimums/item/<int:item_id>/edit", methods=["POST"])
@login_required
@require_pilot_access
def minimums_item_edit(item_id: int) -> ResponseReturnValue:
    uid = _current_user_id()
    item = _get_own_draft_item_or_404(item_id, uid)
    label = request.form.get("label", "").strip()
    value = request.form.get("value", "").strip()
    tag_raw = request.form.get("tag", "").strip()
    numeric_raw = request.form.get("numeric_value", "").strip()
    if not label:
        flash(_("Item label is required."), "danger")
        return redirect(url_for("pilots.minimums_edit"))
    tag, numeric_value, error = _validate_tag_and_numeric(tag_raw, numeric_raw)
    if error:
        flash(error, "danger")
        return redirect(url_for("pilots.minimums_edit"))
    item.label = label
    item.value = value or None
    item.semantic_tag = tag
    item.numeric_value = numeric_value
    db.session.commit()
    flash(_("Item updated."), "success")
    return redirect(url_for("pilots.minimums_edit"))


@pilots_bp.route("/pilot/minimums/item/<int:item_id>/delete", methods=["POST"])
@login_required
@require_pilot_access
def minimums_item_delete(item_id: int) -> ResponseReturnValue:
    uid = _current_user_id()
    item = _get_own_draft_item_or_404(item_id, uid)
    db.session.delete(item)
    db.session.commit()
    flash(_("Item removed."), "success")
    return redirect(url_for("pilots.minimums_edit"))


@pilots_bp.route("/pilot/minimums/item/<int:item_id>/move-up", methods=["POST"])
@login_required
@require_pilot_access
def minimums_item_move_up(item_id: int) -> ResponseReturnValue:
    uid = _current_user_id()
    item = _get_own_draft_item_or_404(item_id, uid)
    _move_sort_order(PersonalMinimumsItem, item, "section_id", item.section_id, "up")
    db.session.commit()
    return redirect(url_for("pilots.minimums_edit"))


@pilots_bp.route("/pilot/minimums/item/<int:item_id>/move-down", methods=["POST"])
@login_required
@require_pilot_access
def minimums_item_move_down(item_id: int) -> ResponseReturnValue:
    uid = _current_user_id()
    item = _get_own_draft_item_or_404(item_id, uid)
    _move_sort_order(PersonalMinimumsItem, item, "section_id", item.section_id, "down")
    db.session.commit()
    return redirect(url_for("pilots.minimums_edit"))


@pilots_bp.route("/pilot/minimums/publish", methods=["GET", "POST"])
@login_required
@require_pilot_access
def minimums_publish() -> ResponseReturnValue:
    uid = _current_user_id()
    draft = _draft_minimums_revision(uid)
    if draft is None:
        flash(_("No draft to publish."), "danger")
        return redirect(url_for("pilots.minimums_view"))
    if not draft.sections:
        flash(_("Add at least one section before publishing."), "danger")
        return redirect(url_for("pilots.minimums_edit"))

    if request.method == "POST":
        active = _active_minimums_revision(uid)
        if active is not None:
            active.status = PersonalMinimumsStatus.SUPERSEDED
        totals = _compute_totals_sql(uid)
        draft.status = PersonalMinimumsStatus.ACTIVE
        draft.published_on = hangar_today()
        draft.experience_hours = totals["total_flight_time"]
        db.session.commit()
        flash(_("Personal minimums published."), "success")
        return redirect(url_for("pilots.minimums_view"))

    return render_template(
        "pilots/minimums_publish_confirm.html",
        revision=draft,
        flew_or_reserved_today=_flew_or_reserved_today(uid),
    )


@pilots_bp.route("/pilot/minimums/delete-draft", methods=["POST"])
@login_required
@require_pilot_access
def minimums_delete_draft() -> ResponseReturnValue:
    uid = _current_user_id()
    draft = _draft_minimums_revision(uid)
    if draft is None:
        abort(404)
    db.session.delete(draft)
    db.session.commit()
    flash(_("Draft discarded."), "success")
    return redirect(url_for("pilots.minimums_view"))


@pilots_bp.route("/pilot/minimums/print")
@login_required
@require_pilot_access
def minimums_print() -> ResponseReturnValue:
    uid = _current_user_id()
    active = _active_minimums_revision(uid)
    if active is None:
        flash(_("No active personal minimums to print yet."), "warning")
        return redirect(url_for("pilots.minimums_view"))
    return render_template("pilots/minimums_print.html", revision=active)


# ── GPS tracks map ────────────────────────────────────────────────────────────


@pilots_bp.route("/pilot/tracks")
@login_required
@require_pilot_access
def pilot_tracks() -> ResponseReturnValue:
    from flask import url_for as _url_for

    uid = _current_user_id()
    entries = (
        _my_entries_query(uid)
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
            "time_str": f"{e.total_flight_time} h"
            if e.total_flight_time is not None
            else "",
            "view_url": _url_for(
                "aircraft.flight_detail",
                aircraft_id=e.aircraft_id,
                flight_id=e.id,
            )
            if e.aircraft_id
            else _url_for("pilots.view_entry", entry_id=e.id),
            "geojson": overview_geojson(e.gps_track),
        }
        for e in in_flight_order(entries)
    ]

    return render_template(
        "pilots/flight_tracks.html",
        track_rows=track_rows,
        openaip_key=_openaip_key(),
    )


@pilots_bp.route("/pilot/tracks/animation.gif")
@login_required
@require_pilot_access
def pilot_tracks_gif() -> ResponseReturnValue:
    from flask import Response  # pyright: ignore[reportMissingImports]
    from services.track_camera import camera_for_rows
    from services.tracks_gif_cache import (  # pyright: ignore[reportMissingImports]
        cached_gif,
    )
    from utils import (  # pyright: ignore[reportMissingImports]
        render_tracks_gif,
        sort_tracks_oldest_first,
    )

    uid = _current_user_id()
    entries = (
        _my_entries_query(uid)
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
    portrait = request.args.get("orientation") == "portrait"
    hires = request.args.get("quality") == "hires"
    base_w, base_h = (480, 800) if portrait else (800, 480)
    mul = 2 if hires else 1
    canvas_w, canvas_h = base_w * mul, base_h * mul
    openaip_key = _openaip_key()
    owner = f"pilot-{uid}"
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
    return Response(
        gif_bytes,
        mimetype="image/gif",
        headers={
            "Content-Disposition": f'attachment; filename="my_tracks{suffix}.gif"'
        },
    )


@pilots_bp.route("/pilot/stats")
@login_required
@require_pilot_access
def pilot_stats() -> ResponseReturnValue:
    from reports.flight_stats import (  # pyright: ignore[reportMissingImports]
        compute_flight_stats,
    )

    uid = _current_user_id()
    stats = compute_flight_stats(_my_entries_query(uid))
    return render_template("pilots/stats.html", stats=stats)


# ── Logbook entry detail (read-only) ─────────────────────────────────────────


@pilots_bp.route("/pilot/logbook/<int:entry_id>/view")
@login_required
@require_pilot_access
def view_entry(entry_id: int) -> ResponseReturnValue:
    uid = _current_user_id()
    entry = db.session.get(Flight, entry_id)
    if not entry or (entry.pic_user_id != uid and entry.second_crew_user_id != uid):
        abort(404)

    from flights.routes import gps_file_context

    return render_template(
        "pilots/entry_detail.html",
        entry=entry,
        flight_debrief=FlightDebrief.query.filter_by(
            user_id=uid, flight_id=entry.id
        ).first(),
        openaip_key=_openaip_key(),
        LogbookEntryType=LogbookEntryType,
        **gps_file_context(entry),
    )


_PREFLIGHT_FIELDS = (
    "performance",
    "loading",
    "inspection",
    "skills",
    "fitness",
    "contingency",
    "records",
    "conditions",
)
_PREFLIGHT_ANSWERS = {"acceptable", "borderline", "concern", "unchecked"}


def _preflight_snapshot(uid: int, aircraft: Aircraft | None) -> dict[str, Any]:
    from pilots.currency import per_class_currency, recent_flights

    profile = PilotProfile.query.filter_by(user_id=uid).first()
    owner = lc.Owner(pilot_user_id=uid)
    medical = lc.coverage_until(owner, DocType.MEDICAL) or (
        profile.medical_expiry if profile else None
    )
    licence = lc.coverage_until(owner, DocType.LICENSE)
    classes = per_class_currency(recent_flights(uid))["by_class"]
    return {
        "version": 1,
        "aircraft": {
            "registration": aircraft.registration,
            "grounded": aircraft.is_grounded,
            "arc_until": str(aircraft.arc_covered_until or ""),
            "insurance_until": str(aircraft.insurance_covered_until or ""),
            "weight_balance": aircraft.wb_config is not None,
        }
        if aircraft
        else None,
        "landings": [
            {
                "class": row["class"],
                "type": row["type"],
                "count": row["passenger"]["count"],
            }
            for row in classes
        ],
        "medical_until": str(medical or ""),
        "licence_until": str(licence or ""),
        "minimums": get_active_revision(uid) is not None,
    }


def _preflight_signer() -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(
        current_app.secret_key or "", salt="preflight-snapshot"
    )


@pilots_bp.get("/pilot/preflight")
@login_required
@require_pilot_access
def preflight() -> ResponseReturnValue:
    uid = _current_user_id()
    tenant_id = _pilot_tenant_id(uid)
    fleet = accessible_aircraft(tenant_id).all() if tenant_id is not None else []
    selected_id = request.args.get("aircraft_id", type=db_id)
    aircraft = next((item for item in fleet if item.id == selected_id), None)
    if request.args.get("aircraft_id") and aircraft is None:
        return abort(404)

    snapshot = _preflight_snapshot(uid, aircraft)
    token = _preflight_signer().dumps(
        {
            "user_id": uid,
            "aircraft_id": selected_id,
            "captured_at": _datetime.now(UTC).isoformat(),
            "snapshot": snapshot,
        }
    )
    return render_template(
        "pilots/preflight.html",
        fleet=fleet,
        aircraft=aircraft,
        snapshot=snapshot,
        snapshot_token=token,
    )


@pilots_bp.post("/pilot/preflight")
@login_required
@require_pilot_access
def save_preflight() -> ResponseReturnValue:
    from utils import user_can_access_aircraft

    uid = _current_user_id()
    try:
        captured = _preflight_signer().loads(
            request.form.get("snapshot", ""), max_age=3600
        )
    except BadSignature:
        flash(
            _("The pre-flight check expired. Open it again to refresh the records."),
            "warning",
        )
        return redirect(url_for("pilots.preflight"))
    if captured["user_id"] != uid:
        return abort(404)
    aircraft_id = captured["aircraft_id"]
    if aircraft_id is not None and not user_can_access_aircraft(aircraft_id):
        return abort(404)

    answers = {name: request.form.get(name, "unchecked") for name in _PREFLIGHT_FIELDS}
    if not set(answers.values()) <= _PREFLIGHT_ANSWERS:
        return abort(400)
    check = PilotPreflightCheck(
        user_id=uid,
        aircraft_id=aircraft_id,
        captured_at=_datetime.fromisoformat(captured["captured_at"]),
        saved_at=_datetime.now(UTC),
        answers=answers,
        snapshot=captured["snapshot"],
        borderline_flag=sum(answer == "borderline" for answer in answers.values()) >= 2,
    )
    db.session.add(check)
    db.session.commit()
    return redirect(url_for("pilots.preflight_detail", check_id=check.id))


def _own_preflight_query() -> Any:
    return PilotPreflightCheck.query.filter_by(user_id=_current_user_id())


@pilots_bp.get("/pilot/preflight/saved")
@login_required
@require_pilot_access
def preflight_saved() -> ResponseReturnValue:
    rows = (
        _own_preflight_query()
        .order_by(PilotPreflightCheck.captured_at.desc(), PilotPreflightCheck.id.desc())
        .all()
    )
    return render_template("pilots/preflight_saved.html", rows=rows)


@pilots_bp.get("/pilot/preflight/saved/<int:check_id>")
@login_required
@require_pilot_access
def preflight_detail(check_id: int) -> ResponseReturnValue:
    check = _own_preflight_query().filter_by(id=check_id).first_or_404()
    flight = _my_entries_query(_current_user_id()).filter_by(id=check.flight_id).first()
    return render_template("pilots/preflight_detail.html", check=check, flight=flight)


@pilots_bp.post("/pilot/preflight/saved/<int:check_id>/delete")
@login_required
@require_pilot_access
def delete_preflight(check_id: int) -> ResponseReturnValue:
    check = (
        _own_preflight_query().filter_by(id=check_id).with_for_update().first_or_404()
    )
    db.session.delete(check)
    db.session.commit()
    return redirect(url_for("pilots.preflight_saved"))


@pilots_bp.post("/pilot/preflight/saved/<int:check_id>/unlink")
@login_required
@require_pilot_access
def unlink_preflight(check_id: int) -> ResponseReturnValue:
    check = (
        _own_preflight_query().filter_by(id=check_id).with_for_update().first_or_404()
    )
    check.flight_id = None
    db.session.commit()
    return redirect(url_for("pilots.preflight_detail", check_id=check.id))


@pilots_bp.post("/pilot/preflight/link/<int:entry_id>")
@login_required
@require_pilot_access
def link_preflight(entry_id: int) -> ResponseReturnValue:
    uid = _current_user_id()
    flight = (
        _my_entries_query(uid).filter_by(id=entry_id).with_for_update().first_or_404()
    )
    check_id = request.form.get("check_id", type=db_id)
    check = (
        _own_preflight_query().filter_by(id=check_id).with_for_update().first_or_404()
    )
    if (
        check.flight_id is not None
        or _own_preflight_query().filter_by(flight_id=entry_id).first() is not None
        or (
            check.aircraft_id is not None
            and flight.aircraft_id is not None
            and check.aircraft_id != flight.aircraft_id
        )
    ):
        flash(_("This pre-flight check cannot be linked to that flight."), "warning")
    else:
        check.flight_id = entry_id
        db.session.commit()
    return redirect(url_for("pilots.debrief", entry_id=entry_id))


# ── Private debriefs ─────────────────────────────────────────────────────────

_DEBRIEF_FIELDS = ("surprise", "workload", "skill", "decision", "goal")


def _own_debriefs_query(uid: int):  # type: ignore[no-untyped-def]
    return (
        FlightDebrief.query.join(Flight, Flight.id == FlightDebrief.flight_id)
        .filter(
            FlightDebrief.user_id == uid,
            or_(Flight.pic_user_id == uid, Flight.second_crew_user_id == uid),
        )
        .order_by(Flight.date.desc(), Flight.id.desc())
    )


@pilots_bp.get("/pilot/logbook/debriefs")
@login_required
@require_pilot_access
def debriefs() -> ResponseReturnValue:
    rows = (
        _own_debriefs_query(_current_user_id())
        .with_entities(FlightDebrief, Flight.date)
        .all()
    )
    return render_template("pilots/debriefs.html", rows=rows)


@pilots_bp.route("/pilot/logbook/debriefs/<int:entry_id>", methods=["GET", "POST"])
@login_required
@require_pilot_access
def debrief(entry_id: int) -> ResponseReturnValue:
    uid = _current_user_id()
    flights = _my_entries_query(uid).filter(Flight.id == entry_id)
    if request.method == "POST":
        # Serialize edits for this flight, including concurrent first saves.
        flights = flights.with_for_update()
    entry = flights.first_or_404()
    saved = FlightDebrief.query.filter_by(user_id=uid, flight_id=entry.id).first()
    linked_preflight = _own_preflight_query().filter_by(flight_id=entry_id).first()
    available_checks = (
        _own_preflight_query()
        .filter_by(flight_id=None)
        .order_by(PilotPreflightCheck.captured_at.desc(), PilotPreflightCheck.id.desc())
        .all()
        if linked_preflight is None
        else []
    )

    values = {field: getattr(saved, field, None) for field in _DEBRIEF_FIELDS}
    if request.method == "POST":
        values = {
            field: request.form.get(field, "").strip() or None
            for field in _DEBRIEF_FIELDS
        }
        if any(
            value and (len(value) > FlightDebrief.ANSWER_LIMIT or "\x00" in value)
            for value in values.values()
        ):
            flash(
                _(
                    "Each debrief answer must be valid text of at most %(count)s characters.",
                    count=FlightDebrief.ANSWER_LIMIT,
                ),
                "danger",
            )
            return render_template(
                "pilots/debrief.html",
                entry=entry,
                values=values,
                limit=FlightDebrief.ANSWER_LIMIT,
                linked_preflight=linked_preflight,
                available_checks=available_checks,
            ), 422
        if saved is not None and not any(values.values()):
            db.session.delete(saved)
        elif any(values.values()):
            if saved is None:
                saved = FlightDebrief(user_id=uid, flight_id=entry.id)
                db.session.add(saved)
            if saved.goal != values["goal"]:
                saved.goal_completed_at = None
            for field, value in values.items():
                setattr(saved, field, value)
        db.session.commit()
        return redirect(url_for("pilots.view_entry", entry_id=entry.id))
    return render_template(
        "pilots/debrief.html",
        entry=entry,
        values=values,
        limit=FlightDebrief.ANSWER_LIMIT,
        linked_preflight=linked_preflight,
        available_checks=available_checks,
    )


@pilots_bp.get("/pilot/logbook/debriefs/goal")
@login_required
@require_pilot_access
def debrief_goal() -> ResponseReturnValue:
    goal = (
        _own_debriefs_query(_current_user_id())
        .filter(
            FlightDebrief.goal.isnot(None), FlightDebrief.goal_completed_at.is_(None)
        )
        .first()
    )
    return render_template(
        "pilots/_debrief_goal.html",
        debrief=goal,
        goal_version=sha256(goal.goal.encode()).hexdigest() if goal else None,
    )


@pilots_bp.post("/pilot/logbook/debriefs/goal/<int:debrief_id>/done")
@login_required
@require_pilot_access
def complete_debrief_goal(debrief_id: int) -> ResponseReturnValue:
    saved = (
        _own_debriefs_query(_current_user_id())
        .filter(FlightDebrief.id == debrief_id, FlightDebrief.goal.isnot(None))
        .with_for_update(of=FlightDebrief)
        .first_or_404()
    )
    goal_version = sha256(saved.goal.encode()).hexdigest()
    if saved.goal_completed_at is None and goal_version == request.form.get(
        "goal_version"
    ):
        saved.goal_completed_at = _datetime.now(UTC)
        db.session.commit()
    return redirect(url_for("pilots.debrief_goal"))


# ── Logbook list ──────────────────────────────────────────────────────────────


# The logbook list's view (page, sort order, page size), remembered so that
# going from the list to a flight and back — via the flight page's back
# button, the edit form's back/cancel, or after saving/deleting the flight —
# returns to the same page of the list instead of the first one.
_LOGBOOK_VIEW_SESSION_KEY = "pilot_logbook_view"


def _remember_logbook_view(
    page: int, order: str, per_page: str, filters: dict[str, str] | None = None
) -> None:
    view: dict[str, Any] = dict(filters or {})
    if page > 1:
        view["page"] = page
    if order == "asc":
        view["order"] = order
    if per_page != str(DEFAULT_PAGE_SIZE):
        view["per_page"] = per_page
    session[_LOGBOOK_VIEW_SESSION_KEY] = view


def logbook_list_url() -> str:
    """URL of the logbook list as last viewed (see _remember_logbook_view)."""
    view = session.get(_LOGBOOK_VIEW_SESSION_KEY) or {}
    return url_for("pilots.logbook", **view)


@pilots_bp.app_context_processor
def _inject_logbook_list_url() -> dict[str, Any]:
    return {"logbook_list_url": logbook_list_url}


@pilots_bp.route("/pilot/logbook")
@login_required
@require_pilot_access
def logbook() -> ResponseReturnValue:
    uid = _current_user_id()
    order = logbook_order()
    page, per_page = logbook_pagination()
    show_all = per_page is None

    from flights.list_filters import (  # pyright: ignore[reportMissingImports]
        PILOT_CREW_CHOICES,
        apply_filters,
        parse_filters,
    )

    filters = parse_filters(request.args, PILOT_CREW_CHOICES)
    # "All" is never remembered: the next visit opens on the usual page size.
    _remember_logbook_view(page, order, str(per_page or DEFAULT_PAGE_SIZE), filters)

    q = apply_filters(_my_entries_query(uid), filters, uid).order_by(
        *logbook_sort_columns(order)
    )

    show_all_truncated = False
    if show_all:
        entries, show_all_truncated = capped_rows(q)
        pagination = None
    else:
        pagination = q.paginate(page=page, per_page=per_page, error_out=False)
        entries = pagination.items

    totals = _compute_totals_sql(uid)
    logbook_milestone = session.pop("logbook_milestone", None)

    active_minimums = _active_minimums_revision(uid)
    minimums_breaches = (
        recency_breaches(active_minimums, uid) if active_minimums else []
    )

    from services.data_checks import (  # pyright: ignore[reportMissingImports]
        category_labels,
        pilot_open_findings,
    )

    data_check_findings = pilot_open_findings(uid)
    db.session.commit()  # a refreshed findings cache

    return render_template(
        "pilots/logbook.html",
        entries=entries,
        pagination=pagination,
        totals=totals,
        order=order,
        show_all_truncated=show_all_truncated,
        show_all_limit=SHOW_ALL_LIMIT,
        per_page="all" if show_all else str(per_page),  # validated, never raw
        valid_per_page=PAGE_SIZES,
        logbook_milestone=logbook_milestone,
        LogbookEntryType=LogbookEntryType,
        minimums_breaches=minimums_breaches,
        crew_invites=pending_invites_for_user(uid),
        crew_claims=pending_claims_to_review(uid),
        flight_corrections=pending_suggestions_to_review(uid),
        crew_roles=CrewRole,
        filters=filters,
        data_check_findings=data_check_findings,
        data_check_categories=category_labels(),
    )


_PAPER_LANDING_KEYS = frozenset({"landings_day", "landings_night"})
_paper_size = int_in(1, 200)


def _paper_cells(totals: dict[str, int | float]) -> dict[str, str]:
    cells = {}
    for key, value in totals.items():
        if key in _PAPER_LANDING_KEYS:
            cells[key] = str(value)
        else:
            hours, minutes = divmod(round(value * 60), 60)
            cells[key] = f"{hours}:{minutes:02d}"
    return cells


@pilots_bp.get("/pilot/logbook/paper-totals")
@login_required
@require_pilot_access
def paper_logbook_totals() -> ResponseReturnValue:
    uid = _current_user_id()
    size = request.args.get("size", 11, type=_paper_size)
    first_id = request.args.get("first", type=db_id)
    last_id = request.args.get("last", type=db_id)

    opening = and_(
        Flight.source.is_not_distinct_from("import"),
        Flight.notes.is_not_distinct_from(OPENING_BALANCE_NOTE),
    )
    choices = (
        _my_entries_query(uid)
        .with_entities(
            Flight.id,
            Flight.date,
            Flight.departure_icao,
            Flight.arrival_icao,
            Flight.departure_time,
            Flight.entry_type,
            func.coalesce(
                Aircraft.registration, Flight.other_aircraft_registration
            ).label("registration"),
        )
        .outerjoin(Aircraft, Aircraft.id == Flight.aircraft_id)
        .filter(~opening)
        .order_by(Flight.date, Flight.id)
        .all()
    )
    positions = {entry.id: index for index, entry in enumerate(choices)}
    start = positions.get(first_id, 0)
    end = positions.get(last_id, min(start + size, len(choices)) - 1)
    invalid = (
        (bool(request.args.get("first")) and first_id not in positions)
        or (bool(request.args.get("last")) and last_id not in positions)
        or (bool(choices) and (end < start or end - start + 1 > size))
    )

    entries = choices[start : end + 1] if not invalid else []
    totals = []
    if entries:
        first, last = entries[0], entries[-1]
        key = tuple_(Flight.date, Flight.id)
        start_key = (first.date, first.id)
        end_key = (last.date, last.id)
        brought = _compute_totals_sql(uid, or_(opening, key < start_key))
        page = _compute_totals_sql(uid, ~opening, key >= start_key, key <= end_key)
        carried = {key: brought[key] + value for key, value in page.items()}
        totals = [_paper_cells(row) for row in (brought, page, carried)]

    return render_template(
        "pilots/paper_logbook_totals.html",
        choices=choices,
        entries=entries,
        totals=totals,
        invalid=invalid,
        size=size,
        first_id=first_id,
        last_id=last_id,
        previous_id=choices[max(0, start - size)].id if entries and start else None,
        previous_last_id=choices[start - 1].id if entries and start else None,
        next_id=choices[end + 1].id if entries and end + 1 < len(choices) else None,
        LogbookEntryType=LogbookEntryType,
    )


def _my_data_check(flight_id: int) -> tuple[Any, Any]:
    """The flight, one the current pilot is crew on, and its open finding
    named by the form's key (None when it no longer applies); 404 for
    another pilot's flight or a finding that is the aircraft owners' (a
    counter gap, an overlap)."""
    from services.data_checks import (  # pyright: ignore[reportMissingImports]
        PILOT_KINDS,
        find,
    )

    uid = _current_user_id()
    flight = db.session.get(Flight, flight_id)
    if flight is None or uid not in (flight.pic_user_id, flight.second_crew_user_id):
        abort(404)
    key = request.form.get("key", "")
    if key.split(":", 1)[0] not in PILOT_KINDS:
        abort(404)
    from services.airfields import (  # pyright: ignore[reportMissingImports]
        airfields_for_user,
    )

    # Checked as the pilot's own list is: with all their hangars' fields.
    return flight, find(flight, key, airfields_for_user(uid))


@pilots_bp.post("/pilot/logbook/data-checks/<int:flight_id>/fix")
@login_required
@require_pilot_access
def data_check_fix(flight_id: int) -> ResponseReturnValue:
    """Correct one of the pilot's flights with the GPS value of a finding."""
    from services.data_checks import (  # pyright: ignore[reportMissingImports]
        apply_suggestion,
    )

    flight, finding = _my_data_check(flight_id)
    if finding is None or not apply_suggestion(flight, finding):
        flash(_("This difference no longer applies."), "info")
    else:
        activity(
            "data_check.fixed",
            flight_id=flight.id,
            kind=finding.kind,
            old=finding.logged,
            new=finding.suggestion,
        )
        flash(
            _(
                "Flight corrected: %(old)s → %(new)s. Nothing else was changed; "
                "the flight's notes record the paper logbook value.",
                old=finding.logged or "—",
                new=finding.suggestion,
            ),
            "success",
        )
    db.session.commit()
    return redirect(url_for("pilots.logbook", _anchor="data-checks"))


@pilots_bp.post("/pilot/logbook/data-checks/<int:flight_id>/dismiss")
@login_required
@require_pilot_access
def data_check_dismiss(flight_id: int) -> ResponseReturnValue:
    """Leave one finding on the pilot's flight as it is."""
    from services.data_checks import (  # pyright: ignore[reportMissingImports]
        dismiss_findings,
    )

    flight, finding = _my_data_check(flight_id)
    if finding is not None and dismiss_findings([finding], _current_user_id()):
        activity("data_check.dismissed", flight_id=flight.id, key=finding.key)
    flash(_("Difference dismissed."), "info")
    db.session.commit()
    return redirect(url_for("pilots.logbook", _anchor="data-checks"))


def _compute_totals_sql(
    pilot_user_id: int, *scope: ColumnElement[bool]
) -> dict[str, int | float]:
    """Aggregate pilot totals, optionally restricted to a paper page range.

    FSTD/simulator sessions only count towards the Sim (fstd_duration)
    total: their night/instrument and function (PIC/co-pilot/dual/
    instructor) hours are left out of those totals, like their (already
    nulled) landings and single/multi-pilot time.

    Shared EASA figures (night/instrument time, landings, single_pilot_se/me,
    multi_pilot, fstd_duration) are summed once per row regardless of which
    slot this pilot occupies — they describe the flight, not the occupant.
    function_pic only ever belongs to the pic_user_id slot's own hours, and
    function_copilot/dual/instructor only to the second_crew_user_id slot's
    (see Flight's docstring) — each summed with its own slot-scoped filter,
    so a flight where this pilot was PIC doesn't accidentally credit them
    with the other occupant's dual/instructor time, or vice versa.
    """
    mine = or_(
        Flight.pic_user_id == pilot_user_id,
        Flight.second_crew_user_id == pilot_user_id,
    )
    not_fstd = Flight.entry_type != LogbookEntryType.FSTD

    def flight_sum(col: Any) -> Any:
        return func.sum(case((not_fstd, col)))

    row = (
        db.session.query(
            flight_sum(Flight.night_time),
            flight_sum(Flight.instrument_time),
            flight_sum(Flight.landings_day),
            flight_sum(Flight.landings_night),
            flight_sum(Flight.single_pilot_se),
            flight_sum(Flight.single_pilot_me),
            flight_sum(Flight.multi_pilot),
            func.sum(Flight.fstd_duration),
        )
        .filter(mine, *scope)
        .one()
    )
    # On a flight with no other pilot linked, every function column is this
    # pilot's own (the rule visible_function_fields shows rows by): a
    # standalone entry, an imported instructor row or the opening balance
    # sits in the PIC slot yet carries dual / co-pilot / instructor time.
    alone_as_pic = and_(
        Flight.pic_user_id == pilot_user_id, Flight.second_crew_user_id.is_(None)
    )
    alone_as_second = and_(
        Flight.second_crew_user_id == pilot_user_id, Flight.pic_user_id.is_(None)
    )
    fn_pic = (
        db.session.query(func.sum(Flight.function_pic))
        .filter(
            or_(Flight.pic_user_id == pilot_user_id, alone_as_second), not_fstd, *scope
        )
        .scalar()
    )
    fn_second = (
        db.session.query(
            func.sum(Flight.function_copilot),
            func.sum(Flight.function_dual),
            func.sum(Flight.function_instructor),
        )
        .filter(
            or_(Flight.second_crew_user_id == pilot_user_id, alone_as_pic),
            not_fstd,
            *scope,
        )
        .one()
    )

    sp_se = round(float(row[4] or 0), 1)
    sp_me = round(float(row[5] or 0), 1)
    multi = round(float(row[6] or 0), 1)

    return {
        "night_time": round(float(row[0] or 0), 1),
        "instrument_time": round(float(row[1] or 0), 1),
        "landings_day": int(row[2] or 0),
        "landings_night": int(row[3] or 0),
        "single_pilot_se": sp_se,
        "single_pilot_me": sp_me,
        "multi_pilot": multi,
        # FSTD/simulator sessions are excluded from flight-time totals — they
        # are not flight hours, only single_pilot_se/me and multi_pilot count.
        "total_flight_time": round(sp_se + sp_me + multi, 1),
        "function_pic": round(float(fn_pic or 0), 1),
        "function_copilot": round(float(fn_second[0] or 0), 1),
        "function_dual": round(float(fn_second[1] or 0), 1),
        "function_instructor": round(float(fn_second[2] or 0), 1),
        "fstd_duration": round(float(row[7] or 0), 1),
    }


# ── New entry ────────────────────────────────────────────────────────────────


@pilots_bp.route("/pilot/logbook/new", methods=["GET", "POST"])
@login_required
@require_pilot_access
def new_entry() -> ResponseReturnValue:
    uid = _current_user_id()

    if request.method == "POST":
        values, errors = parse_pilot_fields(request.form)
        if errors:
            for e in errors:
                flash(e, "danger")
            return render_template(
                "pilots/entry_form.html",
                entry=None,
                form=request.form,
                action="new",
                openaip_key=_openaip_key(),
                LogbookEntryType=LogbookEntryType,
                FstdType=FstdType,
                crew_name_suggestions=_crew_name_suggestions(uid),
            ), 422
        entry = Flight(pic_user_id=uid)
        apply_pilot_fields(entry, values)
        db.session.add(entry)
        db.session.flush()
        _apply_gps_to_pilot_entry(entry)
        db.session.commit()
        _check_logbook_milestone(entry, uid)
        flash(_("Logbook entry saved."), "success")
        return redirect(url_for("pilots.logbook"))

    return render_template(
        "pilots/entry_form.html",
        entry=None,
        form={},
        action="new",
        openaip_key=_openaip_key(),
        LogbookEntryType=LogbookEntryType,
        FstdType=FstdType,
        crew_name_suggestions=_crew_name_suggestions(uid),
    )


# ── Edit entry ────────────────────────────────────────────────────────────────


@pilots_bp.route("/pilot/logbook/<int:entry_id>/edit", methods=["GET", "POST"])
@login_required
@require_pilot_access
def edit_entry(entry_id: int) -> ResponseReturnValue:
    uid = _current_user_id()
    entry = db.session.get(Flight, entry_id)
    if not entry or (entry.pic_user_id != uid and entry.second_crew_user_id != uid):
        abort(404)

    if entry.aircraft_id:
        return redirect(
            url_for("flights.edit_flight", flight_id=entry.id, **logbook_context())
        )

    # Confirmed on someone else's flight: only their own part is editable
    # (flights/shared_flight.py).
    if not can_edit_shared(entry, uid, current_user_role()):
        return redirect(
            url_for("flights.crew_entry", flight_id=entry.id, **logbook_context())
        )

    if request.method == "POST":
        values, errors = parse_pilot_fields(request.form)
        if errors:
            for e in errors:
                flash(e, "danger")
            return render_template(
                "pilots/entry_form.html",
                entry=entry,
                form=request.form,
                action="edit",
                openaip_key=_openaip_key(),
                LogbookEntryType=LogbookEntryType,
                FstdType=FstdType,
                crew_name_suggestions=_crew_name_suggestions(uid),
            ), 422
        shared_before = shared_snapshot(entry)
        other_pilots = protect_other_pilots(entry, uid)
        apply_pilot_fields(entry, values)
        restore_other_pilots(entry, other_pilots)
        _apply_gps_to_pilot_entry(entry, existing=True)
        db.session.commit()
        notify_shared_changes(entry, uid, shared_before)
        flash(_("Logbook entry updated."), "success")
        return redirect(logbook_return_url(entry.id) or logbook_list_url())

    return render_template(
        "pilots/entry_form.html",
        entry=entry,
        form={},
        action="edit",
        openaip_key=_openaip_key(),
        LogbookEntryType=LogbookEntryType,
        FstdType=FstdType,
        crew_name_suggestions=_crew_name_suggestions(uid),
    )


# ── Delete entry ──────────────────────────────────────────────────────────────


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


@pilots_bp.route("/pilot/logbook/<int:entry_id>/delete", methods=["POST"])
@login_required
@require_pilot_access
def delete_entry(entry_id: int) -> ResponseReturnValue:
    uid = _current_user_id()
    entry = db.session.get(Flight, entry_id)
    if not entry or (entry.pic_user_id != uid and entry.second_crew_user_id != uid):
        abort(404)

    # Another pilot has this flight in their logbook too: only remove this
    # pilot's own link — never their colleague's hours (flights/crew_removal.py).
    if entry.other_linked_user_ids(uid):
        remove_flight_for_user(entry, uid)
        db.session.commit()
        flash(
            _(
                "Flight removed from your logbook. It stays in the other "
                "pilot's logbook."
            ),
            "success",
        )
        return redirect(logbook_list_url())

    # Unified model: there's only one row now, so deleting it removes both
    # the pilot's own record and the airframe log entry at once (no more
    # separate "also delete the linked flight" choice). If it's a managed
    # aircraft's row, still gate on aircraft access — not just crew identity
    # — before deleting shared airframe data.
    if entry.aircraft_id and not user_can_access_aircraft(entry.aircraft_id):
        abort(403)

    _delete_upload(entry.flight_counter_photo)
    _delete_upload(entry.engine_counter_photo)
    _delete_upload(entry.flight_counter_photo_preflight)
    _delete_upload(entry.engine_counter_photo_preflight)
    delete_flight_row(entry, session.get("user_id"))
    db.session.commit()
    flash(_("Logbook entry deleted."), "success")
    return redirect(logbook_list_url())


# ── GPS track helper ──────────────────────────────────────────────────────────


def _apply_gps_to_pilot_entry(entry: Flight, existing: bool = False) -> None:
    """Create the GpsTrack of a new pilot logbook entry from form data, or
    — *existing* entry — add a newly uploaded file to its track."""
    f = request.form
    gps_geojson_raw = f.get("gps_geojson", "").strip()
    gps_filename = f.get("gps_filename", "").strip() or None
    gps_source_file = resolve_pilot_archive_name(
        current_app.config.get("UPLOAD_FOLDER", "/data/uploads"),
        _current_user_id(),
        f.get("gps_archive", "").strip() or None,
    )
    if not gps_geojson_raw and not gps_filename:
        return

    geojson = None
    if gps_geojson_raw:
        with contextlib.suppress(
            ValueError
        ):  # malformed hidden field — GPS track simply not applied
            geojson = json.loads(gps_geojson_raw)

    def _parse_dt(raw: str) -> "_datetime | None":
        try:
            return _datetime.fromisoformat(raw) if raw else None
        except ValueError:
            return None

    block_off = _parse_dt(f.get("gps_block_off_utc", "").strip())
    block_on = _parse_dt(f.get("gps_block_on_utc", "").strip())
    dep = f.get("departure_place", "").strip().upper()[:4] or None
    arr = f.get("arrival_place", "").strip().upper()[:4] or None

    if entry.gps_track_id and not (gps_filename or gps_source_file):
        return  # no new upload: the track the form echoes back stays as is
    if existing:
        # An existing entry: the file is added to its track (or becomes it),
        # the entry's recorded data staying as entered (services.gps_link).
        from services.gps_link import (  # pyright: ignore[reportMissingImports]
            link_track,
        )

        if geojson is not None:
            link_track(
                entry,
                geojson=geojson,
                files=[gps_source_file] if gps_source_file else [],
                block_off=block_off,
                block_on=block_on,
                source_filename=gps_filename,
                departure_icao=dep,
                arrival_icao=arr,
                taxi=f.get("gps_ground_only") == "1",
            )
        return

    gt = GpsTrack(
        source_filename=gps_filename,
        source_files=[gps_source_file] if gps_source_file else None,
        block_off_utc=block_off,
        block_on_utc=block_on,
        departure_icao=dep,
        arrival_icao=arr,
        geojson=geojson,
    )
    db.session.add(gt)
    db.session.flush()
    entry.gps_track_id = gt.id


# ── Logbook Import ────────────────────────────────────────────────────────────

_IMPORT_SESSION_KEY = "logbook_import"
_IMPORT_REVIEW_SESSION_KEY = "logbook_import_review"
_ALLOWED_IMPORT_EXTS = {".csv", ".xlsx", ".xls"}
_MAX_IMPORT_BYTES = 10 * 1024 * 1024  # 10 MB


def _import_tmp_dir() -> str:
    folder = current_app.config.get("UPLOAD_FOLDER", "/data/uploads")
    d = os.path.join(folder, IMPORT_TMP_DIRNAME)
    os.makedirs(d, exist_ok=True)
    return d


def _cleanup_previous_tmp(uid: int) -> None:
    """Delete any leftover temp import file for this user, including one
    left behind by an abandoned conflict-review (started a fresh upload
    instead of finishing it)."""
    meta = session.get(_IMPORT_SESSION_KEY)
    if meta and meta.get("uid") == uid:
        tmp = meta.get("tmp_path")
        if tmp and os.path.isfile(tmp):
            try:
                os.remove(tmp)
            except OSError as exc:
                current_app.logger.debug("cleanup tmp import file: %s", exc)
    session.pop(_IMPORT_SESSION_KEY, None)

    review_state = session.get(_IMPORT_REVIEW_SESSION_KEY)
    if review_state and review_state.get("uid") == uid:
        tmp = review_state.get("tmp_path")
        if tmp and os.path.isfile(tmp):
            try:
                os.remove(tmp)
            except OSError as exc:
                current_app.logger.debug("cleanup tmp review file: %s", exc)
    session.pop(_IMPORT_REVIEW_SESSION_KEY, None)


@pilots_bp.route("/pilot/logbook/import", methods=["GET", "POST"])
@login_required
@require_pilot_access
def import_upload() -> ResponseReturnValue:
    uid = _current_user_id()

    if request.method == "GET":
        return render_template("pilots/import_upload.html")

    # ── POST: receive file, parse, present mapping page ───────────────────────
    uploaded = request.files.get("logbook_file")
    if not uploaded or not uploaded.filename:
        flash(_("Please select a file to upload."), "danger")
        return render_template("pilots/import_upload.html"), 422

    ext = os.path.splitext(uploaded.filename)[1].lower()
    if ext not in _ALLOWED_IMPORT_EXTS:
        flash(
            _("Unsupported format. Please upload a .csv or .xlsx file."),
            "danger",
        )
        return render_template("pilots/import_upload.html"), 422

    data = uploaded.read()
    if len(data) > _MAX_IMPORT_BYTES:
        flash(_("File too large (maximum 10 MB)."), "danger")
        return render_template("pilots/import_upload.html"), 422

    try:
        parsed = parse_file(data, uploaded.filename)
    except ValueError as exc:
        flash(str(exc), "danger")
        return render_template("pilots/import_upload.html"), 422

    # Save to a temp file so execute step can re-parse without re-upload
    _cleanup_previous_tmp(uid)
    safe_base = secure_filename(uploaded.filename) or "upload"
    tmp_name = f"import_{uid}_{uuid.uuid4().hex}_{safe_base}"
    tmp_path = os.path.join(_import_tmp_dir(), tmp_name)
    with open(tmp_path, "wb") as fh:
        fh.write(data)

    session[_IMPORT_SESSION_KEY] = {
        "uid": uid,
        "tmp_path": tmp_path,
        "original_filename": uploaded.filename,
        "norm_cols": parsed.norm_cols,
        "raw_cols": parsed.raw_cols,
        "fingerprint": parsed.fingerprint,
    }

    # Look up saved mappings for this pilot
    saved = LogbookImportMapping.query.filter_by(pilot_user_id=uid).all()
    proposal = propose_mapping(parsed, saved)

    preview = preview_rows(parsed, proposal.mapping, n=5)

    return render_template(
        "pilots/import_map.html",
        norm_cols=parsed.norm_cols,
        raw_cols=parsed.raw_cols,
        base_norm_cols=[_norm(r) for r in parsed.raw_cols],
        mapping=proposal.mapping,
        match_type=proposal.match_type,
        fuzzy_score=proposal.fuzzy_score,
        target_fields=TARGET_FIELDS,
        preview=preview,
        filename=uploaded.filename,
        type_hints=type_hints(parsed, proposal.mapping),
    )


@pilots_bp.route("/pilot/logbook/import/execute", methods=["POST"])
@login_required
@require_pilot_access
def import_execute() -> ResponseReturnValue:
    uid = _current_user_id()
    meta = session.get(_IMPORT_SESSION_KEY)

    if not meta or meta.get("uid") != uid:
        flash(_("Import session expired. Please upload the file again."), "warning")
        return redirect(url_for("pilots.import_upload"))

    tmp_path: str = meta["tmp_path"]
    original_filename: str = meta["original_filename"]
    norm_cols: list[str] = meta["norm_cols"]
    fingerprint: str = meta["fingerprint"]

    if not os.path.isfile(tmp_path):
        flash(_("Temporary file not found. Please upload the file again."), "warning")
        session.pop(_IMPORT_SESSION_KEY, None)
        return redirect(url_for("pilots.import_upload"))

    # Reconstruct mapping from form
    mapping: dict[str, str] = {}
    for col in norm_cols:
        val = request.form.get(f"mapping_{col}", "ignore").strip()
        mapping[col] = val if val in TARGET_FIELDS else "ignore"

    # Validate: at least 'date' must be mapped
    if "date" not in mapping.values():
        flash(_("You must map at least one column to 'Date'."), "danger")
        # Re-render the mapping page
        with open(tmp_path, "rb") as fh:
            data = fh.read()
        try:
            parsed = parse_file(data, original_filename)
        except ValueError:
            session.pop(_IMPORT_SESSION_KEY, None)
            return redirect(url_for("pilots.import_upload"))
        preview = preview_rows(parsed, mapping, n=5)
        return render_template(
            "pilots/import_map.html",
            norm_cols=parsed.norm_cols,
            raw_cols=parsed.raw_cols,
            base_norm_cols=[_norm(r) for r in parsed.raw_cols],
            mapping=mapping,
            match_type="alias",
            fuzzy_score=0.0,
            target_fields=TARGET_FIELDS,
            preview=preview,
            filename=original_filename,
            type_hints=type_hints(parsed, mapping),
        ), 422

    # Parse opening balance
    opening_balance: dict[str, float | None] = {}
    ob_fields = [
        "single_pilot_se",
        "single_pilot_me",
        "multi_pilot",
        "night_time",
        "instrument_time",
        "function_pic",
        "function_copilot",
        "function_dual",
        "function_instructor",
    ]
    for f_name in ob_fields:
        raw = request.form.get(f"ob_{f_name}", "").strip()
        opening_balance[f_name] = parse_duration_value(raw) if raw else None

    # Re-parse the temp file
    with open(tmp_path, "rb") as fh:
        data = fh.read()
    try:
        parsed = parse_file(data, original_filename)
    except ValueError as exc:
        flash(str(exc), "danger")
        session.pop(_IMPORT_SESSION_KEY, None)
        return redirect(url_for("pilots.import_upload"))

    # Create or reuse the mapping record
    saved_mappings = LogbookImportMapping.query.filter_by(pilot_user_id=uid).all()
    mapping_record: LogbookImportMapping | None = None
    for m in saved_mappings:
        if m.source_fingerprint == fingerprint:
            # Update the saved mapping with the user's potentially-refined choices
            m.column_mapping = json.dumps(mapping)
            mapping_record = m
            break
    if mapping_record is None:
        mapping_record = LogbookImportMapping(
            pilot_user_id=uid,
            source_fingerprint=fingerprint,
            column_mapping=json.dumps(mapping),
            source_columns=json.dumps(norm_cols),
            created_at=_datetime.now(UTC),
        )
        db.session.add(mapping_record)
    db.session.flush()  # get mapping_record.id

    # Create the batch record (row counts filled in after execute)
    batch = LogbookImportBatch(
        pilot_user_id=uid,
        mapping_id=mapping_record.id,
        source_filename=original_filename,
        imported_at=_datetime.now(UTC),
    )
    db.session.add(batch)
    db.session.flush()  # get batch.id

    resolved_opening_balance = (
        opening_balance if any(opening_balance.values()) else None
    )

    # Rows that look like they might be an edited version of an existing
    # entry (score >= _CANDIDATE_MIN_SCORE) need a human decision, not a
    # guess — carve them out of this pass and route them through the
    # interactive review step below instead of silently importing or
    # skipping them.
    all_conflicts = find_conflicting_rows(parsed, mapping, uid)
    # A row whose only match is the same flight logged from the airframe
    # side just completes it — merged straight away, no decision needed.
    auto_merges, conflicts = split_auto_merges(all_conflicts)
    for auto_conflict, existing_id in auto_merges:
        merge_into_existing(
            db.session.get(Flight, existing_id),
            auto_conflict.kwargs,
            uid,
            fill_only=True,
        )

    result = execute_import(
        parsed=parsed,
        mapping=mapping,
        pilot_user_id=uid,
        batch_id=batch.id,
        opening_balance=resolved_opening_balance,
        skip_row_nums={c.row_num for c in all_conflicts},
    )

    batch.row_count = result.imported
    batch.subtotal_count = result.subtotals
    batch.skipped_count = len(result.skipped)
    batch.has_opening_balance = result.has_opening_balance

    db.session.commit()

    if auto_merges:
        flash(
            ngettext(
                "One row matched a flight already in the aircraft log and was "
                "merged into it.",
                "%(n)d rows matched a flight already in the aircraft log and "
                "were merged into it.",
                len(auto_merges),
                n=len(auto_merges),
            ),
            "info",
        )

    if conflicts:
        # Defer the aircraft-link pass and tmp-file cleanup until every
        # conflict is resolved — _finalize_import_review does both, covering
        # entries added during review as well as the ones just committed.
        session[_IMPORT_REVIEW_SESSION_KEY] = {
            "uid": uid,
            "tmp_path": tmp_path,
            "original_filename": original_filename,
            "mapping": mapping,
            "batch_id": batch.id,
            "resolved": {},
            "auto_merged": [c.row_num for c, _eid in auto_merges],
        }
        session.pop(_IMPORT_SESSION_KEY, None)
        session.modified = True

        flash(
            _(
                "%(imported)d entries imported so far. %(n)d rows look like they "
                "might already be in your logbook with different data — please "
                "review them below.",
                imported=result.imported,
                n=len(conflicts),
            ),
            "info",
        )
        if result.duplicates:
            detail = "; ".join(
                reason if r == 0 else f"row {r}: {reason}"
                for r, reason in result.duplicates[:5]
            )
            if len(result.duplicates) > 5:
                detail += f" … and {len(result.duplicates) - 5} more"
            flash(
                _("Rows already in your logbook, skipped: %(detail)s", detail=detail),
                "info",
            )
        if result.skipped:
            detail = "; ".join(f"row {r}: {reason}" for r, reason in result.skipped[:5])
            if len(result.skipped) > 5:
                detail += f" … and {len(result.skipped) - 5} more"
            flash(_("Skipped rows: %(detail)s", detail=detail), "warning")

        return redirect(url_for("pilots.import_review"))

    # Promote newly imported standalone entries to managed aircraft, where
    # the registration matches one.
    new_entries = (
        Flight.query.filter(
            Flight.import_batch_id == batch.id,
            Flight.aircraft_id.is_(None),
            Flight.other_aircraft_registration.isnot(None),
        )
        .order_by(Flight.date.asc(), Flight.id.asc())
        .all()
    )
    ac_created = link_entries_to_aircraft(new_entries)
    if ac_created > 0:
        db.session.commit()

    # Clean up temp file and session
    try:
        os.remove(tmp_path)
    except OSError as exc:
        current_app.logger.debug("cleanup tmp import file: %s", exc)
    session.pop(_IMPORT_SESSION_KEY, None)

    # Duplicates are a normal, expected outcome — e.g. re-uploading a
    # spreadsheet after appending a few new flights — not an error, so these
    # messages stay in the "success"/"info" register rather than "warning".
    if result.imported == 0 and result.duplicates:
        flash(
            _(
                "All entries in this file were already in your logbook — "
                "nothing new was imported."
            ),
            "success",
        )
    else:
        from flights.routes import _skipped_rows_summary

        n_dup = len(result.duplicates)
        if result.duplicates:
            parts = [
                ngettext(
                    "Import complete: one new entry imported.",
                    "Import complete: %(n)d new entries imported.",
                    result.imported,
                    n=result.imported,
                ),
                ngettext(
                    "One row was already in your logbook and was skipped.",
                    "%(n)d rows were already in your logbook and were skipped.",
                    n_dup,
                    n=n_dup,
                ),
            ]
        elif result.imported:
            parts = [
                ngettext(
                    "Import complete: one entry imported.",
                    "Import complete: %(n)d entries imported.",
                    result.imported,
                    n=result.imported,
                )
            ]
        else:
            parts = [_("Import complete: no entries imported.")]
        flash(" ".join(parts + _skipped_rows_summary(result)), "success")
    if ac_created > 0:
        flash(
            ngettext(
                "%(n)d aircraft log entry was also created for your managed aircraft.",
                "%(n)d aircraft log entries were also created for your managed aircraft.",
                ac_created,
                n=ac_created,
            ),
            "info",
        )
    if result.duplicates:
        detail = "; ".join(
            reason if r == 0 else f"row {r}: {reason}"
            for r, reason in result.duplicates[:5]
        )
        if len(result.duplicates) > 5:
            detail += f" … and {len(result.duplicates) - 5} more"
        flash(
            _("Rows already in your logbook, skipped: %(detail)s", detail=detail),
            "info",
        )
    if result.skipped:
        detail = "; ".join(f"row {r}: {reason}" for r, reason in result.skipped[:5])
        if len(result.skipped) > 5:
            detail += f" … and {len(result.skipped) - 5} more"
        flash(_("Skipped rows: %(detail)s", detail=detail), "warning")

    if result.parse_warnings:
        n = len(result.parse_warnings)
        examples = "; ".join(
            f"row {r}, {target}: {raw}"
            for r, _col, target, raw in result.parse_warnings[:3]
        )
        if n > 3:
            examples += f" … +{n - 3}"
        flash(
            ngettext(
                "One cell value could not be parsed and was imported as blank: %(examples)s",
                "%(n)d cell values could not be parsed and were imported as blank: %(examples)s",
                n,
                n=n,
                examples=examples,
            ),
            "warning",
        )

    if result.total_mismatch_warnings:
        n = len(result.total_mismatch_warnings)
        examples = "; ".join(
            _(
                "row %(row)d (source %(src).1f h, computed %(comp).1f h)",
                row=r,
                src=src,
                comp=comp,
            )
            for r, src, comp in result.total_mismatch_warnings[:3]
        )
        if n > 3:
            examples += f" … +{n - 3}"
        flash(
            ngettext(
                "One row has a total flight time that doesn't match the sum of its components — please review: %(examples)s",
                "%(n)d rows have a total flight time that doesn't match the sum of their components — please review: %(examples)s",
                n,
                n=n,
                examples=examples,
            ),
            "warning",
        )

    return redirect(url_for("pilots.import_history"))


def _review_excluded_rows(state: dict[str, Any]) -> set[int]:
    """Rows the review step no longer offers: already resolved, or merged
    automatically when the import ran."""
    return {int(k) for k in state.get("resolved", {})} | set(
        state.get("auto_merged", [])
    )


def _finalize_import_review(state: dict[str, Any]) -> ResponseReturnValue:
    """Common tail once every conflict row from a review has a decision:
    aircraft-link pass (covers both the rows auto-imported before the review
    started and any resolved as 'new' during it), tmp-file/session cleanup,
    summary flash, redirect to history — the same shape as the no-conflicts
    tail of import_execute above."""
    batch_id: int = state["batch_id"]
    tmp_path: str = state["tmp_path"]

    new_entries = (
        Flight.query.filter(
            Flight.import_batch_id == batch_id,
            Flight.aircraft_id.is_(None),
            Flight.other_aircraft_registration.isnot(None),
        )
        .order_by(Flight.date.asc(), Flight.id.asc())
        .all()
    )
    ac_created = link_entries_to_aircraft(new_entries)
    if ac_created > 0:
        db.session.commit()

    try:
        os.remove(tmp_path)
    except OSError as exc:
        current_app.logger.debug("cleanup tmp review file: %s", exc)
    session.pop(_IMPORT_REVIEW_SESSION_KEY, None)

    resolved: dict[str, str] = state.get("resolved", {})
    kept = sum(1 for d in resolved.values() if d == "keep")
    overwritten = sum(1 for d in resolved.values() if d.startswith("overwrite:"))
    added_new = sum(1 for d in resolved.values() if d == "new")

    flash(
        _(
            "Review complete: %(overwritten)d entries updated, %(new)d imported "
            "as new, %(kept)d left unchanged.",
            overwritten=overwritten,
            new=added_new,
            kept=kept,
        ),
        "success",
    )
    if ac_created > 0:
        flash(
            ngettext(
                "%(n)d aircraft log entry was also created for your managed aircraft.",
                "%(n)d aircraft log entries were also created for your managed aircraft.",
                ac_created,
                n=ac_created,
            ),
            "info",
        )

    return redirect(url_for("pilots.import_history"))


@pilots_bp.route("/pilot/logbook/import/review")
@login_required
@require_pilot_access
def import_review() -> ResponseReturnValue:
    uid = _current_user_id()
    state = session.get(_IMPORT_REVIEW_SESSION_KEY)
    if not state or state.get("uid") != uid:
        flash(_("Import session expired. Please upload the file again."), "warning")
        return redirect(url_for("pilots.import_upload"))

    tmp_path: str = state["tmp_path"]
    if not os.path.isfile(tmp_path):
        flash(_("Temporary file not found. Please upload the file again."), "warning")
        session.pop(_IMPORT_REVIEW_SESSION_KEY, None)
        return redirect(url_for("pilots.import_upload"))

    mapping: dict[str, str] = state["mapping"]
    resolved: dict[str, str] = state.get("resolved", {})

    with open(tmp_path, "rb") as fh:
        data = fh.read()
    try:
        parsed = parse_file(data, state["original_filename"])
    except ValueError:
        session.pop(_IMPORT_REVIEW_SESSION_KEY, None)
        return redirect(url_for("pilots.import_upload"))

    exclude_row_nums = _review_excluded_rows(state)
    conflicts = find_conflicting_rows(
        parsed, mapping, uid, exclude_row_nums=exclude_row_nums
    )

    if not conflicts:
        return _finalize_import_review(state)

    candidate_ids = {cid for c in conflicts for _score, cid in c.candidates}
    candidate_entries: dict[int, Flight] = (
        {e.id: e for e in Flight.query.filter(Flight.id.in_(candidate_ids))}
        if candidate_ids
        else {}
    )

    rows = [
        {
            "row_num": c.row_num,
            "kwargs": c.kwargs,
            "candidates": [
                {"id": cid, "score": score, "entry": candidate_entries.get(cid)}
                for score, cid in c.candidates
            ],
        }
        for c in conflicts
    ]

    return render_template(
        "pilots/import_review.html",
        rows=rows,
        resolved_count=len(resolved),
        total_count=len(resolved) + len(conflicts),
    )


@pilots_bp.route("/pilot/logbook/import/review/resolve", methods=["POST"])
@login_required
@require_pilot_access
def import_review_resolve() -> ResponseReturnValue:
    uid = _current_user_id()
    state = session.get(_IMPORT_REVIEW_SESSION_KEY)
    if not state or state.get("uid") != uid:
        flash(_("Import session expired. Please upload the file again."), "warning")
        return redirect(url_for("pilots.import_upload"))

    tmp_path: str = state["tmp_path"]
    mapping: dict[str, str] = state["mapping"]
    resolved: dict[str, str] = state.get("resolved", {})

    try:
        row_num = int(request.form.get("row_num", ""))
    except (ValueError, TypeError):
        flash(_("Invalid row number."), "danger")
        return redirect(url_for("pilots.import_review"))

    if str(row_num) in resolved:
        flash(_("This row has already been resolved."), "info")
        return redirect(url_for("pilots.import_review"))

    if not os.path.isfile(tmp_path):
        flash(_("Temporary file not found. Please upload the file again."), "warning")
        session.pop(_IMPORT_REVIEW_SESSION_KEY, None)
        return redirect(url_for("pilots.import_upload"))

    with open(tmp_path, "rb") as fh:
        data = fh.read()
    try:
        parsed = parse_file(data, state["original_filename"])
    except ValueError:
        session.pop(_IMPORT_REVIEW_SESSION_KEY, None)
        return redirect(url_for("pilots.import_upload"))

    exclude_row_nums = _review_excluded_rows(state)
    conflicts = find_conflicting_rows(
        parsed, mapping, uid, exclude_row_nums=exclude_row_nums
    )
    conflict: ConflictRow | None = next(
        (c for c in conflicts if c.row_num == row_num), None
    )
    if conflict is None:
        flash(_("Invalid row number."), "danger")
        return redirect(url_for("pilots.import_review"))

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
            return redirect(url_for("pilots.import_review"))
        # candidate_ids just came from find_conflicting_rows in this same
        # request, which already scopes candidates to rows linked to this
        # pilot OR unclaimed rows on this pilot's own tenant aircraft — no
        # need to re-check ownership here (and re-checking pic/second_crew
        # linkage would wrongly reject the unclaimed case, which is exactly
        # the row this decision is meant to claim).
        existing = db.session.get(Flight, existing_id)
        if existing is None:
            # candidate_ids just came from a live query in the same
            # request — only a concurrent delete from elsewhere reaches this.
            abort(404)  # pragma: no cover
        # Replace with the row's values — see merge_into_existing for what's
        # deliberately left alone. id, import_batch_id, aircraft_id and gps_*
        # links are never touched, so this entry stays outside the *current*
        # batch's rollback (it wasn't created by it) and any existing
        # aircraft/GPS linkage survives. Crew identity is recomputed the same
        # way a fresh import would, replacing whatever slot *existing*
        # previously had (e.g. an unclaimed airframe-log row being claimed
        # here for the first time).
        merge_into_existing(existing, conflict.kwargs, uid, fill_only=False)
        db.session.commit()
    elif decision == "new":
        batch_id: int = state["batch_id"]
        new_kwargs = dict(conflict.kwargs)
        _assign_pilot_identity(new_kwargs, uid)
        new_kwargs["import_batch_id"] = batch_id
        new_kwargs["source"] = "import"
        db.session.add(Flight(**new_kwargs))
        batch = db.session.get(LogbookImportBatch, batch_id)
        if batch is not None:
            batch.row_count += 1
        else:
            current_app.logger.debug(  # pragma: no cover — batch was just created
                "import_review_resolve: batch %s vanished before resolve", batch_id
            )
        db.session.commit()
    else:
        flash(_("Invalid decision."), "danger")
        return redirect(url_for("pilots.import_review"))

    resolved[str(row_num)] = decision
    state["resolved"] = resolved
    session[_IMPORT_REVIEW_SESSION_KEY] = state
    session.modified = True

    remaining = find_conflicting_rows(
        parsed, mapping, uid, exclude_row_nums=_review_excluded_rows(state)
    )
    if not remaining:
        return _finalize_import_review(state)

    return redirect(url_for("pilots.import_review"))


@pilots_bp.route("/pilot/logbook/import/review/resolve-all", methods=["POST"])
@login_required
@require_pilot_access
def import_review_resolve_all() -> ResponseReturnValue:
    """Apply one decision to every row still on the review page: overwrite
    each with its best match (see plan_bulk_overwrites), or keep the
    logbook as it is for all of them. Rows already decided one by one are
    untouched — they're no longer on the page."""
    uid = _current_user_id()
    state = session.get(_IMPORT_REVIEW_SESSION_KEY)
    if not state or state.get("uid") != uid:
        flash(_("Import session expired. Please upload the file again."), "warning")
        return redirect(url_for("pilots.import_upload"))

    decision = request.form.get("decision", "")
    if decision not in ("overwrite", "keep"):
        flash(_("Invalid decision."), "danger")
        return redirect(url_for("pilots.import_review"))

    tmp_path: str = state["tmp_path"]
    if not os.path.isfile(tmp_path):
        flash(_("Temporary file not found. Please upload the file again."), "warning")
        session.pop(_IMPORT_REVIEW_SESSION_KEY, None)
        return redirect(url_for("pilots.import_upload"))

    with open(tmp_path, "rb") as fh:
        data = fh.read()
    try:
        parsed = parse_file(data, state["original_filename"])
    except ValueError:
        session.pop(_IMPORT_REVIEW_SESSION_KEY, None)
        return redirect(url_for("pilots.import_upload"))

    mapping: dict[str, str] = state["mapping"]
    resolved: dict[str, str] = state.get("resolved", {})
    conflicts = find_conflicting_rows(
        parsed, mapping, uid, exclude_row_nums=_review_excluded_rows(state)
    )

    if decision == "keep":
        for conflict in conflicts:
            resolved[str(conflict.row_num)] = "keep"
        left: list[ConflictRow] = []
    else:
        planned, left = plan_bulk_overwrites(conflicts, resolved)
        for conflict, existing_id in planned:
            existing = db.session.get(Flight, existing_id)
            if existing is None:
                # Candidates come from a live query in this same request —
                # only a concurrent delete from elsewhere reaches this.
                abort(404)  # pragma: no cover
            # Same as the per-row "overwrite" (see import_review_resolve).
            merge_into_existing(existing, conflict.kwargs, uid, fill_only=False)
            resolved[str(conflict.row_num)] = f"overwrite:{existing_id}"
        db.session.commit()

    state["resolved"] = resolved
    session[_IMPORT_REVIEW_SESSION_KEY] = state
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

    remaining = find_conflicting_rows(
        parsed, mapping, uid, exclude_row_nums=_review_excluded_rows(state)
    )
    if not remaining:
        return _finalize_import_review(state)
    return redirect(url_for("pilots.import_review"))


@pilots_bp.route("/pilot/logbook/import/history")
@login_required
@require_pilot_access
def import_history() -> ResponseReturnValue:
    uid = _current_user_id()
    batches = (
        LogbookImportBatch.query.filter_by(pilot_user_id=uid)
        .order_by(LogbookImportBatch.imported_at.desc())
        .all()
    )
    return render_template("pilots/import_history.html", batches=batches)


@pilots_bp.route("/pilot/logbook/import/<int:batch_id>/rollback", methods=["POST"])
@login_required
@require_pilot_access
def import_rollback(batch_id: int) -> ResponseReturnValue:
    uid = _current_user_id()
    batch = db.session.get(LogbookImportBatch, batch_id)
    if not batch or batch.pilot_user_id != uid:
        abort(404)

    # Delete all entries belonging to this batch. Unified-model note: if any
    # of them were later promoted to a managed aircraft (link_entries_to_
    # aircraft), that's the same row now — rolling back removes the airframe
    # log entry too, not just the pilot's personal copy (a behaviour change
    # from the old two-table design, where the promoted FlightEntry was a
    # separate row left untouched by a pilot-side rollback).
    # An entry another pilot has in their logbook too is kept for them — only
    # this pilot's link is removed (flights/crew_removal.py).
    kept = 0
    for entry in Flight.query.filter_by(import_batch_id=batch_id).all():
        if not remove_flight_for_user(entry, uid):
            entry.import_batch_id = None
            kept += 1
    db.session.delete(batch)
    db.session.commit()

    removed = max(batch.row_count - kept, 0)
    flash(
        ngettext(
            "Import deleted: one entry removed.",
            "Import deleted: all %(count)d entries removed.",
            removed,
            count=removed,
        ),
        "success",
    )
    if kept:
        flash(
            ngettext(
                "One flight stays in another pilot's logbook; it was only "
                "removed from yours.",
                "%(count)d flights stay in other pilots' logbooks; they were "
                "only removed from yours.",
                kept,
                count=kept,
            ),
            "info",
        )
    return redirect(url_for("pilots.import_history"))


# ── Pilot GPS import (airplane-agnostic batch upload) ────────────────────────

_BLOCK_TOLERANCE_PILOT = _td(minutes=15)


def _pilot_gps_tmp_dir() -> str:
    from aircraft.routes import _gps_tmp_dir

    return _gps_tmp_dir()


def _pilot_tenant_id(user_id: int) -> int | None:
    from flask import has_request_context
    from utils import current_membership

    tu = (
        current_membership()
        if has_request_context() and session.get("user_id") == user_id
        else TenantUser.query.filter_by(user_id=user_id).first()
    )
    return tu.tenant_id if tu else None


def _crew_name_suggestions(user_id: int) -> list[str]:
    tenant_id = _pilot_tenant_id(user_id)
    return tenant_pilot_names(tenant_id) if tenant_id is not None else []


def _pilot_match_segment(
    user_id: int, seg: dict[str, Any], block_off: "_datetime", block_on: "_datetime"
) -> list["Flight"]:
    """Find Flight records the pilot is associated with whose GPS block
    times are this segment's (services.gps_link.block_match)."""
    from services.gps_link import block_match  # pyright: ignore[reportMissingImports]
    from sqlalchemy import or_  # pyright: ignore[reportMissingImports]

    tol = _BLOCK_TOLERANCE_PILOT

    return [
        f
        for f in Flight.query.filter(
            or_(Flight.pic_user_id == user_id, Flight.second_crew_user_id == user_id),
            Flight.block_off_utc.isnot(None),
            Flight.block_on_utc.isnot(None),
            Flight.block_off_utc < block_on + tol,
            Flight.block_on_utc > block_off - tol,
        ).all()
        if block_match(
            f, block_off, block_on, seg.get("departure_icao"), seg.get("arrival_icao")
        )
    ]


def _pilot_fuzzy_match_segment(
    user_id: int, seg: dict[str, Any], block_off: "_datetime", block_on: "_datetime"
) -> list["Flight"]:
    """Fallback when no exact GPS-block overlap exists: fuzzy-match on
    date/route/duration against the pilot's own flights (any aircraft, or
    standalone) that don't yet have real GPS block data — typically a row
    logged manually or imported from a personal-logbook CSV. Reuses the
    exact same near-match scorer the pilot-logbook-import review already
    uses (see score_gps_candidates's docstring)."""
    from aircraft.gps_import import score_gps_candidates
    from sqlalchemy import or_  # pyright: ignore[reportMissingImports]

    from pilots.logbook_import import (
        _CANDIDATE_MIN_SCORE,
        _score_candidate,
    )

    kwargs = {
        "departure_icao": seg.get("departure_icao"),
        "arrival_icao": seg.get("arrival_icao"),
        "departure_time": block_off.time(),
        "arrival_time": block_on.time(),
        # _score_candidate sums single_pilot_se/me + multi_pilot for the
        # duration comparison — scoring purposes only, the confirmed
        # entry's real classification is decided later by pilot_role.
        "single_pilot_se": seg.get("flight_time_rounded_h"),
    }
    # Only rows with no real GPS block data yet — a flight that already
    # has its own track is a different real flight, not the one the exact
    # overlap check above already ruled out.
    same_day = Flight.query.filter(
        or_(Flight.pic_user_id == user_id, Flight.second_crew_user_id == user_id),
        Flight.date == block_off.date(),
        Flight.block_off_utc.is_(None),
    ).all()
    return score_gps_candidates(
        kwargs, same_day, _score_candidate, _CANDIDATE_MIN_SCORE
    )


def _pilot_near_date_match_segment(
    user_id: int, seg: dict[str, Any], block_off: "_datetime", claimed: set[int]
) -> list["Flight"]:
    """Last resort when nothing matched on the GPS date: the pilot's flights
    on the same route logged a day or two off — a typo in a hand-entered
    logbook date (see aircraft.gps_import.rank_near_date_candidates)."""
    from aircraft.gps_import import near_date_range, rank_near_date_candidates
    from sqlalchemy import or_  # pyright: ignore[reportMissingImports]

    from pilots.logbook_import import (
        _CANDIDATE_MIN_SCORE,
        _score_candidate,
    )

    gps_date = block_off.date()
    first_day, last_day = near_date_range(gps_date)
    kwargs = {
        "departure_icao": seg.get("departure_icao"),
        "arrival_icao": seg.get("arrival_icao"),
        "departure_time": block_off.time(),
        "single_pilot_se": seg.get("flight_time_rounded_h"),
    }
    return rank_near_date_candidates(
        kwargs,
        gps_date,
        Flight.query.filter(
            or_(Flight.pic_user_id == user_id, Flight.second_crew_user_id == user_id),
            Flight.date.between(first_day, last_day),
            Flight.block_off_utc.is_(None),
            Flight.id.notin_(claimed),
        ).all(),
        _score_candidate,
        _CANDIDATE_MIN_SCORE,
    )


def _pilot_seg_match_dict(
    matches: list[Any], force_ambiguous: bool = False
) -> dict[str, Any]:
    """Summarise match results into fields stored on the segment dict.

    force_ambiguous marks a match as always needing an explicit human
    choice, even with just one candidate (a possible date typo).
    """
    if not matches:
        return {
            "matched_flight_id": None,
            "matched_flight_str": None,
            "matched_has_existing_track": False,
            "matched_aircraft_id": None,
            "matched_aircraft_reg": None,
            "matched_ambiguous": False,
            "matched_candidates": [],
        }
    from aircraft.routes import _gps_candidate_dict

    candidates = [_gps_candidate_dict(fe) for fe in matches]
    primary = matches[0]
    return {
        "matched_flight_id": primary.id,
        "matched_flight_str": candidates[0]["str"],
        "matched_has_existing_track": primary.gps_track_id is not None,
        "matched_aircraft_id": primary.aircraft_id,
        "matched_aircraft_reg": candidates[0]["aircraft_reg"],
        "matched_ambiguous": len(matches) > 1 or force_ambiguous,
        "matched_candidates": candidates,
    }


@pilots_bp.route("/pilot/gps-logs.zip")
@login_required
@require_pilot_access
def download_gps_logs() -> ResponseReturnValue:
    """Every original GPS file kept for the current pilot, as one zip: their
    own archive folder plus the files their flights' tracks link to (e.g.
    ones from an aircraft's GPS import)."""
    from services.gps_archive import (  # pyright: ignore[reportMissingImports]
        iter_archive_files,
        pilot_archive_parts,
        send_archive_zip,
    )

    uid = _current_user_id()
    folder = current_app.config.get("UPLOAD_FOLDER", "/data/uploads")
    files = iter_archive_files(folder, "/".join(pilot_archive_parts(uid)))
    files += [
        f
        for t in GpsTrack.query.join(Flight, Flight.gps_track_id == GpsTrack.id)
        .filter(
            or_(Flight.pic_user_id == uid, Flight.second_crew_user_id == uid),
            GpsTrack.source_files.isnot(None),
        )
        .all()
        for f in t.source_files or []
    ]
    response = send_archive_zip(folder, files, "my-gps-logs.zip")
    if response is None:
        flash(_("No original GPS files are kept for your logbook yet."), "info")
        return redirect(url_for("pilots.pilot_tracks"))
    return response


def _gps_upload_page(tenant_aircraft: list[Aircraft]) -> str:
    return render_template(
        "gps/import_upload.html",
        ctx="logbook",
        tenant_aircraft=tenant_aircraft,
        upload_url=url_for("pilots.pilot_gps_import_upload"),
    )


@pilots_bp.route("/pilot/gps-import", methods=["GET", "POST"])
@login_required
@require_pilot_access
def pilot_gps_import_upload() -> ResponseReturnValue:
    uid = _current_user_id()
    tenant_id = _pilot_tenant_id(uid)
    # The aircraft this pilot may log on, not every aircraft of the hangar.
    tenant_aircraft = (
        sorted(accessible_aircraft(tenant_id), key=lambda ac: ac.registration)
        if tenant_id
        else []
    )

    if request.method == "GET":
        return _gps_upload_page(tenant_aircraft)

    # ── POST: process uploaded files ──────────────────────────────────────────
    mode = request.form.get("mode", "agnostic")  # "one_aircraft" | "agnostic"
    files = request.files.getlist("gps_files")

    if not files or all(f.filename == "" for f in files):
        flash(_("Please select at least one GPS log file."), "warning")
        return _gps_upload_page(tenant_aircraft)

    from aircraft.routes import (  # pyright: ignore[reportMissingImports]
        parse_gps_uploads,
    )
    from documents.routes import _safe_join  # pyright: ignore[reportMissingImports]
    from services.gps_archive import (  # pyright: ignore[reportMissingImports]
        pilot_archive_parts,
    )

    tmp_dir = _pilot_gps_tmp_dir()
    archive_dir = _safe_join(
        current_app.config.get("UPLOAD_FOLDER", "/data/uploads"),
        *pilot_archive_parts(uid),
    )
    parsed_meta, skipped_empty = parse_gps_uploads(files, archive_dir, tmp_dir)

    if not parsed_meta:
        flash(_("No valid GPS files to import."), "warning")
        return _gps_upload_page(tenant_aircraft)

    if mode == "one_aircraft":
        aircraft_id = request.form.get("aircraft_id", type=db_id)
        if not aircraft_id:
            flash(_("Please select an aircraft."), "warning")
            return _gps_upload_page(tenant_aircraft)
        # The lists of files and segments outgrow the session cookie with
        # dozens of files: kept in a server-side file (_gps_state_save).
        _gps_state_save(
            {
                "user_id": session["user_id"],
                "aircraft_id": aircraft_id,
                "files": parsed_meta,
                "skipped_empty": skipped_empty,
            }
        )
        return redirect(url_for("aircraft.gps_import_review", aircraft_id=aircraft_id))

    # agnostic mode
    _gps_state_save(
        {
            "user_id": session["user_id"],
            "files": parsed_meta,
            "skipped_empty": skipped_empty,
        },
        "pilot_gps_import",
    )
    return redirect(url_for("pilots.pilot_gps_import_review"))


def _gps_state_load(key: str) -> dict[str, Any] | None:
    """A GPS import's state (aircraft.routes._gps_state_load)."""
    from aircraft.routes import _gps_state_load as _load

    return _load(key)


def _gps_state_save(state: dict[str, Any], key: str = "gps_import") -> None:
    """Keep a GPS import's state — its lists of files and segments in a
    server-side file, which dozens of files would make too large for the
    session cookie (aircraft.routes._gps_state_save)."""
    from aircraft.routes import _gps_state_save as _save

    _save(state, key)


def _analyse_pilot_gps_review(
    uid: int, state: dict[str, Any]
) -> list[dict[str, Any]] | ResponseReturnValue:
    """Analyse an upload for the pilot GPS review page: parse its files,
    find the flight segments and match each against the pilot's flights.
    Run once per upload (pilot_gps_import_review keeps the result): a skip
    or a confirmation then only reloads it. Returns the segments, or a
    redirect when a file can't be read any more."""
    from aircraft.gps_import import (
        apply_review_cuts,
        detect_segments,
        logged_flight_windows,
        merge_and_sort,
        merge_segments_logged_as_one,
        parse_gps_file,
    )
    from aircraft.routes import (
        _linked_pilot_entries,
        _segment_to_dict,
    )
    from sqlalchemy import or_  # pyright: ignore[reportMissingImports]

    file_metas = state["files"]
    all_parsed = []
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
            return redirect(url_for("pilots.pilot_gps_import_upload"))

    merged = merge_and_sort(all_parsed)
    hint_dep = next(
        (p.hint_departure_icao for p in all_parsed if p.hint_departure_icao), None
    )
    hint_arr = next(
        (p.hint_arrival_icao for p in all_parsed if p.hint_arrival_icao), None
    )
    from services.airfields import (  # pyright: ignore[reportMissingImports]
        airfields_for_user,
    )

    airfields = airfields_for_user(uid)
    segments = detect_segments(
        merged, hint_dep=hint_dep, hint_arr=hint_arr, airports=airfields
    )
    seg_dates = {seg.block_off_utc.date() for seg in segments}
    segments = merge_segments_logged_as_one(
        segments,
        merged,
        logged_flight_windows(
            Flight.query.filter(
                or_(Flight.pic_user_id == uid, Flight.second_crew_user_id == uid),
                Flight.date.in_(seg_dates),
            ).all()
        ),
    )
    segments = apply_review_cuts(segments, state.get("cuts", []), airfields)
    full_segs = [_segment_to_dict(seg, i) for i, seg in enumerate(segments)]

    for seg in full_segs:
        seg["matched_ground_role"] = ""
        seg["matched_ground_when"] = ""
        if seg["is_ground_only"]:
            # Never a flight of its own: see _pilot_match_ground_runs below.
            seg.update(_pilot_seg_match_dict([]))
            seg["matched_near_date"] = False
            seg["linked_pilot_entries"] = []
            continue
        block_off = _datetime.fromisoformat(seg["block_off_utc"])
        block_on = _datetime.fromisoformat(seg["block_on_utc"])
        matches = _pilot_match_segment(uid, seg, block_off, block_on)
        if not matches:
            # A logbook records times to 0.1 h: one close candidate is the
            # match; several are left to choose from (len > 1 → ambiguous).
            matches = _pilot_fuzzy_match_segment(uid, seg, block_off, block_on)
        seg.update(_pilot_seg_match_dict(matches))
        seg["matched_near_date"] = False
        if seg.get("matched_flight_id") and not seg.get("matched_ambiguous"):
            seg["linked_pilot_entries"] = _linked_pilot_entries(
                seg["matched_flight_id"], uid
            )
        else:
            seg["linked_pilot_entries"] = []

    # Nothing on the GPS date: offer a same-route flight logged a day or two
    # off (a date typo), never one another segment already matches.
    claimed = {s["matched_flight_id"] for s in full_segs if s["matched_flight_id"]}
    for seg in full_segs:
        if seg["matched_flight_id"] or seg["is_ground_only"]:
            continue
        block_off = _datetime.fromisoformat(seg["block_off_utc"])
        near = _pilot_near_date_match_segment(uid, seg, block_off, claimed)
        if near:
            seg.update(_pilot_seg_match_dict(near, force_ambiguous=True))
            seg["matched_near_date"] = True
            continue
        # Still nothing: another part of a flight that already has a track
        # (a later file of it uploaded on its own — see services.gps_link).
        from aircraft.routes import _matched_gps_spans
        from services.gps_link import (  # pyright: ignore[reportMissingImports]
            continuation_candidates,
        )
        from sqlalchemy import or_  # pyright: ignore[reportMissingImports]

        batch_spans = _matched_gps_spans(full_segs)
        parts = continuation_candidates(
            Flight.query.filter(
                or_(Flight.pic_user_id == uid, Flight.second_crew_user_id == uid),
                Flight.date == block_off.date(),
            ).all(),
            block_off,
            _datetime.fromisoformat(seg["block_on_utc"]),
            seg.get("departure_icao"),
            seg.get("arrival_icao"),
            batch_spans,
        )
        seg.update(_pilot_seg_match_dict(parts))

    _pilot_match_ground_runs(uid, full_segs)
    return full_segs


def _pilot_match_ground_runs(uid: int, full_segs: list[dict[str, Any]]) -> None:
    """Link each ground-only recording (engine running, never airborne) the
    way the aircraft GPS import does (services.gps_link.ground_run_target),
    among the pilot's own flights that day: a logged ground entry it is the
    recording of, or the flight departing or arriving within the taxi window
    at that airfield — added to its track as a taxi part. Longest first: of
    several that day, the longest is a ground entry's own recording."""
    from aircraft.routes import _gps_candidate_dict, _matched_gps_spans
    from services.gps_link import (  # pyright: ignore[reportMissingImports]
        NEARBY_TAXI_WINDOW,
        ground_run_target,
        nearby_flights,
    )
    from sqlalchemy import or_  # pyright: ignore[reportMissingImports]

    gps_spans = _matched_gps_spans(full_segs)
    claimed = {s["matched_flight_id"] for s in full_segs if s["matched_flight_id"]}
    for seg in full_segs:
        seg["ground_candidates"] = []
    for seg in sorted(
        (s for s in full_segs if s["is_ground_only"]),
        key=lambda s: (
            _datetime.fromisoformat(s["block_off_utc"])
            - _datetime.fromisoformat(s["block_on_utc"])
        ),
    ):
        off = _datetime.fromisoformat(seg["block_off_utc"])
        on = _datetime.fromisoformat(seg["block_on_utc"])
        day_flights = (
            Flight.query.filter(
                or_(Flight.pic_user_id == uid, Flight.second_crew_user_id == uid),
                Flight.date == off.date(),
            )
            .order_by(Flight.departure_time, Flight.id)
            .all()
        )
        target = ground_run_target(
            off, on, seg.get("departure_icao"), day_flights, gps_spans, claimed
        )
        if target is None:
            # Further than a usual taxi but that day at that airfield (up to
            # NEARBY_TAXI_WINDOW): offered to choose, never linked on its own.
            seg["ground_candidates"] = [
                {
                    **_gps_candidate_dict(f),
                    "when": when,
                    "gap_min": round(gap.total_seconds() / 60),
                }
                for gap, f, when in nearby_flights(
                    off,
                    on,
                    seg.get("departure_icao"),
                    day_flights,
                    gps_spans,
                    NEARBY_TAXI_WINDOW,
                )
            ]
            continue
        flight, role, when = target
        if role == "entry":
            claimed.add(flight.id)
            gps_spans[flight.id] = (off, on)
        seg.update(_pilot_seg_match_dict([flight]))
        seg["matched_ground_role"] = role
        seg["matched_ground_when"] = when


@pilots_bp.route("/pilot/gps-import/undo", methods=["POST"])
@login_required
@require_pilot_access
def pilot_gps_import_undo() -> ResponseReturnValue:
    from aircraft.routes import _undo_gps_review_link

    key = "pilot_gps_import"
    state = _gps_state_load(key)
    if not state:
        abort(404)
    return _undo_gps_review_link(state, url_for("pilots.pilot_gps_import_review"), key)


@pilots_bp.route("/pilot/gps-import/split", methods=["POST"])
@login_required
@require_pilot_access
def pilot_gps_import_split() -> ResponseReturnValue:
    from aircraft.routes import _split_gps_review

    uid = _current_user_id()
    key = "pilot_gps_import"
    state = _gps_state_load(key)
    if not state:
        abort(404)
    return _split_gps_review(
        state,
        lambda candidate: _analyse_pilot_gps_review(uid, candidate),
        url_for("pilots.pilot_gps_import_review"),
        key,
    )


@pilots_bp.route("/pilot/gps-import/review", methods=["GET"])
@login_required
@require_pilot_access
def pilot_gps_import_review() -> ResponseReturnValue:
    uid = _current_user_id()
    state = _gps_state_load("pilot_gps_import")
    if not state:
        flash(_("Session expired — please upload your GPS files again."), "warning")
        return redirect(url_for("pilots.pilot_gps_import_upload"))

    from aircraft.routes import (
        _confirmed_outcomes,
        _gps_tmp_dir,
        _load_segment_geojson,
        _segment_for_session,
        _set_segment_landings,
    )

    if state.get("analysed"):
        # Already analysed: the segments as kept, their tracks read back.
        full_segs = [
            {**seg, "track_geojson": _load_segment_geojson(seg)}
            for seg in state["segments"]
        ]
    else:
        analysed = _analyse_pilot_gps_review(uid, state)
        if not isinstance(analysed, list):
            return analysed
        full_segs = analysed

    from services.gps_link import adds_to_track  # pyright: ignore[reportMissingImports]

    for seg in full_segs:
        matched_flight = (
            db.session.get(Flight, seg["matched_flight_id"])
            if seg["matched_flight_id"]
            else None
        )
        seg["matched_adds_to_track"] = bool(
            matched_flight
            and adds_to_track(
                matched_flight,
                _datetime.fromisoformat(seg["block_off_utc"]),
                _datetime.fromisoformat(seg["block_on_utc"]),
            )
        )
        _set_segment_landings(seg, matched_flight)

    if state.get("analysed"):
        for kept, seg in zip(state["segments"], full_segs, strict=True):
            kept.update({k: v for k, v in seg.items() if k != "track_geojson"})
    else:
        tmp_dir = _gps_tmp_dir()
        state["segments"] = [_segment_for_session(s, tmp_dir) for s in full_segs]
        state["analysed"] = True
    _gps_state_save(state, "pilot_gps_import")

    tenant_id = _pilot_tenant_id(uid)
    # The aircraft this pilot may log on, not every aircraft of the hangar.
    tenant_aircraft = (
        sorted(accessible_aircraft(tenant_id), key=lambda ac: ac.registration)
        if tenant_id
        else []
    )

    from models import (
        AppSetting,  # pyright: ignore[reportMissingImports]
    )

    tile_setting = db.session.get(AppSetting, "openaip_api_key")
    openaip_key = tile_setting.value if tile_setting and tile_setting.value else None

    return render_template(
        "gps/import_review.html",
        ctx="logbook",
        default_role="pic",
        upload_url=url_for("pilots.pilot_gps_import_upload"),
        confirm_all_url=url_for("pilots.pilot_gps_import_confirm_all"),
        confirm_one_url=url_for("pilots.pilot_gps_import_confirm_one"),
        split_url=url_for("pilots.pilot_gps_import_split"),
        undo_url=url_for("pilots.pilot_gps_import_undo"),
        segments=full_segs,
        skipped_empty=state.get("skipped_empty", 0),
        undo_segments=state.get("undo", {}),
        split_revision=len(state.get("cuts", [])),
        confirmed_segments=state.get("confirmed_segments", {}),
        confirmed_outcomes=_confirmed_outcomes(
            state.get("confirmed_segments", {}), full_segs
        ),
        tenant_aircraft=tenant_aircraft,
        openaip_key=openaip_key,
    )


@pilots_bp.route("/pilot/gps-import/confirm-all", methods=["POST"])
@login_required
@require_pilot_access
def pilot_gps_import_confirm_all() -> ResponseReturnValue:
    """Confirm every segment still on the pilot review page that has a
    matching flight — the best candidate where several were offered — as
    is, like the aircraft import's "Accept all best matches". Ground-only
    segments without a match are skipped; segments without any match
    (they'd become new flights) are left for a decision one by one."""
    from aircraft.routes import _gps_cleanup, _require_current_gps_review

    uid = _current_user_id()
    state = _gps_state_load("pilot_gps_import")
    if not state or not state.get("segments"):
        flash(_("Session expired — please upload your GPS files again."), "warning")
        return redirect(url_for("pilots.pilot_gps_import_upload"))
    _require_current_gps_review(state, request.form.get("split_revision", "0"))
    state.pop("undo", None)
    pilot_role = request.form.get("pilot_role", "pic")
    if pilot_role not in ("pic", "dual", "none"):
        pilot_role = "pic"

    segments_data: list[dict[str, Any]] = state["segments"]
    confirmed = state.setdefault("confirmed_segments", {})
    accepted = 0
    for seg_idx, seg in enumerate(segments_data):
        if str(seg_idx) in confirmed:
            continue
        if not seg.get("matched_flight_id"):
            if seg.get("is_ground_only"):
                confirmed[str(seg_idx)] = "skip"
            continue
        # Nothing picked: an offered choice falls back to the best match.
        best = {"matched_flight_id": str(seg["matched_flight_id"])}
        entry, matched_flight_id = _pilot_confirm_segment(
            state, seg_idx, best, uid, pilot_role
        )
        confirmed[str(seg_idx)] = entry.id if entry else 0
        seg["matched_flight_id"] = matched_flight_id
        accepted += 1
    _gps_state_save(state, "pilot_gps_import")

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
        session.pop("pilot_gps_import", None)
        return redirect(url_for("pilots.logbook"))
    return redirect(url_for("pilots.pilot_gps_import_review"))


def _int_or_none(raw: Any) -> int | None:
    try:
        return int(raw) if raw not in (None, "") else None
    except (TypeError, ValueError):
        return None


def _segment_aircraft(seg: dict[str, Any], form: Any, uid: int) -> Aircraft | None:
    """The aircraft managed here that a segment with no (remaining) match
    becomes a new flight of, when the review card chose one; None for
    another aircraft, or when the segment links to its matched flight."""
    matched_id = seg.get("matched_flight_id")
    if matched_id and db.session.get(Flight, matched_id) is not None:
        return None
    if form.get("resolution", "other_aircraft") != "managed_aircraft":
        return None
    aircraft_id = _int_or_none(form.get("aircraft_id"))
    tenant_id = _pilot_tenant_id(uid)
    if not (aircraft_id and tenant_id):
        return None
    found: Aircraft | None = Aircraft.query.filter_by(
        id=aircraft_id, tenant_id=tenant_id
    ).first()
    return found


def _pilot_confirm_segment(
    state: dict[str, Any],
    seg_idx: int,
    form: Any,
    uid: int,
    pilot_role: str,
    confirmation: str | None = None,
) -> tuple[Flight | None, int | None]:
    """Import one segment of the pilot GPS review — onto its matched (or
    picked) flight, or as a new one on the aircraft chosen (one managed
    here, or another aircraft) — from *form*'s choices (the one-by-one
    form, or "accept all" with none). Returns (the flight, the matched
    flight's id or None). Caller records the confirmation."""
    from services.gps_confirm import (  # pyright: ignore[reportMissingImports]
        apply_review_choice,
        import_segment,
    )

    seg = state["segments"][seg_idx]
    apply_review_choice(seg, form)
    aircraft = _segment_aircraft(seg, form, uid)
    entry, linked = import_segment(
        seg,
        state.get("files", []),
        uid=uid,
        pilot_role=pilot_role,
        dep_icao=(form.get("dep_icao") or seg.get("departure_icao") or "")
        .strip()
        .upper()[:4]
        or "????",
        arr_icao=(form.get("arr_icao") or seg.get("arrival_icao") or "")
        .strip()
        .upper()[:4]
        or "????",
        aircraft=aircraft,
        other_type=(form.get("other_make_model") or "").strip(),
        other_registration=(form.get("other_reg") or "").strip().upper(),
        nature=(form.get("nature") or "").strip()[:100] or None,
        remarks=(form.get("remarks") or "").strip() or None,
        confirmation=confirmation,
    )
    db.session.commit()
    return entry, (entry.id if linked and entry is not None else None)


@pilots_bp.route("/pilot/gps-import/confirm-one", methods=["POST"])
@login_required
@require_pilot_access
def pilot_gps_import_confirm_one() -> ResponseReturnValue:
    from aircraft.routes import (
        _gps_cleanup,
        _gps_review_choice,
        _remember_review_link,
        _require_current_gps_review,
    )

    uid = _current_user_id()
    state = _gps_state_load("pilot_gps_import")
    if not state:
        flash(_("Session expired — please upload your GPS files again."), "warning")
        return redirect(url_for("pilots.pilot_gps_import_upload"))

    _require_current_gps_review(state, request.form.get("split_revision", "0"))
    segments_data: list[dict[str, Any]] = state.get("segments", [])
    if not segments_data:
        flash(_("No segments to import."), "warning")
        return redirect(url_for("pilots.pilot_gps_import_upload"))

    try:
        seg_idx = int(request.form.get("seg_idx", ""))
    except (ValueError, TypeError):
        flash(_("Invalid segment index."), "danger")
        return redirect(url_for("pilots.pilot_gps_import_review"))

    if seg_idx < 0 or seg_idx >= len(segments_data):
        flash(_("Invalid segment index."), "danger")
        return redirect(url_for("pilots.pilot_gps_import_review"))

    confirmed = state.get("confirmed_segments", {})
    if str(seg_idx) in confirmed:
        flash(_("This segment has already been confirmed."), "info")
        return redirect(url_for("pilots.pilot_gps_import_review"))

    pilot_role = request.form.get("pilot_role", "pic")
    if pilot_role not in ("pic", "dual", "none"):
        pilot_role = "pic"

    # ── Skip ─────────────────────────────────────────────────────────────────
    if request.form.get("skip") == "1":
        confirmed[str(seg_idx)] = "skip"
        state["confirmed_segments"] = confirmed
        _gps_state_save(state, "pilot_gps_import")
        if len(confirmed) == len(segments_data):
            _gps_cleanup(state)
            session.pop("pilot_gps_import", None)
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
            if imported > 0 and pilot_role in ("pic", "dual"):
                return redirect(url_for("pilots.logbook"))
            return redirect(url_for("pilots.logbook"))
        flash(_("Segment skipped."), "info")
        return redirect(url_for("pilots.pilot_gps_import_review"))

    seg = segments_data[seg_idx]
    original_choice = _gps_review_choice(seg)
    confirmation = uuid.uuid4().hex
    entry, matched_flight_id = _pilot_confirm_segment(
        state, seg_idx, request.form, uid, pilot_role, confirmation
    )
    _remember_review_link(state, seg_idx, entry, confirmation, original_choice)

    confirmed[str(seg_idx)] = entry.id if entry else 0
    # The flight actually chosen (a picked candidate, or none: a new one),
    # for the review page to say what the segment became.
    seg["matched_flight_id"] = matched_flight_id
    state["confirmed_segments"] = confirmed
    _gps_state_save(state, "pilot_gps_import")

    all_handled = len(confirmed) == len(segments_data)
    if all_handled:
        _gps_cleanup(state)
        session.pop("pilot_gps_import", None)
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
        return redirect(url_for("pilots.logbook"))

    flash(_("Flight confirmed."), "success")
    return redirect(url_for("pilots.pilot_gps_import_review"))
