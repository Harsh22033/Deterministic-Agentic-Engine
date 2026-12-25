"""Consolidate synthetic stock at the default location without deleting history."""

from alembic import op

revision = "0004"
down_revision = "0003"
branch_labels = depends_on = None


def upgrade():
    # Legacy sales orders retain their original warehouse for history. Current
    # reservations and stock movements are allowed to point at the operational
    # default location independently of that historical order field.
    op.execute("""
        DO $$ BEGIN
            IF NOT EXISTS (SELECT 1 FROM warehouses WHERE code='WH-01') THEN
                RAISE EXCEPTION 'default warehouse WH-01 is missing';
            END IF;
            IF EXISTS (
                SELECT 1 FROM inventory i WHERE i.warehouse_code <> 'WH-01'
                  AND NOT EXISTS (SELECT 1 FROM inventory d
                                  WHERE d.warehouse_code='WH-01'
                                    AND d.part_code=i.part_code)
            ) THEN
                RAISE EXCEPTION 'a part has no WH-01 inventory row; refusing consolidation';
            END IF;
            IF EXISTS (
                SELECT 1 FROM inventory i
                LEFT JOIN (SELECT warehouse_code, part_code, sum(hand_delta) h,
                           sum(reserved_delta) r FROM inventory_movements
                           GROUP BY warehouse_code, part_code) m USING (warehouse_code, part_code)
                LEFT JOIN (SELECT warehouse_code, part_code, sum(quantity) q
                           FROM inventory_reservations GROUP BY warehouse_code, part_code) r
                    USING (warehouse_code, part_code)
                WHERE i.on_hand <> coalesce(m.h,0) OR i.reserved <> coalesce(m.r,0)
                   OR i.reserved <> coalesce(r.q,0) OR i.on_hand < i.reserved
            ) THEN RAISE EXCEPTION 'inventory ledger is inconsistent; refusing consolidation';
            END IF;
        END $$
    """)
    op.execute(
        "ALTER TABLE inventory_reservations DROP CONSTRAINT "
        "inventory_reservations_order_id_warehouse_code_fkey"
    )
    op.execute(
        "ALTER TABLE inventory_movements DROP CONSTRAINT "
        "inventory_movements_order_id_warehouse_code_fkey"
    )
    op.execute("CREATE TEMP TABLE wh_totals AS SELECT part_code, sum(on_hand) on_hand, "
               "sum(reserved) reserved FROM inventory GROUP BY part_code")
    op.execute("UPDATE inventory_reservations SET warehouse_code='WH-01' "
               "WHERE warehouse_code <> 'WH-01'")
    op.execute("UPDATE inventory i SET on_hand=t.on_hand, reserved=t.reserved "
               "FROM wh_totals t WHERE i.warehouse_code='WH-01' AND i.part_code=t.part_code")
    op.execute("UPDATE inventory i SET on_hand=0, reserved=0 "
               "WHERE i.warehouse_code <> 'WH-01'")
    # Append balancing entries from the pre-consolidation movement sums. The
    # original ledger rows remain unchanged.
    op.execute("INSERT INTO inventory_movements "
               "(id, warehouse_code, part_code, order_id, tool_run_id, kind, hand_delta, reserved_delta, created_at) "
               "SELECT 'WH-CONS-OLD-' || md5(x.warehouse_code || ':' || x.part_code), "
               "x.warehouse_code, x.part_code, NULL, NULL, 'warehouse_consolidation', "
               "-x.hand_total, -x.reserved_total, now() FROM (SELECT warehouse_code, part_code, "
               "sum(hand_delta) hand_total, sum(reserved_delta) reserved_total FROM inventory_movements "
               "WHERE warehouse_code <> 'WH-01' AND kind <> 'warehouse_consolidation' "
               "GROUP BY warehouse_code, part_code) x WHERE x.hand_total <> 0 OR x.reserved_total <> 0")
    op.execute("INSERT INTO inventory_movements "
               "(id, warehouse_code, part_code, order_id, tool_run_id, kind, hand_delta, reserved_delta, created_at) "
               "SELECT 'WH-CONS-NEW-' || md5(t.part_code), 'WH-01', t.part_code, NULL, NULL, "
               "'warehouse_consolidation', sum(x.hand_total), sum(x.reserved_total), now() "
               "FROM wh_totals t JOIN (SELECT part_code, warehouse_code, sum(hand_delta) hand_total, "
               "sum(reserved_delta) reserved_total FROM inventory_movements "
               "WHERE warehouse_code <> 'WH-01' AND kind <> 'warehouse_consolidation' "
               "GROUP BY part_code, warehouse_code) x USING(part_code) GROUP BY t.part_code")
    op.execute("UPDATE warehouses SET active = (code = 'WH-01')")
    op.execute("DROP TABLE wh_totals")


def downgrade():
    raise RuntimeError("Forward only; do not rewrite inventory or immutable ledger history.")
