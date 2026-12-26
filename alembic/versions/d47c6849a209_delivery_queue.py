"""Persist the schedule on the versioned draft that owns its delivery receipt."""

from alembic import op
import sqlalchemy as sa

revision = "d47c6849a209"
down_revision = "c719e305f8bd"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("compose_drafts", sa.Column("scheduled_at", sa.DateTime(timezone=True)))
    op.add_column("compose_drafts", sa.Column("timezone", sa.String(80)))
    op.add_column("compose_drafts", sa.Column("delivery_identity", sa.String(64)))
    op.create_index("ix_compose_queue", "compose_drafts", ["owner", "status", "scheduled_at", "id"])


def downgrade():
    op.drop_index("ix_compose_queue", table_name="compose_drafts")
    for field in ("delivery_identity", "timezone", "scheduled_at"):
        op.drop_column("compose_drafts", field)
