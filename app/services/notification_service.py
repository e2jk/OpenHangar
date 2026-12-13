"""
Notification service — three-level preference lookup, email dispatch, daily checks.

Three-level lookup (highest wins):
  1. NotificationPreference  — per-user per-tenant override
  2. TenantNotificationDefault — per-tenant override of system defaults
  3. NotificationType.SYSTEM_DEFAULTS — coded constants, no DB row

All functions that touch the DB must be called within an app context.
"""

import logging
import threading
from datetime import date
from typing import Any

from services.hangar_time import hangar_today

log = logging.getLogger(__name__)

_REPO_URL = "https://github.com/e2jk/OpenHangar"


# ── Preference lookup ──────────────────────────────────────────────────────────


def get_effective_preference(
    user_id: int, tenant_id: int, notification_type: str
) -> dict[str, Any]:
    """Return {"enabled": bool, "threshold_days": int|None} for this user/tenant/type."""
    from models import (  # pyright: ignore[reportMissingImports]
        NotificationPreference as NP,
    )
    from models import (
        NotificationType,
        TenantNotificationDefault,
        db,
    )

    user_pref = (
        db.session.query(NP)
        .filter_by(
            user_id=user_id, tenant_id=tenant_id, notification_type=notification_type
        )
        .first()
    )
    if user_pref is not None:
        return {
            "enabled": user_pref.enabled,
            "threshold_days": user_pref.threshold_days,
        }

    tenant_def = (
        db.session.query(TenantNotificationDefault)
        .filter_by(tenant_id=tenant_id, notification_type=notification_type)
        .first()
    )
    if tenant_def is not None:
        return {
            "enabled": tenant_def.enabled,
            "threshold_days": tenant_def.threshold_days,
        }

    return dict(
        NotificationType.SYSTEM_DEFAULTS.get(
            notification_type, {"enabled": False, "threshold_days": None}
        )
    )


def get_effective_preferences(
    user_id: int, tenant_id: int, notification_types: list[str]
) -> dict[str, dict[str, Any]]:
    """get_effective_preference for each of *notification_types*, in two
    queries (the user's preferences, the hangar's defaults) instead of up to
    two per type."""
    from models import (  # pyright: ignore[reportMissingImports]
        NotificationPreference as NP,
    )
    from models import NotificationType

    user_prefs = {
        p.notification_type: p
        for p in NP.query.filter_by(user_id=user_id, tenant_id=tenant_id)
    }
    defaults = tenant_notification_defaults(tenant_id)
    result: dict[str, dict[str, Any]] = {}
    for notification_type in notification_types:
        chosen: Any = user_prefs.get(notification_type)
        if chosen is None:
            chosen = defaults.get(notification_type)
        result[notification_type] = (
            {"enabled": chosen.enabled, "threshold_days": chosen.threshold_days}
            if chosen is not None
            else dict(
                NotificationType.SYSTEM_DEFAULTS.get(
                    notification_type, {"enabled": False, "threshold_days": None}
                )
            )
        )
    return result


def tenant_notification_defaults(tenant_id: int) -> dict[str, Any]:
    """The hangar's TenantNotificationDefault rows by notification type."""
    from models import (  # pyright: ignore[reportMissingImports]
        TenantNotificationDefault,
    )

    return {
        d.notification_type: d
        for d in TenantNotificationDefault.query.filter_by(tenant_id=tenant_id)
    }


# ── Recipient resolution ───────────────────────────────────────────────────────


def _user_caps(role: Any, user: Any) -> set[str]:
    """Compute capability set for a user from their role + capability flags
    (`user` is the hangar membership carrying is_pilot / is_maintenance)."""
    from models import Role  # pyright: ignore[reportMissingImports]

    caps: set[str] = set()
    if role in (Role.ADMIN, Role.OWNER):
        caps |= {"is_owner", "is_pilot", "is_maint"}
    if role in (Role.PILOT, Role.STUDENT) or getattr(user, "is_pilot", False):
        caps.add("is_pilot")
    if role == Role.MAINTENANCE or getattr(user, "is_maintenance", False):
        caps.add("is_maint")
    if role == Role.INSTRUCTOR:
        caps |= {"is_pilot", "is_maint"}
    return caps


def _find_recipients(
    notification_type: str, tenant_id: int, target_user_ids: list[int] | None = None
) -> list[Any]:
    """Return list of User objects that should receive this notification type."""
    from models import (  # pyright: ignore[reportMissingImports]
        NotificationType,
        TenantUser,
        User,
        db,
    )

    required = set(NotificationType.REQUIRED_CAPS.get(notification_type, []))

    query = (
        db.session.query(User, TenantUser)
        .join(TenantUser, TenantUser.user_id == User.id)
        .filter(TenantUser.tenant_id == tenant_id, User.is_active.is_(True))
    )
    if target_user_ids is not None:
        query = query.filter(User.id.in_(target_user_ids))

    recipients = []
    for user, tu in query.all():
        if (
            tu.access_scope != "full"
            and notification_type != NotificationType.PASSPORT_EXPIRING
        ):
            continue
        # The pilot / maintenance flags belong to this hangar's membership.
        caps = _user_caps(tu.role, tu)
        if notification_type == NotificationType.PASSPORT_EXPIRING:
            from passports.reminders import has_participation

            if has_participation(tu.tenant_id, user.id):
                caps.add("is_passport")
        if caps & required:
            recipients.append(user)
    return recipients


# ── Branding ──────────────────────────────────────────────────────────────────


def _tenant_display_name(profile: Any) -> str:
    if profile is None:
        return "OpenHangar"
    return (
        profile.club_name
        or profile.school_name
        or profile.organisation_name
        or "OpenHangar"
    )


def _build_subject(base: str, profile: Any) -> str:
    prefix = getattr(profile, "email_subject_prefix", None) if profile else None
    return f"[{prefix}] {base}" if prefix else base


# ── Template rendering ─────────────────────────────────────────────────────────


def _render_email(
    template_name: str, locale: str = "en", **ctx: Any
) -> tuple[str, str]:
    """Return (text_body, html_body) for a notification email."""
    import os

    from flask import render_template  # pyright: ignore[reportMissingImports]
    from flask_babel import force_locale  # pyright: ignore[reportMissingImports]

    ctx.setdefault("repo_url", _REPO_URL)
    ctx.setdefault(
        "instance_url", os.environ.get("OPENHANGAR_INSTANCE_URL", "").strip() or None
    )
    with force_locale(locale):
        body_html = render_template(f"email/notif/{template_name}", **ctx)
        html = render_template("email/base_email.html", body=body_html, **ctx)
    return ctx.get("text_body", ""), html


def _text_for(notification_type: str, context: dict[str, Any]) -> str:
    """Build a plain-text fallback body."""
    title = context.get("notification_title", notification_type)
    message = context.get("notification_message", "")
    lines = [title, "", message]
    if context.get("details"):
        for label, val in context["details"]:
            lines.append(f"{label}: {val}")
    if context.get("cta_url"):
        lines += ["", context["cta_url"]]
    if context.get("snooze_url"):
        lines += ["", context["snooze_url"]]
    return "\n".join(lines)


# ── Send-log dedup + per-instance snooze ────────────────────────────────────────


def _already_sent_today(
    user_id: int, tenant_id: int, notification_type: str, subject_ref: str
) -> bool:
    from models import NotificationSendLog  # pyright: ignore[reportMissingImports]

    return (
        NotificationSendLog.query.filter_by(
            user_id=user_id,
            tenant_id=tenant_id,
            notification_type=notification_type,
            subject_ref=subject_ref,
            sent_date=hangar_today(),
        ).first()
        is not None
    )


def _record_sent(
    user_id: int, tenant_id: int, notification_type: str, subject_ref: str
) -> None:
    from models import (  # pyright: ignore[reportMissingImports]
        NotificationSendLog,
        db,
    )

    try:
        db.session.add(
            NotificationSendLog(
                user_id=user_id,
                tenant_id=tenant_id,
                notification_type=notification_type,
                subject_ref=subject_ref,
                sent_date=hangar_today(),
            )
        )
        db.session.commit()
    except Exception:
        db.session.rollback()
        log.exception("Failed to record notification send log")


def _resolve_snooze(
    user_id: int,
    tenant_id: int,
    notification_type: str,
    subject_ref: str,
    expiry_value: str,
    label: str,
) -> tuple[bool, str]:
    """Get-or-create the NotificationSnooze row for this (user, instance),
    refresh it with the live deadline value, and return
    (suppressed, snooze_url). suppressed is True only when the user has
    already confirmed a snooze for exactly this deadline value -- if the
    deadline has since moved (e.g. a renewed document was uploaded), any
    prior confirmation is stale and is cleared here instead."""
    from models import (  # pyright: ignore[reportMissingImports]
        NotificationSnooze,
        db,
    )

    row = NotificationSnooze.query.filter_by(
        user_id=user_id,
        tenant_id=tenant_id,
        notification_type=notification_type,
        subject_ref=subject_ref,
    ).first()

    if row is not None and row.snoozed_value == expiry_value:
        return True, _snooze_url(row.token)

    if row is None:
        row = NotificationSnooze(
            user_id=user_id,
            tenant_id=tenant_id,
            notification_type=notification_type,
            subject_ref=subject_ref,
            label=label,
            current_value=expiry_value,
        )
        db.session.add(row)
    else:
        row.snoozed_value = None
        row.snoozed_at = None
        row.current_value = expiry_value
        row.label = label
    db.session.commit()
    return False, _snooze_url(row.token)


def _snooze_url(token: str) -> str:
    """Build an absolute snooze link without relying on url_for()'s
    request-context binding -- run_daily_checks() runs in a background
    thread with only an app context, no active request, so url_for()'s
    usual host-from-request lookup isn't available. Mirrors the
    OPENHANGAR_INSTANCE_URL pattern already used for `instance_url` above."""
    import os

    from flask import current_app  # pyright: ignore[reportMissingImports]

    path = current_app.url_map.bind("localhost").build(
        "notifications.snooze", {"token": token}
    )
    instance_url = os.environ.get("OPENHANGAR_INSTANCE_URL", "").strip()
    if instance_url:
        return f"{instance_url.rstrip('/')}{path}"
    from flask import has_request_context, request  # pyright: ignore[reportMissingImports]

    # Without it, a reminder sent while answering a request still gets a
    # working link; the daily run (no request) can only give the path, so
    # the configuration guide asks for OPENHANGAR_INSTANCE_URL.
    return request.host_url.rstrip("/") + path if has_request_context() else path


# ── Dispatch ──────────────────────────────────────────────────────────────────


def dispatch(
    notification_type: str,
    tenant_id: int,
    email_context: dict[str, Any],
    target_user_ids: list[int] | None = None,
    subject_ref: str | None = None,
) -> bool:
    """Send a notification (see _dispatch_now, whose result it returns). An
    event-driven one sent
    while answering a request (no subject_ref: a snag reported, a booking
    cancelled) goes out from a background thread, so the page doesn't wait
    for the mail server once per recipient. The caller has committed what
    the e-mail is about. `EMAIL_IN_BACKGROUND` (app config, off when
    testing) turns that off; True is then returned once the thread is
    started."""
    from flask import current_app, has_request_context  # pyright: ignore[reportMissingImports]

    if (
        subject_ref is None
        and has_request_context()
        and current_app.config.get("EMAIL_IN_BACKGROUND", not current_app.testing)
    ):
        threading.Thread(
            target=_dispatch_in_background,
            args=(
                current_app._get_current_object(),  # type: ignore[attr-defined]
                notification_type,
                tenant_id,
                email_context,
                target_user_ids,
            ),
            daemon=True,
            name="notification-email",
        ).start()
        return True
    return _dispatch_now(
        notification_type, tenant_id, email_context, target_user_ids, subject_ref
    )


def _dispatch_in_background(
    app: Any,
    notification_type: str,
    tenant_id: int,
    email_context: dict[str, Any],
    target_user_ids: list[int] | None,
) -> None:
    with app.app_context():
        _dispatch_now(notification_type, tenant_id, email_context, target_user_ids)


def _dispatch_now(
    notification_type: str,
    tenant_id: int,
    email_context: dict[str, Any],
    target_user_ids: list[int] | None = None,
    subject_ref: str | None = None,
) -> bool:
    """
    Find all eligible recipients and send notification emails, over one
    SMTP connection. Returns False when a send was attempted and failed
    (e-mail not configured, the mail server refused it, ...), True
    otherwise -- including when nobody was to receive it (no recipient,
    all opted out, snoozed or already sent today): nothing was lost.

    Must be called within an app context.
    target_user_ids: if set, only notify these users (used for pilot-self events).
    subject_ref: stable id of the specific thing this notification is about
    (e.g. "aircraft:12"), passed by the daily checks in run_daily_checks().
    When set, enables two things: (1) a per-user-per-day send log so a
    second run on the same day (e.g. after a restart) does not resend, and
    (2) when email_context also carries "expiry_value" (an ISO date string
    snapshot of the live deadline), a one-click snooze link that suppresses
    future emails for this exact deadline value until it changes. Callers
    that don't pass subject_ref (event-driven notifications like a snag
    being reported) keep today's always-send behaviour -- they're one-shot
    events, not daily re-evaluations.
    """
    from flask_babel import (  # pyright: ignore[reportMissingImports]
        force_locale,
        gettext,
    )
    from models import TenantProfile  # pyright: ignore[reportMissingImports]

    from services.email_service import (  # pyright: ignore[reportMissingImports]
        EmailNotConfiguredError,
        EmailSendError,
        send_email,
        smtp_batch,
    )

    profile = TenantProfile.query.filter_by(tenant_id=tenant_id).first()
    recipients = _find_recipients(notification_type, tenant_id, target_user_ids)
    delivered = True
    with smtp_batch():
        for user in recipients:
            pref = get_effective_preference(user.id, tenant_id, notification_type)
            if not pref["enabled"]:
                continue

            locale = user.language or "en"
            with force_locale(locale):
                if "subject_key" in email_context:
                    base_subject = str(
                        email_context["subject_key"]
                    ) % email_context.get("subject_args", {})
                else:
                    base_subject = email_context.get("subject", notification_type)
                subject = _build_subject(base_subject, profile)
                if "notification_title_key" in email_context:
                    notif_title = str(
                        email_context["notification_title_key"]
                    ) % email_context.get("notification_title_args", {})
                else:
                    notif_title = email_context.get(
                        "notification_title", notification_type
                    )
                if "notification_message_key" in email_context:
                    notif_message = str(
                        email_context["notification_message_key"]
                    ) % email_context.get("notification_message_args", {})
                else:
                    notif_message = email_context.get("notification_message", "")
                greeting = gettext("Hello %(name)s,") % {"name": user.display_name}

            snooze_url = None
            if subject_ref is not None:
                expiry_value = email_context.get("expiry_value")
                if expiry_value is not None:
                    suppressed, snooze_url = _resolve_snooze(
                        user.id,
                        tenant_id,
                        notification_type,
                        subject_ref,
                        expiry_value,
                        notif_title,
                    )
                    if suppressed:
                        continue
                if _already_sent_today(
                    user.id, tenant_id, notification_type, subject_ref
                ):
                    continue

            ctx = dict(email_context)
            ctx.setdefault("threshold_days", pref["threshold_days"])
            # generic.html treats these as optional ({% if %} guards), but under
            # Jinja's StrictUndefined (active whenever TESTING or a development
            # environment is detected at create_app() time) an absent key raises
            # instead of evaluating falsy -- most _check_* callers never set
            # them, so without a default here every such notification email
            # silently fails to send in a strict-undefined environment.
            ctx.setdefault("cta_url", None)
            ctx.setdefault("cta_label", None)
            ctx.setdefault("details", None)
            ctx["snooze_url"] = snooze_url
            ctx["subject"] = subject
            ctx["notification_title"] = notif_title
            ctx["notification_message"] = notif_message
            ctx["recipient_name"] = user.display_name
            ctx["greeting"] = greeting

            text_body = _text_for(notification_type, ctx)
            try:
                _text, html_body = _render_email(
                    "generic.html", locale=locale, text_body=text_body, **ctx
                )
                send_email(
                    to=user.email,
                    subject=subject,
                    text_body=text_body,
                    html_body=html_body,
                    locale=locale,
                )
                if subject_ref is not None:
                    _record_sent(user.id, tenant_id, notification_type, subject_ref)
            except EmailNotConfiguredError:
                return False  # SMTP not configured — stop trying all recipients
            except EmailSendError as exc:
                delivered = False
                log.warning("Notification email to %s failed: %s", user.email, exc)
            except Exception:
                delivered = False
                log.exception("Unexpected error sending notification to %s", user.email)
    return delivered


# ── Daily expiry checks ────────────────────────────────────────────────────────


def _recompute_all_expiry_fields() -> None:
    """Let a renewal uploaded ahead of time take over on its valid_from —
    mark the certificate it replaces superseded and sync the aircraft's
    insurance/ARC dates and pilots' medical expiry — even on days nobody
    touches those documents (services.document_lifecycle.refresh_all).
    Runs before the checks below so a same-day rollover is reflected in
    that day's notification emails too."""
    from models import db  # pyright: ignore[reportMissingImports]

    from services import (  # pyright: ignore[reportMissingImports]
        document_lifecycle,
    )

    document_lifecycle.refresh_all()
    db.session.commit()


def _refresh_data_checks() -> None:
    """Flight ↔ GPS-track consistency checks (services.data_checks): only
    aircraft whose flights changed are checked again. A failure must not
    stop the expiry alerts that follow."""
    from services.data_checks import (  # pyright: ignore[reportMissingImports]
        refresh_all_open_counts,
    )

    try:
        refresh_all_open_counts()
    except Exception:
        log.exception("Daily data checks failed")
        from models import db  # pyright: ignore[reportMissingImports]

        db.session.rollback()


def run_daily_checks(app: Any) -> None:
    """Check all expiry-based notification types across all tenants. Runs in background thread.

    Guarded by an advisory lock (see services.advisory_lock) so that only one
    gunicorn worker runs the checks per scheduled tick — without it, each of
    the four production workers would send its own copy of every alert email.
    """
    from models import db  # pyright: ignore[reportMissingImports]

    from services.advisory_lock import (
        advisory_lock_scope,  # pyright: ignore[reportMissingImports]
    )

    with app.app_context():
        try:
            with advisory_lock_scope(db, 7283910457) as acquired:
                if not acquired:
                    log.info(
                        "Daily notification checks: another worker holds the lock — skipping"
                    )
                    return
                from services.co_owner_billing import (  # pyright: ignore[reportMissingImports]
                    run_co_owner_billing_pass_all,
                )
                from services.recurring_expense_service import (  # pyright: ignore[reportMissingImports]
                    materialize_recurring_expenses,
                )
                from services.temp_cleanup import (  # pyright: ignore[reportMissingImports]
                    cleanup_temp_uploads,
                )

                _recompute_all_expiry_fields()
                materialize_recurring_expenses()
                cleanup_temp_uploads(app.config.get("UPLOAD_FOLDER", "/data/uploads"))
                from services.gps_removal import (  # pyright: ignore[reportMissingImports]
                    purge_expired,
                )

                purge_expired(app.config.get("UPLOAD_FOLDER", "/data/uploads"))
                from services import (  # pyright: ignore[reportMissingImports]
                    logbook_photo_retention,
                )

                logbook_photo_retention.run(
                    app.config.get("UPLOAD_FOLDER", "/data/uploads")
                )
                from services.tracks_gif_cache import (  # pyright: ignore[reportMissingImports]
                    cleanup_stale_gifs,
                )

                cleanup_stale_gifs(app.config.get("UPLOAD_FOLDER", "/data/uploads"))
                from places.cleanup import purge_retired

                purge_retired()
                _refresh_data_checks()
                run_co_owner_billing_pass_all()
                _check_maintenance(app)
                _check_insurance(app)
                _check_arc(app)
                _check_medical_and_sep(app)
                _check_documents(app)
                _check_airworthiness_reviews(app)
                _check_renter_authorizations(app)
                _check_personal_minimums_recency(app)
                _check_airworthiness_digest(app)
                _check_data_checks_digest()
                from passports.reminders import check_expiry

                check_expiry()
        except Exception:
            log.exception("Error in daily notification checks")


def _check_maintenance(app: Any) -> None:
    from flask_babel import lazy_gettext as _l  # pyright: ignore[reportMissingImports]
    from models import Aircraft, Tenant  # pyright: ignore[reportMissingImports]
    from models import NotificationType as NT  # pyright: ignore[reportMissingImports]

    for tenant in Tenant.query.filter_by(is_active=True).all():
        aircraft_list = Aircraft.query.filter_by(
            tenant_id=tenant.id, archived_at=None
        ).all()
        hobbs_by_id = Aircraft.engine_hours_by_id([ac.id for ac in aircraft_list])
        landings_by_id = Aircraft.landings_by_id([ac.id for ac in aircraft_list])
        flight_hours_by_id = Aircraft.flight_hours_by_id(
            [ac.id for ac in aircraft_list]
        )
        for ac in aircraft_list:
            hobbs = hobbs_by_id[ac.id]
            landings = landings_by_id[ac.id]
            flight_hours = flight_hours_by_id[ac.id]
            for trigger in ac.maintenance_triggers:
                status = trigger.status(
                    current_engine_hours=hobbs,
                    current_landings=landings,
                    current_flight_hours=flight_hours,
                )
                if status == "overdue":
                    _dispatch_in_context(
                        NT.MAINTENANCE_OVERDUE,
                        tenant.id,
                        {
                            "subject_key": _l(
                                "Maintenance overdue: %(name)s on %(reg)s"
                            ),
                            "subject_args": {
                                "name": trigger.name,
                                "reg": ac.registration,
                            },
                            "notification_title_key": _l(
                                "Maintenance overdue: %(name)s"
                            ),
                            "notification_title_args": {"name": trigger.name},
                            "notification_message_key": _l(
                                "%(name)s on %(reg)s is overdue."
                            ),
                            "notification_message_args": {
                                "name": trigger.name,
                                "reg": ac.registration,
                            },
                            "details": [
                                (_l("Aircraft"), ac.registration),
                                (_l("Item"), trigger.name),
                            ],
                        },
                        subject_ref=f"trigger:{trigger.id}",
                    )
                elif status == "due_soon":
                    _dispatch_in_context(
                        NT.MAINTENANCE_DUE_SOON,
                        tenant.id,
                        {
                            "subject_key": _l(
                                "Maintenance due soon: %(name)s on %(reg)s"
                            ),
                            "subject_args": {
                                "name": trigger.name,
                                "reg": ac.registration,
                            },
                            "notification_title_key": _l(
                                "Maintenance due soon: %(name)s"
                            ),
                            "notification_title_args": {"name": trigger.name},
                            "notification_message_key": _l(
                                "%(name)s on %(reg)s is coming due."
                            ),
                            "notification_message_args": {
                                "name": trigger.name,
                                "reg": ac.registration,
                            },
                            "details": [
                                (_l("Aircraft"), ac.registration),
                                (_l("Item"), trigger.name),
                            ],
                        },
                        subject_ref=f"trigger:{trigger.id}",
                    )


def _check_insurance(app: Any) -> None:
    from documents.routes import (  # pyright: ignore[reportMissingImports]
        effective_coverage_until,
    )
    from flask_babel import (  # pyright: ignore[reportMissingImports]
        lazy_gettext as _l,
    )
    from flask_babel import (
        lazy_ngettext as _ln,
    )
    from models import (  # pyright: ignore[reportMissingImports]
        Aircraft,
        DocType,
        Tenant,
    )
    from models import NotificationType as NT

    today = hangar_today()
    for tenant in Tenant.query.filter_by(is_active=True).all():
        for ac in Aircraft.query.filter_by(tenant_id=tenant.id, archived_at=None).all():
            if ac.insurance_expiry is None:
                continue
            # A renewal already on file (e.g. next quarter's cert uploaded a
            # month ahead) can push real coverage well past this document's
            # own expiry -- warn about the actual end of unbroken coverage,
            # not this one document, or a renewal already secured triggers
            # a false alarm every time (see the docstring on
            # effective_coverage_until for the gap-detection rules).
            # Falls back to the cached field itself when there's no backing
            # Document to walk (e.g. dev/demo seed data, which sets this
            # field directly) -- same behaviour as before this chain check
            # existed, for that case.
            covered_until = (
                effective_coverage_until(ac.id, DocType.INSURANCE_CERT)
                or ac.insurance_expiry
            )
            days_left = (covered_until - today).days
            # Use system default threshold; recipient-level override applied in dispatch()
            threshold = (
                NT.SYSTEM_DEFAULTS[NT.INSURANCE_EXPIRING]["threshold_days"] or 30
            )
            if 0 <= days_left <= threshold:
                _dispatch_in_context(
                    NT.INSURANCE_EXPIRING,
                    tenant.id,
                    {
                        "subject_key": _ln(
                            "Insurance expiring in one day: %(reg)s",
                            "Insurance expiring in %(days)s days: %(reg)s",
                            days_left,
                            days=days_left,
                            reg=ac.registration,
                        ),
                        "subject_args": {},
                        "notification_title_key": _l(
                            "Insurance expiring soon: %(reg)s"
                        ),
                        "notification_title_args": {"reg": ac.registration},
                        "notification_message_key": _ln(
                            "The insurance for %(reg)s expires on %(date)s (one day remaining).",
                            "The insurance for %(reg)s expires on %(date)s (%(days)s days remaining).",
                            days_left,
                            reg=ac.registration,
                            date=covered_until.isoformat(),
                            days=days_left,
                        ),
                        "notification_message_args": {},
                        "details": [
                            (_l("Aircraft"), ac.registration),
                            (_l("Expires"), covered_until.isoformat()),
                            (_l("Days left"), str(days_left)),
                        ],
                        "expiry_value": covered_until.isoformat(),
                    },
                    subject_ref=f"aircraft:{ac.id}",
                )


def _check_arc(app: Any) -> None:
    from documents.routes import (  # pyright: ignore[reportMissingImports]
        effective_coverage_until,
    )
    from flask_babel import (  # pyright: ignore[reportMissingImports]
        lazy_gettext as _l,
    )
    from flask_babel import (
        lazy_ngettext as _ln,
    )
    from models import (  # pyright: ignore[reportMissingImports]
        Aircraft,
        DocType,
        Tenant,
    )
    from models import NotificationType as NT

    today = hangar_today()
    for tenant in Tenant.query.filter_by(is_active=True).all():
        for ac in Aircraft.query.filter_by(tenant_id=tenant.id, archived_at=None).all():
            if ac.arc_expiry is None:
                continue
            # See the matching comment in _check_insurance -- a renewal
            # already on file can push real coverage well past this
            # document's own expiry, and the fallback covers the same
            # no-backing-Document case (e.g. dev/demo seed data).
            covered_until = (
                effective_coverage_until(ac.id, DocType.ARC) or ac.arc_expiry
            )
            days_left = (covered_until - today).days
            # Use system default threshold; recipient-level override applied in dispatch()
            threshold = NT.SYSTEM_DEFAULTS[NT.ARC_EXPIRY]["threshold_days"] or 60
            if 0 <= days_left <= threshold:
                _dispatch_in_context(
                    NT.ARC_EXPIRY,
                    tenant.id,
                    {
                        "subject_key": _ln(
                            "ARC expiring in one day: %(reg)s",
                            "ARC expiring in %(days)s days: %(reg)s",
                            days_left,
                            days=days_left,
                            reg=ac.registration,
                        ),
                        "subject_args": {},
                        "notification_title_key": _l("ARC expiring soon: %(reg)s"),
                        "notification_title_args": {"reg": ac.registration},
                        "notification_message_key": _ln(
                            "The ARC for %(reg)s expires on %(date)s (one day remaining).",
                            "The ARC for %(reg)s expires on %(date)s (%(days)s days remaining).",
                            days_left,
                            reg=ac.registration,
                            date=covered_until.isoformat(),
                            days=days_left,
                        ),
                        "notification_message_args": {},
                        "details": [
                            (_l("Aircraft"), ac.registration),
                            (_l("Expires"), covered_until.isoformat()),
                            (_l("Days left"), str(days_left)),
                        ],
                        "expiry_value": covered_until.isoformat(),
                    },
                    subject_ref=f"aircraft:{ac.id}",
                )


def _check_medical_and_sep(app: Any) -> None:
    from flask_babel import (  # pyright: ignore[reportMissingImports]
        lazy_gettext as _l,
    )
    from flask_babel import (
        lazy_ngettext as _ln,
    )
    from models import NotificationType as NT  # pyright: ignore[reportMissingImports]
    from models import PilotProfile, User, db

    from services.document_lifecycle import (  # pyright: ignore[reportMissingImports]
        medical_covered_until,
    )

    today = hangar_today()
    for profile in PilotProfile.query.all():
        user = db.session.get(User, profile.user_id)
        if user is None or not user.is_active:
            continue
        from services.auth_sessions import login_membership

        tu = login_membership(user)
        if tu is None:
            continue

        # Two translatable forms per item (not a mechanical .lower() of the
        # capitalized one) -- lowercasing a translated string isn't a safe
        # general i18n operation (case rules and even correct wording can
        # differ by language), so each form is its own msgid.
        for notif_type, expiry, label, label_lower in [
            (
                NT.MEDICAL_EXPIRING,
                # Through a renewal already on file: no reminder while the
                # next medical certificate is uploaded and starts in time.
                medical_covered_until(profile),
                _l("Medical certificate"),
                _l("medical certificate"),
            ),
            (
                NT.SEP_RATING_EXPIRING,
                profile.sep_expiry,
                # Same msgid as the dashboard's SEP section label
                # (app/templates/dashboard.html) -- same concept, not a
                # coincidental duplicate.
                _l("SEP endorsement"),
                _l("SEP endorsement"),
            ),
        ]:
            if expiry is None:
                continue
            days_left = (expiry - today).days
            threshold = NT.SYSTEM_DEFAULTS[notif_type]["threshold_days"] or 60
            if 0 <= days_left <= threshold:
                _dispatch_in_context(
                    notif_type,
                    tu.tenant_id,
                    {
                        "subject_key": _ln(
                            "%(label)s expiring in one day",
                            "%(label)s expiring in %(days)s days",
                            days_left,
                            label=label,
                            days=days_left,
                        ),
                        "subject_args": {},
                        "notification_title_key": _l("%(label)s expiring soon"),
                        "notification_title_args": {"label": label},
                        "notification_message_key": _ln(
                            "Your %(label_lower)s expires on %(date)s (one day remaining).",
                            "Your %(label_lower)s expires on %(date)s (%(days)s days remaining).",
                            days_left,
                            label_lower=label_lower,
                            date=expiry.isoformat(),
                            days=days_left,
                        ),
                        "notification_message_args": {},
                        "details": [
                            (_l("Expires"), expiry.isoformat()),
                            (_l("Days left"), str(days_left)),
                        ],
                        "expiry_value": expiry.isoformat(),
                    },
                    target_user_ids=[user.id],
                    subject_ref=f"pilot:{profile.id}",
                )


def _check_documents(app: Any) -> None:
    from documents.routes import (  # pyright: ignore[reportMissingImports]
        _EXPIRY_DRIVING_DOC_TYPES,
    )
    from flask_babel import (  # pyright: ignore[reportMissingImports]
        lazy_gettext as _l,
    )
    from flask_babel import (
        lazy_ngettext as _ln,
    )
    from models import (  # pyright: ignore[reportMissingImports]
        Aircraft,
        Document,
        Tenant,
    )
    from models import NotificationType as NT

    today = hangar_today()
    threshold = NT.SYSTEM_DEFAULTS[NT.DOCUMENT_EXPIRING]["threshold_days"] or 30
    for tenant in Tenant.query.filter_by(is_active=True).all():
        for ac in Aircraft.query.filter_by(tenant_id=tenant.id, archived_at=None).all():
            for doc in Document.query.filter_by(aircraft_id=ac.id).all():
                if doc.valid_until is None:
                    continue
                # ARC/Insurance documents already drive their own dedicated
                # check (_check_arc / _check_insurance) off the synced
                # Aircraft.arc_expiry/insurance_expiry cache fields -- skip
                # them here to avoid sending two separate emails for the
                # same underlying deadline.
                if doc.doc_type in _EXPIRY_DRIVING_DOC_TYPES:
                    continue
                days_left = (doc.valid_until - today).days
                if 0 <= days_left <= threshold:
                    title = doc.title or doc.original_filename
                    _dispatch_in_context(
                        NT.DOCUMENT_EXPIRING,
                        tenant.id,
                        {
                            "subject_key": _ln(
                                "Document expiring in one day: %(title)s",
                                "Document expiring in %(days)s days: %(title)s",
                                days_left,
                                days=days_left,
                                title=title,
                            ),
                            "subject_args": {},
                            "notification_title_key": _l(
                                "Document expiring soon: %(title)s"
                            ),
                            "notification_title_args": {"title": title},
                            "notification_message_key": _ln(
                                "'%(title)s' on %(reg)s expires on %(date)s (one day remaining).",
                                "'%(title)s' on %(reg)s expires on %(date)s (%(days)s days remaining).",
                                days_left,
                                title=title,
                                reg=ac.registration,
                                date=doc.valid_until.isoformat(),
                                days=days_left,
                            ),
                            "notification_message_args": {},
                            "details": [
                                (_l("Aircraft"), ac.registration),
                                (_l("Document"), title),
                                (_l("Expires"), doc.valid_until.isoformat()),
                            ],
                            "expiry_value": doc.valid_until.isoformat(),
                        },
                        subject_ref=f"document:{doc.id}",
                    )


def _check_airworthiness_reviews(app: Any) -> None:
    from flask_babel import (  # pyright: ignore[reportMissingImports]
        lazy_gettext as _l,
    )
    from flask_babel import (
        lazy_ngettext as _ln,
    )
    from models import (  # pyright: ignore[reportMissingImports]
        Aircraft,
        AirworthinessDocumentStatus,
        Tenant,
    )
    from models import (
        NotificationType as NT,
    )

    today = hangar_today()
    threshold = NT.SYSTEM_DEFAULTS[NT.AIRWORTHINESS_REVIEW_DUE]["threshold_days"] or 30
    for tenant in Tenant.query.filter_by(is_active=True).all():
        for ac in Aircraft.query.filter_by(tenant_id=tenant.id, archived_at=None).all():
            for status_row in AirworthinessDocumentStatus.query.filter_by(
                aircraft_id=ac.id
            ).all():
                if status_row.next_review_date is None:
                    continue
                days_left = (status_row.next_review_date - today).days
                if 0 <= days_left <= threshold:
                    doc = status_row.document
                    ref = doc.reference if doc else _l("unknown")
                    _dispatch_in_context(
                        NT.AIRWORTHINESS_REVIEW_DUE,
                        tenant.id,
                        {
                            "subject_key": _ln(
                                "Airworthiness review due in one day: %(ref)s on %(reg)s",
                                "Airworthiness review due in %(days)s days: %(ref)s on %(reg)s",
                                days_left,
                                days=days_left,
                                ref=ref,
                                reg=ac.registration,
                            ),
                            "subject_args": {},
                            "notification_title_key": _l(
                                "Airworthiness review due: %(ref)s"
                            ),
                            "notification_title_args": {"ref": ref},
                            "notification_message_key": _ln(
                                "Document %(ref)s on %(reg)s requires review by %(date)s (one day).",
                                "Document %(ref)s on %(reg)s requires review by %(date)s (%(days)s days).",
                                days_left,
                                ref=ref,
                                reg=ac.registration,
                                date=status_row.next_review_date.isoformat(),
                                days=days_left,
                            ),
                            "notification_message_args": {},
                            "details": [
                                (_l("Aircraft"), ac.registration),
                                (_l("Document"), ref),
                                (_l("Due"), status_row.next_review_date.isoformat()),
                            ],
                            "expiry_value": status_row.next_review_date.isoformat(),
                        },
                        subject_ref=f"airworthiness_status:{status_row.id}",
                    )


def _check_renter_authorizations(app: Any) -> None:
    """One digest notification per tenant listing every renter authorization
    whose expires_on or medical_valid_until falls within the threshold —
    not one email per authorization (has_content guard: nothing to report
    means no dispatch call at all)."""
    from flask_babel import (  # pyright: ignore[reportMissingImports]
        lazy_gettext as _l,
    )
    from flask_babel import (
        lazy_ngettext as _ln,
    )
    from models import (  # pyright: ignore[reportMissingImports]
        NotificationType as NT,
    )
    from models import (
        RenterAuthorization,
        Tenant,
    )

    today = hangar_today()
    threshold = (
        NT.SYSTEM_DEFAULTS[NT.RENTER_AUTHORIZATION_EXPIRY]["threshold_days"] or 30
    )
    for tenant in Tenant.query.filter_by(is_active=True).all():
        rows: list[tuple[Any, str, date]] = []
        for auth in RenterAuthorization.query.filter_by(
            tenant_id=tenant.id, revoked_at=None
        ).all():
            for label, expiry in (
                ("authorization", auth.expires_on),
                ("medical", auth.medical_valid_until),
            ):
                if expiry is None:
                    continue
                days_left = (expiry - today).days
                if 0 <= days_left <= threshold:
                    rows.append((auth, label, expiry))

        if not rows:  # has_content guard — nothing soon-expiring, no email
            continue

        # Internal loop markers ("authorization"/"medical") are looked up
        # against a translated-label map rather than displayed directly --
        # embedding a lazy string in an f-string would force it to resolve
        # immediately in whatever locale is active at check-time, not the
        # eventual recipient's, so the translated value is built with _l()
        # instead and stays lazy until Jinja renders it per-recipient.
        # "medical certificate" here is deliberately the same msgid as the
        # pilot's-own-medical label in _check_medical_and_sep (label_lower)
        # -- same real-world concept (medical certificate validity), same
        # translation, not a coincidence to be flagged.
        _label_text = {
            "authorization": _l("authorization"),
            "medical": _l("medical certificate"),
        }
        details = []
        for auth, label, expiry in rows:
            renter_name = (
                auth.renter_user.display_name if auth.renter_user else _l("unknown")
            )
            details.append(
                (
                    renter_name,
                    _l(
                        "%(label)s expires %(date)s",
                        label=_label_text[label],
                        date=expiry.isoformat(),
                    ),
                )
            )

        # Two independent countable quantities in one sentence (item count and
        # day count) — ngettext only picks one plural form per call, so each
        # is pluralized separately (as its own fully-resolved lazy fragment)
        # and dropped into an outer, non-plural template.
        item_count_phrase = _ln(
            "One renter authorization",
            "%(n)s renter authorizations",
            len(rows),
            n=len(rows),
        )
        day_count_phrase = _ln(
            "one day",
            "%(n)s days",
            threshold,
            n=threshold,
        )
        _dispatch_in_context(
            NT.RENTER_AUTHORIZATION_EXPIRY,
            tenant.id,
            {
                "subject_key": _ln(
                    "One renter authorization expiring soon",
                    "%(n)s renter authorizations expiring soon",
                    len(rows),
                    n=len(rows),
                ),
                "subject_args": {},
                "notification_title_key": _l("Renter authorizations expiring soon"),
                "notification_title_args": {},
                "notification_message_key": _l(
                    "%(items)s or medical validity dates expire within %(days)s."
                ),
                "notification_message_args": {
                    "items": item_count_phrase,
                    "days": day_count_phrase,
                },
                "details": details,
            },
            subject_ref=f"tenant:{tenant.id}",
        )


def _check_personal_minimums_recency(app: Any) -> None:
    """One notification per pilot listing every personal-minimums recency
    item they have exceeded (has_content guard: no breaches, no dispatch).
    Only pilots with an active revision and at least one tagged, breached
    item are considered."""
    from flask_babel import (  # pyright: ignore[reportMissingImports]
        lazy_gettext as _l,
    )
    from flask_babel import (
        lazy_ngettext as _ln,
    )
    from models import (  # pyright: ignore[reportMissingImports]
        NotificationType as NT,
    )
    from models import (
        PersonalMinimumsRevision,
        PersonalMinimumsStatus,
        User,
        db,
    )
    from pilots.personal_minimums import (
        recency_breaches,  # pyright: ignore[reportMissingImports]
    )

    for revision in PersonalMinimumsRevision.query.filter_by(
        status=PersonalMinimumsStatus.ACTIVE
    ).all():
        user = db.session.get(User, revision.user_id)
        if user is None or not user.is_active:
            continue
        from services.auth_sessions import login_membership

        tu = login_membership(user)
        if tu is None:
            continue

        breaches = recency_breaches(revision, user.id)
        if not breaches:  # has_content guard
            continue

        # Same phrasing (and translations) as the identical breach data
        # shown in app/templates/pilots/logbook.html.
        details = []
        for b in breaches:
            if b["days_since"] is None:
                days_txt = _l(
                    "no matching flight on record yet (comfort zone: %(threshold)s days).",
                    threshold=b["threshold"],
                )
            else:
                days_txt = _l(
                    "%(days)s days since your last matching flight (comfort zone: %(threshold)s days).",
                    days=b["days_since"],
                    threshold=b["threshold"],
                )
            details.append((b["item"].label, days_txt))

        _dispatch_in_context(
            NT.PERSONAL_MINIMUMS_RECENCY,
            tu.tenant_id,
            {
                "subject_key": _ln(
                    "Personal minimums: one recency threshold exceeded",
                    "Personal minimums: %(n)s recency thresholds exceeded",
                    len(breaches),
                    n=len(breaches),
                ),
                "subject_args": {},
                "notification_title_key": _l("Personal minimums recency reminder"),
                "notification_title_args": {},
                "notification_message_key": _ln(
                    "You have exceeded one recency threshold in your "
                    "personal minimums.",
                    "You have exceeded %(n)s recency thresholds in your "
                    "personal minimums.",
                    len(breaches),
                    n=len(breaches),
                ),
                "notification_message_args": {},
                "details": details,
            },
            target_user_ids=[user.id],
            subject_ref=f"user:{user.id}",
        )


# An open question on the airworthiness tracker counts as stale in the
# weekly digest once its status row has gone this long without a change.
STALE_QUESTION_DAYS = 30


def _arc_threshold_days(tenant_id: int) -> int:
    """The hangar's ARC expiry warning period: its own default when an
    administrator set one, else the system default."""
    from models import (  # pyright: ignore[reportMissingImports]
        NotificationType as NT,
    )
    from models import TenantNotificationDefault

    row = TenantNotificationDefault.query.filter_by(
        tenant_id=tenant_id, notification_type=NT.ARC_EXPIRY
    ).first()
    if row is not None and row.threshold_days is not None:
        return int(row.threshold_days)
    return int(NT.SYSTEM_DEFAULTS[NT.ARC_EXPIRY]["threshold_days"] or 60)


def _check_airworthiness_digest(app: Any, today: date | None = None) -> None:
    """Weekly (Mondays only) summary per hangar of what still needs doing on
    the airworthiness side: items pending review or deferred, ARCs expiring
    within the warning period (or already expired), and open questions with
    no update for STALE_QUESTION_DAYS. One email per hangar to its owners
    and maintenance people; nothing to report means no email. The send log
    (subject_ref + sent_date) keeps a second run on the same Monday from
    sending it again."""
    from datetime import timedelta

    from documents.routes import (  # pyright: ignore[reportMissingImports]
        effective_coverage_until,
    )
    from flask_babel import (  # pyright: ignore[reportMissingImports]
        lazy_gettext as _l,
    )
    from flask_babel import (
        lazy_ngettext as _ln,
    )
    from models import (  # pyright: ignore[reportMissingImports]
        Aircraft,
        AirworthinessDocStatus,
        AirworthinessDocumentStatus,
        DocType,
        Tenant,
    )
    from models import NotificationType as NT

    today = today or hangar_today()
    if today.weekday() != 0:  # Mondays only
        return
    stale_before = today - timedelta(days=STALE_QUESTION_DAYS)

    for tenant in Tenant.query.filter_by(is_active=True).all():
        arc_threshold = _arc_threshold_days(tenant.id)
        details: list[tuple[Any, Any]] = []
        total = 0
        for ac in (
            Aircraft.query.filter_by(tenant_id=tenant.id, archived_at=None)
            .order_by(Aircraft.registration)
            .all()
        ):
            if ac.arc_expiry is not None:
                # Same coverage rule as _check_arc: a renewal on file counts.
                covered_until = (
                    effective_coverage_until(ac.id, DocType.ARC) or ac.arc_expiry
                )
                days_left = (covered_until - today).days
                if days_left < 0:
                    details.append(
                        (
                            ac.registration,
                            _l(
                                "ARC expired on %(date)s",
                                date=covered_until.isoformat(),
                            ),
                        )
                    )
                    total += 1
                elif days_left <= arc_threshold:
                    details.append(
                        (
                            ac.registration,
                            _ln(
                                "ARC expires on %(date)s (one day remaining)",
                                "ARC expires on %(date)s (%(days)s days remaining)",
                                days_left,
                                date=covered_until.isoformat(),
                                days=days_left,
                            ),
                        )
                    )
                    total += 1

            pending = deferred = 0
            questions = []
            for row in AirworthinessDocumentStatus.query.filter_by(
                aircraft_id=ac.id
            ).all():
                if row.status == AirworthinessDocStatus.PENDING_REVIEW:
                    pending += 1
                elif row.status == AirworthinessDocStatus.DEFERRED:
                    deferred += 1
                elif (
                    row.status == AirworthinessDocStatus.QUESTION
                    and row.updated_at.date() <= stale_before
                ):
                    questions.append(row)
            if pending:
                details.append(
                    (
                        ac.registration,
                        _ln(
                            "One item pending review",
                            "%(n)s items pending review",
                            pending,
                            n=pending,
                        ),
                    )
                )
            if deferred:
                details.append(
                    (
                        ac.registration,
                        _ln(
                            "One deferred item",
                            "%(n)s deferred items",
                            deferred,
                            n=deferred,
                        ),
                    )
                )
            for row in questions:
                details.append(
                    (
                        ac.registration,
                        _l(
                            "Open question on %(ref)s, no update since %(date)s",
                            ref=row.document.reference,
                            date=row.updated_at.date().isoformat(),
                        ),
                    )
                )
            total += pending + deferred + len(questions)

        if not details:  # has_content guard — nothing to report, no email
            continue

        _dispatch_in_context(
            NT.AIRWORTHINESS_DIGEST,
            tenant.id,
            {
                "subject_key": _ln(
                    "Weekly airworthiness digest: one item needs attention",
                    "Weekly airworthiness digest: %(n)s items need attention",
                    total,
                    n=total,
                ),
                "subject_args": {},
                "notification_title_key": _l("Weekly airworthiness digest"),
                "notification_title_args": {},
                "notification_message_key": _l(
                    "These airworthiness items across the hangar's aircraft "
                    "still need attention: items pending review or deferred, "
                    "ARCs expiring within %(days)s, and open questions "
                    "without an update for %(stale)s or more."
                ),
                # Same day-count fragments as the renter-authorization digest.
                "notification_message_args": {
                    "days": _ln(
                        "one day", "%(n)s days", arc_threshold, n=arc_threshold
                    ),
                    "stale": _ln(
                        "one day",
                        "%(n)s days",
                        STALE_QUESTION_DAYS,
                        n=STALE_QUESTION_DAYS,
                    ),
                },
                "details": details,
            },
            subject_ref=f"tenant:{tenant.id}",
        )


_DIGEST_SEEN_PREFIX = "data_checks:digested:"


def _finding_id(finding: Any) -> str:
    """A short id for an open finding: its flight and key (a finding whose
    GPS value changes is a new one, as for a dismissal)."""
    import hashlib

    return hashlib.sha256(f"{finding.flight_id}:{finding.key}".encode()).hexdigest()[
        :16
    ]


def _check_data_checks_digest(today: date | None = None) -> None:
    """Weekly (Mondays only) e-mail per hangar to its owners and admins
    when the data checks (services.data_checks, refreshed just before by
    the daily run) found differences that weren't open at the previous
    digest: how many, per aircraft and kind. Nothing new, no e-mail: a
    finding left open isn't sent again every week. The findings sent are
    remembered in an AppSetting per hangar, only once the digest went out
    (_dispatch_now returned True; nobody to send it to counts too, so the
    findings don't pile up for a hangar without owners or with the digest
    turned off). After a failed send (mail server down, e-mail not
    configured) they stay new, so the next run tries again: a same-day
    rerun only to those it didn't reach (the per-day send log), the next
    Monday to everyone, with what was found since."""
    import json

    from flask_babel import (  # pyright: ignore[reportMissingImports]
        lazy_gettext as _l,
    )
    from flask_babel import (
        lazy_ngettext as _ln,
    )
    from models import AppSetting, Tenant, db  # pyright: ignore[reportMissingImports]
    from models import NotificationType as NT

    from services.data_checks import (  # pyright: ignore[reportMissingImports]
        cached_open_findings,
        category_labels,
    )

    today = today or hangar_today()
    if today.weekday() != 0:  # Mondays only
        return
    labels = category_labels()
    for tenant in Tenant.query.filter_by(is_active=True).all():
        groups, _stale = cached_open_findings(tenant.id)
        setting = db.session.get(AppSetting, f"{_DIGEST_SEEN_PREFIX}{tenant.id}")
        seen = set(json.loads(setting.value)) if setting and setting.value else set()
        current = {_finding_id(f) for _ac, group in groups for f in group}
        new_ids = current - seen
        if not new_ids:
            _remember_digested(tenant.id, current)
            continue
        details: list[tuple[Any, Any]] = []
        for ac, group in groups:
            counts: dict[str, int] = {}
            for f in group:
                if _finding_id(f) in new_ids:
                    counts[f.kind] = counts.get(f.kind, 0) + 1
            for kind, n in counts.items():
                details.append(
                    (
                        ac.registration,
                        _ln(
                            "%(kind)s: one new",
                            "%(kind)s: %(n)s new",
                            n,
                            kind=labels.get(kind, kind),
                            n=n,
                        ),
                    )
                )
        total = len(new_ids)
        delivered = _dispatch_in_context(
            NT.DATA_CHECKS_DIGEST,
            tenant.id,
            {
                "subject_key": _ln(
                    "Data checks: one new difference to review",
                    "Data checks: %(n)s new differences to review",
                    total,
                    n=total,
                ),
                "subject_args": {},
                "notification_title_key": _l("Weekly data checks digest"),
                "notification_title_args": {},
                "notification_message_key": _l(
                    "Since the last digest, the daily data checks found new "
                    "differences between logged flights and their GPS tracks "
                    "or counters. Review them under Configuration → Data "
                    "checks: use the GPS value, correct the logbook, or "
                    "dismiss them."
                ),
                "notification_message_args": {},
                "details": details,
            },
            subject_ref=f"tenant:{tenant.id}",
        )
        if delivered:
            _remember_digested(tenant.id, current)


def _remember_digested(tenant_id: int, finding_ids: set[str]) -> None:
    """Store the findings open at this digest (see _check_data_checks_digest)."""
    import json

    from models import AppSetting, db  # pyright: ignore[reportMissingImports]

    key = f"{_DIGEST_SEEN_PREFIX}{tenant_id}"
    setting = db.session.get(AppSetting, key)
    if setting is None:
        setting = AppSetting(key=key)
        db.session.add(setting)
    setting.value = json.dumps(sorted(finding_ids))
    db.session.commit()


def _dispatch_in_context(
    notification_type: str,
    tenant_id: int,
    email_context: dict[str, Any],
    target_user_ids: list[int] | None = None,
    subject_ref: str | None = None,
) -> bool:
    """Call dispatch() safely, logging any errors. Returns dispatch()'s
    result: False when it failed."""
    try:
        return dispatch(
            notification_type,
            tenant_id,
            email_context,
            target_user_ids,
            subject_ref=subject_ref,
        )
    except Exception as exc:  # noqa: BLE001 -- caller name says it: dispatch safely, never raise
        log.error(
            "Error dispatching notification for tenant %d: %s",
            tenant_id,
            type(exc).__name__,
        )
        return False


# ── Welcome email ──────────────────────────────────────────────────────────────


def _try_welcome_lock(db: Any) -> bool:
    """Return False if another gunicorn worker already holds the startup lock."""
    if db.engine.dialect.name != "postgresql":
        return True
    from sqlalchemy import text as _text  # pyright: ignore[reportMissingImports]

    return bool(
        db.session.execute(
            _text("SELECT pg_try_advisory_xact_lock(7283910456)")
        ).scalar()
    )


def send_welcome_email_if_needed(app: Any) -> None:
    """Send one-time welcome email to the instance owner. Called at startup."""
    try:
        with app.app_context():
            import os

            from models import (  # pyright: ignore[reportMissingImports]
                AppSetting,
                User,
                db,
            )

            from services.email_service import (  # pyright: ignore[reportMissingImports]
                send_email,
            )

            if db.session.get(AppSetting, "welcome_email_sent"):
                return
            if not os.environ.get("OPENHANGAR_SMTP_HOST", "").strip():
                return

            # Guard against all gunicorn workers racing at startup.
            if not _try_welcome_lock(db):
                return

            # Re-check after acquiring the lock: another worker may have
            # finished sending while we were waiting to acquire it.
            db.session.expire_all()
            if db.session.get(AppSetting, "welcome_email_sent"):
                return

            owner = (
                User.query.filter_by(is_instance_admin=True).order_by(User.id).first()
            )
            if not owner:
                return

            from flask import render_template  # pyright: ignore[reportMissingImports]
            from flask_babel import (  # pyright: ignore[reportMissingImports]
                force_locale,
                gettext,
            )

            locale = owner.language or "en"
            instance_url = os.environ.get("OPENHANGAR_INSTANCE_URL", "").strip() or None
            with force_locale(locale):
                subject = gettext("Welcome to your OpenHangar instance")
                greeting = gettext("Hello %(name)s,") % {"name": owner.display_name}
                body_text = gettext(
                    "Welcome to OpenHangar! Your instance is set up and email"
                    " delivery is working.\n\n"
                    "You can configure notification preferences for all users"
                    " under Configuration → Email Notifications.\n\n"
                    "Fly safely!\n\nThe OpenHangar team"
                )
                text_body = greeting + "\n\n" + body_text
                body_html = render_template(
                    "email/notif/welcome.html",
                    owner=owner,
                    repo_url=_REPO_URL,
                    subject=subject,
                    instance_url=instance_url,
                )
                html_body = render_template(
                    "email/base_email.html",
                    body=body_html,
                    subject=subject,
                    repo_url=_REPO_URL,
                    instance_url=instance_url,
                )

            send_email(
                to=owner.email,
                subject=subject,
                text_body=text_body,
                html_body=html_body,
                locale=owner.language or "en",
            )

            db.session.add(AppSetting(key="welcome_email_sent", value="true"))
            db.session.commit()
            log.info("Welcome email sent to %s", owner.email)
    except Exception as exc:  # noqa: BLE001 -- best-effort, explicitly will not retry
        log.error("Failed to send welcome email (will not retry): %s", exc)
