"""Domain-independent semantic requirement contract and relational validator."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal

from .relational import RelationalQuery, RelPredicate, RelPredicateGroup


@dataclass(frozen=True)
class SourceSpan:
    text: str
    start: int
    end: int


@dataclass(frozen=True)
class AggregationReq:
    function: Literal["count", "count_distinct", "sum", "avg", "min", "max"]
    field: str | None = None
    span: SourceSpan | None = None


@dataclass(frozen=True)
class ExclusionReq:
    entity: str
    field: str
    value: object
    span: SourceSpan | None = None


@dataclass(frozen=True)
class SemanticContract:
    """Domain-independent obligations a compiled RelationalQuery must preserve."""

    entities: tuple[str, ...] = ()
    aggregations: tuple[AggregationReq, ...] = ()
    group_by: tuple[tuple[str, str], ...] = ()  # (entity, field)
    exclusions: tuple[ExclusionReq, ...] = ()
    require_negation: bool = False
    require_or_logic: bool = False
    require_not_exists: bool = False
    date_bounds: tuple[object, object] | None = None
    required_select: tuple[tuple[str, str], ...] = ()
    authorized_tenant: str | None = None
    unresolved_clauses: tuple[str, ...] = ()
    extra: dict[str, str] = field(default_factory=dict)


def _iter_preds(node: RelPredicate | RelPredicateGroup | None):
    if node is None:
        return
    if isinstance(node, RelPredicate):
        yield node
        return
    for child in node.items:
        yield from _iter_preds(child)


def _has_neg(node: RelPredicate | RelPredicateGroup | None) -> bool:
    if node is None:
        return False
    if isinstance(node, RelPredicate):
        return node.negated or node.operator in {"ne", "not_in"}
    if node.negated:
        return True
    return any(_has_neg(child) for child in node.items)


def _has_or(node: RelPredicate | RelPredicateGroup | None) -> bool:
    if node is None or isinstance(node, RelPredicate):
        return False
    return node.logic == "or" or any(_has_or(child) for child in node.items)


def validate_relational_semantics(
    contract: SemanticContract,
    query: RelationalQuery,
) -> list[str]:
    """Return a list of violated semantic obligations (empty == valid)."""
    missing: list[str] = []
    for clause in contract.unresolved_clauses:
        missing.append(f"unresolved_clause:{clause}")

    q_entities = {query.source_entity} | {j.target_entity for j in query.joins} | {e.child_entity for e in query.exists_filters}
    for ent in contract.entities:
        if ent not in q_entities:
            missing.append(f"missing_entity:{ent}")

    for agg in contract.aggregations:
        if not any(
            m.function == agg.function and (agg.field is None or m.field == agg.field)
            for m in query.metrics
        ):
            missing.append(f"missing_aggregation:{agg.function}:{agg.field or '*'}")

    q_groups = {(g.entity, g.field) for g in query.group_by}
    for grp in contract.group_by:
        if grp not in q_groups:
            missing.append(f"missing_group_by:{grp[0]}.{grp[1]}")

    q_selects = {(s.entity, s.field) for s in query.select}
    for sel in contract.required_select:
        if sel not in q_selects:
            missing.append(f"missing_select:{sel[0]}.{sel[1]}")

    all_preds = list(_iter_preds(query.where))
    for excl in contract.exclusions:
        if not any(
            p.entity == excl.entity
            and p.field == excl.field
            and p.operator == "ne"
            and p.value == excl.value
            for p in all_preds
        ):
            missing.append(f"missing_exclusion:{excl.entity}.{excl.field}!={excl.value}")

    if contract.require_negation and not (
        _has_neg(query.where) or any(not ef.negated for ef in query.exists_filters)
    ):
        missing.append("missing_negation")

    if contract.require_or_logic and not _has_or(query.where):
        missing.append("missing_or_logic")

    if contract.require_not_exists and not any(not ef.negated for ef in query.exists_filters):
        missing.append("missing_not_exists")

    if contract.date_bounds is not None:
        lo, hi = contract.date_bounds
        if not any(p.operator == "between" and list(p.value or ()) == [lo, hi] for p in all_preds):
            missing.append("date_boundary_mismatch")

    if contract.authorized_tenant is not None and (
        query.authorization_scope != "tenant_bound" or query.authorized_tenant != contract.authorized_tenant
    ):
        missing.append("missing_tenant_authorization")

    return missing
