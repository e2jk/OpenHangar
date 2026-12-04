"""Record the component serial on AD/SB items.

Revision ID: 067cdda11d66
Revises: 9ae538697bac
"""

import sqlalchemy as sa
from alembic import op

revision = "067cdda11d66"
down_revision = "9ae538697bac"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("ad_sb_items") as batch:
        batch.add_column(sa.Column("component_id", sa.Integer(), nullable=True))
        batch.add_column(
            sa.Column("component_serial_number", sa.String(64), nullable=True)
        )
        batch.create_foreign_key(
            "fk_ad_sb_items_component_id",
            "components",
            ["component_id"],
            ["id"],
            ondelete="SET NULL",
        )
        batch.create_index("ix_ad_sb_items_component_id", ["component_id"])


def downgrade() -> None:
    with op.batch_alter_table("ad_sb_items") as batch:
        batch.drop_index("ix_ad_sb_items_component_id")
        batch.drop_constraint("fk_ad_sb_items_component_id", type_="foreignkey")
        batch.drop_column("component_serial_number")
        batch.drop_column("component_id")
