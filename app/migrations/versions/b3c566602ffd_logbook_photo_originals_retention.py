"""When a logbook-photo update was saved, and its photos' originals moved
to the trash some months later (#890)."""

import sqlalchemy as sa
from alembic import op

revision = "b3c566602ffd"
down_revision = "ba7697d9f745"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "logbook_photo_updates",
        sa.Column("saved_at", sa.DateTime(timezone=True), nullable=True),
    )
    # Updates saved before: their creation is the closest date known.
    op.execute(
        "UPDATE logbook_photo_updates SET saved_at = created_at WHERE status = 'saved'"
    )
    op.add_column(
        "logbook_photos", sa.Column("original_trash", sa.String(160), nullable=True)
    )
    op.add_column(
        "logbook_photos",
        sa.Column("original_trashed_at", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("logbook_photos", "original_trashed_at")
    op.drop_column("logbook_photos", "original_trash")
    op.drop_column("logbook_photo_updates", "saved_at")
