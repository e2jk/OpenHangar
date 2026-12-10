"""Add pilot-owned flight debriefs (#673)."""

import sqlalchemy as sa
from alembic import op

revision = "52cd4f9e1b56"
down_revision = "4abe1699988b"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "flight_debriefs",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column(
            "user_id",
            sa.Integer,
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "flight_id",
            sa.Integer,
            sa.ForeignKey("flights.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("surprise", sa.String(500)),
        sa.Column("workload", sa.String(500)),
        sa.Column("skill", sa.String(500)),
        sa.Column("decision", sa.String(500)),
        sa.Column("goal", sa.String(500)),
        sa.Column("goal_completed_at", sa.DateTime(timezone=True)),
        sa.UniqueConstraint("user_id", "flight_id", name="uq_flight_debrief_author"),
    )
    op.create_index("ix_flight_debriefs_flight_id", "flight_debriefs", ["flight_id"])


def downgrade() -> None:
    op.drop_table("flight_debriefs")
