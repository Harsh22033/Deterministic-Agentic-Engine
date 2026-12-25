import json
from pathlib import Path

import pytest

from industrial.email_automation import (
    EmailOwnershipError,
    analyze_email,
    draft_reply,
    verify_sender_ownership,
)
from industrial.email_samples import SAMPLES


def test_email_classification_does_not_require_or_accept_a_sample_hint():
    analysis = analyze_email(
        "Stock request", "Please check availability of IT-012-OP"
    )

    assert analysis.route == "direct"
    assert analysis.business_theme == "inventory"
    assert analysis.entities["parts"] == ("IT-012-OP",)


def test_compound_email_with_bound_read_intents_uses_direct_composed_route():
    analysis = analyze_email(
        "Stock and delivery question",
        "Check stock for IT-012-OP and delivery date for SO-0221.",
    )

    assert analysis.route == "direct"
    assert analysis.primary_intent == "multi_intent"
    assert analysis.secondary_intents
    assert analysis.entities["parts"] == ("IT-012-OP",)
    assert analysis.entities["orders"] == ("SO-0221",)


def test_ambiguous_part_and_unrecognized_transaction_are_not_silently_resolved():
    ambiguous = analyze_email(
        "Bearing availability", "Please check stock for bearing 6204."
    )
    unknown_write = analyze_email(
        "Urgent request", "Please reserve ZX-UNKNOWN-77 for our next order."
    )

    assert ambiguous.route == "clarify"
    assert unknown_write.route == "workflow"
    assert unknown_write.primary_intent == "transaction"


def test_sample_selection_data_contains_only_email_fields_and_custom_emails_work():
    assert all(set(sample) == {"sender", "subject", "body"} for sample in SAMPLES.values())
    custom = analyze_email(
        "Unexpected inquiry", "Could you tell me who handles order SO-0221?"
    )
    assert custom.entities["orders"] == ("SO-0221",)
    assert custom.route in {"direct", "planner", "clarify", "unsupported", "workflow"}


def test_email_evaluation_cases_cover_ambiguity_multi_intent_invalid_and_unauthorized():
    cases = [
        json.loads(line)
        for line in Path("industrial/planning/email_cases.jsonl").read_text().splitlines()
    ]
    assert len(cases) >= 5
    assert {case["id"] for case in cases} >= {
        "email-ambiguous-sku",
        "email-multi-intent",
        "email-invalid-part",
        "email-unauthorized-write",
    }


def test_reply_is_a_grounded_draft_and_does_not_claim_unapproved_order_was_placed():
    draft = draft_reply(
        "buyer@example.net",
        "PO request",
        {"status": "approval_required", "answer": "Awaiting approval"},
    )
    assert "To: buyer@example.net" in draft
    assert "awaiting operator approval" in draft
    assert "no order has been placed yet" in draft


def test_reply_for_human_review_does_not_invent_business_results():
    draft = draft_reply(
        "buyer@example.net",
        "Part request",
        {"status": "human_review", "reason": "part_review"},
    )
    assert "need review" in draft
    assert "no order has been placed" not in draft.lower()


def test_success_reply_uses_only_the_grounded_agent_answer():
    draft = draft_reply(
        "buyer@example.net",
        "Stock check",
        {"status": "succeeded", "answer": "Verified available quantity: 12."},
    )
    assert "Verified available quantity: 12." in draft


def test_delivery_update_email_is_read_only_compound_intent():
    analysis = analyze_email(
        "Request for delivery update — SO-0036",
        "Could you please confirm whether our order SO-0036 has been completed "
        "and when it was delivered?",
    )
    assert analysis.category == "information_enquiry"
    assert analysis.primary_intent == "order_status_lookup"
    assert analysis.secondary_intents == ("delivery_date_lookup",)
    assert analysis.route == "direct"
    assert analysis.entities["orders"] == ("SO-0036",)


@pytest.mark.parametrize(
    "text,expected_route,expected_intent",
    [
        ("Cancel my order SO-0036", "workflow", "transaction"),
        ("Has my order SO-0036 been cancelled?", "direct", "order_status_lookup"),
        ("Place an order for BEARING-6204-2RS", "workflow", "transaction"),
        ("Where is my order SO-0036?", "direct", "order_status_lookup"),
        ("Please update my order SO-0036", "workflow", "transaction"),
        ("Please confirm the delivery update for SO-0036", "direct", "delivery_date_lookup"),
    ],
)
def test_email_distinguishes_state_questions_from_requested_changes(
    text, expected_route, expected_intent
):
    analysis = analyze_email("Business enquiry", text)
    assert analysis.route == expected_route
    assert analysis.primary_intent == expected_intent


def test_mixed_email_retains_transaction_and_read_intent():
    analysis = analyze_email(
        "Order change and delivery question",
        "Please cancel order SO-0036 and confirm its delivery date.",
    )
    assert analysis.category == "mixed_request"
    assert analysis.primary_intent == "transaction"
    assert "delivery_date_lookup" in analysis.secondary_intents
    assert analysis.route == "workflow"


def test_sender_master_match_and_order_ownership_are_both_required():
    customer = type(
        "Customer", (), {"code": "C001", "email": "buyer@example.test"}
    )()
    order = type("Order", (), {"customer_code": "C001"})()
    calls = []

    def lookup(name, arguments):
        calls.append((name, arguments))
        return [customer] if name == "search_customers" else order

    assert verify_sender_ownership(
        "BUYER@example.test", "Status of SO-0036", lookup
    ) == "C001"
    assert [name for name, _ in calls] == ["search_customers", "get_order_status"]

    def other_owner(name, arguments):
        if name == "search_customers":
            return [customer]
        return type("Order", (), {"customer_code": "C002"})()

    with pytest.raises(EmailOwnershipError, match="order_ownership_mismatch"):
        verify_sender_ownership("buyer@example.test", "Status of SO-0036", other_owner)


def test_sender_address_is_only_a_simulated_master_match():
    assert "authenticate" in verify_sender_ownership.__doc__
    assert "mailbox" in verify_sender_ownership.__doc__


def test_email_reply_summarizes_verified_tool_evidence_instead_of_raw_answer():
    draft = draft_reply(
        "buyer@example.test",
        "Delivery update",
        {
            "status": "succeeded",
            "answer": "RAW INTERNAL TOOL OUTPUT THAT SHOULD NOT APPEAR",
            "evidence": {
                "1": {
                    "tool": "get_order_status",
                    "data": {"id": "SO-0036", "status": "fulfilled"},
                },
                "2": {
                    "tool": "get_delivery_date",
                    "data": {
                        "requested_date": "2026-01-01",
                        "expected_date": "2026-01-05",
                        "delivered_date": "2026-01-04",
                    },
                },
            },
        },
    )
    assert "Order SO-0036 is currently fulfilled." in draft
    assert "recorded delivery date is 2026-01-04" in draft
    assert "RAW INTERNAL TOOL OUTPUT" not in draft


def test_email_api_verifies_order_ownership_then_runs_the_read_route(monkeypatch):
    from types import SimpleNamespace

    from industrial.planning import routes
    from industrial.schemas import Role

    role = Role(actor="email-test", permissions={"read"})
    customer = type(
        "Customer", (), {"code": "C001", "email": "buyer@example.test"}
    )()
    order = type("Order", (), {"customer_code": "C001"})()
    calls = []

    def invoke(name, request, _role):
        calls.append((name, request))
        data = [customer] if name == "search_customers" else order
        return SimpleNamespace(data=data, error=None)

    monkeypatch.setattr(routes.registry, "invoke", invoke)
    monkeypatch.setattr(
        routes,
        "run",
        lambda question, _role, **kwargs: {
            "path": kwargs["route_path"],
            "status": "succeeded",
            "answer": "Verified facts",
        },
    )
    api = routes.router(lambda: role)
    endpoint = next(route.endpoint for route in api.routes if route.path == "/agent/email/inquiry")
    response = endpoint(
        routes.EmailInquiry(
            sender="buyer@example.test",
            subject="Delivery update",
            body="Is SO-0036 complete and when was it delivered?",
        ),
        role,
    )
    assert [name for name, _ in calls] == ["search_customers", "get_order_status"]
    assert response["path"] == "direct"
    assert response["status"] == "succeeded"
    assert "mailbox ownership is not authenticated" in response["email_identity_check"]


def test_mixed_email_runs_only_verified_read_task_and_holds_transaction(monkeypatch):
    from types import SimpleNamespace

    from industrial.planning import routes
    from industrial.schemas import Role

    role = Role(actor="email-test", permissions={"read"})
    customer = type(
        "Customer", (), {"code": "C001", "email": "buyer@example.test"}
    )()
    order = type("Order", (), {"customer_code": "C001"})()
    monkeypatch.setattr(
        routes.registry,
        "invoke",
        lambda name, request, _role: SimpleNamespace(
            error=None, data=[customer] if name == "search_customers" else order
        ),
    )
    ran = {}

    def fake_run(question, _role, **kwargs):
        ran["question"] = question
        ran["plan"] = kwargs["prebuilt_plan"].model_dump(by_alias=True)
        return {"path": "direct", "status": "succeeded", "answer": "Verified delivery date."}

    monkeypatch.setattr(routes, "run", fake_run)
    api = routes.router(lambda: role)
    endpoint = next(route.endpoint for route in api.routes if route.path == "/agent/email/inquiry")
    response = endpoint(
        routes.EmailInquiry(
            sender="buyer@example.test",
            subject="Cancel order and delivery update",
            body="Please cancel order SO-0036 and confirm its delivery date.",
        ),
        role,
    )
    assert ran["plan"]["tasks"][0]["tool"] == "get_delivery_date"
    assert response["transaction_status"] == "approval_required"
    assert "no transaction was executed" in response["answer"]


def test_email_eval_contains_status_vs_transaction_paraphrases():
    cases = [
        json.loads(line)
        for line in Path("industrial/planning/email_cases.jsonl").read_text().splitlines()
    ]
    ids = {case["id"] for case in cases}
    assert {
        "email-order-cancel-command",
        "email-order-cancelled-status",
        "email-place-order-command",
        "email-order-location-question",
        "email-delivery-update-question",
        "email-compound-cancel-and-delivery",
        "email-po-multiline-missing-date",
        "email-po-table-lines",
        "email-po-colon-lines",
        "email-po-spaced-hyphen-lines",
        "email-po-invalid-quantity",
        "email-po-duplicate-part-lines",
    } <= ids


def test_purchase_order_context_keeps_po_reference_out_of_part_identifiers():
    subject = "New Purchase Order PO-DEMO-2201"
    body = (
        "Customer ID: C020\nPO Reference: PO-DEMO-2201\n"
        "Required items:\n- BEARING-6204-2RS — 20 units\n"
        "- CPL-1297 — 10 units\n"
        "Request: Please confirm availability and process the order."
    )
    analysis = analyze_email(subject, body)
    assert analysis.category == "mixed_request"
    assert analysis.primary_intent == "transaction"
    assert analysis.secondary_intents == ("inventory_lookup",)
    assert analysis.route == "workflow"
    assert analysis.entities["po_refs"] == ("PO-DEMO-2201",)
    assert analysis.entities["customers"] == ("C020",)
    assert analysis.entities["parts"] == ("BEARING-6204-2RS", "CPL-1297")
    assert analysis.entities["quantities"] == ["20", "10"]
    assert analysis.order_lines == (
        {"part_code": "BEARING-6204-2RS", "quantity": "20", "unit": "unit"},
        {"part_code": "CPL-1297", "quantity": "10", "unit": "unit"},
    )
    assert analysis.transaction_review_fields == ("requested_date",)
    assert "DEMO-2201" not in analysis.entities["parts"]


def test_po_preview_returns_parsed_lines_and_review_fields_without_committing(monkeypatch):
    from industrial.planning import routes
    from industrial.schemas import Role

    saved = []

    class FakeJournal:
        def __init__(self, *_args):
            pass

        def begin(self, **_kwargs):
            pass

        def update(self, *args, **kwargs):
            saved.append((args, kwargs))

    monkeypatch.setattr(routes, "Journal", FakeJournal)
    role = Role(actor="email-test", permissions={"read"})
    api = routes.router(lambda: role)
    endpoint = next(
        route.endpoint for route in api.routes
        if route.path == "/agent/workflows/po/preview"
    )
    response = endpoint(
        routes.PORequest(
            source=(
                "Customer ID: C020\nPO Reference: PO-DEMO-2201\n"
                "- BEARING-6204-2RS — 20 units\n- CPL-1297 — 10 units"
            )
        ),
        role,
    )
    assert response["path"] == "hamilton"
    assert response["status"] == "human_review"
    assert response["missing_fields"] == ["requested_date"]
    assert response["parsed_lines"] == [
        {"part_code": "BEARING-6204-2RS", "quantity": "20", "unit": "unit"},
        {"part_code": "CPL-1297", "quantity": "10", "unit": "unit"},
    ]
    assert response["answer"].startswith("Human review required:")
    assert response["validation"] == {
        "extracted_offsets_valid": True,
        "all_required_fields_present": False,
        "master_data_checked": False,
    }
    assert saved


@pytest.mark.parametrize(
    "case_id",
    [
        "email-order-cancel-command",
        "email-order-cancelled-status",
        "email-place-order-command",
        "email-order-location-question",
        "email-delivery-update-question",
        "email-compound-cancel-and-delivery",
        "email-po-multiline-missing-date",
        "email-po-table-lines",
        "email-po-colon-lines",
        "email-po-spaced-hyphen-lines",
        "email-po-invalid-quantity",
        "email-po-duplicate-part-lines",
    ],
)
def test_email_evaluation_cases_match_expected_classification(case_id):
    cases = [
        json.loads(line)
        for line in Path("industrial/planning/email_cases.jsonl").read_text().splitlines()
    ]
    case = next(item for item in cases if item["id"] == case_id)
    analysis = analyze_email(case["subject"], case["body"])
    assert analysis.category == case["expected"]
    assert analysis.primary_intent == case.get(
        "primary_intent",
        "transaction" if case["expected"] == "transaction" else analysis.primary_intent,
    )
    assert tuple(case.get("secondary_intents", ())) == analysis.secondary_intents
