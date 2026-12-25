"""Read-route fallback tests use fake execution and never open PostgreSQL."""

from threading import Event

import pytest

from industrial.planning import local, routes
from industrial.planning.plan import Invalid
from industrial.routing import Route, extract
from industrial.schemas import Role

ROLE = Role(actor="route-test", permissions={"read"})


def test_incomplete_deterministic_plan_falls_back_once_with_complete_context(monkeypatch):
    question = (
        "Find the pending orders for customer C020, check inventory sufficiency "
        "for each order, and identify which orders can be fulfilled."
    )
    # Model the former incomplete classifier output: only the exact customer lookup.
    monkeypatch.setattr(
        routes,
        "classify",
        lambda _: Route(
            path="direct",
            tool="get_customer",
            arguments={"customer_code": "C020"},
            reason="incomplete_customer_only_classification",
            entities=extract(question),
            operation="lookup",
            entity="customers",
        ),
    )
    observed = {}

    def fake_run(original, role, **kwargs):
        observed.update(question=original, kwargs=kwargs)
        return {"path": kwargs["route_path"], "status": "failed", "error_code": "mock"}

    monkeypatch.setattr(routes, "run", fake_run)
    api = routes.router(lambda: ROLE)
    endpoint = next(route.endpoint for route in api.routes if route.path == "/agent/ask")
    response = endpoint(routes.Request(question=question), ROLE)

    assert response["path"] == "llmcompiler"
    assert observed["question"] == question
    kwargs = observed["kwargs"]
    assert kwargs["prebuilt_plan"] is None
    assert kwargs["max_planner_attempts"] == 1
    assert kwargs["planning_feedback"].startswith("missing_intent_coverage:")
    assert kwargs["planning_context"]["entities"]["customers"] == ["C020"]
    assert kwargs["planning_context"]["detected_constraints"]["statuses"] == {
        "orders": ["pending"]
    }
    assert kwargs["planning_context"]["detected_intents"][0]["tool"] == "get_customer_orders"
    assert {
        "get_customer_orders",
        "check_order_inventory_sufficiency",
    } <= set(kwargs["planning_context"]["authorized_candidates"])


def test_preflight_fallback_uses_only_one_model_attempt(monkeypatch):
    class Client:
        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

    calls = []

    def generate(client, question, attempt, deadline, stop, correction="", **kwargs):
        calls.append((question, correction, kwargs.get("routing_context")))
        return '{"decision":"execute","tasks":[]}'

    monkeypatch.setattr(local.httpx, "Client", lambda **kwargs: Client())
    monkeypatch.setattr(local, "generate", generate)
    metrics = {
        "max_attempts": 1,
        "routing_feedback": "omitted_status_filter: preserve pending status",
        "routing_context": {"entities": {"customers": ["C020"]}},
    }
    with pytest.raises(Invalid, match="empty_or_unexpected_tasks"):
        local.propose("Find pending orders for customer C020", metrics, Event())
    assert len(calls) == 1
    assert calls[0][0] == "Find pending orders for customer C020"
    assert calls[0][1] == metrics["routing_feedback"]
    assert calls[0][2] == metrics["routing_context"]

