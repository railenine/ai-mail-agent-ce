"""Clear retired automatic categories, importance and suggested actions."""

from alembic import op

revision = "d2f74a9b6301"
down_revision = "8a0f4e21c76d"
branch_labels = None
depends_on = None


def upgrade():
    op.execute(
        "UPDATE emails SET classification = NULL, category = NULL, importance = NULL, is_classified = false "
        "WHERE classification IS NOT NULL OR category IS NOT NULL OR importance IS NOT NULL OR is_classified"
    )


def downgrade():
    # The schema is unchanged. Historical label values can only be recovered from a backup.
    pass
