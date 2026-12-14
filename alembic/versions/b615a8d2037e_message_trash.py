"""Short-lived confirmations and independent archive/IMAP trash receipts."""

import sqlalchemy as sa
from alembic import op

revision = "b615a8d2037e"
down_revision = "a9206fb7d841"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "message_trash_items",
        sa.Column("token", sa.String(32), primary_key=True),
        sa.Column("owner", sa.String(64), nullable=False),
        sa.Column("expires", sa.BigInteger(), nullable=False),
        sa.Column("archive_id", sa.Integer(), sa.ForeignKey("emails.id", ondelete="SET NULL")),
        sa.Column("location", sa.JSON(none_as_null=True)),
        sa.Column("archive_done", sa.Boolean(), nullable=False),
        sa.Column("imap_status", sa.String(10), nullable=False),
    )
    op.create_index("ix_message_trash_items_expires", "message_trash_items", ["expires"])


def downgrade():
    op.drop_table("message_trash_items")
