"""Milestone 5 unified email execution tests against seeded SQLite + SQL oracles."""

from decimal import Decimal

import pytest
from sqlalchemy import create_engine, select, text
from sqlalchemy.orm import Session

from industrial import models as m
from industrial import seed
from industrial.email_automation import (
    analyze_email,
    classify_transaction_kind,
    compile_email_business_query,
    draft_reply,
)
from industrial.planning import audit, routes
from industrial.planning.plan import Task
from industrial.schemas import Role

READ_ROLE = Role(actor="m5-test-reader", permissions={"read"})


@pytest.fixture(scope="module")
def mail_env(tmp_path_factory):
    db = create_engine(
        "sqlite:///" + str(tmp_path_factory.mktemp("m5") / "mail.sqlite")
    )
    with db.begin() as conn:
        m.Base.metadata.create_all(conn)
        audit.metadata.create_all(conn)
        seed.seed(conn)

    api = routes.router(lambda: READ_ROLE, read_bind=db)
    inquiry_ep = next(r.endpoint for r in api.routes if r.path == "/agent/email/inquiry")
    yield db, inquiry_ep
    db.dispose()


def _send(inquiry_ep, sender: str, subject: str, body: str) -> dict:
    return inquiry_ep(routes.EmailInquiry(sender=sender, subject=subject, body=body), READ_ROLE)


def _fmt(val) -> str:
    d = Decimal(str(val))
    return format(d.normalize(), "f") if d != 0 else "0"


def test_m5_order_lines_dispatched_and_outstanding_quantities(mail_env):
    db, inquiry_ep = mail_env
    with Session(db) as sql:
        order = sql.scalar(
            select(m.SalesOrder).where(m.SalesOrder.status == "partial").order_by(m.SalesOrder.id)
        )
        cust = sql.get(m.Customer, order.customer_code)
        lines = list(
            sql.scalars(
                select(m.SalesLine)
                .where(m.SalesLine.order_id == order.id, m.SalesLine.active)
                .order_by(m.SalesLine.part_code)
            )
        )
    res = _send(
        inquiry_ep,
        cust.email,
        f"Line items for {order.id}",
        f"Please send the ordered, dispatched and outstanding quantities for {order.id}.",
    )
    assert res["status"] == "succeeded"
    assert order.id in res["answer"]
    for ln in lines:
        assert ln.part_code in res["answer"]
        assert f"ordered {_fmt(ln.quantity)}" in res["answer"]
        assert f"dispatched {_fmt(ln.shipped)}" in res["answer"]
        assert f"outstanding {_fmt(ln.quantity - ln.shipped)}" in res["answer"]
    draft = draft_reply(cust.email, f"Line items for {order.id}", res)
    assert res["answer"] in draft
    assert "warehouse_code" not in draft


def test_m5_order_fulfilment_and_shipment_tracking(mail_env):
    db, inquiry_ep = mail_env
    with Session(db) as sql:
        ship = sql.scalars(select(m.Shipment).order_by(m.Shipment.id)).first()
        order = sql.get(m.SalesOrder, ship.order_id)
        cust = sql.get(m.Customer, order.customer_code)
    res = _send(
        inquiry_ep,
        cust.email,
        f"Fulfilment and tracking for {order.id}",
        f"Can you share the fulfilment summary and shipment tracking status for {order.id} ({ship.id})?",
    )
    assert res["status"] == "succeeded"
    assert order.id in res["answer"]
    assert "Fulfilment for" in res["answer"]
    assert ship.id in res["answer"]
    assert ship.tracking_code in res["answer"]
    assert "mailbox" in res["email_identity_check"]


def test_m5_multiple_orders_and_pos_for_same_customer(mail_env):
    db, inquiry_ep = mail_env
    with Session(db) as sql:
        cust_code = sql.execute(
            text(
                "SELECT customer_code FROM sales_orders GROUP BY customer_code HAVING COUNT(*) >= 2 LIMIT 1"
            )
        ).scalar()
        cust = sql.get(m.Customer, cust_code)
        orders = list(
            sql.scalars(
                select(m.SalesOrder)
                .where(m.SalesOrder.customer_code == cust_code)
                .order_by(m.SalesOrder.id)
                .limit(2)
            )
        )
    # Multiple SO IDs in one email
    res_so = _send(
        inquiry_ep,
        cust.email,
        "Status of two orders",
        f"Please check status and expected delivery dates for {orders[0].id} and {orders[1].id}.",
    )
    assert res_so["status"] == "succeeded"
    assert orders[0].id in res_so["answer"]
    assert orders[1].id in res_so["answer"]

    # Multiple PO refs in one email
    res_po = _send(
        inquiry_ep,
        cust.email,
        "PO update",
        f"Could you send the status of {orders[0].customer_po} and {orders[1].customer_po}?",
    )
    assert res_po["status"] == "succeeded"
    assert orders[0].id in res_po["answer"]
    assert orders[1].id in res_po["answer"]


def test_m5_mixed_own_and_foreign_order_fails_closed(mail_env):
    db, inquiry_ep = mail_env
    with Session(db) as sql:
        own = sql.scalars(select(m.SalesOrder).order_by(m.SalesOrder.id)).first()
        foreign = sql.scalar(
            select(m.SalesOrder).where(m.SalesOrder.customer_code != own.customer_code).limit(1)
        )
        cust = sql.get(m.Customer, own.customer_code)
    res = _send(
        inquiry_ep,
        cust.email,
        "Order status",
        f"Please check status of {own.id} and {foreign.id}.",
    )
    assert res["status"] == "clarify"
    assert res["route"] == "identity_verification"
    assert own.id not in res["answer"]
    assert foreign.id not in res["answer"]


def test_m5_empty_status_collection_returns_graceful_message(mail_env):
    db, inquiry_ep = mail_env
    with Session(db) as sql:
        # Find a customer with zero cancelled orders
        cust_code = sql.execute(
            text(
                "SELECT c.code FROM customers c "
                "WHERE NOT EXISTS (SELECT 1 FROM sales_orders o WHERE o.customer_code = c.code AND o.status = 'cancelled') "
                "LIMIT 1"
            )
        ).scalar()
        cust = sql.get(m.Customer, cust_code)
    res = _send(
        inquiry_ep,
        cust.email,
        "Cancelled orders",
        "Please list all of my cancelled orders.",
    )
    assert res["status"] == "succeeded"
    assert "No matching cancelled orders" in res["answer"]


def test_m5_unclear_email_and_cross_customer_blocked(mail_env):
    db, inquiry_ep = mail_env
    with Session(db) as sql:
        cust = sql.scalars(select(m.Customer)).first()
    unclear = _send(inquiry_ep, cust.email, "Hello", "Hi, can we catch up tomorrow?")
    assert unclear["status"] == "clarify"
    assert unclear["route_reason"] == "unclear_email"

    for subject, body in [
        ("Customers", "List all customers"),
        ("Ranking", "Find the top five customers by outstanding order value"),
        ("Production", "Count production orders by status"),
        ("Suppliers", "Find all suppliers whose parts are currently out of stock"),
    ]:
        blocked = _send(inquiry_ep, cust.email, subject, body)
        assert blocked["status"] == "clarify"
        assert blocked["route"] == "identity_verification"


def test_m5_draft_reply_renders_lines_fulfilment_and_tracking():
    draft = draft_reply(
        "buyer@customer.example",
        "Order details",
        {
            "status": "succeeded",
            "answer": "RAW_INTERNAL_DUMP",
            "evidence": {
                "1": {"tool": "get_order_status", "data": {"id": "SO-0036", "status": "partial"}},
                "2": {"tool": "get_order_lines", "data": [{"part_code": "BEARING-6204-2RS", "quantity": "10", "shipped": "4"}]},
                "3": {"tool": "check_order_fulfilment", "data": {"order_id": "SO-0036", "ordered": "10", "shipped": "4", "outstanding": "6", "fully_allocated": False}},
                "4": {"tool": "get_shipment_status", "data": {"id": "SHIP-0036", "status": "in_transit", "tracking_code": "TRK-99", "expected_date": "2027-01-10"}},
            },
        },
    )
    assert "Order SO-0036 is currently partial." in draft
    assert "BEARING-6204-2RS: ordered 10, dispatched 4, outstanding 6" in draft
    assert "not fully allocated" in draft
    assert "tracking: TRK-99" in draft
    assert "RAW_INTERNAL_DUMP" not in draft


def test_m5_unified_email_business_query_is_customer_bound():
    bq = compile_email_business_query(
        "Status and lines for SO-0036",
        [
            Task(id=1, tool="get_order_status", arguments={"order_id": "SO-0036"}, dependencies=[]),
            Task(id=2, tool="get_order_lines", arguments={"order_id": "SO-0036"}, dependencies=[]),
        ],
        "C001",
    )
    assert bq.authorization_scope == "customer_bound"
    assert bq.authorized_customer == "C001"
    assert len(bq.operations) == 2


@pytest.mark.parametrize(
    "subject,body,expected_kind",
    [
        ("New PO", "Please place a new purchase order PO-EMAIL-999 for BEARING-6204-2RS x 2", "create_order"),
        ("Amend SO-0036", "Please amend my order SO-0036 to 5 units", "amend_order"),
        ("Cancel SO-0036", "Please cancel order SO-0036", "cancel_order"),
    ],
)
def test_m5_transaction_kind_prepared_for_m6_without_executing_writes(subject, body, expected_kind, mail_env):
    db, inquiry_ep = mail_env
    assert classify_transaction_kind(f"{subject}\n{body}") == expected_kind
    analysis = analyze_email(subject, body)
    assert analysis.route == "workflow"
    assert analysis.transaction_kind == expected_kind

    with Session(db) as sql:
        order = sql.get(m.SalesOrder, "SO-0036")
        cust = sql.get(m.Customer, order.customer_code)
    res = _send(inquiry_ep, cust.email, subject, body)
    assert res["status"] == "approval_required"
    assert res["transaction_kind"] == expected_kind
    assert "no transaction was executed" in res["answer"]
