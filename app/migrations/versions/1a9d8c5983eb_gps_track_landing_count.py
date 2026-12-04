"""GPS track landing count, touch-and-goes included

Adds gps_tracks.landing_count (services.gps_link.track_landings), set
whenever a track is saved. Existing tracks keep NULL — no backfill: their
stored points are thinned to at most 500 and carry no times, so the few
seconds a touch-and-go spends on the runway are usually not among them, and
a count without its touch-and-goes would flag correctly logged flights. The
data checks skip a track without a count.

Revision ID: 1a9d8c5983eb
Revises: 63f26d153396
Create Date: 2026-12-04 00:00:00.000000
"""

import sqlalchemy as sa
from alembic import op

revision = "1a9d8c5983eb"
down_revision = "63f26d153396"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("gps_tracks", schema=None) as batch_op:
        batch_op.add_column(sa.Column("landing_count", sa.Integer(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("gps_tracks", schema=None) as batch_op:
        batch_op.drop_column("landing_count")
