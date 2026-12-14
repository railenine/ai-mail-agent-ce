"""Store original reader headers for newly monitored messages."""

import sqlalchemy as sa
from alembic import op

revision = "ce24a1398f01"
down_revision = "a8f3e1b5c9d2"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "email_reader_headers",
        sa.Column("email_id", sa.Integer(), sa.ForeignKey("emails.id", ondelete="CASCADE"),
                  primary_key=True, autoincrement=False),
        sa.Column("subject", sa.Text(), nullable=True),
        sa.Column("to_addresses", sa.JSON(none_as_null=True), nullable=True),
        sa.Column("cc_addresses", sa.JSON(none_as_null=True), nullable=True),
    )


def downgrade() -> None:
    op.drop_table("email_reader_headers")
