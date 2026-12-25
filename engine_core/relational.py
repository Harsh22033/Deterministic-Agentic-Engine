"""Domain-independent parameterized SQLAlchemy query compiler & executor.

Compiles typed ``RelationalQuery`` IR strictly against an injected ``DomainAdapter``.
Zero hardcoded table/column names, zero raw SQL strings, zero global state.
"""

from __future__ import annotations

from collections import deque
from decimal import Decimal
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import and_, asc, desc, exists, func, not_, or_, select
from sqlalchemy.orm import Session

from .adapter import DomainAdapter, RelationshipSpec

NUMERIC_TYPES = frozenset({"integer", "decimal"})
MAX_DEPTH = 4
MAX_JOINS = 4
MAX_METRICS = 8
MAX_LIMIT = 200

Operator = Literal[
    "eq",
    "ne",
    "in",
    "not_in",
    "lt",
    "lte",
    "gt",
    "gte",
    "between",
    "is_null",
    "not_null",
    "ilike",
]
AggFunc = Literal["count", "count_distinct", "sum", "avg", "min", "max"]


class _Strict(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class RelFieldRef(_Strict):
    entity: str
    field: str
    alias: str | None = None


class RelPredicate(_Strict):
    entity: str
    field: str
    operator: Operator
    value: Any = None
    negated: bool = False


class RelPredicateGroup(_Strict):
    logic: Literal["and", "or"] = "and"
    items: tuple[RelPredicate | RelPredicateGroup, ...] = ()
    negated: bool = False


RelPredicateGroup.model_rebuild()


class RelJoin(_Strict):
    source_entity: str
    target_entity: str
    join_type: Literal["inner", "left"] = "inner"


class RelNotExists(_Strict):
    """Anti-join predicate: parent row must have NO matching child row."""

    child_entity: str
    where: RelPredicate | RelPredicateGroup | None = None
    negated: bool = False  # False => NOT EXISTS; True => EXISTS


class RelMetric(_Strict):
    function: AggFunc
    entity: str
    field: str | None = None
    alias: str


class RelHaving(_Strict):
    metric_alias: str
    operator: Literal["eq", "ne", "lt", "lte", "gt", "gte"]
    value: int | float | Decimal


class RelOrderBy(_Strict):
    target: str
    descending: bool = False


class RelationalQuery(_Strict):
    source_entity: str
    joins: tuple[RelJoin, ...] = Field(default=(), max_length=MAX_JOINS)
    select: tuple[RelFieldRef, ...] = ()
    metrics: tuple[RelMetric, ...] = Field(default=(), max_length=MAX_METRICS)
    where: RelPredicate | RelPredicateGroup | None = None
    exists_filters: tuple[RelNotExists, ...] = ()
    group_by: tuple[RelFieldRef, ...] = ()
    having: tuple[RelHaving, ...] = ()
    order_by: tuple[RelOrderBy, ...] = ()
    distinct: bool = False
    limit: int = Field(default=50, ge=1, le=MAX_LIMIT)
    offset: int = Field(default=0, ge=0)
    authorization_scope: Literal["internal", "tenant_bound"] = "internal"
    authorized_tenant: str | None = None

    @model_validator(mode="after")
    def _validate_structure(self):
        aliases = {m.alias for m in self.metrics}
        for h in self.having:
            if h.metric_alias not in aliases:
                raise ValueError(f"having references unknown metric alias: {h.metric_alias}")
        return self


def shortest_join_path(
    adapter: DomainAdapter,
    source: str,
    target: str,
    *,
    max_hops: int = 3,
    join_type: Literal["inner", "left"] = "inner",
    directed: bool = False,
) -> tuple[RelJoin, ...]:
    """BFS over ``adapter.relationships`` returning validated join steps."""
    if source == target:
        return ()
    adj: dict[str, list[str]] = {}
    for rel in adapter.relationships:
        adj.setdefault(rel.source, []).append(rel.target)
        if not directed:
            adj.setdefault(rel.target, []).append(rel.source)
    queue: deque[tuple[str, list[RelJoin]]] = deque([(source, [])])
    seen = {source}
    while queue:
        cur, path = queue.popleft()
        if len(path) >= max_hops:
            continue
        for nxt in adj.get(cur, ()):
            if nxt in seen:
                continue
            step = RelJoin(source_entity=cur, target_entity=nxt, join_type=join_type)
            new_path = [*path, step]
            if nxt == target:
                return tuple(new_path)
            seen.add(nxt)
            queue.append((nxt, new_path))
    return ()


def _find_rel(adapter: DomainAdapter, src: str, tgt: str) -> tuple[RelationshipSpec, bool]:
    for rel in adapter.relationships:
        if rel.source == src and rel.target == tgt:
            return rel, False
        if rel.source == tgt and rel.target == src:
            return rel, True
    raise ValueError(f"unauthorized or undefined relationship: {src} -> {tgt}")


def _col(adapter: DomainAdapter, entity: str, field: str):
    spec = adapter.entities.get(entity)
    if spec is None:
        raise ValueError(f"unknown entity: {entity}")
    fspec = spec.fields.get(field)
    if fspec is None or fspec.sensitive:
        raise ValueError(f"unauthorized or unknown field: {entity}.{field}")
    return getattr(spec.model, field), fspec


def _compile_pred(
    adapter: DomainAdapter,
    node: RelPredicate | RelPredicateGroup,
    depth: int = 0,
):
    if depth > MAX_DEPTH:
        raise ValueError("predicate nesting exceeds maximum depth")
    if isinstance(node, RelPredicateGroup):
        if not node.items:
            raise ValueError("empty predicate group")
        parts = [_compile_pred(adapter, item, depth + 1) for item in node.items]
        expr = and_(*parts) if node.logic == "and" else or_(*parts)
        return not_(expr) if node.negated else expr

    col, fspec = _col(adapter, node.entity, node.field)
    if not fspec.filterable:
        raise ValueError(f"field not filterable: {node.entity}.{node.field}")
    op = node.operator
    val = node.value
    if op == "eq":
        expr = col == val
    elif op == "ne":
        expr = col != val
    elif op == "in":
        if not isinstance(val, (list, tuple, set)) or not val:
            raise ValueError("operator 'in' requires non-empty sequence")
        expr = col.in_(list(val))
    elif op == "not_in":
        if not isinstance(val, (list, tuple, set)) or not val:
            raise ValueError("operator 'not_in' requires non-empty sequence")
        expr = col.notin_(list(val))
    elif op == "lt":
        expr = col < val
    elif op == "lte":
        expr = col <= val
    elif op == "gt":
        expr = col > val
    elif op == "gte":
        expr = col >= val
    elif op == "between":
        if not isinstance(val, (list, tuple)) or len(val) != 2:
            raise ValueError("operator 'between' requires [low, high]")
        expr = col.between(val[0], val[1])
    elif op == "is_null":
        expr = col.is_(None)
    elif op == "not_null":
        expr = col.is_not(None)
    elif op == "ilike":
        if not isinstance(val, str):
            raise ValueError("operator 'ilike' requires string pattern")
        expr = col.ilike(val)
    else:
        raise ValueError(f"unsupported operator: {op}")
    return not_(expr) if node.negated else expr


def _compile_metric(adapter: DomainAdapter, m: RelMetric):
    if m.function == "count" and m.field is None:
        return func.count().label(m.alias)
    if m.field is None:
        raise ValueError(f"metric {m.function} requires field")
    col, fspec = _col(adapter, m.entity, m.field)
    if m.function == "count":
        return func.count(col).label(m.alias)
    if m.function == "count_distinct":
        return func.count(func.distinct(col)).label(m.alias)
    if m.function in {"sum", "avg"} and fspec.dtype not in NUMERIC_TYPES:
        raise ValueError(f"metric {m.function} requires numeric field: {m.entity}.{m.field}")
    fn = {"sum": func.sum, "avg": func.avg, "min": func.min, "max": func.max}[m.function]
    return fn(col).label(m.alias)


def compile_relational_query(
    adapter: DomainAdapter,
    q: RelationalQuery,
    *,
    authorized_tenant: str | None = None,
):
    """Compile ``RelationalQuery`` into a parameterized SQLAlchemy SELECT + column names."""
    if q.source_entity not in adapter.entities:
        raise ValueError(f"unknown source entity: {q.source_entity}")
    src_spec = adapter.entities[q.source_entity]
    if q.limit > src_spec.max_limit:
        raise ValueError(f"limit {q.limit} exceeds entity max_limit {src_spec.max_limit}")

    active_entities = [q.source_entity]
    join_specs: list[tuple[Any, Any, bool]] = []
    for j in q.joins:
        if j.source_entity not in active_entities:
            raise ValueError(f"join source not active: {j.source_entity}")
        rel, reversed_dir = _find_rel(adapter, j.source_entity, j.target_entity)
        tgt_spec = adapter.entities[j.target_entity]
        src_cols = rel.target_fields if reversed_dir else rel.source_fields
        tgt_cols = rel.source_fields if reversed_dir else rel.target_fields
        conds = [
            getattr(adapter.entities[j.source_entity].model, sc) == getattr(tgt_spec.model, tc)
            for sc, tc in zip(src_cols, tgt_cols, strict=True)
        ]
        join_specs.append((tgt_spec.model, and_(*conds), j.join_type == "left"))
        if j.target_entity not in active_entities:
            active_entities.append(j.target_entity)

    select_exprs = []
    col_names: list[str] = []
    expr_by_alias: dict[str, Any] = {}

    sel_refs = q.select or (
        tuple(RelFieldRef(entity=q.source_entity, field=f) for f in (src_spec.default_select or src_spec.primary_key))
        if not q.metrics
        else ()
    )
    for ref in sel_refs:
        if ref.entity not in active_entities:
            raise ValueError(f"selected entity not joined: {ref.entity}")
        col, _ = _col(adapter, ref.entity, ref.field)
        alias = ref.alias or ref.field
        labeled = col.label(alias)
        select_exprs.append(labeled)
        col_names.append(alias)
        expr_by_alias[alias] = col

    metric_exprs: dict[str, Any] = {}
    for met in q.metrics:
        if met.entity not in active_entities:
            raise ValueError(f"metric entity not joined: {met.entity}")
        me = _compile_metric(adapter, met)
        select_exprs.append(me)
        col_names.append(met.alias)
        metric_exprs[met.alias] = me
        expr_by_alias[met.alias] = me

    if not select_exprs:
        raise ValueError("query selects no columns or metrics")

    stmt = select(*select_exprs).select_from(src_spec.model)
    for tgt_model, on_clause, is_left in join_specs:
        stmt = stmt.join(tgt_model, on_clause, isouter=is_left)

    where_clauses = []
    if q.where is not None:
        where_clauses.append(_compile_pred(adapter, q.where))

    for ef in q.exists_filters:
        rel, reversed_dir = _find_rel(adapter, q.source_entity, ef.child_entity)
        child_spec = adapter.entities[ef.child_entity]
        src_cols = rel.target_fields if reversed_dir else rel.source_fields
        tgt_cols = rel.source_fields if reversed_dir else rel.target_fields
        corr = [
            getattr(src_spec.model, sc) == getattr(child_spec.model, tc)
            for sc, tc in zip(src_cols, tgt_cols, strict=True)
        ]
        if ef.where is not None:
            corr.append(_compile_pred(adapter, ef.where))
        sub = select(1).select_from(child_spec.model).where(and_(*corr))
        ex = exists(sub)
        where_clauses.append(ex if ef.negated else not_(ex))

    # Mandatory independent tenant/customer authorization (cannot be overridden by OR/NOT).
    tenant = authorized_tenant or (q.authorized_tenant if q.authorization_scope == "tenant_bound" else None)
    if tenant is not None:
        scoped_any = False
        for ent_name in active_entities:
            t_field = adapter.authorization.tenant_field_by_entity.get(ent_name)
            if t_field and ent_name in adapter.authorization.tenant_scoped_entities:
                t_col, _ = _col(adapter, ent_name, t_field)
                where_clauses.append(t_col == tenant)
                scoped_any = True
        if not scoped_any and adapter.authorization.tenant_scoped_entities:
            raise ValueError("tenant_bound query touches no tenant-scoped entity")

    if where_clauses:
        stmt = stmt.where(and_(*where_clauses))

    if q.distinct:
        stmt = stmt.distinct()

    if q.group_by:
        grp_exprs = []
        for g in q.group_by:
            if g.entity not in active_entities:
                raise ValueError(f"group_by entity not joined: {g.entity}")
            col, _ = _col(adapter, g.entity, g.field)
            grp_exprs.append(col)
        stmt = stmt.group_by(*grp_exprs)

    if q.having:
        hav_clauses = []
        for h in q.having:
            m_raw = metric_exprs[h.metric_alias].element
            op_map = {
                "eq": m_raw == h.value,
                "ne": m_raw != h.value,
                "lt": m_raw < h.value,
                "lte": m_raw <= h.value,
                "gt": m_raw > h.value,
                "gte": m_raw >= h.value,
            }
            hav_clauses.append(op_map[h.operator])
        stmt = stmt.having(and_(*hav_clauses))

    for ob in q.order_by:
        if ob.target not in expr_by_alias:
            raise ValueError(f"order_by references unknown target: {ob.target}")
        target_expr = expr_by_alias[ob.target]
        if ob.target in metric_exprs:
            target_expr = metric_exprs[ob.target].element
        stmt = stmt.order_by(desc(target_expr) if ob.descending else asc(target_expr))

    return stmt, col_names


def execute_relational_query(
    session: Session,
    adapter: DomainAdapter,
    q: RelationalQuery,
    *,
    authorized_tenant: str | None = None,
) -> dict[str, Any]:
    """Execute a validated read-only query against ``session`` with bounded pagination."""
    base_stmt, col_names = compile_relational_query(adapter, q, authorized_tenant=authorized_tenant)
    total = int(session.execute(select(func.count()).select_from(base_stmt.order_by(None).subquery())).scalar() or 0)
    paged = base_stmt.limit(q.limit).offset(q.offset)
    rows = [dict(r) for r in session.execute(paged).mappings().all()]
    return {
        "source_entity": q.source_entity,
        "columns": col_names,
        "rows": rows,
        "total": total,
        "limit": q.limit,
        "offset": q.offset,
        "distinct": q.distinct,
    }
