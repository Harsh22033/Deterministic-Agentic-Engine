"""Allowlisted relational query catalog, typed IR, and SQLAlchemy compiler (M4).

Security and correctness invariants:
  - Only the 12 reviewed business tables are exposed. All 10 internal, audit,
    email-body, ledger, telemetry, and migration tables are strictly blocked.
  - Zero raw SQL, zero arbitrary table/column names, zero write operations.
  - All literal values are bound as typed SQLAlchemy parameters.
  - Mandatory customer authorization is AND-bound OUTSIDE any user OR/NOT tree
    and cannot be weakened or overridden by user predicates.
  - Fanout protection rejects SUM/AVG on parent-side columns across one-to-many
    joins and requires DISTINCT counting when needed.
  - Warehouse semantics are explicitly documented:
      * sales_orders.warehouse_code           = order assignment (historical)
      * inventory_reservations.warehouse_code = reservation warehouse (WH-01)
      * shipments                             = no origin warehouse column
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, Literal

from pydantic import BeforeValidator, Field, model_validator
from sqlalchemy import and_, asc, desc, func, not_, or_, select
from sqlalchemy.orm import Session, aliased

from . import models as m
from .errors import Rejected
from .schemas import Contract

# ---------------------------------------------------------------------------
# Internal / infrastructure tables explicitly excluded from relational queries
# ---------------------------------------------------------------------------

INTERNAL_TABLES: frozenset[str] = frozenset(
    {
        "incoming_emails",
        "agent_executions",
        "tool_executions",
        "idempotency_records",
        "inventory_movements",
        "order_events",
        "planner_runs",
        "planner_tasks",
        "planner_evaluations",
        "alembic_version",
    }
)

WAREHOUSE_NOTES: dict[str, str] = {
    "sales_orders": (
        "sales_orders.warehouse_code reflects order warehouse assignment (historical); "
        "active inventory reservations are consolidated at WH-01 (migration 0004), "
        "and shipments have no origin warehouse column."
    ),
    "inventory": (
        "Stock balances are consolidated at default warehouse WH-01 (migration 0004); "
        "other warehouses are inactive with zero balance."
    ),
    "inventory_reservations": (
        "inventory_reservations.warehouse_code reflects the reservation warehouse "
        "(consolidated at WH-01 per migration 0004)."
    ),
}

IDENTIFIER_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
MAX_JOINS = 5
MAX_SELECT = 20
MAX_METRICS = 10
MAX_GROUP_BY = 6
MAX_HAVING = 6
MAX_ORDER_BY = 6
MAX_PREDICATE_DEPTH = 4
MAX_PREDICATE_BRANCH = 32
MAX_LIMIT = 200
MAX_OFFSET = 100_000


@dataclass(frozen=True)
class RelJoinSpec:
    target: str
    cardinality: Literal["many_to_one", "one_to_many", "one_to_one"]
    join_pairs: tuple[tuple[str, str], ...]  # (source_col, target_col)
    description: str


@dataclass(frozen=True)
class RelEntitySpec:
    name: str
    model: type
    aliases: tuple[str, ...]
    primary_key: tuple[str, ...]
    columns: dict[str, str]  # col_name -> logical type: str|int|decimal|bool|date|datetime
    derived_metrics: dict[str, str]  # metric_name -> logical description
    relationships: tuple[RelJoinSpec, ...]
    email_access: Literal["none", "customer_bound", "catalog_only"]
    customer_key: str | None = None  # direct column holding customer_code if present
    order_fk: str | None = None  # direct FK column to sales_orders.id if present


def _derived_expr(entity: str, field: str, target_model):
    """Allowlisted derived SQLAlchemy expressions — never user-provided strings."""
    if entity == "inventory" and field == "available":
        return target_model.on_hand - target_model.reserved
    if entity == "sales_order_lines" and field == "outstanding":
        return target_model.quantity - target_model.shipped
    if entity == "sales_order_lines" and field == "line_value":
        return target_model.quantity * target_model.unit_price
    if entity == "sales_order_lines" and field == "outstanding_value":
        return (target_model.quantity - target_model.shipped) * target_model.unit_price
    if entity == "production_orders" and field == "remaining_quantity":
        return target_model.planned_quantity - target_model.completed_quantity
    return None


RELATIONAL_CATALOG: dict[str, RelEntitySpec] = {
    "customers": RelEntitySpec(
        name="customers",
        model=m.Customer,
        aliases=("customer", "client", "buyer"),
        primary_key=("code",),
        columns={
            "code": "str",
            "name": "str",
            "email": "str",
            "active": "bool",
            "created_at": "datetime",
        },
        derived_metrics={},
        relationships=(
            RelJoinSpec("sales_orders", "one_to_many", (("code", "customer_code"),), "Customer orders"),
        ),
        email_access="customer_bound",
        customer_key="code",
    ),
    "suppliers": RelEntitySpec(
        name="suppliers",
        model=m.Supplier,
        aliases=("supplier", "vendor"),
        primary_key=("code",),
        columns={
            "code": "str",
            "name": "str",
            "email": "str",
            "active": "bool",
            "created_at": "datetime",
        },
        derived_metrics={},
        relationships=(
            RelJoinSpec("parts", "one_to_many", (("code", "supplier_code"),), "Supplied parts"),
            RelJoinSpec("purchase_orders", "one_to_many", (("code", "supplier_code"),), "Supplier purchase orders"),
        ),
        email_access="none",
    ),
    "parts": RelEntitySpec(
        name="parts",
        model=m.Part,
        aliases=("part", "sku", "item"),
        primary_key=("code",),
        columns={
            "code": "str",
            "name": "str",
            "category": "str",
            "supplier_code": "str",
            "unit_price": "decimal",
            "lead_days": "int",
            "active": "bool",
            "created_at": "datetime",
        },
        derived_metrics={},
        relationships=(
            RelJoinSpec("suppliers", "many_to_one", (("supplier_code", "code"),), "Part supplier"),
            RelJoinSpec("inventory", "one_to_many", (("code", "part_code"),), "Part stock balances"),
            RelJoinSpec("sales_order_lines", "one_to_many", (("code", "part_code"),), "Order lines for part"),
            RelJoinSpec("purchase_order_lines", "one_to_many", (("code", "part_code"),), "PO lines for part"),
            RelJoinSpec("production_orders", "one_to_many", (("code", "part_code"),), "Production orders for part"),
        ),
        email_access="catalog_only",
    ),
    "warehouses": RelEntitySpec(
        name="warehouses",
        model=m.Warehouse,
        aliases=("warehouse", "location"),
        primary_key=("code",),
        columns={
            "code": "str",
            "name": "str",
            "active": "bool",
            "created_at": "datetime",
        },
        derived_metrics={},
        relationships=(
            RelJoinSpec("inventory", "one_to_many", (("code", "warehouse_code"),), "Warehouse inventory rows"),
            RelJoinSpec("sales_orders", "one_to_many", (("code", "warehouse_code"),), "Assigned sales orders (historical)"),
            RelJoinSpec("purchase_orders", "one_to_many", (("code", "warehouse_code"),), "Purchase orders for warehouse"),
            RelJoinSpec("inventory_reservations", "one_to_many", (("code", "warehouse_code"),), "Reservations at warehouse"),
        ),
        email_access="none",
    ),
    "inventory": RelEntitySpec(
        name="inventory",
        model=m.Inventory,
        aliases=("stock", "inventory_balance"),
        primary_key=("warehouse_code", "part_code"),
        columns={
            "warehouse_code": "str",
            "part_code": "str",
            "on_hand": "decimal",
            "reserved": "decimal",
            "updated_at": "datetime",
        },
        derived_metrics={"available": "on_hand - reserved"},
        relationships=(
            RelJoinSpec("parts", "many_to_one", (("part_code", "code"),), "Part master"),
            RelJoinSpec("warehouses", "many_to_one", (("warehouse_code", "code"),), "Warehouse master"),
            RelJoinSpec(
                "inventory_reservations",
                "one_to_many",
                (("warehouse_code", "warehouse_code"), ("part_code", "part_code")),
                "Active/historical reservations",
            ),
        ),
        email_access="none",
    ),
    "sales_orders": RelEntitySpec(
        name="sales_orders",
        model=m.SalesOrder,
        aliases=("sales order", "order"),
        primary_key=("id",),
        columns={
            "id": "str",
            "customer_code": "str",
            "warehouse_code": "str",
            "customer_po": "str",
            "requested_date": "date",
            "status": "str",
            "version": "int",
            "created_at": "datetime",
            "updated_at": "datetime",
        },
        derived_metrics={},
        relationships=(
            RelJoinSpec("customers", "many_to_one", (("customer_code", "code"),), "Order customer"),
            RelJoinSpec("warehouses", "many_to_one", (("warehouse_code", "code"),), "Assigned warehouse (historical)"),
            RelJoinSpec("sales_order_lines", "one_to_many", (("id", "order_id"),), "Order line items"),
            RelJoinSpec("shipments", "one_to_many", (("id", "order_id"),), "Order shipments"),
            RelJoinSpec("production_orders", "one_to_many", (("id", "sales_order_id"),), "Linked production orders"),
            RelJoinSpec("inventory_reservations", "one_to_many", (("id", "order_id"),), "Order reservations"),
        ),
        email_access="customer_bound",
        customer_key="customer_code",
    ),
    "sales_order_lines": RelEntitySpec(
        name="sales_order_lines",
        model=m.SalesLine,
        aliases=("order line", "line item"),
        primary_key=("order_id", "part_code"),
        columns={
            "order_id": "str",
            "part_code": "str",
            "quantity": "decimal",
            "shipped": "decimal",
            "unit_price": "decimal",
            "active": "bool",
        },
        derived_metrics={
            "outstanding": "quantity - shipped",
            "line_value": "quantity * unit_price",
            "outstanding_value": "(quantity - shipped) * unit_price",
        },
        relationships=(
            RelJoinSpec("sales_orders", "many_to_one", (("order_id", "id"),), "Parent sales order"),
            RelJoinSpec("parts", "many_to_one", (("part_code", "code"),), "Line part"),
            RelJoinSpec(
                "inventory_reservations",
                "one_to_many",
                (("order_id", "order_id"), ("part_code", "part_code")),
                "Reservations for line",
            ),
        ),
        email_access="customer_bound",
        order_fk="order_id",
    ),
    "purchase_orders": RelEntitySpec(
        name="purchase_orders",
        model=m.PurchaseOrder,
        aliases=("purchase order", "procurement po"),
        primary_key=("id",),
        columns={
            "id": "str",
            "supplier_code": "str",
            "warehouse_code": "str",
            "expected_date": "date",
            "version": "int",
            "status": "str",
            "created_at": "datetime",
        },
        derived_metrics={},
        relationships=(
            RelJoinSpec("suppliers", "many_to_one", (("supplier_code", "code"),), "PO supplier"),
            RelJoinSpec("warehouses", "many_to_one", (("warehouse_code", "code"),), "PO destination warehouse"),
            RelJoinSpec("purchase_order_lines", "one_to_many", (("id", "purchase_id"),), "PO line items"),
        ),
        email_access="none",
    ),
    "purchase_order_lines": RelEntitySpec(
        name="purchase_order_lines",
        model=m.PurchaseLine,
        aliases=("purchase order line", "po line"),
        primary_key=("purchase_id", "part_code"),
        columns={
            "purchase_id": "str",
            "part_code": "str",
            "supplier_code": "str",
            "quantity": "decimal",
            "unit_price": "decimal",
        },
        derived_metrics={},
        relationships=(
            RelJoinSpec("purchase_orders", "many_to_one", (("purchase_id", "id"),), "Parent purchase order"),
            RelJoinSpec("parts", "many_to_one", (("part_code", "code"),), "PO line part"),
            RelJoinSpec("suppliers", "many_to_one", (("supplier_code", "code"),), "PO line supplier"),
        ),
        email_access="none",
    ),
    "shipments": RelEntitySpec(
        name="shipments",
        model=m.Shipment,
        aliases=("shipment", "delivery"),
        primary_key=("id",),
        columns={
            "id": "str",
            "order_id": "str",
            "tracking_code": "str",
            "status": "str",
            "expected_date": "date",
            "delivered_date": "date",
            "created_at": "datetime",
        },
        derived_metrics={},
        relationships=(
            RelJoinSpec("sales_orders", "many_to_one", (("order_id", "id"),), "Shipped sales order"),
        ),
        email_access="customer_bound",
        order_fk="order_id",
    ),
    "production_orders": RelEntitySpec(
        name="production_orders",
        model=m.ProductionOrder,
        aliases=("production order", "work order", "manufacturing order"),
        primary_key=("id",),
        columns={
            "id": "str",
            "sales_order_id": "str",
            "part_code": "str",
            "product": "str",
            "planned_quantity": "decimal",
            "completed_quantity": "decimal",
            "start_date": "date",
            "expected_completion_date": "date",
            "status": "str",
            "created_at": "datetime",
        },
        derived_metrics={"remaining_quantity": "planned_quantity - completed_quantity"},
        relationships=(
            RelJoinSpec("sales_orders", "many_to_one", (("sales_order_id", "id"),), "Linked sales order"),
            RelJoinSpec("parts", "many_to_one", (("part_code", "code"),), "Produced part"),
        ),
        email_access="none",
    ),
    "inventory_reservations": RelEntitySpec(
        name="inventory_reservations",
        model=m.Reservation,
        aliases=("reservation", "stock hold"),
        primary_key=("order_id", "part_code"),
        columns={
            "order_id": "str",
            "part_code": "str",
            "warehouse_code": "str",
            "quantity": "decimal",
            "status": "str",
            "updated_at": "datetime",
        },
        derived_metrics={},
        relationships=(
            RelJoinSpec("sales_orders", "many_to_one", (("order_id", "id"),), "Reserved order"),
            RelJoinSpec("warehouses", "many_to_one", (("warehouse_code", "code"),), "Reservation warehouse"),
            RelJoinSpec(
                "inventory",
                "many_to_one",
                (("warehouse_code", "warehouse_code"), ("part_code", "part_code")),
                "Reserved inventory balance",
            ),
            RelJoinSpec(
                "sales_order_lines",
                "many_to_one",
                (("order_id", "order_id"), ("part_code", "part_code")),
                "Reserved order line",
            ),
        ),
        email_access="none",
        order_fk="order_id",
    ),
}

NUMERIC_TYPES = frozenset({"int", "decimal"})
DERIVED_TYPE: dict[tuple[str, str], str] = {
    ("inventory", "available"): "decimal",
    ("sales_order_lines", "outstanding"): "decimal",
    ("sales_order_lines", "line_value"): "decimal",
    ("sales_order_lines", "outstanding_value"): "decimal",
    ("production_orders", "remaining_quantity"): "decimal",
}


def field_type(entity: str, field: str) -> str | None:
    spec = RELATIONAL_CATALOG.get(entity)
    if spec is None:
        return None
    return spec.columns.get(field) or DERIVED_TYPE.get((entity, field))


def is_authorized_field(entity: str, field: str) -> bool:
    return field_type(entity, field) is not None


def find_join_spec(source: str, target: str) -> RelJoinSpec | None:
    spec = RELATIONAL_CATALOG.get(source)
    if spec is None:
        return None
    for rel in spec.relationships:
        if rel.target == target:
            return rel
    return None


def catalog_summary() -> dict:
    """Compact schema description for documentation and constrained planning."""
    return {
        "business_entities": {
            name: {
                "primary_key": list(spec.primary_key),
                "columns": dict(spec.columns),
                "derived_metrics": dict(spec.derived_metrics),
                "relationships": [
                    {"target": r.target, "cardinality": r.cardinality, "keys": list(r.join_pairs)}
                    for r in spec.relationships
                ],
                "email_access": spec.email_access,
            }
            for name, spec in RELATIONAL_CATALOG.items()
        },
        "blocked_internal_tables": sorted(INTERNAL_TABLES),
        "warehouse_semantics": dict(WAREHOUSE_NOTES),
    }


# ---------------------------------------------------------------------------
# Typed RelationalQuery IR (serializable, strict, fail-closed)
# ---------------------------------------------------------------------------

def _coerce_value(v: object) -> object:
    if isinstance(v, float):
        raise ValueError("Use integer or decimal string instead of float")  # noqa: TRY004 - Pydantic validation
    return v


RelScalar = Annotated[
    str | int | Decimal | bool | date | None,
    BeforeValidator(_coerce_value),
]
RelValue = RelScalar | tuple[str | int | Decimal, ...]

RelOperator = Literal[
    "eq", "ne", "lt", "lte", "gt", "gte", "in", "not_in", "contains", "is_null", "is_not_null"
]
RelAggFunc = Literal["count", "count_distinct", "sum", "avg", "min", "max"]


class RelPredicate(Contract):
    entity: str
    field: str
    operator: RelOperator
    value: RelValue = None
    negated: bool = False

    @model_validator(mode="after")
    def validate_field_and_value(self):
        if self.entity in INTERNAL_TABLES or self.entity not in RELATIONAL_CATALOG:
            raise ValueError(f"unauthorized or unknown entity: {self.entity}")
        ftype = field_type(self.entity, self.field)
        if ftype is None:
            raise ValueError(f"unauthorized or unknown field: {self.entity}.{self.field}")
        if self.operator in {"is_null", "is_not_null"}:
            if self.value is not None:
                raise ValueError(f"{self.operator} requires value=None")
            return self
        if self.operator in {"in", "not_in"}:
            if not isinstance(self.value, (tuple, list)) or not self.value:
                raise ValueError(f"{self.operator} requires a non-empty list/tuple")
            if len(self.value) > 100:
                raise ValueError(f"{self.operator} supports at most 100 values")
            return self
        if self.value is None:
            raise ValueError(f"{self.operator} requires a non-null value")
        if self.operator == "contains" and not isinstance(self.value, str):
            raise ValueError("contains requires a string value")
        if self.operator in {"lt", "lte", "gt", "gte"} and ftype not in {"int", "decimal", "date", "datetime"}:
            raise ValueError(f"range operator {self.operator} is invalid for type {ftype}")
        return self


class RelPredicateGroup(Contract):
    logic: Literal["and", "or"]
    items: tuple[RelPredicate | RelPredicateGroup, ...] = Field(min_length=1, max_length=MAX_PREDICATE_BRANCH)
    negated: bool = False

    @model_validator(mode="after")
    def check_depth(self):
        def depth(node: RelPredicate | RelPredicateGroup) -> int:
            if isinstance(node, RelPredicate):
                return 0
            return 1 + max((depth(child) for child in node.items), default=0)

        if depth(self) > MAX_PREDICATE_DEPTH:
            raise ValueError(f"predicate group exceeds max depth {MAX_PREDICATE_DEPTH}")
        return self


RelPredicateGroup.model_rebuild()


class RelJoin(Contract):
    source_entity: str
    target_entity: str
    join_type: Literal["inner", "left"] = "inner"

    @model_validator(mode="after")
    def validate_relationship(self):
        for name in (self.source_entity, self.target_entity):
            if name in INTERNAL_TABLES or name not in RELATIONAL_CATALOG:
                raise ValueError(f"unauthorized or unknown entity: {name}")
        if find_join_spec(self.source_entity, self.target_entity) is None:
            raise ValueError(f"no authorized relationship from {self.source_entity} to {self.target_entity}")
        return self


class RelFieldRef(Contract):
    entity: str
    field: str
    alias: str | None = None

    @model_validator(mode="after")
    def validate_ref(self):
        if self.entity in INTERNAL_TABLES or self.entity not in RELATIONAL_CATALOG:
            raise ValueError(f"unauthorized or unknown entity: {self.entity}")
        if not is_authorized_field(self.entity, self.field):
            raise ValueError(f"unauthorized or unknown field: {self.entity}.{self.field}")
        if self.alias is not None and not IDENTIFIER_RE.fullmatch(self.alias):
            raise ValueError(f"invalid alias: {self.alias}")
        return self


class RelMetric(Contract):
    function: RelAggFunc
    entity: str
    field: str | None = None
    alias: str

    @model_validator(mode="after")
    def validate_metric(self):
        if not IDENTIFIER_RE.fullmatch(self.alias):
            raise ValueError(f"invalid metric alias: {self.alias}")
        if self.entity in INTERNAL_TABLES or self.entity not in RELATIONAL_CATALOG:
            raise ValueError(f"unauthorized or unknown entity: {self.entity}")
        if self.function == "count":
            if self.field is not None and not is_authorized_field(self.entity, self.field):
                raise ValueError(f"unauthorized or unknown field: {self.entity}.{self.field}")
            return self
        if self.field is None:
            raise ValueError(f"{self.function} requires an explicit field")
        ftype = field_type(self.entity, self.field)
        if ftype is None:
            raise ValueError(f"unauthorized or unknown field: {self.entity}.{self.field}")
        if self.function in {"sum", "avg"} and ftype not in NUMERIC_TYPES:
            raise ValueError(f"{self.function} requires a numeric field, got {ftype}")
        return self


class RelHaving(Contract):
    metric_alias: str
    operator: Literal["eq", "ne", "lt", "lte", "gt", "gte"]
    value: int | Decimal

    @model_validator(mode="after")
    def validate_having(self):
        if not IDENTIFIER_RE.fullmatch(self.metric_alias):
            raise ValueError(f"invalid metric alias: {self.metric_alias}")
        return self


class RelOrderBy(Contract):
    target: str  # 'entity.field' or projection/metric alias
    descending: bool = False

    @model_validator(mode="after")
    def validate_target(self):
        if "." in self.target:
            parts = self.target.split(".")
            if len(parts) != 2 or not is_authorized_field(parts[0], parts[1]):
                raise ValueError(f"unauthorized order_by target: {self.target}")
        elif not IDENTIFIER_RE.fullmatch(self.target):
            raise ValueError(f"invalid order_by target: {self.target}")
        return self


def _iter_rel_predicates(node: RelPredicate | RelPredicateGroup | None):
    if node is None:
        return
    if isinstance(node, RelPredicate):
        yield node
    else:
        for child in node.items:
            yield from _iter_rel_predicates(child)


class RelationalQuery(Contract):
    """Strict, allowlisted, read-only relational query specification."""

    source_entity: str
    joins: tuple[RelJoin, ...] = Field(default=(), max_length=MAX_JOINS)
    select: tuple[RelFieldRef, ...] = Field(default=(), max_length=MAX_SELECT)
    metrics: tuple[RelMetric, ...] = Field(default=(), max_length=MAX_METRICS)
    where: RelPredicate | RelPredicateGroup | None = None
    group_by: tuple[RelFieldRef, ...] = Field(default=(), max_length=MAX_GROUP_BY)
    having: tuple[RelHaving, ...] = Field(default=(), max_length=MAX_HAVING)
    order_by: tuple[RelOrderBy, ...] = Field(default=(), max_length=MAX_ORDER_BY)
    distinct: bool = False
    limit: int = Field(default=50, ge=1, le=MAX_LIMIT, strict=True)
    offset: int = Field(default=0, ge=0, le=MAX_OFFSET, strict=True)
    authorization_scope: Literal["internal", "customer_bound"] = "internal"
    authorized_customer: str | None = None

    @model_validator(mode="after")
    def validate_query(self):
        if self.source_entity in INTERNAL_TABLES or self.source_entity not in RELATIONAL_CATALOG:
            raise ValueError(f"unauthorized or unknown source_entity: {self.source_entity}")

        # Build connected entity graph and track one-to-many expansion depth
        entities_in_scope: set[str] = {self.source_entity}
        expanded_parents: set[str] = set()
        one_to_many_seen = False
        for join in self.joins:
            if join.source_entity not in entities_in_scope:
                raise ValueError(f"join source {join.source_entity} is not connected to query")
            if join.target_entity in entities_in_scope:
                raise ValueError(f"duplicate join target {join.target_entity} is not allowed")
            spec = find_join_spec(join.source_entity, join.target_entity)
            assert spec is not None
            if spec.cardinality == "one_to_many":
                expanded_parents.update(entities_in_scope)
                one_to_many_seen = True
            entities_in_scope.add(join.target_entity)

        def require_in_scope(entity: str, context: str):
            if entity not in entities_in_scope:
                raise ValueError(f"{context} references entity '{entity}' not in FROM/JOIN scope")

        for ref in (*self.select, *self.group_by):
            require_in_scope(ref.entity, "projection/group_by")
        for pred in _iter_rel_predicates(self.where):
            require_in_scope(pred.entity, "where")
        metric_aliases: set[str] = set()
        for metric in self.metrics:
            require_in_scope(metric.entity, "metric")
            if metric.alias in metric_aliases:
                raise ValueError(f"duplicate metric alias: {metric.alias}")
            metric_aliases.add(metric.alias)
            # Duplicate-safe fanout check: never SUM/AVG a parent column after 1:N join
            if (
                one_to_many_seen
                and metric.function in {"sum", "avg"}
                and metric.entity in expanded_parents
            ):
                raise ValueError(
                    f"fanout_aggregation_error: cannot {metric.function} parent column "
                    f"{metric.entity}.{metric.field} across a one-to-many join"
                )
        for h in self.having:
            if h.metric_alias not in metric_aliases:
                raise ValueError(f"having references unknown metric alias: {h.metric_alias}")
        if self.having and not self.metrics:
            raise ValueError("having requires at least one metric")

        select_aliases = {ref.alias or f"{ref.entity}_{ref.field}" for ref in (*self.select, *self.group_by)}
        group_keys = {(ref.entity, ref.field) for ref in self.group_by}
        if self.metrics and self.select:
            for ref in self.select:
                if (ref.entity, ref.field) not in group_keys:
                    raise ValueError(
                        f"non-aggregated field {ref.entity}.{ref.field} must appear in group_by"
                    )
        allowed_order_targets = (
            select_aliases
            | metric_aliases
            | {f"{e}.{col}" for e in entities_in_scope for col in RELATIONAL_CATALOG[e].columns}
            | {f"{e}.{col}" for (e, col) in DERIVED_TYPE if e in entities_in_scope}
        )
        for ord_item in self.order_by:
            if ord_item.target not in allowed_order_targets:
                raise ValueError(f"order_by target '{ord_item.target}' is not in query scope")

        # Strict customer_bound authorization validation (independent of user OR/NOT)
        if self.authorization_scope == "customer_bound":
            if not self.authorized_customer:
                raise ValueError("customer_bound scope requires authorized_customer")
            for ent in entities_in_scope:
                if RELATIONAL_CATALOG[ent].email_access == "none":
                    raise ValueError(f"entity '{ent}' is forbidden in customer_bound scope")
            # Reject any top-level/nested predicate targeting a different customer_code
            for pred in _iter_rel_predicates(self.where):
                if (pred.entity == "customers" and pred.field == "code") or (
                    pred.entity == "sales_orders" and pred.field == "customer_code"
                ):
                    if pred.operator == "eq" and pred.value != self.authorized_customer:
                        raise ValueError("customer_authorization_conflict")
                    if pred.negated or pred.operator in {"ne", "not_in"}:
                        raise ValueError("customer_authorization_conflict")
        return self


class RelationalResult(Contract):
    source_entity: str
    columns: tuple[str, ...]
    rows: tuple[dict, ...]
    total: int
    limit: int
    offset: int
    distinct: bool
    notes: tuple[str, ...] = ()


# ---------------------------------------------------------------------------
# Parameterized SQLAlchemy compiler (zero raw SQL)
# ---------------------------------------------------------------------------

def _column_expr(entity: str, field: str, models_by_entity: dict[str, type]):
    tbl = models_by_entity[entity]
    derived = _derived_expr(entity, field, tbl)
    if derived is not None:
        return derived
    if not hasattr(tbl, field):
        raise Rejected("invalid_field", f"Column {entity}.{field} is unavailable")
    return getattr(tbl, field)


def _cast_value(ftype: str, value):
    if value is None:
        return None
    if isinstance(value, (tuple, list)):
        return [_cast_value(ftype, item) for item in value]
    if ftype == "decimal":
        return Decimal(str(value))
    if ftype == "date" and isinstance(value, str):
        return date.fromisoformat(value)
    if ftype == "datetime" and isinstance(value, str):
        return datetime.fromisoformat(value)
    return value


def _compile_predicate_node(node: RelPredicate | RelPredicateGroup, models_by_entity: dict[str, type]):
    if isinstance(node, RelPredicateGroup):
        children = [_compile_predicate_node(child, models_by_entity) for child in node.items]
        expr = and_(*children) if node.logic == "and" else or_(*children)
        return not_(expr) if node.negated else expr

    expr = _column_expr(node.entity, node.field, models_by_entity)
    ftype = field_type(node.entity, node.field) or "str"
    val = _cast_value(ftype, node.value)
    op = node.operator
    if op == "eq":
        cond = expr == val
    elif op == "ne":
        cond = expr != val
    elif op == "lt":
        cond = expr < val
    elif op == "lte":
        cond = expr <= val
    elif op == "gt":
        cond = expr > val
    elif op == "gte":
        cond = expr >= val
    elif op == "in":
        cond = expr.in_(val)
    elif op == "not_in":
        cond = expr.notin_(val)
    elif op == "contains":
        cond = expr.icontains(str(val), autoescape=True)
    elif op == "is_null":
        cond = expr.is_(None)
    elif op == "is_not_null":
        cond = expr.is_not(None)
    else:
        raise Rejected("invalid_operator", f"Unsupported operator {op}")
    return not_(cond) if node.negated else cond


def compile_relational_query(q: RelationalQuery):
    """Compile a validated RelationalQuery into parameterized SQLAlchemy SELECTs.

    Returns (data_stmt, count_stmt, column_names, notes).
    """
    src_spec = RELATIONAL_CATALOG[q.source_entity]
    models_by_entity: dict[str, type] = {q.source_entity: src_spec.model}
    for j in q.joins:
        models_by_entity[j.target_entity] = aliased(RELATIONAL_CATALOG[j.target_entity].model)

    # Check if any 1:N join exists (used for duplicate-safe auto-note on count)
    one_to_many = any(
        find_join_spec(j.source_entity, j.target_entity).cardinality == "one_to_many"  # type: ignore[union-attr]
        for j in q.joins
    )

    notes: list[str] = []
    for ent in models_by_entity:
        if ent in WAREHOUSE_NOTES and (
            ent == "warehouses"
            or any(r.field == "warehouse_code" for r in (*q.select, *q.group_by))
            or any(p.field == "warehouse_code" for p in _iter_rel_predicates(q.where))
        ):
            notes.append(WAREHOUSE_NOTES[ent])
    if one_to_many and any(m_item.function == "count" and m_item.field is None for m_item in q.metrics):
        notes.append(
            "One-to-many join active: COUNT(*) counts joined rows; use count_distinct for distinct parent records."
        )

    # Build SELECT projection expressions
    projections = []
    col_names: list[str] = []
    metric_exprs: dict[str, object] = {}
    alias_exprs: dict[str, object] = {}

    if q.metrics:
        for ref in q.group_by:
            label = ref.alias or f"{ref.entity}_{ref.field}"
            col_expr = _column_expr(ref.entity, ref.field, models_by_entity)
            projections.append(col_expr.label(label))
            col_names.append(label)
            alias_exprs[label] = col_expr
            alias_exprs[f"{ref.entity}.{ref.field}"] = col_expr
        for metric in q.metrics:
            if metric.function == "count":
                agg_expr = (
                    func.count()
                    if metric.field is None
                    else func.count(_column_expr(metric.entity, metric.field, models_by_entity))
                )
            elif metric.function == "count_distinct":
                agg_expr = func.count(
                    func.distinct(_column_expr(metric.entity, metric.field, models_by_entity))
                )
            elif metric.function == "sum":
                agg_expr = func.sum(_column_expr(metric.entity, metric.field, models_by_entity))
            elif metric.function == "avg":
                agg_expr = func.avg(_column_expr(metric.entity, metric.field, models_by_entity))
            elif metric.function == "min":
                agg_expr = func.min(_column_expr(metric.entity, metric.field, models_by_entity))
            elif metric.function == "max":
                agg_expr = func.max(_column_expr(metric.entity, metric.field, models_by_entity))
            else:
                raise Rejected("invalid_metric", f"Unsupported metric {metric.function}")
            projections.append(agg_expr.label(metric.alias))
            col_names.append(metric.alias)
            metric_exprs[metric.alias] = agg_expr
            alias_exprs[metric.alias] = agg_expr
    elif q.select:
        for ref in q.select:
            label = ref.alias or f"{ref.entity}_{ref.field}"
            col_expr = _column_expr(ref.entity, ref.field, models_by_entity)
            projections.append(col_expr.label(label))
            col_names.append(label)
            alias_exprs[label] = col_expr
            alias_exprs[f"{ref.entity}.{ref.field}"] = col_expr
    else:
        for col in src_spec.columns:
            label = col if not q.joins else f"{q.source_entity}_{col}"
            col_expr = _column_expr(q.source_entity, col, models_by_entity)
            projections.append(col_expr.label(label))
            col_names.append(label)
            alias_exprs[label] = col_expr
            alias_exprs[f"{q.source_entity}.{col}"] = col_expr

    stmt = select(*projections).select_from(models_by_entity[q.source_entity])
    auth_conditions = []
    so_alias_needed = False
    for j in q.joins:
        jspec = find_join_spec(j.source_entity, j.target_entity)
        assert jspec is not None
        src_tbl = models_by_entity[j.source_entity]
        tgt_tbl = models_by_entity[j.target_entity]
        on_clause = and_(*(getattr(src_tbl, s_col) == getattr(tgt_tbl, t_col) for s_col, t_col in jspec.join_pairs))
        stmt = stmt.outerjoin(tgt_tbl, on_clause) if j.join_type == "left" else stmt.join(tgt_tbl, on_clause)

    # Mandatory customer authorization bound OUTSIDE any user OR/NOT tree
    if q.authorization_scope == "customer_bound":
        customer_code = q.authorized_customer
        assert customer_code is not None
        if "sales_orders" in models_by_entity:
            auth_conditions.append(models_by_entity["sales_orders"].customer_code == customer_code)
        elif "customers" in models_by_entity:
            auth_conditions.append(models_by_entity["customers"].code == customer_code)
        elif src_spec.order_fk is not None:
            so_auth = aliased(m.SalesOrder)
            stmt = stmt.join(
                so_auth, getattr(models_by_entity[q.source_entity], src_spec.order_fk) == so_auth.id
            )
            auth_conditions.append(so_auth.customer_code == customer_code)
            so_alias_needed = True
        elif q.source_entity == "parts" and not q.joins:
            pass  # catalog_only parts allowed
        else:
            raise Rejected("authorization_violation", "Cannot enforce customer boundary")
        _ = so_alias_needed

    where_clauses = []
    if q.where is not None:
        where_clauses.append(_compile_predicate_node(q.where, models_by_entity))
    where_clauses.extend(auth_conditions)
    if where_clauses:
        stmt = stmt.where(and_(*where_clauses))

    if q.distinct and not q.metrics:
        stmt = stmt.distinct()

    if q.group_by:
        stmt = stmt.group_by(
            *[_column_expr(ref.entity, ref.field, models_by_entity) for ref in q.group_by]
        )

    if q.having:
        having_clauses = []
        for h in q.having:
            m_expr = metric_exprs[h.metric_alias]
            val = Decimal(str(h.value)) if isinstance(h.value, Decimal) else h.value
            cond = {
                "eq": m_expr == val,
                "ne": m_expr != val,
                "lt": m_expr < val,
                "lte": m_expr <= val,
                "gt": m_expr > val,
                "gte": m_expr >= val,
            }[h.operator]
            having_clauses.append(cond)
        stmt = stmt.having(and_(*having_clauses))

    count_stmt = select(func.count()).select_from(stmt.order_by(None).subquery())

    order_clauses = []
    for ord_item in q.order_by:
        expr = alias_exprs.get(ord_item.target)
        if expr is None and "." in ord_item.target:
            ent, col = ord_item.target.split(".", 1)
            expr = _column_expr(ent, col, models_by_entity)
        if expr is None:
            raise Rejected("invalid_order_by", f"Unknown sort target {ord_item.target}")
        order_clauses.append(desc(expr) if ord_item.descending else asc(expr))

    if not order_clauses and not q.metrics:
        pk_cols = [getattr(models_by_entity[q.source_entity], pk) for pk in src_spec.primary_key]
        # Only append PK tie-breaker when safe with DISTINCT
        if not q.distinct:
            order_clauses.extend(asc(c) for c in pk_cols)
        elif col_names:
            order_clauses.append(asc(projections[0]))
    elif not order_clauses and q.group_by:
        order_clauses.extend(
            asc(_column_expr(ref.entity, ref.field, models_by_entity)) for ref in q.group_by
        )

    if order_clauses:
        stmt = stmt.order_by(*order_clauses)

    data_stmt = stmt.offset(q.offset).limit(q.limit)
    return data_stmt, count_stmt, col_names, tuple(dict.fromkeys(notes))


def _serialize_cell(value):
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    if isinstance(value, Decimal):
        return format(value.normalize(), "f") if value != 0 else "0"
    return value


def execute_relational_query(db: Session, q: RelationalQuery) -> RelationalResult:
    """Validate, compile, and execute one bounded read-only RelationalQuery."""
    data_stmt, count_stmt, col_names, notes = compile_relational_query(q)
    total = int(db.scalar(count_stmt) or 0)
    rows = tuple(
        {col: _serialize_cell(val) for col, val in zip(col_names, row, strict=True)}
        for row in db.execute(data_stmt)
    )
    return RelationalResult(
        source_entity=q.source_entity,
        columns=tuple(col_names),
        rows=rows,
        total=total,
        limit=q.limit,
        offset=q.offset,
        distinct=q.distinct,
        notes=notes,
    )


# ---------------------------------------------------------------------------
# Catalog-driven semantic-to-relational compiler (M4.2)
# ---------------------------------------------------------------------------

_WORD_NUMBERS: dict[str, int] = {
    "zero": 0, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5,
    "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10,
    "eleven": 11, "twelve": 12, "thirteen": 13, "fourteen": 14, "fifteen": 15,
    "sixteen": 16, "seventeen": 17, "eighteen": 18, "nineteen": 19,
    "twenty": 20, "thirty": 30, "forty": 40, "fifty": 50, "hundred": 100,
}

_NUMBER_TOKEN = r"(?:\d{1,5}|" + "|".join(_WORD_NUMBERS) + r")"

_COMP_MAP: tuple[tuple[str, str], ...] = (
    (r"(?:greater\s+than\s+or\s+equal\s+to|no\s+less\s+than|at\s+least|at\s+or\s+above|>=)", "gte"),
    (r"(?:less\s+than\s+or\s+equal\s+to|no\s+more\s+than|at\s+most|at\s+or\s+below|<=)", "lte"),
    (r"(?:more\s+than|greater\s+than|above|over|exceeds?|>)", "gt"),
    (r"(?:fewer\s+than|less\s+than|below|under|<)", "lt"),
    (r"(?:exactly|equals?|=)", "eq"),
)

_ENTITY_PATTERNS: tuple[tuple[str, str], ...] = (
    ("production_orders", r"\b(?:production(?:\s+orders?)?|manufacturing(?:\s+orders?)?|work\s+orders?)\b"),
    ("purchase_orders", r"\b(?:purchase\s+orders?|procurement\s+pos?|pos?)\b"),
    ("sales_order_lines", r"\b(?:order\s+lines?|line\s+items?)\b"),
    ("inventory_reservations", r"\b(?:reservations?|stock\s+holds?)\b"),
    ("shipments", r"\b(?:shipments?|deliveries)\b"),
    ("sales_orders", r"\b(?:sales\s+orders?|(?<!purchase\s)(?<!production\s)(?<!work\s)(?<!manufacturing\s)orders?)\b"),
    ("customers", r"\b(?:customers?|clients?|buyers?)\b"),
    ("suppliers", r"\b(?:suppliers?|vendors?)\b"),
    ("parts", r"\b(?:parts?|skus?|items?)\b"),
    ("inventory", r"\b(?:inventory|stock)\b"),
    ("warehouses", r"\bwarehouses?\b"),
)

_FIELD_PHRASES: tuple[tuple[str, str], ...] = (
    ("outstanding value", "outstanding_value"),
    ("unfulfilled value", "outstanding_value"),
    ("line value", "line_value"),
    ("remaining quantity", "remaining_quantity"),
    ("planned quantity", "planned_quantity"),
    ("completed quantity", "completed_quantity"),
    ("unit price", "unit_price"),
    ("lead days", "lead_days"),
    ("lead time", "lead_days"),
    ("warehouse code", "warehouse_code"),
    ("on hand", "on_hand"),
    ("on-hand", "on_hand"),
    ("available stock", "available"),
    ("available quantity", "available"),
    ("available", "available"),
    ("reserved stock", "reserved"),
    ("reserved quantity", "reserved"),
    ("reserved", "reserved"),
    ("outstanding", "outstanding"),
    ("warehouse", "warehouse_code"),
    ("category", "category"),
    ("supplier", "supplier_code"),
    ("customer", "customer_code"),
    ("product", "product"),
    ("status", "status"),
    ("active", "active"),
    ("price", "unit_price"),
    ("quantity", "quantity"),
    ("part", "part_code"),
)

_AGG_FUNCS: tuple[tuple[str, str], ...] = (
    (r"\b(?:avg|average|mean)\b", "avg"),
    (r"\b(?:min|minimum|lowest)\b", "min"),
    (r"\b(?:max|maximum|highest)\b", "max"),
    (r"\b(?:sum|total)\b", "sum"),
    (r"\b(?:count|how\s+many|number\s+of)\b", "count"),
)

_GROUP_COL_MAP: dict[str, str] = {
    "status": "status",
    "warehouse": "warehouse_code",
    "warehouse code": "warehouse_code",
    "category": "category",
    "categories": "category",
    "supplier": "supplier_code",
    "supplier code": "supplier_code",
    "customer": "customer_code",
    "customer code": "customer_code",
    "active": "active",
    "active status": "active",
    "part": "part_code",
    "part code": "part_code",
    "product": "product",
}

_STATUS_EXPANSION: dict[str, dict[str, tuple[str, ...]]] = {
    "sales_orders": {"pending": ("open", "reserved")},
    "production_orders": {"pending": ("planned", "in_progress", "on_hold")},
}


def shortest_join_path(source: str, target: str, *, max_hops: int = 4) -> tuple[RelJoin, ...] | None:
    """Return the shortest authorized FK join chain via shared ``engine_core`` BFS."""
    if source not in RELATIONAL_CATALOG or target not in RELATIONAL_CATALOG:
        return None
    if source == target:
        return ()
    from engine_core.relational import shortest_join_path as core_shortest_join_path

    from .core_adapter import build_industrial_adapter

    path = core_shortest_join_path(
        build_industrial_adapter(),
        source,
        target,
        max_hops=max_hops,
        join_type="inner",
        directed=True,
    )
    if not path:
        return None
    return tuple(
        RelJoin(source_entity=step.source_entity, target_entity=step.target_entity, join_type=step.join_type)
        for step in path
    )


def _parse_number(token: str) -> int | None:
    low = token.casefold()
    if low in _WORD_NUMBERS:
        return _WORD_NUMBERS[low]
    if low.isdigit():
        return int(low)
    return None


def _expand_statuses(entity: str, canonicals: list[str]) -> list[str]:
    table = _STATUS_EXPANSION.get(entity, {})
    expanded: list[str] = []
    for c in canonicals:
        for val in table.get(c, (c,)):
            if val not in expanded:
                expanded.append(val)
    return expanded


def _detect_entities(lower: str) -> list[tuple[int, str]]:
    """Return entity mentions sorted by first appearance in text."""
    hits: list[tuple[int, str]] = []
    seen: set[str] = set()
    for name, pattern in _ENTITY_PATTERNS:
        match = re.search(pattern, lower)
        if match and name not in seen:
            hits.append((match.start(), name))
            seen.add(name)
    hits.sort()
    return hits


def _default_select(entity: str) -> list[dict]:
    cols = RELATIONAL_CATALOG[entity].columns
    pk = RELATIONAL_CATALOG[entity].primary_key[0]
    refs = [{"entity": entity, "field": pk, "alias": f"{entity}_{pk}" if pk in {"id", "code"} else pk}]
    if "name" in cols:
        refs.append({"entity": entity, "field": "name", "alias": "name"})
    elif "status" in cols:
        refs.append({"entity": entity, "field": "status", "alias": "status"})
    return refs


def _build_child_condition(child: str, lower: str, routing_status_fn) -> tuple[dict | None, str]:
    """Extract canonical status or stockout condition on a joined child entity."""
    if child == "inventory" and re.search(r"\b(?:out\s+of\s+stock|stockout|zero\s+stock)\b", lower):
        return (
            {
                "logic": "and",
                "items": [
                    {"entity": "inventory", "field": "warehouse_code", "operator": "eq", "value": m.DEFAULT_WAREHOUSE_CODE},
                    {"entity": "inventory", "field": "available", "operator": "lte", "value": 0},
                ],
            },
            "out_of_stock",
        )
    status_domain = "orders" if child == "sales_orders" else child
    if status_domain in {"orders", "purchase_orders", "shipments", "production_orders"}:
        st = routing_status_fn(status_domain, lower)
        if st:
            expanded = _expand_statuses(child, [st])
            if len(expanded) == 1:
                return {"entity": child, "field": "status", "operator": "eq", "value": expanded[0]}, st
            return {"entity": child, "field": "status", "operator": "in", "value": expanded}, st
    if child == "inventory_reservations":
        for res_status in ("active", "released", "consumed"):
            if re.search(rf"\b{res_status}\b", lower):
                return {"entity": "inventory_reservations", "field": "status", "operator": "eq", "value": res_status}, res_status
    if child in {"customers", "suppliers", "parts"}:
        if re.search(r"\binactive\b", lower):
            return {"entity": child, "field": "active", "operator": "eq", "value": False}, "inactive"
        if re.search(r"\bactive\b", lower):
            return {"entity": child, "field": "active", "operator": "eq", "value": True}, "active"
    return None, ""


def compile_semantic_relational(question: str) -> tuple[RelationalQuery, str] | None:
    """Translate compositional business requests into validated RelationalQuery IR.

    Covers four generalized catalog-driven capability classes without hardcoded
    sentences:
      A. Parent-entity grouping with HAVING count thresholds over a joined child
      B. Grouped aggregations (COUNT/SUM/AVG/MIN/MAX) over authorized numeric fields
      C. Alternative (OR/IN) status filtering on any status-bearing entity
      D. Multi-table relationship existence filtering (duplicate-safe DISTINCT)
    """
    from .business_terms import interpret
    from .routing import (
        _normalize_entity_typos,
        _status_filter,
        _status_spans,
        explicit_transaction_request,
        extract,
    )

    if explicit_transaction_request(question):
        return None
    entities = extract(question)
    if entities.invalid_dates:
        return None
    # Never alter requests carrying negation over collections ("excluding", "have no", etc.)
    # or multi-warehouse stock comparisons.
    normalized_text = _normalize_entity_typos(question.strip())
    interpreted_text, _ = interpret(normalized_text)
    lower = interpreted_text.casefold()
    if re.search(r"\b(?:warehouses?|locations?)\b", lower) and re.search(
        r"\b(?:compare|across|difference|between)\b", lower
    ):
        return None
    if re.search(
        r"\b(?:excluding|except|without|non-)\b|\b(?:have|has|had|do\s+not\s+have|don't\s+have)\s+no\b|\bno\s+(?:pending|open|reserved|partial|fulfilled|cancelled|delayed|active)\b",
        lower,
    ):
        return None
    if re.search(r"\b(?:outstanding|unfulfilled)\s+(?:order\s+)?value\b", lower):
        return None

    counting = bool(re.search(r"\b(?:count|how\s+many|number\s+of|total\s+number)\b", lower))
    page_size_m = re.search(r"\b(?:top|first|limit(?:ed\s+to)?)\s+(\d{1,3})\b", lower)
    limit_val = max(1, min(200, int(page_size_m.group(1)))) if page_size_m else 50
    page_num_m = re.search(r"\bpage\s+(\d{1,5})\b", lower)
    offset_val = (int(page_num_m.group(1)) - 1) * limit_val if page_num_m and int(page_num_m.group(1)) > 0 else 0

    ent_hits = _detect_entities(lower)
    if not ent_hits:
        return None

    # ------------------------------------------------------------------
    # Form C: Alternative (OR / IN) status filters on a single entity
    # ------------------------------------------------------------------
    if (
        re.search(r"\bor\b", lower)
        and not any((entities.orders, entities.customers, entities.parts, entities.shipments, entities.suppliers, entities.po_refs))
        and not re.search(r"\b(?:stock|inventory|available|on[ -]hand)\b", lower)
    ):
        status_ents = [
            e for _, e in ent_hits
            if e in {"sales_orders", "purchase_orders", "shipments", "production_orders"}
        ]
        if len(status_ents) == 1:
            ent = status_ents[0]
            status_domain = "orders" if ent == "sales_orders" else ent
            matched = []
            for _, _, canonical, _ in _status_spans(lower, status_domain):
                if canonical not in matched:
                    matched.append(canonical)
            if len(matched) >= 2:
                expanded = _expand_statuses(ent, matched)
                where: dict = {"entity": ent, "field": "status", "operator": "in", "value": expanded}
                wh_m = re.search(r"\b(WH-\d+)\b", normalized_text, re.IGNORECASE)
                if wh_m and "warehouse_code" in RELATIONAL_CATALOG[ent].columns:
                    where = {
                        "logic": "and",
                        "items": [
                            where,
                            {"entity": ent, "field": "warehouse_code", "operator": "eq", "value": wh_m.group(1).upper()},
                        ],
                    }
                if counting:
                    payload = {
                        "source_entity": ent,
                        "metrics": [{"function": "count", "entity": ent, "alias": "count"}],
                        "where": where,
                    }
                else:
                    payload = {
                        "source_entity": ent,
                        "where": where,
                        "order_by": [{"target": f"{ent}.id", "descending": False}],
                        "limit": limit_val,
                        "offset": offset_val,
                    }
                return RelationalQuery.model_validate(payload), "relational_multi_status_filter"

    # ------------------------------------------------------------------
    # Form A: Parent-entity grouping with HAVING count threshold over child
    # ------------------------------------------------------------------
    if (
        len(ent_hits) >= 2
        and not re.search(r"\b(?:and\s+out\s+of\s+stock|out\s+of\s+stock\s+inventory)\b", lower)
    ):
        comp_pattern = "|".join(f"(?P<op{i}>{pat})" for i, (pat, _) in enumerate(_COMP_MAP))
        having_re = re.compile(
            rf"\b(?:with|having|that\s+have|who\s+have|which\s+have|whose|holding|have|has)\s+"
            rf"(?:at\s+least\s+|more\s+than\s+|greater\s+than\s+|over\s+|above\s+|fewer\s+than\s+|less\s+than\s+|below\s+|under\s+|at\s+most\s+|exactly\s+|>=\s*|<=\s*|>\s*|<\s*|=\s*)?"
            rf"(?P<num>{_NUMBER_TOKEN})\b",
            re.IGNORECASE,
        )
        # Match comparison phrase explicitly right before the number token
        explicit_comp_re = re.compile(
            rf"({comp_pattern})\s*(?P<num>{_NUMBER_TOKEN})\b",
            re.IGNORECASE,
        )
        hm = explicit_comp_re.search(lower)
        if hm and having_re.search(lower):
            threshold = _parse_number(hm.group("num"))
            op = next(
                (code for i, (_, code) in enumerate(_COMP_MAP) if hm.group(f"op{i}") is not None),
                None,
            )
            parent = ent_hits[0][1]
            # Pick the nearest connected child entity mentioned after the threshold
            child = next(
                (e for pos, e in ent_hits[1:] if pos >= hm.start() and shortest_join_path(parent, e)),
                None,
            ) or next((e for _, e in ent_hits[1:] if shortest_join_path(parent, e)), None)
            if (
                threshold is not None
                and op is not None
                and child is not None
                # Never confuse numeric stock quantity filter ("available stock below 20") with HAVING count
                and not re.search(
                    r"\b(?:available|on[ -]hand|reserved|unit\s+price|lead\s+days?|price)\b",
                    lower[max(0, hm.start() - 25):hm.start()],
                )
            ):
                joins = shortest_join_path(parent, child)
                if joins:
                    child_pk = RELATIONAL_CATALOG[child].primary_key[0]
                    where_dict, _ = _build_child_condition(child, lower, _status_filter)
                    if (
                        where_dict is None
                        and child != "inventory"
                        and re.search(r"\b(?:out\s+of\s+stock|stockout|zero\s+stock)\b", lower)
                    ):
                        inv_joins = shortest_join_path(child, "inventory", max_hops=2)
                        inv_where, _ = _build_child_condition("inventory", lower, _status_filter)
                        if inv_joins and inv_where is not None:
                            joins = joins + inv_joins
                            where_dict = inv_where
                    group_refs = _default_select(parent)
                    # Only keep columns for parent
                    parent_alias = f"{parent}_count" if child == parent else f"{child}_count"
                    payload = {
                        "source_entity": parent,
                        "joins": [j.model_dump() for j in joins],
                        "select": group_refs,
                        "group_by": group_refs,
                        "metrics": [
                            {
                                "function": "count_distinct",
                                "entity": child,
                                "field": child_pk,
                                "alias": parent_alias,
                            }
                        ],
                        "having": [{"metric_alias": parent_alias, "operator": op, "value": threshold}],
                        "order_by": [
                            {"target": parent_alias, "descending": True},
                            {"target": group_refs[0]["alias"], "descending": False},
                        ],
                        "limit": limit_val,
                        "offset": offset_val,
                    }
                    if where_dict is not None:
                        payload["where"] = where_dict
                    return RelationalQuery.model_validate(payload), "relational_group_having"

    # ------------------------------------------------------------------
    # Form B: Grouped aggregation (supports MULTIPLE (agg, field) pairs!)
    # ------------------------------------------------------------------
    grp_re = re.compile(
        r"\b(?:of\s+each|for\s+each|for\s+every|per|grouped?\s+by|broken\s+down\s+by|breakdown\s+by|by)\s+"
        r"(?:(?P<ent>part|parts|sku|skus|order|orders|sales\s+order|sales\s+orders|purchase\s+order|purchase\s+orders|production\s+order|production\s+orders|shipment|shipments|supplier|suppliers|customer|customers|warehouse|warehouses|inventory)\s+)?"
        r"(?P<col>status|warehouse(?:\s+code)?|categor(?:y|ies)|supplier(?:\s+code)?|customer(?:\s+code)?|active(?:\s+status)?|part(?:\s+code)?|product)\b",
        re.IGNORECASE,
    )
    gm = grp_re.search(lower)
    if (
        gm
        and not any((entities.orders, entities.customers, entities.parts, entities.shipments, entities.suppliers, entities.po_refs))
    ):
        # Collect ALL non-overlapping aggregation operator occurrences in text order.
        raw_aggs: list[tuple[int, int, str]] = []
        for pat, fn in _AGG_FUNCS:
            for m_agg in re.finditer(pat, lower):
                raw_aggs.append((m_agg.start(), m_agg.end(), fn))
        raw_aggs.sort(key=lambda x: (x[0], -(x[1] - x[0])))
        agg_spans: list[tuple[int, int, str]] = []
        for s, e, fn in raw_aggs:
            if not any(not (e <= ps or s >= pe) for ps, pe, _ in agg_spans):
                agg_spans.append((s, e, fn))

        if agg_spans:
            grp_col = _GROUP_COL_MAP[gm.group("col").casefold()]
            ent_hint = (gm.group("ent") or "").casefold()
            hinted_entity = next(
                (e for e, pat in _ENTITY_PATTERNS if ent_hint and re.fullmatch(pat.replace(r"\b", ""), ent_hint)),
                None,
            )
            # Fail closed if an explicit entity qualifier does NOT own the requested group column
            # (e.g. "supplier category" — suppliers has no `category` column; never invent parts.category).
            if hinted_entity is not None and grp_col not in RELATIONAL_CATALOG[hinted_entity].columns:
                return None

            # Collect ALL non-overlapping field phrase occurrences in text order.
            raw_fields: list[tuple[int, int, str]] = []
            for phrase, field in _FIELD_PHRASES:
                for m_f in re.finditer(rf"\b{re.escape(phrase)}\b", lower):
                    raw_fields.append((m_f.start(), m_f.end(), field))
            raw_fields.sort(key=lambda x: (x[0], -(x[1] - x[0])))
            field_spans: list[tuple[int, int, str]] = []
            for s, e, field in raw_fields:
                if s >= gm.start() and e <= gm.end():
                    continue
                if field == grp_col and gm.start() <= s <= gm.end():
                    continue
                if not any(not (e <= ps or s >= pe) for ps, pe, _ in field_spans):
                    field_spans.append((s, e, field))

            # Pair each aggregation operator with its nearest following field (never first-match!).
            agg_pairs: list[tuple[str, str | None]] = []
            for idx, (a_start, a_end, fn) in enumerate(agg_spans):
                next_start = agg_spans[idx + 1][0] if idx + 1 < len(agg_spans) else gm.start()
                bound_field = next(
                    (field for fs, _fe, field in field_spans if a_end <= fs < max(next_start, gm.start())),
                    None,
                )
                if bound_field is None and fn in {"avg", "min", "max", "sum"}:
                    return None
                agg_pairs.append((fn, bound_field))

            if agg_pairs:
                # Choose one source entity owning ALL requested numeric metric fields.
                required_fields = [f for _, f in agg_pairs if f is not None]
                src_entity = None
                for _, ent_name in ent_hits:
                    if all(field_type(ent_name, rf) in NUMERIC_TYPES for rf in required_fields):
                        src_entity = ent_name
                        break
                if src_entity is None:
                    for ent_name in RELATIONAL_CATALOG:
                        if all(field_type(ent_name, rf) in NUMERIC_TYPES for rf in required_fields):
                            src_entity = ent_name
                            break
                if src_entity is None:
                    src_entity = hinted_entity or ent_hits[0][1]

                if src_entity in RELATIONAL_CATALOG and all(
                    fn not in {"avg", "min", "max"} or (rf is not None and field_type(src_entity, rf) in NUMERIC_TYPES)
                    for fn, rf in agg_pairs
                ):
                    if (
                        src_entity == "inventory"
                        and len(agg_pairs) == 1
                        and agg_pairs[0] == ("sum", "on_hand")
                        and grp_col == "category"
                        and re.search(r"\bsum\b", lower)
                        and re.search(r"\bby\s+category\b", lower)
                    ):
                        # Preserve legacy aggregate_business_records contract for
                        # "Sum inventory on hand by category".
                        return None
                    # Resolve group column (joining directly only if owned by a connected entity).
                    grp_entity = src_entity
                    joins: tuple[RelJoin, ...] = ()
                    if grp_col not in RELATIONAL_CATALOG[src_entity].columns:
                        candidates = [e for _, e in ent_hits if grp_col in RELATIONAL_CATALOG[e].columns]
                        if not candidates:
                            candidates = [e for e in RELATIONAL_CATALOG if grp_col in RELATIONAL_CATALOG[e].columns]
                        for cand in candidates:
                            path = shortest_join_path(src_entity, cand, max_hops=2)
                            if path:
                                grp_entity = cand
                                joins = path
                                break
                    if grp_col in RELATIONAL_CATALOG[grp_entity].columns:
                        metrics_list: list[dict] = []
                        seen_aliases: set[str] = set()
                        for fn, rf in agg_pairs:
                            if fn == "sum" and (rf is None or field_type(src_entity, rf) not in NUMERIC_TYPES):
                                return None
                            if fn == "count" and rf is None and grp_col == "warehouse_code":
                                alias = (
                                    "record_count"
                                    if src_entity == "inventory"
                                    else "order_count"
                                    if src_entity == "sales_orders"
                                    else "count"
                                )
                            else:
                                alias = f"{fn}_{rf}" if rf else fn
                            if alias in seen_aliases:
                                continue
                            seen_aliases.add(alias)
                            m_spec: dict = {"function": fn, "entity": src_entity, "alias": alias}
                            if rf:
                                m_spec["field"] = rf
                            metrics_list.append(m_spec)
                        # Parse optional HAVING threshold on grouped aggregation (e.g. "having more than 20").
                        having_list: list[dict] = []
                        comp_pattern = "|".join(f"(?P<op{i}>{pat})" for i, (pat, _) in enumerate(_COMP_MAP))
                        hm_b = re.search(
                            rf"\bhaving\s+({comp_pattern})\s*(?P<num>{_NUMBER_TOKEN})\b",
                            lower,
                            re.IGNORECASE,
                        )
                        if hm_b and metrics_list:
                            th = _parse_number(hm_b.group("num"))
                            op = next(
                                (code for i, (_, code) in enumerate(_COMP_MAP) if hm_b.group(f"op{i}") is not None),
                                None,
                            )
                            if th is not None and op is not None:
                                having_list.append(
                                    {"metric_alias": metrics_list[0]["alias"], "operator": op, "value": th}
                                )
                        # Preserve legacy aggregate_business_records contract for plain
                        # "Count orders by status" (no HAVING, single count).
                        if (
                            src_entity == "sales_orders"
                            and len(metrics_list) == 1
                            and metrics_list[0]["function"] == "count"
                            and grp_col == "status"
                            and not having_list
                        ):
                            return None
                        grp_ref = {"entity": grp_entity, "field": grp_col, "alias": grp_col}
                        payload = {
                            "source_entity": src_entity,
                            "joins": [j.model_dump() for j in joins],
                            "select": [grp_ref],
                            "group_by": [grp_ref],
                            "metrics": metrics_list,
                            "order_by": [{"target": grp_col, "descending": False}],
                            "limit": limit_val,
                            "offset": offset_val,
                        }
                        if having_list:
                            payload["having"] = having_list
                        if src_entity == "inventory" and grp_col != "warehouse_code":
                            payload["where"] = {
                                "entity": "inventory",
                                "field": "warehouse_code",
                                "operator": "eq",
                                "value": m.DEFAULT_WAREHOUSE_CODE,
                            }
                        return RelationalQuery.model_validate(payload), "relational_grouped_aggregate"

    # ------------------------------------------------------------------
    # Form D: Multi-table relationship existence filtering (DISTINCT parent)
    # ------------------------------------------------------------------
    if (
        len(ent_hits) >= 2
        and re.search(r"\b(?:whose|with|that\s+have|who\s+have|which\s+have|supplying|having|have|has)\b", lower)
        and not re.search(r"\band\s+(?:out\s+of\s+stock|pending)\b", lower)
        and not any((entities.orders, entities.customers, entities.parts, entities.shipments, entities.suppliers, entities.po_refs))
    ):
        target = ent_hits[0][1]
        # Prefer inventory if stockout/available cues appear
        cond_entity = None
        if re.search(r"\b(?:out\s+of\s+stock|stockout|zero\s+stock)\b", lower):
            cond_entity = "inventory"
        else:
            cond_entity = next(
                (e for _, e in ent_hits[1:] if _build_child_condition(e, lower, _status_filter)[0] is not None),
                None,
            )
        if cond_entity and cond_entity != target:
            joins = shortest_join_path(target, cond_entity, max_hops=3)
            where_dict, tag = _build_child_condition(cond_entity, lower, _status_filter)
            if joins and where_dict is not None:
                select_refs = _default_select(target)
                payload = {
                    "source_entity": target,
                    "joins": [j.model_dump() for j in joins],
                    "select": select_refs,
                    "where": where_dict,
                    "distinct": True,
                    "order_by": [{"target": select_refs[0]["alias"], "descending": False}],
                    "limit": limit_val,
                    "offset": offset_val,
                }
                return RelationalQuery.model_validate(payload), f"relational_exists_{tag or cond_entity}"

    return None
