"""GPS stop suggestions a pilot dismissed as "not a stop" (#635)."""

import sqlalchemy as sa
from alembic import op

revision = "161432d8147d"
down_revision = "bd7c822805f9"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "passport_gps_stop_dismissals",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "user_id",
            sa.Integer(),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "airfield_id",
            sa.Integer(),
            sa.ForeignKey("passport_airfield_identities.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "flight_id",
            sa.Integer(),
            sa.ForeignKey("flights.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.UniqueConstraint("user_id", "airfield_id", "flight_id"),
    )
    for column in ("user_id", "airfield_id", "flight_id"):
        op.create_index(
            f"ix_passport_gps_stop_dismissals_{column}",
            "passport_gps_stop_dismissals",
            [column],
        )


def downgrade() -> None:
    op.drop_table("passport_gps_stop_dismissals")
