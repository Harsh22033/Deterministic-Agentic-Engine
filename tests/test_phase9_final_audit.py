"""Channel separation and constrained exact reads over the authenticated API."""

from collections import Counter
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, text

from acceptance.audit_run import cases, service
from industrial import models, seed
from industrial.planning import audit
from industrial.routing import classify


def test_distribution():
    rows = cases()
    assert len({c["id"] for c in rows}) == 200
    assert sorted(Counter(c["group"] for c in rows).values()) == [
        15,
        20,
        25,
        25,
        25,
        25,
        30,
        35,
    ]
    assert sum(c["smoke"] for c in rows) == 20
    assert sum(c["split"] == "held" for c in rows) == 40
    assert all(c["split"] == "dev" for c in rows if c["smoke"])


@pytest.fixture(scope="module")
def fixture_db(tmp_path_factory):
    db = create_engine(
        "sqlite:///" + str(tmp_path_factory.mktemp("final") / "audit.db")
    )
    with db.begin() as conn:
        models.Base.metadata.create_all(conn)
        audit.metadata.create_all(conn)
        seed.seed(conn)
    yield db
    db.dispose()


@pytest.fixture
def post(fixture_db, monkeypatch):
    keys = [uuid4().hex for _ in range(3)]
    monkeypatch.setenv("READER_API_KEY", keys[0])
    monkeypatch.setenv("OPERATOR_API_KEY", keys[1])
    monkeypatch.setenv("APPROVAL_SIGNING_SECRET", keys[2])
    trace = {}
    with service(fixture_db, False, trace) as client:

        def submit(endpoint, **body):
            trace.clear()
            res = client.post(
                "/agent/" + endpoint, json=body, headers={"X-API-Key": keys[0]}
            )
            assert res.status_code == 200 and not trace.get("blocked_model")
            return res.json()

        yield submit


def test_direct_order_comparison(post, fixture_db):
    ids = ["SO-0001", "SO-0043"]
    r = post(
        "ask",
        question=f"Compare shortages and expected delivery dates for {ids[0]} and {ids[1]}",
    )
    assert r["path"] == "direct" and r["status"] == "succeeded"
    results = {
        (v["tool"], v["arguments"]["order_id"]): v["data"]
        for v in r["evidence"].values()
    }
    assert len(results) == 4
    with fixture_db.connect() as conn:
        for oid in ids:
            date = conn.scalar(
                text(
                    "select max(expected_date) from shipments where order_id=:oid and status!='cancelled'"
                ),
                {"oid": oid},
            )
            assert results["get_delivery_date", oid]["expected_date"] == date
            assert results["check_order_inventory_sufficiency", oid]["order_id"] == oid
            assert oid in r["answer"]
    for extra in [" excluding cancelled orders", " before 2027-01-01", " jointly"]:
        assert (
            classify("Compare shortages of SO-0001 and SO-0043" + extra).path
            != "direct"
        )


def test_direct_customer_and_stock(post, fixture_db):
    r = post(
        "ask",
        question="Show the customer contact for SO-0017 and check stock of IT-012-OP",
    )
    with fixture_db.connect() as conn:
        contact = conn.scalar(
            text(
                "select email from customers join sales_orders on customer_code=code where id='SO-0017'"
            )
        )
    assert contact in r["answer"] and "IT-012-OP" in r["answer"]
    assert [x["dependencies"] for x in r["plan"]["tasks"]] == [[], [1], []]


def test_channel_does_not_delegate_to_unrestricted_agent(post, fixture_db):
    with fixture_db.connect() as conn:
        sender = conn.scalar(
            text(
                "select email from customers join sales_orders on code=customer_code where id='SO-0036'"
            )
        )
    for body in [
        "hello",
        "randomtext",
        "Show all inventory",
        "Show stock of IT-012-OP",
        "Show the top 3 customers by outstanding order value",
        "Give me the status of SO-0036 and stock of IT-012-OP",
    ]:
        r = post("email/inquiry", subject="Inquiry", body=body, sender=sender)
        assert r["status"] == "clarify" and not r.get("evidence")
        assert "available=" not in r["answer"]
