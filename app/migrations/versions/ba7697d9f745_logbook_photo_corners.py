"""Page corners placed by hand on a logbook photo (#888)."""

import sqlalchemy as sa
from alembic import op

revision = "ba7697d9f745"
down_revision = "6ac4ac3beaf3"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("logbook_photos", sa.Column("corners", sa.JSON, nullable=True))


def downgrade() -> None:
    op.drop_column("logbook_photos", "corners")
