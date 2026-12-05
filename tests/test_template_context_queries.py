"""Navigation flags use existence probes and bounded query counts."""

from datetime import date

from flask import session
from models import (
    BillingAccount,
    BillingAccountKind,
    LedgerEntry,
    PassportSeries,
    PassportSeriesMember,
    Role,
    Tenant,
    TenantProfile,
    TenantUser,
    User,
    db,
)
from sqlalchemy import event


def _context_queries(app, user_id=None):
    selects = []

    def record(_conn, _cursor, statement, *_args):
        if statement.lstrip().upper().startswith("SELECT"):
            selects.append(statement)

    with app.test_request_context():
        if user_id is not None:
            session["user_id"] = user_id
        engine = db.engine
        event.listen(engine, "before_cursor_execute", record)
        try:
            context = {}
            app.update_template_context(context)
            # Values worked out only when a template uses them: use them all.
            for key in ("has_passports", "nav_crew_invite_count"):
                context[key] = getattr(context[key], "value", context[key])
        finally:
            event.remove(engine, "before_cursor_execute", record)
    return context, selects


def test_anonymous_and_signed_in_navigation_queries(app):
    context, selects = _context_queries(app)
    assert not context["has_users"]
    assert len(selects) == 1 and "EXISTS" in selects[0]
    with app.app_context():
        tenant = Tenant(name="Query audit")
        user = User(email="renter@example.com", password_hash="unused", is_active=True)
        db.session.add_all([tenant, user])
        db.session.flush()
        tenant_id, user_id = tenant.id, user.id
        account = BillingAccount(
            tenant_id=tenant_id, user_id=user_id, kind=BillingAccountKind.RENTER
        )
        db.session.add_all(
            [
                account,
                TenantUser(tenant_id=tenant_id, user_id=user_id, role=Role.OWNER),
                TenantProfile(tenant_id=tenant_id, allows_rental=True),
            ]
        )
        db.session.flush()
        db.session.add(
            LedgerEntry(
                account_id=account.id,
                amount=5,
                description="Test",
                entry_date=date(2025, 1, 1),
                entry_type="charge",
            )
        )
        db.session.commit()

    context, selects = _context_queries(app, user_id)
    assert context["has_users"] and context["has_renter_account"]
    assert not context["has_passports"]
    assert len(selects) <= 12  # 16 before the existence checks were combined
    assert any("EXISTS" in sql and "ledger_entries" in sql for sql in selects)
    assert _context_queries(app)[0]["has_users"]

    with app.app_context():
        series = PassportSeries(
            tenant_id=tenant_id, owner_user_id=user_id, title="Group", is_group=True
        )
        db.session.add(series)
        db.session.flush()
        db.session.add(
            PassportSeriesMember(
                series_id=series.id,
                tenant_id=tenant_id,
                user_id=user_id,
                display_name="Renter",
            )
        )
        db.session.commit()
    context, selects = _context_queries(app, user_id)
    assert context["has_passports"]
    assert len(selects) <= 12


def test_passport_scopes_are_empty_without_a_signed_in_member(app):
    """Navigation no longer builds these scopes, so check their guard
    directly: no session user means nothing is accessible."""
    from passports.access import accessible_group_series, accessible_passports

    with app.test_request_context("/"):
        session.clear()
        assert accessible_passports().count() == 0
        assert accessible_group_series().count() == 0


def test_navigation_values_worked_out_only_when_used(app):
    """has_passports and the crew-invite badge only query when a template
    asks for them (base.html skips has_passports for a pilot), once."""
    from init import _LazyNavValue  # pyright: ignore[reportMissingImports]

    calls = []

    def compute():
        calls.append(1)
        return 3

    lazy = _LazyNavValue(compute)
    assert not calls
    assert lazy and str(lazy) == "3" and int(lazy) == 3 and lazy == 3
    assert [0, 1, 2, 3][lazy] == 3 and hash(lazy) == hash(3) and repr(lazy) == "3"
    with app.test_request_context():
        from flask_babel import ngettext

        assert ngettext("one gap", "%(n)d gaps", lazy, n=lazy) == "3 gaps"
    assert len(calls) == 1

    with app.app_context():
        tenant = Tenant(name="Lazy nav")
        user = User(email="lazy@example.com", password_hash="unused", is_active=True)
        db.session.add_all([tenant, user])
        db.session.flush()
        db.session.add(
            TenantUser(tenant_id=tenant.id, user_id=user.id, role=Role.OWNER)
        )
        db.session.commit()
        user_id = user.id

    selects = []

    def record(_conn, _cursor, statement, *_args):
        selects.append(statement)

    with app.test_request_context():
        session["user_id"] = user_id
        context = {}
        app.update_template_context(context)
        event.listen(db.engine, "before_cursor_execute", record)
        try:
            # An owner is a pilot: the passports probe is never needed.
            from flask import render_template_string

            render_template_string(
                "{% if is_pilot or has_passports %}x{% endif %}", **context
            )
            assert not any("passports" in sql for sql in selects)
            assert not context["has_passports"]
            assert any("passports" in sql for sql in selects)
            assert not context["nav_crew_invite_count"]
            count = len(selects)
            assert str(context["nav_crew_invite_count"]) == "0"
            assert len(selects) == count  # worked out once
        finally:
            event.remove(db.engine, "before_cursor_execute", record)
