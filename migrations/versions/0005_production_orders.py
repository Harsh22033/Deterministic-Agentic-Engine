"""Add independent synthetic production-order tracking and read access."""

import sqlalchemy as sa
from alembic import op

revision = "0005"
down_revision = "0004"
branch_labels = depends_on = None


def upgrade():
    op.create_table(
        "production_orders",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("sales_order_id", sa.String(64), nullable=True),
        sa.Column("part_code", sa.String(64), nullable=True),
        sa.Column("product", sa.String(255), nullable=False),
        sa.Column("planned_quantity", sa.Numeric(15, 3), nullable=False),
        sa.Column(
            "completed_quantity",
            sa.Numeric(15, 3),
            nullable=False,
            server_default="0",
        ),
        sa.Column("start_date", sa.Date(), nullable=False),
        sa.Column("expected_completion_date", sa.Date(), nullable=False),
        sa.Column("status", sa.String(128), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.ForeignKeyConstraint(["sales_order_id"], ["sales_orders.id"]),
        sa.ForeignKeyConstraint(["part_code"], ["parts.code"]),
        sa.CheckConstraint(
            "planned_quantity > 0 AND completed_quantity >= 0 "
            "AND completed_quantity <= planned_quantity",
            name="ck_production_quantity_bounds",
        ),
        sa.CheckConstraint(
            "status IN ('planned','in_progress','completed','on_hold','cancelled')",
            name="ck_production_status",
        ),
    )
    op.create_index("ix_production_orders_sales_order_id", "production_orders", ["sales_order_id"])
    op.create_index("ix_production_orders_part_code", "production_orders", ["part_code"])
    op.create_index("ix_production_orders_product", "production_orders", ["product"])
    op.create_index("ix_production_orders_expected_completion_date", "production_orders", ["expected_completion_date"])
    op.create_index("ix_production_orders_status", "production_orders", ["status"])
    op.create_index(
        "ix_production_status_due",
        "production_orders",
        ["status", "expected_completion_date"],
    )
    op.execute(
        """
        WITH picked AS (
            SELECT row_number() OVER (ORDER BY o.id)::integer AS rn,
                   o.id AS sales_order_id, p.code AS part_code, p.name AS product,
                   greatest(l.quantity, 1::numeric) AS planned_quantity
            FROM sales_orders o
            JOIN LATERAL (
                SELECT sol.part_code, sol.quantity
                FROM sales_order_lines sol
                WHERE sol.order_id=o.id AND sol.active
                ORDER BY sol.part_code LIMIT 1
            ) l ON true
            JOIN parts p ON p.code=l.part_code
            ORDER BY o.id
            LIMIT 180
        ), assigned AS (
            SELECT *, CASE
                WHEN rn <= 35 THEN 'completed'
                WHEN rn <= 85 THEN 'in_progress'
                WHEN rn <= 115 THEN 'on_hold'
                WHEN rn <= 160 THEN 'planned'
                ELSE 'cancelled'
            END AS status
            FROM picked
        )
        INSERT INTO production_orders
            (id, sales_order_id, part_code, product, planned_quantity,
             completed_quantity, start_date, expected_completion_date, status)
        SELECT 'PROD-' || lpad(rn::text, 4, '0'), sales_order_id, part_code,
               product, planned_quantity,
               CASE
                   WHEN status='completed' THEN planned_quantity
                   WHEN status='in_progress' THEN planned_quantity * ((25 + rn % 50)::numeric / 100)
                   WHEN status='on_hold' THEN planned_quantity * 0.4
                   WHEN status='cancelled' THEN planned_quantity * 0.15
                   ELSE 0
               END,
               CASE WHEN status='planned' THEN current_date + 2 ELSE current_date - 14 END,
               CASE
                   WHEN status='completed' THEN current_date - 4
                   WHEN status='in_progress' AND rn <= 45 THEN current_date - 3
                   WHEN status='in_progress' THEN current_date + 8
                   WHEN status='on_hold' THEN current_date + 4
                   WHEN status='planned' THEN current_date + 20
                   ELSE current_date - 1
               END,
               status
        FROM assigned
        """
    )
    op.execute("GRANT SELECT ON production_orders TO agent_user")


def downgrade():
    raise RuntimeError("Forward only. Preserve production execution history.")
