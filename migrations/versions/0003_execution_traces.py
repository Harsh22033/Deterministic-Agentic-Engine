"""Persist actor-scoped structured execution traces and task evidence."""

from alembic import op

revision = "0003"
down_revision = "0002"
branch_labels = depends_on = None


def upgrade():
    op.execute("ALTER TABLE planner_runs ADD COLUMN input TEXT")
    op.execute("ALTER TABLE planner_runs ADD COLUMN intent JSON")
    op.execute("ALTER TABLE planner_runs ADD COLUMN route JSON")
    op.execute("ALTER TABLE planner_runs ADD COLUMN candidate_tools JSON")
    op.execute("ALTER TABLE planner_runs ADD COLUMN planner_output JSON")
    op.execute("ALTER TABLE planner_runs ADD COLUMN validated_plan JSON")
    op.execute("ALTER TABLE planner_runs ADD COLUMN trace JSON NOT NULL DEFAULT '{}'::json")
    op.execute("ALTER TABLE planner_runs ADD COLUMN final_answer TEXT")
    op.execute("ALTER TABLE planner_runs ADD COLUMN path TEXT")
    op.execute("ALTER TABLE planner_tasks ADD COLUMN arguments JSON")
    op.execute("ALTER TABLE planner_tasks ADD COLUMN result JSON")
    op.execute("GRANT UPDATE ON planner_runs, planner_tasks TO agent_user")


def downgrade():
    raise RuntimeError("Forward only. Preserve execution history.")
