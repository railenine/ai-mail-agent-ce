"""agent folders parent_id for nesting

Revision ID: 7385124cc3b7
Revises: b3f1a6c9d720
Create Date: 2026-11-23 17:00:06.732402

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '7385124cc3b7'
down_revision: Union[str, None] = 'b3f1a6c9d720'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table('agent_folders', schema=None) as batch_op:
        batch_op.add_column(sa.Column('parent_id', sa.Integer(), nullable=True))
        batch_op.create_foreign_key('fk_agent_folders_parent', 'agent_folders', ['parent_id'], ['id'], ondelete='CASCADE')
        batch_op.create_index('ix_agent_folders_parent_id', ['parent_id'])


def downgrade() -> None:
    with op.batch_alter_table('agent_folders', schema=None) as batch_op:
        batch_op.drop_index('ix_agent_folders_parent_id')
        batch_op.drop_constraint('fk_agent_folders_parent', type_='foreignkey')
        batch_op.drop_column('parent_id')
