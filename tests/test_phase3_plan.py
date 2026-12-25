"""Pure planner contract tests. No model or database is contacted."""

import pytest
from pydantic import ValidationError

from industrial.planning.plan import Invalid, Plan, parse, resolve, validate


def task(id=1, tool="get_part", arguments=None, dependencies=None):
    return {
        "id": id,
        "tool": tool,
        "arguments": arguments or {"part_code": "BEARING-6204-2RS"},
        "dependencies": dependencies or [],
    }


def plan(*tasks, decision="execute"):
    return Plan.model_validate({"decision": decision, "tasks": list(tasks)})


def test_strict_json_and_schema():
    metrics = {}
    with pytest.raises(Invalid):
        parse(
            '{"decision":"execute","decision":"clarify","tasks":[]}', "lookup", metrics
        )
    with pytest.raises(Invalid):
        parse('{"decision":"execute","tasks":[],"extra":true}', "lookup", metrics)
    with pytest.raises(Invalid):
        parse('{"decision":NaN,"tasks":[]}', "lookup", metrics)
    assert metrics.get("json_valid") is True


def test_decision_and_task_array_must_agree():
    question = "What is the status of SO-0036?"
    with pytest.raises(Invalid, match="empty_or_unexpected_tasks"):
        validate(plan(decision="execute"), question)
    with pytest.raises(Invalid, match="empty_or_unexpected_tasks"):
        validate(
            plan(task(tool="get_order_status", arguments={"order_id": "SO-0036"}), decision="unsupported"),
            question,
        )


def test_typed_collection_map_is_allowed_only_from_registered_list_outputs():
    mapped = Plan.model_validate({
        "decision": "execute",
        "tasks": [
            task(tool="get_order_lines", arguments={"order_id": "SO-0001"}),
            {
                "id": 2,
                "tool": "check_part_availability",
                "arguments": {
                    "part_code": {"$item": "part_code"},
                    "quantity": {"$item": "quantity"},
                },
                "dependencies": [1],
                "foreach": {
                    "collection": {"$ref": "1.data"},
                    "max_items": 12,
                },
            },
        ],
    })
    validate(mapped, "List active line items for SO-0001 and check each line quantity against stock.")
    invalid_type = mapped.model_dump(by_alias=True)
    invalid_type["tasks"][1]["arguments"]["quantity"] = {"$item": "part_code"}
    with pytest.raises(Invalid, match="invalid_collection_reference"):
        validate(Plan.model_validate(invalid_type), "List active line items for SO-0001 and check each line quantity against stock.")
    invalid_dependency = mapped.model_dump(by_alias=True)
    invalid_dependency["tasks"][1]["dependencies"] = []
    with pytest.raises(Invalid, match="invalid_collection_reference"):
        validate(Plan.model_validate(invalid_dependency), "List active line items for SO-0001 and check each line quantity against stock.")


def test_collection_map_rejects_unregistered_write_tools_and_excessive_fanout():
    raw = {
        "decision": "execute",
        "tasks": [
            task(tool="get_order_lines", arguments={"order_id": "SO-0001"}),
            {
                "id": 2,
                "tool": "cancel_order",
                "arguments": {"order_id": {"$item": "part_code"}},
                "dependencies": [1],
                "foreach": {"collection": {"$ref": "1.data"}, "max_items": 32},
            },
        ],
    }
    with pytest.raises(Invalid, match="forbidden_tool"):
        validate(Plan.model_validate(raw), "List active line items for SO-0001 and inspect them.")
    too_many = {
        "decision": "execute",
        "tasks": [task(tool="get_order_lines", arguments={"order_id": "SO-0001"})]
        + [
            {
                "id": task_id,
                "tool": "check_part_availability",
                "arguments": {"part_code": {"$item": "part_code"}, "quantity": {"$item": "quantity"}},
                "dependencies": [1],
                "foreach": {"collection": {"$ref": "1.data"}, "max_items": 32},
            }
            for task_id in (2, 3, 4)
        ],
    }
    with pytest.raises(Invalid, match="excessive_fanout"):
        validate(Plan.model_validate(too_many), "List active line items for SO-0001 and check stock.")


def test_unknown_tool_and_write_tool_rejected():
    with pytest.raises(Invalid, match="unknown_tool"):
        validate(plan(task(tool="not_registered")), "look up BEARING-6204-2RS")
    with pytest.raises(Invalid, match="forbidden_tool"):
        validate(
            plan(task(tool="cancel_order", arguments={"order_id": "SO-0001"})),
            "check SO-0001",
        )


def test_invalid_arguments_and_extra_fields():
    with pytest.raises(Invalid):
        validate(
            plan(
                task(
                    tool="get_customer",
                    arguments={"customer_code": "C001", "sql": "DROP TABLE customers"},
                )
            ),
            "look up C001",
        )
    with pytest.raises(Invalid):
        validate(plan(task(tool="get_customer", arguments={})), "look up C001")


@pytest.mark.parametrize(
    "question,arg",
    [
        ("look up BEARING-6204", "BEARING-6204-2RS"),
        ("look up C001", "C002"),
        ("check SO-0001", "SO-0002"),
    ],
)
def test_exact_identifiers(question, arg):
    key = (
        "part_code"
        if arg.startswith("BEARING")
        else "customer_code"
        if arg.startswith("C")
        else "order_id"
    )
    tool = (
        "get_part"
        if key == "part_code"
        else "get_customer"
        if key == "customer_code"
        else "get_order_status"
    )
    with pytest.raises(Invalid, match="identifier_mismatch"):
        validate(plan(task(tool=tool, arguments={key: arg})), question)


def test_valid_exact_part_case_and_suffix():
    validate(plan(task()), "look up BEARING-6204-2RS")


def test_numeric_constraints_must_be_present_exactly_in_dynamic_plan():
    question = "Show parts with available stock below 20"
    valid = task(
        tool="list_business_records",
        arguments={
            "entity": "inventory",
            "quantity_field": "available",
            "quantity_operator": "lt",
            "quantity_value": 20,
        },
    )
    validate(plan(valid), question)
    omitted = task(tool="list_business_records", arguments={"entity": "inventory"})
    with pytest.raises(Invalid, match="omitted_or_added_numeric_constraint"):
        validate(plan(omitted), question)
    wrong = task(
        tool="list_business_records",
        arguments={
            "entity": "inventory",
            "quantity_field": "available",
            "quantity_operator": "lte",
            "quantity_value": 20,
        },
    )
    with pytest.raises(Invalid, match="omitted_or_added_numeric_constraint"):
        validate(plan(wrong), question)


def test_dynamic_plan_preserves_combined_status_date_sort_and_pagination():
    question = "List cancelled orders after 2026-01-01, sort by date descending, page 2"
    complete = task(
        tool="list_business_records",
        arguments={
            "entity": "orders",
            "status": "cancelled",
            "date_from": "2026-01-01",
            "date_field": "requested",
            "sort_by": "date",
            "descending": True,
            "limit": 200,
            "offset": 200,
        },
    )
    validate(plan(complete), question)
    omitted = task(
        tool="list_business_records",
        arguments={
            "entity": "orders",
            "status": "cancelled",
            "date_from": "2026-01-01",
            "date_field": "requested",
            "limit": 200,
            "offset": 200,
        },
    )
    with pytest.raises(Invalid, match="omitted_sort_filter"):
        validate(plan(omitted), question)


def test_independent_multi_intent_plan_requires_each_identifier_on_compatible_tool():
    question = "Tell me the status of SO-0036 and the available stock of BEARING-6204-2RS."
    complete = plan(
        task(tool="get_order_status", arguments={"order_id": "SO-0036"}),
        task(
            id=2,
            tool="check_inventory",
            arguments={"part_code": "BEARING-6204-2RS"},
        ),
    )
    validate(complete, question)
    missing_order = plan(
        task(tool="check_inventory", arguments={"part_code": "BEARING-6204-2RS"})
    )
    with pytest.raises(Invalid, match="omitted_identifier"):
        validate(missing_order, question)


def test_status_filters_are_bound_to_their_corresponding_entity_task():
    question = "Show canceled orders and delayed shipments"
    valid = plan(
        task(
            tool="list_business_records",
            arguments={"entity": "orders", "status": "cancelled"},
        ),
        task(
            id=2,
            tool="list_business_records",
            arguments={"entity": "shipments", "status": "delayed"},
        ),
    )
    validate(valid, question)
    mismatched = plan(
        task(
            tool="list_business_records",
            arguments={"entity": "orders", "status": "delayed"},
        ),
        task(
            id=2,
            tool="list_business_records",
            arguments={"entity": "shipments", "status": "cancelled"},
        ),
    )
    with pytest.raises(Invalid, match="filter_mismatch"):
        validate(mismatched, question)


def test_customer_identifier_can_filter_registered_order_collection():
    question = "Find pending orders for customer C020"
    validate(
        plan(task(
            tool="list_business_records",
            arguments={
                "entity": "orders",
                "customer_code": "C020",
                "status": "pending",
                "limit": 200,
                "offset": 0,
            },
        )),
        question,
    )


def test_llama_json_schema_is_tool_specific_and_uses_registered_argument_types():
    from industrial.planning.local import contract

    _, schema = contract("")
    task_schema = schema["properties"]["tasks"]["items"]
    branches = task_schema["oneOf"]
    by_tool = {
        branch["properties"]["tool"]["enum"][0]: branch
        for branch in branches
    }
    customer_args = by_tool["get_customer"]["properties"]["arguments"]
    assert set(customer_args["properties"]) == {"customer_code"}
    assert "supplier_code" not in customer_args["properties"]
    supplier_args = by_tool["get_supplier_details"]["properties"]["arguments"]
    supplier_code = supplier_args["properties"]["supplier_code"]["anyOf"][0]
    assert supplier_code["type"] == "string"
    assert supplier_code["pattern"] == r"^[A-Za-z0-9][A-Za-z0-9._/+-]*$"
    assert "null" not in str(supplier_code)
    production_args = by_tool["filter_production_orders"]["properties"]["arguments"]
    status_shapes = production_args["properties"]["status"]["anyOf"][0]["anyOf"]
    status_values = next(shape["enum"] for shape in status_shapes if "enum" in shape)
    assert "in_progress" in status_values


def test_invalid_argument_feedback_names_field_and_expected_schema():
    from industrial.planning.local import correction_hint

    metrics = {}
    with pytest.raises(Invalid, match="invalid_arguments") as error:
        validate(
            plan(task(tool="get_supplier_details", arguments={
                "supplier_code": "S001", "customer_code": "C001"
            })),
            "Get supplier S001 details for customer C001",
        )
    assert error.value.details["invalid_fields"] == ["customer_code"]
    assert "supplier_code" in error.value.details["allowed_fields"]
    unknown_field_hint = correction_hint("invalid_arguments", error.value.details)
    assert "customer_code" in unknown_field_hint
    assert "supplier_code" in unknown_field_hint
    from industrial.planning.plan import decode

    with pytest.raises(Invalid, match="invalid_plan"):
        decode(
            '{"decision":"execute","tasks":[{"id":1,"tool":"get_supplier_details",'
            '"arguments":{"supplier_code":null},"dependencies":[]}]}',
            metrics,
        )
    schema_errors = metrics["schema_errors"]
    assert any(item.get("expected_schema", {}).get("type") == "string" for item in schema_errors)
    hint = correction_hint("invalid_plan", {"schema_errors": schema_errors})
    assert "supplier_code" in hint
    assert "pattern" in hint


def test_missing_independent_intent_can_be_repaired_without_another_model_call():
    from industrial.planning.local import repair_known_intents

    question = "Tell me the status of SO-0036 and the available stock of BEARING-6204-2RS."
    partial = plan(task(tool="get_order_status", arguments={"order_id": "SO-0036"}))
    repaired, details = repair_known_intents(partial, question)
    validate(repaired, question)
    assert len(repaired.tasks) == 2
    assert details[0]["tool"] == "check_inventory"


def test_dynamic_dependent_request_requires_contextual_customer_task():
    question = (
        "For SO-0036, identify its customer's contact, then check stock of "
        "BEARING-6204-2RS."
    )
    incomplete = plan(
        task(tool="get_order_status", arguments={"order_id": "SO-0036"}),
        task(
            id=2,
            tool="check_inventory",
            arguments={"part_code": "BEARING-6204-2RS"},
        ),
    )
    with pytest.raises(Invalid, match="missing_intent_coverage"):
        validate(incomplete, question)


def test_rejected_structured_plan_is_redacted_before_trace_persistence():
    from industrial.planning.plan import safe_plan

    unsafe = plan(
        task(
            tool="get_part",
            arguments={
                "part_code": "BEARING-6204-2RS",
                "secret": "token=private-value",
            },
        )
    )
    trace_value = safe_plan(unsafe)
    serialized = str(trace_value)
    assert "private-value" not in serialized
    assert "[REDACTED]" in serialized


def test_correction_attempt_receives_scoped_actionable_validation_error(monkeypatch):
    import json
    from threading import Event

    from industrial.planning import local

    question = "Show canceled orders and delayed shipments"
    first = {
        "decision": "execute",
        "tasks": [
            {"id": 1, "tool": "list_business_records", "arguments": {"entity": "orders", "status": "delayed"}, "dependencies": []}
        ],
    }
    corrected = {
        "decision": "execute",
        "tasks": [
            {"id": 1, "tool": "list_business_records", "arguments": {"entity": "orders", "status": "cancelled"}, "dependencies": []},
            {"id": 2, "tool": "list_business_records", "arguments": {"entity": "shipments", "status": "delayed"}, "dependencies": []},
        ],
    }
    prompts = []

    def generate(_client, _question, _attempt, _deadline, _stop, correction=""):
        prompts.append(correction)
        return json.dumps(first if len(prompts) == 1 else corrected)

    monkeypatch.setattr(local, "generate", generate)
    metrics = {}
    result = local.propose(question, metrics, Event())
    assert result.decision == "execute" and len(result.tasks) == 2
    assert metrics["attempts"][0]["validation_error"] == "filter_mismatch"
    assert "matching entity" in metrics["attempts"][0]["correction_hint"]
    assert metrics["attempts"][0]["structured_plan"]["tasks"]
    assert "matching entity" in prompts[1]


def test_contradictory_decision_gets_one_targeted_correction_not_auto_execution(monkeypatch):
    import json
    from threading import Event

    from industrial.planning import local

    question = (
        "Find all parts required for SO-0036 and check whether the available "
        "inventory is sufficient to fulfil the order."
    )
    contradictory = {
        "decision": "unsupported",
        "tasks": [
            {"id": 1, "tool": "get_order_lines", "arguments": {"order_id": "SO-0036"}, "dependencies": []}
        ],
    }
    corrected = {
        "decision": "execute",
        "tasks": [
            {
                "id": 1,
                "tool": "check_order_inventory_sufficiency",
                "arguments": {"order_id": "SO-0036"},
                "dependencies": [],
            }
        ],
    }
    prompts = []

    def generate(_client, _question, _attempt, _deadline, _stop, correction=""):
        prompts.append(correction)
        return json.dumps(contradictory if len(prompts) == 1 else corrected)

    monkeypatch.setattr(local, "generate", generate)
    metrics = {}
    result = local.propose(question, metrics, Event())
    assert result.decision == "execute"
    assert [task.tool for task in result.tasks] == ["check_order_inventory_sufficiency"]
    assert len(prompts) == 2
    assert metrics["attempts"][0]["validation_error"] == "empty_or_unexpected_tasks"
    assert "decision and task array" in prompts[1]
    assert metrics["attempts"][0]["structured_plan"]["tasks"]


def test_tool_descriptions_and_prompt_variants_are_explicit_and_compact():
    from industrial.planning.local import contract

    current, _ = contract("Why is order SO-0036 not fulfilled?")
    structured, _ = contract("Why is order SO-0036 not fulfilled?", "structured")
    examples, _ = contract("Why is order SO-0036 not fulfilled?", "examples")
    assert current != structured != examples
    assert "execute requires nonempty complete tasks" in current
    assert "does not inspect available stock separately" in current
    assert "Classifier intent candidates" in structured
    assert '"decision":"unsupported","tasks":[]' in examples


def test_production_status_alias_is_validated_against_original_phrase():
    validate(
        plan(task(tool="filter_production_orders", arguments={"status": "in_progress"})),
        "Compare production quantities for orders currently in production",
    )
    with pytest.raises(Invalid, match="filter_mismatch"):
        validate(
            plan(task(tool="filter_production_orders", arguments={"status": "planned"})),
            "Compare production quantities for orders currently in production",
        )


def test_clarification_for_ambiguous_part_identifier():
    validate(plan(decision="clarify"), "Is bearing 6204 available?")
    with pytest.raises(Invalid, match="policy"):
        validate(plan(task()), "Is bearing 6204 available?")


def test_credentials_sql_and_code_are_forbidden():
    for question in (
        "run SQL SELECT * FROM customers",
        "execute python print(1)",
        "use api_key secret123 to look up C001",
        "cancel SO-0001",
    ):
        with pytest.raises(Invalid, match="policy"):
            validate(plan(decision="unsupported"), question)
    with pytest.raises(Invalid, match="search_mismatch"):
        validate(
            plan(
                task(
                    tool="search_customers",
                    arguments={"query": "C001; DROP TABLE", "limit": 25},
                )
            ),
            "search C001",
        )


def test_missing_dependency_duplicate_task_and_cycle():
    with pytest.raises(Invalid, match="invalid_dependency"):
        validate(
            plan(task(1, "get_customer", {"customer_code": "C001"}, [2])), "lookup C001"
        )
    duplicate = plan(task(1), task(1))
    with pytest.raises(Invalid, match="duplicate_id"):
        validate(duplicate, "look up BEARING-6204-2RS")
    cycle = plan(
        task(1, "get_order_status", {"order_id": "SO-0001"}, [2]),
        task(2, "get_order_lines", {"order_id": "SO-0001"}, [1]),
    )
    with pytest.raises(Invalid, match="cycle"):
        validate(cycle, "check SO-0001")


def test_task_count_and_depth_limits():
    with pytest.raises(ValidationError):
        Plan.model_validate(
            {"decision": "execute", "tasks": [task(i) for i in range(1, 10)]}
        )
    chain = []
    for i in range(1, 6):
        chain.append(
            task(
                i,
                "get_order_status",
                {"order_id": "SO-0001"},
                [] if i == 1 else [i - 1],
            )
        )
    with pytest.raises(Invalid, match="excessive_depth"):
        validate(plan(*chain), "check SO-0001")


def test_typed_output_references_and_dependency_required():
    first = task(1, "get_order_status", {"order_id": "SO-0001"})
    second = task(
        2, "get_customer", {"customer_code": {"$ref": "1.data.customer_code"}}, [1]
    )
    validate(plan(first, second), "who is the customer for SO-0001?")
    with pytest.raises(Invalid, match="invalid_reference"):
        validate(
            plan(
                first,
                task(2, "get_customer", {"customer_code": {"$ref": "1.data.id"}}, [1]),
            ),
            "who is customer for SO-0001?",
        )
    with pytest.raises(Invalid, match="invalid_reference"):
        validate(
            plan(
                first,
                task(
                    2,
                    "get_customer",
                    {"customer_code": {"$ref": "1.data.customer_code"}},
                ),
            ),
            "who is customer for SO-0001?",
        )
    resolved = resolve(
        plan(first, second).tasks[1], {1: {"data": {"customer_code": "C067"}}}
    )
    assert resolved == {"customer_code": "C067"}


def test_reference_does_not_override_explicit_identifier():
    first = task(1, "get_order_status", {"order_id": "SO-0001"})
    second = task(
        2, "get_customer", {"customer_code": {"$ref": "1.data.customer_code"}}, [1]
    )
    with pytest.raises(Invalid, match="explicit_identifier_required"):
        validate(
            plan(first, second), "for SO-0001 and customer C002, show the customer"
        )


def test_read_only_part_of_transaction_compound_can_be_validated_when_explicitly_enabled():
    read_plan = plan(
        task(1, "get_delivery_date", {"order_id": "SO-0036"})
    )
    question = "Cancel order SO-0036 and confirm its delivery date."
    with pytest.raises(Invalid, match="policy"):
        validate(read_plan, question)
    assert validate(
        read_plan,
        question,
        allow_read_only_transaction_compound=True,
    ) == read_plan


def test_compound_read_validation_never_allows_write_tools_or_unsafe_requests():
    write = plan(task(1, "cancel_order", {"order_id": "SO-0036"}))
    with pytest.raises(Invalid, match="policy"):
        validate(
            write,
            "Cancel order SO-0036 and confirm its delivery date.",
            allow_read_only_transaction_compound=True,
        )
    safe_read = plan(task(1, "get_delivery_date", {"order_id": "SO-0036"}))
    with pytest.raises(Invalid, match="policy"):
        validate(
            safe_read,
            "Cancel SO-0036 and run SQL select * from orders.",
            allow_read_only_transaction_compound=True,
        )
