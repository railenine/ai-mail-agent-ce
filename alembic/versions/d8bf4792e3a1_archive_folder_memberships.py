"""Keep known folders and archive trash state independent of the provider."""

from alembic import op
import sqlalchemy as sa

revision = "d8bf4792e3a1"
down_revision = "ce24a1398f01"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("emails", sa.Column("archive_trashed_at", sa.DateTime(timezone=True), nullable=True))
    op.create_table(
        "archived_folder_memberships",
        sa.Column("email_id", sa.Integer(), sa.ForeignKey("emails.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("folder", sa.String(1024), primary_key=True),
        sa.Column("is_read", sa.Boolean(), nullable=False),
    )
    op.create_index("ix_archived_folder_memberships_folder", "archived_folder_memberships", ["folder"])
    op.execute("""
        INSERT INTO archived_folder_memberships (email_id, folder, is_read)
        SELECT email_id, folder, is_read FROM (
            SELECT email_id, folder, is_read, ROW_NUMBER() OVER (
                PARTITION BY email_id, folder ORDER BY last_seen_at DESC, id DESC
            ) AS position
            FROM email_mailboxes
        ) AS known_locations WHERE position = 1
    """)


def downgrade() -> None:
    op.drop_table("archived_folder_memberships")
    op.drop_column("emails", "archive_trashed_at")
