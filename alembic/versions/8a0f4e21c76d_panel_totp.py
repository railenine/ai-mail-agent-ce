"""Track short-lived sign-in challenges and one-use authenticator codes."""
from alembic import op
import sqlalchemy as sa

revision = "8a0f4e21c76d"
down_revision = "4e722c1b09af"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table("panel_challenges", sa.Column("digest", sa.String(64), primary_key=True),
                    sa.Column("target", sa.String(64), nullable=False),
                    sa.Column("expires_at", sa.BigInteger(), nullable=False))
    op.create_index("ix_panel_challenges_expires_at", "panel_challenges", ["expires_at"])
    op.create_table("panel_totp_counters", sa.Column("key_id", sa.String(64), primary_key=True),
                    sa.Column("last_step", sa.BigInteger(), nullable=False),
                    sa.Column("window_start", sa.BigInteger(), nullable=False),
                    sa.Column("attempts", sa.BigInteger(), nullable=False))


def downgrade():
    op.drop_table("panel_totp_counters")
    op.drop_table("panel_challenges")
