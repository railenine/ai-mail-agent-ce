"""Keep uploaded draft files until the draft is discarded or delivered."""

import sqlalchemy as sa
from alembic import op


revision = "d715ce202a91"
down_revision = "b507ac712ef3"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "compose_draft_files",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("draft_id", sa.String(36), sa.ForeignKey("compose_drafts.id", ondelete="CASCADE"), nullable=False),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.Column("name", sa.String(255), nullable=False),
        sa.Column("size", sa.Integer(), nullable=False),
        sa.Column("payload", sa.LargeBinary(), nullable=False),
    )
    op.create_index("ix_compose_draft_files_draft_id", "compose_draft_files", ["draft_id"])


def downgrade():
    op.drop_table("compose_draft_files")
