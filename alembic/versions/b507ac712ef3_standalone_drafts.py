"""Support the owner's standalone draft list."""

from alembic import op


revision = "b507ac712ef3"
down_revision = "815b4ff12ac4"
branch_labels = None
depends_on = None


def upgrade():
    op.create_index("ix_compose_drafts_owner_mode_updated", "compose_drafts",
                    ["owner", "mode", "updated_at", "id"])


def downgrade():
    op.drop_index("ix_compose_drafts_owner_mode_updated", table_name="compose_drafts")
