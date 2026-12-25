"""Milestone 6 tests: complete Hamilton create/amend/cancel order lifecycle workflows.

All write tests run against isolated disposable SQLite databases (or
industrial_agent_test when IAE_PG_TEST=1), never industrial_agent.
Factual DB assertions use raw parameterized SQL independent of registry/queries.
"""

from __future__ import annotations

import os
import shutil
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from threading import Barrier
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool
from streamlit.testing.v1 import AppTest

from industrial import models as m
from industrial import registry
from industrial.approval import issue
from industrial.db import TEST, engine, verify
from industrial.email_automation import analyze_email, draft_reply
from industrial.planning import routes
from industrial.planning.audit import Journal
from industrial.schemas import Role
from industrial.workflows import amend_parsed

OPERATOR = Role(actor="m6-operator", permissions={"read", "orders:write", "stock:write"})
OTHER_OPERATOR = Role(actor="m6-other-operator", permissions={"read", "orders:write"})
READER = Role(actor="m6-reader", permissions={"read"})
SIGNING_KEY = "m6-isolated-test-signing-key-32-chars-ok!"
_TEST_SECRETS = {
    "APPROVAL_SIGNING_SECRET": SIGNING_KEY,
    "OPERATOR_API_KEY": "m6-isolated-test-operator-key-32-chars-ok",
    "READER_API_KEY": "m6-isolated-test-reader-key-32-chars-ok!!",
}
FUTURE_DATE = (date.today() + timedelta(days=30)).isoformat()
FUTURE_DATE_2 = (date.today() + timedelta(days=60)).isoformat()
PAST_DATE = (date.today() - timedelta(days=5)).isoformat()


@pytest.fixture
def m6_db(monkeypatch):
    """Isolated in-memory SQLite DB with full ORM schema (incl. planner tables)."""
    bind = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    m.Base.metadata.create_all(bind)
    # Create planner audit tables (agent_requests / planner_tasks) using Journal schema.
    from industrial.planning import audit as audit_mod

    audit_mod.metadata.create_all(bind)

    with Session(bind) as db:
        db.add_all(
            [
                m.Warehouse(code="WH-01", name="Main Warehouse", active=True),
                m.Customer(
                    code="C001",
                    name="Summit Machining Works",
                    email="buyer@summit.example",
                    active=True,
                ),
                m.Customer(
                    code="C002",
                    name="Other Industrial LLC",
                    email="orders@other.example",
                    active=True,
                ),
                m.Supplier(
                    code="SUP-01",
                    name="Apex Bearings",
                    email="sales@apex.example",
                    active=True,
                ),
                m.Part(
                    code="BEARING-6204-2RS",
                    name="Sealed Ball Bearing",
                    category="bearings",
                    supplier_code="SUP-01",
                    unit_price=Decimal("12.50"),
                    lead_days=5,
                    active=True,
                ),
                m.Part(
                    code="CPL-1297",
                    name="Shaft Coupling",
                    category="couplings",
                    supplier_code="SUP-01",
                    unit_price=Decimal("25.00"),
                    lead_days=7,
                    active=True,
                ),
                m.Inventory(
                    warehouse_code="WH-01",
                    part_code="BEARING-6204-2RS",
                    on_hand=Decimal("50.000"),
                    reserved=Decimal("10.000"),
                ),
                m.Inventory(
                    warehouse_code="WH-01",
                    part_code="CPL-1297",
                    on_hand=Decimal("30.000"),
                    reserved=Decimal("5.000"),
                ),
                # Reserved unshipped order with a planned shipment (eligible for amend & cancel)
                m.SalesOrder(
                    id="SO-0001",
                    customer_code="C001",
                    warehouse_code="WH-01",
                    customer_po="PO-SUMMIT-101",
                    requested_date=date.fromisoformat(FUTURE_DATE),
                    status="reserved",
                    version=1,
                ),
                m.SalesLine(
                    order_id="SO-0001",
                    part_code="BEARING-6204-2RS",
                    quantity=Decimal("10.000"),
                    shipped=Decimal("0.000"),
                    unit_price=Decimal("12.50"),
                    active=True,
                ),
                m.SalesLine(
                    order_id="SO-0001",
                    part_code="CPL-1297",
                    quantity=Decimal("5.000"),
                    shipped=Decimal("0.000"),
                    unit_price=Decimal("25.00"),
                    active=True,
                ),
                m.Reservation(
                    order_id="SO-0001",
                    warehouse_code="WH-01",
                    part_code="BEARING-6204-2RS",
                    quantity=Decimal("10.000"),
                    status="active",
                ),
                m.Reservation(
                    order_id="SO-0001",
                    warehouse_code="WH-01",
                    part_code="CPL-1297",
                    quantity=Decimal("5.000"),
                    status="active",
                ),
                m.Shipment(
                    id="SHP-0001",
                    order_id="SO-0001",
                    tracking_code="TRK-PLANNED-01",
                    status="planned",
                    expected_date=date.fromisoformat(FUTURE_DATE),
                ),
                # Order with started (in_transit) shipment (blocked)
                m.SalesOrder(
                    id="SO-0002",
                    customer_code="C001",
                    warehouse_code="WH-01",
                    customer_po="PO-SUMMIT-102",
                    requested_date=date.fromisoformat(FUTURE_DATE),
                    status="reserved",
                    version=1,
                ),
                m.SalesLine(
                    order_id="SO-0002",
                    part_code="BEARING-6204-2RS",
                    quantity=Decimal("2.000"),
                    shipped=Decimal("0.000"),
                    unit_price=Decimal("12.50"),
                    active=True,
                ),
                m.Shipment(
                    id="SHP-0002",
                    order_id="SO-0002",
                    tracking_code="TRK-TRANSIT-02",
                    status="in_transit",
                    expected_date=date.fromisoformat(FUTURE_DATE),
                ),
                # Fulfilled order (blocked)
                m.SalesOrder(
                    id="SO-0003",
                    customer_code="C001",
                    warehouse_code="WH-01",
                    customer_po="PO-SUMMIT-103",
                    requested_date=date.fromisoformat(FUTURE_DATE),
                    status="fulfilled",
                    version=2,
                ),
                m.SalesLine(
                    order_id="SO-0003",
                    part_code="CPL-1297",
                    quantity=Decimal("3.000"),
                    shipped=Decimal("3.000"),
                    unit_price=Decimal("25.00"),
                    active=True,
                ),
                # Partial order (blocked)
                m.SalesOrder(
                    id="SO-0004",
                    customer_code="C001",
                    warehouse_code="WH-01",
                    customer_po="PO-SUMMIT-104",
                    requested_date=date.fromisoformat(FUTURE_DATE),
                    status="partial",
                    version=2,
                ),
                m.SalesLine(
                    order_id="SO-0004",
                    part_code="BEARING-6204-2RS",
                    quantity=Decimal("4.000"),
                    shipped=Decimal("2.000"),
                    unit_price=Decimal("12.50"),
                    active=True,
                ),
                # Foreign customer order (unauthorized for C001)
                m.SalesOrder(
                    id="SO-0005",
                    customer_code="C002",
                    warehouse_code="WH-01",
                    customer_po="PO-OTHER-201",
                    requested_date=date.fromisoformat(FUTURE_DATE),
                    status="open",
                    version=1,
                ),
                m.SalesLine(
                    order_id="SO-0005",
                    part_code="CPL-1297",
                    quantity=Decimal("1.000"),
                    shipped=Decimal("0.000"),
                    unit_price=Decimal("25.00"),
                    active=True,
                ),
            ]
        )
        db.commit()

    # Bind routes.registry and routes.Journal to this isolated SQLite DB.
    original_invoke = registry.invoke
    original_replay = registry.lookup_replay

    def invoke_bound(name, payload, role, *, bind=None):
        return original_invoke(name, payload, role, bind=bind if bind is not None else bind_)

    bind_ = bind

    def replay_bound(name, payload, role, *, bind=None):
        return original_replay(name, payload, role, bind=bind if bind is not None else bind_)

    monkeypatch.setattr(routes.registry, "invoke", invoke_bound)
    monkeypatch.setattr(routes.registry, "lookup_replay", replay_bound)

    class IsolatedJournal(Journal):
        def __init__(self, run_id, actor, bind=None):
            super().__init__(run_id, actor, bind=bind or bind_)

    monkeypatch.setattr(routes, "Journal", IsolatedJournal)
    monkeypatch.setattr(routes, "secret", lambda name: _TEST_SECRETS.get(name))
    api = routes.router(lambda: OPERATOR)
    handlers = {route.path: route.endpoint for route in api.routes}
    yield bind, handlers
    bind.dispose()


def sql_scalar(bind, query, **params):
    with bind.connect() as conn:
        return conn.execute(text(query), params).scalar()


def test_m6_create_order_lifecycle_raw_sql_assertions(m6_db):
    bind, handlers = m6_db
    po_src = (
        f"Customer ID: C001\nPO Reference: PO-NEW-900\n"
        f"Requested delivery date: {FUTURE_DATE}\n"
        "BEARING-6204-2RS — 6 units\nCPL-1297 — 4 units\n"
    )
    preview = handlers["/agent/workflows/po/preview"](
        routes.PORequest(source=po_src, sender="buyer@summit.example"),
        role=OPERATOR,
    )
    assert preview["status"] == "approval_required"
    assert preview["path"] == "hamilton"
    assert "_source" not in preview
    # Preview must not mutate DB.
    assert sql_scalar(bind, "SELECT COUNT(*) FROM sales_orders WHERE customer_po='PO-NEW-900'") == 0
    assert Decimal(str(sql_scalar(bind, "SELECT reserved FROM inventory WHERE part_code='BEARING-6204-2RS'"))) == Decimal(10)

    committed = handlers["/agent/workflows/po/approve"](
        routes.POApproval(
            source=po_src,
            sender="buyer@summit.example",
            run_id=preview["request_id"],
            approval_token=preview["approval_token"],
        ),
        role=OPERATOR,
    )
    assert committed["status"] == "succeeded"
    oid = committed["result"]["data"]["id"]
    assert sql_scalar(bind, "SELECT status FROM sales_orders WHERE id=:id", id=oid) == "reserved"
    assert Decimal(str(sql_scalar(bind, "SELECT reserved FROM inventory WHERE part_code='BEARING-6204-2RS'"))) == Decimal(16)
    assert Decimal(str(sql_scalar(bind, "SELECT reserved FROM inventory WHERE part_code='CPL-1297'"))) == Decimal(9)
    assert sql_scalar(bind, "SELECT COUNT(*) FROM order_events WHERE order_id=:id AND kind='created'", id=oid) == 1
    assert sql_scalar(bind, "SELECT COUNT(*) FROM inventory_movements WHERE order_id=:id AND kind='created'", id=oid) == 2

    # Customer draft before vs after commit.
    ack = draft_reply("buyer@summit.example", "New PO", preview | {"workflow": "create_order"})
    assert "awaiting operator approval" in ack.casefold() and "no order has been placed" in ack.casefold()
    conf = draft_reply("buyer@summit.example", "New PO", committed | {"workflow": "create_order"})
    assert oid in conf and "confirmed" in conf.casefold()


def test_m6_amend_order_qty_and_date_lifecycle(m6_db):
    bind, handlers = m6_db
    src = (
        f"Subject: Amend order SO-0001\n\n"
        f"Please amend SO-0001.\n"
        f"New delivery date: {FUTURE_DATE_2}\n"
        "Change BEARING-6204-2RS from 10 to 18 units.\n"
    )
    preview = handlers["/agent/workflows/amend/preview"](
        routes.PORequest(source=src, sender="buyer@summit.example"),
        role=OPERATOR,
    )
    assert preview["status"] == "approval_required", preview
    assert preview["workflow"] == "amend_order"
    assert preview["eligible"] is True
    assert preview["payload"]["order_id"] == "SO-0001"
    assert preview["payload"]["expected_version"] == 1
    assert preview["payload"]["requested_date"] == FUTURE_DATE_2
    # Untouched line CPL-1297 must be preserved!
    lines_map = {ln["part_code"]: ln["quantity"] for ln in preview["payload"]["lines"]}
    assert lines_map == {"BEARING-6204-2RS": "18", "CPL-1297": "5.000"} or lines_map == {"BEARING-6204-2RS": "18", "CPL-1297": "5"}
    delta_map = {d["part_code"]: d["reservation_delta"] for d in preview["reservation_deltas"]}
    assert Decimal(delta_map["BEARING-6204-2RS"]) == Decimal(8)
    assert Decimal(delta_map["CPL-1297"]) == Decimal(0)

    # Preview must NOT mutate database.
    assert sql_scalar(bind, "SELECT version FROM sales_orders WHERE id='SO-0001'") == 1
    assert Decimal(str(sql_scalar(bind, "SELECT reserved FROM inventory WHERE part_code='BEARING-6204-2RS'"))) == Decimal(10)
    assert sql_scalar(bind, "SELECT status FROM shipments WHERE id='SHP-0001'") == "planned"

    # Approval acknowledgement draft before commit.
    ack = draft_reply("buyer@summit.example", "Amend order SO-0001", preview)
    assert "no changes have been applied" in ack.casefold()
    assert "under review" in ack.casefold()

    # Approve and verify atomic DB state + post-commit verification.
    approve_req = routes.WorkflowApproval(
        source=src,
        sender="buyer@summit.example",
        run_id=preview["request_id"],
        approval_token=preview["approval_token"],
        payload=preview["payload"],
    )
    committed = handlers["/agent/workflows/amend/approve"](approve_req, role=OPERATOR)
    assert committed["status"] == "succeeded", committed
    assert committed["verified_state"]["order"]["version"] == 2
    assert sql_scalar(bind, "SELECT version FROM sales_orders WHERE id='SO-0001'") == 2
    assert sql_scalar(bind, "SELECT requested_date FROM sales_orders WHERE id='SO-0001'") == FUTURE_DATE_2
    assert Decimal(str(sql_scalar(bind, "SELECT quantity FROM sales_order_lines WHERE order_id='SO-0001' AND part_code='BEARING-6204-2RS'"))) == Decimal(18)
    assert Decimal(str(sql_scalar(bind, "SELECT quantity FROM sales_order_lines WHERE order_id='SO-0001' AND part_code='CPL-1297'"))) == Decimal(5)
    assert Decimal(str(sql_scalar(bind, "SELECT reserved FROM inventory WHERE part_code='BEARING-6204-2RS'"))) == Decimal(18)
    assert Decimal(str(sql_scalar(bind, "SELECT quantity FROM inventory_reservations WHERE order_id='SO-0001' AND part_code='BEARING-6204-2RS'"))) == Decimal(18)
    assert sql_scalar(bind, "SELECT status FROM shipments WHERE id='SHP-0001'") == "cancelled"
    assert sql_scalar(bind, "SELECT COUNT(*) FROM order_events WHERE order_id='SO-0001' AND kind='amended'") == 1
    assert Decimal(str(sql_scalar(bind, "SELECT reserved_delta FROM inventory_movements WHERE order_id='SO-0001' AND part_code='BEARING-6204-2RS' AND kind='amended'"))) == Decimal(8)

    # Confirmation draft contains verified committed values.
    conf = draft_reply("buyer@summit.example", "Amend order SO-0001", committed)
    assert "SO-0001" in conf and "confirmed" in conf.casefold() and FUTURE_DATE_2 in conf and "version: 2" in conf

    # Idempotent replay of exact same approval returns committed order with zero extra events.
    replayed = handlers["/agent/workflows/amend/approve"](approve_req, role=OPERATOR)
    assert replayed["status"] == "succeeded" and replayed["result"]["replayed"] is True
    assert sql_scalar(bind, "SELECT version FROM sales_orders WHERE id='SO-0001'") == 2
    assert sql_scalar(bind, "SELECT COUNT(*) FROM order_events WHERE order_id='SO-0001' AND kind='amended'") == 1


def test_m6_amend_date_only_via_customer_po_and_email_classification(m6_db):
    bind, handlers = m6_db
    src = f"Please update delivery date for PO-SUMMIT-101 to {FUTURE_DATE_2}."
    analysis = analyze_email("Update delivery date", src)
    assert analysis.route == "workflow"
    assert analysis.transaction_kind == "amend_order"

    preview = handlers["/agent/workflows/amend/preview"](
        routes.PORequest(source=src, sender="buyer@summit.example"),
        role=OPERATOR,
    )
    assert preview["status"] == "approval_required", preview
    assert preview["payload"]["order_id"] == "SO-0001"
    assert preview["proposed_changes"]["requested_date_changed"] is True
    assert preview["proposed_changes"]["line_changes"] == []

    committed = handlers["/agent/workflows/amend/approve"](
        routes.WorkflowApproval(
            source=src,
            sender="buyer@summit.example",
            run_id=preview["request_id"],
            approval_token=preview["approval_token"],
            payload=preview["payload"],
        ),
        role=OPERATOR,
    )
    assert committed["status"] == "succeeded"
    assert sql_scalar(bind, "SELECT requested_date FROM sales_orders WHERE id='SO-0001'") == FUTURE_DATE_2


def test_m6_cancel_order_lifecycle_releases_reservations(m6_db):
    bind, handlers = m6_db
    src = "Please cancel order SO-0001 as our project was postponed."
    analysis = analyze_email("Cancel SO-0001", src)
    assert analysis.route == "workflow"
    assert analysis.transaction_kind == "cancel_order"

    preview = handlers["/agent/workflows/cancel/preview"](
        routes.PORequest(source=src, sender="buyer@summit.example"),
        role=OPERATOR,
    )
    assert preview["status"] == "approval_required", preview
    assert preview["workflow"] == "cancel_order"
    assert preview["eligible"] is True
    assert {r["part_code"]: Decimal(r["quantity_to_release"]) for r in preview["reservations_to_release"]} == {
        "BEARING-6204-2RS": Decimal(10),
        "CPL-1297": Decimal(5),
    }
    assert preview["planned_shipments_to_cancel"][0]["id"] == "SHP-0001"

    # Preview must NOT mutate DB.
    assert sql_scalar(bind, "SELECT status FROM sales_orders WHERE id='SO-0001'") == "reserved"
    assert Decimal(str(sql_scalar(bind, "SELECT reserved FROM inventory WHERE part_code='BEARING-6204-2RS'"))) == Decimal(10)

    ack = draft_reply("buyer@summit.example", "Cancel SO-0001", preview)
    assert "not been cancelled" in ack.casefold() and "under review" in ack.casefold()

    req = routes.WorkflowApproval(
        source=src,
        sender="buyer@summit.example",
        run_id=preview["request_id"],
        approval_token=preview["approval_token"],
        payload=preview["payload"],
    )
    committed = handlers["/agent/workflows/cancel/approve"](req, role=OPERATOR)
    assert committed["status"] == "succeeded", committed
    assert sql_scalar(bind, "SELECT status FROM sales_orders WHERE id='SO-0001'") == "cancelled"
    assert sql_scalar(bind, "SELECT version FROM sales_orders WHERE id='SO-0001'") == 2
    assert sql_scalar(bind, "SELECT status FROM shipments WHERE id='SHP-0001'") == "cancelled"
    assert Decimal(str(sql_scalar(bind, "SELECT reserved FROM inventory WHERE part_code='BEARING-6204-2RS'"))) == Decimal(0)
    assert Decimal(str(sql_scalar(bind, "SELECT reserved FROM inventory WHERE part_code='CPL-1297'"))) == Decimal(0)
    assert sql_scalar(bind, "SELECT COUNT(*) FROM inventory_reservations WHERE order_id='SO-0001' AND status='active'") == 0
    assert sql_scalar(bind, "SELECT COUNT(*) FROM order_events WHERE order_id='SO-0001' AND kind='cancelled'") == 1
    assert sql_scalar(bind, "SELECT COUNT(*) FROM inventory_movements WHERE order_id='SO-0001' AND kind='cancelled'") == 2

    conf = draft_reply("buyer@summit.example", "Cancel SO-0001", committed)
    assert "SO-0001" in conf and "cancelled" in conf.casefold() and "released" in conf.casefold()

    # Replayed cancel approval is idempotent.
    replayed = handlers["/agent/workflows/cancel/approve"](req, role=OPERATOR)
    assert replayed["status"] == "succeeded" and replayed["result"]["replayed"] is True
    assert sql_scalar(bind, "SELECT COUNT(*) FROM order_events WHERE order_id='SO-0001' AND kind='cancelled'") == 1


def test_m6_ineligible_orders_and_validation_rejections(m6_db):
    bind, handlers = m6_db

    # 1. Started shipment blocks cancel & amend.
    c_ship = handlers["/agent/workflows/cancel/preview"](
        routes.PORequest(source="Please cancel order SO-0002 right away.", sender="buyer@summit.example"),
        role=OPERATOR,
    )
    assert c_ship["status"] == "human_review" and "shipment_started" in c_ship["reasons"]
    assert "approval_token" not in c_ship

    # 2. Fulfilled order blocks cancel & amend.
    c_ful = handlers["/agent/workflows/cancel/preview"](
        routes.PORequest(source="Please cancel order SO-0003 please.", sender="buyer@summit.example"),
        role=OPERATOR,
    )
    assert c_ful["status"] == "human_review" and "invalid_transition" in c_ful["reasons"]

    # 3. Partial order blocks cancel & amend (no partial cancellation invented).
    c_part = handlers["/agent/workflows/cancel/preview"](
        routes.PORequest(source="Please cancel order SO-0004 immediately.", sender="buyer@summit.example"),
        role=OPERATOR,
    )
    assert c_part["status"] == "human_review" and "invalid_transition" in c_part["reasons"]
    assert "line_already_shipped" in c_part["reasons"]

    # 4. Insufficient inventory blocks amendment (on_hand=50, reserved=10, available=40 -> max for SO-0001 is 50).
    a_stock = handlers["/agent/workflows/amend/preview"](
        routes.PORequest(
            source="Please amend SO-0001 and change BEARING-6204-2RS to 51 units.",
            sender="buyer@summit.example",
        ),
        role=OPERATOR,
    )
    assert a_stock["status"] == "human_review" and "insufficient_inventory" in a_stock["reasons"]
    assert "approval_token" not in a_stock

    # 5. Duplicate no-op amendment blocked.
    a_dup = handlers["/agent/workflows/amend/preview"](
        routes.PORequest(
            source=f"Please amend SO-0001.\nNew delivery date: {FUTURE_DATE}\nChange BEARING-6204-2RS to 10 units.",
            sender="buyer@summit.example",
        ),
        role=OPERATOR,
    )
    assert a_dup["status"] == "human_review" and "duplicate_amendment" in a_dup["reasons"]

    # 6. Past delivery date blocked.
    a_past = handlers["/agent/workflows/amend/preview"](
        routes.PORequest(
            source=f"Please amend SO-0001.\nNew delivery date: {PAST_DATE}.",
            sender="buyer@summit.example",
        ),
        role=OPERATOR,
    )
    assert a_past["status"] == "human_review" and "invalid_date" in a_past["reasons"]

    # 7. Invalid quantities rejected at parser level.
    for bad_qty in ("0", "-5", "1000000000000", "1.2345"):
        parsed = amend_parsed(f"Amend SO-0001 change BEARING-6204-2RS to {bad_qty} units.")
        assert "invalid_quantity" in parsed.invalid_fields, (bad_qty, parsed)

    # Zero unexpected mutations anywhere.
    assert sql_scalar(bind, "SELECT COUNT(*) FROM order_events") == 0


def test_m6_security_ownership_role_tamper_cross_workflow_and_stale_approval(m6_db):
    bind, handlers = m6_db

    # 1. Foreign customer ownership mismatch blocks preview.
    foreign = handlers["/agent/workflows/cancel/preview"](
        routes.PORequest(source="Please cancel order SO-0005 right now.", sender="buyer@summit.example"),
        role=OPERATOR,
    )
    assert foreign["status"] == "human_review"
    assert foreign["reason"] == "order_ownership_mismatch"

    # 2. Valid preview for C001 SO-0001.
    cancel_src = "Please cancel order SO-0001 as requested."
    c_prev = handlers["/agent/workflows/cancel/preview"](
        routes.PORequest(source=cancel_src, sender="buyer@summit.example"),
        role=OPERATOR,
    )
    assert c_prev["status"] == "approval_required"

    # 3. Reader role cannot call /approve (403).
    with pytest.raises(routes.HTTPException) as exc:
        handlers["/agent/workflows/cancel/approve"](
            routes.WorkflowApproval(
                source=cancel_src,
                sender="buyer@summit.example",
                approval_token=c_prev["approval_token"],
                payload=c_prev["payload"],
            ),
            role=READER,
        )
    assert exc.value.status_code == 403

    # 4. Different operator actor cannot use another operator's approval token (409).
    with pytest.raises(routes.HTTPException) as exc:
        handlers["/agent/workflows/cancel/approve"](
            routes.WorkflowApproval(
                source=cancel_src,
                sender="buyer@summit.example",
                approval_token=c_prev["approval_token"],
                payload=c_prev["payload"],
            ),
            role=OTHER_OPERATOR,
        )
    assert exc.value.status_code == 409

    # 5. Cross-workflow token replay (cancel token -> amend endpoint) rejected (409).
    with pytest.raises(routes.HTTPException) as exc:
        handlers["/agent/workflows/amend/approve"](
            routes.WorkflowApproval(
                source=cancel_src,
                sender="buyer@summit.example",
                approval_token=c_prev["approval_token"],
                payload=c_prev["payload"],
            ),
            role=OPERATOR,
        )
    assert exc.value.status_code == 409

    # 6. Modified payload rejected (409).
    with pytest.raises(routes.HTTPException) as exc:
        handlers["/agent/workflows/cancel/approve"](
            routes.WorkflowApproval(
                source=cancel_src,
                sender="buyer@summit.example",
                approval_token=c_prev["approval_token"],
                payload=c_prev["payload"] | {"expected_version": 99},
            ),
            role=OPERATOR,
        )
    assert exc.value.status_code == 409

    # 7. Expired token rejected (409).
    expired = issue(
        c_prev["payload"],
        cancel_src,
        SIGNING_KEY,
        now=0,
        identity="buyer@summit.example",
        workflow="cancel_order",
        operator=OPERATOR.actor,
    )
    with pytest.raises(routes.HTTPException) as exc:
        handlers["/agent/workflows/cancel/approve"](
            routes.WorkflowApproval(
                source=cancel_src,
                sender="buyer@summit.example",
                approval_token=expired,
                payload=c_prev["payload"],
            ),
            role=OPERATOR,
        )
    assert exc.value.status_code == 409

    # 8. Stale approval after intervening DB version change -> human_review (no commit!).
    with Session(bind) as db:
        order = db.get(m.SalesOrder, "SO-0001")
        order.version = 2
        db.commit()

    stale = handlers["/agent/workflows/cancel/approve"](
        routes.WorkflowApproval(
            source=cancel_src,
            sender="buyer@summit.example",
            run_id=c_prev["request_id"],
            approval_token=c_prev["approval_token"],
            payload=c_prev["payload"],
        ),
        role=OPERATOR,
    )
    assert stale["status"] == "human_review" and stale["reason"] == "stale_approval"
    assert sql_scalar(bind, "SELECT status FROM sales_orders WHERE id='SO-0001'") == "reserved"
    assert sql_scalar(bind, "SELECT COUNT(*) FROM order_events") == 0

    # 9. Failed / uncommitted draft must never claim confirmation.
    failed_draft = draft_reply(
        "buyer@summit.example",
        "Cancel SO-0001",
        {"status": "failed", "workflow": "cancel_order", "error_code": "version_conflict"},
    )
    assert "confirmed" not in failed_draft.casefold()
    assert "cancelled and" not in failed_draft.casefold()


def test_m6_streamlit_email_amend_and_cancel_ui(monkeypatch, tmp_path):
    monkeypatch.setenv("IAE_API_KEY", "test-only")
    app = tmp_path / "streamlit_app.py"
    shutil.copy(Path(__file__).parents[1] / "streamlit_app.py", app)
    calls = []
    responses = {
        "/health": {"status": "ok"},
        "/ready": {"status": "ready"},
        "/props": {},
        "/tools": [
            {"name": "amend_order", "access": "write"},
            {"name": "cancel_order", "access": "write"},
        ],
        "/agent/workflows/amend/preview": {
            "workflow": "amend_order",
            "status": "approval_required",
            "approval_token": "secret-amend-token",
            "master_valid": True,
            "current": {
                "order_id": "SO-0001",
                "customer_code": "C001",
                "status": "reserved",
                "version": 1,
                "requested_date": FUTURE_DATE,
                "lines": [{"part_code": "BEARING-6204-2RS", "quantity": "10", "shipped": "0"}],
            },
            "proposed_changes": {
                "requested_date_changed": True,
                "previous_requested_date": FUTURE_DATE,
                "new_requested_date": FUTURE_DATE_2,
                "line_changes": [{"part_code": "BEARING-6204-2RS", "current_quantity": "10", "requested_quantity": "15", "reservation_delta": "5"}],
            },
            "reservation_deltas": [{"part_code": "BEARING-6204-2RS", "current_quantity": "10", "requested_quantity": "15", "reservation_delta": "5", "enough": True}],
            "validation": {"order_eligible": True, "inventory_sufficient": True},
            "workflow_dag": {"nodes": [{"id": "amend_parsed", "label": "Extract", "status": "succeeded"}]},
            "payload": {
                "workflow": "amend_order",
                "order_id": "SO-0001",
                "customer_code": "C001",
                "expected_version": 1,
                "requested_date": FUTURE_DATE_2,
                "lines": [{"part_code": "BEARING-6204-2RS", "quantity": "15"}],
            },
        },
        "/agent/workflows/amend/approve": {
            "workflow": "amend_order",
            "status": "succeeded",
            "result": {"data": {"id": "SO-0001", "status": "reserved", "version": 2, "requested_date": FUTURE_DATE_2}},
            "verified_state": {"lines": [{"part_code": "BEARING-6204-2RS", "quantity": "15"}]},
        },
    }

    def api(self, method, url, **kwargs):
        path = httpx.URL(url).path
        calls.append((path, kwargs.get("json")))
        body = responses.get(path, {})
        return httpx.Response(200, json=body, request=httpx.Request(method, url))

    monkeypatch.setattr(httpx.Client, "request", api)
    at = AppTest.from_file(str(app), default_timeout=120).run()
    at.sidebar.radio[0].set_value("Email Automation").run()
    at.text_input[0].set_value("buyer@summit.example")
    at.text_input[1].set_value("Amend order SO-0001")
    at.text_area[0].set_value(f"Please amend SO-0001 and change BEARING-6204-2RS to 15 units. New delivery date: {FUTURE_DATE_2}.")
    next(b for b in at.button if b.label == "Process Email").click().run()
    assert not at.exception
    assert any(path == "/agent/workflows/amend/preview" for path, _ in calls)
    assert all("secret-amend-token" not in str(node.value) for node in at.json)
    at.checkbox[0].check()
    next(b for b in at.button if b.label == "Approve and amend order").click().run()
    assert not at.exception
    assert any(path == "/agent/workflows/amend/approve" for path, _ in calls)
    assert "confirmed" in at.text_area[-1].value.casefold()


def test_m6_uuid_order_id_amend_and_cancel_lifecycle(m6_db):
    """Newly created orders receive UUID SalesOrder.id values; amend/cancel must parse and verify them."""
    bind, handlers = m6_db
    po = "PO-UUID-" + uuid4().hex[:8].upper()
    create_src = (
        f"Customer ID: C001\nPO Reference: {po}\n"
        f"Requested delivery date: {FUTURE_DATE}\n"
        "BEARING-6204-2RS — 2 units\n"
    )
    created_prev = handlers["/agent/workflows/po/preview"](
        routes.PORequest(source=create_src, sender="buyer@summit.example"),
        role=OPERATOR,
    )
    assert created_prev["status"] == "approval_required", created_prev
    created = handlers["/agent/workflows/po/approve"](
        routes.POApproval(
            source=create_src,
            sender="buyer@summit.example",
            run_id=created_prev["request_id"],
            approval_token=created_prev["approval_token"],
        ),
        role=OPERATOR,
    )
    assert created["status"] == "succeeded", created
    oid = created["result"]["data"]["id"]
    assert not oid.startswith("SO-"), f"Expected real UUID order ID, got {oid}"

    amend_src = f"Please amend {oid} and change BEARING-6204-2RS to 3 units."
    cancel_src = f"Please cancel {oid}."
    a_prev = handlers["/agent/workflows/amend/preview"](
        routes.PORequest(source=amend_src, sender="buyer@summit.example"), role=OPERATOR
    )
    c_prev = handlers["/agent/workflows/cancel/preview"](
        routes.PORequest(source=cancel_src, sender="buyer@summit.example"), role=OPERATOR
    )
    assert a_prev["status"] == "approval_required", a_prev
    assert c_prev["status"] == "approval_required", c_prev
    assert a_prev["payload"]["order_id"] == oid
    assert c_prev["payload"]["order_id"] == oid

    amended = handlers["/agent/workflows/amend/approve"](
        routes.WorkflowApproval(
            source=amend_src,
            sender="buyer@summit.example",
            run_id=a_prev["request_id"],
            approval_token=a_prev["approval_token"],
            payload=a_prev["payload"],
        ),
        role=OPERATOR,
    )
    assert amended["status"] == "succeeded", amended
    assert sql_scalar(bind, "SELECT version FROM sales_orders WHERE id=:id", id=oid) == 2
    assert Decimal(str(sql_scalar(bind, "SELECT quantity FROM sales_order_lines WHERE order_id=:id AND part_code='BEARING-6204-2RS'", id=oid))) == Decimal(3)

    # Stale cancel preview (expected_version=1) must be blocked cleanly now that version=2.
    stale_cancel = handlers["/agent/workflows/cancel/approve"](
        routes.WorkflowApproval(
            source=cancel_src,
            sender="buyer@summit.example",
            run_id=c_prev["request_id"],
            approval_token=c_prev["approval_token"],
            payload=c_prev["payload"],
        ),
        role=OPERATOR,
    )
    assert stale_cancel["status"] == "human_review" and stale_cancel["reason"] == "stale_approval", stale_cancel

    # Fresh cancel preview at version=2 succeeds and releases all 3 reserved units.
    c_fresh = handlers["/agent/workflows/cancel/preview"](
        routes.PORequest(source=cancel_src, sender="buyer@summit.example"), role=OPERATOR
    )
    assert c_fresh["status"] == "approval_required" and c_fresh["payload"]["expected_version"] == 2, c_fresh
    cancelled = handlers["/agent/workflows/cancel/approve"](
        routes.WorkflowApproval(
            source=cancel_src,
            sender="buyer@summit.example",
            run_id=c_fresh["request_id"],
            approval_token=c_fresh["approval_token"],
            payload=c_fresh["payload"],
        ),
        role=OPERATOR,
    )
    assert cancelled["status"] == "succeeded", cancelled
    assert sql_scalar(bind, "SELECT status FROM sales_orders WHERE id=:id", id=oid) == "cancelled"
    assert sql_scalar(bind, "SELECT version FROM sales_orders WHERE id=:id", id=oid) == 3
    assert Decimal(str(sql_scalar(bind, "SELECT reserved FROM inventory WHERE part_code='BEARING-6204-2RS'"))) == Decimal(10)


def test_m6_live_pg_concurrent_amend_and_cancel(monkeypatch):
    """Live concurrency test; targets industrial_agent_test ONLY with an isolated SKU."""
    if os.getenv("IAE_PG_TEST") != "1":
        pytest.skip("Live PG transaction tests require IAE_PG_TEST=1 against industrial_agent_test")
    bind = engine(TEST)
    with bind.connect() as conn:
        verify(conn, TEST)

    original_invoke = registry.invoke
    original_replay = registry.lookup_replay
    monkeypatch.setattr(
        routes.registry,
        "invoke",
        lambda name, payload, role, *, bind=None: original_invoke(name, payload, role, bind=bind or _bind),
    )
    _bind = bind
    monkeypatch.setattr(
        routes.registry,
        "lookup_replay",
        lambda name, payload, role, *, bind=None: original_replay(name, payload, role, bind=bind or _bind),
    )

    class TestJournal(Journal):
        def __init__(self, run_id, actor, bind=None):
            super().__init__(run_id, actor, bind=bind or _bind)

    monkeypatch.setattr(routes, "Journal", TestJournal)
    monkeypatch.setattr(routes, "secret", lambda name: _TEST_SECRETS.get(name))
    handlers = {route.path: route.endpoint for route in routes.router(lambda: OPERATOR).routes}

    # Reuse the Phase 2 privileged fixture helper (industrial_migrator on
    # industrial_agent_test ONLY) to insert a unique isolated SKU + opening
    # inventory balance + matching ledger movement. Application workflows below
    # continue running strictly on the restricted agent_user connection (`bind`).
    fixture_bind = engine(TEST, migrate=True)
    with fixture_bind.connect() as conn:
        verify(conn, TEST, migrate=True)
    from tests.test_phase2 import limited_stock_fixture

    sku = limited_stock_fixture(bind, quantity=Decimal(20))

    # Verify initial isolated stock state via restricted agent_user connection.
    assert Decimal(str(sql_scalar(bind, "SELECT on_hand FROM inventory WHERE warehouse_code=:wh AND part_code=:sku", wh=m.DEFAULT_WAREHOUSE_CODE, sku=sku))) == Decimal(20)
    assert Decimal(str(sql_scalar(bind, "SELECT reserved FROM inventory WHERE warehouse_code=:wh AND part_code=:sku", wh=m.DEFAULT_WAREHOUSE_CODE, sku=sku))) == Decimal(0)
    assert sql_scalar(bind, "SELECT COUNT(*) FROM inventory_movements WHERE warehouse_code=:wh AND part_code=:sku AND kind='test_fixture_opening'", wh=m.DEFAULT_WAREHOUSE_CODE, sku=sku) == 1

    customer = original_invoke("get_customer", {"customer_code": "C020"}, READER, bind=bind).data
    assert customer and customer.active, customer
    po = "PO-M6-" + uuid4().hex[:10].upper()
    create_src = (
        f"Customer ID: C020\nPO Reference: {po}\n"
        f"Requested delivery date: {FUTURE_DATE}\n"
        f"{sku} — 2 units\n"
    )
    created_prev = handlers["/agent/workflows/po/preview"](
        routes.PORequest(source=create_src, sender=customer.email), role=OPERATOR
    )
    assert created_prev["status"] == "approval_required", created_prev
    created = handlers["/agent/workflows/po/approve"](
        routes.POApproval(
            source=create_src,
            sender=customer.email,
            run_id=created_prev["request_id"],
            approval_token=created_prev["approval_token"],
        ),
        role=OPERATOR,
    )
    assert created["status"] == "succeeded", created
    oid = created["result"]["data"]["id"]

    # Assert initial committed order state & reservation before previewing concurrent actions.
    assert sql_scalar(bind, "SELECT status FROM sales_orders WHERE id=:id", id=oid) == "reserved"
    assert sql_scalar(bind, "SELECT version FROM sales_orders WHERE id=:id", id=oid) == 1
    assert Decimal(str(sql_scalar(bind, "SELECT reserved FROM inventory WHERE warehouse_code=:wh AND part_code=:sku", wh=m.DEFAULT_WAREHOUSE_CODE, sku=sku))) == Decimal(2)

    amend_src = f"Please amend {oid} and change {sku} to 3 units."
    cancel_src = f"Please cancel {oid}."
    a_prev = handlers["/agent/workflows/amend/preview"](
        routes.PORequest(source=amend_src, sender=customer.email), role=OPERATOR
    )
    c_prev = handlers["/agent/workflows/cancel/preview"](
        routes.PORequest(source=cancel_src, sender=customer.email), role=OPERATOR
    )
    assert a_prev["status"] == "approval_required", (
        f"amend preview blocked: status={a_prev.get('status')} "
        f"reason={a_prev.get('reason')} reasons={a_prev.get('reasons')} "
        f"missing={a_prev.get('missing_fields')} validation={a_prev.get('validation')} "
        f"deltas={a_prev.get('reservation_deltas')} evidence={a_prev.get('source_evidence')}"
    )
    assert c_prev["status"] == "approval_required", (
        f"cancel preview blocked: status={c_prev.get('status')} "
        f"reason={c_prev.get('reason')} reasons={c_prev.get('reasons')} "
        f"missing={c_prev.get('missing_fields')} validation={c_prev.get('validation')} "
        f"evidence={c_prev.get('source_evidence')}"
    )

    gate = Barrier(2)

    def run_amend():
        gate.wait(timeout=10)
        return handlers["/agent/workflows/amend/approve"](
            routes.WorkflowApproval(
                source=amend_src,
                sender=customer.email,
                run_id=uuid4(),
                approval_token=a_prev["approval_token"],
                payload=a_prev["payload"],
            ),
            role=OPERATOR,
        )

    def run_cancel():
        gate.wait(timeout=10)
        return handlers["/agent/workflows/cancel/approve"](
            routes.WorkflowApproval(
                source=cancel_src,
                sender=customer.email,
                run_id=uuid4(),
                approval_token=c_prev["approval_token"],
                payload=c_prev["payload"],
            ),
            role=OPERATOR,
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(run_amend)
        f2 = pool.submit(run_cancel)
        res = [f1.result(), f2.result()]

    # Exactly ONE mutation commits at version 1 -> 2; the other is rejected cleanly.
    succeeded = [r for r in res if r["status"] == "succeeded"]
    rejected = [r for r in res if r["status"] != "succeeded"]
    assert len(succeeded) == 1 and len(rejected) == 1, res
    assert rejected[0]["status"] in {"human_review", "failed"}, rejected

    winner_wf = succeeded[0]["workflow"]
    assert sql_scalar(bind, "SELECT version FROM sales_orders WHERE id=:id", id=oid) == 2
    cur_status = sql_scalar(bind, "SELECT status FROM sales_orders WHERE id=:id", id=oid)
    line_qty = Decimal(str(sql_scalar(bind, "SELECT quantity FROM sales_order_lines WHERE order_id=:id AND part_code=:sku", id=oid, sku=sku)))
    inv_reserved = Decimal(str(sql_scalar(bind, "SELECT reserved FROM inventory WHERE warehouse_code=:wh AND part_code=:sku", wh=m.DEFAULT_WAREHOUSE_CODE, sku=sku)))
    with bind.connect() as conn:
        event_kinds = [r[0] for r in conn.execute(text("SELECT kind FROM order_events WHERE order_id=:id ORDER BY version"), {"id": oid}).all()]

    if winner_wf == "amend_order":
        assert cur_status == "reserved"
        assert line_qty == Decimal(3)
        assert inv_reserved == Decimal(3)
        assert Decimal(str(sql_scalar(bind, "SELECT quantity FROM inventory_reservations WHERE order_id=:id AND part_code=:sku", id=oid, sku=sku))) == Decimal(3)
        assert event_kinds == ["created", "amended"]
        assert sql_scalar(bind, "SELECT COUNT(*) FROM inventory_movements WHERE order_id=:id AND kind='amended'", id=oid) == 1
        # Release isolated test order reservation cleanly.
        original_invoke(
            "cancel_order",
            {
                "idempotency_key": "m6-cleanup-" + uuid4().hex,
                "customer_code": "C020",
                "order_id": oid,
                "expected_version": 2,
            },
            OPERATOR,
            bind=bind,
        )
        assert Decimal(str(sql_scalar(bind, "SELECT reserved FROM inventory WHERE warehouse_code=:wh AND part_code=:sku", wh=m.DEFAULT_WAREHOUSE_CODE, sku=sku))) == Decimal(0)
    else:
        assert cur_status == "cancelled"
        assert inv_reserved == Decimal(0)
        assert sql_scalar(bind, "SELECT COUNT(*) FROM inventory_reservations WHERE order_id=:id AND status='active'", id=oid) == 0
        assert event_kinds == ["created", "cancelled"]
        assert sql_scalar(bind, "SELECT COUNT(*) FROM inventory_movements WHERE order_id=:id AND kind='cancelled'", id=oid) == 1
