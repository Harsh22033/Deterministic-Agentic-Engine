from datetime import date
from decimal import Decimal

from sqlalchemy import and_, func, or_, select
from sqlalchemy.orm import Session

from . import models as m
from . import schemas as s
from .errors import Rejected
from .relational_query import RelationalQuery, RelationalResult


def exact(db, model, code, *, active=False):
    row = db.get(model, code)
    if row is None or (active and not row.active):
        raise Rejected(
            "unresolved_identifier",
            "Exact active identifier required" if active else "Unknown identifier",
            review=True,
            fields=(model.__tablename__,),
        )
    return row


def get_customer(db: Session, q: s.CustomerRef) -> s.CustomerInfo:
    """Return one customer by exact code."""
    return s.CustomerInfo.model_validate(exact(db, m.Customer, q.customer_code))


def search_customers(db: Session, q: s.Search) -> list[s.CustomerInfo]:
    """List customer candidates by literal code, name or email fragment."""
    c = m.Customer
    stmt = select(c).where(
        or_(
            c.code.icontains(q.query, autoescape=True),
            c.name.icontains(q.query, autoescape=True),
            c.email.icontains(q.query, autoescape=True),
        )
    )
    return [
        s.CustomerInfo.model_validate(r)
        for r in db.scalars(stmt.order_by(c.code).limit(q.limit))
    ]


def get_part(db: Session, q: s.PartRef) -> s.PartInfo:
    """Return a single exact part master record."""
    return s.PartInfo.model_validate(exact(db, m.Part, q.part_code))


def search_parts(db: Session, q: s.Search) -> list[s.PartInfo]:
    """List candidate parts for review without authorizing substitution."""
    p = m.Part
    stmt = select(p).where(
        or_(
            p.code.icontains(q.query, autoescape=True),
            p.name.icontains(q.query, autoescape=True),
        )
    )
    return [
        s.PartInfo.model_validate(r)
        for r in db.scalars(stmt.order_by(p.code).limit(q.limit))
    ]


def stock(row):
    return s.Stock(
        part_code=row.part_code,
        on_hand=row.on_hand,
        reserved=row.reserved,
        available=row.on_hand - row.reserved,
    )


def check_inventory(db: Session, q: s.PartRef) -> s.Stock:
    """Return the physical, reserved and available quantity at the default location."""
    exact(db, m.Part, q.part_code)
    row = exact(db, m.Inventory, (m.DEFAULT_WAREHOUSE_CODE, q.part_code))
    return stock(row)


def check_part_availability(db: Session, q: s.AvailabilityRequest) -> s.Availability:
    """Compare one exact active part and requested quantity with default-location available stock.

    Inputs: exact part_code and one positive quantity. Outputs: on_hand, reserved,
    available and enough. Select for a single part-and-quantity sufficiency check;
    this read does not reserve stock or assess an order's collection of lines.
    """
    exact(db, m.Part, q.part_code, active=True)
    balance = check_inventory(db, q)
    return s.Availability(
        **balance.model_dump(), enough=balance.available >= q.quantity
    )


def get_order_status(db: Session, q: s.OrderRef) -> s.OrderInfo:
    """Individual lookup: requires one exact order_id; use list_business_records for a collection."""
    return s.OrderInfo.model_validate(exact(db, m.SalesOrder, q.order_id))


def get_customer_orders(db: Session, q: s.CustomerOrdersRequest) -> list[s.OrderInfo]:
    """List exact-customer orders with an optional canonical status filter.

    Pending means open or reserved. Returns typed records suitable for bounded
    read-only collection mapping; listing does not allocate or reserve stock.
    """
    exact(db, m.Customer, q.customer_code)
    stmt = select(m.SalesOrder).where(m.SalesOrder.customer_code == q.customer_code)
    status = getattr(q, "status", None)
    if status == "pending":
        stmt = stmt.where(m.SalesOrder.status.in_(("open", "reserved")))
    elif status:
        stmt = stmt.where(m.SalesOrder.status == status)
    exclude_id = getattr(q, "exclude_order_id", None)
    if exclude_id:
        stmt = stmt.where(m.SalesOrder.id != exclude_id)
    return [
        s.OrderInfo.model_validate(r)
        for r in db.scalars(
            stmt.order_by(m.SalesOrder.created_at.desc(), m.SalesOrder.id)
        )
    ]


def get_order_lines(db: Session, q: s.OrderRef) -> list[s.LineInfo]:
    """List every active line of one exact sales order in part-code order.

    Input: exact order_id. Each output row contains part_code, ordered quantity,
    shipped quantity and captured unit_price. Select to inspect order requirements.
    This returns a typed collection that can be used by a bounded read-only
    foreach task when the downstream tool accepts the mapped item fields.
    """
    exact(db, m.SalesOrder, q.order_id)
    stmt = select(m.SalesLine).where(
        m.SalesLine.order_id == q.order_id, m.SalesLine.active
    )
    return [
        s.LineInfo.model_validate(r)
        for r in db.scalars(stmt.order_by(m.SalesLine.part_code))
    ]


def get_delivery_date(db: Session, q: s.OrderRef) -> s.Delivery:
    """Distinguish requested delivery from latest shipment ETA and final delivery."""
    order = exact(db, m.SalesOrder, q.order_id)
    shipments = list(
        db.scalars(
            select(m.Shipment).where(
                m.Shipment.order_id == q.order_id, m.Shipment.status != "cancelled"
            )
        )
    )
    delivered = (
        shipments
        and order.status == "fulfilled"
        and all(r.delivered_date for r in shipments)
    )
    return s.Delivery(
        requested_date=order.requested_date,
        expected_date=max((r.expected_date for r in shipments), default=None),
        delivered_date=max(r.delivered_date for r in shipments) if delivered else None,
    )


def get_shipment_status(db: Session, q: s.ShipmentRef) -> s.ShipmentInfo:
    """Return tracking and delivery state by shipment ID."""
    return s.ShipmentInfo.model_validate(exact(db, m.Shipment, q.shipment_id))


def get_supplier_details(db: Session, q: s.SupplierRef) -> s.SupplierInfo:
    """Look up a supplier by master code."""
    return s.SupplierInfo.model_validate(exact(db, m.Supplier, q.supplier_code))


def check_pending_purchase_orders(db: Session, q: s.Pending) -> list[s.PurchaseInfo]:
    """List pending and amended purchase orders by expected delivery."""
    po = m.PurchaseOrder
    stmt = select(po).where(po.status.in_(["pending", "amended"]))
    if q.supplier_code:
        exact(db, m.Supplier, q.supplier_code)
        stmt = stmt.where(po.supplier_code == q.supplier_code)
    return [
        s.PurchaseInfo.model_validate(r)
        for r in db.scalars(stmt.order_by(po.expected_date, po.id).limit(q.limit))
    ]


def _production_filters(q: s.ProductionFilter):
    filters = [m.ProductionOrder.product == q.product] if q.product else []
    if q.status == "pending":
        filters.append(m.ProductionOrder.status.in_(("planned", "in_progress", "on_hold")))
    elif q.status:
        filters.append(m.ProductionOrder.status == q.status)
    if q.delayed_only:
        filters.extend(
            (
                m.ProductionOrder.expected_completion_date < date.today(),
                m.ProductionOrder.completed_quantity < m.ProductionOrder.planned_quantity,
                m.ProductionOrder.status.in_(("planned", "in_progress", "on_hold")),
            )
        )
    if isinstance(q, s.ProductionOrderQuery):
        model = m.ProductionOrder
        for column, lower, upper in (
            (model.start_date, q.start_date_from, q.start_date_to),
            (model.expected_completion_date, q.due_date_from, q.due_date_to),
        ):
            if lower:
                filters.append(column >= lower)
            if upper:
                filters.append(column <= upper)
        if q.quantity_field:
            column = getattr(model, q.quantity_field)
            value = q.quantity_value
            filters.append(
                {
                    "eq": column == value,
                    "lt": column < value,
                    "lte": column <= value,
                    "gt": column > value,
                    "gte": column >= value,
                }[q.quantity_operator]
            )
    return filters


def list_production_orders(
    db: Session, q: s.ProductionOrderQuery
) -> s.ProductionOrderPage:
    """List all production orders in stable ID order with bounded pagination."""
    from sqlalchemy import func

    model = m.ProductionOrder
    stmt = select(model)
    filters = _production_filters(q)
    if filters:
        stmt = stmt.where(*filters)
    total = db.scalar(select(func.count()).select_from(stmt.subquery())) or 0
    sort_columns = {
        "default": model.id,
        "status": model.status,
        "start_date": model.start_date,
        "expected_completion_date": model.expected_completion_date,
        "planned_quantity": model.planned_quantity,
        "completed_quantity": model.completed_quantity,
    }
    sort_column = sort_columns[q.sort_by]
    ordering = sort_column.desc() if q.descending else sort_column.asc()
    records = db.scalars(stmt.order_by(ordering, model.id).offset(q.offset).limit(q.limit)).all()
    if q.product and any(row.product != q.product for row in records):
        raise Rejected("result_validation_failed", "Production product mismatch")
    return s.ProductionOrderPage(
        total=total,
        limit=q.limit,
        offset=q.offset,
        records=tuple(s.ProductionOrderInfo.model_validate(row) for row in records),
    )


def filter_production_orders(
    db: Session, q: s.ProductionOrderQuery
) -> s.ProductionOrderPage:
    """Filter production orders by status or incomplete orders past their due date."""
    return list_production_orders(db, q)


def count_production_orders(
    db: Session, q: s.ProductionFilter
) -> s.ProductionOrderCount:
    """Count production orders matching a status or delayed-only filter."""
    from sqlalchemy import func

    stmt = select(func.count()).select_from(m.ProductionOrder)
    filters = _production_filters(q)
    if filters:
        stmt = stmt.where(*filters)
    return s.ProductionOrderCount(total=db.scalar(stmt) or 0)


def search_production_orders(
    db: Session, q: s.Search
) -> list[s.ProductionOrderInfo]:
    """Search production IDs, products and part codes as candidates for review."""
    model = m.ProductionOrder
    stmt = select(model).where(
        or_(
            model.id.icontains(q.query, autoescape=True),
            model.product.icontains(q.query, autoescape=True),
            model.part_code.icontains(q.query, autoescape=True),
        )
    )
    return [
        s.ProductionOrderInfo.model_validate(row)
        for row in db.scalars(stmt.order_by(model.id).limit(q.limit))
    ]


def check_order_fulfilment(db: Session, q: s.OrderRef) -> s.Fulfilment:
    """Summarize aggregate sales-order allocation and shipment progress.

    Input: exact order_id. Outputs: order status, total ordered/shipped/reserved/
    outstanding quantities and fully_allocated. Select for aggregate fulfilment
    state. This compares existing reservations with remaining order quantity; it
    does not inspect available stock separately for every part on the order, and
    therefore cannot establish inventory sufficiency for an unreserved order.
    """
    order = exact(db, m.SalesOrder, q.order_id)
    lines = get_order_lines(db, q)
    quantity = sum((r.quantity for r in lines), Decimal(0))
    shipped = sum((r.shipped for r in lines), Decimal(0))
    reserved = sum(
        db.scalars(
            select(m.Reservation.quantity).where(m.Reservation.order_id == q.order_id)
        ),
        Decimal(0),
    )
    remaining = quantity - shipped if order.status != "cancelled" else Decimal(0)
    return s.Fulfilment(
        order_id=q.order_id,
        status=order.status,
        ordered=quantity,
        shipped=shipped,
        reserved=reserved,
        outstanding=remaining,
        fully_allocated=order.status != "cancelled" and remaining == reserved,
    )


def check_order_inventory_sufficiency(
    db: Session, q: s.OrderRef
) -> s.OrderInventorySufficiency:
    """Assess current default-location inventory for every exact order part.

    Input: one exact order_id. Output: per-part ordered, shipped, outstanding,
    reservation for this order, on-hand, total reserved, currently available,
    supply available to this order, shortage and sufficiency. Duplicate line and
    reservation quantities are grouped by exact part code in SQL. Completed and
    cancelled orders are labeled and are not assigned a historical shortage.
    This is a current inventory snapshot; historical inventory is not inferred.
    """
    order = exact(db, m.SalesOrder, q.order_id)
    lines = (
        select(
            m.SalesLine.part_code.label("part_code"),
            func.sum(m.SalesLine.quantity).label("ordered"),
            func.sum(m.SalesLine.shipped).label("shipped"),
            func.sum(m.SalesLine.quantity - m.SalesLine.shipped).label("outstanding"),
        )
        .where(m.SalesLine.order_id == q.order_id, m.SalesLine.active)
        .group_by(m.SalesLine.part_code)
        .subquery()
    )
    reservations = (
        select(
            m.Reservation.part_code.label("part_code"),
            func.sum(m.Reservation.quantity).label("reserved_for_order"),
        )
        .where(m.Reservation.order_id == q.order_id, m.Reservation.status == "active")
        .group_by(m.Reservation.part_code)
        .subquery()
    )
    statement = (
        select(
            lines.c.part_code,
            lines.c.ordered,
            lines.c.shipped,
            lines.c.outstanding,
            func.coalesce(reservations.c.reserved_for_order, 0).label("reserved_for_order"),
            func.coalesce(m.Inventory.on_hand, 0).label("on_hand"),
            func.coalesce(m.Inventory.reserved, 0).label("reserved_total"),
        )
        .select_from(lines)
        .outerjoin(
            reservations,
            reservations.c.part_code == lines.c.part_code,
        )
        .outerjoin(
            m.Inventory,
            and_(
                m.Inventory.part_code == lines.c.part_code,
                m.Inventory.warehouse_code == m.DEFAULT_WAREHOUSE_CODE,
            ),
        )
        .order_by(lines.c.part_code)
    )
    assessment = (
        "cancelled"
        if order.status == "cancelled"
        else "already_fulfilled"
        if order.status == "fulfilled"
        else "current_inventory"
    )
    output = []
    for row in db.execute(statement).mappings():
        ordered = Decimal(row["ordered"] or 0)
        shipped = Decimal(row["shipped"] or 0)
        outstanding = (
            Decimal(0)
            if assessment != "current_inventory"
            else max(Decimal(0), ordered - shipped)
        )
        reserved_for_order = Decimal(row["reserved_for_order"] or 0)
        on_hand = Decimal(row["on_hand"] or 0)
        reserved_total = Decimal(row["reserved_total"] or 0)
        available = max(Decimal(0), on_hand - reserved_total)
        supply_for_order = available + reserved_for_order
        line_sufficient = (
            None
            if assessment != "current_inventory"
            else outstanding <= supply_for_order
        )
        shortage = (
            Decimal(0)
            if assessment != "current_inventory"
            else max(Decimal(0), outstanding - supply_for_order)
        )
        output.append(
            s.OrderInventoryLine(
                part_code=row["part_code"],
                ordered=ordered,
                shipped=shipped,
                outstanding=outstanding,
                reserved_for_order=reserved_for_order,
                on_hand=on_hand,
                reserved_total=reserved_total,
                available=available,
                supply_for_order=supply_for_order,
                shortage=shortage,
                sufficient=line_sufficient,
            )
        )
    sufficient = (
        None
        if assessment != "current_inventory" or not output
        else all(line.sufficient for line in output)
    )
    return s.OrderInventorySufficiency(
        order_id=q.order_id,
        status=order.status,
        assessment=assessment,
        assessment_scope="single_order_current_snapshot",
        sufficient=sufficient,
        lines=tuple(output),
    )


def list_business_records(db: Session, q: s.RecordQuery) -> s.RecordPage:
    """List a collection; IDs are optional. Inventory supports quantity_field=on_hand/reserved/available, quantity_operator=eq/lt/lte/gt/gte and quantity_value; filters apply before count and pagination."""
    from sqlalchemy import and_, func

    entity = q.entity
    if entity == "customers":
        model = m.Customer
        stmt = select(model)
        filters = [
            f
            for f in (
                model.active == q.active if q.active is not None else None,
                model.code == q.customer_code if q.customer_code else None,
            )
            if f is not None
        ]
    elif entity == "suppliers":
        model = m.Supplier
        stmt = select(model)
        filters = [model.active == q.active] if q.active is not None else []
        if q.supplier_code:
            filters.append(model.code == q.supplier_code)
    elif entity == "orders":
        model = m.SalesOrder
        stmt = select(model)
        filters = []
        if q.customer_code:
            filters.append(model.customer_code == q.customer_code)
        if q.order_id:
            filters.append(model.id == q.order_id)
        if q.status == "pending":
            filters.append(model.status.in_(("open", "reserved")))
        elif q.status:
            filters.append(model.status == q.status)
    elif entity == "purchase_orders":
        model = m.PurchaseOrder
        stmt = select(model)
        filters = []
        if q.supplier_code:
            filters.append(model.supplier_code == q.supplier_code)
        if q.purchase_order_id:
            filters.append(model.id == q.purchase_order_id)
        if q.status:
            filters.append(model.status == q.status)
    elif entity == "shipments":
        model = m.Shipment
        stmt = select(model)
        filters = []
        if q.status:
            filters.append(model.status == q.status)
        if q.order_id:
            filters.append(model.order_id == q.order_id)
        if q.customer_code:
            stmt = stmt.join(m.SalesOrder, model.order_id == m.SalesOrder.id)
            filters.append(m.SalesOrder.customer_code == q.customer_code)
        if q.shipment_id:
            filters.append(model.id == q.shipment_id)
        if q.delayed_only:
            filters.append(model.status == "delayed")
    else:
        model = m.Inventory
        stmt = select(model)
        filters = [model.warehouse_code == m.DEFAULT_WAREHOUSE_CODE]
        if q.part_code:
            filters.append(model.part_code == q.part_code)
        if q.out_of_stock:
            filters.append(model.on_hand <= model.reserved)
        stmt = stmt.join(m.Part, m.Part.code == model.part_code)
        if q.category:
            filters.append(m.Part.category == q.category)
    searchable = {
        "customers": (m.Customer.code, m.Customer.name),
        "suppliers": (m.Supplier.code, m.Supplier.name),
        "orders": (m.SalesOrder.id, m.SalesOrder.customer_po),
        "purchase_orders": (m.PurchaseOrder.id,),
        "shipments": (m.Shipment.id, m.Shipment.tracking_code),
        "inventory": (m.Inventory.part_code, m.Part.name),
    }[entity]
    if q.query:
        filters.append(or_(*(column.icontains(q.query, autoescape=True) for column in searchable)))
    if q.date_from or q.date_to:
        date_columns = {
            "orders": {"default": m.SalesOrder.requested_date, "requested": m.SalesOrder.requested_date},
            "purchase_orders": {"default": m.PurchaseOrder.expected_date, "expected": m.PurchaseOrder.expected_date},
            "shipments": {"default": m.Shipment.expected_date, "expected": m.Shipment.expected_date},
        }
        column = date_columns.get(entity, {}).get(q.date_field)
        if column is None:
            raise Rejected("invalid_filter", "Date filter does not apply to this entity")
        if q.date_from:
            filters.append(column >= q.date_from)
        if q.date_to:
            filters.append(column <= q.date_to)
    if q.quantity_field:
        if entity != "inventory":
            raise Rejected("invalid_filter", "Quantity filter applies only to inventory")
        column = {
            "on_hand": m.Inventory.on_hand,
            "reserved": m.Inventory.reserved,
            "available": m.Inventory.on_hand - m.Inventory.reserved,
        }[q.quantity_field]
        value = q.quantity_value
        filters.append(
            {
                "eq": column == value,
                "lt": column < value,
                "lte": column <= value,
                "gt": column > value,
                "gte": column >= value,
            }[q.quantity_operator]
        )
    if q.entity in ("customers", "suppliers") and q.status:
        raise Rejected("invalid_filter", "Status filter does not apply to this entity")
    if filters:
        stmt = stmt.where(and_(*filters))
    total = (
        db.scalar(select(func.count()).select_from(stmt.order_by(None).subquery())) or 0
    )
    ordering = {
        "customers": (m.Customer.code,),
        "suppliers": (m.Supplier.code,),
        "orders": (m.SalesOrder.created_at.desc(), m.SalesOrder.id),
        "purchase_orders": (m.PurchaseOrder.expected_date, m.PurchaseOrder.id),
        "shipments": (m.Shipment.expected_date, m.Shipment.id),
        "inventory": (m.Inventory.part_code,),
    }[entity]
    sort_fields = {
        "customers": {"status": None, "date": None, "code": m.Customer.code, "quantity": None},
        "suppliers": {"status": None, "date": None, "code": m.Supplier.code, "quantity": None},
        "orders": {"status": m.SalesOrder.status, "date": m.SalesOrder.requested_date, "code": m.SalesOrder.id, "quantity": None},
        "purchase_orders": {"status": m.PurchaseOrder.status, "date": m.PurchaseOrder.expected_date, "code": m.PurchaseOrder.id, "quantity": None},
        "shipments": {"status": m.Shipment.status, "date": m.Shipment.expected_date, "code": m.Shipment.id, "quantity": None},
        "inventory": {"status": None, "date": None, "code": m.Inventory.part_code, "quantity": m.Inventory.on_hand},
    }
    if entity == "inventory" and q.sort_by == "quantity":
        sort_fields["inventory"]["quantity"] = {
            "on_hand": m.Inventory.on_hand,
            "reserved": m.Inventory.reserved,
            "available": m.Inventory.on_hand - m.Inventory.reserved,
        }[q.sort_quantity_field or q.quantity_field or "on_hand"]
    explicit_sort = sort_fields[entity][q.sort_by] if q.sort_by != "default" else None
    if q.sort_by != "default" and explicit_sort is None:
        raise Rejected("invalid_sort", "Sort field does not apply to this entity")
    if explicit_sort is not None:
        tie_breaker = {
            "customers": m.Customer.code,
            "suppliers": m.Supplier.code,
            "orders": m.SalesOrder.id,
            "purchase_orders": m.PurchaseOrder.id,
            "shipments": m.Shipment.id,
            "inventory": m.Inventory.part_code,
        }[entity]
        ordering = (explicit_sort.desc() if q.descending else explicit_sort.asc(),)
        if explicit_sort is not tie_breaker:
            ordering += (tie_breaker.asc(),)
    records = []
    if entity == "inventory":
        stmt = stmt.add_columns(m.Part.category)
    for result in db.execute(stmt.order_by(*ordering).offset(q.offset).limit(q.limit)):
        row = result[0]
        # Defense in depth: verify the selected page still satisfies the exact
        # typed request before it is returned as evidence to the agent.
        if q.entity == "inventory":
            available = row.on_hand - row.reserved
            numeric_value = {
                "on_hand": row.on_hand,
                "reserved": row.reserved,
                "available": available,
            }.get(q.quantity_field)
            numeric_match = q.quantity_field is None or (
                numeric_value == q.quantity_value if q.quantity_operator == "eq"
                else numeric_value < q.quantity_value if q.quantity_operator == "lt"
                else numeric_value <= q.quantity_value if q.quantity_operator == "lte"
                else numeric_value > q.quantity_value if q.quantity_operator == "gt"
                else numeric_value >= q.quantity_value
            )
            matches = (
                (not q.part_code or row.part_code == q.part_code)
                and (not q.out_of_stock or available <= 0)
                and (not q.category or result[1] == q.category)
                and numeric_match
            )
            if not matches:
                raise Rejected("result_validation_failed", "Inventory result violated a requested filter")
        else:
            id_field = {
                "customers": ("code", q.customer_code),
                "suppliers": ("code", q.supplier_code),
                "orders": ("id", q.order_id),
                "purchase_orders": ("id", q.purchase_order_id),
                "shipments": ("id", q.shipment_id),
            }.get(q.entity)
            if id_field and id_field[1] and getattr(row, id_field[0]) != id_field[1]:
                raise Rejected("result_validation_failed", "Result violated an exact identifier filter")
            if q.entity == "purchase_orders" and q.supplier_code and row.supplier_code != q.supplier_code:
                raise Rejected("result_validation_failed", "Purchase order supplier mismatch")
            if q.entity == "shipments" and q.order_id and row.order_id != q.order_id:
                raise Rejected("result_validation_failed", "Shipment order mismatch")
            if q.entity == "orders" and q.customer_code and row.customer_code != q.customer_code:
                raise Rejected("result_validation_failed", "Order result violated a customer identifier filter")
        if q.status:
            allowed_statuses = {"open", "reserved"} if q.entity == "orders" and q.status == "pending" else {q.status}
            if getattr(row, "status", None) not in allowed_statuses:
                raise Rejected("result_validation_failed", "Result violated a requested status filter")
        if q.active is not None and getattr(row, "active", None) != q.active:
            raise Rejected("result_validation_failed", "Result violated an active-state filter")
        if q.delayed_only and getattr(row, "status", None) != "delayed":
            raise Rejected("result_validation_failed", "Result violated a delayed-only filter")
        if q.date_from or q.date_to:
            date_column = {
                "orders": "requested_date",
                "purchase_orders": "expected_date",
                "shipments": "expected_date",
            }.get(q.entity)
            result_date = getattr(row, date_column) if date_column else None
            if result_date is None or (q.date_from and result_date < q.date_from) or (q.date_to and result_date > q.date_to):
                raise Rejected("result_validation_failed", "Result violated a requested date filter")
        if entity == "inventory":
            value = stock(row).model_dump(mode="json")
            value["out_of_stock"] = row.on_hand <= row.reserved
        else:
            value = {
                column.key: getattr(row, column.key) for column in row.__table__.columns
            }
        records.append(value)
    return s.RecordPage(
        entity=entity,
        total=total,
        limit=q.limit,
        offset=q.offset,
        records=tuple(records),
    )


def aggregate_business_records(db: Session, q: s.AggregateQuery) -> s.AggregateResult:
    """Aggregate a collection without record IDs: safe count or inventory sums grouped by an approved field."""
    from sqlalchemy import func

    models = {
        "customers": m.Customer,
        "orders": m.SalesOrder,
        "inventory": m.Inventory,
        "suppliers": m.Supplier,
        "purchase_orders": m.PurchaseOrder,
        "shipments": m.Shipment,
    }
    model = models[q.entity]
    if q.metric != "count" and q.entity != "inventory":
        raise Rejected("invalid_aggregation", "Stock sums apply to inventory only")
    group_columns = {
        "none": None,
        "status": getattr(model, "status", None),
        "active": getattr(model, "active", None),
        "category": m.Part.category if q.entity == "inventory" else None,
    }
    group_column = group_columns[q.group_by]
    if q.group_by != "none" and group_column is None:
        raise Rejected("invalid_group", "Grouping field does not apply to this entity")
    if q.metric == "count":
        value = func.count()
    elif q.metric == "on_hand":
        value = func.sum(m.Inventory.on_hand)
    elif q.metric == "reserved":
        value = func.sum(m.Inventory.reserved)
    else:
        value = func.sum(m.Inventory.on_hand - m.Inventory.reserved)
    stmt = select(value)
    if group_column is not None:
        stmt = select(group_column, value).group_by(group_column).order_by(group_column)
    else:
        stmt = stmt.select_from(model)
    if q.entity == "inventory":
        stmt = stmt.where(m.Inventory.warehouse_code == m.DEFAULT_WAREHOUSE_CODE)
    if q.entity == "inventory" and q.group_by == "category":
        stmt = stmt.select_from(m.Inventory).join(m.Part, m.Part.code == m.Inventory.part_code)
    for key, entity in (("customer_code","orders"), ("supplier_code","purchase_orders")):
        code = getattr(q,key)
        if code:
            if q.entity != entity:
                raise Rejected("invalid_filter","Name scope does not apply")
            stmt = stmt.where(getattr(model,key)==code)
    if q.status == "pending" and q.entity == "orders":
        stmt = stmt.where(model.status.in_(("open","reserved")))
    elif q.status:
        if not hasattr(model, "status"):
            raise Rejected("invalid_filter", "Status does not apply to this entity")
        stmt = stmt.where(model.status == q.status)
    if group_column is None:
        return s.AggregateResult(
            entity=q.entity,
            metric=q.metric,
            group_by=q.group_by,
            groups=(s.AggregateRow(key=None, value=db.scalar(stmt) or 0),),
        )
    return s.AggregateResult(
        entity=q.entity,
        metric=q.metric,
        group_by=q.group_by,
        groups=tuple(
            s.AggregateRow(key=str(key), value=amount or 0)
            for key, amount in db.execute(stmt)
        ),
    )


def get_customer_order_fulfilment(
    db: Session, q: s.CustomerOrderFulfilmentRequest
) -> s.CustomerOrderFulfilmentResult:
    """List one customer's orders and fulfilment details using bounded set-based SQL.

    Executes a constant number of SQL statements regardless of order count
    (customer check, order rows, and one grouped lines/reservations aggregate).
    """
    exact(db, m.Customer, q.customer_code)
    order_stmt = select(m.SalesOrder).where(m.SalesOrder.customer_code == q.customer_code)
    if q.status == "pending":
        order_stmt = order_stmt.where(m.SalesOrder.status.in_(("open", "reserved")))
    elif q.status:
        order_stmt = order_stmt.where(m.SalesOrder.status == q.status)
    orders = list(
        db.scalars(
            order_stmt.order_by(m.SalesOrder.created_at.desc(), m.SalesOrder.id)
        )
    )
    if not orders:
        return s.CustomerOrderFulfilmentResult(customer_code=q.customer_code, records=())

    order_ids = [row.id for row in orders]
    lines_agg = (
        select(
            m.SalesLine.order_id.label("order_id"),
            func.coalesce(func.sum(m.SalesLine.quantity), 0).label("ordered"),
            func.coalesce(func.sum(m.SalesLine.shipped), 0).label("shipped"),
        )
        .where(m.SalesLine.order_id.in_(order_ids), m.SalesLine.active)
        .group_by(m.SalesLine.order_id)
        .subquery()
    )
    res_agg = (
        select(
            m.Reservation.order_id.label("order_id"),
            func.coalesce(func.sum(m.Reservation.quantity), 0).label("reserved"),
        )
        .where(m.Reservation.order_id.in_(order_ids))
        .group_by(m.Reservation.order_id)
        .subquery()
    )
    agg_stmt = (
        select(
            m.SalesOrder.id.label("order_id"),
            func.coalesce(lines_agg.c.ordered, 0).label("ordered"),
            func.coalesce(lines_agg.c.shipped, 0).label("shipped"),
            func.coalesce(res_agg.c.reserved, 0).label("reserved"),
        )
        .select_from(m.SalesOrder)
        .outerjoin(lines_agg, lines_agg.c.order_id == m.SalesOrder.id)
        .outerjoin(res_agg, res_agg.c.order_id == m.SalesOrder.id)
        .where(m.SalesOrder.id.in_(order_ids))
    )
    totals_by_order = {
        row["order_id"]: (
            Decimal(row["ordered"] or 0),
            Decimal(row["shipped"] or 0),
            Decimal(row["reserved"] or 0),
        )
        for row in db.execute(agg_stmt).mappings()
    }
    records = []
    for order in orders:
        ordered, shipped, reserved = totals_by_order.get(
            order.id, (Decimal(0), Decimal(0), Decimal(0))
        )
        remaining = ordered - shipped if order.status != "cancelled" else Decimal(0)
        records.append(
            s.CustomerOrderFulfilmentRow(
                order=s.OrderInfo.model_validate(order),
                fulfilment=s.Fulfilment(
                    order_id=order.id,
                    status=order.status,
                    ordered=ordered,
                    shipped=shipped,
                    reserved=reserved,
                    outstanding=remaining,
                    fully_allocated=order.status != "cancelled" and remaining == reserved,
                ),
            )
        )
    return s.CustomerOrderFulfilmentResult(
        customer_code=q.customer_code,
        records=tuple(records),
    )


def resolve_po_party(db: Session, q: s.POInquiry) -> s.PartyResolution:
    """Resolve an exact PO in the requested namespace. Return only the requested party."""
    ref = q.po_reference
    procurement = db.get(m.PurchaseOrder, ref) if q.namespace != "customer" else None
    stmt = select(m.SalesOrder).where(m.SalesOrder.customer_po == ref)
    if q.customer_code:
        stmt = stmt.where(m.SalesOrder.customer_code == q.customer_code)
    sales = [] if q.namespace == "procurement" else db.scalars(stmt.limit(2)).all()
    if procurement and sales:
        return s.PartyResolution(decision="clarify", message=f"{ref} matches both a procurement PO and a customer PO. Which do you mean?")
    if len(sales) > 1:
        return s.PartyResolution(decision="clarify", message="Several customers use this PO reference. Please specify the customer code.")
    if not procurement and not sales:
        return s.PartyResolution(decision="clarify", message="No exact PO match in this scope. Please check the reference and PO type.")
    if procurement and q.target == "customer":
        return s.PartyResolution(decision="unsupported", message="This procurement PO links to a supplier. A customer lookup requires a customer PO reference or sales order.")
    if sales and q.target == "supplier":
        return s.PartyResolution(decision="unsupported", message="A customer PO has no direct supplier. Please specify a procurement PO.")
    party = exact(db, m.Supplier, procurement.supplier_code) if procurement else exact(db, m.Customer, sales[0].customer_code)
    return s.PartyResolution(email=party.email if q.include_email else None, decision="resolved", message=f"{q.target.title()} for {ref}", code=party.code, name=party.name, order_id=procurement.id if procurement else sales[0].id)


def order_portfolio(db: Session, q: s.PortfolioQuery) -> list[s.PortfolioRow]:
    """Rank active outstanding line value or assess pending orders independently, without joint allocation."""
    o, line, stock, reservation = m.SalesOrder, m.SalesLine, m.Inventory, m.Reservation
    outstanding = line.quantity - line.shipped
    count = func.count(func.distinct(o.id))
    value = func.sum(outstanding * line.unit_price)
    ranking = q.metric == "outstanding_value"
    common = q.metric == "common_shortages"
    party = m.Part if common else m.Customer
    stmt = (select(party.code, party.name, count, *([value] if ranking else []))
            .select_from(o).join(line, line.order_id == o.id)
            .join(party, party.code == (line.part_code if common else o.customer_code))
            .where(line.active, outstanding > 0, o.status.in_(("open","reserved","partial") if ranking else ("open","reserved")))
            .group_by(party.code, party.name))
    if ranking:
        stmt = stmt.order_by(value.desc(), party.code)
    else:
        held = (select(reservation.order_id, reservation.part_code, func.sum(reservation.quantity).label("qty"))
                .where(reservation.status == "active").group_by(reservation.order_id, reservation.part_code).subquery())
        stmt = (stmt.outerjoin(stock, and_(stock.part_code == line.part_code, stock.warehouse_code == o.warehouse_code))
                .outerjoin(held, and_(held.c.order_id == o.id, held.c.part_code == line.part_code))
                .where(outstanding > func.coalesce(stock.on_hand - stock.reserved, 0) + func.coalesce(held.c.qty, 0))
                .order_by(count.desc(), party.code))
        if common:
            stmt = stmt.having(count > 1)
    if q.limit:
        stmt = stmt.limit(q.limit)
    return [s.PortfolioRow(code=row[0], name=row[1], orders=row[2], outstanding_value=row[3] if ranking else None) for row in db.execute(stmt)]


def resolve_master_name(db: Session, q: s.MasterName) -> s.NameMatch:
    """Resolve a normalized master name with SQL pre-filtering to avoid full table scans.

    Prefixes are suggestions only for physical parts and production products.
    """
    import unicodedata

    def normalize(value):
        return " ".join(unicodedata.normalize("NFC", value).casefold().split())

    model = {"customers": m.Customer, "suppliers": m.Supplier, "parts": m.Part,
             "production_orders": m.ProductionOrder}[q.domain]
    name_col = model.product if model is m.ProductionOrder else model.name
    stmt = (
        select(model.product, model.product).distinct()
        if model is m.ProductionOrder
        else select(model.code, model.name)
    )
    wanted = normalize(q.name)
    # Push down an ASCII case-insensitive SQL pre-filter so large tables do not
    # load every row into Python. Multi-space or non-ASCII queries fall back to
    # full scan to guarantee identical Unicode NFC + whitespace semantics.
    tokens = wanted.split()
    if tokens and wanted.isascii():
        stmt = stmt.where(
            and_(*(name_col.icontains(tok, autoescape=True) for tok in tokens[:4]))
        )
    exact_hits, aliases = [], []
    for code, name in db.execute(stmt.order_by(stmt.selected_columns[0])):
        normalized = normalize(name)
        if normalized == wanted:
            exact_hits.append((code, name))
        elif wanted and normalized.startswith(wanted + " "):
            aliases.append((code, name))
    hits = exact_hits or aliases
    if len(hits) == 1 and (exact_hits or q.domain in {"customers", "suppliers"}):
        code, name = hits[0]
        return s.NameMatch(domain=q.domain, state="unique", key=code, name=name)
    return s.NameMatch(
        domain=q.domain,
        state="ambiguous" if hits else "missing",
        candidates=tuple(f"{name} ({code})" for code, name in hits[:5]),
    )


def query_relational(db: Session, q: RelationalQuery) -> RelationalResult:
    """Execute a validated, allowlisted, parameterized read-only relational query."""
    from .relational_query import execute_relational_query

    return execute_relational_query(db, q)
