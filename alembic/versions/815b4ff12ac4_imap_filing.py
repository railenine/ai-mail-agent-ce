"""Persist opted-in server filing, per-mailbox progress and successful moves."""
from alembic import op
import sqlalchemy as sa

revision = "815b4ff12ac4"
down_revision = "d5607ba23f1a"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "imap_filing_configs",
        sa.Column("account", sa.String(64), primary_key=True),
        sa.Column("revision", sa.Integer, nullable=False),
        sa.Column("rules", sa.JSON, nullable=False),
        sa.Column("destination_epochs", sa.JSON, nullable=False),
        sa.Column("next_after_folder", sa.String(1024)),
        sa.Column("last_error", sa.String(64)),
        sa.Column("last_error_folder", sa.String(1024)),
        sa.Column("last_error_uid", sa.BigInteger),
    )
    op.create_table(
        "imap_filing_cursors",
        sa.Column("account", sa.String(64), sa.ForeignKey("imap_filing_configs.account", ondelete="CASCADE"), primary_key=True),
        sa.Column("source_folder", sa.String(1024), primary_key=True),
        sa.Column("revision", sa.Integer, nullable=False),
        sa.Column("uid_validity", sa.BigInteger, nullable=False),
        sa.Column("last_uid", sa.BigInteger, nullable=False),
    )
    op.create_table(
        "imap_filing_receipts",
        sa.Column("account", sa.String(64), sa.ForeignKey("imap_filing_configs.account", ondelete="CASCADE"), primary_key=True),
        sa.Column("email_id", sa.Integer, sa.ForeignKey("emails.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("revision", sa.Integer, nullable=False),
        sa.Column("state", sa.String(12), nullable=False, server_default="confirmed"),
        sa.Column("source_folder", sa.String(1024)),
        sa.Column("source_uid", sa.BigInteger),
    )
    op.create_index("ix_imap_filing_receipts_state", "imap_filing_receipts", ["account", "state", "revision"])


def downgrade():
    op.drop_table("imap_filing_receipts")
    op.drop_table("imap_filing_cursors")
    op.drop_table("imap_filing_configs")
