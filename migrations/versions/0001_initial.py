"""Immutable snapshot of the first industrial schema."""

from pathlib import Path

from alembic import op

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None


def upgrade():
    for statement in (
        Path(__file__).with_suffix(".ddl").read_text().split("\n-- next\n")
    ):
        op.execute(statement.strip())


def downgrade():
    raise RuntimeError("Forward-only migration. Retain business and event history.")
