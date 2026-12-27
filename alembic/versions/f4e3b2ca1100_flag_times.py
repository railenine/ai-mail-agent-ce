"""Preserve original flag times when known. Never infer them from receipt."""
from alembic import op
import sqlalchemy as sa

revision = "f4e3b2ca1100"
down_revision = "a6c881f20ed3"
branch_labels = None
depends_on = None


def upgrade():
    for table in ("emails", "live_mail_marks"):
        op.add_column(table, sa.Column("flagged_at", sa.DateTime(timezone=True), nullable=True))
        op.add_column(table, sa.Column("changed_at", sa.DateTime(timezone=True), nullable=True))
        op.add_column(table, sa.Column("flag_version", sa.String(32), nullable=True))


def downgrade():
    for table in ("live_mail_marks", "emails"):
        for column in ("flag_version", "changed_at", "flagged_at"):
            op.drop_column(table, column)
