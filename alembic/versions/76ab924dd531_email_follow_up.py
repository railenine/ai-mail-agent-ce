"""Store an optional owner-managed follow-up status for each archived email."""

from alembic import op
import sqlalchemy as sa


revision = "76ab924dd531"
down_revision = "f176ac93ed20"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("emails", sa.Column(
        "follow_up", sa.String(16), sa.CheckConstraint("follow_up IN ('todo', 'in_progress', 'done')"), nullable=True,
    ))


def downgrade():
    op.drop_column("emails", "follow_up")
