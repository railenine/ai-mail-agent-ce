"""Independent importance mark on mail and pending IMAP identities."""

import sqlalchemy as sa
from alembic import op

revision = "b560a3cd12ff"
down_revision = "a6c14239e8bd"
branch_labels = None
depends_on = None


def upgrade():
    for table in ("emails", "live_mail_marks"):
        op.add_column(table, sa.Column("is_important", sa.Boolean(), nullable=False, server_default=sa.false()))
    op.create_index("ix_emails_important", "emails", ["id"],
                    postgresql_where=sa.text("is_important IS TRUE"), sqlite_where=sa.text("is_important IS 1"))


def downgrade():
    op.drop_index("ix_emails_important", table_name="emails")
    for table in ("emails", "live_mail_marks"):
        op.drop_column(table, "is_important")
