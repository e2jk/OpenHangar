"""Weekly airworthiness digest email (NotificationType.AIRWORTHINESS_DIGEST):
Monday-only, one email per hangar to owners and maintenance people, nothing
sent when there is nothing to report, once per Monday, opt-in."""

from datetime import UTC, date, datetime, timedelta
from unittest.mock import patch

import pw_hash as _pw_hash  # pyright: ignore[reportMissingImports]
from models import (  # pyright: ignore[reportMissingImports]
    Aircraft,
    AirworthinessDocStatus,
    AirworthinessDocument,
    AirworthinessDocumentStatus,
    NotificationPreference,
    NotificationSendLog,
    NotificationType,
    Role,
    Tenant,
    TenantNotificationDefault,
    TenantUser,
    User,
    db,
)

NT = NotificationType
TODAY = date.today()
MONDAY = TODAY - timedelta(days=TODAY.weekday())
TUESDAY = MONDAY + timedelta(days=1)


def _make_tenant(app, name="Digest Hangar"):
    with app.app_context():
        t = Tenant(name=name)
        db.session.add(t)
        db.session.commit()
        return t.id


def _add_member(app, tenant_id, email, role=Role.OWNER, opt_in=True, **flags):
    with app.app_context():
        u = User(email=email, password_hash=_pw_hash.hash("pw"), is_active=True)
        db.session.add(u)
        db.session.flush()
        db.session.add(
            TenantUser(user_id=u.id, tenant_id=tenant_id, role=role, **flags)
        )
        if opt_in:
            db.session.add(
                NotificationPreference(
                    user_id=u.id,
                    tenant_id=tenant_id,
                    notification_type=NT.AIRWORTHINESS_DIGEST,
                    enabled=True,
                )
            )
        db.session.commit()
        return u.id


def _make_aircraft(app, tenant_id, registration, arc_expiry=None, archived=False):
    with app.app_context():
        ac = Aircraft(
            tenant_id=tenant_id,
            registration=registration,
            make="Cessna",
            model="172",
            arc_expiry=arc_expiry,
            archived_at=datetime.now(UTC) if archived else None,
        )
        db.session.add(ac)
        db.session.commit()
        return ac.id


def _add_status(app, aircraft_id, reference, status, updated_days_ago=0):
    with app.app_context():
        doc = AirworthinessDocument(doc_type="AD", reference=reference)
        db.session.add(doc)
        db.session.flush()
        db.session.add(
            AirworthinessDocumentStatus(
                aircraft_id=aircraft_id,
                document_id=doc.id,
                status=status,
                updated_at=datetime.now(UTC) - timedelta(days=updated_days_ago),
            )
        )
        db.session.commit()


def _run_mocked(app, today=MONDAY):
    """Run the check with dispatch() mocked; return its calls."""
    with app.app_context(), patch("services.notification_service.dispatch") as m:
        from services.notification_service import (
            _check_airworthiness_digest,  # pyright: ignore[reportMissingImports]
        )

        _check_airworthiness_digest(app, today=today)
        return m.call_args_list


def _rendered_details(app, call):
    with app.app_context():
        return [(str(label), str(value)) for label, value in call.args[2]["details"]]


class TestDigestType:
    def test_registered_off_by_default_for_owners_and_maintenance(self):
        assert NT.AIRWORTHINESS_DIGEST in NT.ALL
        assert NT.SYSTEM_DEFAULTS[NT.AIRWORTHINESS_DIGEST]["enabled"] is False
        assert NT.REQUIRED_CAPS[NT.AIRWORTHINESS_DIGEST] == ["is_owner", "is_maint"]
        assert NT.AIRWORTHINESS_DIGEST not in NT.HAS_THRESHOLD

    def test_listed_on_owner_preferences_page(self, app, client):
        tid = _make_tenant(app)
        uid = _add_member(app, tid, "owner@digest-ui.com")
        with client.session_transaction() as sess:
            sess["user_id"] = uid
        html = client.get("/config/notifications/").get_data(as_text=True)
        assert "Weekly airworthiness digest" in html
        assert "Every Monday, one summary" in html


class TestDigestContent:
    def test_only_on_mondays(self, app):
        tid = _make_tenant(app)
        ac = _make_aircraft(app, tid, "OO-DGA")
        _add_status(app, ac, "AD 2026-0001", AirworthinessDocStatus.PENDING_REVIEW)
        assert _run_mocked(app, today=TUESDAY) == []
        assert len(_run_mocked(app, today=MONDAY)) == 1

    def test_defaults_to_today(self, app):
        tid = _make_tenant(app)
        ac = _make_aircraft(app, tid, "OO-DGT")
        _add_status(app, ac, "AD 2026-0009", AirworthinessDocStatus.PENDING_REVIEW)
        with (
            app.app_context(),
            patch("services.notification_service.dispatch") as m,
            patch("services.notification_service.date") as fake_date,
        ):
            fake_date.today.return_value = TUESDAY
            from services.notification_service import (
                _check_airworthiness_digest,  # pyright: ignore[reportMissingImports]
            )

            _check_airworthiness_digest(app)
            assert not m.called

    def test_nothing_to_report_sends_nothing(self, app):
        tid = _make_tenant(app)
        ac = _make_aircraft(app, tid, "OO-DGB", arc_expiry=MONDAY + timedelta(days=300))
        _add_status(app, ac, "AD 2026-0002", AirworthinessDocStatus.COMPLIED)
        _add_status(app, ac, "AD 2026-0003", AirworthinessDocStatus.NOT_APPLICABLE)
        # A question with recent activity is not stale yet.
        _add_status(app, ac, "AD 2026-0004", AirworthinessDocStatus.QUESTION, 3)
        assert _run_mocked(app) == []

    def test_lists_pending_deferred_arc_and_stale_questions(self, app):
        tid = _make_tenant(app)
        ac = _make_aircraft(app, tid, "OO-DGC", arc_expiry=MONDAY + timedelta(days=20))
        _add_status(app, ac, "AD 2026-0010", AirworthinessDocStatus.PENDING_REVIEW)
        _add_status(app, ac, "AD 2026-0011", AirworthinessDocStatus.PENDING_REVIEW)
        _add_status(app, ac, "SB 123", AirworthinessDocStatus.DEFERRED)
        _add_status(app, ac, "AD 2025-0099", AirworthinessDocStatus.QUESTION, 45)
        _add_status(app, ac, "AD 2026-0012", AirworthinessDocStatus.QUESTION, 2)
        other = _make_aircraft(app, tid, "OO-DGD")
        _add_status(app, other, "AD 2026-0013", AirworthinessDocStatus.PENDING_REVIEW)
        _add_status(app, other, "SB 7", AirworthinessDocStatus.DEFERRED)
        _add_status(app, other, "SB 8", AirworthinessDocStatus.DEFERRED)

        calls = _run_mocked(app)
        assert len(calls) == 1
        call = calls[0]
        assert call.args[0] == NT.AIRWORTHINESS_DIGEST
        assert call.args[1] == tid
        assert call.kwargs["subject_ref"] == f"tenant:{tid}"
        details = _rendered_details(app, call)
        stale_date = (datetime.now(UTC) - timedelta(days=45)).date().isoformat()
        assert details == [
            (
                "OO-DGC",
                f"ARC expires on {(MONDAY + timedelta(days=20)).isoformat()} (20 days remaining)",
            ),
            ("OO-DGC", "2 items pending review"),
            ("OO-DGC", "One deferred item"),
            ("OO-DGC", f"Open question on AD 2025-0099, no update since {stale_date}"),
            ("OO-DGD", "One item pending review"),
            ("OO-DGD", "2 deferred items"),
        ]
        with app.app_context():
            ctx = call.args[2]
            # ARC + 3 pending + 3 deferred + 1 stale question
            assert str(ctx["subject_key"]) == (
                "Weekly airworthiness digest: 8 items need attention"
            )
            message = str(ctx["notification_message_key"]) % {
                k: str(v) for k, v in ctx["notification_message_args"].items()
            }
            assert "ARCs expiring within 60 days" in message
            assert "without an update for 30 days or more" in message

    def test_arc_expired_and_one_day_left(self, app):
        tid = _make_tenant(app)
        _make_aircraft(app, tid, "OO-DGE", arc_expiry=MONDAY - timedelta(days=3))
        _make_aircraft(app, tid, "OO-DGF", arc_expiry=MONDAY + timedelta(days=1))
        calls = _run_mocked(app)
        assert _rendered_details(app, calls[0]) == [
            (
                "OO-DGE",
                f"ARC expired on {(MONDAY - timedelta(days=3)).isoformat()}",
            ),
            (
                "OO-DGF",
                f"ARC expires on {(MONDAY + timedelta(days=1)).isoformat()} (one day remaining)",
            ),
        ]
        with app.app_context():
            assert str(calls[0].args[2]["subject_key"]) == (
                "Weekly airworthiness digest: 2 items need attention"
            )

    def test_single_item_subject(self, app):
        tid = _make_tenant(app)
        ac = _make_aircraft(app, tid, "OO-DGS")
        _add_status(app, ac, "AD 2026-0050", AirworthinessDocStatus.DEFERRED)
        calls = _run_mocked(app)
        with app.app_context():
            assert str(calls[0].args[2]["subject_key"]) == (
                "Weekly airworthiness digest: one item needs attention"
            )

    def test_arc_horizon_follows_hangar_default(self, app):
        tid = _make_tenant(app)
        _make_aircraft(app, tid, "OO-DGG", arc_expiry=MONDAY + timedelta(days=50))
        assert len(_run_mocked(app)) == 1  # within the 60-day system default
        with app.app_context():
            db.session.add(
                TenantNotificationDefault(
                    tenant_id=tid,
                    notification_type=NT.ARC_EXPIRY,
                    enabled=True,
                    threshold_days=1,
                )
            )
            db.session.commit()
        assert _run_mocked(app) == []
        _make_aircraft(app, tid, "OO-DGH", arc_expiry=MONDAY + timedelta(days=1))
        calls = _run_mocked(app)
        with app.app_context():
            ctx = calls[0].args[2]
            message = str(ctx["notification_message_key"]) % {
                k: str(v) for k, v in ctx["notification_message_args"].items()
            }
            assert "ARCs expiring within one day" in message

    def test_scoped_per_hangar_and_skips_archived_aircraft(self, app):
        tid_a = _make_tenant(app, "Hangar A")
        tid_b = _make_tenant(app, "Hangar B")
        ac_a = _make_aircraft(app, tid_a, "OO-DGA1")
        _add_status(app, ac_a, "AD 1", AirworthinessDocStatus.PENDING_REVIEW)
        ac_b = _make_aircraft(app, tid_b, "OO-DGB1")
        _add_status(app, ac_b, "AD 2", AirworthinessDocStatus.DEFERRED)
        archived = _make_aircraft(app, tid_b, "OO-DGB2", archived=True)
        _add_status(app, archived, "AD 3", AirworthinessDocStatus.PENDING_REVIEW)

        calls = _run_mocked(app)
        by_tenant = {c.args[1]: _rendered_details(app, c) for c in calls}
        assert by_tenant == {
            tid_a: [("OO-DGA1", "One item pending review")],
            tid_b: [("OO-DGB1", "One deferred item")],
        }

    def test_run_daily_checks_calls_digest(self, app):
        with patch(
            "services.notification_service._check_airworthiness_digest"
        ) as mock_digest:
            from services.notification_service import (
                run_daily_checks,  # pyright: ignore[reportMissingImports]
            )

            run_daily_checks(app)
            assert mock_digest.called


class TestDigestDelivery:
    """Through the real dispatch(), with only the SMTP send mocked."""

    def _send(self, app):
        with (
            app.app_context(),
            patch("services.email_service.send_email") as mock_send,
        ):
            from services.notification_service import (
                _check_airworthiness_digest,  # pyright: ignore[reportMissingImports]
            )

            _check_airworthiness_digest(app, today=MONDAY)
            return mock_send.call_args_list

    def _hangar_with_item(self, app):
        tid = _make_tenant(app)
        ac = _make_aircraft(app, tid, "OO-DGM")
        _add_status(app, ac, "AD 2026-0100", AirworthinessDocStatus.PENDING_REVIEW)
        return tid

    def test_owners_and_maintenance_who_opted_in_get_it(self, app):
        tid = self._hangar_with_item(app)
        _add_member(app, tid, "owner@digest.com", Role.OWNER)
        _add_member(app, tid, "admin@digest.com", Role.ADMIN)
        _add_member(app, tid, "maint@digest.com", Role.MAINTENANCE)
        _add_member(app, tid, "pilot@digest.com", Role.PILOT)
        _add_member(app, tid, "viewer@digest.com", Role.VIEWER)
        sent = self._send(app)
        assert sorted(c.kwargs["to"] for c in sent) == [
            "admin@digest.com",
            "maint@digest.com",
            "owner@digest.com",
        ]
        mail = sent[0].kwargs
        assert mail["subject"] == (
            "Weekly airworthiness digest: one item needs attention"
        )
        assert "One item pending review" in mail["text_body"]
        assert "OO-DGM" in mail["html_body"]

    def test_off_by_default(self, app):
        tid = self._hangar_with_item(app)
        _add_member(app, tid, "owner@nodigest.com", Role.OWNER, opt_in=False)
        assert self._send(app) == []

    def test_opted_out_owner_gets_nothing(self, app):
        tid = self._hangar_with_item(app)
        uid = _add_member(app, tid, "owner@optout.com", Role.OWNER)
        with app.app_context():
            pref = NotificationPreference.query.filter_by(user_id=uid).one()
            pref.enabled = False
            db.session.commit()
        assert self._send(app) == []

    def test_second_run_same_monday_does_not_resend(self, app):
        tid = self._hangar_with_item(app)
        _add_member(app, tid, "owner@once.com", Role.OWNER)
        assert len(self._send(app)) == 1
        assert self._send(app) == []
        with app.app_context():
            assert (
                NotificationSendLog.query.filter_by(
                    notification_type=NT.AIRWORTHINESS_DIGEST,
                    subject_ref=f"tenant:{tid}",
                ).count()
                == 1
            )

    def test_other_hangar_members_get_nothing(self, app):
        tid = self._hangar_with_item(app)
        _add_member(app, tid, "owner@here.com", Role.OWNER)
        other = _make_tenant(app, "Quiet Hangar")
        _add_member(app, other, "owner@there.com", Role.OWNER)
        sent = self._send(app)
        assert [c.kwargs["to"] for c in sent] == ["owner@here.com"]
