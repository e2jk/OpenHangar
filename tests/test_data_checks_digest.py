"""Weekly data checks digest e-mail (NotificationType.DATA_CHECKS_DIGEST,
#763): Mondays only, to a hangar's owners and admins, only when the data
checks found differences that weren't open at the previous digest."""

from datetime import date, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pw_hash as _pw_hash  # pyright: ignore[reportMissingImports]
from models import (  # pyright: ignore[reportMissingImports]
    AppSetting,
    NotificationType,
    Role,
    Tenant,
    TenantUser,
    User,
    db,
)
from services import data_checks  # pyright: ignore[reportMissingImports]
from services import notification_service as ns  # pyright: ignore[reportMissingImports]

NT = NotificationType
TODAY = date.today()
MONDAY = TODAY - timedelta(days=TODAY.weekday())
TUESDAY = MONDAY + timedelta(days=1)


def _make_tenant(app, name="Checks Hangar"):
    with app.app_context():
        t = Tenant(name=name)
        db.session.add(t)
        db.session.commit()
        return t.id


def _add_member(app, tenant_id, email, role=Role.OWNER):
    with app.app_context():
        u = User(email=email, password_hash=_pw_hash.hash("pw"), is_active=True)
        db.session.add(u)
        db.session.flush()
        db.session.add(TenantUser(user_id=u.id, tenant_id=tenant_id, role=role))
        db.session.commit()
        return u.id


def _finding(flight_id, kind=data_checks.DEPARTURE, gps="EBAW"):
    return data_checks.Finding(
        flight_id=flight_id,
        aircraft_id=1,
        flight_date="2026-11-30",
        kind=kind,
        logged="EBGB",
        gps=gps,
        suggestion=gps,
    )


def _groups(*findings, registration="OO-DCK"):
    return [(SimpleNamespace(registration=registration), list(findings))]


def _run(app, groups, today=MONDAY, delivered=True):
    """Run the digest with these open findings and dispatch() mocked,
    returning `delivered`."""
    with (
        app.app_context(),
        patch.object(data_checks, "cached_open_findings", return_value=(groups, False)),
        patch.object(ns, "dispatch", return_value=delivered) as dispatch,
    ):
        ns._check_data_checks_digest(today=today)
        return dispatch.call_args_list


def _details(app, call):
    with app.app_context():
        return [(str(label), str(value)) for label, value in call.args[2]["details"]]


def test_registered_on_by_default_for_owners():
    assert NT.DATA_CHECKS_DIGEST in NT.ALL
    assert NT.SYSTEM_DEFAULTS[NT.DATA_CHECKS_DIGEST]["enabled"] is True
    assert NT.REQUIRED_CAPS[NT.DATA_CHECKS_DIGEST] == ["is_owner"]


def test_listed_on_owner_preferences_page(app, client):
    tid = _make_tenant(app)
    uid = _add_member(app, tid, "owner@checks-ui.com")
    with client.session_transaction() as sess:
        sess["user_id"] = uid
    html = client.get("/config/notifications/").get_data(as_text=True)
    assert "Weekly data checks digest" in html


def test_only_on_mondays(app):
    _make_tenant(app)
    assert _run(app, _groups(_finding(1)), today=TUESDAY) == []


def test_defaults_to_today(app):
    _make_tenant(app)
    with (
        app.app_context(),
        patch.object(ns, "date") as fake_date,
        patch.object(data_checks, "cached_open_findings", return_value=([], False)),
    ):
        fake_date.today.return_value = TUESDAY
        ns._check_data_checks_digest()
        fake_date.today.assert_called_once()


def test_new_findings_are_sent_once(app):
    tid = _make_tenant(app)
    groups = _groups(
        _finding(1),
        _finding(2),
        _finding(3, kind=data_checks.OVERLAP, gps="4"),
    )
    calls = _run(app, groups)
    assert len(calls) == 1
    args, kwargs = calls[0].args, calls[0].kwargs
    assert args[0] == NT.DATA_CHECKS_DIGEST and args[1] == tid
    assert kwargs["subject_ref"] == f"tenant:{tid}"
    with app.app_context():
        assert str(args[2]["subject_key"]) == (
            "Data checks: 3 new differences to review"
        )
    assert _details(app, calls[0]) == [
        ("OO-DCK", "Departure airfield: 2 new"),
        ("OO-DCK", "Overlapping flight: one new"),
    ]
    # Next Monday, the same findings still open: nothing new, no e-mail.
    assert _run(app, groups) == []


def test_only_the_new_ones_are_counted(app):
    _make_tenant(app)
    _run(app, _groups(_finding(1)))
    # A finding whose GPS value changed is a new one, like a new flight's.
    calls = _run(app, _groups(_finding(1), _finding(2), _finding(1, gps="EBKT")))
    with app.app_context():
        assert str(calls[0].args[2]["subject_key"]) == (
            "Data checks: 2 new differences to review"
        )
    calls = _run(app, _groups(_finding(1)))  # fixed meanwhile, then back
    assert calls == []


def test_one_new_finding_subject(app):
    _make_tenant(app)
    calls = _run(app, _groups(_finding(1)))
    with app.app_context():
        assert str(calls[0].args[2]["subject_key"]) == (
            "Data checks: one new difference to review"
        )


def test_nothing_open_sends_nothing_and_is_remembered(app):
    tid = _make_tenant(app)
    assert _run(app, []) == []
    with app.app_context():
        setting = db.session.get(AppSetting, f"data_checks:digested:{tid}")
        assert setting.value == "[]"


def test_each_hangar_has_its_own_findings(app):
    tid_a = _make_tenant(app, "A")
    _make_tenant(app, "B")  # no open findings: no e-mail
    with (
        app.app_context(),
        patch.object(
            data_checks,
            "cached_open_findings",
            side_effect=lambda tid: (
                (_groups(_finding(1)) if tid == tid_a else []),
                False,
            ),
        ),
        patch.object(ns, "dispatch") as dispatch,
    ):
        ns._check_data_checks_digest(today=MONDAY)
    assert [c.args[1] for c in dispatch.call_args_list] == [tid_a]


def test_run_daily_checks_calls_it(app):
    with patch.object(ns, "_check_data_checks_digest") as digest:
        ns.run_daily_checks(app)
    assert digest.called


def test_owners_and_admins_get_it(app):
    tid = _make_tenant(app)
    _add_member(app, tid, "owner@checks.com", Role.OWNER)
    _add_member(app, tid, "admin@checks.com", Role.ADMIN)
    _add_member(app, tid, "pilot@checks.com", Role.PILOT)
    _add_member(app, tid, "maint@checks.com", Role.MAINTENANCE)
    with (
        app.app_context(),
        patch.object(
            data_checks,
            "cached_open_findings",
            return_value=(_groups(_finding(1)), False),
        ),
        patch("services.email_service.send_email") as send,
    ):
        ns._check_data_checks_digest(today=MONDAY)
    assert sorted(c.kwargs["to"] for c in send.call_args_list) == [
        "admin@checks.com",
        "owner@checks.com",
    ]
    mail = send.call_args_list[0].kwargs
    assert mail["subject"].endswith("Data checks: one new difference to review")
    assert "Departure airfield: one new" in mail["text_body"]
    assert "OO-DCK" in mail["html_body"]


def _seen(app, tid):
    with app.app_context():
        setting = db.session.get(AppSetting, f"data_checks:digested:{tid}")
        return None if setting is None else setting.value


def test_not_remembered_when_not_delivered(app):
    tid = _make_tenant(app)
    groups = _groups(_finding(1))
    assert len(_run(app, groups, delivered=False)) == 1
    assert _seen(app, tid) is None
    # Next time it is still new, and sent again; delivered, it is remembered.
    assert len(_run(app, groups)) == 1
    assert _seen(app, tid) is not None
    assert _run(app, groups) == []


def test_dispatch_error_is_not_delivered(app):
    tid = _make_tenant(app)
    with (
        app.app_context(),
        patch.object(
            data_checks,
            "cached_open_findings",
            return_value=(_groups(_finding(1)), False),
        ),
        patch.object(ns, "dispatch", side_effect=RuntimeError("boom")),
    ):
        ns._check_data_checks_digest(today=MONDAY)
    assert _seen(app, tid) is None


def _run_sending(app, tid, send):
    with (
        app.app_context(),
        patch.object(
            data_checks,
            "cached_open_findings",
            return_value=(_groups(_finding(1)), False),
        ),
        patch("services.email_service.send_email", send),
    ):
        ns._check_data_checks_digest(today=MONDAY)


def test_failed_send_is_retried_then_remembered(app):
    from services.email_service import (  # pyright: ignore[reportMissingImports]
        EmailSendError,
    )

    tid = _make_tenant(app)
    _add_member(app, tid, "owner@checks-fail.com")
    failing = MagicMock(side_effect=EmailSendError("refused"))
    _run_sending(app, tid, failing)
    assert failing.call_count == 1
    assert _seen(app, tid) is None
    # A same-day rerun (the send log has no entry for it) tries again.
    working = MagicMock()
    _run_sending(app, tid, working)
    assert working.call_count == 1
    assert _seen(app, tid) is not None
    again = MagicMock()
    _run_sending(app, tid, again)
    assert again.call_count == 0


def test_email_not_configured_is_not_remembered(app):
    from services.email_service import (  # pyright: ignore[reportMissingImports]
        EmailNotConfiguredError,
    )

    tid = _make_tenant(app)
    _add_member(app, tid, "owner@checks-nomail.com")
    _run_sending(app, tid, MagicMock(side_effect=EmailNotConfiguredError()))
    assert _seen(app, tid) is None


def test_unexpected_send_error_is_not_remembered(app):
    tid = _make_tenant(app)
    _add_member(app, tid, "owner@checks-oops.com")
    _run_sending(app, tid, MagicMock(side_effect=ValueError("oops")))
    assert _seen(app, tid) is None


def test_nobody_to_send_it_to_is_remembered(app):
    """No owner, or all opted out: nothing to deliver, so the findings are
    remembered instead of piling up for later."""
    tid = _make_tenant(app)
    send = MagicMock()
    _run_sending(app, tid, send)
    assert send.call_count == 0
    assert _seen(app, tid) is not None
