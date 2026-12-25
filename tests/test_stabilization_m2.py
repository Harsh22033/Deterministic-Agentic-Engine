"""Milestone 2 stabilization regression tests.

Covers:
  - D1: Compound cancellation/mutation requests hit the transaction guard
  - D2: PO quantity parser enforces exact Numeric(15, 3) bounds
  - D3: Pagination requests bypass named_read
  - D4: Partially fulfilled/shipped orders bypass named_read and resolve status=partial
  - D5: Unclear/greeting/policy emails do not trigger customer_order_inquiry or planner
  - D7: Silent negation/filter/ranking/grouping/active-flag inversions eliminated
  - Security: Email ownership covers orders, customers, shipments, PO refs and blocks cross-customer tools
  - Security: po_preview does not leak internal _source in HTTP response
"""

from types import SimpleNamespace

import pytest
from pydantic import ValidationError
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from industrial import models as m
from industrial import registry, seed
from industrial.email_automation import EmailOwnershipError, verify_sender_ownership
from industrial.planning import audit, routes
from industrial.planning.plan import policy
from industrial.routing import classify, classify_email, explicit_transaction_request
from industrial.schemas import CreateOrder, Role
from industrial.workflows import parsed_po

READ_ROLE = Role(actor="m2-test-reader", permissions={"read"})


@pytest.fixture(scope="module")
def test_db(tmp_path_factory):
    db = create_engine(
        "sqlite:///" + str(tmp_path_factory.mktemp("m2") / "test.sqlite")
    )
    with db.begin() as conn:
        m.Base.metadata.create_all(conn)
        audit.metadata.create_all(conn)
        seed.seed(conn)
    yield db
    db.dispose()


# ---------------------------------------------------------------------------
# D1 — Compound cancellation & mutation guard
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "query",
    [
        "Check status of SO-0001 then cancel SO-0001",
        "Show SO-0001 and cancel it",
        "What is the status of SO-0001, then cancel it?",
        "Cancel SO-0001 and check inventory",
        "Check SO-0001 status and please cancel SO-0001",
        "Find SO-0001 and void it",
        "Look up order SO-0001 then call off the order",
        "Review PO-0281; also withdraw it",
        "Check shipment SHIP-0001, afterwards abort it",
        "We would like to cancel the sales order SO-0001",
        "Requesting cancellation for PO-0281",
        "Show SO-0001 and then delete it",
    ],
)
def test_d1_compound_mutations_hit_workflow_and_policy_guard(query):
    assert explicit_transaction_request(query) is True
    assert classify(query).path == "workflow"
    assert policy(query) == "forbidden"


@pytest.mark.parametrize(
    "query",
    [
        "List cancelled orders",
        "Is SO-0001 cancelled?",
        "Has my order SO-0001 been cancelled?",
        "Update me on SO-0001",
        "Any updates regarding SO-0001?",
        "Show the latest status update for SO-0001",
        "Show pending purchase orders",
    ],
)
def test_d1_read_only_status_queries_do_not_trigger_mutation_guard(query):
    assert explicit_transaction_request(query) is False
    assert classify(query).path != "workflow"


# ---------------------------------------------------------------------------
# D2 — PO quantity limits match Numeric(15, 3) / schemas.Quantity
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "quantity,should_pass",
    [
        ("1", True),
        ("123.456", True),
        ("999999999999", True),
        ("999999999999.999", True),
        ("1000000000000", False),
        ("1234567890123", False),
        ("123456789012345", False),
        ("1234567890123456", False),
        ("0", False),
        ("0.000", False),
    ],
)
def test_d2_po_parser_quantity_limit_matches_schema(quantity, should_pass):
    src = (
        "Customer: C001\n"
        "PO Reference: PO-M2-QTY\n"
        "Requested Delivery Date: 2027-01-15\n"
        f"BEARING-6204-2RS {quantity} units\n"
    )
    parsed = parsed_po(src)
    schema_ok = True
    try:
        CreateOrder(
            idempotency_key="m2-qty-check-key",
            customer_code="C001",
            customer_po="PO-M2-QTY",
            requested_date="2027-01-15",
            lines=[{"part_code": "BEARING-6204-2RS", "quantity": quantity}],
        )
    except ValidationError:
        schema_ok = False

    assert schema_ok is should_pass
    assert ("invalid_quantity" not in parsed.missing_fields) is should_pass


# ---------------------------------------------------------------------------
# D3 — Pagination never routes through named_read
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "query,expected_status,expected_offset",
    [
        ("Show page 2 of orders", None, 200),
        ("List page 2 of orders", None, 200),
        ("Show page 2 of pending orders", "pending", 200),
        ("Show page 3 of cancelled orders", "cancelled", 400),
    ],
)
def test_d3_pagination_routes_to_list_business_records(query, expected_status, expected_offset):
    route = classify(query)
    assert route.path == "direct"
    assert route.intent != "named_read"
    assert route.tool == "list_business_records"
    assert route.arguments["entity"] == "orders"
    assert route.arguments["offset"] == expected_offset
    assert route.arguments.get("status") == expected_status


# ---------------------------------------------------------------------------
# D4 — Partially fulfilled / shipped orders route cleanly to status='partial'
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "query",
    [
        "List partially fulfilled orders",
        "Find partially fulfilled orders",
        "Show partially fulfilled orders",
        "Show partially shipped orders",
        "List partial orders",
    ],
)
def test_d4_partially_fulfilled_orders_route_directly(query):
    route = classify(query)
    assert route.path == "direct"
    assert route.intent != "named_read"
    assert route.tool == "list_business_records"
    assert route.arguments["entity"] == "orders"
    assert route.arguments["status"] == "partial"


# ---------------------------------------------------------------------------
# D5 — Unclear emails, greetings, and policy questions
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "subject,body",
    [
        ("Question", "Hi, can we talk tomorrow?"),
        ("Hello", "Hello there, thanks for your email."),
        ("Quick question", "What time do you close on Friday?"),
        ("Follow up", "Just checking in on this."),
        ("Delivery", "When do you normally make deliveries?"),
        ("Shipping policy", "Do you offer international shipping?"),
        ("Order", "Can you help with something?"),
        ("Re: meeting", "We will deliver the signed NDA tomorrow."),
        ("Thanks", "Thanks for the update on everything."),
    ],
)
def test_d5_unclear_emails_clarify_instead_of_order_lookup_or_planner(subject, body):
    route = classify_email(SimpleNamespace(subject=subject, body=body))
    assert route.path == "clarify"
    assert route.reason == "unclear_email"
    assert route.operation != "customer_order_inquiry"


# ---------------------------------------------------------------------------
# D7 — Critical silent filter/negation/grouping/ranking inversions eliminated
# ---------------------------------------------------------------------------

def test_d7_negated_collections_do_not_invert():
    r1 = classify("List all orders excluding cancelled")
    assert r1.path == "clarify"
    assert r1.tool is None

    r2 = classify("Show customers who have no pending orders")
    assert r2.path == "clarify"
    assert r2.tool is None


def test_d7_top_unfulfilled_value_routes_to_order_portfolio():
    route = classify("Show top 5 customers by unfulfilled value")
    assert route.path == "direct"
    assert route.tool == "order_portfolio"
    assert route.arguments == {"metric": "outstanding_value", "limit": 5}


def test_d7_total_number_grouped_by_status_routes_to_aggregate():
    route = classify("What is the total number of orders by status?")
    assert route.path == "direct"
    assert route.tool == "aggregate_business_records"
    assert route.arguments == {"entity": "orders", "metric": "count", "group_by": "status"}


def test_d7_active_suppliers_preserves_active_flag():
    route = classify("List all active suppliers")
    assert route.path == "direct"
    assert route.tool == "list_business_records"
    assert route.arguments["entity"] == "suppliers"
    assert route.arguments["active"] is True


# ---------------------------------------------------------------------------
# Security — Email ownership covers shipments, PO refs and blocks cross-customer tools
# ---------------------------------------------------------------------------

def test_email_ownership_blocks_foreign_shipment_and_po(test_db):
    def lookup(name, values):
        res = registry.invoke(name, values, READ_ROLE, bind=test_db)
        assert not res.error, res.error
        return res.data

    with Session(test_db) as sql:
        shipment = sql.scalars(select(m.Shipment)).first()
        order = sql.get(m.SalesOrder, shipment.order_id)
        owner = sql.get(m.Customer, order.customer_code)
        other = sql.scalars(
            select(m.Customer).where(m.Customer.code != owner.code)
        ).first()

    # Owner succeeds for both shipment and PO reference
    assert verify_sender_ownership(owner.email, f"Where is {shipment.id}?", lookup) == owner.code
    assert verify_sender_ownership(owner.email, f"Status of {order.customer_po}", lookup) == owner.code

    # Non-owner rejected for shipment and PO reference
    with pytest.raises(EmailOwnershipError, match="shipment_ownership_mismatch"):
        verify_sender_ownership(other.email, f"Where is {shipment.id}?", lookup)
    with pytest.raises(EmailOwnershipError, match="po_ownership_mismatch"):
        verify_sender_ownership(other.email, f"Status of {order.customer_po}", lookup)


def test_email_inquiry_blocks_cross_customer_internal_tools(test_db):
    endpoint = next(
        r.endpoint for r in routes.router(lambda: READ_ROLE, read_bind=test_db).routes
        if r.path == "/agent/email/inquiry"
    )
    with Session(test_db) as sql:
        customer = sql.scalars(select(m.Customer)).first()
        other = sql.scalars(select(m.Customer).where(m.Customer.code != customer.code)).first()

    for subject, body in [
        ("Customer lookup", f"Customer details for {other.name}"),
        ("Customers", "List all customers"),
        ("Suppliers", "List all active suppliers"),
        ("Ranking", "Show top 5 customers by unfulfilled value"),
        ("Aggregation", "What is the total number of orders by status?"),
        ("Production", "List all production orders"),
    ]:
        res = endpoint(routes.EmailInquiry(sender=customer.email, subject=subject, body=body), READ_ROLE)
        assert res["status"] == "clarify"
        assert res["route"] == "identity_verification"
        assert other.code not in res["answer"]


def test_po_preview_does_not_leak_internal_source(test_db, monkeypatch):
    monkeypatch.setenv("OPERATOR_API_KEY", "m2-test-operator-key-at-least-32-chars!")
    monkeypatch.setenv("APPROVAL_SIGNING_SECRET", "m2-test-approval-sign-key-least-32-chars")
    endpoint = next(
        r.endpoint for r in routes.router(lambda: READ_ROLE, read_bind=test_db).routes
        if r.path == "/agent/workflows/po/preview"
    )
    with Session(test_db) as sql:
        customer = sql.scalars(select(m.Customer).where(m.Customer.active)).first()
    src = (
        f"Customer Code: {customer.code}\n"
        "PO Reference: PO-M2-LEAKCHECK\n"
        "Requested Delivery Date: 2027-02-01\n"
        "BEARING-6204-2RS x 1\n"
    )
    res = endpoint(routes.PORequest(source=src, sender=customer.email), READ_ROLE)
    assert res["status"] in {"approval_required", "human_review"}
    assert "_source" not in res
