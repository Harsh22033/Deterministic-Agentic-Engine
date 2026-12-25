"""Public contracts. All master identifiers preserve punctuation and case."""

from datetime import date
from decimal import Decimal
from typing import Annotated, Literal

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, model_validator

Code = Annotated[
    str, Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9][A-Za-z0-9._/+-]*$")
]
Address = Annotated[str, Field(max_length=254, pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$")]
MessageID = Annotated[str, Field(min_length=1, max_length=254, pattern=r"^\S+$")]


def decimal_input(value):
    if isinstance(value, (bool, float)):
        raise ValueError("Use an integer or decimal string")  # noqa: TRY004 - Pydantic validation
    return value


Quantity = Annotated[
    Decimal,
    Field(gt=0, max_digits=15, decimal_places=3, allow_inf_nan=False),
    BeforeValidator(decimal_input),
]


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", from_attributes=True, frozen=True)


class Sender(Contract):
    address: Address
    name: str = Field(default="", max_length=128)


class Attachment(Contract):
    filename: str = Field(min_length=1, max_length=255, pattern=r"^[^/\\\x00]+$")
    content_type: str = Field(min_length=1, max_length=120)
    size_bytes: int = Field(ge=0, le=50_000_000, strict=True)
    sha256: str = Field(pattern="^[a-f0-9]{64}$")


class EmailPayload(Contract):
    message_id: MessageID
    sender: Sender
    subject: str = Field(min_length=1, max_length=255)
    body: str = Field(max_length=100000)
    attachments: tuple[Attachment, ...] = Field(default=(), max_length=20)


class Line(Contract):
    part_code: Code
    quantity: Quantity


class Lines(Contract):
    lines: tuple[Line, ...] = Field(min_length=1, max_length=100)

    @model_validator(mode="after")
    def distinct(self):
        if len({line.part_code for line in self.lines}) != len(self.lines):
            raise ValueError("Duplicate part codes require human review")
        return self


def calendar_day(value):
    if type(value) is date:
        return value
    if (
        not isinstance(value, str)
        or len(value) != 10
        or value[4] != "-"
        or value[7] != "-"
    ):
        raise ValueError("Expected ISO calendar day")
    return date.fromisoformat(value)


CalendarDay = Annotated[date, BeforeValidator(calendar_day)]


class ExtractedOrder(Lines):
    customer_code: Code
    customer_po: Code
    requested_date: CalendarDay


class ReviewReason(Contract):
    code: str
    field: str
    message: str


class ValidationResult(Contract):
    valid: bool
    review_reasons: tuple[ReviewReason, ...] = ()

    @model_validator(mode="after")
    def consistent(self):
        if self.valid == bool(self.review_reasons):
            raise ValueError("Review reasons must accompany invalid results only")
        return self


class CustomerRef(Contract):
    customer_code: Code


class CustomerOrdersRequest(CustomerRef):
    status: Literal["pending", "open", "reserved", "partial", "fulfilled", "cancelled"] | None = None
    exclude_order_id: Code | None = None


class SupplierRef(Contract):
    supplier_code: Code


class PartRef(Contract):
    part_code: Code


class AvailabilityRequest(PartRef):
    quantity: Quantity


class OrderRef(Contract):
    order_id: Code


class ShipmentRef(Contract):
    shipment_id: Code


class Search(Contract):
    query: str = Field(min_length=1, max_length=80, pattern=r"\S")
    limit: int = Field(default=25, ge=1, le=100)


class Pending(Contract):
    supplier_code: Code | None = None
    limit: int = Field(default=100, ge=1, le=500)


OrderStatus = Literal["open", "reserved", "partial", "fulfilled", "cancelled"]
PurchaseOrderStatus = Literal["pending", "amended", "received", "cancelled"]
ShipmentStatus = Literal["planned", "in_transit", "delayed", "delivered", "cancelled"]
ProductionStatus = Literal[
    "planned", "in_progress", "completed", "on_hold", "cancelled"
]


class ProductionFilter(Contract):
    product: str | None = Field(default=None,min_length=1,max_length=128)
    status: ProductionStatus | Literal["pending"] | None = None
    delayed_only: bool = False


class ProductionOrderQuery(ProductionFilter):
    limit: int = Field(default=50, ge=1, le=200, strict=True)
    offset: int = Field(default=0, ge=0, le=100000, strict=True)
    start_date_from: CalendarDay | None = None
    start_date_to: CalendarDay | None = None
    due_date_from: CalendarDay | None = None
    due_date_to: CalendarDay | None = None
    quantity_field: Literal["planned_quantity", "completed_quantity"] | None = None
    quantity_operator: Literal["eq", "lt", "lte", "gt", "gte"] | None = None
    quantity_value: Decimal | None = Field(default=None, ge=0, max_digits=15, decimal_places=3)
    sort_by: Literal["default", "status", "start_date", "expected_completion_date", "planned_quantity", "completed_quantity"] = "default"
    descending: bool = False

    @model_validator(mode="after")
    def valid_ranges(self):
        if self.start_date_from and self.start_date_to and self.start_date_from > self.start_date_to:
            raise ValueError("start date range is invalid")
        if self.due_date_from and self.due_date_to and self.due_date_from > self.due_date_to:
            raise ValueError("due date range is invalid")
        numeric_parts = (self.quantity_field, self.quantity_operator, self.quantity_value)
        if any(value is not None for value in numeric_parts) and not all(
            value is not None for value in numeric_parts
        ):
            raise ValueError("Numeric filters require a field, operator and value")
        return self


class ProductionOrderInfo(Contract):
    id: str
    sales_order_id: str | None
    part_code: str | None
    product: str
    planned_quantity: Decimal
    completed_quantity: Decimal
    start_date: date
    expected_completion_date: date
    status: ProductionStatus


class ProductionOrderPage(Contract):
    total: int
    limit: int
    offset: int
    records: tuple[ProductionOrderInfo, ...]


class ProductionOrderCount(Contract):
    total: int


class RecordQuery(Contract):
    entity: Literal[
        "customers", "orders", "inventory", "suppliers", "purchase_orders", "shipments"
    ]
    limit: int = Field(default=50, ge=1, le=200, strict=True)
    offset: int = Field(default=0, ge=0, le=100000, strict=True)
    status: OrderStatus | PurchaseOrderStatus | ShipmentStatus | Literal["pending"] | None = None
    customer_code: Code | None = None
    supplier_code: Code | None = None
    part_code: Code | None = None
    order_id: Code | None = None
    purchase_order_id: Code | None = None
    shipment_id: Code | None = None
    category: str | None = Field(default=None, min_length=1, max_length=64)
    active: bool | None = None
    out_of_stock: bool = False
    delayed_only: bool = False
    query: str | None = Field(default=None, min_length=1, max_length=80)
    date_from: CalendarDay | None = None
    date_to: CalendarDay | None = None
    date_field: Literal["default", "requested", "expected"] = "default"
    quantity_field: Literal["on_hand", "reserved", "available"] | None = None
    quantity_operator: Literal["eq", "lt", "lte", "gt", "gte"] | None = None
    quantity_value: Decimal | None = Field(default=None, ge=0, max_digits=15, decimal_places=3)
    sort_quantity_field: Literal["on_hand", "reserved", "available"] | None = None
    sort_by: Literal["default", "status", "date", "code", "quantity"] = "default"
    descending: bool = False

    @model_validator(mode="after")
    def valid_filter_combinations(self):
        if self.date_from and self.date_to and self.date_from > self.date_to:
            raise ValueError("date_from must not be after date_to")
        numeric_parts = (self.quantity_field, self.quantity_operator, self.quantity_value)
        if any(value is not None for value in numeric_parts) and not all(
            value is not None for value in numeric_parts
        ):
            raise ValueError("Numeric filters require a field, operator and value")
        if self.sort_quantity_field and self.entity != "inventory":
            raise ValueError("Quantity sorting applies only to inventory")
        if self.sort_quantity_field and self.sort_by != "quantity":
            raise ValueError("sort_quantity_field requires sort_by=quantity")
        return self


class RecordPage(Contract):
    entity: str
    total: int
    limit: int
    offset: int
    records: tuple[dict, ...]


class AggregateQuery(Contract):
    customer_code: Code | None = None
    supplier_code: Code | None = None
    entity: Literal[
        "customers", "orders", "inventory", "suppliers", "purchase_orders", "shipments"
    ]
    metric: Literal["count", "on_hand", "reserved", "available"] = "count"
    group_by: Literal["none", "status", "active", "category"] = "none"
    status: str | None = Field(default=None, min_length=1, max_length=32)


class AggregateRow(Contract):
    key: str | None
    value: Decimal


class AggregateResult(Contract):
    entity: str
    metric: str
    group_by: str
    groups: tuple[AggregateRow, ...]


class Write(Contract):
    idempotency_key: Annotated[
        str, Field(min_length=8, max_length=128, pattern=r"^[A-Za-z0-9._:-]+$")
    ]


class CreateOrder(Write, ExtractedOrder):
    email: EmailPayload | None = None


class Change(Write, OrderRef, CustomerRef):
    expected_version: int = Field(gt=0, strict=True)


class AmendOrder(Change, Lines):
    requested_date: CalendarDay


class CustomerInfo(Contract):
    code: str
    name: str
    email: str
    active: bool


class SupplierInfo(CustomerInfo):
    pass


class PartInfo(Contract):
    code: str
    name: str
    category: str
    supplier_code: str
    unit_price: Decimal
    lead_days: int
    active: bool


class Stock(Contract):
    part_code: str
    on_hand: Decimal
    reserved: Decimal
    available: Decimal


class Availability(Stock):
    enough: bool


class OrderInfo(Contract):
    id: str
    customer_code: str
    customer_po: str
    warehouse_code: str
    status: str
    version: int
    requested_date: date


class LineInfo(Contract):
    part_code: str
    quantity: Decimal
    shipped: Decimal
    unit_price: Decimal


class Delivery(Contract):
    requested_date: date
    expected_date: date | None
    delivered_date: date | None


class ShipmentInfo(Contract):
    id: str
    order_id: str
    tracking_code: str
    status: str
    expected_date: date
    delivered_date: date | None


class PurchaseInfo(Contract):
    id: str
    supplier_code: str
    warehouse_code: str
    expected_date: date
    status: str
    version: int


class Fulfilment(Contract):
    order_id: str
    status: str
    ordered: Decimal
    shipped: Decimal
    reserved: Decimal
    outstanding: Decimal
    fully_allocated: bool


class OrderInventoryLine(Contract):
    part_code: Code
    ordered: Decimal
    shipped: Decimal
    outstanding: Decimal
    reserved_for_order: Decimal
    on_hand: Decimal
    reserved_total: Decimal
    available: Decimal
    supply_for_order: Decimal
    shortage: Decimal
    sufficient: bool | None


class OrderInventorySufficiency(Contract):
    order_id: Code
    status: OrderStatus
    assessment: Literal["current_inventory", "already_fulfilled", "cancelled"]
    assessment_scope: Literal["single_order_current_snapshot"]
    sufficient: bool | None
    lines: tuple[OrderInventoryLine, ...]


class CustomerOrderFulfilmentRequest(CustomerRef):
    status: Literal["pending", "open", "reserved", "partial", "fulfilled", "cancelled"] | None = None


class CustomerOrderFulfilmentRow(Contract):
    order: OrderInfo
    fulfilment: Fulfilment


class CustomerOrderFulfilmentResult(Contract):
    customer_code: str
    records: tuple[CustomerOrderFulfilmentRow, ...]


class Error(Contract):
    code: str
    message: str
    retryable: bool = False
    human_review: bool = False
    fields: tuple[str, ...] = ()


class Role(Contract):
    actor: str = Field(min_length=1, max_length=128)
    permissions: frozenset[Literal["read", "orders:write", "stock:write"]]


class POInquiry(Contract):
    include_email: bool = False
    po_reference: Code
    namespace: Literal["either", "procurement", "customer"]
    target: Literal["customer", "supplier"]
    customer_code: Code | None = None


class PartyResolution(Contract):
    email: Address | None = None
    decision: Literal["resolved", "clarify", "unsupported"]
    message: str
    code: str | None = None
    name: str | None = None
    order_id: str | None = None


class PortfolioQuery(Contract):
    metric: Literal["blocked_customers", "common_shortages", "outstanding_value"]
    limit: int | None = Field(default=None, ge=1, le=100, strict=True)


class PortfolioRow(Contract):
    code: str
    name: str
    orders: int
    outstanding_value: Decimal | None = None


class MasterName(Contract):
    domain: Literal["customers", "suppliers", "parts", "production_orders"]
    name: str = Field(min_length=1, max_length=128, pattern=r"\S")


class NameMatch(Contract):
    domain: str
    state: Literal["unique", "ambiguous", "missing"]
    key: str | None = None
    name: str | None = None
    candidates: tuple[str, ...] = ()
