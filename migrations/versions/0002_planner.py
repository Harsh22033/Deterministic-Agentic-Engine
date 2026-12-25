"""Read planner telemetry. No changes to business tables or ledgers."""

from alembic import op

revision = "0002"
down_revision = "0001"
branch_labels = depends_on = None


def upgrade():
    op.execute("""CREATE TABLE planner_runs (
        id VARCHAR(36) PRIMARY KEY, actor VARCHAR(128) NOT NULL, status TEXT NOT NULL,
        decision TEXT, error_code TEXT, metrics JSON NOT NULL,
        created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
        updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP)""")
    op.execute("CREATE INDEX planner_actor ON planner_runs(actor,created_at)")
    op.execute("""CREATE TABLE planner_tasks (
        run_id VARCHAR(36) REFERENCES planner_runs(id), task_id INTEGER NOT NULL,
        tool TEXT NOT NULL, dependencies JSON NOT NULL, status TEXT NOT NULL,
        execution_id VARCHAR(64) REFERENCES tool_executions(id), error_code TEXT, elapsed_ms FLOAT,
        updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
        PRIMARY KEY (run_id,task_id))""")
    op.execute("""CREATE TABLE planner_evaluations (
        run_id VARCHAR(36) PRIMARY KEY REFERENCES planner_runs(id), suite TEXT NOT NULL,
        case_id TEXT NOT NULL, scores JSON NOT NULL, created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
        UNIQUE (suite,case_id))""")
    op.execute(
        "GRANT INSERT,SELECT,UPDATE ON planner_runs, planner_tasks TO agent_user"
    )
    op.execute("GRANT INSERT,SELECT ON planner_evaluations TO agent_user")


def downgrade():
    raise RuntimeError("Forward only. Preserve execution history.")
