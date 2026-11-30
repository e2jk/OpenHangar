"""Add pending logbook updates from photographed paper logbooks (#694)."""

import sqlalchemy as sa
from alembic import op

revision = "3b2c4fc256da"
down_revision = "96b0f074e95a"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "logbook_photo_updates",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "tenant_id",
            sa.Integer(),
            sa.ForeignKey("tenants.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "created_by_user_id",
            sa.Integer(),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "aircraft_id",
            sa.Integer(),
            sa.ForeignKey("aircraft.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index(
        "ix_logbook_photo_updates_tenant_user",
        "logbook_photo_updates",
        ["tenant_id", "created_by_user_id"],
    )
    op.create_table(
        "logbook_photos",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "update_id",
            sa.Integer(),
            sa.ForeignKey("logbook_photo_updates.id", ondelete="CASCADE"),
            nullable=False,
            index=True,
        ),
        sa.Column("book", sa.String(8), nullable=False),
        sa.Column("slot", sa.String(8), nullable=False),
        sa.Column("filename", sa.String(64), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("logbook_photos")
    op.drop_index("ix_logbook_photo_updates_tenant_user", "logbook_photo_updates")
    op.drop_table("logbook_photo_updates")
