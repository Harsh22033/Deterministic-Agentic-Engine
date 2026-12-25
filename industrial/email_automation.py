"""Automatic classification and safe reply drafting for simulated incoming email."""

import re
from dataclasses import asdict, dataclass

from .routing import Route, classify_email, extract, recognized_intents
from .schemas import ShipmentInfo
from .workflows import parsed_po


class EmailOwnershipError(ValueError):
    """The sender cannot be linked safely to the requested customer data."""


def verify_sender_ownership(sender: str, question: str, lookup, *, allow_new_po: bool = False) -> str:
    """Require an exact customer-master email match and order/PO/shipment ownership.

    This only checks the address supplied in the simulation. It does not
    authenticate the sender or prove control of the mailbox.
    When allow_new_po=True (strictly for new-order creation workflow intake),
    a PO reference that does not yet exist on any sales order is allowed after
    sender identity is verified; existing foreign POs remain forbidden.
    """
    entities = extract(question)
    customer_specific = bool(
        entities.orders
        or entities.customers
        or entities.shipments
        or entities.po_refs
        or re.search(
            r"\b(?:my|our)\s+(?:sales\s+)?(?:orders?|pos?|purchase\s+orders?|shipments?)\b",
            question,
            re.IGNORECASE,
        )
    )
    if not customer_specific:
        return ""
    customer_code = _registered_customer(sender, entities, lookup)
    for order_id in entities.orders:
        order = lookup("get_order_status", {"order_id": order_id})
        order = getattr(order, "data", order)
        if order is None or order.customer_code != customer_code:
            raise EmailOwnershipError("order_ownership_mismatch")
    for shipment_id in entities.shipments:
        shipment = lookup("get_shipment_status", {"shipment_id": shipment_id})
        shipment = getattr(shipment, "data", shipment)
        if shipment is None or getattr(shipment, "id", None) != shipment_id:
            raise EmailOwnershipError("shipment_ownership_mismatch")
        order = lookup("get_order_status", {"order_id": shipment.order_id})
        order = getattr(order, "data", order)
        if order is None or order.customer_code != customer_code:
            raise EmailOwnershipError("shipment_ownership_mismatch")
    if entities.po_refs:
        customer_orders = lookup("get_customer_orders", {"customer_code": customer_code})
        customer_orders = getattr(customer_orders, "data", customer_orders) or []
        if any(getattr(o, "customer_code", None) != customer_code for o in customer_orders):
            raise EmailOwnershipError("po_ownership_mismatch")
        for po_ref in entities.po_refs:
            matches = [
                o for o in customer_orders if getattr(o, "customer_po", None) == po_ref
            ]
            if not matches and allow_new_po:
                continue
            if len(matches) != 1:
                raise EmailOwnershipError("po_ownership_mismatch")
            if entities.orders and matches[0].id not in entities.orders:
                raise EmailOwnershipError("po_order_mismatch")
    return customer_code


def _registered_customer(sender, entities, lookup):
    candidates = lookup("search_customers", {"query": sender, "limit": 20})
    candidates = getattr(candidates, "data", candidates)
    if candidates is None:
        raise EmailOwnershipError("sender_not_resolved")
    matches = [
        row
        for row in candidates
        if getattr(row, "active", True) and row.email.casefold() == sender.casefold()
    ]
    if len(matches) != 1:
        raise EmailOwnershipError("sender_not_resolved")
    customer_code = matches[0].code
    if entities.customers and set(entities.customers) != {customer_code}:
        raise EmailOwnershipError("customer_identity_mismatch")
    return customer_code


IDENTITY_NOTICE = (
    "The supplied address is checked against registered contacts. "
    "This simulation does not authenticate the mailbox."
)
REFERENCE_HELP = (
    "We couldn't verify the sender and order together. Please use your registered "
    "email address and include the exact sales order ID or your purchase order reference."
)
MULTIPLE_HELP = (
    "More than one order could match. Please send the exact sales order ID or "
    "purchase order reference, or ask for a list of your pending orders."
)


def classify_transaction_kind(text: str) -> str:
    """Identify fixed Hamilton transaction workflow type for M6 readiness."""
    lower = text.casefold()
    if re.search(r"\b(?:cancel|void|abort|withdraw|call\s+off|cancellation)\b", lower):
        return "cancel_order"
    if re.search(r"\b(?:amend|modify|change|revise|amendment|modification)\b", lower) or re.search(
        r"\bupdate\s+(?:the|my|our|this|that|sales|order|quantity|delivery|so-\d|po-)\b", lower
    ):
        return "amend_order"
    if re.search(r"\b(?:create|place|submit|new\s+purchase\s+order|purchase\s+order|po-)\b", lower):
        return "create_order"
    return "unknown"


def compile_email_business_query(question: str, tasks, customer_code: str):
    """Build a strictly customer_bound BusinessQuery for verified email execution.

    Reuses the shared Workspace BusinessQuery IR and enforce_customer_authorization()
    so email and chat execute through one validated DAG compiler and scheduler.
    """
    from .business_query import bind_reads, enforce_customer_authorization

    query = bind_reads(tasks, question)
    return enforce_customer_authorization(query, customer_code)


def _shipment_facts(order, customer_code, shipment_id, lookup, *, include_tracking=False):
    query = {
        "entity": "shipments",
        "order_id": order.id,
        "customer_code": customer_code,
    }
    if shipment_id:
        query["shipment_id"] = shipment_id
    page = lookup("list_business_records", query)
    if (
        page is None
        or page.total != len(page.records)
        or (shipment_id and page.total != 1)
    ):
        raise EmailOwnershipError("shipment_not_resolved")
    facts = []
    for row in page.records:
        try:
            shipment = ShipmentInfo.model_validate(
                {field: row.get(field) for field in ShipmentInfo.model_fields}
            )
        except ValueError as exc:
            raise EmailOwnershipError("invalid_shipment_record") from exc
        if shipment.order_id != order.id or (
            shipment_id and shipment.id != shipment_id
        ):
            raise EmailOwnershipError("shipment_ownership_mismatch")
        line = f"Shipment {shipment.id} is {shipment.status.replace('_', ' ')}"
        if include_tracking and shipment.tracking_code:
            line += f" (tracking: {shipment.tracking_code})"
        facts.append(line + ".")
        if shipment.delivered_date:
            facts.append(
                f"Recorded delivery date for {shipment.id}: {shipment.delivered_date}."
            )
        elif shipment.status != "cancelled" and shipment.expected_date:
            facts.append(
                f"Expected delivery date for {shipment.id}: {shipment.expected_date}."
            )
    return facts or ["No shipment is recorded for this order."]


def _format_decimal(value) -> str:
    from decimal import Decimal

    dec = Decimal(str(value))
    return format(dec.normalize(), "f") if dec != 0 else "0"


def _order_detail_facts(order, code, shipment_id, topics, lookup, *, include_tracking=False):
    facts = [f"Order {order.id} ({order.customer_po}) is currently {order.status}."]
    if "order_lines_lookup" in topics:
        lines = lookup("get_order_lines", {"order_id": order.id})
        if lines is None:
            raise EmailOwnershipError("order_lines_not_resolved")
        if not lines:
            facts.append(f"No active line items are recorded for {order.id}.")
        else:
            item_parts = []
            for ln in lines:
                outstanding = ln.quantity - ln.shipped
                item_parts.append(
                    f"{ln.part_code}: ordered {_format_decimal(ln.quantity)}, "
                    f"dispatched {_format_decimal(ln.shipped)}, "
                    f"outstanding {_format_decimal(outstanding)}"
                )
            facts.append(f"Items on {order.id}: " + "; ".join(item_parts) + ".")
    if "fulfilment_lookup" in topics:
        fulf = lookup("check_order_fulfilment", {"order_id": order.id})
        if fulf is None:
            raise EmailOwnershipError("fulfilment_not_resolved")
        alloc = "fully allocated" if fulf.fully_allocated else "not fully allocated"
        facts.append(
            f"Fulfilment for {order.id}: ordered {_format_decimal(fulf.ordered)}, "
            f"dispatched {_format_decimal(fulf.shipped)}, "
            f"reserved {_format_decimal(fulf.reserved)}, "
            f"outstanding {_format_decimal(fulf.outstanding)} ({alloc})."
        )
    if shipment_id or "dispatch_lookup" in topics or "shipment_status_lookup" in topics:
        facts.extend(
            _shipment_facts(order, code, shipment_id, lookup, include_tracking=include_tracking)
        )
        if "dispatch_lookup" in topics:
            # Shipment.created_at and SalesOrder.requested_date are not dispatch events.
            facts.append("A confirmed dispatch date is unavailable in our records.")
    elif "delivery_date_lookup" in topics:
        delivery = lookup("get_delivery_date", {"order_id": order.id})
        if delivery is None:
            raise EmailOwnershipError("delivery_not_resolved")
        if delivery.delivered_date:
            facts.append(f"The recorded delivery date is {delivery.delivered_date}.")
        elif delivery.expected_date:
            facts.append(f"The expected delivery date is {delivery.expected_date}.")
        else:
            facts.append("No delivery date has been confirmed.")
    return facts


def _safe_evidence_data(value):
    """Convert Pydantic models / lists to JSON-safe customer-facing dicts (no internal metadata)."""
    if hasattr(value, "model_dump"):
        return value.model_dump(mode="json")
    if isinstance(value, list):
        return [_safe_evidence_data(item) for item in value]
    if isinstance(value, dict):
        return {str(k): _safe_evidence_data(v) for k, v in value.items()}
    return value


_EMAIL_EVIDENCE_TOOLS = frozenset(
    {
        "get_order_status",
        "get_delivery_date",
        "get_order_lines",
        "check_order_fulfilment",
        "get_shipment_status",
        "get_customer_orders",
    }
)


def customer_order_reply(
    route: Route,
    sender: str,
    lookup,
    *,
    evidence_out: list[dict] | None = None,
    question_text: str = "",
) -> str:
    """Resolve an email inquiry only through customer-bound registered reads."""
    entities = route.entities
    code = _registered_customer(sender, entities, lookup)
    # Fail closed if the email explicitly mentions another customer (name or code)
    # so foreign-customer requests are never silently substituted with the sender's records.
    if entities.customers and any(c.upper() != code.upper() for c in entities.customers):
        raise EmailOwnershipError("customer_ownership_mismatch")
    full_text = question_text or str(route.filters.get("question_text") or "")
    if full_text:
        import re as _re

        # Check any multi-word capitalized company phrase anywhere in the email
        # (preposition-independent, e.g. "alongside Other Industrial LLC")
        # against the customer master via read-only search_customers.
        seen_names: set[str] = set()
        for nm in _re.finditer(
            r"\b([A-Z][A-Za-z0-9&.'-]*(?:\s+[A-Z][A-Za-z0-9&.'-]*)+)\b",
            full_text,
        ):
            cand_name = nm.group(1).strip()
            low_name = cand_name.casefold()
            if (
                low_name in seen_names
                or len(cand_name) < 5
                or cand_name.startswith(("PO-", "SO-", "SHIP-", "PUR-", "PROD-", "Re:"))
            ):
                continue
            seen_names.add(low_name)
            hits = lookup("search_customers", {"query": cand_name, "limit": 5})
            hits = getattr(hits, "data", hits) or []
            for row in hits:
                r_code = getattr(row, "code", None)
                r_name = getattr(row, "name", "")
                if r_code and r_code.upper() != code.upper() and low_name in r_name.casefold():
                    raise EmailOwnershipError("customer_ownership_mismatch")
    if evidence_out is not None:
        raw_lookup = lookup

        def tracked_lookup(name: str, values: dict):
            result = raw_lookup(name, values)
            if name in _EMAIL_EVIDENCE_TOOLS and result is not None:
                evidence_out.append(
                    {
                        "tool": name,
                        "arguments": dict(values),
                        "data": _safe_evidence_data(result),
                    }
                )
            return result

        lookup = tracked_lookup
    if route.filters.get("unresolved_reference"):
        raise EmailOwnershipError("invalid_reference")
    if len(entities.shipments) > 1:
        raise EmailOwnershipError("conflicting_references")
    # Multi-order / multi-PO inquiries are supported only when all references
    # belong strictly to the verified sender's account and do not contradict each other.
    explicit_orders = list(entities.orders)
    explicit_pos = list(entities.po_refs)
    shipment_id = next(iter(entities.shipments), None)
    topics = route.filters["topics"]
    include_tracking = "shipment_status_lookup" in topics or bool(shipment_id)
    status = route.filters["status"]

    if shipment_id:
        shipment = lookup("get_shipment_status", {"shipment_id": shipment_id})
        if (
            not shipment
            or shipment.id != shipment_id
            or (explicit_orders and shipment.order_id not in explicit_orders)
        ):
            raise EmailOwnershipError("shipment_ownership_mismatch")
        if shipment.order_id not in explicit_orders:
            explicit_orders.append(shipment.order_id)

    resolved_orders = []
    seen_ids: set[str] = set()
    if explicit_orders:
        for oid in explicit_orders:
            order = lookup("get_order_status", {"order_id": oid})
            if not order or order.id != oid or order.customer_code != code:
                raise EmailOwnershipError("order_ownership_mismatch")
            if order.id not in seen_ids:
                resolved_orders.append(order)
                seen_ids.add(order.id)

    if explicit_pos:
        customer_orders = lookup("get_customer_orders", {"customer_code": code})
        if not customer_orders or any(o.customer_code != code for o in customer_orders):
            raise EmailOwnershipError("po_not_resolved")
        for po in explicit_pos:
            matches = [o for o in customer_orders if o.customer_po == po]
            if len(matches) != 1:
                raise EmailOwnershipError("po_not_resolved")
            matched = matches[0]
            # Fail closed if an email supplies both an order ID and a conflicting PO ref.
            if entities.orders and matched.id not in entities.orders:
                raise EmailOwnershipError("conflicting_references")
            if matched.id not in seen_ids:
                resolved_orders.append(matched)
                seen_ids.add(matched.id)

    if not explicit_orders and not explicit_pos:
        args = {"customer_code": code}
        if status:
            args["status"] = status
        orders = lookup("get_customer_orders", args)
        if orders is None:
            raise EmailOwnershipError("order_not_resolved")
        if any(order.customer_code != code for order in orders):
            raise EmailOwnershipError("order_ownership_mismatch")
        if status:
            allowed = {"open", "reserved"} if status == "pending" else {status}
            orders = [order for order in orders if order.status in allowed]
        if (
            not status
            and route.filters["future_dispatch"]
            and len(orders) > 1
        ):
            # A future dispatch can concern remaining lines of a partially shipped order.
            orders = [
                row for row in orders if row.status in {"open", "reserved", "partial"}
            ]
        # Graceful empty result for verified sender querying a status collection
        # (never raises a misleading ownership error when no ID was violated).
        if not orders:
            if status:
                return f"No matching {status} orders were found for your account."
            raise EmailOwnershipError("order_not_resolved")
        resolved_orders = list(orders)

    if not resolved_orders:
        raise EmailOwnershipError("order_not_resolved")

    # Preserve exact Phase 7 format for single-order non-line/non-fulfilment replies.
    if len(resolved_orders) == 1:
        order = resolved_orders[0]
        if "order_lines_lookup" not in topics and "fulfilment_lookup" not in topics:
            facts = [f"Order {order.id} is currently {order.status}."]
            if shipment_id or "dispatch_lookup" in topics or "shipment_status_lookup" in topics:
                facts.extend(
                    _shipment_facts(order, code, shipment_id, lookup, include_tracking=include_tracking)
                )
                if "dispatch_lookup" in topics:
                    facts.append("A confirmed dispatch date is unavailable in our records.")
            elif "delivery_date_lookup" in topics:
                delivery = lookup("get_delivery_date", {"order_id": order.id})
                if delivery is None:
                    raise EmailOwnershipError("delivery_not_resolved")
                if delivery.delivered_date:
                    facts.append(f"The recorded delivery date is {delivery.delivered_date}.")
                elif delivery.expected_date:
                    facts.append(f"The expected delivery date is {delivery.expected_date}.")
                else:
                    facts.append("No delivery date has been confirmed.")
            return " ".join(facts)
        return " ".join(
            _order_detail_facts(order, code, shipment_id, topics, lookup, include_tracking=include_tracking)
        )

    # Multiple orders: either collection summary or detailed multi-order response
    if not explicit_orders and not explicit_pos and route.scope != "collection":
        raise EmailOwnershipError("multiple_orders")
    if (
        not explicit_orders
        and not explicit_pos
        and "order_lines_lookup" not in topics
        and "fulfilment_lookup" not in topics
        and "delivery_date_lookup" not in topics
        and "shipment_status_lookup" not in topics
    ):
        return " ".join(
            f"Order {order.id} ({order.customer_po}) is {order.status}."
            for order in resolved_orders
        )
    sections = []
    for order in resolved_orders:
        sections.append(
            " ".join(
                _order_detail_facts(order, code, shipment_id, topics, lookup, include_tracking=include_tracking)
            )
        )
    return " ".join(sections)


@dataclass(frozen=True)
class EmailAnalysis:
    category: str
    business_theme: str
    primary_intent: str
    secondary_intents: tuple[str, ...]
    route: str
    route_reason: str | None
    entities: dict
    filters: dict | None
    order_lines: tuple[dict, ...]
    transaction_review_fields: tuple[str, ...]
    transaction_kind: str | None = None


def analyze_email(subject: str, body: str) -> EmailAnalysis:
    """Classify only supplied email content; no sample/category hint is accepted."""

    class Email:
        pass

    payload = Email()
    payload.subject = subject
    payload.body = body
    result: Route = classify_email(payload)
    question = f"{subject}\n{body}"
    intents = (
        ()
        if result.operation == "customer_order_inquiry"
        else recognized_intents(question, result.entities)
    )
    entities = asdict(result.entities)
    entities["quantities"] = [str(value) for value in result.entities.quantities]
    entities["dates"] = [value.isoformat() for value in result.entities.dates]
    order_lines = ()
    review_fields = ()
    if result.path == "workflow" and result.entities.po_refs:
        try:
            parsed = parsed_po(question)
        except ValueError:
            review_fields = ("source_format",)
        else:
            order_lines = tuple(
                {
                    "part_code": line.part_code,
                    "quantity": str(line.quantity),
                    "unit": line.unit,
                }
                for line in parsed.lines
            )
            entities["quantities"] = [str(line.quantity) for line in parsed.lines]
            review_fields = parsed.missing_fields
    theme = (
        "orders"
        if result.entities.orders and result.entity == "multi_entity"
        else result.entity or "general_business"
    )
    category = (
        "transaction"
        if result.path == "workflow" and not intents
        else "mixed_request"
        if result.path == "workflow"
        else "information_enquiry"
    )
    intent_names = {
        "get_order_status": "order_status_lookup",
        "get_delivery_date": "delivery_date_lookup",
        "check_inventory": "inventory_lookup",
        "get_customer": "customer_lookup",
        "get_shipment_status": "shipment_status_lookup",
        "get_order_lines": "order_lines_lookup",
        "get_customer_orders": "customer_orders_lookup",
        "check_order_inventory_sufficiency": "fulfilment_assessment",
    }
    recognized = list(
        dict.fromkeys(
            intent_names.get(intent.tool, intent.operation) for intent in intents
        )
    )
    primary = (
        "transaction"
        if result.path == "workflow"
        else "multi_intent"
        if len(recognized) > 1 and intents[0].tool != "get_order_status"
        else recognized[0]
        if recognized
        else "clarification"
        if result.path == "clarify"
        else result.intent
    )
    if result.operation == "customer_order_inquiry":
        primary = result.intent
        recognized = result.filters["topics"]
    secondary = [name for name in recognized if name != primary]
    if result.path == "workflow" and intents:
        secondary = recognized

    return EmailAnalysis(
        category=category,
        business_theme=theme,
        primary_intent=primary,
        secondary_intents=tuple(secondary),
        route=result.path,
        route_reason=result.reason,
        entities=entities,
        filters=result.filters,
        order_lines=order_lines,
        transaction_review_fields=review_fields,
        transaction_kind=classify_transaction_kind(question) if result.path == "workflow" else None,
    )


def draft_reply(sender: str, subject: str, response: dict) -> str:
    """Create a non-sending, grounded reply via the shared response renderer."""
    from .response_renderer import render_email_reply

    rendered = render_email_reply(
        sender,
        subject,
        response,
        inquiry_summary=_grounded_email_summary(response),
    )
    return rendered.email_body or rendered.answer


def _grounded_email_summary(response: dict) -> str:
    """Render only concise customer-safe facts found in verified tool outputs."""
    if response.get("operation") == "customer_order_inquiry" and response.get("answer"):
        return ""
    facts = []
    for result in response.get("evidence", {}).values():
        if result.get("partial"):
            continue
        tool = result.get("tool")
        data = result.get("data")
        if tool == "get_order_lines" and isinstance(data, list):
            if not data:
                facts.append("No active line items are recorded.")
            else:
                items = [
                    f"{ln['part_code']}: ordered {_format_decimal(ln['quantity'])}, "
                    f"dispatched {_format_decimal(ln['shipped'])}, "
                    f"outstanding {_format_decimal(float(ln['quantity']) - float(ln['shipped']))}"
                    for ln in data
                    if isinstance(ln, dict) and ln.get("part_code")
                ]
                if items:
                    facts.append("Order items: " + "; ".join(items) + ".")
            continue
        rows = data if isinstance(data, list) else [data]
        for row in rows:
            if not isinstance(row, dict):
                continue
            if tool == "get_order_status" and row.get("id") and row.get("status"):
                facts.append(f"Order {row['id']} is currently {row['status']}.")
            elif tool == "get_delivery_date":
                delivered = row.get("delivered_date")
                expected = row.get("expected_date")
                if delivered:
                    facts.append(f"The recorded delivery date is {delivered}.")
                elif expected:
                    facts.append(f"The current expected delivery date is {expected}.")
                else:
                    facts.append("A delivery date is not currently recorded.")
            elif tool == "check_order_fulfilment" and row.get("order_id"):
                alloc = "fully allocated" if row.get("fully_allocated") else "not fully allocated"
                facts.append(
                    f"Fulfilment for {row['order_id']}: ordered {_format_decimal(row.get('ordered', 0))}, "
                    f"dispatched {_format_decimal(row.get('shipped', 0))}, "
                    f"outstanding {_format_decimal(row.get('outstanding', 0))} ({alloc})."
                )
            elif tool == "get_shipment_status" and row.get("id"):
                tracking = f" (tracking: {row['tracking_code']})" if row.get("tracking_code") else ""
                facts.append(
                    f"Shipment {row['id']} is {str(row.get('status', '')).replace('_', ' ')}{tracking}."
                )
                if row.get("delivered_date"):
                    facts.append(f"Recorded delivery date for {row['id']}: {row['delivered_date']}.")
                elif row.get("status") != "cancelled" and row.get("expected_date"):
                    facts.append(f"Expected delivery date for {row['id']}: {row['expected_date']}.")
            elif tool == "check_inventory" and row.get("part_code"):
                facts.append(
                    f"Available stock for {row['part_code']}: {row.get('available', 'unavailable')}."
                )
            elif tool == "get_customer_orders" and row.get("id") and row.get("status"):
                po_part = f" ({row['customer_po']})" if row.get("customer_po") else ""
                facts.append(f"Order {row['id']}{po_part} is {row['status']}.")
            elif isinstance(data, dict) and "records" in data:
                total = data.get("total", len(data["records"]))
                shown = len(data["records"])
                suffix = f" (showing {shown} of {total})" if total > shown else ""
                facts.append(f"We found {total} matching records{suffix}.")
                break
            elif isinstance(data, dict) and "rows" in data:
                total = data.get("total", len(data["rows"]))
                shown = len(data["rows"])
                suffix = f" (showing {shown} of {total})" if total > shown else ""
                facts.append(f"We found {total} matching records{suffix}.")
                break
    if facts:
        return "Thank you for your message. " + " ".join(dict.fromkeys(facts))
    return (
        response.get("answer")
        or "We could not verify enough information to answer this request."
    )
