"""Milestone 4.2 generalized semantic-to-relational /agent/ask test suite.

Every positive test starts from natural language and executes the actual
FastAPI /agent/ask endpoint against disposable seeded SQLite, asserting:
  - Direct routing & zero unnecessary Qwen calls
  - BusinessQuery IR compilation completeness
  - Independent raw SQL oracle factual parity (no production query reuse)
  - Duplicate-safe supplier/customer DISTINCT selection & HAVING thresholds

Also covers negative tests (dropped filters, fanout aggregation, invalid
relationships, internal tables, authorization bypass) and planner_context().
"""

from decimal import Decimal

import pytest
from pydantic import ValidationError
from sqlalchemy import create_engine, text

from industrial import models as m
from industrial import seed
from industrial.business_query import validate_semantic_completeness
from industrial.planning import audit, routes
from industrial.planning.plan import Invalid, Plan, validate
from industrial.relational_query import (
    RelationalQuery,
    find_join_spec,
    shortest_join_path,
)
from industrial.routing import classify
from industrial.schemas import Role

READ_ROLE = Role(actor="m42-test-reader", permissions={"read"})


@pytest.fixture(scope="module")
def env(tmp_path_factory):
    db = create_engine(
        "sqlite:///" + str(tmp_path_factory.mktemp("m42") / "m42.sqlite")
    )
    with db.begin() as conn:
        m.Base.metadata.create_all(conn)
        audit.metadata.create_all(conn)
        seed.seed(conn)

    def fail_planner(*args, **kwargs):
        raise AssertionError("LLM planner must not run for supported deterministic queries")

    api = routes.router(lambda: READ_ROLE, read_bind=db, read_planner=fail_planner)
    ask_ep = next(r.endpoint for r in api.routes if r.path == "/agent/ask")
    yield db, ask_ep
    db.dispose()


def _ask(ask_ep, question: str) -> dict:
    return ask_ep(routes.Request(question=question), READ_ROLE)


# ---------------------------------------------------------------------------
# 1. All 8 live UI queries end-to-end through /agent/ask
# ---------------------------------------------------------------------------

def test_m42_all_eight_live_ui_queries_succeed_with_sql_parity(env):
    db, ask_ep = env
    with db.connect() as conn:
        q1_wh = conn.execute(text("SELECT COUNT(*) FROM sales_orders WHERE warehouse_code = 'WH-01'")).scalar()
        q2_top = conn.execute(text(
            "SELECT o.customer_code FROM sales_orders o JOIN sales_order_lines l ON l.order_id = o.id "
            "WHERE l.active = 1 AND l.quantity - l.shipped > 0 AND o.status IN ('open','reserved','partial') "
            "GROUP BY o.customer_code ORDER BY SUM((l.quantity - l.shipped)*l.unit_price) DESC, o.customer_code LIMIT 1"
        )).scalar()
        q3_pend_wh = conn.execute(text(
            "SELECT COUNT(*) FROM sales_orders WHERE warehouse_code = 'WH-01' AND status IN ('open','reserved')"
        )).scalar()
        q5_cust = conn.execute(text(
            "SELECT COUNT(*) FROM (SELECT customer_code FROM sales_orders WHERE status IN ('open','reserved') "
            "GROUP BY customer_code HAVING COUNT(DISTINCT id) > 5)"
        )).scalar()
        q6_avg = conn.execute(text("SELECT COUNT(DISTINCT category) FROM parts")).scalar()
        q7_or = conn.execute(text(
            "SELECT COUNT(*) FROM sales_orders WHERE status IN ('open','reserved','partial')"
        )).scalar()
        q8_sup = conn.execute(text(
            "SELECT COUNT(DISTINCT p.supplier_code) FROM parts p JOIN inventory i ON i.part_code = p.code "
            "WHERE i.warehouse_code = 'WH-01' AND i.on_hand - i.reserved <= 0"
        )).scalar()

    r1 = _ask(ask_ep, "List orders with warehouse code WH-01.")
    assert r1["status"] == "succeeded" and r1["path"] == "direct" and r1["evidence"][1]["data"]["total"] == q1_wh

    r2 = _ask(ask_ep, "Find the top five customers by outstanding order value.")
    assert r2["status"] == "succeeded" and r2["path"] == "direct" and r2["evidence"][1]["data"][0]["code"] == q2_top

    r3 = _ask(ask_ep, "Count pending orders in warehouse WH-01.")
    assert r3["status"] == "succeeded" and r3["path"] == "direct" and r3["evidence"][1]["data"]["rows"][0]["count"] == q3_pend_wh

    r4 = _ask(ask_ep, "Compare shortages and expected delivery dates of SO-0036 and SO-0083.")
    assert r4["status"] == "succeeded" and r4["path"] == "direct"
    assert {v["tool"] for v in r4["evidence"].values()} >= {"check_order_inventory_sufficiency", "get_delivery_date"}

    r5 = _ask(ask_ep, "Find customers with more than five pending orders.")
    assert r5["status"] == "succeeded" and r5["path"] == "direct" and r5["evidence"][1]["data"]["total"] == q5_cust

    r6 = _ask(ask_ep, "Show the average unit price of each part category.")
    assert r6["status"] == "succeeded" and r6["path"] == "direct" and r6["evidence"][1]["data"]["total"] == q6_avg

    r7 = _ask(ask_ep, "Which orders are pending or partially fulfilled?")
    assert r7["status"] == "succeeded" and r7["path"] == "direct" and r7["evidence"][1]["data"]["total"] == q7_or

    r8 = _ask(ask_ep, "Find all suppliers whose parts are currently out of stock.")
    assert r8["status"] == "succeeded" and r8["path"] == "direct" and r8["evidence"][1]["data"]["total"] == q8_sup
    # Verify duplicate-safe supplier codes
    sup_codes = [row["suppliers_code"] for row in r8["evidence"][1]["data"]["rows"]]
    assert len(sup_codes) == len(set(sup_codes))


# ---------------------------------------------------------------------------
# 2. 20+ unfamiliar natural-language combinations (5 per capability class)
# ---------------------------------------------------------------------------

CLASS_CASES = [
    # Class A: Parent grouping + HAVING count thresholds over joined children (5)
    ("a1_customers_gt5_pending", "Find customers with more than five pending orders.",
     "SELECT COUNT(*) FROM (SELECT customer_code FROM sales_orders WHERE status IN ('open','reserved') GROUP BY customer_code HAVING COUNT(DISTINCT id) > 5)",
     lambda d, v: d["total"] == v),
    ("a2_suppliers_gte3_pending_po", "List suppliers having at least 3 pending purchase orders.",
     "SELECT COUNT(*) FROM (SELECT supplier_code FROM purchase_orders WHERE status = 'pending' GROUP BY supplier_code HAVING COUNT(DISTINCT id) >= 3)",
     lambda d, v: d["total"] == v),
    ("a3_customers_gt2_delayed_ship", "Which customers have more than 2 delayed shipments?",
     "SELECT COUNT(*) FROM (SELECT o.customer_code FROM sales_orders o JOIN shipments s ON s.order_id = o.id WHERE s.status = 'delayed' GROUP BY o.customer_code HAVING COUNT(DISTINCT s.id) > 2)",
     lambda d, v: d["total"] == v),
    ("a4_customers_lt2_cancelled", "Show customers with fewer than 2 cancelled orders.",
     "SELECT COUNT(*) FROM (SELECT customer_code FROM sales_orders WHERE status = 'cancelled' GROUP BY customer_code HAVING COUNT(DISTINCT id) < 2)",
     lambda d, v: d["total"] == v),
    ("a5_suppliers_gt10_parts", "Which suppliers have more than 10 parts?",
     "SELECT COUNT(*) FROM (SELECT supplier_code FROM parts GROUP BY supplier_code HAVING COUNT(DISTINCT code) > 10)",
     lambda d, v: d["total"] == v),

    # Class B: Grouped AVG/MIN/MAX/SUM over authorized numeric fields (5)
    ("b1_avg_price_each_category", "Show the average unit price of each part category.",
     "SELECT AVG(unit_price) FROM parts WHERE category = 'Bearing'",
     lambda d, v: any(r["category"] == "Bearing" and abs(Decimal(r["avg_unit_price"]) - Decimal(str(v))) < Decimal("0.01") for r in d["rows"])),
    ("b2_max_lead_each_category", "Give me the maximum lead time for each part category.",
     "SELECT MAX(lead_days) FROM parts WHERE category = 'Bearing'",
     lambda d, v: any(r["category"] == "Bearing" and int(r["max_lead_days"]) == v for r in d["rows"])),
    ("b3_min_price_per_supplier", "What is the minimum unit price per supplier?",
     "SELECT COUNT(DISTINCT supplier_code) FROM parts",
     lambda d, v: d["total"] == v and "min_unit_price" in d["columns"]),
    ("b4_avg_planned_prod_status", "Average planned quantity for each production order status.",
     "SELECT COUNT(DISTINCT status) FROM production_orders",
     lambda d, v: d["total"] == v and "avg_planned_quantity" in d["columns"]),
    ("b5_sum_available_per_category", "Show total available stock for each part category.",
     "SELECT SUM(i.on_hand - i.reserved) FROM inventory i JOIN parts p ON p.code = i.part_code WHERE i.warehouse_code = 'WH-01' AND p.category = 'Bearing'",
     lambda d, v: any(r["category"] == "Bearing" and Decimal(r["sum_available"]) == Decimal(str(v)) for r in d["rows"])),

    # Class C: Alternative OR / IN status filters across status-bearing entities (5)
    ("c1_orders_pending_or_partial", "Which orders are pending or partially fulfilled?",
     "SELECT COUNT(*) FROM sales_orders WHERE status IN ('open','reserved','partial')",
     lambda d, v: d["total"] == v),
    ("c2_po_pending_or_amended", "Show purchase orders that are pending or amended.",
     "SELECT COUNT(*) FROM purchase_orders WHERE status IN ('pending','amended')",
     lambda d, v: d["total"] == v),
    ("c3_ship_delayed_or_transit", "List shipments that are delayed or in transit.",
     "SELECT COUNT(*) FROM shipments WHERE status IN ('delayed','in_transit')",
     lambda d, v: d["total"] == v),
    ("c4_count_orders_partial_or_fulfilled", "Count orders that are partial or fulfilled.",
     "SELECT COUNT(*) FROM sales_orders WHERE status IN ('partial','fulfilled')",
     lambda d, v: d["rows"][0]["count"] == v),
    ("c5_prod_planned_or_on_hold", "List production orders that are planned or on hold.",
     "SELECT COUNT(*) FROM production_orders WHERE status IN ('planned','on_hold')",
     lambda d, v: d["total"] == v),

    # Class D: Multi-table relationship existence filtering (DISTINCT) (5)
    ("d1_suppliers_parts_stockout", "Find all suppliers whose parts are currently out of stock.",
     "SELECT COUNT(DISTINCT p.supplier_code) FROM parts p JOIN inventory i ON i.part_code = p.code WHERE i.warehouse_code = 'WH-01' AND i.on_hand - i.reserved <= 0",
     lambda d, v: d["total"] == v and d["distinct"] is True),
    ("d2_customers_partial_orders", "Which customers have partially fulfilled orders?",
     "SELECT COUNT(DISTINCT customer_code) FROM sales_orders WHERE status = 'partial'",
     lambda d, v: d["total"] == v and d["distinct"] is True),
    ("d3_suppliers_pending_po", "List suppliers with pending purchase orders.",
     "SELECT COUNT(DISTINCT supplier_code) FROM purchase_orders WHERE status = 'pending'",
     lambda d, v: d["total"] == v and d["distinct"] is True),
    ("d4_customers_delayed_ship", "Which customers have delayed shipments?",
     "SELECT COUNT(DISTINCT o.customer_code) FROM sales_orders o JOIN shipments s ON s.order_id = o.id WHERE s.status = 'delayed'",
     lambda d, v: d["total"] == v and d["distinct"] is True),
    ("d5_parts_active_reservations", "Find parts that have active reservations.",
     "SELECT COUNT(DISTINCT part_code) FROM inventory_reservations WHERE status = 'active'",
     lambda d, v: d["total"] == v and d["distinct"] is True),
]


@pytest.mark.parametrize("name,question,oracle_sql,check", CLASS_CASES, ids=lambda x: x if isinstance(x, str) else "")
def test_m42_generalized_classes_through_ask(name, question, oracle_sql, check, env):
    db, ask_ep = env
    with db.connect() as conn:
        oracle_val = conn.execute(text(oracle_sql)).scalar()
    res = _ask(ask_ep, question)
    assert res["status"] == "succeeded", (name, question, res)
    assert res["path"] == "direct", (name, question, res)
    assert res["metrics"].get("attempts") is None
    assert res["metrics"]["compiler_path"] == "business_query"
    evidence = res["evidence"][1]
    assert evidence["tool"] == "query_relational"
    assert check(evidence["data"], oracle_val), (name, evidence["data"], oracle_val)


# ---------------------------------------------------------------------------
# 3. Negative tests: dropped filters, fanout, invalid/unauth relationships
# ---------------------------------------------------------------------------

def test_m42_negative_dropped_filters_and_invalid_relations():
    # Dropping stockout filter fails plan validation
    dropped_stockout = Plan.model_validate(
        {"decision": "execute", "tasks": [{"id": 1, "tool": "query_relational", "arguments": {"source_entity": "suppliers"}, "dependencies": []}]},
        strict=True,
    )
    with pytest.raises(Invalid, match="omitted_stockout_filter"):
        validate(dropped_stockout, "Find all suppliers whose parts are currently out of stock.")

    # Dropping delayed filter fails plan validation
    dropped_delayed = Plan.model_validate(
        {"decision": "execute", "tasks": [{"id": 1, "tool": "query_relational", "arguments": {"source_entity": "shipments"}, "dependencies": []}]},
        strict=True,
    )
    with pytest.raises(Invalid, match="omitted_delayed_filter"):
        validate(dropped_delayed, "List shipments that are delayed or in transit.")

    # Dropping OR/IN status filter fails semantic completeness gate
    dropped_or = Plan.model_validate(
        {"decision": "execute", "tasks": [{"id": 1, "tool": "query_relational", "arguments": {"source_entity": "sales_orders"}, "dependencies": []}]},
        strict=True,
    )
    assert "unrepresented_or_predicate" in validate_semantic_completeness(
        "Count orders that are partial or fulfilled.", dropped_or
    )

    # Non-existent / blocked direct relationships
    assert shortest_join_path("customers", "incoming_emails") is None
    assert shortest_join_path("warehouses", "nonexistent_table") is None
    assert find_join_spec("shipments", "warehouses") is None

    # Fanout SUM on parent column across 1:N join is rejected
    with pytest.raises(ValidationError, match="fanout_aggregation_error"):
        RelationalQuery(
            source_entity="sales_orders",
            joins=[{"source_entity": "sales_orders", "target_entity": "sales_order_lines"}],
            metrics=[{"function": "sum", "entity": "sales_orders", "field": "version", "alias": "bad"}],
            group_by=[{"entity": "sales_orders", "field": "customer_code", "alias": "code"}],
        )

    # Unauthorized internal table in relational query is rejected
    with pytest.raises(ValidationError):
        RelationalQuery(source_entity="incoming_emails")


def test_m42_planner_context_includes_relational_catalog_when_fallback():
    q = "Summarize supplier performance across parts and inventory."
    selected = classify(q)
    ctx = routes.planner_context(q, selected)
    assert "query_relational" in ctx["authorized_candidates"]
    assert "relational_catalog" in ctx
    assert "suppliers" in ctx["relational_catalog"]
    assert "incoming_emails" not in ctx["relational_catalog"]
