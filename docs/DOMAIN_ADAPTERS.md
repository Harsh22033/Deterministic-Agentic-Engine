# Domain Adapters and Portability

Deterministic Agentic Engine separates a minimal domain-independent execution core (`engine_core/`) from domain-specific adapters.

## `DomainAdapter` Contract (`engine_core/adapter.py`)

Immutable dataclasses with zero global mutable state:
- `EntitySpec` — SQLAlchemy model, primary key, typed `FieldSpec` map, aliases, customer scoping, pagination limits.
- `RelationshipSpec` — source/target entities, join column pairs, cardinality.
- `LifecyclePolicy` — allowed, active, and terminal status sets.
- `AuthorizationPolicy` — default scope, tenant-scoped entities, tenant column mapping.
- `ToolSpec` — validated Pydantic input model, handler, permission, write flag.
- `ResponseMeta` — display labels.

## Demonstrated Reference Domains

| Domain | Package | `engine_core` Reuse | Scope |
|---|---|---|---|
| **Industrial operations** (primary) | `industrial/` | `industrial/core_adapter.py` bridges `RELATIONAL_CATALOG` (12 entities, 37 directed FK edges) so `shortest_join_path()` reuses `engine_core` directed BFS (`144/144` parity). | Full deterministic NL interpretation, dynamic planner fallback, Hamilton transactions, simulated email inquiries, and dashboard. |
| **Library management** (portability proof) | `reference_domains/library/` | Reuses `engine_core/` unchanged with zero modifications to `engine_core/` or `industrial/`. | Isolated 5-table SQLite schema demonstrating lookup, filtering, aggregation, grouping, ranking, date ranges, `EXISTS`/`NOT EXISTS`, DAG `$ref` exclusion, tenant `OR`-bypass defense, and sensitive-field denial. |

## AST-Enforced Boundaries

`tests/test_phase11_m6_portability.py` verifies via AST parsing that:
- `engine_core/` imports zero `industrial.*` or `reference_domains.*` modules.
- `reference_domains/library/` imports zero `industrial.*` modules.
- `industrial/approval.py` and `industrial/planning/graph.py` import zero domain modules.

Remaining coupling inside `industrial/` and future migration scope are documented in [TECHNICAL_NOTES.md](TECHNICAL_NOTES.md).
