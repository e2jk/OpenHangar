"""Store the logbook reader's proposals on pending logbook updates (#695)."""

import sqlalchemy as sa
from alembic import op

revision = "11b8918c467a"
down_revision = "3b2c4fc256da"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("logbook_photo_updates") as batch:
        batch.add_column(sa.Column("reading_status", sa.String(16), nullable=True))
        batch.add_column(sa.Column("reading_error", sa.String(32), nullable=True))
        batch.add_column(sa.Column("reading_result", sa.Text(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("logbook_photo_updates") as batch:
        batch.drop_column("reading_result")
        batch.drop_column("reading_error")
        batch.drop_column("reading_status")
