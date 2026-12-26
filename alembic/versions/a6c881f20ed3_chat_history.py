"""Keep completed Hermes chats in the owner's panel database."""
from alembic import op
import sqlalchemy as sa

revision = "a6c881f20ed3"
down_revision = "e813ac50fd67"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "chat_exchanges",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("owner", sa.String(64), nullable=False),
        sa.Column("job_id", sa.String(36), nullable=False, unique=True),
        sa.Column("email_id", sa.Integer(), sa.ForeignKey("emails.id", ondelete="CASCADE")),
        sa.Column("context", sa.JSON(), nullable=False),
        sa.Column("result", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sqlite_autoincrement=True,
    )
    op.create_index("ix_chat_exchanges_owner_email_id", "chat_exchanges", ["owner", "email_id", "id"])


def downgrade():
    op.drop_table("chat_exchanges")
