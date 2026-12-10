"""Save author-owned pre-flight assessments (#842)."""

import sqlalchemy as sa
from alembic import op

revision = "6ac4ac3beaf3"
down_revision = "52cd4f9e1b56"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "pilot_preflight_checks",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column(
            "user_id",
            sa.Integer,
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "aircraft_id", sa.Integer, sa.ForeignKey("aircraft.id", ondelete="SET NULL")
        ),
        sa.Column(
            "flight_id", sa.Integer, sa.ForeignKey("flights.id", ondelete="SET NULL")
        ),
        sa.Column("captured_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("saved_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("answers", sa.JSON, nullable=False),
        sa.Column("snapshot", sa.JSON, nullable=False),
        sa.Column("borderline_flag", sa.Boolean, nullable=False),
        sa.UniqueConstraint("user_id", "flight_id", name="uq_preflight_author_flight"),
    )
    op.create_index("ix_preflight_flight_id", "pilot_preflight_checks", ["flight_id"])
    op.create_index(
        "ix_preflight_aircraft_id", "pilot_preflight_checks", ["aircraft_id"]
    )


def downgrade() -> None:
    op.drop_table("pilot_preflight_checks")
