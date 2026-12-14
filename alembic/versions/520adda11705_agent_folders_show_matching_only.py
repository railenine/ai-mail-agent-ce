"""agent_folders_show_matching_only

Revision ID: 520adda11705
Revises: 7385124cc3b7
Create Date: 2026-11-23 17:57:17.312255

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '520adda11705'
down_revision: Union[str, None] = '7385124cc3b7'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("agent_folders", schema=None) as batch_op:
        batch_op.add_column(sa.Column("show_matching_only", sa.Boolean(), nullable=False, server_default=sa.false()))


def downgrade() -> None:
    with op.batch_alter_table("agent_folders", schema=None) as batch_op:
        batch_op.drop_column("show_matching_only")
