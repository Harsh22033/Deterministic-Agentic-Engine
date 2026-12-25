"""Typed intermediate representation for compositional business requests.

Design principles (Milestone 3, steering correction):
  - The BusinessQuery IR is fully self-contained and serializable.
  - No global mutable state, object-identity caches, or hidden side channels.
  - The compiler derives all task arguments purely from typed IR fields.
  - Explicit capability mappings connect semantic operations to registered tools.
  - Identical typed queries produce equivalent validated plans regardless of
    request order or surrounding state.

Public API:
  BusinessOperation, BusinessQuery, Predicate, Traversal — the typed IR
  ToolHint           — explicit tool/entity mapping carried in the IR
  interpret_query()  — NL → BusinessQuery  (uses existing classifier)
  compile_query()    — BusinessQuery → Plan dict  (pure, no side effects)
  relationship_path() — shortest ORM catalog path
"""

from __future__ import annotations

import re
from decimal import Decimal
from typing import Annotated, Literal

from pydantic import BeforeValidator, Field, model_validator

from .domain_catalog import (
    CATALOG,
    PROJECTIONS,
    executable_edges,
    is_executable,
    projected_fields,
)
from .planning.plan import Foreach, ItemReference, Reference
from .schemas import Contract


def _coerce_predicate_value(v: object) -> object:
    """Restore Decimal from JSON-deserialized numeric strings.

    When a Decimal predicate value is serialized to JSON it becomes a string.
    On deserialization Pydantic would otherwise pick the str branch of the union.
    This validator converts strings that look like numbers back to Decimal so the
    round-trip type is preserved.
    """
    if isinstance(v, str):
        try:
            return Decimal(v)
        except Exception:  # noqa: BLE001 — not a number string, leave as str
            return v
    return v


PredicateValue = Annotated[
    str | int | Decimal | bool | tuple[str, ...],
    BeforeValidator(_coerce_predicate_value),
]

OperationKind = Literal[
    "lookup", "list", "filter", "aggregate", "group", "sort", "top_k",
    "bottom_k", "traverse", "compare", "assess", "compose", "transaction",
    "clarify", "unsupported",
]

# ---------------------------------------------------------------------------
# Tool/entity capability mapping — explicit, in the IR, not a hidden cache
# ---------------------------------------------------------------------------
# Maps catalog entity names to the short names used by list_business_records.
# This is the single source of truth; both interpreter and compiler use it.

ENTITY_TO_TOOL_LITERAL: dict[str, str] = {
    "sales_orders": "orders",
    "customers": "customers",
    "suppliers": "suppliers",
    "inventory": "inventory",
    "shipments": "shipments",
    "purchase_orders": "purchase_orders",
}

TOOL_LITERAL_TO_ENTITY: dict[str, str] = {v: k for k, v in ENTITY_TO_TOOL_LITERAL.items()}

# Maps catalog column names to tool argument names per entity.
COL_TO_ARG: dict[str, dict[str, str]] = {
    "sales_orders":      {"id": "order_id"},
    "customers":         {"code": "customer_code"},
    "suppliers":         {"code": "supplier_code"},
    "shipments":         {"id": "shipment_id"},
    "purchase_orders":   {"id": "purchase_order_id"},
    "production_orders": {"id": "production_order_id"},
    "inventory":         {"part_code": "part_code"},
    "parts":             {"code": "part_code"},
    "sales_order_lines": {"order_id": "order_id"},
}

# Maps tool argument names to catalog column names (reverse of COL_TO_ARG).
ARG_TO_COL: dict[str, str] = {
    "order_id": "id",
    "customer_code": "code",
    "supplier_code": "code",
    "shipment_id": "id",
    "purchase_order_id": "id",
    "production_order_id": "id",
    "part_code": "part_code",
}

# Primary tool for each (entity, kind) combination.
# Used by _select_tool when no explicit tool_name is set on the operation.
PRIMARY_TOOL: dict[tuple[str, str], str] = {
    ("customers",         "lookup"):    "get_customer",
    ("customers",         "filter"):    "search_customers",
    ("customers",         "list"):      "list_business_records",
    ("parts",             "lookup"):    "get_part",
    ("parts",             "filter"):    "search_parts",
    ("inventory",         "lookup"):    "check_inventory",
    ("inventory",         "compare"):   "check_part_availability",
    ("inventory",         "list"):      "list_business_records",
    ("sales_orders",      "lookup"):    "get_order_status",
    ("sales_orders",      "list"):      "list_business_records",
    ("sales_orders",      "assess"):    "check_order_inventory_sufficiency",
    ("sales_order_lines", "list"):      "get_order_lines",
    ("sales_order_lines", "lookup"):    "get_order_lines",
    ("shipments",         "lookup"):    "get_shipment_status",
    ("shipments",         "list"):      "list_business_records",
    ("suppliers",         "lookup"):    "get_supplier_details",
    ("suppliers",         "list"):      "list_business_records",
    ("purchase_orders",   "lookup"):    "check_pending_purchase_orders",
    ("purchase_orders",   "list"):      "list_business_records",
    ("production_orders", "lookup"):    "search_production_orders",
    ("production_orders", "list"):      "list_production_orders",
    ("production_orders", "filter"):    "filter_production_orders",
    ("production_orders", "aggregate"): "count_production_orders",
}

# Which quantity fields are valid per tool for numeric filtering
QUANTITY_FIELDS_FOR_TOOL: dict[str, frozenset[str]] = {
    "list_business_records":     frozenset({"on_hand", "reserved", "available"}),
    "filter_production_orders":  frozenset({"planned_quantity", "completed_quantity"}),
}


# ---------------------------------------------------------------------------
# IR types
# ---------------------------------------------------------------------------

class Predicate(Contract):
    """A typed filter predicate on a catalog column."""
    field: str
    operator: Literal["eq", "ne", "lt", "lte", "gt", "gte", "in", "not_in", "contains"]
    value: PredicateValue
    negated: bool = False


class PredicateGroup(Contract):
    """Recursive boolean tree (AND / OR / NOT) over typed column predicates.

    Bounded depth (<= 4) and branching (<= 32) prevent pathological queries.
    """
    logic: Literal["and", "or"]
    items: tuple[Predicate | PredicateGroup, ...] = Field(min_length=1, max_length=32)
    negated: bool = False

    @model_validator(mode="after")
    def check_depth(self):
        def depth(node: Predicate | PredicateGroup) -> int:
            if isinstance(node, Predicate):
                return 0
            return 1 + max((depth(child) for child in node.items), default=0)

        if depth(self) > 4:
            raise ValueError("predicate group nesting exceeds maximum depth of 4")
        return self


PredicateGroup.model_rebuild()


class SourceSpan(Contract):
    """Exact character span tying a semantic requirement back to user input."""
    text: str
    start: int = Field(ge=0)
    end: int = Field(ge=0)


class AggregationRequirement(Contract):
    """Explicit aggregation operator paired with its target field (optional for COUNT(*))."""
    function: Literal["count", "count_distinct", "sum", "avg", "min", "max"]
    field: str | None = None
    span: SourceSpan | None = None


class ExclusionRequirement(Contract):
    """Explicit record or status exclusion that must be enforced during execution."""
    kind: Literal["exclude_entity_id", "exclude_status"]
    value: str
    span: SourceSpan | None = None


class CoverageRequirement(Contract):
    """Independent, structured semantic coverage obligations extracted from input.

    Does NOT delegate to routing.classify() so validation is non-circular.
    """
    entities: tuple[str, ...] = ()
    operations: tuple[str, ...] = ()
    attributes: tuple[str, ...] = ()
    relationships: tuple[tuple[str, str], ...] = ()
    constraints: tuple[str, ...] = ()
    boolean_features: tuple[str, ...] = ()
    aggregations: tuple[AggregationRequirement, ...] = ()
    group_by_fields: tuple[str, ...] = ()
    exclusions: tuple[ExclusionRequirement, ...] = ()
    date_bounds: tuple[str, ...] = ()
    proper_name_spans: tuple[SourceSpan, ...] = ()
    negation_spans: tuple[SourceSpan, ...] = ()
    unresolved_clauses: tuple[str, ...] = ()
    meaningful_empty: bool = False
    authorization_scope: Literal["internal", "customer_bound"] = "internal"
    authorized_customer: str | None = None


def _iter_predicates(node: Predicate | PredicateGroup):
    if isinstance(node, Predicate):
        yield node
    else:
        for child in node.items:
            yield from _iter_predicates(child)


def _has_unsupported_predicate_logic(
    filters: tuple[Predicate, ...],
    filter_tree: PredicateGroup | None,
) -> str | None:
    """Return an explicit unresolved reason when predicates cannot compile losslessly."""
    for pred in filters:
        if pred.negated:
            return "unsupported_predicate_negation"
        if pred.operator in {"ne", "not_in"}:
            return "unsupported_predicate_negation"
        if pred.operator in {"in", "contains"}:
            return f"unsupported_predicate_{pred.operator}"
    if filter_tree is not None:
        def inspect(node: Predicate | PredicateGroup) -> str | None:
            if isinstance(node, Predicate):
                if node.negated or node.operator in {"ne", "not_in"}:
                    return "unsupported_predicate_negation"
                if node.operator in {"in", "contains"}:
                    return f"unsupported_predicate_{node.operator}"
                return None
            if node.negated:
                return "unsupported_predicate_negation"
            if node.logic == "or":
                return "unsupported_predicate_or"
            for child in node.items:
                if reason := inspect(child):
                    return reason
            return None

        return inspect(filter_tree)
    return None


def _flatten_and_predicates(node: PredicateGroup) -> tuple[Predicate, ...]:
    """Flatten a non-negated AND-only tree into leaf predicates."""
    out: list[Predicate] = []
    for child in node.items:
        if isinstance(child, Predicate):
            out.append(child)
        else:
            out.extend(_flatten_and_predicates(child))
    return tuple(out)


CUSTOMER_SCOPED_ENTITIES: frozenset[str] = frozenset(
    {"sales_orders", "sales_order_lines", "shipments", "incoming_emails"}
)


class Traversal(Contract):
    """A catalog relationship traversal step."""
    relationship: str
    cardinality: Literal["one_to_one", "many_to_one", "one_to_many", "many_to_many"]


class ToolHint(Contract):
    """Explicit tool selection carried in the IR so the compiler needs no inference.

    tool_name: the registered read tool to use (must be in the READ allowlist).
    entity_literal: for list_business_records / aggregate_business_records,
        the entity short-name the tool schema expects (e.g. 'orders', not 'sales_orders').
    extra_args: additional typed tool arguments that the catalog column model cannot
        represent (e.g. sort_by='date', sort_quantity_field='available',
        quantity_field='available', out_of_stock=True, delayed_only=True).
        Values must be JSON-serializable scalars only. No DB handles or SQL.
    """
    tool_name: str
    binding_id: int | None = None
    bindings: dict[str, str | int | bool | Reference | ItemReference | dict | list | None] | None = None
    mapping: Foreach | None = None
    entity_literal: str | None = None
    extra_args: dict[str, str | int | bool | float | None] = Field(default_factory=dict)


class BusinessOperation(Contract):
    """One semantic operation in a compositional business request.

    The IR is self-contained and serializable.  Every field needed to
    compile a task is present in the operation itself.

    identifiers: catalog column names → literal values (e.g. {'id': 'SO-0036'}).
    filters: predicates on catalog columns (fields validated against entity).
    tool_hint: explicit tool selection; the compiler uses this directly.
    extra_filters: tool-specific filter args that have no catalog column equivalent
        (e.g. quantity_field='available' for list_business_records, out_of_stock=True).
        Stored as a frozen mapping for serializability.
    """
    kind: OperationKind
    entity: str | None = None
    identifiers: dict[str, str] = Field(default_factory=dict)
    attributes: tuple[str, ...] = ()
    filters: tuple[Predicate, ...] = ()
    filter_tree: PredicateGroup | None = None
    date_range: tuple[str | None, str | None] | None = None
    sort_by: str | None = None
    descending: bool = False
    limit: int | None = Field(default=None, ge=1, le=200)
    offset: int = Field(default=0, ge=0)
    aggregate: Literal["count", "sum", "avg", "min", "max"] | None = None
    group_by: str | None = None
    traversal: tuple[Traversal, ...] = ()
    outputs: tuple[str, ...] = ()
    required_outputs: tuple[str, ...] = ()
    projection: tuple[str, ...] = ()
    depends_on: tuple[int, ...] = ()
    ambiguity: tuple[str, ...] = ()
    tool_hint: ToolHint | None = None
    extra_filters: tuple[tuple[str, str | int | bool], ...] = ()

    @model_validator(mode="after")
    def validate_catalog_fields(self):
        if self.kind in {"clarify", "unsupported", "compose", "transaction"} and self.entity is None:
            return self
        if self.entity is None or self.entity not in CATALOG:
            raise ValueError("entity is not in the supported business catalog")
        if self.projection and (not self.tool_hint or not set(self.projection) <= PROJECTIONS.get(self.tool_hint.tool_name, {}).keys()):
            raise ValueError("unsupported output projection")
        entity = CATALOG[self.entity]
        allowed = set(entity.attributes)
        if any(field not in allowed for field in self.identifiers):
            raise ValueError("identifier field is not registered for the entity")
        if any(attribute not in allowed for attribute in (*self.attributes, *self.outputs)):
            raise ValueError("requested attribute is not registered for the entity")
        if any(predicate.field not in allowed for predicate in self.filters):
            raise ValueError("filter field is not registered for the entity")
        if self.filter_tree is not None and any(
            predicate.field not in allowed for predicate in _iter_predicates(self.filter_tree)
        ):
            raise ValueError("filter_tree field is not registered for the entity")
        if self.sort_by and self.sort_by not in allowed:
            raise ValueError("sort field is not registered for the entity")
        if self.group_by and self.group_by not in allowed:
            raise ValueError("group field is not registered for the entity")
        valid_paths = {(r.target, r.cardinality) for r in entity.relationships}
        if any((step.relationship, step.cardinality) not in valid_paths for step in self.traversal):
            raise ValueError("relationship is not registered from this entity")
        return self


class BusinessQuery(Contract):
    """A complete compositional business request as a typed, serializable IR."""
    operations: tuple[BusinessOperation, ...] = Field(min_length=1, max_length=8)
    complete: bool = True
    unresolved: tuple[str, ...] = ()
    coverage: CoverageRequirement | None = None
    authorization_scope: Literal["internal", "customer_bound"] = "internal"
    authorized_customer: str | None = None

    @model_validator(mode="after")
    def valid_dependencies(self):
        from graphlib import CycleError, TopologicalSorter

        ids = set(range(len(self.operations)))
        for index, operation in enumerate(self.operations):
            if any(dependency not in ids or dependency == index for dependency in operation.depends_on):
                raise ValueError("operation dependency is invalid")
        try:
            list(
                TopologicalSorter(
                    {idx: op.depends_on for idx, op in enumerate(self.operations)}
                ).static_order()
            )
        except CycleError as exc:
            raise ValueError("operation dependencies contain a cycle") from exc
        if self.authorization_scope == "customer_bound" and not self.authorized_customer:
            raise ValueError("customer_bound query requires authorized_customer")
        if self.complete and self.unresolved:
            raise ValueError("complete query cannot contain unresolved requirements")
        return self


def relationship_path(source: str, target: str, *, max_depth: int = 4):
    """Return the shortest catalog path if an actual declared relationship exists."""
    if source not in CATALOG or target not in CATALOG:
        return None
    frontier = [(source, ())]
    visited = {source}
    while frontier:
        current, path = frontier.pop(0)
        if current == target:
            return path
        if len(path) >= max_depth:
            continue
        for rel in CATALOG[current].relationships:
            if rel.target not in visited:
                visited.add(rel.target)
                frontier.append((
                    rel.target,
                    (*path, Traversal(relationship=rel.target, cardinality=rel.cardinality)),
                ))
    return None


# ---------------------------------------------------------------------------
# Semantic interpreter  (NL → BusinessQuery)
# ---------------------------------------------------------------------------
# Translates the structured output of industrial.routing.classify() into the
# typed BusinessQuery IR.  Reuses all existing deterministic routes — does NOT
# duplicate their logic.  Every field needed by the compiler is set explicitly
# in the IR; no hidden state is carried between functions.
# ---------------------------------------------------------------------------

def interpret_query(question: str, *, selected=None) -> BusinessQuery:
    """Convert a natural-language request into a typed BusinessQuery.

    Uses the existing classifier as the primary producer.  Returns
    complete=False with an unresolved reason when the request requires
    dynamic planning.  The returned BusinessQuery is fully self-contained;
    compile_query() needs no access to any external state.
    """
    from .routing import classify  # deferred to avoid circular import at load

    route = selected or classify(question)

    if route.path == "direct" and (route.intent=="named_read" or any(
        projected_fields(tool, question) for tool in ([route.tool] if route.tool else [i.tool for i in route.intents])
    )):
        from .planning.plan import Task
        tasks = [Task(id=i, tool=intent.tool, arguments=intent.arguments,dependencies=list(intent.dependencies),
                      foreach=intent.foreach) for i,intent in enumerate(route.intents,1)]
        return bind_reads(tasks or [Task(id=1,tool=route.tool,arguments=route.arguments or {},dependencies=[])],question)
    if route.path == "workflow":
        return BusinessQuery(
            operations=(BusinessOperation(kind="transaction"),),
            complete=False,
            unresolved=("transaction_requires_hamilton_approval",),
        )

    if route.path in {"clarify", "unsupported"}:
        kind: OperationKind = "clarify" if route.path == "clarify" else "unsupported"
        return BusinessQuery(
            operations=(BusinessOperation(kind=kind),),
            complete=False,
            unresolved=(route.reason or route.path,),
        )

    # Multi-intent direct route: convert each IntentSpec to a BusinessOperation
    if route.path == "direct" and route.intents:
        ops = _intents_to_operations(route.intents)
        if ops:
            bq = BusinessQuery(
                operations=tuple(ops),
                complete=True,
                coverage=extract_semantic_requirements(question),
            )
            # Pre-validate: reject if the compiled plan fails the DAG validator
            if _pre_validate(bq, question):
                return bq

    # Single-tool direct route
    if route.path == "direct" and route.tool:
        op = _route_to_operation(route)
        if op is not None:
            bq = BusinessQuery(
                operations=(op,),
                complete=True,
                coverage=extract_semantic_requirements(question),
            )
            if _pre_validate(bq, question):
                return bq

    # Preserve exact typed bindings (foreach, $ref, analytical/cross-entity filters)
    # whenever a route is already verified direct but outside native column vocabulary.
    if route.path == "direct" and (route.intents or route.tool):
        from .planning.plan import Task

        tasks = [
            Task(
                id=i,
                tool=intent.tool,
                arguments=intent.arguments,
                dependencies=list(intent.dependencies),
                foreach=intent.foreach,
            )
            for i, intent in enumerate(route.intents, 1)
        ] or [Task(id=1, tool=route.tool, arguments=route.arguments or {}, dependencies=[])]
        try:
            bq = bind_reads(tasks, question)
            if _pre_validate(bq, question):
                return bq
        except (ValueError, TypeError, KeyError):
            pass

    return BusinessQuery(
        operations=(BusinessOperation(kind="unsupported"),),
        complete=False,
        unresolved=("requires_dynamic_planning",),
    )


def _pre_validate(bq: BusinessQuery, question: str) -> bool:
    """Return True if compile_query produces a plan that passes the DAG validator."""
    from .planning.plan import Invalid, Plan, validate  # deferred circular import

    compiled = compile_query(bq)
    if not compiled:
        return False
    try:
        plan = Plan.model_validate(compiled, strict=True)
        validate(plan, question)
        return True
    except (Invalid, ValueError, TypeError, KeyError, AttributeError):
        return False


def _intents_to_operations(intents) -> list[BusinessOperation] | None:
    """Convert IntentSpec tuples (from routing) to BusinessOperation list.

    Every field needed for compilation is set explicitly in each operation —
    including tool_hint and extra_filters. No global cache is used.
    """
    ops: list[BusinessOperation] = []
    for idx, intent in enumerate(intents):
        entity = _tool_to_entity(intent.tool)
        if entity is None:
            return None
        kind = _kind_for(intent.scope, intent.operation)

        # Catalog column identifiers (convert from tool arg names)
        ids = _args_to_catalog_ids(entity, intent.identifiers or {})

        # Traversal metadata for dependency relationships
        traversal: list[Traversal] = []
        if intent.dependencies:
            source_idx = intent.dependencies[0] - 1
            if 0 <= source_idx < len(intents):
                src_entity = _tool_to_entity(intents[source_idx].tool)
                if src_entity and src_entity != entity and is_executable(src_entity, entity):
                    edges = executable_edges(src_entity, entity)
                    if edges:
                        traversal.append(Traversal(
                            relationship=entity,
                            cardinality=edges[0].cardinality,
                        ))

        # Only include outputs that are actual catalog column names
        valid_attrs = set(CATALOG[entity].attributes) if entity in CATALOG else set()
        outputs = tuple(o for o in (intent.requested_output or ()) if o in valid_attrs)

        # Build explicit ToolHint — no inference needed in the compiler
        # Carry all intent arguments that are not catalog column IDs as extra_args
        extra_args: dict[str, str | int | bool | float | None] = {}
        for k, v in (intent.arguments or {}).items():
            if k not in ARG_TO_COL and k not in COL_TO_ARG.get(entity, {}) and isinstance(v, (str, int, bool, float)):
                extra_args[k] = v

        hint = ToolHint(tool_name=intent.tool, extra_args=extra_args)

        try:
            ops.append(BusinessOperation(
                kind=kind,
                entity=entity,
                identifiers=ids,
                outputs=outputs,
                traversal=tuple(traversal),
                depends_on=tuple(d - 1 for d in (intent.dependencies or ())),
                tool_hint=hint,
            ))
        except (ValueError, TypeError):
            return None
    return ops


def _route_to_operation(route) -> BusinessOperation | None:
    """Convert a single-tool Route into a self-contained BusinessOperation.

    All tool-specific filter values that cannot be represented as catalog column
    predicates (e.g. quantity_field='available', sort_by='date', customer_code)
    are stored in tool_hint.extra_args and extra_filters.  The compiler reads
    these fields directly — no external state is required.
    """
    args = route.arguments or {}

    # Resolve entity: collection tools carry entity in args as a short literal
    entity = _tool_to_entity(route.tool)
    if entity is None:
        entity = TOOL_LITERAL_TO_ENTITY.get(str(args.get("entity", "")))
    if entity is None:
        return None

    valid_attrs = set(CATALOG[entity].attributes) if entity in CATALOG else set()
    is_collection = route.tool in {"list_business_records", "aggregate_business_records"}

    # Catalog column identifiers
    id_arg_keys = {"order_id", "customer_code", "part_code", "shipment_id",
                   "supplier_code", "purchase_order_id"}
    ids = _args_to_catalog_ids(entity, {k: v for k, v in args.items() if k in id_arg_keys and isinstance(v, str)})

    # Catalog-column filter predicates (only for single-entity tools)
    preds: list[Predicate] = []
    if not is_collection:
        qf = args.get("quantity_field")
        if qf and "quantity_operator" in args and "quantity_value" in args and qf in valid_attrs:
            preds.append(Predicate(
                field=str(qf),
                operator=str(args["quantity_operator"]),  # type: ignore[arg-type]
                value=Decimal(str(args["quantity_value"])),
            ))
        status = args.get("status")
        if isinstance(status, str) and "status" in valid_attrs:
            preds.append(Predicate(field="status", operator="eq", value=status))
        if args.get("out_of_stock") is True and "on_hand" in valid_attrs:
            preds.append(Predicate(field="on_hand", operator="lte", value=Decimal(0)))
        if args.get("delayed_only") is True and "status" in valid_attrs:
            preds.append(Predicate(field="status", operator="eq", value="delayed"))

    # extra_filters: tool-specific args with no catalog-column equivalent
    # (available/reserved quantity fields, out_of_stock, delayed_only for collection tools,
    # sort_quantity_field, customer_code as a list filter, etc.)
    _EXTRA_FILTER_KEYS = {
        "quantity_field", "quantity_operator", "quantity_value",
        "sort_quantity_field", "out_of_stock", "delayed_only",
        "customer_code", "supplier_code", "date_from", "date_to", "date_field",
        "category", "active", "query",
        # production-specific
        "start_date_from", "start_date_to", "due_date_from", "due_date_to",
        "planned_quantity", "completed_quantity",
    }
    extra_filters: list[tuple[str, str | int | bool]] = []
    for k in _EXTRA_FILTER_KEYS:
        v = args.get(k)
        if v is not None and isinstance(v, (str, int, bool, Decimal)):
            extra_filters.append((k, str(v) if isinstance(v, Decimal) else v))

    # sort_by: use catalog column if it exists, otherwise store in extra_filters
    sort_by_raw = args.get("sort_by")
    sort_by_col: str | None = None
    if isinstance(sort_by_raw, str) and sort_by_raw not in {"default"} and sort_by_raw in valid_attrs:
        sort_by_col = sort_by_raw
    elif isinstance(sort_by_raw, str) and sort_by_raw not in {None, "default"}:
        extra_filters.append(("sort_by", sort_by_raw))

    # aggregate metric: use 'in-IR' aggregate field for known metrics
    agg = _aggregate_for(route.tool, args)

    # group_by: catalog column if present, else extra_filter
    group_by_raw = args.get("group_by")
    group_by_col: str | None = None
    if isinstance(group_by_raw, str) and group_by_raw in valid_attrs:
        group_by_col = group_by_raw
    elif isinstance(group_by_raw, str) and group_by_raw not in {None, "none"}:
        extra_filters.append(("group_by", group_by_raw))

    # limit/offset
    limit_val = args.get("limit")
    offset_val = args.get("offset", 0)
    limit: int | None = int(limit_val) if limit_val is not None else None
    offset: int = int(offset_val)

    # entity_literal for collection tools
    entity_literal = ENTITY_TO_TOOL_LITERAL.get(entity) if is_collection else None

    # Build ToolHint with all info needed to construct task args
    hint = ToolHint(
        tool_name=route.tool,
        entity_literal=entity_literal,
        extra_args={k: (str(v) if isinstance(v, Decimal) else v)
                    for k, v in args.items()
                    if k not in id_arg_keys
                    and k not in {"entity", "limit", "offset"}
                    and isinstance(v, (str, int, bool, float))},
    )

    op_kind = _kind_for_op(route.operation or "lookup", route.tool)
    try:
        return BusinessOperation(
            kind=op_kind,
            entity=entity,
            identifiers=ids,
            filters=tuple(preds),
            sort_by=sort_by_col,
            descending=bool(args.get("descending", False)),
            limit=limit,
            offset=offset,
            aggregate=agg,
            group_by=group_by_col,
            extra_filters=tuple(extra_filters),
            tool_hint=hint,
        )
    except (ValueError, TypeError):
        return None


# ---------------------------------------------------------------------------
# BusinessQuery → Plan compiler  (pure function, no side effects)
# ---------------------------------------------------------------------------

def _authorization_satisfied(query: BusinessQuery) -> bool:
    """Fail-closed check: customer_bound queries must pin customer_code at top level."""
    if query.authorization_scope != "customer_bound":
        return True
    required = query.authorized_customer
    if not required:
        return False
    for op in query.operations:
        if op.entity not in CUSTOMER_SCOPED_ENTITIES:
            continue
        bound_code: str | None = None
        if op.entity == "customers" and op.identifiers.get("code"):
            bound_code = op.identifiers["code"]
        elif op.identifiers.get("customer_code"):
            bound_code = op.identifiers["customer_code"]
        if bound_code is None:
            for k, v in op.extra_filters:
                if k == "customer_code" and isinstance(v, str):
                    bound_code = v
        if bound_code is None and op.tool_hint and op.tool_hint.bindings:
            val = op.tool_hint.bindings.get("customer_code")
            if isinstance(val, str):
                bound_code = val
        # A dependent operation inheriting scope from an authorized parent is allowed
        if bound_code is None and op.depends_on:
            continue
        if bound_code != required:
            return False
    return True


def enforce_customer_authorization(query: BusinessQuery, customer_code: str) -> BusinessQuery:
    """Return a new customer_bound BusinessQuery whose scope cannot be overridden by OR/NOT."""
    if not customer_code:
        raise ValueError("authorized customer_code is required")
    updated_ops: list[BusinessOperation] = []
    for op in query.operations:
        existing_id = op.identifiers.get("customer_code")
        existing_extra = dict(op.extra_filters).get("customer_code")
        existing_bind = (
            op.tool_hint.bindings.get("customer_code")
            if op.tool_hint and op.tool_hint.bindings
            else None
        )
        for existing in (existing_id, existing_extra, existing_bind):
            if isinstance(existing, str) and existing != customer_code:
                raise ValueError("customer_authorization_conflict")
        if (
            op.entity == "customers"
            and op.identifiers.get("code")
            and op.identifiers["code"] != customer_code
        ):
            raise ValueError("customer_authorization_conflict")
        if op.entity in CUSTOMER_SCOPED_ENTITIES and not op.depends_on:
            new_extra = dict(op.extra_filters)
            new_extra.setdefault("customer_code", customer_code)
            new_hint = op.tool_hint
            if new_hint and new_hint.bindings is not None and "customer_code" not in new_hint.bindings:
                from .planning.plan import read_tool

                tool_fields = read_tool(new_hint.tool_name).input.model_fields
                if "customer_code" in tool_fields:
                    new_hint = new_hint.model_copy(
                        update={"bindings": {**new_hint.bindings, "customer_code": customer_code}}
                    )
            op = op.model_copy(
                update={"extra_filters": tuple(new_extra.items()), "tool_hint": new_hint}
            )
        updated_ops.append(op)
    cov = (
        query.coverage.model_copy(
            update={"authorization_scope": "customer_bound", "authorized_customer": customer_code}
        )
        if query.coverage is not None
        else None
    )
    return query.model_copy(
        update={
            "operations": tuple(updated_ops),
            "coverage": cov,
            "authorization_scope": "customer_bound",
            "authorized_customer": customer_code,
        }
    )


def compile_query(query: BusinessQuery) -> dict | None:
    """Compile a BusinessQuery to a Plan dict.

    Pure function: identical inputs always produce identical outputs.
    Fail-closed: returns None when the query is incomplete, unsupported,
    violates customer authorization, or contains boolean predicates that the
    current registered tools cannot execute without dropping constraints.
    """
    if not query.complete:
        return None
    if any(op.kind in {"transaction", "clarify", "unsupported"} for op in query.operations):
        return None
    if not _authorization_satisfied(query):
        return None
    for op in query.operations:
        if _has_unsupported_predicate_logic(op.filters, op.filter_tree) is not None:
            return None

    if any(op.tool_hint and op.tool_hint.bindings is not None for op in query.operations):
        from .planning.plan import Task, read_tool

        hints = [op.tool_hint for op in query.operations]
        if any(h is None or h.bindings is None or h.binding_id is None for h in hints):
            return None
        bound = []
        for op, hint in zip(query.operations, hints, strict=True):
            tool = read_tool(hint.tool_name)
            if tool.name not in CATALOG[op.entity].tools:
                return None
            task = Task(id=hint.binding_id, tool=tool.name, arguments=hint.bindings,
                        dependencies=[hints[d].binding_id for d in op.depends_on], foreach=hint.mapping)
            bound.append(task.model_dump(by_alias=True, exclude_none=True))
        return {"decision":"execute", "tasks":bound}

    tasks: list[dict] = []
    op_to_task: dict[int, int] = {}  # 0-based op index → 1-based task id

    for op_idx, op in enumerate(query.operations):
        task_id = op_idx + 1
        op_to_task[op_idx] = task_id
        dependencies = [op_to_task[d] for d in op.depends_on if d in op_to_task]

        task = _op_to_task(op, task_id, dependencies, query.operations, op_to_task)
        if task is None:
            return None
        tasks.append(task)

    return {"decision": "execute", "tasks": tasks} if tasks else None


def _op_to_task(
    op: BusinessOperation,
    task_id: int,
    dependencies: list[int],
    all_ops: tuple[BusinessOperation, ...],
    op_to_task: dict[int, int],
) -> dict | None:
    """Compile one BusinessOperation to a task dict.

    Uses tool_hint.tool_name when present (set by the interpreter).
    Falls back to PRIMARY_TOOL table for IR objects built directly (tests,
    external callers).  All argument values come from the IR fields only.
    """
    tool = _resolve_tool(op)
    if tool is None:
        return None

    args = _build_task_args(op, tool, all_ops, op_to_task)
    if args is None:
        return None

    task: dict = {"id": task_id, "tool": tool, "arguments": args, "dependencies": dependencies}

    # Collection fan-out: one_to_many dependency → foreach + $item references
    if op.kind in {"list", "assess", "filter"} and op.depends_on:
        source_op = all_ops[op.depends_on[0]]
        src = source_op.entity
        tgt = op.entity
        if src and tgt and is_executable(src, tgt):
            edges = executable_edges(src, tgt)
            if edges and edges[0].cardinality == "one_to_many":
                src_tid = op_to_task[op.depends_on[0]]
                edge = edges[0]
                if edge.target_arg in args:
                    args[edge.target_arg] = {"$item": edge.source_key_field}
                    task["foreach"] = {
                        "collection": {"$ref": f"{src_tid}.data"},
                        "max_items": 32,
                    }

    return task


def _resolve_tool(op: BusinessOperation) -> str | None:
    """Return the registered read tool for this operation.

    Priority:
      1. op.tool_hint.tool_name (set by interpreter — always trusted)
      2. PRIMARY_TOOL table lookup by (entity, kind)
      3. First registered read tool for the entity in the catalog
    """
    from .planning.plan import READ  # deferred to avoid circular import

    if op.tool_hint and op.tool_hint.tool_name in READ:
        return op.tool_hint.tool_name

    entity = op.entity
    kind = op.kind

    # Prefer the set-based sufficiency tool for assessment
    if kind == "assess" and entity == "sales_orders":
        return "check_order_inventory_sufficiency"

    # Aggregate: aggregate_business_records for entities it supports, else entity-specific
    if kind == "aggregate":
        if entity == "production_orders":
            return "count_production_orders"
        if entity in ENTITY_TO_TOOL_LITERAL:
            return "aggregate_business_records"

    candidate = PRIMARY_TOOL.get((entity or "", kind))
    if candidate and candidate in READ:
        return candidate

    # Traversal: resolve via executable edge
    if kind == "traverse" and op.traversal:
        for step in op.traversal:
            edges = executable_edges(entity or "", step.relationship)
            if edges:
                t = edges[0].target_tool
                if t in READ:
                    return t

    # Fallback: first registered read tool for entity
    if entity in (CATALOG or {}):
        for t in CATALOG[entity].tools:
            if t in READ:
                return t

    return None


def _build_task_args(
    op: BusinessOperation,
    tool: str,
    all_ops: tuple[BusinessOperation, ...],
    op_to_task: dict[int, int],
) -> dict | None:
    """Build the task argument dict purely from the typed IR fields.

    No external state is accessed. The mapping is explicit:
      - op.identifiers (catalog col names) → tool arg names via COL_TO_ARG
      - op.filters (Predicate objects on catalog columns) → tool filter args
      - op.extra_filters → tool-specific args not representable as catalog predicates
      - op.tool_hint.extra_args → additional args set by the interpreter
      - op.sort_by, descending, limit, offset, aggregate, group_by → direct args
      - op.depends_on + catalog edge → $ref or $item references
    """
    args: dict = {}

    # 1. Catalog column identifiers → tool argument names
    entity = op.entity or ""
    col_map = COL_TO_ARG.get(entity, {})
    for col, value in op.identifiers.items():
        if isinstance(value, str):
            args[col_map.get(col, col)] = value

    # 2. Scalar $ref from an upstream many_to_one dependency (when no literal id)
    if op.depends_on and not op.identifiers:
        src_op = all_ops[op.depends_on[0]]
        src_entity = src_op.entity
        if src_entity and entity and is_executable(src_entity, entity):
            edges = executable_edges(src_entity, entity)
            if edges and edges[0].cardinality == "many_to_one":
                edge = edges[0]
                src_tid = op_to_task[op.depends_on[0]]
                args[edge.target_arg] = {"$ref": f"{src_tid}.data.{edge.source_key_field}"}

    # 3. Catalog-column filter predicates (including flattened AND-only filter_tree)
    all_preds = list(op.filters)
    if op.filter_tree is not None:
        all_preds.extend(_flatten_and_predicates(op.filter_tree))
    for pred in all_preds:
        f, oper, val = pred.field, pred.operator, pred.value
        if f in {"on_hand", "reserved"}:
            # Inventory column predicates map to quantity_field/operator/value
            args["quantity_field"] = f
            args["quantity_operator"] = oper
            args["quantity_value"] = str(val)
        elif f == "on_hand" and oper == "lte" and val == Decimal(0):
            args["out_of_stock"] = True
        elif f == "status" and oper == "eq":
            status_val = str(val)
            if status_val == "delayed":
                args["delayed_only"] = True
            else:
                args["status"] = status_val
        elif f == "status" and oper == "in" and isinstance(val, tuple) and len(val) == 1:
            args["status"] = val[0]

    # 4. Extra filters (tool-specific, stored verbatim from interpretation)
    for k, v in op.extra_filters:
        args[k] = v

    # 5. ToolHint.extra_args (set by interpreter for fields not in catalog schema)
    if op.tool_hint and op.tool_hint.extra_args:
        for k, v in op.tool_hint.extra_args.items():
            if k not in args and v is not None:
                args[k] = v

    # 6. Sorting (catalog-column sort_by already in op.sort_by)
    if op.sort_by:
        args.setdefault("sort_by", op.sort_by)
        args.setdefault("descending", op.descending)

    # 7. Pagination
    if op.limit is not None:
        args.setdefault("limit", op.limit)
        args.setdefault("offset", op.offset)

    # 8. Aggregation
    if op.aggregate and tool == "aggregate_business_records":
        args.setdefault("metric", op.aggregate)
        args.setdefault("group_by", op.group_by or "none")

    # 9. Tool-specific required fields

    # list_business_records: entity literal + defaults
    if tool == "list_business_records":
        # Use tool_hint.entity_literal if present, else derive from catalog name
        entity_lit = (
            op.tool_hint.entity_literal
            if op.tool_hint and op.tool_hint.entity_literal
            else ENTITY_TO_TOOL_LITERAL.get(entity)
        )
        if not entity_lit:
            return None
        args["entity"] = entity_lit
        args.setdefault("limit", op.limit or 200)
        args.setdefault("offset", op.offset)

    # aggregate_business_records: entity literal
    elif tool == "aggregate_business_records":
        entity_lit = (
            op.tool_hint.entity_literal
            if op.tool_hint and op.tool_hint.entity_literal
            else ENTITY_TO_TOOL_LITERAL.get(entity)
        )
        if not entity_lit:
            return None
        args["entity"] = entity_lit

    # production order tools: defaults
    elif tool in {"list_production_orders", "filter_production_orders"}:
        args.setdefault("limit", op.limit or 200)
        args.setdefault("offset", op.offset)
        args.setdefault("sort_by", "default")
        args.setdefault("descending", False)

    return args


# ---------------------------------------------------------------------------
# Helper functions  (pure, no side effects)
# ---------------------------------------------------------------------------

def _tool_to_entity(tool_name: str) -> str | None:
    """Map a registered tool name to its primary catalog entity name."""
    _MAP = {
        "resolve_po_party": "purchase_orders",
        "order_portfolio": "sales_orders",
        "get_customer": "customers",
        "search_customers": "customers",
        "get_part": "parts",
        "search_parts": "parts",
        "check_inventory": "inventory",
        "check_part_availability": "inventory",
        "get_order_status": "sales_orders",
        "get_customer_orders": "sales_orders",
        "get_order_lines": "sales_order_lines",
        "get_delivery_date": "sales_orders",
        "get_shipment_status": "shipments",
        "get_supplier_details": "suppliers",
        "check_pending_purchase_orders": "purchase_orders",
        "check_order_fulfilment": "sales_orders",
        "check_order_inventory_sufficiency": "sales_orders",
        "list_business_records": None,
        "aggregate_business_records": None,
        "get_customer_order_fulfilment": "sales_orders",
        "list_production_orders": "production_orders",
        "filter_production_orders": "production_orders",
        "count_production_orders": "production_orders",
        "search_production_orders": "production_orders",
    }
    return _MAP.get(tool_name)


def _args_to_catalog_ids(entity: str, tool_args: dict) -> dict[str, str]:
    """Convert tool argument names → catalog column names for identifiers.

    Only includes fields that exist as column names in the catalog entity.
    """
    if entity not in CATALOG:
        return {}
    allowed = set(CATALOG[entity].attributes)
    result = {}
    for arg_name, value in tool_args.items():
        if not isinstance(value, str):
            continue
        col = ARG_TO_COL.get(arg_name, arg_name)
        if col in allowed:
            result[col] = value
    return result


def _kind_for(scope: str, operation: str) -> OperationKind:
    if scope in {"collection", "multi_step"}:
        return "list"
    if operation in {"aggregate", "count"}:
        return "aggregate"
    if operation == "assess":
        return "assess"
    if operation in {"compare", "comparison"}:
        return "compare"
    if operation == "search":
        return "filter"
    return "lookup"


def _kind_for_op(operation: str, tool: str) -> OperationKind:
    if operation in {"aggregate", "count"}:
        return "aggregate"
    if operation in {"list", "listing", "filter"}:
        return "list"
    if operation == "search":
        return "filter"
    if operation == "assess":
        return "assess"
    if operation == "compare":
        return "compare"
    return "lookup"


def _aggregate_for(tool: str, args: dict) -> Literal["count", "sum", "avg", "min", "max"] | None:
    if tool == "aggregate_business_records":
        m = args.get("metric", "count")
        return m if m in {"count", "sum", "avg", "min", "max"} else "count"  # type: ignore[return-value]
    if tool == "count_production_orders":
        return "count"
    return None


def bind_reads(tasks, question=""):
    """Normalize classifier capabilities and constrained planner bindings into one IR."""
    from .planning.plan import read_tool

    positions = {t.id: i for i, t in enumerate(tasks)}
    ops = []
    for t in tasks:
        read_tool(t.tool)
        args = t.arguments
        entity = (
            args.get("domain")
            if t.tool == "resolve_master_name"
            else args.get("source_entity")
            if t.tool == "query_relational"
            else _tool_to_entity(t.tool) or TOOL_LITERAL_TO_ENTITY.get(args.get("entity"))
        )
        if not entity or t.tool not in CATALOG[entity].tools:
            raise ValueError("unknown_read_capability")
        kind = ("traverse" if t.tool == "resolve_po_party" else
                "top_k" if args.get("limit") and args.get("metric") == "outstanding_value" else
                "group" if args.get("group_by") or t.tool == "order_portfolio" else
                "aggregate" if t.tool.startswith(("aggregate_", "count_")) or (t.tool == "query_relational" and args.get("metrics")) else
                "assess" if t.tool.startswith("check_") and t.tool != "check_inventory" else
                "sort" if "sort_by" in args or (t.tool == "query_relational" and args.get("order_by")) else
                "filter" if "quantity_value" in args or "status" in args or (t.tool == "query_relational" and args.get("where")) else
                "list" if t.tool.startswith(("list_", "query_")) or t.tool == "get_customer_orders" else
                "traverse" if t.dependencies else "lookup")
        ops.append(BusinessOperation(kind=kind, entity=entity, projection=projected_fields(t.tool,question),
            identifiers=_args_to_catalog_ids(entity,args),
            depends_on=tuple(positions[d] for d in t.dependencies),
            tool_hint=ToolHint(tool_name=t.tool, binding_id=t.id, bindings=args, mapping=t.foreach)))
    return BusinessQuery(operations=tuple(ops), coverage=extract_semantic_requirements(question) if question else None)


# ---------------------------------------------------------------------------
# Independent semantic requirement extraction & completeness gate (M3)
# ---------------------------------------------------------------------------

_INDEPENDENT_ENTITY_PATTERNS: tuple[tuple[str, str], ...] = (
    ("purchase_orders", r"\bpurchase\s+orders?\b"),
    ("production_orders", r"\b(?:production|manufacturing|work)\s+orders?\b|\borders?\s+in\s+production\b"),
    ("sales_orders", r"\b(?:sales\s+)?orders?\b"),
    ("customers", r"\b(?:customers?|clients?|accounts?)\b"),
    ("suppliers", r"\b(?:suppliers?|vendors?)\b"),
    ("shipments", r"\bshipments?\b"),
    ("warehouses", r"\bwarehouses?\b"),
    ("parts", r"\b(?:parts?|skus?)\b"),
    ("inventory", r"\b(?:inventory|stock|out\s+of\s+stock|stockouts?)\b"),
)

_INDEPENDENT_AGG_PATTERNS: tuple[tuple[str, str], ...] = (
    (r"\b(?:avg|average|mean)\b", "avg"),
    (r"\b(?:min|minimum|lowest)\b", "min"),
    (r"\b(?:max|maximum|highest)\b", "max"),
    (r"\b(?:sum|total)\b", "sum"),
    (r"\b(?:count|how\s+many|number\s+of)\b", "count"),
)

_INDEPENDENT_FIELD_PATTERNS: tuple[tuple[str, str], ...] = (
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
    ("price", "unit_price"),
)

_INDEPENDENT_GROUP_COLS: dict[str, str] = {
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

_NEGATION_RE = re.compile(
    r"\b(?:excluding|except|without|never|undelivered|unshipped|"
    r"hasn['’]t|haven['’]t|didn['’]t|doesn['’]t|don['’]t|isn['’]t|aren['’]t|"
    r"wasn['’]t|weren['’]t|won['’]t|can['’]t|couldn['’]t|wouldn['’]t)\b|"
    r"\b(?:who|that|which)\s+(?:have|has|had|do\s+not\s+have|don['’]t\s+have)\s+no\b|"
    r"\bno\s+(?:pending|open|reserved|partial|fulfilled|cancelled|canceled|delayed|active)\b|"
    r"\bnot\s+(?:pending|open|reserved|partial|fulfilled|cancelled|canceled|delayed|active|in_transit|in\s+transit|delivered|arrived|shipped|received)\b",
    re.IGNORECASE,
)

_UNRESOLVED_CLAUSE_PATTERNS: tuple[tuple[str, str], ...] = (
    ("causal_clause", r"\b(?:because|since\s+we|due\s+to\s+(?:we|the\s+fact)|at\s+risk\s+of)\b"),
    ("unmapped_synonym", r"\b(?:backlogged|backlog|purchases?(?!\s+orders?\b)|ordrs|delayd|partally|shippd)\b"),
    ("unmapped_relative_negation", r"\bthat\s+(?:hasn['’]t|haven['’]t|didn['’]t|isn['’]t|aren['’]t|won['’]t|don['’]t)\b"),
)

_FILLER_ONLY_RE = re.compile(
    r"^(?:hi|hello|hey|good\s+(?:morning|afternoon|evening)|thanks?|thank\s+you|ok|okay|bye|please|help)[!.,?\s]*$",
    re.IGNORECASE,
)

_NON_PROPER_PREFIXES = frozenset(
    {
        "January", "February", "March", "April", "May", "June", "July",
        "August", "September", "October", "November", "December",
        "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday",
    }
)


def extract_semantic_requirements(question: str) -> CoverageRequirement:
    """Independently inspect a business request for factual coverage obligations.

    Does NOT call routing.classify() or routing._entity_mentions() so validation
    is non-circular. Preserves source spans and captures ALL aggregations,
    groupings, negations, exclusions, proper-name scopes, and unresolved clauses.
    """
    text = question.strip()
    lower = text.casefold()

    # Pure conversational filler is explicitly flagged meaningful_empty=True.
    if not text or _FILLER_ONLY_RE.match(text):
        return CoverageRequirement(meaningful_empty=True)

    # Independent identifier extraction (no routing.extract delegation).
    so_ids = tuple(dict.fromkeys(re.findall(r"\bSO-\d{4}\b", text, re.IGNORECASE)))
    cust_ids = tuple(dict.fromkeys(m.upper() for m in re.findall(r"\b(?:C\d{3}|CUST-[A-Za-z0-9-]+)\b", text, re.IGNORECASE)))
    sup_ids = tuple(dict.fromkeys(m.upper() for m in re.findall(r"\bS\d{3}\b", text, re.IGNORECASE)))
    ship_ids = tuple(dict.fromkeys(m.upper() for m in re.findall(r"\bSHIP-\d{4,8}\b", text, re.IGNORECASE)))
    po_ids = tuple(dict.fromkeys(re.findall(r"\bPO-(?:[A-Za-z0-9]+-)*\d{3,8}\b", text, re.IGNORECASE)))
    prod_ids = tuple(dict.fromkeys(m.upper() for m in re.findall(r"\bPROD-\d{3,8}\b", text, re.IGNORECASE)))
    part_ids = tuple(
        dict.fromkeys(
            re.findall(
                r"(?<![A-Za-z0-9-])\b(?:BEARING-\d+[A-Z0-9-]*|IT-\d+-[A-Z]+|SH-\d+|BFP-\d+|(?!SO-|PO-|CUST-|SHIP-|PROD-|PUR-|TRK-|WH-)[A-Z]{2,8}-[A-Z]{2,8}-\d{1,6}|(?!SO-|PO-|CUST-|SHIP-|PROD-|PUR-|TRK-|WH-)[A-Z]{2,5}-\d{3,6})\b",
                text,
            )
        )
    )
    date_bounds = tuple(dict.fromkeys(re.findall(r"\b20\d{2}-\d{2}-\d{2}\b", text)))

    entities: set[str] = set()
    # Mask compound phrases before checking plain "orders" so "purchase orders" doesn't force sales_orders.
    masked_lower = lower
    for ent_name, pat in _INDEPENDENT_ENTITY_PATTERNS:
        if re.search(pat, masked_lower):
            if ent_name == "sales_orders" and (
                re.search(r"\bpurchase\s+orders?\b", lower) or re.search(r"\b(?:production|manufacturing|work)\s+orders?\b", lower)
            ):
                # Only add sales_orders if a standalone "orders" mention remains outside compound phrases.
                stripped_po = re.sub(r"\b(?:purchase|production|manufacturing|work)\s+orders?\b", " ", lower)
                if not re.search(r"\b(?:sales\s+)?orders?\b", stripped_po):
                    continue
            if ent_name == "customers" and re.search(r"\bcustomer\s+po\b", lower):
                stripped_cpo = re.sub(r"\bcustomer\s+po\b", " ", lower)
                if not re.search(r"\b(?:customers?|clients?|accounts?)\b", stripped_cpo):
                    continue
            if ent_name == "suppliers" and re.search(r"\bsupplier\s+category\b", lower):
                entities.add("suppliers")
            else:
                entities.add(ent_name)
    if so_ids:
        entities.add("sales_orders")
    if cust_ids:
        entities.add("customers")
    if sup_ids:
        entities.add("suppliers")
    if part_ids:
        entities.add("inventory")
    if ship_ids:
        entities.add("shipments")
    if po_ids:
        entities.add("purchase_orders")
    if prod_ids:
        entities.add("production_orders")
    # Generalized recognition for "in production" / misspelled "in produtctiojn".
    if re.search(r"\bin\s+production\b", lower):
        entities.add("production_orders")
        if not re.search(r"\bsales\s+orders?\b", lower):
            entities.discard("sales_orders")
    elif re.search(r"\bin\s+[a-z]{7,15}\b", lower):
        import difflib

        for tok_m in re.finditer(r"\bin\s+([a-z]{7,15})\b", lower):
            tok = tok_m.group(1)
            if tok != "production" and difflib.SequenceMatcher(None, tok, "production").ratio() >= 0.78:
                entities.add("production_orders")
                if not re.search(r"\bsales\s+orders?\b", lower):
                    entities.discard("sales_orders")
                break

    operations: list[str] = []
    attributes: list[str] = []
    relationships: list[tuple[str, str]] = []
    constraints: list[str] = []
    boolean_features: list[str] = []
    aggregations: list[AggregationRequirement] = []
    group_by_fields: list[str] = []
    exclusions: list[ExclusionRequirement] = []
    unresolved_clauses: list[str] = []

    # 1. Extract ALL aggregation operators and pair each with its nearest following target field.
    agg_hits: list[tuple[int, int, str, str]] = []
    for pat, fn in _INDEPENDENT_AGG_PATTERNS:
        for m in re.finditer(pat, lower):
            agg_hits.append((m.start(), m.end(), fn, text[m.start() : m.end()]))
    agg_hits.sort(key=lambda item: (item[0], -(item[1] - item[0])))
    # Drop overlapping shorter spans
    dedup_aggs: list[tuple[int, int, str, str]] = []
    for start, end, fn, raw in agg_hits:
        if any(not (end <= s or start >= e) for s, e, _, _ in dedup_aggs):
            continue
        dedup_aggs.append((start, end, fn, raw))

    field_hits: list[tuple[int, int, str]] = []
    for phrase, col in _INDEPENDENT_FIELD_PATTERNS:
        for m in re.finditer(rf"\b{re.escape(phrase)}\b", lower):
            field_hits.append((m.start(), m.end(), col))
    field_hits.sort(key=lambda item: (item[0], -(item[1] - item[0])))
    dedup_fields: list[tuple[int, int, str]] = []
    for start, end, col in field_hits:
        if any(not (end <= s or start >= e) for s, e, _ in dedup_fields):
            continue
        dedup_fields.append((start, end, col))

    for idx, (a_start, a_end, fn, raw_agg) in enumerate(dedup_aggs):
        next_agg_start = dedup_aggs[idx + 1][0] if idx + 1 < len(dedup_aggs) else len(lower)
        target_field = None
        for f_start, _f_end, col in dedup_fields:
            if a_end <= f_start < next_agg_start:
                target_field = col
                break
        if fn in {"avg", "min", "max", "sum"} and target_field is None:
            # Skip standalone "total" when paired with "number of" / "count" or generic "total orders"
            if fn == "sum" and re.search(r"\b(?:total\s+(?:number\s+of|orders?|records?|items?|rows?|stock|inventory))\b", lower[a_start : min(len(lower), a_end + 20)]):
                continue
            # Avoid false positive on "minimum stock" / "maximum" adjectives without metric fields
            if not re.search(r"\b(?:available|on[ -]hand|reserved|unit\s+price|lead\s+days?|lead\s+time|price|quantity)\b", lower[a_end : next_agg_start]):
                continue
        # Skip comparison-threshold nouns like "above maximum" / "below minimum" / "exceeds maximum".
        if fn in {"max", "min"} and re.search(
            r"\b(?:above|below|over|under|exceed(?:s|ed|ing)?|below|at|reach(?:es|ed|ing)?)\s+$",
            lower[max(0, a_start - 16) : a_start],
        ):
            continue
        aggregations.append(
            AggregationRequirement(
                function=fn,  # type: ignore[arg-type]
                field=target_field if fn != "count" else None,
                span=SourceSpan(text=raw_agg, start=a_start, end=a_end),
            )
        )

    # 2. Extract ALL grouping dimensions (including "for each", "of each", "per", "by", "grouped by").
    grp_re = re.compile(
        r"\b(?:of\s+each|for\s+each|for\s+every|per|grouped?\s+by|broken\s+down\s+by|breakdown\s+by|by)\s+"
        r"(?:(?:part|parts|sku|skus|order|orders|sales\s+order|sales\s+orders|purchase\s+order|purchase\s+orders|production\s+order|production\s+orders|shipment|shipments|supplier|suppliers|customer|customers|warehouse|warehouses|inventory)\s+)?"
        r"(status|warehouse(?:\s+code)?|categor(?:y|ies)|supplier(?:\s+code)?|customer(?:\s+code)?|active(?:\s+status)?|part(?:\s+code)?|product)\b",
        re.IGNORECASE,
    )
    for gm in grp_re.finditer(lower):
        col = _INDEPENDENT_GROUP_COLS.get(gm.group(1).casefold())
        if col and col not in group_by_fields:
            group_by_fields.append(col)
    if group_by_fields and (aggregations or re.search(r"\b(?:count|how\s+many|total|number\s+of|group(?:ed)?|breakdown|sum|avg|average|min|max)\b", lower)):
        operations.append("group_aggregate")
        for col in group_by_fields:
            constraints.append(f"group_by:{col}")

    # 3. Domain operations & attributes.
    if re.search(r"\b(?:expected|estimated|requested|actual)?\s*(?:delivery|arrival)\s+dates?\b|\beta\b", lower):
        operations.append("delivery_date")
        if "expected" in lower:
            attributes.append("expected_date")
        if "requested" in lower:
            attributes.append("requested_date")
        if "delivered" in lower or "actual" in lower:
            attributes.append("delivered_date")
    if re.search(r"\b(?:order\s+lines?|line\s+items?|lines?\s+(?:for|on|of|in)|and\s+lines?)\b", lower):
        operations.append("order_lines")
    if re.search(r"\b(?:inventory|stock)\s+(?:sufficiency|shortages?)\b|\b(?:sufficien\w*|enough)\s+(?:inventory|stock)\b|\b(?:check|assess)\s+(?:available\s+)?(?:inventory|stock)\s+sufficien\w*", lower):
        operations.append("inventory_sufficiency")
    if re.search(r"\bfulfil(?:l)?ment\b", lower):
        operations.append("fulfilment")
    if re.search(r"\b(?:unfulfilled\s+value|outstanding\s+(?:order\s+)?value)\b", lower):
        operations.append("rank_outstanding_value")
        constraints.append("rank:outstanding_value")
    if (
        re.search(r"\b(?:pending|open|reserved|partial|partially\s+fulfilled)\s+(?:sales\s+)?orders?\b", lower)
        and re.search(r"\b(?:for|of)\s+(?:C\d{3}|[A-Z][a-z]+)", text)
        and (
            "inventory_sufficiency" in operations or "delivery_date" in operations or "fulfilment" in operations
        )
    ):
        relationships.append(("customers", "sales_orders"))
    if "inventory_sufficiency" in operations and "sales_orders" in entities:
        relationships.append(("sales_orders", "inventory"))
    if "order_lines" in operations and "sales_orders" in entities:
        relationships.append(("sales_orders", "sales_order_lines"))
    if "shipments" in entities and "sales_orders" in entities:
        relationships.append(("sales_orders", "shipments"))
    if so_ids and re.search(r"\b(?:customer|client)\b", lower):
        relationships.append(("sales_orders", "customers"))
    if so_ids and re.search(r"\bother\s+(?:pending\s+)?orders?\b", lower):
        operations.append("customer_other_orders")
        relationships.append(("customers", "sales_orders"))
        m_other = re.search(r"\bother\b", lower)
        exclusions.append(
            ExclusionRequirement(
                kind="exclude_entity_id",
                value=so_ids[0].upper(),
                span=SourceSpan(text="other", start=m_other.start(), end=m_other.end()) if m_other else None,
            )
        )

    # 4. Negation & contraction spans (excluding canonical "not yet fulfilled").
    cleaned_neg = re.sub(r"\bnot\s+yet\s+fulfilled\b", "pending          ", lower)
    negation_spans: list[SourceSpan] = []
    for nm in _NEGATION_RE.finditer(cleaned_neg):
        negation_spans.append(SourceSpan(text=text[nm.start() : nm.end()], start=nm.start(), end=nm.end()))
    if negation_spans:
        boolean_features.append("negation")

    # 5. Alternative OR status/value predicates.
    if (
        re.search(
            r"\b(?:open|reserved|partial|fulfilled|cancelled|canceled|pending|delayed|planned|in_transit|delivered|active|inactive)\s+or\s+(?:open|reserved|partial|fulfilled|cancelled|canceled|pending|delayed|planned|in_transit|delivered|active|inactive)\b",
            lower,
        )
        and not re.search(r"\b(?:open\s+or\s+reserved|reserved\s+or\s+open)\b", lower)
    ):
        boolean_features.append("or_predicate")

    # 6. Proper-name entity scopes (case-insensitive preposition, incl. sentence-initial "From X,").
    proper_name_spans: list[SourceSpan] = []
    pn_re = re.compile(
        r"\b(?:from|for|of|placed\s+by|belonging\s+to|associated\s+with|named|called)\s+"
        r"([A-Z][A-Za-z0-9&.'-]*(?:\s+[A-Z][A-Za-z0-9&.'-]*)+)",
    )
    for pm in pn_re.finditer(text):
        candidate = pm.group(1).strip(" ,.;:!?")
        first_word = candidate.split()[0] if candidate else ""
        if first_word in _NON_PROPER_PREFIXES or candidate.casefold() in {"sales orders", "purchase orders", "production orders"}:
            continue
        proper_name_spans.append(
            SourceSpan(text=candidate, start=pm.start(1), end=pm.start(1) + len(candidate))
        )

    # 7. Unresolved semantic clauses (causal, unmapped synonyms, contraction relative clauses).
    for tag, pat in _UNRESOLVED_CLAUSE_PATTERNS:
        if re.search(pat, lower):
            unresolved_clauses.append(tag)
    # Detect explicit "supplier category" / "<entity> category" mismatch against catalog!
    if re.search(r"\bsupplier\s+categor(?:y|ies)\b", lower):
        unresolved_clauses.append("invalid_grouping_dimension:supplier.category")

    return CoverageRequirement(
        entities=tuple(sorted(entities)),
        operations=tuple(dict.fromkeys(operations)),
        attributes=tuple(dict.fromkeys(attributes)),
        relationships=tuple(dict.fromkeys(relationships)),
        constraints=tuple(dict.fromkeys(constraints)),
        boolean_features=tuple(dict.fromkeys(boolean_features)),
        aggregations=tuple(aggregations),
        group_by_fields=tuple(group_by_fields),
        exclusions=tuple(exclusions),
        date_bounds=date_bounds,
        proper_name_spans=tuple(proper_name_spans),
        negation_spans=tuple(negation_spans),
        unresolved_clauses=tuple(dict.fromkeys(unresolved_clauses)),
        meaningful_empty=False,
    )


def validate_business_query_semantics(
    req: CoverageRequirement,
    query: BusinessQuery,
) -> list[str]:
    """Validate a BusinessQuery IR directly against structured CoverageRequirement.

    Checks aggregations (operator & target field), grouping dimensions,
    entities/relationships, customer/entity filters, negation, AND vs OR logic,
    exclusions, date boundaries, and required outputs.
    """
    missing: list[str] = []
    if not query.operations:
        return ["empty_business_query"]

    query_entities = {op.entity for op in query.operations if op.entity}
    for ent in req.entities:
        # Allow inventory <-> parts alias equivalence when checking presence.
        equiv = {"inventory", "parts"} if ent in {"inventory", "parts"} else {ent}
        if not (query_entities & equiv):
            # Also accept entity reached via traversal step.
            trav_targets = {t.relationship for op in query.operations for t in op.traversal}
            if not (trav_targets & equiv):
                missing.append(f"missing_entity:{ent}")

    for agg in req.aggregations:
        if not any(
            op.aggregate == agg.function
            and (agg.field is None or agg.field in op.attributes or agg.field in op.outputs or agg.field in op.projection)
            for op in query.operations
        ):
            missing.append(f"missing_aggregation:{agg.function}:{agg.field or '*'}")

    for grp in req.group_by_fields:
        if not any(op.group_by == grp for op in query.operations):
            missing.append(f"missing_group_by:{grp}")

    for src, tgt in req.relationships:
        has_edge = (src in query_entities and tgt in query_entities) or any(
            op.entity == src and any(tr.relationship == tgt for tr in op.traversal)
            for op in query.operations
        )
        if not has_edge:
            missing.append(f"missing_relationship:{src}->{tgt}")

    for attr in req.attributes:
        if not any(
            attr in op.attributes or attr in op.outputs or attr in op.projection
            for op in query.operations
        ):
            missing.append(f"missing_attribute:{attr}")

    if req.negation_spans or "negation" in req.boolean_features:
        has_neg = any(
            any(p.negated or p.operator in {"ne", "not_in"} for p in op.filters)
            or (
                op.filter_tree is not None
                and (
                    op.filter_tree.negated
                    or any(p.negated or p.operator in {"ne", "not_in"} for p in _iter_predicates(op.filter_tree))
                )
            )
            for op in query.operations
        )
        if not has_neg:
            missing.append("unrepresented_negation")

    if "or_predicate" in req.boolean_features:
        has_or = any(
            op.filter_tree is not None and op.filter_tree.logic == "or"
            for op in query.operations
        )
        if not has_or:
            missing.append("unrepresented_or_predicate")
    elif "and_logic" in req.boolean_features:
        has_bad_or = any(
            op.filter_tree is not None and op.filter_tree.logic == "or"
            for op in query.operations
        )
        if has_bad_or:
            missing.append("logic_operator_mismatch:expected_and")

    for excl in req.exclusions:
        if excl.kind == "exclude_entity_id":
            found_excl = any(
                any(p.operator == "ne" and str(p.value) == excl.value for p in op.filters)
                or (
                    op.tool_hint is not None
                    and (op.tool_hint.bindings or {}).get("exclude_order_id") == excl.value
                )
                or any(k == "exclude_order_id" and str(v) == excl.value for k, v in op.extra_filters)
                for op in query.operations
            )
            if not found_excl:
                missing.append(f"missing_exclusion:{excl.value}")

    if req.date_bounds:
        expected_sorted = sorted(req.date_bounds)
        found_dates: set[str] = set()
        for op in query.operations:
            if op.date_range:
                for d in op.date_range:
                    if d:
                        found_dates.add(str(d))
            for p in op.filters:
                if re.fullmatch(r"20\d{2}-\d{2}-\d{2}", str(p.value)):
                    found_dates.add(str(p.value))
        if not set(expected_sorted) <= found_dates:
            missing.append("date_boundary_mismatch")

    if req.authorized_customer:
        if query.authorization_scope != "customer_bound" or query.authorized_customer != req.authorized_customer:
            missing.append("missing_customer_authorization")
        elif not _authorization_satisfied(query):
            missing.append("authorization_violation")

    return missing


def _plan_entities(plan) -> set[str]:
    """Return every business entity touched directly or via joins across a Plan."""
    tool_to_entity = {
        "get_customer": "customers",
        "search_customers": "customers",
        "get_part": "parts",
        "search_parts": "parts",
        "check_inventory": "inventory",
        "check_part_availability": "inventory",
        "get_order_status": "sales_orders",
        "get_customer_orders": "sales_orders",
        "get_order_lines": "sales_order_lines",
        "get_delivery_date": "sales_orders",
        "check_order_fulfilment": "sales_orders",
        "check_order_inventory_sufficiency": "sales_orders",
        "get_customer_order_fulfilment": "sales_orders",
        "get_shipment_status": "shipments",
        "get_supplier_details": "suppliers",
        "check_pending_purchase_orders": "purchase_orders",
        "list_production_orders": "production_orders",
        "filter_production_orders": "production_orders",
        "count_production_orders": "production_orders",
        "search_production_orders": "production_orders",
        "order_portfolio": "sales_orders",
    }
    lit_to_entity = {
        "orders": "sales_orders",
        "customers": "customers",
        "suppliers": "suppliers",
        "inventory": "inventory",
        "shipments": "shipments",
        "purchase_orders": "purchase_orders",
        "production_orders": "production_orders",
    }
    fk_arg_to_entity = {
        "customer_code": "customers",
        "supplier_code": "suppliers",
        "warehouse_code": "warehouses",
        "part_code": "parts",
        "order_id": "sales_orders",
        "purchase_order_id": "purchase_orders",
        "production_order_id": "production_orders",
        "shipment_id": "shipments",
    }

    def _where_fk_entities(node: object) -> set[str]:
        found: set[str] = set()
        if not isinstance(node, dict):
            return found
        field = node.get("field")
        if isinstance(field, str) and field in fk_arg_to_entity and node.get("operator") in {"eq", "in"}:
            found.add(fk_arg_to_entity[field])
        for item in node.get("items") or ():
            found.update(_where_fk_entities(item))
        return found

    ents: set[str] = set()
    for t in plan.tasks:
        if t.tool == "resolve_master_name":
            dom = t.arguments.get("domain")
            if dom in lit_to_entity:
                ents.add(lit_to_entity[dom])
            elif dom == "parts":
                ents.add("parts")
        elif t.tool == "resolve_po_party":
            ents.update({"customers", "suppliers", "purchase_orders", "sales_orders"})
        elif t.tool == "query_relational":
            src = t.arguments.get("source_entity")
            if isinstance(src, str):
                ents.add(src)
            for j in t.arguments.get("joins") or ():
                if isinstance(j, dict):
                    if isinstance(j.get("source_entity"), str):
                        ents.add(j["source_entity"])
                    if isinstance(j.get("target_entity"), str):
                        ents.add(j["target_entity"])
            for g in t.arguments.get("group_by") or ():
                if isinstance(g, dict) and isinstance(g.get("field"), str) and g["field"] in fk_arg_to_entity:
                    ents.add(fk_arg_to_entity[g["field"]])
            ents.update(_where_fk_entities(t.arguments.get("where")))
        elif t.tool in {"list_business_records", "aggregate_business_records"}:
            lit = t.arguments.get("entity")
            if lit in lit_to_entity:
                ents.add(lit_to_entity[lit])
            grp = t.arguments.get("group_by")
            if isinstance(grp, str) and grp in fk_arg_to_entity:
                ents.add(fk_arg_to_entity[grp])
            for fk_arg, fk_ent in fk_arg_to_entity.items():
                if t.arguments.get(fk_arg) is not None:
                    ents.add(fk_ent)
        elif t.tool in tool_to_entity:
            ents.add(tool_to_entity[t.tool])
            for fk_arg, fk_ent in fk_arg_to_entity.items():
                if t.arguments.get(fk_arg) is not None:
                    ents.add(fk_ent)
            if t.tool == "check_order_inventory_sufficiency":
                ents.add("inventory")
            if t.tool == "order_portfolio":
                ents.update({"customers", "inventory", "parts"})
    return ents


def _where_has_negation(node: object) -> bool:
    if not isinstance(node, dict):
        return False
    if node.get("negated") is True or node.get("operator") in {"ne", "not_in"}:
        return True
    return any(_where_has_negation(item) for item in (node.get("items") or ()))


def validate_semantic_completeness(
    question: str,
    plan,
    *,
    query: BusinessQuery | None = None,
    authorized_customer: str | None = None,
    requirements: CoverageRequirement | None = None,
) -> list[str]:
    """Verify a compiled/proposed Plan satisfies every extracted semantic obligation.

    Non-circular: uses independent extract_semantic_requirements(question).
    Returns a list of missing/violated coverage codes (empty == semantically complete).
    """
    req = requirements or extract_semantic_requirements(question)
    tools_used = {t.tool for t in plan.tasks}
    plan_ents = _plan_entities(plan)
    missing: list[str] = []

    # An empty requirement contract must NOT automatically pass non-filler input.
    if not req.meaningful_empty and not req.entities and not req.operations and not req.aggregations:
        missing.append("unresolved_semantic_content")

    # Unresolved clauses block silent deterministic execution.
    for clause in req.unresolved_clauses:
        missing.append(f"unresolved_clause:{clause}")

    # Generalized unconsumed-predicate gate for single list_business_records plans:
    # prevent silently dropping relative clauses, cross-entity filters, or
    # unmapped filter descriptors (e.g. M7-003, M7-009, M7-078 class).
    if len(plan.tasks) == 1 and plan.tasks[0].tool == "list_business_records":
        lbr_args = plan.tasks[0].arguments
        lbr_ent = lbr_args.get("entity")
        q_low = question.casefold()
        filter_keys = {
            k for k, v in lbr_args.items()
            if k not in {"entity", "limit", "offset", "sort_by", "sort_quantity_field", "descending"}
            and v is not None
            and v is not False
        }
        # Any relative clause ("that/which/where/whose ...") with no matching filter
        # or cross-entity join must NOT pass through a bare list_business_records.
        if re.search(r"\b(?:that|which|where|whose|who)\s+[a-z]", q_low):
            has_date_or_status_only = bool(
                re.search(r"\b(?:which|that)\s+are\s+(?:open|reserved|partial|partially\s+fulfilled|pending|fulfilled|cancelled|canceled|delayed|in[ -]transit|planned|received|amended)\b", q_low)
                or re.search(r"\bwhose\s+warehouse\s+code\s+equals\b", q_low)
                or (
                    "quantity_value" in filter_keys
                    and re.search(r"\bwhere\s+(?:on[- ]hand|available|reserved)?\s*(?:stock|quantity|qty)?\s*(?:is\s+)?(?:exceeds?|greater|more|less|fewer|above|below|over|under|at\s+least|at\s+most|[<>=])", q_low)
                )
            )
            if not has_date_or_status_only:
                missing.append("unresolved_relative_predicate")
        # Cross-entity shipment/delivery terms on an orders list cannot be dropped.
        if (
            lbr_ent == "orders"
            and re.search(r"\b(?:delayed|in[ -]transit|overdue|tracking|shipment)\b", q_low)
        ):
            missing.append("unresolved_cross_entity_predicate:shipments")
        # Cross-entity inventory/stockout terms on a suppliers/customers list cannot be dropped.
        if (
            lbr_ent in {"suppliers", "customers"}
            and re.search(r"\b(?:on[ -]hand|uncommitted|available|out\s+of\s+stock|stockout|reserved|zero\s+(?:stock|units?|available|uncommitted)|stock|inventory)\b", q_low)
        ):
            missing.append("unresolved_cross_entity_predicate:inventory")
        # Unfiltered inventory list must not silently swallow qualifier predicates.
        if (
            lbr_ent == "inventory"
            and not filter_keys
            and re.search(r"\b(?:where|that|which|zero|empty|spoken\s+for|physically|uncommitted|already|still|yet|without|only)\b", q_low)
        ):
            missing.append("unresolved_unfiltered_predicate:inventory")

    # Entity coverage check (prevents wrong-entity answers and dropped joined entities).
    for ent in req.entities:
        equiv = {"inventory", "parts"} if ent in {"inventory", "parts"} else {ent}
        if not (plan_ents & equiv):
            # Allow customers resolved from sales_orders -> customers via resolve_po_party.
            if ent in {"customers", "suppliers"} and "resolve_po_party" in tools_used:
                continue
            missing.append(f"missing_entity:{ent}")

    # Proper-name spans must be resolved via resolve_master_name (never silently dropped).
    for span in req.proper_name_spans:
        if not any(
            t.tool == "resolve_master_name"
            and span.text.casefold() in str(t.arguments.get("name", "")).casefold()
            for t in plan.tasks
        ):
            missing.append(f"unrepresented_proper_name:{span.text}")

    # Exact aggregation operator + target field verification (catches MAX->MIN swaps & drops!).
    if req.aggregations:
        for agg in req.aggregations:
            # Skip plain count checks when dedicated count/portfolio/total-bearing list tools cover them.
            if agg.function == "count" and agg.field is None and (
                tools_used & {
                    "count_production_orders",
                    "aggregate_business_records",
                    "order_portfolio",
                }
                or (not req.group_by_fields and "list_business_records" in tools_used)
            ):
                continue
            if agg.function == "sum" and agg.field in {"on_hand", "reserved", "available"} and any(
                t.tool == "aggregate_business_records" and t.arguments.get("metric") == agg.field
                for t in plan.tasks
            ):
                continue
            matched = False
            for t in plan.tasks:
                if t.tool == "query_relational":
                    for m_spec in t.arguments.get("metrics") or ():
                        if not isinstance(m_spec, dict):
                            continue
                        m_fn = m_spec.get("function")
                        m_field = m_spec.get("field")
                        fn_ok = m_fn == agg.function or (agg.function == "count" and m_fn == "count_distinct")
                        field_ok = agg.field is None or m_field == agg.field
                        if fn_ok and field_ok:
                            matched = True
                            break
                if matched:
                    break
            if not matched:
                missing.append(f"missing_aggregation:{agg.function}:{agg.field or '*'}")

    op_coverage = {
        "delivery_date": {"get_delivery_date"},
        "order_lines": {"get_order_lines", "check_order_inventory_sufficiency"},
        "inventory_sufficiency": {"check_order_inventory_sufficiency", "check_part_availability"},
        "fulfilment": {"check_order_fulfilment", "get_customer_order_fulfilment", "check_order_inventory_sufficiency"},
        "rank_outstanding_value": {"order_portfolio"},
        "group_aggregate": {"aggregate_business_records", "query_relational"},
        "customer_other_orders": {"get_customer_orders"},
    }
    for op in req.operations:
        allowed = op_coverage.get(op)
        if allowed and not (tools_used & allowed):
            missing.append(f"missing_operation:{op}")

    for constraint in req.constraints:
        if constraint == "rank:outstanding_value":
            if not any(
                t.tool == "order_portfolio" and t.arguments.get("metric") == "outstanding_value"
                for t in plan.tasks
            ):
                missing.append("missing_constraint:rank:outstanding_value")
        elif constraint.startswith("group_by:"):
            field = constraint.split(":", 1)[1]
            if not any(
                (t.tool == "aggregate_business_records" and t.arguments.get("group_by") == field)
                or (
                    t.tool == "query_relational"
                    and any(
                        isinstance(g, dict) and g.get("field") == field
                        for g in (t.arguments.get("group_by") or ())
                    )
                )
                for t in plan.tasks
            ):
                missing.append(f"missing_constraint:{constraint}")

    for excl in req.exclusions:
        if excl.kind == "exclude_entity_id" and not any(
            (t.tool == "get_customer_orders" and t.arguments.get("exclude_order_id") == excl.value)
            or (t.tool == "query_relational" and _where_has_negation(t.arguments.get("where")))
            for t in plan.tasks
        ):
            missing.append(f"missing_exclusion:{excl.value}")

    for feat in req.boolean_features:
        if feat == "negation":
            has_neg = (
                query is not None
                and any(
                    any(p.negated or p.operator in {"ne", "not_in"} for p in op.filters)
                    or (op.filter_tree is not None and op.filter_tree.negated)
                    for op in query.operations
                )
            ) or any(
                t.tool == "query_relational" and _where_has_negation(t.arguments.get("where"))
                for t in plan.tasks
            )
            if not has_neg:
                missing.append("unrepresented_negation")
        elif feat == "or_predicate":
            has_or = (
                query is not None
                and any(
                    op.filter_tree is not None and op.filter_tree.logic == "or"
                    for op in query.operations
                )
            ) or any(
                t.tool == "query_relational"
                and isinstance(t.arguments.get("where"), dict)
                and (
                    t.arguments["where"].get("logic") == "or"
                    or t.arguments["where"].get("operator") == "in"
                )
                for t in plan.tasks
            )
            if not has_or:
                missing.append("unrepresented_or_predicate")

    # Per-order foreach coverage when a customer collection feeds per-order assessments
    if (
        not any(t.tool == "query_relational" for t in plan.tasks)
        and ("customers", "sales_orders") in req.relationships
        and any(t.tool == "get_customer_orders" for t in plan.tasks)
    ):
        for per_order_op, allowed in (
            ("inventory_sufficiency", {"check_order_inventory_sufficiency"}),
            ("delivery_date", {"get_delivery_date"}),
            ("fulfilment", {"check_order_fulfilment"}),
            ("order_lines", {"get_order_lines"}),
        ):
            if per_order_op in req.operations and not any(
                t.tool in allowed and t.foreach is not None for t in plan.tasks
            ):
                missing.append(f"missing_foreach:{per_order_op}")

    # Independent fail-closed authorization check
    if authorized_customer:
        if query is not None and query.authorization_scope == "customer_bound":
            if not _authorization_satisfied(query):
                missing.append("authorization_violation")
        else:
            for t in plan.tasks:
                if t.tool == "query_relational":
                    if (
                        t.arguments.get("authorization_scope") != "customer_bound"
                        or t.arguments.get("authorized_customer") != authorized_customer
                    ):
                        missing.append("authorization_violation")
                elif (
                    t.tool in {"get_customer_orders", "get_customer_order_fulfilment", "get_customer"}
                    and t.arguments.get("customer_code") != authorized_customer
                    and not t.dependencies
                ):
                    missing.append("authorization_violation")

    return list(dict.fromkeys(missing))
