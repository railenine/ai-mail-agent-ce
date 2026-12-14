"""Remember the last observed live membership across incomplete folder scans."""

from alembic import op
import sqlalchemy as sa

revision = "c91d47be20af"
down_revision = "76ab924dd531"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("archived_folder_memberships", sa.Column("last_live_epoch", sa.BigInteger(), nullable=True))
    op.execute("""
        UPDATE archived_folder_memberships
        SET last_live_epoch = (
            SELECT CASE WHEN COUNT(*) > 1 THEN 0 ELSE MAX(m.uid_validity) END
            FROM email_mailboxes m
            WHERE m.email_id = archived_folder_memberships.email_id AND m.folder = archived_folder_memberships.folder
        )
    """)


def downgrade():
    op.drop_column("archived_folder_memberships", "last_live_epoch")
