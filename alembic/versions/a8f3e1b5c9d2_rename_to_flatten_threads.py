"""rename show_matching_only to flatten_threads

Revision ID: a8f3e1b5c9d2
Revises: 520adda11705
Create Date: 2026-11-23 18:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'a8f3e1b5c9d2'
down_revision: Union[str, None] = '520adda11705'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("agent_folders", schema=None) as batch_op:
        batch_op.alter_column("show_matching_only", new_column_name="flatten_threads")


def downgrade() -> None:
    with op.batch_alter_table("agent_folders", schema=None) as batch_op:
        batch_op.alter_column("flatten_threads", new_column_name="show_matching_only")
