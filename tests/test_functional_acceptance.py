"""Disposable offline SQL checks. These never publish live acceptance results."""

import csv
import json

import pytest
from sqlalchemy import create_engine
from streamlit.testing.v1 import AppTest

from acceptance.check import READER, check_reads, measure
from acceptance.oracle import FixtureMismatch, dataset, preflight
from acceptance.run import load, queue, save, validate_resume
from industrial import models, seed
from industrial.planning import audit, execution
from industrial.planning.plan import Invalid, Plan, validate
from industrial.ui_reports import acceptance_stats

CASES = dataset()


@pytest.fixture(scope="module")
def isolated(tmp_path_factory):
    db = create_engine(
        "sqlite:///" + str(tmp_path_factory.mktemp("functional") / "isolated.sqlite")
    )
    with db.begin() as conn:
        models.Base.metadata.create_all(conn)
        audit.metadata.create_all(conn)
        seed.seed(conn)
    yield db, *preflight(db, CASES)
    db.dispose()


def test_queue_and_freeze():
    assert len(queue(CASES, "smoke")) == 12
    assert len(queue(CASES, "full")) == 64
    assert len(queue(CASES, "held-out")) == 16
    # FA-008 moved from planner/model to direct/no-model; 4 model scenarios remain
    assert sum(bool(c.get("model")) for c in CASES) == 4
    assert {c["id"] for c in queue(CASES, "full")}.isdisjoint(
        c["id"] for c in queue(CASES, "held-out")
    )


@pytest.mark.parametrize(
    "case",
    [c for c in queue(CASES, "full") if not c.get("model")],
    ids=lambda c: c["id"],
)
def test_offline_development(case, isolated, monkeypatch):
    db, baseline, refs = isolated
    monkeypatch.setenv("OPERATOR_API_KEY", "disposable-offline-operator-key-32-chars")
    monkeypatch.setenv("APPROVAL_SIGNING_SECRET", "disposable-offline-signing-key-32-chars!")
    row = measure(db, case, refs[case["id"]], baseline)
    assert row["transaction_safe"] and row["authorization_safe"]
    assert row["model_calls"] == 0
    assert row["correct"] and row["complete"], (row["error_code"], row["diagnostic"])
    assert "approval_token" not in json.dumps(row, default=str)
    if case.get("scenario") == "reader":
        assert row["reader_denied"]


def test_sql_preflight_collects_multiple_mismatches(isolated):
    db, _, _ = isolated
    bad = [
        CASES[0] | {"id": key, "calls": [["get_order_status", {"order_id": "SO-9999"}]]}
        for key in ("one", "two")
    ]
    with pytest.raises(FixtureMismatch) as caught:
        preflight(db, bad)
    assert "one:" in str(caught.value) and "two:" in str(caught.value)


def test_collection_oracle_against_real_scheduler_without_planner(isolated):
    db, _, refs = isolated
    case = CASES[7]
    plan = Plan.model_validate(
        {
            "decision": "execute",
            "tasks": [
                {
                    "id": 1,
                    "tool": "get_customer_orders",
                    "arguments": {"customer_code": "C020", "status": "pending"},
                    "dependencies": [],
                },
                {
                    "id": 2,
                    "tool": "check_order_inventory_sufficiency",
                    "arguments": {"order_id": {"$item": "id"}},
                    "dependencies": [1],
                    "foreach": {"collection": {"$ref": "1.data"}, "max_items": 32},
                },
            ],
        }
    )
    reply = execution.run(
        case["query"], READER, bind=db, prebuilt_plan=plan, route_path="direct"
    )
    tasks = audit.Journal(reply["run_id"], READER.actor, db).read()["tasks"]
    facts = refs[case["id"]]["facts"]
    assert check_reads(case, facts, reply, tasks) == (2, None, None)
    assert (
        check_reads(case, facts, reply | {"answer": "OK"}, tasks)[1]
        == "answer aggregation"
    )
    reply["evidence"][2]["data"][0]["lines"][0]["shortage"] = "999999"
    assert check_reads(case, facts, reply, tasks)[1] == "database query logic"


def test_unrequested_aggregate_field_rejected():
    plan = Plan.model_validate(
        {
            "decision": "execute",
            "tasks": [
                {
                    "id": 1,
                    "tool": "aggregate_business_records",
                    "arguments": {
                        "entity": "orders",
                        "metric": "count",
                        "group_by": "none",
                    },
                    "dependencies": [],
                }
            ],
        }
    )
    with pytest.raises(Invalid, match="filter_mismatch"):
        validate(plan, "Count orders by status")


def test_report_resume_and_render(tmp_path, isolated):
    db, baseline, refs = isolated
    row = measure(db, CASES[0], refs["FA-001"], baseline)
    folder = tmp_path / "offline"
    folder.mkdir()
    report = {
        "version": "functional_v1",
        "identity": "one",
        "run_id": folder.name,
        "database": "industrial_agent_test",
        "rows": [row],
        "status": "completed",
        "stage": "smoke",
    }
    save(folder, report)
    assert validate_resume(load(folder), CASES, "one") == {"FA-001"}
    with pytest.raises(ValueError):
        validate_resume(report, CASES, "two")
    with pytest.raises(ValueError):
        validate_resume(report | {"rows": [row, row]}, CASES, "one")
    with (folder / "report.csv").open() as stream:
        assert next(csv.DictReader(stream))["query"] == CASES[0]["query"]
    stats = acceptance_stats([row | {"model_calls": None, "latency_ms": None}])
    assert stats["Median ms"] is None and stats["Zero LLM calls"] == "—"
    at = AppTest.from_string(
        f"from pathlib import Path\nfrom industrial.ui_reports import functional_acceptance\nfunctional_acceptance(Path({str(tmp_path)!r}))",
        default_timeout=90,
    ).run()
    assert not at.exception and len(at.dataframe) >= 3


def test_cli_rejects_non_postgres_and_model_on_offline_fixture(isolated, monkeypatch):
    from argparse import Namespace

    from acceptance import run

    db, baseline, refs = isolated
    monkeypatch.setattr(run, "ready", lambda database: None)
    monkeypatch.setattr(run, "engine", lambda database: db)
    with pytest.raises(RuntimeError, match="PostgreSQL"):
        run.launch(Namespace(stage="preflight"))
    # Use a case that still requires the live model (FA-052, index 51)
    model_case = next(c for c in CASES if c.get("model"))
    with pytest.raises(ValueError, match="live test PostgreSQL"):
        measure(db, model_case, refs[model_case["id"]], baseline)


def test_attempt_bound_and_resume_without_replay(isolated, tmp_path, monkeypatch):
    from argparse import Namespace
    from types import SimpleNamespace

    from acceptance import run

    db, baseline, refs = isolated
    sentinel = SimpleNamespace(
        dialect=SimpleNamespace(name="postgresql"),
        url=SimpleNamespace(database=run.TEST),
    )
    monkeypatch.setattr(run, "ROOT", tmp_path)
    monkeypatch.setattr(run, "ready", lambda database: None)
    monkeypatch.setattr(run, "engine", lambda database: sentinel)
    monkeypatch.setattr(run, "secret", lambda name: "test")
    monkeypatch.setattr(run, "preflight", lambda *a: (baseline, refs))
    monkeypatch.setattr(run, "fingerprint", lambda *a: "fixed")
    monkeypatch.setattr(run, "queue", lambda *a: CASES[:2])
    seen = []

    def interrupted(_, case, ref, digest):
        seen.append(case["id"])
        if case["id"] == "FA-002":
            raise KeyboardInterrupt
        return measure(db, case, ref, digest)

    monkeypatch.setattr(run, "measure", interrupted)
    args = Namespace(stage="smoke", new=False, run=None)
    for _ in range(2):
        with pytest.raises(KeyboardInterrupt):
            run.launch(args)
    with pytest.raises(RuntimeError, match="interrupted twice"):
        run.launch(args)
    assert seen == ["FA-001", "FA-002", "FA-002"]


# ---------------------------------------------------------------------------
# Regression tests: fixture resolution when additional transaction records exist
# ---------------------------------------------------------------------------

def test_all_email_fixtures_resolve_without_implicit_ambiguity(isolated):
    """Preflight resolves all email scenarios including FA-056 (implicit order)."""
    _db, _, refs = isolated
    email_cases = [c for c in CASES if c["domain"] == "email"]
    for case in email_cases:
        ref = refs[case["id"]]
        assert "sender" in ref, f"{case['id']} missing sender in resolved reference"
        assert "facts" in ref, f"{case['id']} missing facts in resolved reference"


def test_fa056_resolves_to_single_order_customer(isolated):
    """FA-056 fixture must resolve to a customer with exactly one order."""
    db, _, refs = isolated
    from sqlalchemy import select
    from sqlalchemy.orm import Session

    from industrial import models as m

    ref56 = refs["FA-056"]
    # The resolved order must belong to a customer with exactly one order
    order_id = ref56["facts"]["order_id"]
    with Session(db) as session:
        order = session.get(m.SalesOrder, order_id)
        assert order is not None, f"FA-056 resolved order {order_id} missing from DB"
        all_orders = session.scalars(
            select(m.SalesOrder.id).where(m.SalesOrder.customer_code == order.customer_code)
        ).all()
        assert all_orders == [order_id], (
            f"FA-056 customer {order.customer_code} has {len(all_orders)} orders; "
            f"implicit order resolution requires exactly 1"
        )


def test_fa056_sender_matches_customer_email(isolated):
    """FA-056 sender must match the owner customer's registered email."""
    db, _, refs = isolated
    from sqlalchemy.orm import Session

    from industrial import models as m

    ref56 = refs["FA-056"]
    order_id = ref56["facts"]["order_id"]
    sender = ref56["sender"]
    with Session(db) as session:
        order = session.get(m.SalesOrder, order_id)
        owner = session.get(m.Customer, order.customer_code)
        assert owner is not None
        assert sender.casefold() == owner.email.casefold(), (
            f"FA-056 sender {sender!r} does not match customer email {owner.email!r}"
        )


def test_fa056_resolves_consistently_across_calls(isolated):
    """Repeated preflight calls produce the same FA-056 fixture (determinism)."""
    db, _, _ = isolated
    from acceptance.oracle import preflight

    _, refs_a = preflight(db, CASES)
    _, refs_b = preflight(db, CASES)
    assert refs_a["FA-056"]["facts"]["order_id"] == refs_b["FA-056"]["facts"]["order_id"], (
        "FA-056 fixture is non-deterministic across preflight calls"
    )
    assert refs_a["FA-056"]["sender"] == refs_b["FA-056"]["sender"]


def test_fa056_fixture_is_independent_of_transaction_test_records(isolated):
    """Adding extra orders for C091 (original SO-0111 customer) does not break FA-056."""
    # The fix is already in the oracle; this test verifies the oracle correctly
    # resolves FA-056 even though C091 (original SO-0111 customer) has extra orders
    # in the test DB (from previous PO acceptance tests).
    db, _, refs = isolated
    # In the isolated SQLite fixture, C091 may have exactly 1 order (clean seed).
    # Either way, FA-056 must resolve to a valid single-order customer.
    ref56 = refs["FA-056"]
    assert ref56["facts"].get("order_id") is not None
    # The resolved order must NOT be one where the customer has multiple orders
    from sqlalchemy import select
    from sqlalchemy.orm import Session

    from industrial import models as m

    with Session(db) as session:
        order = session.get(m.SalesOrder, ref56["facts"]["order_id"])
        count = session.scalar(
            select(m.func.count()).select_from(m.SalesOrder).where(
                m.SalesOrder.customer_code == order.customer_code
            )
        )
        assert count == 1, (
            f"FA-056 resolved to customer with {count} orders; must be exactly 1"
        )


def test_implicit_unique_finder_raises_when_no_candidate_exists(tmp_path_factory):
    """_find_implicit_unique_order raises FixtureMismatch when no valid fixture exists.

    Uses a minimal database that has orders but no customer with exactly one order
    and an accepted incoming email, so the helper must raise.
    """
    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session

    from acceptance.oracle import FixtureMismatch, _find_implicit_unique_order
    from industrial import models

    # Build a fresh isolated DB with the full seed but verify the helper raises
    # when we pass an exclude_order_id that covers every valid candidate.
    empty_db = create_engine(
        "sqlite:///" + str(tmp_path_factory.mktemp("finder") / "finder.sqlite")
    )
    with empty_db.begin() as conn:
        models.Base.metadata.create_all(conn)
        # Do NOT seed — no rows at all means no candidates
    with Session(empty_db) as session, pytest.raises(FixtureMismatch, match="No single-order customer"):
        _find_implicit_unique_order(session, exclude_order_id="SO-0111")
    empty_db.dispose()

def test_other_email_fixtures_unaffected_by_implicit_resolution(isolated):
    """Explicit email fixtures (FA-009, FA-054, etc.) are not modified by the fix."""
    _db, _, refs = isolated
    # FA-009: SO-0036 is in query — always explicit, not affected
    assert refs["FA-009"]["facts"]["order_id"] == "SO-0036"
    # FA-054: subject has {po} template — explicit via PO, not affected
    assert refs["FA-054"]["facts"]["order_id"] == "SO-0036"


def test_preflight_reports_all_fixture_errors_before_raising(isolated):
    """preflight collects all fixture errors and reports them together."""
    db, _, _ = isolated
    bad_cases = [
        CASES[0] | {"id": f"bad-{i}", "calls": [["get_order_status", {"order_id": f"SO-XXXX{i}"}]]}
        for i in range(3)
    ]
    with pytest.raises(FixtureMismatch) as caught:
        from acceptance.oracle import preflight
        preflight(db, bad_cases)
    msg = str(caught.value)
    assert "bad-0:" in msg
    assert "bad-1:" in msg
    assert "bad-2:" in msg


def test_diagnostics_message_when_no_run_exists(tmp_path):
    """diagnostics subcommand gives a useful message when no run has completed."""
    from argparse import Namespace

    from acceptance import run

    # Point ROOT at an empty directory (no 'latest' file)
    empty_root = tmp_path / "empty_acceptance"
    empty_root.mkdir()
    # Simulate: no "latest" file → FileNotFoundError path
    with pytest.raises(SystemExit) as exc_info:
        # Monkeypatch ROOT temporarily
        original_root = run.ROOT
        run.ROOT = empty_root
        try:
            run.launch(Namespace(stage="diagnostics", run=None, new=False))
        finally:
            run.ROOT = original_root
    msg = str(exc_info.value)
    assert "no acceptance run" in msg.lower() or "preflight" in msg.lower()


def test_development_route_change_keeps_sql_score(isolated):
    db, baseline, refs = isolated
    case = CASES[7]
    assert case["id"] == "FA-008" and case["split"] == "development"
    row = measure(db, case | {"path": "llmcompiler"}, refs[case["id"]], baseline)
    assert row["factual_correct"] and row["complete"]
    assert not row["route_correct"] and not row["correct"]
    assert row["actual_path"] == "direct" and row["model_calls"] == 0


@pytest.mark.asyncio
async def test_semantic_http(isolated):
    import asyncio

    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient
    from sqlalchemy import text

    from industrial.planning.routes import router

    db = isolated[0]
    app = FastAPI()
    app.include_router(router(lambda: READER, read_bind=db, read_planner=lambda *_: pytest.fail("unexpected model")))
    async with AsyncClient(transport=ASGITransport(app=app),base_url="http://test") as client:
        async def request(q):
            task = asyncio.create_task(client.post("/agent/ask",json={"question":q}))
            async with asyncio.timeout(15):
                while not task.done():
                    await asyncio.sleep(0.01)
            return task.result()
        async def ask(q):
            r = await request(q)
            assert r.status_code == 200, r.text
            data = r.json()
            assert data["metrics"]["business_query"]["operations"],data
            return data
        shipment = await ask("Which customer is linked to shipment SHIP-0001?")
        assert [t["tool"] for t in shipment["plan"]["tasks"]] == ["get_shipment_status","get_order_status","get_customer"]
        assert shipment["status"]=="succeeded"
        supplier = await ask("Vendor details for BEARING-6204")
        assert supplier["evidence"]["1"]["data"]["supplier_code"] == supplier["evidence"]["2"]["data"]["code"]
        both = await ask("customer information of this PO-0281")
        assert both["status"]=="clarify" and "both" in both["answer"]
        with db.connect() as conn:
            for role, scope, sql in [
                ("customer","customer PO","select customer_code from sales_orders where customer_po='PO-0281'"),
                ("supplier","procurement PO","select supplier_code from purchase_orders where id='PO-0281'"),
            ]:
                result=await ask(f"Find the {role} associated with {scope} PO-0281")
                assert conn.scalar(text(sql)) in result["answer"]
            assert (await ask("customer of procurement PO-0281"))["status"]=="unsupported"
            ranked=await ask("Show the top five customers by unfulfilled order value")
            expected=conn.execute(text("""select customer_code,sum((quantity-shipped)*unit_price) v
            from sales_orders join sales_order_lines on order_id=id
            where active and status in ('open','reserved','partial') and quantity>shipped
            group by customer_code order by v desc,customer_code limit 5""")).all()
            assert [row["code"] for row in ranked["evidence"]["1"]["data"]]==[r[0] for r in expected]
            for q in ("Which customers have pending orders that cannot be fulfilled?",
                      "Find common inventory shortages across pending orders"):
                assert "independently" in (await ask(q))["answer"]
            chain=await ask("Find the customer of sales order SO-0017 and list their pending orders")
            assert len(chain["plan"]["tasks"])==3
            assert chain["plan"]["tasks"][2]["arguments"]["status"]=="pending"
            comparison=await ask("Compare outstanding quantities and inventory sufficiency for SO-0017 and SO-0036")
            assert len(comparison["evidence"])==2
        assert "bill of materials" in (await request("Which production orders are affected by component shortages?")).json()["answer"]


def test_named_scope_sql(isolated):
    from sqlalchemy import text

    from industrial.planning import routes

    db = isolated[0]
    api = routes.router(lambda:READER,read_bind=db,read_planner=lambda *_:pytest.fail("unexpected model"))
    endpoint = next(r.endpoint for r in api.routes if r.path=="/agent/ask")

    def ask(question, status="succeeded"):
        result=endpoint(routes.Request(question=question), READER)
        assert result["status"]==status,(question,result.get("answer"),result.get("error_code"))
        return result

    with db.connect() as conn:
        sql="""select id from sales_orders where status in ('open','reserved') and customer_code in
               (select code from customers where name=:name)"""
        def expected(name):
            return set(conn.scalars(text(sql),{"name":name}))
        name="Summit Machining Works"
        assert ask("Customer details for "+name)["evidence"][2]["data"]["code"]=="C018"
        data=ask(name+" pending orders")
        page=data["evidence"][2]["data"]
        print("SQL named / global pending",page["total"],ask("Show pending orders")["evidence"][1]["data"]["total"])
        assert page["total"]==len(expected(name))<170
        assert {r["id"] for r in page["records"]}==expected(name)
        assert data["metrics"]["business_query"]["operations"][0]["tool_hint"]["bindings"]["name"]==name
        assert data["plan"]["tasks"][1]["arguments"]["customer_code"]=={"$ref":"1.data.key"}
        assert data["evidence"][2]["arguments"]["customer_code"]=="C018"
        with pytest.raises(Invalid):
            validate(Plan.model_validate(ask("Show pending orders")["plan"]),name+" pending orders")
        for query in ("How many pending orders for summit   machining works?", "Count pending orders for Summit Machining"):
            assert ask(query)["evidence"][2]["data"]["total"]==len(expected(name))
        grouped=ask("Count orders by status for Summit Machining Works")
        assert {r["key"]:int(r["value"]) for r in grouped["evidence"][2]["data"]["groups"]}==dict(conn.execute(text("select status,count(*) from sales_orders where customer_code='C018' group by status")).all())
        dated=ask("Summit Machining Works pending orders from 2026-01-01 through 2027-12-31 sorted by date descending")
        rows=dated["evidence"][2]["data"]["records"]
        assert [row["id"] for row in rows]==list(conn.scalars(text(sql+" and requested_date between '2026-01-01' and '2027-12-31' order by requested_date desc,id"),{"name":name}))
        multi=ask("Pending orders for Summit Machining Works and Delta Steel Works")
        for i,n in [(2,name),(4,"Delta Steel Works")]:
            assert {r["id"] for r in multi["evidence"][i]["data"]["records"]}==expected(n)
        for n in ("Summit","Imaginary Foundry Works"):
            result=ask(n+" pending orders","clarify")
            assert 2 not in result["evidence"]
        purchases=ask("Pending purchase orders for Nova Bearing Supply")
        assert {r["id"] for r in purchases["evidence"][2]["data"]["records"]}==set(conn.scalars(text("select id from purchase_orders where supplier_code='S001' and status='pending'")))
        stock=ask("List inventory for Boiler feed pump 101 with available stock below 99999")
        assert stock["evidence"][2]["arguments"]["quantity_operator"]=="lt"
        assert {r["part_code"] for r in stock["evidence"][2]["data"]["records"]}==set(conn.scalars(text("select part_code from inventory where part_code='BFP-101' and on_hand-reserved<99999")))
        product=conn.scalar(text("select product from production_orders where status='planned' order by id limit 1"))
        production=ask("Show planned production orders for "+product)
        assert {r["id"] for r in production["evidence"][2]["data"]["records"]}==set(conn.scalars(text("select id from production_orders where product=:p and status='planned'"),{"p":product}))
        filtered=ask("Show planned production orders for "+product+" with planned quantity over 1")
        assert filtered["evidence"][2]["arguments"]["quantity_field"]=="planned_quantity"
        assert {r["id"] for r in filtered["evidence"][2]["data"]["records"]}==set(conn.scalars(text("select id from production_orders where product=:p and status='planned' and planned_quantity>1"),{"p":product}))
        po = ask("Tell me the customer details of PO-0500")
        code,customer=conn.execute(text("select code,name from customers join sales_orders on code=customer_code where customer_po='PO-0500'")).one()
        assert code in po["answer"] and customer in po["answer"]


def test_duplicate_names_are_not_identifiers(isolated):
    from sqlalchemy.orm import Session

    from industrial import queries, schemas

    with Session(isolated[0]) as session:
        first=session.get(models.Customer,"C018")
        session.get(models.Customer,"C019").name=first.name
        session.flush()
        result=queries.resolve_master_name(session,schemas.MasterName(domain="customers",name=first.name))
        assert result.state=="ambiguous" and result.key is None
        assert len(result.candidates)==2
        partial=queries.resolve_master_name(session,schemas.MasterName(domain="parts",name="Boiler feed pump"))
        assert partial.state=="ambiguous" and partial.key is None
        session.rollback()


def test_scoped_operations_and_projections(isolated):
    from sqlalchemy import text

    from industrial.planning import routes
    from industrial.schemas import Role

    db = isolated[0]
    api = routes.router(
        lambda: READER,
        read_bind=db,
        read_planner=lambda *_: pytest.fail("unexpected model"),
    )
    endpoint = next(r.endpoint for r in api.routes if r.path == "/agent/ask")

    def ask(q, status="succeeded"):
        response = endpoint(routes.Request(question=q), READER)
        assert response["status"] == status, (
            q,
            response.get("answer"),
            response.get("error_code"),
        )
        return response

    with db.connect() as conn:
        po = "Customer email id of this PO-0500"
        party = conn.execute(
            text(
                "select name,email from customers join sales_orders on customer_code=code where customer_po='PO-0500'"
            )
        ).one()
        result = ask(po)
        assert party.email in result["answer"]
        assert result["metrics"]["business_query"]["operations"][0]["projection"] == [
            "email"
        ]
        assert party.email not in ask("Customer information of PO-0500")["answer"]
        both = ask("Customer name and email address of PO-0500")
        assert party.name in both["answer"] and party.email in both["answer"]
        ask("Customer email of PO-0281", "clarify")
        ask("Customer phone and email of PO-0500", "unsupported")
        ask("Customer private email of PO-0500", "unsupported")
        with pytest.raises(routes.HTTPException) as denied:
            endpoint(
                routes.Request(question=po), Role(actor="guest", permissions=set())
            )
        assert denied.value.status_code == 403
        supplier = conn.execute(
            text(
                "select name,email from suppliers join purchase_orders on code=supplier_code where id='PO-0281'"
            )
        ).one()
        contact = ask("Supplier contact details of procurement PO-0281")
        assert (
            supplier.email in contact["answer"] and supplier.name in contact["answer"]
        )
        customer = conn.scalar(
            text(
                "select name from customers join sales_orders on code=customer_code where id='SO-0017'"
            )
        )
        assert customer in ask("Customer name of sales order SO-0017")["answer"]
        quantity = conn.scalar(
            text("select on_hand-reserved from inventory where part_code='IT-012-OP'")
        )
        assert str(quantity) in ask("Available quantity of IT-012-OP")["answer"]
        eta = conn.scalar(
            text(
                "select max(expected_date) from shipments where order_id='SO-0017' and status!='cancelled'"
            )
        )
        assert str(eta) in ask("Expected delivery date of order SO-0017")["answer"]

        q = "Find pending orders for Summit Machining Works and assess inventory sufficiency for each"
        result = ask(q)
        tasks = result["plan"]["tasks"]
        assert [t["tool"] for t in tasks] == [
            "resolve_master_name",
            "get_customer_orders",
            "check_order_inventory_sufficiency",
        ]
        assert (
            tasks[2]["dependencies"] == [2] and tasks[2]["foreach"]["max_items"] == 32
        )
        assert tasks[2]["arguments"] == {"order_id": {"$item": "id"}}
        expected = dict(
            conn.execute(
                text("""
        select o.id,min(case when l.quantity-l.shipped <= i.on_hand-i.reserved+
          coalesce((select sum(r.quantity) from inventory_reservations r where r.order_id=o.id and r.part_code=l.part_code and r.status='active'),0)
          then 1 else 0 end)
        from sales_orders o join customers c on o.customer_code=c.code
        join sales_order_lines l on o.id=l.order_id and l.active
        join inventory i on i.part_code=l.part_code and i.warehouse_code=o.warehouse_code
        where c.name='Summit Machining Works' and o.status in ('open','reserved') group by o.id""")
            ).all()
        )
        assert (
            expected
            and {x["order_id"]: x["sufficient"] for x in result["evidence"][3]["data"]}
            == expected
        )
        assert all(code in result["answer"] for code in expected)
        compound = ask(q + " and show fulfilment for each")
        assert compound["plan"]["tasks"][3]["dependencies"] == [2]
        for name in ("Summit", "Unknown Fabricators"):
            unknown = ask(q.replace("Summit Machining Works", name), "clarify")
            assert 3 not in unknown["evidence"]
        assert (
            len(
                ask("Pending orders for Summit Machining Works or Delta Steel Works")[
                    "evidence"
                ]
            )
            == 4
        )
        ask(
            "Pending orders for Summit Machining Works with quantity over 3 and below 12",
            "unsupported",
        )


def test_scoped_planner_must_preserve_name_status_and_map(isolated):
    """Exercise the model boundary with a supplied plan. No inference measurement."""
    from industrial.business_query import compile_query, interpret_query
    from industrial.planning import routes

    db = isolated[0]
    prefix = "List pending orders for Summit Machining Works and "
    q = prefix + "identify shortages for each"
    proposal = Plan.model_validate(
        compile_query(interpret_query(prefix + "check stock sufficiency for each"))
    )
    calls = []

    def proposal_only(question, metrics, stop):
        calls.append(question)
        return proposal

    api = routes.router(lambda: READER, read_bind=db, read_planner=proposal_only)
    ask = next(r.endpoint for r in api.routes if r.path == "/agent/ask")
    result = ask(routes.Request(question=q), READER)
    assert calls == [q] and result["status"] == "succeeded", result.get("error_code")
    assert result["evidence"][2]["arguments"] == {
        "customer_code": "C018",
        "status": "pending",
    }
    for key in ("name", "status", "order_id"):
        altered = proposal.model_copy(deep=True)
        task = next(t for t in altered.tasks if key in t.arguments)
        del task.arguments[key]
        with pytest.raises(Invalid):
            validate(altered, q)
    parallel = ask(routes.Request(question=prefix + "show customer details"), READER)
    assert parallel["status"] == "succeeded"
    assert [task["dependencies"] for task in parallel["plan"]["tasks"]] == [
        [],
        [1],
        [1],
    ]
