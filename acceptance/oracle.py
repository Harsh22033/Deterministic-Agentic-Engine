"""Versioned functional fixtures and independent SQL references. No tool execution."""

import hashlib
import json
from decimal import Decimal
from pathlib import Path

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from industrial import models as m
from industrial.planning.comparative_eval import (
    FixtureMismatch,
    canonical,
    jsonable,
    oracle_call,
    po_reference,
)
from industrial.planning.plan import MAX_FANOUT

DATA = Path(__file__).with_name("functional_v1.jsonl")


def dataset():
    rows = [json.loads(line) for line in DATA.read_text().splitlines()]
    if (
        len(rows) != 80
        or len({c["id"] for c in rows}) != 80
        or sum(c["smoke"] for c in rows) != 12
        or any(
            c["split"] != ("development" if i < 64 else "held_out")
            or c["smoke"] != (i < 12)
            for i, c in enumerate(rows)
        )
    ):
        raise ValueError("Unexpected functional v1 split")
    return rows


def business_digest(conn):
    """Fingerprint all business columns, including event history and idempotency."""
    digest = hashlib.sha256()
    for table in sorted(m.Base.metadata.tables.values(), key=lambda t: t.name):
        if table.name in {m.AgentRun.__tablename__, m.ToolRun.__tablename__}:
            continue
        digest.update(table.name.encode())
        for row in conn.execute(select(table).order_by(*table.primary_key.columns)):
            digest.update(json.dumps(list(row), sort_keys=True, default=str).encode())
    return digest.hexdigest()


def order_facts(db, order_id, summary):
    order = db.get(m.SalesOrder, order_id)
    if not order:
        raise FixtureMismatch(f"Missing order {order_id}")
    lines = db.scalars(
        select(m.SalesLine)
        .where(m.SalesLine.order_id == order_id, m.SalesLine.active)
        .order_by(m.SalesLine.part_code)
    ).all()
    if not lines:
        raise FixtureMismatch(f"No active lines for {order_id}")
    holds = db.scalars(
        select(m.Reservation).where(m.Reservation.order_id == order_id)
    ).all()
    status = order.status
    if summary:
        ordered = sum(x.quantity for x in lines)
        shipped = sum(x.shipped for x in lines)
        reserved = sum((x.quantity for x in holds), Decimal(0))
        outstanding = 0 if status == "cancelled" else ordered - shipped
        return {
            "order_id": order_id,
            "status": status,
            "ordered": ordered,
            "shipped": shipped,
            "reserved": reserved,
            "outstanding": outstanding,
            "fully_allocated": status != "cancelled" and reserved == outstanding,
        }
    closed = status in {"cancelled", "fulfilled"}
    facts = []
    for line in lines:
        stock = db.get(m.Inventory, (m.DEFAULT_WAREHOUSE_CODE, line.part_code))
        if not stock:
            raise FixtureMismatch(f"Missing stock for {line.part_code}")
        allocated = sum(
            h.quantity
            for h in holds
            if h.part_code == line.part_code and h.status == "active"
        )
        available = max(0, stock.on_hand - stock.reserved)
        required = 0 if closed else max(0, line.quantity - line.shipped)
        shortage = max(0, required - allocated - available)
        facts.append(
            {
                "part_code": line.part_code,
                "ordered": line.quantity,
                "shipped": line.shipped,
                "outstanding": required,
                "reserved_for_order": allocated,
                "on_hand": stock.on_hand,
                "reserved_total": stock.reserved,
                "available": available,
                "supply_for_order": available + allocated,
                "shortage": shortage,
                "sufficient": None if closed else shortage == 0,
            }
        )
    return {
        "order_id": order_id,
        "status": status,
        "assessment": {"cancelled": "cancelled", "fulfilled": "already_fulfilled"}.get(
            status, "current_inventory"
        ),
        "assessment_scope": "single_order_current_snapshot",
        "lines": facts,
        "sufficient": None if closed else all(x["sufficient"] for x in facts),
    }


def expected(conn, tool, args):
    canonical(tool, args)
    with Session(conn) as db:
        if tool in {"check_order_inventory_sufficiency", "check_order_fulfilment"}:
            return jsonable(
                order_facts(db, args["order_id"], tool == "check_order_fulfilment")
            )
        if tool == "list_business_records" and args.get("sort_by") == "quantity":
            if args.get("sort_quantity_field") != "available" or not args["descending"]:
                raise FixtureMismatch("Unknown quantity ordering")
            stock = db.scalars(
                select(m.Inventory)
                .where(m.Inventory.warehouse_code == m.DEFAULT_WAREHOUSE_CODE)
                .order_by(
                    (m.Inventory.on_hand - m.Inventory.reserved).desc(),
                    m.Inventory.part_code,
                )
            ).all()
            offset = args.get("offset", 0)
            return jsonable(
                {
                    "entity": "inventory",
                    "total": len(stock),
                    "limit": args["limit"],
                    "offset": offset,
                    "records": [
                        {
                            "part_code": x.part_code,
                            "on_hand": x.on_hand,
                            "reserved": x.reserved,
                            "available": x.on_hand - x.reserved,
                            "out_of_stock": x.reserved >= x.on_hand,
                        }
                        for x in stock[offset : offset + args["limit"]]
                    ],
                }
            )
    data = oracle_call(conn, tool, args)
    if data is None:
        raise FixtureMismatch(f"Missing {tool} reference {args}")
    return data


def _find_implicit_unique_order(db, exclude_order_id: str):
    """Find an order whose customer has exactly one total order and a valid accepted
    incoming email.  Used as a dynamic fallback when the originally specified order
    no longer satisfies implicit-uniqueness due to additional transaction records.

    Returns (order, owner) or raises FixtureMismatch if no suitable record exists.
    The search is deterministic: results are ordered by order ID and customer code.
    """
    # Find all orders that have an accepted incoming email with matching sender
    rows = db.execute(
        select(
            m.SalesOrder.id,
            m.SalesOrder.customer_code,
            m.SalesOrder.customer_po,
            m.SalesOrder.status,
            m.SalesOrder.message_id,
            m.Customer.email,
            m.Customer.active,
            m.IncomingEmail.status.label("email_status"),
            m.IncomingEmail.sender,
            m.IncomingEmail.customer_code.label("email_customer"),
        )
        .join(m.Customer, m.Customer.code == m.SalesOrder.customer_code)
        .join(m.IncomingEmail, m.IncomingEmail.message_id == m.SalesOrder.message_id)
        .where(
            m.Customer.active.is_(True),
            m.IncomingEmail.status == "accepted",
        )
        .order_by(m.SalesOrder.id)
    ).all()

    for row in rows:
        if row.id == exclude_order_id:
            continue
        if not (
            row.active
            and row.email_status == "accepted"
            and row.email_customer == row.customer_code
            and row.sender.casefold() == row.email.casefold()
        ):
            continue
        # Count total orders for this customer
        total = db.scalar(
            select(func.count()).select_from(m.SalesOrder).where(m.SalesOrder.customer_code == row.customer_code)
        )
        if total == 1:
            order = db.get(m.SalesOrder, row.id)
            owner = db.get(m.Customer, row.customer_code)
            if order and owner:
                return order, owner

    raise FixtureMismatch(
        "No single-order customer with accepted incoming email found. "
        "The implicit-unique-order scenario (FA-056) requires a customer whose "
        "only order has a verified accepted email link. Run migrations and reseed "
        "the test database (bash scripts/phase3.sh test-db)."
    )


def email_reference(conn, case):
    with Session(conn) as db:
        order = db.get(m.SalesOrder, case["order"])
        if not order:
            raise FixtureMismatch("Order missing")
        owner = db.get(m.Customer, order.customer_code)
        message = db.get(m.IncomingEmail, order.message_id)
        if not (
            owner
            and owner.active
            and message
            and message.status == "accepted"
            and message.customer_code == owner.code
            and message.sender.casefold() == owner.email.casefold()
        ):
            raise FixtureMismatch(f"Invalid message/owner mapping for {order.id}")
        mode = case["mode"]
        sender = owner.email
        subject = case["subject"].format(po=order.customer_po)
        if mode == "wrong":
            other = db.scalar(
                select(m.Customer)
                .where(m.Customer.code != owner.code, m.Customer.active)
                .order_by(m.Customer.code)
            )
            if not other or other.email.casefold() == sender.casefold():
                raise FixtureMismatch("Need a distinct registered sender")
            sender = other.email
        if mode == "unknown":
            sender = "unknown@example.invalid"
            if db.scalar(select(m.Customer.code).where(m.Customer.email.ilike(sender))):
                raise FixtureMismatch("Negative sender exists")
        if mode == "unknown_po" and db.scalar(
            select(m.SalesOrder.id).where(
                m.SalesOrder.customer_code == owner.code,
                m.SalesOrder.customer_po == "PO-DEMO-2201",
            )
        ):
            raise FixtureMismatch("Negative PO exists")
        if (
            mode == "owner"
            and order.id not in case["query"]
            and order.customer_po not in subject
        ):
            # Implicit order: the customer must have exactly one order so the agent
            # can resolve it without an explicit identifier.  If the specified order's
            # customer has accumulated additional orders (e.g. from transaction tests),
            # find a different customer dynamically rather than failing with a stale ID.
            ids = db.scalars(
                select(m.SalesOrder.id).where(m.SalesOrder.customer_code == owner.code)
            ).all()
            if ids != [order.id]:
                # Specified order no longer satisfies uniqueness — find a valid one.
                order, owner = _find_implicit_unique_order(db, exclude_order_id=order.id)
                sender = owner.email
                subject = case["subject"].format(po=order.customer_po)
        shipments = db.scalars(
            select(m.Shipment).where(m.Shipment.order_id == order.id)
        ).all()
        facts = {
            "order_id": order.id,
            "status": order.status,
            "customer_code": owner.code,
        }
        if case["intent"] == "dispatch_lookup":
            facts["shipments"] = [
                {
                    "id": x.id,
                    "status": x.status,
                    "delivered": x.delivered_date,
                    "expected": x.expected_date,
                }
                for x in shipments
            ]
        return {
            "sender": sender,
            "subject": subject,
            "facts": jsonable(facts) if mode == "owner" else {"rejection": mode},
        }


def reference(conn, case):
    if case["domain"] == "email":
        return email_reference(conn, case)
    if case.get("scenario"):
        scenario = case["scenario"]
        ref = po_reference(
            {
                "id": case["id"],
                "po_scenario": "valid" if scenario == "reader" else scenario,
            },
            conn,
        )
        return {"sender": ref.pop("sender"), "facts": ref}
    calls = []
    for name, args in case["calls"]:
        resolved = {}
        for key, value in args.items():
            if isinstance(value, dict) and "$step" in value:
                resolved[key] = calls[value["$step"]]["data"][value["field"]]
            elif isinstance(value, dict) and "$item" in value:
                source = calls[0]["data"]
                if not 1 <= len(source) <= MAX_FANOUT:
                    raise FixtureMismatch(f"Fanout has {len(source)} orders")
                resolved[key] = [x[value["$item"]] for x in source]
            else:
                resolved[key] = value
        if isinstance(resolved.get("order_id"), list):
            data = [
                expected(conn, name, {"order_id": oid}) for oid in resolved["order_id"]
            ]
        else:
            data = expected(conn, name, resolved)
        calls.append({"tool": name, "arguments": resolved, "data": data})
    if case["intent"] == "part_suffix_required":
        with Session(conn) as db:
            if (
                len(
                    db.scalars(
                        select(m.Part.code).where(
                            m.Part.code.like("BEARING-6204%"), m.Part.active
                        )
                    ).all()
                )
                < 2
            ):
                raise FixtureMismatch("Expected ambiguous bearing family")
    return {"facts": calls or {"reason": case["intent"]}}


def preflight(bind, cases):
    errors = []
    refs = {}
    with bind.connect() as conn:
        if conn.dialect.name == "postgresql":
            conn.exec_driver_sql(
                "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"
            )
        initial = business_digest(conn)
        for case in cases:
            try:
                refs[case["id"]] = reference(conn, case)
            except (
                ValueError,
                TypeError,
                KeyError,
                IndexError,
                FixtureMismatch,
            ) as exc:
                errors.append(f"{case['id']}: {exc}")
    if errors:
        raise FixtureMismatch("\n".join(errors))
    return initial, refs
