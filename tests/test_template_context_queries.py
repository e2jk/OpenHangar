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
