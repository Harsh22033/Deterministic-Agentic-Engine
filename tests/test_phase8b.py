"""Phase 8B regression cases, separate from the frozen evaluation definitions."""

import pytest
import test_phase7_business as business_fixtures
from sqlalchemy import select

from industrial import models as m
from industrial.planning.plan import Invalid, Plan, validate
from industrial.routing import classify

ask = business_fixtures.ask
ask_endpoint = business_fixtures.ask_endpoint
db = business_fixtures.db


@pytest.mark.parametrize(
    "question,value",
    [
        ("inventory under 20 .. under stock", "20"),
        ("low stock below 7.125", "7.125"),
        ("Find understock items below 12", "12"),
        ("List low stock at or below 40", "40"),
        ("inventory at most 0 understock", "0"),
        ("overstock with stock above 31", "31"),
    ],
)
def test_cutoff(ask, question, value):
    route = classify(question)
    assert route.filters["quantity_value"] == value
    result = ask(question)
    assert result["path"] == "clarify"
    assert (
        value in result["answer"]
        and "available" in result["answer"]
        and "on-hand" in result["answer"]
    )
    assert "what cutoff" not in result["answer"]


@pytest.mark.parametrize(
    "basis,field", [("available", "available"), ("on-hand", "on_hand")]
)
def test_explicit_basis(ask, basis, field):
    result = ask(f"{basis} inventory under 20 .. under stock")
    assert result["status"] == "succeeded"
    item = next(iter(result["evidence"].values()))
    assert item["arguments"]["quantity_field"] == field
    assert item["arguments"]["quantity_operator"] == "lt"
    assert item["arguments"]["quantity_value"] == "20"


@pytest.mark.parametrize(
    "question,ids",
    [
        ("Customer details of sales order SO-0017", ["SO-0017"]),
        ("Who is the client for SO-0001?", ["SO-0001"]),
        (
            "Find customer names and emails for orders SO-0017 and SO-0036",
            ["SO-0017", "SO-0036"],
        ),
    ],
)
def test_scalar_customer_lookup(ask, db, question, ids):
    result = ask(question)
    assert result["status"] == "succeeded" and result["path"] == "direct"
    assert not result["metrics"].get("attempts")
    by_id = {int(k): item for k, item in result["evidence"].items()}
    with db.connect() as conn:
        for i, order in enumerate(ids, 1):
            customer = (
                conn.execute(
                    select(m.Customer)
                    .join(m.SalesOrder, m.Customer.code == m.SalesOrder.customer_code)
                    .where(m.SalesOrder.id == order)
                )
                .mappings()
                .one()
            )
            assert by_id[i]["data"]["id"] == order
            lookup = by_id[len(ids) + i]
            assert lookup["arguments"] == {"customer_code": customer.code}
            assert lookup["data"]["email"] == customer.email
            assert result["plan"]["tasks"][len(ids) + i - 1]["dependencies"] == [i]


def test_scalar_cannot_be_used_as_collection():
    plan = Plan.model_validate(
        {
            "decision": "execute",
            "tasks": [
                {
                    "id": 1,
                    "tool": "get_order_status",
                    "arguments": {"order_id": "SO-0017"},
                    "dependencies": [],
                },
                {
                    "id": 2,
                    "tool": "get_customer",
                    "arguments": {"customer_code": {"$item": "customer_code"}},
                    "dependencies": [1],
                    "foreach": {"collection": {"$ref": "1.data"}, "max_items": 1},
                },
            ],
        }
    )
    with pytest.raises(Invalid, match="invalid_collection_reference"):
        validate(plan, "Customer details of sales order SO-0017")


@pytest.mark.parametrize("theme", ["dark", "light"])
def test_populated_workspace_and_history(theme, ask, db, monkeypatch):
    """Render actual offline endpoint data and its persisted trace under both themes."""
    from pathlib import Path

    import httpx
    from fastapi.encoders import jsonable_encoder
    from streamlit.testing.v1 import AppTest

    from industrial.planning.audit import Journal
    from industrial.planning.graph import execution_graph

    question = "Show the customer details for SO-0017 and SO-0036"
    reply = ask(question)
    uid = reply["run_id"]
    trace = Journal(uid, business_fixtures.READER.actor, db).read()
    graph = execution_graph(trace, dark=theme == "dark")
    assert "task_1 -> task_3" in graph.source and "task_2 -> task_4" in graph.source
    assert "task_1 -> task_2" not in graph.source
    assert "transparent" in graph.source

    def transport(self, method, url, **kwargs):
        path = httpx.URL(url).path
        if path == "/agent/ask":
            assert kwargs["json"]["question"] == question
            data = reply
        elif path == "/agent/runs":
            data = [trace]
        elif path == f"/agent/runs/{uid}":
            data = trace
        else:
            raise httpx.ConnectError("No live service checks in offline tests")
        return httpx.Response(
            200, json=jsonable_encoder(data), request=httpx.Request(method, url)
        )

    monkeypatch.setenv("IAE_API_KEY", "offline")
    monkeypatch.setattr(httpx.Client, "request", transport)
    app = AppTest.from_file(
        str(Path(__file__).parents[1] / "streamlit_app.py"), default_timeout=120
    )
    app.context.update(theme=theme, timezone="Asia/Kolkata")
    app.run()
    assert not app.exception
    assert any("+0530" in c.value for c in app.sidebar.caption)
    app.chat_input[0].set_value(question).run()
    assert not app.exception
    assert app.dataframe[0].value["Sales order"].tolist() == ["SO-0017", "SO-0036"]
    app.sidebar.radio[0].set_value("Execution History").run()
    assert not app.exception and any("Task 3" in node.label for node in app.expander)
    app.sidebar.radio[0].set_value("Email Automation").run()
    app.selectbox[0].set_value("Incoming purchase order").run()
    assert not app.exception and "Customer Code" in app.text_area[0].value


def test_theme_contrast():
    import tomllib
    from pathlib import Path

    def luminance(color):
        values = [int(color[i : i + 2], 16) / 255 for i in (1, 3, 5)]
        return sum(
            weight * (v / 12.92 if v <= 0.04045 else ((v + 0.055) / 1.055) ** 2.4)
            for weight, v in zip((0.2126, 0.7152, 0.0722), values)
        )

    theme = tomllib.loads(
        (Path(__file__).parents[1] / ".streamlit/config.toml").read_text()
    )["theme"]
    for mode in ("light", "dark"):
        colors = theme[mode]
        for fg in (
            "textColor",
            "redTextColor",
            "greenTextColor",
            "orangeTextColor",
            "linkColor",
        ):
            for bg in (
                "backgroundColor",
                "secondaryBackgroundColor",
                "dataframeHeaderBackgroundColor",
            ):
                low, high = sorted(map(luminance, [colors[fg], colors[bg]]))
                assert (high + 0.05) / (low + 0.05) >= 4.5, (mode, fg, bg)


def test_unrelated_or_ambiguous_requests_are_not_joined():
    assert (
        classify("Cancel sales order SO-0017 and show customer details").path
        == "workflow"
    )
    for question in (
        "Customer details of SO-0017 except SO-0036",
        "Customer details of SO-0017 and inventory for IT-012-OP",
        "Customer details for order SO-0017 and C023",
    ):
        assert classify(question).reason != "exact_order_customer_relationship"
    assert (
        classify("Customer details for SO-0017 SO-0036 SO-0001 SO-0002 SO-0003").path
        == "clarify"
    )


def test_planner_repair_never_appends_a_scalar_reference_to_unrelated_ids():
    from industrial.planning.local import repair_known_intents

    question = "Customer details for SO-0017"
    plan = Plan.model_validate(
        {
            "decision": "execute",
            "tasks": [
                {
                    "id": 7,
                    "tool": "get_order_status",
                    "arguments": {"order_id": "SO-0017"},
                    "dependencies": [],
                }
            ],
        }
    )
    assert repair_known_intents(plan, question) == (plan, [])
    with pytest.raises(Invalid, match="missing_intent_coverage"):
        validate(plan, question)


def test_display_time_never_fills_in_missing_measurements():
    from industrial.planning.graph import duration

    assert duration(146314.6) == "146.31 s"
    assert duration(117.947) == "117.9 ms"
    assert duration(0) == "0.0 ms"
    assert duration(None) == "—"
