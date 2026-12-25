# Schema-Aware Query Compiler

The project exposes two parameterized SQLAlchemy compilers — neither accepts unrestricted LLM-generated SQL:

1. **Primary industrial compiler:** `industrial/relational_query.py` (uses `RELATIONAL_CATALOG`, 12 authorized business entities and 37 directed FK relationships).
2. **Domain-independent core compiler:** `engine_core/relational.py` (compiles any injected `DomainAdapter`, supporting `EXISTS`/`NOT EXISTS` anti-joins and mandatory tenant scoping).

## Shared Join-Path Resolution (M6.1)

`industrial/relational_query.py:shortest_join_path()` delegates to `engine_core.relational.shortest_join_path(build_industrial_adapter(), source, target, max_hops=4, directed=True)`. All 144 `(source, target)` entity pairs match the original directed BFS behavior identically.

## Supported Operations

- Single-table and multi-table `INNER` / `LEFT` joins over allowlisted FK relationships only.
- Nested boolean predicates (`AND`, `OR`, `NOT`, max depth 4): `eq`, `ne`, `in`, `not_in`, `lt`, `lte`, `gt`, `gte`, `between`, `is_null`, `not_null`, `ilike`.
- Multiple simultaneous aggregations in one SQL `SELECT` (`COUNT`, `COUNT DISTINCT`, `SUM`, `AVG`, `MIN`, `MAX`), preserving each `(function, field)` pair.
- `GROUP BY`, `HAVING` (including single-entity grouped counts such as `"Count production orders by status having more than 20"`), `ORDER BY`, `LIMIT`, and `OFFSET`.
- `EXISTS` / `NOT EXISTS` subqueries in `engine_core/relational.py`.
- Mandatory customer/tenant scoping appended as an independent top-level `AND` predicate (cannot be bypassed by user `OR` or `NOT`).
- Sensitive column denial (`FieldSpec.sensitive=True` raises `ValueError`).

## Safety & Correctness Guarantees

- Zero string interpolation of user values into SQL; all literals are bound parameters via SQLAlchemy.
- Explicit allowlists exclude internal execution, audit, and infrastructure tables.
- Duplicate-safe `COUNT(DISTINCT ...)` prevents fan-out inflation on one-to-many joins.
- Invalid entity qualifiers (e.g., `"supplier category"`) fail closed rather than inventing cross-table mappings.
