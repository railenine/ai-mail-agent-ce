"""Persist favorite messages and local marks awaiting IMAP import."""
from alembic import op
import sqlalchemy as sa

revision = "2b9b01fb5a21"
down_revision = "b615a8d2037e"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("emails", sa.Column("is_favorite", sa.Boolean(), server_default=sa.false(), nullable=False))
    op.create_index("ix_emails_marks", "emails", ["id"],
                    postgresql_where=sa.text("is_favorite IS TRUE OR follow_up IS NOT NULL"),
                    sqlite_where=sa.text("is_favorite IS 1 OR follow_up IS NOT NULL"))
    op.create_table("live_mail_marks",
        sa.Column("account", sa.String(64), primary_key=True),
        sa.Column("folder", sa.String(1024), primary_key=True),
        sa.Column("epoch", sa.BigInteger(), primary_key=True),
        sa.Column("uid", sa.BigInteger(), primary_key=True),
        sa.Column("is_favorite", sa.Boolean(), nullable=False),
        sa.Column("follow_up", sa.String(16)),
        sa.Column("subject", sa.String(500), nullable=False),
        sa.Column("sender", sa.String(255), nullable=False),
        sa.Column("received_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("unread", sa.Boolean(), nullable=False))


def downgrade():
    op.drop_table("live_mail_marks")
    op.drop_index("ix_emails_marks", table_name="emails")
    op.drop_column("emails", "is_favorite")
