# Technical Notes and Implementation Debt

This document consolidates detailed implementation-level constraints, known defects, coupling measurements, and verification status to keep the main architectural documentation focused.

## 1. Internal Coupling Baseline (`industrial/`)

AST inspection across the 39 modules under `industrial/` recorded:

- **`industrial/routing.py`:** **2,583 LOC** and **254 regex calls** (the primary domain-specific interpretation hotspot).
- **`industrial/named_reads.py`:** **453 LOC** and **37 regex calls**.
- **Circular import cycles:** **16 cycles** (DFS up to depth 6) centered on `business_query`, `domain_catalog`, `named_reads`, `planning.plan`, `relational_query`, and `routing`.
- **Shared-core integration scope:** `engine_core/` (863 LOC) has zero circular dependencies and zero domain imports. Currently, `industrial/relational_query.py:shortest_join_path()` reuses `engine_core`'s directed BFS via `industrial/core_adapter.py`. Production scheduling (`industrial/planning/execution.py`), DB-backed tool dispatch/idempotency (`industrial/registry.py`), `industrial/business_query.py`, and the SQL compiler inside `industrial/relational_query.py` remain separate inside `industrial/`.

## 2. Semantic Interpretation & Coverage Constraints

- **Offline deterministic vs hybrid scope:** Requests outside the supported deterministic query scope are routed to the local LLM fallback or returned for clarification. Detailed offline adversarial results (including factual coverage with the local planner unavailable) are consolidated in [EVALUATION.md](EVALUATION.md).
- **Multi-warehouse read semantics:** Several legacy inventory helpers still default to `WH-01`, causing unnecessary refusals when requests ask about multiple warehouses (`11` cases in M7).
- **Read-only residual predicates:** Post-fix M7 achieved `0` silent incorrect successes by failing closed on unconsumed relative/cross-entity predicates; expanding deterministic relational coverage without brittle regex growth remains future work.
- **Library adapter scope:** `reference_domains/library/` (314 LOC) exercises structured IR, DAG `$ref` execution, `EXISTS`/`NOT EXISTS`, semantic validation, and authorization boundaries directly; it does not implement a natural-language parser.

## 3. Authentication, Email, and Operational Scope

- **Default single-operator auth:** One `OPERATOR_API_KEY` maps to one `OPERATOR_ACTOR_ID` unless `OPERATOR_SECONDARY_API_KEY` and `OPERATOR_SECONDARY_ACTOR_ID` are explicitly configured. Enterprise identity (OIDC/SSO, fine-grained RBAC) is future work.
- **Simulated email channel:** Sender verification matches email addresses against the active customer master without cryptographic SMTP/mailbox authentication. External email provider integrations are excluded from this release.
- **Benchmark scope:** Offline latencies reflect small disposable SQLite fixtures rather than large-scale PostgreSQL workloads. No head-to-head comparative benchmark against a full LLM-only or ReAct agent baseline is included.

## 4. Verification Status

| Area | Status | Notes |
|---|---|---|
| Clean-release Ruff & offline Pytest (`IAE_PG_TEST=0`) | Verified | `716 passed, 10 skipped, 1 warning` |
| `acceptance.offline` | Verified | `62/62`, `0` model calls, mean `32.29 ms` |
| Fresh networked `uv sync` install | Not verified | Offline sandbox lacks network access; ran against existing Python 3.11 `.venv` |
| PostgreSQL transactions & concurrency | Prior WSL run | `15/15` passed (`test_stabilization_m6.py`, `test_po_acceptance.py` on `industrial_agent_test`); not re-run in offline sandbox |
| Live Qwen (`127.0.0.1:8081`) on `m7_fresh_v1` | Pending | Sandbox had no access to `127.0.0.1:8081`; runner provided at `evaluation/phase11_m7/run_m7_live.py` |
