"""Several spreads of a logbook in one logbook-photo update (#725)."""

import sqlalchemy as sa
from alembic import op

revision = "bd7c822805f9"
down_revision = "1a9d8c5983eb"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("logbook_photos") as batch:
        batch.add_column(
            sa.Column("spread", sa.Integer(), nullable=False, server_default="1")
        )


def downgrade() -> None:
    with op.batch_alter_table("logbook_photos") as batch:
        batch.drop_column("spread")
