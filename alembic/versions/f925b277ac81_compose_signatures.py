"""Mailbox owner's automatic outgoing signature."""

import sqlalchemy as sa
from alembic import op

revision = "f925b277ac81"
down_revision = "87d4f392ab06"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table("compose_signatures",
                    sa.Column("owner", sa.String(64), primary_key=True),
                    sa.Column("text", sa.Text(), nullable=False),
                    sa.Column("enabled", sa.Boolean(), nullable=False),
                    sa.Column("version", sa.Integer(), nullable=False))


def downgrade():
    op.drop_table("compose_signatures")
