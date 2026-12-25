"""Scheduler tests use fake tool results, journal and synchronization events."""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event

import pytest
from pydantic import BaseModel
from sqlalchemy import create_engine

from industrial import models, seed
from industrial.planning import execution
from industrial.planning.plan import Invalid, Plan, Task, validate
from industrial.schemas import Error, Role

ROLE = Role(actor="test", permissions={"read"})


class Result(BaseModel):
    execution_id: str
    data: object = None
    error: object = None


class Journal:
    def __init__(self):
        self.states = {}

    def prepare(self, plan):
        self.states.update({task.id: "pending" for task in plan.tasks})

    def task(self, task_id, status, **kwargs):
        self.states[task_id] = status


def mk(tasks):
    return Plan.model_validate({"decision": "execute", "tasks": tasks})


def t(i, tool, args, deps=(), **extra):
    return {"id": i, "tool": tool, "arguments": args, "dependencies": list(deps), **extra}


def test_dependencies_resolve_upstream(monkeypatch):
    calls = []

    def invoke(name, args, role, bind=None):
        calls.append((name, args))
        return Result(
            execution_id=name,
            data={"id": "SO-0001", "customer_code": "C067"}
            if name == "get_order_status"
            else {
                "code": args["customer_code"],
                "name": "Works",
                "email": "a@b.co",
                "active": True,
            },
        )

    monkeypatch.setattr(execution.registry, "invoke", invoke)
    p = mk(
        [
            t(1, "get_order_status", {"order_id": "SO-0001"}),
            t(
                2,
                "get_customer",
                {"customer_code": {"$ref": "1.data.customer_code"}},
                [1],
            ),
        ]
    )
    results, failed = execution.schedule(
        p, "Who is customer for SO-0001?", ROLE, Journal(), Event(), seconds=2
    )
    assert not failed and results[2]["arguments"] == {"customer_code": "C067"}
    assert [x[0] for x in calls] == ["get_order_status", "get_customer"]


def test_independent_tasks_overlap_by_barrier(monkeypatch):
    barrier = Barrier(2, timeout=2)

    def invoke(name, args, role, bind=None):
        barrier.wait()
        return Result(execution_id=name, data=[])

    monkeypatch.setattr(execution.registry, "invoke", invoke)
    p = mk(
        [
            t(1, "get_part", {"part_code": "BEARING-6204"}),
            t(2, "get_part", {"part_code": "BEARING-6204-ZZ"}),
        ]
    )
    results, failed = execution.schedule(
        p, "Find BEARING-6204 and BEARING-6204-ZZ", ROLE, Journal(), Event(), seconds=3
    )
    assert set(results) == {1, 2} and not failed


def test_deterministic_multi_intent_dag_uses_shared_scheduler(monkeypatch):
    from industrial.routing import classify

    barrier = Barrier(2, timeout=2)
    calls = []

    def invoke(name, args, role, bind=None):
        calls.append((name, args))
        barrier.wait()
        data = (
            {"id": args["order_id"], "customer_code": "C001", "status": "open"}
            if name == "get_order_status"
            else {"part_code": args["part_code"], "on_hand": 10, "reserved": 2, "available": 8}
        )
        return Result(execution_id=name, data=data)

    monkeypatch.setattr(execution.registry, "invoke", invoke)
    question = "Tell me the status of SO-0036 and the available stock of BEARING-6204-2RS."
    route = classify(question)
    plan = mk(
        [
            t(i, intent.tool, intent.arguments, intent.dependencies)
            for i, intent in enumerate(route.intents, start=1)
        ]
    )
    results, failures = execution.schedule(
        plan, question, ROLE, Journal(), Event(), seconds=3
    )
    assert not failures and set(results) == {1, 2}
    assert {name for name, _ in calls} == {"get_order_status", "check_inventory"}


def foreach_order_plan(*, max_items=8, include_dependent=False):
    tasks = [
        t(1, "get_order_lines", {"order_id": "SO-0001"}),
        {
            "id": 2,
            "tool": "check_part_availability",
            "arguments": {
                "part_code": {"$item": "part_code"},
                "quantity": {"$item": "quantity"},
            },
            "dependencies": [1],
            "foreach": {"collection": {"$ref": "1.data"}, "max_items": max_items},
        },
    ]
    if include_dependent:
        tasks.append({
            "id": 3,
            "tool": "get_part",
            "arguments": {"part_code": {"$item": "part_code"}},
            "dependencies": [2],
            "foreach": {"collection": {"$ref": "2.data"}, "max_items": max_items},
        })
    return mk(tasks)


def test_collection_foreach_single_and_multi_item_results_preserve_exact_skus(monkeypatch):
    rows = [
        {"part_code": "BEARING-6204-2RS", "quantity": "2.000"},
        {"part_code": "BEARING-6204-2RS", "quantity": "3.000"},
        {"part_code": "BEARING-6204-ZZ", "quantity": "1.000"},
    ]
    calls = []
    def invoke(name, args, role, bind=None):
        calls.append((name, args))
        if name == "get_order_lines":
            return Result(execution_id="lines", data=rows)
        return Result(
            execution_id=f"availability-{len(calls)}",
            data={
                "part_code": args["part_code"],
                "on_hand": "10.000",
                "reserved": "2.000",
                "available": "8.000",
                "enough": True,
            },
        )

    monkeypatch.setattr(execution.registry, "invoke", invoke)
    plan = foreach_order_plan(max_items=3)
    validate(plan, "List active line items for SO-0001 and check each line quantity against stock.")
    results, failures = execution.schedule(
        plan,
        "List active line items for SO-0001 and check each line quantity against stock.",
        ROLE,
        Journal(),
        Event(),
        seconds=3,
    )
    assert not failures
    assert len([call for call in calls if call[0] == "check_part_availability"]) == 3
    assert [item["part_code"] for item in results[2]["data"]] == [
        "BEARING-6204-2RS",
        "BEARING-6204-2RS",
        "BEARING-6204-ZZ",
    ]
    assert [args["quantity"] for name, args in calls if name == "check_part_availability"] == [
        "2.000", "3.000", "1.000"
    ]


def test_collection_foreach_empty_list_is_successful_and_dispatches_no_children(monkeypatch):
    calls = []
    def invoke(name, args, role, bind=None):
        calls.append(name)
        return Result(execution_id="lines", data=[])

    monkeypatch.setattr(execution.registry, "invoke", invoke)
    results, failures = execution.schedule(
        foreach_order_plan(),
        "List active line items for SO-0001 and check each line quantity against stock.",
        ROLE,
        Journal(),
        Event(),
        seconds=2,
    )
    assert not failures and results[2]["data"] == []
    assert calls == ["get_order_lines"]


def test_collection_foreach_single_item_returns_one_typed_result(monkeypatch):
    def invoke(name, args, role, bind=None):
        if name == "get_order_lines":
            return Result(execution_id="lines", data=[
                {"part_code": "BEARING-6204-2RS", "quantity": "1.000"}
            ])
        return Result(execution_id="stock", data={"part_code": args["part_code"], "enough": True})

    monkeypatch.setattr(execution.registry, "invoke", invoke)
    results, failures = execution.schedule(
        foreach_order_plan(max_items=1),
        "List active line items for SO-0001 and check each line quantity against stock.",
        ROLE,
        Journal(),
        Event(),
        seconds=2,
    )
    assert not failures and len(results[2]["data"]) == 1
    assert results[2]["data"][0]["part_code"] == "BEARING-6204-2RS"


def test_customer_order_collection_fans_out_to_individual_inventory_assessments(monkeypatch):
    question = (
        "Find the pending orders for customer C020, check inventory sufficiency "
        "for each order, and identify which orders can be fulfilled."
    )
    calls = []

    def invoke(name, args, role, bind=None):
        calls.append((name, args))
        if name == "get_customer_orders":
            return Result(execution_id="orders", data=[
                {"id": "SO-1001", "status": "open"},
                {"id": "SO-1002", "status": "reserved"},
            ])
        return Result(execution_id=args["order_id"], data={
            "order_id": args["order_id"],
            "assessment_scope": "single_order_current_snapshot",
            "sufficient": True,
            "lines": [],
        })

    monkeypatch.setattr(execution.registry, "invoke", invoke)
    plan = Plan.model_validate({
        "decision": "execute",
        "tasks": [
            {"id": 1, "tool": "get_customer_orders",
             "arguments": {"customer_code": "C020", "status": "pending"},
             "dependencies": []},
            {"id": 2, "tool": "check_order_inventory_sufficiency",
             "arguments": {"order_id": {"$item": "id"}},
             "dependencies": [1],
             "foreach": {"collection": {"$ref": "1.data"}, "max_items": 32}},
        ],
    })
    validate(plan, question)
    results, failures = execution.schedule(
        plan, question, ROLE, Journal(), Event(), seconds=3
    )
    assert not failures
    assert calls[0] == ("get_customer_orders", {"customer_code": "C020", "status": "pending"})
    assert sorted(args["order_id"] for name, args in calls if name == "check_order_inventory_sufficiency") == [
        "SO-1001", "SO-1002"
    ]
    assert [item["order_id"] for item in results[2]["data"]] == ["SO-1001", "SO-1002"]
    assert all(item["assessment_scope"] == "single_order_current_snapshot" for item in results[2]["data"])


def test_collection_map_parallelism_is_bounded_and_overlaps(monkeypatch):
    barrier = Barrier(4, timeout=2)
    def invoke(name, args, role, bind=None):
        if name == "get_order_lines":
            return Result(execution_id="lines", data=[
                {"part_code": f"PART-{index}", "quantity": "1.000"}
                for index in range(4)
            ])
        barrier.wait()
        return Result(execution_id=args["part_code"], data={"part_code": args["part_code"], "enough": True})

    monkeypatch.setattr(execution.registry, "invoke", invoke)
    results, failures = execution.schedule(
        foreach_order_plan(max_items=4),
        "List active line items for SO-0001 and check each line quantity against stock.",
        ROLE,
        Journal(),
        Event(),
        seconds=3,
    )
    assert not failures and len(results[2]["data"]) == 4


def test_collection_fanout_limit_is_checked_before_any_child_dispatch(monkeypatch):
    calls = []
    def invoke(name, args, role, bind=None):
        calls.append(name)
        return Result(
            execution_id="lines",
            data=[
                {"part_code": f"PART-{number}", "quantity": "1.000"}
                for number in range(3)
            ],
        )

    monkeypatch.setattr(execution.registry, "invoke", invoke)
    results, failures = execution.schedule(
        foreach_order_plan(max_items=2),
        "List active line items for SO-0001 and check each line quantity against stock.",
        ROLE,
        Journal(),
        Event(),
        seconds=2,
    )
    assert failures == {2: "excessive_fanout"}
    assert calls == ["get_order_lines"]
    assert 2 not in results


def test_collection_fanout_type_error_prevents_every_child_tool_call(monkeypatch):
    calls = []
    def invoke(name, args, role, bind=None):
        calls.append(name)
        return Result(
            execution_id="lines",
            data=[{"part_code": "BEARING-6204-2RS", "quantity": "not-a-quantity"}],
        )

    monkeypatch.setattr(execution.registry, "invoke", invoke)
    results, failures = execution.schedule(
        foreach_order_plan(),
        "List active line items for SO-0001 and check each line quantity against stock.",
        ROLE,
        Journal(),
        Event(),
        seconds=2,
    )
    assert failures == {2: "invalid_resolved_arguments"}
    assert calls == ["get_order_lines"]
    assert 2 not in results


def test_collection_partial_failure_blocks_dependents_but_keeps_successes_and_runs_independent(monkeypatch):
    calls = []
    def invoke(name, args, role, bind=None):
        calls.append((name, args))
        if name == "get_order_lines":
            return Result(execution_id="lines", data=[
                {"part_code": "BEARING-6204-2RS", "quantity": "1.000"},
                {"part_code": "BEARING-6204-ZZ", "quantity": "2.000"},
            ])
        if name == "check_part_availability" and args["part_code"].endswith("ZZ"):
            return Result(
                execution_id="bad",
                error=Error(code="fixture_failure", message="controlled failure"),
            )
        return Result(execution_id=name, data={"part_code": args.get("part_code", "BEARING-6204-2RS"), "name": "Part"})

    monkeypatch.setattr(execution.registry, "invoke", invoke)
    plan = foreach_order_plan(include_dependent=True)
    plan.tasks.append(Task.model_validate(t(4, "get_order_status", {"order_id": "SO-0001"})))
    question = "List active line items for SO-0001 and check each line quantity against stock."
    validate(plan, question)
    results, failures = execution.schedule(
        plan, question, ROLE, Journal(), Event(), seconds=3
    )
    assert failures == {2: "partial_failure", 3: "dependency_failed"}
    assert results[2]["partial"] is True
    assert len(results[2]["data"]) == 1
    assert 4 in results and results[4]["tool"] == "get_order_status"
    assert not any(name == "get_part" for name, _ in calls)


def test_empty_result_is_valid(monkeypatch):
    monkeypatch.setattr(
        execution.registry, "invoke", lambda *a, **k: Result(execution_id="x", data=[])
    )
    p = mk([t(1, "search_parts", {"query": "pump"})])
    results, failed = execution.schedule(p, "search parts for pump", ROLE, Journal(), Event())
    assert not failed and results[1]["data"] == []
    assert "Candidates for review" in execution.answer(results)


def test_failure_blocks_dependents_but_independent_finishes(monkeypatch):
    done = []

    def invoke(name, args, role, bind=None):
        done.append(name)
        return (
            Result(
                execution_id=name,
                error=Error(code="fixture_failure", message="mocked tool failure"),
            )
            if name == "get_order_status"
            else Result(
                execution_id=name,
                data={"code": "C001", "name": "N", "email": "a@b.co", "active": True},
            )
        )

    monkeypatch.setattr(execution.registry, "invoke", invoke)
    p = mk(
        [
            t(1, "get_order_status", {"order_id": "SO-0001"}),
            t(
                2,
                "get_customer",
                {"customer_code": {"$ref": "1.data.customer_code"}},
                [1],
            ),
            t(3, "get_part", {"part_code": "BEARING-6204"}),
        ]
    )
    results, failed = execution.schedule(
        p, "SO-0001 and BEARING-6204", ROLE, Journal(), Event()
    )
    assert 2 not in results and failed[2] == "dependency_failed"
    assert 3 in results and "get_part" in done


def test_cancelled_plan_has_no_evidence(monkeypatch):
    stop = Event()
    stop.set()
    monkeypatch.setattr(
        execution,
        "plan_before",
        lambda *a: mk([t(1, "get_part", {"part_code": "BEARING-6204"})]),
    )
    monkeypatch.setattr(
        execution,
        "Journal",
        lambda *a: type(
            "J",
            (),
            {
                "id": "r",
                "begin": lambda *a, **k: None,
                "update": lambda *a, **k: None,
                "read": lambda *a, **k: {"trace": {}},
            },
        )(),
    )
    out = execution.run("look up BEARING-6204", ROLE, stop=stop)
    assert out["status"] == "cancelled" and not out["evidence"]


def test_timeout_does_not_mark_running_task_terminated(monkeypatch):
    started = Event()
    release = Event()
    journal = Journal()

    def invoke(*a, **k):
        started.set()
        release.wait(2)
        return Result(execution_id="late", data={"code": "C001"})

    monkeypatch.setattr(execution.registry, "invoke", invoke)
    p = mk([t(1, "get_customer", {"customer_code": "C001"})])
    with ThreadPoolExecutor(1) as pool:
        future = pool.submit(
            execution.schedule, p, "lookup C001", ROLE, journal, Event(), None, 0.1
        )
        assert started.wait(1)
        results, failed = future.result(1)
        assert (
            not results and failed[1] == "timed_out" and journal.states[1] == "running"
        )
        release.set()


# ---------------------------------------------------------------------------
# Generic typed collection fanout edge-case tests
# ---------------------------------------------------------------------------

@pytest.fixture(scope="module")
def db(tmp_path_factory):
    engine = create_engine("sqlite:///" + str(tmp_path_factory.mktemp("map") / "test.sqlite"))
    with engine.begin() as conn:
        models.Base.metadata.create_all(conn)
        seed.seed(conn)
    yield engine
    engine.dispose()


def _fanout_plan(customer_code, max_items=32):
    """Build a standard customer→orders→sufficiency plan."""
    return mk([
        t(1, "get_customer_orders", {"customer_code": customer_code, "status": "pending"}),
        t(2, "check_order_inventory_sufficiency", {"order_id": {"$item": "id"}},
          deps=[1], foreach={"collection": {"$ref": "1.data"}, "max_items": max_items}),
    ])


def test_fanout_empty_collection_returns_empty_list(db):
    """Empty upstream collection → task 2 returns [] with no child calls."""
    journal = Journal()
    p = _fanout_plan("C001")
    q = "Find the pending orders for customer C001, check inventory sufficiency for each order, and identify which orders can be fulfilled."
    validate(p, q)
    results, failed = execution.schedule(p, q, ROLE, journal, Event(), db)
    assert not failed
    assert 1 in results and 2 in results
    # Task 2 must return an empty list (no child calls dispatched)
    assert results[2]["data"] == []
    assert not results[2].get("partial")


def test_fanout_validates_item_field_against_source_schema():
    """$item with a field not exported by the source tool is rejected."""
    bad = mk([
        t(1, "get_customer_orders", {"customer_code": "C020", "status": "pending"}),
        t(2, "check_order_inventory_sufficiency", {"order_id": {"$item": "nonexistent_field"}},
          deps=[1], foreach={"collection": {"$ref": "1.data"}, "max_items": 32}),
    ])
    q = "Find the pending orders for customer C020, check inventory sufficiency for each order, and identify which orders can be fulfilled."
    with pytest.raises(Invalid, match="invalid_collection_reference"):
        validate(bad, q)


def test_fanout_missing_source_dependency_rejected():
    """foreach references a task ID that does not exist — validation rejects it."""
    bad = mk([
        t(2, "check_order_inventory_sufficiency", {"order_id": {"$item": "id"}},
          deps=[1], foreach={"collection": {"$ref": "1.data"}, "max_items": 32}),
    ])
    q = "Find the pending orders for customer C020, check inventory sufficiency for each order, and identify which orders can be fulfilled."
    with pytest.raises(Invalid, match="invalid_dependency"):
        validate(bad, q)


def test_fanout_read_only_role_enforced(db):
    q = "Assess inventory sufficiency for each pending order of customer C020"
    with pytest.raises(Invalid, match="forbidden_role"):
        execution.schedule(_fanout_plan("C020"), q, Role(actor="none", permissions=set()), Journal(), Event(), db)


def test_fanout_blocked_when_source_task_fails(db, monkeypatch):
    """When task 1 fails, task 2 is blocked (dependency_failed)."""
    import industrial.planning.execution as ex

    original_invoke = ex.registry.invoke

    def failing_invoke(name, payload, role, **kwargs):
        if name == "get_customer_orders":
            raise ValueError("simulated tool failure")
        return original_invoke(name, payload, role, **kwargs)

    monkeypatch.setattr(ex.registry, "invoke", failing_invoke)
    journal = Journal()
    p = _fanout_plan("C020")
    q = "Find the pending orders for customer C020, check inventory sufficiency for each order, and identify which orders can be fulfilled."
    validate(p, q)
    results, failed = execution.schedule(p, q, ROLE, journal, Event(), db)
    assert 2 not in results
    assert 1 in failed  # task 1 failed
    assert 2 in failed  # task 2 blocked
    assert failed[2] in {"dependency_failed", "task_failed"}


@pytest.mark.parametrize("suffix", ["page 2", "first 3", "offset 4"])
def test_unpaged_map_never_discards_pagination(suffix):
    from industrial.routing import deterministic_intents
    q = "Assess inventory sufficiency for each pending order of customer C020 " + suffix
    assert not deterministic_intents(q)
    with pytest.raises(Invalid):
        validate(_fanout_plan("C020"), q)


def test_catalog_derived_shortlist_covers_fanout_tools():
    """candidate_tools uses catalog edges, not hardcoded words, for sufficiency queries."""
    from industrial.domain_catalog import executable_edges
    from industrial.planning.local import candidate_tools

    q = "Find the pending orders for customer C020, check inventory sufficiency for each order, and identify which orders can be fulfilled."
    names = candidate_tools(q)
    # Verify by checking that every tool in the shortlist is reachable via catalog edges
    # from the entities involved (customers → orders → inventory)
    catalog_tools = (
        {e.target_tool for e in executable_edges("customers", "sales_orders")}
        | {e.target_tool for e in executable_edges("sales_orders", "inventory")}
        | {"get_customer_order_fulfilment"}  # fulfilment summary alternative
    )
    assert names <= (catalog_tools | {"list_business_records"}), (
        f"Shortlist contains tools not in catalog graph: {names - catalog_tools}"
    )


def test_same_type_wrong_namespace_rejected_before_dispatch(monkeypatch):
    plan = _fanout_plan("C020")
    plan.tasks[1].arguments["order_id"] = plan.tasks[1].arguments["order_id"].model_copy(update={"field": "customer_code"})
    monkeypatch.setattr(execution.registry, "invoke", lambda *a, **kw: pytest.fail("dispatched"))
    with pytest.raises(Invalid, match="invalid_collection_reference"):
        execution.schedule(plan, "Assess stock sufficiency for each pending order of C020", ROLE, Journal(), Event())
