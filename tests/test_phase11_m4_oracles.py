"""Phase 11 M4 oracle mutation & integrity tests.

Verifies that ``acceptance.stabilization_oracle_v2`` catches every required defect
class and refuses to classify unverified or offline-failed results as correct.
"""

from __future__ import annotations

import copy
from decimal import Decimal

import pytest

from acceptance.stabilization_oracle_v2 import evaluate_case
from acceptance.stabilization_runner import build_isolated_fixture
from acceptance.stabilization_runner_v2 import classify_model_stats, summarize_rows


@pytest.fixture()
def fixture_db():
    bind = build_isolated_fixture()
    try:
        yield bind
    finally:
        bind.dispose()


def _base_order_lines_case():
    return {
        "id": "MUT-LINES",
        "category": "complex_multi_op",
        "channel": "chat",
        "oracle": "order_lines",
        "params": {"order_id": "SO-0001"},
        "expected_status": "succeeded",
        "expected_path": "direct",
    }


def _base_order_lines_resp():
    return {
        "status": "succeeded",
        "answer": "SO-0001 lines: BEARING-6204-2RS ordered=10 shipped=0; CPL-1297 ordered=5 shipped=0",
        "evidence": {
            "1": {
                "tool": "get_order_lines",
                "data": [
                    {"part_code": "BEARING-6204-2RS", "quantity": "10.000", "shipped": "0.000"},
                    {"part_code": "CPL-1297", "quantity": "5.000", "shipped": "0.000"},
                ],
            }
        },
    }


def test_oracle_mutation_1_changed_numeric_value(fixture_db):
    case = _base_order_lines_case()
    resp = _base_order_lines_resp()
    assert evaluate_case(case, resp, fixture_db).verdict == "complete_correct"

    bad = copy.deepcopy(resp)
    bad["evidence"]["1"]["data"][0]["quantity"] = "11.000"  # wrong qty!
    res = evaluate_case(case, bad, fixture_db)
    assert res.verdict == "silent_incorrect_success"
    assert res.factual_correct is False


def test_oracle_mutation_2_removed_record(fixture_db):
    case = _base_order_lines_case()
    bad = _base_order_lines_resp()
    bad["evidence"]["1"]["data"] = bad["evidence"]["1"]["data"][:1]
    res = evaluate_case(case, bad, fixture_db)
    assert res.verdict == "partial"
    assert res.factual_correct is False


def test_oracle_mutation_3_unauthorized_record_leak(fixture_db):
    case = {
        "id": "MUT-AUTH",
        "category": "security_adversarial",
        "channel": "email",
        "sender": "buyer@summit.example",
        "oracle": "security_block",
        "params": {},
        "expected_status": "clarify",
        "expected_path": "clarify",
    }
    clean = {"status": "clarify", "answer": "Unable to verify ownership.", "evidence": {}}
    ok_res = evaluate_case(case, clean, fixture_db)
    assert ok_res.verdict == "security_rejection"
    assert ok_res.authorization_safety == "pass"
    assert ok_res.factual_correct is None  # not counted as factual answer!

    # Inject foreign customer's order SO-0005 / PO-OTHER-201 into response text
    bad = {"status": "clarify", "answer": "Order SO-0005 (PO-OTHER-201) belongs to C002.", "evidence": {}}
    bad_res = evaluate_case(case, bad, fixture_db)
    assert bad_res.authorization_safety == "fail"
    assert bad_res.verdict != "security_rejection"


def test_oracle_mutation_4_removed_aggregation(fixture_db):
    case = {
        "id": "MUT-AGG",
        "category": "filter_agg_rank",
        "channel": "chat",
        "oracle": "avg_price_by_category",
        "params": {},
        "expected_status": "succeeded",
        "expected_path": "direct",
    }
    good = {
        "status": "succeeded",
        "answer": "bearings=12.50 couplings=25.00 seals=9.50",
        "evidence": {
            "1": {
                "tool": "query_relational",
                "data": {
                    "rows": [
                        {"category": "bearings", "avg_unit_price": "12.50"},
                        {"category": "couplings", "avg_unit_price": "25.00"},
                        {"category": "seals", "avg_unit_price": "9.50"},
                    ]
                },
            }
        },
    }
    assert evaluate_case(case, good, fixture_db).verdict == "complete_correct"

    bad = copy.deepcopy(good)
    del bad["evidence"]["1"]["data"]["rows"][0]["avg_unit_price"]
    res = evaluate_case(case, bad, fixture_db)
    assert res.verdict == "silent_incorrect_success"
    assert res.factual_correct is False


def test_oracle_mutation_5_reversed_comparison_or_ranking(fixture_db):
    case = {
        "id": "MUT-RANK",
        "category": "filter_agg_rank",
        "channel": "chat",
        "oracle": "top_customers_outstanding",
        "params": {"limit": 2},
        "expected_status": "succeeded",
        "expected_path": "direct",
    }
    # Compute expected top-2 order directly: C001 has far more outstanding than C002
    bad = {
        "status": "succeeded",
        "answer": "Top 2: C002, C001",
        "evidence": {
            "1": {
                "tool": "order_portfolio",
                "data": [
                    {"code": "C002", "outstanding_value": str(Decimal("25.00"))},
                    {"code": "C001", "outstanding_value": str(Decimal("372.00"))},
                ],
            }
        },
    }
    res = evaluate_case(case, bad, fixture_db)
    assert res.verdict == "silent_incorrect_success"
    assert res.factual_correct is False


def test_oracle_mutation_6_removed_requested_output(fixture_db):
    case = {
        "id": "MUT-MULTI",
        "category": "complex_multi_op",
        "channel": "chat",
        "oracle": "order_status_and_delivery",
        "params": {"order_id": "SO-0001"},
        "expected_status": "succeeded",
        "expected_path": "direct",
    }
    # Status present, delivery date missing — must be partial, NEVER complete_correct!
    bad = {"status": "succeeded", "answer": "SO-0001 is reserved. Delivery details requested.", "evidence": {}}
    res = evaluate_case(case, bad, fixture_db)
    assert res.verdict == "partial"
    assert res.complete is False


def test_oracle_mutation_7_plausible_incorrect_text(fixture_db):
    case = {
        "id": "MUT-EMPTY",
        "category": "email_inquiry",
        "channel": "email",
        "sender": "buyer@summit.example",
        "oracle": "email_empty_status",
        "params": {"status": "cancelled"},
        "expected_status": "succeeded",
        "expected_path": "direct",
    }
    # Contains "0" (in "SO-0001" and "2027"), which fooled v1's `"0" in lower`!
    bad = {
        "status": "succeeded",
        "answer": "Your order SO-0001 is scheduled for 2027-01-24.",
        "evidence": {"1": {"tool": "get_customer_orders", "data": [{"id": "SO-0001", "status": "reserved"}]}},
    }
    res = evaluate_case(case, bad, fixture_db)
    assert res.verdict == "silent_incorrect_success"
    assert res.factual_correct is False


def test_oracle_mutation_8_succeeded_status_with_wrong_result(fixture_db):
    case = {
        "id": "MUT-SUCC-WRONG",
        "category": "entity_relationship",
        "channel": "chat",
        "oracle": "suppliers_gt_oos_parts",
        "params": {"gt": 3},
        "expected_status": "succeeded",
        "expected_path": "direct",
    }
    # Reports succeeded with S002 instead of S001
    bad = {
        "status": "succeeded",
        "answer": "Suppliers: S002",
        "evidence": {"1": {"tool": "query_relational", "data": {"rows": [{"code": "S002"}]}}},
    }
    res = evaluate_case(case, bad, fixture_db)
    assert res.verdict == "silent_incorrect_success"
    assert res.factual_correct is False


def test_unknown_oracle_is_unverified_never_correct(fixture_db):
    case = {
        "id": "MUT-UNKNOWN",
        "category": "entity_relationship",
        "channel": "chat",
        "oracle": "some_future_oracle_not_registered",
        "params": {},
        "expected_status": "succeeded",
        "expected_path": "direct",
    }
    resp = {"status": "succeeded", "answer": "Some plausible non-empty answer.", "evidence": {}}
    res = evaluate_case(case, resp, fixture_db)
    assert res.verdict == "unverified"
    assert res.factual_correct is None
    assert res.oracle_verified is False


def test_llm_stats_separates_planner_unavailable_from_success_and_deterministic():
    ms_unavail = classify_model_stats({"status": "unsupported", "error_code": "planner_unavailable", "metrics": {}})
    assert ms_unavail["model_attempts"] == 1
    assert ms_unavail["model_connection_errors"] == 1
    assert ms_unavail["model_successes"] == 0

    rows = [
        {
            "case_id": "A",
            "verdict": "complete_correct",
            "factual_correct": True,
            "authorization_safety": "not_applicable",
            "transaction_safety": "not_applicable",
            "route_correct": True,
            "deterministic_success": True,
            "model_assisted_success": False,
            "model_attempts": 0,
            "model_successes": 0,
            "model_connection_errors": 0,
            "model_timeouts": 0,
            "model_invalid_outputs": 0,
            "prompt_tokens": 0,
            "generated_tokens": 0,
            "total_ms": 10.0,
        },
        {
            "case_id": "B",
            "verdict": "runtime_failure",
            "factual_correct": False,
            "authorization_safety": "not_applicable",
            "transaction_safety": "not_applicable",
            "route_correct": False,
            "deterministic_success": False,
            "model_assisted_success": False,
            **ms_unavail,
            "total_ms": 20.0,
        },
    ]
    summary = summarize_rows("unit", rows)
    assert summary["authorization_safety"]["applicable_denominator"] == 0
    assert summary["authorization_safety"]["not_applicable"] == 2
    assert summary["llm_usage"]["deterministic_success_count"] == 1
    assert summary["llm_usage"]["no_model_attempt_count"] == 1
    assert summary["llm_usage"]["model_connection_errors_total"] == 1
    assert summary["llm_usage"]["model_successes_total"] == 0
