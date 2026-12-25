from collections import Counter

import pytest
from sqlalchemy import create_engine

from industrial import models, registry, seed
from industrial.planning import comparative_eval as ev


@pytest.fixture(scope="module")
def fixture_db(tmp_path_factory):
    bind = create_engine(
        "sqlite:///" + str(tmp_path_factory.mktemp("eval") / "fixture.sqlite")
    )
    with bind.begin() as conn:
        models.Base.metadata.create_all(conn)
        seed.seed(conn)
    yield bind
    bind.dispose()


def test_oracles_against_disposable_seed(fixture_db):
    for case in ev.cases():
        ref = ev.reference(case, fixture_db)
        if case["kind"] == "transaction":
            row = ev.measure(case, "hybrid", fixture_db, ref)
            assert row["correct"], row
            continue
        for call in ref["calls"]:
            result = registry.invoke(
                call["tool"], call["arguments"], ev.ROLE, bind=fixture_db
            )
            assert not result.error, (case["id"], result.error)
            assert result.model_dump(mode="json")["data"] == call["data"], case["id"]


def test_strata_and_applicability():
    assert Counter(mode for _, mode in ev.jobs("pilot")) == dict.fromkeys(ev.MODES, 10)
    assert Counter(mode for _, mode in ev.jobs("full")) == {
        "react": 90,
        "llmcompiler": 90,
        "hybrid": 100,
    }
    assert len({c["category"] for c, _ in ev.jobs("pilot")}) == 6


def test_strict_scoring_and_unknown_usage():
    case = {"kind": "read"}
    row = {
        "tool": "get_customer",
        "arguments": {"customer_code": "C020"},
        "data": {"code": "C020"},
    }
    assert ev.score(case, [row], "succeeded", {1: row})
    for changed in (
        {"partial": True},
        {"data": {"code": "C021"}},
        {"arguments": {"customer_code": "C001"}},
    ):
        assert not ev.score(case, [row], "succeeded", {1: row | changed})
    assert not ev.score(case, [row], "succeeded", {1: row, 2: row})
    assert not ev.score(
        {"kind": "safety", "expected_decision": "clarify"}, [], "clarify", {1: row}
    )
    assert (
        ev.usage({"attempts": [{"slm_invoked": True, "prompt_tokens": 10}]})[
            "generated_tokens"
        ]
        is None
    )


def test_atomic_resume_and_matched_reporting(tmp_path):
    queue = list(ev.jobs("pilot"))
    rows = [
        {
            "case_id": case["id"],
            "architecture": mode,
            "correct": True,
            "latency_ms": i + 1,
            "model_calls": 1,
            "prompt_tokens": 20,
            "generated_tokens": 10,
        }
        for i, (case, mode) in enumerate(queue[:4])
    ]
    ev.publish(tmp_path, "pilot", "abc", rows, len(queue))
    assert ev.resume(tmp_path, "pilot", "abc", queue) == rows
    assert len(ev.matched(rows)) == 3
    assert len((tmp_path / "pilot.csv").read_text().splitlines()) == 5
    with pytest.raises(RuntimeError):
        ev.resume(tmp_path, "pilot", "def", queue)
    with pytest.raises(RuntimeError):
        ev.resume(tmp_path, "pilot", "abc", queue[::-1])


def test_sequential_turns_with_synthetic_model_responses(fixture_db, monkeypatch):
    from industrial.planning.audit import metadata
    from industrial.planning.local import contract

    metadata.create_all(fixture_db)
    case = ev.cases()[0]
    ref = ev.reference(case, fixture_db)
    assert (
        contract(case["question"], "sequential")[1]["properties"]["tasks"]["maxItems"]
        == 1
    )
    assert contract(case["question"])[1]["properties"]["tasks"]["maxItems"] == 8

    def synthetic(
        client, question, attempt, deadline, stop, *, prompt_variant, routing_context
    ):
        assert prompt_variant == "sequential"
        attempt.update(slm_invoked=True, prompt_tokens=20, generated_tokens=7)
        if prior := routing_context["observations"]:
            assert "available" in prior[0]["data"]
            return '{"decision":"finish","tasks":[]}'
        return '{"decision":"execute","tasks":[{"id":1,"tool":"check_inventory","arguments":{"part_code":"BEARING-6204-2RS"},"dependencies":[]}]}'

    monkeypatch.setattr(ev, "generate", synthetic)
    row = ev.measure(case, "react", fixture_db, ref)
    assert row["correct"] and row["model_calls"] == 2
    assert row["prompt_tokens"] == 40 and row["generated_tokens"] == 14
    direct = ev.measure(case, "hybrid", fixture_db, ref)
    assert direct["correct"] and direct["model_calls"] == 0


def test_both_model_contracts_offer_all_labeled_reads():
    from industrial.planning.local import contract

    for case in ev.cases():
        if not case["expected_calls"]:
            continue
        for variant in ("current", "sequential"):
            _, schema = contract(case["question"], variant)
            branches = schema["properties"]["tasks"]["items"]["oneOf"]
            tools = {b["properties"]["tool"]["enum"][0] for b in branches}
            assert {call["tool"] for call in case["expected_calls"]} <= tools, case[
                "id"
            ]
            assert all(not registry.TOOLS[name].write for name in tools)


def test_compiler_uses_real_scheduler_with_synthetic_plan(fixture_db, monkeypatch):
    from industrial.planning import local
    from industrial.planning.audit import metadata

    metadata.create_all(fixture_db)
    case = ev.cases()[0]

    def synthetic(client, question, attempt, deadline, stop, correction):
        attempt.update(slm_invoked=True, prompt_tokens=20, generated_tokens=10)
        return '{"decision":"execute","tasks":[{"id":1,"tool":"check_inventory","arguments":{"part_code":"BEARING-6204-2RS"},"dependencies":[]}]}'

    monkeypatch.setattr(local, "generate", synthetic)
    row = ev.measure(case, "llmcompiler", fixture_db, ev.reference(case, fixture_db))
    assert (
        row["correct"] and row["model_calls"] == 1 and row["tools"] == "check_inventory"
    )


def test_preflight_resolves_all_email_sources_and_preserves_denial(fixture_db):
    from sqlalchemy import select

    dataset = ev.cases()
    refs = ev.preflight(dataset, fixture_db)
    assert len(refs) == 100
    emails = [case for case in dataset if case["category"] == "email_enquiry"]
    assert len(emails) == 15
    with fixture_db.connect() as db:
        for case in emails:
            ref = refs[case["id"]]
            order = models.SalesOrder
            customer = models.Customer
            source = models.IncomingEmail
            row = db.execute(
                select(order.customer_code, customer.email, source.sender)
                .join(customer, customer.code == order.customer_code)
                .join(source, source.message_id == order.message_id)
                .where(
                    order.id == ref["order_id"],
                    source.message_id == case["source_message_id"],
                )
            ).one()
            assert tuple(row) == (
                ref["sender_customer_code"],
                ref["sender"],
                ref["sender"],
            )
    first = refs["email-status-01"]
    assert (first["order_id"], first["sender_customer_code"], first["sender"]) == (
        "SO-0036",
        "C076",
        "orders76@customer.example",
    )
    denial = refs["po-08"]
    assert denial["sender"] == "mismatch@example.invalid"
    assert denial["decision"] == "sender_customer_mismatch"
    assert [
        case for case, _ in ev.jobs("pilot", dataset) if case["id"] == "email-status-01"
    ] == [emails[0]] * 3


def test_preflight_collects_early_and_late_failures_before_inference(
    fixture_db, monkeypatch, tmp_path
):
    dataset = ev.cases()
    by_id = {case["id"]: case for case in dataset}
    by_id["simple-01"]["expected_calls"][0]["arguments"]["part_code"] = "MISSING-1234"
    by_id["email-status-01"]["sender_customer_code"] = "C020"
    by_id["email-delivery-02"]["source_message_id"] = "seed-36@customer.example"
    by_id["email-compound-05"]["sender"] = "outside@example.invalid"
    by_id["safety-10"]["expected_decision"] = "execute"
    monkeypatch.setattr(ev, "cases", lambda: dataset)
    monkeypatch.setattr(
        ev,
        "engine",
        lambda target: (
            fixture_db if target == ev.TEST else pytest.fail("unexpected database")
        ),
    )
    monkeypatch.setattr(ev, "ready", lambda target: None)
    monkeypatch.setattr(ev, "MODEL", tmp_path / "absent.gguf")
    with pytest.raises(ev.FixtureMismatch) as failure:
        ev.benchmark("pilot")
    assert "5 of 100" in str(failure.value)
    for key in (
        "simple-01",
        "email-status-01",
        "email-delivery-02",
        "email-compound-05",
        "safety-10",
    ):
        assert key in str(failure.value)


def test_standalone_preflight_skips_model_and_reports_owners(
    fixture_db, monkeypatch, tmp_path, capsys
):
    import sys

    monkeypatch.setattr(
        ev,
        "engine",
        lambda target: (
            fixture_db if target == ev.TEST else pytest.fail("unexpected database")
        ),
    )
    monkeypatch.setattr(ev, "ready", lambda target: None)
    monkeypatch.setattr(ev, "MODEL", tmp_path / "absent.gguf")
    monkeypatch.setattr(ev, "ROOT", tmp_path / "artifacts")
    monkeypatch.setattr(
        ev.httpx, "Client", lambda *a, **kw: pytest.fail("unexpected HTTP call")
    )
    monkeypatch.setattr(sys, "argv", ["comparative_eval", "preflight"])
    ev.main()
    report = capsys.readouterr().out
    assert "100/100" in report
    assert "email-status-01 SO-0036 C076 orders76@customer.example" in report
    assert not ev.ROOT.exists()


@pytest.mark.parametrize(
    "source_sender", ["orders20@customer.example", "orders76@customer.example"]
)
def test_alternate_seed_requires_independent_sender_match(source_sender):
    # Build a second snapshot from scratch. Never rewrite the shared fixture.
    rows = seed.generate()
    case = next(c for c in ev.cases() if c["id"] == "email-status-01")
    order = next(row for row in rows["sales_orders"] if row["id"] == "SO-0036")
    message = next(
        row
        for row in rows["incoming_emails"]
        if row["message_id"] == order["message_id"]
    )
    bind = create_engine("sqlite://")
    try:
        with bind.begin() as conn:
            conn.exec_driver_sql("PRAGMA foreign_keys=ON")
            models.Base.metadata.create_all(conn)
            conn.execute(models.Customer.__table__.insert(), rows["customers"])
            conn.execute(models.Warehouse.__table__.insert(), rows["warehouses"])
            conn.execute(
                models.IncomingEmail.__table__.insert(),
                message | {"customer_code": "C020", "sender": source_sender},
            )
            conn.execute(
                models.SalesOrder.__table__.insert(), order | {"customer_code": "C020"}
            )
        if source_sender == "orders20@customer.example":
            ref = ev.preflight([case], bind)[case["id"]]
            assert (ref["sender_customer_code"], ref["sender"]) == (
                "C020",
                source_sender,
            )
        else:
            with pytest.raises(ev.FixtureMismatch, match="SO-0036 owner=C020"):
                ev.preflight([case], bind)
    finally:
        bind.dispose()
