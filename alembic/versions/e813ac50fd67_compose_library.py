"""Store the editor library separately from the active signature and drafts."""

from alembic import op
import sqlalchemy as sa

revision = "e813ac50fd67"
down_revision = "d47c6849a209"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "compose_libraries",
        sa.Column("owner", sa.String(64), primary_key=True),
        sa.Column("templates", sa.JSON(), nullable=False),
        sa.Column("signatures", sa.JSON(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
    )


def downgrade():
    op.drop_table("compose_libraries")
