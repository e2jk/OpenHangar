"""A "last N months" filter covers N calendar months, not N times 30 days."""

from datetime import date, timedelta

import pytest  # pyright: ignore[reportMissingImports]
from aircraft.routes import (  # pyright: ignore[reportMissingImports]
    _co_owner_billing_period,
)
from config.routes import (  # pyright: ignore[reportMissingImports]
    _renter_account_period,
)
from reservations.routes import (  # pyright: ignore[reportMissingImports]
    _my_account_period,
)
from services.recurring_expense_service import (  # pyright: ignore[reportMissingImports]
    add_months,
)

from tests.test_expenses import (
    _add_aircraft,
    _add_expense,
    _create_user_and_tenant,
    _login,
)


@pytest.mark.parametrize(
    "period", [_co_owner_billing_period, _renter_account_period, _my_account_period]
)
@pytest.mark.parametrize("months", [1, 6, 12, 24])
def test_account_period_is_whole_months(period, months):
    today = date.today()
    assert period(str(months)) == (add_months(today, -months), today)


def test_expense_list_includes_the_whole_first_month(app, client):
    _uid, tid = _create_user_and_tenant(app)
    _login(app, client)
    ac_id = _add_aircraft(app, tid)
    first_day = add_months(date.today(), -12)
    _add_expense(app, ac_id, exp_date=first_day, amount=111.11)
    _add_expense(app, ac_id, exp_date=first_day - timedelta(days=1), amount=222.22)

    page = client.get(f"/aircraft/{ac_id}/expenses?period=12").text
    assert "111.11" in page
    assert "222.22" not in page
