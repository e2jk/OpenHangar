"""Hash existing aircraft share links and add optional expiry."""

import hashlib
import secrets

import sqlalchemy as sa
from alembic import op

revision = "96b0f074e95a"
down_revision = "6e5f170f5982"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("share_tokens") as table:
        table.alter_column("token", existing_type=sa.String(16), type_=sa.String(64))
        table.add_column(sa.Column("expires_at", sa.DateTime(timezone=True)))
    bind = op.get_bind()
    rows = bind.execute(sa.text("SELECT id, token FROM share_tokens")).all()
    for token_id, token in rows:
        bind.execute(
            sa.text("UPDATE share_tokens SET token = :token WHERE id = :id"),
            {"token": hashlib.sha256(token.encode()).hexdigest(), "id": token_id},
        )


def downgrade() -> None:
    # Original tokens cannot be reconstructed from the stored digests.
    # Rotate them before restoring the old schema and revoke every link.
    bind = op.get_bind()
    rows = bind.execute(sa.text("SELECT id FROM share_tokens")).all()
    for (token_id,) in rows:
        bind.execute(
            sa.text(
                "UPDATE share_tokens SET token = :token, "
                "revoked_at = COALESCE(revoked_at, CURRENT_TIMESTAMP) WHERE id = :id"
            ),
            {"token": secrets.token_urlsafe(12), "id": token_id},
        )
    with op.batch_alter_table("share_tokens") as table:
        table.alter_column("token", existing_type=sa.String(64), type_=sa.String(16))
        table.drop_column("expires_at")
