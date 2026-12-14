"""Persist manually created archive folders, including empty folders."""
from alembic import op
import sqlalchemy as sa

revision = "d5607ba23f1a"
down_revision = "c81fd02b49ea"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "archive_physical_folders",
        sa.Column("path", sa.String(1024), primary_key=True),
        sa.Column("delimiter", sa.String(1), nullable=False),
        sa.Column("folder_conflict", sa.Boolean(), nullable=False),
    )


def downgrade():
    op.drop_table("archive_physical_folders")
