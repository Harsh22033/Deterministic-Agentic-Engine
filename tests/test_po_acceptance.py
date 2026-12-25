"""Live PO acceptance checks; all database writes target industrial_agent_test."""

import os
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from decimal import Decimal
from threading import Barrier
from time import perf_counter
from uuid import uuid4

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from industrial import models as m
from industrial import registry
from industrial.db import TEST, engine, verify
from industrial.planning import routes
from industrial.planning.audit import Journal
from industrial.schemas import Role

OPERATOR = Role(actor="po-acceptance", permissions={"read", "orders:write", "stock:write"})
READER = Role(actor="po-acceptance-reader", permissions={"read"})


@pytest.fixture
def pg_test():
    if os.getenv("IAE_PG_TEST") != "1":
        pytest.skip("Live acceptance tests run only via bash scripts/phase2.sh test")
    bind = engine(TEST)
    with bind.connect() as conn:
        verify(conn, TEST)
    yield bind


def source(po_ref, first="BEARING-6204-2RS", qty1="20", second="CPL-1297", qty2="10"):
    return (
        f"Customer ID: C020\nPO Reference: {po_ref}\n"
        f"Requested delivery date: 2027-01-10\n"
        f"{first} — {qty1} units\n{second} — {qty2} units\n"
        "Please process this purchase order."
    )


def invoke(name, payload, role=OPERATOR, bind=None):
    return registry.invoke(name, payload, role, bind=bind)


def stock(bind, part):
    result = invoke("check_inventory", {"part_code": part}, READER, bind)
    assert result.data and not result.error, result
    return result.data


def approval_api(monkeypatch, bind):
    original_invoke = registry.invoke
    original_replay = registry.lookup_replay
    test_bind = bind

    def invoke_on_test(name, payload, role, *, bind=None):
        return original_invoke(
            name,
            payload,
            role,
            bind=bind if bind is not None else test_bind,
        )

    def replay_on_test(name, payload, role, *, bind=None):
        return original_replay(
            name,
            payload,
            role,
            bind=bind if bind is not None else test_bind,
        )

    monkeypatch.setattr(
        routes.registry,
        "invoke",
        invoke_on_test,
    )
    monkeypatch.setattr(
        routes.registry,
        "lookup_replay",
        replay_on_test,
    )

    class TestJournal(Journal):
        def __init__(self, run_id, actor, bind=None):
            super().__init__(run_id, actor, bind=bind or test_bind)

    monkeypatch.setattr(routes, "Journal", TestJournal)
    monkeypatch.setattr(routes, "secret", lambda name: "isolated-acceptance-signing-key")
    api = routes.router(lambda: OPERATOR)
    return {route.path: route.endpoint for route in api.routes}


def count(bind, model):
    with Session(bind) as session:
        return session.scalar(select(func.count()).select_from(model))


def test_engine_binding_adapter_accepts_and_preserves_explicit_bind(monkeypatch):
    calls = []

    def original(*args, **kwargs):
        calls.append((args, kwargs))
        return "forwarded"

    monkeypatch.setattr(registry, "invoke", original)
    monkeypatch.setattr(registry, "lookup_replay", original)
    test_bind = object()
    explicit_bind = object()
    approval_api(monkeypatch, test_bind)

    assert registry.invoke("tool", {}, OPERATOR, bind=explicit_bind) == "forwarded"
    assert calls[-1][1]["bind"] is explicit_bind
    assert registry.invoke("tool", {}, OPERATOR) == "forwarded"
    assert calls[-1][1]["bind"] is test_bind
    assert registry.lookup_replay("tool", {}, OPERATOR, bind=explicit_bind) == "forwarded"
    assert calls[-1][1]["bind"] is explicit_bind
    assert registry.lookup_replay("tool", {}, OPERATOR) == "forwarded"
    assert calls[-1][1]["bind"] is test_bind


def test_live_operator_approval_commits_exact_order_and_replays_once(pg_test, monkeypatch):
    handlers = approval_api(monkeypatch, pg_test)
    preview = handlers["/agent/workflows/po/preview"]
    approve = handlers["/agent/workflows/po/approve"]
    customer = invoke("get_customer", {"customer_code": "C020"}, READER, pg_test)
    assert customer.data, customer
    po = "PO-ACCEPT-" + uuid4().hex[:12].upper()
    original = source(po)
    preview_started = perf_counter()
    before_bearing = stock(pg_test, "BEARING-6204-2RS")
    before_coupling = stock(pg_test, "CPL-1297")
    before_orders = count(pg_test, m.SalesOrder)
    before_events = count(pg_test, m.OrderEvent)
    before_movements = count(pg_test, m.Movement)

    # Hamilton must not enter the dynamic planner path.
    monkeypatch.setattr(routes, "run", lambda *a, **k: pytest.fail("LLM planner called"))
    prepared = preview(routes.PORequest(source=original, sender=customer.data.email), role=OPERATOR)
    preview_ms = (perf_counter() - preview_started) * 1000
    assert prepared["status"] == "approval_required", prepared
    assert prepared["path"] == "hamilton"
    assert prepared["payload"]["customer_code"] == "C020"
    assert prepared["payload"]["customer_po"] == po
    assert prepared["payload"]["lines"] == [
        {"part_code": "BEARING-6204-2RS", "quantity": "20"},
        {"part_code": "CPL-1297", "quantity": "10"},
    ]
    assert stock(pg_test, "BEARING-6204-2RS").reserved == before_bearing.reserved
    assert stock(pg_test, "CPL-1297").reserved == before_coupling.reserved
    assert count(pg_test, m.SalesOrder) == before_orders

    approval = routes.POApproval(
        source=original,
        sender=customer.data.email,
        run_id=prepared["request_id"],
        approval_token=prepared["approval_token"],
    )
    approval_started = perf_counter()
    committed = approve(approval, role=OPERATOR)
    approval_ms = (perf_counter() - approval_started) * 1000
    assert committed["status"] == "succeeded", committed
    order_id = committed["result"]["data"]["id"]
    assert count(pg_test, m.SalesOrder) == before_orders + 1
    assert count(pg_test, m.OrderEvent) == before_events + 1
    assert count(pg_test, m.Movement) == before_movements + 2
    assert stock(pg_test, "BEARING-6204-2RS").reserved == before_bearing.reserved + Decimal(20)
    assert stock(pg_test, "CPL-1297").reserved == before_coupling.reserved + Decimal(10)
    with Session(pg_test) as session:
        order_row = session.get(m.SalesOrder, order_id)
        lines = session.scalars(
            select(m.SalesLine).where(m.SalesLine.order_id == order_id).order_by(m.SalesLine.part_code)
        ).all()
        event = session.scalar(select(m.OrderEvent).where(m.OrderEvent.order_id == order_id))
        moves = session.scalars(select(m.Movement).where(m.Movement.order_id == order_id)).all()
        assert order_row.customer_code == "C020" and order_row.customer_po == po
        assert {(x.part_code, x.quantity) for x in lines} == {
            ("BEARING-6204-2RS", Decimal(20)), ("CPL-1297", Decimal(10))
        }
        assert event.kind == "created"
        assert {(x.part_code, x.reserved_delta) for x in moves} == {
            ("BEARING-6204-2RS", Decimal(20)), ("CPL-1297", Decimal(10))
        }

    audit_count = count(pg_test, m.ToolRun)
    replay_started = perf_counter()
    replayed = approve(approval, role=OPERATOR)
    replay_ms = (perf_counter() - replay_started) * 1000
    assert replayed["status"] == "succeeded" and replayed["result"]["replayed"]
    assert replayed["result"]["data"]["id"] == order_id
    assert count(pg_test, m.SalesOrder) == before_orders + 1
    assert count(pg_test, m.OrderEvent) == before_events + 1
    assert count(pg_test, m.Movement) == before_movements + 2
    assert count(pg_test, m.ToolRun) > audit_count

    changed = routes.POApproval(
        source=original.replace("— 20 units", "— 21 units"),
        sender=customer.data.email,
        approval_token=prepared["approval_token"],
    )
    before_rejection = (
        count(pg_test, m.SalesOrder),
        count(pg_test, m.OrderEvent),
        count(pg_test, m.Movement),
    )
    with pytest.raises(routes.HTTPException) as exc:
        approve(changed, role=OPERATOR)
    assert exc.value.status_code == 409
    assert (
        count(pg_test, m.SalesOrder),
        count(pg_test, m.OrderEvent),
        count(pg_test, m.Movement),
    ) == before_rejection
    wrong_sender = routes.POApproval(
        source=original,
        sender="other@example.invalid",
        approval_token=prepared["approval_token"],
    )
    with pytest.raises(routes.HTTPException) as exc:
        approve(wrong_sender, role=OPERATOR)
    assert exc.value.status_code == 409
    assert (
        count(pg_test, m.SalesOrder),
        count(pg_test, m.OrderEvent),
        count(pg_test, m.Movement),
    ) == before_rejection

    current = invoke("get_order_status", {"order_id": order_id}, READER, pg_test)
    assert current.data
    cancelled = invoke(
        "cancel_order",
        {
            "idempotency_key": "cleanup-" + uuid4().hex,
            "customer_code": "C020",
            "order_id": order_id,
            "expected_version": current.data.version,
        },
        OPERATOR,
        pg_test,
    )
    assert cancelled.data, cancelled
    assert stock(pg_test, "BEARING-6204-2RS").reserved == before_bearing.reserved
    assert stock(pg_test, "CPL-1297").reserved == before_coupling.reserved
    assert count(pg_test, m.OrderEvent) == before_events + 2
    assert count(pg_test, m.Movement) == before_movements + 4
    print(
        "PO_ACCEPTANCE_METRICS "
        f"preview_ms={preview_ms:.3f} approval_ms={approval_ms:.3f} "
        f"replay_ms={replay_ms:.3f}"
    )


def test_live_po_previews_reject_bad_inputs_without_writes(pg_test, monkeypatch):
    handlers = approval_api(monkeypatch, pg_test)
    preview = handlers["/agent/workflows/po/preview"]
    customer = invoke("get_customer", {"customer_code": "C020"}, READER, pg_test)
    other = invoke("get_customer", {"customer_code": "C021"}, READER, pg_test)
    assert customer.data and other.data
    baseline = (count(pg_test, m.SalesOrder), count(pg_test, m.Movement), count(pg_test, m.OrderEvent))
    cases = [
        (source("PO-ACCEPT-BADSKU-" + uuid4().hex[:6], "BEARING-6204-2R", "1", "CPL-1297", "1"), customer.data.email),
        (source("PO-ACCEPT-AMBIG-" + uuid4().hex[:6], "BEARING-6204-2RS or BEARING-6204-ZZ", "1", "CPL-1297", "1"), customer.data.email),
        (source("PO-ACCEPT-BADQTY-" + uuid4().hex[:6], "BEARING-6204-2RS", "0", "CPL-1297", "1"), customer.data.email),
        (source("PO-ACCEPT-LOW-" + uuid4().hex[:6], "BEARING-6204-2RS", "999999", "CPL-1297", "1"), customer.data.email),
        (source("PO-ACCEPT-SENDER-" + uuid4().hex[:6]), other.data.email),
    ]
    for content, sender in cases:
        response = preview(routes.PORequest(source=content, sender=sender), role=OPERATOR)
        assert response["status"] == "human_review", response
        assert "approval_token" not in response
    assert (count(pg_test, m.SalesOrder), count(pg_test, m.Movement), count(pg_test, m.OrderEvent)) == baseline


def test_live_duplicate_po_preview_and_read_role_cannot_approve(pg_test, monkeypatch):
    handlers = approval_api(monkeypatch, pg_test)
    preview = handlers["/agent/workflows/po/preview"]
    approve = handlers["/agent/workflows/po/approve"]
    customer = invoke("get_customer", {"customer_code": "C020"}, READER, pg_test)
    assert customer.data
    content = source("PO-ACCEPT-EXIST-" + uuid4().hex[:8])
    payload = {
        "idempotency_key": "setup-" + uuid4().hex,
        "customer_code": "C020",
        "customer_po": "PO-ACCEPT-EXIST-" + uuid4().hex[:8],
        "requested_date": date(2027, 1, 10),
        "lines": [{"part_code": "BEARING-6204-2RS", "quantity": "1"}],
    }
    content = source(payload["customer_po"], "BEARING-6204-2RS", "1", "CPL-1297", "1")
    created = invoke("create_order", payload, OPERATOR, pg_test)
    assert created.data, created
    try:
        duplicate = preview(routes.PORequest(source=content, sender=customer.data.email), role=OPERATOR)
        assert duplicate["status"] == "human_review" and duplicate["reason"] == "duplicate_po_review"
    finally:
        row = created.data
        invoke("cancel_order", {
            "idempotency_key": "cleanup-" + uuid4().hex,
            "customer_code": "C020", "order_id": row.id, "expected_version": row.version,
        }, OPERATOR, pg_test)

    new_source = source("PO-ACCEPT-ROLE-" + uuid4().hex[:8], "BEARING-6204-2RS", "1", "CPL-1297", "1")
    prepared = preview(routes.PORequest(source=new_source, sender=customer.data.email), role=OPERATOR)
    with pytest.raises(routes.HTTPException) as exc:
        approve(
            routes.POApproval(source=new_source, sender=customer.data.email, approval_token=prepared["approval_token"]),
            role=READER,
        )
    assert exc.value.status_code == 403


def test_live_concurrent_approval_is_single_commit(pg_test, monkeypatch):
    handlers = approval_api(monkeypatch, pg_test)
    preview = handlers["/agent/workflows/po/preview"]
    approve = handlers["/agent/workflows/po/approve"]
    customer = invoke("get_customer", {"customer_code": "C020"}, READER, pg_test)
    assert customer.data
    content = source("PO-ACCEPT-RACE-" + uuid4().hex[:8], "BEARING-6204-2RS", "1", "CPL-1297", "1")
    prepared = preview(routes.PORequest(source=content, sender=customer.data.email), role=OPERATOR)
    assert prepared["status"] == "approval_required", prepared
    before = count(pg_test, m.SalesOrder)
    gate = Barrier(2)
    approval = routes.POApproval(source=content, sender=customer.data.email, approval_token=prepared["approval_token"])

    def run(_):
        gate.wait(timeout=10)
        return approve(approval.model_copy(update={"run_id": uuid4()}), role=OPERATOR)

    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(pool.map(run, range(2)))
    assert all(x["status"] == "succeeded" for x in responses), responses
    assert len({x["result"]["data"]["id"] for x in responses}) == 1
    assert count(pg_test, m.SalesOrder) == before + 1
    assert sum(bool(x["result"]["replayed"]) for x in responses) == 1
    row_id = responses[0]["result"]["data"]["id"]
    current = invoke("get_order_status", {"order_id": row_id}, READER, pg_test)
    invoke("cancel_order", {
        "idempotency_key": "cleanup-" + uuid4().hex,
        "customer_code": "C020", "order_id": row_id, "expected_version": current.data.version,
    }, OPERATOR, pg_test)


def test_live_stale_inventory_blocks_approval_and_email_changes_do_not_write(pg_test, monkeypatch):
    handlers = approval_api(monkeypatch, pg_test)
    preview = handlers["/agent/workflows/po/preview"]
    approve = handlers["/agent/workflows/po/approve"]
    email = handlers["/agent/email/inquiry"]
    customer = invoke("get_customer", {"customer_code": "C020"}, READER, pg_test)
    assert customer.data

    available = stock(pg_test, "BEARING-6204-2RS").available
    assert available > 0
    quantity = format(available, "f")
    target_source = source(
        "PO-ACCEPT-STALE-" + uuid4().hex[:8],
        "BEARING-6204-2RS",
        quantity,
        "CPL-1297",
        "1",
    )
    prepared = preview(
        routes.PORequest(source=target_source, sender=customer.data.email), role=OPERATOR
    )
    assert prepared["status"] == "approval_required", prepared
    competitor = invoke(
        "create_order",
        {
            "idempotency_key": "stale-" + uuid4().hex,
            "customer_code": "C020",
            "customer_po": "PO-ACCEPT-COMP-" + uuid4().hex[:8],
            "requested_date": date(2027, 1, 10),
            "lines": [{"part_code": "BEARING-6204-2RS", "quantity": quantity}],
        },
        OPERATOR,
        pg_test,
    )
    assert competitor.data, competitor
    before_target = count(pg_test, m.SalesOrder)
    stale = approve(
        routes.POApproval(
            source=target_source,
            sender=customer.data.email,
            approval_token=prepared["approval_token"],
        ),
        role=OPERATOR,
    )
    assert stale["status"] == "human_review" and stale["reason"] == "insufficient_inventory"
    assert count(pg_test, m.SalesOrder) == before_target

    competitor_status = invoke(
        "get_order_status", {"order_id": competitor.data.id}, READER, pg_test
    )
    invoke(
        "cancel_order",
        {
            "idempotency_key": "cleanup-" + uuid4().hex,
            "customer_code": "C020",
            "order_id": competitor.data.id,
            "expected_version": competitor_status.data.version,
        },
        OPERATOR,
        pg_test,
    )

    # These are incoming simulated messages, not authenticated external email.
    test_order = invoke(
        "create_order",
        {
            "idempotency_key": "email-" + uuid4().hex,
            "customer_code": "C020",
            "customer_po": "PO-ACCEPT-EMAIL-" + uuid4().hex[:8],
            "requested_date": date(2027, 1, 10),
            "lines": [{"part_code": "BEARING-6204-2RS", "quantity": "1"}],
        },
        OPERATOR,
        pg_test,
    )
    assert test_order.data
    baseline = (
        count(pg_test, m.SalesOrder),
        count(pg_test, m.Movement),
        count(pg_test, m.OrderEvent),
    )
    for body in (
        f"Please cancel my order {test_order.data.id}.",
        f"Please amend order {test_order.data.id} to increase the quantity.",
    ):
        response = email(
            routes.EmailInquiry(
                sender=customer.data.email,
                subject="Order request",
                body=body,
            ),
            role=OPERATOR,
        )
        assert response["status"] in {"approval_required", "human_review", "clarify"}
        assert (
            count(pg_test, m.SalesOrder),
            count(pg_test, m.Movement),
            count(pg_test, m.OrderEvent),
        ) == baseline
    status = invoke("get_order_status", {"order_id": test_order.data.id}, READER, pg_test)
    assert status.data.status not in {"cancelled", "amended"}
    invoke(
        "cancel_order",
        {
            "idempotency_key": "cleanup-" + uuid4().hex,
            "customer_code": "C020",
            "order_id": test_order.data.id,
            "expected_version": status.data.version,
        },
        OPERATOR,
        pg_test,
    )
