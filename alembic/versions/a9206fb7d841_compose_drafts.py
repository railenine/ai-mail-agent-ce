"""Owner drafts, delivery claims and durable Sent copy receipts."""

from alembic import op
import sqlalchemy as sa


revision = "a9206fb7d841"
down_revision = "d2f74a9b6301"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "compose_drafts",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("owner", sa.String(64), nullable=False),
        sa.Column("lookup_key", sa.String(64), nullable=False),
        sa.Column("active_key", sa.String(64)),
        sa.Column("source", sa.JSON(), nullable=False),
        sa.Column("source_archive_id", sa.Integer(), sa.ForeignKey("emails.id", ondelete="SET NULL")),
        sa.Column("mode", sa.String(16), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("to", sa.JSON(), nullable=False),
        sa.Column("cc", sa.JSON(), nullable=False),
        sa.Column("bcc", sa.JSON(), nullable=False),
        sa.Column("subject", sa.String(1000), nullable=False),
        sa.Column("body", sa.Text(), nullable=False),
        sa.Column("attachments", sa.JSON(), nullable=False),
        sa.Column("attachment_ids", sa.JSON(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("message_id", sa.String(255), unique=True),
        sa.Column("outgoing", sa.LargeBinary()),
        sa.Column("sent_folder", sa.String(1024)),
        sa.Column("error", sa.String(64)),
        sa.UniqueConstraint("owner", "active_key", "mode", name="uq_compose_active_source_mode"),
    )
    op.create_index("ix_compose_drafts_owner", "compose_drafts", ["owner"])


def downgrade():
    op.drop_table("compose_drafts")
