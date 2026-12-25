from decimal import Decimal
from uuid import uuid4

import pytest

from industrial.approval import issue, verify
from industrial.planning import routes
from industrial.registry import Result as ToolResult
from industrial.schemas import (
    CreateOrder,
    CustomerInfo,
    OrderInfo,
    PartInfo,
    Role,
)
from industrial.schemas import Stock as StockSchema
from industrial.workflows import (
    parsed_po,
    po_workflow,
    sender_verified,
    source_verified,
)

SOURCE = "Customer: C001\nPO: PO-DEMO-01\nDelivery Date: 2030-01-01\nPart: BEARING-6204-2RS x 2"


class Result:
    error = None

    def __init__(self, data):
        self.data = data


class Stock:
    available = Decimal(10)


def lookup(name, args):
    return Result(
        []
        if name == "get_customer_orders"
        else Stock()
        if name == "check_inventory"
        else {"code": args.get("customer_code", args.get("part_code"))}
    )


def test_hamilton_po_builds_source_evidenced_proposal():
    result = po_workflow(SOURCE, lookup)
    assert result["source_verified"]
    assert result["payload"]["lines"] == [
        {"part_code": "BEARING-6204-2RS", "quantity": "2"}
    ]
    assert all(
        SOURCE[e["start"] : e["end"]] == e["value"] for e in result["source_evidence"]
    )
    assert result["inventory"][0]["enough"]
    assert result["parsed_lines"] == [
        {"part_code": "BEARING-6204-2RS", "quantity": "2", "unit": "unit"}
    ]
    transaction = CreateOrder.model_validate(
        result["payload"]
        | {"idempotency_key": "po-" + result["payload_sha256"][:48]}
    )
    assert transaction.customer_code == "C001"
    assert transaction.lines[0].part_code == "BEARING-6204-2RS"
    assert "warehouse_code" not in result["payload"]


def test_po_preview_to_approval_uses_one_canonical_signed_payload(monkeypatch):
    role = Role(actor="offline-operator", permissions={"read", "orders:write"})
    signing_key = "offline-test-signing-key-32-chars-minimum!"
    sender = "orders1@customer.example"
    created = []
    records = {}
    calls = []

    customer = CustomerInfo(
        code="C001", name="Test Customer", email=sender, active=True
    )
    part = PartInfo(
        code="BEARING-6204-2RS",
        name="Sealed bearing",
        category="bearing",
        supplier_code="SUP-001",
        unit_price=Decimal("12.50"),
        lead_days=3,
        active=True,
    )

    def invoke(name, payload, principal):
        calls.append((name, payload, principal))
        assert principal.actor == role.actor
        if name == "create_order":
            assert "orders:write" in principal.permissions
            request = CreateOrder.model_validate(payload)
            assert "warehouse_code" not in payload
            result = ToolResult[OrderInfo](
                execution_id=str(uuid4()),
                data=OrderInfo(
                    id="SO-OFFLINE-001",
                    customer_code=request.customer_code,
                    customer_po=request.customer_po,
                    warehouse_code="WH-01",
                    status="reserved",
                    version=1,
                    requested_date=request.requested_date,
                ),
            )
            created.append((request, result))
            return result
        if name == "get_order_status" and created:
            return ToolResult(execution_id=str(uuid4()), data=created[-1][1].data)
        if name == "get_order_lines" and created:
            from industrial.schemas import LineInfo

            return ToolResult(
                execution_id=str(uuid4()),
                data=[
                    LineInfo(
                        part_code=line.part_code,
                        quantity=line.quantity,
                        shipped=Decimal(0),
                        unit_price=Decimal("12.50"),
                    )
                    for line in created[-1][0].lines
                ],
            )
        data = {
            "get_customer": customer,
            "get_customer_orders": [],
            "get_part": part,
            "check_inventory": StockSchema(
                part_code="BEARING-6204-2RS",
                on_hand=Decimal(10),
                reserved=Decimal(0),
                available=Decimal(10),
            ),
        }[name]
        return ToolResult(execution_id=str(uuid4()), data=data)

    def lookup_replay(name, payload, principal):
        assert name == "create_order"
        assert "warehouse_code" not in payload
        if not created:
            return None
        return ToolResult[OrderInfo](
            execution_id=str(uuid4()),
            data=created[0][1].data,
            replayed=True,
        )

    class MemoryJournal:
        def __init__(self, run_id, actor):
            self.run_id = run_id
            self.actor = actor

        def begin(self, **values):
            records[self.run_id] = values

        def read(self):
            return records.get(self.run_id)

        def update(self, status, **values):
            records.setdefault(self.run_id, {}).update(values | {"status": status})

    monkeypatch.setattr(routes.registry, "invoke", invoke)
    monkeypatch.setattr(routes.registry, "lookup_replay", lookup_replay)
    monkeypatch.setattr(routes, "Journal", MemoryJournal)
    monkeypatch.setattr(routes, "secret", lambda name: signing_key if name == "APPROVAL_SIGNING_SECRET" else None)
    monkeypatch.setattr(routes, "run", lambda *args, **kwargs: pytest.fail("LLM invoked"))
    endpoints = {route.path: route.endpoint for route in routes.router(lambda: role).routes}
    preview = endpoints["/agent/workflows/po/preview"]
    approve = endpoints["/agent/workflows/po/approve"]

    prepared = preview(routes.PORequest(source=SOURCE, sender=sender), role=role)
    assert prepared["request_id"] == prepared["execution_id"]
    assert "run_id" not in prepared
    expected = po_workflow(SOURCE, lookup)
    assert prepared["payload"] == expected["payload"]
    assert verify(
        prepared["approval_token"],
        expected["payload"],
        SOURCE,
        signing_key,
        identity=sender,
        workflow="create_order",
        operator=role.actor,
    )
    approval = routes.POApproval(
        source=SOURCE,
        sender=sender,
        run_id=prepared["request_id"],
        approval_token=prepared["approval_token"],
    )
    first = approve(approval, role=role)
    assert first["status"] == "succeeded"
    assert len(created) == 1
    request = created[0][0]
    assert request.idempotency_key == "po-" + expected["payload_sha256"][:48]
    assert len(request.lines) == 1 and request.lines[0].part_code == "BEARING-6204-2RS"
    replay = approve(approval, role=role)
    assert replay["status"] == "succeeded" and replay["result"]["replayed"]
    assert len(created) == 1

    # Authentication failure wins over duplicate-PO or inventory review and
    # performs no business repository reads or write invocation.
    calls_before_reject = len(calls)
    expired_token = issue(expected["payload"], SOURCE, signing_key, now=0, identity=sender)
    modified_requests = (
        routes.POApproval(
            source=SOURCE.replace("x 2", "x 3"),
            sender=sender,
            approval_token=prepared["approval_token"],
        ),
        routes.POApproval(
            source=SOURCE,
            sender="different@customer.example",
            approval_token=prepared["approval_token"],
        ),
        routes.POApproval(
            source=SOURCE,
            sender=sender,
            approval_token="malformed-" + "x" * 120,
        ),
        routes.POApproval(
            source=SOURCE,
            sender=sender,
            approval_token=expired_token,
        ),
        routes.POApproval(
            source="Customer: C001\nPO: PO-DEMO-01",
            sender=sender,
            approval_token=prepared["approval_token"],
        ),
    )
    for modified in modified_requests:
        with pytest.raises(routes.HTTPException) as exc:
            approve(modified, role=role)
        assert exc.value.status_code == 409
        assert len(created) == 1
        assert len(calls) == calls_before_reject

    # A previously signed payload that included the removed warehouse field
    # is rejected after current source/master validation.
    legacy_source = SOURCE.replace("PO-DEMO-01", "PO-DEMO-LEGACY")
    legacy = po_workflow(legacy_source, lookup)
    legacy_payload = legacy["payload"] | {"warehouse_code": "WH-01"}
    old_token = issue(legacy_payload, legacy_source, signing_key, identity=sender)
    with pytest.raises(routes.HTTPException) as exc:
        approve(
            routes.POApproval(
                source=legacy_source,
                sender=sender,
                approval_token=old_token,
            ),
            role=role,
        )
    assert exc.value.status_code == 409
    assert len(created) == 1
    assert len(calls) == calls_before_reject
    assert all(name != "run" for name, *_ in calls)


def test_exact_sku_and_source_modification_rejected():
    parsed = parsed_po(SOURCE)
    assert parsed.lines[0].part_code == "BEARING-6204-2RS"
    assert not source_verified(
        parsed, SOURCE.replace("BEARING-6204-2RS", "BEARING-6204-ZZ")
    )


@pytest.mark.parametrize(
    "line_block,expected",
    [
        (
            "Required items:\n- BEARING-6204-2RS — 20 units\n- CPL-1297 — 10 units",
            [("BEARING-6204-2RS", "20", "unit"), ("CPL-1297", "10", "unit")],
        ),
        (
            "Part: BEARING-6204-2RS: 20 each\nSKU: CPL-1297: 10 pcs",
            [("BEARING-6204-2RS", "20", "unit"), ("CPL-1297", "10", "unit")],
        ),
        (
            "| Part Code | Qty | UOM |\n| --- | --- | --- |\n| BEARING-6204-2RS | 20 | units |\n| CPL-1297 | 10 | pcs |",
            [("BEARING-6204-2RS", "20", "unit"), ("CPL-1297", "10", "unit")],
        ),
        (
            "- BEARING-6204-2RS - 20 units\n- CPL-1297 – 10 units",
            [("BEARING-6204-2RS", "20", "unit"), ("CPL-1297", "10", "unit")],
        ),
    ],
)
def test_po_parser_preserves_multiline_lines_uom_and_source_evidence(line_block, expected):
    source = (
        "Customer ID: C020\nPO Reference: PO-DEMO-2201\n"
        "Delivery Date: 2027-02-01\n" + line_block
    )
    parsed = parsed_po(source)
    assert parsed.missing_fields == ()
    assert [
        (line.part_code, str(line.quantity), line.unit) for line in parsed.lines
    ] == expected
    assert source_verified(parsed, source)
    assert any(item.field == "lines.0.unit" and item.value in {"units", "each", "pcs"} for item in parsed.evidence)


def test_po_parser_keeps_lines_for_review_when_required_header_is_missing():
    source = (
        "Customer ID: C020\nPO Reference: PO-DEMO-2201\n"
        "- BEARING-6204-2RS — 20 units\n- CPL-1297 — 10 units"
    )
    parsed = parsed_po(source)
    assert parsed.missing_fields == ("requested_date",)
    assert [(line.part_code, line.quantity) for line in parsed.lines] == [
        ("BEARING-6204-2RS", Decimal(20)),
        ("CPL-1297", Decimal(10)),
    ]


def test_po_context_extracts_reference_and_customer_without_colon_headers():
    parsed = parsed_po(
        "Subject: New Purchase Order PO-DEMO-2201\n"
        "Customer C020\nDelivery Date: 2027-02-01\n"
        "BEARING-6204-2RS — 20 units"
    )
    assert parsed.customer_code == "C020"
    assert parsed.customer_po == "PO-DEMO-2201"
    assert parsed.missing_fields == ()


def test_po_parser_routes_duplicate_lines_and_invalid_quantities_to_review():
    duplicate = parsed_po(
        SOURCE + "\nPart: BEARING-6204-2RS — 3 units"
    )
    assert "duplicate_part_lines" in duplicate.missing_fields
    invalid = parsed_po(
        SOURCE.replace("Part: BEARING-6204-2RS x 2", "Part: BEARING-6204-2RS — many units")
    )
    assert "lines" in invalid.missing_fields
    zero = parsed_po(SOURCE.replace("x 2", "— 0 units"))
    assert "invalid_quantity" in zero.missing_fields
    bad_date = parsed_po(SOURCE.replace("2030-01-01", "2030-02-31"))
    assert "invalid_requested_date" in bad_date.missing_fields
    ambiguous = parsed_po(
        "Customer ID: C020\nPO Reference: PO-DEMO-AMB-01\n"
        "Delivery Date: 2027-02-01\n"
        "BEARING-6204-2RS or BEARING-6204-ZZ — 2 units\n"
        "CPL-1297 — 1 unit"
    )
    assert "ambiguous_part_identifier" in ambiguous.missing_fields


def test_po_parser_preserves_uom_but_workflow_rejects_non_unit_quantities():
    source = SOURCE.replace("x 2", "— 2 pairs")
    parsed = parsed_po(source)
    assert parsed.lines[0].unit == "pair"
    assert "unsupported_unit" in parsed.missing_fields
    with pytest.raises(ValueError, match="missing_unsupported_unit"):
        po_workflow(source, lookup)


def test_duplicate_po_routes_to_review():
    def duplicate(name, args):
        if name == "get_customer_orders":
            return Result([type("Order", (), {"customer_po": "PO-DEMO-01"})()])
        return lookup(name, args)

    with pytest.raises(ValueError, match="duplicate_po_review"):
        po_workflow(SOURCE, duplicate)


def test_approval_is_bound_to_payload_and_source_and_expires():
    payload = {"customer_code": "C001", "part": "BEARING-6204-2RS"}
    token = issue(payload, SOURCE, "test-secret", now=100)
    assert verify(token, payload, SOURCE, "test-secret", now=200)
    assert not verify(
        token, {**payload, "part": "BEARING-6204"}, SOURCE, "test-secret", now=200
    )
    assert not verify(token, payload, SOURCE + " changed", "test-secret", now=200)
    assert not verify(token, payload, SOURCE, "test-secret", now=701)


def test_approval_for_email_is_bound_to_sender_identity():
    payload = {"customer_code": "C001", "customer_po": "PO-EMAIL-901"}
    token = issue(
        payload,
        SOURCE,
        "test-secret",
        now=100,
        identity="orders1@customer.example",
    )
    assert verify(
        token,
        payload,
        SOURCE,
        "test-secret",
        now=200,
        identity="ORDERS1@customer.example",
    )
    assert not verify(
        token,
        payload,
        SOURCE,
        "test-secret",
        now=200,
        identity="outside@example.net",
    )


@pytest.mark.parametrize(
    "sender,valid",
    [
        ("orders1@customer.example", True),
        ("ORDERS1@CUSTOMER.EXAMPLE", True),
        ("outside@example.net", False),
    ],
)
def test_email_sender_must_match_customer_master(sender, valid):
    customer = type("Customer", (), {"email": "orders1@customer.example"})()

    def customer_lookup(name, args):
        assert name == "get_customer"
        assert args == {"customer_code": "C001"}
        return Result(customer)

    if valid:
        assert sender_verified(parsed_po(SOURCE), sender, customer_lookup)
    else:
        with pytest.raises(ValueError, match="sender_customer_mismatch"):
            sender_verified(parsed_po(SOURCE), sender, customer_lookup)
