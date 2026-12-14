"""Archive full IMAP messages and their mailbox locations."""
from alembic import op
import sqlalchemy as sa

revision = "9c4d7e8a2b11"
down_revision = "40df926ea561"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("emails", sa.Column("imap_identifiers", sa.JSON(), nullable=True))
    op.add_column("emails", sa.Column("raw_archive_path", sa.String(length=2048), nullable=True))
    op.create_table(
        "email_mailboxes",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("email_id", sa.Integer(), sa.ForeignKey("emails.id", ondelete="CASCADE"), nullable=False),
        sa.Column("folder", sa.String(length=1024), nullable=False),
        sa.Column("uid", sa.BigInteger(), nullable=False),
        sa.Column("uid_validity", sa.BigInteger(), nullable=False),
        sa.Column("is_read", sa.Boolean(), nullable=False),
        sa.Column("last_seen_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("folder", "uid_validity", "uid", name="uq_email_mailbox"),
    )
    op.create_index("ix_email_mailboxes_email_id", "email_mailboxes", ["email_id"])
    op.create_index("ix_email_mailboxes_folder", "email_mailboxes", ["folder"])


def downgrade() -> None:
    op.drop_index("ix_email_mailboxes_folder", table_name="email_mailboxes")
    op.drop_index("ix_email_mailboxes_email_id", table_name="email_mailboxes")
    op.drop_table("email_mailboxes")
    op.drop_column("emails", "raw_archive_path")
    op.drop_column("emails", "imap_identifiers")
