"""Synthetic Streamlit contract checks. No inference, database or order writes."""

import json
import shutil
from pathlib import Path

import httpx
import pytest
from streamlit.testing.v1 import AppTest

from industrial.ui_reports import comparison


@pytest.fixture
def console(monkeypatch, tmp_path):
    monkeypatch.setenv("IAE_API_KEY", "test-only")
    app = tmp_path / "streamlit_app.py"
    shutil.copy(Path(__file__).parents[1] / app.name, app)
    root = tmp_path / ".phase7"
    root.mkdir()
    calls = []
    responses = {
        "/health": {"status": "ok"},
        "/ready": {"status": "ready"},
        "/props": {},
    }

    def api(self, method, url, **kwargs):
        path = httpx.URL(url).path
        calls.append((path, kwargs.get("json")))
        body = responses.get(path)
        if body is None:
            raise httpx.ConnectError("sensitive diagnostic")
        return httpx.Response(200, json=body, request=httpx.Request(method, url))

    monkeypatch.setattr(httpx.Client, "request", api)
    at = AppTest.from_file(str(app), default_timeout=120).run()
    assert not at.exception
    return at, responses, calls, root


def click(at, name):
    next(button for button in at.button if button.label == name).click().run()
    assert not at.exception


def test_chat_contract(console):
    at, api, calls, _ = console
    route = "/agent/ask"
    stock = {
        "tool": "check_inventory",
        "data": {"part_code": "IT-012-OP", "available": "7"},
    }
    api[route] = {"status": "succeeded", "path": "direct", "evidence": {"1": stock}}
    at.chat_input[0].set_value("inventory").run()
    assert not at.exception and at.metric[0].value == "7"
    assert calls[-1][1]["question"] == "inventory"
    api[route]["evidence"] = {
        "1": {
            "tool": "list_business_records",
            "data": {"records": [{"id": i} for i in range(30)], "total": 30},
        }
    }
    at.chat_input[0].set_value("orders").run()
    assert len(at.dataframe[-1].value) == 25
    at.number_input[0].set_value(2).run()
    assert len(at.dataframe[-1].value) == 5
    api[route] = {
        "status": "succeeded",
        "path": "llmcompiler",
        "evidence": {"1": stock, "2": stock},
    }
    at.chat_input[0].set_value("compare").run()
    assert at.dataframe[-1].value.shape == (2, 2)
    for status in ("clarify", "unsupported"):
        api[route] = {"status": status, "answer": status, "path": status}
        at.chat_input[0].set_value(status).run()
        assert at.warning[-1].value == status
    del api[route]
    at.chat_input[0].set_value("unavailable").run()
    assert "API unavailable" in at.error[-1].value
    click(at, "New Conversation")
    assert not at.chat_message and len([c for c in calls if c[0] == route]) == 6


def test_email_contract(console):
    at, api, calls, _ = console
    at.sidebar.radio[0].set_value("Email Automation").run()
    at.text_input[0].set_value("orders1@customer.example")
    at.text_input[1].set_value("Order status")
    at.text_area[0].set_value("When will my order ship?")
    api["/agent/email/inquiry"] = {
        "path": "direct",
        "status": "succeeded",
        "answer": "Order pending.",
    }
    click(at, "Process Email")
    assert at.text_area[-1].label == "Draft for review"
    at.selectbox[0].set_value("Incoming purchase order").run()
    api["/tools"] = []
    api["/agent/workflows/po/preview"] = {
        "status": "approval_required",
        "approval_token": "private-test-token",
        "master_valid": True,
        "payload": {
            "customer_code": "C001",
            "customer_po": "PO-EMAIL-901",
            "requested_date": "2027-01-20",
            "lines": [{"part_code": "BEARING-6204-2RS", "quantity": "2"}],
        },
        "inventory": [
            {
                "part_code": "BEARING-6204-2RS",
                "requested": "2",
                "available": "4",
                "enough": True,
            }
        ],
    }
    click(at, "Process Email")
    assert not at.checkbox and "Read-only" in at.info[-1].value
    assert all("private-test-token" not in str(node.value) for node in at.json)
    api["/tools"] = [{"name": "create_order", "access": "write"}]
    at.run()
    click(at, "Approve and create order")
    approve = "/agent/workflows/po/approve"
    assert not any(path == approve for path, _ in calls)
    api[approve] = {
        "status": "succeeded",
        "result": {"data": {"id": "SO-TEST", "status": "pending"}},
    }
    at.checkbox[0].check()
    click(at, "Approve and create order")
    assert "SO-TEST" in at.success[-1].value
    preview = next(body for path, body in calls if path.endswith("/preview"))
    assert [body for path, body in calls if path == approve] == [
        preview | {"approval_token": "private-test-token"}
    ]


def test_trace_and_reports(console):
    at, api, _, root = console
    row = {
        "id": "abc",
        "input": "compare",
        "path": "llmcompiler",
        "status": "succeeded",
        "created_at": "2026-12-22",
        "metrics": {"total_ms": 5},
    }
    api["/agent/runs"] = [row]
    api["/agent/runs/abc"] = row | {
        "tasks": [
            {
                "task_id": 1,
                "tool": "get_part",
                "status": "succeeded",
                "result": {"data": {"id": 1}},
            }
        ],
        "trace": {
            "slm_invocation": [
                {"slm_invoked": True, "prompt_tokens": 19, "generated_tokens": 4}
            ]
        },
    }
    at.sidebar.radio[0].set_value("Execution History").run()
    assert not at.exception and at.metric[-1].value == "4"
    assert any("get_part" in e.label for e in at.expander)
    at.text_input[0].set_value("unmatched").run()
    assert at.info
    at.sidebar.radio[0].set_value("Performance & Evaluation").run()
    assert "No pilot" in at.info[0].value
    rows = [
        {
            "architecture": mode,
            "case_id": "1",
            "latency_ms": 12,
            "correct": True,
            "status": "succeeded",
            "category": "simple",
            "model_calls": 1,
        }
        for mode in ("react", "llmcompiler", "hybrid")
    ]
    rows.append(rows[-1] | {"case_id": "po", "correct": False})
    assert comparison(rows)[2]["Correct"] == "100.0%"
    report = {
        "stage": "pilot",
        "model": {"file": "test"},
        "database": "industrial_agent_test",
        "rows": rows,
        "identity": "test",
        "complete": True,
        "total": 4,
    }
    (root / "pilot.json").write_text(json.dumps(report))
    at.run()
    assert not at.exception and at.dataframe[0].value.shape[1] == 3
    assert at.dataframe[0].value.loc["Prompt tokens"].tolist() == ["—"] * 3
    click(at, "Run offline routing checks")
    assert not at.error


def test_artifact_integrity_and_missing_telemetry(console):
    at, _, _, root = console
    at.sidebar.radio[0].set_value("Performance & Evaluation").run()
    path = root / "pilot.json"
    path.write_text("invalid")
    at.run()
    assert at.error and not at.exception
    assert path.read_text() == "invalid"
    row = {"case_id": "case", "architecture": "react"}
    with pytest.raises(ValueError):
        comparison([row, row])
    assert comparison([row]) == []


def test_graph_preserves_unknown_tool_status_and_real_attempts():
    from industrial.planning.graph import execution_graph

    source = execution_graph(
        {
            "trace": {
                "tool_calls": [{"tool": "get_customer", "execution_id": "test"}],
                "slm_invocation": [
                    {"slm_invoked": True},
                    {"slm_invoked": False},
                    {"slm_invoked": True, "generated_tokens": 4},
                ],
                "workflow_dag": {"nodes": [], "edges": [["missing", "other"]]},
            }
        }
    ).source
    assert "unconfirmed" in source
    assert source.count("Qwen SLM invocation") == 2
    assert "hamilton_missing" not in source
    assert "PostgreSQL result" not in source


def test_po_customer_visible(console):
    at, api, _, _ = console
    answer = "Customer for PO-0500 (SO-0500) — Example Works (C099)"
    api["/agent/ask"] = {
        "status":"succeeded","path":"direct","answer":answer,
        "evidence":{"1":{"tool":"resolve_po_party","data":{"name":"Example Works","code":"C099"}}},
    }
    at.chat_input[0].set_value("Customer details for PO-0500").run()
    assert not at.exception
    assert any(item.value==answer for item in at.text)


def test_unique_master_never_renders_empty_candidates(console):
    at, api, _, _ = console
    api["/agent/ask"]={"status":"succeeded","path":"direct","evidence":{
        "1":{"tool":"resolve_master_name","data":{"state":"unique","key":"C018","name":"Summit Machining Works","candidates":[]}},
        "2":{"tool":"get_customer_orders","data":[{"id":"SO-0001","status":"open"}]}}}
    at.chat_input[0].set_value("Pending orders for Summit Machining Works").run()
    assert not at.exception
    assert any("Summit Machining Works (C018)" in t.value for t in at.text)
    assert not any("No matching records" in t.value for t in at.info)
    assert len(at.dataframe)==1
