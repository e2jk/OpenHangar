"""Store replacement meter offsets on aircraft.

Revision ID: 74b784c96355
Revises: a67e08f8ffb9
"""

import sqlalchemy as sa
from alembic import op

revision = "74b784c96355"
down_revision = "a67e08f8ffb9"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("aircraft", sa.Column("engine_meter_offset", sa.Numeric(8, 1)))
    op.add_column("aircraft", sa.Column("flight_meter_offset", sa.Numeric(8, 1)))


def downgrade() -> None:
    op.drop_column("aircraft", "flight_meter_offset")
    op.drop_column("aircraft", "engine_meter_offset")
