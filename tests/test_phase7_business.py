"""Separate business semantics supplement. No calls to model or application DB."""

import json
from pathlib import Path

import pytest
from sqlalchemy import create_engine, func, select

from industrial import models as m
from industrial import registry, seed
from industrial.business_terms import VOCABULARY, compile_terms
from industrial.planning import audit, execution, routes
from industrial.planning.plan import Invalid, Plan, validate
from industrial.routing import classify
from industrial.schemas import Role

CASES = [
    json.loads(line)
    for line in Path(__file__)
    .resolve()
    .parents[1]
    .joinpath("industrial/planning/phase7_business_v1.jsonl")
    .read_text()
    .splitlines()
]
READER = Role(actor="business-terms-test", permissions={"read"})


@pytest.fixture(scope="module")
def db(tmp_path_factory):
    engine = create_engine(
        "sqlite:///" + str(tmp_path_factory.mktemp("terms") / "test.sqlite")
    )
    with engine.begin() as connection:
        m.Base.metadata.create_all(connection)
        audit.metadata.create_all(connection)
        seed.seed(connection)
    yield engine
    engine.dispose()


@pytest.fixture(scope="module")
def ask_endpoint():
    return next(
        route.endpoint
        for route in routes.router(lambda: READER).routes
        if route.path == "/agent/ask"
    )


@pytest.fixture
def ask(db, monkeypatch, ask_endpoint):
    def direct(question, role, **kwargs):
        assert kwargs["prebuilt_plan"] is not None, kwargs
        return execution.run(question, role, bind=db, **kwargs)

    monkeypatch.setattr(
        routes, "Journal", lambda uid, actor: audit.Journal(uid, actor, db)
    )
    monkeypatch.setattr(routes, "run", direct)
    return lambda question: ask_endpoint(routes.Request(question=question), READER)


def test_observed_understock_request(ask, monkeypatch):
    monkeypatch.setattr(
        registry, "invoke", lambda *a, **kw: pytest.fail("unexpected tool call")
    )
    response = ask("tell me the understock items")
    assert response["intent"] == "understock" and response["operation"] == "filter"
    assert response["path"] == "clarify"
    assert "minimum stock" in response["answer"] and "cutoff" in response["answer"]


@pytest.mark.parametrize("case", CASES, ids=lambda c: c["split"] + "-" + c["id"])
def test_business_v1(case, ask, db):
    q = case["question"]
    route = classify(q)
    assert route.path == case["path"], route
    response = ask(q)
    if route.path != "direct":
        assert response["path"] == (
            "hamilton" if route.path == "workflow" else route.path
        )
        if "reason" in case:
            assert response["route_reason"] == case["reason"]
        return
    assert response["status"] == "succeeded", response.get("error_code")
    assert not response["metrics"].get("attempts")
    evidence = list(response["evidence"].values())
    if "tools" in case:
        assert sorted(r["tool"] for r in evidence) == sorted(case["tools"])
        filters = {r["arguments"]["entity"]: r["arguments"] for r in evidence}
        assert (
            filters["orders"]["status"] == "pending"
            and filters["inventory"]["out_of_stock"] is True
        )
        return
    assert len(evidence) == 1 and evidence[0]["tool"] == case["tool"]
    assert case["args"].items() <= evidence[0]["arguments"].items()
    if case["args"].get("out_of_stock"):
        with db.connect() as conn:
            count = conn.scalar(
                select(func.count())
                .select_from(m.Inventory)
                .where(
                    m.Inventory.warehouse_code == m.DEFAULT_WAREHOUSE_CODE,
                    m.Inventory.on_hand <= m.Inventory.reserved,
                )
            )
        assert evidence[0]["data"]["total"] == count


def test_vocabulary_can_extend_terms_but_cannot_select_tools():
    config = json.loads(VOCABULARY.read_text())
    config["understock"].append("below par")
    normalize = compile_terms(config)
    assert normalize("BEARING-6204-ZZ below par") == (
        "BEARING-6204-ZZ understock",
        {"understock"},
    )
    assert normalize("PO-LOW-STOCK-022")[0] == "PO-LOW-STOCK-022"
    with pytest.raises(ValueError):
        compile_terms(config | {"create_order": ["buy"]})


@pytest.mark.parametrize(
    "question",
    [
        "Which parts are understocked?",
        "Exclude stockouts",
        "Show items out-of-stock",
        "List overdue orders",
        "Show penidng orders",
    ],
)
def test_plan_cannot_substitute_unfiltered_read(question):
    plan = Plan.model_validate(
        {
            "decision": "execute",
            "tasks": [
                {
                    "id": 1,
                    "tool": "list_business_records",
                    "arguments": {
                        "entity": "orders" if "orders" in question else "inventory"
                    },
                    "dependencies": [],
                }
            ],
        }
    )
    with pytest.raises(Invalid):
        validate(plan, question)
