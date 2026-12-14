"""Preserve permanent archive exclusions separately from the live mailbox."""

import sqlalchemy as sa
from alembic import op

revision = "a6c14239e8bd"
down_revision = "f925b277ac81"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("email_reader_headers", sa.Column("original_sha256", sa.String(64)))
    op.create_table("archive_exclusions",
                    sa.Column("account", sa.String(64), primary_key=True),
                    sa.Column("key", sa.String(71), primary_key=True))
    op.create_table("excluded_mailboxes",
                    sa.Column("account", sa.String(64), primary_key=True),
                    sa.Column("folder", sa.String(1024), primary_key=True),
                    sa.Column("uid_validity", sa.BigInteger(), primary_key=True),
                    sa.Column("uid", sa.BigInteger(), primary_key=True),
                    sa.Column("is_read", sa.Boolean(), nullable=False))
    op.create_table("archive_cleanup",
                    sa.Column("email_id", sa.Integer(), primary_key=True, autoincrement=False),
                    sa.Column("digest", sa.String(64), nullable=True))


def downgrade():
    op.drop_column("email_reader_headers", "original_sha256")
    op.drop_table("archive_cleanup")
    op.drop_table("excluded_mailboxes")
    op.drop_table("archive_exclusions")
