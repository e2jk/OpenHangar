"""Keep flight expenses classified after their flight is deleted."""

import sqlalchemy as sa
from alembic import op

revision = "6e5f170f5982"
down_revision = "94cb253ea9ea"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "expenses",
        sa.Column(
            "is_flight_expense", sa.Boolean(), server_default=sa.false(), nullable=False
        ),
    )
    op.execute(
        "UPDATE expenses SET is_flight_expense = true WHERE flight_entry_id IS NOT NULL"
    )


def downgrade() -> None:
    op.drop_column("expenses", "is_flight_expense")
