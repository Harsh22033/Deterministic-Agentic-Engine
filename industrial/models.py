"""Relational state and immutable history. Codes are case-sensitive natural keys."""

from uuid import uuid4

from sqlalchemy import (
    JSON,
    Boolean,
    Column,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    func,
)
from sqlalchemy import CheckConstraint as Check
from sqlalchemy import ForeignKeyConstraint as FKs
from sqlalchemy import UniqueConstraint as Unique
from sqlalchemy.orm import DeclarativeBase


def uid():
    return str(uuid4())


class Base(DeclarativeBase):
    created_at = Column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


def key():
    return Column(String(64), primary_key=True, default=uid)


DEFAULT_FIELD = String(128)


def field(kind=DEFAULT_FIELD, **kwargs):
    return Column(kind, nullable=False, **kwargs)


def ref(target, *, pk=False, optional=False):
    return Column(
        String(64), ForeignKey(target), primary_key=pk, nullable=optional, index=not pk
    )


QTY = Numeric(15, 3)
PRICE = Numeric(15, 2)
TRANSITIONS = {
    "open": ("reserved", "cancelled"),
    "reserved": ("open", "partial", "fulfilled", "cancelled"),
    "partial": ("fulfilled",),
    "fulfilled": (),
    "cancelled": (),
}
DEFAULT_WAREHOUSE_CODE = "WH-01"


class Customer(Base):
    __tablename__ = "customers"
    code = key()
    name = field(index=True)
    email = field(String(254), unique=True)
    active = field(Boolean, default=True)


class Supplier(Base):
    __tablename__ = "suppliers"
    code = key()
    name = field(index=True)
    email = field(String(254), unique=True)
    active = field(Boolean, default=True)


class Part(Base):
    __tablename__ = "parts"
    code = key()
    name = field(index=True)
    category = field(index=True)
    supplier_code = ref("suppliers.code")
    unit_price = field(PRICE)
    lead_days = field(Integer)
    active = field(Boolean, default=True)
    __table_args__ = (
        Check("unit_price >= 0 AND lead_days >= 0"),
        Unique("supplier_code", "code"),
    )


class Warehouse(Base):
    __tablename__ = "warehouses"
    code = key()
    name = field(unique=True)
    active = field(Boolean, default=True)


class Inventory(Base):
    __tablename__ = "inventory"
    warehouse_code = ref("warehouses.code", pk=True)
    part_code = ref("parts.code", pk=True)
    on_hand = field(QTY)
    reserved = field(QTY, default=0)
    updated_at = field(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )
    __table_args__ = (
        Check("on_hand >= reserved AND reserved >= 0"),
        Index("ix_inventory_part", "part_code"),
    )


class IncomingEmail(Base):
    __tablename__ = "incoming_emails"
    message_id = Column(String(254), primary_key=True)
    customer_code = ref("customers.code")
    sender = field(String(254))
    subject = field(String(255))
    body = field(Text)
    attachments = field(JSON)
    status = field()
    __table_args__ = (
        Check("status IN ('received','review','accepted','rejected')"),
        Unique("customer_code", "message_id"),
    )


class SalesOrder(Base):
    __tablename__ = "sales_orders"
    id = key()
    customer_code = ref("customers.code")
    warehouse_code = ref("warehouses.code")
    customer_po = field(String(64))
    message_id = Column(String(254), unique=True)
    requested_date = field(Date, index=True)
    status = field(index=True)
    version = field(Integer, default=1)
    updated_at = field(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )
    __table_args__ = (
        Unique("customer_code", "customer_po", name="uq_customer_po"),
        Unique("id", "warehouse_code"),
        FKs(
            ["customer_code", "message_id"],
            ["incoming_emails.customer_code", "incoming_emails.message_id"],
        ),
        Check(
            "version > 0 AND status IN ('open','reserved','partial','fulfilled','cancelled')"
        ),
    )


class SalesLine(Base):
    __tablename__ = "sales_order_lines"
    order_id = ref("sales_orders.id", pk=True)
    part_code = ref("parts.code", pk=True)
    quantity = field(QTY)
    shipped = field(QTY, default=0)
    unit_price = field(PRICE)
    active = field(Boolean, default=True)
    __table_args__ = (
        Check("quantity > 0 AND shipped BETWEEN 0 AND quantity AND unit_price >= 0"),
        Index("ix_sales_line_part", "part_code"),
    )


class PurchaseOrder(Base):
    __tablename__ = "purchase_orders"
    id = key()
    supplier_code = ref("suppliers.code")
    warehouse_code = ref("warehouses.code")
    expected_date = field(Date, index=True)
    version = field(Integer, default=1)
    status = field(index=True)
    __table_args__ = (
        Check("version > 0 AND status IN ('pending','amended','received','cancelled')"),
        Unique("id", "supplier_code"),
    )


class PurchaseLine(Base):
    __tablename__ = "purchase_order_lines"
    purchase_id = Column(String(64), primary_key=True)
    part_code = Column(String(64), primary_key=True)
    supplier_code = field(String(64))
    quantity = field(QTY)
    unit_price = field(PRICE)
    __table_args__ = (
        FKs(
            ["purchase_id", "supplier_code"],
            ["purchase_orders.id", "purchase_orders.supplier_code"],
        ),
        FKs(["supplier_code", "part_code"], ["parts.supplier_code", "parts.code"]),
        Check("quantity > 0 AND unit_price >= 0"),
        Index("ix_purchase_part", "part_code"),
    )


class Shipment(Base):
    __tablename__ = "shipments"
    id = key()
    order_id = ref("sales_orders.id")
    tracking_code = field(unique=True)
    status = field(index=True)
    expected_date = field(Date)
    delivered_date = Column(Date)
    __table_args__ = (
        Check("status IN ('planned','in_transit','delayed','delivered','cancelled')"),
        Check("(status = 'delivered') = (delivered_date IS NOT NULL)"),
    )


class ProductionOrder(Base):
    __tablename__ = "production_orders"
    id = key()
    sales_order_id = ref("sales_orders.id", optional=True)
    part_code = ref("parts.code", optional=True)
    product = field(String(255), index=True)
    planned_quantity = field(QTY)
    completed_quantity = field(QTY, default=0)
    start_date = field(Date)
    expected_completion_date = field(Date, index=True)
    status = field(index=True)
    __table_args__ = (
        Check("planned_quantity > 0 AND completed_quantity >= 0 AND completed_quantity <= planned_quantity"),
        Check("status IN ('planned','in_progress','completed','on_hold','cancelled')"),
        Index("ix_production_status_due", "status", "expected_completion_date"),
    )


class Reservation(Base):
    __tablename__ = "inventory_reservations"
    order_id = Column(String(64), primary_key=True)
    part_code = Column(String(64), primary_key=True)
    warehouse_code = field(String(64))
    quantity = field(QTY)
    status = field()
    updated_at = field(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )
    __table_args__ = (
        FKs(
            ["order_id", "part_code"],
            ["sales_order_lines.order_id", "sales_order_lines.part_code"],
        ),
        FKs(
            ["warehouse_code", "part_code"],
            ["inventory.warehouse_code", "inventory.part_code"],
        ),
        Check(
            "(quantity > 0 AND status = 'active') OR (quantity = 0 AND status IN ('released','consumed'))"
        ),
        Index("ix_reservation_stock", "warehouse_code", "part_code"),
    )


class AgentRun(Base):
    __tablename__ = "agent_executions"
    id = key()
    actor = field()
    status = field()
    message_id = Column(
        String(254), ForeignKey("incoming_emails.message_id"), index=True
    )


class ToolRun(Base):
    __tablename__ = "tool_executions"
    id = key()
    agent_id = ref("agent_executions.id")
    name = field(index=True)
    status = field()
    error_code = Column(String(64))
    review_context = Column(JSON(none_as_null=True))
    duration_ms = field(Integer)
    attempts = field(Integer)


class Idempotency(Base):
    __tablename__ = "idempotency_records"
    key = Column(String(128), primary_key=True)
    tool_run_id = ref("tool_executions.id")
    fingerprint = field(String(64))
    response = field(JSON)


class Movement(Base):
    __tablename__ = "inventory_movements"
    id = key()
    warehouse_code = field(String(64))
    part_code = field(String(64))
    order_id = Column(String(64), nullable=True, index=True)
    tool_run_id = ref("tool_executions.id", optional=True)
    kind = field()
    hand_delta = field(QTY)
    reserved_delta = field(QTY)
    __table_args__ = (
        FKs(
            ["warehouse_code", "part_code"],
            ["inventory.warehouse_code", "inventory.part_code"],
        ),
        FKs(
            ["order_id", "part_code"],
            ["sales_order_lines.order_id", "sales_order_lines.part_code"],
        ),
        Check("hand_delta <> 0 OR reserved_delta <> 0"),
        Index("ix_movement_stock", "warehouse_code", "part_code", "created_at"),
    )


class OrderEvent(Base):
    __tablename__ = "order_events"
    id = key()
    order_id = ref("sales_orders.id", optional=True)
    purchase_id = ref("purchase_orders.id", optional=True)
    tool_run_id = ref("tool_executions.id", optional=True)
    version = field(Integer)
    kind = field()
    status = field()
    details = field(JSON)
    __table_args__ = (
        Check("(order_id IS NULL) <> (purchase_id IS NULL) AND version > 0"),
        Unique("order_id", "version"),
        Unique("purchase_id", "version"),
    )
