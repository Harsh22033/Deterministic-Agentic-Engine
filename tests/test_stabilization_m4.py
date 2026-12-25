"""Milestone 4 generalized relational data-fetching tests, security checks, and benchmarks.

Covers:
  - 40 diverse development scenarios across all 12 allowlisted business tables
    verified against independent SQL oracles
  - All 7 live warehouse and production queries (routing + validation + execution)
  - Security: 10 blocked internal tables, unauthorized columns, cross-customer OR/NOT
    bypass, invalid joins, fanout SUM/AVG rejection, SQL injection, bounds checks
  - N+1 elimination & 1/10/50/100 order SQL-statement-count benchmark for
    get_customer_order_fulfilment (including status='partial')
  - SQL pre-filter verification for resolve_master_name
"""

from datetime import date, timedelta
from decimal import Decimal
from time import perf_counter

import pytest
from pydantic import ValidationError
from sqlalchemy import create_engine, event, select, text
from sqlalchemy.orm import Session

from industrial import models as m
from industrial import registry, seed
from industrial.planning import audit
from industrial.planning.plan import Plan, validate
from industrial.relational_query import (
    INTERNAL_TABLES,
    RELATIONAL_CATALOG,
    RelationalQuery,
    catalog_summary,
    execute_relational_query,
)
from industrial.routing import classify
from industrial.schemas import Role

READ_ROLE = Role(actor="m4-test-reader", permissions={"read"})


@pytest.fixture(scope="module")
def rel_db(tmp_path_factory):
    db = create_engine(
        "sqlite:///" + str(tmp_path_factory.mktemp("m4") / "rel.sqlite")
    )
    with db.begin() as conn:
        m.Base.metadata.create_all(conn)
        audit.metadata.create_all(conn)
        seed.seed(conn)
    yield db
    db.dispose()


def _count_sql_statements(engine):
    """Context helper returning a list that records every executed SQL statement."""
    statements: list[str] = []

    def listener(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement)

    event.listen(engine, "before_cursor_execute", listener)

    class Counter:
        def __enter__(self):
            return statements

        def __exit__(self, *args):
            event.remove(engine, "before_cursor_execute", listener)

    return Counter()


def _run(db, payload: dict):
    res = registry.invoke("query_relational", payload, READ_ROLE, bind=db)
    assert res.error is None, res.error
    return res.data


# ---------------------------------------------------------------------------
# 1. Catalog integrity (12 business entities, 10 internal tables blocked)
# ---------------------------------------------------------------------------

def test_catalog_separates_business_and_internal_tables():
    summary = catalog_summary()
    assert len(summary["business_entities"]) == 12
    assert len(summary["blocked_internal_tables"]) == 10
    assert set(RELATIONAL_CATALOG).isdisjoint(INTERNAL_TABLES)
    assert "sales_orders" in summary["warehouse_semantics"]
    assert "shipments have no origin warehouse" in summary["warehouse_semantics"]["sales_orders"]


# ---------------------------------------------------------------------------
# 2. 40 diverse generalization scenarios verified with independent SQL oracles
# ---------------------------------------------------------------------------

SCENARIOS = [
    # 1-5: Warehouses & Inventory
    ("s01_unique_warehouse_codes", {"source_entity": "warehouses", "select": [{"entity": "warehouses", "field": "code", "alias": "code"}], "distinct": True},
     "SELECT COUNT(DISTINCT code) FROM warehouses", lambda d, v: d.total == v),
    ("s02_inventory_count_by_warehouse", {"source_entity": "inventory", "metrics": [{"function": "count", "entity": "inventory", "alias": "cnt"}], "group_by": [{"entity": "inventory", "field": "warehouse_code", "alias": "wh"}]},
     "SELECT COUNT(*) FROM inventory WHERE warehouse_code = 'WH-01'", lambda d, v: d.rows[0]["cnt"] == v and d.notes),
    ("s03_inventory_sum_on_hand_avg_reserved", {"source_entity": "inventory", "metrics": [{"function": "sum", "entity": "inventory", "field": "on_hand", "alias": "total_oh"}, {"function": "avg", "entity": "inventory", "field": "reserved", "alias": "avg_res"}]},
     "SELECT SUM(on_hand) FROM inventory", lambda d, v: Decimal(d.rows[0]["total_oh"]) == Decimal(str(v))),
    ("s04_inventory_derived_available_lt_zero_or_eq", {"source_entity": "inventory", "select": [{"entity": "inventory", "field": "part_code", "alias": "part_code"}, {"entity": "inventory", "field": "available", "alias": "avail"}], "where": {"entity": "inventory", "field": "available", "operator": "lte", "value": 0}, "limit": 200},
     "SELECT COUNT(*) FROM inventory WHERE on_hand - reserved <= 0", lambda d, v: d.total == v),
    ("s05_inventory_join_parts_by_category", {"source_entity": "inventory", "joins": [{"source_entity": "inventory", "target_entity": "parts"}], "metrics": [{"function": "sum", "entity": "inventory", "field": "available", "alias": "avail"}], "group_by": [{"entity": "parts", "field": "category", "alias": "cat"}], "order_by": [{"target": "avail", "descending": True}]},
     "SELECT COUNT(DISTINCT category) FROM parts", lambda d, v: d.total == v and Decimal(d.rows[0]["avail"]) >= Decimal(d.rows[-1]["avail"])),
    # 6-10: Customers & Suppliers
    ("s06_active_customers_count", {"source_entity": "customers", "metrics": [{"function": "count", "entity": "customers", "alias": "cnt"}], "where": {"entity": "customers", "field": "active", "operator": "eq", "value": True}},
     "SELECT COUNT(*) FROM customers WHERE active = 1", lambda d, v: d.rows[0]["cnt"] == v),
    ("s07_customers_name_contains_summit", {"source_entity": "customers", "select": [{"entity": "customers", "field": "code", "alias": "code"}, {"entity": "customers", "field": "name", "alias": "name"}], "where": {"entity": "customers", "field": "name", "operator": "contains", "value": "Summit"}},
     "SELECT COUNT(*) FROM customers WHERE lower(name) LIKE '%summit%'", lambda d, v: d.total == v),
    ("s08_customers_left_join_orders_distinct_count", {"source_entity": "customers", "joins": [{"source_entity": "customers", "target_entity": "sales_orders", "join_type": "left"}], "metrics": [{"function": "count_distinct", "entity": "sales_orders", "field": "id", "alias": "orders"}], "group_by": [{"entity": "customers", "field": "code", "alias": "code"}], "having": [{"metric_alias": "orders", "operator": "gte", "value": 5}], "order_by": [{"target": "orders", "descending": True}]},
     "SELECT COUNT(*) FROM (SELECT customer_code FROM sales_orders GROUP BY customer_code HAVING COUNT(DISTINCT id) >= 5)", lambda d, v: d.total == v),
    ("s09_customers_excluding_prefix_not_contains", {"source_entity": "customers", "metrics": [{"function": "count", "entity": "customers", "alias": "cnt"}], "where": {"entity": "customers", "field": "name", "operator": "contains", "value": "Delta", "negated": True}},
     "SELECT COUNT(*) FROM customers WHERE lower(name) NOT LIKE '%delta%'", lambda d, v: d.rows[0]["cnt"] == v),
    ("s10_suppliers_active_with_part_count_having", {"source_entity": "suppliers", "joins": [{"source_entity": "suppliers", "target_entity": "parts"}], "metrics": [{"function": "count_distinct", "entity": "parts", "field": "code", "alias": "parts_cnt"}], "group_by": [{"entity": "suppliers", "field": "code", "alias": "code"}], "having": [{"metric_alias": "parts_cnt", "operator": "gt", "value": 10}]},
     "SELECT COUNT(*) FROM (SELECT supplier_code FROM parts GROUP BY supplier_code HAVING COUNT(DISTINCT code) > 10)", lambda d, v: d.total == v),
    # 11-15: Parts
    ("s11_parts_distinct_categories", {"source_entity": "parts", "select": [{"entity": "parts", "field": "category", "alias": "category"}], "distinct": True, "order_by": [{"target": "category"}]},
     "SELECT COUNT(DISTINCT category) FROM parts", lambda d, v: d.total == v),
    ("s12_parts_min_max_avg_unit_price", {"source_entity": "parts", "metrics": [{"function": "min", "entity": "parts", "field": "unit_price", "alias": "min_p"}, {"function": "max", "entity": "parts", "field": "unit_price", "alias": "max_p"}, {"function": "avg", "entity": "parts", "field": "unit_price", "alias": "avg_p"}]},
     "SELECT MAX(unit_price) FROM parts", lambda d, v: Decimal(d.rows[0]["max_p"]) == Decimal(str(v))),
    ("s13_parts_in_categories", {"source_entity": "parts", "metrics": [{"function": "count", "entity": "parts", "alias": "cnt"}], "where": {"entity": "parts", "field": "category", "operator": "in", "value": ["Bearing", "Pump"]}},
     "SELECT COUNT(*) FROM parts WHERE category IN ('Bearing', 'Pump')", lambda d, v: d.rows[0]["cnt"] == v),
    ("s14_parts_not_in_categories", {"source_entity": "parts", "metrics": [{"function": "count", "entity": "parts", "alias": "cnt"}], "where": {"entity": "parts", "field": "category", "operator": "not_in", "value": ["Bearing", "Pump"]}},
     "SELECT COUNT(*) FROM parts WHERE category NOT IN ('Bearing', 'Pump')", lambda d, v: d.rows[0]["cnt"] == v),
    ("s15_parts_lead_days_range_and_category_or", {"source_entity": "parts", "metrics": [{"function": "count", "entity": "parts", "alias": "cnt"}], "where": {"logic": "and", "items": [{"entity": "parts", "field": "lead_days", "operator": "gte", "value": 20}, {"logic": "or", "items": [{"entity": "parts", "field": "category", "operator": "eq", "value": "Motor"}, {"entity": "parts", "field": "category", "operator": "eq", "value": "Valve"}]}]}},
     "SELECT COUNT(*) FROM parts WHERE lead_days >= 20 AND (category = 'Motor' OR category = 'Valve')", lambda d, v: d.rows[0]["cnt"] == v),
    # 16-22: Sales orders & lines
    ("s16_orders_grouped_by_status", {"source_entity": "sales_orders", "metrics": [{"function": "count", "entity": "sales_orders", "alias": "cnt"}], "group_by": [{"entity": "sales_orders", "field": "status", "alias": "status"}]},
     "SELECT COUNT(*) FROM sales_orders", lambda d, v: sum(r["cnt"] for r in d.rows) == v),
    ("s17_orders_excluding_cancelled_ne", {"source_entity": "sales_orders", "metrics": [{"function": "count", "entity": "sales_orders", "alias": "cnt"}], "where": {"entity": "sales_orders", "field": "status", "operator": "ne", "value": "cancelled"}},
     "SELECT COUNT(*) FROM sales_orders WHERE status <> 'cancelled'", lambda d, v: d.rows[0]["cnt"] == v),
    ("s18_orders_or_partial_or_fulfilled", {"source_entity": "sales_orders", "metrics": [{"function": "count", "entity": "sales_orders", "alias": "cnt"}], "where": {"logic": "or", "items": [{"entity": "sales_orders", "field": "status", "operator": "eq", "value": "partial"}, {"entity": "sales_orders", "field": "status", "operator": "eq", "value": "fulfilled"}]}},
     "SELECT COUNT(*) FROM sales_orders WHERE status IN ('partial', 'fulfilled')", lambda d, v: d.rows[0]["cnt"] == v),
    ("s19_orders_negated_group", {"source_entity": "sales_orders", "metrics": [{"function": "count", "entity": "sales_orders", "alias": "cnt"}], "where": {"logic": "or", "negated": True, "items": [{"entity": "sales_orders", "field": "status", "operator": "eq", "value": "cancelled"}, {"entity": "sales_orders", "field": "status", "operator": "eq", "value": "fulfilled"}]}},
     "SELECT COUNT(*) FROM sales_orders WHERE NOT (status = 'cancelled' OR status = 'fulfilled')", lambda d, v: d.rows[0]["cnt"] == v),
    ("s20_orders_by_warehouse_code", {"source_entity": "sales_orders", "metrics": [{"function": "count", "entity": "sales_orders", "alias": "cnt"}], "group_by": [{"entity": "sales_orders", "field": "warehouse_code", "alias": "wh"}]},
     "SELECT COUNT(*) FROM sales_orders", lambda d, v: sum(r["cnt"] for r in d.rows) == v and d.notes),
    ("s21_orders_for_wh01_paginated", {"source_entity": "sales_orders", "where": {"entity": "sales_orders", "field": "warehouse_code", "operator": "eq", "value": "WH-01"}, "limit": 10, "offset": 5},
     "SELECT COUNT(*) FROM sales_orders WHERE warehouse_code = 'WH-01'", lambda d, v: d.total == v and len(d.rows) <= 10 and d.offset == 5),
    ("s22_orders_date_range", {"source_entity": "sales_orders", "metrics": [{"function": "count", "entity": "sales_orders", "alias": "cnt"}], "where": {"logic": "and", "items": [{"entity": "sales_orders", "field": "requested_date", "operator": "gte", "value": "2026-12-01"}, {"entity": "sales_orders", "field": "requested_date", "operator": "lte", "value": "2027-01-31"}]}},
     "SELECT COUNT(*) FROM sales_orders WHERE requested_date >= '2026-12-01' AND requested_date <= '2027-01-31'", lambda d, v: d.rows[0]["cnt"] == v),
    # 23-27: Sales order lines & derived metrics
    ("s23_lines_sum_line_value_active", {"source_entity": "sales_order_lines", "metrics": [{"function": "sum", "entity": "sales_order_lines", "field": "line_value", "alias": "val"}], "where": {"entity": "sales_order_lines", "field": "active", "operator": "eq", "value": True}},
     "SELECT SUM(quantity * unit_price) FROM sales_order_lines WHERE active = 1", lambda d, v: abs(Decimal(d.rows[0]["val"]) - Decimal(str(v))) < Decimal("0.01")),
    ("s24_lines_sum_outstanding_qty", {"source_entity": "sales_order_lines", "metrics": [{"function": "sum", "entity": "sales_order_lines", "field": "outstanding", "alias": "out_qty"}], "where": {"entity": "sales_order_lines", "field": "outstanding", "operator": "gt", "value": 0}},
     "SELECT SUM(quantity - shipped) FROM sales_order_lines WHERE quantity - shipped > 0", lambda d, v: Decimal(d.rows[0]["out_qty"]) == Decimal(str(v))),
    ("s25_lines_join_orders_top_customers_outstanding_value", {"source_entity": "sales_order_lines", "joins": [{"source_entity": "sales_order_lines", "target_entity": "sales_orders"}, {"source_entity": "sales_orders", "target_entity": "customers"}], "metrics": [{"function": "sum", "entity": "sales_order_lines", "field": "outstanding_value", "alias": "oval"}], "group_by": [{"entity": "customers", "field": "code", "alias": "code"}], "where": {"logic": "and", "items": [{"entity": "sales_order_lines", "field": "active", "operator": "eq", "value": True}, {"entity": "sales_order_lines", "field": "outstanding", "operator": "gt", "value": 0}, {"entity": "sales_orders", "field": "status", "operator": "in", "value": ["open", "reserved", "partial"]}]}, "order_by": [{"target": "oval", "descending": True}], "limit": 5},
     "SELECT COUNT(DISTINCT o.customer_code) FROM sales_orders o JOIN sales_order_lines l ON l.order_id = o.id WHERE l.active = 1 AND l.quantity - l.shipped > 0 AND o.status IN ('open','reserved','partial')", lambda d, v: d.total == v and len(d.rows) <= 5),
    ("s26_lines_join_parts_by_category", {"source_entity": "sales_order_lines", "joins": [{"source_entity": "sales_order_lines", "target_entity": "parts"}], "metrics": [{"function": "count", "entity": "sales_order_lines", "alias": "lines"}], "group_by": [{"entity": "parts", "field": "category", "alias": "cat"}]},
     "SELECT COUNT(*) FROM sales_order_lines", lambda d, v: sum(r["lines"] for r in d.rows) == v),
    ("s27_lines_top_parts_by_quantity_having", {"source_entity": "sales_order_lines", "metrics": [{"function": "sum", "entity": "sales_order_lines", "field": "quantity", "alias": "qty"}], "group_by": [{"entity": "sales_order_lines", "field": "part_code", "alias": "part"}], "having": [{"metric_alias": "qty", "operator": "gt", "value": 50}], "order_by": [{"target": "qty", "descending": True}], "limit": 10},
     "SELECT COUNT(*) FROM (SELECT part_code FROM sales_order_lines GROUP BY part_code HAVING SUM(quantity) > 50)", lambda d, v: d.total == v),
    # 28-31: Purchase orders & lines
    ("s28_po_grouped_by_status", {"source_entity": "purchase_orders", "metrics": [{"function": "count", "entity": "purchase_orders", "alias": "cnt"}], "group_by": [{"entity": "purchase_orders", "field": "status", "alias": "status"}]},
     "SELECT COUNT(*) FROM purchase_orders", lambda d, v: sum(r["cnt"] for r in d.rows) == v),
    ("s29_po_join_suppliers_count_having", {"source_entity": "purchase_orders", "joins": [{"source_entity": "purchase_orders", "target_entity": "suppliers"}], "metrics": [{"function": "count", "entity": "purchase_orders", "alias": "po_cnt"}], "group_by": [{"entity": "suppliers", "field": "name", "alias": "supplier"}], "having": [{"metric_alias": "po_cnt", "operator": "gte", "value": 10}]},
     "SELECT COUNT(*) FROM (SELECT supplier_code FROM purchase_orders GROUP BY supplier_code HAVING COUNT(*) >= 10)", lambda d, v: d.total == v),
    ("s30_po_lines_sum_qty_join_parts", {"source_entity": "purchase_order_lines", "joins": [{"source_entity": "purchase_order_lines", "target_entity": "parts"}], "metrics": [{"function": "sum", "entity": "purchase_order_lines", "field": "quantity", "alias": "qty"}], "group_by": [{"entity": "parts", "field": "category", "alias": "cat"}]},
     "SELECT SUM(quantity) FROM purchase_order_lines", lambda d, v: sum(Decimal(r["qty"]) for r in d.rows) == Decimal(str(v))),
    ("s31_po_not_cancelled_and_amended_or_pending", {"source_entity": "purchase_orders", "metrics": [{"function": "count", "entity": "purchase_orders", "alias": "cnt"}], "where": {"entity": "purchase_orders", "field": "status", "operator": "in", "value": ["pending", "amended"]}},
     "SELECT COUNT(*) FROM purchase_orders WHERE status IN ('pending', 'amended')", lambda d, v: d.rows[0]["cnt"] == v),
    # 32-35: Shipments
    ("s32_shipments_delivered_date_is_null", {"source_entity": "shipments", "metrics": [{"function": "count", "entity": "shipments", "alias": "cnt"}], "where": {"entity": "shipments", "field": "delivered_date", "operator": "is_null"}},
     "SELECT COUNT(*) FROM shipments WHERE delivered_date IS NULL", lambda d, v: d.rows[0]["cnt"] == v),
    ("s33_shipments_delivered_date_is_not_null", {"source_entity": "shipments", "metrics": [{"function": "count", "entity": "shipments", "alias": "cnt"}], "where": {"entity": "shipments", "field": "delivered_date", "operator": "is_not_null"}},
     "SELECT COUNT(*) FROM shipments WHERE delivered_date IS NOT NULL", lambda d, v: d.rows[0]["cnt"] == v),
    ("s34_shipments_join_orders_customers", {"source_entity": "shipments", "joins": [{"source_entity": "shipments", "target_entity": "sales_orders"}, {"source_entity": "sales_orders", "target_entity": "customers"}], "select": [{"entity": "shipments", "field": "id", "alias": "ship_id"}, {"entity": "customers", "field": "code", "alias": "cust"}], "where": {"entity": "shipments", "field": "status", "operator": "eq", "value": "delayed"}, "limit": 200},
     "SELECT COUNT(*) FROM shipments WHERE status = 'delayed'", lambda d, v: d.total == v),
    ("s35_shipments_grouped_by_status", {"source_entity": "shipments", "metrics": [{"function": "count", "entity": "shipments", "alias": "cnt"}], "group_by": [{"entity": "shipments", "field": "status", "alias": "status"}]},
     "SELECT COUNT(*) FROM shipments", lambda d, v: sum(r["cnt"] for r in d.rows) == v),
    # 36-38: Production orders
    ("s36_production_grouped_by_status", {"source_entity": "production_orders", "metrics": [{"function": "count", "entity": "production_orders", "alias": "cnt"}], "group_by": [{"entity": "production_orders", "field": "status", "alias": "status"}]},
     "SELECT COUNT(*) FROM production_orders", lambda d, v: sum(r["cnt"] for r in d.rows) == v),
    ("s37_production_remaining_qty_derived", {"source_entity": "production_orders", "metrics": [{"function": "sum", "entity": "production_orders", "field": "remaining_quantity", "alias": "rem"}], "where": {"entity": "production_orders", "field": "status", "operator": "eq", "value": "in_progress"}},
     "SELECT SUM(planned_quantity - completed_quantity) FROM production_orders WHERE status = 'in_progress'", lambda d, v: Decimal(d.rows[0]["rem"]) == Decimal(str(v))),
    ("s38_production_join_parts_by_category", {"source_entity": "production_orders", "joins": [{"source_entity": "production_orders", "target_entity": "parts"}], "metrics": [{"function": "count", "entity": "production_orders", "alias": "cnt"}], "group_by": [{"entity": "parts", "field": "category", "alias": "cat"}]},
     "SELECT COUNT(*) FROM production_orders WHERE part_code IS NOT NULL", lambda d, v: sum(r["cnt"] for r in d.rows) == v),
    # 39-40: Inventory reservations
    ("s39_reservations_active_sum_by_warehouse", {"source_entity": "inventory_reservations", "metrics": [{"function": "sum", "entity": "inventory_reservations", "field": "quantity", "alias": "held"}], "group_by": [{"entity": "inventory_reservations", "field": "warehouse_code", "alias": "wh"}], "where": {"entity": "inventory_reservations", "field": "status", "operator": "eq", "value": "active"}},
     "SELECT SUM(quantity) FROM inventory_reservations WHERE status = 'active'", lambda d, v: Decimal(d.rows[0]["held"]) == Decimal(str(v)) and d.notes),
    ("s40_reservations_join_sales_orders_distinct_orders", {"source_entity": "inventory_reservations", "joins": [{"source_entity": "inventory_reservations", "target_entity": "sales_orders"}], "metrics": [{"function": "count_distinct", "entity": "sales_orders", "field": "id", "alias": "orders"}], "where": {"entity": "inventory_reservations", "field": "status", "operator": "eq", "value": "active"}},
     "SELECT COUNT(DISTINCT order_id) FROM inventory_reservations WHERE status = 'active'", lambda d, v: d.rows[0]["orders"] == v),
]


@pytest.mark.parametrize("name,payload,oracle_sql,check", SCENARIOS, ids=lambda s: s if isinstance(s, str) else "")
def test_m4_relational_scenario_matches_sql_oracle(name, payload, oracle_sql, check, rel_db):
    data = _run(rel_db, payload)
    with rel_db.connect() as conn:
        oracle_val = conn.execute(text(oracle_sql)).scalar()
    assert check(data, oracle_val), f"{name} mismatch: got={data} oracle={oracle_val}"


# ---------------------------------------------------------------------------
# 3. Live warehouse & production failures resolved end-to-end
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "question,expected_path",
    [
        ("List unique warehouse codes.", "direct"),
        ("Count inventory records grouped by warehouse.", "direct"),
        ("Count orders grouped by warehouse.", "direct"),
        ("List orders associated with WH-01.", "direct"),
        ("List orders in warehouse 1.", "clarify"),
        ("List orders in produtctiojn.", "direct"),
        ("Count production orders by status.", "direct"),
        ("Compare stock across warehouses", "unsupported"),
        ("Stock of IT-012-OP at WH-02", "unsupported"),
    ],
)
def test_m4_live_warehouse_and_production_queries(question, expected_path, rel_db):
    route = classify(question)
    assert route.path == expected_path
    if route.path == "direct":
        plan = Plan.model_validate(
            {"decision": "execute", "tasks": [{"id": 1, "tool": route.tool, "arguments": route.arguments or {}, "dependencies": []}]},
            strict=True,
        )
        validate(plan, question)
        res = registry.invoke(route.tool, route.arguments or {}, READ_ROLE, bind=rel_db)
        assert res.error is None, res.error


# ---------------------------------------------------------------------------
# 4. Security & correctness checks
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("table_name", sorted(INTERNAL_TABLES))
def test_m4_internal_tables_strictly_blocked(table_name):
    with pytest.raises(ValidationError):
        RelationalQuery(source_entity=table_name)


def test_m4_unauthorized_column_and_invalid_join_rejected():
    with pytest.raises(ValidationError):
        RelationalQuery(
            source_entity="customers",
            select=[{"entity": "customers", "field": "password_hash"}],
        )
    with pytest.raises(ValidationError):
        RelationalQuery(
            source_entity="shipments",
            select=[{"entity": "shipments", "field": "warehouse_code"}],
        )
    with pytest.raises(ValidationError):
        RelationalQuery(
            source_entity="customers",
            joins=[{"source_entity": "customers", "target_entity": "suppliers"}],
        )


def test_m4_fanout_sum_and_avg_on_parent_column_rejected():
    with pytest.raises(ValidationError, match="fanout_aggregation_error"):
        RelationalQuery(
            source_entity="sales_orders",
            joins=[{"source_entity": "sales_orders", "target_entity": "sales_order_lines"}],
            metrics=[{"function": "sum", "entity": "sales_orders", "field": "version", "alias": "bad_sum"}],
        )


def test_m4_customer_bound_blocks_or_not_and_internal_tables(rel_db):
    # OR clause attempting to include another customer's orders is rejected
    with pytest.raises(ValidationError, match="customer_authorization_conflict"):
        RelationalQuery(
            source_entity="sales_orders",
            where={
                "logic": "or",
                "items": [
                    {"entity": "sales_orders", "field": "customer_code", "operator": "eq", "value": "C001"},
                    {"entity": "sales_orders", "field": "customer_code", "operator": "eq", "value": "C002"},
                ],
            },
            authorization_scope="customer_bound",
            authorized_customer="C001",
        )
    # NOT customer_code = C001 is rejected
    with pytest.raises(ValidationError, match="customer_authorization_conflict"):
        RelationalQuery(
            source_entity="sales_orders",
            where={"entity": "sales_orders", "field": "customer_code", "operator": "eq", "value": "C001", "negated": True},
            authorization_scope="customer_bound",
            authorized_customer="C001",
        )
    # Restricted internal table forbidden in customer_bound scope
    with pytest.raises(ValidationError, match="forbidden in customer_bound"):
        RelationalQuery(
            source_entity="suppliers",
            authorization_scope="customer_bound",
            authorized_customer="C001",
        )
    # Even a broad OR over statuses remains strictly pinned to C001
    q = RelationalQuery(
        source_entity="sales_orders",
        where={
            "logic": "or",
            "items": [
                {"entity": "sales_orders", "field": "status", "operator": "eq", "value": "open"},
                {"entity": "sales_orders", "field": "status", "operator": "eq", "value": "cancelled"},
            ],
        },
        authorization_scope="customer_bound",
        authorized_customer="C001",
        limit=200,
    )
    with Session(rel_db) as s:
        res = execute_relational_query(s, q)
    assert all(row["customer_code"] == "C001" for row in res.rows)


def test_m4_sql_injection_is_safely_parameterized(rel_db):
    data = _run(
        rel_db,
        {
            "source_entity": "customers",
            "where": {"entity": "customers", "field": "name", "operator": "contains", "value": "' OR '1'='1'; DROP TABLE customers; --"},
        },
    )
    assert data.total == 0
    assert data.rows == ()


def test_m4_bounds_prevent_unbounded_queries():
    with pytest.raises(ValidationError):
        RelationalQuery(source_entity="sales_orders", limit=500)
    with pytest.raises(ValidationError):
        RelationalQuery(source_entity="sales_orders", offset=200_000)


# ---------------------------------------------------------------------------
# 5. N+1 elimination & 1 / 10 / 50 / 100 order benchmark + SQL oracle parity
# ---------------------------------------------------------------------------

def test_m4_customer_order_fulfilment_constant_sql_and_partial_status(tmp_path):
    db = create_engine(f"sqlite:///{tmp_path}/bench.sqlite")
    with db.begin() as conn:
        m.Base.metadata.create_all(conn)
        audit.metadata.create_all(conn)
        seed.seed(conn)
        # Create isolated benchmark customers with exactly 1, 10, 50, 100 orders
        # (including partial orders with shipped > 0).
        part = conn.execute(select(m.Part.code, m.Part.unit_price).limit(1)).one()
        for count in (1, 10, 50, 100):
            code = f"CB-{count:03d}"
            conn.execute(
                m.Customer.__table__.insert(),
                {"code": code, "name": f"Bench {count}", "email": f"{code.lower()}@bench.example", "active": True},
            )
            orders = []
            lines = []
            for idx in range(count):
                oid = f"SO-B{count:03d}-{idx:03d}"
                is_partial = idx % 5 == 0
                orders.append(
                    {
                        "id": oid,
                        "customer_code": code,
                        "warehouse_code": m.DEFAULT_WAREHOUSE_CODE,
                        "customer_po": f"PO-B{count}-{idx}",
                        "requested_date": date.today() + timedelta(days=10),
                        "status": "partial" if is_partial else "open",
                        "version": 1,
                    }
                )
                lines.append(
                    {
                        "order_id": oid,
                        "part_code": part[0],
                        "quantity": Decimal(10),
                        "shipped": Decimal(4) if is_partial else Decimal(0),
                        "unit_price": part[1],
                        "active": True,
                    }
                )
            conn.execute(m.SalesOrder.__table__.insert(), orders)
            conn.execute(m.SalesLine.__table__.insert(), lines)

    for count in (1, 10, 50, 100):
        code = f"CB-{count:03d}"
        t0 = perf_counter()
        with _count_sql_statements(db) as stmts:
            res = registry.invoke(
                "get_customer_order_fulfilment",
                {"customer_code": code},
                READ_ROLE,
                bind=db,
            )
        elapsed_ms = (perf_counter() - t0) * 1000
        assert res.error is None, res.error
        assert len(res.data.records) == count
        # Bounded constant SQL statements (never scales linearly with N!)
        # Note: registry.invoke also writes agent_executions/tool_executions audit rows.
        select_stmts = [s for s in stmts if s.lstrip().upper().startswith("SELECT")]
        assert len(select_stmts) == 3, f"Expected 3 SELECTs for {count} orders, got {len(select_stmts)} ({elapsed_ms:.1f}ms)"
        # Verify partial status filter works and matches SQL oracle
        partial_res = registry.invoke(
            "get_customer_order_fulfilment",
            {"customer_code": code, "status": "partial"},
            READ_ROLE,
            bind=db,
        )
        assert partial_res.error is None
        expected_partial = sum(1 for i in range(count) if i % 5 == 0)
        assert len(partial_res.data.records) == expected_partial
        for row in partial_res.data.records:
            assert row.order.status == "partial"
            assert row.fulfilment.ordered == Decimal(10)
            assert row.fulfilment.shipped == Decimal(4)
            assert row.fulfilment.outstanding == Decimal(6)
    db.dispose()


# ---------------------------------------------------------------------------
# 6. resolve_master_name SQL pre-filter parity
# ---------------------------------------------------------------------------

def test_m4_resolve_master_name_uses_sql_prefilter(rel_db):
    with _count_sql_statements(rel_db) as stmts:
        res = registry.invoke(
            "resolve_master_name",
            {"domain": "customers", "name": "Summit Machining Works"},
            READ_ROLE,
            bind=rel_db,
        )
    assert res.error is None
    assert res.data.state == "unique"
    assert res.data.name == "Summit Machining Works"
    select_stmts = [s for s in stmts if s.lstrip().upper().startswith("SELECT")]
    assert len(select_stmts) == 1
    assert "WHERE" in select_stmts[0].upper()

    # Missing name still resolves cleanly
    missing = registry.invoke(
        "resolve_master_name",
        {"domain": "customers", "name": "Nonexistent Industrial Co"},
        READ_ROLE,
        bind=rel_db,
    )
    assert missing.data.state == "missing"
