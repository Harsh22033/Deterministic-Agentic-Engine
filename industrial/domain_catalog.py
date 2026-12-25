"""Read-only business catalog derived from registered tools and ORM metadata.

Also provides the relationship capability resolver (Milestone 3, step 3).
Distinguishes:
  - Executable relationships: a registered read tool can traverse them safely
  - ORM-only relationships: FK exists in schema but no registered tool covers it
  - Unavailable: neither FK nor tool

An ORM foreign key alone does NOT authorize execution or disclosure.
"""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import ForeignKeyConstraint

from . import models
from .registry import TOOLS


@dataclass(frozen=True)
class Relationship:
    source: str
    target: str
    source_fields: tuple[str, ...]
    target_fields: tuple[str, ...]
    cardinality: str
    tool: str | None = None


@dataclass(frozen=True)
class ExecutableEdge:
    """A relationship traversal backed by a specific registered read tool.

    source_key_field: the field on the source tool's output that carries the
        join key (e.g. 'customer_code' on a get_order_status result).
    target_tool: registered read tool to invoke.
    target_arg: argument name the tool expects for the join key.
    source_id_field: the identifier field of the source entity itself
        (e.g. 'id' for sales_orders), used when building a plan task.
    """
    source_entity: str
    target_entity: str
    cardinality: str          # many_to_one | one_to_many
    source_key_field: str
    target_tool: str
    target_arg: str
    source_id_field: str | None = None


@dataclass(frozen=True)
class Entity:
    name: str
    table: str
    aliases: tuple[str, ...]
    identifiers: tuple[str, ...]
    attributes: tuple[str, ...]
    data_types: tuple[tuple[str, str], ...]
    sortable_fields: tuple[str, ...]
    groupable_fields: tuple[str, ...]
    aggregate_functions: tuple[str, ...]
    tools: tuple[str, ...]
    relationships: tuple[Relationship, ...]


_TABLE_ENTITY = {
    "customers": "customers", "suppliers": "suppliers", "parts": "parts",
    "inventory": "inventory", "sales_orders": "sales_orders",
    "sales_order_lines": "sales_order_lines", "purchase_orders": "purchase_orders",
    "purchase_order_lines": "purchase_order_lines", "shipments": "shipments",
    "production_orders": "production_orders", "incoming_emails": "incoming_emails",
    "warehouses": "warehouses",
}
_ALIASES = {
    "customers": ("customer", "client"), "suppliers": ("supplier", "vendor"),
    "parts": ("part", "sku", "product"), "inventory": ("stock",),
    "sales_orders": ("sales order", "order"), "sales_order_lines": ("order line", "line item"),
    "purchase_orders": ("procurement purchase order", "purchase order", "procurement po"),
    "purchase_order_lines": ("purchase order line",), "shipments": ("shipment", "delivery"),
    "production_orders": ("production order", "work order"),
    "incoming_emails": ("incoming email",), "warehouses": ("warehouse",),
}
_IDENTIFIERS = {
    "customers": ("code",), "suppliers": ("code",), "parts": ("code",),
    "sales_orders": ("id",), "purchase_orders": ("id",), "shipments": ("id",),
    "production_orders": ("id",), "warehouses": ("code",),
    "incoming_emails": ("message_id",), "sales_order_lines": ("order_id", "part_code"),
    "purchase_order_lines": ("purchase_id", "part_code"), "inventory": ("part_code", "warehouse_code"),
}
_TOOL_ENTITIES = {
    "resolve_master_name": ("customers","suppliers","parts","production_orders"),
    "resolve_po_party": ("purchase_orders", "sales_orders"),
    "order_portfolio": ("sales_orders",),
    "get_customer": ("customers",), "search_customers": ("customers",),
    "get_part": ("parts",), "search_parts": ("parts",), "check_inventory": ("inventory", "parts"),
    "get_order_status": ("sales_orders",), "get_customer_orders": ("sales_orders",),
    "get_order_lines": ("sales_order_lines",), "get_delivery_date": ("shipments", "sales_orders"),
    "get_shipment_status": ("shipments",), "get_supplier_details": ("suppliers",),
    "check_pending_purchase_orders": ("purchase_orders",), "check_part_availability": ("inventory",),
    "check_order_fulfilment": ("sales_orders", "sales_order_lines"),
    "check_order_inventory_sufficiency": ("sales_orders", "sales_order_lines", "inventory"),
    "list_business_records": tuple(_TABLE_ENTITY.values()), "aggregate_business_records": tuple(_TABLE_ENTITY.values()),
    "query_relational": tuple(_TABLE_ENTITY.values()),
    "get_customer_order_fulfilment": ("sales_orders", "sales_order_lines"),
    "list_production_orders": ("production_orders",), "filter_production_orders": ("production_orders",),
    "count_production_orders": ("production_orders",), "search_production_orders": ("production_orders",),
}


def _relationships():
    result = []
    for table in models.Base.metadata.tables.values():
        source = _TABLE_ENTITY.get(table.name)
        if source is None:
            continue
        for constraint in table.constraints:
            if not isinstance(constraint, ForeignKeyConstraint):
                continue
            target_table = next(iter(constraint.elements)).column.table.name
            target = _TABLE_ENTITY.get(target_table)
            if target is None:
                continue
            source_fields = tuple(element.parent.name for element in constraint.elements)
            target_fields = tuple(element.column.name for element in constraint.elements)
            result.append(Relationship(source, target, source_fields, target_fields, "many_to_one"))
            result.append(Relationship(target, source, target_fields, source_fields, "one_to_many"))
    return tuple(result)


RELATIONSHIPS = _relationships()


def _registered_for(entity):
    return tuple(sorted(name for name, linked in _TOOL_ENTITIES.items() if entity in linked and name in TOOLS and not TOOLS[name].write))


def _model_for_entity(entity):
    table = next((name for name, value in _TABLE_ENTITY.items() if value == entity), None)
    return models.Base.metadata.tables.get(table) if table else None


def _entity(entity):
    table = _model_for_entity(entity)
    if table is None or not _registered_for(entity):
        return None
    types = tuple((column.name, type(column.type).__name__.lower()) for column in table.columns)
    numeric = tuple(column.name for column in table.columns if type(column.type).__name__ in {"Integer", "Numeric"})
    sortable = tuple(column.name for column in table.columns if type(column.type).__name__ in {"Integer", "Numeric", "Date", "DateTime", "String"})
    groupable = tuple(column.name for column in table.columns if type(column.type).__name__ in {"Boolean", "String"})
    return Entity(entity, table.name, _ALIASES.get(entity, ()), _IDENTIFIERS.get(entity, ()), tuple(column.name for column in table.columns), types, sortable, groupable, ("count", "sum", "avg", "min", "max") if numeric else ("count",), _registered_for(entity), tuple(r for r in RELATIONSHIPS if r.source == entity))


CATALOG = {name: value for name in _TABLE_ENTITY.values() if (value := _entity(name)) is not None}


def compact_catalog(entities: set[str] | None = None):
    """A compact, read-only prompt view. Registry and model schemas remain authority."""
    selected = CATALOG.values() if not entities else (CATALOG[name] for name in sorted(entities) if name in CATALOG)
    return tuple({"entity": item.name, "aliases": item.aliases, "ids": item.identifiers, "fields": item.data_types, "sortable": item.sortable_fields, "groupable": item.groupable_fields, "aggregates": item.aggregate_functions, "tools": item.tools, "relationships": tuple((r.target, r.cardinality, r.source_fields, r.target_fields) for r in item.relationships)} for item in selected)


# ---------------------------------------------------------------------------
# Relationship capability resolver
# ---------------------------------------------------------------------------

# Static table: (source, target, cardinality, source_key_field, tool, tool_arg,
#                source_id_field)
# Every row is verified against the READ allowlist at build time.
_RAW_EDGES: list[tuple[str, str, str, str, str, str, str | None]] = [
    # sales_orders -[many_to_one]-> customers
    ("sales_orders", "customers", "many_to_one",
     "customer_code", "get_customer", "customer_code", "id"),
    # customers -[one_to_many]-> sales_orders
    ("customers", "sales_orders", "one_to_many",
     "code", "get_customer_orders", "customer_code", "code"),
    # sales_orders -[one_to_many]-> sales_order_lines
    ("sales_orders", "sales_order_lines", "one_to_many",
     "id", "get_order_lines", "order_id", "id"),
    # sales_orders -[one_to_many]-> inventory (via sufficiency assessment)
    ("sales_orders", "inventory", "one_to_many",
     "id", "check_order_inventory_sufficiency", "order_id", "id"),
    # parts -[one_to_many]-> inventory
    ("parts", "inventory", "one_to_many",
     "code", "check_inventory", "part_code", "code"),
    # purchase_orders -[many_to_one]-> suppliers
    ("purchase_orders", "suppliers", "many_to_one",
     "supplier_code", "get_supplier_details", "supplier_code", "id"),
    ("parts","suppliers","many_to_one","supplier_code","get_supplier_details","supplier_code","code"),
    # shipments -[many_to_one]-> sales_orders (delivery lookup)
    ("shipments", "sales_orders", "many_to_one",
     "order_id", "get_order_status", "order_id", "id"),
]


def _build_edges() -> dict[tuple[str, str], list[ExecutableEdge]]:
    # Import here to avoid a circular dependency at module load; plan.py
    # imports domain_catalog at the top level.
    from .planning.plan import READ

    index: dict[tuple[str, str], list[ExecutableEdge]] = {}
    for src, tgt, card, src_key, tool_name, tool_arg, src_id in _RAW_EDGES:
        if tool_name not in READ:
            continue
        tool = TOOLS.get(tool_name)
        if tool is None or tool.write:
            continue
        if src not in CATALOG or tgt not in CATALOG:
            continue
        edge = ExecutableEdge(src, tgt, card, src_key, tool_name, tool_arg, src_id)
        index.setdefault((src, tgt), []).append(edge)
    return index


# Lazily built to avoid import-time circular dependency with plan.py.
_EDGES: dict[tuple[str, str], list[ExecutableEdge]] | None = None


def _edges() -> dict[tuple[str, str], list[ExecutableEdge]]:
    global _EDGES
    if _EDGES is None:
        _EDGES = _build_edges()
    return _EDGES


def executable_edges(source: str, target: str) -> list[ExecutableEdge]:
    """Return registered executable edges from source to target, empty if none."""
    return list(_edges().get((source, target), []))


def is_executable(source: str, target: str) -> bool:
    """True when at least one registered read tool can traverse this edge."""
    return bool(_edges().get((source, target)))


def is_orm_only(source: str, target: str) -> bool:
    """True when an FK exists but no registered read tool can safely traverse it."""
    if is_executable(source, target):
        return False
    return any(
        r.source == source and r.target == target
        for r in RELATIONSHIPS
    )


def all_executable_paths() -> list[tuple[str, str, str]]:
    """Return (source_entity, target_entity, tool_name) for every registered traversal."""
    return [
        (edge.source_entity, edge.target_entity, edge.target_tool)
        for edges in _edges().values()
        for edge in edges
    ]


def check_relationship_permission(source: str, target: str, permissions: set[str]) -> bool:
    """Every catalog read traversal requires 'read' permission.
    ORM foreign keys alone do not grant permission.
    """
    if not is_executable(source, target):
        return False
    return "read" in permissions


def scalar_path(source, root_tool, target):
    """Breadth-first traversal through registered scalar exports only."""
    from .planning.plan import exports, read_tool

    frontier = [(source, root_tool, ())]
    visited = set()
    while frontier:
        entity, tool, path = frontier.pop(0)
        if entity == target:
            return path
        if (entity,tool) in visited or len(path)>=3:
            continue
        visited.add((entity,tool))
        available = exports(read_tool(tool))
        for (src,dst), edges in _edges().items():
            if src != entity:
                continue
            for edge in edges:
                if available.get(edge.source_key_field) != edge.target_arg:
                    continue
                required = {k for k,f in read_tool(edge.target_tool).input.model_fields.items() if f.is_required()}
                if required == {edge.target_arg}:
                    frontier.append((dst,edge.target_tool,(*path,edge)))
    return None


# Reviewed public read outputs. ORM columns alone never permit projection.
PARTY_FIELDS = {
    "name": r"names?|contact details?",
    "email": r"e-?mails?(?: (?:id|address))?|contact details?",
    "code": r"(?:customer|supplier|vendor|client) codes?",
}
PROJECTIONS = {
    "get_customer": PARTY_FIELDS,
    "get_supplier_details": PARTY_FIELDS,
    "resolve_po_party": PARTY_FIELDS,
    "check_inventory": {
        "available": r"available (?:quantity|stock|units?)|availability",
        "reserved": r"reserved (?:quantity|stock|units?)",
        "on_hand": r"on[ -]hand (?:quantity|stock|units?)",
    },
    "get_delivery_date": {
        "expected_date": r"expected (?:delivery |arrival )?date|eta",
        "requested_date": r"requested (?:delivery )?date",
        "delivered_date": r"actual delivery date|delivered date",
    },
}


def projected_fields(tool, question):
    import re

    return tuple(
        key for key, pattern in PROJECTIONS.get(tool, {}).items()
        if re.search(rf"\b(?:{pattern})\b", question, re.IGNORECASE)
        and key in TOOLS[tool].output.model_fields
    )
