"""GPS track overview bounds: the box a map's camera plan needs

Adds gps_tracks.overview_bounds (services.track_overview) and fills it from
each track's stored overview; new and changed tracks get theirs when saved.

Revision ID: 9ae538697bac
Revises: 161432d8147d
Create Date: 2026-12-05 00:00:00.000000
"""

import sqlalchemy as sa
from alembic import op

revision = "9ae538697bac"
down_revision = "161432d8147d"
branch_labels = None
depends_on = None


def upgrade() -> None:
    from services.track_overview import (  # pyright: ignore[reportMissingImports]
        overview_bounds,
    )

    with op.batch_alter_table("gps_tracks", schema=None) as batch_op:
        batch_op.add_column(sa.Column("overview_bounds", sa.JSON(), nullable=True))
    tracks = sa.table(
        "gps_tracks",
        sa.column("id", sa.Integer),
        sa.column("overview", sa.JSON),
        sa.column("overview_bounds", sa.JSON),
    )
    conn = op.get_bind()
    rows = conn.execute(
        sa.select(tracks.c.id, tracks.c.overview).where(tracks.c.overview.isnot(None))
    ).all()
    for track_id, overview in rows:
        conn.execute(
            tracks.update()
            .where(tracks.c.id == track_id)
            .values(overview_bounds=overview_bounds(overview))
        )


def downgrade() -> None:
    with op.batch_alter_table("gps_tracks", schema=None) as batch_op:
        batch_op.drop_column("overview_bounds")
