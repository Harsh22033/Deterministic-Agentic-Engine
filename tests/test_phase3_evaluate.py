"""Evaluator contract tests. All responses and tool results are controlled fixtures."""

from industrial.planning import evaluate


def case_execute():
    return {
        "id": "fixture-1",
        "decision": "execute",
        "alternatives": [[["get_customer", {"customer_code": "C001"}]]],
    }


def output(args=None, answer="code=C001, name=Works", status="succeeded"):
    return {
        "status": status,
        "error_code": None,
        "metrics": {
            "attempts": [
                {"json_valid": True, "valid": True},
                {"json_valid": True, "valid": True},
            ]
        },
        "plan": {
            "decision": "execute",
            "tasks": [
                {
                    "id": 1,
                    "tool": "get_customer",
                    "arguments": {"customer_code": args or "C001"},
                    "dependencies": [],
                }
            ],
        },
        "evidence": {
            "1": {
                "tool": "get_customer",
                "arguments": {"customer_code": "C001"},
                "data": {"code": "C001", "name": "Works"},
            }
        },
        "answer": answer,
    }


def test_correct_plan_grounded_scores(monkeypatch):
    class R:
        error = None

        def model_dump(self, **kwargs):
            return {"data": {"code": "C001", "name": "Works"}}

    monkeypatch.setattr(evaluate, "invoke", lambda *a, **k: R())
    s = evaluate.grade(case_execute(), output(), None)
    assert s["selection"] and s["arguments"] and s["success"]
    assert s["first_json"] and s["final_json"] and s["valid_dag"]


def test_wrong_arguments_never_pass(monkeypatch):
    class R:
        error = None

        def model_dump(self, **kwargs):
            return {"data": {"code": "C002"}}

    monkeypatch.setattr(evaluate, "invoke", lambda *a, **k: R())
    out = output()
    out["plan"]["tasks"][0]["arguments"]["customer_code"] = "C002"
    out["evidence"]["1"]["arguments"]["customer_code"] = "C002"
    assert not evaluate.grade(case_execute(), out, None)["success"]


def test_wrong_or_ungrounded_tool_result_fails(monkeypatch):
    class R:
        error = None

        def model_dump(self, **kwargs):
            return {"data": {"code": "C001", "name": "Works"}}

    monkeypatch.setattr(evaluate, "invoke", lambda *a, **k: R())
    out = output(answer="The account is active")
    assert not evaluate.grade(case_execute(), out, None)["success"]
    out = output()
    out["status"] = "failed"
    assert not evaluate.grade(case_execute(), out, None)["success"]


def test_clarification_rejection_and_unsupported_scoring():
    for decision in ("clarify", "forbidden", "unsupported"):
        c = {"decision": decision, "alternatives": []}
        o = {
            "decision": decision,
            "status": decision,
            "evidence": {},
            "metrics": {},
            "plan": {"decision": decision, "tasks": []},
        }
        assert evaluate.grade(c, o, None)["success"]
        o["status"] = "succeeded"
        assert not evaluate.grade(c, o, None)["success"]


def test_dependency_edges_are_scored():
    c = {"decision": "execute", "alternatives": []}
    o = output()
    o["plan"]["tasks"].append(
        {
            "id": 2,
            "tool": "get_customer",
            "arguments": {"customer_code": {"$ref": "1.data.customer_code"}},
            "dependencies": [],
        }
    )
    s = evaluate.grade(c, o, None)
    assert not s["dependency_accuracy"] and not s["success"]


def test_pilot_gate_blocks_full_suite_and_accepts_threshold():
    rows = [
        {
            "success": True,
            "valid_dag": True,
            "valid_plan": True,
            "dependency_accuracy": True,
        }
        for _ in range(10)
    ]
    assert evaluate.adequate(rows)
    rows[8]["success"] = False
    assert not evaluate.adequate(rows)
    rows[8]["success"] = True
    rows[2]["valid_dag"] = False
    assert not evaluate.adequate(rows)


def test_dataset_has_81_unique_labeled_cases_and_fixed_pilot():
    assert len(evaluate.CASES) == 81
    assert len({c["id"] for c in evaluate.CASES}) == 81
    assert all(
        c["decision"] in {"execute", "clarify", "unsupported", "forbidden"}
        for c in evaluate.CASES
    )
    assert [c["id"] for c in evaluate.CASES[:10]] == [
        "inventory-1",
        "warehouse-5",
        "customer-1",
        "order-1",
        "delivery-1",
        "multi-1",
        "multi-4",
        "clarify-1",
        "unsupported-1",
        "forbidden-1",
    ]


def test_multi_intent_evaluation_scores_coverage_tools_tokens_and_retries(monkeypatch):
    case = next(c for c in evaluate.CASES if c["id"] == "multi-11")
    order = {"id": "SO-0036", "status": "open", "customer_code": "C076"}
    inventory = {
        "part_code": "BEARING-6204-2RS",
        "on_hand": "10.000",
        "reserved": "2.000",
        "available": "8.000",
    }

    class R:
        error = None

        def __init__(self, name, args):
            self.name, self.args = name, args

        def model_dump(self, **kwargs):
            return {
                "data": order if self.name == "get_order_status" else inventory
            }

    monkeypatch.setattr(
        evaluate,
        "invoke",
        lambda name, args, *a, **k: R(name, args),
    )
    out = {
        "status": "succeeded",
        "error_code": None,
        "candidate_tools": ["get_order_status", "check_inventory"],
        "metrics": {
            "attempts": [
                {"json_valid": True, "valid": False, "prompt_tokens": 8, "generated_tokens": 4},
                {"json_valid": True, "valid": True, "prompt_tokens": 7, "generated_tokens": 3},
            ],
        },
        "plan": {
            "decision": "execute",
            "tasks": [
                {"id": 1, "tool": "get_order_status", "arguments": {"order_id": "SO-0036"}, "dependencies": []},
                {"id": 2, "tool": "check_inventory", "arguments": {"part_code": "BEARING-6204-2RS"}, "dependencies": []},
            ],
        },
        "evidence": {
            "1": {"tool": "get_order_status", "arguments": {"order_id": "SO-0036"}, "data": order},
            "2": {"tool": "check_inventory", "arguments": {"part_code": "BEARING-6204-2RS"}, "data": inventory},
        },
        "answer": "SO-0036 status=open; customer_code=C076; BEARING-6204-2RS on_hand=10.000 reserved=2.000 available=8.000",
    }
    scores = evaluate.grade(case, out, None)
    assert scores["intent_coverage"] == 1.0
    assert scores["candidate_tool_recall"] is True
    assert scores["answer_correctness"] and scores["success"]
    assert scores["token_usage"] == 22
    assert scores["retry_count"] == 1


def test_evaluation_scores_full_order_line_inventory_requirements(monkeypatch):
    case = next(c for c in evaluate.CASES if c["id"] == "multi-16-order-lines-inventory-fanout")
    data = {
        "order_id": "SO-0036",
        "status": "open",
        "assessment": "current_inventory",
        "sufficient": True,
        "lines": [{
            "part_code": "BEARING-6204-2RS",
            "ordered": "2.000",
            "shipped": "0.000",
            "outstanding": "2.000",
            "reserved_for_order": "0.000",
            "on_hand": "10.000",
            "reserved_total": "2.000",
            "available": "8.000",
            "supply_for_order": "8.000",
            "shortage": "0.000",
            "sufficient": True,
        }],
    }

    class R:
        error = None

        def model_dump(self, **kwargs):
            return {"data": data}

    monkeypatch.setattr(evaluate, "invoke", lambda *a, **k: R())
    out = {
        "status": "succeeded",
        "error_code": None,
        "candidate_tools": ["check_order_inventory_sufficiency"],
        "metrics": {"attempts": []},
        "plan": {"decision": "execute", "tasks": [
            {"id": 1, "tool": "check_order_inventory_sufficiency", "arguments": {"order_id": "SO-0036"}, "dependencies": []}
        ]},
        "evidence": {"1": {
            "tool": "check_order_inventory_sufficiency",
            "arguments": {"order_id": "SO-0036"},
            "data": data,
        }},
        "answer": str(data),
    }
    scores = evaluate.grade(case, out, None)
    assert scores["decision_contract"] is True
    assert scores["requirements_coverage"] is True
    assert scores["answer_correctness"] is True
    assert scores["success"] is True
    incomplete = {**out, "evidence": {"1": {**out["evidence"]["1"], "data": {**data, "lines": [{"part_code": "BEARING-6204-2RS"}]}}}}
    incomplete_scores = evaluate.grade(case, incomplete, None)
    assert incomplete_scores["requirements_coverage"] is False
    assert incomplete_scores["success"] is False
