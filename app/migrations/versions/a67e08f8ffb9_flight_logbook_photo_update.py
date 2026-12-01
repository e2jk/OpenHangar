"""Link flights to the logbook photos they were saved from (#689)."""

import sqlalchemy as sa
from alembic import op

revision = "a67e08f8ffb9"
down_revision = "11b8918c467a"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("flights") as batch:
        batch.add_column(
            sa.Column("logbook_photo_update_id", sa.Integer(), nullable=True)
        )
        batch.create_foreign_key(
            "fk_flights_logbook_photo_update_id",
            "logbook_photo_updates",
            ["logbook_photo_update_id"],
            ["id"],
            ondelete="SET NULL",
        )
        batch.create_index(
            "ix_flights_logbook_photo_update_id", ["logbook_photo_update_id"]
        )


def downgrade() -> None:
    with op.batch_alter_table("flights") as batch:
        batch.drop_index("ix_flights_logbook_photo_update_id")
        batch.drop_constraint("fk_flights_logbook_photo_update_id", type_="foreignkey")
        batch.drop_column("logbook_photo_update_id")
