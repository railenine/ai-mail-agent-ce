"""Rebuildable incremental archive index. No bodies or attachment bytes."""
from pathlib import Path

from alembic import op

revision = "f6b81d430014"
down_revision = "f4e3b2ca1100"
branch_labels = None
depends_on = None


def _run(script):
    connection = op.get_bind()
    if connection.dialect.name != "postgresql":
        raise RuntimeError("SQLite installations use init_db")
    sql = (Path(__file__).resolve().parents[1] / script).read_text(encoding="ascii")
    for statement in sql.split("-- statement"):
        connection.exec_driver_sql(statement.strip())


def upgrade():
    _run("sync_up.sql")


def downgrade():
    _run("sync_down.sql")
