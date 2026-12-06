"""Keep the straightened page image of each logbook photo (#690).

Revision ID: 4abe1699988b
Revises: 067cdda11d66
"""

import sqlalchemy as sa
from alembic import op

revision = "4abe1699988b"
down_revision = "067cdda11d66"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("logbook_photos") as batch:
        batch.add_column(sa.Column("page_filename", sa.String(64), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("logbook_photos") as batch:
        batch.drop_column("page_filename")
