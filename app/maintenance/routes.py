import hashlib
import io
import json
import os
import uuid
import zipfile
from datetime import date as _date
from typing import Any

import openpyxl  # pyright: ignore[reportMissingImports]
from flask import (  # pyright: ignore[reportMissingImports]
    Blueprint,
    Response,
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
from flask_babel import ngettext  # pyright: ignore[reportMissingImports]
from models import (
    Aircraft,
    AmpBasis,
    AmpCategory,
    AmpCertifyingPartyKind,
    AmpDeclaration,
    AmpDeclarationType,
    AmpRevision,
    Component,
    ComponentType,
    DocCategory,
    Document,
    HoursBasis,
    MaintenanceImportBatch,
    MaintenanceRecord,
    MaintenanceTrigger,
    Role,
    Snag,
    Tenant,
    TriggerType,
    db,
    next_due_date,
)  # pyright: ignore[reportMissingImports]
from openpyxl.utils.exceptions import (  # pyright: ignore[reportMissingImports]
    InvalidFileException,
)
from pwa import pending  # pyright: ignore[reportMissingImports]
from services.authorization import (
    AuthorizationService,  # pyright: ignore[reportMissingImports]
)
from services.hangar_time import hangar_today
from services.spreadsheet_limits import (  # pyright: ignore[reportMissingImports]
    check_xlsx_archive,
)
from services.upload_layout import (  # pyright: ignore[reportMissingImports]
    AMP_IMPORT_TMP_DIRNAME,
)
from sqlalchemy.orm import selectinload  # pyright: ignore[reportMissingImports]
from utils import (
    accessible_aircraft,
    activity,
    attachment_disposition,
    compute_aircraft_statuses,
    current_membership,
    login_required,
    require_maint_access,
    require_role,
    user_can_access_aircraft,
)  # pyright: ignore[reportMissingImports]
from weasyprint import HTML  # pyright: ignore[reportMissingImports]
from werkzeug.utils import secure_filename  # pyright: ignore[reportMissingImports]

from maintenance.amp_import import (  # pyright: ignore[reportMissingImports]
    format_interval,
    hours_basis_for_component,
    parse_amp_rows,
)
from maintenance.form_parsing import (  # pyright: ignore[reportMissingImports]
    parse_service_fields,
    parse_trigger_fields,
)

maintenance_bp = Blueprint("maintenance", __name__)

_MAINT_ROLES = (Role.ADMIN, Role.OWNER, Role.MAINTENANCE)


def _tenant_id() -> int:
    tu = current_membership()
    if not tu:
        abort(403)
    return int(tu.tenant_id)


def _get_aircraft_or_404(aircraft_id: int) -> Aircraft:
    ac = db.session.get(Aircraft, aircraft_id)
    if (
        not ac
        or ac.tenant_id != _tenant_id()
        or not user_can_access_aircraft(aircraft_id)
    ):
        abort(404)
    return ac


def _get_trigger_or_404(aircraft: Aircraft, trigger_id: int) -> MaintenanceTrigger:
    t = db.session.get(MaintenanceTrigger, trigger_id)
    if not t or t.aircraft_id != aircraft.id:
        abort(404)
    return t


# ── Fleet maintenance overview ────────────────────────────────────────────────


def _refuse_fetch(url: str, *args: Any, **kwargs: Any) -> dict[str, Any]:
    """WeasyPrint's URL fetcher for the AMP PDF: nothing is fetched. The
    templates need no file or link, and the default one follows http(s)://
    and file:// links, so markup slipped into user content could read a
    server file or reach an internal address."""
    raise ValueError(f"PDF export fetches no resource ({url[:40]})")


@maintenance_bp.route("/maintenance")
@login_required
@require_maint_access
def fleet_overview() -> ResponseReturnValue:
    from services.component_limits import fleet_limit_infos

    aircraft = accessible_aircraft(_tenant_id(), preload_status=True).all()
    aircraft_ids = [ac.id for ac in aircraft]
    ac_by_id = {ac.id: ac for ac in aircraft}
    hobbs_by_id = Aircraft.engine_hours_by_id(aircraft_ids)
    landings_by_id = Aircraft.landings_by_id(aircraft_ids)
    flight_hours_by_id = Aircraft.flight_hours_by_id(aircraft_ids)

    triggers = (
        (
            # Each row shows its last service: load every trigger's records in
            # one query, not one per trigger.
            MaintenanceTrigger.query.options(selectinload(MaintenanceTrigger.records))  # type: ignore[arg-type]
            .filter(MaintenanceTrigger.aircraft_id.in_(aircraft_ids))
            .all()
        )
        if aircraft_ids
        else []
    )

    from datetime import date as _date_cls
    from datetime import datetime as _datetime

    # Projected due date for hours-based triggers (see
    # maintenance/due_date_projection.py) — computed per aircraft, since the
    # utilization rate is aircraft-specific.
    projected_by_trigger_id: dict[int, Any] = {}
    triggers_by_aircraft: dict[int, list[MaintenanceTrigger]] = {}
    for t in triggers:
        triggers_by_aircraft.setdefault(t.aircraft_id, []).append(t)
    for ac_id, ac_triggers in triggers_by_aircraft.items():
        projected_by_trigger_id.update(
            _projected_due_dates(
                ac_id,
                ac_triggers,
                hobbs_by_id.get(ac_id),
                flight_hours_by_id.get(ac_id),
            )
        )

    # Annotate each trigger with its status and (for hours-based triggers)
    # a projected due date, always an estimate — never a substitute for the
    # real hours-based due figure.
    trigger_rows = [
        (
            t,
            t.status(
                current_engine_hours=hobbs_by_id.get(t.aircraft_id),
                current_landings=landings_by_id.get(t.aircraft_id),
                current_flight_hours=flight_hours_by_id.get(t.aircraft_id),
            ),
            ac_by_id[t.aircraft_id],
            projected_by_trigger_id.get(t.id),
        )
        for t in triggers
    ]

    # Sort: overdue → due_soon → ok; within status: calendar triggers by due_date
    # asc, then hours-based triggers with a projected date (also asc), then
    # any remaining undated items last.
    _status_order = {"overdue": 0, "due_soon": 1, "ok": 2}
    _far_future = _date_cls(9999, 12, 31)

    def _trigger_sort_key(row: Any) -> Any:
        t, status, _ac, projected_date = row
        if t.trigger_type == TriggerType.CALENDAR and t.due_date:
            due = t.due_date
        elif projected_date:
            due = projected_date
        else:
            due = _far_future
        return (_status_order[status], due)

    trigger_rows.sort(key=_trigger_sort_key)

    # Open grounding snags — oldest reported first (most overdue on top)
    grounding_snags = (
        (
            Snag.query.filter(
                Snag.aircraft_id.in_(aircraft_ids),
                Snag.is_grounding.is_(True),
                Snag.resolved_at.is_(None),
            )
            .order_by(Snag.reported_at.asc())
            .all()
        )
        if aircraft_ids
        else []
    )
    grounding_snag_rows = [(s, ac_by_id[s.aircraft_id]) for s in grounding_snags]

    # Open non-grounding snags — oldest reported first
    open_snags = (
        (
            Snag.query.filter(
                Snag.aircraft_id.in_(aircraft_ids),
                Snag.is_grounding.is_(False),
                Snag.resolved_at.is_(None),
            )
            .order_by(Snag.reported_at.asc())
            .all()
        )
        if aircraft_ids
        else []
    )
    open_snag_rows = [(s, ac_by_id[s.aircraft_id]) for s in open_snags]

    component_infos = fleet_limit_infos(aircraft)
    aircraft_status = compute_aircraft_statuses(
        aircraft,
        triggers,
        hobbs_by_id,
        landings_by_id,
        flight_hours_by_id,
        component_infos=component_infos,
    )

    # Chronological view: single list sorted by due/reported date asc.
    # Hours-based triggers have no reliable date → sorted after all dated items.
    # Tuple structure: (kind, sort_dt, obj, ac, status, projected_date)
    # kind_order: grounding=0, snag=1, maintenance=2 (tiebreak within same date)
    _far_dt = _datetime(_far_future.year, _far_future.month, _far_future.day)
    chron_items = []
    for s, ac in grounding_snag_rows:
        dt = _datetime.combine(
            s.reported_at.date() if hasattr(s.reported_at, "date") else s.reported_at,
            _datetime.min.time(),
        )
        chron_items.append(("grounding", dt, s, ac, None, None))
    for s, ac in open_snag_rows:
        dt = _datetime.combine(
            s.reported_at.date() if hasattr(s.reported_at, "date") else s.reported_at,
            _datetime.min.time(),
        )
        chron_items.append(("snag", dt, s, ac, None, None))
    for t, status, ac, projected_date in trigger_rows:
        if status in ("overdue", "due_soon") or t.needs_review:
            if t.due_date:
                dt = _datetime(t.due_date.year, t.due_date.month, t.due_date.day)
            elif projected_date:
                dt = _datetime(
                    projected_date.year, projected_date.month, projected_date.day
                )
            else:
                dt = _far_dt  # no calendar due date, no projection: push to end
            chron_items.append(("maintenance", dt, t, ac, status, projected_date))

    _kind_order = {"grounding": 0, "snag": 1, "maintenance": 2}
    chron_items.sort(key=lambda x: (x[1], _kind_order[x[0]]))

    view = request.args.get("view", "by-type")

    # Component TBO / calendar life limits that need attention
    component_limit_rows = []
    for ac in aircraft:
        for info in component_infos[ac.id]:
            if info["status"] in ("overdue", "due_soon"):
                component_limit_rows.append((info, ac))
    component_limit_rows.sort(key=lambda row: 0 if row[0]["status"] == "overdue" else 1)

    any_needs_review = any(
        t.needs_review for t, _status, _ac, _projected_date in trigger_rows
    )

    return render_template(
        "maintenance/fleet.html",
        aircraft=aircraft,
        aircraft_status=aircraft_status,
        component_limit_rows=component_limit_rows,
        trigger_rows=trigger_rows,
        grounding_snag_rows=grounding_snag_rows,
        open_snag_rows=open_snag_rows,
        chron_items=chron_items,
        hobbs_by_id=hobbs_by_id,
        landings_by_id=landings_by_id,
        flight_hours_by_id=flight_hours_by_id,
        any_needs_review=any_needs_review,
        view=view,
    )


# ── Trigger list ──────────────────────────────────────────────────────────────


def _projected_due_dates(
    aircraft_id: int,
    triggers: list[MaintenanceTrigger],
    current_hobbs: "float | None",
    current_flight_hours: "float | None",
) -> dict[int, "Any | None"]:
    """{trigger.id: projected calendar date} for every hours-based trigger,
    or None where there's not enough recent utilization history to trust a
    projection (see maintenance/due_date_projection.py). Computes the
    utilization rate at most once per hours_basis actually in use, rather
    than once per trigger."""
    from maintenance.due_date_projection import (  # pyright: ignore[reportMissingImports]
        project_due_date,
        weekly_utilization_rate,
    )

    rate_by_basis: dict[str, float | None] = {}
    result: dict[int, Any | None] = {}
    for t in triggers:
        if t.due_engine_hours is None:
            continue
        if t.hours_basis not in rate_by_basis:
            rate_by_basis[t.hours_basis] = weekly_utilization_rate(
                aircraft_id, t.hours_basis
            )
        current = (
            current_flight_hours
            if t.hours_basis == HoursBasis.FLIGHT
            else current_hobbs
        )
        result[t.id] = project_due_date(
            current, float(t.due_engine_hours), rate_by_basis[t.hours_basis]
        )
    return result


def _group_trigger_rows_by_component(
    trigger_rows: list[tuple[MaintenanceTrigger, str]],
) -> list[tuple[Component | None, list[tuple[MaintenanceTrigger, str]]]]:
    """Group (trigger, status) rows by trigger.component — unscoped
    ("Airframe / general") rows first, then installed components in the
    same (type, position) order used for the components list on
    aircraft/detail.html. A component only gets a section if it actually
    has at least one trigger."""
    general: list[tuple[MaintenanceTrigger, str]] = []
    by_component: dict[int, tuple[Component, list[tuple[MaintenanceTrigger, str]]]] = {}
    for t, status in trigger_rows:
        if t.component is None:
            general.append((t, status))
        else:
            entry = by_component.setdefault(
                t.component.id,
                (t.component, []),  # type: ignore[arg-type]
            )
            entry[1].append((t, status))

    groups: list[tuple[Component | None, list[tuple[MaintenanceTrigger, str]]]] = []
    if general:
        groups.append((None, general))
    for comp, rows in sorted(
        by_component.values(), key=lambda cr: (cr[0].type, cr[0].position or "")
    ):
        groups.append((comp, rows))
    return groups


@maintenance_bp.route("/aircraft/<aircraft_ref:aircraft_id>/maintenance")
@login_required
def list_triggers(aircraft_id: int) -> ResponseReturnValue:
    ac = _get_aircraft_or_404(aircraft_id)
    current_hobbs = ac.total_engine_hours
    current_landings = ac.total_landings
    current_flight_hours = ac.total_flight_hours
    all_triggers = (
        MaintenanceTrigger.query.options(selectinload(MaintenanceTrigger.records))  # type: ignore[arg-type]
        .filter_by(aircraft_id=ac.id)
        .order_by(MaintenanceTrigger.name)
        .all()
    )
    tid = _tenant_id()
    uid = session["user_id"]
    maint_view = AuthorizationService.maintenance_view_level(uid, aircraft_id, tid)
    if maint_view == "none":
        # Neither maintenance read permission on this aircraft (an explicit
        # grant without them): no maintenance data at all.
        abort(403)

    def _status(t: MaintenanceTrigger) -> str:
        return t.status(
            current_engine_hours=current_hobbs,
            current_landings=current_landings,
            current_flight_hours=current_flight_hours,
        )

    # Limited view: show only overdue and due-soon items
    if maint_view == "limited":
        triggers = [t for t in all_triggers if _status(t) in ("overdue", "due_soon")]
    else:
        triggers = all_triggers
    trigger_rows = [(t, _status(t)) for t in triggers]
    component_groups = _group_trigger_rows_by_component(trigger_rows)
    projected_dates = _projected_due_dates(
        ac.id, triggers, current_hobbs, current_flight_hours
    )
    priority = {"overdue": 0, "due_soon": 1, "ok": 2}
    next_action = min(
        (
            (trigger, status)
            for trigger, status in trigger_rows
            if trigger.due_date is not None
            or trigger.due_engine_hours is not None
            or trigger.due_landings is not None
        ),
        key=lambda row: (
            priority[row[1]],
            min(
                row[0].due_date or _date.max,
                projected_dates.get(row[0].id) or _date.max,
            ),
            row[0].id,
        ),
        default=None,
    )
    return render_template(
        "maintenance/list.html",
        aircraft=ac,
        trigger_rows=trigger_rows,
        next_action=next_action[0] if next_action else None,
        component_groups=component_groups,
        current_hobbs=current_hobbs,
        current_landings=current_landings,
        current_flight_hours=current_flight_hours,
        projected_dates=projected_dates,
        maint_view=maint_view,
        shared_file=pending.current("maintenance", ac.id),
    )


@maintenance_bp.route("/aircraft/<aircraft_ref:aircraft_id>/maintenance/hangar-sheet")
@login_required
def hangar_sheet(aircraft_id: int) -> ResponseReturnValue:
    """One printable page to carry to the aircraft: its open snags and the
    maintenance that is overdue or due soon (#666)."""
    ac = _get_aircraft_or_404(aircraft_id)
    maint_view = AuthorizationService.maintenance_view_level(
        session["user_id"], aircraft_id, _tenant_id()
    )
    if maint_view == "none":
        abort(403)
    current_hobbs = ac.total_engine_hours
    current_landings = ac.total_landings
    current_flight_hours = ac.total_flight_hours
    triggers = (
        MaintenanceTrigger.query.options(selectinload(MaintenanceTrigger.records))  # type: ignore[arg-type]
        .filter_by(aircraft_id=ac.id)
        .order_by(MaintenanceTrigger.name)
        .all()
    )
    order = {"overdue": 0, "due_soon": 1}
    due = sorted(
        (
            (t, status)
            for t in triggers
            if (
                status := t.status(
                    current_engine_hours=current_hobbs,
                    current_landings=current_landings,
                    current_flight_hours=current_flight_hours,
                )
            )
            in order
        ),
        key=lambda row: order[row[1]],
    )
    snags = (
        Snag.query.filter(Snag.aircraft_id == ac.id, Snag.resolved_at.is_(None))
        .order_by(Snag.is_grounding.desc(), Snag.reported_at)
        .all()
    )
    return render_template(
        "maintenance/hangar_sheet.html",
        aircraft=ac,
        due=due,
        snags=snags,
        current_hobbs=current_hobbs,
        current_flight_hours=current_flight_hours,
        current_landings=current_landings,
        projected_dates=_projected_due_dates(
            ac.id, [t for t, _s in due], current_hobbs, current_flight_hours
        ),
        today=hangar_today(),
    )


# ── Add trigger ───────────────────────────────────────────────────────────────


@maintenance_bp.route(
    "/aircraft/<aircraft_ref:aircraft_id>/maintenance/new", methods=["GET", "POST"]
)
@login_required
@require_role(*_MAINT_ROLES)
def new_trigger(aircraft_id: int) -> ResponseReturnValue:
    ac = _get_aircraft_or_404(aircraft_id)
    if request.method == "POST":
        return _save_trigger(ac, None)
    return render_template(
        "maintenance/trigger_form.html",
        aircraft=ac,
        trigger=None,
        trigger_types=TriggerType,
        hours_basis=HoursBasis,
    )


# ── Edit trigger ──────────────────────────────────────────────────────────────


@maintenance_bp.route(
    "/aircraft/<aircraft_ref:aircraft_id>/maintenance/<int:trigger_id>/edit",
    methods=["GET", "POST"],
)
@login_required
@require_role(*_MAINT_ROLES)
def edit_trigger(aircraft_id: int, trigger_id: int) -> ResponseReturnValue:
    ac = _get_aircraft_or_404(aircraft_id)
    t = _get_trigger_or_404(ac, trigger_id)
    if request.method == "POST":
        return _save_trigger(ac, t)
    return render_template(
        "maintenance/trigger_form.html",
        aircraft=ac,
        trigger=t,
        trigger_types=TriggerType,
        hours_basis=HoursBasis,
    )


def _save_trigger(ac: Aircraft, t: MaintenanceTrigger | None) -> ResponseReturnValue:
    values, errors = parse_trigger_fields(request.form)

    component_id = values.get("component_id")
    if component_id is not None:
        comp = db.session.get(Component, component_id)
        if comp is None or comp.aircraft_id != ac.id:
            errors.append(_("Component selection is invalid."))
            component_id = None

    if errors:
        for msg in errors:
            flash(msg, "danger")
        return render_template(
            "maintenance/trigger_form.html",
            aircraft=ac,
            trigger=t,
            trigger_types=TriggerType,
            hours_basis=HoursBasis,
        )

    if t is None:
        t = MaintenanceTrigger(aircraft_id=ac.id)
        db.session.add(t)

    t.name = values["name"]
    t.trigger_type = values["trigger_type"]
    t.component_id = component_id
    t.due_date = values["due_date"]
    t.interval_days = values["interval_days"]
    t.warn_days = values["warn_days"]
    t.due_engine_hours = values["due_engine_hours"]
    t.interval_hours = values["interval_hours"]
    t.warn_hours = values["warn_hours"]
    t.hours_basis = values["hours_basis"]
    t.due_landings = values["due_landings"]
    t.interval_landings = values["interval_landings"]
    t.warn_landings = values["warn_landings"]
    t.notes = values["notes"]
    if (
        t.due_date is not None
        or t.due_engine_hours is not None
        or t.due_landings is not None
    ):
        # Scheduled now: an imported item no longer waits for review.
        t.needs_review = False
    db.session.commit()

    flash(_("Maintenance item '%(name)s' saved.", name=t.name), "success")
    return redirect(url_for("maintenance.list_triggers", aircraft_id=ac.id))


# ── Delete trigger ────────────────────────────────────────────────────────────


@maintenance_bp.route(
    "/aircraft/<aircraft_ref:aircraft_id>/maintenance/<int:trigger_id>/delete",
    methods=["POST"],
)
@login_required
@require_role(*_MAINT_ROLES)
def delete_trigger(aircraft_id: int, trigger_id: int) -> ResponseReturnValue:
    ac = _get_aircraft_or_404(aircraft_id)
    t = _get_trigger_or_404(ac, trigger_id)
    name = t.name
    db.session.delete(t)
    db.session.commit()
    flash(_("'%(name)s' deleted.", name=name), "success")
    return redirect(url_for("maintenance.list_triggers", aircraft_id=ac.id))


# ── Mark as serviced ──────────────────────────────────────────────────────────


@maintenance_bp.route(
    "/aircraft/<aircraft_ref:aircraft_id>/maintenance/<int:trigger_id>/service",
    methods=["GET", "POST"],
)
@login_required
@require_role(*_MAINT_ROLES)
def service_trigger(aircraft_id: int, trigger_id: int) -> ResponseReturnValue:
    ac = _get_aircraft_or_404(aircraft_id)
    t = _get_trigger_or_404(ac, trigger_id)

    # Phase 40: which readings are required depends on which due-field
    # groups are actually populated on this trigger, not on trigger_type — a
    # combined-interval trigger can have more than one group populated.
    requires_hobbs = t.due_engine_hours is not None or bool(
        t.needs_review and t.interval_hours
    )
    requires_landings = t.due_landings is not None

    if request.method == "POST":
        values, errors = parse_service_fields(
            request.form, requires_hobbs, requires_landings
        )
        performed_at = values["performed_at"]
        hobbs_at_service = values["hobbs_at_service"]
        landings_at_service = values["landings_at_service"]

        if errors:
            for msg in errors:
                flash(msg, "danger")
            return render_template(
                "maintenance/service_form.html",
                aircraft=ac,
                trigger=t,
                current_hobbs=ac.total_engine_hours,
                current_landings=ac.total_landings,
                current_flight_hours=ac.total_flight_hours,
                today=hangar_today().isoformat(),
                shared_file=pending.current("maintenance", ac.id),
            )

        record = MaintenanceRecord(
            trigger_id=t.id,
            performed_at=performed_at,
            hobbs_at_service=hobbs_at_service,
            landings_at_service=landings_at_service,
            notes=values["notes"],
        )
        db.session.add(record)

        # Advance every populated due-field group independently — a
        # combined-interval trigger (both calendar and hours set) advances
        # both together from the same service record.
        # An imported item still waiting for its last service (needs_review,
        # no due value yet) is scheduled from this one.
        unscheduled = t.needs_review
        if (t.due_date is not None or unscheduled) and t.interval_days and performed_at:
            t.due_date = next_due_date(performed_at, t.interval_days)
        if (
            (t.due_engine_hours is not None or unscheduled)
            and t.interval_hours
            and hobbs_at_service is not None
        ):
            t.due_engine_hours = hobbs_at_service + float(t.interval_hours)
        if (
            t.due_landings is not None
            and t.interval_landings
            and landings_at_service is not None
        ):
            t.due_landings = landings_at_service + t.interval_landings
        if unscheduled and (t.due_date is not None or t.due_engine_hours is not None):
            t.needs_review = False
        if not unscheduled and not (
            t.interval_days or t.interval_hours or t.interval_landings
        ):
            # A one-off item (an AD done once, say): serviced means done. It
            # used to keep its past due value and stay overdue.
            t.due_date = t.due_engine_hours = t.due_landings = None

        shared = pending.submitted("maintenance", ac.id)
        if shared is not None:
            _attach_shared_file(shared, ac, t, performed_at)
        db.session.commit()
        if shared is not None:
            pending.discard()
            flash(
                _(
                    "The shared file was saved with the aircraft's maintenance documents."
                ),
                "success",
            )
        activity(
            "maintenance.serviced",
            trigger_id=t.id,
            aircraft_id=aircraft_id,
            trigger_name=t.name,
            record_id=record.id,
        )
        flash(_("'%(name)s' marked as serviced.", name=t.name), "success")
        return redirect(url_for("maintenance.list_triggers", aircraft_id=ac.id))

    return render_template(
        "maintenance/service_form.html",
        aircraft=ac,
        trigger=t,
        current_hobbs=ac.total_engine_hours,
        current_landings=ac.total_landings,
        current_flight_hours=ac.total_flight_hours,
        today=hangar_today().isoformat(),
        shared_file=pending.current("maintenance", ac.id),
    )


def _attach_shared_file(
    share: pending.PendingShare,
    ac: Aircraft,
    trigger: MaintenanceTrigger,
    performed_at: _date,
) -> None:
    """Save the file shared to this service form (pwa.pending) as an aircraft
    maintenance document named after the item and the service date."""
    from documents.routes import (  # pyright: ignore[reportMissingImports]
        _save_upload_canonical,
    )

    tenant = db.session.get(Tenant, ac.tenant_id)
    if tenant is None:  # pragma: no cover — the aircraft FK guarantees it exists
        abort(404)
    title = str(
        _(
            "%(item)s, serviced %(date)s",
            item=trigger.name,
            date=performed_at.isoformat(),
        )
    )[:128]
    with share.upload() as upload:
        relpath, mime, size = _save_upload_canonical(
            upload, tenant, ac, DocCategory.MAINTENANCE, title
        )
    db.session.add(
        Document(
            aircraft_id=ac.id,
            filename=relpath,
            original_filename=share.files[0].original,
            mime_type=mime,
            size_bytes=size,
            title=title,
            category=DocCategory.MAINTENANCE,
        )
    )


# ── AMP declaration profile ─────────────────────────────────────────────────


@maintenance_bp.route(
    "/aircraft/<aircraft_ref:aircraft_id>/amp/edit", methods=["GET", "POST"]
)
@login_required
@require_role(*_MAINT_ROLES)
def edit_amp_declaration(aircraft_id: int) -> ResponseReturnValue:
    ac = _get_aircraft_or_404(aircraft_id)
    decl: AmpDeclaration | None = ac.amp_declaration  # type: ignore[assignment]
    if request.method == "POST":
        return _save_amp_declaration(ac, decl)
    return render_template(
        "maintenance/amp_declaration_form.html",
        aircraft=ac,
        decl=decl,
        revisions=ac.amp_revisions,
        amp_basis=AmpBasis,
        declaration_types=AmpDeclarationType,
        certifying_party_kinds=AmpCertifyingPartyKind,
    )


def _save_amp_declaration(
    ac: Aircraft, decl: AmpDeclaration | None
) -> ResponseReturnValue:
    def _text(key: str) -> str | None:
        v = (request.form.get(key) or "").strip()
        return v or None

    basis = request.form.get("basis", "").strip() or AmpBasis.DAH_ICA
    declaration_type = (
        request.form.get("declaration_type", "").strip() or AmpDeclarationType.OWNER
    )
    certifying_party_kind = (
        request.form.get("certifying_party_kind", "").strip()
        or AmpCertifyingPartyKind.OWNER_LESSEE_OPERATOR
    )

    errors = []
    if basis not in AmpBasis.ALL:
        errors.append(_("Invalid programme basis selected."))
    if declaration_type not in AmpDeclarationType.ALL:
        errors.append(_("Invalid declaration type selected."))
    if certifying_party_kind not in AmpCertifyingPartyKind.ALL:
        errors.append(_("Invalid certifying party selected."))

    if errors:
        for msg in errors:
            flash(msg, "danger")
        return render_template(
            "maintenance/amp_declaration_form.html",
            aircraft=ac,
            decl=decl,
            revisions=ac.amp_revisions,
            amp_basis=AmpBasis,
            declaration_types=AmpDeclarationType,
            certifying_party_kinds=AmpCertifyingPartyKind,
        )

    if decl is None:
        decl = AmpDeclaration(aircraft_id=ac.id)
        db.session.add(decl)

    decl.owner_name = _text("owner_name")
    decl.owner_address = _text("owner_address")
    decl.basis = basis
    decl.mip_details = _text("mip_details")
    decl.dah_ica_airframe_ref = _text("dah_ica_airframe_ref")
    decl.dah_ica_engine_ref = _text("dah_ica_engine_ref")
    decl.dah_ica_propeller_ref = _text("dah_ica_propeller_ref")
    decl.pilot_owner_maintenance = request.form.get("pilot_owner_maintenance") == "on"
    decl.pilot_owner_name = _text("pilot_owner_name")
    decl.pilot_owner_licence_number = _text("pilot_owner_licence_number")
    decl.declaration_type = declaration_type
    decl.camo_cao_approval_reference = _text("camo_cao_approval_reference")
    decl.certifying_party_kind = certifying_party_kind
    decl.certifying_party_name = _text("certifying_party_name")
    decl.certifying_party_address = _text("certifying_party_address")
    decl.certifying_party_phone = _text("certifying_party_phone")
    decl.certifying_party_email = _text("certifying_party_email")
    decl.appendix_d_notes = _text("appendix_d_notes")

    db.session.commit()
    flash(_("AMP declaration saved."), "success")
    return redirect(url_for("maintenance.list_triggers", aircraft_id=ac.id))


# ── AMP revision history (block 10) ─────────────────────────────────────────


@maintenance_bp.route(
    "/aircraft/<aircraft_ref:aircraft_id>/amp/revisions/add", methods=["POST"]
)
@login_required
@require_role(*_MAINT_ROLES)
def add_amp_revision(aircraft_id: int) -> ResponseReturnValue:
    ac = _get_aircraft_or_404(aircraft_id)

    revision_number = (request.form.get("revision_number") or "").strip()
    revision_content = (request.form.get("revision_content") or "").strip() or None
    revision_date_raw = (request.form.get("revision_date") or "").strip()

    errors = []
    if not revision_number:
        errors.append(_("Revision number is required."))
    revision_date = None
    if revision_date_raw:
        try:
            revision_date = _date.fromisoformat(revision_date_raw)
        except ValueError:
            errors.append(_("Revision date must be a valid date (YYYY-MM-DD)."))

    if errors:
        for msg in errors:
            flash(msg, "danger")
        return redirect(url_for("maintenance.edit_amp_declaration", aircraft_id=ac.id))

    rev = AmpRevision(
        aircraft_id=ac.id,
        revision_number=revision_number,
        revision_content=revision_content,
        revision_date=revision_date,
    )
    db.session.add(rev)
    db.session.flush()

    # Snapshot what the AMP looks like right now as this revision's
    # fingerprint — a later export whose data no longer matches this is a
    # draft, not this revision. Only possible once a declaration profile
    # exists; a revision added before that has no exportable content yet
    # to fingerprint (content_hash stays unset, matching "nothing to
    # compare against" rather than a false non-match).
    context = _amp_export_context(ac)
    if context is not None:
        rev.content_hash = _amp_content_signature(context)
        # Generate the canonical PDF now rather than waiting for a first
        # download — closes the gap where a revision superseded before
        # anyone ever downloaded it has no saved file, and makes the
        # eventual download instant instead of rendering on demand.
        # Best-effort: a render failure shouldn't block recording the
        # revision itself — export_amp_pdf's own cache-fill fallback
        # covers it if this doesn't happen for whatever reason.
        try:
            _render_and_cache_amp_pdf(context, rev)
        except Exception:
            current_app.logger.exception(
                "Failed to pre-generate PDF for AMP revision %s", rev.id
            )

    db.session.commit()
    flash(_("Revision added."), "success")
    return redirect(url_for("maintenance.edit_amp_declaration", aircraft_id=ac.id))


@maintenance_bp.route(
    "/aircraft/<aircraft_ref:aircraft_id>/amp/revisions/<int:revision_id>/delete",
    methods=["POST"],
)
@login_required
@require_role(*_MAINT_ROLES)
def delete_amp_revision(aircraft_id: int, revision_id: int) -> ResponseReturnValue:
    ac = _get_aircraft_or_404(aircraft_id)
    rev = db.session.get(AmpRevision, revision_id)
    if not rev or rev.aircraft_id != ac.id:
        abort(404)
    number = rev.revision_number
    if rev.pdf_path:
        folder = current_app.config.get("UPLOAD_FOLDER", "/data/uploads")
        try:
            os.remove(os.path.join(folder, rev.pdf_path))
        except OSError:
            current_app.logger.debug(
                "AMP revision PDF already absent, skipping: %s", rev.pdf_path
            )
    db.session.delete(rev)
    db.session.commit()
    flash(_("Revision '%(number)s' deleted.", number=number), "success")
    return redirect(url_for("maintenance.edit_amp_declaration", aircraft_id=ac.id))


# ── AMP spreadsheet import ──────────────────────────────────────────────────

_AMP_IMPORT_SESSION_KEY = "amp_import"
_ALLOWED_AMP_IMPORT_EXTS = {".xlsx"}
_MAX_AMP_IMPORT_BYTES = 10 * 1024 * 1024  # 10 MB
_MAX_AMP_EXPANDED_BYTES = 25 * 1024 * 1024  # once unzipped, all entries together


def _amp_import_tmp_dir() -> str:
    folder = current_app.config.get("UPLOAD_FOLDER", "/data/uploads")
    d = os.path.join(folder, AMP_IMPORT_TMP_DIRNAME)
    os.makedirs(d, exist_ok=True)
    return d


def _open_amp_workbook(data: bytes) -> openpyxl.Workbook:
    """The uploaded programme, read-only: openpyxl's full mode builds one
    object for every cell of each merged range, so a few bytes declaring
    A1:XFD1048576 merged would exhaust memory. Read-only mode streams the
    rows and ignores merges (the parser never needs them)."""
    return openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)


def _cleanup_amp_import_tmp(uid: int) -> None:
    meta = session.get(_AMP_IMPORT_SESSION_KEY)
    if meta and meta.get("uid") == uid:
        tmp = meta.get("tmp_path")
        if tmp and os.path.isfile(tmp):
            try:
                os.remove(tmp)
            except OSError as exc:
                current_app.logger.debug("cleanup tmp AMP import file: %s", exc)
    session.pop(_AMP_IMPORT_SESSION_KEY, None)


def _amp_preview_rows(
    ac: Aircraft, rows: list[Any], components: list[Component]
) -> list[dict[str, Any]]:
    components_by_id = {c.id: c for c in components}

    preview = []
    for r in rows:
        suggested = (
            components_by_id.get(r.suggested_component_id)
            if (r.suggested_component_id is not None)
            else None
        )
        preview.append(
            {
                "parsed": r,
                "suggested_component": suggested,
            }
        )
    return preview


@maintenance_bp.route(
    "/aircraft/<aircraft_ref:aircraft_id>/maintenance/import", methods=["GET", "POST"]
)
@login_required
@require_role(*_MAINT_ROLES)
def import_amp_upload(aircraft_id: int) -> ResponseReturnValue:
    ac = _get_aircraft_or_404(aircraft_id)
    uid = session["user_id"]

    if request.method == "GET":
        return render_template("maintenance/amp_import_upload.html", aircraft=ac)

    uploaded = request.files.get("amp_file")
    if not uploaded or not uploaded.filename:
        flash(_("Please select a file to upload."), "danger")
        return render_template("maintenance/amp_import_upload.html", aircraft=ac), 422

    ext = os.path.splitext(uploaded.filename)[1].lower()
    if ext not in _ALLOWED_AMP_IMPORT_EXTS:
        flash(_("Unsupported format. Please upload a .xlsx file."), "danger")
        return render_template("maintenance/amp_import_upload.html", aircraft=ac), 422

    data = uploaded.read()
    if len(data) > _MAX_AMP_IMPORT_BYTES:
        flash(_("File too large (maximum 10 MB)."), "danger")
        return render_template("maintenance/amp_import_upload.html", aircraft=ac), 422

    try:
        # openpyxl loads every cell in full mode: bound what it may expand
        # to before it starts (S08). The confirm step re-reads this same,
        # already-checked file from its temporary copy.
        check_xlsx_archive(data, max_expanded=_MAX_AMP_EXPANDED_BYTES)
        wb = _open_amp_workbook(data)
        components = list(ac.components)
        rows = parse_amp_rows(wb, components)
    except ValueError as exc:
        flash(str(exc), "danger")
        return render_template("maintenance/amp_import_upload.html", aircraft=ac), 422
    except (zipfile.BadZipFile, InvalidFileException, KeyError):
        # A corrupt or renamed file: openpyxl's own errors used to end in a
        # server error.
        flash(_("This file is not a readable .xlsx workbook."), "danger")
        return render_template("maintenance/amp_import_upload.html", aircraft=ac), 422

    if not rows:
        flash(_("No task rows found in the uploaded file."), "danger")
        return render_template("maintenance/amp_import_upload.html", aircraft=ac), 422

    _cleanup_amp_import_tmp(uid)
    safe_base = secure_filename(uploaded.filename) or "upload"
    tmp_name = f"amp_import_{uid}_{uuid.uuid4().hex}_{safe_base}"
    tmp_path = os.path.join(_amp_import_tmp_dir(), tmp_name)
    with open(tmp_path, "wb") as fh:
        fh.write(data)

    session[_AMP_IMPORT_SESSION_KEY] = {
        "uid": uid,
        "aircraft_id": ac.id,
        "tmp_path": tmp_path,
        "original_filename": uploaded.filename,
    }

    preview_rows = _amp_preview_rows(ac, rows, components)
    needs_review_count = sum(1 for r in rows if r.needs_review)

    return render_template(
        "maintenance/amp_import_review.html",
        aircraft=ac,
        preview_rows=preview_rows,
        components=components,
        row_count=len(rows),
        needs_review_count=needs_review_count,
        filename=uploaded.filename,
    )


@maintenance_bp.route(
    "/aircraft/<aircraft_ref:aircraft_id>/maintenance/import/commit", methods=["POST"]
)
@login_required
@require_role(*_MAINT_ROLES)
def import_amp_commit(aircraft_id: int) -> ResponseReturnValue:
    ac = _get_aircraft_or_404(aircraft_id)
    uid = session["user_id"]
    meta = session.get(_AMP_IMPORT_SESSION_KEY)

    if not meta or meta.get("uid") != uid or meta.get("aircraft_id") != ac.id:
        flash(_("Import session expired. Please upload the file again."), "warning")
        return redirect(url_for("maintenance.import_amp_upload", aircraft_id=ac.id))

    tmp_path: str = meta["tmp_path"]
    original_filename: str = meta["original_filename"]
    if not os.path.isfile(tmp_path):
        flash(_("Temporary file not found. Please upload the file again."), "warning")
        session.pop(_AMP_IMPORT_SESSION_KEY, None)
        return redirect(url_for("maintenance.import_amp_upload", aircraft_id=ac.id))

    with open(tmp_path, "rb") as fh:
        data = fh.read()
    wb = _open_amp_workbook(data)
    components = list(ac.components)
    components_by_id = {c.id: c for c in components}
    rows = parse_amp_rows(wb, components)

    batch = MaintenanceImportBatch(
        aircraft_id=ac.id,
        source_filename=original_filename,
        row_count=len(rows),
        # Every imported item waits for its last service to be scheduled.
        needs_review_count=len(rows),
    )
    db.session.add(batch)
    db.session.flush()

    for i, r in enumerate(rows):
        override_raw = (request.form.get(f"component_id_{i}") or "").strip()
        component = None
        if override_raw:
            try:
                component = components_by_id.get(int(override_raw))
            except ValueError:
                component = None
        elif r.suggested_component_id is not None:
            component = components_by_id.get(r.suggested_component_id)

        basis = hours_basis_for_component(component)

        db.session.add(
            MaintenanceTrigger(
                aircraft_id=ac.id,
                component_id=component.id if component else None,
                name=r.name,
                trigger_type=(
                    TriggerType.CALENDAR
                    if r.interval_days is not None
                    else TriggerType.HOURS
                ),
                # No due value yet: the sheet says how often, not when the
                # task was last done. The item reads "Needs review" until
                # its last service is entered (service form, or edit).
                interval_days=r.interval_days,
                interval_hours=r.interval_hours,
                hours_basis=basis,
                category=r.category,
                reference=r.reference,
                action=r.action,
                part_number=r.part_number,
                serial_number=r.serial_number,
                notes=r.notes,
                needs_review=True,
                import_batch_id=batch.id,
            )
        )

    db.session.commit()
    _cleanup_amp_import_tmp(uid)
    activity(
        "maintenance.amp_import",
        aircraft_id=ac.id,
        batch_id=batch.id,
        row_count=batch.row_count,
    )

    review_phrase = ngettext(
        "one flagged for review",
        "%(n)s flagged for review",
        batch.needs_review_count,
        n=batch.needs_review_count,
    )
    flash(
        ngettext(
            "Imported %(count)d maintenance item — %(review_phrase)s.",
            "Imported %(count)d maintenance items — %(review_phrase)s.",
            batch.row_count,
            count=batch.row_count,
            review_phrase=review_phrase,
        ),
        "success",
    )
    return redirect(url_for("maintenance.list_triggers", aircraft_id=ac.id))


@maintenance_bp.route("/aircraft/<aircraft_ref:aircraft_id>/maintenance/import/history")
@login_required
@require_role(*_MAINT_ROLES)
def import_amp_history(aircraft_id: int) -> ResponseReturnValue:
    ac = _get_aircraft_or_404(aircraft_id)
    batches = (
        MaintenanceImportBatch.query.filter_by(aircraft_id=ac.id)
        .order_by(MaintenanceImportBatch.imported_at.desc())
        .all()
    )
    return render_template(
        "maintenance/amp_import_history.html", aircraft=ac, batches=batches
    )


@maintenance_bp.route(
    "/aircraft/<aircraft_ref:aircraft_id>/maintenance/import/<int:batch_id>/rollback",
    methods=["POST"],
)
@login_required
@require_role(*_MAINT_ROLES)
def import_amp_rollback(aircraft_id: int, batch_id: int) -> ResponseReturnValue:
    ac = _get_aircraft_or_404(aircraft_id)
    batch = db.session.get(MaintenanceImportBatch, batch_id)
    if not batch or batch.aircraft_id != ac.id:
        abort(404)

    row_count = batch.row_count
    MaintenanceTrigger.query.filter_by(import_batch_id=batch.id).delete()
    db.session.delete(batch)
    db.session.commit()

    flash(
        ngettext(
            "Import rolled back: %(count)d item removed.",
            "Import rolled back: %(count)d items removed.",
            row_count,
            count=row_count,
        ),
        "success",
    )
    return redirect(url_for("maintenance.import_amp_history", aircraft_id=ac.id))


# ── AMP document export ─────────────────────────────────────────────────────


def _amp_export_context(ac: Aircraft) -> dict[str, Any] | None:
    """Build the template context for the AMP export (HTML preview and PDF
    download render the same template from the same data — see
    docs/maintenance_import.md's round-trip design note). Returns None if
    the aircraft has no AMP declaration profile yet."""
    decl: AmpDeclaration | None = ac.amp_declaration  # type: ignore[assignment]
    if decl is None:
        return None

    components = list(ac.components)

    def _installed(comp_type: str) -> Component | None:
        return next(
            (c for c in components if c.type == comp_type and c.removed_at is None),
            None,
        )

    triggers = (
        MaintenanceTrigger.query.filter_by(aircraft_id=ac.id)
        .order_by(MaintenanceTrigger.name)
        .all()
    )

    category_has_items = {
        cat: any(t.category == cat for t in triggers) for cat in AmpCategory.ALL
    }
    has_alternative_tasks = any(t.is_alternative_to_ica for t in triggers)
    appendix_b_groups = [
        (cat, [t for t in triggers if t.category == cat])
        for cat in AmpCategory.ALL
        if category_has_items[cat]
    ]
    appendix_c_rows = [t for t in triggers if t.is_alternative_to_ica]
    interval_text = {
        t.id: format_interval(t.interval_hours, t.interval_days) for t in triggers
    }
    # A needs_review trigger has no interval yet and may not have a category
    # either — appendix_b_groups above would silently drop it if uncategorised.
    # Listed here regardless of category so nothing pending goes unmentioned in
    # the exported document, with its notes (the actual open question, if the
    # import captured one) alongside it.
    # Pending shop input: no interval yet. An imported item that only waits
    # for its last service has an interval and is listed normally.
    pending_review_rows = [
        t for t in triggers if t.needs_review and not interval_text[t.id]
    ]

    return {
        "aircraft": ac,
        "decl": decl,
        "triggers": triggers,
        "airframe_component": _installed(ComponentType.AIRFRAME),
        "engine_component": _installed(ComponentType.ENGINE),
        "propeller_component": _installed(ComponentType.PROPELLER),
        "category_has_items": category_has_items,
        "has_alternative_tasks": has_alternative_tasks,
        "appendix_b_groups": appendix_b_groups,
        "appendix_c_rows": appendix_c_rows,
        "interval_text": interval_text,
        "pending_review_rows": pending_review_rows,
        "revisions": ac.amp_revisions,
        "amp_basis": AmpBasis,
        "declaration_types": AmpDeclarationType,
        "certifying_party_kinds": AmpCertifyingPartyKind,
    }


def _amp_content_signature(context: dict[str, Any]) -> str:
    """SHA-256 fingerprint of the exportable AMP content — used to detect
    whether anything has changed since the last declared AmpRevision.

    Deliberately a hash of the underlying *data*, not of the rendered
    HTML/PDF: hashing the render would make every export "drift" after any
    future template/CSS tweak or a locale switch, even with byte-identical
    underlying data — a false positive on every single aircraft at once.
    """
    ac = context["aircraft"]
    decl = context["decl"]

    def _component(c: Component | None) -> dict[str, Any] | None:
        return (
            None
            if c is None
            else {"make": c.make, "model": c.model, "serial_number": c.serial_number}
        )

    payload = {
        "aircraft": {
            "registration": ac.registration,
            "make": ac.make,
            "model": ac.model,
        },
        "airframe": _component(context["airframe_component"]),
        "engine": _component(context["engine_component"]),
        "propeller": _component(context["propeller_component"]),
        "declaration": {
            col.name: str(getattr(decl, col.name))
            for col in AmpDeclaration.__table__.columns
            if col.name not in ("aircraft_id", "updated_at")
        },
        "triggers": [
            {
                "name": t.name,
                "category": t.category,
                "is_alternative_to_ica": t.is_alternative_to_ica,
                "alternative_task_notes": t.alternative_task_notes,
                "reference": t.reference,
                "interval_hours": str(t.interval_hours),
                "interval_days": t.interval_days,
                "needs_review": t.needs_review,
                "notes": t.notes,
            }
            for t in sorted(context["triggers"], key=lambda t: t.id)
        ],
        "revisions": [
            {
                "revision_number": r.revision_number,
                "revision_content": r.revision_content,
                "revision_date": str(r.revision_date),
            }
            for r in context["revisions"]
        ],
    }
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, default=str).encode("utf-8")
    ).hexdigest()


def _amp_draft_status(
    context: dict[str, Any],
) -> tuple[bool, AmpRevision | None]:
    """Return (is_draft, latest_revision). is_draft is True when there's no
    declared revision yet, or the AMP's current data no longer matches the
    fingerprint recorded when the latest one was declared."""
    revisions = context["revisions"]
    latest_revision = revisions[-1] if revisions else None
    if latest_revision is None:
        return True, None
    current_hash = _amp_content_signature(context)
    return current_hash != latest_revision.content_hash, latest_revision


def _amp_pdf_filename(
    ac: Aircraft, is_draft: bool, latest_revision: AmpRevision | None
) -> str:
    date_str = (
        latest_revision.revision_date.isoformat()
        if not is_draft and latest_revision and latest_revision.revision_date
        else hangar_today().isoformat()
    )
    revision_str = (
        "draft"
        if is_draft or latest_revision is None
        else latest_revision.revision_number
    )
    return secure_filename(f"{date_str}-AMP-{ac.registration}-{revision_str}.pdf")


def _amp_pdf_storage_path(revision_id: int) -> tuple[str, str]:
    """Return (folder, relative_filename) for a revision's cached canonical PDF."""
    folder = current_app.config.get("UPLOAD_FOLDER", "/data/uploads")
    return folder, f"amp_revision_{revision_id}.pdf"


def _render_and_cache_amp_pdf(context: dict[str, Any], revision: AmpRevision) -> bytes:
    """Render the (non-draft) PDF for *revision* and save it as its
    canonical file, setting pdf_path. Caller commits. Does not check
    is_draft — only call this when the caller has already established the
    current data matches this revision."""
    html = render_template("maintenance/amp_export_pdf.html", is_draft=False, **context)
    pdf_bytes: bytes = HTML(string=html, url_fetcher=_refuse_fetch).write_pdf()
    folder, stored_name = _amp_pdf_storage_path(revision.id)
    os.makedirs(folder, exist_ok=True)
    with open(os.path.join(folder, stored_name), "wb") as f:
        f.write(pdf_bytes)
    revision.pdf_path = stored_name
    return pdf_bytes


@maintenance_bp.route("/aircraft/<aircraft_ref:aircraft_id>/maintenance/amp/export")
@login_required
@require_role(*_MAINT_ROLES)
def export_amp(aircraft_id: int) -> ResponseReturnValue:
    ac = _get_aircraft_or_404(aircraft_id)
    context = _amp_export_context(ac)
    if context is None:
        flash(
            _("Fill in the AMP declaration profile before exporting the AMP document."),
            "warning",
        )
        return redirect(url_for("maintenance.edit_amp_declaration", aircraft_id=ac.id))

    is_draft, _latest_revision = _amp_draft_status(context)
    return render_template("maintenance/amp_export.html", is_draft=is_draft, **context)


@maintenance_bp.route("/aircraft/<aircraft_ref:aircraft_id>/maintenance/amp/export/pdf")
@login_required
@require_role(*_MAINT_ROLES)
def export_amp_pdf(aircraft_id: int) -> ResponseReturnValue:
    ac = _get_aircraft_or_404(aircraft_id)
    context = _amp_export_context(ac)
    if context is None:
        flash(
            _("Fill in the AMP declaration profile before exporting the AMP document."),
            "warning",
        )
        return redirect(url_for("maintenance.edit_amp_declaration", aircraft_id=ac.id))

    is_draft, latest_revision = _amp_draft_status(context)
    filename = _amp_pdf_filename(ac, is_draft, latest_revision)

    # Not a draft and already cached: serve the exact bytes generated the
    # first time this revision was downloaded, rather than a fresh render.
    if not is_draft and latest_revision and latest_revision.pdf_path:
        folder = current_app.config.get("UPLOAD_FOLDER", "/data/uploads")
        cached_path = os.path.join(folder, latest_revision.pdf_path)
        if os.path.exists(cached_path):
            with open(cached_path, "rb") as f:
                pdf_bytes = f.read()
            return Response(
                pdf_bytes,
                mimetype="application/pdf",
                headers={"Content-Disposition": attachment_disposition(filename)},
            )

    if not is_draft and latest_revision:
        # Not a draft and not cached yet — normally already generated when
        # the revision was added; this is the fallback for a revision
        # created outside that flow (a script, a failed eager render).
        pdf_bytes = _render_and_cache_amp_pdf(context, latest_revision)
        db.session.commit()
    else:
        html = render_template(
            "maintenance/amp_export_pdf.html", is_draft=is_draft, **context
        )
        pdf_bytes = HTML(string=html, url_fetcher=_refuse_fetch).write_pdf()

    return Response(
        pdf_bytes,
        mimetype="application/pdf",
        headers={"Content-Disposition": attachment_disposition(filename)},
    )


@maintenance_bp.route(
    "/aircraft/<aircraft_ref:aircraft_id>/amp/revisions/<int:revision_id>/pdf"
)
@login_required
@require_role(*_MAINT_ROLES)
def download_amp_revision_pdf(
    aircraft_id: int, revision_id: int
) -> ResponseReturnValue:
    """Re-download a specific past revision's canonical PDF, byte-for-byte
    as first generated — even after later edits have moved the live AMP
    data on. Only available for a revision that was actually downloaded at
    least once while it was still the current, undrafted state; there is
    no field-level history to reconstruct one that wasn't."""
    ac = _get_aircraft_or_404(aircraft_id)
    rev = db.session.get(AmpRevision, revision_id)
    if not rev or rev.aircraft_id != ac.id:
        abort(404)
    if not rev.pdf_path:
        flash(
            _(
                "No saved PDF for revision '%(number)s' — it was never "
                "downloaded while current.",
                number=rev.revision_number,
            ),
            "warning",
        )
        return redirect(url_for("maintenance.edit_amp_declaration", aircraft_id=ac.id))

    folder = current_app.config.get("UPLOAD_FOLDER", "/data/uploads")
    path = os.path.join(folder, rev.pdf_path)
    if not os.path.exists(path):
        flash(
            _(
                "The saved PDF for revision '%(number)s' is missing on disk.",
                number=rev.revision_number,
            ),
            "danger",
        )
        return redirect(url_for("maintenance.edit_amp_declaration", aircraft_id=ac.id))

    with open(path, "rb") as f:
        pdf_bytes = f.read()
    date_str = rev.revision_date.isoformat() if rev.revision_date else "undated"
    filename = secure_filename(
        f"{date_str}-AMP-{ac.registration}-{rev.revision_number}.pdf"
    )
    return Response(
        pdf_bytes,
        mimetype="application/pdf",
        headers={"Content-Disposition": attachment_disposition(filename)},
    )
