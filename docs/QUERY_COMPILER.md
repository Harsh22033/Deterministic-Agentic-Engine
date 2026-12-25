# Schema-Aware Query Compiler

Deterministic Agentic Engine uses two parameterized SQLAlchemy compilers with explicit entity, column, and relationship allowlists. Neither accepts unrestricted LLM-generated SQL.

- **Primary domain compiler:** `industrial/relational_query.py` (12 authorized business entities, 37 directed FK relationships).
- **Domain-independent compiler:** `engine_core/relational.py` (executes against any injected `DomainAdapter`).

## Shared Join-Path Resolution

`industrial/relational_query.py:shortest_join_path()` delegates to `engine_core.relational.shortest_join_path(..., directed=True)` via `industrial/core_adapter.py`, matching the directed FK join graph across all 144 `(source, target)` entity pairs.

## Supported Relational Capabilities

- Single- and multi-table `INNER` / `LEFT` joins over allowlisted FK relationships.
- Nested boolean predicates (`AND`, `OR`, `NOT`, max depth `4`): `eq`, `ne`, `in`, `not_in`, `lt`, `lte`, `gt`, `gte`, `between`, `is_null`, `not_null`, `ilike`.
- Multiple simultaneous aggregations in a single SQL `SELECT` (`COUNT`, `COUNT DISTINCT`, `SUM`, `AVG`, `MIN`, `MAX`), preserving exact `(function, field)` pairings.
- `GROUP BY`, `HAVING`, `ORDER BY`, `LIMIT`, and `OFFSET`.
- `EXISTS` / `NOT EXISTS` anti-joins (implemented in `engine_core/relational.py`).

## Compilation Guarantees

- **Bound parameters only:** Zero string interpolation of user input into SQL.
- **Independent tenant scoping:** Customer/tenant predicates are appended at top-level `AND` scope so user `OR`/`NOT` predicates cannot bypass them.
- **Sensitive-field blocking:** Columns flagged `FieldSpec.sensitive=True` are rejected for projection and filtering.
- **Duplicate-safe counting:** `COUNT(DISTINCT ...)` prevents fan-out inflation across one-to-many joins.
- **Fail-closed schema validation:** Undefined entity qualifiers (e.g., `"supplier category"`) are rejected rather than mapped speculatively.
