"""Transactional handlers. The registry owns the transaction and audit context."""

from datetime import UTC, datetime
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from . import models as m
from . import schemas as s
from .errors import Rejected
from .queries import exact


def delivery(day):
    if day < datetime.now(UTC).date():
        raise Rejected(
            "invalid_date",
            "Delivery date has passed",
            review=True,
            fields=("requested_date",),
        )


def transition(old, new):
    if new != old and new not in m.TRANSITIONS[old]:
        raise Rejected(
            "invalid_transition", "Order status forbids this change", review=True
        )
    if old == new and old not in ("reserved", "open"):
        raise Rejected(
            "invalid_transition", "Closed or partially shipped order", review=True
        )


def locked(db, q):
    order = db.scalar(
        select(m.SalesOrder).where(m.SalesOrder.id == q.order_id).with_for_update()
    )
    if not order or order.customer_code != q.customer_code:
        raise Rejected(
            "order_mismatch", "Verify order and customer together", review=True
        )
    if order.version != q.expected_version:
        raise Rejected(
            "version_conflict", "Reload the order before editing", review=True
        )
    if order.status not in ("open", "reserved"):
        raise Rejected(
            "invalid_transition",
            "Cannot modify shipped or cancelled orders",
            review=True,
        )
    exact(db, m.Customer, q.customer_code, active=True)
    shipments = list(
        db.scalars(
            select(m.Shipment)
            .where(m.Shipment.order_id == order.id, m.Shipment.status != "cancelled")
            .order_by(m.Shipment.id)
            .with_for_update()
        )
    )
    if any(x.status != "planned" for x in shipments):
        raise Rejected("shipment_started", "Shipping has started", review=True)
    return order, shipments


def adjust(db, order, target, kind, replacement=None):
    """Lock in part-code order, reconcile the entire order, then append one event."""
    audit = db.info["audit"]
    creating = kind == "created"
    if not creating:
        transition(order.status, target)
    should_reserve = target == "reserved"
    warehouse_code = m.DEFAULT_WAREHOUSE_CODE
    exact(db, m.Warehouse, warehouse_code, active=should_reserve)
    lines = {
        r.part_code: r
        for r in db.scalars(select(m.SalesLine).where(m.SalesLine.order_id == order.id))
    }
    before = {code: line.quantity for code, line in lines.items() if line.active}
    desired = (
        {line.part_code: line.quantity for line in replacement}
        if replacement is not None
        else before
    )
    if not desired or any(r.shipped for r in lines.values()):
        raise Rejected(
            "inconsistent_order", "Review missing or shipped lines", review=True
        )
    codes = sorted(before.keys() | desired.keys())
    parts = {
        code: exact(db, m.Part, code, active=should_reserve and code in desired)
        for code in codes
    }
    # No read-modify-write before row locks. All callers lock overlapping balances in this order.
    stmt = (
        select(m.Inventory)
        .where(
            m.Inventory.warehouse_code == warehouse_code,
            m.Inventory.part_code.in_(codes),
        )
        .order_by(m.Inventory.part_code)
        .with_for_update()
    )
    stock = {r.part_code: r for r in db.scalars(stmt)}
    reservations = {
        r.part_code: r
        for r in db.scalars(
            select(m.Reservation)
            .where(m.Reservation.order_id == order.id)
            .with_for_update()
        )
    }
    if any(r.quantity and code not in before for code, r in reservations.items()):
        raise Rejected("reservation_mismatch", "Unexpected reservation", review=True)
    changes = []
    for code in codes:
        balance = stock.get(code)
        if balance is None:
            raise Rejected(
                "unresolved_identifier",
                "No stock record in the default location",
                review=True,
            )
        held = reservations.get(code)
        old = held.quantity if held else Decimal(0)
        if old != (
            before.get(code, 0) if order.status == "reserved" and not creating else 0
        ):
            raise Rejected(
                "reservation_mismatch",
                "Reservation requires reconciliation",
                review=True,
            )
        new = desired.get(code, Decimal(0)) if should_reserve else Decimal(0)
        delta = new - old
        if balance.reserved + delta > balance.on_hand:
            raise Rejected(
                "insufficient_stock",
                f"Insufficient available inventory for {code}",
                fields=("lines",),
            )
        if balance.reserved + delta < 0:
            raise Rejected(
                "reservation_mismatch", "Inventory requires reconciliation", review=True
            )
        if code in desired:
            if code not in lines:
                lines[code] = m.SalesLine(
                    order_id=order.id, part_code=code, unit_price=parts[code].unit_price
                )
                db.add(lines[code])
            lines[code].quantity = desired[code]
            lines[code].active = True
        else:
            lines[code].active = False
        if delta:
            balance.reserved += delta
            changes.append((code, held, new, delta))
    if not creating:
        order.version += 1
        order.status = target
    db.flush()
    for code, held, new, delta in changes:
        if held is None:
            held = m.Reservation(
                order_id=order.id, part_code=code, warehouse_code=warehouse_code
            )
            db.add(held)
        held.quantity = new
        held.status = "active" if new else "released"
        audit.append(
            m.Movement(
                order_id=order.id,
                warehouse_code=warehouse_code,
                part_code=code,
                kind=kind,
                hand_delta=0,
                reserved_delta=delta,
            )
        )
    snapshot = {
        "requested_date": order.requested_date.isoformat(),
        "lines": {
            code: {"quantity": str(qty), "unit_price": str(lines[code].unit_price)}
            for code, qty in desired.items()
        },
    }
    audit.append(
        m.OrderEvent(
            order_id=order.id,
            kind=kind,
            status=target,
            version=order.version,
            details=snapshot,
        )
    )
    db.flush()
    return s.OrderInfo.model_validate(order)


def create_order(db: Session, q: s.CreateOrder) -> s.OrderInfo:
    """Create one customer PO and reserve every line atomically."""
    delivery(q.requested_date)
    customer = exact(db, m.Customer, q.customer_code, active=True)
    exact(db, m.Warehouse, m.DEFAULT_WAREHOUSE_CODE, active=True)
    if db.scalar(
        select(m.SalesOrder.id).where(
            m.SalesOrder.customer_code == q.customer_code,
            m.SalesOrder.customer_po == q.customer_po,
        )
    ):
        raise Rejected("duplicate_po", "Customer PO already exists", review=True)
    if q.email:
        email = q.email
        if email.sender.address != customer.email:
            raise Rejected(
                "customer_mismatch", "Sender does not match master contact", review=True
            )
        if db.get(m.IncomingEmail, email.message_id):
            raise Rejected("duplicate_email", "Email already processed", review=True)
        db.add(
            m.IncomingEmail(
                message_id=email.message_id,
                customer_code=q.customer_code,
                sender=email.sender.address,
                subject=email.subject,
                body=email.body,
                attachments=[a.model_dump() for a in email.attachments],
                status="accepted",
            )
        )
        db.flush()
    order = m.SalesOrder(
        customer_code=q.customer_code,
        customer_po=q.customer_po,
        message_id=q.email.message_id if q.email else None,
        warehouse_code=m.DEFAULT_WAREHOUSE_CODE,
        requested_date=q.requested_date,
        status="reserved",
        version=1,
    )
    db.add(order)
    db.flush()
    return adjust(db, order, "reserved", "created", q.lines)


def amend_order(db: Session, q: s.AmendOrder) -> s.OrderInfo:
    """Replace the complete line set and requested date, reserving the new quantities."""
    order, shipments = locked(db, q)
    delivery(q.requested_date)
    for sh in shipments:
        sh.status = "cancelled"
    order.requested_date = q.requested_date
    return adjust(db, order, "reserved", "amended", q.lines)


def cancel_order(db: Session, q: s.Change) -> s.OrderInfo:
    """Cancel an unshipped order, its planned shipments and all holds."""
    order, shipments = locked(db, q)
    for sh in shipments:
        sh.status = "cancelled"
    return adjust(db, order, "cancelled", "cancelled")


def reserve_inventory(db: Session, q: s.Change) -> s.OrderInfo:
    """Reserve all active lines of an open sales order."""
    order, _ = locked(db, q)
    if order.status != "open":
        raise Rejected("invalid_transition", "Order is not open")
    return adjust(db, order, "reserved", "reserved")


def release_inventory(db: Session, q: s.Change) -> s.OrderInfo:
    """Release every hold, withdraw planned shipments and reopen the order."""
    order, shipments = locked(db, q)
    if order.status != "reserved":
        raise Rejected("invalid_transition", "Order has no active holds")
    for sh in shipments:
        sh.status = "cancelled"
    return adjust(db, order, "open", "released")
