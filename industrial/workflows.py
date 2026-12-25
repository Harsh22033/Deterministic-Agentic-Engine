"""Hamilton DAGs for source-checked order proposals and controlled actions."""

import hashlib
import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from hamilton import driver


@dataclass(frozen=True)
class Evidence:
    field: str
    value: str
    start: int
    end: int
    quote: str


@dataclass(frozen=True)
class ParsedOrderLine:
    part_code: str
    quantity: Decimal
    unit: str


@dataclass(frozen=True)
class ParsedPO:
    customer_code: str | None
    customer_po: str | None
    requested_date: date | None
    lines: tuple[ParsedOrderLine, ...]
    evidence: tuple[Evidence, ...]
    missing_fields: tuple[str, ...]


def parsed_po(source: str) -> ParsedPO:
    """Parse common labeled, bullet and table PO layouts with source offsets."""
    fields = {}
    missing_fields = []
    for label, pattern in (
        ("customer_code", r"Customer(?:\s+(?:ID|Code))?\s*[:#-]?\s*(C\d{3})"),
        (
            "customer_po",
            r"(?:PO(?:\s+(?:Reference|Ref|Number|No\.))?|Purchase Order(?:\s+(?:Reference|Ref|Number|No\.))?)\s*[:#-]?\s*(PO-[A-Za-z0-9-]+)",
        ),
        (
            "requested_date",
            r"(?:Requested\s+)?(?:Delivery|Required)\s+Date:\s*(20\d{2}-\d{2}-\d{2})",
        ),
    ):
        match = re.search(pattern, source, re.IGNORECASE)
        if not match:
            missing_fields.append(label)
        else:
            fields[label] = (match.group(1), match.start(1), match.end(1))
    evidence = []
    values = {}
    for field, (value, start, end) in fields.items():
        evidence.append(Evidence(field, value, start, end, source[start:end]))
        values[field] = value
    lines = []
    line_evidence = []
    unit_aliases = {
        "unit": "unit", "units": "unit", "each": "unit", "ea": "unit",
        "pc": "unit", "pcs": "unit", "piece": "unit", "pieces": "unit",
        "pair": "pair", "pairs": "pair", "set": "set", "sets": "set",
    }

    def add_line(code, quantity, raw_unit, code_start, quantity_start, unit_start=None):
        unit = unit_aliases.get(raw_unit.casefold(), raw_unit.casefold()) if raw_unit else "unit"
        parsed_quantity = Decimal(quantity)
        normalized = parsed_quantity.normalize()
        # Match PostgreSQL Numeric(15, 3) / schemas.Quantity exactly:
        # finite, positive, <= 3 fractional digits, <= 12 integer digits, <= 15 total digits.
        if (
            not parsed_quantity.is_finite()
            or parsed_quantity <= 0
            or (
                (frac_digits := max(0, -normalized.as_tuple().exponent)) > 3
                or (
                    len(normalized.as_tuple().digits) + max(0, normalized.as_tuple().exponent)
                    - frac_digits
                ) > 12
                or len(normalized.as_tuple().digits) > 15
            )
        ):
            missing_fields.append("invalid_quantity")
        if unit != "unit":
            missing_fields.append("unsupported_unit")
        index = len(lines)
        lines.append(ParsedOrderLine(code, parsed_quantity, unit))
        line_evidence.extend((
            Evidence(
                f"lines.{index}.part_code", code, code_start,
                code_start + len(code), source[code_start:code_start + len(code)],
            ),
            Evidence(
                f"lines.{index}.quantity", quantity, quantity_start,
                quantity_start + len(quantity), source[quantity_start:quantity_start + len(quantity)],
            ),
        ))
        if raw_unit and unit_start is not None:
            line_evidence.append(Evidence(
                f"lines.{index}.unit", raw_unit, unit_start,
                unit_start + len(raw_unit), source[unit_start:unit_start + len(raw_unit)],
            ))

    # Markdown and plain text tables: identify columns from header labels.
    table_header = None
    offset = 0
    for raw_line in source.splitlines(keepends=True):
        line = raw_line.rstrip("\r\n")
        if "|" in line:
            cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
            normalized = [cell.casefold() for cell in cells]
            part_index = next((i for i, cell in enumerate(normalized) if any(k in cell for k in ("part", "sku", "item"))), None)
            quantity_index = next((i for i, cell in enumerate(normalized) if cell in {"qty", "quantity", "amount"}), None)
            if part_index is not None and quantity_index is not None:
                unit_index = next((i for i, cell in enumerate(normalized) if cell in {"unit", "uom", "unit of measure"}), None)
                table_header = (part_index, quantity_index, unit_index)
            elif table_header and cells and not all(set(cell) <= {"-", ":"} for cell in cells):
                part_index, quantity_index, unit_index = table_header
                if max(part_index, quantity_index, unit_index or 0) < len(cells):
                    code = cells[part_index]
                    quantity = cells[quantity_index]
                    raw_unit = cells[unit_index] if unit_index is not None else ""
                    if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/+]*(?:-[A-Za-z0-9._/+]+)+", code) and re.fullmatch(r"\d+(?:\.\d{1,3})?", quantity):
                        code_local = line.find(code)
                        quantity_local = line.find(quantity, code_local + len(code))
                        code_start = offset + code_local
                        quantity_start = offset + quantity_local
                        unit_start = offset + line.find(raw_unit, quantity_local + len(quantity)) if raw_unit else None
                        add_line(code, quantity, raw_unit, code_start, quantity_start, unit_start)
        offset += len(raw_line)

    # One item per line, with optional labels, bullets, separators and UOM.
    item_pattern = re.compile(
        r"^\s*(?:[-*•]\s*)?(?:(?:part|sku|item)(?:\s+code)?\s*:\s*)?"
        r"(?P<code>[A-Za-z0-9][A-Za-z0-9._/+]*(?:-[A-Za-z0-9._/+]+)+)"
        r"(?:\s*(?:x|qty\s*=)\s*|\s*[-:–—]\s*|\s+)"
        r"(?P<quantity>\d+(?:\.\d{1,3})?)"
        r"(?:\s+(?P<unit>[A-Za-z][A-Za-z0-9]*))?\s*$",
        re.IGNORECASE,
    )
    offset = 0
    for raw_line in source.splitlines(keepends=True):
        line = raw_line.rstrip("\r\n")
        if "|" not in line:
            match = item_pattern.match(line)
            if match:
                code, quantity, raw_unit = (
                    match.group("code"), match.group("quantity"), match.group("unit") or ""
                )
                # A bare code is not a line item unless its quantity is present.
                add_line(
                    code, quantity, raw_unit,
                    offset + match.start("code"),
                    offset + match.start("quantity"),
                    offset + match.start("unit") if raw_unit else None,
                )
            elif re.search(
                r"\d+(?:\.\d{1,3})?\s*(?:units?|ea|pcs?)\b",
                line,
                re.IGNORECASE,
            ):
                candidates = re.findall(
                    r"(?<![A-Za-z0-9])[A-Za-z0-9][A-Za-z0-9._/+]*(?:-[A-Za-z0-9._/+]+)+(?![A-Za-z0-9])",
                    line,
                )
                if len(candidates) > 1:
                    # Never discard a source line that names multiple possible
                    # SKUs while retaining another valid line from the PO.
                    missing_fields.append("ambiguous_part_identifier")
        offset += len(raw_line)

    if not lines:
        missing_fields.append("lines")
    if len({line.part_code for line in lines}) != len(lines):
        missing_fields.append("duplicate_part_lines")
    evidence.extend(line_evidence)
    requested_date = None
    if "requested_date" in values:
        try:
            requested_date = date.fromisoformat(values["requested_date"])
        except ValueError:
            missing_fields.append("invalid_requested_date")
    return ParsedPO(
        customer_code=values.get("customer_code"),
        customer_po=values.get("customer_po"),
        requested_date=requested_date,
        lines=tuple(lines),
        evidence=tuple(evidence),
        missing_fields=tuple(missing_fields),
    )


def source_verified(parsed_po: ParsedPO, source: str) -> bool:
    return all(
        0 <= e.start < e.end <= len(source)
        and source[e.start : e.end] == e.value == e.quote
        for e in parsed_po.evidence
    )


def sender_verified(parsed: ParsedPO, sender: str, lookup: Callable) -> bool:
    """Require an email sender to match the authoritative customer's contact."""
    customer = lookup("get_customer", {"customer_code": parsed.customer_code})
    if (
        customer.error
        or not customer.data
        or customer.data.email.casefold() != sender.casefold()
    ):
        raise ValueError("sender_customer_mismatch")
    return True


def master(parsed_po: ParsedPO, lookup: Callable) -> dict:
    customer = lookup("get_customer", {"customer_code": parsed_po.customer_code})
    if customer.error:
        raise ValueError("customer_review")
    existing = lookup("get_customer_orders", {"customer_code": parsed_po.customer_code})
    if existing.error or any(
        row.customer_po == parsed_po.customer_po for row in existing.data
    ):
        raise ValueError("duplicate_po_review")
    parts = []
    for line in parsed_po.lines:
        result = lookup("get_part", {"part_code": line.part_code})
        if result.error:
            raise ValueError("part_review")
        parts.append(result.data)
    return {"customer": customer.data, "parts": parts}


def inventory(parsed_po: ParsedPO, master: dict, lookup: Callable) -> list[dict]:
    quantities = []
    for line in parsed_po.lines:
        result = lookup("check_inventory", {"part_code": line.part_code})
        if result.error:
            raise ValueError("inventory_review")
        available = result.data.available
        quantities.append(
            {
                "part_code": line.part_code,
                "requested": line.quantity,
                "available": available,
                "enough": available >= line.quantity,
            }
        )
    return quantities


def proposal(parsed_po: ParsedPO, master: dict, inventory: list[dict]) -> dict:
    payload = {
        "customer_code": parsed_po.customer_code,
        "customer_po": parsed_po.customer_po,
        "requested_date": parsed_po.requested_date.isoformat(),
        "lines": [
            {"part_code": l.part_code, "quantity": str(l.quantity)}
            for l in parsed_po.lines
        ],
    }
    digest = hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    return {
        "payload": payload,
        "payload_sha256": digest,
        "master_valid": True,
        "inventory": inventory,
        "human_review": any(not x["enough"] for x in inventory),
    }


def po_workflow(source: str, lookup: Callable) -> dict:
    parsed = parsed_po(source)
    if parsed.missing_fields:
        raise ValueError(f"missing_{parsed.missing_fields[0]}")
    if any(line.unit != "unit" for line in parsed.lines):
        raise ValueError("unsupported_unit_review")
    graph = driver.Builder().with_modules(__import__(__name__, fromlist=["*"])).build()
    values = graph.execute(
        ["proposal", "source_verified"],
        inputs={"source": source, "lookup": lookup},
    )
    if not values["source_verified"]:
        raise ValueError("source_evidence_mismatch")
    return values["proposal"] | {
        "parsed_lines": [
            {"part_code": line.part_code, "quantity": str(line.quantity), "unit": line.unit}
            for line in parsed.lines
        ],
        "source_evidence": [e.__dict__ for e in parsed.evidence],
        "source_verified": True,
    }


_UNIT_ALIASES = {
    "unit": "unit", "units": "unit", "each": "unit", "ea": "unit",
    "pc": "unit", "pcs": "unit", "piece": "unit", "pieces": "unit",
    "pair": "pair", "pairs": "pair", "set": "set", "sets": "set",
}


def _valid_quantity(parsed_quantity: Decimal) -> bool:
    """Match PostgreSQL Numeric(15, 3) / schemas.Quantity exactly."""
    if not parsed_quantity.is_finite() or parsed_quantity <= 0:
        return False
    normalized = parsed_quantity.normalize()
    frac_digits = max(0, -normalized.as_tuple().exponent)
    int_digits = (
        len(normalized.as_tuple().digits) + max(0, normalized.as_tuple().exponent) - frac_digits
    )
    return frac_digits <= 3 and int_digits <= 12 and len(normalized.as_tuple().digits) <= 15


def _digest_payload(payload: dict) -> str:
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str).encode()
    ).hexdigest()


_UUID_RE = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"


def _extract_order_identifiers(source: str) -> tuple[dict, list[Evidence], list[str]]:
    fields: dict[str, tuple[str, int, int]] = {}
    evidence: list[Evidence] = []
    missing: list[str] = []

    match_order = re.search(
        rf"(?:(?:Sales\s+)?Order(?:\s+(?:ID|Code|No\.?|Number))?\s*[:#-]?\s*)?\b(SO-\d{{4,}}|{_UUID_RE})\b",
        source,
        re.IGNORECASE,
    )
    if match_order:
        raw_oid = match_order.group(1)
        # Preserve exact source casing so evidence verification matches verbatim for UUID IDs.
        norm_oid = raw_oid.upper() if raw_oid.upper().startswith("SO-") else raw_oid
        fields["order_id"] = (norm_oid, match_order.start(1), match_order.end(1))

    match_po = re.search(
        r"(?:(?:PO|Purchase\s+Order)(?:\s+(?:Reference|Ref|Number|No\.?))?\s*[:#-]?\s*)?\b(PO-[A-Za-z0-9-]+)\b",
        source,
        re.IGNORECASE,
    )
    if match_po:
        fields["customer_po"] = (match_po.group(1), match_po.start(1), match_po.end(1))

    match_cust = re.search(
        r"Customer(?:\s+(?:ID|Code))?\s*[:#-]?\s*(C\d{3})\b",
        source,
        re.IGNORECASE,
    )
    if match_cust:
        fields["customer_code"] = (match_cust.group(1).upper(), match_cust.start(1), match_cust.end(1))

    if not match_order and not match_po:
        missing.append("order_reference")

    for field, (value, start, end) in fields.items():
        evidence.append(Evidence(field, value, start, end, source[start:end]))
    return {k: v[0] for k, v in fields.items()}, evidence, missing


def _resolve_order_record(
    *,
    order_id: str | None,
    customer_po: str | None,
    customer_code: str | None,
    lookup: Callable,
    sender: str | None = None,
) -> dict:
    """Resolve one exact sales order and verify customer ownership."""
    verified_customer = None
    if sender:
        candidates = lookup("search_customers", {"query": sender, "limit": 20})
        if candidates.error or candidates.data is None:
            raise ValueError("sender_customer_mismatch")
        matches = [
            row
            for row in candidates.data
            if getattr(row, "active", True) and row.email.casefold() == sender.casefold()
        ]
        if len(matches) != 1:
            raise ValueError("sender_customer_mismatch")
        verified_customer = matches[0].code
        if customer_code and customer_code != verified_customer:
            raise ValueError("customer_identity_mismatch")

    order = None
    if order_id:
        res = lookup("get_order_status", {"order_id": order_id})
        if res.error or res.data is None:
            raise ValueError("order_not_found")
        order = res.data
        if verified_customer and order.customer_code != verified_customer:
            raise ValueError("order_ownership_mismatch")
        if customer_code and order.customer_code != customer_code:
            raise ValueError("order_ownership_mismatch")
        if customer_po and order.customer_po != customer_po:
            raise ValueError("conflicting_references")
    elif customer_po:
        owner = verified_customer or customer_code
        if not owner:
            raise ValueError("missing_customer_code")
        res = lookup("get_customer_orders", {"customer_code": owner})
        if res.error or res.data is None:
            raise ValueError("order_not_found")
        if any(row.customer_code != owner for row in res.data):
            raise ValueError("order_ownership_mismatch")
        matches = [row for row in res.data if row.customer_po == customer_po]
        if not matches:
            raise ValueError("po_not_found")
        if len(matches) > 1:
            raise ValueError("ambiguous_po")
        order = matches[0]
    else:
        raise ValueError("missing_order_reference")

    cust_res = lookup("get_customer", {"customer_code": order.customer_code})
    if cust_res.error or cust_res.data is None or not cust_res.data.active:
        raise ValueError("customer_review")

    lines_res = lookup("get_order_lines", {"order_id": order.id})
    if lines_res.error or lines_res.data is None:
        raise ValueError("order_lines_unavailable")

    ship_res = lookup(
        "list_business_records",
        {
            "entity": "shipments",
            "order_id": order.id,
            "customer_code": order.customer_code,
            "limit": 200,
        },
    )
    if ship_res.error or ship_res.data is None:
        raise ValueError("shipments_unavailable")
    shipments = list(ship_res.data.records)

    return {
        "order": order,
        "customer": cust_res.data,
        "lines": list(lines_res.data),
        "shipments": shipments,
        "active_shipments": [s for s in shipments if s.get("status") != "cancelled"],
    }


def _check_evidence(evidence: tuple[Evidence, ...], source: str) -> bool:
    return all(
        0 <= e.start < e.end <= len(source)
        and source[e.start : e.end] == e.value == e.quote
        for e in evidence
    )


@dataclass(frozen=True)
class ParsedAmendment:
    order_id: str | None
    customer_po: str | None
    customer_code: str | None
    requested_date: date | None
    lines: tuple[ParsedOrderLine, ...]
    evidence: tuple[Evidence, ...]
    missing_fields: tuple[str, ...]
    invalid_fields: tuple[str, ...]


def amend_parsed(source: str) -> ParsedAmendment:
    """Parse sales-order amendment details (order ref, optional date and line changes)."""
    values, evidence, missing = _extract_order_identifiers(source)
    invalid: list[str] = []

    requested_date = None
    date_match = re.search(
        r"(?:Requested\s+|New\s+)?(?:Delivery|Required)\s+Date"
        r"(?:\s+(?:for|of)\s+(?:(?:order|sales\s+order|po)\s+)?(?:SO-\d+|PO-[A-Za-z0-9-]+))?"
        r"\s*(?::|=|to)?\s*(20\d{2}-\d{2}-\d{2})",
        source,
        re.IGNORECASE,
    )
    if date_match:
        raw_date = date_match.group(1)
        evidence.append(Evidence("requested_date", raw_date, date_match.start(1), date_match.end(1), raw_date))
        try:
            requested_date = date.fromisoformat(raw_date)
        except ValueError:
            invalid.append("invalid_requested_date")

    lines: list[ParsedOrderLine] = []
    seen_codes: set[str] = set()

    def add_amend_line(code: str, raw_qty: str, raw_unit: str, code_start: int, qty_start: int, unit_start: int | None):
        unit = _UNIT_ALIASES.get(raw_unit.casefold(), raw_unit.casefold()) if raw_unit else "unit"
        try:
            qty = Decimal(raw_qty)
        except Exception:  # noqa: BLE001
            invalid.append("invalid_quantity")
            return
        if not _valid_quantity(qty):
            invalid.append("invalid_quantity")
        if unit != "unit":
            invalid.append("unsupported_unit")
        if code in seen_codes:
            invalid.append("duplicate_part_lines")
        seen_codes.add(code)
        idx = len(lines)
        lines.append(ParsedOrderLine(code, qty, unit))
        evidence.append(Evidence(f"lines.{idx}.part_code", code, code_start, code_start + len(code), source[code_start : code_start + len(code)]))
        evidence.append(Evidence(f"lines.{idx}.quantity", raw_qty, qty_start, qty_start + len(raw_qty), source[qty_start : qty_start + len(raw_qty)]))
        if raw_unit and unit_start is not None:
            evidence.append(Evidence(f"lines.{idx}.unit", raw_unit, unit_start, unit_start + len(raw_unit), source[unit_start : unit_start + len(raw_unit)]))

    # Inline amendment clauses like: "change BEARING-6204-2RS from 5 to 12 units" or "set CPL-1297 quantity to 8"
    inline_pattern = re.compile(
        r"\b(?:change|amend|update|set|revise|modify|adjust|increase|decrease|reduce)\s+"
        r"(?:the\s+)?(?:(?:qty|quantity|amount)\s+(?:of|for)\s+)?"
        r"(?:(?:part|sku|item)(?:\s+code)?\s+)?"
        r"(?P<code>[A-Za-z0-9][A-Za-z0-9._/+]*(?:-[A-Za-z0-9._/+]+)+)"
        r"(?:\s+(?:qty|quantity))?"
        r"(?:\s+from\s+-?\d+(?:\.\d+)?)?"
        r"\s+(?:to|=)\s+"
        r"(?P<quantity>-?\d+(?:\.\d+)?)"
        r"(?:\s+(?P<unit>[A-Za-z][A-Za-z0-9]*))?\b",
        re.IGNORECASE,
    )
    # Exclude order/PO/UUID reference tokens falsely matched as SKU codes.
    non_sku = re.compile(
        rf"^(?:SO-\d+|PO-[A-Za-z0-9-]+|WH-\d+|SHP-\d+|SHIP-\d+|PRD-\d+|PROD-\d+|C\d{{3}}|{_UUID_RE})$",
        re.IGNORECASE,
    )
    matched_line_indices: set[int] = set()
    offset = 0
    for idx, raw_line in enumerate(source.splitlines(keepends=True)):
        line = raw_line.rstrip("\r\n")
        for m in inline_pattern.finditer(line):
            code = m.group("code")
            if non_sku.match(code):
                continue
            raw_qty = m.group("quantity")
            raw_unit = m.group("unit") or ""
            # Avoid capturing English prepositions/conjunctions as UOM.
            if raw_unit.casefold() not in _UNIT_ALIASES:
                raw_unit = ""
            add_amend_line(
                code,
                raw_qty,
                raw_unit,
                offset + m.start("code"),
                offset + m.start("quantity"),
                offset + m.start("unit") if raw_unit else None,
            )
            matched_line_indices.add(idx)
        offset += len(raw_line)

    # Structured line layouts (bullet/labeled/table) on lines not already matched inline.
    item_pattern = re.compile(
        r"^\s*(?:[-*•]\s*)?(?:(?:part|sku|item)(?:\s+code)?\s*:\s*)?"
        r"(?P<code>[A-Za-z0-9][A-Za-z0-9._/+]*(?:-[A-Za-z0-9._/+]+)+)"
        r"(?:\s*(?:x|qty\s*=)\s*|\s*[-:–—]\s*|\s+)"
        r"(?P<quantity>-?\d+(?:\.\d+)?)"
        r"(?:\s+(?P<unit>[A-Za-z][A-Za-z0-9]*))?\s*$",
        re.IGNORECASE,
    )
    offset = 0
    table_header = None
    for idx, raw_line in enumerate(source.splitlines(keepends=True)):
        line = raw_line.rstrip("\r\n")
        if idx not in matched_line_indices:
            if "|" in line:
                cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
                normalized = [cell.casefold() for cell in cells]
                part_index = next((i for i, cell in enumerate(normalized) if any(k in cell for k in ("part", "sku", "item"))), None)
                quantity_index = next((i for i, cell in enumerate(normalized) if cell in {"qty", "quantity", "amount", "new qty", "new quantity"}), None)
                if part_index is not None and quantity_index is not None:
                    unit_index = next((i for i, cell in enumerate(normalized) if cell in {"unit", "uom", "unit of measure"}), None)
                    table_header = (part_index, quantity_index, unit_index)
                elif table_header and cells and not all(set(cell) <= {"-", ":"} for cell in cells):
                    part_index, quantity_index, unit_index = table_header
                    if max(part_index, quantity_index, unit_index or 0) < len(cells):
                        code = cells[part_index]
                        raw_qty = cells[quantity_index]
                        raw_unit = cells[unit_index] if unit_index is not None else ""
                        if (
                            re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/+]*(?:-[A-Za-z0-9._/+]+)+", code)
                            and not non_sku.match(code)
                            and re.fullmatch(r"-?\d+(?:\.\d+)?", raw_qty)
                        ):
                            c_local = line.find(code)
                            q_local = line.find(raw_qty, c_local + len(code))
                            u_local = line.find(raw_unit, q_local + len(raw_qty)) if raw_unit else None
                            add_amend_line(code, raw_qty, raw_unit, offset + c_local, offset + q_local, offset + u_local if u_local is not None else None)
            else:
                m = item_pattern.match(line)
                if m and not non_sku.match(m.group("code")):
                    raw_unit = m.group("unit") or ""
                    add_amend_line(
                        m.group("code"),
                        m.group("quantity"),
                        raw_unit,
                        offset + m.start("code"),
                        offset + m.start("quantity"),
                        offset + m.start("unit") if raw_unit else None,
                    )
        offset += len(raw_line)

    if not lines and requested_date is None:
        missing.append("changes")

    return ParsedAmendment(
        order_id=values.get("order_id"),
        customer_po=values.get("customer_po"),
        customer_code=values.get("customer_code"),
        requested_date=requested_date,
        lines=tuple(lines),
        evidence=tuple(evidence),
        missing_fields=tuple(dict.fromkeys(missing)),
        invalid_fields=tuple(dict.fromkeys(invalid)),
    )


def amend_evidence_verified(amend_parsed: ParsedAmendment, source: str) -> bool:
    return _check_evidence(amend_parsed.evidence, source)


def amend_target(amend_parsed: ParsedAmendment, lookup: Callable, sender: str | None) -> dict:
    return _resolve_order_record(
        order_id=amend_parsed.order_id,
        customer_po=amend_parsed.customer_po,
        customer_code=amend_parsed.customer_code,
        lookup=lookup,
        sender=sender,
    )


def amend_validation(amend_parsed: ParsedAmendment, amend_target: dict, lookup: Callable) -> dict:
    order = amend_target["order"]
    current_lines = amend_target["lines"]
    active_shipments = amend_target["active_shipments"]
    reasons: list[str] = list(amend_parsed.invalid_fields)

    if order.status not in ("open", "reserved"):
        reasons.append("invalid_transition")
    if any(sh.get("status") != "planned" for sh in active_shipments):
        reasons.append("shipment_started")
    if any(line.shipped > 0 for line in current_lines):
        reasons.append("line_already_shipped")

    current_map = {line.part_code: line.quantity for line in current_lines}
    requested_map = dict(current_map)
    for line in amend_parsed.lines:
        requested_map[line.part_code] = line.quantity

    requested_date = amend_parsed.requested_date or order.requested_date
    if requested_date < date.today():
        reasons.append("invalid_date")
    if not requested_map:
        reasons.append("missing_lines")

    if requested_date == order.requested_date and requested_map == current_map:
        reasons.append("duplicate_amendment")

    # Validate exact SKU master for every line in the final order.
    master_valid = True
    for part_code in sorted(requested_map):
        part_res = lookup("get_part", {"part_code": part_code})
        if part_res.error or part_res.data is None or not part_res.data.active:
            reasons.append("part_review")
            master_valid = False

    # Read current reservations & availability for this order.
    suff_res = lookup("check_order_inventory_sufficiency", {"order_id": order.id})
    suff_by_part = {}
    if not suff_res.error and suff_res.data is not None:
        suff_by_part = {line.part_code: line for line in suff_res.data.lines}

    reservation_deltas: list[dict] = []
    for part_code in sorted(requested_map):
        cur_qty = current_map.get(part_code, Decimal(0))
        req_qty = requested_map[part_code]
        suff = suff_by_part.get(part_code)
        if suff is not None:
            reserved_for_order = suff.reserved_for_order
            available = suff.available
            on_hand = suff.on_hand
        else:
            inv_res = lookup("check_inventory", {"part_code": part_code})
            if inv_res.error or inv_res.data is None:
                reasons.append("inventory_review")
                continue
            reserved_for_order = Decimal(0)
            available = inv_res.data.available
            on_hand = inv_res.data.on_hand
        target_reserved = req_qty
        delta = target_reserved - reserved_for_order
        enough = (available + reserved_for_order) >= req_qty
        if not enough:
            reasons.append("insufficient_inventory")
        reservation_deltas.append(
            {
                "part_code": part_code,
                "current_quantity": str(cur_qty),
                "requested_quantity": str(req_qty),
                "reserved_for_order": str(reserved_for_order),
                "target_reserved": str(target_reserved),
                "reservation_delta": str(delta),
                "available": str(available),
                "on_hand": str(on_hand),
                "enough": enough,
            }
        )

    reasons = list(dict.fromkeys(reasons))
    eligible = not reasons
    return {
        "requested_date": requested_date,
        "current_lines": current_map,
        "requested_lines": requested_map,
        "reservation_deltas": reservation_deltas,
        "master_valid": master_valid,
        "reasons": reasons,
        "eligible": eligible,
        "validation": {
            "customer_ownership_verified": True,
            "order_eligible": order.status in ("open", "reserved"),
            "no_started_shipments": all(sh.get("status") == "planned" for sh in active_shipments),
            "no_shipped_lines": all(line.shipped == 0 for line in current_lines),
            "delivery_date_valid": requested_date >= date.today(),
            "master_valid": master_valid,
            "inventory_sufficient": all(d["enough"] for d in reservation_deltas),
            "not_duplicate": "duplicate_amendment" not in reasons,
        },
    }


def amend_proposal(amend_parsed: ParsedAmendment, amend_target: dict, amend_validation: dict) -> dict:
    order = amend_target["order"]
    customer = amend_target["customer"]
    requested_date = amend_validation["requested_date"]
    requested_lines = amend_validation["requested_lines"]
    payload = {
        "workflow": "amend_order",
        "order_id": order.id,
        "customer_code": order.customer_code,
        "expected_version": order.version,
        "requested_date": requested_date.isoformat(),
        "lines": [
            {"part_code": part_code, "quantity": str(qty)}
            for part_code, qty in sorted(requested_lines.items())
        ],
    }
    digest = _digest_payload(payload)
    current_snapshot = {
        "order_id": order.id,
        "customer_code": order.customer_code,
        "customer_name": customer.name,
        "customer_po": order.customer_po,
        "status": order.status,
        "version": order.version,
        "requested_date": order.requested_date.isoformat(),
        "lines": [
            {
                "part_code": line.part_code,
                "quantity": str(line.quantity),
                "shipped": str(line.shipped),
            }
            for line in amend_target["lines"]
        ],
    }
    proposed_changes = {
        "requested_date_changed": requested_date != order.requested_date,
        "previous_requested_date": order.requested_date.isoformat(),
        "new_requested_date": requested_date.isoformat(),
        "line_changes": [
            d for d in amend_validation["reservation_deltas"]
            if d["current_quantity"] != d["requested_quantity"]
        ],
    }
    return {
        "workflow": "amend_order",
        "payload": payload,
        "payload_sha256": digest,
        "current": current_snapshot,
        "proposed_changes": proposed_changes,
        "shipments": amend_target["shipments"],
        "planned_shipments_to_cancel": [
            sh for sh in amend_target["active_shipments"] if sh.get("status") == "planned"
        ],
        "reservation_deltas": amend_validation["reservation_deltas"],
        "validation": amend_validation["validation"],
        "master_valid": amend_validation["master_valid"],
        "eligible": amend_validation["eligible"],
        "reasons": amend_validation["reasons"],
        "human_review": not amend_validation["eligible"],
    }


def amend_workflow(source: str, lookup: Callable, *, sender: str | None = None) -> dict:
    """Run the read-only Hamilton amendment preview DAG."""
    parsed = amend_parsed(source)
    if parsed.missing_fields:
        raise ValueError(f"missing_{parsed.missing_fields[0]}")
    if parsed.invalid_fields:
        raise ValueError(parsed.invalid_fields[0])
    graph = driver.Builder().with_modules(__import__(__name__, fromlist=["*"])).build()
    values = graph.execute(
        ["amend_proposal", "amend_evidence_verified"],
        inputs={"source": source, "lookup": lookup, "sender": sender},
    )
    if not values["amend_evidence_verified"]:
        raise ValueError("source_evidence_mismatch")
    prop = values["amend_proposal"]
    return prop | {
        "parsed_lines": [
            {"part_code": line.part_code, "quantity": str(line.quantity), "unit": line.unit}
            for line in parsed.lines
        ],
        "source_evidence": [e.__dict__ for e in parsed.evidence],
        "source_verified": True,
        "workflow_dag": {
            "nodes": [
                {"id": "amend_parsed", "label": "Extract amendment request", "status": "succeeded"},
                {"id": "amend_evidence_verified", "label": "Verify source evidence", "status": "succeeded"},
                {"id": "amend_target", "label": "Verify ownership, order & shipments", "status": "succeeded"},
                {
                    "id": "amend_validation",
                    "label": "Validate eligibility, SKUs & stock delta",
                    "status": "succeeded" if prop["eligible"] else "failed",
                },
                {"id": "amend_proposal", "label": "Build amendment proposal", "status": "succeeded"},
                {
                    "id": "approval",
                    "label": "Operator approval",
                    "status": "pending" if prop["eligible"] else "blocked",
                },
            ],
            "edges": [
                ["amend_parsed", "amend_evidence_verified"],
                ["amend_parsed", "amend_target"],
                ["amend_target", "amend_validation"],
                ["amend_parsed", "amend_proposal"],
                ["amend_target", "amend_proposal"],
                ["amend_validation", "amend_proposal"],
                ["amend_proposal", "approval"],
            ],
        },
    }


@dataclass(frozen=True)
class ParsedCancellation:
    order_id: str | None
    customer_po: str | None
    customer_code: str | None
    evidence: tuple[Evidence, ...]
    missing_fields: tuple[str, ...]


def cancel_parsed(source: str) -> ParsedCancellation:
    """Parse sales-order cancellation reference with exact source offsets."""
    values, evidence, missing = _extract_order_identifiers(source)
    return ParsedCancellation(
        order_id=values.get("order_id"),
        customer_po=values.get("customer_po"),
        customer_code=values.get("customer_code"),
        evidence=tuple(evidence),
        missing_fields=tuple(dict.fromkeys(missing)),
    )


def cancel_evidence_verified(cancel_parsed: ParsedCancellation, source: str) -> bool:
    return _check_evidence(cancel_parsed.evidence, source)


def cancel_target(cancel_parsed: ParsedCancellation, lookup: Callable, sender: str | None) -> dict:
    return _resolve_order_record(
        order_id=cancel_parsed.order_id,
        customer_po=cancel_parsed.customer_po,
        customer_code=cancel_parsed.customer_code,
        lookup=lookup,
        sender=sender,
    )


def cancel_validation(cancel_target: dict, lookup: Callable) -> dict:
    order = cancel_target["order"]
    lines = cancel_target["lines"]
    active_shipments = cancel_target["active_shipments"]
    reasons: list[str] = []

    if order.status not in ("open", "reserved"):
        reasons.append("invalid_transition")
    if any(sh.get("status") != "planned" for sh in active_shipments):
        reasons.append("shipment_started")
    if any(line.shipped > 0 for line in lines):
        reasons.append("line_already_shipped")

    suff_res = lookup("check_order_inventory_sufficiency", {"order_id": order.id})
    reservations_to_release: list[dict] = []
    if not suff_res.error and suff_res.data is not None:
        for line in suff_res.data.lines:
            if line.reserved_for_order > 0:
                reservations_to_release.append(
                    {
                        "part_code": line.part_code,
                        "quantity_to_release": str(line.reserved_for_order),
                        "current_reserved_total": str(line.reserved_total),
                        "current_available": str(line.available),
                        "projected_available": str(line.available + line.reserved_for_order),
                    }
                )
    reasons = list(dict.fromkeys(reasons))
    eligible = not reasons
    return {
        "reservations_to_release": reservations_to_release,
        "reasons": reasons,
        "eligible": eligible,
        "validation": {
            "customer_ownership_verified": True,
            "order_eligible": order.status in ("open", "reserved"),
            "no_started_shipments": all(sh.get("status") == "planned" for sh in active_shipments),
            "no_shipped_lines": all(line.shipped == 0 for line in lines),
            "no_partial_cancellation": True,
        },
    }


def cancel_proposal(cancel_target: dict, cancel_validation: dict) -> dict:
    order = cancel_target["order"]
    customer = cancel_target["customer"]
    payload = {
        "workflow": "cancel_order",
        "order_id": order.id,
        "customer_code": order.customer_code,
        "expected_version": order.version,
    }
    digest = _digest_payload(payload)
    current_snapshot = {
        "order_id": order.id,
        "customer_code": order.customer_code,
        "customer_name": customer.name,
        "customer_po": order.customer_po,
        "status": order.status,
        "version": order.version,
        "requested_date": order.requested_date.isoformat(),
        "lines": [
            {
                "part_code": line.part_code,
                "quantity": str(line.quantity),
                "shipped": str(line.shipped),
            }
            for line in cancel_target["lines"]
        ],
    }
    return {
        "workflow": "cancel_order",
        "payload": payload,
        "payload_sha256": digest,
        "current": current_snapshot,
        "lines": current_snapshot["lines"],
        "shipments": cancel_target["shipments"],
        "planned_shipments_to_cancel": [
            sh for sh in cancel_target["active_shipments"] if sh.get("status") == "planned"
        ],
        "reservations_to_release": cancel_validation["reservations_to_release"],
        "validation": cancel_validation["validation"],
        "master_valid": True,
        "eligible": cancel_validation["eligible"],
        "reasons": cancel_validation["reasons"],
        "human_review": not cancel_validation["eligible"],
    }


def cancel_workflow(source: str, lookup: Callable, *, sender: str | None = None) -> dict:
    """Run the read-only Hamilton cancellation preview DAG."""
    parsed = cancel_parsed(source)
    if parsed.missing_fields:
        raise ValueError(f"missing_{parsed.missing_fields[0]}")
    graph = driver.Builder().with_modules(__import__(__name__, fromlist=["*"])).build()
    values = graph.execute(
        ["cancel_proposal", "cancel_evidence_verified"],
        inputs={"source": source, "lookup": lookup, "sender": sender},
    )
    if not values["cancel_evidence_verified"]:
        raise ValueError("source_evidence_mismatch")
    prop = values["cancel_proposal"]
    return prop | {
        "source_evidence": [e.__dict__ for e in parsed.evidence],
        "source_verified": True,
        "workflow_dag": {
            "nodes": [
                {"id": "cancel_parsed", "label": "Extract cancellation reference", "status": "succeeded"},
                {"id": "cancel_evidence_verified", "label": "Verify source evidence", "status": "succeeded"},
                {"id": "cancel_target", "label": "Verify ownership, order & shipments", "status": "succeeded"},
                {
                    "id": "cancel_validation",
                    "label": "Verify eligibility & reservations to release",
                    "status": "succeeded" if prop["eligible"] else "failed",
                },
                {"id": "cancel_proposal", "label": "Build cancellation proposal", "status": "succeeded"},
                {
                    "id": "approval",
                    "label": "Operator approval",
                    "status": "pending" if prop["eligible"] else "blocked",
                },
            ],
            "edges": [
                ["cancel_parsed", "cancel_evidence_verified"],
                ["cancel_parsed", "cancel_target"],
                ["cancel_target", "cancel_validation"],
                ["cancel_target", "cancel_proposal"],
                ["cancel_validation", "cancel_proposal"],
                ["cancel_proposal", "approval"],
            ],
        },
    }
