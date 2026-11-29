"""
Users blueprint — user management, invitations, and role changes.
Only ADMIN/OWNER roles can manage users; the invitation-accept route is public.
"""

import json as _json
import logging as _logging
import os
from datetime import UTC, datetime, timedelta

import pw_hash as _pw  # pyright: ignore[reportMissingImports]
from extensions import _rate_limiting_disabled, limiter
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
from flask_babel import gettext as _
from flask_babel import lazy_gettext as _l  # pyright: ignore[reportMissingImports]
from flask_babel import ngettext
from models import (
    Aircraft,
    PermissionBit,
    Role,
    TenantUser,
    User,
    UserAircraftAccess,
    UserAllAircraftAccess,
    UserInvitation,
    db,
)
from services import email_verification
from sqlalchemy.exc import IntegrityError
from utils import (
    absolute_url,
    activity,
    current_membership,  # pyright: ignore[reportMissingImports]
    current_user_role,
    db_id,
    login_required,
    require_role,
)

from users import invite_verification

users_bp = Blueprint("users", __name__, url_prefix="/config/users")
_log = _logging.getLogger("openhangar.users")

_INVITATION_EXPIRY_DAYS = 7


def _sl(value: object) -> str:
    """Sanitize a value for log output — strips CR/LF to prevent log injection (CWE-117)."""
    return str(value).replace("\r\n", "").replace("\n", "").replace("\r", "")


@users_bp.before_request
def _block_in_demo() -> None:
    if os.environ.get("OPENHANGAR_ENV") == "demo":
        abort(403)


ROLE_LABELS = {
    Role.ADMIN: _l("Admin"),
    Role.OWNER: _l("Owner"),
    Role.PILOT: _l("Pilot / Renter"),
    Role.STUDENT: _l("Student"),
    Role.INSTRUCTOR: _l("Instructor"),
    Role.MAINTENANCE: _l("Maintenance"),
    Role.VIEWER: _l("Viewer (read-only)"),
}


def _tenant_id() -> int:
    tu = current_membership()
    if not tu:
        # Unreachable: require_role refuses a user without a membership first (every caller).
        abort(403)  # pragma: no cover
    return int(tu.tenant_id)


# ── User list ─────────────────────────────────────────────────────────────────


def _protection_reason(tu: TenantUser) -> str | None:
    """Why the signed-in user may not manage this member, or None.

    Only an admin manages another admin, and only the instance admin manages
    the instance admin's account: an owner cannot demote, strip or revoke the
    people who administer the hangar or the instance.
    """
    target = db.session.get(User, tu.user_id)
    if target is not None and target.is_instance_admin:
        actor = db.session.get(User, session["user_id"])
        if actor is None or not actor.is_instance_admin:
            return str(
                _(
                    "Only the instance administrator can change the instance "
                    "administrator's access."
                )
            )
    if tu.role == Role.ADMIN and current_user_role() != Role.ADMIN:
        return str(_("Only an admin can change another admin's access."))
    return None


def _refuse_if_protected(tu: TenantUser) -> ResponseReturnValue | None:
    """A redirect with the reason when this member is protected, else None."""
    reason = _protection_reason(tu)
    if reason is None:
        return None
    _log.warning(
        "[SECURITY] users.protected_target_refused target_user_id=%s admin_user_id=%s path=%s ip=%s",
        _sl(str(tu.user_id)),
        _sl(str(session["user_id"])),
        _sl(request.path),
        _sl(request.remote_addr),
    )
    flash(reason, "danger")
    return redirect(url_for("users.list_users"))


@users_bp.route("/")
@login_required
@require_role(Role.ADMIN, Role.OWNER)
def list_users() -> ResponseReturnValue:
    tid = _tenant_id()
    tenant_users = TenantUser.query.filter_by(tenant_id=tid).join(User).all()
    invitations = (
        UserInvitation.query.filter_by(tenant_id=tid)
        .filter(UserInvitation.accepted_at.is_(None))
        .order_by(UserInvitation.created_at.desc())
        .all()
    )
    all_aircraft = (
        Aircraft.query.filter_by(tenant_id=tid).order_by(Aircraft.registration).all()
    )
    # Build per-user set of accessible aircraft IDs for the template
    access_rows = UserAircraftAccess.query.filter(
        UserAircraftAccess.aircraft_id.in_([ac.id for ac in all_aircraft])
    ).all()
    user_aircraft_ids: dict[int, set[int]] = {}
    for row in access_rows:
        user_aircraft_ids.setdefault(row.user_id, set()).add(row.aircraft_id)
    # Build per-user all-planes flag
    all_planes_user_ids: set[int] = {
        row.user_id
        for row in UserAllAircraftAccess.query.filter_by(tenant_id=tid).all()
    }
    protected_user_ids = {
        tu.user_id for tu in tenant_users if _protection_reason(tu) is not None
    }
    return render_template(
        "users/list.html",
        tenant_users=tenant_users,
        protected_user_ids=protected_user_ids,
        invitations=invitations,
        role_labels=ROLE_LABELS,
        current_user_id=session["user_id"],
        all_roles=[r for r in Role if r not in (Role.ADMIN,)],
        all_aircraft=all_aircraft,
        user_aircraft_ids=user_aircraft_ids,
        all_planes_user_ids=all_planes_user_ids,
        Role=Role,
    )


# ── Invite ────────────────────────────────────────────────────────────────────


@users_bp.route("/invite", methods=["POST"])
@login_required
@require_role(Role.ADMIN, Role.OWNER)
def invite() -> ResponseReturnValue:
    tid = _tenant_id()

    # Multi-invite: names, emails, roles, display_names are parallel lists
    emails = [e.strip().lower() or None for e in request.form.getlist("email")]
    roles_raw = request.form.getlist("role")
    display_names = [n.strip() or None for n in request.form.getlist("display_name")]
    aircraft_ids_lists = request.form.getlist("aircraft_ids")

    if not emails:
        flash(_("No invitations to create."), "warning")
        return redirect(url_for("users.list_users"))

    created_urls: list[str] = []

    for i, email_raw in enumerate(emails):
        role_raw = roles_raw[i] if i < len(roles_raw) else Role.PILOT.value
        display_name = display_names[i] if i < len(display_names) else None

        try:
            role = Role(role_raw)
        except ValueError:
            role = Role.PILOT
        if role == Role.ADMIN:
            role = Role.OWNER

        invited_aircraft_ids: list[int] | None = None
        if role not in (Role.ADMIN, Role.OWNER):
            raw_ids = (
                aircraft_ids_lists[i].split(",") if i < len(aircraft_ids_lists) else []
            )
            try:
                wanted = {db_id(x) for x in raw_ids if x.strip()}
            except ValueError:
                wanted = set()
            # Only this hangar's aircraft: a foreign or deleted id used to
            # make accepting the invitation fail with a server error.
            invited_aircraft_ids = sorted(
                ac.id
                for ac in Aircraft.query.filter(
                    Aircraft.id.in_(wanted), Aircraft.tenant_id == tid
                )
            )

        inv = UserInvitation(
            tenant_id=tid,
            invited_by_user_id=session["user_id"],
            email=email_raw,
            display_name=display_name,
            role=role,
            aircraft_ids=invited_aircraft_ids,
            expires_at=datetime.now(UTC) + timedelta(days=_INVITATION_EXPIRY_DAYS),
        )
        db.session.add(inv)
        db.session.flush()
        activity(
            "user.invited", invitation_id=inv.id, email=email_raw or "", role=str(role)
        )

        accept_url = absolute_url("users.accept_invite", token=inv.token)
        created_urls.append(accept_url)

        if email_raw:
            _try_send_invite_email(email_raw, accept_url, role, display_name)

    db.session.commit()

    if len(created_urls) == 1:
        flash(
            _("Invitation created. Share this link: %(url)s", url=created_urls[0]),
            "success",
        )
    else:
        flash(
            _("%(n)s invitations created.", n=len(created_urls)),
            "success",
        )
    return redirect(url_for("users.list_users"))


def _try_send_invite_email(
    to: str, accept_url: str, role: Role, display_name: str | None = None
) -> None:
    try:
        from services.email_service import (
            send_email,  # pyright: ignore[reportMissingImports]
        )

        # In the inviter's language: the invitee's is not known yet.
        greeting = (
            _("Hello %(name)s,", name=display_name) + "\n\n" if display_name else ""
        )
        body = _(
            "You have been invited to join an OpenHangar hangar as %(role)s.",
            role=ROLE_LABELS[role],
        )
        accept = _("Accept your invitation here:")
        expiry = ngettext(
            "This link expires in one day.",
            "This link expires in %(n)s days.",
            _INVITATION_EXPIRY_DAYS,
            n=_INVITATION_EXPIRY_DAYS,
        )
        send_email(
            to=to,
            subject=_("You've been invited to OpenHangar"),
            text_body=f"{greeting}{body}\n\n{accept}\n{accept_url}\n\n{expiry}",
        )
    except Exception:
        current_app.logger.warning(
            "Failed to send invitation email to %s", to, exc_info=True
        )


# ── Accept invitation ─────────────────────────────────────────────────────────


@users_bp.route("/invite/<token>", methods=["GET", "POST"])
@limiter.limit("10 per minute", methods=["POST"], exempt_when=_rate_limiting_disabled)
def accept_invite(token: str) -> ResponseReturnValue:
    inv = UserInvitation.query.filter_by(token=token).first_or_404()

    if inv.is_accepted:
        flash(_("This invitation has already been used."), "warning")
        return redirect(url_for("auth.login"))

    if inv.is_expired:
        flash(_("This invitation has expired."), "danger")
        return redirect(url_for("auth.login"))

    verify = not inv.email and (
        request.args.get("verify") == "1" or request.form.get("action") == "verify"
    )
    if verify:
        return _verify_invitation(inv)

    email = ""
    status = 200
    if request.method == "POST":
        # An address-bound invitation is for that address only.
        email = (inv.email or request.form.get("email", "")).strip().lower()
        password = request.form.get("password", "")
        password2 = request.form.get("password2", "")
        errors = []
        try:
            if not inv.email:
                email = email_verification.normalize_address(email)
            if "@" not in email:
                raise ValueError
        except ValueError:
            errors.append(_("A valid email address is required."))
        if len(password) < 12:
            errors.append(_("Password must be at least 12 characters."))
        elif len(password) > 1024:
            errors.append(_("Choose a password between 12 and 1024 characters."))
        if password != password2:
            errors.append(_("Passwords do not match."))
        if User.query.filter_by(email=email).first():
            errors.append(_("An account with this email already exists."))

        for msg in errors:
            flash(msg, "danger")
        if not errors:
            if inv.email:
                return _finish_invitation(inv, email, _pw.hash(password))
            try:
                invite_verification.begin(inv, email, password)
                return redirect(url_for("users.accept_invite", token=token, verify=1))
            except invite_verification.VerificationError as exc:
                flash(exc.message, "danger")
                status = exc.status

    return render_template(
        "users/invite_accept.html",
        invitation=inv,
        role_labels=ROLE_LABELS,
        prefill_email=email,
    ), status


def _verify_invitation(inv: UserInvitation) -> ResponseReturnValue:
    challenge = invite_verification.pending(inv)
    if challenge is None:
        flash(
            _("This email verification has expired. Start again from the invitation."),
            "warning",
        )
        return redirect(url_for("users.accept_invite", token=inv.token))

    email = challenge.payload["email"]
    status = 200
    if request.method == "POST":
        try:
            email, password_hash = invite_verification.consume(
                challenge, request.form.get("code", "").strip()
            )
        except invite_verification.VerificationError as exc:
            db.session.rollback()
            flash(exc.message, "danger")
            status = exc.status
        else:
            return _finish_invitation(inv, email, password_hash)

    return render_template(
        "users/invite_verify.html", invitation=inv, email=email
    ), status


def _finish_invitation(
    inv: UserInvitation, email: str, password_hash: str
) -> ResponseReturnValue:
    # Claimed first, in one conditional update: two submits of one link at
    # once cannot both create an account.
    now = datetime.now(UTC)
    claimed = (
        UserInvitation.query.filter_by(id=inv.id, accepted_at=None)
        .filter(UserInvitation.expires_at > now)
        .update({"accepted_at": now}, synchronize_session=False)
        == 1
    )
    if not claimed:
        db.session.rollback()
        flash(_("This invitation has already been used."), "warning")
        return redirect(url_for("auth.login"))

    user = User(
        email=email,
        password_hash=password_hash,
        is_active=True,
    )
    db.session.add(user)
    try:
        db.session.flush()
    except IntegrityError:
        db.session.rollback()
        flash(_("An account with this email already exists."), "danger")
        return redirect(url_for("auth.login"))

    db.session.add(
        TenantUser(
            user_id=user.id,
            tenant_id=inv.tenant_id,
            role=inv.role,
        )
    )

    # Grant per-aircraft access for non-owner roles
    if inv.role not in (Role.ADMIN, Role.OWNER) and inv.aircraft_ids:
        for acid in inv.aircraft_ids:
            db.session.add(UserAircraftAccess(user_id=user.id, aircraft_id=acid))

    db.session.commit()
    if not inv.email:
        session.pop(invite_verification.KEY, None)
    activity(
        "user.invite_accepted", invitation_id=inv.id, email=email, user_id_new=user.id
    )

    flash(_("Account created. You can now log in."), "success")
    return redirect(url_for("auth.login"))


# ── Personal pilot logbook for a Personal account ───────────────────────


@users_bp.route("/<int:user_id>/personal-logbook", methods=["POST"])
@login_required
@require_role(Role.ADMIN, Role.OWNER)
def personal_logbook(user_id: int) -> ResponseReturnValue:
    """Give a Personal account its own pilot logbook, or take it away.

    The account keeps no role: no aircraft, reservation, maintenance or other
    pilots' logbook access. Removing it keeps the entries but hides them.
    """
    tid = _tenant_id()
    tu = TenantUser.query.filter_by(user_id=user_id, tenant_id=tid).first_or_404()
    if tu.access_scope == "full" or user_id == session["user_id"]:
        abort(400)
    if refused := _refuse_if_protected(tu):
        return refused
    enable = request.form.get("enable") == "yes"
    tu.access_scope = "logbook" if enable else "personal"
    db.session.commit()
    _log.warning(
        "[SECURITY] users.personal_logbook target_user_id=%s enabled=%s admin_user_id=%s ip=%s",
        _sl(str(user_id)),
        _sl(str(enable)),
        _sl(str(session["user_id"])),
        _sl(request.remote_addr),
    )
    flash(
        _("Personal pilot logbook enabled.")
        if enable
        else _("Personal pilot logbook access removed. The entries are kept."),
        "success",
    )
    return redirect(url_for("users.list_users"))


# ── Change role ───────────────────────────────────────────────────────────────


@users_bp.route("/<int:user_id>/role", methods=["POST"])
@login_required
@require_role(Role.ADMIN, Role.OWNER)
def change_role(user_id: int) -> ResponseReturnValue:
    tid = _tenant_id()
    if user_id == session["user_id"]:
        flash(_("You cannot change your own role."), "danger")
        return redirect(url_for("users.list_users"))

    tu = TenantUser.query.filter_by(user_id=user_id, tenant_id=tid).first_or_404()
    if refused := _refuse_if_protected(tu):
        return refused
    role_raw = request.form.get("role", "")
    try:
        new_role = Role(role_raw)
    except ValueError:
        return abort(400)
    if new_role == Role.ADMIN:
        abort(400)
    old_role = tu.role
    tu.role = new_role
    tu.access_scope = "full"
    # When promoted to owner/admin, per-aircraft access rows are no longer needed
    if new_role in (Role.ADMIN, Role.OWNER):
        UserAircraftAccess.query.filter_by(user_id=user_id).delete()
    db.session.commit()
    _log.warning(
        "[SECURITY] users.role.changed target_user_id=%s old_role=%s new_role=%s admin_user_id=%s ip=%s",
        _sl(str(user_id)),
        _sl(old_role.value if old_role else "personal"),
        _sl(new_role.value),
        _sl(str(session["user_id"])),
        _sl(request.remote_addr),
    )
    flash(_("Role updated."), "success")
    return redirect(url_for("users.list_users"))


# ── Revoke access ─────────────────────────────────────────────────────────────


@users_bp.route("/<int:user_id>/revoke", methods=["POST"])
@login_required
@require_role(Role.ADMIN, Role.OWNER)
def revoke_access(user_id: int) -> ResponseReturnValue:
    tid = _tenant_id()
    if user_id == session["user_id"]:
        flash(_("You cannot revoke your own access."), "danger")
        return redirect(url_for("users.list_users"))

    tu = TenantUser.query.filter_by(user_id=user_id, tenant_id=tid).first_or_404()
    if refused := _refuse_if_protected(tu):
        return refused
    db.session.delete(tu)
    db.session.flush()
    # Revoking removes this hangar's membership only. The account itself is
    # switched off only when it belongs nowhere else: a member of another
    # hangar (or someone who joined a passport group here) keeps signing in
    # there.
    user = db.session.get(User, user_id)
    if (
        user is not None
        and not user.is_instance_admin
        and TenantUser.query.filter_by(user_id=user_id).first() is None
    ):
        user.is_active = False
    db.session.commit()
    _log.warning(
        "[SECURITY] users.access.revoked target_user_id=%s admin_user_id=%s ip=%s",
        _sl(str(user_id)),
        _sl(str(session["user_id"])),
        _sl(request.remote_addr),
    )
    flash(_("Access revoked."), "success")
    return redirect(url_for("users.list_users"))


# ── Revoke pending invitation ─────────────────────────────────────────────────


@users_bp.route("/invite/<int:inv_id>/revoke", methods=["POST"])
@login_required
@require_role(Role.ADMIN, Role.OWNER)
def revoke_invite(inv_id: int) -> ResponseReturnValue:
    tid = _tenant_id()
    inv = UserInvitation.query.filter_by(id=inv_id, tenant_id=tid).first_or_404()
    db.session.delete(inv)
    db.session.commit()
    flash(_("Invitation revoked."), "success")
    return redirect(url_for("users.list_users"))


# ── Update aircraft access ────────────────────────────────────────────────────


@users_bp.route("/<int:user_id>/aircraft-access", methods=["POST"])
@login_required
@require_role(Role.ADMIN, Role.OWNER)
def update_aircraft_access(user_id: int) -> ResponseReturnValue:
    tid = _tenant_id()
    tu = TenantUser.query.filter_by(user_id=user_id, tenant_id=tid).first_or_404()

    # Owners/admins bypass the access table — no rows needed
    if tu.role in (Role.ADMIN, Role.OWNER):
        flash(_("Owners and admins always have full fleet access."), "info")
        return redirect(url_for("users.list_users"))

    raw_ids = request.form.getlist("aircraft_ids")
    try:
        new_ids = {db_id(x) for x in raw_ids if x}
    except ValueError:
        return abort(400)

    # Verify all aircraft belong to this tenant
    valid_ids = {
        ac.id
        for ac in Aircraft.query.filter(
            Aircraft.id.in_(new_ids), Aircraft.tenant_id == tid
        ).all()
    }

    # Replace existing access rows for this user in this tenant
    existing = UserAircraftAccess.query.filter(
        UserAircraftAccess.user_id == user_id,
        UserAircraftAccess.aircraft_id.in_(
            [ac.id for ac in Aircraft.query.filter_by(tenant_id=tid).all()]
        ),
    ).all()
    for row in existing:
        db.session.delete(row)

    for acid in valid_ids:
        db.session.add(UserAircraftAccess(user_id=user_id, aircraft_id=acid))

    db.session.commit()
    flash(_("Aircraft access updated."), "success")
    return redirect(url_for("users.list_users"))


# ── Toggle all-planes access ──────────────────────────────────────────────────


@users_bp.route("/<int:user_id>/all-planes", methods=["POST"])
@login_required
@require_role(Role.ADMIN, Role.OWNER)
def toggle_all_planes(user_id: int) -> ResponseReturnValue:
    tid = _tenant_id()
    tu = TenantUser.query.filter_by(user_id=user_id, tenant_id=tid).first_or_404()

    if tu.role in (Role.ADMIN, Role.OWNER):
        flash(_("Owners and admins always have full fleet access."), "info")
        return redirect(url_for("users.list_users"))

    existing = UserAllAircraftAccess.query.filter_by(
        user_id=user_id, tenant_id=tid
    ).first()
    if existing:
        db.session.delete(existing)
    else:
        db.session.add(UserAllAircraftAccess(user_id=user_id, tenant_id=tid))
    db.session.commit()
    flash(_("All-aircraft access updated."), "success")
    return redirect(url_for("users.list_users"))


# ── Toggle user capability flags ─────────────────────────────────────────────


@users_bp.route("/<int:user_id>/flags", methods=["POST"])
@login_required
@require_role(Role.ADMIN, Role.OWNER)
def update_user_flags(user_id: int) -> ResponseReturnValue:
    tid = _tenant_id()
    tu = TenantUser.query.filter_by(user_id=user_id, tenant_id=tid).first_or_404()
    if user_id == session["user_id"]:
        flash(_("You cannot change your own capability flags."), "danger")
        return redirect(url_for("users.list_users"))
    if refused := _refuse_if_protected(tu):
        return refused

    # The flags belong to this hangar's membership: they never reach the
    # account's other hangars.
    tu.is_pilot = "is_pilot" in request.form
    tu.is_maintenance = "is_maintenance" in request.form
    tu.view_only = "view_only" in request.form
    db.session.commit()
    flash(_("User flags updated."), "success")
    return redirect(url_for("users.list_users"))


# ── Per-aircraft permission editor ───────────────────────────────────────────

_PERM_BITS: list[tuple[int, str, str]] = [
    (PermissionBit.VIEW_AIRCRAFT, "view_aircraft", "View"),
    (PermissionBit.EDIT_AIRCRAFT, "edit_aircraft", "Edit aircraft"),
    (PermissionBit.READ_MAINT_FULL, "read_maint_full", "Full maintenance"),
    (PermissionBit.READ_MAINT_LIMITED, "read_maint_limited", "Limited maintenance"),
    (PermissionBit.WRITE_MAINTENANCE, "write_maintenance", "Write maintenance"),
    (PermissionBit.EDIT_COMPONENTS, "edit_components", "Edit components"),
    (PermissionBit.WRITE_LOGBOOK, "write_logbook", "Write logbook"),
    (PermissionBit.RESERVE_AIRCRAFT, "reserve_aircraft", "Reserve"),
]
_BIT_VALUES = [bit for bit, _, _ in _PERM_BITS]


@users_bp.route("/<int:user_id>/permissions", methods=["GET", "POST"])
@login_required
@require_role(Role.ADMIN, Role.OWNER)
def edit_permissions(user_id: int) -> ResponseReturnValue:
    tid = _tenant_id()
    tu = TenantUser.query.filter_by(user_id=user_id, tenant_id=tid).first_or_404()
    user = db.session.get(User, user_id)
    if not user:
        abort(404)

    if tu.role in (Role.ADMIN, Role.OWNER):
        flash(
            _(
                "Owners and admins always have full fleet access — no custom permissions needed."
            ),
            "info",
        )
        return redirect(url_for("users.list_users"))

    all_aircraft = (
        Aircraft.query.filter_by(tenant_id=tid).order_by(Aircraft.registration).all()
    )
    all_planes_row = UserAllAircraftAccess.query.filter_by(
        user_id=user_id, tenant_id=tid
    ).first()
    aircraft_access = {
        row.aircraft_id: row
        for row in UserAircraftAccess.query.filter(
            UserAircraftAccess.user_id == user_id,
            UserAircraftAccess.aircraft_id.in_([ac.id for ac in all_aircraft]),
        ).all()
    }

    role_default_mask = PermissionBit.ROLE_DEFAULTS.get(
        tu.role.value if tu.role else "", 0
    )

    def _parse_mask(scope: str) -> int | None:
        mask = 0
        for b in _BIT_VALUES:
            if request.form.get(f"bit_{scope}_{b}"):
                mask |= b
        return None if mask == role_default_mask else mask

    if request.method == "POST":
        if all_planes_row:
            all_planes_row.permissions_mask = _parse_mask("all")
        for ac in all_aircraft:
            row = aircraft_access.get(ac.id)
            if row:
                row.permissions_mask = _parse_mask(str(ac.id))
        db.session.commit()
        flash(_("Permissions updated."), "success")
        return redirect(url_for("users.edit_permissions", user_id=user_id))

    def _bits_for(mask: int | None) -> set[int]:
        m = mask if mask is not None else role_default_mask
        return {b for b in _BIT_VALUES if m & b}

    all_planes_bits = (
        _bits_for(all_planes_row.permissions_mask) if all_planes_row else set()
    )
    per_aircraft_bits: dict[int, set[int]] = {
        ac.id: _bits_for(aircraft_access[ac.id].permissions_mask)
        for ac in all_aircraft
        if ac.id in aircraft_access
    }
    per_aircraft_is_custom: dict[int, bool] = {
        ac.id: aircraft_access[ac.id].permissions_mask is not None
        for ac in all_aircraft
        if ac.id in aircraft_access
    }

    return render_template(
        "users/permissions.html",
        tu=tu,
        user=user,
        all_aircraft=all_aircraft,
        all_planes_row=all_planes_row,
        all_planes_bits=all_planes_bits,
        all_planes_is_custom=all_planes_row is not None
        and all_planes_row.permissions_mask is not None,
        per_aircraft_bits=per_aircraft_bits,
        per_aircraft_is_custom=per_aircraft_is_custom,
        aircraft_access=aircraft_access,
        perm_bits=_PERM_BITS,
        role_default_mask=role_default_mask,
        role_defaults_json=_json.dumps(PermissionBit.ROLE_DEFAULTS),
    )
