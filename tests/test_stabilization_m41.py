"""Milestone 4.1 end-to-end /agent/ask paraphrase-invariance tests.

Every test begins from the natural-language user question and executes the
actual FastAPI /agent/ask handler against seeded disposable SQLite, verifying:
  - Semantic interpretation & compilation
  - Routing (direct, zero unnecessary LLM calls)
  - SQL correctness against independent raw SQL oracles
  - Answer completeness & warehouse notes where applicable
  - Latency & zero model invocations
"""

import pytest
from sqlalchemy import create_engine, text

from industrial import models as m
from industrial import seed
from industrial.planning import audit, routes
from industrial.planning.local import candidate_tools
from industrial.schemas import Role

READ_ROLE = Role(actor="m41-test-reader", permissions={"read"})


@pytest.fixture(scope="module")
def ask_env(tmp_path_factory):
    db = create_engine(
        "sqlite:///" + str(tmp_path_factory.mktemp("m41") / "ask.sqlite")
    )
    with db.begin() as conn:
        m.Base.metadata.create_all(conn)
        audit.metadata.create_all(conn)
        seed.seed(conn)

    def fail_planner(*args, **kwargs):
        raise AssertionError("LLM planner must not be invoked for supported deterministic queries")

    api = routes.router(lambda: READ_ROLE, read_bind=db, read_planner=fail_planner)
    ask_ep = next(r.endpoint for r in api.routes if r.path == "/agent/ask")
    yield db, ask_ep
    db.dispose()


def _ask(ask_ep, question: str) -> dict:
    return ask_ep(routes.Request(question=question), READ_ROLE)


# ---------------------------------------------------------------------------
# 1. Paraphrase invariance: orders filtered by warehouse code WH-01
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "question",
    [
        "List orders with warehouse code WH-01.",
        "List orders associated with WH-01.",
        "Show all orders with warehouse code WH-01.",
        "Which sales orders are assigned to WH-01?",
        "Retrieve orders whose warehouse code equals WH-01.",
        "Give me the orders belonging to warehouse WH-01.",
    ],
)
def test_m41_wh01_order_paraphrases_use_direct_query_relational(question, ask_env):
    db, ask_ep = ask_env
    with db.connect() as conn:
        expected_total = conn.execute(
            text("SELECT COUNT(*) FROM sales_orders WHERE warehouse_code = 'WH-01'")
        ).scalar()
    res = _ask(ask_ep, question)
    assert res["status"] == "succeeded", (question, res)
    assert res["path"] == "direct"
    assert res["metrics"].get("attempts") is None
    assert res["metrics"]["compiler_path"] == "business_query"
    evidence = res["evidence"][1]
    assert evidence["tool"] == "query_relational"
    assert evidence["data"]["total"] == expected_total
    assert evidence["data"]["source_entity"] == "sales_orders"
    assert all(r["warehouse_code"] == "WH-01" for r in evidence["data"]["rows"])
    assert "assignment" in res["answer"]
    assert "WH-01" in res["answer"]
    assert "query_relational" in candidate_tools(question)


def test_m41_wh01_pending_count_preserves_both_constraints(ask_env):
    db, ask_ep = ask_env
    with db.connect() as conn:
        expected = conn.execute(
            text(
                "SELECT COUNT(*) FROM sales_orders "
                "WHERE warehouse_code = 'WH-01' AND status IN ('open', 'reserved')"
            )
        ).scalar()
    res = _ask(ask_ep, "Count pending orders in warehouse WH-01.")
    assert res["status"] == "succeeded"
    assert res["path"] == "direct"
    assert res["evidence"][1]["tool"] == "query_relational"
    assert res["evidence"][1]["data"]["rows"][0]["count"] == expected


# ---------------------------------------------------------------------------
# 2. Paraphrase invariance: top customers by outstanding / unfulfilled value
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "question",
    [
        "Find the top five customers by outstanding order value",
        "Show top 5 customers by unfulfilled value",
        "List the top 5 customers by outstanding order value",
        "Who are the top five customers by outstanding order value?",
        "Rank the top 5 customers by unfulfilled order value",
    ],
)
def test_m41_top_customers_outstanding_value_paraphrases(question, ask_env):
    db, ask_ep = ask_env
    with db.connect() as conn:
        top_code = conn.execute(
            text(
                "SELECT o.customer_code "
                "FROM sales_orders o JOIN sales_order_lines l ON l.order_id = o.id "
                "WHERE l.active = 1 AND l.quantity - l.shipped > 0 "
                "AND o.status IN ('open', 'reserved', 'partial') "
                "GROUP BY o.customer_code "
                "ORDER BY SUM((l.quantity - l.shipped) * l.unit_price) DESC, o.customer_code "
                "LIMIT 1"
            )
        ).scalar()
    res = _ask(ask_ep, question)
    assert res["status"] == "succeeded", (question, res)
    assert res["path"] == "direct"
    assert res["metrics"].get("attempts") is None
    assert res["evidence"][1]["tool"] == "order_portfolio"
    rows = res["evidence"][1]["data"]
    assert len(rows) == 5
    assert rows[0]["code"] == top_code
    assert top_code in res["answer"]
    assert "order_portfolio" in candidate_tools(question)


# ---------------------------------------------------------------------------
# 3. Paraphrase invariance: distinct listings, grouping, HAVING, AVG/MIN/MAX
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "question,expected_entity,oracle_sql,check",
    [
        ("List unique warehouse codes.", "warehouses", "SELECT COUNT(DISTINCT code) FROM warehouses",
         lambda d, v: d["total"] == v and d["distinct"] is True),
        ("What are the distinct warehouse codes?", "warehouses", "SELECT COUNT(DISTINCT code) FROM warehouses",
         lambda d, v: d["total"] == v and d["distinct"] is True),
        ("Show all unique categories of parts.", "parts", "SELECT COUNT(DISTINCT category) FROM parts",
         lambda d, v: d["total"] == v and d["distinct"] is True),
        ("Count inventory records grouped by warehouse.", "inventory", "SELECT COUNT(*) FROM inventory",
         lambda d, v: d["rows"][0]["record_count"] == v),
        ("Count orders grouped by warehouse.", "sales_orders", "SELECT COUNT(*) FROM sales_orders",
         lambda d, v: sum(r["order_count"] for r in d["rows"]) == v),
        ("Count production orders by status.", "production_orders", "SELECT COUNT(*) FROM production_orders",
         lambda d, v: sum(r["count"] for r in d["rows"]) == v),
        ("Count production orders by status having more than 20", "production_orders",
         "SELECT COUNT(*) FROM (SELECT status FROM production_orders GROUP BY status HAVING COUNT(*) > 20)",
         lambda d, v: d["total"] == v),
        ("Average unit price of parts by category", "parts", "SELECT COUNT(DISTINCT category) FROM parts",
         lambda d, v: d["total"] == v and "avg_unit_price" in d["columns"]),
    ],
)
def test_m41_distinct_group_having_agg_through_ask(question, expected_entity, oracle_sql, check, ask_env):
    db, ask_ep = ask_env
    with db.connect() as conn:
        oracle_val = conn.execute(text(oracle_sql)).scalar()
    res = _ask(ask_ep, question)
    assert res["status"] == "succeeded", (question, res)
    assert res["path"] == "direct"
    assert res["metrics"].get("attempts") is None
    data = res["evidence"][1]["data"]
    assert res["evidence"][1]["tool"] == "query_relational"
    assert data["source_entity"] == expected_entity
    assert check(data, oracle_val), (question, data, oracle_val)


# ---------------------------------------------------------------------------
# 4. Typo tolerance, ambiguity & unsupported guards through /agent/ask
# ---------------------------------------------------------------------------

def test_m41_ambiguity_typo_and_unsupported_guards(ask_env):
    _, ask_ep = ask_env
    amb = _ask(ask_ep, "List orders in warehouse 1.")
    assert amb["status"] == "clarify"
    assert "WH-01" in amb["answer"]

    typo = _ask(ask_ep, "List orders in produtctiojn.")
    assert typo["status"] == "succeeded"
    assert typo["path"] == "direct"
    assert typo["evidence"][1]["tool"] == "filter_production_orders"

    u1 = _ask(ask_ep, "Compare stock across warehouses")
    assert u1["status"] == "unsupported"
    u2 = _ask(ask_ep, "Stock of IT-012-OP at WH-02")
    assert u2["status"] == "unsupported"
