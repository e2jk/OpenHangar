"""
Tests for Phase 8: Cost tracking (Expense model, expenses blueprint, fuel on flight form).
"""

from datetime import date, timedelta
from typing import ClassVar

import pw_hash as _pw_hash  # pyright: ignore[reportMissingImports]
from models import (  # pyright: ignore[reportMissingImports]
    Aircraft,
    Expense,
    ExpenseCategory,
    ExpenseType,
    Flight,
    Role,
    Tenant,
    TenantUser,
    User,
    UserAircraftAccess,
    db,
)

# ── Helpers ───────────────────────────────────────────────────────────────────


def _create_user_and_tenant(app, email="pilot@example.com", language="en"):
    with app.app_context():
        tenant = Tenant(name="Test Hangar")
        db.session.add(tenant)
        db.session.flush()
        user = User(
            email=email,
            password_hash=_pw_hash.hash("pw"),
            is_active=True,
            language=language,
        )
        db.session.add(user)
        db.session.flush()
        db.session.add(
            TenantUser(user_id=user.id, tenant_id=tenant.id, role=Role.OWNER)
        )
        db.session.commit()
        return user.id, tenant.id


def _login(app, client, email="pilot@example.com"):
    with app.app_context():
        uid = User.query.filter_by(email=email).first().id
    with client.session_transaction() as sess:
        sess["user_id"] = uid
    return uid


def _add_aircraft(app, tenant_id):
    with app.app_context():
        ac = Aircraft(
            tenant_id=tenant_id, registration="OO-TST", make="Cessna", model="172S"
        )
        db.session.add(ac)
        db.session.commit()
        return ac.id


def _add_expense(
    app,
    aircraft_id,
    expense_type=ExpenseType.FUEL,
    amount=100.0,
    exp_date=None,
    currency="EUR",
    quantity=None,
    unit=None,
    description=None,
    expense_category=None,
    coverage_start=None,
    coverage_end=None,
    flight_entry_id=None,
):
    with app.app_context():
        exp = Expense(
            aircraft_id=aircraft_id,
            date=exp_date or date.today(),
            expense_type=expense_type,
            amount=amount,
            currency=currency,
            quantity=quantity,
            unit=unit,
            description=description,
            flight_entry_id=flight_entry_id,
            coverage_start=coverage_start,
            coverage_end=coverage_end,
        )
        if expense_category is not None:
            exp.expense_category = expense_category
        db.session.add(exp)
        db.session.commit()
        return exp.id


def _add_flight(app, aircraft_id, hobbs_start=100.0, hobbs_end=101.5, flight_date=None):
    with app.app_context():
        fe = Flight(
            aircraft_id=aircraft_id,
            date=flight_date or date.today(),
            departure_icao="EBOS",
            arrival_icao="EBBR",
            flight_time_counter_start=hobbs_start,
            flight_time_counter_end=hobbs_end,
        )
        db.session.add(fe)
        db.session.commit()
        return fe.id


# ── Expense model ─────────────────────────────────────────────────────────────


class TestExpenseModel:
    def test_expense_stored_and_retrieved(self, app):
        _, tenant_id = _create_user_and_tenant(app, "model@example.com")
        ac_id = _add_aircraft(app, tenant_id)
        exp_id = _add_expense(app, ac_id, amount=250.0, quantity=80.0, unit="L")
        with app.app_context():
            exp = db.session.get(Expense, exp_id)
            assert float(exp.amount) == 250.0
            assert exp.expense_type == ExpenseType.FUEL
            assert float(exp.quantity) == 80.0
            assert exp.unit == "L"

    def test_expense_deleted_with_aircraft(self, app):
        _, tenant_id = _create_user_and_tenant(app, "cascade@example.com")
        ac_id = _add_aircraft(app, tenant_id)
        exp_id = _add_expense(app, ac_id)
        with app.app_context():
            ac = db.session.get(Aircraft, ac_id)
            db.session.delete(ac)
            db.session.commit()
            assert db.session.get(Expense, exp_id) is None

    def test_expense_type_constants(self):
        assert ExpenseType.FUEL == "fuel"
        assert ExpenseType.PARTS == "parts"
        assert ExpenseType.INSURANCE == "insurance"
        assert ExpenseType.OTHER == "other"
        assert ExpenseType.ALL == {
            "fuel",
            "parts",
            "insurance",
            "other",
            "landing_fee",
            "takeoff_fee",
            "airfield_fees",
        }
        assert set(ExpenseType.LABELS) == ExpenseType.ALL

    def test_expense_category_constants(self):
        assert ExpenseCategory.FIXED == "fixed"
        assert ExpenseCategory.OPERATING == "operating"
        assert ExpenseCategory.ALL == {"fixed", "operating"}
        assert ExpenseCategory.DEFAULTS[ExpenseType.INSURANCE] == ExpenseCategory.FIXED
        assert ExpenseCategory.DEFAULTS[ExpenseType.FUEL] == ExpenseCategory.OPERATING

    def test_expense_defaults_to_operating_category(self, app):
        _, tenant_id = _create_user_and_tenant(app, "defaultcat@example.com")
        ac_id = _add_aircraft(app, tenant_id)
        exp_id = _add_expense(app, ac_id)
        with app.app_context():
            exp = db.session.get(Expense, exp_id)
            assert exp.expense_category == ExpenseCategory.OPERATING


# ── List expenses ─────────────────────────────────────────────────────────────


class TestListExpenses:
    def test_list_renders(self, client, app):
        _uid, tenant_id = _create_user_and_tenant(app)
        ac_id = _add_aircraft(app, tenant_id)
        _login(app, client)
        resp = client.get(f"/aircraft/{ac_id}/expenses")
        assert resp.status_code == 200

    def test_list_shows_expense(self, client, app):
        _uid, tenant_id = _create_user_and_tenant(app)
        ac_id = _add_aircraft(app, tenant_id)
        _add_expense(app, ac_id, amount=99.99, description="Test fuel")
        _login(app, client)
        resp = client.get(f"/aircraft/{ac_id}/expenses")
        assert b"Test fuel" in resp.data

    def test_list_expense_type_label_respects_locale(self, client, app):
        """Regression: ExpenseType.LABELS values were rendered raw (no
        gettext lookup at all), so 'Parts & Maintenance' always showed in
        English regardless of the pilot's locale."""
        _uid, tenant_id = _create_user_and_tenant(
            app, email="fr_pilot@example.com", language="fr"
        )
        ac_id = _add_aircraft(app, tenant_id)
        _add_expense(app, ac_id, expense_type=ExpenseType.PARTS, description=None)
        _login(app, client, email="fr_pilot@example.com")
        resp = client.get(f"/aircraft/{ac_id}/expenses")
        assert "Pièces et entretien".encode() in resp.data
        assert b"Parts &amp; Maintenance" not in resp.data
        assert b"Parts & Maintenance" not in resp.data

    def test_list_filter_by_type(self, client, app):
        _uid, tenant_id = _create_user_and_tenant(app)
        ac_id = _add_aircraft(app, tenant_id)
        _add_expense(app, ac_id, expense_type=ExpenseType.FUEL, description="Avgas-XYZ")
        _add_expense(
            app, ac_id, expense_type=ExpenseType.INSURANCE, description="PolicyABC"
        )
        _login(app, client)
        resp = client.get(f"/aircraft/{ac_id}/expenses?type=fuel")
        assert b"Avgas-XYZ" in resp.data
        assert b"PolicyABC" not in resp.data

    def test_list_filter_by_period(self, client, app):
        _uid, tenant_id = _create_user_and_tenant(app)
        ac_id = _add_aircraft(app, tenant_id)
        old_date = date.today() - timedelta(days=400)
        _add_expense(app, ac_id, exp_date=old_date, description="OldExpense")
        _add_expense(app, ac_id, description="RecentExpense")
        _login(app, client)
        resp = client.get(f"/aircraft/{ac_id}/expenses?period=12")
        assert b"OldExpense" not in resp.data
        assert b"RecentExpense" in resp.data

    def test_list_all_time(self, client, app):
        _uid, tenant_id = _create_user_and_tenant(app)
        ac_id = _add_aircraft(app, tenant_id)
        old_date = date.today() - timedelta(days=400)
        _add_expense(app, ac_id, exp_date=old_date, description="OldExpense")
        _login(app, client)
        resp = client.get(f"/aircraft/{ac_id}/expenses?period=0")
        assert b"OldExpense" in resp.data

    def test_list_cost_per_hour_shown(self, client, app):
        _uid, tenant_id = _create_user_and_tenant(app)
        ac_id = _add_aircraft(app, tenant_id)
        _add_expense(app, ac_id, amount=150.0, exp_date=date.today())
        _add_flight(
            app, ac_id, hobbs_start=100.0, hobbs_end=102.0, flight_date=date.today()
        )
        _login(app, client)
        resp = client.get(f"/aircraft/{ac_id}/expenses?period=0")
        assert b"75.00" in resp.data  # 150 / 2 h = 75/h

    def test_list_shows_separate_totals_and_rates_for_each_currency(self, client, app):
        _uid, tenant_id = _create_user_and_tenant(app)
        ac_id = _add_aircraft(app, tenant_id)
        _add_expense(app, ac_id, amount=150, currency="EUR")
        _add_expense(app, ac_id, amount=60, currency="GBP")
        _add_flight(
            app, ac_id, hobbs_start=100, hobbs_end=102, flight_date=date.today()
        )
        _login(app, client)

        page = client.get(f"/aircraft/{ac_id}/expenses?period=0").text
        assert "150.00 EUR" in page
        assert "60.00 GBP" in page
        assert "75.00 EUR" in page
        assert "30.00 GBP" in page
        assert "210.00" not in page

    def test_compute_stats_total_cost_and_cost_per_hour_exact_values(self, app):
        """total_cost and cost_per_hour are never independently pinned by the
        route-level tests above (which only check a pre-rounded rate) — call
        _compute_stats directly with non-round figures to catch a wrong sum
        or a wrong division."""
        from expenses.routes import (
            _compute_stats,  # pyright: ignore[reportMissingImports]
        )

        _uid, tenant_id = _create_user_and_tenant(app)
        ac_id = _add_aircraft(app, tenant_id)
        _add_expense(app, ac_id, amount=120.50, exp_date=date.today())
        _add_expense(app, ac_id, amount=45.25, exp_date=date.today())
        _add_flight(
            app, ac_id, hobbs_start=100.0, hobbs_end=102.5, flight_date=date.today()
        )
        with app.app_context():
            expenses = Expense.query.filter_by(aircraft_id=ac_id).all()
            total_cost, cost_per_hour = _compute_stats(expenses, ac_id, 0)["EUR"]
        assert total_cost == 165.75
        assert cost_per_hour == 66.3  # 165.75 / 2.5 h

    def test_compute_stats_prefers_flight_time_over_counters(self, app):
        """A flight logged with only flight_time (no Hobbs counters — e.g. a
        GPS/logbook import) must still count towards total_hours, alongside
        counter-based flights."""
        from expenses.routes import (
            _compute_stats,  # pyright: ignore[reportMissingImports]
        )

        _uid, tenant_id = _create_user_and_tenant(app)
        ac_id = _add_aircraft(app, tenant_id)
        _add_expense(app, ac_id, amount=150.0, exp_date=date.today())
        _add_flight(
            app, ac_id, hobbs_start=100.0, hobbs_end=102.0, flight_date=date.today()
        )
        with app.app_context():
            fe = Flight(
                aircraft_id=ac_id,
                date=date.today(),
                departure_icao="EBOS",
                arrival_icao="EBBR",
                flight_time=1.0,
            )
            db.session.add(fe)
            db.session.commit()
        with app.app_context():
            expenses = Expense.query.filter_by(aircraft_id=ac_id).all()
            total_cost, cost_per_hour = _compute_stats(expenses, ac_id, 0)["EUR"]
        assert total_cost == 150.0
        assert cost_per_hour == 50.0  # 150 / (2.0 + 1.0) h

    def test_compute_stats_cost_per_hour_none_when_no_flight_hours(self, app):
        """The total_hours == 0 guard must yield cost_per_hour is None, not a
        crash and not a bogus 0.0 rate."""
        from expenses.routes import (
            _compute_stats,  # pyright: ignore[reportMissingImports]
        )

        _uid, tenant_id = _create_user_and_tenant(app)
        ac_id = _add_aircraft(app, tenant_id)
        _add_expense(app, ac_id, amount=50.0, exp_date=date.today())
        with app.app_context():
            expenses = Expense.query.filter_by(aircraft_id=ac_id).all()
            total_cost, cost_per_hour = _compute_stats(expenses, ac_id, 0)["EUR"]
        assert total_cost == 50.0
        assert cost_per_hour is None

    def test_list_aborts_403_for_orphan_user(self, client, app):
        _, tenant_id = _create_user_and_tenant(app)
        ac_id = _add_aircraft(app, tenant_id)
        with app.app_context():
            orphan = User(
                email="orphan@example.com",
                password_hash=_pw_hash.hash("x"),
                is_active=True,
            )
            db.session.add(orphan)
            db.session.commit()
            oid = orphan.id
        with client.session_transaction() as sess:
            sess["user_id"] = oid
        resp = client.get(f"/aircraft/{ac_id}/expenses")
        assert resp.status_code == 302

    def test_list_requires_login(self, client, app):
        _, tenant_id = _create_user_and_tenant(app)
        ac_id = _add_aircraft(app, tenant_id)
        resp = client.get(f"/aircraft/{ac_id}/expenses")
        assert resp.status_code == 302

    def test_list_404_wrong_tenant(self, client, app):
        _, _t1 = _create_user_and_tenant(app, "owner@example.com")
        _, t2 = _create_user_and_tenant(app, "other@example.com")
        ac_id = _add_aircraft(app, t2)
        _login(app, client, "owner@example.com")
        resp = client.get(f"/aircraft/{ac_id}/expenses")
        assert resp.status_code == 404

    def test_invalid_period_falls_back_to_default(self, client, app):
        _uid, tenant_id = _create_user_and_tenant(app)
        ac_id = _add_aircraft(app, tenant_id)
        _login(app, client)
        resp = client.get(f"/aircraft/{ac_id}/expenses?period=not-a-number")
        assert resp.status_code == 200


# ── Add expense ───────────────────────────────────────────────────────────────


class TestAddExpense:
    def _post(self, client, ac_id, data):
        return client.post(
            f"/aircraft/{ac_id}/expenses/add", data=data, follow_redirects=True
        )

    def test_get_form_renders(self, client, app):
        _uid, tenant_id = _create_user_and_tenant(app)
        ac_id = _add_aircraft(app, tenant_id)
        _login(app, client)
        resp = client.get(f"/aircraft/{ac_id}/expenses/add")
        assert resp.status_code == 200

    def test_post_creates_expense(self, client, app):
        _uid, tenant_id = _create_user_and_tenant(app)
        ac_id = _add_aircraft(app, tenant_id)
        _login(app, client)
        self._post(
            client,
            ac_id,
            {
                "date": "2025-03-01",
                "expense_type": "fuel",
                "amount": "120.00",
                "currency": "EUR",
                "quantity": "40.0",
                "unit": "L",
            },
        )
        with app.app_context():
            exp = Expense.query.filter_by(aircraft_id=ac_id).first()
            assert exp is not None
            assert float(exp.amount) == 120.0
            assert float(exp.quantity) == 40.0

    def test_post_missing_date_shows_error(self, client, app):
        _uid, tenant_id = _create_user_and_tenant(app)
        ac_id = _add_aircraft(app, tenant_id)
        _login(app, client)
        resp = self._post(
            client,
            ac_id,
            {
                "expense_type": "fuel",
                "amount": "50.00",
                "currency": "EUR",
            },
        )
        assert b"Date is required" in resp.data

    def test_post_missing_amount_shows_error(self, client, app):
        _uid, tenant_id = _create_user_and_tenant(app)
        ac_id = _add_aircraft(app, tenant_id)
        _login(app, client)
        resp = self._post(
            client,
            ac_id,
            {
                "date": "2025-03-01",
                "expense_type": "fuel",
                "currency": "EUR",
            },
        )
        assert b"Amount is required" in resp.data

    def test_post_invalid_expense_type_shows_error(self, client, app):
        _uid, tenant_id = _create_user_and_tenant(app)
        ac_id = _add_aircraft(app, tenant_id)
        _login(app, client)
        resp = self._post(
            client,
            ac_id,
            {
                "date": "2025-03-01",
                "expense_type": "invalid",
                "amount": "50.00",
                "currency": "EUR",
            },
        )
        assert b"Invalid expense type" in resp.data

    def test_post_negative_amount_shows_error(self, client, app):
        _uid, tenant_id = _create_user_and_tenant(app)
        ac_id = _add_aircraft(app, tenant_id)
        _login(app, client)
        resp = self._post(
            client,
            ac_id,
            {
                "date": "2025-03-01",
                "expense_type": "fuel",
                "amount": "-10.00",
                "currency": "EUR",
            },
        )
        assert b"non-negative" in resp.data

    def test_post_negative_quantity_shows_error(self, client, app):
        _uid, tenant_id = _create_user_and_tenant(app)
        ac_id = _add_aircraft(app, tenant_id)
        _login(app, client)
        resp = self._post(
            client,
            ac_id,
            {
                "date": "2025-03-01",
                "expense_type": "fuel",
                "amount": "50.00",
                "currency": "EUR",
                "quantity": "-5",
            },
        )
        assert b"non-negative" in resp.data

    def test_post_invalid_date_shows_error(self, client, app):
        _uid, tenant_id = _create_user_and_tenant(app)
        ac_id = _add_aircraft(app, tenant_id)
        _login(app, client)
        resp = self._post(
            client,
            ac_id,
            {
                "date": "not-a-date",
                "expense_type": "fuel",
                "amount": "50.00",
                "currency": "EUR",
            },
        )
        assert b"Invalid date format" in resp.data

    def test_add_requires_login(self, client, app):
        _, tenant_id = _create_user_and_tenant(app)
        ac_id = _add_aircraft(app, tenant_id)
        resp = client.get(f"/aircraft/{ac_id}/expenses/add")
        assert resp.status_code == 302


# ── Fuel-added → expense prefill (backlog: independent purchases) ─────────────


class TestFuelExpensePrefill:
    def test_prefill_from_flight_populates_form(self, client, app):
        _uid, tenant_id = _create_user_and_tenant(app)
        ac_id = _add_aircraft(app, tenant_id)
        flight_id = _add_flight(app, ac_id, flight_date=date(2025, 6, 1))
        _login(app, client)
        resp = client.get(
            f"/aircraft/{ac_id}/expenses/add"
            f"?flight_entry_id={flight_id}&quantity=42.5&unit=gal"
        )
        assert resp.status_code == 200
        assert b"2025-06-01" in resp.data
        assert b"42.5" in resp.data
        assert f'value="{flight_id}"'.encode() in resp.data
        assert b"linked to this flight" in resp.data.lower()

    def test_post_with_valid_flight_entry_id_links_expense(self, client, app):
        _uid, tenant_id = _create_user_and_tenant(app)
        ac_id = _add_aircraft(app, tenant_id)
        flight_id = _add_flight(app, ac_id)
        _login(app, client)
        client.post(
            f"/aircraft/{ac_id}/expenses/add",
            data={
                "date": "2025-06-01",
                "expense_type": "fuel",
                "amount": "80.00",
                "currency": "EUR",
                "quantity": "42.5",
                "unit": "gal",
                "flight_entry_id": str(flight_id),
            },
            follow_redirects=True,
        )
        with app.app_context():
            exp = Expense.query.filter_by(aircraft_id=ac_id).first()
            assert exp is not None
            assert exp.flight_entry_id == flight_id

    def test_prefill_ignored_for_flight_on_another_aircraft(self, client, app):
        _uid, tenant_id = _create_user_and_tenant(app)
        ac_id = _add_aircraft(app, tenant_id)
        other_ac_id = _add_aircraft(app, tenant_id)
        with app.app_context():
            db.session.get(Aircraft, other_ac_id).registration = "OO-OTH"
            db.session.commit()
        other_flight_id = _add_flight(app, other_ac_id)
        _login(app, client)
        resp = client.get(
            f"/aircraft/{ac_id}/expenses/add?flight_entry_id={other_flight_id}"
        )
        assert resp.status_code == 200
        assert b"linked to this flight" not in resp.data.lower()

    def test_post_flight_entry_id_from_another_aircraft_not_linked(self, client, app):
        """A forged flight_entry_id for someone else's flight must not be
        accepted — the expense is created but stays unlinked."""
        _uid, tenant_id = _create_user_and_tenant(app)
        ac_id = _add_aircraft(app, tenant_id)
        other_ac_id = _add_aircraft(app, tenant_id)
        with app.app_context():
            db.session.get(Aircraft, other_ac_id).registration = "OO-OTH"
            db.session.commit()
        other_flight_id = _add_flight(app, other_ac_id)
        _login(app, client)
        client.post(
            f"/aircraft/{ac_id}/expenses/add",
            data={
                "date": "2025-06-01",
                "expense_type": "fuel",
                "amount": "80.00",
                "currency": "EUR",
                "flight_entry_id": str(other_flight_id),
            },
            follow_redirects=True,
        )
        with app.app_context():
            exp = Expense.query.filter_by(aircraft_id=ac_id).first()
            assert exp is not None
            assert exp.flight_entry_id is None

    def test_prefill_ignored_for_nonnumeric_flight_entry_id(self, client, app):
        _uid, tenant_id = _create_user_and_tenant(app)
        ac_id = _add_aircraft(app, tenant_id)
        _login(app, client)
        resp = client.get(f"/aircraft/{ac_id}/expenses/add?flight_entry_id=abc")
        assert resp.status_code == 200
        assert b"linked to this flight" not in resp.data.lower()

    def test_standalone_prefill_from_refuel_populates_form(self, client, app):
        """A "Log as expense" link off a standalone Refuel (no
        flight_entry_id, just a date) still prefills the form."""
        _uid, tenant_id = _create_user_and_tenant(app)
        ac_id = _add_aircraft(app, tenant_id)
        _login(app, client)
        resp = client.get(
            f"/aircraft/{ac_id}/expenses/add?date=2025-07-04&quantity=15.0&unit=L"
        )
        assert resp.status_code == 200
        assert b"2025-07-04" in resp.data
        assert b"15.0" in resp.data
        assert b"pre-filled from a logged refuel" in resp.data.lower()
        assert b"linked to this flight" not in resp.data.lower()
        assert b"flight_entry_id" not in resp.data

    def test_standalone_prefill_ignored_for_invalid_date(self, client, app):
        _uid, tenant_id = _create_user_and_tenant(app)
        ac_id = _add_aircraft(app, tenant_id)
        _login(app, client)
        resp = client.get(
            f"/aircraft/{ac_id}/expenses/add?date=not-a-date&quantity=15.0"
        )
        assert resp.status_code == 200
        assert b"pre-filled from a logged refuel" not in resp.data.lower()

    def test_flight_detail_shows_fuel_and_log_expense_links(self, client, app):
        _uid, tenant_id = _create_user_and_tenant(app)
        ac_id = _add_aircraft(app, tenant_id)
        with app.app_context():
            fe = Flight(
                aircraft_id=ac_id,
                date=date(2025, 6, 1),
                departure_icao="EBOS",
                arrival_icao="EBBR",
                fuel_added_before_qty=10.0,
                fuel_added_before_unit="L",
                fuel_added_after_qty=25.0,
                fuel_added_after_unit="L",
            )
            db.session.add(fe)
            db.session.commit()
            flight_id = fe.id
        _login(app, client)
        resp = client.get(f"/aircraft/{ac_id}/flights/{flight_id}")
        assert resp.status_code == 200
        assert resp.data.count(b"Log as expense") == 2
        assert b"Fuel added before flight" in resp.data
        assert b"Fuel added after flight" in resp.data

    def test_flight_detail_hides_fuel_section_when_no_fuel_logged(self, client, app):
        _uid, tenant_id = _create_user_and_tenant(app)
        ac_id = _add_aircraft(app, tenant_id)
        flight_id = _add_flight(app, ac_id)
        _login(app, client)
        resp = client.get(f"/aircraft/{ac_id}/flights/{flight_id}")
        assert b"Log as expense" not in resp.data

    def test_flight_detail_hides_log_expense_link_for_non_owner(self, client, app):
        _uid, tenant_id = _create_user_and_tenant(app)
        ac_id = _add_aircraft(app, tenant_id)
        with app.app_context():
            pilot = User(
                email="pilot2@example.com",
                password_hash=_pw_hash.hash("pw"),
                is_active=True,
            )
            db.session.add(pilot)
            db.session.flush()
            db.session.add(
                TenantUser(user_id=pilot.id, tenant_id=tenant_id, role=Role.PILOT)
            )
            db.session.add(UserAircraftAccess(user_id=pilot.id, aircraft_id=ac_id))
            fe = Flight(
                aircraft_id=ac_id,
                date=date(2025, 6, 1),
                departure_icao="EBOS",
                arrival_icao="EBBR",
                fuel_added_before_qty=10.0,
                fuel_added_before_unit="L",
            )
            db.session.add(fe)
            db.session.commit()
            flight_id = fe.id
        _login(app, client, "pilot2@example.com")
        resp = client.get(f"/aircraft/{ac_id}/flights/{flight_id}")
        assert resp.status_code == 200
        assert b"Log as expense" not in resp.data
        assert b"Fuel added before flight" in resp.data


# ── Expense category & coverage period (Phase 36) ─────────────────────────────


class TestExpenseCategoryAndCoverage:
    def _post(self, client, ac_id, data):
        return client.post(
            f"/aircraft/{ac_id}/expenses/add", data=data, follow_redirects=True
        )

    def test_explicit_category_overrides_type_default(self, client, app):
        _uid, tenant_id = _create_user_and_tenant(app, "cat1@example.com")
        ac_id = _add_aircraft(app, tenant_id)
        _login(app, client, "cat1@example.com")
        self._post(
            client,
            ac_id,
            {
                "date": "2025-03-01",
                "expense_type": "fuel",
                "expense_category": "fixed",
                "amount": "50.00",
                "currency": "EUR",
            },
        )
        with app.app_context():
            exp = Expense.query.filter_by(aircraft_id=ac_id).first()
            assert exp.expense_category == ExpenseCategory.FIXED

    def test_blank_category_defaults_by_type(self, client, app):
        _uid, tenant_id = _create_user_and_tenant(app, "cat2@example.com")
        ac_id = _add_aircraft(app, tenant_id)
        _login(app, client, "cat2@example.com")
        self._post(
            client,
            ac_id,
            {
                "date": "2025-03-01",
                "expense_type": "insurance",
                "amount": "600.00",
                "currency": "EUR",
            },
        )
        with app.app_context():
            exp = Expense.query.filter_by(aircraft_id=ac_id).first()
            assert exp.expense_category == ExpenseCategory.FIXED

    def test_invalid_category_shows_error(self, client, app):
        _uid, tenant_id = _create_user_and_tenant(app, "cat3@example.com")
        ac_id = _add_aircraft(app, tenant_id)
        _login(app, client, "cat3@example.com")
        resp = self._post(
            client,
            ac_id,
            {
                "date": "2025-03-01",
                "expense_type": "fuel",
                "expense_category": "bogus",
                "amount": "50.00",
                "currency": "EUR",
            },
        )
        assert b"Invalid expense category" in resp.data

    def test_coverage_dates_saved(self, client, app):
        _uid, tenant_id = _create_user_and_tenant(app, "cov1@example.com")
        ac_id = _add_aircraft(app, tenant_id)
        _login(app, client, "cov1@example.com")
        self._post(
            client,
            ac_id,
            {
                "date": "2025-01-01",
                "expense_type": "insurance",
                "expense_category": "fixed",
                "amount": "1200.00",
                "currency": "EUR",
                "coverage_start": "2025-01-01",
                "coverage_end": "2025-12-31",
            },
        )
        with app.app_context():
            exp = Expense.query.filter_by(aircraft_id=ac_id).first()
            assert exp.coverage_start == date(2025, 1, 1)
            assert exp.coverage_end == date(2025, 12, 31)

    def test_coverage_only_start_shows_error(self, client, app):
        _uid, tenant_id = _create_user_and_tenant(app, "cov2@example.com")
        ac_id = _add_aircraft(app, tenant_id)
        _login(app, client, "cov2@example.com")
        resp = self._post(
            client,
            ac_id,
            {
                "date": "2025-01-01",
                "expense_type": "insurance",
                "expense_category": "fixed",
                "amount": "1200.00",
                "currency": "EUR",
                "coverage_start": "2025-01-01",
            },
        )
        assert b"must both be set" in resp.data

    def test_coverage_invalid_date_format_shows_error(self, client, app):
        _uid, tenant_id = _create_user_and_tenant(app, "cov3@example.com")
        ac_id = _add_aircraft(app, tenant_id)
        _login(app, client, "cov3@example.com")
        resp = self._post(
            client,
            ac_id,
            {
                "date": "2025-01-01",
                "expense_type": "insurance",
                "expense_category": "fixed",
                "amount": "1200.00",
                "currency": "EUR",
                "coverage_start": "not-a-date",
                "coverage_end": "2025-12-31",
            },
        )
        assert b"Invalid coverage date format" in resp.data

    def test_coverage_end_before_start_shows_error(self, client, app):
        _uid, tenant_id = _create_user_and_tenant(app, "cov4@example.com")
        ac_id = _add_aircraft(app, tenant_id)
        _login(app, client, "cov4@example.com")
        resp = self._post(
            client,
            ac_id,
            {
                "date": "2025-01-01",
                "expense_type": "insurance",
                "expense_category": "fixed",
                "amount": "1200.00",
                "currency": "EUR",
                "coverage_start": "2025-12-31",
                "coverage_end": "2025-01-01",
            },
        )
        assert b"must not be before" in resp.data


# ── Edit expense ──────────────────────────────────────────────────────────────


class TestEditExpense:
    def test_get_form_renders(self, client, app):
        _uid, tenant_id = _create_user_and_tenant(app)
        ac_id = _add_aircraft(app, tenant_id)
        exp_id = _add_expense(app, ac_id)
        _login(app, client)
        resp = client.get(f"/aircraft/{ac_id}/expenses/{exp_id}/edit")
        assert resp.status_code == 200

    def test_post_updates_expense(self, client, app):
        _uid, tenant_id = _create_user_and_tenant(app)
        ac_id = _add_aircraft(app, tenant_id)
        exp_id = _add_expense(app, ac_id, amount=100.0)
        _login(app, client)
        client.post(
            f"/aircraft/{ac_id}/expenses/{exp_id}/edit",
            data={
                "date": "2025-04-01",
                "expense_type": "parts",
                "amount": "350.00",
                "currency": "EUR",
            },
            follow_redirects=True,
        )
        with app.app_context():
            exp = db.session.get(Expense, exp_id)
            assert float(exp.amount) == 350.0
            assert exp.expense_type == ExpenseType.PARTS

    def test_post_validation_error_rerenders_form(self, client, app):
        _uid, tenant_id = _create_user_and_tenant(app)
        ac_id = _add_aircraft(app, tenant_id)
        exp_id = _add_expense(app, ac_id)
        _login(app, client)
        resp = client.post(
            f"/aircraft/{ac_id}/expenses/{exp_id}/edit",
            data={
                "date": "",
                "expense_type": "fuel",
                "amount": "50",
                "currency": "EUR",
            },
            follow_redirects=True,
        )
        assert b"Date is required" in resp.data

    def test_edit_404_wrong_aircraft(self, client, app):
        _, t1 = _create_user_and_tenant(app, "a@example.com")
        _, t2 = _create_user_and_tenant(app, "b@example.com")
        ac1 = _add_aircraft(app, t1)
        ac2 = _add_aircraft(app, t2)
        exp_id = _add_expense(app, ac2)
        _login(app, client, "a@example.com")
        resp = client.get(f"/aircraft/{ac1}/expenses/{exp_id}/edit")
        assert resp.status_code == 404


# ── Delete expense ────────────────────────────────────────────────────────────


class TestDeleteExpense:
    def test_delete_removes_expense(self, client, app):
        _uid, tenant_id = _create_user_and_tenant(app)
        ac_id = _add_aircraft(app, tenant_id)
        exp_id = _add_expense(app, ac_id)
        _login(app, client)
        client.post(
            f"/aircraft/{ac_id}/expenses/{exp_id}/delete", follow_redirects=True
        )
        with app.app_context():
            assert db.session.get(Expense, exp_id) is None

    def test_delete_404_wrong_aircraft(self, client, app):
        _, t1 = _create_user_and_tenant(app, "x@example.com")
        _, t2 = _create_user_and_tenant(app, "y@example.com")
        ac1 = _add_aircraft(app, t1)
        ac2 = _add_aircraft(app, t2)
        exp_id = _add_expense(app, ac2)
        _login(app, client, "x@example.com")
        resp = client.post(f"/aircraft/{ac1}/expenses/{exp_id}/delete")
        assert resp.status_code == 404


# ── Fuel cost on flight form ──────────────────────────────────────────────────


class TestFuelOnFlightForm:
    def _post_flight(self, client, ac_id, extra=None):
        data = {
            "aircraft_id": str(ac_id),
            "date": "2025-06-01",
            "departure_icao": "EBOS",
            "arrival_icao": "EBBR",
            "flight_time_counter_start": "100.0",
            "flight_time_counter_end": "101.5",
            "crew_name_0": "Test Pilot",
            "crew_role_0": "PIC",
        }
        if extra:
            data.update(extra)
        return client.post("/flights/new", data=data, follow_redirects=True)

    def test_flight_with_fuel_before_and_after_saves_fuel_fields(self, client, app):
        _uid, tenant_id = _create_user_and_tenant(app)
        ac_id = _add_aircraft(app, tenant_id)
        _login(app, client)
        self._post_flight(
            client,
            ac_id,
            {
                "fuel_added_before_qty": "45.0",
                "fuel_added_before_unit": "L",
                "fuel_added_after_qty": "10.0",
                "fuel_added_after_unit": "L",
                "fuel_remaining_qty": "30.0",
            },
        )
        with app.app_context():
            fe = Flight.query.filter_by(aircraft_id=ac_id).first()
            assert fe is not None
            assert float(fe.fuel_added_before_qty) == 45.0
            assert fe.fuel_added_before_unit == "L"
            assert float(fe.fuel_added_after_qty) == 10.0
            assert fe.fuel_added_after_unit == "L"
            assert float(fe.fuel_remaining_qty) == 30.0

    def test_flight_without_fuel_creates_no_expense(self, client, app):
        _uid, tenant_id = _create_user_and_tenant(app)
        ac_id = _add_aircraft(app, tenant_id)
        _login(app, client)
        self._post_flight(client, ac_id)
        with app.app_context():
            assert Expense.query.filter_by(aircraft_id=ac_id).count() == 0

    def test_flight_fuel_negative_remaining_shows_error(self, client, app):
        _uid, tenant_id = _create_user_and_tenant(app)
        ac_id = _add_aircraft(app, tenant_id)
        _login(app, client)
        resp = self._post_flight(client, ac_id, {"fuel_remaining_qty": "-10"})
        assert b"non-negative" in resp.data

    def test_flight_fuel_negative_quantity_shows_error(self, client, app):
        _uid, tenant_id = _create_user_and_tenant(app)
        ac_id = _add_aircraft(app, tenant_id)
        _login(app, client)
        resp = self._post_flight(
            client,
            ac_id,
            {
                "fuel_added_before_qty": "-10",
            },
        )
        assert b"non-negative" in resp.data

    def test_edit_flight_shows_existing_fuel(self, client, app):
        _uid, tenant_id = _create_user_and_tenant(app)
        ac_id = _add_aircraft(app, tenant_id)
        flight_id = _add_flight(app, ac_id)
        with app.app_context():
            fe = db.session.get(Flight, flight_id)
            fe.fuel_added_before_qty = 45.0
            fe.fuel_added_before_unit = "L"
            fe.fuel_remaining_qty = 30.0
            db.session.commit()
        _login(app, client)
        resp = client.get(f"/flights/{flight_id}/edit")
        assert b"45.0" in resp.data

    def test_edit_flight_shows_tank_picker_when_tanks_defined(self, client, app):
        from models import AircraftFuelTank  # pyright: ignore[reportMissingImports]

        _uid, tenant_id = _create_user_and_tenant(app)
        ac_id = _add_aircraft(app, tenant_id)
        flight_id = _add_flight(app, ac_id)
        with app.app_context():
            db.session.add(
                AircraftFuelTank(
                    aircraft_id=ac_id, name="Left wing", capacity_liters=55
                )
            )
            db.session.add(
                AircraftFuelTank(
                    aircraft_id=ac_id, name="Right wing", capacity_liters=55
                )
            )
            db.session.commit()
        _login(app, client)
        resp = client.get(f"/flights/{flight_id}/edit")
        assert resp.status_code == 200
        assert b'id="fuel-tank-picker"' in resp.data
        assert b"Left wing" in resp.data
        assert b"Right wing" in resp.data
        assert b"All tanks" in resp.data
        assert b"110" in resp.data  # combined capacity option

    def test_edit_flight_no_fraction_buttons_without_any_tank(self, client, app):
        _uid, tenant_id = _create_user_and_tenant(app)
        ac_id = _add_aircraft(app, tenant_id)
        flight_id = _add_flight(app, ac_id)
        _login(app, client)
        resp = client.get(f"/flights/{flight_id}/edit")
        assert resp.status_code == 200
        assert b'id="fuel-fraction-buttons"' not in resp.data
        assert b"Define a fuel tank on the aircraft page" in resp.data

    def test_edit_flight_single_tank_hides_redundant_picker(self, client, app):
        """With exactly one tank, the fraction buttons still show (using
        that tank's capacity), but the tank picker is redundant and hidden
        — there's nothing to pick between."""
        from models import AircraftFuelTank  # pyright: ignore[reportMissingImports]

        _uid, tenant_id = _create_user_and_tenant(app)
        ac_id = _add_aircraft(app, tenant_id)
        with app.app_context():
            db.session.add(
                AircraftFuelTank(aircraft_id=ac_id, name="Main", capacity_liters=110)
            )
            db.session.commit()
        flight_id = _add_flight(app, ac_id)
        _login(app, client)
        resp = client.get(f"/flights/{flight_id}/edit")
        assert resp.status_code == 200
        assert b'id="fuel-fraction-buttons"' in resp.data
        assert b'data-capacity="110.0"' in resp.data
        assert b'id="fuel-tank-picker"' not in resp.data

    def test_edit_flight_clears_fuel_when_fields_left_blank(self, client, app):
        _uid, tenant_id = _create_user_and_tenant(app)
        ac_id = _add_aircraft(app, tenant_id)
        flight_id = _add_flight(app, ac_id, hobbs_start=200.0, hobbs_end=201.5)
        with app.app_context():
            fe = db.session.get(Flight, flight_id)
            fe.fuel_added_before_qty = 45.0
            fe.fuel_added_before_unit = "L"
            db.session.commit()
        _login(app, client)
        client.post(
            f"/flights/{flight_id}/edit",
            data={
                "date": "2025-06-01",
                "departure_icao": "EBOS",
                "arrival_icao": "EBBR",
                "flight_time_counter_start": "200.0",
                "flight_time_counter_end": "201.5",
                "crew_name_0": "Test Pilot",
                "crew_role_0": "PIC",
            },
            follow_redirects=True,
        )
        with app.app_context():
            fe = db.session.get(Flight, flight_id)
            assert fe.fuel_added_before_qty is None
            assert fe.fuel_added_before_unit is None


class TestPaidInAnotherCurrency:
    _FORM: ClassVar[dict[str, str]] = {
        "date": "2026-10-29",
        "expense_type": "fuel",
        "amount": "92.40",
        "currency": "EUR",
        "paid_amount": "79.50",
        "paid_currency": "GBP",
    }

    def test_saved_and_shown_but_not_counted(self, client, app):
        from models import Expense  # pyright: ignore[reportMissingImports]

        _uid, tenant_id = _create_user_and_tenant(app)
        ac_id = _add_aircraft(app, tenant_id)
        _login(app, client)
        client.post(f"/aircraft/{ac_id}/expenses/add", data=self._FORM)
        with app.app_context():
            exp = Expense.query.filter_by(aircraft_id=ac_id).one()
            assert float(exp.paid_amount) == 79.5
            assert exp.paid_currency == "GBP"
            exp_id = exp.id
        page = client.get(f"/aircraft/{ac_id}/expenses?period=0").data.decode()
        assert "paid 79.50 GBP" in page
        assert "92.40" in page and "79.50 EUR" not in page

        # The edit form opens the section with the stored values…
        page = client.get(f"/aircraft/{ac_id}/expenses/{exp_id}/edit").data.decode()
        details = page.split("<details", 1)[1].split("</details>", 1)[0]
        assert details.lstrip().startswith('class="mb-3" open')
        assert 'value="79.50"' in details
        # …and clearing the amount removes it.
        client.post(
            f"/aircraft/{ac_id}/expenses/{exp_id}/edit",
            data={**self._FORM, "paid_amount": ""},
        )
        with app.app_context():
            exp = Expense.query.filter_by(aircraft_id=ac_id).one()
            assert exp.paid_amount is None and exp.paid_currency is None

    def test_new_expense_form_keeps_section_closed(self, client, app):
        _uid, tenant_id = _create_user_and_tenant(app)
        ac_id = _add_aircraft(app, tenant_id)
        _login(app, client)
        page = client.get(f"/aircraft/{ac_id}/expenses/add").data.decode()
        details = page.split("<details", 1)[1].split(">", 1)[0]
        assert "open" not in details
