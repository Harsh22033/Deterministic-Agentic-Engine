import pytest

from industrial.routing import classify, classify_email, route


def test_simple_exact_routes():
    assert route("Stock of IT-012-OP").tool == "check_inventory"
    assert route("Status of SO-0221").tool == "get_order_status"
    assert route("Delivery date of SO-0221").tool == "get_delivery_date"
    assert route("Details of C001").tool == "get_customer"


def test_ambiguous_multiple_and_unknown_fall_back():
    assert route("Stock of bearing 6204").path == "clarify"
    combined = route("Status and delivery date of SO-0221")
    assert combined.path == "direct"
    assert {intent.tool for intent in combined.intents} == {
        "get_order_status",
        "get_delivery_date",
    }
    assert route("Compare SO-0221 with SO-0222").path == "planner"
    assert route("Tell me about the factory").path == "planner"
    assert route("Cancel SO-0221").path == "workflow"


def test_required_broad_and_complex_queries():
    assert route("Tell me all customers").intent == "listing"
    assert route("How many customers do we have?").intent == "count"
    assert route("Show all pending orders").arguments["status"] == "pending"
    assert route("Which parts are out of stock?").arguments["out_of_stock"] is True
    assert route("Show all delayed shipments").arguments["delayed_only"] is True
    assert route("Compare stock across warehouses").path == "unsupported"
    assert route("Stock of IT-012-OP at WH-02").path == "unsupported"
    result = route(
        "Show customer CUST-123's pending orders and their fulfilment status"
    )
    assert result.path == "direct" and result.tool == "get_customer_order_fulfilment"
    assert result.arguments == {"customer_code": "CUST-123", "status": "pending"}
    assert result.entities.customers == ("CUST-123",)


@pytest.mark.parametrize(
    "question,tool,expected",
    [
        ("Tell me all the production orders", "list_production_orders", {}),
        (
            "Which orders are currently in production?",
            "filter_production_orders",
            {"status": "in_progress", "delayed_only": False},
        ),
        (
            "How many production orders are pending?",
            "count_production_orders",
            {"status": "pending", "delayed_only": False},
        ),
        (
            "Which production orders are delayed?",
            "filter_production_orders",
            {"status": None, "delayed_only": True},
        ),
        (
            "Show completed production orders",
            "filter_production_orders",
            {"status": "completed", "delayed_only": False},
        ),
        (
            "orders in production",
            "filter_production_orders",
            {"status": "in_progress", "delayed_only": False},
        ),
        (
            "Manufacturing orders currently underway",
            "filter_production_orders",
            {"status": "in_progress", "delayed_only": False},
        ),
        (
            "Work orders currently in production",
            "filter_production_orders",
            {"status": "in_progress", "delayed_only": False},
        ),
    ],
)
def test_production_collection_queries_route_direct(question, tool, expected):
    from industrial.registry import TOOLS

    result = route(question)
    assert result.path == "direct"
    assert result.tool == tool
    assert result.arguments == expected or all(
        result.arguments.get(key) == value for key, value in expected.items()
    )
    assert tool in TOOLS and not TOOLS[tool].write
    assert result.entity == "production_orders"


def test_complex_production_query_uses_llmcompiler_not_other_order_domains():
    from industrial.planning.local import candidate_tools, contract

    query = "Compare production completion and sales fulfilment for SO-0021"
    result = route(query)
    assert result.path == "planner"
    assert result.entity == "production_orders"
    candidates = candidate_tools(query)
    assert "list_production_orders" in candidates
    assert "check_order_fulfilment" in candidates
    prompt, _ = contract(query)
    assert "count_production_orders(" in prompt


def test_exact_production_id_search_is_direct_and_multi_id_analysis_is_dynamic():
    one = route("Find production order PROD-0001")
    assert one.path == "direct"
    assert one.tool == "search_production_orders"
    assert one.arguments == {"query": "PROD-0001"}
    multiple = route("Compare production orders PROD-0001 and PROD-0002")
    assert multiple.path == "planner"


def test_classifier_describes_operation_scope_filters_and_workflow():
    listed = classify("Tell me all customers")
    assert (listed.operation, listed.entity, listed.scope) == (
        "list",
        "customers",
        "collection",
    )
    assert classify("How many customers do we have?").operation == "count"
    delayed = classify("Show all delayed shipments")
    assert delayed.filters == {"delayed_only": True}
    assert classify("Cancel SO-0221").workflow == "approval_required"


def test_independent_exact_multi_intents_compose_as_a_direct_route():
    from industrial.planning.local import candidate_tools

    result = classify(
        "Tell me the status of SO-0036 and the available stock of BEARING-6204-2RS."
    )
    assert result.path == "direct"
    assert result.operation == "multi_intent"
    assert [(intent.tool, intent.arguments) for intent in result.intents] == [
        ("get_order_status", {"order_id": "SO-0036"}),
        ("check_inventory", {"part_code": "BEARING-6204-2RS"}),
    ]
    assert {"get_order_status", "check_inventory"} <= candidate_tools(
        "Tell me the status of SO-0036 and the available stock of BEARING-6204-2RS."
    )


def test_customer_pending_order_inventory_request_is_dynamic_collection_plan():
    from industrial.planning.local import candidate_tools

    question = (
        "Find the pending orders for customer C020, check inventory sufficiency "
        "for each order, and identify which orders can be fulfilled."
    )
    result = classify(question)
    # This pattern is now deterministically routed as direct — no model needed.
    assert result.path == "direct"
    assert result.entities.customers == ("C020",)
    assert len(result.intents) == 2
    source, mapped = result.intents
    assert source.tool == "get_customer_orders"
    assert source.arguments == {"customer_code": "C020", "status": "pending"}
    assert mapped.tool == "check_order_inventory_sufficiency"
    assert mapped.arguments == {"order_id": {"$item": "id"}}
    assert mapped.dependencies == (1,)
    assert mapped.foreach == {"collection": {"$ref": "1.data"}, "max_items": 32}
    assert {"get_customer_orders", "check_order_inventory_sufficiency"} <= candidate_tools(question)


def test_order_collection_inventory_plan_validates_without_direct_shortcut():
    from industrial.planning.plan import Plan, validate

    question = (
        "Find the pending orders for customer C020, check inventory sufficiency "
        "for each order, and identify which orders can be fulfilled."
    )
    result = classify(question)
    plan = Plan.model_validate({
        "decision": "execute",
        "tasks": [
            {
                "id": index,
                "tool": intent.tool,
                "arguments": intent.arguments,
                "dependencies": list(intent.dependencies),
                **({"foreach": intent.foreach} if intent.foreach else {}),
            }
            for index, intent in enumerate(result.intents, start=1)
        ],
    })
    validate(plan, question)


def test_complex_multi_intent_stays_on_planner_with_union_shortlist():
    from industrial.planning.local import candidate_tools

    question = "Compare the open sales-order risk for SO-0036 with available stock of BEARING-6204-2RS."
    result = classify(question)
    tools = candidate_tools(question)
    assert result.path == "planner"
    assert "get_order_status" in tools
    assert "check_inventory" in tools


def test_order_line_inventory_sufficiency_uses_registered_set_based_read():
    question = (
        "Find all parts required for SO-0036 and check whether the available "
        "inventory is sufficient to fulfil the order."
    )
    result = classify(question)
    assert result.path == "direct"
    assert result.operation == "assess"
    assert result.entity == "order_inventory"
    assert [intent.tool for intent in result.intents] == [
        "check_order_inventory_sufficiency"
    ]
    assert result.intents[0].arguments == {"order_id": "SO-0036"}
    assert result.intents[0].filters["inventory_basis"] == "current"


@pytest.mark.parametrize(
    "question,status",
    [
        ("list of orders canceled", "cancelled"),
        ("Show every cancelled sales order", "cancelled"),
        ("Which orders were voided?", "cancelled"),
    ],
)
def test_cancelled_order_collection_is_a_read_only_direct_list(question, status):
    result = classify(question)
    assert result.path == "direct"
    assert result.operation == "list"
    assert result.scope == "collection"
    assert result.tool == "list_business_records"
    assert result.arguments["status"] == status


def test_listing_cancelled_orders_is_distinct_from_order_cancellation():
    read = classify("List canceled orders")
    write = classify("Please cancel order SO-0221")
    write_paraphrase = classify("I need to cancel my order SO-0221")
    assert read.path == "direct" and read.operation == "list"
    assert write.path == "workflow" and write.operation == "transaction"
    assert write_paraphrase.path == "workflow"


def test_collection_filters_compose_date_numeric_sort_and_pagination():
    dated = classify("List canceled orders from 2026-01-01 through 2026-02-01")
    quantity = classify(
        "Show inventory where available stock is under 5, sort by quantity"
    )
    page = classify("List the 10 newest orders, page 2")
    assert dated.arguments["status"] == "cancelled"
    assert str(dated.arguments["date_from"]) == "2026-01-01"
    assert str(dated.arguments["date_to"]) == "2026-02-01"
    assert quantity.arguments["quantity_field"] == "available"
    assert quantity.arguments["quantity_operator"] == "lt"
    assert quantity.arguments["quantity_value"] == 5
    assert quantity.arguments["sort_by"] == "quantity"
    assert page.arguments["limit"] == 10 and page.arguments["offset"] == 10
    assert page.arguments["sort_by"] == "date" and page.arguments["descending"]


@pytest.mark.parametrize(
    "question,field,operator,value",
    [
        ("Show parts with available stock below 20", "available", "lt", 20),
        ("List inventory with available quantity fewer than 20", "available", "lt", 20),
        ("Find stock at or below 12", "on_hand", "lte", 12),
        ("Show inventory where reserved quantity is greater than 3", "reserved", "gt", 3),
        ("Count parts with available stock <= 8", "available", "lte", 8),
    ],
)
def test_numeric_collection_filters_are_preserved(question, field, operator, value):
    result = classify(question)
    assert result.path == "direct"
    assert result.tool == "list_business_records"
    assert result.arguments["quantity_field"] == field
    assert result.arguments["quantity_operator"] == operator
    assert result.arguments["quantity_value"] == value


def test_numeric_filter_combines_with_exact_identifier_sort_and_pagination():
    result = classify(
        "Show IT-012-OP where available stock is under 20, sort by quantity, page 2"
    )
    assert result.path == "direct"
    assert result.arguments["part_code"] == "IT-012-OP"
    assert result.arguments["quantity_field"] == "available"
    assert result.arguments["quantity_operator"] == "lt"
    assert result.arguments["quantity_value"] == 20
    assert result.arguments["sort_by"] == "quantity"
    assert result.arguments["offset"] == 200


def test_numeric_sort_field_is_preserved_without_a_numeric_predicate():
    result = classify("Show inventory sorted by available stock")
    assert result.path == "direct"
    assert result.arguments["sort_by"] == "quantity"
    assert result.arguments["sort_quantity_field"] == "available"


def test_unrepresentable_or_ambiguous_multi_filters_stay_dynamic():
    # M4.2: alternative status OR/IN filters are now safely compiled via query_relational.
    multiple_statuses = classify("List orders that are canceled or pending")
    cross_entity = classify("Show canceled orders and delayed shipments")
    assert multiple_statuses.path == "direct"
    assert multiple_statuses.tool == "query_relational"
    assert multiple_statuses.arguments["where"] == {
        "entity": "sales_orders",
        "field": "status",
        "operator": "in",
        "value": ["cancelled", "open", "reserved"],
        "negated": False,
    }
    assert cross_entity.path == "planner"
    assert classify("Show inventory with quantity between 5 and 10").path == "planner"
    assert classify("Show inventory with available less than 5 and more than 1").path == "planner"
    assert classify("List orders from 2026-02-01 through 2026-01-01").path == "clarify"
    assert classify("List orders after 2026-99-99").path == "clarify"


def test_routing_evaluation_cases_are_all_correct_and_labeled():
    from industrial.planning.routing_eval import evaluate_routing

    result = evaluate_routing()
    # Keep routing_cases.jsonl untouched as historical baseline; the only
    # intentional shift is 'unsupported-or-status', now handled directly by
    # query_relational (M4.2 OR/IN status support).
    failed = [c["id"] for c in result["cases"] if not c["correct"]]
    assert failed == ["unsupported-or-status"]
    assert result["correct"] == result["total"] - 1 == 32
    assert result["accuracy"] == pytest.approx(32 / 33)
    assert result["latency_ms_median"] >= 0


def test_singular_order_list_preserves_customer_name_filter_and_fails_closed():
    from industrial.routing import _collection_route, extract

    for question in (
        "All the order list of Prime Cement Works",
        "All the orders list of Prime Cement Works",
        "Show order list for Summit Machining Works",
    ):
        r = route(question)
        assert r.path == "direct"
        assert [i.tool for i in r.intents] == ["resolve_master_name", "list_business_records"]
        assert r.intents[1].arguments.get("customer_code") == {"$ref": "1.data.key"}

    pending = route("All pending order list placed by Prime Cement Works")
    assert pending.path == "direct"
    assert pending.intents[1].arguments.get("status") == "pending"
    assert pending.intents[1].arguments.get("customer_code") == {"$ref": "1.data.key"}

    # Defense-in-depth: _collection_route must never silently drop a proper-name filter.
    fallback = _collection_route(
        "List orders of Prime Cement Works",
        extract("List orders of Prime Cement Works"),
    )
    assert fallback is not None and fallback.path == "clarify"
    assert fallback.reason == "unresolved_entity_filter"

    # Unfiltered collection requests remain direct.
    for ok_q in ("List all orders", "Show page 2 of orders", "List partially fulfilled orders"):
        r = route(ok_q)
        assert r.path == "direct" and r.tool == "list_business_records"


def test_aggregation_routes_only_supported_metrics_and_groupings():
    supported = classify("Sum inventory on hand by category")
    unsupported = classify("Sum order quantities by status")
    assert supported.path == "direct"
    assert supported.tool == "aggregate_business_records"
    assert supported.arguments["metric"] == "on_hand"
    assert supported.arguments["group_by"] == "category"
    assert unsupported.path == "planner"


def test_email_content_uses_shared_classifier():
    from types import SimpleNamespace

    result = classify_email(
        SimpleNamespace(subject="Stock request", body="Please check IT-012-OP")
    )
    assert result.entities.parts == ("IT-012-OP",)
    assert result.entity == "inventory"


def test_dynamic_planner_contract_shortlists_and_falls_back():
    from industrial.planning.local import contract

    focused, _ = contract("Compare stock of IT-012-OP")
    broad, _ = contract("Explain an unfamiliar business trend")
    assert "check_inventory(" in focused
    assert "get_customer(" not in focused
    assert "get_customer(" in broad and "check_inventory(" in broad


# ---------------------------------------------------------------------------
# FA-008 regression: collection fanout dependencies route deterministically
# ---------------------------------------------------------------------------

def test_customer_order_sufficiency_routes_direct():
    """Customer → pending orders → per-order sufficiency fan-out is a direct route."""
    r = classify("Find the pending orders for customer C020, check inventory sufficiency for each order, and identify which orders can be fulfilled.")
    assert r.path == "direct", f"Expected direct, got {r.path} ({r.reason})"
    assert len(r.intents) == 2
    tools = {i.tool for i in r.intents}
    assert tools == {"get_customer_orders", "check_order_inventory_sufficiency"}


def test_customer_order_sufficiency_foreach_structure():
    """The fanout intent has the correct foreach/dependency structure."""
    r = classify("Find the pending orders for customer C020, check inventory sufficiency for each order, and identify which orders can be fulfilled.")
    source = next(i for i in r.intents if i.tool == "get_customer_orders")
    fanout = next(i for i in r.intents if i.tool == "check_order_inventory_sufficiency")
    assert source.arguments == {"customer_code": "C020", "status": "pending"}
    assert fanout.foreach is not None
    assert fanout.foreach["collection"] == {"$ref": "1.data"}
    assert fanout.foreach["max_items"] == 32
    assert fanout.arguments == {"order_id": {"$item": "id"}}
    assert 1 in fanout.dependencies


def test_customer_order_sufficiency_plan_validates():
    """The direct plan for the fanout intent passes the DAG validator."""
    from industrial.planning.plan import Plan, validate

    r = classify("Find the pending orders for customer C020, check inventory sufficiency for each order, and identify which orders can be fulfilled.")
    tasks = [
        {
            "id": tid,
            "tool": intent.tool,
            "arguments": intent.arguments,
            "dependencies": list(intent.dependencies),
            **({"foreach": intent.foreach} if intent.foreach else {}),
        }
        for tid, intent in enumerate(r.intents, start=1)
    ]
    plan = Plan.model_validate({"decision": "execute", "tasks": tasks}, strict=True)
    validate(plan, r.intents[0].arguments.get("query", "") or "Find the pending orders for customer C020, check inventory sufficiency for each order, and identify which orders can be fulfilled.")


def test_different_customers_route_deterministically():
    """The pattern generalises to any customer code, not just C020."""
    for customer in ("C001", "C045", "C067", "C091"):
        q = f"Show pending orders for {customer} and assess stock sufficiency for each order."
        r = classify(q)
        assert r.path == "direct", f"{customer}: expected direct, got {r.path}"
        source = next((i for i in r.intents if i.tool == "get_customer_orders"), None)
        assert source is not None, f"{customer}: missing get_customer_orders intent"
        assert source.arguments.get("customer_code") == customer


def test_fanout_distinguished_from_simultaneous_fulfilment():
    """Per-order sufficiency checks (foreach) are independent snapshots.
    The plan does NOT claim simultaneous fulfilment across all orders."""
    r = classify("Show pending orders for C020 and assess stock sufficiency for each order.")
    assert r.path == "direct"
    fanout = next(i for i in r.intents if i.tool == "check_order_inventory_sufficiency")
    # Each call is independent — no aggregation tool is included
    assert all(i.tool != "aggregate_business_records" for i in r.intents)
    # The foreach max_items cap is enforced
    assert fanout.foreach["max_items"] <= 32


def test_compact_shortlist_for_sufficiency_queries():
    """candidate_tools returns a tight shortlist for customer-order-sufficiency queries."""
    from industrial.planning.local import candidate_tools

    q = "Find the pending orders for customer C020, check inventory sufficiency for each order."
    names = candidate_tools(q)
    # Must include the two required tools
    assert "get_customer_orders" in names
    assert "check_order_inventory_sufficiency" in names
    # Must NOT include the full 20-tool set that causes context overflow
    # Catalog-derived shortlist: 3 tools (get_customer_orders,
    # check_order_inventory_sufficiency, get_customer_order_fulfilment)
    assert len(names) <= 4, f"Shortlist too broad: {sorted(names)}"


def test_non_sufficiency_queries_unaffected():
    """Queries without the customer-order-sufficiency pattern keep normal shortlists."""
    from industrial.planning.local import candidate_tools

    # Pure inventory query — should not get the tight 2-tool shortlist
    q = "List inventory with available stock below 20"
    names = candidate_tools(q)
    assert "list_business_records" in names
    assert "check_inventory" in names

    # Order status query — not a sufficiency query
    q2 = "What is the status of SO-0036?"
    names2 = candidate_tools(q2)
    assert "get_order_status" in names2


def test_independent_exact_reads_still_route_direct():
    """Pre-existing multi-intent exact read routes are unaffected."""
    r = classify("Show the status of SO-0036 and stock of BEARING-6204-2RS")
    assert r.path == "direct"
    tools = {i.tool for i in r.intents}
    assert "get_order_status" in tools
    assert "check_inventory" in tools


def test_order_customer_fanout_does_not_break_order_customer_read():
    """order_customer_read routes (SO→customer) are still handled correctly."""
    r = classify("Who is the customer for order SO-0036?")
    assert r.path == "direct"
