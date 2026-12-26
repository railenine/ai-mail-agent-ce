"""Private planner metadata, waits and optional draft choices."""

import sqlalchemy as sa
from alembic import op

revision = "c719e305f8bd"
down_revision = "b560a3cd12ff"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("compose_drafts", sa.Column("wait_email", sa.String(320)))
    op.add_column("compose_drafts", sa.Column("wait_date", sa.Date()))
    op.add_column("compose_drafts", sa.Column("wait_timezone", sa.String(80)))
    op.create_table(
        "mail_plans",
        sa.Column("owner", sa.String(64), primary_key=True),
        sa.Column("key", sa.String(72), primary_key=True),
        sa.Column("email_id", sa.Integer(), sa.ForeignKey("emails.id", ondelete="CASCADE")),
        sa.Column("folder", sa.String(1024)),
        sa.Column("epoch", sa.BigInteger()),
        sa.Column("uid", sa.BigInteger()),
        sa.Column("due_date", sa.Date()),
        sa.Column("remind_at", sa.DateTime(timezone=True)),
        sa.Column("timezone", sa.String(80)),
        sa.Column("until", sa.DateTime(timezone=True)),
        sa.Column("muted", sa.Boolean(), nullable=False),
        sa.Column("quiet_thread", sa.Boolean(), nullable=False),
        sa.Column("origin_folder", sa.String(1024)),
    )
    op.create_index("ix_mail_plans_email_id", "mail_plans", ["email_id"])
    op.create_table(
        "reply_waits",
        sa.Column("message_id", sa.String(255), primary_key=True),
        sa.Column("owner", sa.String(64), nullable=False),
        sa.Column("email_id", sa.Integer(), sa.ForeignKey("emails.id", ondelete="SET NULL")),
        sa.Column("recipient", sa.String(320), nullable=False),
        sa.Column("remind_on", sa.Date(), nullable=False),
        sa.Column("timezone", sa.String(80), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("ended_at", sa.DateTime(timezone=True)),
        sa.Column("reply_id", sa.Integer(), sa.ForeignKey("emails.id", ondelete="SET NULL")),
        sa.Column("cursor", sa.Integer(), nullable=False),
    )
    for name in ("owner", "email_id"):
        op.create_index("ix_reply_waits_" + name, "reply_waits", [name])


def downgrade():
    op.drop_table("reply_waits")
    op.drop_table("mail_plans")
    for field in ("wait_email", "wait_date", "wait_timezone"):
        op.drop_column("compose_drafts", field)
