"""Read-only acceptance checks for either fixed target."""

from sqlalchemy import func, select, text

from .db import MAIN, engine, verify
from .models import Base

CHECKS = {
    "stock": """
        WITH sums AS (
          SELECT warehouse_code,part_code,sum(hand_delta) AS h,sum(reserved_delta) AS r
          FROM inventory_movements GROUP BY warehouse_code,part_code),
        holds AS (
          SELECT warehouse_code,part_code,sum(quantity) AS qty
          FROM inventory_reservations GROUP BY warehouse_code,part_code)
        SELECT count(*) FROM inventory i LEFT JOIN sums USING(warehouse_code,part_code)
        LEFT JOIN holds USING(warehouse_code,part_code)
        WHERE i.on_hand<>coalesce(h,0) OR i.reserved<>coalesce(r,0)
        OR i.reserved<>coalesce(qty,0) OR i.on_hand<i.reserved OR i.reserved<0
    """,
    "sales versions": """
        SELECT count(*) FROM sales_orders o WHERE
        o.version<>(SELECT count(*) FROM order_events e WHERE e.order_id=o.id)
        OR NOT EXISTS (SELECT 1 FROM order_events e WHERE e.order_id=o.id
                        AND e.version=o.version AND e.status=o.status)
    """,
    "purchase versions": """
        SELECT count(*) FROM purchase_orders o WHERE
        o.version<>(SELECT count(*) FROM order_events e WHERE e.purchase_id=o.id)
        OR NOT EXISTS (SELECT 1 FROM order_events e WHERE e.purchase_id=o.id
                        AND e.version=o.version AND e.status=o.status)
    """,
    "line allocations": """
        SELECT count(*) FROM sales_order_lines l JOIN sales_orders o ON o.id=l.order_id
        LEFT JOIN inventory_reservations r ON l.order_id=r.order_id AND l.part_code=r.part_code
        WHERE coalesce(r.quantity,0)<>CASE WHEN l.active AND o.status IN ('reserved','partial')
                    THEN l.quantity-l.shipped ELSE 0 END
    """,
}


def reconcile(conn):
    for name, query in CHECKS.items():
        errors = conn.scalar(text(query))
        if errors:
            raise RuntimeError(f"{name}: {errors} mismatches")


def main():
    with (
        engine().connect().execution_options(isolation_level="REPEATABLE READ") as conn
    ):
        verify(conn, MAIN)
        reconcile(conn)
        for table in Base.metadata.sorted_tables:
            print(table.name, conn.scalar(select(func.count()).select_from(table)))
        print(
            "Verified PostgreSQL role, schema, balances, allocations and event history."
        )


if __name__ == "__main__":
    main()
