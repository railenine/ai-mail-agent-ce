"""Keep owner browser sessions independently revocable across restarts."""
from alembic import op
import sqlalchemy as sa

revision = "4e722c1b09af"
down_revision = "c91d47be20af"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table("panel_sessions", sa.Column("digest", sa.String(64), primary_key=True),
                    sa.Column("expires_at", sa.BigInteger(), nullable=False))


def downgrade():
    op.drop_table("panel_sessions")
