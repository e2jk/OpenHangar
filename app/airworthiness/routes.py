import os
from datetime import date

from flask import (  # pyright: ignore[reportMissingImports]
    Blueprint,
    abort,
    current_app,
    flash,
    redirect,
    render_template,
    request,
    url_for,
)
from flask.typing import ResponseReturnValue  # pyright: ignore[reportMissingImports]
from flask_babel import gettext as _  # pyright: ignore[reportMissingImports]
from models import (  # pyright: ignore[reportMissingImports]
    AdSbItem,
    AdSbStatus,
    Aircraft,
    AirworthinessDocStatus,
    AirworthinessDocType,
    AirworthinessDocument,
    AirworthinessDocumentStatus,
    AvionicsUnit,
    Component,
    EASASourceNode,
    EquipmentStatus,
    EquipmentWishlistItem,
    InstalledSTC,
    Role,
    db,
)
from services.hangar_time import hangar_today
from utils import (  # pyright: ignore[reportMissingImports]
    current_membership,
    db_id,
    login_required,
    require_role,
    user_can_access_aircraft,
)

airworthiness_bp = Blueprint("airworthiness", __name__)

_OWNER_ROLES = (Role.ADMIN, Role.OWNER)
_CREW_ROLES = (Role.ADMIN, Role.OWNER, Role.PILOT, Role.MAINTENANCE)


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


def _get_node_or_404(aircraft: Aircraft, node_id: int) -> EASASourceNode:
    node = db.session.get(EASASourceNode, node_id)
    if not node or node.component.aircraft_id != aircraft.id:
        abort(404)
    return node


def _get_doc_or_404(aircraft: Aircraft, doc_id: int) -> AirworthinessDocument:
    doc = db.session.get(AirworthinessDocument, doc_id)
    if not doc:
        abort(404)
    # Document belongs to this aircraft if its component belongs to it
    component = doc.component or (
        doc.source_node.component if doc.source_node else None
    )
    if not component or component.aircraft_id != aircraft.id:
        abort(404)
    return doc


def _get_stc_or_404(aircraft: Aircraft, stc_id: int) -> InstalledSTC:
    stc = db.session.get(InstalledSTC, stc_id)
    if not stc or stc.aircraft_id != aircraft.id:
        abort(404)
    return stc


def _get_ad_sb_item_or_404(aircraft: Aircraft, item_id: int) -> AdSbItem:
    item = db.session.get(AdSbItem, item_id)
    if not item or item.aircraft_id != aircraft.id:
        abort(404)
    return item


def _get_avionics_unit_or_404(aircraft: Aircraft, unit_id: int) -> AvionicsUnit:
    unit = db.session.get(AvionicsUnit, unit_id)
    if not unit or unit.aircraft_id != aircraft.id:
        abort(404)
    return unit


def _get_wishlist_item_or_404(
    aircraft: Aircraft, item_id: int
) -> EquipmentWishlistItem:
    item = db.session.get(EquipmentWishlistItem, item_id)
    if not item or item.aircraft_id != aircraft.id:
        abort(404)
    return item


def _status_for(aircraft_id: int, doc_id: int) -> AirworthinessDocumentStatus | None:
    return AirworthinessDocumentStatus.query.filter_by(  # type: ignore[no-any-return]
        aircraft_id=aircraft_id, document_id=doc_id
    ).first()


# ── Dashboard ─────────────────────────────────────────────────────────────────


@airworthiness_bp.route("/aircraft/<aircraft_ref:aircraft_id>/airworthiness/")
@login_required
@require_role(*_CREW_ROLES)
def dashboard(aircraft_id: int) -> ResponseReturnValue:
    ac = _get_aircraft_or_404(aircraft_id)

    # Gather all documents for this aircraft through its components
    component_ids = [c.id for c in ac.components]  # type: ignore[attr-defined]

    # Documents via EASA source nodes
    synced_docs = (
        AirworthinessDocument.query.join(EASASourceNode)
        .filter(EASASourceNode.component_id.in_(component_ids))
        .all()
        if component_ids
        else []
    )
    # Manual documents attached directly to components
    manual_docs = (
        AirworthinessDocument.query.filter(
            AirworthinessDocument.component_id.in_(component_ids),
            AirworthinessDocument.source_node_id.is_(None),
        ).all()
        if component_ids
        else []
    )
    all_docs = synced_docs + manual_docs

    # Build status map  {doc_id: AirworthinessDocumentStatus}
    existing_statuses = {
        s.document_id: s
        for s in AirworthinessDocumentStatus.query.filter_by(
            aircraft_id=aircraft_id
        ).all()
    }

    # Attach status to each doc (or None if not yet created)
    doc_rows = []
    for doc in all_docs:
        st = existing_statuses.get(doc.id)
        component = doc.component or (
            doc.source_node.component if doc.source_node else None
        )
        doc_rows.append({"doc": doc, "status": st, "component": component})

    # Sort: pending first, then by doc_type, then reference
    _STATUS_ORDER = {
        AirworthinessDocStatus.PENDING_REVIEW: 0,
        AirworthinessDocStatus.QUESTION: 1,
        AirworthinessDocStatus.DEFERRED: 2,
        AirworthinessDocStatus.COMPLIED: 3,
        AirworthinessDocStatus.NOT_APPLICABLE: 4,
        None: 0,
    }
    doc_rows.sort(
        key=lambda r: (
            _STATUS_ORDER.get(r["status"].status if r["status"] else None, 0),
            r["doc"].doc_type,
            r["doc"].reference,
        )
    )

    # Summary counts
    counts: dict[str, int] = {s: 0 for s in AirworthinessDocStatus.ALL}
    counts["total"] = len(all_docs)
    for row in doc_rows:
        st_val = (
            row["status"].status
            if row["status"]
            else AirworthinessDocStatus.PENDING_REVIEW
        )
        counts[st_val] = counts.get(st_val, 0) + 1

    # Source nodes grouped by component
    nodes_by_component: dict[int, list[EASASourceNode]] = {}
    for comp in ac.components:  # type: ignore[attr-defined]
        if comp.easa_source_nodes:
            nodes_by_component[comp.id] = comp.easa_source_nodes

    is_production = os.environ.get("OPENHANGAR_ENV", "production") == "production"
    return render_template(
        "airworthiness/dashboard.html",
        aircraft=ac,
        doc_rows=doc_rows,
        counts=counts,
        nodes_by_component=nodes_by_component,
        doc_types=AirworthinessDocType,
        statuses=AirworthinessDocStatus,
        installed_stcs=ac.installed_stcs,
        is_production=is_production,
    )


# ── EASA sync (manual trigger) ────────────────────────────────────────────────


@airworthiness_bp.route(
    "/aircraft/<aircraft_ref:aircraft_id>/airworthiness/sync", methods=["POST"]
)
@login_required
@require_role(*_OWNER_ROLES)
def trigger_sync(aircraft_id: int) -> ResponseReturnValue:
    if os.environ.get("OPENHANGAR_ENV", "production") != "production":
        abort(403)
    ac = _get_aircraft_or_404(aircraft_id)
    from airworthiness_sync import (
        start_aircraft_sync,  # pyright: ignore[reportMissingImports]
    )

    start_aircraft_sync(current_app._get_current_object(), ac.id)  # type: ignore[attr-defined]
    flash(
        _(
            "EASA sync started. New documents appear on this page as they are "
            "found, within a few minutes."
        ),
        "info",
    )
    return redirect(url_for("airworthiness.dashboard", aircraft_id=aircraft_id))


# ── EASA source nodes ─────────────────────────────────────────────────────────


@airworthiness_bp.route(
    "/aircraft/<aircraft_ref:aircraft_id>/airworthiness/nodes/new",
    methods=["GET", "POST"],
)
@login_required
@require_role(*_OWNER_ROLES)
def add_node(aircraft_id: int) -> ResponseReturnValue:
    ac = _get_aircraft_or_404(aircraft_id)
    components = [c for c in ac.components if not c.removed_at]  # type: ignore[attr-defined]

    if request.method == "POST":
        component_id = request.form.get("component_id", type=db_id)
        comp = db.session.get(Component, component_id)
        if not comp or comp.aircraft_id != aircraft_id:
            abort(400)

        node = EASASourceNode(
            component_id=component_id,
            tc_holder_node_id=request.form["tc_holder_node_id"].strip(),
            tc_holder_name=request.form["tc_holder_name"].strip(),
            type_node_id=request.form["type_node_id"].strip(),
            type_name=request.form["type_name"].strip(),
            model_node_id=request.form["model_node_id"].strip(),
            model_name=request.form["model_name"].strip(),
        )
        db.session.add(node)
        db.session.commit()
        flash(_("EASA source node added."), "success")
        return redirect(url_for("airworthiness.dashboard", aircraft_id=aircraft_id))

    preselect_component_id = request.args.get("component_id", type=db_id)
    return render_template(
        "airworthiness/node_form.html",
        aircraft=ac,
        components=components,
        preselect_component_id=preselect_component_id,
    )


@airworthiness_bp.route(
    "/aircraft/<aircraft_ref:aircraft_id>/airworthiness/nodes/<int:node_id>/delete",
    methods=["POST"],
)
@login_required
@require_role(*_OWNER_ROLES)
def delete_node(aircraft_id: int, node_id: int) -> ResponseReturnValue:
    ac = _get_aircraft_or_404(aircraft_id)
    node = _get_node_or_404(ac, node_id)
    db.session.delete(node)
    db.session.commit()
    flash(_("EASA source node removed."), "success")
    return redirect(url_for("airworthiness.dashboard", aircraft_id=aircraft_id))


# ── Documents ─────────────────────────────────────────────────────────────────


def _form_date(raw: str) -> date | None:
    """An optional ISO date from a form; a malformed one is a bad request
    (a date input never sends one), not a server error."""
    if not raw:
        return None
    try:
        return date.fromisoformat(raw)
    except ValueError:
        return abort(400)


def _doc_url(raw: str) -> str | None:
    """A document link everyone with the aircraft sees: web links only. A
    bare address gets https://; any other scheme (javascript:, data:, file:)
    is refused."""
    value = raw.strip()
    if not value:
        return None
    scheme = value.split(":", 1)[0].lower() if ":" in value else ""
    if scheme in ("http", "https"):
        return value
    if scheme and "." not in scheme:
        return abort(400)
    return f"https://{value}"


@airworthiness_bp.route(
    "/aircraft/<aircraft_ref:aircraft_id>/airworthiness/documents/new",
    methods=["GET", "POST"],
)
@login_required
@require_role(*_OWNER_ROLES)
def add_document(aircraft_id: int) -> ResponseReturnValue:
    ac = _get_aircraft_or_404(aircraft_id)
    components = [c for c in ac.components if not c.removed_at]  # type: ignore[attr-defined]

    if request.method == "POST":
        component_id = request.form.get("component_id", type=db_id)
        comp = db.session.get(Component, component_id)
        if not comp or comp.aircraft_id != aircraft_id:
            abort(400)

        expiry_raw = request.form.get("expiry_date", "").strip()
        expiry = _form_date(expiry_raw)

        doc = AirworthinessDocument(
            doc_type=request.form["doc_type"].strip(),
            reference=request.form["reference"].strip(),
            title=request.form.get("title", "").strip() or None,
            component_id=component_id,
            doc_url=_doc_url(request.form.get("doc_url", "")),
            expiry_date=expiry,
        )
        db.session.add(doc)
        db.session.flush()

        status = AirworthinessDocumentStatus(
            aircraft_id=aircraft_id,
            document_id=doc.id,
            status=AirworthinessDocStatus.PENDING_REVIEW,
        )
        db.session.add(status)
        db.session.commit()
        flash(_("Document added."), "success")
        return redirect(url_for("airworthiness.dashboard", aircraft_id=aircraft_id))

    return render_template(
        "airworthiness/document_form.html",
        aircraft=ac,
        components=components,
        doc_types=AirworthinessDocType,
    )


@airworthiness_bp.route(
    "/aircraft/<aircraft_ref:aircraft_id>/airworthiness/documents/<int:doc_id>/delete",
    methods=["POST"],
)
@login_required
@require_role(*_OWNER_ROLES)
def delete_document(aircraft_id: int, doc_id: int) -> ResponseReturnValue:
    ac = _get_aircraft_or_404(aircraft_id)
    doc = _get_doc_or_404(ac, doc_id)
    if not doc.is_manual:
        flash(_("Only manually added documents can be deleted."), "danger")
        return redirect(url_for("airworthiness.dashboard", aircraft_id=aircraft_id))
    db.session.delete(doc)
    db.session.commit()
    flash(_("Document deleted."), "success")
    return redirect(url_for("airworthiness.dashboard", aircraft_id=aircraft_id))


# ── Status updates ────────────────────────────────────────────────────────────


@airworthiness_bp.route(
    "/aircraft/<aircraft_ref:aircraft_id>/airworthiness/documents/<int:doc_id>/status",
    methods=["GET", "POST"],
)
@login_required
@require_role(*_CREW_ROLES)
def update_status(aircraft_id: int, doc_id: int) -> ResponseReturnValue:
    ac = _get_aircraft_or_404(aircraft_id)
    doc = _get_doc_or_404(ac, doc_id)
    st = _status_for(aircraft_id, doc_id)

    if request.method == "POST":
        new_status = request.form.get("status", "").strip()
        if new_status not in AirworthinessDocStatus.ALL:
            abort(400)

        compliance_raw = request.form.get("compliance_date", "").strip()
        review_raw = request.form.get("next_review_date", "").strip()

        if st is None:
            st = AirworthinessDocumentStatus(
                aircraft_id=aircraft_id, document_id=doc_id
            )
            db.session.add(st)

        st.status = new_status
        st.notes = request.form.get("notes", "").strip() or None
        st.compliance_date = _form_date(compliance_raw)
        st.next_review_date = _form_date(review_raw)
        db.session.commit()
        flash(_("Status updated."), "success")
        return redirect(url_for("airworthiness.dashboard", aircraft_id=aircraft_id))

    return render_template(
        "airworthiness/status_form.html",
        aircraft=ac,
        doc=doc,
        current_status=st,
        statuses=AirworthinessDocStatus,
    )


# ── Installed STCs ────────────────────────────────────────────────────────────


@airworthiness_bp.route(
    "/aircraft/<aircraft_ref:aircraft_id>/airworthiness/stcs/new",
    methods=["GET", "POST"],
)
@login_required
@require_role(*_OWNER_ROLES)
def add_stc(aircraft_id: int) -> ResponseReturnValue:
    ac = _get_aircraft_or_404(aircraft_id)

    if request.method == "POST":
        install_raw = request.form.get("installation_date", "").strip()
        stc = InstalledSTC(
            aircraft_id=aircraft_id,
            stc_number=request.form["stc_number"].strip(),
            title=request.form.get("title", "").strip() or None,
            tc_holder=request.form.get("tc_holder", "").strip() or None,
            installation_date=_form_date(install_raw),
            notes=request.form.get("notes", "").strip() or None,
        )
        db.session.add(stc)
        db.session.commit()
        flash(_("Installed STC added."), "success")
        return redirect(url_for("airworthiness.dashboard", aircraft_id=aircraft_id))

    return render_template("airworthiness/stc_form.html", aircraft=ac)


@airworthiness_bp.route(
    "/aircraft/<aircraft_ref:aircraft_id>/airworthiness/stcs/<int:stc_id>/delete",
    methods=["POST"],
)
@login_required
@require_role(*_OWNER_ROLES)
def delete_stc(aircraft_id: int, stc_id: int) -> ResponseReturnValue:
    ac = _get_aircraft_or_404(aircraft_id)
    stc = _get_stc_or_404(ac, stc_id)
    db.session.delete(stc)
    db.session.commit()
    flash(_("Installed STC removed."), "success")
    return redirect(url_for("airworthiness.dashboard", aircraft_id=aircraft_id))


# ── AD/SB compliance board ────────────────────────────────────────────────────
# Backlog item: an owner's working AD/SB summary — explicitly not the
# authoritative FAA/EASA record (see the disclaimer on the board itself).


def _render_ad_sb_form(
    aircraft: Aircraft, item: AdSbItem | None
) -> ResponseReturnValue:
    components = (
        Component.query.filter(
            Component.aircraft_id == aircraft.id,
            Component.removed_at.is_(None),
            Component.serial_number.isnot(None),
            Component.serial_number != "",
        )
        .order_by(
            Component.make, Component.model, Component.serial_number, Component.id
        )
        .all()
    )
    return render_template(
        "airworthiness/adsb_form.html",
        aircraft=aircraft,
        item=item,
        statuses=AdSbStatus,
        components=components,
    )


def _set_ad_sb_component(item: AdSbItem) -> None:
    selected = request.form.get("component_id")
    # Older forms omitted the field. The edit form also offers an explicit
    # choice to keep the recorded serial even when the component is gone.
    if selected is None or (selected == "keep" and item.component_serial_number):
        return
    if selected == "":
        item.component_id = None
        item.component_serial_number = None
        return
    component_id = request.form.get("component_id", type=db_id)
    component = db.session.get(Component, component_id) if component_id else None
    if (
        component is None
        or component.aircraft_id != item.aircraft_id
        or component.removed_at is not None
        or not component.serial_number
    ):
        abort(400)
    item.component_id = component.id
    item.component_serial_number = component.serial_number


@airworthiness_bp.route("/aircraft/<aircraft_ref:aircraft_id>/airworthiness/adsb/")
@login_required
@require_role(*_CREW_ROLES)
def adsb_board(aircraft_id: int) -> ResponseReturnValue:
    ac = _get_aircraft_or_404(aircraft_id)
    items = list(ac.ad_sb_items)
    checklist_items = [i for i in items if i.status in AdSbStatus.OPEN]
    return render_template(
        "airworthiness/adsb_board.html",
        aircraft=ac,
        items=items,
        checklist_items=checklist_items,
        statuses=AdSbStatus,
    )


@airworthiness_bp.route(
    "/aircraft/<aircraft_ref:aircraft_id>/airworthiness/adsb/new",
    methods=["GET", "POST"],
)
@login_required
@require_role(*_OWNER_ROLES)
def add_ad_sb_item(aircraft_id: int) -> ResponseReturnValue:
    ac = _get_aircraft_or_404(aircraft_id)

    if request.method == "POST":
        status = request.form.get("status", "").strip()
        if status not in AdSbStatus.ALL:
            abort(400)
        item = AdSbItem(
            aircraft_id=aircraft_id,
            reference=request.form["reference"].strip(),
            title=request.form.get("title", "").strip() or None,
            status=status,
            notes=request.form.get("notes", "").strip() or None,
        )
        _set_ad_sb_component(item)
        db.session.add(item)
        db.session.commit()
        flash(_("AD/SB item added."), "success")
        return redirect(url_for("airworthiness.adsb_board", aircraft_id=aircraft_id))

    return _render_ad_sb_form(ac, None)


@airworthiness_bp.route(
    "/aircraft/<aircraft_ref:aircraft_id>/airworthiness/adsb/<int:item_id>/edit",
    methods=["GET", "POST"],
)
@login_required
@require_role(*_OWNER_ROLES)
def edit_ad_sb_item(aircraft_id: int, item_id: int) -> ResponseReturnValue:
    ac = _get_aircraft_or_404(aircraft_id)
    item = _get_ad_sb_item_or_404(ac, item_id)

    if request.method == "POST":
        status = request.form.get("status", "").strip()
        if status not in AdSbStatus.ALL:
            abort(400)
        item.reference = request.form["reference"].strip()
        item.title = request.form.get("title", "").strip() or None
        item.status = status
        item.notes = request.form.get("notes", "").strip() or None
        _set_ad_sb_component(item)
        db.session.commit()
        flash(_("AD/SB item updated."), "success")
        return redirect(url_for("airworthiness.adsb_board", aircraft_id=aircraft_id))

    return _render_ad_sb_form(ac, item)


@airworthiness_bp.route(
    "/aircraft/<aircraft_ref:aircraft_id>/airworthiness/adsb/<int:item_id>/delete",
    methods=["POST"],
)
@login_required
@require_role(*_OWNER_ROLES)
def delete_ad_sb_item(aircraft_id: int, item_id: int) -> ResponseReturnValue:
    ac = _get_aircraft_or_404(aircraft_id)
    item = _get_ad_sb_item_or_404(ac, item_id)
    db.session.delete(item)
    db.session.commit()
    flash(_("AD/SB item removed."), "success")
    return redirect(url_for("airworthiness.adsb_board", aircraft_id=aircraft_id))


@airworthiness_bp.route("/aircraft/<aircraft_ref:aircraft_id>/airworthiness/adsb/print")
@login_required
@require_role(*_CREW_ROLES)
def adsb_print(aircraft_id: int) -> ResponseReturnValue:
    ac = _get_aircraft_or_404(aircraft_id)
    items = list(ac.ad_sb_items)
    checklist_items = [i for i in items if i.status in AdSbStatus.OPEN]
    return render_template(
        "airworthiness/adsb_print.html",
        aircraft=ac,
        items=items,
        checklist_items=checklist_items,
        statuses=AdSbStatus,
        today=hangar_today(),
    )


# ── Avionics/equipment inventory ─────────────────────────────────────────────
# Backlog item: per-unit status + a separate upgrade wish list, kept distinct
# from the generic Component/maintenance-trigger model (no TBO/life-limit
# tracking here — this is a simple inventory).


@airworthiness_bp.route("/aircraft/<aircraft_ref:aircraft_id>/airworthiness/equipment/")
@login_required
@require_role(*_CREW_ROLES)
def equipment_board(aircraft_id: int) -> ResponseReturnValue:
    ac = _get_aircraft_or_404(aircraft_id)
    return render_template(
        "airworthiness/equipment_board.html",
        aircraft=ac,
        units=list(ac.avionics_units),
        wishlist_items=list(ac.equipment_wishlist_items),
        statuses=EquipmentStatus,
    )


@airworthiness_bp.route(
    "/aircraft/<aircraft_ref:aircraft_id>/airworthiness/equipment/new",
    methods=["GET", "POST"],
)
@login_required
@require_role(*_OWNER_ROLES)
def add_avionics_unit(aircraft_id: int) -> ResponseReturnValue:
    ac = _get_aircraft_or_404(aircraft_id)

    if request.method == "POST":
        status = request.form.get("status", "").strip()
        if status not in EquipmentStatus.ALL:
            abort(400)
        unit = AvionicsUnit(
            aircraft_id=aircraft_id,
            role=request.form["role"].strip(),
            make=request.form.get("make", "").strip() or None,
            model=request.form.get("model", "").strip() or None,
            serial_number=request.form.get("serial_number", "").strip() or None,
            status=status,
            certification_notes=request.form.get("certification_notes", "").strip()
            or None,
            notes=request.form.get("notes", "").strip() or None,
        )
        db.session.add(unit)
        db.session.commit()
        flash(_("Equipment unit added."), "success")
        return redirect(
            url_for("airworthiness.equipment_board", aircraft_id=aircraft_id)
        )

    return render_template(
        "airworthiness/avionics_unit_form.html",
        aircraft=ac,
        unit=None,
        statuses=EquipmentStatus,
    )


@airworthiness_bp.route(
    "/aircraft/<aircraft_ref:aircraft_id>/airworthiness/equipment/<int:unit_id>/edit",
    methods=["GET", "POST"],
)
@login_required
@require_role(*_OWNER_ROLES)
def edit_avionics_unit(aircraft_id: int, unit_id: int) -> ResponseReturnValue:
    ac = _get_aircraft_or_404(aircraft_id)
    unit = _get_avionics_unit_or_404(ac, unit_id)

    if request.method == "POST":
        status = request.form.get("status", "").strip()
        if status not in EquipmentStatus.ALL:
            abort(400)
        unit.role = request.form["role"].strip()
        unit.make = request.form.get("make", "").strip() or None
        unit.model = request.form.get("model", "").strip() or None
        unit.serial_number = request.form.get("serial_number", "").strip() or None
        unit.status = status
        unit.certification_notes = (
            request.form.get("certification_notes", "").strip() or None
        )
        unit.notes = request.form.get("notes", "").strip() or None
        db.session.commit()
        flash(_("Equipment unit updated."), "success")
        return redirect(
            url_for("airworthiness.equipment_board", aircraft_id=aircraft_id)
        )

    return render_template(
        "airworthiness/avionics_unit_form.html",
        aircraft=ac,
        unit=unit,
        statuses=EquipmentStatus,
    )


@airworthiness_bp.route(
    "/aircraft/<aircraft_ref:aircraft_id>/airworthiness/equipment/<int:unit_id>/delete",
    methods=["POST"],
)
@login_required
@require_role(*_OWNER_ROLES)
def delete_avionics_unit(aircraft_id: int, unit_id: int) -> ResponseReturnValue:
    ac = _get_aircraft_or_404(aircraft_id)
    unit = _get_avionics_unit_or_404(ac, unit_id)
    db.session.delete(unit)
    db.session.commit()
    flash(_("Equipment unit removed."), "success")
    return redirect(url_for("airworthiness.equipment_board", aircraft_id=aircraft_id))


@airworthiness_bp.route(
    "/aircraft/<aircraft_ref:aircraft_id>/airworthiness/equipment/wishlist/new",
    methods=["GET", "POST"],
)
@login_required
@require_role(*_OWNER_ROLES)
def add_wishlist_item(aircraft_id: int) -> ResponseReturnValue:
    ac = _get_aircraft_or_404(aircraft_id)

    if request.method == "POST":
        cost_raw = request.form.get("rough_cost", "").strip()
        rough_cost = None
        if cost_raw:
            try:
                rough_cost = float(cost_raw)
                if rough_cost < 0:
                    raise ValueError
            except ValueError:
                flash(_("Estimated cost must be a non-negative number."), "danger")
                return render_template("airworthiness/wishlist_form.html", aircraft=ac)
        item = EquipmentWishlistItem(
            aircraft_id=aircraft_id,
            title=request.form["title"].strip(),
            rough_cost=rough_cost,
            requirements=request.form.get("requirements", "").strip() or None,
            notes=request.form.get("notes", "").strip() or None,
        )
        db.session.add(item)
        db.session.commit()
        flash(_("Wish-list item added."), "success")
        return redirect(
            url_for("airworthiness.equipment_board", aircraft_id=aircraft_id)
        )

    return render_template("airworthiness/wishlist_form.html", aircraft=ac)


@airworthiness_bp.route(
    "/aircraft/<aircraft_ref:aircraft_id>/airworthiness/equipment/wishlist/<int:item_id>/delete",
    methods=["POST"],
)
@login_required
@require_role(*_OWNER_ROLES)
def delete_wishlist_item(aircraft_id: int, item_id: int) -> ResponseReturnValue:
    ac = _get_aircraft_or_404(aircraft_id)
    item = _get_wishlist_item_or_404(ac, item_id)
    db.session.delete(item)
    db.session.commit()
    flash(_("Wish-list item removed."), "success")
    return redirect(url_for("airworthiness.equipment_board", aircraft_id=aircraft_id))
