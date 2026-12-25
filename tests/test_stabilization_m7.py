"""Milestone 7 tests: unified, deterministic, coverage-checked response rendering."""

from __future__ import annotations

import shutil
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from streamlit.testing.v1 import AppTest

from industrial.approval import issue, verify
from industrial.email_automation import draft_reply
from industrial.planning import routes
from industrial.registry import Result as ToolResult
from industrial.response_renderer import (
    fmt_num,
    render_email_reply,
    render_execution_response,
    render_transaction_message,
    validate_response_coverage,
)
from industrial.schemas import (
    CustomerInfo,
    Error,
    LineInfo,
    OrderInfo,
    PartInfo,
    Role,
)
from industrial.schemas import Stock as StockSchema

FUTURE = (date.today() + timedelta(days=30)).isoformat()


def test_m7_fmt_num_clean_decimal_formatting():
    assert fmt_num(Decimal("18.000")) == "18"
    assert fmt_num(Decimal("12.500")) == "12.5"
    assert fmt_num(Decimal("0.000")) == "0"
    assert fmt_num(Decimal("-0.0")) == "0"
    assert fmt_num("25.00") == "25"
    assert fmt_num("7.125") == "7.125"
    assert fmt_num(None) == "unavailable"
    assert fmt_num(True) == "Yes"
    assert fmt_num(False) == "No"


def test_m7_create_order_enforces_operator_binding_and_committed_unverified(monkeypatch):
    op_a = Role(actor="operator-a", permissions={"read", "orders:write"})
    op_b = Role(actor="operator-b", permissions={"read", "orders:write"})
    signing_key = "m7-po-signing-key-at-least-32-chars-long!!"
    sender = "buyer@summit.example"
    po_src = (
        f"Customer ID: C001\nPO Reference: PO-M7-001\n"
        f"Requested delivery date: {FUTURE}\n"
        "BEARING-6204-2RS — 3 units\n"
    )
    records = {}
    created = []
    fail_post_verify = {"on": False}

    customer = CustomerInfo(code="C001", name="Summit", email=sender, active=True)
    part = PartInfo(
        code="BEARING-6204-2RS",
        name="Bearing",
        category="bearings",
        supplier_code="SUP-01",
        unit_price=Decimal("10.00"),
        lead_days=5,
        active=True,
    )

    def invoke(name, payload, role):
        if name == "create_order":
            res = ToolResult[OrderInfo](
                execution_id=str(uuid4()),
                data=OrderInfo(
                    id="SO-M7-001",
                    customer_code="C001",
                    customer_po="PO-M7-001",
                    warehouse_code="WH-01",
                    status="reserved",
                    version=1,
                    requested_date=date.fromisoformat(FUTURE),
                ),
            )
            created.append(res)
            return res
        if name == "get_order_status":
            if fail_post_verify["on"]:
                return ToolResult(
                    execution_id=str(uuid4()),
                    error=Error(code="transient_database", message="read timeout"),
                )
            return ToolResult(execution_id=str(uuid4()), data=created[-1].data)
        if name == "get_order_lines":
            return ToolResult(
                execution_id=str(uuid4()),
                data=[
                    LineInfo(
                        part_code="BEARING-6204-2RS",
                        quantity=Decimal("3.000"),
                        shipped=Decimal(0),
                        unit_price=Decimal("10.00"),
                    )
                ],
            )
        data = {
            "get_customer": customer,
            "get_customer_orders": [],
            "get_part": part,
            "check_inventory": StockSchema(
                part_code="BEARING-6204-2RS",
                on_hand=Decimal(10),
                reserved=Decimal(0),
                available=Decimal(10),
            ),
        }[name]
        return ToolResult(execution_id=str(uuid4()), data=data)

    class MemoryJournal:
        def __init__(self, run_id, actor):
            self.run_id = run_id

        def begin(self, **values):
            records[self.run_id] = values

        def read(self):
            return records.get(self.run_id)

        def update(self, status, **values):
            records.setdefault(self.run_id, {}).update(values | {"status": status})

    monkeypatch.setattr(routes.registry, "invoke", invoke)
    monkeypatch.setattr(routes.registry, "lookup_replay", lambda *a, **k: None)
    monkeypatch.setattr(routes, "Journal", MemoryJournal)
    monkeypatch.setattr(routes, "secret", lambda name: signing_key if name == "APPROVAL_SIGNING_SECRET" else None)
    endpoints = {r.path: r.endpoint for r in routes.router(lambda: op_a).routes}

    preview = endpoints["/agent/workflows/po/preview"](
        routes.PORequest(source=po_src, sender=sender), role=op_a
    )
    assert preview["workflow"] == "create_order"
    assert verify(
        preview["approval_token"],
        preview["payload"],
        po_src,
        signing_key,
        identity=sender,
        workflow="create_order",
        operator=op_a.actor,
    )
    # Cross-operator token replay MUST fail on create_order just like amend/cancel.
    with pytest.raises(routes.HTTPException) as exc:
        endpoints["/agent/workflows/po/approve"](
            routes.POApproval(
                source=po_src,
                sender=sender,
                run_id=preview["request_id"],
                approval_token=preview["approval_token"],
            ),
            role=op_b,
        )
    assert exc.value.status_code == 409
    assert not created

    # Legacy unbound token must also fail.
    unbound_tok = issue(
        preview["payload"], po_src, signing_key, identity=sender, workflow="create_order"
    )
    with pytest.raises(routes.HTTPException) as exc:
        endpoints["/agent/workflows/po/approve"](
            routes.POApproval(
                source=po_src,
                sender=sender,
                approval_token=unbound_tok,
            ),
            role=op_a,
        )
    assert exc.value.status_code == 409
    assert not created

    # Post-commit read failure produces committed_unverified (never failed, never confirmed).
    fail_post_verify["on"] = True
    unverified = endpoints["/agent/workflows/po/approve"](
        routes.POApproval(
            source=po_src,
            sender=sender,
            run_id=preview["request_id"],
            approval_token=preview["approval_token"],
        ),
        role=op_a,
    )
    assert unverified["status"] == "committed_unverified"
    assert "do not retry blindly" in unverified["answer"].casefold()
    draft = draft_reply(sender, "PO-M7-001", unverified)
    assert "do not resubmit" in draft.casefold()
    assert "confirmed as sales order" not in draft.casefold()

    # When post-commit verification succeeds, status is succeeded and draft confirms.
    fail_post_verify["on"] = False
    ok = endpoints["/agent/workflows/po/approve"](
        routes.POApproval(
            source=po_src,
            sender=sender,
            run_id=preview["request_id"],
            approval_token=preview["approval_token"],
        ),
        role=op_a,
    )
    assert ok["status"] == "succeeded"
    assert ok["verified_state"]["order"]["id"] == "SO-M7-001"
    ok_draft = draft_reply(sender, "PO-M7-001", ok)
    assert "SO-M7-001" in ok_draft and "confirmed" in ok_draft.casefold()


def test_m7_all_transaction_email_states_are_distinct_and_accurate():
    sender = "buyer@summit.example"
    cases = [
        ("create_order", {"status": "approval_required"}, "approval_required", "no order has been placed"),
        ("amend_order", {"status": "approval_required", "payload": {"order_id": "SO-0001"}}, "approval_required", "no changes have been applied"),
        ("cancel_order", {"status": "approval_required", "payload": {"order_id": "SO-0001"}}, "approval_required", "not been cancelled"),
        ("amend_order", {"status": "rejected", "payload": {"order_id": "SO-0001"}}, "rejected", "declined"),
        ("create_order", {"status": "succeeded", "result": {"data": {"id": "SO-0010", "customer_po": "PO-10", "status": "reserved", "requested_date": FUTURE}}}, "committed", "SO-0010"),
        ("amend_order", {"status": "succeeded", "result": {"data": {"id": "SO-0010", "status": "reserved", "version": 2, "requested_date": FUTURE}}, "verified_state": {"lines": [{"part_code": "BEARING-6204-2RS", "quantity": "15.000"}]}}, "committed", "BEARING-6204-2RS = 15"),
        ("cancel_order", {"status": "succeeded", "result": {"data": {"id": "SO-0010", "status": "cancelled", "version": 3}}}, "committed", "released"),
        ("amend_order", {"status": "failed", "payload": {"order_id": "SO-0010"}}, "failed", "no database changes were committed"),
        ("cancel_order", {"status": "human_review", "reason": "stale_approval", "payload": {"order_id": "SO-0010"}}, "stale_approval", "renewed review"),
        ("amend_order", {"status": "committed_unverified", "payload": {"order_id": "SO-0010"}}, "committed_unverified", "do not resubmit"),
    ]
    for wf, resp, expected_outcome, expected_phrase in cases:
        outcome, tx_status, body = render_transaction_message(wf, resp)
        assert outcome == expected_outcome, (wf, resp, outcome)
        assert tx_status.startswith(wf + ":")
        assert expected_phrase.casefold() in body.casefold(), (wf, body)
        rendered = render_email_reply(sender, "Order update", resp | {"workflow": wf})
        assert rendered.outcome == expected_outcome
        assert rendered.email_body.startswith(f"To: {sender}\n")
        assert "Regards,\nIndustrial Customer Support" in rendered.email_body
        if expected_outcome == "committed_unverified":
            assert rendered.completeness_status == "incomplete"


def test_m7_coverage_validator_detects_all_defects():
    r_partial = validate_response_coverage(
        text="Order SO-0001 is open.",
        outcome="complete",
        partial_failures=("get_delivery_date:partial",),
    )
    assert not r_partial.complete
    assert any(i.code == "hidden_partial_failure" for i in r_partial.issues)

    r_unver = validate_response_coverage(
        text="Committed.",
        outcome="committed",
        unverified_commit=True,
    )
    assert not r_unver.complete
    assert any(i.code == "misleading_success_status" for i in r_unver.issues)

    r_leak = validate_response_coverage(
        text="Here is approval_token=secret123 and SELECT * FROM sales_orders",
        outcome="complete",
    )
    assert not r_leak.complete
    assert any(i.code == "internal_metadata_leak" for i in r_leak.issues)

    r_missing = validate_response_coverage(
        text="Order SO-0001 is reserved.",
        outcome="complete",
        requested_attributes=("expected_date",),
        expected_entities=("SO-0001", "SO-0002"),
        present_entities=("SO-0001",),
        evidence={"1": {"data": {"id": "SO-0001", "status": "reserved"}}},
    )
    assert not r_missing.complete
    assert r_missing.missing_entities == ("SO-0002",)
    assert r_missing.missing_attributes == ("expected_date",)


def test_m7_chat_renderer_comparison_pagination_partial_and_projection():
    # 1. Comparison aligns both orders and attaches TableBlock.
    comp_plan = SimpleNamespace(
        tasks=[
            SimpleNamespace(id=1, tool="check_order_inventory_sufficiency", dependencies=[], foreach=None),
            SimpleNamespace(id=2, tool="check_order_inventory_sufficiency", dependencies=[], foreach=None),
        ]
    )
    comp_ev = {
        1: {
            "tool": "check_order_inventory_sufficiency",
            "arguments": {"order_id": "SO-0001"},
            "data": {
                "order_id": "SO-0001",
                "assessment": "current_inventory",
                "sufficient": True,
                "lines": [{"part_code": "P-1", "outstanding": "5.000", "shortage": "0.000"}],
            },
        },
        2: {
            "tool": "check_order_inventory_sufficiency",
            "arguments": {"order_id": "SO-0002"},
            "data": {
                "order_id": "SO-0002",
                "assessment": "current_inventory",
                "sufficient": False,
                "lines": [{"part_code": "P-2", "outstanding": "10.000", "shortage": "4.000"}],
            },
        },
    }
    res = render_execution_response(
        question="Compare SO-0001 and SO-0002",
        classified=SimpleNamespace(
            operation="compare",
            entities=SimpleNamespace(orders=("SO-0001", "SO-0002"), parts=(), customers=(), shipments=()),
        ),
        plan=comp_plan,
        query=None,
        evidence=comp_ev,
    )
    assert res.outcome == "complete"
    assert res.coverage.complete
    assert "SO-0001" in res.answer and "SO-0002" in res.answer
    assert "shared stock is not jointly allocated" in res.answer.casefold()
    assert len(res.tables) == 1 and len(res.tables[0].rows) == 2

    # 2. Pagination metadata surfaced clearly.
    pg_res = render_execution_response(
        question="List orders",
        classified=SimpleNamespace(
            operation="list",
            entities=SimpleNamespace(orders=(), parts=(), customers=(), shipments=()),
        ),
        plan=SimpleNamespace(tasks=[SimpleNamespace(id=1, tool="list_business_records", dependencies=[], foreach=None)]),
        query=None,
        evidence={
            1: {
                "tool": "list_business_records",
                "arguments": {"entity": "orders", "limit": 2, "offset": 0},
                "data": {
                    "total": 5,
                    "limit": 2,
                    "offset": 0,
                    "records": [{"id": "SO-0001", "status": "open"}, {"id": "SO-0002", "status": "reserved"}],
                },
            }
        },
    )
    assert pg_res.pagination is not None
    assert pg_res.pagination.has_more is True
    assert pg_res.pagination.summary == "Showing 1–2 of 5"
    assert "Showing 1–2 of 5" in pg_res.answer

    # 3. Partial failures prevent claiming complete success.
    part_res = render_execution_response(
        question="Check SO-0001",
        classified=SimpleNamespace(
            operation="lookup",
            entities=SimpleNamespace(orders=("SO-0001",), parts=(), customers=(), shipments=()),
        ),
        plan=SimpleNamespace(tasks=[SimpleNamespace(id=1, tool="get_order_status", dependencies=[], foreach=None)]),
        query=None,
        evidence={
            1: {
                "tool": "get_order_status",
                "arguments": {"order_id": "SO-0001"},
                "partial": True,
                "data": {"id": "SO-0001", "status": "open"},
            }
        },
    )
    assert part_res.outcome == "partial"
    assert part_res.completeness_status == "partial"
    assert "could not be fully verified" in part_res.answer.casefold()


def test_m7_streamlit_renders_committed_unverified_and_partial_without_error(monkeypatch, tmp_path):
    monkeypatch.setenv("IAE_API_KEY", "test-only")
    app = tmp_path / "streamlit_app.py"
    shutil.copy(Path(__file__).parents[1] / "streamlit_app.py", app)
    responses = {
        "/health": {"status": "ok"},
        "/ready": {"status": "ready"},
        "/props": {},
        "/agent/ask": {
            "status": "committed_unverified",
            "path": "hamilton",
            "workflow": "amend_order",
            "answer": "Order SO-0001 amendment was committed, but post-commit verification failed; do not retry blindly.",
            "business_response": {"outcome": "committed_unverified"},
        },
    }

    def api(self, method, url, **kwargs):
        return httpx.Response(
            200, json=responses.get(httpx.URL(url).path, {}), request=httpx.Request(method, url)
        )

    monkeypatch.setattr(httpx.Client, "request", api)
    at = AppTest.from_file(str(app), default_timeout=120).run()
    at.chat_input[0].set_value("amend status").run()
    assert not at.exception
    assert any("do not retry blindly" in w.value.casefold() for w in at.warning)

    responses["/agent/ask"] = {
        "status": "succeeded",
        "path": "direct",
        "answer": "Order SO-0001 partial result",
        "business_response": {"outcome": "partial"},
    }
    at.chat_input[0].set_value("partial query").run()
    assert not at.exception
    assert any("partial results" in w.value.casefold() for w in at.warning)
