# Domain Adapters and Portability

This release separates a small, domain-independent execution core (`engine_core/`, 863 LOC) from domain-specific adapters. It demonstrates **limited structured-execution portability** — not universal domain independence or automatic cross-domain natural-language understanding.

## `DomainAdapter` Contract (`engine_core/adapter.py`)

Immutable dataclasses with zero global mutable state:
- `EntitySpec` (SQLAlchemy model, primary key, typed `FieldSpec` map, aliases, customer scoping, pagination caps)
- `RelationshipSpec` (source/target tables, join field pairs, cardinality)
- `LifecyclePolicy` (allowed, active, and terminal status sets)
- `AuthorizationPolicy` (default scope, tenant-scoped entities, tenant column mapping)
- `ToolSpec` (Pydantic input model, handler, permission, write flag)
- `ResponseMeta` (display labels)

## Reference Domains

| Domain | Package | LOC | `engine_core` Reuse | NL Interpretation |
|---|---|---:|---|---|
| **Industrial operations** (primary) | `industrial/` | ~16k | `industrial/core_adapter.py` bridges `RELATIONAL_CATALOG` (12 entities, 37 directed edges) so `relational_query.shortest_join_path()` reuses `engine_core` BFS (`directed=True`, 144/144 parity). | Full deterministic router (`industrial/routing.py`, 2,583 LOC, 254 regex calls) + local Qwen fallback. |
| **Library management** (portability proof) | `reference_domains/library/` | 314 | Reuses `engine_core` unchanged (0 modifications to `engine_core/` or `industrial/`). Executes 7 SQL scenarios + `EXISTS`/`NOT EXISTS` + DAG `$ref` + tenant `OR`-bypass defense + sensitive-field block. | Intentionally **not** implemented (structured IR & DAG proof only). |

## AST-Enforced Dependency Boundaries

`tests/test_phase11_m6_portability.py` verifies via AST parsing that:
- `engine_core/` imports zero `industrial.*` or `reference_domains.*` modules.
- `reference_domains/library/` imports zero `industrial.*` modules.
- `industrial/approval.py` and `industrial/planning/graph.py` import zero domain modules.

## What Remains Coupled

Production scheduling (`industrial/planning/execution.py`), DB-backed tool dispatch/idempotency (`industrial/registry.py`), `industrial/business_query.py`, `industrial/relational_query.py`'s SQL compiler, and `industrial/routing.py` remain coupled to `industrial/`. Migrating them incrementally onto `engine_core/` is future work.
