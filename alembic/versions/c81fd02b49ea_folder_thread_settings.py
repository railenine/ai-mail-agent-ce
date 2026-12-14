"""Store ordered per-folder conversation rules independently of membership."""
from alembic import op
import sqlalchemy as sa

revision = "c81fd02b49ea"
down_revision = "2b9b01fb5a21"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table("folder_thread_settings",
        sa.Column("scope_key", sa.String(64), primary_key=True),
        sa.Column("path", sa.String(1024)),
        sa.Column("agent_folder_id", sa.Integer(), sa.ForeignKey("agent_folders.id", ondelete="CASCADE")),
        sa.Column("mode", sa.String(10), nullable=False),
        sa.Column("rules", sa.JSON(), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False))
    op.create_index("ix_folder_thread_settings_agent_folder_id", "folder_thread_settings", ["agent_folder_id"])


def downgrade():
    op.drop_table("folder_thread_settings")
