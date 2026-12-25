from sqlalchemy import create_engine

from industrial.planning.audit import Journal, metadata
from industrial.planning.graph import execution_graph
from industrial.planning.plan import Plan
from industrial.ui_state import begin_request, clear_chat, finish_request


def test_new_request_clears_old_result_and_stale_response_is_ignored():
    state = {"current_response": {"answer": "old result"}}
    begin_request(state, "new-id", "new question")
    assert state["current_response"] is None and state["processing"]
    assert not finish_request(state, "old-id", response={"answer": "stale"})
    assert state["current_response"] is None
    assert finish_request(state, "new-id", response={"answer": "new"})
    assert state["current_response"] == {"answer": "new"}


def test_failed_response_never_reuses_success_and_clear_keeps_history():
    state = {}
    begin_request(state, "first", "first query")
    finish_request(state, "first", response={"answer": "good"})
    begin_request(state, "second", "second query")
    finish_request(state, "second", error="backend failure")
    assert state["current_response"] is None
    assert state["current_error"] == "backend failure"
    clear_chat(state)
    assert state["current_response"] is None
    assert len(state["local_execution_history"]) == 2


def test_trace_persistence_is_correlated_and_actor_scoped():
    engine = create_engine("sqlite://")
    metadata.create_all(engine)
    journal = Journal("request-1", "actor-a", engine)
    journal.begin(
        input="Tell me all customers; password=hidden-value",
        path="direct",
        trace={"stages": [{"id": "classifier", "status": "succeeded"}]},
    )
    journal.prepare(
        Plan.model_validate(
            {
                "decision": "execute",
                "tasks": [
                    {
                        "id": 1,
                        "tool": "get_customer",
                        "arguments": {"customer_code": "C001"},
                        "dependencies": [],
                    }
                ],
            }
        )
    )
    journal.task(
        1,
        "succeeded",
        arguments={"customer_code": "C001"},
        result={"data": {"code": "C001"}},
        elapsed_ms=1.0,
    )
    journal.update("succeeded", final_answer="count=100", metrics={"total_ms": 2.5})
    record = journal.read()
    assert record["id"] == "request-1"
    assert record["input"] == "Tell me all customers; password=[REDACTED]"
    assert record["final_answer"] == "count=100"
    assert record["tasks"][0]["arguments"] == {"customer_code": "C001"}
    assert record["tasks"][0]["result"] == {"data": {"code": "C001"}}
    assert Journal.history("actor-a", bind=engine)[0]["id"] == "request-1"
    assert Journal("request-1", "actor-b", engine).read() is None


def test_graph_contains_only_recorded_tasks_and_dependency_edges():
    graph = execution_graph(
        {
            "trace": {
                "stages": [
                    {"id": "route", "label": "Direct route", "status": "succeeded"},
                    {"id": "llm_planner", "label": "LLM not invoked", "status": "skipped"},
                ]
            },
            "tasks": [
                {"task_id": 1, "tool": "get_order_status", "status": "succeeded", "dependencies": [], "elapsed_ms": 3.0, "result": {"data": {}}},
                {"task_id": 2, "tool": "get_customer", "status": "blocked", "dependencies": [1], "result": None},
            ],
        }
    )
    assert 'label="Task 1: get_order_status' in graph.source
    assert 'label="Task 2: get_customer' in graph.source
    assert 'label="depends on"' in graph.source
    assert "task_1 -> result_1" in graph.source
    assert "result_2" not in graph.source


def test_graph_shows_actual_hamilton_dag_and_no_phantom_direct_llm_call():
    graph = execution_graph(
        {
            "trace": {
                "stages": [
                    {"id": "route", "label": "Direct route", "status": "succeeded"},
                    {"id": "llm_planner", "label": "LLM planner not invoked", "status": "skipped"},
                ],
                "workflow_dag": {
                    "nodes": [
                        {"id": "parsed", "label": "Parse PO", "status": "succeeded"},
                        {"id": "approval", "label": "Approval", "status": "pending"},
                    ],
                    "edges": [["parsed", "approval"]],
                },
            },
            "tasks": [],
        }
    )
    assert "LLM planner not invoked" in graph.source
    assert "Hamilton: Parse PO" in graph.source
    assert "hamilton_parsed -> hamilton_approval" in graph.source
    assert "planner_output" not in graph.source


def test_graph_shows_slm_only_when_invoked_and_uses_measured_timing():
    graph = execution_graph(
        {
            "trace": {
                "stages": [
                    {"id": "route", "label": "Route", "status": "succeeded"},
                    {"id": "planner", "label": "Planner", "status": "succeeded"},
                ],
                "slm_invocation": [
                    {
                        "slm_invoked": True,
                        "generated_tokens": 10,
                        "prompt_ms": 100.0,
                        "predicted_ms": 400.0,
                    }
                ],
            },
            "tasks": [],
        }
    )
    assert "Qwen SLM invocation" in graph.source
    assert "prompt 100 ms, generation 400 ms" in graph.source


def test_graph_separates_successful_clarification_processing_from_business_outcome():
    graph = execution_graph(
        {
            "status": "clarify",
            "planner_output": {"decision": "clarify", "tasks": []},
            "trace": {
                "stages": [
                    {"id": "request", "label": "Request", "status": "succeeded"},
                    {"id": "planner", "label": "Planner", "status": "succeeded"},
                ]
            },
            "tasks": [],
        }
    )
    assert "Technical processing\n[succeeded]" in graph.source
    assert "Business outcome: clarification required\n[clarify]" in graph.source


def test_graph_never_labels_empty_execute_plan_as_business_success():
    graph = execution_graph(
        {
            "status": "succeeded",
            "planner_output": {"decision": "execute", "tasks": []},
            "trace": {"stages": [{"id": "planner", "status": "succeeded"}]},
            "tasks": [],
        }
    )
    assert "Business outcome: no execution\n[empty task plan]\n[failed]" in graph.source
    assert "Business outcome: verified data returned" not in graph.source


def test_graph_labels_empty_tool_result_as_no_matching_business_records():
    graph = execution_graph(
        {
            "status": "succeeded",
            "trace": {
                "stages": [{"id": "tool_fetching", "status": "succeeded"}],
                "tool_calls": [{"tool": "filter_production_orders", "data": {"data": {"total": 0, "records": []}}}],
            },
            "tasks": [],
        }
    )
    assert "Business outcome: no matching records" in graph.source
    assert "[no_business_result]" in graph.source


def test_unsupported_request_is_not_a_successful_business_execution():
    graph = execution_graph(
        {
            "status": "unsupported",
            "trace": {"stages": [{"id": "route", "status": "succeeded"}]},
            "tasks": [],
        }
    )
    assert "Technical processing\n[succeeded]" in graph.source
    assert "Business outcome: unsupported request\n[unsupported]" in graph.source
