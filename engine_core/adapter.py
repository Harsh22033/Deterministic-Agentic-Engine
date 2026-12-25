"""Minimal typed domain adapter contract (no global mutable state)."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Literal

FieldType = Literal["string", "integer", "decimal", "boolean", "date", "datetime"]
Cardinality = Literal["one_to_one", "one_to_many", "many_to_one"]


@dataclass(frozen=True)
class FieldSpec:
    name: str
    dtype: FieldType
    nullable: bool = False
    filterable: bool = True
    aggregatable: bool = False
    sortable: bool = True
    sensitive: bool = False


@dataclass(frozen=True)
class EntitySpec:
    name: str
    model: Any  # SQLAlchemy declarative model class
    primary_key: tuple[str, ...]
    fields: dict[str, FieldSpec]
    aliases: tuple[str, ...] = ()
    default_select: tuple[str, ...] = ()
    customer_scoped: bool = False
    customer_field: str | None = None
    default_limit: int = 50
    max_limit: int = 200


@dataclass(frozen=True)
class RelationshipSpec:
    source: str
    target: str
    source_fields: tuple[str, ...]
    target_fields: tuple[str, ...]
    cardinality: Cardinality
    alias: str = ""


@dataclass(frozen=True)
class ToolSpec:
    name: str
    input_model: type[Any]
    handler: Callable[[Any, Any], Any]  # (session, validated_input) -> result
    description: str
    write: bool = False
    permission: str = "read"
    entity: str | None = None


@dataclass(frozen=True)
class LifecyclePolicy:
    entity: str
    status_field: str
    statuses: frozenset[str]
    active_statuses: frozenset[str] = frozenset()
    terminal_statuses: frozenset[str] = frozenset()


@dataclass(frozen=True)
class AuthorizationPolicy:
    """Explicit fail-closed authorization policy for a domain adapter."""

    default_scope: Literal["internal", "tenant_bound"] = "internal"
    tenant_scoped_entities: frozenset[str] = frozenset()
    tenant_field_by_entity: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class ResponseMeta:
    entity_labels: dict[str, str] = field(default_factory=dict)
    field_labels: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class DomainAdapter:
    """Self-contained, immutable descriptor binding a domain schema to engine_core."""

    domain_name: str
    entities: dict[str, EntitySpec]
    relationships: tuple[RelationshipSpec, ...]
    lifecycles: dict[str, LifecyclePolicy] = field(default_factory=dict)
    vocabulary: dict[str, tuple[str, ...]] = field(default_factory=dict)
    authorization: AuthorizationPolicy = field(default_factory=AuthorizationPolicy)
    response_meta: ResponseMeta = field(default_factory=ResponseMeta)
    tools: tuple[ToolSpec, ...] = ()

    def resolve_entity(self, name_or_alias: str) -> str | None:
        key = name_or_alias.strip().casefold()
        if key in self.entities:
            return key
        for ent_name, spec in self.entities.items():
            if key in {a.casefold() for a in spec.aliases}:
                return ent_name
        return None
