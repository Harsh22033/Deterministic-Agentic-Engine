"""Minimal adapter exposing industrial RELATIONAL_CATALOG as an engine_core DomainAdapter.

Shared-core integration (Phase 11 M6.1): enables industrial relational join-path
resolution to reuse ``engine_core.relational.shortest_join_path`` with exact
behavioral parity and zero changes to industrial models, routing, or Hamilton workflows.
"""

from __future__ import annotations

from functools import lru_cache

from engine_core.adapter import (
    AuthorizationPolicy,
    DomainAdapter,
    EntitySpec,
    FieldSpec,
    RelationshipSpec,
)

_ALLOWED_DTYPES = frozenset({"string", "integer", "decimal", "boolean", "date", "datetime"})


def _map_dtype(raw: str):
    return raw if raw in _ALLOWED_DTYPES else "string"


@lru_cache(maxsize=1)
def build_industrial_adapter() -> DomainAdapter:
    """Build an immutable ``DomainAdapter`` from ``industrial.relational_query.RELATIONAL_CATALOG``."""
    from industrial.relational_query import RELATIONAL_CATALOG

    entities = {
        name: EntitySpec(
            name=name,
            model=spec.model,
            primary_key=spec.primary_key,
            fields={col: FieldSpec(col, _map_dtype(dt)) for col, dt in spec.columns.items()},
            customer_scoped=spec.customer_key is not None,
            customer_field=spec.customer_key,
        )
        for name, spec in RELATIONAL_CATALOG.items()
    }
    relationships = tuple(
        RelationshipSpec(
            source=name,
            target=rel.target,
            source_fields=tuple(p[0] for p in rel.join_pairs),
            target_fields=tuple(p[1] for p in rel.join_pairs),
            cardinality=rel.cardinality,
        )
        for name, spec in RELATIONAL_CATALOG.items()
        for rel in spec.relationships
    )
    tenant_fields = {
        name: spec.customer_key
        for name, spec in RELATIONAL_CATALOG.items()
        if spec.customer_key is not None
    }
    return DomainAdapter(
        domain_name="industrial",
        entities=entities,
        relationships=relationships,
        authorization=AuthorizationPolicy(
            default_scope="internal",
            tenant_scoped_entities=frozenset(tenant_fields),
            tenant_field_by_entity=tenant_fields,
        ),
    )
