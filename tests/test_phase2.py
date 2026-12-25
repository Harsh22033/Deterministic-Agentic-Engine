"""Fast isolated tests. SQLite is a test fixture only, never an application target."""

import os
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from decimal import Decimal
from threading import Barrier
from uuid import uuid4

import pytest
from pydantic import ValidationError
from sqlalchemy import create_engine, event, exists, func, select, text
from sqlalchemy.exc import DBAPIError, OperationalError
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from industrial import models as m
from industrial import registry
from industrial import schemas as s
from industrial.db import TEST, engine, verify
from industrial.registry import TOOLS, invoke
from industrial.seed import generate, seed
from industrial.verify import reconcile

ROLE = s.Role(actor="integration", permissions={"read", "orders:write", "stock:write"})
DUE = (date.today() + timedelta(days=30)).isoformat()
SKU = "BEARING-6204-2RS"
WH = m.DEFAULT_WAREHOUSE_CODE


def order(**values):
    return dict(
        {
            "idempotency_key": str(uuid4()),
            "customer_code": "C001",
            "customer_po": "TEST-" + uuid4().hex,
            "requested_date": DUE,
            "lines": [{"part_code": SKU, "quantity": "1"}],
        },
        **values,
    )


def change(row, **values):
    return dict(
        {
            "idempotency_key": str(uuid4()),
            "customer_code": row.customer_code,
            "order_id": row.id,
            "expected_version": row.version,
        },
        **values,
    )


def limited_stock_fixture(bind, quantity=Decimal(1)):
    """Insert a unique test part with exactly matching opening ledger stock."""
    code = "TST-RACE-" + uuid4().hex[:16].upper()
    fixture_bind = engine(TEST, migrate=True) if bind.dialect.name == "postgresql" else bind
    with Session(fixture_bind) as session, session.begin():
        supplier = session.scalar(select(m.Supplier.code).order_by(m.Supplier.code).limit(1))
        assert supplier
        session.add(
            m.Part(
                code=code,
                name="Isolated concurrency fixture",
                category="test-fixture",
                supplier_code=supplier,
                unit_price=Decimal("1.00"),
                lead_days=1,
                active=True,
            )
        )
        session.flush()
        session.add(
            m.Inventory(
                warehouse_code=WH,
                part_code=code,
                on_hand=quantity,
                reserved=Decimal(0),
            )
        )
        session.add(
            m.Movement(
                warehouse_code=WH,
                part_code=code,
                kind="test_fixture_opening",
                hand_delta=quantity,
                reserved_delta=Decimal(0),
            )
        )
    return code


@pytest.fixture(scope="module")
def template():
    bind = create_engine("sqlite://")
    with bind.begin() as conn:
        conn.exec_driver_sql("PRAGMA foreign_keys=ON")
        m.Base.metadata.create_all(conn)
        assert seed(conn)
        assert not seed(conn)
        reconcile(conn)
    yield bind
    bind.dispose()


@pytest.fixture
def db(template):
    bind = create_engine(
        "sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False}
    )

    @event.listens_for(bind, "connect")
    def enforce(conn, _):
        conn.execute("PRAGMA foreign_keys=ON")

    with template.connect() as original, bind.connect() as copy:
        original.connection.driver_connection.backup(copy.connection.driver_connection)
    yield bind
    with bind.connect() as conn:
        reconcile(conn)
    bind.dispose()


@pytest.fixture
def call(db):
    return lambda name, req: invoke(name, req, ROLE, bind=db)


def test_seed():
    first, second = generate(), generate()
    assert first == second
    assert [
        len(first[k])
        for k in (
            "customers",
            "suppliers",
            "warehouses",
            "parts",
            "inventory",
            "sales_orders",
            "sales_order_lines",
            "purchase_orders",
            "purchase_order_lines",
            "shipments",
            "production_orders",
        )
    ] == [100, 30, 1, 500, 500, 500, 2000, 300, 900, 400, 180]
    assert any(r["status"] == "amended" for r in first["purchase_orders"])
    assert any(r["status"] == "delayed" for r in first["shipments"])
    assert {r["status"] for r in first["production_orders"]} == {
        "planned", "in_progress", "completed", "on_hold", "cancelled"
    }


def test_registry_and_reads(call):
    cases = {
        "get_customer": {"customer_code": "C001"},
        "search_customers": {"query": "Delta"},
        "get_part": {"part_code": SKU},
        "search_parts": {"query": "BEARING-6204"},
        "check_inventory": {"part_code": SKU},
        "get_order_status": {"order_id": "SO-0221"},
        "get_customer_orders": {"customer_code": "C001"},
        "get_order_lines": {"order_id": "SO-0221"},
        "get_delivery_date": {"order_id": "SO-0221"},
        "get_shipment_status": {"shipment_id": "SHIP-0222"},
        "get_supplier_details": {"supplier_code": "S001"},
        "check_pending_purchase_orders": {},
        "check_part_availability": {
            "part_code": SKU,
            "quantity": "2",
        },
        "check_order_fulfilment": {"order_id": "SO-0221"},
        "check_order_inventory_sufficiency": {"order_id": "SO-0221"},
        "list_business_records": {"entity": "customers", "limit": 25, "offset": 0},
        "aggregate_business_records": {"entity": "customers", "metric": "count"},
        "get_customer_order_fulfilment": {"customer_code": "C001", "status": "pending"},
        "list_production_orders": {"limit": 50, "offset": 0},
        "filter_production_orders": {"status": "in_progress", "limit": 50, "offset": 0},
        "count_production_orders": {"status": "pending"},
        "search_production_orders": {"query": "PROD-0001"},
        "resolve_po_party": {"po_reference":"PO-0281","namespace":"either","target":"customer"},
        "resolve_master_name": {"domain":"customers","name":"Delta Steel Works"},
        "order_portfolio": {"metric":"outstanding_value","limit":5},
        "query_relational": {"source_entity": "warehouses"},
    }
    assert set(cases) == {n for n, t in TOOLS.items() if not t.write}
    assert len(TOOLS) == 31
    assert "warehouse_code" not in s.AvailabilityRequest.model_fields
    assert "warehouse_code" not in s.CreateOrder.model_fields
    assert "warehouse_code" not in s.RecordQuery.model_fields
    for tool in TOOLS.values():
        definition = tool.describe()
        assert all(
            definition[k]
            for k in [
                "description",
                "input",
                "output",
                "retry",
                "permissions",
                "timeout_ms",
            ]
        )
    results = {n: call(n, r).data for n, r in cases.items()}
    assert all(results.values()), results
    assert results["get_customer"].name == "Delta Steel Works"
    assert results["get_part"].code == SKU
    assert results["get_order_status"].status == "partial"
    assert results["get_shipment_status"].status == "delayed"
    assert results["check_inventory"].available == 1
    assert not results["check_part_availability"].enough
    assert len(results["get_order_lines"]) == 4


    assert {r.code for r in results["search_parts"]} == {
        SKU,
        "BEARING-6204",
        "BEARING-6204-ZZ",
    }
    assert all(
        p.status in ("pending", "amended")
        for p in results["check_pending_purchase_orders"]
    )
    assert results["check_order_fulfilment"].fully_allocated
    assert results["get_customer_order_fulfilment"].customer_code == "C001"
    assert results["list_production_orders"].total == 180
    assert results["filter_production_orders"].total == 50
    assert results["count_production_orders"].total == 125
    assert results["search_production_orders"][0].id == "PROD-0001"
    assert call("count_production_orders", {"status": "completed"}).data.total == 35
    assert call("count_production_orders", {"delayed_only": True}).data.total >= 10
    assert all(r.order.status in {"open", "reserved"} for r in results["get_customer_order_fulfilment"].records)


def test_customer_search_can_resolve_exact_master_email(call):
    result = call("search_customers", s.Search(query="orders1@customer.example", limit=20))
    assert result.error is None
    matches = [
        customer for customer in result.data
        if customer.email.casefold() == "orders1@customer.example"
    ]
    assert len(matches) == 1
    assert matches[0].code == "C001"


def test_collection_read_composes_status_date_numeric_sort_and_exact_filters(call):
    cancelled = call(
        "list_business_records",
        {
            "entity": "orders",
            "status": "cancelled",
            "date_from": "2026-01-01",
            "date_to": "2027-01-01",
            "date_field": "requested",
            "sort_by": "date",
            "descending": True,
            "limit": 25,
            "offset": 0,
        },
    ).data
    assert cancelled.total == 50
    assert all(row["status"] == "cancelled" for row in cancelled.records)
    stock = call(
        "list_business_records",
        {
            "entity": "inventory",
            "quantity_field": "available",
            "quantity_operator": "lt",
            "quantity_value": "5",
            "sort_by": "quantity",
            "descending": True,
            "limit": 20,
            "offset": 0,
        },
    ).data
    assert all(
        Decimal(row["on_hand"]) - Decimal(row["reserved"]) < 5
        for row in stock.records
    )
    assert call(
        "list_business_records",
        {"entity": "orders", "order_id": "SO-0450", "limit": 10, "offset": 0},
    ).data.total == 1
    grouped = call(
        "aggregate_business_records",
        {"entity": "inventory", "metric": "on_hand", "group_by": "category"},
    ).data
    assert grouped.groups and sum(row.value for row in grouped.groups) > 0


@pytest.mark.parametrize(
    "code",
    [
        "BEARING-6204-2R",
        "bearing-6204-2rs",
        "BEARING6204",
        "BEARING-6204 ",
        "BEARING-6204/ZZ",
    ],
)
def test_no_substitution(call, code):
    error = call(
        "create_order", order(lines=[{"part_code": code, "quantity": 1}])
    ).error
    assert error.human_review and not error.retryable


@pytest.mark.parametrize("value", [0, -1, "0.0001", "nan", True, 1.1, "1000000000000"])
def test_quantities(value):
    with pytest.raises(ValidationError):
        s.Line(part_code=SKU, quantity=value)


def test_fail_closed(call, db):
    assert call("exec", {}).error.code == "unknown_tool"
    payload = order()
    payload["lines"] *= 2
    assert call("create_order", payload).error.human_review
    assert call("create_order", order(customer_code="UNKNOWN")).error.human_review
    assert (
        call("create_order", order(requested_date="2000-01-01")).error.code
        == "invalid_date"
    )
    assert (
        invoke(
            "create_order",
            order(),
            s.Role(actor="reader", permissions={"read"}),
            bind=db,
        ).error.code
        == "forbidden"
    )


def test_creation_retry_and_release(call, db):
    payload = order()
    result = call("create_order", payload)
    assert result.data.version == 1
    replay = call("create_order", payload)
    assert replay.replayed and replay.data == result.data
    assert (
        call("create_order", dict(payload, customer_po="CHANGED")).error.code
        == "idempotency_conflict"
    )
    assert (
        call("create_order", dict(payload, idempotency_key=str(uuid4()))).error.code
        == "duplicate_po"
    )
    assert call("create_order", order()).error.code == "insufficient_stock"
    row = call("release_inventory", change(result.data)).data
    assert row.status == "open"
    command = change(row)
    reserved = call("reserve_inventory", command).data
    assert call("reserve_inventory", command).replayed
    cancelled = call("cancel_order", change(reserved)).data
    assert cancelled.version == 4 and cancelled.status == "cancelled"
    assert call("cancel_order", change(cancelled)).error.code == "invalid_transition"
    assert (
        call("check_inventory", {"part_code": SKU}).data.available
        == 1
    )
    with db.connect() as conn:
        for cls in (m.OrderEvent, m.Movement):
            assert (
                conn.scalar(
                    select(func.count())
                    .select_from(cls)
                    .where(cls.order_id == cancelled.id)
                )
                == 4
            )
        assert conn.scalar(select(func.count()).select_from(m.Idempotency)) == 4
        assert (
            conn.scalar(
                select(func.count())
                .select_from(m.ToolRun)
                .where(m.ToolRun.status == "failed")
            )
            >= 4
        )


def test_email_and_rollback(call, db):
    email = {
        "message_id": "mail-1",
        "subject": "New order",
        "body": "Order",
        "sender": {"address": "orders1@customer.example"},
    }
    bad = order(
        email=email,
        lines=[
            {"part_code": "BEARING-6204", "quantity": "1"},
            {"part_code": SKU, "quantity": "2"},
        ],
    )
    assert call("create_order", bad).error.code == "insufficient_stock"
    with db.connect() as conn:
        assert (
            conn.scalar(
                select(m.IncomingEmail.message_id).where(
                    m.IncomingEmail.message_id == "mail-1"
                )
            )
            is None
        )
        assert (
            conn.scalar(
                select(m.SalesOrder.id).where(
                    m.SalesOrder.customer_po == bad["customer_po"]
                )
            )
            is None
        )
    good = dict(bad, lines=[{"part_code": SKU, "quantity": 1}])
    assert call("create_order", good).data
    assert call("create_order", order(email=email)).error.code == "duplicate_email"
    assert (
        call("create_order", order(email=email, customer_code="C002")).error.code
        == "customer_mismatch"
    )


def test_amend_and_version(call):
    current = call("create_order", order()).data
    assert (
        call("cancel_order", change(current, customer_code="C002")).error.code
        == "order_mismatch"
    )
    bad = change(current, lines=[{"part_code": SKU, "quantity": 2}], requested_date=DUE)
    assert call("amend_order", bad).error.code == "insufficient_stock"
    amended = call(
        "amend_order",
        change(
            current,
            requested_date=DUE,
            lines=[{"part_code": "BEARING-6204-ZZ", "quantity": "1.125"}],
        ),
    ).data
    assert amended.version == 2
    assert call("cancel_order", change(current)).error.code == "version_conflict"
    lines = call("get_order_lines", {"order_id": current.id}).data
    assert len(lines) == 1 and lines[0].quantity == Decimal("1.125")
    assert (
        call("check_inventory", {"part_code": SKU}).data.available
        == 1
    )


@pytest.mark.parametrize("oid", ["SO-0001", "SO-0221", "SO-0401"])
def test_invalid_status(call, oid):
    record = call("get_order_status", {"order_id": oid}).data
    assert call("cancel_order", change(record)).error.code == "invalid_transition"


def test_retry_rolls_back_single_attempt(call, monkeypatch):
    original = registry._execute
    calls = []

    def fail_once(*args):
        value = original(*args)
        calls.append(value)
        if len(calls) == 1:
            raise OperationalError(None, None, Exception(), connection_invalidated=True)
        return value

    monkeypatch.setattr(registry, "_execute", fail_once)
    assert call("create_order", order()).data.version == 1
    assert len(calls) == 2


@pytest.mark.asyncio
async def test_api(db, monkeypatch):
    import asyncio

    from httpx import ASGITransport, AsyncClient

    from industrial import api

    monkeypatch.setattr(registry, "engine", lambda: db)
    monkeypatch.setattr(api, "secret", lambda name: name * 4)

    # In restricted WSL an event loop may not receive a thread's socketpair wakeup.
    async def request(method, path, **kwargs):
        task = asyncio.create_task(client.request(method, path, **kwargs))
        async with asyncio.timeout(20):
            while not task.done():
                await asyncio.sleep(0.01)
        return task.result()

    async with AsyncClient(
        transport=ASGITransport(app=api.app), base_url="http://test"
    ) as client:
        assert (await request("GET", "/health")).status_code == 200
        assert (await request("GET", "/tools")).status_code == 401
        client.headers["X-API-Key"] = "READER_API_KEY" * 4
        assert len((await request("GET", "/tools")).json()) == 26
        assert (await request("POST", "/orders", json=order())).status_code == 403
        client.headers["X-API-Key"] = "OPERATOR_API_KEY" * 4
        assert len((await request("GET", "/tools")).json()) == 31
        invalid = await request("POST", "/orders", json={"unexpected": "private-body"})
        assert invalid.status_code == 422 and "private-body" not in invalid.text
        payload = order()
        assert (await request("POST", "/orders", json=payload)).status_code == 200
        assert (await request("POST", "/orders", json=payload)).json()["replayed"]


@pytest.fixture
def postgres():
    if os.getenv("IAE_PG_TEST") != "1":
        pytest.skip(
            "Dedicated live PostgreSQL test requires bash scripts/phase2.sh test"
        )
    bind = engine(TEST)
    with bind.connect() as conn:
        verify(conn, TEST)
    yield bind
    with bind.connect() as conn:
        reconcile(conn)


def test_competing_writers_file_fixture(template, tmp_path):
    # Real concurrent transactions in a private test file, distinct from PostgreSQL row-lock coverage.
    bind = create_engine(
        "sqlite:///" + str(tmp_path / "competition.sqlite"),
        connect_args={"check_same_thread": False},
    )
    with template.connect() as original, bind.connect() as copy:
        original.connection.driver_connection.backup(copy.connection.driver_connection)
    try:
        compete(bind, limited_stock_fixture(bind))
        with bind.connect() as conn:
            reconcile(conn)
    finally:
        bind.dispose()


def test_concurrent_reservations(postgres):
    compete(postgres, limited_stock_fixture(postgres))


def compete(postgres, part_code):
    """Two independent connections compete for the fixture's only free unit."""
    starting = invoke("check_inventory", {"part_code": part_code}, ROLE, bind=postgres)
    assert starting.data and starting.data.on_hand == Decimal("1.000")
    assert starting.data.reserved == Decimal(0)
    assert starting.data.available == Decimal("1.000")
    barrier = Barrier(2)

    def run(payload):
        barrier.wait(timeout=10)
        return invoke("create_order", payload, ROLE, bind=postgres)

    with ThreadPoolExecutor(max_workers=2) as pool:
        requests = [
            order(lines=[{"part_code": part_code, "quantity": "1"}]),
            order(lines=[{"part_code": part_code, "quantity": "1"}]),
        ]
        results = list(pool.map(run, requests))
    winners = [r.data for r in results if r.data]
    try:
        assert len(winners) == 1, results
        assert [r.error.code for r in results if r.error] == ["insufficient_stock"]
    finally:
        for row in winners:
            assert invoke("cancel_order", change(row), ROLE, bind=postgres).data
    balance = invoke("check_inventory", {"part_code": part_code}, ROLE, bind=postgres)
    assert balance.data and balance.data.available == Decimal("1.000")
    with postgres.connect() as conn:
        reconcile(conn)


def test_postgres_replay_amendment_and_rollback(postgres):
    def execute(name, request):
        return invoke(name, request, ROLE, bind=postgres)

    original_part = limited_stock_fixture(postgres)
    replacement_part = limited_stock_fixture(postgres)
    for part_code in (original_part, replacement_part):
        starting = execute("check_inventory", {"part_code": part_code})
        assert starting.data and starting.data.available == Decimal("1.000")
    payload = order(lines=[{"part_code": original_part, "quantity": "1"}])
    with ThreadPoolExecutor(max_workers=2) as pool:
        pair = list(pool.map(lambda _: execute("create_order", payload), range(2)))
    current = next(r.data for r in pair if r.data)
    try:
        assert pair[0].data == pair[1].data and sum(r.replayed for r in pair) == 1
        checked_tables = (
            m.SalesOrder,
            m.SalesLine,
            m.Reservation,
            m.OrderEvent,
            m.Movement,
        )

        def table_counts():
            with Session(postgres) as session:
                return {
                    model: session.scalar(select(func.count()).select_from(model))
                    for model in checked_tables
                }

        before_failed_write = table_counts()
        blocked = execute(
            "create_order",
            order(lines=[{"part_code": original_part, "quantity": "1"}]),
        )
        assert blocked.error and blocked.error.code == "insufficient_stock"
        assert table_counts() == before_failed_write
        stock = execute("check_inventory", {"part_code": original_part})
        assert stock.data and stock.data.on_hand == Decimal("1.000")
        assert stock.data.reserved == Decimal("1.000")
        amendment = change(
            current,
            lines=[{"part_code": replacement_part, "quantity": "1"}],
            requested_date=DUE,
        )
        result = execute("amend_order", amendment)
        assert result.data, result
        current = result.data
        assert execute("amend_order", amendment).replayed
    finally:
        assert execute("cancel_order", change(current)).data
    for part_code in (original_part, replacement_part):
        balance = execute("check_inventory", {"part_code": part_code})
        assert balance.data and balance.data.available == Decimal("1.000")
    with postgres.connect() as conn:
        reconcile(conn)


def test_postgres_ledger_immutable(postgres):
    for table in ["order_events", "inventory_movements"]:
        with pytest.raises(DBAPIError) as exc, postgres.begin() as conn:
            conn.execute(text(f"DELETE FROM {table} WHERE false"))
        assert exc.value.orig.sqlstate in ("42501", "23514")


def test_review_context_contains_only_validated_identifiers(db, call):
    rejected = call("create_order", order(customer_code="NO-SUCH-CUSTOMER"))
    assert rejected.error.human_review
    with db.connect() as conn:
        context = conn.scalar(
            select(m.ToolRun.review_context).where(
                m.ToolRun.id == rejected.execution_id
            )
        )
        assert context["customer_code"] == "NO-SUCH-CUSTOMER"
        assert "email" not in context and "idempotency_key" not in context


def test_concurrent_explicit_reservations(postgres):
    opened = []
    part_code = limited_stock_fixture(postgres)

    def send(name, request):
        result = invoke(name, request, ROLE, bind=postgres)
        assert result.data, result
        return result.data

    starting = send("check_inventory", {"part_code": part_code})
    assert starting.on_hand == Decimal("1.000")
    assert starting.reserved == Decimal(0)
    assert starting.available == Decimal("1.000")

    try:
        for _ in range(2):
            row = send(
                "create_order",
                order(lines=[{"part_code": part_code, "quantity": "1"}]),
            )
            opened.append(send("release_inventory", change(row)))
        barrier = Barrier(2)

        def reserve(row):
            barrier.wait(timeout=10)
            return invoke("reserve_inventory", change(row), ROLE, bind=postgres)

        with ThreadPoolExecutor(max_workers=2) as pool:
            pair = list(pool.map(reserve, opened))
        assert sum(bool(r.data) for r in pair) == 1
        assert [r.error.code for r in pair if r.error] == ["insufficient_stock"]
    finally:
        for row in opened:
            current = send("get_order_status", {"order_id": row.id})
            send("cancel_order", change(current))
    balance = send("check_inventory", {"part_code": part_code})
    assert balance.available == Decimal("1.000")
    with postgres.connect() as conn:
        reconcile(conn)


def test_paginated_business_record_tool(db):
    first = invoke(
        "list_business_records",
        {"entity": "customers", "limit": 7, "offset": 0},
        ROLE,
        bind=db,
    )
    second = invoke(
        "list_business_records",
        {"entity": "customers", "limit": 7, "offset": 7},
        ROLE,
        bind=db,
    )
    assert not first.error and first.data.total == 100
    assert len(first.data.records) == len(second.data.records) == 7
    assert first.data.records[0]["code"] != second.data.records[0]["code"]


def test_list_record_filters_and_counts(db):
    pending = invoke(
        "list_business_records",
        {"entity": "orders", "status": "pending", "limit": 200},
        ROLE,
        bind=db,
    )
    delayed = invoke(
        "list_business_records",
        {"entity": "shipments", "delayed_only": True},
        ROLE,
        bind=db,
    )
    empty = invoke(
        "list_business_records",
        {
            "entity": "inventory",
            "part_code": "NO-SUCH-PART-123",
        },
        ROLE,
        bind=db,
    )
    assert not pending.error and pending.data.total > 0
    assert all(row["status"] in {"open", "reserved"} for row in pending.data.records)
    assert not delayed.error and all(
        row["status"] == "delayed" for row in delayed.data.records
    )
    assert not empty.error and empty.data.total == 0 and empty.data.records == ()


def test_inventory_numeric_filter_runs_before_count_and_pagination(db):
    broad = invoke(
        "list_business_records",
        {"entity": "inventory", "limit": 200, "offset": 0},
        ROLE,
        bind=db,
    )
    filtered = invoke(
        "list_business_records",
        {
            "entity": "inventory",
            "quantity_field": "available",
            "quantity_operator": "lt",
            "quantity_value": 20,
            "limit": 7,
            "offset": 0,
        },
        ROLE,
        bind=db,
    )
    assert not broad.error and broad.data.total == 500
    assert not filtered.error
    assert filtered.data.total < broad.data.total
    assert len(filtered.data.records) <= 7
    assert all(Decimal(row["available"]) < Decimal(20) for row in filtered.data.records)
    sorted_rows = invoke(
        "list_business_records",
        {
            "entity": "inventory",
            "sort_by": "quantity",
            "sort_quantity_field": "available",
            "limit": 10,
            "offset": 0,
        },
        ROLE,
        bind=db,
    )
    assert not sorted_rows.error
    values = [Decimal(row["available"]) for row in sorted_rows.data.records]
    assert values == sorted(values)


def test_default_inventory_location_is_the_only_seeded_operational_location(db):
    with db.connect() as conn:
        active = conn.scalars(
            select(m.Warehouse.code).where(m.Warehouse.active)
        ).all()
        inventory = conn.scalars(select(m.Inventory.warehouse_code)).all()
    assert active == [m.DEFAULT_WAREHOUSE_CODE]
    assert set(inventory) == {m.DEFAULT_WAREHOUSE_CODE}
    stock = invoke("check_inventory", {"part_code": SKU}, ROLE, bind=db)
    assert not stock.error and stock.data.available == Decimal("1.000")


def test_aggregation_tool_counts_and_groups(db):
    totals = invoke(
        "aggregate_business_records", {"entity": "customers"}, ROLE, bind=db
    )
    grouped = invoke(
        "aggregate_business_records",
        {"entity": "orders", "group_by": "status"},
        ROLE,
        bind=db,
    )
    stock = invoke(
        "aggregate_business_records",
        {"entity": "inventory", "metric": "available"},
        ROLE,
        bind=db,
    )
    assert not totals.error and totals.data.groups[0].value == 100
    assert not grouped.error and sum(row.value for row in grouped.data.groups) == 500
    assert not stock.error and len(stock.data.groups) == 1


def test_order_inventory_sufficiency_is_set_based_and_reports_current_shortages(db):
    result = invoke(
        "check_order_inventory_sufficiency",
        {"order_id": "SO-0221"},
        ROLE,
        bind=db,
    )
    assert not result.error
    report = result.data
    assert report.assessment_scope == "single_order_current_snapshot"
    lines = invoke("get_order_lines", {"order_id": "SO-0221"}, ROLE, bind=db)
    assert not lines.error and len(report.lines) == len(lines.data)
    assert report.assessment == "current_inventory"
    for line in report.lines:
        source = next(item for item in lines.data if item.part_code == line.part_code)
        assert line.ordered == source.quantity
        assert line.shipped == source.shipped
        assert line.outstanding == max(Decimal(0), source.quantity - source.shipped)
        assert line.supply_for_order == line.available + line.reserved_for_order
        assert line.shortage == max(Decimal(0), line.outstanding - line.supply_for_order)
        assert line.sufficient is (line.shortage == 0)
    assert report.sufficient is all(line.sufficient for line in report.lines)


def test_customer_order_listing_applies_pending_filter_before_collection_mapping(db):
    result = invoke(
        "get_customer_orders",
        {"customer_code": "C001", "status": "pending"},
        ROLE,
        bind=db,
    )
    assert not result.error
    assert all(order.customer_code == "C001" for order in result.data)
    assert all(order.status in {"open", "reserved"} for order in result.data)


def test_batch_sufficiency_matches_equivalent_per_line_read_workload(db):
    with Session(db) as session:
        no_active_reservation = ~exists(
            select(m.Reservation.order_id).where(
                m.Reservation.order_id == m.SalesOrder.id,
                m.Reservation.status == "active",
            )
        )
        order_id = session.scalar(
            select(m.SalesOrder.id)
            .where(m.SalesOrder.status.in_(("open", "partial")), no_active_reservation)
            .order_by(m.SalesOrder.id)
            .limit(1)
        )
    assert order_id
    batch = invoke(
        "check_order_inventory_sufficiency", {"order_id": order_id}, ROLE, bind=db
    )
    source = invoke("get_order_lines", {"order_id": order_id}, ROLE, bind=db)
    assert not batch.error and not source.error
    fanout = {}
    for line in source.data:
        outstanding = line.quantity - line.shipped
        if outstanding <= 0:
            continue
        checked = invoke(
            "check_part_availability",
            {"part_code": line.part_code, "quantity": str(outstanding)},
            ROLE,
            bind=db,
        )
        assert not checked.error
        fanout[line.part_code] = checked.data.enough
    assert fanout == {
        line.part_code: line.sufficient
        for line in batch.data.lines
        if line.outstanding > 0
    }


def test_order_inventory_sufficiency_does_not_infer_past_shortages_for_finished_orders(db):
    with Session(db) as session:
        completed = session.scalar(
            select(m.SalesOrder.id).where(m.SalesOrder.status == "fulfilled").limit(1)
        )
        cancelled = session.scalar(
            select(m.SalesOrder.id).where(m.SalesOrder.status == "cancelled").limit(1)
        )
    assert completed and cancelled
    fulfilled_report = invoke(
        "check_order_inventory_sufficiency", {"order_id": completed}, ROLE, bind=db
    )
    cancelled_report = invoke(
        "check_order_inventory_sufficiency", {"order_id": cancelled}, ROLE, bind=db
    )
    assert not fulfilled_report.error and not cancelled_report.error
    assert fulfilled_report.data.assessment == "already_fulfilled"
    assert fulfilled_report.data.sufficient is None
    assert all(line.outstanding == 0 and line.sufficient is None for line in fulfilled_report.data.lines)
    assert cancelled_report.data.assessment == "cancelled"
    assert cancelled_report.data.sufficient is None
    assert all(line.outstanding == 0 and line.sufficient is None for line in cancelled_report.data.lines)
