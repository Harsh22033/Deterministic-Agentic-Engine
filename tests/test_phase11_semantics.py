"""Phase 11 M2/M3 tests: generalized semantic correctness, mutation testing, and safe hybrid fallback."""

from __future__ import annotations

import tempfile
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

from sqlalchemy import text

from acceptance.stabilization_runner import (
    READER,
    build_isolated_fixture,
    make_handlers,
    restore_routes,
)
from industrial.business_query import (
    AggregationRequirement,
    BusinessOperation,
    BusinessQuery,
    CoverageRequirement,
    ExclusionRequirement,
    Predicate,
    PredicateGroup,
    Traversal,
    extract_semantic_requirements,
    validate_business_query_semantics,
    validate_semantic_completeness,
)
from industrial.planning import routes
from industrial.planning.plan import Plan
from industrial.relational_query import compile_semantic_relational


def test_m2_semantic_mutation_suite_rejects_all_ten_defects():
    """All 10 required semantic mutations must be rejected by validate_business_query_semantics."""
    # Base valid requirement & BusinessQuery covering aggregations, grouping,
    # entity relationship, customer auth, negation, AND logic, exclusion,
    # date bounds, and required outputs.
    req = CoverageRequirement(
        entities=("sales_orders", "parts"),
        aggregations=(
            AggregationRequirement(function="max", field="unit_price"),
            AggregationRequirement(function="min", field="lead_days"),
        ),
        group_by_fields=("category",),
        relationships=(("sales_orders", "customers"),),
        attributes=("requested_date",),
        boolean_features=("negation", "and_logic"),
        exclusions=(ExclusionRequirement(kind="exclude_entity_id", value="SO-0001"),),
        date_bounds=("2027-01-01", "2027-02-28"),
        authorization_scope="customer_bound",
        authorized_customer="C001",
    )
    valid_bq = BusinessQuery(
        authorization_scope="customer_bound",
        authorized_customer="C001",
        operations=(
            BusinessOperation(
                kind="group",
                entity="parts",
                aggregate="max",
                attributes=("unit_price",),
                group_by="category",
            ),
            BusinessOperation(
                kind="group",
                entity="parts",
                aggregate="min",
                attributes=("lead_days",),
                group_by="category",
            ),
            BusinessOperation(
                kind="filter",
                entity="sales_orders",
                identifiers={"customer_code": "C001"},
                attributes=("requested_date",),
                date_range=("2027-01-01", "2027-02-28"),
                traversal=(Traversal(relationship="customers", cardinality="many_to_one"),),
                filters=(
                    Predicate(field="customer_code", operator="eq", value="C001"),
                    Predicate(field="id", operator="ne", value="SO-0001"),
                    Predicate(field="status", operator="ne", value="cancelled", negated=True),
                ),
                filter_tree=PredicateGroup(
                    logic="and",
                    items=(
                        Predicate(field="customer_code", operator="eq", value="C001"),
                        Predicate(field="status", operator="eq", value="reserved"),
                    ),
                ),
            ),
        ),
    )
    assert validate_business_query_semantics(req, valid_bq) == []

    # 1. Swap MAX with MIN -> rejected
    m1 = valid_bq.model_copy(
        update={
            "operations": (
                valid_bq.operations[0].model_copy(update={"aggregate": "min"}),
                *valid_bq.operations[1:],
            )
        }
    )
    assert any("missing_aggregation:max:unit_price" in c for c in validate_business_query_semantics(req, m1))

    # 2. Remove a requested aggregation -> rejected
    m2 = valid_bq.model_copy(update={"operations": (valid_bq.operations[0], valid_bq.operations[2])})
    assert any("missing_aggregation:min:lead_days" in c for c in validate_business_query_semantics(req, m2))

    # 3. Remove a customer filter / authorization -> rejected
    m3 = valid_bq.model_copy(update={"authorization_scope": "internal", "authorized_customer": None})
    assert any("customer_authorization" in c for c in validate_business_query_semantics(req, m3))

    # 4. Remove a required entity relationship -> rejected
    m4 = valid_bq.model_copy(
        update={
            "operations": (
                *valid_bq.operations[:2],
                valid_bq.operations[2].model_copy(update={"traversal": ()}),
            )
        }
    )
    assert any("missing_relationship:sales_orders->customers" in c for c in validate_business_query_semantics(req, m4))

    # 5. Reverse/remove a negation -> rejected
    m5 = valid_bq.model_copy(
        update={
            "operations": (
                *valid_bq.operations[:2],
                valid_bq.operations[2].model_copy(
                    update={
                        "filters": (
                            Predicate(field="customer_code", operator="eq", value="C001"),
                            Predicate(field="status", operator="eq", value="cancelled", negated=False),
                        )
                    }
                ),
            )
        }
    )
    assert "unrepresented_negation" in validate_business_query_semantics(req, m5)

    # 6. Change AND to OR -> rejected
    m6 = valid_bq.model_copy(
        update={
            "operations": (
                *valid_bq.operations[:2],
                valid_bq.operations[2].model_copy(
                    update={
                        "filter_tree": valid_bq.operations[2].filter_tree.model_copy(update={"logic": "or"})
                    }
                ),
            )
        }
    )
    assert "logic_operator_mismatch:expected_and" in validate_business_query_semantics(req, m6)

    # 7. Remove a grouping dimension -> rejected
    m7 = valid_bq.model_copy(
        update={
            "operations": (
                valid_bq.operations[0].model_copy(update={"group_by": None}),
                valid_bq.operations[1].model_copy(update={"group_by": None}),
                valid_bq.operations[2],
            )
        }
    )
    assert "missing_group_by:category" in validate_business_query_semantics(req, m7)

    # 8. Remove an exclusion -> rejected
    m8 = valid_bq.model_copy(
        update={
            "operations": (
                *valid_bq.operations[:2],
                valid_bq.operations[2].model_copy(
                    update={
                        "filters": (
                            Predicate(field="customer_code", operator="eq", value="C001"),
                            Predicate(field="status", operator="ne", value="cancelled", negated=True),
                        )
                    }
                ),
            )
        }
    )
    assert "missing_exclusion:SO-0001" in validate_business_query_semantics(req, m8)

    # 9. Change date boundaries -> rejected
    m9 = valid_bq.model_copy(
        update={
            "operations": (
                *valid_bq.operations[:2],
                valid_bq.operations[2].model_copy(update={"date_range": ("2027-01-05", "2027-02-28")}),
            )
        }
    )
    assert "date_boundary_mismatch" in validate_business_query_semantics(req, m9)

    # 10. Remove a requested output attribute -> rejected
    m10 = valid_bq.model_copy(
        update={
            "operations": (
                *valid_bq.operations[:2],
                valid_bq.operations[2].model_copy(update={"attributes": ()}),
            )
        }
    )
    assert "missing_attribute:requested_date" in validate_business_query_semantics(req, m10)


def test_m2_multi_aggregation_compiles_both_metrics_and_rejects_invalid_group():
    # Valid multi-aggregation on parts.category -> compiles BOTH MAX(unit_price) and MIN(lead_days)!
    q_ok = "Show the maximum unit price and minimum lead days for each part category"
    compiled = compile_semantic_relational(q_ok)
    assert compiled is not None
    rq, tag = compiled
    assert tag == "relational_grouped_aggregate"
    assert [(m.function, m.field) for m in rq.metrics] == [
        ("max", "unit_price"),
        ("min", "lead_days"),
    ]

    with tempfile.TemporaryDirectory() as td:
        bind = build_isolated_fixture(Path(td) / "agg.sqlite")
        handlers, saved = make_handlers(bind)
        try:
            resp = handlers["/agent/ask"](routes.Request(question=q_ok), role=READER)
            assert resp["status"] == "succeeded", resp
            assert resp["path"] == "direct"
            with bind.connect() as conn:
                oracle = {
                    row[0]: (Decimal(str(row[1])), int(row[2]))
                    for row in conn.execute(
                        text("SELECT category, MAX(unit_price), MIN(lead_days) FROM parts GROUP BY category")
                    ).all()
                }
            ev_rows = next(iter(resp["evidence"].values()))["data"]["rows"]
            actual = {r["category"]: (Decimal(str(r["max_unit_price"])), int(r["min_lead_days"])) for r in ev_rows}
            assert actual == oracle

            # Invalid entity-qualified group ("supplier category") MUST NOT succeed with parts.category!
            q_bad = "Show the maximum unit price and minimum lead days for each supplier category"
            assert compile_semantic_relational(q_bad) is None
            bad_resp = handlers["/agent/ask"](routes.Request(question=q_bad), role=READER)
            assert bad_resp["status"] != "succeeded", bad_resp
        finally:
            restore_routes(saved)
            bind.dispose()


def test_m2_empty_requirement_contract_does_not_auto_pass_non_filler():
    # Benign filler is explicitly meaningful_empty=True.
    assert extract_semantic_requirements("Hello!").meaningful_empty is True

    # Non-filler gibberish/unrecognized words must NOT auto-pass.
    req = extract_semantic_requirements("blorgle snorfle quux")
    assert req.meaningful_empty is False
    dummy_plan = Plan.model_validate(
        {
            "decision": "execute",
            "tasks": [
                {"id": 1, "tool": "list_business_records", "arguments": {"entity": "orders", "limit": 10, "offset": 0}, "dependencies": []}
            ],
        },
        strict=True,
    )
    missing = validate_semantic_completeness("blorgle snorfle quux", dummy_plan)
    assert "unresolved_semantic_content" in missing


def test_m3_adv08_date_range_and_adv10_anchor_exclusion_execute_deterministically():
    with tempfile.TemporaryDirectory() as td:
        bind = build_isolated_fixture(Path(td) / "adv.sqlite")
        handlers, saved = make_handlers(bind)
        try:
            # ADV-10: SO-0001 must be excluded in SQL execution for "other pending orders".
            r10 = handlers["/agent/ask"](
                routes.Request(question="Find the customer of SO-0001 and show their other pending orders"),
                role=READER,
            )
            assert r10["status"] == "succeeded", r10
            assert r10["path"] == "direct"
            orders_task = next(v for v in r10["evidence"].values() if v["tool"] == "get_customer_orders")
            returned_ids = {row["id"] for row in orders_task["data"]}
            assert "SO-0001" not in returned_ids
            assert returned_ids == {"SO-0002", "SO-0006"}

            # ADV-08: ISO date range compiles deterministically without invoking planner.
            start = (date.today() + timedelta(days=1)).isoformat()
            end = (date.today() + timedelta(days=60)).isoformat()
            r08 = handlers["/agent/ask"](
                routes.Request(question=f"Show orders requested between {start} and {end} for C001"),
                role=READER,
            )
            assert r08["status"] == "succeeded", r08
            assert r08["path"] == "direct"
            data = next(iter(r08["evidence"].values()))["data"]
            assert data["total"] >= 1
            assert all(row["customer_code"] == "C001" for row in data["records"])
        finally:
            restore_routes(saved)
            bind.dispose()
