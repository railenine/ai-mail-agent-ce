"""Persist editable formatting alongside the plain-text draft."""

import sqlalchemy as sa
from alembic import op

revision = "87d4f392ab06"
down_revision = "d715ce202a91"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("compose_drafts", sa.Column("body_html", sa.Text(), nullable=True))


def downgrade():
    op.drop_column("compose_drafts", "body_html")
