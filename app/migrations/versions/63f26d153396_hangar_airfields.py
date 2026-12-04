"""A hangar's own airfields (#760), and room for their codes on GPS tracks

Revision ID: 63f26d153396
Revises: 74b784c96355
Create Date: 2026-12-04 00:00:00.000000
"""

import sqlalchemy as sa
from alembic import op

revision = "63f26d153396"
down_revision = "74b784c96355"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "hangar_airfields",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("tenant_id", sa.Integer(), nullable=False),
        sa.Column("code", sa.String(length=8), nullable=False),
        sa.Column("name", sa.String(length=128), nullable=False),
        sa.Column("latitude", sa.Float(), nullable=False),
        sa.Column("longitude", sa.Float(), nullable=False),
        sa.Column("created_by_user_id", sa.Integer(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(
            ["created_by_user_id"], ["users.id"], ondelete="SET NULL"
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("tenant_id", "code"),
        sa.CheckConstraint(
            "latitude >= -90 AND latitude <= 90",
            name="ck_hangar_airfields_latitude",
        ),
        sa.CheckConstraint(
            "longitude >= -180 AND longitude <= 180",
            name="ck_hangar_airfields_longitude",
        ),
    )
    with op.batch_alter_table("hangar_airfields", schema=None) as batch_op:
        batch_op.create_index(
            batch_op.f("ix_hangar_airfields_created_by_user_id"),
            ["created_by_user_id"],
        )
    with op.batch_alter_table("gps_tracks", schema=None) as batch_op:
        for column in ("departure_icao", "arrival_icao"):
            batch_op.alter_column(
                column,
                existing_type=sa.String(length=4),
                type_=sa.String(length=8),
                existing_nullable=True,
            )


def downgrade() -> None:
    with op.batch_alter_table("gps_tracks", schema=None) as batch_op:
        for column in ("departure_icao", "arrival_icao"):
            batch_op.alter_column(
                column,
                existing_type=sa.String(length=8),
                type_=sa.String(length=4),
                existing_nullable=True,
                postgresql_using=f"left({column}, 4)",
            )
    with op.batch_alter_table("hangar_airfields", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_hangar_airfields_created_by_user_id"))
    op.drop_table("hangar_airfields")
