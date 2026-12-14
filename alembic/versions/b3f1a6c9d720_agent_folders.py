"""Add saved agent folders with archive filters."""
from alembic import op
import sqlalchemy as sa

revision = "b3f1a6c9d720"
down_revision = "9c4d7e8a2b11"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "agent_folders",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("name", sa.String(length=100), nullable=False, unique=True),
        sa.Column("match", sa.String(length=3), nullable=False),
        sa.Column("filters", sa.JSON(), nullable=False),
        sa.Column("create_in_imap", sa.Boolean(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("agent_folders")
