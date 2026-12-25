"""Phase 7 email-inquiry v1. Separate, deterministic SQL-backed endpoint evaluation."""

import json
import re
from pathlib import Path

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from industrial import models as m
from industrial import registry, seed
from industrial.email_automation import analyze_email, draft_reply
from industrial.planning import audit, routes
from industrial.schemas import Role

CASES = [
    json.loads(line)
    for line in (
        Path(__file__).resolve().parents[1]
        / "industrial/planning/phase7_email_v1.jsonl"
    )
    .read_text()
    .splitlines()
]
ROLE = Role(actor="phase7-email-v1", permissions={"read"})


@pytest.fixture(scope="module")
def mail_db(tmp_path_factory):
    db = create_engine(
        "sqlite:///" + str(tmp_path_factory.mktemp("phase7-email") / "email.sqlite")
    )
    with db.begin() as conn:
        m.Base.metadata.create_all(conn)
        audit.metadata.create_all(conn)
        seed.seed(conn)
    yield db
    db.dispose()


@pytest.fixture
def inquiry(mail_db, monkeypatch):
    invoke = registry.invoke

    def scoped(name, request, role):
        assert not registry.TOOLS[name].write
        assert role.permissions == {"read"}
        return invoke(name, request, role, bind=mail_db)

    monkeypatch.setattr(registry, "invoke", scoped)
    monkeypatch.setattr(
        routes, "Journal", lambda uid, actor: audit.Journal(uid, actor, mail_db)
    )
    monkeypatch.setattr(
        routes, "run", lambda *a, **kw: pytest.fail("unexpected planner call")
    )
    return next(
        route.endpoint
        for route in routes.router(lambda: ROLE).routes
        if route.path == "/agent/email/inquiry"
    )


@pytest.mark.parametrize("case", CASES, ids=lambda c: c["id"])
def test_email_v1(case, mail_db, inquiry):
    with Session(mail_db) as sql:
        order = (
            sql.get(m.SalesOrder, case["sender_for"]) if "sender_for" in case else None
        )
        code = order.customer_code if order else case.get("customer")
        sender = sql.get(m.Customer, code).email if code else "unknown@example.invalid"
        req = routes.EmailInquiry(
            subject=case["subject"], body=case["body"], sender=sender
        )
        analysis = analyze_email(req.subject, req.body)
        assert analysis.category == "information_enquiry"
        assert analysis.primary_intent == case["intent"] and analysis.route == "direct"
        response = inquiry(req, ROLE)
        assert "mailbox" in response["email_identity_check"]
        answer = response["answer"]
        draft = draft_reply(sender, req.subject, response)
        assert answer in draft
        outcome = case["outcome"]
        if outcome in {"ambiguous", "clarify"}:
            assert response["status"] == response["path"] == "clarify"
            assert ("More than one" in answer) == (outcome == "ambiguous")
            assert "sales order ID" in answer
            assert not re.search(r"SO-|PO-|SHIP-|C\d{3}|\d{4}-\d{2}-\d{2}", answer)
            assert not response.get("evidence")
            return
        assert response["path"] == "direct" and response["status"] == "succeeded"
        if outcome == "summary":
            pending = set(
                sql.scalars(
                    select(m.SalesOrder.id).where(
                        m.SalesOrder.customer_code == code,
                        m.SalesOrder.status.in_(("reserved", "open")),
                    )
                )
            )
            assert len(pending) > 1 and set(re.findall(r"SO-\d+", answer)) == pending
            return
        assert order.id in answer and order.status in answer
        if case["intent"] == "dispatch_lookup":
            assert "dispatch date is unavailable" in answer
        shipment = sql.scalar(select(m.Shipment).where(m.Shipment.order_id == order.id))
        # Requested and expected dates may coincide. Only shipment fields justify dates.
        dates = set(re.findall(r"\d{4}-\d{2}-\d{2}", answer))
        if outcome in {"shipment", "expected", "delivered"}:
            assert dates == {str(shipment.delivered_date or shipment.expected_date)}
        else:
            assert not dates
        if outcome == "no-shipment":
            assert shipment is None and "No shipment" in answer
        if outcome == "shipment":
            assert shipment.id in answer and shipment.status.replace("_", " ") in answer
        if outcome == "delivered":
            assert str(shipment.delivered_date) in answer
        if outcome == "expected":
            assert str(shipment.expected_date) in answer


def test_shipment_collection_honors_both_scopes(mail_db):
    with Session(mail_db) as sql:
        order = sql.get(m.SalesOrder, "SO-0036")
        other = sql.get(m.SalesOrder, "SO-0111")
        assert order.customer_code != other.customer_code
        for customer, expected in [(order.customer_code, 1), (other.customer_code, 0)]:
            result = registry.invoke(
                "list_business_records",
                {
                    "entity": "shipments",
                    "order_id": order.id,
                    "customer_code": customer,
                },
                ROLE,
                bind=mail_db,
            )
            assert not result.error and result.data.total == expected
            assert all(row["order_id"] == order.id for row in result.data.records)


def test_future_dispatch_considers_only_remaining_orders(mail_db, inquiry):
    with Session(mail_db) as sql:
        customers = {}
        for order in sql.scalars(select(m.SalesOrder).order_by(m.SalesOrder.id)):
            customers.setdefault(order.customer_code, []).append(order)
        for code, orders in customers.items():
            active = [o for o in orders if o.status in {"partial", "reserved", "open"}]
            if len(orders) > 1 and len(active) == 1:
                sender = sql.get(m.Customer, code).email
                response = inquiry(
                    routes.EmailInquiry(
                        subject="Order",
                        body="When will my order dispatch?",
                        sender=sender,
                    ),
                    ROLE,
                )
                assert response["status"] == "succeeded"
                assert set(re.findall(r"SO-\d+", response["answer"])) == {active[0].id}
                return
    pytest.fail("Seed lacks a customer with one active and multiple historical orders")
