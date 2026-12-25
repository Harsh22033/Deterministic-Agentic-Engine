"""Milestone 3 stabilization regression tests.

Covers:
  - Extended BusinessQuery IR: nested AND/OR/NOT PredicateGroup, depth limit, cycle check, JSON round-trip
  - Fail-closed compiler: never drops negated, ne, not_in, in, contains or OR predicates
  - Deterministic compilation from AND-only PredicateGroup
  - Independent semantic completeness gate (rejects incomplete plans before execution)
  - D6 multi-operation extraction (customer name & exact customer ID & exact order ID)
  - D7 compositional routing (shipments by customer/order, customer+other orders, customer PO-XXXX, lines+delivery)
  - Authorization enforcement (customer_bound scope cannot be overridden or bypassed)
  - LLMCompiler correction hints for incomplete_semantic_coverage
"""

from decimal import Decimal

import pytest
from pydantic import ValidationError

from industrial.business_query import (
    BusinessOperation,
    BusinessQuery,
    CoverageRequirement,
    Predicate,
    PredicateGroup,
    ToolHint,
    compile_query,
    enforce_customer_authorization,
    extract_semantic_requirements,
    interpret_query,
    validate_semantic_completeness,
)
from industrial.planning.local import REPAIRABLE, correction_hint
from industrial.planning.plan import Invalid, Plan, validate
from industrial.routing import classify

# ---------------------------------------------------------------------------
# 1. Nested boolean predicate IR & serialization
# ---------------------------------------------------------------------------

def test_ir_nested_boolean_predicates_round_trip_json():
    tree = PredicateGroup(
        logic="and",
        items=(
            Predicate(field="status", operator="eq", value="open"),
            PredicateGroup(
                logic="or",
                items=(
                    Predicate(field="status", operator="eq", value="reserved"),
                    Predicate(field="status", operator="eq", value="partial"),
                ),
            ),
            PredicateGroup(
                logic="and",
                negated=True,
                items=(Predicate(field="customer_code", operator="eq", value="C099"),),
            ),
        ),
    )
    query = BusinessQuery(
        operations=(
            BusinessOperation(
                kind="list",
                entity="sales_orders",
                filter_tree=tree,
                tool_hint=ToolHint(tool_name="list_business_records", entity_literal="orders"),
            ),
        ),
        coverage=CoverageRequirement(
            entities=("sales_orders",),
            boolean_features=("or_predicate", "negation"),
        ),
    )
    raw = query.model_dump_json()
    restored = BusinessQuery.model_validate_json(raw)
    assert restored == query
    assert restored.operations[0].filter_tree.logic == "and"
    assert restored.operations[0].filter_tree.items[1].logic == "or"
    assert restored.operations[0].filter_tree.items[2].negated is True


def test_ir_predicate_group_rejects_excessive_nesting_depth():
    node: Predicate | PredicateGroup = Predicate(field="status", operator="eq", value="open")
    with pytest.raises(ValidationError, match="maximum depth"):
        for _ in range(6):
            node = PredicateGroup(logic="and", items=(node,))


def test_ir_rejects_dependency_cycles_and_invalid_fields():
    with pytest.raises(ValidationError, match="cycle"):
        BusinessQuery(
            operations=(
                BusinessOperation(kind="lookup", entity="sales_orders", identifiers={"id": "SO-0001"}, depends_on=(1,)),
                BusinessOperation(kind="lookup", entity="customers", identifiers={"code": "C001"}, depends_on=(0,)),
            )
        )
    with pytest.raises(ValidationError, match="not registered"):
        BusinessOperation(
            kind="list",
            entity="sales_orders",
            filter_tree=PredicateGroup(
                logic="and",
                items=(Predicate(field="nonexistent_column", operator="eq", value="x"),),
            ),
        )


# ---------------------------------------------------------------------------
# 2. Fail-closed compiler for unsupported boolean predicates
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "op",
    [
        BusinessOperation(
            kind="list",
            entity="sales_orders",
            filters=(Predicate(field="status", operator="eq", value="cancelled", negated=True),),
            tool_hint=ToolHint(tool_name="list_business_records", entity_literal="orders"),
        ),
        BusinessOperation(
            kind="list",
            entity="sales_orders",
            filters=(Predicate(field="status", operator="ne", value="cancelled"),),
            tool_hint=ToolHint(tool_name="list_business_records", entity_literal="orders"),
        ),
        BusinessOperation(
            kind="list",
            entity="sales_orders",
            filters=(Predicate(field="status", operator="not_in", value=("cancelled", "fulfilled")),),
            tool_hint=ToolHint(tool_name="list_business_records", entity_literal="orders"),
        ),
        BusinessOperation(
            kind="list",
            entity="sales_orders",
            filters=(Predicate(field="status", operator="in", value=("open", "partial")),),
            tool_hint=ToolHint(tool_name="list_business_records", entity_literal="orders"),
        ),
        BusinessOperation(
            kind="list",
            entity="sales_orders",
            filter_tree=PredicateGroup(
                logic="or",
                items=(
                    Predicate(field="status", operator="eq", value="open"),
                    Predicate(field="status", operator="eq", value="partial"),
                ),
            ),
            tool_hint=ToolHint(tool_name="list_business_records", entity_literal="orders"),
        ),
        BusinessOperation(
            kind="list",
            entity="sales_orders",
            filter_tree=PredicateGroup(
                logic="and",
                negated=True,
                items=(Predicate(field="status", operator="eq", value="cancelled"),),
            ),
            tool_hint=ToolHint(tool_name="list_business_records", entity_literal="orders"),
        ),
    ],
)
def test_compiler_fails_closed_on_unsupported_boolean_predicates(op):
    bq = BusinessQuery(operations=(op,), complete=True)
    assert compile_query(bq) is None


def test_compiler_flattens_and_only_filter_tree_deterministically():
    tree = PredicateGroup(
        logic="and",
        items=(
            Predicate(field="status", operator="eq", value="open"),
            PredicateGroup(
                logic="and",
                items=(Predicate(field="on_hand", operator="lt", value=Decimal(10)),),
            ),
        ),
    )
    # Inventory entity supports on_hand; use sales_orders with status only for exact match
    order_tree = PredicateGroup(
        logic="and",
        items=(
            PredicateGroup(
                logic="and",
                items=(Predicate(field="status", operator="eq", value="partial"),),
            ),
        ),
    )
    bq = BusinessQuery(
        operations=(
            BusinessOperation(
                kind="list",
                entity="sales_orders",
                filter_tree=order_tree,
                tool_hint=ToolHint(tool_name="list_business_records", entity_literal="orders"),
            ),
        )
    )
    p1 = compile_query(bq)
    p2 = compile_query(BusinessQuery.model_validate_json(bq.model_dump_json()))
    assert p1 == p2
    assert p1["tasks"][0]["arguments"]["status"] == "partial"
    assert tree.logic == "and"


# ---------------------------------------------------------------------------
# 3. Pre-execution semantic completeness gate & planner feedback
# ---------------------------------------------------------------------------

def test_semantic_completeness_rejects_partial_plan_missing_delivery_date():
    question = (
        "Find pending orders for Summit Machining Works and check inventory sufficiency "
        "and expected delivery dates for each."
    )
    partial_plan = Plan.model_validate(
        {
            "decision": "execute",
            "tasks": [
                {"id": 1, "tool": "resolve_master_name", "arguments": {"domain": "customers", "name": "Summit Machining Works"}, "dependencies": []},
                {"id": 2, "tool": "get_customer_orders", "arguments": {"customer_code": {"$ref": "1.data.key"}, "status": "pending"}, "dependencies": [1]},
                {
                    "id": 3,
                    "tool": "check_order_inventory_sufficiency",
                    "arguments": {"order_id": {"$item": "id"}},
                    "dependencies": [2],
                    "foreach": {"collection": {"$ref": "2.data"}, "max_items": 32},
                },
            ],
        },
        strict=True,
    )
    missing = validate_semantic_completeness(question, partial_plan)
    assert "missing_operation:delivery_date" in missing
    assert "missing_foreach:delivery_date" in missing

    with pytest.raises(Invalid) as exc_info:
        validate(partial_plan, question)
    assert exc_info.value.code in {"missing_name_constraint", "incomplete_semantic_coverage"}


def test_semantic_completeness_flags_incomplete_model_plan_for_exact_orders():
    question = "Check inventory sufficiency and expected delivery date for SO-0001 and SO-0002"
    incomplete = Plan.model_validate(
        {
            "decision": "execute",
            "tasks": [
                {"id": 1, "tool": "get_delivery_date", "arguments": {"order_id": "SO-0001"}, "dependencies": []},
                {"id": 2, "tool": "get_delivery_date", "arguments": {"order_id": "SO-0002"}, "dependencies": []},
            ],
        },
        strict=True,
    )
    missing = validate_semantic_completeness(question, incomplete)
    assert "missing_operation:inventory_sufficiency" in missing
    with pytest.raises(Invalid):
        validate(incomplete, question)


def test_incomplete_semantic_coverage_is_repairable_with_actionable_hint():
    assert "incomplete_semantic_coverage" in REPAIRABLE
    hint = correction_hint(
        "incomplete_semantic_coverage",
        {"missing": ["missing_operation:delivery_date", "missing_foreach:delivery_date"]},
    )
    assert "missing_operation:delivery_date" in hint
    assert "missing_foreach:delivery_date" in hint


def test_extract_semantic_requirements_detects_negation_and_or():
    req_neg = extract_semantic_requirements("List all orders excluding cancelled")
    assert "negation" in req_neg.boolean_features

    req_or = extract_semantic_requirements("List orders that are partial or cancelled")
    assert "or_predicate" in req_or.boolean_features

    req_pending = extract_semantic_requirements("List orders with status open or reserved")
    assert "or_predicate" not in req_pending.boolean_features


# ---------------------------------------------------------------------------
# 4. D6 multi-operation & D7 compositional routing
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "question,expected_tools",
    [
        (
            "Find pending orders for Summit Machining Works and check inventory sufficiency and expected delivery dates for each.",
            ["resolve_master_name", "get_customer_orders", "check_order_inventory_sufficiency", "get_delivery_date"],
        ),
        (
            "Find pending orders for C001 and check inventory sufficiency and expected delivery dates for each.",
            ["get_customer_orders", "check_order_inventory_sufficiency", "get_delivery_date"],
        ),
        (
            "Show status and delivery date and lines for SO-0001",
            ["get_order_status", "get_delivery_date", "get_order_lines"],
        ),
        (
            "Show pending orders for Summit Machining Works and their delivery dates",
            ["resolve_master_name", "get_customer_orders", "get_delivery_date"],
        ),
        (
            "Show delayed shipments for C001",
            ["list_business_records"],
        ),
        (
            "List shipments for SO-0001",
            ["list_business_records"],
        ),
        (
            "Which customer placed order SO-0001 and what are their other orders?",
            ["get_order_status", "get_customer", "get_customer_orders"],
        ),
        (
            "Find customer PO-0500",
            ["resolve_po_party"],
        ),
        (
            "Show order lines and delivery date for SO-0001",
            ["get_delivery_date", "get_order_lines"],
        ),
        (
            "Which supplier supplies BEARING-6204-2RS?",
            ["get_part", "get_supplier_details"],
        ),
        (
            "Which customer is associated with shipment SHIP-0001?",
            ["get_shipment_status", "get_order_status", "get_customer"],
        ),
        (
            "Check inventory sufficiency and expected delivery date for SO-0001 and SO-0002",
            ["get_delivery_date", "get_delivery_date", "check_order_inventory_sufficiency", "check_order_inventory_sufficiency"],
        ),
        (
            "Show top 5 customers by unfulfilled value",
            ["order_portfolio"],
        ),
    ],
)
def test_d6_and_d7_compositional_queries_route_direct_and_validate(question, expected_tools):
    route = classify(question)
    assert route.path == "direct", f"Expected direct for {question!r}, got {route.path} ({route.reason})"
    actual_tools = [i.tool for i in route.intents] if route.intents else [route.tool]
    assert actual_tools == expected_tools
    tasks = [
        {
            "id": idx,
            "tool": i.tool,
            "arguments": i.arguments,
            "dependencies": list(i.dependencies),
            **({"foreach": i.foreach} if i.foreach else {}),
        }
        for idx, i in enumerate(route.intents, 1)
    ] if route.intents else [
        {"id": 1, "tool": route.tool, "arguments": route.arguments or {}, "dependencies": []}
    ]
    plan = Plan.model_validate({"decision": "execute", "tasks": tasks}, strict=True)
    validated = validate(plan, question)
    assert validate_semantic_completeness(question, validated) == []
    bq = interpret_query(question, selected=route)
    assert bq.complete is True
    assert compile_query(bq) is not None


# ---------------------------------------------------------------------------
# 5. Customer authorization enforcement (fail-closed)
# ---------------------------------------------------------------------------

def test_customer_authorization_cannot_be_overridden_or_dropped():
    # Unbound customer-scoped query must fail closed under customer_bound
    unbound = BusinessQuery(
        operations=(
            BusinessOperation(
                kind="list",
                entity="sales_orders",
                tool_hint=ToolHint(tool_name="list_business_records", entity_literal="orders"),
            ),
        ),
        authorization_scope="customer_bound",
        authorized_customer="C001",
    )
    assert compile_query(unbound) is None

    # Enforcing C001 pins customer_code
    bound = enforce_customer_authorization(
        BusinessQuery(
            operations=(
                BusinessOperation(
                    kind="list",
                    entity="sales_orders",
                    tool_hint=ToolHint(tool_name="list_business_records", entity_literal="orders"),
                ),
            )
        ),
        "C001",
    )
    assert bound.authorization_scope == "customer_bound"
    assert bound.authorized_customer == "C001"
    compiled = compile_query(bound)
    assert compiled is not None
    assert compiled["tasks"][0]["arguments"]["customer_code"] == "C001"

    # Conflicting customer_code raises ValueError
    foreign = BusinessQuery(
        operations=(
            BusinessOperation(
                kind="list",
                entity="sales_orders",
                identifiers={"customer_code": "C002"},
                tool_hint=ToolHint(tool_name="list_business_records", entity_literal="orders"),
            ),
        )
    )
    with pytest.raises(ValueError, match="customer_authorization_conflict"):
        enforce_customer_authorization(foreign, "C001")
